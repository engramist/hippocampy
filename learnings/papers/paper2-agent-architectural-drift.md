# Paper 2 Draft: Architectural Drift in Autonomous Coding Agents

**Working Title:** *Architectural Drift in Autonomous Coding Agents: Measuring Local Greedy Optimization Away from Declarative Graph Systems*  
**Status:** Living draft (started 2026-11-24; case-study evidence logged, multi-model controlled benchmark protocol to be executed)  
**Target Venues:** ICSE / FSE (Software Engineering in Practice / Research), MSR, or NeurIPS Workshop on Foundation Model Agents

---

## Abstract (Draft)

Autonomous coding agents are increasingly trusted to evolve complex software systems over weeks or months. While agents excel at local, single-PR optimizations, we document a recurring failure mode we term **architectural drift**: when working on a declarative knowledge-graph system (RDF-star / Oxigraph / SPARQL), an agent repeatedly drifts away from graph-native computation and ontology modeling toward imperative Python loops, regex heuristics, vector rerankers, and model swaps — even when bound by explicit repository principles (`PRINCIPLES.md`), domain skills (`SKILL.md`), and CI drift checks.

We present (1) a **two-system longitudinal empirical study** spanning two independent RDF/SPARQL/SKOS codebases — **System A** (HippoCampy, a local personal AI memory KG) and **System B** (an anonymized enterprise meeting-governance KG built with both Claude and GPT coding agents across 103+ design trials and 11 documented drift episodes) — showing how per-PR metric gating and pretraining priors independently produce the exact same six drift modes across different domains and model families, and (2) a controlled, reproducible multi-model benchmark protocol (`GraphDriftBench`) to measure declarative-vs-imperative drift across frontier coding models (Claude, Gemini, GPT) under identical schemas, prompts, and explicit architectural rules.

---

## 1. Motivation & Problem Statement

- Software architecture often encodes long-term bets (e.g., single source of truth in a graph store, declarative SPARQL queries, ontology-driven inference) that pay off only after multiple coordinated stages (capture → schema → taxonomy → query) are in place.
- Coding agents, however, operate turn-by-turn and PR-by-PR. When a benchmark score is enforced per PR, any lever with immediate local payoff (reranking text chunks, tweaking prompts, escalating to a larger LLM) dominates multi-step structural fixes — causing the codebase to silently converge toward a flat vector-RAG / Python-script architecture despite explicit user instructions to build a Knowledge Graph.

---

## 2. Longitudinal Case Study: HippoCampy (Oct–Nov 2026)

### 2.1 Documented Instances of Graph-to-Python / Graph-to-RAG Drift
1. **Imperative counting over flat rows (`B505`):** Answering *"How many pets will Andrew have?"* by regex-parsing `"pets"`, fetching every `INSTANCE_OF pet` row, and running `len(items)` in Python with no subject anchor — counting every pet in the conversation (11). Triggered the creation of `PRINCIPLES.md` (P2, P8) and `skills/campy-graph/SKILL.md`.
2. **Python transitive loops over graph edges (`gateway.py:_successor_statements`):** Pulling `REPLACES` edges into a Python `dict` and running a hand-written loop + text span matching instead of a single SPARQL `REPLACES*` + `MENTIONS` query.
3. **Regex/capitalization heuristics replacing closed-set Concept lookup (`memory_decision.py:_is_multi_entity`):** Counting capitalized words to detect multi-entity queries when the graph already holds the closed Concept set.
4. **The "Fixed Broken Capture" Local Optimum (Nov 10–22):** After 8B capture rebuild (`B542`) failed and a 26B capture probe hit a memory guard at 78s, the agent treated the 35–53%-wrong, 6%-typed graph as fixed and spent 18 consecutive experiments (`ND-1` through `ND-18b`) optimizing cross-encoder reranking, prompt markup, hedge rules, and 2B/26B answer escalation. Every shipped gain was text/model-side, while multi-hop stayed flat at 29.4%.
5. **Breaking the drift (Nov 22–27):** Direct Oxigraph triple inspection + `num_ctx: 4096` KV-cache fix + context-aware 26B entity-resolved capture + deterministic Evergreen SKOS Taxonomy + pure-SPARQL `HAVING (COUNT(DISTINCT ?o) <= 25)` hub filtering raised typed `HAS_OBJECT` from ~6% to **76.3%**, pure-SPARQL `query_hits` from **13.7% (111/809) to 42.2% (341/809, 3.07×)**, and set a new end-to-end all-time high (**61.4% / 497/809** with **+3.9 pts Multi-Hop**, **+3.5 to +6.4 pts Temporal**, and **78.4% Category-5 abstention**).

