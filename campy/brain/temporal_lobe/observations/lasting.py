"""B587 v2: read one project-chat turn for lasting facts with a larger local model.

The small model of v1 missed facts and stored ones that made no sense without the message. Here a larger model lists
the claims, restates each as a sentence that stands alone, and says whether it outlives the request. That model is too
big to stay loaded, so `brainstem.lasting_batch` calls this while the machine is idle.

The model proposes; rules decide (PRINCIPLES 3): the quote must be the user's own words, every name and number in the
restated sentence must come from the message, the subject must be resolved, and two of three answers must agree that
the statement holds. Nobody is asked to confirm anything. A claim that fails the last questions is stored as `one_off`
(tag, do not drop); one that fails grounding is not stored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import Any

from campy.brain.hippocampus import observations as obs
from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.temporal_lobe.observations import durability as dur
from campy.brain.temporal_lobe.observations import entity_resolved as er
from campy.brain.temporal_lobe.observations import session_subjects as sess
from campy.brain.temporal_lobe.observations import work_chat

_logger = logging.getLogger(__name__)

RULE_VERSION = "lasting-2"
MIN_HOLDS = 2              # of the three scope answers
MAX_STATEMENT_WORDS = 40
_NEAR = 0.8                # a name this close to one in the message is the same name, spelled differently
_TOKEN_RE = re.compile(r"[A-Za-z0-9][\w.+#-]*")
_ENDINGS = ("s", "es", "d", "ed", "ing")
_FREE_WORDS = frozenset("the a an user user's users in for when if work all only".split())


class ModelUnavailable(RuntimeError):
    """The model did not answer: the turn stays waiting."""


def _near(word: str, others: list[str]) -> str | None:
    best = max(others, key=lambda o: SequenceMatcher(None, word, o).ratio(), default=None)
    if best is not None and SequenceMatcher(None, word, best).ratio() >= _NEAR:
        return best
    return next((o for o in others if len(word) > 3 and sorted(o) == sorted(word)), None)     # "wbep" for WEBP


def mend_project_name(statement: str, project: sess.Project) -> str:
    """The model misspells unusual project names ("hippocampusy"); the graph knows the right one."""
    names = {s.casefold() for s in project.surfaces()}

    def fix(m: re.Match) -> str:
        w = m.group(0)
        near = w.casefold() not in names and len(project.name) >= 6 and _near(w.casefold(), [project.name.casefold()])
        return project.name if near else w

    return re.sub(r"[\w-]+", fix, statement)


def _said(name: str, said: list[str]) -> bool:
    """Is this name in the user's words, as typed, misspelt, inflected ("PRed" from "PR") or shortened ("Bros")?"""
    return bool(_near(name, said) or _near(name.rstrip("s"), said)) or any(
        len(w) > 1 and name.startswith(w) and name[len(w):] in _ENDINGS or len(name) > 3 and w.startswith(name[:-1])
        for w in said)


def grounded(statement: str, own_text: str, project: sess.Project) -> bool:
    """Every number, and every name the sentence did not have to capitalise, is in the user's words or is the project."""
    said = [w.casefold().strip(".") for w in _TOKEN_RE.findall(own_text)]
    said += [p for w in said for p in re.split(r"[-_./]", w) if p]
    names = {p.casefold() for s in project.surfaces() for p in (s, *re.split(r"[-_\s]", s))}
    for i, m in enumerate(_TOKEN_RE.finditer(statement)):
        word = m.group(0).strip(".")
        low = word.casefold().removesuffix("'s")
        if any(ch.isdigit() for ch in low):
            if low not in said and low not in names:
                return False
        elif any(ch.isupper() for ch in (word[1:] if i == 0 else word)):
            parts = [p for p in re.split(r"[-_./]", low) if p]      # "Plan.md" for "the plan"
            if low not in _FREE_WORDS and low not in names and not _said(low, said) \
                    and not (len(parts) > 1 and _said(parts[0], said)):
                return False
    return True


def parse_restated(raw: str | None) -> tuple[str | None, str, bool]:
    """`(sentence or None, kind letter, still true in a month)`; anything unreadable is no sentence."""
    m = re.search(r"\{.*\}", raw or "", re.DOTALL)
    try:
        d = json.loads(m.group(0)) if m else {}
    except ValueError:
        d = {}
    fact = d.get("fact")
    fact = " ".join(fact.split()) if isinstance(fact, str) else ""
    if fact.casefold() in ("", "null", "none") or len(fact.split()) > MAX_STATEMENT_WORDS:
        return None, "", False
    return fact, str(d.get("kind") or "")[:1].upper(), str(d.get("in_a_month") or "").strip().lower() == "yes"


