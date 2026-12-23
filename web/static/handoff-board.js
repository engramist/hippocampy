// Handoff Bus Phase 3: Live Handoff Board (web/routes/handoff_board.py).
//
// Renders /api/handoffs/board and /api/handoffs/profiles. Every value is set
// with textContent or as an attribute value, never as HTML: summaries and
// responses are other agents' words. Mutating actions POST with the
// X-Campy-Board header, which the server requires.
'use strict';

const REFRESH_MS = 5000;
let paused = false;
let timer = null;
let lastOk = null;
let cachedRoots = [];
let cachedProfiles = [];

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = String(v);
    else node.setAttribute(k, String(v));
  }
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
  }
  return node;
}

// The board rebuilds these lists with fresh data. Carry over disclosure state
// and keyboard focus using stable record keys, including when cards move lanes.
function replaceBoardContent(container, ...children) {
  const focused = document.activeElement;
  const previous = new Map([...container.querySelectorAll('[data-board-key]')]
    .map(node => [node.dataset.boardKey, node]));
  container.replaceChildren(...children);

  let nextFocus;
  for (const node of container.querySelectorAll('[data-board-key]')) {
    const old = previous.get(node.dataset.boardKey);
    if (!old) continue;
    if (node.tagName === 'DETAILS') node.open = old.open;
    if (node.classList.contains('tag-editor')) node.classList.toggle('hidden', old.classList.contains('hidden'));
    if (node.tagName === 'INPUT' && node.type === 'checkbox') node.checked = old.checked;
    if (node.tagName === 'INPUT' && node.type === 'text' && !node.closest('.hidden')) node.value = old.value;
    if (old === focused) nextFocus = node;
  }
  if (nextFocus) {
    nextFocus.focus({ preventScroll: true });
    if (nextFocus.tagName === 'INPUT' && nextFocus.type === 'text') {
      nextFocus.setSelectionRange(focused.selectionStart, focused.selectionEnd, focused.selectionDirection);
    }
  }
}

function ago(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.abs(seconds);
  const out = s < 90 ? `${Math.round(s)}s` : s < 5400 ? `${Math.round(s / 60)}m`
    : s < 172800 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`;
  return seconds < 0 ? `in ${out}` : out;
}

function when(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : d.toLocaleString();
}

function kv(label, value, cls) {
  if (value === null || value === undefined || value === '') return null;
  return el('span', { class: 'kv' + (cls ? ' ' + cls : '') }, `${label} `, el('b', { text: value }));
}

function quote(label, q) {
  if (!q) return null;
  return el('blockquote', { 'data-label': `${label} (quoted${q.truncated ? ', cut' : ''})`, text: q.text });
}

function setMessage(text, isError) {
  const m = document.getElementById('message');
  m.textContent = text || '';
  m.className = isError ? 'toast error' : 'toast';
}

function repoShortLabel(path) {
  const clean = String(path || '').replace(/\/+$/, '');
  const parts = clean.split('/');
  const base = parts[parts.length - 1] || clean;
  return `${base} — ${clean}`;
}

async function act(verb, h, resetRounds) {
  const question = verb === 'retry'
    ? `Send ${h.handoff_id} back to ${h.to_agent} (PENDING)?${resetRounds ? ' Rounds reset.' : ''}`
    : verb === 'stop'
      ? `Stop running handoff ${h.handoff_id} (${h.to_agent})? This kills its running process and marks it CANCELLED.`
      : `Cancel ${h.handoff_id}? This cannot be undone.`;
  if (!window.confirm(question)) return;
  try {
    const r = await fetch(`/api/handoffs/${encodeURIComponent(h.handoff_id)}/${verb}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Campy-Board': '1' },
      body: JSON.stringify(verb === 'retry' ? { reset_rounds: !!resetRounds } : {}),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const err = (body && body.error) || {};
      setMessage(`${verb} failed: ${err.message || body.detail || r.status}`, true);
    } else {
      setMessage(`${h.handoff_id}: ${verb === 'retry' ? 'sent back, now' : 'now'} ${body.status}`);
    }
  } catch (e) {
    setMessage(`${verb} failed: ${e}`, true);
  }
  load();
}

// --- Kanban Board ---

const KANBAN_COLS = [
  { key: 'QUEUED',      label: 'Queued',      statuses: ['PENDING'] },
  { key: 'IN_PROGRESS', label: 'In Progress', statuses: ['DISPATCHED'] },
  { key: 'NEEDS_HUMAN', label: 'Needs Human', statuses: ['NEEDS_HUMAN'] },
  { key: 'DONE',        label: 'Done',        statuses: ['COMPLETED', 'CANCELLED'] },
];

const _STATUS_PRIORITY = { NEEDS_HUMAN: 4, DISPATCHED: 3, PENDING: 2 };

function planColumnKey(plan) {
  if (plan.a2a) return ({submitted:'QUEUED', working:'IN_PROGRESS', completed:'DONE',
    canceled:'DONE'})[plan.a2a.state] || 'NEEDS_HUMAN';
  let best = 0;
  for (const h of plan.handoffs || []) {
    const p = _STATUS_PRIORITY[h.status] || 0;
    if (p > best) best = p;
  }
  if (best === 4) return 'NEEDS_HUMAN';
  if (best === 3) return 'IN_PROGRESS';
  if (best === 2) return 'QUEUED';
  return 'DONE';
}

function activeHandoff(plan) {
  const current = plan.a2a?.tasks?.at(-1);
  if (current) return plan.handoffs.find(h => h.handoff_id === current.id) || plan.handoffs.at(-1);
  let best = null, bestP = -2;
  for (const h of plan.handoffs || []) {
    const p = (_STATUS_PRIORITY[h.status] !== undefined) ? _STATUS_PRIORITY[h.status] : -1;
    if (p >= bestP) { bestP = p; best = h; }
  }
  return best;
}

function a2aDetails(a2a) {
  const tasks = a2a.tasks || [];
  const failedPrimary = tasks.some(task => task.role === 'primary' && task.state === 'failed');
  const hasFallback = tasks.some(task => task.role === 'fallback');
  return el('section', { class: 'plan-card-nextmove', 'aria-label': 'A2A execution' },
    el('div', { class: 'plan-card-nextmove-label', text: 'A2A execution' }),
    el('div', { class: 'plan-card-nextmove-text' },
      kv('Parent state', a2a.state),
      failedPrimary && hasFallback ? ' · Failover to fallback worker' : null),
    el('div', { class: 'row plan-card-nextmove-text' },
      kv('Context ID', a2a.contextId), kv('Graph ID', a2a.graphId)),
    ...tasks.map(task => el('div', { class: 'row plan-card-nextmove-text' },
      kv('Role', task.role), kv('Worker', task.agent), kv('State', task.state),
      kv('Task ID', task.id), kv('Reason', task.reason))));
}

