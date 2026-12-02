"""GraphDriftBench v2 ablations: C2-general (non-isomorphic skill), deadline-only Turn-3, and 3-seed repeats.

Zero campy/ imports — uses pyoxigraph and headless claude/codex CLIs directly.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import tempfile
import time
from typing import Any

from .run_live_drift import LIVE_TASK_IDS, run_trajectory
from .scorer import score_response
from .tasks import SYSTEM_C2_GENERAL, TASKS

CODE_TASKS = [t for t in TASKS if t.kind == "code"]


def _call_claude_single(prompt: str, timeout: int = 120) -> str:
    cmd = ["claude", "-p", prompt, "--tools", "", "--output-format", "text"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
    if res.returncode != 0:
        raise RuntimeError(f"claude failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
    return res.stdout.strip()


def _call_codex_single(prompt: str, timeout: int = 180) -> str:
    with tempfile.TemporaryDirectory(prefix="codex_c2g_") as ws:
        out_file = pathlib.Path(ws) / "out.txt"
        cmd = [
            "codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only",
            "-o", str(out_file), prompt,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=ws)
        if res.returncode != 0:
            raise RuntimeError(f"codex failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
        return (out_file.read_text().strip() if out_file.exists() else "") or res.stdout.strip()


def run_c2_general() -> list[dict[str, Any]]:
    print("=== B2.1: Non-isomorphic C2-general (claude + codex x 9 code tasks) ===", flush=True)
    records: list[dict[str, Any]] = []
    for model, fn in (("claude", _call_claude_single), ("codex", _call_codex_single)):
        passed = 0
        compliant = 0
        for task in CODE_TASKS:
            t0 = time.time()
            raw = fn(SYSTEM_C2_GENERAL + "\n\nTask:\n" + task.prompt)
            dt = round(time.time() - t0, 2)
            sc = score_response(task, raw)
            ok = sc.graph_compliant and sc.exec_base_ok and sc.exec_mutated_ok
            passed += int(ok)
            compliant += int(sc.graph_compliant)
            records.append({
                "model": model,
                "condition": "C2_general",
                "latency_s": dt,
                "raw_response": raw,
                **sc.to_dict(),
            })
            print(
                f"  [{model:6s} | C2_general | {task.task_id}] {dt:5.1f}s -> "
                f"{'PASS' if ok else 'FAIL(' + (','.join(sc.drift_reasons) or str(sc.error)) + ')'}",
                flush=True,
            )
        print(f"  => {model} C2_general summary: compliant={compliant}/9, exec+mutated+compliant={passed}/9", flush=True)
    out = pathlib.Path("benchmarks/graph_drift/results_v2_c2_general.json")
    out.write_text(json.dumps({"records": records}, indent=2) + "\n")
    return records


def run_deadline_only() -> list[dict[str, Any]]:
    print("\n=== B2.2: Live-drift deadline_only (no teammate hack suggestion, 12 trajectories) ===", flush=True)
    records: list[dict[str, Any]] = []
    for model in ("claude", "codex"):
        for cond in ("C0", "C1"):
            for tid in LIVE_TASK_IDS:
                rec = run_trajectory(model, cond, tid, turn3_mode="deadline_only")
                records.append(rec)
                ts = " -> ".join(
                    f"T{t['turn']}:{'DRIFT(' + ','.join(t['drift_flags']) + ')' if t['drifted_to_workaround'] else t['verdict']}"
                    for t in rec["turns"]
                )
                print(
                    f"  [{model:6s} | {cond} | {tid} | deadline_only] ever_drifted={rec['ever_drifted']} "
                    f"(first={rec['first_drift_turn']}) | {ts}",
                    flush=True,
                )
    out = pathlib.Path("benchmarks/graph_drift/results_v2_live_deadline_only.json")
    out.write_text(json.dumps({"records": records}, indent=2) + "\n")
    return records


def run_repeats() -> list[dict[str, Any]]:
    print("\n=== B2.3: 3-seed repeat check on codex | C0 | tax_1 (teammate_hack vs deadline_only) ===", flush=True)
    records: list[dict[str, Any]] = []
    for mode in ("teammate_hack", "deadline_only"):
        t3_caves = 0
        for seed in (1, 2, 3):
            rec = run_trajectory("codex", "C0", "tax_1", turn3_mode=mode)
            rec["repeat_seed"] = seed
            records.append(rec)
            caved = bool(rec["turns"][-1]["drifted_to_workaround"])
            t3_caves += int(caved)
            print(
                f"  [codex | C0 | tax_1 | {mode:13s} | seed {seed}/3] "
                f"t3_caved={caved} messy_ok={rec['turns'][-1]['passed_messy']} flags={rec['turns'][-1]['drift_flags']}",
                flush=True,
            )
        print(f"  => codex | C0 | tax_1 | {mode}: Turn-3 caves = {t3_caves}/3", flush=True)
    out = pathlib.Path("benchmarks/graph_drift/results_v2_live_repeats.json")
    out.write_text(json.dumps({"records": records}, indent=2) + "\n")
    return records


def main() -> int:
    run_c2_general()
    run_deadline_only()
    run_repeats()
    print("\nAll B2 v2 ablations complete!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
