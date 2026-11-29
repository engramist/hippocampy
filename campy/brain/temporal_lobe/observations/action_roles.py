"""Deterministic HAS_ACTION role enrichment for Observations.

Gated behind `[observations] deterministic_action_roles` (default ``False``,
env ``CAMPY_DETERMINISTIC_ACTION_ROLES=1``, in no profile until gated).

Design invariants:
  * Graph first (P2): zero shadow stores; writes only through existing `roles.*`
    and `kinds.*` NamedQueries (`roles.ensure_action_concept`, `roles.link_action`,
    `kinds.link_broader`).
  * Rules decide (P3): deterministic spaCy root/content verb lemmatization mapped
    to WordNet primary verb synsets (`wn:<synset>`) + 1-hop concrete hypernym.
  * Generalise, don't memorise (P4): closed list of English light verbs only.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import time
from typing import Any

from campy.brain.hippocampus import kinds as kinds_mod
from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.temporal_lobe.lexicon import wordnet as wn_mod

_logger = logging.getLogger(__name__)

LIGHT_VERBS: frozenset[str] = frozenset({
    "be", "have", "do", "go", "get", "make", "say", "tell", "feel", "think",
    "want", "like", "love", "know", "see", "come", "take", "give", "let",
    "try", "keep", "seem", "look", "need", "use", "find",
})


@dataclass
class ActionRoleSweepStats:
    observations_scanned: int = 0
    actions_linked: int = 0
    action_concepts_ensured: int = 0
    errors: int = 0
    elapsed_ms: float = 0.0


def deterministic_action_roles_enabled(config: dict | None) -> bool:
    """`[observations] deterministic_action_roles` (default False)."""
    return bool(((config or {}).get("observations") or {}).get("deterministic_action_roles", False))


def _load_nlp(nlp: Any | None = None) -> Any | None:
    if nlp is not None:
        return nlp
    try:
        import spacy
        return spacy.load("en_core_web_md", disable=["ner"])
    except Exception:
        return None


def extract_action_verbs(quote: str, *, nlp: Any | None = None) -> list[str]:
    """Extract up to 2 concrete content verb lemmas from an Observation's evidence quote."""
    text = " ".join((quote or "").strip().split())[:300]
    if not text:
        return []
    model = _load_nlp(nlp)
    verbs: list[str] = []
    if model is not None:
        doc = model(text)
        for tok in doc:
            if tok.pos_ == "VERB" and tok.lemma_.isalpha() and len(tok.lemma_) >= 3:
                lm = tok.lemma_.lower()
                if lm not in LIGHT_VERBS and lm not in verbs:
                    verbs.append(lm)
        return verbs[:2]
    return []


async def link_observation_action_role(
    gw: Any,
    oid: str,
    quote: str,
    *,
    nlp: Any | None = None,
    ensured: set[str] | None = None,
) -> bool:
    """Link one Observation to its primary WordNet action Concept (+ 1-hop hypernym)."""
    wn = wn_mod._wn()
    if wn is None:
        return False
    verbs = extract_action_verbs(quote, nlp=nlp)
    if not verbs:
        return False
    v = verbs[0]
    try:
        syns = wn.synsets(v, pos="v")
    except Exception:
        syns = []
    if not syns:
        return False
    s0 = syns[0]
    acid = f"wn:{s0.name()}"
    now = datetime.now(timezone.utc).isoformat()
    seen = ensured if ensured is not None else set()

    if acid not in seen:
        await gw.run("roles.ensure_action_concept", cid=acid, text=v, now=now)
        seen.add(acid)
        try:
            hyps = s0.hypernyms()[:1]
        except Exception:
            hyps = []
        for hyp in hyps:
            hname = hyp.lemma_names()[0].replace("_", " ").lower()
            hcid = f"wn:{hyp.name()}"
            if hcid not in seen and hname not in LIGHT_VERBS and len(hname) >= 3:
                await gw.run("roles.ensure_action_concept", cid=hcid, text=hname, now=now)
                seen.add(hcid)
            if hcid in seen and hcid != acid:
                await kinds_mod.link_broader(gw, acid, hcid)
    await gw.run("roles.link_action", oid=oid, cid=acid)
    return True


def _query_unlinked_observations(gw: Any) -> list[dict[str, Any]]:
    client = getattr(gw, "_client", None)
    exec_collect = getattr(client, "_execute_and_collect", None)
    if exec_collect is None:
        return []
    sparql = """
        PREFIX campy: <https://campy.dev/ns#>
        SELECT ?oid ?quote WHERE {
          ?o a campy:Observation ; campy:observation_id ?oid ; campy:evidence_text ?quote .
          FILTER NOT EXISTS { ?o campy:archived true }
          FILTER NOT EXISTS { ?o campy:DEPRECATED_BY ?_newer }
          FILTER NOT EXISTS { ?o campy:HAS_ACTION ?a }
        }
        ORDER BY ?oid
    """
    try:
        return list(exec_collect(sparql))
    except Exception:
        return []


async def sweep_action_roles(
    db: Any,
    *,
    config: dict | None = None,
    nlp: Any | None = None,
) -> ActionRoleSweepStats:
    """Idempotent GCL sweep linking deterministic HAS_ACTION roles on unlinked Observations."""
    t0 = time.perf_counter()
    stats = ActionRoleSweepStats()
    if config is not None and not deterministic_action_roles_enabled(config):
        return stats
    gw = get_gateway(db)
    model = _load_nlp(nlp)
    rows = _query_unlinked_observations(gw)
    stats.observations_scanned = len(rows)
    ensured: set[str] = set()
    for row in rows:
        oid = str(row.get("oid") or "")
        quote = str(row.get("quote") or "")
        if not oid or not quote:
            continue
        try:
            if await link_observation_action_role(gw, oid, quote, nlp=model, ensured=ensured):
                stats.actions_linked += 1
        except Exception:
            stats.errors += 1
            _logger.debug("sweep_action_roles failed for %s", oid, exc_info=True)
    stats.action_concepts_ensured = len(ensured)
    stats.elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return stats