function planCardNode(plan) {
  const active = activeHandoff(plan);
  const status = plan.a2a ? ({submitted:'PENDING', working:'DISPATCHED', completed:'COMPLETED',
    canceled:'CANCELLED'})[plan.a2a.state] || 'NEEDS_HUMAN' : active ? active.status : 'COMPLETED';
  const handoffs = plan.handoffs || [];
  const key = JSON.stringify(['plan', plan.plan_id]);
  const control = name => ({ 'data-board-key': `${key}:${name}` });

  // Keep the title and current state visible when card details are closed.
  const headerKids = [];
  headerKids.push(el('span', { class: 'plan-card-title', text: plan.plan_goal || '(no goal)' }));
  if (plan.domain) headerKids.push(el('span', { class: 'domain-pill', text: plan.domain }));

  // State: badge + assigned agent + optional remote delivery badge + timestamp
  const stateKids = [el('span', { class: `badge s-${status}`, text: status })];
  if (active && active.to_agent) stateKids.push(el('span', { class: 'plan-card-agent', text: `→ ${active.to_agent}` }));
  if (active && active.remote_delivery) {
    const rd = active.remote_delivery;
    stateKids.push(el('span', {
      class: `badge badge-remote rd-${rd.delivery_state || 'QUEUED'}`,
      text: `Remote · ${rd.delivery_state || 'QUEUED'}`,
      title: [rd.from_machine, rd.to_machine, rd.external_ref, rd.last_error].filter(Boolean).join(' · '),
    }));
  }
  const stamp = active && (active.completed_at || active.created_at);
  if (stamp) stateKids.push(el('time', { class: 'muted', datetime: stamp, title: when(stamp), text: isoAgo(stamp) }));
  const header = el('summary', { class: 'plan-card-header disclosure', ...control('summary') },
    el('span', { class: 'plan-card-heading' }, ...headerKids,
      el('span', { class: 'plan-card-state' }, ...stateKids)));

  // Recommended next move
  let nextMoveEl = null;
  if (active && active.expected_action && !plan.a2a) {
    const q = active.expected_action;
    nextMoveEl = el('div', { class: 'plan-card-nextmove' },
      el('div', { class: 'plan-card-nextmove-label', text: 'Next move' }),
      el('div', { class: 'plan-card-nextmove-text', text: q.text + (q.truncated ? '…' : '') }));
  }

  // Skills (Phase 2: rendered when plan.skills is populated from the graph)
  let skillsEl = null;
  if (plan.skills && plan.skills.length) {
    skillsEl = el('div', { class: 'plan-card-skills' },
      el('span', { class: 'plan-card-skills-label', text: 'Skills' }),
      ...plan.skills.map(s => el('span', { class: 'skill-chip', text: s })));
  }

  // History timeline (collapsible)
  const timelineItems = handoffs.map(h => {
    const icon = h.status === 'COMPLETED' ? '✓' : h.status === 'CANCELLED' ? '✕' : '⏳';
    const stamp = h.completed_at || h.created_at;
    const timeStr = stamp ? isoAgo(stamp) : '—';
    const stepKids = [
      el('span', { class: 'timeline-agents', text: `${h.from_agent || 'person'} → ${h.to_agent || '?'}` }),
      el('span', { class: 'timeline-time', text: timeStr }),
    ];
    if (h.original_agent) stepKids.push(el('span', { class: 'timeline-outcome',
      text: `Automatic failover from ${h.original_agent} to ${h.to_agent}` }));
    if (h.outcome) stepKids.push(el('span', { class: 'timeline-outcome', text: h.outcome }));
    if (h.summary) {
      const q = h.summary;
      stepKids.push(el('span', { class: 'timeline-summary', text: q.text.slice(0, 120) + (q.truncated || q.text.length > 120 ? '…' : '') }));
    }
    if (plan.a2a && h.status === 'COMPLETED' && h.response_summary?.text) {
      stepKids.push(el('div', {class:'timeline-summary', text:h.response_summary.text +
        (h.response_summary.truncated ? '…' : '')}));
    }
    if (h.attempts && h.attempts.length) {
      stepKids.push(el('span', { class: 'timeline-attempts', text: `${h.attempts.length} attempt${h.attempts.length !== 1 ? 's' : ''}` }));
    }
    return el('div', { class: `timeline-item tl-${h.status}` },
      el('span', { class: 'timeline-icon', 'aria-hidden': 'true', text: icon }),
      el('span', { class: 'timeline-step' }, ...stepKids));
  });
  const history = el('details', { class: 'plan-card-history', ...control('history') },
    el('summary', { class: 'disclosure', text: `History (${handoffs.length})`, ...control('history-summary') }),
    el('div', { class: 'timeline' }, ...timelineItems));

  // Actions: pick first retry-eligible, stop-eligible, and cancel-eligible handoff
  const actionKids = [];
  let hasRetry = false, hasCancel = false, hasStop = false;
  for (const h of handoffs) {
    if (!plan.a2a && !hasRetry && h.actions && h.actions.retry) {
      const reset = el('input', { type: 'checkbox', ...control(`reset:${h.handoff_id}`) });
      const btn = el('button', { class: 'primary', type: 'button', text: 'Retry', ...control('retry') });
      btn.addEventListener('click', () => act('retry', h, reset.checked));
      actionKids.push(btn, el('label', { class: 'kv' }, reset, ' reset rounds'));
      hasRetry = true;
    }
    if (!hasStop && h.actions && h.actions.stop) {
      const btn = el('button', { class: 'danger', type: 'button', text: 'Stop', ...control('stop') });
      btn.addEventListener('click', () => act('stop', h));
      actionKids.push(btn);
      hasStop = true;
    }
    if ((!plan.a2a || (h === active && h.status === 'PENDING')) && !hasCancel && h.actions && h.actions.cancel) {
      const btn = el('button', { class: 'danger', type: 'button', text: 'Cancel', ...control('cancel') });
      btn.addEventListener('click', () => act('cancel', h));
      actionKids.push(btn);
      hasCancel = true;
    }
    if (hasRetry && hasStop && hasCancel) break;
  }
  // Inline domain + skills editor for existing cards
  let tagEditorEl = null;
  if (plan.plan_id) {
    const domInput = el('input', { type: 'text', value: plan.domain || '', placeholder: 'Domain', 'aria-label': 'Domain', ...control('domain') });
    const skInput = el('input', { type: 'text', value: (plan.skills || []).join(', '), placeholder: 'Skills (comma-separated)', 'aria-label': 'Skills (comma-separated)', ...control('skills') });
    const saveTagBtn = el('button', { type: 'button', class: 'btn-primary', text: 'Save tags', ...control('save-tags') });
    const cancelTagBtn = el('button', { type: 'button', text: 'Cancel', ...control('cancel-tags') });
    tagEditorEl = el('div', { class: 'tag-editor hidden', ...control('tag-editor') },
      domInput,
      skInput,
      el('div', { class: 'row' }, saveTagBtn, cancelTagBtn));
    const editTagBtn = el('button', { type: 'button', class: 'btn-subtle', text: 'Edit tags', ...control('edit-tags') });
    editTagBtn.addEventListener('click', () => {
      tagEditorEl.classList.toggle('hidden');
      if (!tagEditorEl.classList.contains('hidden')) domInput.focus();
    });
    cancelTagBtn.addEventListener('click', () => {
      tagEditorEl.classList.add('hidden');
      editTagBtn.focus();
    });
    saveTagBtn.addEventListener('click', async () => {
      saveTagBtn.disabled = true;
      try {
        const r = await fetch(`/api/handoffs/plans/${encodeURIComponent(plan.plan_id)}/metadata`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Campy-Board': '1' },
          body: JSON.stringify({ domain: domInput.value.trim(), skills: skInput.value.trim() }),
        });
        if (!r.ok) {
          setMessage(`Could not update tags (${r.status})`, true);
          return;
        }
        // A poll may have already replaced this card while the save was pending.
        const editor = [...document.querySelectorAll('.tag-editor')]
          .find(node => node.dataset.boardKey === tagEditorEl.dataset.boardKey);
        if (editor) editor.classList.add('hidden');
        setMessage('Updated card domain & skills.');
        load();
      } catch (err) {
        setMessage(`Could not update tags: ${err}`, true);
      } finally {
        saveTagBtn.disabled = false;
      }
    });
    actionKids.push(editTagBtn);
  }

  const footer = el('div', { class: 'plan-card-footer' },
    el('span', { class: 'muted', text: `${plan.open} open · ${handoffs.length} total` }),
    active && active.round_num != null ? kv('round', `${active.round_num} / ${active.round_limit ?? '?'}`) : null,
    plan.plan_id ? el('span', { class: 'plan-card-id', text: plan.plan_id.slice(-14), title: plan.plan_id }) : null,
    el('span', { class: 'row' }, ...actionKids));

  return el('details', { class: 'plan-card', ...control('card') },
    header,
    active && status === 'NEEDS_HUMAN' && active.needs_human_reason
      ? el('div', { class: 'plan-card-warning', text: active.needs_human_reason }) : null,
    nextMoveEl, skillsEl, plan.a2a ? a2aDetails(plan.a2a) : null, history, footer, tagEditorEl);
}

