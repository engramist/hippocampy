"""`campy handoff` — human-side Handoff Bus commands.

Agents cannot set their own runtime, working directory, permission flags or
limits (§5, §6.5); `profile set` is the only writer of those. `list`,
`status`, `retry` and `cancel` are the human's view of the queue and the only
way out of NEEDS_HUMAN (§4.2).

Oxigraph (RocksDB) holds an exclusive writer lock while the daemon runs, so
every verb goes through the daemon's local socket when the daemon answers
there (as `handoff_admin.<verb>`, a socket-only method that is not an MCP
tool). Only when no daemon answers does the command open the store directly.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(help="Handoff Bus: the queue, NEEDS_HUMAN exits and agent profiles (human-only)")
profile_app = typer.Typer(help="Agent profiles: runtime, cwd, permission flags and limits")
app.add_typer(profile_app, name="profile")
console = Console()

SOCKET_TIMEOUT_S = 15.0


class DaemonUnreachable(Exception):
    """No daemon answered on any candidate socket."""


async def _via_socket(verb: str, params: dict) -> dict:
    from campy.brain.brainstem.handoff_dispatcher import ADMIN_PREFIX
    from campy.brain_transport import _call_socket, _candidate_sockets

    for sock in _candidate_sockets():
        if not sock.exists():
            continue
        try:
            return await _call_socket(sock, ADMIN_PREFIX + verb, params, SOCKET_TIMEOUT_S)
        except (ConnectionRefusedError, FileNotFoundError):
            continue  # a stale socket file from a daemon that is gone
    raise DaemonUnreachable


async def _direct(verb: str, params: dict) -> dict:
    from campy.brain.brainstem.handoff_dispatcher import handle_admin_call
    from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
    from campy.paths import get_database_path

    db_path = get_database_path()
    if not db_path.exists():
        console.print("[red]Error:[/red] Campy database not found, and no daemon answered.")
        raise typer.Exit(1)
    try:
        db = OxigraphClient(str(db_path))
    except OSError as exc:
        console.print(
            "[red]Error:[/red] the Campy store is locked, so a daemon seems to be running, but it "
            f"did not answer on its socket. Check `campy status`. ({exc})")
        raise typer.Exit(1) from exc
    try:
        return await handle_admin_call(verb, params, db)
    finally:
        db.close()


def call_admin(verb: str, params: dict, *, via_socket=None, direct=None) -> dict:
    """Run one admin verb: through the live daemon, else against the store directly."""
    from campy.brain_transport import DaemonReplyError

    via_socket = via_socket or _via_socket
    direct = direct or _direct
    try:
        result = asyncio.run(via_socket(verb, params))
    except DaemonUnreachable:
        result = asyncio.run(direct(verb, params))
    except DaemonReplyError as exc:
        console.print(f"[red]Error from the daemon:[/red] {exc}")
        if "Unknown method" in str(exc) or "unknown" in str(exc).lower():
            console.print("The running daemon predates these commands; restart it and try again.")
        raise typer.Exit(1) from exc
    _raise_on_error(result)
    return result


def _raise_on_error(result: Any) -> None:
    if isinstance(result, dict) and isinstance(result.get("error"), dict):
        err = result["error"]
        console.print(f"[red]Error ({err.get('code')}):[/red] {err.get('message')}")
        details = {k: v for k, v in err.items() if k not in ("code", "message")}
        if details:
            console.print(json.dumps(details, indent=2, default=str))
        raise typer.Exit(1)


@profile_app.command("set")
def profile_set(
    agent_id: str = typer.Argument(..., help="Agent id, `agent:<name>`"),
    runtime: str = typer.Option(..., "--runtime", help="claude, codex, antigravity, or copilot_desktop"),
    cwd: str = typer.Option(..., "--cwd", help="Working directory; must sit under a quest's repo root"),
    permission_mode: str | None = typer.Option(None, "--permission-mode",
                                                  help=("Bare headless mode from Gate 0: Claude --permission-mode or Codex --sandbox value "
                                                        "(bypassPermissions and danger-full-access are refused)")),
    allowed_tools: str | None = typer.Option(None, "--allowed-tools",
                                             help="Comma-separated allowed tools (from Gate 0)"),
    max_rounds: int = typer.Option(3, "--max-rounds", help="Round budget this agent allows per plan"),
    max_run_minutes: int = typer.Option(60, "--max-run-minutes", help="Hard ceiling per attempt"),
    default_model: str | None = typer.Option(None, "--model", help="Optional default model"),
):
    """Create or replace an agent's profile. Keeps the role text the agent registered."""
    result = call_admin("profile_set", {
        "agent_id": agent_id, "runtime": runtime, "cwd": cwd, "permission_mode": permission_mode,
        "allowed_tools": [t.strip() for t in (allowed_tools or "").split(",") if t.strip()],
        "max_rounds": max_rounds, "max_run_minutes": max_run_minutes, "default_model": default_model,
    })
    profile = result.get("profile") or {}
    console.print(f"[green]Profile saved for {profile.get('agent_id')}[/green] "
                  f"({profile.get('runtime')}, {profile.get('cwd')}, max_rounds={profile.get('max_rounds')}, "
                  f"max_run_minutes={profile.get('max_run_minutes')})")


