/* global document */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const legacy = {
  id: 'legacy',
  created_at: '2026-01-03T08:00:00Z',
  hours: 12,
  scheduled: false,
  synthesized: false,
  summary: { sessions: 1, tool_calls: 8, failed_tools: 1, cost_usd: 2 },
  findings: [],
  sessions: {},
  markdown: '# Saved legacy audit',
};
const current = {
  ...legacy,
  id: 'current',
  schema_version: 2,
  created_at: '2026-01-04T08:00:00Z',
  hours: 24,
  summary: {
    ...legacy.summary,
    drivers: { claude: 1 },
    steps: 25,
    tokens: 723000,
    unpriced_tokens: 100000,
    input_tokens: 720000,
    output_tokens: 3000,
    uncached_tokens: 350000,
    cache_busts: 4,
    cache_bust_tokens: 200000,
    cold_wakes: 3,
    cold_wake_tokens: 150000,
    oom_kills: 2,
  },
  findings: [
    {
      session: 'alpha',
      kind: 'cache_busts',
      category: 'cost_cache',
      severity: 'high',
      headline: 'Four costly resets',
      evidence: { cache_busts: 4 },
      recommendation: 'Keep prefixes stable.',
    },
  ],
  markdown:
    '# Current audit\n\n| Session | Driver | Steps | Input | Uncached | Hit % | Busts | Max context | Failures | Runs | Cost |\n|---|---|---|---|---|---|---|---|---|---|---|\n| alpha | claude | 25 | 720k | 350k | 51.4% | 4 | 100k | 1 | 0 | $2.00 |',
};

const unpriced = {
  ...current,
  id: 'unpriced',
  created_at: '2026-01-02T08:00:00Z',
  summary: { ...current.summary, unpriced_tokens: 723000, cost_usd: 0 },
  markdown: '# Unpriced audit',
};

/** D3, D7, D11. Switch between saved formats and keep the wide table inside the page. */
async function check(browser, base, width) {
  const page = await browser.newPage({ viewport: { width, height: 844 }, hasTouch: width === 390 });
  await page.route('**/api/retro**', (route) => {
    const path = new URL(route.request().url()).pathname;
    const reports = [current, legacy, unpriced].map(
      ({ id, created_at, hours, scheduled, synthesized, summary }) => ({
        id,
        created_at,
        hours,
        scheduled,
        synthesized,
        summary,
      }),
    );
    return route.fulfill({
      json:
        path === '/api/retro'
          ? { reports }
          : [legacy, current, unpriced].find((item) => path.endsWith('/' + item.id)),
    });
  });
  await page.goto(base + 'retro');
  await page.getByText('Current audit', { exact: true }).waitFor({ timeout: 5000 });
  const history = page.getByRole('combobox', { name: 'Report history' });
  const main = page.getByRole('main');
  for (const [direction, title] of [
    ['ArrowDown', 'Saved legacy audit'],
    ['ArrowDown', 'Unpriced audit'],
    ['ArrowUp', 'Saved legacy audit'],
    ['ArrowUp', 'Current audit'],
  ]) {
    await history.focus();
    await history.press('Enter');
    await history.press(direction);
    await history.press('Enter');
    await page.getByRole('heading', { name: title }).waitFor({ timeout: 5000 });
    if (title === 'Unpriced audit') {
      const summary = await main.getByRole('group', { name: 'Retro summary' }).innerText();
      assert.match(summary, /known cost\s*n\/a/i);
      assert.doesNotMatch(summary, /\$0\.00/);
    }
    assert.doesNotMatch(await main.innerText(), /undefined|NaN/);
    assert.ok(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= document.documentElement.clientWidth,
      ),
    );
  }
  const table = main.getByRole('table').filter({ hasText: 'alpha' });
  await table.getByRole('cell', { name: '$2.00' }).scrollIntoViewIfNeeded();
  assert.equal(await table.getByRole('cell', { name: '350k' }).isVisible(), true);
  const summary = await main.getByRole('group', { name: 'Retro summary' }).innerText();
  assert.match(summary, /known cost\s*\$2\b/i);
  for (const pattern of [/uncached/i, /bust/i, /wake/i, /oom/i]) assert.match(summary, pattern);
  const content = await main.innerText();
  assert.match(content, /high/i);
  assert.match(content, /Four costly resets/);
  await page.close();
}

const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
const preview = await startBrowserPreview();
try {
  await check(browser, preview.base, Number(process.argv[2]));
} finally {
  await browser.close();
  await preview.close();
}
