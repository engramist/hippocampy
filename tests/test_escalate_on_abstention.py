"""Unit tests for deterministic abstention-triggered escalation."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from campy.brain.brainstem.config import _DEFAULT_CONFIG, apply_env_overrides
from campy.brain.thalamus.answer_checker import (
    apply_abstention_escalation,
    escalate_on_abstention_enabled,
    is_abstention_answer,
)


def test_flag_defaults_off_and_env_override():
    assert _DEFAULT_CONFIG["answer"]["escalate_on_abstention"] is False
    cfg = {"answer": {"escalate_on_abstention": False}}
    assert escalate_on_abstention_enabled(cfg) is False
    apply_env_overrides(cfg, {"CAMPY_ESCALATE_ON_ABSTENTION": "1"})
    assert escalate_on_abstention_enabled(cfg) is True


def test_is_abstention_answer_detection():
    assert is_abstention_answer("") is True
    assert is_abstention_answer("I don't have that information in the provided context.") is True
    assert is_abstention_answer("That is not mentioned in the conversation.") is True
    assert is_abstention_answer("The user bought a Sony 24-70mm lens at Best Buy.") is False


def test_non_abstention_skips_escalation():
    cfg = {
        "llm": {"provider": "openai", "model": "small-8b"},
        "answer": {"escalate_on_abstention": True, "escalation_model": "big-26b"},
    }
    meta: dict = {}
    with patch("campy.brain.thalamus.answer_checker._escalation_client") as mk:
        out = asyncio.run(
            apply_abstention_escalation("She bought it in May 2023.", [{"role": "user", "content": "q"}], cfg, meta)
        )
    assert out == "She bought it in May 2023."
    assert meta["escalated"] is False
    mk.assert_not_called()


def test_abstention_escalates_and_replaces_answer():
    cfg = {
        "llm": {"provider": "openai", "model": "small-8b"},
        "answer": {"escalate_on_abstention": True, "escalation_model": "big-26b", "escalation_max_tokens": 4096},
    }
    fake_client = MagicMock()
    fake_client.achat = AsyncMock(return_value="Downtown sports store.")
    fake_client.last_usage = {"prompt_tokens": 100, "completion_tokens": 10}
    meta: dict = {}
    with patch("campy.brain.thalamus.answer_checker._escalation_client", return_value=fake_client):
        out = asyncio.run(
            apply_abstention_escalation(
                "I don't have that information.", [{"role": "user", "content": "q"}], cfg, meta
            )
        )
    assert out == "Downtown sports store."
    assert meta["escalated"] is True
    assert meta["answer_escalated"] == "Downtown sports store."
    fake_client.achat.assert_awaited_once()