@app.command("list")
def list_cmd(
    status: str | None = typer.Option(None, "--status",
                                      help="PENDING, DISPATCHED, COMPLETED, NEEDS_HUMAN or CANCELLED"),
    limit: int = typer.Option(50, "--limit", help="Newest first, at most this many"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON"),
):
    """List handoffs, newest first."""
    result = call_admin("list", {"status": status.upper() if status else None, "limit": limit})
    rows = result.get("handoffs") or []
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        console.print("No handoffs" + (f" with status {status.upper()}." if status else "."))
        return
    table = Table("Handoff", "Plan", "From", "To", "Status", "Round", "Reason / outcome", "Created")
    for r in rows:
        round_text = f"{r.get('round_num') or '-'}/{r.get('round_limit') or '-'}"
        why = r.get("needs_human_reason") or r.get("outcome") or ""
        table.add_row(r.get("handoff_id") or "", r.get("plan_id") or "", r.get("from_agent") or "",
                      r.get("to_agent") or "", r.get("status") or "", round_text, why,
                      (r.get("created_at") or "")[:19])
    console.print(table)


@app.command("status")
def status_cmd(
    handoff_id: str | None = typer.Argument(None, help="A handoff id"),
    plan_id: str | None = typer.Option(None, "--plan", help="Every handoff on a plan"),
):
    """One handoff with its attempts, or a plan's whole chain (JSON)."""
    if not handoff_id and not plan_id:
        console.print("[red]Error:[/red] give a handoff id or --plan.")
        raise typer.Exit(1)
    result = call_admin("status", {"handoff_id": handoff_id, "plan_id": plan_id})
    typer.echo(json.dumps(result, indent=2))


@app.command("retry")
def retry_cmd(
    handoff_id: str = typer.Argument(..., help="A NEEDS_HUMAN handoff"),
    reset_rounds: bool = typer.Option(False, "--reset-rounds",
                                      help="Also reset the plan's round count (§4.2)"),
):
    """Send a NEEDS_HUMAN handoff back to PENDING for the dispatcher."""
    result = call_admin("retry", {"handoff_id": handoff_id, "reset_rounds": reset_rounds})
    extra = " and reset the plan's rounds" if result.get("rounds_reset") else ""
    console.print(f"[green]{handoff_id} is {result.get('status')}{extra}.[/green]")


@app.command("cancel")
def cancel_cmd(handoff_id: str = typer.Argument(..., help="A PENDING or NEEDS_HUMAN handoff")):
    """Cancel a PENDING or NEEDS_HUMAN handoff."""
    result = call_admin("cancel", {"handoff_id": handoff_id})
    console.print(f"[green]{handoff_id} is {result.get('status')}.[/green]")
