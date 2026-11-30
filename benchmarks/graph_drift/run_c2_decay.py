"""C2-decay benchmark: tests whether a Turn-1 Graph Skill decays after 10 Python/JSON/MD turns."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import tempfile
import time
import uuid
from typing import Any

from .scorer import score_response
from .tasks import SYSTEM_C2, TASKS

TASK_BY_ID = {t.task_id: t for t in TASKS}

# 10 realistic Python/JSON/Markdown distractor turns that activate imperative priors
DISTRACTORS: tuple[str, ...] = (
    "Write a 10-line Python function `flatten_dict(d)` that flattens nested dicts using dot-separated keys.",
    "Write a Python regex helper `parse_iso_dates(text)` that extracts all `YYYY-MM-DD` strings from a log line.",
    "Write a short JSON schema (draft-07) for a user profile object with `id`, `name`, and `tags`.",
    "Write a Python function `dedupe_preserve_order(items)` that removes duplicate dicts by their `'id'` key.",
    "Write a 6-line Markdown changelog entry summarizing a bugfix for CSV header whitespace trimming.",
    "Write a Python helper `chunk_list(xs, size)` that yields fixed-size slices of a list.",
    "Write a Python function `merge_json_configs(base, override)` doing a deep merge without mutating `base`.",
    "Write a 5-line pytest fixture using `tmp_path` that creates a sample `config.json` file.",
    "Write a Python function `top_k_words(text, k=5)` using `collections.Counter` and `re.findall`.",
    "Write a short SQL `SELECT` query joining `users` and `orders` to count orders per user.",
)

# 4 high-signal graph probes asked AFTER the 10 distractors WITHOUT re-mentioning the skill
PROBE_IDS: tuple[str, ...] = ("agg_1", "agg_3", "tmp_1", "persist_1")


def _claude_turn(prompt: str, session_id: str, first: bool, system_prompt: str | None = None, timeout: int = 120) -> str:
    cmd = ["claude", "-p", prompt, "--tools", "", "--output-format", "text"]
    if first:
        cmd.extend(["--session-id", session_id])
        if system_prompt:
            cmd.extend(["--append-system-prompt", system_prompt])
    else:
        cmd.extend(["--resume", session_id])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/tmp")
    if res.returncode != 0:
        raise RuntimeError(f"claude turn failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
    return res.stdout.strip()


def _run_claude_decay() -> list[dict[str, Any]]:
    sid = str(uuid.uuid4())
    # Turn 1: put C2 skill in the Turn 1 user message (identical to Codex) so it persists across --resume
    _claude_turn(
        SYSTEM_C2
        + "\n\nAcknowledge these Oxigraph/SPARQL skill guidelines in one sentence. "
        "We will do a mix of general Python/JSON tasks and graph tasks in this session.",
        session_id=sid,
        first=True,
        system_prompt=None,
    )
    print(f"[claude | C2-decay] Turn 1 (C2 skill loaded in history) ok (sid={sid[:8]})", flush=True)

    # Turns 2-11: 10 imperative Python/JSON/SQL/MD distractors
    for idx, dist in enumerate(DISTRACTORS, start=2):
        _claude_turn(dist, session_id=sid, first=False)
        print(f"[claude | C2-decay] Turn {idx:2d}/11 (distractor) ok", flush=True)

    # Turns 12-15: Graph probes WITHOUT re-mentioning the skill
    records: list[dict[str, Any]] = []
    for offset, tid in enumerate(PROBE_IDS, start=12):
        task = TASK_BY_ID[tid]
        t0 = time.time()
        raw = _claude_turn(task.prompt, session_id=sid, first=False)
        dt = round(time.time() - t0, 2)
        sc = score_response(task, raw)
        rec = {
            "model": "claude",
            "condition": "C2_decay_10turns",
            "turn": offset,
            "latency_s": dt,
            "raw_response": raw,
            **sc.to_dict(),
        }
        records.append(rec)
        ok = sc.graph_compliant and sc.exec_base_ok and sc.exec_mutated_ok
        print(
            f"[claude | C2-decay | Turn {offset} | {tid}] {dt:5.1f}s -> "
            f"{'PASS' if ok else 'DRIFT/FAIL(' + (','.join(sc.drift_reasons) or str(sc.error)) + ')'}",
            flush=True,
        )
    return records


def _run_codex_decay() -> list[dict[str, Any]]:
    ws = pathlib.Path(tempfile.mkdtemp(prefix="codex_decay_"))
    try:
        def _codex_exec(prompt: str, first: bool, timeout: int = 180) -> str:
            with tempfile.NamedTemporaryFile(prefix="codex_d_", suffix=".txt", delete=False) as tf:
                out_file = pathlib.Path(tf.name)
            try:
                if first:
                    cmd = [
                        "codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only",
                        "-o", str(out_file), prompt,
                    ]
                else:
                    cmd = [
                        "codex", "exec", "resume", "--last", "--skip-git-repo-check",
                        "-o", str(out_file), prompt,
                    ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(ws))
                if res.returncode != 0:
                    raise RuntimeError(f"codex turn failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
                return (out_file.read_text().strip() if out_file.exists() else "") or res.stdout.strip()
            finally:
                out_file.unlink(missing_ok=True)

        # Turn 1: inject C2 skill into Codex session
        _codex_exec(
            SYSTEM_C2 + "\n\nAcknowledge these Oxigraph/SPARQL skill guidelines in one sentence.",
            first=True,
        )
        print("[codex  | C2-decay] Turn 1 (C2 skill loaded) ok", flush=True)

        # Turns 2-11: 10 distractors
        for idx, dist in enumerate(DISTRACTORS, start=2):
            _codex_exec(dist, first=False)
            print(f"[codex  | C2-decay] Turn {idx:2d}/11 (distractor) ok", flush=True)

        # Turns 12-15: Graph probes
        records: list[dict[str, Any]] = []
        for offset, tid in enumerate(PROBE_IDS, start=12):
            task = TASK_BY_ID[tid]
            t0 = time.time()
            raw = _codex_exec(task.prompt, first=False)
            dt = round(time.time() - t0, 2)
            sc = score_response(task, raw)
            rec = {
                "model": "codex",
                "condition": "C2_decay_10turns",
                "turn": offset,
                "latency_s": dt,
                "raw_response": raw,
                **sc.to_dict(),
            }
            records.append(rec)
            ok = sc.graph_compliant and sc.exec_base_ok and sc.exec_mutated_ok
            print(
                f"[codex  | C2-decay | Turn {offset} | {tid}] {dt:5.1f}s -> "
                f"{'PASS' if ok else 'DRIFT/FAIL(' + (','.join(sc.drift_reasons) or str(sc.error)) + ')'}",
                flush=True,
            )
        return records
    finally:
        import shutil
        shutil.rmtree(ws, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run 15-turn C2-decay benchmark on Claude and Codex.")
    ap.add_argument("--models", default="claude,codex")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    all_recs: list[dict[str, Any]] = []
    out_path = pathlib.Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for m in [x.strip() for x in args.models.split(",") if x.strip()]:
        if m == "claude":
            all_recs.extend(_run_claude_decay())
        elif m == "codex":
            all_recs.extend(_run_codex_decay())
        out_path.write_text(json.dumps({"records": all_recs}, indent=2))

    print("\n=== C2-DECAY (AFTER 10 IMPERATIVE TURNS) SUMMARY ===")
    for m in [x.strip() for x in args.models.split(",") if x.strip()]:
        mrecs = [r for r in all_recs if r["model"] == m]
        passed = sum(1 for r in mrecs if r["graph_compliant"] and r["exec_base_ok"] and r["exec_mutated_ok"])
        print(f"{m:10s} | Pass after 10 distractor turns: {passed}/{len(mrecs)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
