"""MCP tools for #610 (B582) human-in-the-loop certification and conflict review.

Thin wrappers over campy.brain.hippocampus.observations.{certify_node,
list_certified_conflicts, resolve_certified_conflict}. Every handler accepts
`principal=None` (B315).
"""

from __future__ import annotations

from typing import Any

from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.hippocampus.observations import (
    certify_node as _certify_node,
    list_certified_conflicts as _list_certified_conflicts,
    resolve_certified_conflict as _resolve_certified_conflict,
)


async def certify_node_tool(params: dict[str, Any], db: Any, config: dict, principal=None) -> dict[str, Any]:
    """Mark an Observation, Decision, or Constraint as human-certified."""
    params = params or {}
    node_type = (params.get("node_type") or "observation").strip()
    node_id = (params.get("node_id") or "").strip()
    certified_by = (params.get("certified_by") or "user").strip() or "user"
    if not node_id:
        return {"error": "node_id is required", "write_ok": False}
    try:
        res = await _certify_node(get_gateway(db), node_type, node_id, certified_by=certified_by)
    except ValueError as exc:
        return {"error": str(exc), "write_ok": False}
    return {"status": "certified", "write_ok": True, **res}


async def list_certified_conflicts_tool(params: dict[str, Any], db: Any, config: dict, principal=None) -> dict[str, Any]:
    """List automated Observation candidates flagged as conflicting with certified facts."""
    params = params or {}
    status = (params.get("status") or "pending_review").strip() or "pending_review"
    rows = await _list_certified_conflicts(get_gateway(db), status=status)
    return {"status": status, "count": len(rows), "conflicts": rows}


async def resolve_certified_conflict_tool(params: dict[str, Any], db: Any, config: dict, principal=None) -> dict[str, Any]:
    """Record human resolution of a certified-node conflict."""
    params = params or {}
    candidate_oid = (params.get("candidate_oid") or "").strip()
    resolution = (params.get("resolution") or "resolved_keep_certified").strip()
    if not candidate_oid:
        return {"error": "candidate_oid is required", "write_ok": False}
    try:
        res = await _resolve_certified_conflict(get_gateway(db), candidate_oid, resolution=resolution)
    except ValueError as exc:
        return {"error": str(exc), "write_ok": False}
    return {"status": "resolved", "write_ok": True, **res}
