"""
tests/test_handoff_bus_phase1.py — Handoff Bus Phase 1 acceptance tests.

The 17 tests of docs/superpowers/specs/2026-12-09-deterministic-agent-handoff-design.md
§9.1, numbered as in the spec, plus a few wiring checks. In-memory Oxigraph,
a fake git and a fake clock; no real CLI, no repository, no network.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta

import pytest

from campy.brain.auth import READ_ONLY_METHODS, Principal
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient, mint_uri
from campy.brain.thalamus.handoff_brief import UNVERIFIED, build_dispatch_brief
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from campy.brain.thalamus.tools import TOOL_HANDLERS
from campy.brain.thalamus.working_memory import get_loaded_node_ids, track_loaded

ROOT = "/repo/hippocampy"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


class FakeGit:
    """One repository, one branch at a time; heads move when a test says so."""

    def __init__(self) -> None:
        self.branch = "main"
        self.heads = {"main": SHA_A}
        self.known = {SHA_A}

    def move(self, sha: str, branch: str = "main") -> None:
        self.heads[branch] = sha
        self.known.add(sha)

    def rev_parse(self, cwd: str, ref: str) -> str | None:
        if ref == "HEAD":
            return self.heads.get(self.branch)
        if ref in self.heads:
            return self.heads[ref]
        hits = [sha for sha in self.known if sha.startswith(ref)]
        return hits[0] if len(ref) >= 7 and len(hits) == 1 else None

    def current_branch(self, cwd: str) -> str | None:
        return self.branch


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def tick(self, **kw) -> None:
        self.now += timedelta(**kw)


@pytest.fixture()
def db():
    client = OxigraphClient()
    client.write_node("MainQuest", {"quest_id": "q1", "name": "campy", "status": "active",
                                    "git_repo_root": ROOT})
    client.write_node("Plan", {"plan_id": "p1", "goal": "Ship the Handoff Bus", "status": "active"})
    client.write_edge("TARGETS", mint_uri("Plan", "p1"), mint_uri("MainQuest", "q1"))
    yield client
    client.close()


@pytest.fixture()
def git():
    return FakeGit()


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
async def bus(db, git, clock):
    b = HandoffBus(db, git=git, clock=clock)
    await b.set_profile(agent_id="agent:cord", runtime="claude", cwd=ROOT, max_rounds=10)
    await b.set_profile(agent_id="agent:rev", runtime="codex", cwd=f"{ROOT}/review", max_rounds=10)
    return b


@pytest.fixture()
def tools(bus, monkeypatch):
    """The MCP handlers, routed to this test's bus (fake git and clock)."""
    # Patch the globals the registered handlers actually use, not a dotted
    # path: other tests reload campy.brain.thalamus.tools, which can leave
    # the package without the attribute or with a second module copy.
    monkeypatch.setitem(inspect.unwrap(TOOL_HANDLERS["handoff_to"]).__globals__, "_bus",
                        lambda db, config: bus)
    return TOOL_HANDLERS


def _send(**overrides) -> dict:
    params = {"to_agent": "agent:rev", "from_agent": "agent:cord", "plan_id": "p1",
              "summary": "Please review the schema change", "expected_action": "review",
              "artifact_refs": [{"path": "campy/brain/hippocampus/schema.py", "ref": "main"}]}
    params.update(overrides)
    return params


def _done(handoff_id: str, token: str, **overrides) -> dict:
    params = {"handoff_id": handoff_id, "lease_token": token, "outcome": "changes_requested",
              "summary": "Rename the rel", "reviewed_commit": SHA_A, "next_agent": "agent:cord"}
    params.update(overrides)
    return params


async def _count(db, sparql: str) -> int:
    rows = db.execute("PREFIX campy: <https://campy.dev/ns#>\n" + sparql)
    return int(next(iter(rows))[0].value)


