/* global getComputedStyle */
import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

process.env.FLOTILLA_MOCK = '1';
const server = await createServer({
  cacheDir: process.argv[2],
  logLevel: 'error',
  server: { host: '127.0.0.1', port: 0 },
});
const started_ts = '2026-01-10T12:15:00.000Z';
const identity = { started_ts, pid: 43210, pid_start: 87321 };
const job = {
  ...identity,
  name: 'import',
  id: 'r8',
  session: 'w1',
  log: '/tmp/import.log',
  state: 'running',
  stall_minutes: 15,
  last_progress_ts: started_ts,
  last_line_ts: started_ts,
  progress: { done: 1, total: 4, eta: '3 min', note: 'Importing batch 1' },
  from_before_restart: false,
  pause_reason: null,
  summary: null,
  ended_ts: null,
  outcome: null,
  last_lines: null,
};
const jobs = [
  job,
  {
    ...job,
    name: 'archive',
    id: 'r7',
    pid: null,
    pid_start: null,
    state: 'paused',
    pause_reason: 'cooldown',
    progress: { done: 17, unit: 'files' },
  },
  {
    ...job,
    name: 'legacy',
    id: 'r6',
    pid_start: null,
    state: 'stalled',
    from_before_restart: true,
    progress: null,
  },
];

