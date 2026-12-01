# Why Knowledge Graphs Fail in LLM Agent Memory: Capture Quality as the Bottleneck in Long-Horizon Conversational QA

**Status:** Working draft (v0.95, 2026-12-01 — all numbers verified against `learnings/e2e-status.md`, `learnings/lessons-learned.md`, and `learnings/results/lme_oracle_100_summary.json`; pending full-500 LongMemEval, 8B-vs-26B capture-method factorial ablation, references, figures, and reproducibility appendix)  
**Target Venues:** ACL / EMNLP (Long Paper), NeurIPS Datasets & Benchmarks, or ISWC (Research Track)  
**Artifact Repository:** `engramist/hippocampy` (Oxigraph / SPARQL / SKOS memory engine, `learnings/` audit trail)

---

## Abstract

Knowledge graphs (KGs) are widely proposed as a structured backbone for long-horizon LLM agent memory, yet in practice flat retrieval-augmented generation (RAG) and cross-encoder rerankers routinely match or outperform KG-backed pipelines on conversational QA benchmarks such as LoCoMo and LongMemEval. Through a longitudinal, pre-registered ablation campaign of 50+ controlled experiments on an embedded RDF-star / SPARQL memory engine (HippoCampy over Oxigraph), we diagnose *why* graph memory fails in practice and identify **capture quality** as the primary bottleneck.

We show that naive KG failure is not a flaw of graph representation or SPARQL inference, but a compounding failure of **isolated single-turn small-LLM extraction**: extracting facts turn-by-turn with an 8B model yields 35–53% factual error rates, leaves ~94% of object phrases as unlinked free-text strings in legacy pre-B5xx `s4p` LoCoMo stores (`25.0%` linked under current `_DEFAULT_CONFIG` 8B capture on LongMemEval), fragments ~50% of Concepts into degree-1 islands, and causes downstream graph retrieval and graph-facts prompt sections to *decrease* end-to-end QA accuracy (-1.4 to -5.3 points). When we replace isolated 8B extraction with context-aware, entity-resolved, SHACL-validated capture (26B model, `~2.8s/turn`, 3-turn coreference context, closed entity-set grounding, speaker-alias merging, and person-anchored subjects) paired with an automated Evergreen SKOS Taxonomy, specificity-first SPARQL retrieval (`HAVING COUNT <= max_facts`), and shape-gated graph answering (`dated`-only `graph_facts`), blind triple error drops from **35–53% to 4.0%**, typed `HAS_OBJECT -> Concept` linking jumps **12.7× vs. legacy `s4p`** (`~6% → 76.3%` on LoCoMo) and **3.12× vs. current `_DEFAULT_CONFIG` 8B capture** (`25.0% → 77.9%` on held-out LongMemEval-Oracle), and pure-SPARQL zero-vector `query_hits` jump **2.65×** (`13.7% → 36.3%` on 809 LoCoMo questions for the shipped configuration). End-to-end on LoCoMo (`n=809` + `222` Cat-5), the stacked Graph-First pipeline reaches **`61.4%` (`497/809`)** — statistically a **tie** with our best text-side escalation baseline `b18on` (`61.1%`, `+0.37 pts`, `g=75, l=72`, inside the `±1.7 pt` noise band and below our `+1.9 pt` pass line), while shifting *which* questions are solved (**Multi-Hop `+3.9 pts`**, **Temporal `+3.5 pts`** [`80.1%` / `+5.1 pts` vs. `pv2on` on `dated`], **Cat-5 abstention `+5.4 pts`**, vs. Single-Hop `-2.1 pts` against `b18on`). On a held-out **LongMemEval-Oracle** paired ablation (`n=100` stratified, zero LoCoMo overlap, identical 8B reader), 26B entity-resolved capture + Evergreen Taxonomy lifted accuracy **`+8.0 pts`** over clean `_DEFAULT_CONFIG` 8B capture (`47.0% → 55.0%`, `g=16, l=8`, `p = 0.152`), with `gf_no_graph_facts` (`55.0%`) 100/100 identical to `gf` because `when`-only `graph_facts` fired `0/100` on first-person queries; wiring first-person subject resolution (`#550`) raised `when`-only `graph_facts` firing to `21/100` (`temporal-reasoning +1`), yet overall accuracy dipped **`-2.0 pts`** (`55.0% → 53.0%`, `g=4, l=6`). Taken together, our evidence strongly supports **"fix capture first"** — not that the `graph_facts` answering layer adds net overall accuracy on its own.

