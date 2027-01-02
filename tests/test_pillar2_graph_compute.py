"""Pillar 2 Graph-as-Logic integration tests against a real Oxigraph store.

Verifies:
1. `thalamus.subject_computed_count` computes COUNT(DISTINCT ?item_key) inside Oxigraph
   (deduplicating resolved Concept IRIs, excluding archived/DEPRECATED_BY and other subjects).
2. `thalamus.subject_computed_timeline` orders dated Observations chronologically inside
   Oxigraph (`ORDER BY ASC(?event_at)`) with exact `EVIDENCED_BY` message provenance.
3. Abstention / empty behavior: returns None when 0 anchored Observations match.
4. Flag-off default invariance (`[retrieval] graph_compute = False`).
5. Rendered prompt formatting via `ask._bundle_to_prompt` (SKILL.md Rule 8).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.ask import _bundle_to_prompt
from campy.brain.thalamus.bundle_compiler import BundleSection, ContextBundle
from campy.brain.thalamus.graph_compute import stage_graph_computed


@dataclass
class _StubAnalysis:
    question: str
    subject_id: str | None = "c_user"
    tie: bool = False
    anchor_ids: list[str] = field(default_factory=list)
    concepts: list[dict] = field(default_factory=list)
    kind_id: str | None = None


def _seed_store(tmp_path: Path, *, include_retro: bool = False) -> OxigraphClient:
    db = OxigraphClient(str(tmp_path / "graph"))

    # Subjects
    u_user = db.write_node("Concept", {"concept_id": "c_user", "text_raw": "User"})
    u_other = db.write_node("Concept", {"concept_id": "c_other", "text_raw": "Alex"})
    subj_uri = {"c_user": u_user, "c_other": u_other}

    # Kind hierarchy: jazz_concert -BROADER-> concert
    u_concert = db.write_node("Concept", {"concept_id": "k_concert", "text_raw": "concert", "kind_scheme": "kind"})
    u_jazz = db.write_node("Concept", {"concept_id": "k_jazz", "text_raw": "jazz concert", "kind_scheme": "kind"})
    db.write_edge("BROADER", u_jazz, u_concert)
    kind_uri = {"k_concert": u_concert, "k_jazz": u_jazz}

    # Entities: 3 distinct concerts for User (e1 mentioned twice in 2 sessions -> still 1 distinct item!),
    # plus 1 concert for Alex (must be excluded), plus 1 deprecated concert, plus 1 archived concert.
    ent_uri: dict[str, str] = {}
    for cid, label, kind_id in [
        ("e_c1", "Blue Note Jazz Night", "k_jazz"),
        ("e_c2", "Red Rocks Symphony", "k_concert"),
        ("e_c3", "Beacon Indie Show", "k_concert"),
        ("e_c_dep", "Cancelled Tour", "k_concert"),
        ("e_c_arch", "Archived Gig", "k_concert"),
        ("e_c_other", "Alex Festival", "k_concert"),
    ]:
        ent_uri[cid] = db.write_node("Concept", {"concept_id": cid, "text_raw": label})
        db.write_edge("INSTANCE_OF", ent_uri[cid], kind_uri[kind_id])

    # Messages inserted intentionally OUT OF chronological order
    msgs = [
        ("m_mar", "2026-03-15T10:00:00+00:00", "I went to Red Rocks Symphony in March."),
        ("m_jan", "2026-01-10T18:00:00+00:00", "I went to Blue Note Jazz Night in January."),
        ("m_feb", "2026-02-20T12:00:00+00:00", "Blue Note Jazz Night was my favorite show."),
        ("m_may", "2026-05-04T20:00:00+00:00", "I saw Beacon Indie Show in May."),
        ("m_dep", "2026-01-02T09:00:00+00:00", "I planned Cancelled Tour early Jan."),
        ("m_arch", "2026-04-01T09:00:00+00:00", "Old archived gig."),
        ("m_other", "2026-02-01T09:00:00+00:00", "Alex went to Alex Festival."),
    ]
    msg_uri: dict[str, str] = {}
    for mid, when_iso, txt in msgs:
        msg_uri[mid] = db.write_node("Message", {
            "message_id": mid,
            "text_raw": txt,
            "role": "user",
            "speaker": "User" if mid != "m_other" else "Alex",
            "occurred_at": datetime.fromisoformat(when_iso),
        })

    # Observations anchored on subjects with HAS_OBJECT + EVIDENCED_BY
    obs_rows = [
        ("o_mar", "c_user", "did", "Red Rocks Symphony", "e_c2", "2026-03-15T10:00:00+00:00", "m_mar", "went to Red Rocks Symphony", False),
        ("o_jan", "c_user", "did", "Blue Note Jazz Night", "e_c1", "2026-01-10T18:00:00+00:00", "m_jan", "went to Blue Note Jazz Night", False),
        ("o_feb_dup", "c_user", "prefers", "Blue Note Jazz Night", "e_c1", "2026-02-20T12:00:00+00:00", "m_feb", "Blue Note Jazz Night was my favorite", False),
        ("o_may", "c_user", "did", "Beacon Indie Show", "e_c3", "2026-05-04T20:00:00+00:00", "m_may", "saw Beacon Indie Show", False),
        ("o_dep", "c_user", "plans", "Cancelled Tour", "e_c_dep", "2026-01-02T09:00:00+00:00", "m_dep", "planned Cancelled Tour", False),
        ("o_arch", "c_user", "did", "Archived Gig", "e_c_arch", "2026-04-01T09:00:00+00:00", "m_arch", "Old archived gig", True),
        ("o_other", "c_other", "did", "Alex Festival", "e_c_other", "2026-02-01T09:00:00+00:00", "m_other", "Alex went to Alex Festival", False),
    ]
    obs_uri: dict[str, str] = {}
    for oid, sid, pred, obj_txt, obj_id, when_iso, mid, quote, archived in obs_rows:
        props = {
            "observation_id": oid,
            "subject_id": sid,
            "predicate": pred,
            "object_text": obj_txt,
            "object_id": obj_id,
            "observed_at": datetime.fromisoformat(when_iso),
            "evidence_text": quote,
        }
        if archived:
            props["archived"] = True
        obs_uri[oid] = db.write_node("Observation", props)
        db.write_edge("HAS_SUBJECT", obs_uri[oid], subj_uri[sid])
        db.write_edge("HAS_OBJECT", obs_uri[oid], ent_uri[obj_id])
        db.write_edge("EVIDENCED_BY", obs_uri[oid], msg_uri[mid])

    # Mark o_dep as DEPRECATED_BY o_jan
    db.write_edge("DEPRECATED_BY", obs_uri["o_dep"], obs_uri["o_jan"])

    if include_retro:
        # Observation mentioned on 2026-05-10 whose resolved event date (time_start) was 2026-02-05
        u_ent = db.write_node("Concept", {"concept_id": "e_c_retro", "text_raw": "Winter Acoustic Set"})
        db.write_edge("INSTANCE_OF", u_ent, kind_uri["k_concert"])
        u_msg = db.write_node("Message", {
            "message_id": "m_may_retro",
            "text_raw": "Back in early February I went to Winter Acoustic Set.",
            "role": "user",
            "speaker": "User",
            "occurred_at": datetime.fromisoformat("2026-05-10T10:00:00+00:00"),
        })
        u_obs = db.write_node("Observation", {
            "observation_id": "o_retro",
            "subject_id": "c_user",
            "predicate": "did",
            "object_text": "Winter Acoustic Set",
            "object_id": "e_c_retro",
            "time_start": datetime.fromisoformat("2026-02-05T00:00:00+00:00"),
            "observed_at": datetime.fromisoformat("2026-05-10T10:00:00+00:00"),
            "evidence_text": "went to Winter Acoustic Set in early February",
        })
        db.write_edge("HAS_SUBJECT", u_obs, subj_uri["c_user"])
        db.write_edge("HAS_OBJECT", u_obs, u_ent)
        db.write_edge("EVIDENCED_BY", u_obs, u_msg)

    return db


@pytest.mark.asyncio
async def test_pillar2_sparql_distinct_count_and_chronological_order(tmp_path: Path):
    from campy.brain.hippocampus.graph.gateway import get_gateway

    db = _seed_store(tmp_path)
    cfg = {"retrieval": {"graph_compute": True}}
    analysis = _StubAnalysis(
        question="How many concerts did I go to, and which happened first?",
        subject_id="c_user",
        kind_id="k_concert",
    )

    # 1. Direct SPARQL COUNT(DISTINCT ?item_key) must deduplicate e_c1 across o_jan + o_feb_dup -> 3 distinct items
    #    (excluding Alex's concert, archived o_arch, and deprecated o_dep).
    gw = get_gateway(db)
    count_rows = await gw.run(
        "thalamus.subject_computed_count",
        sids=["c_user"],
        kind_ids=["k_concert"],
        ent_ids=[],
        need_kind=1,
    )
    assert int(count_rows[0]["distinct_items"]) == 3
    assert int(count_rows[0]["distinct_turns"]) == 4
    assert int(count_rows[0]["total_observations"]) == 4

    # 2. stage_graph_computed emits chronological timeline lines ONLY (v2 drops partial count header)
    sec = await stage_graph_computed(db, cfg, analysis)
    assert sec is not None
    items = sec["content"]
    assert all(i["type"] == "GraphComputedEvent" for i in items)

    dates = [e["event_at"] for e in items]
    assert dates == ["2026-01-10", "2026-02-20", "2026-03-15", "2026-05-04"]
    assert [e["msg_id"] for e in items] == ["m_jan", "m_feb", "m_mar", "m_may"]
    assert "o_other" not in [e["obs_id"] for e in items]
    assert "o_dep" not in [e["obs_id"] for e in items]
    assert "o_arch" not in [e["obs_id"] for e in items]

    # 3. SKILL.md Rule 8: verify rendered prompt format via ask._bundle_to_prompt
    bundle = ContextBundle(
        query=analysis.question,
        sections=[BundleSection(
            section_type="graph_computed",
            content=items,
            token_estimate=sec["token_estimate"],
            source_node_ids=sec["source_node_ids"],
        )],
        total_token_estimate=sec["token_estimate"],
        token_budget=4000,
        truncated=False,
        sources=sec["source_node_ids"],
        compilation_ms=1.0,
    )
    prompt = _bundle_to_prompt(bundle, analysis.question, cfg)
    assert "[graph_computed:" in prompt
    assert "[computed: count]" not in prompt
    assert "[mentioned: 2026-01-10]" in prompt and "[m_jan]" in prompt


@pytest.mark.asyncio
async def test_pillar2_time_start_orders_by_event_date_not_mention_date(tmp_path: Path):
    """Observation mentioned in May with resolved time_start in February must sort BEFORE March
    inside Oxigraph SPARQL and render distinct [event: ... | mentioned: ...] provenance."""
    db = _seed_store(tmp_path, include_retro=True)
    cfg = {"retrieval": {"graph_compute": True}}
    analysis = _StubAnalysis(
        question="Which concert happened first?",
        subject_id="c_user",
        kind_id="k_concert",
    )
    sec = await stage_graph_computed(db, cfg, analysis)
    assert sec is not None
    items = sec["content"]
    # Ordered by COALESCE(time_start, observed_at): Jan 10 -> Feb 05 (retro!) -> Feb 20 -> Mar 15 -> May 04
    assert [e["event_at"] for e in items] == [
        "2026-01-10", "2026-02-05", "2026-02-20", "2026-03-15", "2026-05-04",
    ]
    retro = items[1]
    assert retro["obs_id"] == "o_retro"
    assert retro["time_start"] == "2026-02-05"
    assert retro["mentioned_at"] == "2026-05-10"
    assert "[event: 2026-02-05 | mentioned: 2026-05-10]" in retro["text"]


@pytest.mark.asyncio
async def test_pillar2_historical_timeline_includes_deprecated(tmp_path: Path):
    db = _seed_store(tmp_path)
    cfg = {"retrieval": {"graph_compute": True}}
    analysis = _StubAnalysis(
        question="Which concert did I plan earlier before January 10?",
        subject_id="c_user",
        kind_id="k_concert",
    )

    sec = await stage_graph_computed(db, cfg, analysis)
    assert sec is not None
    events = [i for i in sec["content"] if i["type"] == "GraphComputedEvent"]
    # Historical query ("earlier", "before") includes deprecated o_dep (2026-01-02) first
    assert events[0]["obs_id"] == "o_dep"
    assert events[0]["event_at"] == "2026-01-02"


@pytest.mark.asyncio
async def test_pillar2_empty_returns_none_and_flag_off_is_noop(tmp_path: Path):
    db = _seed_store(tmp_path)
    db.write_node("Concept", {"concept_id": "k_book", "text_raw": "book", "kind_scheme": "kind"})

    # 0 matching observations -> must return None (abstain, never approximate)
    empty_analysis = _StubAnalysis(
        question="How many books did I read?",
        subject_id="c_user",
        kind_id="k_book",
    )
    assert await stage_graph_computed(db, {"retrieval": {"graph_compute": True}}, empty_analysis) is None

    # Flag OFF (default) -> must return None even when data exists
    live_analysis = _StubAnalysis(
        question="How many concerts did I go to?",
        subject_id="c_user",
        kind_id="k_concert",
    )
    assert await stage_graph_computed(db, {"retrieval": {"graph_compute": False}}, live_analysis) is None
    assert await stage_graph_computed(db, {}, live_analysis) is None
