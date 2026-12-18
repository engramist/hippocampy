"""
#609 (B581): 3-state deterministic check_answerable / graph coverage signal.

Computes a deterministic answerability verdict strictly from Oxigraph retrieval
results and #603 freshness rules (zero LLM calls, zero regexes):

  1. ``no_evidence`` — no matching live observations or grounded evidence.
  2. ``evidence_found`` — live, non-stale evidence exists (including settled
     history with volatility="never" or unclassified facts).
  3. ``evidence_found_but_stale`` — evidence exists, but every dated evidence
     item exceeds its #603 shelf life (fast 60d, medium 180d) with no fresher
     evidence available.
"""

from __future__ import annotations

from typing import Any

from campy.brain.hippocampus.turn_origin import (
    MESSAGE_URI_PREFIX,
    as_of_date,
    load_origins,
    stale_age_info,
)

STATE_NO_EVIDENCE = "no_evidence"
STATE_EVIDENCE_FOUND = "evidence_found"
STATE_EVIDENCE_STALE = "evidence_found_but_stale"

_EVIDENCE_SECTIONS = frozenset({
    "exact_facts",
    "semantic",
    "conversation",
    "graph",
    "linked",
    "plans",
    "tabular",
})


def _extract_score(item: dict) -> float:
    for key in ("similarity", "score", "relevance", "rank_score"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return 0.0


def _extract_matched_entities(bundle: Any) -> list[str]:
    seen: list[str] = []
    analysis = getattr(bundle, "analysis", None)
    if isinstance(analysis, dict):
        for key in ("entities", "entity_ids", "concepts", "resolved_entities"):
            vals = analysis.get(key)
            if isinstance(vals, list):
                for v in vals:
                    label = v.get("name") or v.get("text_raw") or v.get("id") if isinstance(v, dict) else str(v)
                    if label and label not in seen:
                        seen.append(label)
    return seen


def evaluate_bundle_coverage(
    bundle: Any,
    query: str,
    config: dict | None = None,
) -> dict[str, Any]:
    """Return the deterministic 3-state answerability verdict for a ContextBundle."""
    sections = getattr(bundle, "sections", None) or []
    live_count = 0
    fresh_count = 0
    stale_count = 0
    top_score = 0.0
    staleness_reasons: list[tuple[int, str, int]] = []

    for section in sections:
        sec_type = getattr(section, "section_type", "")
        if sec_type not in _EVIDENCE_SECTIONS:
            continue
        for item in getattr(section, "content", None) or []:
            if not isinstance(item, dict):
                continue
            live_count += 1
            score = _extract_score(item)
            if score > top_score:
                top_score = score

            freshness_stale = item.get("freshness_stale")
            if isinstance(freshness_stale, dict) and freshness_stale.get("age_days") is not None:
                stale_count += 1
                staleness_reasons.append((
                    int(freshness_stale["age_days"]),
                    str(freshness_stale.get("volatility") or "mutable"),
                    int(freshness_stale.get("shelf_life_days") or 0),
                ))
            elif item.get("stale_days") is not None:
                stale_count += 1
                staleness_reasons.append((int(item["stale_days"]), "mutable", 0))
            else:
                fresh_count += 1

    matched_entities = _extract_matched_entities(bundle)
    return _build_verdict(
        live_count=live_count,
        fresh_count=fresh_count,
        stale_count=stale_count,
        top_score=top_score,
        matched_entities=matched_entities,
        staleness_reasons=staleness_reasons,
    )


def evaluate_results_coverage(
    results: list[dict],
    query: str,
    config: dict | None = None,
    *,
    origins: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Return the deterministic 3-state answerability verdict for current_truth results."""
    as_of = as_of_date(query)
    live_count = 0
    fresh_count = 0
    stale_count = 0
    top_score = 0.0
    matched_entities: list[str] = []
    staleness_reasons: list[tuple[int, str, int]] = []

    for row in results or []:
        if not isinstance(row, dict):
            continue
        live_count += 1
        score = _extract_score(row)
        if score > top_score:
            top_score = score

        ntype = str(row.get("node_type") or "")
        if ntype == "Concept":
            label = str(row.get("text_raw") or row.get("name") or row.get("node_id") or "").strip()
            if label and label not in matched_entities:
                matched_entities.append(label)

        origin = None
        if origins:
            nid = str(row.get("node_id") or "")
            if nid:
                origin = origins.get(nid) or origins.get(f"{MESSAGE_URI_PREFIX}{nid}")
        if origin is None and row.get("volatility"):
            origin = {
                "volatility": row.get("volatility"),
                "occurred_at": row.get("occurred_at"),
                "created_at": row.get("created_at"),
            }

        info = stale_age_info(origin, config, as_of) if origin else None
        if info is not None:
            stale_count += 1
            staleness_reasons.append(info)
        else:
            fresh_count += 1

    return _build_verdict(
        live_count=live_count,
        fresh_count=fresh_count,
        stale_count=stale_count,
        top_score=top_score,
        matched_entities=matched_entities,
        staleness_reasons=staleness_reasons,
    )


def _build_verdict(
    *,
    live_count: int,
    fresh_count: int,
    stale_count: int,
    top_score: float,
    matched_entities: list[str],
    staleness_reasons: list[tuple[int, str, int]],
) -> dict[str, Any]:
    if live_count == 0:
        return {
            "state": STATE_NO_EVIDENCE,
            "answerable": False,
            "stale": False,
            "live_evidence_count": 0,
            "fresh_evidence_count": 0,
            "stale_evidence_count": 0,
            "matched_entities": matched_entities,
            "vector_top_score": round(top_score, 4),
            "staleness_reason": None,
        }

    if stale_count > 0 and fresh_count == 0:
        max_age, vol, life = max(staleness_reasons, key=lambda t: t[0])
        reason = (
            f"evidence_exceeds_{vol}_shelf_life_{life}d_age_{max_age}d"
            if life > 0
            else f"evidence_stale_age_{max_age}d"
        )
        return {
            "state": STATE_EVIDENCE_STALE,
            "answerable": True,
            "stale": True,
            "live_evidence_count": live_count,
            "fresh_evidence_count": 0,
            "stale_evidence_count": stale_count,
            "matched_entities": matched_entities,
            "vector_top_score": round(top_score, 4),
            "staleness_reason": reason,
        }

    return {
        "state": STATE_EVIDENCE_FOUND,
        "answerable": True,
        "stale": False,
        "live_evidence_count": live_count,
        "fresh_evidence_count": fresh_count,
        "stale_evidence_count": stale_count,
        "matched_entities": matched_entities,
        "vector_top_score": round(top_score, 4),
        "staleness_reason": None,
    }


async def load_result_origins(db: Any, results: list[dict]) -> dict[str, dict]:
    """Hydrate Message origins for current_truth results via turn_origin.for_messages."""
    msg_uris: list[str] = []
    for row in results or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("node_type") or "") == "Message" and row.get("node_id"):
            nid = str(row["node_id"])
            uri = nid if nid.startswith(MESSAGE_URI_PREFIX) else f"{MESSAGE_URI_PREFIX}{nid}"
            msg_uris.append(uri)
    if not msg_uris:
        return {}
    from campy.brain.hippocampus.graph.gateway import get_gateway

    return await load_origins(get_gateway(db), msg_uris)


async def check_answerable(
    query: str,
    db: Any,
    config: dict | None = None,
    *,
    session_id: str | None = None,
    token_budget: int = 2000,
) -> dict[str, Any]:
    """Deterministic 3-state answerability check over Oxigraph without calling an LLM."""
    if not (query or "").strip():
        return _build_verdict(
            live_count=0,
            fresh_count=0,
            stale_count=0,
            top_score=0.0,
            matched_entities=[],
            staleness_reasons=[],
        )
    from campy.brain.thalamus.bundle_compiler import compile_bundle

    bundle = await compile_bundle(
        query=query,
        db=db,
        config=config or {},
        session_id=session_id,
        token_budget=token_budget,
    )
    return bundle.answerability or evaluate_bundle_coverage(bundle, query, config)
