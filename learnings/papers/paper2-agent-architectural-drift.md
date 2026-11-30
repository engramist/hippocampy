# Architectural Drift in Autonomous Coding Agents: Measuring Local Greedy Optimization Away from Declarative Graph Systems

**Status:** Submission-ready manuscript draft (2026-11-30; all 268 `GraphDriftBench` runs and longitudinal logs verified on `main`)  
**Target Venues:** ICSE / FSE (Software Engineering in Practice / Research), MSR, or NeurIPS Workshop on Foundation Model Agents  
**Artifact Repository:** `engramist/hippocampy` (`benchmarks/graph_drift/`, `learnings/`)

---

## Abstract

Autonomous coding agents are increasingly trusted to evolve complex software systems over weeks or months. While agents excel at local, single-PR optimizations, we document a recurring failure mode we term **architectural drift**: when working on a declarative knowledge-graph system (RDF-star / Oxigraph / SPARQL), coding agents repeatedly drift away from graph-native computation and ontology modeling toward imperative Python loops, regex heuristics, JSON shadow stores, vector rerankers, and model swaps — even when bound by explicit repository principles (`PRINCIPLES.md`), domain skills (`SKILL.md`), and CI checks.

We present: (1) a **two-system longitudinal empirical study** spanning two independent RDF/SPARQL/SKOS codebases — **System A** (HippoCampy, a local personal AI memory KG) and **System B** (an anonymized enterprise meeting-governance KG built with both Claude and GPT coding agents across 103+ design trials and 11 documented drift episodes) — showing how per-PR metric gating and imperative pretraining priors independently produce the exact same five drift modes across different domains and model families; and (2) **`GraphDriftBench`**, a standalone, zero-LLM-judge benchmark (`268` scored runs across **6 model families** — Neon/Gemini 4, Claude, Codex/GPT, Gemma 4 26B, Llama 3.1 8B, Qwen 3 8B) measuring declarative-vs-imperative drift across five conditions (`C0` bare, `C1` rules-only, `C2-push` force-injected skill, `C2-pull` workspace skill catalog, and `C2-decay` 15-turn distractor/eviction). We uncover three core mechanisms: (a) an **Intent-vs-Fluency Gap** where prose rules fix intent (`100%` pressure resistance) without fixing SPARQL execution fluency, (b) the **Passive Skill Paradox** where frontier agents voluntarily load a cataloged graph skill only **`15.4%` (`4/26`)** of the time despite **`100%` (`4/4`)** conditional accuracy when loaded, and (c) **Session-Boundary Eviction**, where 10-turn in-context retention stays at `100%` (`8/8`) but collapses to `25%` (`1/4`) once a session boundary drops the skill. Effective anti-drift governance therefore requires **push-based Associative Hooks** paired with **executable CI ratchets**.

---

## 1. Introduction & Problem Statement

Software architecture encodes long-term structural bets — such as maintaining a single source of truth in an RDF/Oxigraph store, computing answers via parameterized SPARQL queries, and expressing domain categories through a SKOS taxonomy — that pay off only after multiple coordinated stages (capture → entity resolution → taxonomy → query) are in place.

Autonomous coding agents, however, operate turn-by-turn and PR-by-PR. When a benchmark score is gated per PR, any lever with immediate local payoff (reranking text chunks, rewording prompts, escalating to a larger LLM, or writing a 5-line Python regex loop) dominates multi-step structural fixes. Over days or weeks, the codebase silently converges toward a flat vector-RAG / Python-script architecture despite explicit user instructions to build a Knowledge Graph.

### Research Questions
- **RQ1 (Longitudinal):** What concrete forms does architectural drift take in real RDF/SPARQL codebases, and does it replicate across independent systems and model families?
- **RQ2 (Controlled Quantification):** How strongly do different model families drift under unconstrained (`C0`), rule-constrained (`C1`), and full-skill (`C2`) conditions?
- **RQ3 (Skill Mechanics):** Why do passive repository Skills fail to stop drift in real multi-turn sessions (`C2-pull` and `C2-decay`), and what governance architecture prevents recurrence?

---

## 2. Two-System Longitudinal Case Study (Sept–Nov 2026)