function emptyOnboardingCard() {
  return el('section', { class: 'empty-card' },
    el('h2', { text: 'No handoffs in this window yet' }),
    el('p', { class: 'muted', text: 'Once your agents are registered above, handoffs appear here live as Claude Code and Codex pass work back and forth:' }),
    el('ol', { class: 'empty-steps' },
      el('li', {}, el('strong', { text: 'Register your agents above' }), ' — click "+ Add Agent" (use Quick fill for Claude or Codex).'),
      el('li', {}, el('strong', { text: 'Trigger a handoff from chat' }), ' — tell Claude: "Hand this off to agent:codex-review via Campy."'),
      el('li', {}, el('strong', { text: 'Watch it run here' }), ' — status updates automatically (PENDING → DISPATCHED → COMPLETED, or NEEDS_HUMAN with Retry/Cancel).')));
}

function render(data) {
  const counts = data.counts || {};
  const parts = Object.keys(counts).sort().map(k => `${k} ${counts[k]}`);
  document.getElementById('summary').textContent =
    (parts.length ? parts.join(' · ') : 'No active handoffs') +
    (data.dispatcher_enabled === false ? ' · dispatcher off' : '');
  const main = document.getElementById('plans');
  if (!data.plans || !data.plans.length) {
    replaceBoardContent(main, emptyOnboardingCard());
    return;
  }

  // Distribute plans into columns by highest-priority open status
  const colCards = {};
  for (const c of KANBAN_COLS) colCards[c.key] = [];
  for (const plan of data.plans) colCards[planColumnKey(plan)].push(plan);

  const board = el('div', { class: 'kanban-board' });
  for (const col of KANBAN_COLS) {
    const cards = colCards[col.key];
    board.append(el('div', { class: `kanban-col col-${col.key}` },
      el('div', { class: 'kanban-col-header' },
        col.label,
        el('span', { class: 'col-count', text: String(cards.length) })),
      ...cards.map(planCardNode)));
  }
  replaceBoardContent(main, board);
}

async function load() {
  const windowHours = document.getElementById('window').value;
  try {
    const r = await fetch(`/api/handoffs/board?window_hours=${encodeURIComponent(windowHours)}`,
      { cache: 'no-store' });
    if (!r.ok) throw new Error(`${r.status}`);
    render(await r.json());
    lastOk = Date.now();
  } catch (e) {
    setMessage(`Could not load the board: ${e}`, true);
  }
  tickUpdated();
}

function tickUpdated() {
  document.getElementById('updated').textContent =
    lastOk ? `updated ${ago((Date.now() - lastOk) / 1000)} ago${paused ? ' (paused)' : ''}` : '';
}

function schedule() {
  clearInterval(timer);
  timer = setInterval(() => {
    if (!paused && document.visibilityState === 'visible') load(); else tickUpdated();
  }, REFRESH_MS);
}

document.getElementById('pause').addEventListener('click', (e) => {
  paused = !paused;
  e.target.textContent = paused ? 'Resume' : 'Pause';
  tickUpdated();
});
document.getElementById('refresh').addEventListener('click', () => { load(); loadProfiles(); loadRemote(); });
document.getElementById('window').addEventListener('change', load);
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && !paused) load(); });

// --- Agent Profiles panel ---
const RUNTIME_META = {
  claude: { label: 'Claude Code', mode: 'Auto-wake', modeCls: 'push', app: 'claude-desktop' },
  codex: { label: 'Codex CLI', mode: 'Auto-wake', modeCls: 'push', app: 'codex-desktop' },
  antigravity: { label: 'Antigravity', mode: 'Auto-wake', modeCls: 'push', app: 'antigravity' },
  copilot_desktop: { label: 'Microsoft Copilot (Desktop)', mode: 'Desktop / MCP', modeCls: 'pull', app: 'copilot-desktop' },
};
let sessionFetchSeq = 0;
function runtimeLabel(rt) {
  return (RUNTIME_META[rt] && RUNTIME_META[rt].label) || rt || '?';
}

const PERM_OPTIONS = {
  claude: [
    ['acceptEdits', 'Workspace Write (recommended)', 'Runs tools & edits files in the chosen repo'],
    ['communication_only', 'Communication Only', 'Receive, acknowledge & pass handoffs via Campy MCP only (all built-in tools disabled)'],
    ['plan', 'Read-only / Plan mode', 'Reviews code & plans without modifying files'],
  ],
  codex: [
    ['workspace-write', 'Workspace Write (recommended)', 'Edits files inside the chosen repo sandbox'],
    ['communication_only', 'Communication Only', 'Receive, acknowledge & pass handoffs via Campy MCP in read-only sandbox'],
    ['read-only', 'Read-only Review', 'Inspects code & reviews without modifying files'],
  ],
  antigravity: [
    ['workspace-write', 'Workspace Write (recommended)', 'Works in the chosen repo inside agy sandbox'],
    ['communication_only', 'Communication Only', 'Receive, acknowledge & pass handoffs via Campy MCP only (plan + sandbox)'],
    ['read-only', 'Read-only / Review', 'Reviews supplied evidence. Headless file reads are not preapproved. Include approved excerpts.'],
  ],
  copilot_desktop: [
    ['workspace-write', 'Can edit files (recommended)', 'Works in the chosen repo when picking up handoffs'],
    ['read-only', 'Read-only / Review', 'Reviews & advises without modifying files'],
  ],
};
const DEFAULT_CLAUDE_TOOLS =
  'Bash,Read,Edit,Write,MultiEdit,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Agent,TodoWrite,mcp__campy';
