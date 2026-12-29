"""B587: the two subjects of a work chat, resolved by rule from the graph.

A turn typed to a coding agent has no speaker name and often no named subject ("I want results in percentages", "we use
Oxigraph"). Two Concepts give those facts something to hang off:

  * the user: one Person Concept per store. It is the "User" Concept question analysis already resolves I/me/my to
    (`question_analysis`, `[retrieval] first_person_subject`), so what is stored here is what a question finds.
    Not used in a session where anyone is named: there "I" is that person.
  * the project: one Concept per project, from the folder capture recorded for the session. Never from the model.
    Worktrees and subfolders are the same project. A session that spans several projects has none.

Nothing is cached: the graph is read on every turn (no shadow stores).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tomllib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

USER_CONCEPT_ID = "person:user"
USER_LABEL = "User"

_AGENT_WORKTREE_RE = re.compile(r"/\.(?:claude|codex|cursor|git)/worktrees/.*$")
_GITDIR_RE = re.compile(r"^gitdir:\s*(.+?)/\.git/worktrees/[^/]+\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Project:
    concept_id: str
    name: str
    aliases: tuple[str, ...] = ()

    def surfaces(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


def project_root(folder: str) -> str | None:
    """The main checkout a recorded folder belongs to, or None when it is not a project (home, "/")."""
    path = _AGENT_WORKTREE_RE.sub("", (folder or "").strip().replace("\\", "/")).rstrip("/")
    if not path:
        return None
    here = Path(path)
    try:
        if here in (Path.home(), Path(here.anchor)):
            return None
        for parent in (here, *here.parents):
            git = parent / ".git"
            if git.is_dir():
                return str(parent)
            if git.is_file():          # a linked worktree names its main checkout
                m = _GITDIR_RE.search(git.read_text(errors="replace"))
                return m.group(1) if m else str(parent)
    except OSError:
        _logger.debug("project folder not readable", exc_info=True)
    return path


def manifest_aliases(root: str) -> tuple[str, ...]:
    """Other names the project declares for itself: package and command names in pyproject.toml / package.json."""
    names: list[str] = []
    try:
        toml = Path(root) / "pyproject.toml"
        if toml.is_file():
            data = tomllib.loads(toml.read_text(errors="replace")).get("project") or {}
            names += [str(data.get("name") or ""), *(data.get("scripts") or {})]
        pkg = Path(root) / "package.json"
        if pkg.is_file():
            data = json.loads(pkg.read_text(errors="replace"))
            bins = data.get("bin")
            names += [str(data.get("name") or ""), *(bins if isinstance(bins, dict) else ())]
    except (OSError, ValueError, AttributeError, TypeError):
        _logger.debug("project manifest not readable", exc_info=True)
    own = Path(root).name.casefold()
    return tuple(dict.fromkeys(n for n in names if 2 < len(n) <= 60 and n.casefold() != own))[:8]


def project_concept_id(root: str) -> str:
    return "project:" + hashlib.sha256(root.encode()).hexdigest()[:16]


async def ensure_user(gw: Any, known_persons: dict[str, str]) -> str:
    """The user's Concept id: the store's existing "User" person, else one created under a fixed id."""
    for name, cid in known_persons.items():
        if name.casefold() == USER_LABEL.casefold():
            return cid
    await gw.run("session_subjects.ensure_concept", cid=USER_CONCEPT_ID, text=USER_LABEL, gist="Agent",
                 stype="Person", now=datetime.now(timezone.utc))
    return USER_CONCEPT_ID


async def has_named_speaker(gw: Any, message_id: str) -> bool:
    return bool(await gw.run("session_subjects.named_speaker", mid=message_id))


async def ensure_project(gw: Any, message_id: str) -> Project | None:
    """The one project the turn's session works on, with its Concept and ABOUT_PROJECT edges written; None when the
    session has no project or several."""
    found: dict[str, tuple[str, str]] = {}          # project Concept id -> (name, folder)
    unlinked: list[tuple[str, str]] = []
    for r in await gw.run("session_subjects.message_projects", mid=message_id) or []:
        root = project_root(str(r.get("root") or ""))
        if not root:
            continue
        # what the graph already says wins: a worktree's folder may be gone by now
        cid = str(r.get("project_id") or "") or project_concept_id(root)
        found.setdefault(cid, (str(r.get("project_name") or "") or Path(root).name, root))
        if not r.get("project_id"):
            unlinked.append((str(r["quest_id"]), cid))
    if len(found) != 1:
        return None
    (cid, (name, root)), = found.items()
    aliases = manifest_aliases(root)
    if unlinked:
        now = datetime.now(timezone.utc)
        new = not await gw.run("observations.get_concept", cid=cid)
        await gw.run("session_subjects.ensure_concept", cid=cid, text=name, gist="Project", stype="Project", now=now)
        for alias in aliases if new else ():
            lid = str(uuid.uuid4())
            await gw.run("quests.create_alt_label", lid=lid, txt=alias, now=now.isoformat())
            await gw.run("quests.link_concept_has_alt_label", cid=cid, lid=lid)
        for qid, _ in unlinked:
            await gw.run("session_subjects.link_project", qid=qid, cid=cid)
    return Project(cid, name, aliases)
