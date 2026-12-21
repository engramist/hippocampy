"""Phase 2 Cross-Machine Handoffs — GitHubHybridTransport Local Mock Tests.

Tests the full GitHub REST API client (github.com + GitHub Enterprise URLs, Contents API
409 optimistic-locking retries, Issues + fenced canonical JSON blocks, ETag 304 caching,
Link header pagination, rate-limit/auth/404 handling, max_payload_bytes enforcement, and
end-to-end two-daemon RemoteHandoffCoordinator round-trip) using httpx.MockTransport.

Zero external network calls, zero real GitHub repositories, zero real credentials.
"""
from __future__ import annotations

import base64
import json
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from campy.brain.brainstem.handoff_crypto import Ed25519KeyPair
from campy.brain.brainstem.handoff_github_transport import (
    GitHubHybridTransport,
    GitHubTransportError,
    api_base_url,
    resolve_github_token,
)
from campy.brain.brainstem.handoff_transport import TransportConfig
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_remote import RemoteHandoffCoordinator


class _MockGitHubServer:
    """In-process GitHub REST API v3 simulator for deterministic Phase 2 testing."""

    def __init__(self, repo: str = "owner/campy-handoffs") -> None:
        self.repo = repo
        self.files: dict[str, dict[str, str]] = {}        # path -> {"content_b64": ..., "sha": ...}
        self.issues: list[dict[str, Any]] = []
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.seq = 0
        self.force_409_once = False
        self.force_403_rate_limit = False
        self.force_404_repo = False
        self.force_503_on_page2_once = False
        self.page_size = 100
        self.requests: list[tuple[str, str]] = []
        self.pages_requested: list[int] = []

    def _etag(self, tag: str) -> str:
        return f'W/"{tag}-{self.seq}"'

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/v3"):
            path = path[len("/api/v3"):]
        self.requests.append((request.method, path))
        hdrs = {"X-RateLimit-Remaining": "4999"}

        if request.headers.get("Authorization") != "Bearer test-token":
            return httpx.Response(401, json={"message": "Bad credentials"}, headers=hdrs)

        if self.force_403_rate_limit:
            return httpx.Response(
                403,
                json={"message": "API rate limit exceeded"},
                headers={"X-RateLimit-Remaining": "0", "Retry-After": "42"},
            )

        prefix = f"/repos/{self.repo}"
        if path == prefix and request.method == "GET":
            if self.force_404_repo:
                return httpx.Response(404, json={"message": "Not Found"}, headers=hdrs)
            return httpx.Response(200, json={"full_name": self.repo, "private": True}, headers=hdrs)

        # Contents API
        contents_prefix = f"{prefix}/contents/"
        if path.startswith(contents_prefix):
            rel = path[len(contents_prefix):]
            if request.method == "GET":
                if rel in self.files:
                    f = self.files[rel]
                    return httpx.Response(200, json={"path": rel, "sha": f["sha"], "content": f["content_b64"]}, headers=hdrs)
                # Directory listing
                entries = [
                    {"name": k.split("/")[-1], "path": k, "sha": v["sha"]}
                    for k, v in self.files.items()
                    if k.startswith(rel.rstrip("/") + "/")
                ]
                if not entries:
                    return httpx.Response(404, json={"message": "Not Found"}, headers=hdrs)
                return httpx.Response(200, json=entries, headers=hdrs)
            if request.method == "PUT":
                if self.force_409_once:
                    self.force_409_once = False
                    return httpx.Response(409, json={"message": "sha mismatch"}, headers=hdrs)
                body = json.loads(request.content.decode("utf-8"))
                existing = self.files.get(rel)
                if existing and body.get("sha") != existing["sha"]:
                    return httpx.Response(409, json={"message": "sha mismatch"}, headers=hdrs)
                self.seq += 1
                new_sha = f"sha{self.seq:06d}"
                self.files[rel] = {"content_b64": body["content"], "sha": new_sha}
                return httpx.Response(
                    200 if existing else 201,
                    json={"content": {"sha": new_sha}, "commit": {"sha": f"commit{self.seq:06d}"}},
                    headers=hdrs,
                )

        # Issues API
        if path == f"{prefix}/issues":
            if request.method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                self.seq += 1
                num = len(self.issues) + 1
                issue = {
                    "number": num,
                    "title": body["title"],
                    "body": body["body"],
                    "labels": [{"name": l} for l in body.get("labels", [])],
                    "state": "open",
                }
                self.issues.append(issue)
                self.comments[num] = []
                return httpx.Response(201, json=issue, headers=hdrs)
            if request.method == "GET":
                q = dict(urllib.parse.parse_qsl(request.url.query.decode("utf-8")))
                req_labels = {l.strip() for l in q.get("labels", "").split(",") if l.strip()}
                page = int(q.get("page", "1"))
                matched = [
                    i for i in self.issues
                    if req_labels <= {l["name"] for l in i["labels"]}
                ]
                start = (page - 1) * self.page_size
                chunk = matched[start:start + self.page_size]
                has_next = start + self.page_size < len(matched)
                page_sig = ",".join(str(i["number"]) for i in chunk)
                etag = f'W/"issues-{",".join(sorted(req_labels))}-p{page}-{page_sig}-n{int(has_next)}"'
                if request.headers.get("If-None-Match") == etag:
                    return httpx.Response(304, headers={**hdrs, "ETag": etag})
                resp_hdrs = {**hdrs, "ETag": etag}
                if has_next:
                    next_url = str(request.url.copy_set_param("page", str(page + 1)))
                    resp_hdrs["Link"] = f'<{next_url}>; rel="next"'
                return httpx.Response(200, json=chunk, headers=resp_hdrs)

        # Issue comments API
        if path.startswith(f"{prefix}/issues/") and path.endswith("/comments"):
            num = int(path.split("/")[-2])
            if num not in self.comments:
                return httpx.Response(404, json={"message": "Not Found"}, headers=hdrs)
            if request.method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                self.seq += 1
                c = {"id": self.seq, "body": body["body"]}
                self.comments[num].append(c)
                return httpx.Response(201, json=c, headers=hdrs)
            if request.method == "GET":
                q = dict(urllib.parse.parse_qsl(request.url.query.decode("utf-8")))
                page = int(q.get("page", "1"))
                self.pages_requested.append(page)
                if page == 2 and self.force_503_on_page2_once:
                    self.force_503_on_page2_once = False
                    return httpx.Response(503, json={"message": "Service Unavailable"}, headers=hdrs)
                all_c = self.comments[num]
                start = (page - 1) * self.page_size
                chunk = all_c[start:start + self.page_size]
                has_next = start + self.page_size < len(all_c)
                # Per-page ETag hashes that page's comments + Link presence (matches real GitHub:
                # adding a comment on page 2 does NOT change page 1's ETag once page 2 exists).
                page_sig = ",".join(str(c["id"]) for c in chunk)
                etag = f'W/"comments-{num}-p{page}-{page_sig}-n{int(has_next)}"'
                if request.headers.get("If-None-Match") == etag:
                    return httpx.Response(304, headers={**hdrs, "ETag": etag})
                resp_hdrs = {**hdrs, "ETag": etag}
                if has_next:
                    next_url = str(request.url.copy_set_param("page", str(page + 1)))
                    resp_hdrs["Link"] = f'<{next_url}>; rel="next"'
                return httpx.Response(200, json=chunk, headers=resp_hdrs)

        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"}, headers=hdrs)


