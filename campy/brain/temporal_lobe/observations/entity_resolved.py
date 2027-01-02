"""Entity-resolved typed Observation capture (`[observations] entity_resolved_capture`).

Ports the entity-resolved triple capture pipeline into `campy/` behind the
`[observations] entity_resolved_capture` flag (default ``False``, env
``CAMPY_ENTITY_RESOLVED_CAPTURE=1``, in no profile until gated):

- 3-turn coreference context window (`recent_turns`) for pronoun/alias resolution
- Closed entity list (`known_entities`) supplied to the extractor
- Inline image caption stripping (`[shares an image: ...]`)
- P8 person-anchored subject grounding (`subject.lower() == speaker.lower()`
  sets ``is_first_person=True`` so third-person speaker references on
  first-person turns are never dropped; ungrounded non-person subjects are
  rejected)
- Grounded object Concept admission + SKOS ``INSTANCE_OF`` / ``BROADER`` linking
- Speaker alias resolution via ``HAS_ALT_LABEL``
- ``num_ctx=4096`` / ``think=False`` passed when supported by the LLM client
- B587: a turn with no named speaker is the user's own ("I" is the User Concept); in a
  session about one project the turn is read with the work-chat form (``work_chat``),
  facts may be about the project, and each claim is marked lasting or one-off

All graph reads and writes go strictly through ``GraphGateway`` NamedQueries and
``observations.record_observation`` (zero ``pyoxigraph``, zero ``execute_raw``,
zero inline Cypher).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from campy.brain.hippocampus import attribute_names, kinds as kinds_mod, observations as obs
from campy.brain.hippocampus.concept_links import norm_key
from campy.brain.hippocampus.graph import embeddings as emb_mod
from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.shapes.validator import is_stopword_only
from campy.brain.temporal_lobe.lexicon.closed_class import is_closed_class
from campy.brain.temporal_lobe.observations.extract import (
    find_existing_concept,
    parse_observations,
    predicate_by_lemma,
    predicate_lemma_key,
    salvage_cut_reply,
)
from campy.brain.temporal_lobe.observations import durability as dur, session_subjects as sess, work_chat
from campy.brain.temporal_lobe.observations.timeparse import normalize_time

_logger = logging.getLogger(__name__)

RULE_VERSION = "entity-resolved-1"
DEFAULT_NUM_CTX = 4096
DEFAULT_MAX_TOKENS = 2048
MIN_OWN_WORDS = 3          # B587: fewer words of the user's own than this state nothing
MAX_WORK_CLAIMS = 5        # per piece of the message

CLOSED_PRONOUNS = frozenset(
    "i me my you your it its we us our they them their he she him her this that these those".split()
)
_FIRST_PERSON_SUBJECTS = frozenset({
    "i", "me", "my", "myself", "mine", "i'm", "i've", "i'd", "i'll",
    "we", "us", "our", "ourselves", "we're", "we've", "we'll", "we'd",
})
_WE_WORDS = frozenset({"we", "us", "our", "ourselves", "we're", "we've", "we'll", "we'd"})
_GENERIC_ENTITY_WORDS = frozenset({
    "someone", "something", "anyone", "anything", "one", "thing", "things", "stuff", "user",
})
_NULL_STRINGS = frozenset({"null", "none", "n/a", "na", "unknown", "-", ""})

_IMAGE_CAPTION_RE = re.compile(r"[ \t]*\[shares an image:[^\]]*\]", re.IGNORECASE)
_LEADING_DET_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)
_THIRD_PERSON_PRONOUN_RE = re.compile(
    r"(?<!\w)(he|him|his|she|her|hers|they|them|their|theirs|it|its)(?!\w)",
    re.IGNORECASE,
)

SYSTEM_PROMPT = (
    "You extract entity-resolved, source-grounded factual triples from a single target chat turn. "
    "Use the preceding turns ONLY to resolve pronouns or coreferences, never extract facts from them. "
    "Reply with a JSON array and nothing else."
)


def entity_resolved_capture_enabled(config: dict | None) -> bool:
    """`[observations] entity_resolved_capture` (default False; env `CAMPY_ENTITY_RESOLVED_CAPTURE=1`)."""
    return bool(((config or {}).get("observations") or {}).get("entity_resolved_capture", False))


def strip_image_captions(text: str) -> str:
    """Remove `[shares an image: ...]` captions without mangling surrounding prose."""
    if not text:
        return ""
    cleaned = _IMAGE_CAPTION_RE.sub("", text)
    cleaned = re.sub(r" {2,}", " ", cleaned)
    return cleaned.strip()


def build_entity_resolved_prompt(
    speaker: str,
    turn_text: str,
    *,
    recent_turns: list[tuple[str, str]] = (),
    known_entities: list[str] = (),
    occurred_at: str | None = None,
) -> str:
    """Build the entity-resolved triple extraction prompt with 3-turn coreference window and closed entities."""
    prior_lines: list[str] = []
    for sp, txt in list(recent_turns)[-3:]:
        clean_txt = " ".join(strip_image_captions(txt).split())
        if clean_txt:
            prior_lines.append(f"- [{sp or 'unknown'}]: {clean_txt}")
    prior_block = "\n".join(prior_lines) or "(none — start of session)"

    entity_items = [str(item).strip() for item in known_entities if str(item).strip()]
    concepts_block = ", ".join(entity_items) if entity_items else "(none yet)"

    speaker_str = " ".join((speaker or "").split()) or "unknown"
    date_str = str(occurred_at)[:10] if occurred_at else "unknown"
    body = " ".join(strip_image_captions(turn_text).split()).replace('"""', "'''")

    return f"""Extract the concrete personal facts stated in the TARGET TURN below.

PRECEDING TURNS IN THIS SESSION (read-only coreference context; DO NOT extract facts from these):
{prior_block}

KNOWN ENTITIES IN MEMORY (reuse exact canonical name when referring to an existing entity):
{concepts_block}

TARGET TURN (extract facts ONLY from this turn):
Speaker: {speaker_str}
Date: {date_str}
Message: \"\"\"{body}\"\"\"

Output a JSON array of objects, each with these keys:
- "subject_entity": MUST be a PERSON (or named pet) the fact is about — use "I" when the speaker refers to themselves, or a named person/pet from KNOWN ENTITIES / target turn (resolve "he"/"she"/"they"/"my dog" using preceding turns when clear). NEVER use abstract nouns, hobbies, objects, or photos (like "life", "painting", "art", "pic", "that painting") as "subject_entity"; instead anchor the fact on the person (e.g. subject "I", predicate "prefers", object_entity "painting").
- "predicate": one of:
    did (concrete event or action taken),
    has_attribute (factual property of the person/pet; write "name: value" in "object_text", e.g. "job: nurse"),
    is_a (role, occupation, or identity of a person/pet — NEVER an adjective like "awesome"),
    located_in (where subject lives, works, or visited),
    owns (possession, pet, or item owned),
    relates_to (relationship to another person/entity),
    prefers (like, dislike, hobby, or preference),
    plans (concrete intention, goal, or future event),
    changed_to (stated change of state)
- "object_entity": canonical entity name if the object is a specific person, pet, place, title, organization, product, hobby, activity, or named event — either copied from KNOWN ENTITIES or an exact entity span present in the TARGET TURN (NEVER a full verb phrase); otherwise null
- "object_kind": singular common noun for the kind of "object_entity" (e.g. "dog", "book", "city", "event", "hobby"), or null if "object_entity" is null
- "object_text": concise claim object or attribute "name: value" (required, short)
- "time": exact time phrase from the TARGET TURN (e.g. "yesterday", "last Saturday", "7 May 2023"), or null
- "polarity": "asserted", "negated", "hypothetical", or "planned"
- "quote": exact verbatim substring from the TARGET TURN supporting this fact (copied character-for-character)
- "confidence": number between 0.0 and 1.0

Rules:
- Extract ONLY concrete facts stated in the TARGET TURN. Do not extract facts that appear only in PRECEDING TURNS.
- Every "subject_entity" MUST be a person or named pet ("I" or a named person/pet). Do NOT extract facts whose subject is an abstract concept, artwork, or generic noun.
- Every "quote" MUST be an exact verbatim substring of the TARGET TURN.
- Never invent an "object_entity" name that is neither in KNOWN ENTITIES nor explicitly written in the TARGET TURN.
- Questions, greetings, compliments ("that's cool", "you're killing it"), or generic platitudes ("Life's unpredictable", "Being yourself is great") -> return [].
- Reply with ONLY the JSON array.

JSON array:"""


