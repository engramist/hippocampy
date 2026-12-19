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

function attemptsTable(attempts) {
  if (!attempts || !attempts.length) return null;
  const head = el('tr', {}, ...['#', 'status', 'runtime', 'session in → out', 'drift', 'context',
    'started', 'ended', 'exit', 'heartbeat', 'lease'].map(t => el('th', { text: t })));
  const rows = attempts.map(a => el('tr', {},
    el('td', { text: a.attempt_no }),
    el('td', { text: a.status + (a.process_live ? ' (process live)' : '') }),
    el('td', { text: [a.runtime, a.cli_version].filter(Boolean).join(' ') }),
    el('td', { class: 'id', text: `${a.session_id_in || 'new'} → ${a.session_id_out || '…'}` }),
    el('td', { class: a.basis_drift && a.basis_drift !== 'none' ? 'drift' : '', text: a.basis_drift || '—' }),
    el('td', { text: ago(a.context_age_s) }),
    el('td', { text: when(a.started_at) }),
    el('td', { text: when(a.ended_at) }),
    el('td', { text: [a.exit_class, a.exit_code].filter(x => x !== null && x !== undefined).join(' ') || '—' }),
    el('td', { text: a.heartbeat_age_s === null ? '—' : `${ago(a.heartbeat_age_s)} ago` }),
    el('td', { text: a.status === 'running' ? ago(-a.lease_expires_in_s) : '—' }),
  ));
  return el('table', {}, el('thead', {}, head), el('tbody', {}, ...rows));
}

function handoffNode(h) {
  const p = h.provenance || {};
  const f = h.freshness || {};
  const from = [p.source || h.from_agent || 'a person', p.app ? `in ${p.app}` : null,
    p.identity_verified ? 'verified' : 'not verified'].filter(Boolean).join(' ');

  const actions = el('span', { class: 'row' });
  if (h.actions && h.actions.retry) {
    const reset = el('input', { type: 'checkbox', id: `reset-${h.handoff_id}` });
    const btn = el('button', { class: 'primary', type: 'button', text: 'Retry' });
    btn.addEventListener('click', () => act('retry', h, reset.checked));
    actions.append(btn, el('label', { class: 'kv' }, reset, ' reset rounds'));
  }
  if (h.actions && h.actions.cancel) {
    const btn = el('button', { class: 'danger', type: 'button', text: 'Cancel' });
    btn.addEventListener('click', () => act('cancel', h));
    actions.append(btn);
  }

  const drift = f.basis_drift && f.basis_drift !== 'none';
  return el('div', { class: 'handoff' },
    el('div', { class: 'row' },
      el('span', { class: `badge s-${h.status}`, text: h.status }),
      el('b', { text: `${h.from_agent || 'person'} → ${h.to_agent}` }),
      kv('round', h.round_num !== null && h.round_num !== undefined ? `${h.round_num}/${h.round_limit ?? '?'}` : null),
      kv('outcome', h.outcome),
      kv('reason', h.needs_human_reason, 'drift'),
      el('span', { class: 'id', text: h.handoff_id }),
      actions),
    el('div', { class: 'row' },
      kv('from', from),
      kv('origin', p.origin_kind),
      kv('observed', when(p.observed_at)),
      kv('version', p.source_version),
      kv('evidence', p.evidence_ref)),
    el('div', { class: 'row' },
      kv('basis', f.basis_branch ? `${f.basis_branch}@${f.basis_commit || '?'}` : f.basis_commit),
      kv('plan hash', f.basis_plan_hash),
      kv('context age', ago(f.context_age_s)),
      kv('drift at claim', f.basis_drift, drift ? 'drift' : null),
      kv('reviewed', f.reviewed_commit),
      kv('verdict on current basis', f.verdict_basis_current === null || f.verdict_basis_current === undefined
        ? null : (f.verdict_basis_current ? 'yes' : 'no'), f.verdict_basis_current === false ? 'drift' : null),
      kv('pending for', f.pending_age_s === null ? null : ago(f.pending_age_s)),
      kv('backstop', f.backstop_in_s === null ? null : ago(-f.backstop_in_s)),
      kv('replies to', h.reply_to_handoff_id),
      kv('follow-up', h.follow_up_handoff_id)),
    quote('Summary', h.summary),
    quote('Expected action', h.expected_action),
    quote('Response', h.response_summary),
    attemptsTable(h.attempts));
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
  main.replaceChildren();
  if (!data.plans || !data.plans.length) {
    main.append(emptyOnboardingCard());
    return;
  }
  for (const plan of data.plans) {
    main.append(el('section', { class: 'plan' },
      el('h2', {}, plan.plan_goal ? `${plan.plan_goal} ` : '', el('span', { class: 'id', text: plan.plan_id || '(no plan)' })),
      el('div', { class: 'kv', text: `${plan.open} open · ${plan.handoffs.length} in window` }),
      ...plan.handoffs.map(handoffNode)));
  }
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
document.getElementById('refresh').addEventListener('click', () => { load(); loadProfiles(); });
document.getElementById('window').addEventListener('change', load);
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && !paused) load(); });

