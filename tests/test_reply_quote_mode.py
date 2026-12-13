"""Outbound reply quote policy (`reply_to_mode`) for direct and group chats."""

from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clawchat_gateway.adapter import ClawChatAdapter
from clawchat_gateway.config import ClawChatConfig

AGENT = "usr_agent"
OWNER = "usr_owner"
DM = "cnv_dm"
GROUP = "cnv_group"
CURSOR = " ▉"


def _inbound_frame(
    message_id: str,
    *,
    chat_id: str = DM,
    chat_type: str = "direct",
    text: str = "hello",
) -> dict:
    return {
        "event": "message.send",
        "chat_id": chat_id,
        "chat_type": chat_type,
        "sender": {"id": OWNER, "nick_name": "Owner"},
        "payload": {
            "message_id": message_id,
            "message": {
                "body": {"fragments": [{"kind": "text", "text": text}]},
                "context": {"mentions": [], "reply": None},
            },
        },
    }


def _reply_frames(adapter: ClawChatAdapter) -> list[dict]:
    return [f for f in adapter.frames if f.get("event") == "message.reply"]


def _reply_context(frame: dict) -> dict | None:
    return frame["payload"]["message"]["context"]["reply"]


def _make_adapter(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reply_to_mode: str = "first",
    stream_replies: bool = False,
) -> ClawChatAdapter:
    a = ClawChatAdapter({})
    a._clawchat_config = replace(
        a._clawchat_config,
        user_id=AGENT,
        owner_user_id=OWNER,
        reply_to_mode=reply_to_mode,
        stream_replies=stream_replies,
    )
    a.frames = []

    async def send_frame(frame, *, wait_for_ack=False, **_kw):
        a.frames.append(frame)
        return True

    monkeypatch.setattr(a._connection, "send_frame", send_frame)
    a._group_settings_ready.set()
    a._handle_inbound = AsyncMock()
    a.send_typing = AsyncMock()
    a._handle_owner_forwarded_approval = AsyncMock(return_value=False)
    monkeypatch.setattr(a, "_schedule_profile_sync", lambda coro: coro.close())
    a._known_chat_types[DM] = "direct"
    a._known_chat_types[GROUP] = "group"
    return a


@pytest.fixture
async def make_adapter(monkeypatch: pytest.MonkeyPatch):
    created: list[ClawChatAdapter] = []

    def factory(*, reply_to_mode: str = "first", stream_replies: bool = False) -> ClawChatAdapter:
        a = _make_adapter(
            monkeypatch,
            reply_to_mode=reply_to_mode,
            stream_replies=stream_replies,
        )
        created.append(a)
        return a

    yield factory
    for a in created:
        await a._group_message_coalescer.cancel()


async def test_dm_default_omits_quote_for_latest_inbound(make_adapter):
    adapter = make_adapter()
    await adapter._on_message(_inbound_frame("msg_1", text="first question"))

    result = await adapter.send(DM, "first answer", reply_to="msg_1")
    assert result.success
    replies = _reply_frames(adapter)
    assert len(replies) == 1
    assert _reply_context(replies[0]) is None


async def test_dm_consecutive_turns_omit_quote_each_time(make_adapter):
    adapter = make_adapter()
    await adapter._on_message(_inbound_frame("msg_1", text="turn one"))
    await adapter.send(DM, "answer one", reply_to="msg_1")

    await adapter._on_message(_inbound_frame("msg_2", text="turn two"))
    await adapter.send(DM, "answer two", reply_to="msg_2")

    replies = _reply_frames(adapter)
    assert len(replies) == 2
    assert _reply_context(replies[0]) is None
    assert _reply_context(replies[1]) is None


async def test_dm_interruption_keeps_quote_and_preview(make_adapter):
    adapter = make_adapter()
    await adapter._on_message(_inbound_frame("msg_1", text="first question"))
    await adapter._on_message(_inbound_frame("msg_2", text="follow-up before reply"))

    result = await adapter.send(DM, "replying to first", reply_to="msg_1")
    assert result.success
    replies = _reply_frames(adapter)
    assert len(replies) == 1
    ctx = _reply_context(replies[0])
    assert ctx is not None
    assert ctx["reply_to_msg_id"] == "msg_1"
    assert ctx["reply_preview"] is not None
    assert ctx["reply_preview"]["id"] == OWNER
    assert ctx["reply_preview"]["fragments"] == [{"kind": "text", "text": "first question"}]


