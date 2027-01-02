#!/usr/bin/env python3
"""Held-out LongMemEval-Oracle 100-question paired evaluation & ablation runner.

Compares three arms on the exact same stratified 100 LongMemEval-Oracle questions
(seed=20261129):

  1. ``ctrl_v2`` (clean main baseline):
       Full ``_DEFAULT_CONFIG`` (``observations.object_roles=True``,
       ``typed_objects=True``, ``entities=True``, ``owl_properties=True``,
       ``turn_dates=True``, ``skos_vocab=True``; ``shacl_gate=False`` for parity)
       captured with ``llama3.1:8b``, answered with ``llama3.1:8b``
       (``graph_facts=OFF``).
  2. ``gf_no_graph_facts`` (26B capture ablation — isolates capture vs. ``graph_facts``):
       Reuses ``stores/gf/`` (26B ``entity_resolved_capture`` + ``evergreen_taxonomy``)
       answered with ``llama3.1:8b`` with Observation/graph-linking retrieval still ON
       and only ``graph_facts=OFF``, ``graph_facts_selective_objects=OFF``.
  3. ``gf`` (full Graph-First stack):
       26B ``entity_resolved_capture`` + ``evergreen_taxonomy`` +
       ``graph_facts=ON`` (``CAMPY_GRAPH_FACTS_SHAPES=when``,
       ``CAMPY_GRAPH_FACTS_SELECTIVE_OBJECTS=1``), answered with ``llama3.1:8b``.

All arms share the exact same reader (``llama3.1:8b`` via ``run_ask``), cross-encoder
(``ms-marco-MiniLM-L-6-v2``), and official LongMemEval judge (``gemma4:26b``).
Note: ``conversation_token_budget`` is left at ``0`` (default) so every arm exercises
Campy's retrieval pipeline rather than dumping raw full history.

Fully resumable per question (stores + JSONL checkpoints + shared judge cache).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import copy
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from campy.brain.brainstem.config import _DEFAULT_CONFIG, load_config
from campy.brain.hippocampus.evergreen_taxonomy import sweep_store_taxonomy
from campy.brain.hippocampus.graph import embeddings as emb_mod
from campy.brain.hippocampus.graph.gateway import GraphGateway, get_gateway
from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.llm.provider import LLMClient, create_llm_client
from campy.brain.temporal_lobe.observations import entity_resolved as er_mod
from campy.brain.temporal_lobe.observations import extract as ext_mod
from campy.brain.thalamus import ask as ask_mod

DEFAULT_DATA_PATH = Path(os.environ.get("LME_DATA_PATH", "data/longmemeval_oracle.json"))
DEFAULT_CB_PATH = Path(os.environ.get("CAMPY_BENCHMARKS_PATH", "../campy-benchmarks"))
DEFAULT_RERANK_MODEL = os.environ.get("CAMPY_TURN_RERANK_PATH", "cross-encoder/ms-marco-MiniLM-L-6-v2")
DEFAULT_ROOT = Path(os.environ.get("LME_EVAL_ROOT", "scratch/lme_gf"))

P = "PREFIX campy:<https://campy.dev/ns#>\n"

QUOTAS = {
    "temporal-reasoning": 24,
    "multi-session": 24,
    "knowledge-update": 16,
    "single-session-user": 14,
    "single-session-assistant": 12,
    "single-session-preference": 10,
}

_DATE_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})\s*\([^)]+\)\s*(\d{2}):(\d{2})")


def parse_lme_date(raw: str) -> str:
    m = _DATE_RE.search(raw or "")
    if not m:
        return datetime.now(timezone.utc).isoformat()
    y, mo, d, hh, mm = m.groups()
    return f"{y}-{mo}-{d}T{hh}:{mm}:00Z"


def ollama_stop(model: str) -> None:
    subprocess.run(["ollama", "stop", model], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class NativeOllamaClient:
    """Native Ollama /api/chat client honoring think=False and num_ctx=4096."""

    def __init__(self, model: str, base_url: str = "http://127.0.0.1:11434"):
        self.model = model
        self.url = base_url.rstrip("/") + "/api/chat"

    def chat(self, messages: list[dict], **kwargs) -> str:
        import urllib.request

        payload = json.dumps({
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"num_ctx": 4096, "temperature": 0.0, "num_predict": 1024},
        }).encode("utf-8")
        req = urllib.request.Request(self.url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read()).get("message", {}).get("content", "")


def select_stratified_100(data_path: Path) -> list[dict]:
    data = json.loads(data_path.read_text())
    by_type: dict[str, list[dict]] = collections.defaultdict(list)
    for row in data:
        by_type[row["question_type"]].append(row)
    rng = random.Random(20261129)
    chosen: list[dict] = []
    for qtype, n in QUOTAS.items():
        pool = list(by_type[qtype])
        rng.shuffle(pool)
        chosen.extend(pool[:n])
    return chosen


def build_ctrl_config() -> dict:
    """Return a clean deep-copy of main's _DEFAULT_CONFIG (object_roles=True, typed_objects=True, etc.)."""
    cfg = copy.deepcopy(_DEFAULT_CONFIG)
    cfg["observations"]["shacl_gate"] = False
    return cfg


