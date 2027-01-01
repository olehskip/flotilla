/* global document, window, requestAnimationFrame */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { writeFileSync } from 'node:fs';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const SESSION = 'w1';
const API = `/api/sessions/${SESSION}`;
const CHECKOUT = '/fixture/project';
const TIMESTAMP = '2026-12-21T08:00:00.000Z';

// ---- Fixture documents

// D1 & D5: exact line mapping where Block A = 27..29, blank = 30, Block B = 31..34, blank = 35, Block C = 36
function buildMainDoc() {
  const out = ['# Main Spec Document', ''];
  // Lines 3..26 (24 lines = 12 two-line paragraphs separated by blank lines -> 8 blocks of 3 lines)
  for (let i = 1; i <= 8; i++) {
    out.push(
      `Introductory section ${i} sentence alpha with enough height to push target below fold.`,
    );
    out.push(`Introductory section ${i} sentence beta continuing the lead-in paragraph.`);
    out.push('');
  }
  // Sanity: out.length === 2 + 24 === 26, so next line is 27.
  out.push('Block A line 27 starts the target paragraph.'); // 27
  out.push('Block A target line 28 is right in the middle.'); // 28
  out.push('Block A line 29 finishes the target paragraph.'); // 29
  out.push(''); // 30
  out.push('Block B target lines 31-34 starts here.'); // 31
  out.push('Block B line 32 continues.'); // 32
  out.push('Block B line 33 continues.'); // 33
  out.push('Block B line 34 ends.'); // 34
  out.push(''); // 35
  out.push('Block C line 36 must stay unhighlighted.'); // 36
  out.push(''); // 37
  for (let i = 1; i <= 18; i++) {
    out.push(`Trailing section ${i} paragraph giving room for comfortable scrolling below target.`);
    out.push('');
  }
  return out.join('\n') + '\n';
}

const DOC_MD = buildMainDoc();
const LAYOUT_MD = [
  '# Desktop Width Heading ' + 'heading '.repeat(25),
  '',
  '## Secondary Heading ' + 'subheading '.repeat(20),
  '',
  'Prose paragraph measuring readable line width: ' + 'readable '.repeat(45),
  '',
  '- Unordered list item ' + 'bullet '.repeat(40),
  '',
  '1. Ordered list item ' + 'numbered '.repeat(40),
  '',
  '> Blockquote content ' + 'quotation '.repeat(40),
  '',
  '| Column Alpha | Column Beta | Column Gamma | Column Delta |',
  '| --- | --- | --- | --- |',
  `| ${'alpha'.repeat(35)} | ${'beta'.repeat(35)} | ${'gamma'.repeat(35)} | ${'delta'.repeat(35)} |`,
  '',
  '```txt',
  'const wideFence = "' + 'Z'.repeat(280) + '";',
  '```',
  '',
  '',
  ...Array.from({ length: 24 }, (_, i) => `Extra layout paragraph ${i + 1} for scroll testing.\n`),
].join('\n');

const DOC_PATH = 'specs/doc.md';
const LAYOUT_PATH = 'specs/layout.md';

// ---- Shared mock & DOM helpers

async function setupMockBoard(context, base) {
  const snapshot = await (await context.request.get(base + 'api/board')).json();
  const session = {
    ...snapshot.sessions[SESSION],
    id: 'specs-ux-stable',
    dir: CHECKOUT,
  };
  const board = {
    ...snapshot,
    artifact_roots: [CHECKOUT],
    sessions: { ...snapshot.sessions, [SESSION]: session },
  };
  const files = new Map([
    [DOC_PATH, DOC_MD],
    [LAYOUT_PATH, LAYOUT_MD],
  ]);
  const chatItems = [
    { kind: 'assistant', ts: TIMESTAMP, text: `[Doc hash ref](${CHECKOUT}/${DOC_PATH}#L28)` },
  ];
  await context.route('**/api/board', (route) => route.fulfill({ json: board }));
  await context.route('**/api/telegram', (route) =>
    route.fulfill({
      json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
    }),
  );
  await context.route('**/api/user-alerts*', (route) =>
    route.fulfill({ json: { items: [], cursor: '1' } }),
  );
  await context.route('**/api/messages*', (route) =>
    route.fulfill({
      json: new URL(route.request().url()).searchParams.has('after')
        ? { items: [], cursor: '1' }
        : [],
    }),
  );
  await context.route(`**${API}/artifacts`, (route) =>
    route.fulfill({
      json: {
        specs: [
          { path: DOC_PATH, mtime: TIMESTAMP },
          { path: LAYOUT_PATH, mtime: TIMESTAMP },
        ],
        docs: [],
        decision_log: null,
        starred: [],
      },
    }),
  );
  await context.route(`**${API}/artifact?*`, (route) => {
    const query = new URL(route.request().url()).searchParams;
    const key = query.get('abs') === `${CHECKOUT}/${DOC_PATH}` ? DOC_PATH : query.get('path');
    const text = files.get(key);
    if (text === undefined) {
      return route.fulfill({ status: 404, json: { detail: 'Artifact path does not exist' } });
    }
    return route.fulfill({
      json: {
        path: key,
        mtime: TIMESTAMP,
        hash: createHash('sha256').update(text).digest('hex'),
        content: text,
      },
    });
  });
  await context.route(`**${API}/chat?*`, (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: {
        items: chatItems.slice(from),
        from,
        cursor: String(chatItems.length),
        session_id: session.session_id,
      },
    });
  });
}

