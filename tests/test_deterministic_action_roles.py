"""Unit tests for deterministic HAS_ACTION enrichment and graph_facts_action_roles."""
from __future__ import annotations

from types import SimpleNamespace
import pytest

from campy.brain.brainstem.config import _DEFAULT_CONFIG, apply_env_overrides
from campy.brain.hippocampus.graph.gateway import GraphGateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries import REGISTRY
from campy.brain.temporal_lobe.observations import action_roles as ar
from campy.brain.thalamus import graph_facts as gf
from tests.test_query_hits import build


class _FakeTok:
    def __init__(self, lemma: str, pos: str):
        self.lemma_ = lemma
        self.pos_ = pos


class _FakeNLP:
    def __call__(self, text: str):
        words = [w.strip(".,!?").lower() for w in text.split()]
        out = []
        for w in words:
            if w in ("adopted", "adopt"):
                out.append(_FakeTok("adopt", "VERB"))
            elif w in ("bought", "buy"):
                out.append(_FakeTok("buy", "VERB"))
            elif w in ("took", "take"):
                out.append(_FakeTok("take", "VERB"))
            else:
                out.append(_FakeTok(w, "NOUN"))
        return out


class _FakeSyn:
    def __init__(self, name: str, hyps=()):
        self._name = name
        self._hyps = hyps

    def name(self) -> str:
        return self._name

    def lemma_names(self) -> list[str]:
        return [self._name.split(".")[0]]

    def hypernyms(self):
        return list(self._hyps)


class _FakeWN:
    def synsets(self, word: str, pos: str = "v"):
        if word == "adopt":
            return [_FakeSyn("adopt.v.01", [_FakeSyn("acquire.v.01")])]
        if word == "buy":
            return [_FakeSyn("buy.v.01", [_FakeSyn("acquire.v.01")])]
        return []


@pytest.fixture
def db(tmp_path):
    return OxigraphClient(tmp_path / "action_roles.db")


@pytest.fixture
def gw(db):
    return GraphGateway(db, REGISTRY)


def test_flags_default_off_and_env_overrides():
    assert _DEFAULT_CONFIG["observations"]["deterministic_action_roles"] is False
    assert _DEFAULT_CONFIG["retrieval"]["graph_facts_action_roles"] is False
    assert not ar.deterministic_action_roles_enabled(_DEFAULT_CONFIG)
    assert not gf.graph_facts_action_roles_enabled(_DEFAULT_CONFIG)
    cfg = apply_env_overrides(
        {"observations": {}, "retrieval": {}},
        environ={"CAMPY_DETERMINISTIC_ACTION_ROLES": "1", "CAMPY_GRAPH_FACTS_ACTION_ROLES": "1"},
    )
    assert ar.deterministic_action_roles_enabled(cfg)
    assert gf.graph_facts_action_roles_enabled(cfg)


async def test_sweep_action_roles_idempotent_and_graph_facts_reads_it(db, gw, monkeypatch):
    monkeypatch.setattr(ar.wn_mod, "_wn", lambda: _FakeWN())
    await build(db, gw)
    fake_nlp = _FakeNLP()

    # Flag OFF -> no-op
    s_off = await ar.sweep_action_roles(db, config=_DEFAULT_CONFIG, nlp=fake_nlp)
    assert s_off.actions_linked == 0

    # Flag ON -> links HAS_ACTION deterministically on unlinked observations
    cfg_obs = {"observations": {"deterministic_action_roles": True}}
    s1 = await ar.sweep_action_roles(db, config=cfg_obs, nlp=fake_nlp)
    assert s1.actions_linked >= 3
    # Second run is idempotent (0 new links)
    s2 = await ar.sweep_action_roles(db, config=cfg_obs, nlp=fake_nlp)
    assert s2.actions_linked == 0

    # Question names only the action ("adopt"), no object Concept -> None when flag off, populated when flag on
    q = "When did Nora adopt?"
    analysis = SimpleNamespace(shape="when")
    assert await gf.build_graph_facts_section(db, q, {"retrieval": {"graph_facts": True}}, analysis=analysis) is None
    sec = await gf.build_graph_facts_section(
        db,
        q,
        {"retrieval": {"graph_facts": True, "graph_facts_action_roles": True}},
        analysis=analysis,
    )
    assert sec is not None
    text = sec.content[0]["text"]
    assert "[computed: dated" in text and "Biscuit" in text and "Mochi" in text