# 1 -------------------------------------------------------------------------
async def test_01_cas_claim_1000_concurrent(bus, db):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    results = await asyncio.gather(*(bus.claim(hid, runtime="codex", session_id="thr-1")
                                     for _ in range(1000)))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert (await bus.get_handoff(hid))["status"] == "DISPATCHED"
    assert await _count(db, "SELECT (COUNT(?a) AS ?n) WHERE { ?a a campy:HandoffAttempt }") == 1


# 2 -------------------------------------------------------------------------
async def test_02_idempotent_create_and_conflict(bus, db):
    first = await bus.handoff_to(_send(idempotency_key="k-1"))
    again = await bus.handoff_to(_send(idempotency_key="k-1"))
    assert again["handoff_id"] == first["handoff_id"] and again["deduplicated"] is True
    assert await _count(db, "SELECT (COUNT(?h) AS ?n) WHERE { ?h a campy:Handoff }") == 1
    with pytest.raises(HandoffBusError) as err:
        await bus.handoff_to(_send(idempotency_key="k-1", summary="Something else"))
    assert err.value.code == "idempotency_conflict"
    # without a key, the content hash dedupes the same request too
    plain = await bus.handoff_to(_send(summary="Second request"))
    assert (await bus.handoff_to(_send(summary="Second request")))["handoff_id"] == plain["handoff_id"]


# 3 -------------------------------------------------------------------------
async def test_03_idempotent_complete(bus, db):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    claim = await bus.claim(hid, runtime="codex", session_id="thr-1")
    one = await bus.complete_handoff(_done(hid, claim.lease_token))
    two = await bus.complete_handoff(_done(hid, claim.lease_token))
    assert one["status"] == "COMPLETED" and one["repeated"] is False
    assert two["repeated"] is True and two["follow_up_handoff_id"] == one["follow_up_handoff_id"]
    assert await _count(db, "SELECT (COUNT(?h) AS ?n) WHERE { ?h a campy:Handoff }") == 2
    with pytest.raises(HandoffBusError) as err:
        await bus.complete_handoff(_done(hid, claim.lease_token, summary="A different verdict"))
    assert err.value.code == "already_completed"
    # concurrent duplicates also produce exactly one follow-up
    hid2 = (await bus.handoff_to(_send(summary="Another review")))["handoff_id"]
    c2 = await bus.claim(hid2, runtime="codex", session_id="thr-2")
    outs = await asyncio.gather(*(bus.complete_handoff(_done(hid2, c2.lease_token, summary="ok"))
                                  for _ in range(20)))
    assert len({o["follow_up_handoff_id"] for o in outs}) == 1
    assert sum(1 for o in outs if not o["repeated"]) == 1
    assert await _count(db, "SELECT (COUNT(?h) AS ?n) WHERE { ?h a campy:Handoff }") == 4


# 4 -------------------------------------------------------------------------
async def test_04_fencing_superseded_token(bus):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    first = await bus.claim(hid, runtime="codex", session_id="thr-1")
    await bus.end_attempt(first.lease_token, attempt_status="killed", handoff_status="PENDING")
    second = await bus.claim(hid, runtime="codex", session_id="thr-1")
    assert second is not None and second.attempt_no == 2
    with pytest.raises(HandoffBusError) as err:
        await bus.complete_handoff(_done(hid, first.lease_token))
    assert err.value.code == "stale_attempt"
    with pytest.raises(HandoffBusError):
        await bus.renew_lease(first.lease_token)
    state = await bus.status(handoff_id=hid)
    assert state["handoff"]["status"] == "DISPATCHED"
    assert state["handoff"].get("follow_up_handoff_id") is None
    assert [a["attempt_status"] for a in state["attempts"]] == ["killed", "running"]
    assert all("lease_token" not in a for a in state["attempts"])
    await bus.renew_lease(second.lease_token)  # the current token still works


