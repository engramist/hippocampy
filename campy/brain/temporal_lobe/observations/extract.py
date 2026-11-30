"""
B472 Phase 3b: per-turn Observation extraction.

For one USER turn, a short LLM prompt proposes (subject, predicate, object,
time text, polarity, quote); each proposal becomes an `ObservationDraft` and goes
through `hippocampus.observations.record_observation`, the only writer, which
rejects any draft whose quote is not a verbatim span of the turn ("no quote,
no row"). The model never writes anything and never sets a Concept id.

Concept linking (design section 6): subject and object resolve to EXISTING
Concepts only, by exact text then by label (the B472 Phase 2 lookups). This
module never creates a Concept; an unmatched name is stored as text with a NULL
id. That is the B473 rule for LLM relations ("LLM relations need existing
endpoints") applied here, so the extractor cannot refill the graph with the
bare Concepts B473 removed.

The LLM call is synchronous (`client.chat`), so it runs via `asyncio.to_thread`
exactly as the Loop's LLM steps do since B468; the event loop is never blocked.

Time (B484, M4.2): the phrase is stored as written in `time_text`, and
`timeparse.normalize_time` resolves it against the turn's date into
`time_start`/`time_end`/`time_precision` (NULL when it cannot be resolved).

Not here: pronoun resolution beyond the
speaker (Phase 4), the pattern route and batching (design 5a/2; 3b is per turn).
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from campy.brain.hippocampus import observations as obs
from campy.brain.hippocampus.concept_links import concept_index, graph_linking_enabled, link_observation_concepts
from campy.brain.hippocampus.kinds import closematch_threshold, kind_hygiene_enabled, skos_vocab_enabled, wordnet_kinds_enabled
from campy.brain.hippocampus.graph import embeddings as emb
from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.temporal_lobe.observations import entities as ent
from campy.brain.temporal_lobe.observations import typed_objects
from campy.brain.temporal_lobe.observations.timeparse import normalize_time
from campy.brain.hippocampus.entity_admission import admit_turn_parsed, names_in  # B544
from campy.brain.temporal_lobe.observations import evidence_entities as evid  # B554
from campy.brain.temporal_lobe.observations import roles as roles_mod  # B564
from campy.brain.temporal_lobe.observations import subjects as subjects_mod  # item 3

_logger = logging.getLogger(__name__)

_UNSET = object()          # sentinel: "not built yet" (None means "could not be built")
RULE_VERSION = "llm-1"
MAX_TOKENS = 512            # a JSON array of a handful of short objects
MAX_PER_TURN = 8            # proposals beyond this are dropped and counted
MIN_WORDS = 3               # shorter turns carry no claim worth an LLM call
DEFAULT_CONFIDENCE = 0.75   # when the model gives none
_FIRST_PERSON = frozenset({"i", "me", "my", "myself", "mine", "i'm", "i've", "i'd", "i'll"})

SYSTEM_PROMPT = (
    "You extract facts that a speaker states in one chat message. "
    "Reply with a JSON array and nothing else."
)

PROMPT_TEMPLATE = """Extract the facts the speaker states about themselves or about a named person in this message.

Speaker: {speaker}
Date of message: {date}
Message: \"\"\"{text}\"\"\"

Each fact is a JSON object with these keys:
- "subject": who or what the fact is about, copied exactly as written in the message ("I", "my sister", "Caroline"). Never replace a pronoun or "I" with a name.
- "predicate": one of
    did (an event the subject took part in), has_attribute (a property; put "name: value" in object, e.g. "job: nurse"),
    is_a (a type or role), located_in (where the subject lives or is based), owns (possession),
    relates_to (a relationship to another person; put "relation: person" in object, e.g. "friend: Melanie"),
    prefers (a like or dislike), plans (an intention or a future event), changed_to (a stated change of state)
- "object": the value, as short as possible
- "time": the time phrase exactly as written ("last Saturday", "7 May 2023"), or null
- "polarity": "asserted", "negated", "hypothetical" or "planned"
- "quote": the exact words from the message that state the fact, copied character for character
- "confidence": a number from 0 to 1

Rules:
- Only facts stated in the message. No inference, no outside knowledge.
- Opinions about the world, questions and requests are not facts: skip them.
- A future event or intention uses predicate "plans", never "did".
- Keep relative times as written; do not convert them to dates.
- If the message states no such fact, reply with [].

