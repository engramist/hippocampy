"""Independent local restart and cancellation tests. Mocked transport only."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

import httpx
import pytest

from campy.brain.brainstem.handoff_file_exchange import CopilotDesktopAdapter
from campy.brain.brainstem.handoff_file_exchange_driver import FileExchangeDriver
from campy.brain.brainstem.handoff_sync_worker import RemoteSyncWorker
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_bus import HandoffBus
from tests.test_handoff_cross_machine_phase3 import _make_two_daemons



import asyncio
import gc
from tests.test_handoff_cross_machine_phase3_recovery import import_pending

pytestmark = pytest.mark.asyncio


async def fixture(tmp_path):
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
    sid = "session-one"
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

    return bus, driver1, hid, exchange_root


def write_response(root):
    path, = root.glob("*/*/*/request.json")
    req = json.loads(path.read_text())
    response = {k: req[k] for k in ("schema_version","handoff_id","attempt_id","delivery_id","session_id","challenge")}
    response.update(
        agent_id=req["to_agent"], outcome="done", response_kind="work",
        summary="Completed bounded work for Q5OKNJ; handing off to CORD", next_agent="agent:CORD",
    )
    (path.parent / "response.json").write_text(json.dumps(response))
    (path.parent / "response.ready").touch()


async def test_real_reopen(tmp_path):
    bus, driver, hid, root = await fixture(tmp_path)
    assert (await driver.dispatch_pending())["exported"] == [hid]
    bus.db.close()
    del driver, bus
    gc.collect()
    write_response(root)
    bus = HandoffBus(OxigraphClient(str(tmp_path / "ox")))
    driver = FileExchangeDriver(bus, CopilotDesktopAdapter(root, require_ready=True))
    assert (await driver.poll_active())["completed"] == [hid]
    assert not (await driver.poll_active())["completed"]
    assert (await bus.get_handoff(hid))["follow_up_handoff_id"]


async def test_relinked_before_reply(tmp_path):
    bus, driver, hid, root = await fixture(tmp_path)
    assert (await driver.dispatch_pending())["exported"] == [hid]
    await bus.bind_session(agent_id="agent:CopilotCORD", plan_id=None, session_id="session-two",
                           app="copilot-desktop", runtime="copilot_desktop")
    assert (await bus.session_binding("agent:CopilotCORD","pln_5b"))["session_id"] == "session-two"
    write_response(root)
    await driver.poll_active()
    h = await bus.get_handoff(hid)
    assert (h["status"], bool(h.get("follow_up_handoff_id"))) == ("NEEDS_HUMAN", False)


async def test_interrupted_after_export(tmp_path, monkeypatch):
    bus, driver, hid, root = await fixture(tmp_path)
    original = driver.adapter.export_request
    def interrupt(ctx):
        original(ctx)
        raise asyncio.CancelledError()
    with monkeypatch.context() as mp:
        mp.setattr(driver.adapter, "export_request", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await driver.dispatch_pending()
    write_response(root)
    restarted = FileExchangeDriver(bus, CopilotDesktopAdapter(root, require_ready=True))
    await restarted.tick()
    status = (await bus.get_handoff(hid))["status"]
    active = await bus.gw.run("handoff_bus.list_active_file_exchanges")
    assert status in ("NEEDS_HUMAN","COMPLETED") or active, (status, len(active or []))


async def test_issue_accepted_then_task_interrupted(tmp_path, monkeypatch):
    server, sender, receiver, transport, _ = await _make_two_daemons(tmp_path)
    rec = await sender.queue_outbound_handoff(handoff_id="hof_origin",plan_id="pln_x",
        from_agent="agent:GPTCORD",to_global_agent="personal-mac/agent:Anti-Cord",summary="Test")
    mid = rec["message_id"]
    publish = transport.publish_envelope
    async def interrupt(payload):
        await publish(payload)
        raise asyncio.CancelledError()
    with monkeypatch.context() as mp:
        mp.setattr(transport, "publish_envelope", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await sender.flush_outbound()
    assert len(server.issues) == 1
    await sender.cancel_outbound(mid)
    for _ in range(2):
        for d in (sender, receiver):
            await RemoteSyncWorker(d).sync_once(force_unconditional=True)
    incoming = receiver.get_delivery(mid)
    local = await receiver.bus.get_handoff(incoming["handoff_id"])
    assert local["status"] == "CANCELLED", (sender.get_delivery(mid)["delivery_state"], local["status"])


async def test_lost_comment_and_read_timeout(tmp_path, monkeypatch):
    server, sender, receiver, transport, _ = await _make_two_daemons(tmp_path)
    mid, hid = await import_pending(sender, receiver)
    before = len(server.comments[1])
    publish = transport.publish_event
    async def lost(*a, **kw):
        await publish(*a, **kw)
        raise httpx.ReadTimeout("comment accepted")
    async def offline(*a, **kw):
        raise httpx.ReadTimeout("read unavailable")
    with monkeypatch.context() as mp:
        mp.setattr(transport, "publish_event", lost)
        with pytest.raises(httpx.ReadTimeout):
            await sender.cancel_outbound(mid)
    with monkeypatch.context() as mp:
        mp.setattr(transport, "poll_events", offline)
        await sender.flush_outbound()
    await sender.flush_outbound()
    count = len(server.comments[1]) - before
    assert count == 1

async def test_mode_disabled_before_response(tmp_path):
    bus, driver, hid, root = await fixture(tmp_path)
    assert (await driver.dispatch_pending())["exported"] == [hid]
    await bus.set_profile(
        agent_id="agent:CopilotCORD", runtime="copilot_desktop", cwd=str(tmp_path / "repo"),
        permission_mode="communication_only", require_linked_session=True,
        delivery_mode="desktop_mcp_pull", allowed_followup_agents=["agent:CORD"],
    )
    assert (await bus.get_profile("agent:CopilotCORD"))["delivery_mode"] == "desktop_mcp_pull"
    write_response(root)
    await driver.poll_active()
    h = await bus.get_handoff(hid)
    assert (h["status"], bool(h.get("follow_up_handoff_id"))) == ("NEEDS_HUMAN", False)
