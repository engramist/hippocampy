"""
campy/brain/brainstem/handoff_dispatcher.py -- Handoff Bus Phase 2: the dispatcher.

Implements §6 of docs/superpowers/specs/2026-12-09-deterministic-agent-handoff-
design.md (revision 2) on top of the Phase 1 graph core
(campy/brain/thalamus/handoff_bus.py):

- dispatch loop (§6.1): PENDING -> CAS claim -> brief -> spawn the agent's CLI
  in its own process group, brief on stdin, output to the attempt's file;
- heartbeat and watchdog (§6.2): renew the lease while the process lives, kill
  the group at `max_run_minutes`, classify the exit when the process is gone;
- exit classification (§6.3) with the Gate 0 error patterns;
- restart reconciliation (§6.4): adopt live processes, classify dead ones;
- 24h freshness backstop (§8.4);
- one notification per NEEDS_HUMAN entry (§4.1 rule 7), whichever path put
  the handoff there (dispatcher, complete_handoff or handoff_to);
- the EMITTED_IN edge (§3.2) once a dispatched sender's session id is known.

All state lives in the graph (no side files, no shadow queue). The only files
are the attempt output (`output_path`, §3.1) and a brief file that exists only
between writing it and the CLI opening it as stdin.

Every source of nondeterminism is injected (clock, process operations,
runtime adapters, notifier), so tests drive the dispatcher with a fake clock
and fake runtime processes. This module lives in brainstem/, not thalamus/,
and has no regex: error patterns are plain substring checks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import psutil

from campy.brain.thalamus.handoff_bus import (
    DEFAULT_MAX_RUN_MINUTES,
    HandoffBus,
    HandoffBusError,
    is_under_root,
    permission_mode_problem,
)

_logger = logging.getLogger(__name__)

DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# §6.3, confirmed on DJ's Mac by Gate 0 (C4 for Claude, X7 for Codex).
SESSION_MISSING_PATTERNS: dict[str, tuple[str, ...]] = {
    "claude": ("No conversation found with session ID:",),
    "codex": ("no rollout found for thread id",),
    "antigravity": ("not found",),
}

# §6.3 "rate limit, network, overloaded". Matched case-insensitively against the
# tail of the output of a run that exited non-zero. Gate 0 did not record these
# shapes (it never hit a rate limit), so they are the CLIs' usual wording.
TRANSIENT_PATTERNS: tuple[str, ...] = (
    "rate limit", "rate_limit", "ratelimit", "too many requests", "overloaded",
    "econnreset", "etimedout", "enotfound", "econnrefused", "eai_again", "network error",
    "connection error", "connection reset", "socket hang up", "service unavailable",
    "temporarily unavailable", "stream disconnected",
)

# Checked before the transient list, so "authentication ... timed out" still
# reads as a configuration problem a person has to fix.
PERMANENT_PATTERNS: tuple[str, ...] = (
    "not logged in", "invalid api key", "please run /login", "authentication",
    "unauthorized", "permission denied", "unknown option", "unexpected argument",
    "unrecognized", "command not found", "no such file or directory",
)

# Phase 0B (#6): remote compaction / payload size errors (e.g. older Codex CLI 0.147.0
# exceeding 64 MiB request limit) reported separately from missing-session or transient errors.
COMPACTION_PATTERNS: tuple[str, ...] = (
    "error running remote compact task",
    "decompressed request body exceeds",
    "request body exceeds",
)

EXIT_CLASSES = ("completed", "exited_unreported", "failed_session_missing", "failed_compaction",
                "failed_transient", "failed_permanent")

_UNREPORTED_REASON = "exited_unreported"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class RuntimeSettings:
    bin: str | None = None
    prompt_via: str = "stdin"          # "stdin" (spec §6.1) or "arg" (the form Gate 0 verified for resume)
    session_missing_patterns: tuple[str, ...] = ()


@dataclass
class DispatcherConfig:
    enabled: bool = True
    tick_seconds: float = 30.0                       # §6.1 / §6.2 cadence
    backstop_hours: float = 24.0                     # §8.4
    kill_grace_seconds: float = 10.0                 # §4.1 rule 2: SIGTERM, wait, SIGKILL
    transient_backoff_seconds: tuple[float, ...] = (60.0, 300.0)   # §6.3: 1m, 5m
    max_transient_retries: int = 2                   # §6.3
    max_session_missing_retries: int = 1             # §6.3: "re-queue once"
    restart_defer_minutes: float = 30.0              # §6.4: B342 waits up to 30 min
    output_dir: Path = field(default_factory=lambda: _default_campy_home() / "handoffs")
    notify: bool = True                              # macOS notification on NEEDS_HUMAN
    path: str = DEFAULT_PATH
    env_passthrough: tuple[str, ...] = ()
    tail_chars: int = 2000
    # Phase 3 (§7): one notification per approved handoff; attempt-output
    # retention (Neon's call on Phase 2 (e)); the Stop-hook guard's variables.
    notify_approved: bool = True
    output_retention_days: float = 30.0              # 0 turns the sweep off
    sweep_interval_hours: float = 6.0
    stop_hook_guard: bool = True                     # set CAMPY_HANDOFF_* for the Claude Stop hook
    web_port: int = 7799                             # where the Stop hook asks (the board's API)
    # Phase 5C: optional file-exchange adapter (explicit opt-in via [handoff].file_exchange_root).
    # Defaults to require_ready=False (atomic response.json, matching the work-Mac Copilot extension).
    file_exchange_root: Path | None = None
    file_exchange_require_ready: bool = False
    file_exchange_ttl_seconds: int = 1800
    runtimes: dict[str, RuntimeSettings] = field(default_factory=lambda: {
        "claude": RuntimeSettings(session_missing_patterns=SESSION_MISSING_PATTERNS["claude"]),
        "codex": RuntimeSettings(session_missing_patterns=SESSION_MISSING_PATTERNS["codex"]),
        "antigravity": RuntimeSettings(
            prompt_via="arg",
            session_missing_patterns=SESSION_MISSING_PATTERNS["antigravity"],
        ),
        "ollama": RuntimeSettings(
            bin=sys.executable,
            prompt_via="stdin",
        ),
    })

    @classmethod
    def from_config(cls, config: dict | None) -> DispatcherConfig:
        """`[handoff]` in campy.toml. Every key optional; see PLAN-phase2.md."""
        section = dict((config or {}).get("handoff") or {})
        out = cls()
        out.enabled = bool(section.get("dispatcher_enabled", out.enabled))
        for key in ("tick_seconds", "backstop_hours", "kill_grace_seconds", "restart_defer_minutes"):
            if key in section:
                setattr(out, key, float(section[key]))
        if "transient_backoff_seconds" in section:
            out.transient_backoff_seconds = tuple(float(x) for x in section["transient_backoff_seconds"])
        for key in ("max_transient_retries", "max_session_missing_retries", "tail_chars"):
            if key in section:
                setattr(out, key, int(section[key]))
        if section.get("output_dir"):
            out.output_dir = Path(str(section["output_dir"])).expanduser()
        if section.get("file_exchange_root"):
            out.file_exchange_root = Path(str(section["file_exchange_root"])).expanduser()
        if "file_exchange_require_ready" in section:
            out.file_exchange_require_ready = bool(section["file_exchange_require_ready"])
        if "file_exchange_ttl_seconds" in section:
            out.file_exchange_ttl_seconds = max(60, int(section["file_exchange_ttl_seconds"]))
        if "notify" in section:
            out.notify = bool(section["notify"])
        for key in ("notify_approved", "stop_hook_guard"):
            if key in section:
                setattr(out, key, bool(section[key]))
        for key in ("output_retention_days", "sweep_interval_hours"):
            if key in section:
                setattr(out, key, float(section[key]))
        web_port = ((config or {}).get("web") or {}).get("port")
        if web_port:
            out.web_port = int(web_port)
        if section.get("path"):
            out.path = str(section["path"])
        if section.get("env_passthrough"):
            out.env_passthrough = tuple(str(x) for x in section["env_passthrough"])
        for runtime in ("claude", "codex", "antigravity", "ollama"):
            sub = section.get(runtime) or {}
            settings = out.runtimes[runtime]
            if sub.get("bin"):
                settings.bin = str(sub["bin"])
            if sub.get("prompt_via") in ("stdin", "arg"):
                settings.prompt_via = sub["prompt_via"]
            if sub.get("session_missing_patterns"):
                settings.session_missing_patterns = tuple(str(x) for x in sub["session_missing_patterns"])
        return out


def _default_campy_home() -> Path:
    override = os.environ.get("CAMPY_HOME")
    return Path(override).expanduser() if override else Path.home() / ".campy"


def build_env(cfg: DispatcherConfig) -> dict[str, str]:
    """§6.1 step 5: an explicit environment, not the daemon's.

    launchd starts the daemon with almost nothing set, and Gate 0 ran every
    check with that kind of environment. The CLIs need HOME (their auth lives
    under it and in the keychain), a PATH that finds node / git, and a locale.
    Anything else (an API key, a proxy) has to be named in
    `[handoff] env_passthrough`.
    """
    env = {"PATH": cfg.path or DEFAULT_PATH, "LANG": os.environ.get("LANG") or "en_US.UTF-8"}
    for name in ("HOME", "USER", "LOGNAME", "TMPDIR", "SHELL"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    for name in cfg.env_passthrough:
        if name in os.environ:
            env[name] = os.environ[name]
    return env


# ---------------------------------------------------------------------------
# Runtime adapters (§6.1 step 5, flags from Gate 0)
# ---------------------------------------------------------------------------

def _json_objects(text: str) -> Iterable[dict]:
    """Every JSON object in `text`: the whole text, then line by line."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            whole = json.loads(stripped)
            if isinstance(whole, dict):
                yield whole
        except ValueError:
            pass
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


