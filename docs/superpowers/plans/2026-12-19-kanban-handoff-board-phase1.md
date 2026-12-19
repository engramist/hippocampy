# Kanban Handoff Board Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace the flat handoff list with a 4-column Kanban board where each plan is a card placed in QUEUED | IN PROGRESS | NEEDS HUMAN | DONE based on its highest-priority open status.

**Architecture:** Pure frontend change — HTML/CSS/JS only; zero Python changes. The existing `/api/handoffs/board` JSON is sufficient: plans already carry `plan_goal`, `plan_id`, `open`, `handoffs[]` with `status/from_agent/to_agent/round_num/round_limit/expected_action/summary/outcome/created_at/completed_at` and `actions.retry/cancel`. Phase 2 will add `plan.domain` and `plan.skills` from the graph; the card is pre-wired to render them when present.

**Tech Stack:** Vanilla JS (ES6), CSS custom properties, strict CSP (textContent only, no innerHTML).

**Spec:** Handoff `hof_01MA6F5TMN6CFQBT5XBVMWGDPC` (round 3) — DJ approval of status-column layout, Anti-Cord relay.

## Global Constraints

- Zero `innerHTML` usage; all DOM values set via `textContent` or `setAttribute`.
- No inline scripts or styles; strict CSP (`script-src 'self'`, `style-src 'self'`).
- Cache-buster version bump: `?v=20261218d` → `?v=20261219a` on both CSS and JS `<link>`/`<script>` tags.
- Branch: `feat/kanban-handoff-board-phase1`; do NOT merge to main.
- Primary checkout stays on main; work only in the worktree at `../hippocampy-kanban`.

## Review Focus

1. **Empty plans list:** board should show the onboarding card, not an empty grid with 4 header columns.
2. **Plan with zero handoffs:** `activeHandoff()` returns null; card must not crash — test with `plan.handoffs = []`.
3. **DONE column overflow:** plans with many COMPLETED handoffs and no open ones go to DONE; check column doesn't collapse.
4. **Responsive layout:** below 1100px → 2 columns; below 680px → 1 column; check CSS breakpoints.
5. **CSP compliance:** no string passed to `innerHTML` anywhere in the new code.

---

### Task 1: Save plan + create CSS Kanban layout

**Files:**
- Modify: `web/static/handoff-board.css`

**Interfaces:**
- Produces: `.kanban-board`, `.kanban-col`, `.kanban-col-header`, `.plan-card`, `.plan-card-header`, `.plan-card-title`, `.plan-card-id`, `.domain-pill`, `.plan-card-state`, `.plan-card-agent`, `.plan-card-nextmove`, `.plan-card-nextmove-label`, `.plan-card-nextmove-text`, `.plan-card-skills`, `.plan-card-skills-label`, `.skill-chip`, `details.plan-card-history`, `.timeline`, `.timeline-item`, `.timeline-icon`, `.timeline-step`, `.timeline-agents`, `.timeline-time`, `.timeline-outcome`, `.timeline-summary`, `.timeline-attempts`, `.plan-card-footer`, `.col-QUEUED`, `.col-IN_PROGRESS`, `.col-NEEDS_HUMAN`, `.col-DONE`

- [ ] Remove `.plans-stack` rule and `.handoff` rule (replaced by Kanban layout).
- [ ] Add `.kanban-board`: `display:grid; grid-template-columns:repeat(4,1fr); gap:14px; align-items:start`.
- [ ] Add `@media (max-width:1100px)` → 2 columns; `@media (max-width:680px)` → 1 column.
- [ ] Add `.kanban-col`: flex-direction column, gap 10px, min-height 60px.
- [ ] Add `.kanban-col-header`: sticky (top ~56px), uppercase label, count badge; color variants per `.col-*` class.
- [ ] Add `.plan-card` with header/state/nextmove/skills/history/footer sections separated by `border-bottom:1px solid var(--line)`.
- [ ] Add `.plan-card-nextmove` section: highlighted background (`var(--surface-2)`), `NEXT MOVE` label in accent color, clamped text (4 lines).
- [ ] Add `.skill-chip`: green-tinted pill (matches existing `.ok` color family).
- [ ] Add `details.plan-card-history` and `.timeline` / `.timeline-item` with icon + step columns.
- [ ] Add `.plan-card-footer`: space-between flex row for counts + action buttons.

### Task 2: Rewrite JS render functions

**Files:**
- Modify: `web/static/handoff-board.js`

**Interfaces:**
- Consumes: existing `el`, `ago`, `kv`, `isoAgo`, `act`, `emptyOnboardingCard` functions (unchanged)
- Removes: `attemptsTable(attempts)`, `handoffNode(h)` (dead after this task)
- Produces: `planColumnKey(plan) → 'QUEUED'|'IN_PROGRESS'|'NEEDS_HUMAN'|'DONE'`, `activeHandoff(plan) → handoff|null`, `planCardNode(plan) → Element`, updated `render(data)`

- [ ] Remove `attemptsTable` function (lines 91-109 in original).
- [ ] Remove `handoffNode` function (lines 111-162 in original).
- [ ] Add `planColumnKey(plan)`: scan `plan.handoffs`, return column key based on highest-priority open status (NEEDS_HUMAN=4 > DISPATCHED=3 > PENDING=2; else DONE).
- [ ] Add `activeHandoff(plan)`: return the highest-priority open handoff (same priority order), or null if none.
- [ ] Add `planCardNode(plan)`:
  - Header: optional `domain-pill` (if `plan.domain`), `plan-card-title` (plan_goal), `plan-card-id` (last 12 chars of plan_id).
  - State row: status badge, assigned agent (`→ to_agent`), round counter.
  - Next move: `plan-card-nextmove` block showing `active.expected_action.text` (up to 300 chars).
  - Skills: `plan-card-skills` row with chips — render only if `plan.skills && plan.skills.length`.
  - History: `<details class="plan-card-history">` with one `.timeline-item` per handoff (icon ✓/✗/⏳, agents, isoAgo timestamp, outcome, summary snippet, attempt count).
  - Footer: open/total counts + Retry/Cancel buttons (using existing `act()` — first retry-eligible handoff only, first cancel-eligible handoff only).
- [ ] Update `render(data)`:
  - Early-exit with `emptyOnboardingCard()` when no plans.
  - Build `.kanban-board` div with 4 `.kanban-col` children.
  - Distribute plans via `planColumnKey`; append `planCardNode` for each.

### Task 3: Bump HTML cache-buster

**Files:**
- Modify: `web/static/handoff-board.html`

- [ ] Change `?v=20261218d` → `?v=20261219a` on the `<link rel="stylesheet">` tag.
- [ ] Change `?v=20261218d` → `?v=20261219a` on the `<script src="...">` tag.

### Task 4: Verify and commit

- [ ] Run: `.venv/bin/pytest tests/test_handoff_bus_phase3.py -q` (from primary checkout, since Python env is there).
- [ ] Run: `node --check web/static/handoff-board.js` (in worktree).
- [ ] Commit on `feat/kanban-handoff-board-phase1`.
