"""Phase 5C: HandoffDispatcher startup, tick, reconcile, stop/cleanup & profile API integration
for FileExchangeDriver (local-only, zero external publishing)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import gc
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from campy.brain.brainstem.handoff_dispatcher import (
    HandoffDispatcher,
    handle_admin_call,
)
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_bus import HandoffBus
from web.routes.handoff_board import register_handoff_board_routes

pytestmark = pytest.mark.asyncio


async def _setup_dispatcher_env(tmp_path: Path, *, require_ready: bool = False):
    now = [datetime.now(UTC)]
    def _clock():
        now[0] += timedelta(seconds=1)
        return now[0]

    ox_dir = tmp_path / "ox"
    repo = tmp_path / "repo"
    repo.mkdir()
    fx_root = tmp_path / "fx_root"
    fx_root.mkdir(mode=0o700)

    db = OxigraphClient(str(ox_dir))
    db.write_node("MainQuest", {"quest_id": "q1", "name": "R", "git_repo_root": str(repo)})
    cfg = {
        "handoff": {
            "dispatcher_enabled": True,
            "notify": False,
            "file_exchange_root": str(fx_root),
            "file_exchange_require_ready": require_ready,
        }
    }
    bus = HandoffBus(db, clock=_clock)
    await bus.set_profile(
        agent_id="agent:CORD", runtime="claude", cwd=str(repo), permission_mode="communication_only",
    )
    await bus.set_profile(
        agent_id="agent:CopilotCORD",
        runtime="copilot_desktop",
        cwd=str(repo),
        permission_mode="communication_only",
        require_linked_session=True,
        delivery_mode="desktop_file_exchange",
        allowed_followup_agents=["agent:CORD"],
        allow_file_exchange_ack=False,
    )
    await bus.bind_session(
        agent_id="agent:CopilotCORD", plan_id=None,
        session_id="78b367de-cecd-4d72-a3b4-012f55f884ef",
        app="copilot-desktop", runtime="copilot_desktop",
    )
    db.write_node("Plan", {
        "plan_id": "pln_5c", "goal": "Phase 5C daemon wiring", "status": "active",
        "source": "handoff_board", "created_at": _clock(),
    })
    return db, ox_dir, fx_root, cfg, _clock


async def test_dispatcher_tick_and_real_reopen_reconcile_atomic_response(tmp_path: Path):
    """Verify HandoffDispatcher wires FileExchangeDriver from config (require_ready=False default
    matching atomic response.json), uses att_<ULID> IDs, survives full Oxigraph close+reopen
    without marking the attempt spawn_not_recorded, and completes cleanly on reconcile()."""
    db, ox_dir, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path, require_ready=False)
    bus = HandoffBus(db, clock=_clock)
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING Z8K3Q1", "expected_action": "Reply to CORD",
    }, _origin_kind="human_board")
    hid = ho["handoff_id"]

    disp1 = HandoffDispatcher(db, cfg, clock=_clock)
    assert disp1.file_exchange_driver is not None
    await disp1.tick()

    req_files = list(fx_root.glob("*/*/*/request.json"))
    assert len(req_files) == 1
    req = json.loads(req_files[0].read_text(encoding="utf-8"))
    assert req["attempt_id"].startswith("att_")
    assert req["handoff_id"] == hid

    # Simulate full daemon shutdown + Oxigraph close
    db.close()
    del disp1, bus, db
    gc.collect()

    # Copilot writes atomic response.json WITHOUT response.ready (matches work-Mac extension!)
    resp = {
        "schema_version": 1,
        "handoff_id": hid,
        "attempt_id": req["attempt_id"],
        "delivery_id": req["delivery_id"],
        "agent_id": "agent:CopilotCORD",
        "session_id": req["session_id"],
        "challenge": req["challenge"],
        "outcome": "done",
        "response_kind": "work",
        "summary": "Completed bounded text task Z8K3Q1; handing off to CORD",
        "next_agent": "agent:CORD",
    }
    tmp_resp = req_files[0].parent / ".response.tmp"
    tmp_resp.write_text(json.dumps(resp), encoding="utf-8")
    tmp_resp.replace(req_files[0].parent / "response.json")

    # Fresh daemon startup -> reconcile() preserves & completes the active file exchange
    db2 = OxigraphClient(str(ox_dir))
    disp2 = HandoffDispatcher(db2, cfg)
    await disp2.reconcile()

    done = await disp2.bus.get_handoff(hid)
    assert done["status"] == "COMPLETED"
    assert done["completion_source"] == "file_exchange_correlated"
    assert done["follow_up_handoff_id"]
    assert not req_files[0].parent.exists()


async def test_admin_stop_cleans_up_active_file_exchange_directory(tmp_path: Path):
    """Stopping a DISPATCHED file-exchange handoff via handoff_admin.stop cancels it and deletes
    its ephemeral exchange directory."""
    db, _ox_dir, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path)
    bus = HandoffBus(db, clock=_clock)
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING STOP99", "expected_action": "Cancel me",
    }, _origin_kind="human_board")
    hid = ho["handoff_id"]

    disp = HandoffDispatcher(db, cfg, clock=_clock)
    await disp.tick()
    req_files = list(fx_root.glob("*/*/*/request.json"))
    assert len(req_files) == 1
    ex_dir = req_files[0].parent

    res = await handle_admin_call("handoff_admin.stop", {"handoff_id": hid}, db, config=cfg)
    assert res["status"] == "CANCELLED"
    assert not ex_dir.exists()
    assert (await bus.get_handoff(hid))["status"] == "CANCELLED"


async def test_board_profile_api_exposes_file_exchange_fields(tmp_path: Path):
    """POST /api/handoffs/profiles persists delivery_mode, allowed_followup_agents, and
    allow_file_exchange_ack cleanly into Oxigraph."""
    db, _ox_dir, _fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path)
    app = FastAPI()
    assert register_handoff_board_routes(app, db, config=cfg, bind_host="127.0.0.1") is True
    client = TestClient(app, base_url="http://127.0.0.1:7799", client=("127.0.0.1", 50000))

    r = client.post(
        "/api/handoffs/profiles",
        headers={"X-Campy-Board": "1"},
        json={
            "agent_id": "agent:CopilotTest",
            "runtime": "copilot_desktop",
            "cwd": str(tmp_path / "repo"),
            "permission_mode": "communication_only",
            "require_linked_session": True,
            "delivery_mode": "desktop_file_exchange",
            "allowed_followup_agents": ["agent:CORD"],
            "allow_file_exchange_ack": True,
        },
    )
    assert r.status_code == 200
    prof = await HandoffBus(db).get_profile("agent:CopilotTest")
    assert prof["delivery_mode"] == "desktop_file_exchange"
    assert json.loads(prof["allowed_followup_agents_json"]) == ["agent:CORD"]
    assert prof["allow_file_exchange_ack"] is True


# ---------------------------------------------------------------------------
# GPT Sol's 6 Phase 5C boundary probes + receipt-only contract blocker
# ---------------------------------------------------------------------------

async def test_phase5c_live_parent_gate_holds_file_exchange_child_until_exit(tmp_path: Path):
    """Probe #1: Parent CLI process still in list_live_processes -> child file-exchange
    request MUST NOT be exported before parent process exits and verifies session."""
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path)
    bus = HandoffBus(db, clock=_clock)
    parent = await bus.handoff_to({
        "from_agent": "human:board", "to_agent": "agent:CORD",
        "plan_id": "pln_5c", "summary": "Parent Claude run",
    }, _origin_kind="human_board")
    p_claim = await bus.claim(parent["handoff_id"], runtime="claude", session_id="claude-sid-1")
    await bus.gw.run("handoff_bus.record_spawn", {
        "lease_token": p_claim.lease_token, "pid": 999998, "pgid": 999998,
        "pid_started_at": None, "output_path": "/tmp/parent.jsonl",
        "cli_version": "test", "brief_compiled_at": _clock(),
    })
    comp = await bus.complete_handoff({
        "handoff_id": parent["handoff_id"], "lease_token": p_claim.lease_token,
        "outcome": "done", "summary": "Handing off to CopilotCORD", "next_agent": "agent:CopilotCORD",
    })
    child_hid = comp["follow_up_handoff_id"]
    assert child_hid

    disp = HandoffDispatcher(db, cfg, clock=_clock)
    await disp.dispatch_pending()
    await disp.file_exchange_driver.tick()
    # Parent is still in list_live_processes -> zero request.json written!
    assert list(fx_root.glob("*/*/*/request.json")) == []
    assert (await bus.get_handoff(child_hid))["status"] == "PENDING"


async def test_phase5c_dispatch_after_backoff_respected_by_file_exchange(tmp_path: Path):
    """Probe #2: Handoff re-queued with dispatch_after = now + 1h MUST NOT export early."""
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path)
    bus = HandoffBus(db, clock=_clock)
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING BACKOFF1",
    }, _origin_kind="human_board")
    hid = ho["handoff_id"]
    cl = await bus.claim(hid, runtime="copilot_desktop", session_id="78b367de-cecd-4d72-a3b4-012f55f884ef")
    await bus.end_attempt(
        cl.lease_token,
        attempt_status="failed_transient",
        handoff_status="PENDING",
        dispatch_after=_clock() + timedelta(hours=1),
        exit_class="failed_transient",
    )
    disp = HandoffDispatcher(db, cfg, clock=_clock)
    await disp.tick()
    assert list(fx_root.glob("*/*/*/request.json")) == []
    assert (await bus.get_handoff(hid))["status"] == "PENDING"


