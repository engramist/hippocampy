"""Read-only discovery of Microsoft 365 Copilot Desktop coding sessions."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, ScalarNode

_COPILOT_HOME = Path("Library/Application Support/Microsoft/CopilotAppHost/CopilotCodingHome")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_METADATA_BYTES = 64 * 1024
_DISPLAY_METADATA = {
    "repository": re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"),
    "branch": re.compile(r"[A-Za-z0-9_.+\-]+(?:/[A-Za-z0-9_.+\-]+)*"),
    "client_name": re.compile(r"[A-Za-z0-9_.-]+(?:[ /][A-Za-z0-9_.-]+)*"),
}
_METADATA_FIELDS = frozenset({"id", "cwd", "name", "title", "updated_at", *_DISPLAY_METADATA})


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    """Anchor traversal to directory descriptors and reject symlink components."""
    path = path.expanduser().absolute()
    fd = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            if part == "..":
                raise ValueError("Parent traversal in Copilot home")
            child_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_child_directory(fd: int, name: str) -> Iterator[int]:
    child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
    try:
        yield child_fd
    finally:
        os.close(child_fd)


def _read_metadata(session_fd: int) -> tuple[dict[str, str], datetime]:
    fd = os.open(
        "workspace.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        dir_fd=session_fd,
    )
    with os.fdopen(fd, "rb") as stream:
        file_stat = os.fstat(stream.fileno())
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > _MAX_METADATA_BYTES:
            raise ValueError("Invalid Copilot workspace metadata file")
        data = stream.read(_MAX_METADATA_BYTES + 1)
    if len(data) > _MAX_METADATA_BYTES:
        raise ValueError("Copilot workspace metadata exceeds the size limit")

    # Read only known top-level scalars. Composing nodes preserves quoted and
    # multiline strings while avoiding construction of arbitrary YAML values.
    document = yaml.compose(data.decode("utf-8-sig"), Loader=yaml.SafeLoader)
    if not isinstance(document, MappingNode):
        raise ValueError("Copilot workspace metadata must be a mapping")
    metadata: dict[str, str] = {}
    seen: set[str] = set()
    for key, value in document.value:
        if not isinstance(key, ScalarNode) or key.value not in _METADATA_FIELDS:
            continue
        field = key.value
        if field in seen:
            raise ValueError("Duplicate Copilot workspace metadata field")
        seen.add(field)
        if isinstance(value, ScalarNode) and (
            value.tag == "tag:yaml.org,2002:str"
            or (field == "updated_at" and value.tag == "tag:yaml.org,2002:timestamp")
        ):
            metadata[field] = value.value
    if "id" in seen and "id" not in metadata:
        raise ValueError("Invalid Copilot workspace session ID")
    if not metadata:
        raise ValueError("No recognized Copilot workspace metadata")
    updated_at = datetime.fromtimestamp(file_stat.st_mtime, tz=UTC)
    return metadata, updated_at


def _session_row(session_fd: int, session_id: str) -> dict:
    metadata, updated_at = _read_metadata(session_fd)
    if metadata.get("id", session_id) != session_id:
        raise ValueError("Copilot workspace session ID does not match its directory")
    try:
        timestamp = datetime.fromisoformat(metadata.get("updated_at", ""))
        updated_at = timestamp.astimezone(UTC) if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        pass

    cwd = metadata.get("cwd")
    if cwd and os.path.isabs(cwd) and "\0" not in cwd:
        cwd = os.path.realpath(cwd)
    else:
        cwd = None
    title = metadata.get("name") or metadata.get("title") or ""
    title = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    if not title:
        title = f"Copilot session {session_id[:8]}"
    if len(title) > 72:
        title = title[:71].rstrip() + "…"
    row = {"session_id": session_id, "title": title, "updated_at": updated_at.isoformat(), "cwd": cwd}
    for field, pattern in _DISPLAY_METADATA.items():
        label = metadata.get(field, "")
        row[field] = label if len(label) <= 128 and pattern.fullmatch(label) else None
    return row


def _account_sessions(base_fd: int, account: str) -> Iterator[dict]:
    with (
        _open_child_directory(base_fd, account) as account_fd,
        _open_child_directory(account_fd, "session-state") as state_fd,
    ):
        for session_id in sorted(os.listdir(state_fd)):
            try:
                with _open_child_directory(state_fd, session_id) as session_fd:
                    row = _session_row(session_fd, session_id)
            except (OSError, ValueError, yaml.YAMLError, RecursionError):
                continue
            yield row


def discover_copilot_desktop_sessions(base_dir: Path | None = None) -> list[dict]:
    """Return board-shaped session metadata from all Copilot Coding Home accounts.

    Pass a CopilotCodingHome directory to override the standard macOS location.
    A duplicate session ID uses its most recently updated workspace metadata.
    """
    base = base_dir if base_dir is not None else Path.home() / _COPILOT_HOME
    by_id: dict[str, dict] = {}
    try:
        with _open_directory(base) as base_fd:
            for account in sorted(os.listdir(base_fd)):
                try:
                    for row in _account_sessions(base_fd, account):
                        existing = by_id.get(row["session_id"])
                        if existing is None or row["updated_at"] > existing["updated_at"]:
                            by_id[row["session_id"]] = row
                except OSError:
                    continue
    except (OSError, ValueError):
        return []
    return sorted(by_id.values(), key=lambda row: row["updated_at"], reverse=True)
