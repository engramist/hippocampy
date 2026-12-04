# Why Knowledge Graphs Fail in LLM Agent Memory: Capture Quality as the Bottleneck in Long-Horizon Conversational QA

**Status:** Camera-ready manuscript (v1.1, 2026-12-03 — all numbers verified against `learnings/e2e-status.md`, `learnings/lessons-learned.md`, `learnings/results/lme_oracle_100_summary.json`, and pre-registered `learnings/results/lme_s_30_summary.json`, with deterministic SVG figures)  
**Target Venues:** ACL / EMNLP (Long Paper), NeurIPS Datasets & Benchmarks, or ISWC (Research Track)  
**Artifact Repository:** `engramist/hippocampy` (Oxigraph / SPARQL / SKOS memory engine, `learnings/` audit trail)

---

## Abstract

Knowledge graphs (KGs) are widely proposed as a structured backbone for long-horizon LLM agent memory, yet tuned text-retrieval pipelines routinely match or outperform naive KG pipelines on conversational QA benchmarks. Through 50+ pre-registered ablations on an embedded RDF-star/Oxigraph memory engine (HippoCampy), we show that naive KG failure stems not from graph representation or SPARQL, but from **capture quality**. Isolated single-turn 8B extraction produces 35–53% factual error rates, leaves 75–94% of objects unlinked, fragments half of all Concepts into degree-1 islands, and causes downstream graph retrieval to hurt accuracy (-1.4 to -7.6 points). Replacing isolated extraction with 3-turn context-aware, entity-resolved 26B capture and an automated Evergreen SKOS Taxonomy cuts blind triple error to **4.0%**, lifts typed object linking to **76.3%** on LoCoMo (12.7× over legacy stores) and **77.9%** on LongMemEval-Oracle (3.12× over default 8B capture), and raises pure-SPARQL zero-vector reach 2.65×. On LoCoMo (n=809), the stacked pipeline ties our strongest text-escalation baseline overall (61.4% vs. 61.1%) while lifting Multi-Hop (+3.9 pts), Temporal (+3.5 pts), and Category-5 abstention (+5.4 pts). On held-out LongMemEval-Oracle (n=100, identical 8B reader), 26B context-aware capture reaches **55.0%**, significantly beating stripped Flat-RAG (**38.0%**, +17.0 pts, p=0.0023) and directionally outperforming true unfiltered **Full-History** reading (**45.0%**, +10.0 pts, p=0.110; post-hoc tertiles show +36.4 pts / 13–1 on >7k tokens). However, a **pre-registered confirmatory test on LongMemEval-S** (n=30, ~101k–110k tokens with ~38 distractor sessions) falsified the pure length extrapolation on an 8B reader: zero-truncation 128k Full-History reached **50.0%** (~932 s/query), while both 26B capture and Flat-RAG tied at **36.7%** (p=0.344). Forensic auditing showed `gf_26b` already achieved **91.7% evidence-turn recall** — swapping only the reader to 26B on those exact bundles jumped accuracy to **66.7%** (+30.0 pts, p=0.0117), and trimming verbose Assistant turns lifted the 8B reader to **43.3%**. Crucially, typed-link density does **not** track accuracy across capture arms (25% → 3% → 78% links vs. 47% → 51% → 55% accuracy), and symbolic `graph_facts` answering dipped accuracy (-2.0 to -5.0 pts) — suggesting **context-aware Observation text** as the primary driver on dense histories.

---

## 1. Introduction

Long-horizon conversational agents must remember facts, preferences, temporal sequences, and state updates across hundreds of turns while abstaining cleanly on unanswerable queries. Knowledge graphs offer an appealing structural foundation: every claim hangs off a canonical subject entity (`HAS_SUBJECT`), links to a typed object entity (`HAS_OBJECT`), preserves exact turn provenance (`EVIDENCED_BY`), supports taxonomic subsumption (`INSTANCE_OF/BROADER*`) and supersession (`DEPRECATED_BY+`), and enables symbolic SPARQL queries.

Yet in empirical practice, KG-backed agent memory frequently underperforms flat RAG. Across our first six weeks of pre-registered benchmarking on LoCoMo (n=809 categories 1–4 plus n=222 category-5 adversarial abstention), every winning lever was text-side or reader-side (conversation token budgeting, ±2 neighbour turns, inline relative-date resolution, window-mode cross-encoder reranking +2.3 pts, and a 2B confidence checker with 26B reader escalation +4.3 pts / +17.1 Cat-5), while every graph lever tied or lost (graph hygiene profile +0.2 pts, graph-facts prompt sections -1.4 to -2.5 pts, and concept-walk retrieval -5.6 to -7.6 pts).

**Core Thesis:** *Evaluating graph retrieval and graph answering on top of an unverified, low-linking, small-LLM-extracted graph measures capture noise, not graph utility.* Fixing capture quality and taxonomic closure eliminates the negative drag of graph memory and delivers large, statistically significant gains over same-reader Flat-RAG on held-out LongMemEval-Oracle — even while downstream symbolic graph-facts answering remains neutral or slightly negative.

