"""
Tests for #609 (B581): 3-state deterministic check_answerable / graph coverage signal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import pytest

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.turn_origin import MESSAGE_URI_PREFIX, stale_age_info
from campy.brain.thalamus.coverage import (
    STATE_EVIDENCE_FOUND,
    STATE_EVIDENCE_STALE,
    STATE_NO_EVIDENCE,
    check_answerable,
    evaluate_bundle_coverage,
    evaluate_results_coverage,
)
from campy.brain.thalamus.tools import TOOL_HANDLERS
from campy.brain.thalamus.tools.capture import notify_turn
from campy.brain.thalamus.tools.retrieval import current_truth


@dataclass
class _FakeSection:
    section_type: str
    content: list[dict] = field(default_factory=list)


@dataclass
class _FakeBundle:
    sections: list[_FakeSection] = field(default_factory=list)
    analysis: dict | None = None


def test_stale_age_info_independent_of_hedge_flag():
    origin = {"volatility": "fast", "occurred_at": "2026-01-01T10:00:00Z"}
    # Even when [freshness] hedge is OFF (default), stale_age_info reports staleness for check_answerable.
    info = stale_age_info(origin, {"freshness": {"hedge": False}}, date(2026, 6, 1))
    assert info is not None
    age, vol, life = info
    assert age == 151
    assert vol == "fast"
    assert life == 60

    # Settled history ("never") is NEVER flagged stale.
    never_origin = {"volatility": "never", "occurred_at": "2020-01-01T10:00:00Z"}
    assert stale_age_info(never_origin, {"freshness": {"hedge": True}}, date(2026, 6, 1)) is None


def test_evaluate_bundle_coverage_three_states():
    # 1. no_evidence
    empty = evaluate_bundle_coverage(_FakeBundle(), "What database do we use?")
    assert empty["state"] == STATE_NO_EVIDENCE
    assert empty["answerable"] is False
    assert empty["stale"] is False
    assert empty["live_evidence_count"] == 0

    # 2. evidence_found_but_stale (only stale items)
    stale_bundle = _FakeBundle(
        sections=[
            _FakeSection(
                "conversation",
                [
                    {
                        "text": "We use Redis for caching.",
                        "score": 0.82,
                        "freshness_stale": {"age_days": 120, "volatility": "fast", "shelf_life_days": 60},
                    }
                ],
            )
        ],
        analysis={"entities": [{"name": "Redis"}]},
    )
    stale_verdict = evaluate_bundle_coverage(stale_bundle, "What cache do we use? (Current date: 2026-06-01)")
    assert stale_verdict["state"] == STATE_EVIDENCE_STALE
    assert stale_verdict["answerable"] is True
    assert stale_verdict["stale"] is True
    assert stale_verdict["stale_evidence_count"] == 1
    assert stale_verdict["fresh_evidence_count"] == 0
    assert "fast" in (stale_verdict["staleness_reason"] or "")
    assert stale_verdict["matched_entities"] == ["Redis"]
    assert stale_verdict["vector_top_score"] == 0.82

    # 3. evidence_found (fresh item present alongside stale item -> evidence_found, not stale-only)
    mixed_bundle = _FakeBundle(
        sections=[
            _FakeSection(
                "conversation",
                [
                    {
                        "text": "Old tool choice",
                        "score": 0.75,
                        "freshness_stale": {"age_days": 120, "volatility": "fast", "shelf_life_days": 60},
                    },
                    {
                        "text": "Current tool choice",
                        "score": 0.91,
                    },
                ],
            )
        ]
    )
    fresh_verdict = evaluate_bundle_coverage(mixed_bundle, "What tool do we use?")
    assert fresh_verdict["state"] == STATE_EVIDENCE_FOUND
    assert fresh_verdict["answerable"] is True
    assert fresh_verdict["stale"] is False
    assert fresh_verdict["fresh_evidence_count"] == 1
    assert fresh_verdict["stale_evidence_count"] == 1


def test_evaluate_results_coverage_three_states():
    # Empty results -> no_evidence
    v0 = evaluate_results_coverage([], "anything?")
    assert v0["state"] == STATE_NO_EVIDENCE

    # Stale mutable message only -> evidence_found_but_stale
    origins = {
        f"{MESSAGE_URI_PREFIX}m1": {
            "volatility": "fast",
            "occurred_at": "2026-01-01T12:00:00Z",
        }
    }
    v1 = evaluate_results_coverage(
        [{"node_id": "m1", "node_type": "Message", "score": 0.78}],
        "What tool do we use? (Current date: 2026-06-01)",
        origins=origins,
    )
    assert v1["state"] == STATE_EVIDENCE_STALE
    assert v1["stale"] is True

    # Settled history ("never") -> evidence_found even 5 years later
    origins_never = {
        f"{MESSAGE_URI_PREFIX}m2": {
            "volatility": "never",
            "occurred_at": "2021-01-01T12:00:00Z",
        }
    }
    v2 = evaluate_results_coverage(
        [{"node_id": "m2", "node_type": "Message", "score": 0.85}],
        "Where did I graduate? (Current date: 2026-06-01)",
        origins=origins_never,
    )
    assert v2["state"] == STATE_EVIDENCE_FOUND
    assert v2["stale"] is False


@pytest.mark.asyncio
async def test_current_truth_and_check_answerable_tool_integration(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        config = {"freshness": {"hedge": False}}

        # Empty store -> no_evidence via both current_truth and check_answerable
        ct_empty = await current_truth({"query": "zephyr_unknown_xyz", "session_id": "s1"}, db, config)
        assert ct_empty["answerability"]["state"] == STATE_NO_EVIDENCE
        assert ct_empty["answerability"]["answerable"] is False

        ca_empty = await check_answerable("zephyr_unknown_xyz", db, config, session_id="s1")
        assert ca_empty["state"] == STATE_NO_EVIDENCE
        assert ca_empty["answerable"] is False

        # Tool is registered in TOOL_HANDLERS and works end-to-end
        assert "check_answerable" in TOOL_HANDLERS
        tool_res = await TOOL_HANDLERS["check_answerable"]({"query": "zephyr_unknown_xyz"}, db, config)
        assert tool_res["state"] == STATE_NO_EVIDENCE

        # Ingest a real user turn and verify evidence_found
        await notify_turn(
            {
                "role": "user",
                "content": "We switched the primary graph store to Oxigraph for local speed.",
                "session_id": "s1",
                "occurred_at": "2026-12-15T10:00:00Z",
            },
            db,
            config,
        )
        ca_found = await check_answerable("Which graph store did we switch to?", db, config, session_id="s1")
        assert ca_found["state"] in (STATE_EVIDENCE_FOUND, STATE_EVIDENCE_STALE)
        assert ca_found["answerable"] is True
        assert ca_found["live_evidence_count"] >= 1
    finally:
        db.close()
