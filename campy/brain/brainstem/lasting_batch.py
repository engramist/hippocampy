"""B587 v2: read waiting project turns for lasting facts while the machine is idle.

The model needs about 18 GB, so it is loaded for a batch and always unloaded after it. The graph is the queue: a turn
waits until it carries `lasting_read_by`. Nothing is kept here between runs.

Before the model is loaded, and again before every turn, `reason_to_wait` must find nothing in the way: someone at the
machine, a new turn, a blocked hour, another model in Ollama, or too little free memory.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from campy.brain.hippocampus.graph.gateway import get_gateway
from campy.brain.thalamus import answer_checker as ollama

_logger = logging.getLogger(__name__)

CHECK_SECONDS = 60
CALL_TIMEOUT_SECONDS = 180
_running = False


def is_running() -> bool:
    """True while a batch holds the model: the sweep then leaves its own model alone."""
    return _running


def settings(config: dict | None) -> dict:
    return (config or {}).get("observations") or {}


def enabled(config: dict | None) -> bool:
    return bool(settings(config).get("lasting_facts_batch", False))


def in_blocked_hours(spec: str, hour: int) -> bool:
    """`"23-7"` blocks 23:00 up to 07:00. An unreadable value blocks every hour: a typo must not start the model."""
    if not (spec or "").strip():
        return False
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", spec)
    if not m or int(m[1]) > 24 or int(m[2]) > 24:
        _logger.warning("[LastingFacts] batch_blocked_hours %r is not like '23-7'; not running", spec)
        return True
    start, end = int(m[1]) % 24, int(m[2]) % 24
    return start <= hour < end if start < end else hour >= start or hour < end


def input_idle_seconds() -> float | None:
    """Seconds since the last key or mouse event on a Mac; None where that is not known."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4", "-r"], capture_output=True, text=True,
                             timeout=10).stdout
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return int(m[1]) / 1e9 if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def free_gb() -> float:
    import psutil

    return psutil.virtual_memory().available / 2**30


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def reason_to_wait(gw: Any, config: dict, *, loaded: bool = False) -> str | None:
    """Why the batch must not run now, or None. `loaded` = our model is already in memory."""
    cfg = settings(config)
    if in_blocked_hours(str(cfg.get("batch_blocked_hours") or ""), datetime.now().hour):
        return "blocked_hours"
    need = 60 * float(cfg.get("batch_idle_minutes", 10))
    away = await asyncio.to_thread(input_idle_seconds)
    if away is not None and away < need:
        return "in_use"
    rows = await gw.run("session_subjects.last_user_turn")
    last = _as_utc(rows[0].get("at")) if rows else None
    if last and (datetime.now(timezone.utc) - last).total_seconds() < need:
        return "in_use"
    model = ollama._tagged(str(cfg.get("lasting_facts_model") or ""))
    try:
        there = await asyncio.to_thread(ollama._loaded_models, ollama._ollama_host(_local(config)), 5.0)
    except Exception:
        return "no_ollama"
    if any(ollama._tagged(m) != model for m in there if m):
        return "other_model_loaded"
    if not loaded:
        if there:
            return "other_model_loaded"       # the same model, but someone else's run
        if await asyncio.to_thread(free_gb) < float(cfg.get("batch_min_free_gb", 20)):
            return "low_memory"
    return None


def _local(config: dict) -> dict:
    """The config with [llm] pointing at the local Ollama and the batch's model: chats are never sent elsewhere."""
    cfg = copy.deepcopy(config)
    llm = cfg.setdefault("llm", {})
    if str(llm.get("provider", "ollama")).lower() != "ollama":
        llm["base_url"] = "http://localhost:11434/v1"
    llm.update(provider="ollama", model=str(settings(config).get("lasting_facts_model") or "gemma4:26b"),
               timeout_seconds=CALL_TIMEOUT_SECONDS)
    return cfg


async def run_batch(db: Any, config: dict, *, llm: Any = None) -> dict:
    """Read the waiting turns, oldest first, until none is left or something gets in the way."""
    global _running
    from campy.brain.temporal_lobe.observations import lasting

    gw = get_gateway(db)
    cfg = settings(config)
    if not enabled(config) or _running:
        return {"stopped": "off" if not enabled(config) else "already_running"}
    since = datetime.now(timezone.utc) - timedelta(days=float(cfg.get("batch_max_age_days", 7)))
    waiting = await gw.run("session_subjects.lasting_waiting", since=since,
                           limit=int(cfg.get("batch_max_messages", 60)))
    if not waiting:
        return {"stopped": "nothing_waiting"}
    why = await reason_to_wait(gw, config)
    if why:
        return {"stopped": why, "waiting": len(waiting)}

    local = _local(config)
    if llm is None:
        from campy.brain.llm.provider import create_llm_client

        llm = create_llm_client(local)
    if llm is None:
        return {"stopped": "no_ollama", "waiting": len(waiting)}
    embedding_model = (config.get("embeddings") or {}).get("model") or "sentence-transformers/all-MiniLM-L6-v2"
    counts: Counter = Counter()
    stopped = "done"
    _running = True
    try:
        for n, row in enumerate(waiting):
            if n and (why := await reason_to_wait(gw, config, loaded=True)):
                stopped = why
                break
            mid = row["message_id"]
            by = lasting.RULE_VERSION
            try:
                counts += await lasting.read_turn(db, llm, mid, config, embedding_model=embedding_model)
            except lasting.ModelUnavailable:
                _logger.warning("[LastingFacts] model did not answer; the turn stays waiting", exc_info=True)
                stopped = "model_failed"
                break
            except Exception:                 # one bad turn must not hold up the ones behind it
                _logger.exception("[LastingFacts] turn %s failed", str(mid)[:8])
                counts["failed"] += 1
                by += ":failed"
            await gw.run("session_subjects.mark_lasting_read", mid=mid, by=by)
            counts["turns"] += 1
    finally:
        try:
            await asyncio.shield(asyncio.to_thread(ollama.unload_model, local, local["llm"]["model"]))
        except Exception:
            _logger.warning("[LastingFacts] could not unload the model", exc_info=True)
        _running = False
    return {"stopped": stopped, **counts}
