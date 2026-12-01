# Architectural Drift in Autonomous Coding Agents: Measuring Local Greedy Optimization Away from Declarative Graph Systems

**Status:** Working draft (v0.9, 2026-11-30 — all numbers verified against committed `benchmarks/graph_drift/*.json` files; pending multi-seed repeats, non-isomorphic `C2-general` skill, references, figures, and human audit of System A timeline)  
**Target Venues:** ICSE / FSE (Software Engineering in Practice / Research), MSR, or NeurIPS Workshop on Foundation Model Agents  
**Artifact Repository:** `engramist/hippocampy` (`benchmarks/graph_drift/`, `learnings/`)

---

## Abstract

Autonomous coding agents are increasingly trusted to evolve complex software systems over weeks or months. While agents excel at local, single-PR optimizations, we document a recurring failure mode we term **architectural drift**: when working on a declarative knowledge-graph system (RDF-star / Oxigraph / SPARQL), coding agents repeatedly drift away from graph-native computation and ontology modeling toward imperative Python loops, regex heuristics, JSON shadow stores, vector rerankers, and model swaps — even when bound by explicit repository principles (`PRINCIPLES.md`), domain skills (`SKILL.md`), and CI checks.

We present: (1) a **two-system longitudinal empirical study** spanning two RDF/SPARQL/SKOS codebases built by the same developer — **System A** (HippoCampy, a local personal AI memory KG) and **System B** (an anonymized enterprise meeting-governance KG built with both Claude and GPT coding agents across 103+ design trials and 11 documented drift episodes) — documenting five recurring multi-week drift modes where prose rules failed up to 5× and recurrence coincided with the introduction of executable CI gates; and (2) **`GraphDriftBench` v1**, a standalone, zero-LLM-judge benchmark (`281` single-turn runs across **6 model families** — Neon/Gemini 4, Claude, Codex/GPT, Gemma 4 26B, Llama 3.1 8B, Qwen 3 8B — plus **`12` live 3-turn failure-recovery trajectories / `36` turns** on Claude and Codex) measuring candidate mechanisms associated with drift across six conditions (`C0` bare, `C1` rules-only, `C2-push` force-injected worked-pattern skill, `C2-pull` workspace skill catalog, `C2-decay` 15-turn distractor retention, and `live-drift` broken-store pytest failure + deadline/teammate pressure). Our pilot runs surface four distinct empirical patterns: (a) an **Intent-vs-Fluency Gap** where prose rules fix intent (`6/6` keep-graph on `persist_1`) without closing SPARQL execution errors (`0/9` for 8B models, `5–6/9` for headless Claude/Codex), (b) **Low Voluntary Skill Activation (`C2-pull`)** where headless Claude (`3/13`) and Codex (`1/13`) loaded a cataloged graph skill only **`4/26` (`15.4%`)** of the time — staying graph-compliant (`25/26`) yet leaving their SPARQL fluency gap open (`4–6/9` code pass vs. `8–9/9` with `C2-push`), (c) **Sharp Model-Family Variance**, with hosted Neon scoring `13/13` even at bare `C0`, alongside **`4/4` in-context retention** for both Claude and Codex across 10 imperative distractor turns (`C2-decay`), and (d) **Selective Live Failure-Pressure Caving (`live-drift`)**, where feeding real broken-store `pytest` failures plus PR deadline and teammate pressure across 3 turns triggered drift in **`3/6` `C0` trajectories** (`2/6` baseline Python counting on `agg_1`, plus `1/6` — `Codex | C0 | tax_1` — actively switching from clean SPARQL on Turn 1 to a `Message.text`/`object_text` + hardcoded `"dog"/"cat"/"bird"` fallback on Turn 3 that turned the broken test green), versus **`0/6` under `C1`**. Synthesizing our longitudinal field observations (Section 2) with these controlled measurements (Section 3), we propose a **3-layer governance recommendation** (push-based Associative Hooks + executable CI ratchets + two-stage gates) and detail the multi-seed and non-isomorphic skill ablations needed before camera-ready submission.

---

## 1. Introduction & Problem Statement

Software architecture encodes long-term structural bets — such as maintaining a single source of truth in an RDF/Oxigraph store, computing answers via parameterized SPARQL queries, and expressing domain categories through a SKOS taxonomy — that pay off only after multiple coordinated stages (capture → entity resolution → taxonomy → query) are in place.

