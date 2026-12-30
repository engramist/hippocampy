"""Edit Codex's `config.toml` without touching anything that is not Campy's.

The file belongs to the user and has no comment-preserving writer in the standard library, so tables are removed by
line. A table runs from its header to the next header; an array such as `args = ["-m", ...]` is not a header.
"""

from __future__ import annotations

import re

_KEY = r"""(?:[A-Za-z0-9_-]+|"[^"\n]*"|'[^'\n]*')"""
_HEADER_RE = re.compile(rf"^\s*\[{{1,2}}\s*({_KEY}(?:\s*\.\s*{_KEY})*)\s*\]{{1,2}}\s*(?:#.*)?$")
# What the old uninstaller left behind after cutting a Campy table at the `[` of its args. Invalid TOML.
_ORPHAN_ARGS_RE = re.compile(r'^\s*\["-m",\s*"(?:campy|sidequests)\.adapters\.[\w.]+"\]\s*$')


def _header(line: str) -> list[str] | None:
    m = _HEADER_RE.match(line)
    return [k.strip("\"'") for k in re.findall(_KEY, m.group(1))] if m else None


def remove_mcp_servers(content: str, names: tuple[str, ...], *, subtables: bool = True) -> str:
    """`content` without the `[mcp_servers.<name>]` tables and any orphaned args line. `subtables=False` keeps
    `[mcp_servers.<name>.env]` and the like, for a caller about to write the main table again."""
    kept: list[str] = []
    skipping = False
    for line in content.splitlines(keepends=True):
        keys = _header(line)
        if keys is not None:
            skipping = len(keys) > 1 and keys[0] == "mcp_servers" and keys[1] in names and (subtables or len(keys) == 2)
        if not skipping and not _ORPHAN_ARGS_RE.match(line):
            kept.append(line)
    return "".join(kept)
