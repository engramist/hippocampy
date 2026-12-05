"""Unit tests for the deterministic pre-capture filler filter."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from campy.brain.brainstem.config import _DEFAULT_CONFIG, apply_env_overrides
from campy.brain.temporal_lobe.observations.entity_resolved import (
    extract_entity_resolved_observations,
    pre_capture_filter_enabled,
    should_skip_pre_capture,
)


def test_flag_defaults_off_and_env_override():
    assert _DEFAULT_CONFIG["observations"]["pre_capture_filter"] is False
    cfg = {"observations": {"pre_capture_filter": False}}
    assert pre_capture_filter_enabled(cfg) is False
    apply_env_overrides(cfg, {"CAMPY_PRE_CAPTURE_FILTER": "1"})
    assert pre_capture_filter_enabled(cfg) is True


def test_skips_bare_acknowledgments_and_generic_tasks():
    assert should_skip_pre_capture("") is True
    assert should_skip_pre_capture("Thanks!") is True
    assert should_skip_pre_capture("Got it.") is True
    assert should_skip_pre_capture("Write a Python function to sort a list of integers.") is True
    assert should_skip_pre_capture("Can you please explain how TCP congestion control works?") is True
    assert should_skip_pre_capture("What is the capital of France?") is True


def test_preserves_personal_and_relational_turns():
    assert should_skip_pre_capture("I bought a new Sony 24-70mm lens yesterday.") is False
    assert should_skip_pre_capture("Can you help me plan my trip to Tokyo next month?") is False
    assert should_skip_pre_capture("Write a birthday message for my sister Sarah.") is False
    assert should_skip_pre_capture("What's the best way to clean my camera lens?") is False
    assert should_skip_pre_capture("Alice's dog started obedience class on Tuesday.") is False
    assert should_skip_pre_capture("You'd be a great counselor!") is False


def test_extract_skips_llm_when_filter_enabled():
    llm = AsyncMock()
    cfg = {"observations": {"entity_resolved_capture": True, "pre_capture_filter": True}}
    n = asyncio.run(
        extract_entity_resolved_observations(
            db=None,
            llm=llm,
            message_id="m1",
            speaker="User",
            speaker_id="c_user",
            text="Can you explain how quicksort works?",
            config=cfg,
        )
    )
    assert n == 0
    llm.complete.assert_not_called()