JSON array:"""

# B504 (flag `[observations] entities`). Applied by string replacement so that with the flag
# off the prompt is byte-identical to PROMPT_TEMPLATE. Structural, not rewording: it changes
# WHAT is captured (an entity and its kind per claim; facts inside requests and plans) and
# adds two output fields that rules then validate against the turn.
_ENTITY_FIELDS = """- "object_entity": the named thing the fact is about (a product, place, title, person, event), copied exactly as written in the message, or null
- "object_kind": the kind of that thing in one to three lower-case words ("model kit", "national park", "video editing software"), or null
- "confidence": a number from 0 to 1
"""
_REQUEST_RULE_OLD = "- Opinions about the world, questions and requests are not facts: skip them.\n"
_REQUEST_RULE_NEW = (
    "- Opinions about the world are not facts. A question or request is not itself a fact, "
    "but facts the speaker states about themselves inside it are.\n"
    "- A value stated in passing inside a plan or request (\"to beat my personal best of 25:50\") "
    "is also a has_attribute fact.\n"
)
ENTITY_PROMPT_TEMPLATE = (
    PROMPT_TEMPLATE
    .replace('- "confidence": a number from 0 to 1\n', _ENTITY_FIELDS, 1)
    .replace(_REQUEST_RULE_OLD, _REQUEST_RULE_NEW, 1)
)
assert ENTITY_PROMPT_TEMPLATE != PROMPT_TEMPLATE
# B509 (flag `[observations] owl_properties`): one more output field, the model's advice on whether
# an attribute can hold only one current value. Stored as a candidate count; rules decide.
_CARDINALITY_FIELD = (
    '- "cardinality": for has_attribute facts only: "one" if a person can have only one current value '
    'of this attribute (age, job, home city), "many" if several can hold at once (hobby, pet, '
    'place visited); otherwise null\n- "confidence": a number from 0 to 1\n')
# B511 (same flag): the attribute as a name and a value, for rules to validate against the turn.
_ATTRIBUTE_FIELD = (
    '- "attribute": for has_attribute facts only: {{"name": a short noun phrase naming the attribute '
    '("age", "job", "followers", "page"), "value": its value copied exactly as written in the message}}; '
    'null if the fact is not an attribute that has a name\n- "confidence": a number from 0 to 1\n')
ENTITY_MAX_TOKENS = 768     # two more short fields per fact
# Item 3 (flag `[observations] group_subjects`, user ruling 2026-11-14): who a fact may be about. Applied by string
# replacement, so with the flag off the prompt is byte-identical. The nine predicates and every other rule stay.
_SUBJECTS_OLD = "Extract the facts the speaker states about themselves or about a named person in this message."
_SUBJECTS_NEW = ("Extract the facts the speaker states about themselves, about a group they are part of "
                 '("we", "my sister and I"), or about a person they name or name by relation ("Anna", "my kids") '
                 "in this message.")
_SUBJECT_EXAMPLES_OLD = '("I", "my sister", "Caroline")'
_SUBJECT_EXAMPLES_NEW = '("I", "we", "my kids", "my sister", "Caroline")'

ROLES_LOG_EVERY = 25     # B564: log the cumulative roles counts every this many turns that made a roles call
_roles_logged: dict[str, int] = {}     # the last counts logged (mutated in place)


def log_roles_counts(stats: "ObservationWorkerStats") -> bool:
    """One INFO line `[Roles] counts {...}` (cumulative), only when the counts changed since the last line, so an
    idle worker does not repeat it. Returns whether it logged."""
    snap = {k: v for k, v in sorted(stats.roles.items()) if v}
    if not snap or snap == _roles_logged:
        return False
    _roles_logged.clear()
    _roles_logged.update(snap)
    _logger.info("[Roles] counts %s", snap)
    return True


@dataclass
class ObservationWorkerStats:
    """Counts the worker accumulates (redacted metadata only: no content)."""

    turns: int = 0
    skipped_not_user: int = 0
    skipped_no_message: int = 0
    skipped_short: int = 0
    llm_calls: int = 0
    llm_failed: int = 0
    malformed: int = 0           # reply was not a JSON array of objects
    proposed: int = 0
    truncated_proposals: int = 0
    created: int = 0
    duplicate: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    shacl_shapes: dict[str, int] = field(default_factory=dict)   # B507: failed shape -> count (gate on)
    linked_subject: int = 0
    linked_object: int = 0
    time_resolved: int = 0       # drafts whose time phrase resolved to a date range
    time_unresolved: int = 0     # drafts with a time phrase that did not
    entity_rejected: int = 0     # B504: proposed entity failed the rules (not in turn, pronoun, too long)
    kind_rejected: int = 0       # B504: proposed kind failed the rules
    entities_linked: int = 0     # B504: claims linked to a validated entity Concept
    kinds_linked: int = 0        # B504: entity -IS_A-> kind edges written (B508: INSTANCE_OF / BROADER)
    kinds_created: int = 0       # B508: new kind Concepts in the scheme
    kinds_reused: int = 0        # B508: a proposed kind matched an existing prefLabel/altLabel
    kinds_broader: int = 0       # B508: kind -BROADER-> kind edges (head-noun containment)
    kinds_close_match: int = 0   # B508: advisory CLOSE_MATCH edges
    kinds_dropped_meta: int = 0   # B525: a proposed kind was a meta-noun (name, thing, ...) and dropped
    kinds_wordnet: int = 0        # B534: kind BROADER links proposed from WordNet hypernyms
    kind_alt_labels: int = 0     # B508: altLabels accumulated on kinds
    typed_objects: dict[str, int] = field(default_factory=dict)   # B546: counts of the typed-object rule (flag on)
    roles: dict[str, int] = field(default_factory=dict)           # B564: counts of the roles rule (flag on)
    subjects: dict[str, int] = field(default_factory=dict)        # item 3: group / relation subjects (flag on)
    entity_concepts_created: int = 0   # B504: new Concepts (entity or kind)
    predicate_normalised: int = 0  # B567: a proposed predicate mapped to the allowed form with the same lemma
    cut_replies: int = 0         # B568: replies cut before the array closed, with complete facts kept
    salvaged_items: int = 0      # B568: the complete facts kept from cut replies
    queue_dropped: int = 0       # set by the daemon when the queue is full
    errors: int = 0              # a turn that raised (logged, skipped)

    def as_details(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if k not in ("rejected", "shacl_shapes") and v}
        if self.rejected:
            d["rejected"] = dict(self.rejected)
        if self.shacl_shapes:
            d["shacl_shapes"] = dict(self.shacl_shapes)
        return d

    def merge_write(self, ws: obs.WriteStats) -> None:
        self.created += ws.created
        self.duplicate += ws.duplicate
        for reason, n in ws.rejected.items():
            self.rejected[reason] = self.rejected.get(reason, 0) + n
        for shape, n in ws.shacl_shapes.items():
            self.shacl_shapes[shape] = self.shacl_shapes.get(shape, 0) + n


# --- prompt and parsing -----------------------------------------------------------

def build_messages(text: str, speaker: str | None, occurred_at: Any, max_chars: int = 600,
                   *, entities: bool = False, cardinality: bool = False,
                   group_subjects: bool = False) -> list[dict]:
    """The chat messages for one turn. The speaker and the turn's date go in so
    "I"/"my" attach to the speaker and relative time can be kept as written."""
    body = " ".join((text or "").split())[:max_chars]
    date = str(occurred_at)[:10] if occurred_at else "unknown"
    template = ENTITY_PROMPT_TEMPLATE if entities else PROMPT_TEMPLATE
    if cardinality:
        template = template.replace('- "confidence": a number from 0 to 1\n', _CARDINALITY_FIELD, 1)
        template = template.replace('- "confidence": a number from 0 to 1\n', _ATTRIBUTE_FIELD, 1)
    if group_subjects:
        template = template.replace(_SUBJECTS_OLD, _SUBJECTS_NEW, 1).replace(_SUBJECT_EXAMPLES_OLD,
                                                                            _SUBJECT_EXAMPLES_NEW, 1)
    prompt = template.format(
        speaker=(speaker or "unknown"), date=date, text=body.replace('"""', "'''"),
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]


