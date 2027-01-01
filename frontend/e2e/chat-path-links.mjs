/* global document, getComputedStyle */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { startBrowserPreview } from './browser-preview.mjs';
import { liveStream } from './live-stream.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const api = '/api/sessions/w1';
const checkout = '/home/alice/flotilla/sessions/rematching-tiktok';
const markdown = 'docs/reports/tiktok_shared_contacts.md';
const absolute = checkout + '/' + markdown;
const absent = checkout + '/docs/missing.md';
const source = '/work/source.ts';
const title = 'Shared contacts for TikTok rematching';
const timestamp = '2026-12-17T10:00:00.000Z';
const lines = Array.from({ length: 140 }, (_, i) => `const fixtureLine${i + 1} = ${i + 1};`);
const content = new Map([
  [absolute, '# TikTok shared contacts\n\nSynthetic match report.\n'],
  [markdown, '# TikTok shared contacts\n\nSynthetic match report.\n'],
  [source, lines.join('\n') + '\n'],
]);
const transcript = [
  {
    kind: 'assistant',
    text: [
      `Created [${title}](${absolute}), as requested.`,
      `[Open missing file](${absent})`,
      `[Open source range](${source}#L100-L105)`,
      `[Open source location](${source}:114:7)`,
      `[Open Markdown line](${absolute}#L3)`,
      `[Open past end](${source}:500)`,
      '[Board settings](/settings) and [Web reference](https://example.test/a.md).',
      '[Mail reference](mailto:writer@example.test) and see @w2.',
    ].join('\n\n'),
  },
  { kind: 'user', text: 'Plain **format** before [User report](./' + markdown + ').' },
  { kind: 'user', text: `File autolink: <file://${absolute}>` },
].map((entry, index) => ({
  ...entry,
  ts: new Date(Date.parse(timestamp) + index * 1000).toISOString(),
}));

const link = (page, name) => page.getByRole('link', { name, exact: true });

async function mockBoard(page, base, items = transcript) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  const session = { ...snapshot.sessions.w1, dir: checkout };
  const board = {
    ...snapshot,
    artifact_roots: ['/home/alice', '/work'],
    sessions: { ...snapshot.sessions, w1: session },
  };
  const context = page.context();
  await context.route('**/api/board', (route) => route.fulfill({ json: board }));
  const requests = [];
  await context.route('**' + api + '/artifacts', (route) =>
    route.fulfill({
      json: {
        specs: [{ path: markdown, mtime: timestamp }],
        decision_log: null,
        docs: [],
      },
    }),
  );
  await context.route('**' + api + '/artifact?*', (route) => {
    const query = new URL(route.request().url()).searchParams;
    requests.push([...query]);
    const path = query.get('abs') ?? query.get('path');
    const text = content.get(path);
    if (text === undefined)
      return route.fulfill({ status: 404, json: { detail: 'Artifact path does not exist' } });
    return route.fulfill({
      json: {
        path: path === absolute ? markdown : path,
        mtime: timestamp,
        hash: createHash('sha256').update(text).digest('hex'),
        content: text,
      },
    });
  });
  const replyChat = (items) => (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: {
        items: items.slice(from),
        from,
        cursor: String(items.length),
        session_id: session.session_id,
      },
    });
  };
  await context.route('**' + api + '/chat?*', replyChat(items));
  await context.route('**' + api + '/subagents/d1/chat*', replyChat(items));
  return requests;
}

async function startChat(page, base, subpath = 'chat') {
  await page.goto(base + 'sessions/w1/' + subpath, { waitUntil: 'domcontentloaded' });
  await link(page, title).waitFor();
}

function selectedSource(url, line, end = null) {
  return (
    url.pathname === '/sessions/w1/specs' &&
    url.searchParams.get('abs') === source &&
    url.searchParams.get('line') === line &&
    url.searchParams.get('end') === end
  );
}

