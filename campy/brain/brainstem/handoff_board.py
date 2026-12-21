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
