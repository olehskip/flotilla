import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const first = '2026-12-17T10:00:00.000Z';
const last = '2026-12-17T10:01:00.000Z';
const messages = [
  { id: 'm1', kind: 'info', text: 'Build finished', state: 'closed', reply_required: false },
  { id: 'm2', kind: 'answer', text: 'topic-a', state: 'closed', reply_required: false },
  { id: 'm3', kind: 'ask', text: 'Which branch?', state: 'overdue', reply_required: true },
  { id: 'm4', kind: 'info', text: 'Confirm release', state: 'overdue', reply_required: true },
  { id: 'm5', kind: 'info', text: 'Legacy message', state: 'answered' },
  { id: 'm6', kind: 'ack', text: 'Legacy acknowledgement', state: 'closed' },
].map((row) => ({
  sent: first,
  from: 'w1',
  to: 'w2',
  via: 'flotilla',
  delivery: 'peer',
  delivered_ts: last,
  seen: [],
  card: null,
  re: null,
  ...row,
}));

async function installApiFixtures(page) {
  await page.route('**/api/telegram', (route) =>
    route.fulfill({
      json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
    }),
  );
  await page.route(/\/api\/messages(?:\?|$)/, (route) => {
    const query = new URL(route.request().url()).searchParams;
    const items =
      query.get('state') === 'overdue'
        ? messages.filter((row) => row.state === 'overdue')
        : messages;
    const after = query.get('after');
    return route.fulfill({
      json: after === null ? items : { items: after === '1' ? [] : items, cursor: '1' },
    });
  });
}

function messageRow(page, text) {
  return page.getByRole('row').filter({ hasText: text });
}

async function terminalRow(page, text, delivery) {
  const row = messageRow(page, text);
  const label = row.getByText('No reply required', { exact: true });
  assert.equal(await label.count(), 1, `${text} needs a terminal reply-state label`);
  assert.equal(await row.getByText(delivery, { exact: true }).count(), 1);
  assert.equal(await row.getByText(/owes:/).count(), 0);
  assert.equal(await row.getByRole('button', { name: /Deliver again|^Close$/ }).count(), 0);
}

async function verify(page, base) {
  await page.goto(base + 'messages', { waitUntil: 'domcontentloaded' });
  await messageRow(page, 'Build finished').waitFor();
  await terminalRow(page, 'Build finished', 'delivered');
  await terminalRow(page, 'topic-a', 'delivered');
  for (const text of ['Which branch?', 'Confirm release']) {
    const row = messageRow(page, text);
    assert.equal(await row.getByText('overdue', { exact: true }).count(), 1);
    assert.equal(await row.getByText(/owes: w2/).count(), 1);
  }
  assert.equal(
    await messageRow(page, 'Legacy message').getByText('answered', { exact: true }).count(),
    1,
  );
  assert.equal(
    await messageRow(page, 'Legacy acknowledgement').getByText('closed', { exact: true }).count(),
    1,
  );
}

const [, profile] = process.argv.slice(2);
const server = await startBrowserPreview();

try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const phone = profile === 'phone';
    const page = await browser.newPage({
      viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      hasTouch: phone,
    });
    try {
      page.setDefaultTimeout(15000);
      await installApiFixtures(page);
      await verify(page, server.base);
    } finally {
      await page.unrouteAll({ behavior: 'wait' });
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
