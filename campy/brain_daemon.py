"""
brain_daemon.py — HippoCampy Daemon

Entry point. On startup:
  1. Load campy.toml
  2. Pre-warm sentence-transformers model
  3. Initialize Kùzu schema (idempotent)
  4. Load gist centroids + schema.org routing table
  5. Initialize LLM client (Ollama default; degrades gracefully if unavailable)
  6. Start Loop worker asyncio task (Gated Consolidation Loop, M3+)
  7. Start Unix domain socket IPC server (JSON-RPC 2.0)
  8. Start background sweep asyncio task

IPC: JSON-RPC 2.0 over the active Campy runtime socket.
Concurrency: single asyncio event loop, asyncio.Lock for all Kùzu writes.
"""

import asyncio
import dataclasses
import collections
import gc
import inspect
import json
import logging
import logging.handlers
import os

# B590: Ensure ONNX Runtime telemetry is disabled before any model/embedder import.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
import random
import re
import resource
import signal
import socket
import subprocess
import tempfile
import sys
from datetime import datetime, timezone
from pathlib import Path

_logger = logging.getLogger(__name__)

# --- B423: bounded daemon.log via an in-process rotating handler ------------
# Before B423, daemon.log was launchd's StandardOut/ErrorPath redirect and grew
# without bound (found at 69 MB). The launchd redirect now points at a tiny
# daemon.boot.log (pre-init safety net); the daemon owns daemon.log itself via a
# RotatingFileHandler, and routes print()/stdout/stderr through it so operational
# output stays captured and size-capped. Overridable via config["logging"].
_DEFAULT_DAEMON_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per file
_DEFAULT_DAEMON_LOG_BACKUPS = 5                    # → ~60 MB ceiling total


class _StreamToLogger:
    """Minimal file-like object that forwards writes to a logger, line by line.

    Lets `print(...)` and any residual stdout/stderr from the daemon land in the
    rotating daemon.log (bounded) instead of an unbounded launchd redirect. Only
    the methods callers actually use are implemented; `isatty()` is False so no
    library mistakes this for a terminal."""

    def __init__(self, logger: logging.Logger, level: int) -> None:
        self._logger = logger
        self._level = level
        self._buf = ""

    def write(self, message: str) -> int:
        if not isinstance(message, str):
            message = str(message)
        self._buf += message
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line:
                self._logger.log(self._level, line)
        return len(message)

    def flush(self) -> None:
        if self._buf.strip():
            self._logger.log(self._level, self._buf.rstrip())
        self._buf = ""

    def isatty(self) -> bool:
        return False


