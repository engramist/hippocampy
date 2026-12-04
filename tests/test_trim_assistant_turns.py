"""Unit tests for [retrieval] trim_assistant_turns (default OFF)."""
from __future__ import annotations

from campy.brain.brainstem.config import _DEFAULT_CONFIG, apply_env_overrides
from campy.brain.thalamus.bundle_compiler import asks_about_assistant_words


def test_trim_assistant_turns_default_off_and_env(monkeypatch):
    assert _DEFAULT_CONFIG["retrieval"]["trim_assistant_turns"] is False
    monkeypatch.setenv("CAMPY_TRIM_ASSISTANT_TURNS", "1")
    cfg = apply_env_overrides({"retrieval": {"trim_assistant_turns": False}})
    assert cfg["retrieval"]["trim_assistant_turns"] is True


def test_assistant_words_guard_preserves_assistant_queries():
    assert asks_about_assistant_words("Can you remind me what you suggested in our previous conversation?") is True
    assert asks_about_assistant_words("Where did I buy my new tennis racket from?") is False
