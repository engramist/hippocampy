// Handoff Bus Phase 3: Live Handoff Board (web/routes/handoff_board.py).
//
// Renders /api/handoffs/board every few seconds. Every value is set with
// textContent or as an attribute value, never as HTML: summaries and responses
// are other agents' words. Retry / Cancel POST with the X-Campy-Board header,
// which the server requires for actions.
'use strict';

const REFRESH_MS = 5000;
let paused = false;
let timer = null;
let lastOk = null;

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
  m.className = isError ? 'error' : '';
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

function render(data) {
  const counts = data.counts || {};
  const parts = Object.keys(counts).sort().map(k => `${k} ${counts[k]}`);
  document.getElementById('summary').textContent =
    (parts.length ? parts.join(' · ') : 'No handoffs in this window') +
    (data.dispatcher_enabled === false ? ' · dispatcher off' : '');
  const main = document.getElementById('plans');
  main.replaceChildren();
  if (!data.plans || !data.plans.length) {
    main.append(el('div', { class: 'empty', text: 'No handoffs in this window.' }));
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
document.getElementById('refresh').addEventListener('click', load);
document.getElementById('window').addEventListener('change', load);
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && !paused) load(); });
load();
schedule();
