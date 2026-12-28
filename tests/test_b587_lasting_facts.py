"""B587: facts from work chats: the user and the project as subjects, lasting or one-off, replacement, pasted text."""

from __future__ import annotations

import json

import pytest

from campy.brain.hippocampus import observations as obs
from campy.brain.hippocampus.graph import embeddings as embeddings_mod
from campy.brain.hippocampus.graph.gateway import GraphGateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries import REGISTRY
from campy.brain.temporal_lobe.observations import durability as dur
from campy.brain.temporal_lobe.observations import entity_resolved as er
from campy.brain.temporal_lobe.observations import session_subjects as sess
from campy.brain.temporal_lobe.observations import work_chat

VEC = [1.0] + [0.0] * 383
CFG = {"observations": {"entity_resolved_capture": True, "owl_properties": True, "shacl_gate": True}}


@pytest.fixture(autouse=True)
def _mock_embed(monkeypatch):
    monkeypatch.setattr(embeddings_mod, "embed", lambda text, model_name=None: VEC)


@pytest.fixture
def db(tmp_path):
    return OxigraphClient(tmp_path / "b587.db")


@pytest.fixture
def gw(db):
    return GraphGateway(db, REGISTRY)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "widgetry"
    (root / ".git").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "widgetry"\n[project.scripts]\nwidge = "w:main"\n')
    return root


class LLM:
    """Replies with the given claims, and to the second look with the letter that kind `check` has in that prompt.
    `flip` is the number of the question that gets kind "F" instead."""

    def __init__(self, *facts, check="A", flip=None):
        self.facts, self.check, self.flip, self.prompts = list(facts), check, flip, []

    def chat(self, messages, **kwargs):
        self.prompts.append(messages[-1]["content"])
        if "pick the ONE letter" not in self.prompts[-1]:
            return json.dumps([f for f in self.facts if f["quote"].lower() in self.prompts[-1].lower()])
        asked = sum("pick the ONE letter" in p for p in self.prompts)
        kind = "F" if asked == self.flip else self.check
        if kind not in work_chat.CHECK_KINDS:
            return kind
        wording = work_chat.CHECK_KINDS[kind][1]
        line = next(x for x in self.prompts[-1].splitlines() if x[1:] == f": {wording}")
        return json.dumps({"1": line[0]})


async def _turn(gw, mid, text, *, folder=None, session="s1", speaker=None, day=1):
    stamp = f"2026-12-{day:02d}T12:00:00+00:00"
    await gw.run("capture.create_message", message_id=mid, text_raw=text, embedding=None, embedding_model="m",
                 embedding_dim=384, role="user", byte_end=len(text), created_at=stamp)
    await gw.run("capture.set_message_source", message_id=mid, speaker=speaker, occurred_at=stamp)
    await gw.run("quests.merge_session_git_locked", sid=session, now=stamp)
    gw._client.store.update(
        f"INSERT DATA {{ <https://campy.dev/id/Message/{mid}> <https://campy.dev/ns#SENT_IN> "
        f"<https://campy.dev/id/Session/{session}> }}")
    if folder:
        from campy.brain.hippocampus.quest import compute_quest_id

        qid = compute_quest_id(str(folder), "")
        if not await gw.run("quests.get_main_quest_by_id", qid=qid):
            await gw.run("quests.create_main_quest", quest_id=qid, name=str(folder), status="active", purpose="p",
                         embedding=VEC, embedding_model="m", embedding_dim=384, created_at=stamp,
                         last_active_at=stamp, git_repo_root=str(folder), purpose_embedding=VEC, routing_method="git")
        await gw.run("quests.link_session_quest", sid=session, qid=qid)


def _fact(quote, subject="user", predicate="prefers", obj="results in percent", durability="lasting", **kw):
    return {"quote": quote, "subject": subject, "predicate": predicate, "object_text": obj, "object_entity": None,
            "object_kind": None, "polarity": "asserted", "time": None, "durability": durability, "confidence": 0.9, **kw}


