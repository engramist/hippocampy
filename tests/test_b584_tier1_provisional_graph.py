"""
Tests for #612 (B584): Isolated Tier-1 provisional named graph for zero-LLM sub-second recency recall.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries.provisional import PROVISIONAL_GRAPH_URI
from campy.brain.hippocampus.provisional_graph import (
    index_turn_provisional,
    prune_provisional_turn,
    query_provisional_recency,
)
from campy.brain.thalamus.tools.capture import notify_turn


@pytest.mark.asyncio
async def test_tier1_provisional_isolation_and_subsecond_recency_recall(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

        # Sub-second zero-LLM Tier-1 indexing of a brand-new turn
        t0 = time.perf_counter()
        res = await index_turn_provisional(
            db,
            "m_recent_1",
            "We just configured Cloudflare Tunnel for the staging gateway.",
            session_id="s1",
            created_at=now - timedelta(seconds=5),
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["indexed"] is True
        assert res["graph"] == PROVISIONAL_GRAPH_URI
        assert "cloudflare" in res["entities"]
        assert elapsed_ms < 250.0  # sub-second zero-LLM write

        # Link a 1-hop provisional neighbor turn (e.g. from high-cosine embedding match)
        await index_turn_provisional(
            db,
            "m_recent_2",
            "The staging ingress certificate expires next Friday.",
            session_id="s1",
            created_at=now - timedelta(seconds=2),
            similar_message_ids=[("m_recent_1", 0.86)],
        )

        # STRICT ISOLATION: default-graph SPARQL queries must see ZERO provisional triples
        default_hits = list(
            db.store.query(
                "PREFIX campy: <https://campy.dev/ns#> "
                "SELECT ?s ?o WHERE { ?s campy:PROVISIONAL_MENTIONS ?o }"
            )
        )
        assert default_hits == []

        # Explicit short-horizon recency recall queries GRAPH <urn:campy:provisional>
        hits = await query_provisional_recency(
            db,
            "What did we just configure for Cloudflare?",
            window_seconds=60,
            now=now,
        )
        uris = [h["message_uri"] for h in hits]
        assert "https://campy.dev/id/Message/m_recent_1" in uris
        assert "https://campy.dev/id/Message/m_recent_2" in uris  # 1-hop neighbor
        assert all(h["provisional"] is True and h["graph"] == PROVISIONAL_GRAPH_URI for h in hits)

        # Pruning after Tier-2 confirmation removes provisional triples cleanly
        await prune_provisional_turn(db, "m_recent_1")
        hits_after = await query_provisional_recency(
            db,
            "What did we just configure for Cloudflare?",
            window_seconds=60,
            now=now,
        )
        assert "https://campy.dev/id/Message/m_recent_1" not in [h["message_uri"] for h in hits_after]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_notify_turn_respects_tier1_provisional_flag(tmp_path):
    db = OxigraphClient(str(tmp_path / "brain.db"))
    try:
        # Default OFF: notify_turn writes zero triples to <urn:campy:provisional>
        await notify_turn(
            {
                "role": "user",
                "content": "Deploying ArgoCD pipeline for staging.",
                "session_id": "s1",
            },
            db,
            {"retrieval": {"tier1_provisional": False}},
        )
        assert await query_provisional_recency(db, "ArgoCD pipeline", window_seconds=300) == []

        # Flag ON: notify_turn populates <urn:campy:provisional> immediately
        await notify_turn(
            {
                "role": "user",
                "content": "Deploying Kubernetes Helm chart for production.",
                "session_id": "s1",
            },
            db,
            {"retrieval": {"tier1_provisional": True}},
        )
        hits = await query_provisional_recency(db, "Kubernetes Helm chart", window_seconds=300)
        assert len(hits) >= 1
    finally:
        db.close()