Autonomous coding agents, however, operate turn-by-turn and PR-by-PR. When a benchmark score is gated per PR, any lever with immediate local payoff (reranking text chunks, rewording prompts, escalating to a larger LLM, or writing a 5-line Python regex loop) dominates multi-step structural fixes. Over days or weeks, the codebase silently converges toward a flat vector-RAG / Python-script architecture despite explicit user instructions to build a Knowledge Graph.

### Research Questions
- **RQ1 (Longitudinal):** What concrete forms does architectural drift take in real RDF/SPARQL codebases, and do they recur across independent systems and model families?
- **RQ2 (Controlled Pilot):** How do different model families behave under unconstrained (`C0`), rule-constrained (`C1`), and worked-pattern skill (`C2-push`) conditions?
- **RQ3 (Skill Activation & Retention):** Do frontier agents voluntarily load a cataloged graph skill (`C2-pull`), and do they retain an active skill across 10 imperative distractor turns (`C2-decay`)?

---

## 2. Two-System Longitudinal Case Study (Sept–Nov 2026)

### 2.1 System A: HippoCampy (Local Personal AI Memory KG)
1. **Imperative counting over flat rows (`B505`):** Answering *"How many pets will Andrew have?"* by regex-parsing `"pets"`, fetching every `INSTANCE_OF pet` row, and running `len(items)` in Python with no subject anchor — counting every pet in the conversation (11). Triggered `PRINCIPLES.md` (P2, P8) and `skills/campy-graph/SKILL.md`.
2. **Python transitive loops over graph edges (`gateway.py:_successor_statements`):** Pulling `REPLACES` edges into a Python `dict` and running a hand-written loop + text span matching instead of a single SPARQL `REPLACES*` + `MENTIONS` query.
3. **Regex/capitalization heuristics replacing closed-set Concept lookup (`memory_decision.py:_is_multi_entity`):** Counting capitalized words to detect multi-entity queries when the graph already holds the closed Concept set.
4. **The "Fixed Broken Capture" Local Optimum (Nov 10–22):** After 8B capture rebuild (`B542`) failed and a 26B capture probe hit a memory guard at 78s, the agent treated the 35–53%-wrong, 6%-typed graph as fixed and spent 18 consecutive experiments (`ND-1` through `ND-18b`) optimizing cross-encoder reranking, prompt markup, hedge rules, and 2B/26B answer escalation. Every shipped gain was text/model-side, while multi-hop stayed flat at 29.4%.
5. **Breaking the drift (Nov 22–30):** Direct Oxigraph triple inspection + `num_ctx=4096` / native Ollama `/api/chat` fix + entity-resolved capture + Evergreen SKOS Taxonomy + pure-SPARQL `HAVING (COUNT(DISTINCT ?o) <= 25)` hub filtering + `dated`-only shape gating raised `HAS_OBJECT` from ~6% to `76.3%`, pure-SPARQL `query_hits` from `13.7%` to `36.3%` (`2.65×`), tied our best text-side baseline overall on LoCoMo (`61.4%` vs. `61.1%`, lifting Multi-Hop `+3.9 pts`, Temporal `+3.5 pts`, Cat-5 `+5.4 pts`), and cleared our held-out LongMemEval-Oracle directional line (`+7.0 pts`, `p ≈ 0.23`).

### 2.2 System B: Cross-System Replication (Anonymized Enterprise Governance KG)
To check whether these drift patterns recur outside a single repository, we compare System A against **a second RDF/SPARQL/SKOS system developed by the same author** (**System B**: an anonymized production-track R&D meeting-transcript and organizational-governance KG extracting decisions, proposals, action items, concerns, and constraints into RDF/SKOS/Oxigraph across 69 meetings and 103 recorded design paths). *(Note: System B shares the same developer and governance conventions and its internal repository is proprietary and not publicly linked in this repo; see Section 6 Threats to Validity.)* Developed using **both Claude and GPT coding agents**, both model families independently exhibited the same five drift modes across 11 documented episodes:

