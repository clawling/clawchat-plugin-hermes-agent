"""Refresh diagnostics report fixed decisions without credential-bearing text."""

import asyncio
import gc
import logging
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.error import URLError

import pytest

from clawchat_gateway import api_client as api, connection
from clawchat_gateway.config import ClawChatConfig
from clawchat_gateway.connection import ClawChatConnection, ConnectionState
from clawchat_gateway.token_refresh import RefreshOutcome

ACCESS = "placeholder-access-secret"
REFRESH = "placeholder-refresh-secret"
USER = "placeholder-user-id"
BASE = "https://api.example.invalid:8443/?key=placeholder-query"
WS = "wss://ws.example.invalid/ws?key=placeholder-query"
MESSAGE = f"{ACCESS} {REFRESH} {USER} {BASE} {WS}"
REJECTION = {"event": "hello-fail", "payload": {"reason": "authentication failed"}}


@pytest.fixture
def conn(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(connection, "hermes_home", lambda: tmp_path)
    monkeypatch.setattr(connection, "hermes_root", lambda: tmp_path)
    monkeypatch.setattr(connection, "get_clawchat_store", lambda: None)
    cfg = ClawChatConfig(
        websocket_url=WS, base_url=BASE, token=ACCESS, refresh_token=REFRESH,
        user_id=USER, owner_user_id="placeholder-owner",
    )
    conn = ClawChatConnection(cfg, on_message=AsyncMock())
    monkeypatch.setattr(conn, "_refresh_device_id", lambda: "placeholder-device")
    conn._refresh_manager = conn._build_refresh_manager()
    conn._refresh_manager._max_transient_retries = 0
    return conn


def records(caplog, event):
    diagnostics = "\n".join(r.getMessage() for r in caplog.records if "action=diagnose" in r.getMessage())
    for secret in (ACCESS, REFRESH, USER, "example.invalid", "placeholder-query", "placeholder-device"):
        assert secret not in diagnostics
    return [r for r in caplog.records if f"clawchat.ws event={event} " in r.message]


def check_skip(caplog, code, trigger="rest"):
    [record] = records(caplog, "refresh_skipped")
    assert f"code={code} trigger={trigger} " in record.message


@pytest.mark.parametrize("code", [
    "installation_superseded", "locks_not_held", "source_suspended", "source_changed",
    "source_revoked", "no_manager", "auth_failed", "no_refresh_token",
    "credentials_changed", "rotation_saved_superseded",
])
async def test_connection_guards(conn, code, monkeypatch, caplog):
    async def late_result(**kwargs):
        if code == "rotation_saved_superseded":
            conn._superseded = True
        else:
            conn._cfg = replace(conn.config, token="placeholder-other")
        return RefreshOutcome("success", "placeholder-rotated", "placeholder-next")

    monkeypatch.setattr(conn._refresh_manager, "refresh", late_result)
    if code == "installation_superseded":
        conn._superseded = True
    elif code == "locks_not_held":
        conn._instance_lock_enforced = True
    elif code == "source_suspended":
        conn._activation_source_suspended = True
    elif code in ("source_changed", "source_revoked"):
        monkeypatch.setattr(conn, "_recheck_activation_source", AsyncMock(return_value=code[7:]))
    elif code == "no_manager":
        conn._refresh_manager = None
    elif code == "auth_failed":
        conn._auth_failed = True
    elif code == "no_refresh_token":
        conn._cfg = replace(conn.config, refresh_token="")
    outcome = await conn.reactive_refresh()
    assert (outcome.status, outcome.code) == ("skipped", code)
    check_skip(caplog, code)


@pytest.mark.parametrize("code", ["no_manager", "no_refresh_token"])
async def test_rejected_without_refresh_still_stops(conn, code, caplog):
    if code == "no_manager":
        conn._refresh_manager = None
    else:
        conn._cfg = replace(conn.config, refresh_token="")
    await conn._maybe_finish_handshake(REJECTION)
    assert conn._stopping and conn._state == ConnectionState.AUTH_FAILED
    check_skip(caplog, code, "hello_fail")


@pytest.mark.parametrize("code", ["no_manager", "no_refresh_token"])
async def test_near_expiry_generic_rejection_reports_skip(conn, code, monkeypatch, caplog):
    monkeypatch.setattr(connection, "is_token_near_expiry", lambda *a, **kw: True)
    if code == "no_manager":
        conn._refresh_manager = None
    else:
        conn._cfg = replace(conn.config, refresh_token="")
    await conn._maybe_finish_handshake({"event": "hello-fail", "payload": {"reason": "other"}})
    assert not conn._stopping
    check_skip(caplog, code, "hello_fail")


@pytest.mark.parametrize("code,reason", [
    ("not_due", "nonce mismatch"),
    ("auth_unavailable", "remote auth service unavailable"),
    ("credentials_changed", "authentication failed"),
])
async def test_rejection_without_refresh_reports_why(conn, code, reason, monkeypatch, caplog):
    monkeypatch.setattr(connection, "is_token_near_expiry", lambda *a, **kw: False)
    refresh = AsyncMock()
    monkeypatch.setattr(conn._refresh_manager, "refresh", refresh)
    if code == "credentials_changed":
        monkeypatch.setattr(conn, "_connection_credentials_current", lambda: False)
    for _ in range(2):
        await conn._maybe_finish_handshake({"event": "hello-fail", "payload": {"reason": reason}})
    refresh.assert_not_awaited()
    assert not conn._stopping
    check_skip(caplog, code, "hello_fail")


@pytest.mark.parametrize("change", ["credentials", "superseded"])
async def test_ownership_lost_while_logging_blocks_the_request(conn, change, monkeypatch, caplog):
    urlopen = Mock()
    monkeypatch.setattr(api, "urlopen", urlopen)
    log = conn._log_diagnostic

    def slow_log(event, **fields):
        log(event, **fields)
        if event == "refresh_request_started":
            if change == "credentials":
                conn._cfg = replace(conn.config, refresh_token="placeholder-other")
            else:
                conn._superseded = True

    monkeypatch.setattr(conn, "_log_diagnostic", slow_log)
    client = conn._build_refresh_client()
    with pytest.raises(api.ClawChatApiError if change == "credentials" else api.RefreshSkipped):
        await client.auth_refresh(refresh_token=REFRESH, device_id="placeholder-device")
    urlopen.assert_not_called()
    assert len(records(caplog, "refresh_request_started")) == 1
    assert not records(caplog, "refresh_request_failed")


@pytest.mark.parametrize("due", [True, False])
@pytest.mark.parametrize("code", ["source_suspended", "no_manager", "no_refresh_token"])
async def test_proactive_skip_is_reported_only_when_due(conn, code, due, monkeypatch, caplog):
    monkeypatch.setattr(connection, "is_token_near_expiry", lambda *a, **kw: due)
    if code == "source_suspended":
        conn._activation_source_suspended = True
    elif code == "no_manager":
        conn._refresh_manager = None
    else:
        conn._cfg = replace(conn.config, refresh_token="")
    await conn._maybe_proactive_refresh()
    if due:
        check_skip(caplog, code, "proactive")
    else:
        assert not records(caplog, "refresh_skipped")


@pytest.mark.parametrize("trigger", ["startup", "activation", "proactive", "hello_fail", "rest"])
async def test_min_interval_reports_caller(conn, trigger, monkeypatch, caplog):
    monkeypatch.setattr(conn, "_wait_for_instance_locks", AsyncMock(return_value=True))
    manager = conn._refresh_manager
    manager._last_attempt_token = ACCESS
    manager._last_attempt_at = manager._monotonic()
    monkeypatch.setattr(connection, "is_token_near_expiry", lambda *a, **kw: True)
    if trigger == "startup":
        async def stop():
            conn._stopping = True
        monkeypatch.setattr(conn, "_run_one_connection", stop)
        await conn._supervisor()
    elif trigger == "activation":
        credentials = connection.ActivationCredentials(USER, "placeholder-owner", ACCESS, REFRESH)
        conn._store = SimpleNamespace(
            get_activation_credentials=lambda **kw: credentials,
            get_revoked_refresh_fingerprint=lambda **kw: None,
        )
        assert await conn._wait_for_activation_credentials()
    elif trigger == "proactive":
        await conn._maybe_proactive_refresh()
    elif trigger == "hello_fail":
        await conn._maybe_finish_handshake(REJECTION)
    else:
        await conn.reactive_refresh()
    check_skip(caplog, "min_interval", trigger)


@pytest.mark.parametrize("code", ["no_refresh_token", "rejected_pair", "discarded", "refresh_skipped"])
async def test_manager_skip_codes(conn, code, monkeypatch, caplog):
    manager = conn._refresh_manager
    if code == "no_refresh_token":
        # The connection normally catches the missing token before the manager.
        result = await manager.refresh(access_token=ACCESS, refresh_token=None)
        monkeypatch.setattr(manager, "refresh", AsyncMock(return_value=result))
    elif code == "rejected_pair":
        manager.latch_adopted_permanent(ACCESS, REFRESH)
    else:
        error = (api.RefreshSkipped("installation_superseded", MESSAGE) if code == "refresh_skipped"
                 else api.ClawChatApiError("auth", MESSAGE, code=10003))
        client = SimpleNamespace(auth_refresh=AsyncMock(side_effect=error))
        monkeypatch.setattr(manager, "_build_client", lambda: client)
        monkeypatch.setattr(manager, "_persist_rejection", AsyncMock(return_value=False))
    outcome = await conn.reactive_refresh()
    assert (outcome.status, outcome.code) == ("skipped", code)
    check_skip(caplog, code)


async def test_unrecognized_skip_code_and_error_are_never_displayed(conn, monkeypatch, caplog):
    result = RefreshOutcome("skipped", code=MESSAGE, error=MESSAGE)
    monkeypatch.setattr(conn._refresh_manager, "refresh", AsyncMock(return_value=result))
    await conn._maybe_finish_handshake(REJECTION)
    check_skip(caplog, "unknown", "hello_fail")


@pytest.mark.parametrize("bypass", [True, False])
async def test_worker_logs_before_request_and_reports_reason(conn, monkeypatch, caplog, bypass):
    import websockets.uri

    def connect(url, *, proxy=True):
        raise AssertionError("unexpected socket")

    proxy_url = "http://proxy.example.invalid:8080/?key=placeholder-query"
    monkeypatch.setattr(connection, "_ws_connect_impl", connect)
    monkeypatch.setattr(websockets.uri, "get_proxy", lambda uri: proxy_url if bypass else None, raising=False)
    proxies = {"https": proxy_url, "no": "api.example.invalid:8443" if bypass else ""}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)
    monkeypatch.setattr(urllib.request, "proxy_bypass",
                        lambda host: urllib.request.proxy_bypass_environment(host, proxies))
    calls = []

    def fail(*args, **kwargs):
        calls.append((threading.get_ident(), "event=refresh_request_started " in caplog.text))
        raise URLError(ConnectionRefusedError(MESSAGE))

    monkeypatch.setattr(api, "urlopen", fail)
    assert (await conn.reactive_refresh()).status == "transient"
    [started] = records(caplog, "refresh_request_started")
    [failed] = records(caplog, "refresh_request_failed")
    assert calls == [(started.thread, True)]
    assert started.thread == failed.thread != threading.get_ident()
    assert ("proxy=no ws_proxy=yes" if bypass else "proxy=yes ws_proxy=no") in started.message
    assert "type=ConnectionRefusedError " in failed.message


