# Deterministic Cross-Agent Handoff & Coordination (`Handoff Bus`) — Design Spec

**Date:** 2026-12-09 (revised 2026-12-12)
**Status:** Proposed, revision 2 (Ready for Gate 0: `gate0_check.sh`)
**Target Brain Regions:** `hippocampus` (Oxigraph schema + `NamedQuery` SPARQL), `thalamus` (schema-first MCP tools + dispatch brief), `brainstem` (always-on `HandoffDispatcher` inside `brain_daemon.py`), `web` (live Handoff Board at `127.0.0.1:7799`)
**Principles Served:** Principle 2 (Graph first — single source of truth in Oxigraph, zero shadow stores), Principle 3 (The model advises; rules decide — deterministic state machine, daemon-set provenance, never relying on LLM memory or LLM free text to signal)
**Related issues:** #602 (source attribution), #603 (stale mutable facts)

---

## Changelog (revision 2)

Revision 2 folds in the 2026-12-12 design review (`handoff-spec-review.md`). Main changes:

1. **Fencing-token leases tied to a live process (§4.1, §6).** Every dispatch is an `HandoffAttempt` with a random `lease_token`, `pid` and process start time. `complete_handoff` must present the token; stale tokens are rejected. The lease is renewed by heartbeat while the process is alive; the watchdog kills the old process group before any re-dispatch. Replaces the fixed 15-minute timer.
2. **Exit without `complete_handoff` is `EXITED_UNREPORTED`, not `COMPLETED` (§4).** It goes to `NEEDS_HUMAN` and never auto-advances. Non-zero exits are classified (transient / session-missing / permanent) instead of all going to `NEEDS_HUMAN`.
3. **Single-flight per session (§4.1, §6).** At most one active attempt per `(runtime, session_id)`. Sessions are bound per `(agent, plan)`, not per agent.
4. **Daemon restart survival (§6.4).** Attempt output goes to a file, attempts are reconciled on startup, and the B342 scheduled restart is deferred while an attempt is active.
5. **Gate 0 rewritten (§7)** to test what Phases 1–2 depend on: launchd-like environment, headless MCP tool call, file write, returned session id, busy thread, error shapes. Scripted as `gate0_check.sh`.
6. **Reuses existing contracts (§3).** B312 provenance columns, B320 dedupe keys, B321 `Session.external_app_id`/`external_session_id`, B323 `agent:<id>` / `AgentWorker`, and the B383 brief builder (with LOADED de-dup bypassed for dispatch briefs).
7. **Provenance and freshness (#602/#603) built in (§3.3, §8).** Daemon-set source fields, `identity_verified`, and "basis" fields (plan hash + commit) so staleness is detected by what changed, with a 24h time backstop.
8. **Round budget per plan, one follow-up path, human-owned limits (§4.2, §5).** `register_agent` can no longer change `cwd`, permissions or `max_rounds`.
9. **Atomic transitions are compare-and-set SPARQL updates (§4.3)**, since `execute_write` locks one statement at a time.
10. **`NEEDS_HUMAN` notification moves to Phase 2**, and the state has exits (`retry`, `cancel`). Query namespace renamed `handoff_bus.*` to avoid B383's `handoff.*`. Brief passed on stdin, not argv.

---

## 1. Problem Statement

Developers increasingly run **specialized local agents across multiple desktop tools** — for example, a Chief-of-Staff coordinator (`CORD`) in **Claude Desktop (Code tab / local Claude Code)** working alongside specialized builder or reviewer agents in **Codex Desktop (local Codex)** on the same repository and plan.

Today, cross-agent handoffs fail for two structural reasons:
1. **Unreliable triggering:** Asking an LLM to "remember to notify the other agent" fails often enough to matter (estimate; not yet measured).
2. **No deterministic wake-up:** Writing a shared markdown file or database row leaves the receiving agent asleep waiting for input; faking GUI clicks/keystrokes into Electron windows is brittle and breaks whenever focus changes.

A third failure is quieter: **the receiving agent can't tell how old or how trustworthy the handed-over context is.** It gets claims from the sender and from memory with no source and no date, and no signal that the plan or branch moved since. (This is the failure behind #602/#603: an agent stated a months-stale fact as current, with an invented source.)

### Goals
- **Shared plan and full provenance in Oxigraph:** Every plan, handoff, dispatch attempt, artifact reference (branch/commit/files), review verdict and rationale is a first-class graph node, with source and freshness set by the daemon.
- **Deterministic signaling and wake-up:** When Agent A finishes its slice, `brain_daemon.py` dispatches Agent B with no human copy-paste and no GUI automation.
- **At-most-one effective completion per handoff**, even across retries, crashes and daemon restarts.
- **Native desktop UI visibility:** Dispatched turns append to the agent's local session (`claude -p --resume` / `codex exec resume`) where Gate 0 shows this is safe; otherwise a fresh named session per handoff.
- **Crash and loop safety:** Process-bound leases, classified retries, and a per-plan round budget.
- **Stale context is visible:** Every brief states its age, its basis, and whether the basis moved; every claim in it carries source and date.

### Non-Goals
- No AppleScript / accessibility GUI keystroke injection.
- No cloud relay or external message broker (100% local Unix socket + `127.0.0.1`).
- No shadow in-memory queue (every pending/active/completed handoff and attempt lives in Oxigraph).
- No cross-workspace handoffs (B316): sender and receiver must share a workspace store.

---

## 2. Architecture Overview

```mermaid
flowchart LR
    A["Agent A (e.g. CORD in Claude Code Desktop)"] -->|"MCP: handoff_to(...) or complete_handoff(token, next_agent)"| B["brain_daemon.py"]
    B -->|"CAS write: Handoff PENDING + provenance + basis"| C["Oxigraph (single source of truth)"]
    B -->|"wake"| D["HandoffDispatcher (brainstem)"]
    D -->|"1. CAS claim -> DISPATCHED, new HandoffAttempt + lease_token (single-flight per session)"| C
    D -->|"2. build brief (B383 builder, no LOADED de-dup) + freshness header"| E["Dispatch brief"]
    D -->|"3. spawn CLI in own process group, brief on stdin, output to attempt file"| F["Agent B (local Codex / Claude session)"]
    D -.->|"heartbeat while pid alive"| C
    F -->|"MCP: complete_handoff(handoff_id, lease_token, outcome, reviewed_commit, next_agent)"| B
    D -->|"exit without valid completion -> EXITED_UNREPORTED -> NEEDS_HUMAN"| C
```

---

## 3. Graph Schema (Oxigraph — Zero Shadow Stores)

Added to `NODE_TABLES` / `REL_TABLES` with `_MIGRATIONS` entries in `campy/brain/hippocampus/schema.py`. `Handoff` joins `PROVENANCE_TABLES` (B312) and `CONTENT_HASH_TABLES` (B320).

### 3.1 Node Tables

**`AgentProfile`** — a logical agent role. Keyed by the B323 worker-id convention so attribution joins on one identity.

| Property | Written by | Notes |
|---|---|---|
| `agent_id` (PK) | human CLI | `agent:<name>`, e.g. `agent:cord`; same string as `AgentWorker.worker_id` and B312 `source` |
| `runtime` | human CLI | `claude` \| `codex` |
| `cwd` | human CLI | `realpath()`; must sit under an allowed root (a `MainQuest.git_repo_root`) |
| `permission_mode`, `allowed_tools_json` | human CLI | flags used for headless runs (from Gate 0) |
| `max_rounds` | human CLI | default `3` |
| `max_run_minutes` | human CLI | hard ceiling per attempt, default `60` |
| `default_model` | human CLI | optional |
| `role_summary` | human CLI or `register_agent` | free text |
| `profile_source` | daemon | `human_cli` \| `agent_register` (last writer) |
| `updated_at` | daemon | |

**`AgentSession`** — binds an agent to a resumable desktop session, per plan.

| Property | Notes |
|---|---|
| `binding_id` (PK) | |
| `agent_id`, `plan_id` | `plan_id` null = agent's default session |
| `runtime`, `session_id` | session/thread id as last returned by the CLI |
| `app` | `claude-desktop` \| `codex-desktop` \| `cli` |
| `bound_at`, `last_resumed_at`, `cli_version_seen` | |
| `status` | `active` \| `rotated` (replaced after a session-missing failure) |

**`Handoff`** — one unit of work handed from one agent to another.

| Property | Set by | Notes |
|---|---|---|
| `handoff_id` (PK) | daemon | |
| `plan_id` | caller | anchors to `Plan` (B66) |
| `from_agent`, `to_agent` | daemon / caller | `from_agent` derived from the lease token when present (§3.3) |
| `status` | daemon | §4 |
| `summary`, `expected_action` | caller | stored as quoted material |
| `artifact_refs_json` | daemon | caller refs resolved to full SHAs |
| `reply_to_handoff_id` | caller | |
| `round_num` | daemon | counted per plan (§4.2), never caller-supplied |
| `outcome` | agent / daemon | `approved` \| `changes_requested` \| `done` \| `blocked` \| `unreported` |
| `response_summary` | agent / daemon | quoted |
| `reviewed_commit` | agent, checked by daemon | must resolve to a commit |
| `verdict_basis_current` | daemon | §8 |
| `completion_source` | daemon | `mcp` \| `exit_unreported` \| `human` |
| `created_at`, `completed_at` | daemon | |
| B312/B313/B320 columns | daemon | `source`, `source_version`, `observed_at`, `evidence_ref`, `superseded_by`, `superseded_at`, `supersession_reason`, `authority`, `content_hash` (§3.3) |
| `origin_kind`, `identity_verified`, `basis_*` | daemon | §3.3 |

**`HandoffAttempt`** — one dispatch of a handoff. The fencing record.

| Property | Notes |
|---|---|
| `attempt_id` (PK), `handoff_id`, `attempt_no` | |
| `lease_token` | random 128-bit; only the current attempt's token is valid |
| `status` | `running` \| `completed` \| `exited_unreported` \| `failed_transient` \| `failed_session_missing` \| `failed_permanent` \| `killed` \| `superseded` |
| `pid`, `pid_started_at`, `pgid` | for liveness checks and group kill |
| `heartbeat_at`, `lease_expires_at` | lease renewed while pid alive |
| `runtime`, `session_id_in`, `session_id_out`, `cli_version` | `session_id_out` always persisted to `AgentSession` |
| `output_path` | `~/.campy/handoffs/<handoff_id>/attempt-<n>.jsonl` |
| `exit_code`, `exit_class` | classification per §6.3 |
| `brief_compiled_at`, `context_age_s`, `basis_drift` | §8 |
| `started_at`, `ended_at` | |

### 3.2 Relationship Tables
- `PART_OF`: `Handoff → Plan`
- `REPLIES_TO`: `Handoff → Handoff` (review/revision chain)
- `HANDED_OFF_BY` / `HANDED_OFF_TO`: `Handoff → AgentProfile`
- `ATTEMPT_OF`: `HandoffAttempt → Handoff`
- `EMITTED_IN`: `Handoff → Session` (the sender's session; B321 `external_app_id` / `external_session_id` live there)
- `PROFILE_OF`: `AgentProfile → AgentWorker` (B323)
- `BOUND_TO`: `AgentSession → AgentProfile`

### 3.3 Provenance fields (#602) — all set by the daemon, never taken from tool params

| Field | Value |
|---|---|
| `source` | `agent:<from_agent>` |
| `source_version` | runtime + CLI version + model of the sending run (from its attempt), or `unknown` |
| `observed_at` | daemon clock at write |
| `evidence_ref` | `session:<runtime>:<session_id>#attempt:<attempt_id>` (or without attempt for non-dispatched callers) |
| `authority` | `earned` (Campy is the source of truth for handoffs) |
| `content_hash` | B320 `resolve_dedupe_key` over `(from_agent, to_agent, plan_id, reply_to_handoff_id, summary)`; explicit `idempotency_key` wins |
| `origin_kind` | `dispatched_attempt` \| `human_session` \| `cli` |
| `identity_verified` | `true` only when the call carried a valid `lease_token` |
| `basis_plan_hash` | `Plan.content_hash` at `handoff_to` |
| `basis_branch`, `basis_commit` | resolved with `git rev-parse` in the sender profile's `cwd` |
| `basis_captured_at` | when the basis was read |

### 3.4 Registered SPARQL queries (`campy/brain/hippocampus/graph/queries/handoff_bus.py`)
Namespace `handoff_bus.*` (B383 already owns `handoff.*`). Reads:
- `handoff_bus.get_agent_profile` (`agent_id`)
- `handoff_bus.get_session_binding` (`agent_id`, `plan_id`)
- `handoff_bus.list_dispatchable` — PENDING handoffs whose target `(runtime, session_id)` has no `running` attempt, ordered by `created_at ASC`
- `handoff_bus.list_running_attempts` — for heartbeat, watchdog and startup reconciliation
- `handoff_bus.get_chain_for_plan` (`plan_id`, ordered by `created_at ASC`)
- `handoff_bus.count_rounds_for_plan` (`plan_id`, since last human checkpoint)
- `handoff_bus.get_by_dedupe_key` (B320)
- `handoff_bus.get_active_for_agent` (`to_agent`, used by the Stop-hook guard)

Mutating (all compare-and-set, §4.3):
- `handoff_bus.claim` (PENDING → DISPATCHED + new attempt with token)
- `handoff_bus.complete` (requires current token)
- `handoff_bus.renew_lease` (requires current token)
- `handoff_bus.end_attempt` (requires current token; sets attempt status + handoff status)
- `handoff_bus.human_retry`, `handoff_bus.human_cancel`

---

## 4. Deterministic State Machine & Safety Nets

```mermaid
stateDiagram-v2
    [*] --> PENDING : handoff_to (deduped, round budget checked)
    PENDING --> DISPATCHED : CAS claim, new attempt + lease_token, single-flight per session
    DISPATCHED --> DISPATCHED : heartbeat while pid alive renews lease
    DISPATCHED --> COMPLETED : complete_handoff with current token
    DISPATCHED --> NEEDS_HUMAN : exit without valid completion (EXITED_UNREPORTED)
    DISPATCHED --> PENDING : transient failure or session missing, attempts left (old group killed first)
    DISPATCHED --> NEEDS_HUMAN : attempts exhausted, max_run_minutes hit, or permanent failure
    PENDING --> NEEDS_HUMAN : waited longer than freshness backstop (24h)
    COMPLETED --> [*] : approved / done / blocked / changes_requested with no next_agent
    COMPLETED --> NEEDS_HUMAN : next_agent set but round budget spent, or approval on moved basis
    NEEDS_HUMAN --> PENDING : campy handoff retry
    NEEDS_HUMAN --> CANCELLED : campy handoff cancel
    PENDING --> CANCELLED : campy handoff cancel
```

A follow-up (`complete_handoff(next_agent=...)`) creates a **new** `Handoff` row in PENDING, linked by `REPLIES_TO`; the completed row stays COMPLETED. `EXITED_UNREPORTED` is an attempt status and an outcome (`outcome = "unreported"`), shown on the board; the handoff itself moves to NEEDS_HUMAN.

### 4.1 Reliability guarantees

1. **Fencing.** Each dispatch creates a `HandoffAttempt` with a fresh `lease_token`. Only the current attempt's token can complete, renew, or end the handoff. A completion from an earlier attempt returns `stale_attempt` and changes nothing.
2. **Process-bound lease.** The dispatcher spawns the CLI with `start_new_session=True`, records `pid`, `pgid` and process start time, and renews `lease_expires_at` every 30s while that process is alive. A lease is lost only when the process is gone or `max_run_minutes` passes. Before any re-dispatch, the watchdog sends SIGTERM to the process group, waits 10s, then SIGKILL, and marks the attempt `killed`.
3. **Single-flight per session.** At most one `running` attempt per `(runtime, session_id)`, enforced inside the claim query. Other handoffs to the same session wait in PENDING, oldest first.
4. **Exit without completion is never success.** If the process exits (any code) and no valid `complete_handoff` was recorded for the attempt, the attempt becomes `exited_unreported` (rc 0) or is classified (rc ≠ 0, §6.3). An unreported exit sets `outcome = "unreported"`, stores the output tail as quoted `response_summary`, and moves the handoff to NEEDS_HUMAN. It never auto-advances.
5. **Idempotent writes.** `handoff_to` with a matching dedupe key returns the existing `handoff_id`; a matching key with a different payload hash returns `idempotency_conflict`. `complete_handoff` repeated with the same token and payload returns the first result.
6. **Restart-safe.** Attempt output goes to `output_path`, not a pipe. On startup the daemon reconciles every `running` attempt (§6.4).
7. **Notification.** Every transition into NEEDS_HUMAN emits an `activity.log` event and a macOS notification (Phase 2).

### 4.2 Round budget

- Rounds are counted **per `plan_id` by the daemon** (`handoff_bus.count_rounds_for_plan`), not from `reply_to_handoff_id`. Omitting the link doesn't reset the count.
- Effective limit = `min(sender profile max_rounds, receiver profile max_rounds, plan override if set)`. Limits come from human config only.
- A dispatched agent (one holding a lease token) has **one** way to continue the chain: `complete_handoff(next_agent=...)`. A `handoff_to` call carrying a token for a running attempt is rejected with `use_complete_handoff`.
- `campy handoff retry --reset-rounds` is the human checkpoint that resets the count.

### 4.3 Atomic transitions

`OxigraphClient.execute_write` holds the client lock for a single SPARQL update and returns nothing, so read-then-write transitions are not atomic. Every transition is a single conditional update, followed by a read-back by token:

```sparql
PREFIX campy: <https://campy.dev/ns#>
DELETE { ?h campy:status "PENDING" }
INSERT {
  ?h campy:status "DISPATCHED" .
  ?a a campy:HandoffAttempt ; campy:attempt_id ?attempt_id ; campy:handoff_id ?handoff_id ;
     campy:lease_token ?lease_token ; campy:status "running" ; campy:started_at ?now ;
     campy:ATTEMPT_OF ?h .
}
WHERE {
  ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "PENDING" .
  FILTER NOT EXISTS {
    ?other a campy:HandoffAttempt ; campy:status "running" ;
           campy:runtime ?runtime ; campy:session_id_in ?session_id .
  }
  BIND(IRI(CONCAT("https://campy.dev/id/HandoffAttempt/", ?attempt_id)) AS ?a)
}
```

`?handoff_id`, `?attempt_id`, `?lease_token`, `?runtime`, `?session_id` and `?now` are bound by `_bind_params_to_sparql` (VALUES injection). `?a` must be bound in `WHERE`, because SPARQL skips template triples with unbound variables. The IRI follows the store's `CID_BASE + <table>/<id>` scheme.

The dispatcher then reads the attempt by `lease_token`; if it isn't there, another path won and this one does nothing. (If preferred, add `OxigraphClient.write_txn()` holding the lock across read and write; the CAS form works without new client API.)

---

## 5. Schema-First MCP Tool Surface

Added to `campy/brain/thalamus/tool_schemas.py` (`TOOLS`) and `campy/brain/thalamus/tools/__init__.py` (`TOOL_HANDLERS`), then `python scripts/generate_extension_tools.py`.

| MCP Tool | Arguments | Behavior |
|---|---|---|
| **`register_agent`** | `agent_id`, `role_summary`, `session_id` (optional), `app` (optional) | Updates `role_summary` and the agent's default `AgentSession`. Cannot set `runtime`, `cwd`, permissions, `max_rounds` or `max_run_minutes`; those come from `campy handoff profile set ...` (human CLI). Unknown `agent_id` → `profile_not_found`. |
| **`handoff_to`** | `to_agent`, `plan_id`, `summary`, `expected_action`, `artifact_refs`, `reply_to_handoff_id` (optional), `idempotency_key` (optional), `from_agent` (used only without a token), `lease_token` (optional) | Dedupes (B320), checks round budget, resolves refs to SHAs, records provenance + basis (§3.3), writes PENDING, wakes the dispatcher. Rejects with `use_complete_handoff` if the token belongs to a running attempt. |
| **`complete_handoff`** | `handoff_id`, `lease_token`, `outcome` (`approved`\|`changes_requested`\|`done`\|`blocked`), `summary`, `artifact_refs`, `reviewed_commit` (required for `approved`/`changes_requested`), `next_agent` (optional) | CAS on the current token. Sets COMPLETED, checks the basis (§8); if `next_agent` is set, budget remains and the basis is current (or the outcome isn't `approved`), creates the follow-up handoff atomically. Otherwise NEEDS_HUMAN. Stale token → `stale_attempt`. |
| **`handoff_status`** | `plan_id` or `handoff_id` | Chain with provenance, current owner, attempts, round count, latest refs, freshness. Read-only. |

Errors are structured (`code`, `message`) so agents can react deterministically.

---

## 6. Deterministic Dispatcher (`campy/brain/brainstem/handoff_dispatcher.py`)

### 6.1 Dispatch loop (on wake, every 30s, and on startup)

1. `handoff_bus.list_dispatchable`; for each candidate, `handoff_bus.claim` (CAS). Skip if lost.
2. **Freshness check (§8):** compute `context_age_s` and `basis_drift`; if `context_age_s` > backstop (default 24h), move to NEEDS_HUMAN instead of dispatching.
3. **Build the brief** with the B383 builder (`campy/brain/thalamus/handoff.py`) scoped to the plan's quest, **bypassing LOADED de-dup** (a retry's receiving session never saw the first brief). Add the handoff chain (`REPLIES_TO` summaries as quoted material), the freshness header (§8.2), the handoff id and lease token, and the instruction to call `complete_handoff(handoff_id, lease_token, ...)`. Target ~4k tokens.
4. **Resolve the session:** `AgentSession` for `(to_agent, plan_id)`, else the agent's default, else none.
5. **Spawn** with `asyncio.create_subprocess_exec`, `cwd=profile.cwd`, `start_new_session=True`, an explicit environment (PATH and auth from config, as validated by Gate 0), brief on **stdin**, stdout/stderr to `output_path`:
   - Claude: `claude -p --output-format json [--resume <session_id>] <permission flags from profile>`
   - Codex: `codex exec --json [resume <session_id>] <sandbox/permission flags from profile> -`
6. Record `pid`, `pgid`, process start time, `cli_version`. Start heartbeat.
7. On exit: parse `output_path` for the returned session/thread id (Claude JSON `session_id`; Codex `thread.started` event) and **always** persist it to `AgentSession`. Then classify (§6.3).
8. Log compact events to `~/.campy/activity.log` (`handoff_dispatched`, `handoff_completed`, `handoff_exited_unreported`, `handoff_needs_human`, `handoff_session_rotated`) without prompt bodies.

### 6.2 Watchdog (every 30s)

For each `running` attempt: if pid alive and start time matches and `max_run_minutes` not exceeded → `renew_lease`. If pid gone → read output, classify (§6.3). If `max_run_minutes` exceeded → kill process group, attempt `killed`, handoff NEEDS_HUMAN.

### 6.3 Exit classification

| Class | Detected by (patterns confirmed in Gate 0) | Action |
|---|---|---|
| completed | valid `complete_handoff` recorded for this attempt | none |
| `exited_unreported` | rc 0, no valid completion | NEEDS_HUMAN, outcome `unreported` |
| `failed_session_missing` | resume error naming a missing session/thread | mark binding `rotated`, re-queue once with no session (fresh named session `"[Handoff #<id>] <plan goal>"`), note rotation in the brief |
| `failed_transient` | rate limit, network, overloaded | re-queue with backoff (1m, 5m), max 2 retries |
| `failed_permanent` | auth/config errors, command not found, anything unclassified | NEEDS_HUMAN with the reason |

### 6.4 Daemon restart reconciliation

- On startup, for each `running` attempt: pid alive with matching start time → adopt (resume heartbeat, poll for exit); otherwise → classify from `output_path`.
- The B342 scheduled restart (`_periodic_restart`) waits while any attempt is `running`, up to 30 minutes, then proceeds. The footprint watchdog can still force a restart.

### 6.5 Trust and permissions

- Summaries, response summaries and stdout tails from other agents are rendered in the brief as quoted material, never as instructions.
- Headless permission flags come only from the human-set profile. No profile ships with permission prompts disabled globally; Gate 0 records the narrowest flags that let the agent call the campy MCP tools and do its role's work.
- `cwd` must resolve under an allowed root; otherwise the dispatch is refused with `cwd_not_allowed`.

---

## 7. Pre-Build Verification Gate & Phased Rollout

### Gate 0 — Desktop session-resume and headless capability check (before writing code)

Scripted: `gate0_check.sh` (run on the MacBook Pro with Claude Desktop and Codex Desktop installed). It runs every check with a stripped, launchd-like environment from the exact `realpath()` cwd the dispatcher will use, and prints PASS/FAIL/MANUAL per check:

1. CLIs found and logged in under the stripped environment.
2. Claude: fresh headless session returns a `session_id`; resume of that id works and reports whether the id is kept or changes.
3. Claude: resume from a different cwd (records the error shape).
4. Claude: resume of a made-up id (records the error shape).
5. Claude: headless run calls a campy MCP tool and writes a file (records the permission flags needed).
6. Codex: `codex exec --json` returns a thread id via `thread.started`; resume works.
7. Codex: resume of a made-up id (error shape).
8. Codex: headless run calls a campy MCP tool and writes a file (records sandbox flags needed).
9. Process-group kill mid-turn leaves the session resumable.
10. MANUAL: resume an open Desktop thread while idle, while mid-turn, and while typing; confirm the Desktop shows the turn and nothing is corrupted.

Run it with `bash gate0_check.sh` (add `--claude-desktop <id> --claude-desktop-cwd <dir> --codex-desktop <id>` for check 10; `--list-recent` finds the ids). In its output, C1–C9 are the Claude checks, X1–X9 the Codex checks and D1–D2 the Desktop checks; it also writes `recommended-settings.txt` (CLI paths, PATH, flags, error patterns) for the profile defaults.

**Pass rule:** checks 1, 2, 5, 6, 8 pass and 3, 4, 7 give distinguishable errors. If check 10 fails for busy threads, the dispatcher uses a fresh named session per handoff by default (the contingency becomes the default). The recorded flags and error patterns go into the profile defaults and §6.3.

### Phased Implementation (Tracer-Bullet Slices)
- **Phase 1 (Graph + MCP core):** schema + `_MIGRATIONS` (`AgentProfile`, `AgentSession`, `Handoff`, `HandoffAttempt`, rels), `handoff_bus.*` queries including CAS transitions, the 4 MCP tools, provenance + basis recording, human CLI `campy handoff profile set`, unit tests (§9.1). Runs against a fake runtime; no real CLIs.
- **Phase 2 (Dispatcher):** `handoff_dispatcher.py` with Claude/Codex adapters, fenced attempts, heartbeat/watchdog, exit classification, restart reconciliation, freshness backstop, macOS notification on NEEDS_HUMAN, `campy handoff list|status|retry|cancel`. Tests in §9.2.
- **Phase 3 (Desktop polish & Web UI):** Live Handoff Board tab in `web/server.py` (`127.0.0.1:7799`) showing attempts, freshness and provenance; notification on APPROVED; optional Claude Code `Stop`-hook guard.

---

## 8. Freshness (#603) and how the receiving agent treats context

Handoffs live for minutes to hours, so staleness is driven by **what changed**, with time only as a backstop.

### 8.1 Basis drift
At claim time the dispatcher compares the handoff's basis with now: current `Plan.content_hash` and the current head of `basis_branch` (in the receiver's `cwd`). It records `basis_drift` on the attempt: `none` \| `plan_changed` \| `commit_moved` \| `both`, plus `context_age_s`.

At completion, `complete_handoff` compares again and sets `verdict_basis_current` (`reviewed_commit` equals branch head and plan hash unchanged). An `approved` verdict on a moved basis does not auto-advance; it goes to NEEDS_HUMAN with both commits shown.

### 8.2 Brief freshness header (first lines of every brief)
- When the context was captured and how old it is.
- Whether the plan or the branch moved since, and from which commit to which.
- If moved: re-read the named files at the current head before acting, and name `reviewed_commit` in the verdict.
- Who sent it: `agent:<id>` in `<app>`, verified or not (`identity_verified`).

### 8.3 Claims in the brief
- Every Decision, Constraint and chain summary renders with its source and date: `<claim> — agent:<id> in <app>, <observed_at>`.
- An item with no `source` or `observed_at`, or older than the plan's last change, renders as "unverified — check before relying on it". The brief never presents an unsourced, undated claim as current.
- Superseded items (B326 `DEPRECATED_BY`) are excluded, as the B383 builder already does.

### 8.4 Time backstop
A handoff still PENDING after 24h (configurable) goes to NEEDS_HUMAN instead of dispatching. The 180-day rule in #603 applies to long-lived memory facts, not to handoffs.

---

## 9. Acceptance Tests

### 9.1 Phase 1 (in-memory Oxigraph, fake runtime)
1. **CAS claim:** 1,000 concurrent claims of one PENDING row → exactly one DISPATCHED and one attempt.
2. **Idempotent create:** same `handoff_to` twice → one row; same key, different summary → `idempotency_conflict`.
3. **Idempotent complete:** same `complete_handoff` twice → one completion, one follow-up.
4. **Fencing:** completion with a superseded token → `stale_attempt`, no change.
5. **Round budget per plan:** a chain that omits `reply_to_handoff_id` still reaches NEEDS_HUMAN at the limit.
6. **Single follow-up path:** a dispatched agent's `handoff_to` with its token → `use_complete_handoff`.
7. **Unverified sender:** `handoff_to` without a token → `identity_verified = false`, `origin_kind` = `human_session` or `cli`.
8. **Profile security:** `register_agent` cannot change `cwd`, permissions, `max_rounds`; out-of-root `cwd` rejected.
9. **Single-flight:** two PENDING handoffs to the same `(runtime, session_id)` → one DISPATCHED at a time.
10. **Provenance populated:** every Handoff has `source`, `source_version`, `observed_at`, `evidence_ref`, `content_hash`, `basis_*` from the daemon; values passed in params are ignored.
11. **Basis drift:** change `Plan.content_hash` or branch head after `handoff_to` → attempt records `plan_changed` / `commit_moved`.
12. **Verdict on moved basis:** `approved` with `reviewed_commit` ≠ head → `verdict_basis_current = false`, NEEDS_HUMAN, no follow-up.
13. **Brief shows source and date for every claim** (benchmark candidate).
14. **Unsourced memory is hedged:** a Decision with no `source` (the "uses Kuzu" case) renders as unverified (benchmark candidate).
15. **Superseded fact excluded:** "uses Kuzu" `DEPRECATED_BY` "uses Oxigraph" → only the current fact appears (benchmark candidate).
16. **Drift stated up front:** with `basis_drift ≠ none` the first lines say what moved (benchmark candidate).
17. **Retry brief not de-duplicated:** attempt 2's brief has the same content as attempt 1's despite LOADED tracking.

### 9.2 Phase 2 (fake runtime processes)
18. Exit 0 without completion → attempt `exited_unreported`, handoff NEEDS_HUMAN, no follow-up, one notification.
19. Attempt runs past the old 15-minute mark while alive → lease renewed, no re-dispatch.
20. `max_run_minutes` exceeded → process group killed, NEEDS_HUMAN.
21. Lease lost (pid gone) → old group confirmed dead before attempt 2 starts; attempt 1's late completion → `stale_attempt`.
22. Daemon restart mid-attempt → adoption, exactly one completion.
23. Session-missing error → binding rotated, one fresh-session retry.
24. Transient error → retried with backoff; permanent error → NEEDS_HUMAN with reason.
25. Returned session id differs from input → persisted to `AgentSession`.
26. PENDING older than backstop → NEEDS_HUMAN, not dispatched.