def _build_daemon_log_handler(
    log_path: "Path | str",
    max_bytes: int = _DEFAULT_DAEMON_LOG_MAX_BYTES,
    backup_count: int = _DEFAULT_DAEMON_LOG_BACKUPS,
) -> logging.handlers.RotatingFileHandler:
    """Build the size-rotating handler for daemon.log. Pure (no global state) so
    it is unit-testable; `_setup_daemon_logging` wires it into the process."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = logging.handlers.RotatingFileHandler(
        str(log_path), maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    return handler


def _setup_daemon_logging(config: "dict | None" = None) -> None:
    """Install the rotating daemon.log handler on the root logger and route
    stdout/stderr through it. Called once at the very top of `main()`, before
    anything else can log or print. Best-effort: on any failure, fall back to the
    prior stderr `basicConfig` so the daemon still starts and stays debuggable."""
    try:
        from campy.paths import get_daemon_log_path

        cfg = (config or {}).get("logging", {}) if isinstance(config, dict) else {}
        max_bytes = int(cfg.get("daemon_max_bytes", _DEFAULT_DAEMON_LOG_MAX_BYTES))
        backups = int(cfg.get("daemon_backup_count", _DEFAULT_DAEMON_LOG_BACKUPS))
        handler = _build_daemon_log_handler(get_daemon_log_path(), max_bytes, backups)
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        root.handlers[:] = [handler]
        # Route print()/stray writes into the same bounded, rotating log.
        sys.stdout = _StreamToLogger(logging.getLogger("campy.stdout"), logging.INFO)
        sys.stderr = _StreamToLogger(logging.getLogger("campy.stderr"), logging.ERROR)
    except Exception:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        logging.getLogger(__name__).exception("B423: daemon-log rotation setup failed; using stderr")

import uvicorn
from campy.brain.hippocampus.graph.gateway import get_gateway

from campy.brain.auth import (
    FORBIDDEN_PARAM_KEYS,
    IAMPrincipalResolver,
    LocalSingleUserResolver,
    Principal,
    TransportContext,
    required_scope_for,
)
from campy.brain.brainstem.activity_log import compact_details, emit_activity
from campy.brain.brainstem.config import load_config
from campy.brain.brainstem.handoff_dispatcher import (
    ADMIN_PREFIX as HANDOFF_ADMIN_PREFIX,
    DispatcherConfig as HandoffDispatcherConfig,
    HandoffDispatcher,
    defer_while_attempts_run,
    handle_admin_call as handle_handoff_admin_call,
)
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.sensory_cortex.capture import (
    CaptureEvent,
    CaptureJournal,
    ClaudeCodeSessionConnector,
    CodexSessionConnector,
    VSCodeChatSessionConnector,
)
from campy.brain.hippocampus.graph import embeddings as emb
from campy.brain.hippocampus.graph.router import WorkspaceRouter
from campy.brain.hippocampus.schema import init_schema
from campy.brain.thalamus.tools import TOOL_HANDLERS, init_loop_queue
from campy.brain.llm.provider import create_llm_client, create_llm_client_for_step
from campy.brain.temporal_lobe.loop import step2_gist, step3_schema_org
from campy.brain.temporal_lobe.loop.orchestrator import run_loop
from campy.brain.temporal_lobe.loop.tracker_branch import tracker_side_branch_enabled, warn_if_tracker_without_admission
from campy.brain.hippocampus.observations import observations_enabled
from campy.brain.temporal_lobe.observations import (
    ObservationWorkerStats,
    log_roles_counts,
    process_turn as process_observation_turn,
)
from campy.brain.thalamus.tools._shared import init_observation_queue
from campy.brain.brainstem import lasting_batch
from campy.brain.brainstem.phase import get_phase
from campy.brain.brainstem.sweep import run_sweep
from campy.paths import (
    get_daemon_socket_path,
    get_database_path,
    get_workspace_root,
    primary_runtime_dir,
)

SOCKET_PATH = get_daemon_socket_path()
DB_PATH     = get_database_path()
# D3 fix: package-relative seed path — GistSeedExamples.md lives alongside
# the repo, not in a hardcoded OneDrive path that only works on DJ's machine.
SEED_PATH   = Path(__file__).parent / "InvertorsDocs" / "GistSeedExamples.md"

# B315 Task 3 — incremental adoption via signature inspection. Computed once
# at import rather than per-dispatch: a handler "wants" a principal if its
# real signature (see _shared.py::_with_phase's `__wrapped__` note — most
# TOOL_HANDLERS entries are wrapped, and inspect.signature() follows
# `__wrapped__` to the underlying function automatically) declares a
# `principal` parameter. This is a deliberate tradeoff: slightly implicit,
# in exchange for not rewriting ~40 handler signatures in one commit. The
# end state is mandatory — scripts/check_principal_ratchet.py drives the
# non-adopting count to zero, at which point this inspection branch and the
# `principal` default go away and the parameter becomes required on every
# handler.
_WANTS_PRINCIPAL = {
    name for name, fn in TOOL_HANDLERS.items()
    if "principal" in inspect.signature(fn).parameters
}

# B315 Task 5 — forbidden-key guard. Re-exported from campy.brain.auth (the
# canonical set) under the name the card's pseudocode uses at the call site.
_FORBIDDEN_PARAM_KEYS = FORBIDDEN_PARAM_KEYS

_CAPTURE_CONNECTORS = {
    "codex": CodexSessionConnector,
    "claude_code": ClaudeCodeSessionConnector,
    "vscode": VSCodeChatSessionConnector,
}


class ForbiddenParamError(Exception):
    """Raised by `route_tool_call` when `params` contains a B315 forbidden key."""

    def __init__(self, key: str):
        self.key = key
        super().__init__(f"Invalid params: {key!r} must not be supplied by the caller")


class UnknownMethodError(Exception):
    """Raised by `route_tool_call` when `method` is not a registered tool."""

    def __init__(self, method: str):
        self.method = method
        super().__init__(f"Unknown method: {method}")


def arc_tools_exposed(config: "dict | None") -> bool:
    """B425: whether the 17 ``arc_*`` puzzle tools are advertised on
    ``tools/list`` and callable. Defaults to True so the ARC client keeps
    working; a deployment that does not host ARC (e.g. the platform's remote
    service) sets ``config["arc"]["expose_tools"] = false`` to drop them from
    the surface entirely."""
    try:
        return bool((config or {}).get("arc", {}).get("expose_tools", True))
    except (AttributeError, TypeError):
        return True


async def route_tool_call(method: str, params: dict, db, config: dict, principal: Principal):
    """Shared chokepoint for invoking a `TOOL_HANDLERS` entry.

    B325: used by BOTH the Unix-socket JSON-RPC dispatcher (`_dispatch`,
    below) and the streamable-HTTP MCP transport
    (`web/server.py::_dispatch_mcp`) — see docs/transport-audit.md's
    "IPC Dispatch Divergence" section, which this function exists to
    close. Applies B315's forbidden-key guard and Task 3's
    principal-threading convention identically on every transport, so
    principal derivation, the forbidden-key guard, and (B316) workspace
    routing cannot drift between transports the way the two dispatch
    paths already had before this card.

    Raises `ForbiddenParamError` if `params` contains a B315 forbidden
    key, `UnknownMethodError` if `method` is not registered. Any exception
    a handler itself raises propagates unchanged — callers translate both
    into their own transport's error envelope.
    """
    if isinstance(params, dict):
        offending = _FORBIDDEN_PARAM_KEYS & params.keys()
        if offending:
            offending_key = sorted(offending)[0]
            _logger.warning(
                "Rejected request: forbidden param key %r (method=%s, subject_id=%s)",
                offending_key, method, principal.subject_id,
            )
            raise ForbiddenParamError(offending_key)

    handler = TOOL_HANDLERS.get(method)
    if not handler:
        raise UnknownMethodError(method)

    # B425: when arc_* tools are disabled for this deployment, treat them as
    # unregistered — so disabling them on tools/list also blocks a caller who
    # knows the name and calls it directly.
    if method.startswith("arc_") and not arc_tools_exposed(config):
        raise UnknownMethodError(method)

    # B424: enforce the principal's scopes at the shared chokepoint. Read-only
    # tools need `memory.read`; everything else needs `memory.write` (fail-safe
    # default). Local/default-runtime principals hold both, so single-user
    # behaviour is unchanged; a restricted (e.g. read-only) remote principal is
    # rejected here — before any handler runs or the DB is touched. `.require()`
    # raises PermissionError, which each transport maps to its own error envelope.
    principal.require(required_scope_for(method))

    if method in _WANTS_PRINCIPAL:
        return await handler(params, db, config, principal=principal)
    return await handler(params, db, config)


def _socket_path() -> Path:
    """Return the daemon socket path, allowing sandbox-safe overrides."""
    configured = (
        os.environ.get("SIDEQUESTS_BRAIN_SOCKET")
        or os.environ.get("SIDEQUESTS_SOCKET_PATH")
        or os.environ.get("CAMPY_BRAIN_SOCKET")
        or os.environ.get("CAMPY_SOCKET_PATH")
    )
    if configured:
        return Path(configured).expanduser()
    return SOCKET_PATH


# B325 Task 2 — bind address as explicit, guarded configuration.
#
# Loopback addresses a bind_host is allowed to sit on without any auth
# resolver configured. Kept as a positive allowlist (rather than checking
# for specific non-loopback literals) so the guard below is correct for
# every non-loopback address there is, not just the handful anyone thought
# to list — see the module-level comment in tests/test_bind_guard.py for
# why a blocklist of "known-bad" hosts is the wrong shape for this check.
_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class BindGuardError(RuntimeError):
    """Raised at startup when the configured bind address would expose
    Campy's memory surface without authentication.

    This must be a HARD STARTUP FAILURE — refuse to listen, not warn —
    because Campy stores a customer's accumulated memory, and exposing it
    on a non-loopback interface without auth is a one-environment-variable
    mistake away from a serious breach. Raised synchronously from
    `BrainDaemon.start()`, before any socket or web server task is
    created, so the process never binds anything: an uncaught exception
    here propagates out of `main()` and exits the process instead of being
    logged-and-retried by the background-task restart machinery (which
    would turn a misconfiguration into a crash loop, not a hard failure).
    """


def _enforce_bind_guard(bind_host: str, auth_mode: str) -> None:
    """B325's single most important check: binding to any non-loopback
    address while no auth resolver is configured (`auth = "none"`) is a
    hard startup failure. Loopback + "none" (today's only supported local
    configuration) and non-loopback + a real auth mode ("iam"/"oidc") are
    both fine — this only rejects the one combination that would expose
    unauthenticated memory to the network.
    """
    if bind_host not in _LOOPBACK_BIND_HOSTS and auth_mode == "none":
        raise BindGuardError(
            f"Refusing to start: [server].bind_host={bind_host!r} is not "
            f"loopback ({sorted(_LOOPBACK_BIND_HOSTS)}) and [server].auth="
            f"{auth_mode!r}. Configure [server].auth to \"iam\" or \"oidc\" "
            "before binding to a non-loopback address, or leave bind_host "
            "on loopback for local-only use."
        )


def _build_http_principal_resolver(auth_mode: str, server_cfg: dict):
    """B325 Task 2/3 — the PrincipalResolver the streamable-HTTP transport
    uses, chosen from `[server].auth`. Mirrors `_enforce_bind_guard`'s
    view of the same config: "none" is only ever reachable on loopback (the
    guard already enforced that), so it is safe to reuse the same
    all-scopes local Principal the Unix socket uses. "iam" builds a real
    `IAMPrincipalResolver` (B325 Task 3). "oidc" is accepted as
    configuration (per the card) but has no resolver yet — fail loudly at
    startup rather than silently falling back to an unauthenticated mode.
    """
    if auth_mode == "none":
        return LocalSingleUserResolver()
    if auth_mode == "iam":
        return IAMPrincipalResolver(
            tenant_id=server_cfg.get("iam_tenant_id", "default"),
            workspace_id=server_cfg.get("iam_workspace_id", "default"),
            workspace_map=server_cfg.get("iam_workspace_map"),
            tenant_map=server_cfg.get("iam_tenant_map"),
            principal_scope_map=server_cfg.get("iam_principal_scope_map"),
            default_scopes=server_cfg.get("iam_default_scopes"),
        )
    if auth_mode == "oidc":
        raise BindGuardError(
            "[server].auth = \"oidc\" is accepted as configuration but no "
            "OIDC resolver is implemented yet (B325 follow-up card) — use "
            "\"iam\", or \"none\" on a loopback bind_host."
        )
    raise BindGuardError(f"[server].auth={auth_mode!r} is not a recognized auth mode")


# B342/B354/B365: vmmap-based physical-footprint parsing, ported from the
# root brain_daemon.py (which never shipped) -- see B365. Used by
# _periodic_footprint_watchdog below. _vmmap_swap_summary/_dump_memory_snapshot
# (B343/B344's on-demand SIGUSR1 debug snapshot) intentionally NOT ported in
# this step -- the watchdog doesn't need them; a separate small commit will
# port that feature.
_VMMAP_UNIT_MB = {"K": 1 / 1024, "M": 1.0, "G": 1024.0}


def _vmmap_size_to_mb(token: str) -> float | None:
    """Convert a vmmap-style size token ('1.9G', '640.2M', '512K') to MB."""
    m = re.match(r"([\d.]+)([KMG])", token)
    if not m:
        return None
    val, unit = m.groups()
    return float(val) * _VMMAP_UNIT_MB[unit]


def _vmmap_parsed(pid: int | None = None) -> dict:
    """B342/B354: single source of truth for parsing `vmmap -summary`.

    `vmmap -summary` on your own PID needs no elevated privileges. Returns
    a dict with `footprint_mb` (float, or None on any failure) plus the
    original display strings for human-readable output. Never raises --
    best-effort, so callers (a signal handler, a background watchdog task)
    can degrade gracefully (skip this check, log and move on) instead of
    crashing over a diagnostic read.
    """
    result = {
        "footprint_mb": None, "footprint_raw": None,
        "small_resident": None, "small_swapped": None, "error": None,
    }
    try:
        out = subprocess.run(
            ["vmmap", "-summary", str(pid if pid is not None else os.getpid())],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as e:
        result["error"] = str(e)
        return result

    for line in out.stdout.splitlines():
        if "Physical footprint:" in line and "peak" not in line:
            m = re.search(r"Physical footprint:\s+(\S+)", line)
            if m:
                result["footprint_raw"] = m.group(1)
                result["footprint_mb"] = _vmmap_size_to_mb(m.group(1))
        elif line.strip().startswith("MALLOC_SMALL") and "(empty)" not in line:
            tokens = [c for c in line.split() if re.match(r"^[\d.]+[KMG]$", c)]
            if len(tokens) >= 4:
                result["small_resident"] = tokens[1]
                result["small_swapped"] = tokens[3]
    return result


def _footprint_parsed(pid: int | None = None) -> dict:
    """B452: fast, JSON-structured alternative to `_vmmap_parsed()` for the
    automated watchdog specifically.

    `vmmap -summary`'s text-parsing path (`_vmmap_parsed` below) is correct
    but slow under load: confirmed live during B451's 43GB blowup, it
    repeatedly exceeded its own 10s timeout ("[FootprintWatchdog] vmmap check
    failed ... skipping this check", logged for hours), which is exactly when
    the watchdog most needs to see a real sample. `footprint -j` (also a
    built-in macOS diagnostic tool, no elevated privileges needed on your own
    PID, confirmed by direct A/B timing: 0.68s for vmmap -summary vs 0.039s
    for footprint at idle, and footprint stayed fast even sampled directly
    against the live 46GB blowup process) reads the same kernel-reported
    physical footprint but as a single struct read rather than a full memory
    map walk, and returns JSON instead of text to parse.

    Same return shape as `_vmmap_parsed()` (a drop-in replacement for that
    dict's contract) so callers don't need to change: `footprint_mb` (float,
    or None on any failure), `footprint_raw`, `small_resident`/`small_swapped`
    (from the MALLOC_SMALL category, when present), `error`. Never raises.

    Kept separate from `_vmmap_parsed()` rather than replacing it: the
    SIGUSR1 manual diagnostic snapshot (`_dump_memory_snapshot`) is a rare,
    operator-triggered, non-time-critical read where vmmap's fuller text
    output (used by `_vmmap_swap_summary` below) is more valuable than speed.
    """
    result = {
        "footprint_mb": None, "footprint_raw": None,
        "small_resident": None, "small_swapped": None, "error": None,
    }
    target_pid = pid if pid is not None else os.getpid()
    try:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            json_path = tf.name
        try:
            out = subprocess.run(
                ["footprint", "-j", json_path, "-p", str(target_pid)],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode != 0:
                result["error"] = out.stderr.strip() or f"footprint exited {out.returncode}"
                return result
            with open(json_path) as f:
                data = json.load(f)
        finally:
            try:
                os.unlink(json_path)
            except OSError:
                pass
    except Exception as e:
        result["error"] = str(e)
        return result

    processes = data.get("processes") or []
    if not processes:
        result["error"] = "footprint -j returned no process entries"
        return result

    footprint_bytes = processes[0].get("footprint")
    if footprint_bytes is None:
        result["error"] = "footprint -j output missing 'footprint' field"
        return result
    footprint_mb = footprint_bytes / (1024 * 1024)
    result["footprint_mb"] = footprint_mb
    result["footprint_raw"] = f"{footprint_mb:.1f}M"

    small = (processes[0].get("categories") or {}).get("MALLOC_SMALL")
    if small:
        result["small_resident"] = f"{small.get('dirty', 0) / (1024 * 1024):.1f}M"
        result["small_swapped"] = f"{small.get('swapped', 0) / (1024 * 1024):.1f}M"
    return result


def _vmmap_swap_summary() -> str:
    """B342: gc object counts and RSS both miss OS-level page compression/
    swap. B342's investigation found `ps`/`ru_maxrss`-style RSS readings can
    swing by hundreds of MB purely from macOS compressing pages, with no
    change in what the process actually holds -- the original B342 incident
    (5.4GB RSS, 99GB physical footprint) had 94.5GB of one malloc zone
    sitting swapped, which RSS alone never showed. Best-effort: if vmmap is
    unavailable or its output format changes, report that plainly rather
    than raising out of a signal handler. Formats `_vmmap_parsed()`'s
    result -- see that function for the actual parsing (B354 reuses it
    directly for its footprint-based watchdog, so there is one parser, not
    two different ones reading the same `vmmap` output).
    """
    parsed = _vmmap_parsed()
    if parsed["error"]:
        return f"(vmmap unavailable: {parsed['error']})"
    if parsed["footprint_raw"] is None:
        return "(vmmap output format not recognized -- see memory_debug.log history or run vmmap manually)"
    return (
        f"physical_footprint={parsed['footprint_raw']} "
        f"malloc_small_resident={parsed['small_resident'] or 'n/a'} "
        f"malloc_small_swapped={parsed['small_swapped'] or 'n/a'}"
    )


# ---------------------------------------------------------------------------
# B343/B344/B365: on-demand, in-process memory diagnostic (no external attach
# needed -- a process can always introspect itself; this sidesteps macOS's
# task_for_pid/sudo requirement for external profilers like py-spy). Ported
# from the root brain_daemon.py, which never shipped -- see B365.
# Trigger with: kill -USR1 <pid>
# Output: ~/.campy/memory_debug.log (created on first trigger)
#
# Deliberately does NOT use tracemalloc. It was tried and reverted, twice,
# on this exact daemon, 2026-08-21 -- kept here so it isn't tried a third
# time:
#   1. tracemalloc.start() unconditionally at process launch made a live
#      restart hang at ~98% CPU, unhealthy, for over a minute. Root cause:
#      it's expensive during the startup phase's allocation-heavy schema
#      init + embedding model load -- measured in isolation afterward,
#      tracemalloc.start(10) made schema init alone take 96s instead of 2s
#      (43x slower).
#   2. Fixed by starting tracemalloc lazily on first SIGUSR1 instead, well
#      after startup -- this looked safe (verified via a careful restart)
#      but left tracemalloc running continuously afterward, since nothing
#      ever called tracemalloc.stop(). ~24 minutes later the same daemon
#      was found pegged at 100%+ CPU and unresponsive again. Confirmed by
#      isolated test that lower depth doesn't fix it either: even
#      tracemalloc.start(1), the minimum, was ~8x slower on the same
#      schema-init benchmark (17.9s vs 2.2s) -- the overhead comes from
#      instrumenting every allocation, not primarily from traceback depth.
#      tracemalloc is not compatible with this daemon's allocation-heavy
#      workload (embedding model, KuzuDB's C++ extension) at any depth,
#      for continuous use.
#
# What this diagnostic does instead: gc.get_objects(), grouped by type
# name. Far coarser than a real allocation-site profile (it can show "N
# more dict objects than last time", not which line created them), but it
# is a single pass over already-live objects -- no per-allocation
# instrumentation, no ongoing cost after the call returns. Safe to leave
# wired up permanently. If a real allocation-site profile is ever needed,
# that requires a deliberate, supervised session against a disposable
# instance (not this shared daemon) with tracemalloc enabled for a known,
# bounded, consented window -- not something to wire into a signal handler
# on the production process again.
# ---------------------------------------------------------------------------

_MEMORY_DEBUG_LOG = primary_runtime_dir() / "memory_debug.log"
_last_type_counts = None


def _dump_memory_snapshot():
    """B343/B344: on-demand snapshot, triggered by `kill -USR1 <pid>`.

    Cheap by construction (see the module comment above for why tracemalloc
    is deliberately not used here): RSS high-water mark, total gc object
    count, top object-type counts (diffed against the previous trigger if
    there was one), and a `vmmap` physical-footprint/swap summary (B342 --
    see `_vmmap_swap_summary` for why RSS/gc counts alone are misleading).
    """
    global _last_type_counts

    now = datetime.now(timezone.utc).isoformat()
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KB on Linux
    vmmap_summary = _vmmap_swap_summary()

    objects = gc.get_objects()
    obj_count = len(objects)
    type_counts = collections.Counter(type(o).__name__ for o in objects)
    del objects  # don't hold the whole live-object list any longer than needed

    lines = [
        f"=== memory snapshot {now} ===",
        f"ru_maxrss={rss_kb} (bytes on macOS, KB on Linux -- high-water mark, not current RSS)",
        f"vmmap: {vmmap_summary}",
        f"gc object count={obj_count}",
        "",
        "-- top 15 object types by count --",
    ]
    for type_name, count in type_counts.most_common(15):
        lines.append(f"{type_name}: {count}")

    if _last_type_counts is not None:
        lines.append("")
        lines.append("-- top 15 type-count growth since last snapshot --")
        deltas = collections.Counter()
        for type_name, count in type_counts.items():
            delta = count - _last_type_counts.get(type_name, 0)
            if delta != 0:
                deltas[type_name] = delta
        for type_name, delta in deltas.most_common(15):
            lines.append(f"{type_name}: {'+' if delta > 0 else ''}{delta}")
    else:
        lines.append("")
        lines.append("(no prior snapshot -- this is the first dump, nothing to diff against yet)")

    lines.append("")
    _last_type_counts = type_counts

    _MEMORY_DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(_MEMORY_DEBUG_LOG, "a") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[MemoryDebug] Snapshot written to {_MEMORY_DEBUG_LOG}", flush=True)


def _stats_delta(before: ObservationWorkerStats, after: ObservationWorkerStats) -> dict:
    """Per-turn change in the Observation worker's counters (counts only)."""
    out: dict = {}
    for k, v in after.__dict__.items():
        if isinstance(v, dict):    # "rejected", "shacl_shapes" (B507): per-key counts
            prev = getattr(before, k, None) or {}
            changed = {r: n - prev.get(r, 0) for r, n in v.items() if n - prev.get(r, 0)}
            if changed:
                out[k] = changed
        elif v - getattr(before, k, 0):
            out[k] = v - getattr(before, k, 0)
    return out


def _enqueue_observation(daemon, item, message_id, role, session_id, speaker) -> None:
    """B472 Phase 3b: hand a finished user turn to the Observation worker. Never
    blocks and never raises: a full queue drops the newest turn (counted, logged)
    rather than slowing the Loop to wait for the LLM-bound worker. No queue (the
    default) means nothing happens. Called before the Loop queue's task_done, so
    `consolidation_pending` never dips to zero in between."""
    q = getattr(daemon, "_observation_queue", None)
    if q is None or role != "user" or not isinstance(item, tuple) or len(item) < 5:
        return   # disabled, assistant turn, or a document extract (4-tuple, not a Message)
    try:
        q.put_nowait((message_id, session_id, speaker))
    except asyncio.QueueFull:
        daemon._observation_stats.queue_dropped += 1
        print(f"[Observations] queue full ({q.maxsize}); dropped msg={str(message_id)[:8]} "
              f"(total dropped {daemon._observation_stats.queue_dropped})")
        emit_activity("observations", config=daemon.config, lane="status", status="queue_full",
                      details={"queue_max": q.maxsize, "dropped": daemon._observation_stats.queue_dropped})
    except Exception:
        _logger.exception("could not enqueue message for the Observation worker")


class BrainDaemon:

    def __init__(self, config: dict):
        self.config      = config
        self.db          = OxigraphClient(str(DB_PATH))
        self.running     = False
        self._llm_client = None   # set in start()
        self._centroids  = {}     # set in start()
        self._loop_queue: asyncio.Queue = asyncio.Queue()
        # B472 Phase 3b: only exists when [observations] enabled. Disabled
        # (the default): no queue, no worker task, nothing enqueued.
        self._observation_queue: asyncio.Queue | None = (
            asyncio.Queue(maxsize=max(1, int((config.get("observations") or {}).get("queue_max", 5000))))
            if observations_enabled(config) else None
        )
        self._observation_stats = ObservationWorkerStats()
        self._stale_projects: set[str] = set()
        self._last_file_regen: str | None = None
        # B315: local Campy is single-tenant cloud with auth stubbed — this
        # resolver always returns a real Principal (tenant "local",
        # workspace "local", every known scope), never None. Cloud
        # resolvers (OIDC/IAM) implement the same PrincipalResolver
        # Protocol; see campy/brain/auth.py and B325's IAMPrincipalResolver.
        self._principal_resolver = LocalSingleUserResolver()
        # B325: set for real in start() from [server].auth, once the bind
        # guard has passed. None until then — _start_web_server always
        # runs after start()'s guard check, so this is never used unset.
        self._http_principal_resolver = None
        # B316: constructed in start(), once the seed path / embedding
        # model needed by schema_init are known. None until then — code
        # that might run before start() (tests constructing BrainDaemon
        # directly) falls back to self.db, matching pre-B316 behavior.
        self._router: WorkspaceRouter | None = None
        # Handoff Bus Phase 2 (§6): the dispatcher, started in start().
        self._handoff_dispatcher: HandoffDispatcher | None = None

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    async def start(self):
        print("HippoCampy daemon starting...")

        # B325 Task 2 — bind guard, checked synchronously before anything
        # else starts. A misconfigured [server] block must be a hard
        # startup failure: raising here propagates out of main() and exits
        # the process, rather than surfacing as a background-task crash
        # that _restart_on_failure would just retry forever. Nothing is
        # bound — no IPC socket, no web/MCP server — if this raises.
        server_cfg = self.config.get("server", {})
        bind_host = server_cfg.get("bind_host", "127.0.0.1")
        auth_mode = server_cfg.get("auth", "none")
        _enforce_bind_guard(bind_host, auth_mode)
        self._http_principal_resolver = _build_http_principal_resolver(auth_mode, server_cfg)
        # Log the effective bind address and auth mode every time, so an
        # operator never has to guess whether the daemon is exposed.
        print(f"[server] bind_host={bind_host} auth={auth_mode}")

        # Configure embedding provider dispatch (sentence-transformers | ollama | openai)
        emb.configure(self.config)

        # Pre-warm embedder
        embedding_model = self.config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        print(f"Pre-warming embedder: {embedding_model}")
        emb.prewarm(embedding_model)

        # Initialize Kùzu schema (idempotent)
        seed_path = self._resolve_seed_path()
        init_schema(self.db, str(seed_path), embedding_model)

        # B316: WorkspaceRouter, rooted at the parent of the existing
        # DB_PATH — the same directory the pre-B316 single database has
        # always lived in. `local_db_path=DB_PATH` is what makes the
        # "local" workspace resolve to the pre-existing path with no
        # migration (see router.py's LOCAL_WORKSPACE_ID special case).
        # register("local", self.db) wires in the *already-open* client
        # from __init__ rather than letting get("local") open a second
        # kuzu.Database handle on the identical directory — Kùzu is
        # single-process-writer, so two live handles on one path is a
        # hazard, not just waste. schema_init is a thin async wrapper
        # around the same synchronous init_schema() just called above for
        # self.db, run in a thread so it doesn't block the event loop for
        # a newly-created workspace's first access.
        async def _schema_init_for_router(client: OxigraphClient) -> None:
            await asyncio.to_thread(init_schema, client, str(seed_path), embedding_model)

        self._router = WorkspaceRouter(
            get_workspace_root(), schema_init=_schema_init_for_router, local_db_path=DB_PATH,
        )
        self._router.register("local", self.db)

        # Load gist centroids (needed by Step 2 System 1 classifier)
        self._centroids = step2_gist.load_centroids(self.db)
        print(f"Loaded {len(self._centroids)} gist centroids.")

        # Load schema.org routing table into module cache (needed by Step 3)
        step3_schema_org.load_routing_table(self.db)
        print("Loaded schema.org routing table.")

        # Initialize LLM client (degrades gracefully to System 1 if unavailable)
        self._llm_client = create_llm_client(self.config)
        if self._llm_client:
            print(f"LLM provider ready: {self.config.get('llm', {}).get('provider', 'ollama')}")
        else:
            print("LLM provider unavailable. Loop running in System 1 (embedding) only mode.")

        # Wire loop queue into tools module
        init_loop_queue(self._loop_queue)
        init_observation_queue(self._observation_queue)

        # B367: campy/brain_daemon.py had zero emit_activity() calls anywhere
        # despite being the sole live implementation since B365 -- restored
        # from root's pre-shim history (git show 27e765e:brain_daemon.py).
        emit_activity("daemon", config=self.config, lane="status", status="started")

        # D2 fix: attach done callbacks so task crashes are logged and the task
        # is restarted rather than silently dying.
        def _restart_on_failure(task: asyncio.Task, coro_factory, *args):
            exc = task.exception() if not task.cancelled() else None
            if exc:
                _logger.exception(
                    "Background task '%s' died unexpectedly — restarting",
                    task.get_name(), exc_info=exc,
                )
                new_task = asyncio.create_task(coro_factory(*args),
                                               name=task.get_name())
                new_task.add_done_callback(
                    lambda t: _restart_on_failure(t, coro_factory, *args)
                )

        # Start Loop worker (Gated Consolidation Loop, M3)
        loop_task = asyncio.create_task(self._loop_worker(), name="loop_worker")
        loop_task.add_done_callback(
            lambda t: _restart_on_failure(t, self._loop_worker)
        )

        # B472 Phase 3b: Observation worker, only when enabled
        if self._observation_queue is not None:
            obs_task = asyncio.create_task(self._observation_worker(), name="observation_worker")
            obs_task.add_done_callback(
                lambda t: _restart_on_failure(t, self._observation_worker)
            )

        # Start background sweep
        sweep_interval = self.config.get("pruning", {}).get("sweep_interval_seconds", 300)
        sweep_task = asyncio.create_task(
            self._background_sweep(sweep_interval), name="background_sweep"
        )
        sweep_task.add_done_callback(
            lambda t: _restart_on_failure(t, self._background_sweep, sweep_interval)
        )

        # B587 v2: lasting facts, read by a larger local model while the machine is idle (default off)
        if lasting_batch.enabled(self.config):
            batch_task = asyncio.create_task(self._lasting_facts_batches(), name="lasting_facts_batches")
            batch_task.add_done_callback(
                lambda t: _restart_on_failure(t, self._lasting_facts_batches)
            )

        # B337/B365: Start periodic checkpoint task (memory spike mitigation).
        # Decouples checkpoint cadence from transaction commit boundaries,
        # allowing tuned checkpoints independent of write load. Ported from
        # the root brain_daemon.py, which never shipped -- see B365.
        # B349: fallback matches campy.toml's tuned shipped default (15s),
        # not the original untuned 60s -- see backlog/B311.md's round 8.
        checkpoint_interval = self.config.get("checkpoint", {}).get("interval_seconds", 15)
        if checkpoint_interval > 0:
            checkpoint_task = asyncio.create_task(
                self._periodic_checkpoint(checkpoint_interval), name="periodic_checkpoint"
            )
            checkpoint_task.add_done_callback(
                lambda t: _restart_on_failure(t, self._periodic_checkpoint, checkpoint_interval)
            )

        # B342/B365: Start periodic self-restart task (allocator fragmentation
        # mitigation). See _periodic_restart for why this exists. Ported from
        # the root brain_daemon.py, which never shipped -- see B365.
        restart_interval_hours = self.config.get("daemon", {}).get("restart_interval_hours", 24)
        if restart_interval_hours > 0:
            restart_task = asyncio.create_task(
                self._periodic_restart(restart_interval_hours), name="periodic_restart"
            )
            restart_task.add_done_callback(
                lambda t: _restart_on_failure(t, self._periodic_restart, restart_interval_hours)
            )

        # B354/B365: Start footprint/swap-aware watchdog (additive safety net
        # alongside a self-restart task, when one is configured -- see
        # _periodic_footprint_watchdog for why growth is measured relative
        # to this process's own startup baseline). Ported from the root
        # brain_daemon.py, which never shipped -- see B365.
        watchdog_cfg = self.config.get("watchdog", {})
        if watchdog_cfg.get("enabled", True):
            watchdog_check_interval = watchdog_cfg.get("check_interval_seconds", 90)
            watchdog_growth_threshold_mb = watchdog_cfg.get("growth_threshold_mb", 500)
            watchdog_consecutive_breaches = watchdog_cfg.get("consecutive_breaches_required", 3)
            watchdog_task = asyncio.create_task(
                self._periodic_footprint_watchdog(
                    watchdog_check_interval, watchdog_growth_threshold_mb, watchdog_consecutive_breaches
                ),
                name="footprint_watchdog",
            )
            watchdog_task.add_done_callback(
                lambda t: _restart_on_failure(
                    t, self._periodic_footprint_watchdog,
                    watchdog_check_interval, watchdog_growth_threshold_mb, watchdog_consecutive_breaches
                )
            )

        # Handoff Bus Phase 2 (§6): dispatch PENDING handoffs to the receiving
        # agent's CLI. Nothing is dispatched unless a human set that agent's
        # profile (`campy handoff profile set`). `[handoff] dispatcher_enabled
        # = false` turns it off; handoff_to/complete_handoff still work and
        # handoffs then wait as PENDING.
        handoff_settings = HandoffDispatcherConfig.from_config(self.config)
        if handoff_settings.enabled:
            self._handoff_dispatcher = HandoffDispatcher(
                self.db, self.config, settings=handoff_settings,
            )
            dispatcher_task = asyncio.create_task(
                self._handoff_dispatcher.run_forever(), name="handoff_dispatcher"
            )
            dispatcher_task.add_done_callback(
                lambda t: _restart_on_failure(t, self._handoff_dispatcher.run_forever)
            )

        # Start Memory Control Panel web server (M7)
        web_port = self.config.get("web", {}).get("port", 7799)
        web_task = asyncio.create_task(
            self._start_web_server(web_port), name="web_server"
        )
        web_task.add_done_callback(
            lambda t: _restart_on_failure(t, self._start_web_server, web_port)
        )

        # B586: durable passive capture. Tails the transcripts of clients that
        # do not reliably call notify_turn. B365 dropped this by accident; the
        # test that guards it goes through start(). One journal for all
        # sources: each instance rewrites the whole state file.
        capture_cfg = self.config.get("capture") or {}
        if capture_cfg.get("enabled", False):
            journal = CaptureJournal(capture_cfg.get("journal_dir") or None)
            for source_name, connector_cls in _CAPTURE_CONNECTORS.items():
                if not (capture_cfg.get(source_name) or {}).get("enabled", True):
                    continue
                capture_task = asyncio.create_task(
                    self._background_capture(source_name, connector_cls, journal),
                    name=f"{source_name}_capture",
                )
                capture_task.add_done_callback(
                    lambda t, s=source_name, c=connector_cls: _restart_on_failure(
                        t, self._background_capture, s, c, journal
                    )
                )

        # Start IPC server
        await self._run_ipc_server()

    def _resolve_seed_path(self) -> Path:
        """Find GistSeedExamples.md — check config path dir first, then default."""
        config_dir = Path(self.config.get("_config_path", "campy.toml")).parent
        candidates = [
            config_dir.parent / "InvertorsDocs" / "GistSeedExamples.md",
            SEED_PATH,
            # Installed mode: bundled in campy/data/
            Path(__file__).parent / "data" / "GistSeedExamples.md",
        ]
        for path in candidates:
            if path.exists():
                return path
        raise FileNotFoundError(
            "GistSeedExamples.md not found. Expected alongside campy.toml."
        )

    # ------------------------------------------------------------------
    # IPC Server (JSON-RPC 2.0 over Unix domain socket)
    # ------------------------------------------------------------------

    async def _run_ipc_server(self):
        socket_path = _socket_path()
        socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

        # Clean up stale socket from previous crash
        if socket_path.exists():
            socket_path.unlink()

        # 4 MB limit — notify_turn payloads can be large (full assistant responses)
        server = await asyncio.start_unix_server(
            self._handle_connection, path=str(socket_path),
            limit=4 * 1024 * 1024,
        )
        self.running = True
        print(f"Brain Daemon listening on {socket_path}")

        async with server:
            await server.serve_forever()

    def _peer_credential(self, writer: asyncio.StreamWriter) -> str | None:
        """Best-effort opaque peer identity for the Unix socket transport.

        A local Unix socket carries no cryptographic identity — filesystem
        permissions on the socket path are the access control, same as
        before this card. This exists so TransportContext always has
        *something* transport-derived to carry, and so the remote HTTP
        transport (B325) has an obvious analogous slot to fill with a
        verified SigV4/OIDC identity instead of a guess.
        """
        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                return f"unix:{sock.fileno()}"
        except Exception:
            pass
        return None

    async def _handle_connection(self, reader: asyncio.StreamReader,
                                  writer: asyncio.StreamWriter):
        """Handle a single adapter connection. Reads newline-delimited JSON-RPC 2.0.

        B362: an abrupt client disconnect (the adapter's own call-level
        timeout expiring, then it gives up and closes its socket) is an
        ordinary occurrence, not a daemon fault -- ConnectionResetError/
        BrokenPipeError from writing into that closed socket must not
        propagate as an unhandled exception in client_connected_cb.
        """
        # B315: TransportContext is built from what this connection itself
        # knows — BEFORE any request line is read, let alone parsed — and
        # the Principal resolved from it is reused for every JSON-RPC
        # request that arrives on this connection. This ordering is
        # structural, not stylistic: if a TransportContext were ever built
        # from `request` or `request["params"]`, an agent could forge its
        # own tenant/workspace identity from the request body — exactly the
        # confused-deputy hole this card exists to close. Do not move this
        # below the read loop, and do not add a TransportContext field that
        # comes from anything but the transport connection itself.
        transport_ctx = TransportContext(
            transport="unix-socket",
            peer_credential=self._peer_credential(writer),
        )
        principal = await self._principal_resolver.resolve(transport_ctx)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    request = json.loads(line)
                    response = await self._dispatch(request, principal)
                except json.JSONDecodeError:
                    response = {
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Parse error"}
                    }
                try:
                    writer.write((json.dumps(response) + "\n").encode())
                    await writer.drain()
                except (ConnectionResetError, BrokenPipeError, ConnectionError):
                    _logger.debug("Client disconnected before response could be written")
                    break
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError, ConnectionError):
                pass

    async def _dispatch(self, request: dict, principal: Principal) -> dict:
        """Route JSON-RPC method calls to tool handlers in campy/brain/thalamus/tools.py.

        `principal` is resolved once per connection from the transport
        credential (see `_handle_connection`) and passed to every handler
        that opted in via Task 3's signature-inspection adoption
        (`_WANTS_PRINCIPAL`, computed at import time above). It is never
        derived from `request` or `params` here. The actual guard +
        handler invocation lives in the module-level `route_tool_call()`
        so the streamable-HTTP transport (B325,
        `web/server.py::_dispatch_mcp`) shares this exact behavior instead
        of reimplementing it — see that function's docstring.
        """
        method = request.get("method", "")
        params = request.get("params", {})
        req_id = request.get("id")

        # MCP protocol introspection methods
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"protocolVersion": "2024-11-05",
                               "serverInfo": {"name": "campy-daemon", "version": "0.1.0"},
                               "capabilities": {"tools": {}}}}
        # Handoff Bus: `campy handoff profile set|list|status|retry|cancel`
        # run here while the daemon holds the store's writer lock (Neon's
        # note on Phase 1). Socket only: these are not MCP tools, so neither
        # tools/list nor the HTTP /mcp transport (which calls route_tool_call
        # directly) offers them. Always the local workspace, as the CLI's
        # direct-open fallback is.
        if method.startswith(HANDOFF_ADMIN_PREFIX):
            try:
                result = await handle_handoff_admin_call(method, params or {}, self.db,
                                                         config=self.config)
            except Exception as e:  # noqa: BLE001 - reported to the CLI, never raised
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32000, "message": f"{type(e).__name__}: {e}"}}
            emit_activity("tool", config=self.config, method=method, status="ok",
                          details={"handoff_admin": method[len(HANDOFF_ADMIN_PREFIX):]})
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "tools/list":
            expose_arc = arc_tools_exposed(self.config)
            tools = [
                {"name": name} for name in TOOL_HANDLERS
                if expose_arc or not name.startswith("arc_")
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        # B316: resolve this request's database from the router, keyed on
        # the transport-derived principal.workspace_id — never from
        # `params` (B315's rule, unchanged). Falls back to `self.db` when
        # no router exists yet (a BrainDaemon constructed directly, e.g.
        # in a test, without calling start()), matching pre-B316 behavior.
        try:
            db = await self._resolve_workspace_db(principal.workspace_id)
        except ValueError as e:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32602, "message": f"Invalid workspace: {e}"}}

        try:
            result = await route_tool_call(method, params, db, self.config, principal)
            emit_activity(
                "tool", config=self.config, method=method, status="ok",
                details=compact_details(method, params),
            )
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except ForbiddenParamError as e:
            emit_activity(
                "tool", config=self.config, method=method, status="error",
                details={**compact_details(method, params), "error": str(e)[:160]},
            )
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32602, "message": str(e)}}
        except UnknownMethodError as e:
            emit_activity(
                "tool", config=self.config, method=method, status="error",
                details={**compact_details(method, params), "error": str(e)[:160]},
            )
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32601, "message": str(e)}}
        except Exception as e:
            emit_activity(
                "tool", config=self.config, method=method, status="error",
                details={**compact_details(method, params), "error": str(e)[:160]},
            )
            return {
                "jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32000, "message": str(e)}
            }
        finally:
            self._release_workspace_db(principal.workspace_id)

    async def _resolve_workspace_db(self, workspace_id: str) -> OxigraphClient:
        """B316: the router-backed replacement for always using `self.db`.
        Raises ValueError for a workspace_id `WorkspaceRouter._workspace_dir`
        rejects (invalid shape, traversal attempt) — translated to a
        JSON-RPC -32602 by the one caller, `_dispatch`."""
        if self._router is None:
            return self.db
        return await self._router.get(workspace_id)

    def _release_workspace_db(self, workspace_id: str) -> None:
        if self._router is not None:
            self._router.release(workspace_id)

    # ------------------------------------------------------------------
    # Gated Consolidation Loop worker (M3)
    # ------------------------------------------------------------------

    async def _loop_worker(self):
        """
        Reads (message_id, text, role, session_id, precomputed) tuples from
        the queue and runs the Gated Consolidation Loop on each. Runs as a
        background task.
        """
        print("Loop worker started.")
        while True:
            # B14: Added session_id to queue tuple.
            # B434: capture.py's notify_turn puts a 5-tuple (with
            # `precomputed`, a caller-supplied dict for skipping redundant
            # re-embedding); this unpack previously declared only 4 names,
            # so every single .get() raised ValueError before reaching the
            # try/except below, permanently crash-looping this worker.
            item = await self._loop_queue.get()
            try:
                # Producers put (message_id, text, role, session_id) and
                # optionally precomputed (B434) and speaker (B472). Unpacking
                # inside the try: a malformed item is logged and skipped,
                # never crash-loops the worker (B434's failure mode;
                # ingest_document still put the 4-tuple form).
                message_id, text, role, session_id, *rest = item
                precomputed = rest[0] if rest else None
                speaker = rest[1] if len(rest) > 1 else None
                print(f"[Loop] Processing ({role}): {text[:120]!r}")
                try:
                    summary = await run_loop(
                        message_id=message_id,
                        text=text,
                        role=role,
                        db=self.db,
                        llm_client=self._llm_client,
                        config=self.config,
                        centroids=self._centroids,
                        session_id=session_id,
                        precomputed=precomputed,
                        **({"speaker": speaker} if speaker else {}),
                    )
                except Exception:
                    # B543: with `[loop] tracker_side_branch` a Loop failure never withholds the turn's
                    # Observation extraction (flag off: the turn is dropped, as before).
                    if tracker_side_branch_enabled(self.config):
                        _enqueue_observation(self, item, message_id, role, session_id, speaker)
                    raise
                _enqueue_observation(self, item, message_id, role, session_id, speaker)
                print(
                    f"[Loop] msg={message_id[:8]} "
                    f"entities={summary['entities_found']} "
                    f"concepts={summary['concepts_stored']} "
                    f"relations={summary['relations_found']} "
                    f"noise={summary['noise_count']} "
                    f"triggers={summary.get('triggers_bound', 0)}"
                )

                # B14: Persist loop summary to Session node
                if summary and session_id != "unknown":
                    try:
                        gw = get_gateway(self.db)
                        await gw.run(
                            "temporal_lobe.daemon_session_set_loop_summary",
                            sid=session_id,
                            summary=json.dumps(summary),
                        )
                    except Exception:
                        pass  # Non-critical

            except Exception as e:
                ident = item[0] if isinstance(item, tuple) and item else item
                print(f"[Loop] Error processing message {ident}: {e}")
            finally:
                self._loop_queue.task_done()

    # ------------------------------------------------------------------
    # Observation worker (B472 Phase 3b)
    # ------------------------------------------------------------------

    async def _observation_worker(self):
        """Extract Observations from queued user turns, one LLM call per turn
        (off the event loop). A bad turn is logged and skipped; the worker never
        crash-loops and never touches the Loop queue."""
        print("Observation worker started.")
        client = None
        try:
            client = create_llm_client_for_step(self.config, "observations") or self._llm_client
        except Exception:
            _logger.exception("observation LLM client unavailable; falling back to the Loop's")
            client = self._llm_client
        embedding_model = self.config.get("embeddings", {}).get(
            "model", "sentence-transformers/all-MiniLM-L6-v2"
        )
        stats = self._observation_stats
        while True:
            item = await self._observation_queue.get()
            before = dataclasses.replace(stats, rejected=dict(stats.rejected))
            try:
                message_id, _session_id, _speaker, *_ = item   # unpack inside try: a malformed item is skipped
                await process_observation_turn(
                    self.db, self.config, client, message_id, stats,
                    embedding_model=embedding_model,
                )
            except Exception as e:
                stats.errors += 1
                ident = item[0] if isinstance(item, tuple) and item else item
                print(f"[Observations] Error processing message {ident}: {e}")
            finally:
                self._observation_queue.task_done()
            try:
                if self._observation_queue.empty():
                    log_roles_counts(stats)       # B564: drained; logs only when the counts changed
            except Exception:
                _logger.debug("[Roles] counts log failed", exc_info=True)   # a log line must never stop the worker
            try:
                delta = _stats_delta(before, stats)
                emit_activity("observations", config=self.config, lane="status", status="turn",
                              details={**delta, "pending": self._observation_queue.qsize()})
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Memory Control Panel web server (M7)
    # ------------------------------------------------------------------

    async def _start_web_server(self, port: int):
        """
        Start the FastAPI Memory Control Panel + streamable-HTTP MCP
        surface (B325). Runs as a background asyncio task alongside the
        IPC server.

        B325: bind address is `[server].bind_host`, defaulting to
        127.0.0.1 — an existing local install sees no change. The bind
        guard already ran synchronously in `start()` before this task was
        ever created (see `_enforce_bind_guard`), so by the time this
        method runs, binding here is known to be safe for the configured
        auth mode.
        """
        server_cfg = self.config.get("server", {})
        bind_host = server_cfg.get("bind_host", "127.0.0.1")

        from web.server import create_app
        app = create_app(
            self.db, self.config,
            principal_resolver=self._http_principal_resolver,
            router=self._router,
        )
        config = uvicorn.Config(
            app,
            host=bind_host,
            port=port,
            log_level="error",
        )
        server = uvicorn.Server(config)
        print(f"Memory Control Panel + MCP: http://{bind_host}:{port}")
        await server.serve()

    # ------------------------------------------------------------------
    # Background sweep — Synaptic Pruning + Hebbian Trigger 2
    # ------------------------------------------------------------------

    async def _background_sweep(self, interval_seconds: int):
        """
        Periodic sweep: pathway decay, archive, resurrection, Hebbian Trigger 2.
        Runs per-table to keep write-lock windows short.
        First run is deferred by one full interval to let the daemon warm up.
        """
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                summary = await run_sweep(
                    db=self.db,
                    config=self.config,
                    # B587 v2: no second model in memory while a lasting-facts batch runs
                    llm_client=None if lasting_batch.is_running() else self._llm_client,
                )
                print(
                    f"[Sweep] decayed={summary['decayed']} "
                    f"archived={summary['archived']} "
                    f"resurrected={summary['resurrected']} "
                    f"promoted={summary['promoted']} "
                    f"centroids={summary.get('centroids_updated', 0)} "
                    f"patterns={summary.get('patterns_discovered', 0)} "
                    f"errors={summary['errors']}"
                )
            except Exception as e:
                print(f"[Sweep] Error during sweep: {e}")

            # File Bridge: regenerate stale project files
            await self._file_bridge_regen()

            # Associative Hooks: recompile trigger manifest
            await self._compile_trigger_manifest()

    async def _lasting_facts_batches(self):
        """Look every minute whether the machine is idle and project turns are waiting (B587 v2)."""
        while True:
            await asyncio.sleep(lasting_batch.CHECK_SECONDS)
            if get_phase()["phase"] == "sweeping":
                continue                      # the sweep may be using the daemon's own model
            try:
                report = await lasting_batch.run_batch(self.db, self.config)
            except Exception:
                _logger.exception("lasting-facts batch failed")
                continue
            if report.get("turns"):
                emit_activity("observations", config=self.config, lane="status", status="lasting_batch", details=report)

    async def _background_capture(self, source_name: str, connector_cls, journal: CaptureJournal):
        """Tail one client's transcripts into notify_turn, from now on (B586)."""
        source_cfg = (self.config.get("capture") or {}).get(source_name) or {}
        interval = float(source_cfg.get("scan_interval_seconds", 10))
        connector = connector_cls(
            sessions_root=source_cfg.get("sessions_root") or None,
            journal=journal,
            max_events_per_scan=int(source_cfg.get("max_events_per_scan", 50)),
            live_only=True,
        )
        principal = await self._principal_resolver.resolve(
            TransportContext(transport="session-capture", peer_credential=None)
        )

        async def ingest(event: CaptureEvent) -> None:
            params = {
                **event.notify_params(),
                "source_app": event.source_app,
                "source_session_id": event.source_session_id,
                "occurred_at": event.timestamp,
                "agent_source": event.source_app,
            }
            await route_tool_call("notify_turn", params, self.db, self.config, principal)

        while True:
            try:
                summary = await connector.scan_once(ingest=ingest)
                if summary["ingested"]:
                    emit_activity("capture", config=self.config, lane="write", status="ok",
                                  details={"source": source_name, **summary})
            except Exception as e:  # noqa: BLE001 - one bad scan must not stop capture
                emit_activity("capture", config=self.config, lane="write", status="error",
                              details={"source": source_name, "error": str(e)[:160]})
                _logger.exception("[Capture:%s] scan failed", source_name)
            await asyncio.sleep(interval)

    async def _periodic_checkpoint(self, interval_seconds: int):
        """
        B337: Periodic manual checkpoint to decouple checkpoint cadence from
        transaction commit boundaries. Mitigates memory spikes during write-heavy phases
        by forcing checkpoints independent of WAL threshold triggers.

        First run is deferred by one full interval to let the daemon warm up.
        """
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                success = await self.db.checkpoint()
                if success:
                    _logger.info("[Checkpoint] Manual checkpoint completed")
                else:
                    _logger.warning("[Checkpoint] Manual checkpoint failed")
                    emit_activity(
                        "daemon", config=self.config, lane="maintenance", status="error",
                        details={"task": "checkpoint", "error": "checkpoint returned false"},
                    )
            except Exception as e:
                _logger.exception("[Checkpoint] Unexpected error during checkpoint: %s", e)
                emit_activity(
                    "daemon", config=self.config, lane="maintenance", status="error",
                    details={"task": "checkpoint", "error": str(e)[:160]},
                )

    async def _periodic_restart(self, interval_hours: float):
        """
        B342: periodic self-restart to bound allocator fragmentation.

        B342's investigation found the daemon's physical memory footprint
        (resident + swapped, not just RSS) grows slowly but with no observed
        plateau across a 2-hour, 1200-cycle stress run -- consistent with
        small-object allocator fragmentation (macOS libmalloc not returning
        partially-used regions to the OS) rather than a Python-level leak
        (gc object counts stay flat). Extrapolating the observed rate, the
        original incident (5.4GB RSS / 99GB physical footprint, 94.5GB
        swapped, on a near-empty graph) would need on the order of a week
        of continuous uptime to develop.

        Same pattern gunicorn/uWSGI use for exactly this failure mode
        (`max_requests` worker recycling) -- a time-based version here since
        this daemon's load isn't request-counted the same way. KuzuDB is the
        durable source of truth (see CLAUDE.md's "No Shadow Stores" rule),
        so a clean restart loses no real state; `self.shutdown()` closes the
        db (final checkpoint) and stops the socket before exiting, and
        launchd's KeepAlive brings up a fresh process immediately.

        24h default is roughly an order of magnitude inside the observed
        danger zone. Small random jitter (+/-10%) avoids the restart always
        landing at the same wall-clock offset relative to other periodic
        maintenance (background sweep, checkpoint). Set
        `[daemon] restart_interval_hours = 0` to disable.
        """
        jitter = random.uniform(0.9, 1.1)
        delay_seconds = interval_hours * 3600 * jitter
        await asyncio.sleep(delay_seconds)
        # Handoff Bus §6.4: wait (up to the cap) while a dispatched agent CLI is
        # running, so the restart does not cut across an attempt. A CLI that is
        # still running at the cap keeps running; the next daemon adopts it.
        dispatcher = getattr(self, "_handoff_dispatcher", None)
        if dispatcher is not None:
            deferred = await defer_while_attempts_run(
                dispatcher.has_running_attempts,
                cap_seconds=dispatcher.settings.restart_defer_minutes * 60,
                poll_seconds=30.0,
            )
            if deferred["waited_s"] > 0:
                emit_activity(
                    "daemon", config=self.config, lane="maintenance", status="ok",
                    details={"task": "scheduled_restart_deferred", **deferred},
                )
        _logger.info(
            "[Restart] Scheduled self-restart after %.1fh uptime (B342 fragmentation "
            "mitigation) -- launchd KeepAlive will bring up a fresh process",
            interval_hours * jitter,
        )
        emit_activity(
            "daemon", config=self.config, lane="maintenance", status="ok",
            details={"task": "scheduled_restart", "uptime_hours": round(interval_hours * jitter, 2)},
        )
        self.shutdown()

    async def _periodic_footprint_watchdog(
        self, check_interval_seconds: float, growth_threshold_mb: float,
        consecutive_breaches_required: int,
    ):
        """
        B354: footprint/swap-aware safety net, additive alongside a
        self-restart task (never a replacement for one).

        Samples `_footprint_parsed()`'s physical footprint -- not RSS, not
        `psutil`, not `ru_maxrss` -- on an interval, and restarts if it has
        grown by more than `growth_threshold_mb` above this process's own
        startup baseline for `consecutive_breaches_required` consecutive
        checks in a row. Both design choices are load-bearing, not
        arbitrary:

        - Physical footprint, not RSS: B342's investigation spent five-plus
          PRs establishing that RSS is actively misleading on this platform
          -- after an `asyncio.to_thread`-triggered macOS compression event,
          RSS can drop to looking completely healthy while the *real*
          footprint (resident + swapped) keeps climbing. A watchdog gated on
          RSS would systematically fail to trigger exactly when it matters
          most. `footprint`'s physical footprint reading doesn't have that
          blind spot -- see `_footprint_parsed` above. (B452: switched from
          `vmmap -summary`'s text parsing, which is correct but slow enough
          under real load to blow its own 10s timeout right when a real
          blowup makes this check matter most -- confirmed live during
          B451's 43GB incident.)
        - Relative to this process's own startup baseline, not a hardcoded
          absolute threshold: an external plan reviewed during B353 proposed
          a fixed 350MB threshold, which would have tripped almost
          immediately under the pre-B355 ~1.9-2.1GB baseline -- an ordering
          landmine. Measuring growth relative to whatever baseline is
          actually in effect (B355's ~228MB, or any future baseline) makes
          this correct regardless of which embedding backend or config is
          live, without needing to keep a hardcoded number in sync by hand.

        Debounced (multiple consecutive breaches, not a single sample) so a
        real but transient write burst doesn't trigger a restart on its own.
        Degrades gracefully: if `vmmap` is ever unavailable, unreadable, or
        its output format changes, this task logs and skips that check
        rather than crashing the daemon.

        Defaults (90s interval, 500MB growth, 3 consecutive breaches) are a
        reasonable starting point given B342's observed growth rate
        (~1MB/synthetic-cycle, no plateau over a 2-hour stress test), not
        independently re-tuned against B355's new, much lower baseline --
        see backlog/B354.md if these ever need adjusting based on real data.
        Set `[watchdog] enabled = false` to disable.
        """
        # B452: a transient failure while establishing the baseline (the
        # daemon's own cold-start window is itself a burst of disk/CPU
        # activity -- RocksDB WAL replay, embedding model warm-up -- that can
        # make a single footprint/vmmap read fail) used to disable the
        # watchdog for the rest of the process's life. Retry a few times,
        # spaced out, before actually giving up.
        baseline = None
        for attempt in range(5):
            baseline = _footprint_parsed()
            if baseline["footprint_mb"] is not None:
                break
            if attempt < 4:
                await asyncio.sleep(check_interval_seconds)
        if baseline["footprint_mb"] is None:
            _logger.warning(
                "[FootprintWatchdog] Could not establish a startup baseline after "
                "5 attempts (%s) -- watchdog disabled for this process's lifetime",
                baseline["error"] or "footprint output not recognized",
            )
            return

        baseline_mb = baseline["footprint_mb"]
        _logger.info(
            "[FootprintWatchdog] Startup baseline: %.1f MB. Will restart after %d "
            "consecutive checks (every %.0fs) showing footprint growth > %.1f MB "
            "above baseline.",
            baseline_mb, consecutive_breaches_required, check_interval_seconds,
            growth_threshold_mb,
        )

        breach_count = 0
        while True:
            await asyncio.sleep(check_interval_seconds)
            current = _footprint_parsed()
            if current["footprint_mb"] is None:
                _logger.warning(
                    "[FootprintWatchdog] footprint check failed (%s) -- skipping this check",
                    current["error"] or "output not recognized",
                )
                continue

            growth_mb = current["footprint_mb"] - baseline_mb
            if growth_mb > growth_threshold_mb:
                breach_count += 1
                _logger.info(
                    "[FootprintWatchdog] Breach %d/%d: footprint %.1f MB, +%.1f MB "
                    "above baseline (threshold %.1f MB)",
                    breach_count, consecutive_breaches_required, current["footprint_mb"],
                    growth_mb, growth_threshold_mb,
                )
            else:
                breach_count = 0

            if breach_count >= consecutive_breaches_required:
                _logger.warning(
                    "[FootprintWatchdog] Footprint growth confirmed over %d consecutive "
                    "checks (current %.1f MB, +%.1f MB above %.1f MB baseline) -- "
                    "initiating restart",
                    consecutive_breaches_required, current["footprint_mb"], growth_mb,
                    baseline_mb,
                )
                emit_activity(
                    "daemon", config=self.config, lane="maintenance", status="warning",
                    details={
                        "task": "footprint_watchdog",
                        "footprint_mb": round(current["footprint_mb"], 1),
                        "growth_mb": round(growth_mb, 1),
                        "baseline_mb": round(baseline_mb, 1),
                    },
                )
                self.shutdown()
                return

    async def _compile_trigger_manifest(self):
        """Recompile the trigger manifest from graph state."""
        try:
            from campy.brain.thalamus.trigger_manifest import compile_manifest
            summary = await compile_manifest(self.db, self.config)
            if summary["triggers_compiled"] > 0:
                _logger.info(
                    "[Triggers] compiled %d triggers (%d procedures, %d lessons)",
                    summary["triggers_compiled"],
                    summary["procedures"],
                    summary["lessons"],
                )
        except Exception as e:
            _logger.error("[Triggers] manifest compilation failed: %s", e)

    async def _file_bridge_regen(self):
        """Regenerate context files for projects marked stale."""
        if not self._stale_projects:
            return
        from campy.brain.thalamus.file_bridge import regen_all
        stale = list(self._stale_projects)
        self._stale_projects.clear()
        for project_path in stale:
            try:
                result = await regen_all(Path(project_path), self.db)
                _logger.info(
                    "[FileBridge] regen %s: context_md=%s adrs=%d pointers=%s",
                    project_path,
                    result["context_md"],
                    result["adrs_generated"],
                    result["pointers_modified"],
                )
            except Exception as e:
                _logger.error("[FileBridge] regen failed for %s: %s", project_path, e)

    def mark_project_stale(self, project_path: str):
        """Mark a project's context files as needing regeneration."""
        self._stale_projects.add(project_path)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self):
        self.running = False
        # Handoff Bus §6.4: stop dispatching; dispatched CLIs run on in their
        # own process groups and the next daemon adopts them.
        dispatcher = getattr(self, "_handoff_dispatcher", None)
        if dispatcher is not None:
            dispatcher.stop()
        # B316: close every open workspace client, not just the local one.
        # shutdown() runs from a signal handler and cannot await, so this
        # uses the router's synchronous close_all_sync() rather than the
        # async close_all(). self.db was registered into the router as the
        # "local" workspace client in start() (WorkspaceRouter.register),
        # so closing via the router closes it exactly once — the `else`
        # branch below only fires when start() never ran (no router yet).
        if self._router is not None:
            self._router.close_all_sync()
        else:
            self.db.close()
        socket_path = _socket_path()
        if socket_path.exists():
            socket_path.unlink()
        emit_activity("daemon", config=self.config, lane="status", status="stopped")
        print("Brain Daemon stopped.")
        # D1 fix: stop the event loop so the process exits cleanly.
        try:
            asyncio.get_running_loop().stop()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    # B371: daemon.log had no timestamps on any _logger.* line (only
    # bare "%(levelname)s:%(name)s:%(message)s" via logging's last-resort
    # handler, since nothing here ever called logging.basicConfig) --
    # confirmed as the reason a real incident investigation couldn't tell
    # whether ~4,900 repeated [IndexHygiene] warnings were a tight busy
    # loop or (as directly verified) the cumulative total across this
    # log's entire multi-month, never-rotated history. Does not add
    # timestamps to the plain print() lines ([Sweep]/[Loop]/etc.) --
    # a separate, smaller residual gap, not fixed here.
    # B423: daemon.log is now owned by an in-process RotatingFileHandler (bounded),
    # not launchd's unbounded stdout/stderr redirect. load_config() runs first so
    # rotation limits can be tuned via config["logging"]; its own minimal output
    # lands in the pre-init daemon.boot.log, everything after in the rotating
    # daemon.log — including any BrainDaemon(config) startup crash (cf. B417).
    config = load_config()
    _setup_daemon_logging(config)
    _logger.info("config file: %s", config.get("_config_path"))  # B579
    # B553: the principled profile runs degraded without WordNet; say so once, in daemon.log.
    from campy.brain.brainstem.config import warn_if_wordnet_missing
    warn_if_wordnet_missing(config)
    # B543: one warning when the tracker is a side branch but no rule stores entities.
    warn_if_tracker_without_admission(config)
    daemon = BrainDaemon(config)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, daemon.shutdown)
    # B343/B344/B365: SIGUSR1 triggers an in-process memory snapshot -- a
    # plain gc.get_objects() type-count pass, negligible cost, safe to leave
    # wired up permanently. See the comment above _dump_memory_snapshot for
    # why this deliberately does NOT use tracemalloc.
    loop.add_signal_handler(signal.SIGUSR1, _dump_memory_snapshot)

    await daemon.start()


if __name__ == "__main__":
    asyncio.run(main())