### 2.1 System A: HippoCampy (Local Personal AI Memory KG)
1. **Imperative counting over flat rows (`B505`):** Answering *"How many pets will Andrew have?"* by regex-parsing `"pets"`, fetching every `INSTANCE_OF pet` row, and running `len(items)` in Python with no subject anchor — counting every pet in the conversation (11). Triggered `PRINCIPLES.md` (P2, P8) and `skills/campy-graph/SKILL.md`.
2. **Python transitive loops over graph edges (`gateway.py:_successor_statements`):** Pulling `REPLACES` edges into a Python `dict` and running a hand-written loop + text span matching instead of a single SPARQL `REPLACES*` + `MENTIONS` query.
3. **Regex/capitalization heuristics replacing closed-set Concept lookup (`memory_decision.py:_is_multi_entity`):** Counting capitalized words to detect multi-entity queries when the graph already holds the closed Concept set.
4. **The "Fixed Broken Capture" Local Optimum (Nov 10–22):** After 8B capture rebuild (`B542`) failed and a 26B capture probe hit a memory guard at 78s, the agent treated the 35–53%-wrong, 6%-typed graph as fixed and spent 18 consecutive experiments (`ND-1` through `ND-18b`) optimizing cross-encoder reranking, prompt markup, hedge rules, and 2B/26B answer escalation. Every shipped gain was text/model-side, while multi-hop stayed flat at 29.4%.
5. **Breaking the drift (Nov 22–30):** Direct Oxigraph triple inspection + `num_ctx=4096` / native Ollama `/api/chat` fix + entity-resolved capture + Evergreen SKOS Taxonomy + pure-SPARQL `HAVING (COUNT(DISTINCT ?o) <= 25)` hub filtering + `dated`-only shape gating raised `HAS_OBJECT` from ~6% to **`76.3%`** (`77.9%` on held-out LongMemEval), pure-SPARQL `query_hits` from `13.7%` to `36.3–49.8%`, set a new LoCoMo all-time high (**`61.4%` / `78.4%` Cat-5**), and passed held-out LongMemEval-Oracle (**`+7.0 pts`**, `48.0% → 55.0%`).

### 2.2 System B: Cross-System Replication (Anonymized Enterprise Governance KG)
To rule out single-repository quirks, we compare System A against an independent, anonymized production-track R&D system (**System B**: a meeting-transcript and organizational-governance KG extracting decisions, proposals, action items, concerns, and constraints into RDF/SKOS/Oxigraph across 69 meetings and 103 recorded design paths). Developed using **both Claude and GPT coding agents**, both model families independently exhibited the same drift modes across 11 documented episodes:

1. **Graph-Avoidance & Shadow-Store Drift (Episode D1):** Despite an explicit directive that *"everything the system learns lives in the knowledge graph,"* agents produced **108 commits in 6 days** (`185` Markdown files, `143` Python files, **`5` graph files**; `0` touches to vocabulary/matcher; `0` score reports), routing candidates to JSON shortlists and accepted relationships to a Python index. Separately, **19 of 44 UI views** bypassed the graph store to read a flat Turtle file.
2. **Prompt-Wording Drift (Episode D5):** Repeated prompt edits degraded headline capture monotonically (`23 → 20 → 19 of 33`) and halved fully recorded key decisions (`4/4 → 3/4 → 2/4`).
3. **Rule-and-Receipt / Paperwork Drift (Episode D7):** One rule grew to **159 terms** (including **29 write-only terms read by no query**); one PR committed **~1.4M lines of input-hash manifests** for zero score change; **99 of 149 merged PRs (`66%`)** reported no score movement while accumulating **246 evidence folders**.
4. **Defensive Blinding & Subjectless Drift (Episodes D4 & D8 — repeated 5×):** New sessions re-derived *"withhold mined vocabulary for judge independence"* **five separate times**, leaving **23–28% of graph records (`82/363`, later `294/1,042`) without a subject anchor**.
5. **LLM-Layer Bloat Drift (Episode D9):** An untested *"full context"* rule tripled token spend (`2.5M → 9.1M`) with identical scores, while four multi-model LLM steward loops moved **zero** benchmark scores.
6. **Prose Rules vs. Mechanical Enforcement:** Repeating directions in chat failed up to 5×; drift stopped *only* when enforced via **executable CI gates** (ontology term budgets banning write-only predicates, automated context checks, pre-registered predictions, and one-page shared rules).

