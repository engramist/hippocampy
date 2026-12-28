"""Pillar 3 integration tests: local Ollama Handoff Bus worker (zero GPU / zero paid API).

Verifies:
1. `set_profile(runtime="ollama")` + `OllamaAdapter.command()` + `parse_session_id()`.
2. Loopback-only Ollama URL security invariant (rejects non-loopback OLLAMA_HOST).
3. Lease-token redaction before sending brief to local Ollama + `communication_only`
   follow-up stripping.
4. End-to-end 2-agent local Ollama team relay (`agent:Local-Planner` -> `agent:Local-Reviewer`)
   over a real Oxigraph `HandoffBus`, mock loopback Ollama HTTP server, and mock Unix socket
   wired to `HandoffBus.complete_handoff` — zero paid API calls!
"""

from __future__ import annotations

import asyncio
import http.server
import json
import socketserver
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from campy.brain.brainstem.handoff_dispatcher import DispatcherConfig, OllamaAdapter, default_adapters
from campy.brain.brainstem.ollama_handoff_worker import (
    extract_handoff_credentials,
    main as worker_main,
    parse_model_reply,
    validate_loopback_url,
)
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_brief import build_dispatch_brief
from campy.brain.thalamus.handoff_bus import HandoffBus


def test_ollama_adapter_registered_and_builds_command():
    cfg = DispatcherConfig()
    adapters = default_adapters(cfg)
    assert "ollama" in adapters
    adapter = adapters["ollama"]
    assert isinstance(adapter, OllamaAdapter)

    cmd = adapter.command(
        {"default_model": "gemma4:e4b", "permission_mode": "communication_only"},
        session_id="ollama-sess-1",
        prompt=None,
    )
    assert "-m" in cmd and "campy.brain.brainstem.ollama_handoff_worker" in cmd
    assert "--model" in cmd and "gemma4:e4b" in cmd
    assert "--permission-mode" in cmd and "communication_only" in cmd
    assert "--session-id" in cmd and "ollama-sess-1" in cmd
    assert adapter.parse_session_id('{"session_id":"ollama-sess-1","outcome":"done"}\n') == "ollama-sess-1"


