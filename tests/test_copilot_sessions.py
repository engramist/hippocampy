import os
from datetime import UTC, datetime
from pathlib import Path

from campy.brain.brainstem.copilot_sessions import discover_copilot_desktop_sessions


def _workspace(base: Path, account: str, session: str, content: str) -> Path:
    file = base / account / "session-state" / session / "workspace.yaml"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")
    return file


def test_discovers_all_accounts_with_board_fields_and_selected_metadata(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    base = home / "Library/Application Support/Microsoft/CopilotAppHost/CopilotCodingHome"
    project = home / "project"
    project.mkdir()
    alias = home / "alias"
    alias.symlink_to(project, target_is_directory=True)
    _workspace(base, "acct-a", "session-a", f"""id: session-a
cwd: "{alias}"
name: |-
  Team: Copilot
  planning session
repository: example/project
branch: feature/session-discovery
client_name: client/1.2.3
updated_at: 2026-01-01T14:00:00+02:00
unknown_format: !future {{name: hidden}}
secret: hidden
""")
    _workspace(base, "acct-b", "session-b", """id: session-b
title: 'A ''quoted'' title # literal'
updated_at: "2026-01-01T11:59:59Z"
cwd: relative/path
repository: https://secret@example.invalid/project
branch: https://secret@example.invalid/project
client_name: https://secret@example.invalid/project
""")
    assert discover_copilot_desktop_sessions() == [
        {
            "session_id": "session-a",
            "title": "Team: Copilot planning session",
            "updated_at": "2026-01-01T12:00:00+00:00",
            "cwd": str(project),
            "repository": "example/project",
            "branch": "feature/session-discovery",
            "client_name": "client/1.2.3",
        },
        {
            "session_id": "session-b",
            "title": "A 'quoted' title # literal",
            "updated_at": "2026-01-01T11:59:59+00:00",
            "cwd": None,
            "repository": None,
            "branch": None,
            "client_name": None,
        },
    ]


def test_skips_unusable_metadata_and_uses_mtime_and_directory_name(tmp_path):
    base = tmp_path.resolve() / "coding"
    good = _workspace(base, "acct", "no-fields", "name: null\nupdated_at: invalid\n")
    seconds = 1_765_000_000
    os.utime(good, (seconds, seconds))
    for session, content in {
        "wrong-id": "id: other-session",
        "bad-id": "id: []",
        "duplicate": "id: duplicate\nid: incorrect",
        "broken": "name: [",
        "list": "- unrecognized",
        "oversized": f"name: {'x' * (64 * 1024)}",
    }.items():
        _workspace(base, "acct", session, content)
    _workspace(base, "acct", "bad-encoding", "").write_bytes(b"\xff")
    state = good.parent.parent
    (state / "fifo").mkdir()
    os.mkfifo(state / "fifo" / "workspace.yaml")

    rows = discover_copilot_desktop_sessions(base)

    assert [(row["session_id"], row["title"], row["updated_at"]) for row in rows] == [
        ("no-fields", "Copilot session no-field", datetime.fromtimestamp(seconds, tz=UTC).isoformat()),
    ]
    assert discover_copilot_desktop_sessions(base / "missing") == []


def test_keeps_latest_duplicate_and_bounds_the_title(tmp_path):
    base = tmp_path.resolve() / "coding"
    _workspace(base, "first", "session", "name: Old\nupdated_at: 2026-01-01T01:00:00Z")
    _workspace(base, "second", "session", f"name: {'a' * 90}\nupdated_at: 2026-01-01T02:00:00Z")

    rows = discover_copilot_desktop_sessions(base)

    assert len(rows) == 1
    assert rows[0]["title"] == "a" * 71 + "…"


def test_never_follows_links_in_metadata_tree(tmp_path):
    root = tmp_path.resolve()
    base = root / "coding"
    _workspace(base, "acct", "valid", "name: Valid")
    outside = _workspace(root / "outside", "acct", "outside", "name: Outside")
    state = base / "acct" / "session-state"
    for link, target in [
        (base / "linked-account", outside.parents[2]),
        (base / "acct-with-linked-state" / "session-state", outside.parents[1]),
        (state / "linked-session", outside.parent),
        (state / "linked-file" / "workspace.yaml", outside),
    ]:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target, target_is_directory=target.is_dir())
    linked_root = root / "linked-root"
    linked_root.symlink_to(root, target_is_directory=True)

    assert [row["session_id"] for row in discover_copilot_desktop_sessions(base)] == ["valid"]
    assert discover_copilot_desktop_sessions(linked_root / "coding") == []