class RuntimeAdapter(Protocol):
    runtime: str

    def command(self, profile: dict, session_id: str | None, prompt: str | None) -> list[str]:
        """argv for one attempt; `prompt` is None when the brief goes on stdin."""

    def parse_session_id(self, output: str) -> str | None:
        """The session / thread id the CLI reported, from its output."""


@dataclass
class ClaudeAdapter:
    """`claude -p --output-format json [--resume <id>] <flags> --` (brief on stdin).

    Gate 0 (C5): `--allowedTools` takes several values, so it is followed by
    `--`; the verified headless set is `--allowedTools mcp__campy Write`.
    """

    bin: str
    runtime: str = "claude"

    def command(self, profile: dict, session_id: str | None, prompt: str | None) -> list[str]:
        binary = (profile.get("runtime_bin") or "").strip() or self.bin
        cmd = [binary, "-p", "--output-format", "json"]
        if session_id:
            cmd += ["--resume", session_id]
        if profile.get("default_model"):
            cmd += ["--model", str(profile["default_model"])]
        mode = (profile.get("permission_mode") or "").strip()
        if mode == "communication_only":
            # Phase 0C (#5): live-verified against Claude Code 2.1.181:
            # --strict-mcp-config + inline campy --mcp-config isolates MCP to Campy only,
            # --disallowedTools blocks all built-in workspace/shell tools (note: --tools ""
            # also strips MCP tools in 2.1.181), and --allowedTools pre-approves ONLY
            # complete_handoff and handoff_status.
            mcp_cfg = json.dumps({
                "mcpServers": {
                    "campy": {
                        "command": sys.executable,
                        "args": ["-m", "campy.adapters.mcp_server"],
                    }
                }
            })
            cmd += [
                "--permission-mode", "default",
                "--strict-mcp-config",
                "--mcp-config", mcp_cfg,
                "--disallowedTools",
                "Bash,Read,Write,Edit,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Agent,TodoWrite",
                "--allowedTools",
                "mcp__campy__complete_handoff,mcp__campy__handoff_status",
            ]
        else:
            if mode:
                cmd += ["--permission-mode", mode]
            tools = _allowed_tools(profile)
            if tools:
                cmd += ["--allowedTools", *tools]
        cmd.append("--")
        if prompt is not None:
            cmd.append(prompt)
        return cmd

    def parse_session_id(self, output: str) -> str | None:
        found = None
        for obj in _json_objects(output):
            if isinstance(obj.get("session_id"), str) and obj["session_id"]:
                found = obj["session_id"]          # the last result object wins
        return found


@dataclass
class CodexAdapter:
    """`codex exec --json <flags> [resume <id>] -` (brief on stdin).

    Gate 0 (X6, X8): fresh `codex exec --json -` reads stdin and reports the
    thread in a `thread.started` event; resume is `codex exec --json resume
    <id> <prompt>` and keeps the thread id; headless needs `--sandbox
    workspace-write`. The profile's `permission_mode` is the sandbox mode.
    """

    bin: str
    runtime: str = "codex"

    def command(self, profile: dict, session_id: str | None, prompt: str | None) -> list[str]:
        binary = (profile.get("runtime_bin") or "").strip() or self.bin
        cmd = [binary, "exec", "--json"]
        mode = (profile.get("permission_mode") or "").strip()
        # Headless codex exec uses approval_policy=never; explicitly approve Campy's
        # Handoff Bus MCP tools. In communication_only mode, restrict to the same two
        # tools as Claude (handoff_status + complete_handoff) inside --sandbox read-only.
        tools = (
            ("handoff_status", "complete_handoff")
            if mode == "communication_only"
            else ("handoff_status", "complete_handoff", "handoff_to", "register_agent")
        )
        for tool in tools:
            cmd += ["-c", f'mcp_servers.campy.tools.{tool}.approval_mode="approve"']
        if mode == "communication_only":
            cmd += ["--sandbox", "read-only"]
        elif mode:
            cmd += ["--sandbox", mode]
        if profile.get("default_model"):
            cmd += ["--model", str(profile["default_model"])]
        if session_id:
            cmd += ["resume", session_id]
        cmd.append("-" if prompt is None else prompt)
        return cmd

    def parse_session_id(self, output: str) -> str | None:
        for obj in _json_objects(output):
            if obj.get("type") == "thread.started" and obj.get("thread_id"):
                return str(obj["thread_id"])
        return None


@dataclass
class AntigravityAdapter:
    """`agy --output-format json [--conversation <id>] <flags> --print=<prompt>` (Gate 0 verified).

    Gate 0 verified:
    - Exact conversation resume via `--conversation <id>`, returning `conversation_id` in JSON.
    - Missing conversation fails fast (`exit=1`, `conversation "<id>" not found`).
    - Session-only least-privilege MCP approvals via `--settings '{"permissions":{"allow":[...]}}'`
      inside `--sandbox` (never uses `--dangerously-skip-permissions`).
    - Prompt MUST be attached with `--print=<prompt>` so it does not consume adjacent flags.
    """

    bin: str
    runtime: str = "antigravity"

    def command(self, profile: dict, session_id: str | None, prompt: str | None) -> list[str]:
        binary = (profile.get("runtime_bin") or "").strip() or self.bin
        cmd = [binary, "--output-format", "json"]
        if session_id:
            cmd += ["--conversation", session_id]
        if profile.get("default_model"):
            cmd += ["--model", str(profile["default_model"])]
        mode = (profile.get("permission_mode") or "").strip()
        if mode == "communication_only":
            agi_mode = "plan"
            mcp_allow = ["mcp(campy/handoff_status)", "mcp(campy/complete_handoff)"]
        elif mode in ("read-only", "plan"):
            agi_mode = "plan"
            mcp_allow = [
                "mcp(campy/handoff_status)",
                "mcp(campy/complete_handoff)",
                "mcp(campy/handoff_to)",
                "mcp(campy/register_agent)",
            ]
        else:
            agi_mode = "accept-edits"
            mcp_allow = [
                "mcp(campy/handoff_status)",
                "mcp(campy/complete_handoff)",
                "mcp(campy/handoff_to)",
                "mcp(campy/register_agent)",
            ]
        settings_json = json.dumps({"permissions": {"allow": mcp_allow}}, separators=(",", ":"))
        cmd += ["--mode", agi_mode, "--sandbox", "--settings", settings_json]
        if prompt is not None:
            cmd.append(f"--print={prompt}")
        return cmd

    def parse_session_id(self, output: str) -> str | None:
        found = None
        for obj in _json_objects(output):
            if isinstance(obj.get("conversation_id"), str) and obj["conversation_id"]:
                found = obj["conversation_id"]
        return found


@dataclass
class OllamaAdapter:
    """Pillar 3 local Ollama worker (`python -m campy.brain.brainstem.ollama_handoff_worker`).

    Runs local Ollama models (e.g. gemma4:e4b, llama3.1:8b, gemma4:26b) as first-class
    Handoff Bus workers with zero paid API calls, loopback-only Ollama HTTP, and
    authoritative `complete_handoff` over the local Campy Unix socket.
    """

    bin: str
    runtime: str = "ollama"

    def command(self, profile: dict, session_id: str | None, prompt: str | None) -> list[str]:
        binary = (profile.get("runtime_bin") or "").strip() or self.bin
        model = str(profile.get("default_model") or "gemma4:e4b").strip()
        mode = str(profile.get("permission_mode") or "communication_only").strip()
        cmd = [
            binary, "-m", "campy.brain.brainstem.ollama_handoff_worker",
            "--model", model,
            "--permission-mode", mode,
        ]
        if session_id:
            cmd += ["--session-id", session_id]
        return cmd

    def parse_session_id(self, output: str) -> str | None:
        found = None
        for obj in _json_objects(output):
            if isinstance(obj.get("session_id"), str) and obj["session_id"]:
                found = obj["session_id"]
        return found


def _allowed_tools(profile: dict) -> list[str]:
    raw = profile.get("allowed_tools_json")
    try:
        tools = json.loads(raw) if raw else []
    except ValueError:
        tools = []
    return [str(t) for t in tools if str(t).strip()]