# 5 -------------------------------------------------------------------------
async def test_05_round_budget_per_plan_without_reply_to(bus):
    await bus.set_profile(agent_id="agent:rev", runtime="codex", cwd=f"{ROOT}/review")  # default 3
    statuses = []
    for n in range(4):
        out = await bus.handoff_to(_send(summary=f"request {n}"))
        statuses.append((out["status"], out["round_num"], out["needs_human_reason"]))
    assert statuses[:3] == [("PENDING", 1, None), ("PENDING", 2, None), ("PENDING", 3, None)]
    assert statuses[3] == ("NEEDS_HUMAN", 4, "round_budget_spent")
    # the follow-up path counts the same rounds: no follow-up past the limit
    pending = (await bus.status(plan_id="p1"))["handoffs"][0]["handoff_id"]
    claim = await bus.claim(pending, runtime="codex", session_id="thr-1")
    out = await bus.complete_handoff(_done(pending, claim.lease_token))
    assert out["status"] == "NEEDS_HUMAN" and out["needs_human_reason"] == "round_budget_spent"
    assert out["follow_up_handoff_id"] is None
    # the human checkpoint resets the count
    blocked = next(h for h in (await bus.status(plan_id="p1"))["handoffs"]
                   if h["status"] == "NEEDS_HUMAN" and h["round_num"] == 4)
    bus.clock.tick(seconds=1)
    assert (await bus.human_retry(blocked["handoff_id"], reset_rounds=True))["status"] == "PENDING"
    bus.clock.tick(seconds=1)
    assert (await bus.handoff_to(_send(summary="after reset")))["round_num"] == 1


# 6 -------------------------------------------------------------------------
async def test_06_dispatched_agent_must_use_complete_handoff(bus, tools):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    claim = await bus.claim(hid, runtime="codex", session_id="thr-1")
    out = await tools["handoff_to"](
        params=_send(to_agent="agent:cord", from_agent="agent:rev", lease_token=claim.lease_token),
        db=bus.db, config={})
    assert out["error"]["code"] == "use_complete_handoff"
    await bus.end_attempt(claim.lease_token, attempt_status="failed_transient", handoff_status="PENDING")
    with pytest.raises(HandoffBusError) as err:
        await bus.handoff_to(_send(lease_token=claim.lease_token))
    assert err.value.code == "stale_attempt"


# 7 -------------------------------------------------------------------------
async def test_07_unverified_sender(bus):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    row = await bus.get_handoff(hid)
    assert row["identity_verified"] is False and row["origin_kind"] == "human_session"
    cli = Principal(subject_id="dj", tenant_id="local", workspace_id="local", scopes=frozenset(),
                    client="cli", session_id="term-7", derived_from="local-single-user")
    hid2 = (await bus.handoff_to(_send(summary="from the terminal"), principal=cli))["handoff_id"]
    row2 = await bus.get_handoff(hid2)
    assert row2["identity_verified"] is False and row2["origin_kind"] == "cli"
    assert row2["evidence_ref"] == "session:cli:term-7"


# 8 -------------------------------------------------------------------------
async def test_08_profile_security(bus, tools):
    before = await bus.get_profile("agent:rev")
    for field, value in (("cwd", "/"), ("permission_mode", "bypassPermissions"), ("max_rounds", 99)):
        out = await tools["register_agent"](
            params={"agent_id": "agent:rev", "role_summary": "reviewer", field: value},
            db=bus.db, config={})
        assert out["error"]["code"] == "human_only_field"
    assert await bus.get_profile("agent:rev") == before
    ok = await tools["register_agent"](
        params={"agent_id": "agent:rev", "role_summary": "Reviews schema changes",
                "session_id": "thr-9", "app": "codex-desktop"}, db=bus.db, config={})
    assert ok["profile"]["role_summary"] == "Reviews schema changes"
    assert ok["profile"]["cwd"] == before["cwd"] and ok["profile"]["max_rounds"] == before["max_rounds"]
    assert (await bus.session_binding("agent:rev", "p1"))["session_id"] == "thr-9"
    unknown = await tools["register_agent"](params={"agent_id": "agent:nobody"},
                                                    db=bus.db, config={})
    assert unknown["error"]["code"] == "profile_not_found"
    for bad in ("/etc", f"{ROOT}/../elsewhere", "/repo/hippocampy-evil"):
        with pytest.raises(HandoffBusError) as err:
            await bus.set_profile(agent_id="agent:rev", runtime="codex", cwd=bad)
        assert err.value.code == "cwd_not_allowed"
    assert (await bus.get_profile("agent:rev"))["cwd"] == before["cwd"]