### Contributions
1. **Empirical Post-Mortem of Naive KG Memory (Section 3):** A controlled breakdown of 50+ pre-registered trials showing how isolated 8B extraction produces 35–53% triple error, low typed-object density, and degree-1 Concept fragmentation that actively harms downstream QA.
2. **Entity-Resolved Capture & Evergreen SKOS Stack (Sections 4–5):** Four general, composable mechanisms — 3-turn entity-resolved capture (`entity_resolved.py`), deterministic Evergreen SKOS Taxonomy (`evergreen_taxonomy.py`), pure-SPARQL specificity-first hub filtering (`query_hits.selective_objects`), and date-only shape-gated `graph_facts` — raising pure-SPARQL zero-vector reach 2.65× (13.7% to 36.3%) and matching our strongest text-escalation baseline overall on LoCoMo (61.4% vs. 61.1%) while lifting Multi-Hop (+3.9 pts), Temporal (+3.5 pts), and capture-driven Category-5 abstention (+5.4 pts to 78.4%).
3. **Seven-Arm LongMemEval-Oracle Evaluation & Mechanism Audit (Section 5.2):** A paired held-out evaluation (n=100, identical 8B reader) showing that 26B context-aware capture (55.0%) significantly beats stripped Flat-RAG (38.0%, +17.0 pts, p=0.0023) and directionally outperforms true unfiltered Full-History reading of all oracle sessions (45.0%, +10.0 pts, p=0.110). Intermediate capture arms (47.0% → 51.0% → 55.0%) are directional, and crucially reveal that **typed-link density does not track accuracy** (25.0% → 3.0% → 77.9% `HAS_OBJECT`), while activating `graph_facts` answering yielded -2.0 pts (53.0%).
4. **Negative Results & Precision Boundaries (Sections 3.1, 5):** Documented failure modes — including all-shape `graph_facts` causing 8B Multi-Hop early stopping (-9 questions), high-recall deterministic action roles (49.8% / 3.63× pure-SPARQL reach) diluting 8B precision (-6 questions, killed), and `llama3.1:8b` failing to preserve strict closed-set object linking under the entity-resolved prompt (3.0% `HAS_OBJECT`).

---

## 2. System Architecture & Experimental Methodology

- **Single Source of Truth:** Embedded **Oxigraph** (`pyoxigraph`, single default graph, RDF-star reifiers) stores all durable memory state (`Message`, `Observation`, `Concept`, `AttributeProperty`, `TimeMention`); `sqlite-vec` / FTS5 acts strictly as a non-authoritative retrieval index.
- **Query-Time Property Paths Over Runtime Materialization:** An empirical scaling benchmark rejected runtime OWL 2 RL materialization (>10,000× write amplification at 500 entities; >60s at 50k entities) in favor of zero-write-penalty SPARQL 1.1 property paths (`INSTANCE_OF/BROADER*`, `DEPRECATED_BY+`, 0.026 ms median).
- **Measurement Discipline:**
  - **Primary LoCoMo Gate:** All n=809 category 1–4 questions across five per-conversation isolated stores, answered by `llama3.1:8b` (with optional 2B confidence checker + `gemma4:26b` escalation) and scored by a 3-vote strict `gemma4:26b` judge (±1.7 pt noise band; pre-registered pass line > +1.9 pts), paired with n=222 Category-5 adversarial abstention questions.
  - **Published-Judge Calibration:** Re-scoring identical control answers with the published Mem0/Zep/MemOS judge prompt yields **69.8%** vs. our strict judge's **53.6%** (+16.2 pt gap; our judge never passes an answer the published judge fails).
  - **Zero-GPU Proxies & Pre-Registration:** Every run pre-registers pass/kill thresholds before execution; deterministic CPU proxies (pure-SPARQL zero-vector hit rate and gold-turn context coverage) screen levers before spending GPU hours.

---

## 3. Post-Mortem: Why Naive Graph Memory Failed

### 3.1 Controlled Failures on the 8B-Extracted Graph

| Lever | Mechanism | LoCoMo 809 Delta (vs. own control) | Root Cause |
|---|---|---:|---|
| Concept-walk retrieval | Separate linked prompt section via `MENTIONS` | -5.6 to -7.6 pts | Prompt bloat + 8B refusals (only 2% of walk rows held gold) |
| Unfiltered graph-facts | Render `query_hits` rows in prompt | -1.4 to -2.5 pts | 8B facts 35–53% wrong; fired on 413–640 q (299–361 without gold) |
| Graph-hygiene profile | 14 graph hygiene/vote flags together | +0.2 pts (tie) | Starved by capture: ~6% `HAS_OBJECT` in legacy stores |
| 2-hop graph bridge | Seed-turn direct + SKOS `BROADER` bridge | +0.00 (CE) / -2.58 (RRF) | ~50% of Concepts are degree-1 islands; bridges are generic nouns |

