# Why Knowledge Graphs Fail in LLM Agent Memory (And How to Fix Them): An Empirical Post-Mortem on Long-Horizon Conversational QA

**Status:** Submission-ready manuscript draft (2026-11-30; all experimental tables verified on `main`)  
**Target Venues:** ACL / EMNLP (Long Paper), NeurIPS Datasets & Benchmarks, or ISWC (Research Track)  
**Artifact Repository:** `engramist/hippocampy` (Oxigraph / SPARQL / SKOS memory engine, `learnings/` audit trail)

---

## Abstract

Knowledge graphs (KGs) are widely proposed as a structured backbone for long-horizon LLM agent memory, yet in practice flat retrieval-augmented generation (RAG) and cross-encoder rerankers routinely outperform KG-backed pipelines on conversational QA benchmarks such as LoCoMo and LongMemEval. Through a longitudinal, pre-registered ablation campaign of 50+ controlled experiments on an embedded RDF-star / SPARQL memory engine (HippoCampy over Oxigraph), we diagnose *why* graph memory fails in practice and demonstrate how to make it work.

We show that naive KG failure is not a flaw of graph representation or SPARQL inference, but a compounding failure of **isolated single-turn small-LLM extraction**: extracting facts turn-by-turn with an 8B model yields 35–53% factual error rates, leaves ~94% of object phrases as unlinked free-text strings, fragments ~50% of Concepts into degree-1 islands, and causes downstream graph retrieval and graph-facts prompt sections to *decrease* end-to-end QA accuracy (-1.4 to -5.3 points). When we replace isolated 8B extraction with context-aware, entity-resolved, SHACL-validated capture (26B model with 3-turn coreference context, closed entity-set grounding, speaker-alias merging, and person-anchored subjects) paired with an automated Evergreen SKOS Taxonomy, specificity-first SPARQL retrieval (`HAVING COUNT <= max_facts`), and shape-gated graph answering (`dated`-only `graph_facts`), blind triple error drops from **35–53% to 4.0%**, typed `HAS_OBJECT -> Concept` linking jumps **12.7×** (`~6% → 76.3%` on LoCoMo; `0.0% → 77.9%` on held-out LongMemEval-Oracle), and pure-SPARQL zero-vector `query_hits` jump up to **3.63×** (`13.7% → 36.3%` with Evergreen Taxonomy and `49.8%` with deterministic `HAS_ACTION`). End-to-end on LoCoMo (`n=809` + `222` Cat-5), the stacked system reaches a new all-time high of **`61.4%`** (combining `+3.9 pts` Multi-Hop, `+3.5 pts` Temporal [`80.1%` on `dated`], and `+5.4 pts` Cat-5 abstention). Crucially, on a completely held-out benchmark with zero conversation overlap (**LongMemEval-Oracle**, `n=100` stratified, same 8B reader, no escalation), the exact same Graph-First stack passes its pre-registered generalization gate with **`+7.0 pts`** (`48.0% → 55.0%`, `g=16, l=9`), led by **`temporal-reasoning` (`+16.7 pts`)** and **`single-session-preference` (`+20.0 pts`)**.

---

## 1. Introduction

Long-horizon conversational agents must remember facts, preferences, temporal sequences, and state updates across hundreds of turns while abstaining cleanly on unanswerable queries. Knowledge graphs (KGs) offer a compelling theoretical foundation for agent memory: every claim can hang off a canonical subject entity (`HAS_SUBJECT`), link to typed object entities (`HAS_OBJECT`), preserve exact turn provenance (`EVIDENCED_BY`), support taxonomic subsumption (`INSTANCE_OF / BROADER*`) and supersession (`DEPRECATED_BY+`), and answer aggregations (`COUNT`, `LIST`, `LATEST`, `BEFORE/AFTER`) symbolically in SPARQL rather than relying on fuzzy text retrieval.

Yet in empirical practice, KG-backed agent memory frequently underperforms flat RAG. Across our first six weeks of pre-registered benchmarking on LoCoMo (`n=809` categories 1–4 + `n=222` category-5 adversarial abstention), **every winning lever was text-side or reader-side** (`B482` conversation token budget, `B487` ±2 neighbour turns, `B538` inline relative-date resolution, `B578` window-mode cross-encoder `+2.3 pts`, `ND-18b` 2B confidence checker + 26B escalation `+4.3 pts` / `+17.1` Cat-5), while **every graph lever tied or lost** (`principled` vs. `main` `+0.2 pts`, `graph_facts` `-1.4` to `-2.5 pts`, `concept_walk` `-5.6` to `-7.6 pts`).