async def test_phase5c_claim_for_pull_rejected_for_file_exchange_profile(tmp_path: Path):
    """Probe #3: Competing MCP claim_for_pull MUST be rejected on desktop_file_exchange profiles,
    while explicit desktop_mcp_pull profiles still allow claim_for_pull."""
    from campy.brain.thalamus.handoff_bus import HandoffBusError

    db, _ox, _fx_root, _cfg, _clock = await _setup_dispatcher_env(tmp_path)
    bus = HandoffBus(db, clock=_clock)
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING NOPULL1",
    }, _origin_kind="human_board")
    with pytest.raises(HandoffBusError) as err:
        await bus.claim_for_pull(
            handoff_id=ho["handoff_id"],
            agent_id="agent:CopilotCORD",
            session_id="78b367de-cecd-4d72-a3b4-012f55f884ef",
        )
    assert err.value.code == "delivery_mode_mismatch"

    # Explicit pull profile still works
    await bus.set_profile(
        agent_id="agent:PullOnly", runtime="copilot_desktop", cwd=str(tmp_path / "repo"),
        permission_mode="communication_only", delivery_mode="desktop_mcp_pull",
    )
    ho2 = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:PullOnly",
        "plan_id": "pln_5c", "summary": "Pull works",
    }, _origin_kind="human_board")
    pulled = await bus.claim_for_pull(handoff_id=ho2["handoff_id"], agent_id="agent:PullOnly")
    assert pulled["handoff_id"] == ho2["handoff_id"]


