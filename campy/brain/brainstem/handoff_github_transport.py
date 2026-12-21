"""GitHub Hybrid Cross-Machine Handoff Transport (Phase 2).

Implements `HandoffTransport` over any user-configured GitHub host (`github.com` or
GitHub Enterprise) and private repository (`owner/repo`), using:
- `directory/<installation_id>.json` via Contents API with `sha` optimistic locking + 409 retry.
- GitHub Issues for cross-machine handoff threads (canonical signed `campy-envelope` JSON block).
- GitHub Issue Comments for receipts, acknowledgments, completions, and cancellations
  (canonical signed `campy-event` JSON block).

Operational & security invariants:
- Zero raw credentials in `campy.toml`: resolves tokens via `env:<VAR>`, `gh:<account>`, or
  an injected `token_provider`.
- Canonical JSON inside fenced blocks is the sole authoritative payload processed by Campy;
  human-readable summaries outside the block are non-authoritative.
- Conditional polling (`ETag` / `If-None-Match` -> `304 Not Modified`), full `Link` header
  pagination, `X-RateLimit-Remaining` / `Retry-After` tracking, and `max_payload_bytes` caps.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from typing import Any, Callable

import httpx

from campy.brain.brainstem.handoff_transport import HandoffTransport, TransportConfig

_ENVELOPE_BLOCK_RE = re.compile(r"```campy-envelope\s*\n(.*?)\n```", re.DOTALL)
_EVENT_BLOCK_RE = re.compile(r"```campy-event\s*\n(.*?)\n```", re.DOTALL)
_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_ISSUE_REF_RE = re.compile(r"^issue#(\d+)$")


class GitHubTransportError(RuntimeError):
    """Actionable GitHub transport error (auth, rate limit, repo missing/renamed, payload cap)."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after


def api_base_url(host: str) -> str:
    """Map a GitHub host to its REST API base URL (`github.com` or GitHub Enterprise)."""
    clean = (host or "github.com").strip().rstrip("/")
    if clean.startswith("https://") or clean.startswith("http://"):
        clean = clean.split("://", 1)[1]
    if clean.lower() in ("github.com", "api.github.com"):
        return "https://api.github.com"
    return f"https://{clean}/api/v3"


def resolve_github_token(auth_ref: str, *, host: str = "github.com") -> str:
    """Resolve a GitHub token from a non-secret reference (`env:<VAR>` or `gh[:<account>]`)."""
    ref = (auth_ref or "").strip()
    if not ref:
        raise GitHubTransportError("missing_auth_ref", "TransportConfig.auth_ref is required.")
    if ref.startswith("env:"):
        var = ref.split(":", 1)[1].strip()
        val = os.environ.get(var, "").strip()
        if not val:
            raise GitHubTransportError("missing_env_token", f"Environment variable {var!r} is not set.")
        return val
    if ref == "gh" or ref.startswith("gh:"):
        account = ref.split(":", 1)[1].strip() if ":" in ref else ""
        cmd = ["gh", "auth", "token", "--hostname", (host or "github.com").strip()]
        if account and account != "default":
            cmd += ["--user", account]
        try:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.PIPE, timeout=10).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubTransportError("gh_auth_failed", f"Failed to resolve token via gh CLI: {exc}") from exc
        if not out:
            raise GitHubTransportError("gh_auth_empty", "gh auth token returned empty output.")
        return out
    raise GitHubTransportError(
        "unsupported_auth_ref",
        f"Unsupported auth_ref {ref!r}; use 'env:<VAR>' or 'gh[:<account>]'.",
    )


def format_envelope_issue_body(signed_envelope: dict[str, Any]) -> str:
    """Render a human-readable header above the authoritative signed `campy-envelope` JSON block."""
    summary = str(signed_envelope.get("summary") or "").strip()[:280]
    from_ag = signed_envelope.get("from_agent") or "unknown"
    to_ag = signed_envelope.get("to_agent") or "unknown"
    mid = signed_envelope.get("message_id") or ""
    canonical = json.dumps(signed_envelope, sort_keys=True, indent=2, ensure_ascii=False)
    return (
        f"**Campy Cross-Machine Handoff** (`{mid}`)\n"
        f"- **From:** `{from_ag}`\n"
        f"- **To:** `{to_ag}`\n"
        f"- **Summary (non-authoritative preview):** {summary}\n\n"
        f"```campy-envelope\n{canonical}\n```\n"
    )