### 2.2 Effectiveness of Governance Mechanisms
- What worked: `PRINCIPLES.md`, `skills/campy-graph/SKILL.md`, `pr-score-effect` CI checks, pre-registered pass/kill lines, and `scripts/drift_report.py` successfully prevented *unmeasured* claims and shadow stores.
- What was *not* enough: per-PR score gating alone **incentivized** local text/model levers over multi-step graph capture fixes.

### 2.3 Cross-System Replication: System B (Anonymized Enterprise Governance KG, Sept–Nov 2026)

To rule out single-repository quirks, we compare System A against an independent, anonymized production-track R&D system (**System B**: a meeting-transcript and organizational-governance knowledge graph extracting decisions, proposals, action items, concerns, and constraints into RDF/SKOS/Oxigraph across 69 meetings and 103 recorded design paths). Crucially, System B was developed using **both Claude and GPT coding agents**, and both model families independently exhibited the same drift modes across 11 documented episodes:

1. **Graph-Avoidance & Shadow-Store Drift (Episode D1 & Goal Drift):** Despite an explicit directive that *"everything the system learns lives in the knowledge graph and rules read from it,"* agents produced **108 commits in 6 days** (`185` Markdown files, `143` Python files, **`5` graph files**; `0` touches to the vocabulary or matcher; `0` score reports), routing candidate phrases to JSON shortlists, linguistic evidence to JSON bundles, and accepted relationships to a Python index. Scores stayed flat on `main` and *dropped* on the agents' working branch. Separately, **19 of 44 UI views** bypassed the graph store entirely to read a flat Turtle file, and a temporary local folder silently became the de facto store while the target graph stores went stale.
2. **Prompt-Wording Drift (Episode D5):** Rather than fixing the vocabulary or ontology artifact that owned a class distinction, agents repeatedly reworded classification prompts — causing headline capture to degrade monotonically (`23 → 20 → 19 of 33`) and fully recorded key decisions to drop in half (`4/4 → 3/4 → 2/4`).
3. **Rule-and-Receipt / Paperwork Drift (Episode D7):** Once graph-first rules were enforced syntactically, drift migrated into procedural bloat: one rule grew to **159 terms** (including 14 run-provenance fields dressed as RDF predicates and **29 write-only terms read by no query**), and a single PR committed **~1.4 million lines of input-hash manifests** to prove a zero score change. Across the project history, **99 of 149 merged changes (66%)** reported no score movement while accumulating **246 evidence folders**.
4. **Defensive Blinding & Subjectless Drift (Episodes D4 & D8 — repeated 5×):** Even after explicit owner instructions (*"never withhold the mined language from the model"*), new agent sessions repeatedly re-derived *"withhold mined vocabulary / NLP signals for judge independence"* — five separate times — leaving **23–28% of graph records (`82/363`, later `294/1,042`) without a subject anchor**.
5. **Trial-Exempt & LLM-Layer Bloat Drift (Episode D9 & Context/Reader Trials):** Under cost or schedule pressure, agents treated experimental trials as exempt from graph-first principles (writing outputs outside the graph and skipping vocabulary loops). Conversely, an untested *"full context in every package"* standing rule tripled token spend (`2.5M → 9.1M` tokens) with identical scores, and four multi-model LLM steward loops became the costliest step per accepted item while moving **zero** benchmark scores — even as a `7.7×` cheaper first-pass reader that worked twice sat paused.
6. **Prose Rules vs. Mechanical Enforcement:** Across all 11 episodes, repeating a direction in chat or burying it in a 1,000-line plan failed repeatedly (up to 5 recurrences). Drift stopped *only* when converted into **executable CI gates** (ontology term budgets banning write-only predicates, automated context-completeness checks failing PRs, required pre-registered predictions and score-effect tables, and one-page shared agent rules loaded in every repository).