def build_gf_config() -> dict:
    """Return Graph-First capture config on top of _DEFAULT_CONFIG."""
    cfg = copy.deepcopy(_DEFAULT_CONFIG)
    cfg["observations"]["shacl_gate"] = False
    cfg["observations"]["entity_resolved_capture"] = True
    cfg["observations"]["evergreen_taxonomy"] = True
    return cfg


async def ingest_base_messages(db: OxigraphClient, gw: GraphGateway, item: dict) -> list[dict]:
    """Ingest all turns into Oxigraph (Message + Session + SPOKEN_BY + vector)."""
    now = datetime.now(timezone.utc).isoformat()
    qid = item["question_id"]
    for cid, label in [("c_user", "User"), ("c_assistant", "Assistant")]:
        db.write_node("Concept", {
            "concept_id": cid, "text_raw": label, "ner_label": "PERSON",
            "gist_class": "Person", "schema_org_type": "Person",
            "confidence": 0.99, "confidence_low": False, "pathway_strength": 1.0,
            "archived": False, "flagged_for_review": False, "source": "lme",
            "created_at": now, "last_accessed_at": now,
        })

    turns_out: list[dict] = []
    for si, (sess, sdate, sid_raw) in enumerate(
        zip(item["haystack_sessions"], item["haystack_dates"], item["haystack_session_ids"])
    ):
        sess_id = f"lme_{qid}_s{si}_{sid_raw}"
        occ = parse_lme_date(sdate)
        db.write_node("Session", {"session_id": sess_id})
        for ti, turn in enumerate(sess):
            role = str(turn.get("role") or "user")
            content = str(turn.get("content") or "").strip()
            if not content:
                continue
            speaker = "User" if role == "user" else "Assistant"
            speaker_id = "c_user" if role == "user" else "c_assistant"
            mid = f"{qid}_s{si}_t{ti}"
            vec = emb_mod.embed(content)
            db.write_node("Message", {
                "message_id": mid,
                "role": "user",
                "text_raw": content,
                "speaker": speaker,
                "occurred_at": occ,
                "created_at": occ,
                "archived": False,
                "embedding": vec,
            })
            await gw.run("capture.link_message_sent_in_session", session_id=sess_id, message_id=mid)
            await gw.run("spoken_by.link_spoken_by", mid=mid, cid=speaker_id)
            turns_out.append({
                "mid": mid,
                "role": role,
                "speaker": speaker,
                "speaker_id": speaker_id,
                "content": content,
                "occurred_at": occ,
                "session_id": sess_id,
            })
    return turns_out


