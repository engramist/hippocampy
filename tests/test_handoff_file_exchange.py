"""Local file exchange transport against isolated directories and synthetic attempts."""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from campy.brain.brainstem import handoff_file_exchange as exchange
from campy.brain.brainstem.handoff_file_exchange import (
    MAX_RESPONSE_BYTES,
    CopilotDesktopAdapter,
    FileExchangeContext,
    FileExchangeError,
    FileExchangeResult,
    generate_challenge,
    hash_challenge,
)


@pytest.fixture
def ctx():
    challenge = generate_challenge()
    return FileExchangeContext(
        agent_id="agent:CopilotCORD",
        handoff_id="hof_test",
        attempt_id="att_test",
        delivery_id="del_test",
        session_id="session-123",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        from_agent="agent:CORD",
        summary="Please acknowledge Q4T8ZW.",
        expected_action="Return an acknowledgment.",
        challenge=challenge,
        challenge_hash=hash_challenge(challenge),
        allowed_followup_agents=frozenset({"agent:GPTCORD"}),
    )


@pytest.fixture
def adapter(tmp_path):
    # macOS temporary directories may have a symlink in their reported path.
    return CopilotDesktopAdapter(tmp_path.resolve() / "exchange")


def response_for(ctx, **overrides):
    return {
        "schema_version": 1,
        "handoff_id": ctx.handoff_id,
        "attempt_id": ctx.attempt_id,
        "delivery_id": ctx.delivery_id,
        "session_id": ctx.session_id,
        "agent_id": ctx.agent_id,
        "challenge": ctx.challenge,
        "outcome": "done",
        "summary": "ACK Q4T8ZW",
        **overrides,
    }


def publish(attempt, response):
    temp = attempt / "response.json.tmp"
    temp.write_text(json.dumps(response), encoding="utf-8")
    temp.replace(attempt / "response.json")


def test_export_restart_poll_and_cleanup(adapter, ctx):
    request = adapter.export_request(ctx)
    first_bytes = request.read_bytes()
    assert adapter.export_request(ctx).read_bytes() == first_bytes
    assert json.loads(first_bytes) == {
        "schema_version": 1,
        "handoff_id": ctx.handoff_id,
        "attempt_id": ctx.attempt_id,
        "delivery_id": ctx.delivery_id,
        "from_agent": ctx.from_agent,
        "to_agent": ctx.agent_id,
        "session_id": ctx.session_id,
        "capability": "communication_only",
        "summary": ctx.summary,
        "expected_action": ctx.expected_action,
        "challenge": ctx.challenge,
        "created_at": json.loads(first_bytes)["created_at"],
        "expires_at": ctx.expires_at.isoformat(timespec="microseconds"),
    }
    assert ctx.challenge_hash.encode() not in first_bytes
    assert ctx.challenge not in repr(ctx)
    assert stat.S_IMODE(request.stat().st_mode) == 0o600
    for directory in [request.parent, *request.parent.parents[:3]]:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    restart = CopilotDesktopAdapter(adapter.exchange_root)
    persisted = replace(ctx, challenge=None)
    assert restart.poll_response(persisted) is None
    publish(request.parent, response_for(ctx, next_agent="agent:GPTCORD"))
    result = FileExchangeResult("done", "ACK Q4T8ZW", "agent:GPTCORD", "file_exchange_correlated")
    assert restart.poll_response(persisted) == result
    assert restart.poll_response(persisted) == result  # caller owns consumption
    assert restart.poll_response(replace(persisted, active=False)) is None
    assert restart.poll_response(replace(persisted, expires_at=datetime.now(UTC))) is None
    supervised = restart.poll_response(replace(persisted, supervised=True))
    assert supervised == replace(result, completion_source="file_exchange_supervised")
    restart.cleanup(persisted)
    restart.cleanup(persisted)
    assert not request.parent.exists()


