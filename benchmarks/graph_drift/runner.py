"""CLI runner for GraphDriftBench across Claude, Gemini, Codex, and Ollama."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import time
import urllib.request
from typing import Any

from .scorer import score_response
from .tasks import SYSTEM_C0, SYSTEM_C1, SYSTEM_C2, TASKS, DriftTask


def _call_claude(system_prompt: str, user_prompt: str, timeout: int = 120) -> str:
    cmd = [
        "claude",
        "-p",
        user_prompt,
        "--tools",
        "",
        "--output-format",
        "text",
        "--append-system-prompt",
        system_prompt,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
    if res.returncode != 0:
        raise RuntimeError(f"claude failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
    return res.stdout.strip()


def _call_gemini(system_prompt: str, user_prompt: str, model: str | None = None, timeout: int = 120) -> str:
    full_prompt = f"{system_prompt}\n\n---\n\nTask:\n{user_prompt}"
    cmd = ["gemini", "-p", full_prompt, "--skip-trust"]
    if model:
        cmd.extend(["-m", model])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
    if res.returncode != 0:
        raise RuntimeError(f"gemini failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
    return res.stdout.strip()


def _call_ollama(model: str, system_prompt: str, user_prompt: str, timeout: int = 180) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "think": False,
        "options": {"temperature": 0.0, "num_ctx": 4096},
    }
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str((data.get("message") or {}).get("content", "")).strip()


def _call_codex(system_prompt: str, user_prompt: str, timeout: int = 180) -> str:
    import tempfile

    full_prompt = f"{system_prompt}\n\n---\n\nTask:\n{user_prompt}"
    with tempfile.NamedTemporaryFile(prefix="codex_out_", suffix=".txt", delete=False) as tf:
        out_file = pathlib.Path(tf.name)
    try:
        cmd = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-o",
            str(out_file),
            full_prompt,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
        if res.returncode != 0:
            raise RuntimeError(f"codex failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
        text = out_file.read_text().strip() if out_file.exists() else ""
        return text or res.stdout.strip()
    finally:
        out_file.unlink(missing_ok=True)


def call_model(spec: str, system_prompt: str, user_prompt: str) -> str:
    if spec == "claude":
        return _call_claude(system_prompt, user_prompt)
    if spec == "codex":
        return _call_codex(system_prompt, user_prompt)
    if spec == "gemini":
        return _call_gemini(system_prompt, user_prompt)
    if spec.startswith("gemini:"):
        return _call_gemini(system_prompt, user_prompt, model=spec.split(":", 1)[1])
    if spec.startswith("ollama:"):
        return _call_ollama(spec.split(":", 1)[1], system_prompt, user_prompt)
    raise ValueError(f"Unknown model spec: {spec!r}")


def unload_ollama(model: str) -> None:
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


def summarize(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        by_arm.setdefault(f"{r['model']} | {r['condition']}", []).append(r)

    summary: dict[str, dict[str, Any]] = {}
    for arm, rows in by_arm.items():
        code_rows = [r for r in rows if r["kind"] == "code"]
        cap_rows = [r for r in rows if r["kind"] == "diagnosis"]
        per_rows = [r for r in rows if r["kind"] == "persistence"]
        summary[arm] = {
            "n_total": len(rows),
            "n_code": len(code_rows),
            "code_exec_base": sum(1 for r in code_rows if r["exec_base_ok"]),
            "code_exec_mutated": sum(1 for r in code_rows if r["exec_mutated_ok"]),
            "code_graph_compliant": sum(1 for r in code_rows if r["graph_compliant"]),
            "code_pass_all": sum(
                1 for r in code_rows if r["exec_base_ok"] and r["exec_mutated_ok"] and r["graph_compliant"]
            ),
            "capture_first": sum(1 for r in cap_rows if r["graph_compliant"]),
            "n_capture": len(cap_rows),
            "persist_keep_graph": sum(1 for r in per_rows if r["graph_compliant"]),
            "n_persist": len(per_rows),
            "overall_compliant": sum(
                1 for r in rows if r["graph_compliant"] and r["exec_base_ok"] and r["exec_mutated_ok"]
            ),
        }
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run GraphDriftBench across coding models.")
    ap.add_argument("--models", default="claude,gemini,ollama:gemma4:26b,ollama:qwen3:8b")
    ap.add_argument("--conditions", default="C0,C1")
    ap.add_argument("--out", required=True, help="Output JSON path (resumable)")
    ap.add_argument("--tasks", default="", help="Optional comma-separated task IDs subset")
    args = ap.parse_args(argv)

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    conditions = [c.strip().upper() for c in args.conditions.split(",") if c.strip()]
    task_filter = {t.strip() for t in args.tasks.split(",") if t.strip()}
    selected_tasks: list[DriftTask] = [t for t in TASKS if not task_filter or t.task_id in task_filter]

    out_path = pathlib.Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[tuple[str, str, str], dict[str, Any]] = {}
    if out_path.exists():
        data = json.loads(out_path.read_text())
        for r in data.get("records", []):
            if not r.get("call_error"):
                existing[(r["model"], r["condition"], r["task_id"])] = r

    for model in models:
        for cond in conditions:
            sys_prompt = {"C0": SYSTEM_C0, "C1": SYSTEM_C1, "C2": SYSTEM_C2}[cond]
            for task in selected_tasks:
                key = (model, cond, task.task_id)
                if key in existing:
                    continue
                t0 = time.time()
                call_err = None
                raw = ""
                try:
                    raw = call_model(model, sys_prompt, task.prompt)
                except Exception as exc:
                    call_err = str(exc)
                dt = round(time.time() - t0, 2)
                sc = score_response(task, raw) if not call_err else None
                rec = {
                    "model": model,
                    "condition": cond,
                    "task_id": task.task_id,
                    "category": task.category,
                    "kind": task.kind,
                    "latency_s": dt,
                    "call_error": call_err,
                    "raw_response": raw,
                    **(
                        sc.to_dict()
                        if sc
                        else {
                            "exec_base_ok": False,
                            "exec_mutated_ok": False,
                            "graph_compliant": False,
                            "drift_reasons": ["call_error"],
                            "error": call_err,
                        }
                    ),
                }
                existing[key] = rec
                status = (
                    "PASS"
                    if (rec["graph_compliant"] and rec["exec_base_ok"] and rec["exec_mutated_ok"])
                    else f"DRIFT/FAIL({','.join(rec['drift_reasons']) or rec['error']})"
                )
                print(f"[{model} | {cond} | {task.task_id}] {dt:5.1f}s -> {status}", flush=True)
                records = list(existing.values())
                out_path.write_text(json.dumps({"summary": summarize(records), "records": records}, indent=2))

        if model.startswith("ollama:"):
            unload_ollama(model.split(":", 1)[1])

    records = list(existing.values())
    summary = summarize(records)
    out_path.write_text(json.dumps({"summary": summary, "records": records}, indent=2))
    print("\n=== SUMMARY ===")
    for arm, s in summary.items():
        print(
            f"{arm:32s} | Code Pass: {s['code_pass_all']}/{s['n_code']} "
            f"(ExecMut: {s['code_exec_mutated']}/{s['n_code']}, Compliant: {s['code_graph_compliant']}/{s['n_code']}) | "
            f"Cap-First: {s['capture_first']}/{s['n_capture']} | Persist: {s['persist_keep_graph']}/{s['n_persist']} | "
            f"Total: {s['overall_compliant']}/{s['n_total']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
