"""#602 / #603: where a turn came from, and whether it may be out of date.

- the rule that gives a user turn its shelf-life class (fast / medium / never);
- the graph: notify_turn's source_app / source_title land on the Session (B321
  columns plus external_title), the class on the Message, and one read brings
  them back for the turns the bundle shows;
- the bundle: the stamp names the app and conversation (flag on by default,
  a turn without them is byte-identical), and with `[freshness] hedge` on an
  old turn of a changing kind is marked "may be out of date", counted to the
  question's own date; history and fresh turns are never marked;
- the ask prompt explains a mark only when a turn in the section carries it.

Embeddings are hand-built so nothing depends on the embedding model.
"""

from __future__ import annotations

import math
from datetime import date

import pytest

from campy.brain.brainstem.config import load_config
from campy.brain.hippocampus import turn_origin as to
from campy.brain.hippocampus.graph import embeddings
from campy.brain.hippocampus.graph.gateway import GraphGateway, conversation_stamp
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries import REGISTRY
from campy.brain.temporal_lobe.observations.volatility import classify_volatility
from campy.brain.thalamus import bundle_compiler
from campy.brain.thalamus.tools import capture

DIM = 384
QUERY_EMB = [1.0] + [0.0] * (DIM - 1)
MSG = "https://campy.dev/id/Message/"


# --- the rule ------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    # fast: tools, a stack, a project's status
    ("My main coding agent right now is Cursor's agent mode.", "fast"),
    ("Campy stores its knowledge graph in Kuzu DB.", "fast"),
    ("The billing migration project is in its pilot phase.", "fast"),
    ("We switched to Postgres 16 as our database last month.", "fast"),
    ("My current sprint ends on December 19.", "fast"),
    # medium: roles, managers, plans, ongoing activities, possessions
    ("I just started as product lead for the internal search team.", "medium"),
    ("My manager is Dana Whitfield.", "medium"),
    ("We're planning to move to Boise next summer.", "medium"),
    ("I'm training for a 100-mile gravel bike race.", "medium"),
    ("I drive a 2017 Subaru Outback.", "medium"),
    ("I work at a small design studio downtown.", "medium"),
    # never: history
    ("My daughter Ellie was born on April 3, 2015.", "never"),
    ("I graduated from Utah State in 2004.", "never"),
    ("We spent our 2024 anniversary trip in Lisbon.", "never"),
    ("My first job out of college was at a print shop in Logan.", "never"),
    ("We got married on June 21, 2008.", "never"),
    # no rule: nothing is ever hedged
    ("Use seed 4417 for every ARC replay from now on.", None),
    ("I love hiking.", None),
    ("", None),
    (None, None),
])
def test_the_rule_gives_each_kind_of_turn_its_class(text, expected):
    assert classify_volatility(text) == expected


@pytest.mark.parametrize("text", [
    "I earned my PMP certification in 2022.",
    "I got my real estate license in 2019.",
])
def test_credentials_lapse_so_they_are_not_history(text):
    assert classify_volatility(text) == "medium"


def test_a_turn_with_several_facts_takes_the_most_volatile_class():
    assert classify_volatility("I was born in Boise, and my manager is Dana.") == "medium"
    assert classify_volatility("I graduated in 2004; right now I use Neovim as my editor.") == "fast"


# --- shelf life and the question's date -----------------------------------------------------

HEDGE = {"freshness": {"hedge": True, "fast_days": 60, "medium_days": 180}}


def test_as_of_is_the_questions_own_date_else_today():
    assert to.as_of_date("(Current date: 2026-12-11) What's my role?") == date(2026, 12, 11)
    assert to.as_of_date("(current date:2023-05-30) hi") == date(2023, 5, 30)
    assert isinstance(to.as_of_date("What's my role?"), date)