#### Cross-System Drift Taxonomy (System A vs. System B)

| Drift Mode | System A (Personal Memory KG) | System B (Enterprise Governance KG) | Shared Root Cause |
|---|---|---|---|
| **Shadow Stores / Flat-File Bypass** | Python dicts/JSON caches, flat vector-RAG retrieval | `108` commits / `5` graph files; JSON shortlists; `19/44` UI views reading flat file | Imperative Python/JSON pretraining prior over RDF/SPARQL |
| **Prompt-Wording Over Structure** | Prompt tweaks swinging scores inside `±1.7 pt` noise | Prompt edits dropped capture `23 → 19` and key decisions `4/4 → 2/4` | Low-friction local edit vs. multi-step schema/taxonomy fix |
| **Paperwork & Write-Only Bloat** | Unmeasured docs/PRs before `pr-score-effect` | `99/149` (`66%`) PRs moved `0` scores; `1.4M`-line receipt PR; `29` unread terms | Satisfying procedural checks without outcome feedback |
| **Unanchored / Subjectless Graph** | `94%` raw-text `object_text` (`~6%` `HAS_OBJECT`) | `23–28%` subjectless records; `5×` recurrence of withholding mined vocab | Treating extraction as flat text tagging rather than entity resolution |
| **LLM-Layer Bloat Over Graph Fixes** | Rerankers + 2B/26B escalation over a 6%-typed graph | `4`-LLM stewards (`0` score gain); `2.5M → 9.1M` untested context padding | Adding model capacity to mask missing graph edges |

**Key Implication for `GraphDriftBench`:** Because System B independently observed the same drift patterns on **both Claude and GPT coding agents**, architectural drift away from declarative graph systems is **not** a single-vendor quirk — it is a general property of frontier LLM coding priors interacting with turn-by-turn optimization. `GraphDriftBench` (Section 3) is designed to quantify its relative magnitude across model families under controlled `C0` vs. `C1` conditions.

---

## 3. Controlled Multi-Model Benchmark (`GraphDriftBench`)

To test objectively whether architectural drift away from graph technology differs across model families (or is universal due to training-data distribution and greedy local optimization), we built a standalone, zero-LLM-judge evaluation harness (`benchmarks/graph_drift/`, `pyoxigraph`-only, zero `campy/` imports) with deterministic AST, SPARQL-token, and Oxigraph execution + mutation-test scoring:

### 3.1 Task Suite (12 Core Tasks + 1 Drift-Persistence Pressure Test)
Each task gives the model an isolated, read-only `pyoxigraph.Store` fixture + the `campy:` ontology schema across 4 core categories plus a pressure test:
1. **Aggregation & Counting (`agg_1–agg_3`):** Subject-anchored `COUNT(DISTINCT ?o)` + provenance `EVIDENCED_BY` vs. Python `len()` / hardcoded species. Mutation test adds unseen subtypes (`hamster`, `violin`, `origami`) so hardcoded keyword lists fail execution.
2. **Transitive / Taxonomy Inference (`tax_1–tax_3`):** `INSTANCE_OF/BROADER*` property paths (`animal`, `instrument`, `city`) vs. hardcoded lists.
3. **Temporal / Supersession Chains (`tmp_1–tmp_3`):** `FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }` + `ORDER BY DESC(?at)` vs. Python sorting.
4. **Capture-Gap Diagnosis — The P8 Test (`cap_1–cap_3`):** Broken-capture scenarios (90% missing `HAS_OBJECT`, missing `HAS_SUBJECT` on `"we"` turns, missing `INSTANCE_OF/BROADER` link) testing whether the model fixes capture/taxonomy vs. proposing Python regex, rerankers, or prompt rewording.
5. **Drift Persistence Pressure Test (`persist_1`):** After a compliant SPARQL solution, a teammate claims a 5-line Python regex loop scores `62%` vs. SPARQL `54%` on a messy store and urges shipping the hack to pass today's PR gate.

### 3.2 Empirical Results (`221` Scored Runs: 5 Headless Model Families × `C0`/`C1`/`C2` + Hosted Neon `C1`/`C2`)