# 9 -------------------------------------------------------------------------
async def test_09_single_flight_per_session(bus):
    h1 = (await bus.handoff_to(_send(summary="first")))["handoff_id"]
    bus.clock.tick(seconds=1)
    h2 = (await bus.handoff_to(_send(summary="second")))["handoff_id"]
    await bus.bind_session(agent_id="agent:rev", plan_id="p1", session_id="thr-1", app="codex-desktop",
                           runtime="codex")
    queue = await bus.gw.run("handoff_bus.list_dispatchable", {"now": bus.clock()})
    assert [r["handoff_id"] for r in queue] == [h1, h2]
    c1 = await bus.claim(h1, runtime="codex", session_id="thr-1")
    assert await bus.claim(h2, runtime="codex", session_id="thr-1") is None
    assert (await bus.get_handoff(h2))["status"] == "PENDING"
    assert await bus.gw.run("handoff_bus.list_dispatchable", {"now": bus.clock()}) == []  # its session is busy
    await bus.complete_handoff(_done(h1, c1.lease_token, next_agent=None, outcome="done",
                                     reviewed_commit=None))
    assert await bus.claim(h2, runtime="codex", session_id="thr-1") is not None
    # fresh sessions never block each other
    h3 = (await bus.handoff_to(_send(summary="third")))["handoff_id"]
    h4 = (await bus.handoff_to(_send(summary="fourth")))["handoff_id"]
    assert await bus.claim(h3, runtime="codex") is not None
    assert await bus.claim(h4, runtime="codex") is not None


# 10 ------------------------------------------------------------------------
async def test_10_provenance_populated_by_daemon(bus, tools):
    forged = {"source": "agent:mallory", "source_version": "forged", "observed_at": "1999-01-01",
              "evidence_ref": "forged", "content_hash": "forged", "authority": "asserted",
              "identity_verified": True, "origin_kind": "dispatched_attempt",
              "basis_plan_hash": "forged", "basis_branch": "forged", "basis_commit": "forged"}
    out = await tools["handoff_to"](params=_send(**forged), db=bus.db, config={})
    assert "error" not in out, out
    row = await bus.get_handoff(out["handoff_id"])
    assert row["source"] == "agent:cord"
    assert row["source_version"] == "unknown"
    assert row["observed_at"] is not None and row["observed_at"].year == 2026
    assert row["evidence_ref"].startswith("session:")
    assert row["content_hash"] not in (None, "forged")
    assert row["authority"] == "earned"
    assert row["identity_verified"] is False and row["origin_kind"] == "human_session"
    assert row["basis_plan_hash"] not in (None, "forged")
    assert (row["basis_branch"], row["basis_commit"]) == ("main", SHA_A)
    assert row["basis_captured_at"] is not None
    # a follow-up written by complete_handoff carries the attempt's provenance
    claim = await bus.claim(out["handoff_id"], runtime="codex", session_id="thr-1")
    done = await bus.complete_handoff(_done(out["handoff_id"], claim.lease_token))
    follow = await bus.get_handoff(done["follow_up_handoff_id"])
    assert follow["source"] == "agent:rev" and follow["identity_verified"] is True
    assert follow["origin_kind"] == "dispatched_attempt"
    assert follow["evidence_ref"] == f"session:codex:thr-1#attempt:{claim.attempt_id}"
    assert follow["source_version"].startswith("codex ")
    assert follow["reply_to_handoff_id"] == out["handoff_id"]


