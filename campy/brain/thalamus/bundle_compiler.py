"""
campy/brain/thalamus/bundle_compiler.py — Retrieval Intelligence Layer

Assembles heterogeneous context from all memory types into shaped ContextBundles,
compressed to fit the requesting agent's token budget.

Pipeline stages:
1. Exact facts (GlobalConstraint + GlobalPreference)
2. Semantic context (current_truth results)
3. Graph structure (relationship traversals)
4. Tabular data (if Dataset links exist)
5. Summaries (wiki projection or LLM-generated)
6. App continuity (B321 — earlier sessions of the same platform App;
   exact-id join, not similarity, and omitted entirely when the calling
   session has no `external_app_id`)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from urllib.parse import quote as _urlquote

from campy.brain.hippocampus.concept_links import graph_linking_enabled, graph_linking_limit
from campy.brain.hippocampus.turn_mentions import annotate_turn, load_mentions, turn_dates_enabled
from campy.brain.hippocampus.turn_origin import (
    as_of_date, freshness_hedge_enabled, load_origins, origin_note, source_stamp_enabled,
    stale_age_info,
)
from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.observations import (
    observation_limit,
    observations_retrieval_enabled,
    observations_supersede_enabled,
    owl_properties_enabled,
)
from campy.brain.hippocampus.provenance import authority_of
from campy.brain.thalamus.question_analysis import analyse_for_bundle, question_analysis_enabled
from campy.brain.hippocampus.table_registry import pk_for

_logger = logging.getLogger(__name__)


def _table_has_column(db, table: str, column: str) -> bool:
    """B374: best-effort check for whether `table` has `column`.

    B437: the original implementation ran `CALL table_info(...)` —
    Kùzu-only Cypher syntax. Against the real Oxigraph engine (the
    production client since the B389/B397 cutover), pyoxigraph's SPARQL
    parser rejects that string, the exception was swallowed by the bare
    `except Exception: pass` below, and this always returned `False` —
    even for columns that genuinely exist — silently steering every
    caller onto the unfiltered base NamedQuery variant.

    Oxigraph deployments are always initialized from `schema.py`'s DDL
    in full (there's no partial/legacy-schema state the way Kùzu could
    accumulate via incremental `ALTER TABLE` migrations), so
    `NODE_COLUMNS` — parsed once from that same DDL — is the correct,
    engine-independent source of truth for it.

    The Kùzu path below is kept unchanged: some tests intentionally
    build reduced fixture tables (missing columns the real schema.py DDL
    has) specifically to exercise the "older schema" fallback branch,
    which only makes sense against a real per-table runtime check.
    """
    try:
        from campy.brain.hippocampus.graph.oxigraph_client import (
            NODE_COLUMNS,
            OxigraphClient,
        )
        if isinstance(db, OxigraphClient):
            return column in NODE_COLUMNS.get(table, {})
    except Exception:
        pass
    try:
        r = db.execute(f"CALL table_info('{table}') RETURN *")
        while r.has_next():
            row = r.get_next()
            if str(row[1]).lower() == column.lower():
                return True
    except Exception:
        pass
    return False


def _table_has_authority(db, table: str) -> bool:
    """B313: whether `table` has the `authority` column, so the
    exact-fact / semantic-context stages below can include it in their
    RETURN when present. See `_table_has_column` (B437) for the
    engine-aware detection this delegates to."""
    return _table_has_column(db, table, "authority")


def _table_has_flagged_for_review(db, table: str) -> bool:
    """Whether `table` has `flagged_for_review` (B339's anomaly flag,
    consulted at recall time). See `_table_has_column` (B437)."""
    return _table_has_column(db, table, "flagged_for_review")


@dataclass
class BundleSection:
    """One section of a ContextBundle."""
    section_type: str  # "exact_fact", "plans", "semantic", "conversation", "assistant_said", "graph", "tabular", "summary"
    content: list[dict]
    token_estimate: int
    source_node_ids: list[str] = field(default_factory=list)
    # B474: how a "conversation" section's items are ordered ("rank" | "time");
    # empty for every other section. The ask prompt describes the order truthfully.
    order: str = ""
    # B472 3c: what a "semantic" section is made of when it is not the default
    # Concept/Decision/... preview ("observations"). Compressors carry it through;
    # the ask prompt describes the section accordingly.
    variant: str = ""
    # B472 3c: a "conversation" section that holds the WHOLE eligible user
    # history (B482 budget path, everything fit). Observations are redundant then.
    full_history: bool = False
    # B547: the fields of the question analysis this section read (e.g. ["concept_ids"]); empty when the
    # analysis is off or the section did not read it.
    reads: list[str] = field(default_factory=list)


@dataclass
class ContextBundle:
    """Assembled context from all memory types."""
    query: str
    sections: list[BundleSection]
    total_token_estimate: int
    token_budget: int
    truncated: bool  # True if budget forced compression
    sources: list[str] = field(default_factory=list)
    compilation_ms: float = 0.0
    # B547: the question analysis (QuestionAnalysis.to_dict()) when `[retrieval] question_analysis` is on.
    analysis: Optional[dict] = None
    # #609 (B581): deterministic 3-state answerability verdict (no_evidence / evidence_found / evidence_found_but_stale).
    answerability: Optional[dict] = None

    def to_dict(self) -> dict:
        """Serialize for MCP response."""
        return {
            "query": self.query,
            "sections": [
                {
                    "type": s.section_type,
                    "content": s.content,
                    "token_estimate": s.token_estimate,
                    "source_node_ids": s.source_node_ids,
                    **({"variant": s.variant} if getattr(s, "variant", "") else {}),
                    **({"reads": list(s.reads)} if getattr(s, "reads", None) else {}),
                }
                for s in self.sections
            ],
            "total_token_estimate": self.total_token_estimate,
            "token_budget": self.token_budget,
            "truncated": self.truncated,
            "sources": self.sources,
            "compilation_ms": self.compilation_ms,
            **({"analysis": self.analysis} if self.analysis is not None else {}),
            **({"answerability": self.answerability} if self.answerability is not None else {}),
        }


BUDGET_TIERS = {
    "small": {
        "max_semantic": 3,
        "max_graph_hops": 1,
        "include_tabular_summary": True,
        "include_raw_tabular": False,
    },
    "medium": {
        "max_semantic": 10,
        "max_graph_hops": 2,
        "include_tabular_summary": True,
        "include_raw_tabular": True,
        "max_tabular_rows": 20,
    },
    "large": {
        "max_semantic": 25,
        "max_graph_hops": 2,
        "include_tabular_summary": True,
        "include_raw_tabular": True,
        "max_tabular_rows": 100,
    },
}


def _get_tier(token_budget: int) -> str:
    """Determine budget tier from token count."""
    if token_budget <= 8000:
        return "small"
    elif token_budget <= 128000:
        return "medium"
    return "large"


async def compile_bundle(
    query: str,
    db,
    config: dict,
    token_budget: int = 32000,
    agent_type: Optional[str] = None,
    quest_id: Optional[str] = None,
    session_id: Optional[str] = None,
    include_tabular: bool = True,
    include_summaries: bool = True,
) -> ContextBundle:
    """
    Compile a context bundle from all memory types.

    Pipeline stages (in priority order):
    1. Exact facts (GlobalConstraint + GlobalPreference)
    2. Plan lane (Plan + PlanStep outcomes)
    3. Semantic context (current_truth results)
    4. Graph structure (relationship traversals)
    5. Tabular data (if 249 complete and include_tabular=True)
    6. Summaries (wiki projection, if available)
    7. App continuity (B321 — earlier sessions of the same App, keyed off
       `session_id`; requires `Session.external_app_id` to be set, so this
       is a no-op for local Campy)

    Returns:
        ContextBundle with assembled and prioritized context
    """
    import time
    start_time = time.time()

    tier = _get_tier(token_budget)
    tier_config = BUDGET_TIERS[tier]

    sections = []
    sources = []
    cumulative_tokens = 0

    # Stage 0 (B547, flag): the question is analysed once; the stages below read it.
    analysis = None
    analysis_dict = None
    if question_analysis_enabled(config):
        analysis = await analyse_for_bundle(db, query, config=config)
        analysis_dict = analysis.to_dict() if analysis is not None else None

    # Stage 1: Exact facts
    exact_facts_section = await _stage_exact_facts(db, query, config, tier_config)
    if exact_facts_section and exact_facts_section.content:
        sections.append(exact_facts_section)
        cumulative_tokens += exact_facts_section.token_estimate
        sources.extend(exact_facts_section.source_node_ids)

    if cumulative_tokens >= token_budget * 0.9:  # 90% of budget
        bundle = ContextBundle(
            query=query,
            sections=sections,
            total_token_estimate=cumulative_tokens,
            token_budget=token_budget,
            truncated=True,
            sources=sources,
            compilation_ms=(time.time() - start_time) * 1000,
            analysis=analysis_dict,
        )
        return bundle

    # Stage 1b (B524, flag): a count/list question about one subject, answered by a graph query.
    # Step 3 (flag `[retrieval] graph_facts`): the subject-anchored query_hits rows replace graph_count when on.
    from campy.brain.thalamus.graph_facts import (
        build_graph_facts_section,
        graph_facts_enabled,
        graph_facts_shape_allowed,
    )
    from campy.brain.thalamus.graph_count import build_graph_count_section
    if graph_facts_enabled(config) and graph_facts_shape_allowed(config, analysis):
        count_section = await build_graph_facts_section(db, query, config, analysis=analysis)
    else:
        count_section = await build_graph_count_section(db, query, config, analysis=analysis)
    if count_section and count_section.content:
        sections.append(count_section)
        cumulative_tokens += count_section.token_estimate
        sources.extend(count_section.source_node_ids)

    # Stage 2: Plan lane
    plans_section = await _stage_plans(db, query, config, tier_config)
    if plans_section and plans_section.content:
        sections.append(plans_section)
        cumulative_tokens += plans_section.token_estimate
        sources.extend(plans_section.source_node_ids)

    if cumulative_tokens >= token_budget * 0.9:
        bundle = ContextBundle(
            query=query,
            sections=sections,
            total_token_estimate=cumulative_tokens,
            token_budget=token_budget,
            truncated=True,
            sources=sources,
            compilation_ms=(time.time() - start_time) * 1000,
            analysis=analysis_dict,
        )
        return bundle

    # Stage 3: Semantic context. B472 3c: observations add what the shown
    # conversation does not; when the conversation section already holds the
    # WHOLE history (B482 fit_all hit) they are redundant (DMR held-out:
    # 0.633 -> 0.571 with them), so the old Concept/Decision stage runs exactly
    # as on main. That needs the conversation outcome first, so the conversation
    # stage is computed here (stages run sequentially, not concurrently) and
    # appended later in its usual position, after the budget check below.
    conversation_section = await _stage_conversation(db, query, config, analysis=analysis)
    semantic_section = None
    if observations_retrieval_enabled(config) and not (
            conversation_section is not None and conversation_section.full_history):
        semantic_section = await _stage_observations(db, query, config, analysis=analysis)
    if semantic_section is None:
        semantic_section = await _stage_semantic_context(db, query, config, tier_config, session_id=session_id)
    if semantic_section and semantic_section.content:
        sections.append(semantic_section)
        cumulative_tokens += semantic_section.token_estimate
        sources.extend(semantic_section.source_node_ids)

    # Stage 3a (B503, flag): what the graph links to the question's Concepts,
    # beyond what the stages above already show. Skipped when the conversation
    # section holds the whole history (nothing to add).
    if graph_linking_enabled(config) and not (
            conversation_section is not None and conversation_section.full_history):
        shown = set(sources)
        if conversation_section is not None:
            shown.update(conversation_section.source_node_ids)
        linked_section = await _stage_concept_walk(db, query, config, shown, analysis=analysis)
        if linked_section and linked_section.content:
            sections.append(linked_section)
            cumulative_tokens += linked_section.token_estimate
            sources.extend(linked_section.source_node_ids)

    if cumulative_tokens >= token_budget * 0.9:
        bundle = ContextBundle(
            query=query,
            sections=sections,
            total_token_estimate=cumulative_tokens,
            token_budget=token_budget,
            truncated=True,
            sources=sources,
            compilation_ms=(time.time() - start_time) * 1000,
            analysis=analysis_dict,
        )
        return bundle

    # Stage 3b (B454): what the user actually said about this. Consolidation keeps
    # entity labels, not statements, so raw user turns are the only place a fact
    # like "we migrated to PostgreSQL 16" lives.
    if conversation_section and conversation_section.content:
        sections.append(conversation_section)
        cumulative_tokens += conversation_section.token_estimate
        sources.extend(conversation_section.source_node_ids)

    # Stage 3c (B471): what the assistant said, only for a question about the
    # assistant's own words, and in its own labelled section (ISSUE-024).
    assistant_section = await _stage_assistant_words(db, query, config)
    if assistant_section and assistant_section.content:
        sections.append(assistant_section)
        cumulative_tokens += assistant_section.token_estimate
        sources.extend(assistant_section.source_node_ids)

    # Stage 4: Graph structure
    graph_section = await _stage_graph_structure(db, query, config, tier_config, sources)
    if graph_section and graph_section.content:
        sections.append(graph_section)
        cumulative_tokens += graph_section.token_estimate
        sources.extend(graph_section.source_node_ids)

    if cumulative_tokens >= token_budget * 0.9:
        bundle = ContextBundle(
            query=query,
            sections=sections,
            total_token_estimate=cumulative_tokens,
            token_budget=token_budget,
            truncated=True,
            sources=sources,
            compilation_ms=(time.time() - start_time) * 1000,
            analysis=analysis_dict,
        )
        return bundle

    # Pillar 2 Graph-as-Logic: subject-anchored SPARQL count + chronological timeline
    # (dedicated non-evicting section; flag OFF by default until Pillar 2 gate passes).
    if analysis is not None:
        from campy.brain.thalamus.graph_compute import stage_graph_computed

        computed_payload = await stage_graph_computed(db, config, analysis)
        if computed_payload and computed_payload.get("content"):
            sections.append(BundleSection(
                section_type="graph_computed",
                content=computed_payload["content"],
                token_estimate=computed_payload["token_estimate"],
                source_node_ids=computed_payload["source_node_ids"],
            ))
            cumulative_tokens += computed_payload["token_estimate"]
            sources.extend(computed_payload["source_node_ids"])

    # Stage 5: Tabular data
    if include_tabular:
        tabular_section = await _stage_tabular_data(
            db, query, config, tier_config, sources, token_budget - cumulative_tokens
        )
        if tabular_section and tabular_section.content:
            sections.append(tabular_section)
            cumulative_tokens += tabular_section.token_estimate
            sources.extend(tabular_section.source_node_ids)

    if cumulative_tokens >= token_budget * 0.95:
        bundle = ContextBundle(
            query=query,
            sections=sections,
            total_token_estimate=cumulative_tokens,
            token_budget=token_budget,
            truncated=True,
            sources=sources,
            compilation_ms=(time.time() - start_time) * 1000,
            analysis=analysis_dict,
        )
        return bundle

    # Stage 6: Summaries
    if include_summaries:
        summaries_section = await _stage_summaries(db, query, config, sources, token_budget - cumulative_tokens)
        if summaries_section and summaries_section.content:
            sections.append(summaries_section)
            cumulative_tokens += summaries_section.token_estimate
            sources.extend(summaries_section.source_node_ids)

    # Stage 7: App continuity (B321). Not budget-gated like the stages
    # above — it's an exact-id join keyed off session_id, not a query
    # embedding pass, so it's cheap regardless of how much budget the
    # earlier stages already spent, and skipping it purely because the
    # budget is nearly exhausted would silently drop the one section
    # whose whole point is "don't start from nothing" continuity.
    if cumulative_tokens < token_budget * 0.95:
        continuity_section = await _stage_app_continuity(db, session_id)
        if continuity_section and continuity_section.content:
            sections.append(continuity_section)
            cumulative_tokens += continuity_section.token_estimate
            sources.extend(continuity_section.source_node_ids)

    truncated = cumulative_tokens >= token_budget * 0.95

    bundle = ContextBundle(
        query=query,
        sections=sections,
        total_token_estimate=cumulative_tokens,
        token_budget=token_budget,
        truncated=truncated,
        sources=list(set(sources)),  # Deduplicate
        compilation_ms=(time.time() - start_time) * 1000,
        analysis=analysis_dict,
    )
    from campy.brain.thalamus.coverage import evaluate_bundle_coverage
    bundle.answerability = evaluate_bundle_coverage(bundle, query, config)

    return bundle


async def _stage_exact_facts(db, query: str, config: dict, tier_config: dict) -> Optional[BundleSection]:
    """
    Stage 1: Extract exact facts (GlobalConstraint + GlobalPreference nodes).

    Returns only nodes with high similarity to query (threshold: 0.70).
    These are cheap (short text) and high-value, so always include.
    """
    try:
        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        query_embedding = emb.embed(query, model_name=embedding_model)

        # Kuzu/openCypher does not allow `OR` between labels inside a single query
        # pattern, so each label needs its own query. These are issued separately
        # (not joined with UNION) because Kuzu 0.11.3's ORDER BY/LIMIT after a
        # chained UNION binds only to the last branch, not the combined result set
        # - confirmed empirically against the pinned version - so a single UNION'd
        # query cannot enforce a cap across both labels. Distance is cosine distance
        # (1 - cosine similarity), matching the metric the HNSW indexes are pinned
        # to elsewhere (see kuzu_client.py's _INDEX_METRIC); Kuzu has no
        # `vector_distance` function.
        gw = get_gateway(db)
        limit = 10
        rows: list[tuple] = []
        for label in ("GlobalConstraint", "GlobalPreference"):
            has_authority = _table_has_authority(db, label)
            has_flagged = _table_has_flagged_for_review(db, label)
            lbl_lower = label.lower()
            if has_flagged and has_authority:
                qname = f"thalamus.bundle_exact_{lbl_lower}_flagged_auth"
            elif has_flagged:
                qname = f"thalamus.bundle_exact_{lbl_lower}_flagged"
            elif has_authority:
                qname = f"thalamus.bundle_exact_{lbl_lower}_auth"
            else:
                qname = f"thalamus.bundle_exact_{lbl_lower}"
            result = await gw.run(qname, query_embedding=query_embedding, limit=limit)
            for r in (result or []):
                text = r.get("text") if isinstance(r, dict) else r[0]
                node_type = r.get("node_type") if isinstance(r, dict) else r[1]
                confidence = r.get("confidence") if isinstance(r, dict) else r[2]
                authority = r.get("authority") if isinstance(r, dict) else (r[3] if len(r) > 3 else None)
                rows.append((text, node_type, confidence, authority if has_authority else None))

        rows = rows[:limit]

        content = []
        node_ids = []
        for text, node_type, confidence, authority in rows:
            content.append({
                "text": text,
                "type": node_type,
                "confidence": confidence if confidence is not None else 0.5,
                "authority": authority_of(authority),
            })
            node_ids.append((text or "")[:20])

        if not content:
            return None

        # Estimate tokens (rough: 1 token per word, avg 5 words per fact)
        token_estimate = len(content) * 50

        return BundleSection(
            section_type="exact_fact",
            content=content,
            token_estimate=token_estimate,
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_exact_facts: %s", e)
        return None


async def _stage_semantic_context(
    db, query: str, config: dict, tier_config: dict, session_id: Optional[str] = None,
) -> Optional[BundleSection]:
    """
    Stage 2: Retrieve semantic context as a lightweight semantic preview.

    Note: This stage does not replicate full current_truth fusion logic.

    B305: distance floor tightened from 0.40 to 0.30 (similarity 0.60 → 0.70)
    to match the convention already enforced in `_stage_exact_facts`.

    B375: warm-frontier activation boost applied to `dist` before the
    top-N cut, same 0.35-weighted multiplier the card specifies. Cold-start
    safe — `warm_nodes` stays empty (no boost applied) whenever
    `session_id` is absent/unknown or the lookup itself fails.
    """
    warm_nodes: dict = {}
    if session_id and session_id != "unknown":
        try:
            from campy.brain.temporal_lobe.warm_frontier import get_warm_nodes
            warm_nodes = get_warm_nodes(db, session_id)
        except Exception:
            pass

    try:
        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        query_embedding = emb.embed(query, model_name=embedding_model)

        # Simple semantic search across all searchable nodes. Same per-label-query
        # and cosine-distance fix as _stage_exact_facts above (see that function's
        # comment for why UNION isn't used: ORDER BY/LIMIT after a chained UNION
        # binds only to the last branch in Kuzu 0.11.3, not the combined result
        # set, so a single UNION'd query can't produce a true top-N across labels).
        # Each label query is independently ordered/limited (a single MATCH's
        # ORDER BY/LIMIT is unaffected by the UNION issue), then the per-label
        # results are merged and re-sorted by distance in Python for a global
        # top-N cut.
        gw = get_gateway(db)
        limit = tier_config.get("max_semantic", 10)
        rows: list[tuple] = []
        for label in ("Concept", "Decision", "Constraint", "Requirement"):
            has_authority = _table_has_authority(db, label)
            has_flagged = _table_has_flagged_for_review(db, label)
            has_archived = _table_has_column(db, label, "archived")
            has_superseded = _table_has_column(db, label, "superseded_by")
            lbl_lower = label.lower()
            suffix_parts = []
            if has_flagged:
                suffix_parts.append("flagged")
            if has_archived:
                suffix_parts.append("archived")
            if has_superseded:
                suffix_parts.append("superseded")
            if has_authority:
                suffix_parts.append("auth")
            qname = f"thalamus.bundle_semantic_{lbl_lower}" + "".join(f"_{p}" for p in suffix_parts)
            result = await gw.run(qname, query_embedding=query_embedding, limit=limit)
            for r in (result or []):
                # B375: node_id (index shifted 3rd/positional 2 by its
                # addition to every RETURN/SELECT) drives the warm-frontier
                # activation lookup below.
                text = r.get("text") if isinstance(r, dict) else r[0]
                node_type = r.get("node_type") if isinstance(r, dict) else r[1]
                node_id = r.get("node_id") if isinstance(r, dict) else r[2]
                pathway_strength = r.get("pathway_strength") if isinstance(r, dict) else r[3]
                confidence = r.get("confidence") if isinstance(r, dict) else r[4]
                dist = r.get("dist") if isinstance(r, dict) else r[5]
                authority = r.get("authority") if isinstance(r, dict) else (r[6] if len(r) > 6 else None)

                activation_score = warm_nodes.get(str(node_id), 0.0) if node_id is not None else 0.0
                adjusted_dist = (dist / (1.0 + activation_score * 0.35)) if dist is not None else dist

                rows.append((
                    text, node_type, node_id, pathway_strength, confidence,
                    adjusted_dist, authority if has_authority else None, activation_score,
                ))

        # B435: lexical fallback. A real, relevant fact can sit just
        # outside the 0.30 cosine-distance floor for terse graph text vs.
        # a full-sentence paraphrase (e.g. "vegan" vs. "What is Alex's
        # diet? Are they vegan or pescatarian?" measures ~0.48 with
        # all-MiniLM-L6-v2 — well past the floor despite being a direct
        # answer). Mirrors B284's Message-table fallback in
        # tools/retrieval.py, generalized to these 4 tables via the same
        # shared FTS index — every node with `text_raw` is auto-indexed
        # on write regardless of table (see oxigraph_client.py's
        # write_node), so no new indexing infrastructure is needed.
        # Runs unconditionally alongside the vector results (not gated on
        # them being empty), same as B284, and de-dupes against node_ids
        # already found. A lexical-only hit has no real cosine distance,
        # so it's assigned a fixed just-under-the-floor value: it competes
        # for the top-N cut but never outranks a genuinely closer match.
        LEXICAL_FALLBACK_DIST = 0.299
        try:
            has_fts = getattr(db, "has_fts", None)
            fts_search = getattr(db, "fts_search", None)
            if callable(has_fts) and callable(fts_search) and has_fts():
                seen_node_ids = {
                    str(row[2]) for row in rows if row[2] is not None
                }
                for label in ("Concept", "Decision", "Constraint", "Requirement"):
                    pk = pk_for(label)
                    if not pk:
                        continue
                    try:
                        lex_rows = fts_search(label, f"{label.lower()}_fts_idx", query, limit)
                    except Exception:
                        continue
                    if not lex_rows:
                        continue
                    lex_has_flagged = _table_has_flagged_for_review(db, label)
                    lex_has_archived = _table_has_column(db, label, "archived")
                    lex_has_superseded = _table_has_column(db, label, "superseded_by")
                    lex_has_authority = _table_has_authority(db, label)
                    for lr in lex_rows:
                        raw_node = lr.get("node", {}) if isinstance(lr, dict) else {}
                        try:
                            node = dict(raw_node)
                        except Exception:
                            node = raw_node if isinstance(raw_node, dict) else {}
                        nid = node.get(pk)
                        if nid is None or str(nid) in seen_node_ids:
                            continue
                        if lex_has_flagged and node.get("flagged_for_review"):
                            continue
                        if lex_has_archived and node.get("archived"):
                            continue
                        if lex_has_superseded and node.get("superseded_by"):
                            continue
                        seen_node_ids.add(str(nid))
                        activation_score = warm_nodes.get(str(nid), 0.0)
                        rows.append((
                            node.get("text_raw"), label, nid,
                            node.get("pathway_strength"), node.get("confidence"),
                            LEXICAL_FALLBACK_DIST,
                            node.get("authority") if lex_has_authority else None,
                            activation_score,
                        ))
        except Exception:
            _logger.debug("_stage_semantic_context lexical fallback failed", exc_info=True)

        rows.sort(key=lambda row: row[5] if row[5] is not None else float("inf"))
        rows = rows[:limit]

        content = []
        node_ids = []
        for text, node_type, node_id, pathway_strength, confidence, _dist, authority, activation_score in rows:
            content.append({
                "text": text if text is not None else "",
                "type": node_type if node_type is not None else "Unknown",
                "pathway_strength": pathway_strength if pathway_strength is not None else 0.5,
                "confidence": confidence if confidence is not None else 0.5,
                "authority": authority_of(authority),
                "activation_score": activation_score,  # B375: exposed for debugging/tests
            })
            node_ids.append(str(node_id) if node_id is not None else (text or "")[:20])

        if not content:
            return None

        token_estimate = len(content) * 80  # Semantic results are longer

        return BundleSection(
            section_type="semantic",
            content=content,
            token_estimate=token_estimate,
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_semantic_context: %s", e)
        return None


# B472 3c: how a stored Observation reads in the bundle. A claim that did not
# happen, or has not yet, must not read as one that did.
_POLARITY_MARKER = {
    "asserted": "",
    "negated": "NEGATED (this was not so) ",
    "hypothetical": "HYPOTHETICAL (not a fact) ",
    "planned": "PLANNED (not yet done) ",
}
_QUOTE_CHARS = 300
_MAX_CONCEPT_LOOKUPS = 40


def _resolved_when(row: dict) -> Optional[str]:
    """The date a time phrase resolves to, as text. Uses the stored
    `time_start`/`time_end`/`time_precision` (B484), or -- for a row written
    before time normalisation -- resolves `time_text` against `observed_at` on
    the fly. Read-only: nothing is written."""
    from campy.brain.temporal_lobe.observations.timeparse import format_resolved, normalize_time

    if row.get("time_start"):
        out = format_resolved(row.get("time_start"), row.get("time_end"), row.get("time_precision"))
    else:
        try:
            anchor = row.get("observed_at")
            if anchor is not None and not isinstance(anchor, datetime):
                anchor = datetime.fromisoformat(str(anchor).replace("Z", "+00:00"))
        except ValueError:
            anchor = None
        r = normalize_time(row.get("time_text"), anchor) if anchor else None
        out = format_resolved(r.start, r.end, r.precision) if r else None
    if out and out.lower() == str(row.get("time_text") or "").strip().lower():
        return None                      # "2023-05-07 \u2192 2023-05-07" adds nothing
    return out


_MESSAGE_URI = "https://campy.dev/id/Message/"


def _message_uri(message_id) -> str:
    return _MESSAGE_URI + _urlquote(str(message_id), safe="") if message_id else ""


async def _turn_origins(db, config: dict, message_uris: list) -> dict:
    """#602/#603: the app, conversation title, said-at date and shelf-life class
    of the turns about to be shown, by Message URI. No query when neither the
    source stamp nor the freshness hedge is on."""
    if not (source_stamp_enabled(config) or freshness_hedge_enabled(config)):
        return {}
    return await load_origins(get_gateway(db), [str(u) for u in message_uris if u])


def _origin_as_of(query: str):
    """#603: the date turn ages are counted to (the question's own date when it gives one)."""
    return as_of_date(query)