def test_export_never_replaces_existing_request(adapter, ctx):
    request = adapter.export_request(ctx)
    original = request.read_bytes()
    challenge = generate_challenge()
    with pytest.raises(FileExchangeError):
        adapter.export_request(replace(ctx, challenge=challenge, challenge_hash=hash_challenge(challenge)))
    assert request.read_bytes() == original
    assert list(request.parent.iterdir()) == [request]


def test_concurrent_exports_preserve_the_first_request(adapter, ctx):
    other = replace(ctx, summary="Different request.")

    def export_summary(context):
        try:
            return json.loads(adapter.export_request(context).read_bytes())["summary"]
        except FileExchangeError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(export_summary, (ctx, other)))
    assert results.count(None) == 1
    assert results[0] == ctx.summary or results[1] == other.summary


def test_expired_attempt_cannot_export(adapter, ctx):
    with pytest.raises(FileExchangeError, match="expired"):
        adapter.export_request(replace(ctx, expires_at=datetime.now(UTC)))
    assert not adapter.exchange_root.exists()


@pytest.mark.parametrize("field,value", [
    ("schema_version", True),
    ("handoff_id", "hof_wrong"),
    ("attempt_id", "att_wrong"),
    ("delivery_id", "del_wrong"),
    ("session_id", "SESSION-123"),
    ("agent_id", "agent:copilotcord"),
    ("challenge", generate_challenge()),
    ("outcome", "retry"),
    ("summary", []),
    ("next_agent", "agent:WorkspaceWriter"),
    ("lease_token", "never-allowed-as-a-field"),
])
def test_response_fields_are_exact_and_bounded(adapter, ctx, field, value):
    attempt = adapter.export_request(ctx).parent
    publish(attempt, response_for(ctx, **{field: value}))
    with pytest.raises(FileExchangeError):
        adapter.poll_response(replace(ctx, challenge=None))


def test_only_complete_response_is_visible(adapter, ctx):
    attempt = adapter.export_request(ctx).parent
    partial = attempt / "response.json.tmp"
    partial.write_text('{"schema_version":', encoding="utf-8")
    assert adapter.poll_response(ctx) is None

    sentinel_adapter = CopilotDesktopAdapter(adapter.exchange_root, require_ready=True)
    response = attempt / "response.json"
    partial.replace(response)
    assert sentinel_adapter.poll_response(ctx) is None
    response.write_text(json.dumps(response_for(ctx)), encoding="utf-8")
    assert sentinel_adapter.poll_response(ctx) is None
    (attempt / "response.ready").touch()
    assert sentinel_adapter.poll_response(ctx).outcome == "done"


@pytest.mark.parametrize("payload", [
    b'{"summary":"duplicate","summary":"field"}',
    b'{"summary":',
    b'\xff',
    b'[]',
    b'[' * 2000,
])
def test_rejects_bad_completed_json(adapter, ctx, payload):
    response = adapter.export_request(ctx).with_name("response.json")
    response.write_bytes(payload)
    with pytest.raises(FileExchangeError):
        adapter.poll_response(ctx)


def test_response_byte_limit_checked_before_json_parse(adapter, ctx, monkeypatch):
    response = adapter.export_request(ctx).with_name("response.json")
    payload = json.dumps(response_for(ctx)).encode()
    response.write_bytes(payload + b" " * (MAX_RESPONSE_BYTES - len(payload)))
    assert adapter.poll_response(ctx).summary == "ACK Q4T8ZW"
    with response.open("ab") as stream:
        stream.write(b" ")

    def unexpected_parse(*_args):
        pytest.fail("Oversized file reached JSON parsing")

    monkeypatch.setattr(exchange, "_read_json", unexpected_parse)
    with pytest.raises(FileExchangeError, match="size limit"):
        adapter.poll_response(ctx)
    with pytest.raises(FileExchangeError, match="byte limit"):
        CopilotDesktopAdapter(adapter.exchange_root, max_response_bytes=MAX_RESPONSE_BYTES + 1)


