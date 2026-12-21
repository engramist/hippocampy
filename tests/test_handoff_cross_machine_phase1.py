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

    # Register local recipient profile on personal-mac (explicitly opted into remote_exposed)
    await pers.bus.set_profile(
        agent_id="agent:Anti-Cord",
        runtime="antigravity",
        cwd=str(pers_repo),
        remote_exposed=True,
    )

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

    # 4. Negative check: publishing agent ack BEFORE recipient pickup/completion MUST fail
    with pytest.raises(HandoffBusError) as pre_ack:
        await pers.publish_agent_ack(
            message_id=mid,
            agent_id="agent:Anti-Cord",
            attempt_id="att_fake_before_pickup",
            session_id_out="4427e701-7218-44d4-933c-a46663385372",
            outcome="done",
            response_summary="Fabricated ack",
        )
    assert pre_ack.value.code == "handoff_not_completed"

    # Recipient agent actually claims and completes the local handoff
    local_hid = in_rec["handoff_id"]
    claim = await pers.bus.claim(
        local_hid,
        runtime="antigravity",
        session_id="4427e701-7218-44d4-933c-a46663385372",
    )
    assert claim is not None
    await pers.bus.complete_handoff({
        "handoff_id": local_hid,
        "lease_token": claim.lease_token,
        "outcome": "done",
        "summary": "Anti-Cord ACK received!",
    })

    # Negative checks after completion: wrong agent, nonexistent attempt, mismatched session
    with pytest.raises(HandoffBusError) as wrong_ag:
        await pers.publish_agent_ack(
            message_id=mid,
            agent_id="agent:Other",
            attempt_id=claim.attempt_id,
            session_id_out="4427e701-7218-44d4-933c-a46663385372",
        )
    assert wrong_ag.value.code == "wrong_agent"

    with pytest.raises(HandoffBusError) as bad_att:
        await pers.publish_agent_ack(
            message_id=mid,
            agent_id="agent:Anti-Cord",
            attempt_id="att_does_not_exist",
            session_id_out="4427e701-7218-44d4-933c-a46663385372",
        )
    assert bad_att.value.code == "attempt_not_found"

    with pytest.raises(HandoffBusError) as bad_sid:
        await pers.publish_agent_ack(
            message_id=mid,
            agent_id="agent:Anti-Cord",
            attempt_id=claim.attempt_id,
            session_id_out="99999999-9999-9999-9999-999999999999",
        )
    assert bad_sid.value.code == "session_id_mismatch"

    # Valid authoritative ack succeeds
    await pers.publish_agent_ack(
        message_id=mid,
        agent_id="agent:Anti-Cord",
        attempt_id=claim.attempt_id,
        session_id_out="4427e701-7218-44d4-933c-a46663385372",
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
    await pers.bus.set_profile(
        agent_id="agent:Anti-Cord",
        runtime="antigravity",
        cwd=str(pers_repo),
        remote_exposed=True,
    )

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


@pytest.mark.asyncio
async def test_missing_unexposed_and_unlinked_destination_profiles_fail_delivery(two_daemons):
    """P0: Missing, unexposed (remote_exposed=False), or relink_required destination profiles
    must NOT emit delivery_receipt/DELIVERED; they record FAILED + delivery_failed event."""
    work, pers, transport, _wr, pers_repo, _tp = two_daemons

    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Missing", "runtime": "antigravity"}])
    await work.sync_directories()
    await pers.sync_directories()
    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint, outbound_policy="auto")
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")

    # 1. Missing profile -> FAILED (destination_agent_not_found), sender sees FAILED not DELIVERED
    r1 = await work.queue_outbound_handoff(
        handoff_id="hof_missing", plan_id="pln_m1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Missing", summary="To missing agent",
    )
    await work.flush_outbound()
    in1 = await pers.poll_inbound()
    assert in1["imported"] == []
    assert any("destination_agent_not_found" in r["reason"] for r in in1["rejected"])
    assert pers.get_delivery(r1["message_id"])["delivery_state"] == "FAILED"
    await work.poll_outbound_events()
    assert work.get_delivery(r1["message_id"])["delivery_state"] == "FAILED"
    assert "destination_agent_not_found" in work.get_delivery(r1["message_id"])["last_error"]

    # 2. Existing profile with remote_exposed=False (default) -> FAILED
    await pers.bus.set_profile(agent_id="agent:Private", runtime="claude", cwd=str(pers_repo), remote_exposed=False)
    r2 = await work.queue_outbound_handoff(
        handoff_id="hof_priv", plan_id="pln_m2", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Private", summary="To private agent",
    )
    await work.flush_outbound()
    in2 = await pers.poll_inbound()
    assert in2["imported"] == []
    assert any("destination_agent_not_remote_exposed" in r["reason"] for r in in2["rejected"])
    await work.poll_outbound_events()
    assert work.get_delivery(r2["message_id"])["delivery_state"] == "FAILED"

    # 3. remote_exposed=True + require_linked_session=True with no bound session -> FAILED
    await pers.bus.set_profile(
        agent_id="agent:PinnedUnbound", runtime="claude", cwd=str(pers_repo),
        remote_exposed=True, require_linked_session=True,
    )
    r3 = await work.queue_outbound_handoff(
        handoff_id="hof_unlinked", plan_id="pln_m3", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:PinnedUnbound", summary="To unlinked pinned agent",
    )
    await work.flush_outbound()
    in3 = await pers.poll_inbound()
    assert in3["imported"] == []
    assert any("destination_agent_relink_required" in r["reason"] for r in in3["rejected"])
    await work.poll_outbound_events()
    assert work.get_delivery(r3["message_id"])["delivery_state"] == "FAILED"


