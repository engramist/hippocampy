// Run with Node and playwright-core on the module path. Set CHROME_PATH to use
// a non-default Chrome installation. All fetches are fulfilled with fixtures.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFile } = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright-core');

const staticDir = path.join(__dirname, '..', 'web', 'static');
const profiles = {
  profiles: [
    { agent_id: 'agent:review', runtime: 'codex', cwd: '/work/review', active_session: { session_id: 'abc12345', title: 'Review session' } },
    { agent_id: 'agent:coach', runtime: 'claude', cwd: '/work/coach', session_state: 'relink_required' },
    { agent_id: 'agent:writer', runtime: 'codex', cwd: '/work/writer' },
  ],
  allowed_roots: ['/work/review', '/work/coach', '/work/writer'],
};

const handoff = {
  handoff_id: 'h1',
  to_agent: 'agent:review',
  from_agent: 'human:board',
  status: 'NEEDS_HUMAN',
  created_at: '2026-12-21T12:00:00Z',
  needs_human_reason: 'Exact session missing',
  expected_action: { text: 'Review the change' },
  actions: { retry: true, cancel: true },
};

async function openDetails(page, summary) {
  await summary.focus();
  await page.keyboard.press('Enter');
  await summary.locator('..').evaluate(node => {
    if (!node.open) throw new Error('Enter did not open the disclosure');
  });
}

test('compact board disclosures persist through refresh and keep existing actions', async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    let boardReads = 0;
    let profileReads = 0;
    let retryBody;
    let status = 'NEEDS_HUMAN';
    await page.route('http://campy.test/**', async route => {
      const { pathname } = new URL(route.request().url());
      switch (pathname) {
        case '/':
          await route.fulfill({ path: path.join(staticDir, 'handoff-board.html') });
          break;
        case '/static/handoff-board.css':
        case '/static/handoff-board.js':
          await route.fulfill({ path: path.join(staticDir, path.basename(pathname)) });
          break;
        case '/api/handoffs/profiles':
          profileReads += 1;
          const snapshot = structuredClone(profiles);
          if (profileReads > 1) snapshot.profiles[0].active_session.title = 'Updated review session';
          await route.fulfill({ json: snapshot });
          break;
        case '/api/handoffs/remote':
          await route.fulfill({ json: {
            transport: { enabled: false, mode: 'local_only' },
            installations: [], remote_agents: [], deliveries: [], delivery_counts: {},
          } });
          break;
        case '/api/handoffs/board':
          boardReads += 1;
          await route.fulfill({ json: { plans: [{
            plan_id: 'p1', plan_goal: boardReads > 1 ? 'Review compact board update' : 'Review compact board', domain: 'Campy', open: 1,
            handoffs: [{ ...handoff, status }],
          }] } });
          break;
        case '/api/handoffs/h1/retry':
          retryBody = route.request().postDataJSON();
          assert.equal(route.request().headers()['x-campy-board'], '1');
          status = 'PENDING';
          await route.fulfill({ json: { status } });
          break;
        default:
          await route.fulfill({ status: 404 });
      }
    });
    await page.goto('http://campy.test/');
    await page.getByRole('button', { name: 'Pause', exact: true }).click();
    await page.getByText('3 agents', { exact: true }).waitFor();
    assert.equal(await page.locator('.profile-group').count(), 2);
    const codex = page.locator('.profile-group').filter({ hasText: 'Codex CLI' });
    const agent = codex.locator('.profile-row').filter({ hasText: 'agent:review' });
    assert.equal(await codex.locator('summary').first().locator('.col-count').textContent(), '2');
    assert.equal(await agent.locator('summary').isVisible(), false);
    assert.equal(await page.getByText('1 to relink').isVisible(), true);
    await openDetails(page, codex.locator('summary').first());
    assert.equal(await agent.getByText('Linked', { exact: true }).isVisible(), true);
    assert.equal(await agent.getByRole('button', { name: 'Edit', exact: true }).isVisible(), false);
    await openDetails(page, agent.locator('summary'));
    await agent.getByText('Review session (abc12345)').waitFor();
    assert.equal(await agent.getByRole('button', { name: 'Copy prompt' }).isVisible(), true);

    const card = page.locator('.plan-card');
    const cardSummary = card.locator('summary').first();
    await cardSummary.getByText('NEEDS_HUMAN').waitFor();
    assert.equal(await cardSummary.getByText('agent:review', { exact: false }).isVisible(), true);
    assert.ok(await cardSummary.locator('time').textContent());
    assert.equal(await card.getByRole('button', { name: 'Retry' }).isVisible(), false);
    await openDetails(page, cardSummary);
    await card.getByText('Exact session missing').waitFor();
    await openDetails(page, card.locator('.plan-card-history > summary'));
    await card.getByRole('button', { name: 'Edit tags' }).click();
    const domain = card.getByRole('textbox', { name: 'Domain' });
    await domain.fill('Draft domain');
    await card.getByRole('checkbox', { name: 'reset rounds' }).check();

    // Refresh without transferring focus to the Refresh button.
    await domain.focus();
    await domain.evaluate(node => node.setSelectionRange(1, 3));
    await page.getByRole('button', { name: 'Refresh', exact: true }).evaluate(button => button.click());
    await card.getByText('Review compact board update').waitFor();
    await agent.getByText('Updated review session (abc12345)').waitFor();
    assert.ok(boardReads >= 2 && profileReads >= 2);
    assert.equal(await domain.inputValue(), 'Draft domain');
    assert.deepEqual(await domain.evaluate(node => [node === document.activeElement, node.selectionStart, node.selectionEnd]), [true, 1, 3]);
    assert.equal(await card.locator('.plan-card-history').evaluate(node => node.open), true);
    assert.equal(await agent.getByRole('button', { name: 'Edit', exact: true }).isVisible(), true);

    page.once('dialog', dialog => dialog.accept());
    await card.getByRole('button', { name: 'Retry' }).click();
    await page.locator('.col-QUEUED .plan-card[open]').waitFor();
    assert.deepEqual(retryBody, { reset_rounds: true });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    await agent.getByRole('button', { name: 'Edit', exact: true }).click();
    assert.equal(await page.locator('#pf-name').inputValue(), 'review');
  } finally {
    await browser.close();
  }
});
