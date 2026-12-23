"""
campy/brain/brainstem/handoff_board.py -- Handoff Bus Phase 3: the board's data.

The Live Handoff Board (§7 Phase 3, `web/routes/handoff_board.py`) shows, per
plan, the handoff chain, each handoff's attempts, how fresh its context is,
and where it came from. This module turns two registered SPARQL reads
(`handoff_bus.board_handoffs`, `handoff_bus.board_attempts`) into that view.
Every value comes from the graph; the only arithmetic here is "how long ago",
against the daemon clock, so the page does not have to trust the browser's.

Never in the output: lease tokens (neither query selects them), output paths,
pids. Agent-written text (summary, expected action, response) is marked
`quoted` and cut to a length; the page renders it as text, never as markup.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from campy.brain.thalamus.handoff_bus import HandoffBus

OPEN_STATUSES = ("PENDING", "DISPATCHED", "NEEDS_HUMAN")
DEFAULT_WINDOW_HOURS = 72.0
QUOTE_CHARS = 600
NO_PLAN = "(no plan)"

_ATTEMPT_FIELDS = (
    "attempt_no", "attempt_status", "runtime", "session_id_in", "session_id_out", "cli_version",
    "basis_drift", "context_age_s", "exit_code", "exit_class", "started_at", "ended_at",
    "heartbeat_at", "lease_expires_at", "brief_compiled_at", "process_ended_at",
)


def _age_s(now: datetime, then: Any) -> int | None:
    if not isinstance(then, datetime):
        return None
    if then.tzinfo is None and now.tzinfo is not None:
        then = then.replace(tzinfo=now.tzinfo)
    return int((now - then).total_seconds())


def _quote(text: Any) -> dict | None:
    if text in (None, ""):
        return None
    value = str(text)
    cut = len(value) > QUOTE_CHARS
    return {"text": value[:QUOTE_CHARS], "truncated": cut, "quoted": True}


def _short(value: Any, n: int = 12) -> str | None:
    return str(value)[:n] if value else None


def _attempt_view(row: dict, now: datetime) -> dict:
    view = {k: row.get(k) for k in _ATTEMPT_FIELDS}
    view["status"] = view.pop("attempt_status")
    # Phase 2 PLAN #3: a session is busy until its process ends, not until complete_handoff.
    view["process_live"] = row.get("pid") is not None and not row.get("process_ended_at")
    view["heartbeat_age_s"] = _age_s(now, row.get("heartbeat_at"))
    expires = row.get("lease_expires_at")
    view["lease_expires_in_s"] = -_age_s(now, expires) if isinstance(expires, datetime) else None
    return view


def _handoff_view(row: dict, attempts: list[dict], now: datetime, backstop: timedelta) -> dict:
    status = row.get("status")
    pending_age = _age_s(now, row.get("pending_since") or row.get("created_at")) if status == "PENDING" else None
    latest = attempts[-1] if attempts else None
    return {
        "handoff_id": row.get("handoff_id"),
        "status": status,
        "needs_human_reason": row.get("needs_human_reason"),
        "outcome": row.get("outcome"),
        "completion_source": row.get("completion_source"),
        "from_agent": row.get("from_agent"),
        "to_agent": row.get("to_agent"),
        "original_agent": row.get("original_agent"),
        "round_num": row.get("round_num"),
        "round_limit": row.get("round_limit"),
        "reply_to_handoff_id": row.get("reply_to_handoff_id"),
        "follow_up_handoff_id": row.get("follow_up_handoff_id"),
        "created_at": row.get("created_at"),
        "completed_at": row.get("completed_at"),
        "notified_at": row.get("notified_at"),
        "dispatch_after": row.get("dispatch_after"),
        # Agent-written material: shown as quoted text, cut to QUOTE_CHARS.
        "summary": _quote(row.get("summary")),
        "expected_action": _quote(row.get("expected_action")),
        "response_summary": _quote(row.get("response_summary")),
        # §3.3 provenance, every field set by the daemon.
        "provenance": {
            "source": row.get("source"),
            "app": row.get("sender_app") or ("cli" if row.get("origin_kind") == "cli" else None),
            "source_version": row.get("source_version"),
            "origin_kind": row.get("origin_kind"),
            "identity_verified": row.get("identity_verified"),
            "evidence_ref": row.get("evidence_ref"),
            "authority": row.get("authority"),
            "observed_at": row.get("observed_at"),
        },
        # §8 freshness: basis at send, drift seen at claim, verdict check at completion.
        "freshness": {
            "basis_branch": row.get("basis_branch"),
            "basis_commit": _short(row.get("basis_commit")),
            "basis_plan_hash": _short(row.get("basis_plan_hash")),
            "basis_captured_at": row.get("basis_captured_at"),
            "context_age_s": _age_s(now, row.get("basis_captured_at")),
            "basis_drift": (latest or {}).get("basis_drift"),
            "reviewed_commit": _short(row.get("reviewed_commit")),
            "verdict_basis_current": row.get("verdict_basis_current"),
            "pending_age_s": pending_age,
            "backstop_in_s": (int(backstop.total_seconds()) - pending_age) if pending_age is not None else None,
        },
        "attempts": attempts,
        "actions": {
            "retry": status == "NEEDS_HUMAN",
            "cancel": status in ("PENDING", "NEEDS_HUMAN"),
            "stop": status == "DISPATCHED",
        },
    }


def _parse_skills_json(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    try:
        parsed = json.loads(str(raw))
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip() for x in parsed if str(x).strip()]


def assemble_board(handoff_rows: Iterable[dict], attempt_rows: Iterable[dict], *, now: datetime,
                   backstop_hours: float = 24.0, window_hours: float = DEFAULT_WINDOW_HOURS) -> dict:
    """Group handoffs by plan (oldest first within a plan), plans by latest activity."""
    backstop = timedelta(hours=backstop_hours)
    by_handoff: dict[str, list[dict]] = {}
    for a in attempt_rows:
        a = dict(a)
        by_handoff.setdefault(a.get("handoff_id"), []).append(_attempt_view(a, now))
    plans: dict[str, dict] = {}
    counts: dict[str, int] = {}
    for h in handoff_rows:
        h = dict(h)
        hid = h.get("handoff_id")
        view = _handoff_view(h, by_handoff.get(hid, []), now, backstop)
        key = h.get("plan_id") or NO_PLAN
        plan = plans.setdefault(key, {
            "plan_id": h.get("plan_id"),
            "plan_goal": h.get("plan_goal"),
            "domain": (h.get("plan_domain") or "").strip() or None,
            "skills": _parse_skills_json(h.get("plan_skills_json")),
            "open": 0,
            "handoffs": [],
        })
        plan["handoffs"].append(view)
        if view["status"] in OPEN_STATUSES:
            plan["open"] += 1
        counts[view["status"] or "UNKNOWN"] = counts.get(view["status"] or "UNKNOWN", 0) + 1

    def _latest(plan: dict) -> str:
        stamps = [str(x.get("completed_at") or x.get("created_at") or "") for x in plan["handoffs"]]
        return max(stamps) if stamps else ""

    # Plans with open work first; within each group, most recent activity first.
    open_plans = sorted([p for p in plans.values() if p["open"]], key=_latest, reverse=True)
    quiet_plans = sorted([p for p in plans.values() if not p["open"]], key=_latest, reverse=True)
    return {
        "generated_at": now,
        "window_hours": window_hours,
        "backstop_hours": backstop_hours,
        "counts": counts,
        "plans": open_plans + quiet_plans,
    }


async def board_snapshot(bus: HandoffBus, *, now: datetime | None = None,
                         window_hours: float = DEFAULT_WINDOW_HOURS,
                         backstop_hours: float = 24.0) -> dict:
    """Open handoffs plus everything created in the last `window_hours`."""
    now = now or bus.clock()
    since = now - timedelta(hours=window_hours)
    handoffs = await bus.gw.run("handoff_bus.board_handoffs", {"since": since}) or []
    attempts = await bus.gw.run("handoff_bus.board_attempts", {"since": since}) or []
    return assemble_board(handoffs, attempts, now=now, backstop_hours=backstop_hours,
                          window_hours=window_hours)


async def active_for_agent(bus: HandoffBus, agent_id: str) -> list[dict]:
    """`handoff_bus.get_active_for_agent`: ids and states only, for the Stop-hook guard."""
    rows = await bus.gw.run("handoff_bus.get_active_for_agent", {"to_agent": agent_id}) or []
    return [{"handoff_id": r.get("handoff_id"), "status": r.get("status"), "plan_id": r.get("plan_id")}
            for r in rows]


# ---------------------------------------------------------------------------
# Local harness session discovery (read-only; never stores state outside graph)
# ---------------------------------------------------------------------------

def _encode_claude_project_dir(cwd: str) -> str:
    clean = str(cwd).rstrip("/")
    return "".join("-" if ch in "/." else ch for ch in clean)


def _clean_title(text: str, max_len: int = 72) -> str:
    line = " ".join(str(text or "").strip().splitlines()).strip()
    if len(line) > max_len:
        return line[: max_len - 1].rstrip() + "…"
    return line


def _extract_claude_session_title(path: Path) -> tuple[str, str | None]:
    """Read a Claude Code session JSONL for its custom title, summary, or first user prompt."""
    custom_title: str | None = None
    summary: str | None = None
    first_user: str | None = None
    cwd_seen: str | None = None
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            lines: list[str] = []
            for i, line in enumerate(f):
                if i < 40:
                    lines.append(line)
                else:
                    break
        # Also peek at tail for custom-title / summary appended later in the session
        size = path.stat().st_size
        if size > 0:
            with path.open("rb") as fb:
                fb.seek(max(0, size - 16384))
                tail_text = fb.read().decode("utf-8", errors="ignore")
                tail_lines = tail_text.splitlines()[1:] if size > 16384 else tail_text.splitlines()
                lines.extend(tail_lines[-20:])
        for raw in lines:
            raw = raw.strip()
            if not raw or not raw.startswith("{"):
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if not cwd_seen and rec.get("cwd"):
                cwd_seen = str(rec["cwd"])
            rtype = rec.get("type")
            if rtype == "custom-title" and rec.get("customTitle"):
                custom_title = _clean_title(rec["customTitle"])
            elif rtype == "summary" and rec.get("summary"):
                summary = _clean_title(rec["summary"])
            elif rtype == "user" and first_user is None:
                msg = rec.get("message")
                txt = ""
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, str):
                        txt = content
                    elif isinstance(content, list):
                        for item in content:
                            if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                                txt = str(item["text"])
                                break
                txt = txt.strip()
                if txt and not txt.startswith("<local-command") and not txt.startswith("<command-name"):
                    first_user = _clean_title(txt)
    except OSError:
        # Session file disappeared or is unreadable; fall back to default label.
        pass
    title = custom_title or summary or first_user or f"Claude session {path.stem[:8]}"
    return title, cwd_seen


def discover_local_sessions(runtime: str, cwd: str | None = None, *,
                            limit: int = 20, home: Path | None = None) -> list[dict]:
    """Discover recent local Claude Code or Codex sessions on disk (read-only)."""
    base = home or Path.home()
    rt = (runtime or "").strip().lower()
    out: list[dict] = []

    if rt == "claude":
        projects_root = base / ".claude" / "projects"
        if not projects_root.is_dir():
            return []
        candidates: list[Path] = []
        if cwd:
            encoded = _encode_claude_project_dir(cwd)
            # Match against actual directory names under projects_root (no path join on user input).
            for d in projects_root.iterdir():
                if d.is_dir() and d.name == encoded:
                    candidates = [p for p in d.glob("*.jsonl") if p.is_file()]
                    break
        if not candidates and not cwd:
            for d in projects_root.iterdir():
                if d.is_dir():
                    candidates.extend(p for p in d.glob("*.jsonl") if p.is_file())
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in candidates[:limit]:
            title, seen_cwd = _extract_claude_session_title(p)
            mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat()
            out.append({
                "session_id": p.stem,
                "title": title,
                "updated_at": mtime,
                "cwd": seen_cwd or cwd,
            })
        return out

    if rt == "codex":
        index_path = base / ".codex" / "session_index.jsonl"
        if not index_path.is_file():
            return []
        by_id: dict[str, dict] = {}
        try:
            with index_path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    sid = str(rec.get("id") or "").strip()
                    if not sid:
                        continue
                    by_id[sid] = {
                        "session_id": sid,
                        "title": _clean_title(rec.get("thread_name") or f"Codex thread {sid[:8]}"),
                        "updated_at": str(rec.get("updated_at") or ""),
                        "cwd": None,
                    }
        except OSError:
            return []
        rows = sorted(by_id.values(), key=lambda r: r.get("updated_at") or "", reverse=True)
        return rows[:limit]

    if rt == "antigravity":
        db_path = base / ".gemini" / "antigravity" / "conversation_summaries.db"
        if not db_path.is_file():
            return []
        target_uri = f"file://{str(cwd).rstrip('/')}" if cwd else None
        matched: list[dict] = []
        fallback: list[dict] = []
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                cur = con.execute(
                    "SELECT conversation_id, title, preview, last_modified_time, workspace_uris "
                    "FROM conversation_summaries "
                    "WHERE nesting_depth = 0 AND killed = 0 "
                    "ORDER BY last_modified_time DESC LIMIT 200"
                )
                for cid, title, preview, modified, uris_raw in cur.fetchall():
                    cid_s = str(cid or "").strip()
                    if not cid_s:
                        continue
                    try:
                        uris = json.loads(uris_raw) if uris_raw else []
                    except Exception:
                        uris = []
                    norm_uris = [str(u).rstrip("/") for u in uris if isinstance(u, str)]
                    item = {
                        "session_id": cid_s,
                        "title": _clean_title(title or preview or f"Antigravity {cid_s[:8]}"),
                        "updated_at": str(modified or "").replace(" ", "T"),
                        "cwd": norm_uris[0].removeprefix("file://") if norm_uris else cwd,
                    }
                    if target_uri and target_uri in norm_uris:
                        matched.append(item)
                    else:
                        fallback.append(item)
            finally:
                con.close()
        except (sqlite3.Error, OSError):
            # Antigravity summary DB missing, locked, or different schema; degrade cleanly.
            return []
        return (matched if matched else fallback)[:limit]

    if rt == "copilot_desktop":
        from campy.brain.brainstem.copilot_sessions import discover_copilot_desktop_sessions
        copilot_home = (
            base / "Library" / "Application Support" / "Microsoft" / "CopilotAppHost" / "CopilotCodingHome"
        )
        rows = discover_copilot_desktop_sessions(copilot_home)
        if cwd:
            target = os.path.realpath(cwd)
            matched = [r for r in rows if r.get("cwd") and os.path.realpath(r["cwd"]) == target]
            return matched[:limit]
        return rows[:limit]

    return []


def attach_session_bindings(profiles: list[dict], bindings: list[dict], *,
                            home: Path | None = None) -> list[dict]:
    """Attach each profile's active AgentSession (with human-readable title if found locally)."""
    # Prefer default binding (plan_id is None), else most recently bound active session
    chosen: dict[str, dict] = {}
    for b in bindings:
        aid = b.get("agent_id")
        if not aid:
            continue
        existing = chosen.get(aid)
        if existing is None or (b.get("bound_plan_id") is None and existing.get("bound_plan_id") is not None):
            chosen[aid] = dict(b)

    # Cache local session title lookups per (runtime, cwd) for this single request
    title_lookup: dict[tuple[str, str], dict[str, str]] = {}
    enriched: list[dict] = []
    for prof in profiles:
        row = dict(prof)
        aid = row.get("agent_id")
        b = chosen.get(aid) if aid else None
        if b and b.get("session_id"):
            rt = str(b.get("runtime") or row.get("runtime") or "")
            cwd = str(row.get("cwd") or "")
            key = (rt, cwd)
            if key not in title_lookup:
                discovered = discover_local_sessions(rt, cwd or None, limit=50, home=home)
                title_lookup[key] = {s["session_id"]: s["title"] for s in discovered}
            sid = str(b["session_id"])
            row["active_session"] = {
                "session_id": sid,
                "title": title_lookup[key].get(sid),
                "app": b.get("app"),
                "bound_plan_id": b.get("bound_plan_id"),
                "bound_at": b.get("bound_at"),
                "last_resumed_at": b.get("last_resumed_at"),
            }
        else:
            row["active_session"] = None
        enriched.append(row)
    return enriched


