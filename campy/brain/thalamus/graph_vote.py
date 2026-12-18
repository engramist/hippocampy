"""
campy/brain/thalamus/graph_vote.py -- B548: the graph votes in fusion.

Conversation seed selection fuses a vector list and a lexical list. This adds the graph's list: the evidence
turns of the subject's live Observations that match what the question asks, ranked by one NamedQuery
(`thalamus.graph_vote_turns`, graph/queries/thalamus.py). The rule lives in that query (the subject, the kind
asked and the entities named are parameters the B547 analysis resolved from closed sets); this module only
decides whether to ask and passes the resolved ids. It filters and ranks nothing.

No vote (the two-list path, byte-identical to before) when: the flag is off; the B547 analysis is absent
(`question_analysis` off or failed); no subject resolved; the subject is a tie; the question names neither
a kind nor a named Concept beyond the subject (the query returns nothing); the query fails.

`[retrieval] graph_vote` (default false; env `CAMPY_GRAPH_VOTE=1`); on under the `principled` profile.
"""

from __future__ import annotations

import logging
import string

_logger = logging.getLogger(__name__)

_PREFERENCE_INTENT_WORDS = frozenset({
    "suggest", "suggestion", "suggestions",
    "recommend", "recommendation", "recommendations",
    "tips", "advice", "ideas", "complement", "suit", "suitable", "options", "decide",
})
_PREFERENCE_INTENT_PHRASES = ("what do you think", "should i")
_HISTORICAL_INTENT_WORDS = frozenset({
    "before", "previous", "previously", "prior", "former", "formerly",
    "earlier", "originally", "initial", "old", "history",
})
_HISTORICAL_INTENT_PHRASES = (
    "used to", "at first", "in the past", "back when",
    "switched from", "changed from", "moved from",
)
_PUNCT_TABLE = str.maketrans("", "", string.punctuation)


def graph_vote_enabled(config: dict | None) -> bool:
    """`[retrieval] graph_vote` (default false; env `CAMPY_GRAPH_VOTE=1` turns it on). Reads the B547 analysis,
    so it does nothing while `question_analysis` is off."""
    return bool(((config or {}).get("retrieval") or {}).get("graph_vote", False))


def preference_graph_vote_enabled(config: dict | None) -> bool:
    """`[retrieval] preference_graph_vote` (default false; env `CAMPY_PREFERENCE_GRAPH_VOTE=1`)."""
    return bool(((config or {}).get("retrieval") or {}).get("preference_graph_vote", False))


def pass2_bridge_expansion_enabled(config: dict | None) -> bool:
    """`[retrieval] pass2_bridge_expansion` (default false; env `CAMPY_PASS2_BRIDGE_EXPANSION=1`, #611)."""
    return bool(((config or {}).get("retrieval") or {}).get("pass2_bridge_expansion", False))


def is_preference_query(question: str) -> bool:
    """Router-only check for recommendation/suggestion/advice queries."""
    low = (question or "").lower()
    tokens = low.translate(_PUNCT_TABLE).split()
    return any(tok in _PREFERENCE_INTENT_WORDS for tok in tokens) or any(
        phrase in low for phrase in _PREFERENCE_INTENT_PHRASES
    )


def is_historical_query(question: str) -> bool:
    """Router-only check for prior-state / historical queries that should include superseded facts."""
    low = (question or "").lower()
    tokens = low.translate(_PUNCT_TABLE).split()
    return any(tok in _HISTORICAL_INTENT_WORDS for tok in tokens) or any(
        phrase in low for phrase in _HISTORICAL_INTENT_PHRASES
    )


def vote_parameters(analysis) -> dict | None:
    """The query's parameters from the B547 analysis, or None when there is no vote to ask for."""
    if analysis is None or not analysis.subject_id or analysis.tie:
        return None
    anchors = set(analysis.anchor_ids) | {analysis.subject_id}
    # people are subjects (B547), not entities of the fact; the query decides which Concepts count as entities
    entities = [c["id"] for c in analysis.concepts
                if c["role"] != "person" and c["id"] not in anchors and c["id"] != analysis.kind_id]
    kinds = [analysis.kind_id] if analysis.kind_id else []
    return {"sids": [analysis.subject_id], "kind_ids": kinds, "ent_ids": entities, "need_kind": 1 if kinds else 0}


async def graph_vote_turns(db, config: dict, analysis) -> list[str]:
    """The message URIs the graph proposes for this question, best first; [] for no vote."""
    if not graph_vote_enabled(config):
        return []
    params = vote_parameters(analysis)
    if params is None:
        return []
    want_main = bool(params["kind_ids"] or params["ent_ids"])
    want_pref = preference_graph_vote_enabled(config) and is_preference_query(getattr(analysis, "question", ""))
    if not (want_main or want_pref):
        return []
    try:
        from campy.brain.hippocampus.graph.gateway import get_gateway

        gw = get_gateway(db)
        out: list[str] = []
        seen: set[str] = set()
        if want_pref:
            pref_rows = await gw.run(
                "thalamus.subject_preference_turns",
                sids=params["sids"],
                ent_ids=params["ent_ids"],
            )
            for r in pref_rows or []:
                uri = str(r["m"])
                if uri not in seen:
                    seen.add(uri)
                    out.append(uri)
        if want_main:
            question_text = getattr(analysis, "question", "") or ""
            query_name = (
                "thalamus.graph_vote_turns_with_history"
                if is_historical_query(question_text)
                else "thalamus.graph_vote_turns"
            )
            rows = await gw.run(query_name, **params)
            for r in rows or []:
                uri = str(r["m"])
                if uri not in seen:
                    seen.add(uri)
                    out.append(uri)
        return out
    except Exception as e:
        _logger.warning("Error in graph vote; the conversation stage fuses two lists: %s", e)
        return []


async def pass2_bridge_turns(
    db,
    config: dict,
    analysis,
    seed_turn_uris: list[str],
    *,
    limit: int = 6,
) -> list[str]:
    """#611 (B583): deterministic Pass-2 SPARQL bridge-entity expansion from Pass-1 seed turns.

    Returns newly discovered message URIs (excluding seed_turn_uris), capped at `limit`.
    Zero LLM calls — works identically for small local (e4b/8B), 26B, and Frontier readers.
    """
    if not pass2_bridge_expansion_enabled(config):
        return []
    params = vote_parameters(analysis)
    if params is None or not seed_turn_uris:
        return []
    seed_set = set(seed_turn_uris)
    try:
        from campy.brain.hippocampus.graph.gateway import get_gateway

        gw = get_gateway(db)
        rows = await gw.run(
            "thalamus.pass2_bridge_turns",
            sids=params["sids"],
            m1s=list(dict.fromkeys(seed_turn_uris))[:12],
        )
        out: list[str] = []
        for r in rows or []:
            uri = str(r["m2"])
            if uri and uri not in seed_set and uri not in out:
                out.append(uri)
                if len(out) >= limit:
                    break
        return out
    except Exception as e:
        _logger.warning("Error in Pass-2 bridge expansion: %s", e)
        return []
