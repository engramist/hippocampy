# Benchmark North Star — The 4 Goals

*Last updated: 2026-12-07 (`main` @ `fe8c60eb`, including PRs #576, #580, #581 `vector_concept_resolution`, #583 `advice_routing`)*  
*Full technical report:* [papers/paper3-campy-memory-benchmark-report.md](papers/paper3-campy-memory-benchmark-report.md)

This 1-page document defines **what we are trying to prove** with HippoCampy's benchmarks so we never get lost in incremental tweaks.

---

## The 4 Goals

1. **Goal 1 — Prove Campy's graph memory beats Flat-RAG:** Show clear, reproducible accuracy gains over stripped flat vector/FTS RAG on the *same* reader, especially on multi-session aggregation, temporal reasoning, and state updates.
2. **Goal 2 — Prove Campy + a local workstation model (`gemma4:26b`) matches or beats a Frontier model alone:** Show that a local model backed by Campy rivals a frontier model reading raw full history without Campy — at \$0 API cost, private/local execution, and a fraction of the latency.
3. **Goal 3 — Show how strong Campy + a Frontier model is:** Show that pairing Campy with a frontier reader (`claude-opus-4-8`, medium effort) achieves top-tier accuracy (~90%+) using ~20×–30× fewer prompt tokens than raw full history — and keeps working on **LongMemEval-M (~1.2M–1.5M tokens / 500 sessions)** where raw full history cannot even fit in context.
4. **Goal 4 — Make a mobile/edge-class small LLM (~4B–8B, e.g., `gemma4:e4b` / `qwen3:8b` / `gemma4:e2b`) function like a Frontier model on long-horizon memory:** Stop optimizing around 2-year-old `llama3.1:8b` quirks and prove that a modern on-device/mobile-class model paired with Campy's local Oxigraph graph matches or beats a Frontier model alone on 108k-token memory benchmarks at \$0 API cost — a standalone, publishable paper thesis.

---

## The 2×2 North Star Scoreboard (LongMemEval-S, `n=30`, ~108k tokens)

| Row | System / Arm | Reader | Accuracy | `multi-session` | `knowledge-update` | `single-session-user` | Prompt Tokens / Query | API Cost / Query |
|---|---|---|---:|---:|---:|---:|---:|---:|
| **1** | **Frontier alone** (raw 108k full history, no Campy) | Frontier Opus | `70.0%` (`7/10`\*; hit 429/quota wall at 10/30) | `3/4`\* | *quota* | *quota* | ~108,000 | ~\$1.62 |
| **2** | **Flat-RAG + Local 26B / Frontier** (`main` profile, no KG) | Local `26B` / Frontier Opus | `60.0%` (`18/30`) / `66.7%` (`20/30`; `5/10`\* on Row 1's 10) | `2/6` (`33%`) | `5/5` (`100%`) | `4/5` (`80%`) | ~4,000 | \$0.00 / ~\$0.06 |
| **3** | **Campy + Local 26B** (`main` @ `7f704259`) | Local `gemma4:26b` | **`90.0%` (`27/30`, `p=0.0117` vs Flat-RAG 26B; `8/10`\* on Row 1's 10)** | `4/6` (`67%`†) | **`5/5` (`100%`)** | **`5/5` (`100%`)** | ~4,000 | **\$0.00** |
| **4** | **Campy + Frontier** (`main` @ `0e9bbaeb`) | Frontier Opus | **`90.0%` (`27/30`, `+7/-0`, `p=0.0156` vs Flat-RAG Opus)** | **`6/6` (`100%`)** | **`5/5` (`100%`)** | **`5/5` (`100%`)** | ~4,000 | ~\$0.06 |

*\*Row 1 operational finding (2026-12-05): sending raw 108k-token full histories (~1.1M input tokens) exhausted the Claude CLI session quota after just **10 questions** (`6/6` `temporal-reasoning` + `4/6` `multi-session`), whereas Campy + Opus answered 85 questions (30 LongMemEval-S + 55 Oracle) on the same quota tier (~27× fewer input tokens). On the exact 10 hardest questions completed by Row 1, **Campy + Local 26B (`main` @ `7f704259`) now scores `8/10` (\$0)** — surpassing raw Opus 108k (`7/10`) and Flat-RAG + Opus (`5/10`).*  
*†Row 3 category breakdown on single-commit `main` @ `7f704259`: `knowledge-update 5/5 (100%)`, `single-session-user 5/5 (100%)`, `single-session-assistant 4/4 (100%)`, `single-session-preference 4/4 (100%)`, `temporal-reasoning 5/6 (83.3%)`, `multi-session 4/6 (66.7%; 1 of the 2 misses was `edced276` hitting `gemma4:26b`'s 8,192 thinking-token cap)`.*

### Supporting Benchmarks (Current Standing — 2026-12-08)
- **Full LongMemEval-S (`n=100`, ~108k tokens, local `gemma4:26b`, \$0):**
  - Strictly held-out `n=70` (`0` overlap): Flat-RAG `72.9%` (`51/70`) → **Campy `main` `84.3%` (`59/70`, `+11.4 pts`, `+11/-3`, `p=0.057`)** — beats/ties Flat-RAG in **6/6 categories**.
  - **Combined `n=100`:** Flat-RAG `69.0%` (`69/100`) → **Campy `main` `86.0%` (`86/100`, `+17.0 pts`, `+21/-4`, `p=0.00091`)**.
- **Goal 4 Mobile / Edge-Class Small LLMs (Controlled Paired Evaluation, `main` @ `229f75db`, \$0):**
  - **`gemma4:e4b` (9.6 GB, asymmetric 26B capture):** Full LME-S `n=100` Flat-RAG `58.0%` (`58/100`) → **Campy `72.0%` (`72/100`, `+14.0 pts`, `+19/-5`, `p=0.0066`; held-out `n=70`: `68.6%` vs `58.6%`, 6/6 categories won/tied)**; Oracle `n=100` Flat-RAG `54.0%` / Raw 32k `63.0%` → **Campy `72.0%` (`+18.0 pts` vs Flat-RAG, `p=0.00091`; `+9.0 pts` vs Raw 32k, `p=0.078`)**.
  - **`qwen3:8b` (5.2 GB):** LME-S `n=30` Flat-RAG `46.7%` (Raw overflows 40k ctx) → **Campy `66.7%` (`+20.0 pts`, `+7/-1`, `p=0.070`)**; Oracle `n=100` Flat-RAG `65.0%` / Raw 32k `75.0%` → **Campy `77.0%` (`+12.0 pts` vs Flat-RAG, `p=0.0227`; `+2.0 pts` vs Raw 32k, `p=0.839`)**.
- **LongMemEval-Oracle (`n=100`):**
  - Local `8B`: `flat_rag` `38.0%` → `full_history_raw` `45.0%` → Campy `55.0%` (`+17.0` vs `flat_rag`, `p=0.0023`) → Campy `8B → 26B` (`escalate_on_abstention`): **`63.0%`** (`+8.0`, `p=0.0215`).
  - Frontier Opus (`n=100` full Oracle, `main`): `8B` `55.0%` → **Campy + Opus `83.0%` (`83/100`, `+28 pts`)** — `single-session-user` **`100%` (`14/14`)**, `single-session-assistant` **`100%` (`12/12`)**, `single-session-preference` **`90%` (`9/10`)**, `temporal-reasoning` **`87.5%` (`21/24`)**, `knowledge-update` **`87.5%` (`14/16`)**.
- **LoCoMo (`n=809`, strict local judge):** Local `8B` `56.5%` → **Campy `8B → 26B` (`escalate_on_abstention`) `64.0%`** (`+7.5 pts`, `+61/-0`, `p=8.7×10⁻¹⁹`, `18.8%` esc; corresponds to ~`78–80%` on Mem0/Zep's published lenient judge).
- **DMR (`q50`):** Oct 2026 baseline `62.0%` → `main` `8B` `68.0%` → **Campy `8B → 26B` `82.0%`** (`+14.0 pts`, `+7/-0`, `p=0.0156`). *(Mostly saturated for frontier models; kept as a regression sanity check.)*

---

## Next Runs to Complete the Story

1. **Row 1 control (Goal 2):** Run Frontier Opus on raw 108k full history (no Campy) for the same 30 LongMemEval-S questions to complete the 2×2 table.
2. **Statistical power (Goal 1):** Scale the `Campy vs. Flat-RAG` LongMemEval-S Opus comparison from `n=30` to `n=100` so the `+13.3 pt` lead clears `p < 0.01`.
3. **Finish Oracle `n=100` with Opus (Goal 3):** Complete the remaining 45 easier Oracle questions (`single-session-user`, `single-session-assistant`, `single-session-preference`) for the full 100-question frontier number.
4. **LongMemEval-M (~1.5M tokens / 500 sessions, Goal 3):** Run a stratified slice where raw full history overflows frontier context windows and Campy + Frontier keeps answering in ~4k tokens.