/** Wait for the target source text itself to scroll into view, without relying on row markup. */
async function visibleLine(page, number) {
  await page.waitForFunction(
    (marker) => {
      const source = document.querySelector('code[data-review-source]');
      if (!source) return false;
      const walker = document.createTreeWalker(source, 4);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const offset = node.textContent.indexOf(marker);
        if (offset < 0) continue;
        const selection = document.createRange();
        selection.setStart(node, offset);
        selection.setEnd(node, offset + marker.length);
        const rect = selection.getBoundingClientRect();
        let top = 0;
        let bottom = document.documentElement.clientHeight;
        for (let parent = source.parentElement; parent; parent = parent.parentElement) {
          if (!/auto|scroll|hidden|clip/.test(getComputedStyle(parent).overflowY)) continue;
          const bounds = parent.getBoundingClientRect();
          top = Math.max(top, bounds.top);
          bottom = Math.min(bottom, bounds.bottom);
        }
        return rect.top >= top && rect.bottom <= bottom && rect.height > 0;
      }
      return false;
    },
    lines[number - 1],
  );
}

/** D5: Tap the exact Codex-style URL and let missing files fail in Specs. */
async function phone(page, base, requests) {
  await startChat(page, base);
  const target = link(page, title);
  const href = await target.getAttribute('href');
  assert.match(href, /^\/sessions\/w1\/specs\?/);
  await target.tap();
  await page.getByRole('heading', { name: 'TikTok shared contacts' }).waitFor();
  assert.ok(requests.some((params) => new URLSearchParams(params).get('abs') === absolute));
  await startChat(page, base);
  await link(page, 'Open missing file').tap();
  await page.waitForURL((url) => url.pathname === '/sessions/w1/specs');
  await page.getByText('Artifact path does not exist', { exact: true }).waitFor();
  assert.equal(await page.getByText(/no page.*missing\.md/i).count(), 0);
}

/** D4/D6: Keep links in plain chat, retain a line reference, and open it in a background tab. */
async function desktop(page, base, requests) {
  await startChat(page, base);
  assert.equal(await link(page, 'Board settings').getAttribute('href'), '/settings');
  assert.equal(await link(page, 'Web reference').getAttribute('href'), 'https://example.test/a.md');
  assert.equal(
    await link(page, 'Mail reference').getAttribute('href'),
    'mailto:writer@example.test',
  );
  await page.getByText('Plain **format** before', { exact: false }).waitFor();
  await link(page, 'User report').click();
  await page.getByRole('heading', { name: 'TikTok shared contacts' }).waitFor();

  await startChat(page, base);
  await link(page, `file://${absolute}`).click();
  await page.getByRole('heading', { name: 'TikTok shared contacts' }).waitFor();

  await startChat(page, base);
  await link(page, 'Open source range').click();
  await page.waitForURL((url) => selectedSource(url, '100', '105'));
  const sourceView = page.getByLabel('File contents');
  assert.equal(await sourceView.getAttribute('data-highlight-line'), '100');
  assert.equal(await sourceView.getAttribute('data-highlight-end'), '105');
  await visibleLine(page, 100);
  assert.ok(
    requests.some((params) => JSON.stringify(params) === JSON.stringify([['abs', source]])),
  );
  await page.reload({ waitUntil: 'domcontentloaded' });
  await visibleLine(page, 100);
  assert.equal(await sourceView.getAttribute('data-highlight-line'), '100');
  assert.equal(await sourceView.getAttribute('data-highlight-end'), '105');

  for (const gesture of [{ modifiers: ['Control'] }, { button: 'middle' }]) {
    await startChat(page, base);
    const initial = page.url();
    const browserPages = page.context().pages().length;
    const tabs = page.getByRole('tablist', { name: 'Open pages' }).getByRole('tab');
    const before = await tabs.elementHandles();
    await link(page, 'Open source location').click(gesture);
    const added = await page.waitForFunction(
      (existing) =>
        Array.from(
          document.querySelectorAll('[role="tablist"][aria-label="Open pages"] [role="tab"]'),
        ).find((tab) => !existing.includes(tab)),
      before,
    );
    const destination = added.asElement();
    assert.ok(destination);
    assert.equal(await tabs.count(), before.length + 1);
    assert.equal(await destination.getAttribute('aria-selected'), 'false');
    assert.equal(page.url(), initial);
    assert.equal(page.context().pages().length, browserPages);
    await destination.click();
    await page.waitForURL(
      (url) => selectedSource(url, '114') && url.searchParams.get('artifact-tab') === source,
    );
    await visibleLine(page, 114);
    await page
      .getByRole('tablist', { name: 'Open pages' })
      .getByRole('tab', { selected: true })
      .getByRole('button', { name: /^Close / })
      .click();
    assert.equal(await tabs.count(), before.length);
  }

  await startChat(page, base);
  await link(page, 'Open Markdown line').click();
  await page.waitForURL(
    (url) =>
      url.pathname === '/sessions/w1/specs' &&
      url.searchParams.get('path') === markdown &&
      url.searchParams.get('line') === '3',
  );
  const highlightedBlock = page.locator('.flotilla-review-block[data-review-highlighted]');
  await highlightedBlock.waitFor();
  assert.equal(await highlightedBlock.count(), 1);
  assert.ok((await highlightedBlock.textContent()).includes('Synthetic match report.'));
  assert.equal(await sourceView.count(), 0);
  const markdownView = page.getByRole('radiogroup', { name: 'Markdown view', exact: true });
  await markdownView
    .getByRole('radio', { name: 'Source', exact: true })
    .locator('xpath=ancestor::label')
    .click();
  await sourceView.waitFor();
  assert.equal(await sourceView.getAttribute('data-highlight-line'), '3');

  await startChat(page, base);
  await link(page, 'Open past end').click();
  await page.waitForURL((url) => selectedSource(url, '500'));
  assert.ok((await sourceView.textContent()).includes(lines.at(-1)));
}