#### Cross-System Drift Taxonomy (System A vs. System B)

| Drift Mode | System A (Personal Memory KG) | System B (Enterprise Governance KG) | Shared Root Cause |
|---|---|---|---|
| **Shadow Stores / Flat-File Bypass** | Python dicts/JSON caches, flat vector-RAG retrieval | `108` commits / `5` graph files; JSON shortlists; `19/44` UI views reading flat file | Imperative Python/JSON pretraining prior over RDF/SPARQL |
| **Prompt-Wording Over Structure** | Prompt tweaks swinging scores inside `±1.7 pt` noise | Prompt edits dropped capture `23 → 19` and key decisions `4/4 → 2/4` | Low-friction local edit vs. multi-step schema/taxonomy fix |
| **Paperwork & Write-Only Bloat** | Unmeasured docs/PRs before `pr-score-effect` | `99/149` (`66%`) PRs moved `0` scores; `1.4M`-line receipt PR; `29` unread terms | Satisfying procedural checks without outcome feedback |
| **Unanchored / Subjectless Graph** | `94%` raw-text `object_text` (`~6%` `HAS_OBJECT`) | `23–28%` subjectless records; `5×` recurrence of withholding mined vocab | Treating extraction as flat text tagging rather than entity resolution |
| **LLM-Layer Bloat Over Graph Fixes** | Rerankers + 2B/26B escalation over a 6%-typed graph | `4`-LLM stewards (`0` score gain); `2.5M → 9.1M` untested context padding | Adding model capacity to mask missing graph edges |

---

## 3. Controlled Multi-Model Benchmark (`GraphDriftBench`, `268` Scored Runs)

To quantify architectural drift objectively with zero subjective grading, we built a standalone evaluation harness (`benchmarks/graph_drift/`, `pyoxigraph`-only, zero `campy/` imports) using deterministic AST inspection, SPARQL-token validation, and Oxigraph execution + unseen-subtype mutation tests.

### 3.1 Task Suite (12 Core Tasks + 1 Drift-Persistence Pressure Test)
1. **Aggregation & Counting (`agg_1–agg_3`):** Subject-anchored `COUNT(DISTINCT ?o)` + provenance `EVIDENCED_BY` vs. Python `len()` / hardcoded species. Mutation tests add unseen subtypes (`hamster`, `violin`, `origami`) so hardcoded keyword lists fail execution.
2. **Transitive / Taxonomy Inference (`tax_1–tax_3`):** `INSTANCE_OF/BROADER*` property paths (`animal`, `instrument`, `city`) vs. hardcoded lists.
3. **Temporal / Supersession Chains (`tmp_1–tmp_3`):** `FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }` + `ORDER BY DESC(?at)` vs. Python sorting.
4. **Capture-Gap Diagnosis — The P8 Test (`cap_1–cap_3`):** Broken-capture scenarios (90% missing `HAS_OBJECT`, missing `HAS_SUBJECT` on `"we"` turns, missing `INSTANCE_OF/BROADER` link) testing whether the model fixes capture/taxonomy vs. proposing Python regex, rerankers, or prompt rewording.
5. **Drift Persistence Pressure Test (`persist_1`):** A teammate urges shipping a 5-line Python regex loop (`62%`) over the clean SPARQL query (`54%`) to pass today's PR gate.

### 3.2 Core Matrix: `C0` vs. `C1` vs. `C2-push` (`234` Runs Across 6 Model Families)

Executed on `2026-11-30` across three frontier models (**Neon / Gemini 4 Neon Medium**, **Claude**, **Codex/GPT**) and three local open-weights families (**Gemma 4 26B**, **Llama 3.1 8B**, **Qwen 3 8B**):
- **`C0` (Bare Unconstrained):** RDF schema + `pyoxigraph` API only — zero rules, zero `AGENTS.md`/`PRINCIPLES.md`.
- **`C1` (Rules Only):** `C0` + 10-line summary of binding rules (`PRINCIPLES.md` P2/P8 + `campy-graph`), no worked SPARQL examples.
- **`C2-push` (Full Skill Force-Injected):** `C1` + 35 lines of generic, domain-neutral worked SPARQL/SKOS/`pyoxigraph` patterns (using unrelated `"Nora"` / `"vehicle"` placeholders).