async def _turn_mentions(db, config: dict, message_uris: list) -> dict:
    """B538: the stored, resolved time expressions of the turns about to be shown,
    by Message URI. Empty (no query) when `[observations] turn_dates` is off."""
    if not turn_dates_enabled(config):
        return {}
    return await load_mentions(get_gateway(db), [str(u) for u in message_uris if u])


def render_observation(row: dict, inline: bool = False, mentions: list | None = None) -> str:
    """One Observation as a bundle line, with who said it, when, and the words:

        [Caroline, 2023-05-08] did: went to a LGBTQ support group (when: yesterday → 2023-05-07) ("I went to a LGBTQ support group yesterday")

    The polarity of a negated / hypothetical / planned claim is spelled out
    before the predicate. The subject is shown only when it is not the speaker.
    `inline` (B538, `[observations] turn_dates`) writes the resolved date as
    `[= date]` after the phrase, as the conversation turns do; `mentions` are
    the stored time expressions of the evidence turn, resolved inside the quote."""
    get = row.get
    speaker = (get("speaker") or "").strip()
    stamp_who = speaker or "user"
    when = str(get("observed_at") or "")[:10]
    stamp = f"[{stamp_who}, {when}] " if when else f"[{stamp_who}] "
    subject = (get("subject_text") or "").strip()
    subj = ""
    if subject and subject.lower() not in {"i", "me", "the user", speaker.lower()}:
        subj = f"{subject} "
    pred = str(get("predicate") or "relates_to").replace("_", " ")
    obj = (get("event_text") or get("object_text") or "").strip()
    mark = ""
    if get("superseded_by"):
        # B499: a value the user later replaced; kept so "what was my previous X?" can be answered.
        since = str(get("superseded_at") or "")[:10]
        mark = f"(superseded {since}) " if since else "(superseded) "
    text = f"{stamp}{mark}{_POLARITY_MARKER.get(str(get('polarity') or 'asserted'), '')}{subj}{pred}: {obj}"
    if get("time_text"):
        resolved = _resolved_when(row)
        if inline:
            # B538: the same "phrase [= date]" form the conversation turns use
            text += f" (when: {get('time_text')} [= {resolved}])" if resolved else f" (when: {get('time_text')})"
        else:
            text += f" (when: {get('time_text')} \u2192 {resolved})" if resolved else f" (when: {get('time_text')})"
    quote = " ".join(str(get("evidence_text") or "").split())
    if quote:
        shown = annotate_turn(quote[:_QUOTE_CHARS], mentions) if mentions else quote[:_QUOTE_CHARS]
        text += f' ("{shown}")'
    return text


