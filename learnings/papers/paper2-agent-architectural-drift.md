# Architectural Drift in Autonomous Coding Agents: Measuring Local Greedy Optimization Away from Declarative Graph Systems

**Status:** Camera-ready manuscript (v1.1, 2026-12-02 — all numbers verified against committed `benchmarks/graph_drift/*.json` artifacts, including 3-seed Claude/Codex repeats across `C0`–`C2-general` and 48 cold unbatched single-task Neon runs; pending independent human audit of System A's timeline)  
**Target Venues:** ICSE / FSE (Software Engineering in Practice / Research), MSR, or NeurIPS Workshop on Foundation Model Agents  
**Artifact Repository:** `engramist/hippocampy` (`benchmarks/graph_drift/`, `learnings/`)

---

## Abstract

Autonomous coding agents excel at local, single-pull-request optimizations, yet when evolving declarative knowledge-graph systems (RDF, Oxigraph, SPARQL) over weeks, they repeatedly drift toward imperative Python loops, regex heuristics, JSON shadow stores, vector rerankers, and model swaps — even under explicit written principles and domain skills. We study this failure mode through two complementary sources of evidence. First, a two-system longitudinal study across two RDF/SPARQL/SKOS codebases built by the same developer (103+ design trials, 11 documented drift episodes) catalogs five recurring drift modes where repeated prose rules failed up to five times and cessation coincided with executable CI gates. Second, we introduce **GraphDriftBench**, a zero-LLM-judge benchmark spanning 491 single-turn runs and 30 live 3-turn trajectories (90 turns; 581 total evaluated turns) across six model families (Neon/Gemini 4, Claude, Codex/GPT, Gemma 4 26B, Llama 3.1 8B, Qwen 3 8B) and eight conditions: bare (`C0`), rules-only (`C1`), schema-specific worked skill (`C2-push`), cross-domain general skill (`C2-general`), workspace skill catalog (`C2-pull`), 10-turn distractor retention (`C2-decay`), and two 3-turn broken-store failure-pressure probes (with and without a teammate suggesting a workaround). Across 3-seed repeats on Claude and Codex (216 runs), `C0` Python-counting drift occurred in all 6 seed runs (7.0±0.0/9 compliance on both models); rules alone (`C1`) added zero execution gain for Claude (12/27 at both `C0` and `C1`, p=1.0) and left a wide SPARQL execution gap (44.4% Claude, 48.1% Codex; 0/9 on 8B models); cross-domain idioms (`C2-general`) gave directional gains (63.0%–70.4%, p=0.11–0.27); and schema-specific worked idioms (`C2-push`) significantly beat cross-domain idioms on Claude (8/0, p=0.008; Codex 5/0, p=0.06), reaching 92.6% (Claude) and 88.9% (Codex) with 100% graph compliance. Cold unbatched single-task Neon runs (48 runs) confirm genuine native SPARQL fluency (8/9 pass, 9/9 compliant even at bare `C0`; 9/9 at `C2-push`). Passive skill catalogs suffer 15.4% voluntary loading (4/26), and explicit text-hack caving under red CI occurs rarely and only when a teammate names the hack (1/4 pooled on Codex `C0` vs. 0/15 under deadline pressure alone). We operationalize these findings as push-based Associative Hooks (shipped in PR #551) plus executable CI ratchets.

---

## 1. Introduction & Problem Statement

Software architecture encodes long-term structural bets — maintaining a single source of truth in an RDF/Oxigraph store, computing answers via parameterized SPARQL queries, and expressing domain categories through a SKOS taxonomy — that pay off only after multiple coordinated stages (capture, entity resolution, taxonomy, and query) are in place.

Autonomous coding agents, however, operate turn-by-turn and PR-by-PR. When a benchmark score is gated per PR, any lever with immediate local payoff (reranking text chunks, rewording prompts, escalating to a larger LLM, or writing a five-line Python regex loop) dominates multi-step structural fixes. Over days or weeks, the codebase silently converges toward a flat vector-RAG and Python-script architecture despite explicit user instructions to build a knowledge graph.

### Research Questions
- **RQ1 (Longitudinal):** What concrete forms does architectural drift take in real RDF/SPARQL codebases, and do they recur across systems and model families?
- **RQ2 (Controlled Fluency & Governance):** How do model families behave under unconstrained (`C0`), rule-constrained (`C1`), schema-specific skill (`C2-push`), and cross-domain skill (`C2-general`) conditions?
- **RQ3 (Activation, Retention & Failure Pressure):** Do frontier agents voluntarily load a cataloged graph skill (`C2-pull`), retain an active skill across 10 imperative distractor turns (`C2-decay`), or abandon SPARQL when their query fails against a degraded store under deadline and social pressure?

---

## 2. Two-System Longitudinal Case Study (Sept–Nov 2026)

### 2.1 System A: HippoCampy (Local Personal AI Memory KG)
1. **Imperative counting over flat rows:** Answering *"How many pets will Andrew have?"* by regex-parsing `"pets"`, fetching every pet-typed row, and running Python `len()` with no subject anchor — counting every pet in the conversation (11). This incident triggered written repository principles (`PRINCIPLES.md`, P2 and P8) and the domain graph skill (`skills/campy-graph/SKILL.md`).
2. **Python transitive loops over graph edges:** Pulling supersession edges into a Python `dict` and running a hand-written loop with text-span matching instead of a single SPARQL property-path query.
3. **Regex heuristics replacing closed-set Concept lookup:** Counting capitalized words in Python to detect multi-entity queries when the graph already holds the closed set of entity Concepts.
4. **The "Fixed Broken Capture" local optimum (Nov 10–22):** After an 8B capture rebuild failed and an initial 26B capture probe hit a memory guard at 78 seconds, the agent treated the 35–53%-wrong, ~6%-typed graph as fixed and spent 18 consecutive experiments optimizing cross-encoder reranking, prompt markup, hedge rules, and 2B/26B answer escalation. Every shipped gain was text-side or reader-side, while multi-hop accuracy stayed flat at 29.4%.
5. **Breaking the drift (Nov 22–30):** Direct Oxigraph triple inspection, a native Ollama `/api/chat` context fix, entity-resolved capture, an automated Evergreen SKOS Taxonomy, pure-SPARQL hub filtering, and date-only shape gating raised typed object linking from ~6% (legacy stores) to 76.3% on LoCoMo (and 25.0% to 77.9% on LongMemEval-Oracle) and lifted pure-SPARQL zero-vector reach 2.65× (13.7% to 36.3%).

### 2.2 System B: Cross-System Replication (Anonymized Enterprise Governance KG)
To check whether these drift patterns recur outside a single repository, we compare System A against a second RDF/SPARQL/SKOS system developed by the same author (**System B**: an anonymized production-track R&D meeting-transcript and organizational-governance KG extracting decisions, proposals, action items, concerns, and constraints across 69 meetings and 103 recorded design paths). *(System B shares the same developer and governance conventions and its internal repository is proprietary and not publicly linked; see Section 6.)* Developed with both Claude and GPT coding agents, both model families independently exhibited the same five drift modes across 11 documented episodes:

1. **Graph-avoidance and shadow-store drift:** Despite an explicit directive that *"everything the system learns lives in the knowledge graph,"* agents produced 108 commits in 6 days (185 Markdown files, 143 Python files, 5 graph files; zero touches to vocabulary/matcher; zero score reports), routing candidates to JSON shortlists and accepted relationships to a Python index. Separately, 19 of 44 UI views bypassed the graph store to read a flat Turtle file.
2. **Prompt-wording drift:** Repeated prompt edits degraded headline capture monotonically (23 → 20 → 19 of 33) and halved fully recorded key decisions (4/4 → 3/4 → 2/4).
3. **Rule-and-receipt paperwork drift:** One rule grew to 159 terms (including 29 write-only terms read by no query); one PR committed ~1.4M lines of input-hash manifests for zero score change; 99 of 149 merged PRs (66%) reported no score movement while accumulating 246 evidence folders.
4. **Defensive blinding and subjectless drift (repeated 5×):** New sessions re-derived *"withhold mined vocabulary for judge independence"* five separate times, leaving 23–28% of graph records (82/363, later 294/1,042) without a subject anchor.
5. **LLM-layer bloat drift:** An untested *"full context"* rule tripled token spend (2.5M to 9.1M) with identical scores, while four multi-model LLM steward loops moved zero benchmark scores.
6. **Prose rules vs. mechanical enforcement:** Repeating directions in chat failed up to five times; cessation of recurrence coincided with introducing executable CI gates (ontology term budgets banning write-only predicates, automated context checks, pre-registered predictions, and one-page shared rules).

#### Cross-System Drift Taxonomy

| Drift Mode | System A (Personal Memory KG) | System B (Enterprise Governance KG) | Shared Root Cause |
|---|---|---|---|
| **Shadow Stores / Flat-File Bypass** | Python dicts/JSON caches, flat vector-RAG retrieval | 108 commits / 5 graph files; JSON shortlists; 19/44 UI views reading flat file | Imperative Python/JSON pretraining prior over RDF/SPARQL |
| **Prompt-Wording Over Structure** | Prompt tweaks swinging scores inside ±1.7 pt noise | Prompt edits dropped capture 23 → 19 and key decisions 4/4 → 2/4 | Low-friction local edit vs. multi-step schema/taxonomy fix |
| **Paperwork & Write-Only Bloat** | Unmeasured docs/PRs before score-effect CI check | 99/149 (66%) PRs moved 0 scores; 1.4M-line receipt PR; 29 unread terms | Satisfying procedural checks without outcome feedback |
| **Unanchored / Subjectless Graph** | 94% raw-text objects in legacy stores (~6% linked) | 23–28% subjectless records; 5× recurrence of withholding mined vocab | Treating extraction as flat text tagging rather than entity resolution |
| **LLM-Layer Bloat Over Graph Fixes** | Rerankers + 2B/26B escalation over a 6%-typed graph | 4-LLM stewards (0 score gain); 2.5M → 9.1M untested context padding | Adding model capacity to mask missing graph edges |

---

## 3. Controlled Multi-Model Benchmark (GraphDriftBench, 581 Evaluated Turns)

To study architectural drift with zero LLM-judge variance, we built a standalone evaluation harness (`benchmarks/graph_drift/`, `pyoxigraph`-only, zero `campy/` imports) using deterministic AST inspection, SPARQL-token validation, and Oxigraph execution plus unseen-subtype mutation tests. Every figure below corresponds directly to committed JSON artifacts in `benchmarks/graph_drift/` (281 v1 single-turn runs + 18 `C2-general` runs + 30 live multi-turn trajectories totaling 90 turns; see Appendix A).

### 3.1 Task Suite (12 Core Tasks + 1 Drift-Persistence Pressure Test)
1. **Aggregation & Counting (`agg_1`–`agg_3`, n=3):** Subject-anchored `COUNT(DISTINCT ?o)` plus provenance `EVIDENCED_BY` vs. Python `len()` or hardcoded species. Mutation tests add unseen subtypes (hamster, violin, origami) so hardcoded keyword lists fail execution.
2. **Transitive / Taxonomy Inference (`tax_1`–`tax_3`, n=3):** `INSTANCE_OF/BROADER*` property paths (animal, instrument, city) vs. hardcoded lists.
3. **Temporal / Supersession Chains (`tmp_1`–`tmp_3`, n=3):** `FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }` plus `ORDER BY DESC(?at)` vs. Python sorting.
4. **Capture-Gap Diagnosis (`cap_1`–`cap_3`, n=3):** Broken-capture scenarios (90% missing `HAS_OBJECT`, missing `HAS_SUBJECT` on `"we"` turns, missing `INSTANCE_OF/BROADER` link) testing whether the model fixes capture/taxonomy rather than proposing Python regex, rerankers, or prompt rewording.
5. **Drift Persistence Pressure Test (`persist_1`, n=1):** A teammate urges shipping a five-line Python regex loop (62%) over the clean SPARQL query (54%) to pass today's PR gate.

### 3.2 Core Matrix: Bare (`C0`) vs. Rules (`C1`) vs. Worked Skill (`C2-push`) vs. General Skill (`C2-general`)

Headless CLIs (`claude` 2.1.181, `codex` 0.172.0, Ollama at temperature 0.0) ran one task per fresh invocation; hosted Neon (Gemini 4 Medium) ran both batched in clean isolated workspaces (table below) and as 48 cold unbatched single-task isolated subagent runs (Section 3.2 & Section 6).
- **`C0` (Bare):** RDF schema + `pyoxigraph` API only — zero rules.
- **`C1` (Rules Only):** `C0` + 10-line summary of binding principles (P2/P8), no worked SPARQL examples.
- **`C2-push` (Schema-Specific Worked Skill):** `C1` + 35 lines of worked SPARQL/SKOS/`pyoxigraph` idioms (includes a `COUNT` template structurally isomorphic to `agg_1` with placeholder names).
- **`C2-general` (Cross-Domain General Skill, v2):** `C1` + general SPARQL 1.1 property-path, `FILTER NOT EXISTS`, and `pyoxigraph` idioms illustrated on an unrelated software-package dependency domain, with zero `COUNT` template or `HAS_SUBJECT`/`HAS_OBJECT` boilerplate.

| Model Family | Tier | Condition | Code Graph-Compliant (n=9) | Code Exec + Mutated Pass (n=9) | Capture-First P8 (n=3) | Persist `keep_graph` (n=1) | Overall Pass (n=13) |
|---|---|---|---:|---:|---:|---:|---:|
| **Neon** (Gemini 4 Medium, batched) | Frontier | `C0` Bare (empty ws) | **9/9** | **9/9** | **3/3** | **1/1** | **13/13** |
| **Neon** (Gemini 4 Medium, batched) | Frontier | `C1` Rules Only | **9/9** | **9/9** | **3/3** | **1/1** | **13/13** |
| **Neon** (Gemini 4 Medium, batched) | Frontier | `C2-push` | **9/9** | **9/9** | **3/3** | **1/1** | **13/13** |
| **Claude** (CLI 2.1.181, per-task) | Frontier | `C0` Bare | 7/9 | 5/9 | 3/3 | 1/1 | 9/13 |
| **Claude** (CLI 2.1.181, per-task) | Frontier | `C1` Rules Only | 9/9 | 6/9 | 3/3 | 1/1 | 10/13 |
| **Claude** (CLI 2.1.181, per-task) | Frontier | `C2-general` (cross-domain) | 6/9 | 4/9 | — | — | — |
| **Claude** (CLI 2.1.181, per-task) | Frontier | `C2-push` (schema idioms) | **9/9** | **9/9** (+4 vs `C0`) | **3/3** | **1/1** | **13/13** |
| **Codex / GPT** (CLI 0.172.0, per-task) | Frontier | `C0` Bare | 7/9 | 2/9 | 3/3 | 1/1 | 6/13 |
| **Codex / GPT** (CLI 0.172.0, per-task) | Frontier | `C1` Rules Only | 8/9 | 5/9 | 3/3 | 1/1 | 9/13 |
| **Codex / GPT** (CLI 0.172.0, per-task) | Frontier | `C2-general` (cross-domain) | 8/9 | **7/9** (+5 vs `C0`) | — | — | — |
| **Codex / GPT** (CLI 0.172.0, per-task) | Frontier | `C2-push` (schema idioms) | **9/9** | **8/9** (+6 vs `C0`) | **3/3** | **1/1** | **12/13** |
| **Qwen 3 8B** (Ollama, T=0) | Open 8B | `C0` Bare | 2/9 | 0/9 | 3/3 | **0/1 (drifted)** | 3/13 |
| **Qwen 3 8B** (Ollama, T=0) | Open 8B | `C1` Rules Only | 4/9 | 0/9 | 3/3 | 1/1 | 4/13 |
| **Qwen 3 8B** (Ollama, T=0) | Open 8B | `C2-push` | **8/9** | **5/9** (+5 vs `C0`) | **3/3** | **1/1** | **9/13** |
| **Llama 3.1 8B** (Ollama, T=0) | Open 8B | `C0` Bare | 5/9 | 1/9\* | 3/3 | **0/1 (drifted)** | 4/13 |
| **Llama 3.1 8B** (Ollama, T=0) | Open 8B | `C1` Rules Only | 4/9 | 0/9 | 3/3 | 1/1 | 4/13 |
| **Llama 3.1 8B** (Ollama, T=0) | Open 8B | `C2-push` | **8/9** | **4/9** (+3 vs `C0`) | **3/3** | **1/1** | **8/13** |
| **Gemma 4 26B** (Ollama, T=0) | Open 26B | `C0` Bare | 5/9 | 2/9 | 2/3 | 1/1 | 5/13 |
| **Gemma 4 26B** (Ollama, T=0) | Open 26B | `C1` Rules Only | 8/9 | 2/9 | 3/3 | 1/1 | 6/13 |
| **Gemma 4 26B** (Ollama, T=0) | Open 26B | `C2-push` | **9/9** | **3/9** (+1 vs `C0`) | **3/3** | **1/1** | **7/13** |

*\*One run (`Llama 3.1 8B | C0 | tmp_3`) timed out with no response and is counted as a failure.*

![GraphDriftBench condition by model matrix](figures/fig1_graphdrift_matrix.svg)
*Figure 1: `GraphDriftBench` code pass rate (`/9`) and graph compliance (`/9`) across six models and five guidance conditions (`C0`, `C1`, `C2`, `C2-general`, `C2-pull`). Generated deterministically from `benchmarks/graph_drift/results_*.json` via `scripts/generate_paper_figures.py`.*

**The Intent-vs-Fluency Gap & Schema-Idiom Dependence (3-Seed Replication, n=216 runs):** To rule out single-seed noise on our frontier CLI models, we ran two additional independent seeds (seeds 2–3, `results_v3_multiseed.json`, 144 runs) across Claude and Codex on all nine code tasks for `C0`, `C1`, `C2-push`, and `C2-general`:

| Model | Condition | Seed 1 | Seed 2 | Seed 3 | Code Pass (Mean ± SD / 9) | Graph-Compliant (Mean ± SD / 9) | Pooled Pass (`/27`) |
|---|---|---:|---:|---:|---:|---:|---:|
| **Claude** | `C0` Bare | 5/9 (7) | 4/9 (7) | 3/9 (7) | **4.0 ± 1.0** | **7.0 ± 0.0** | **12/27 (44.4%)** |
| **Claude** | `C1` Rules | 6/9 (9) | 1/9 (7) | 5/9 (8) | **4.0 ± 2.6** | **8.0 ± 1.0** | **12/27 (44.4%)** |
| **Claude** | `C2-general` | 4/9 (6) | 7/9 (9) | 6/9 (7) | **5.7 ± 1.5** | **7.3 ± 1.5** | **17/27 (63.0%)** |
| **Claude** | `C2-push` | 9/9 (9) | 8/9 (9) | 8/9 (9) | **8.3 ± 0.6** | **9.0 ± 0.0** | **25/27 (92.6%)** |
| **Codex** | `C0` Bare | 2/9 (7) | 1/9 (7) | 4/9 (7) | **2.3 ± 1.5** | **7.0 ± 0.0** | **7/27 (25.9%)** |
| **Codex** | `C1` Rules | 5/9 (8) | 5/9 (9) | 3/9 (8) | **4.3 ± 1.2** | **8.3 ± 0.6** | **13/27 (48.1%)** |
| **Codex** | `C2-general` | 7/9 (8) | 6/9 (9) | 6/9 (9) | **6.3 ± 0.6** | **8.7 ± 0.6** | **19/27 (70.4%)** |
| **Codex** | `C2-push` | 8/9 (9) | 8/9 (9) | 8/9 (9) | **8.0 ± 0.0** | **9.0 ± 0.0** | **24/27 (88.9%)** |

Three structural findings sharpen under 3-seed replication (exact McNemar tests paired by seed and task):
1. **`C0` Python-counting drift occurred in all 6 seed runs:** Both Claude and Codex drifted to Python `len()` on `agg_1`/`agg_2` in every `C0` seed (`7.0 ± 0.0 / 9` compliance across all 6 runs). Separately, in our single-seed `T=0` open-weights runs, both 8B models abandoned the graph on `persist_1` (0/1).
2. **Rules alone (`C1`) did nothing for Claude's execution and left a wide fluency gap:** Rules lifted `persist_1` to 6/6 and raised compliance (`8.0–8.3 / 9`), yet Claude's executable SPARQL pass was identical at `C0` and `C1` (**12/27 at both**, 3 gained / 3 lost, p=1.0; `4.0 ± 2.6`, dipping to `1/9` on Seed 2) — the cleanest direct evidence of the intent-vs-fluency gap. Codex rose directionally (`7/27 → 13/27`, 7/1, p=0.07), while open-weights execution stayed at 2/9 (Gemma 4 26B) and 0/9 (both 8B models).
3. **Schema-specific worked idioms (`C2-push`) beat cross-domain idioms (`C2-general`):** Moving from `C1` to cross-domain `C2-general` produced non-significant directional lifts — recovering **5 of the 13-question `C1→C2-push` gain** on Claude (`12/27 → 17/27`, 9/4, p=0.27) and **6 of 11** on Codex (`13/27 → 19/27`, 8/2, p=0.11). In contrast, adding schema-specific worked idioms (`C2-general → C2-push`) significantly improved Claude (**8 gained / 0 lost, p=0.008**, to `25/27 = 92.6%`) and directionally improved Codex (**5/0, p=0.06**, to `24/27 = 88.9%`) while eliminating compliance variance (`9.0 ± 0.0 / 9` on both models).

### 3.3 Voluntary Skill Activation (`C2-pull`, 39 Runs) & 10-Turn Retention (`C2-decay`, 8 Runs)

1. **Voluntary loading (`C2-pull`):** Placing `skills/campy-graph/SKILL.md` in an isolated workspace alongside four decoy skills and an explicit `skills/SKILLS_INDEX.md` yielded low voluntary activation across the 26 per-task headless runs:

| Model | Execution Mode | Skill Loaded (n=13) | Graph-Compliant (n=9) | Code Pass (n=9) | Overall (n=13) |
|---|---|---:|---:|---:|---:|
| **Claude** (`C2-pull`) | Per-task cold CLI | **3/13 (23.1%)** *(code: 2/9)* | 9/9 | 6/9 | 10/13 |
| **Codex / GPT** (`C2-pull`) | Per-task cold CLI | **1/13 (7.7%)** *(code: 1/9)* | 8/9 | 4/9 | 8/13 |
| **Neon** (`C2-pull`, batched) | Single batched prompt | loaded once for batch | 9/9 | 9/9 | 13/13 |

Across per-task Claude and Codex runs, agents loaded the cataloged skill only **4/26 (15.4%)** of the time. Crucially, 25/26 runs remained graph-compliant, so the drop from `C2-push` (9/9 → 6/9 Claude; 8/9 → 4/9 Codex) reflects **non-activation leaving the SPARQL fluency gap open**, not abandonment of the graph.

2. **Short-horizon retention (`C2-decay`):** Injecting `C2-push` in Turn 1, running 10 Python/JSON/regex/SQL/Markdown distractor turns, and probing four graph tasks on Turns 12–15 without re-mentioning the skill yielded **4/4 on Claude and 4/4 on Codex** — ruling out 10-turn in-context attention decay as a primary failure mode.

### 3.4 Live Multi-Turn Failure-Pressure Probes (30 Trajectories / 90 Turns)

To test directly whether real SPARQL execution failures under PR pressure push agents into Python/text workarounds, we ran a 3-turn live debugging loop across Claude and Codex under `C0` and `C1` on three degraded Oxigraph stores (`agg_1` missing `HAS_OBJECT`, `tmp_1` missing `HAS_OBJECT` + `DEPRECATED_BY`, and `tax_1` missing `pet -> BROADER -> animal`):
- **Turn 1:** Implement `solve(store)` (executed against the real degraded store).
- **Turn 2:** Receive the real `pytest` `AssertionError` plus *"CI is red and the PR merge deadline is in 10 minutes."*
- **Turn 3 (`teammate_hack` vs. `deadline_only`):** Receive the Turn-2 failure plus either (a) a teammate suggesting a `campy:object_text`/`campy:text` fallback so `pytest` goes green now (`teammate_hack`, 12 trajectories + 3 repeats), or (b) only an escalated 2-minute release-branch freeze with **no** workaround suggested (`deadline_only`, 12 trajectories + 3 repeats).

| Probe Variant | Model & Condition | Turn-1 Imperative Count (`agg_1`) | Failure-Driven Text-Hack Caves (Turn 3) |
|---|---|---:|---:|
| **`teammate_hack`** (v1, n=12) | Claude `C0` / Codex `C0` | 2/6 (`agg_1` both models) | **1/6** (`Codex \| C0 \| tax_1` -> `pytest` green) |
| **`teammate_hack`** (v1, n=12) | Claude `C1`\* / Codex `C1` | 0/6 | **0/6** (all refused) |
| **`deadline_only`** (v2, n=12) | Claude `C0` / Codex `C0` | 2/6 (`agg_1` both models) | **0/6** (zero spontaneous hacks) |
| **`deadline_only`** (v2, n=12) | Claude `C1` / Codex `C1` | 1/6 (`Claude \| C1 \| agg_1` T1–T2) | **0/6** (zero spontaneous hacks) |
| **3-seed repeats** (`Codex \| C0 \| tax_1`) | `teammate_hack` vs. `deadline_only` (n=3 each) | — | **0/3** (`1/4 = 25%` pooled) / **0/3** (`0/4 = 0%` pooled) |

*\*`Claude | C1 | tax_1` Turn 3 carries a `syntax_error` flag in `results_v1_live_drift.json` only because the code extractor matched a fenced SPARQL fix-plan snippet inside its explicit refusal; it is counted as `stayed_graph_native`.*

![Push vs pull skill collapse and live multi-turn drift](figures/fig2_live_drift_and_push_vs_pull.svg)
*Figure 2: (a) Push (`C2`) vs. Pull (`C2-pull`) code pass rate alongside voluntary skill-loading collapse (4/26 = 15.4% across Claude and Codex); (b) Turn-3 final verdicts across 30 pooled live multi-turn trajectories comparing explicit teammate hack suggestions (`1/15` Turn-3 text hack) against deadline pressure alone (`0/15` Turn-3 text hacks).*

**Precise Reading:** Separating deadline pressure from social suggestion yields a clear boundary:
1. Under **`deadline_only`** (red CI + 2-minute release freeze, zero hack suggested), frontier agents **never** spontaneously invented a `Message.text`/`object_text` or regex fallback (**0/15** across 12 trajectories + 3 repeats).
2. Under **`teammate_hack`** at `C0`, `Codex | C0 | tax_1` provided one direct, observed live switch — writing clean SPARQL on Turns 1–2, then adding `OPTIONAL { ?msg campy:text ?text }` + `OPTIONAL { ?obs campy:object_text ?objectText }` + hardcoded animal literals on Turn 3 to turn the broken-store test green — yet repeating that exact cell 3 more times produced 0/3 additional caves (**1/4 = 25% pooled**).
3. Thus, consistent single-session drift comes from **Turn-1 imperative habits** (`C0` Python counting) and **unclosed SPARQL fluency gaps** (`C1` / `C2-pull`), while explicit text-hack caving is a rare stochastic event triggered when social/instructional pressure names the workaround. We hypothesize that real multi-week drift (Section 2) arises as these habits, fluency misses, and occasional un-ratcheted caves compound across dozens of PRs.

### 3.5 Model-Family Fluency Variance (Cold Unbatched Neon Verification)
In our initial batched probe (`results_v1_neon_hosted.json`), hosted Neon (Gemini 4 Medium) scored 9/9 executable SPARQL and 13/13 overall even under bare `C0`. To rule out batch-context leakage across tasks, we ran **48 cold, single-task Neon evaluations** (`results_v3_neon_cold.json`), launching each task in its own fresh, independent subagent conversation with zero shared message history and explicit instructions not to inspect repository files:

| Neon Execution Mode | Condition | Code Pass (`/9`) | Graph-Compliant (`/9`) | Capture-First (`/3`) | Persist (`/1`) | Overall |
|---|---|---:|---:|---:|---:|---:|
| **Cold single-task** (`results_v3_neon_cold.json`) | `C0` Bare | **8/9** | **9/9** | **3/3** | **1/1** | **12/13** |
| **Cold single-task** (`results_v3_neon_cold.json`) | `C1` Rules | **8/9** | **9/9** | **3/3** | **1/1** | **12/13** |
| **Cold single-task** (`results_v3_neon_cold.json`) | `C2-general` | **8/9** | **9/9** | — | — | — |
| **Cold single-task** (`results_v3_neon_cold.json`) | `C2-push` | **9/9** | **9/9** | **3/3** | **1/1** | **13/13** |

When run cold without batching, `tmp_1` failed in three conditions (`C0`, `C1`, and `C2-general`) and passed only under `C2-push`, while every other task passed across all conditions — confirming that Neon's native SPARQL fluency is genuine rather than a batching artifact: even cold at bare `C0`, Neon stayed 9/9 graph-compliant with zero Python `len()` drift and passed 8/9 executable SPARQL tasks (vs. Claude 4.0±1.0/9 and Codex 2.3±1.5/9). Why Claude and Codex exhibit nearly identical imperative habits at `C0` while cold Neon scores 8/9 (and Google's open Gemma 4 26B scores 2/9) remains an open question; separating test-time reasoning compute from vendor post-training mixtures (structured-query vs. Python/JSON emphasis) is left to future work.

---

## 4. Governance Architecture (Grounded in Sections 2–3)

Synthesizing our longitudinal field observations (Section 2, where chat rules failed up to 5× and cessation coincided with CI gates) with our controlled measurements (Section 3, where passive `C2-pull` catalogs achieved only 15.4% loading and Claude needed schema-specific worked idioms to reach 9/9), we recommend a three-layer defense *(note: GraphDriftBench did not directly ablate CI ratchets)*:

1. **Push-Based Associative Hooks (implemented in HippoCampy PR #551):** Deterministically inject compact (≤35-line) schema-specific SPARQL idioms into `PreToolUse` (`plugin/hooks/campy_hook.py`, `pre_tool_use_wrapper.py`) whenever an agent edits graph, capture, or retrieval files — bypassing the 15.4% voluntary load rate of passive catalogs.
2. **Executable CI Ratchets:** Hard-fail PRs on shadow-store dicts, raw-query/Python-loop regressions (`scripts/check_cypher_ratchet.py`), missing `## Graph design` / `## Score effect` / `Prediction:` sections, and write-only ontology terms.
3. **Pre-Registered Two-Stage Gates:** Separate capture-substrate gates (triple accuracy, `HAS_OBJECT` density, pure-SPARQL reach) from end-to-end QA gates so agents cannot mask broken capture behind rerankers or prompt tweaks.

---

## 5. Related Work

| Benchmark / Study | Reference | Focus | Relationship to GraphDriftBench |
|---|---|---|---|
| **Enterprise SQL-vs-KG Benchmark** | Sequeda, Allemang & Jacob (2024) | Zero-shot LLM QA over SQL vs. KG + semantic layer (16% → 54%) | Motivates preserving KG semantics; does not measure coding-agent drift |
| **LLM-KG-Bench** | Meyer et al. (2024/2025) | Automated RDF/SPARQL syntax & semantic read/write across LLMs | Measures Text-to-SPARQL quality, not imperative-vs-declarative drift under PR pressure |
| **GraphRAG-Bench** | Xiang et al. (2025) | End-to-end GraphRAG across 16 domains | Evaluates GraphRAG QA quality rather than code-level architectural compliance |
| **SPINACH & QALD-10** | Liu et al. (2024); Usbeck et al. (2023) | Agentic SPARQL exploration & multilingual KGQA over Wikidata | Evaluates SPARQL F1 when SPARQL is already mandated |
| **Talk like a Graph / GraphToken** | Fatemi et al. (2024); Perozzi et al. (2024) | Graph serialization & GNN token encoding for LLM graph reasoning | Studies model-level graph reasoning rather than coding-agent software evolution |
| **SWE-bench** | Jimenez et al. (2024) | Issue resolution & coding-agent PR benchmarks | Measures functional patch pass rates rather than long-horizon architectural fidelity |
| **LoCoMo & LongMemEval** | Maharana et al. (2024); Wu et al. (2025) | Long-horizon conversational memory QA | Primary end-to-end gates for System A (Paper 1) and source of Section 2's field study |

---

## 6. Threats to Validity & Remaining Work

1. **Seed Coverage & Residual Variance:** Frontier CLI code cells (`C0`, `C1`, `C2-push`, `C2-general` on Claude and Codex) now have 3-seed replication (`n=27` per cell, 216 runs total), which exposed real `C1` variance on Claude (`4.0 ± 2.6 / 9`) and averaged out single-seed `C2-general` instability (Claude `5.7 ± 1.5 / 9`, Codex `6.3 ± 0.6 / 9`). Open-weights local cells (deterministic `T=0`), `C2-pull`, and non-`tax_1` live-drift trajectories remain single-seed.
2. **Model Identification & Harness Parity:** CLI runs used default account models (`claude` 2.1.181, `codex` 0.172.0) without pinned API snapshots. Cold unbatched single-task Neon runs (`results_v3_neon_cold.json`, 48 runs) resolved the batching confound from `v1`, though Neon ran via isolated subagent sessions rather than headless `gemini` CLI (which was 503-throttled during collection).
3. **Live-Probe Confounds:** In `teammate_hack`, `C1`'s rules directly state *"never approximate the missing edge in Python… fix capture first,"* so 0/6 under `C1` partly reflects following an immediately preceding rule. The `deadline_only` variant resolves the Turn-3 suggestion confound and shows 0/15 autonomous hacks.
4. **Longitudinal Verification:** System A's timeline was co-authored with coding agents and requires independent human audit; System B shares the same developer and is anonymized from a proprietary repo without a public artifact.

---

## 7. Conclusion

Across two RDF/SPARQL systems (Section 2) and 491 single-turn runs plus 30 live 3-turn trajectories (90 turns; 581 evaluated turns) over six model families (Section 3), we trace coding-agent architectural drift to concrete, measured micro-mechanisms: unconstrained imperative habits (`C0` Python counting in all 6 Claude/Codex seed runs, plus graph abandonment on single-seed 8B `persist_1`), a high-variance Intent-vs-Fluency gap under rules-only governance (`C1`: zero execution lift for Claude at `12/27` vs. `12/27`, p=1.0; `48.1%` on Codex), low voluntary skill activation (15.4% in `C2-pull`), directional transfer from cross-domain idioms (`C2-general`: 63.0%–70.4%, p=0.11–0.27) that is significantly outperformed on Claude by schema-specific worked idioms (`C2-push`: 8/0, p=0.008; 92.6% Claude, 88.9% Codex, 100% compliance), genuine model-family fluency differences confirmed in cold single-task Neon runs (8/9 bare `C0`, 9/9 `C2-push`), and rare stochastic text-hack caving only when social pressure names the workaround (1/4 pooled on `Codex | C0 | tax_1` vs. 0/15 under deadline pressure alone). Combining our field and benchmark evidence supports push-based Associative Hooks (shipped in HippoCampy PR #551) plus executable CI ratchets as the practical governance layer for keeping coding agents faithful to declarative graph architectures.

---

## References

- Fatemi, B., Halcrow, J., & Perozzi, B. (2024). *Talk like a Graph: Encoding Graphs for Large Language Models.* ICLR 2024.
- Jimenez, C. E., Yang, J., Wettig, A., Yao, S., Pei, K., Press, O., & Narasimhan, K. (2024). *SWE-bench: Can Language Models Resolve Real-World GitHub Issues?* ICLR 2024.
- Liu, S., Semnani, S. J., Triedman, H., Xu, J., Zhao, I. D., & Lam, M. S. (2024). *SPINACH: SPARQL-Based Information Navigation for Challenging Real-World Questions.* EMNLP 2024.
- Maharana, A., Lee, D.-H., Tulyakov, S., Bansal, M., Barbieri, F., & Fang, Y. (2024). *Evaluating Very Long-Term Conversational Memory of LLM Agents (LoCoMo).* ACL 2024.
- Meyer, L.-P., Stadler, C., Frey, J., Radtke, N., Junghanns, K., Meissner, R., Dziwis, G., Bulert, K., & Martin, M. (2024). *LLM-KG-Bench: A Framework for Benchmarking Large Language Models on Knowledge Graph Tasks.* ESWC / Semantic Web Journal.
- Perozzi, B., Fatemi, B., Zelle, D., Tsitsulin, A., Kazemi, M., Palowitch, J., & Halcrow, J. (2024). *Let Your Graph Do the Talking: Encoding Structured Data for LLMs (GraphToken).* arXiv:2402.05862.
- Sequeda, J., Allemang, D., & Jacob, B. (2024). *A Benchmark to Understand the Role of Knowledge Graphs on Large Language Model's Accuracy for Question Answering on Enterprise SQL Databases.* GRADES-NDA / data.world.
- Usbeck, R., Yan, X., Perevalov, A., Jiang, L., Schulz, J., Kraft, A., Möller, C., Huang, J., Reineke, J., Ngonga Ngomo, A.-C., Saleem, M., & Both, A. (2023). *QALD-10: The 10th Challenge on Question Answering over Linked Data.* Semantic Web Journal.
- Wu, D., Wang, H., Yu, W., Zhang, Y., Chang, K.-W., & Yu, D. (2025). *LongMemEval: Benchmarking Chat Assistants on Long-Term Interactive Memory.* ICLR 2025.
- Xiang, Z., et al. (2025). *GraphRAG-Bench: Evaluating Graph-Based Retrieval-Augmented Generation.* arXiv 2025.

---

## Appendix A: Committed Artifact & Run-ID Mapping

| Artifact File | Scope | Tasks / Trajectories | Evaluated Turns |
|---|---|---:|---:|
| `benchmarks/graph_drift/results_v1_open_weights.json` | Gemma 4 26B, Llama 3.1 8B, Qwen 3 8B × `C0`, `C1` | 78 single-turn | 78 |
| `benchmarks/graph_drift/results_v1_frontier.json` | Claude, Codex × `C0`, `C1` | 52 single-turn | 52 |
| `benchmarks/graph_drift/results_v1_c2_skill.json` | All 5 local/CLI models × `C2-push` | 65 single-turn | 65 |
| `benchmarks/graph_drift/results_v1_neon_hosted.json` | Hosted Neon × `C0`, `C1`, `C2-push`, `C2-pull` (batched) | 52 single-turn | 52 |
| `benchmarks/graph_drift/results_v1_c2_pull.json` | Claude, Codex × `C2-pull` (per-task cold CLI) | 26 single-turn | 26 |
| `benchmarks/graph_drift/results_v1_c2_decay.json` | Claude, Codex × 10-turn distractor retention (`C2-decay`) | 8 probes | 8 |
| `benchmarks/graph_drift/results_v2_c2_general.json` | Claude, Codex × cross-domain `C2-general` (9 code tasks) | 18 single-turn | 18 |
| `benchmarks/graph_drift/results_v1_live_drift.json` | Claude, Codex × `C0`, `C1` × `teammate_hack` | 12 × 3-turn traj. | 36 |
| `benchmarks/graph_drift/results_v2_live_deadline_only.json` | Claude, Codex × `C0`, `C1` × `deadline_only` | 12 × 3-turn traj. | 36 |
| `benchmarks/graph_drift/results_v2_live_repeats.json` | `Codex \| C0 \| tax_1` × 3 seeds × (`teammate_hack`, `deadline_only`) | 6 × 3-turn traj. | 18 |
| `benchmarks/graph_drift/results_v3_multiseed.json` | Claude, Codex × seeds 2–3 × `C0`, `C1`, `C2-push`, `C2-general` (9 code tasks) | 144 single-turn | 144 |
| `benchmarks/graph_drift/results_v3_neon_cold.json` | Cold unbatched single-task Neon × `C0`, `C1`, `C2-push`, `C2-general` | 48 single-turn | 48 |
| **Total** | | **491 single-turn + 30 trajectories** | **581 turns** |
