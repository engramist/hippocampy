"""Phase 1 Cross-Machine Handoffs — Local-Only Foundations Tests.

Tests the full transport abstraction, global identity, Ed25519 trust enrollment/rotation/revocation,
graph-backed Installation/RemoteAgent/RemoteDelivery/RemoteEvent model, per-destination outbound
policies, secret scrubbing, crash-before-save recovery, replay/tamper rejection, and strict
delivery-vs-acknowledgment semantics using two isolated Oxigraph stores over InMemoryTransport.

Zero external repositories, credentials, or network calls.
"""
from __future__ import annotations

import copy
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from campy.brain.brainstem.handoff_crypto import Ed25519KeyPair, verify_signed_payload
from campy.brain.brainstem.handoff_transport import (
    InMemoryTransport,
    TransportConfig,
    format_global_agent_id,
    parse_global_agent_id,
)
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from campy.brain.thalamus.handoff_remote import RemoteHandoffCoordinator


class _Clock:
    def __init__(self) -> None:
        self._now = datetime(2026, 12, 21, 20, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self._now += timedelta(seconds=1)
        return self._now


@pytest.fixture
def two_daemons(tmp_path: Path):
    """Spin up two completely isolated Oxigraph daemons (work-mac & personal-mac)
    sharing only an InMemoryTransport."""
    transport = InMemoryTransport("in_memory_test")
    clock = _Clock()

    work_db = OxigraphClient(str(tmp_path / "work_oxigraph"))
    pers_db = OxigraphClient(str(tmp_path / "personal_oxigraph"))

    # Register local git roots so HandoffBus.set_profile succeeds on each machine
    work_repo = tmp_path / "work_repo"
    pers_repo = tmp_path / "pers_repo"
    work_repo.mkdir()
    pers_repo.mkdir()
    work_db.write_node("MainQuest", {"quest_id": "q-work", "name": "Work", "git_repo_root": str(work_repo)})
    pers_db.write_node("MainQuest", {"quest_id": "q-pers", "name": "Personal", "git_repo_root": str(pers_repo)})

    work_kp = Ed25519KeyPair.load_or_create(tmp_path / "work.key")
    pers_kp = Ed25519KeyPair.load_or_create(tmp_path / "personal.key")

    work = RemoteHandoffCoordinator(
        work_db, transport,
        local_installation_id="work-mac",
        display_name="Work MacBook Pro",
        key_pair=work_kp,
        clock=clock,
    )
    pers = RemoteHandoffCoordinator(
        pers_db, transport,
        local_installation_id="personal-mac",
        display_name="Personal MacBook Pro",
        key_pair=pers_kp,
        clock=clock,
    )
    yield work, pers, transport, work_repo, pers_repo, tmp_path


def test_ed25519_keygen_permissions_and_signing(tmp_path: Path):
    key_path = tmp_path / "keys" / "installation.key"
    kp1 = Ed25519KeyPair.load_or_create(key_path)
    assert (os.stat(key_path).st_mode & 0o777) == 0o600
    kp2 = Ed25519KeyPair.load_or_create(key_path)
    assert kp1.fingerprint == kp2.fingerprint
    assert kp1.public_key_pem == kp2.public_key_pem

    payload = {"message_id": "msg_1", "summary": "Hello cross-machine"}
    sig = kp1.sign_payload(payload)
    signed = {**payload, "signature": sig}
    assert verify_signed_payload(kp1.public_key_pem, signed) is True

    # Tampering invalidates signature
    tampered = {**signed, "summary": "Tampered text"}
    assert verify_signed_payload(kp1.public_key_pem, tampered) is False


def test_global_agent_id_and_transport_config_rejects_raw_tokens():
    gid = format_global_agent_id("work-mac", "agent:GPTCORD")
    assert gid == "work-mac/agent:GPTCORD"
    assert parse_global_agent_id(gid) == ("work-mac", "agent:GPTCORD")

    with pytest.raises(ValueError):
        parse_global_agent_id("agent:GPTCORD")  # missing installation prefix

    cfg_ok = TransportConfig(name="gh-main", host="github.com", repo="owner/campy-handoffs", auth_ref="gh:default")
    cfg_ok.validate()

    cfg_bad = TransportConfig(name="gh-bad", repo="owner/repo", auth_ref="ghp_secret123456")
    with pytest.raises(ValueError, match="Raw GitHub tokens are forbidden"):
        cfg_bad.validate()


@pytest.mark.asyncio
async def test_directory_enrollment_never_auto_trusts_and_rejects_ownership_conflict(two_daemons):
    work, pers, transport, _wr, _pr, _tp = two_daemons

    await pers.publish_local_directory([
        {"agent_id": "agent:Anti-Cord", "display_name": "Anti-Cord", "runtime": "antigravity", "delivery_mode": "desktop_mcp"},
    ])
    res = await work.sync_directories()
    assert res["imported"] == ["personal-mac"]
    assert res["rejected"] == []

    # Discovered installation MUST start untrusted & outbound denied
    inst = work.get_installation("personal-mac")
    assert inst is not None
    assert inst["trusted"] is False
    assert inst["outbound_policy"] == "denied"
    assert work.get_remote_agent("personal-mac/agent:Anti-Cord") is not None

    # Outbound to untrusted installation is denied
    with pytest.raises(HandoffBusError) as exc_info:
        await work.queue_outbound_handoff(
            handoff_id="hof_untrusted",
            plan_id="pln_1",
            from_agent="agent:GPTCORD",
            to_global_agent="personal-mac/agent:Anti-Cord",
            summary="Should be denied",
        )
    assert exc_info.value.code == "destination_untrusted"

    # Conflicting ownership claim (rogue installation advertising work-mac/agent:GPTCORD) is rejected
    rogue_kp = Ed25519KeyPair.generate()
    rogue_doc = {
        "schema_version": 1,
        "installation_id": "rogue-mac",
        "display_name": "Rogue",
        "public_key_pem": rogue_kp.public_key_pem,
        "key_fingerprint": rogue_kp.fingerprint,
        "agents": [{"global_agent_id": "work-mac/agent:GPTCORD", "agent_id": "agent:GPTCORD"}],
    }
    rogue_doc["signature"] = rogue_kp.sign_payload(rogue_doc)
    await transport.publish_directory("rogue-mac", rogue_doc)

    res2 = await pers.sync_directories()
    assert any(r["installation_id"] == "rogue-mac" and r["reason"] == "conflicting_agent_ownership" for r in res2["rejected"])


@pytest.mark.asyncio
async def test_end_to_end_outbound_policy_crash_recovery_and_delivery_vs_ack(two_daemons):
    work, pers, transport, _wr, pers_repo, _tp = two_daemons

    # Register local recipient profile on personal-mac
    await pers.bus.set_profile(agent_id="agent:Anti-Cord", runtime="antigravity", cwd=str(pers_repo))

    # Mutual directory sync & explicit fingerprint-verified trust enrollment
    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Anti-Cord", "runtime": "antigravity"}])
    await work.sync_directories()
    await pers.sync_directories()

    # Wrong fingerprint rejected
    with pytest.raises(HandoffBusError) as bad_fp:
        work.trust_installation("personal-mac", expected_fingerprint="0000deadbeef")
    assert bad_fp.value.code == "fingerprint_mismatch"

    # Trust with default approve_each on work -> personal
    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint)
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")

    # 1. Queue outbound under approve_each -> AWAITING_APPROVAL + secrets scrubbed
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_local_1",
        plan_id="pln_xmac_1",
        from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord",
        summary="Review pilot findings (token PASSWORD=hunter2345 should be scrubbed)",
        expected_action="Acknowledge receipt",
    )
    assert rec["delivery_state"] == "AWAITING_APPROVAL"
    assert "hunter2345" not in rec["envelope_json"]
    mid = rec["message_id"]

    # Flush does not publish while AWAITING_APPROVAL
    fl0 = await work.flush_outbound()
    assert fl0["published"] == []

    # 2. Approve -> QUEUED; simulate sender crash AFTER transport publish BEFORE saving external_ref!
    work.approve_outbound(mid)
    transport.crash_after_publish_before_return = True
    fl1 = await work.flush_outbound()
    assert fl1["published"] == []
    assert len(fl1["failed"]) == 1
    assert await transport.find_envelope_by_message_id(mid) is not None

    # Retry flush recovers existing external_ref WITHOUT duplicating envelope on transport
    fl2 = await work.flush_outbound()
    assert fl2["published"] == [mid]
    assert len(transport._envelopes) == 1
    assert work.get_delivery(mid)["delivery_state"] == "PUBLISHED"

    # 3. Destination polls inbound -> imports local Handoff & publishes delivery_receipt (NOT agent ack!)
    in1 = await pers.poll_inbound()
    assert in1["imported"] == [mid]
    in_rec = pers.get_delivery(mid)
    assert in_rec["delivery_state"] == "DELIVERED"
    assert in_rec["handoff_id"]  # local Handoff created for agent:Anti-Cord

    # Duplicate poll is idempotent (zero duplicate local handoffs)
    in2 = await pers.poll_inbound()
    assert in2["imported"] == []
    assert in2["skipped_duplicates"] == [mid]

    # Sender polls events -> transitions PUBLISHED -> DELIVERED (still NOT ACKNOWLEDGED!)
    ev1 = await work.poll_outbound_events()
    assert len(ev1["processed"]) == 1
    assert work.get_delivery(mid)["delivery_state"] == "DELIVERED"

    # 4. Recipient agent actually executes and publishes signed agent ack
    await pers.publish_agent_ack(
        message_id=mid,
        agent_id="agent:Anti-Cord",
        attempt_id="att_real_1",
        session_id_out="4427e701-7218-44d4-933c-a46663385372",
        outcome="done",
        response_summary="Anti-Cord ACK received!",
    )

    # Inject a tampered event & a late out-of-order delivery_receipt onto the transport
    ext_ref = work.get_delivery(mid)["external_ref"]
    tampered_ev = {
        "schema_version": 1,
        "event_id": "evt_tampered",
        "event_type": "cancel",
        "message_id": mid,
        "source_installation": "personal-mac",
        "signature": "AAAAinvalid==",
    }
    await transport.publish_event(ext_ref, tampered_ev)

    ev2 = await work.poll_outbound_events()
    assert len(ev2["processed"]) == 1
    assert any(r["event_id"] == "evt_tampered" for r in ev2["rejected"])
    assert work.get_delivery(mid)["delivery_state"] == "ACKNOWLEDGED"

    # Re-polling skips already-processed event_ids (idempotent)
    ev3 = await work.poll_outbound_events()
    assert ev3["processed"] == []
    assert len(ev3["skipped_replays"]) >= 2