async def test_dm_streaming_omits_quote_when_reply_to_still_latest(make_adapter):
    adapter = make_adapter(stream_replies=True)
    await adapter._on_message(_inbound_frame("msg_1", text="stream prompt"))

    first = await adapter.send(DM, "Hello" + CURSOR, reply_to="msg_1")
    await adapter.edit_message(DM, first.message_id, "Hello, world", finalize=True)

    replies = _reply_frames(adapter)
    assert len(replies) == 1
    assert _reply_context(replies[0]) is None


async def test_dm_streaming_keeps_quote_when_user_interrupts_mid_stream(make_adapter):
    adapter = make_adapter(stream_replies=True)
    await adapter._on_message(_inbound_frame("msg_1", text="stream prompt"))

    first = await adapter.send(DM, "Hello" + CURSOR, reply_to="msg_1")
    # User sends another message while the stream is still open.
    await adapter._on_message(_inbound_frame("msg_2", text="by the way"))
    await adapter.edit_message(DM, first.message_id, "Hello, world", finalize=True)

    replies = _reply_frames(adapter)
    assert len(replies) == 1
    ctx = _reply_context(replies[0])
    assert ctx is not None
    assert ctx["reply_to_msg_id"] == "msg_1"
    assert ctx["reply_preview"] is not None
    assert ctx["reply_preview"]["fragments"] == [{"kind": "text", "text": "stream prompt"}]


async def test_dm_stream_interrupted_notice_uses_anchor_at_emit_time(make_adapter):
    adapter = make_adapter(stream_replies=True)
    await adapter._on_message(_inbound_frame("msg_1", text="will fail"))
    first = await adapter.send(DM, "Partial" + CURSOR, reply_to="msg_1")
    await adapter.on_run_failed(DM, "provider error", message_id=first.message_id)

    replies = _reply_frames(adapter)
    assert len(replies) == 1
    assert _reply_context(replies[0]) is None

    await adapter._on_message(_inbound_frame("msg_2", text="will fail after interrupt"))
    second = await adapter.send(DM, "Partial two" + CURSOR, reply_to="msg_2")
    await adapter._on_message(_inbound_frame("msg_3", text="newer message"))
    await adapter.on_run_failed(DM, "provider error", message_id=second.message_id)

    replies = _reply_frames(adapter)
    assert len(replies) == 2
    ctx = _reply_context(replies[1])
    assert ctx is not None
    assert ctx["reply_to_msg_id"] == "msg_2"
    assert ctx["reply_preview"] is not None


async def test_group_default_keeps_quote_for_latest_inbound(make_adapter):
    adapter = make_adapter()
    await adapter._on_message(
        _inbound_frame("grp_1", chat_id=GROUP, chat_type="group", text="group ping")
    )

    result = await adapter.send(GROUP, "group reply", reply_to="grp_1")
    assert result.success
    replies = _reply_frames(adapter)
    assert len(replies) == 1
    ctx = _reply_context(replies[0])
    assert ctx is not None
    assert ctx["reply_to_msg_id"] == "grp_1"
    assert ctx["reply_preview"] is not None


async def test_mode_off_omits_quote_for_dm_interruption_and_group(make_adapter):
    adapter = make_adapter(reply_to_mode="off")
    await adapter._on_message(_inbound_frame("msg_1", text="first"))
    await adapter._on_message(_inbound_frame("msg_2", text="second"))
    await adapter.send(DM, "dm reply", reply_to="msg_1")

    await adapter._on_message(
        _inbound_frame("grp_1", chat_id=GROUP, chat_type="group", text="group ping")
    )
    await adapter.send(GROUP, "group reply", reply_to="grp_1")

    replies = _reply_frames(adapter)
    assert len(replies) == 2
    assert _reply_context(replies[0]) is None
    assert _reply_context(replies[1]) is None