def test_proxy_diagnostic_follows_current_settings(monkeypatch):
    # An opener cached by other code in the process does not route our requests.
    handler = urllib.request.ProxyHandler({"https": "http://proxy.example.invalid"})
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(handler))
    proxies = {}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    assert connection._refresh_proxy(BASE) == "no"
    proxies["https"] = "http://proxy.example.invalid"
    assert connection._refresh_proxy(BASE) == "yes"
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: True)
    assert connection._refresh_proxy(BASE) == "no"


async def test_failed_proxy_checks_do_not_block_worker_and_failures_are_counted(conn, caplog, monkeypatch):
    now = [0.0]
    conn._diagnostic_limiter = connection._DiagnosticLimiter(lambda: now[0])
    monkeypatch.setattr(urllib.request, "getproxies", Mock(side_effect=ValueError(MESSAGE)))
    monkeypatch.setattr(connection, "_ws_connect_impl", None)
    monkeypatch.setattr(api, "urlopen", Mock(side_effect=TimeoutError(MESSAGE)))
    client = conn._build_refresh_client()
    for instant in (0, 1, 299.99, 300):
        now[0] = instant
        with pytest.raises(api.ClawChatApiError):
            await client.auth_refresh(refresh_token=REFRESH, device_id="placeholder-device")
    first, second = records(caplog, "refresh_request_failed")
    assert "type=TimeoutError suppressed=0" in first.message
    assert "type=TimeoutError suppressed=2" in second.message
    assert "proxy=unknown ws_proxy=unknown" in records(caplog, "refresh_request_started")[0].message