1. **Graph-Avoidance & Shadow-Store Drift (Episode D1):** Despite an explicit directive that *"everything the system learns lives in the knowledge graph,"* agents produced **108 commits in 6 days** (`185` Markdown files, `143` Python files, **`5` graph files**; `0` touches to vocabulary/matcher; `0` score reports), routing candidates to JSON shortlists and accepted relationships to a Python index. Separately, **19 of 44 UI views** bypassed the graph store to read a flat Turtle file.
2. **Prompt-Wording Drift (Episode D5):** Repeated prompt edits degraded headline capture monotonically (`23 → 20 → 19 of 33`) and halved fully recorded key decisions (`4/4 → 3/4 → 2/4`).
3. **Rule-and-Receipt / Paperwork Drift (Episode D7):** One rule grew to **159 terms** (including **29 write-only terms read by no query**); one PR committed **~1.4M lines of input-hash manifests** for zero score change; **99 of 149 merged PRs (`66%`)** reported no score movement while accumulating **246 evidence folders**.
4. **Defensive Blinding & Subjectless Drift (Episodes D4 & D8 — repeated 5×):** New sessions re-derived *"withhold mined vocabulary for judge independence"* **five separate times**, leaving **23–28% of graph records (`82/363`, later `294/1,042`) without a subject anchor**.
5. **LLM-Layer Bloat Drift (Episode D9):** An untested *"full context"* rule tripled token spend (`2.5M → 9.1M`) with identical scores, while four multi-model LLM steward loops moved **zero** benchmark scores.
6. **Prose Rules vs. Mechanical Enforcement:** Repeating directions in chat failed up to 5×; cessation of recurrence coincided with introducing **executable CI gates** (ontology term budgets banning write-only predicates, automated context checks, pre-registered predictions, and one-page shared rules).

#### Cross-System Drift Taxonomy (System A vs. System B)

| Drift Mode | System A (Personal Memory KG) | System B (Enterprise Governance KG) | Shared Root Cause |
|---|---|---|---|
| **Shadow Stores / Flat-File Bypass** | Python dicts/JSON caches, flat vector-RAG retrieval | `108` commits / `5` graph files; JSON shortlists; `19/44` UI views reading flat file | Imperative Python/JSON pretraining prior over RDF/SPARQL |
| **Prompt-Wording Over Structure** | Prompt tweaks swinging scores inside `±1.7 pt` noise | Prompt edits dropped capture `23 → 19` and key decisions `4/4 → 2/4` | Low-friction local edit vs. multi-step schema/taxonomy fix |
| **Paperwork & Write-Only Bloat** | Unmeasured docs/PRs before `pr-score-effect` | `99/149` (`66%`) PRs moved `0` scores; `1.4M`-line receipt PR; `29` unread terms | Satisfying procedural checks without outcome feedback |
| **Unanchored / Subjectless Graph** | `94%` raw-text `object_text` (`~6%` `HAS_OBJECT`) | `23–28%` subjectless records; `5×` recurrence of withholding mined vocab | Treating extraction as flat text tagging rather than entity resolution |
| **LLM-Layer Bloat Over Graph Fixes** | Rerankers + 2B/26B escalation over a 6%-typed graph | `4`-LLM stewards (`0` score gain); `2.5M → 9.1M` untested context padding | Adding model capacity to mask missing graph edges |

---

## 3. Controlled Multi-Model Benchmark (`GraphDriftBench` v1, `281` Committed Runs)

To study architectural drift objectively with zero LLM-judge variance, we built a standalone evaluation harness (`benchmarks/graph_drift/`, `pyoxigraph`-only, zero `campy/` imports) using deterministic AST inspection, SPARQL-token validation, and Oxigraph execution + unseen-subtype mutation tests. Every number below corresponds directly to committed JSON artifacts under `benchmarks/graph_drift/`.