def default_adapters(cfg: DispatcherConfig) -> dict[str, RuntimeAdapter]:
    def _bin(runtime: str, exe_name: str | None = None) -> str:
        configured = cfg.runtimes[runtime].bin
        if configured:
            return configured
        name = exe_name or runtime
        search_path = cfg.path
        home_local = os.path.join(os.path.expanduser("~"), ".local", "bin")
        if home_local not in (search_path or ""):
            search_path = f"{home_local}{os.pathsep}{search_path}" if search_path else home_local
        return shutil.which(name, path=search_path) or f"/opt/homebrew/bin/{name}"
    return {
        "claude": ClaudeAdapter(_bin("claude")),
        "codex": CodexAdapter(_bin("codex")),
        "antigravity": AntigravityAdapter(_bin("antigravity", "agy")),
        "ollama": OllamaAdapter(cfg.runtimes["ollama"].bin or sys.executable),
    }


_AGY_REQUIRED_FLAGS = ("--settings", "--output-format", "--conversation", "--sandbox", "--mode", "--print")


def probe_antigravity_capabilities(binary: str, *, path: str = DEFAULT_PATH) -> dict[str, Any]:
    """Probe an `agy` binary's `--help` output to verify required auto-wake flags.

    Older Homebrew `agy` releases (e.g. 1.1.9) reject `--settings`, which is required
    for least-privilege session-only MCP tool approvals. Fail closed rather than
    silently dropping permission restrictions.
    """
    import subprocess

    home = os.path.expanduser("~")
    help_text = ""
    try:
        res = subprocess.run(
            [binary, "--help"],
            capture_output=True, text=True, timeout=5,
            env={"PATH": path or DEFAULT_PATH, "HOME": home},
        )
        help_text = (res.stdout or "") + "\n" + (res.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "auto_wake_supported": False,
            "missing_flags": list(_AGY_REQUIRED_FLAGS),
            "upgrade_hint": f"Could not execute {binary!r} --help ({exc}); install or upgrade agy CLI.",
        }
    missing = [f for f in _AGY_REQUIRED_FLAGS if f not in help_text]
    if missing:
        return {
            "auto_wake_supported": False,
            "missing_flags": missing,
            "upgrade_hint": (
                f"Installed agy ({binary}) is missing required flags {', '.join(missing)} "
                "(older Homebrew agy 1.1.9 lacks --settings). Run `agy update` or set runtime_bin "
                "to a newer agy executable."
            ),
        }
    return {"auto_wake_supported": True, "missing_flags": [], "upgrade_hint": None}