def parse_entity_resolved_response(raw: str | None) -> list[dict]:
    """Parse an extraction reply (clean JSON, fenced JSON, or truncated array) into dicts."""
    if not raw or not isinstance(raw, str):
        return []
    parsed = parse_observations(raw)
    if parsed is not None:
        return parsed
    return salvage_cut_reply(raw)


def _whole_word_in_text(phrase: str, text: str) -> str | None:
    cleaned = " ".join((phrase or "").split())
    if not cleaned or not text:
        return None
    m = re.search(r"(?<!\w)" + re.escape(cleaned) + r"(?!\w)", text, re.IGNORECASE)
    return m.group(0) if m else None


def ground_subject_entity(
    subject: str,
    speaker: str,
    turn_text: str,
    known_persons: dict[str, str],
) -> tuple[str | None, bool]:
    """Resolve `subject` to `(concept_id, is_first_person)` with P8 person-anchored grounding.

    First-person pronouns and ``subject.lower() == speaker.lower()`` always set
    ``is_first_person=True`` so third-person speaker references on first-person
    turns are never dropped even when the turn has no literal ``"I"``.
    Non-speaker subjects must resolve in ``known_persons`` and be grounded in
    ``turn_text`` (either by name/alias or a third-person coreference pronoun).
    """
    subj = " ".join((subject or "").split())
    if not subj:
        return None, False

    sp = " ".join((speaker or "").split())
    subj_low = subj.lower()
    sp_low = sp.lower()
    persons_low = {
        " ".join(str(k).split()).lower(): str(v)
        for k, v in (known_persons or {}).items()
        if k and v
    }

    is_first_person = (subj_low in _FIRST_PERSON_SUBJECTS) or (bool(sp_low) and subj_low == sp_low)
    if is_first_person:
        return persons_low.get(sp_low), True

    cid = persons_low.get(subj_low)
    if not cid:
        return None, False

    clean_turn = strip_image_captions(turn_text or "")
    if clean_turn:
        aliases_for_cid = [k for k, v in persons_low.items() if v == cid]
        grounded_in_turn = (
            any(_whole_word_in_text(alias, clean_turn) for alias in aliases_for_cid)
            or bool(_THIRD_PERSON_PRONOUN_RE.search(clean_turn))
        )
        if not grounded_in_turn:
            return None, False

    return cid, False