### 3.2 Fidelity & Bottleneck Diagnosis
Exact prompt-fidelity analysis (809/809) showed that the 159 no-gold-in-view misses split cleanly into 73 outside vector top-100 (45.9%) and 82 ranked below the retrieved seed window (51.6%, median cross-encoder rank 24.0 vs. 5.5 seeds). Nearly half (45.9%, 73/159) of all no-gold misses were Category-1 multi-hop questions, where even 26B reader escalation stayed completely flat (29.4% vs. 29.4%) and the 2B confidence checker performed at chance (AUC 0.52).

---

## 4. The Graph-First Capture & Taxonomy Stack

Direct Oxigraph triple audits revealed that isolated single-turn 8B extraction suffered three structural defects: (1) missing coreference across turns, (2) raw free-text object strings instead of resolved Concepts, and (3) disconnected kind hierarchies. We addressed these with four general, dataset-agnostic mechanisms:

1. **Entity-Resolved 3-Turn Capture (`entity_resolved.py`):** Feeds a 3-turn sliding window plus the store's closed Concept/speaker lexicon to `gemma4:26b` via native Ollama `/api/chat` (`think=False`, `num_ctx=4096`, `~2.8s/turn`), emitting SHACL-validated `Observation` triples with canonical `HAS_SUBJECT` and `HAS_OBJECT` Concept links. Blind human audit on 50 sampled triples showed factual error dropping from **35–53% to 4.0%**, and `HAS_OBJECT -> Concept` linking rising from **~6% (legacy stores) to 76.3%** on LoCoMo and from **25.0% (current default 8B) to 77.9%** on LongMemEval-Oracle.
2. **Deterministic Evergreen SKOS Taxonomy (`evergreen_taxonomy.py`):** Post-capture sweep linking Concepts via WordNet hypernym closure (`INSTANCE_OF`, `BROADER`) and morphological `HAS_ALT_LABEL` variants on CPU ($0 GPU).
3. **Specificity-First SPARQL Hub Filtering (`query_hits.selective_objects`):** Drops over-broad hub Concepts (>25 live facts per subject) directly inside SPARQL via `HAVING (COUNT(DISTINCT ?o) <= 25)` rather than Python filtering, raising pure-SPARQL zero-vector reach 2.65× (13.7% → 36.3% on LoCoMo 809).
4. **Shape-Gated Graph Answering (`graph_facts_shapes=["when"]`):** Restricts rendered `[computed: ...]` sections to temporal (`when`) questions after all-shape `graph_facts` caused 8B Multi-Hop early stopping (-9 questions).

---

## 5. End-to-End Results

### 5.1 LoCoMo-10 Main Gate (n=809 Categories 1–4 + n=222 Category-5 Abstention)

All arms below share the same 8B reader + 2B confidence checker + 26B escalation harness and strict 3-vote 26B judge (internal run IDs mapped in Appendix A):

| Arm | Overall (n=809) | Multi-Hop (n=153) | Temporal (n=171) | Open-Domain (n=51) | Single-Hop (n=434) | Cat-5 Abstention (n=222) | Pure-SPARQL Reach |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Text-Escalation Baseline** (Legacy 8B capture) | 61.1% (494) | 29.4% (45) | 66.1% (113) | 39.2% (20) | **72.8% (316)** | 73.0% (162) | 13.7% (111) |
| **26B Entity-Resolved Capture Only** | 60.1% (486) | **34.6% (53)** | 66.1% (113) | 37.3% (19) | 69.4% (301) | **78.4% (174)** | 34.0% (275) |
| **+ Taxonomy + All-Shape Graph Facts** | 60.8% (492) | 28.8% (44) | **72.5% (124)** | 33.3% (17) | 70.7% (307) | **78.8% (175)** | 36.3% (294) |
| **+ Taxonomy + Date-Only Graph Facts** | **61.4% (497)** | 33.3% (51) | 69.6% (119) | **39.2% (20)** | 70.7% (307) | **78.4% (174)** | 36.3% (294) |
| **+ Action Roles & Broad AltLabels (Killed)** | 60.7% (491) | 33.3% (51) | 68.4% (117) | 39.2% (20) | 69.8% (303) | 78.4% (174) | **49.8% (403)** |

**Key Observations on LoCoMo:**
- Overall, **26B Entity-Resolved + Taxonomy + Date-Only Graph Facts** reaches 61.4% (497/809) — statistically a **tie** with the Text-Escalation Baseline (61.1%, +0.37 pts, 75 gained / 72 lost, inside the ±1.7 pt noise band), while shifting capability toward harder reasoning categories: **Multi-Hop +3.9 pts**, **Temporal +3.5 pts** (80.1% on fired `dated` questions), and **Cat-5 abstention +5.4 pts** (driven by 26B capture alone), offset by Single-Hop -2.1 pts (-9 questions).
- Adding deterministic action roles pushed pure-SPARQL reach to 49.8% (3.63×), but broader matches diluted 8B precision (-6 questions vs. Date-Only Graph Facts, killed).
- Note that the +1.36 pt (+11 question) lift from Capture Only (60.1%) to Taxonomy + Date-Only Graph Facts (61.4%) bundles Evergreen Taxonomy, hub filtering, and date-only `graph_facts` together; no LoCoMo run isolates `graph_facts` alone.