function specsUrl(base, params) {
  return `${base}sessions/${SESSION}/specs?${new URLSearchParams(params)}`;
}

function markdownViewGroup(page) {
  return page.getByRole('radiogroup', { name: 'Markdown view', exact: true });
}

async function selectMarkdownView(page, optionName, touch = false) {
  const group = markdownViewGroup(page);
  await group.waitFor();
  const label = group
    .getByRole('radio', { name: optionName, exact: true })
    .locator('xpath=ancestor::label');
  if (touch) await label.tap();
  else await label.click();
}

function wrapButton(page) {
  return page
    .locator('.flotilla-review-toolbar')
    .getByRole('button', { name: 'Wrap', exact: true });
}

async function waitVisibleBelowHeader(page, selector, index = 0) {
  await page.waitForFunction(
    ({ sel, idx }) => {
      const visible = Array.from(document.querySelectorAll(sel)).filter((node) => {
        const r = node.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      const el = visible[idx];
      if (!el) return false;
      const rect = el.getBoundingClientRect();
      const head = document.querySelector('.flotilla-head');
      const topBound = head ? head.getBoundingClientRect().bottom : 0;
      const viewH = window.visualViewport ? window.visualViewport.height : window.innerHeight;
      return rect.top >= topBound - 2 && rect.top < viewH - 2 && rect.bottom > topBound;
    },
    { sel: selector, idx: index },
  );
}

async function setScrollTop(page, y) {
  await page.evaluate((target) => {
    const mobilePage = document.querySelector('.flotilla-page');
    if (mobilePage && mobilePage.scrollHeight > mobilePage.clientHeight + 20) {
      mobilePage.scrollTop = target;
    } else {
      window.scrollTo(0, target);
    }
  }, y);
  await page.evaluate(
    () => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))),
  );
}

async function createPage(browser, base, { width = 1440, height = 900, touch = false } = {}) {
  const context = await browser.newContext({
    viewport: { width, height },
    hasTouch: touch,
  });
  await context.addInitScript(() => {
    window.localStorage.setItem('flotilla.notify', JSON.stringify({ on: false }));
  });
  await setupMockBoard(context, base);
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const pageErrors = [];
  page.on('pageerror', (err) => pageErrors.push(err.message));
  return { context, page, pageErrors };
}

// ---- Scenarios

async function d1MdSingleLine(browser, base) {
  const { context, page, pageErrors } = await createPage(browser, base);
  try {
    await page.goto(`${base}sessions/${SESSION}/chat`, { waitUntil: 'domcontentloaded' });
    const chatLink = page.getByRole('link', { name: 'Doc hash ref', exact: true });
    await chatLink.waitFor();
    await chatLink.click();
    await page.waitForURL(
      (url) =>
        url.pathname === `/sessions/${SESSION}/specs` &&
        url.searchParams.get('abs') === `${CHECKOUT}/${DOC_PATH}` &&
        url.searchParams.get('line') === '28',
    );
    assert.equal(await page.getByLabel('File contents').count(), 0);
    const highlighted = page.locator('.flotilla-review-block[data-review-highlighted]');
    await highlighted.first().waitFor();
    assert.equal(await highlighted.count(), 1, 'exactly one block highlighted for line 28');
    assert.ok((await highlighted.textContent()).includes('Block A target line 28'));
    const totalBlocks = await page.locator('.flotilla-review-block').count();
    assert.ok(totalBlocks >= 10, `expected many blocks, got ${totalBlocks}`);
    await waitVisibleBelowHeader(page, '.flotilla-review-block[data-review-highlighted]', 0);
    assert.deepEqual(pageErrors, []);
  } finally {
    await context.close();
  }
}