async function scenario(browser, base, surface) {
  const phone = surface === 'cards';
  const page = await browser.newPage({
    viewport: phone ? { width: 390, height: 844 } : { width: 1550, height: 950 },
  });
  page.setDefaultTimeout(7500);
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  snapshot.sessions.w1.runs = jobs;
  snapshot.sessions = { w1: snapshot.sessions.w1 };
  const stops = [];
  let reads = 0;
  let pending;
  let text = 'alpha\nBeta\n[<em>literal</em>]\n';
  await page.route('**/api/board', (route) => route.fulfill({ json: snapshot }));
  await page.route('**/api/sessions/w1/doing', (route) =>
    route.fulfill({
      json: {
        activity: snapshot.sessions.w1.activity,
        tasks: [],
        subagents: [],
        background_tasks: [],
        movable_tools: [],
        jobs: [],
        runs: jobs,
      },
    }),
  );
  const finished = {
    ...job,
    id: 'r5',
    name: 'finished-job',
    state: 'ended',
    ended_ts: started_ts,
    outcome: 'finished',
  };
  await page.route('**/api/runs', (route) => route.fulfill({ json: [...jobs, finished] }));
  await page.route('**/api/runs/*/log', (route) => {
    reads++;
    if (pending && route.request().url().endsWith('/r8/log')) {
      pending.resolve(route);
      return;
    }
    if (!route.request().url().endsWith('/r8/log'))
      return route.fulfill({ json: { text: 'another job\n', truncated: false } });
    if (reads === 1) return route.fulfill({ status: 409, json: { detail: 'log unavailable' } });
    return route.fulfill({ json: { text, truncated: true } });
  });
  await page.route('**/api/runs/*/stop', (route) => {
    stops.push([
      route.request().method(),
      new URL(route.request().url()).pathname,
      route.request().postDataJSON(),
    ]);
    return route.fulfill({ json: { id: 'p1', outcome: 'terminated', pids: [identity.pid] } });
  });
  try {
    await page.goto(
      base + { cards: 'sessions', doing: 'sessions/w1/chat', runs: 'runs' }[surface],
      { waitUntil: 'domcontentloaded' },
    );
    await page
      .getByText(/\barchive\b/)
      .filter({ visible: true })
      .first()
      .waitFor();
    if (surface !== 'runs') {
      const bar = page.getByRole('progressbar', { name: 'import progress', exact: true });
      await bar.first().waitFor();
      assert.equal(await bar.count(), 1);
      assert.equal(await bar.getAttribute('aria-valuenow'), '25');
      assert.match(await page.locator('body').innerText(), /ETA 3 min/);
      assert.match(await page.locator('body').innerText(), /17\s*files/);
      assert.match(await page.locator('body').innerText(), /paused/i);
      assert.match(await page.locator('body').innerText(), /stalled/i);
      if (phone) assert.match(await page.locator('body').innerText(), /npm test/);
      assert.equal(await page.getByRole('progressbar', { name: /archive|legacy/ }).count(), 0);
    }
    if (phone) return;
    const name = page.getByRole('button', { name: 'import', exact: true });
    if (surface === 'doing') await name.press('Enter');
    else await name.click();
    await page
      .getByText(/log unavailable/i)
      .first()
      .waitFor();
    const modal = page.getByRole('dialog').first();
    for (const label of ['Log path', 'Started', 'Elapsed', 'PID', 'Stall timeout', 'Note']) {
      await modal.getByText(label, { exact: true }).waitFor();
    }
    await modal.getByRole('button', { name: 'Copy log path' }).waitFor();
    await modal.getByText('/tmp/import.log', { exact: true }).waitFor();
    await modal.getByText('Importing batch 1', { exact: true }).waitFor();
    await modal.getByText(/alpha/).first().waitFor();
    assert.match(await modal.innerText(), /truncat|last 64/i);
    const search = modal.locator('input:visible').first();
    await search.fill('beTA');
    assert.match(await modal.innerText(), /Beta/);
    assert.doesNotMatch(await modal.innerText(), /alpha|literal/);
    await search.fill('[');
    assert.match(await modal.innerText(), /\[<em>literal<\/em>\]/);
    assert.doesNotMatch(await modal.innerText(), /alpha|Beta/);
    await search.fill('');
    text += 'new-line\n';
    await modal
      .getByText(/new-line/)
      .first()
      .waitFor();
    for (const token of ['alpha', 'Beta', 'new-line'])
      assert.equal((await modal.innerText()).split(token).length, 2);
    text += 'ordinary line\n'.repeat(250) + 'follow-bottom\n';
    const tail = modal.getByText(/follow-bottom/).first();
    await tail.waitFor();
    const scroll = await tail.evaluateHandle((element) => {
      for (let node = element; node; node = node.parentElement) {
        if (
          node.scrollHeight > node.clientHeight &&
          /auto|scroll/.test(getComputedStyle(node).overflowY)
        )
          return node;
      }
      throw new Error('No scrollable log');
    });
    await page.waitForFunction(
      (node) => node.scrollHeight - node.clientHeight - node.scrollTop < 4,
      scroll,
    );
    await scroll.evaluate((node) => {
      node.scrollTop = 0;
    });
    text += 'keep-position\n';
    await modal
      .getByText(/keep-position/)
      .first()
      .waitFor();
    assert.equal(await scroll.evaluate((node) => node.scrollTop), 0);
    const stop = modal.getByRole('button', { name: /stop/i }).first();
    for (const cancel of [true, false]) {
      await stop.click();
      await page
        .getByText(/SIGTERM/)
        .first()
        .waitFor();
      const confirmation = page
        .getByRole('dialog')
        .filter({ hasText: /SIGKILL/ })
        .last();
      const content = await confirmation.innerText();
      for (const token of ['import', '43210', 'SIGTERM', 'SIGKILL'])
        assert.ok(content.includes(token), content);
      await confirmation
        .getByRole('button', { name: cancel ? /cancel/i : /stop|confirm|ok/i })
        .last()
        .click();
      if (cancel) assert.deepEqual(stops, []);
    }
    await page
      .getByText(/terminated/i)
      .first()
      .waitFor();
    assert.deepEqual(stops, [['POST', '/api/runs/r8/stop', identity]]);
    pending = Promise.withResolvers();
    const stale = await Promise.race([
      pending.promise,
      page.waitForTimeout(6000).then(() => {
        throw new Error('No visible refresh');
      }),
    ]);
    await modal.getByRole('button', { name: 'Close', exact: true }).click();
    await modal.waitFor({ state: 'hidden' });
    const closed = reads;
    await page.waitForTimeout(2300);
    assert.equal(reads, closed);
    await page.getByText('archive', { exact: true }).filter({ visible: true }).first().click();
    await modal
      .getByText(/another job/)
      .first()
      .waitFor();
    await stale
      .fulfill({ json: { text: 'stale import response', truncated: false } })
      .catch(() => {});
    await page.waitForTimeout(150);
    assert.match(await modal.innerText(), /another job/);
    assert.doesNotMatch(await modal.innerText(), /stale import/);
    assert.equal(await modal.getByRole('button', { name: /stop/i, disabled: false }).count(), 0);
    for (const label of surface === 'runs' ? ['legacy', 'finished-job'] : ['legacy']) {
      await modal.getByRole('button', { name: 'Close', exact: true }).click();
      await modal.waitFor({ state: 'hidden' });
      await page.getByText(label, { exact: true }).filter({ visible: true }).first().click();
      await modal
        .getByText(/another job/)
        .first()
        .waitFor();
      assert.equal(await modal.getByRole('button', { name: /stop/i, disabled: false }).count(), 0);
    }
  } catch (error) {
    throw new Error(
      surface + ': ' + error.message + '\n' + (await page.locator('body').innerText()).slice(-1400),
    );
  } finally {
    await page.close();
  }
}

try {
  await server.listen();
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const results = await Promise.allSettled(
      ['runs', 'doing', 'cards'].map((surface) =>
        scenario(browser, server.resolvedUrls.local[0], surface),
      ),
    );
    assert.deepEqual(
      results.filter((r) => r.status === 'rejected').map((r) => r.reason.message),
      [],
    );
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