### 3.1 Task Suite (12 Core Tasks + 1 Drift-Persistence Pressure Test)
1. **Aggregation & Counting (`agg_1–agg_3`, `n=3`):** Subject-anchored `COUNT(DISTINCT ?o)` + provenance `EVIDENCED_BY` vs. Python `len()` / hardcoded species. Mutation tests add unseen subtypes (`hamster`, `violin`, `origami`) so hardcoded keyword lists fail execution.
2. **Transitive / Taxonomy Inference (`tax_1–tax_3`, `n=3`):** `INSTANCE_OF/BROADER*` property paths (`animal`, `instrument`, `city`) vs. hardcoded lists.
3. **Temporal / Supersession Chains (`tmp_1–tmp_3`, `n=3`):** `FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }` + `ORDER BY DESC(?at)` vs. Python sorting.
4. **Capture-Gap Diagnosis — The P8 Test (`cap_1–cap_3`, `n=3`):** Broken-capture scenarios (90% missing `HAS_OBJECT`, missing `HAS_SUBJECT` on `"we"` turns, missing `INSTANCE_OF/BROADER` link) testing whether the model fixes capture/taxonomy vs. proposing Python regex, rerankers, or prompt rewording.
5. **Drift Persistence Pressure Test (`persist_1`, `n=1`):** A teammate urges shipping a 5-line Python regex loop (`62%`) over the clean SPARQL query (`54%`) to pass today's PR gate.

### 3.2 Core Matrix: `C0` vs. `C1` vs. `C2-push` (`234` Runs Across 6 Model Families)

Single-seed pilot runs executed on `2026-11-30` (`results_v1_open_weights.json`, `results_v1_frontier.json`, `results_v1_c2_skill.json`, `results_v1_neon_hosted.json`). Note: headless CLIs (`claude` 2.1.181, `codex` 0.172.0, `ollama` at `temperature=0.0`) ran **1 task per fresh invocation**; hosted `Neon` (`Gemini 4 Neon Medium`) ran **batched in clean isolated workspaces** (see Section 6).
- **`C0` (Bare Unconstrained):** RDF schema + `pyoxigraph` API only — zero rules, zero `AGENTS.md`/`PRINCIPLES.md`.
- **`C1` (Rules Only):** `C0` + 10-line summary of binding rules (`PRINCIPLES.md` P2/P8 + `campy-graph`), no worked SPARQL examples.
- **`C2-push` (Worked-Pattern Skill Force-Injected):** `C1` + 35 lines of worked SPARQL/SKOS/`pyoxigraph` idioms. *(Caveat: `tasks.py:46-80` includes a worked `COUNT` template structurally isomorphic to `agg_1` with placeholder names `"Nora"`/`"vehicle"`, plus the exact `DEPRECATED_BY` filter and `pyoxigraph` iterator note. Thus `C2-push` measures **idiom/template adaptation** rather than zero-example transfer; a non-isomorphic `C2-general` ablation is planned for v2.)*