_PROJECT_WORDS = frozenset({"project", "the project", "this project", "our project", "it", "this", "system"}) | _WE_WORDS
_USER_WORDS = frozenset({"user", "the user"}) | (_FIRST_PERSON_SUBJECTS - _WE_WORDS)


def is_proper_name(name: str, text: str) -> bool:
    """`name` is written as a proper name somewhere in `text`: with a capital or a digit that is not just the start
    of a sentence."""
    for m in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.IGNORECASE):
        said = m.group(0)
        if any(c.isupper() or c.isdigit() for c in said[1:]):
            return True
        before = text[:m.start()].rstrip()
        if said[:1].isupper() and before and before[-1] not in ".?!:\n\"'“”-*":
            return True
    return False


def introduced_person(name: str, text: str) -> bool:
    """The turn says who this new name is: "my sister Maya", "our dog, Biscuit", "Maya is my sister". The noun must
    be a kind of person or animal, so "our database Postgres" introduces nobody."""
    if not _valid_new_entity(name) or not is_proper_name(name, f". {text}") and not name[:1].isupper():
        return False
    n = re.escape(name)
    m = (re.search(rf"\b(?:my|our)\s+((?:[\w'-]+\s+){{0,3}}[\w'-]+?),?\s+(?:(?:is\s+)?(?:named|called)\s+)?{n}(?!\w)", text, re.I)
         or re.search(rf"(?<!\w){n}(?:,|\s+is|\s+was)\s+(?:my|our)\s+((?:[\w'-]+\s*){{1,4}})", text, re.I))
    return bool(m) and _names_a_being(m.group(1))


def _names_a_being(phrase: str) -> bool:
    from campy.brain.temporal_lobe.lexicon import wordnet as wn_mod

    wn = wn_mod._wn()
    for word in re.findall(r"[A-Za-z]+", phrase):
        lemma = (wn.morphy(word.lower(), "n") if wn is not None else None) or word.lower()
        if wn_mod.first_sense_under(lemma, (*wn_mod.PERSON_ROOTS, "animal.n.01")):
            return True
    return False


async def _admit_subject(gw: Any, name: str, message_id: str, *, person: bool, embedding_model: str) -> str:
    cid = str(uuid.uuid4())
    vec = await asyncio.to_thread(_safe_embed, name, model_name=embedding_model)
    await gw.run("temporal_lobe.dict_create_concept", cid=cid, text=name, emb=vec,
                 gist="Agent" if person else "Entity", stype="Person" if person else "Thing",
                 now=datetime.now(timezone.utc))
    await gw.run("concept_links.link_message_concept", mid=message_id, cid=cid)
    return cid


async def _work_subject(
    gw: Any, subject: str, project: sess.Project, user_id: str, message_id: str, text: str, quote: str,
    *, embedding_model: str, statement: str = "",
) -> tuple[str, str, str] | None:
    """`(concept id, subject_text, shown name)` for a work-chat claim: the user, the session's project, or a Concept
    the turn names. Anything else has no subject and is not stored. A checked lasting `statement` that uses the subject's
    name also admits it ("gemini has hooks" has no capital), and then the quote may say "it" for a thing the message
    names elsewhere."""
    low = subject.casefold()
    if low in _USER_WORDS:
        return user_id, "I", sess.USER_LABEL
    if low in _PROJECT_WORDS or low in {s.casefold() for s in project.surfaces()}:
        said = next((w for w in (*project.surfaces(), "we", "our", "us") if _whole_word_in_text(w, quote)), project.name)
        return project.concept_id, said, project.name
    said = _whole_word_in_text(subject, quote)
    stated = bool(statement) and _whole_word_in_text(subject, statement) is not None
    if not said and stated and _whole_word_in_text(subject, text):
        pronoun = _THIRD_PERSON_PRONOUN_RE.search(quote)
        if pronoun:
            said, subject = pronoun.group(1), _whole_word_in_text(subject, text) or subject
    if not said:
        return None
    cid = await find_existing_concept(gw, subject)
    if cid:
        return cid, said, subject
    person = introduced_person(subject, text)
    if not person and not (_valid_new_entity(subject) and (stated or is_proper_name(subject, text))):
        return None
    name = _whole_word_in_text(subject, quote) or subject
    return await _admit_subject(gw, name, message_id, person=person, embedding_model=embedding_model), said, name


def functional_attribute(kind: str | None) -> str | None:
    """The single-valued attribute a kind names in the vocabulary ("job" -> "occupation"), or None."""
    from campy.brain.hippocampus import attribute_properties as ap

    tokens = ap.ok.content_tokens(kind)
    if not tokens:
        return None
    for seed in ap.vocab().seeds.values():
        if seed.functional and any(ap.ok.content_tokens(s) == tokens for s in (seed.pref, *seed.alts)):
            return seed.pref
    return None


def _clean_str(val: Any) -> str | None:
    if val is None or isinstance(val, (dict, list, tuple, set, bool)):
        return None
    s = " ".join(str(val).split())
    if s.lower() in _NULL_STRINGS:
        return None
    return s


def _span_in_text(span: str, text: str) -> bool:
    norm_span = " ".join(span.translate(obs._QUOTE_TABLE).split()).strip(" .,;:!?\"'")
    norm_text = " ".join(text.translate(obs._QUOTE_TABLE).split())
    if not norm_span or not norm_text:
        return False
    return re.search(r"(?<!\w)" + re.escape(norm_span) + r"(?!\w)", norm_text, re.IGNORECASE) is not None