### 5.2 Held-Out LongMemEval-Oracle Seven-Arm Evaluation & Mechanism Audit (n=100)

To test generalization with zero LoCoMo overlap, compare against both stripped Flat-RAG and true unfiltered Full-History reading, and probe what aspect of capture actually drives accuracy, we ran a 7-arm paired evaluation (`scripts/eval_longmemeval_oracle.py`, committed per-question verdicts in `learnings/results/lme_oracle_100_summary.json`) on 100 stratified LongMemEval-Oracle questions (seed 20261129, all six question types). Every arm uses the **exact same `llama3.1:8b` reader** (no 26B escalation) and the **official LongMemEval type-specific `gemma4:26b` judge** (zero errors). Note that our Flat-RAG baseline is a stripped-down retrieval configuration (`CAMPY_PROFILE=main`, all Observations, graph linking, and `question_analysis` off, with window cross-encoder on; freshly run from scratch with `config_env` logged on all 100 records) rather than our tuned LoCoMo text-escalation pipeline. **Full-History (Raw Unfiltered)** bypasses Campy's conversation-stage question filter completely, passing every raw haystack session and turn (both `user` and `assistant`, zero `?` turns dropped) directly to `llama3.1:8b` at 32k context (`num_ctx=32768`, zero truncation; an earlier filtered all-non-question-turns arm scored 43.0% and is retained in the summary JSON for auditability):

| Arm | Capture Model & Method | `HAS_OBJECT -> Concept` | Overall (n=100) | vs. Flat-RAG | vs. Full-History (Raw) |
|---|---|---:|---:|---:|---:|
| **Flat-RAG (Stripped Baseline)** | None (`main` profile; vector + FTS + window CE; Observations & graph OFF) | — | **38.0% (38)** | reference | -7.0 pts (p=0.189) |
| **Full-History (Raw Unfiltered)** | None (all raw oracle sessions, both roles, zero turns filtered, 32k ctx) | — | **45.0% (45)** | +7.0 pts (p=0.189) | reference |
| **Default 8B Capture** | `llama3.1:8b` legacy default capture (`_DEFAULT_CONFIG`, `principled` profile) | 355 / 1,420 (**25.0%**) | **47.0% (47)** | +9.0 pts (p=0.122) | +2.0 pts (p=0.856) |
| **8B Entity-Resolved Capture** | `llama3.1:8b` + 3-turn entity-resolved + Evergreen Taxonomy | 54 / 1,804 (**3.0%**) | **51.0% (51)** | **+13.0 pts (p=0.024)** | +6.0 pts (p=0.286) |
| **26B Entity-Resolved (No Graph-Facts)** | `gemma4:26b` + 3-turn entity-resolved + Taxonomy (`graph_facts` OFF) | 1,564 / 2,008 (**77.9%**) | **55.0% (55)** | **+17.0 pts (p=0.0023)** | +10.0 pts (p=0.110) |
| **26B Entity-Resolved + Date-Only Graph-Facts** | Same 26B stores + `when`-only `graph_facts` ON (0/100 fired) | 1,564 / 2,008 (**77.9%**) | **55.0% (55)** | **+17.0 pts (p=0.0023)** | +10.0 pts (p=0.110) |
| **26B Entity-Resolved + First-Person Graph-Facts** | Same 26B stores + `first_person_subject` ON + `when`-only `graph_facts` (21/100 fired) | 1,564 / 2,008 (**77.9%**) | **53.0% (53)** | +15.0 pts | +8.0 pts (-2.0 vs. No Graph-Facts) |

![LongMemEval-Oracle seven-arm accuracy and typed-link decoupling](figures/fig1_lme_arms_and_density.svg)
*Figure 1: (a) Overall QA accuracy across all seven LongMemEval-Oracle (n=100) arms with 95% Wilson confidence intervals; (b) `HAS_OBJECT` typed-link density collapses from 25.0% to 3.0% at 8B Entity-Resolved while QA accuracy rises monotonically from 47% to 55%. Generated deterministically from `learnings/results/lme_oracle_100_summary.json` via `scripts/generate_paper_figures.py`.*

#### Per-Category LongMemEval-Oracle Breakdown (n=100)

