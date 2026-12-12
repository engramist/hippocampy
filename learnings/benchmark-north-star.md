# Benchmark North Star — The 4 Goals

*Last updated: 2026-12-11 (`main` @ `6e83ccb9`, including PRs #576–#597 + LongMemEval-M `n=12`)*  
*Full technical report (Round 2 Claude Opus Review: **ACCEPT** for arXiv / practitioner whitepaper):* [papers/paper3-campy-memory-benchmark-report.md](papers/paper3-campy-memory-benchmark-report.md)  
*Auditable JSON artifact (schema v2.0):* [results/paper3_benchmark_summary.json](results/paper3_benchmark_summary.json)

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

### Key Peer-Review Controls & Supporting Benchmarks (2026-12-09)
- **Equal-Compute Flat-RAG Ablation (Strictly Held-Out `n=70`, Local `26B`):**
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

1. **Venue-Grade Held-Out Power (`n=70 → n=200`, Goal 1):** Expand strictly unseen LongMemEval-S by `+130` new conversations (`0` overlap) so the held-out graph lift clears `p < 0.005` under both Gemma and orthogonal Claude judges.
2. **External Framework Baselines & Row 1 Completion:** Run ≥1 external memory system (Mem0/Zep/MemOS) under the exact same judge, and complete Row 1's remaining 20 raw-108k Opus questions across future quota windows.
3. **Completed Milestones:** Pure On-Device Mobile Capture (`gemma4:e4b` solo Oracle `n=100` = **`72.0%`**, `p=0.000534`, `κ=0.926`, PR #595) and **LongMemEval-M `~1.21M` tokens (`n=12`)** (**`75.0%`** on both `26B` and `Opus` vs `41.7%`/`50.0%` Flat-RAG, `+4/-0` & `+3/-0`) are now **DONE**.
