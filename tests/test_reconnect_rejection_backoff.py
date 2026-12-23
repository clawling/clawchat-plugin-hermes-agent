"""Drive the supervisor without a socket or wall-clock delays."""

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clawchat_gateway import connection
from clawchat_gateway.config import ClawChatConfig
from clawchat_gateway.connection import ClawChatConnection, ConnectionState
from clawchat_gateway.token_refresh import RefreshOutcome


@pytest.fixture
def conn(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=connection.logger.name)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: None)
    cfg = ClawChatConfig(
        websocket_url="wss://example.invalid/ws", token="placeholder-access",
        refresh_token="placeholder-refresh", user_id="placeholder-user",
        owner_user_id="placeholder-owner", reconnect_jitter_ratio=0,
    )
    conn = ClawChatConnection(cfg, on_message=AsyncMock())
    conn._refresh_manager = SimpleNamespace(refresh=AsyncMock())
    return conn


async def drive(conn, monkeypatch, events):
    remaining = list(events)
    delays = []

    async def run():
        event = remaining.pop(0)
        if event.startswith("stable"):
            await conn._set_state(ConnectionState.READY)
            conn._reset_reconnect_count_after_stable_ready(conn._attempt)
        if event in ("reject", "refresh"):
            await conn._set_state(ConnectionState.HANDSHAKING)
            conn._refresh_manager.refresh.return_value = (
                RefreshOutcome("success", "placeholder-new-access", "placeholder-new-refresh")
                if event == "refresh" else RefreshOutcome("skipped", error="min interval not elapsed")
            )
            await conn._maybe_finish_handshake({
                "event": "hello-fail", "payload": {"reason": "authentication failed"},
            })
        if event.endswith("pending_error"):
            conn._refresh_pending_reconnect = True
        if event.endswith("error"):
            raise OSError("disconnected")
        if event.startswith("stable_4"):
            conn._last_close_code = int(event.split("_")[1])

    async def sleep(delay):
        delays.append(delay)
        if not remaining:
            conn._stopping = True

    monkeypatch.setattr(conn, "_run_one_connection", run)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    try:
        await conn._supervisor()
    finally:
        await conn.stop()
    return delays


RAMP = [0.5, 1, 2, 4, 8, 15, 15]


async def test_stable_then_rejected_until_stable_again(conn, monkeypatch, caplog):
    events = ["stable"] + ["reject"] * 6 + ["stable", "reject"]
    assert await drive(conn, monkeypatch, events) == RAMP + [0.5, 1]
    assert conn._refresh_manager.refresh.await_count == 7
    assert "event=backoff_reset " in caplog.text and "reason=stable_ready" in caplog.text


@pytest.mark.parametrize("drop", ["stable", "stable_error"])
async def test_stable_drop_resets_accumulated_delay_once(conn, monkeypatch, drop):
    events = ["error"] * 7 + [drop, "error", "error"]
    assert await drive(conn, monkeypatch, events) == RAMP + [0.5, 1, 2]


async def test_stable_reset_restores_retry_budget_only_once(conn, monkeypatch):
    conn._cfg = replace(conn.config, reconnect_max_retries=2)
    events = ["error", "error", "stable_error", "reject", "reject"]
    assert await drive(conn, monkeypatch, events) == [0.5, 1, 0.5, 1]


async def test_refresh_success_resets_without_ready(conn, monkeypatch, caplog):
    assert await drive(conn, monkeypatch, ["reject", "reject", "refresh"]) == [0.5, 1, 0.5]
    assert "reason=token_refreshed" in caplog.text


async def test_exception_ignores_pending_refresh(conn, monkeypatch):
    assert await drive(conn, monkeypatch, ["error", "pending_error", "error"]) == [0.5, 1, 2]


async def test_stable_exception_spends_pending_refresh_too(conn, monkeypatch):
    events = ["error", "error", "stable_pending_error", "reject", "reject"]
    assert await drive(conn, monkeypatch, events) == [0.5, 1, 0.5, 1, 2]


@pytest.mark.parametrize("code", [4001, 4002])
async def test_special_closes_leave_reset_pending(conn, monkeypatch, code):
    delays = await drive(conn, monkeypatch, [f"stable_{code}", "reject", "reject"])
    assert delays[0] >= 60
    assert delays[1:] == [0.5, 1]


async def test_superseded_close_does_not_consume_reset(conn, monkeypatch, caplog):
    async def stop_superseded():
        conn._stopping = True

    monkeypatch.setattr(conn, "_handle_install_superseded", stop_superseded)
    assert await drive(conn, monkeypatch, ["stable_4010"]) == []
    assert conn._stable_ready_reset_done
    assert "event=backoff_reset " not in caplog.text