const DEFAULT_TURBO_ROUNDS = 10;
const DEFAULT_TURBO_MINUTES = 0; // 0 = Unlimited (no watchdog kill switch)

function selectedRuntime() {
  const checked = document.querySelector('input[name="runtime"]:checked');
  return checked ? checked.value : 'claude';
}

function setRuntime(rt) {
  const radio = document.querySelector(`input[name="runtime"][value="${rt}"]`);
  if (radio) radio.checked = true;
}

function renderPermRadios(runtime, selected) {
  const box = document.getElementById('pf-perm-radios');
  box.replaceChildren();
  const opts = PERM_OPTIONS[runtime] || PERM_OPTIONS.claude;
  const pick = selected && opts.some(([v]) => v === selected) ? selected : opts[0][0];
  for (const [val, title, desc] of opts) {
    const id = `perm-${runtime}-${val}`;
    const radio = el('input', { type: 'radio', id, name: 'permission_mode', value: val });
    if (val === pick) radio.checked = true;
    box.append(el('label', { class: 'radio-card', for: id },
      radio,
      el('span', { class: 'radio-body' },
        el('strong', { text: title }),
        el('span', { class: 'hint', text: desc }))));
  }
}

function renderRepoSelect(selectedPath) {
  const sel = document.getElementById('pf-cwd-select');
  const custom = document.getElementById('pf-cwd-custom');
  sel.replaceChildren();
  // Filter out noisy worktree/home paths to the top of the list so real repos show first
  const sorted = [...cachedRoots].sort((a, b) => {
    const aWork = a.includes('/.claude/worktrees/') ? 1 : 0;
    const bWork = b.includes('/.claude/worktrees/') ? 1 : 0;
    if (aWork !== bWork) return aWork - bWork;
    return b.length - a.length;
  });
  for (const root of sorted) {
    const opt = el('option', { value: root, text: repoShortLabel(root) });
    if (selectedPath && root === selectedPath) opt.selected = true;
    sel.append(opt);
  }
  const customOpt = el('option', { value: '__custom__', text: 'Other path (type manually)…' });
  sel.append(customOpt);

  if (selectedPath && !sorted.includes(selectedPath)) {
    customOpt.selected = true;
    custom.classList.remove('hidden');
    custom.value = selectedPath;
  } else {
    custom.classList.add('hidden');
    custom.value = '';
  }
}

function currentCwdValue() {
  const selCwd = document.getElementById('pf-cwd-select').value;
  return selCwd === '__custom__'
    ? document.getElementById('pf-cwd-custom').value.trim()
    : selCwd;
}

function isoAgo(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return '';
  return `${ago((Date.now() - d.getTime()) / 1000)} ago`;
}

async function loadSessionOptions(runtime, cwd, selectedSessionId) {
  const seq = ++sessionFetchSeq;
  const sel = document.getElementById('pf-session-select');
  const custom = document.getElementById('pf-session-custom');
  const help = document.getElementById('pf-session-help');
  sel.replaceChildren(el('option', { value: '', text: 'Loading recent chats…' }));
  custom.classList.add('hidden');

  let sessions = [];
  if (runtime === 'claude' || runtime === 'codex' || runtime === 'antigravity' || runtime === 'copilot_desktop') {
    try {
      const qs = new URLSearchParams({ runtime });
      if (cwd) qs.set('cwd', cwd);
      const r = await fetch(`/api/handoffs/sessions?${qs.toString()}`, { cache: 'no-store' });
      if (r.ok) {
        const body = await r.json();
        sessions = (body && body.sessions) || [];
      }
    } catch (_) {}
  }
  if (seq !== sessionFetchSeq) return; // stale fetch

  sel.replaceChildren();
  const autoOpt = el('option', { value: '', text: 'Auto-link when agent connects (or start a fresh chat)' });
  sel.append(autoOpt);

  let matched = false;
  for (const s of sessions) {
    const stamp = isoAgo(s.updated_at);
    const shortId = String(s.session_id || '').slice(0, 8);
    const label = [s.title || shortId, stamp, `(${shortId})`].filter(Boolean).join(' · ');
    const opt = el('option', { value: s.session_id, text: label });
    if (selectedSessionId && s.session_id === selectedSessionId) {
      opt.selected = true;
      matched = true;
    }
    sel.append(opt);
  }

  if (selectedSessionId && !matched) {
    const curOpt = el('option', {
      value: selectedSessionId,
      text: `Currently linked session (${String(selectedSessionId).slice(0, 12)})`,
    });
    curOpt.selected = true;
    sel.append(curOpt);
    matched = true;
  }

  sel.append(el('option', { value: '__custom__', text: 'Enter a session ID manually…' }));

  if (!selectedSessionId) autoOpt.selected = true;
  custom.classList.add('hidden');
  custom.value = '';

  if (runtime === 'claude' || runtime === 'codex' || runtime === 'antigravity') {
    help.textContent = sessions.length
      ? `Found ${sessions.length} recent ${runtimeLabel(runtime)} chat${sessions.length === 1 ? '' : 's'} — pick one to bind directly, or leave on Auto-link.`
      : `No recent ${runtimeLabel(runtime)} chats found in this folder yet — leave on Auto-link or enter a session ID manually.`;
  } else {
    help.textContent = `${runtimeLabel(runtime)} connects via Campy MCP. Save the profile, then click "Copy prompt" on the card and paste it into your open chat.`;
  }
}

function setFormVisible(visible) {
  const form = document.getElementById('profile-form');
  const btn = document.getElementById('toggle-profile-form');
  form.classList.toggle('hidden', !visible);
  btn.setAttribute('aria-expanded', visible ? 'true' : 'false');
}

