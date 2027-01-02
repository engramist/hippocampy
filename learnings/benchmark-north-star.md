# Benchmark North Star — The 4 Goals

*Last updated: 2026-12-17 (`main` @ `d914544f` frozen Step 4 `n=400` + Stage 0 `n=12` raw ~950k Opus)*  
*Full technical report (Living Technical Report v2.2):* [papers/paper3-campy-memory-benchmark-report.md](papers/paper3-campy-memory-benchmark-report.md)  
*Auditable JSON artifacts:* [results/lme_s_400_summary.json](results/lme_s_400_summary.json) (Step 4 `n=400`), [results/lme_m_12_stage0_raw_opus_summary.json](results/lme_m_12_stage0_raw_opus_summary.json) (Stage 0 `n=12`), [results/paper3_benchmark_summary.json](results/paper3_benchmark_summary.json) (legacy `n=30`/`n=70`/Oracle)

This 1-page document defines **what we are trying to prove** with HippoCampy's benchmarks so we never get lost in incremental tweaks.

---

## The 4 Goals

1. **Goal 1 — Prove Campy's graph memory beats Flat-RAG (even at equal capture compute):** Show clear, reproducible accuracy gains over both Message-Only Flat-RAG and Equal-Compute Flat-RAG (`26B` extracted observations, no graph/SPARQL/routing) on the *same* reader, verified under an orthogonal non-Gemma judge.
2. **Goal 2 — Prove Campy + a local workstation model (`gemma4:26b`) matches or beats a Frontier model alone:** Show that a local model backed by Campy rivals a frontier model reading raw full history without Campy — at \$0 API cost, private/local execution, and a fraction of the latency.
3. **Goal 3 — Show how strong Campy + a Frontier model is:** Show that pairing Campy with a frontier reader (`claude-opus-4-8`, medium effort) achieves top-tier accuracy (~90%+) using ~27× fewer prompt tokens than raw full history — and keeps working on **LongMemEval-M (`~1.17M–1.26M` tokens / `466–482` sessions)** where raw full history exceeds standard context windows.
4. **Goal 4 — Make a mobile/edge-class small LLM (~4B–8B, e.g., `gemma4:e4b` / `qwen3:8b`) function like a Frontier model on long-horizon memory:** Prove that a modern on-device/mobile-class model paired with Campy's local Oxigraph graph beats Flat-RAG by double digits on 108k-token memory benchmarks at \$0 API cost.

---

## The 2×2 North Star Scoreboard (LongMemEval-S, ~108k Tokens / ~490 Turns per Question)

