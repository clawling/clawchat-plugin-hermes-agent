"""Token renewal follows proxy changes made while the gateway keeps running.

Uses the real connection, refresh manager, storage, urllib and websockets
against loopback servers. Tokens live seven days; only the clock is advanced.
"""

import asyncio
import base64
import contextlib
import json
import os
import time
import urllib.request
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from clawchat_gateway import connection, token_refresh
from clawchat_gateway.config import ClawChatConfig
from clawchat_gateway.connection import ClawChatConnection
from clawchat_gateway.storage import get_clawchat_store

DAY = 24 * 60 * 60
WEEK = 7 * DAY


class Clock:
    """Real clocks plus a shared offset, like a laptop left running for weeks."""

    offset = 0.0

    def time(self):
        return time.time() + self.offset

    def monotonic(self):
        return time.monotonic() + self.offset


class Service:
    """Access tokens expire after a week; each refresh token works once."""

    def __init__(self, clock):
        self.clock = clock
        self.serial = 0
        self.refreshes = 0
        self.rejections = 0
        self.accepted = []
        self.sockets = set()
        self.issue()

    def issue(self):
        self.serial += 1
        now = self.clock.time()
        claims = json.dumps({"iat": now, "exp": now + WEEK, "n": self.serial}).encode()
        self.access = f"h.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.s"
        self.refresh = f"placeholder-refresh-{self.serial}"
        self.expires = now + WEEK

    async def websocket(self, ws):
        await ws.send(json.dumps({"event": "connect.challenge", "payload": {"nonce": "test-nonce"}}))
        request = json.loads(await ws.recv())
        reply = {"trace_id": request["trace_id"], "event": "hello-ok", "payload": {}}
        if request["payload"]["token"] != self.access or self.clock.time() >= self.expires:
            self.rejections += 1
            reply |= {"event": "hello-fail", "payload": {"reason": "authentication failed"}}
            await ws.send(json.dumps(reply))
            return
        self.accepted.append(self.serial)
        await ws.send(json.dumps(reply))
        self.sockets.add(ws)
        await ws.wait_closed()
        self.sockets.discard(ws)

    async def http(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        length = next(int(line.split(":")[1]) for line in head.splitlines()
                      if line.lower().startswith("content-length:"))
        body = json.loads(await reader.readexactly(length))
        assert head.startswith("POST /v1/auth/refresh ")
        if body["refresh_token"] == self.refresh:
            self.refreshes += 1
            self.issue()
            answer = {"code": 0, "data": {"access_token": self.access, "refresh_token": self.refresh}}
        else:
            answer = {"code": 10003, "msg": "invalid refresh"}
        raw = json.dumps(answer).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n%s" % (len(raw), raw))
        await writer.drain()
        writer.close()


class Proxy:
    """Forward proxy: CONNECT tunnels and absolute-URI plain HTTP requests."""

    def __init__(self):
        self.requests = []
        self.writers = set()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        self.server.close()
        for writer in tuple(self.writers):
            writer.close()
        await asyncio.sleep(0)

    async def handle(self, reader, writer):
        self.writers.add(writer)
        upstream = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            method, target, _ = head.split(b"\r\n", 1)[0].decode().split(" ")
            self.requests.append(method)
            authority = target if method == "CONNECT" else target.split("/")[2]
            host, port = authority.rsplit(":", 1)
            source, upstream = await asyncio.open_connection(host, int(port))
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                path = "/" + target.split("/", 3)[3]
                upstream.write(head.replace(target.encode(), path.encode(), 1))
            await asyncio.gather(self.pipe(reader, upstream), self.pipe(source, writer))
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            for item in (upstream, writer):
                if item is not None:
                    item.close()
            self.writers.discard(writer)

    @staticmethod
    async def pipe(reader, writer):
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()


async def until(condition, timeout=8):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def set_proxy(monkeypatch, url):
    for name in tuple(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    if url:
        monkeypatch.setenv("http_proxy", url)


@pytest.fixture
async def running(monkeypatch):
    """A gateway already online through a proxy, plus its service and clock."""
    clock = Clock()
    monkeypatch.setattr(token_refresh, "time", clock)
    monkeypatch.setattr(connection, "ACTIVATION_CREDENTIAL_POLL_INTERVAL_SECONDS", 0.02)
    # Start as a fresh process does: nothing has used urllib yet.
    monkeypatch.setattr(urllib.request, "_opener", None)
    service = Service(clock)
    http = await asyncio.start_server(service.http, "127.0.0.1", 0)
    async with Proxy() as proxy, serve(service.websocket, "127.0.0.1", 0) as ws, http:
        set_proxy(monkeypatch, proxy.url)
        identity = {"user_id": "placeholder-user", "owner_user_id": "placeholder-owner"}
        get_clawchat_store().upsert_activation(
            platform="hermes", account_id="default", conversation_id="placeholder-conversation",
            access_token=service.access, refresh_token=service.refresh,
            device_id="placeholder-device", **identity,
        )
        conn = ClawChatConnection(ClawChatConfig(
            websocket_url=f"ws://127.0.0.1:{ws.sockets[0].getsockname()[1]}",
            base_url=f"http://127.0.0.1:{http.sockets[0].getsockname()[1]}",
            token=service.access, refresh_token=service.refresh,
            reconnect_initial_delay_ms=10, reconnect_max_delay_ms=50, **identity,
        ), on_message=lambda frame: None)
        await conn.start()
        try:
            await until(lambda: conn.is_ready)
            yield SimpleNamespace(conn=conn, service=service, clock=clock, proxy=proxy)
        finally:
            await conn.stop()


async def renew(run):
    """Advance to just before expiry and wait for the online renewal."""
    serial = run.service.serial
    run.clock.offset = run.service.expires - time.time() - 60 * 60
    await until(lambda: serial + 1 in run.service.accepted and run.conn.is_ready)


async def switch_proxy(run, monkeypatch, url):
    """Stop the first proxy, apply the new setting and wait for the reconnect."""
    count = len(run.service.accepted)
    await run.proxy.close()
    set_proxy(monkeypatch, url)
    # websockets 13/14 connect directly, so losing the proxy does not drop them.
    for ws in tuple(run.service.sockets):
        await ws.close()
    await until(lambda: len(run.service.accepted) > count and run.conn.is_ready)


@pytest.mark.parametrize("renewals", [1, 3])
@pytest.mark.parametrize("expired", [False, True], ids=["online", "rejected"])
async def test_renews_after_proxy_is_turned_off(running, monkeypatch, renewals, expired):
    run = running
    for _ in range(renewals):
        await renew(run)
    assert run.service.refreshes == renewals
    assert run.proxy.requests.count("POST") == renewals

    await switch_proxy(run, monkeypatch, None)

    if expired:
        run.clock.offset += WEEK
        for ws in tuple(run.service.sockets):
            await ws.close()
        await until(lambda: renewals + 2 in run.service.accepted and run.conn.is_ready)
    else:
        await renew(run)
    assert run.service.refreshes == renewals + 1


async def test_renews_through_replaced_proxy(running, monkeypatch):
    run = running
    await renew(run)
    async with Proxy() as replacement:
        await switch_proxy(run, monkeypatch, replacement.url)
        await renew(run)
        assert replacement.requests.count("POST") == 1


async def test_thirteen_weekly_renewals_with_proxy_toggling(running, monkeypatch):
    run = running
    for week in range(13):
        if week == 4:
            await switch_proxy(run, monkeypatch, None)
        await renew(run)
    assert run.service.refreshes == 13
    assert run.service.rejections == 0
