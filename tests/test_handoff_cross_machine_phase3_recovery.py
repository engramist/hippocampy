"""Local Phase 3 review probes using isolated Oxigraph and HTTP mocks."""
import asyncio
import json

import httpx
import pytest

from campy.brain.brainstem.handoff_dispatcher import ProcessOps
from campy.brain.brainstem.handoff_sync_worker import RemoteSyncWorker
from campy.brain.hippocampus.graph.oxigraph_client import mint_uri
from tests.test_handoff_cross_machine_phase3 import _make_two_daemons

pytestmark = pytest.mark.asyncio


async def queue_and_publish(work):
    delivery = await work.queue_outbound_handoff(
        handoff_id="hof_origin", plan_id="pln_extra", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Isolated Phase 3 test",
    )
    message_id = delivery["message_id"]
    assert (await work.flush_outbound())["published"] == [message_id]
    return message_id


async def import_pending(work, pers):
    message_id = await queue_and_publish(work)
    assert (await pers.poll_inbound())["imported"] == [message_id]
    handoff_id = pers.get_delivery(message_id)["handoff_id"]
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "PENDING"
    return message_id, handoff_id


async def test_partial_import_before_delivery_node_recovers_same_handoff(tmp_path, monkeypatch):
    server, work, pers, _, receiver_transport = await _make_two_daemons(tmp_path)
    message_id = await queue_and_publish(work)
    upsert = pers._upsert_node

    def fail_delivery_write(table, field, props):
        if table == "RemoteDelivery":
            raise OSError("injected graph write fault")
        return upsert(table, field, props)

    with monkeypatch.context() as patch:
        patch.setattr(pers, "_upsert_node", fail_delivery_write)
        with pytest.raises(OSError, match="graph write fault"):
            await pers.poll_inbound()
    assert not receiver_transport._pending_page_cache
    assert not receiver_transport._page_cache
    assert pers.get_delivery(message_id) is None
    [partial] = await pers.bus.list_handoffs()
    assert (await pers.poll_inbound())["imported"] == [message_id]
    assert pers.get_delivery(message_id)["handoff_id"] == partial["handoff_id"]
    [final] = await pers.bus.list_handoffs()
    assert final["handoff_id"] == partial["handoff_id"]
    assert len(server.comments[1]) == 1


async def test_partial_import_after_delivery_node_repairs_delivery_edge(tmp_path, monkeypatch):
    server, work, pers, _, receiver_transport = await _make_two_daemons(tmp_path)
    message_id = await queue_and_publish(work)
    write_edge = pers.db.write_edge

    def fail_delivery_edge(table, *args, **kwargs):
        if table == "DELIVERED_VIA":
            raise OSError("injected delivery edge fault")
        return write_edge(table, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pers.db, "write_edge", fail_delivery_edge)
        with pytest.raises(OSError, match="delivery edge fault"):
            await pers.poll_inbound()
    assert not receiver_transport._pending_page_cache
    assert not receiver_transport._page_cache
    assert not server.comments[1]
    recovery = await pers.poll_inbound()
    rec = pers.get_delivery(message_id)
    assert rec["receipt_published_at"]
    assert len(server.comments[1]) == 1
    handoff_uri = mint_uri("Handoff", rec["handoff_id"])
    delivery_uri = mint_uri("RemoteDelivery", message_id)
    edge = list(pers.db.execute(
        f"SELECT ?target WHERE {{ <{handoff_uri}> <https://campy.dev/ns#DELIVERED_VIA> ?target . "
        f"FILTER(?target = <{delivery_uri}>) }}"
    ))
    assert edge, f"{recovery=}; sent receipt with missing DELIVERED_VIA edge"


async def test_dispatched_cancel_waits_for_confirmed_stop(tmp_path, monkeypatch):
    _, work, pers, _, _ = await _make_two_daemons(tmp_path)
    message_id, handoff_id = await import_pending(work, pers)
    claim = await pers.bus.claim(handoff_id, runtime="antigravity", session_id=None)
    assert claim
    await pers.bus.gw.run("handoff_bus.record_spawn", {
        "lease_token": claim.lease_token, "pid": 999999, "pgid": 999999,
        "pid_started_at": None, "output_path": "/tmp/mock-process.jsonl",
        "cli_version": "test", "brief_compiled_at": pers.clock(),
    })
    stop_attempts = []

    async def mock_kill(self, pgid, grace_seconds=10.0):
        stop_attempts.append(pgid)
        return len(stop_attempts) > 1

    monkeypatch.setattr(ProcessOps, "kill_group", mock_kill)
    await work.cancel_outbound(message_id)
    first = await pers.poll_inbound_cancellations()
    assert stop_attempts == [999999]
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "DISPATCHED"
    state_after_failure = pers.get_delivery(message_id)["delivery_state"]
    events_after_failure = len(pers.list_events(message_id))
    retried = await pers.poll_inbound_cancellations(unconditional=True)
    assert (state_after_failure, first["cancelled"], events_after_failure, stop_attempts) == (
        "DELIVERED", [], 0, [999999, 999999]
    )
    assert retried["cancelled"] == [message_id]
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "CANCELLED"


