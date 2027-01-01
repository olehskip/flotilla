import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const ts = '2026-12-28T10:00:00.000Z';
const alert = (id, kind, text, data) => ({
  id,
  kind,
  text,
  data,
  session: 'w1',
  ts,
  seen_ts: null,
  resolved_ts: null,
});
const ask = (id) =>
  alert(id, 'question', 'Choose ' + id + '?', {
    source: 'flotilla',
    question_id: id,
    options: [],
    multi: false,
  });
const button = (scope, name) =>
  scope.getByRole('button', { name, exact: typeof name === 'string' });
const preview = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({
      viewport: { width: Number(process.argv[2]), height: 900 },
    });
    page.setDefaultTimeout(5000);
    const rows = [
      ask('alpha'),
      ask('beta'),
      alert('permission', 'question', 'Allow tool?', {
        source: 'driver',
        driver_question_id: 'p1',
        kind: 'permission',
        questions: [{ question: 'Allow tool?', options: [{ label: 'Allow' }, { label: 'Deny' }] }],
      }),
      alert('secret', 'secret_request', 'Provide key', {
        secret_request_id: 's1',
        name: 'KEY',
        label: 'Key',
        state: 'pending',
        env_var: 'KEY',
      }),
      alert('approval', 'session_start', 'Start worker', {
        request_id: 'r1',
        name: 'worker',
        driver: 'claude',
        status: 'pending_approval',
      }),
    ];
    const board = await (await page.request.get(preview.base + 'api/board')).json();
    board.sessions.w1.running = true;
    board.sessions.w1.capabilities = { ...board.sessions.w1.capabilities, questions: true };
    await page.route('**/api/board', (r) => r.fulfill({ json: board }));
    await page.route('**/api/telegram', (r) =>
      r.fulfill({
        json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
      }),
    );
    const scenario = process.argv[3];
    const posts = [];
    let hold = false;
    let fail = scenario === 'answer';
    let release;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    let held = false;
    const feed = [...rows];
    if (scenario === 'read' || scenario === 'all')
      feed.push({ ...alert('notice', 'session_error', 'Worker stopped', {}), session: null });
    await page.route('**/api/user-alerts*', async (r) => {
      const after = new URL(r.request().url()).searchParams.get('after');
      if (hold) {
        held = true;
        await gate;
      }
      const items = held ? [...feed, ask('gamma')] : feed;
      await r.fulfill({ json: after === null ? items : { items, cursor: held ? 2 : 1 } });
    });
    await page.route(/\/api\/(user-questions\/.*|user-alerts\/(.*\/)?seen)$/, async (r) => {
      const req = r.request();
      if (req.method() !== 'POST') return r.fallback();
      const path = new URL(req.url()).pathname;
      posts.push({ path, body: req.postDataJSON() });
      if (fail) {
        fail = false;
        return r.fulfill({ status: 409, json: { detail: 'Write refused' } });
      }
      hold = true;
      const json = path.endsWith('/user-questions/dismiss')
        ? { dismissed: ['alpha', 'beta'] }
        : path.endsWith('/seen')
          ? { count: 1 }
          : {
              id: 'alpha',
              session: 'w1',
              question: 'Choose alpha?',
              ts,
              answer: scenario === 'answer' ? 'draft' : null,
              answered_ts: scenario === 'answer' ? ts : null,
              dismissed_ts: scenario === 'dismiss' ? ts : null,
            };
      return r.fulfill({ json });
    });
    const read = scenario === 'read' || scenario === 'all';
    const phone = page.viewportSize().width < 600;
    const pending = button(page, /pending questions?$/);
    if (phone && !read) {
      if (scenario === 'bulk') {
        await page.addInitScript(() => {
          globalThis.localStorage.setItem(
            'flotilla.doing',
            JSON.stringify({ phoneCollapseLevel: 1 }),
          );
        });
      }
      await page.goto(preview.base + (scenario === 'bulk' ? 'sessions/w1' : 'sessions'));
      if (scenario === 'bulk') {
        const head = page.locator('.flotilla-session-head').filter({ has: pending });
        await button(head, 'Sections').click({ trial: true });
        assert.ok(await head.evaluate((el) => el.scrollWidth <= el.clientWidth));
      }
      assert.equal(await button(page, '2 pending questions').innerText(), '2 Q');
      await pending.click();
      await page.waitForURL(preview.base + 'needs-me?filter=questions');
    } else {
      await page.goto(preview.base + 'needs-me' + (read ? '' : '?filter=questions'));
    }
    const panel = page.locator('.flotilla-needs-me');
    const cards = panel.locator('.flotilla-needs-me-card');
    const card = (text) => cards.filter({ hasText: text });
    const alpha = card('Choose alpha?');
    const draft = alpha.getByRole('textbox');
    await draft.fill('draft');
    assert.equal(await button(panel, 'Dismiss').count(), 2);
    const count = (n) =>
      panel
        .getByRole('button', { name: new RegExp('^All *\\(' + n + '\\)$') })
        .waitFor({ timeout: 3000 });
    await count(read ? 6 : 5);
    assert.equal(await pending.count(), phone ? 1 : 0);
    if (phone) {
      const bar = page.locator('.flotilla-top-bar');
      assert.ok(await bar.evaluate((el) => el.scrollWidth <= el.clientWidth));
      for (const name of ['Go to a session', /^Notifications/, 'Sections']) {
        await button(bar, name).click({ trial: true });
      }
    }
    if (scenario === 'peek') {
      const url = page.url();
      await button(alpha, /Peek/).click();
      const drawer = page
        .getByRole('dialog')
        .filter({ hasText: 'w1' })
        .filter({ has: button(page, 'Open in tab') });
      await drawer.waitFor();
      await page.keyboard.press('Escape');
      await drawer.waitFor({ state: 'hidden' });
      assert.equal(page.url(), url);
      assert.equal(await draft.inputValue(), 'draft');
    } else {
      if (scenario === 'bulk') {
        const bulk = button(panel, 'Dismiss all questions');
        await bulk.click();
        await button(page, 'Cancel').click();
        assert.deepEqual(posts, []);
        await bulk.click();
        const confirm = page
          .locator('.ant-popconfirm, .ant-modal-confirm, [role=dialog]')
          .filter({ has: button(page, 'Cancel') })
          .last();
        await button(confirm, /Dismiss|OK|Confirm/).click();
      } else if (scenario === 'answer') {
        await button(alpha, /Submit/)
          .and(page.locator('button:not(.ant-btn-loading)'))
          .click();
        await page.getByText('Write refused', { exact: false }).first().waitFor();
        assert.equal(await draft.inputValue(), 'draft');
        await button(alpha, /Submit/)
          .and(page.locator('button:not(.ant-btn-loading)'))
          .click();
      } else if (scenario === 'dismiss') {
        await button(alpha, 'Dismiss').click();
      } else {
        const notice = card('Worker stopped');
        assert.equal(await button(notice, /Peek/).count(), 0);
        await (
          scenario === 'read' ? button(notice, 'Mark read') : button(panel, 'Mark all read')
        ).click();
      }
      const remaining = read ? 5 : scenario === 'bulk' ? 3 : 4;
      await count(remaining);
      if (phone) {
        if (scenario === 'bulk') assert.equal(await pending.count(), 0);
        else assert.equal(await pending.innerText(), read ? '2 Q' : '1 Q');
      }
      if (read) {
        assert.equal(await card('Worker stopped').count(), 0);
        assert.equal(await draft.inputValue(), 'draft');
        if (scenario === 'all') assert.equal(await button(panel, 'Mark read').count(), 0);
      } else {
        assert.equal(await alpha.count(), 0);
        if (scenario === 'bulk') {
          assert.equal(posts.length, 1);
          assert.equal(posts[0].path, '/api/user-questions/dismiss');
          assert.deepEqual(posts[0].body.ids.sort(), ['alpha', 'beta']);
          assert.equal(await button(panel, 'Dismiss').count(), 0);
        } else {
          assert.equal(await button(card('Choose beta?'), 'Dismiss').isEnabled(), true);
        }
      }
      await panel.getByLabel('Show handled').click();
      await card(read ? 'Worker stopped' : 'Choose alpha?')
        .first()
        .waitFor();
      await panel.getByLabel('Show handled').click();
      await count(remaining);
      await new Promise((resolve) => setTimeout(resolve, 5000));
      assert.equal(held, true);
      release();
      await card('Choose gamma?').waitFor();
      await count(remaining + 1);
      if (phone)
        assert.equal(await pending.innerText(), read ? '3 Q' : scenario === 'bulk' ? '1 Q' : '2 Q');
      assert.equal(await card(read ? 'Worker stopped' : 'Choose alpha?').count(), 0);
    }
  } finally {
    await browser.close();
  }
} finally {
  await preview.close();
}
