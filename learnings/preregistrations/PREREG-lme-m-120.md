# Pre-registration: LongMemEval-M 120-question million-token run (Paper 3)

*Drafted by Muse for Neon to commit to `learnings/preregistrations/` with the locked ID file, before Step 4 (LME-S n=400) results are read.*

**Provenance.** Sections 3 to 5 below are copied unchanged from PLAN.md rev 2 (sha256 `11a9dd5003892f31e2584fc52c5acf77c6187ab9376f292a2ba6939e0f943742`, last written 2026-12-15 04:25 UTC, i.e. 2026-12-14 9:25 PM America/Denver). That is before the first Stage 0 raw answer was produced, so the Stage 0 decision rule in §4a was fixed before any Stage 0 answer was read.

**Locked IDs.** [`lme_m_120_ids.json`](lme_m_120_ids.json) (`n = 120`, SHA-256: `c28f4f158d2497262dedf356b337e656f27b50eb7995b3d6416add6b3b7566fd`), produced by:

```
lme_m_prep.py select --prereg learnings/preregistrations/lme_s_400_ids.json --data longmemeval_m_cleaned.json --out lme_m_120_ids.json
```

## Amendments recorded before the main run (Dec 14, 2026)

1. **Raw arm runtime.** Stage 0 runs the raw arm through the Claude Code CLI on a subscription, not the Batch API: `claude -p --model opus --effort medium --strict-mcp-config --setting-sources ""`. Prompts end with the question date and question after the full history. Measured input on two Stage 0 prompts: 952,265 and 940,502 tokens, no compaction. The main run uses the same runtime unless amended here before it starts.
2. **Window.** Recency truncation targets the most recent ~950k measured tokens (PLAN said ~900k by chars/4 estimate). Evidence-in-window is recorded per question, as planned.
3. **Configuration drift in Stage 0.** Q3 and Q4 ran with a user plugin's text in the CLI system prompt; Q5 onward ran with `--setting-sources ""`. Q3 and Q4 are re-run under the clean setting, and only the clean answers count. The plugin-run answers are kept and reported as a footnote.
4. **Scoring.** Answers are scored from the full saved reply by the pre-registered judge, never from console previews.

---

## 3. Design

### 3.0 Run sequence

| Step | When | What | Cost | Mac GPU |
|---|---|---|---|---|
| Lock | Now, before Step 4 results are read | `select` → locked 120-ID file + sha256 + prereg doc (§3–§5, §4a) | $0 | none |
| Stage 0 | Now (API only) | `stats --pilot` → `raw --pilot` → `raw_arm_api.py --count` → `--build` → `--submit --yes-spend` → judge → `stage0_decide.py` | ~$28 Batch / ~$55 standard | none |
| Main run | After Step 4 ends and #602/#603 + Bus Phases 1–3 land | `d914544f` worktree; base ingest, e4b capture in run order, then all arms | ~$355 Batch at n = 120, ~$180 at n = 60 | 7.5–15 days |

Stage 0 sits outside the main test: its 12 IDs are not in the 120, and it never enters H1–H3. It tells us three things before the big spend: how much of each M history the 900k window keeps in real tokens, how often the evidence survives, and roughly how raw compares with the pilot's Campy + Opus answers (75%, 9/12).

### 3.1 Data
- **LongMemEval-M cleaned** (`longmemeval_m_cleaned.json`, 2.5 GB). Real noise comes built in: about 475 sessions per question, mostly unrelated filler sessions. No synthetic generator is needed for the main claim, and a standard benchmark is more credible to reviewers than one we built.
- LongMemEval's S, M and Oracle files share the same 500 question IDs and gold evidence sessions; only the amount of filler differs. So one question can be asked at three history lengths.

### 3.2 Sample
- **n = 120, 20 per category**, drawn with seed `20261214` from the 400 Step 4 IDs minus the 6 pilot IDs. Run order interleaves categories, so the first 60 make a balanced interim sample. `single-session-preference` has only 16 in the 400 (possibly fewer after pilot removal), and any shortfall goes to the other categories (`lme_m_prep.py select` does this).
- Why the Step 4 IDs: every one of the 500 questions has now been used on LME-S. These 400 are the only ones never used for tuning, and their S stores (e4b capture, same commit) already exist from Step 4.
- Keep the 12 pilot IDs out and report the pilot separately.

### 3.3 Arms on LME-M (all 120)
| Arm | Store / input | Reader | Role |
|---|---|---|---|
| M1 Campy `d914544f` | `stores_campy_e4b/<qid>` | Opus 4.8 (CLI, effort medium) | **primary** |
| M2 Raw, recent window | Most recent whole sessions fitting **~900k real tokens**, date order, same `cite` system prompt as the Oracle raw arm | Opus 4.8 (API, adaptive thinking, effort medium) | **primary comparator** |
| M3 Flat-RAG | `stores_base/<qid>`, all graph/obs flags off | Opus 4.8 | primary comparator (replicates the pilot) |
| M4 Campy | same as M1 | gemma4:26b ($0) | secondary |
| M5 Flat-RAG | same as M3 | gemma4:26b | secondary |
| M6 Raw, recent 128k | same as M2 at 128k | Opus 4.8 (API) | secondary ("typical window" deployment) |
| M7 Equal-compute Flat-RAG | `stores_campy_e4b`, graph off (Step 4 Arm B flags) | Opus 4.8 | secondary, cheap (no new capture) |
| M8 Mem0 OSS (optional) | Mem0 with e4b as its extractor, n=30 subset | Opus 4.8 | **DJ decision**: roughly 90 h more capture if Mem0 extracts at Campy's speed (unmeasured) |

