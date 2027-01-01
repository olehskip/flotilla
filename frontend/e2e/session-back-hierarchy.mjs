import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const directory = '/fixture/session-b';
const report = 'docs/report.md';
const reportText = '# Back hierarchy report\n\nSynthetic report.\n';
const timestamp = '2026-12-17T10:00:00.000Z';

async function fixture(page, base) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  const sessions = {
    A: { ...snapshot.sessions.w1, name: 'A', running: false, status: 'stopped' },
    B: {
      ...snapshot.sessions.w2,
      name: 'B',
      dir: directory,
      running: false,
      status: 'stopped',
    },
  };
  await page.route('**/api/board', (route) =>
    route.fulfill({ json: { ...snapshot, artifact_roots: ['/fixture'], sessions } }),
  );
  for (const [name, text] of [
    ['A', 'Continue in @B.'],
    ['B', `Open the [session B report](${directory}/${report}).`],
  ]) {
    const sequence = [{ kind: 'assistant', ts: timestamp, text }];
    await page.route(new RegExp(`/api/sessions/${name}/chat(?:\\?|$)`), (route) => {
      const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
      return route.fulfill({
        json: {
          items: sequence.slice(from),
          from,
          cursor: String(sequence.length),
          session_id: sessions[name].session_id,
        },
      });
    });
  }
  await page.route('**/api/sessions/B/artifacts', (route) =>
    route.fulfill({
      json: { specs: [{ path: report, mtime: timestamp }], decision_log: null, docs: [] },
    }),
  );
  await page.route('**/api/sessions/B/artifact?*', (route) => {
    const locator = new URL(route.request().url()).searchParams;
    assert.ok(
      locator.get('abs') === `${directory}/${report}` || locator.get('path') === report,
      `Unexpected artifact locator ${locator}`,
    );
    return route.fulfill({
      json: {
        path: report,
        mtime: timestamp,
        content: reportText,
        hash: createHash('sha256').update(reportText).digest('hex'),
      },
    });
  });
}

/** D6: The header's first tap returns from B's file to B's Chat, then to the Sessions list. */
async function phoneBack(page, base) {
  await page.goto(base + 'sessions/A', { waitUntil: 'domcontentloaded' });
  await page.getByRole('link', { name: '@B', exact: true }).tap();
  const reportLink = page.getByRole('link', { name: 'session B report', exact: true });
  await page.waitForURL((url) => url.pathname === '/sessions/B');
  await reportLink.tap();
  await page.waitForURL((url) => url.pathname === '/sessions/B/specs');
  await page.getByRole('heading', { name: 'Back hierarchy report' }).waitFor();
  await page.waitForFunction(async () => {
    const { state } = await (await fetch('/api/ui-state')).json();
    return state.session_tabs?.tabs.some(
      (tab) => tab.url.startsWith('/sessions/B/specs') && tab.from === '/sessions/A',
    );
  });

  const back = page.locator('a.flotilla-back');
  assert.equal(await back.getAttribute('href'), '/sessions/B', 'Specs Back must stay inside B');
  assert.equal(await back.getAttribute('title'), 'Back to Chat');
  assert.equal((await back.textContent()).trim(), '←');
  await page.getByRole('link', { name: 'Back to Chat', exact: true }).tap();
  await page.waitForURL((url) => url.pathname === '/sessions/B');
  await reportLink.waitFor();

  assert.equal(await back.getAttribute('href'), '/sessions', 'Chat Back must go to the list');
  assert.equal(await back.getAttribute('title'), 'Back to Sessions');
  await page.getByRole('link', { name: 'Back to Sessions', exact: true }).tap();
  await page.waitForURL((url) => url.pathname === '/sessions');
}

