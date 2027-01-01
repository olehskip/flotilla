/* global MutationObserver, requestAnimationFrame */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

/** D6: An unchanged poll must leave the visible data subtree intact. */
async function unchanged(page, name, subtree) {
  await subtree.evaluate((root) => {
    root.changes = 0;
    new MutationObserver((records) => {
      root.changes += records.length;
    }).observe(root, { childList: true, subtree: true, characterData: true });
  });
  const reply = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/' + name);
  await page.getByRole('button', { name: 'Refresh ' + name, exact: true }).click();
  await (await reply).finished();
  assert.equal(
    await subtree.evaluate(
      (root) =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve(root.changes))),
        ),
    ),
    0,
    name,
  );
}

/** D7: Query the full message set and expand the oldest match. */
async function messages(page, base) {
  const items = Array.from({ length: 1000 }, (_, i) => ({
    id: 'm' + (1000 - i),
    via: 'flotilla',
    kind: 'info',
    from: 'w1',
    to: 'w2',
    delivery: 'peer',
    state: 'closed',
    seen: [],
    sent: new Date(Date.UTC(2026, 1, 1, 0, 0, 1000 - i)).toISOString(),
    text: i === 999 ? 'sample oldest message' : 'sample message ' + (1000 - i),
  }));
  await page.route('**/api/messages?*', (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.has('state')) return route.fulfill({ json: { items: [], cursor: 'none' } });
    const limit = Number(params.get('limit'));
    return route.fulfill({
      json: { items: params.get('after') ? [] : items.slice(0, limit), cursor: String(limit) },
    });
  });
  await page.goto(base + 'messages');
  const section = page.getByRole('region', { name: 'Messages between sessions' });
  const search = page.getByRole('searchbox', { name: 'Search messages' });
  await section.getByText('sample message 1000', { exact: true }).waitFor();
  await search.fill('sample');
  await section.getByText(/1,?000 messages/).waitFor();
  assert.ok((await section.getByRole('button', { name: 'Expand row' }).count()) < 200);
  await unchanged(page, 'messages', section.locator('tbody').last());
  await search.fill('oldest');
  const row = section.getByText('sample oldest message', { exact: true });
  await row.locator('xpath=ancestor::tr').getByRole('button', { name: 'Expand row' }).click();
  await section
    .locator('tr.ant-table-expanded-row')
    .getByText('sample oldest message', { exact: true })
    .waitFor();
}

/** D8: Exercise filtering and drag feedback against a stable graph response. */
async function graph(page) {
  const nodes = Array.from({ length: 70 }, (_, i) => ({
    id: 'worker' + i,
    flotilla: true,
    running: true,
  }));
  await page.route('**/api/graph?*', (route) =>
    route.fulfill({ json: { nodes, edges: [], graph: [] } }),
  );
  await page.route('**/api/graph/edges', (route) => route.fulfill({ json: { edges: [] } }));
  await page
    .getByRole('radio', { name: 'Graph', exact: true })
    .locator('xpath=ancestor::label')
    .click();
  const svg = page.locator('svg.flotilla-graph');
  const node = svg.getByRole('button', { name: /^worker42 / });
  await node.waitFor();
  await unchanged(page, 'graph', svg);
  await page.getByLabel('Search nodes').fill('worker42');
  await node.scrollIntoViewIfNeeded();
  const otherNode = svg.getByRole('button', { name: /^worker41 / });
  await otherNode.locator('xpath=..').and(svg.locator('g[opacity]:not([opacity="1"])')).waitFor();
  assert.equal(await node.evaluate((e) => e.parentElement.getAttribute('opacity')), '1');
  const { x, y, width, height } = await node.boundingBox();
  await page.mouse.move(x + width / 2, y + height / 2);
  await page.mouse.down();
  const target = await otherNode.boundingBox();
  await page.mouse.move(target.x + target.width / 2, target.y + target.height / 2, { steps: 5 });
  await page.locator('svg.flotilla-graph-dragging').waitFor();
  await page.mouse.up();
  await page
    .getByRole('dialog', { name: /Allow worker42/ })
    .getByRole('button', { name: 'Cancel' })
    .click();
}

/** D7-D8: Bound large session tables and show changes on a subsequent refresh. */
async function stats(page) {
  const response = await page.request.get(new URL('/api/stats?days=14', page.url()).href);
  const data = await response.json();
  data.days[0].cost_usd = 3.1;
  data.sessions = Array.from({ length: 250 }, (_, i) => ({
    ...data.sessions[0],
    name: 'sample-session-' + i,
  }));
  await page.route('**/api/stats?*', (route) => route.fulfill({ json: data }));
  await page
    .getByRole('radio', { name: 'Stats', exact: true })
    .locator('xpath=ancestor::label')
    .click();
  const section = page.getByRole('region', { name: 'Sessions, all time' });
  await section.getByText('sample-session-0', { exact: true }).waitFor();
  const chart = page.getByRole('group', { name: 'Cost per day in USD' });
  await unchanged(page, 'stats', chart);
  await chart.getByRole('img').first().hover({ force: true });
  await chart
    .locator('.recharts-tooltip-wrapper')
    .getByText('$3.10', { exact: false })
    .first()
    .waitFor();
  data.sessions[0].name = 'updated-session';
  await page.getByRole('button', { name: 'Refresh stats' }).click();
  await section.getByText('updated-session', { exact: true }).waitFor();
  const rows = await section.locator('tr.ant-table-row').count();
  assert.ok(rows > 0 && rows < 200, 'Mounted ' + rows + ' session rows');
  await section.locator('.ant-pagination-item').last().click();
  await section.getByText('sample-session-249', { exact: true }).waitFor();
}

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(7500);
    await messages(page, server.base);
    await graph(page);
    await stats(page);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