@pytest.mark.asyncio
async def test_legacy_bf05b917_profile_upgrade_preserves_binding_and_defaults_safely(two_daemons):
    """Upgrade migration: legacy AgentProfile written without require_linked_session / remote_exposed
    loads cleanly, defaults safely (blocks remote delivery), and preserves AgentSession on upgrade."""
    from campy.brain.hippocampus.graph.oxigraph_client import mint_uri

    work, pers, transport, _wr, pers_repo, _tp = two_daemons
    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:LegacyCORD", "runtime": "claude"}])
    await work.sync_directories()
    await pers.sync_directories()
    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint, outbound_policy="auto")
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")

    # Write a legacy bf05b917 AgentProfile directly (no require_linked_session, no remote_exposed)
    await pers.bus.gw.run("handoff_bus.upsert_agent_profile", {
        "p": mint_uri("AgentProfile", "agent:LegacyCORD"),
        "w": mint_uri("AgentWorker", "agent:LegacyCORD"),
        "agent_id": "agent:LegacyCORD",
        "runtime": "claude",
        "cwd": str(pers_repo),
        "permission_mode": "communication_only",
        "allowed_tools_json": "[]",
        "max_rounds": 10,
        "max_run_minutes": 15,
        "default_model": None,
        "now": pers.clock(),
    })
    await pers.bus.bind_session(
        agent_id="agent:LegacyCORD",
        plan_id=None,
        session_id="fc696b94-51e7-4f6c-b859-dc164269d356",
        app="claude-desktop",
        runtime="claude",
    )

    legacy = await pers.bus.get_profile("agent:LegacyCORD")
    assert legacy is not None
    assert not legacy.get("require_linked_session")
    assert not legacy.get("remote_exposed")

    # Inbound remote delivery is safely blocked until remote_exposed=True is explicitly configured
    r_pre = await work.queue_outbound_handoff(
        handoff_id="hof_leg1", plan_id="pln_leg1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:LegacyCORD", summary="Before opt-in",
    )
    await work.flush_outbound()
    in_pre = await pers.poll_inbound()
    assert in_pre["imported"] == []
    assert any("destination_agent_not_remote_exposed" in r["reason"] for r in in_pre["rejected"])

    # Upgrade profile in place -> preserves existing AgentSession binding and enables remote delivery
    await pers.bus.set_profile(
        agent_id="agent:LegacyCORD",
        runtime="claude",
        cwd=str(pers_repo),
        permission_mode="communication_only",
        require_linked_session=True,
        remote_exposed=True,
    )
    binding_after = await pers.bus.session_binding("agent:LegacyCORD", "pln_leg2")
    assert binding_after is not None
    assert binding_after["session_id"] == "fc696b94-51e7-4f6c-b859-dc164269d356"

    r_post = await work.queue_outbound_handoff(
        handoff_id="hof_leg2", plan_id="pln_leg2", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:LegacyCORD", summary="After opt-in",
    )
    await work.flush_outbound()
    in_post = await pers.poll_inbound()
    assert in_post["imported"] == [r_post["message_id"]]


