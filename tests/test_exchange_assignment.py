"""Delivery of compiled handoff assignments through the desktop request envelope."""

import json
from types import SimpleNamespace

import pytest

from campy.brain.brainstem.handoff_file_exchange import MAX_REQUEST_BYTES, CopilotDesktopAdapter
from campy.brain.brainstem.handoff_file_exchange_driver import FileExchangeDriver
from campy.brain.thalamus.handoff_bus import HandoffBus
from tests.test_handoff_phase5c_daemon_integration import _setup_dispatcher_env

pytestmark = pytest.mark.asyncio


async def _handoff(tmp_path, monkeypatch, *, summary, expected_action, assignment):
    db, _, exchange_root, _, clock = await _setup_dispatcher_env(tmp_path)
    bus = HandoffBus(db, clock=clock)
    driver = FileExchangeDriver(bus, CopilotDesktopAdapter(exchange_root), clock=clock)
    handoff = await bus.handoff_to({
        "from_agent": "human:board",
        "to_agent": "agent:CopilotCORD",
        "plan_id": "pln_5c",
        "summary": summary,
        "expected_action": expected_action,
    }, _origin_kind="human_board")
    claim = bus.claim

    async def claim_with_assignment(*args, **kwargs):
        result = await claim(*args, **kwargs)
        return SimpleNamespace(**{**vars(result), "assignment": assignment})

    monkeypatch.setattr(bus, "claim", claim_with_assignment)
    return bus, driver, exchange_root, handoff["handoff_id"]


async def test_compiled_assignment_uses_existing_desktop_instruction_field(tmp_path, monkeypatch):
    summary = "ASSIGN ClaudeCORD: Compare the two proposals"
    original = "Include the two fallback options."
    assignment = "Scope: local response only\nEvidence: proposal Δ1\nAcceptance: include both outcomes."
    _, driver, root, handoff_id = await _handoff(
        tmp_path, monkeypatch, summary=summary, expected_action=original, assignment=assignment,
    )

    assert (await driver.dispatch_pending())["exported"] == [handoff_id]

    request, = root.glob(f"*/{handoff_id}/*/request.json")
    wire = json.loads(request.read_bytes())
    assert wire["summary"] == summary
    assert wire["expected_action"] == f"{original}\n\nCompiled handoff assignment\n{assignment}"
    assert wire["capability"] == "communication_only"
    assert "assignment" not in wire
    assert "lease_token" not in wire


async def test_connectivity_request_retains_native_receipt_shape(tmp_path, monkeypatch):
    _, driver, root, handoff_id = await _handoff(
        tmp_path, monkeypatch, summary="PING ABC123", expected_action="", assignment="Package notes",
    )

    assert (await driver.dispatch_pending())["exported"] == [handoff_id]

    request, = root.glob(f"*/{handoff_id}/*/request.json")
    wire = json.loads(request.read_bytes())
    assert wire["summary"] == "PING ABC123"
    assert wire["expected_action"] == ""


async def test_oversized_utf8_assignment_does_not_leave_a_live_attempt(tmp_path, monkeypatch):
    original = "Return the comparison."
    assignment = "🧭" * (MAX_REQUEST_BYTES // 4)
    bus, driver, root, handoff_id = await _handoff(
        tmp_path, monkeypatch, summary="WORK: Compare options", expected_action=original,
        assignment=assignment,
    )

    result = await driver.dispatch_pending()

    reason = "file_exchange_request_too_large"
    assert result["exported"] == []
    assert result["blocked"] == [{"handoff_id": handoff_id, "reason": reason}]
    assert list(root.glob(f"*/{handoff_id}/*/request.json")) == []
    handoff = await bus.get_handoff(handoff_id)
    assert handoff["status"] == "NEEDS_HUMAN"
    assert handoff["needs_human_reason"] == reason
    assert handoff["expected_action"] == original
    assert not await bus.gw.run("handoff_bus.list_active_file_exchanges")
