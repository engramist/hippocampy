"""Handoff Bus Phase 1 MCP tools: register_agent, handoff_to, complete_handoff, handoff_status.

Thin wrappers over campy.brain.thalamus.handoff_bus.HandoffBus. Every handler
takes `principal` (B315) so the daemon, not the request body, says who called:
`handoff_to` reads `principal.client` and `principal.session_id` for
`origin_kind` and `evidence_ref`. Provenance keys in params (source,
observed_at, identity_verified, basis_* ...) are never read, so a caller
cannot set them (§3.3, §9.1 #10). Refusals come back as
`{"error": {"code", "message"}}` so agents can react to the code (§5).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError


def _json_safe(obj: Any) -> Any:
    """Convert datetimes recursively to ISO strings (daemon socket writer has no custom encoder)."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj

# The only params each tool reads; anything else in the request is ignored.
_HANDOFF_TO_KEYS = ("to_agent", "plan_id", "summary", "expected_action", "artifact_refs",
                    "requires_file_read", "reply_to_handoff_id", "idempotency_key", "from_agent", "lease_token")
_COMPLETE_KEYS = ("handoff_id", "lease_token", "outcome", "summary", "artifact_refs",
                  "reviewed_commit", "next_agent", "next_expected_action")


def _wake_dispatcher() -> None:
    """Phase 2: let the daemon's dispatcher pick up a new PENDING handoff (or a
    NEEDS_HUMAN to notify) now instead of at its next 30s tick."""
    from campy.brain.brainstem.handoff_dispatcher import request_wake
    request_wake()


def _bus(db, config) -> HandoffBus:
    lease = (config or {}).get("handoff_lease_seconds") if isinstance(config, dict) else None
    return HandoffBus(db, lease_seconds=int(lease)) if lease else HandoffBus(db)


async def register_agent(params: dict, db, config: dict, principal=None) -> dict:
    """Set your own role_summary and default session. Runtime, cwd, permissions and
    limits are human-only (`campy handoff profile set`)."""
    try:
        return _json_safe(await _bus(db, config).register_agent(dict(params or {})))
    except HandoffBusError as exc:
        return exc.to_dict()


async def handoff_to(params: dict, db, config: dict, principal=None) -> dict:
    """Hand work to another agent on a plan (PENDING until the dispatcher claims it)."""
    params = params or {}
    try:
        result = await _bus(db, config).handoff_to(
            {k: params[k] for k in _HANDOFF_TO_KEYS if k in params}, principal=principal)
    except HandoffBusError as exc:
        return exc.to_dict()
    _wake_dispatcher()
    return _json_safe(result)


async def claim_handoff(params: dict, db, config: dict, principal=None) -> dict:
    """Claim a PENDING handoff assigned to a Desktop/MCP pull agent (returns a lease_token)."""
    params = params or {}
    try:
        return _json_safe(await _bus(db, config).claim_for_pull(
            handoff_id=params.get("handoff_id") or "",
            agent_id=params.get("agent_id") or "",
            session_id=params.get("session_id"),
        ))
    except HandoffBusError as exc:
        return exc.to_dict()


async def complete_handoff(params: dict, db, config: dict, principal=None) -> dict:
    """Finish the handoff your lease token is for, and optionally pass the work on."""
    params = params or {}
    try:
        result = await _bus(db, config).complete_handoff(
            {k: params[k] for k in _COMPLETE_KEYS if k in params})
    except HandoffBusError as exc:
        return exc.to_dict()
    _wake_dispatcher()
    return _json_safe(result)


async def handoff_status(params: dict, db, config: dict, principal=None) -> dict:
    """Read a plan's handoff chain or one handoff with its attempts (no lease tokens)."""
    params = params or {}
    try:
        return _json_safe(await _bus(db, config).status(plan_id=params.get("plan_id"),
                                                        handoff_id=params.get("handoff_id")))
    except HandoffBusError as exc:
        return exc.to_dict()