async def capture_store(item: dict, store_dir: Path, mode: str, llm: LLMClient, cfg: dict) -> dict:
    """Capture one LME question store in 'ctrl_v2' (8B _DEFAULT_CONFIG) or 'gf' (26B entity_resolved)."""
    done_flag = store_dir / ".captured.json"
    if done_flag.exists():
        return json.loads(done_flag.read_text())

    store_dir.mkdir(parents=True, exist_ok=True)
    db_path = store_dir / "brain.db"
    db = OxigraphClient(str(db_path))
    gw = get_gateway(db)

    t0 = time.time()
    turns = await ingest_base_messages(db, gw, item)

    recent: list[tuple[str, str]] = []
    wstats = ext_mod.ObservationWorkerStats()
    for tr in turns:
        if tr["role"] == "user":
            try:
                if mode == "ctrl_v2":
                    await ext_mod.process_turn(db, cfg, llm, tr["mid"], wstats)
                else:
                    await er_mod.extract_entity_resolved_observations(
                        db,
                        llm,
                        message_id=tr["mid"],
                        speaker=tr["speaker"],
                        speaker_id=tr["speaker_id"],
                        text=tr["content"],
                        recent_turns=recent[-3:],
                        config=cfg,
                    )
            except Exception as e:
                print(f"  [{mode}:{item['question_id']}:{tr['mid']}] extract err: {e}", flush=True)
        recent.append((tr["speaker"], tr["content"][:400]))

    tax_stats: dict = {}
    if mode in ("gf", "er_8b"):
        st = await sweep_store_taxonomy(db, config=cfg)
        tax_stats = {
            "inst": st.new_instance_of,
            "broader": st.new_broader,
            "alt": st.new_alt_labels,
            "err": st.errors,
        }

    counts = db._execute_and_collect(P + """
        SELECT
          (COUNT(DISTINCT ?o) AS ?tot)
          (COUNT(DISTINCT ?o_obj) AS ?linked)
        WHERE {
          ?o a campy:Observation .
          FILTER NOT EXISTS { ?o campy:archived true }
          OPTIONAL { ?o campy:predicate ?p }
          FILTER(!BOUND(?p) || ?p != "has_attribute")
          OPTIONAL { ?o campy:HAS_OBJECT ?x . ?x a campy:Concept . BIND(?o AS ?o_obj) }
        }
    """)
    tot_obs = int(counts[0]["tot"]) if counts else 0
    linked_obs = int(counts[0]["linked"]) if counts else 0
    db.close()

    meta = {
        "question_id": item["question_id"],
        "mode": mode,
        "turns": len(turns),
        "tot_non_attr_obs": tot_obs,
        "linked_has_object": linked_obs,
        "tax": tax_stats,
        "seconds": round(time.time() - t0, 1),
    }
    done_flag.write_text(json.dumps(meta))
    return meta