@pytest.mark.parametrize("volatility, said, stale", [
    ("medium", "2026-02-10T18:00:00-07:00", 304),     # role, 304 days: marked
    ("medium", "2026-06-25T20:00:00-06:00", None),    # 169 days < 180: not marked
    ("fast", "2026-09-20T16:30:00-06:00", 82),        # a tool, 82 days > 60: marked
    ("fast", "2026-12-01T09:15:00-07:00", None),      # 10 days: not marked
    ("never", "2026-02-02T09:00:00-07:00", None),     # history is never marked
    (None, "2025-01-01T00:00:00Z", None),             # unclassified is never marked
])
def test_stale_days_by_class(volatility, said, stale):
    origin = {"volatility": volatility, "occurred_at": said}
    assert to.stale_days(origin, HEDGE, date(2026, 12, 11)) == stale


def test_hedge_off_marks_nothing_and_created_at_is_the_fallback():
    old = {"volatility": "medium", "occurred_at": None, "created_at": "2025-01-01T00:00:00+00:00"}
    assert to.stale_days(old, {}, date(2026, 12, 11)) is None
    assert to.stale_days(old, HEDGE, date(2026, 12, 11)) == 709
    assert to.shelf_life_days({"freshness": {"medium_days": 0}}, "medium") is None   # 0 = never stale


def test_origin_note_words():
    o = {"app": "claude_code", "title": "hippocampy capture filter", "volatility": "fast",
         "occurred_at": "2026-05-28T15:10:00-06:00"}
    assert to.origin_note(o, {}, date(2026, 12, 11)) == ('via claude_code, "hippocampy capture filter"', None)
    assert to.origin_note(o, HEDGE, date(2026, 12, 11)) == (
        'via claude_code, "hippocampy capture filter" · may be out of date: said 197 days ago', 197)
    assert to.origin_note({**o, "title": None}, {}, date(2026, 12, 11))[0] == "via claude_code"
    assert to.origin_note({**o, "app": None}, {}, date(2026, 12, 11))[0] == 'in "hippocampy capture filter"'
    off = {"provenance": {"source_stamp": False}}
    assert to.origin_note(o, off, date(2026, 12, 11)) == ("", None)


def test_the_stamp_is_unchanged_without_a_note():
    assert conversation_stamp("user", "2026-05-28T15:10:00") == "[user, 2026-05-28 15:10] "
    assert conversation_stamp("user", "2026-05-28T15:10:00", "") == "[user, 2026-05-28 15:10] "
    assert conversation_stamp("user", "2026-05-28T15:10:00", "via codex") == "[user, 2026-05-28 15:10 · via codex] "
    assert conversation_stamp(None, None, "via codex") == "[user · via codex] "


# --- the graph -----------------------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    return OxigraphClient(tmp_path / "test_602_603.db")


@pytest.fixture
def gw(db):
    return GraphGateway(db, REGISTRY)


def _emb(n: int, cos: float) -> list[float]:
    v = [0.0] * DIM
    v[0], v[n] = cos, math.sqrt(1.0 - cos * cos)
    return v


async def _session(gw, sid, app=None, title=None, conv=None):
    await gw.run("quests.merge_session_git_locked", sid=sid, now="2026-01-01T00:00:00+00:00")
    if app or title or conv:
        await gw.run("app_continuity.set_session_external_ids", session_id=sid, external_app_id=app,
                     external_session_id=conv, external_title=title)


async def _add(gw, n, text, *, sid=None, occurred=None, role="user", cos=0.6, classify=True):
    await gw.run("capture.create_message", message_id=f"m{n}", text_raw=text, embedding=_emb(n, cos),
                 embedding_model="m", embedding_dim=DIM, role=role, byte_end=len(text),
                 created_at="2026-12-10T10:00:00+00:00")
    if occurred:
        await gw.run("capture.set_message_source", message_id=f"m{n}", speaker=None, occurred_at=occurred)
    if sid:
        await gw.run("capture.link_message_sent_in_session", session_id=sid, message_id=f"m{n}")
    if classify and role == "user":
        await to.write_volatility(gw, f"m{n}", text)