| Question Type (n) | Flat-RAG | Full-History (Raw) | Default 8B | 8B Entity-Resolved | 26B Entity-Resolved (No Graph-Facts) | 26B + First-Person Graph-Facts |
|---|---:|---:|---:|---:|---:|---:|
| `temporal-reasoning` (24) | 25.0% (6) | 29.2% (7) | 16.7% (4) | 33.3% (8) | 37.5% (9) | **41.7% (10)** |
| `multi-session` (24) | 20.8% (5) | 12.5% (3) | 41.7% (10) | 29.2% (7) | **45.8% (11)** | 41.7% (10) |
| `knowledge-update` (16) | 37.5% (6) | 50.0% (8) | 50.0% (8) | **68.8% (11)** | 62.5% (10) | 62.5% (10) |
| `single-session-user` (14) | 57.1% (8) | **92.9% (13)** | 85.7% (12) | 78.6% (11) | 78.6% (11) | 64.3% (9) |
| `single-session-assistant` (12) | **100.0% (12)** | **100.0% (12)** | 91.7% (11) | 91.7% (11) | 91.7% (11) | 91.7% (11) |
| `single-session-preference` (10) | 10.0% (1) | 20.0% (2) | 20.0% (2) | **30.0% (3)** | **30.0% (3)** | **30.0% (3)** |

**Three Crisp Findings from the Seven-Arm Evaluation:**
1. **Context-Aware Capture Significantly Beats Flat-RAG (+17.0 pts, p=0.0023) and Directionally Beats True Full-History (+10.0 pts, p=0.110):** Note that the +17.0 pt margin over Flat-RAG rests partly on a weak baseline (Flat-RAG scores 57.1% on `single-session-user` where Full-History reaches 92.9%, missing facts inside a single short session), making **Full-History (45.0%) the more demanding comparison**. Run records confirm all 2,105 turns were included in `full_history_raw` with zero truncation in Ollama's 32k context window; while Full-History excels on short single-session questions (`single-session-assistant` 100.0%, `single-session-user` 92.9%), it collapses on long multi-session haystacks (`multi-session` 12.5%, `temporal-reasoning` 29.2%). Passing concise, context-aware 26B Observations alongside retrieved turns lifts accuracy to 55.0% (23 gained / 6 lost vs. Flat-RAG, p=0.0023; 21 gained / 11 lost vs. Full-History, p=0.110, led by `multi-session` +33.3 pts). The intermediate steps (Flat-RAG 38% → Default 8B 47% [which also switches `main` → `principled` profile], p=0.122; Default 8B 47% → 8B Entity-Resolved 51%, p=0.503; 8B Entity-Resolved 51% → 26B Entity-Resolved 55%, p=0.481) are directional rather than individually significant, and the 26B-with-legacy-capture cell is not run.

#### Post-Hoc Exploratory Analysis: Accuracy by Haystack Length (26B Capture vs. True Full-History)
Splitting the 100 questions *post hoc* into equal tertiles by estimated haystack length (`chars // 4`) reveals where structured memory actually pays off:

| Haystack Length Tertile (est. tokens) | 26B Capture (`gf_no_graph_facts`) | True Full-History (`full_history_raw`) | 26B Gained / Lost | Two-Sided Sign Test |
|---|---:|---:|---:|---:|
| **Shortest third** (480–4.7k, n=33) | 69.7% (23/33) | **78.8% (26/33)** | 3 / 6 | p=0.508 |
| **Middle third** (4.7k–7.0k, n=34) | 35.3% (12/34) | 32.4% (11/34) | 5 / 4 | p=1.000 |
| **Longest third** (7.1k–21.8k, n=33) | **60.6% (20/33)** | 24.2% (8/33) | **13 / 1** | **p=0.0018** |

![Exploratory haystack-length tertile crossover](figures/fig2_lme_length_tertiles.svg)
*Figure 2: Post-hoc exploratory split of the 100 LongMemEval-Oracle questions by estimated haystack length (`chars // 4`). True Full-History leads on short histories (<4.7k tokens), whereas 26B structured capture dominates once histories exceed ~7k tokens (60.6% vs. 24.2%, +13 / -1, exact McNemar p=0.0018).*

