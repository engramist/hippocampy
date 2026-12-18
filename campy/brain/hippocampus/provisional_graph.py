"""
#612 (B584): Isolated Tier-1 provisional named-graph helper for zero-LLM sub-second recency recall.

Writes lightweight deterministic entity mentions and high-cosine neighbor links
strictly into `GRAPH <urn:campy:provisional>` at `notify_turn` time (<10ms, zero LLM).
Default-graph queries (including `current_truth`) never see provisional triples until
Tier 2 consolidation confirms them.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.graph.queries.provisional import PROVISIONAL_GRAPH_URI
from campy.brain.hippocampus.turn_origin import MESSAGE_URI_PREFIX

_logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_.-]{2,}\b")
_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "were", "been",
    "they", "their", "what", "when", "where", "which", "would", "could", "should",
    "about", "into", "over", "just", "also", "then", "than", "there", "here",
    "your", "you", "our", "are", "was", "not", "but", "can", "will", "did",
    "does", "how", "why", "who", "all", "any", "some", "more", "most", "very",
    "only", "still", "even", "now", "today", "yesterday", "tomorrow", "switched",
    "using", "used", "use", "need", "want", "think", "know", "said", "told",
})


def tier1_provisional_enabled(config: dict | None) -> bool:
    """`[retrieval] tier1_provisional` (default True; env `CAMPY_TIER1_PROVISIONAL=0` turns it off, #612)."""
    return bool(((config or {}).get("retrieval") or {}).get("tier1_provisional", True))


def extract_provisional_entities(text: str | None, *, max_entities: int = 12) -> list[str]:
    """Fast (<1ms) deterministic entity/keyword extractor for Tier-1 provisional indexing."""
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.findall(text):
        low = match.lower().strip("._-")
        if len(low) < 3 or low in _STOPWORDS or low in seen:
            continue
        seen.add(low)
        out.append(low)
        if len(out) >= max_entities:
            break
    return out


def _msg_uri(message_id: str) -> str:
    return message_id if message_id.startswith(MESSAGE_URI_PREFIX) else f"{MESSAGE_URI_PREFIX}{message_id}"


async def index_turn_provisional(
    db: Any,
    message_id: str,
    text: str,
    session_id: str = "unknown",
    *,
    created_at: datetime | None = None,
    similar_message_ids: list[tuple[str, float]] | None = None,
    config: dict | None = None,
) -> dict[str, Any]:
    """Write Tier-1 provisional links for a brand-new turn strictly into <urn:campy:provisional>."""
    if config is not None and not tier1_provisional_enabled(config):
        return {"indexed": False, "entities": [], "similar_links": 0}
    entities = extract_provisional_entities(text)
    if not entities and not similar_message_ids:
        return {"indexed": False, "entities": [], "similar_links": 0}

    gw = get_gateway(db)
    if isinstance(created_at, datetime):
        at = created_at
    elif isinstance(created_at, str) and created_at.strip():
        try:
            s = created_at.strip()
            at = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        except ValueError:
            at = datetime.now(timezone.utc)
    else:
        at = datetime.now(timezone.utc)
    m_uri = _msg_uri(message_id)
    for ent in entities:
        await gw.run(
            "provisional.add_turn_entity",
            m_uri=m_uri,
            entity=ent,
            session_id=session_id or "unknown",
            at=at,
        )

    sim_count = 0
    for neighbor_id, score in similar_message_ids or []:
        if not neighbor_id or neighbor_id == message_id or float(score) < 0.78:
            continue
        await gw.run(
            "provisional.add_similar_turn",
            m1_uri=m_uri,
            m2_uri=_msg_uri(neighbor_id),
            score=float(score),
            at=at,
        )
        sim_count += 1

    return {
        "indexed": True,
        "graph": PROVISIONAL_GRAPH_URI,
        "entities": entities,
        "similar_links": sim_count,
    }


async def query_provisional_recency(
    db: Any,
    query: str,
    *,
    window_seconds: int = 300,
    limit: int = 6,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Explicit short-horizon recency recall strictly from GRAPH <urn:campy:provisional>."""
    entities = extract_provisional_entities(query)
    if not entities:
        return []
    ref_now = now or datetime.now(timezone.utc)
    since = ref_now - timedelta(seconds=max(1, int(window_seconds)))
    gw = get_gateway(db)
    rows = await gw.run("provisional.recent_turns_by_entities", ent_vals=entities, since=since)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows or []:
        m = str(r.get("m") or "")
        if not m or m in seen:
            continue
        seen.add(m)
        out.append({
            "message_uri": m,
            "provisional": True,
            "graph": PROVISIONAL_GRAPH_URI,
            "hop": int(r.get("hop") or 0),
            "provisional_at": r.get("at"),
        })
        if len(out) >= limit:
            break
    return out


async def prune_provisional_turn(db: Any, message_id: str) -> None:
    """Remove Tier-1 provisional triples for a turn after Tier 2 confirms it."""
    gw = get_gateway(db)
    await gw.run("provisional.prune_turn", m_uri=_msg_uri(message_id))