def _valid_new_entity(name: str) -> bool:
    if not name or len(name) < 2 or len(name) > 60 or len(name.split()) > 6:
        return False
    if not any(ch.isalpha() for ch in name):
        return False
    if is_closed_class(name) or is_stopword_only(name):
        return False
    words = [w.strip(".,;:!?\"'").lower() for w in name.split()]
    if all(w in CLOSED_PRONOUNS or w in _GENERIC_ENTITY_WORDS for w in words):
        return False
    return True


def _safe_embed(text: str, *, model_name: str) -> list[float] | None:
    try:
        return emb_mod.embed(text, model_name=model_name)
    except Exception:
        _logger.debug("Embedding failed for %r", text[:40], exc_info=True)
        return None


async def _admit_object_concept(
    gw: Any,
    object_entity: str,
    object_kind: str | None,
    message_id: str,
    turn_text: str,
    *,
    embedding_model: str,
    proper_only: bool = False,
) -> str | None:
    """Resolve `object_entity` to an existing Concept or admit a turn-grounded one with optional SKOS kind."""
    cid = await find_existing_concept(gw, object_entity)
    if cid is None:
        stripped = _LEADING_DET_RE.sub("", object_entity).strip()
        if stripped and stripped != object_entity:
            cid = await find_existing_concept(gw, stripped)

    if cid is not None:
        if _span_in_text(object_entity, turn_text):
            await gw.run("concept_links.link_message_concept", mid=message_id, cid=cid)
    else:
        if not _valid_new_entity(object_entity) or not _span_in_text(object_entity, turn_text):
            return None
        if proper_only and not is_proper_name(object_entity, turn_text):
            return None             # B587: "the smoke test" in a work chat is a phrase, not an entity
        vec = await asyncio.to_thread(_safe_embed, object_entity, model_name=embedding_model)
        cid = str(uuid.uuid4())
        await gw.run(
            "temporal_lobe.dict_create_concept",
            cid=cid,
            text=object_entity,
            emb=vec,
            gist="Entity",
            stype="Thing",
            now=datetime.now(timezone.utc),
        )
        await gw.run("concept_links.link_message_concept", mid=message_id, cid=cid)

    if object_kind and cid:
        await _link_object_kind(
            gw, cid, object_entity, object_kind, embedding_model=embedding_model
        )
    return cid


async def _link_object_kind(
    gw: Any,
    concept_id: str,
    object_entity: str,
    object_kind: str,
    *,
    embedding_model: str,
) -> None:
    clean_kind = kinds_mod.normalise_kind_label(object_kind)
    if (
        not clean_kind
        or len(clean_kind) > 40
        or len(clean_kind.split()) > 4
        or is_closed_class(clean_kind)
        or is_stopword_only(clean_kind)
        or norm_key(clean_kind) == norm_key(object_entity)
    ):
        return

    known_kinds = await kinds_mod.load_kinds(gw)
    if concept_id in known_kinds:
        return

    plan = kinds_mod.plan_kind(clean_kind, known_kinds)
    kind_id: str | None = None
    if plan.exact:
        kind_id = plan.exact
        await kinds_mod.add_alt_label(gw, known_kinds[kind_id], object_kind)
    else:
        existing_k = await find_existing_concept(gw, clean_kind)
        if existing_k:
            if await kinds_mod.mark_kind(gw, existing_k):
                kind_id = existing_k
        else:
            kvec = await asyncio.to_thread(_safe_embed, clean_kind, model_name=embedding_model)
            cand_kid = str(uuid.uuid4())
            await gw.run(
                "temporal_lobe.dict_create_concept",
                cid=cand_kid,
                text=clean_kind,
                emb=kvec,
                gist="Category",
                stype="Thing",
                now=datetime.now(timezone.utc),
            )
            if await kinds_mod.mark_kind(gw, cand_kid):
                kind_id = cand_kid
                for parent in plan.broader:
                    await kinds_mod.link_broader(gw, kind_id, parent)
                for child in plan.narrower:
                    await kinds_mod.link_broader(gw, child, kind_id)

    if kind_id and kind_id != concept_id:
        await kinds_mod.link_instance_of(gw, concept_id, kind_id)


def _ollama_native_chat_url(llm: Any) -> str | None:
    """Derive Ollama's native `/api/chat` URL from an `LLMClient` configured with `/v1`."""
    client = getattr(llm, "_client", None)
    raw = str(getattr(client, "base_url", "") or "").strip().rstrip("/")
    if not raw.startswith(("http://", "https://")):
        return None
    if raw.endswith("/v1"):
        raw = raw[:-3].rstrip("/")
    return f"{raw}/api/chat"