async function d5RenderedSourceToggle(browser, base) {
  const { context, page, pageErrors } = await createPage(browser, base);
  try {
    await page.goto(specsUrl(base, { path: DOC_PATH, line: '28', end: '35' }), {
      waitUntil: 'domcontentloaded',
    });
    const group = markdownViewGroup(page);
    await group.waitFor();
    const urlBefore = page.url();
    assert.equal(
      await group.getByRole('radio', { name: 'Rendered', exact: true }).isChecked(),
      true,
    );

    // Switch to Source -> URL unchanged, ReviewText mounted with highlights & scrolled
    await selectMarkdownView(page, 'Source');
    const sourceView = page.getByLabel('File contents', { exact: true });
    await sourceView.waitFor();
    assert.equal(page.url(), urlBefore, 'toggling to Source keeps URL unchanged');
    assert.equal(await sourceView.getAttribute('data-highlight-line'), '28');
    assert.equal(await sourceView.getAttribute('data-highlight-end'), '35');
    const highlightedLines = await page
      .locator('.flotilla-review-line[data-line-highlighted]')
      .evaluateAll((els) => els.map((el) => el.getAttribute('data-line')));
    assert.deepEqual(highlightedLines, ['28', '29', '30', '31', '32', '33', '34', '35']);
    await waitVisibleBelowHeader(page, '.flotilla-review-line[data-line="28"]', 0);

    // Scroll away, switch back to Rendered -> restores MarkdownRenderer and scrolls first highlighted block into view
    await setScrollTop(page, 0);
    await selectMarkdownView(page, 'Rendered');
    await sourceView.waitFor({ state: 'hidden' });
    assert.equal(page.url(), urlBefore, 'toggling back to Rendered keeps URL unchanged');
    const highlightedBlocks = page.locator('.flotilla-review-block[data-review-highlighted]');
    await highlightedBlocks.first().waitFor();
    assert.equal(await highlightedBlocks.count(), 2);
    await waitVisibleBelowHeader(page, '.flotilla-review-block[data-review-highlighted]', 0);
    assert.match(await highlightedBlocks.first().textContent(), /Block A target line 28/);
    assert.match(await highlightedBlocks.last().textContent(), /Block B target lines 31-34/);
    assert.deepEqual(pageErrors, []);
  } finally {
    await context.close();
  }
}

async function d8PhoneZeroOverflow(browser, base) {
  const { context, page, pageErrors } = await createPage(browser, base, {
    width: 390,
    height: 844,
    touch: true,
  });
  try {
    // 1. Rendered Markdown with highlighted block, wide table, and long code fence
    await page.goto(specsUrl(base, { path: LAYOUT_PATH, line: '5' }), {
      waitUntil: 'domcontentloaded',
    });
    await page.locator('.flotilla-review-block[data-review-highlighted]').first().waitFor();
    const renderedCheck = await page.evaluate(() => {
      const controls = [
        ...document.querySelectorAll(
          '.flotilla-review-toolbar button, .flotilla-review-toolbar [role="radiogroup"]',
        ),
      ];
      const maxRight = Math.max(...controls.map((el) => el.getBoundingClientRect().right));
      return {
        scrollWidth: document.documentElement.scrollWidth,
        maxRight,
      };
    });
    assert.equal(renderedCheck.scrollWidth, 390, 'Rendered Markdown must have zero overflow');
    assert.ok(
      renderedCheck.maxRight <= 391,
      `toolbar overflowed right edge: ${renderedCheck.maxRight}`,
    );

    // 2. Source mode with Wrap Off
    await selectMarkdownView(page, 'Source', true);
    const reviewText = page.getByLabel('File contents', { exact: true });
    await reviewText.waitFor();
    const wrapOff = await reviewText.evaluate((pre) => ({
      docScrollWidth: document.documentElement.scrollWidth,
      preScrolls: pre.scrollWidth > pre.clientWidth,
    }));
    assert.equal(wrapOff.docScrollWidth, 390, 'Source Wrap Off must have zero page overflow');
    assert.equal(wrapOff.preScrolls, true, 'Source Wrap Off should scroll inside pre');

    // 3. Source mode with Wrap On
    await wrapButton(page).tap();
    assert.equal(await wrapButton(page).getAttribute('aria-pressed'), 'true');
    const wrapOn = await reviewText.evaluate((pre) => ({
      docScrollWidth: document.documentElement.scrollWidth,
      preScrollWidth: pre.scrollWidth,
      preClientWidth: pre.clientWidth,
    }));
    assert.equal(wrapOn.docScrollWidth, 390, 'Source Wrap On must have zero page overflow');
    assert.ok(wrapOn.preScrollWidth <= wrapOn.preClientWidth + 1, JSON.stringify(wrapOn));

    assert.deepEqual(pageErrors, []);
  } finally {
    await context.close();
  }
}

// ---- Harness entrypoint

const args = process.argv.slice(2);
const reportArg = args.find((a) => a.startsWith('--report='));
const reportPath = reportArg ? reportArg.slice('--report='.length) : null;
const allowFailures = args.includes('--allow-failures');
const onlyArg = args.find((a) => a.startsWith('--only='));
const onlySet = onlyArg ? new Set(onlyArg.slice('--only='.length).split(',')) : null;

const SCENARIOS = [
  ['d1_md_single_line_desktop', d1MdSingleLine],
  ['d5_rendered_source_toggle', d5RenderedSourceToggle],
  ['d8_phone_zero_overflow', d8PhoneZeroOverflow],
];

const server = await startBrowserPreview();

const results = {};
const failures = [];
try {
  const { base } = server;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [id, fn] of SCENARIOS) {
      if (onlySet && !onlySet.has(id)) continue;
      try {
        await fn(browser, base);
        results[id] = { ok: true };
      } catch (error) {
        const message = error instanceof Error ? (error.stack ?? error.message) : String(error);
        results[id] = { ok: false, error: message };
        failures.push(new Error(`${id}: ${message}`, { cause: error }));
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}

if (reportPath) {
  writeFileSync(reportPath, JSON.stringify({ scenarios: results }, null, 2));
}
if (failures.length && !allowFailures) {
  throw new AggregateError(failures, 'Specs viewer UX browser assertions failed');
}
