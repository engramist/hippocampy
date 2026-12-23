"""Phase 5B: Graph-backed FileExchangeDriver for sandboxed desktop runtimes (Copilot Desktop).

Connects `HandoffBus` (Oxigraph) to `FileExchangeAdapter` (`CopilotDesktopAdapter`) with zero
shadow stores:
- Claims pending handoffs in Oxigraph and retains `lease_token` strictly inside the graph.
- Persists `exchange_dir` and `hash_challenge(challenge)` on `HandoffAttempt`; the raw
  challenge is used only for the initial `export_request()` write.
- Reconstructs `FileExchangeContext` from Oxigraph on every poll (including after daemon
  restart), checks directory presence and attempt expiry, validates responses via
  `adapter.poll_response()`, conditionally completes the lease once in Oxigraph with
  `completion_source="file_exchange_correlated"` or `"file_exchange_supervised"`, and cleans up.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import json
import logging
import os
from pathlib import Path
from typing import Any

from campy.brain.brainstem.handoff_file_exchange import (
    FileExchangeAdapter,
    FileExchangeContext,
    FileExchangeError,
    FileExchangeRequestTooLarge,
    generate_challenge,
    hash_challenge,
    is_bare_receipt_only,
    is_connectivity_check,
)
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError

_logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_dt(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=UTC)
    if not val:
        return None
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _parse_allowlist(raw: Any) -> frozenset[str]:
    if not raw:
        return frozenset()
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(str(x).strip() for x in raw if str(x).strip())
    try:
        parsed = json.loads(str(raw))
    except Exception:
        return frozenset()
    if not isinstance(parsed, list):
        return frozenset()
    return frozenset(str(x).strip() for x in parsed if str(x).strip())


class FileExchangeDriver:
    """Stateless, Oxigraph-backed driver for `desktop_file_exchange` profiles."""

    def __init__(
        self,
        bus: HandoffBus,
        adapter: FileExchangeAdapter,
        *,
        clock: Callable[[], datetime] = _utcnow,
        default_ttl_seconds: int = 1800,
    ) -> None:
        self.bus = bus
        self.adapter = adapter
        self.clock = clock
        self.default_ttl_seconds = max(60, int(default_ttl_seconds))

    async def dispatch_pending(self) -> dict[str, Any]:
        """Claim dispatchable PENDING handoffs for `desktop_file_exchange` profiles matching
        `adapter.runtime` and export isolated request envelopes.

        Shares dispatch eligibility (`handoff_bus.list_dispatchable` honoring `dispatch_after`)
        and the live-parent gate (`handoff_bus.list_live_processes`) with `HandoffDispatcher`.
        """
        exported: list[str] = []
        blocked: list[dict[str, str]] = []
        now_tick = self.clock()
        pending = await self.bus.gw.run("handoff_bus.list_dispatchable", {"now": now_tick}) or []
        live_rows = await self.bus.gw.run("handoff_bus.list_live_processes", {}) or []
        live_handoffs = {r.get("handoff_id") for r in live_rows if r.get("handoff_id")}
        for h in pending:
            hid = str(h.get("handoff_id") or "")
            to_agent = str(h.get("to_agent") or "")
            if not hid or not to_agent:
                continue
            profile = await self.bus.get_profile(to_agent)
            if not profile:
                continue
            if profile.get("runtime") != self.adapter.runtime:
                continue
            if profile.get("delivery_mode") != "desktop_file_exchange":
                continue

            full_ho = await self.bus.get_handoff(hid) or h
            # Live-parent gate: never export a child request before parent CLI process exits
            # and completes post-exit session verification.
            parent_hid = full_ho.get("reply_to_handoff_id") or h.get("reply_to_handoff_id")
            if parent_hid and parent_hid in live_handoffs:
                continue
            plan_id = str(full_ho.get("plan_id") or "")
            binding = await self.bus.session_binding(to_agent, plan_id)
            sid = str((binding or {}).get("session_id") or "").strip()
            if not sid or profile.get("session_state") == "relink_required":
                await self.bus.fail_to_needs_human(hid, "file_exchange_session_missing")
                blocked.append({"handoff_id": hid, "reason": "file_exchange_session_missing"})
                continue

            now = self.clock()
            claim = await self.bus.claim(
                hid,
                runtime=self.adapter.runtime,
                session_id=sid,
                lease_seconds=self.default_ttl_seconds,
            )
            if claim is None:
                continue

            challenge = generate_challenge()
            ch_hash = hash_challenge(challenge)
            expires_at = _parse_dt(getattr(claim, "lease_expires_at", None)) or (
                now + timedelta(seconds=self.default_ttl_seconds)
            )
            allowlist = _parse_allowlist(profile.get("allowed_followup_agents_json"))
            ctx = FileExchangeContext(
                agent_id=to_agent,
                handoff_id=hid,
                attempt_id=claim.attempt_id,
                delivery_id=plan_id or hid,
                session_id=sid,
                expires_at=expires_at,
                from_agent=str(full_ho.get("from_agent") or ""),
                summary=str(full_ho.get("summary") or ""),
                expected_action=str(full_ho.get("expected_action") or ""),
                capability=str(profile.get("permission_mode") or "communication_only"),
                created_at=now,
                challenge=challenge,
                challenge_hash=ch_hash,
                allowed_followup_agents=allowlist,
                active=True,
                assignment=getattr(claim, "assignment", ""),
            )
            expected_dir = ""
            if hasattr(self.adapter, "exchange_root"):
                expected_dir = os.path.realpath(
                    str(Path(self.adapter.exchange_root) / to_agent / hid / claim.attempt_id)
                )
            try:
                # Persist verifier & expected directory BEFORE exposing request.json so an
                # interruption (e.g. CancelledError) after export is still discoverable on restart.
                await self.bus.gw.run("handoff_bus.record_file_exchange", {
                    "lease_token": claim.lease_token,
                    "exchange_dir": expected_dir,
                    "challenge_hash": ch_hash,
                })
                req_path = self.adapter.export_request(ctx)
                actual_dir = os.path.realpath(str(req_path.parent))
                if actual_dir != expected_dir:
                    await self.bus.gw.run("handoff_bus.record_file_exchange", {
                        "lease_token": claim.lease_token,
                        "exchange_dir": actual_dir,
                        "challenge_hash": ch_hash,
                    })
                exported.append(hid)
            except Exception as exc:
                _logger.warning("FileExchange export failed for %s: %s", hid, exc)
                reason = ("file_exchange_request_too_large" if isinstance(exc, FileExchangeRequestTooLarge)
                          else "file_exchange_export_failed")
                try:
                    self.adapter.cleanup(ctx)
                except Exception:
                    pass
                await self.bus.end_attempt(
                    claim.lease_token,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason=reason,
                    exit_class="failed_permanent",
                )
                blocked.append({"handoff_id": hid, "reason": reason})
        return {"exported": exported, "blocked": blocked}

    async def poll_active(self) -> dict[str, Any]:
        """Poll active Oxigraph-backed file-exchange attempts (restart-safe; zero in-memory state)."""
        completed: list[str] = []
        waiting: list[str] = []
        failed: list[dict[str, str]] = []
        rows = await self.bus.gw.run("handoff_bus.list_active_file_exchanges") or []
        now = self.clock()

        for row in rows:
            if row.get("runtime") != self.adapter.runtime:
                continue
            hid = str(row.get("handoff_id") or "")
            aid = str(row.get("attempt_id") or "")
            token = str(row.get("lease_token") or "")
            to_agent = str(row.get("to_agent") or "")
            sid = str(row.get("session_id_in") or "")
            ch_hash = str(row.get("challenge_hash") or "")
            stored_dir = str(row.get("exchange_dir") or "")
            plan_id = str(row.get("plan_id") or "")
            expires_at = _parse_dt(row.get("lease_expires_at")) or (now + timedelta(seconds=60))
            profile = await self.bus.get_profile(to_agent)
            allowlist = _parse_allowlist(
                (profile or {}).get("allowed_followup_agents_json")
                if profile is not None
                else row.get("allowed_followup_agents_json")
            )

            ctx = FileExchangeContext(
                agent_id=to_agent,
                handoff_id=hid,
                attempt_id=aid,
                delivery_id=plan_id or hid,
                session_id=sid,
                expires_at=expires_at,
                from_agent=str(row.get("from_agent") or ""),
                summary=str(row.get("summary") or ""),
                expected_action=str(row.get("expected_action") or ""),
                capability=str((profile or {}).get("permission_mode") or row.get("permission_mode") or "communication_only"),
                challenge=None,
                challenge_hash=ch_hash,
                allowed_followup_agents=allowlist,
                active=True,
            )

            # Re-verify current profile delivery_mode & runtime before accepting any file reply
            if (
                not profile
                or profile.get("runtime") != self.adapter.runtime
                or profile.get("delivery_mode") != "desktop_file_exchange"
            ):
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason="file_exchange_mode_disabled",
                    exit_class="failed_permanent",
                )
                failed.append({"handoff_id": hid, "reason": "file_exchange_mode_disabled"})
                continue

            # Re-verify current active session binding for (agent, plan) before consuming lease
            binding = await self.bus.session_binding(to_agent, plan_id)
            current_sid = str((binding or {}).get("session_id") or "").strip()
            if profile.get("session_state") == "relink_required" or not current_sid or current_sid != sid:
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_session_missing",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason="file_exchange_session_changed",
                    exit_class="failed_session_missing",
                )
                failed.append({"handoff_id": hid, "reason": "file_exchange_session_changed"})
                continue

            # Check expiry first
            if expires_at <= now:
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_transient",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason="file_exchange_expired",
                    exit_class="failed_transient",
                )
                failed.append({"handoff_id": hid, "reason": "file_exchange_expired"})
                continue

            # Check that the expected exchange directory still exists on disk (restart recovery check)
            if stored_dir and not Path(stored_dir).is_dir():
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_transient",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason="file_exchange_dir_missing",
                    exit_class="failed_transient",
                )
                failed.append({"handoff_id": hid, "reason": "file_exchange_dir_missing"})
                continue

            try:
                res = self.adapter.poll_response(ctx)
            except FileExchangeError as exc:
                _logger.warning("Invalid file-exchange response for %s: %s", hid, exc)
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason="file_exchange_invalid_response",
                    exit_class="failed_permanent",
                )
                failed.append({"handoff_id": hid, "reason": "file_exchange_invalid_response"})
                continue

            if res is None:
                waiting.append(hid)
                continue

            # Bounded text-only work contract enforcement:
            # 1. No code-review verdicts (approved / changes_requested) via file exchange.
            if res.outcome in ("approved", "changes_requested"):
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason="file_exchange_verdict_not_allowed",
                    exit_class="failed_permanent",
                )
                failed.append({"handoff_id": hid, "reason": "file_exchange_verdict_not_allowed"})
                continue

            # 2. Blocked outcomes always transition to NEEDS_HUMAN with no relay.
            if res.outcome == "blocked":
                reason = "file_exchange_blocked_cannot_relay" if res.next_agent is not None else "file_exchange_blocked"
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason=reason,
                    response_summary=res.summary,
                    exit_class="failed_permanent",
                )
                failed.append({"handoff_id": hid, "reason": reason})
                continue

            # 3. Receipt-only vs explicit work contract:
            #    - Action-free `PING <6-16 UPPER ALNUM>` may complete from a receipt.
            #    - All other cards require explicit `response_kind == "work"` AND substantive
            #      (non-bare-receipt) summary text.
            is_conn = is_connectivity_check(ctx.summary, ctx.expected_action)
            if not is_conn:
                if res.response_kind != "work" or is_bare_receipt_only(res.summary):
                    self._safe_cleanup(ctx)
                    await self.bus.end_attempt(
                        token,
                        attempt_status="failed_permanent",
                        handoff_status="NEEDS_HUMAN",
                        needs_human_reason="file_exchange_receipt_cannot_complete_work",
                        exit_class="failed_permanent",
                    )
                    failed.append({"handoff_id": hid, "reason": "file_exchange_receipt_cannot_complete_work"})
                    continue

            # 4. communication_only peer routing ceiling: a communication_only file-exchange
            #    profile may only relay follow-ups to communication_only peers.
            if res.next_agent is not None and (profile or {}).get("permission_mode") == "communication_only":
                target_prof = await self.bus.get_profile(res.next_agent)
                if not target_prof or target_prof.get("permission_mode") != "communication_only":
                    self._safe_cleanup(ctx)
                    await self.bus.end_attempt(
                        token,
                        attempt_status="failed_permanent",
                        handoff_status="NEEDS_HUMAN",
                        needs_human_reason="file_exchange_followup_permission_exceeded",
                        exit_class="failed_permanent",
                    )
                    failed.append({"handoff_id": hid, "reason": "file_exchange_followup_permission_exceeded"})
                    continue

            # Conditionally consume the active lease once in Oxigraph before routing follow-up
            try:
                complete_payload: dict[str, Any] = {
                    "handoff_id": hid,
                    "lease_token": token,
                    "outcome": res.outcome,
                    "summary": res.summary,
                    "next_agent": res.next_agent,
                }
                if res.next_expected_action:
                    complete_payload["next_expected_action"] = res.next_expected_action
                await self.bus.complete_handoff(
                    complete_payload,
                    completion_source=res.completion_source,
                )
                self._safe_cleanup(ctx)
                completed.append(hid)
            except HandoffBusError as exc:
                _logger.warning("FileExchange completion rejected for %s: %s", hid, exc)
                self._safe_cleanup(ctx)
                await self.bus.end_attempt(
                    token,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    needs_human_reason=f"file_exchange_complete_failed:{exc.code}",
                    exit_class="failed_permanent",
                )
                failed.append({"handoff_id": hid, "reason": exc.code})

        return {"completed": completed, "waiting": waiting, "failed": failed}

    async def tick(self) -> dict[str, Any]:
        """Run one complete dispatch + poll cycle."""
        disp = await self.dispatch_pending()
        polled = await self.poll_active()
        return {"dispatch": disp, "poll": polled}

    def _safe_cleanup(self, ctx: FileExchangeContext) -> None:
        try:
            self.adapter.cleanup(ctx)
        except Exception:
            _logger.debug("FileExchange cleanup ignored error for %s", ctx.handoff_id, exc_info=True)
