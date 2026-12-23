import json
from unittest.mock import AsyncMock

import pytest
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus import handoff_assignment as ha
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from campy.brain.thalamus.handoff_brief import build_dispatch_brief


@pytest.fixture
async def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(ha, "CATALOG", tmp_path / "catalog.json")
    ha.CATALOG.write_text(json.dumps({
        "proof": {"domains": ["Data"], "tools": ["complete_handoff"], "text": "Require evidence E17"},
        "edit": {"tools": ["Write"], "text": "Change a file"},
    }))
    db = OxigraphClient()
    try:
        bus = HandoffBus(db)
        bus.allowed_roots = AsyncMock(return_value=["/tmp", "/private/tmp"])
        await bus.set_profile(agent_id="agent:r", runtime="codex", cwd="/tmp",
                              permission_mode="communication_only")
        db.write_node("Plan", dict(plan_id="p", goal="local evidence", created_at=bus.clock()))
        db.write_node("Plan", dict(plan_id="other", goal="private-unrelated", created_at=bus.clock()))
        card = await bus.handoff_to(dict(from_agent="agent:sender", to_agent="agent:r",
                                    plan_id="p", summary="check evidence", expected_action="evaluate"))
        yield bus, card["handoff_id"]
    finally:
        db.close()


async def test_domain_and_skills_in_cli(fixture):
    b, hid = fixture
    await b.set_plan_metadata(plan_id="p", domain="DATA", skills=["proof", "tdd"])
    c = await b.claim(hid, runtime="codex")
    brief = await build_dispatch_brief(b, hid, lease_token=c.lease_token, assignment=c.assignment)
    assert brief.count("Require evidence E17") == 1
    assert "tdd:" in brief and "campy-memory:" in brief and "local evidence" in brief
    assert hid in c.assignment and "private-unrelated" not in brief
    assert "handoff_status, complete_handoff" in c.assignment and "Write" not in c.assignment


async def test_pull(fixture):
    b, hid = fixture
    await b.set_plan_metadata(plan_id="p", skills=["proof"])
    pull = await b.claim_for_pull(handoff_id=hid, agent_id="agent:r")
    assert "Require evidence E17" in pull["assignment"]
    assert pull["summary"] == "check evidence" and pull["expected_action"] == "evaluate"


@pytest.mark.parametrize("skill,reason", [("../x","unknown_skill"), ("edit","tool_unavailable"),
                                          ("missing","unknown_skill")])
async def test_hold_before_lease(fixture, skill, reason):
    b, hid = fixture
    await b.set_plan_metadata(plan_id="p", skills=[skill])
    with pytest.raises(HandoffBusError, match=reason):
        await b.claim_for_pull(handoff_id=hid, agent_id="agent:r")
    detail = await b.status(handoff_id=hid)
    assert not detail["attempts"] and detail["handoff"]["status"] == "NEEDS_HUMAN"


async def test_metadata_change_during_claim(fixture, monkeypatch):
    b, hid = fixture
    original = b.basis_drift
    async def changed(card):
        await b.set_plan_metadata(plan_id="p", skills=["edit"])
        return await original(card)
    monkeypatch.setattr(b, "basis_drift", changed)
    assert await b.claim(hid) is None
    assert not (await b.status(handoff_id=hid))["attempts"]


async def test_missing_tool(fixture, monkeypatch):
    from campy.brain.thalamus.tools import TOOL_HANDLERS
    b, hid = fixture
    monkeypatch.delitem(TOOL_HANDLERS, "complete_handoff")
    assert await b.claim(hid) is None
    assert (await b.get_handoff(hid))["needs_human_reason"] == "assignment_tool_unavailable"


async def test_required_read_rechecked_after_profile_downgrade(fixture):
    b, _ = fixture
    params = dict(agent_id="agent:r", runtime="codex", cwd="/tmp")
    await b.set_profile(**params, permission_mode="read-only")
    hid = (await b.handoff_to(dict(from_agent="agent:sender", to_agent="agent:r", plan_id="p",
                                   summary="read file", requires_file_read=True)))["handoff_id"]
    await b.set_profile(**params, permission_mode="communication_only")
    assert await b.claim(hid) is None
    assert (await b.get_handoff(hid))["needs_human_reason"] == "assignment_file_read_unavailable"
