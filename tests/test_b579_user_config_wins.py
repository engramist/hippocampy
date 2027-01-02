"""B579: the user's own config file wins over a `campy.toml` in the working directory.

launchd runs the daemon with the repo as its working directory, so the repo's tracked file used to hide
`~/.campy/config.toml` and no user setting reached the daemon."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from campy.brain.brainstem.config import ENV_OVERRIDES, load_config

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """An empty user home and a working directory holding its own campy.toml."""
    home, cwd = tmp_path / "home", tmp_path / "repo"
    (home / ".campy").mkdir(parents=True)
    cwd.mkdir()
    (cwd / "campy.toml").write_text('[retrieval]\nturn_rerank_path = "/from/cwd"\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CAMPY_HOME", raising=False)
    for var in ENV_OVERRIDES:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(cwd)
    return home, cwd


def _write(path: Path, rerank: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'[retrieval]\nturn_rerank_path = "{rerank}"\n')
    return path


def test_user_file_wins_over_cwd_file(dirs):
    user = _write(dirs[0] / ".campy" / "config.toml", "/from/user")
    cfg = load_config()
    assert cfg["retrieval"]["turn_rerank_path"] == "/from/user"
    assert cfg["_config_path"] == str(user)


def test_campy_home_file_wins_over_cwd_and_personal_files(dirs, tmp_path, monkeypatch):
    _write(dirs[0] / ".campy" / "config.toml", "/from/user")
    _write(tmp_path / "iso" / "config.toml", "/from/iso")
    monkeypatch.setenv("CAMPY_HOME", str(tmp_path / "iso"))
    assert load_config()["retrieval"]["turn_rerank_path"] == "/from/iso"


def test_cwd_file_still_used_without_a_user_file(dirs):
    assert load_config()["retrieval"]["turn_rerank_path"] == "/from/cwd"


def test_explicit_path_still_beats_the_user_file(dirs):
    _write(dirs[0] / ".campy" / "config.toml", "/from/user")
    assert load_config(dirs[1] / "campy.toml")["retrieval"]["turn_rerank_path"] == "/from/cwd"


def test_legacy_user_file_does_not_hide_a_cwd_file(dirs):
    _write(dirs[0] / ".sidequests" / "config.toml", "/from/legacy")
    assert load_config()["retrieval"]["turn_rerank_path"] == "/from/cwd"


def test_user_file_without_watchdog_section_gets_the_shipped_thresholds(dirs):
    """The daemon's inline fallbacks are the values that caused the 2026-08-22 restart loop (B354). A user
    file that predates [watchdog] must not fall back to them now that it is the file the daemon reads."""
    _write(dirs[0] / ".campy" / "config.toml", "/from/user")
    shipped = tomllib.loads((REPO / "campy.toml").read_text())["watchdog"]
    assert load_config()["watchdog"] == shipped


def _status(monkeypatch) -> str:
    import httpx

    from campy.cli import main

    def offline(*a, **k):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    monkeypatch.setattr(main, "check_status", lambda: True)
    monkeypatch.setattr(main.console, "_width", 400)
    return CliRunner().invoke(main.app, ["status"]).output


def test_status_shows_the_config_file_in_use(dirs, monkeypatch):
    user = _write(dirs[0] / ".campy" / "config.toml", "/from/user")
    assert f"config file: {user}" in _status(monkeypatch)


def test_status_says_when_the_file_comes_from_the_working_directory(dirs, monkeypatch):
    out = _status(monkeypatch)
    assert f"config file: {dirs[1] / 'campy.toml'}" in out
    assert "working directory" in out


@pytest.mark.asyncio
async def test_smoke_test_checks_the_provider_the_daemon_uses(dirs, monkeypatch):
    from campy.cli import smoke_test

    (dirs[0] / ".campy" / "config.toml").write_text('[llm]\nprovider = "ollama"\nbase_url = "http://user-host/v1"\n')
    seen = []
    monkeypatch.setattr(smoke_test, "_send", lambda *a, **k: {"result": {"tools": []}})
    monkeypatch.setattr(smoke_test, "check_ollama", lambda url: seen.append(url) or True)
    await smoke_test.run_smoke_tests()
    assert seen == ["http://user-host/v1"]
