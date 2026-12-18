"""
#602 / #603: where a user turn came from, and whether it may be out of date.

Write (capture): `notify_turn` takes `source_app`, `source_session_id` and
`source_title` (#602). The app and conversation id land on the Session's B321
columns (`external_app_id`, `external_session_id`); the title on
`Session.external_title`. Every user turn also gets a shelf-life class
(`Message.volatility`, #603) from `temporal_lobe.observations.volatility`.
`backfill_volatility(db)` classifies the user turns of a store written before.

Read (bundle): `load_origins(gw, message_uris)` returns, per turn the bundle is
about to show, its app, conversation title, the date it was said and its
class; `origin_note(...)` turns that into the words added to the turn's stamp:

    [user, 2026-11-20 14:05 · via claude_code, "hippocampy capture filter"] ...
    [user, 2026-02-10 18:00 · may be out of date: said 304 days ago] ...

Rendering only reads; the model never works out an age or a shelf life
(PRINCIPLES 3). Ages are counted to the question's own date when the question
carries one in LongMemEval's form, `(Current date: YYYY-MM-DD)`, else to today.

Config:
- `[provenance] source_stamp` (default on; env `CAMPY_SOURCE_STAMP=0` turns it
  off). Changes nothing for a turn whose Session has no app or title, so a
  store written without #602 fields renders byte-identically.
- `[freshness] hedge` (default OFF; env `CAMPY_FRESHNESS_HEDGE=1`; in no
  profile until gated): mark a turn whose class is "fast" or "medium" and
  whose age is past that class's shelf life (`fast_days`, default 60;
  `medium_days`, default 180). "never" and unclassified turns are never marked.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from typing import Any

_logger = logging.getLogger(__name__)

MESSAGE_URI_PREFIX = "https://campy.dev/id/Message/"

DEFAULT_SHELF_LIFE_DAYS = {"fast": 60, "medium": 180}

SOURCE_STAMP_SUFFIX = ("; \"via <app>, <title>\" in a stamp is the app and conversation the turn was said in "
                       "-- name them when asked where something came from, and name no app or conversation "
                       "a turn's stamp does not show")
STALE_SUFFIX = ("; a stamp marked \"may be out of date\" is a thing that changes (a tool, a project's status, a "
                "role, a plan) said long before the question with nothing newer shown -- give it, say when it was "
                "said, and say it may have changed since")

_CURRENT_DATE_RE = re.compile(r"\(\s*current\s+date\s*:\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE)


def source_stamp_enabled(config: dict | None) -> bool:
    """`[provenance] source_stamp` (default on)."""
    return bool(((config or {}).get("provenance") or {}).get("source_stamp", True))


def freshness_hedge_enabled(config: dict | None) -> bool:
    """`[freshness] hedge` (default off)."""
    return bool(((config or {}).get("freshness") or {}).get("hedge", False))


def shelf_life_days(config: dict | None, volatility: str | None) -> int | None:
    """Days a turn of this class stays current; None for "never" or no class."""
    if volatility not in DEFAULT_SHELF_LIFE_DAYS:
        return None
    raw = ((config or {}).get("freshness") or {}).get(f"{volatility}_days", DEFAULT_SHELF_LIFE_DAYS[volatility])
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SHELF_LIFE_DAYS[volatility]
    return days if days > 0 else None


def as_of_date(query: str | None) -> date:
    """The date ages are counted to: the question's own "(Current date: ...)", else today (UTC)."""
    m = _CURRENT_DATE_RE.search(query or "")
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            pass
    return datetime.now(UTC).date()


def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def stale_age_info(origin: dict | None, config: dict | None, as_of: date) -> tuple[int, str, int] | None:
    """(age_days, volatility, shelf_life_days) when the turn is past its class's
    shelf life, regardless of whether `[freshness] hedge` text stamping is on.
    Returns None for "never", unclassified, or fresh turns (#603 / #609)."""
    if not origin:
        return None
    vol = origin.get("volatility")
    life = shelf_life_days(config, vol)
    said = _as_date(origin.get("occurred_at") or origin.get("created_at"))
    if life is None or said is None:
        return None
    age = (as_of - said).days
    return (age, str(vol), life) if age > life else None


def stale_days(origin: dict | None, config: dict | None, as_of: date) -> int | None:
    """The turn's age in days when it is past its class's shelf life and hedge is on, else None."""
    if not freshness_hedge_enabled(config):
        return None
    info = stale_age_info(origin, config, as_of)
    return info[0] if info is not None else None


def origin_note(origin: dict | None, config: dict | None, as_of: date) -> tuple[str, int | None]:
    """(the words added to a turn's stamp, its stale age or None). Empty when nothing applies."""
    if not origin:
        return "", None
    parts = []
    if source_stamp_enabled(config):
        app = (origin.get("app") or "").strip()
        title = (origin.get("title") or "").strip()
        if app and title:
            parts.append(f'via {app}, "{title}"')
        elif app:
            parts.append(f"via {app}")
        elif title:
            parts.append(f'in "{title}"')
    age = stale_days(origin, config, as_of)
    if age is not None:
        parts.append(f"may be out of date: said {age} days ago")
    return " · ".join(parts), age


async def load_origins(gw: Any, message_uris: list[str]) -> dict[str, dict]:
    """The app, title, dates and class of the given Messages (instance URIs), by
    URI. Empty on any failure: a missing stamp never breaks the bundle."""
    # Only Message nodes carry an origin; other ids (or none) cost no query.
    uris = [u for u in dict.fromkeys(message_uris) if u and str(u).startswith(MESSAGE_URI_PREFIX)]
    if not uris:
        return {}
    try:
        rows = await gw.run("turn_origin.for_messages", ms=uris)
    except Exception:
        _logger.warning("[TurnOrigin] read failed", exc_info=True)
        return {}
    out: dict[str, dict] = {}
    for r in rows or []:
        get = r.get
        out[str(get("m"))] = {
            "app": get("app"), "conversation_id": get("conversation_id"), "title": get("title"),
            "occurred_at": get("occurred_at"), "created_at": get("created_at"),
            "volatility": get("volatility"),
        }
    return out


async def write_volatility(gw: Any, message_id: str, text: str | None) -> str | None:
    """Classify one user turn and store its class. Returns the class (None: nothing written)."""
    from campy.brain.temporal_lobe.observations.volatility import classify_volatility

    cls = classify_volatility(text)
    if cls is not None:
        await gw.run("capture.set_message_volatility", message_id=message_id, volatility=cls)
    return cls


async def backfill_volatility(db: Any, *, limit: int | None = None) -> dict[str, int]:
    """One pass over a store written without #603: every live user turn with no
    class gets one, by the same rule as capture. Idempotent. WRITES: run it at
    ingest or on a copy of a store, never in the read path of `ask`."""
    from campy.brain.hippocampus.graph.gateway import get_gateway

    gw = get_gateway(db)
    stats = {"turns": 0, "classified": 0}
    for row in await gw.run("turn_origin.user_turns_without_volatility"):
        if limit is not None and stats["turns"] >= limit:
            break
        stats["turns"] += 1
        if await write_volatility(gw, str(row.get("message_id")), row.get("text_raw")):
            stats["classified"] += 1
    return stats
