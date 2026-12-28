"""
campy/brain/thalamus/graph_compute.py -- Pillar 2 Graph-as-Logic SPARQL computation stage.

Computes subject-anchored distinct counts (`thalamus.subject_computed_count`) and
chronologically ordered Observation timelines (`thalamus.subject_computed_timeline`)
inside Oxigraph SPARQL — never counting, filtering, or sorting rows in Python.

Gated behind `[retrieval] graph_compute` (default False; env `CAMPY_GRAPH_COMPUTE=1`)
until it passes the pre-registered Pillar 2 gate (>= +5.0 pts, p < 0.05 on LongMemEval-S
`multi-session` + `temporal-reasoning`, n=226, zero regression on updates/preferences/abstention).
"""

from __future__ import annotations

import logging
import string
from datetime import datetime
from typing import Any, Optional

from campy.brain.thalamus.graph_vote import is_historical_query, vote_parameters

_logger = logging.getLogger(__name__)
_PUNCT_TABLE = str.maketrans("", "", string.punctuation)

_COUNT_PHRASES = (
    "how many", "total number", "number of", "count of", "how much total",
    "in total", "altogether", "combined",
)
_TEMPORAL_PHRASES = (
    "which came first", "which happened first", "which occurred first",
    "what came first", "what happened first", "in what order", "chronological",
    "how many days", "how many weeks", "how many months", "how long between",
    "how long after", "how long before", "before or after", "earlier or later",
    "first or last", "most recent", "earliest", "latest",
)


def graph_compute_enabled(config: dict | None) -> bool:
    """`[retrieval] graph_compute` (default False; env `CAMPY_GRAPH_COMPUTE=1`)."""
    return bool(((config or {}).get("retrieval") or {}).get("graph_compute", False))


def is_count_query(question: str) -> bool:
    """Router-only check for counting / multi-session aggregation questions."""
    low = (question or "").lower()
    return any(p in low for p in _COUNT_PHRASES)


def is_temporal_order_query(question: str) -> bool:
    """Router-only check for temporal ordering / date-delta questions."""
    low = (question or "").lower()
    tokens = low.translate(_PUNCT_TABLE).split()
    return (
        any(p in low for p in _TEMPORAL_PHRASES)
        or any(t in ("before", "after", "first", "earliest", "latest", "order") for t in tokens)
    )


def _fmt_date(val: Any) -> str:
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    s = str(val or "").strip()
    return s[:10] if len(s) >= 10 else (s or "undated")


async def stage_graph_computed(db, config: dict | None, analysis) -> Optional[dict[str, Any]]:
    """Run subject-anchored SPARQL count + chronological timeline queries and return
    section payload `{content, source_node_ids, token_estimate}`, or None when inapplicable
    or when Oxigraph has 0 matching anchored Observations (never approximates)."""
    if not graph_compute_enabled(config):
        return None
    params = vote_parameters(analysis)
    if params is None or not (params["kind_ids"] or params["ent_ids"]):
        return None

    question = getattr(analysis, "question", "") or ""
    want_count = is_count_query(question)
    want_timeline = is_temporal_order_query(question) or want_count
    if not (want_count or want_timeline):
        return None

    try:
        from campy.brain.hippocampus.graph.gateway import get_gateway

        gw = get_gateway(db)
        content: list[dict[str, Any]] = []
        node_ids: list[str] = []

        if want_count:
            count_rows = await gw.run("thalamus.subject_computed_count", **params) or []
            row = count_rows[0] if count_rows else {}
            distinct_items = int(row.get("distinct_items") or 0)
            distinct_turns = int(row.get("distinct_turns") or 0)
            total_obs = int(row.get("total_observations") or 0)
            if distinct_items > 0:
                content.append({
                    "type": "GraphComputedCount",
                    "distinct_items": distinct_items,
                    "distinct_turns": distinct_turns,
                    "total_observations": total_obs,
                    "text": (
                        f"[computed: count] distinct_items={distinct_items} "
                        f"(across {distinct_turns} source turns, {total_obs} live observations)"
                    ),
                })

        if want_timeline:
            include_history = 1 if is_historical_query(question) else 0
            tl_rows = await gw.run(
                "thalamus.subject_computed_timeline",
                include_history=include_history,
                **params,
            ) or []
            for r in tl_rows:
                when = _fmt_date(r.get("event_at"))
                pred = str(r.get("predicate") or "").strip() or "fact"
                obj = str(r.get("object_text") or "").strip()
                quote = str(r.get("evidence_text") or "").strip()
                msg_id = str(r.get("msg_id") or "").strip()
                obs_id = str(r.get("obs_id") or "").strip()
                parts = [f"[{when}]", pred]
                if obj:
                    parts.append(obj)
                line = " · ".join(parts)
                if quote:
                    line += f' · "{quote}"'
                if msg_id:
                    line += f" [{msg_id}]"
                content.append({
                    "type": "GraphComputedEvent",
                    "event_at": when,
                    "predicate": pred,
                    "object_text": obj,
                    "msg_id": msg_id,
                    "obs_id": obs_id,
                    "text": line,
                })
                if msg_id and msg_id not in node_ids:
                    node_ids.append(msg_id)
                elif obs_id and obs_id not in node_ids:
                    node_ids.append(obs_id)

        if not content:
            return None

        token_estimate = max(25, sum(max(12, len(str(c.get("text", ""))) // 4) for c in content))
        return {
            "content": content,
            "source_node_ids": node_ids,
            "token_estimate": token_estimate,
        }
    except Exception as e:
        _logger.warning("Error in stage_graph_computed: %s", e)
        return None