**Core Thesis:** *Evaluating graph retrieval and graph answering on top of an unverified, low-linking, small-LLM-extracted graph measures capture noise, not graph utility.* Once capture quality, entity resolution, taxonomic closure, and shape-gated answering are fixed in sequence, symbolic graph memory delivers durable, orthogonal gains on multi-hop, temporal, preference, and abstention tasks — and generalizes cleanly to held-out benchmarks without dataset-specific tuning.

### Contributions
1. **Empirical Post-Mortem of Naive KG Memory (Section 3):** A controlled breakdown of 50+ pre-registered trials showing how 8B isolated extraction produces 35–53% triple error, ~6% `HAS_OBJECT` density, and degree-1 Concept fragmentation that actively harms downstream QA.
2. **Graph-First Capture & Evergreen SKOS Stack (Sections 4–5):** Four general, composable mechanisms — entity-resolved 3-turn capture (`entity_resolved.py`), deterministic Evergreen SKOS Taxonomy (`evergreen_taxonomy.py`), pure-SPARQL specificity-first hub filtering (`query_hits.selective_objects`), and shape-gated `graph_facts` (`graph_facts_shapes=["when"]`) — that raise pure-SPARQL zero-vector reach by **2.65×–3.63×** and set a new LoCoMo all-time high (**`61.4%`** + **`78.4%`** Cat-5).
3. **Held-Out Generalization Proof (Section 5.1):** A pre-registered 100-question paired gate on **LongMemEval-Oracle** (zero LoCoMo overlap, identical 8B reader, no escalation) confirming **`+7.0 pts`** (`48.0% → 55.0%`) and `0.0% → 77.9%` `HAS_OBJECT` transfer.
4. **Negative Results & Precision Boundaries (Sections 3.1, 5):** Documented failure modes — including indiscriminate all-shape `graph_facts` causing 8B Multi-Hop early stopping (`-9` questions) and high-recall `HAS_ACTION` (`49.8%` Step Q) diluting 8B precision (`-6` E2E) — archived in `learnings/attempted/`.

---

## 2. System Architecture & Experimental Methodology

- **Single Source of Truth:** Embedded **Oxigraph** (`pyoxigraph`, single default graph, RDF-star reifiers) stores all durable memory state (`Message`, `Observation`, `Concept`, `AttributeProperty`, `TimeMention`); `sqlite-vec` / FTS5 acts strictly as a non-authoritative retrieval index.
- **Query-Time Property Paths Over Runtime Materialization (B407):** An empirical scaling benchmark rejected runtime OWL 2 RL materialization (>10,000× write amplification at 500 entities; >60s at 50k entities) in favor of zero-write-penalty SPARQL 1.1 property paths (`INSTANCE_OF/BROADER*`, `DEPRECATED_BY+`, 0.026 ms median).
- **Measurement Discipline (`PRINCIPLES.md`):**
  - **Primary LoCoMo Gate:** All `n=809` category 1–4 questions across five per-conversation isolated stores (`conv-26/41/48/49/50`), answered by `llama3.1:8b` (with optional `ND-18b` 2B checker + `gemma4:26b` escalation) and scored by a 3-vote strict `gemma4:26b` judge (`±1.7 pt` noise; pass `> +1.9 pts`), paired with `n=222` Category-5 adversarial abstention questions to catch hallucination tradeoffs.
  - **Published-Judge Calibration:** Re-scoring our identical control answers with the published Mem0/Zep/MemOS judge prompt yields **`69.8%`** vs. our strict judge's **`53.6%`** (`+16.2 pt` gap; our judge never passes an answer the published judge fails).
  - **Pre-Registered Pass/Kill Lines & Zero-GPU Proxies:** Every run pre-registers pass/kill thresholds before execution; deterministic CPU proxies (`Step Q` pure-SPARQL `query_hits`, `ND-7` context coverage) stop non-viable levers before spending GPU hours.

---

## 3. Post-Mortem: Why Naive Graph Memory Failed

### 3.1 Controlled Failures on the 8B-Extracted Graph

