"""Background SQLite initialization recovery, concurrent migrations, and CLI status."""

from __future__ import annotations

import asyncio
import gc
import importlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import FAKE_SECRETS

from clawchat_gateway import (
    adapter as adapter_module,
    compression_status,
    config as config_module,
    connection,
    database_status,
    host_version,
    liveware_sample,
    storage,
)
from clawchat_gateway.config import ClawChatConfig
from clawchat_gateway.connection import ClawChatConnection, ConnectionState
from clawchat_gateway.database_status import (
    database_status_path,
    format_db_error_reason,
    read_database_status,
)
from clawchat_gateway.storage import (
    MIGRATIONS,
    ClawChatStore,
    _split_sql_statements,
    refresh_token_fingerprint,
)

GRANT = {"ack_mode": "dseq", "ack_epoch": "test-epoch"}


def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.005) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for condition")
        time.sleep(interval)


async def _async_until(predicate, timeout: float = 3.0, interval: float = 0.005) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for async condition")
        await asyncio.sleep(interval)


class _FakeWS:
    """Queue-backed fake WebSocket peer matching test_reliable_delivery_v2."""

    def __init__(self, hello: dict) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.incoming.put_nowait(
            json.dumps({"event": "connect.challenge", "payload": {"nonce": "test-nonce"}})
        )
        self.hello = hello
        self.sent: list[dict] = []
        self.closed = False
        self.close_code = None
        self.close_reason = None

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        frame = await self.incoming.get()
        if frame is None:
            raise StopAsyncIteration
        return frame

    async def send(self, raw: str) -> None:
        frame = json.loads(raw)
        self.sent.append(frame)
        if frame["event"] == "connect":
            self.feed(
                {
                    "event": "hello-ok",
                    "trace_id": frame["trace_id"],
                    "payload": self.hello,
                }
            )

    def feed(self, frame: dict) -> None:
        self.incoming.put_nowait(json.dumps(frame))

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(None)

    @property
    def acks(self) -> list[dict]:
        return [f for f in self.sent if f["event"] == "message.sync_ack"]


def _inbound_message(dseq: int = 1, message_id: str = "msg-recovery-1", text: str = "hello") -> dict:
    return {
        "version": "2",
        "event": "message.send",
        "dseq": dseq,
        "trace_id": "test-trace",
        "chat_id": "cnv_test",
        "chat_type": "direct",
        "sender": {"id": "usr_test_human", "nick_name": "Example"},
        "payload": {
            "message_id": message_id,
            "message": {"fragments": [{"kind": "text", "text": text}]},
        },
    }


def _fast_retry(monkeypatch, initial: float = 0.005, ceiling: float = 0.02) -> None:
    monkeypatch.setattr(storage, "INIT_RETRY_INITIAL_SECONDS", initial)
    monkeypatch.setattr(storage, "INIT_RETRY_MAX_SECONDS", ceiling)


def _make_sqlite_error(message: str, errorname: str | None = None) -> sqlite3.OperationalError:
    exc = sqlite3.OperationalError(message)
    if errorname is not None:
        try:
            exc.sqlite_errorname = errorname
        except AttributeError:
            pass
    return exc


# ---------------------------------------------------------------------------
# 1. First failure followed by automatic recovery on the same store instance
# ---------------------------------------------------------------------------


def test_first_failure_recovers_and_restores_all_store_operations(monkeypatch, tmp_path, caplog):
    _fast_retry(monkeypatch)
    real_connect = sqlite3.connect
    failed_once = threading.Event()
    allow_open = threading.Event()

    def flaky_connect(path, *args, **kwargs):
        if Path(path) == db_path and not failed_once.is_set():
            failed_once.set()
            raise _make_sqlite_error("transient open failure", "SQLITE_CANTOPEN")
        if Path(path) == db_path and not allow_open.is_set():
            raise _make_sqlite_error("still unavailable", "SQLITE_CANTOPEN")
        return real_connect(path, *args, **kwargs)

    db_path = tmp_path / "clawchat" / "clawchat.sqlite"
    monkeypatch.setattr(storage.sqlite3, "connect", flaky_connect)

    store = ClawChatStore(db_path)
    with caplog.at_level(logging.INFO, logger="clawchat_gateway.storage"):
        store.initialize()
        assert store.unavailable is True
        assert store.unavailable_reason is not None
        assert store.unavailable_reason.startswith("OperationalError")
        assert store._initialized is False

        allow_open.set()
        _wait_until(lambda: any("recovered" in r.message for r in caplog.records))

    assert store._initialized is True
    assert store.unavailable is False
    assert store.unavailable_reason is None
    assert any("recovered" in r.message and "attempts=" in r.message for r in caplog.records)

    # Registration, credentials, history state, revoked refresh marker, ordinary write.
    seq = store.register_inbound_receipt_connection(account_id="default", still_current=lambda: True)
    assert type(seq) is int and seq > 0

    store.upsert_activation(
        platform="hermes",
        account_id="default",
        user_id="usr_test_agent",
        conversation_id="cnv_owner",
        owner_user_id="usr_test_owner",
        access_token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
    )
    creds = store.get_activation_credentials(platform="hermes", account_id="default")
    assert creds is not None and creds.user_id == "usr_test_agent"

    assert store.cas_history_state("default", "dm:cnv_owner", 0, summary_ref="ref-1") is True
    hist = store.get_history_state("default", "dm:cnv_owner")
    assert hist is not None and hist["summary_ref"] == "ref-1"

    assert store.mark_revoked_refresh_token(
        platform="hermes",
        account_id="default",
        refresh_token=FAKE_SECRETS["refresh"],
        reason="revoked",
    ) is True
    assert store.get_revoked_refresh_fingerprint(
        platform="hermes", account_id="default"
    ) == refresh_token_fingerprint(FAKE_SECRETS["refresh"])

    row_id = store.insert_message(
        platform="hermes",
        account_id="default",
        kind="message",
        direction="inbound",
        event_type="message.send",
        chat_id="cnv_owner",
        message_id="msg-after-recover",
        text="hello",
        raw={"id": "msg-after-recover"},
    )
    assert type(row_id) is int and row_id > 0


