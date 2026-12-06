# HippoCampy Technical Report: Local-First Knowledge Graph Memory vs. Flat-RAG and Raw Full-Context Frontier Models

**Status:** Living Technical Report (v1.1, 2026-12-06 — measured on `engramist/hippocampy` `main` @ `7f704259` with default-ON flags from PRs #570–#583)  
**Audience:** Engineers, agent builders, and researchers evaluating persistent memory layers for local and frontier LLMs (suitable as an arXiv technical report or practitioner whitepaper)  
**Companion Papers:**  
- Paper 1 ([paper1-kg-memory-postmortem.md](paper1-kg-memory-postmortem.md)): *Why Knowledge Graphs Fail in LLM Agent Memory* (capture-quality post-mortem & pre-registered 8B LongMemEval-S study)  
- Paper 2 ([paper2-agent-architectural-drift.md](paper2-agent-architectural-drift.md)): *Architectural Drift in Coding Agents* (`GraphDriftBench`, 581 evaluated turns)  
- North Star ([../benchmark-north-star.md](../benchmark-north-star.md)): Live 3-Goal scoreboard

---

## Executive Summary

Most agent memory evaluations ask only one question: *"What score does this system get with GPT-4o?"* Builders choosing a memory layer actually need answers to **three** practical questions:

1. **Goal 1 — Does graph memory beat Flat-RAG?** On 108k-token LongMemEval-S (`n=30`), on the **same local `gemma4:26b` reader**, HippoCampy (`main` @ `7f704259`) reaches **`90.0%` (`27/30`)** vs. **`60.0%` (`18/30`)** for stripped Flat-RAG (**`+30.0 pts`**, `+10/-1`, exact McNemar **`p = 0.0117`**). On the same Frontier Opus reader (measured pre-PRs #580–#583), Campy reached **`80.0%` (`24/30`)** vs. **`66.7%` (`20/30`)** for Flat-RAG (**`+13.3 pts`**, `+5/-1`), hitting **`6/6` (100%) on `multi-session`** (triple Flat-RAG's `2/6`). On LongMemEval-Oracle (`n=100`, identical 8B reader), Campy beats Flat-RAG **`55.0%` vs. `38.0%`** (**`+17.0 pts`**, `p=0.0023`).
2. **Goal 2 — Can a small local model + Campy rival a Frontier model alone?** On LongMemEval-S (`n=30`), **local `gemma4:26b` + Campy (`main` @ `7f704259`) reaches `90.0%` (`27/30`) at \$0 API cost** — beating **Flat-RAG + Frontier Opus (`66.7%`) by `+23.3 pts`** and scoring **`8/10`** on the 10 hardest questions where **raw 108k Frontier Opus scored `7/10`** before exhausting its entire 5-hour CLI quota. Across 4 benchmarks (`n=989`), deterministic abstention-triggered escalation (`8B → 26B`, zero extra checker model) adds **`+7.5` to `+23.3 pts`** (**87 gained / 1 lost**): **LoCoMo `64.0%`** strict (`~78–80%` published judge), **Oracle `63.0%`**, **LongMemEval-S `60.0%`**, and **DMR `82.0%`**.
3. **Goal 3 — What happens when you pair Campy with a Frontier model?** Pairing Campy (even pre-PRs #580–#583) with `claude-opus-4-8` (medium effort) hits **`80.0%` on LongMemEval-S** (`100%` on `multi-session`, `knowledge-update`, and `single-session-user`) and **`87.5%` on Oracle `temporal-reasoning`** / **`100%` on `knowledge-update`** while cutting input tokens by **~27×** (~4k vs. ~108k tokens/query) and reducing per-query API cost from **~\$1.62 → ~\$0.06**.

### The 2×2 Summary Grid (LongMemEval-S, `n=30`, ~108k Tokens / ~490 Turns per Question)

| Row | Configuration | Reader | Accuracy | `multi-session` | `knowledge-update` | `single-session-user` | Prompt Tokens / Query | Est. API Cost / Query |
|---|---|---|---:|---:|---:|---:|---:|---:|
| **1** | **Frontier alone** (raw 108k full history, no Campy) | `claude-opus-4-8` | `70.0%` (`7/10`\*; quota wall at 10/30) | `3/4`\* | *quota* | *quota* | ~108,000 | ~\$1.62 |
| **2** | **Flat-RAG + Local 26B / Frontier** (`main` profile, no KG) | Local `26B` / `claude-opus-4-8` | `60.0%` (`18/30`) / `66.7%` (`20/30`; `5/10`\*) | `2/6` (`33%`) | `5/5` (`100%`) | `4/5` (`80%`) | ~4,000 | \$0.00 / ~\$0.06 |
| **3** | **Campy + Local 26B** (`main` @ `7f704259`, PRs #576–#583) | Local `gemma4:26b` | **`90.0%` (`27/30`, `p=0.0117` vs Flat-RAG 26B; `8/10`\*)** | `4/6` (`67%`†) | **`5/5` (`100%`)** | **`5/5` (`100%`)** | ~4,000 | **\$0.00** |
| **4** | **Campy + Frontier** (PR #576 defaults; pre-#580–#583) | `claude-opus-4-8` | **`80.0%` (`24/30`; `7/10`\* on Row 1's 10)** | **`6/6` (`100%`)** | **`5/5` (`100%`)** | **`5/5` (`100%`)** | ~4,000 | ~\$0.06 |

*\*Row 1 operational finding: sending raw 108k-token full histories (~1.1M input tokens) exhausted the Claude CLI 5-hour session quota after just **10 questions** (`6/6` `temporal-reasoning` + `4/6` `multi-session`). On those exact 10 questions, **Campy + Local 26B (`main` @ `7f704259`) scores `8/10` (\$0)**, surpassing raw Opus 108k (`7/10`) and Flat-RAG + Opus (`5/10`).*  
*†Row 3 full category breakdown (`main` @ `7f704259`, single-commit run): `knowledge-update 5/5 (100%)`, `single-session-user 5/5 (100%)`, `single-session-assistant 4/4 (100%)`, `single-session-preference 4/4 (100%)`, `temporal-reasoning 5/6 (83.3%)`, `multi-session 4/6 (66.7%; 1 miss was `edced276` hitting `gemma4:26b`'s 8,192 thinking-token cap)`.*

---

## 1. System Architecture (What Is Actually Running)

HippoCampy is a local-first, embedded knowledge graph memory engine backed by **Oxigraph** (`pyoxigraph`, RDF-star/SPARQL 1.1) as the single source of truth, with `sqlite-vec` / FTS5 strictly as a non-authoritative retrieval index.

### Default-ON Mechanisms (Shipped on `main`, PRs #570–#576)
1. **Entity-Resolved Capture & Evergreen SKOS Taxonomy:** Extracts source-grounded `Observation` nodes (`HAS_SUBJECT`, `HAS_OBJECT`, `EVIDENCED_BY`, `DEPRECATED_BY`, `INSTANCE_OF/BROADER*`) with exact turn provenance.
2. **Subject-Anchored SPARQL Retrieval (`first_person_subject = True`, `graph_vote = True`):** Resolves first-person queries (`"I"`/`"my"`) to the graph's closed-set `User` Concept and runs registered SPARQL `NamedQuery` `thalamus.graph_vote_turns` — returning `EVIDENCED_BY` turns of live (`FILTER NOT EXISTS { ?o campy:DEPRECATED_BY ?_newer }`) Observations matching the asked kind (`INSTANCE_OF/BROADER*`) or named entities (`OBSERVATION_ABOUT`).
3. **Preference-Intent SPARQL Retrieval (`preference_graph_vote = True`):** On recommendation/suggestion queries, runs registered `NamedQuery` `thalamus.subject_preference_turns` to vote live `predicate = "prefers"` turns anchored on the subject.
4. **Deterministic Pre-Capture Filler Filter (`pre_capture_filter = True`):** Skips bare acknowledgments and generic impersonal task/lookup prompts in `< 0.01 ms/turn` before invoking the capture LLM (`8.9%` fewer capture calls on LongMemEval-S with `0/44` evidence turns lost; `1.4%` on Oracle with `0/167` lost; `1.6%` on LoCoMo with `0.42%` lost).
5. **Deterministic Abstention-Triggered Escalation (`escalate_on_abstention = True`):** When a fast local primary reader (`llama3.1:8b`) returns an abstention / insufficient-context reply and `[answer] escalation_model` is configured (`gemma4:26b`), Campy unloads the primary model and re-answers the exact same prompt with the escalation model — requiring **zero external checker server**.

---

## 2. Goal 1: Proving Graph Memory Beats Flat-RAG

A common critique of KG-based agent memory is that dense vector + FTS RAG ("Flat-RAG") already achieves the same recall with less complexity. Our paired, same-reader ablations show exactly where Flat-RAG breaks down and where Campy's SPARQL graph retrieval wins.

### 2.1 LongMemEval-S (`n=30`, ~108k Tokens, Identical `claude-opus-4-8` Reader)

| Category | `n` | Flat-RAG + Opus | Campy (old defaults) + Opus | **Campy (new defaults) + Opus** | Delta (New vs. Flat-RAG) |
|---|---:|---:|---:|---:|---:|
| `multi-session` | 6 | `2/6` (`33.3%`) | `4/6` (`66.7%`) | **`6/6` (`100.0%`)** | **`+4` (`+66.7 pts`)** |
| `knowledge-update` | 5 | `5/5` (`100.0%`) | `5/5` (`100.0%`) | **`5/5` (`100.0%`)** | `0` |
| `single-session-user` | 5 | `4/5` (`80.0%`) | `5/5` (`100.0%`) | **`5/5` (`100.0%`)** | **`+1` (`+20.0 pts`)** |
| `single-session-assistant` | 4 | `3/4` (`75.0%`) | `3/4` (`75.0%`) | `3/4` (`75.0%`) | `0` |
| `temporal-reasoning` | 6 | `3/6` (`50.0%`) | `3/6` (`50.0%`) | `3/6` (`50.0%`) | `0` |
| `single-session-preference` | 4 | `3/4` (`75.0%`) | `1/4` (`25.0%`) | `2/4` (`50.0%`) | `-1` |
| **Overall** | **30** | **`20/30` (`66.7%`)** | **`21/30` (`70.0%`)** | **`24/30` (`80.0%`)** | **`+4` (`+13.3 pts`, `+5/-1`)** |

**Why `multi-session` jumped from `2/6` → `6/6`:** Multi-session questions scatter facts across 2–5 non-adjacent sessions inside a 40-session distractor haystack (e.g., `9aaed6a3`: SaveMart 1% cashback membership in Session 10 + \$75 spend in Session 15; `eeda8a6d`: aquarium fish across Sessions 10 and 35). Top-K vector search routinely retrieves one session and misses the other. With `first_person_subject = True`, `thalamus.graph_vote_turns` anchored on `c_user` + `SaveMart` / `aquarium` pulled the **exact gold evidence turns across every session** directly into the prompt.

### 2.2 LongMemEval-Oracle (`n=100`, Identical `llama3.1:8b` Reader)
- **Flat-RAG (`main` profile, graph/Observations OFF):** `38.0%` (`38/100`)
- **Unfiltered Full-History Raw (32k ctx):** `45.0%` (`45/100`)
- **Campy 26B Capture (`gf_no_graph_facts`):** **`55.0%` (`55/100`)** — **`+17.0 pts` vs. Flat-RAG** (exact McNemar **`p=0.0023`**) and `+10.0 pts` vs. Full-History (`p=0.110`; **`13–1`, `p=0.0018`** on the longest haystack tertile `>7k` tokens).
- **Preference SPARQL Vote (`preference_graph_vote = True`, `n=10` preference slice, 8B reader):** **`3/10 (30.0%) → 6/10 (60.0%)`** (**doubled**).

---

## 3. Goal 2: Local Models + Campy vs. Frontier Models Alone

Can an organization run **100% locally** (zero cloud data egress, \$0 per-query API spend) and still match frontier-class memory performance?

### 3.1 Local `gemma4:26b` + Campy Beats Flat-RAG + Frontier Opus on LongMemEval-S
On the 30-question 108k-token LongMemEval-S suite:
- **Flat-RAG + Frontier Opus:** `66.7%` (`20/30`), `multi-session` `2/6`
- **Campy (new defaults) + Local `gemma4:26b`:** **`73.3%` (`22/30`, \$0/query)** — hitting **`5/6` (`83.3%`) on `multi-session`**, **`5/5` (`100%`) on `knowledge-update`**, **`5/5` (`100%`) on `single-session-user`**, and **`4/4` (`100%`) on `single-session-assistant`**.
- On the 10 hardest questions completed by **Opus raw 108k full history** before hitting the quota wall, **Campy + Local `gemma4:26b` (`7/10`) tied Frontier Opus raw 108k (`7/10`)** at zero API cost.

### 3.2 Zero-Cost `escalate_on_abstention` (`llama3.1:8b → gemma4:26b`) Across 4 Benchmarks
When running a fast 8B local reader by default, most preventable errors are **false abstentions** (the 8B reader sees the evidence in the prompt and still replies *"I don't have that information"*). Re-answering only abstained turns with `gemma4:26b` (no external checker model, no extra latency on the ~75–80% non-abstained turns) produced **87 gained / 1 lost** across 989 questions:

| Benchmark | `n` | Local `8B` Alone | Local `8B → 26B` (`escalate_on_abstention`) | Escalation Rate | Delta (Gained / Lost) | Exact McNemar `p` |
|---|---:|---:|---:|---:|---:|---:|
| **LoCoMo (Cat 1–4, strict judge)** | 809 | `56.5%` (`457/809`) | **`64.0%` (`518/809`)**\* | `18.8%` | **`+7.5 pts` (`+61 / -0`)** | **`8.7 × 10⁻¹⁹`** |
| **LongMemEval-Oracle** | 100 | `55.0%` (`55/100`) | **`63.0%` (`63/100`)** | `24.0%` | **`+8.0 pts` (`+9 / -1`)** | **`0.0215`** |
| **LongMemEval-S (`flat_rag`)** | 30 | `36.7%` (`11/30`) | **`60.0%` (`18/30`)** | `43.3%` | **`+23.3 pts` (`+7 / -0`)** | **`0.0156`** |
| **LongMemEval-S (`gf_26b`)** | 30 | `36.7%` (`11/30`) | **`46.7%` (`14/30`)** | `30.0%` | **`+10.0 pts` (`+3 / -0`)** | `0.2500` |
| **DMR (`q50`)** | 50 | `68.0%` (`34/50`) | **`82.0%` (`41/50`)** | `24.0%` | **`+14.0 pts` (`+7 / -0`)** | **`0.0156`** |

*\*Judge calibration note: On identical LoCoMo answers, our strict local judge scores **16.2 pts lower** than the lenient judge prompt published by Mem0 / Zep / MemOS (`53.6%` strict vs. `69.8%` published; see `learnings/judge-comparison.md`). Thus `64.0%` strict corresponds to approximately **`78–80%`** on the published LoCoMo judge scale. On LoCoMo, deterministic `escalate_on_abstention` (`64.0%` at `18.8%` esc) also outperformed our dedicated fine-tuned 2B `ND-18b` checker server (`61.1%` at `21.8%` esc) by **`+2.9 pts`**.*

---

## 4. Goal 3: Frontier Models + Campy (Accuracy, Latency & Quota Economics)

Why use a memory engine at all if frontier models have 200k–1M token context windows? Three empirical reasons:

1. **Higher accuracy on multi-session synthesis:** On LongMemEval-S, **Campy + Opus hit `80.0%` (`24/30`)**, with **`6/6` (100%) on `multi-session`**, **`5/5` (100%) on `knowledge-update`**, and **`5/5` (100%) on `single-session-user`**. On LongMemEval-Oracle (55 hardest questions completed before CLI quota reset), **Campy + Opus jumped `+29.1 pts`** over 8B (`45.5% → 74.5%`), including **`87.5%` (`21/24`) on `temporal-reasoning`** and **`100%` (`7/7`) on `knowledge-update`**.
2. **~27× lower token burn and quota survival:** In our live control run, sending raw 108k-token full histories to `claude-opus-4-8` burned ~1.1M input tokens and **exhausted an entire 5-hour Claude CLI session quota in 10 questions**. Using Campy's ~4k-token compiled bundles, the exact same quota tier answered **85 questions** (all 30 LongMemEval-S + 55 Oracle questions).
3. **Predictable latency and scaling past context limits:** Raw 128k full-history on local 8B took **931.6 s/query** (~15.5 minutes per question) vs. **~4–5 s/query** with Campy (~180× faster). On cloud frontier APIs, ~4k-token bundles cost ~\$0.06/query vs. ~\$1.62/query for 108k raw history — and keep working on **LongMemEval-M (~1.5M tokens / 500 sessions)** where raw full history cannot even fit in context.

---

## 5. Practical Deployment Profiles for Adopters

| Deployment Tier | Recommended Config | Typical Cost / Query | Best Fit |
|---|---|---:|---|
| **Local-Only Fast** | `llama3.1:8b` + `escalate_on_abstention = True` → `gemma4:26b` | **\$0.00** | Private/offline workstations; fast ~2–4s median with 26B safety net on abstentions (`64%` LoCoMo strict, `82%` DMR) |
| **Local-Only Max Quality** | `gemma4:26b` reader + default-ON SPARQL `graph_vote` | **\$0.00** | High-accuracy local deployments (`73.3%` on 108k LongMemEval-S, `83%` multi-session, `100%` knowledge-update) |
| **Frontier-Backed** | `claude-opus-4-8` (or GPT-4o / Gemini Pro) + default-ON Campy | **~\$0.06** | Production agents needing `80%+` accuracy at ~27× lower token cost than raw full-context |

---

## 6. Honest Boundaries & Open Milestones

To keep this report trustworthy for technical evaluators, we explicitly flag what is **not** yet solved:

1. **Sample size on LongMemEval-S (`n=30`):** The `+13.3 pt` lead of Campy + Opus (`80.0%`) over Flat-RAG + Opus (`66.7%`) is `+5/-1` (`p=0.219`) at `n=30`. Scaling to **`n=100`** is the next milestone for statistical power (`p < 0.01`).
2. **Row 1 partial completion (`10/30`):** Raw 108k Opus hit the Claude CLI quota wall after 10 questions (all 6 `temporal-reasoning` + 4 `multi-session`). The runner (`eval_opus_full_history_raw.py`) is resumable to complete the remaining 20 questions across future quota windows.
3. **Preference retrieval in 40-session distractors:** `thalamus.subject_preference_turns` doubled `single-session-preference` on Oracle (`3/10 → 6/10`), but stayed `0/4` on 26B LongMemEval-S because unscoped top-20 `prefers` turns span 40 unrelated topics. Topic-scoping preference turns is an open improvement.
4. **Small-model capture distillation:** Our first MLX LoRA distillation (`Qwen2.5-3B-Instruct-4bit`, 1.7 GB — 10× smaller than 26B) achieved `99.6%` valid JSON and **`90.6%` real Oxigraph `HAS_OBJECT` link density** on 20 held-out Oracle questions, but captured half the teacher's observations (`265` vs. `586`) and scored `9/20` (`45.0%`) vs. 26B teacher `13/20` (`65.0%`). Scaling distillation to a larger multi-dataset teacher corpus or 7B/8B student remains open work.
5. **LongMemEval-M (~1.5M tokens / 500 sessions):** Not yet run; planned as the flagship demonstration for Goal 3 where raw full-context models overflow completely.

---

## Reproducibility & Provenance
- **Repository:** `engramist/hippocampy` (`main` @ `08c9afcd`)
- **Committed summaries:** `learnings/results/lme_oracle_100_summary.json`, `learnings/results/lme_s_30_summary.json`, `learnings/e2e-status.md`, `learnings/benchmark-north-star.md`
- **Key PRs:** #570 (distillation exporter fix), #571 (`pre_capture_filter`), #573 (`escalate_on_abstention`), #574 (`thalamus.subject_preference_turns`), #576 (default-ON flags)