async def _run(db, mid, text, *facts, **kw):
    llm = LLM(*facts, check=kw.pop("check", "A"), flip=kw.pop("flip", None))
    n = await er.extract_entity_resolved_observations(db, llm, message_id=mid, speaker=kw.pop("speaker", ""),
                                                      speaker_id="", text=text, config=CFG, **kw)
    return n, llm


async def _lasting(gw, sid):
    return [r["object_text"] for r in await gw.run("observations.lasting_facts_about", sid=sid, limit=50)]


# --- subjects -----------------------------------------------------------------------

async def test_a_turn_with_no_speaker_is_the_users_own(db, gw, repo):
    text = "I prefer results in percent"
    await _turn(gw, "m1", text, folder=repo)
    n, _ = await _run(db, "m1", text, _fact(text))
    assert n == 1
    assert await _lasting(gw, sess.USER_CONCEPT_ID) == ["results in percent"]


async def test_the_user_is_found_by_question_analysis(db, gw, repo):
    text = "I prefer results in percent"
    await _turn(gw, "m1", text, folder=repo)
    await _run(db, "m1", text, _fact(text))
    rows = await gw.run("question_analysis.concept_lexicon")
    assert [(r["concept_id"], r["person_basis"]) for r in rows if r["text_raw"] == "User"] == \
        [(sess.USER_CONCEPT_ID, "strong")]


async def test_a_session_with_named_people_has_no_implicit_user(db, gw, repo):
    await _turn(gw, "m0", "Hello there everyone", folder=repo, speaker="Dana")
    text = "I prefer results in percent"
    await _turn(gw, "m1", text, folder=repo)
    n, _ = await _run(db, "m1", text, _fact(text, subject_entity="I"))
    assert n == 0
    assert not await gw.run("observations.get_concept", cid=sess.USER_CONCEPT_ID)


async def test_we_is_the_project_and_needs_no_name_in_the_quote(db, gw, repo):
    text = "we store everything in Oxigraph. After every trial there must be a write-up"
    await _turn(gw, "m1", text, folder=repo)
    n, _ = await _run(
        db, "m1", text,
        _fact("we store everything in Oxigraph", "project", "has_attribute", "graph database: Oxigraph"),
        _fact("After every trial there must be a write-up", "project", "has_attribute", "write-up after every trial"))
    assert n == 2
    pid = sess.project_concept_id(str(repo))
    assert set(await _lasting(gw, pid)) == {"graph database: Oxigraph", "write-up after every trial"}


async def test_worktrees_and_subfolders_are_the_same_project(repo, tmp_path):
    linked = tmp_path / "elsewhere" / "b1"
    linked.mkdir(parents=True)
    (linked / ".git").write_text(f"gitdir: {repo}/.git/worktrees/b1\n")
    (repo / "src").mkdir()
    for folder in (repo, repo / "src", linked, f"{repo}/.claude/worktrees/zen-1"):
        assert sess.project_root(str(folder)) == str(repo)
    from pathlib import Path
    assert sess.project_root(str(Path.home())) is None and sess.project_root("") is None


async def test_a_session_across_two_projects_has_none(db, gw, repo, tmp_path):
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    await _turn(gw, "m1", "one two three four", folder=repo)
    await _turn(gw, "m2", "one two three four", folder=other)
    assert await sess.ensure_project(gw, "m2") is None


async def test_the_command_name_is_another_name_for_the_project(db, gw, repo):
    text = "Widge must stay local first"
    await _turn(gw, "m1", text, folder=repo)
    n, llm = await _run(db, "m1", text, _fact(text, "Widge", "has_attribute", "stays local first"))
    assert n == 1 and "also called widge" in llm.prompts[0]
    assert await _lasting(gw, sess.project_concept_id(str(repo))) == ["stays local first"]