# ---------------------------------------------------------------------------
# Phase 4: Cross-machine board snapshot (Oxigraph-backed, zero shadow stores)
# ---------------------------------------------------------------------------

_CAMPY_PREFIX = "PREFIX campy: <https://campy.dev/ns#>\n"


def _strip_lit(val: Any) -> Any:
    if val is None:
        return None
    if hasattr(val, "datatype") and hasattr(val, "value"):
        dt = str(getattr(val.datatype, "value", val.datatype))
        raw = val.value
        if dt.endswith("#boolean"):
            return raw.lower() == "true"
        if dt.endswith("#integer") or dt.endswith("#long") or dt.endswith("#int"):
            try:
                return int(raw)
            except ValueError:
                return raw
        return raw
    if isinstance(val, (bool, int, float, datetime)):
        return val
    s = str(val)
    if s.startswith('"') and s.endswith('"'):
        s = s[1:-1]
    return s


def _parse_iso_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _availability_from_seen(last_seen: Any, now: datetime, explicit: str | None = None) -> str:
    if explicit and explicit.lower() in ("online", "offline", "degraded"):
        dt = _parse_iso_dt(last_seen)
        if dt is not None and (now - dt).total_seconds() > 900:
            return "stale"
        return explicit.lower()
    dt = _parse_iso_dt(last_seen)
    if dt is None:
        return "offline"
    age = (now - dt).total_seconds()
    if age <= 300:
        return "online"
    if age <= 1800:
        return "stale"
    return "offline"