async def test_mode_all_keeps_quote_in_consecutive_dm(make_adapter):
    adapter = make_adapter(reply_to_mode="all")
    await adapter._on_message(_inbound_frame("msg_1", text="one"))
    await adapter.send(DM, "answer one", reply_to="msg_1")

    await adapter._on_message(_inbound_frame("msg_2", text="two"))
    await adapter.send(DM, "answer two", reply_to="msg_2")

    replies = _reply_frames(adapter)
    assert len(replies) == 2
    assert _reply_context(replies[0])["reply_to_msg_id"] == "msg_1"
    assert _reply_context(replies[1])["reply_to_msg_id"] == "msg_2"


async def test_dm_unknown_latest_keeps_quote(make_adapter):
    adapter = make_adapter()
    # No inbound message recorded for DM yet.
    result = await adapter.send(DM, "reply without prior inbound", reply_to="msg_unknown")
    assert result.success
    replies = _reply_frames(adapter)
    assert len(replies) == 1
    ctx = _reply_context(replies[0])
    assert ctx is not None
    assert ctx["reply_to_msg_id"] == "msg_unknown"


async def test_reply_to_mode_property_follows_config_reassignment_and_eviction(make_adapter):
    adapter = make_adapter(reply_to_mode="first")
    assert adapter._reply_to_mode == "first"
    adapter._clawchat_config = replace(adapter._clawchat_config, reply_to_mode="all")
    assert adapter._reply_to_mode == "all"

    await adapter._on_message(_inbound_frame("msg_1", text="tracked"))
    assert adapter._latest_user_message_id_by_chat[DM] == "msg_1"
    adapter._evict_chat_state(DM)
    assert DM not in adapter._latest_user_message_id_by_chat


def test_config_reply_to_mode_default_when_missing(caplog):
    with caplog.at_level(logging.WARNING, logger="clawchat_gateway.config"):
        cfg = ClawChatConfig.from_platform_config(SimpleNamespace(extra={}))
    assert cfg.reply_to_mode == "first"
    assert not caplog.records


def test_config_reply_to_mode_env_overrides_top_and_extra(monkeypatch):
    monkeypatch.setenv("CLAWCHAT_REPLY_TO_MODE", "  ALL ")
    platform_cfg = SimpleNamespace(reply_to_mode="off", extra={"reply_to_mode": "off"})
    cfg = ClawChatConfig.from_platform_config(platform_cfg)
    assert cfg.reply_to_mode == "all"


@pytest.mark.parametrize(
    ("top", "extra_val", "expected"),
    [
        ("off", "all", "off"),
        ("all", "off", "all"),
        (False, "all", "off"),
        ("first", "all", "all"),
        ("first", "off", "off"),
        ("first", False, "off"),
        ("first", "  Off ", "off"),
        ("first", None, "first"),
        (None, "all", "all"),
        (None, False, "off"),
    ],
)
def test_config_reply_to_mode_precedence_and_normalization(top, extra_val, expected, caplog):
    extra = {"reply_to_mode": extra_val} if extra_val is not None or top == "first" else {}
    platform_cfg = SimpleNamespace(extra=extra)
    if top is not None:
        platform_cfg.reply_to_mode = top
    with caplog.at_level(logging.WARNING, logger="clawchat_gateway.config"):
        cfg = ClawChatConfig.from_platform_config(platform_cfg)
    assert cfg.reply_to_mode == expected
    assert not caplog.records


@pytest.mark.parametrize(
    ("env_val", "top", "extra_val"),
    [
        ("bogus", None, None),
        (None, "bogus", None),
        (None, "first", "bogus"),
        (None, "first", True),
        (None, "first", 123),
        (None, "bogus", "all"),
    ],
)
def test_config_reply_to_mode_invalid_warns_and_falls_back_to_first(
    monkeypatch, caplog, env_val, top, extra_val
):
    if env_val is not None:
        monkeypatch.setenv("CLAWCHAT_REPLY_TO_MODE", env_val)
    extra = {} if extra_val is None else {"reply_to_mode": extra_val}
    platform_cfg = SimpleNamespace(extra=extra)
    if top is not None:
        platform_cfg.reply_to_mode = top
    with caplog.at_level(logging.WARNING, logger="clawchat_gateway.config"):
        cfg = ClawChatConfig.from_platform_config(platform_cfg)
    assert cfg.reply_to_mode == "first"
    assert any("reply_to_mode" in record.getMessage() for record in caplog.records)