async function childFixture(page, base) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  const B = { ...snapshot.sessions.w1, name: 'B', running: false, status: 'stopped' };
  const worker = {
    ...snapshot.sessions['implementer-auth'],
    name: 'worker',
    parent: 'B',
    running: false,
    status: 'stopped',
    capabilities: { ...snapshot.sessions.w1.capabilities },
  };
  await page.route('**/api/board', (route) =>
    route.fulfill({ json: { ...snapshot, sessions: { B, worker } } }),
  );
  for (const [name, text] of [
    ['B', 'Parent session chat marker.'],
    ['worker', 'Child session chat marker.'],
  ]) {
    const sequence = [{ kind: 'assistant', ts: timestamp, text }];
    await page.route(new RegExp(`/api/sessions/${name}/chat(?:\\?|$)`), (route) => {
      const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
      return route.fulfill({
        json: {
          items: sequence.slice(from),
          from,
          cursor: '1',
          session_id: { B, worker }[name].session_id,
        },
      });
    });
  }
  await page.route('**/api/sessions/worker/subagents', (route) =>
    route.fulfill({
      json: [
        {
          id: 'helper',
          type: 'Explore',
          description: 'Child helper fixture',
          cost_usd: 0,
          state: 'done',
          status: 'finished',
          updated: timestamp,
          sends: [],
        },
      ],
    }),
  );
  await page.route('**/api/sessions/worker/subagents/helper/chat*', (route) =>
    route.fulfill({
      json: {
        items: [{ kind: 'assistant', text: 'Child helper chat marker.', ts: timestamp }],
        from: 0,
        cursor: '1',
        session_id: worker.session_id,
      },
    }),
  );
}

const childChat = '/sessions/B/agents/worker';
const childAgents = childChat + '/agents';

async function tapBack(page, label, destination) {
  const back = page.locator('a.flotilla-back');
  assert.equal(
    await back.getAttribute('href'),
    destination,
    `Back to ${label} has the wrong target`,
  );
  await page.getByRole('link', { name: `Back to ${label}`, exact: true }).tap();
  await page.waitForURL((url) => url.pathname === destination);
}

/** D1: The canonical child Chat URL shows the worker and Back leads to parent Chat. */
async function childChatBack(page, base, open = true) {
  if (open) await page.goto(new URL(childChat, base).href, { waitUntil: 'domcontentloaded' });
  await page.getByText('Child session chat marker.', { exact: true }).waitFor();
  await tapBack(page, 'B', '/sessions/B');
  await page.getByText('Parent session chat marker.', { exact: true }).waitFor();
}

/** D1: Back follows the actual routed child subagent, Agents and Chat hierarchy. */
async function childFlow(page, base) {
  await page.goto(new URL(childAgents + '/helper', base).href, { waitUntil: 'domcontentloaded' });
  await page.getByText('Child helper chat marker.', { exact: true }).waitFor();
  await tapBack(page, 'Agents', childAgents);
  await tapBack(page, 'Chat', childChat);
  await childChatBack(page, base, false);
}

/** D4. Keep Back and the pending Telegram request usable together on a phone. */
async function telegramBack(page, base) {
  await page.goto(base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
  const header = page.locator('.flotilla-session-head:visible');
  const request = page.locator('.flotilla-toasts .flotilla-toast:visible', {
    hasText: /telegram/i,
  });
  async function checkActions() {
    for (const name of ['Accept', 'Reject']) {
      await request.getByRole('button', { name, exact: true }).tap({ trial: true });
    }
  }

  await header.waitFor();
  await request.waitFor();
  await checkActions();
  const head = await header.boundingBox();
  const card = await request.boundingBox();
  assert.ok(card.y >= head.y + head.height, 'Telegram overlaps the session header');

  await tapBack(page, 'Sessions', '/sessions');
  await checkActions();
}

const [, scenario = 'specs'] = process.argv.slice(2);
const server = await startBrowserPreview();

try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true });
    page.setDefaultTimeout(7500);
    const base = server.base;
    try {
      if (scenario === 'telegram-back') {
        await telegramBack(page, base);
      } else if (scenario === 'specs') {
        await fixture(page, base);
        await phoneBack(page, base);
      } else {
        await childFixture(page, base);
        if (scenario === 'child-flow') await childFlow(page, base);
        else if (scenario === 'child-chat') await childChatBack(page, base);
        else assert.fail(`Unknown scenario ${scenario}`);
      }
    } finally {
      await page.unrouteAll({ behavior: 'wait' });
      await page.close();
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