---

## 1. Introduction

Long-horizon conversational agents must remember facts, preferences, temporal sequences, and state updates across hundreds of turns while abstaining cleanly on unanswerable queries. Knowledge graphs (KGs) offer a compelling theoretical foundation for agent memory: every claim can hang off a canonical subject entity (`HAS_SUBJECT`), link to typed object entities (`HAS_OBJECT`), preserve exact turn provenance (`EVIDENCED_BY`), support taxonomic subsumption (`INSTANCE_OF / BROADER*`) and supersession (`DEPRECATED_BY+`), and answer aggregations (`COUNT`, `LIST`, `LATEST`, `BEFORE/AFTER`) symbolically in SPARQL.

Yet in empirical practice, KG-backed agent memory frequently underperforms flat RAG. Across our first six weeks of pre-registered benchmarking on LoCoMo (`n=809` categories 1–4 + `n=222` category-5 adversarial abstention), **every winning lever was text-side or reader-side** (`B482` conversation token budget, `B487` ±2 neighbour turns, `B538` inline relative-date resolution, `B578` window-mode cross-encoder `+2.3 pts`, `ND-18b` 2B confidence checker + 26B escalation `+4.3 pts` / `+17.1` Cat-5), while **every graph lever tied or lost** (`principled` vs. `main` `+0.2 pts`, `graph_facts` `-1.4` to `-2.5 pts`, `concept_walk` `-5.6` to `-7.6 pts`).

**Core Thesis:** *Evaluating graph retrieval and graph answering on top of an unverified, low-linking, small-LLM-extracted graph measures capture noise, not graph utility.* Fixing capture quality, entity resolution, taxonomic closure, and shape-gated answering in sequence eliminates the negative drag of graph memory, yields large symbolic-reach gains (`2.65×`), and shifts end-to-end accuracy upward on multi-hop, temporal, and abstention tasks — even under an 8B reader.

### Contributions
1. **Empirical Post-Mortem of Naive KG Memory (Section 3):** A controlled breakdown of 50+ pre-registered trials showing how 8B isolated extraction produces 35–53% triple error, ~6% `HAS_OBJECT` density, and degree-1 Concept fragmentation that actively harms downstream QA.
2. **Graph-First Capture & Evergreen SKOS Stack (Sections 4–5):** Four general, composable mechanisms — entity-resolved 3-turn capture (`entity_resolved.py`, which alone delivers the `+5.4 pt` Cat-5 abstention gain to `78.4%`), deterministic Evergreen SKOS Taxonomy (`evergreen_taxonomy.py`), pure-SPARQL specificity-first hub filtering (`query_hits.selective_objects`), and shape-gated `graph_facts` (`graph_facts_shapes=["when"]`) — raising pure-SPARQL zero-vector reach **2.65×** (`13.7% → 36.3%`) and matching our strongest text-side baseline overall (`61.4%` vs. `61.1%`, inside noise) while lifting Multi-Hop (`+3.9 pts` vs. `b18on`) and Temporal (`+3.5 pts` vs. `b18on`) and preserving the capture-driven Cat-5 gain (`78.4%`).
3. **Held-Out LongMemEval-Oracle Paired Ablation & First-Person Gate (Section 5.1):** An `n=100` clean paired ablation against `_DEFAULT_CONFIG` 8B capture (`ctrl_v2`: `25.0%` `HAS_OBJECT`, `47.0%` accuracy) showing `+8.0 pts` (`55.0%`, `p = 0.152`, `77.9%` `HAS_OBJECT`) driven 100% by 26B entity-resolved capture + Evergreen Taxonomy (`gf_no_graph_facts` `55.0%`, `100/100` identical to `gf`), plus a negative follow-up gate (`#550`) where enabling first-person subject resolution fired `when`-only `graph_facts` on `21/100` questions (`temporal-reasoning +1`) but dropped overall accuracy `-2.0 pts` (`53.0%`, `g=4, l=6`).
4. **Negative Results & Precision Boundaries (Sections 3.1, 5):** Documented failure modes — including indiscriminate all-shape `graph_facts` causing 8B Multi-Hop early stopping (`-9` vs. `pv2on`) and high-recall `HAS_ACTION` (`49.8%` / `3.63×` Step Q, `task-948`) diluting 8B precision (`-6` vs. `pv2twhen`, killed and archived in `learnings/attempted/pr-533-deterministic-action-roles.md`).

