"""
Tests for #611 (B583): deterministic Pass-2 SPARQL bridge-entity expansion.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.graph_vote import (
    graph_vote_turns,
    pass2_bridge_expansion_enabled,
    pass2_bridge_turns,
)


@dataclass
class _FakeAnalysis:
    subject_id: str
    anchor_ids: list[str] = field(default_factory=list)
    concepts: list[dict] = field(default_factory=list)
    kind_id: str | None = None
    tie: bool = False
    question: str = ""


def _seed_two_session_bridge_graph(db: OxigraphClient) -> dict[str, str]:
    """Build a 2-session graph where Session 1 mentions SaveMart + RewardsClub,
    and Session 2 mentions only RewardsClub (the bridge entity)."""
    db.write_node("Concept", {"concept_id": "c_user", "text_raw": "User", "archived": False})
    db.write_node("Concept", {"concept_id": "c_savemart", "text_raw": "SaveMart", "archived": False})
    db.write_node("Concept", {"concept_id": "c_rewards", "text_raw": "RewardsClub", "archived": False})
    db.write_node(
        "Concept",
        {"concept_id": "c_kind_store", "text_raw": "store", "kind_scheme": "kind", "archived": False},
    )

    db.write_node(
        "Message",
        {
            "message_id": "m1",
            "role": "user",
            "text_raw": "I joined SaveMart's RewardsClub today.",
            "occurred_at": "2026-03-01T10:00:00Z",
            "created_at": "2026-03-01T10:00:00Z",
            "archived": False,
        },
    )
    db.write_node(
        "Message",
        {
            "message_id": "m2",
            "role": "user",
            "text_raw": "My RewardsClub balance reached $45 today.",
            "occurred_at": "2026-04-01T10:00:00Z",
            "created_at": "2026-04-01T10:00:00Z",
            "archived": False,
        },
    )
    db.write_node(
        "Message",
        {
            "message_id": "m3_kind_only",
            "role": "user",
            "text_raw": "I visited another store downtown.",
            "occurred_at": "2026-04-02T10:00:00Z",
            "created_at": "2026-04-02T10:00:00Z",
            "archived": False,
        },
    )

    db.write_node(
        "Observation",
        {
            "observation_id": "o1",
            "subject_id": "c_user",
            "subject_text": "User",
            "predicate": "did",
            "object_text": "joined SaveMart RewardsClub",
            "text_raw": "User joined SaveMart RewardsClub",
            "archived": False,
        },
    )
    db.write_node(
        "Observation",
        {
            "observation_id": "o2",
            "subject_id": "c_user",
            "subject_text": "User",
            "predicate": "has_attribute",
            "object_text": "RewardsClub balance: $45",
            "text_raw": "User RewardsClub balance: $45",
            "archived": False,
        },
    )
    db.write_node(
        "Observation",
        {
            "observation_id": "o3",
            "subject_id": "c_user",
            "subject_text": "User",
            "predicate": "did",
            "object_text": "visited store",
            "text_raw": "User visited store",
            "archived": False,
        },
    )

    # Wire HAS_SUBJECT, EVIDENCED_BY, OBSERVATION_ABOUT / HAS_OBJECT
    def _u(tbl: str, pk: str) -> str:
        return f"https://campy.dev/id/{tbl}/{pk}"

    db.write_edge("HAS_SUBJECT", _u("Observation", "o1"), _u("Concept", "c_user"))
    db.write_edge("EVIDENCED_BY", _u("Observation", "o1"), _u("Message", "m1"))
    db.write_edge("OBSERVATION_ABOUT", _u("Observation", "o1"), _u("Concept", "c_savemart"))
    db.write_edge("HAS_OBJECT", _u("Observation", "o1"), _u("Concept", "c_rewards"))
    db.write_edge("OBSERVATION_ABOUT", _u("Observation", "o1"), _u("Concept", "c_kind_store"))

    db.write_edge("HAS_SUBJECT", _u("Observation", "o2"), _u("Concept", "c_user"))
    db.write_edge("EVIDENCED_BY", _u("Observation", "o2"), _u("Message", "m2"))
    db.write_edge("HAS_OBJECT", _u("Observation", "o2"), _u("Concept", "c_rewards"))

    db.write_edge("HAS_SUBJECT", _u("Observation", "o3"), _u("Concept", "c_user"))
    db.write_edge("EVIDENCED_BY", _u("Observation", "o3"), _u("Message", "m3_kind_only"))
    db.write_edge("OBSERVATION_ABOUT", _u("Observation", "o3"), _u("Concept", "c_kind_store"))

    return {
        "m1": "https://campy.dev/id/Message/m1",
        "m2": "https://campy.dev/id/Message/m2",
        "m3": "https://campy.dev/id/Message/m3_kind_only",
    }


@pytest.mark.asyncio
async def test_pass2_bridge_expansion_discovers_second_session_turn(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        uris = _seed_two_session_bridge_graph(db)
        analysis = _FakeAnalysis(
            subject_id="c_user",
            concepts=[{"id": "c_savemart", "role": "entity"}],
            question="What is my SaveMart rewards balance?",
        )

        # Pass 1 finds m1 via SaveMart, but misses m2 (which only names RewardsClub)
        cfg_off = {"retrieval": {"graph_vote": True, "pass2_bridge_expansion": False}}
        assert pass2_bridge_expansion_enabled(cfg_off) is False
        pass1 = await graph_vote_turns(db, cfg_off, analysis)
        assert pass1 == [uris["m1"]]
        assert await pass2_bridge_turns(db, cfg_off, analysis, pass1) == []

        # Pass 2 enabled: deterministically traverses RewardsClub bridge to m2,
        # while ignoring kind_scheme="kind" concept c_kind_store (so m3 is NOT pulled).
        cfg_on = {"retrieval": {"graph_vote": True, "pass2_bridge_expansion": True}}
        assert pass2_bridge_expansion_enabled(cfg_on) is True
        pass2 = await pass2_bridge_turns(db, cfg_on, analysis, pass1)
        assert pass2 == [uris["m2"]]
        assert uris["m3"] not in pass2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_pass2_bridge_expansion_skips_deprecated_observations(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        uris = _seed_two_session_bridge_graph(db)
        # Deprecate o2 so m2 should no longer be proposed by Pass 2
        db.write_node(
            "Observation",
            {
                "observation_id": "o2_new",
                "subject_id": "c_user",
                "subject_text": "User",
                "predicate": "has_attribute",
                "object_text": "RewardsClub balance: $0",
                "text_raw": "User RewardsClub balance: $0",
                "archived": False,
            },
        )
        db.write_edge("DEPRECATED_BY", "https://campy.dev/id/Observation/o2", "https://campy.dev/id/Observation/o2_new")

        analysis = _FakeAnalysis(
            subject_id="c_user",
            concepts=[{"id": "c_savemart", "role": "entity"}],
            question="What is my SaveMart rewards balance?",
        )
        cfg_on = {"retrieval": {"graph_vote": True, "pass2_bridge_expansion": True}}
        pass2 = await pass2_bridge_turns(db, cfg_on, analysis, [uris["m1"]])
        assert uris["m2"] not in pass2
    finally:
        db.close()