def test_distinct_triggers_and_types_do_not_hide_each_other(conn, caplog):
    for trigger in ("rest", "hello_fail", "rest"):
        conn._log_diagnostic("refresh_skipped", code="min_interval", trigger=trigger)
    for name in ("TimeoutError", "SSLError"):
        conn._log_diagnostic("refresh_request_failed", code="error", type=name)
    assert len(records(caplog, "refresh_skipped")) == 2
    assert len(records(caplog, "refresh_request_failed")) == 2


def test_limiter_serializes_same_key_and_separates_codes():
    now = [1.0]
    limiter = connection._DiagnosticLimiter(lambda: now[0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(lambda _: limiter.take("event", "code"), range(32)))
    assert counts.count(0) == 1 and counts.count(None) == 31
    assert limiter.take("other", "code") == limiter.take("event", "other") == 0
    now[0] += 300
    assert limiter.take("event", "code") == 31
    for index in range(1000):
        limiter.take("event", str(index))
    assert len(limiter._windows) <= 256


@pytest.mark.parametrize("stage", ["device", "client", "submit", "cancelled"])
async def test_attempt_errors_propagate(conn, stage, monkeypatch, caplog):
    error = asyncio.CancelledError(MESSAGE) if stage == "cancelled" else RuntimeError(MESSAGE)
    if stage == "device":
        monkeypatch.setattr(conn._refresh_manager, "_device_id_provider", Mock(side_effect=error))
    elif stage == "client":
        monkeypatch.setattr(conn, "_build_refresh_client", Mock(side_effect=error))
    else:
        monkeypatch.setattr(asyncio, "to_thread", AsyncMock(side_effect=error))
    with pytest.raises(type(error)):
        await conn.reactive_refresh()
    gc.collect()
    assert "never retrieved" not in caplog.text
    [record] = records(caplog, "refresh_attempt_error")
    if stage == "cancelled":
        assert "code=cancelled " in record.message and "type=" not in record.message
    else:
        assert "type=RuntimeError " in record.message
    assert not records(caplog, "refresh_request_started")


@pytest.mark.parametrize("reason", [
    "stopping", "source_changed", "source_revoked", "source_suspended",
    "database_recovery", "not_ready", "cancelled", "error",
])
async def test_watch_exits(conn, reason, monkeypatch, caplog):
    conn._state = ConnectionState.READY
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None]))

    async def recheck(**kwargs):
        if reason == "cancelled":
            raise asyncio.CancelledError(MESSAGE)
        if reason == "error":
            raise ValueError(MESSAGE)
        if reason == "source_suspended":
            conn._activation_source_suspended = True
            return "unreadable"
        if reason == "not_ready":
            conn._state = ConnectionState.DISCONNECTED
        return reason.removeprefix("source_") if reason.startswith("source_") else "ok"

    monkeypatch.setattr(conn, "_recheck_activation_source", recheck)
    if reason == "stopping":
        conn._stopping = True
    if reason == "database_recovery":
        conn._ready_without_database_ws = object()
        monkeypatch.setattr(conn, "_reconnect_after_database_recovery", AsyncMock(return_value=True))
    if reason in ("cancelled", "error"):
        with pytest.raises(asyncio.CancelledError if reason == "cancelled" else ValueError):
            await conn._watch_activation_credentials()
    else:
        await conn._watch_activation_credentials()
    [record] = records(caplog, "credential_watch_exited")
    assert f"reason={reason} " in record.message
    if reason == "error":
        assert "type=ValueError " in record.message