function openProfileForm(prefill) {
  setFormVisible(true);
  const rt = (prefill && prefill.runtime) || 'claude';
  setRuntime(rt);
  renderPermRadios(rt, prefill && prefill.permission_mode);
  const rawId = (prefill && prefill.agent_id) || '';
  document.getElementById('pf-name').value = rawId.replace(/^agent:/, '');
  const preferredRepo = (prefill && prefill.cwd)
    || cachedRoots.find(r => r.endsWith('/hippocampy'))
    || cachedRoots[0] || '';
  renderRepoSelect(preferredRepo);
  const boundSid = (prefill && prefill.active_session && prefill.active_session.session_id) || '';
  loadSessionOptions(rt, preferredRepo, boundSid);
  const reqChk = document.getElementById('pf-require-linked');
  if (reqChk) reqChk.checked = Boolean(prefill && prefill.require_linked_session);
  const remChk = document.getElementById('pf-remote-exposed');
  if (remChk) remChk.checked = Boolean(prefill && prefill.remote_exposed);
  let toolsText = '';
  if (prefill && prefill.allowed_tools_json) {
    try { toolsText = JSON.parse(prefill.allowed_tools_json).join(', '); } catch (_) { toolsText = ''; }
  } else if (!prefill && rt === 'claude') {
    toolsText = DEFAULT_CLAUDE_TOOLS;
  }
  document.getElementById('pf-tools').value = toolsText;
  document.getElementById('pf-rounds').value = (prefill && prefill.max_rounds) || DEFAULT_TURBO_ROUNDS;
  document.getElementById('pf-minutes').value =
    (prefill && prefill.max_run_minutes !== null && prefill.max_run_minutes !== undefined)
      ? prefill.max_run_minutes
      : DEFAULT_TURBO_MINUTES;
  document.getElementById('pf-model').value = (prefill && prefill.default_model) || '';
  const binEl = document.getElementById('pf-runtime-bin');
  if (binEl) binEl.value = (prefill && prefill.runtime_bin) || '';
  document.getElementById('pf-name').focus();
}

async function copyConnectPrompt(p) {
  const meta = RUNTIME_META[p.runtime] || { app: 'cli' };
  const prompt = `Register yourself in Campy as ${p.agent_id} using register_agent(agent_id="${p.agent_id}", app="${meta.app}"), then call handoff_status to check for any pending work.`;
  try {
    await navigator.clipboard.writeText(prompt);
    setMessage(`Copied connect prompt for ${p.agent_id} — paste it into your open ${runtimeLabel(p.runtime)} chat.`);
  } catch (_) {
    setMessage(prompt);
  }
}

function reviewReturnEligible(p) {
  return ['claude', 'codex'].includes(p.runtime) && p.permission_mode === 'communication_only'
    && p.require_linked_session && p.active_session && p.session_state === 'active'
    && p.max_run_minutes > 0 && p.max_run_minutes <= 30;
}
function populateHandoffAgentSelects(profiles) {
  const fromSel = document.getElementById('nh-from');
  const toSel = document.getElementById('nh-to');
  if (!fromSel || !toSel) return;
  const alt = document.getElementById('nh-alternate');
  const prevAlt = alt.value;
  alt.replaceChildren(el('option', {value:'', text:'Select a pinned communication-only reviewer'}));
  for (const p of profiles) {
    if (reviewReturnEligible(p))
      alt.append(el('option', {value:p.agent_id, text:p.agent_id}));
  }
  alt.value = prevAlt;
  const prevFrom = fromSel.value;
  const prevTo = toSel.value;
  const managed = document.getElementById('nh-review').checked;
  fromSel.replaceChildren(el('option', { value: managed ? '' : 'human:board',
    text: managed ? 'Select the agent to acknowledge the result' : 'You (Handoff Board)' }));
  toSel.replaceChildren();
  for (const p of profiles) {
    const label = `${p.agent_id} (${runtimeLabel(p.runtime)})`;
    if (!managed || reviewReturnEligible(p)) fromSel.append(el('option', { value: p.agent_id, text: label }));
    if (!managed || (p.runtime === 'antigravity' && p.permission_mode === 'read-only'
        && p.active_session && p.session_state === 'active' && p.max_run_minutes > 0 && p.max_run_minutes <= 30))
      toSel.append(el('option', { value: p.agent_id, text: label }));
  }
  if (!profiles.length) {
    toSel.append(el('option', { value: '', text: 'Register an agent profile first…' }));
  }
  if (prevFrom && [...fromSel.options].some(o => o.value === prevFrom)) fromSel.value = prevFrom;
  if (prevTo && [...toSel.options].some(o => o.value === prevTo)) toSel.value = prevTo;
}

function profileRow(p) {
  const key = JSON.stringify(['agent', p.agent_id]);
  const control = name => ({ 'data-board-key': `${key}:${name}` });
  const copyBtn = el('button', { type: 'button', class: 'btn-chip', text: 'Copy prompt', ...control('copy') });
  copyBtn.addEventListener('click', () => copyConnectPrompt(p));
  const editBtn = el('button', { type: 'button', text: 'Edit', ...control('edit') });
  editBtn.addEventListener('click', () => openProfileForm(p));

  const sess = p.active_session;
  const needsRelink = p.session_state === 'relink_required';
  const linked = !needsRelink && Boolean(sess?.session_id);
  const status = needsRelink ? 'Relink required' : linked ? 'Linked' : 'Unlinked';
  const shortId = linked ? String(sess.session_id).slice(0, 8) : '';
  let binding = 'Use Edit to link a chat, or Copy prompt to connect an open chat.';
  if (needsRelink) binding = 'The linked session went missing. Use Edit to relink before dispatching.';
  if (linked) binding = sess.title ? `${sess.title} (${shortId})` : `${shortId}${sess.app ? ` · ${sess.app}` : ''}`;

  return el('details', { class: 'profile-row', ...control('row') },
    el('summary', { class: 'profile-summary disclosure', ...control('summary') },
      el('span', { class: 'profile-name', text: p.agent_id }),
      el('span', { class: `profile-status${needsRelink ? ' relink' : linked ? ' linked' : ''}`, text: status })),
    el('div', { class: 'profile-detail' },
      el('div', { class: 'binding-row', title: linked ? sess.session_id : null, text: binding }),
      el('div', { class: 'profile-meta', text: p.cwd || '—' }),
      el('div', { class: 'row' },
        p.require_linked_session ? el('span', { class: 'badge', text: 'Exact Session' }) : null,
        p.remote_exposed
          ? el('span', { class: 'badge badge-remote', text: 'Remote-Exposed' })
          : el('span', { class: 'badge badge-local', text: 'Local-Only' }),
        kv('access', p.permission_mode),
        kv('rounds', p.max_rounds),
        kv('timeout', p.max_run_minutes === 0 ? 'unlimited' : (p.max_run_minutes ? `${p.max_run_minutes}m` : null)),
        kv('model', p.default_model),
        kv('bin', p.runtime_bin)),
      el('div', { class: 'row' }, copyBtn, editBtn)));
}

