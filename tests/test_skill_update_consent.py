"""Verify skill-update consent classification, owner reply sequences, and prompt wording."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from clawchat_gateway import skill_update, turn_grants
from clawchat_gateway.adapter import ClawChatAdapter, build_skill_update_prompt
from clawchat_gateway.inbound import InboundMessage
from clawchat_gateway.terminal_send import clear_clawchat_mention_sender

_VECTORS_PATH = Path(__file__).parent / "fixtures" / "skill_consent_vectors.json"
_CONSENT_CASES = json.loads(_VECTORS_PATH.read_text(encoding="utf-8"))["cases"]


def _vector_id(case: dict[str, str]) -> str:
    label = case["text"] if case["text"] else "<empty>"
    return f"{case['expected']}:{label}"


def _sample_pending(*, with_removal: bool = False) -> skill_update.PendingConsent:
    updates = [
        skill_update.PendingSkillUpdate(
            skill_id="demo-skill",
            current="1.0.0",
            target="1.1.0",
            path="hermes/demo-skill/SKILL.md",
            sha256="a" * 64,
            bytes=128,
        )
    ]
    removals = (
        [skill_update.PendingSkillRemoval(skill_id="retired-skill", current="0.9.0")]
        if with_removal
        else []
    )
    return skill_update.PendingConsent(
        updates=updates,
        owner_user_id="usr_owner",
        chat_id="cnv_owner",
        removals=removals,
    )


def _owner_dm(text: str) -> InboundMessage:
    return InboundMessage(
        chat_id="cnv_owner",
        chat_type="direct",
        sender_id="usr_owner",
        sender_name="Owner",
        text=text,
        raw_message={},
    )


@pytest.fixture
def consent_harness(monkeypatch, tmp_path, clawchat_test_platform):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = ClawChatAdapter({})
    adapter._clawchat_config = replace(
        adapter._clawchat_config,
        user_id="usr_agent",
        owner_user_id="usr_owner",
    )
    apply_update = MagicMock(side_effect=lambda updates: [u.skill_id for u in updates])
    apply_removal = MagicMock(side_effect=lambda removals: [r.skill_id for r in removals])
    hot_register = MagicMock(return_value=[])
    clear_cache = MagicMock(return_value=None)
    send_owner_text = AsyncMock(return_value=True)

    monkeypatch.setattr(skill_update, "apply_skill_update", apply_update)
    monkeypatch.setattr(skill_update, "apply_skill_removal", apply_removal)
    monkeypatch.setattr(skill_update, "hot_register_new_skills", hot_register)
    monkeypatch.setattr(skill_update, "clear_host_skills_index_cache", clear_cache)
    monkeypatch.setattr(adapter, "_send_owner_text", send_owner_text)

    yield SimpleNamespace(
        adapter=adapter,
        apply_update=apply_update,
        apply_removal=apply_removal,
        hot_register=hot_register,
        clear_cache=clear_cache,
        send_owner_text=send_owner_text,
    )
    for key in adapter._grant_sessions:
        turn_grants.release_session(adapter._account_id(), key)
    clear_clawchat_mention_sender(adapter)


@pytest.mark.parametrize(
    ("text", "expected"),
    [(case["text"], case["expected"]) for case in _CONSENT_CASES],
    ids=[_vector_id(case) for case in _CONSENT_CASES],
)
def test_classify_consent_vectors(text: str, expected: str) -> None:
    assert skill_update.classify_consent(text) == expected


def test_consent_vectors_fixture_invariants() -> None:
    texts = [case["text"] for case in _CONSENT_CASES]
    assert len(texts) == len(set(texts))
    assert {case["expected"] for case in _CONSENT_CASES} == {
        "affirm",
        "deny",
        "ambiguous",
    }


@pytest.mark.parametrize("refusal", ["别更新", "不更新", "不同意", "暂不更新"])
async def test_refusal_clears_pending_before_followup_affirm(
    consent_harness, tmp_path, refusal: str
) -> None:
    pending = _sample_pending()
    skill_update.write_pending(pending)
    assert skill_update.pending_path().is_relative_to(tmp_path)

    consumed = await consent_harness.adapter._maybe_consume_skill_update_consent(
        _owner_dm(refusal)
    )
    assert consumed is True
    consent_harness.send_owner_text.assert_awaited_once_with("cnv_owner", "已取消")
    assert skill_update.read_pending() is None
    assert consent_harness.adapter._pending_skill_update is None

    # A later affirmative reply must not apply a canceled update.
    followup_consumed = await consent_harness.adapter._maybe_consume_skill_update_consent(
        _owner_dm("好的")
    )
    assert followup_consumed is False
    consent_harness.apply_update.assert_not_called()
    consent_harness.apply_removal.assert_not_called()
    consent_harness.hot_register.assert_not_called()
    consent_harness.clear_cache.assert_not_called()
    consent_harness.send_owner_text.assert_awaited_once()


@pytest.mark.parametrize("reply", ["更新了什么", "是", "是的", "要"])
async def test_ambiguous_reply_keeps_pending_until_confirmed(
    consent_harness, tmp_path, reply: str
) -> None:
    pending = _sample_pending()
    skill_update.write_pending(pending)
    assert skill_update.pending_path().is_relative_to(tmp_path)

    question_consumed = await consent_harness.adapter._maybe_consume_skill_update_consent(
        _owner_dm(reply)
    )
    assert question_consumed is False
    assert consent_harness.adapter._pending_skill_update == pending
    assert skill_update.read_pending() == pending
    consent_harness.send_owner_text.assert_not_awaited()
    consent_harness.apply_update.assert_not_called()

    confirm_consumed = await consent_harness.adapter._maybe_consume_skill_update_consent(
        _owner_dm("更新")
    )
    assert confirm_consumed is True
    consent_harness.apply_update.assert_called_once_with(pending.updates)
    consent_harness.apply_removal.assert_called_once_with(pending.removals)
    consent_harness.hot_register.assert_called_once_with(pending.updates)
    consent_harness.clear_cache.assert_called_once_with()
    assert consent_harness.adapter._pending_skill_update is None
    assert skill_update.read_pending() is None
    consent_harness.send_owner_text.assert_awaited_once_with(
        "cnv_owner", "✅ 已更新到 v1.1.0"
    )


def test_prompt_reply_words_match_classifier() -> None:
    pending = _sample_pending(with_removal=True)
    prompt = build_skill_update_prompt(pending)
    assert "「demo-skill」" in prompt

    # Inspect only the tail after the reply cue to skip quoted skill names.
    _, sep, reply_clause = prompt.rpartition("回复")
    assert sep == "回复"
    reply_words = re.findall(r"「([^」]+)」", reply_clause)
    assert len(reply_words) == 2
    affirm_word, deny_word = reply_words

    assert skill_update.classify_consent(affirm_word) == "affirm"
    assert skill_update.classify_consent(deny_word) == "deny"
    assert "忽略" in reply_clause
    assert skill_update.classify_consent("忽略") == "deny"