def test_retry_thread_start_failure_does_not_raise_and_next_initialize_restarts(monkeypatch, tmp_path):
    _fast_retry(monkeypatch)
    real_connect = sqlite3.connect
    real_start = threading.Thread.start
    allow_open = threading.Event()
    fail_thread_start = True

    def flaky_connect(path, *args, **kwargs):
        if Path(path) == db_path and not allow_open.is_set():
            raise _make_sqlite_error("cannot open", "SQLITE_CANTOPEN")
        return real_connect(path, *args, **kwargs)

    def flaky_start(self):
        nonlocal fail_thread_start
        if fail_thread_start and self.name.startswith("clawchat-db-init-retry-"):
            fail_thread_start = False
            raise RuntimeError("thread limit reached")
        return real_start(self)

    db_path = tmp_path / "clawchat" / "clawchat.sqlite"
    monkeypatch.setattr(storage.sqlite3, "connect", flaky_connect)
    monkeypatch.setattr(threading.Thread, "start", flaky_start)

    store = ClawChatStore(db_path)
    store.initialize()
    assert store.unavailable is True
    assert store._retry_active is False

    allow_open.set()
    store.initialize()
    _wait_until(lambda: not store.unavailable)
    assert store._initialized is True


def test_retry_resets_db_path_after_failed_legacy_relocation(monkeypatch, tmp_path):
    _fast_retry(monkeypatch)
    legacy = tmp_path / "clawchat.sqlite"
    target = tmp_path / "clawchat" / "clawchat.sqlite"
    # Create a real legacy DB with a marker row so we can confirm we open it at target.
    seed = ClawChatStore(legacy)
    seed.initialize()
    seed.upsert_activation(
        platform="hermes",
        account_id="default",
        user_id="usr_legacy_agent",
        conversation_id="cnv_legacy",
        owner_user_id="usr_legacy_owner",
        access_token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
    )

    real_connect = sqlite3.connect
    real_replace = Path.replace
    allow_retry = threading.Event()

    def failing_replace(self, dst):
        if not allow_retry.is_set() and self == legacy:
            raise PermissionError("blocked relocation")
        return real_replace(self, dst)

    def failing_connect(path, *args, **kwargs):
        if not allow_retry.is_set():
            raise _make_sqlite_error("wait for other process", "SQLITE_BUSY")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", failing_replace)
    monkeypatch.setattr(storage.sqlite3, "connect", failing_connect)

    store = ClawChatStore(target)
    store.initialize()
    assert store.unavailable is True
    assert store.db_path == legacy

    # Simulate another process completing the relocation before retry runs.
    target.parent.mkdir(parents=True, exist_ok=True)
    real_replace(legacy, target)
    for suffix in ("-wal", "-shm"):
        src = legacy.with_name(legacy.name + suffix)
        if src.exists():
            real_replace(src, target.with_name(target.name + suffix))

    allow_retry.set()
    _wait_until(lambda: not store.unavailable)
    assert store.db_path == target
    assert not legacy.exists()
    creds = store.get_activation_credentials(platform="hermes", account_id="default")
    assert creds is not None and creds.user_id == "usr_legacy_agent"


def test_damaged_legacy_database_is_not_relocated(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "INIT_RETRY_INITIAL_SECONDS", 60.0)
    legacy = tmp_path / "clawchat.sqlite"
    legacy.write_bytes(b"damaged placeholder content")
    store = ClawChatStore(tmp_path / "clawchat" / "clawchat.sqlite")
    store.initialize()
    assert store.unavailable
    assert store.unavailable_reason == "DatabaseError"
    assert legacy.read_bytes() == b"damaged placeholder content"
    assert not store.db_path.exists()


def test_retry_thread_exits_when_store_is_garbage_collected(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "INIT_RETRY_INITIAL_SECONDS", 60.0)
    monkeypatch.setattr(storage, "INIT_RETRY_MAX_SECONDS", 60.0)
    db_path = tmp_path / "clawchat" / "gc.sqlite"
    monkeypatch.setattr(
        storage.sqlite3,
        "connect",
        lambda *_a, **_kw: (_ for _ in ()).throw(_make_sqlite_error("denied", "SQLITE_CANTOPEN")),
    )

    store = ClawChatStore(db_path)
    store.initialize()
    thread = store._retry_thread
    assert thread is not None and thread.is_alive()

    del store
    gc.collect()
    _wait_until(lambda: not thread.is_alive(), timeout=2.0)


# ---------------------------------------------------------------------------
# 2. End-to-end connection recovery with FakeWS
# ---------------------------------------------------------------------------


