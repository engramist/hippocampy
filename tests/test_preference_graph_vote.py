"""Unit tests for subject-anchored preference graph vote (thalamus.subject_preference_turns)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from campy.brain.brainstem.config import _DEFAULT_CONFIG, apply_env_overrides
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.graph_vote import (
    graph_vote_turns,
    is_preference_query,
    preference_graph_vote_enabled,
)
from campy.brain.thalamus.question_analysis import QuestionAnalysis


def test_flag_defaults_on_and_env_override():
    assert _DEFAULT_CONFIG["retrieval"]["preference_graph_vote"] is True
    cfg = {"retrieval": {"preference_graph_vote": True}}
    assert preference_graph_vote_enabled(cfg) is True
    apply_env_overrides(cfg, {"CAMPY_PREFERENCE_GRAPH_VOTE": "0"})
    assert preference_graph_vote_enabled(cfg) is False


def test_preference_intent_router():
    assert is_preference_query("Can you suggest a hotel for my trip to Miami?") is True
    assert is_preference_query("Any helpful tips for getting around Tokyo?") is True
    assert is_preference_query("How many fish are in my aquarium?") is False


def test_subject_preference_turns_sparql_excludes_deprecated(tmp_path):
    db = OxigraphClient(tmp_path / "brain.db")
    now = datetime.now(timezone.utc).isoformat()
    db.write_node("Concept", {"concept_id": "c_user", "text_raw": "User", "created_at": now, "archived": False})
    db.write_node("Message", {"message_id": "m_live", "role": "user", "text_raw": "I prefer rooftop pools.", "occurred_at": "2026-01-02T00:00:00Z", "created_at": now, "archived": False})
    db.write_node("Message", {"message_id": "m_old", "role": "user", "text_raw": "I prefer hostels.", "occurred_at": "2026-01-01T00:00:00Z", "created_at": now, "archived": False})
    db.write_node("Observation", {"observation_id": "o_live", "subject_text": "User", "predicate": "prefers", "object_text": "rooftop pools", "polarity": "asserted", "confidence": 0.9, "confidence_low": False, "extraction_method": "llm", "evidence_ref": "m_live", "evidence_start": 0, "evidence_end": 10, "evidence_text": "rooftop", "text_raw": "prefers rooftop pools", "created_at": now, "archived": False})
    db.write_node("Observation", {"observation_id": "o_old", "subject_text": "User", "predicate": "prefers", "object_text": "hostels", "polarity": "asserted", "confidence": 0.9, "confidence_low": False, "extraction_method": "llm", "evidence_ref": "m_old", "evidence_start": 0, "evidence_end": 10, "evidence_text": "hostels", "text_raw": "prefers hostels", "created_at": now, "archived": False})
    cid = "https://campy.dev/id/Concept/c_user"
    o_live = "https://campy.dev/id/Observation/o_live"
    o_old = "https://campy.dev/id/Observation/o_old"
    m_live = "https://campy.dev/id/Message/m_live"
    m_old = "https://campy.dev/id/Message/m_old"
    db.write_edge("HAS_SUBJECT", o_live, cid)
    db.write_edge("EVIDENCED_BY", o_live, m_live)
    db.write_edge("HAS_SUBJECT", o_old, cid)
    db.write_edge("EVIDENCED_BY", o_old, m_old)
    db.write_edge("DEPRECATED_BY", o_old, o_live)

    analysis = QuestionAnalysis(
        question="Can you suggest a hotel for my trip?",
        text="Can you suggest a hotel for my trip",
        subject_id="c_user",
        subject="User",
    )
    cfg = {"retrieval": {"graph_vote": True, "preference_graph_vote": True}}
    turns = asyncio.run(graph_vote_turns(db, cfg, analysis))
    db.close()

    assert len(turns) == 1
    assert turns[0].endswith("/m_live")


def test_aggregation_query_detection():
    from campy.brain.thalamus.bundle_compiler import _is_aggregation_query

    assert _is_aggregation_query("How many rare items do I have in total?") is True
    assert _is_aggregation_query("Which grocery store did I spend the most money at?") is True
    assert _is_aggregation_query("What is my favorite color?") is False
    a_count = QuestionAnalysis(question="How many fish?", text="How many fish", shape="count")
    assert _is_aggregation_query("List my aquariums", a_count) is True
