import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from clawchat_gateway import task_reports as reports, turn_grants as turns
from test_tool_grants_hook import host, context


@pytest.fixture
def task(tmp_path, host):
    reporter = reports.TaskReports(tmp_path / "reports.sqlite", "usr_agentfixture01", "cas-example", "usr_ownerfixture01", system_test=False)
    snapshot = turns.register_turn(account_id=reporter.account, chat_id="cnv_example", speakers=(reporter.owner,),
        grants={}, session_key="test-task", owner_side=True, owner_verified=True, trigger="owner_dm")
    reporter.bind(snapshot.nonce)
    with host(**context(snapshot)):
        turns.bind_turn(snapshot.nonce, "session", "turn")
        yield reporter, snapshot
    turns.release_turn(snapshot.nonce)
    reporter.unbind(snapshot.nonce)
    reporter.stop()


def plan(state="completed", **kwargs):
    args = {"todos": [{"id": "1", "content": "private placeholder task", "status": state}]}
    reports.post_tool_call(tool_name="todo_list", args=args, result=json.dumps(args),
                          session_id="session", turn_id="turn", status="ok", **kwargs)


def terminal(**kwargs):
    reports.on_session_end(session_id="session", turn_id="turn", completed=True, failed=False, interrupted=False, **kwargs)


def test_plain_reply_and_reading_old_task_list_are_not_tasks(task):
    r, s = task
    reports.post_tool_call(tool_name="todo_list", args={}, result='{"todos":[{"status":"completed"}]}',
                          session_id="session", turn_id="turn", status="ok")
    terminal()
    r.delivered(s.nonce)
    r.finish(s.nonce, "SUCCESS")
    assert r.pending() == []


def test_success_requires_plan_runtime_terminal_and_accepted_result(task):
    r, s = task
    plan("in_progress")
    terminal()
    r.delivered(s.nonce)
    r.finish(s.nonce, "SUCCESS")
    assert r.pending() == []
    plan()
    r.finish(s.nonce, "SUCCESS")
    payload, = r.pending()
    assert payload["status"] == "succeeded" and payload["system_test"] is False
    assert payload["trigger"] == "user"
    assert "private placeholder" not in json.dumps(payload)
    assert "content" not in json.dumps(payload)
    # Same hook and gateway callback replays cannot create a second report.
    plan()
    terminal()
    r.finish(s.nonce, "SUCCESS")
    assert r.pending() == [payload]


def test_no_delivery_or_unknown_host_fields_do_not_become_success(task):
    r, s = task
    plan()
    reports.on_session_end(session_id="session", turn_id="turn", completed=True)
    r.delivered(s.nonce)
    r.finish(s.nonce, "SUCCESS")
    assert not r.pending()


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_non_success_terminal_is_retained_without_effective_use(task, status):
    r, s = task
    plan("in_progress")
    reports.on_session_end(session_id="session", turn_id="turn", completed=False,
                           failed=status == "failed", interrupted=status == "cancelled")
    r.finish(s.nonce, "FAILURE")
    payload, = r.pending()
    assert payload["status"] == status


def test_reports_survive_restart_retry_and_ack_without_cross_account_replay(task):
    r, s = task
    plan(); terminal(); r.delivered(s.nonce); r.finish(s.nonce, "SUCCESS")
    payload, = r.pending()
    restarted = reports.TaskReports(r.path, r.account, r.instance, r.owner, system_test=False)
    assert restarted.pending() == [payload]
    foreign = reports.TaskReports(r.path, "different-agent", r.instance, r.owner)
    assert foreign.pending() == []
    restarted.receipt(payload["task_id"], "retry")
    assert restarted.pending() == [payload]
    restarted.receipt(payload["task_id"], "stored")
    assert restarted.pending() == []


async def test_worker_keeps_report_until_server_receipt_and_fences_account(task):
    r, s = task
    plan(); terminal(); r.delivered(s.nonce); r.finish(s.nonce, "SUCCESS")
    sent = asyncio.Event()
    async def send(frame, **kwargs):
        assert kwargs == {"queue_when_unready": False}
        assert frame["event"] == "agent.task.finished"
        assert "token" not in json.dumps(frame)
        sent.set()
        return True
    r.start(SimpleNamespace(send_frame=send), lambda: r.account)
    await asyncio.wait_for(sent.wait(), 1)
    r.stop()
    assert len(r.pending()) == 1  # Socket-write success is not a database ACK.
    sent.clear()
    r.start(SimpleNamespace(send_frame=send), lambda: "replacement-account")
    await asyncio.sleep(0)
    r.stop()
    assert not sent.is_set()


def test_unbound_or_background_hook_cannot_create_task(task, monkeypatch):
    r, s = task
    monkeypatch.setattr(turns, "lookup_snapshot_for_call", lambda *args: None)
    plan(); terminal(); r.finish(s.nonce, "SUCCESS")
    assert r.pending() == []


