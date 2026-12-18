"""
Tests for #610 (B582): human-certified node preservation and conflict flagging.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.observations import (
    ObservationDraft,
    certify_node,
    list_certified_conflicts,
    resolve_certified_conflict,
    record_observation,
)


def _seed_user_message(db: OxigraphClient, mid: str, text: str, occurred_at: str) -> None:
    db.write_node(
        "Message",
        {
            "message_id": mid,
            "role": "user",
            "speaker": "User",
            "text_raw": text,
            "occurred_at": occurred_at,
            "created_at": occurred_at,
            "archived": False,
        },
    )


@pytest.mark.asyncio
async def test_certified_observation_preserved_and_conflict_flagged_on_supersede(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        gw = get_gateway(db)
        _seed_user_message(db, "m1", "My primary database is Oxigraph.", "2026-01-10T10:00:00Z")
        _seed_user_message(db, "m2", "My primary database is Postgres.", "2026-06-10T10:00:00Z")

        # Write initial Observation
        r1 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="primary database: Oxigraph",
                polarity="asserted",
                evidence_ref="m1",
                evidence_text="My primary database is Oxigraph.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        assert r1.status == "created"
        oid1 = r1.observation_id

        # Human certifies oid1
        cert = await certify_node(
            gw,
            "Observation",
            oid1,
            certified_by="human_owner",
            certified_at=datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc),
        )
        assert cert["certified_by"] == "human_owner"

        # Direct SPARQL deprecation attempt must be blocked by FILTER NOT EXISTS { ?n campy:certified_at ?_cert }
        await gw.run(
            "observations.mark_superseded",
            oid=oid1,
            by="fake_newer",
            at=datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc),
            reason="replaced",
        )
        row1 = dict((await gw.run("observations.get_observation", oid=oid1))[0])
        assert not row1.get("superseded_by")
        assert row1.get("certified_by") == "human_owner"

        # Automated newer contradicting capture with supersede=True
        r2 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="primary database: Postgres",
                polarity="asserted",
                evidence_ref="m2",
                evidence_text="My primary database is Postgres.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        assert r2.status == "created"
        oid2 = r2.observation_id

        # Certified observation stays live and un-superseded
        row1_after = dict((await gw.run("observations.get_observation", oid=oid1))[0])
        assert not row1_after.get("superseded_by")
        assert row1_after.get("certified_at") is not None

        # Newer candidate is flagged as pending_review conflicting with oid1
        conflicts = await list_certified_conflicts(gw, status="pending_review")
        assert len(conflicts) == 1
        assert conflicts[0]["candidate_id"] == oid2
        assert conflicts[0]["certified_id"] == oid1
        assert conflicts[0]["certified_by"] == "human_owner"
        assert conflicts[0]["conflict_status"] == "pending_review"

        # Resolving the conflict clears it from pending_review
        res = await resolve_certified_conflict(gw, oid2, resolution="resolved_keep_certified")
        assert res["conflict_status"] == "resolved_keep_certified"
        assert await list_certified_conflicts(gw, status="pending_review") == []
        resolved = await list_certified_conflicts(gw, status="resolved_keep_certified")
        assert len(resolved) == 1 and resolved[0]["candidate_id"] == oid2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_uncertified_observation_still_supersedes_normally(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        gw = get_gateway(db)
        _seed_user_message(db, "m1", "My editor is Vim.", "2026-01-10T10:00:00Z")
        _seed_user_message(db, "m2", "My editor is Neovim.", "2026-06-10T10:00:00Z")

        r1 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="editor: Vim",
                polarity="asserted",
                evidence_ref="m1",
                evidence_text="My editor is Vim.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        r2 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="editor: Neovim",
                polarity="asserted",
                evidence_ref="m2",
                evidence_text="My editor is Neovim.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        row1 = dict((await gw.run("observations.get_observation", oid=r1.observation_id))[0])
        assert row1.get("superseded_by") == r2.observation_id
        assert await list_certified_conflicts(gw, status="pending_review") == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_certify_decision_and_constraint(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        gw = get_gateway(db)
        db.write_node("Decision", {"decision_id": "d1", "text_raw": "Use Oxigraph", "archived": False})
        db.write_node("Constraint", {"constraint_id": "c1", "text_raw": "Local-first only", "archived": False})

        res_d = await certify_node(gw, "Decision", "d1", certified_by="dj")
        res_c = await certify_node(gw, "Constraint", "c1", certified_by="dj")
        assert res_d["certified_by"] == "dj"
        assert res_c["certified_by"] == "dj"

        with pytest.raises(ValueError):
            await certify_node(gw, "UnknownType", "x1", certified_by="dj")
    finally:
        db.close()


@pytest.mark.asyncio
async def test_certified_lock_toggle_off_allows_auto_overwrite(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        gw = get_gateway(db)
        _seed_user_message(db, "m1", "My default branch is master.", "2026-01-10T10:00:00Z")
        _seed_user_message(db, "m2", "My default branch is main.", "2026-06-10T10:00:00Z")

        r1 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="default branch: master",
                polarity="asserted",
                evidence_ref="m1",
                evidence_text="My default branch is master.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        await certify_node(gw, "Observation", r1.observation_id, certified_by="dj")

        # When [observations] certified_lock is explicitly disabled, newer capture supersedes normally
        r2 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="default branch: main",
                polarity="asserted",
                evidence_ref="m2",
                evidence_text="My default branch is main.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            config={"observations": {"certified_lock": False}},
            supersede=True,
        )
        row1 = dict((await gw.run("observations.get_observation", oid=r1.observation_id))[0])
        assert row1.get("superseded_by") == r2.observation_id
        assert await list_certified_conflicts(gw, status="pending_review") == []
    finally:
        db.close()