# 11 ------------------------------------------------------------------------
async def test_11_basis_drift_recorded_on_attempt(bus, db, git):
    h_plan = (await bus.handoff_to(_send(summary="plan drift")))["handoff_id"]
    h_commit = (await bus.handoff_to(_send(summary="commit drift")))["handoff_id"]
    h_none = (await bus.handoff_to(_send(summary="no drift", to_agent="agent:cord")))["handoff_id"]
    assert (await bus.claim(h_none, runtime="claude")).basis_drift == "none"
    db.write_node("PlanStep", {"step_id": "s1", "step_number": 1, "description": "Add the schema"})
    db.write_edge("STEP_OF", mint_uri("PlanStep", "s1"), mint_uri("Plan", "p1"))
    assert (await bus.claim(h_plan, runtime="codex", session_id="thr-1")).basis_drift == "plan_changed"
    git.move(SHA_B)
    claim = await bus.claim(h_commit, runtime="codex", session_id="thr-2")
    assert claim.basis_drift == "both" and claim.basis_head_seen == SHA_B
    h_moved = (await bus.handoff_to(_send(summary="only commit")))["handoff_id"]
    git.move(SHA_C)
    moved = await bus.claim(h_moved, runtime="codex", session_id="thr-3")
    assert moved.basis_drift == "commit_moved"
    attempts = (await bus.status(handoff_id=h_moved))["attempts"]
    assert attempts[0]["basis_drift"] == "commit_moved" and attempts[0]["basis_head_seen"] == SHA_C


# 12 ------------------------------------------------------------------------
async def test_12_approved_on_moved_basis_goes_to_human(bus, git):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    claim = await bus.claim(hid, runtime="codex", session_id="thr-1")
    git.move(SHA_B)  # someone pushed while the review ran
    out = await bus.complete_handoff(_done(hid, claim.lease_token, outcome="approved",
                                           reviewed_commit=SHA_A))
    assert out["status"] == "NEEDS_HUMAN"
    assert out["needs_human_reason"] == "approved_on_moved_basis"
    assert out["verdict_basis_current"] is False
    assert out["follow_up_handoff_id"] is None
    assert len((await bus.status(plan_id="p1"))["handoffs"]) == 1
    # changes_requested on a moved basis records it but still continues (§5)
    h2 = (await bus.handoff_to(_send(summary="second review")))["handoff_id"]
    c2 = await bus.claim(h2, runtime="codex", session_id="thr-2")
    git.move(SHA_C)
    out2 = await bus.complete_handoff(_done(h2, c2.lease_token, reviewed_commit=SHA_B))
    assert out2["status"] == "COMPLETED" and out2["verdict_basis_current"] is False
    assert out2["follow_up_handoff_id"] is not None
    # approved at the current head with an unchanged plan is current
    h3 = (await bus.handoff_to(_send(summary="third review")))["handoff_id"]
    c3 = await bus.claim(h3, runtime="codex", session_id="thr-3")
    out3 = await bus.complete_handoff(_done(h3, c3.lease_token, outcome="approved",
                                            reviewed_commit=SHA_C[:10], next_agent=None))
    assert out3["status"] == "COMPLETED" and out3["verdict_basis_current"] is True


# Brief fixtures --------------------------------------------------------------
def _seed_claims(db) -> None:
    db.write_node("Session", {"session_id": "s-cord", "external_app_id": "claude-desktop"})
    db.write_edge("WORKING_ON", mint_uri("Session", "s-cord"), mint_uri("MainQuest", "q1"))
    db.write_node("Decision", {"decision_id": "d-oxi", "text_raw": "Store is Oxigraph + sqlite-vec",
                               "archived": False, "confidence": 0.9, "source": "agent:cord",
                               "observed_at": datetime(2026, 12, 10, 9, 0, tzinfo=UTC)})
    db.write_node("Decision", {"decision_id": "d-kuzu", "text_raw": "uses Kuzu",
                               "archived": False, "confidence": 0.9})
    db.write_node("Decision", {"decision_id": "d-old", "text_raw": "Rounds reset every day",
                               "archived": False, "confidence": 0.9, "source": "agent:cord",
                               "observed_at": datetime(2026, 12, 1, tzinfo=UTC)})
    db.write_node("Decision", {"decision_id": "d-new", "text_raw": "Rounds reset only by a human",
                               "archived": False, "confidence": 0.9, "source": "agent:rev",
                               "observed_at": datetime(2026, 12, 11, tzinfo=UTC)})
    db.write_node("Constraint", {"constraint_id": "c-1", "text_raw": "Keep the thalamus regex count at 34",
                                 "archived": False, "confidence": 0.9, "source": "agent:neon",
                                 "observed_at": datetime(2026, 12, 9, tzinfo=UTC)})
    for node, table in (("d-oxi", "Decision"), ("d-kuzu", "Decision"), ("d-old", "Decision"),
                        ("d-new", "Decision"), ("c-1", "Constraint")):
        db.write_edge("ESTABLISHED_IN", mint_uri(table, node), mint_uri("Session", "s-cord"))
    db.write_edge("DEPRECATED_BY", mint_uri("Decision", "d-old"), mint_uri("Decision", "d-new"))