Recency truncation is the pre-registered raw policy because it's what a deployed chat app does. For every raw prompt the script records whether **all evidence sessions survived the cut**, so raw misses can be split into "evidence cut off" and "evidence present but missed". That split is the most useful diagnostic for the paper.

### 3.4 Length curve on the same 120 IDs (Opus reader)
| Length | Raw Opus | Campy + Opus | Extra capture |
|---|---|---|---|
| Oracle ~6k | full history | Oracle stores | about 120 small captures (minutes each, not yet measured) |
| S ~115k | full history (fits) | **Step 4's e4b stores**, answer only | none, if Step 4 kept its stores |
| M ~1.2M | M2 (900k window) | M1 | the main 120 |
| *Optional* 250k / 500k | full | new stores | `lme_m_prep.py ladder` builds nested histories that keep every evidence session. About 1.8 h of capture per question, so only on a 36-question subset if it's wanted |

This gives Paper 3 one figure: accuracy against history length, for raw and Campy, on the same questions.

### 3.5 Judging
Unchanged from Step 4: the orthogonal `claude-sonnet` judge (effort low, official type-specific prompt) is primary, and gemma4:26b is the secondary judge with agreement and κ reported. Every arm at every length uses the same judge.

## 4. Hypotheses and success criteria (pre-register all of them; report every result)

Exact two-sided McNemar on the primary judge throughout. Holm correction across H1 and H2 at α = 0.05 overall.

- **H1 (pivotal), M1 vs M2 on LME-M.** Two pre-declared readings:
  - *Superiority:* M1 > M2 with Holm-adjusted p < 0.05.
  - *Non-inferiority:* the 95% CI lower bound of the paired difference (M1 − M2) is above −5 points. Report it with input tokens and dollars per question.
  - If neither holds and M2 > M1 significantly, the paper states that raw 1M-context reading beats Campy at this length.
- **H2, M1 vs M3:** replicates the pilot with power.
- **H3 (crossover, secondary):** per question, (M1 correct − raw correct) at M minus the same difference at Oracle. Mean > 0, one-sided sign test p < 0.05.
- **Secondary, descriptive:** each category; raw accuracy split by evidence-in-window; M4 vs M2 (a $0 local reader against a frontier model reading 900k tokens); M6; M7; tokens, dollars and latency per question; empty-answer counts per arm.

**Interim look at n = 60 (Haybittle–Peto):** stop early for efficacy only if H1-superiority and H2 both reach p < 0.001. There is no futility stop; otherwise run to 120 at the nominal levels.

### 4a. Stage 0 decision rule (fix this in the prereg before any Stage 0 answer is read)

On the 12 pilot questions, count Campy-only wins (Campy + Opus right, raw wrong) and raw-only wins (the reverse). `net` = Campy-only − raw-only.

- **|net| ≥ 4 (a gap of about 33 points or more, either way):** the gap is clear. The main run's sample is fixed at **n = 60**, analysed once at the nominal levels with no interim.
- **|net| ≤ 3:** the gap is small or unclear. The main run goes to **n = 120** with the Haybittle–Peto interim at 60.

This choice of n can't inflate false positives, because it depends only on the 12 pilot questions, which are separate from the 120. Stage 0 is a planning signal, not a result: even 4/0 is only p = 0.125 on 12 questions. Report it as descriptive, next to the pilot. Judge the raw answers with the same Sonnet judge and prompt the pilot used, so the comparison with the pilot's graded Campy answers is like for like. `stage0_decide.py` applies the rule and splits raw misses into "evidence cut" and "evidence present".

## 5. Why n = 120

Simulated power of exact McNemar (`power.py`, 4,000 runs each), where "gain" is the share of questions Campy gets right and the comparator gets wrong, and "loss" the reverse:

| Effect | n=60 | n=90 | n=120 | n=150 |
|---|---|---|---|---|
| +23 pts (gain 25%, loss 2%), about the pilot's Campy-vs-Flat gap, α=.025 | 0.93 | 0.99 | 1.00 | 1.00 |
| +15 pts (20% / 5%), α=.025 | 0.48 | 0.70 | **0.85** | 0.93 |
| +10 pts (15% / 5%), α=.025 | 0.22 | 0.37 | 0.53 | 0.67 |

H2 (vs Flat-RAG) is well powered even at 60. H1 (vs raw at 900k) is the unknown; it may well be a small gap. n = 120 detects +15 points with 85% power, and the non-inferiority reading covers the small-gap case. Going past 120 costs about 3 h of capture per question for little gain at this stage.

On Neon's suggestion to cap at 60: n = 60 is well powered for a gap like the pilot's (+23 points, 0.93), but only 0.48 for +15. That's why §4a lets Stage 0 decide. A clear gap on the 12 makes 60 enough; a small one needs 120, or a null result at 60 would say little.

