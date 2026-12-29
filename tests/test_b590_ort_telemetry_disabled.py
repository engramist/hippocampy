"""B590 regression tests: ONNX Runtime telemetry must be disabled before onnxruntime is imported."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_clean(code: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_importing_campy_disables_ort_telemetry_before_onnxruntime():
    """Importing `campy` must set ORT_DISABLE_TELEMETRY=1 before onnxruntime can be imported."""
    proc = _run_clean(
        """
import os, sys

class _OrtTelemetryGuard:
    def find_spec(self, fullname, path, target=None):
        if fullname == "onnxruntime" or fullname.startswith("onnxruntime."):
            if os.environ.get("ORT_DISABLE_TELEMETRY") != "1":
                raise RuntimeError("onnxruntime imported without ORT_DISABLE_TELEMETRY=1")
        return None

sys.meta_path.insert(0, _OrtTelemetryGuard())
assert "onnxruntime" not in sys.modules
assert os.environ.get("ORT_DISABLE_TELEMETRY") is None

import campy  # noqa: F401
assert os.environ.get("ORT_DISABLE_TELEMETRY") == "1"
assert "onnxruntime" not in sys.modules
print("CAMPY_IMPORT_OK")
"""
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "CAMPY_IMPORT_OK" in proc.stdout


def test_importing_brain_daemon_disables_ort_telemetry_before_onnxruntime():
    """Importing `campy.brain_daemon` must set ORT_DISABLE_TELEMETRY=1 before onnxruntime loads."""
    proc = _run_clean(
        """
import os, sys

class _OrtTelemetryGuard:
    def find_spec(self, fullname, path, target=None):
        if fullname == "onnxruntime" or fullname.startswith("onnxruntime."):
            if os.environ.get("ORT_DISABLE_TELEMETRY") != "1":
                raise RuntimeError("onnxruntime imported without ORT_DISABLE_TELEMETRY=1")
        return None

sys.meta_path.insert(0, _OrtTelemetryGuard())
import campy.brain_daemon  # noqa: F401
assert os.environ.get("ORT_DISABLE_TELEMETRY") == "1"
print("DAEMON_IMPORT_OK")
"""
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "DAEMON_IMPORT_OK" in proc.stdout


def test_onnx_embedder_sets_ort_disable_telemetry_even_if_cleared():
    """OnnxTextEmbedder.__init__ must re-enforce ORT_DISABLE_TELEMETRY=1 before importing onnxruntime."""
    proc = _run_clean(
        """
import importlib.machinery, os, sys, types

seen = {}

class _FakeSessionOptions:
    pass

class _FakeGraphOpt:
    ORT_ENABLE_ALL = 99

class _FakeSession:
    def __init__(self, *args, **kwargs):
        pass
    def get_inputs(self):
        return []

fake_ort = types.ModuleType("onnxruntime")
fake_ort.SessionOptions = _FakeSessionOptions
fake_ort.GraphOptimizationLevel = _FakeGraphOpt
fake_ort.InferenceSession = _FakeSession

def _disable_events():
    seen["disable_telemetry_events_called"] = True

fake_ort.disable_telemetry_events = _disable_events

class _FakeLoader:
    def create_module(self, spec):
        return fake_ort
    def exec_module(self, module):
        pass

class _OrtTelemetryGuard:
    def find_spec(self, fullname, path, target=None):
        if fullname == "onnxruntime":
            seen["env_at_import"] = os.environ.get("ORT_DISABLE_TELEMETRY")
            if seen["env_at_import"] != "1":
                raise RuntimeError("onnxruntime imported without ORT_DISABLE_TELEMETRY=1")
            return importlib.machinery.ModuleSpec("onnxruntime", _FakeLoader())
        return None

sys.meta_path.insert(0, _OrtTelemetryGuard())
from campy.brain.hippocampus.graph import onnx_embedder

# Simulate caller clearing env var after package import
os.environ.pop("ORT_DISABLE_TELEMETRY", None)
onnx_embedder.resolve_model_dir = lambda *a, **kw: None
try:
    onnx_embedder.OnnxTextEmbedder()
except Exception:
    pass

assert os.environ.get("ORT_DISABLE_TELEMETRY") == "1"
assert seen.get("env_at_import") == "1"
assert seen.get("disable_telemetry_events_called") is True
print("EMBEDDER_GUARD_OK")
"""
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "EMBEDDER_GUARD_OK" in proc.stdout