def _query_graph_nodes(db: Any, node_type: str, fields: tuple[str, ...]) -> list[dict[str, Any]]:
    """Read nodes of `node_type` from Oxigraph via explicit OPTIONAL SPARQL clauses."""
    if db is None or not hasattr(db, "execute"):
        return []
    select_vars = " ".join(f"?{f}" for f in fields)
    opts = "\n".join(f"  OPTIONAL {{ ?n campy:{f} ?{f} . }}" for f in fields)
    sparql = f"{_CAMPY_PREFIX}SELECT {select_vars} WHERE {{\n  ?n a campy:{node_type} .\n{opts}\n}}"
    try:
        rows = list(db.execute(sparql) or [])
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {}
        if isinstance(r, dict):
            for f in fields:
                item[f] = _strip_lit(r.get(f))
        else:
            for idx, f in enumerate(fields):
                item[f] = _strip_lit(r[idx]) if idx < len(r) else None
        out.append(item)
    return out


def remote_snapshot(db: Any, *, now: datetime | None = None, config: dict | None = None) -> dict[str, Any]:
    """Graph-backed cross-machine installations, remote agents, deliveries, and transport status."""
    now = now or datetime.now(UTC)
    inst_fields = (
        "installation_id", "display_name", "is_local", "trusted",
        "outbound_policy", "key_fingerprint", "transport_name",
        "revoked_at", "last_seen_at", "updated_at",
    )
    agent_fields = (
        "global_agent_id", "installation_id", "agent_id", "display_name",
        "runtime", "delivery_mode", "availability",
        "capabilities_json", "last_seen_at", "updated_at",
    )
    deliv_fields = (
        "message_id", "handoff_id", "plan_id", "direction",
        "from_installation", "to_installation", "from_global_agent", "to_global_agent",
        "transport_name", "delivery_state", "external_ref", "last_error",
        "attempts", "created_at", "published_at", "delivered_at", "acknowledged_at", "updated_at",
    )

    raw_insts = _query_graph_nodes(db, "Installation", inst_fields)
    raw_agents = _query_graph_nodes(db, "RemoteAgent", agent_fields)
    raw_delivs = _query_graph_nodes(db, "RemoteDelivery", deliv_fields)

    inst_by_id: dict[str, dict[str, Any]] = {}
    installations: list[dict[str, Any]] = []
    for r in raw_insts:
        iid = str(r.get("installation_id") or "").strip()
        if not iid:
            continue
        is_local = bool(r.get("is_local")) if isinstance(r.get("is_local"), bool) else str(r.get("is_local")).lower() in ("true", "1")
        trusted = bool(r.get("trusted")) if isinstance(r.get("trusted"), bool) else str(r.get("trusted")).lower() in ("true", "1")
        revoked = bool(r.get("revoked_at"))
        trust_state = "revoked" if revoked else ("trusted" if (trusted or is_local) else "untrusted")
        seen = r.get("last_seen_at") or r.get("updated_at")
        row = {
            "installation_id": iid,
            "display_name": str(r.get("display_name") or iid),
            "is_local": is_local,
            "trust_state": trust_state,
            "outbound_policy": str(r.get("outbound_policy") or "approve_each"),
            "key_fingerprint": str(r.get("key_fingerprint") or ""),
            "transport_name": str(r.get("transport_name") or "local"),
            "last_seen_at": seen,
            "availability": "online" if is_local else _availability_from_seen(seen, now),
        }
        inst_by_id[iid] = row
        installations.append(row)
    installations.sort(key=lambda x: (0 if x["is_local"] else 1, x["display_name"].lower()))

    remote_agents: list[dict[str, Any]] = []
    for r in raw_agents:
        gid = str(r.get("global_agent_id") or "").strip()
        if not gid:
            continue
        iid = str(r.get("installation_id") or "").strip()
        inst = inst_by_id.get(iid) or {}
        caps = _parse_skills_json(r.get("capabilities_json"))
        seen = r.get("last_seen_at") or r.get("updated_at") or inst.get("last_seen_at")
        remote_agents.append({
            "global_agent_id": gid,
            "installation_id": iid,
            "machine_name": inst.get("display_name") or iid or "Unknown",
            "trust_state": inst.get("trust_state") or "untrusted",
            "agent_id": str(r.get("agent_id") or gid.split("/", 1)[-1]),
            "display_name": str(r.get("display_name") or r.get("agent_id") or gid),
            "runtime": str(r.get("runtime") or "unknown"),
            "delivery_mode": str(r.get("delivery_mode") or "desktop_mcp_pull"),
            "transport_name": str(inst.get("transport_name") or "github"),
            "availability": _availability_from_seen(seen, now, explicit=r.get("availability")),
            "capabilities": caps,
            "last_seen_at": seen,
        })
    remote_agents.sort(key=lambda x: (x["machine_name"].lower(), x["display_name"].lower()))

    deliveries: list[dict[str, Any]] = []
    delivery_counts: dict[str, int] = {}
    for r in raw_delivs:
        mid = str(r.get("message_id") or "").strip()
        if not mid:
            continue
        state = str(r.get("delivery_state") or "QUEUED")
        delivery_counts[state] = delivery_counts.get(state, 0) + 1
        from_inst = str(r.get("from_installation") or "")
        to_inst = str(r.get("to_installation") or "")
        deliveries.append({
            "message_id": mid,
            "handoff_id": str(r.get("handoff_id") or ""),
            "plan_id": str(r.get("plan_id") or ""),
            "direction": str(r.get("direction") or "outbound"),
            "from_installation": from_inst,
            "to_installation": to_inst,
            "from_machine": (inst_by_id.get(from_inst) or {}).get("display_name") or from_inst,
            "to_machine": (inst_by_id.get(to_inst) or {}).get("display_name") or to_inst,
            "from_global_agent": str(r.get("from_global_agent") or ""),
            "to_global_agent": str(r.get("to_global_agent") or ""),
            "transport_name": str(r.get("transport_name") or "github"),
            "delivery_state": state,
            "external_ref": str(r.get("external_ref") or ""),
            "last_error": str(r.get("last_error") or ""),
            "attempts": r.get("attempts"),
            "created_at": r.get("created_at"),
            "published_at": r.get("published_at"),
            "delivered_at": r.get("delivered_at"),
            "acknowledged_at": r.get("acknowledged_at"),
            "updated_at": r.get("updated_at"),
        })
    deliveries.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)

    remote_cfg = (config or {}).get("handoff_remote") or {}
    enabled = bool(remote_cfg.get("enabled"))
    transport_info = {
        "enabled": enabled,
        "mode": "configured" if enabled else "local_only",
        "host": str(remote_cfg.get("host") or ""),
        "repo": str(remote_cfg.get("repo") or ""),
        "health": "ready" if enabled else "local_only",
    }

    return {
        "generated_at": now,
        "transport": transport_info,
        "installations": installations,
        "remote_agents": remote_agents,
        "deliveries": deliveries,
        "delivery_counts": delivery_counts,
    }


def attach_remote_deliveries(snapshot: dict[str, Any], deliveries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Attach matching RemoteDelivery summary onto handoff views in a board snapshot by handoff_id."""
    by_hid: dict[str, dict[str, Any]] = {}
    for d in deliveries:
        hid = str(d.get("handoff_id") or "").strip()
        if hid and hid not in by_hid:
            by_hid[hid] = {
                "message_id": d.get("message_id"),
                "direction": d.get("direction"),
                "delivery_state": d.get("delivery_state"),
                "from_machine": d.get("from_machine"),
                "to_machine": d.get("to_machine"),
                "external_ref": d.get("external_ref"),
                "last_error": d.get("last_error"),
            }
    for plan in snapshot.get("plans") or []:
        for h in plan.get("handoffs") or []:
            hid = str(h.get("handoff_id") or "")
            if hid in by_hid:
                h["remote_delivery"] = by_hid[hid]
    return snapshot