def test_ollama_worker_rejects_non_loopback_url():
    assert validate_loopback_url("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    assert validate_loopback_url("http://localhost:11434") == "http://localhost:11434"
    with pytest.raises(ValueError, match="non-loopback"):
        validate_loopback_url("http://10.0.0.5:11434")
    with pytest.raises(ValueError, match="non-loopback"):
        validate_loopback_url("https://api.example.com")


def test_lease_token_redacted_and_communication_only_strips_followup():
    brief = "Handoff hof_01ABC123\nlease_token: secret_token_1234567890abcdef\nDo the work."
    hid, token, sanitized = extract_handoff_credentials(brief)
    assert hid == "hof_01ABC123"
    assert token == "secret_token_1234567890abcdef"
    assert "secret_token_1234567890abcdef" not in sanitized

    raw_json = json.dumps({
        "outcome": "done",
        "summary": "Reviewed cleanly.",
        "next_agent": "agent:UnauthorizedPeer",
        "next_expected_action": "Should be stripped",
    })
    parsed_comm = parse_model_reply(raw_json, permission_mode="communication_only")
    assert parsed_comm == {"outcome": "done", "summary": "Reviewed cleanly."}

    parsed_ro = parse_model_reply(raw_json, permission_mode="read-only")
    assert parsed_ro["next_agent"] == "agent:UnauthorizedPeer"
    assert parsed_ro["next_expected_action"] == "Should be stripped"


class _MockOllamaServer:
    """Loopback HTTP mock for Ollama /api/chat that records prompts and serves queued replies."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.prompts.append(body["messages"][-1]["content"])
                reply = outer.replies.pop(0) if outer.replies else '{"outcome":"done","summary":"ok"}'
                resp = json.dumps({"message": {"role": "assistant", "content": reply}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, fmt, *args):
                pass

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.mark.asyncio
async def test_pillar3_two_agent_local_ollama_team_relay(tmp_path: Path, monkeypatch):
    """End-to-end 2-agent local Ollama relay: Local-Planner (e4b) -> Local-Reviewer (8b)
    over a real Oxigraph HandoffBus with zero paid API calls."""
    db = OxigraphClient(str(tmp_path / "graph"))
    repo = tmp_path / "repo"
    repo.mkdir()
    db.write_node("MainQuest", {"quest_id": "mq_p3", "git_repo_root": str(repo.resolve())})
    bus = HandoffBus(db, clock=lambda: datetime.now(UTC).replace(microsecond=0))
    db.write_node("Plan", {
        "plan_id": "pln_ollama_team",
        "goal": "Test local Ollama team relay",
        "status": "active",
        "source": "handoff_board",
        "created_at": bus.clock(),
    })

    await bus.set_profile(
        agent_id="agent:Local-Planner",
        runtime="ollama",
        cwd=str(repo),
        permission_mode="read-only",
        default_model="gemma4:e4b",
    )
    await bus.set_profile(
        agent_id="agent:Local-Reviewer",
        runtime="ollama",
        cwd=str(repo),
        permission_mode="communication_only",
        default_model="llama3.1:8b",
    )

    # Start a local Unix socket server delegating `complete_handoff` straight to `bus`
    # (short /tmp dir avoids macOS 104-byte AF_UNIX sun_path limit)
    import shutil
    import tempfile

    sock_dir = tempfile.mkdtemp(prefix="p3_", dir="/tmp")
    sock_path = str(Path(sock_dir) / "b.sock")

    async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        line = await reader.readline()
        req = json.loads(line.decode("utf-8"))
        assert req["method"] == "complete_handoff"
        res = await bus.complete_handoff(req["params"], completion_source="mcp")
        writer.write((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\n").encode("utf-8"))
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(_handle_client, path=sock_path)

    replies = [
        json.dumps({
            "outcome": "done",
            "summary": "Planner drafted SPARQL count strategy for multi-session.",
            "next_agent": "agent:Local-Reviewer",
            "next_expected_action": "Verify count deduplication invariant.",
        }),
        json.dumps({
            "outcome": "done",
            "summary": "Reviewer verified COUNT(DISTINCT ?item_key) invariant.",
            "next_agent": "agent:Local-Planner",  # MUST be stripped by communication_only
        }),
    ]

    try:
        with _MockOllamaServer(replies) as mock_ollama:
            base_url = f"http://127.0.0.1:{mock_ollama.port}"

            # 1. Seed initial card to Local-Planner
            ho1 = await bus.handoff_to({
                "from_agent": "human:board",
                "to_agent": "agent:Local-Planner",
                "plan_id": "pln_ollama_team",
                "summary": "Draft multi-session SPARQL count plan",
                "expected_action": "Propose plan and hand to Local-Reviewer",
            }, _origin_kind="human_board")
            claim1 = await bus.claim(ho1["handoff_id"], runtime="ollama", session_id=None)
            assert claim1 is not None
            brief1 = await build_dispatch_brief(bus, ho1["handoff_id"], lease_token=claim1.lease_token)

            # Run worker #1 in a thread so the asyncio Unix socket server services it concurrently
            import io

            def _run_worker(brief_text: str, model: str, mode: str) -> tuple[int, str]:
                old_in, old_out = sys.stdin, sys.stdout
                buf_out = io.StringIO()
                sys.stdin = io.StringIO(brief_text)
                sys.stdout = buf_out
                try:
                    rc = worker_main([
                        "--model", model,
                        "--permission-mode", mode,
                        "--ollama-url", base_url,
                        "--socket-path", sock_path,
                    ])
                    return rc, buf_out.getvalue()
                finally:
                    sys.stdin, sys.stdout = old_in, old_out

            rc1, out1 = await asyncio.to_thread(_run_worker, brief1, "gemma4:e4b", "read-only")
            assert rc1 == 0
            meta1 = json.loads(out1.strip())
            assert meta1["status"] == "COMPLETED"
            assert meta1["follow_up_handoff_id"] is not None
            # Lease token must NEVER reach the local Ollama prompt
            assert claim1.lease_token not in mock_ollama.prompts[0]

            # 2. Local-Reviewer picks up the follow-up card minted by Local-Planner
            fu_id = meta1["follow_up_handoff_id"]
            claim2 = await bus.claim(fu_id, runtime="ollama", session_id=None)
            assert claim2 is not None
            brief2 = await build_dispatch_brief(bus, fu_id, lease_token=claim2.lease_token)

            rc2, out2 = await asyncio.to_thread(_run_worker, brief2, "llama3.1:8b", "communication_only")
            assert rc2 == 0
            meta2 = json.loads(out2.strip())
            assert meta2["status"] == "COMPLETED"
            # communication_only MUST have stripped next_agent -> no 3rd card minted!
            assert meta2["follow_up_handoff_id"] is None

            ho1_final = await bus.get_handoff(ho1["handoff_id"])
            ho2_final = await bus.get_handoff(fu_id)
            assert ho1_final["status"] == "COMPLETED"
            assert ho2_final["status"] == "COMPLETED"
            assert "COUNT(DISTINCT ?item_key)" in ho2_final["response_summary"]
    finally:
        server.close()
        await server.wait_closed()
        shutil.rmtree(sock_dir, ignore_errors=True)
