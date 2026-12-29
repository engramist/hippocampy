"""
campy/brain/hippocampus/observations.py -- B472 Phase 3a: the Observation write API.

An Observation is a typed, source-grounded claim a speaker made in a turn
("my sister is a nurse"). This module is the ONLY writer of Observation
nodes. It enforces the grounding rule in code, not by convention: a draft
whose supporting quote is not a verbatim span of its evidence Message is
rejected, so no row can exist without a quote ("no quote, no row").

Design: backlog/plans/B-472-phase3-observations.md sections 3-4. Phase 3a
ships the table, this API and its queries, and nothing that calls them: no
producer, no worker, no retrieval use. `[observations] enabled` (default
false) is read by `observations_enabled()` for the later phases.

Everything goes through `GraphGateway` NamedQueries
(`graph/queries/observations.py`); there is no direct database access here.
KuzuDB / the graph is the single source of truth: nothing is cached.

Idempotency
-----------
A draft whose (subject, predicate, object, time, polarity) matches a live
Observation does not create a second row. It adds an `EVIDENCED_BY` edge to
the existing row (a no-op when that Message already supports it) and bumps
`last_accessed_at`, and the result is `status="duplicate"`. Re-recording the
same draft against the same Message is therefore a no-op, and a second,
independent supporting turn is recorded as evidence rather than as a
duplicate claim. The create is not atomic with the lookup: the Phase 3b
worker is the single writer, so no lock is taken here. A crash between the
node create and its edges is self-healing, because the retry finds the node
by its content hash and adds the missing edges.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from campy.brain.hippocampus import observation_keys as ok
from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.provenance import content_hash

_logger = logging.getLogger(__name__)

# --- the v1 vocabularies (design section 3.3; a predicate is added by review) ---

PREDICATES = frozenset({
    "did", "has_attribute", "is_a", "located_in", "owns",
    "relates_to", "prefers", "plans", "changed_to",
})
POLARITIES = frozenset({"asserted", "negated", "hypothetical", "planned"})
# B587: is the claim still useful in a different chat weeks later? None = not judged.
DURABILITIES = frozenset({"lasting", "one_off", "unsure"})
TIME_PRECISIONS = frozenset({"day", "week", "month", "year", "unknown"})
# 'deterministic' is reserved for Phase 4 rules.
EXTRACTION_METHODS = frozenset({"pattern", "llm"})
# Decision 3: assistant turns are not evidence in Phase 3 (they are capped and
# untrusted, ISSUE-024; B471 covers questions about the assistant's own words).
EVIDENCE_ROLES = frozenset({"user"})

MIN_CONFIDENCE = 0.60          # below this: not written
LOW_CONFIDENCE_CEILING = 0.90  # 0.60-0.90 inclusive -> confidence_low
MAX_EVIDENCE_CHARS = 400
MAX_OBJECT_CHARS = 200
EMBEDDING_DIM = 384
EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

REJECT_REASONS = (
    "evidence_message_missing",
    "evidence_message_archived",
    "evidence_not_user_turn",
    "quote_not_found",
    "bad_predicate",
    "bad_polarity",
    "bad_time_precision",
    "bad_durability",
    "bad_extraction_method",
    "low_confidence",
    "subject_not_grounded",
    "empty_object",
    "evidence_too_long",
    "object_too_long",
    "bad_time_range",
    "bad_embedding",
    "subject_concept_missing",
    "object_concept_missing",
    "shacl_violation",   # B507: the SHACL gate (off by default) rejected the draft
)

_FIRST_PERSON = frozenset({"i", "me", "my", "myself", "mine"})
_FIRST_PERSON_RE = re.compile(r"(?<!\w)(i|i'm|i've|i'd|i'll|me|my|mine|myself)(?!\w)", re.IGNORECASE)
_UNKNOWN_SPEAKER_SUBJECT = "the user"

_QUOTE_TABLE = {
    0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'", 0x2032: "'",
    0x201C: '"', 0x201D: '"', 0x201E: '"', 0x201F: '"', 0x2033: '"',
}


def observations_enabled(config: dict | None) -> bool:
    """`[observations] enabled` (default true; env CAMPY_OBSERVATIONS_ENABLED=0 turns the writer off)."""
    return bool(((config or {}).get("observations") or {}).get("enabled", True))


def observations_retrieval_enabled(config: dict | None) -> bool:
    """`[observations] retrieval` (default true; env `CAMPY_OBSERVATIONS_RETRIEVAL=0` turns it off):
    the bundle's semantic section is fed from Observations (B472 Phase 3c).
    Independent of `enabled`, which gates only the writer: a store built with
    the worker on can be read with this on or off."""
    return bool(((config or {}).get("observations") or {}).get("retrieval", True))


def observations_entities_enabled(config: dict | None) -> bool:
    """`[observations] entities` (default false; env `CAMPY_OBSERVATIONS_ENTITIES=1` turns it on), B504:
    the extractor also proposes each claim's object entity and kind (rule-validated, written as
    Concepts with IS_A / MENTIONS / OBSERVATION_ABOUT edges) and extracts facts stated inside
    requests and plans. Off: prompt, schema and writes are exactly as before."""
    return bool(((config or {}).get("observations") or {}).get("entities", False))

def shacl_gate_enabled(config: dict | None) -> bool:
    """`[observations] shacl_gate` (default FALSE; env `CAMPY_SHACL_GATE=1` turns it on):
    B507. When on, `record_observation` validates each draft against the SHACL
    shapes (hippocampus/shapes/campy_shapes.ttl) before writing and rejects a
    non-conforming one as `shacl_violation`. Off: the writer is unchanged."""
    return bool(((config or {}).get("observations") or {}).get("shacl_gate", False))


def owl_properties_enabled(config: dict | None) -> bool:
    """`[observations] owl_properties` (default FALSE; env `CAMPY_OWL_PROPERTIES=1` turns it on) (B509):
    `has_attribute` names become OWL attribute properties and supersession follows from the
    property (hippocampus/attribute_properties.py). Off: the writer is the base one."""
    return bool(((config or {}).get("observations") or {}).get("owl_properties", False))


def object_roles_enabled(config: dict | None) -> bool:
    """`[observations] object_roles` (default FALSE; env `CAMPY_OBSERVATIONS_OBJECT_ROLES=1` turns it on)
    (B522): each Observation records which Concept is its subject (HAS_SUBJECT) and which its object
    (HAS_OBJECT, with an empty object_id filled from it), next to the untyped OBSERVATION_ABOUT."""
    return bool(((config or {}).get("observations") or {}).get("object_roles", False))


def capture_roles_enabled(config: dict | None) -> bool:
    """`[observations] roles` (default FALSE; env `CAMPY_OBSERVATION_ROLES=1` turns it on) (B564): the extraction
    form also asks for an action, a with list and a place; a rule confirms each span in the turn and writes
    HAS_ACTION / HAS_PARTICIPANT / HAS_PLACE (and extends the B546 object path to physical values). Off: prompt and
    writes are exactly as before. Not in the `principled` profile until its gate passes."""
    return bool(((config or {}).get("observations") or {}).get("roles", False))


def group_subjects_enabled(config: dict | None) -> bool:
    """`[observations] group_subjects` (default FALSE; env `CAMPY_OBSERVATION_GROUP_SUBJECTS=1` turns it on) (item 3,
    user ruling 2026-11-14): the extraction prompt also asks for facts about "we" and people named by relation, and a
    rule anchors them (temporal_lobe/observations/subjects.py). Off: prompt and writes are exactly as before."""
    return bool(((config or {}).get("observations") or {}).get("group_subjects", False))


def group_anchor_enabled(config: dict | None) -> bool:
    """`[observations] group_anchor` (default FALSE; env `CAMPY_OBSERVATION_GROUP_ANCHOR=1`) (user ruling 2026-11-15):
    a "we" fact the extractor already proposes is anchored on the speaker by rule; the prompt is untouched and no
    relation Concept is made (temporal_lobe/observations/subjects.py). Off: writes are exactly as before."""
    return bool(((config or {}).get("observations") or {}).get("group_anchor", False))


def typed_objects_enabled(config: dict | None) -> bool:
    """`[observations] typed_objects` (default FALSE; env `CAMPY_TYPED_OBJECTS=1` turns it on) (B546): the
    object of a fact is linked (HAS_OBJECT) to an existing entity Concept or to an ObjectPhrase node and typed
    (INSTANCE_OF a kind) by rule when an Observation is written. On under the `principled` profile (B545)."""
    return bool(((config or {}).get("observations") or {}).get("typed_objects", False))


def ownership_rule_enabled(config: dict | None) -> bool:
    """`[observations] ownership_rule` (default FALSE; env `CAMPY_OBSERVATIONS_OWNERSHIP_RULE=1` turns it on)
    (B523): a grammar rule over the user's turn (temporal_lobe/observations/ownership.py) writes an
    `owns` Observation, speaker to object Concept, for first-person possession of a known entity."""
    return bool(((config or {}).get("observations") or {}).get("ownership_rule", False))


def observations_supersede_enabled(config: dict | None) -> bool:
    """`[observations] supersede` (default FALSE; env `CAMPY_OBSERVATIONS_SUPERSEDE=1` turns it on) (B499):
    a newer asserted attribute Observation supersedes an older live one about the
    same subject and attribute, and the bundle keeps the superseded one, marked."""
    return bool(((config or {}).get("observations") or {}).get("supersede", False))


def certified_lock_enabled(config: dict | None) -> bool:
    """`[observations] certified_lock` (default TRUE; env `CAMPY_CERTIFIED_LOCK=0` turns it off) (#610):
    keep human-certified nodes live and flag contradicting newer captures for review instead
    of silently overwriting them. Uncertified facts always auto-update."""
    return bool(((config or {}).get("observations") or {}).get("certified_lock", True))


def evergreen_taxonomy_enabled(config: dict | None) -> bool:
    """`[observations] evergreen_taxonomy` (default FALSE; env `CAMPY_EVERGREEN_TAXONOMY=1` turns it on):
    normalize object/kind labels to singular lemmas, link INSTANCE_OF, and walk WordNet BROADER up to ceiling."""
    return bool(((config or {}).get("observations") or {}).get("evergreen_taxonomy", False))


def observation_limit(config: dict | None, default: int = 8) -> int:
    """`[observations] observation_limit`: most Observations the semantic section carries."""
    try:
        return int(((config or {}).get("observations") or {}).get("observation_limit", default))
    except (TypeError, ValueError):
        return default


# --- types ------------------------------------------------------------------------

@dataclass
class ObservationDraft:
    """What a producer proposes. Offsets are not accepted: they are recomputed
    from the quote's position in the Message (never trusted from the producer)."""

    evidence_ref: str                   # id of the supporting Message (required)
    evidence_text: str                  # the verbatim supporting quote (required)
    subject_text: str
    predicate: str
    object_text: str
    extraction_method: str              # 'pattern' | 'llm'
    confidence: float
    rule_version: str | None = None     # e.g. 'pattern-1', 'llm-1'
    polarity: str = "asserted"
    subject_id: str | None = None       # resolved Concept id, if any
    object_id: str | None = None        # resolved Concept id, if the object is an entity
    event_text: str | None = None       # short normalized description, for 'did'
    time_text: str | None = None
    time_start: datetime | None = None
    time_end: datetime | None = None
    time_precision: str | None = None
    speaker: str | None = None          # defaults to the Message's speaker
    observed_at: datetime | None = None  # defaults to the Message's occurred_at / created_at
    text_raw: str | None = None         # defaults to render_observation_text(draft)
    embedding: list[float] | None = None
    attr_cardinality: str | None = None  # B509: the extractor's advice, "one" | "many"; a candidate, never decides
    attr_name: str | None = None         # B511: the extractor's structured attribute, set only after
    attr_value: str | None = None        #       attribute_names.validate_structured passed
    durability: str | None = None        # B587: one of DURABILITIES, decided by durability.decide; None = not judged
    anchor: Any = None                   # item 3: subjects.Anchor of a group or relation subject; not part of the claim


@dataclass(frozen=True)
class WriteResult:
    status: str                         # 'created' | 'duplicate' | 'rejected'
    observation_id: str | None = None
    reason: str | None = None           # one of REJECT_REASONS when rejected
    detail: str | None = None           # B507: for shacl_violation, the failed shapes, ';'-joined

    @property
    def ok(self) -> bool:
        return self.status != "rejected"


@dataclass
class WriteStats:
    """Counts a producer accumulates across drafts (created / duplicate /
    rejected, with rejections broken out by reason)."""

    created: int = 0
    duplicate: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    shacl_shapes: dict[str, int] = field(default_factory=dict)   # B507: failed shape -> count

    def record(self, result: WriteResult) -> WriteResult:
        if result.status == "created":
            self.created += 1
        elif result.status == "duplicate":
            self.duplicate += 1
        else:
            self.rejected[result.reason or "unknown"] = self.rejected.get(result.reason or "unknown", 0) + 1
            if result.reason == "shacl_violation" and result.detail:
                for shape in result.detail.split(";"):
                    self.shacl_shapes[shape] = self.shacl_shapes.get(shape, 0) + 1
        return result


# --- grounding --------------------------------------------------------------------

def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs to one space and unify curly quotes, returning the
    normalized text and, for each normalized char, its index in the original."""
    out: list[str] = []
    index: list[int] = []
    in_space = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if not in_space:
                out.append(" ")
                index.append(i)
            in_space = True
            continue
        in_space = False
        out.append(_QUOTE_TABLE.get(ord(ch), ch))
        index.append(i)
    return "".join(out), index


def locate_quote(message_text: str, quote: str) -> tuple[int, int] | None:
    """Offsets `(start, end)` such that `message_text[start:end]` is `quote`
    modulo whitespace and quote-mark differences, or None when the quote is not
    a verbatim span. Matching is case-sensitive; the first occurrence wins."""
    norm_msg, index = _normalize_with_map(message_text)
    norm_quote, _ = _normalize_with_map(quote)
    norm_quote = norm_quote.strip()
    if not norm_quote:
        return None
    pos = norm_msg.find(norm_quote)
    if pos < 0:
        return None
    start = index[pos]
    last = index[pos + len(norm_quote) - 1]
    return start, last + 1


def _subject_grounded(subject: str, quote: str, *, user_turn: bool) -> bool:
    subj = " ".join(subject.split())
    if not subj:
        return False
    low = subj.lower()
    if re.search(r"(?<!\w)" + re.escape(subj) + r"(?!\w)", quote, re.IGNORECASE):
        return True
    if user_turn and low in _FIRST_PERSON:
        return True
    # No named speaker: a first-person claim is stored about "the user", which
    # still needs a first-person cue in the quote.
    return user_turn and low == _UNKNOWN_SPEAKER_SUBJECT and bool(_FIRST_PERSON_RE.search(quote))


def render_observation_text(draft: ObservationDraft) -> str:
    """The sentence used for search and embedding:
    'Caroline - did - attended an LGBTQ support group (7 May 2023)'."""
    obj = draft.event_text or draft.object_text
    text = f"{draft.subject_text} - {draft.predicate} - {obj}"
    if draft.time_text:
        text += f" ({draft.time_text})"
    return text


def _as_datetime(value: Any) -> datetime | None:
    """A Message's occurred_at / created_at can come back as an ISO string (the
    capture path writes them as plain literals); Observation timestamps are typed."""
    if value is None or isinstance(value, datetime):
        return value
    try:
        text = str(value)
        return datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None


def _norm_key(text: str | None) -> str:
    return " ".join((text or "").split()).lower()


def observation_content_hash(draft: ObservationDraft) -> str:
    """Identity of the claim, independent of which Message or extractor asserts
    it. Polarity is part of it: 'I like hiking' and 'I don't like hiking' are two
    claims, not one."""
    subject = draft.subject_id or _norm_key(draft.subject_text)
    obj = draft.object_id or _norm_key(draft.object_text)
    parts = [subject, draft.predicate, obj, _norm_key(draft.time_text), draft.polarity]
    if draft.time_start is not None:
        # "went there yesterday" said on two different days is two events (B484).
        parts.append(draft.time_start.date().isoformat())
    text = "|".join(parts)
    return content_hash(table="Observation", text=text, source="observation")


# --- the write API ----------------------------------------------------------------

def _reject(reason: str) -> WriteResult:
    return WriteResult("rejected", None, reason)


def _validate_shape(draft: ObservationDraft) -> str | None:
    if draft.predicate not in PREDICATES:
        return "bad_predicate"
    if draft.polarity not in POLARITIES:
        return "bad_polarity"
    if draft.time_precision is not None and draft.time_precision not in TIME_PRECISIONS:
        return "bad_time_precision"
    if draft.durability is not None and draft.durability not in DURABILITIES:
        return "bad_durability"
    if draft.extraction_method not in EXTRACTION_METHODS:
        return "bad_extraction_method"
    if draft.confidence is None or draft.confidence < MIN_CONFIDENCE:
        return "low_confidence"
    if not (draft.object_text or "").strip():
        return "empty_object"
    if len(draft.object_text) > MAX_OBJECT_CHARS:
        return "object_too_long"
    if len((draft.evidence_text or "").strip()) > MAX_EVIDENCE_CHARS:
        return "evidence_too_long"
    if draft.time_start and draft.time_end and draft.time_end < draft.time_start:
        return "bad_time_range"
    if draft.embedding is not None and len(draft.embedding) != EMBEDDING_DIM:
        return "bad_embedding"
    return None


async def _concept_exists(gw: Any, concept_id: str) -> bool:
    rows = await gw.run("observations.get_concept", cid=concept_id)
    return bool(rows)


async def _is_session_project(gw: Any, draft: ObservationDraft) -> bool:
    """B587: the subject is the project the evidence turn's session works on. The graph states that
    (SENT_IN / WORKING_ON / ABOUT_PROJECT), so the quote need not name the project."""
    if not draft.subject_id:
        return False
    rows = await gw.run("session_subjects.message_projects", mid=draft.evidence_ref)
    return any(r.get("project_id") == draft.subject_id for r in rows or [])


async def record_observation(
    db: Any,
    draft: ObservationDraft,
    *,
    allowed_roles: frozenset[str] = EVIDENCE_ROLES,
    config: dict | None = None,
    supersede: bool = False,
) -> WriteResult:
    """Validate `draft` against its evidence Message and write it.

    Rejections (a `WriteResult` with `status="rejected"` and a reason from
    `REJECT_REASONS`; nothing is written):
      - the draft's shape: predicate / polarity / time precision / method not in
        their sets, confidence below 0.60, empty or over-long object, over-long
        quote, time_end before time_start, an embedding that is not 384 floats;
      - the evidence Message is missing, archived, or not a user turn;
      - the quote is not a verbatim span of the Message (whitespace and quote
        marks aside);
      - the subject is neither in the quote nor a first-person word on a user turn;
      - subject_id / object_id name a Concept that does not exist;
      - with `[observations] shacl_gate` on (default off), the draft does not
        conform to the SHACL shapes (`shacl_violation`; B507).

    A draft matching a live Observation adds evidence to it instead (see the
    module docstring) and returns `status="duplicate"`.

    `supersede` (B499, `[observations] supersede`, default off): after a
    `created` asserted `has_attribute` Observation, apply `_supersede_attributes`.
    """
    reason = _validate_shape(draft)
    if reason:
        return _reject(reason)

    gw = get_gateway(db)
    rows = await gw.run("observations.get_message", mid=draft.evidence_ref)
    if not rows:
        return _reject("evidence_message_missing")
    msg = rows[0]
    if msg.get("archived"):
        return _reject("evidence_message_archived")
    role = msg.get("role")
    if role not in allowed_roles:
        return _reject("evidence_not_user_turn")

    span = locate_quote(msg.get("text_raw") or "", draft.evidence_text or "")
    if span is None:
        return _reject("quote_not_found")
    start, end = span
    quote = (msg.get("text_raw") or "")[start:end]
    if len(quote) > MAX_EVIDENCE_CHARS:
        return _reject("evidence_too_long")
    if not _subject_grounded(draft.subject_text, quote, user_turn=(role == "user")) \
            and not await _is_session_project(gw, draft):
        return _reject("subject_not_grounded")

    if draft.subject_id and not await _concept_exists(gw, draft.subject_id):
        return _reject("subject_concept_missing")
    if draft.object_id and not await _concept_exists(gw, draft.object_id):
        return _reject("object_concept_missing")

    observed_at = _as_datetime(draft.observed_at or msg.get("occurred_at") or msg.get("created_at"))
    time_precision = draft.time_precision or ("unknown" if draft.time_text else None)

    if shacl_gate_enabled(config):
        failed = _shacl_failures(draft, msg, quote, start, end, observed_at, time_precision)
        if failed:
            _logger.warning("[Observations] SHACL gate rejected a draft for msg=%s: %s",
                            str(draft.evidence_ref)[:8], "; ".join(failed))
            return WriteResult("rejected", None, "shacl_violation", ";".join(failed))

    now = datetime.now(timezone.utc)
    key = observation_content_hash(draft)
    existing = await gw.run("observations.find_live_by_hash", key=key)
    if existing:
        oid = existing[0]["observation_id"]
        await gw.run("observations.link_evidenced_by", oid=oid, mid=draft.evidence_ref)
        await gw.run("observations.touch_observation", oid=oid, now=now)
        await _link_concepts(gw, oid, draft, roles=object_roles_enabled(config))
        if draft.durability:
            await gw.run("observations.set_durability", oid=oid, durability=draft.durability)
        return WriteResult("duplicate", oid)

    oid = str(uuid.uuid4())
    text_raw = draft.text_raw or render_observation_text(draft)
    await gw.run(
        "observations.create_observation",
        observation_id=oid,
        subject_text=draft.subject_text.strip(),
        subject_id=draft.subject_id,
        predicate=draft.predicate,
        object_text=draft.object_text.strip(),
        object_id=draft.object_id,
        event_text=draft.event_text,
        time_text=draft.time_text,
        time_start=draft.time_start,
        time_end=draft.time_end,
        time_precision=time_precision,
        speaker=draft.speaker or msg.get("speaker"),
        polarity=draft.polarity,
        confidence=float(draft.confidence),
        confidence_low=draft.confidence <= LOW_CONFIDENCE_CEILING,
        extraction_method=draft.extraction_method,
        rule_version=draft.rule_version,
        evidence_start=start,
        evidence_end=end,
        evidence_text=quote,
        text_raw=text_raw,
        embedding=draft.embedding,
        embedding_model=EMBEDDING_MODEL if draft.embedding is not None else None,
        embedding_dim=EMBEDDING_DIM if draft.embedding is not None else None,
        source=f"loop:observation:{draft.extraction_method}",
        observed_at=observed_at,
        evidence_ref=draft.evidence_ref,
        content_hash=key,
        now=now,
    )
    await gw.run("observations.link_evidenced_by", oid=oid, mid=draft.evidence_ref)
    await _link_concepts(gw, oid, draft, roles=object_roles_enabled(config))
    if draft.durability:
        await gw.run("observations.set_durability", oid=oid, durability=draft.durability)
    if draft.predicate == "has_attribute" and owl_properties_enabled(config):
        # B509: the attribute is a property node; only a functional property supersedes. This
        # replaces B499's string rule, which cannot tell "age" from "hobby".
        from campy.brain.hippocampus import attribute_properties as ap
        from campy.brain.hippocampus.kinds import closematch_threshold

        try:
            await ap.apply(gw, oid, draft, msg, now, closematch=closematch_threshold(config),
                           embed=_property_embedder(config), certified_lock=certified_lock_enabled(config))
        except Exception:   # the Observation is written; a property failure must not lose the turn
            _logger.warning("[Observations] attribute property failed for %s", oid[:8], exc_info=True)
    elif supersede and draft.predicate == "has_attribute" and draft.polarity == "asserted":
        await _supersede_attributes(gw, oid, draft, msg, now, certified_lock=certified_lock_enabled(config))
    if evergreen_taxonomy_enabled(config) and draft.object_id and draft.object_id != draft.subject_id:
        try:
            from campy.brain.hippocampus.evergreen_taxonomy import enrich_concept_inline

            await enrich_concept_inline(
                gw,
                draft.object_id,
                draft.object_text,
                config=config,
            )
        except Exception:
            _logger.warning(
                "[Observations] evergreen_taxonomy inline enrichment failed for %s",
                oid[:8],
                exc_info=True,
            )
    return WriteResult("created", oid)


def _property_embedder(config: dict | None):
    """label -> vector for the optional property CLOSE_MATCH, or None when that is off."""
    from campy.brain.hippocampus.kinds import closematch_threshold

    if closematch_threshold(config) <= 0:
        return None
    from campy.brain.hippocampus.graph import embeddings as emb

    return lambda text: emb.embed(text, model_name=EMBEDDING_MODEL)


_SHACL_WARNED: set[str] = set()   # once-per-process warnings already logged (B514)


def _warn_shacl_unavailable(exc: BaseException) -> None:
    """B514: log once per process that the SHACL gate is skipped (pyshacl/rdflib missing)."""
    if "unavailable" not in _SHACL_WARNED:
        _SHACL_WARNED.add("unavailable")
        _logger.warning("[Observations] SHACL gate skipped: pyshacl/rdflib not importable (%s)", exc)


def _shacl_failures(
    draft: ObservationDraft, msg: dict, quote: str, start: int, end: int,
    observed_at: datetime | None, time_precision: str | None,
) -> list[str]:
    """B507: the blocking SHACL failures for `draft` as it would be written
    (shape names, de-duplicated, in order); empty when it conforms."""
    try:
        from campy.brain.hippocampus.shapes import validator   # lazy: imports pyshacl/rdflib
    except ImportError as exc:    # B514: a missing package must never crash ingest
        _warn_shacl_unavailable(exc)
        return []

    fields = {
        "observation_id": "candidate",   # the real id is minted at create time
        "subject_text": draft.subject_text.strip(), "subject_id": draft.subject_id,
        "predicate": draft.predicate, "object_text": draft.object_text.strip(),
        "object_id": draft.object_id, "event_text": draft.event_text,
        "time_text": draft.time_text, "time_start": draft.time_start, "time_end": draft.time_end,
        "time_precision": time_precision, "speaker": draft.speaker or msg.get("speaker"),
        "polarity": draft.polarity, "confidence": draft.confidence,
        "extraction_method": draft.extraction_method, "rule_version": draft.rule_version,
        "evidence_start": start, "evidence_end": end, "evidence_text": quote,
        "observed_at": observed_at, "evidence_ref": draft.evidence_ref,
    }
    try:
        report = validator.validate_observation_candidate(fields, msg)
    except ImportError as exc:    # pyshacl / rdflib imported lazily inside the validator
        _warn_shacl_unavailable(exc)
        return []
    return list(dict.fromkeys(f.key for f in validator.blocking(report)))


# --- B499: rule-based supersession of attribute Observations ------------------------
# The matching rules (attribute key, value type, subject) live in `observation_keys`.

def _when(row: dict) -> tuple[datetime, datetime]:
    """Sort key (event time, then write time) as aware UTC datetimes."""
    floor = datetime.min.replace(tzinfo=timezone.utc)

    def aware(v: Any) -> datetime | None:
        d = _as_datetime(v)
        return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)

    created = aware(row.get("created_at")) or floor
    return aware(row.get("observed_at")) or created, created


async def _supersede_attributes(
    gw: Any,
    oid: str,
    draft: ObservationDraft,
    msg: dict,
    now: datetime,
    *,
    certified_lock: bool = True,
) -> None:
    """Link a new attribute Observation into the supersession chain. Pure rules, no model.

    Candidates: live, asserted `has_attribute` Observations about the same subject
    (`observation_keys.same_subject`: a resolved id, else the text with first-person
    forms keyed by speaker) that name the same attribute (`same_attribute_new_value`:
    tolerant token match plus a value-type check) with a different value.
    Against each, the one with the earlier `observed_at` (ties: `created_at`) is
    marked superseded (`superseded_by`, `superseded_at` = the newer one's event
    time, reason `replaced`) and gets a `DEPRECATED_BY` edge to the newer one.
    So an out-of-order ingest marks the NEW row superseded instead. Nothing is
    deleted: both rows stay in the graph."""
    mine_key = ok.parse_attribute(draft.object_text)
    if mine_key is None:
        return
    speaker = draft.speaker or msg.get("speaker")
    me_subject = (draft.subject_id, draft.subject_text, speaker)
    rows: dict[str, dict] = {}
    if draft.subject_id:
        for r in await gw.run("observations.live_attributes_by_subject_id", sid=draft.subject_id):
            rows[dict(r).get("observation_id")] = dict(r)
    for variant in ok.subject_text_variants(draft.subject_text):
        for r in await gw.run("observations.live_attributes_by_subject_text", stext=variant):
            rows[dict(r).get("observation_id")] = dict(r)
    me = await gw.run("observations.get_observation", oid=oid)
    if not me:
        return
    mine = dict(me[0])
    for other, row in rows.items():
        if not other or other == oid:
            continue
        if not ok.same_subject(me_subject, (row.get("subject_id"), row.get("subject_text"), row.get("speaker"))):
            continue
        if not ok.same_attribute_new_value(mine_key, ok.parse_attribute(row.get("object_text"))):
            continue
        old, new = (row, mine) if _when(row) <= _when(mine) else (mine, row)
        if old is mine and mine.get("superseded_by"):
            continue              # already superseded by a newer live row
        # #610 (B582): when certified_lock is enabled (default), never silently deprecate
        # a human-certified Observation; keep it authoritative and flag the newer candidate.
        if old.get("certified_at") and certified_lock:
            await gw.run(
                "observations.flag_certified_conflict",
                candidate_oid=new["observation_id"],
                certified_oid=old["observation_id"],
            )
            continue
        at = _as_datetime(new.get("observed_at")) or now
        mark_q = "observations.mark_superseded" if certified_lock else "observations.mark_superseded_force"
        link_q = "observations.link_deprecated_by" if certified_lock else "observations.link_deprecated_by_force"
        await gw.run(mark_q, oid=old["observation_id"],
                     by=new["observation_id"], at=at, reason="replaced")
        await gw.run(link_q, oid=old["observation_id"], by=new["observation_id"])
        if old is mine:
            mine["superseded_by"] = new["observation_id"]


async def certify_node(
    gw: Any,
    node_type: str,
    node_id: str,
    certified_by: str,
    certified_at: datetime | None = None,
) -> dict[str, Any]:
    """#610 (B582): mark an Observation, Decision, or Constraint as human-certified."""
    at = certified_at or datetime.now(timezone.utc)
    key = (node_type or "").strip().lower()
    if key == "observation":
        await gw.run("observations.certify_observation", oid=node_id, by=certified_by, at=at)
    elif key == "decision":
        await gw.run("observations.certify_decision", did=node_id, by=certified_by, at=at)
    elif key == "constraint":
        await gw.run("observations.certify_constraint", cid=node_id, by=certified_by, at=at)
    else:
        raise ValueError(f"Unsupported certifiable node_type: {node_type!r}")
    return {
        "node_type": node_type,
        "node_id": node_id,
        "certified_by": certified_by,
        "certified_at": at.isoformat(),
    }


