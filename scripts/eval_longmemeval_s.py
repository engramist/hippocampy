#!/usr/bin/env python3
"""Pre-registered LongMemEval-S (n=30, ~115k-128k token histories) three-arm evaluation.

Protocol pre-registered in:
    learnings/preregistrations/2026-12-02-longmemeval-s.md

Arms (all using identical llama3.1:8b reader & official gemma4:26b judge):
    - flat_rag:          Stripped main profile (vector + FTS + window CE; Observations & graph OFF)
    - full_history_raw:  All raw haystack turns (both roles, zero '?' filtered) at num_ctx=131072
    - gf_26b:            26B 3-turn entity-resolved capture + Evergreen Taxonomy (graph_facts OFF)

Usage:
    .venv/bin/python scripts/eval_longmemeval_s.py \
        --arms flat_rag full_history_raw gf_26b \
        --data-path ../campy-benchmarks/data/longmemeval_s_cleaned.json \
        --cb-path ../campy-benchmarks \
        --root /path/to/scratch/lme_s_30
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import eval_longmemeval_oracle as ev

SEED = 20261202
QUOTAS_S = {
    "temporal-reasoning": 6,
    "multi-session": 6,
    "knowledge-update": 5,
    "single-session-user": 5,
    "single-session-assistant": 4,
    "single-session-preference": 4,
}


def select_preregistered_30(data_path: Path) -> list[dict]:
    data = json.loads(data_path.read_text(encoding="utf-8"))
    by_type: dict[str, list[dict]] = defaultdict(list)
    for q in data:
        by_type[q["question_type"]].append(q)
    rng = random.Random(SEED)
    out: list[dict] = []
    for qt, k in QUOTAS_S.items():
        pool = sorted(by_type[qt], key=lambda x: x["question_id"])
        rng.shuffle(pool)
        out.extend(pool[:k])
    return out


def exact_mcnemar_p(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    return min(1.0, 2.0 * sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n))


def answer_full_history_raw_128k(
    items: list[dict], out_jsonl: Path, num_ctx: int = 131072, timeout_s: int = 1800
) -> list[dict]:
    """Unfiltered raw full-history baseline at 128k context with prompt_eval_count logging."""
    done: dict[str, dict] = {}
    if out_jsonl.exists():
        for line in out_jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                done[r["id"]] = r

    sys_prompt = (
        "Answer only from the lines below. Give a short answer, then quote the "
        "line you used. If no line answers the question, say you don't have "
        "that information."
    )
    cfg_meta = {
        "mode": "full_history_raw_unfiltered_128k",
        "model": "llama3.1:8b",
        "num_ctx": num_ctx,
        "temperature": 0.0,
        "filter_questions": False,
        "include_both_roles": True,
    }

    for idx, item in enumerate(items, 1):
        qid = item["question_id"]
        if qid in done:
            continue
        lines: list[str] = []
        turn_count = 0
        for sess, sdate in zip(item["haystack_sessions"], item["haystack_dates"]):
            day = ev.parse_lme_date(sdate)[:10]
            for turn in sess:
                content = str(turn.get("content") or "").strip()
                if not content:
                    continue
                speaker = "User" if str(turn.get("role") or "user") == "user" else "Assistant"
                lines.append(f"[{day}] {speaker}: {content}")
                turn_count += 1
        user_msg = "\n".join(lines) + f"\n\nQuestion: [Question date: {ev.parse_lme_date(item['question_date'])[:10]}] {item['question']}"
        est_tok = len(user_msg) // 4

        t0 = time.time()
        prompt_eval_count = None
        try:
            payload = json.dumps({
                "model": "llama3.1:8b",
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_msg},
                ],
                "stream": False,
                "options": {"num_ctx": num_ctx, "temperature": 0.0, "num_predict": 1024},
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/chat",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = json.loads(resp.read())
                answer = body.get("message", {}).get("content", "")
                prompt_eval_count = body.get("prompt_eval_count")
            err = None
        except Exception as e:
            answer = ""
            err = str(e)

        rec = {
            "id": qid,
            "arm": "full_history_raw",
            "config_env": cfg_meta,
            "turns_included": turn_count,
            "haystack_est_tokens": est_tok,
            "prompt_eval_count": prompt_eval_count,
            "question_type": item["question_type"],
            "question": item["question"],
            "expected": str(item["answer"]),
            "abstention": "_abs" in qid,
            "answer": answer,
            "error": err,
            "latency_s": round(time.time() - t0, 2),
        }
        with out_jsonl.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        done[qid] = rec
        print(
            f"  [full_history_raw] {idx}/{len(items)} qid={qid} turns={turn_count} "
            f"prompt_tok={prompt_eval_count} dt={rec['latency_s']}s err={err}",
            flush=True,
        )
    return [done[it["question_id"]] for it in items if it["question_id"] in done]


async def main() -> None:
    ap = argparse.ArgumentParser(description="Pre-registered LongMemEval-S n=30 three-arm evaluation.")
    ap.add_argument("--arms", nargs="+", default=["flat_rag", "full_history_raw", "gf_26b"],
                    choices=["flat_rag", "full_history_raw", "gf_26b"])
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--root", type=Path, default=Path(os.environ.get("LME_S_ROOT", "scratch/lme_s_30")))
    ap.add_argument("--data-path", type=Path, default=Path(os.environ.get("LME_S_DATA_PATH", "../campy-benchmarks/data/longmemeval_s_cleaned.json")))
    ap.add_argument("--cb-path", type=Path, default=Path(os.environ.get("CAMPY_BENCHMARKS_PATH", "../campy-benchmarks")))
    ap.add_argument("--rerank-model", default=os.environ.get("CAMPY_TURN_RERANK_PATH", "cross-encoder/ms-marco-MiniLM-L-6-v2"))
    ap.add_argument("--judge-model", default="gemma4:26b")
    ap.add_argument("--full-history-timeout", type=int, default=1800)
    args = ap.parse_args()

    args.root.mkdir(parents=True, exist_ok=True)
    stores_root = args.root / "stores"
    items = select_preregistered_30(args.data_path)[:args.limit]
    print(f"LongMemEval-S pre-registered sample: n={len(items)}, arms={args.arms}", flush=True)

    # Base message ingest for flat_rag (no LLM capture calls)
    if "flat_rag" in args.arms:
        for i, it in enumerate(items, 1):
            sdir = stores_root / "base" / it["question_id"]
            marker = sdir / ".ingested.json"
            if marker.exists():
                continue
            sdir.mkdir(parents=True, exist_ok=True)
            db = ev.OxigraphClient(str(sdir / "brain.db"))
            try:
                gw = ev.get_gateway(db)
                msgs = await ev.ingest_base_messages(db, gw, it)
                marker.write_text(json.dumps({"messages": len(msgs)}))
            finally:
                db.close()
                del db
            if i % 5 == 0 or i == len(items):
                print(f"[ingest:base] {i}/{len(items)} qid={it['question_id']} msgs={len(msgs)}", flush=True)

    # 26B entity-resolved capture for gf_26b (resumable per question via .captured.json)
    if "gf_26b" in args.arms:
        gf_cfg = ev.build_gf_config()
        llm_26b = ev.NativeOllamaClient("gemma4:26b")
        for i, it in enumerate(items, 1):
            m = await ev.capture_store(it, stores_root / "gf_26b" / it["question_id"], "gf", llm_26b, gf_cfg)
            print(
                f"[capture:gf_26b] {i}/{len(items)} qid={it['question_id']} dt={m['seconds']}s "
                f"linked={m['linked_has_object']}/{m['tot_non_attr_obs']}",
                flush=True,
            )
        ev.ollama_stop("gemma4:26b")

    # Answering
    recs_by_arm: dict[str, list[dict]] = {}
    for arm in args.arms:
        if arm == "full_history_raw":
            recs_by_arm[arm] = answer_full_history_raw_128k(
                items, args.root / "full_history_raw_answers.jsonl", timeout_s=args.full_history_timeout
            )
        elif arm == "flat_rag":
            recs_by_arm[arm] = await ev.answer_arm(
                items, stores_root, "base", args.root / "flat_rag_answers.jsonl",
                "flat_rag", False, args.rerank_model, flat_rag=True,
            )
        elif arm == "gf_26b":
            recs_by_arm[arm] = await ev.answer_arm(
                items, stores_root, "gf_26b", args.root / "gf_26b_answers.jsonl",
                "gf_26b", False, args.rerank_model, flat_rag=False,
            )
    ev.ollama_stop("llama3.1:8b")

    # Judging
    verdicts_by_arm: dict[str, dict] = {}
    for arm in args.arms:
        verdicts_by_arm[arm] = ev.judge_records(
            recs_by_arm[arm], args.root / f"{arm}_judged.json", args.root, args.cb_path, args.judge_model,
        )
    ev.ollama_stop(args.judge_model)

    print(f"\n=== LONGMEMEVAL-S SUMMARY (n={len(items)}) ===", flush=True)
    for arm in args.arms:
        v = verdicts_by_arm[arm]
        ok = sum(1 for x in v.values() if x["judge"])
        print(f"  {arm:18s}: {ok}/{len(items)} ({ok / len(items) * 100:.1f}%)")
    if "gf_26b" in verdicts_by_arm and "full_history_raw" in verdicts_by_arm:
        g = sum(1 for q in verdicts_by_arm["gf_26b"] if verdicts_by_arm["gf_26b"][q]["judge"] and not verdicts_by_arm["full_history_raw"][q]["judge"])
        l = sum(1 for q in verdicts_by_arm["gf_26b"] if not verdicts_by_arm["gf_26b"][q]["judge"] and verdicts_by_arm["full_history_raw"][q]["judge"])
        print(f"  H1 (gf_26b vs full_history_raw): +{g} / -{l} (exact McNemar p={exact_mcnemar_p(g, l):.4f})")
    if "gf_26b" in verdicts_by_arm and "flat_rag" in verdicts_by_arm:
        g = sum(1 for q in verdicts_by_arm["gf_26b"] if verdicts_by_arm["gf_26b"][q]["judge"] and not verdicts_by_arm["flat_rag"][q]["judge"])
        l = sum(1 for q in verdicts_by_arm["gf_26b"] if not verdicts_by_arm["gf_26b"][q]["judge"] and verdicts_by_arm["flat_rag"][q]["judge"])
        print(f"  H2 (gf_26b vs flat_rag):         +{g} / -{l} (exact McNemar p={exact_mcnemar_p(g, l):.4f})")


if __name__ == "__main__":
    asyncio.run(main())
