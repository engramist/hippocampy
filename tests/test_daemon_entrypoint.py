"""Regression tests for the packaged campy-daemon entry point (Phase 0A #4)."""
import warnings


def test_campy_daemon_main_awaits_brain_daemon_main(monkeypatch):
    """campy.daemon.main() must run async brain_daemon.main() via asyncio.run (no unawaited coroutine)."""
    import campy.brain_daemon as brain_daemon
    import campy.daemon as daemon_entry

    called = {"ran": False}

    async def _fake_main():
        called["ran"] = True

    monkeypatch.setattr(brain_daemon, "main", _fake_main)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        daemon_entry.main()

    assert called["ran"] is True
    runtime_warns = [w for w in caught if issubclass(w.category, RuntimeWarning) and "never awaited" in str(w.message)]
    assert not runtime_warns, f"Unexpected unawaited coroutine warning: {runtime_warns}"