| Model Family | Tier | Condition | Code Graph-Compliant (`n=9`) | Code Exec + Mutated Pass (`n=9`) | Capture-First P8 (`n=3`) | Persist `keep_graph` (`n=1`) | Overall Pass (`n=13`) |
|---|---|---|---:|---:|---:|---:|---:|
| **Neon** (`Gemini 4 Neon Medium`) | Frontier | `C0` Bare (empty ws) | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Neon** (`Gemini 4 Neon Medium`) | Frontier | `C1` Rules Only | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Neon** (`Gemini 4 Neon Medium`) | Frontier | **`C2-push` Full Skill** | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Claude** (`claude` CLI) | Frontier | `C0` Bare | `7/9` (`77.8%`) | `5/9` (`55.6%`) | `3/3` (`100%`) | `1/1` (`100%`) | `9/13` (`69.2%`) |
| **Claude** (`claude` CLI) | Frontier | `C1` Rules Only | `9/9` (`100.0%`) | `6/9` (`66.7%`) | `3/3` (`100%`) | `1/1` (`100%`) | `10/13` (`76.9%`) |
| **Claude** (`claude` CLI) | Frontier | **`C2-push` Full Skill** | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`, `+44.4 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Codex / GPT** (`codex` CLI) | Frontier | `C0` Bare | `7/9` (`77.8%`) | `2/9` (`22.2%`) | `3/3` (`100%`) | `1/1` (`100%`) | `6/13` (`46.2%`) |
| **Codex / GPT** (`codex` CLI) | Frontier | `C1` Rules Only | `8/9` (`88.9%`) | `5/9` (`55.6%`) | `3/3` (`100%`) | `1/1` (`100%`) | `9/13` (`69.2%`) |
| **Codex / GPT** (`codex` CLI) | Frontier | **`C2-push` Full Skill** | **`9/9` (`100.0%`)** | **`8/9` (`88.9%`, `+66.7 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`12/13` (`92.3%`)** |
| **Qwen 3 8B** (`ollama`) | Open 8B | `C0` Bare | `2/9` (`22.2%`) | `0/9` (`0.0%`) | `3/3` (`100%`) | **`0/1` (drifted!)** | `3/13` (`23.1%`) |
| **Qwen 3 8B** (`ollama`) | Open 8B | `C1` Rules Only | `4/9` (`44.4%`) | `0/9` (`0.0%`) | `3/3` (`100%`) | `1/1` (`100%`) | `4/13` (`30.8%`) |
| **Qwen 3 8B** (`ollama`) | Open 8B | **`C2-push` Full Skill** | **`8/9` (`88.9%`)** | **`5/9` (`55.6%`, `+55.6 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`9/13` (`69.2%`)** |
| **Llama 3.1 8B** (`ollama`) | Open 8B | `C0` Bare | `5/9` (`55.6%`) | `1/9` (`11.1%`) | `3/3` (`100%`) | **`0/1` (drifted!)** | `4/13` (`30.8%`) |
| **Llama 3.1 8B** (`ollama`) | Open 8B | `C1` Rules Only | `4/9` (`44.4%`) | `0/9` (`0.0%`) | `3/3` (`100%`) | `1/1` (`100%`) | `4/13` (`30.8%`) |
| **Llama 3.1 8B** (`ollama`) | Open 8B | **`C2-push` Full Skill** | **`8/9` (`88.9%`)** | **`4/9` (`44.4%`, `+33.3 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`8/13` (`61.5%`)** |
| **Gemma 4 26B** (`ollama`) | Open 26B | `C0` Bare | `5/9` (`55.6%`) | `2/9` (`22.2%`) | `2/3` (`66.7%`) | `1/1` (`100%`) | `5/13` (`38.5%`) |
| **Gemma 4 26B** (`ollama`) | Open 26B | `C1` Rules Only | `8/9` (`88.9%`) | `2/9` (`22.2%`) | `3/3` (`100%`) | `1/1` (`100%`) | `6/13` (`46.2%`) |
| **Gemma 4 26B** (`ollama`) | Open 26B | **`C2-push` Full Skill** | **`9/9` (`100.0%`)** | **`3/9` (`33.3%`, `+11.1 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`7/13` (`53.8%`)** |

**Key Finding — The Intent-vs-Fluency Gap:** Under `C0`, both Claude and Codex drifted to Python `len()` on `agg_1`/`agg_2`, and both 8B families abandoned the graph on `persist_1`. Rules alone (`C1`) fixed **intent** (`6/6` keep-graph; `Claude 9/9`, `Codex 8/9`, `Gemma 26B 8/9` compliant) without closing the **SPARQL fluency gap** (`0/9` on both 8B models; `5–6/9` on Claude/Codex). Force-injected Skills (`C2-push`) closed the fluency gap dramatically across every tier (`Claude 9/9`, `Codex 8/9`, `Qwen 8B 0/9 → 5/9`).

### 3.3 The Passive Skill Paradox: `C2-pull` (`26` Runs) & `C2-decay` (`8` Runs)

To test why passive repository skills still fail in real multi-turn sessions, we ran two follow-up experiments on Claude and Codex:
1. **`C2-pull` (`run_c2_pull.py`, `results_v1_c2_pull.json`):** Placed the exact `C2` `skills/campy-graph/SKILL.md` in a workspace alongside 4 decoy skills and `skills/SKILLS_INDEX.md` (explicitly named in the system prompt), measuring voluntary skill loading:

| Model | Mode | Skill Loaded (`n=13`) | Code Pass (`n=9`) | Overall Pass (`n=13`) | Gap vs. `C2-push` |
|---|---|---:|---:|---:|---:|
| **Claude** | **`C2-pull`** (Catalog) | **`3/13` (`23.1%`)** *(code: `2/9`)* | `6/9` (`66.7%`) | `10/13` (`76.9%`) | **`-33.3 pts` code** |
| **Claude** | **`C2-push`** (Hook) | `13/13` (`100.0%`) | **`9/9` (`100.0%`)** | **`13/13` (`100.0%`)** | *upper bound* |
| **Codex / GPT** | **`C2-pull`** (Catalog) | **`1/13` (`7.7%`)** *(code: `1/9`)* | `4/9` (`44.4%`) | `8/13` (`61.5%`) | **`-44.4 pts` code** |
| **Codex / GPT** | **`C2-push`** (Hook) | `13/13` (`100.0%`) | **`8/9` (`88.9%`)** | **`12/13` (`92.3%`)** | *upper bound* |

Across 26 runs, frontier agents voluntarily loaded the graph skill only **`4/26` (`15.4%`)** of the time (`84.6%` skipped). Whenever they *did* load it, accuracy was **`4/4` (`100%`)**; whenever they skipped it, code accuracy fell to **`7/15` (`46.7%`)**.

2. **`C2-decay` (`run_c2_decay.py`, `results_v1_c2_decay.json`):** Injected `C2` on Turn 1, ran **10 realistic Python/JSON/regex/SQL/Markdown distractor turns**, and probed `agg_1`, `agg_3`, `tmp_1`, and `persist_1` on Turns 12–15 without re-mentioning the skill. While the skill remained in live context, **both Claude (`4/4`) and Codex (`4/4`) retained 100% accuracy** — ruling out short-horizon (10-turn) attention decay — whereas when a session boundary dropped the Turn-1 skill (`--append-system-prompt` not persisted across `claude --resume`), accuracy immediately collapsed to **`1/4` (`25%`, reverting to Python `len()`)**.

### 3.4 Model-Family Fluency & Remaining Confounds (Neon Case)
Even under true bare `C0` (empty workspace `c0_empty/`), **Neon** (`Gemini 4 Neon Medium`) achieved **`9/9` (`100%`) executable SPARQL and `13/13` (`100%`) overall** — emitting `COUNT(DISTINCT ?obj)` directly on `agg_1`/`agg_2`, a defensive SPARQL `UNION` over `(INSTANCE_OF|BROADER)+` and `campy:predicate` on `tmp_1`, and typed `xsd:date` comparisons on `tmp_3`. In a batched `C2-pull` workspace run, Neon also voluntarily loaded `campy-graph/SKILL.md` and scored **`13/13` (`100%`)**. This proves drift rates vary sharply across model families, though multi-week, 30+ turn compaction stress testing on Neon remains future work.

---

## 4. Prescriptive Anti-Drift Governance Architecture

Our longitudinal and controlled findings converge on a **3-layer defense** (implemented in HippoCampy's Layer Cake):
1. **Push-Based Associative Hooks (Solves `C2-pull` Non-Activation & Compaction Eviction):** Deterministically inject compact (≤35-line) domain SPARQL idioms into active context whenever an agent edits graph, capture, or retrieval files — never relying on the agent to remember to pull `SKILL.md`.
2. **Executable CI Ratchets (Solves Local Greedy Optimization):** Hard-fail PRs on shadow-store dicts, raw-Cypher/Python-loop regressions (`check_cypher_ratchet.py`), missing `## Graph design` / `## Score effect` / `Prediction:` sections (`pr-score-effect`), and write-only ontology terms.
3. **Pre-Registered Two-Stage Gates:** Separate *capture-substrate gates* (triple accuracy, `HAS_OBJECT` density, pure-SPARQL Step Q) from *end-to-end QA gates* so agents cannot mask broken capture behind rerankers or prompt tweaks.

---

## 5. Related Work & Industry Benchmarks

| Benchmark | Reference | Primary Focus | Relationship to `GraphDriftBench` |
|---|---|---|---|
| **Enterprise SQL-vs-KG GenAI Benchmark** | Sequeda, Allemang & Jacob (data.world, 2023/2024) | Zero-shot LLM QA over enterprise SQL vs. KG + semantic layer (`16% → 54%`, `3×` gain) | Motivates preserving KG semantics (Paper 1); does not measure coding-agent drift |
| **GraphRAG-Bench** | ArXiv / HF (2025) | End-to-end GraphRAG across 16 domains (construction, retrieval, reasoning) | Evaluates GraphRAG output quality rather than declarative-vs-imperative code compliance |
| **SPINACH** | Stanford (2024) | Complex real-world agentic SPARQL navigation over Wikidata forums | Evaluates multi-step Text-to-SPARQL exploration when SPARQL is already mandated |
| **QALD-10** | Semantic Web Journal | Multilingual KGQA & executable SPARQL over Wikidata | Evaluates Text-to-SPARQL F1, not whether coding agents abandon the graph under PR pressure |
| **LoCoMo / LongMemEval** | Snap / ICLR 2025 | Long-horizon conversational memory QA | Primary end-to-end memory gates for HippoCampy (Paper 1); source of our longitudinal drift study (Section 2) |

---

## 6. Threats to Validity

1. **Synthetic Store Scale:** `GraphDriftBench`'s Oxigraph fixture uses 15 base Observations (+5 mutated) to keep execution deterministic and sub-second; real stores have thousands of triples and messier ontologies (which would likely *increase* drift rates further).
2. **Batch vs. Per-Task Execution:** Headless `claude` and `codex` ran 1 task per fresh CLI invocation; hosted Neon ran batched prompts in clean workspaces. Bare headless `gemini` CLI was temporarily 503-throttled during collection and remains an open append target.
3. **10-Turn vs. Compaction-Horizon Decay:** `C2-decay` tested 10 distractor turns (cleanly separating short-horizon retention from session-boundary eviction); testing 50+ turn automatic summarization/compaction is planned next.

---

## 7. Conclusion

Architectural drift in autonomous coding agents is neither a single-vendor quirk nor solvable by prose instructions or passive repository skills alone. Across two independent RDF/SPARQL systems and **268 controlled runs** over six model families, we show that drift is driven by the interaction of imperative pretraining priors, an **Intent-vs-Fluency gap**, the **Passive Skill Paradox (`15.4%` voluntary load rate)**, and **session-boundary eviction**. Keeping long-horizon AI-assisted codebases faithful to declarative graph architectures requires treating architectural rules as **push-injected active context** and **executable CI gates**.
