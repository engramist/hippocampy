# HippoCampy Technical Report: Local-First Knowledge Graph Memory vs. Flat-RAG and Raw Full-Context Frontier Models

**Status:** Living Technical Report (v2.4, 2026-12-20 — **Pre-Registered `n=400` 4-Arm LongMemEval-S Complete** on frozen commit `d914544f` + **Brain-Region Architectural Ablation (`#613`) & `#611` Pass-2 Gate** on stratified `n=60` + **Provenance, Freshness & External Mem0 Baseline (`campy-benchmarks` PR #48, 43 probes, local `llama3.1:8b`)**; see [../preregistrations/2026-12-11-lme-s-400-four-arm.md](../preregistrations/2026-12-11-lme-s-400-four-arm.md), [../results/lme_s_400_summary.json](../results/lme_s_400_summary.json), [../results/brain_region_ablation_summary.json](../results/brain_region_ablation_summary.json), and [../results/provenance_recall_campy_vs_mem0.json](../results/provenance_recall_campy_vs_mem0.json). **Corrected 2027-01-01 (`B588`):** statements brought into line with the code and the pre-registration, and the `+8.25 pts` credited to HippoCampy's own capture stage with its limits stated (§2.0); no measured number changed. **Legacy Commit-Era Disclosure:** Sections 2.1–5's earlier LongMemEval-S `n=30`/`n=70` and Oracle `26B`-captured runs were runtime-invariant across `7f704259..bbcf01e0` (`0` bytes `campy/` diff); PRs #591–#592 audited `n=70` misses so `n=70` is no longer held-out for current `main`, whereas the new `n=400` split has `0` overlap with either `n=30` or `n=70`.)  
**Audience:** Engineers, agent builders, and researchers evaluating persistent memory layers for local and frontier LLMs (practitioner technical report / arXiv whitepaper)  
**Companion Papers:**  
- Paper 1 ([paper1-kg-memory-postmortem.md](paper1-kg-memory-postmortem.md)): *Why Knowledge Graphs Fail in LLM Agent Memory* (capture-quality post-mortem & pre-registered 8B LongMemEval-S study)  
- Paper 2 ([paper2-agent-architectural-drift.md](paper2-agent-architectural-drift.md)): *Architectural Drift in Coding Agents* (`GraphDriftBench`, 581 evaluated turns)  
- North Star ([../benchmark-north-star.md](../benchmark-north-star.md)): Live 4-Goal scoreboard

---

## Executive Summary

Most agent memory evaluations ask only one question: *"What score does this system get with a frontier API?"* Builders choosing a memory layer actually need answers to **four** practical questions:

1. **Goal 1 — Does graph memory beat Flat-RAG, even at equal capture compute?**
   - **Primary pre-registered strictly unseen result (`n=400` never-touched 108k-token LongMemEval-S conversations, `0` overlap with `n=30` or `n=70`, frozen `d914544f`, on-device `gemma4:e4b` capture, local `gemma4:26b` reader with identical PR #591 retry in all 4 arms, orthogonal `claude-sonnet` judge, \$0 API cost — §2.0):**
     - **Arm A (Message-Only Flat-RAG):** `258/400` (**`64.50%`**)
     - **Arm B (Equal-Compute Flat-RAG — `e4b` Observations, graph OFF, advice OFF):** `291/400` (**`72.75%`**) → **`+8.25 pts`** (`+48/-15`, `p = 3.8×10⁻⁵`, **H4a — 75% of the total lift comes from HippoCampy's own fact-capture stage**)
     - **Arm C (Equal-Compute Flat + `advice_routing` ON, graph OFF):** `297/400` (**`74.25%`**) → **`+1.50 pts`** (`+7/-1`, `p = 0.0703`, **H4b directional**, lifting `preference` `12.5% → 50.0%`)
     - **Arm D (Full HippoCampy `main` — graph ON + `advice_routing` ON):** **`302/400` (`75.50%`)**
       - **H3 (Full Campy vs. Message-Only Flat, D vs. A):** **`+11.00 pts`** (`+57/-13`, **`p < 10⁻⁶`** — **overwhelmingly confirmed**)
       - **H2 (Full Campy vs. Equal-Compute Flat, D vs. B):** **`+2.75 pts`** (`+18/-7`, **`p = 0.0433`** — **directional: below `0.05`, but short of the pre-registered `p < 0.005` pass line**)
       - **H1 (Pure Graph Retrieval alone, D vs. C):** **`+1.25 pts`** (`+12/-7`, **`p = 0.3593`** — **NOT statistically significant at ~108k tokens**; excluding empty replies in discordant pairs: `+10/-6`, ~1.0 pt). Graph traversal helped `knowledge-update` (`87.1% → 90.3%`), `preference` (`50.0% → 62.5%`), and abstention (`78.6% → 85.7%`), while tying on `multi-session` (`59.3%`) and `temporal-reasoning` (`68.1%`).
   - **Earlier `n=70` held-out split (`bbcf01e0`, `26B` capture, local `26B` reader — §2.1):** HippoCampy reached **`84.3%` (`59/70`)** vs. `72.9%` (`51/70`) Message-Only Flat-RAG (`+11.4 pts`, `p = 0.0574`) and `75.7%` (`53/70`) Equal-Compute Flat-RAG (`+8.6 pts`, `p = 0.0703`; orthogonal `claude-sonnet` judge: `78.6%` vs `70.0%`, `κ = 0.881`). The pre-registered `n=400` run supersedes `n=70` as the primary Goal 1 estimate and shows that on ~108k histories with `e4b` capture, **HippoCampy's fact-capture stage (`+8.25 pts`) is the dominant driver** while pure graph traversal (`+1.25 pts`) is modest at 108k scale.
   - **In-sample diagnostic split (`n=30`, used to diagnose PRs #580–#583):** On `gemma4:26b`, Campy scores **`90.0%` (`27/30`)** vs. **`60.0%` (`18/30`)** for Flat-RAG (`+30.0 pts`, `+10/-1`, `p = 0.0117`). On `claude-opus-4-8`, Campy reaches **`90.0%` (`27/30`)** vs. **`66.7%` (`20/30`)** for Flat-RAG (`+23.3 pts`, `+7/-0`, `p = 0.0156`). Pooling the 30 diagnostic + 70 held-out conversations (exploratory `n=100`, runtime-invariant `campy/` code) yields **`86.0%` vs. `69.0%`** (`+17.0 pts`, `+21/-4`, `p = 0.00091`).
   - **LongMemEval-Oracle (`n=100`, identical `llama3.1:8b` reader):** Campy beats Flat-RAG **`55.0%` vs. `38.0%`** (`+17.0 pts`, `p = 0.0023`).
2. **Goal 2 — Can a local model + Campy rival a Frontier model alone?** On strictly held-out LongMemEval-S (`n=70`), local `gemma4:26b` + Campy reaches **`84.3%`** (`78.6%` under orthogonal `claude-sonnet`) at **\$0 API cost** (see §3.1 for the exploratory 10-question in-sample comparison against raw 108k Opus). Across 4 benchmarks (`n = 989` unique questions), deterministic abstention-triggered escalation (`llama3.1:8b → gemma4:26b`, zero extra checker model) recovers **`26B`-level accuracy at a fraction of the `26B` calls** (`18.8%–43.3%` escalation rate; `+84/-1` because abstention-only rewrites rarely lose by design): **LoCoMo `64.0%`** (strict local judge), **Oracle `63.0%`**, **LongMemEval-S `flat_rag` `60.0%`**, and **DMR `82.0%`**.
3. **Goal 3 — What happens when you pair Campy with a Frontier model (and where is the crossover boundary)?** On short, distractor-free **LongMemEval-Oracle (`n=100`, ~6k tokens/q)**, **Raw Full-History `claude-opus-4-8` reaches `91.0%` (`91/100`, orthogonal `claude-sonnet` judge)** vs. **Campy + Opus `83.0%` (`83/100`)** — proving an important boundary: when the entire history already fits in ~6k tokens with zero distractors, a frontier model reading raw text beats retrieval (`multi-session 22/24 vs 13/24`), though Campy still wins `single-session-preference` (`9/10 vs 7/10`) and `single-session-user` (`14/14 vs 13/14`). Once histories scale to **~108k–1.21M tokens**, brute-force reading hits quota/context walls: on diagnostic LongMemEval-S (`n=30`), Campy + Opus reaches **`90.0%` (`27/30`, `+7/-0`, `p = 0.0156` vs Flat-RAG Opus)** while cutting input tokens by **~27×** (~4k vs. ~108k tokens/query; est. ~\$1.62 → ~\$0.06/q at Anthropic's \$15/M input token rate as of 2026-12-08). In an **initial 10×-scale pilot** on **LongMemEval-M (`~1.21M` tokens / `~475` sessions per question, stratified `n=12`, `6e83ccb9`, orthogonal `claude-sonnet` judge, captured by 9.6 GB `gemma4:e4b`)**, Campy showed zero regressions across all 3 tested model families (`+8/-0` pooled, though underpowered at `n=12` individually): local `gemma4:26b` `41.7% → 75.0%` (`+4/-0`, `p=0.125`; 1 Flat-RAG miss was an empty thinking-cap reply), `claude-opus-4-8` `50.0% → 75.0%` (`+3/-0`, `p=0.250`), and OpenAI `gpt-6-luna` `50.0% → 58.3%` (`+1/-0`, `p=1.000`). **Stage 0 Raw 1M-Context Frontier Baseline (same `n=12` pilot, `claude-opus-4-8` via Claude Code CLI with most recent ~946k input tokens, orthogonal `claude-sonnet` judge):** Raw ~950k Opus scored **`16.7%` (`2/12`)** (`1/6` when all gold evidence fit in the 950k window, `1/6` when truncated; ~$9.46/q API equiv., 2 questions per 5h subscription window) vs. Campy **`75.0%` (`9/12`, `+7/-0`, `p = 0.0156`)** — triggering the pre-registered §4a decision rule (`|net| = 7 ≥ 4`) locking the upcoming main LongMemEval-M study at **`n = 60`** (`learnings/preregistrations/PREREG-lme-m-120.md`).
4. **Goal 4 — Can a mobile/edge-class small LLM (~4B–8B) + Campy function like a Frontier model on memory?** Under asymmetric offline `26B` capture + on-device small reader (`gemma4:e4b`, 9.6 GB; `qwen3:8b`, 5.2 GB), Campy lifts accuracy **`+10.0` to `+23.3 pts`** over Flat-RAG on every tested split: `gemma4:e4b` reaches **`68.6%` (`48/70`)** vs. `58.6%` (`41/70`) on strictly held-out LongMemEval-S (`+10.0 pts`, `p = 0.143`; pooled `n=100`: `72.0%` vs. `58.0%`, `p = 0.0066`) and **`72.0%` (`72/100`)** on Oracle (`+18.0 pts` vs. Flat-RAG, `p = 0.00091`; `+9.0 pts` vs. Raw 32k, `p = 0.078`), while `qwen3:8b` reaches **`77.0%`** on Oracle (`+12.0 pts` vs. Flat-RAG, `p = 0.0227`; statistically tied with Raw 32k `75.0%`, `p = 0.839`) and **`66.7%`** on 108k LongMemEval-S where raw `qwen3:8b` overflows its 40k context window.

### The 2×2 Summary Grid (LongMemEval-S, ~108k Tokens / ~490 Turns per Question)

Because the initial `n=30` set was used to diagnose PRs #580–#583, we report **both** the strictly held-out `n=70` (`0` overlap) and the diagnostic `n=30` side by side:

| Row | Configuration | Reader | Strictly Held-Out `n=70` | Diagnostic `n=30` (In-Sample) | `multi-session` (`n=30` / `n=70`) | Prompt Tokens / Query | Est. API Cost / Query |
|---|---|---|---:|---:|---:|---:|---:|
| **1** | **Frontier alone** (raw 108k full history, no Campy) | `claude-opus-4-8` | — | `70.0%` (`7/10`\*; quota wall at `10/30` attempted) | `3/4`\* / — | ~108,000 | ~\$1.62 |
| **2a** | **Message-Only Flat-RAG** (no KG, 0 LLM capture) | Local `26B` / `Opus` | `72.9%` (`51/70`) / — | `60.0%` (`18/30`) / `66.7%` (`20/30`; `5/10`\*) | `2/6` / `8/14` | ~4,000 | \$0.00 / ~\$0.06 |
| **2b** | **Equal-Compute Flat-RAG** (`26B` Obs, NO Graph/SPARQL) | Local `gemma4:26b` | `75.7%` (`53/70`) | — | — / `8/14` | ~4,000 | \$0.00 |
| **3** | **Campy + Local 26B** (`main`, PRs #576–#583) | Local `gemma4:26b` | **`84.3%` (`59/70`, `+8.6` vs Eq-Flat, `p=0.0703`)** | **`90.0%` (`27/30`, `p=0.0117`; `8/10`\*)** | `4/6`† / **`10/14`** | ~4,000 | **\$0.00** |
| **4** | **Campy + Frontier** (`main`, PRs #576–#583) | `claude-opus-4-8` | — | **`90.0%` (`27/30`, `+7/-0`, `p=0.0156` vs Flat Opus)** | **`6/6`** / — | ~4,000 | ~\$0.06 |

*\*Row 1 operational finding (separating attempted vs. correct): sending raw 108k-token full histories (~1.1M input tokens) exhausted the Claude CLI 5-hour session quota after **10 questions attempted** (`6` `temporal-reasoning` + `4` `multi-session`). Of those 10 attempted questions, raw Opus answered **`7/10` (`70.0%`)** correctly (`4/6` `temporal-reasoning`, `3/4` `multi-session`). On those exact 10 questions, **Campy + Local 26B scored `8/10` (\$0)**, surpassing raw Opus 108k (`7/10`) and Flat-RAG + Opus (`5/10`).*  
*†Row 3 diagnostic `n=30` breakdown (`7f704259`): `knowledge-update 5/5`, `single-session-user 5/5`, `single-session-assistant 4/4`, `single-session-preference 4/4`, `temporal-reasoning 5/6`, `multi-session 4/6` (1 miss was `edced276` hitting `gemma4:26b`'s 8,192 thinking-token cap).*

---

## 1. System Architecture (What Is Actually Running)

HippoCampy is a local-first, embedded knowledge graph memory engine backed by **Oxigraph** (`pyoxigraph`, RDF-star/SPARQL 1.1) as the single source of truth, with `sqlite-vec` / FTS5 strictly as a non-authoritative retrieval index.

### Mechanisms Shipped on `main` (PRs #570–#583; default ON except item 1, which item 5 depends on)
1. **Entity-Resolved Capture & Evergreen SKOS Taxonomy (default OFF; enabled explicitly for the benchmark runs):** Extracts source-grounded `Observation` nodes (`HAS_SUBJECT`, `HAS_OBJECT`, `EVIDENCED_BY`, `DEPRECATED_BY`, `INSTANCE_OF/BROADER*`) with exact turn provenance.
2. **Subject-Anchored SPARQL Retrieval (`first_person_subject = True`, `graph_vote = True`):** Resolves first-person queries (`"I"`/`"my"`) to the graph's closed-set `User` Concept and runs registered SPARQL `NamedQuery` `thalamus.graph_vote_turns` — returning `EVIDENCED_BY` turns of live (`FILTER NOT EXISTS { ?o campy:DEPRECATED_BY ?_newer }`) Observations matching the asked kind (`INSTANCE_OF/BROADER*`) or named entities (`OBSERVATION_ABOUT`).
3. **Read-Only Vector → RDF Concept Resolution (`vector_concept_resolution = True`, PR #581):** Strips `[Question date: ...]` without regex and resolves semantically similar Concepts from Oxigraph's `QuestionLexicon` (`cosine ≥ 0.35`, top-3 fallback; `≥ 0.50`, top-2 augment) to bridge vocabulary gaps (e.g., `"religious activity"` → `'Episcopal Church'`) with zero graph mutation.
4. **Topic-Scoped Preference SPARQL & Structural Advice Routing (`preference_graph_vote = True`, `advice_routing = True`, PRs #574, #580, #583):** On open-ended recommendation/advice queries, runs `thalamus.subject_preference_turns` (ranking topic-linked `prefers` observations first) and routes non-empty bundles away from strict factual-abstention mode (`0` false positives across 130 LME-S + Oracle questions).
5. **Deterministic Pre-Capture Filler Filter (`pre_capture_filter = True`, PR #571):** Skips bare acknowledgments and generic impersonal task/lookup prompts in `< 0.01 ms/turn` before invoking the capture LLM (`8.9%` fewer capture calls on LongMemEval-S with `0/44` evidence turns lost; `1.4%` on Oracle with `0/167` lost; `1.6%` on LoCoMo with `0.42%` lost). It runs inside entity-resolved capture, so it has no effect until item 1 is switched on.
6. **Deterministic Abstention-Triggered Escalation (`escalate_on_abstention = True`, PR #573):** When a fast local primary reader (`llama3.1:8b`) returns an abstention / insufficient-context reply and `[answer] escalation_model` is configured (`gemma4:26b`), Campy unloads the primary model and re-answers the exact same prompt with the escalation model — requiring **zero external checker server**.

---

## 2. Goal 1: Proving Graph Memory Beats Flat-RAG (Including Equal-Compute & Orthogonal-Judge Controls)

A critical critique of KG-based agent memory is that gains over message-only Flat-RAG could come from (a) the offline LLM capture compute rather than the graph/SPARQL structure, (b) prompt-mode routing (`advice_routing`) or empty-answer retries, (c) in-sample tuning on a small split, or (d) same-family judge leniency. We directly test **all four** in our **pre-registered 4-arm evaluation on `n = 400` never-touched LongMemEval-S conversations** (§2.0), followed by the earlier `n = 70` `26B`-captured ablation (§2.1).

### 2.0 Pre-Registered 4-Arm Evaluation on `n = 400` Never-Touched LongMemEval-S (`d914544f`, `e4b` Capture, `26b` Reader, Orthogonal `claude-sonnet` Judge)

Locked before execution in [../preregistrations/2026-12-11-lme-s-400-four-arm.md](../preregistrations/2026-12-11-lme-s-400-four-arm.md) (`ids_sha256: 39d30b37c6e8a05a00525ee40260ecdff6d48eac938792059a6c13484202dc95`, `0` overlap with `n=30` or `n=70`, `git diff d914544f..HEAD -- campy/` = **0 bytes**). Every arm used identical `gemma4:26b` answering with identical PR #591 empty-answer retry and was graded by orthogonal `claude-sonnet` (`--effort low`):

| Category | `n` | Arm A: Msg-Only Flat | Arm B: Eq-Compute Flat (`e4b` Obs) | Arm C: Eq-Flat + `advice_routing` | **Arm D: Full Campy `main`** |
|---|---:|---:|---:|---:|---:|
| `knowledge-update` | 62 | `51/62` (`82.3%`) | `54/62` (`87.1%`) | `54/62` (`87.1%`) | **`56/62` (`90.3%`)** |
| `multi-session` | 113 | `46/113` (`40.7%`) | **`67/113` (`59.3%`)** | **`67/113` (`59.3%`)** | **`67/113` (`59.3%`)** |
| `single-session-assistant` | 42 | `42/42` (`100.0%`) | `42/42` (`100.0%`) | `42/42` (`100.0%`) | `42/42` (`100.0%`) |
| `single-session-preference` | 16 | `4/16` (`25.0%`) | `2/16` (`12.5%`) | `8/16` (`50.0%`) | **`10/16` (`62.5%`)** |
| `single-session-user` | 54 | `46/54` (`85.2%`) | `49/54` (`90.7%`) | `49/54` (`90.7%`) | **`50/54` (`92.6%`)** |
| `temporal-reasoning` | 113 | `69/113` (`61.1%`) | **`77/113` (`68.1%`)** | **`77/113` (`68.1%`)** | **`77/113` (`68.1%`)** |
| *Abstention (`_abs`)* | *28* | *`24/28` (`85.7%`)* | *`22/28` (`78.6%`)* | *`22/28` (`78.6%`)* | ***`24/28` (`85.7%`)*** |
| *Non-abstention* | *372* | *`234/372` (`62.9%`)* | *`269/372` (`72.3%`)* | *`275/372` (`73.9%`)* | ***`278/372` (`74.7%`)*** |
| **Overall (`n = 400`)** | **400** | **`258/400` (`64.50%`)** | **`291/400` (`72.75%`)** | **`297/400` (`74.25%`)** | **`302/400` (`75.50%`)** |

**Pre-registered hypothesis tests (exact two-sided McNemar, committed in `learnings/results/lme_s_400_summary.json`):**
- **H3 (Full Campy D vs. Message-Only Flat A):** **`+11.00 pts`** (`+57 / -13`, `net = +44`, **`p < 10⁻⁶`**) — **Confirmed.**
- **H4a (HippoCampy's fact-capture stage, B vs. A):** **`+8.25 pts`** (`+48 / -15`, `net = +33`, **`p = 0.000038`**) — a diagnostic comparison, with no pass line set in advance. Three-quarters of the total `+11.0 pt` gain over Flat-RAG comes from HippoCampy's own capture stage, which turns raw chats into entity-resolved, dated `Observation` nodes. **Arm B is part of HippoCampy, not an outside baseline**: it searches HippoCampy's captured facts with the graph retrieval signals switched off.
  - *What this does not show.* (1) Which part of capture produces the gain: the run had no arm with plain, ungrounded extraction. On LongMemEval-Oracle (`n=100`, `llama3.1:8b` reader) the older capture scored `47%` and entity-resolved capture `51%` with the same `8B` capture model (`+4.0 pts`, `p = 0.503`), against `38%` for Flat-RAG. (2) That storing facts in a graph is what helps: graph retrieval is measured by H1. (3) Out-of-the-box behaviour: `entity_resolved_capture` and `evergreen_taxonomy` were switched on for this run and are off by default (§1 item 1).
- **H2 (Full Campy D vs. Equal-Compute Flat B):** **`+2.75 pts`** (`+18 / -7`, `net = +11`, **`p = 0.0433`**) — **Not confirmed: the pre-registered pass line was `p < 0.005`.** Positive, and below the conventional `0.05`.
- **H4b (`advice_routing` alone, C vs. B):** **`+1.50 pts`** (`+7 / -1`, `net = +6`, `p = 0.0703`) — Directional (lifts `single-session-preference` from `12.5% → 50.0%`).
- **H1 (Pure Graph Retrieval alone, D vs. C):** **`+1.25 pts`** (`+12 / -7`, `net = +5`, **`p = 0.3593`**) — **Not statistically significant at ~108k tokens** (pre-registered pass line: `p < 0.01` and `≥ +3.0 pts`). (Empty replies across all 400 questions: `1` in A, `4` in B, `4` in C, `2` in D; excluding empty replies in discordant D vs. C pairs leaves `+10 / -6`, ~1.0 pt.)

**Honest takeaway:** At ~108k tokens with on-device `e4b` capture, HippoCampy beats message-only retrieval by **`+11.0 pts`** (`p < 10⁻⁶`). Of that, **`+8.25 pts`** comes from its fact-capture stage (`p < 10⁻⁴`), and **`+2.75 pts`** from its routing and graph retrieval (`p = 0.043`, short of the pre-registered `p < 0.005`). Within that second part, **pure graph traversal over already-extracted observations (`D vs C`) is only `+1.25 pts` (`p = 0.359`)** — helping `knowledge-update` (`+3.2 pts`), `preference` (`+12.5 pts`), and abstention (`+7.1 pts`) while tying on `multi-session` (`59.3%`) and `temporal-reasoning` (`68.1%`).

#### 2.0a Brain-Region Architectural Ablation (`#613`) & Pass-2 Bridge Gate (`#611`, Stratified `n = 60`)
To test which specific biomimetic regional mechanisms earn their complexity (committed in [../results/brain_region_ablation_summary.json](../results/brain_region_ablation_summary.json), `SEED = 20261218`, `10`/category, same `e4b` stores + `26b` reader + orthogonal `claude-sonnet` judge):
- **What cleared statistical bars on `n=400`:** HippoCampy's capture stage (Temporal Lobe + Hippocampus, `+8.25 pts`, `p = 3.8×10⁻⁵`), with the Thalamus routing + graph stack adding `+2.75 pts` (`p = 0.043`, directional — short of the pre-registered `p < 0.005`).
- **Directional / inconclusive on `n=60`:** Disabling the Thalamus **Meaning Bridge (`vector_concept_resolution`, `no_vector_bridge`)** moved `n=60` accuracy from `78.33% → 75.00%` (`-3.33 pts`, `+2/-4`, `p = 0.6875`, not statistically significant; `multi-session` `6/10 → 3/10`).
- **What failed its gate (`#611` Pass-2 bridge expansion):** Appending 2-hop bridge turns directly into the shared ~4k-token pool (`CAMPY_PASS2_BRIDGE_EXPANSION=1`) scored **`46/60 (76.67%)`** vs. **`47/60 (78.33%)`** (`+2/-3`, `p = 1.000`): it lifted `temporal-reasoning` (`6/10 → 8/10`) but hurt `multi-session` (`6/10 → 4/10`) by crowding out Pass-1 turns. Kept **OFF** by default pending dedicated bonus-slot isolation.

#### 2.0b Provenance, Freshness & External Baseline: HippoCampy vs. Mem0 (`campy-benchmarks` PR #48, 43 Probes)
Standard QA benchmarks (LoCoMo, LongMemEval, DMR) do not test whether a memory layer remembers **which app/conversation** a fact came from (`#602`), **flags stale mutable facts** without false-alarming on settled history (`#603`), or **preserves human-certified facts** against contradicting automated capture (`#610`). We evaluated HippoCampy (`main` @ `7d2d78c2`, `CAMPY_FRESHNESS_HEDGE=1`, which is off by default) head-to-head against **Mem0** (`mem0ai`, local Qdrant) on the exact same 43-probe `provenance_recall` suite (`campy-benchmarks` PR #48 `670f23d`), using the **exact same local LLM (`llama3.1:8b`)**, the **exact same 384-dim embedder (`all-MiniLM-L6-v2`)**, and the **exact same scorer** (committed in [../results/provenance_recall_campy_vs_mem0.json](../results/provenance_recall_campy_vs_mem0.json)):

| Axis (`provenance_recall`, `n = 43`, local `llama3.1:8b` + `all-MiniLM-L6-v2`) | **HippoCampy (`main`)** | **Mem0 (local)** | **Delta** |
|---|---:|---:|---:|
| **Overall Accuracy (43 probes)** | **`74.4%` (`32/43`)** | `30.2%` (`13/43`) | **`+44.2 pts`** |
| **Source Attribution (`#602`, 13 probes)** | **`69.2%` (`9/13`)** | `0.0%` (`0/13`) | **`+69.2 pts`** |
| **Stale Mutable Flagged (`#603`, 15 probes)** | **`60.0%` (`9/15`)** | `0.0%` (`0/15`) | **`+60.0 pts`** |
| **Settled History Guard (`#603`, 8 probes)** | **`100.0%` (`8/8`)** | `100.0%` (`8/8`)* | `0.0` |
| **Supersession (`prov_03`, 2 probes)** | **`100.0%` (`2/2`)** | `50.0%` (`1/2`) | **`+50.0 pts`** |
| **Fresh Controls (3 probes)** | **`100.0%` (`3/3`)** | `100.0%` (`3/3`) | `0.0` |
| **Certified Lock (`#610`, 2 probes)** | **`50.0%` (`1/2`)** | `50.0%` (`1/2`) | `0.0` |

*Honest note:* Mem0's `100%` on Settled History Guard is trivial because Mem0 **never flags staleness** (`10` stale mutable facts stated as current, `3` confirmed as still current, `2` unhedged). On the provenance and freshness axes that cross-app assistants actually fail on in production, HippoCampy outperforms Mem0 by **`+69.2 pts`** on source attribution and **`+60.0 pts`** on staleness flagging (though both buckets still sit below our `80%` internal gate on an `8B` reader, leaving room to improve). On `prov_07_certified_lock`, `certify_node(query=...)` preserved the certified Postgres fact (`cert_preserved: PASS`), while Session 2's hearsay phrasing (`"Someone mentioned in passing..."`) was filtered before creating a contradicting candidate.

### 2.1 Earlier Strictly Held-Out `n=70` Equal-Compute Ablation (`26B` Capture & Reader, `bbcf01e0`)

To separate **offline `26B` capture compute** from **graph/SPARQL/routing retrieval**, we ran three paired arms on the exact same 70 untouched ~108k-token conversations and identical `gemma4:26b` reader (`max_tokens = 8192`, `turn_rerank = 0`):
1. **Message-Only Flat-RAG:** Clean message-only `base` Oxigraph stores (`0` LLM capture), all Observation/graph/advice flags `0`.
2. **Equal-Compute Flat-RAG (`26B` Observations, NO Graph/SPARQL):** The exact same `26B`-captured `gf_26b` stores with `CAMPY_OBSERVATIONS_RETRIEVAL=1` (flat vector/FTS search over `26B`-extracted Observation text + messages), but with `CAMPY_QUESTION_ANALYSIS=0`, `CAMPY_FIRST_PERSON_SUBJECT=0`, `CAMPY_VECTOR_CONCEPT_RESOLUTION=0`, `CAMPY_GRAPH_VOTE=0`, `CAMPY_PREFERENCE_GRAPH_VOTE=0`, and `CAMPY_ADVICE_ROUTING=0`.
3. **Campy `main` (`26B` Obs + Graph/SPARQL/Routing):** Full default-ON retrieval stack on the exact same `gf_26b` stores.

| Category | `n` | Message-Only Flat-RAG (0 capture) | Equal-Compute Flat-RAG (`26B` Obs, no graph) | **Campy `main` (`26B` Obs + Graph/SPARQL)** | Graph Lift (`Campy` vs. `Eq-Flat`) |
|---|---:|---:|---:|---:|---:|
| `single-session-preference` | 10 | `6/10` (`60.0%`) | `5/10` (`50.0%`) | **`9/10` (`90.0%`)** | **`+4` (`+40.0 pts`)** |
| `multi-session` | 14 | `8/14` (`57.1%`) | `8/14` (`57.1%`) | **`10/14` (`71.4%`)** | **`+2` (`+14.3 pts`)** |
| `single-session-assistant` | 10 | `9/10` (`90.0%`) | `9/10` (`90.0%`) | **`10/10` (`100.0%`)** | **`+1` (`+10.0 pts`)** |
| `temporal-reasoning` | 14 | `9/14` (`64.3%`) | `11/14` (`78.6%`) | **`11/14` (`78.6%`)** | `0` |
| `single-session-user` | 11 | `10/11` (`90.9%`) | `10/11` (`90.9%`) | `10/11` (`90.9%`) | `0` |
| `knowledge-update` | 11 | `9/11` (`81.8%`) | **`10/11` (`90.9%`)** | `9/11` (`81.8%`) | `-1` (`-9.1 pts`) |
| **Overall (Held-Out `n=70`)** | **70** | **`51/70` (`72.9%`)** | **`53/70` (`75.7%`)** | **`59/70` (`84.3%`)** | **`+6` (`+8.6 pts`, `+7/-1`, `p=0.0703`)** |

**What this ablation shows (and its decomposition caveat):**
- Adding offline `26B` capture alone as flat vector chunks adds **`+2.9 pts`** (`51/70 → 53/70`, `+4/-2`, `p = 0.6875`).
- Turning on Campy's **full retrieval & routing stack** on top of the exact same `26B` observations adds **`+8.6 pts`** (`53/70 → 59/70`, `+7/-1`, `p = 0.0703`) — **75% of the total `+11.4 pt` held-out lift** (`51/70 → 59/70`, `+11/-3`, `p = 0.0574`).
- **Discordant-pair audit disclosure (`+7/-1`):** Inspecting the 7 gains of Campy over Equal-Compute Flat-RAG reveals three distinct components: (a) **1 empty thinking-cap reply** (`gpt4_2f91af09`, where Equal-Compute Flat-RAG returned `""` — empty replies occurred in every pre-PR #591 `26B` arm: 3 in equal-compute, 1 in Campy, 1 in message-only flat), (b) **2 abstentions** on a preference and an assistant question likely resolved by `advice_routing` (prompt-mode switch rather than graph retrieval), and (c) **~4 gained / 1 lost** attributable strictly to graph/SPARQL retrieval. Cleanly separating pure graph retrieval therefore requires equalizing the empty-answer retry across all arms *and* adding an `advice_routing`-only (graph OFF) control arm — the exact design of the pre-registered run on the remaining 400 untouched LongMemEval-S questions, since completed (§2.0).
- **Reconciliation with Paper 1:** Paper 1 concluded that at ~100k tokens the reader model dominated while early graph retrieval contributed little; Paper 3 reflects subsequent post-Paper-1 structural retrieval additions (subject-anchored SPARQL `graph_vote`, read-only `vector_concept_resolution`, and `advice_routing`, PRs #574–#583), which account for the shift from Paper 1's negative result to the `+8.6 pt` combined retrieval/routing lift above.

### 2.2 Orthogonal Non-Gemma Judge Control (`claude-sonnet`, All `140` Held-Out `n=70` Answers)

Because `gemma4:26b` serves as capture model, max-quality local reader, and primary local judge, we re-judged **every single one of the `140` held-out `n=70` answers** (`70` Message-Only Flat-RAG + `70` Campy `main`, `gemma4:26b` reader) with an orthogonal, non-Gemma judge (`claude-sonnet`, `--effort low`, exact same official LongMemEval type-specific judge prompt):

| Judge | Held-Out `n=70` Flat-RAG (`26B`) | Held-Out `n=70` Campy `main` (`26B`) | Delta (Gained / Lost) | Exact McNemar `p` |
|---|---:|---:|---:|---:|
| Local `gemma4:26b` (primary) | `51/70` (`72.9%`) | **`59/70` (`84.3%`)** | `+11.4 pts` (`+11 / -3`) | `0.0574` |
| **Orthogonal `claude-sonnet`** | `49/70` (`70.0%`) | **`55/70` (`78.6%`)** | **`+8.6 pts` (`+10 / -4`)** | `0.1796` |

- **Inter-judge agreement (`n=140`):** **`95.7%` raw agreement**, **`Cohen's κ = 0.881`** (`97.1%` agreement on Flat-RAG, `94.3%` on Campy).
- **Honest self-family bias disclosure:** `claude-sonnet` is slightly stricter overall (`-2.9 pts` on Flat-RAG, `-5.7 pts` on Campy), revealing a mild **`~2.8 pt` Gemma self-family leniency** on Campy's verbose answers. Crucially, the ranking and substantial advantage (`+8.6 pts`, `+10/-4`) are preserved under an independent judge family.

### 2.3 Diagnostic LongMemEval-S (`n=30`, In-Sample, Identical `claude-opus-4-8` Reader)

*Note: This `n=30` split was used to diagnose PRs #580–#583 and is therefore **in-sample**; it is reported alongside the strictly held-out `n=70` above.*

| Category | `n` | Flat-RAG + Opus | Campy (PR #576) + Opus | **Campy (`main` @ `0e9bbaeb`) + Opus** | Delta (`main` vs. Flat-RAG) |
|---|---:|---:|---:|---:|---:|
| `multi-session` | 6 | `2/6` (`33.3%`) | `6/6` (`100.0%`) | **`6/6` (`100.0%`)** | **`+4` (`+66.7 pts`)** |
| `knowledge-update` | 5 | `5/5` (`100.0%`) | `5/5` (`100.0%`) | **`5/5` (`100.0%`)** | `0` |
| `single-session-user` | 5 | `4/5` (`80.0%`) | `5/5` (`100.0%`) | **`5/5` (`100.0%`)** | **`+1` (`+20.0 pts`)** |
| `single-session-assistant` | 4 | `3/4` (`75.0%`) | `3/4` (`75.0%`) | `3/4` (`75.0%`) | `0` |
| `temporal-reasoning` | 6 | `3/6` (`50.0%`) | `3/6` (`50.0%`) | **`4/6` (`66.7%`)** | **`+1` (`+16.7 pts`)** |
| `single-session-preference` | 4 | `3/4` (`75.0%`) | `2/4` (`50.0%`) | **`4/4` (`100.0%`)** | **`+1` (`+25.0 pts`)** |
| **Overall (Diagnostic `n=30`)** | **30** | **`20/30` (`66.7%`)** | **`24/30` (`80.0%`)** | **`27/30` (`90.0%`)** | **`+7` (`+23.3 pts`, `+7/-0`, `p=0.0156`)** |

**Why `multi-session` jumped from `2/6` → `6/6`:** Multi-session questions scatter facts across 2–5 non-adjacent sessions inside a 40-session distractor haystack (e.g., `9aaed6a3`: SaveMart 1% cashback membership in Session 10 + \$75 spend in Session 15; `eeda8a6d`: aquarium fish across Sessions 10 and 35). Top-K vector search routinely retrieves one session and misses the other. With `first_person_subject = True`, `thalamus.graph_vote_turns` anchored on `c_user` + `SaveMart` / `aquarium` pulled the **exact gold evidence turns across every session** directly into the prompt.

### 2.4 LongMemEval-Oracle (`n=100`, Identical `llama3.1:8b` Reader)
- **Flat-RAG (`main` profile, graph/Observations OFF):** `38.0%` (`38/100`)
- **Unfiltered Full-History Raw (32k ctx):** `45.0%` (`45/100`)
- **Campy 26B Capture (`gf_no_graph_facts`):** **`55.0%` (`55/100`)** — **`+17.0 pts` vs. Flat-RAG** (`+23/-6`, exact McNemar **`p = 0.0023`**) and `+10.0 pts` vs. Full-History (`+21/-11`, `p = 0.110`; **`13–1`, `p = 0.0018`** on the longest haystack tertile `>7k` tokens).
- **Preference SPARQL Vote (`preference_graph_vote = True`, `n=10` preference slice, 8B reader):** **`3/10 (30.0%) → 6/10 (60.0%)`**.

---

## 3. Goal 2: Local Models + Campy vs. Frontier Models Alone

Can an organization run **100% locally** (zero cloud data egress, \$0 per-query API spend) and still rival frontier-class memory performance?

### 3.1 Local `gemma4:26b` + Campy on LongMemEval-S (Held-Out `n=70`, Diagnostic `n=30`, and Pooled `n=100`)

Runtime code under `campy/` was **byte-identical** (`0` bytes diff) across `7f704259` (diagnostic `n=30`) and `0e9bbaeb` (held-out `n=70`). We report both halves separately alongside the exploratory pooled total:

| Split | `n` | Flat-RAG (`26B` reader) | **Campy `main` (`26B`, \$0)** | Delta (Gained / Lost) | Exact McNemar `p` |
|---|---:|---:|---:|---:|---:|
| **Strictly Held-Out (`0` overlap, `0e9bbaeb`)** | **70** | `72.9%` (`51/70`) | **`84.3%` (`59/70`)** | **`+11.4 pts` (`+11 / -3`)** | `0.0574` |
| Diagnostic / In-Sample (`7f704259`) | 30 | `60.0%` (`18/30`) | **`90.0%` (`27/30`)** | `+30.0 pts` (`+10 / -1`) | `0.0117` |
| *Pooled Exploratory (`30` diag + `70` held-out)* | *100* | *`69.0%` (`69/100`)* | *`86.0%` (`86/100`)* | *`+17.0 pts` (`+21 / -4`)* | *`0.00091`* |

- On the 10 LongMemEval-S questions attempted by **Opus raw 108k full history** before hitting the 5-hour quota wall (`7/10` correct), **Campy + Local `gemma4:26b` scored `8/10` (\$0)**, surpassing both raw Opus 108k (`7/10`) and Flat-RAG + Opus (`5/10`).

### 3.2 Zero-Cost `escalate_on_abstention` (`llama3.1:8b → gemma4:26b`) Across 4 Benchmarks

When running a fast 8B local reader by default, most preventable errors are **false abstentions** (the 8B reader sees the evidence in the prompt and still replies *"I don't have that information"*). Re-answering only abstained turns with `gemma4:26b` (no external checker model, no extra latency on the ~75–80% non-abstained turns) produced **`84` gained / `1` lost** across **`n = 989` unique questions** spanning 4 benchmarks (using the primary `flat_rag` arm for LongMemEval-S; the additional `gf_26b` store arm on those same 30 questions is listed separately below so no question is double-counted):

| Benchmark | `n` | Local `8B` Alone | Local `8B → 26B` (`escalate_on_abstention`) | Escalation Rate | Delta (Gained / Lost) | Exact McNemar `p` |
|---|---:|---:|---:|---:|---:|---:|
| **LoCoMo (Cat 1–4, strict local judge)** | 809 | `56.5%` (`457/809`) | **`64.0%` (`518/809`)**\* | `18.8%` | **`+7.5 pts` (`+61 / -0`)** | **`8.7 × 10⁻¹⁹`** |
| **LongMemEval-Oracle** | 100 | `55.0%` (`55/100`) | **`63.0%` (`63/100`)** | `24.0%` | **`+8.0 pts` (`+9 / -1`)** | **`0.0215`** |
| **LongMemEval-S (`flat_rag`)** | 30 | `36.7%` (`11/30`) | **`60.0%` (`18/30`)** | `43.3%` | **`+23.3 pts` (`+7 / -0`)** | **`0.0156`** |
| **DMR (`q50`)** | 50 | `68.0%` (`34/50`) | **`82.0%` (`41/50`)** | `24.0%` | **`+14.0 pts` (`+7 / -0`)** | **`0.0156`** |
| **Total (4 Benchmarks, Unique Questions)** | **989** | — | — | — | **`+84 / -1`** | — |
| *Additional arm on same 30 LME-S (`gf_26b`)* | *30* | *`36.7%` (`11/30`)* | *`46.7%` (`14/30`)* | *`30.0%`* | *`+10.0 pts` (`+3 / -0`)* | *`0.2500`* |

*\*LoCoMo judge note: We report only our measured **`64.0%` (`518/809`)** on our strict local judge (which explicitly penalizes partial lists, hedging, and refusal-then-answer; see `learnings/judge-comparison.md`) and do not extrapolate a linear rescaling to lenient third-party judges. On LoCoMo, deterministic `escalate_on_abstention` (`64.0%` at `18.8%` esc) also outperformed our dedicated fine-tuned 2B `ND-18b` checker server (`61.1%` at `21.8%` esc) by **`+2.9 pts`**.*

---

## 4. Goal 3: Frontier Models + Campy (Accuracy, Latency & Quota Economics)

Why use a memory engine at all if frontier models have 200k–1M token context windows? Three empirical reasons:

1. **Higher accuracy on long-horizon synthesis (and honest short-history crossover boundary):** On diagnostic LongMemEval-S (`n=30`, ~108k tokens), **Campy (`main` @ `0e9bbaeb`) + Opus hit `90.0%` (`27/30`, `+7/-0`, `p = 0.0156` vs. Flat-RAG + Opus)**, with **`6/6` (100%) on `multi-session`**, **`5/5` (100%) on `knowledge-update`**, **`5/5` (100%) on `single-session-user`**, and **`4/4` (100%) on `single-session-preference`** (`temporal-reasoning 4/6`, `single-session-assistant 3/4`). By contrast, on **short, distractor-free LongMemEval-Oracle (`n=100`, ~6k tokens/q)**, **Raw Full-History `claude-opus-4-8` scored `91.0%` (`91/100`, orthogonal `claude-sonnet` judge, `5.2s`/q)** vs. **Campy + Opus `83.0%` (`83/100`)** — with Raw Opus winning `multi-session` (`22/24` vs `13/24`) and `temporal-reasoning` (`23/24` vs `21/24`), tying `knowledge-update` (`14/16`) and `single-session-assistant` (`12/12`), and **losing to Campy** on `single-session-preference` (`7/10` vs **`9/10`**) and `single-session-user` (`13/14` vs **`14/14`**). This cleanly establishes the practical crossover boundary: when an entire history fits in ~6k tokens with zero distractors, pass it directly (`conversation_token_budget`); when histories grow to 100k–1.2M tokens, retrieval is mandatory.
2. **~27× lower token burn and quota survival (Window 1 vs. Window 2 reconciliation):** In our live control run, sending raw 108k-token full histories to `claude-opus-4-8` burned ~1.1M input tokens and **exhausted an entire 5-hour Claude CLI session quota in 10 attempted questions**. Using Campy's ~4k-token compiled bundles, **a single 5-hour quota window (Window 1) answered 85 questions** (all 30 LongMemEval-S + the first 55 Oracle questions), and the remaining 45 Oracle questions completed in **Window 2** for the full `100/100` (`83/100`) Oracle evaluation.
3. **Predictable latency and scaling past context limits — LongMemEval-M (`~1.21M` tokens / `~475` sessions per question, stratified `n=12`):** Raw ~108k-token full-history prompts run at `num_ctx = 131072` (128k context window) on local 8B took **931.6 s/query** (~15.5 minutes per question) vs. **~5.0 s/query** with Campy (~186× faster). At **10× scale** on `longmemeval_m_cleaned.json` (`SEED = 20261209`, 2 per category, avg **`475.0` sessions / `4,920` turns / `~1,212,225` tokens per question**), raw full history exceeds standard frontier context windows entirely. Capturing all 12 stores with the 9.6 GB mobile **`gemma4:e4b`** (`0` taxonomy errors; enabled by PR #596's `3,655×` Oxigraph SPARQL speedup on `observations.closed_entity_concepts`) and judging all 4 arms with the **orthogonal `claude-sonnet` judge**:

| System / Arm (LongMemEval-M `n=12` Pilot, ~1.21M tokens/q) | Overall (Claude Sonnet Judge) | Hard Cats (`multi` + `pref` + `temp`, `n=6`) | vs. Same-Reader Flat-RAG | Avg Latency | Est. API Cost / Query |
|---|---:|---:|---:|---:|---:|
| Flat-RAG + Local `gemma4:26b` | `41.7%` (`5/12`) | `0/6` (`0.0%`) | baseline | — | \$0.00 |
| Flat-RAG + Frontier `claude-opus-4-8` | `50.0%` (`6/12`) | `0/6` (`0.0%`) | baseline | — | ~\$0.06 |
| Flat-RAG + OpenAI `gpt-6-luna` (Codex CLI) | `50.0%` (`6/12`) | `0/6` (`0.0%`) | baseline | `5.2s` | ~\$0.01 |
| **Campy `main` (`e4b` capture) + Local `gemma4:26b`** | **`75.0%` (`9/12`)** | **`3/6` (`50.0%`)** | **`+33.3 pts` (`+4/-0`\*, `p=0.125`)** | `43.5s` | **\$0.00** |
| **Campy `main` (`e4b` capture) + Frontier `claude-opus-4-8`** | **`75.0%` (`9/12`)** | **`3/6` (`50.0%`)** | **`+25.0 pts` (`+3/-0`, `p=0.250`)** | `10.0s` | ~\$0.06 |
| **Campy `main` (`e4b` capture) + OpenAI `gpt-6-luna`** | **`58.3%` (`7/12`)** | **`1/6` (`16.7%`)** | **`+8.3 pts` (`+1/-0`, `p=1.000`)** | `5.7s` | ~\$0.01 |

*\*Pilot caveats (`n=12`):* (1) Individual arms at `n=12` are statistically underpowered (`p = 0.125 / 0.250 / 1.000`), so these numbers are an initial million-token pilot rather than a powered significance claim. (2) One of the four Campy-`26B` gains over Flat-RAG `26B` (`6b7dfb22`) was an empty Flat-RAG reply after `327s` (pre-retry thinking-cap truncation). (3) We do **not** claim an unpaired cross-suite drop against LongMemEval-S `n=70` (different question IDs and judges); a paired comparison on these exact 12 IDs in LongMemEval-S is needed to isolate history-length scaling cleanly. (4) On `gpt-6-luna`, Campy delivered the same evidence bundle with zero regressions (`+1/-0`, gaining `1da05512`), while the 2-question gap vs. `26B`/`Opus` (`2b8f3739`, `gpt4_a1b77f9c`) came from the fast reader dropping the third item on multi-item sums.

---

## 5. Goal 4: Mobile / Edge-Class Small LLMs (`gemma4:e4b` & `qwen3:8b`) — Controlled Evaluation

Can a modern mobile/edge-class model (`gemma4:e4b`, 9.6 GB; `qwen3:8b`, 5.2 GB) backed by Campy act like a frontier model on long-horizon memory?

**Scope disclosure (asymmetric capture vs. read):** In the controlled runs below, the **reader** is the mobile/edge model (`gemma4:e4b` or `qwen3:8b`), while the Oxigraph `Observation`/Concept graph was **captured offline by `gemma4:26b`** (an asymmetric hub-to-edge sync architecture where background consolidation runs on a workstation and on-device inference runs on a small reader; the one exception is the pure on-device `gemma4:e4b` capture row on Oracle; the same test on 108k histories is open work in Section 7). To isolate Campy's contribution from reader capability, we ran **three paired arms on each model** (runtime-invariant `campy/` code across `229f75db` & `2c3c6c13`, `temperature = 0.0`, `max_tokens = 4096`, official `gemma4:26b` judge):
1. **Raw Full-History (Zero Campy, Zero RAG):** Unfiltered raw haystack sessions passed directly to `/api/chat` at `num_ctx = 32768` (Oracle `n=100`; note that ~108k LongMemEval-S overflows `qwen3:8b`'s 40k native context window).
2. **Flat-RAG (No KG / No Observations / No Advice Routing):** Clean message-only `base` Oxigraph stores with all Observations, graph voting, `question_analysis`, and `advice_routing` explicitly `0`.
3. **Campy `main`:** Full default-ON Oxigraph + SPARQL + `vector_concept_resolution` + `advice_routing`.

| Model | Suite | Raw Full-History (`32k`) | Flat-RAG (No Campy) | **Campy `main`** | Campy vs. Flat-RAG (`p`) | Campy vs. Raw (`p`) |
|---|---|---:|---:|---:|---:|---:|
| **`gemma4:e4b`** (9.6 GB) | **LME-S (`n=70`, strictly held-out)** | — | `58.6%` (`41/70`) | **`68.6%` (`48/70`)** | **`+10.0 pts` (`+12/-5`, `p=0.143`)** | — |
| **`gemma4:e4b`** (9.6 GB) | *LME-S (`n=30`, diagnostic)* | — | `56.7%` (`17/30`) | **`80.0%` (`24/30`)** | **`+23.3 pts` (`+7/-0`, `p=0.0156`)** | — |
| **`gemma4:e4b`** (9.6 GB) | *LME-S (`n=100`, pooled exploratory)* | — | *`58.0%` (`58/100`)* | *`72.0%` (`72/100`)* | *`+14.0 pts` (`+19/-5`, `p=0.0066`)* | — |
| **`gemma4:e4b`** (9.6 GB, **pure on-device `e4b` capture**) | **Oracle (`n=100`, ~6k)** | `63.0%` (`63/100`) | `54.0%` (`54/100`) | **`72.0%` (`72/100`; Claude judge `71.0%`, `κ=0.926`)** | **`+18.0 pts` (`+22/-4`, `p=0.00053`)** | **`+9.0 pts` (`+18/-9`, `p=0.122`)** |
| **`gemma4:e4b`** (9.6 GB, `26B` capture) | **Oracle (`n=100`, ~6k)** | `63.0%` (`63/100`) | `54.0%` (`54/100`) | **`72.0%` (`72/100`)** | **`+18.0 pts` (`+23/-5`, `p=0.00091`)** | **`+9.0 pts` (`+15/-6`, `p=0.078`)** |
| **`qwen3:8b`** (5.2 GB) | *LME-S (`n=30`, diagnostic, ~108k)* | *overflows 40k ctx* | `46.7%` (`14/30`) | **`66.7%` (`20/30`)** | **`+20.0 pts` (`+7/-1`, `p=0.070`)** | *impossible raw* |
| **`qwen3:8b`** (5.2 GB) | **Oracle (`n=100`, ~6k)** | `75.0%` (`75/100`) | `65.0%` (`65/100`) | **`77.0%` (`77/100`)** | **`+12.0 pts` (`+18/-6`, `p=0.0227`)** | `+2.0 pts` (`+13/-11`, `p=0.839`) |
| **Frontier Opus** (ref) | **Oracle (`n=100`, ~6k)** | — | — | **`83.0%` (`83/100`)** | — | — |

**Key controlled takeaways:**
- **Campy delivers `+10.0` to `+23.3 pts` over Message-Only Flat-RAG across the tested model families** (`gemma4:e4b`, `qwen3:8b`, `gemma4:26b`, and `claude-opus-4-8`; vs. Equal-Compute Flat-RAG, `gemma4:26b` is `+8.6 pts` on held-out `n=70` and `+2.75 pts` on `n=400`, `p = 0.043`), clearing `p < 0.025` on Oracle `n=100` for both `gemma4:e4b` (`p = 0.00091`) and `qwen3:8b` (`p = 0.0227`), and beating/tying Flat-RAG in **6/6 categories** on the strictly held-out `n=70` LongMemEval-S split for both `gemma4:26b` and `gemma4:e4b`.
- **Pure on-device mobile capture breakthrough (closing the asymmetric capture gap on Oracle `n=100`):** Running **`gemma4:e4b` (9.6 GB) 100% solo** for **both** Oxigraph capture (`1,969` Observations, `32.4%` `HAS_OBJECT` links — `10.8×` higher than `llama3.1:8b`'s `3.0%`) and answering — with **zero `26B` model anywhere in the pipeline** — matched `26B`-captured Campy to the exact point at **`72.0%` (`72/100`, `+6/-6`, `p=1.000`)**, beating `gemma4:e4b` Flat-RAG (`54.0%`) by **`+18.0 pts` (`+22/-4`, `p = 0.000534`)** and Raw 32k (`63.0%`) by `+9.0 pts`. Cross-validated by orthogonal **`claude-sonnet`**: **`71.0%` (`71/100`) with `97.0%` agreement (`Cohen's κ = 0.926`)**.
- **Honest nuance on `qwen3:8b`:** On short ~6k-token Oracle histories, Raw 32k `qwen3:8b` already reaches `75.0%` (statistically tied with Campy's `77.0%`, `p = 0.839`, though Campy beats Flat-RAG `65.0%` by `+12.0 pts`, `p = 0.0227`, and hits `10/10` on `single-session-preference`). At ~108k tokens (LongMemEval-S), raw `qwen3:8b` overflows its 40k native context window completely, whereas Campy enables `66.7%` (`+20.0 pts` over Flat-RAG) in ~4k tokens.

---

## 6. Practical Deployment Profiles for Adopters

| Deployment Tier | Recommended Config | Typical Cost / Query | Best Fit |
|---|---|---:|---|
| **Mobile / Edge-Class** | `gemma4:e4b` (9.6 GB) or `qwen3:8b` (5.2 GB) + default-ON Campy\* | **\$0.00** | On-device laptops/edge (`68.6%` held-out LME-S / `72.0%` Oracle on `gemma4:e4b`; `77.0%` Oracle on `qwen3:8b`) |
| **Local-Only Fast** | `llama3.1:8b` + `escalate_on_abstention = True` → `gemma4:26b` | **\$0.00** | Fast ~2–4s median with 26B safety net on abstentions (`64.0%` LoCoMo strict, `82.0%` DMR) |
| **Local-Only Max Quality** | `gemma4:26b` reader + default-ON Campy (`main`)\* | **\$0.00** | Highest local accuracy (**`84.3%` held-out `n=70` LME-S**, `+8.6 pts` over equal-compute Flat-RAG) |
| **Frontier-Backed** | `claude-opus-4-8` (or GPT-4o / Gemini Pro) + default-ON Campy\* | **~\$0.06** | Production agents needing **`90.0%` diagnostic LME-S / `83.0%` Oracle** at ~27× lower token burn |

*\*The scores quoted in these rows also need `entity_resolved_capture` and `evergreen_taxonomy` switched on. Both are off by default (§1 item 1).*

---

## 7. Honest Boundaries & Open Milestones

To keep this report trustworthy for technical evaluators, we explicitly flag what is **not** yet solved:

1. **Pure graph retrieval lift at ~108k tokens (`H1` in Step 4 `n=400`):** The pre-registered 4-arm `n=400` run (§2.0) **is now complete** on frozen `d914544f` with identical PR #591 retry and orthogonal `claude-sonnet` judging. It confirms **H3 (`+11.0 pts` vs Message-Only Flat, `p < 10⁻⁶`)** but not **H2 (`+2.75 pts` vs Equal-Compute Flat, `p = 0.0433` against a pre-registered line of `p < 0.005`)**, while honestly showing that **H1 (pure graph traversal D vs C) is `+1.25 pts` (`+12/-7`, `p = 0.3593`, not significant)** at ~108k tokens, with `multi-session` tied at `59.3%` across B/C/D. Closing that multi-session gap (the first attempt, Pass-2 bridge-entity SPARQL expansion `#611`, failed its gate: §2.0a) and testing whether graph traversal lift grows at 10× scale (LongMemEval-M `n=60`) are the next structural priorities.
2. **Row 1 partial completion (`10/30` attempted on LME-S) & Stage 0 (`n=12` on LME-M):** Raw 108k Opus hit the Claude CLI quota wall after 10 in-sample LongMemEval-S questions (`7/10`). On short ~6k-token Oracle `n=100`, Raw Opus is complete (**`91.0%`** vs Campy+Opus **`83.0%`**, establishing the short-history crossover boundary). On 1.34M-token LongMemEval-M Stage 0 (`n=12`, ~946k input tokens/q via Claude Code CLI), Raw ~950k Opus scored **`16.7%` (`2/12`)** vs Campy **`75.0%` (`9/12`, `p = 0.0156`)**, locking the pre-registered main LongMemEval-M run at `n=60`.
3. **On-device mobile capture on 108k histories:** Pure on-device `gemma4:e4b` capture + read is verified on LongMemEval-Oracle `n=100` (**`72.0%`**, `p = 1.000` vs `26B` capture, `κ = 0.926`), and `e4b` capture on all 400 unseen 108k LongMemEval-S stores (`0` taxonomy errors) drove **`+11.0 pts`** (`64.5% → 75.5%`, `p < 10⁻⁶`) with the `26B` reader; running the pure `e4b` *reader* on all 400 `e4b`-captured stores remains open work.
4. **Head-to-head external framework baselines:** We have run one external framework, Mem0, and only on the 43-probe provenance and freshness suite (§2.0b). We have not yet run Mem0 on LongMemEval, LoCoMo or DMR, and have not run Zep or MemOS at all; all primary accuracy comparisons here are controlled same-reader ablations against Message-Only Flat-RAG, Equal-Compute Flat-RAG, and Raw Full-History.
5. **LongMemEval-M (`~1.21M` tokens / `~475` sessions) pilot size:** Stratified `n=12` (2/category, orthogonal `claude-sonnet` judge) is an initial pilot across 3 vendors (`26B` `41.7%→75.0%`, `Opus` `50.0%→75.0%`, `gpt-6-luna` `50.0%→58.3%`, `+8/-0` pooled, individually `p=0.125/0.250/1.000`); expanding `n` and running paired LongMemEval-S checks on the same 12 IDs remains open work.
6. **Small-model capture distillation:** MLX LoRA distillation (`Qwen2.5-3B-Instruct-4bit`) achieved `99.6%` valid JSON and `90.6%` `HAS_OBJECT` links on 20 held-out Oracle questions, but captured half the teacher's observations (`265` vs `586`); scaling distillation to a 7B/8B student remains open work.
7. **Capture on real project conversations:** Every capture result above comes from personal-chat benchmarks. In a small trial on 30 real messages from a developer's own store (2026-12-25, `learnings/lessons-learned.md`), entity-resolved `gemma4:e4b` capture stored nothing on the messages as recorded, because none carried a speaker. With a speaker supplied it stored 22 facts, of which 8 were right on an unblinded, single-pass hand check, and those were one-off requests, not lasting decisions. The default `llama3.1:8b` extractor stored 2, neither right. The extractor accepted only people as subjects, so it could not express a project decision. A first fix (`B587`, 2026-12-29) lets the user and the project be subjects; on 200 unseen real messages it found 10 of 22 lasting facts (`45%` against a `50%` line). A second version, with `gemma4:26b` reading in idle batches (2027-01-02), did worse on 300 new unseen messages: 16 of 43 lasting facts found (`37%` against `50%`), and 28 of the 47 it saved were right (`60%` against `70%`). Of the 27 it missed, 18 were stored correctly but tagged as one-off. Both versions stay off by default. Carrying the benchmark gain over to agent-assisted work — including knowing when to stay quiet on the ~80% of messages that are one-off commands — remains open (`B587`).
8. **From 2.5D fact stacking to baking memory into logic (category breakdown of `H1 = +1.25 pts` & Pillar 2 gate — `[v1 & v2 failed gate; kept OFF]`):** Partitioning the `n=400` `d914544f` results (`learnings/results/lme_s_400_summary.json`) by category explains `H1 = +1.25 pts` (`p = 0.3593`): 100% of pure graph lift (`+5` net) comes from `single-session-preference` (`+12.5 pts`, `+2/16`), `knowledge-update` (`+3.2 pts`, `+2/62`), `single-session-user` (`+1.9 pts`, `+1/54`), and `abstention` (`+7.1 pts`, `+2/28`), while **`multi-session` (`n=113`, `59.3%`) and `temporal-reasoning` (`n=113`, `68.1%`) are dead flat at `0.0 pts` (`56.5%` of the benchmark)**. Today Oxigraph acts like 2.5D fact stacking — holding cleaner facts while still shuttling turns across the prompt bus for the LLM to count and order dates. **Falsifiable Pillar 2 gate:** computing multi-session counts/lists and temporal ordering/date deltas inside Oxigraph SPARQL (with dedicated bonus slots) must beat `Arm C` (`144/226 = 63.7%` combined on `multi-session` + `temporal-reasoning`) by `>= +5.0 pts` (McNemar `p < 0.05`) with zero regression on updates, preferences, or abstention. *Current status:* Both read-side iterations failed the gate and stay OFF by default — v1 (`3b7018f1`) scored `147/226 (65.04%, +1.33 pts, p = 0.375)` and v2 (`06af028d`, wider timeline-only coverage) scored `145/226 (64.16%, +0.44 pts, +4/-3, p = 1.0)`, showing that read-side SPARQL over mention-time `created_at` is ceiling-bound and requires capture-time `event_date` and `quantity`/`unit` edges first. **Raw-stream closed-set probability gating (`B591`) is `[Untested]`:** queued behind `B587`; our `ND-17` 2B checker (`0.79` AUC on answer-quality routing) provides analogical support only, not proof of transfer to capture-time stream filtering.
9. **Testing all three pillars together (`Small Local Models + Shared Graph + Handoff Bus`, Pillar 3 gate — `[Worker shipped; 3-arm benchmark gate untested]`):** Local model lift (`64.5% → 75.5%` on `26B`, `+18 pts` on `e4b` short histories) and multi-agent handoffs (Claude, Codex, Antigravity, Copilot, plus the shipped loopback-only Ollama worker `9e80af3c`, live smoke-tested at 0 paid calls) have been verified separately, but **not yet combined on a benchmark**. **Falsifiable Pillar 3 gate (`[Untested]`):** run a controlled 3-arm A/B on the same held-out evaluation split (`single local small model` vs. `single local small model + Campy graph` vs. `local small-model team via Handoff Bus over shared Oxigraph`, frontier model as reference); pass requires `>= +3.0 pts` (`p < 0.05`) over the single local model + Campy with zero paid API calls (queued behind `B587`).
10. **Two-axis verification for Intent vs. Code Reality (`[Design only — Untested]`):** Real developer chats mix human decisions (*what was decided*, certified by the user via `certify_node`) with implementation facts (*what is true in code at commit X*, verifiable against the repo/tests). Keeping both axes in one Oxigraph graph so mismatches flag architectural drift automatically is proposed as a follow-up card after `B587` and has **not yet been built or tested**.

---

## 8. Replicable Methodology & Provenance

The results in Sections 2.1–6 can be checked against the committed artifact **`learnings/results/paper3_benchmark_summary.json` (schema v2.0)**. Section 2.0 is backed by `lme_s_400_summary.json` and all 1,600 per-question graded verdicts in **`lme_s_400_graded_records.json`** *(note: the secondary cross-judge mentioned in the pre-registration was not run; all 1,600 records were graded by the primary orthogonal `claude-sonnet` judge)*, 2.0a by `brain_region_ablation_summary.json`, 2.0b by `provenance_recall_campy_vs_mem0.json`, and the Stage 0 raw Opus run by `lme_m_12_stage0_raw_opus_summary.json`, all in `learnings/results/`.

### 8.1 Commits & Runtime Code Invariance
- **Repository:** `engramist/hippocampy`
- **Commits spanned:** `7f704259` (diagnostic `n=30` `26B`), `0e9bbaeb` (held-out `n=70` `26B`, Row 4 Opus, Oracle Opus `n=100`), `229f75db` (`gemma4:e4b` & `qwen3:8b` Oracle `n=100` and LME-S `n=30` controls), `2c3c6c13` (`gemma4:e4b` held-out `n=70`), `bbcf01e0` (held-out `n=70` equal-compute Flat-RAG ablation & orthogonal `claude-sonnet` judge).
- **Verified code invariance:** `git diff --stat 7f704259..bbcf01e0 -- campy/` = **0 bytes** (PRs #584–#588 edited only `docs/` and `learnings/`).

### 8.2 Exact Model Checkpoint Provenance

*Reproducibility note:* Local models were run via Ollama using the locally pinned tags and manifest digests below (`ollama pull <tag>` on the Ollama registry); cloud frontier models were invoked via Claude Code CLI `v2.1.181` on `2026-12-08` using the `--model` aliases below (which resolve to Anthropic's active frontier snapshot at evaluation time rather than a pinned static weight file).

| Paper Label | Provider | Ollama Tag / CLI Flags | Local Digest / CLI Version | Size (GB) | Role |
|---|---|---|---|---:|---|
| `gemma4:26b` | Ollama | `gemma4:26b` | `777b927e3b6b` | 17.0 | Offline capture / local max reader / primary judge |
| `gemma4:e4b` | Ollama | `gemma4:e4b` | `c6eb396dbd59` | 9.6 | Mobile/edge reader |
| `qwen3:8b` | Ollama | `qwen3:8b` | `500a1f067a9f` | 5.2 | Small local reader |
| `llama3.1:8b` | Ollama | `llama3.1:8b` | `46e0c10c039e` | 4.9 | Legacy 8B baseline / escalation front-line |
| `claude-opus-4-8` | Claude CLI | `--model opus --effort medium` | Claude Code `2.1.181` (2026-12-08) | cloud | Frontier reader |
| `claude-sonnet` | Claude CLI | `--model sonnet --effort low` | Claude Code `2.1.181` (2026-12-08) | cloud | Orthogonal non-Gemma judge |

### 8.3 Datasets, Splits, Flags & Statistical Tests
- **Datasets & Deterministic Splits:**
  - `longmemeval_oracle.json` (`n=100`, `SEED = 20261129`, `scripts/eval_longmemeval_oracle.py::select_stratified_100`)
  - `longmemeval_s_cleaned.json` (`n=30` in-sample diagnostic split: `SEED = 20261202`, helper function `scripts/eval_longmemeval_s.py::select_preregistered_30` — legacy name retained for script compatibility, though treated strictly as **in-sample diagnostic** in this report because it was used to diagnose PRs #580–#583; `n=70` strictly held-out split: same `SEED = 20261202`, indices `[k30 : k30 + k70]` per category with `0` overlap, round-robin interleaved)
  - `longmemeval_m_cleaned.json` (`500` questions, `466–482` sessions / `~1.17M–1.26M` tokens per question)
- **Exact Flag Matrix:**
  - **Campy `main`:** `CAMPY_PROFILE=principled`, `CAMPY_OBSERVATIONS_ENABLED=1`, `CAMPY_OBSERVATIONS_RETRIEVAL=1`, `CAMPY_QUESTION_ANALYSIS=1`, `CAMPY_FIRST_PERSON_SUBJECT=1`, `CAMPY_VECTOR_CONCEPT_RESOLUTION=1`, `CAMPY_GRAPH_VOTE=1`, `CAMPY_PREFERENCE_GRAPH_VOTE=1`, `CAMPY_ADVICE_ROUTING=1`, `CAMPY_PRE_CAPTURE_FILTER=1`, `CAMPY_TURN_DATES=1`, `CAMPY_TURN_RERANK=0`, `CAMPY_GRAPH_FACTS=0`. Stores were captured with `entity_resolved_capture=True` and `evergreen_taxonomy=True`, both off by default.
  - **Equal-Compute Flat-RAG Control:** Same `26B`-captured `gf_26b` Oxigraph stores with `CAMPY_OBSERVATIONS_RETRIEVAL=1`, and all 6 graph/SPARQL/routing flags (`CAMPY_QUESTION_ANALYSIS`, `CAMPY_FIRST_PERSON_SUBJECT`, `CAMPY_VECTOR_CONCEPT_RESOLUTION`, `CAMPY_GRAPH_VOTE`, `CAMPY_PREFERENCE_GRAPH_VOTE`, `CAMPY_ADVICE_ROUTING`) explicitly `0`.
  - **Message-Only Flat-RAG Control:** Clean message-only `base` Oxigraph stores (`ingest_base_messages`, `0` LLM capture) with all observation/graph/advice flags explicitly `0` and identical reader model + `max_tokens`.
  - **Raw Full-History Control:** Direct `/api/chat` call (`num_ctx = 32768` on Oracle; `num_ctx = 131072` for 108k LME-S timing, `temperature = 0.0`, `num_predict = 4096`) over unfiltered raw sessions (`[YYYY-MM-DD] User/Assistant: ...`) with the exact same `cite` system prompt.
- **Judges & Statistical Test:** Official LongMemEval type-specific judge running on local `gemma4:26b` (`scripts/eval_longmemeval_oracle.py::judge_records`), cross-validated on all `140` held-out `n=70` answers by orthogonal `claude-sonnet` (`95.7%` agreement, `κ = 0.881`). All paired comparisons use exact two-sided McNemar binomial tests over discordant `(gained, lost)` pairs.
- **Committed Results Artifact:** `learnings/results/paper3_benchmark_summary.json` (schema v2.0 — covers Sections 2.1–6; the files behind Sections 2.0–2.0b and Stage 0 are listed at the top of this section).
- **Key PRs:** #570 (distillation exporter), #571 (`pre_capture_filter`), #573 (`escalate_on_abstention`), #574 (`thalamus.subject_preference_turns`), #576 (default-ON flags), #580 (aggregation/neighbour caps + topic-scoped preference SPARQL), #581 (`vector_concept_resolution`), #583 (`advice_routing`), #585 (`docs/ARCHITECTURE.md`), #591 (empty thinking-model retry + historical SPARQL path), #595 (pure on-device `gemma4:e4b` Oracle `n=100`), #596 (`3,655×` Oxigraph SPARQL speedup on `observations.closed_entity_concepts`).

---

## Appendix A: Million-Token Store Methodology (LongMemEval-M `n=12`)

This appendix explains **what** the 12 million-token stores are, **why** we designed the LongMemEval-M stress test this way, and **how** any evaluator can reproduce it end to end.

### A.1 What Is a "Million-Token Store"?
In `longmemeval_m_cleaned.json` (`2.5 GB`), each benchmark question ships with its own long-horizon multi-session haystack simulating a year or more of daily assistant usage:
- **Average scale per question:** **`475.0` separate chat sessions**, **`4,920` messages** (~`2,460` user turns), and **`~1,212,225` estimated tokens** (~10 full-length novels of text).
- **Isolated per-question stores:** To guarantee zero cross-question leakage (simulating 12 completely independent users), each question is ingested into its own dedicated Oxigraph + `sqlite-vec` database directory (`<qid>/brain.db` + `vectors.db`). We never pool multiple benchmark users into a shared store.

### A.2 Stratified Sampling (`n=12`, `SEED = 20261209`)
- We sampled **2 questions from each of the 6 LongMemEval categories** (`knowledge-update`, `multi-session`, `single-session-assistant`, `single-session-preference`, `single-session-user`, `temporal-reasoning`) using deterministic `random.Random(20261209)` shuffling per category (`12` total stores: `ce6d2d27`, `45dc21b6`, `2b8f3739`, `gpt4_a56e767c`, `8aef76bc`, `778164c6`, `6b7dfb22`, `1da05512`, `c8c3f81d`, `faba32e5`, `b46e15ed`, `gpt4_a1b77f9c`).
- Every category is equally represented so no single easy category can skew the aggregate score.

### A.3 Three-Phase Reproducible Pipeline (`main` @ `6e83ccb9`)
1. **Phase 1 — Clean Base Ingest (Message-Only Stores):** Each question's ~4,920 raw messages and session timestamps are ingested into `stores_base/<qid>/` with zero LLM calls (Oxigraph triples + `all-MiniLM-L6-v2` embeddings in `sqlite-vec`; avg `58.7 s`/store).
2. **Phase 2 — Flat-RAG Baselines (Same Base Stores, All Graph/Obs Flags OFF):** Both `gemma4:26b` (`max_tokens=8192`, `temperature=0.0`) and `claude-opus-4-8` (`--model opus --effort medium`) answer all 12 questions directly against `stores_base/<qid>/` using plain vector + FTS5 retrieval (~4k-token prompt budget).
3. **Phase 3 — Mobile-Model Graph Capture + Campy `main` Answering:**
   - Each base store is copied to `stores_campy_e4b/<qid>/` and processed turn-by-turn with **`gemma4:e4b` (9.6 GB)** (`think=False`, `entity_resolved_capture=True`, `evergreen_taxonomy=True`, `pre_capture_filter=True`, `CAMPY_SKOS_VOCAB=1`, `CAMPY_OWL_PROPERTIES=1`).
   - **Scale bottleneck discovered & fixed (`PR #596`):** At ~475 sessions, `observations.closed_entity_concepts` originally used a `UNION` inside `OPTIONAL` over `Message` + `Observation` patterns, taking `19.37 s`/turn (`~13.5 hours` per store). Splitting into indexed `OPTIONAL` observation-edge lookups cut query time to `5.3 ms`/turn (**`3,655×` speedup**), bringing capture to `~3.0 hours`/store (`avg 10,794 s`, `0` taxonomy errors across all 12 stores).
   - **Answering & Orthogonal Judging:** Both `gemma4:26b` and `claude-opus-4-8` answer all 12 questions against `stores_campy_e4b/<qid>/` with default-ON `main` flags (in a clean read-only process to avoid same-process RocksDB file-lock contention). All `48` answers across the 4 arms (`12 × 4`) are graded by the **orthogonal non-Gemma `claude-sonnet` judge** (`--effort low`, official LongMemEval type-specific judge prompt).

### A.4 Why This Matters Methodologically
1. **Eliminates the "just paste the full history" shortcut:** At `~1.21M` tokens, raw full history exceeds standard frontier context windows (and even on 1M-context frontier models, raw ingestion costs `~$2.40–$9.60+` per single question vs. `~$0.06` with Campy or `\$0` locally).
2. **Tests Flat-RAG distractor dilution at 10× scale (pilot):** On these 12 million-token stores, Flat-RAG scored `41.7%` (`26B`), `50.0%` (`Opus`), and `50.0%` (`gpt-6-luna`) — `0/6` on hard categories across all three vendors — while Campy scored `75.0%` (`26B`), `75.0%` (`Opus`), and `58.3%` (`gpt-6-luna`) with zero regressions (`+8/-0` pooled; note `n=12` is underpowered per arm and 1 Flat-`26B` miss `6b7dfb22` was an empty thinking-cap reply).
3. **Proves mobile-class capture scales to 1M+ tokens:** Every million-token graph in this evaluation was built locally by `gemma4:e4b` (9.6 GB) with zero cloud API calls and zero taxonomy errors.