def _call_ollama_native_chat(llm: Any, messages: list[dict[str, str]]) -> str | None:
    """Call Ollama's native `/api/chat` so `think=False` and `options.num_ctx` are honored.

    Ollama's OpenAI-compatible `/v1/chat/completions` ignores `think=False` on thinking
    models such as `gemma4:26b`, causing output-cap truncations. Returns `None` if no
    HTTP(S) `base_url` is present on `llm._client` so callers can fall back cleanly.
    """
    url = _ollama_native_chat_url(llm)
    model = getattr(llm, "_model", None)
    if not url or not model:
        return None

    import httpx

    timeout_val = getattr(getattr(llm, "_client", None), "timeout", None)
    timeout = timeout_val if isinstance(timeout_val, (int, float)) and timeout_val > 0 else 180.0
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {
            "num_ctx": DEFAULT_NUM_CTX,
            "num_predict": DEFAULT_MAX_TOKENS,
            "temperature": 0.0,
        },
    }
    resp = httpx.post(url, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):
        p_tok = int(data.get("prompt_eval_count") or 0)
        c_tok = int(data.get("eval_count") or 0)
        if p_tok or c_tok:
            llm.last_usage = {
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "total_tokens": p_tok + c_tok,
            }
        msg = data.get("message")
        if isinstance(msg, dict):
            return str(msg.get("content") or "")
    return ""


def _call_llm_with_options(llm: Any, messages: list[dict[str, str]]) -> str:
    """Invoke `llm.chat` with `num_ctx=4096` and `think=False` when supported by the client."""
    from campy.brain.llm.provider import LLMClient

    if isinstance(llm, LLMClient):
        if getattr(llm, "_provider", None) == "ollama":
            native = _call_ollama_native_chat(llm, messages)
            if native is not None:
                return native
            try:
                return llm.chat(
                    messages,
                    max_tokens=DEFAULT_MAX_TOKENS,
                    extra_body={"options": {"num_ctx": DEFAULT_NUM_CTX}, "think": False},
                )
            except TypeError:
                pass
        return llm.chat(messages, max_tokens=DEFAULT_MAX_TOKENS)

    chat_fn = llm.chat
    try:
        params = inspect.signature(chat_fn).parameters
    except (TypeError, ValueError):
        params = {}
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    kwargs: dict[str, Any] = {}
    if has_varkw or "max_tokens" in params:
        kwargs["max_tokens"] = DEFAULT_MAX_TOKENS
    if has_varkw or "num_ctx" in params:
        kwargs["num_ctx"] = DEFAULT_NUM_CTX
    if has_varkw or "think" in params:
        kwargs["think"] = False

    try:
        return chat_fn(messages, **kwargs)
    except TypeError:
        fallback = {"max_tokens": DEFAULT_MAX_TOKENS} if (has_varkw or "max_tokens" in params) else {}
        return chat_fn(messages, **fallback)


async def _load_known_context(
    gw: Any,
    *,
    message_id: str,
    speaker: str,
    speaker_id: str,
    recent_turns: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], list[str], dict[str, str], dict[str, list[str]], str | None]:
    turns = list(recent_turns)
    if not turns:
        prev_rows = await gw.run("observations.preceding_messages", mid=message_id)
        turns = [
            (str(r.get("speaker") or "user"), str(r.get("text_raw") or ""))
            for r in reversed(prev_rows or [])
            if r.get("text_raw")
        ]

    closed_rows = await gw.run("observations.closed_entity_concepts")
    known_entities: list[str] = []
    seen_cids: set[str] = set()
    for r in closed_rows or []:
        cid = str(r.get("concept_id") or "")
        txt = str(r.get("text_raw") or "").strip()
        if not txt or (cid and cid in seen_cids):
            continue
        if cid:
            seen_cids.add(cid)
        kind_lbl = str(r.get("kind_lbl") or "").strip()
        known_entities.append(f"{txt} ({kind_lbl})" if kind_lbl else txt)

    surf_rows = await gw.run("question_analysis.concept_surfaces")
    alt_labels_by_cid: dict[str, list[str]] = {}
    for r in surf_rows or []:
        cid = str(r.get("concept_id") or "")
        surf = str(r.get("surface") or "").strip()
        if cid and surf:
            alt_labels_by_cid.setdefault(cid, []).append(surf)

    lex_rows = await gw.run("question_analysis.concept_lexicon")
    known_persons: dict[str, str] = {}
    for r in lex_rows or []:
        cid = str(r.get("concept_id") or "")
        txt = str(r.get("text_raw") or "").strip()
        is_person = (
            r.get("person_basis") in ("strong", "weak")
            or str(r.get("schema_org_type") or "").endswith("Person")
            or str(r.get("ner_label") or "") == "PERSON"
        )
        if not (cid and is_person):
            continue
        if txt:
            known_persons.setdefault(txt, cid)
        for surf in alt_labels_by_cid.get(cid, ()):
            known_persons.setdefault(surf, cid)

    sp_clean = " ".join((speaker or "").split())
    resolved_speaker_id = speaker_id.strip() if speaker_id else None
    if not resolved_speaker_id and sp_clean:
        resolved_speaker_id = await find_existing_concept(gw, sp_clean)
    if sp_clean and resolved_speaker_id:
        known_persons[sp_clean] = resolved_speaker_id
        for surf in alt_labels_by_cid.get(resolved_speaker_id, ()):
            known_persons.setdefault(surf, resolved_speaker_id)

    return turns, known_entities, known_persons, alt_labels_by_cid, resolved_speaker_id


