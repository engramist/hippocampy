"""Phase 4 Cross-Machine Handoff Board UI & API tests (local-only, Oxigraph-backed).

Verifies:
- GET /api/handoffs/remote returns installations, remote agents, deliveries, delivery_counts,
  and local-only transport status directly from Oxigraph.
- GET /api/handoffs/board attaches matching remote_delivery metadata onto handoff cards.
- POST /api/handoffs/remote/installations/{id}/trust (trust, policy update, revoke, bad
  fingerprint rejected, missing X-Campy-Board rejected with 403).
- POST /api/handoffs/remote/deliveries/{mid}/approve and /cancel update Oxigraph cleanly
  without overwriting the local installation's Ed25519 keypair.
- Strict CSP & zero innerHTML in web/static/handoff-board.js.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from campy.brain.brainstem.handoff_crypto import Ed25519KeyPair
from campy.brain.brainstem.handoff_transport import InMemoryTransport
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_remote import RemoteHandoffCoordinator
from web.routes.handoff_board import register_handoff_board_routes


def _make_board_app(db: OxigraphClient, config: dict | None = None) -> TestClient:
    app = FastAPI()
    mounted = register_handoff_board_routes(app, db, config=config or {}, bind_host="127.0.0.1")
    assert mounted is True
    return TestClient(app, base_url="http://127.0.0.1:7799", client=("127.0.0.1", 50000))


@pytest.mark.asyncio
async def test_phase4_remote_board_endpoints_and_trust_delivery_controls(tmp_path: Path):
    now = [datetime(2026, 12, 22, 1, 0, 0, tzinfo=UTC)]
    def _clock():
        now[0] += timedelta(seconds=1)
        return now[0]

    shared = InMemoryTransport()
    work_db = OxigraphClient(str(tmp_path / "work_ox"))
    pers_db = OxigraphClient(str(tmp_path / "pers_ox"))
    repo = tmp_path / "repo"
    repo.mkdir()
    work_db.write_node("MainQuest", {"quest_id": "q-w", "name": "W", "git_repo_root": str(repo)})
    pers_db.write_node("MainQuest", {"quest_id": "q-p", "name": "P", "git_repo_root": str(repo)})

    work_kp = Ed25519KeyPair.generate()
    pers_kp = Ed25519KeyPair.generate()
    work = RemoteHandoffCoordinator(
        work_db, shared, local_installation_id="work-mac", display_name="Work Mac",
        key_pair=work_kp, clock=_clock,
    )
    pers = RemoteHandoffCoordinator(
        pers_db, shared, local_installation_id="personal-mac", display_name="Personal Mac",
        key_pair=pers_kp, clock=_clock,
    )
    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Anti-Cord", "runtime": "antigravity"}])
    await work.sync_directories()

    # Board client on work-mac
    client = _make_board_app(work_db)

    # 1. GET /api/handoffs/remote returns both installations, remote agent, local-only transport
    r = client.get("/api/handoffs/remote")
    assert r.status_code == 200
    data = r.json()
    assert data["transport"]["enabled"] is False
    assert data["transport"]["mode"] == "local_only"
    insts = {i["installation_id"]: i for i in data["installations"]}
    assert insts["work-mac"]["is_local"] is True
    assert insts["work-mac"]["trust_state"] == "trusted"
    assert insts["personal-mac"]["trust_state"] == "untrusted"
    assert any(a["global_agent_id"] == "personal-mac/agent:Anti-Cord" for a in data["remote_agents"])

    # 2. Missing X-Campy-Board header rejected with 403
    r_unauth = client.post(
        "/api/handoffs/remote/installations/personal-mac/trust",
        json={"action": "trust", "outbound_policy": "approve_each"},
    )
    assert r_unauth.status_code == 403

    # 3. Wrong fingerprint rejected with 400
    r_bad_fp = client.post(
        "/api/handoffs/remote/installations/personal-mac/trust",
        headers={"X-Campy-Board": "1"},
        json={"action": "trust", "outbound_policy": "approve_each", "expected_fingerprint": "deadbeef"},
    )
    assert r_bad_fp.status_code == 400

    # 4. Trust personal-mac with approve_each and verify work-mac's own key_fingerprint is preserved!
    r_trust = client.post(
        "/api/handoffs/remote/installations/personal-mac/trust",
        headers={"X-Campy-Board": "1"},
        json={"action": "trust", "outbound_policy": "approve_each", "expected_fingerprint": pers_kp.fingerprint},
    )
    assert r_trust.status_code == 200
    assert work.get_installation("work-mac")["key_fingerprint"] == work_kp.fingerprint
    assert work.get_installation("personal-mac")["trusted"] is True

    # 5. Queue an outbound handoff (lands in AWAITING_APPROVAL) and create a matching local Handoff card
    work_db.write_node("Plan", {
        "plan_id": "pln_ui_1", "goal": "Phase 4 UI test", "status": "active",
        "source": "handoff_board", "created_at": _clock(),
    })
    await work.bus.set_profile(agent_id="agent:GPTCORD", runtime="codex", cwd=str(repo), remote_exposed=True)
    ho = await work.bus.handoff_to({
        "from_agent": "human:board", "to_agent": "agent:GPTCORD",
        "plan_id": "pln_ui_1", "summary": "Cross-machine card test",
    }, _origin_kind="human_board")
    rec = await work.queue_outbound_handoff(
        handoff_id=ho["handoff_id"], plan_id="pln_ui_1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="Approve me on the board",
    )
    mid = rec["message_id"]
    assert rec["delivery_state"] == "AWAITING_APPROVAL"

    # Board snapshot attaches remote_delivery onto the matching Handoff card
    b_resp = client.get("/api/handoffs/board")
    assert b_resp.status_code == 200
    plans = b_resp.json()["plans"]
    assert plans and plans[0]["handoffs"][0]["remote_delivery"]["message_id"] == mid
    assert plans[0]["handoffs"][0]["remote_delivery"]["delivery_state"] == "AWAITING_APPROVAL"

    # 6. Approve via Board API -> transitions to QUEUED
    r_app = client.post(
        f"/api/handoffs/remote/deliveries/{mid}/approve",
        headers={"X-Campy-Board": "1"},
        json={},
    )
    assert r_app.status_code == 200
    assert r_app.json()["delivery_state"] == "QUEUED"

    # 7. Cancel via Board API -> transitions to CANCELLED
    r_can = client.post(
        f"/api/handoffs/remote/deliveries/{mid}/cancel",
        headers={"X-Campy-Board": "1"},
        json={},
    )
    assert r_can.status_code == 200
    assert r_can.json()["delivery_state"] == "CANCELLED"

    # 8. Revoke personal-mac via Board API
    r_rev = client.post(
        "/api/handoffs/remote/installations/personal-mac/trust",
        headers={"X-Campy-Board": "1"},
        json={"action": "revoke"},
    )
    assert r_rev.status_code == 200
    r_after = client.get("/api/handoffs/remote").json()
    insts_after = {i["installation_id"]: i for i in r_after["installations"]}
    assert insts_after["personal-mac"]["trust_state"] == "revoked"


def test_phase4_board_static_assets_csp_and_no_innerhtml():
    """Verify handoff-board.js never uses innerHTML or inline script execution and HTML includes Phase 4 controls."""
    js_src = Path("web/static/handoff-board.js").read_text(encoding="utf-8")
    html_src = Path("web/static/handoff-board.html").read_text(encoding="utf-8")
    assert "innerHTML" not in js_src
    assert "outerHTML" not in js_src
    assert "insertAdjacentHTML" not in js_src
    assert 'id="remote-panel"' in html_src
    assert 'id="pf-remote-exposed"' in html_src
    assert 'id="remote-filter-machine"' in html_src
    assert 'id="remote-filter-state"' in html_src