def extract_envelope_from_body(body: str) -> dict[str, Any] | None:
    """Extract the canonical JSON object from a fenced `campy-envelope` block."""
    m = _ENVELOPE_BLOCK_RE.search(body or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def format_event_comment_body(signed_event: dict[str, Any]) -> str:
    """Render a human-readable header above the authoritative signed `campy-event` JSON block."""
    etype = signed_event.get("event_type") or "event"
    eid = signed_event.get("event_id") or ""
    src = signed_event.get("source_installation") or ""
    canonical = json.dumps(signed_event, sort_keys=True, indent=2, ensure_ascii=False)
    return (
        f"**Campy Event:** `{etype}` (`{eid}` from `{src}`)\n\n"
        f"```campy-event\n{canonical}\n```\n"
    )


def extract_event_from_body(body: str) -> dict[str, Any] | None:
    """Extract the canonical JSON object from a fenced `campy-event` block."""
    m = _EVENT_BLOCK_RE.search(body or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


class GitHubHybridTransport(HandoffTransport):
    """GitHub Hybrid Transport (Contents API directory + Issues/Comments messaging)."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        token_provider: Callable[[], str] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        directory_prefix: str = "directory",
        timeout_seconds: float = 20.0,
    ) -> None:
        config.validate()
        if not (config.repo and "/" in config.repo):
            raise ValueError(f"TransportConfig.repo must be 'owner/repo', got {config.repo!r}.")
        self.config = config
        self.name = config.name
        self.base_url = api_base_url(config.host)
        self.repo = config.repo.strip().strip("/")
        self.directory_prefix = directory_prefix.strip("/") or "directory"
        self.timeout_seconds = timeout_seconds
        self._token_provider = token_provider or (
            lambda: resolve_github_token(config.auth_ref, host=config.host)
        )
        self._http_transport = http_transport
        # Pagination-aware ETag cache: cache_key -> list of {"etag": str|None, "items": list, "next_url": str|None}
        # Staged in _pending_page_cache and promoted to _page_cache ONLY after durable import
        # (via commit_poll_state) or immediately when auto_commit=True.
        self._page_cache: dict[str, list[dict[str, Any]]] = {}
        self._pending_page_cache: dict[str, list[dict[str, Any]]] = {}
        self.auto_commit: bool = True
        self.last_rate_limit_remaining: int | None = None
        self.last_retry_after: float | None = None

    def _headers(self, *, etag: str | None = None) -> dict[str, str]:
        token = self._token_provider()
        hdrs = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "HippoCampy-HandoffBus/1",
        }
        if etag:
            hdrs["If-None-Match"] = etag
        return hdrs

    def _check_payload_size(self, payload_text: str) -> None:
        size = len(payload_text.encode("utf-8"))
        if size > self.config.max_payload_bytes:
            raise GitHubTransportError(
                "payload_too_large",
                f"Payload ({size} bytes) exceeds max_payload_bytes ({self.config.max_payload_bytes}).",
            )

    def _record_rate_headers(self, resp: httpx.Response) -> None:
        rem = resp.headers.get("X-RateLimit-Remaining")
        if rem is not None:
            try:
                self.last_rate_limit_remaining = int(rem)
            except ValueError:
                pass
        ra = resp.headers.get("Retry-After")
        if ra is not None:
            try:
                self.last_retry_after = float(ra)
            except ValueError:
                pass

    def _raise_for_status(self, resp: httpx.Response, context: str) -> None:
        self._record_rate_headers(resp)
        if resp.status_code < 400:
            return
        if resp.status_code == 401:
            raise GitHubTransportError("auth_failed", f"GitHub 401 Unauthorized ({context}).", status_code=401)
        if resp.status_code == 403:
            if self.last_rate_limit_remaining == 0 or resp.headers.get("Retry-After"):
                raise GitHubTransportError(
                    "rate_limited",
                    f"GitHub rate limit exceeded ({context}).",
                    status_code=403,
                    retry_after=self.last_retry_after,
                )
            raise GitHubTransportError("forbidden", f"GitHub 403 Forbidden ({context}).", status_code=403)
        if resp.status_code == 404:
            raise GitHubTransportError(
                "not_found",
                f"GitHub 404 Not Found ({context}) — check repository name, rename, or access.",
                status_code=404,
            )
        if resp.status_code == 409:
            raise GitHubTransportError("conflict", f"GitHub 409 Conflict ({context}).", status_code=409)
        raise GitHubTransportError(
            "http_error",
            f"GitHub HTTP {resp.status_code} ({context}): {resp.text[:200]}",
            status_code=resp.status_code,
        )

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=self._http_transport,
            timeout=self.timeout_seconds,
        )

    def commit_poll_state(self) -> None:
        """Promote staged per-page ETag caches after caller durably persists imported records."""
        if self._pending_page_cache:
            self._page_cache.update(self._pending_page_cache)
            self._pending_page_cache.clear()

    def discard_poll_state(self) -> None:
        """Drop staged per-page ETag caches if caller failed before durable persistence."""
        self._pending_page_cache.clear()

    async def _get_paginated(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        cache_key: str | None = None,
        etag_override: str | None = None,
        unconditional: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """GET a paginated GitHub list endpoint with pagination-aware per-page ETag caching.

        Guarantees:
        1. Each page is validated independently with its own `If-None-Match` ETag: an unchanged
           Page 1 (`304 Not Modified`) still walks Page 2+ so new items on later pages are never
           missed.
        2. On `304 Not Modified`, checks `resp.headers.get("Link")` FIRST so a newly appearing
           next page advertised on a `304` response is immediately followed instead of relying
           on stale `cached_next=None`.
        3. On a full terminal page (`len(items) >= per_page` with `next_url is None`), skips
           `If-None-Match` so a newly created page at the pagination boundary (e.g. comment 101)
           is always discovered even if the server omits `Link` on `304`.
        4. After a daemon restart (empty `_page_cache`), ignores bare `etag_override` and does
           an unconditional full walk so restart recovery with a cursor never misses new pages.
        5. Stages new page cache in `_pending_page_cache` (committed immediately when
           `self.auto_commit=True`, or explicitly via `commit_poll_state()` after durable
           Oxigraph persistence when `self.auto_commit=False`).
        """
        prior_pages = (
            []
            if (unconditional or not cache_key)
            else list(self._page_cache.get(cache_key) or [])
        )
        new_pages: list[dict[str, Any]] = []
        all_items: list[dict[str, Any]] = []
        any_modified = False

        async with self._client() as client:
            url: str | None = path
            cur_params = dict(params or {})
            per_page = int(cur_params.get("per_page") or 100)
            page_idx = 0
            while url:
                prior = prior_pages[page_idx] if page_idx < len(prior_pages) else None
                # Only use a cached ETag when we have local page state AND either:
                # - this page already has a next_url, OR
                # - this terminal page is strictly below per_page (cannot have overflowed to page+1).
                # When prior is None (fresh instance / restart), always walk unconditionally even if
                # a cursor was supplied, so newly appearing pages are never missed after restart.
                can_use_etag = (
                    not unconditional
                    and prior is not None
                    and (prior.get("next_url") is not None or len(prior.get("items") or []) < per_page)
                )
                page_etag = prior.get("etag") if can_use_etag else None
                hdrs = self._headers(etag=page_etag)
                resp = await client.get(url, params=cur_params if page_idx == 0 else None, headers=hdrs)
                self._record_rate_headers(resp)

                if resp.status_code == 304 and prior is not None:
                    cached_items = list(prior.get("items") or [])
                    # Check Link header on 304 FIRST in case a new next page just appeared!
                    link_304 = resp.headers.get("Link") or ""
                    m_304 = _LINK_NEXT_RE.search(link_304)
                    next_url = m_304.group(1) if m_304 else prior.get("next_url")
                    if m_304 and next_url != prior.get("next_url"):
                        any_modified = True
                    new_pages.append({
                        "etag": resp.headers.get("ETag") or prior.get("etag"),
                        "items": cached_items,
                        "next_url": next_url,
                    })
                    all_items.extend(cached_items)
                    url = next_url
                    page_idx += 1
                    continue

                self._raise_for_status(resp, f"GET {url}")
                any_modified = True
                data = resp.json()
                page_items = list(data) if isinstance(data, list) else []
                link = resp.headers.get("Link") or ""
                m = _LINK_NEXT_RE.search(link)
                next_url = m.group(1) if m else None
                new_pages.append({
                    "etag": resp.headers.get("ETag"),
                    "items": page_items,
                    "next_url": next_url,
                })
                all_items.extend(page_items)
                url = next_url
                page_idx += 1

        # Stage cache ONLY after the entire paginated walk succeeded
        if cache_key:
            self._pending_page_cache[cache_key] = new_pages
            if self.auto_commit:
                self.commit_poll_state()
        cursor = "|".join(p.get("etag") or "" for p in new_pages) or None
        if not any_modified and new_pages:
            return [], cursor, True
        return all_items, cursor, False

    # ------------------------------------------------------------------
    # Directory (Contents API with sha optimistic locking + 409 retry)
    # ------------------------------------------------------------------

    async def publish_directory(self, installation_id: str, signed_directory: dict[str, Any]) -> str:
        rel_path = f"{self.directory_prefix}/{installation_id}.json"
        raw_text = json.dumps(signed_directory, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        self._check_payload_size(raw_text)
        b64_content = base64.b64encode(raw_text.encode("utf-8")).decode("ascii")
        url = f"/repos/{self.repo}/contents/{rel_path}"

        async with self._client() as client:
            for attempt in range(3):
                sha: str | None = None
                r_get = await client.get(url, headers=self._headers())
                self._record_rate_headers(r_get)
                if r_get.status_code == 200:
                    sha = r_get.json().get("sha")
                elif r_get.status_code != 404:
                    self._raise_for_status(r_get, f"GET {rel_path}")

                body: dict[str, Any] = {
                    "message": f"campy(directory): update {installation_id}",
                    "content": b64_content,
                }
                if sha:
                    body["sha"] = sha
                r_put = await client.put(url, headers=self._headers(), json=body)
                self._record_rate_headers(r_put)
                if r_put.status_code == 409 and attempt < 2:
                    continue
                self._raise_for_status(r_put, f"PUT {rel_path}")
                commit_sha = ((r_put.json().get("commit") or {}).get("sha")) or (
                    (r_put.json().get("content") or {}).get("sha")
                ) or ""
                return f"{rel_path}@{commit_sha[:12]}"
        raise GitHubTransportError("conflict", f"Exhausted 409 retries updating {rel_path}.", status_code=409)

    async def fetch_directories(self) -> list[dict[str, Any]]:
        url = f"/repos/{self.repo}/contents/{self.directory_prefix}"
        out: list[dict[str, Any]] = []
        async with self._client() as client:
            r_dir = await client.get(url, headers=self._headers())
            self._record_rate_headers(r_dir)
            if r_dir.status_code == 404:
                return []
            self._raise_for_status(r_dir, f"GET {self.directory_prefix}")
            entries = r_dir.json()
            if not isinstance(entries, list):
                return []
            for entry in entries:
                name = str(entry.get("name") or "")
                if not name.endswith(".json"):
                    continue
                item_path = str(entry.get("path") or f"{self.directory_prefix}/{name}")
                r_file = await client.get(f"/repos/{self.repo}/contents/{item_path}", headers=self._headers())
                self._record_rate_headers(r_file)
                if r_file.status_code != 200:
                    continue
                fjson = r_file.json()
                raw_b64 = str(fjson.get("content") or "").replace("\n", "")
                try:
                    decoded = base64.b64decode(raw_b64).decode("utf-8")
                    doc = json.loads(decoded)
                    if isinstance(doc, dict):
                        out.append(doc)
                except Exception:
                    continue
        return out

    # ------------------------------------------------------------------
    # Envelopes (GitHub Issues)
    # ------------------------------------------------------------------

    async def publish_envelope(self, signed_envelope: dict[str, Any]) -> str:
        mid = str(signed_envelope["message_id"])
        existing = await self.find_envelope_by_message_id(mid)
        if existing:
            return existing

        body = format_envelope_issue_body(signed_envelope)
        self._check_payload_size(body)
        to_inst = str(signed_envelope.get("to_installation") or "")
        from_inst = str(signed_envelope.get("from_installation") or "")
        title = f"[campy-handoff] {mid} -> {signed_envelope.get('to_agent') or to_inst}"
        labels = ["campy-handoff"]
        if to_inst:
            labels.append(f"to:{to_inst}")
        if from_inst:
            labels.append(f"from:{from_inst}")

        async with self._client() as client:
            resp = await client.post(
                f"/repos/{self.repo}/issues",
                headers=self._headers(),
                json={"title": title, "body": body, "labels": labels},
            )
            self._raise_for_status(resp, f"POST issue for {mid}")
            number = resp.json()["number"]
            return f"issue#{number}"

    async def find_envelope_by_message_id(self, message_id: str) -> str | None:
        items, _etag, _not_mod = await self._get_paginated(
            f"/repos/{self.repo}/issues",
            params={"labels": "campy-handoff", "state": "all", "per_page": 100},
        )
        for issue in items:
            if issue.get("pull_request"):
                continue
            env = extract_envelope_from_body(str(issue.get("body") or ""))
            if env and env.get("message_id") == message_id:
                return f"issue#{issue['number']}"
        return None

    async def poll_envelopes(
        self, to_installation: str, *, since_cursor: str | None = None, unconditional: bool = False
    ) -> tuple[list[dict[str, Any]], str | None]:
        cache_key = f"envelopes:{to_installation}"
        items, next_etag, not_modified = await self._get_paginated(
            f"/repos/{self.repo}/issues",
            params={"labels": f"campy-handoff,to:{to_installation}", "state": "all", "per_page": 100},
            cache_key=cache_key,
            etag_override=since_cursor,
            unconditional=unconditional,
        )
        if not_modified:
            return [], next_etag
        results: list[dict[str, Any]] = []
        for issue in items:
            if issue.get("pull_request"):
                continue
            env = extract_envelope_from_body(str(issue.get("body") or ""))
            if env and env.get("to_installation") == to_installation:
                results.append({"external_ref": f"issue#{issue['number']}", "envelope": env})
        return results, next_etag

    # ------------------------------------------------------------------
    # Events (Issue Comments)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_issue_number(external_ref: str) -> int:
        m = _ISSUE_REF_RE.match((external_ref or "").strip())
        if not m:
            raise GitHubTransportError("invalid_ref", f"Expected 'issue#<number>', got {external_ref!r}.")
        return int(m.group(1))

    async def publish_event(self, external_ref: str, signed_event: dict[str, Any]) -> str:
        num = self._parse_issue_number(external_ref)
        body = format_event_comment_body(signed_event)
        self._check_payload_size(body)
        async with self._client() as client:
            resp = await client.post(
                f"/repos/{self.repo}/issues/{num}/comments",
                headers=self._headers(),
                json={"body": body},
            )
            self._raise_for_status(resp, f"POST comment on issue#{num}")
            cid = resp.json()["id"]
            return f"issue#{num}:comment#{cid}"

    async def poll_events(
        self, external_ref: str, *, since_cursor: str | None = None, unconditional: bool = False
    ) -> tuple[list[dict[str, Any]], str | None]:
        num = self._parse_issue_number(external_ref)
        cache_key = f"events:{num}"
        items, next_etag, not_modified = await self._get_paginated(
            f"/repos/{self.repo}/issues/{num}/comments",
            params={"per_page": 100},
            cache_key=cache_key,
            etag_override=since_cursor,
            unconditional=unconditional,
        )
        if not_modified:
            return [], next_etag
        events: list[dict[str, Any]] = []
        for comment in items:
            ev = extract_event_from_body(str(comment.get("body") or ""))
            if ev is not None:
                events.append(ev)
        return events, next_etag

    async def health_check(self) -> dict[str, Any]:
        try:
            async with self._client() as client:
                resp = await client.get(f"/repos/{self.repo}", headers=self._headers())
                self._raise_for_status(resp, f"GET repo {self.repo}")
                data = resp.json()
                return {
                    "ok": True,
                    "name": self.name,
                    "kind": "github",
                    "host": self.config.host,
                    "repo": self.repo,
                    "private": bool(data.get("private")),
                    "rate_limit_remaining": self.last_rate_limit_remaining,
                }
        except GitHubTransportError as exc:
            return {
                "ok": False,
                "name": self.name,
                "kind": "github",
                "host": self.config.host,
                "repo": self.repo,
                "error_code": exc.code,
                "error": str(exc),
                "rate_limit_remaining": self.last_rate_limit_remaining,
            }