def discover_runtime_binaries(runtime: str, *, path: str = DEFAULT_PATH) -> list[dict[str, Any]]:
    """Discover installed CLI executables for `runtime` ('claude', 'codex', or 'antigravity') with versions."""
    import subprocess
    if runtime not in ("claude", "codex", "antigravity"):
        return []
    exe_name = "agy" if runtime == "antigravity" else runtime
    candidates: list[str] = []
    # Check standard PATH dirs + macOS bundled app locations (e.g. ChatGPT/Codex desktop bundles)
    search_dirs = [d for d in (path or DEFAULT_PATH).split(os.pathsep) if d]
    home = os.path.expanduser("~")
    search_dirs += [
        os.path.join(home, ".local", "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    for d in search_dirs:
        p = os.path.join(d, exe_name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            candidates.append(p)
    if runtime == "codex":
        for app_bin in (
            "/Applications/Codex.app/Contents/Resources/codex",
            "/Applications/ChatGPT.app/Contents/Resources/codex",
            os.path.join(home, "Applications/Codex.app/Contents/Resources/codex"),
        ):
            if os.path.isfile(app_bin) and os.access(app_bin, os.X_OK):
                candidates.append(app_bin)
    seen: set[str] = set()
    out: list[dict[str, str | None]] = []
    for p in candidates:
        real = os.path.realpath(p)
        if real in seen:
            continue
        seen.add(real)
        ver: str | None = None
        try:
            res = subprocess.run(
                [p, "--version"],
                capture_output=True, text=True, timeout=5,
                env={"PATH": path or DEFAULT_PATH, "HOME": home},
            )
            ver = _last_line((res.stdout or res.stderr or "").strip(), 80) or None
        except (OSError, subprocess.SubprocessError):
            ver = None
        entry: dict[str, Any] = {"path": p, "real_path": real, "version": ver}
        if runtime == "antigravity":
            caps = probe_antigravity_capabilities(p, path=path)
            entry["auto_wake_supported"] = caps["auto_wake_supported"]
            entry["missing_flags"] = caps["missing_flags"]
            entry["upgrade_hint"] = caps["upgrade_hint"]
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Exit classification (§6.3)
# ---------------------------------------------------------------------------

def _agy_review_blocker(text: str, session_id: str | None) -> str | None:
    """Use the terminal CLI envelope only. Never infer a retry from quoted text."""
    last = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
    try:
        event = json.loads(last)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("response"):
        return None
    sid = event.get("conversation_id")
    if not sid or (session_id and sid != session_id):
        return None
    missing = f"failed to send message: not_found: trajectory not found: {sid}: not found"
    if (session_id and event.get("status") == "ERROR" and event.get("num_turns") == 0
            and event.get("error") == missing):
        return "agy_session_unavailable: CLI cannot resume this chat. Verify the binding before retrying."
    if event.get("status") == "ERROR" and str(event.get("error")).startswith("Individual quota reached"):
        for line in text.splitlines():
            if not line.startswith("AGY_ERROR: "):
                continue
            try:
                detail = json.loads(line[len("AGY_ERROR: "):])
            except ValueError:
                continue
            if (isinstance(detail, dict) and detail.get("error_code") == 429
                    and detail.get("status") == "RESOURCE_EXHAUSTED"):
                return "agy_quota_exhausted: confirmed individual quota limit."
    denied = event.get("denied_actions")
    if isinstance(denied, list) and any(isinstance(x, dict) and x.get("action") == "read_file" for x in denied):
        return "agy_read_denied: supply approved evidence inline or select a file-capable reviewer."
    return None


def classify_exit(*, completed: bool, returncode: int | None, output_tail: str, runtime: str,
                  resumed: bool, session_missing_patterns: Iterable[str] = ()) -> str:
    """One of EXIT_CLASSES. `returncode` is None for an adopted process whose
    exit status the daemon could not see (it was not the parent)."""
    if completed:
        return "completed"
    tail = output_tail or ""
    lowered = tail.lower()
    if resumed:
        if runtime == "antigravity":
            import re
            if re.search(r'conversation\s+"[^"]+"\s+not found', lowered):
                return "failed_session_missing"
        elif any(p.lower() in lowered for p in session_missing_patterns):
            return "failed_session_missing"
    if any(p in lowered for p in COMPACTION_PATTERNS):
        return "failed_compaction"
    if returncode == 0 or returncode is None and not lowered.strip():
        return "exited_unreported"
    if any(p in lowered for p in PERMANENT_PATTERNS):
        return "failed_permanent"
    if any(p in lowered for p in TRANSIENT_PATTERNS):
        return "failed_transient"
    if returncode is None:
        # Not our child (adopted after a restart) and nothing recognisable in its
        # output: the safe reading is "exited without reporting".
        return "exited_unreported"
    return "failed_permanent"


def _last_line(text: str, limit: int = 160) -> str:
    for line in reversed((text or "").splitlines()):
        if line.strip():
            return line.strip()[:limit]
    return ""


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------

@dataclass
class Spawned:
    pid: int
    pgid: int
    started_at: datetime | None
    wait: Callable[[], Awaitable[int]]
    returncode: Callable[[], int | None]


class ProcessOps:
    """The real process operations. Tests use this too, against fake CLIs."""

    async def spawn(self, cmd: list[str], *, cwd: str, env: dict[str, str], stdin_path: Path | None,
                    output_path: Path) -> Spawned:
        stdin_fd = os.open(stdin_path, os.O_RDONLY) if stdin_path else asyncio.subprocess.DEVNULL
        out_fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, env=env, stdin=stdin_fd, stdout=out_fd, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,   # its own session and process group (§4.1 rule 2)
            )
        finally:
            if stdin_path:
                os.close(stdin_fd)
            os.close(out_fd)
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid
        return Spawned(pid=proc.pid, pgid=pgid, started_at=self.start_time(proc.pid),
                       wait=proc.wait, returncode=lambda: proc.returncode)

    @staticmethod
    def start_time(pid: int) -> datetime | None:
        try:
            return datetime.fromtimestamp(psutil.Process(pid).create_time(), tz=UTC)
        except (psutil.Error, OSError, ValueError):
            return None

    def is_alive(self, pid: int | None, started_at: datetime | None) -> bool:
        """The process exists, is not a zombie, and is the one we started (pid reuse)."""
        if not pid:
            return False
        try:
            proc = psutil.Process(int(pid))
            if proc.status() == psutil.STATUS_ZOMBIE:
                return False
            if started_at is not None:
                actual = datetime.fromtimestamp(proc.create_time(), tz=UTC)
                if abs((actual - _aware(started_at)).total_seconds()) > 2:
                    return False
            return True
        except (psutil.Error, OSError, ValueError, TypeError):
            return False

    @staticmethod
    def group_alive(pgid: int | None) -> bool:
        if not pgid or pgid <= 1:
            return False
        try:
            os.killpg(int(pgid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            members = [p for p in psutil.process_iter(["status"])
                       if _pgid_of(p.pid) == int(pgid)]
            return any(p.info.get("status") != psutil.STATUS_ZOMBIE for p in members)
        except (psutil.Error, OSError):
            return True

    async def kill_group(self, pgid: int | None, grace_seconds: float) -> bool:
        """SIGTERM the group, wait `grace_seconds`, SIGKILL; True once confirmed gone."""
        if not self.group_alive(pgid):
            return True
        for sig, wait_s in ((signal.SIGTERM, grace_seconds), (signal.SIGKILL, max(2.0, grace_seconds))):
            try:
                os.killpg(int(pgid), sig)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if not self.group_alive(pgid):
                    return True
                await asyncio.sleep(0.05)
        return not self.group_alive(pgid)


def _pgid_of(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Notifications (§4.1 rule 7)
# ---------------------------------------------------------------------------

class Notifier(Protocol):
    async def __call__(self, title: str, message: str) -> None: ...


async def macos_notify(title: str, message: str) -> None:
    """A plain macOS notification. Text goes in as argv, never spliced into the
    AppleScript, so nothing in it can run as script."""
    if sys.platform != "darwin":
        return
    script = ["-e", "on run argv", "-e",
              "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run"]
    try:
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/osascript", *script, title, message,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=5)
    except Exception:  # observability only; never block the dispatcher
        _logger.debug("handoff notification failed", exc_info=True)


def _default_activity(event: str, config: dict | None, details: dict, status: str = "ok") -> None:
    from campy.brain.brainstem.activity_log import emit_activity
    emit_activity(event, config=config, lane="handoff", status=status, details=details)


# ---------------------------------------------------------------------------
# The dispatcher
# ---------------------------------------------------------------------------

_ACTIVE: HandoffDispatcher | None = None


def request_wake() -> None:
    """Wake the running dispatcher now (handoff_to, complete_handoff, retry)."""
    if _ACTIVE is not None:
        _ACTIVE.wake()


class HandoffDispatcher:
    """One per daemon, over the local workspace's graph."""

    def __init__(
        self,
        db: Any = None,
        config: dict | None = None,
        *,
        bus: HandoffBus | None = None,
        settings: DispatcherConfig | None = None,
        adapters: dict[str, RuntimeAdapter] | None = None,
        procs: ProcessOps | None = None,
        clock: Callable[[], datetime] | None = None,
        notifier: Notifier | None = None,
        activity: Callable[[str, dict | None, dict, str], None] | None = None,
        cli_version: Callable[[str, RuntimeAdapter], Awaitable[str | None]] | None = None,
        file_exchange_driver: Any | None = None,
    ) -> None:
        self.config = config or {}
        self.settings = settings or DispatcherConfig.from_config(self.config)
        if bus is None:
            lease = ((self.config.get("handoff") or {}).get("lease_seconds")
                     or self.config.get("handoff_lease_seconds"))
            kwargs: dict[str, Any] = {"lease_seconds": int(lease)} if lease else {}
            if clock is not None:
                kwargs["clock"] = clock
            bus = HandoffBus(db, **kwargs)
        self.bus = bus
        self.clock = clock or bus.clock
        self.adapters = adapters or default_adapters(self.settings)
        self.procs = procs or ProcessOps()
        self.notifier = notifier or (macos_notify if self.settings.notify else _no_notify)
        self.activity = activity or _default_activity
        self._cli_version_fn = cli_version or _cli_version
        self._versions: dict[str, str | None] = {}
        self._children: dict[str, Spawned] = {}
        self._wake: asyncio.Event | None = None
        self._stopping = False
        self._reconciled = False
        self._last_sweep: datetime | None = None
        if file_exchange_driver is not None:
            self.file_exchange_driver = file_exchange_driver
        elif self.settings.file_exchange_root is not None:
            from campy.brain.brainstem.handoff_file_exchange import CopilotDesktopAdapter
            from campy.brain.brainstem.handoff_file_exchange_driver import FileExchangeDriver
            fx_adapter = CopilotDesktopAdapter(
                self.settings.file_exchange_root,
                require_ready=self.settings.file_exchange_require_ready,
            )
            self.file_exchange_driver = FileExchangeDriver(
                self.bus,
                fx_adapter,
                clock=self.clock,
                default_ttl_seconds=self.settings.file_exchange_ttl_seconds,
            )
        else:
            self.file_exchange_driver = None

    # -- lifecycle -----------------------------------------------------------------

    def wake(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def stop(self) -> None:
        """Stop the loop. Running CLIs are left alone: they are in their own
        process groups, write to files, and are adopted on the next start (§6.4)."""
        self._stopping = True
        self.wake()

    async def run_forever(self) -> None:
        global _ACTIVE
        _ACTIVE = self
        self._wake = asyncio.Event()
        try:
            await self.reconcile()
            while not self._stopping:
                try:
                    await self.tick()
                except Exception:
                    _logger.exception("[HandoffBus] dispatcher tick failed")
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.settings.tick_seconds)
                except TimeoutError:
                    pass
                self._wake.clear()
        finally:
            if _ACTIVE is self:
                _ACTIVE = None

    async def tick(self) -> None:
        """One pass: watchdog, dispatch, file-exchange tick, notifications, then output sweep."""
        if not self._reconciled:
            await self.reconcile()
        await self.watchdog()
        try:
            from campy.brain.thalamus.review_routes import reconcile_reviews
            await reconcile_reviews(self.bus, self.settings.output_dir)
        except Exception:
            _logger.exception("Review reconciliation failed")
        await self.dispatch_pending()
        if self.file_exchange_driver is not None:
            await self.file_exchange_driver.tick()
        await self.notify_needs_human()
        from campy.brain.thalamus.handoff_failover import return_results
        await return_results(self.bus, (self.config.get("handoff") or {}).get("failover") or {})
        await self.notify_approved()
        await self.maybe_sweep_outputs()

    async def has_running_attempts(self) -> bool:
        """True while any dispatched CLI is still alive (running or finishing)."""
        running = await self.bus.gw.run("handoff_bus.list_running_attempts", {})
        live = await self.bus.gw.run("handoff_bus.list_live_processes", {})
        return bool(running) or bool(live)

    # -- §6.4 restart reconciliation ------------------------------------------------

    async def reconcile(self) -> None:
        """On startup: repair any legacy duplicate handoff properties, adopt live processes,
        classify dead ones, and settle any attempt the last daemon claimed without a process."""
        self._reconciled = True
        try:
            rep = await self.bus.repair_duplicate_handoff_properties()
            if rep.get("repaired") or rep.get("ambiguous"):
                self.activity(
                    "handoff_duplicates_repaired",
                    self.config,
                    {"repaired": len(rep.get("repaired") or []), "ambiguous": len(rep.get("ambiguous") or [])},
                    "ok" if not rep.get("ambiguous") else "warning",
                )
        except Exception:
            _logger.warning("repair_duplicate_handoff_properties failed during reconcile", exc_info=True)
        active_fx_rows = await self.bus.gw.run("handoff_bus.list_active_file_exchanges") or []
        active_fx_ids = {
            r.get("attempt_id") for r in active_fx_rows if r.get("attempt_id")
        }
        for row in await self.bus.gw.run("handoff_bus.list_unspawned_attempts", {}) or []:
            if row.get("attempt_id") in self._children:
                continue
            if row.get("attempt_id") in active_fx_ids:
                continue  # Handled explicitly below
            if row.get("runtime") not in self.adapters:
                continue  # Desktop/MCP pull runtime (no daemon-spawned CLI process)
            started = row.get("started_at")
            expires = row.get("lease_expires_at")
            if isinstance(started, datetime) and isinstance(expires, datetime) and (expires - started) >= timedelta(hours=1):
                continue  # Explicit pull-mode claim (claim_for_pull uses 24h lease) survives restart
            await self._end(row["lease_token"], row, attempt_status="failed_permanent",
                            handoff_status="NEEDS_HUMAN", reason="spawn_not_recorded",
                            exit_class="failed_permanent")
            await self._process_ended(row)
        if self.file_exchange_driver is not None:
            await self.file_exchange_driver.poll_active()
        else:
            # No file-exchange driver configured (e.g. file_exchange_root removed): never leave
            # orphaned file-exchange attempts stuck in DISPATCHED.
            for fx_row in active_fx_rows:
                await self._end(
                    fx_row["lease_token"],
                    fx_row,
                    attempt_status="failed_permanent",
                    handoff_status="NEEDS_HUMAN",
                    reason="file_exchange_driver_unavailable",
                    exit_class="failed_permanent",
                )
                await self._process_ended(fx_row)
        for row in await self.bus.gw.run("handoff_bus.list_live_processes", {}) or []:
            if self.procs.is_alive(row.get("pid"), row.get("pid_started_at")):
                self.activity("handoff_adopted", self.config, _ids(row), "ok")
            else:
                await self._on_exit(row, returncode=None)

    # -- §6.2 watchdog ----------------------------------------------------------------

    async def watchdog(self) -> None:
        now = self.clock()
        for row in await self.bus.gw.run("handoff_bus.list_live_processes", {}) or []:
            child = self._children.get(row["attempt_id"])
            if child is not None:
                exited = child.returncode() is not None
                rc = child.returncode()
            else:
                exited = not self.procs.is_alive(row.get("pid"), row.get("pid_started_at"))
                rc = None
            if exited:
                await self._on_exit(row, returncode=rc)
                continue
            raw_limit = row.get("max_run_minutes")
            limit = DEFAULT_MAX_RUN_MINUTES if raw_limit is None else int(raw_limit)
            started = row.get("started_at")
            if limit > 0 and isinstance(started, datetime) and now - started > timedelta(minutes=limit):
                await self._kill_overrun(row, limit)
                continue
            if row.get("attempt_status") == "running":
                try:
                    await self.bus.renew_lease(row["lease_token"])
                except HandoffBusError:
                    pass  # completed or ended between the read and the renewal

    async def _kill_overrun(self, row: dict, limit: int) -> None:
        confirmed = await self.procs.kill_group(row.get("pgid") or row.get("pid"),
                                                self.settings.kill_grace_seconds)
        if not confirmed:
            self.activity("handoff_kill_unconfirmed", self.config, _ids(row), "error")
            return  # try again next tick; the attempt stays as it is until the group is gone
        if row.get("attempt_status") == "running":
            tail = self._read_output(row)[1]
            await self._end(row["lease_token"], row, attempt_status="killed",
                            handoff_status="NEEDS_HUMAN", reason=f"max_run_minutes ({limit})",
                            exit_class="killed", tail=tail)
        await self._process_ended(row)
        self.activity("handoff_killed", self.config, {**_ids(row), "minutes": limit}, "ok")

    # -- exits -------------------------------------------------------------------------

    def _read_output(self, row: dict) -> tuple[str, str]:
        """(text to parse for the session id, tail to classify and quote)."""
        path = row.get("output_path")
        if not path:
            return "", ""
        try:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if size <= 512 * 1024:
                    data = fh.read()
                else:  # Codex reports the thread first, Claude its result last
                    head = fh.read(64 * 1024)
                    fh.seek(size - 256 * 1024)
                    data = head + b"\n" + fh.read()
        except OSError:
            return "", ""
        text = data.decode("utf-8", errors="replace")
        return text, text[-self.settings.tail_chars:].strip()

    async def _on_exit(self, row: dict, *, returncode: int | None) -> None:
        # §4.1 rule 2: nothing is re-dispatched until the old group is confirmed dead.
        if not await self.procs.kill_group(row.get("pgid") or row.get("pid"),
                                           self.settings.kill_grace_seconds):
            self.activity("handoff_kill_unconfirmed", self.config, _ids(row), "error")
            return
        text, tail = self._read_output(row)
        runtime = row.get("runtime") or ""
        adapter = self.adapters.get(runtime)
        session_out = adapter.parse_session_id(text) if adapter else None
        token = row["lease_token"]
        attempt = await self.bus._attempt_by_token(token) or {}
        status = attempt.get("attempt_status")

        profile = await self.bus.get_profile(row.get("to_agent") or "") or {}
        require_linked = bool(profile.get("require_linked_session"))
        session_in = row.get("session_id_in")

        if session_out:
            await self.bus.gw.run("handoff_bus.record_session_out",
                                  {"attempt_id": row["attempt_id"], "session_id_out": session_out})

        # Phase 0C (#2): fail closed on require_linked_session when a resumed run succeeds
        # with either a missing session_id_out or a mismatched session_id_out != session_id_in.
        # Also quarantine any follow-up handoff emitted before exit verification completed.
        if require_linked and session_in and (status == "completed" or returncode == 0):
            mismatch_reason: str | None = None
            exit_cls: str | None = None
            if not session_out:
                mismatch_reason = f"session_id_unverified (expected {session_in}, CLI emitted no session UUID)"
                exit_cls = "session_id_unverified"
            elif session_out != session_in:
                mismatch_reason = f"session_id_mismatch (expected {session_in}, got {session_out})"
                exit_cls = "session_id_mismatch"
            if mismatch_reason:
                await self.bus.set_profile_session_state(
                    agent_id=row.get("to_agent") or "", session_state="relink_required"
                )
                follow = attempt.get("follow_up_handoff_id") or (
                    (await self.bus.get_handoff(row["handoff_id"]) or {}).get("follow_up_handoff_id")
                )
                if follow:
                    await self._refuse(follow, mismatch_reason)
                if status == "completed":
                    # Phase 0D (P1): demote the completed card to NEEDS_HUMAN so an unverified/mismatched
                    # session can never remain an authoritative successful completion, while preserving
                    # response_summary / outcome / completion_source / completed_at as audit evidence.
                    await self.bus.gw.run(
                        "handoff_bus.demote_completed_to_needs_human",
                        {"handoff_id": row["handoff_id"], "reason": mismatch_reason},
                    )
                elif status == "running":
                    await self._end(
                        token, row,
                        attempt_status="failed_permanent",
                        handoff_status="NEEDS_HUMAN",
                        reason=mismatch_reason,
                        exit_code=returncode, exit_class=exit_cls,
                        session_id_out=session_out, tail=tail,
                    )
                self.activity("handoff_session_mismatch", self.config, _ids(row), "error")
                await self._process_ended(row)
                return

        if status == "completed":
            if session_out:
                await self._persist_session(row, session_out)
            follow = attempt.get("follow_up_handoff_id")
            sender_session = session_out or session_in
            if follow and sender_session:
                await self.bus.gw.run("handoff_bus.link_emitted_in",
                                      {"handoff_id": follow, "session_id": sender_session})
            self.activity("handoff_completed", self.config, _ids(row), "ok")
        elif status == "running":
            blocker = _agy_review_blocker(text, session_in) if runtime == "antigravity" else None
            from campy.brain.thalamus.handoff_failover import structured_quota
            if structured_quota(runtime, text):
                blocker = "provider_quota_exhausted: structured provider limit."
            if blocker:
                # A desktop binding can still be valid. Never rotate it or retry in a new chat.
                await self._end(token, row, attempt_status="failed_permanent",
                                handoff_status="NEEDS_HUMAN", reason=blocker, exit_code=returncode,
                                exit_class="failed_permanent", session_id_out=session_out)
                await self._process_ended(row)
                return
            settings = self.settings.runtimes.get(runtime) or RuntimeSettings()
            klass = classify_exit(completed=False, returncode=returncode, output_tail=tail,
                                  runtime=runtime, resumed=bool(session_in),
                                  session_missing_patterns=settings.session_missing_patterns)
            # Only persist a new/resumed session if the CLI exited cleanly (never on failed auth/crash).
            if session_out and returncode == 0 and klass == "exited_unreported":
                await self._persist_session(row, session_out)
            await self._apply_exit_class(row, klass, returncode, tail, session_out, profile=profile)
        await self._process_ended(row)

    async def _apply_exit_class(self, row: dict, klass: str, rc: int | None, tail: str,
                                session_out: str | None, *, profile: dict | None = None) -> None:
        token = row["lease_token"]
        hid = row.get("handoff_id")
        attempts = await self.bus.gw.run("handoff_bus.get_attempts_for_handoff", {"handoff_id": hid})
        prior = [a.get("attempt_status") for a in attempts or [] if a.get("attempt_id") != row["attempt_id"]]
        common = {"exit_code": rc, "exit_class": klass, "session_id_out": session_out, "tail": tail}

        if klass == "exited_unreported":
            # §4.1 rule 4: never success; the output tail is kept, quoted, as the response.
            await self._end(token, row, attempt_status="exited_unreported", handoff_status="NEEDS_HUMAN",
                            reason=_UNREPORTED_REASON, **common)
            self.activity("handoff_exited_unreported", self.config, {**_ids(row), "rc": rc}, "ok")
        elif klass == "failed_session_missing":
            await self._rotate_binding(row)
            prof = profile if profile is not None else (await self.bus.get_profile(row.get("to_agent") or "") or {})
            if prof.get("require_linked_session"):
                await self.bus.set_profile_session_state(
                    agent_id=row.get("to_agent") or "", session_state="relink_required"
                )
                await self._end(token, row, attempt_status="failed_session_missing",
                                handoff_status="NEEDS_HUMAN", reason="relink_required", **common)
            elif prior.count("failed_session_missing") >= self.settings.max_session_missing_retries:
                await self._end(token, row, attempt_status="failed_session_missing",
                                handoff_status="NEEDS_HUMAN", reason="session_missing_again", **common)
            else:
                await self._end(token, row, attempt_status="failed_session_missing",
                                handoff_status="PENDING", **common)
        elif klass == "failed_compaction":
            await self._end(
                token, row,
                attempt_status="failed_compaction",
                handoff_status="NEEDS_HUMAN",
                reason=f"compaction_limit_exceeded: {_last_line(tail, 120)} (upgrade CLI or select a newer runtime binary)",
                **common,
            )
        elif klass == "failed_transient":
            used = prior.count("failed_transient")
            if used >= self.settings.max_transient_retries:
                await self._end(token, row, attempt_status="failed_transient", handoff_status="NEEDS_HUMAN",
                                reason=f"transient_retries_exhausted: {_last_line(tail, 120)}", **common)
            else:
                backoff = self.settings.transient_backoff_seconds
                delay = backoff[min(used, len(backoff) - 1)] if backoff else 0
                after = self.clock() + timedelta(seconds=delay)
                await self._end(token, row, attempt_status="failed_transient", handoff_status="PENDING",
                                dispatch_after=after, **common)
                self.activity("handoff_retry_scheduled", self.config,
                              {**_ids(row), "delay_s": int(delay)}, "ok")
        else:
            reason = f"failed_permanent: rc={rc}" + (f": {_last_line(tail, 120)}" if tail else "")
            await self._end(token, row, attempt_status="failed_permanent", handoff_status="NEEDS_HUMAN",
                            reason=reason, **common)

    async def _end(self, token: str, row: dict, *, attempt_status: str, handoff_status: str,
                   reason: str | None = None, exit_code: int | None = None, exit_class: str | None = None,
                   session_id_out: str | None = None, tail: str | None = None,
                   dispatch_after: datetime | None = None) -> None:
        try:
            await self.bus.end_attempt(
                token, attempt_status=attempt_status, handoff_status=handoff_status,
                needs_human_reason=reason,
                response_summary=tail if attempt_status == "exited_unreported" else None,
                exit_code=exit_code, exit_class=exit_class, session_id_out=session_id_out,
                dispatch_after=dispatch_after,
            )
        except HandoffBusError:
            # complete_handoff won the race between our read and this write: the
            # attempt is completed, which is the outcome we want to keep.
            return

    async def _process_ended(self, row: dict) -> None:
        await self.bus.gw.run("handoff_bus.mark_process_ended",
                              {"attempt_id": row["attempt_id"], "now": self.clock()})
        self._children.pop(row["attempt_id"], None)

    async def _binding_for(self, row: dict) -> dict | None:
        agent = row.get("to_agent")
        if not agent:
            return None
        return await self.bus.session_binding(agent, row.get("plan_id") or "")

    async def _rotate_binding(self, row: dict) -> None:
        binding = await self._binding_for(row)
        if binding and binding.get("session_id") == row.get("session_id_in"):
            await self.bus.gw.run("handoff_bus.rotate_session_binding",
                                  {"binding_id": binding["binding_id"],
                                   "session_id": row.get("session_id_in")})
            self.activity("handoff_session_rotated", self.config, _ids(row), "ok")

    async def _persist_session(self, row: dict, session_out: str) -> None:
        """§6.1 step 7: always keep the session the CLI reported."""
        agent = row.get("to_agent")
        if not agent:
            return
        binding = await self._binding_for(row)
        if binding and row.get("session_id_in") and binding.get("session_id") == row.get("session_id_in"):
            plan_id = binding.get("bound_plan_id")   # rebind the one we resumed, keeping its app
            app = binding.get("app") or "cli"
        else:
            plan_id = row.get("plan_id")               # a fresh session belongs to this plan
            app = "cli"
        binding_id = await self.bus.bind_session(
            agent_id=agent, plan_id=plan_id, session_id=session_out, app=app,
            runtime=row.get("runtime"), cli_version_seen=row.get("cli_version"))
        await self.bus.gw.run("handoff_bus.mark_session_resumed",
                              {"binding_id": binding_id, "now": self.clock()})

    # -- §6.1 dispatch ---------------------------------------------------------------------

    async def dispatch_pending(self) -> None:
        now = self.clock()
        backstop = timedelta(hours=self.settings.backstop_hours)
        rows = await self.bus.gw.run("handoff_bus.list_dispatchable", {"now": now})
        live_rows = await self.bus.gw.run("handoff_bus.list_live_processes", {}) or []
        live_handoffs = {r.get("handoff_id") for r in live_rows if r.get("handoff_id")}
        keys_taken: set[str] = set()
        roots: list[str] | None = None
        for row in rows or []:
            hid = row["handoff_id"]
            # Phase 0D (P1): never dispatch a follow-up handoff before its parent attempt's
            # process exits and completes post-exit session verification.
            if row.get("reply_to_handoff_id") and row["reply_to_handoff_id"] in live_handoffs:
                continue
            since = row.get("pending_since") or row.get("created_at")
            if isinstance(since, datetime) and now - since > backstop:
                await self.bus.gw.run("handoff_bus.expire_pending",
                                      {"handoff_id": hid, "cutoff": now - backstop,
                                       "reason": "freshness_backstop"})
                self.activity("handoff_needs_human", self.config,
                              {"handoff": hid, "reason": "freshness_backstop"}, "ok")
                continue
            profile = await self.bus.get_profile(row.get("to_agent") or "")
            if (profile or {}).get("delivery_mode") == "desktop_file_exchange":
                continue  # Owned exclusively by FileExchangeDriver (one consumer per card)
            runtime = (profile or {}).get("runtime")
            adapter = self.adapters.get(runtime or "")
            if profile is None or adapter is None:
                continue
            problem = permission_mode_problem(profile.get("permission_mode"))
            if problem:
                await self._refuse(hid, problem)    # §6.5: a profile stored before the Phase 3 guard
                continue
            if roots is None:
                roots = await self.bus.allowed_roots()
            cwd = profile.get("cwd") or ""
            if not is_under_root(cwd, roots) or not os.path.isdir(cwd):
                await self._refuse(hid, "cwd_not_allowed")    # §6.5: checked again at dispatch
                continue
            if runtime == "antigravity":
                agy_bin = (profile.get("runtime_bin") or "").strip() or getattr(adapter, "bin", "agy")
                caps = probe_antigravity_capabilities(agy_bin, path=self.settings.path)
                if not caps.get("auto_wake_supported"):
                    await self._refuse(
                        hid,
                        f"antigravity_cli_incompatible: {caps.get('upgrade_hint') or 'missing required flags'}",
                    )
                    continue
            session_id = row.get("session_id")
            if profile.get("require_linked_session"):
                if profile.get("session_state") == "relink_required" or not session_id:
                    if profile.get("session_state") != "relink_required":
                        await self.bus.set_profile_session_state(
                            agent_id=profile["agent_id"], session_state="relink_required"
                        )
                    await self._refuse(hid, "relink_required")
                    continue
            key = f"{runtime}|{session_id}" if session_id else None
            if key and key in keys_taken:
                continue
            if str(row.get("plan_id") or "").startswith("pln_") and len(row["plan_id"]) == 36:
                from campy.brain.thalamus.review_routes import validate_dispatch
                if not await validate_dispatch(self.bus, row):
                    await self._refuse(hid, "review_route_changed")
                    continue
            claim = await self.bus.claim(hid, runtime=runtime, session_id=session_id,
                                         failover_rules=(self.config.get("handoff") or {}).get("failover") or {})
            if claim is None:
                continue  # lost the CAS, or the session became busy
            if key:
                keys_taken.add(key)
            await self._launch(claim, row, profile, adapter)

    async def _refuse(self, handoff_id: str, reason: str) -> None:
        """PENDING -> NEEDS_HUMAN without dispatching (a cutoff in the future always applies)."""
        await self.bus.gw.run("handoff_bus.expire_pending",
                              {"handoff_id": handoff_id, "cutoff": self.clock() + timedelta(days=36500),
                               "reason": reason})
        self.activity("handoff_needs_human", self.config, {"handoff": handoff_id, "reason": reason}, "ok")

    async def _launch(self, claim: Any, row: dict, profile: dict, adapter: RuntimeAdapter) -> None:
        hid = claim.handoff_id
        session_id = row.get("session_id")
        notes = await self._brief_notes(hid, claim.attempt_id, resuming=bool(session_id))
        from campy.brain.thalamus.handoff_brief import build_dispatch_brief
        brief = await build_dispatch_brief(self.bus, hid, lease_token=claim.lease_token,
                                           session_id=session_id, notes=notes,
                                           assignment=getattr(claim, "assignment", ""))
        compiled_at = self.clock()

        folder = self.settings.output_dir / hid
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        output_path = folder / f"attempt-{claim.attempt_no or 1}.jsonl"
        settings = self.settings.runtimes.get(adapter.runtime) or RuntimeSettings()
        brief_path: Path | None = None
        if settings.prompt_via == "arg":
            cmd = adapter.command(profile, session_id, brief)
        else:
            brief_path = folder / f".brief-{claim.attempt_id}.md"
            fd = os.open(brief_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(brief)
            cmd = adapter.command(profile, session_id, None)

        version = await self._version(adapter)
        try:
            spawned = await self.procs.spawn(cmd, cwd=profile["cwd"],
                                             env=self._attempt_env(hid, row, claim.attempt_no),
                                             stdin_path=brief_path, output_path=output_path)
        except OSError as exc:
            _append_line(output_path, f"spawn failed: {exc}")
            await self._end(claim.lease_token, {"attempt_id": claim.attempt_id}, attempt_status="failed_permanent",
                            handoff_status="NEEDS_HUMAN",
                            reason=f"failed_permanent: could not start {cmd[0]}: {exc.strerror or exc}",
                            exit_class="failed_permanent")
            return
        finally:
            if brief_path is not None:
                try:
                    brief_path.unlink()   # the CLI holds it open as stdin; the file can go
                except OSError:
                    pass

        await self.bus.gw.run("handoff_bus.record_spawn", {
            "lease_token": claim.lease_token, "pid": spawned.pid, "pid_started_at": spawned.started_at,
            "pgid": spawned.pgid, "output_path": str(output_path), "cli_version": version,
            "brief_compiled_at": compiled_at,
        })
        self._children[claim.attempt_id] = spawned
        asyncio.ensure_future(self._wake_on_exit(spawned))
        if session_id:
            binding = await self.bus.session_binding(row.get("to_agent") or "", row.get("plan_id") or "")
            if binding and binding.get("session_id") == session_id:
                await self.bus.gw.run("handoff_bus.mark_session_resumed",
                                      {"binding_id": binding["binding_id"], "now": compiled_at})
        self.activity("handoff_dispatched", self.config, {
            "handoff": hid, "attempt": claim.attempt_no, "agent": row.get("to_agent"),
            "runtime": adapter.runtime, "resume": bool(session_id), "drift": claim.basis_drift,
        }, "ok")

    def _attempt_env(self, handoff_id: str, row: dict, attempt_no: int | None) -> dict[str, str]:
        """build_env plus, for the Phase 3 Stop-hook guard, which handoff this run is for.

        Only daemon-written ids (the handoff id, the human-set agent id, the
        attempt number and the board's port). Never the lease token: it is in the
        brief, and an environment variable is inherited by every tool the agent runs.
        """
        env = build_env(self.settings)
        if self.settings.stop_hook_guard:
            env["CAMPY_HANDOFF_ID"] = handoff_id
            env["CAMPY_HANDOFF_AGENT"] = str(row.get("to_agent") or "")
            env["CAMPY_HANDOFF_ATTEMPT"] = str(attempt_no or 1)
            env["CAMPY_WEB_PORT"] = str(self.settings.web_port)
        return env

    async def _wake_on_exit(self, spawned: Spawned) -> None:
        try:
            await spawned.wait()
        finally:
            self.wake()

    async def _brief_notes(self, handoff_id: str, attempt_id: str, *, resuming: bool) -> list[str]:
        """The dispatcher's own lines for this attempt (shown under the freshness header)."""
        attempts = await self.bus.gw.run("handoff_bus.get_attempts_for_handoff", {"handoff_id": handoff_id})
        earlier = [a for a in attempts or [] if a.get("attempt_id") != attempt_id]
        if not earlier:
            return []
        last = earlier[-1]
        notes = [(f"This is attempt {len(earlier) + 1}; attempt {len(earlier)} ended as "
                  f"{last.get('attempt_status')}.")]
        if last.get("attempt_status") == "failed_session_missing":
            where = ("this resumes a different session" if resuming
                     else "this is a fresh session")
            notes.append(f"The session this agent used before ({last.get('session_id_in')}) could not be "
                         f"resumed, so {where}: earlier turns of that session are not in it, and this "
                         "brief is the context you have.")
        return notes

    async def _version(self, adapter: RuntimeAdapter) -> str | None:
        if adapter.runtime not in self._versions:
            self._versions[adapter.runtime] = await self._cli_version_fn(self.settings.path, adapter)
        return self._versions[adapter.runtime]

    # -- §4.1 rule 7: one notification per NEEDS_HUMAN entry ------------------------------------

    async def notify_needs_human(self) -> int:
        sent = 0
        for row in await self.bus.gw.run("handoff_bus.list_needs_human_unnotified", {}) or []:
            hid = row["handoff_id"]
            rules = (self.config.get("handoff") or {}).get("failover") or {}
            if rules:
                from campy.brain.thalamus.handoff_failover import try_transfer
                if await try_transfer(self.bus, row, rules) in ("moved", "wait"):
                    continue
            now = self.clock()
            await self.bus.gw.run("handoff_bus.mark_notified", {"handoff_id": hid, "now": now})
            after = await self.bus.get_handoff(hid) or {}
            if after.get("status") != "NEEDS_HUMAN" or not after.get("notified_at"):
                continue  # retried or cancelled in between
            reason = row.get("needs_human_reason") or "needs_human"
            # Only daemon-written words: the id, the agent and the reason code.
            await self.notifier("Campy handoff needs you",
                                f"{hid} for {row.get('to_agent') or 'an agent'}: {reason}")
            self.activity("handoff_needs_human", self.config, {"handoff": hid, "reason": reason}, "ok")
            sent += 1
        return sent


    # -- Phase 3 (§7): one notification per approved handoff ------------------------------------

    async def notify_approved(self) -> int:
        """APPROVED outcomes. Same rules as NEEDS_HUMAN: the graph decides (a
        `notified_at` mark claimed before sending), and the text holds only
        daemon-written words: the id, the human-set agent id and the commit the
        daemon resolved. Only handoffs completed within the backstop window, so
        the first start after an upgrade does not announce old approvals."""
        if not self.settings.notify_approved:
            return 0
        sent = 0
        now = self.clock()
        since = now - timedelta(hours=self.settings.backstop_hours)
        rows = await self.bus.gw.run("handoff_bus.list_approved_unnotified", {"since": since}) or []
        for row in rows:
            hid = row["handoff_id"]
            await self.bus.gw.run("handoff_bus.mark_approved_notified", {"handoff_id": hid, "now": now})
            after = await self.bus.get_handoff(hid) or {}
            if after.get("status") != "COMPLETED" or not after.get("notified_at"):
                continue
            commit = _short_sha(row.get("reviewed_commit"))
            message = f"{hid} approved by {row.get('to_agent') or 'an agent'}"
            if commit:
                message += f" at {commit}"
            await self.notifier("Campy handoff approved", message)
            self.activity("handoff_approved_notified", self.config, {"handoff": hid}, "ok")
            sent += 1
        return sent

    # -- Phase 3: attempt-output retention (Neon's call on Phase 2 (e)) ----------------------------

    async def maybe_sweep_outputs(self, *, force: bool = False) -> dict | None:
        days = self.settings.output_retention_days
        if days <= 0:
            return None
        now = self.clock()
        interval = timedelta(hours=max(self.settings.sweep_interval_hours, 0.0))
        if not force and self._last_sweep is not None and now - self._last_sweep < interval:
            return None
        self._last_sweep = now
        open_rows = await self.bus.gw.run("handoff_bus.board_handoffs",
                                          {"since": now + timedelta(days=36500)}) or []
        keep = {r["handoff_id"] for r in open_rows if r.get("handoff_id")}
        result = await asyncio.to_thread(
            sweep_attempt_outputs, self.settings.output_dir,
            cutoff=now - timedelta(days=days), keep=keep,
            brief_cutoff=now - timedelta(hours=1))
        if result["files"] or result["briefs"]:
            self.activity("handoff_outputs_swept", self.config, result, "ok")
        return result


def _short_sha(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if len(text) < 7 or any(ch not in "0123456789abcdef" for ch in text):
        return None
    return text[:12]


def sweep_attempt_outputs(output_dir: Path, *, cutoff: datetime, keep: set[str],
                          brief_cutoff: datetime | None = None) -> dict:
    """Delete attempt output files last written before `cutoff`.

    Layout (Phase 2): `<output_dir>/<handoff_id>/attempt-<n>.jsonl`, plus a
    `.brief-<attempt>.md` that normally lives only until the CLI opens it.
    Rules:
    - handoffs in `keep` (PENDING, DISPATCHED or NEEDS_HUMAN) are left whole:
      a running CLI is still writing, and a person deciding a NEEDS_HUMAN entry
      may need the output;
    - only regular files with those two name shapes, one level down; symlinks
      and anything else are never followed or touched, so the sweep cannot
      leave `output_dir`;
    - a leftover brief (a crash between writing it and the spawn) goes after
      `brief_cutoff` whatever the handoff's state, because it holds a lease token;
    - a handoff folder left empty is removed.
    Plain name checks, no regex. Returns counts for the activity log.
    """
    out = {"files": 0, "briefs": 0, "folders": 0, "bytes": 0}
    root = Path(output_dir)
    try:
        entries = list(os.scandir(root))
    except OSError:
        return out
    cut = cutoff.timestamp()
    brief_cut = (brief_cutoff or cutoff).timestamp()
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            files = list(os.scandir(entry.path))
        except OSError:
            continue
        kept_folder = entry.name in keep
        for f in files:
            try:
                if f.is_symlink() or not f.is_file(follow_symlinks=False):
                    continue
                st = f.stat(follow_symlinks=False)
            except OSError:
                continue
            name = f.name
            is_brief = name.startswith(".brief-") and name.endswith(".md")
            is_output = name.startswith("attempt-") and name.endswith(".jsonl")
            if is_brief and st.st_mtime < brief_cut:
                key = "briefs"
            elif is_output and not kept_folder and st.st_mtime < cut:
                key = "files"
            else:
                continue
            try:
                os.unlink(f.path)
            except OSError:
                continue
            out[key] += 1
            out["bytes"] += st.st_size
        if not kept_folder:
            try:
                os.rmdir(entry.path)          # only succeeds when the folder is empty
                out["folders"] += 1
            except OSError:
                pass
    return out


async def _no_notify(title: str, message: str) -> None:
    return None


async def _cli_version(path: str, adapter: RuntimeAdapter) -> str | None:
    binary = adapter.command({}, None, "")[0]
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={"PATH": path, "HOME": os.environ.get("HOME", "")})
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
    except (OSError, TimeoutError):
        return None
    return _last_line(out.decode("utf-8", errors="replace"), 80) or None


def _append_line(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _ids(row: dict) -> dict:
    return {"handoff": row.get("handoff_id"), "attempt": row.get("attempt_no"),
            "agent": row.get("to_agent"), "runtime": row.get("runtime")}


# ---------------------------------------------------------------------------
# §6.4: the B342 scheduled restart waits for running attempts
# ---------------------------------------------------------------------------

async def defer_while_attempts_run(
    has_running: Callable[[], Awaitable[bool]],
    *,
    cap_seconds: float,
    poll_seconds: float = 30.0,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Wait until no attempt is running, at most `cap_seconds`. Returns what happened."""
    start = monotonic()
    while True:
        try:
            busy = await has_running()
        except Exception:  # noqa: BLE001
            busy = False   # a broken check must not block the restart forever
        waited = monotonic() - start
        if not busy:
            return {"waited_s": round(waited, 1), "gave_up": False}
        if waited >= cap_seconds:
            return {"waited_s": round(waited, 1), "gave_up": True}
        await sleep(min(poll_seconds, max(0.0, cap_seconds - waited)) or poll_seconds)


# ---------------------------------------------------------------------------
# `campy handoff ...` through the daemon (Phase 1 PLAN #12, Neon's note)
# ---------------------------------------------------------------------------

ADMIN_PREFIX = "handoff_admin."
ADMIN_METHODS = ("profile_set", "list", "status", "retry", "cancel", "stop")


async def handle_admin_call(method: str, params: dict, db: Any, *, config: dict | None = None) -> dict:
    """The human CLI's verbs, run inside the daemon that holds the store's
    writer lock. Socket-only: not MCP tools, not in TOOL_HANDLERS, so neither
    tools/list nor the HTTP /mcp transport offers them to agents. The result
    is JSON-safe (datetimes as ISO text): the socket writer has no encoder."""
    return _json_safe(await _admin(method.removeprefix(ADMIN_PREFIX), dict(params or {}), db, config=config))


async def _admin(verb: str, params: dict, db: Any, *, config: dict | None = None) -> dict:
    bus = HandoffBus(db)
    try:
        if verb == "profile_set":
            aid = (params.get("agent_id") or "").strip()
            rt = (params.get("runtime") or "").strip()
            existing = await bus.get_profile(aid) if aid else None
            same_rt = bool(existing and existing.get("runtime") == rt)

            for bfield in ("require_linked_session", "remote_exposed", "allow_file_exchange_ack"):
                if bfield in params and params[bfield] is not None and not isinstance(params[bfield], bool):
                    raise HandoffBusError("invalid_field", f"{bfield} must be a boolean.")

            if "delivery_mode" in params:
                delivery_mode = params.get("delivery_mode")
            elif same_rt:
                delivery_mode = existing.get("delivery_mode")
            else:
                delivery_mode = None

            if "allowed_followup_agents" in params:
                raw_followups = params.get("allowed_followup_agents")
                if isinstance(raw_followups, str):
                    followups = [a.strip() for a in raw_followups.split(",") if a.strip()]
                elif isinstance(raw_followups, list):
                    followups = [str(a).strip() for a in raw_followups if str(a).strip()]
                else:
                    followups = None
            elif same_rt and existing.get("allowed_followup_agents_json"):
                try:
                    parsed_fu = json.loads(str(existing["allowed_followup_agents_json"]))
                    followups = [str(a).strip() for a in parsed_fu if str(a).strip()] if isinstance(parsed_fu, list) else None
                except Exception:
                    followups = None
            else:
                followups = None

            if "allow_file_exchange_ack" in params and params["allow_file_exchange_ack"] is not None:
                allow_fx_ack = params["allow_file_exchange_ack"]
            elif same_rt:
                allow_fx_ack = bool(existing.get("allow_file_exchange_ack"))
            else:
                allow_fx_ack = False

            profile = await bus.set_profile(
                agent_id=aid, runtime=rt,
                cwd=params.get("cwd") or "", permission_mode=params.get("permission_mode"),
                allowed_tools=list(params.get("allowed_tools") or []),
                max_rounds=params.get("max_rounds"), max_run_minutes=params.get("max_run_minutes"),
                default_model=params.get("default_model"),
                require_linked_session=bool(params.get("require_linked_session")),
                runtime_bin=params.get("runtime_bin"),
                remote_exposed=bool(params.get("remote_exposed")),
                delivery_mode=delivery_mode,
                allowed_followup_agents=followups,
                allow_file_exchange_ack=allow_fx_ack)
            return {"profile": profile}
        if verb == "list":
            return {"handoffs": await bus.list_handoffs(status=params.get("status"),
                                                       limit=int(params.get("limit") or 50))}
        if verb == "status":
            return await bus.status(plan_id=params.get("plan_id"), handoff_id=params.get("handoff_id"))
        if verb == "retry":
            out = await bus.human_retry(params.get("handoff_id") or "",
                                        reset_rounds=bool(params.get("reset_rounds")))
            request_wake()
            return out
        if verb == "cancel":
            return await bus.human_cancel(params.get("handoff_id") or "")
        if verb == "stop":
            hid = (params.get("handoff_id") or "").strip()
            handoff = await bus.get_handoff(hid)
            if handoff is None:
                raise HandoffBusError("handoff_not_found", f"No handoff {hid!r}.")
            if handoff.get("status") != "DISPATCHED":
                raise HandoffBusError(
                    "not_running",
                    f"Only DISPATCHED handoffs can be stopped; this one is {handoff.get('status')}.",
                    handoff_id=hid, status=handoff.get("status"),
                )
            live = await bus.gw.run("handoff_bus.list_live_processes", {}) or []
            unspawned = await bus.gw.run("handoff_bus.list_unspawned_attempts", {}) or []
            target = next(
                (dict(r) for r in (*live, *unspawned) if r.get("handoff_id") == hid),
                None,
            )
            killed_pid = None
            if target is not None:
                pgid_or_pid = target.get("pgid") or target.get("pid")
                if pgid_or_pid:
                    killed_pid = int(pgid_or_pid)
                    grace = DispatcherConfig.from_config(config).kill_grace_seconds
                    try:
                        confirmed = await ProcessOps().kill_group(killed_pid, grace_seconds=grace)
                    except Exception as exc:
                        _logger.warning("stop kill_group failed for pid=%s", killed_pid, exc_info=True)
                        raise HandoffBusError(
                            "kill_unconfirmed",
                            f"Could not confirm process group {killed_pid} exited: {exc}",
                            handoff_id=hid, pid=killed_pid,
                        ) from exc
                    if not confirmed:
                        raise HandoffBusError(
                            "kill_unconfirmed",
                            f"Process group {killed_pid} did not exit after SIGTERM/SIGKILL; keeping handoff DISPATCHED.",
                            handoff_id=hid, pid=killed_pid,
                        )
                await bus.end_attempt(
                    target["lease_token"],
                    attempt_status="killed",
                    handoff_status="CANCELLED",
                    response_summary="Stopped by user from Handoff Board.",
                    exit_class="killed",
                )
                await bus.gw.run(
                    "handoff_bus.mark_process_ended",
                    attempt_id=target["attempt_id"],
                    now=bus.clock(),
                )
                # Phase 5C: clean up any ephemeral file-exchange directory for stopped attempts
                fx_root = DispatcherConfig.from_config(config).file_exchange_root
                if fx_root is not None and not pgid_or_pid:
                    from campy.brain.brainstem.handoff_file_exchange import CopilotDesktopAdapter, FileExchangeContext
                    fx_adapter = CopilotDesktopAdapter(fx_root)
                    try:
                        fx_adapter.cleanup(FileExchangeContext(
                            agent_id=str(handoff.get("to_agent") or ""),
                            handoff_id=hid,
                            attempt_id=str(target["attempt_id"]),
                            delivery_id=str(handoff.get("plan_id") or hid),
                            session_id=str(target.get("session_id_in") or "cancelled"),
                            expires_at=bus.clock(),
                        ))
                    except Exception:
                        _logger.debug("file-exchange cleanup on stop ignored for %s", hid, exc_info=True)
            else:
                await bus.gw.run("handoff_bus.human_cancel", handoff_id=hid, now=bus.clock())
            request_wake()
            return {"handoff_id": hid, "status": "CANCELLED", "killed_pid": killed_pid}
    except HandoffBusError as exc:
        return exc.to_dict()
    return {"error": {"code": "unknown_method", "message": f"Unknown handoff admin method {verb!r}."}}


def _json_safe(value: Any) -> Any:
    def _default(obj: Any) -> Any:
        return obj.isoformat() if hasattr(obj, "isoformat") else str(obj)
    return json.loads(json.dumps(value, default=_default))