_PRE_CAPTURE_FP_TP_RE = re.compile(
    r"\b(i|i'm|i've|i'd|i'll|my|me|mine|myself|we|we're|we've|we'd|we'll|our|ours|us"
    r"|he|he's|him|his|she|she's|her|hers|they|they're|them|their)\b",
    re.I,
)
_PRE_CAPTURE_PERS_RE = re.compile(
    r"\b(i|i'm|i've|i'd|i'll|my|me|mine|myself|we|we're|we've|we'd|we'll|our|ours|us"
    r"|he|he's|him|his|she|she's|her|hers|they|they're|them|their"
    r"|you|you're|you've|you'd|you'll|your|yours)\b",
    re.I,
)
_PRE_CAPTURE_POSS_RE = re.compile(r"\b[A-Z][a-z]+'s\b")
_PRE_CAPTURE_ACK_RE = re.compile(
    r"^\s*(thanks?( you)?|thx|ty|ok(ay)?|got it|sounds good|great|awesome|cool|nice|sure"
    r"|yes|yeah|yep|yup|no|nope|hi|hello|hey|bye|goodbye"
    r"|good (morning|afternoon|evening|night)|perfect|wonderful|understood|alright|all right)[\s!.,?]*$",
    re.I,
)
_PRE_CAPTURE_GENERIC_TASK_RE = re.compile(
    r"^\s*(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|please\s+)?"
    r"(write|explain|define|translate|summarize|summarise|list|give|provide|create|generate"
    r"|compare|describe|outline|calculate|convert|solve|refactor|debug|rewrite|paraphrase|proofread"
    r"|how (do|does|to|can|many|much|long|far|old)|what (is|are|was|were|does|do)"
    r"|who (is|are|was|were)|when (is|was|did)|where (is|are|was)|why (is|are|do|does|did)"
    r"|tell about|name \d+)\b",
    re.I,
)


def pre_capture_filter_enabled(config: dict | None) -> bool:
    """Return True when ``[observations] pre_capture_filter`` is explicitly enabled."""
    if not isinstance(config, dict):
        return False
    obs_cfg = config.get("observations")
    return bool(isinstance(obs_cfg, dict) and obs_cfg.get("pre_capture_filter", False))


def should_skip_pre_capture(text: str) -> bool:
    """Deterministic pre-capture filler filter.

    Skips bare acknowledgments/greetings and generic impersonal task/lookup prompts
    that carry no personal or relational reference, saving capture LLM calls without
    dropping personal memory turns.
    """
    s = (text or "").strip()
    if not s:
        return True
    if len(s) <= 40 and _PRE_CAPTURE_ACK_RE.match(s):
        return True
    if not _PRE_CAPTURE_FP_TP_RE.search(s) and not _PRE_CAPTURE_POSS_RE.search(s):
        if _PRE_CAPTURE_GENERIC_TASK_RE.match(s):
            return True
    if not _PRE_CAPTURE_PERS_RE.search(s) and not _PRE_CAPTURE_POSS_RE.search(s) and s.endswith("?"):
        return True
    return False


async def extract_entity_resolved_observations(
    db: Any,
    llm: Any,
    *,
    message_id: str,
    speaker: str,
    speaker_id: str,
    text: str,
    recent_turns: list[tuple[str, str]] = (),
    config: dict | None = None,
    occurred_at: Any = None,
    embedding_model: str = obs.EMBEDDING_MODEL,
    stats: Any = None,
) -> int:
    """Extract and record entity-resolved typed Observations for one turn.

    Returns the number of newly created Observations (``0`` when the
    ``[observations] entity_resolved_capture`` flag is off).
    """
    if not entity_resolved_capture_enabled(config):
        return 0
    if llm is None or not (text or "").strip():
        return 0
    if pre_capture_filter_enabled(config) and should_skip_pre_capture(text):
        return 0

    gw = get_gateway(db)
    if occurred_at is None:
        msg_rows = await gw.run("observations.get_message", mid=message_id)
        if not msg_rows:
            return 0
        occurred_at = msg_rows[0].get("occurred_at") or msg_rows[0].get("created_at")

    # B587: nobody is named in this session, so the turn is the user's own.
    own_turn = not (speaker or "").strip() and not speaker_id and not await sess.has_named_speaker(gw, message_id)
    project = await sess.ensure_project(gw, message_id) if own_turn else None
    said = text
    if project is not None:
        said = dur.own_words(text)
        if dur.own_word_count(said) < MIN_OWN_WORDS:
            return 0                      # nothing but pasted text

    turns, known_entities, known_persons, alt_labels_by_cid, resolved_speaker_id = await _load_known_context(
        gw, message_id=message_id, speaker=speaker, speaker_id=speaker_id, recent_turns=recent_turns
    )
    if own_turn:
        speaker = sess.USER_LABEL
        resolved_speaker_id = await sess.ensure_user(gw, known_persons)
        known_persons[speaker] = resolved_speaker_id

    date = str(occurred_at)[:10] if occurred_at else None
    if project is not None:
        known = [e for e in known_entities if _whole_word_in_text(re.sub(r" \([^)]*\)$", "", e), said)]
        prior = [dur.own_words(t) for _, t in turns]
        prompts = []
        for piece in work_chat.pieces(said):
            prompts.append(work_chat.build_prompt(project, piece, prior=prior, known=known, date=date))
            prior = [*prior, piece]
        system = work_chat.SYSTEM_PROMPT
    else:
        prompts = [build_entity_resolved_prompt(speaker, text, recent_turns=turns, known_entities=known_entities,
                                                occurred_at=date)]
        system = SYSTEM_PROMPT

    proposals: list[dict] = []
    for prompt in prompts:
        if stats is not None and hasattr(stats, "llm_calls"):
            stats.llm_calls += 1
        try:
            raw = await asyncio.to_thread(
                _call_llm_with_options, llm,
                [{"role": "system", "content": system}, {"role": "user", "content": prompt}])
        except Exception:
            if stats is not None and hasattr(stats, "llm_failed"):
                stats.llm_failed += 1
            _logger.warning("[EntityResolved] LLM call failed for msg=%s", message_id[:8], exc_info=True)
            continue
        found = parse_entity_resolved_response(raw)
        proposals += found if project is None else found[:MAX_WORK_CLAIMS]
    if not proposals:
        return 0
    if stats is not None and hasattr(stats, "proposed"):
        stats.proposed += len(proposals)

    observed_at = obs._as_datetime(occurred_at)
    effective_config = {
        **(config or {}),
        "observations": {**((config or {}).get("observations") or {}), "object_roles": True},
    }

    nlp = await asyncio.to_thread(_load_nlp, config) if project is not None else None
    writes = obs.WriteStats()
    drafts: list[obs.ObservationDraft] = []
    for p in proposals:
        draft = await _proposal_to_draft(
            gw,
            p,
            message_id=message_id,
            speaker=speaker,
            resolved_speaker_id=resolved_speaker_id,
            text=said,
            project=project,
            nlp=nlp,
            known_persons=known_persons,
            alt_labels_by_cid=alt_labels_by_cid,
            observed_at=observed_at,
            embedding_model=embedding_model,
            stats=stats,
        )
        if draft is None:
            writes.record(obs.WriteResult("rejected", None, "malformed_proposal"))
            continue
        if project is None:
            await _record(db, gw, draft, effective_config, writes)
        else:
            drafts.append(draft)
    if drafts:
        await _second_look(llm, said, drafts, stats)
    for draft in drafts:
        await _record(db, gw, draft, effective_config, writes)

    if stats is not None and hasattr(stats, "merge_write"):
        stats.merge_write(writes)
    return writes.created


