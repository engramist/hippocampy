#!/usr/bin/env python3
"""26B-to-8B Entity-Resolved Capture Distillation Pipeline.

Subcommands:
  export        Export 80/20 held-out-conversation ChatML JSONL from 26B Oxigraph stores.
  train         Fine-tune a student model with LoRA (torch/transformers/peft on MPS/CUDA/CPU).
  eval-heldout  Measure HAS_OBJECT density & yield on the 20 held-out test questions.

Principle 4 (Generalise, don't memorise): train and validation splits are strictly
disjoint by conversation / question_id (stratified across all 6 LongMemEval types).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.temporal_lobe.observations.entity_resolved import (
    SYSTEM_PROMPT,
    build_entity_resolved_prompt,
)

SPARQL_OBS = """
PREFIX campy:<https://campy.dev/ns#>
SELECT ?msg_text ?occurred ?pred ?sub_text ?sub_name ?obj_text ?obj_name ?kind_name ?pol ?quote ?when_txt ?conf
WHERE {
  ?obs a campy:Observation ;
       campy:EVIDENCED_BY ?msg .
  ?msg campy:text ?msg_text .
  OPTIONAL { ?msg campy:occurred_at ?occurred }
  OPTIONAL { ?obs campy:predicate ?pred }
  OPTIONAL { ?obs campy:subject_text ?sub_text }
  OPTIONAL { ?obs campy:HAS_SUBJECT ?sub . ?sub campy:name ?sub_name }
  OPTIONAL { ?obs campy:object_text ?obj_text }
  OPTIONAL { ?obs campy:HAS_OBJECT ?obj . ?obj campy:name ?obj_name .
             OPTIONAL { ?obj campy:INSTANCE_OF ?k . ?k campy:name ?kind_name } }
  OPTIONAL { ?obs campy:polarity ?pol }
  OPTIONAL { ?obs campy:evidence_text ?quote }
  OPTIONAL { ?obs campy:when_text ?when_txt }
  OPTIONAL { ?obs campy:confidence ?conf }
}
"""


async def read_store_observations(store_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Return mapping: normalized message text -> list of teacher triple dicts."""
    db = OxigraphClient(str(store_dir / "brain.db"))
    rows = await db.execute_read(SPARQL_OBS)
    by_msg: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_key: set[tuple[str, str, str, str]] = set()
    for r in rows:
        mtxt = " ".join(str(r.get("msg_text") or "").split())
        if not mtxt:
            continue
        sub = str(r.get("sub_name") or r.get("sub_text") or "I").strip()
        if sub.lower() == "user":
            sub = "I"
        pred = str(r.get("pred") or "did").strip()
        obj_ent = str(r.get("obj_name") or "").strip() or None
        obj_kind = str(r.get("kind_name") or "").strip() or None
        obj_txt = str(r.get("obj_text") or obj_ent or "").strip()
        if not obj_txt:
            continue
        dedup = (mtxt, sub.lower(), pred.lower(), obj_txt.lower())
        if dedup in seen_key:
            continue
        seen_key.add(dedup)
        quote = str(r.get("quote") or "").strip()
        if not quote or quote not in mtxt:
            quote = mtxt[:120]
        try:
            conf = round(float(r.get("conf") or 0.9), 2)
        except Exception:
            conf = 0.9
        by_msg[mtxt].append({
            "subject_entity": sub,
            "predicate": pred,
            "object_entity": obj_ent,
            "object_kind": obj_kind if obj_ent else None,
            "object_text": obj_txt,
            "time": str(r.get("when_txt") or "").strip() or None,
            "polarity": str(r.get("pol") or "asserted").strip(),
            "quote": quote,
            "confidence": conf,
        })
    return by_msg