async def test_pending_cancel_recovers_after_local_state_committed(tmp_path, monkeypatch):
    _, work, pers, _, _ = await _make_two_daemons(tmp_path)
    message_id, handoff_id = await import_pending(work, pers)
    await work.cancel_outbound(message_id)
    upsert = pers._upsert_node

    def fail_delivery_cancel(table, field, props):
        if table == "RemoteDelivery" and props.get("delivery_state") == "CANCELLED":
            raise OSError("injected cancellation persistence fault")
        return upsert(table, field, props)

    with monkeypatch.context() as patch:
        patch.setattr(pers, "_upsert_node", fail_delivery_cancel)
        with pytest.raises(OSError, match="cancellation persistence fault"):
            await pers.poll_inbound_cancellations()
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "CANCELLED"
    retried = await pers.poll_inbound_cancellations()
    assert [event["event_type"] for event in pers.list_events(message_id)] == ["cancel"]
    assert pers.get_delivery(message_id)["delivery_state"] == "CANCELLED", retried


async def test_repeat_cancel_does_not_publish_duplicate_event(tmp_path):
    server, work, pers, _, _ = await _make_two_daemons(tmp_path)
    message_id, handoff_id = await import_pending(work, pers)
    await work.cancel_outbound(message_id)
    await work.cancel_outbound(message_id)
    got = await pers.poll_inbound_cancellations()
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "CANCELLED"
    assert (len(server.comments[1]), len(pers.list_events(message_id)), got["cancelled"]) == (
        2, 1, [message_id]
    )


async def test_outbound_cancel_offline_recovers_after_reconnect(tmp_path, monkeypatch):
    _, work, pers, sender_transport, _ = await _make_two_daemons(tmp_path)
    message_id, handoff_id = await import_pending(work, pers)

    async def fail_publish(*args, **kwargs):
        raise httpx.ConnectError("mock network unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(sender_transport, "publish_event", fail_publish)
        with pytest.raises(httpx.ConnectError, match="mock network unavailable"):
            await work.cancel_outbound(message_id)
    await RemoteSyncWorker(work).sync_once(force_unconditional=True)
    got = await RemoteSyncWorker(pers).sync_once(force_unconditional=True)
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "CANCELLED", (
        work.get_delivery(message_id)["delivery_state"], got["cancellations"]
    )


async def test_reply_retry_resumes_publication_without_an_extra_remote_handoff(tmp_path, monkeypatch):
    server, work, pers, _, sender_transport = await _make_two_daemons(tmp_path)
    original_id, _ = await import_pending(work, pers)
    reply = await pers.queue_remote_reply(
        original_message_id=original_id, from_agent="agent:Anti-Cord", summary="Local reply"
    )
    envelope = json.loads(reply["envelope_json"])
    assert envelope["reply_to"] == original_id
    assert reply["plan_id"] == "pln_extra"
    publish = sender_transport.publish_envelope

    async def publish_then_disconnect(payload):
        await publish(payload)
        raise httpx.ConnectError("mock lost publish response")

    with monkeypatch.context() as patch:
        patch.setattr(sender_transport, "publish_envelope", publish_then_disconnect)
        flush = await pers.flush_outbound()
    assert not flush["published"]
    assert len(flush["failed"]) == 1
    assert (await pers.flush_outbound())["published"] == [reply["message_id"]]
    assert (await work.poll_inbound())["imported"] == [reply["message_id"]]
    assert (await work.poll_inbound(unconditional=True))["skipped_duplicates"] == [reply["message_id"]]
    assert len(server.issues) == 2
    assert len(await work.bus.list_handoffs()) == 1


async def test_cancel_during_in_flight_publish_remains_effective(tmp_path, monkeypatch):
    _, work, pers, transport, _ = await _make_two_daemons(tmp_path)
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_origin", plan_id="pln_extra", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="In-flight cancel",
    )
    message_id = rec["message_id"]
    publish = transport.publish_envelope
    remote_has_envelope = asyncio.Event()
    allow_publish_to_return = asyncio.Event()

    async def publish_and_block_return(payload):
        ref = await publish(payload)
        remote_has_envelope.set()
        await allow_publish_to_return.wait()
        return ref

    monkeypatch.setattr(transport, "publish_envelope", publish_and_block_return)
    flushing = asyncio.create_task(work.flush_outbound())
    try:
        await asyncio.wait_for(remote_has_envelope.wait(), timeout=2)
        assert (await work.cancel_outbound(message_id))["delivery_state"] == "CANCELLED"
    finally:
        allow_publish_to_return.set()
        await flushing
    await RemoteSyncWorker(pers).sync_once(force_unconditional=True)
    receiver = pers.get_delivery(message_id)
    handoff_status = (await pers.bus.get_handoff(receiver["handoff_id"]))["status"]
    states = (work.get_delivery(message_id)["delivery_state"], receiver["delivery_state"], handoff_status)
    assert states == ("CANCELLED", "CANCELLED", "CANCELLED")


