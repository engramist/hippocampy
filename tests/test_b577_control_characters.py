"""B577: the "Invalid control character at: line 1 column 37 (char 36)" soft failures of `current_truth`.

They came from this suite, not from live recall: `tests/test_fail_open.py` has a stub daemon answer with cut-off JSON,
and before B589 the resulting soft failure was written to the developer's real `~/.campy/activity.log`.

1. That reply gives exactly the error on the card, and it is logged inside the test home.
2. A stored control character survives the live path (real store, real dispatchers, real client) on both transports."""
from __future__ import annotations

import asyncio
import io
import json
import os
import pwd
import urllib.request
from pathlib import Path

import httpx
import pytest

from campy import brain_transport as bt
from campy.brain.brainstem.activity_log import activity_log_path
from campy.brain.hippocampus.graph import embeddings
from campy.brain.hippocampus.graph.gateway import GraphGateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.hippocampus.graph.queries import REGISTRY
from tests.test_auth_context import _make_daemon
from tests.test_fail_open import (  # noqa: F401 - fixtures used by name
    _REFUSED_HTTP_URL,
    _clean_brain_env,
    short_sock_path,
    unix_stub_server,
)

CARD_ERROR = "JSONDecodeError: Invalid control character at: line 1 column 37 (char 36)"
DIM = 384
# every C0 control character, DEL, and the line separators some readers split on
STORED = "zebrafish " + "".join(map(chr, range(0x20))) + "\x7f\x85\u2028\u2029 end"


async def test_the_card_error_is_the_suites_cut_off_reply_and_stays_in_the_test_home(short_sock_path, monkeypatch):  # noqa: F811
    sock = short_sock_path("b577")
    monkeypatch.setenv("CAMPY_BRAIN_SOCKET", str(sock))
    monkeypatch.setenv("CAMPY_BRAIN_URL", _REFUSED_HTTP_URL)
    log = activity_log_path()
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    assert not log.resolve().is_relative_to(real_home / ".campy")
    before = len(log.read_text().splitlines()) if log.exists() else 0

    # the same bytes as test_fail_open.py::test_malformed_json_returns_default
    with unix_stub_server(sock, response=b'{"jsonrpc": "2.0", "id": "1", "resul\n'):
        assert await bt.call_brain_soft("current_truth", {}, timeout=1.0, default="default") == "default"

    events = [json.loads(line) for line in log.read_text().splitlines()[before:]]
    assert [(e["event"], e["method"], e["details"]["error"]) for e in events] == [
        ("soft_failure", "current_truth", CARD_ERROR)]


@pytest.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setattr(embeddings, "embed", lambda text, model_name=None: [0.5] * DIM)
    db = OxigraphClient(tmp_path / "b577.db")
    await GraphGateway(db, REGISTRY).run(
        "capture.create_message", message_id="m1", text_raw=STORED, embedding=[0.5] * DIM, embedding_model="m",
        embedding_dim=DIM, role="user", byte_end=len(STORED.encode()), created_at="2027-01-01T00:00:00+00:00")
    yield db
    db.close()


def _recalled(reply: dict) -> bool:
    """The stored text is somewhere in the decoded reply, unchanged."""
    def strings(x):
        if isinstance(x, str):
            yield x
        elif isinstance(x, dict):
            for v in x.values():
                yield from strings(v)
        elif isinstance(x, list):
            for v in x:
                yield from strings(v)
    return any(STORED in s for s in strings(reply["results"]))


PARAMS = {"query": "zebrafish", "scope": "global", "limit": 5}


async def test_stored_control_characters_survive_the_socket_transport(store, short_sock_path, monkeypatch):  # noqa: F811
    daemon = _make_daemon()
    daemon.db = store
    sock = short_sock_path("b577-live")
    monkeypatch.setenv("CAMPY_BRAIN_SOCKET", str(sock))
    server = await asyncio.start_unix_server(daemon._handle_connection, path=str(sock))
    async with server:
        reply = await bt.call_brain("current_truth", PARAMS, timeout=10.0)
    assert _recalled(reply), reply


async def test_stored_control_characters_survive_the_http_transport(store, tmp_path, monkeypatch):
    from web.server import create_app

    app = create_app(store, {"activity": {"log_path": str(tmp_path / "activity.log")}})
    sent = {}

    def capture_request(req, timeout):
        sent["body"] = req.data
        return io.BytesIO(sent.get("reply", b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", capture_request)
    bt._call_http_sync("http://testserver/mcp", "current_truth", PARAMS, 10.0)  # the client's own request bytes
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post("/mcp", content=sent["body"], headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    sent["reply"] = r.content
    reply = bt._call_http_sync("http://testserver/mcp", "current_truth", PARAMS, 10.0)  # its own decoding of the reply
    assert _recalled(reply), reply
