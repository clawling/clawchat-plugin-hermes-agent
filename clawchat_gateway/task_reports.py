"""Opt-in runtime task observations. No task text or privileged credential leaves the host."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
import weakref

from clawchat_gateway import turn_grants

logger = logging.getLogger(__name__)
_executions = weakref.WeakValueDictionary()
_registry_lock = threading.RLock()
_hooks_available = False


def _bound_reporter(session_id, turn_id):
    snapshot = turn_grants.lookup_snapshot_for_call(
        turn_grants.session_context_value("HERMES_SESSION_MESSAGE_ID"),
        turn_grants.session_context_value("HERMES_SESSION_CHAT_ID"), session_id, turn_id)
    if not snapshot or not turn_id:
        return None, None
    with _registry_lock:
        reporter = _executions.get((snapshot.account_id, snapshot.nonce))
    if (not reporter or not snapshot.owner_verified or not snapshot.owner_side
            or snapshot.speakers != (reporter.owner,) or snapshot.plugin_notification
            or snapshot.input_trigger == "host_internal"):
        return None, None
    return reporter, snapshot


def post_tool_call(*, tool_name="", args=None, result=None, session_id="", turn_id="",
                   status="", error_type=None, error_message=None, **_):
    # A real task-list WRITE is required. Reading an old completed plan, a
    # normal answer, memory maintenance or a successful message send is no task.
    if (tool_name != "todo_list" or status != "ok" or error_type or error_message
            or not isinstance(args, dict) or not args.get("todos")):
        return
    reporter, snapshot = _bound_reporter(session_id, turn_id)
    if not reporter:
        return
    try:
        payload = json.loads(result) if isinstance(result, str) else result
        todos = payload.get("todos") if isinstance(payload, dict) else None
        if not isinstance(todos, list) or not todos or len(todos) > 256:
            return
        states = [item.get("status") for item in todos if isinstance(item, dict)]
        if len(states) != len(todos) or any(s not in {"pending", "in_progress", "completed", "cancelled"} for s in states):
            return
        plan = ("completed" if all(s == "completed" for s in states) else
                "cancelled" if all(s in {"completed", "cancelled"} for s in states) else "active")
        reporter.observe(snapshot.nonce, turn_id, plan)
    except Exception:
        logger.warning("task observation could not be persisted")


def on_session_end(*, session_id="", turn_id="", completed=None, failed=None,
                   interrupted=None, **_):
    reporter, snapshot = _bound_reporter(session_id, turn_id)
    if not reporter:
        return
    # Missing/old hook fields are unknown, never implicitly successful.
    state = ("cancelled" if interrupted is True else "failed" if failed is True else
             "succeeded" if completed is True and failed is False and interrupted is False else "")
    if state:
        try:
            reporter.terminal(snapshot.nonce, turn_id, state)
        except Exception:
            logger.warning("task terminal observation could not be persisted")


def register_hooks(ctx):
    global _hooks_available
    try:
        ctx.register_hook("post_tool_call", post_tool_call)
        ctx.register_hook("on_session_end", on_session_end)
        _hooks_available = True
    except (AttributeError, ValueError):
        _hooks_available = False
        logger.warning("task reporting disabled: runtime terminal hooks unavailable")


class TaskReports:
    def __init__(self, path: Path, account: str, instance: str, owner: str, *, system_test=True):
        self.path, self.account, self.instance, self.owner = Path(path), account, instance, owner
        self.system_test = system_test
        self.scope = hashlib.sha256(json.dumps([account, instance, owner]).encode()).hexdigest()
        self._lock = threading.RLock()
        self._worker = None
        self._generation = 0
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runtime_task_reports(
                scope TEXT, nonce TEXT, turn_id TEXT, task_id TEXT, plan TEXT,
                runtime TEXT NOT NULL DEFAULT '', completed_at TEXT NOT NULL DEFAULT '',
                delivered INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'observing',
                payload TEXT, PRIMARY KEY(scope,nonce,turn_id), UNIQUE(scope,task_id))""")
        self.path.chmod(0o600)

    def bind(self, nonce):
        with _registry_lock:
            key = (self.account, nonce)
            current = _executions.get(key)
            if current is not None and current is not self:
                return False
            _executions[key] = self
            return True

    def unbind(self, nonce):
        with _registry_lock:
            key = (self.account, nonce)
            if _executions.get(key) is self:
                del _executions[key]

    @classmethod
    def configured(cls, account, store):
        from clawchat_gateway.config import _get_env
        if not _hooks_available or _get_env("CLAWCHAT_TASK_REPORTS_ENABLED") != "1" or not account or store is None:
            return None
        instance = _get_env("CLAWCHAT_TASK_INSTANCE_ID").strip()
        owner = _get_env("CLAWCHAT_TASK_OWNER_USER_ID").strip()
        test = _get_env("CLAWCHAT_TASK_SYSTEM_TEST")
        if not instance or not owner or test not in {"0", "1"}:
            logger.warning("task reporting disabled: explicit instance, owner and test classification required")
            return None
        return cls(store.db_path.with_name(store.db_path.stem + "-task-reports.sqlite"), account, instance, owner,
                   system_test=test == "1")

    @contextmanager
    def _db(self):
        with self._lock:
            db = sqlite3.connect(self.path, timeout=5)
            db.row_factory = sqlite3.Row
            try:
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()

    def observe(self, nonce, turn_id, plan):
        task_id = "hermes-plan-v1:" + hashlib.sha256(json.dumps([self.scope, nonce, turn_id]).encode()).hexdigest()
        with self._db() as db:
            db.execute("""INSERT INTO runtime_task_reports(scope,nonce,turn_id,task_id,plan) VALUES(?,?,?,?,?)
                ON CONFLICT(scope,nonce,turn_id) DO UPDATE SET plan=excluded.plan WHERE state='observing'""",
                (self.scope, nonce, turn_id, task_id, plan))

    def terminal(self, nonce, turn_id, state):
        with self._db() as db:
            db.execute("""UPDATE runtime_task_reports SET runtime=?,completed_at=?
                WHERE scope=? AND nonce=? AND turn_id=? AND state='observing' AND runtime=''""",
                (state, datetime.now(timezone.utc).isoformat(), self.scope, nonce, turn_id))

    def delivered(self, nonce):
        with self._db() as db:
            db.execute("UPDATE runtime_task_reports SET delivered=1 WHERE scope=? AND nonce=? AND state='observing' AND runtime='succeeded'",
                       (self.scope, nonce))

    def finish(self, nonce, outcome):
        with self._db() as db:
            for row in db.execute("SELECT * FROM runtime_task_reports WHERE scope=? AND nonce=? AND state='observing'",
                                  (self.scope, nonce)).fetchall():
                state = row["runtime"]
                if not state:
                    continue
                if state == "succeeded":
                    if row["plan"] == "cancelled":
                        state = "cancelled"
                    elif row["plan"] != "completed" or not row["delivered"] or outcome != "SUCCESS":
                        continue
                payload = dict(definition_version="hermes-plan-v1", task_id=row["task_id"], user_id=self.owner,
                               instance_id=self.instance, status=state, trigger="user", system_test=self.system_test,
                               completed_at=row["completed_at"])
                db.execute("UPDATE runtime_task_reports SET state='pending',payload=? WHERE scope=? AND task_id=?",
                           (json.dumps(payload), self.scope, row["task_id"]))

    def pending(self):
        with self._db() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM runtime_task_reports WHERE scope=? AND state='pending' ORDER BY rowid LIMIT 16", (self.scope,))]

    def receipt(self, task_id, state):
        if state not in {"stored", "rejected"}:
            return
        with self._db() as db:
            db.execute("UPDATE runtime_task_reports SET state=? WHERE scope=? AND task_id=? AND state='pending'",
                       (state, self.scope, task_id))

    def stop(self):
        self._generation += 1
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None

    def start(self, connection, current_account):
        self.stop()
        generation = self._generation
        async def flush():
            while generation == self._generation and current_account() == self.account:
                try:
                    for payload in self.pending():
                        if generation != self._generation or current_account() != self.account:
                            return
                        await connection.send_frame({"version": "2", "event": "agent.task.finished", "payload": payload},
                                                    queue_when_unready=False)
                        if generation != self._generation or current_account() != self.account:
                            return
                except Exception:
                    logger.warning("task reports remain queued for retry")
                await asyncio.sleep(30)
        self._worker = asyncio.create_task(flush())