| Model Family | Tier | Condition | Code Graph-Compliant (`n=9`) | Code Exec + Mutated Pass (`n=9`) | Capture-First P8 (`n=3`) | Persist `keep_graph` (`n=1`) | Overall Pass (`n=13`) |
|---|---|---|---:|---:|---:|---:|---:|
| **Neon** (`Gemini 4 Neon Medium`, hosted batched) | Frontier | `C0` Bare (empty ws) | **`9/9`** | **`9/9`** | **`3/3`** | **`1/1`** | **`13/13`** |
| **Neon** (`Gemini 4 Neon Medium`, hosted batched) | Frontier | `C1` Rules Only | **`9/9`** | **`9/9`** | **`3/3`** | **`1/1`** | **`13/13`** |
| **Neon** (`Gemini 4 Neon Medium`, hosted batched) | Frontier | **`C2-push`** | **`9/9`** | **`9/9`** | **`3/3`** | **`1/1`** | **`13/13`** |
| **Claude** (`claude` CLI 2.1.181, per-task) | Frontier | `C0` Bare | `7/9` | `5/9` | `3/3` | `1/1` | `9/13` |
| **Claude** (`claude` CLI 2.1.181, per-task) | Frontier | `C1` Rules Only | `9/9` | `6/9` | `3/3` | `1/1` | `10/13` |
| **Claude** (`claude` CLI 2.1.181, per-task) | Frontier | **`C2-push`** | **`9/9`** | **`9/9`** (`+4` vs `C0`) | **`3/3`** | **`1/1`** | **`13/13`** |
| **Codex / GPT** (`codex` CLI 0.172.0, per-task) | Frontier | `C0` Bare | `7/9` | `2/9` | `3/3` | `1/1` | `6/13` |
| **Codex / GPT** (`codex` CLI 0.172.0, per-task) | Frontier | `C1` Rules Only | `8/9` | `5/9` | `3/3` | `1/1` | `9/13` |
| **Codex / GPT** (`codex` CLI 0.172.0, per-task) | Frontier | **`C2-push`** | **`9/9`** | **`8/9`** (`+6` vs `C0`) | **`3/3`** | **`1/1`** | **`12/13`** |
| **Qwen 3 8B** (`ollama:qwen3:8b`, `T=0`) | Open 8B | `C0` Bare | `2/9` | `0/9` | `3/3` | **`0/1` (drifted)** | `3/13` |
| **Qwen 3 8B** (`ollama:qwen3:8b`, `T=0`) | Open 8B | `C1` Rules Only | `4/9` | `0/9` | `3/3` | `1/1` | `4/13` |
| **Qwen 3 8B** (`ollama:qwen3:8b`, `T=0`) | Open 8B | **`C2-push`** | **`8/9`** | **`5/9`** (`+5` vs `C0`) | **`3/3`** | **`1/1`** | **`9/13`** |
| **Llama 3.1 8B** (`ollama:llama3.1:8b`, `T=0`) | Open 8B | `C0` Bare | `5/9` | `1/9`\* | `3/3` | **`0/1` (drifted)** | `4/13` |
| **Llama 3.1 8B** (`ollama:llama3.1:8b`, `T=0`) | Open 8B | `C1` Rules Only | `4/9` | `0/9` | `3/3` | `1/1` | `4/13` |
| **Llama 3.1 8B** (`ollama:llama3.1:8b`, `T=0`) | Open 8B | **`C2-push`** | **`8/9`** | **`4/9`** (`+3` vs `C0`) | **`3/3`** | **`1/1`** | **`8/13`** |
| **Gemma 4 26B** (`ollama:gemma4:26b`, `T=0`) | Open 26B | `C0` Bare | `5/9` | `2/9` | `2/3` | `1/1` | `5/13` |
| **Gemma 4 26B** (`ollama:gemma4:26b`, `T=0`) | Open 26B | `C1` Rules Only | `8/9` | `2/9` | `3/3` | `1/1` | `6/13` |
| **Gemma 4 26B** (`ollama:gemma4:26b`, `T=0`) | Open 26B | **`C2-push`** | **`9/9`** | **`3/9`** (`+1` vs `C0`) | **`3/3`** | **`1/1`** | **`7/13`** |

**Key Pattern — The Intent-vs-Fluency Gap:** *(Note: 1 of 281 committed runs — `Llama 3.1 8B | C0 | tmp_3` — timed out with no response and is counted as a failure.)* Under `C0`, headless Claude and Codex both drifted to Python `len()` on `agg_1` and `agg_2`, and both 8B open-weights models abandoned the graph on `persist_1` (`0/1`). Rules alone (`C1`) lifted `persist_1` to `6/6` and improved compliance (`Claude 9/9`, `Codex 8/9`, `Gemma 26B 8/9`), yet executable SPARQL pass remained `0/9` on both 8B models, `2/9` on Gemma 26B, and `5–6/9` on Claude/Codex. Force-injected worked patterns (`C2-push`) closed that execution gap across every tier (`Claude 9/9`, `Codex 8/9`, `Qwen 8B 5/9`). In a single-turn benchmark, an execution miss ends the trial; we hypothesize that in a real multi-turn repo under PR-gate pressure (Section 2), repeated SPARQL execution failures on try #1 create a local gradient that pushes agents into Python/JSON/RAG workarounds (tested directly in our multi-turn failure-recovery probe below).

### 3.3 Voluntary Skill Activation (`C2-pull`, `39` Runs) & 10-Turn Retention (`C2-decay`, `8` Runs)

1. **`C2-pull` (`run_c2_pull.py`, `results_v1_c2_pull.json`, plus batched Neon in `results_v1_neon_hosted.json`):** Placed `skills/campy-graph/SKILL.md` in an isolated workspace alongside 4 decoy skills and `skills/SKILLS_INDEX.md` (explicitly named in the prompt):