/** D6: Agent transcript links reach the same file viewer. */
async function agents(page, base) {
  await startChat(page, base, 'agents/d1');
  await link(page, title).click();
  await page.getByRole('heading', { name: 'TikTok shared contacts' }).waitFor();
}

/** Open a fresh test stream and deliver one event. */
async function sendLive(page, base, stream, event) {
  const connected = page.waitForResponse((response) => response.url().endsWith(api + '/live'));
  await startChat(page, base);
  assert.equal((await connected).status(), 200);
  stream(event);
}

/** D6: Follow links in streamed assistant replies and unfinished tool output. */
async function live(page, base) {
  const stream = await liveStream(page);
  await sendLive(page, base, stream, {
    type: 'delta',
    block: 'text',
    index: 0,
    text: `[Live report](${absolute})`,
  });
  await link(page, 'Live report').click();
  await page.getByRole('heading', { name: 'TikTok shared contacts' }).waitFor();

  await sendLive(page, base, stream, {
    type: 'tool_output',
    id: 'tool-live-review',
    tool: 'Bash',
    text: `[Live tool report](${absolute})`,
  });
  const result = page.locator('pre').getByRole('link', { name: 'Live tool report', exact: true });
  await result.click();
  await page.getByRole('heading', { name: 'TikTok shared contacts' }).waitFor();
}

const [, surface] = process.argv.slice(2);
const report = '/work/sibling/review-v2.html';
const downloadActions = (page) =>
  page.getByRole('link', { name: /download/i }).or(page.getByRole('button', { name: /download/i }));

const files = [];
const reportBody = ['downloads', 'downloadPhone'].includes(surface)
  ? Buffer.from("<script>localStorage.setItem('test','executed')</script>".padEnd(18_527_674))
  : null;

// Native Chromium downloads can bypass Playwright's request interception.
const downloadFixture = {
  name: 'chat-download-fixture',
  enforce: 'pre',
  configurePreviewServer(server) {
    server.middlewares.use((request, response, next) => {
      const url = new URL(request.url, 'http://localhost');
      if (url.pathname !== api + '/artifact/file') return next();
      files.push(url.searchParams.getAll('abs'));
      response.setHeader('Content-Type', 'application/octet-stream');
      response.setHeader('Content-Disposition', 'attachment; filename="review-v2.html"');
      response.end(reportBody);
    });
  },
};

