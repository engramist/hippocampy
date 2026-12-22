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
        "summary": "CopilotCORD ACK Z8K3Q1",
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