def test_api_base_url_and_token_resolution(monkeypatch):
    assert api_base_url("github.com") == "https://api.github.com"
    assert api_base_url("ghe.corp.example.com") == "https://ghe.corp.example.com/api/v3"

    monkeypatch.setenv("CAMPY_TEST_GH_TOKEN", "tok-from-env")
    assert resolve_github_token("env:CAMPY_TEST_GH_TOKEN") == "tok-from-env"
    with pytest.raises(GitHubTransportError) as exc:
        resolve_github_token("env:DOES_NOT_EXIST_CAMPY")
    assert exc.value.code == "missing_env_token"


@pytest.mark.asyncio
async def test_github_transport_409_retry_etag_pagination_payload_cap_and_errors():
    server = _MockGitHubServer("owner/campy-handoffs")
    cfg = TransportConfig(
        name="gh-ghe",
        host="ghe.corp.example.com",
        repo="owner/campy-handoffs",
        auth_ref="env:UNUSED",
        max_payload_bytes=2048,
    )
    gh = GitHubHybridTransport(
        cfg,
        token_provider=lambda: "test-token",
        http_transport=httpx.MockTransport(server.handler),
    )

    # 1. Health check works on GHE host
    h = await gh.health_check()
    assert h["ok"] is True and h["private"] is True and h["host"] == "ghe.corp.example.com"

    # 2. Directory publish retries cleanly on HTTP 409 conflict
    server.force_409_once = True
    ref = await gh.publish_directory("work-mac", {"installation_id": "work-mac", "agents": []})
    assert ref.startswith("directory/work-mac.json@")
    dirs = await gh.fetch_directories()
    assert len(dirs) == 1 and dirs[0]["installation_id"] == "work-mac"

    # 3. Payload cap enforced before hitting network
    with pytest.raises(GitHubTransportError) as big:
        await gh.publish_envelope({
            "message_id": "msg_big",
            "to_installation": "personal-mac",
            "summary": "x" * 3000,
        })
    assert big.value.code == "payload_too_large"

    # 4. Pagination + ETag 304 conditional polling
    server.page_size = 1
    ref1 = await gh.publish_envelope({"message_id": "msg_1", "to_installation": "personal-mac", "summary": "one"})
    ref2 = await gh.publish_envelope({"message_id": "msg_2", "to_installation": "personal-mac", "summary": "two"})
    assert ref1 == "issue#1" and ref2 == "issue#2"
    envs, etag = await gh.poll_envelopes("personal-mac")
    assert [e["envelope"]["message_id"] for e in envs] == ["msg_1", "msg_2"]
    assert etag is not None

    # Second poll with same ETag returns 304 Not Modified -> empty list
    envs_304, etag2 = await gh.poll_envelopes("personal-mac", since_cursor=etag)
    assert envs_304 == []
    assert etag2 == etag

    # 5. Rate-limit (403 + Retry-After) and repo-missing (404) surfaced cleanly
    server.force_403_rate_limit = True
    h_rl = await gh.health_check()
    assert h_rl["ok"] is False and h_rl["error_code"] == "rate_limited"
    assert gh.last_retry_after == 42.0

    server.force_403_rate_limit = False
    server.force_404_repo = True
    h_404 = await gh.health_check()
    assert h_404["ok"] is False and h_404["error_code"] == "not_found"