async def list_certified_conflicts(gw: Any, status: str = "pending_review") -> list[dict[str, Any]]:
    """#610 (B582): list automated candidates flagged as conflicting with certified Observations."""
    rows = await gw.run("observations.list_certified_conflicts", status=status)
    return [dict(r) for r in (rows or [])]


async def resolve_certified_conflict(
    gw: Any,
    candidate_oid: str,
    resolution: str = "resolved_keep_certified",
) -> dict[str, Any]:
    """#610 (B582): record human resolution of a certified-node conflict."""
    if resolution not in ("resolved_keep_certified", "resolved_accept_candidate"):
        raise ValueError(f"Invalid conflict resolution: {resolution!r}")
    await gw.run("observations.resolve_certified_conflict", candidate_oid=candidate_oid, status=resolution)
    return {"candidate_oid": candidate_oid, "conflict_status": resolution}


async def _link_concepts(gw: Any, oid: str, draft: ObservationDraft, *, roles: bool = False) -> None:
    for cid in dict.fromkeys(c for c in (draft.subject_id, draft.object_id) if c):
        await gw.run("observations.link_about_concept", oid=oid, cid=cid)
    if roles:
        await write_roles(gw, oid, subject_id=draft.subject_id, object_id=draft.object_id)


async def write_roles(gw: Any, oid: str, *, subject_id: str | None = None, object_id: str | None = None) -> None:
    """B522: record the subject and object Concepts of an Observation as HAS_SUBJECT / HAS_OBJECT
    (each at most one, the first written wins) and fill an empty `object_id` from the object edge.
    Idempotent; the caller decides whether the flag allows it. An object equal to the subject is
    not an object."""
    if subject_id:
        await gw.run("observations.link_subject", oid=oid, cid=subject_id)
    if object_id and object_id != subject_id:
        await gw.run("observations.link_object", oid=oid, cid=object_id)
        await gw.run("observations.set_object_id_from_role", oid=oid)


# --- reads --------------------------------------------------------------------------

async def get_observation(db: Any, observation_id: str) -> dict | None:
    rows = await get_gateway(db).run("observations.get_observation", oid=observation_id)
    return dict(rows[0]) if rows else None


async def observations_for_message(db: Any, message_id: str) -> list[dict]:
    """Live Observations a Message supports, in turn order."""
    rows = await get_gateway(db).run("observations.for_message", mid=message_id)
    return [dict(r) for r in rows]


async def observations_for_concept(db: Any, concept_id: str) -> list[dict]:
    """Live Observations linked to a Concept as subject or entity object."""
    rows = await get_gateway(db).run("observations.for_concept", cid=concept_id)
    return [dict(r) for r in rows]


async def evidence_message_ids(db: Any, observation_id: str) -> list[str]:
    """Every Message that supports an Observation (the first is its evidence_ref)."""
    rows = await get_gateway(db).run("observations.evidence_messages", oid=observation_id)
    return [r["message_id"] for r in rows]
