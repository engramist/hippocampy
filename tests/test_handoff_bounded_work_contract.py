"""Focused regression tests for the bounded text-only work contract over desktop_file_exchange.

Covers:
1. Explicit response_kind="work" + bounded optional next_expected_action (with challenge scrubbing,
   length cap, and rejection when next_agent is absent).
2. Truthful unverified file provenance on follow-up handoffs (origin_kind="file_exchange_correlated",
   identity_verified=False) vs verified CLI/MCP follow-ups (identity_verified=True).
3. Receipt masquerading as work: omitted response_kind (even with next_agent) and explicit
   response_kind="work" with bare ACK summary both rejected (NEEDS_HUMAN, no follow-up).
4. No verdicts: outcome="approved" / "changes_requested" rejected (file_exchange_verdict_not_allowed).
5. Blocked without relay: outcome="blocked" with next_agent rejected; outcome="blocked" without
   next_agent completes cleanly with no follow-up.
6. communication_only peer routing ceiling: communication_only file-exchange profile cannot relay
   to a workspace-write peer (file_exchange_followup_permission_exceeded).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from campy.brain.brainstem.handoff_dispatcher import HandoffDispatcher
from campy.brain.brainstem.handoff_file_exchange import MAX_NEXT_EXPECTED_ACTION_CHARS
from campy.brain.thalamus.handoff_brief import build_dispatch_brief
from campy.brain.thalamus.handoff_bus import HandoffBus
from tests.test_handoff_phase5c_daemon_integration import _setup_dispatcher_env

pytestmark = pytest.mark.asyncio


def _write_atomic(req_path: Path, payload: dict) -> None:
    tmp = req_path.parent / ".resp.tmp"
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(req_path.parent / "response.json")


async def _dispatch_work_card(bus: HandoffBus, disp: HandoffDispatcher, fx_root: Path, summary: str, expected_action: str):
    ho = await bus.handoff_to({
        "from_agent": "agent:CORD", "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c", "summary": summary, "expected_action": expected_action,
    }, _origin_kind="human_board")
    await disp.tick()
    req_path, = fx_root.glob(f"*/{ho['handoff_id']}/*/request.json")
    req = json.loads(req_path.read_text(encoding="utf-8"))
    return ho["handoff_id"], req_path, req


async def test_bounded_work_explicit_kind_next_expected_action_and_unverified_provenance(tmp_path: Path):
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path, require_ready=False)
    bus = HandoffBus(db, clock=_clock)
    disp = HandoffDispatcher(db, cfg, clock=_clock)

    hid, req_path, req = await _dispatch_work_card(
        bus, disp, fx_root,
        summary="Summarize the two rollback risks in 3 bullets",
        expected_action="Return 3 concise bullets to agent:CORD",
    )
    _write_atomic(req_path, {
        "schema_version": 1,
        "handoff_id": req["handoff_id"],
        "attempt_id": req["attempt_id"],
        "delivery_id": req["delivery_id"],
        "agent_id": req["to_agent"],
        "session_id": req["session_id"],
        "challenge": req["challenge"],
        "outcome": "done",
        "response_kind": "work",
        "summary": "1) Stale cache 2) Partial retry 3) Missing rollback test",
        "next_agent": "agent:CORD",
        "next_expected_action": f"Confirm the 3 bullets (echo {req['challenge']})",
    })
    await disp.tick()
    done = await bus.get_handoff(hid)
    assert done["status"] == "COMPLETED"
    assert done["completion_source"] == "file_exchange_correlated"
    fu = await bus.get_handoff(done["follow_up_handoff_id"])
    assert fu["to_agent"] == "agent:CORD"
    assert fu["origin_kind"] == "file_exchange_correlated"
    assert fu["identity_verified"] is False
    assert "[REDACTED:challenge]" in fu["expected_action"]
    assert req["challenge"] not in fu["expected_action"]

    # Verify compiled brief for the file-exchange follow-up keeps payload quoted and emits
    # daemon-authored bounded text-only instruction with no next_agent / no outside actions.
    brief = await build_dispatch_brief(bus, fu["handoff_id"], lease_token="test-lease")
    assert "Bounded Text-Only File-Exchange Relay" in brief
    assert "NO `next_agent`" in brief
    assert "writer identity not verified" in brief
    assert "> 1) Stale cache 2) Partial retry 3) Missing rollback test" in brief


async def test_receipt_masquerading_as_work_rejected_both_omitted_and_bare_ack(tmp_path: Path):
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path, require_ready=False)
    bus = HandoffBus(db, clock=_clock)
    disp = HandoffDispatcher(db, cfg, clock=_clock)

    # Case A: omitted response_kind even with next_agent set -> rejected
    hid_a, req_a, d_a = await _dispatch_work_card(
        bus, disp, fx_root,
        summary="Draft release checklist",
        expected_action="Return checklist to agent:CORD",
    )
    _write_atomic(req_a, {
        "schema_version": 1,
        "handoff_id": d_a["handoff_id"], "attempt_id": d_a["attempt_id"],
        "delivery_id": d_a["delivery_id"], "agent_id": d_a["to_agent"],
        "session_id": d_a["session_id"], "challenge": d_a["challenge"],
        "outcome": "done",
        "summary": "CopilotCORD ACK received",
        "next_agent": "agent:CORD",
    })
    await disp.tick()
    got_a = await bus.get_handoff(hid_a)
    assert (got_a["status"], got_a["needs_human_reason"], bool(got_a.get("follow_up_handoff_id"))) == (
        "NEEDS_HUMAN", "file_exchange_receipt_cannot_complete_work", False,
    )

    # Case B: explicit response_kind="work" but bare ACK summary -> rejected
    hid_b, req_b, d_b = await _dispatch_work_card(
        bus, disp, fx_root,
        summary="Draft rollback checklist",
        expected_action="Return checklist to agent:CORD",
    )
    _write_atomic(req_b, {
        "schema_version": 1,
        "handoff_id": d_b["handoff_id"], "attempt_id": d_b["attempt_id"],
        "delivery_id": d_b["delivery_id"], "agent_id": d_b["to_agent"],
        "session_id": d_b["session_id"], "challenge": d_b["challenge"],
        "outcome": "done",
        "response_kind": "work",
        "summary": "CopilotCORD ACK Z99K12",
        "next_agent": "agent:CORD",
    })
    await disp.tick()
    got_b = await bus.get_handoff(hid_b)
    assert (got_b["status"], got_b["needs_human_reason"], bool(got_b.get("follow_up_handoff_id"))) == (
        "NEEDS_HUMAN", "file_exchange_receipt_cannot_complete_work", False,
    )


async def test_no_verdicts_blocked_without_relay_and_comm_only_peer_ceiling(tmp_path: Path):
    db, _ox, fx_root, cfg, _clock = await _setup_dispatcher_env(tmp_path, require_ready=False)
    bus = HandoffBus(db, clock=_clock)
    # Register a workspace-write peer and add it to allowed_followup_agents to prove permission ceiling still blocks it
    await bus.set_profile(
        agent_id="agent:CORD", runtime="claude", cwd=str(tmp_path / "repo"),
        permission_mode="communication_only", max_rounds=10,
    )
    await bus.set_profile(
        agent_id="agent:Writer", runtime="claude", cwd=str(tmp_path / "repo"), permission_mode="acceptEdits",
    )
    await bus.set_profile(
        agent_id="agent:CopilotCORD", runtime="copilot_desktop", cwd=str(tmp_path / "repo"),
        permission_mode="communication_only", require_linked_session=True, max_rounds=10,
        delivery_mode="desktop_file_exchange", allowed_followup_agents=["agent:CORD", "agent:Writer"],
    )
    disp = HandoffDispatcher(db, cfg, clock=_clock)

    # 1. Verdict outcome ("approved") rejected
    hid_v, req_v, d_v = await _dispatch_work_card(bus, disp, fx_root, "Review design", "Summarize concerns")
    _write_atomic(req_v, {
        "schema_version": 1, "handoff_id": d_v["handoff_id"], "attempt_id": d_v["attempt_id"],
        "delivery_id": d_v["delivery_id"], "agent_id": d_v["to_agent"],
        "session_id": d_v["session_id"], "challenge": d_v["challenge"],
        "outcome": "approved", "response_kind": "work", "summary": "Looks good to merge",
    })
    await disp.tick()
    got_v = await bus.get_handoff(hid_v)
    assert (got_v["status"], got_v["needs_human_reason"]) == ("NEEDS_HUMAN", "file_exchange_verdict_not_allowed")

    # 2. Blocked WITH next_agent rejected
    hid_br, req_br, d_br = await _dispatch_work_card(bus, disp, fx_root, "Check spec", "Answer question")
    _write_atomic(req_br, {
        "schema_version": 1, "handoff_id": d_br["handoff_id"], "attempt_id": d_br["attempt_id"],
        "delivery_id": d_br["delivery_id"], "agent_id": d_br["to_agent"],
        "session_id": d_br["session_id"], "challenge": d_br["challenge"],
        "outcome": "blocked", "response_kind": "work", "summary": "Need clarification on scope",
        "next_agent": "agent:CORD",
    })
    await disp.tick()
    got_br = await bus.get_handoff(hid_br)
    assert (got_br["status"], got_br["needs_human_reason"], bool(got_br.get("follow_up_handoff_id"))) == (
        "NEEDS_HUMAN", "file_exchange_blocked_cannot_relay", False,
    )

    # 3. Blocked WITHOUT next_agent transitions to NEEDS_HUMAN with no relay and preserves summary
    hid_b, req_b, d_b = await _dispatch_work_card(bus, disp, fx_root, "Check spec 2", "Answer question")
    _write_atomic(req_b, {
        "schema_version": 1, "handoff_id": d_b["handoff_id"], "attempt_id": d_b["attempt_id"],
        "delivery_id": d_b["delivery_id"], "agent_id": d_b["to_agent"],
        "session_id": d_b["session_id"], "challenge": d_b["challenge"],
        "outcome": "blocked", "response_kind": "work", "summary": "Missing context needed from human",
    })
    await disp.tick()
    got_b = await bus.get_handoff(hid_b)
    assert (got_b["status"], got_b["needs_human_reason"], bool(got_b.get("follow_up_handoff_id"))) == (
        "NEEDS_HUMAN", "file_exchange_blocked", False,
    )
    assert got_b["response_summary"] == "Missing context needed from human"

    # 4. communication_only profile relaying to workspace-write peer rejected
    hid_p, req_p, d_p = await _dispatch_work_card(bus, disp, fx_root, "Check routing", "Send to peer")
    _write_atomic(req_p, {
        "schema_version": 1, "handoff_id": d_p["handoff_id"], "attempt_id": d_p["attempt_id"],
        "delivery_id": d_p["delivery_id"], "agent_id": d_p["to_agent"],
        "session_id": d_p["session_id"], "challenge": d_p["challenge"],
        "outcome": "done", "response_kind": "work", "summary": "Handing off to workspace-write agent",
        "next_agent": "agent:Writer",
    })
    await disp.tick()
    got_p = await bus.get_handoff(hid_p)
    assert (got_p["status"], got_p["needs_human_reason"], bool(got_p.get("follow_up_handoff_id"))) == (
        "NEEDS_HUMAN", "file_exchange_followup_permission_exceeded", False,
    )

    # 5. Oversized next_expected_action rejected cleanly
    hid_o, req_o, d_o = await _dispatch_work_card(bus, disp, fx_root, "Check cap", "Send to peer")
    _write_atomic(req_o, {
        "schema_version": 1, "handoff_id": d_o["handoff_id"], "attempt_id": d_o["attempt_id"],
        "delivery_id": d_o["delivery_id"], "agent_id": d_o["to_agent"],
        "session_id": d_o["session_id"], "challenge": d_o["challenge"],
        "outcome": "done", "response_kind": "work", "summary": "Valid summary",
        "next_agent": "agent:CORD",
        "next_expected_action": "x" * (MAX_NEXT_EXPECTED_ACTION_CHARS + 1),
    })
    await disp.tick()
    got_o = await bus.get_handoff(hid_o)
    assert (got_o["status"], got_o["needs_human_reason"], bool(got_o.get("follow_up_handoff_id"))) == (
        "NEEDS_HUMAN", "file_exchange_invalid_response", False,
    )
