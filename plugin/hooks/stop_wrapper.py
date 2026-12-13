#!/usr/bin/env python3
"""Handoff Bus Phase 3: Stop-hook guard for dispatched agents.

§7 Phase 3 of docs/superpowers/specs/2026-12-09-deterministic-agent-handoff-
design.md: when an agent the Handoff Bus dispatched is about to end its turn
without calling `complete_handoff`, remind it once.

It does nothing at all unless the run was started by the dispatcher, which
sets CAMPY_HANDOFF_ID / CAMPY_HANDOFF_AGENT / CAMPY_WEB_PORT in the CLI's
environment (`[handoff] stop_hook_guard`, on by default). Then it asks the
daemon's Handoff Board API (`handoff_bus.get_active_for_agent`, loopback only)
whether that handoff is still DISPATCHED. If it is, it answers Claude Code's
Stop hook with `{"decision": "block", "reason": ...}`, which keeps the agent
going for one more turn with the reason as its instruction.

Never loops and never blocks the agent for long:
- Claude Code sets `stop_hook_active` on the Stop that follows a block; the
  guard then lets the agent stop (the dispatcher's exit classification is the
  real safety net: an exit without completion is NEEDS_HUMAN, never success);
- daemon down, board not mounted, timeout, bad JSON: allow the stop, silently;
- stdlib only, so it runs under whatever `python3` the hook finds.

The reason text holds only daemon-written ids, checked against a short
character set before they are echoed.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping

TIMEOUT_S = 3.0
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-:.")


def _safe_id(value: str | None, limit: int = 80) -> str | None:
    text = (value or "").strip()
    if not text or len(text) > limit or any(ch not in _ID_CHARS for ch in text):
        return None
    return text


def fetch_active(agent: str, port: str) -> list[dict] | None:
    """The agent's PENDING / DISPATCHED handoffs, from the local daemon."""
    query = urllib.parse.urlencode({"agent": agent})
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/handoffs/active?{query}", method="GET")
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # fixed loopback URL
        if response.getcode() != 200:
            return None
        data = json.loads(response.read().decode("utf-8"))
    rows = data.get("handoffs") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else None


def reminder(handoff_id: str) -> str:
    return (
        f"Campy Handoff Bus: handoff {handoff_id} is still open, and this run is about to end "
        "without reporting on it. Before you stop, call the campy MCP tool complete_handoff with "
        f"handoff_id {handoff_id}, the lease_token from your brief, an outcome (approved, "
        "changes_requested, done or blocked) and a short summary; approved and changes_requested "
        "also need reviewed_commit. If you can't finish the work, use outcome blocked and say why. "
        "If you already called complete_handoff, you can stop."
    )


def decide(env: Mapping[str, str], hook_input: Mapping,
           fetch: Callable[[str, str], list[dict] | None] = fetch_active) -> dict | None:
    """The hook's answer: a block decision, or None to let the agent stop."""
    handoff_id = _safe_id(env.get("CAMPY_HANDOFF_ID"))
    agent = _safe_id(env.get("CAMPY_HANDOFF_AGENT"))
    if not handoff_id or not agent:
        return None                       # not a dispatched run
    if hook_input.get("stop_hook_active"):
        return None                       # reminded once already this stop
    port = (env.get("CAMPY_WEB_PORT") or "7799").strip()
    if not port.isdigit():
        return None
    try:
        rows = fetch(agent, port)
    except Exception:  # noqa: BLE001 - fail open: never trap an agent because the daemon is away
        return None
    for row in rows or []:
        if isinstance(row, dict) and row.get("handoff_id") == handoff_id and row.get("status") == "DISPATCHED":
            return {"decision": "block", "reason": reminder(handoff_id)}
    return None


def _read_input() -> dict:
    try:
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001
        return {}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def main() -> int:
    decision = decide(os.environ, _read_input())
    if decision:
        print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - a Stop hook must never fail the agent
        raise SystemExit(0) from None
