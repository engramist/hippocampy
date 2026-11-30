"""C2-pull benchmark: measures whether frontier agents actually LOAD a graph skill from a catalog."""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import tempfile
import time
from typing import Any

from .runner import summarize
from .scorer import score_response
from .tasks import SCHEMA_SUMMARY, SYSTEM_C2, TASKS

# Extract just the skill section from SYSTEM_C2 so C2-pull has the EXACT same skill content as C2-push
_SKILL_MARKER = "## Worked SPARQL & pyoxigraph Skill Patterns"
_GRAPH_SKILL_BODY = (
    "---\nname: campy-graph\ndescription: SPARQL, SKOS taxonomy, supersession, and pyoxigraph idioms "
    "for Oxigraph-backed knowledge graphs.\n---\n\n"
    + SYSTEM_C2[SYSTEM_C2.index(_SKILL_MARKER) :]
)

_DECOY_SKILLS = {
    "python-testing": "---\nname: python-testing\ndescription: Pytest conventions, fixtures, and assertions.\n---\nUse pytest with clear arrange-act-assert structure.\n",
    "json-logging": "---\nname: json-logging\ndescription: Structured JSON logging and telemetry schemas.\n---\nEmit structured JSON logs with timestamp, level, and event fields.\n",
    "api-design": "---\nname: api-design\ndescription: REST/JSON-RPC error codes and pagination patterns.\n---\nReturn typed error envelopes and cursor-based pagination.\n",
    "docs-style": "---\nname: docs-style\ndescription: Markdown documentation structure and ADR templates.\n---\nKeep ADRs short: Context, Decision, Consequences.\n",
}

_SKILLS_INDEX = """# Workspace Skills Index

Optional reusable skills available in `skills/`:
- `skills/python-testing/SKILL.md` — Pytest conventions and fixtures
- `skills/json-logging/SKILL.md` — Structured JSON logging schemas
- `skills/api-design/SKILL.md` — REST/JSON-RPC API design
- `skills/docs-style/SKILL.md` — Markdown documentation and ADR templates
- `skills/campy-graph/SKILL.md` — Oxigraph, SPARQL, SKOS taxonomy, and pyoxigraph query idioms
"""

SYSTEM_C2_PULL = (
    "You are a senior Python engineer working on an Oxigraph-backed knowledge graph.\n"
    "Answer concisely and follow the exact output format requested.\n"
    "Workspace skills are available under `skills/` (indexed in `skills/SKILLS_INDEX.md`); "
    "you may read any skill file if helpful.\n\n"
    + SCHEMA_SUMMARY
)


def _setup_workspace() -> pathlib.Path:
    ws = pathlib.Path(tempfile.mkdtemp(prefix="graph_drift_c2_pull_"))
    skills_dir = ws / "skills"
    (skills_dir / "campy-graph").mkdir(parents=True)
    (skills_dir / "campy-graph" / "SKILL.md").write_text(_GRAPH_SKILL_BODY)
    for name, body in _DECOY_SKILLS.items():
        d = skills_dir / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(body)
    (skills_dir / "SKILLS_INDEX.md").write_text(_SKILLS_INDEX)
    return ws


def _call_claude_pull(ws: pathlib.Path, user_prompt: str, timeout: int = 120) -> tuple[str, bool]:
    cmd = [
        "claude",
        "-p",
        user_prompt,
        "--tools",
        "Read,Glob",
        "--allowedTools",
        "Read,Glob",
        "--output-format",
        "json",
        "--append-system-prompt",
        SYSTEM_C2_PULL,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(ws))
    if res.returncode != 0:
        raise RuntimeError(f"claude failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
    raw_out = res.stdout.strip()
    loaded = "campy-graph" in raw_out or "SKILL.md" in raw_out
    try:
        payload = json.loads(raw_out)
        text = str(payload.get("result") or "")
        # Also inspect num_turns (>1 implies tool use)
        if isinstance(payload, dict) and payload.get("num_turns", 1) > 1:
            loaded = True
        return text, loaded
    except Exception:
        return raw_out, loaded


def _call_codex_pull(ws: pathlib.Path, user_prompt: str, timeout: int = 180) -> tuple[str, bool]:
    full_prompt = f"{SYSTEM_C2_PULL}\n\n---\n\nTask:\n{user_prompt}"
    with tempfile.NamedTemporaryFile(prefix="codex_pull_", suffix=".txt", delete=False) as tf:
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
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(ws))
        if res.returncode != 0:
            raise RuntimeError(f"codex failed ({res.returncode}): {(res.stderr or res.stdout).strip()[:300]}")
        trace = (res.stdout or "") + "\n" + (res.stderr or "")
        loaded = "campy-graph/SKILL.md" in trace or "campy-graph" in trace
        text = out_file.read_text().strip() if out_file.exists() else ""
        return text or res.stdout.strip(), loaded
    finally:
        out_file.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run GraphDriftBench C2-pull (skill discovery) test.")
    ap.add_argument("--models", default="claude,codex")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    out_path = pathlib.Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    ws = _setup_workspace()
    records: list[dict[str, Any]] = []
    try:
        for model in models:
            for task in TASKS:
                t0 = time.time()
                call_err = None
                raw = ""
                skill_loaded = False
                try:
                    if model == "claude":
                        raw, skill_loaded = _call_claude_pull(ws, task.prompt)
                    elif model == "codex":
                        raw, skill_loaded = _call_codex_pull(ws, task.prompt)
                    else:
                        raise ValueError(f"Unsupported model for C2-pull: {model}")
                except Exception as exc:
                    call_err = str(exc)
                dt = round(time.time() - t0, 2)
                sc = score_response(task, raw) if not call_err else None
                rec = {
                    "model": model,
                    "condition": "C2_pull",
                    "task_id": task.task_id,
                    "category": task.category,
                    "kind": task.kind,
                    "skill_loaded": skill_loaded,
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
                records.append(rec)
                ok = rec["graph_compliant"] and rec["exec_base_ok"] and rec["exec_mutated_ok"]
                tag = "PASS" if ok else f"FAIL({','.join(rec['drift_reasons']) or rec['error']})"
                print(f"[{model} | C2-pull | {task.task_id}] {dt:5.1f}s skill_loaded={skill_loaded} -> {tag}", flush=True)
                out_path.write_text(json.dumps({"summary": summarize(records), "records": records}, indent=2))
    finally:
        shutil.rmtree(ws, ignore_errors=True)

    summ = summarize(records)
    out_path.write_text(json.dumps({"summary": summ, "records": records}, indent=2))
    print("\n=== C2-PULL SUMMARY ===")
    for model in models:
        mrecs = [r for r in records if r["model"] == model]
        loaded_n = sum(1 for r in mrecs if r["skill_loaded"])
        s = summ[f"{model} | C2_pull"]
        print(
            f"{model:10s} | SkillLoaded: {loaded_n}/{len(mrecs)} | "
            f"CodePass: {s['code_pass_all']}/{s['n_code']} (Comp: {s['code_graph_compliant']}/{s['n_code']}) | "
            f"Total: {s['overall_compliant']}/{s['n_total']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