---

## 2. System Architecture & Experimental Methodology

- **Single Source of Truth:** Embedded **Oxigraph** (`pyoxigraph`, single default graph, RDF-star reifiers) stores all durable memory state (`Message`, `Observation`, `Concept`, `AttributeProperty`, `TimeMention`); `sqlite-vec` / FTS5 acts strictly as a non-authoritative retrieval index.
- **Query-Time Property Paths Over Runtime Materialization (B407):** An empirical scaling benchmark rejected runtime OWL 2 RL materialization (>10,000× write amplification at 500 entities; >60s at 50k entities) in favor of zero-write-penalty SPARQL 1.1 property paths (`INSTANCE_OF/BROADER*`, `DEPRECATED_BY+`, 0.026 ms median).
- **Measurement Discipline (`PRINCIPLES.md`):**
  - **Primary LoCoMo Gate:** All `n=809` category 1–4 questions across five per-conversation isolated stores (`conv-26/41/48/49/50`), answered by `llama3.1:8b` (with optional `ND-18b` 2B checker + `gemma4:26b` escalation) and scored by a 3-vote strict `gemma4:26b` judge (`±1.7 pt` noise; pass line `> +1.9 pts` / `> +15` questions net), paired with `n=222` Category-5 adversarial abstention questions.
  - **Published-Judge Calibration:** Re-scoring identical control answers with the published Mem0/Zep/MemOS judge prompt yields **`69.8%`** vs. our strict judge's **`53.6%`** (`+16.2 pt` gap; our judge never passes an answer the published judge fails).
  - **Pre-Registered Pass/Kill Lines & Zero-GPU Proxies:** Every run pre-registers pass/kill thresholds before execution; deterministic CPU proxies (`Step Q` pure-SPARQL `query_hits`, `ND-7` context coverage) stop non-viable levers before spending GPU hours.

---

## 3. Post-Mortem: Why Naive Graph Memory Failed

### 3.1 Controlled Failures on the 8B-Extracted Graph

| Lever | Mechanism | 809 Accuracy Delta (vs. own control) | Root Cause |
|---|---|---:|---|
| `concept_walk` (B503/B560) | Separate linked prompt section via `MENTIONS` | `-5.6` to `-7.6 pts` (vs. `main`) | Prompt bloat + 8B refusals (only 2% of walk rows held gold) |
| `graph_facts` (Step 3, S3-OT) | Render `query_hits` rows in prompt | `-1.4` to `-2.5 pts` (vs. `rcon`) | 8B facts 35–53% wrong; fired on 413–640 q (299–361 without gold) |
| `principled` profile (Step 4) | 14 graph hygiene/vote flags together | `+0.2 pts` (vs. `main`, tie) | Starved by capture: ~6% `HAS_OBJECT` |
| `bridge_809` (2-hop over `s4p`) | Seed-turn Direct + SKOS `BROADER` bridge | `+0.00` (CE) / `-2.58` (RRF) | ~50% of Concepts are deg-1 islands; bridges are generic noun chunks |

### 3.2 Fidelity & Bottleneck Diagnosis (`ND-13`, `ND-16`, `ND-18b`)
- `ND-13` (809/809 = 100.0% exact prompt fidelity against `b10on`) showed that the 159 no-gold-in-view misses split cleanly into **73 `outside_vector_top_100` (45.9%)** and **82 ranked below seeds used (51.6%, median CE rank 24.0 vs. 5.5 seeds)**.
- **45.9% (`73/159`) of all no-gold misses were Category-1 multi-hop**, where even 26B reader escalation (`ND-18b`, `job 1019`) was completely flat (**29.4% vs. 29.4%, `+0.0`**) and the 2B checker had **AUC 0.52** (coin flip).

---

## 4. Fixing Capture First: Entity-Resolved, Rule-Gated, SHACL-Validated Triples