| Lever | Mechanism | 809 Accuracy Delta | Root Cause |
|---|---|---:|---|
| `concept_walk` (B503/B560) | Separate linked prompt section via `MENTIONS` | `-5.6` to `-7.6 pts` | Prompt bloat + 8B refusals (only 2% of walk rows held gold) |
| `graph_facts` (Step 3, S3-OT) | Render `query_hits` rows in prompt | `-1.4` to `-2.5 pts` | 8B facts 35–53% wrong; fired on 413–640 q (299–361 without gold) |
| `principled` profile (Step 4) | 14 graph hygiene/vote flags together | `+0.2 pts` (tie) | Starved by capture: ~6% `HAS_OBJECT` |
| `bridge_809` (2-hop over `s4p`) | Seed-turn Direct + SKOS `BROADER` bridge | `+0.00` (CE) / `-2.58` (RRF) | ~50% of Concepts are deg-1 islands; bridges are generic noun chunks (`memories`, `picture`, `fun`) |

### 3.2 Fidelity & Bottleneck Diagnosis (`ND-13`, `ND-16`, `ND-18b`)
- `ND-13` (809/809 = 100.0% exact prompt fidelity against `b10on`) showed that the 159 no-gold-in-view misses split cleanly into **73 `outside_vector_top_100` (45.9%)** and **82 ranked below seeds used (51.6%, median CE rank 24.0 vs. 5.5 seeds)**.
- **45.9% (`73/159`) of all no-gold misses were Category-1 multi-hop**, where even 26B reader escalation (`ND-18b`, `job 1019`) was completely flat (**29.4% vs. 29.4%, `+0.0`**) and the 2B checker had **AUC 0.52** (coin flip). Improving multi-hop therefore required fixing the **graph substrate**, not the reader.

---

## 4. Fixing Capture First: Entity-Resolved, Rule-Gated, SHACL-Validated Triples

### 4.1 Three Root Capture Defects Fixed (`entity_resolved.py`, PR #532 & #535)
1. **Isolated single-turn extraction → 3-turn coreference context + closed entity list** (resolving `"he"`, `"it"`, `"my class"` to canonical `Concept` nodes; `num_ctx=4096` via native Ollama `/api/chat` with `think=False` to prevent KV-cache OOM and `/v1` thinking-token truncations).
2. **Exact-string object lookup → grounded entity admission** (`HAS_OBJECT -> Concept` verified against closed set or verbatim turn span + SHACL `ObservationShape`).
3. **Speaker alias & topic-subject drift → deterministic alias merging (`HAS_ALT_LABEL` + `repoint_*`) + Principle 8 person-anchored subjects** (plus stripping `[shares an image: ...]` captions).

### 4.2 Capture Quality & Pure-SPARQL Reach Across All 5 LoCoMo Stores (`n=809`)

| Metric (`n=809` unless noted) | 8B Baseline (`s4p`) | 26B Entity-Resolved (Pilot v2) | Improvement |
|---|---:|---:|---:|
| Blind triple error rate (`conv-26`, `n=50`) | `35–53%` wrong | **`4.0%` wrong (`2/50`)** | **~10× cleaner** |
| Non-attribute `HAS_OBJECT -> Concept` (all 5 stores) | `~6%` | **`76.3%` (`2,084/2,730`)** | **12.7× jump** |
| Pure-SPARQL Step Q `HIT` (zero vectors) | `111` (`13.7%`) | **`275` (`34.0%`)** *(+40 too_broad)* | **2.5× (+148%)** |
| Failure: `gold_fact_object_is_text` | `216` | **`53`** | **-75%** |
| Failure: `no_fact_on_gold_turn` | `79` | **`38`** | **-52%** |
| Failure: `gold_fact_without_subject_edge` | `90` | **`47`** | **-48%** |

### 4.3 Orthogonal Stacking on LoCoMo (`task-322`)
- On `conv-26` (`n=152`), Pilot v2 lifted Multi-Hop by **`+9.4 pts`** (`21.9% → 31.2%`) and stacked orthogonally with `ND-18b` reader escalation to **`66.5%` (`101/152`)**.
- Across all 5 stores (`n=809` + `222` Cat-5, `graph_facts` still OFF), `pv2on` delivered a consistent **`+5.2 pt` Multi-Hop gain** (`29.4% → 34.6%`, `+8` net) and **`+5.4 pt` Cat-5 abstention gain** (`73.0% → 78.4%`), while overall accuracy trailed `b18on` slightly (`60.1%` vs. `61.1%`, `-1.0 pts`, killed) because structured graph facts were not yet surfaced in the prompt and Single-Hop had `+17` extra refusals.

---