async def test_e2e_connection_recovers_after_database_becomes_available(monkeypatch, tmp_path, caplog):
    _fast_retry(monkeypatch)
    real_connect = sqlite3.connect
    allow_db = threading.Event()
    db_path = tmp_path / "clawchat" / "e2e.sqlite"

    def gated_connect(path, *args, **kwargs):
        if Path(path) == db_path and not allow_db.is_set():
            raise _make_sqlite_error("readonly db", "SQLITE_READONLY")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)

    store = ClawChatStore(db_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_device_id", lambda: "test-device")

    ws1 = _FakeWS(GRANT)
    ws2 = _FakeWS(GRANT)
    sockets = iter([ws1, ws2])
    monkeypatch.setattr(connection, "_ws_connect", AsyncMock(side_effect=lambda *a, **kw: next(sockets)))

    handler = AsyncMock()
    cfg = ClawChatConfig(
        websocket_url="wss://example.invalid/ws",
        token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
        user_id="usr_test_agent",
        owner_user_id="usr_test_owner",
        reliable_delivery_v2=True,
    )
    conn = ClawChatConnection(cfg, on_message=handler)

    async def idle_watch():
        await asyncio.Event().wait()

    monkeypatch.setattr(conn, "_watch_activation_credentials", idle_watch)

    try:
        with caplog.at_level(logging.ERROR):
            first_ok = await conn._run_one_connection()
        assert first_ok is False
        assert ws1.closed is True
        assert not ws1.acks
        assert conn._state != ConnectionState.READY
        assert store.unavailable is True
        assert "closing socket" in caplog.text and "reason=" in caplog.text

        # Allow the database to recover in the background, then reconnect on the SAME connection.
        allow_db.set()
        await _async_until(lambda: not store.unavailable)

        conn._supervisor_task = asyncio.create_task(conn._run_one_connection())
        await _async_until(lambda: conn._credential_watch_task is not None)
        assert conn._state == ConnectionState.READY

        ws2.feed(_inbound_message(dseq=1, message_id="msg-e2e-ok"))
        await _async_until(lambda: handler.await_count == 1 and bool(ws2.acks))
        assert ws2.acks[-1]["payload"] == {"dseq": 1, "epoch": "test-epoch"}
    finally:
        await asyncio.wait_for(conn.stop(), timeout=3.0)
        shutdown = asyncio.create_task(asyncio.get_running_loop().shutdown_default_executor())
        await _async_until(shutdown.done)
        await shutdown


async def test_supervisor_recovers_without_restart_once_database_opens(monkeypatch, tmp_path):
    _fast_retry(monkeypatch)
    real_connect = sqlite3.connect
    allow_db = threading.Event()
    db_path = tmp_path / "clawchat" / "clawchat.sqlite"

    def gated_connect(path, *args, **kwargs):
        if not allow_db.is_set():
            raise _make_sqlite_error("cannot open", "SQLITE_CANTOPEN")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)
    store = ClawChatStore(db_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_device_id", lambda: "test-device")
    sockets: list[_FakeWS] = []

    async def open_socket(*_args, **_kwargs):
        sockets.append(_FakeWS(GRANT))
        return sockets[-1]

    monkeypatch.setattr(connection, "_ws_connect", open_socket)
    handler = AsyncMock()
    conn = ClawChatConnection(ClawChatConfig(
        websocket_url="wss://example.invalid/ws", token=FAKE_SECRETS["access"], refresh_token="",
        user_id="usr_test_agent", owner_user_id="usr_test_owner", reliable_delivery_v2=True,
        reconnect_initial_delay_ms=10, reconnect_max_delay_ms=20, reconnect_max_retries=1,
    ), on_message=handler)
    status_file = database_status_path(db_path)
    try:
        await conn.start()
        await _async_until(lambda: len(sockets) >= 3)
        assert not conn.is_ready
        assert status_file.exists()
        assert not any(ws.acks for ws in sockets)

        allow_db.set()
        await _async_until(lambda: conn.is_ready and not status_file.exists())
        sockets[-1].feed(_inbound_message())
        await _async_until(lambda: handler.await_count == 1 and bool(sockets[-1].acks))
    finally:
        await asyncio.wait_for(conn.stop(), timeout=3.0)


@pytest.mark.parametrize("slow_close", [False, True])
async def test_legacy_ready_reconnects_with_recovered_activation_without_retry_budget(
    monkeypatch, tmp_path, slow_close,
):
    """The planned close costs no retry, and the stored activation replaces env credentials."""
    _fast_retry(monkeypatch)
    monkeypatch.setattr(connection, "ACTIVATION_CREDENTIAL_POLL_INTERVAL_SECONDS", 0.01)
    db_path = tmp_path / "clawchat" / "clawchat.sqlite"
    key = {"platform": "hermes", "account_id": "default"}
    row = {**key, "user_id": "usr_test_agent", "owner_user_id": "usr_test_owner", "conversation_id": "cnv_owner"}
    ClawChatStore(db_path).upsert_activation(
        **row, access_token=FAKE_SECRETS["access"], refresh_token=FAKE_SECRETS["refresh"],
    )
    real_connect = sqlite3.connect
    allow_db = threading.Event()

    def gated_connect(path, *args, **kwargs):
        if not allow_db.is_set():
            raise _make_sqlite_error("closed", "SQLITE_CANTOPEN")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)
    store = ClawChatStore(db_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_device_id", lambda: "test-device")
    sockets: list[_FakeWS] = []

    class SlowCloseWS(_FakeWS):
        async def close(self) -> None:
            # The reader sees EOF first, so teardown cancels the closing task.
            first = not self.closed
            await super().close()
            if first:
                await asyncio.sleep(0.05)

    async def open_socket(*_args, **_kwargs):
        sockets.append((SlowCloseWS if slow_close else _FakeWS)({}))
        return sockets[-1]

    monkeypatch.setattr(connection, "_ws_connect", open_socket)
    conn = ClawChatConnection(ClawChatConfig(
        websocket_url="wss://example.invalid/ws", token=FAKE_SECRETS["access"] + "-env", refresh_token="",
        user_id="usr_test_agent", owner_user_id="usr_test_owner", reliable_delivery_v2=False,
        reconnect_initial_delay_ms=10, reconnect_max_delay_ms=20, reconnect_max_retries=0,
    ), on_message=AsyncMock())
    try:
        await conn.start()
        await _async_until(lambda: conn.is_ready)
        assert len(sockets) == 1
        allow_db.set()
        await _async_until(lambda: len(sockets) == 2 and conn.is_ready)
        assert conn.config.token == FAKE_SECRETS["access"]
        await asyncio.sleep(0.05)
        assert len(sockets) == 2
    finally:
        await asyncio.wait_for(conn.stop(), timeout=3.0)


@pytest.mark.parametrize("reliable", [False, True])
async def test_deleting_a_recovered_activation_identical_to_env_ends_the_session(monkeypatch, tmp_path, reliable):
    _fast_retry(monkeypatch)
    monkeypatch.setattr(connection, "ACTIVATION_CREDENTIAL_POLL_INTERVAL_SECONDS", 0.01)
    db_path = tmp_path / "clawchat" / "clawchat.sqlite"
    key = {"platform": "hermes", "account_id": "default"}
    ClawChatStore(db_path).upsert_activation(
        **key, user_id="usr_test_agent", owner_user_id="usr_test_owner", conversation_id="cnv_owner",
        access_token=FAKE_SECRETS["access"], refresh_token=None,
    )
    real_connect = sqlite3.connect
    allow_db = threading.Event()

    def gated_connect(path, *args, **kwargs):
        if not allow_db.is_set():
            raise _make_sqlite_error("closed", "SQLITE_CANTOPEN")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)
    store = ClawChatStore(db_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_device_id", lambda: "test-device")
    sockets: list[_FakeWS] = []

    async def open_socket(*_args, **_kwargs):
        sockets.append(_FakeWS(GRANT if reliable else {}))
        return sockets[-1]

    monkeypatch.setattr(connection, "_ws_connect", open_socket)
    conn = ClawChatConnection(ClawChatConfig(
        websocket_url="wss://example.invalid/ws", token=FAKE_SECRETS["access"], refresh_token="",
        user_id="usr_test_agent", owner_user_id="usr_test_owner", reliable_delivery_v2=reliable,
        reconnect_initial_delay_ms=10, reconnect_max_delay_ms=20,
    ), on_message=AsyncMock())
    try:
        await conn.start()
        await _async_until(lambda: sockets)
        allow_db.set()
        await _async_until(lambda: not store.unavailable and len(sockets) >= 2 and conn.is_ready)
        await asyncio.sleep(0.1)
        assert conn.is_ready
        assert store.clear_activation_credentials(**key) is True
        await _async_until(lambda: conn._state == ConnectionState.AUTH_FAILED)
        assert sockets[-1].closed
        assert conn.config.token == ""
    finally:
        await asyncio.wait_for(conn.stop(), timeout=3.0)


async def test_recovery_reconnect_does_not_exhaust_zero_retries(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "ACTIVATION_CREDENTIAL_POLL_INTERVAL_SECONDS", 0.01)
    fake_store = SimpleNamespace(
        unavailable=True, get_activation_credentials=lambda **_kw: None,
        get_revoked_refresh_fingerprint=lambda **_kw: None,
    )
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: fake_store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_device_id", lambda: "test-device")
    sockets: list[_FakeWS] = []

    async def open_socket(*_args, **_kwargs):
        sockets.append(_FakeWS({}))
        return sockets[-1]

    monkeypatch.setattr(connection, "_ws_connect", open_socket)
    conn = ClawChatConnection(ClawChatConfig(
        websocket_url="wss://example.invalid/ws", token=FAKE_SECRETS["access"], refresh_token="",
        user_id="usr_test_agent", owner_user_id="usr_test_owner", reliable_delivery_v2=False,
        reconnect_max_retries=0,
    ), on_message=AsyncMock())
    try:
        await conn.start()
        await _async_until(lambda: conn.is_ready)
        fake_store.unavailable = False
        await _async_until(lambda: len(sockets) == 2 and conn.is_ready)
    finally:
        await asyncio.wait_for(conn.stop(), timeout=3.0)


# ---------------------------------------------------------------------------
# 3. Concurrent two-subprocess initialization & WAL busy retry
# ---------------------------------------------------------------------------


def test_two_subprocesses_concurrently_initialize_new_database(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "clawchat" / "concurrent.sqlite"
    barrier_dir = tmp_path / "barrier"
    barrier_dir.mkdir()

    worker_code = """
import sys, time
from pathlib import Path

repo_root, db_str, barrier_str, worker_id = sys.argv[1:5]
sys.path.insert(0, repo_root)

from clawchat_gateway.storage import ClawChatStore

barrier = Path(barrier_str)
orig_applied = ClawChatStore._applied_migrations
barrier_hit = False

def synced_applied(self, conn):
    global barrier_hit
    result = orig_applied(self, conn)
    if not barrier_hit and not result:
        barrier_hit = True
        (barrier / f"ready-{worker_id}").write_text("1", encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while not ((barrier / "ready-1").exists() and (barrier / "ready-2").exists()):
            if time.monotonic() >= deadline:
                raise RuntimeError("barrier timeout")
            time.sleep(0.005)
    return result

ClawChatStore._applied_migrations = synced_applied
store = ClawChatStore(Path(db_str))
store.initialize()
assert not store.unavailable, f"unavailable: {store.unavailable_reason}"
assert store._initialized
"""

    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(repo_root), str(db_path), str(barrier_dir), "1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(repo_root), str(db_path), str(barrier_dir), "2"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out1, err1 = p1.communicate(timeout=20)
    out2, err2 = p2.communicate(timeout=20)
    assert p1.returncode == 0, f"worker 1 failed: {out1}\n{err1}"
    assert p2.returncode == 0, f"worker 2 failed: {out2}\n{err2}"

    with sqlite3.connect(db_path) as conn:
        versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [v for v, _, _ in MIGRATIONS]
    assert len(versions) == 19


def test_initialize_succeeds_while_wal_switch_temporarily_locked(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "WAL_BUSY_RETRY_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(storage, "WAL_BUSY_RETRY_TIMEOUT_SECONDS", 2.0)
    db_path = tmp_path / "clawchat" / "locked.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    holder = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    release_error: list[BaseException] = []

    def release_later() -> None:
        try:
            time.sleep(0.08)
            holder.execute("ROLLBACK")
        except BaseException as exc:  # noqa: BLE001
            release_error.append(exc)
        finally:
            holder.close()

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()
    try:
        store = ClawChatStore(db_path)
        store.initialize()
        assert store.unavailable is False
        assert store._initialized is True
    finally:
        releaser.join(timeout=3.0)
    assert not release_error


# ---------------------------------------------------------------------------
# 4. Persistently unwritable / corrupt DB: non-blocking, 1 warning, 1 thread, bytes untouched
# ---------------------------------------------------------------------------


def test_persistent_failure_non_blocking_single_warning_single_thread_and_untouched_bytes(
    monkeypatch, tmp_path, caplog,
):
    _fast_retry(monkeypatch, initial=0.01, ceiling=0.01)
    db_path = tmp_path / "clawchat" / "corrupt.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b"not a valid sqlite database payload 0123456789"
    db_path.write_bytes(original_bytes)

    entered_retry = threading.Event()
    release_retry = threading.Event()
    connect_calls = 0

    def blocking_fail_connect(path, *args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 2:
            entered_retry.set()
            release_retry.wait(timeout=3.0)
        raise _make_sqlite_error("file is not a database", "SQLITE_NOTADB")

    monkeypatch.setattr(storage.sqlite3, "connect", blocking_fail_connect)

    store = ClawChatStore(db_path)
    with caplog.at_level(logging.DEBUG, logger="clawchat_gateway.storage"):
        store.initialize()
        first_thread = store._retry_thread
        assert first_thread is not None and first_thread.is_alive()

        # Wait until the background retry thread holds _lock inside sqlite3.connect.
        assert entered_retry.wait(timeout=2.0)

        # Callers must return immediately without blocking on _lock.
        t0 = time.monotonic()
        for _ in range(10):
            store.initialize()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.2
        assert store.unavailable is True

        release_retry.set()
        _wait_until(lambda: connect_calls >= 4)

        retry_threads = [
            t for t in threading.enumerate()
            if t.is_alive() and t.name == f"clawchat-db-init-retry-{db_path.name}"
        ]
        assert len(retry_threads) == 1
        assert store._retry_thread is first_thread

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "initialization" in r.message]
    assert len(warnings) == 1
    assert db_path.exists()
    assert db_path.read_bytes() == original_bytes
    assert [p.name for p in db_path.parent.iterdir()] == [db_path.name]

    del store
    gc.collect()
    _wait_until(lambda: not first_thread.is_alive(), timeout=2.0)


# ---------------------------------------------------------------------------
# 5. Half-initialized mid-migration failure rolls back and stays unavailable
# ---------------------------------------------------------------------------


def test_mid_migration_failure_rolls_back_and_recovers_cleanly(monkeypatch, tmp_path):
    _fast_retry(monkeypatch)
    db_path = tmp_path / "clawchat" / "half.sqlite"
    allow_finish = threading.Event()
    real_split = storage._split_sql_statements

    def failing_split(sql: str) -> list[str]:
        stmts = real_split(sql)
        if not allow_finish.is_set() and "CREATE TABLE clawchat_history_positions" in sql:
            # Let the first ALTER TABLE run inside the transaction, then fail on an invalid statement.
            return [stmts[0], "INVALID SQL SYNTAX TO FORCE ROLLBACK"]
        return stmts

    monkeypatch.setattr(storage, "_split_sql_statements", failing_split)

    store = ClawChatStore(db_path)
    store.initialize()
    assert store.unavailable is True
    assert store._initialized is False
    assert store.register_inbound_receipt_connection(account_id="default", still_current=lambda: True) is None

    # Migration 18 must have been rolled back completely: version 18 absent and table absent.
    with sqlite3.connect(db_path) as conn:
        versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert 17 in versions
        assert 18 not in versions
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='clawchat_history_positions'"
        ).fetchone() is None
        cols = {r[1] for r in conn.execute("PRAGMA table_info(clawchat_history_state)")}
        assert "summary_through_seq" not in cols

    # Clear the fault and verify full completion on background retry.
    allow_finish.set()
    _wait_until(lambda: not store.unavailable)
    with sqlite3.connect(db_path) as conn:
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [v for v, _, _ in MIGRATIONS]


# ---------------------------------------------------------------------------
# 6. Logs and status file omit temporary paths and raw exception text
# ---------------------------------------------------------------------------


def test_logs_and_status_file_contain_no_temp_paths_or_exception_body(monkeypatch, tmp_path, caplog):
    _fast_retry(monkeypatch, initial=60.0, ceiling=60.0)
    monkeypatch.setattr(storage, "_mode_warning_emitted", False)
    secret_body = "placeholder-db-secret-body-never-log"
    db_dir = tmp_path / "unique-temp-marker-dir" / "clawchat"
    db_path = db_dir / "clawchat.sqlite"
    legacy_path = tmp_path / "unique-temp-marker-dir" / "clawchat.sqlite"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_bytes(b"SQLite format 3\x00placeholder")

    def fail_replace(self, dst):
        raise PermissionError(f"{secret_body} {self}")

    def fail_chmod(self, mode):
        raise PermissionError(f"{secret_body} {self}")

    def fail_connect(path, *args, **kwargs):
        raise _make_sqlite_error(f"{secret_body} {path}", "SQLITE_READONLY")

    monkeypatch.setattr(Path, "replace", fail_replace)
    monkeypatch.setattr(Path, "chmod", fail_chmod)
    monkeypatch.setattr(storage.sqlite3, "connect", fail_connect)

    store = ClawChatStore(db_path)
    with caplog.at_level(logging.DEBUG):
        store.initialize()
        store.publish_status()
        store.register_inbound_receipt_connection(account_id="default", still_current=lambda: True)

    status_file = database_status_path(db_path)
    assert status_file.exists()
    status_text = status_file.read_text(encoding="utf-8")

    for text in (caplog.text, status_text):
        assert secret_body not in text
        assert str(tmp_path) not in text
        assert "unique-temp-marker-dir" not in text
        assert "Traceback" not in text

    retry_thread = store._retry_thread
    del store
    gc.collect()
    if retry_thread is not None:
        _wait_until(lambda: not retry_thread.is_alive(), timeout=2.0)


# ---------------------------------------------------------------------------
# 7. CLI status & database_status probes
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_status_env(monkeypatch, tmp_path):
    home = tmp_path / "profile-home"
    home_module = importlib.import_module("clawchat_gateway.hermes_home")
    monkeypatch.setattr(home_module, "hermes_home", lambda: home)
    monkeypatch.setattr(storage, "hermes_home", lambda: home)
    monkeypatch.setattr(storage, "_active_profile_name", lambda: "default")
    monkeypatch.setattr(compression_status, "read_host_config", lambda: {})
    monkeypatch.setattr(config_module, "operator_clawchat_extra", lambda: {})
    monkeypatch.setattr(host_version, "resolve_host_agent_version", lambda: "0.21.7")
    return home


def test_cli_status_gateway_file_recovery_and_probe_cases(cli_status_env, monkeypatch, capsys):
    from clawchat_cli import main

    _fast_retry(monkeypatch)
    home = cli_status_env
    db_path = home / "clawchat" / "clawchat.sqlite"
    status_file = database_status_path(db_path)

    # Not created yet: creates nothing, prints no stderr.
    assert main(["status"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["local_database"] == {"state": "not_created", "source": "probe"}
    assert captured.err == ""
    assert not home.exists()

    # Gateway failure + publish_status -> CLI reports gateway unavailable + stderr line.
    real_connect = sqlite3.connect
    allow_db = threading.Event()

    def gated_connect(path, *args, **kwargs):
        if Path(path) == db_path and not allow_db.is_set():
            raise _make_sqlite_error("readonly", "SQLITE_READONLY")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)
    store = ClawChatStore(db_path)
    store.initialize()
    store.publish_status()
    assert status_file.exists()

    assert main(["status"]) == 0
    captured = capsys.readouterr()
    local_db = json.loads(captured.out)["local_database"]
    assert local_db["state"] == "unavailable"
    assert local_db["source"] == "gateway"
    assert local_db["reason"] == store.unavailable_reason
    assert isinstance(local_db["failed_at"], str) and local_db["failed_at"]
    assert f"clawchat: local database unavailable / 本地数据库不可用 ({local_db['reason']})" in captured.err

    # Recovery deletes status file -> CLI shows ok, stderr clean.
    allow_db.set()
    _wait_until(lambda: not store.unavailable and not status_file.exists())

    assert main(["status"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["local_database"] == {"state": "ok", "source": "probe"}
    assert captured.err == ""

    # Unparseable status file -> unavailable / gateway / unreadable status record.
    status_file.write_text("{broken json", encoding="utf-8")
    assert main(["status"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["local_database"] == {
        "state": "unavailable",
        "source": "gateway",
        "reason": "unreadable status record",
    }
    assert "unreadable status record" in captured.err

    # Neither undecodable bytes nor foreign text may reach the terminal.
    foreign = {"state": "unavailable", "reason": "/placeholder/private path", "failed_at": "2026-01-01T00:00:00Z"}
    for raw in (b"\xff\xfe\x00", json.dumps(foreign).encode()):
        status_file.write_bytes(raw)
        assert main(["status"]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["local_database"]["reason"] == "unreadable status record"
        assert "placeholder" not in captured.out + captured.err
    status_file.unlink()


def test_status_record_removal_is_retried_and_stops_after_ownership_is_released(monkeypatch, tmp_path):
    _fast_retry(monkeypatch)
    db_path = tmp_path / "clawchat" / "owned.sqlite"
    real_connect = sqlite3.connect
    allow_db = threading.Event()
    clears = []

    def gated_connect(path, *args, **kwargs):
        if not allow_db.is_set():
            raise _make_sqlite_error("closed", "SQLITE_CANTOPEN")
        return real_connect(path, *args, **kwargs)

    real_clear = storage.clear_database_status

    def flaky_clear(path):
        clears.append(path)
        return len(clears) > 3 and real_clear(path)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)
    monkeypatch.setattr(storage, "clear_database_status", flaky_clear)
    store = ClawChatStore(db_path)
    store.initialize()
    owner = object()
    store.publish_status(owner)
    record = database_status_path(db_path)
    assert record.exists()
    allow_db.set()
    _wait_until(lambda: not record.exists())

    # A connection that stopped no longer touches its successor's record.
    released = ClawChatStore(tmp_path / "clawchat" / "released.sqlite")
    allow_db.clear()
    released.initialize()
    released.publish_status(owner)
    released.release_status(object())
    assert released._status_owner is owner
    released.release_status(owner)
    released.publish_status(owner, lambda: False)
    released_record = database_status_path(released._configured_db_path)
    released_record.write_text("successor", encoding="utf-8")
    allow_db.set()
    _wait_until(lambda: not released.unavailable and released._retry_thread is None)
    assert released_record.read_text(encoding="utf-8") == "successor"


async def test_status_publication_from_a_replaced_start_is_ignored(monkeypatch, tmp_path):
    store = ClawChatStore(tmp_path / "clawchat" / "fenced.sqlite")
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    conn = ClawChatConnection(
        ClawChatConfig(websocket_url="wss://example.invalid/ws"), on_message=AsyncMock(),
    )
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
    real_publish = store.publish_status

    def delayed_publish(owner, still_owner):
        entered.set()
        assert resume.wait(3.0)
        real_publish(owner, still_owner)
        finished.set()

    monkeypatch.setattr(store, "publish_status", delayed_publish)
    first_start = asyncio.create_task(conn._ensure_database_status_published())
    await _async_until(entered.is_set)
    first_start.cancel()
    await conn.stop()
    # Restarted, but another process now holds the profile lock.
    conn._stopping = False
    record = database_status_path(store.db_path)
    record.write_text("successor", encoding="utf-8")
    resume.set()
    await _async_until(finished.is_set)
    assert store._status_owner is None
    assert record.read_text(encoding="utf-8") == "successor"


def test_deferred_refresh_marker_never_replaces_a_newer_one(tmp_path):
    store = ClawChatStore(tmp_path / "markers.sqlite")
    key = {"platform": "hermes", "account_id": "default"}
    assert store.mark_revoked_refresh_token(**key, refresh_token="placeholder-newer")
    assert store.mark_revoked_refresh_token(**key, refresh_token="placeholder-older", rejected_at=1)
    assert store.get_revoked_refresh_fingerprint(**key) == refresh_token_fingerprint("placeholder-newer")
    assert store.mark_revoked_refresh_token(**key, refresh_token="placeholder-latest")
    assert store.get_revoked_refresh_fingerprint(**key) == refresh_token_fingerprint("placeholder-latest")

    # A clear that dropped the request, or a newer activation, also wins.
    assert store.clear_revoked_refresh_token(**key)
    late = {**key, "refresh_token": "placeholder-late", "rejected_at": 5}
    assert store.mark_revoked_refresh_token(**late, still_current=lambda: False) is False
    assert store.get_revoked_refresh_fingerprint(**key) is None
    store.upsert_activation(
        **key, user_id="usr_test_agent", owner_user_id="usr_test_owner", conversation_id="cnv_owner",
        access_token=FAKE_SECRETS["access"], refresh_token=FAKE_SECRETS["refresh"],
    )
    assert store.mark_revoked_refresh_token(**late) is True
    assert store.get_revoked_refresh_fingerprint(**key) is None


def test_read_database_status_probe_variants_and_unpublished_store(monkeypatch, tmp_path):
    # Unwritable probe.
    ok_db = tmp_path / "clawchat" / "ok.sqlite"
    ClawChatStore(ok_db).initialize()
    assert read_database_status(ok_db) == {"state": "ok", "source": "probe"}

    # An unfinished schema is visible even when the gateway could not record a failure.
    assert read_database_status(ok_db, expected_versions=frozenset({1, 10_000})) == {
        "state": "pending_migrations", "source": "probe",
    }

    real_access = os.access
    monkeypatch.setattr(
        database_status.os,
        "access",
        lambda p, mode: False if Path(p) == ok_db and mode == os.W_OK else real_access(p, mode),
    )
    assert read_database_status(ok_db) == {
        "state": "unavailable",
        "source": "probe",
        "reason": "not writable",
    }
    monkeypatch.setattr(database_status.os, "access", real_access)

    # No database yet, in a place where the gateway cannot create one.
    absent = tmp_path / "absent" / "clawchat" / "clawchat.sqlite"
    monkeypatch.setattr(database_status.os, "access", lambda *_a: False)
    assert read_database_status(absent) == {
        "state": "unavailable", "source": "probe", "reason": "not writable",
    }
    monkeypatch.setattr(database_status.os, "access", real_access)

    # Corrupt DB probe.
    corrupt_db = tmp_path / "clawchat" / "corrupt.sqlite"
    corrupt_db.write_bytes(b"corrupt-bytes-not-sqlite")
    corrupt_result = read_database_status(corrupt_db)
    assert corrupt_result["state"] == "unavailable"
    assert corrupt_result["source"] == "probe"
    assert corrupt_result["reason"]

    # Default profile legacy path fallback probe.
    legacy_home = tmp_path / "legacy-home"
    legacy_db = legacy_home / "clawchat.sqlite"
    ClawChatStore(legacy_db).initialize()
    new_db = legacy_home / "clawchat" / "clawchat.sqlite"
    assert read_database_status(new_db) == {"state": "ok", "source": "probe"}
    assert not new_db.exists()

    # Unpublished store must neither write nor delete the status file.
    unpub_db = tmp_path / "unpub" / "clawchat.sqlite"
    unpub_status = database_status_path(unpub_db)
    unpub_status.parent.mkdir(parents=True, exist_ok=True)
    sentinel = json.dumps(
        {"state": "unavailable", "reason": "kept", "failed_at": "2026-01-01T00:00:00Z", "pid": 1}
    )
    unpub_status.write_text(sentinel, encoding="utf-8")

    unpub_store = ClawChatStore(unpub_db)
    unpub_store.initialize()
    assert not unpub_store.unavailable
    assert unpub_status.read_text(encoding="utf-8") == sentinel

    unpub_db2 = tmp_path / "unpub2" / "clawchat.sqlite"
    monkeypatch.setattr(storage, "INIT_RETRY_INITIAL_SECONDS", 60.0)
    monkeypatch.setattr(
        storage.sqlite3,
        "connect",
        lambda *_a, **_kw: (_ for _ in ()).throw(_make_sqlite_error("fail", "SQLITE_CANTOPEN")),
    )
    failing_unpub = ClawChatStore(unpub_db2)
    failing_unpub.initialize()
    assert failing_unpub.unavailable is True
    assert not database_status_path(unpub_db2).exists()
    retry_thread = failing_unpub._retry_thread
    del failing_unpub
    gc.collect()
    if retry_thread is not None:
        _wait_until(lambda: not retry_thread.is_alive(), timeout=2.0)


def test_cli_status_database_probe_exception_does_not_fail_command(cli_status_env, monkeypatch, capsys):
    from clawchat_cli import main

    def boom(_path, **_kwargs):
        raise RuntimeError("placeholder-probe-secret")

    monkeypatch.setattr(database_status, "read_database_status", boom)
    assert main(["status"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["local_database"] == {"error": "RuntimeError"}
    assert "placeholder-probe-secret" not in captured.out
    assert "placeholder-probe-secret" not in captured.err


# ---------------------------------------------------------------------------
# 8. Connection, adapter, and liveware recovery behaviors
# ---------------------------------------------------------------------------


async def test_revoked_refresh_marker_flushes_after_recovery_and_clears(monkeypatch, tmp_path):
    _fast_retry(monkeypatch)
    real_connect = sqlite3.connect
    allow_db = threading.Event()
    db_path = tmp_path / "clawchat" / "revoked.sqlite"

    def gated_connect(path, *args, **kwargs):
        if Path(path) == db_path and not allow_db.is_set():
            raise _make_sqlite_error("readonly", "SQLITE_READONLY")
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", gated_connect)
    store = ClawChatStore(db_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)

    cfg = ClawChatConfig(
        websocket_url="wss://example.invalid/ws",
        token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
        user_id="usr_test_agent",
        owner_user_id="usr_test_owner",
    )
    conn = ClawChatConnection(cfg, on_message=AsyncMock())

    conn._record_refresh_rejection(FAKE_SECRETS["refresh"], permanent_reason="account_deleted")
    assert conn._pending_refresh_rejection[:2] == (FAKE_SECRETS["refresh"], "account_deleted")
    assert await conn._flush_refresh_rejection() is False

    allow_db.set()
    await _async_until(lambda: not store.unavailable)
    assert await conn._flush_refresh_rejection() is True
    assert conn._pending_refresh_rejection is None
    assert store.get_revoked_refresh_fingerprint(
        platform="hermes", account_id="default"
    ) == refresh_token_fingerprint(FAKE_SECRETS["refresh"])

    # Clearing also clears any queued pending rejection.
    conn._pending_refresh_rejection = (FAKE_SECRETS["refresh"], "account_deleted", 1)
    conn._clear_refresh_rejection()
    assert conn._pending_refresh_rejection is None


async def test_persist_refresh_rejection_queues_pending_on_failure(monkeypatch, tmp_path):
    fake_store = SimpleNamespace(
        unavailable=True,
        mark_revoked_refresh_token=Mock(return_value=False),
    )
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: fake_store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)

    cfg = ClawChatConfig(
        websocket_url="wss://example.invalid/ws",
        token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
        user_id="usr_test_agent",
        owner_user_id="usr_test_owner",
    )
    conn = ClawChatConnection(cfg, on_message=AsyncMock())
    assert await conn._persist_refresh_rejection(FAKE_SECRETS["refresh"], permanent_reason="revoked") is True
    assert conn._pending_refresh_rejection[:2] == (FAKE_SECRETS["refresh"], "revoked")

    fake_store.unavailable = False
    fake_store.mark_revoked_refresh_token = Mock(return_value=True)
    assert await conn._flush_refresh_rejection() is True
    assert conn._pending_refresh_rejection is None
    fake_store.mark_revoked_refresh_token.assert_called_once()


async def test_ready_without_database_reconnects_once_after_recovery(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(connection, "ACTIVATION_CREDENTIAL_POLL_INTERVAL_SECONDS", 0.01)
    fake_store = SimpleNamespace(
        unavailable=True,
        unavailable_reason="OperationalError/SQLITE_READONLY",
        get_activation_credentials=lambda **_kw: None,
    )
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: fake_store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)

    cfg = ClawChatConfig(
        websocket_url="wss://example.invalid/ws",
        token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
        user_id="usr_test_agent",
        owner_user_id="usr_test_owner",
        reliable_delivery_v2=False,
    )
    conn = ClawChatConnection(cfg, on_message=AsyncMock())
    ws = _FakeWS({})
    conn._ws = ws
    conn._pending_connect_id = "req-1"
    conn._hello_wait = asyncio.get_running_loop().create_future()

    await conn._maybe_finish_handshake(
        {"event": "hello-ok", "trace_id": "req-1", "payload": {}}
    )
    assert conn._state == ConnectionState.READY
    assert conn._ready_without_database_ws is ws

    with caplog.at_level(logging.INFO, logger="clawchat_gateway.connection"):
        watch_task = asyncio.create_task(conn._watch_activation_credentials())
        await asyncio.sleep(0.025)
        assert ws.closed is False

        fake_store.unavailable = False
        await asyncio.wait_for(watch_task, timeout=2.0)

    assert ws.closed is True
    assert conn._ready_without_database_ws is None
    assert "local_database_recovered" in caplog.text


@pytest.mark.parametrize("raises", [False, True])
async def test_failed_recheck_does_not_mark_a_later_drop_as_planned(monkeypatch, tmp_path, raises):
    monkeypatch.setattr(connection, "ACTIVATION_CREDENTIAL_POLL_INTERVAL_SECONDS", 0.01)
    fake_store = SimpleNamespace(unavailable=False)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: fake_store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    conn = ClawChatConnection(
        ClawChatConfig(websocket_url="wss://example.invalid/ws"), on_message=AsyncMock(),
    )
    conn._ws = conn._ready_without_database_ws = _FakeWS({})
    conn._state = ConnectionState.READY
    checked = asyncio.Event()

    async def unreadable(**_kwargs):
        checked.set()
        if raises:
            raise RuntimeError("socket close failed")
        return "unreadable"

    monkeypatch.setattr(conn, "_recheck_activation_source", unreadable)
    watch = asyncio.create_task(conn._watch_activation_credentials())
    await asyncio.wait_for(checked.wait(), 2.0)
    await asyncio.sleep(0)
    assert conn._database_recovery_reconnect is False
    assert conn._ready_without_database_ws is conn._ws
    watch.cancel()
    await asyncio.gather(watch, return_exceptions=True)


async def test_recheck_activation_source_does_not_revoke_when_store_unavailable(monkeypatch, tmp_path):
    fake_store = SimpleNamespace(
        unavailable=True,
        unavailable_reason="OperationalError/SQLITE_READONLY",
        get_activation_credentials=lambda **_kw: None,
    )
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: fake_store)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)

    cfg = ClawChatConfig(
        websocket_url="wss://example.invalid/ws",
        token=FAKE_SECRETS["access"],
        refresh_token=FAKE_SECRETS["refresh"],
        user_id="usr_test_agent",
        owner_user_id="usr_test_owner",
    )
    conn = ClawChatConnection(cfg, on_message=AsyncMock())
    conn._using_activation_db_credentials = True
    revoke = AsyncMock()
    monkeypatch.setattr(conn, "_revoke_activation_credentials", revoke)

    result = await conn._recheck_activation_source()
    assert result == "unreadable"
    revoke.assert_not_awaited()
    assert conn._auth_failed is False


async def test_liveware_sample_defers_without_bootstrap_when_store_unavailable(tmp_path, caplog):
    init_calls = 0

    class _UnavailableStore:
        unavailable = True
        unavailable_reason = "OperationalError/SQLITE_READONLY"

        def initialize(self) -> None:
            nonlocal init_calls
            init_calls += 1

        def get_liveware_sample(self, **_kw):
            raise AssertionError("must not read liveware_sample row while unavailable")

    deps = liveware_sample.LivewareSampleDeps(
        platform="hermes",
        account_id="default",
        enabled=True,
        store=_UnavailableStore(),
        sample_root=tmp_path / "sample",
        resolve_token=lambda: FAKE_SECRETS["access"],
        resolve_liveware_path=lambda: None,
        list_apps=AsyncMock(return_value={"apps": []}),
        register_app=AsyncMock(),
        notify_owner=AsyncMock(return_value=True),
    )
    supervisor = liveware_sample.LivewareSampleSupervisor(deps)
    bootstrap = AsyncMock()
    supervisor._bootstrap = bootstrap  # type: ignore[method-assign]

    with caplog.at_level(logging.INFO):
        await supervisor._start_attempt(0)

    assert init_calls == 1
    bootstrap.assert_not_awaited()
    assert supervisor._is_idle() is True
    assert "local database unavailable" in caplog.text


async def test_adapter_request_wakes_rerun_on_next_ready_after_store_recovers():
    adapter = adapter_module.ClawChatAdapter.__new__(adapter_module.ClawChatAdapter)
    adapter._clawchat_config = ClawChatConfig(websocket_url="wss://example.invalid/ws", tool_grants="on")
    adapter._account_id = lambda: "default"
    adapter._request_wake_tasks = set()
    adapter._request_wake_recovery_pending = False
    adapter._history = None
    adapter._widget_target_cache = {}
    adapter._auth_failed = False
    adapter._group_settings_ready = asyncio.Event()
    adapter._connection = SimpleNamespace(config=adapter._clawchat_config)
    adapter._schedule_owner_metadata_refresh = Mock()
    adapter._schedule_activation_bootstrap = Mock()
    adapter._schedule_liveware_sample = Mock()
    adapter._schedule_memory_migration_hint = Mock()
    adapter._spawn_group_settings_refresh = Mock()
    adapter._spawn_permissions_refresh = Mock()
    adapter._schedule_reconnect_conversation_refresh = AsyncMock()

    recover_stale = Mock(return_value=[])
    fake_store = SimpleNamespace(
        unavailable=True,
        unavailable_reason="OperationalError/SQLITE_READONLY",
        recover_stale=recover_stale,
    )
    adapter._store = fake_store

    await adapter._recover_request_wakes()
    assert adapter._request_wake_recovery_pending is True
    recover_stale.assert_not_called()

    fake_store.unavailable = False
    await adapter._on_state_change(ConnectionState.READY)
    await _async_until(lambda: recover_stale.called)
    assert adapter._request_wake_recovery_pending is False
    recover_stale.assert_called_once_with(account_id="default")


# ---------------------------------------------------------------------------
# 9. Migration splitter matches executescript across all MIGRATIONS
# ---------------------------------------------------------------------------


def test_split_sql_statements_matches_executescript_schema(tmp_path):
    db_split = tmp_path / "split.sqlite"
    db_script = tmp_path / "script.sqlite"

    conn_split = sqlite3.connect(db_split, isolation_level=None)
    try:
        for version, name, sql in MIGRATIONS:
            conn_split.execute("BEGIN IMMEDIATE")
            for stmt in _split_sql_statements(sql):
                conn_split.execute(stmt)
            conn_split.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, 1),
            )
            conn_split.execute("COMMIT")
        split_master = conn_split.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    finally:
        conn_split.close()

    conn_script = sqlite3.connect(db_script)
    try:
        for version, name, sql in MIGRATIONS:
            conn_script.executescript(
                f"BEGIN;\n{sql}\n"
                f"INSERT INTO schema_migrations(version, name, applied_at) VALUES ({version}, '{name}', 1);\n"
                "COMMIT;"
            )
        script_master = conn_script.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    finally:
        conn_script.close()

    assert split_master == script_master
    assert any(row[0] == "trigger" and row[1] == "clawchat_history_position_insert" for row in split_master)

    # Trailing non-empty SQL without a final semicolon is also preserved.
    parts = _split_sql_statements("CREATE TABLE t(a INT); INSERT INTO t VALUES (1)")
    assert parts == ["CREATE TABLE t(a INT);", "INSERT INTO t VALUES (1)"]
    assert format_db_error_reason(RuntimeError("sensitive detail")) == "RuntimeError"