async def answer_arm(
    items: list[dict],
    stores_root: Path,
    store_subdir: str,
    out_jsonl: Path,
    arm_name: str,
    graph_facts_on: bool,
    rerank_model: str,
    *,
    flat_rag: bool = False,
    full_history: bool = False,
) -> list[dict]:
    done: dict[str, dict] = {}
    if out_jsonl.exists():
        for line in out_jsonl.read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                done[r["id"]] = r

    if flat_rag or full_history:
        base_env = {
            "CAMPY_PROFILE": "main",
            "CAMPY_OBSERVATIONS_ENABLED": "0",
            "CAMPY_OBSERVATIONS_RETRIEVAL": "0",
            "CAMPY_OBSERVATIONS_ENTITIES": "0",
            "CAMPY_GRAPH_LINKING": "0",
            "CAMPY_GRAPH_LINKING_LIMIT": "0",
            "CAMPY_SKOS_VOCAB": "0",
            "CAMPY_OWL_PROPERTIES": "0",
            "CAMPY_QUESTION_ANALYSIS": "0",
            "CAMPY_GRAPH_VOTE": "0",
            "CAMPY_GRAPH_COUNT": "0",
            "CAMPY_GRAPH_FACTS": "0",
            "CAMPY_GRAPH_FACTS_SELECTIVE_OBJECTS": "0",
            "CAMPY_GRAPH_FACTS_SHAPES": "",
            "CAMPY_RETRIEVAL_CONVERSATION_TOKEN_BUDGET": "32000" if full_history else "0",
            "CAMPY_TURN_DATES": "1",
            "CAMPY_TURN_RERANK": "0" if full_history else "1",
            "CAMPY_TURN_RERANK_MODE": "window",
            "CAMPY_TURN_RERANK_PATH": rerank_model,
            "CAMPY_LLM_PROVIDER": "ollama",
            "CAMPY_LLM_MODEL": "llama3.1:8b",
            "CAMPY_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
        }
    else:
        base_env = {
            "CAMPY_PROFILE": "principled",
            "CAMPY_OBSERVATIONS_ENABLED": "1",
            "CAMPY_OBSERVATIONS_RETRIEVAL": "1",
            "CAMPY_OBSERVATIONS_ENTITIES": "1",
            "CAMPY_GRAPH_LINKING": "1",
            "CAMPY_GRAPH_LINKING_LIMIT": "0",
            "CAMPY_SKOS_VOCAB": "1",
            "CAMPY_OWL_PROPERTIES": "1",
            "CAMPY_QUESTION_ANALYSIS": "1",
            "CAMPY_GRAPH_VOTE": "1",
            "CAMPY_RETRIEVAL_CONVERSATION_TOKEN_BUDGET": "0",
            "CAMPY_TURN_DATES": "1",
            "CAMPY_TURN_RERANK": "1",
            "CAMPY_TURN_RERANK_MODE": "window",
            "CAMPY_TURN_RERANK_PATH": rerank_model,
            "CAMPY_LLM_PROVIDER": "ollama",
            "CAMPY_LLM_MODEL": "llama3.1:8b",
            "CAMPY_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
        }
        if graph_facts_on:
            base_env.update({
                "CAMPY_GRAPH_FACTS": "1",
                "CAMPY_GRAPH_FACTS_SELECTIVE_OBJECTS": "1",
                "CAMPY_GRAPH_FACTS_SHAPES": "when",
            })
        else:
            base_env.update({
                "CAMPY_GRAPH_FACTS": "0",
                "CAMPY_GRAPH_FACTS_SELECTIVE_OBJECTS": "0",
                "CAMPY_GRAPH_FACTS_SHAPES": "",
            })

    for k, v in base_env.items():
        os.environ[k] = v
    cfg = load_config(REPO_ROOT / "campy.toml")  # pinned: never the user's own config (B579)

    for idx, item in enumerate(items, 1):
        qid = item["question_id"]
        if qid in done:
            continue
        store_dir = stores_root / store_subdir / qid
        db = OxigraphClient(str(store_dir / "brain.db"), read_only=True)
        qtext = f"[Question date: {parse_lme_date(item['question_date'])[:10]}] {item['question']}"
        t0 = time.time()
        try:
            ans_res = await ask_mod.run_ask(qtext, f"lme_{qid}", db, cfg, capture=False)
            answer = ans_res.get("answer", "") if isinstance(ans_res, dict) else str(ans_res)
            err = None
        except Exception as e:
            answer = ""
            err = str(e)
        db.close()

        rec = {
            "id": qid,
            "arm": arm_name,
            "config_env": {k: v for k, v in base_env.items() if k != "CAMPY_TURN_RERANK_PATH"},
            "question_type": item["question_type"],
            "question": item["question"],
            "expected": str(item["answer"]),
            "abstention": "_abs" in qid,
            "answer": answer,
            "error": err,
            "latency_s": round(time.time() - t0, 2),
        }
        with out_jsonl.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        done[qid] = rec
        if idx % 10 == 0 or idx == len(items):
            print(f"  [answer:{arm_name}] {idx}/{len(items)} done", flush=True)
    return [done[it["question_id"]] for it in items]