async def _ask(llm: Any, prompt: str, system: str | None = None) -> str:
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    try:
        return await asyncio.to_thread(er._call_llm_with_options, llm, messages) or ""
    except Exception as exc:
        raise ModelUnavailable(repr(exc)[:200]) from exc


async def _judge(llm: Any, project: sess.Project, said: str, proposal: dict) -> tuple[str, str] | None:
    """`(statement, durability)` for one proposed claim, or None when it is not what the user said."""
    claim = f"{proposal.get('subject')} - {proposal.get('predicate')} - {proposal.get('object_text')}"
    raw = await _ask(llm, work_chat.build_restate_prompt(project.name, said, claim, str(proposal["quote"])))
    statement, kind, keeps = parse_restated(raw)
    if statement is None or kind not in work_chat.FACT_KINDS or kind == "I":
        return None
    statement = mend_project_name(statement, project)
    if not grounded(statement, said, project):
        return None
    if kind not in work_chat.LASTING_KINDS or not keeps:
        return statement, "one_off"
    votes: Counter = Counter()
    for n, order in enumerate(work_chat.SCOPE_ORDERS, 1):
        votes[work_chat.scope_of(await _ask(llm, work_chat.build_scope_prompt(project.name, said, statement, order)),
                                 order)] += 1
        if votes["holds"] >= MIN_HOLDS or n - votes["holds"] > len(work_chat.SCOPE_ORDERS) - MIN_HOLDS:
            break
    return statement, "lasting" if votes["holds"] >= MIN_HOLDS else "one_off"


async def read_turn(db: Any, llm: Any, message_id: str, config: dict, *,
                    embedding_model: str = obs.EMBEDDING_MODEL) -> Counter:
    """Read one turn and write its claims. Returns counts. Raises ModelUnavailable when the model does not answer; the
    write is idempotent, so the turn can be read again."""
    gw = get_gateway(db)
    out: Counter = Counter()
    rows = await gw.run("observations.get_message", mid=message_id)
    if not rows or rows[0].get("role") not in obs.EVIDENCE_ROLES or (rows[0].get("speaker") or "").strip() \
            or await sess.has_named_speaker(gw, message_id):
        return out
    said = dur.own_words(rows[0].get("text_raw") or "")
    if dur.own_word_count(said) < er.MIN_OWN_WORDS:
        return out
    project = await sess.ensure_project(gw, message_id)
    if project is None:
        return out
    when = rows[0].get("occurred_at") or rows[0].get("created_at")
    turns, entities, persons, alt_labels, _ = await er._load_known_context(
        gw, message_id=message_id, speaker="", speaker_id="", recent_turns=[])
    user_id = await sess.ensure_user(gw, persons)
    persons[sess.USER_LABEL] = user_id
    known = [e for e in entities if er._whole_word_in_text(re.sub(r" \([^)]*\)$", "", e), said)]
    prior = [dur.own_words(t) for _, t in turns]
    proposals: list[dict] = []
    for piece in work_chat.pieces(said):
        prompt = work_chat.build_prompt(project, piece, prior=prior, known=known, date=str(when)[:10] if when else None)
        prior = [*prior, piece]
        found = er.parse_entity_resolved_response(await _ask(llm, prompt, work_chat.SYSTEM_PROMPT)) or []
        proposals += [p for p in found if isinstance(p, dict)][:er.MAX_WORK_CLAIMS]

    write_config = {**config, "observations": {**(config.get("observations") or {}), "object_roles": True}}
    writes = obs.WriteStats()
    seen: set[str] = set()
    for p in proposals:
        if str(p.get("durability") or "").strip().lower() != "lasting":
            continue
        out["proposed"] += 1
        if not p.get("object_text") or not p.get("quote") or not er._span_in_text(str(p["quote"]), said):
            out["not_quoted"] += 1
            continue
        checked = await _judge(llm, project, said, p)
        if checked is None:
            out["not_grounded"] += 1
            continue
        if checked[0].casefold() in seen:
            continue
        seen.add(checked[0].casefold())
        draft = await er._proposal_to_draft(
            gw, p, message_id=message_id, speaker=sess.USER_LABEL, resolved_speaker_id=user_id, text=said,
            known_persons=persons, alt_labels_by_cid=alt_labels, observed_at=obs._as_datetime(when),
            embedding_model=embedding_model, stats=None, project=project, checked=checked)
        if draft is None:
            out["no_subject"] += 1
            continue
        draft.rule_version = RULE_VERSION
        before = writes.created + writes.duplicate
        await er._record(db, gw, draft, write_config, writes)
        out[checked[1] if writes.created + writes.duplicate > before else "rejected"] += 1
    return out