def predicate_lemma_key(predicate: str) -> str:
    """B567: the lemma key of a predicate: words joined by "_", the first word (the verb) reduced to its lemma with
    WordNet ("prefers" -> "prefer", "relates to" -> "relate_to", "has_attribute" -> "have_attribute"). Without WordNet
    the key is the predicate itself, so nothing is mapped."""
    from campy.brain.temporal_lobe.lexicon import wordnet as wn_lex
    parts = [w for w in predicate.lower().replace(" ", "_").split("_") if w]
    if not parts:
        return ""
    wn = wn_lex._wn()
    if wn is not None:
        parts[0] = wn.morphy(parts[0], "v") or parts[0]
    return "_".join(parts)


@functools.lru_cache(maxsize=1)
def predicate_by_lemma() -> dict[str, str]:
    """B567: lemma key -> allowed predicate, derived once from `observations.PREDICATES` (the nine), never a list of
    seen errors: "prefer" -> "prefers", "plan" -> "plans", "do" -> "did", "relate_to" -> "relates_to". A form whose key
    matches no allowed predicate ("wrote", "was") is still rejected by the predicate check."""
    return {predicate_lemma_key(p): p for p in obs.PREDICATES}


def parse_observations(raw: str | None) -> list[dict] | None:
    """Parse the model's reply into a list of dicts. None means the reply was
    malformed (not JSON, or not a list of objects); an empty list means "no
    facts". Defensive: strips code fences and prose around the array."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    candidates = [text]
    lo, hi = text.find("["), text.rfind("]")
    if 0 <= lo < hi:
        candidates.append(text[lo:hi + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            inner = data.get("observations", data.get("facts"))
            data = inner if isinstance(inner, list) else None
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)] if all(isinstance(x, dict) for x in data) else None
    return None


def salvage_cut_reply(raw: str | None) -> list[dict]:
    """B568: the complete top-level objects of a JSON array that was cut off before it closed (the reply reached the
    output token limit). Objects are decoded one by one from the opening "[" until one fails; the partial last one is
    dropped. Returns [] when the reply is not a cut array (no "[", or the array is closed: then it is malformed for
    another reason, such as a stray quote, and stays rejected) or holds no complete object. Every kept object goes
    through the same rules as any proposal."""
    if not raw:
        return []
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    start = text.find("[")
    if start < 0 or text.rstrip().rstrip("`").rstrip().endswith("]"):
        return []
    decoder = json.JSONDecoder()
    items: list[dict] = []
    pos = start + 1
    while True:
        nxt = text.find("{", pos)
        if nxt < 0:
            break
        between = text[pos:nxt].strip().strip(",").strip()
        if between:                      # anything but whitespace and commas between items: not a clean array
            break
        try:
            obj, end = decoder.raw_decode(text, nxt)
        except ValueError:
            break
        if not isinstance(obj, dict):
            break
        items.append(obj)
        pos = end
    return items


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple, set)):
        return None          # never stringify a container into a Python repr (B506)
    s = " ".join(str(value).split())
    return s or None


_OBJECT_NAME_KEYS = ("name", "attribute", "key", "field")
_OBJECT_VALUE_KEYS = ("value", "amount")


def _render_object(value: Any) -> str | None:
    """The stored text for a claim's `object`: a string as-is, a mapping as
    `name: value`, a list of scalars joined by "; ". None when it cannot be
    rendered sensibly (nested containers, unknown multi-key mappings). B506."""
    if isinstance(value, dict):
        if len(value) == 1:
            name, val = next(iter(value.items()))
            if val is not None and not _is_scalar(val):
                return None
            name_s, val_s = _clean(name), _clean(val)
            if not name_s:
                return None
            return f"{name_s}: {val_s}" if val_s else name_s
        name_k = next((k for k in _OBJECT_NAME_KEYS if k in value), None)
        if name_k is None:
            return None
        val_k = next((k for k in _OBJECT_VALUE_KEYS if k in value), None)
        if not all(_is_scalar(value[k]) or value[k] is None for k in (name_k, val_k) if k):
            return None
        if set(value) - {name_k, val_k}:
            return None
        name_s = _clean(value[name_k])
        val_s = _clean(value[val_k]) if val_k else None
        if not name_s:
            return None
        return f"{name_s}: {val_s}" if val_s else name_s
    if isinstance(value, (list, tuple)):
        if not value or not all(_is_scalar(x) for x in value):
            return None
        parts = [_clean(x) for x in value]
        return "; ".join(p for p in parts if p) or None
    return _clean(value)


def _is_scalar(x: Any) -> bool:
    return isinstance(x, (str, int, float, bool))


def _confidence(value: Any) -> float:
    try:
        c = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CONFIDENCE
    return c if 0.0 <= c <= 1.0 else DEFAULT_CONFIDENCE


# --- concept linking (existing Concepts only) -------------------------------------

def _row_concept_id(row: Any) -> str | None:
    for key in ("concept_id", "c.concept_id"):
        try:
            v = row.get(key)
        except AttributeError:
            v = None
        if v:
            return v
    try:
        return row[0]
    except (KeyError, IndexError, TypeError):
        return None


async def find_existing_concept(gw: Any, text: str | None) -> str | None:
    """A live Concept by exact text (case-insensitive), else by one of its
    labels. Never creates one."""
    if not text or len(text) > 80:
        return None
    for q in ("orchestrator.find_endpoint_concept", "orchestrator.find_concept_by_label_text"):
        try:
            rows = await gw.run(q, t=text)
        except Exception:
            _logger.debug("concept lookup %s failed", q, exc_info=True)
            continue
        if rows:
            cid = _row_concept_id(rows[0])
            if cid:
                return cid
    return None


def _object_candidates(predicate: str, object_text: str) -> list[str]:
    """Strings to try as an entity object: the value, and the part after
    "relation:" for relates_to / changed_to. Attributes are literals."""
    if predicate == "has_attribute":
        return []
    out = [object_text]
    if ":" in object_text:
        out.append(object_text.split(":", 1)[1].strip())
    return [c for c in out if c]


def _is_named(speaker: str | None) -> bool:
    s = (speaker or "").strip()
    return bool(s) and any(ch.isalpha() for ch in s) and s.lower() not in {"user", "assistant", "unknown"} \
        and not re.fullmatch(r"speaker[\s_-]*\d+", s, re.IGNORECASE)


# --- one turn ---------------------------------------------------------------------

async def process_turn(
    db: Any,
    config: dict,
    llm_client: Any,
    message_id: str,
    stats: ObservationWorkerStats,
    *,
    embedding_model: str = obs.EMBEDDING_MODEL,
) -> int:
    """Extract and write the Observations of one Message (the LLM pass, `_extract_turn`), then, with
    `[observations] ownership_rule` on, the first-person possession rule (B523) over the same turn,
    after the entities it can name are linked. The rule needs no LLM, so it also runs on turns the
    extractor skips. Returns how many Observations were newly created."""
    created = await _extract_turn(db, config, llm_client, message_id, stats, embedding_model=embedding_model)
    if obs.ownership_rule_enabled(config):
        from campy.brain.temporal_lobe.observations import ownership

        try:
            rule_stats = ownership.OwnershipStats()
            created += await ownership.apply_to_message(db, config, message_id, rule_stats,
                                                        embedding_model=embedding_model)
            stats.created += rule_stats.created
            stats.duplicate += rule_stats.duplicate
        except Exception:
            _logger.warning("[Ownership] rule failed msg=%s", message_id[:8], exc_info=True)
    return created


async def _extract_turn(
    db: Any,
    config: dict,
    llm_client: Any,
    message_id: str,
    stats: ObservationWorkerStats,
    *,
    embedding_model: str = obs.EMBEDDING_MODEL,
) -> int:
    """Extract and write the Observations of one Message. Returns how many were
    newly created. Never raises for a bad model reply or a rejected draft; a
    storage error propagates to the worker, which logs and skips the turn.
    Idempotent: a re-run finds the same claims and only adds evidence edges."""
    cfg = (config or {}).get("observations") or {}
    stats.turns += 1
    gw = get_gateway(db)

    rows = await gw.run("observations.get_message", mid=message_id)
    if not rows:
        stats.skipped_no_message += 1
        return 0
    msg = rows[0]
    if msg.get("archived") or msg.get("role") not in obs.EVIDENCE_ROLES:
        stats.skipped_not_user += 1
        return 0
    text = msg.get("text_raw") or ""
    if len(text.split()) < MIN_WORDS or llm_client is None or not cfg.get("llm_enabled", True):
        stats.skipped_short += 1
        return 0

    speaker = msg.get("speaker")
    occurred_at = msg.get("occurred_at") or msg.get("created_at")

    from campy.brain.temporal_lobe.observations import entity_resolved as er

    if er.entity_resolved_capture_enabled(config):
        speaker_name = " ".join((speaker or "").split())
        speaker_id = await find_existing_concept(gw, speaker_name) if _is_named(speaker) else None
        return await er.extract_entity_resolved_observations(
            db,
            llm_client,
            message_id=message_id,
            speaker=speaker_name,
            speaker_id=speaker_id or "",
            text=text,
            config=config,
            occurred_at=occurred_at,
            embedding_model=embedding_model,
            stats=stats,
        )

    entities_on = obs.observations_entities_enabled(config)
    owl_on = obs.owl_properties_enabled(config)
    roles_on = obs.object_roles_enabled(config)
    capture_roles_on = obs.capture_roles_enabled(config)      # B564
    group_on = obs.group_subjects_enabled(config)             # item 3 (killed prompt form; off)
    anchor_on = obs.group_anchor_enabled(config)              # 2026-11-15: "we" anchored by rule, prompt untouched
    messages = build_messages(text, speaker, occurred_at, int(cfg.get("max_turn_chars", 600)),
                              entities=entities_on, cardinality=owl_on, group_subjects=group_on)

    # B544 (flag `[loop] entity_admission`): the turn's named entities are Concepts before any
    # claim is linked to Concepts by its words, whichever of this worker and run_loop ran first.
    parsed_turn = await admit_turn_parsed(gw, message_id, text, speaker, config, embedding_model=embedding_model)
    admitted = parsed_turn.pairs
    evidence_on = bool(admitted) and evid.evidence_entity_links_enabled(config)   # B554
    evidence_written: list[tuple[str, str]] = []

    stats.llm_calls += 1
    try:
        raw = await asyncio.to_thread(llm_client.chat, messages,
                                     max_tokens=ENTITY_MAX_TOKENS if (entities_on or owl_on) else MAX_TOKENS)  # B468: off the loop
    except Exception:
        stats.llm_failed += 1
        _logger.warning("[Observations] LLM call failed for msg=%s", message_id[:8], exc_info=True)
        return 0

    proposals = parse_observations(raw)
    if proposals is None:
        proposals = salvage_cut_reply(raw)        # B568: a reply cut at the token limit keeps its complete facts
        if not proposals:
            stats.malformed += 1
            return 0
        stats.cut_replies += 1
        stats.salvaged_items += len(proposals)
        _logger.info("[Observations] msg=%s reply cut; salvaged_items=%d", message_id[:8], len(proposals))
    if len(proposals) > MAX_PER_TURN:
        stats.truncated_proposals += len(proposals) - MAX_PER_TURN
        proposals = proposals[:MAX_PER_TURN]
    stats.proposed += len(proposals)

    named = _is_named(speaker)
    speaker_id: str | None = None
    if named:
        speaker_id = await find_existing_concept(gw, " ".join(speaker.split()))

    linking = graph_linking_enabled(config)
    skos = skos_vocab_enabled(config)
    closematch = closematch_threshold(config)
    hygiene = kind_hygiene_enabled(config)
    wordnet = wordnet_kinds_enabled(config)
    link_index: dict[str, list[str]] | None = None
    typed_on = obs.typed_objects_enabled(config)
    tctx: Any = _UNSET            # B546: the turn's shared context, built on first use
    writes = obs.WriteStats()
    role_facts: list[roles_mod.FactIn] = []       # B564: the facts whose roles are confirmed once the turn is written
    for p in proposals:
        draft = await _draft_from_proposal(gw, p, message_id, text, speaker, named, speaker_id, occurred_at, stats,
                                           group_subjects=group_on, group_anchor=anchor_on)
        if draft is None:
            writes.record(obs.WriteResult("rejected", None, "malformed_proposal"))
            continue
        if owl_on and draft.predicate == "has_attribute":
            advice = _clean(p.get("cardinality"))
            draft.attr_cardinality = advice.lower() if advice and advice.lower() in ("one", "many") else None
            # B511: the structured attribute is advice; it is kept only when rules validate it
            from campy.brain.hippocampus import attribute_names as an

            pair, why = an.validate_structured(p.get("attribute"), text)
            if pair:
                draft.attr_name, draft.attr_value = pair
            elif why:
                stats.rejected[why] = stats.rejected.get(why, 0) + 1
        proposed_entity = None
        if entities_on:
            if not ent.value_in_turn(draft.predicate, draft.object_text, text):
                writes.record(obs.WriteResult("rejected", None, "value_not_in_turn"))
                continue
            proposed_entity = ent.validate_entity(p, text, stats)
        try:
            draft.embedding = await asyncio.to_thread(emb.embed, draft.text_raw, model_name=embedding_model)
        except Exception:
            draft.embedding = None   # still a valid Observation; just not vector-indexed
        result = await obs.record_observation(
            db, draft, config=config, supersede=obs.observations_supersede_enabled(config))
        writes.record(result)
        if draft.anchor is not None and result.ok and result.observation_id:
            try:          # item 3: a group subject is marked, and its named partners linked
                only_anchor = anchor_on and not group_on
                linked = await subjects_mod.after_write(gw, result.observation_id, draft.anchor, message_id=message_id,
                                                        speaker_id=speaker_id, speaker=speaker,
                                                        quote=draft.evidence_text, relations=not only_anchor,
                                                        narrow=only_anchor)
                if linked:
                    stats.subjects["group_partners_linked"] = stats.subjects.get("group_partners_linked", 0) + linked
            except Exception:
                _logger.warning("[Subjects] failed msg=%s", message_id[:8], exc_info=True)
        if proposed_entity and result.ok and result.observation_id:
            # B504: the validated entity (and kind) become Concepts before B503 links by text,
            # so the linker's index already holds them
            try:
                ent_id = await ent.write_entity(gw, proposed_entity, result.observation_id, message_id, stats,
                                                embedding_model=embedding_model, skos=skos, closematch=closematch,
                                                hygiene=hygiene, wordnet=wordnet)
                link_index = None
                if owl_on and draft.predicate == "has_attribute":
                    from campy.brain.hippocampus import attribute_properties as ap
                    if ent_id:
                        await ap.bind_object(gw, result.observation_id, ent_id)
                if ent_id and roles_on:
                    # B522: the entity write_entity resolved is this claim's object
                    await obs.write_roles(gw, result.observation_id, subject_id=draft.subject_id,
                                          object_id=ent_id)
                if ent_id and obs.evergreen_taxonomy_enabled(config):
                    try:
                        from campy.brain.hippocampus.evergreen_taxonomy import enrich_concept_inline

                        await enrich_concept_inline(
                            gw,
                            ent_id,
                            proposed_entity.entity,
                            proposed_kind=proposed_entity.kind,
                            config=config,
                        )
                    except Exception:
                        _logger.warning(
                            "[EvergreenTaxonomy] inline enrichment failed msg=%s",
                            message_id[:8],
                            exc_info=True,
                        )
            except Exception:
                _logger.warning("[ObservationEntities] entity write failed msg=%s", message_id[:8], exc_info=True)
        if admitted and result.ok and result.observation_id:
            # B544: the claim is about each admitted named entity its own words contain. A rule
            # over the entity's full text (the B503 span matcher stops at 3 words, so it cannot
            # see "The Name of the Wind"); a Concept is only ever one the turn's NER admitted.
            claim_words = " ".join(filter(None, (draft.subject_text, draft.object_text, draft.event_text)))
            for cid, etext in admitted:
                if names_in(etext, claim_words):
                    await gw.run("observations.link_about_concept", oid=result.observation_id, cid=cid)
        if evidence_on and result.ok and result.observation_id and draft.evidence_text:
            evidence_written.append((result.observation_id, draft.evidence_text))     # B554: linked after the loop
        if typed_on and result.ok and result.observation_id:
            # B546: the object of the claim is linked (HAS_OBJECT) to an admitted entity or an ObjectPhrase and
            # typed (INSTANCE_OF) by rule; the model's kind is not used
            try:
                if tctx is _UNSET:
                    tctx = await typed_objects.turn_context(gw, config, message_id, text, speaker)
                if tctx is not None:
                    await typed_objects.apply_to_observation(
                        gw, config, tctx, result.observation_id, predicate=draft.predicate,
                        object_text=draft.object_text, subject_text=draft.subject_text,
                        subject_id=draft.subject_id, quote=draft.evidence_text, ostats=stats,
                        embedding_model=embedding_model)
            except Exception:
                _logger.warning("[TypedObjects] failed msg=%s", message_id[:8], exc_info=True)
        if capture_roles_on and result.ok and result.observation_id and draft.evidence_text \
                and draft.predicate in roles_mod.EVENT_PREDICATES:
            role_facts.append(roles_mod.FactIn(result.observation_id, draft.evidence_text, draft.predicate,
                                               draft.object_text, draft.subject_id, draft.subject_text))
        if linking and result.ok and result.observation_id:
            # B503: link the claim (and its turn) to the Concepts its words name
            try:
                if link_index is None:
                    link_index = await concept_index(gw, alt_labels=skos)
                await link_observation_concepts(
                    gw, result.observation_id, message_id,
                    subject_text=draft.subject_text, predicate=draft.predicate,
                    object_text=draft.object_text, event_text=draft.event_text,
                    subject_id=draft.subject_id, object_id=draft.object_id, index=link_index, skos=skos)
            except Exception:
                _logger.warning("[GraphLinking] observation link failed msg=%s", message_id[:8], exc_info=True)

    if evidence_on and evidence_written:
        # B554: the claim is about each admitted entity its evidence names (quote, then its clause); a rule over
        # the source turn, the model's wording plays no part. Needs every quote of the turn, so it runs here.
        try:
            spans = evid.turn_spans(parsed_turn.raw_entities, admitted, parsed_turn.known_names)
            speakers = await typed_objects.load_speakers(gw)
            await evid.link_turn(gw, parsed_turn.doc, text, admitted, spans, evidence_written, speakers)
        except Exception:
            _logger.warning("[EvidenceLinks] failed msg=%s", message_id[:8], exc_info=True)

    if role_facts:
        # B564 form 2: the closed roles call. Every fact of the turn is written, and so are its MENTIONS (admission
        # above, link_observation_concepts in the loop), which the candidate queries read from the graph.
        try:
            if tctx is _UNSET:
                tctx = await typed_objects.turn_context(gw, config, message_id, text, speaker)
            if tctx is not None:
                rstats = await roles_mod.link_turn(gw, tctx, role_facts, llm_client,
                                                  system_prompt=SYSTEM_PROMPT)
                for k, v in rstats.as_dict().items():
                    stats.roles[k] = stats.roles.get(k, 0) + v
                if rstats.counts["calls"] and stats.roles.get("calls", 0) % ROLES_LOG_EVERY == 0:
                    log_roles_counts(stats)
        except Exception:
            _logger.warning("[Roles] failed msg=%s", message_id[:8], exc_info=True)

    if tctx is not None and tctx is not _UNSET:
        for k, v in tctx.stats.as_dict().items():
            if isinstance(v, dict):
                for rk, rv in v.items():
                    stats.typed_objects[f"rejected:{rk}"] = stats.typed_objects.get(f"rejected:{rk}", 0) + rv
            else:
                stats.typed_objects[k] = stats.typed_objects.get(k, 0) + v
    stats.merge_write(writes)
    return writes.created


async def _draft_from_proposal(
    gw: Any, p: dict, message_id: str, text: str, speaker: str | None,
    named: bool, speaker_id: str | None, occurred_at: Any, stats: ObservationWorkerStats,
    *, group_subjects: bool = False, group_anchor: bool = False,
) -> obs.ObservationDraft | None:
    subject = _clean(p.get("subject"))
    predicate = (_clean(p.get("predicate")) or "").lower()
    if predicate and predicate not in obs.PREDICATES:
        allowed = predicate_by_lemma().get(predicate_lemma_key(predicate))
        if allowed:                  # B567: another form of an allowed predicate ("prefer" for "prefers")
            predicate = allowed
            stats.predicate_normalised += 1
    object_text = _render_object(p.get("object"))
    if object_text is None and isinstance(p.get("object"), (dict, list, tuple)):
        stats.rejected["object_unrenderable"] = stats.rejected.get("object_unrenderable", 0) + 1
    quote = _clean(p.get("quote"))
    if not (subject and predicate and object_text and quote):
        return None

    anchor = None
    if (group_subjects or group_anchor) and named and speaker_id:
        anchor = subjects_mod.classify(subject, quote)       # item 3: "we" and people named by relation
        if anchor is not None and anchor.kind == "relation" and not group_subjects:
            anchor = None                                     # 2026-11-15: the group anchor leaves "my ..." as it was
    first_person = subject.lower() in _FIRST_PERSON
    if not first_person and named and subject.lower() == speaker.strip().lower() \
            and subject.lower() not in quote.lower() and obs._FIRST_PERSON_RE.search(quote):
        first_person = True          # the model wrote the speaker's name for "I"
    display_subject = subject
    subject_id: str | None = None
    if first_person:
        if named:
            if subject.lower() not in _FIRST_PERSON:
                subject = "I"        # keep the words as written; the id carries who
            display_subject, subject_id = speaker.strip(), speaker_id
        else:
            subject = display_subject = obs._UNKNOWN_SPEAKER_SUBJECT
    elif anchor is not None and anchor.kind == "group":
        subject_id = speaker_id                               # the speaker, as one of the group (flagged after write)
        stats.subjects["group"] = stats.subjects.get("group", 0) + 1
    elif anchor is not None and anchor.kind == "relation":
        lemma, phrase = anchor.relation
        subject_id = await subjects_mod.ensure_relation(gw, speaker_id, speaker, lemma, phrase)
        stats.subjects["relation"] = stats.subjects.get("relation", 0) + 1
    else:
        subject_id = await find_existing_concept(gw, subject)
    if subject_id:
        stats.linked_subject += 1

    object_id = None
    for cand in _object_candidates(predicate, object_text):
        object_id = await find_existing_concept(gw, cand)
        if object_id:
            stats.linked_object += 1
            break

    time_text = _clean(p.get("time"))
    if time_text and time_text.lower() in {"null", "none", "n/a", "unknown"}:
        time_text = None

    observed_at = obs._as_datetime(occurred_at)
    resolved = normalize_time(time_text, observed_at) if time_text else None
    if time_text:
        if resolved:
            stats.time_resolved += 1
        else:
            stats.time_unresolved += 1

    draft = obs.ObservationDraft(
        evidence_ref=message_id,
        evidence_text=quote,
        subject_text=subject,
        predicate=predicate,
        object_text=object_text,
        extraction_method="llm",
        confidence=_confidence(p.get("confidence")),
        rule_version=RULE_VERSION,
        polarity=(_clean(p.get("polarity")) or "asserted").lower(),
        subject_id=subject_id,
        object_id=object_id,
        time_text=time_text,
        time_start=resolved.start if resolved else None,
        time_end=resolved.end if resolved else None,
        time_precision=resolved.precision if resolved else None,
        speaker=speaker if named else None,
        observed_at=observed_at,
        anchor=anchor,
    )
    # Searchable sentence names the speaker, not "I".
    shown = obs.ObservationDraft(**{**draft.__dict__, "subject_text": display_subject})
    draft.text_raw = obs.render_observation_text(shown)
    return draft