async def test_phase5c_reconcile_recovers_orphaned_file_exchange_when_driver_removed(tmp_path: Path):
    """Probe #4: If file_exchange_root is removed from config after export, reconcile()+tick()
    MUST transition the orphaned DISPATCHED card to NEEDS_HUMAN instead of stranding it."""
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path)
    bus = HandoffBus(db, clock=_clock)
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING ORPHAN1",
    }, _origin_kind="human_board")
    hid = ho["handoff_id"]
    disp1 = HandoffDispatcher(db, cfg, clock=_clock)
    await disp1.tick()
    assert (await bus.get_handoff(hid))["status"] == "DISPATCHED"

    # Restart without file_exchange_root configured
    cfg_no_fx = {"handoff": {"dispatcher_enabled": True, "notify": False}}
    disp2 = HandoffDispatcher(db, cfg_no_fx, clock=_clock)
    assert disp2.file_exchange_driver is None
    await disp2.reconcile()
    await disp2.tick()
    after = await bus.get_handoff(hid)
    assert after["status"] == "NEEDS_HUMAN"
    assert after["needs_human_reason"] == "file_exchange_driver_unavailable"


async def test_phase5c_board_profile_preserves_omitted_fields_and_rejects_string_bool(tmp_path: Path):
    """Probes #5 & #6:
    - Same-runtime POST /api/handoffs/profiles omitting file-exchange fields preserves
      delivery_mode and allowed_followup_agents_json.
    - Non-boolean allow_file_exchange_ack (e.g. 'false') is rejected with HTTP 400.
    """
    db, _ox, _fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path)
    app = FastAPI()
    assert register_handoff_board_routes(app, db, config=cfg, bind_host="127.0.0.1") is True
    client = TestClient(app, base_url="http://127.0.0.1:7799", client=("127.0.0.1", 50000))

    # Probe #5: update max_rounds only, omitting delivery_mode & allowed_followup_agents
    r_edit = client.post(
        "/api/handoffs/profiles",
        headers={"X-Campy-Board": "1"},
        json={
            "agent_id": "agent:CopilotCORD",
            "runtime": "copilot_desktop",
            "cwd": str(tmp_path / "repo"),
            "permission_mode": "communication_only",
            "require_linked_session": True,
            "max_rounds": 7,
        },
    )
    assert r_edit.status_code == 200
    prof = await HandoffBus(db).get_profile("agent:CopilotCORD")
    assert prof["max_rounds"] == 7
    assert prof["delivery_mode"] == "desktop_file_exchange"
    assert json.loads(prof["allowed_followup_agents_json"]) == ["agent:CORD"]
    assert prof["allow_file_exchange_ack"] is False

    # Probe #6: JSON string "false" MUST be rejected with 400, never coerced to True
    r_bad = client.post(
        "/api/handoffs/profiles",
        headers={"X-Campy-Board": "1"},
        json={
            "agent_id": "agent:CopilotCORD",
            "runtime": "copilot_desktop",
            "cwd": str(tmp_path / "repo"),
            "permission_mode": "communication_only",
            "allow_file_exchange_ack": "false",
        },
    )
    assert r_bad.status_code == 400
    assert (await HandoffBus(db).get_profile("agent:CopilotCORD"))["allow_file_exchange_ack"] is False