@pytest.mark.asyncio
async def test_pinned_auto_wake_ack_requires_process_exit_and_verified_session_out(two_daemons):
    """P0 (GPT review): pinned auto-wake attempt must NOT publish remote ack before process-exit
    reconciliation completes and positively verifies session_id_out == pinned binding."""
    work, pers, transport, _wr, pers_repo, _tp = two_daemons
    pinned_sid = "4427e701-7218-44d4-933c-a46663385372"

    await pers.bus.set_profile(
        agent_id="agent:Anti-Cord", runtime="antigravity", cwd=str(pers_repo),
        require_linked_session=True, remote_exposed=True,
    )
    await pers.bus.bind_session(
        agent_id="agent:Anti-Cord", plan_id=None, session_id=pinned_sid,
        app="antigravity", runtime="antigravity",
    )
    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Anti-Cord", "runtime": "antigravity"}])
    await work.sync_directories()
    await pers.sync_directories()
    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint, outbound_policy="auto")
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")

    rec = await work.queue_outbound_handoff(
        handoff_id="hof_pin1", plan_id="pln_pin1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Pinned auto-wake check",
    )
    mid = rec["message_id"]
    await work.flush_outbound()
    await pers.poll_inbound()

    # Simulate auto-wake spawn (pid recorded) + MCP completion BEFORE process exits
    local_hid = pers.get_delivery(mid)["handoff_id"]
    claim = await pers.bus.claim(local_hid, runtime="antigravity", session_id=pinned_sid)
    await pers.bus.gw.run("handoff_bus.record_spawn", {
        "lease_token": claim.lease_token,
        "pid": 44444,
        "pid_started_at": "2026-12-21T20:00:00Z",
        "pgid": 44444,
        "output_path": "/tmp/fake-agy.jsonl",
        "cli_version": "agy 2.0",
        "brief_compiled_at": pers.clock(),
    })
    await pers.bus.complete_handoff({
        "handoff_id": local_hid,
        "lease_token": claim.lease_token,
        "outcome": "done",
        "summary": "Completed while process still live",
    })

    # 1. Process still running -> MUST fail closed (process_still_running)
    with pytest.raises(HandoffBusError) as exc_live:
        await pers.publish_agent_ack(message_id=mid, agent_id="agent:Anti-Cord", attempt_id=claim.attempt_id)
    assert exc_live.value.code == "process_still_running"

    # 2. Process ended but NO session_id_out emitted -> MUST fail closed (session_id_unverified)
    await pers.bus.gw.run("handoff_bus.mark_process_ended", {"attempt_id": claim.attempt_id, "now": pers.clock()})
    with pytest.raises(HandoffBusError) as exc_missing:
        await pers.publish_agent_ack(message_id=mid, agent_id="agent:Anti-Cord", attempt_id=claim.attempt_id)
    assert exc_missing.value.code == "session_id_unverified"

    # 3. Mismatched session_id_out recorded -> MUST fail closed (session_id_mismatch)
    await pers.bus.gw.run("handoff_bus.record_session_out", {
        "attempt_id": claim.attempt_id,
        "session_id_out": "99999999-9999-9999-9999-999999999999",
    })
    with pytest.raises(HandoffBusError) as exc_mis:
        await pers.publish_agent_ack(message_id=mid, agent_id="agent:Anti-Cord", attempt_id=claim.attempt_id)
    assert exc_mis.value.code == "session_id_mismatch"

    # 4. Positively verified matching session_id_out + process_ended_at -> SUCCEEDS!
    await pers.bus.gw.run("handoff_bus.record_session_out", {
        "attempt_id": claim.attempt_id,
        "session_id_out": pinned_sid,
    })
    await pers.publish_agent_ack(message_id=mid, agent_id="agent:Anti-Cord", attempt_id=claim.attempt_id)
    await work.poll_outbound_events()
    assert work.get_delivery(mid)["delivery_state"] == "ACKNOWLEDGED"