*(Exploratory / post hoc: the length split was chosen after inspecting the overall results.)* Reading everything ties or wins when the conversation is short (<4.7k tokens), whereas context-aware capture dominates once histories exceed ~7k tokens (+36.4 pts, 13–1). Because LongMemEval-Oracle haystacks are relatively short (median ~6k tokens), a pre-registered follow-up on **LongMemEval-S** (~115k-token histories) with length tertiles declared before execution is the natural next confirmation test.
2. **Typed-Link Density Does NOT Track Accuracy:** Across our three capture arms, `HAS_OBJECT` density moved **25.0% → 3.0% → 77.9%** while accuracy rose monotonically **47.0% → 51.0% → 55.0%**. Notably, `temporal-reasoning` doubled (4 → 8) at `8B Entity-Resolved` where typed links were nearly absent (3.0%), and `26B Entity-Resolved`'s `multi-session` score (11) mostly recovered from `8B Entity-Resolved`'s drop (7) relative to Default 8B (10; net +1). Qualitative inspection of the five temporal questions gained by `8B Entity-Resolved` over Default 8B (5 gained, 1 lost) suggests why: `8B Entity-Resolved` extracted 27% more Observations (1,804 vs. 1,420) and its 3-turn coreference window resolved dangling fragments (`"get"`, `"check out"`, `"event"`) into concrete, searchable Observation text (`"The Marvelous Mrs. Maisel"`, `"NitroFuel's premium fuel additive"`, `"attended the annual Holiday Market"`). This suggests **context-aware Observation text — rather than typed-link density — as a likely driver** of the held-out accuracy gains.
3. **Graph-Facts Answering Did Not Add Net Accuracy:** With `first_person_subject` OFF, `when`-only `graph_facts` fired 0/100 times on LongMemEval's first-person (`"I"`/`"my"`) questions (100/100 identical to No Graph-Facts). Wiring `first_person_subject` (PR #550) raised `when`-only `graph_facts` firing to 21/100 and lifted `temporal-reasoning` +1 (9 → 10), yet overall accuracy fell **-2.0 pts** (55.0% → 53.0%, 4 gained / 6 lost). A follow-up ablation suppressing single-user supernode `graph_vote` while keeping `when`-only `graph_facts` (`gf_fp_when_scoped`) recovered `single-session-user` +1 (9 → 10) but dropped `temporal-reasoning` -2 (10 → 8), falling to **50.0%** (-5.0 pts vs. No Graph-Facts, p=0.302) and was discarded per Principle 1. Wherever `graph_facts` fired, its net effect was inside noise (LoCoMo) or negative (LongMemEval); our evidence supports **"fix capture first,"** not net overall gain from `graph_facts` alone.

### 5.3 Pre-Registered Confirmatory Test on LongMemEval-S (n=30, ~108k Tokens)

To test whether the exploratory Oracle length-tertile crossover (+36.4 pts, 13–1 on >7k tokens) generalizes to full ~40-session distractor haystacks, we pre-registered a stratified 30-question LongMemEval-S evaluation (`learnings/preregistrations/2026-12-02-longmemeval-s.md`, seed 20261202, 14,688 total turns, ~490 turns/question, locked in git prior to running any arm) using `scripts/eval_longmemeval_s.py` and the exact same `llama3.1:8b` reader and `gemma4:26b` judge (`learnings/results/lme_s_30_summary.json`):

| Arm | Context / Capture | `HAS_OBJECT -> Concept` | Overall (n=30) | Mean Query Latency | vs. Full-History | vs. Flat-RAG |
|---|---|---:|---:|---:|---:|---:|
| **Flat-RAG (`flat_rag`)** | `main` profile (vector + FTS + window CE; Observations & graph OFF) | — | **36.7% (11/30)** | ~4 s | -13.3 pts (p=0.455) | reference |
| **Full-History Raw (`full_history_raw`)** | All ~490 turns, both roles, zero `?` filtered (`num_ctx=131072`, 101k–110k prompt tok, 0 errors) | — | **50.0% (15/30)** | **931.6 s** | reference | +13.3 pts (p=0.455) |
| **26B Entity-Resolved (`gf_26b`)** | `gemma4:26b` 3-turn entity-resolved + Evergreen Taxonomy (`graph_facts` OFF) | 6,965 / 9,584 (**72.7%**) | **36.7% (11/30)** | ~5 s | **-13.3 pts (+3/-7, p=0.344)** | **0.0 pts (+5/-5, p=1.000)** |

**All three pre-registered hypotheses (H1–H3) were falsified:** `gf_26b` trailed `full_history_raw` overall (`36.7%` vs. `50.0%`, +3 / -7, p=0.344), tied `flat_rag` (`36.7%` vs. `36.7%`, +5 / -5, p=1.000), and trailed or tied `full_history_raw` across all three pre-declared length tertiles (`3/10 vs. 4/10`, `4/10 vs. 7/10`, `4/10 vs. 4/10`). Per-category, `full_history_raw` led on `knowledge-update` (4/5 vs. 3/5), `single-session-user` (4/5 vs. 3/5), and `single-session-assistant` (3/4 vs. 2/4), while `gf_26b` fell to **0/6 on `multi-session`** (compared to 45.8% on LongMemEval-Oracle).