@pytest.mark.asyncio
async def test_key_rotation_grace_window_and_revocation(two_daemons):
    work, pers, transport, _wr, pers_repo, _tp = two_daemons
    await pers.bus.set_profile(agent_id="agent:Anti-Cord", runtime="antigravity", cwd=str(pers_repo))

    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Anti-Cord", "runtime": "antigravity"}])
    await work.sync_directories()
    await pers.sync_directories()

    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint, outbound_policy="auto")
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")

    # Rotate work-mac key (signed by old key)
    old_kp = work.key_pair
    new_kp = Ed25519KeyPair.generate()
    rot_payload = {
        "installation_id": "work-mac",
        "new_public_key_pem": new_kp.public_key_pem,
        "rotated_at": "2026-12-21T20:10:00Z",
    }
    rot_payload["signature"] = old_kp.sign_payload(rot_payload)
    pers.rotate_installation_key("work-mac", new_public_key_pem=new_kp.public_key_pem, signed_rotation=rot_payload)

    # Message signed by OLD key still verifies during dual-key grace window
    rec_old = await work.queue_outbound_handoff(
        handoff_id="hof_old_key", plan_id="pln_rot", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="In-flight under old key",
    )
    await work.flush_outbound()
    assert (await pers.poll_inbound())["imported"] == [rec_old["message_id"]]

    # Switch work-mac to new key -> also verifies
    work.key_pair = new_kp
    rec_new = await work.queue_outbound_handoff(
        handoff_id="hof_new_key", plan_id="pln_rot", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Signed by rotated key",
    )
    await work.flush_outbound()
    assert (await pers.poll_inbound())["imported"] == [rec_new["message_id"]]

    # Revoke work-mac on personal-mac -> subsequent inbound messages are rejected!
    pers.revoke_installation("work-mac")
    rec_rev = await work.queue_outbound_handoff(
        handoff_id="hof_revoked", plan_id="pln_rot", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="After revocation",
    )
    await work.flush_outbound()
    in_rev = await pers.poll_inbound()
    assert in_rev["imported"] == []
    assert any(r["message_id"] == rec_rev["message_id"] for r in in_rev["rejected"])
