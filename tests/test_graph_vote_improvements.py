"""Tests for historical graph-vote SPARQL path and ask empty thinking-model retry guard."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from campy.brain.hippocampus.graph.gateway import GraphGateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries import REGISTRY
from campy.brain.thalamus import graph_vote as gv
from campy.brain.thalamus.ask import run_ask

NS = "https://campy.dev/ns#"
ID = "https://campy.dev/id/"


def _msg(i: str) -> str:
    return f"{ID}Message/{i}"


def _concept(cid, label):
    return f'<{ID}Concept/{cid}> a <{NS}Concept> ; <{NS}concept_id> "{cid}" ; <{NS}text_raw> "{label}" .\n'


def _obs(oid, subject, mid, day, obj=None, about=(), superseded_by=None):
    o = f"<{ID}Observation/{oid}>"
    t = (
        f'{o} a <{NS}Observation> ; <{NS}observation_id> "{oid}" ; '
        f'<{NS}HAS_SUBJECT> <{ID}Concept/{subject}> ; <{NS}EVIDENCED_BY> <{_msg(mid)}> .\n'
    )
    t += f'<{_msg(mid)}> a <{NS}Message> ; <{NS}message_id> "{mid}" ; <{NS}occurred_at> "2023-05-{day:02d}T10:00:00+00:00" .\n'
    if obj:
        t += f"{o} <{NS}HAS_OBJECT> <{ID}Concept/{obj}> .\n"
    for a in about:
        t += f"{o} <{NS}OBSERVATION_ABOUT> <{ID}Concept/{a}> .\n"
    if superseded_by:
        t += f"{o} <{NS}DEPRECATED_BY> <{ID}Observation/{superseded_by}> .\n"
    return t


@pytest.fixture
def gw(tmp_path):
    db = OxigraphClient(tmp_path / "gv_hist.db")
    triples = "".join([
        _concept("u", "User"),
        _concept("old_bike", "road bike"),
        _concept("new_bike", "gravel bike"),
        _obs("o_old", "u", "m_old_bike", 1, obj="old_bike", about=["old_bike"], superseded_by="o_new"),
        _obs("o_new", "u", "m_new_bike", 15, obj="new_bike", about=["old_bike"]),
    ])
    db.store.update(f"INSERT DATA {{ {triples} }}")
    return GraphGateway(db, REGISTRY)


def test_is_historical_query_router():
    # Positive: explicit prior-state / archived-history phrasing
    assert gv.is_historical_query("Before I bought the gravel bike, what did I ride?") is True
    assert gv.is_historical_query("What was my previous goal?") is True
    assert gv.is_historical_query("Where did I used to live?") is True
    assert gv.is_historical_query("Who was my former employer?") is True
    assert gv.is_historical_query("What was my old address?") is True
    assert gv.is_historical_query("What was my initial target time?") is True
    assert gv.is_historical_query("What is the history of my bike purchases?") is True
    assert gv.is_historical_query("What did I pick at first?") is True
    assert gv.is_historical_query("What phone did I switch from? I switched from which model?") is True
    assert gv.is_historical_query("What plan did I changed from in the past?") is True
    assert gv.is_historical_query("Where did I work back when I lived in Seattle?") is True
    assert gv.is_historical_query("Which city had I moved from?") is True

    # Negative: everyday past-tense / current-truth questions must NOT trigger archived lookup
    assert gv.is_historical_query("What bike do I currently own?") is False
    assert gv.is_historical_query("What did I buy last week?") is False
    assert gv.is_historical_query("What was the first thing I ate today?") is False


@pytest.mark.asyncio
async def test_historical_query_includes_superseded_observations(gw):
    cfg = {"retrieval": {"graph_vote": True}}
    live_analysis = SimpleNamespace(
        subject_id="u",
        anchor_ids=("u",),
        tie=False,
        kind_id=None,
        question="What bike do I currently own?",
        concepts=({"id": "u", "role": "person"}, {"id": "old_bike", "role": "entity"}),
    )
    live_turns = [u.rsplit("/", 1)[-1] for u in await gv.graph_vote_turns(gw, cfg, live_analysis)]
    assert "m_old_bike" not in live_turns
    assert "m_new_bike" in live_turns

    hist_analysis = SimpleNamespace(
        subject_id="u",
        anchor_ids=("u",),
        tie=False,
        kind_id=None,
        question="Before I got my gravel bike, what bike did I own?",
        concepts=({"id": "u", "role": "person"}, {"id": "old_bike", "role": "entity"}),
    )
    hist_turns = [u.rsplit("/", 1)[-1] for u in await gv.graph_vote_turns(gw, cfg, hist_analysis)]
    assert "m_old_bike" in hist_turns
    assert "m_new_bike" in hist_turns


@pytest.mark.asyncio
async def test_ask_retries_once_on_empty_thinking_model_answer():
    fake_bundle = SimpleNamespace(
        sections=[SimpleNamespace(section_type="conversation", content=[{"text": "I went to bed at 2 AM."}], token_estimate=20)],
        total_token_estimate=20,
    )
    fake_llm = MagicMock()
    fake_llm.achat = AsyncMock(side_effect=["   ", "You went to bed at 2 AM."])
    fake_llm.last_usage = {}
    meta: dict = {}

    with (
        patch("campy.brain.thalamus.ask.compile_bundle", new=AsyncMock(return_value=fake_bundle)),
        patch("campy.brain.thalamus.ask._get_llm", return_value=fake_llm),
    ):
        ans = await run_ask(
            query="What time did I go to bed?",
            session_id="s1",
            db=MagicMock(),
            config={"ask": {"answer_style": "cite"}},
            capture=False,
            meta=meta,
        )

    assert ans == "You went to bed at 2 AM."
    assert fake_llm.achat.call_count == 2
    assert meta.get("empty_answer_retried") is True


@pytest.mark.asyncio
async def test_ask_does_not_retry_when_answer_is_non_empty():
    fake_bundle = SimpleNamespace(
        sections=[SimpleNamespace(section_type="conversation", content=[{"text": "I went to bed at 2 AM."}], token_estimate=20)],
        total_token_estimate=20,
    )
    fake_llm = MagicMock()
    fake_llm.achat = AsyncMock(return_value="You went to bed at 2 AM.")
    fake_llm.last_usage = {}
    meta: dict = {}

    with (
        patch("campy.brain.thalamus.ask.compile_bundle", new=AsyncMock(return_value=fake_bundle)),
        patch("campy.brain.thalamus.ask._get_llm", return_value=fake_llm),
    ):
        ans = await run_ask(
            query="What time did I go to bed?",
            session_id="s1",
            db=MagicMock(),
            config={"ask": {"answer_style": "cite"}},
            capture=False,
            meta=meta,
        )

    assert ans == "You went to bed at 2 AM."
    assert fake_llm.achat.call_count == 1
    assert "empty_answer_retried" not in meta