**Boundary Diagnosis (91.7% Evidence Recall vs. 8B Reader Bottleneck on 20k–39k-Char Bundles):** Post-hoc forensic auditing of the 30 LongMemEval-S `gf_26b` stores overturned the naive assumption that retrieval missed the needle:
1. **Retrieval recall was already 91.7%:** Exact evidence-turn recall across all 28 answerable LongMemEval-S questions was **44/48 turns (91.7%)**, with **24/28 questions having 100% of their evidence turns already inside the `gf_26b` bundle** (and zero Ollama truncation at `n_ctx=32768`). Adding an entity-anchored SPARQL recall lever (`thalamus.entity_anchored_recall`) raised recall to **45/48 (93.8%; 28/28 any-evidence)**, yet `llama3.1:8b` scored `10/30` (`-1`, discarded per Principle 1) because the 8B reader repeatedly over-abstained (`7/19` misses, even while quoting `"sports store downtown"` verbatim on `f8c5f88b`) or failed multi-session arithmetic (`1% of $75 = $0.50` on `9aaed6a3`).
2. **26B Reader Ceiling on the Exact Same Bundles (`66.7%`, +30.0 pts, p=0.0117):** Swapping *only* the reader from `llama3.1:8b` to `gemma4:26b` on the exact same 30 `gf_26b` bundles (zero re-capture or retrieval changes) jumped accuracy from **36.7% (11/30)** to **66.7% (20/30)** (+10/-1, exact McNemar p=0.0117; `single-session-user` 5/5 = 100%, `single-session-assistant` 4/4 = 100%, `knowledge-update` 4/5, `temporal-reasoning` 4/6, `multi-session` 3/6).
3. **Reader-Capacity × Compression Interaction (`trim_assistant_turns`, +6.7 to +10.0 pts on 8B vs. -6.7 pts on 26B):** Inspecting the 20k–39k-char `gf_26b` prompts revealed that verbose 8-bullet Assistant advice turns inside `[conversation]` were drowning out concise User facts for `llama3.1:8b`. Trimming non-assistant-question Assistant turns to 240 chars (`[retrieval] trim_assistant_turns`, default OFF, PR #565) lifted `llama3.1:8b` from **36.7% (11/30) → 43.3% (13/30)** (+4/-2, zero category regressions), and dropping them completely (`0` chars) lifted 8B to **46.7% (14/30)** (+10.0 pts, +5/-2, fixing `f8c5f88b` and matching 128k Full-History within one question at ~180× lower latency), whereas cutting User turns from 18 to 8 crossed the recall floor and dropped 8B back to **40.0% (12/30)**. Crucially, applying the same `0`-char Assistant drop to `gemma4:26b` *lowered* accuracy from **66.7% (20/30) → 60.0% (18/30)** (+0/-2) — demonstrating that aggressive filler stripping helps small 8B readers while stronger 26B readers are immune to the filler and benefit from keeping full conversational context.

---

## 6. Related Work

- **Conversational Agent Memory Systems:** Mem0 (Chhikara et al., 2025), Zep/Graphiti (Rasmussen et al., 2025), A-Mem (Xu et al., 2025), LightRAG (Guo et al., 2024), and HippoRAG 2 (Gutiérrez et al., 2025) evaluate on LoCoMo and LongMemEval, typically using frontier cloud readers and more lenient LLM-judge prompts. Our published-judge calibration (69.8% vs. 53.6% strict on identical answers) quantifies a +16.2 pt judge gap and motivates paired, same-reader ablations.
- **Enterprise Knowledge Graphs for LLM QA:** Sequeda, Allemang, and Jacob (2024) demonstrated that grounding GPT-4 over an enterprise KG + semantic layer triples accuracy over direct SQL (16% → 54%). GraphRAG-Bench (Xiang et al., 2025) similarly isolates graph construction fidelity, retrieval, and reasoning across 16 domains. Our post-mortem extends this finding to streaming personal agent memory, showing that structured capture pays off strongly over stripped Flat-RAG (+17.0 pts, p=0.0023) and directionally over Full-History (+10.0 pts overall; +36.4 pts on the longest haystack tertile) once extraction produces clean, context-aware Observations.

---

## 7. Limitations & Remaining Work

1. **Capture Compute Cost & Distillation:** 26B entity-resolved capture takes ~2.8s/turn (~3.5× slower than 8B; ~27 min per ~500-turn LongMemEval-S question). Under this entity-resolved prompt, `llama3.1:8b` failed to preserve typed `HAS_OBJECT` linking (3.0% vs. 77.9%), motivating supervised distillation of the 26B extractor (`scripts/distill_capture_26b_to_8b.py`, strict 80/20 held-out split exported) and running the missing 26B-with-legacy-capture cell.
2. **Baseline Vintage, Profile Parity & Sample Size:** LoCoMo's ~6% → 76.3% (12.7×) compares against legacy pre-B5xx stores (whereas current `_DEFAULT_CONFIG` 8B capture links 25.0% on LongMemEval). On LongMemEval-Oracle, `flat_rag` ran under `CAMPY_PROFILE=main` (vs. `principled` for structured arms), so the +9.0 pt step to Default 8B also includes that profile switch. While the Oracle gain over Flat-RAG (+17.0 pts, p=0.0023) is significant at n=100, the LongMemEval-S confirmatory run (n=30) demonstrates that even with **91.7% evidence-turn recall**, an 8B reader struggles to extract answers from 20k–39k-char bundles without reader-matched compression (`36.7% → 46.7%`) or reader escalation (`66.7%`).

---

## 8. Conclusion

Knowledge graphs do not fail in LLM agent memory because graphs or SPARQL are unsuited to conversation — they fail when evaluated on top of noisy, isolated small-LLM extraction. Fixing capture first cuts blind triple error from 35–53% to 4.0%, lifts typed object linking to 76.3% on LoCoMo and 77.9% on LongMemEval-Oracle, raises pure-SPARQL reach 2.65×, ties our strongest text-escalation baseline on LoCoMo (61.4% vs. 61.1%) while lifting Multi-Hop, Temporal, and Cat-5 abstention, significantly beats stripped Flat-RAG (**+17.0 pts**, 55.0% vs. 38.0%, p=0.0023), and directionally beats true unfiltered **Full-History** reading (**+10.0 pts**, 55.0% vs. 45.0%, p=0.110) on dense LongMemEval-Oracle histories with the exact same 8B reader. At the same time, two negative results sharpen the exact engineering boundary: (1) typed-link density did not track accuracy across Oracle capture arms (25% → 3% → 78% links vs. 47% → 51% → 55% accuracy) and symbolic `graph_facts` answering dipped accuracy (-2.0 to -5.0 pts); and (2) our pre-registered **LongMemEval-S** test (n=30, ~108k tokens, ~38 distractor sessions) falsified the length-only extrapolation on an 8B reader (`gf_26b` 36.7% vs. zero-truncation 128k Full-History 50.0% at ~932 s/query, p=0.344), while forensic auditing showed `gf_26b` already had **91.7% evidence-turn recall** and reached **66.7%** (+30.0 pts, p=0.0117) with a 26B reader on the exact same bundles (and **43.3%** on the 8B reader once verbose Assistant turns were trimmed). **Fix context-aware capture first to get 91.7% recall at 180× lower latency — then pair clean bundles with reader-appropriate compression or escalation so the reader actually uses the evidence already in its prompt.**

---

## References

- Chhikara, P., Khant, D., Aryan, S., Singh, T., & Yadav, D. (2025). *Mem0: Building Production-Ready AI Agents with Scalable Long-Term Memory.* arXiv:2504.19413.
- Guo, Z., Xia, L., Yu, Y., Ao, T., & Huang, C. (2024). *LightRAG: Simple and Fast Retrieval-Augmented Generation.* arXiv:2410.05779.
- Gutiérrez, B. J., Shu, Y., Qi, W., Zhou, S., & Su, Y. (2025). *From RAG to Memory: Non-Parametric Continual Learning for Large Language Models (HippoRAG 2).* arXiv:2502.14802.
- Maharana, A., Lee, D.-H., Tulyakov, S., Bansal, M., Barbieri, F., & Fang, Y. (2024). *Evaluating Very Long-Term Conversational Memory of LLM Agents (LoCoMo).* ACL 2024.
- Rasmussen, P., Paliychuk, P., Beauvais, T., Ryan, J., & Chalef, D. (2025). *Zep: A Temporal Knowledge Graph Architecture for Agent Memory (Graphiti).* arXiv:2501.13956.
- Sequeda, J., Allemang, D., & Jacob, B. (2024). *A Benchmark to Understand the Role of Knowledge Graphs on Large Language Model's Accuracy for Question Answering on Enterprise SQL Databases.* GRADES-NDA / data.world.
- Wu, D., Wang, H., Yu, W., Zhang, Y., Chang, K.-W., & Yu, D. (2025). *LongMemEval: Benchmarking Chat Assistants on Long-Term Interactive Memory.* ICLR 2025.
- Xiang, Z., et al. (2025). *GraphRAG-Bench: Evaluating Graph-Based Retrieval-Augmented Generation.* arXiv 2025.
- Xu, W., Liang, Z., Mei, K., Gao, H., Tan, J., & Zhang, Y. (2025). *A-Mem: Agentic Memory for LLM Agents.* arXiv:2502.12110.

---

## Appendix A: Internal Run-ID & Artifact Mapping

| Descriptive Arm Name (Main Text) | Internal Run / Task ID | Source Record |
|---|---|---|
| Legacy 8B Capture (pre-B5xx LoCoMo) | `s4p`, `rcon`, `B578` | `learnings/e2e-status.md` |
| Text-Escalation Baseline | `b18on` / `b18c5on` (`ND-18b`, `job 1019`) | `learnings/e2e-status.md` |
| 26B Entity-Resolved Capture Only | `pv2on` (`task-322`) | `learnings/lessons-learned.md` |
| + Taxonomy + All-Shape Graph Facts | `pv2tgf` (`task-588`) | `learnings/lessons-learned.md` |
| + Taxonomy + Date-Only Graph Facts | `pv2twhen` / `pv2twhenc5` (`task-683`) | `learnings/lessons-learned.md` |
| + Action Roles & Broad AltLabels (Killed) | `pv2taw` (`task-948`, PR #533 archived) | `learnings/attempted/pr-533-deterministic-action-roles.md` |
| LongMemEval Invalid Early Control (Superseded) | `ctrl` (`task-1052`, omitted `object_roles`) | `learnings/lessons-learned.md` |
| LongMemEval 6-Arm Factorial (`flat_rag`, `ctrl_v2`, `er_8b`, `gf_no_graph_facts`, `gf`, `gf_fp_when`) | `scripts/eval_longmemeval_oracle.py`, PR #549/#550 | `learnings/results/lme_oracle_100_summary.json` |
