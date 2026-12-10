# Deterministic Cross-Agent Handoff & Coordination (`Handoff Bus`) — Design Spec

**Date:** 2026-12-09  
**Status:** Proposed (Ready for 2-Minute Desktop Session-Resume Verification Gate)  
**Target Brain Regions:** `hippocampus` (Oxigraph schema + `NamedQuery` SPARQL), `thalamus` (schema-first MCP tools + `compile_context` brief), `brainstem` (always-on `HandoffDispatcher` inside `brain_daemon.py`), `web` (live Handoff Board at `127.0.0.1:7799`)  
**Principles Served:** Principle 2 (Graph first — single source of truth in Oxigraph, zero shadow stores), Principle 3 (The model advises; rules decide — deterministic state machine + hooks, never relying on LLM memory to signal)

---

## 1. Problem Statement

Developers increasingly run **specialized local agents across multiple desktop tools** — for example, a Chief-of-Staff coordinator (`CORD`) in **Claude Desktop (Code tab / local Claude Code)** working alongside specialized builder or reviewer agents in **Codex Desktop (local Codex)** on the same repository and plan.

Today, cross-agent handoffs fail for two structural reasons:
1. **Unreliable triggering:** Asking an LLM to "remember to notify the other agent" fails ~15–20% of the time.
2. **No deterministic wake-up:** Writing a shared markdown file or database row leaves the receiving agent asleep waiting for input; faking GUI clicks/keystrokes into Electron windows is brittle and breaks whenever focus changes.

### Goals
- **Shared Plan & Full Provenance in Oxigraph:** Every plan, handoff, artifact reference (branch/commit/files), review verdict, and rationale is stored as first-class graph nodes linked via `PART_OF` and `REPLIES_TO`.
- **100% Deterministic Signaling & Wake-Up:** When Agent A finishes its slice, `brain_daemon.py` deterministically dispatches Agent B with zero human copy-pasting and zero fragile GUI automation.
- **Native Desktop UI Visibility:** Every dispatched turn appends to the agent's native local session (`claude -p --resume <session_id>` / `codex exec resume <session_id>`) so the user can watch the live conversation in Claude Desktop (Code tab) and Codex Desktop, plus a unified timeline in Campy's Web UI (`127.0.0.1:7799`).
- **Crash & Loop Safety:** Lease-based recovery for crashed subprocesses and a strict `max_rounds` circuit breaker so two agents can never infinite-loop.

### Non-Goals
- No AppleScript / accessibility GUI keystroke injection.
- No cloud relay or external message broker (100% local Unix socket + `127.0.0.1`).
- No shadow in-memory queue (every pending/active/completed handoff lives in Oxigraph).

---

## 2. Architecture Overview

```mermaid
flowchart LR
    A["Agent A (e.g. CORD in Claude Code Desktop)"] -->|"MCP: handoff_to(to_agent, plan_id, summary, refs)"| B["brain_daemon.py (asyncio.Lock)"]
    B -->|"Atomic Write: Handoff (PENDING)"| C["Oxigraph Graph Store (Single Source of Truth)"]
    B -->|"Wake Signal"| D["HandoffDispatcher (brainstem)"]
    D -->|"1. Claim PENDING -> DISPATCHED (15m lease)"| C
    D -->|"2. compile_context(plan_id, refs)"| E["Thalamus Bundle (~4k tok brief)"]
    D -->|"3. codex exec resume / claude -p --resume"| F["Agent B (Local Codex / Claude Session)"]
    F -->|"Native session file updated"| G["Visible Live in Desktop UI"]
    F -->|"MCP: complete_handoff(outcome, next_agent)"| B
    B -->|"Auto-fallback on exit if MCP not called"| C
```

---

## 3. Graph Schema (Oxigraph — Zero Shadow Stores)

Added to `NODE_TABLES` / `REL_TABLES` with corresponding `_MIGRATIONS` entries in `campy/brain/hippocampus/schema.py`:

### 3.1 Node Tables