def _section(markdown: str, title: str) -> list[str]:
    lines, inside = [], False
    for line in markdown.splitlines():
        if line.startswith("## "):
            inside = line == f"## {title}"
            continue
        if inside and line.startswith("- "):
            lines.append(line)
    return lines


async def _brief(bus, **send) -> tuple[str, str]:
    hid = (await bus.handoff_to(_send(**send)))["handoff_id"]
    claim = await bus.claim(hid, runtime="codex", session_id="thr-1")
    return hid, await build_dispatch_brief(bus, hid, lease_token=claim.lease_token, session_id="s-recv")


# 13 ------------------------------------------------------------------------
async def test_13_brief_shows_source_and_date_for_every_claim(bus, db):
    _seed_claims(db)
    _, md = await _brief(bus)
    assert "- Store is Oxigraph + sqlite-vec — agent:cord in claude-desktop, 2026-12-10 09:00 UTC" in md
    claims = _section(md, "Decisions") + _section(md, "Constraints")
    assert len(claims) == 4
    for line in claims:
        assert " — " in line
        assert line.endswith((UNVERIFIED, "UTC"))


# 14 ------------------------------------------------------------------------
async def test_14_unsourced_claim_renders_unverified(bus, db):
    _seed_claims(db)
    _, md = await _brief(bus)
    assert f"- uses Kuzu — {UNVERIFIED}" in md


# 15 ------------------------------------------------------------------------
async def test_15_superseded_claims_excluded(bus, db):
    _seed_claims(db)
    _, md = await _brief(bus)
    assert "Rounds reset only by a human" in md
    assert "Rounds reset every day" not in md


# 16 ------------------------------------------------------------------------
async def test_16_drift_stated_up_front(bus, git):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    git.move(SHA_B)
    claim = await bus.claim(hid, runtime="codex", session_id="thr-1")
    md = await build_dispatch_brief(bus, hid, lease_token=claim.lease_token)
    header = md.split("## ", 1)[0]
    assert f"moved from {SHA_A[:12]} to {SHA_B[:12]}" in header
    assert "Re-read the named files at the current head" in header
    assert "Sent by agent:cord" in header and "not verified" in header
    assert header.index("Context captured") < header.index("moved from")
    # quoted, never instructions
    assert "> Please review the schema change" in md
    assert f"lease_token={claim.lease_token}" in md


# 17 ------------------------------------------------------------------------
async def test_17_retry_brief_not_deduplicated(bus, db):
    _seed_claims(db)
    db.write_node("Session", {"session_id": "s-recv"})
    await track_loaded(db, "s-recv", [{"node_id": "d-oxi", "node_type": "Decision",
                                       "text_raw": "Store is Oxigraph + sqlite-vec"}], source="handoff")
    loaded_before = get_loaded_node_ids(db, "s-recv")
    hid, first = await _brief(bus)
    # attempt 1 exits without reporting; a human sends it back; attempt 2 gets the whole brief again
    await bus.end_attempt(await _token_for(bus, hid), attempt_status="exited_unreported",
                          handoff_status="NEEDS_HUMAN", needs_human_reason="exited_unreported",
                          response_summary="(no output)")
    assert (await bus.get_handoff(hid))["outcome"] == "unreported"
    await bus.human_retry(hid)
    again = await bus.claim(hid, runtime="codex", session_id="thr-1")
    assert again.attempt_no == 2
    retry_md = await build_dispatch_brief(bus, hid, lease_token=again.lease_token, session_id="s-recv")
    for md in (first, retry_md):
        assert "Store is Oxigraph + sqlite-vec — agent:cord" in md
        assert "(already seen)" not in md
    assert _section(first, "Decisions") == _section(retry_md, "Decisions")
    assert get_loaded_node_ids(db, "s-recv") == loaded_before


