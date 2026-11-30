# Attempted (Archived / Rejected Experiments)

This folder documents experiments, PRs, and levers that were built, measured against pre-registered pass/kill lines, and **rejected or archived** rather than merged into `main`.

## Conventions
- **No dead `.py` files here.** Source code for archived PRs is preserved permanently via a git tag (`archive/pr-<number>-<slug>`) so it never breaks imports, linters, or security scanners, and can be inspected or revived anytime with `git show archive/pr-<number>-<slug>`.
- Every file in this folder is linked from its corresponding trial entry in [`../lessons-learned.md`](../lessons-learned.md).
- Each post-mortem records: **What we tried**, **Archive pointer** (PR + git tag + commit), **How it worked**, **Exact gate results**, **Why it was rejected**, and **Revival conditions**.

## Index

| Experiment | PR / Tag | Headline Metric | Verdict | Post-Mortem |
|---|---|---|---|---|
| Deterministic `HAS_ACTION` enrichment + `graph_facts_action_roles` | PR #533 / `archive/pr-533-action-roles` | Pure-SPARQL Step Q `403/809` (`49.8%`, `3.63×`), E2E `60.7%` (`-0.37` vs `b18on`, `-0.74` vs `pv2twhen`) | Killed on `when` E2E | [pr-533-deterministic-action-roles.md](pr-533-deterministic-action-roles.md) |