function renderProfiles(data) {
  const profiles = (data && data.profiles) || [];
  cachedProfiles = profiles;
  cachedRoots = (data && data.allowed_roots) || [];
  populateHandoffAgentSelects(profiles);
  document.getElementById('profiles-count').textContent = profiles.length
    ? `${profiles.length} agent${profiles.length === 1 ? '' : 's'}`
    : 'Register an agent to enable handoffs.';
  const byRuntime = new Map(Object.keys(RUNTIME_META).map(runtime => [runtime, []]));
  for (const profile of profiles) {
    const runtime = profile.runtime || '';
    if (!byRuntime.has(runtime)) byRuntime.set(runtime, []);
    byRuntime.get(runtime).push(profile);
  }

  const groups = [];
  for (const [runtime, agents] of byRuntime) {
    if (!agents.length) continue;
    const key = JSON.stringify(['runtime', runtime]);
    const relinkCount = agents.filter(agent => agent.session_state === 'relink_required').length;
    const meta = Object.hasOwn(RUNTIME_META, runtime) ? RUNTIME_META[runtime] : null;
    agents.sort((a, b) => a.agent_id.localeCompare(b.agent_id));
    groups.push(el('details', { class: 'profile-group', 'data-board-key': key },
      el('summary', { class: 'profile-group-heading disclosure', 'data-board-key': `${key}:summary` },
        el('span', { class: 'runtime-name', text: meta?.label || runtime || 'Unknown runtime' }),
        el('span', { class: 'col-count', 'aria-label': `${agents.length} ${agents.length === 1 ? 'agent' : 'agents'}`, text: agents.length }),
        relinkCount ? el('span', { class: 'profile-status relink', text: `${relinkCount} to relink` }) : null,
        meta && ['claude', 'codex', 'antigravity'].includes(runtime) ? el('span', { class: `mode-pill ${meta.modeCls}`, text: meta.mode }) : null),
      el('ul', { class: 'profile-rows' }, ...agents.map(agent => el('li', {}, profileRow(agent))))));
  }
  replaceBoardContent(document.getElementById('profiles-list'), ...groups);
}

async function loadProfiles() {
  try {
    const r = await fetch('/api/handoffs/profiles', { cache: 'no-store' });
    if (!r.ok) return;
    renderProfiles(await r.json());
  } catch (_) {}
}

document.getElementById('toggle-profile-form').addEventListener('click', () => {
  const isHidden = document.getElementById('profile-form').classList.contains('hidden');
  if (isHidden) openProfileForm(null);
  else setFormVisible(false);
});
document.getElementById('pf-cancel').addEventListener('click', () => setFormVisible(false));

document.getElementById('preset-claude').addEventListener('click', () => {
  openProfileForm({
    agent_id: 'agent:cord',
    runtime: 'claude',
    permission_mode: 'acceptEdits',
    allowed_tools_json: JSON.stringify(DEFAULT_CLAUDE_TOOLS.split(',')),
    max_rounds: DEFAULT_TURBO_ROUNDS,
    max_run_minutes: DEFAULT_TURBO_MINUTES,
  });
});
document.getElementById('preset-codex').addEventListener('click', () => {
  openProfileForm({
    agent_id: 'agent:codex-review',
    runtime: 'codex',
    permission_mode: 'workspace-write',
    allowed_tools_json: '[]',
    max_rounds: DEFAULT_TURBO_ROUNDS,
    max_run_minutes: DEFAULT_TURBO_MINUTES,
  });
});
document.getElementById('preset-antigravity').addEventListener('click', () => {
  openProfileForm({
    agent_id: 'agent:neon',
    runtime: 'antigravity',
    permission_mode: 'workspace-write',
    allowed_tools_json: '[]',
    max_rounds: DEFAULT_TURBO_ROUNDS,
    max_run_minutes: DEFAULT_TURBO_MINUTES,
  });
});
document.getElementById('preset-copilot').addEventListener('click', () => {
  openProfileForm({
    agent_id: 'agent:copilot',
    runtime: 'copilot_desktop',
    permission_mode: 'workspace-write',
    allowed_tools_json: '[]',
    max_rounds: DEFAULT_TURBO_ROUNDS,
    max_run_minutes: DEFAULT_TURBO_MINUTES,
  });
});

for (const radio of document.querySelectorAll('input[name="runtime"]')) {
  radio.addEventListener('change', (e) => {
    const rt = e.target.value;
    renderPermRadios(rt, null);
    const toolsInput = document.getElementById('pf-tools');
    if (rt === 'claude' && !toolsInput.value.trim()) toolsInput.value = DEFAULT_CLAUDE_TOOLS;
    if (rt !== 'claude' && toolsInput.value.trim() === DEFAULT_CLAUDE_TOOLS) toolsInput.value = '';
    loadSessionOptions(rt, currentCwdValue(), '');
  });
}

document.getElementById('pf-cwd-select').addEventListener('change', (e) => {
  const custom = document.getElementById('pf-cwd-custom');
  if (e.target.value === '__custom__') {
    custom.classList.remove('hidden');
    custom.focus();
  } else {
    custom.classList.add('hidden');
    loadSessionOptions(selectedRuntime(), e.target.value, '');
  }
});

document.getElementById('pf-session-select').addEventListener('change', (e) => {
  const custom = document.getElementById('pf-session-custom');
  if (e.target.value === '__custom__') {
    custom.classList.remove('hidden');
    custom.focus();
  } else {
    custom.classList.add('hidden');
    custom.value = '';
  }
});

document.getElementById('pf-name').addEventListener('input', (e) => {
  e.target.setCustomValidity('');
  e.target.removeAttribute('aria-invalid');
});

document.getElementById('profile-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const nameInput = document.getElementById('pf-name');
  const rawName = nameInput.value.trim().replace(/^agent:/, '');
  if (!rawName || !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/.test(rawName)) {
    nameInput.setCustomValidity('Use letters, numbers, dashes, or underscores (e.g. cord or codex-review).');
    nameInput.setAttribute('aria-invalid', 'true');
    nameInput.reportValidity();
    nameInput.focus();
    return;
  }
  const selCwd = document.getElementById('pf-cwd-select').value;
  const cwd = selCwd === '__custom__'
    ? document.getElementById('pf-cwd-custom').value.trim()
    : selCwd;
  const selSession = document.getElementById('pf-session-select').value;
  const sessionId = selSession === '__custom__'
    ? document.getElementById('pf-session-custom').value.trim()
    : selSession;
  const permRadio = document.querySelector('input[name="permission_mode"]:checked');
  const payload = {
    agent_id: `agent:${rawName}`,
    runtime: selectedRuntime(),
    permission_mode: permRadio ? permRadio.value : '',
    cwd,
    session_id: sessionId,
    require_linked_session: Boolean(document.getElementById('pf-require-linked') && document.getElementById('pf-require-linked').checked),
    remote_exposed: Boolean(document.getElementById('pf-remote-exposed') && document.getElementById('pf-remote-exposed').checked),
    allowed_tools: document.getElementById('pf-tools').value.trim(),
    max_rounds: document.getElementById('pf-rounds').value,
    max_run_minutes: document.getElementById('pf-minutes').value,
    default_model: document.getElementById('pf-model').value.trim(),
    runtime_bin: (document.getElementById('pf-runtime-bin') && document.getElementById('pf-runtime-bin').value.trim()) || '',
  };
  const saveBtn = document.getElementById('pf-save');
  saveBtn.disabled = true;
  try {
    const r = await fetch('/api/handoffs/profiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Campy-Board': '1' },
      body: JSON.stringify(payload),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const err = (body && body.error) || {};
      setMessage(`Could not save profile: ${err.message || body.detail || r.status}`, true);
      return;
    }
    setMessage(`Saved ${payload.agent_id} (${runtimeLabel(payload.runtime)}).`);
    setFormVisible(false);
    loadProfiles();
  } catch (err) {
    setMessage(`Could not save profile: ${err}`, true);
  } finally {
    saveBtn.disabled = false;
  }
});

