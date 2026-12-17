"""`campy handoff` — human-side Handoff Bus commands (Phase 1: `profile set`).

Agents cannot set their own runtime, working directory, permission flags or
limits (§5, §6.5); this command is the only writer of those. It opens the
graph directly, the same way `campy trigger` does.
"""

from __future__ import annotations

import asyncio
import json

import typer
from rich.console import Console

app = typer.Typer(help="Handoff Bus: agent profiles (human-only settings)")
profile_app = typer.Typer(help="Agent profiles: runtime, cwd, permission flags and limits")
app.add_typer(profile_app, name="profile")
console = Console()


@profile_app.command("set")
def profile_set(
    agent_id: str = typer.Argument(..., help="Agent id, `agent:<name>`"),
    runtime: str = typer.Option(..., "--runtime", help="claude or codex"),
    cwd: str = typer.Option(..., "--cwd", help="Working directory; must sit under a quest's repo root"),
    permission_mode: str | None = typer.Option(None, "--permission-mode",
                                                  help="Headless permission flag (from Gate 0)"),
    allowed_tools: str | None = typer.Option(None, "--allowed-tools",
                                             help="Comma-separated allowed tools (from Gate 0)"),
    max_rounds: int = typer.Option(3, "--max-rounds", help="Round budget this agent allows per plan"),
    max_run_minutes: int = typer.Option(60, "--max-run-minutes", help="Hard ceiling per attempt"),
    default_model: str | None = typer.Option(None, "--model", help="Optional default model"),
):
    """Create or replace an agent's profile. Keeps the role text the agent registered."""
    from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
    from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
    from campy.paths import get_database_path

    db_path = get_database_path()
    if not db_path.exists():
        console.print("[red]Error:[/red] Campy database not found. Is the daemon running?")
        raise typer.Exit(1)
    db = OxigraphClient(str(db_path))
    try:
        profile = asyncio.run(HandoffBus(db).set_profile(
            agent_id=agent_id, runtime=runtime, cwd=cwd, permission_mode=permission_mode,
            allowed_tools=[t.strip() for t in (allowed_tools or "").split(",") if t.strip()], max_rounds=max_rounds, max_run_minutes=max_run_minutes,
            default_model=default_model,
        ))
    except HandoffBusError as exc:
        console.print(f"[red]Error ({exc.code}):[/red] {exc.message}")
        if exc.details:
            console.print(json.dumps(exc.details, indent=2, default=str))
        raise typer.Exit(1)
    finally:
        db.close()
    console.print(f"[green]Profile saved for {profile['agent_id']}[/green] "
                  f"({profile['runtime']}, {profile['cwd']}, max_rounds={profile['max_rounds']}, "
                  f"max_run_minutes={profile['max_run_minutes']})")
