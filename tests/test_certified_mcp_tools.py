"""Tests for #610 (B582) certification MCP tools: certify_node, list_certified_conflicts, resolve_certified_conflict."""

from __future__ import annotations

import pytest

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.observations import ObservationDraft, record_observation
from campy.brain.thalamus.tools import TOOL_HANDLERS
from campy.brain.thalamus.tools.certified import (
    certify_node_tool,
    list_certified_conflicts_tool,
    resolve_certified_conflict_tool,
)


def _seed_msg(db: OxigraphClient, mid: str, text: str, occurred_at: str) -> None:
    db.write_node("Message", {
        "message_id": mid,
        "role": "user",
        "speaker": "User",
        "text_raw": text,
        "occurred_at": occurred_at,
        "created_at": occurred_at,
        "archived": False,
    })


@pytest.mark.asyncio
async def test_certification_mcp_tools_end_to_end(tmp_path):
    db = OxigraphClient(str(tmp_path / "cert_mcp.oxi"))
    try:
        assert "certify_node" in TOOL_HANDLERS
        assert "list_certified_conflicts" in TOOL_HANDLERS
        assert "resolve_certified_conflict" in TOOL_HANDLERS

        _seed_msg(db, "m1", "Our primary database is Postgres.", "2026-05-01T10:00:00Z")
        _seed_msg(db, "m2", "Our primary database is MySQL.", "2026-11-01T10:00:00Z")

        r1 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="primary database: Postgres",
                polarity="asserted",
                evidence_ref="m1",
                evidence_text="Our primary database is Postgres.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        oid1 = r1.observation_id

        cert = await certify_node_tool(
            {"node_type": "observation", "query": "production primary database", "certified_by": "operator"},
            db, {},
        )
        assert cert["write_ok"] is True
        assert cert["node_id"] == oid1
        assert cert["certified_by"] == "operator"

        r2 = await record_observation(
            db,
            ObservationDraft(
                subject_text="I",
                predicate="has_attribute",
                object_text="primary database: MySQL",
                polarity="asserted",
                evidence_ref="m2",
                evidence_text="Our primary database is MySQL.",
                speaker="User",
                extraction_method="llm",
                confidence=0.95,
            ),
            supersede=True,
        )
        oid2 = r2.observation_id

        listed = await list_certified_conflicts_tool({"status": "pending_review"}, db, {})
        assert listed["count"] >= 1
        assert any(c.get("candidate_id") == oid2 for c in listed["conflicts"])

        resolved = await resolve_certified_conflict_tool(
            {"candidate_oid": oid2, "resolution": "resolved_keep_certified"},
            db, {},
        )
        assert resolved["write_ok"] is True
        assert resolved["conflict_status"] == "resolved_keep_certified"

        listed_after = await list_certified_conflicts_tool({"status": "pending_review"}, db, {})
        assert not any(c.get("candidate_id") == oid2 for c in listed_after["conflicts"])
    finally:
        db.close()