// --- Agent Profiles panel ---
const RUNTIME_META = {
  claude: { label: 'Claude Code', mode: 'Auto-wake', modeCls: 'push', app: 'claude-desktop' },
  codex: { label: 'Codex CLI', mode: 'Auto-wake', modeCls: 'push', app: 'codex-desktop' },
  antigravity: { label: 'Antigravity', mode: 'Desktop / MCP', modeCls: 'pull', app: 'antigravity' },
  copilot_desktop: { label: 'Microsoft Copilot (Desktop)', mode: 'Desktop / MCP', modeCls: 'pull', app: 'copilot-desktop' },
};
let sessionFetchSeq = 0;
function runtimeLabel(rt) {
  return (RUNTIME_META[rt] && RUNTIME_META[rt].label) || rt || '?';
}

const PERM_OPTIONS = {
  claude: [
    ['acceptEdits', 'Can edit files (recommended)', 'Runs tools & edits files in the chosen repo'],
    ['plan', 'Read-only / Plan mode', 'Reviews code & plans without modifying files'],
  ],
  codex: [
    ['workspace-write', 'Workspace write (recommended)', 'Edits files inside the chosen repo sandbox'],
    ['read-only', 'Read-only', 'Inspects code & reviews without modifying files'],
  ],
  antigravity: [
    ['workspace-write', 'Can edit files (recommended)', 'Works in the chosen repo when picking up handoffs'],
    ['read-only', 'Read-only / Review', 'Reviews & advises without modifying files'],
  ],
  copilot_desktop: [
    ['workspace-write', 'Can edit files (recommended)', 'Works in the chosen repo when picking up handoffs'],
    ['read-only', 'Read-only / Review', 'Reviews & advises without modifying files'],
  ],
};
const DEFAULT_CLAUDE_TOOLS =
  'Bash,Read,Edit,Write,MultiEdit,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Agent,TodoWrite,mcp__campy';
const DEFAULT_TURBO_ROUNDS = 10;
const DEFAULT_TURBO_MINUTES = 120;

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
  if (runtime === 'claude' || runtime === 'codex' || runtime === 'antigravity') {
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
  let toolsText = '';
  if (prefill && prefill.allowed_tools_json) {
    try { toolsText = JSON.parse(prefill.allowed_tools_json).join(', '); } catch (_) { toolsText = ''; }
  } else if (!prefill && rt === 'claude') {
    toolsText = DEFAULT_CLAUDE_TOOLS;
  }
  document.getElementById('pf-tools').value = toolsText;
  document.getElementById('pf-rounds').value = (prefill && prefill.max_rounds) || DEFAULT_TURBO_ROUNDS;
  document.getElementById('pf-minutes').value = (prefill && prefill.max_run_minutes) || DEFAULT_TURBO_MINUTES;
  document.getElementById('pf-model').value = (prefill && prefill.default_model) || '';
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

function renderProfiles(data) {
  const profiles = (data && data.profiles) || [];
  cachedRoots = (data && data.allowed_roots) || [];
  document.getElementById('profiles-count').textContent = profiles.length
    ? `${profiles.length} agent${profiles.length === 1 ? '' : 's'} ready for handoffs`
    : 'Register your Claude Code, Codex, Antigravity, or Microsoft Copilot agents here to enable handoffs.';
  const box = document.getElementById('profiles-list');
  box.replaceChildren();
  for (const p of profiles) {
    const meta = RUNTIME_META[p.runtime] || { label: p.runtime || '?', mode: '', modeCls: '' };
    const copyBtn = el('button', { type: 'button', class: 'btn-chip', text: 'Copy prompt', title: 'Copy 1-line instruction to link an open chat to this profile' });
    copyBtn.addEventListener('click', () => copyConnectPrompt(p));
    const editBtn = el('button', { type: 'button', text: 'Edit' });
    editBtn.addEventListener('click', () => openProfileForm(p));

    const sess = p.active_session;
    let bindingNode;
    if (sess && sess.session_id) {
      const shortId = String(sess.session_id).slice(0, 8);
      const label = sess.title
        ? `Linked to: "${sess.title}" (${shortId})`
        : `Linked session: ${shortId}${sess.app ? ` · ${sess.app}` : ''}`;
      bindingNode = el('div', { class: 'binding-row linked', title: sess.session_id },
        el('span', { class: 'dot linked', 'aria-hidden': 'true' }),
        el('span', { class: 'binding-text', text: label }));
    } else {
      bindingNode = el('div', { class: 'binding-row unlinked' },
        el('span', { class: 'dot unlinked', 'aria-hidden': 'true' }),
        el('span', { class: 'binding-text', text: 'Not linked to a chat yet — click Edit to pick one or Copy prompt' }));
    }

    box.append(el('div', { class: 'profile-card' },
      el('div', { class: 'profile-card-head' },
        el('div', { class: 'row' },
          el('span', { class: 'profile-name', text: p.agent_id }),
          el('span', { class: 'badge', text: meta.label }),
          meta.mode ? el('span', { class: `mode-pill ${meta.modeCls}`, text: meta.mode }) : null),
        el('div', { class: 'card-actions' }, copyBtn, editBtn)),
      bindingNode,
      el('div', { class: 'profile-meta', text: p.cwd || '—' }),
      el('div', { class: 'row' },
        kv('access', p.permission_mode),
        kv('rounds', p.max_rounds),
        kv('model', p.default_model))));
  }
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
    allowed_tools: document.getElementById('pf-tools').value.trim(),
    max_rounds: document.getElementById('pf-rounds').value,
    max_run_minutes: document.getElementById('pf-minutes').value,
    default_model: document.getElementById('pf-model').value.trim(),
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

renderPermRadios('claude', null);
loadProfiles();
load();
schedule();
