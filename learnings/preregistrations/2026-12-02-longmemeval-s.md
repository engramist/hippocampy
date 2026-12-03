# Pre-Registration: LongMemEval-S Three-Arm Confirmatory Evaluation

**Date:** 2026-12-02  
**Status:** Pre-registered BEFORE executing any LongMemEval-S arm (`0/30` questions run at commit time)  
**Motivation:** Paper 1 (`learnings/papers/paper1-kg-memory-postmortem.md`, §5.2) reported a *post-hoc exploratory* split of LongMemEval-Oracle (n=100) by haystack length showing that true Full-History led on short histories (<4.7k tokens, 78.8% vs. 69.7%, p=0.508), whereas 26B entity-resolved capture dominated on the longest third (7.1k–21.8k tokens, **60.6% vs. 24.2%, 13–1, p=0.0018**). This protocol pre-registers a confirmatory test on **LongMemEval-S** (~115k–128k-token histories, ~490 turns/question).

---

## 1. Sample & Stratification (Locked Before Execution)
- **Dataset:** `longmemeval_s_cleaned.json` (500 questions)
- **Sample size:** `n = 30` (14,688 total turns; mean 489.6 turns/question)
- **Random seed:** `20261202` (sorted by `question_id` within each type, then `random.Random(20261202).shuffle`)
- **Stratified quotas:**
  - `temporal-reasoning`: 6
  - `multi-session`: 6
  - `knowledge-update`: 5
  - `single-session-user`: 5
  - `single-session-assistant`: 4
  - `single-session-preference`: 4

### Pre-Declared Length Tertiles (Estimated Tokens = `chars // 4`)
- **Tertile 1 (115,636–121,207 tok, n=10):** `60472f9c`, `7e974930`, `9a707b81`, `8cf4d046`, `69fee5aa`, `ad7109d1`, `58ef2f1c`, `19b5f2b3`, `2698e78f_abs`, `edced276`
- **Tertile 2 (121,609–123,876 tok, n=10):** `e6041065`, `f8c5f88b`, `0e5e2d1a`, `65240037`, `16c90bf4`, `1cea1afa`, `06878be2`, `eaca4986`, `9aaed6a3`, `gpt4_b5700ca0`
- **Tertile 3 (124,196–127,455 tok, n=10):** `0a34ad58`, `bc8a6e93_abs`, `1da05512`, `gpt4_93159ced`, `eeda8a6d`, `71315a70`, `gpt4_7de946e7`, `gpt4_7bc6cf22`, `0edc2aef`, `gpt4_88806d6e`

---

## 2. Three Arms (Identical Reader & Official Judge)
Every arm uses the **exact same `ollama/llama3.1:8b` reader** (`temperature=0.0`) and **official LongMemEval type-specific `ollama/gemma4:26b` judge**:

1. **`flat_rag`:** `CAMPY_PROFILE=main`, Observations and graph linking OFF, vector + FTS + window cross-encoder reranking ON. `config_env` logged on every record.
2. **`full_history_raw`:** Raw haystack sessions in chronological order, both `user` and `assistant` roles, **zero** `?` turns filtered, passed directly to `llama3.1:8b` with `num_ctx=131072` (128k context). Every record logs `turns_included`, `haystack_est_tokens`, and Ollama's `prompt_eval_count` so truncation is directly auditable.
3. **`gf_26b`:** `gemma4:26b` 3-turn entity-resolved capture + Evergreen Taxonomy (`CAMPY_PROFILE=principled`, `graph_facts` OFF — matching Paper 1's best arm). Resumable per question via `.captured.json`.

---

## 3. Pre-Declared Hypotheses & Decision Rules
- **H1 (Primary):** `gf_26b` outperforms `full_history_raw` on LongMemEval-S (`n=30`), tested by two-sided exact McNemar's test (α = 0.05).
- **H2 (Secondary):** `gf_26b` outperforms `flat_rag` on LongMemEval-S (`n=30`), tested by two-sided exact McNemar's test (α = 0.05).
- **H3 (Tertile Consistency):** Because all 30 LongMemEval-S histories exceed 115k tokens (well above the ~7k exploratory crossover), `gf_26b` is predicted to outperform `full_history_raw` in all three pre-declared tertiles.

## 4. Reporting Commitment
All three arms, including any Ollama truncation events, timeout errors, or null/negative results, will be reported verbatim in `learnings/results/lme_s_30_summary.json` via `scripts/eval_longmemeval_s.py`.