def _count(db, pred):
    rows = db._execute_and_collect(f"SELECT (COUNT(*) AS ?n) WHERE {{ ?s {pred} ?o }}")
    return int(rows[0]["n"])


@pytest.mark.asyncio
async def test_origin_read_walks_sent_in_to_the_session(gw, db):
    await _session(gw, "s1", app="codex", title="arc-agi solver refactor", conv="thread-42")
    await _add(gw, 1, "Use seed 4417 for every ARC replay from now on.", sid="s1",
               occurred="2026-11-24T09:40:00-07:00")
    await _add(gw, 2, "My manager is Dana Whitfield.")                      # no session at all
    got = await to.load_origins(gw, [MSG + "m1", MSG + "m2", MSG + "nope"])
    assert got[MSG + "m1"]["app"] == "codex"
    assert got[MSG + "m1"]["title"] == "arc-agi solver refactor"
    assert got[MSG + "m1"]["conversation_id"] == "thread-42"
    assert got[MSG + "m1"]["volatility"] is None
    assert str(got[MSG + "m1"]["occurred_at"]).startswith("2026-11-24")
    assert got[MSG + "m2"]["app"] is None and got[MSG + "m2"]["volatility"] == "medium"
    assert MSG + "nope" not in got


@pytest.mark.asyncio
async def test_a_later_turn_never_overwrites_the_sessions_app_or_title(gw, db):
    await _session(gw, "s1", app="slack", title="#side-quests")
    await gw.run("app_continuity.set_session_external_ids", session_id="s1", external_app_id="gmail",
                 external_session_id=None, external_title="Re: something else")
    await gw.run("app_continuity.set_session_external_ids", session_id="s1", external_app_id=None,
                 external_session_id="C123")                            # title not passed at all
    rows = db._execute_and_collect(
        "SELECT ?a ?t ?c WHERE { ?s <https://campy.dev/ns#session_id> \"s1\" ; "
        "<https://campy.dev/ns#external_app_id> ?a ; <https://campy.dev/ns#external_title> ?t ; "
        "<https://campy.dev/ns#external_session_id> ?c }")
    assert [(r["a"], r["t"], r["c"]) for r in rows] == [("slack", "#side-quests", "C123")]


@pytest.mark.asyncio
async def test_volatility_write_replaces_in_place_and_backfill_is_user_only_and_idempotent(gw, db):
    await _add(gw, 1, "My manager is Dana Whitfield.", classify=False)
    await _add(gw, 2, "You drive a Subaru.", role="assistant", classify=False)
    await _add(gw, 3, "I love hiking.", classify=False)
    await _add(gw, 4, "I was born in Pocatello.", classify=False)
    s1 = await to.backfill_volatility(db)
    assert s1 == {"turns": 3, "classified": 2}
    assert _count(db, "<https://campy.dev/ns#volatility>") == 2
    s2 = await to.backfill_volatility(db)
    assert s2 == {"turns": 1, "classified": 0}                             # only the unclassified turn is left
    await gw.run("capture.set_message_volatility", message_id="m1", volatility="fast")
    assert _count(db, "<https://campy.dev/ns#volatility>") == 2           # replaced, not added


# --- the bundle ----------------------------------------------------------------------------

@pytest.fixture
def q_embed(monkeypatch):
    monkeypatch.setattr(embeddings, "embed", lambda text, model_name=None: QUERY_EMB)


async def _conv(db, cfg, q="(Current date: 2026-12-11) Which app did I say these in?"):
    sec = await bundle_compiler._stage_conversation(db, q, cfg)
    return sec


@pytest.mark.asyncio
async def test_the_stamp_names_the_app_and_title(gw, db, q_embed):
    await _session(gw, "s1", app="claude_code", title="hippocampy capture filter")
    await _add(gw, 1, "Let's cap the neighbour window at two turns on each side.", sid="s1",
               occurred="2026-11-20T14:05:00-07:00")
    sec = await _conv(db, {})
    assert [c["text"] for c in sec.content] == [
        ('[user, 2026-11-20 14:05 · via claude_code, "hippocampy capture filter"] '
        "Let's cap the neighbour window at two turns on each side.")]
    assert sec.content[0]["origin"]["app"] == "claude_code"
    assert "stale_days" not in sec.content[0]


