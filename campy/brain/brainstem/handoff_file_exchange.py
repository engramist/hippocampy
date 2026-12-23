"""Ephemeral local handoff transport for a bound Copilot Desktop session.

The dispatcher supplies the current attempt from the graph, retains the lease,
and completes it conditionally. A challenge correlates a reply to that attempt.
The file exchange cannot authenticate the writer.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from campy.brain.brainstem.secret_scrubber import scrub_secrets

MAX_REQUEST_BYTES = 4096
MAX_RESPONSE_BYTES = 64 * 1024
MAX_NEXT_EXPECTED_ACTION_CHARS = 2000
_SCHEMA_VERSION = 1
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PATH_COMPONENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,254}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_CHALLENGE_HASH = re.compile(r"[a-f0-9]{64}")
_REQUEST_TEMP = re.compile(r"\.request\.[a-f0-9]{32}\.tmp")
# Version 1 uses the handoff bus's outcome strings without depending on its graph imports.
_OUTCOMES = frozenset({"approved", "changes_requested", "done", "blocked"})
_RESPONSE_KINDS = frozenset({"receipt", "work"})
_CONNECTIVITY_PING_RE = re.compile(r"PING [A-Z0-9]{6,16}")
_BARE_RECEIPT_ONLY_RE = re.compile(
    r"^(?:[A-Za-z0-9_.:-]+\s+)?(?:ACK|RECEIVED)(?:\s+[A-Za-z0-9_.:#-]+){0,3}[.!]?$",
    re.IGNORECASE,
)


def is_connectivity_check(summary: str, expected_action: str = "") -> bool:
    """True only for an explicit action-free connectivity check (`PING <6-16 UPPER ALNUM>`)."""
    return bool(_CONNECTIVITY_PING_RE.fullmatch((summary or "").strip())) and not (expected_action or "").strip()


def is_bare_receipt_only(summary: str) -> bool:
    """True when the entire summary is only a bare ACK/RECEIVED receipt with no substantive work."""
    return bool(_BARE_RECEIPT_ONLY_RE.fullmatch((summary or "").strip()))
_REQUIRED_RESPONSE_FIELDS = frozenset({
    "schema_version", "handoff_id", "attempt_id", "delivery_id", "agent_id",
    "session_id", "challenge", "outcome", "summary",
})
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
                        r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----", re.DOTALL)
_LEASE_ASSIGNMENT = re.compile(r"""(?i)\blease_token["']?\s*[:=]\s*["']?[^\s"'\]},]+""")


class FileExchangeError(ValueError):
    """A context, filesystem entry, or completed envelope failed validation."""


class FileExchangeRequestTooLarge(FileExchangeError):
    """The full request would exceed the desktop reader's byte limit."""


def generate_challenge() -> str:
    """Mint a new challenge for a fresh attempt."""
    return secrets.token_urlsafe(32)


def hash_challenge(challenge: str) -> str:
    """Derive the verifier that the dispatcher persists on the attempt."""
    if not isinstance(challenge, str) or not _CHALLENGE.fullmatch(challenge):
        raise FileExchangeError("Invalid challenge format")
    return hashlib.sha256(challenge.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class FileExchangeContext:
    agent_id: str
    handoff_id: str
    attempt_id: str
    delivery_id: str
    session_id: str
    expires_at: datetime
    from_agent: str = ""
    summary: str = ""
    expected_action: str = ""
    capability: str = "communication_only"
    created_at: datetime | None = None
    challenge: str | None = field(default=None, repr=False)
    challenge_hash: str | None = field(default=None, repr=False)
    allowed_followup_agents: frozenset[str] = frozenset()
    supervised: bool = False
    active: bool = True
    assignment: str = field(default="", repr=False)


@dataclass(frozen=True)
class FileExchangeResult:
    outcome: str
    summary: str
    next_agent: str | None
    completion_source: str
    response_kind: str | None = None
    next_expected_action: str | None = None


class FileExchangeAdapter(Protocol):
    runtime: str

    def export_request(self, ctx: FileExchangeContext) -> Path: ...

    def poll_response(self, ctx: FileExchangeContext) -> FileExchangeResult | None: ...

    def cleanup(self, ctx: FileExchangeContext) -> None: ...


def _utc(timestamp: datetime) -> datetime:
    if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
        raise FileExchangeError("Exchange timestamps must be timezone-aware")
    return timestamp.astimezone(UTC)


def _text(value: object, name: str, *, required: bool = True) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise FileExchangeError(f"Invalid {name}")
    if required and not value.strip():
        raise FileExchangeError(f"Missing {name}")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise FileExchangeError(f"Invalid {name}") from None
    return value


def _scrub(value: str) -> str:
    # The shared scrubber recognizes PEM headers, so remove the full block first.
    value = _PEM_BLOCK.sub("[REDACTED:private_key_pem]", value)
    value = _LEASE_ASSIGNMENT.sub("[REDACTED:lease_token]", value)
    return scrub_secrets(value)[0]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for name, value in pairs:
        if name in obj:
            raise FileExchangeError("Duplicate JSON field")
        obj[name] = value
    return obj


def _read_json(payload: bytes) -> dict[str, object]:
    try:
        data = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeError, ValueError, RecursionError):
        raise FileExchangeError("Invalid exchange JSON") from None
    if not isinstance(data, dict):
        raise FileExchangeError("Exchange envelope must be an object")
    return data