async def test_cancel_after_recipient_ack_still_records_late_conflict(tmp_path):
    _, work, pers, _, _ = await _make_two_daemons(tmp_path)
    message_id, handoff_id = await import_pending(work, pers)
    claim = await pers.bus.claim(handoff_id, runtime="antigravity", session_id=None)
    await pers.bus.complete_handoff({
        "handoff_id": handoff_id, "lease_token": claim.lease_token,
        "outcome": "done", "summary": "Completed before sender saw ACK",
    })
    assert (await pers.publish_completed_acks())["published"] == [message_id]
    assert pers.get_delivery(message_id)["delivery_state"] == "ACKNOWLEDGED"
    await work.cancel_outbound(message_id)
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "COMPLETED"
    assert (await pers.poll_inbound_cancellations())["late_conflicts"] == [message_id]


async def test_routing_failure_retries_failure_event_instead_of_receipt(tmp_path, monkeypatch):
    server, work, pers, _, receiver_transport = await _make_two_daemons(tmp_path)
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_origin", plan_id="pln_extra", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Unknown", summary="Unknown destination",
    )
    message_id = rec["message_id"]
    assert (await work.flush_outbound())["published"] == [message_id]

    async def fail_publish(*args, **kwargs):
        raise httpx.ConnectError("mock failed failure event publish")

    with monkeypatch.context() as patch:
        patch.setattr(receiver_transport, "publish_event", fail_publish)
        with pytest.raises(httpx.ConnectError, match="mock failed failure event publish"):
            await pers.poll_inbound()
    assert pers.get_delivery(message_id)["delivery_state"] == "FAILED"
    assert not server.comments[1]
    await pers.poll_inbound()
    assert not await pers.bus.list_handoffs()
    await work.poll_outbound_events()
    assert work.get_delivery(message_id)["delivery_state"] == "FAILED"


async def test_dispatched_confirmed_stop_is_idempotent_on_repoll(tmp_path, monkeypatch):
    _, work, pers, _, _ = await _make_two_daemons(tmp_path)
    message_id, handoff_id = await import_pending(work, pers)
    claim = await pers.bus.claim(handoff_id, runtime="antigravity", session_id=None)
    await pers.bus.gw.run("handoff_bus.record_spawn", {
        "lease_token": claim.lease_token, "pid": 999999, "pgid": 999999,
        "pid_started_at": None, "output_path": "/tmp/mock-process.jsonl",
        "cli_version": "test", "brief_compiled_at": pers.clock(),
    })
    stop_attempts = []

    async def mock_confirmed_kill(self, pgid, grace_seconds=10.0):
        stop_attempts.append(pgid)
        return True

    monkeypatch.setattr(ProcessOps, "kill_group", mock_confirmed_kill)
    await work.cancel_outbound(message_id)
    assert (await pers.poll_inbound_cancellations())["cancelled"] == [message_id]
    assert (await pers.poll_inbound_cancellations(unconditional=True))["cancelled"] == []
    assert stop_attempts == [999999]
    assert len(pers.list_events(message_id)) == 1
    assert (await pers.bus.get_handoff(handoff_id))["status"] == "CANCELLED"


async def test_cancel_before_first_publish_stays_local(tmp_path):
    server, work, pers, _, _ = await _make_two_daemons(tmp_path)
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_origin", plan_id="pln_extra", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Cancel before publishing",
    )
    message_id = rec["message_id"]
    assert (await work.cancel_outbound(message_id))["delivery_state"] == "CANCELLED"
    assert (await work.flush_outbound())["published"] == []
    assert (await pers.poll_inbound())["imported"] == []
    assert server.issues == []