@pytest.mark.asyncio
async def test_two_daemons_full_round_trip_over_mock_github_hybrid_transport(tmp_path: Path):
    """End-to-end two-daemon round trip (directory -> trust -> publish -> crash recovery ->
    inbound import -> real recipient claim+complete -> authoritative signed ack) over GitHubHybridTransport."""
    server = _MockGitHubServer("owner/campy-handoffs")
    mock_http = httpx.MockTransport(server.handler)
    cfg = TransportConfig(name="gh-main", host="github.com", repo="owner/campy-handoffs", auth_ref="env:UNUSED")

    gh_work = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=mock_http)
    gh_pers = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=mock_http)

    now = [datetime(2026, 12, 21, 22, 0, 0, tzinfo=UTC)]
    def _clock():
        now[0] += timedelta(seconds=1)
        return now[0]

    work_db = OxigraphClient(str(tmp_path / "work_ox"))
    pers_db = OxigraphClient(str(tmp_path / "pers_ox"))
    work_repo = tmp_path / "work_repo"
    pers_repo = tmp_path / "pers_repo"
    work_repo.mkdir()
    pers_repo.mkdir()
    work_db.write_node("MainQuest", {"quest_id": "q-w", "name": "W", "git_repo_root": str(work_repo)})
    pers_db.write_node("MainQuest", {"quest_id": "q-p", "name": "P", "git_repo_root": str(pers_repo)})

    work = RemoteHandoffCoordinator(
        work_db, gh_work, local_installation_id="work-mac", display_name="Work Mac",
        key_pair=Ed25519KeyPair.generate(), clock=_clock,
    )
    pers = RemoteHandoffCoordinator(
        pers_db, gh_pers, local_installation_id="personal-mac", display_name="Personal Mac",
        key_pair=Ed25519KeyPair.generate(), clock=_clock,
    )

    await pers.bus.set_profile(
        agent_id="agent:Anti-Cord", runtime="antigravity", cwd=str(pers_repo),
        permission_mode="communication_only", remote_exposed=True,
    )

    # Directory sync + explicit trust
    await work.publish_local_directory([{"agent_id": "agent:GPTCORD", "runtime": "codex"}])
    await pers.publish_local_directory([{"agent_id": "agent:Anti-Cord", "runtime": "antigravity"}])
    await work.sync_directories()
    await pers.sync_directories()
    work.trust_installation("personal-mac", expected_fingerprint=pers.key_pair.fingerprint, outbound_policy="auto")
    pers.trust_installation("work-mac", expected_fingerprint=work.key_pair.fingerprint, outbound_policy="auto")

    # Queue + publish outbound handoff
    rec = await work.queue_outbound_handoff(
        handoff_id="hof_w1", plan_id="pln_gh1", from_agent="agent:GPTCORD",
        to_global_agent="personal-mac/agent:Anti-Cord", summary="GitHub transport smoke test",
    )
    mid = rec["message_id"]
    fl = await work.flush_outbound()
    assert fl["published"] == [mid]
    assert work.get_delivery(mid)["external_ref"] == "issue#1"

    # Destination imports + sends delivery_receipt
    in_res = await pers.poll_inbound()
    assert in_res["imported"] == [mid]
    await work.poll_outbound_events()
    assert work.get_delivery(mid)["delivery_state"] == "DELIVERED"

    # Non-authoritative human comment on the Issue is ignored cleanly
    server.comments[1].append({"id": 9999, "body": "Just a human note with no campy-event block"})

    # Real recipient execution + authoritative signed ack
    local_hid = pers.get_delivery(mid)["handoff_id"]
    claim = await pers.bus.claim(local_hid, runtime="antigravity", session_id="383a14eb-3994-40b4-8b43-607bfb8a0317")
    await pers.bus.complete_handoff({
        "handoff_id": local_hid,
        "lease_token": claim.lease_token,
        "outcome": "done",
        "summary": "Anti-Cord ACK via GitHubHybridTransport",
    })
    await pers.publish_agent_ack(
        message_id=mid,
        agent_id="agent:Anti-Cord",
        attempt_id=claim.attempt_id,
        session_id_out="383a14eb-3994-40b4-8b43-607bfb8a0317",
    )

    await work.poll_outbound_events()
    assert work.get_delivery(mid)["delivery_state"] == "ACKNOWLEDGED"


