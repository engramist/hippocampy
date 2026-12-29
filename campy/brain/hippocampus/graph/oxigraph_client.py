"""
campy/brain/hippocampus/graph/oxigraph_client.py — Oxigraph RDF-star client (B389)

THIS IS THE ONLY FILE THAT IMPORTS pyoxigraph, mirroring kuzu_client.py's own
"only file that imports kuzu" discipline. It implements
docs/rdf-schema-mapping.md (NORMATIVE — every pattern here was re-validated
against real pyoxigraph 0.5.11 before being written; see the "pyoxigraph 0.5.11
implementation notes" section below for cases where the empirically-observed
behavior required a different technique than the spec's Turtle illustrations
alone would suggest).

Both engines coexist. This module does not remove or touch `kuzu_client.py`,
`gateway.py`'s dispatch (that's B397), or anything under `graph/queries/`
(translating the 863 named queries is B391-B396). `pyoxigraph` is dual
licensed MIT OR Apache-2.0 (confirmed via `pip show pyoxigraph` on the
installed 0.5.11 wheel: "License: MIT OR Apache-2.0" — both compatible with
this project's Apache-2.0 license, same check B390 did for sqlite-vec).

Vectors (`FLOAT[384]`) are never written here — spec §5 sends them to
`vector_store.VectorStore`, keyed by the same instance URI this module mints.
`mint_uri()` is imported from `vector_store.py` (B390) and reused verbatim,
never reimplemented, so the two stores always agree on identity.

=== pyoxigraph 0.5.11 implementation notes (empirically discovered, B389) ===

1. **Quoted-triple-as-SUBJECT cannot be constructed via the Python `Quad()` /
   `Triple()`-as-subject API in this build**, despite the docstring's type
   hints listing `Triple` as a valid subject type. `Quad(NamedNode, ...,
   Triple, ...)` (Triple as OBJECT) works; `Quad(Triple, ...)` (Triple as
   SUBJECT) raises `TypeError` from the underlying PyO3 enum extraction.
   `Store.quads_for_pattern()`'s subject parameter has the exact same
   restriction, despite its docstring too. This matches RDF 1.2's restriction
   of "triple terms" to object position.

2. **The legacy RDF-star `<< s p o >> pred obj` annotation syntax still
   parses fine in SPARQL query/update TEXT** (both `Store.query()` and
   `Store.update()`), but pyoxigraph 0.5.11 desugars it as RDF 1.2 sugar:
   *every* occurrence of `<< s p o >> pred obj` in an `INSERT DATA` mints a
   **fresh blank-node reifier** (`_:bN rdf:reifies <<( s p o )>> . _:bN
   pred obj .`) — confirmed by dumping the raw store after two separate
   `INSERT DATA` calls annotating the same triple with different
   `confidence` values: **both values persisted as two independent blank
   nodes**, not one overwritten value. This means the `<<...>>` syntax by
   itself gives exactly the "occurrence" family's accumulate-forever
   behavior, for EVERY quoted-triple write, star or occurrence alike.

3. **`DELETE DATA` / `DELETE WHERE` reject a quoted-triple pattern as a quad
   subject outright** ("expected GRAPH" parser error), for both a ground
   pattern (`DELETE DATA { << s p o >> pred obj }`) and a variable pattern
   (`DELETE WHERE { << s p o >> ?p ?o }`). There is no SPARQL-text way to
   remove an existing annotation once (2) has minted its blank node.

4. **The fix for `star`'s "at most one edge" semantics**: use the *native*
   `Store.quads_for_pattern()` / `Store.remove()` Python API instead of
   SPARQL DELETE. A `BlankNode` (unlike a `Triple`) IS an accepted subject
   for both calls. So a `star` re-write:
     a. queries for existing reifier blank nodes via the OBJECT-position
        triple term, which IS supported:
        `quads_for_pattern(None, rdf:reifies, Triple(s, p, o), DefaultGraph())`
     b. for each reifier blank node found, fetches and `store.remove()`s
        every quad with that blank node as subject (both its `rdf:reifies`
        pointer and its annotation properties)
     c. only then runs one `INSERT DATA` asserting the plain triple (a
        no-op if already present, per RDF set semantics) plus a fresh
        `<< s p o >> pred1 v1 ; pred2 v2 .` annotation block.
   Verified end-to-end: writing confidence=0.8 then confidence=0.95 for the
   same (s,p,o) leaves exactly one reifier with confidence=0.95, and plain
   traversal (`?s campy:ENABLES ?o`) still matches throughout.

5. **`occurrence` needs no such cleanup** — every write is a pure additive
   `INSERT DATA`, exactly per spec §4.2b: the base triple (idempotent), a
   fresh `<< s p o >> campy:occurrence <cid:Occurrence/{ulid}>` annotation
   (its own fresh blank-node reifier, deliberately never reused), and the
   occurrence node's own properties as ordinary ground triples (not
   quoted — the occurrence node is a real, dereferenceable URI, not a
   blank node). `SELECT ?tok WHERE { << ?s campy:LOADED ?o >>
   campy:occurrence/campy:token_estimate ?tok }` returns one row per
   occurrence, and `?s campy:LOADED ?o` (plain) keeps matching.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal as TypingLiteral
from urllib.parse import unquote

import pyoxigraph as ox

from campy.brain.hippocampus.graph.vector_store import mint_uri  # noqa: F401 (re-exported)
from campy.brain.hippocampus.schema import NODE_TABLES, REL_TABLES

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# §2 — namespaces (docs/rdf-schema-mapping.md)
# ---------------------------------------------------------------------------

CAMPY_NS = "https://campy.dev/ns#"      # predicates, classes
CID_BASE = "https://campy.dev/id/"      # instances (same base as vector_store.CID_BASE)
DATA_BASE = "https://campy.dev/data/"   # B418: drifted instance base used by many sparql= templates
XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
PROV_NS = "http://www.w3.org/ns/prov#"

_XSD_INTEGER = XSD + "integer"
_XSD_DOUBLE = XSD + "double"
_XSD_FLOAT = XSD + "float"
_XSD_BOOLEAN = XSD + "boolean"
_XSD_DATETIME = XSD + "dateTime"

RDF_REIFIES = ox.NamedNode(RDF_NS + "reifies")
OCCURRENCE_PRED = ox.NamedNode(CAMPY_NS + "occurrence")


def campy_pred(name: str) -> ox.NamedNode:
    """`campy:{name}` as a `NamedNode` — predicates and class names alike."""
    return ox.NamedNode(CAMPY_NS + name)


# ---------------------------------------------------------------------------
# §2 — ULID minting for occurrence nodes (spec: "ULID-minted, not derived —
# they are new identity, not a mapping of an existing key").
#
# No ULID library is a dependency of this project (checked: not in
# pyproject.toml, not installed). Rather than add one for a 30-line
# algorithm, this is a plain implementation of the public ULID spec
# (48-bit millisecond timestamp + 80 bits of randomness, Crockford Base32,
# 26 chars, lexicographically time-sortable) — no external dependency added.
# ---------------------------------------------------------------------------

_CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def generate_ulid() -> str:
    """Generate a 26-character Crockford-Base32 ULID (48-bit ms timestamp +
    80 random bits). Lexicographic sort order matches chronological order.
    Not monotonic within the same millisecond (spec does not require it —
    "ORDER BY ?occ gives chronological order without a separate index" only
    needs coarse ordering, not a strict same-millisecond tiebreak)."""
    ms = int(time.time() * 1000)
    raw = ms.to_bytes(6, "big") + os.urandom(10)
    value = int.from_bytes(raw, "big")
    chars = []
    for _ in range(26):
        value, rem = divmod(value, 32)
        chars.append(_CROCKFORD_ALPHABET[rem])
    return "".join(reversed(chars))


def mint_occurrence_uri() -> str:
    """Mint a fresh `cid:Occurrence/{ulid}` instance URI."""
    return f"{CID_BASE}Occurrence/{generate_ulid()}"


def parse_uri(uri: str) -> tuple[str, str]:
    """Parse an instance URI into (table_name, primary_key).
    Inverse of mint_uri().
    """
    if not uri.startswith(CID_BASE):
        raise ValueError(f"URI {uri!r} does not start with {CID_BASE}")
    path = uri[len(CID_BASE):]
    table, key = path.split("/", 1)
    return unquote(table), unquote(key)


# ---------------------------------------------------------------------------
# §3.1 — node schema introspection: parse `schema.NODE_TABLES`' DDL text into
# {table: {column: kuzu_type}} and {table: primary_key_column}, so every
# property write goes through the *single source of truth* for Kùzu column
# types instead of requiring each caller to redeclare them. This also keeps
# node-table coverage automatically exhaustive as schema.py evolves — the
# only thing that requires updating here is EDGE_REIFICATION (rel side),
# never NODE_COLUMNS (node side is parsed live from schema.py).
# ---------------------------------------------------------------------------

_COLUMN_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z0-9_\[\]]+)$")
_PK_LINE_RE = re.compile(r"PRIMARY\s+KEY\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)", re.IGNORECASE)


def _parse_node_schema() -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    columns: dict[str, dict[str, str]] = {}
    primary_keys: dict[str, str] = {}
    for table, ddl in NODE_TABLES.items():
        cols: dict[str, str] = {}
        pk: str | None = None
        for part in ddl.split(","):
            part = part.strip()
            if not part:
                continue
            pk_match = _PK_LINE_RE.search(part)
            if pk_match:
                pk = pk_match.group(1)
                continue
            col_match = _COLUMN_LINE_RE.match(part)
            if col_match:
                cols[col_match.group(1)] = col_match.group(2)
        if pk is None:
            raise ValueError(
                f"NODE_TABLES[{table!r}] DDL has no PRIMARY KEY — cannot mint a URI "
                f"for this table (see docs/rdf-schema-mapping.md §2)"
            )
        columns[table] = cols
        primary_keys[table] = pk

    try:
        from campy.brain.hippocampus.schema import SCHEMA_MIGRATIONS
        for table, col, col_type in SCHEMA_MIGRATIONS:
            if table in columns and col not in columns[table]:
                columns[table][col] = col_type
    except Exception:
        pass  # Schema migrations may be absent during early bootstrapping

    return columns, primary_keys


NODE_COLUMNS, NODE_PRIMARY_KEYS = _parse_node_schema()


# ---------------------------------------------------------------------------
# §4.2 — EDGE_REIFICATION: the core deliverable.
#
# Exhaustive per docs/rdf-schema-mapping.md §4.2, covering every rel table
# schema.py's `REL_TABLES` currently declares — see the module docstring's
# reconciliation note above `_UNCLASSIFIED_ESCALATED` for why this is 112
# tables, not the spec's snapshot count of 102 (schema.py has grown 10 more
# rel tables since the spec's commit d3ef540, and one, CONTRADICTS, has two
# colliding DDL statements — see below).
#
# "plain"      — no properties (Kùzu DDL has zero non-FROM/TO columns).
#                Nothing to lose: repeated identical plain triples are
#                idempotent under RDF set semantics, so no call-site
#                analysis is needed for these — the schema itself proves it
#                safe. 68 tables (item 3: +RELATION_OF; B564: +HAS_ACTION, +HAS_PARTICIPANT, +HAS_PLACE; B560: +SPOKEN_BY; B522: +HAS_SUBJECT, +HAS_OBJECT; B509: +HAS_PROPERTY; B472 Phase 3a: +EVIDENCED_BY, +OBSERVATION_ABOUT; B503: +MENTIONS, +IS_A; B508: +INSTANCE_OF, +BROADER, +CLOSE_MATCH).
# "star"       — at most one edge per (s,p,o), carrying properties.
#                Confirmed (not guessed) via actual call sites: every
#                writer for these tables uses Cypher `MERGE ... SET`
#                (upsert/overwrite-in-place semantics), never a bare
#                `CREATE`. Star's RDF-star quoted-triple + native
#                remove-old-reifier-then-insert dance (see module
#                docstring point 4) replicates this MERGE+SET overwrite
#                behavior exactly — not a data-loss regression relative to
#                today's Kùzu behavior, because Kùzu itself already
#                discards the prior property values on every MERGE+SET.
#                28 tables — includes ANOMALY_DETECTED, CO_OCCURS_WITH, and
#                OUTCOME_SIGNAL, reclassified here per spec §4.2c (2026-09-05):
#                the governing rule is "class follows the observed write
#                call site, never the name" — all three write via MERGE+SET
#                (CO_OCCURS_WITH via ON CREATE/ON MATCH SET, an accumulator
#                over a single merged edge), so all three are star despite
#                an earlier spec draft naming them "occurrence" by shape.
# "occurrence" — can legitimately repeat for the same (s,p,o). Confirmed
#                via call sites using a bare `CREATE` (no MERGE, no
#                existence check) for every write, so multiple edges with
#                distinct properties already coexist under today's Kùzu
#                behavior. 15 tables.
#
# Every classification below cites its evidence in an inline comment:
# either the call site (file:line) or "spec §4.2c" for the tables the spec
# names directly. A table with NO entry here is a hard error at write time
# (see `classify_edge()` below) — this is deliberate for the 15 tables in
# `UNCLASSIFIED_ESCALATED_TABLES` (spec §4.2d: no writer anywhere in the
# repo), documented there with the reason each could not be confidently
# classified. Do not add a table here without equally solid evidence; when
# in doubt, escalate instead (see that dict).
# ---------------------------------------------------------------------------

EdgeReification = TypingLiteral["plain", "star", "occurrence"]

EDGE_REIFICATION: dict[str, EdgeReification] = {
    # -- plain (54): property-free per schema.py REL_TABLES DDL -------------
    "ACTS_ON": "plain",
    "ANCHORED_ON_ENTITY": "plain",
    "ANCHORED_ON_GOAL": "plain",
    "ANCHORED_TO": "plain",
    "APPLIES_TO": "plain",
    "APPLIES_TO_ARCHETYPE": "plain",
    "ARC_EVENT_FROM_ARTIFACT": "plain",
    "ARC_RUN_HAS_ARTIFACT": "plain",
    "ARC_RUN_HAS_TASK": "plain",
    "ARC_RUN_HAS_WORLD_MODEL_STEP": "plain",
    "ARC_RUN_HAS_WORLD_MODEL_SUMMARY": "plain",
    "ARC_TASK_HAS_EVENT": "plain",
    "ARC_WORLD_MODEL_FROM_ARTIFACT": "plain",
    "ARC_WORLD_MODEL_SUMMARY_FROM_ARTIFACT": "plain",
    "BELONGS_TO": "plain",
    # Handoff Bus Phase 1: property-free per schema.py REL_TABLES DDL; every
    # writer is a compare-and-set update in queries/handoff_bus.py that
    # asserts the plain triple.
    "REVIEW_FOR": "plain",
    "PRIMARY_REVIEW": "plain",
    "FALLBACK_REVIEW": "plain",
    "REVIEW_RETURN": "plain",
    "ORIGINALLY_ASSIGNED_TO": "plain",
    "HANDOFF_FOR_PLAN": "plain",
    "REPLIES_TO": "plain",
    "HANDED_OFF_BY": "plain",
    "HANDED_OFF_TO": "plain",
    "ATTEMPT_OF": "plain",
    "PROFILE_OF": "plain",
    "BOUND_TO": "plain",
    # Handoff Bus Phase 2: Handoff -> sender's Session, written by the dispatcher.
    "EMITTED_IN": "plain",
    "CONTAINS_LESSON": "plain",
    "CREATED_IN": "plain",
    "DATASET_BELONGS_TO_QUEST": "plain",
    "DATASET_DERIVED_FROM": "plain",
    "DEPENDS_ON": "plain",
    # DEPRECATED_BY: spec §4.2a's illustrative list names this table as a
    # member of the confidence/inferred_by/inferred_at STAR family, but the
    # LIVE schema.py DDL (`"CREATE REL TABLE IF NOT EXISTS DEPRECATED_BY ("
    # + ", ".join(f"FROM {t} TO {t}" for t in PROVENANCE_TABLES) + ")"`) has
    # carried ZERO properties since B326 retired the old SUPERSEDES table
    # and repointed mark_superseded() at DEPRECATED_BY. This is schema drift
    # since the spec's commit, not a misreading: applying the spec's own
    # top-level rule ("plain — no properties") to the table AS IT EXISTS
    # TODAY is not a guess, it is the definitionally safe answer (there is
    # no property to lose either way). Flagged for the spec's next revision.
    "DEPRECATED_BY": "plain",
    "CONFLICTS_WITH": "plain",
    "DERIVED_FROM": "plain",
    "DISAPPEARED": "plain",
    "DOCUMENTS": "plain",
    "ESTABLISHED": "plain",
    "ESTABLISHED_IN": "plain",
    # B472 Phase 3a: Observation -> Message. schema.py's DDL declares no
    # properties (one edge per supporting turn; the evidence span lives on the
    # Observation node), and the writer (observations.link_evidenced_by) is a
    # MERGE, so a repeated link is a set-semantics no-op.
    "EVIDENCED_BY": "plain",
    "GENERALIZES": "plain",
    # HAS_ALT_LABEL / HAS_PREF_LABEL / HAS_HIDDEN_LABEL: schema.py's DDL
    # carries no properties, even though two call sites (temporal_lobe.py,
    # quests.py) attempt `CREATE (c)-[:HAS_ALT_LABEL {created_at: ...}]->(l)`
    # — a column Kùzu's own schema does not declare. That call-site bug is
    # a separate, pre-existing latent defect (flagged in the B389 report,
    # not this card's to fix); the schema DDL is the source of truth for
    # what CAN be written, and it has no properties for these three.
    "HAS_ALT_LABEL": "plain",
    "HAS_HIDDEN_LABEL": "plain",
    "HAS_PREF_LABEL": "plain",
    "HYPOTHESIZED_IN": "plain",
    "IDENTIFIED_GAP_IN": "plain",
    "IN_WORKSPACE": "plain",
    "LEARNED": "plain",
    "NEXT_STEP": "plain",
    # B472 Phase 3a: Observation -> Concept; property-free DDL, MERGE writer
    # (observations.link_about_concept). The subject/object role is on the
    # node (subject_id/object_id), not on the edge.
    "OBSERVATION_ABOUT": "plain",
    # B587: MainQuest -> its project Concept; property-free (session_subjects.link_project).
    "ABOUT_PROJECT": "plain",
    # B522: subject / object role of an Observation's Concept; property-free, MERGE writers
    # (observations.link_subject / link_object).
    "HAS_SUBJECT": "plain",
    "HAS_OBJECT": "plain",
    # B564: roles of an event fact; property-free, MERGE-style writers (roles.link_*).
    "HAS_ACTION": "plain",
    "HAS_PARTICIPANT": "plain",
    "HAS_PLACE": "plain",
    # Item 3: relation Concept -> the speaker it belongs to; property-free, writer subjects.link_relation_of.
    "RELATION_OF": "plain",
    "MENTIONS": "plain",
    # B560: Message -> the speaker's Concept; property-free, MERGE-style writer (spoken_by.link_spoken_by).
    "SPOKEN_BY": "plain",
    "IS_A": "plain",
    # B508: SKOS vocabulary for kinds; property-free, MERGE writers (kinds.link_*).
    "INSTANCE_OF": "plain",
    "BROADER": "plain",   # B534: an optional link_source annotation is written by kinds.link_broader_sourced (SPARQL), not write_edge
    "CLOSE_MATCH": "plain",
    # B509: Observation -> AttributeProperty; property-free, MERGE writer (properties.link_property).
    "HAS_PROPERTY": "plain",
    # B538: Message -> TimeMention; property-free, idempotent writer (turn_mentions.upsert).
    "HAS_TIME_MENTION": "plain",
    "PLANNED_IN": "plain",
    "PRODUCED_HYPOTHESIS": "plain",
    "PRODUCED_LESSON": "plain",
    "PRODUCED_PLAN_LESSON": "plain",
    "REIFIED_AS": "plain",
    "RELATED_TO": "plain",
    "ROUTES_TO": "plain",
    "SAME_COLOR_AS": "plain",
    "SENT_IN": "plain",
    "STEP_OF": "plain",
    "TARGETS": "plain",
    "TASK_OF": "plain",
    "TRANSITION_OF": "plain",
    # TRIGGERED / UPDATES_PATHWAY: spec §4.2b's illustrative occurrence-
    # family list names both, but schema.py's live DDL carries zero
    # properties for either ("FROM Message TO MergeEvent" /
    # "FROM MergeEvent TO Concept", no columns), and both call sites
    # (pathways.py:62, pathways.py:51) use `MERGE` (singleton), not
    # `CREATE`. Same schema-drift-since-spec situation as DEPRECATED_BY
    # above: "plain" is the definitionally safe answer for a property-free
    # table regardless of which family the spec's older snapshot assigned
    # it to. Flagged for the spec's next revision.
    "TRIGGERED": "plain",
    "UPDATES_PATHWAY": "plain",
    "USED": "plain",
    "WORKING_ON": "plain",

    # -- star (25): MERGE ... SET singleton-overwrite confirmed at the call
    #    site (file:line evidence) -------------------------------------
    # B430 (2026-09-14): schema.py's DDL is the authoritative source —
    # DERIVED_FROM_FACT (FROM ActionFact TO ActionEffect, step INT32) and
    # REQUIRES_ENTITY (FROM VictoryCondition TO GridEntity, requirement
    # STRING) both carry a non-FROM/TO column, so "plain" (an earlier draft
    # of this classification, based only on how the pre-existing READ query
    # happened to access them) was wrong — corrected to "star" before either
    # write call site (queries/arc.py: arc.link_action_fact_derived_from_effect,
    # arc.link_entity_requires_victory_condition) shipped:
    "DERIVED_FROM_FACT": "star",
    "REQUIRES_ENTITY": "star",
    # confidence/inferred_by/inferred_at family, spec §4.2a-named:
    "ENABLES": "star",       # queries/quests.py:714 MERGE, queries/sweep.py:1283 MERGE
    "REQUIRES": "star",      # queries/quests.py:702 MERGE, queries/sweep.py:1267 MERGE
    "REPLACES": "star",      # queries/quests.py:726 MERGE, queries/sweep.py:1299 MERGE
    # CONTRADICTS: schema.py's REL_TABLES has TWO colliding DDL statements
    # for this name (Concept->Concept confidence/inferred_by/inferred_at,
    # and a second, unreachable Concept->Hypothesis weight-only definition
    # under `IF NOT EXISTS` — Kùzu only ever creates the first). Classified
    # against the live, exercised path: queries/quests.py:738 MERGE,
    # queries/sweep.py:1315 MERGE. The second (Hypothesis) shape has zero
    # write call sites anywhere in the repo (grepped) — dead DDL. Flagged
    # as a schema.py bug (duplicate CREATE REL TABLE) in the B389 report,
    # not fixed here (out of scope).
    "CONTRADICTS": "star",
    "PART_OF": "star",       # queries/quests.py:750 MERGE, queries/sweep.py:1331 MERGE
    "TASK_BLOCKS": "star",   # queries/task_graph.py:262 MERGE ... SET (generic _RELS loop)
    "TASK_ENABLES": "star",  # queries/task_graph.py:262 MERGE ... SET (generic _RELS loop)
    # "the rest of the confidence/inferred_by/inferred_at family" (spec's
    # own phrase, same shape, same MERGE-only call sites):
    "ALTERNATIVE_TO": "star",  # queries/quests.py:798 MERGE, queries/sweep.py:1395 MERGE
    "CHOSEN_OVER": "star",     # queries/quests.py:762 MERGE, queries/sweep.py:1347 MERGE
    "EXTENDS": "star",         # queries/quests.py:786 MERGE, queries/sweep.py:1379 MERGE
    "IMPLEMENTS": "star",      # queries/quests.py:774 MERGE, queries/sweep.py:1363 MERGE
    # Not named by spec §4.2a but same evidence class (MERGE...SET, singleton
    # per (s,p,o) at every call site found):
    "APPLIED_PROCEDURE": "star",                  # queries/quests.py:456 MERGE
    "ARC_FAILURE_RECOVERED_BY": "star",           # queries/arc.py:923 MERGE
    "ARC_MECHANIC_CAUSES_EFFECT_PATTERN": "star", # queries/arc.py:856 MERGE
    "ARC_MECHANIC_FAILS_AS": "star",              # queries/arc.py:901 MERGE
    "ARC_MECHANIC_HAS_ACTION_PATTERN": "star",    # queries/arc.py:829 MERGE
    "ARC_MECHANIC_REQUIRES": "star",              # queries/arc.py:879 MERGE
    "DECISION_CHAIN": "star",       # queries/pathways.py:149 MERGE...ON CREATE/ON MATCH SET
    "DISTILLED_FROM": "star",       # queries/basal_ganglia.py:64,149,158,167 all MERGE
    "ENTITY_HYPOTHESIS": "star",    # queries/arc.py:342 MERGE
    "ENTITY_RULE": "star",          # queries/arc.py:497 MERGE
    "FOLLOWED_BY": "star",          # queries/capture.py:84 MERGE
    "GENERALIZES_LESSON": "star",   # queries/sweep.py:378 MERGE
    "MOVED_BY": "star",             # queries/arc.py:190 MERGE
    "SOLVED_BY": "star",            # schema.py upsert_agent_worker_and_link(): MERGE...ON CREATE/ON MATCH SET
    # Spec §4.2c-resolved (2026-09-05): named/shaped like "occurrence" family
    # in an earlier spec draft, but their sole confirmed write call site is a
    # MERGE + SET singleton overwrite (or MERGE...ON CREATE/ON MATCH SET
    # accumulator), the same shape as every other "star" table above. Per
    # §4.2c, class follows the observed write call site, never the name —
    # resolved architect decision, not a guess. Was in
    # UNCLASSIFIED_ESCALATED_TABLES prior to this resolution.
    "ANOMALY_DETECTED": "star",  # queries/orchestrator.py: MERGE (n)-[r:ANOMALY_DETECTED]->(gc) SET r.type=..., r.confidence=..., r.detected_at=...
    "CO_OCCURS_WITH": "star",    # queries/pathways.py 'unwind_co_occurs_with': MERGE (a)-[r:CO_OCCURS_WITH]->(b) ON CREATE SET r.count=1, r.strength=$strength ON MATCH SET r.count=r.count+1, r.strength=(r.strength+$strength)/2.0 — singleton carrying an accumulator, not an event history
    "OUTCOME_SIGNAL": "star",    # queries/quests.py 'link_plan_step_outcome_signal': MERGE (ps)-[o:OUTCOME_SIGNAL]->(c) SET o.valence=..., o.plan_id=..., o.observed_at=...

    # -- occurrence (15): bare CREATE (no MERGE, no existence check) at
    #    every write call site, so multiple edges already coexist today --
    "LOADED": "occurrence",     # queries/working_memory.py:116 CREATE — spec §4.2b named
    "WARM_NODE": "occurrence",  # queries/temporal_lobe.py:120 CREATE — spec §4.2b named
    "DISTINCT_FROM": "occurrence",     # queries/quests.py:630 CREATE, no dedup guard
    "REROUTED_FROM": "occurrence",     # queries/quests.py:384 CREATE, explicitly "audit edge"
    "DESCRIBED_BY_DATASET": "occurrence",  # queries/ingest.py:128 CREATE, fresh concept_id per call today but no DB-level guard against relinking an existing concept
    # FACT_* (10 tables): facts.py's ingest_facts() docstring is explicit —
    # "Re-ingesting at a different source_version supersedes the prior live
    # edge ... and creates a new live edge" — the OLD (now-superseded) edge
    # is NOT deleted, it is marked superseded and a NEW edge is created
    # alongside it. Multiple edges for the same (s,p,o) genuinely coexist
    # by design (supersession chain, capability.py's generic per-predicate
    # create_edge_<predicate> query, looped over all 10 FACT_PREDICATE_TABLES
    # entries). Classifying these "star" would silently discard the
    # superseded edge's properties (version, confidence, evidence_ref,
    # superseded_at) on the very next re-ingest — exactly the data-loss
    # trap this card exists to prevent.
    "FACT_APPROVED_BY": "occurrence",
    "FACT_CONSTRAINED_BY": "occurrence",
    "FACT_DEPLOYED_ON": "occurrence",
    "FACT_IMPLEMENTS": "occurrence",
    "FACT_INVOKES": "occurrence",
    "FACT_PRODUCED": "occurrence",
    "FACT_READS": "occurrence",
    "FACT_REQUIRES": "occurrence",
    "FACT_REUSES": "occurrence",
    "FACT_WRITES": "occurrence",
    # Cross-Machine Handoffs Phase 1: plain structural edges (properties live on nodes).
    "DELIVERED_VIA": "plain",
    "HOSTED_ON": "plain",
}


# ---------------------------------------------------------------------------
# Escalated: property-bearing rel tables this card could NOT confidently
# classify. Deliberately excluded from EDGE_REIFICATION so a write attempt
# raises (see `classify_edge()`) rather than silently defaulting. Per spec
# §4.2d, every remaining entry's reason is the same shape: no write call
# site exists anywhere in the repo (schema declared ahead of any
# implementation — a known pattern in this codebase; see e.g. the
# ANCHORED_TO comment in schema.py itself). There is no evidence to
# classify these from; whoever writes the first writer makes the call with
# that call site in front of them — a raise here is the correct outcome,
# not a defect. (The three tables previously escalated for a *conflicting*
# reason — spec text vs. observed MERGE+SET call sites — were resolved by
# spec §4.2c and moved into EDGE_REIFICATION as "star"; see that dict.)
# ---------------------------------------------------------------------------

# B570: columns in a rel table's DDL that are NOT properties of the edge. They are annotations on the vocabulary
# steward's reifier nodes (`?r rdf:reifies <<( a P b )>>`, queries/steward.py; kinds.link_broader_sourced for BROADER's
# link_source), written by SPARQL, never by write_edge. The asserted triple stays plain, which is what every walk reads.
REIFIER_ANNOTATION_COLUMNS: dict[str, tuple[str, ...]] = {
    "INSTANCE_OF": ("link_source", "link_status", "evidence_set", "steward_reason", "agreed_by"),
    "BROADER": ("link_source", "link_status", "evidence_set", "steward_reason", "agreed_by"),
}
# The asserted triple of an annotated edge must stay plain: write_edge refuses properties on it, so the annotation
# columns can only ever reach a reifier, and every walk keeps reading the asserted triple.
assert all(EDGE_REIFICATION.get(t) == "plain" for t in REIFIER_ANNOTATION_COLUMNS), \
    "B570: an edge with reifier annotation columns must be classified plain"

UNCLASSIFIED_ESCALATED_TABLES: dict[str, str] = {
    # --- spec §4.2d: no write call site exists anywhere in the repo
    # (grepped campy/, web/, benchmarks/, tests/ for the literal table name
    # outside schema.py's own DDL) — schema declared ahead of any
    # implementation. Cannot determine star-vs-occurrence from callers that
    # don't exist yet, and per §4.2d this must NOT be guessed: classify only
    # when the first writer is implemented, with its call site in hand.
    "ADJACENT_TO": "no write call site anywhere in the repo (schema-only; B168 ARC exploration graph, never wired to a writer)",
    "BLOCKS": "no write call site anywhere in the repo for the GridEntity->GridEntity BLOCKS table (distinct from TASK_BLOCKS, which IS classified above)",
    "CAUSES_CHANGE_IN": "no write call site anywhere in the repo (schema-only; B168 ARC exploration graph, never wired to a writer)",
    "CONFIRMS": "no write call site anywhere in the repo (Concept->Hypothesis, B88 hypothesis engine; never wired to a writer)",
    "CONTAINS_ENTITY": "no write call site anywhere in the repo (schema-only; B168 ARC exploration graph, never wired to a writer)",
    "CORRELATES_WITH": "no write call site anywhere in the repo (schema-only; B168 ARC exploration graph, never wired to a writer)",
    "CO_MOVES_WITH": "no write call site anywhere in the repo (schema-only; B168 ARC exploration graph, never wired to a writer)",
    "EXECUTED_AS": "no write call site anywhere in the repo (Plan->ChunkExecution, B66/B69 active planning; never wired to a writer)",
    "INFERRED_FROM": "only an OPTIONAL MATCH read found (queries/arc.py:328); no writer anywhere in the repo — "
                     "known, cross-repo-tracked gap (ARC_AGI side card A247): arc_confirm/contradict_hypothesis "
                     "only ever link ENTITY_HYPOTHESIS, never INFERRED_FROM from a VictoryCondition",
    "OBSERVED_IN": "no write call site anywhere in the repo, despite being spec-named occurrence-family (B168 ARC exploration graph, never wired to a writer)",
    "RESPONDS_TO": "no write call site anywhere in the repo (B168 ARC exploration graph, never wired to a writer)",
    "STRUCTURALLY_SIMILAR": "no write call site anywhere in the repo (schema-only; B168 ARC exploration graph, never wired to a writer)",
    "SUPPORTS_HYPOTHESIS": "no write call site anywhere in the repo (B88 hypothesis engine; never wired to a writer)",
}


def classify_edge(table: str) -> EdgeReification:
    """Look up `table`'s reification class. Raises `ValueError` — never a
    silent default — for any table missing from `EDGE_REIFICATION`,
    including every table in `UNCLASSIFIED_ESCALATED_TABLES` (whose reason
    is included in the error message)."""
    cls = EDGE_REIFICATION.get(table)
    if cls is not None:
        return cls
    reason = UNCLASSIFIED_ESCALATED_TABLES.get(table)
    if reason is not None:
        raise ValueError(
            f"rel table {table!r} is deliberately unclassified in EDGE_REIFICATION "
            f"(escalated, not guessed): {reason}. Resolve this in "
            f"docs/rdf-schema-mapping.md and oxigraph_client.py before writing it."
        )
    raise ValueError(
        f"rel table {table!r} has no EDGE_REIFICATION entry and is not in "
        f"UNCLASSIFIED_ESCALATED_TABLES either — this is a table schema.py "
        f"gained after B389 shipped. Classify it (plain/star/occurrence) "
        f"per docs/rdf-schema-mapping.md §4.2 before writing it; never guess."
    )


# ---------------------------------------------------------------------------
# §3.1 — datatype mapping (normative table). Every numeric literal carries
# an explicit XSD datatype tag — never a bare Turtle number (§3.2: bare
# `0.8` parses as xsd:decimal, not xsd:double). This module never emits
# Turtle text for a literal; every literal is built through `ox.Literal(...,
# datatype=...)` and serialized via `str()`, which always includes the
# datatype IRI explicitly (confirmed empirically: `str(Literal("0.8",
# datatype=NamedNode(XSD+"double")))` prints `"0.8"^^<...#double>`).
# ---------------------------------------------------------------------------


def _format_datetime(value: Any) -> str:
    """ISO-8601, UTC, always with an explicit offset (§3.1's TIMESTAMP row)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def literal_for(kuzu_type: str, value: Any) -> ox.Literal | list[ox.Literal]:
    """Map one Kùzu-typed value to its RDF literal term(s), per spec §3.1.

    Returns a `list[Literal]` for `STRING[]` (§3.3 — repeated triples,
    unordered); a single `Literal` for every other type. Caller must have
    already skipped `None` (§3.4) and must never call this for `FLOAT[384]`
    (§5 — raises here as a defensive backstop, but `write_node()` skips it
    before ever reaching this function).

    **Deviation from spec §3.1's literal table, empirically forced (B389):**
    the spec's table maps `INT32 -> xsd:int` and `INT64 -> xsd:long`. Real
    pyoxigraph 0.5.11 does not preserve either tag: writing a `Literal` with
    an explicit `xsd:int`, `xsd:long`, `xsd:short`, `xsd:byte`, or any other
    XSD-integer-derived datatype and reading it back — even via the
    non-SPARQL `Store.quads_for_pattern()`/raw `list(store)` iteration, so
    this is a storage-layer behavior, not a SPARQL-results quirk —
    canonicalizes it to `xsd:integer` every time. Only `xsd:decimal` (a
    sibling of `xsd:integer` in the XSD hierarchy, not a subtype) and the
    floating types (`xsd:double`, `xsd:float`) are preserved exactly as
    written. Writing `xsd:int`/`xsd:long` here would therefore be a false
    promise — the very "silent type mismatch" this migration exists to
    prevent, just introduced by this module instead of by careless Turtle
    authoring. Both `INT32` and `INT64` are written as `xsd:integer`
    instead, matching what pyoxigraph actually persists. Flagged for the
    spec's next revision; see the B389 report for the full probe transcript.
    """
    if kuzu_type == "STRING":
        return ox.Literal(str(value))
    if kuzu_type == "STRING[]":
        return [ox.Literal(str(item)) for item in value]
    if kuzu_type in ("INT32", "INT64"):
        return ox.Literal(str(int(value)), datatype=ox.NamedNode(_XSD_INTEGER))
    if kuzu_type == "DOUBLE":
        return ox.Literal(repr(float(value)), datatype=ox.NamedNode(_XSD_DOUBLE))
    if kuzu_type == "FLOAT":
        return ox.Literal(repr(float(value)), datatype=ox.NamedNode(_XSD_FLOAT))
    if kuzu_type in ("BOOL", "BOOLEAN"):
        return ox.Literal("true" if value else "false", datatype=ox.NamedNode(_XSD_BOOLEAN))
    if kuzu_type == "TIMESTAMP":
        return ox.Literal(_format_datetime(value), datatype=ox.NamedNode(_XSD_DATETIME))
    if kuzu_type == "FLOAT[384]":
        raise ValueError(
            "FLOAT[384] embeddings are never written to RDF (spec §5) — "
            "use campy.brain.hippocampus.graph.vector_store.VectorStore instead"
        )
    raise ValueError(f"unsupported Kùzu type for RDF serialization: {kuzu_type!r}")


# ---------------------------------------------------------------------------
# §4.1/§4.2 — rel schema introspection (property types for star/occurrence
# annotations), parsed the same way as NODE_COLUMNS above. Kùzu's
# `IF NOT EXISTS` means only the FIRST `CREATE REL TABLE` for a given name
# is ever live (CONTRADICTS has a second, dead, colliding definition — see
# the EDGE_REIFICATION comment above) — this parser keeps the first
# definition it sees per name, matching that real Kùzu behavior exactly.
# ---------------------------------------------------------------------------

_REL_HEADER_RE = re.compile(
    r"CREATE REL TABLE (?:IF NOT EXISTS )?(\w+)\s*\((.*)\)\s*$", re.S
)


def _parse_rel_schema() -> dict[str, dict[str, str]]:
    props: dict[str, dict[str, str]] = {}
    for ddl in REL_TABLES:
        match = _REL_HEADER_RE.match(ddl)
        if not match:
            continue
        name, body = match.group(1), match.group(2)
        if name in props:
            continue  # first CREATE wins, matches Kùzu's IF NOT EXISTS
        cols: dict[str, str] = {}
        for part in body.split(","):
            part = part.strip()
            if not part or part.startswith("FROM "):
                continue
            col_match = _COLUMN_LINE_RE.match(part)
            if col_match:
                cols[col_match.group(1)] = col_match.group(2)
        props[name] = cols
    return props


REL_COLUMNS: dict[str, dict[str, str]] = _parse_rel_schema()


# ---------------------------------------------------------------------------
# §4.2e — RDF-star annotation delete cascade (B403)
#
# Cypher's `DETACH DELETE n` removes a node and every edge incident to it in
# one step. Its SPARQL translation (see `provenance.drop_projected_*`)
# removes the node's property triples and its plain incoming/outgoing edge
# triples — but an RDF-star ANNOTATION is not a triple about the node, it is
# a triple about a *reifier* that points at the edge triple, so no pattern
# over `?n` reaches it. Without the cascade below those annotations, and the
# occurrence nodes hanging off them, survive their edge forever.
#
# Cascade semantics per `EDGE_REIFICATION` class:
#
#   plain       nothing to cascade — a `plain` edge is one triple, already
#               removed by the `?s ?p2 ?n` / `?n ?p ?o` patterns.
#   star        one reifier per (s,p,o) (`write_edge` enforces this via
#               `_remove_existing_reifiers`). Remove the reifier's
#               `rdf:reifies` quad AND every annotation property quad on it.
#   occurrence  N reifiers per (s,p,o), each carrying
#               `campy:occurrence <cid:Occurrence/{ulid}>`. Remove each
#               reifier as above AND the occurrence node's own property
#               triples. The occurrence URI is minted fresh per write
#               (`mint_occurrence_uri()`), is never reused, and is referenced
#               only from its one reifier — so once the reifier goes, the
#               occurrence node is unreachable garbage, not shared state.
#               Leaving it behind is the larger half of the leak: an
#               occurrence edge accumulates a node per write.
#
# WHY AN ORPHAN SWEEP RATHER THAN A PER-QUERY TARGETED DELETE:
#
# The sweep's soundness rests on one invariant the spec states and
# `write_edge()` enforces (§4.2a: "Always assert the plain triple as well as
# the quoted annotation"): **every annotation this system writes has its base
# triple asserted**. So `?r rdf:reifies <<( ?s ?p ?o )>>` with
# `FILTER NOT EXISTS { ?s ?p ?o }` matches orphans and nothing else. That
# makes one static statement correct for all 29 `drop_projected_*` queries —
# no per-query node selector to duplicate, mis-copy, or drift — and it also
# collects annotations orphaned by any *other* delete path, including query
# batches B392-B396 have not translated yet.
#
# Measured cost (real pyoxigraph 0.5.11, 20 000 star annotations / 120 000
# quads): ~22 ms, flat whether it finds 0 orphans or 100. It is O(reifiers)
# with a point lookup per reifier, and it runs on projection refresh, not in
# any read path.
#
# ORDERING IS LOAD-BEARING: the cascade must run AFTER the statement that
# deletes the node, because "orphaned" is defined by the base triple already
# being gone. `with_annotation_cascade()` appends, never prepends.
#
# pyoxigraph 0.5.11 notes (empirically verified, extending the module
# docstring's points 1-5):
#
#   6. A triple term in OBJECT position IS matchable from SPARQL text using
#      the RDF 1.2 `<<( ?s ?p ?o )>>` syntax, with variables in all three
#      positions, in both `query()` and `update()` — this is what makes a
#      SPARQL-text cascade possible at all despite docstring point 3
#      (quoted triple as a DELETE quad SUBJECT is still rejected; we never
#      need one, because the reifier is an ordinary blank node subject).
#      The legacy `<< ?s ?p ?o >>` spelling parses in a WHERE clause but
#      matches nothing — it desugars to annotation syntax, not a term
#      pattern. Use `<<( ... )>>`.
#   7. `Store.update()` accepts several `;`-separated statements in one
#      request and applies them in order, with a single leading `PREFIX`
#      prologue applying to all of them.
# ---------------------------------------------------------------------------

ANNOTATION_CASCADE_SPARQL = """
DELETE {
    ?cascade_reifier ?cascade_reifier_p ?cascade_reifier_o .
    ?cascade_occurrence ?cascade_occurrence_p ?cascade_occurrence_o .
}
WHERE {
    ?cascade_reifier <http://www.w3.org/1999/02/22-rdf-syntax-ns#reifies>
        <<( ?cascade_s ?cascade_p ?cascade_o )>> .
    FILTER NOT EXISTS { ?cascade_s ?cascade_p ?cascade_o }
    ?cascade_reifier ?cascade_reifier_p ?cascade_reifier_o .
    OPTIONAL {
        ?cascade_reifier <https://campy.dev/ns#occurrence> ?cascade_occurrence .
        ?cascade_occurrence ?cascade_occurrence_p ?cascade_occurrence_o .
    }
}
"""
"""One complete SPARQL Update statement that deletes every orphaned RDF-star
annotation and the occurrence nodes hanging off it.

Deliberately written with absolute IRIs, not `campy:`/`rdf:` prefixed names,
so it is self-contained: it stays valid appended to a `NamedQuery.sparql`
string whether or not that string's own prologue is present (the 198
provenance strings currently carry no `PREFIX` line — B397's executor
supplies it). Do not "tidy" these into prefixed names.
"""

_CASCADE_MARKER = "?cascade_reifier"


def with_annotation_cascade(sparql: str) -> str:
    """Append `ANNOTATION_CASCADE_SPARQL` to a node-deleting SPARQL Update.

    This is the single definition of the cascade for every `DETACH DELETE`
    translation — call it instead of pasting the pattern into another query
    (`provenance.py` has 29 such queries). The result is one Update request of
    two `;`-separated statements: the caller's node/edge delete first, then the
    cascade, which is what makes the "orphaned" test meaningful (see the
    section comment above on ordering).

    Raises `ValueError` if `sparql` already carries the cascade — applying it
    twice is a copy/paste mistake, never intentional.
    """
    if not isinstance(sparql, str) or not sparql.strip():
        raise ValueError("with_annotation_cascade() needs a non-empty SPARQL Update string")
    if _CASCADE_MARKER in sparql:
        raise ValueError(
            "with_annotation_cascade() applied to a string that already contains "
            "the cascade — apply it exactly once, at the NamedQuery definition."
        )
    return sparql.rstrip() + "\n            ;\n" + ANNOTATION_CASCADE_SPARQL


# ---------------------------------------------------------------------------
# Node / edge writers
# ---------------------------------------------------------------------------


def _iri_text(uri: str) -> str:
    """`<uri>` term text, via pyoxigraph's own NamedNode serializer (so any
    character requiring escaping is handled the same way pyoxigraph itself
    would need it, not by ad hoc string formatting)."""
    return str(ox.NamedNode(uri))


def _node_property_lines(uri: str, table: str, properties: dict[str, Any]) -> list[str]:
    cols = NODE_COLUMNS.get(table)
    if cols is None:
        raise ValueError(f"unknown node table {table!r} — not in schema.NODE_TABLES")
    subj = _iri_text(uri)
    lines: list[str] = []
    for key, value in properties.items():
        if key not in cols:
            raise ValueError(
                f"{table}.{key} is not a declared column in schema.NODE_TABLES[{table!r}]"
            )
        kuzu_type = cols[key]
        if value is None:
            continue  # §3.4 — NULL emits no triple, never a sentinel
        if kuzu_type == "FLOAT[384]":
            continue  # §5 — vectors never go to RDF
        pred = f"<{CAMPY_NS}{key}>"
        literal = literal_for(kuzu_type, value)
        if isinstance(literal, list):
            for lit in literal:
                lines.append(f"{subj} {pred} {str(lit)} .")
        else:
            lines.append(f"{subj} {pred} {str(literal)} .")
        if key == "superseded_at":
            lines.append(f"{subj} <{PROV_NS}invalidatedAtTime> {str(literal)} .")
    return lines


def _edge_property_lines(quoted_prefix: str, table: str, properties: dict[str, Any]) -> list[str]:
    """Build ` << s p o >> pred val ; pred2 val2 .` annotation lines from a
    property dict, using the rel table's own column types (REL_COLUMNS)."""
    cols = REL_COLUMNS.get(table, {})
    parts: list[str] = []
    for key, value in (properties or {}).items():
        if key not in cols:
            raise ValueError(
                f"{table}.{key} is not a declared column in schema.REL_TABLES[{table!r}]"
            )
        if value is None:
            continue  # §3.4
        kuzu_type = cols[key]
        pred = f"<{CAMPY_NS}{key}>"
        literal = literal_for(kuzu_type, value)
        if isinstance(literal, list):
            for lit in literal:
                parts.append(f"{pred} {str(lit)}")
        else:
            parts.append(f"{pred} {str(literal)}")
    if not parts:
        return []
    return [f"{quoted_prefix} " + " ; ".join(parts) + " ."]


def _is_update(query_text: str) -> bool:
    for line in query_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.upper().startswith("PREFIX "):
            continue
        first = line.split(None, 1)[0].upper()
        return first in ("INSERT", "DELETE", "WITH", "CLEAR", "DROP", "CREATE", "LOAD", "MOVE", "COPY", "ADD")
    return False


# B417: legacy-backup naming for `_auto_heal_legacy_store_path`. A real
# Oxigraph store is always a directory (RocksDB); a pre-cutover single-file
# Kùzu `brain.db` — the default state of every user upgrading across the
# B397 cutover — sits at that exact path as a regular file, and
# `Path.mkdir(exist_ok=True)` still raises `FileExistsError` against a
# non-directory. This suffix is also what `campy doctor` / `migrate-legacy`
# (see docs/troubleshooting-install.md) look for.
LEGACY_BACKUP_SUFFIX = ".kuzu-bak-"


def _auto_heal_legacy_store_path(db_path: Path) -> None:
    """If `db_path` exists and is not a directory, move it aside to a
    timestamped backup so a fresh Oxigraph directory store can be created
    there instead of crash-looping. Non-destructive (never deletes) and safe
    to call on every startup: a no-op for the overwhelmingly common cases —
    a path that doesn't exist yet, or one that is already a real directory
    store.

    Deliberately generic rather than Kùzu-format-specific: ANY non-directory
    at a directory-store path is, by construction, not a valid Oxigraph
    store, so this needs no dependency on the (optional, test-only) `kuzu`
    package to recognize the condition. See backlog/B417.md.
    """
    if not db_path.exists() or db_path.is_dir():
        return
    while True:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        backup = db_path.with_name(f"{db_path.name}{LEGACY_BACKUP_SUFFIX}{ts}")
        if not backup.exists():
            break
    db_path.rename(backup)
    _logger.warning(
        "B417: found a legacy (pre-Oxigraph) file at %s where a directory-backed "
        "store was expected — moved it aside to %s and creating a fresh store "
        "there. Your prior graph is preserved in that backup but NOT migrated "
        "into the new store. Run `campy migrate-legacy` to restore it.",
        db_path, backup,
    )


class OxigraphClient:
    """RDF-star client mirroring `KuzuClient`'s async surface
    (`execute_read`, `execute_write`) plus this card's node/edge writers.

    Both engines coexist (see module docstring) — this class is not wired
    into `GraphGateway` (B397's job); `execute_read`/`execute_write` exist
    so that future wiring doesn't require call sites to change, per the
    card's requirement.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        read_only: bool = False,
        vector_store: Any | None = None,
    ):
        self.read_only = read_only
        self.db_path = str(db_path) if db_path is not None else None
        if db_path is None or str(db_path) == ":memory:":
            self.store = ox.Store()
        else:
            p = Path(db_path)
            _auto_heal_legacy_store_path(p)
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.store = ox.Store(str(db_path))
        self._lock = asyncio.Lock()

        self._owned_vector_store = False
        if vector_store is not None:
            self.vector_store = vector_store
        else:
            try:
                from campy.brain.hippocampus.graph.vector_store import VectorStore
                if self.db_path is None or self.db_path == ":memory:":
                    self.vector_store = VectorStore(":memory:")
                else:
                    vs_path = Path(self.db_path).parent / "vectors.db"
                    self.vector_store = VectorStore(vs_path)
                self._owned_vector_store = True
            except Exception:
                self.vector_store = None

    # -- node writes ------------------------------------------------------

    def write_node(self, table: str, properties: dict[str, Any]) -> str:
        """Assert `a campy:{table}` plus one triple per non-NULL property
        (§3), returning the minted instance URI. Synchronous — see
        `execute_write` for the async/lock-guarded wrapper other callers
        should use once B397 wires this client into the gateway."""
        pk_col = NODE_PRIMARY_KEYS.get(table)
        if pk_col is None:
            raise ValueError(f"unknown node table {table!r} — not in schema.NODE_TABLES")
        if properties.get(pk_col) is None:
            raise ValueError(f"{table} write is missing its primary key column {pk_col!r}")
        cols = NODE_COLUMNS.get(table, {})
        props = dict(properties)
        if "archived" in cols and props.get("archived") is None:
            props["archived"] = False
        uri = mint_uri(table, props[pk_col])
        subj = _iri_text(uri)
        lines = [f"{subj} a <{CAMPY_NS}{table}> ."]
        lines.extend(_node_property_lines(uri, table, props))
        self.store.update("INSERT DATA {\n" + "\n".join(lines) + "\n}")

        emb_cols = [c for c, t in cols.items() if t == "FLOAT[384]"]
        for ec in emb_cols:
            if props.get(ec) is not None and self.vector_store is not None:
                v_uri = uri if ec == "embedding" else f"{uri}#{ec}"
                self.vector_store.upsert_vector(v_uri, props[ec])
        if props.get("text_raw") and self.vector_store is not None:
            self.vector_store.index_text(uri, str(props["text_raw"]))

        return uri

    # -- edge writes --------------------------------------------------------

    def write_edge(
        self,
        table: str,
        subject_uri: str,
        object_uri: str,
        properties: dict[str, Any] | None = None,
    ) -> None:
        """Write one `table`-typed edge from `subject_uri` to `object_uri`,
        dispatching on `classify_edge(table)`. Raises for any table not in
        `EDGE_REIFICATION` (see `classify_edge`) — never a silent default.
        """
        reification = classify_edge(table)
        pred = f"<{CAMPY_NS}{table}>"
        subj, obj = _iri_text(subject_uri), _iri_text(object_uri)
        plain_triple = f"{subj} {pred} {obj} ."
        quoted_prefix = f"<< {subj} {pred} {obj} >>"

        if reification == "plain":
            if properties:
                raise ValueError(
                    f"{table} is classified 'plain' (no properties) but properties "
                    f"were passed: {sorted(properties)}"
                )
            triples = [plain_triple]
            if table == "DEPRECATED_BY":
                triples.append(f"{obj} <{PROV_NS}wasRevisionOf> {subj} .")
            self.store.update("INSERT DATA {\n" + "\n".join(triples) + "\n}")
            return

        if reification == "star":
            self._remove_existing_reifiers(subject_uri, table, object_uri)
            lines = [plain_triple]
            lines.extend(_edge_property_lines(quoted_prefix, table, properties or {}))
            self.store.update("INSERT DATA {\n" + "\n".join(lines) + "\n}")
            return

        if reification == "occurrence":
            occ_uri = mint_occurrence_uri()
            occ_subj = _iri_text(occ_uri)
            lines = [
                plain_triple,
                f"{quoted_prefix} <{CAMPY_NS}occurrence> {occ_subj} .",
            ]
            cols = REL_COLUMNS.get(table, {})
            for key, value in (properties or {}).items():
                if value is None:
                    continue
                if key not in cols:
                    raise ValueError(
                        f"{table}.{key} is not a declared column in schema.REL_TABLES[{table!r}]"
                    )
                literal = literal_for(cols[key], value)
                pred_iri = f"<{CAMPY_NS}{key}>"
                if isinstance(literal, list):
                    for lit in literal:
                        lines.append(f"{occ_subj} {pred_iri} {str(lit)} .")
                else:
                    lines.append(f"{occ_subj} {pred_iri} {str(literal)} .")
            self.store.update("INSERT DATA {\n" + "\n".join(lines) + "\n}")
            return

        raise AssertionError(f"unreachable reification value: {reification!r}")  # pragma: no cover

    def find_node_uri(self, table: str, **filters: Any) -> str | None:
        """B420: resolve a node's subject URI by matching ALL `filters`
        (property == value) against `campy:{table}`-typed subjects. Returns the
        first match or None.

        For callers that hold a natural-key combination rather than the minted
        primary key — e.g. a GridEntity identified by `(task_id, region_index)`
        the way `arc.link_entity_rule`'s cypher MATCHes it. Base-agnostic: it
        finds the node wherever its subject URI was minted. Values compare by the
        RDF term's lexical form, so ints/strings match without datatype fuss."""
        if not filters:
            return None
        items = list(filters.items())
        (first_pred, first_val), rest = items[0], items[1:]
        first_pred_node = ox.NamedNode(CAMPY_NS + first_pred)
        type_pred = ox.NamedNode(RDF_NS + "type")
        table_node = ox.NamedNode(CAMPY_NS + table)
        target = str(first_val)
        for q in self.store.quads_for_pattern(None, first_pred_node, None, None):
            if getattr(q.object, "value", None) != target:
                continue
            subj = q.subject
            if not any(True for _ in self.store.quads_for_pattern(subj, type_pred, table_node, None)):
                continue
            if all(
                any(
                    getattr(qq.object, "value", None) == str(val)
                    for qq in self.store.quads_for_pattern(subj, ox.NamedNode(CAMPY_NS + pred), None, None)
                )
                for pred, val in rest
            ):
                return subj.value
        return None

    def _remove_existing_reifiers(self, subject_uri: str, table: str, object_uri: str) -> None:
        """`star`'s upsert step (module docstring point 4): find every
        blank-node reifier currently pointing (via `rdf:reifies`) at this
        exact (s,p,o) triple, and remove each one's quads entirely, via the
        native `Store.quads_for_pattern()`/`Store.remove()` API — NOT SPARQL
        DELETE, which this pyoxigraph build rejects for a quoted-triple
        pattern (see module docstring points 1 and 3)."""
        s = ox.NamedNode(subject_uri)
        p = ox.NamedNode(f"{CAMPY_NS}{table}")
        o = ox.NamedNode(object_uri)
        base_triple = ox.Triple(s, p, o)  # OK as an OBJECT term (point 1)
        reifiers = [
            quad.subject
            for quad in self.store.quads_for_pattern(None, RDF_REIFIES, base_triple, ox.DefaultGraph())
        ]
        for reifier in reifiers:
            for quad in list(self.store.quads_for_pattern(reifier, None, None, ox.DefaultGraph())):
                self.store.remove(quad)

    def upsert_co_occurrence(self, a_uri: str, b_uri: str, strength: float) -> bool:
        """B451: increment the CO_OCCURS_WITH accumulator for (a, b) in place.

        `CO_OCCURS_WITH` is a `star` edge (one edge per (s,p,o) carrying
        count/strength), so the write goes through `write_edge`, which removes
        every existing reifier before asserting exactly one new one. The old
        pure-SPARQL `INSERT { << ?a p ?b >> count ?n } WHERE { OPTIONAL {
        << ?a p ?b >> count ?old } }` instead minted a fresh blank-node reifier
        per SOLUTION (module docstring point 2) while its OPTIONAL matched every
        existing reifier -- so each re-write of a pair doubled its reifier count
        (k -> 2k), an unbounded blowup of memory, CPU and store size.

        Returns False (writes nothing) unless both endpoints are existing
        Concept nodes, matching the original MATCH semantics. If earlier
        pollution left several reifiers on this edge, the largest count wins.
        """
        concept = ox.NamedNode(CAMPY_NS + "Concept")
        rdf_type = ox.NamedNode(RDF_NS + "type")
        s, o = ox.NamedNode(a_uri), ox.NamedNode(b_uri)
        for node in (s, o):
            if next(self.store.quads_for_pattern(node, rdf_type, concept, ox.DefaultGraph()), None) is None:
                return False
        base_triple = ox.Triple(s, ox.NamedNode(CAMPY_NS + "CO_OCCURS_WITH"), o)
        count_iri, strength_iri = CAMPY_NS + "count", CAMPY_NS + "strength"
        counts: list[int] = []
        strengths: list[float] = []
        for reif in self.store.quads_for_pattern(None, RDF_REIFIES, base_triple, ox.DefaultGraph()):
            for quad in self.store.quads_for_pattern(reif.subject, None, None, ox.DefaultGraph()):
                if quad.predicate.value == count_iri:
                    counts.append(int(quad.object.value))
                elif quad.predicate.value == strength_iri:
                    strengths.append(float(quad.object.value))
        if counts:
            new_count = max(counts) + 1
            old_strength = sum(strengths) / len(strengths) if strengths else strength
            new_strength = (old_strength + strength) / 2.0
        else:
            new_count, new_strength = 1, strength
        self.write_edge(
            "CO_OCCURS_WITH", a_uri, b_uri, {"count": new_count, "strength": new_strength}
        )
        return True

    def upsert_semantic_relation(
        self, table: str, h_uri: str, t_uri: str,
        confidence: float, inferred_by: str, inferred_at: str,
    ) -> bool:
        """B451: MERGE-style write of a `confidence`/`inferred_by`/`inferred_at`
        `star` edge (REQUIRES/ENABLES/EXTENDS/...) with ON CREATE-only property
        semantics: an existing edge keeps its original values (the old query's
        COALESCE(old, new)), and is re-asserted as exactly one reifier.
        Returns False unless both endpoints are existing Concepts."""
        concept = ox.NamedNode(CAMPY_NS + "Concept")
        rdf_type = ox.NamedNode(RDF_NS + "type")
        h, t = ox.NamedNode(h_uri), ox.NamedNode(t_uri)
        for node in (h, t):
            if next(self.store.quads_for_pattern(node, rdf_type, concept, ox.DefaultGraph()), None) is None:
                return False
        base_triple = ox.Triple(h, ox.NamedNode(CAMPY_NS + table), t)
        keep: dict[str, Any] = {}
        for reif in self.store.quads_for_pattern(None, RDF_REIFIES, base_triple, ox.DefaultGraph()):
            for quad in self.store.quads_for_pattern(reif.subject, None, None, ox.DefaultGraph()):
                key = quad.predicate.value.rsplit("#", 1)[-1]
                if key in ("confidence", "inferred_by", "inferred_at") and key not in keep:
                    keep[key] = quad.object.value
        props = {
            "confidence": float(keep["confidence"]) if "confidence" in keep else confidence,
            "inferred_by": keep.get("inferred_by", inferred_by),
            "inferred_at": keep.get("inferred_at", inferred_at),
        }
        self.write_edge(table, h_uri, t_uri, props)
        return True

    def remove_star_edge(self, table: str, subject_uri: str, object_uri: str) -> bool:
        """B465: delete one `star` edge -- its plain triple and every reifier
        annotating it (module docstring points 3-4: SPARQL DELETE cannot reach
        the reifiers). Returns whether the edge existed."""
        if classify_edge(table) != "star":
            raise ValueError(f"{table} is not a 'star' edge")
        triple = ox.Quad(
            ox.NamedNode(subject_uri), ox.NamedNode(f"{CAMPY_NS}{table}"),
            ox.NamedNode(object_uri), ox.DefaultGraph(),
        )
        existed = triple in self.store
        self._remove_existing_reifiers(subject_uri, table, object_uri)
        if existed:
            self.store.remove(triple)
        return existed

    # -- annotation cascade (§4.2e) -----------------------------------------

    def cascade_orphaned_annotations(self) -> int:
        """Run `ANNOTATION_CASCADE_SPARQL` against this store and return the
        number of quads it removed.
        """
        before = len(self.store)
        self.store.update(ANNOTATION_CASCADE_SPARQL)
        return before - len(self.store)

    # -- generic read/write, mirroring KuzuClient's async surface -----------

    def execute(self, sparql: str, params: dict[str, Any] | None = None):
        """Synchronous SPARQL execution. Parameters are bound via
        VALUES clauses injected by _bind_params_to_sparql(), preserving
        type annotations and preventing injection.
        """
        if _is_update(sparql):
            if params and "INSERT DATA" in sparql.upper():
                raise ValueError(
                    "OxigraphClient.execute(): SPARQL Update text does not support "
                    "parameter substitution in this pyoxigraph version — build ground "
                    "terms via write_node()/write_edge() instead of passing params here"
                )
            bound_sparql = _bind_params_to_sparql(sparql, params)
            self.store.update(bound_sparql)
            return None
        bound_sparql = _bind_params_to_sparql(sparql, params)
        return self.store.query(bound_sparql)

    async def execute_write(self, sparql: str, params: dict[str, Any] | None = None):
        async with self._lock:
            return await asyncio.to_thread(self.execute, sparql, params)

    def _execute_and_collect(self, sparql: str, params: dict[str, Any] | None = None):
        """Run `execute()` and fully materialize its result into plain
        Python data, in the SAME thread the query ran in.
        """
        result = self.execute(sparql, params)
        if result is None:
            return []
        if isinstance(result, ox.QueryBoolean):
            return bool(result)
        if isinstance(result, ox.QuerySolutions):
            variables = result.variables
            rows = [
                RowDict({var.value: _term_to_python(solution[var]) for var in variables})
                for solution in result
            ]
            if params:
                limit_val = params.get("limit") or params.get("lim") or params.get("limit_sessions")
                if isinstance(limit_val, int) and limit_val > 0:
                    rows = rows[:limit_val]
            return rows
        # CONSTRUCT/DESCRIBE -> QueryTriples of Triple terms
        return list(result)

    async def execute_read(self, sparql: str, params: dict[str, Any] | None = None):
        return await asyncio.to_thread(self._execute_and_collect, sparql, params)

    async def ping(self) -> bool:
        """B385: cheap storage liveness probe for GET /health. A lock-free
        read (reads don't take the write lock), so a long write can't make
        a healthy store look dead. Raises if the store can't be queried."""
        await self.execute_read("ASK { ?s ?p ?o }")
        return True

    def backfill_explicit_status(self) -> int:
        """Backfill explicit status on all existing nodes (§3.4a, §4.2f).

        1. Guarantees `campy:archived false` is explicitly written on all nodes of
           the 16 tables carrying an archived column where archived is currently unset.
        2. Backfills PROV-O `prov:wasRevisionOf` for all `DEPRECATED_BY` edges.
        3. Backfills PROV-O `prov:invalidatedAtTime` for all nodes with `campy:superseded_at`.

        Returns the total count of triples added.
        """
        initial_size = len(self.store)
        tables_with_archived = [t for t, cols in NODE_COLUMNS.items() if "archived" in cols]
        classes_values = " ".join(f"campy:{t}" for t in sorted(tables_with_archived))
        update_sparql = f"""
        PREFIX campy: <{CAMPY_NS}>
        PREFIX prov: <{PROV_NS}>

        INSERT {{
            ?s campy:archived false .
        }}
        WHERE {{
            VALUES ?table_class {{ {classes_values} }}
            ?s a ?table_class .
            FILTER NOT EXISTS {{ ?s campy:archived ?a }}
        }} ;

        INSERT {{
            ?new prov:wasRevisionOf ?old .
        }}
        WHERE {{
            ?old campy:DEPRECATED_BY ?new .
            FILTER NOT EXISTS {{ ?new prov:wasRevisionOf ?old }}
        }} ;

        INSERT {{
            ?s prov:invalidatedAtTime ?at .
        }}
        WHERE {{
            ?s campy:superseded_at ?at .
            FILTER NOT EXISTS {{ ?s prov:invalidatedAtTime ?inv }}
        }}
        """
        self.store.update(update_sparql)
        return len(self.store) - initial_size

    def find_subject_uri(
        self, table: str, pk_col: str, pk_value: Any
    ) -> str | None:
        """B418: resolve a node's real subject URI from its `(table, pk)`.

        Base-agnostic on purpose — the `sparql=` create templates mint at either
        `/id/` or `/data/` (B418b), so callers that need to key a vector to the
        node it wrote must ask the store rather than re-mint. Returns the first
        subject typed `campy:{table}` carrying `campy:{pk_col} == pk_value`, or
        `None`."""
        target = str(pk_value)
        pk_pred = ox.NamedNode(CAMPY_NS + pk_col)
        type_pred = ox.NamedNode(RDF_NS + "type")
        table_node = ox.NamedNode(CAMPY_NS + table)
        # B454 fast path: the create templates mint `{base}{table}/{ENCODE_FOR_URI(pk)}`
        # at one of the two known bases, so check those directly (O(1)) before
        # falling back to the O(#nodes) scan -- that scan ran once per node
        # create and grew with the store.
        from urllib.parse import quote
        for base in (CID_BASE, DATA_BASE):
            cand = ox.NamedNode(f"{base}{table}/{quote(target, safe='')}")
            if next(self.store.quads_for_pattern(cand, type_pred, table_node, None), None) is not None:
                return cand.value
        for q in self.store.quads_for_pattern(None, pk_pred, None, None):
            obj = q.object
            if getattr(obj, "value", None) != target:
                continue
            for _ in self.store.quads_for_pattern(q.subject, type_pred, table_node, None):
                return q.subject.value
        return None

    def _hydrate_node_columns(self, uri: str, table: str) -> dict[str, Any]:
        """Read every declared `table` column's value for `uri` directly off
        the store (embeddings excluded — see below). Shared by every read
        path that needs a node's full property dict (vector_search,
        fts_search, get_node/get_node_generic)."""
        cols = NODE_COLUMNS.get(table, {})
        node_props: dict[str, Any] = {col: None for col in cols}
        for q in self.store.quads_for_pattern(ox.NamedNode(uri), None, None, None):
            pred_uri = q.predicate.value
            if pred_uri.startswith(CAMPY_NS):
                col_name = pred_uri[len(CAMPY_NS):]
                if col_name in cols:
                    val = _term_to_python(q.object)
                    if cols[col_name] == "STRING[]":
                        if node_props[col_name] is None:
                            node_props[col_name] = []
                        node_props[col_name].append(val)
                    else:
                        node_props[col_name] = val
        emb_col = next((c for c, t in cols.items() if t == "FLOAT[384]"), None)
        if emb_col and node_props.get(emb_col) is None and self.vector_store is not None:
            node_props[emb_col] = self.vector_store.get_vector(uri)
        return node_props

    def get_node(self, table: str, uri: str) -> "RowDict | None":
        """B432: hydrate a `table`-typed node's full properties by URI.
        Returns None if no `a campy:{table}` triple exists for this URI.

        Kùzu's `RETURN n AS node` returns a dict that also carries `_label`
        (the node's table) and `_id` (its internal id, used by
        explore_graph.py to seed the next traversal hop) — this reproduces
        that same shape for the Oxigraph path, using the URI itself as the
        `_id` (Oxigraph nodes are already globally addressable by URI; there
        is no Kùzu-style physical offset to reproduce)."""
        type_pred = ox.NamedNode(RDF_NS + "type")
        table_node = ox.NamedNode(CAMPY_NS + table)
        subj = ox.NamedNode(uri)
        if not any(True for _ in self.store.quads_for_pattern(subj, type_pred, table_node, None)):
            return None
        node_props = self._hydrate_node_columns(uri, table)
        node_props["_label"] = table
        node_props["_id"] = uri
        return RowDict(node_props)

    def get_node_generic(self, uri: str) -> "RowDict | None":
        """B432: like `get_node()`, but discovers `uri`'s table from its own
        `a campy:<Table>` triple instead of requiring the caller to already
        know it — needed when traversing an edge to a neighbor whose table
        isn't known ahead of time (frontier expansion can hop between any
        of the traversable node tables)."""
        type_pred = ox.NamedNode(RDF_NS + "type")
        subj = ox.NamedNode(uri)
        table = None
        for q in self.store.quads_for_pattern(subj, type_pred, None, None):
            obj_uri = getattr(q.object, "value", None)
            if obj_uri and obj_uri.startswith(CAMPY_NS):
                candidate = obj_uri[len(CAMPY_NS):]
                if candidate in NODE_COLUMNS:
                    table = candidate
                    break
        if table is None:
            return None
        return self.get_node(table, uri)

    def _edge_confidence(self, subject_uri: str, table: str, object_uri: str) -> float:
        """B432: best-effort confidence lookup for a structurally-found edge
        during frontier expansion. Only `star`-reified edges carry a
        `confidence` quoted-triple property; `plain` edges never have
        properties at all (by construction — see `write_edge`), so this
        always falls back to 1.0 for those, matching the Kùzu path's own
        `coalesce(r.confidence, 1.0)`."""
        try:
            rows = list(self.store.query(
                f'SELECT ?conf WHERE {{ '
                f'<< <{subject_uri}> <{CAMPY_NS}{table}> <{object_uri}> >> '
                f'<{CAMPY_NS}confidence> ?conf . }} LIMIT 1'
            ))
            if rows and rows[0]["conf"] is not None:
                return float(rows[0]["conf"].value)
        except Exception:
            pass
        return 1.0

    def expand_frontier(
        self, frontier_uris: list[str], edge_types: list[str], direction: str,
    ) -> list[dict[str, Any]]:
        """B432: one-hop expansion from `frontier_uris` across all
        `edge_types`, in a single `direction` ('outgoing' or 'incoming').

        Kùzu's frontier query (`queries/explore.py`'s retired
        `build_frontier_query`) builds one runtime-parameterized
        `[:TYPE1|TYPE2|...]` relationship-type union per call — SPARQL has
        no equivalent for a relationship-type union chosen at call time, so
        this walks the store directly via `quads_for_pattern`. That's safe
        structurally because `write_edge` always asserts an edge's *plain*
        triple regardless of its reification class (plain/star/occurrence,
        see `write_edge`'s `plain_triple` line, written unconditionally in
        all three branches) — a bare triple-pattern scan finds every edge
        of a given type regardless of how (or whether) its properties are
        stored.
        """
        rows: list[dict[str, Any]] = []
        for uri in frontier_uris:
            subj = ox.NamedNode(uri)
            current_node = self.get_node_generic(uri)
            if current_node is None:
                continue
            for edge_type in edge_types:
                pred = ox.NamedNode(f"{CAMPY_NS}{edge_type}")
                if direction == "outgoing":
                    quads = self.store.quads_for_pattern(subj, pred, None, None)
                    for q in quads:
                        neighbor_uri = q.object.value
                        neighbor_node = self.get_node_generic(neighbor_uri)
                        if neighbor_node is None:
                            continue
                        rows.append({
                            "current_node": current_node,
                            "neighbor_node": neighbor_node,
                            "rel_type": edge_type,
                            "rel_conf": self._edge_confidence(uri, edge_type, neighbor_uri),
                        })
                elif direction == "incoming":
                    quads = self.store.quads_for_pattern(None, pred, subj, None)
                    for q in quads:
                        neighbor_uri = q.subject.value
                        neighbor_node = self.get_node_generic(neighbor_uri)
                        if neighbor_node is None:
                            continue
                        rows.append({
                            "current_node": current_node,
                            "neighbor_node": neighbor_node,
                            "rel_type": edge_type,
                            "rel_conf": self._edge_confidence(neighbor_uri, edge_type, uri),
                        })
        return rows

    def vector_search(
        self,
        table_name: str,
        index_name: str,
        query_embedding: list[float],
        limit: int,
    ) -> list[dict[str, Any]]:
        """Query vector index via sqlite-vec and hydrate matching node properties from Oxigraph."""
        if self.vector_store is None:
            return []
        candidates = self.vector_store.search_vectors(query_embedding, k=limit * 5)
        # B418: accept either instance base — write_node keys vectors at /id/,
        # but many sparql= create templates mint nodes at /data/ (see B418b).
        prefixes = (f"{CID_BASE}{table_name}/", f"{DATA_BASE}{table_name}/")
        matches = [
            (uri, score)
            for uri, score in candidates
            if uri.startswith(prefixes)
        ][:limit]
        if not matches:
            return []

        rows = []
        for uri, score in matches:
            node_props = self._hydrate_node_columns(uri, table_name)
            rows.append({"node": RowDict(node_props), "score": score})
        return rows

    def has_fts(self) -> bool:
        return self.vector_store is not None

    def create_fts_index(self, table: str, index_name: str, properties: list[str]) -> None:
        pass

    def create_vector_index(self, table: str, property: str, index_name: str) -> None:
        pass

    def drop_vector_index(self, table: str, index_name: str) -> None:
        pass

    async def rebuild_vector_index(self, table: str, property: str, index_name: str) -> None:
        pass

    def fts_search(
        self,
        table: str,
        index_name: str,
        query: str,
        limit: int,
        cutoff: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run full-text search against sqlite-vec FTS5 and hydrate matching node properties."""
        if self.vector_store is None:
            return []
        candidates = self.vector_store.search_text(query, k=limit * 5)
        # B418: accept either instance base (see vector_search / B418b).
        prefixes = (f"{CID_BASE}{table}/", f"{DATA_BASE}{table}/")
        matches = [(uri, score) for uri, score in candidates if uri.startswith(prefixes)]
        cols = NODE_COLUMNS.get(table, {})
        rows = []
        for uri, score in matches:
            node_props = {col: None for col in cols}
            for q in self.store.quads_for_pattern(ox.NamedNode(uri), None, None, None):
                pred_uri = q.predicate.value
                if pred_uri.startswith(CAMPY_NS):
                    col_name = pred_uri[len(CAMPY_NS):]
                    if col_name in cols:
                        val = _term_to_python(q.object)
                        if cols[col_name] == "STRING[]":
                            if node_props[col_name] is None:
                                node_props[col_name] = []
                            node_props[col_name].append(val)
                        else:
                            node_props[col_name] = val
            if cutoff is not None:
                created_at = node_props.get("created_at")
                if created_at is not None:
                    try:
                        c_iso = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at)
                        if c_iso <= cutoff:
                            continue
                    except Exception:
                        pass  # Ignore datetime parsing or comparison errors
                if node_props.get("archived"):
                    continue
            rows.append({"node": RowDict(node_props), "score": score})
            if len(rows) >= limit:
                break
        return rows

    async def checkpoint(self) -> bool:
        return True

    def close(self) -> None:
        if getattr(self, "_owned_vector_store", False) and self.vector_store is not None:
            try:
                self.vector_store.close()
            except Exception:
                pass  # Ignore errors if vector store is already closed
        if hasattr(self, "store"):
            del self.store


class RowDict(dict):
    """Dictionary representing a database row with duck-typed access.
    Supports:
    - row["var"] or row.get("var")
    - row["c.var"] or row.get("c.var") (matches "var" if "c.var" not in keys)
    - row[0] (integer index access matching column order)
    """

    def __init__(self, mapping: Iterable[tuple[str, Any]] | dict[str, Any] = (), **kwargs: Any) -> None:
        super().__init__(mapping, **kwargs)
        self._columns = list(self.keys())

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, dict):
            return False
        return super().__eq__(other)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            if 0 <= key < len(self._columns):
                return super().__getitem__(self._columns[key])
            raise IndexError(f"Column index {key} out of range ({len(self._columns)} columns)")
        if key in self:
            return super().__getitem__(key)
        if isinstance(key, str) and "." in key:
            bare = key.split(".", 1)[1]
            if bare in self:
                return super().__getitem__(bare)
        return super().__getitem__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, IndexError):
            return default


STANDARD_PREFIXES = """PREFIX campy: <https://campy.dev/ns#>
PREFIX cid: <https://campy.dev/id/>
PREFIX prov: <http://www.w3.org/ns/prov#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
"""


class IRI(str):
    """B580: an explicit IRI parameter. A plain ``str`` binds as an IRI only when it lies under the store's own bases
    (CID_BASE, CAMPY_NS, DATA_BASE) AND is a syntactically valid IRI; anything else, free text that happens to start
    with "http(s)://" included, binds as a literal. Wrap an external IRI (vocabulary, PROV, schema.org) in ``IRI(...)``."""


# characters an IRI reference may not hold (RFC 3987 / SPARQL IRIREF): whitespace and control characters, <>"{}|^`\
_IRI_FORBIDDEN = re.compile(r'[\x00-\x20<>"{}|^`\\]')


def _is_own_iri(val: str) -> bool:
    return (val.startswith(CID_BASE) or val.startswith(CAMPY_NS) or val.startswith(DATA_BASE)) \
        and not _IRI_FORBIDDEN.search(val)


def _format_sparql_term(val: Any) -> str:
    if val is None:
        return "UNDEF"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, datetime):
        return f'"{_format_datetime(val)}"^^<{_XSD_DATETIME}>'
    if isinstance(val, ox.NamedNode):
        return f"<{val.value}>"
    if isinstance(val, IRI):
        return f"<{val}>"
    if isinstance(val, str):
        if _is_own_iri(val):  # B580: never by an http(s) prefix alone
            return f"<{val}>"
        return str(ox.Literal(val))
    return str(ox.Literal(str(val)))


def _term_to_python(term: Any) -> Any:
    if term is None:
        return None
    if isinstance(term, ox.NamedNode):
        return term.value
    if isinstance(term, ox.BlankNode):
        return str(term)
    if isinstance(term, ox.Literal):
        dt = term.datatype.value
        val = term.value
        if dt.endswith(("#integer", "#int", "#long", "#short", "#byte")):
            return int(val)
        if dt.endswith(("#double", "#float", "#decimal")):
            return float(val)
        if dt.endswith("#boolean"):
            return val.lower() in ("true", "1")
        if dt.endswith("#dateTime"):
            try:
                text = val[:-1] + "+00:00" if val.endswith("Z") else val
                return datetime.fromisoformat(text)
            except Exception:
                return val
        return val
    return term


def _bind_params_to_sparql(sparql: str, params: dict[str, Any] | None) -> str:
    res = sparql.strip()
    if not res.upper().startswith("PREFIX"):
        res = STANDARD_PREFIXES + res

    if not params:
        return res

    remaining = dict(params)

    # 1. Replace empty VALUES ?var { } for collection parameters
    def replace_single_var_values(m: re.Match[str]) -> str:
        var_name = m.group(1).lstrip("?")
        candidates = [var_name, var_name + "s", "ids", "cids", "session_ids", "domains"]
        matched_param = None
        for c in candidates:
            if c in remaining and isinstance(remaining[c], (list, tuple, set)):
                matched_param = c
                break
        if matched_param is not None:
            items = remaining.pop(matched_param)
            formatted = " ".join(_format_sparql_term(x) for x in items)
            return f"VALUES ?{var_name} {{ {formatted} }}"
        return m.group(0)

    res = re.sub(r"VALUES\s+(\?\w+)\s*\{\s*\}", replace_single_var_values, res)

    # 2. Replace empty VALUES (?v1 ?v2) { } for pair parameters
    def replace_pair_var_values(m: re.Match[str]) -> str:
        v1, v2 = m.group(1), m.group(2)
        if "pairs" in remaining and isinstance(remaining["pairs"], (list, tuple, set)):
            items = remaining.pop("pairs")
            formatted_pairs = []
            for item in items:
                if isinstance(item, dict):
                    a_val = item.get("a") or item.get(v1.lstrip("?"))
                    b_val = item.get("b") or item.get(v2.lstrip("?"))
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    a_val, b_val = item[0], item[1]
                else:
                    continue
                formatted_pairs.append(f"({_format_sparql_term(a_val)} {_format_sparql_term(b_val)})")
            formatted = " ".join(formatted_pairs)
            return f"VALUES ({v1} {v2}) {{ {formatted} }}"
        return m.group(0)

    res = re.sub(r"VALUES\s*\(\s*(\?\w+)\s+(\?\w+)\s*\)\s*\{\s*\}", replace_pair_var_values, res)

    # 3. Scalar parameters bound via VALUES block
    scalar_vars = []
    scalar_vals = []
    for k, v in list(remaining.items()):
        if isinstance(v, (list, tuple, set, dict)):
            continue
        if re.search(r"\?" + re.escape(k) + r"\b", res):
            scalar_vars.append(f"?{k}")
            scalar_vals.append(_format_sparql_term(v))

    if scalar_vars:
        vars_block = f"VALUES ({' '.join(scalar_vars)}) {{ ({' '.join(scalar_vals)}) }}"
        m_where = re.search(r"\bWHERE\s*\{", res, re.IGNORECASE)
        if m_where:
            res = res[:m_where.end()] + "\n  " + vars_block + "\n" + res[m_where.end():]

    return res


__all__ = [
    "OxigraphClient",
    "RowDict",
    "STANDARD_PREFIXES",
    "ANNOTATION_CASCADE_SPARQL",
    "with_annotation_cascade",
    "EDGE_REIFICATION",
    "UNCLASSIFIED_ESCALATED_TABLES",
    "classify_edge",
    "literal_for",
    "generate_ulid",
    "mint_occurrence_uri",
    "mint_uri",
    "parse_uri",
    "CAMPY_NS",
    "CID_BASE",
    "PROV_NS",
    "XSD",
    "NODE_COLUMNS",
    "NODE_PRIMARY_KEYS",
    "REL_COLUMNS",
]