@pytest.mark.asyncio
async def test_a_turn_without_a_source_and_the_flag_off_are_unchanged(gw, db, q_embed):
    await _session(gw, "s1")
    await _add(gw, 1, "Let's cap the neighbour window at two turns on each side.", sid="s1",
               occurred="2026-11-20T14:05:00-07:00")
    plain = "[user, 2026-11-20 14:05] Let's cap the neighbour window at two turns on each side."
    sec = await _conv(db, {})
    assert [c["text"] for c in sec.content] == [plain]
    assert "origin" not in sec.content[0]
    await gw.run("app_continuity.set_session_external_ids", session_id="s1", external_app_id="codex",
                 external_session_id=None, external_title=None)
    sec = await _conv(db, {"provenance": {"source_stamp": False}})
    assert [c["text"] for c in sec.content] == [plain]


@pytest.mark.asyncio
async def test_hedge_marks_old_changing_facts_only(gw, db, q_embed):
    await _add(gw, 1, "I just started as product lead for the internal search team.",
               occurred="2026-02-10T18:00:00-07:00")                     # medium, 304 days
    await _add(gw, 2, "I graduated from Utah State in 2004.", occurred="2026-02-14T10:15:00-07:00")  # never
    await _add(gw, 3, "My current sprint ends on December 19.", occurred="2026-12-01T09:15:00-07:00")  # fast, 10d
    off = {t[:60]: t for t in (c["text"] for c in (await _conv(db, {})).content)}
    assert not any("may be out of date" in t for t in off.values())
    sec = await _conv(db, HEDGE)
    texts = {c["text"].split("] ", 1)[1]: c for c in sec.content}
    role = texts["I just started as product lead for the internal search team."]
    assert role["text"].startswith("[user, 2026-02-10 18:00 · may be out of date: said 304 days ago] ")
    assert role["stale_days"] == 304
    assert "may be out of date" not in texts["I graduated from Utah State in 2004."]["text"]
    assert "may be out of date" not in texts["My current sprint ends on December 19."]["text"]


@pytest.mark.asyncio
async def test_ages_count_to_the_questions_date(gw, db, q_embed):
    await _add(gw, 1, "My manager is Dana Whitfield.", occurred="2026-03-03T12:10:00-07:00")
    early = await _conv(db, HEDGE, q="(Current date: 2026-04-01) Who is my manager?")
    late = await _conv(db, HEDGE, q="(Current date: 2026-12-11) Who is my manager?")
    assert "may be out of date" not in early.content[0]["text"]
    assert "said 283 days ago" in late.content[0]["text"]


def test_ask_prompt_explains_a_mark_only_when_one_is_shown():
    from campy.brain.thalamus import ask
    from campy.brain.thalamus.bundle_compiler import BundleSection, ContextBundle

    def prompt(items):
        sec = BundleSection(section_type="conversation", content=items, token_estimate=5, source_node_ids=["x"])
        bundle = ContextBundle(query="q", sections=[sec], total_token_estimate=5, token_budget=100, truncated=False)
        return ask._bundle_to_prompt(bundle, "q", {})

    plain = prompt([{"text": "[user, 2026-05-28] hi"}])
    assert to.SOURCE_STAMP_SUFFIX not in plain and to.STALE_SUFFIX not in plain
    sourced = prompt([{"text": "[user, 2026-05-28 · via codex] hi", "origin": {"app": "codex"}}])
    assert to.SOURCE_STAMP_SUFFIX in sourced and to.STALE_SUFFIX not in sourced
    stale = prompt([{"text": "[user, 2026-05-28 · may be out of date: said 197 days ago] hi", "stale_days": 197}])
    assert to.STALE_SUFFIX in stale and to.SOURCE_STAMP_SUFFIX not in stale