async def test_an_ungrounded_subject_is_not_stored(db, gw, repo):
    text = "the smoke test takes ages on this machine"
    await _turn(gw, "m1", text, folder=repo)
    n, _ = await _run(db, "m1", text,
                      _fact(text, "smoke test", "has_attribute", "slow"),       # a phrase, not a name
                      _fact(text, "Postgres", "has_attribute", "slow"))         # not in the turn
    assert n == 0


async def test_only_the_sessions_own_project_may_skip_the_quote(db, gw, repo):
    await _turn(gw, "m1", "always write it up", folder=repo)
    await sess.ensure_project(gw, "m1")
    await gw.run("session_subjects.ensure_concept", cid="project:other", text="Other", gist="Project",
                 stype="Project", now="2026-12-01T00:00:00+00:00")
    draft = dict(evidence_ref="m1", evidence_text="always write it up", subject_text="Other", predicate="has_attribute",
                 object_text="write-ups", extraction_method="llm", confidence=0.9)
    assert (await obs.record_observation(db, obs.ObservationDraft(**draft, subject_id="project:other"))).reason \
        == "subject_not_grounded"
    own = sess.project_concept_id(str(repo))
    assert (await obs.record_observation(db, obs.ObservationDraft(**draft, subject_id=own))).status == "created"


@pytest.mark.parametrize("name,text,expected", [
    ("Maya", "my sister Maya is visiting", True),
    ("Maya", "Maya is my sister", True),
    ("Biscuit", "we got our dog, Biscuit, last year", True),
    ("Biscuit", "my dog is named Biscuit", True),
    ("Postgres", "our database Postgres is slow", False),
    ("Maya", "Maya said it was fine", False),
])
def test_a_new_person_or_pet_must_be_introduced(name, text, expected):
    assert er.introduced_person(name, text) is expected


# --- durability ---------------------------------------------------------------------

@pytest.fixture(scope="module")
def nlp():
    return er._load_nlp({})


@pytest.mark.parametrize("proposed,text,quote,expected", [
    ("lasting", "I have white PLA and PETG", "I have white PLA and PETG", "lasting"),
    ("lasting", "run the smoke test again", "run the smoke test again", "one_off"),
    ("lasting", "ok, please push it", "push it", "one_off"),
    ("lasting", "can you fix the tracker", "fix the tracker", "one_off"),
    ("lasting", "do the second one, use smaller models", "use smaller models", "one_off"),
    ("lasting", "write it up, and it also needs a cache", "it also needs a cache", "lasting"),
    ("lasting", "small, quiet fan", "small, quiet fan", "lasting"),
    ("lasting", "why was the pump always failing", "why was the pump always failing", "unsure"),
    ("lasting", "I'm off, keep the pump running", "keep the pump running", "one_off"),
    ("lasting", "open a ticket for each of these faults", "open a ticket for each of these faults", "one_off"),
    ("lasting", "(look at the old drawings again)", "(look at the old drawings again)", "one_off"),
    ("lasting", "our goal is a quiet pump so is this test helping?", "our goal is a quiet pump", "lasting"),
    ("lasting", "our goal is a quiet pump so is this test helping?", "is this test helping?", "unsure"),
    ("lasting", "should the pump be quiet and small so it fits?", "the pump be quiet and small", "unsure"),
    ("lasting", "rule 3 - build it in passes", "build it in passes", "lasting"),
    ("lasting", "you review the drawings", "you review the drawings", "one_off"),
    ("lasting", "you should always ask before deleting", "you should always ask before deleting", "lasting"),
    ("lasting", "friendly, round handle", "friendly, round handle", "lasting"),
    ("lasting", "yes, draw it, and it will need to have two doors", "need to have two doors", "lasting"),
    ("lasting", "run the tests after every change", "run the tests after every change", "lasting"),
    ("lasting", "from now on show me percentages", "show me percentages", "lasting"),
    ("lasting", "are we using Oxigraph?", "we using Oxigraph", "unsure"),
    ("one_off", "always run the tests", "always run the tests", "one_off"),       # never raised
    ("nonsense", "I like tea", "I like tea", "unsure"),
])
def test_a_rule_may_only_lower_the_models_judgement(nlp, proposed, text, quote, expected):
    assert dur.decide(proposed, text=text, quote=quote, nlp=nlp) == expected


