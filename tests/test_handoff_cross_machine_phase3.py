"""Phase 3 Cross-Machine Handoffs — Sync Worker, Bidirectional Replies, Cancellation & Crash Recovery.

All tests run locally with mocked HTTP (`httpx.MockTransport`) — zero external repositories,
zero real credentials, zero live cross-machine publishing.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from campy.brain.brainstem.handoff_crypto import Ed25519KeyPair
from campy.brain.brainstem.handoff_github_transport import GitHubHybridTransport
from campy.brain.brainstem.handoff_sync_worker import RemoteSyncWorker
from campy.brain.brainstem.handoff_transport import TransportConfig
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_remote import RemoteHandoffCoordinator
from tests.test_handoff_github_transport_phase2 import _MockGitHubServer


async def _make_two_daemons(tmp_path: Path):
    server = _MockGitHubServer("owner/campy-handoffs")
    mock_http = httpx.MockTransport(server.handler)
    cfg = TransportConfig(name="gh-p3", host="github.com", repo="owner/campy-handoffs", auth_ref="env:UNUSED")
    gh_work = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=mock_http)
    gh_pers = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=mock_http)

    now = [datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)]
    def _clock():
        now[0] += timedelta(seconds=1)
        return now[0]

    work_db = OxigraphClient(str(tmp_path / "work_ox"))
    pers_db = OxigraphClient(str(tmp_path / "pers_ox"))
    work_repo = tmp_path / "work_repo"
    pers_repo = tmp_path / "pers_repo"
    work_repo.mkdir()
    pers_repo.mkdir()
    work_db.write_node("MainQuest", {"quest_id": "q-w", "name": "W", "git_repo_root": str(work_repo)})
    pers_db.write_node("MainQuest", {"quest_id": "q-p", "name": "P", "git_repo_root": str(pers_repo)})

    work = RemoteHandoffCoordinator(
        work_db, gh_work, local_installation_id="work-mac", display_name="Work Mac",
        key_pair=Ed25519KeyPair.generate(), clock=_clock,
    )
    pers = RemoteHandoffCoordinator(
        pers_db, gh_pers, local_installation_id="personal-mac", display_name="Personal Mac",
        key_pair=Ed25519KeyPair.generate(), clock=_clock,
    )

    await work.bus.set_profile(
        agent_id="agent:GPTCORD", runtime="codex", cwd=str(work_repo),
        permission_mode="communication_only", remote_exposed=True,
    )
    await pers.bus.set_profile(
        agent_id="agent:Anti-Cord", runtime="antigravity", cwd=str(pers_repo),
        permission_mode="communication_only", remote_exposed=True,
    )

    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Anti-Cord", "runtime": "antigravity"}])
    await work.sync_directories()
    await pers.sync_directories()
    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint, outbound_policy="auto")
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")
    return server, work, pers, gh_work, gh_pers


@pytest.mark.asyncio
async def test_sync_worker_bidirectional_relay_and_periodic_unconditional(tmp_path: Path):
    """Full bidirectional relay via RemoteSyncWorker:
    work-mac -> personal-mac -> real recipient execution -> auto publish_completed_acks ->
    work-mac sees ACKNOWLEDGED -> personal-mac queues reply on same plan_id -> work-mac imports reply ->
    work-mac executes & auto-acks -> personal-mac sees ACKNOWLEDGED.
    Also verifies unconditional reconciliation triggers every N ticks.
    """
    _server, work, pers, _gh_work, _gh_pers = await _make_two_daemons(tmp_path)
    w_worker = RemoteSyncWorker(work, unconditional_every_n_polls=3)
    p_worker = RemoteSyncWorker(pers, unconditional_every_n_polls=3)

    # 1. Work Mac queues handoff to Anti-Cord
    rec1 = await work.queue_outbound_handoff(
        handoff_id="hof_w_orig", plan_id="pln_shared_1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Please review Phase 3",
    )
    m1 = rec1["message_id"]

    t1 = await w_worker.sync_once()
    assert t1["unconditional"] is False and t1["outbound"]["published"] == [m1]

    # 2. Personal Mac imports & sends delivery_receipt
    p1 = await p_worker.sync_once()
    assert p1["inbound"]["imported"] == [m1]
    assert p1["acks"]["published"] == []

    t2 = await w_worker.sync_once()
    assert t2["unconditional"] is False
    assert work.get_delivery(m1)["delivery_state"] == "DELIVERED"

    # 3. Anti-Cord claims & completes local handoff
    pers_hid = pers.get_delivery(m1)["handoff_id"]
    c1 = await pers.bus.claim(pers_hid, runtime="antigravity", session_id="383a14eb-3994-40b4-8b43-607bfb8a0317")
    await pers.bus.complete_handoff({
        "handoff_id": pers_hid, "lease_token": c1.lease_token,
        "outcome": "done", "summary": "Anti-Cord ACK Phase 3",
    })

    # Also queue a bidirectional reply back to GPTCORD on the same plan
    rep = await pers.queue_remote_reply(
        original_message_id=m1,
        from_agent="agent:Anti-Cord",
        summary="Returning verified Phase 3 feedback to GPTCORD",
    )
    m2 = rep["message_id"]
    assert rep["plan_id"] == "pln_shared_1"
    assert rep["to_global_agent"] == "work-mac/agent:GPTCORD"

    # 4. Personal Mac tick publishes both the verified ack for m1 AND the outbound reply m2
    p2 = await p_worker.sync_once()
    assert p2["acks"]["published"] == [m1]
    assert p2["outbound"]["published"] == [m2]

    # 5. Work Mac tick #3 triggers unconditional=True, sees ACKNOWLEDGED for m1, and imports reply m2
    t3 = await w_worker.sync_once()
    assert t3["unconditional"] is True
    assert work.get_delivery(m1)["delivery_state"] == "ACKNOWLEDGED"
    assert t3["inbound"]["imported"] == [m2]

    # 6. GPTCORD completes the reply locally -> auto-ack -> Personal Mac sees ACKNOWLEDGED
    work_reply_hid = work.get_delivery(m2)["handoff_id"]
    c2 = await work.bus.claim(work_reply_hid, runtime="codex", session_id="01a1faea-302d-76d0-9a8a-efbd9438bc99")
    await work.bus.complete_handoff({
        "handoff_id": work_reply_hid, "lease_token": c2.lease_token,
        "outcome": "done", "summary": "GPTCORD FINAL ACK",
    })
    await w_worker.sync_once()
    p3 = await p_worker.sync_once()
    assert p3["unconditional"] is True
    assert pers.get_delivery(m2)["delivery_state"] == "ACKNOWLEDGED"


@pytest.mark.asyncio
async def test_cross_machine_cancellation_pending_and_late_after_completion(tmp_path: Path):
    """Verify cross-machine cancellation:
    - Cancelling while recipient is PENDING transitions recipient local Handoff & RemoteDelivery to CANCELLED.
    - Cancelling after recipient already COMPLETED preserves COMPLETED work and flags late_cancel_after_completion.
    """
    _server, work, pers, _gh_work, _gh_pers = await _make_two_daemons(tmp_path)
    w_worker = RemoteSyncWorker(work)
    p_worker = RemoteSyncWorker(pers)

    # Case A: Cancel while recipient is still PENDING
    rec_a = await work.queue_outbound_handoff(
        handoff_id="hof_cancel_a", plan_id="pln_c1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Cancel me while pending",
    )
    mid_a = rec_a["message_id"]
    await w_worker.sync_once()
    await p_worker.sync_once()
    hid_a = pers.get_delivery(mid_a)["handoff_id"]
    assert (await pers.bus.get_handoff(hid_a))["status"] == "PENDING"

    await work.cancel_outbound(mid_a, reason="no_longer_needed")
    assert work.get_delivery(mid_a)["delivery_state"] == "CANCELLED"

    p_res = await p_worker.sync_once()
    assert p_res["cancellations"]["cancelled"] == [mid_a]
    assert (await pers.bus.get_handoff(hid_a))["status"] == "CANCELLED"
    assert pers.get_delivery(mid_a)["delivery_state"] == "CANCELLED"

    # Case B: Cancel arrives after recipient already COMPLETED -> preserve completed work
    rec_b = await work.queue_outbound_handoff(
        handoff_id="hof_cancel_b", plan_id="pln_c2", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Already finished before cancel",
    )
    mid_b = rec_b["message_id"]
    await w_worker.sync_once()
    await p_worker.sync_once()
    hid_b = pers.get_delivery(mid_b)["handoff_id"]
    claim_b = await pers.bus.claim(hid_b, runtime="antigravity", session_id="383a14eb-3994-40b4-8b43-607bfb8a0317")
    await pers.bus.complete_handoff({
        "handoff_id": hid_b, "lease_token": claim_b.lease_token,
        "outcome": "done", "summary": "Completed before remote cancel",
    })
    # Sender cancels before seeing ack
    await work.cancel_outbound(mid_b, reason="sender_timed_out")
    c_res = await pers.poll_inbound_cancellations()
    assert c_res["late_conflicts"] == [mid_b]
    assert (await pers.bus.get_handoff(hid_b))["status"] == "COMPLETED"
    assert pers.get_delivery(mid_b)["last_error"] == "late_cancel_after_completion"


@pytest.mark.asyncio
async def test_crash_after_http_fetch_before_oxigraph_import_never_commits_etag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """GPT Phase 3 question: If the daemon crashes AFTER HTTP retrieval succeeds but BEFORE
    durable Oxigraph import completes, cached transport ETags must NOT be committed so the
    next poll recovers and imports the message cleanly.
    """
    _server, work, pers, _gh_work, gh_pers = await _make_two_daemons(tmp_path)
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_crash_mid", plan_id="pln_crash", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Survive mid-import crash",
    )
    mid = rec["message_id"]
    await work.flush_outbound()

    # Inject a one-shot crash inside bus.handoff_to AFTER HTTP poll_envelopes succeeded
    orig_handoff_to = pers.bus.handoff_to
    crashed = {"done": False}

    async def _crash_once(payload: dict[str, Any]):
        if not crashed["done"]:
            crashed["done"] = True
            raise RuntimeError("simulated daemon crash before Oxigraph commit")
        return await orig_handoff_to(payload)

    monkeypatch.setattr(pers.bus, "handoff_to", _crash_once)

    with pytest.raises(RuntimeError, match="simulated daemon crash"):
        await pers.poll_inbound()

    # Transport ETag cache MUST remain empty after failed import!
    assert gh_pers._page_cache == {}
    assert gh_pers._pending_page_cache == {}
    assert pers.get_delivery(mid) is None

    # Next poll succeeds cleanly and imports the message!
    res = await pers.poll_inbound()
    assert res["imported"] == [mid]
    assert pers.get_delivery(mid)["delivery_state"] == "DELIVERED"
    assert len(gh_pers._page_cache) >= 1