@pytest.mark.asyncio
async def test_github_pagination_etag_page2_update_and_503_recovery():
    """P0 (GPT review):
    1. Page 1 unchanged (304) while Page 2 receives a new ack -> ack MUST be retrieved.
    2. Page 2 temporarily returns HTTP 503 -> retry MUST NOT get stuck on Page 1 304.
    3. Fresh transport instance (restart recovery) retrieves all pages cleanly.
    """
    server = _MockGitHubServer("owner/campy-handoffs")
    server.page_size = 1
    cfg = TransportConfig(name="gh-pag", host="github.com", repo="owner/campy-handoffs", auth_ref="env:UNUSED")
    gh = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(server.handler))

    ref = await gh.publish_envelope({"message_id": "msg_p", "to_installation": "personal-mac", "summary": "pag test"})
    await gh.publish_event(ref, {"event_id": "evt_1", "event_type": "delivery_receipt", "message_id": "msg_p"})

    # Scenario 2: Page 2 fails with 503 on first poll -> ETag cache must NOT be committed!
    await gh.publish_event(ref, {"event_id": "evt_2", "event_type": "ack", "message_id": "msg_p"})
    server.force_503_on_page2_once = True
    with pytest.raises(GitHubTransportError) as err503:
        await gh.poll_events(ref)
    assert err503.value.status_code == 503

    # Retry succeeds and retrieves BOTH page 1 and page 2
    evts_retry, _cur = await gh.poll_events(ref)
    assert [e["event_id"] for e in evts_retry] == ["evt_1", "evt_2"]

    # Scenario 1: Page 1 unchanged (returns 304), new ack added on Page 3 (or Page 2 grows)
    await gh.publish_event(ref, {"event_id": "evt_3", "event_type": "completion", "message_id": "msg_p"})
    server.pages_requested.clear()
    evts_p3, _cur3 = await gh.poll_events(ref)
    assert [e["event_id"] for e in evts_p3] == ["evt_1", "evt_2", "evt_3"]
    assert 3 in server.pages_requested

    # Scenario 3: Fresh transport instance (restart recovery) sees all 3 events
    gh_fresh = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(server.handler))
    evts_fresh, _ = await gh_fresh.poll_events(ref)
    assert [e["event_id"] for e in evts_fresh] == ["evt_1", "evt_2", "evt_3"]