@pytest.mark.parametrize("claim,quote,expected", [
    ("results given in percentages", "can you give them in persentages", True),
    ("graph database: Oxigraph", "we store everything in Oxigraph", True),
    ("focused on product visualisation and camera moves", "acme/render-skills", False),
])
def test_a_claim_must_be_in_its_own_quote(claim, quote, expected):
    assert dur.supported(claim, quote) is expected


def test_a_quotation_inside_a_quotation_is_still_quoted():
    text = 'write it up: "this is the "pump first, valve later" order the report describes" because we ship in May'
    said = dur.own_words(text)
    assert "pump first" not in said and "report" not in said and "we ship in May" in said


async def test_one_off_claims_are_kept_but_not_recalled(db, gw, repo):
    text = "I prefer percent. run the smoke test"
    await _turn(gw, "m1", text, folder=repo)
    n, _ = await _run(db, "m1", text, _fact("I prefer percent"),
                      _fact("run the smoke test", predicate="plans", obj="smoke test run", durability="one_off"))
    assert n == 2
    assert await _lasting(gw, sess.USER_CONCEPT_ID) == ["results in percent"]
    got = await gw.run("thalamus.bundle_observations", query_embedding=VEC, query_text="smoke test percent",
                       concept_ids=[sess.USER_CONCEPT_ID], limit=8)
    assert [r["object_text"] for r in got] == ["results in percent"]


@pytest.mark.parametrize("check,kept", [("A", True), ("F", False), ("Z", False), ("no idea", False)])
async def test_a_lasting_claim_needs_the_second_look_to_agree(db, gw, repo, check, kept):
    text = "I prefer percent"
    await _turn(gw, "m1", text, folder=repo)
    n, llm = await _run(db, "m1", text, _fact(text), check=check)
    assert n == 1 and len(llm.prompts) == (4 if kept else 2)
    assert bool(await _lasting(gw, sess.USER_CONCEPT_ID)) is kept


async def test_a_standing_cue_needs_no_second_look(db, gw, repo):
    text = "always give me results in percent"
    await _turn(gw, "m1", text, folder=repo)
    _, llm = await _run(db, "m1", text, _fact(text), check="F")
    assert len(llm.prompts) == 1 and await _lasting(gw, sess.USER_CONCEPT_ID) == ["results in percent"]


async def test_restating_a_claim_as_lasting_raises_it_and_never_lowers(db, gw, repo):
    text = "I prefer percent"
    for mid, durability in (("m1", "one_off"), ("m2", "lasting"), ("m3", "one_off")):
        await _turn(gw, mid, text, folder=repo)
        await _run(db, mid, text, _fact(text, durability=durability))
    assert await _lasting(gw, sess.USER_CONCEPT_ID) == ["results in percent"]


async def test_a_personal_chat_is_not_judged_and_keeps_its_prompt(db, gw):
    text = "I adopted a cat yesterday"
    await _turn(gw, "m1", text)
    n, llm = await _run(db, "m1", text, {**_fact(text, predicate="did", obj="adopted a cat"), "subject_entity": "I"})
    assert n == 1 and llm.prompts[0].startswith("Extract the concrete personal facts")
    rows = await obs.observations_for_concept(db, sess.USER_CONCEPT_ID)
    assert [r.get("durability") for r in rows] == [None]


# --- replacement --------------------------------------------------------------------