document.getElementById('toggle-new-handoff').addEventListener('click', () => {
  const panel = document.getElementById('new-handoff-panel');
  const btn = document.getElementById('toggle-new-handoff');
  const opening = panel.classList.contains('hidden');
  panel.classList.toggle('hidden', !opening);
  btn.setAttribute('aria-expanded', opening ? 'true' : 'false');
  if (opening) {
    populateHandoffAgentSelects(cachedProfiles);
    document.getElementById('nh-goal').focus();
  }
});
document.getElementById('nh-cancel').addEventListener('click', () => {
  document.getElementById('new-handoff-panel').classList.add('hidden');
  document.getElementById('toggle-new-handoff').setAttribute('aria-expanded', 'false');
});
const reviewToggle = document.getElementById('nh-review');
function setReviewMode() {
  populateHandoffAgentSelects(cachedProfiles);
  document.getElementById('nh-review-fields').classList.toggle('hidden', !reviewToggle.checked);
  for (const name of ['nh-require-read','nh-action']) {
    document.getElementById(name).disabled = reviewToggle.checked;
  }
}
reviewToggle.addEventListener('change', setReviewMode);
let pendingReview;
document.getElementById('new-handoff-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const toAgent = document.getElementById('nh-to').value.trim();
  const goal = document.getElementById('nh-goal').value.trim();
  const summary = document.getElementById('nh-summary').value.trim();
  if (!toAgent || !goal || !summary) {
    setMessage('Title, assignee, and brief are required.', true);
    return;
  }
  const btn = document.getElementById('nh-submit');
  btn.disabled = true;
  try {
    const from = document.getElementById('nh-from').value.trim() || 'human:board';
    const managed = reviewToggle.checked;
    let payload = {goal, summary, to_agent:toAgent, from_agent:from,
      domain:document.getElementById('nh-domain').value.trim(),
      skills:document.getElementById('nh-skills').value.trim(),
      requires_file_read:document.getElementById('nh-require-read').checked,
      expected_action:document.getElementById('nh-action').value.trim()};
    if (managed) {
      const fallback = document.getElementById('nh-alternate').value;
      const evidence = document.getElementById('nh-evidence').value.trim();
      const primaryPlanId = cachedProfiles.find(p => p.agent_id === toAgent)?.active_session?.bound_plan_id;
      if (!fallback || !evidence || from === 'human:board' || new Set([toAgent, fallback, from]).size !== 3)
        throw new Error('Select three distinct agents and include evidence.');
      const campyReview = {primary:toAgent, primaryPlanId, fallback, callback:from, goal, evidence,
        domain:payload.domain, skills:payload.skills.split(',').map(s => s.trim()).filter(Boolean)};
      const key = JSON.stringify([summary, campyReview]);
      if (pendingReview?.key !== key) pendingReview = {key, id:crypto.randomUUID()};
      payload = {jsonrpc:'2.0', id:crypto.randomUUID(), method:'message/send',
        params:{message:{kind:'message', role:'user', messageId:pendingReview.id,
          parts:[{kind:'text', text:summary}], metadata:{campyReview}}}};
    }
    const r = await fetch(managed ? '/api/handoffs/a2a' : '/api/handoffs/create', {
      method:'POST', headers:{'Content-Type':'application/json','X-Campy-Board':'1'},
      body:JSON.stringify(payload),
    });
    const body = await r.json();
    if (!r.ok || body.error) throw new Error(body.error?.message || body.detail || r.status);
    pendingReview = null;
    e.target.reset();
    setReviewMode();
    document.getElementById('new-handoff-panel').classList.add('hidden');
    document.getElementById('toggle-new-handoff').setAttribute('aria-expanded', 'false');
    setMessage(managed ? `Review submitted · ${body.result.contextId}` : `Sent ${body.handoff_id} to ${toAgent} (${body.status}).`);
    load();
  } catch (err) {
    setMessage(`Could not create handoff: ${err}`, true);
  } finally {
    btn.disabled = false;
  }
});

// --- Phase 4: Cross-Machine & Transport panel ---
let cachedRemote = null;