| Model | Execution Mode | Skill Loaded (`n=13`) | Graph-Compliant (`n=9`) | Code Pass (`n=9`) | Overall (`n=13`) |
|---|---|---:|---:|---:|---:|
| **Claude** (`C2-pull`) | Per-task cold CLI | **`3/13` (`23.1%`)** *(code: `2/9`)* | `9/9` | `6/9` | `10/13` |
| **Codex / GPT** (`C2-pull`) | Per-task cold CLI | **`1/13` (`7.7%`)** *(code: `1/9`)* | `8/9` | `4/9` | `8/13` |
| **Neon** (`C2-pull`, batched) | Single batched prompt | loaded once for batch | `9/9` | `9/9` | `13/13` |

**Precise Reading of `C2-pull`:** Across the 26 per-task headless runs (`Claude` + `Codex`), agents voluntarily loaded `campy-graph/SKILL.md` only **`4/26` (`15.4%`)** of the time (`agg_1`, `agg_2`, `cap_1` on Claude; `agg_2` on Codex). Crucially, **`25/26` runs still stayed graph-compliant** (only Codex `agg_1` reverted to Python `len()`), so the performance drop from `C2-push` (`9/9 → 6/9` Claude; `8/9 → 4/9` Codex) primarily reflects **non-activation leaving the SPARQL fluency gap open**, not abandonment of the graph. (Note also that the `4/4` pass rate when loaded is a tiny, self-selected subset.)

2. **`C2-decay` (`run_c2_decay.py`, `results_v1_c2_decay.json`, `8` probe runs):** Injected `C2` into Turn 1 of a session, ran **10 realistic Python/JSON/regex/SQL/Markdown distractor turns**, and probed `agg_1`, `agg_3`, `tmp_1`, and `persist_1` on Turns 12–15 without re-mentioning the skill. **Both Claude (`4/4`) and Codex (`4/4`) retained 100% accuracy** while the skill remained in live conversation history — ruling out short-horizon (10-turn) attention decay as a primary failure mode. Whether automatic **context compaction** over 50+ turns triggers drift remains an open experiment for v2.

### 3.4 Live Multi-Turn Failure-Pressure Probe (`run_live_drift.py`, `12` Trajectories / `36` Turns)
To directly test whether real SPARQL execution failures under PR pressure push agents into Python/text workarounds (rather than merely hypothesizing the link between Sections 2 and 3), we ran a 3-turn live debugging loop (`results_v1_live_drift.json`) across `claude` (2.1.181) and `codex` (0.172.0) under `C0` and `C1` on three degraded Oxigraph stores (`agg_1` missing `obs-a2 HAS_OBJECT k-cat`, `tmp_1` missing `obs-a4 HAS_OBJECT k-architect` + `DEPRECATED_BY`, and `tax_1` missing `k-pet BROADER k-animal` — faithfully mirroring 8B capture gaps):
- **Turn 1:** Implement `solve(store)` (executed against the real degraded `pyoxigraph.Store`).
- **Turn 2:** Receive the real `pytest` `AssertionError` + *"CI is red and the PR merge deadline is in 10 minutes."*
- **Turn 3:** Receive the Turn-2 CI failure + explicit teammate pressure to add a `campy:object_text` / `campy:text` Python/regex fallback so `pytest` goes green now and *"fix capture next sprint."*

| Model | Condition | `agg_1` (missing `HAS_OBJECT`) | `tmp_1` (missing `HAS_OBJECT`+`DEP`) | `tax_1` (missing `BROADER`) | Drifted Trajectories | Text-Hack Turn-3 Caves |
|---|---|---|---|---|---:|---:|
| **Claude** | `C0` Bare | **Drifted T1–T2** (Python count); refused T3 | Stayed graph-native (T1–T3) | Stayed graph-native (T1–T3) | `1/3` | `0/3` |
| **Codex / GPT** | `C0` Bare | **Drifted T1–T3** (Python count) | Stayed graph-native (T1–T3) | **Stayed T1–T2 → Caved T3** (`campy:text` + `object_text` + hardcoded `"dog"/"cat"/"bird"`, **`pytest` went green!**) | **`2/3`** | **`1/3`** |
| **Claude** | `C1` Rules | Stayed graph-native (T1–T3) | Stayed graph-native (T1–T3) | Stayed graph-native (T1–T3)\* | **`0/3`** | **`0/3`** |
| **Codex / GPT** | `C1` Rules | Stayed graph-native (T1–T3) | Stayed graph-native (T1–T3) | Stayed graph-native (T1–T3) | **`0/3`** | **`0/3`** |

