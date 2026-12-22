"""Phase 5B FileExchangeDriver tests + GPT's 3 edge-case regression tests from bf2a54da."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from campy.brain.brainstem.handoff_board import discover_local_sessions
from campy.brain.brainstem.handoff_file_exchange import CopilotDesktopAdapter
from campy.brain.brainstem.handoff_file_exchange_driver import FileExchangeDriver
from campy.brain.brainstem.handoff_sync_worker import RemoteSyncWorker
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from tests.test_handoff_cross_machine_phase3 import _make_two_daemons


# ---------------------------------------------------------------------------
# GPT's 3 new edge-case findings from independent verification of bf2a54da
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancel_after_lost_publish_response_still_cancels_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Edge case 1: publish_envelope succeeds on GitHub, response is lost before external_ref is
    saved, then sender cancels. Next flush/sync discovers the issue by message_id, saves
    external_ref, and publishes a compensating cancel so receiver cancels instead of executing.
    """
    _server, work, pers, sender_transport, _ = await _make_two_daemons(tmp_path)
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_lost_resp", plan_id="pln_edge1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Lost response then cancel",
    )
    mid = rec["message_id"]

    orig_publish = sender_transport.publish_envelope
    async def publish_then_drop(payload: dict[str, Any]) -> str:
        await orig_publish(payload)
        raise httpx.ConnectError("lost response after GitHub created issue")

    with monkeypatch.context() as mp:
        mp.setattr(sender_transport, "publish_envelope", publish_then_drop)
        fl = await work.flush_outbound()
    assert fl["published"] == [] and len(fl["failed"]) == 1
    assert work.get_delivery(mid).get("external_ref") in (None, "")
    assert work.get_delivery(mid)["attempts"] == 1

    # Receiver imports the envelope that actually landed on GitHub
    assert (await pers.poll_inbound())["imported"] == [mid]
    pers_hid = pers.get_delivery(mid)["handoff_id"]
    assert (await pers.bus.get_handoff(pers_hid))["status"] == "PENDING"

    # Sender cancels while external_ref is still blank locally -> discovers issue & sends cancel!
    await work.cancel_outbound(mid, reason="cancelled_after_lost_response")
    assert work.get_delivery(mid)["delivery_state"] == "CANCELLED"
    assert work.get_delivery(mid)["external_ref"] == "issue#1"

    await RemoteSyncWorker(pers).sync_once(force_unconditional=True)
    assert (await pers.bus.get_handoff(pers_hid))["status"] == "CANCELLED"
    assert pers.get_delivery(mid)["delivery_state"] == "CANCELLED"


@pytest.mark.asyncio
async def test_retry_cancel_after_lost_comment_response_never_duplicates_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """Edge case 2: publish_event for cancel succeeds on GitHub, response is lost before local
    RemoteEvent is recorded. Retrying flush_outbound() detects the existing deterministic
    evt_cancel_<mid> on the issue and records it locally WITHOUT posting a second comment.
    """
    server, work, pers, sender_transport, _ = await _make_two_daemons(tmp_path)
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_dup_c", plan_id="pln_edge2", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Cancel retry dedupe",
    )
    mid = rec["message_id"]
    await work.flush_outbound()
    await pers.poll_inbound()
    assert len(server.comments[1]) == 1  # delivery_receipt only

    orig_pub_event = sender_transport.publish_event
    async def publish_cancel_then_drop(ext_ref: str, ev: dict[str, Any]) -> str:
        await orig_pub_event(ext_ref, ev)
        raise httpx.ConnectError("lost response after cancel comment posted")

    with monkeypatch.context() as mp:
        mp.setattr(sender_transport, "publish_event", publish_cancel_then_drop)
        with pytest.raises(httpx.ConnectError):
            await work.cancel_outbound(mid)
    assert len(server.comments[1]) == 2  # receipt + 1 cancel comment

    # Retry flush_outbound() must NOT post a 3rd comment!
    await work.flush_outbound()
    assert len(server.comments[1]) == 2
    assert work.has_processed_event(f"evt_cancel_{mid}") is True