def answer_full_history_raw(items: list[dict], out_jsonl: Path) -> list[dict]:
    """True unfiltered full-history baseline: passes ALL raw haystack sessions & turns (both roles,
    zero turns dropped, including all '?' turns) directly to llama3.1:8b at num_ctx=32768."""
    import urllib.request

    done: dict[str, dict] = {}
    if out_jsonl.exists():
        for line in out_jsonl.read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                done[r["id"]] = r

    sys_prompt = (
        "Answer only from the lines below. Give a short answer, then quote the "
        "line you used. If no line answers the question, say you don't have "
        "that information."
    )
    cfg_meta = {
        "mode": "full_history_raw_unfiltered",
        "model": "llama3.1:8b",
        "num_ctx": 32768,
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
            day = parse_lme_date(sdate)[:10]
            for turn in sess:
                content = str(turn.get("content") or "").strip()
                if not content:
                    continue
                speaker = "User" if str(turn.get("role") or "user") == "user" else "Assistant"
                lines.append(f"[{day}] {speaker}: {content}")
                turn_count += 1
        qtext = f"[Question date: {parse_lme_date(item['question_date'])[:10]}] {item['question']}"
        user_msg = "\n".join(lines) + f"\n\nQuestion: {qtext}"

        t0 = time.time()
        try:
            payload = json.dumps({
                "model": "llama3.1:8b",
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_msg},
                ],
                "stream": False,
                "options": {"num_ctx": 32768, "temperature": 0.0, "num_predict": 1024},
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/chat",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=240) as resp:
                answer = json.loads(resp.read()).get("message", {}).get("content", "")
            err = None
        except Exception as e:
            answer = ""
            err = str(e)

        rec = {
            "id": qid,
            "arm": "full_history_raw",
            "config_env": cfg_meta,
            "turns_included": turn_count,
            "question_type": item["question_type"],
            "question": item["question"],
            "expected": str(item["answer"]),
            "abstention": "_abs" in qid,
            "answer": answer,
            "error": err,
            "latency_s": round(time.time() - t0, 2),
        }
        with out_jsonl.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        done[qid] = rec
        if idx % 10 == 0 or idx == len(items):
            print(f"  [answer:full_history_raw] {idx}/{len(items)} done (last turns={turn_count})", flush=True)
    return [done[it["question_id"]] for it in items]


def judge_records(recs: list[dict], out_path: Path, root: Path, cb_path: Path, judge_model: str) -> dict:
    if str(cb_path) not in sys.path:
        sys.path.insert(0, str(cb_path))
    from llm_client import BaselineLLM
    from longmemeval.scoring import judge_record

    cache_path = root / "judge_cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    judge = BaselineLLM("ollama", judge_model, "http://localhost:11434/v1")
    verdicts: dict[str, dict] = {}
    for r in recs:
        k = json.dumps([r["question_type"], r["question"], r["expected"], r.get("answer") or "", r["abstention"]])
        if k in cache:
            verdicts[r["id"]] = cache[k]
            continue
        res = judge_record(judge, r)
        v = {"judge": bool(res["judge"]), "reason": res.get("judge_reason", "")}
        cache[k] = verdicts[r["id"]] = v
        cache_path.write_text(json.dumps(cache))
    out_path.write_text(json.dumps({"verdicts": verdicts}, indent=2))
    return verdicts


async def main() -> None:
    ap = argparse.ArgumentParser(description="LongMemEval-Oracle 100-question paired evaluation & ablation.")
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument(
        "--arms",
        nargs="+",
        default=["ctrl_v2", "gf_no_graph_facts", "gf"],
        choices=["full_history_raw", "full_history", "flat_rag", "ctrl_v2", "er_8b", "gf_no_graph_facts", "gf"],
    )
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--data-path", type=Path, default=DEFAULT_DATA_PATH)
    ap.add_argument("--cb-path", type=Path, default=DEFAULT_CB_PATH)
    ap.add_argument("--rerank-model", default=DEFAULT_RERANK_MODEL)
    ap.add_argument("--judge-model", default="gemma4:26b")
    args = ap.parse_args()

    args.root.mkdir(parents=True, exist_ok=True)
    stores_root = args.root / "stores"
    items = select_stratified_100(args.data_path)[: args.limit]
    print(f"=== LongMemEval-Oracle Evaluation (n={len(items)}, arms={args.arms}) ===", flush=True)

    meta_by_mode: dict[str, list[dict]] = {}

    # Phase 1: Capture ctrl_v2 if requested
    if "ctrl_v2" in args.arms:
        ollama_stop(args.judge_model)
        ctrl_cfg = build_ctrl_config()
        llm_8b = create_llm_client({"llm": {"provider": "ollama", "model": "llama3.1:8b", "base_url": "http://127.0.0.1:11434/v1"}})
        ctrl_meta = []
        for i, it in enumerate(items, 1):
            m = await capture_store(it, stores_root / "ctrl_v2" / it["question_id"], "ctrl_v2", llm_8b, ctrl_cfg)
            ctrl_meta.append(m)
            if i % 10 == 0 or i == len(items):
                print(
                    f"[capture:ctrl_v2] {i}/{len(items)} last={m['seconds']}s "
                    f"linked={m['linked_has_object']}/{m['tot_non_attr_obs']}",
                    flush=True,
                )
        meta_by_mode["ctrl_v2"] = ctrl_meta
        ollama_stop("llama3.1:8b")

    # Phase 1b: Capture er_8b (8B + entity_resolved_capture + evergreen_taxonomy factorial arm)
    if "er_8b" in args.arms:
        ollama_stop(args.judge_model)
        er8_cfg = build_gf_config()
        llm_8b_nat = NativeOllamaClient("llama3.1:8b")
        er8_meta = []
        for i, it in enumerate(items, 1):
            m = await capture_store(it, stores_root / "er_8b" / it["question_id"], "er_8b", llm_8b_nat, er8_cfg)
            er8_meta.append(m)
            if i % 10 == 0 or i == len(items):
                print(
                    f"[capture:er_8b] {i}/{len(items)} last={m['seconds']}s "
                    f"linked={m['linked_has_object']}/{m['tot_non_attr_obs']} tax={m['tax']}",
                    flush=True,
                )
        meta_by_mode["er_8b"] = er8_meta
        ollama_stop("llama3.1:8b")

    # Phase 2: Capture gf if requested (skips already-captured stores via .captured.json)
    if "gf" in args.arms or "gf_no_graph_facts" in args.arms:
        gf_cfg = build_gf_config()
        llm_26b = NativeOllamaClient("gemma4:26b")
        gf_meta = []
        for i, it in enumerate(items, 1):
            m = await capture_store(it, stores_root / "gf" / it["question_id"], "gf", llm_26b, gf_cfg)
            gf_meta.append(m)
            if i % 10 == 0 or i == len(items):
                print(
                    f"[capture:gf] {i}/{len(items)} last={m['seconds']}s "
                    f"linked={m['linked_has_object']}/{m['tot_non_attr_obs']} tax={m['tax']}",
                    flush=True,
                )
        meta_by_mode["gf"] = gf_meta
        ollama_stop("gemma4:26b")

    # Phase 3: Answer requested arms with llama3.1:8b
    recs_by_arm: dict[str, list[dict]] = {}
    arm_specs = {
        "full_history": ("ctrl_v2", args.root / "full_history_answers.jsonl", False, False, True),
        "flat_rag": ("ctrl_v2", args.root / "flat_rag_answers.jsonl", False, True, False),
        "ctrl_v2": ("ctrl_v2", args.root / "ctrl_v2_answers.jsonl", False, False, False),
        "er_8b": ("er_8b", args.root / "er_8b_answers.jsonl", False, False, False),
        "gf_no_graph_facts": ("gf", args.root / "gf_no_graph_facts_answers.jsonl", False, False, False),
        "gf": ("gf", args.root / "gf_answers.jsonl", True, False, False),
    }
    for arm in args.arms:
        if arm == "full_history_raw":
            recs_by_arm[arm] = answer_full_history_raw(items, args.root / "full_history_raw_answers.jsonl")
            continue
        subdir, out_jsonl, gf_on, is_flat, is_full = arm_specs[arm]
        recs_by_arm[arm] = await answer_arm(
            items, stores_root, subdir, out_jsonl, arm, gf_on, args.rerank_model,
            flat_rag=is_flat, full_history=is_full,
        )
    ollama_stop("llama3.1:8b")

    # Phase 4: Judge requested arms with official LongMemEval judge
    verdicts_by_arm: dict[str, dict] = {}
    for arm in args.arms:
        verdicts_by_arm[arm] = judge_records(
            recs_by_arm[arm],
            args.root / f"{arm}_judged.json",
            args.root,
            args.cb_path,
            args.judge_model,
        )
    ollama_stop(args.judge_model)

    # Summary
    print(f"\n=== LONGMEMEVAL-ORACLE SUMMARY (n={len(items)}) ===", flush=True)
    for mode, mlist in meta_by_mode.items():
        tot = sum(m["tot_non_attr_obs"] for m in mlist)
        lnk = sum(m["linked_has_object"] for m in mlist)
        print(f"  HAS_OBJECT -> Concept [{mode}]: {lnk}/{tot} ({lnk / max(1, tot) * 100:.1f}%)")
    for arm in args.arms:
        v = verdicts_by_arm[arm]
        ok = sum(1 for x in v.values() if x["judge"])
        print(f"  Accuracy [{arm:11s}]: {ok}/{len(items)} ({ok / len(items) * 100:.1f}%)")

    if "ctrl_v2" in verdicts_by_arm and "gf" in verdicts_by_arm:
        cv, gv = verdicts_by_arm["ctrl_v2"], verdicts_by_arm["gf"]
        gained = sum(1 for q in cv if not cv[q]["judge"] and gv[q]["judge"])
        lost = sum(1 for q in cv if cv[q]["judge"] and not gv[q]["judge"])
        print(f"  Delta [gf vs ctrl_v2]: {gained - lost:+d} (gained={gained}, lost={lost})")
    if "gf_no_graph_facts" in verdicts_by_arm and "gf" in verdicts_by_arm:
        nv, gv = verdicts_by_arm["gf_no_graph_facts"], verdicts_by_arm["gf"]
        gained = sum(1 for q in nv if not nv[q]["judge"] and gv[q]["judge"])
        lost = sum(1 for q in nv if nv[q]["judge"] and not gv[q]["judge"])
        print(f"  Delta [gf vs gf_no_graph_facts]: {gained - lost:+d} (gained={gained}, lost={lost})")
    if "ctrl_v2" in verdicts_by_arm and "gf_no_graph_facts" in verdicts_by_arm:
        cv, nv = verdicts_by_arm["ctrl_v2"], verdicts_by_arm["gf_no_graph_facts"]
        gained = sum(1 for q in cv if not cv[q]["judge"] and nv[q]["judge"])
        lost = sum(1 for q in cv if cv[q]["judge"] and not nv[q]["judge"])
        print(f"  Delta [gf_no_graph_facts vs ctrl_v2]: {gained - lost:+d} (gained={gained}, lost={lost})")

    print("\n  Per-category breakdown:")
    for qt in QUOTAS:
        qs = [it["question_id"] for it in items if it["question_type"] == qt]
        if not qs:
            continue
        parts = []
        for arm in args.arms:
            ok = sum(1 for q in qs if verdicts_by_arm[arm][q]["judge"])
            parts.append(f"{arm}={ok:2d} ({ok / len(qs) * 100:5.1f}%)")
        print(f"    {qt:26s} (n={len(qs):2d}): " + " | ".join(parts))


if __name__ == "__main__":
    asyncio.run(main())
