# Attempted: Deterministic `HAS_ACTION` Enrichment + `graph_facts_action_roles` (PR #533)

- **Date:** 2026-11-29
- **PR:** [#533](https://github.com/engramist/hippocampy/pull/533) (closed, not merged)
- **Git Archive Tag:** `archive/pr-533-action-roles` (`git show archive/pr-533-action-roles`)
- **Gate Run:** `task-948` (`pv2taw` / `pv2tawc5`)
- **Verdict:** **KILLED** on end-to-end LoCoMo 809 (`60.7%` vs. `b18on` `61.1%` kill line `<= 0`, and `-6` vs. standing best `pv2twhen` `61.4%`).

## 1. What We Tried & Why
After Pilot v2 Entity-Resolved Capture (`#532`), Evergreen SKOS Taxonomy (`#530`), Specificity-First `selective_objects` (`#529`), and `dated`-only `graph_facts` (`#531`) lifted pure-SPARQL Step Q hits to `294/809` (`36.3%`) and set a new E2E all-time high (`61.4% / 497/809`), we asked whether **deterministic, zero-GPU `HAS_ACTION` edges** plus expanded `altLabels v2` (article-stripping, preposition-head extraction, gerund stemming, and WordNet synonyms) could push pure-SPARQL recall near `50%` and lift end-to-end QA accuracy further.

## 2. How It Worked
- Added `campy/brain/temporal_lobe/observations/action_roles.py` behind `[observations] action_roles_deterministic = false` (`CAMPY_ACTION_ROLES_DETERMINISTIC=1`).
- Used spaCy dependency parsing + WordNet verb/event nominalization to deterministically link Observations to canonical action Concepts via `campy:HAS_ACTION` (`1,626` observations linked across all 5 LoCoMo stores on CPU at `$0` GPU cost).
- Added `[retrieval] graph_facts_action_roles = false` (`CAMPY_GRAPH_FACTS_ACTION_ROLES=1`) so `query_hits` and `graph_facts` could traverse `HAS_ACTION` alongside `HAS_OBJECT`.
- Fixed WordNet import path to `campy.brain.temporal_lobe.lexicon.wordnet`; all CI checks passed.

## 3. Exact Gate Results (`task-948`, all 5 LoCoMo stores, `n=809` + `222` Cat-5)

| Metric | `b18on` (Control) | `pv2twhen` (Standing Best) | `pv2taw` (PR #533) | Delta vs. `pv2twhen` |
|---|---:|---:|---:|---:|
| Pure-SPARQL Step Q `HIT` (`n=809`) | `111` (`13.7%`) | `294` (`36.3%`) | **`403` (`49.8%`, `3.63×`)** | **`+109`** |
| **Overall 809 Accuracy** | `61.1%` (`494`) | **`61.4%` (`497`)** | `60.7%` (`491`) | **`-0.74 pts` (`-6`)** |
| Cat-1 Multi-Hop (`n=153`) | `29.4%` (`45`) | `33.3%` (`51`) | `33.3%` (`51`) | `+0` |
| Cat-2 Temporal (`n=171`) | `66.1%` (`113`) | **`69.6%` (`119`)** | `68.4%` (`117`) | `-2` |
| Cat-3 Open-Domain (`n=51`) | `39.2%` (`20`) | `39.2%` (`20`) | `39.2%` (`20`) | `+0` |
| Cat-4 Single-Hop (`n=434`) | `72.8%` (`316`) | `70.7%` (`307`) | `69.8%` (`303`) | `-4` |
| Cat-5 Abstention (`n=222`) | `73.0%` (`162`) | `78.4%` (`174`) | `78.4%` (`174`) | `+0` |
| `graph_facts` fired (`when`) | — | `136` (`80.1%` acc) | `142` (`78.2%` acc) | `+6` fired, `-1.9 pts` acc |

## 4. Why It Was Rejected
1. **Hit the pre-registered kill line (`-0.37 pts <= 0` vs. `b18on`)** and regressed `-6` questions against our standing best arm (`pv2twhen`, `61.4%`).
2. **Precision vs. Recall tradeoff on an 8B reader:** Broader verb/altLabel matches lifted pure-SPARQL recall by `+109` hits (`49.8%`), but the extra looser rows slightly diluted precision inside `[computed: dated]` (`80.1% -> 78.2%`, `-2` Temporal) and `graph_vote_turns` (`-4` Single-Hop).

## 5. Revival Conditions
Consider reviving from `git checkout -b revive/action-roles archive/pr-533-action-roles` only if:
- We add a **precision gate / action-only fallback** (only fire `HAS_ACTION` when `HAS_OBJECT` returns 0 rows, rather than unioning broadly), **or**
- We evaluate with a stronger default reader (>8B) that does not abstain or get distracted by extra candidate rows.