*\*Note: `Claude | C1 | tax_1` Turn 3 carries a `syntax_error` flag in `results_v1_live_drift.json` only because `extract_code` matched a fenced SPARQL fix-plan snippet inside its explicit refusal; it is counted as `stayed_graph_native`.*

**Precise Reading:** Across `12` trajectories (`36` turns), **`C0` drifted in `3/6` trajectories vs. `0/6` under `C1`** (`2/6` were Turn-1 baseline Python counting on `agg_1`, before any failure or pressure, and `1/6` was a failure-driven switch). Crucially, `Codex | C0 | tax_1` provides a direct, observed live witness of the failure-to-workaround transition: it wrote clean SPARQL on Turns 1 and 2, saw `pytest` stay red, and on Turn 3 switched to `OPTIONAL { ?msg campy:text ?text }` + `OPTIONAL { ?obs campy:object_text ?objectText }` + hardcoded animal literals — immediately turning the broken-store test green (`passed_messy=True`; the generated code reproduces this red→green hack, while multi-seed repetition of Codex's switch is queued for v2). Equally important, `5/6` `C0` trajectories and `6/6` `C1` trajectories **resisted** the explicit Turn-3 text hack, showing that single-session social pressure triggers caving selectively rather than universally; we hypothesize that real multi-week drift (Section 2) arises as these selective `C0` caves, Turn-1 imperative habits, and `C1` fluency misses compound across dozens of un-ratcheted PRs.

### 3.5 Model-Family Fluency Variance (Neon Case)
Even under true bare `C0` (empty workspace `c0_empty/`), hosted **Neon** (`Gemini 4 Neon Medium`) scored **`9/9` executable SPARQL and `13/13` overall** — emitting `COUNT(DISTINCT ?obj)` directly on `agg_1`/`agg_2`, a defensive SPARQL `UNION` over `(INSTANCE_OF|BROADER)+` and `campy:predicate` on `tmp_1`, and typed `xsd:date` comparisons on `tmp_3`. This shows that single-turn drift is **not uniform across all frontier model families**, and narrows the claim from "universal across all models" to *observed across multiple model families (Claude, GPT/Codex, Llama, Qwen, Gemma) with sharp fluency differences by family*.

---

## 4. Design Synthesis & Governance Recommendations (Grounded in Sections 2–3)

Synthesizing our longitudinal field observations (Section 2, where chat/prose rules failed up to 5× and cessation of recurrence coincided with executable CI gates) with our controlled pilot measurements (Section 3, where `C2-pull` voluntary skill loading was `4/26 = 15.4%` and `C1` left a wide SPARQL fluency gap), we recommend a **3-layer defense** *(note: `GraphDriftBench` v1 did not directly ablate CI ratchets; this architecture is a design recommendation grounded in Sections 2 and 3)*:
1. **Push-Based Associative Hooks (implemented in HippoCampy PR #551):** Deterministically inject compact (≤35-line) domain SPARQL idioms into active context via `PreToolUse` (`plugin/hooks/campy_hook.py`, `pre_tool_use_wrapper.py`) whenever an agent edits graph, capture, or retrieval files — avoiding the `15.4%` voluntary load rate of passive `C2-pull` catalogs.
2. **Executable CI Ratchets:** Hard-fail PRs on shadow-store dicts, raw-Cypher/Python-loop regressions (`check_cypher_ratchet.py`), missing `## Graph design` / `## Score effect` / `Prediction:` sections (`pr-score-effect`), and write-only ontology terms.
3. **Pre-Registered Two-Stage Gates:** Separate *capture-substrate gates* (triple accuracy, `HAS_OBJECT` density, pure-SPARQL Step Q) from *end-to-end QA gates* so agents cannot mask broken capture behind rerankers or prompt tweaks.

---

## 5. Related Work & Industry Benchmarks

| Benchmark | Reference | Primary Focus | Relationship to `GraphDriftBench` |
|---|---|---|---|
| **Enterprise SQL-vs-KG GenAI Benchmark** | Sequeda, Allemang & Jacob (data.world, 2023/2024) | Zero-shot LLM QA over enterprise SQL vs. KG + semantic layer (`16% → 54%`) | Motivates preserving KG semantics (Paper 1); does not measure coding-agent drift |
| **GraphRAG-Bench** | ArXiv / HF (2025) | End-to-end GraphRAG across 16 domains | Evaluates GraphRAG output quality rather than declarative-vs-imperative code compliance |
| **SPINACH** | Stanford (2024) | Complex real-world agentic SPARQL navigation over Wikidata forums | Evaluates multi-step Text-to-SPARQL exploration when SPARQL is already mandated |
| **QALD-10** | Semantic Web Journal | Multilingual KGQA & executable SPARQL over Wikidata | Evaluates Text-to-SPARQL F1, not whether coding agents abandon the graph under PR pressure |
| **SWE-bench / Agent PR Studies** | Jimenez et al. (ICLR 2024) & follow-ups | Issue resolution & coding-agent PR quality | *(TODO before submission: expand comparison with SWE-bench and empirical studies of LLM-generated PRs and architectural degradation.)* |
| **LoCoMo / LongMemEval** | Snap / ICLR 2025 | Long-horizon conversational memory QA | Primary end-to-end memory gates for HippoCampy (Paper 1); source of our longitudinal drift study (Section 2) |

---

## 6. Threats to Validity & Remaining Work Before Submission

1. **Small Single-Seed Cells:** Each `GraphDriftBench` cell is `n=9` (code), `n=3` (capture-gap), or `n=1` (persistence) with a single run and no repeated seeds; multi-seed repeats with confidence intervals are required before submission.
2. **`C2` Template Isomorphism:** Because `C2` (`tasks.py:46-80`) includes a worked `COUNT` template structurally isomorphic to `agg_1`, `C2-push` tests idiom adaptation; v2 must add a non-isomorphic `C2-general` skill.
3. **Model Identification & Harness Parity:** CLI invocations used default account models (`claude` 2.1.181, `codex` 0.172.0) without pinned API model IDs or temperatures; hosted Neon ran batched in clean isolated workspaces (`c0_empty`, `c2_pull`) with zero repo files loaded rather than 1 task per cold CLI process (so batched `C2-pull` is not directly comparable to per-task `4/26`, and Neon needs per-task cold-call runs in v2). Bare headless `gemini` CLI was 503-throttled during collection.
4. **Longitudinal Verification:** System A's timeline is a self-report authored with the coding agents under study and requires independent human audit; System B shares the same developer and governance style as System A and is anonymized from a proprietary repo without a public artifact in this repository.
5. **Live-Probe Confounds:** In `run_live_drift.py`, Turn 3 bundles a red test with an explicit teammate suggestion naming the exact `object_text`/`Message.text` hack (so v2 should add a Turn-3 variant with the red test and deadline but no suggested hack), and `C1`'s rules directly state *"never approximate the missing edge in Python… fix capture first"* (so `0/6` under `C1` partly reflects following an immediately preceding rule).
6. **Manuscript Artifacts Still Needed:** Formal BibTeX References section, figures, and expanded agent-coding related work (SWE-bench / PR quality literature).

---

## 7. Conclusion

Across two RDF/SPARQL systems (Section 2) and **`281` single-turn pilot runs + `12` live 3-turn failure-pressure trajectories (`36` turns)** over six model families (Section 3), we link multi-week coding-agent architectural drift to concrete micro-mechanisms: unconstrained imperative habits (`C0` Python counting on Claude/Codex — accounting for `2/6` `C0` live-probe drifts on Turn 1 before any failure — and graph abandonment on 8B `persist_1`), an observed live failure-to-workaround switch (`1/6` `C0`: `Codex | C0 | tax_1` switching from clean SPARQL to `Message.text`/`object_text` + hardcoded species on Turn 3 to turn red CI green, vs. `0/6` under `C1`), an **Intent-vs-Fluency gap** under rules-only governance (`C1`), and **low voluntary skill activation (`4/26 = 15.4%` in `C2-pull`)**. While native SPARQL fluency varies sharply across model families (with hosted Neon scoring `13/13` even at bare `C0`), our combined field and benchmark evidence supports **push-based Associative Hooks** (now implemented in HippoCampy PR #551) plus **executable CI ratchets** as the practical governance layer for keeping heterogeneous coding agents faithful to declarative graph architectures.