@pytest.mark.asyncio
async def test_github_newly_appearing_page2_boundary_304_link_and_restart():
    """P1 (GPT review):
    1. Exactly 100 comments on Page 1 (cached with next_url=None), then comment 101 arrives on Page 2.
    2. Mock returning HTTP 304 on unchanged Page 1 with an updated Link header advertising Page 2
       (both comment events and issue envelopes).
    3. Restart recovery with a supplied cursor and empty page cache.
    4. Two-phase ETag commit: discard_poll_state() preserves pre-crash cache on failure.
    5. Unconditional reconciliation ignores cached ETags.
    """
    # --- 1. Exact 100-item boundary (real GitHub per_page=100) ---
    server_100 = _MockGitHubServer("owner/campy-handoffs")
    server_100.page_size = 100
    cfg = TransportConfig(name="gh-b100", host="github.com", repo="owner/campy-handoffs", auth_ref="env:UNUSED")
    gh_100 = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(server_100.handler))
    ref = await gh_100.publish_envelope({"message_id": "msg_b100", "to_installation": "personal-mac", "summary": "100 boundary"})
    for i in range(1, 101):
        await gh_100.publish_event(ref, {"event_id": f"evt_{i:03d}", "event_type": "note", "message_id": "msg_b100"})
    evts_100, cur_100 = await gh_100.poll_events(ref)
    assert len(evts_100) == 100

    # Comment 101 arrives on newly created Page 2
    await gh_100.publish_event(ref, {"event_id": "evt_101_ack", "event_type": "ack", "message_id": "msg_b100"})
    evts_101, _ = await gh_100.poll_events(ref, since_cursor=cur_100)
    assert len(evts_101) == 101
    assert evts_101[-1]["event_id"] == "evt_101_ack"

    # Restart with supplied cursor and empty page cache MUST also retrieve comment 101
    gh_restart = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(server_100.handler))
    evts_restart, _ = await gh_restart.poll_events(ref, since_cursor=cur_100)
    assert len(evts_restart) == 101
    assert evts_restart[-1]["event_id"] == "evt_101_ack"

    # --- 2. Explicit 304 on Page 1 with updated Link header (both events and envelopes) ---
    p2_events_added = {"on": False}
    p2_issues_added = {"on": False}
    env1 = {"message_id": "msg_e1", "to_installation": "personal-mac", "summary": "env1"}
    env2 = {"message_id": "msg_e2", "to_installation": "personal-mac", "summary": "env2"}
    ev1 = {"event_id": "evt_a1", "event_type": "delivery_receipt", "message_id": "msg_e1"}
    ev2 = {"event_id": "evt_a2", "event_type": "ack", "message_id": "msg_e1"}

    def _fenced(tag: str, obj: dict[str, Any]) -> str:
        return f"```{tag}\n{json.dumps(obj)}\n```"

    def _strict_304_link_handler(request: httpx.Request) -> httpx.Response:
        q = dict(urllib.parse.parse_qsl(request.url.query.decode("utf-8")))
        page = int(q.get("page", "1"))
        inm = request.headers.get("If-None-Match")
        if request.url.path.endswith("/comments"):
            if page == 1:
                hdrs = {"ETag": 'W/"c-p1"'}
                if p2_events_added["on"]:
                    hdrs["Link"] = '<https://api.github.com/repos/owner/campy-handoffs/issues/1/comments?per_page=100&page=2>; rel="next"'
                if inm == 'W/"c-p1"':
                    return httpx.Response(304, headers=hdrs)
                return httpx.Response(200, json=[{"id": 1, "body": _fenced("campy-event", ev1)}], headers=hdrs)
            return httpx.Response(200, json=[{"id": 2, "body": _fenced("campy-event", ev2)}], headers={"ETag": 'W/"c-p2"'})
        if request.url.path.endswith("/issues"):
            if page == 1:
                hdrs = {"ETag": 'W/"i-p1"'}
                if p2_issues_added["on"]:
                    hdrs["Link"] = '<https://api.github.com/repos/owner/campy-handoffs/issues?state=open&per_page=100&page=2>; rel="next"'
                if inm == 'W/"i-p1"':
                    return httpx.Response(304, headers=hdrs)
                return httpx.Response(200, json=[{"number": 1, "body": _fenced("campy-envelope", env1)}], headers=hdrs)
            return httpx.Response(200, json=[{"number": 2, "body": _fenced("campy-envelope", env2)}], headers={"ETag": 'W/"i-p2"'})
        return httpx.Response(404)

    gh_304 = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(_strict_304_link_handler))
    # First poll caches Page 1 with next_url=None
    e_first, e_cur = await gh_304.poll_events("issue#1")
    assert [e["event_id"] for e in e_first] == ["evt_a1"]
    i_first, i_cur = await gh_304.poll_envelopes("personal-mac")
    assert [e["envelope"]["message_id"] for e in i_first] == ["msg_e1"]

    # Now Page 2 appears while Page 1 returns 304 + updated Link header!
    p2_events_added["on"] = True
    p2_issues_added["on"] = True
    e_second, _ = await gh_304.poll_events("issue#1", since_cursor=e_cur)
    assert [e["event_id"] for e in e_second] == ["evt_a1", "evt_a2"]
    i_second, _ = await gh_304.poll_envelopes("personal-mac", since_cursor=i_cur)
    assert [e["envelope"]["message_id"] for e in i_second] == ["msg_e1", "msg_e2"]

    # --- 3. Two-phase ETag commit: discard_poll_state leaves _page_cache untouched ---
    gh_twophase = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(_strict_304_link_handler))
    gh_twophase.auto_commit = False
    _evts, _ = await gh_twophase.poll_events("issue#1")
    assert gh_twophase._page_cache == {}
    gh_twophase.discard_poll_state()
    assert gh_twophase._page_cache == {} and gh_twophase._pending_page_cache == {}
    _evts2, _ = await gh_twophase.poll_events("issue#1")
    gh_twophase.commit_poll_state()
    assert len(gh_twophase._page_cache) == 1

    # --- 4. Unconditional reconciliation forces full fetch without If-None-Match ---
    inm_seen: list[str | None] = []
    def _track_inm(request: httpx.Request) -> httpx.Response:
        inm_seen.append(request.headers.get("If-None-Match"))
        return _strict_304_link_handler(request)

    gh_uncond = GitHubHybridTransport(cfg, token_provider=lambda: "test-token", http_transport=httpx.MockTransport(_track_inm))
    await gh_uncond.poll_events("issue#1")
    inm_seen.clear()
    await gh_uncond.poll_events("issue#1", unconditional=True)
    assert inm_seen and all(v is None for v in inm_seen)