async def cmd_export(args: argparse.Namespace) -> None:
    from scripts.eval_longmemeval_oracle import parse_lme_date, select_stratified_100

    items = select_stratified_100(Path(args.data_path))
    by_type: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        by_type[it["question_type"]].append(it)

    rng = random.Random(args.seed)
    val_ids: set[str] = set()
    for qt, group in sorted(by_type.items()):
        pool = sorted(group, key=lambda x: x["question_id"])
        rng.shuffle(pool)
        k_val = max(1, round(len(pool) * args.val_ratio))
        val_ids.update(x["question_id"] for x in pool[:k_val])

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stores_root = Path(args.stores_root)

    train_rows: list[dict] = []
    val_rows: list[dict] = []
    stats = {"train_q": 0, "val_q": 0, "train_turns": 0, "val_turns": 0, "train_obs": 0, "val_obs": 0}

    for it in items:
        qid = it["question_id"]
        sdir = stores_root / qid
        if not (sdir / "brain.db").exists():
            continue
        is_val = qid in val_ids
        obs_by_msg = await read_store_observations(sdir)
        known_entities: list[str] = []
        known_set: set[str] = set()

        if is_val:
            stats["val_q"] += 1
        else:
            stats["train_q"] += 1

        for sess, sdate in zip(it["haystack_sessions"], it["haystack_dates"]):
            occurred = parse_lme_date(sdate)
            recent: list[tuple[str, str]] = []
            for turn in sess:
                role = str(turn.get("role") or "user")
                speaker = "User" if role == "user" else "Assistant"
                content = str(turn.get("content") or "").strip()
                if not content:
                    continue
                norm = " ".join(content.split())
                # Only supervise user turns (matching entity-resolved capture scope)
                if role == "user":
                    triples = obs_by_msg.get(norm, [])
                    prompt = build_entity_resolved_prompt(
                        speaker=speaker,
                        turn_text=content,
                        recent_turns=recent[-3:],
                        known_entities=known_entities[:60],
                        occurred_at=occurred,
                    )
                    example = {
                        "question_id": qid,
                        "question_type": it["question_type"],
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": prompt},
                            {"role": "assistant", "content": json.dumps(triples, ensure_ascii=False)},
                        ],
                        "n_triples": len(triples),
                        "n_linked_objects": sum(1 for t in triples if t["object_entity"]),
                    }
                    if is_val:
                        val_rows.append(example)
                        stats["val_turns"] += 1
                        stats["val_obs"] += len(triples)
                    else:
                        train_rows.append(example)
                        stats["train_turns"] += 1
                        stats["train_obs"] += len(triples)
                    for t in triples:
                        ent = t.get("object_entity")
                        if ent and ent.lower() not in known_set:
                            known_set.add(ent.lower())
                            known_entities.append(ent)
                recent.append((speaker, content))

    (out_dir / "train.jsonl").write_text("\n".join(json.dumps(r) for r in train_rows) + "\n")
    (out_dir / "val.jsonl").write_text("\n".join(json.dumps(r) for r in val_rows) + "\n")
    manifest = {
        "seed": args.seed,
        "val_ratio": args.val_ratio,
        "val_question_ids": sorted(val_ids),
        "stats": stats,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print("Exported distillation dataset:", json.dumps(stats, indent=2))


def cmd_train(args: argparse.Namespace) -> None:
    """LoRA SFT on exported ChatML JSONL using torch + transformers + peft."""
    import torch
    from peft import LoraConfig, get_peft_model
    from torch.utils.data import Dataset
    from transformers import AutoModelForCausalLM, AutoTokenizer, Trainer, TrainingArguments

    class ChatJSONLDataset(Dataset):
        def __init__(self, path: Path, tok, max_len: int):
            self.rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
            self.tok = tok
            self.max_len = max_len

        def __len__(self) -> int:
            return len(self.rows)

        def __getitem__(self, idx: int) -> dict[str, Any]:
            msgs = self.rows[idx]["messages"]
            prompt_text = self.tok.apply_chat_template(msgs[:2], tokenize=False, add_generation_prompt=True)
            full_text = self.tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=False)
            p_ids = self.tok(prompt_text, add_special_tokens=False)["input_ids"]
            f_ids = self.tok(full_text, add_special_tokens=False, truncation=True, max_length=self.max_len)["input_ids"]
            labels = [-100] * min(len(p_ids), len(f_ids)) + f_ids[min(len(p_ids), len(f_ids)):]
            return {"input_ids": f_ids, "attention_mask": [1] * len(f_ids), "labels": labels}

    tok = AutoTokenizer.from_pretrained(args.base_model)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    dtype = torch.float16 if torch.backends.mps.is_available() else torch.bfloat16
    model = AutoModelForCausalLM.from_pretrained(args.base_model, torch_dtype=dtype)
    lora = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_r * 2,
        lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
        bias="none",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora)
    model.print_trainable_parameters()

    data_dir = Path(args.data_dir)
    train_ds = ChatJSONLDataset(data_dir / "train.jsonl", tok, args.max_len)
    val_ds = ChatJSONLDataset(data_dir / "val.jsonl", tok, args.max_len)

    def collate(batch):
        max_l = max(len(x["input_ids"]) for x in batch)
        pad_id = tok.pad_token_id
        out = {"input_ids": [], "attention_mask": [], "labels": []}
        for x in batch:
            pad = max_l - len(x["input_ids"])
            out["input_ids"].append(x["input_ids"] + [pad_id] * pad)
            out["attention_mask"].append(x["attention_mask"] + [0] * pad)
            out["labels"].append(x["labels"] + [-100] * pad)
        return {k: torch.tensor(v, dtype=torch.long) for k, v in out.items()}

    targs = TrainingArguments(
        output_dir=args.output_dir,
        num_train_epochs=args.epochs,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=args.grad_accum,
        learning_rate=args.lr,
        logging_steps=10,
        eval_strategy="epoch",
        save_strategy="epoch",
        report_to="none",
    )
    trainer = Trainer(model=model, args=targs, train_dataset=train_ds, eval_dataset=val_ds, data_collator=collate)
    trainer.train()
    model.save_pretrained(args.output_dir)
    tok.save_pretrained(args.output_dir)
    print(f"Saved LoRA adapter to {args.output_dir}")


def main() -> None:
    p = argparse.ArgumentParser(description="26B-to-8B entity-resolved capture distillation")
    sub = p.add_subparsers(dest="cmd", required=True)

    pe = sub.add_parser("export")
    pe.add_argument("--stores-root", required=True)
    pe.add_argument("--data-path", required=True)
    pe.add_argument("--out-dir", required=True)
    pe.add_argument("--seed", type=int, default=20261202)
    pe.add_argument("--val-ratio", type=float, default=0.2)

    pt = sub.add_parser("train")
    pt.add_argument("--data-dir", required=True)
    pt.add_argument("--base-model", required=True)
    pt.add_argument("--output-dir", required=True)
    pt.add_argument("--epochs", type=int, default=3)
    pt.add_argument("--lora-r", type=int, default=16)
    pt.add_argument("--grad-accum", type=int, default=8)
    pt.add_argument("--lr", type=float, default=2e-4)
    pt.add_argument("--max-len", type=int, default=2048)

    args = p.parse_args()
    if args.cmd == "export":
        asyncio.run(cmd_export(args))
    elif args.cmd == "train":
        cmd_train(args)


if __name__ == "__main__":
    main()