@contextmanager
def _filesystem_errors() -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise FileExchangeError(f"Exchange filesystem operation failed (errno {exc.errno})") from None


def _open_dir(parent: int, name: str, *, private: bool, create: bool = False) -> int:
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        owners = {os.getuid()} if private else {0, os.getuid()}
        if info.st_uid not in owners or (private and stat.S_IMODE(info.st_mode) != 0o700):
            raise FileExchangeError("Unsafe exchange directory owner or permissions")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _validate_file(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise FileExchangeError("Exchange file must be a regular, singly linked file owned by the real UID")


def _inspect_file(parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    _validate_file(info)
    return info


def _read_file(parent: int, name: str, limit: int) -> bytes | None:
    # Check before open to avoid touching special files, and check the fd after open.
    _inspect_file(parent, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        _validate_file(before)
        if before.st_size > limit:
            raise FileExchangeError("Exchange file exceeds its size limit")
        data = stream.read(limit + 1)
        after = os.fstat(fd)
        _validate_file(after)
        if len(data) > limit:
            raise FileExchangeError("Exchange file exceeds its size limit")
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ):
            return None
        return data


class CopilotDesktopAdapter:
    """Use a dedicated private root outside a Git checkout.

    Atomic producers rename a complete file to response.json. Configure
    require_ready for producers that write response.json directly and can create
    response.ready after closing it.
    """

    runtime = "copilot_desktop"

    def __init__(
        self,
        exchange_root: Path,
        *,
        require_ready: bool = False,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        root = Path(exchange_root)
        if root.anchor != "/" or len(root.parts) < 2 or ".." in root.parts:
            raise FileExchangeError("Exchange root must be an absolute directory")
        if type(max_response_bytes) is not int or not 0 < max_response_bytes <= MAX_RESPONSE_BYTES:
            raise FileExchangeError("Invalid response byte limit")
        self.exchange_root = root
        self.require_ready = require_ready
        self.max_response_bytes = max_response_bytes

    @staticmethod
    def _attempt_components(ctx: FileExchangeContext) -> tuple[str, str, str]:
        parts = (ctx.agent_id, ctx.handoff_id, ctx.attempt_id)
        if any(not isinstance(part, str) or not _PATH_COMPONENT.fullmatch(part) for part in parts):
            raise FileExchangeError("Invalid exchange path component")
        return parts

    @contextmanager
    def _attempt_dir(
        self, ctx: FileExchangeContext, *, create: bool = False,
    ) -> Iterator[tuple[int, int, str]]:
        parts = self._attempt_components(ctx)
        with ExitStack() as fds:
            fd = os.open("/", _DIRECTORY_FLAGS)
            fds.callback(os.close, fd)
            root_parts = self.exchange_root.parts[1:]
            for index, name in enumerate(root_parts):
                is_root = index == len(root_parts) - 1
                # Check every ancestor, including Git worktrees with a .git file.
                self._reject_git(fd)
                fd = _open_dir(fd, name, private=is_root, create=create and is_root)
                fds.callback(os.close, fd)
            self._reject_git(fd)
            for name in parts:
                parent = fd
                fd = _open_dir(parent, name, private=True, create=create)
                fds.callback(os.close, fd)
            yield fd, parent, parts[-1]

    @staticmethod
    def _reject_git(fd: int) -> None:
        try:
            os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise FileExchangeError("Exchange root must be outside Git checkouts")

    @staticmethod
    def _identifiers(ctx: FileExchangeContext) -> dict[str, str]:
        return {
            "handoff_id": ctx.handoff_id,
            "attempt_id": ctx.attempt_id,
            "delivery_id": _text(ctx.delivery_id, "delivery_id"),
            "session_id": _text(ctx.session_id, "session_id"),
        }

    def export_request(self, ctx: FileExchangeContext) -> Path:
        now = datetime.now(UTC)
        created_at = _utc(ctx.created_at) if ctx.created_at is not None else now
        expires_at = _utc(ctx.expires_at)
        if not ctx.active or expires_at <= max(now, created_at):
            raise FileExchangeError("Exchange attempt is inactive or expired")
        if ctx.challenge is None or not hmac.compare_digest(
            hash_challenge(ctx.challenge), self._verifier(ctx),
        ):
            raise FileExchangeError("Export requires the challenge matching the stored verifier")
        summary = _text(ctx.summary, "summary")
        expected_action = _text(ctx.expected_action, "expected_action", required=False)
        assignment = _text(ctx.assignment, "assignment", required=False)
        # The desktop reader uses summary to route work and requires an empty action for PING.
        if assignment and not is_connectivity_check(summary, expected_action):
            assignment = f"Compiled handoff assignment\n{assignment}"
            expected_action = f"{expected_action}\n\n{assignment}" if expected_action else assignment
        request = {
            "schema_version": _SCHEMA_VERSION,
            **self._identifiers(ctx),
            "from_agent": _text(ctx.from_agent, "from_agent"),
            "to_agent": ctx.agent_id,
            "capability": _text(ctx.capability, "capability"),
            "summary": _scrub(summary),
            "expected_action": _scrub(expected_action),
            "challenge": ctx.challenge,
            "created_at": created_at.isoformat(timespec="microseconds"),
            "expires_at": expires_at.isoformat(timespec="microseconds"),
        }
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
        if len(payload) > MAX_REQUEST_BYTES:
            raise FileExchangeRequestTooLarge(f"Exchange request exceeds {MAX_REQUEST_BYTES} bytes")
        with _filesystem_errors(), self._attempt_dir(ctx, create=True) as (fd, parent, attempt):
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._confirm_attempt_dir(fd, parent, attempt)
            if expires_at <= datetime.now(UTC):
                raise FileExchangeError("Exchange attempt expired before export")
            try:
                self._verify_existing_request(fd, request, len(payload), ctx.created_at is None)
            except FileNotFoundError:
                self._publish_request(fd, payload)
        return self.exchange_root.joinpath(*self._attempt_components(ctx), "request.json")

    @staticmethod
    def _publish_request(fd: int, payload: bytes) -> None:
        temp = f".request.{secrets.token_hex(16)}.tmp"
        temp_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=fd)
        try:
            with os.fdopen(temp_fd, "wb") as stream:
                stream.write(payload)
            os.replace(temp, "request.json", src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=fd)

    @staticmethod
    def _verify_existing_request(
        fd: int, request: dict[str, object], size: int, generated_timestamp: bool,
    ) -> None:
        existing = _read_file(fd, "request.json", size)
        if existing is None:
            raise FileExchangeError("Existing request changed during inspection")
        envelope = _read_json(existing)
        if generated_timestamp and isinstance(envelope.get("created_at"), str):
            # A retry with no explicit timestamp retains the first export time.
            try:
                _utc(datetime.fromisoformat(envelope["created_at"]))
            except ValueError:
                raise FileExchangeError("Invalid existing request timestamp") from None
            request = {**request, "created_at": envelope["created_at"]}
        if envelope != request or type(envelope.get("schema_version")) is not int:
            raise FileExchangeError("Existing request does not match the attempt")

    @staticmethod
    def _verifier(ctx: FileExchangeContext) -> str:
        value = ctx.challenge_hash
        if not isinstance(value, str) or not _CHALLENGE_HASH.fullmatch(value):
            raise FileExchangeError("Attempt requires a valid stored challenge verifier")
        return value

    def poll_response(self, ctx: FileExchangeContext) -> FileExchangeResult | None:
        # The dispatcher establishes active from the graph. It must conditionally
        # consume the result under its internal lease before any follow-up or cleanup.
        if not ctx.active or _utc(ctx.expires_at) <= datetime.now(UTC):
            return None
        verifier = self._verifier(ctx)
        with _filesystem_errors():
            try:
                with self._attempt_dir(ctx) as (fd, _, _):
                    if self.require_ready:
                        _inspect_file(fd, "response.ready")
                    payload = _read_file(fd, "response.json", self.max_response_bytes)
            except FileNotFoundError:
                return None
        if payload is None or _utc(ctx.expires_at) <= datetime.now(UTC):
            return None

        data = _read_json(payload)
        fields = data.keys()
        optional_fields = {"next_agent", "next_expected_action", "response_kind"}
        if not _REQUIRED_RESPONSE_FIELDS <= fields or fields - _REQUIRED_RESPONSE_FIELDS - optional_fields:
            raise FileExchangeError("Invalid response fields")
        if type(data["schema_version"]) is not int or data["schema_version"] != _SCHEMA_VERSION:
            raise FileExchangeError("Unsupported response schema version")
        for key, expected in {**self._identifiers(ctx), "agent_id": ctx.agent_id}.items():
            if data[key] != expected:
                raise FileExchangeError(f"Response {key} does not match the attempt")
        challenge = _text(data["challenge"], "challenge")
        if not hmac.compare_digest(hash_challenge(challenge), verifier):
            raise FileExchangeError("Response challenge does not match the attempt")
        outcome = _text(data["outcome"], "outcome")
        if outcome not in _OUTCOMES:
            raise FileExchangeError("Invalid response outcome")
        next_agent = data.get("next_agent")
        if next_agent is not None:
            next_agent = _text(next_agent, "next_agent")
            if next_agent not in ctx.allowed_followup_agents:
                raise FileExchangeError("Follow-up agent is outside the profile allowlist")
        summary = _text(data["summary"], "summary").replace(challenge, "[REDACTED:challenge]")
        summary = _scrub(summary)
        if _utc(ctx.expires_at) <= datetime.now(UTC):
            return None
        raw_kind = data.get("response_kind")
        if raw_kind is not None:
            if not isinstance(raw_kind, str) or raw_kind not in _RESPONSE_KINDS:
                raise FileExchangeError("Invalid response_kind")
            response_kind: str | None = raw_kind
        else:
            response_kind = None
        raw_next_action = data.get("next_expected_action")
        next_expected_action: str | None = None
        if raw_next_action is not None:
            if next_agent is None:
                raise FileExchangeError("next_expected_action requires next_agent")
            cleaned_next = _text(raw_next_action, "next_expected_action")
            if len(cleaned_next) > MAX_NEXT_EXPECTED_ACTION_CHARS:
                raise FileExchangeError("next_expected_action exceeds maximum length")
            next_expected_action = _scrub(cleaned_next.replace(challenge, "[REDACTED:challenge]"))
        source = "file_exchange_supervised" if ctx.supervised else "file_exchange_correlated"
        return FileExchangeResult(
            outcome=outcome,
            summary=summary,
            next_agent=next_agent,
            completion_source=source,
            response_kind=response_kind,
            next_expected_action=next_expected_action,
        )

    @staticmethod
    def _confirm_attempt_dir(fd: int, parent: int, attempt: str) -> None:
        entry = os.stat(attempt, dir_fd=parent, follow_symlinks=False)
        if not os.path.samestat(os.fstat(fd), entry):
            raise FileExchangeError("Attempt directory moved during operation")

    def cleanup(self, ctx: FileExchangeContext) -> None:
        with _filesystem_errors(), suppress(FileNotFoundError):
            with self._attempt_dir(ctx) as (fd, parent, attempt):
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._confirm_attempt_dir(fd, parent, attempt)
                known = {"request.json", "response.json", "response.json.tmp", "response.ready"}
                for name in os.listdir(fd):
                    if name in known or _REQUEST_TEMP.fullmatch(name):
                        with suppress(FileNotFoundError):
                            _inspect_file(fd, name)
                            os.unlink(name, dir_fd=fd)
                self._confirm_attempt_dir(fd, parent, attempt)
                os.rmdir(attempt, dir_fd=parent)