| Node | Key Properties | Purpose |
|---|---|---|
| **`AgentProfile`** | `agent_id` (PK, e.g. `"cord"`, `"codex-reviewer"`), `runtime` (`"claude"` \| `"codex"`), `session_id` (nullable desktop session/thread ID), `cwd` (canonical workspace path via `realpath()`), `role_summary`, `default_model`, `max_rounds` (default `3`), `updated_at` | Maps a logical agent role to its local CLI runtime, workspace, and resumable Desktop session ID. |
| **`Handoff`** | `handoff_id` (PK), `plan_id`, `from_agent`, `to_agent`, `status`, `summary`, `expected_action`, `artifact_refs_json`, `outcome` (`"approved"` \| `"changes_requested"` \| `"done"` \| `"blocked"`), `response_summary`, `round_num` (int), `max_rounds` (int, default `3`), `idempotency_key`, `lease_expires_at`, `created_at`, `dispatched_at`, `completed_at` | Durable state machine and provenance record for a single cross-agent handoff turn. |

### 3.2 Relationship Tables
- `PART_OF`: `Handoff → Plan` (anchors every handoff to the shared effort).
- `REPLIES_TO`: `Handoff → Handoff` (forms an auditable review/revision chain).
- `HANDED_OFF_BY`: `Handoff → AgentProfile`
- `HANDED_OFF_TO`: `Handoff → AgentProfile`

### 3.3 Registered SPARQL Queries (`campy/brain/hippocampus/graph/queries/handoffs.py`)
All reads and state transitions go through registered `NamedQuery` SPARQL (never raw ad-hoc queries):
- `handoffs.get_agent_profile` (`agent_id`)
- `handoffs.list_pending` (status = `"PENDING"`, ordered by `created_at ASC`)
- `handoffs.list_expired_leases` (`status IN ("DISPATCHED", "IN_PROGRESS")` and `lease_expires_at < ?now`)
- `handoffs.get_chain_for_plan` (`plan_id`, ordered by `created_at ASC`)
- `handoffs.get_active_for_agent` (`to_agent`, used by Stop-hook guard)

---

## 4. Deterministic State Machine & Safety Nets

```mermaid
stateDiagram-v2
    [*] --> PENDING : handoff_to()
    PENDING --> DISPATCHED : Dispatcher claims + sets 15m lease
    DISPATCHED --> COMPLETED : complete_handoff() OR clean exit fallback
    DISPATCHED --> PENDING : Lease expired (retry < 2)
    DISPATCHED --> NEEDS_HUMAN : Lease expired (retries exhausted) OR subprocess error
    COMPLETED --> PENDING : next_agent set AND round_num < max_rounds
    COMPLETED --> NEEDS_HUMAN : next_agent set AND round_num >= max_rounds
    NEEDS_HUMAN --> [*] : macOS notification + Web UI alert
    COMPLETED --> [*] : outcome == approved / done
```

### Reliability Guarantees
1. **Atomic Claim & Idempotency:** All state transitions execute under `brain_daemon.py`'s write `asyncio.Lock`. Duplicate `handoff_to` calls with the same `idempotency_key` return the existing `handoff_id` without double-dispatching.
2. **Exit-Fallback Completion (Zero Silent Hangs):** If the dispatched subprocess (`codex exec` or `claude -p`) exits cleanly (`rc == 0`) *without* having called `complete_handoff` via MCP, `HandoffDispatcher` automatically captures its final stdout response, marks the `Handoff` `COMPLETED` (with `completion_source = "dispatcher_exit_fallback"`), and notifies the origin agent (`from_agent`) or human.
3. **Stop-Hook Guard (Sender-Side Safety Net):** Optional Claude Code `Stop` hook queries `handoffs.get_active_for_agent` — if an agent currently holds an uncompleted `DISPATCHED` handoff and attempts to end its turn without recording completion, the hook injects a reminder before exit.
4. **Lease Watchdog:** A lightweight background sweep inside `brainstem` checks `handoffs.list_expired_leases` every 30s. If a worker crashes or exceeds its 15-minute lease, the handoff retries once (`PENDING`) and then transitions to `NEEDS_HUMAN` with a local macOS notification.
5. **Max-Rounds Circuit Breaker:** Every reply chain increments `round_num`. When `round_num >= max_rounds` (default `3`), `brain_daemon.py` halts auto-dispatch, transitions to `NEEDS_HUMAN`, and alerts the user — preventing runaway token burn.
6. **Canonical Path Safety:** `cwd` on `AgentProfile` is canonicalized with `os.path.realpath()` and validated before spawning any subprocess.

---

## 5. Schema-First MCP Tool Surface

Added to `campy/brain/thalamus/tool_schemas.py` (`TOOLS`) and `campy/brain/thalamus/tools/__init__.py` (`TOOL_HANDLERS`), followed by `python scripts/generate_extension_tools.py`:

| MCP Tool | Key Arguments | Behavior |
|---|---|---|
| **`register_agent`** | `agent_id`, `runtime` (`claude`\|`codex`), `session_id` (optional), `cwd`, `role_summary`, `max_rounds` | Upserts `AgentProfile` in Oxigraph. |
| **`handoff_to`** | `to_agent`, `from_agent`, `plan_id`, `summary`, `expected_action`, `artifact_refs`, `reply_to_handoff_id` (optional), `idempotency_key` | Writes `PENDING` `Handoff` (enforcing `max_rounds`), links `PART_OF` / `REPLIES_TO`, and nudges `HandoffDispatcher`. |
| **`complete_handoff`** | `handoff_id`, `outcome` (`approved`\|`changes_requested`\|`done`\|`blocked`), `summary`, `artifact_refs`, `next_agent` (optional) | Marks `COMPLETED` in Oxigraph; if `next_agent` is specified and `round_num < max_rounds`, atomically enqueues the follow-up `Handoff`. |
| **`handoff_status`** | `plan_id` (or `handoff_id`) | Returns full provenance chain, current owner, round count, and latest artifact refs. |

---

## 6. Deterministic Dispatcher (`campy/brain/brainstem/handoff_dispatcher.py`)

When woken by `handoff_to` (or on daemon startup recovery):
1. Queries `handoffs.list_pending` and claims the next `PENDING` item (`status = "DISPATCHED"`, `lease_expires_at = now + 15m`).
2. Calls `compile_context` scoped to `plan_id` + `artifact_refs` to assemble a compact `~4k`-token brief containing:
   - The shared `Plan` goal and recent decisions,
   - The previous handoff chain (`REPLIES_TO` summaries + git commit/branch refs),
   - Explicit instructions to call `complete_handoff(handoff_id=...)` when done.
3. Spawns the target agent's local CLI asynchronously (`asyncio.create_subprocess_exec`, `cwd=agent.cwd`):
   - **Claude (`runtime == "claude"`):**
     - With `session_id`: `claude -p --resume <session_id> --output-format json "<brief>"`
     - Without `session_id`: `claude -p --output-format json "<brief>"` (captures returned `session_id` and persists it on `AgentProfile`!)
   - **Codex (`runtime == "codex"`):**
     - With `session_id`: `codex exec resume <session_id> "<brief>"`
     - Without `session_id`: `codex exec "<brief>"` (captures returned thread/session ID and persists it on `AgentProfile`!)
4. Logs compact operational events to `~/.campy/activity.log` (`handoff_dispatched`, `handoff_completed`, `handoff_needs_human`) without dumping prompt bodies.

---

## 7. Pre-Build Verification Gate & Phased Rollout

### Gate 0 — 2-Minute Desktop Session-Resume Sanity Check (Before Writing Code)
On a MacBook Pro with **Claude Desktop (Code tab)** and **Codex Desktop** both open:
1. Open a test thread in Claude Desktop (Code tab), note its `session_id`, and run `claude -p --resume <session_id> "Reply with OK"` from Terminal. Confirm the Desktop UI displays the new turn cleanly without file-lock errors.
2. Open a test thread in Codex Desktop, note its thread/session ID, and run `codex exec resume <session_id> "Reply with OK"` from Terminal. Confirm Codex Desktop displays the new turn cleanly.
3. *(Contingency)* If either Desktop app caches open threads in memory and requires clicking away/back (or rejects concurrent resume on an actively open thread), `HandoffDispatcher` falls back to spawning a fresh named session (`"[Handoff #<id>] <plan_title>"`) that appears immediately in the Desktop sidebar.

### Phased Implementation (Tracer-Bullet Slices)
- **Phase 1 (Graph + MCP Core):** Oxigraph `AgentProfile` & `Handoff` schema + `_MIGRATIONS`, registered SPARQL queries, and the 4 MCP tools (`register_agent`, `handoff_to`, `complete_handoff`, `handoff_status`) + full unit tests.
- **Phase 2 (Deterministic Dispatcher):** `campy/brain/brainstem/handoff_dispatcher.py` with `claude` / `codex` subprocess adapters, exit-fallback completion, lease watchdog, `max_rounds` circuit breaker, and `campy handoff list|status|retry` CLI commands.
- **Phase 3 (Desktop Polish & Web UI):** Live Handoff Board tab in `web/server.py` (`127.0.0.1:7799`), macOS notification on `NEEDS_HUMAN` / `APPROVED`, and optional Claude Code `Stop`-hook safety net.