### 4.1 Three Root Capture Defects Fixed (`entity_resolved.py`, PR #532 & #535)
1. **Isolated single-turn extraction → 3-turn coreference context + closed entity list** (resolving `"he"`, `"it"`, `"my class"` to canonical `Concept` nodes; `num_ctx=4096` via native Ollama `/api/chat` with `think=False`).
2. **Exact-string object lookup → grounded entity admission** (`HAS_OBJECT -> Concept` verified against closed set or verbatim turn span + SHACL `ObservationShape`).
3. **Speaker alias & topic-subject drift → deterministic alias merging (`HAS_ALT_LABEL` + `repoint_*`) + Principle 8 person-anchored subjects** (plus stripping `[shares an image: ...]` captions).

### 4.2 Capture Quality, Compute Cost & Pure-SPARQL Reach Across All 5 LoCoMo Stores (`n=809`)

| Metric (`n=809` unless noted) | 8B Baseline (`s4p`) | 26B Entity-Resolved (Pilot v2) | Change |
|---|---:|---:|---:|
| Extractor model & latency | `llama3.1:8b` (`~0.8s/turn`) | `gemma4:26b` (`~2.8s/turn`, `num_ctx=4096`) | **~3.5× capture compute** |
| Blind triple error rate (`conv-26`, `n=50`) | `35–53%` wrong | **`4.0%` wrong (`2/50`)** | **~10× cleaner** |
| Non-attribute `HAS_OBJECT -> Concept` (all 5 stores) | `~6%` | **`76.3%` (`2,084/2,730`)** | **12.7× jump** |
| Pure-SPARQL Step Q `HIT` (zero vectors) | `111` (`13.7%`) | **`275` (`34.0%`)** *(+40 too_broad)* | **2.48× (+148%)** |
| Failure: `gold_fact_object_is_text` | `216` | **`53`** | **-75%** |
| Failure: `no_fact_on_gold_turn` | `79` | **`38`** | **-52%** |
| Failure: `gold_fact_without_subject_edge` | `90` | **`47`** | **-48%** |

### 4.3 End-to-End Capture-Only Gate (`task-322`, `pv2on` vs. `b18on`)
- On `conv-26` (`n=152`), Pilot v2 lifted Multi-Hop by **`+9.4 pts`** (`21.9% → 31.2%` vs. `b10on`) and stacked orthogonally with `ND-18b` reader escalation to **`66.5%` (`101/152`)**.
- Across all 5 stores (`n=809` + `222` Cat-5, `graph_facts` still OFF), `pv2on` delivered **`+5.2 pts` Multi-Hop** (`29.4% → 34.6%`, `+8` vs. `b18on`) and **`+5.4 pts` Cat-5 abstention** (`73.0% → 78.4%` vs. `b18c5on`), while overall 809 accuracy hit the kill line at **`60.1%` (`486/809`, `-1.0 pts` vs. `b18on` `61.1%`, `g=69, l=77`)** because structured graph facts were not yet surfaced and Single-Hop dropped `-3.4 pts` (`-15` vs. `b18on`, `+17` extra refusals).

---

## 5. Evergreen SKOS Taxonomy, Specificity-First SPARQL & Shape-Gated Answering

Even with `76.3%` `HAS_OBJECT` linking, **`221 / 809` (27.3%)** of questions still failed Step Q with `gold_object_not_reached_from_named_concept`. Three deterministic CPU/SPARQL layers resolved this without extra GPU cost:

1. **Evergreen Automated SKOS Taxonomy (`evergreen_taxonomy.py`, PR #530):** Inline capture hook + idempotent GCL sweep (`7.3s` CPU across all 5 stores, `0` errors: `+714 INSTANCE_OF`, `+505 BROADER`, `+446 HAS_ALT_LABEL`, B541 cycle-guarded), lifting raw SPARQL reach (`HIT + too_broad`) to **`333 / 809` (`41.2%`)**.
2. **Specificity-First `query_hits.selective_objects` (PR #529):** Pure-SPARQL `GROUP BY ?kid HAVING (COUNT(DISTINCT ?o) <= MAX(?max_facts))` cuts `too_broad` collisions by `63%` (`57 → 21`) and lifts shipped pure-SPARQL Step Q hits to **`294 / 809` (`36.3%`, `2.65×` `s4p`'s `111/809`)**.
3. **Shape-Gated Graph Answering (`graph_facts_shapes=["when"]`, PR #531):**
   - **Negative Result (`task-588`, `pv2tgf`, all-shape `graph_facts`):** Overall `60.8%` (`492/809`, `-0.25 pts` vs. `b18on` — killed; `+0.74 pts` vs. `pv2on`). Lifted **Temporal to `72.5%` (`+6.4 pts` vs. `b18on`, `+7.6 pts` vs. `pv2on`; `dated` `80.1%` / `+5.1 pts` vs. `pv2on` with 0 losses)** and **Cat-5 to `78.8%` (`+5.8 pts` vs. `b18c5on`)**, but dropped **Multi-Hop `-5.9 pts` (`-9` vs. `pv2on`, `34.6% → 28.8%`)** due to 8B early stopping on partial `[computed: list]` / `[computed: count]` snippets.
   - **Shipped Result (`task-683`, `pv2twhen`, `dated`-only `graph_facts`):** Restricting `graph_facts` to `["when"]` (falling back to `graph_count` on other shapes) reached **`61.4%` (`497/809`)** — **between the lines** (`+0.37 pts` / `+3` vs. `b18on` `61.1%` [`g=75, l=72`, inside `±1.7 pt` noise, below `+1.9 pt` pass line]; **`+1.36 pts` / `+11`** vs. `pv2on` `60.1%` [`g=28, l=17`]). Note on compute parity: `pv2twhen` runs the 26B model for **both** capture (`~2.8s/turn`) and escalation, whereas `b18on` runs 26B for escalation only — so an overall tie costs more capture compute in exchange for shifting per-category performance (`g / l` vs. `b18on`):
     - **Multi-Hop (`n=153`):** `33.3%` (`51`) — **`+3.9 pts` (`+6`, `g=19, l=13`) vs. `b18on`** (`29.4%`), `+4.6 pts` recovered vs. `pv2tgf` (`28.8%`)
     - **Temporal (`n=171`):** `69.6%` (`119`) — **`+3.5 pts` (`+6`, `g=17, l=11`) vs. `b18on`** (`66.1%`), `+4.7 pts` vs. `pv2on` (`64.9%`); on `when`/`dated` fired (`n=136`): **`80.1%` (`109/136`, `+5.1 pts` vs. `pv2on` `75.0%`)**
     - **Open-Domain (`n=51`):** `39.2%` (`20`) — `+0.0` (`g=4, l=4`) vs. `b18on`
     - **Single-Hop (`n=434`):** `70.7%` (`307`) — `-2.1 pts` (`-9`, `g=35, l=44`) vs. `b18on` (`72.8%`), `+1.4 pts` (`+6`) vs. `pv2on` (`69.4%`). CPU audit showed `pv2twhen` actually had **higher Single-Hop retrieval recall (`+8` net gold turns in view)**, `0/44` losses from `graph_facts`, and `36/44` (`81.8%`) already had `recall = 1.0` in both arms (8B presentation variance).
     - **Category-5 Abstention (`n=222`):** **`78.4%` (`174/222`, `+5.4 pts` vs. `b18c5on` `73.0%`)** — achieved by entity-resolved capture (`pv2on` was already `78.4%`) and preserved unchanged by taxonomy, hub filtering, and `when`-only shape gating.
   - **Negative Result — Precision vs. Recall Boundary (`task-948`, PR #533, archived at `learnings/attempted/pr-533-deterministic-action-roles.md`):** Deterministic spaCy/WordNet `HAS_ACTION` (`1,626` obs on CPU) + `altLabels v2` pushed pure-SPARQL Step Q to **`403 / 809` (`49.8%`, `3.63×`)**, but E2E was **killed at `60.7%` (`491/809`, `-0.37 pts` vs. `b18on`, `-6` vs. `pv2twhen`)** because broader verb matches diluted `dated` precision (`80.1% → 78.2%`, `-2`) and Single-Hop (`-4`).

### 5.1 Held-Out Pilot: LongMemEval-Oracle (`task-1052`, `n=100` — **Invalid Control, Re-Run Pending**)

To test Principle 4 (*Generalise, don't memorise*), we ran a paired pilot on **100 stratified LongMemEval-Oracle questions** (seed `20261129`, all 6 question types, zero LoCoMo overlap).
- **Clean 4-Arm Paired Re-Run & Ablations (`scripts/eval_longmemeval_oracle.py`, `learnings/results/lme_oracle_100_summary.json`, 2026-12-01, `n=100` stratified, seed `20261129`, same `llama3.1:8b` reader & official `gemma4:26b` judge):**
  - Replaced the invalid `task-1052` control (which omitted `observations.object_roles=True` and wrote `0/1,421` `HAS_OBJECT` edges) with **`ctrl_v2`** inheriting full `_DEFAULT_CONFIG` (`object_roles=True`, `typed_objects=True`, `entities=True`, `owl_properties=True`, `turn_dates=True`, `skos_vocab=True`), added **`gf_no_graph_facts`** (reusing the 26B entity-resolved + Evergreen Taxonomy stores with Observation/graph-linking retrieval still ON and only `graph_facts=OFF`, `selective_objects=OFF`), and gated **`gf_fp_when`** (`#550`, `first_person_subject=True` + `when`-only `graph_facts=ON`).
  - **Capture density (`HAS_OBJECT -> Concept`):** `ctrl_v2 = 355 / 1,420 (25.0%)` → `gf = 1,564 / 2,008 (77.9%)` (**`3.12×`** real jump over `main`'s actual default capture, matching LoCoMo's `76.3%` with zero dataset tuning).
  - **End-to-end accuracy (`n=100`, same 8B reader, no escalation):**
    - `ctrl_v2` (8B `_DEFAULT_CONFIG`): **`47.0%` (`47/100`)**
    - `gf_no_graph_facts` (26B entity-resolved + Evergreen Taxonomy, Observation/graph-linking ON, `graph_facts=OFF`): **`55.0%` (`55/100`)** (`+8.0 pts` vs `ctrl_v2`; `g=16, l=8`, two-sided binomial sign test `p = 0.152`)
    - `gf` (same 26B stores + `dated`-only `graph_facts=ON`, `first_person_subject=OFF`): **`55.0%` (`55/100`)** (`+8.0 pts` vs `ctrl_v2`; **`0` gained / `0` lost vs `gf_no_graph_facts` — `100/100` byte-identical answers**, because `when`-only `graph_facts` fired `0/100` on LongMemEval's first-person `"I"`/`"my"` queries)
    - `gf_fp_when` (`#550`, same 26B stores + `first_person_subject=ON` + `when`-only `graph_facts=ON`): **`53.0%` (`53/100`)** (`-2.0 pts` vs `gf_no_graph_facts`, `g=4, l=6`; `+6.0 pts` vs `ctrl_v2`, `g=18, l=12`; **gate failed, flag kept OFF**). Enabling `first_person_subject` resolved `subject_id` on `97/100` questions and fired `when`-only `graph_facts` on **`21/100`** (`temporal-reasoning` rose `9 → 10`, `+1`), but resolving `c_user` globally also triggered single-user supernode `graph_vote` on non-temporal questions (`single-session-user -2`, `multi-session -1`).
  - **By question type (`ctrl_v2` → `gf_no_graph_facts` / `gf` → `gf_fp_when`):** `temporal-reasoning` `16.7% (4) → 37.5% (9) → 41.7% (10)`, `knowledge-update` `50.0% (8) → 62.5% (10) → 62.5% (10)`, `single-session-preference` `20.0% (2) → 30.0% (3) → 30.0% (3)`, `multi-session` `41.7% (10) → 45.8% (11) → 41.7% (10)`, `single-session-assistant` `91.7% (11) → 91.7% (11) → 91.7% (11)`, `single-session-user` `85.7% (12) → 78.6% (11) → 64.3% (9)`.
  - **Honest synthesis across both benchmarks:** On LongMemEval, **100% of the `+8.0 pt` gain comes from 26B entity-resolved capture + Evergreen SKOS Taxonomy** feeding existing Observation/graph-linking retrieval, while wiring `graph_facts` to fire (`21/100`) was net `-2.0 pts`. On LoCoMo, `pv2twhen` vs. `pv2on` (`+1.36 pts` / `+11` questions) bundles Evergreen Taxonomy, `selective_objects`, and `when`-only `graph_facts` together (no LoCoMo run isolates `graph_facts` alone), and `pv2twhen` vs. `b18on` (`+0.37 pts`) sits inside noise. Wherever the `graph_facts` answering layer fires, its measured net effect is either inside noise (LoCoMo) or slightly negative (LongMemEval); our evidence supports **"fix capture first,"** not **"graph answering alone adds net overall accuracy."**

---

## 6. Related Work

- **Conversational Agent Memory Systems:** Mem0, Zep/Graphiti, **A-Mem**, **LightRAG**, **HippoRAG / HippoRAG 2**, and MemOS evaluate on LoCoMo and LongMemEval, typically using frontier cloud readers and more lenient LLM-judge prompts. Our published-judge calibration (`69.8%` vs. `53.6%` strict on identical control answers) quantifies a `+16.2 pt` judge gap and motivates paired, same-reader ablations. *(TODO before submission: add full BibTeX references and published comparison table for Graphiti, A-Mem, LightRAG, and HippoRAG 2.)*
- **Enterprise Knowledge Graphs for LLM QA:** Sequeda, Allemang, and Jacob (data.world, 2023/2024) demonstrated that grounding GPT-4 over an enterprise Knowledge Graph + semantic layer triples accuracy over direct SQL (`16% → 54%`). **GraphRAG-Bench** (2025) similarly isolates graph construction fidelity, retrieval, and reasoning across 16 domains. Our post-mortem extends this finding to streaming personal/agent memory, showing that semantic layers only pay off once extraction resolves entities and links taxonomies rather than emitting raw text.

---

## 7. Limitations, Threats to Validity & Remaining Work Before Submission

1. **Capture Compute Cost & Model-vs.-Method Confounding:** Every improved capture arm bundles two changes together — a larger extractor (`gemma4:26b`, `~2.8s/turn`, `~3.5×` slower than `llama3.1:8b`) AND the 3-turn entity-resolved capture method (`entity_resolved.py`). A factorial ablation (`8B + entity_resolved` or `26B + legacy capture`) is needed to separate model scale from extraction design and determine whether distilling the extractor is viable.
2. **Baseline Vintage & Statistical Power:** LoCoMo's `~6% → 76.3%` (`12.7×`) compares against the legacy pre-B5xx `s4p` stores (whereas current `_DEFAULT_CONFIG` 8B capture links `25.0%` on LongMemEval). LoCoMo `pv2twhen` (`61.4%` vs. `61.1%`) sits within `±1.7 pt` noise, and LongMemEval-Oracle (`n=100`, `+8.0 pts`, `p = 0.152`) isolated the gain to 26B entity-resolved capture + Evergreen Taxonomy while `#550` (`gf_fp_when`, `53.0%`, `-2.0 pts`) showed `graph_facts` did not add net accuracy; full-500 LongMemEval + flat-RAG controls remain before submission.
3. **Manuscript Artifacts Still Needed:** Formal BibTeX References section, figures (capture-error vs. Step Q reach; per-category tradeoff chart), bootstrap confidence intervals, and a Reproducibility Appendix (exact commit SHAs, flags, prompts, seeds).

---

## 8. Conclusion

Knowledge graphs do not fail in LLM agent memory because graphs or SPARQL are unsuited to conversation — they fail when evaluated on top of noisy, unlinked, single-turn 8B extraction. Fixing capture first (reducing triple error `35–53% → 4.0%` and lifting `HAS_OBJECT` `~6% → 76.3%` on LoCoMo and `77.9%` on LongMemEval) and layering deterministic Evergreen SKOS Taxonomy, specificity-first SPARQL hub filtering, and shape-gated `dated` graph answering eliminates the `-1.4` to `-7.6 pt` drag of naive KG memory, reaches `2.65×` pure-SPARQL zero-vector reach, and ties our strongest text-side escalation baseline overall on LoCoMo (`61.4%` vs. `61.1%`) while lifting Multi-Hop (`+3.9 pts`), Temporal (`+3.5 pts`), and capture-driven Cat-5 (`+5.4 pts`). Our practical rule for builders: *audit and fix capture triple quality and `HAS_OBJECT` density before judging any downstream graph retrieval or answering mechanism.*
