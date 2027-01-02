# AGENTS.md

This file gives agent-neutral guidance for Codex and other coding agents working in this repository.

## Principles

<!-- principles:begin (copy of PRINCIPLES.md; edit that file) -->
These bind every agent working here. If a change cannot say which principle it serves, stop and ask.

1. **The benchmark score is the measure.** Every change to retrieval or answering names its target and reports its gate result on the published metric (LoCoMo categories 1-4, LongMemEval overall, DMR accuracy). Receipts and paperwork are not progress.
2. **Graph first.** The graph store (Oxigraph today) is the single source of truth; no shadow stores (the detailed rule is under Sources Of Truth). The graph holds the knowledge, and answers that can be computed from it (count, sum, latest, list, exists, before/after) are computed by a query anchored on the subject; Python never counts, filters or joins what a query could. Load `skills/campy-graph/SKILL.md` before capture, retrieval or answering work.
3. **The model advises; rules decide.** Retrieved evidence stays linked to its source turn; anything a model writes into memory is a candidate until a rule or an independent source confirms it.
4. **Generalise, don't memorise.** No rule fitted to one benchmark question or dataset; a fix names the general construction and must hold on held-out conversations.
5. **Fix the structure, not the wording.** Prefer retrieval and structural changes over prompt rewording; wording changes swing results by noise alone.
6. **Measure correctly before believing.** Every result records what ran (commits, flags, prompts); doubt the scorer and the answer key before the pipeline.
7. **Subjects are the backbone.** Every fact hangs off its subject entity by a typed relation to an object entity, or is flagged unanchored. If an answer needs an edge that capture does not write, fix capture first; never approximate the missing edge in Python.

### Signs of drift

- A week of commits with no gate result.
- New docs, receipts or process files that no score depends on.
- A fix that matches one question rather than a general construction.
- Prompt rewording as the main change.
- Persistent data held outside the graph.
- Answer logic in Python over text or rows that a graph query could compute.
- A gate that holds too few of the lever's target questions to see it move.
- A PR that cannot say which principle it serves.

Run `python scripts/drift_report.py` to check for these; CI (`pr-score-effect`) requires a `## Score effect` section on PRs that touch retrieval, answering or config code.

### Architectural north star (three jointly essential pillars)

1. **Write-side consolidation (2.5D HBM milestone):** Campy's own fact-capture stage into Oxigraph — not a non-Campy baseline — drives today's main lift (`+8.25` of `+11.0 pts` vs. message-only RAG on `n=400`; still off by default pending work-chat recall).
2. **Memory baked into logic (graph as control plane — target, not yet proven):** Move past a prompt-bus filing cabinet so Oxigraph itself computes supersession, time/counts, valence reflexes, and intent-vs-code drift at zero LLM tokens, escalating only the uncertain band along a System 1 ↔ System 2 spectrum.
3. **Coordinated local agent teams (Handoff Bus — gate untested):** Small local models sharing one auditable graph and handing work to each other so runs compound rather than starting from zero.
<!-- principles:end -->

## Sources Of Truth

Read `docs/ARCHITECTURE.md` before making architecture, schema, retrieval, capture, or daemon behavior changes.
Read `docs/ecosystem-rules.md` before changing package boundaries or persistence behavior.
Use `docs/codebase-anatomy.md` when you need the target region for new code, and `docs/codebase-anatomy-refactor-plan.md` when you need migration context.

The graph store (Oxigraph today) is the single source of truth for persistent memory state; `vectors.db` is an index, not a store. Do not introduce shadow stores for durable agent state; in-memory structures are allowed only as caches over graph-backed state.

Before any capture, retrieval, bundle-assembly or answering card, load `skills/campy-graph/SKILL.md`: answers that a graph query can compute are computed by a query anchored on the subject entity, not in Python.

## Memory Usage Policy

Use `plugin/skills/recall/SKILL.md` as the canonical policy for when to recall Campy memory (dev-only: `skills/campy-memory/SKILL.md`). The short version: do not recall on every turn; recall only when a decision needs durable memory, and keep returned context compact.

If you are unsure whether recall is warranted, call `memory_decision` first. It recommends the next recall tool without retrieving memory itself.

## Heterogeneous Retrieval (B249–B254)

For multi-entity or broad context queries, use `compile_context` instead of making multiple individual recall calls. It assembles a `ContextBundle` from exact facts, semantic search, graph traversals, tabular data, and wiki summaries — pre-compressed to your token budget and formatted for your agent type.