async def test_a_new_value_replaces_the_old_one(db, gw, repo):
    for i, store in enumerate(("Kuzu", "Oxigraph"), 1):
        text = f"we now use {store} as the graph store"
        await _turn(gw, f"m{i}", text, folder=repo, day=i)
        await _run(db, f"m{i}", text, _fact(text, "project", "has_attribute", f"graph store: {store}"))
    assert await _lasting(gw, sess.project_concept_id(str(repo))) == ["graph store: Oxigraph"]


async def test_a_job_stated_as_a_role_is_replaced_too(db, gw, repo):
    for i, job in enumerate(("nurse", "teacher"), 1):
        text = f"I am a {job}"
        await _turn(gw, f"m{i}", text, folder=repo, day=i)
        await _run(db, f"m{i}", text, _fact(text, predicate="is_a", obj=job, object_kind="occupation"))
    assert await _lasting(gw, sess.USER_CONCEPT_ID) == ["occupation: teacher"]


# --- the user's own words -----------------------------------------------------------

def test_pasted_and_quoted_text_is_removed():
    block = "word " * 45
    for paste in (f"<pasted_content id=\"x\">\n{block}\n</pasted_content>", "```\nI like Kuzu\n```", "> I like Kuzu",
                  '"I really do like Kuzu a lot"', "me@host dir % make all", "2026-12-01T10:00:00 I like Kuzu",
                  "| I like | Kuzu |", f"###\n{block}"):
        own = dur.own_words(f"keep this part\n{paste}")
        assert own.startswith("keep this part") and "Kuzu" not in own and "word" not in own and "make" not in own, paste
    assert dur.own_words('we call it "Campy" here') == 'we call it "Campy" here'


async def test_a_message_that_is_all_paste_calls_no_model(db, gw, repo):
    text = "<pasted_content>I prefer results in percent</pasted_content>"
    await _turn(gw, "m1", text, folder=repo)
    n, llm = await _run(db, "m1", text, _fact("I prefer results in percent"))
    assert n == 0 and llm.prompts == []


async def test_a_claim_from_pasted_text_is_rejected(db, gw, repo):
    text = "what do you think of this\n> I prefer results in percent"
    await _turn(gw, "m1", text, folder=repo)
    n, _ = await _run(db, "m1", text, _fact("I prefer results in percent"))
    assert n == 0


async def test_the_second_look_must_agree_in_every_order(db, gw, repo):
    text = "The pump controller stores its schedule in Redis."
    for turn, flip in enumerate((None, 1, 2, 3), 1):
        await _turn(gw, f"m{turn}", text, folder=str(repo), session=f"s{turn}")
        _, llm = await _run(db, f"m{turn}", text, _fact(text, "project", "has_attribute", "schedule store: Redis"), flip=flip)
        assert len(llm.prompts) == 1 + (flip or 3)          # the first "no" ends the questions


async def test_a_long_message_is_read_in_pieces(db, gw, repo):
    filler = "The weather was nice and we walked around the lake for a while before lunch. " * 8
    last = "We keep the pump schedule in Redis."
    await _turn(gw, "m1", filler + last, folder=str(repo))
    n, llm = await _run(db, "m1", filler + last, _fact(last, "project", "has_attribute", "schedule store: Redis"))
    read = [p for p in llm.prompts if "pick the ONE letter" not in p]
    assert n == 1 and len(read) == len(work_chat.pieces(filler + last)) > 1


@pytest.mark.parametrize("predicate,obj,expected", [
    ("negated", "drawings: in the shared folder", ("has_attribute", "negated")),
    ("negated", "drawings: not in the shared folder", ("has_attribute", "asserted")),
    ("planned", "drawings in the shared folder", ("plans", "planned")),
])
async def test_a_polarity_written_as_the_predicate_is_put_back(db, gw, repo, predicate, obj, expected):
    text = "I don't want the drawings in the shared folder."
    await _turn(gw, "m1", text, folder=str(repo))
    await _run(db, "m1", text, _fact(text, "project", predicate, obj))
    row = dict((await gw.run("observations.for_message", mid="m1"))[0])
    assert (row["predicate"], row["polarity"]) == expected
