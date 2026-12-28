"""B586: the daemon itself must run the session capture connectors.

B365 dropped them from the daemon while tests/test_capture.py, which only drives
the connectors directly, stayed green. These tests go through BrainDaemon.start().
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

import campy.brain_daemon as bd
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient


def _row(text, *, when=None, uuid="u", **extra):
    when = when or datetime.now(timezone.utc)
    return json.dumps({
        "type": "user", "uuid": uuid, "sessionId": "s1", "cwd": "",
        "timestamp": when.isoformat(), "entrypoint": "claude-desktop",
        "message": {"role": "user", "content": text}, **extra,
    }) + "\n"


@pytest.fixture
def start_daemon(tmp_path, monkeypatch):
    """Return a coroutine that runs the real start() with slow parts stubbed."""
    sessions = tmp_path / "claude"
    sessions.mkdir()
    monkeypatch.setattr(bd, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(bd.emb, "prewarm", lambda *a, **k: None)
    monkeypatch.setattr(bd.emb, "embed", lambda *a, **k: [0.05] * 384)
    monkeypatch.setattr(bd, "init_schema", lambda *a, **k: None)
    monkeypatch.setattr(bd.step2_gist, "load_centroids", lambda db: {})
    monkeypatch.setattr(bd.step3_schema_org, "load_routing_table", lambda db: None)
    monkeypatch.setattr(bd, "create_llm_client", lambda cfg: None)
    monkeypatch.setattr(bd, "emit_activity", lambda *a, **k: None)

    async def _idle(self, *a, **k):
        await asyncio.Event().wait()

    for name in ("_loop_worker", "_background_sweep", "_periodic_checkpoint", "_start_web_server",
                 "_run_ipc_server"):
        monkeypatch.setattr(bd.BrainDaemon, name, _idle)

    config = {
        "daemon": {"restart_interval_hours": 0},
        "watchdog": {"enabled": False},
        "handoff": {"dispatcher_enabled": False},
        "activity": {"enabled": False},
        "capture": {
            "enabled": True,
            "journal_dir": str(tmp_path / "journal"),
            "codex": {"enabled": False},
            "vscode": {"enabled": False},
            "claude_code": {"enabled": True, "sessions_root": str(sessions),
                            "scan_interval_seconds": 0.05},
        },
    }
    calls = []

    async def fake_notify(params, db, cfg, principal=None):
        calls.append(params)
        return {"status": "ok"}

    monkeypatch.setitem(bd.TOOL_HANDLERS, "notify_turn", fake_notify)
    monkeypatch.setattr(bd, "_WANTS_PRINCIPAL", set(bd._WANTS_PRINCIPAL) | {"notify_turn"})

    async def run(during, *, seconds=0.6):
        before = asyncio.all_tasks()
        daemon = bd.BrainDaemon(config)
        task = asyncio.create_task(daemon.start())
        try:
            await asyncio.sleep(0.4)
            assert not task.done(), task.exception()
            during()
            await asyncio.sleep(seconds)
        finally:
            for t in asyncio.all_tasks() - before:
                t.cancel()
            await asyncio.gather(*(asyncio.all_tasks() - before), return_exceptions=True)
            daemon.db.close()
        return [c["content"] for c in calls]

    run.sessions, run.config, run.calls = sessions, config, calls
    return run


@pytest.mark.asyncio
async def test_daemon_captures_new_messages_only(start_daemon):
    old = start_daemon.sessions / "old.jsonl"
    old.write_text(_row("from the gap", uuid="g"))

    def during():
        with old.open("a") as f:
            f.write(_row("said after the switch", uuid="n1"))
        # a fork copies old rows, with their old times, into a brand new file
        (start_daemon.sessions / "fork.jsonl").write_text(
            _row("from the gap", when=datetime.now(timezone.utc) - timedelta(days=30), uuid="g2")
            + _row("first message of a new session", uuid="n2"))

    got = await start_daemon(during)
    assert sorted(got) == ["first message of a new session", "said after the switch"]
    assert {c["source_app"] for c in start_daemon.calls} == {"claude_code"}
    assert all(c["occurred_at"] for c in start_daemon.calls)


@pytest.mark.asyncio
async def test_restart_catches_up_without_duplicates(start_daemon):
    f = start_daemon.sessions / "a.jsonl"
    await start_daemon(lambda: f.write_text(_row("one", uuid="1")))
    with f.open("a") as fh:
        fh.write(_row("two, while the daemon was down", uuid="2"))
    got = await start_daemon(lambda: None)
    assert got == ["one", "two, while the daemon was down"]


@pytest.mark.asyncio
async def test_no_capture_section_means_no_capture(start_daemon):
    del start_daemon.config["capture"]
    f = start_daemon.sessions / "a.jsonl"
    assert await start_daemon(lambda: f.write_text(_row("x"))) == []


@pytest.mark.asyncio
async def test_a_failing_message_is_retried_then_skipped(start_daemon, monkeypatch):
    seen = []

    async def flaky(params, db, cfg, principal=None):
        seen.append(params["content"])
        if params["content"] == "bad" or seen.count("once") == 1 and params["content"] == "once":
            raise RuntimeError("store busy")

    monkeypatch.setitem(bd.TOOL_HANDLERS, "notify_turn", flaky)
    f = start_daemon.sessions / "a.jsonl"
    await start_daemon(lambda: f.write_text(
        _row("once", uuid="1") + _row("bad", uuid="2") + _row("after", uuid="3")), seconds=1.0)
    assert seen.count("once") == 2
    assert seen.count("bad") == 3
    assert seen.count("after") == 1


@pytest.mark.asyncio
async def test_captured_message_reaches_the_graph(start_daemon, monkeypatch, tmp_path):
    from campy.brain.thalamus.tools import capture as tool
    monkeypatch.setitem(bd.TOOL_HANDLERS, "notify_turn", tool.notify_turn)
    f = start_daemon.sessions / "a.jsonl"
    await start_daemon(lambda: f.write_text(_row("we chose Postgres for billing")), seconds=2.0)
    db = OxigraphClient(tmp_path / "brain.db")
    try:
        assert any("we chose Postgres for billing" in str(q) for q in db.store)
    finally:
        db.close()


def _texts(path, parse, **kw):
    return [(e.role, e.content) for e in parse(path, **kw)[0]]


def test_claude_rows_the_person_did_not_write_are_skipped(tmp_path):
    from campy.brain.sensory_cortex.capture import parse_claude_code_session_file as parse
    f = tmp_path / "s.jsonl"
    f.write_text(
        _row("typed by a person")
        + _row("<system-reminder>\nnoise\n</system-reminder>\nmy real question")
        + _row("agent prompt", isSidechain=True)
        + _row("scripted prompt", entrypoint="sdk-cli")
        + _row("<task-notification>done</task-notification>")
        + _row("<command-name>/model</command-name>")
        + _row("This session is being continued", isCompactSummary=True)
    )
    assert _texts(f, parse) == [("user", "typed by a person"), ("user", "my real question")]


def test_half_written_row_is_read_on_the_next_scan(tmp_path):
    from campy.brain.sensory_cortex.capture import parse_claude_code_session_file as parse
    f = tmp_path / "s.jsonl"
    whole = _row("first") + _row("second")
    f.write_text(whole[:-20])
    events, offset = parse(f)
    assert [e.content for e in events] == ["first"]
    f.write_text(whole)
    assert _texts(f, parse, start_offset=offset) == [("user", "second")]


def _codex(source, *rows):
    meta = {"type": "session_meta", "payload": {"id": "cx", "cwd": "/repo", "source": source}}
    return "".join(json.dumps(r) + "\n" for r in (meta, *rows))


def test_codex_current_format_and_tail_keep_the_session(tmp_path):
    from campy.brain.sensory_cortex.capture import parse_codex_session_file as parse
    item = lambda kind, text: {"type": "event_msg", "timestamp": "2026-12-25T00:00:00Z", "payload": {  # noqa: E731
        "type": "item_completed", "item": {"type": kind, "content": [{"type": "text", "text": text}]}}}
    f = tmp_path / "rollout.jsonl"
    f.write_text(_codex("vscode", item("UserMessage", "hi")))
    events, offset = parse(f)
    with f.open("a") as fh:
        fh.write(json.dumps(item("AgentMessage", "hello")) + "\n")
    events += parse(f, start_offset=offset)[0]
    assert [(e.role, e.content) for e in events] == [("user", "hi"), ("assistant", "hello")]
    assert {(e.source_session_id, e.repo_root) for e in events} == {("cx", "/repo")}

    f.write_text(_codex("exec", item("UserMessage", "scripted")))
    assert parse(f) == ([], f.stat().st_size)


@pytest.mark.parametrize("age,ok", [(None, False), (timedelta(hours=3), False), (timedelta(0), True)])
def test_doctor_flags_capture_that_is_on_but_not_scanning(tmp_path, monkeypatch, age, ok):
    from campy.brain.sensory_cortex.capture import CaptureJournal
    from campy.cli.doctor import DoctorChecker
    if age is not None:
        journal = CaptureJournal(tmp_path)
        journal.set_live("claude_code", last_scan_at=(datetime.now(timezone.utc) - age).isoformat())
        journal.save()
    monkeypatch.setattr("campy.brain.brainstem.config.load_config", lambda: {"capture": {
        "enabled": True, "journal_dir": str(tmp_path),
        "codex": {"enabled": False}, "vscode": {"enabled": False}}})
    checker = DoctorChecker()
    checker._check_session_capture()
    assert checker.checks[0][1] is ok