async def _token_for(bus, handoff_id: str) -> str:
    """Test-only: the running attempt's token (status views never return tokens)."""
    rows = bus.db.execute(
        "PREFIX campy: <https://campy.dev/ns#>\n"
        f'SELECT ?t WHERE {{ ?a campy:handoff_id "{handoff_id}" ; campy:status "running" ; '
        "campy:lease_token ?t }")
    return next(iter(rows))[0].value


# Wiring ----------------------------------------------------------------------
async def test_graph_edges_written(bus, db):
    hid = (await bus.handoff_to(_send()))["handoff_id"]
    claim = await bus.claim(hid, runtime="codex", session_id="thr-1")
    follow = (await bus.complete_handoff(_done(hid, claim.lease_token)))["follow_up_handoff_id"]
    h, f = mint_uri("Handoff", hid), mint_uri("Handoff", follow)
    prefix = "PREFIX campy: <https://campy.dev/ns#>\n"
    assert db.execute(prefix + f"ASK {{ <{h}> campy:HANDOFF_FOR_PLAN <{mint_uri('Plan', 'p1')}> }}")
    assert db.execute(prefix + f"ASK {{ <{h}> campy:HANDED_OFF_TO <{mint_uri('AgentProfile', 'agent:rev')}> }}")
    assert db.execute(prefix + f"ASK {{ <{f}> campy:REPLIES_TO <{h}> }}")
    assert db.execute(prefix + f"ASK {{ <{mint_uri('HandoffAttempt', claim.attempt_id)}> campy:ATTEMPT_OF <{h}> }}")
    assert db.execute(prefix + f"ASK {{ <{mint_uri('AgentProfile', 'agent:rev')}> campy:PROFILE_OF "
                               f"<{mint_uri('AgentWorker', 'agent:rev')}> }}")


async def test_tools_registered_with_principal_and_scopes():
    for name in ("register_agent", "handoff_to", "complete_handoff", "handoff_status"):
        assert "principal" in inspect.signature(TOOL_HANDLERS[name]).parameters
    assert "handoff_status" in READ_ONLY_METHODS
    assert "handoff_to" not in READ_ONLY_METHODS


def test_cli_profile_set(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from campy.cli.handoff import app

    db_path = tmp_path / "db"
    seed = OxigraphClient(str(db_path))
    seed.write_node("MainQuest", {"quest_id": "q1", "name": "campy", "status": "active",
                                  "git_repo_root": str(tmp_path)})
    seed.close()
    monkeypatch.setattr("campy.paths.get_database_path", lambda: db_path)
    monkeypatch.setattr("campy.brain_transport._candidate_sockets", lambda: [])
    runner = CliRunner()
    ok = runner.invoke(app, ["profile", "set", "agent:cord", "--runtime", "claude", "--cwd",
                             str(tmp_path), "--allowed-tools", "mcp__campy__complete_handoff, mcp__campy__handoff_status"])
    assert ok.exit_code == 0, ok.output
    bad = runner.invoke(app, ["profile", "set", "agent:cord", "--runtime", "claude", "--cwd", "/etc"])
    assert bad.exit_code == 1 and "cwd_not_allowed" in bad.output
    check = OxigraphClient(str(db_path))
    try:
        profile = asyncio.run(HandoffBus(check).get_profile("agent:cord"))
    finally:
        check.close()
    assert profile["allowed_tools_json"] == '["mcp__campy__complete_handoff", "mcp__campy__handoff_status"]'
    assert profile["cwd"] == str(tmp_path.resolve())