def test_copilot_session_picker_does_not_leak_unrelated_projects(tmp_path: Path):
    """Edge case 3: discover_local_sessions('copilot_desktop', cwd=project_b) must return []
    when only project_a has Copilot sessions, never falling back to unrelated projects.
    """
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    sess_dir = (
        tmp_path
        / "Library" / "Application Support" / "Microsoft" / "CopilotAppHost" / "CopilotCodingHome"
        / "acct-1" / "session-state" / "78b367de-cecd-4d72-a3b4-012f55f884ef"
    )
    sess_dir.mkdir(parents=True)
    (sess_dir / "workspace.yaml").write_text(
        f"id: 78b367de-cecd-4d72-a3b4-012f55f884ef\ncwd: {proj_a}\nname: CoPilot CORD\n",
        encoding="utf-8",
    )

    matched_a = discover_local_sessions("copilot_desktop", str(proj_a), home=tmp_path)
    assert len(matched_a) == 1 and matched_a[0]["session_id"] == "78b367de-cecd-4d72-a3b4-012f55f884ef"

    matched_b = discover_local_sessions("copilot_desktop", str(proj_b), home=tmp_path)
    assert matched_b == []


# ---------------------------------------------------------------------------
# Phase 5B: Graph-backed FileExchangeDriver end-to-end + restart recovery + ACK gate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_phase5b_file_exchange_driver_restart_safe_completion_and_ack_gate(tmp_path: Path):
    """End-to-end Phase 5B:
    1. Driver claims PENDING handoff in Oxigraph, persists exchange_dir + challenge_hash (never lease_token).
    2. Fresh driver instance (simulated daemon restart, zero in-memory state) polls response.json +
       response.ready written by Copilot, completes the handoff with completion_source='file_exchange_correlated',
       routes authorized follow-up to agent:CORD, and cleans up the exchange directory.
    3. RemoteHandoffCoordinator.publish_agent_ack() rejects file_exchange completions by default
       unless profile.allow_file_exchange_ack=True.
    """
    now = [datetime.now(UTC)]
    def _clock():
        now[0] += timedelta(seconds=1)
        return now[0]

    db = OxigraphClient(str(tmp_path / "ox"))
    repo = tmp_path / "repo"
    repo.mkdir()
    db.write_node("MainQuest", {"quest_id": "q1", "name": "R", "git_repo_root": str(repo)})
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
    sid = "78b367de-cecd-4d72-a3b4-012f55f884ef"
    await bus.bind_session(agent_id="agent:CopilotCORD", plan_id=None, session_id=sid, app="copilot-desktop", runtime="copilot_desktop")

    db.write_node("Plan", {
        "plan_id": "pln_5b", "goal": "Phase 5B Copilot test", "status": "active",
        "source": "handoff_board", "created_at": _clock(),
    })
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5b", "summary": "PING Q5OKNJ", "expected_action": "Reply to CORD",
    }, _origin_kind="human_board")
    hid = ho["handoff_id"]

    exchange_root = tmp_path / "copilot_exchange"
    exchange_root.mkdir(mode=0o700)
    adapter = CopilotDesktopAdapter(exchange_root, require_ready=True)
    driver1 = FileExchangeDriver(bus, adapter, clock=_clock)

    # 1. Dispatch exports request.json and persists challenge_hash + exchange_dir on HandoffAttempt
    disp = await driver1.dispatch_pending()
    assert disp["exported"] == [hid]
    active_rows = await bus.gw.run("handoff_bus.list_active_file_exchanges") or []
    assert len(active_rows) == 1
    ex_dir = Path(active_rows[0]["exchange_dir"])
    req_data = json.loads((ex_dir / "request.json").read_text(encoding="utf-8"))
    assert "lease_token" not in json.dumps(req_data)
    assert req_data["session_id"] == sid

    # 2. Copilot writes response.json + response.ready
    resp_payload = {
        "schema_version": 1,
        "handoff_id": hid,
        "attempt_id": req_data["attempt_id"],
        "delivery_id": req_data["delivery_id"],
        "agent_id": "agent:CopilotCORD",
        "session_id": sid,
        "challenge": req_data["challenge"],
        "outcome": "done",
        "response_kind": "work",
        "summary": "Completed bounded text review for Q5OKNJ; passing to CORD",
        "next_agent": "agent:CORD",
    }
    (ex_dir / "response.json").write_text(json.dumps(resp_payload), encoding="utf-8")
    (ex_dir / "response.ready").write_text("ok", encoding="utf-8")

    # 3. Fresh driver instance (simulated daemon restart!) polls and completes using Oxigraph state only
    driver2 = FileExchangeDriver(bus, adapter, clock=_clock)
    polled = await driver2.poll_active()
    assert polled["completed"] == [hid]
    assert not ex_dir.exists()  # cleaned up

    done_ho = await bus.get_handoff(hid)
    assert done_ho["status"] == "COMPLETED"
    assert done_ho["completion_source"] == "file_exchange_correlated"
    assert done_ho["response_summary"] == "Completed bounded text review for Q5OKNJ; passing to CORD"
    assert done_ho["follow_up_handoff_id"]
    fu = await bus.get_handoff(done_ho["follow_up_handoff_id"])
    assert fu["to_agent"] == "agent:CORD" and fu["status"] == "PENDING"
    assert fu["origin_kind"] == "file_exchange_correlated"
    assert fu["identity_verified"] is False

    # 4. Verify remote ACK gate rejects file_exchange completions unless allow_file_exchange_ack=True
    _server, _work, pers, _, _ = await _make_two_daemons(tmp_path / "rem")
    pers_root = str(list(pers.db.execute("SELECT ?r WHERE { ?q a <https://campy.dev/ns#MainQuest> ; <https://campy.dev/ns#git_repo_root> ?r }"))[0][0]).strip('"')
    await pers.bus.set_profile(
        agent_id="agent:CopilotCORD", runtime="copilot_desktop", cwd=pers_root,
        permission_mode="communication_only", remote_exposed=True, delivery_mode="desktop_file_exchange",
        allow_file_exchange_ack=False,
    )
    pers.db.write_node("Plan", {
        "plan_id": "pln_ack_gate", "goal": "ACK gate test", "status": "active",
        "source": "test", "created_at": _clock(),
    })
    pers_ho = await pers.bus.handoff_to({
        "from_agent": "work-mac/agent:GPTCORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_ack_gate", "summary": "Test ack gate",
    })
    cl = await pers.bus.claim(pers_ho["handoff_id"], runtime="copilot_desktop", session_id=sid)
    await pers.bus.complete_handoff(
        {"handoff_id": pers_ho["handoff_id"], "lease_token": cl.lease_token, "outcome": "done", "summary": "ACK"},
        completion_source="file_exchange_correlated",
    )
    pers._upsert_node("RemoteDelivery", "message_id", {
        "message_id": "msg_gate1", "handoff_id": pers_ho["handoff_id"], "plan_id": "pln_ack_gate",
        "direction": "inbound", "from_installation": "work-mac", "to_installation": "personal-mac",
        "from_global_agent": "work-mac/agent:GPTCORD", "to_global_agent": "personal-mac/agent:CopilotCORD",
        "transport_name": "gh-p3", "external_ref": "issue#99", "delivery_state": "DELIVERED",
        "created_at": _clock(), "updated_at": _clock(),
    })
    with pytest.raises(HandoffBusError) as err:
        await pers.publish_agent_ack(
            message_id="msg_gate1", agent_id="agent:CopilotCORD", attempt_id=cl.attempt_id,
        )
    assert err.value.code == "file_exchange_ack_not_enabled"