## 5. Evergreen SKOS Taxonomy, Specificity-First SPARQL & Shape-Gated Answering

Even with `76.3%` `HAS_OBJECT` linking, **`221 / 809` (27.3%)** of questions still failed Step Q with `gold_object_not_reached_from_named_concept` (e.g., question asks about a `"hobby"`, graph has `"pottery"` with no `INSTANCE_OF / BROADER*` chain to `"hobby"`). Three deterministic graph layers resolved this without GPU cost:

1. **Evergreen Automated SKOS Taxonomy (`evergreen_taxonomy.py`, PR #530):** Inline capture hook (`enrich_concept_inline`) + idempotent GCL sweep (`sweep_store_taxonomy`) applying singular lemma normalization, WordNet hypernym walks up to a mid-level ontology ceiling, `HAS_ALT_LABEL` plural/synonym expansion, and B541 cycle protection. Across all 5 Pilot v2 stores (`7.3s` CPU, `0` errors): `+714 INSTANCE_OF`, `+505 BROADER`, `+446 HAS_ALT_LABEL`, lifting raw SPARQL reach (`HIT + too_broad`) to **`333 / 809` (`41.2%`)**.
2. **Specificity-First `query_hits.selective_objects` (PR #529):** A single pure-SPARQL selectivity filter (`GROUP BY ?kid HAVING (COUNT(DISTINCT ?o) <= MAX(?max_facts))`) drops over-broad hub Concepts (`group`, `event`, `activity`) before unioning, cutting `too_broad` collisions by `63%` (`57 → 21`) and lifting pure-SPARQL Step Q hits to **`294 / 809` (`36.3%`, `2.65×` baseline)**.
3. **Shape-Gated Graph Answering (`graph_facts_shapes=["when"]`, PR #531):**
   - **Critical Negative Finding (`task-588`, all-shape `graph_facts`):** Enabling `graph_facts` indiscriminately across all shapes lifted **Temporal to `72.5%` (`+6.4 pts` vs. `b18on`, `80.1%` on `dated` with zero category losses)** and **Cat-5 to `78.8%` (`+5.8 pts`, all-time high)**, but dropped **Multi-Hop `-9`** (`34.6% → 28.8%`) because partial `[computed: list]` / `[computed: count]` snippets caused the 8B reader to stop early instead of synthesizing across conversation turns.
   - **Solution (`task-683`, `pv2twhen`, `dated`-only `graph_facts`):** Restricting `graph_facts` to `["when"]` (with `graph_count` fallback on other shapes) achieved a **new all-time high of `61.4%` (`497/809`)** (`+0.37 pts` vs. `b18on` `494`; **`+1.36 pts / +11`** vs. `pv2on` `486`; beating/tying `b18on` on `4/5` conversations), simultaneously combining **Multi-Hop `33.3%` (`+3.9 pts`)**, **Temporal `69.6%` (`+3.5 pts`; `dated` `80.1%`, `+5.1 pts`)**, **Open-Domain `39.2%` (`+0.0`)**, and **Cat-5 `78.4%` (`+5.4 pts`)**.
   - **Single-Hop CPU Audit:** Of 44 lost Single-Hop questions vs. `b18on`, **`pv2twhen` actually had higher retrieval recall (`+8` net gold turns in view)**, `0/44` were caused by `graph_facts`, and `36/44` (`81.8%`) already had `recall = 1.0` in both arms (pure 8B presentation variance).
   - **Precision vs. Recall Boundary (`task-948`, PR #533 — archived at `learnings/attempted/pr-533-deterministic-action-roles.md`):** Deterministic spaCy/WordNet `HAS_ACTION` (`1,626` obs linked on CPU) + `altLabels v2` pushed pure-SPARQL Step Q to **`403 / 809` (`49.8%`, `3.63×`)**, but E2E dipped to `60.7%` (`-6` vs. `pv2twhen`) because broader verb matches slightly diluted precision on `dated` (`-2`) and Single-Hop (`-4`).

### 5.1 Held-Out Generalization: LongMemEval-Oracle (`task-1052`, `n=100`, 2026-11-30)

To verify Principle 4 (*Generalise, don't memorise*), we ran a pre-registered paired gate on **100 stratified LongMemEval-Oracle questions** (seed `20261129`, all 6 question types, zero LoCoMo overlap) comparing baseline 8B capture (`ctrl`) against our combined Graph-First stack (`gf`: PR #529–#532) using the **exact same `llama3.1:8b` reader** (no 26B escalation; `conversation_token_budget=0` so oracle histories exercise the graph stack; official LongMemEval judge prompts on `gemma4:26b`; `0` errors in either arm):

- **Graph capture density (`HAS_OBJECT -> Concept`):** `ctrl = 0 / 1,421 (0.0%)` → **`gf = 1,564 / 2,008 (77.9%)`** — matching LoCoMo's `76.3%` with zero dataset-specific tuning.
- **Overall accuracy (`n=100`):** `ctrl = 48.0% (48/100)` → **`gf = 55.0% (55/100)`** (**`+7.0 pts`**, `g=16, l=9`; **PASS** vs. pre-registered `+4.8 pt` pass line).

| Question Type | `n` | `ctrl` (8B Baseline) | `gf` (Graph-First) | Delta | `g / l` |
|---|---:|---:|---:|---:|---:|
| `temporal-reasoning` | 24 | 20.8% (5) | **37.5% (9)** | **+16.7 pts** | 5 / 1 |
| `single-session-preference` | 10 | 10.0% (1) | **30.0% (3)** | **+20.0 pts** | 2 / 0 |
| `knowledge-update` | 16 | 56.2% (9) | **62.5% (10)** | **+6.2 pts** | 4 / 3 |
| `multi-session` | 24 | 41.7% (10) | **45.8% (11)** | **+4.2 pts** | 5 / 4 |
| `single-session-assistant` | 12 | 91.7% (11) | 91.7% (11) | +0.0 pts | 0 / 0 |
| `single-session-user` | 14 | 85.7% (12) | 78.6% (11) | -7.1 pts | 0 / 1 |
| **Overall** | **100** | **48.0% (48)** | **55.0% (55)** | **+7.0 pts** | **16 / 9** |

---

## 6. Related Work

- **Conversational Agent Memory Systems:** Mem0, Zep/Graphiti, HippoRAG, and MemOS evaluate on LoCoMo and LongMemEval, typically using frontier cloud readers and generous LLM-judge prompts. Our published-judge calibration (`69.8%` vs. `53.6%` strict on identical control answers) highlights the `+16 pt` judge-lenience gap across papers and motivates strict, paired, same-reader ablations.
- **Enterprise Knowledge Graphs for LLM QA:** Sequeda, Allemang, and Jacob (data.world, 2023/2024) demonstrated that grounding GPT-4 over an enterprise Knowledge Graph + semantic layer triples accuracy over direct SQL (`16% → 54%`). **GraphRAG-Bench** (2025) similarly isolates graph construction fidelity, retrieval, and reasoning across 16 domains. Our post-mortem extends this literature to *streaming personal/agent memory*, showing that the same semantic-layer principle holds only when extraction produces entity-resolved, taxonomically linked triples rather than raw text strings.

---

## 7. Limitations & Threats to Validity

1. **Capture Compute Tradeoff:** Entity-resolved capture uses a 26B local model (`gemma4:26b`, `num_ctx=4096`, `~2.8s/turn`) rather than an 8B extractor; distilling this capture quality into a smaller fine-tuned extractor remains future work.
2. **8B Reader Ceiling:** On LoCoMo, even with `100%` gold turns in view, `llama3.1:8b` scores `~71%`, whereas `gemma4:26b` reaches `+9.0 pts` higher on identical prompts (`ND-16`). Thus, improvements in symbolic recall (`49.8%` Step Q) are partially bottlenecked by small-reader sensitivity to extra prompt lines.
3. **Benchmark Scope:** LongMemEval-Oracle used `n=100` stratified questions (seed `20261129`); full 500-question LongMemEval-S evaluation is left for future compute budgets.

---

## 8. Conclusion

Knowledge graphs do not fail in LLM agent memory because graphs or SPARQL are ill-suited to conversation — they fail when evaluated on top of noisy, unlinked, single-turn 8B extraction. Fixing capture first (entity resolution, 3-turn coreference, P8 person-anchored subjects, SHACL validation) and layering deterministic Evergreen SKOS Taxonomy, specificity-first SPARQL hub filtering, and shape-gated `dated` graph answering transforms graph memory from a `-2.5 pt` drag into a `+7.0 pt` held-out generalization win on LongMemEval-Oracle and a `61.4%` all-time high (`78.4%` Cat-5) on LoCoMo. Our practical rule for builders: *audit and fix triple quality and `HAS_OBJECT` density before judging any downstream graph retrieval or answering mechanism.*