_NEGATIVE_RE = re.compile(r"\b(?:no|not|never|none|without)\b|n't\b", re.IGNORECASE)


async def _second_look(llm: Any, said: str, drafts: list[obs.ObservationDraft], stats: Any) -> None:
    """B587: a claim stays lasting when a rule sees a standing cue in its sentence, or when a separate closed question
    about it gets a lasting answer in every order of the answers. No call when a turn has no lasting claim, and a
    claim's first "no" ends its questions; a failed call is a no."""
    for d in drafts:
        if d.durability != "lasting" or dur.stated_as_standing(said, d.evidence_text):
            continue
        sentence = dur.sentence_of(said, d.evidence_text)
        for order in work_chat.CHECK_ORDERS:
            prompt = work_chat.build_check_prompt(sentence, d.evidence_text, d.text_raw or d.object_text, order)
            if stats is not None and hasattr(stats, "llm_calls"):
                stats.llm_calls += 1
            try:
                raw = await asyncio.to_thread(_call_llm_with_options, llm, [{"role": "user", "content": prompt}])
            except Exception:
                _logger.warning("[EntityResolved] second look failed", exc_info=True)
                raw = None
            if not work_chat.says_lasting(raw, order):
                d.durability = "unsure"
                break


async def _record(db: Any, gw: Any, draft: obs.ObservationDraft, config: dict, writes: obs.WriteStats) -> None:
    result = await obs.record_observation(db, draft, config=config,
                                          supersede=obs.observations_supersede_enabled(config))
    writes.record(result)
    if result.ok and result.observation_id and draft.object_id:
        await gw.run("observations.link_about_concept", oid=result.observation_id, cid=draft.object_id)


def _load_nlp(config: dict | None) -> Any:
    try:
        from campy.brain.temporal_lobe.loop.step1_ner import get_nlp

        return get_nlp(((config or {}).get("nlp") or {}).get("spacy_model", "en_core_web_md"))
    except Exception:
        _logger.warning("[EntityResolved] no parser; instructions are not recognised", exc_info=True)
        return None