async def test_real_adapter_final_send_processing_and_control_receipt(task, monkeypatch):
    from clawchat_gateway.adapter import ClawChatAdapter
    from clawchat_gateway.connection import ConnectionState
    from clawchat_gateway.turn_attachments import delivery_turn
    r, s = task
    a = ClawChatAdapter({})
    a._clawchat_config = replace(a._clawchat_config, user_id=r.account, owner_user_id=r.owner)
    a._task_reports = r
    async def accepted(frame, **kwargs):
        assert kwargs == {"wait_for_ack": True}
        return True
    monkeypatch.setattr(a._connection, "send_frame", accepted)
    plan(); terminal()
    with delivery_turn(s.nonce, r.account, s.chat_id):
        assert await a._send_final_reply_frame({}, s.chat_id, "visible result", task_result=True)
    event = SimpleNamespace(source=SimpleNamespace(message_id=s.nonce,chat_id=s.chat_id), text="work",raw_message={})
    await a.on_processing_complete(event, "SUCCESS")
    payload, = r.pending()
    a._connection._state = ConnectionState.READY
    await a._connection._dispatch_inbound({"version":"2","event":"agent.task.receipt","sender":{"id":"system"},
                                          "payload":{"task_id":payload["task_id"],"state":"stored"}})
    assert r.pending() == []


async def test_receipt_storage_failure_keeps_report_and_chat_active(task, monkeypatch, caplog):
    from clawchat_gateway.adapter import ClawChatAdapter
    r,s=task
    plan();terminal();r.delivered(s.nonce);r.finish(s.nonce,"SUCCESS")
    payload,=r.pending()
    a=ClawChatAdapter({})
    a._clawchat_config=replace(a._clawchat_config,user_id=r.account)
    a._task_reports=r
    def unavailable(*args):
        raise OSError("placeholder-private-database-detail")
    monkeypatch.setattr(r,"receipt",unavailable)
    await a._on_message({"event":"agent.task.receipt","sender":{"id":"system"},"payload":{"task_id":payload["task_id"],"state":"stored"}})
    assert r.pending()==[payload]
    assert "placeholder-private-database-detail" not in caplog.text


def test_old_execution_cannot_write_into_replacement_reporter(task):
    r, s = task
    replacement = reports.TaskReports(r.path, r.account, "other-instance", r.owner)
    assert not replacement.bind(s.nonce)
    plan(); terminal(); r.delivered(s.nonce); r.finish(s.nonce, "SUCCESS")
    assert len(r.pending()) == 1
    assert replacement.pending() == []
    r.unbind(s.nonce)
    plan()
    assert replacement.pending() == []


def test_progress_before_runtime_terminal_does_not_confirm_final_result(task):
    r, s = task
    plan()
    r.delivered(s.nonce)  # Progress accepted while the task was still running.
    terminal()
    r.finish(s.nonce, "SUCCESS")
    assert not r.pending()


@pytest.mark.parametrize("previous", ["", "old-agent"])
async def test_ready_uses_new_connection_identity_before_creating_reporter(task, monkeypatch, previous):
    from clawchat_gateway.adapter import ClawChatAdapter
    from clawchat_gateway.connection import ConnectionState
    a = ClawChatAdapter({})
    a._clawchat_config = replace(a._clawchat_config,user_id=previous)
    a._connection._cfg = replace(a._clawchat_config,user_id="new-agent")
    seen=[]
    tracker=SimpleNamespace(account="new-agent",start=lambda conn,account:seen.append(("start",account())))
    monkeypatch.setattr(reports.TaskReports,"configured",lambda account,store:seen.append(account) or tracker)
    for name in ("_schedule_owner_metadata_refresh","_schedule_activation_bootstrap","_schedule_liveware_sample",
                 "_schedule_memory_migration_hint","_spawn_group_settings_refresh","_spawn_permissions_refresh"):
        monkeypatch.setattr(a,name,lambda *args:None)
    async def noop(): pass
    monkeypatch.setattr(a,"_schedule_reconnect_conversation_refresh",noop)
    await a._on_state_change(ConnectionState.READY)
    assert seen == ["new-agent",("start","new-agent")]


async def test_local_cross_service_delivery_and_retry(task):
    endpoint = os.environ.get("TASK_REPORT_E2E_WS", "")
    if not endpoint:
        pytest.skip("opt-in local authenticated relay/receiver harness")
    assert endpoint.startswith("ws://127.0.0.1:")
    import websockets
    r, s = task
    plan(); terminal(); r.delivered(s.nonce); r.finish(s.nonce,"SUCCESS")
    payload, = r.pending()
    async with websockets.connect(endpoint, additional_headers={"Authorization":"Bearer placeholder-agent-token"}) as ws:
        async def send(frame, **kwargs):
            await ws.send(json.dumps(frame))
            return True
        r.start(SimpleNamespace(send_frame=send),lambda:r.account)
        try:
            receipt = json.loads(await asyncio.wait_for(ws.recv(),10))
            assert receipt["payload"] == {"task_id":payload["task_id"],"state":"stored"}
            r.receipt(**receipt["payload"])
            assert not r.pending()
            # A lost receipt followed by an identical retry is still stored once.
            await send({"version":"2","event":"agent.task.finished","payload":payload})
            receipt = json.loads(await asyncio.wait_for(ws.recv(),10))
            assert receipt["payload"]["state"] == "stored"
        finally:
            r.stop()
