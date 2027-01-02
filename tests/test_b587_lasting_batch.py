"""B587 v2: lasting facts read by a larger model in batches while the machine is idle."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from campy.brain.brainstem import lasting_batch as batch
from campy.brain.hippocampus.graph import embeddings as embeddings_mod
from campy.brain.hippocampus.graph.gateway import GraphGateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries import REGISTRY
from campy.brain.temporal_lobe.observations import lasting, work_chat
from campy.brain.temporal_lobe.observations.session_subjects import Project
from campy.brain.hippocampus.quest import compute_quest_id

VEC = [1.0] + [0.0] * 383
CFG = {"observations": {"lasting_facts_batch": True, "owl_properties": True, "shacl_gate": True}}
SAY = "we'll be using inkscape for all the posters"
FACT = "The widgetry project uses Inkscape for its posters."


@pytest.fixture(autouse=True)
def _quiet_machine(monkeypatch):
    monkeypatch.setattr(embeddings_mod, "embed", lambda text, model_name=None: VEC)
    monkeypatch.setattr(batch, "input_idle_seconds", lambda: 3600.0)
    monkeypatch.setattr(batch, "free_gb", lambda: 28.0)
    monkeypatch.setattr(batch.ollama, "_loaded_models", lambda host, timeout: [])
    unloaded = []
    monkeypatch.setattr(batch.ollama, "unload_model", lambda cfg, model, **kw: unloaded.append(model))
    return unloaded


@pytest.fixture
def db(tmp_path):
    return OxigraphClient(tmp_path / "s.db")


@pytest.fixture
def gw(db):
    return GraphGateway(db, REGISTRY)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "widgetry"
    (root / ".git").mkdir(parents=True)
    return root


class LLM:
    """Proposes `claims`, restates every one as `fact` / `kind`, and answers the scope question with `scopes` in turn."""

    def __init__(self, *claims, fact=FACT, kind="B", month="yes", scopes=("holds",) * 3, fail_on=None):
        self.claims, self.fact, self.kind, self.month = claims, fact, kind, month
        self.scopes, self.fail_on, self.prompts, self.asked = scopes, fail_on, [], 0

    def chat(self, messages, **kwargs):
        p = messages[-1]["content"]
        self.prompts.append(p)
        if self.fail_on and self.fail_on in p:
            raise TimeoutError("no answer")
        if "Which describes the user's words" in p:
            scope = self.scopes[self.asked % 3]
            self.asked += 1
            return next(x[0] for x in p.splitlines() if x[1:] == f": {work_chat.SCOPES[scope]}")
        if "A first reader noted" in p:
            return "```json\n" + json.dumps({"fact": self.fact, "kind": self.kind, "in_a_month": self.month}) + "\n```"
        return json.dumps([c for c in self.claims if c["quote"].lower() in p.lower()])


def claim(quote="using inkscape", subject="project", predicate="relates_to", obj="uses Inkscape", **kw):
    return {"quote": quote, "subject": subject, "predicate": predicate, "object_text": obj, "durability": "lasting", **kw}


async def _turn(gw, mid, text, folder, *, session="s1", speaker=None, hours_ago=2.0, role="user"):
    then = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    at = then.isoformat()
    await gw.run("capture.create_message", message_id=mid, text_raw=text, embedding=None, embedding_model="m",
                 embedding_dim=384, role=role, byte_end=len(text),
                 created_at=then if len(mid) % 2 else at)      # both forms are in real stores
    await gw.run("capture.set_message_source", message_id=mid, speaker=speaker, occurred_at=at)
    await gw.run("quests.merge_session_git_locked", sid=session, now=at)
    if folder:
        qid = compute_quest_id(str(folder), "")
        await gw.run("quests.create_main_quest", quest_id=qid, name="q", status="active", purpose="p", embedding=VEC,
                     embedding_model="m", embedding_dim=384, created_at=at, last_active_at=at,
                     git_repo_root=str(folder), purpose_embedding=VEC, routing_method="git")
        await gw.run("quests.link_session_quest", sid=session, qid=qid)
    gw._client.store.update(
        f"INSERT DATA {{ <https://campy.dev/id/Message/{mid}> <https://campy.dev/ns#SENT_IN> "
        f"<https://campy.dev/id/Session/{session}> }}")


async def _facts(gw, mid):
    return [dict(r) for r in await gw.run("observations.for_message", mid=mid)]


async def _waiting(gw):
    since = datetime.now(timezone.utc) - timedelta(days=7)
    return [r["message_id"] for r in await gw.run("session_subjects.lasting_waiting", since=since, limit=50)]


async def test_a_waiting_turn_is_read_once_and_the_model_unloaded(db, gw, repo, _quiet_machine):
    await _turn(gw, "m1", SAY, repo)
    llm = LLM(claim())
    report = await batch.run_batch(db, CFG, llm=llm)
    assert (report["stopped"], report["turns"], report["lasting"]) == ("done", 1, 1)
    (fact,) = await _facts(gw, "m1")
    assert (fact["text_raw"], fact["durability"], fact["evidence_text"]) == (FACT, "lasting", "using inkscape")
    assert _quiet_machine == ["gemma4:26b"]
    calls = len(llm.prompts)
    assert (await batch.run_batch(db, CFG, llm=llm))["stopped"] == "nothing_waiting"
    assert len(llm.prompts) == calls and _quiet_machine == ["gemma4:26b"]


async def test_it_is_off_by_default(db, gw, repo):
    from campy.brain.brainstem.config import _DEFAULT_CONFIG

    await _turn(gw, "m1", SAY, repo)
    llm = LLM(claim())
    assert (await batch.run_batch(db, _DEFAULT_CONFIG, llm=llm))["stopped"] == "off"
    assert not llm.prompts


async def test_only_recent_user_turns_of_a_project_wait(db, gw, repo):
    await _turn(gw, "new", SAY, repo)
    await _turn(gw, "older", SAY, repo, hours_ago=5)
    await _turn(gw, "ancient", SAY, repo, hours_ago=24 * 9)
    await _turn(gw, "agent", SAY, repo, role="assistant")
    await _turn(gw, "personal", SAY, None, session="s2")
    assert await _waiting(gw) == ["older", "new"]


@pytest.mark.parametrize("why, patch", [
    ("in_use", ("input_idle_seconds", lambda: 30.0)),
    ("low_memory", ("free_gb", lambda: 12.0)),
])
async def test_it_waits_for_the_machine(db, gw, repo, monkeypatch, _quiet_machine, why, patch):
    await _turn(gw, "m1", SAY, repo)
    monkeypatch.setattr(batch, *patch)
    llm = LLM(claim())
    assert (await batch.run_batch(db, CFG, llm=llm))["stopped"] == why
    assert not llm.prompts and not _quiet_machine and await _waiting(gw) == ["m1"]


@pytest.mark.parametrize("there", [["llama3.1:8b"], ["gemma4:26b"]])
async def test_it_never_joins_or_unloads_someone_elses_model(db, gw, repo, monkeypatch, _quiet_machine, there):
    await _turn(gw, "m1", SAY, repo)
    monkeypatch.setattr(batch.ollama, "_loaded_models", lambda host, timeout: there)
    assert (await batch.run_batch(db, CFG, llm=LLM(claim())))["stopped"] == "other_model_loaded"
    assert not _quiet_machine


async def test_a_new_turn_counts_as_someone_there(db, gw, repo, monkeypatch):
    monkeypatch.setattr(batch, "input_idle_seconds", lambda: None)      # not a Mac
    await _turn(gw, "m1", SAY, repo)
    await _turn(gw, "m2", "ok", repo, hours_ago=0.01)
    assert (await batch.run_batch(db, CFG, llm=LLM()))["stopped"] == "in_use"


@pytest.mark.parametrize("spec, hour, blocked", [
    ("", 3, False), ("23-7", 23, True), ("23-7", 3, True), ("23-7", 7, False), ("23-7", 22, False),
    ("9-17", 9, True), ("9-17", 17, False), ("23-24", 23, True), ("late", 12, True), ("99-7", 12, True),
])
def test_blocked_hours(spec, hour, blocked):
    assert batch.in_blocked_hours(spec, hour) is blocked


async def test_it_stops_between_turns_when_the_user_is_back(db, gw, repo, monkeypatch, _quiet_machine):
    await _turn(gw, "m1", SAY, repo, hours_ago=3)
    await _turn(gw, "m2", SAY, repo)
    away = iter([3600.0, 5.0])
    monkeypatch.setattr(batch, "input_idle_seconds", lambda: next(away))
    report = await batch.run_batch(db, CFG, llm=LLM(claim()))
    assert (report["stopped"], report["turns"]) == ("in_use", 1)
    assert await _waiting(gw) == ["m2"] and _quiet_machine == ["gemma4:26b"]


async def test_a_silent_model_leaves_the_turn_waiting(db, gw, repo, _quiet_machine):
    await _turn(gw, "m1", SAY, repo)
    report = await batch.run_batch(db, CFG, llm=LLM(claim(), fail_on="A first reader noted"))
    assert report["stopped"] == "model_failed" and await _waiting(gw) == ["m1"]
    assert _quiet_machine == ["gemma4:26b"] and not batch.is_running()


async def test_a_turn_that_breaks_does_not_block_the_queue(db, gw, repo, monkeypatch):
    await _turn(gw, "m1", SAY, repo, hours_ago=3)
    await _turn(gw, "m2", SAY, repo)
    real = lasting.read_turn

    async def read(db_, llm, mid, config, **kw):
        if mid == "m1":
            raise KeyError("boom")
        return await real(db_, llm, mid, config, **kw)

    monkeypatch.setattr(lasting, "read_turn", read)
    report = await batch.run_batch(db, CFG, llm=LLM(claim()))
    assert (report["failed"], report["turns"], report["lasting"]) == (1, 2, 1) and not await _waiting(gw)


@pytest.mark.parametrize("kw, stored", [
    (dict(scopes=("holds", "asks", "holds")), "lasting"),
    (dict(scopes=("asks", "holds", "passing")), "one_off"),
    (dict(kind="E"), "one_off"),
    (dict(month="no"), "one_off"),
    (dict(kind="I"), None),
    (dict(fact=None), None),
    (dict(fact="The widgetry project uses Scribus 2.1."), None),
])
async def test_what_the_checks_decide(db, gw, repo, kw, stored):
    await _turn(gw, "m1", SAY, repo)
    await batch.run_batch(db, CFG, llm=LLM(claim(), **kw))
    assert [f["durability"] for f in await _facts(gw, "m1")] == ([stored] if stored else [])


async def test_a_claim_not_in_the_users_words_is_dropped(db, gw, repo):
    await _turn(gw, "m1", SAY + "\n```\nwe use Neo4j\n```", repo)
    llm = LLM(claim(quote="we use Neo4j"))
    llm.chat = lambda messages, **kw: json.dumps(list(llm.claims))
    await batch.run_batch(db, CFG, llm=llm)
    assert not await _facts(gw, "m1")


async def test_a_thing_typed_without_its_capital_can_be_a_subject(db, gw, repo):
    await _turn(gw, "m1", "gemini has hooks and we should use them", repo)
    await batch.run_batch(db, CFG, llm=LLM(claim("gemini has hooks", "gemini", "has", "hooks"), fact="Gemini has hooks."))
    (fact,) = await _facts(gw, "m1")
    assert (fact["subject_text"], fact["text_raw"]) == ("gemini", "Gemini has hooks.")


@pytest.mark.parametrize("statement, own, ok", [
    ("The user trims Audio with Audacity.", "for audio clips i open audacit", True),
    ("The user saves JPEG and WEBP.", "i save jpeg and wbep", True),
    ("The widgetry project scored 48%.", "we scored well", False),
    ("The user has a MacBook.", "i have a laptop", False),
    ("Widgetry has 3 parts.", "it has 3 parts", True),
    ("Changes are PRed upstream and noted in Plan.md.", "please PR upstream then edit the plan", True),
    ("The shop is a Warner Bros store.", "some warner brothers themed store", True),
    ("The user uses Neo4j.", "we use a graph", False),
    ("The user uses Scribus.", "this one or that one", False),
])
def test_names_and_numbers_come_from_the_message(statement, own, ok):
    assert lasting.grounded(statement, own, Project("c", "widgetry")) is ok


def test_a_misspelt_project_name_is_mended():
    p = Project("c", "hippocampy")
    assert lasting.mend_project_name("The hippocampusy project uses a graph.", p) == "The hippocampy project uses a graph."
    assert lasting.mend_project_name("The user likes hippos.", p) == "The user likes hippos."


async def test_it_may_stand_for_a_thing_the_message_names(db, gw, repo):
    await _turn(gw, "m1", "the seed ledger was never for my garden, it was a mockup for school", repo)
    await batch.run_batch(db, CFG, llm=LLM(claim("it was a mockup for school", "seed ledger", "is_a", "a mockup"),
                                           fact="The seed ledger was a mockup for school."))
    (fact,) = await _facts(gw, "m1")
    assert fact["subject_text"] == "it"
    rows = await gw.run("observations.lasting_facts_about", sid=fact["subject_id"], limit=5)
    assert [r["text_raw"] for r in rows] == ["The seed ledger was a mockup for school."]


async def test_a_one_off_claim_adds_no_new_thing_to_the_graph(db, gw, repo):
    await _turn(gw, "m1", "have the haiku helpers do the work", repo)
    await batch.run_batch(db, CFG, llm=LLM(claim("haiku helpers do the work", "haiku helpers", "did", "all the work"),
                                           fact="The haiku helpers do the work.", kind="E"))
    assert not await _facts(gw, "m1")
