"""
web/routes/handoff_board.py -- Handoff Bus Phase 3: the Live Handoff Board.

§7 Phase 3 of docs/superpowers/specs/2026-12-09-deterministic-agent-handoff-
design.md: a read-only view of plans, handoff chains, attempts, freshness and
provenance, plus Retry / Cancel, on the Memory Control Panel at
http://127.0.0.1:7799/handoffs (and as a tab of the panel's page).

Local only, by construction:
- the routes are mounted only when the daemon binds the web server to
  loopback (`[server].bind_host`); a daemon bound elsewhere (with auth) has no
  board at all;
- every request must come from a loopback peer and name a loopback Host
  (DNS-rebinding guard);
- Retry / Cancel also need the `X-Campy-Board: 1` header, which a page on
  another origin cannot send without a CORS preflight the server never
  grants, and a same-origin Origin / Sec-Fetch-Site when the browser sends them.

Retry and Cancel go through the same daemon entry point as the socket's
`handoff_admin.retry|cancel` (the web server runs inside the daemon, beside the
socket), so they keep every Phase 2 rule (retry only from NEEDS_HUMAN, restart
the backstop clock, wake the dispatcher; cancel only from PENDING /
NEEDS_HUMAN). The page itself is static HTML + JS under a strict CSP and
renders agent-written text with textContent only.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from campy.brain.brainstem.handoff_board import (
    DEFAULT_WINDOW_HOURS,
    active_for_agent,
    attach_remote_deliveries,
    attach_session_bindings,
    board_snapshot,
    discover_local_sessions,
    remote_snapshot,
)
from campy.brain.brainstem.handoff_dispatcher import (
    ADMIN_PREFIX,
    DispatcherConfig,
    _json_safe,
    handle_admin_call,
)
from campy.brain.thalamus.handoff_bus import HandoffBus

_logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
BOARD_PAGE = STATIC_DIR / "handoff-board.html"

LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
LOOPBACK_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
BOARD_HEADER = "x-campy-board"

# Strict: no inline script or style, no third-party origin, not frameable by
# other sites. Agent text can't become markup or script on this page.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
API_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _host_name(host_header: str) -> str:
    """The name part of a Host header (`127.0.0.1:7799` -> `127.0.0.1`, `[::1]:7799` -> `[::1]`)."""
    value = (host_header or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[: end + 1] if end != -1 else value
    return value.split(":", 1)[0]


def _check_request(request: Request, *, write: bool) -> None:
    peer = request.client.host if request.client else ""
    if peer not in LOOPBACK_PEERS:
        raise HTTPException(status_code=403, detail="The Handoff Board answers loopback callers only.")
    host = request.headers.get("host", "")
    if _host_name(host) not in LOOPBACK_HOST_NAMES:
        raise HTTPException(status_code=403, detail="The Handoff Board answers 127.0.0.1 or localhost only.")
    if not write:
        return
    if request.headers.get(BOARD_HEADER) != "1":
        raise HTTPException(status_code=403, detail="Board actions need the X-Campy-Board header.")
    origin = request.headers.get("origin")
    if origin is not None and origin.rstrip("/").lower() not in (f"http://{host.lower()}",):
        raise HTTPException(status_code=403, detail="Board actions are same-origin only.")
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        raise HTTPException(status_code=403, detail="Board actions are same-origin only.")


def register_handoff_board_routes(app: FastAPI, db: Any, config: dict | None = None, *,
                                  bind_host: str = "127.0.0.1") -> bool:
    """Mount the board. Returns False (and mounts nothing) unless bound to loopback."""
    if bind_host not in LOOPBACK_BIND_HOSTS:
        _logger.info("Handoff Board not mounted: [server].bind_host=%r is not loopback", bind_host)
        return False
    cfg = config or {}
    settings = DispatcherConfig.from_config(cfg)

    def _bus() -> HandoffBus:
        return HandoffBus(db)

    @app.get("/handoffs", include_in_schema=False)
    async def handoff_board_page(request: Request):
        _check_request(request, write=False)
        if not BOARD_PAGE.exists():
            raise HTTPException(status_code=404, detail="handoff-board.html missing")
        return FileResponse(BOARD_PAGE, media_type="text/html", headers=PAGE_HEADERS)

    @app.get("/api/handoffs/board")
    async def handoff_board_data(request: Request, window_hours: float = DEFAULT_WINDOW_HOURS):
        _check_request(request, write=False)
        window = min(max(float(window_hours), 1.0), 24.0 * 30)
        snapshot = await board_snapshot(_bus(), window_hours=window,
                                        backstop_hours=settings.backstop_hours)
        rem = remote_snapshot(db, config=cfg)
        attach_remote_deliveries(snapshot, rem.get("deliveries") or [])
        from campy.brain.thalamus.review_routes import view
        bus = _bus()
        plans = {plan["plan_id"]: plan for plan in snapshot["plans"]}
        for row in await bus._run("review.context", pid=None, pending=False):
            if row["plan_id"] in plans:
                plan = plans[row["plan_id"]]
                plan["a2a"] = await view(bus, row)
                if plan["a2a"]["state"] in ("completed", "canceled"):
                    plan["open"] = 0
        snapshot["dispatcher_enabled"] = settings.enabled
        snapshot["remote_transport"] = rem.get("transport")
        return JSONResponse(_json_safe(snapshot), headers=API_HEADERS)

    @app.post("/api/handoffs/a2a")
    async def local_review(request: Request):
        """Local text-only A2A subset. Same write protections as the board."""
        _check_request(request, write=True)
        from campy.brain.thalamus import review_routes as reviews
        from campy.brain.thalamus.handoff_bus import HandoffBusError
        from campy.brain.brainstem.handoff_dispatcher import request_wake
        bus = _bus()
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            data = await request.json()
            if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
                raise ValueError("Invalid JSON-RPC request")
            reply["id"] = data["id"]
            if data["method"] == "message/send":
                if not settings.enabled:
                    raise ValueError("Dispatcher disabled")
                row = await reviews.start(bus, data["params"]["message"])
                reply["result"] = await reviews.as_task(bus, row)
                request_wake()
            elif data["method"] == "tasks/get":
                reply["result"] = await reviews.get_task(bus, data["params"]["id"])
            else:
                return JSONResponse({**reply, "error": {"code": -32601, "message": "Unsupported method"}},
                                    headers=API_HEADERS)
        except (ValueError, KeyError, TypeError, AttributeError, HandoffBusError) as exc:
            reply["error"] = {"code": -32602, "message": str(exc)[:200]}
        return JSONResponse(_json_safe(reply), headers=API_HEADERS)

    @app.get("/api/handoffs/active")
    async def handoff_board_active(request: Request, agent: str):
        """The Stop-hook guard's question: what is still open for this agent?"""
        _check_request(request, write=False)
        rows = await active_for_agent(_bus(), agent)
        return JSONResponse(_json_safe({"agent": agent, "handoffs": rows}), headers=API_HEADERS)

    async def _action(request: Request, verb: str, handoff_id: str) -> JSONResponse:
        _check_request(request, write=True)
        params: dict[str, Any] = {"handoff_id": handoff_id}
        if verb == "retry":
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001 - an empty or non-JSON body means no options
                body = {}
            params["reset_rounds"] = bool((body or {}).get("reset_rounds")) if isinstance(body, dict) else False
        result = await handle_admin_call(ADMIN_PREFIX + verb, params, db, config=cfg)
        try:
            from campy.brain.brainstem.activity_log import emit_activity
            emit_activity("tool", config=cfg, method=ADMIN_PREFIX + verb,
                          status="error" if "error" in result else "ok",
                          details={"handoff_admin": verb, "via": "handoff_board", "handoff": handoff_id})
        except Exception:  # observability only
            _logger.debug("handoff board activity emit failed", exc_info=True)
        if "error" in result:
            code = (result.get("error") or {}).get("code")
            status = 404 if code == "handoff_not_found" else 409
            return JSONResponse(result, status_code=status, headers=API_HEADERS)
        return JSONResponse(result, headers=API_HEADERS)

    @app.post("/api/handoffs/{handoff_id}/retry")
    async def handoff_board_retry(handoff_id: str, request: Request):
        return await _action(request, "retry", handoff_id)

    @app.post("/api/handoffs/{handoff_id}/cancel")
    async def handoff_board_cancel(handoff_id: str, request: Request):
        return await _action(request, "cancel", handoff_id)

    @app.post("/api/handoffs/{handoff_id}/stop")
    async def handoff_board_stop(handoff_id: str, request: Request):
        return await _action(request, "stop", handoff_id)

    _DEFAULT_APP_FOR_RUNTIME = {
        "claude": "claude-desktop",
        "codex": "codex-desktop",
        "antigravity": "antigravity",
        "copilot_desktop": "copilot-desktop",
    }

    @app.get("/api/handoffs/runtimes")
    async def handoff_board_runtimes(request: Request, runtime: str = "codex"):
        """Discover installed CLI binaries and their versions for explicit runtime selection."""
        _check_request(request, write=False)
        from campy.brain.brainstem.handoff_dispatcher import discover_runtime_binaries
        bins = discover_runtime_binaries(runtime, path=settings.path)
        return JSONResponse(_json_safe({"runtime": runtime, "binaries": bins}), headers=API_HEADERS)

    @app.get("/api/handoffs/sessions")
    async def handoff_board_sessions(request: Request, runtime: str = "claude", cwd: str | None = None):
        """Discover recent local Claude Code / Codex sessions for the board's session picker."""
        _check_request(request, write=False)
        sessions = discover_local_sessions(runtime, cwd or None)
        return JSONResponse(_json_safe({"runtime": runtime, "cwd": cwd, "sessions": sessions}),
                            headers=API_HEADERS)

    @app.get("/api/handoffs/profiles")
    async def handoff_board_profiles(request: Request):
        """List registered AgentProfiles, their active session bindings, and allowed repo roots."""
        _check_request(request, write=False)
        gw = _bus().gw
        profiles = [dict(r) for r in (await gw.run("handoff_bus.list_agent_profiles") or [])]
        bindings = [dict(r) for r in (await gw.run("handoff_bus.list_active_session_bindings") or [])]
        profiles = attach_session_bindings(profiles, bindings)
        roots = sorted({
            str(r.get("root")).strip()
            for r in (await gw.run("handoff_bus.list_allowed_roots") or [])
            if r.get("root")
        })
        return JSONResponse(_json_safe({"profiles": profiles, "allowed_roots": roots}), headers=API_HEADERS)

    @app.post("/api/handoffs/profiles")
    async def handoff_board_profile_set(request: Request):
        """Create or update an AgentProfile from the local-only board (same guardrails as CLI)."""
        _check_request(request, write=True)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object.")
        raw_tools = body.get("allowed_tools")
        if isinstance(raw_tools, str):
            tools = [t.strip() for t in raw_tools.split(",") if t.strip()]
        elif isinstance(raw_tools, list):
            tools = [str(t).strip() for t in raw_tools if str(t).strip()]
        else:
            tools = []
        for bfield in ("require_linked_session", "remote_exposed", "allow_file_exchange_ack"):
            if bfield in body and body[bfield] is not None and not isinstance(body[bfield], bool):
                return JSONResponse(
                    {"error": {"code": "invalid_field", "message": f"{bfield} must be a boolean."}},
                    status_code=400, headers=API_HEADERS,
                )
        params: dict[str, Any] = {
            "agent_id": (body.get("agent_id") or "").strip(),
            "runtime": (body.get("runtime") or "").strip(),
            "cwd": (body.get("cwd") or "").strip(),
            "permission_mode": (body.get("permission_mode") or "").strip() or None,
            "allowed_tools": tools,
            "max_rounds": int(body["max_rounds"]) if body.get("max_rounds") not in (None, "") else None,
            "max_run_minutes": int(body["max_run_minutes"]) if body.get("max_run_minutes") not in (None, "") else None,
            "default_model": (body.get("default_model") or "").strip() or None,
            "require_linked_session": bool(body.get("require_linked_session")),
            "runtime_bin": (body.get("runtime_bin") or "").strip() or None,
            "remote_exposed": bool(body.get("remote_exposed")),
        }
        if "delivery_mode" in body:
            params["delivery_mode"] = (body.get("delivery_mode") or "").strip() or None
        if "allowed_followup_agents" in body:
            params["allowed_followup_agents"] = body.get("allowed_followup_agents")
        if "allow_file_exchange_ack" in body:
            params["allow_file_exchange_ack"] = body.get("allow_file_exchange_ack")
        result = await handle_admin_call(ADMIN_PREFIX + "profile_set", params, db, config=cfg)
        try:
            from campy.brain.brainstem.activity_log import emit_activity
            emit_activity("tool", config=cfg, method=ADMIN_PREFIX + "profile_set",
                          status="error" if "error" in result else "ok",
                          details={"handoff_admin": "profile_set", "via": "handoff_board",
                                   "agent_id": params["agent_id"]})
        except Exception:
            _logger.debug("handoff board profile_set activity emit failed", exc_info=True)
        if "error" in result:
            return JSONResponse(result, status_code=400, headers=API_HEADERS)
        if "session_id" in body:
            sid = str(body.get("session_id") or "").strip()
            bus = _bus()
            if sid:
                await bus.bind_session(
                    agent_id=params["agent_id"],
                    plan_id=None,
                    session_id=sid,
                    app=_DEFAULT_APP_FOR_RUNTIME.get(params["runtime"], "cli"),
                    runtime=params["runtime"],
                )
            else:
                await bus.unbind_default_session(agent_id=params["agent_id"])
        return JSONResponse(_json_safe(result), headers=API_HEADERS)

    @app.post("/api/handoffs/plans/{plan_id}/metadata")
    async def handoff_board_plan_metadata(plan_id: str, request: Request):
        """Set optional domain label and skills list on a Plan node from the local board."""
        _check_request(request, write=True)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object.")
        raw_skills = body.get("skills")
        if isinstance(raw_skills, str):
            skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
        elif isinstance(raw_skills, list):
            skills = [str(s).strip() for s in raw_skills if str(s).strip()]
        else:
            skills = []
        try:
            res = await _bus().set_plan_metadata(
                plan_id=plan_id,
                domain=(body.get("domain") or "").strip() or None,
                skills=skills,
            )
        except Exception as exc:
            return JSONResponse({"error": {"code": "plan_metadata_error", "message": str(exc)}},
                                status_code=400, headers=API_HEADERS)
        return JSONResponse(_json_safe(res), headers=API_HEADERS)

    @app.post("/api/handoffs/create")
    async def handoff_board_create(request: Request):
        """Create a new Plan (with optional domain & skills) and dispatch a Handoff from the board."""
        _check_request(request, write=True)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object.")

        to_agent = (body.get("to_agent") or "").strip()
        from_agent = (body.get("from_agent") or "human:board").strip()
        summary = (body.get("summary") or "").strip()
        expected_action = (body.get("expected_action") or "").strip() or None
        plan_id = (body.get("plan_id") or "").strip() or None
        goal = (body.get("goal") or "").strip()
        domain = (body.get("domain") or "").strip() or None
        raw_skills = body.get("skills")
        if isinstance(raw_skills, str):
            skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
        elif isinstance(raw_skills, list):
            skills = [str(s).strip() for s in raw_skills if str(s).strip()]
        else:
            skills = []

        if not (to_agent and summary):
            return JSONResponse(
                {"error": {"code": "missing_field", "message": "to_agent and summary are required."}},
                status_code=400, headers=API_HEADERS,
            )

        bus = _bus()
        if not plan_id:
            if not goal:
                goal = summary[:80]
            from campy.brain.hippocampus.graph.oxigraph_client import generate_ulid
            plan_id = f"pln_{generate_ulid()}"
            db.write_node("Plan", {
                "plan_id": plan_id,
                "goal": goal,
                "status": "active",
                "source": "handoff_board",
                "created_at": bus.clock(),
            })
            if domain or skills:
                await bus.set_plan_metadata(plan_id=plan_id, domain=domain, skills=skills)

        try:
            from campy.brain.thalamus.handoff_bus import HandoffBusError
            result = await bus.handoff_to({
                "from_agent": from_agent,
                "to_agent": to_agent,
                "plan_id": plan_id,
                "summary": summary,
                "expected_action": expected_action,
                "requires_file_read": body.get("requires_file_read") is True,
            }, _origin_kind="human_board")
        except HandoffBusError as exc:
            return JSONResponse(exc.to_dict(), status_code=400, headers=API_HEADERS)

        from campy.brain.brainstem.handoff_dispatcher import request_wake
        request_wake()
        return JSONResponse(_json_safe({**result, "plan_id": plan_id, "domain": domain, "skills": skills}),
                            headers=API_HEADERS)

    # ------------------------------------------------------------------
    # Phase 4: Cross-machine board read & local administration endpoints
    # ------------------------------------------------------------------

    def _remote_coordinator():
        from campy.brain.brainstem.handoff_crypto import Ed25519KeyPair
        from campy.brain.brainstem.handoff_transport import InMemoryTransport
        from campy.brain.thalamus.handoff_remote import RemoteHandoffCoordinator
        snap = remote_snapshot(db, config=cfg)
        local = next((i for i in snap["installations"] if i.get("is_local")), None)
        local_id = (local or {}).get("installation_id") or "local-installation"
        local_name = (local or {}).get("display_name") or "This Mac"
        return RemoteHandoffCoordinator(
            db,
            InMemoryTransport(),
            local_installation_id=local_id,
            display_name=local_name,
            key_pair=Ed25519KeyPair.generate(),
            register_local=False,
        )

    @app.get("/api/handoffs/remote")
    async def handoff_board_remote(request: Request):
        """Return graph-backed cross-machine installations, remote agents, deliveries, and transport health."""
        _check_request(request, write=False)
        snap = remote_snapshot(db, config=cfg)
        return JSONResponse(_json_safe(snap), headers=API_HEADERS)

    @app.post("/api/handoffs/remote/installations/{installation_id}/trust")
    async def handoff_board_remote_trust(installation_id: str, request: Request):
        """Update trust state or outbound policy for a known remote Installation in Oxigraph."""
        _check_request(request, write=True)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Expected JSON body.")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object.")
        action = str(body.get("action") or "trust").strip().lower()
        coord = _remote_coordinator()
        try:
            if action == "revoke":
                res = coord.revoke_installation(installation_id)
            else:
                expected_fp = str(body.get("expected_fingerprint") or "").strip()
                if not expected_fp:
                    inst = coord.get_installation(installation_id)
                    expected_fp = str((inst or {}).get("key_fingerprint") or "").strip()
                policy = str(body.get("outbound_policy") or "approve_each").strip()
                res = coord.trust_installation(
                    installation_id,
                    expected_fingerprint=expected_fp,
                    outbound_policy=policy,
                )
        except Exception as exc:
            code = getattr(exc, "code", "trust_update_failed")
            return JSONResponse({"error": {"code": code, "message": str(exc)}},
                                status_code=400, headers=API_HEADERS)
        return JSONResponse(_json_safe(res), headers=API_HEADERS)

    @app.post("/api/handoffs/remote/deliveries/{message_id}/approve")
    async def handoff_board_remote_approve(message_id: str, request: Request):
        """Approve an AWAITING_APPROVAL outbound RemoteDelivery so the sync worker can publish it."""
        _check_request(request, write=True)
        coord = _remote_coordinator()
        try:
            res = coord.approve_outbound(message_id)
        except Exception as exc:
            code = getattr(exc, "code", "approve_failed")
            status = 404 if code == "delivery_not_found" else 400
            return JSONResponse({"error": {"code": code, "message": str(exc)}},
                                status_code=status, headers=API_HEADERS)
        return JSONResponse(_json_safe(res), headers=API_HEADERS)

    @app.post("/api/handoffs/remote/deliveries/{message_id}/cancel")
    async def handoff_board_remote_cancel(message_id: str, request: Request):
        """Cancel an outbound RemoteDelivery locally in Oxigraph."""
        _check_request(request, write=True)
        coord = _remote_coordinator()
        try:
            res = await coord.cancel_outbound(message_id, reason="cancelled_from_board")
        except Exception as exc:
            code = getattr(exc, "code", "cancel_failed")
            status = 404 if code == "delivery_not_found" else 400
            return JSONResponse({"error": {"code": code, "message": str(exc)}},
                                status_code=status, headers=API_HEADERS)
        return JSONResponse(_json_safe(res), headers=API_HEADERS)

    return True