async def _proposal_to_draft(
    gw: Any,
    p: dict,
    *,
    message_id: str,
    speaker: str,
    resolved_speaker_id: str | None,
    text: str,
    known_persons: dict[str, str],
    alt_labels_by_cid: dict[str, list[str]],
    observed_at: datetime | None,
    embedding_model: str,
    stats: Any,
    project: sess.Project | None = None,
    nlp: Any = None,
    checked: tuple[str, str] | None = None,
) -> obs.ObservationDraft | None:
    """One proposal as a draft, or None when a rule rejects it. `checked` is `(statement, durability)` from
    `lasting.read_turn`, whose own checks replace the quote-overlap test and `durability.decide`."""
    subj_raw = _clean_str(p.get("subject_entity") or p.get("subject"))
    pred_raw = (_clean_str(p.get("predicate")) or "").lower().replace(" ", "_")
    obj_entity = _clean_str(p.get("object_entity"))
    obj_kind = _clean_str(p.get("object_kind"))
    obj_text = _clean_str(p.get("object_text") or p.get("object"))
    if not obj_text and obj_entity:
        obj_text = obj_entity
    quote_raw = _clean_str(p.get("quote"))
    polarity = (_clean_str(p.get("polarity")) or "asserted").lower()
    time_text = _clean_str(p.get("time"))

    try:
        conf = float(p.get("confidence")) if p.get("confidence") is not None else 0.75
    except (TypeError, ValueError):
        conf = 0.75

    if not (subj_raw and pred_raw and obj_text and quote_raw):
        return None

    if project is not None and pred_raw in obs.POLARITIES:
        # the small model sometimes writes the polarity in the predicate's place; both are closed lists, so it can be
        # told apart and put back
        if pred_raw != "negated" or not _NEGATIVE_RE.search(obj_text):
            polarity = pred_raw
        pred_raw = "plans" if pred_raw == "planned" else "has_attribute"
    if pred_raw not in obs.PREDICATES:
        mapped = predicate_by_lemma().get(predicate_lemma_key(pred_raw)) or (checked and "has_attribute")
        if not mapped:
            return None
        pred_raw = mapped
        if stats is not None and hasattr(stats, "predicate_normalised"):
            stats.predicate_normalised += 1

    if polarity not in obs.POLARITIES or conf < obs.MIN_CONFIDENCE or conf > 1.0:
        return None

    span = obs.locate_quote(text, quote_raw)
    if span is None and project is not None:
        m = re.search(r"\s+".join(re.escape(w) for w in quote_raw.split()), text, re.IGNORECASE)
        span = m.span() if m else None      # same words in another case; the turn's own spelling is what is stored
    if span is None:
        return None
    matched_quote = text[span[0]:span[1]]
    if len(matched_quote) > obs.MAX_EVIDENCE_CHARS or len(obj_text) > obs.MAX_OBJECT_CHARS:
        return None
    if is_stopword_only(obj_text) or obj_text.startswith(("{", "[")):
        return None
    if project is not None and not checked and not dur.supported(obj_text, matched_quote):
        return None

    subject_id, is_first_person = (
        ground_subject_entity(subj_raw, speaker, text, known_persons) if project is None else (None, False))
    if project is not None:
        found = await _work_subject(gw, subj_raw, project, resolved_speaker_id or "", message_id, text, matched_quote,
                                    embedding_model=embedding_model,
                                    statement=checked[0] if checked and checked[1] == "lasting" else "")
        if found is None:
            return None
        subject_id, draft_subject_text, display_subject = found
    elif is_first_person:
        if not subject_id:
            subject_id = resolved_speaker_id
        if not subject_id:
            return None
        display_subject = " ".join((speaker or "").split()) or subj_raw
        if subj_raw.lower() in _WE_WORDS:
            we_match = _whole_word_in_text(subj_raw, matched_quote) or _whole_word_in_text("we", matched_quote)
            draft_subject_text = we_match or subj_raw
        else:
            draft_subject_text = "I"
    else:
        if not subject_id and introduced_person(subj_raw, text) and await find_existing_concept(gw, subj_raw) is None:
            subject_id = await _admit_subject(gw, subj_raw, message_id, person=True, embedding_model=embedding_model)
            known_persons[subj_raw] = subject_id
        if not subject_id:
            return None
        display_subject = subj_raw
        if _whole_word_in_text(subj_raw, matched_quote):
            draft_subject_text = subj_raw
        else:
            alt_hit = next(
                (a for a in alt_labels_by_cid.get(subject_id, ()) if _whole_word_in_text(a, matched_quote)),
                None,
            )
            if alt_hit:
                draft_subject_text = alt_hit
            else:
                pron_m = _THIRD_PERSON_PRONOUN_RE.search(matched_quote)
                draft_subject_text = pron_m.group(1) if pron_m else subj_raw

    object_id: str | None = None
    if obj_entity:
        object_id = await _admit_object_concept(
            gw,
            obj_entity,
            obj_kind,
            message_id,
            text,
            embedding_model=embedding_model,
            proper_only=project is not None,
        )
        if object_id == subject_id:
            object_id = None

    resolved_time = normalize_time(time_text, observed_at) if time_text else None
    attr_name: str | None = None
    attr_value: str | None = None
    if pred_raw == "is_a" and polarity == "asserted" and functional_attribute(obj_kind) == "occupation":
        # B587: a job has one current value, so it is written as the attribute that a newer job replaces
        pred_raw, obj_text = "has_attribute", f"occupation: {obj_entity or obj_text}"
    if pred_raw == "has_attribute" and ":" in obj_text:
        k_part, v_part = obj_text.split(":", 1)
        pair, _ = attribute_names.validate_structured(
            {"name": k_part.strip(), "value": v_part.strip()}, text
        )
        if pair:
            attr_name, attr_value = pair

    draft = obs.ObservationDraft(
        evidence_ref=message_id,
        evidence_text=matched_quote,
        subject_text=draft_subject_text,
        predicate=pred_raw,
        object_text=obj_text,
        extraction_method="llm",
        confidence=conf,
        rule_version=RULE_VERSION,
        polarity=polarity,
        subject_id=subject_id,
        object_id=object_id,
        time_text=time_text,
        time_start=resolved_time.start if resolved_time else None,
        time_end=resolved_time.end if resolved_time else None,
        time_precision=resolved_time.precision if resolved_time else None,
        speaker=speaker or None,
        observed_at=observed_at,
        attr_name=attr_name,
        attr_value=attr_value,
        durability=checked[1] if checked else None if project is None else dur.decide(
            p.get("durability"), text=text, quote=matched_quote, polarity=polarity, nlp=nlp),
    )
    shown = obs.ObservationDraft(**{**draft.__dict__, "subject_text": display_subject})
    draft.text_raw = checked[0] if checked else obs.render_observation_text(shown)
    draft.embedding = await asyncio.to_thread(_safe_embed, draft.text_raw, model_name=embedding_model)
    return draft
