"""
campy/brain/thalamus/handoff_bus.py -- Handoff Bus Phase 1 core (graph + MCP).

Implements docs/superpowers/specs/2026-12-09-deterministic-agent-handoff-design.md
(revision 2) up to the dispatcher: profiles, session bindings, handoff create,
claim, lease renewal, attempt end and completion, every transition a single
conditional update from queries/handoff_bus.py followed by a read-back by a key
this call minted (§4.3). The dispatcher loop, the CLI runners and the
notifications are Phase 2; `claim` / `renew_lease` / `end_attempt` are here so
Phase 2 only has to call them, and so the Phase 1 tests can drive them with a
fake runtime.

What the daemon decides, never the caller (§3.3): source, source_version,
observed_at, evidence_ref, authority, content_hash, origin_kind,
identity_verified and the basis_* columns. The tool handlers never read those
keys from params, so a caller that sends them is ignored, not obeyed.

Git is behind `GitResolver`, so tests run with a fake and no repository. There
is no regex in this module (thalamus regex ratchet, 34 sites).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from campy.brain.hippocampus.graph.gateway import GraphGateway
from campy.brain.hippocampus.graph.oxigraph_client import generate_ulid
from campy.brain.hippocampus.graph.queries import REGISTRY
from campy.brain.hippocampus.graph.vector_store import mint_uri
from campy.brain.hippocampus.provenance import content_hash as _content_hash
from campy.brain.hippocampus.provenance import resolve_dedupe_key

RUNTIMES = frozenset({"claude", "codex", "antigravity", "copilot_desktop", "ollama"})
APPS = frozenset({"claude-desktop", "codex-desktop", "antigravity", "copilot-desktop", "cli"})
OUTCOMES = frozenset({"approved", "changes_requested", "done", "blocked"})
VERDICT_OUTCOMES = frozenset({"approved", "changes_requested"})
DEFAULT_MAX_ROUNDS = 3       # §3.1
DEFAULT_MAX_RUN_MINUTES = 60  # §3.1
DEFAULT_LEASE_SECONDS = 120

# Keys register_agent refuses: only `campy handoff profile set` writes them (§5).
HUMAN_ONLY_PROFILE_FIELDS = frozenset({
    "runtime", "cwd", "permission_mode", "allowed_tools", "allowed_tools_json",
    "max_rounds", "max_run_minutes", "default_model",
    "require_linked_session", "session_state", "runtime_bin", "remote_exposed",
    "delivery_mode", "allowed_followup_agents_json", "allow_file_exchange_ack",
})

# §6.5 "No profile ships with permission prompts disabled globally". These two
# values turn every prompt off (Claude's --permission-mode, Codex's --sandbox),
# so `campy handoff profile set` refuses them, and the dispatcher refuses to run
# a stored profile that still holds one (Phase 3, Neon's call on Phase 2 (c)).
# Compared case-insensitively; plain set membership, no pattern matching.
REFUSED_PERMISSION_MODES = frozenset({"bypasspermissions", "danger-full-access"})


def permission_mode_problem(value: str | None) -> str | None:
    """Why a profile's permission_mode can't be used, or None when it can.

    The value is passed to the CLI as one argument after `--permission-mode`
    (Claude) or `--sandbox` (Codex), so it must be the bare mode: a leading
    dash or a space means a whole flag was pasted in (Phase 2 PLAN (c)).
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lower() in REFUSED_PERMISSION_MODES:
        return "permission_mode_refused"
    if text.startswith("-") or any(ch.isspace() for ch in text):
        return "invalid_permission_mode"
    return None


# Attempt end states a dispatcher may record (§3.1 HandoffAttempt.status, §6.3).
# "completed" is written only by complete_handoff; "running" only by claim.
ATTEMPT_END_STATES = frozenset({
    "exited_unreported", "failed_transient", "failed_session_missing", "failed_compaction",
    "failed_permanent", "killed", "superseded",
})


