"""
campy/brain/brainstem/ollama_handoff_worker.py -- Pillar 3 local Ollama Handoff Bus worker.

Invoked as a child process by `HandoffDispatcher` via `OllamaAdapter`:
    python -m campy.brain.brainstem.ollama_handoff_worker --model gemma4:e4b --permission-mode communication_only

Security & reliability invariants:
- Loopback-only Ollama HTTP (`127.0.0.1`, `localhost`, `[::1]`) — refuses any remote OLLAMA_HOST.
- Zero shell, file, or MCP tools exposed to the local model (text-only synthesis).
- Strips `lease_token` from the prompt before sending it to the local model, then submits
  `complete_handoff` directly to the local Campy daemon over its Unix domain socket.
- Enforces `communication_only` by stripping `next_agent` / `next_expected_action`.
- Emits a single JSON summary line with `session_id` on stdout for `OllamaAdapter.parse_session_id`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "gemma4:e4b"
VALID_OUTCOMES = frozenset({"done", "blocked", "changes_requested", "approved"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_HANDOFF_ID_RE = re.compile(r"\b(hof_[0-9A-Za-z]+)\b")
_LEASE_TOKEN_RE = re.compile(r"lease_token[`'\"]?\s*[:=]\s*[`'\"]?([A-Za-z0-9_\-]{16,})[`'\"]?")

_SYSTEM_PROMPT = (
    "You are a local Ollama worker on the HippoCampy Handoff Bus. "
    "Respond ONLY with a single JSON object (no markdown fences) containing:\n"
    '{"outcome": "done" | "blocked" | "changes_requested" | "approved", '
    '"summary": "<concise grounded answer>", '
    '"next_agent": null | "agent:<name>", '
    '"next_expected_action": null | "<action>"}\n'
    "Use only facts in the provided brief. If information is missing, say so plainly."
)


def validate_loopback_url(url: str) -> str:
    """Enforce local-only Ollama endpoint (127.0.0.1 / localhost / ::1)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported Ollama URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback Ollama host: {host!r} (local-only policy)")
    return url.rstrip("/")


def extract_handoff_credentials(brief: str, *, env_handoff_id: str | None = None) -> tuple[str, str, str]:
    """Return (handoff_id, lease_token, sanitized_brief_without_lease_token)."""
    hid = (env_handoff_id or "").strip()
    if not hid:
        m = _HANDOFF_ID_RE.search(brief)
        hid = m.group(1) if m else ""
    tm = _LEASE_TOKEN_RE.search(brief)
    token = tm.group(1) if tm else ""
    sanitized = _LEASE_TOKEN_RE.sub("lease_token=<redacted>", brief) if token else brief
    return hid, token, sanitized


def parse_model_reply(raw_text: str, *, permission_mode: str = "") -> dict[str, Any]:
    """Parse structured JSON reply from local Ollama, falling back safely to plain text."""
    text = (raw_text or "").strip()
    # Strip optional markdown code fences if a small model adds them
    fenced = re.search(r"```(?:json)?\s*\r?\n(.*?)\r?\n```", text, re.S | re.I)
    candidate = fenced.group(1).strip() if fenced else text
    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            parsed = obj
    except json.JSONDecodeError:
        parsed = None

    if parsed is not None:
        outcome = str(parsed.get("outcome") or "done").strip().lower()
        if outcome not in VALID_OUTCOMES:
            outcome = "done"
        summary = str(parsed.get("summary") or "").strip() or text[:1500]
        next_agent = str(parsed.get("next_agent") or "").strip() or None
        next_action = str(parsed.get("next_expected_action") or "").strip() or None
    else:
        outcome = "done"
        summary = text[:1500] or "Completed by local Ollama worker."
        next_agent = None
        next_action = None

    if permission_mode.strip() == "communication_only":
        next_agent = None
        next_action = None

    out: dict[str, Any] = {"outcome": outcome, "summary": summary}
    if next_agent:
        out["next_agent"] = next_agent
        if next_action:
            out["next_expected_action"] = next_action
    return out


def call_ollama_chat(
    *,
    base_url: str,
    model: str,
    prompt: str,
    timeout_seconds: float = 180.0,
) -> str:
    """Call local Ollama `/api/chat` with stream=False and return assistant message content."""
    clean_url = validate_loopback_url(base_url)
    payload = json.dumps({
        "model": model,
        "stream": False,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{clean_url}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    msg = data.get("message") or {}
    return str(msg.get("content") or data.get("response") or "").strip()


def complete_via_socket(socket_path: str, params: dict[str, Any], *, timeout_seconds: float = 30.0) -> dict[str, Any]:
    """Send JSON-RPC 2.0 `complete_handoff` to the local Campy daemon Unix socket."""
    request_payload = json.dumps({
        "jsonrpc": "2.0",
        "id": f"ollama-{uuid.uuid4().hex[:8]}",
        "method": "complete_handoff",
        "params": params,
    }).encode("utf-8") + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_seconds)
        sock.connect(socket_path)
        sock.sendall(request_payload)
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError("Empty response from Campy brain socket")
    resp = json.loads(raw.splitlines()[0])
    if "error" in resp and resp["error"]:
        raise RuntimeError(f"complete_handoff RPC error: {resp['error']}")
    result = resp.get("result")
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(f"complete_handoff bus error: {result['error']}")
    return result if isinstance(result, dict) else {"status": "COMPLETED"}


def _default_socket_path() -> str:
    explicit = os.environ.get("CAMPY_BRAIN_SOCK")
    if explicit:
        return explicit
    home = os.environ.get("CAMPY_HOME")
    base = Path(home).expanduser() if home else (Path.home() / ".campy")
    return str(base / "brain.sock")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local Ollama Handoff Bus worker")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--permission-mode", default="communication_only")
    ap.add_argument("--session-id", default=None)
    ap.add_argument("--ollama-url", default=os.environ.get("OLLAMA_HOST") or DEFAULT_OLLAMA_URL)
    ap.add_argument("--socket-path", default=_default_socket_path())
    ap.add_argument("--timeout", type=float, default=180.0)
    args = ap.parse_args(argv)

    brief = sys.stdin.read()
    hid, token, sanitized_brief = extract_handoff_credentials(
        brief, env_handoff_id=os.environ.get("CAMPY_HANDOFF_ID")
    )
    if not hid or not token:
        sys.stderr.write("Missing handoff_id or lease_token in dispatch brief\n")
        return 2

    try:
        raw_reply = call_ollama_chat(
            base_url=args.ollama_url,
            model=args.model,
            prompt=sanitized_brief,
            timeout_seconds=args.timeout,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        sys.stderr.write(f"connection error calling local Ollama: {exc}\n")
        return 1
    except ValueError as exc:
        sys.stderr.write(f"permission denied: {exc}\n")
        return 2

    parsed = parse_model_reply(raw_reply, permission_mode=args.permission_mode)
    complete_params = {"handoff_id": hid, "lease_token": token, **parsed}
    try:
        bus_result = complete_via_socket(args.socket_path, complete_params)
    except Exception as exc:
        sys.stderr.write(f"failed to complete_handoff over socket: {exc}\n")
        return 1

    session_id = (args.session_id or "").strip() or f"ollama-{uuid.uuid4().hex[:12]}"
    sys.stdout.write(json.dumps({
        "session_id": session_id,
        "model": args.model,
        "outcome": parsed["outcome"],
        "handoff_id": hid,
        "status": bus_result.get("status", "COMPLETED"),
        "follow_up_handoff_id": bus_result.get("follow_up_handoff_id"),
    }) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