`memory_decision` automatically routes to `compile_context` when it detects multi-entity queries. You can also call it directly with a `token_budget` and optional `output_format` (generic, claude_code, codex, claude_desktop, chatgpt_desktop, arc).

Tabular data (CSV, XLSX, TSV) ingested via `ingest_document` is stored in per-dataset SQLite files with metadata and extracted facts in the graph store. The bundle compiler includes relevant tabular data when assembling context.

## Augmented Inference (B289)

Use `ask` when you want a synthesized, memory-grounded answer in one call. It augments the query with graph-native memory, compresses the bundle through four pluggable compressors (`StructuredDataCompressor`, `LLMCompressor`, `ASTCodeCompressor`, `GraphBundleCompressor`), calls the LLM, and captures the result via `notify_turn`.

Tool selection guide:
- **Raw fact lookup** → `current_truth`
- **Assembled context bundle** → `compile_context`
- **Synthesized answer from memory** → `ask`

Human CLI: `campy ask "question"` (supports `--session`, `--budget`).

## Context Window Integration (Layer Cake)

Campy uses a 4-layer architecture to inject graph knowledge into agent context windows without requiring explicit tool calls:

1. **File Bridge** — `CONTEXT.md` and ADR files generated in project directories from graph state. Agents read these as regular files.
2. **Associative Hooks** — Trigger manifest compiled from Procedure/Lesson nodes. Claude Code hooks inject matching context before/after tool calls. Other agents get equivalent system prompt guidance.
3. **Anticipatory Engine** — GCL Step 4b auto-discovers trigger bindings during ingestion. Error/action patterns in messages trigger vector search against stored Lessons/Procedures; matches get auto-bound triggers.
4. **Process Skills** — Campy-native skills for deliberate deep retrieval.

Key modules: `campy/brain/thalamus/file_bridge.py`, `campy/brain/thalamus/trigger_manifest.py`, `campy/brain/temporal_lobe/loop/step4b_associative.py`.
CLI: `campy context regen`, `campy trigger add|list|remove|compile`.
Design spec: `docs/superpowers/specs/2026-05-22-context-window-integration-design.md`.

## Activity Indicator

Use the Campy activity feed to verify live memory behavior:

```bash
.venv/bin/campy activity --follow
```

This tails `~/.campy/activity.log`, the compact operator-facing feed for:

- memory writes
- recall calls
- durable capture scans
- daemon lifecycle state
- tool success/error status

The activity feed redacts full prompt and assistant-response bodies. It may include operational metadata such as source client, role, session, character counts, recall query previews, and status. Use `~/.campy/daemon.log` only when debugging failures, launchd issues, or stack traces.

## PR Review Checklist (Ecosystem Gate)

When reviewing a pull request, check each rule below. Post findings in this exact table format:

| File | Line | Rule | Severity | Fix |
|------|------|------|----------|-----|

**Rules:**

**1. Layer placement** — new code must go in the correct directory per `docs/ecosystem-rules.md`.
- Flag: any file under `campy/` that imports from `agents/` or `benchmarks/`
- Flag: any file under `agents/` or `benchmarks/` that imports from `campy/`
- Flag: new files placed in the wrong top-level directory for their responsibility

**2. No shadow stores** — persistent agent state must go through the graph store, not in-memory structures.
- Flag: module-level `dict` or `list` in `campy/` whose name contains `store`, `cache`, `state`, `registry`, or `db` as an underscore-delimited component (e.g. `_cache`, `session_state`, `vector_db`)
- In-memory caches backed by graph-store reads are permitted; standalone in-memory state is not

**3. Tool registration** — every new MCP tool must follow the schema-first flow.
- Flag: a new function in `campy/brain/thalamus/tools/__init__.py` matching `*_tool` or `handle_*`
  that does not appear in the `TOOL_HANDLERS` dict in the same file
- A new MCP tool must be added to `tool_schemas.TOOLS` and `TOOL_HANDLERS`, then regenerate extension entries via
  `python scripts/generate_extension_tools.py` (CI enforces generated file freshness)

**4. Schema migrations** — schema additions need a migration entry.
- Flag: additions to `NODE_TABLES` or `REL_TABLES` in `campy/brain/hippocampus/schema.py`
  (both are module-level, no underscore prefix) that have no corresponding entry added to
  the `_MIGRATIONS` list inside the `init_schema()` function in the same file

**Decision:**
- If all rules pass: approve the PR.
- If any rule fails: request changes with the findings table above. Do not approve until fixed.