class HandoffBusError(Exception):
    """A structured, deterministic refusal (§5): agents react to `code`."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict:
        out = {"error": {"code": self.code, "message": self.message}}
        if self.details:
            out["error"]["details"] = self.details
        return out


# ---------------------------------------------------------------------------
# Git, behind a seam
# ---------------------------------------------------------------------------

class GitResolver(Protocol):
    def rev_parse(self, cwd: str, ref: str) -> str | None:
        """Full commit SHA for `ref` in the repository at `cwd`, or None."""

    def current_branch(self, cwd: str) -> str | None:
        """The branch checked out at `cwd`, or None (detached / not a repo)."""


class SubprocessGit:
    """The real resolver: `git rev-parse` in the given directory."""

    def __init__(self, timeout_s: float = 5.0) -> None:
        self.timeout_s = timeout_s

    def _git(self, cwd: str, *args: str) -> str | None:
        try:
            done = subprocess.run(
                ["git", "-C", cwd, *args],
                capture_output=True, text=True, timeout=self.timeout_s, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        out = done.stdout.strip()
        return out if done.returncode == 0 and out else None

    def rev_parse(self, cwd: str, ref: str) -> str | None:
        if not ref or ref.startswith("-"):
            return None
        return self._git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")

    def current_branch(self, cwd: str) -> str | None:
        branch = self._git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        return None if branch in (None, "HEAD") else branch


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(UTC)


def _source_for(agent_id: str) -> str:
    """§3.1 keys agents as `agent:<name>`, the same string as B312 `source`."""
    return agent_id if agent_id.startswith("agent:") else f"agent:{agent_id}"


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _first(rows: Iterable[Any] | None) -> Any | None:
    for row in rows or []:
        return row
    return None


def _as_dict(row: Any) -> dict:
    return dict(row) if row is not None else {}


def _min_limit(*values: Any) -> int:
    limits = [int(v) for v in values if v is not None]
    return min(limits) if limits else DEFAULT_MAX_ROUNDS


def is_under_root(path: str, roots: Iterable[str]) -> bool:
    """True when `path` resolves inside one of `roots` (both realpath'd)."""
    real = os.path.realpath(path)
    for root in roots:
        if not root:
            continue
        real_root = os.path.realpath(root)
        if real == real_root or real.startswith(real_root.rstrip(os.sep) + os.sep):
            return True
    return False


@dataclass
class ClaimResult:
    handoff_id: str
    attempt_id: str
    attempt_no: int | None
    lease_token: str
    session_key: str
    basis_drift: str
    context_age_s: int | None
    basis_head_seen: str | None
    assignment: str = ""


@dataclass
class HandoffBus:
    """Handoff Bus service over one graph. `db` is an OxigraphClient or a gateway."""

    db: Any
    git: GitResolver = field(default_factory=SubprocessGit)
    clock: Callable[[], datetime] = _utcnow
    lease_seconds: int = DEFAULT_LEASE_SECONDS

    def __post_init__(self) -> None:
        self.gw = self.db if isinstance(self.db, GraphGateway) else GraphGateway(self.db, REGISTRY)

    async def _run(self, name: str, **params: Any) -> Any:
        return await self.gw.run(name, params)

    # -- reads ---------------------------------------------------------------

    async def get_profile(self, agent_id: str) -> dict | None:
        row = _first(await self._run("handoff_bus.get_agent_profile", agent_id=agent_id))
        return _as_dict(row) if row is not None else None

    async def _require_profile(self, agent_id: str) -> dict:
        profile = await self.get_profile(agent_id)
        if profile is None:
            raise HandoffBusError(
                "profile_not_found",
                f"No agent profile for {agent_id!r}; a human sets one with "
                "`campy handoff profile set`.",
                agent_id=agent_id,
            )
        return profile

    async def get_handoff(self, handoff_id: str) -> dict | None:
        row = _first(await self._run("handoff_bus.get_handoff", handoff_id=handoff_id))
        return _as_dict(row) if row is not None else None

    async def get_plan(self, plan_id: str) -> dict | None:
        row = _first(await self._run("handoff_bus.get_plan", plan_id=plan_id))
        return _as_dict(row) if row is not None else None

    async def _attempt_by_token(self, lease_token: str) -> dict | None:
        row = _first(await self._run("handoff_bus.get_attempt_by_token", lease_token=lease_token))
        return _as_dict(row) if row is not None else None

    async def allowed_roots(self) -> list[str]:
        rows = await self._run("handoff_bus.list_allowed_roots")
        return [r.get("root") for r in rows or [] if r.get("root")]

    async def plan_basis_hash(self, plan_id: str) -> str | None:
        """§3.3/§8.1 plan basis, hashed from the plan's current content.

        The spec says `Plan.content_hash`, but that column is the B320 dedupe
        key: NULL unless the plan was dedup-eligible, `idemp:<key>` when the
        caller gave one, and never recomputed when the plan is edited. A basis
        that never moves cannot detect `plan_changed`, so the basis is a hash
        of what the agents actually work from: goal, strategy and each step's
        number and description. Step and plan *status* are left out, because
        they change as the work proceeds and would flag drift on every tick.
        """
        plan = await self.get_plan(plan_id)
        if plan is None:
            return None
        steps = await self._run("handoff_bus.get_plan_steps", plan_id=plan_id)
        material = {
            "goal": plan.get("goal"),
            "strategy": plan.get("strategy"),
            "steps": [[s.get("step_number"), s.get("description")] for s in steps or []],
        }
        return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()

    @staticmethod
    def _repo_dir(agent_profile: dict | None, plan: dict | None) -> str | None:
        """Where to read git state for an agent: its profile cwd, else the plan's quest root."""
        if agent_profile and agent_profile.get("cwd"):
            return agent_profile["cwd"]
        return (plan or {}).get("quest_root") or None

    # -- profiles (human CLI) and register_agent --------------------------------

    async def set_profile(
        self,
        *,
        agent_id: str,
        runtime: str,
        cwd: str,
        permission_mode: str | None = None,
        allowed_tools: list[str] | None = None,
        max_rounds: int | None = None,
        max_run_minutes: int | None = None,
        default_model: str | None = None,
        require_linked_session: bool = False,
        runtime_bin: str | None = None,
        remote_exposed: bool = False,
        delivery_mode: str | None = None,
        allowed_followup_agents: Iterable[str] | None = None,
        allow_file_exchange_ack: bool = False,
    ) -> dict:
        """`campy handoff profile set`: the only writer of runtime, cwd, flags and limits."""
        agent_id = (agent_id or "").strip()
        if not agent_id.startswith("agent:") or agent_id == "agent:":
            raise HandoffBusError("invalid_agent_id", "agent_id must look like `agent:<name>`.")
        if runtime not in RUNTIMES:
            raise HandoffBusError("invalid_runtime", f"runtime must be one of {sorted(RUNTIMES)}.")
        real_cwd = os.path.realpath(cwd)
        roots = await self.allowed_roots()
        if not is_under_root(real_cwd, roots):
            raise HandoffBusError(
                "cwd_not_allowed",
                "cwd must sit under a registered repository root (MainQuest.git_repo_root).",
                cwd=real_cwd, allowed_roots=sorted(roots),
            )
        problem = permission_mode_problem(permission_mode)
        if problem == "permission_mode_refused":
            raise HandoffBusError(
                problem,
                f"permission_mode {str(permission_mode).strip()!r} turns off every permission prompt; "
                "the Handoff Bus does not run agents that way (spec §6.5). Use the narrowest mode "
                "Gate 0 recorded, e.g. `workspace-write` for Codex or `acceptEdits` for Claude.",
                permission_mode=str(permission_mode).strip())
        if problem == "invalid_permission_mode":
            raise HandoffBusError(
                problem,
                "permission_mode is the bare mode (e.g. `workspace-write`), not a flag: it is "
                "passed after --permission-mode (Claude) or --sandbox (Codex).",
                permission_mode=str(permission_mode))
        permission_mode = (str(permission_mode).strip() or None) if permission_mode is not None else None
        rounds = DEFAULT_MAX_ROUNDS if max_rounds is None else int(max_rounds)
        minutes = DEFAULT_MAX_RUN_MINUTES if max_run_minutes is None else int(max_run_minutes)
        if rounds < 1 or minutes < 0:
            raise HandoffBusError("invalid_limit", "max_rounds must be at least 1 and max_run_minutes at least 0 (0 = unlimited).")
        clean_bin = (str(runtime_bin).strip() or None) if runtime_bin is not None else None
        if clean_bin is not None:
            if not os.path.isabs(clean_bin) or any(ch in clean_bin for ch in "\r\n\0"):
                raise HandoffBusError("invalid_runtime_bin", "runtime_bin must be an absolute executable path.")
        await self._run(
            "handoff_bus.upsert_agent_profile",
            p=mint_uri("AgentProfile", agent_id),
            w=mint_uri("AgentWorker", agent_id),
            agent_id=agent_id,
            runtime=runtime,
            cwd=real_cwd,
            permission_mode=permission_mode,
            allowed_tools_json=json.dumps(list(allowed_tools or [])),
            max_rounds=rounds,
            max_run_minutes=minutes,
            default_model=default_model,
            require_linked_session=bool(require_linked_session),
            runtime_bin=clean_bin,
            remote_exposed=bool(remote_exposed),
            delivery_mode=(delivery_mode.strip() if delivery_mode else None),
            allowed_followup_agents_json=(
                json.dumps([str(a).strip() for a in allowed_followup_agents if str(a).strip()])
                if allowed_followup_agents is not None else None
            ),
            allow_file_exchange_ack=bool(allow_file_exchange_ack),
            now=self.clock(),
        )
        return await self._require_profile(agent_id)

    async def set_profile_session_state(self, *, agent_id: str, session_state: str) -> None:
        """Set AgentProfile.session_state ('active' or 'relink_required')."""
        await self._run(
            "handoff_bus.set_profile_session_state",
            agent_id=agent_id,
            session_state=session_state,
            now=self.clock(),
        )

    async def register_agent(self, params: dict) -> dict:
        """Agents may set their own role text and default session, nothing else (§5)."""
        refused = sorted(k for k in params if k in HUMAN_ONLY_PROFILE_FIELDS)
        if refused:
            raise HandoffBusError(
                "human_only_field",
                "register_agent cannot set these; a human sets them with "
                "`campy handoff profile set`.",
                fields=refused,
            )
        agent_id = (params.get("agent_id") or "").strip()
        profile = await self._require_profile(agent_id)
        now = self.clock()
        if params.get("role_summary") is not None:
            await self._run(
                "handoff_bus.set_role_summary",
                agent_id=agent_id, role_summary=str(params["role_summary"]), now=now,
            )
        session_id = params.get("session_id")
        if session_id:
            app = params.get("app") or "cli"
            if app not in APPS:
                raise HandoffBusError("invalid_app", f"app must be one of {sorted(APPS)}.")
            await self.bind_session(agent_id=agent_id, plan_id=None, session_id=str(session_id),
                                    app=app, runtime=profile.get("runtime"))
        return {"agent_id": agent_id, "profile": await self._require_profile(agent_id)}

    async def bind_session(self, *, agent_id: str, plan_id: str | None, session_id: str,
                           app: str, runtime: str | None = None,
                           cli_version_seen: str | None = None) -> str:
        binding_id = f"{agent_id}|{plan_id or '-'}"
        await self._run(
            "handoff_bus.bind_session",
            b=mint_uri("AgentSession", binding_id), binding_id=binding_id,
            agent_id=agent_id, plan_id=plan_id, runtime=runtime, session_id=session_id,
            app=app, now=self.clock(), cli_version_seen=cli_version_seen,
        )
        await self.set_profile_session_state(agent_id=agent_id, session_state="active")
        return binding_id

    async def unbind_default_session(self, *, agent_id: str) -> None:
        """Mark an agent's default session binding inactive (e.g. from the Board UI)."""
        await self._run(
            "handoff_bus.clear_default_session_binding",
            binding_id=f"{agent_id}|-",
        )

    async def set_plan_metadata(self, *, plan_id: str, domain: str | None = None,
                                skills: list[str] | None = None) -> dict:
        """Set optional domain label and recommended skills list on a Plan node."""
        pid = (plan_id or "").strip()
        if not pid:
            raise HandoffBusError("missing_field", "plan_id is required.")
        plan = await self.get_plan(pid)
        if plan is None:
            raise HandoffBusError("plan_not_found", f"No plan {pid!r}.", plan_id=pid)
        clean_domain = (domain or "").strip() or None
        clean_skills = [str(s).strip() for s in (skills or []) if str(s).strip()]
        skills_json = json.dumps(clean_skills) if clean_skills else None
        await self._run(
            "handoff_bus.set_plan_metadata",
            plan_id=pid,
            domain=clean_domain,
            skills_json=skills_json,
        )
        return {"plan_id": pid, "domain": clean_domain, "skills": clean_skills}

    async def claim_for_pull(self, *, handoff_id: str, agent_id: str,
                             session_id: str | None = None) -> dict:
        """Claim a PENDING handoff directly from a Desktop/MCP pull agent (e.g. Antigravity, Copilot)."""
        hid = (handoff_id or "").strip()
        aid = (agent_id or "").strip()
        if not (hid and aid):
            raise HandoffBusError("missing_field", "handoff_id and agent_id are required.")
        profile = await self._require_profile(aid)
        if profile.get("delivery_mode") == "desktop_file_exchange":
            raise HandoffBusError(
                "delivery_mode_mismatch",
                f"Profile {aid} uses desktop_file_exchange and cannot be claimed via MCP pull.",
                handoff_id=hid, agent_id=aid,
            )
        handoff = await self.get_handoff(hid)
        if handoff is None:
            raise HandoffBusError("handoff_not_found", f"No handoff {hid!r}.", handoff_id=hid)
        if handoff.get("to_agent") != aid:
            raise HandoffBusError(
                "wrong_agent",
                f"Handoff {hid} is assigned to {handoff.get('to_agent')}, not {aid}.",
                handoff_id=hid,
            )
        if handoff.get("status") != "PENDING":
            raise HandoffBusError(
                "not_pending",
                f"Handoff {hid} is {handoff.get('status')}, not PENDING.",
                handoff_id=hid,
                status=handoff.get("status"),
            )
        clean_sid = (session_id or "").strip() or None
        if profile.get("require_linked_session"):
            binding = await self.session_binding(aid, handoff.get("plan_id") or "")
            if profile.get("session_state") == "relink_required" or not binding or not binding.get("session_id"):
                raise HandoffBusError(
                    "relink_required",
                    f"Profile {aid} requires a linked session and must be relinked before claiming.",
                    handoff_id=hid, agent_id=aid,
                )
            if not clean_sid or clean_sid != binding["session_id"]:
                raise HandoffBusError(
                    "session_id_mismatch",
                    f"Profile {aid} requires exact linked session {binding['session_id']}; got {clean_sid!r}.",
                    handoff_id=hid, agent_id=aid, expected=binding["session_id"], got=clean_sid,
                )
        claim = await self.claim(
            hid,
            runtime=profile.get("runtime"),
            session_id=clean_sid,
            lease_seconds=86400,  # 24h lease for Desktop/MCP pull agents without a daemon heartbeat
        )
        if claim is None:
            latest = await self.get_handoff(hid) or {}
            reason = latest.get("needs_human_reason") or ""
            if reason.startswith("assignment_"):
                raise HandoffBusError("assignment_blocked", reason, handoff_id=hid)
            raise HandoffBusError("claim_conflict", f"Could not claim {hid} (already claimed or busy).")
        return {
            "handoff_id": hid,
            "attempt_id": claim.attempt_id,
            "attempt_no": claim.attempt_no,
            "lease_token": claim.lease_token,
            "basis_drift": claim.basis_drift,
            "assignment": claim.assignment,
            "summary": handoff.get("summary"),
            "expected_action": handoff.get("expected_action"),
        }

    async def session_binding(self, agent_id: str, plan_id: str | None) -> dict | None:
        row = _first(await self._run("handoff_bus.get_session_binding",
                                     agent_id=agent_id, plan_id=plan_id))
        return _as_dict(row) if row is not None else None

    # -- handoff_to --------------------------------------------------------------

    async def _resolve_refs(self, refs: Any, cwd: str | None) -> list[dict]:
        """Artifact refs as `{path, ref?}` (or bare paths); any ref resolves to a full SHA."""
        resolved: list[dict] = []
        for item in refs or []:
            entry = {"path": item} if isinstance(item, str) else dict(item or {})
            ref = entry.get("ref") or entry.get("commit")
            if ref:
                sha = self.git.rev_parse(cwd, str(ref)) if cwd else None
                if not sha:
                    raise HandoffBusError("unknown_ref", f"Could not resolve {ref!r} to a commit.",
                                          ref=str(ref))
                entry.pop("commit", None)
                entry["ref"] = sha
            resolved.append(entry)
        return resolved

    async def _round_limit(self, plan: dict, *agents: str | None) -> int:
        limits: list[Any] = []
        for agent_id in agents:
            if agent_id:
                profile = await self.get_profile(agent_id)
                if profile:
                    limits.append(profile.get("max_rounds"))
        limits.append(plan.get("handoff_max_rounds"))
        return _min_limit(*limits)

    @staticmethod
    def _dedupe_key(*, from_agent: str, to_agent: str, plan_id: str, reply_to: str | None,
                    summary: str, idempotency_key: str | None) -> str:
        return resolve_dedupe_key(
            table="Handoff", text=summary, source=_source_for(from_agent),
            extra={"from": from_agent, "to": to_agent, "plan": plan_id, "reply_to": reply_to},
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _payload_hash(*, from_agent: str, to_agent: str, plan_id: str, reply_to: str | None,
                      summary: str, expected_action: str | None, refs: list[dict]) -> str:
        return _content_hash(
            table="Handoff", text=summary, source=_source_for(from_agent),
            extra={"from": from_agent, "to": to_agent, "plan": plan_id, "reply_to": reply_to,
                   "expected_action": expected_action or "", "refs": refs},
        )

    async def handoff_to(self, params: dict, principal: Any = None, *,
                         _origin_kind: str | None = None) -> dict:
        token = params.get("lease_token")
        if token:
            attempt = await self._attempt_by_token(str(token))
            if attempt and attempt.get("attempt_status") == "running":
                raise HandoffBusError(
                    "use_complete_handoff",
                    "You hold a running attempt; continue the chain with "
                    "complete_handoff(next_agent=...).",
                    handoff_id=attempt.get("handoff_id"),
                )
            raise HandoffBusError("stale_attempt", "That lease token is not a running attempt.")

        to_agent = (params.get("to_agent") or "").strip()
        from_agent = (params.get("from_agent") or "").strip()
        plan_id = (params.get("plan_id") or "").strip()
        summary = params.get("summary") or ""
        if not (to_agent and from_agent and plan_id and summary.strip()):
            raise HandoffBusError("missing_field",
                                  "to_agent, from_agent, plan_id and summary are required.")
        destination = await self._require_profile(to_agent)
        if params.get("requires_file_read"):
            if (destination.get("runtime") == "antigravity"
                    or destination.get("permission_mode") == "communication_only"):
                raise HandoffBusError(
                    "file_read_unverified",
                    "This profile has no verified unattended file access. "
                    "Use a file-capable reviewer or supply approved evidence inline.",
                    agent_id=to_agent,
                )
        plan = await self.get_plan(plan_id)
        if plan is None:
            raise HandoffBusError("plan_not_found", f"No plan {plan_id!r}.", plan_id=plan_id)
        reply_to = params.get("reply_to_handoff_id") or None
        if reply_to and await self.get_handoff(reply_to) is None:
            raise HandoffBusError("handoff_not_found", f"No handoff {reply_to!r}.",
                                  handoff_id=reply_to)

        from_profile = await self.get_profile(from_agent)
        repo = self._repo_dir(from_profile, plan)
        refs = await self._resolve_refs(params.get("artifact_refs"), repo)
        expected_action = params.get("expected_action")

        client = getattr(principal, "client", None) if principal is not None else None
        session = getattr(principal, "session_id", None) if principal is not None else None
        origin = _origin_kind if _origin_kind in ("human_board", "cli") else (
            "cli" if client == "cli" else "human_session"
        )
        return await self._create(
            plan=plan, plan_id=plan_id, from_agent=from_agent, to_agent=to_agent,
            summary=summary, expected_action=expected_action, refs=refs, reply_to=reply_to,
            idempotency_key=params.get("idempotency_key") or None,
            origin_kind=origin,
            identity_verified=False,
            source_version="unknown",
            evidence_ref=f"session:{client or 'unknown'}:{session or 'unknown'}",
            repo=repo, requires_file_read=bool(params.get("requires_file_read")),
        )

    async def _create(self, *, plan: dict, plan_id: str, from_agent: str, to_agent: str,
                      summary: str, expected_action: str | None, refs: list[dict],
                      reply_to: str | None, idempotency_key: str | None, origin_kind: str,
                      identity_verified: bool, source_version: str, evidence_ref: str,
                      repo: str | None, requires_file_read: bool = False) -> dict:
        key = self._dedupe_key(from_agent=from_agent, to_agent=to_agent, plan_id=plan_id,
                               reply_to=reply_to, summary=summary, idempotency_key=idempotency_key)
        payload = self._payload_hash(from_agent=from_agent, to_agent=to_agent, plan_id=plan_id,
                                     reply_to=reply_to, summary=summary,
                                     expected_action=expected_action, refs=refs)
        if requires_file_read:
            payload = hashlib.sha256(("requires_file_read:" + payload).encode()).hexdigest()
        existing = await self._existing(key, payload)
        if existing is not None:
            return existing

        handoff_id = f"hof_{generate_ulid()}"
        now = self.clock()
        from_profile = await self.get_profile(from_agent)
        await self._run(
            "handoff_bus.create",
            h=mint_uri("Handoff", handoff_id), handoff_id=handoff_id, plan_id=plan_id,
            pl=mint_uri("Plan", plan_id), from_agent=from_agent,
            fp=mint_uri("AgentProfile", from_agent) if from_profile else None,
            to_agent=to_agent, tp=mint_uri("AgentProfile", to_agent),
            summary=summary, expected_action=expected_action,
            artifact_refs_json=json.dumps(refs, sort_keys=True), requires_file_read=requires_file_read,
            reply_to_handoff_id=reply_to,
            rt=mint_uri("Handoff", reply_to) if reply_to else None,
            round_limit=await self._round_limit(plan, from_agent, to_agent),
            payload_hash=payload, content_hash=key, origin_kind=origin_kind,
            identity_verified=identity_verified,
            basis_plan_hash=await self.plan_basis_hash(plan_id),
            basis_branch=self.git.current_branch(repo) if repo else None,
            basis_commit=self.git.rev_parse(repo, "HEAD") if repo else None,
            basis_captured_at=now, now=now,
            source=_source_for(from_agent), source_version=source_version,
            evidence_ref=evidence_ref,
        )
        row = _first(await self._run("handoff_bus.get_by_dedupe_key", content_hash=key))
        if row is None:
            raise HandoffBusError("write_failed", "The handoff was not written.")
        if row.get("handoff_id") != handoff_id:  # lost a race to an identical create
            existing = await self._existing(key, payload)
            if existing is not None:
                return existing
        return {
            "handoff_id": row.get("handoff_id"), "status": row.get("status"),
            "round_num": row.get("round_num"), "needs_human_reason": row.get("needs_human_reason"),
            "deduplicated": False,
        }

    async def _existing(self, key: str, payload: str) -> dict | None:
        row = _first(await self._run("handoff_bus.get_by_dedupe_key", content_hash=key))
        if row is None:
            return None
        if row.get("payload_hash") != payload:
            raise HandoffBusError(
                "idempotency_conflict",
                "A handoff with this idempotency key exists with a different payload.",
                handoff_id=row.get("handoff_id"),
            )
        return {
            "handoff_id": row.get("handoff_id"), "status": row.get("status"),
            "round_num": row.get("round_num"), "needs_human_reason": row.get("needs_human_reason"),
            "deduplicated": True,
        }

    # -- claim / renew / end (the dispatcher's side; Phase 2 drives these) --------

    async def basis_drift(self, handoff: dict) -> tuple[str, str | None]:
        """§8.1: compare a handoff's basis with now. Returns (drift, head seen)."""
        plan_changed = False
        if handoff.get("basis_plan_hash"):
            plan_changed = await self.plan_basis_hash(handoff["plan_id"]) != handoff["basis_plan_hash"]
        head = None
        commit_moved = False
        branch = handoff.get("basis_branch")
        if branch:
            receiver = await self.get_profile(handoff.get("to_agent") or "")
            plan = await self.get_plan(handoff.get("plan_id") or "")
            repo = self._repo_dir(receiver, plan)
            head = self.git.rev_parse(repo, branch) if repo else None
            commit_moved = bool(handoff.get("basis_commit")) and head != handoff.get("basis_commit")
        drift = {(False, False): "none", (True, False): "plan_changed",
                 (False, True): "commit_moved", (True, True): "both"}[(plan_changed, commit_moved)]
        return drift, head

    async def claim(self, handoff_id: str, *, runtime: str | None = None,
                    session_id: str | None = None,
                    lease_seconds: int | None = None, failover_rules: dict | None = None) -> ClaimResult | None:
        """PENDING -> DISPATCHED with a fresh attempt and lease token, or None if lost.

        `session_id` is the session the attempt resumes; None starts a fresh one.
        Single-flight is per `(runtime, session_id)`; a fresh session has its own key.
        """
        handoff = await self.get_handoff(handoff_id)
        if handoff is None or handoff.get("status") != "PENDING":
            return None
        if handoff.get("original_agent") or handoff.get("from_agent") == "agent:FailoverRouter":
            from campy.brain.thalamus.handoff_failover import authorized_claim
            if not await authorized_claim(self, handoff, failover_rules or {}, runtime, session_id):
                if failover_rules is not None:
                    await self.fail_to_needs_human(handoff_id, "failover_profile_changed")
                return None
        from campy.brain.thalamus.handoff_assignment import compile_assignment, AssignmentError
        try:
            assignment, domain, skills = await compile_assignment(self, handoff, runtime)
        except AssignmentError as exc:
            await self.fail_to_needs_human(handoff_id, "assignment_" + str(exc))
            return None
        drift, head = await self.basis_drift(handoff)
        now = self.clock()
        captured = handoff.get("basis_captured_at")
        age = int((now - captured).total_seconds()) if isinstance(captured, datetime) else None
        attempt_id = f"att_{generate_ulid()}"
        token = secrets.token_urlsafe(24)
        session_key = f"{runtime}|{session_id}" if session_id else f"new|{attempt_id}"
        ttl = self.lease_seconds if lease_seconds is None else int(lease_seconds)
        await self._run(
            "handoff_bus.claim",
            assigned_to=handoff["to_agent"], assigned_plan=handoff["plan_id"],
            assigned_domain=domain, assigned_skills=skills,
            h=mint_uri("Handoff", handoff_id), handoff_id=handoff_id,
            a=mint_uri("HandoffAttempt", attempt_id), attempt_id=attempt_id,
            lease_token=token, runtime=runtime, session_key=session_key,
            session_id_in=session_id, now=now,
            lease_expires_at=now + timedelta(seconds=ttl),
            basis_drift=drift, context_age_s=age, basis_head_seen=head,
        )
        mine = await self._attempt_by_token(token)
        if mine is None:
            return None
        return ClaimResult(handoff_id=handoff_id, attempt_id=attempt_id,
                           attempt_no=mine.get("attempt_no"), lease_token=token,
                           session_key=session_key, basis_drift=drift, context_age_s=age,
                           basis_head_seen=head, assignment=assignment)

    async def renew_lease(self, lease_token: str) -> datetime:
        now = self.clock()
        expires = now + timedelta(seconds=self.lease_seconds)
        await self._run("handoff_bus.renew_lease", lease_token=lease_token, now=now,
                        lease_expires_at=expires)
        attempt = await self._attempt_by_token(lease_token)
        if not attempt or attempt.get("attempt_status") != "running":
            raise HandoffBusError("stale_attempt", "That lease token is not a running attempt.")
        return expires

    async def end_attempt(self, lease_token: str, *, attempt_status: str, handoff_status: str,
                          needs_human_reason: str | None = None, response_summary: str | None = None,
                          exit_code: int | None = None, exit_class: str | None = None,
                          session_id_out: str | None = None,
                          dispatch_after: datetime | None = None) -> dict:
        """End a running attempt without a completion (§4.1 rule 4, §6.3).

        An unreported exit records `outcome = "unreported"` and must go to
        NEEDS_HUMAN; it never auto-advances.
        """
        if attempt_status not in ATTEMPT_END_STATES:
            raise HandoffBusError("invalid_status", f"attempt_status must be one of {sorted(ATTEMPT_END_STATES)}.")
        if handoff_status not in ("PENDING", "NEEDS_HUMAN", "CANCELLED"):
            raise HandoffBusError("invalid_status", "handoff_status must be PENDING, NEEDS_HUMAN, or CANCELLED.")
        unreported = attempt_status == "exited_unreported"
        if unreported and handoff_status != "NEEDS_HUMAN":
            raise HandoffBusError("invalid_status", "An unreported exit goes to NEEDS_HUMAN.")
        await self._run(
            "handoff_bus.end_attempt", lease_token=lease_token, attempt_status=attempt_status,
            handoff_status=handoff_status,
            needs_human_reason=needs_human_reason if handoff_status == "NEEDS_HUMAN" else None,
            outcome="unreported" if unreported else None,
            response_summary=response_summary, completion_source="dispatcher" if unreported else None,
            exit_code=exit_code, exit_class=exit_class, session_id_out=session_id_out,
            dispatch_after=dispatch_after if handoff_status == "PENDING" else None,
            now=self.clock(),
        )
        attempt = await self._attempt_by_token(lease_token)
        if not attempt or attempt.get("attempt_status") != attempt_status:
            raise HandoffBusError("stale_attempt", "That lease token is not a running attempt.")
        return {"attempt_id": attempt.get("attempt_id"), "attempt_status": attempt_status,
                "handoff_status": attempt.get("handoff_status")}

    # -- complete_handoff --------------------------------------------------------

    @staticmethod
    def _completion_hash(params: dict) -> str:
        material = {k: params.get(k) for k in (
            "handoff_id", "outcome", "summary", "artifact_refs", "reviewed_commit",
            "next_agent", "next_expected_action")}
        return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()

    async def _completion_result(self, handoff_id: str, *, repeated: bool) -> dict:
        handoff = await self.get_handoff(handoff_id) or {}
        return {
            "handoff_id": handoff_id, "status": handoff.get("status"),
            "needs_human_reason": handoff.get("needs_human_reason"),
            "verdict_basis_current": handoff.get("verdict_basis_current"),
            "follow_up_handoff_id": handoff.get("follow_up_handoff_id"),
            "repeated": repeated,
        }

    async def complete_handoff(self, params: dict, *, completion_source: str = "mcp") -> dict:
        handoff_id = (params.get("handoff_id") or "").strip()
        token = (params.get("lease_token") or "").strip()
        attempt = await self._attempt_by_token(token) if token else None
        if attempt is None or attempt.get("handoff_id") != handoff_id:
            raise HandoffBusError("stale_attempt", "That lease token is not this handoff's attempt.")
        completion_hash = self._completion_hash(params)
        if attempt.get("attempt_status") == "completed":
            if attempt.get("completion_hash") == completion_hash:
                return await self._completion_result(handoff_id, repeated=True)
            raise HandoffBusError("already_completed",
                                  "This attempt already completed with a different result.")
        if attempt.get("attempt_status") != "running":
            raise HandoffBusError("stale_attempt", "That attempt is no longer running.")

        outcome = params.get("outcome")
        if outcome not in OUTCOMES:
            raise HandoffBusError("invalid_outcome", f"outcome must be one of {sorted(OUTCOMES)}.")
        summary = params.get("summary") or ""
        handoff = await self.get_handoff(handoff_id) or {}
        plan_id = handoff.get("plan_id")
        plan = await self.get_plan(plan_id) if plan_id else None
        completer = handoff.get("to_agent")
        completer_profile = await self.get_profile(completer) if completer else None
        repo = self._repo_dir(completer_profile, plan)

        reviewed_commit = params.get("reviewed_commit")
        if outcome in VERDICT_OUTCOMES and not reviewed_commit:
            raise HandoffBusError("reviewed_commit_required",
                                  f"`{outcome}` needs reviewed_commit (the commit you reviewed).")
        if reviewed_commit:
            sha = self.git.rev_parse(repo, str(reviewed_commit)) if repo else None
            if not sha:
                raise HandoffBusError("unknown_ref", f"Could not resolve {reviewed_commit!r}.",
                                      ref=str(reviewed_commit))
            reviewed_commit = sha
        refs = await self._resolve_refs(params.get("artifact_refs"), repo)

        # §8.1: verdict_basis_current = reviewed_commit is the branch head and the plan is unchanged.
        verdict_current = None
        forced_reason = None
        if reviewed_commit:
            plan_same = (not handoff.get("basis_plan_hash")
                         or await self.plan_basis_hash(plan_id) == handoff.get("basis_plan_hash"))
            branch = handoff.get("basis_branch")
            head = self.git.rev_parse(repo, branch) if (repo and branch) else None
            verdict_current = bool(plan_same and head is not None and head == reviewed_commit)
            if outcome == "approved" and not verdict_current:
                forced_reason = "approved_on_moved_basis"

        next_agent = (params.get("next_agent") or "").strip() or None
        follow: dict[str, Any] = {k: None for k in (
            "f", "f_handoff_id", "f_to_agent", "f_tp", "f_fp", "f_from_agent", "f_expected_action",
            "f_payload_hash", "f_content_hash", "f_source", "f_source_version", "f_evidence_ref",
            "f_basis_plan_hash", "f_basis_branch", "f_basis_commit")}
        round_limit = 0
        if next_agent:
            await self._require_profile(next_agent)
            next_expected = params.get("next_expected_action")
            f_id = f"hof_{generate_ulid()}"
            round_limit = await self._round_limit(plan or {}, completer, next_agent)
            follow.update(
                f=mint_uri("Handoff", f_id), f_handoff_id=f_id, f_to_agent=next_agent,
                f_tp=mint_uri("AgentProfile", next_agent),
                f_fp=mint_uri("AgentProfile", completer) if completer_profile else None,
                f_from_agent=completer, f_expected_action=next_expected,
                f_payload_hash=self._payload_hash(
                    from_agent=completer, to_agent=next_agent, plan_id=plan_id,
                    reply_to=handoff_id, summary=summary, expected_action=next_expected, refs=refs),
                f_content_hash=self._dedupe_key(
                    from_agent=completer, to_agent=next_agent, plan_id=plan_id,
                    reply_to=handoff_id, summary=summary, idempotency_key=None),
                f_source=_source_for(completer),
                f_source_version=" ".join(str(x) for x in (
                    attempt.get("runtime") or "unknown", attempt.get("cli_version") or "unknown",
                    (completer_profile or {}).get("default_model") or "unknown")),
                f_evidence_ref=(f"session:{attempt.get('runtime') or 'unknown'}:"
                                f"{attempt.get('session_id_out') or attempt.get('session_id_in') or 'new'}"
                                f"#attempt:{attempt.get('attempt_id')}"),
                f_basis_plan_hash=await self.plan_basis_hash(plan_id),
                f_basis_branch=self.git.current_branch(repo) if repo else None,
                f_basis_commit=self.git.rev_parse(repo, "HEAD") if repo else None,
            )

        cs = completion_source or "mcp"
        is_fx = cs.startswith("file_exchange")
        await self._run(
            "handoff_bus.complete", lease_token=token, now=self.clock(), outcome=outcome,
            response_summary=summary, response_refs_json=json.dumps(refs, sort_keys=True),
            reviewed_commit=reviewed_commit, verdict_basis_current=verdict_current,
            forced_reason=forced_reason, completion_hash=completion_hash,
            wants_follow_up=bool(next_agent), round_limit=round_limit,
            f_origin_kind=(cs if is_fx else "dispatched_attempt"),
            f_identity_verified=(False if is_fx else True),
            completion_source=cs, **follow,
        )
        after = await self._attempt_by_token(token)
        if after and after.get("attempt_status") == "completed":
            if after.get("completion_hash") == completion_hash:
                # Identical concurrent calls: whoever's follow-up id was written won.
                # (With no next_agent the duplicates are indistinguishable and harmless.)
                lost = bool(next_agent) and after.get("follow_up_handoff_id") != follow["f_handoff_id"]
                return await self._completion_result(handoff_id, repeated=lost)
            raise HandoffBusError("already_completed",
                                  "This attempt already completed with a different result.")
        raise HandoffBusError("stale_attempt", "That attempt is no longer running.")

    # -- handoff_status ----------------------------------------------------------

    async def status(self, *, plan_id: str | None = None, handoff_id: str | None = None) -> dict:
        """Read-only view for agents and humans. Lease tokens are never returned."""
        if handoff_id:
            handoff = await self.get_handoff(handoff_id)
            if handoff is None:
                raise HandoffBusError("handoff_not_found", f"No handoff {handoff_id!r}.")
            attempts = await self._run("handoff_bus.get_attempts_for_handoff", handoff_id=handoff_id)
            return {"handoff": handoff, "attempts": [_as_dict(a) for a in attempts or []]}
        if plan_id:
            chain = await self._run("handoff_bus.get_chain_for_plan", plan_id=plan_id)
            rounds = _first(await self._run("handoff_bus.count_rounds_for_plan", plan_id=plan_id))
            return {"plan_id": plan_id, "rounds": int((rounds or {}).get("rounds") or 0),
                    "handoffs": [_as_dict(h) for h in chain or []]}
        raise HandoffBusError("missing_field", "Pass plan_id or handoff_id.")

    async def fail_to_needs_human(self, handoff_id: str, reason: str) -> None:
        """Refuse an unsafe route only while its card is still pending."""
        await self._run("handoff_bus.expire_pending", handoff_id=handoff_id,
                        cutoff=self.clock() + timedelta(days=36500), reason=reason)

    async def human_retry(self, handoff_id: str, *, reset_rounds: bool = False) -> dict:
        """§4/§4.2 human exit from NEEDS_HUMAN (`campy handoff retry`).

        Restarts the backstop clock (`pending_since`), so a handoff a person
        sends back is not expired again at once by the 24h rule (§8.4).
        """
        handoff = await self.get_handoff(handoff_id)
        if handoff is None:
            raise HandoffBusError("handoff_not_found", f"No handoff {handoff_id!r}.")
        if await self._run("review.managed", hid=handoff_id):
            raise HandoffBusError("managed_review", "Review cards cannot be restarted independently.")
        if handoff.get("status") != "NEEDS_HUMAN":
            raise HandoffBusError(
                "not_needs_human",
                f"Only a NEEDS_HUMAN handoff can be retried; this one is {handoff.get('status')}.",
                handoff_id=handoff_id, status=handoff.get("status"))
        now = self.clock()
        if reset_rounds and handoff.get("plan_id"):
            await self._run("handoff_bus.reset_plan_rounds", plan_id=handoff["plan_id"], now=now)
        await self._run("handoff_bus.human_retry", handoff_id=handoff_id, now=now)
        return {"handoff_id": handoff_id, "status": (await self.get_handoff(handoff_id) or {}).get("status"),
                "rounds_reset": bool(reset_rounds)}

    async def repair_duplicate_handoff_properties(
        self,
        *,
        dry_run: bool = False,
        backup_dir: Any = None,
    ) -> dict:
        """Phase 0D (P0): evidence-based repair for multi-valued single-value Handoff properties
        left behind by pre-#643 retries.

        Reconstructs authoritative values from HandoffAttempt history, completion_hash,
        follow-up handoff summaries, and failed-attempt output tails. Never guesses
        alphabetically: ambiguous records are left untouched for human review.
        Preserves all removed quads in a JSON backup before mutating the store.
        """
        from pathlib import Path
        report: dict[str, Any] = {
            "dry_run": bool(dry_run),
            "repaired": [],
            "ambiguous": [],
            "backup_path": None,
        }
        if not hasattr(self.db, "store") or not hasattr(self.db, "execute"):
            return report

        from pyoxigraph import NamedNode

        single_props = (
            "status", "response_summary", "outcome", "completion_source",
            "completed_at", "needs_human_reason", "pending_since",
            "dispatch_after", "notified_at", "follow_up_handoff_id",
        )
        prefix = "PREFIX campy: <https://campy.dev/ns#>\n"
        # Find every Handoff URI + handoff_id
        h_rows = list(self.db.execute(
            prefix + "SELECT DISTINCT ?h ?hid WHERE { ?h a campy:Handoff ; campy:handoff_id ?hid . }"
        ) or [])
        all_removed_records: list[dict[str, Any]] = []

        for hr in h_rows:
            uri = str(hr[0]) if not isinstance(hr, dict) else str(hr["h"])
            hid = str(hr[1]).strip('"') if not isinstance(hr, dict) else str(hr["hid"])
            node = NamedNode(uri.strip("<>"))

            # Collect multi-valued single properties on this Handoff
            dups: dict[str, list[Any]] = {}
            for prop in single_props:
                pred = NamedNode(f"https://campy.dev/ns#{prop}")
                quads = list(self.db.store.quads_for_pattern(node, pred, None, None))
                if len(quads) > 1:
                    dups[prop] = quads
            if not dups:
                continue

            # Gather attempt + follow-up evidence for this handoff
            attempts = await self._run("handoff_bus.get_attempts_for_handoff", handoff_id=hid) or []
            attempts_sorted = sorted(
                attempts,
                key=lambda a: (int(a.get("attempt_no") or 0), str(a.get("started_at") or "")),
            )
            latest_attempt = attempts_sorted[-1] if attempts_sorted else None
            completed_attempts = [a for a in attempts_sorted if a.get("attempt_status") == "completed"]
            latest_completed = completed_attempts[-1] if completed_attempts else None

            # Follow-up handoff summary (if complete_handoff emitted one, its summary IS the exact MCP response_summary)
            follow_up_summary: str | None = None
            follow_up_ids = [
                getattr(q.object, "value", str(q.object))
                for q in self.db.store.quads_for_pattern(
                    node, NamedNode("https://campy.dev/ns#follow_up_handoff_id"), None, None
                )
            ]
            follow_up_next_agent: str | None = None
            follow_up_expected_action: str | None = None
            if follow_up_ids:
                fu_node = await self.get_handoff(follow_up_ids[-1])
                if fu_node:
                    follow_up_summary = fu_node.get("summary")
                    follow_up_next_agent = fu_node.get("to_agent")
                    follow_up_expected_action = fu_node.get("expected_action")

            # Collect known failure tails from non-completed attempts' output_path files
            failed_tails: list[str] = []
            for a in attempts_sorted:
                if a.get("attempt_status") != "completed" and a.get("output_path"):
                    try:
                        p = Path(str(a["output_path"]))
                        if p.is_file():
                            failed_tails.append(p.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        pass

            # Determine authoritative winner for each duplicate property
            winners: dict[str, Any] = {}
            ambiguous_props: list[str] = []

            def _val(q: Any) -> str:
                return str(getattr(q.object, "value", str(q.object)))

            # First resolve outcome + response_summary jointly via completion_hash if a completed attempt exists
            hash_matched_outcome: str | None = None
            hash_matched_summary: str | None = None
            if latest_completed and latest_completed.get("completion_hash"):
                target_hash = str(latest_completed["completion_hash"])
                cand_outcomes = (
                    [_val(q) for q in dups["outcome"]]
                    if "outcome" in dups
                    else [
                        _val(q)
                        for q in self.db.store.quads_for_pattern(
                            node, NamedNode("https://campy.dev/ns#outcome"), None, None
                        )
                    ]
                )
                cand_summaries = (
                    [_val(q) for q in dups["response_summary"]]
                    if "response_summary" in dups
                    else [
                        _val(q)
                        for q in self.db.store.quads_for_pattern(
                            node, NamedNode("https://campy.dev/ns#response_summary"), None, None
                        )
                    ]
                )
                reviewed_commits = [
                    _val(q)
                    for q in self.db.store.quads_for_pattern(
                        node, NamedNode("https://campy.dev/ns#reviewed_commit"), None, None
                    )
                ] or [None]
                matches: list[tuple[str, str]] = []
                for out_c in cand_outcomes:
                    for sum_c in cand_summaries:
                        for rc_c in reviewed_commits:
                            for refs_c in (None, []):
                                h_try = self._completion_hash({
                                    "handoff_id": hid,
                                    "outcome": out_c,
                                    "summary": sum_c,
                                    "artifact_refs": refs_c,
                                    "reviewed_commit": rc_c,
                                    "next_agent": follow_up_next_agent,
                                    "next_expected_action": follow_up_expected_action,
                                })
                                if h_try == target_hash:
                                    matches.append((out_c, sum_c))
                                    break
                unique_matches = list(dict.fromkeys(matches))
                if len(unique_matches) == 1:
                    hash_matched_outcome, hash_matched_summary = unique_matches[0]

            for prop, quads in dups.items():
                vals = [_val(q) for q in quads]
                chosen_quad = None

                if prop == "status":
                    if latest_completed is not None and "COMPLETED" in vals:
                        chosen_quad = next(q for q in quads if _val(q) == "COMPLETED")
                    elif latest_attempt and latest_attempt.get("attempt_status") == "killed" and "CANCELLED" in vals:
                        chosen_quad = next(q for q in quads if _val(q) == "CANCELLED")
                    elif latest_attempt and latest_attempt.get("attempt_status") != "completed" and "NEEDS_HUMAN" in vals:
                        chosen_quad = next(q for q in quads if _val(q) == "NEEDS_HUMAN")
                elif prop == "completion_source":
                    if latest_completed is not None and "mcp" in vals:
                        chosen_quad = next(q for q in quads if _val(q) == "mcp")
                    elif latest_attempt and latest_attempt.get("attempt_status") != "completed" and "dispatcher" in vals:
                        chosen_quad = next(q for q in quads if _val(q) == "dispatcher")
                elif prop == "outcome":
                    if hash_matched_outcome is not None:
                        chosen_quad = next((q for q in quads if _val(q) == hash_matched_outcome), None)
                    elif latest_completed is not None:
                        valid = [q for q in quads if _val(q) in OUTCOMES]
                        if len(valid) == 1:
                            chosen_quad = valid[0]
                elif prop == "response_summary":
                    if hash_matched_summary is not None:
                        chosen_quad = next((q for q in quads if _val(q) == hash_matched_summary), None)
                    elif follow_up_summary is not None:
                        matched = [q for q in quads if _val(q) == follow_up_summary]
                        if len(matched) == 1:
                            chosen_quad = matched[0]
                    if chosen_quad is None and latest_completed is not None and failed_tails:
                        non_tail = [q for q in quads if not any(_val(q) in t for t in failed_tails)]
                        if len(non_tail) == 1:
                            chosen_quad = non_tail[0]
                elif prop in ("completed_at", "pending_since", "dispatch_after", "notified_at"):
                    if prop == "completed_at" and latest_completed and latest_completed.get("ended_at"):
                        ended_iso = (
                            latest_completed["ended_at"].isoformat()
                            if hasattr(latest_completed["ended_at"], "isoformat")
                            else str(latest_completed["ended_at"])
                        )
                        matched = [q for q in quads if _val(q) == ended_iso]
                        if len(matched) == 1:
                            chosen_quad = matched[0]
                    if chosen_quad is None:
                        # Timestamps are monotonically ordered ISO strings: latest timestamp wins
                        chosen_quad = max(quads, key=_val)
                elif prop == "needs_human_reason":
                    if latest_completed is not None:
                        # A completed handoff shouldn't carry stale needs_human_reason from prior failure
                        chosen_quad = "__DELETE_ALL__"

                if chosen_quad is None:
                    ambiguous_props.append(prop)
                else:
                    winners[prop] = chosen_quad

            if ambiguous_props:
                # Leave the handoff unresolved for human review rather than partially mutating
                report["ambiguous"].append({
                    "handoff_id": hid,
                    "ambiguous_properties": ambiguous_props,
                    "candidate_values": {p: [_val(q) for q in dups[p]] for p in ambiguous_props},
                })
                continue

            # Record planned / executed changes for this handoff
            repaired_entry = {"handoff_id": hid, "properties": {}}
            for prop, quads in dups.items():
                winner = winners[prop]
                removed = quads if winner == "__DELETE_ALL__" else [q for q in quads if q != winner]
                repaired_entry["properties"][prop] = {
                    "kept": None if winner == "__DELETE_ALL__" else _val(winner),
                    "removed": [_val(q) for q in removed],
                }
                for q in removed:
                    all_removed_records.append({
                        "handoff_id": hid,
                        "subject": str(q.subject),
                        "predicate": str(q.predicate),
                        "object": str(q.object),
                        "object_value": _val(q),
                    })
            report["repaired"].append(repaired_entry)

            if not dry_run:
                # Backup BEFORE deleting any quad
                if all_removed_records and report["backup_path"] is None:
                    bdir = Path(backup_dir) if backup_dir else (Path.home() / ".campy" / "handoff-repair-backups")
                    bdir.mkdir(parents=True, exist_ok=True)
                    ts = self.clock().strftime("%Y%m%dT%H%M%SZ")
                    bpath = bdir / f"repair-{ts}-{hid}.json"
                    bpath.write_text(json.dumps(all_removed_records, indent=2), encoding="utf-8")
                    report["backup_path"] = str(bpath)
                for prop, quads in dups.items():
                    winner = winners[prop]
                    removed = quads if winner == "__DELETE_ALL__" else [q for q in quads if q != winner]
                    for q in removed:
                        self.db.store.remove(q)

        # If backup was created mid-loop and more handoffs were repaired, rewrite complete backup
        if not dry_run and report["backup_path"] and all_removed_records:
            Path(report["backup_path"]).write_text(
                json.dumps(all_removed_records, indent=2), encoding="utf-8"
            )
        return report

    async def human_cancel(self, handoff_id: str) -> dict:
        """§4: a person cancels a PENDING or NEEDS_HUMAN handoff (`campy handoff cancel`)."""
        handoff = await self.get_handoff(handoff_id)
        if handoff is None:
            raise HandoffBusError("handoff_not_found", f"No handoff {handoff_id!r}.")
        if handoff.get("status") not in ("PENDING", "NEEDS_HUMAN"):
            raise HandoffBusError(
                "not_cancellable",
                f"Only PENDING or NEEDS_HUMAN handoffs can be cancelled; this one is "
                f"{handoff.get('status')}.", handoff_id=handoff_id, status=handoff.get("status"))
        await self._run("handoff_bus.human_cancel", handoff_id=handoff_id, now=self.clock())
        return {"handoff_id": handoff_id, "status": (await self.get_handoff(handoff_id) or {}).get("status")}

    async def list_handoffs(self, *, status: str | None = None, limit: int = 50) -> list[dict]:
        """`campy handoff list`: newest first, optionally one status."""
        rows = await self._run("handoff_bus.list_handoffs", status_filter=status or None)
        return [_as_dict(r) for r in rows or []][: max(1, int(limit))]