async def _question_concept_ids(gw, query: str) -> list[str]:
    """Concepts the question names: every 1-3 word span that starts and ends on
    a content word, looked up by exact text and then by label (the Phase 2
    lookups the Loop uses), longest span first. Never creates a Concept."""
    from campy.brain.hippocampus.graph.vector_store import fts_content_terms
    from campy.brain.temporal_lobe.observations.extract import find_existing_concept

    tokens = [re.sub(r"(?:'s|\u2019s)$", "", t) for t in re.findall(r"[^\W_][^\s]*", query or "")]
    tokens = [re.sub(r"^\W+|\W+$", "", t) for t in tokens]
    tokens = [t for t in tokens if t]
    content = [bool(fts_content_terms(t)) for t in tokens]
    spans: list[str] = []
    for n in (3, 2, 1):
        for i in range(len(tokens) - n + 1):
            if content[i] and content[i + n - 1]:
                span = " ".join(tokens[i:i + n])
                if span not in spans:
                    spans.append(span)
    ids: list[str] = []
    for span in spans[:_MAX_CONCEPT_LOOKUPS]:
        cid = await find_existing_concept(gw, span)
        if cid and cid not in ids:
            ids.append(cid)
    return ids


async def _stage_concept_walk(db, query: str, config: dict, exclude: set[str], analysis=None) -> Optional[BundleSection]:
    """B503, B560: the user turns the question's SUBJECT spoke that are linked, in the graph, to the Concepts the
    question names (1 hop) or to their categories, children and siblings (2 hops): gathered through the shared
    Concept, not through similarity. One NamedQuery (`thalamus.bundle_concept_walk`) holds the whole rule: the
    turn is `SPOKEN_BY` the subject Concept (B560's edge), `MENTIONS` a seed, is not archived and is not already
    shown (`exclude`: the conversation turns and Observation ids in the bundle); best first by hop, distinct seeds
    linked, the subject's Observations the turn evidences, then newest. The cap is `[retrieval] graph_linking_limit`
    (at most `WALK_MAX`); the turns are shown oldest first, each stamped with its speaker and date.

    The walk needs the question analysis (B547): its seeds are `walk_seed_ids()` and its anchor the one resolved
    subject. No analysis, no subject, a tie (two anchors) or no seed adds nothing; a first-person question with no
    named subject adds nothing yet (its anchor, the user's own unlabelled turns, is a follow-up). Returns None
    when nothing is linked or anything fails."""
    limit = graph_linking_limit(config)
    if limit <= 0 or analysis is None:
        return None
    if not analysis.subject_id or analysis.tie or analysis.subject_unresolved:
        return None
    try:
        from campy.brain.hippocampus.graph.gateway import conversation_stamp

        seeds = list(dict.fromkeys(analysis.walk_seed_ids()))[:12]
        if not seeds:
            return None
        gw = get_gateway(db)
        rows = await gw.run(
            "thalamus.bundle_concept_walk",
            sids=seeds, subj_ids=[analysis.subject_id], shown=sorted(exclude))
        rows = list(rows or [])[:min(limit, WALK_MAX)]
        if not rows:
            return None
        rows.sort(key=lambda r: (str(r.get("latest") or ""), str(r.get("i"))))
        mentions = await _turn_mentions(db, config, [r.get("i") for r in rows])
        content, node_ids = [], []
        for r in rows:
            uri = str(r.get("i"))
            text = str(r.get("text") or "")
            if len(text) > _WALK_MESSAGE_CHARS:
                text = text[:_WALK_MESSAGE_CHARS].rstrip() + " ..."
            text = annotate_turn(text, mentions.get(uri))
            when = r.get("latest")
            stamp = when.isoformat() if hasattr(when, "isoformat") else str(when or "")
            node_ids.append(uri)
            content.append({
                "text": conversation_stamp(r.get("speaker"), stamp) + text,
                "type": "Message", "role": "user", "created_at": stamp,
                "confidence": 0.5, "pathway_strength": 0.5, "hop": r.get("h"),
            })
        return BundleSection(
            section_type="linked", content=content, source_node_ids=node_ids,
            token_estimate=sum(max(1, len(c["text"]) // 4) for c in content),
            reads=["concept_ids", "subject_id"],
        )
    except Exception as e:
        _logger.warning("Error in _stage_concept_walk: %s", e)
        return None


# The walk query returns at most this many rows (LIMIT in `thalamus.bundle_concept_walk`).
WALK_MAX = 50
_WALK_MESSAGE_CHARS = 1200


_AGGREGATION_TOKENS = frozenset({
    "many", "much", "total", "all", "every", "most", "least", "highest", "lowest",
    "longest", "shortest", "combined", "altogether", "sum", "count", "both",
})


def _is_aggregation_query(query: str, analysis=None) -> bool:
    """Return True when the question asks to count, sum, list, or compare across multiple items/sessions."""
    if analysis is not None and getattr(analysis, "shape", None) in ("count", "list"):
        return True
    tokens = (query or "").lower().replace("?", " ").replace(",", " ").split()
    return any(tok in _AGGREGATION_TOKENS for tok in tokens)


async def _stage_observations(db, query: str, config: dict, analysis=None) -> Optional[BundleSection]:
    """B472 Phase 3c: the semantic section built from Observations -- typed,
    source-grounded claims the user made -- instead of Concept/Decision labels.

    Candidates: Observations about a Concept the question names, Observations
    whose embedding or words match the question (gateway
    `thalamus.bundle_observations`), fused by reciprocal rank, capped at
    `[observations] observation_limit` (8, widened to 24 for aggregation/multi-item
    queries so multi-session counts and superlatives are not truncated). Each line
    carries the speaker, the date, the claim with its polarity, and the verbatim
    quote it came from. Items are presented in the conversation stage's order
    (`[retrieval] conversation_order`: oldest first by default).

    Returns None -- so the caller falls back to the old semantic stage -- when
    there are no matching Observations or anything fails.

    B547: with a question `analysis`, the Concepts the question names are its `concept_ids`."""
    limit = observation_limit(config)
    if limit <= 0:
        return None
    if _is_aggregation_query(query, analysis):
        limit = max(limit, 24)
    try:
        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        gw = get_gateway(db)
        rows = await gw.run(
            "thalamus.bundle_observations_history"
            if (observations_supersede_enabled(config) or owl_properties_enabled(config))
            else "thalamus.bundle_observations",
            query_embedding=emb.embed(query, model_name=embedding_model), query_text=query,
            concept_ids=(list(analysis.concept_ids) if analysis is not None
                         else await _question_concept_ids(gw, query)), limit=limit,
        )
        if not rows:
            return None
        if str((config.get("retrieval", {}) or {}).get("conversation_order", "time")).lower() != "rank":
            rows = sorted(rows, key=lambda r: str(r.get("observed_at") or ""))
        content, node_ids = [], []
        inline = turn_dates_enabled(config)
        mentions = await _turn_mentions(db, config, [_message_uri(r.get("evidence_ref")) for r in rows])
        for r in rows:
            try:
                confidence = float(r.get("confidence")) if r.get("confidence") is not None else 0.5
            except (TypeError, ValueError):
                confidence = 0.5
            content.append({
                "text": render_observation(r, inline=inline, mentions=mentions.get(_message_uri(r.get("evidence_ref")))),
                "type": "Observation",
                "observation_id": r.get("observation_id"), "evidence_ref": r.get("evidence_ref"),
                "polarity": r.get("polarity"), "confidence": confidence, "pathway_strength": 0.5,
            })
            node_ids.append(str(r.get("observation_id") or r.get("node_id")))
        return BundleSection(
            section_type="semantic", content=content, source_node_ids=node_ids,
            token_estimate=sum(max(1, len(c["text"]) // 4) for c in content),
            variant="observations",
            reads=["concept_ids"] if analysis is not None else [],
        )
    except Exception as e:
        _logger.warning("Error in _stage_observations: %s", e)
        return None


# B482: on by default after the gate (R48/R49, DMR: 59 gained / 30 lost over
# 299 questions on three independent splits, McNemar p ~ 0.003). With the
# default "fit_all" mode a store whose history does not fit behaves exactly
# as with 0 (the fixed conversation_limit path).
DEFAULT_CONVERSATION_TOKEN_BUDGET = 3500


def _conversation_token_budget(config: dict) -> int:
    """B482: `[retrieval] conversation_token_budget` (absent = 3500; 0 or
    invalid = off)."""
    raw = (config.get("retrieval", {}) or {}).get(
        "conversation_token_budget", DEFAULT_CONVERSATION_TOKEN_BUDGET)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _conversation_budget_mode(config: dict) -> str:
    """B482: `[retrieval] conversation_budget_mode` ("fit_all" default | "fill";
    anything else = default)."""
    mode = str((config.get("retrieval", {}) or {}).get("conversation_budget_mode", "fit_all")).strip().lower()
    return mode if mode in ("fit_all", "fill") else "fit_all"


DEFAULT_CONVERSATION_NEIGHBOUR_CAP = 18


# B487: on by default since the 2026-10-19 gate (LoCoMo categories 1-4, dev +
# held-out pooled: 52 gained / 18 lost); N=2 since R64/R67 (N=2 vs N=1 directly,
# four conversations pooled: 42 gained / 26 lost).
DEFAULT_CONVERSATION_NEIGHBOURS = 2


def _conversation_neighbours(config: dict) -> int:
    """B487: `[retrieval] conversation_neighbours` (absent = 2; 0 or invalid = off)."""
    try:
        return max(0, int((config.get("retrieval", {}) or {}).get(
            "conversation_neighbours", DEFAULT_CONVERSATION_NEIGHBOURS) or 0))
    except (TypeError, ValueError):
        return 0


def _conversation_embedded_statements(config: dict) -> bool:
    """B501: `[retrieval] conversation_embedded_statements` (absent = off). When on, a
    user turn that ends in "?" but states something in the first person counts as
    evidence (see `gateway.is_question_only`)."""
    return bool((config.get("retrieval", {}) or {}).get("conversation_embedded_statements", False))


def _conversation_neighbour_cap(config: dict) -> int:
    """B487: `[retrieval] conversation_neighbour_cap` (absent = 18; invalid = 18)."""
    raw = (config.get("retrieval", {}) or {}).get(
        "conversation_neighbour_cap", DEFAULT_CONVERSATION_NEIGHBOUR_CAP)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_CONVERSATION_NEIGHBOUR_CAP


async def _stage_conversation(db, query: str, config: dict, analysis=None) -> Optional[BundleSection]:
    """B454: relevant user statements from the raw conversation (see
    GraphGateway._bundle_conversation). Disabled with
    `[retrieval] conversation_limit = 0`; `[retrieval] conversation_order`
    ("time" default | "rank") sets the turn order (B474). Fail-soft like the
    other stages."""
    limit = int((config.get("retrieval", {}) or {}).get("conversation_limit", 6))
    if limit <= 0:
        return None
    try:
        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        query_embedding = emb.embed(query, model_name=embedding_model)
        from campy.brain.hippocampus.graph.gateway import (
            CONVERSATION_ORDERS, _warn_once_bad_conversation_order, conversation_stamp)

        # B474: "time" (oldest first, default) | "rank" (best first)
        order = str((config.get("retrieval", {}) or {}).get("conversation_order", "time")).lower()
        if order not in CONVERSATION_ORDERS:
            _warn_once_bad_conversation_order(order)
            order = "time"
        # B482: a token budget (> 0) fills the section to that many tokens
        # instead of `limit` turns; 0 (default) is the fixed-limit path.
        # budget_mode "fit_all" (default): all turns when they fit, else the
        # fixed-limit path; "fill": rank-fill to the budget.
        budget = _conversation_token_budget(config)
        neighbours = _conversation_neighbours(config)
        # B501: passed only when on, so the default call is unchanged
        extra = {"embedded_statements": True} if _conversation_embedded_statements(config) else {}
        # B548: the graph's vote (flag; needs the B547 analysis), passed only when it has turns.
        # #611: Pass-2 bridge turns are appended AFTER Pass-1 turns as dedicated bonus slots so
        # they never evict Pass-1 evidence from the shared limit/neighbour_cap pool.
        from campy.brain.thalamus.graph_vote import graph_vote_turns, pass2_bridge_turns
        graph_turns = await graph_vote_turns(db, config, analysis)
        if graph_turns:
            extra["graph_turns"] = graph_turns
        if neighbours > 0:
            # B487: neighbour expansion (new query; the others are untouched)
            ncap = _conversation_neighbour_cap(config)
            if _is_aggregation_query(query, analysis) or graph_turns:
                ncap = max(ncap, 28)
            rows = await get_gateway(db).run(
                "thalamus.bundle_conversation_windows",
                query_embedding=query_embedding, query_text=query, limit=limit, order=order,
                token_budget=budget, budget_mode=_conversation_budget_mode(config),
                neighbours=neighbours, neighbour_cap=ncap, **extra,
            )
        elif budget > 0:
            rows = await get_gateway(db).run(
                "thalamus.bundle_conversation_budget",
                query_embedding=query_embedding, query_text=query, limit=limit, order=order,
                token_budget=budget, budget_mode=_conversation_budget_mode(config), **extra,
            )
        else:
            rows = await get_gateway(db).run(
                "thalamus.bundle_conversation",
                query_embedding=query_embedding, query_text=query, limit=limit, order=order, **extra,
            )
        # B578: the turn reranker (flag; off by default); the full-history section is left as it is
        if rows and not all((r.get("full_history") if isinstance(r, dict) else False) for r in rows):
            from campy.brain.thalamus.turn_rerank import rerank_conversation

            rows = await rerank_conversation(db, list(rows), query, query_embedding, config,
                                             graph_turns=graph_turns or (), order=order, neighbours=neighbours)
        content, node_ids = [], []
        # B538: the resolved dates of the relative time expressions in these turns
        mentions = await _turn_mentions(db, config, [
            (r.get("node_id") if isinstance(r, dict) else None) for r in (rows or [])])
        trim_asst = (
            bool(((config or {}).get("retrieval") or {}).get("trim_assistant_turns", False))
            and not asks_about_assistant_words(query)
        )
        # #602/#603: which app and conversation each turn came from, and whether
        # it may be out of date by the question's date (read-only; see turn_origin)
        origins = await _turn_origins(db, config, [
            (r.get("node_id") if isinstance(r, dict) else None) for r in (rows or [])])
        as_of = _origin_as_of(query) if origins else None
        for r in (rows or []):
            get = r.get if isinstance(r, dict) else (lambda k, d=None: d)
            text, created = get("text"), get("created_at") or ""
            if not text:
                continue
            speaker = get("speaker")
            if trim_asst and str(speaker or "").strip().lower() == "assistant" and len(text) > 240:
                text = text[:240].rstrip() + " ..."
            text = annotate_turn(text, mentions.get(str(get("node_id"))))
            # B472: the speaker, when the turn named one, else the role
            origin = origins.get(str(get("node_id"))) if origins else None
            note, stale = origin_note(origin, config, as_of) if origin else ("", None)
            stamp = conversation_stamp(speaker, created, note)
            item = {
                "text": stamp + text, "type": "Message", "role": "user",
                "created_at": created, "confidence": 0.5, "pathway_strength": 0.5,
            }
            if note and source_stamp_enabled(config) and origin and (origin.get("app") or origin.get("title")):
                item["origin"] = {k: origin.get(k) for k in ("app", "title", "conversation_id")}
            if stale is not None:
                item["stale_days"] = stale
            stale_info = stale_age_info(origin, config, as_of) if (origin and as_of is not None) else None
            if stale_info is not None:
                item["freshness_stale"] = {
                    "age_days": stale_info[0],
                    "volatility": stale_info[1],
                    "shelf_life_days": stale_info[2],
                }
            content.append(item)
            node_ids.append(str(get("node_id") or text[:20]))
        if not content:
            return None
        # #611 (B583): dedicated non-evicting Pass-2 bridge bonus slots (max 4 compact turns)
        # appended AFTER Pass-1 conversation turns so Pass-1 evidence is never displaced.
        if graph_turns:
            pass2_uris = await pass2_bridge_turns(db, config, analysis, list(graph_turns), limit=4)
            existing_ids = set(node_ids)
            bonus_uris = [u for u in pass2_uris if u not in existing_ids][:4]
            if bonus_uris:
                bonus_rows = await get_gateway(db).run("thalamus.fetch_messages_by_uris", ms=bonus_uris)
                for br in bonus_rows or []:
                    btext = str(br.get("text") or "").strip()
                    if not btext:
                        continue
                    if len(btext) > 360:
                        btext = btext[:360].rstrip() + " ..."
                    b_created = br.get("created_at") or ""
                    b_stamp = conversation_stamp(br.get("speaker"), b_created, "")
                    content.append({
                        "text": b_stamp + btext,
                        "type": "Message",
                        "role": "user",
                        "created_at": b_created,
                        "confidence": 0.5,
                        "pathway_strength": 0.5,
                        "bonus_pass2": True,
                    })
                    node_ids.append(str(br.get("node_id") or btext[:20]))
        return BundleSection(
            section_type="conversation", content=content,
            token_estimate=sum(max(1, len(c["text"]) // 4) for c in content),
            source_node_ids=node_ids, order=order,
            full_history=bool(budget > 0 and all(
                (r.get("full_history") if isinstance(r, dict) else False) for r in (rows or []))),
        )
    except Exception as e:
        _logger.warning("Error in _stage_conversation: %s", e)
        return None


# B471: a question about the assistant's own earlier words. "you" as the one
# who said/suggested/recommended it ("which pasta did you suggest", "you told
# me", "did you mention"), "your suggestion/recommendation/advice", or a
# pointer back to an earlier exchange ("our previous chat about...", "that
# shop we talked about"). A request in the present ("can you tell me where I
# live?") is not one.
_ASSISTANT_WORDS = re.compile(
    r"\byou\s+(?:\w+\s+){0,2}?(?:said|suggested|recommended|mentioned|told|proposed|advised|"
    r"gave|listed|explained|described|wrote|shared|provided|named|came\s+up\s+with)\b"
    r"|\bdid\s+you\s+(?:\w+\s+)?(?:say|suggest|recommend|mention|tell|propose|advise|give|list|"
    r"explain|describe|write|share|provide|name|come\s+up\s+with)\b"
    r"|\byour\s+(?:\w+\s+)?(?:suggestions?|recommendations?|advice|answer|list|tips?|ideas?|"
    r"explanation|proposal)\b"
    # a pointer back to an earlier exchange: "our previous chat about...",
    # "the dessert shop we talked about last time" (LongMemEval R14: 3 of 5
    # single-session-assistant questions were phrased this way and missed)
    r"|\b(?:our|the|that)\s+(?:previous|last|earlier|prior|past|other)\s+"
    r"(?:chat|conversation|discussion|talk|session|exchange)\b"
    r"|\bwe\s+(?:talked|discussed|chatted|spoke|went\s+over)\b",
    re.IGNORECASE,
)


def asks_about_assistant_words(query: str) -> bool:
    """B471: whether the question is about what the assistant said."""
    return bool(_ASSISTANT_WORDS.search(query or ""))


async def _stage_assistant_words(db, query: str, config: dict) -> Optional[BundleSection]:
    """B471: the assistant's earlier words on the topic, for a question that
    asks about them (`asks_about_assistant_words`), labelled as the
    assistant's in their own section. Disabled with
    `[retrieval] assistant_words_limit = 0`. Fail-soft."""
    limit = int((config.get("retrieval", {}) or {}).get("assistant_words_limit", 3))
    if limit <= 0 or not asks_about_assistant_words(query):
        return None
    try:
        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        rows = await get_gateway(db).run(
            "thalamus.bundle_assistant_words",
            query_embedding=emb.embed(query, model_name=embedding_model), query_text=query, limit=limit,
        )
        content, node_ids = [], []
        for r in (rows or []):
            get = r.get if isinstance(r, dict) else (lambda k, d=None: d)
            text, created = get("text"), get("created_at") or ""
            if not text:
                continue
            said = f"{get('speaker')} (assistant) said" if get("speaker") else "assistant said"
            stamp = (f"[{said}, {str(created)[:16].replace('T', ' ')}] " if created
                     else f"[{said}] ")
            content.append({
                "text": stamp + text, "type": "Message", "role": "assistant",
                "created_at": created, "confidence": 0.5, "pathway_strength": 0.5,
            })
            node_ids.append(str(get("node_id") or text[:20]))
        if not content:
            return None
        return BundleSection(
            section_type="assistant_said", content=content,
            token_estimate=sum(max(1, len(c["text"]) // 4) for c in content),
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_assistant_words: %s", e)
        return None


async def _stage_plans(
    db, query: str, config: dict, tier_config: dict, min_similarity: float = 0.70
) -> Optional[BundleSection]:
    """
    Stage 2: Retrieve plan lane context using the same ranking as recall_plans.

    PlanStep is not separately retrievable here; steps are carried inline with
    parent Plan records to preserve execution context.

    B305: plans are ranking-only, no relevance floor — the top-N are handed
    back regardless of match quality, so an off-topic query still gets "the
    best available" plans as if relevant. Only plans whose `similarity` field
    clears `min_similarity` (mirrors the 0.70 convention in
    `_stage_exact_facts`) are kept. B303's lexical identifier bypass
    (`lexical_exact`) is exempt from this floor by design — an exact `\\bB\\d+\\b`
    match is strong evidence regardless of embedding distance.
    """
    try:
        from campy.brain.thalamus.tools.quests import recall_plans_for_query

        limit = tier_config.get("max_semantic", 10)
        plans = await recall_plans_for_query(
            goal_query=query,
            db=db,
            config=config,
            limit=limit,
            min_valence=-1.0,
        )
        plans = [
            plan
            for plan in plans
            if plan.get("lexical_exact") or float(plan.get("similarity") or 0.0) >= min_similarity
        ]
        if not plans:
            return None

        content = []
        node_ids = []
        for plan in plans:
            node_id = plan.get("plan_id")
            if node_id:
                node_ids.append(node_id)
            content.append(
                {
                    "plan_id": node_id,
                    "goal": plan.get("goal", ""),
                    "status": plan.get("status"),
                    "valence": plan.get("valence"),
                    "pathway_strength": plan.get("pathway_strength"),
                    "similarity": plan.get("similarity"),
                    "steps": plan.get("steps", []),
                }
            )

        token_estimate = max(1, len(content)) * 150
        return BundleSection(
            section_type="plans",
            content=content,
            token_estimate=token_estimate,
            source_node_ids=node_ids,
        )
    except Exception as e:
        print(f"Error in _stage_plans: {e}")
        return None



# Concept<->Concept is the schema's only rich set of peer-to-peer semantic
# relationships (Decision/Constraint/Requirement mostly point to Session/Label
# provenance edges, not to each other) - see backlog/B252.md audit findings.
_GRAPH_REL_TYPES = (
    "REQUIRES|ENABLES|REPLACES|CONTRADICTS|PART_OF|CHOSEN_OVER"
    "|IMPLEMENTS|EXTENDS|ALTERNATIVE_TO"
)


async def _stage_graph_structure(
    db, query: str, config: dict, tier_config: dict, existing_sources: list[str]
) -> Optional[BundleSection]:
    """
    Stage 3: Extract graph structure (relationships) from top semantic results.

    Finds Concept nodes closest to the query (same 0.30 distance convention as
    _stage_exact_facts/_stage_semantic_context), then traverses 1-2 hops of
    Concept<->Concept relationships from each anchor. Hop depth is one query
    per depth level (not Kuzu variable-length syntax) chained in a single
    query per depth, since both ends stay within the Concept table - this
    deliberately avoids UNION ALL across differently-typed node tables, which
    Kuzu 0.11.3's binder rejects (see B280's "Binder exception: a has data
    type NODE but NODE was expected").

    Returns: structured connections like "concept a --REQUIRES--> concept b"
    """
    try:
        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        query_embedding = emb.embed(query, model_name=embedding_model)

        gw = get_gateway(db)
        has_flagged = _table_has_flagged_for_review(db, "Concept")
        has_archived = _table_has_column(db, "Concept", "archived")
        has_superseded = _table_has_column(db, "Concept", "superseded_by")
        anchor_suffix_parts = []
        if has_flagged:
            anchor_suffix_parts.append("flagged")
        if has_archived:
            anchor_suffix_parts.append("archived")
        if has_superseded:
            anchor_suffix_parts.append("superseded")
        anchor_q = "thalamus.bundle_graph_anchors" + "".join(f"_{p}" for p in anchor_suffix_parts)
        result = await gw.run(anchor_q, query_embedding=query_embedding)
        anchors: list[tuple] = []
        for r in (result or []):
            aid = r.get("id") if isinstance(r, dict) else r[0]
            text = r.get("text") if isinstance(r, dict) else r[1]
            dist = r.get("dist") if isinstance(r, dict) else r[2]
            anchors.append((aid, text, dist))

        if not anchors:
            return None

        max_hops = max(1, min(2, tier_config.get("max_graph_hops", 1)))

        content = []
        node_ids = []
        seen_edges: set[tuple] = set()
        one_hop_q = "thalamus.bundle_graph_one_hop_flagged" if has_flagged else "thalamus.bundle_graph_one_hop"
        two_hop_q = "thalamus.bundle_graph_two_hop_flagged" if has_flagged else "thalamus.bundle_graph_two_hop"
        for anchor_id, anchor_text, _dist in anchors:
            result = await gw.run(one_hop_q, aid=anchor_id)
            for r in (result or []):
                # label(r) is a computed expression — Kuzu does not name its
                # column "label(r)" (for a multi-type pattern it names it
                # something like "LABEL(r._ID,[,REQUIRES,,ENABLES])"), so a
                # dict row must be read positionally, not by a guessed key.
                vals = list(r.values()) if isinstance(r, dict) else r
                rel_type, b_id, b_text = vals[0], vals[1], vals[2]
                key = (anchor_id, rel_type, b_id)
                if key not in seen_edges:
                    seen_edges.add(key)
                    content.append({
                        "from": anchor_text,
                        "relationship": rel_type,
                        "to": b_text,
                    })
                    node_ids.append(b_id)

            if max_hops >= 2:
                result = await gw.run(two_hop_q, aid=anchor_id)
                for r in (result or []):
                    vals = list(r.values()) if isinstance(r, dict) else r
                    r1_type, mid_text, r2_type, c_id, c_text = vals[0], vals[1], vals[2], vals[3], vals[4]
                    key = (anchor_id, r1_type, mid_text, r2_type, c_id)
                    if key not in seen_edges:
                        seen_edges.add(key)
                        content.append({
                            "from": anchor_text,
                            "relationship": f"{r1_type} -> {mid_text} -> {r2_type}",
                            "to": c_text,
                        })
                        node_ids.append(c_id)

        if not content:
            return None

        token_estimate = len(content) * 30

        return BundleSection(
            section_type="graph",
            content=content,
            token_estimate=token_estimate,
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_graph_structure: %s", e)
        return None


async def _stage_tabular_data(
    db, query: str, config: dict, tier_config: dict, existing_sources: list[str], remaining_budget: int
) -> Optional[BundleSection]:
    """
    Stage 4: Include tabular data from Dataset nodes linked (via
    DESCRIBED_BY_DATASET) to Concept nodes matching the query.

    Same 0.30 distance convention as the sibling stages. B250's audit found
    that nothing in the ingestion pipeline currently creates a
    DESCRIBED_BY_DATASET edge, so this stage returns None against today's
    real data - the Cypher and SQLite lookup are exercised directly against
    fixture data in tests/test_bundle_compiler_stages.py, and it will start
    surfacing content once B250's key-fact extraction lands.
    """
    try:
        if remaining_budget <= 0:
            return None

        from campy.brain.hippocampus.graph import embeddings as emb
        from campy.brain.sensory_cortex import tabular_store

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        query_embedding = emb.embed(query, model_name=embedding_model)

        gw = get_gateway(db)
        result = await gw.run("thalamus.bundle_tabular_described_by_dataset", query_embedding=query_embedding)
        datasets: list[tuple] = []
        for r in (result or []):
            did = r.get("dataset_id") if isinstance(r, dict) else r[0]
            name = r.get("name") if isinstance(r, dict) else r[1]
            desc = r.get("description") if isinstance(r, dict) else r[2]
            datasets.append((did, name, desc))

        if not datasets:
            return None

        include_raw = tier_config.get("include_raw_tabular", False)
        sample_rows = tier_config.get("max_tabular_rows", 20) if include_raw else 0

        content = []
        node_ids = []
        tokens_used = 0
        for dataset_id, name, description in datasets:
            try:
                summary = tabular_store.get_table_summary(dataset_id, sample_rows=sample_rows)
            except FileNotFoundError:
                continue

            entry = {
                "dataset_id": dataset_id,
                "name": name,
                "description": description,
                "columns": summary["columns"],
                "row_count": summary["row_count"],
            }
            if include_raw:
                entry["sample_rows"] = summary["sample_rows"]

            entry_tokens = 30 + len(summary["columns"]) * 5 + len(entry.get("sample_rows", [])) * 20
            if tokens_used + entry_tokens > remaining_budget:
                break

            content.append(entry)
            node_ids.append(dataset_id)
            tokens_used += entry_tokens

        if not content:
            return None

        return BundleSection(
            section_type="tabular",
            content=content,
            token_estimate=tokens_used,
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_tabular_data: %s", e)
        return None


async def _stage_summaries(
    db, query: str, config: dict, existing_sources: list[str], remaining_budget: int
) -> Optional[BundleSection]:
    """
    Stage 5: Include synthesized summaries (Lesson/Procedure nodes) for
    topics relevant to the query.

    Lesson and Procedure are the same node types the wiki projection
    (wiki_projection.py) renders into persona pages - Lesson is filtered to
    lesson_type='synthesis' to mirror that selection convention. Querying
    them live by embedding similarity (same 0.30 distance convention as the
    sibling stages) surfaces the same underlying content without depending
    on the wiki export sweep having run (it's disabled by default -
    config["wiki_projection"]["enabled"]).
    """
    try:
        if remaining_budget <= 0:
            return None

        from campy.brain.hippocampus.graph import embeddings as emb

        embedding_model = config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        query_embedding = emb.embed(query, model_name=embedding_model)

        limit = 5
        rows: list[tuple] = []

        gw = get_gateway(db)
        l_res = await gw.run("thalamus.bundle_wiki_lessons", query_embedding=query_embedding, limit=limit)
        for r in (l_res or []):
            nid = r.get("id") if isinstance(r, dict) else r[0]
            text = r.get("text") if isinstance(r, dict) else r[1]
            ntype = r.get("node_type") if isinstance(r, dict) else r[2]
            dist = r.get("dist") if isinstance(r, dict) else r[3]
            rows.append((nid, text, ntype, dist))

        p_res = await gw.run("thalamus.bundle_wiki_procedures", query_embedding=query_embedding, limit=limit)
        for r in (p_res or []):
            nid = r.get("id") if isinstance(r, dict) else r[0]
            text = r.get("text") if isinstance(r, dict) else r[1]
            ntype = r.get("node_type") if isinstance(r, dict) else r[2]
            dist = r.get("dist") if isinstance(r, dict) else r[3]
            rows.append((nid, text, ntype, dist))

        rows.sort(key=lambda row: row[3])
        rows = rows[:limit]

        content = []
        node_ids = []
        tokens_used = 0
        for node_id, text, node_type, _dist in rows:
            entry_tokens = 60
            if tokens_used + entry_tokens > remaining_budget:
                break
            content.append({"id": node_id, "type": node_type, "summary": text or ""})
            node_ids.append(node_id)
            tokens_used += entry_tokens

        if not content:
            return None

        return BundleSection(
            section_type="summary",
            content=content,
            token_estimate=tokens_used,
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_summaries: %s", e)
        return None


def _relative_time_phrase(started_at) -> str:
    """"3 days ago" / "today" from an ISO timestamp string or datetime,
    for `_format_continuity_text`'s retrospective wording. Never raises —
    an unparseable/missing value degrades to "earlier" rather than
    breaking the whole section (B318 fail-open applies inside this
    formatting helper too, not just around the query)."""
    if not started_at:
        return "earlier"
    try:
        from datetime import datetime, timezone

        ts = started_at
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - ts).days
        if days <= 0:
            return "today"
        if days == 1:
            return "1 day ago"
        return f"{days} days ago"
    except Exception:
        return "earlier"


def _format_continuity_text(entry: dict) -> str:
    """Retrospective, advisory wording for one prior session's "Earlier
    work on this app" line — never imperative (B321). This scaffolding is
    the only place the wording is generated, and it must never contain
    "do not", "already claimed", "in progress", "owned by", or "locked" —
    see tests/test_app_continuity.py's denylist test. Prefers decisions
    and lessons over constraints/plan outcomes per the card ("a briefing,
    not a term dump"), and degrades gracefully (never raises) when a
    session has none of the above — bundle_compiler's caller already
    filters out sessions with nothing at all, so this only has to handle
    "some but not all four buckets populated".
    """
    when = _relative_time_phrase(entry.get("started_at"))

    decisions = entry.get("decisions") or []
    constraints = entry.get("constraints") or []
    lessons = entry.get("lessons") or []
    plans = entry.get("plans") or []

    highlights: list[str] = []
    if decisions:
        highlights.append(f"decided {decisions[0]['text']}")
    if lessons:
        highlights.append(f"lesson: {lessons[0]['text']}")
    if not highlights and constraints:
        highlights.append(f"noted a constraint: {constraints[0]['text']}")
    if not highlights and plans:
        highlights.append(f"tried: {plans[0]['text']}")

    body = "; ".join(highlights) if highlights else "recorded earlier activity on this app"

    source = None
    for bucket in (decisions, lessons, constraints, plans):
        if bucket and bucket[0].get("source"):
            source = bucket[0]["source"]
            break

    prefix = f"Session {when} (`{source}`)" if source else f"Session {when}"
    return f"{prefix} — {body}"


async def _stage_app_continuity(db, session_id: Optional[str]) -> Optional[BundleSection]:
    """
    Stage 7 (B321): earlier work on this platform App, surfaced across
    prior sessions sharing the calling session's `Session.external_app_id`.

    Unlike every sibling stage above, this is an **exact-id join**, not a
    similarity match — the `0.30` distance floor those stages use does not
    apply here (see backlog/B321.md). It is also the one stage whose whole
    premise is "no App id, nothing to show": local Campy (the common case)
    never sets `external_app_id`, so this returns `None` — not an empty
    section — for every session outside the platform-evaluation scenario
    this card targets. That distinction matters: an absent section key
    means "not applicable"; a present-but-empty one would read as "checked
    and found nothing", which is not true here.

    Fails open (B318): any error — a missing column on an older schema
    that hasn't run migrations yet, a query timeout, a malformed
    `db` — is caught and logged, and the section is simply omitted. This
    must never be the reason a whole recall fails.
    """
    try:
        if not session_id or session_id == "unknown":
            return None

        from campy.brain.thalamus.tools.context_tools import _gateway, app_continuity

        gw = _gateway(db)

        rows = await gw.run("app_continuity.session_external_app_id", session_id=session_id)
        external_app_id = rows[0].get("external_app_id") if rows else None
        if not external_app_id:
            return None

        result = await app_continuity(
            gw, external_app_id=external_app_id, exclude_session=session_id,
        )
        sessions = result.get("sessions") or []
        if not sessions:
            return None

        content = []
        node_ids = []
        for entry in sessions:
            content.append({
                "session_id": entry["session_id"],
                "external_session_id": entry.get("external_session_id"),
                "started_at": entry.get("started_at"),
                "text": _format_continuity_text(entry),
                "decisions": entry["decisions"],
                "constraints": entry["constraints"],
                "lessons": entry["lessons"],
                "plans": entry["plans"],
            })
            node_ids.append(entry["session_id"])

        token_estimate = len(content) * 80

        return BundleSection(
            section_type="app_continuity",
            content=content,
            token_estimate=token_estimate,
            source_node_ids=node_ids,
        )
    except Exception as e:
        _logger.warning("Error in _stage_app_continuity: %s", e)
        return None