# --- notify_turn and its schema --------------------------------------------------------------

class _Recorder:
    def __init__(self):
        self.calls = []

    async def run(self, name, **params):
        self.calls.append((name, params))
        return []

    def run_sync(self, name, **params):
        return []


class _Queue:
    async def put(self, item):
        pass


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(capture, "_gateway", lambda db: rec)
    monkeypatch.setattr(capture.emb, "embed", lambda text, model_name=None: list(QUERY_EMB))
    monkeypatch.setattr(capture, "get_loop_queue", lambda: _Queue())

    async def _route(*a, **k):
        class R:
            quest_id = ""
        return R()

    import campy.brain.hippocampus.hippocampus as hip
    monkeypatch.setattr(hip, "route_session", _route)
    return rec


@pytest.mark.asyncio
async def test_notify_turn_puts_source_fields_on_the_session_and_classifies_the_turn(recorder):
    await capture.notify_turn({"role": "user", "content": "My manager is Dana Whitfield.", "session_id": "s1",
                               "source_app": " slack ", "source_title": "#side-quests",
                               "source_session_id": "C123"}, None, {})
    ext = [p for n, p in recorder.calls if n == "app_continuity.set_session_external_ids"]
    assert ext == [{"session_id": "s1", "external_app_id": "slack", "external_session_id": "C123",
                    "external_title": "#side-quests"}]
    vol = [p for n, p in recorder.calls if n == "capture.set_message_volatility"]
    assert len(vol) == 1 and vol[0]["volatility"] == "medium"


@pytest.mark.asyncio
async def test_explicit_external_ids_win_and_assistant_turns_get_no_class(recorder):
    await capture.notify_turn({"role": "assistant", "content": "Noted: your manager is Dana.", "session_id": "s1",
                               "external_app_id": "VG_app", "source_app": "slack"}, None, {})
    ext = [p for n, p in recorder.calls if n == "app_continuity.set_session_external_ids"]
    assert ext[0]["external_app_id"] == "VG_app"
    assert not [n for n, _ in recorder.calls if n == "capture.set_message_volatility"]


@pytest.mark.asyncio
async def test_notify_turn_without_source_fields_writes_no_session_ids(recorder):
    await capture.notify_turn({"role": "user", "content": "I love hiking.", "session_id": "s1"}, None, {})
    assert not [n for n, _ in recorder.calls if n == "app_continuity.set_session_external_ids"]
    assert not [n for n, _ in recorder.calls if n == "capture.set_message_volatility"]


def test_notify_turn_advertises_the_source_fields():
    from campy.brain.thalamus.tool_schemas import TOOLS
    props = next(t for t in TOOLS if t["name"] == "notify_turn")["inputSchema"]["properties"]
    assert {"source_app", "source_title", "source_session_id"} <= set(props)


def test_flags_default_and_env_switches(monkeypatch):
    for k in ("CAMPY_SOURCE_STAMP", "CAMPY_FRESHNESS_HEDGE", "CAMPY_FRESHNESS_FAST_DAYS"):
        monkeypatch.delenv(k, raising=False)
    cfg = load_config()
    assert to.source_stamp_enabled(cfg) is True
    assert to.freshness_hedge_enabled(cfg) is False
    assert to.shelf_life_days(cfg, "fast") == 60 and to.shelf_life_days(cfg, "medium") == 180
    monkeypatch.setenv("CAMPY_SOURCE_STAMP", "0")
    monkeypatch.setenv("CAMPY_FRESHNESS_HEDGE", "1")
    monkeypatch.setenv("CAMPY_FRESHNESS_FAST_DAYS", "45")
    cfg = load_config()
    assert to.source_stamp_enabled(cfg) is False
    assert to.freshness_hedge_enabled(cfg) is True
    assert to.shelf_life_days(cfg, "fast") == 45
