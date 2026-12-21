"""
tests/test_handoff_bus_phase2.py — Handoff Bus Phase 2 (dispatcher) acceptance tests.

The 9 tests of docs/superpowers/specs/2026-12-09-deterministic-agent-handoff-design.md
§9.2 (numbered 18-26 as in the spec), plus checks of the pieces they rest on.

Runtime processes are real child processes, but never a real `claude` or
`codex`: each test writes a small Python script that stands in for the CLI
(reads the brief on stdin, prints what the real CLI would, exits as told) and
points the real Claude / Codex adapters at it, so the argv the dispatcher
builds is the one a real CLI would get. The graph is in-memory Oxigraph and
the clock is fake; process lifetimes are real.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import pytest
import typer

from campy.brain.brainstem import handoff_dispatcher as hd
from campy.brain.brainstem.handoff_dispatcher import (
    ClaudeAdapter,
    CodexAdapter,
    DispatcherConfig,
    HandoffDispatcher,
    classify_exit,
    defer_while_attempts_run,
    handle_admin_call,
)
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient, mint_uri
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from campy.brain.thalamus.tools import TOOL_HANDLERS

SHA_A = "a" * 40

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")


class FakeGit:
    def rev_parse(self, cwd: str, ref: str) -> str | None:
        return SHA_A

    def current_branch(self, cwd: str) -> str | None:
        return "main"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def tick(self, **kw) -> None:
        self.now += timedelta(**kw)


# ---------------------------------------------------------------------------
# A stand-in CLI
# ---------------------------------------------------------------------------

_PRELUDE = '''\
import json, os, subprocess, sys, time
LOG = {log!r}
argv = sys.argv[1:]
brief = sys.stdin.read()
with open(LOG) as fh:
    run = sum(1 for _ in fh)
with open(LOG, "a") as fh:
    fh.write(json.dumps({{"argv": argv, "brief": brief, "pid": os.getpid()}}) + "\\n")
def out(obj):
    print(json.dumps(obj) if isinstance(obj, dict) else obj, flush=True)
def wait_for(name, limit=30):
    deadline = time.time() + limit
    while not os.path.exists(os.path.join({base!r}, name)) and time.time() < deadline:
        time.sleep(0.05)
def grandchild():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    with open(os.path.join({base!r}, "grandchild.pid"), "w") as fh:
        fh.write(str(p.pid))
'''


class FakeCli:
    """A script that plays one runtime's CLI; `body` decides what each run does."""

    def __init__(self, base: Path, body: str) -> None:
        self.base = base
        self.log = base / "cli-runs.jsonl"
        self.log.write_text("")
        self.path = base / "fake-cli"
        self.path.write_text(f"#!{sys.executable}\n" + _PRELUDE.format(log=str(self.log), base=str(base))
                             + textwrap.dedent(body))
        self.path.chmod(0o755)

    def runs(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def release(self, name: str = "go") -> None:
        (self.base / name).write_text("")

    def grandchild_pid(self) -> int:
        return int((self.base / "grandchild.pid").read_text())


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def root(tmp_path) -> Path:
    repo = tmp_path / "repo"
    (repo / "review").mkdir(parents=True)
    return repo


@pytest.fixture()
def db(root):
    client = OxigraphClient()
    client.write_node("MainQuest", {"quest_id": "q1", "name": "campy", "status": "active",
                                    "git_repo_root": str(root)})
    client.write_node("Plan", {"plan_id": "p1", "goal": "Ship the Handoff Bus", "status": "active"})
    client.write_edge("TARGETS", mint_uri("Plan", "p1"), mint_uri("MainQuest", "q1"))
    yield client
    client.close()


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
async def bus(db, clock, root):
    b = HandoffBus(db, git=FakeGit(), clock=clock)
    await b.set_profile(agent_id="agent:cord", runtime="claude", cwd=str(root), max_rounds=10)
    await b.set_profile(agent_id="agent:rev", runtime="codex", cwd=str(root / "review"),
                        permission_mode="workspace-write", max_rounds=10)
    return b


@pytest.fixture()
def cli_dir(tmp_path) -> Path:
    d = tmp_path / "cli"
    d.mkdir()
    return d


@pytest.fixture()
def harness(bus, clock, tmp_path):
    """Builds a dispatcher around a fake CLI; kills anything left running afterwards."""
    made: list[HandoffDispatcher] = []
    notes: list[tuple[str, str]] = []
    events: list[tuple[str, dict]] = []

    async def _notify(title: str, message: str) -> None:
        notes.append((title, message))

    async def _version(path, adapter) -> str:
        return "fake 1.0"

    def build(cli: FakeCli, **settings) -> HandoffDispatcher:
        cfg = DispatcherConfig(output_dir=tmp_path / "handoffs", kill_grace_seconds=1.0,
                               path=os.environ.get("PATH", hd.DEFAULT_PATH), **settings)
        disp = HandoffDispatcher(
            bus=bus, settings=cfg, clock=clock, notifier=_notify,
            adapters={"claude": ClaudeAdapter(str(cli.path)), "codex": CodexAdapter(str(cli.path))},
            activity=lambda event, config, details, status="ok": events.append((event, details)),
            cli_version=_version,
        )
        made.append(disp)
        return disp

    build.notes = notes
    build.events = events
    yield build

    for disp in made:
        for child in disp._children.values():
            try:
                os.killpg(child.pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


async def _send(bus: HandoffBus, **overrides) -> str:
    params = {"to_agent": "agent:rev", "from_agent": "agent:cord", "plan_id": "p1",
              "summary": "Please review the schema change", "expected_action": "review"}
    params.update(overrides)
    return (await bus.handoff_to(params))["handoff_id"]


async def _attempts(bus: HandoffBus, hid: str) -> list[dict]:
    return [dict(a) for a in await bus.gw.run("handoff_bus.get_attempts_for_handoff",
                                              {"handoff_id": hid}) or []]


async def _live(bus: HandoffBus) -> list[dict]:
    return [dict(r) for r in await bus.gw.run("handoff_bus.list_live_processes", {}) or []]


async def _until(check, disp: HandoffDispatcher | None = None, timeout: float = 20.0) -> None:
    """Tick the dispatcher until `check()` is true (real time passes for the processes)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if disp is not None:
            await disp.tick()
        if await check():
            return
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


def _dead(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


# ---------------------------------------------------------------------------
# §9.2 tests 18-26
# ---------------------------------------------------------------------------

async def test_18_exit_zero_without_completion_goes_to_human(bus, harness, cli_dir):
    cli = FakeCli(cli_dir, '''
        out("I looked at the schema and it seems fine to me.")
        sys.exit(0)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def ended():
        return (await bus.get_handoff(hid))["status"] == "NEEDS_HUMAN"
    await _until(ended, disp)
    await disp.tick()
    await disp.tick()

    handoff = await bus.get_handoff(hid)
    (attempt,) = await _attempts(bus, hid)
    assert attempt["attempt_status"] == "exited_unreported"
    assert attempt["exit_code"] == 0 and attempt["process_ended_at"] is not None
    assert handoff["needs_human_reason"] == "exited_unreported"
    assert handoff["outcome"] == "unreported"
    assert "seems fine to me" in (handoff.get("response_summary") or "")
    assert handoff.get("follow_up_handoff_id") is None
    assert len(harness.notes) == 1 and hid in harness.notes[0][1]


async def test_19_long_run_renews_lease_without_redispatch(bus, harness, cli_dir, clock):
    cli = FakeCli(cli_dir, '''
        wait_for("go")
        sys.exit(0)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def running():
        return bool(await _live(bus)) and bool(cli.runs())
    await _until(running, disp)
    (first,) = await _attempts(bus, hid)
    lease_before = first["lease_expires_at"]

    for _ in range(4):           # 4 x 5 min: well past the old 15-minute mark
        clock.tick(minutes=5)
        await disp.tick()

    (attempt,) = await _attempts(bus, hid)
    assert attempt["attempt_status"] == "running"
    assert attempt["lease_expires_at"] > lease_before + timedelta(minutes=15)
    assert (await bus.get_handoff(hid))["status"] == "DISPATCHED"
    assert len(cli.runs()) == 1

    cli.release()

    async def gone():
        return not await _live(bus)
    await _until(gone, disp)


async def test_20_max_run_minutes_kills_the_group(bus, harness, cli_dir, clock, root):
    await bus.set_profile(agent_id="agent:rev", runtime="codex", cwd=str(root / "review"),
                          permission_mode="workspace-write", max_rounds=10, max_run_minutes=1)
    cli = FakeCli(cli_dir, '''
        grandchild()
        time.sleep(120)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def started():
        return (cli_dir / "grandchild.pid").exists() and bool(await _live(bus))
    await _until(started, disp)
    (row,) = await _live(bus)

    clock.tick(minutes=2)
    await disp.tick()

    handoff = await bus.get_handoff(hid)
    (attempt,) = await _attempts(bus, hid)
    assert attempt["attempt_status"] == "killed"
    assert handoff["status"] == "NEEDS_HUMAN"
    assert handoff["needs_human_reason"].startswith("max_run_minutes")
    assert _dead(row["pid"]) and _dead(cli.grandchild_pid())
    assert not await _live(bus)


async def test_21_lost_process_group_dead_before_attempt_two(bus, harness, cli_dir, clock):
    cli = FakeCli(cli_dir, '''
        if run == 0:
            grandchild()
            out("Error: stream disconnected before completion: network error")
            sys.exit(1)
        wait_for("go")
        sys.exit(0)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def first_ended():
        attempts = await _attempts(bus, hid)
        return bool(attempts) and attempts[0]["process_ended_at"] is not None
    await _until(first_ended, disp)
    # The leader exited on its own; its process group still had a member.
    assert _dead(cli.grandchild_pid())
    (first,) = await _attempts(bus, hid)
    assert first["attempt_status"] == "failed_transient"

    clock.tick(seconds=61)

    async def second_started():
        return len(cli.runs()) == 2 and bool(await _live(bus))
    await _until(second_started, disp)
    assert _dead(cli.grandchild_pid())           # confirmed dead before attempt 2 ran
    assert [a["attempt_no"] for a in await _attempts(bus, hid)] == [1, 2]

    # Attempt 1's lease token, read from the brief its CLI was given, is fenced off.
    brief_one = cli.runs()[0]["brief"]
    token_one = brief_one.split("lease_token=", 1)[1].split("`", 1)[0]
    with pytest.raises(HandoffBusError) as late:
        await bus.complete_handoff({"handoff_id": hid, "lease_token": token_one, "outcome": "done",
                                    "summary": "late"})
    assert late.value.code == "stale_attempt"

    cli.release()

    async def gone():
        return not await _live(bus)
    await _until(gone, disp)


async def test_22_restart_mid_attempt_adopts_with_one_completion(bus, harness, cli_dir):
    cli = FakeCli(cli_dir, '''
        out({"type": "thread.started", "thread_id": "thread-restart"})
        wait_for("go")
        sys.exit(0)
    ''')
    first = harness(cli)
    hid = await _send(bus)

    async def running():
        return bool(await _live(bus))
    await _until(running, first)
    (row,) = await _live(bus)
    first.stop()                                   # the old daemon goes away mid-attempt

    second = harness(cli)                          # a new daemon over the same graph
    second._children.clear()
    await second.reconcile()
    assert ("handoff_adopted", {"handoff": hid, "attempt": 1, "agent": "agent:rev",
                                "runtime": "codex"}) in harness.events
    assert (await _attempts(bus, hid))[0]["attempt_status"] == "running"

    # The agent finishes through complete_handoff while the new daemon watches.
    result = await bus.complete_handoff({"handoff_id": hid, "lease_token": row["lease_token"],
                                         "outcome": "done", "summary": "Reviewed"})
    assert result["status"] == "COMPLETED"
    cli.release()

    async def gone():
        return not await _live(bus)
    await _until(gone, second)
    for _ in range(3):
        await second.tick()

    attempts = await _attempts(bus, hid)
    assert len(attempts) == 1 and attempts[0]["attempt_status"] == "completed"
    assert attempts[0]["session_id_out"] == "thread-restart"
    assert (await bus.get_handoff(hid))["status"] == "COMPLETED"
    assert len(cli.runs()) == 1
    assert harness.notes == []


async def test_23_session_missing_rotates_binding_and_retries_fresh(bus, harness, cli_dir):
    await bus.bind_session(agent_id="agent:rev", plan_id="p1", session_id="sess-old",
                           app="codex-desktop", runtime="codex")
    cli = FakeCli(cli_dir, '''
        if "resume" in argv:
            out("Error: thread/resume failed: no rollout found for thread id sess-old")
            sys.exit(1)
        out({"type": "thread.started", "thread_id": "sess-new"})
        wait_for("go")
        sys.exit(0)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def second_running():
        return len(cli.runs()) == 2 and bool(await _live(bus))
    await _until(second_running, disp)

    first, second = await _attempts(bus, hid)
    assert first["attempt_status"] == "failed_session_missing"
    assert first["session_id_in"] == "sess-old" and second["session_id_in"] is None
    runs = cli.runs()
    assert runs[0]["argv"][-3:] == ["resume", "sess-old", "-"]
    assert "resume" not in runs[1]["argv"]
    assert "could not be resumed" in runs[1]["brief"] and "fresh session" in runs[1]["brief"]
    assert any(e == "handoff_session_rotated" for e, _ in harness.events)

    (row,) = await _live(bus)
    await bus.complete_handoff({"handoff_id": hid, "lease_token": row["lease_token"],
                                "outcome": "done", "summary": "Reviewed in a new session"})
    cli.release()

    async def gone():
        return not await _live(bus)
    await _until(gone, disp)
    binding = await bus.session_binding("agent:rev", "p1")
    assert binding["session_id"] == "sess-new"
    assert len(await _attempts(bus, hid)) == 2     # one fresh-session retry, no more


async def test_23b_session_missing_twice_goes_to_human(bus, harness, cli_dir):
    await bus.bind_session(agent_id="agent:rev", plan_id="p1", session_id="sess-old",
                           app="cli", runtime="codex")
    await bus.bind_session(agent_id="agent:rev", plan_id=None, session_id="sess-default",
                           app="cli", runtime="codex")
    cli = FakeCli(cli_dir, '''
        out("Error: no rollout found for thread id " + argv[argv.index("resume") + 1])
        sys.exit(1)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def human():
        return (await bus.get_handoff(hid))["status"] == "NEEDS_HUMAN"
    await _until(human, disp)
    assert [a["attempt_status"] for a in await _attempts(bus, hid)] == ["failed_session_missing"] * 2
    assert (await bus.get_handoff(hid))["needs_human_reason"] == "session_missing_again"


async def test_24_transient_backoff_then_permanent_to_human(bus, harness, cli_dir, clock):
    cli = FakeCli(cli_dir, '''
        if "permanent" in brief:
            out("Error: Not logged in. Please run /login")
            sys.exit(1)
        out("Error: 429 Too Many Requests: rate limit reached")
        sys.exit(1)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def attempts_ended(n):
        attempts = await _attempts(bus, hid)
        return len(attempts) == n and attempts[-1]["process_ended_at"] is not None

    await _until(lambda: attempts_ended(1), disp)
    handoff = await bus.get_handoff(hid)
    assert handoff["status"] == "PENDING"
    assert handoff["dispatch_after"] == clock() + timedelta(seconds=60)

    clock.tick(seconds=30)                       # still inside the first back-off
    await disp.tick()
    assert len(await _attempts(bus, hid)) == 1

    clock.tick(seconds=31)
    await _until(lambda: attempts_ended(2), disp)
    assert (await bus.get_handoff(hid))["dispatch_after"] == clock() + timedelta(seconds=300)

    clock.tick(seconds=301)
    await _until(lambda: attempts_ended(3), disp)
    handoff = await bus.get_handoff(hid)
    assert [a["attempt_status"] for a in await _attempts(bus, hid)] == ["failed_transient"] * 3
    assert handoff["status"] == "NEEDS_HUMAN"
    assert handoff["needs_human_reason"].startswith("transient_retries_exhausted")

    perm = await _send(bus, summary="permanent failure case", to_agent="agent:cord",
                       from_agent="agent:rev")

    async def perm_human():
        return (await bus.get_handoff(perm))["status"] == "NEEDS_HUMAN"
    await _until(perm_human, disp)
    (attempt,) = await _attempts(bus, perm)
    assert attempt["attempt_status"] == "failed_permanent"
    reason = (await bus.get_handoff(perm))["needs_human_reason"]
    assert reason.startswith("failed_permanent: rc=1") and "Not logged in" in reason


async def test_25_returned_session_id_persisted(bus, harness, cli_dir):
    await bus.bind_session(agent_id="agent:cord", plan_id="p1", session_id="sess-in",
                           app="claude-desktop", runtime="claude")
    cli = FakeCli(cli_dir, '''
        wait_for("go")
        out({"type": "result", "subtype": "success", "session_id": "sess-out", "result": "ok"})
        sys.exit(0)
    ''')
    disp = harness(cli)
    hid = await _send(bus, to_agent="agent:cord", from_agent="agent:rev")

    async def running():
        return bool(await _live(bus)) and bool(cli.runs())
    await _until(running, disp)
    (row,) = await _live(bus)
    run = cli.runs()[0]
    assert run["argv"][:4] == ["-p", "--output-format", "json", "--resume"]
    assert run["argv"][4] == "sess-in" and run["argv"][-1] == "--"
    await bus.complete_handoff({"handoff_id": hid, "lease_token": row["lease_token"],
                                "outcome": "done", "summary": "Done"})
    cli.release()

    async def gone():
        return not await _live(bus)
    await _until(gone, disp)

    binding = await bus.session_binding("agent:cord", "p1")
    assert binding["session_id"] == "sess-out"
    assert binding["app"] == "claude-desktop"          # the app the human bound is kept
    assert binding["last_resumed_at"] is not None
    (attempt,) = await _attempts(bus, hid)
    assert attempt["session_id_in"] == "sess-in" and attempt["session_id_out"] == "sess-out"


async def test_26_backstop_expires_old_pending(bus, harness, cli_dir, clock):
    cli = FakeCli(cli_dir, '''
        sys.exit(0)
    ''')
    disp = harness(cli, enabled=True)
    hid = await _send(bus)
    clock.tick(hours=25)
    await disp.tick()

    handoff = await bus.get_handoff(hid)
    assert handoff["status"] == "NEEDS_HUMAN"
    assert handoff["needs_human_reason"] == "freshness_backstop"
    assert await _attempts(bus, hid) == []
    assert cli.runs() == []
    assert len(harness.notes) == 1

    # A person sends it back: the backstop clock restarts, so it is dispatched.
    await bus.human_retry(hid)
    await disp.tick()

    async def ran():
        return len(cli.runs()) == 1
    await _until(ran, disp)


# ---------------------------------------------------------------------------
# Pieces the acceptance tests rest on
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("kwargs", "expected"), [
    ({"completed": True, "returncode": 1, "output_tail": "rate limit"}, "completed"),
    ({"returncode": 0, "output_tail": "all done"}, "exited_unreported"),
    ({"returncode": 1, "output_tail": "No conversation found with session ID: abc", "resumed": True},
     "failed_session_missing"),
    ({"returncode": 1, "output_tail": "No conversation found with session ID: abc", "resumed": False},
     "failed_permanent"),
    ({"returncode": 1, "output_tail": "API Error: 529 Overloaded"}, "failed_transient"),
    ({"returncode": 1, "output_tail": "Invalid API key · Please run /login"}, "failed_permanent"),
    ({"returncode": 2, "output_tail": "error: unexpected argument '--bogus'"}, "failed_permanent"),
    ({"returncode": None, "output_tail": ""}, "exited_unreported"),
    ({"returncode": None, "output_tail": "rate limit exceeded"}, "failed_transient"),
])
def test_classify_exit(kwargs, expected):
    base = {"completed": False, "runtime": "claude", "resumed": True,
            "session_missing_patterns": hd.SESSION_MISSING_PATTERNS["claude"]}
    assert classify_exit(**{**base, **kwargs}) == expected


def test_adapter_argv_matches_gate0():
    claude = ClaudeAdapter("/opt/homebrew/bin/claude")
    profile = {"allowed_tools_json": json.dumps(["mcp__campy", "Write"])}
    assert claude.command(profile, "s1", None) == [
        "/opt/homebrew/bin/claude", "-p", "--output-format", "json", "--resume", "s1",
        "--allowedTools", "mcp__campy", "Write", "--"]
    assert claude.command(profile, None, "brief")[-2:] == ["--", "brief"]
    codex = CodexAdapter("/opt/homebrew/bin/codex")
    assert codex.command({"permission_mode": "workspace-write"}, "t1", "brief") == [
        "/opt/homebrew/bin/codex", "exec", "--json",
        "-c", 'mcp_servers.campy.tools.handoff_status.approval_mode="approve"',
        "-c", 'mcp_servers.campy.tools.complete_handoff.approval_mode="approve"',
        "-c", 'mcp_servers.campy.tools.handoff_to.approval_mode="approve"',
        "-c", 'mcp_servers.campy.tools.register_agent.approval_mode="approve"',
        "--sandbox", "workspace-write",
        "resume", "t1", "brief"]
    assert codex.command({}, None, None)[:3] == ["/opt/homebrew/bin/codex", "exec", "--json"]
    assert codex.command({}, None, None)[-1] == "-"
    assert codex.parse_session_id('{"type":"thread.started","thread_id":"t9"}\n{"type":"x"}') == "t9"
    assert claude.parse_session_id('{"type":"result","session_id":"c9"}') == "c9"


def test_env_is_explicit(monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "x")
    monkeypatch.setenv("PROXY_URL", "p")
    env = hd.build_env(DispatcherConfig(env_passthrough=("PROXY_URL",)))
    assert "SECRET_TOKEN" not in env and env["PROXY_URL"] == "p"
    assert env["PATH"] == hd.DEFAULT_PATH


async def test_needs_human_notified_once_per_entry(bus, harness, cli_dir, clock):
    cli = FakeCli(cli_dir, "sys.exit(0)\n")
    disp = harness(cli)
    hid = await _send(bus)
    clock.tick(hours=25)
    for _ in range(3):
        await disp.tick()
    assert len(harness.notes) == 1
    # A NEEDS_HUMAN reached through complete_handoff/handoff_to is found the same way.
    await bus.human_retry(hid)
    await bus.human_cancel(hid)
    await disp.tick()
    assert len(harness.notes) == 1
    # The message holds only daemon-written words: id, agent and reason code.
    assert harness.notes[0][1] == f"{hid} for agent:rev: freshness_backstop"


async def test_follow_up_handoff_gets_emitted_in(bus, db, harness, cli_dir):
    db.write_node("Session", {"session_id": "campy-sess-1", "external_session_id": "thread-77"})
    cli = FakeCli(cli_dir, '''
        out({"type": "thread.started", "thread_id": "thread-77"})
        wait_for("go")
        sys.exit(0)
    ''')
    disp = harness(cli)
    hid = await _send(bus)

    async def running():
        return bool(await _live(bus))
    await _until(running, disp)
    (row,) = await _live(bus)
    done = await bus.complete_handoff({
        "handoff_id": hid, "lease_token": row["lease_token"], "outcome": "changes_requested",
        "summary": "Rename the rel", "reviewed_commit": SHA_A, "next_agent": "agent:cord"})
    follow = done["follow_up_handoff_id"]
    cli.release()

    async def gone():
        return not await _live(bus)
    await _until(gone, disp)
    rows = db.execute("PREFIX campy: <https://campy.dev/ns#>\n"
                      f"SELECT (COUNT(?s) AS ?n) WHERE {{ ?h campy:handoff_id {json.dumps(follow)} ; "
                      "campy:EMITTED_IN ?s }")
    assert int(next(iter(rows))[0].value) == 1
    assert (await bus.get_handoff(follow))["sender_app"] in (None, "cli")


async def test_unspawned_attempt_settled_on_restart(bus, harness, cli_dir):
    cli = FakeCli(cli_dir, "sys.exit(0)\n")
    hid = await _send(bus)
    claim = await bus.claim(hid, runtime="codex")      # the old daemon died before spawning
    assert claim is not None
    disp = harness(cli)
    await disp.reconcile()
    (attempt,) = await _attempts(bus, hid)
    assert attempt["attempt_status"] == "failed_permanent"
    handoff = await bus.get_handoff(hid)
    assert handoff["status"] == "NEEDS_HUMAN" and handoff["needs_human_reason"] == "spawn_not_recorded"


async def test_cwd_outside_roots_refused_at_dispatch(bus, harness, cli_dir, root):
    import shutil
    cli = FakeCli(cli_dir, "sys.exit(0)\n")
    disp = harness(cli)
    hid = await _send(bus)
    shutil.rmtree(root / "review")                      # the profile's cwd is gone
    await disp.tick()
    handoff = await bus.get_handoff(hid)
    assert handoff["needs_human_reason"] == "cwd_not_allowed" and cli.runs() == []


async def test_restart_deferral_waits_then_gives_up():
    state = {"t": 0.0, "busy": 3}

    async def busy():
        state["busy"] -= 1
        return state["busy"] >= 0

    async def sleep(s):
        state["t"] += s

    out = await defer_while_attempts_run(busy, cap_seconds=1800, poll_seconds=30,
                                         sleep=sleep, monotonic=lambda: state["t"])
    assert out == {"waited_s": 90.0, "gave_up": False}
    always = await defer_while_attempts_run(lambda: _true(), cap_seconds=100, poll_seconds=30,
                                            sleep=sleep, monotonic=lambda: state["t"])
    assert always["gave_up"] is True


async def _true() -> bool:
    return True


async def test_admin_calls_are_not_mcp_tools(bus, db):
    assert not any(name.startswith("handoff_admin") for name in TOOL_HANDLERS)
    hid = await _send(bus)
    listed = await handle_admin_call("handoff_admin.list", {"status": "PENDING"}, db)
    assert [h["handoff_id"] for h in listed["handoffs"]] == [hid]
    assert isinstance(listed["handoffs"][0]["created_at"], str)      # JSON-safe for the socket
    bad = await handle_admin_call("handoff_admin.retry", {"handoff_id": hid}, db)
    assert bad["error"]["code"] == "not_needs_human"
    cancelled = await handle_admin_call("handoff_admin.cancel", {"handoff_id": hid}, db)
    assert cancelled["status"] == "CANCELLED"


def test_cli_prefers_the_daemon_and_falls_back(monkeypatch):
    from campy.brain_transport import DaemonReplyError
    from campy.cli import handoff as cli

    seen = []

    async def via_socket(verb, params):
        seen.append(("socket", verb))
        return {"handoffs": []}

    async def direct(verb, params):
        seen.append(("direct", verb))
        return {"handoffs": []}

    assert cli.call_admin("list", {}, via_socket=via_socket, direct=direct) == {"handoffs": []}
    assert seen == [("socket", "list")]

    async def no_daemon(verb, params):
        raise cli.DaemonUnreachable

    cli.call_admin("list", {}, via_socket=no_daemon, direct=direct)
    assert seen[-1] == ("direct", "list")

    async def daemon_error(verb, params):
        raise DaemonReplyError("boom")

    with pytest.raises(typer.Exit):
        cli.call_admin("list", {}, via_socket=daemon_error, direct=direct)
    assert seen[-1] == ("direct", "list") and len(seen) == 2

    async def bus_error(verb, params):
        return {"error": {"code": "not_needs_human", "message": "no"}}

    with pytest.raises(typer.Exit):
        cli.call_admin("retry", {"handoff_id": "h"}, via_socket=bus_error, direct=direct)


async def test_daemon_socket_routes_admin_calls(bus, db):
    """`campy handoff ...` reaches the daemon as `handoff_admin.<verb>` on the socket."""
    from campy.brain_daemon import BrainDaemon

    daemon = object.__new__(BrainDaemon)       # no start(): only what _dispatch reads
    daemon.db, daemon.config = db, {}
    hid = await _send(bus)
    reply = await daemon._dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "handoff_admin.status", "params": {"handoff_id": hid}},
        principal=None)
    assert reply["result"]["handoff"]["handoff_id"] == hid
    assert json.dumps(reply)                   # the socket writer has no custom encoder