We lead with the **strictly held-out `n=70`** (`0` overlap with tuning) alongside the **diagnostic `n=30`** (in-sample, used to diagnose PRs #580–#583):

| Row | System / Arm | Reader | Strictly Held-Out `n=70` | Diagnostic `n=30` (In-Sample) | `multi-session` (`n=30` / `n=70`) | Prompt Tokens / Query | API Cost / Query |
|---|---|---|---:|---:|---:|---:|---:|
| **1** | **Frontier alone** (raw 108k full history, no Campy) | Frontier Opus | — | `70.0%` (`7/10`\*; quota wall at `10/30` attempted) | `3/4`\* / — | ~108,000 | ~\$1.62 |
| **2a** | **Message-Only Flat-RAG** (no KG, 0 LLM capture) | Local `26B` / Opus | `72.9%` (`51/70`) / — | `60.0%` (`18/30`) / `66.7%` (`20/30`; `5/10`\*) | `2/6` / `8/14` | ~4,000 | \$0.00 / ~\$0.06 |
| **2b** | **Equal-Compute Flat-RAG** (`26B` Obs, NO Graph/SPARQL) | Local `gemma4:26b` | `75.7%` (`53/70`) | — | — / `8/14` | ~4,000 | \$0.00 |
| **3** | **Campy + Local 26B** (`main`, PRs #576–#583) | Local `gemma4:26b` | **`84.3%` (`59/70`, `+8.6` vs Eq-Flat, `p=0.0703`)** | **`90.0%` (`27/30`, `p=0.0117`; `8/10`\*)** | `4/6` / **`10/14`** | ~4,000 | **\$0.00** |
| **4** | **Campy + Frontier** (`main`, PRs #576–#583) | Frontier Opus | — | **`90.0%` (`27/30`, `+7/-0`, `p=0.0156` vs Flat Opus)** | **`6/6`** / — | ~4,000 | ~\$0.06 |

*\*Row 1 operational finding: sending raw 108k-token full histories (~1.1M input tokens) exhausted the Claude CLI 5-hour session quota after **10 questions attempted** (`6` `temporal-reasoning` + `4` `multi-session`), of which raw Opus answered **`7/10` (`70.0%`)** correctly (`4/6` temporal, `3/4` multi-session). On those exact 10 questions, **Campy + Local 26B scored `8/10` (\$0)** vs. Flat-RAG + Opus `5/10`. On the same 5-hour quota tier, Campy + Opus answered **85 questions** in Window 1 (`30` LME-S + `55` Oracle) and completed the remaining `45` Oracle questions in Window 2 (`100/100 = 83/100`).*

### Primary Pre-Registered Result — Step 4 LongMemEval-S (`n = 400`, Frozen `d914544f`, `e4b` Capture, `26b` Reader, Orthogonal `claude-sonnet` Judge, 2026-12-17)
- **Arm A (Message-Only Flat-RAG):** `258/400 (64.50%)`
- **Arm B (HippoCampy `e4b` fact-capture stage, graph OFF, advice OFF):** `291/400 (72.75%)` — **`+8.25 pts`** (`+48/-15`, **`p = 3.8×10⁻⁵`**, H4a diagnostic — no pre-registered pass line; 75% of total lift comes from HippoCampy's own capture stage)
- **Arm C (Equal-Compute Flat + `advice_routing` ON, graph OFF):** `297/400 (74.25%)` — **`+1.50 pts`** (`+7/-1`, `p = 0.0703`, H4b directional)
- **Arm D (Full HippoCampy `main`):** **`302/400 (75.50%)`**
  - **H3 (D vs A):** **`+11.00 pts`** (`+57/-13`, **`p < 10⁻⁶`**) — **Confirmed (`p < 0.001`)**
  - **H2 (D vs B):** **`+2.75 pts`** (`+18/-7`, **`p = 0.0433`**) — **Not confirmed (misses pre-registered `p < 0.005`; positive at conventional `p < 0.05`)**
  - **H1 (Pure Graph D vs C):** **`+1.25 pts`** (`+12/-7`, **`p = 0.3593`**) — **Not significant at ~108k tokens** (graph helped `knowledge-update 87.1%→90.3%`, `preference 50.0%→62.5%`, abstention `78.6%→85.7%`, while tying `multi-session 59.3%` and `temporal 68.1%`).

### Key Controls & Supporting Benchmarks
- **LongMemEval-M Stage 0 Raw 1M-Context Frontier Baseline (`n=12`, ~1.34M tokens, orthogonal `claude-sonnet` judge, 2026-12-16):**
  - **Raw ~950k `claude-opus-4-8`** (Claude Code CLI, most recent ~946k input tokens, 2 questions per 5h window): **`2/12 (16.7%)`** (`1/6` when all gold evidence fit in window, `1/6` when truncated) vs. **Campy `main` `9/12 (75.0%, +7/-0, p = 0.0156)`** — triggering §4a (`|net| = 7 ≥ 4`) to lock the upcoming pre-registered main LongMemEval-M run at **`n = 60`**.
- **Earlier Held-Out `n=70` Equal-Compute Ablation (`bbcf01e0`, `26B` capture & reader):**
  - Message-Only Flat-RAG `51/70 (72.9%)` → Equal-Compute Flat-RAG (`26B` Obs, no graph/SPARQL/routing) `53/70 (75.7%, +2.9 pts, p=0.6875)` → **Campy `main` `59/70 (84.3%, +8.6 pts vs Eq-Flat, +7/-1, p=0.0703)`** — **75%** of the total `+11.4 pt` held-out lift comes from the graph/SPARQL/routing layer, not offline `26B` capture compute alone.
- **Orthogonal Non-Gemma Judge (`claude-sonnet`, effort=low, all `140` held-out `n=70` `26B` answers):**
  - Message-Only Flat-RAG `49/70 (70.0%)` → **Campy `main` `55/70 (78.6%, +8.6 pts, +10/-4, p=0.1796)`**; inter-judge agreement vs. `gemma4:26b`: **`95.7%` raw agreement, `Cohen's κ = 0.881`** (disclosing `~2.8 pt` Gemma self-family leniency while confirming ranking and direction).
- **Pooled Exploratory LongMemEval-S (`n=100` = `30` diagnostic + `70` held-out, 0 bytes `campy/` diff):**
  - Flat-RAG `69/100 (69.0%)` → **Campy `main` `86/100 (86.0%, +17.0 pts, +21/-4, p=0.00091)`**.
- **Goal 4 Mobile / Edge-Class Small LLMs (\$0):**
  - **`gemma4:e4b` (9.6 GB):**
    - **Pure On-Device Solo (`e4b` captures AND reads, zero `26B` model!) — Oracle `n=100`:** Flat-RAG `54.0%` / Raw 32k `63.0%` → **Campy Pure `e4b` `72.0%` (`72/100`, `+18.0 pts` vs Flat-RAG, `+22/-4`, `p=0.000534`; exact tie with `26B`-captured `72.0%`, `+6/-6`, `p=1.000`; orthogonal `claude-sonnet` judge: `71.0%`, `97.0%` agreement, `κ=0.926`)**!
    - **Hub-to-Edge (`26B` capture + `e4b` reader):** Strictly held-out LME-S `n=70`: Flat-RAG `58.6% (41/70)` → **Campy `68.6% (48/70, +10.0 pts, p=0.143`, 6/6 cats won/tied)** (pooled `n=100`: `72.0%` vs `58.0%`, `p=0.0066`); Oracle `n=100`: **`72.0%` (`+18.0 pts` vs Flat-RAG, `p=0.00091`; `+9.0 pts` vs Raw 32k, `p=0.078`)**.
  - **`qwen3:8b` (5.2 GB):** Diagnostic LME-S `n=30`: Flat-RAG `46.7%` (Raw overflows 40k ctx) → **Campy `66.7%` (`+20.0 pts`, `+7/-1`, `p=0.070`)**; Oracle `n=100`: Flat-RAG `65.0%` / Raw 32k `75.0%` → **Campy `77.0%` (`+12.0 pts` vs Flat-RAG, `p=0.0227`; `+2.0 pts` vs Raw 32k, `p=0.839`)**.
- **LongMemEval-Oracle (`n=100`):**
  - Local `llama3.1:8b`: Flat-RAG `38.0%` → Raw 32k `45.0%` → Campy `55.0%` (`+17.0`, `+23/-6`, `p=0.0023` vs Flat-RAG; `+10.0`, `+21/-11`, `p=0.110` vs Raw) → Campy `8B → 26B` (`escalate_on_abstention`): **`63.0%`** (`+8.0`, `+9/-1`, `p=0.0215`).
  - Frontier Opus (`n=100` full Oracle, ~6k tokens/q): **Raw Full-History Opus `91.0%` (`91/100`, orthogonal `claude-sonnet` judge)** vs. **Campy + Opus `83.0%` (`83/100`)** — Raw wins `multi-session 22/24 vs 13/24` on short distractor-free 6k histories, while Campy beats Raw on `preference 9/10 vs 7/10` and `user 14/14 vs 13/14` (confirming the ~6k short-history crossover boundary).
- **LongMemEval-M Pilot (`~1.21M` tokens / `~475` sessions per question, stratified `n=12`, `SEED=20261209`, orthogonal `claude-sonnet` judge, captured by 9.6 GB `gemma4:e4b`):**
  - Flat-RAG + Local `26B`: `41.7% (5/12)` (`0/6` hard cats) → **Campy + Local `26B` (\$0): `75.0% (9/12, +33.3 pts, +4/-0, p=0.125)`** (1 Flat-RAG miss `6b7dfb22` was an empty thinking-cap reply).
  - Flat-RAG + Frontier Opus: `50.0% (6/12)` (`0/6` hard cats) → **Campy + Frontier Opus: `75.0% (9/12, +25.0 pts, +3/-0, p=0.250)`**.
  - Flat-RAG + OpenAI `gpt-6-luna`: `50.0% (6/12)` (`0/6` hard cats) → **Campy + OpenAI `gpt-6-luna`: `58.3% (7/12, +8.3 pts, +1/-0, p=1.000)`**.
- **Zero-Cost Escalation (`8B → 26B`, `n = 989` unique questions across 4 benchmarks → `+84 gained / -1 lost`):**
  - **LoCoMo (`n=809`, strict local judge):** `56.5%` → **`64.0%` (`518/809`)** (`+7.5 pts`, `+61/-0`, `p=8.7×10⁻¹⁹`, `18.8%` esc; beats 2B `ND-18b` checker `61.1%` by `+2.9 pts`; no speculative judge rescaling).
  - **DMR (`q50`):** `68.0%` → **`82.0%`** (`+14.0 pts`, `+7/-0`, `p=0.0156`).

---

## Next Runs to Complete the Story

1. **Completed Milestones:** Step 4 Pre-Registered **`n=400` 4-arm LongMemEval-S** (`64.5% → 75.5%`, `p < 10⁻⁶` vs Flat, `p = 0.043` vs Eq-Flat, H1 pure graph `+1.25 pts`, `p = 0.359`), Oracle Raw-Opus `n=100` (`91.0%` vs `83.0%`), Pure On-Device `e4b` Oracle (`72.0%`, `p=0.000534`), and LongMemEval-M Stage 0 (`2/12` raw ~950k Opus vs `9/12` Campy, `p=0.0156`) are now **DONE**.
2. **Pre-Registered LongMemEval-M (`n = 60`, `~1.34M` tokens):** Locked in `learnings/preregistrations/PREREG-lme-m-120.md` (reduced to `n=60` by Stage 0 §4a) to test whether graph traversal lift widens at 10× scale.
3. **Post-Freeze Engineering & External Baselines:** Land `#602/#603` + `campy-benchmarks` PR #48, Handoff Bus Phases 1–3, `#609/#610` (`check_answerable` + certified-node conflict flagging), `#611` (deterministic Pass-2 bridge-entity SPARQL expansion to break the `59.3%` `multi-session` tie), and ≥1 external memory framework baseline (Mem0/Zep/MemOS).