async def test_phase5c_receipt_only_contract_allows_bare_ping_and_rejects_work_receipts(tmp_path: Path):
    """Cutover blocker: Only an action-free connectivity check (`PING <6-16 UPPER ALNUM>` with
    blank expected_action) may complete from a bare receipt ACK. Both NOTICE with expected_action
    and PING with expected_action MUST reject a bare receipt (NEEDS_HUMAN, never COMPLETED)."""
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path, require_ready=False)
    bus = HandoffBus(db, clock=_clock)
    disp = HandoffDispatcher(db, cfg, clock=_clock)

    def _write_bare_receipt(req_path: Path, text: str) -> None:
        req = json.loads(req_path.read_text(encoding="utf-8"))
        resp = {
            "schema_version": 1,
            "handoff_id": req["handoff_id"],
            "attempt_id": req["attempt_id"],
            "delivery_id": req["delivery_id"],
            "agent_id": req["to_agent"],
            "session_id": req["session_id"],
            "challenge": req["challenge"],
            "outcome": "done",
            "summary": text,
        }
        tmp = req_path.parent / ".resp.tmp"
        tmp.write_text(json.dumps(resp), encoding="utf-8")
        tmp.replace(req_path.parent / "response.json")

    # 1. Action-free PING -> bare receipt completes cleanly
    h_ok = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING ABC123",
    }, _origin_kind="human_board")
    await disp.tick()
    req_ok, = fx_root.glob(f"*/{h_ok['handoff_id']}/*/request.json")
    _write_bare_receipt(req_ok, "CopilotCORD ACK ABC123")
    await disp.tick()
    assert (await bus.get_handoff(h_ok["handoff_id"]))["status"] == "COMPLETED"

    # 2. Negative case A: NOTICE with expected_action -> bare receipt MUST NOT complete
    h_notice = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "NOTICE review PR #658",
        "expected_action": "Review the diff and report findings",
    }, _origin_kind="human_board")
    await disp.tick()
    req_n, = fx_root.glob(f"*/{h_notice['handoff_id']}/*/request.json")
    _write_bare_receipt(req_n, "CopilotCORD ACK received")
    await disp.tick()
    got_n = await bus.get_handoff(h_notice["handoff_id"])
    assert got_n["status"] == "NEEDS_HUMAN"
    assert got_n["needs_human_reason"] == "file_exchange_receipt_cannot_complete_work"

    # 3. Negative case B: PING with expected_action -> bare receipt MUST NOT complete
    h_ping_act = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": "PING DEF456",
        "expected_action": "Run the test suite and report results",
    }, _origin_kind="human_board")
    await disp.tick()
    req_p, = fx_root.glob(f"*/{h_ping_act['handoff_id']}/*/request.json")
    _write_bare_receipt(req_p, "CopilotCORD ACK DEF456")
    await disp.tick()
    got_p = await bus.get_handoff(h_ping_act["handoff_id"])
    assert got_p["status"] == "NEEDS_HUMAN"
    assert got_p["needs_human_reason"] == "file_exchange_receipt_cannot_complete_work"