def test_scrubs_request_and_result(adapter, ctx):
    secrets = (
        "AKIAABCDEFGHIJKLMNOP "
        "lease_token: synthetic-private-lease "
        "-----BEGIN PRIVATE KEY-----\nprivate-material\n-----END PRIVATE KEY-----"
    )
    request = adapter.export_request(replace(ctx, summary=secrets, expected_action=secrets))
    publish(request.parent, response_for(ctx, summary=f"{secrets} {ctx.challenge}"))
    summary = adapter.poll_response(ctx).summary
    assert ctx.challenge not in summary
    valid_request = json.loads(request.read_bytes())
    for text in (valid_request["summary"], valid_request["expected_action"], summary):
        assert "[REDACTED:" in text
        for value in ("AKIAABCDEFGHIJKLMNOP", "synthetic-private-lease", "private-material"):
            assert value not in text


@pytest.mark.parametrize("name", ["../outside", ".", "..", "/tmp/absolute", "name/with/slashes", "nul\x00"])
def test_unsafe_id_never_creates_exchange_root(adapter, ctx, name):
    with pytest.raises(FileExchangeError):
        adapter.export_request(replace(ctx, agent_id=name))
    assert not adapter.exchange_root.exists()


@pytest.mark.parametrize("component", ["ancestor", "root", "agent", "handoff", "attempt"])
def test_rejects_symlinked_directories(adapter, ctx, component):
    attempt = adapter.export_request(ctx).parent
    depth = ("attempt", "handoff", "agent", "root", "ancestor").index(component)
    target = (attempt, *attempt.parents)[depth]
    moved = target.with_name(target.name + "-actual")
    target.rename(moved)
    target.symlink_to(moved, target_is_directory=True)
    try:
        for operation in (adapter.export_request, adapter.poll_response, adapter.cleanup):
            with pytest.raises(FileExchangeError):
                operation(ctx)
    finally:
        target.unlink()
        moved.rename(target)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_rejects_non_regular_or_aliased_response(adapter, ctx, tmp_path, kind):
    response = adapter.export_request(ctx).with_name("response.json")
    outside = tmp_path / "unrelated.json"
    outside.write_text(json.dumps(response_for(ctx)), encoding="utf-8")
    if kind == "symlink":
        response.symlink_to(outside)
    elif kind == "hardlink":
        os.link(outside, response)
    elif kind == "fifo":
        os.mkfifo(response)
    else:
        response.mkdir()
    with pytest.raises(FileExchangeError):
        adapter.poll_response(ctx)
    with pytest.raises(FileExchangeError):
        adapter.cleanup(ctx)
    assert outside.exists()


def test_rejects_other_owners_and_nonprivate_directories(adapter, ctx, monkeypatch):
    attempt = adapter.export_request(ctx).parent
    attempt.chmod(0o755)
    with pytest.raises(FileExchangeError, match="permissions"):
        adapter.poll_response(ctx)
    attempt.chmod(0o700)
    publish(attempt, response_for(ctx))
    real_stat = os.stat

    def stat_other_owner(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path == "response.json":
            return SimpleNamespace(st_mode=info.st_mode, st_uid=os.getuid() + 1, st_nlink=1)
        return info

    monkeypatch.setattr(exchange.os, "stat", stat_other_owner)
    with pytest.raises(FileExchangeError, match="real UID"):
        adapter.poll_response(ctx)


@pytest.mark.parametrize("git_file", [False, True])
def test_rejects_git_checkout_roots(tmp_path, ctx, git_file):
    git_marker = tmp_path / ".git"
    if git_file:
        git_marker.write_text("gitdir: elsewhere", encoding="utf-8")
    else:
        git_marker.mkdir()
    root = Path(tmp_path).resolve() / "exchange"
    with pytest.raises(FileExchangeError, match="outside Git"):
        CopilotDesktopAdapter(root).export_request(ctx)
    assert not root.exists()