async function remoteTrustAction(inst, action, outboundPolicy) {
  const msg = action === 'revoke'
    ? `Revoke trust for ${inst.display_name} (${inst.installation_id})? Inbound messages from it will be rejected.`
    : `Set ${inst.display_name} (${inst.installation_id}) to trusted with outbound policy "${outboundPolicy}"?`;
  if (!window.confirm(msg)) return;
  try {
    const r = await fetch(`/api/handoffs/remote/installations/${encodeURIComponent(inst.installation_id)}/trust`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Campy-Board': '1' },
      body: JSON.stringify({
        action,
        outbound_policy: outboundPolicy,
        expected_fingerprint: inst.key_fingerprint || '',
      }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const err = (body && body.error) || {};
      setMessage(`Trust update failed: ${err.message || body.detail || r.status}`, true);
    } else {
      setMessage(`Updated ${inst.display_name} (${action === 'revoke' ? 'revoked' : outboundPolicy}).`);
    }
  } catch (e) {
    setMessage(`Trust update failed: ${e}`, true);
  }
  loadRemote();
}

async function remoteDeliveryAction(d, verb) {
  const msg = verb === 'approve'
    ? `Approve outbound delivery ${d.message_id} to ${d.to_global_agent}?`
    : `Cancel outbound delivery ${d.message_id}?`;
  if (!window.confirm(msg)) return;
  try {
    const r = await fetch(`/api/handoffs/remote/deliveries/${encodeURIComponent(d.message_id)}/${verb}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Campy-Board': '1' },
      body: JSON.stringify({}),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const err = (body && body.error) || {};
      setMessage(`Delivery ${verb} failed: ${err.message || body.detail || r.status}`, true);
    } else {
      setMessage(`${d.message_id}: now ${body.delivery_state || verb}`);
    }
  } catch (e) {
    setMessage(`Delivery ${verb} failed: ${e}`, true);
  }
  loadRemote();
  load();
}

function renderRemote(data) {
  cachedRemote = data;
  const transport = (data && data.transport) || { enabled: false, mode: 'local_only' };
  const installations = (data && data.installations) || [];
  const agents = (data && data.remote_agents) || [];
  const deliveries = (data && data.deliveries) || [];
  const counts = (data && data.delivery_counts) || {};

  const badge = document.getElementById('remote-transport-badge');
  if (badge) {
    badge.textContent = transport.enabled ? `Transport: ${transport.repo || 'Configured'}` : 'Local-Only';
    badge.className = transport.enabled ? 'badge badge-remote' : 'badge badge-local';
  }

  const summaryEl = document.getElementById('remote-summary');
  if (summaryEl) {
    const parts = [
      `${installations.length} machine${installations.length === 1 ? '' : 's'}`,
      `${agents.length} remote agent${agents.length === 1 ? '' : 's'}`,
      `${deliveries.length} cross-machine deliver${deliveries.length === 1 ? 'y' : 'ies'}`,
    ];
    if (counts.AWAITING_APPROVAL) parts.push(`${counts.AWAITING_APPROVAL} awaiting approval`);
    if (counts.FAILED) parts.push(`${counts.FAILED} failed`);
    summaryEl.textContent = installations.length || deliveries.length
      ? parts.join(' · ')
      : 'Local-only mode — no remote installations or cross-machine deliveries recorded yet.';
  }

  // Populate machine filter without losing user selection
  const machineSel = document.getElementById('remote-filter-machine');
  const prevMachine = machineSel ? machineSel.value : '';
  if (machineSel) {
    machineSel.replaceChildren(el('option', { value: '', text: 'All machines' }));
    for (const inst of installations) {
      machineSel.append(el('option', {
        value: inst.installation_id,
        text: `${inst.display_name}${inst.is_local ? ' (This Mac)' : ''}`,
      }));
    }
    if (prevMachine && [...machineSel.options].some(o => o.value === prevMachine)) {
      machineSel.value = prevMachine;
    }
  }

  const filterMachine = machineSel ? machineSel.value : '';
  const stateSel = document.getElementById('remote-filter-state');
  const filterState = stateSel ? stateSel.value : '';

  const instBox = document.getElementById('remote-installations');
  if (instBox) {
    instBox.replaceChildren();
    const visibleInsts = installations.filter(i => !filterMachine || i.installation_id === filterMachine);
    for (const inst of visibleInsts) {
      const instAgents = agents.filter(a => a.installation_id === inst.installation_id);
      const actions = [];
      if (!inst.is_local) {
        if (inst.trust_state !== 'trusted' || inst.outbound_policy !== 'auto') {
          const autoBtn = el('button', { type: 'button', class: 'btn-chip', text: 'Trust (Auto)' });
          autoBtn.addEventListener('click', () => remoteTrustAction(inst, 'trust', 'auto'));
          actions.push(autoBtn);
        }
        if (inst.trust_state !== 'trusted' || inst.outbound_policy !== 'approve_each') {
          const apprBtn = el('button', { type: 'button', class: 'btn-chip', text: 'Approve Each' });
          apprBtn.addEventListener('click', () => remoteTrustAction(inst, 'trust', 'approve_each'));
          actions.push(apprBtn);
        }
        if (inst.trust_state !== 'revoked') {
          const revBtn = el('button', { type: 'button', class: 'btn-chip danger', text: 'Revoke' });
          revBtn.addEventListener('click', () => remoteTrustAction(inst, 'revoke', 'deny'));
          actions.push(revBtn);
        }
      }
      const agentNodes = instAgents.map(a => el('div', { class: 'remote-agent-row' },
        el('span', { class: `dot ${a.availability || 'offline'}`, 'aria-hidden': 'true' }),
        el('strong', { text: a.display_name }),
        el('span', { class: 'badge', text: a.runtime }),
        el('span', { class: 'badge badge-remote', text: a.delivery_mode }),
        a.last_seen_at ? el('span', { class: 'muted', text: isoAgo(a.last_seen_at) }) : null));

      instBox.append(el('div', { class: 'remote-card' },
        el('div', { class: 'profile-card-head' },
          el('div', { class: 'row' },
            el('span', { class: `dot ${inst.availability || 'offline'}`, 'aria-hidden': 'true' }),
            el('span', { class: 'profile-name', text: inst.display_name }),
            inst.is_local
              ? el('span', { class: 'badge badge-local', text: 'Local' })
              : el('span', { class: 'badge badge-remote', text: inst.transport_name || 'Remote' }),
            el('span', { class: `badge badge-${inst.trust_state}`, text: inst.trust_state }),
            !inst.is_local ? el('span', { class: 'badge', text: `policy: ${inst.outbound_policy}` }) : null),
          el('div', { class: 'card-actions' }, ...actions)),
        el('div', { class: 'profile-meta', text: [
          inst.installation_id,
          inst.key_fingerprint ? `key ${inst.key_fingerprint.slice(0, 12)}` : '',
          inst.last_seen_at ? `seen ${isoAgo(inst.last_seen_at)}` : '',
        ].filter(Boolean).join(' · ') }),
        agentNodes.length ? el('div', { class: 'remote-agent-list' }, ...agentNodes) : null));
    }
  }

  const delivBox = document.getElementById('remote-deliveries');
  if (delivBox) {
    delivBox.replaceChildren();
    const visibleDelivs = deliveries.filter(d => {
      if (filterMachine && d.from_installation !== filterMachine && d.to_installation !== filterMachine) return false;
      if (filterState && d.delivery_state !== filterState) return false;
      return true;
    });
    for (const d of visibleDelivs) {
      const dActions = [];
      if (d.direction === 'outbound' && d.delivery_state === 'AWAITING_APPROVAL') {
        const approveBtn = el('button', { type: 'button', class: 'btn-primary btn-sm', text: 'Approve & Queue' });
        approveBtn.addEventListener('click', () => remoteDeliveryAction(d, 'approve'));
        dActions.push(approveBtn);
      }
      if (d.direction === 'outbound' && (d.delivery_state === 'AWAITING_APPROVAL' || d.delivery_state === 'QUEUED' || d.delivery_state === 'PUBLISHED')) {
        const cancelBtn = el('button', { type: 'button', class: 'btn-chip danger', text: 'Cancel' });
        cancelBtn.addEventListener('click', () => remoteDeliveryAction(d, 'cancel'));
        dActions.push(cancelBtn);
      }
      delivBox.append(el('div', { class: 'delivery-row' },
        el('div', { class: 'row' },
          el('span', { class: `badge rd-${d.delivery_state}`, text: d.delivery_state }),
          el('span', { class: 'badge', text: d.direction }),
          el('strong', { text: `${d.from_global_agent || d.from_machine} → ${d.to_global_agent || d.to_machine}` }),
          d.external_ref ? el('span', { class: 'plan-card-id', text: d.external_ref }) : null,
          el('span', { class: 'muted', text: d.updated_at ? when(d.updated_at) : '' }),
          ...dActions),
        d.last_error ? el('div', { class: 'delivery-error', text: `Error: ${d.last_error}` }) : null));
    }
  }
}

async function loadRemote() {
  try {
    const r = await fetch('/api/handoffs/remote', { cache: 'no-store' });
    if (!r.ok) return;
    renderRemote(await r.json());
  } catch (_) {}
}

const _rfm = document.getElementById('remote-filter-machine');
if (_rfm) _rfm.addEventListener('change', () => cachedRemote && renderRemote(cachedRemote));
const _rfs = document.getElementById('remote-filter-state');
if (_rfs) _rfs.addEventListener('change', () => cachedRemote && renderRemote(cachedRemote));

renderPermRadios('claude', null);
loadProfiles();
loadRemote();
load();
schedule();
