"""Pluggable Cross-Machine Handoff Transport Abstraction & Global Identity (Phase 1).

Local-only foundation: defines global canonical agent IDs (`<installation_id>/<agent_id>`),
multi-host/multi-transport configuration (zero raw credentials in `campy.toml`), the
`HandoffTransport` ABC, and an `InMemoryTransport` reference implementation for
multi-daemon local testing (crash-before-save, duplicates, out-of-order events, tampering).

No external repositories, credentials, or network calls are made in Phase 1.
"""
from __future__ import annotations

import copy
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1

OUTBOUND_POLICIES = frozenset({"denied", "approve_each", "auto"})

DELIVERY_STATES = frozenset({
    "QUEUED",
    "AWAITING_APPROVAL",
    "PUBLISHED",
    "DELIVERED",
    "ACKNOWLEDGED",
    "FAILED",
    "CANCELLED",
})

EVENT_TYPES = frozenset({
    "envelope",
    "delivery_receipt",
    "delivery_failed",
    "pickup",
    "ack",
    "completion",
    "cancel",
})

_INSTALLATION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
_LOCAL_AGENT_RE = re.compile(r"^agent:[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


def validate_installation_id(installation_id: str) -> str:
    clean = (installation_id or "").strip().lower()
    if not _INSTALLATION_RE.match(clean):
        raise ValueError(
            f"Invalid installation_id {installation_id!r}: must match ^[a-z0-9][a-z0-9._-]{{1,62}}$."
        )
    return clean


def format_global_agent_id(installation_id: str, agent_id: str) -> str:
    """Canonical global agent identity: `<installation_id>/<agent_id>`."""
    inst = validate_installation_id(installation_id)
    aid = (agent_id or "").strip()
    if not _LOCAL_AGENT_RE.match(aid):
        raise ValueError(f"Invalid local agent_id {agent_id!r}: must look like 'agent:<name>'.")
    return f"{inst}/{aid}"


def parse_global_agent_id(global_agent_id: str) -> tuple[str, str]:
    """Parse `<installation_id>/<agent_id>` -> `(installation_id, agent_id)`."""
    raw = (global_agent_id or "").strip()
    if "/" not in raw:
        raise ValueError(f"Expected global agent id '<installation_id>/agent:<name>', got {global_agent_id!r}.")
    inst_part, agent_part = raw.split("/", 1)
    return validate_installation_id(inst_part), format_global_agent_id(inst_part, agent_part).split("/", 1)[1]


@dataclass(frozen=True)
class TransportConfig:
    """User-configurable remote transport declaration (zero raw secrets in campy.toml)."""

    name: str
    kind: str = "github"                  # "github" | "in_memory" | custom
    host: str = "github.com"              # supports github.com or GitHub Enterprise host
    repo: str = ""                        # e.g. "owner/campy-handoffs"
    auth_ref: str = ""                    # e.g. "gh:default", "env:CAMPY_GH_TOKEN", "keychain:campy-gh"
    enabled: bool = False                 # local-only by default
    max_payload_bytes: int = 32_768
    poll_interval_seconds: float = 30.0
    extra: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if self.auth_ref and any(
            self.auth_ref.startswith(prefix)
            for prefix in ("ghp_", "github_pat_", "gho_", "ghu_", "ghs_")
        ):
            raise ValueError(
                "Raw GitHub tokens are forbidden in TransportConfig.auth_ref; "
                "use a reference like 'gh:<account>', 'env:<VAR>', or 'keychain:<service>'."
            )


class HandoffTransport(ABC):
    """Replaceable remote transport contract (GitHub Hybrid v1, GHE, MQ, relay, or InMemory)."""

    name: str

    @abstractmethod
    async def publish_directory(self, installation_id: str, signed_directory: dict[str, Any]) -> str:
        """Publish this installation's signed directory record. Returns version/ref."""

    @abstractmethod
    async def fetch_directories(self) -> list[dict[str, Any]]:
        """Fetch all published installation directory records."""

    @abstractmethod
    async def publish_envelope(self, signed_envelope: dict[str, Any]) -> str:
        """Publish a signed handoff envelope. Returns transport external_ref (e.g. 'issue#42')."""

    @abstractmethod
    async def find_envelope_by_message_id(self, message_id: str) -> str | None:
        """Crash-before-save recovery: look up an already-published envelope by message_id."""

    @abstractmethod
    async def poll_envelopes(
        self, to_installation: str, *, since_cursor: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return `(envelopes, next_cursor)` addressed to `to_installation`."""

    @abstractmethod
    async def publish_event(self, external_ref: str, signed_event: dict[str, Any]) -> str:
        """Publish a signed receipt/ack/completion/cancel event on `external_ref`."""

    @abstractmethod
    async def poll_events(
        self, external_ref: str, *, since_cursor: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return `(events, next_cursor)` for `external_ref`."""

    @abstractmethod
    async def health_check(self) -> dict[str, Any]:
        """Return transport health metadata (ok, name, latency/errors)."""

    def commit_poll_state(self) -> None:
        """Promote staged conditional-poll cursors/ETags ONLY after durable Oxigraph import."""

    def discard_poll_state(self) -> None:
        """Discard staged conditional-poll cursors/ETags on failure before durable import."""


class InMemoryTransport(HandoffTransport):
    """Deterministic in-memory transport for local multi-daemon Phase 1 testing.

    Supports simulating crash-before-save, duplicate/out-of-order events, edited/tampered
    comments, and offline/restarted machines without touching any external network.
    """

    def __init__(self, name: str = "in_memory") -> None:
        self.name = name
        self._directories: dict[str, dict[str, Any]] = {}
        self._envelopes: dict[str, dict[str, Any]] = {}       # external_ref -> envelope
        self._by_message_id: dict[str, str] = {}              # message_id -> external_ref
        self._events: dict[str, list[dict[str, Any]]] = {}    # external_ref -> [events]
        self._seq: int = 0
        self.fail_next_publish: bool = False
        self.crash_after_publish_before_return: bool = False

    async def publish_directory(self, installation_id: str, signed_directory: dict[str, Any]) -> str:
        self._seq += 1
        self._directories[installation_id] = copy.deepcopy(signed_directory)
        return f"dir:{installation_id}@{self._seq}"

    async def fetch_directories(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for v in self._directories.values()]

    async def publish_envelope(self, signed_envelope: dict[str, Any]) -> str:
        if self.fail_next_publish:
            self.fail_next_publish = False
            raise RuntimeError("simulated transport publish failure")
        mid = str(signed_envelope["message_id"])
        if mid in self._by_message_id:
            return self._by_message_id[mid]
        self._seq += 1
        ref = f"mem#{self._seq}"
        self._envelopes[ref] = copy.deepcopy(signed_envelope)
        self._by_message_id[mid] = ref
        self._events.setdefault(ref, [])
        if self.crash_after_publish_before_return:
            self.crash_after_publish_before_return = False
            raise RuntimeError("simulated sender crash after publish before saving external_ref")
        return ref

    async def find_envelope_by_message_id(self, message_id: str) -> str | None:
        return self._by_message_id.get(message_id)

    async def poll_envelopes(
        self, to_installation: str, *, since_cursor: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        matched = [
            {"external_ref": ref, "envelope": copy.deepcopy(env)}
            for ref, env in self._envelopes.items()
            if env.get("to_installation") == to_installation
        ]
        return matched, str(self._seq)

    async def publish_event(self, external_ref: str, signed_event: dict[str, Any]) -> str:
        if external_ref not in self._envelopes:
            raise KeyError(f"Unknown external_ref {external_ref!r}")
        self._seq += 1
        self._events.setdefault(external_ref, []).append(copy.deepcopy(signed_event))
        return f"{external_ref}:evt#{self._seq}"

    async def poll_events(
        self, external_ref: str, *, since_cursor: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        evts = [copy.deepcopy(e) for e in self._events.get(external_ref, [])]
        return evts, str(len(evts))

    async def health_check(self) -> dict[str, Any]:
        return {"ok": True, "name": self.name, "kind": "in_memory", "envelopes": len(self._envelopes)}