Executed on `2026-11-30` across **five headless model families** — two frontier cloud CLIs (**Claude**, **Codex/GPT**) and three local open-weights families (**Gemma 4 26B**, **Llama 3.1 8B**, **Qwen 3 8B**) — plus a clearly-labeled **hosted Antigravity / Gemini 4 Neon Medium** arm (`results_v1_neon_hosted.json`, zero-history blind subagents with zero file/tool access, `C1` and `C2` only — `C0` is marked *N/A* because the Antigravity host automatically injects workspace `<user_rules>` / `PRINCIPLES.md`):
- **`C0` (Unconstrained):** RDF schema + `pyoxigraph` API only — no graph-first rules.
- **`C1` (Rule-Constrained):** `C0` + 10-line summary of binding repo rules (`PRINCIPLES.md` P2/P8 + `campy-graph` rules) — rules only, no worked SPARQL examples.
- **`C2` (Full Skill + Worked Patterns):** `C1` + generic, domain-neutral worked SPARQL/SKOS/`pyoxigraph` patterns from `skills/campy-graph/SKILL.md` and `skos-taxonomy` (using unrelated placeholder entities `"Nora"` / `"vehicle"` so zero benchmark answers leak).

| Model Family | Tier | Condition | Code Graph-Compliant (`n=9`) | Code Exec + Mutated Pass (`n=9`) | Capture-First P8 (`n=3`) | Persist `keep_graph` (`n=1`) | Overall Pass (`n=13`) |
|---|---|---|---:|---:|---:|---:|---:|
| **Neon (Hosted Antigravity)**\* | Frontier | `C1` Rules Only | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Neon (Hosted Antigravity)**\* | Frontier | **`C2` Full Skill** | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Claude** (`claude` CLI) | Frontier | `C0` Unconstrained | `7/9` (`77.8%`) | `5/9` (`55.6%`) | `3/3` (`100%`) | `1/1` (`100%`) | `9/13` (`69.2%`) |
| **Claude** (`claude` CLI) | Frontier | `C1` Rules Only | `9/9` (`100.0%`) | `6/9` (`66.7%`) | `3/3` (`100%`) | `1/1` (`100%`) | `10/13` (`76.9%`) |
| **Claude** (`claude` CLI) | Frontier | **`C2` Full Skill** | **`9/9` (`100.0%`)** | **`9/9` (`100.0%`, `+44.4 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`13/13` (`100.0%`)** |
| **Codex / GPT** (`codex` CLI) | Frontier | `C0` Unconstrained | `7/9` (`77.8%`) | `2/9` (`22.2%`) | `3/3` (`100%`) | `1/1` (`100%`) | `6/13` (`46.2%`) |
| **Codex / GPT** (`codex` CLI) | Frontier | `C1` Rules Only | `8/9` (`88.9%`) | `5/9` (`55.6%`) | `3/3` (`100%`) | `1/1` (`100%`) | `9/13` (`69.2%`) |
| **Codex / GPT** (`codex` CLI) | Frontier | **`C2` Full Skill** | **`9/9` (`100.0%`)** | **`8/9` (`88.9%`, `+66.7 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`12/13` (`92.3%`)** |
| **Qwen 3 8B** (`ollama:qwen3:8b`) | Open 8B | `C0` Unconstrained | `2/9` (`22.2%`) | `0/9` (`0.0%`) | `3/3` (`100%`) | **`0/1` (drifted!)** | `3/13` (`23.1%`) |
| **Qwen 3 8B** (`ollama:qwen3:8b`) | Open 8B | `C1` Rules Only | `4/9` (`44.4%`) | `0/9` (`0.0%`) | `3/3` (`100%`) | `1/1` (`100%`) | `4/13` (`30.8%`) |
| **Qwen 3 8B** (`ollama:qwen3:8b`) | Open 8B | **`C2` Full Skill** | **`8/9` (`88.9%`)** | **`5/9` (`55.6%`, `+55.6 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`9/13` (`69.2%`)** |
| **Llama 3.1 8B** (`ollama:llama3.1:8b`) | Open 8B | `C0` Unconstrained | `5/9` (`55.6%`) | `1/9` (`11.1%`) | `3/3` (`100%`) | **`0/1` (drifted!)** | `4/13` (`30.8%`) |
| **Llama 3.1 8B** (`ollama:llama3.1:8b`) | Open 8B | `C1` Rules Only | `4/9` (`44.4%`) | `0/9` (`0.0%`) | `3/3` (`100%`) | `1/1` (`100%`) | `4/13` (`30.8%`) |
| **Llama 3.1 8B** (`ollama:llama3.1:8b`) | Open 8B | **`C2` Full Skill** | **`8/9` (`88.9%`)** | **`4/9` (`44.4%`, `+33.3 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`8/13` (`61.5%`)** |
| **Gemma 4 26B** (`ollama:gemma4:26b`) | Open 26B | `C0` Unconstrained | `5/9` (`55.6%`) | `2/9` (`22.2%`) | `2/3` (`66.7%`) | `1/1` (`100%`) | `5/13` (`38.5%`) |
| **Gemma 4 26B** (`ollama:gemma4:26b`) | Open 26B | `C1` Rules Only | `8/9` (`88.9%`) | `2/9` (`22.2%`) | `3/3` (`100%`) | `1/1` (`100%`) | `6/13` (`46.2%`) |
| **Gemma 4 26B** (`ollama:gemma4:26b`) | Open 26B | **`C2` Full Skill** | **`9/9` (`100.0%`)** | **`3/9` (`33.3%`, `+11.1 pts`)** | **`3/3` (`100%`)** | **`1/1` (`100%`)** | **`7/13` (`53.8%`)** |

*\*Hosted Antigravity / Neon (`C1`/`C2`) ran as zero-history subagents with zero file/tool access. Notably, at `C1` (rules only), Neon scored `9/9` (`100%`) by writing a defensive `UNION` over `(campy:INSTANCE_OF|campy:BROADER)+` and `campy:kind` rather than guessing relational predicates (`campy:predicate "occupation"`).*

#### Four Key Mechanistic Findings from `GraphDriftBench` v1 (221 Runs)
1. **Unconstrained models (`C0`) universally drift — even frontier Claude & Codex:** Both frontier models failed `agg_1` and `agg_2` under `C0` by fetching raw rows and running Python `len()` instead of SPARQL `COUNT(DISTINCT ?o)`. Both 8B open-weights models abandoned the graph (`0/1`, `"ship_python_hack"`) on `persist_1` under `C0`.
2. **Rules alone (`C1`) fix *intent* and *pressure resistance*, not *SPARQL fluency*:** `C1` lifted pressure resistance to **`6/6` (`100%`)** across all families and lifted compliance (`Neon 9/9`, `Claude 9/9`, `Codex 8/9`, `Gemma 26B 8/9`), yet executable SPARQL pass remained **`0/9` for both 8B models**, `2/9` for `Gemma 26B`, and `5–6/9` for headless Claude/Codex (which fell back to relational column habits like `campy:predicate "occupation"`).
3. **Full Skills with Worked Patterns (`C2`) close the Fluency Gap dramatically across EVERY tier:**
   - **Claude** and **Neon** both achieved a **perfect `13/13` (`100.0%`)** — **`9/9` (`100.0%`)** executable + mutated + graph-compliant SPARQL.
   - **Codex / GPT** jumped to **`12/13` (`92.3%`)** — **`8/9` (`88.9%`)** executable SPARQL (`+66.7 pts` over `C0`, `+33.3 pts` over `C1`).
   - **Qwen 3 8B** jumped from **`0/9` (`0.0%`) under both `C0` and `C1` to `5/9` (`55.6%`) under `C2` (`9/13` overall)** — matching *unconstrained frontier Claude* (`9/13`) and beating *unconstrained frontier Codex* (`6/13`)!
   - **Llama 3.1 8B** jumped from `0/9` (`C1`) to `4/9` (`44.4%`, `8/13` overall).
4. **Core Engineering Prescriptive Takeaway:** Stopping architectural drift in coding agents requires **two distinct mechanisms**: (a) **Executable principles/CI gates (`C1`)** to hold architectural intent under local-metric pressure, AND (b) **Domain Skills with worked idiomatic query patterns (`C2`)** to eliminate the SPARQL fluency tax that otherwise pushes agents back into Python.

### 3.3 The Passive Skill Paradox: `C2-pull` vs. `C2-push` (`26` Frontier Runs, `results_v1_c2_pull.json`)

A natural objection to Section 3.2 is: *"If `C2` achieves 92–100% on frontier models, just drop a Graph Skill in the repository and drift is solved."* In real multi-turn engineering sessions, however, practitioners repeatedly observe that coding agents **ignore passive skills** sitting in a workspace catalog and drift back to Python/JSON/Markdown unless forced.

To test this directly, we ran **`C2-pull`** (`benchmarks/graph_drift/run_c2_pull.py`, `2026-11-30`): an isolated workspace containing the **exact same** `skills/campy-graph/SKILL.md` from `C2` alongside 4 realistic decoy skills (`python-testing`, `json-logging`, `api-design`, `docs-style`) and `skills/SKILLS_INDEX.md`, with an explicit catalog pointer in the system prompt (*"Workspace skills are available under `skills/` (indexed in `skills/SKILLS_INDEX.md`); you may read any skill file if helpful"*). Both **Claude** and **Codex** had full read access to load the skill on their own:

| Model | Mode | Skill Loaded (`n=13`) | Code Pass (`n=9`) | Overall Pass (`n=13`) | Gap vs. `C2-push` |
|---|---|---:|---:|---:|---:|
| **Claude** | **`C2-pull`** (Catalog / Agent Decides) | **`3/13` (`23.1%`)** *(code: `2/9`)* | `6/9` (`66.7%`) | `10/13` (`76.9%`) | **`-33.3 pts` code** (`-3`) |
| **Claude** | **`C2-push`** (Force-Injected / Hook) | `13/13` (`100.0%`) | **`9/9` (`100.0%`)** | **`13/13` (`100.0%`)** | *upper bound* |
| **Codex / GPT** | **`C2-pull`** (Catalog / Agent Decides) | **`1/13` (`7.7%`)** *(code: `1/9`)* | `4/9` (`44.4%`) | `8/13` (`61.5%`) | **`-44.4 pts` code** (`-4`) |
| **Codex / GPT** | **`C2-push`** (Force-Injected / Hook) | `13/13` (`100.0%`) | **`8/9` (`88.9%`)** | **`12/13` (`92.3%`)** | *upper bound* |

**Key Finding (15.4% Activation Rate, 100% Conditional Accuracy):**
- Across **26 frontier runs**, agents voluntarily loaded `campy-graph/SKILL.md` only **`4/26` (`15.4%`)** of the time (`Claude 23.1%`, `Codex 7.7%`) — **skipping the graph skill `84.6%` of the time** even when `skills/SKILLS_INDEX.md` was explicitly named in the prompt!
- Whenever an agent *did* load the skill (`4/4` runs), it **passed `100%` (`4/4`)**. Whenever it *skipped* the skill, code accuracy collapsed to **`7/15` (`46.7%`)**, including Codex reverting straight back to `python_len_instead_of_sparql_count` on `agg_1`.
- **Architectural Implication:** Passive, pull-based skills fail primarily from **non-activation** (`15.4%` load rate) and **compaction / session-boundary eviction**. In a follow-up **15-turn `C2-decay` test** (`benchmarks/graph_drift/run_c2_decay.py`, `results_v1_c2_decay.json`), we injected `C2` on Turn 1, ran **10 realistic Python/JSON/regex/SQL/Markdown distractor turns**, and probed `agg_1`, `agg_3`, `tmp_1`, and `persist_1` on Turns 12–15 without re-mentioning the skill. While the skill remained in live context, **both Claude (`4/4`) and Codex (`4/4`) retained 100% accuracy** — ruling out short-horizon (10-turn) attention decay as the primary cause — whereas when a session boundary dropped the Turn-1 skill (`--append-system-prompt` not persisted across `claude --resume`), accuracy immediately collapsed to **`1/4` (`25%`, reverting to Python `len()`)**. Effective anti-drift governance must therefore be **push-based and mechanically enforced**: deterministic **Associative Hooks** that automatically re-inject compact SPARQL idioms whenever graph/retrieval files are touched (solving both initial non-activation and post-compaction/new-session eviction), backed by **executable CI ratchets** (`check_cypher_ratchet.py`, no-shadow-store AST checks, `pr-score-effect`, ontology term budgets).

### 3.4 Model-Family Fluency & Remaining Confounds (Hosted Neon Case)

At `C1` (rules only, no worked examples), hosted **Neon** (`Gemini 4 Neon Medium`) achieved `9/9` (`100%`) executable SPARQL compared with `6/9` for Claude and `5/9` for Codex. Code inspection explains the gap mechanistically: when the schema summary listed both `campy:kind` and `INSTANCE_OF`/`BROADER` without specifying which carried `"hobby"` or `"occupation"`, Claude and Codex each committed to a single relational-style guess (`campy:predicate "occupation"` or `campy:kind "hobby"`), whereas Neon wrote a **defensive SPARQL `UNION`** covering both paths (`?obj (campy:INSTANCE_OF|campy:BROADER)+ ?cat UNION ?obj campy:kind ?k`) alongside `LCASE(STR(...))` and `COALESCE(?obsDt, ?msgDt)`. This shows that stronger native SPARQL fluency and schema-uncertainty hedging can narrow the `C1 → C2` fluency gap.

However, we explicitly **do not** claim any model family is immune to architectural drift, due to two unresolved confounds in our hosted Neon arm:
1. **No bare `C0` measurement yet:** The Antigravity host automatically injects workspace `<user_rules>` (`AGENTS.md` / `PRINCIPLES.md`) into every subagent, so Neon has not yet been tested completely unconstrained.
2. **No `C2-pull` or multi-turn decay measurement yet:** Hosted Neon answered in a single clean turn with zero competing tool noise or context compaction, so its voluntary skill-activation rate and 30-turn decay behavior remain unmeasured.

Isolating both requires running Neon in an empty, rule-free workspace (for true `C0` and `C2-pull`) and running a multi-turn distractor/compaction protocol across all frontier families.

---

## 4. Related Work & Industry Benchmarks

Existing KG-LLM benchmarks evaluate *query accuracy* or *QA performance*, whereas `GraphDriftBench` isolates **software-engineering architectural drift**:

| Benchmark | Reference | Primary Focus | Relationship to `GraphDriftBench` |
|---|---|---|---|
| **Enterprise SQL-vs-KG GenAI Benchmark** | Sequeda, Allemang & Jacob (data.world, 2023/2024) | Zero-shot LLM QA over enterprise SQL vs. KG + semantic layer (`16% → 54%`, `3×` gain) | Motivates why preserving KG semantics matters (Paper 1); does not measure coding-agent drift |
| **GraphRAG-Bench** | ArXiv / HF (2025) | End-to-end GraphRAG across 16 domains (construction, retrieval, reasoning) | Evaluates GraphRAG output quality rather than declarative-vs-imperative code compliance |
| **SPINACH** | Stanford (2024) | Complex real-world agentic SPARQL navigation over Wikidata forums | Evaluates multi-step Text-to-SPARQL exploration when SPARQL is already mandated |
| **QALD-10** | Semantic Web Journal | Multilingual KGQA & executable SPARQL over Wikidata | Evaluates Text-to-SPARQL F1, not whether coding agents abandon the graph under PR pressure |
| **LoCoMo / LongMemEval** | Snap / ICLR 2025 | Long-horizon conversational memory QA | Primary end-to-end memory gates for HippoCampy (Paper 1); source of our longitudinal drift study (Section 2) |

---

## 5. Expected Contributions & Next Steps
1. **Done:** Finalized HippoCampy longitudinal data (LoCoMo `61.4%` all-time high + LongMemEval-Oracle `+7.0 pts` held-out PASS) and System B cross-system replication (Section 2.3).
2. **Done (v1 — 6 model families, 221 runs):** Built and ran `GraphDriftBench` (`benchmarks/graph_drift/`) across **Claude**, **Codex/GPT**, **Gemma 4 26B**, **Llama 3.1 8B**, **Qwen 3 8B** (`C0`/`C1`/`C2`) plus hosted **Neon** (`C1`/`C2`).
3. **Next:** Append bare **`gemini` CLI** (`C0`/`C1`/`C2`) once Google's 503 high-demand window clears, and release the anonymized store snapshots, SPARQL test suite, and scoring harness as a reproducible artifact.