/** D1/D4. Download the original script-bearing report directly from either transcript. */
async function downloads(page, base, requests) {
  for (const subpath of ['chat', 'agents/d1']) {
    await page.goto(base + 'sessions/w1/' + subpath);
    await page.getByText('review-v2.html', { exact: true }).first().waitFor();
    assert.deepEqual(requests, []);
    assert.deepEqual(files, []);
    const action = downloadActions(page);
    assert.equal(await action.count(), 1);
    assert.ok(await action.isVisible());
    const initial = page.url();
    const pending = page.waitForEvent('download');
    if (surface === 'downloadPhone') await action.tap();
    else {
      assert.ok(await action.evaluate((node) => node.tabIndex >= 0));
      await action.press('Enter');
    }
    const saved = await pending;
    assert.equal(saved.suggestedFilename(), 'review-v2.html');
    const bytes = await readFile(await saved.path());
    assert.ok(bytes.equals(reportBody));
    assert.deepEqual(files.splice(0), [[report]]);
    assert.equal(page.url(), initial);
    assert.deepEqual(requests, []);
  }
}
downloads.items = [
  { kind: 'assistant', ts: timestamp, text: `[review-v2.html](file://${report})` },
];

const pdf = checkout + '/out/my report.pdf';
const specsLinks = [
  ['plan', 'plan.md', '#L42-L50', { line: '42', end: '50' }],
  ['diagram', 'flow.mmd', '', {}],
  ['flow', 'flow.mermaid', '', {}],
  ['source', 'src/a.py', ':42', { line: '42' }],
  ['text', 'a.txt', '', {}],
];

/** D2/D3/D5. Resolve action targets once, retaining primary Specs links and excluding non-files. */
async function fileLinks(page, base) {
  await page.context().route('**' + api + '/artifact/file?*', (route) =>
    route.fulfill({
      contentType: 'application/pdf',
      headers: { 'Content-Disposition': 'inline' },
      body: '%PDF-1.4\n%%EOF',
    }),
  );
  await page.goto(base + 'sessions/w1/chat');
  await link(page, 'source').waitFor();
  await link(page, 'plain').waitFor();
  const targets = async (locator) =>
    locator.evaluateAll((nodes) =>
      nodes.map((node) => {
        const url = new URL(node.href);
        return [url.pathname, url.searchParams.getAll('abs'), url.searchParams.get('inline')];
      }),
    );
  const files = [
    pdf,
    pdf,
    pdf,
    ...specsLinks.map(([, path]) => checkout + '/' + path),
    checkout + '/plain.md',
  ];
  assert.deepEqual(
    await targets(downloadActions(page)),
    files.map((path) => [api + '/artifact/file', [path], null]),
  );
  for (const [label, path, , ref] of specsLinks) {
    const url = new URL(await link(page, label).getAttribute('href'), base);
    assert.equal(url.pathname, '/sessions/w1/specs');
    assert.deepEqual(Object.fromEntries(url.searchParams), { abs: checkout + '/' + path, ...ref });
  }
  const inline = page.locator('a[href*="/artifact/file?"][href*="inline=1"]');
  assert.deepEqual(
    await targets(inline),
    [pdf, pdf, pdf, checkout + '/a.txt'].map((path) => [api + '/artifact/file', [path], '1']),
  );
  const initial = page.url();
  const [popup] = await Promise.all([page.waitForEvent('popup'), inline.first().click()]);
  assert.equal(page.url(), initial);
  await popup.close();
}
fileLinks.items = [
  {
    kind: 'assistant',
    ts: timestamp,
    text: [
      '[report](./out/my%20report.pdf)',
      `[absolute](${checkout}/out/my%20report.pdf)`,
      `[localhost](file://localhost${checkout}/out/my%20report.pdf)`,
      ...specsLinks.map(([label, path, suffix]) => `[${label}](${path}${suffix})`),
      '@w2 [web](https://example.test/a.pdf) [board](/settings) ![image](./a.png) [unsafe](../a.pdf)',
    ].join('\n\n'),
  },
  { kind: 'user', ts: '2026-12-17T10:00:01.000Z', text: '[plain](./plain.md)' },
];

const scenarios = { phone, desktop, agents, live, downloads, downloadPhone: downloads, fileLinks };
assert.ok(scenarios[surface], 'name a browser scenario');
const server = await startBrowserPreview(reportBody ? [downloadFixture] : []);

try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const mobile = surface === 'phone' || surface === 'downloadPhone';
    const page = await browser.newPage({
      viewport: mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      hasTouch: mobile,
    });
    page.setDefaultTimeout(7500);
    const base = server.base;
    const requests = await mockBoard(page, base, scenarios[surface].items);
    try {
      await scenarios[surface](page, base, requests);
    } finally {
      await page.context().unrouteAll({ behavior: 'wait' });
      await page.close();
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
