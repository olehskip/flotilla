import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { liveStream } from './live-stream.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const start = 'sessions/w1';
const api = '/api/sessions/w1';
const plain = 'See (@foo), @foo-bar and @foo again. @missing @foobar @foo-bar-baz';
const exclusions = [
  'Inline `@foo` and user@foo.test, https://example.test/a/@foo?owner=@foo and www.example.test/@foo.',
  '',
  '```txt',
  '@foo',
  '```',
  '',
  '> ~~~sh',
  '> @foo',
  '> ~~~',
  '',
  '- ~~~sh',
  '  @foo',
  '  ~~~',
  '',
  'Email foo$@foo.example and mailto:someone@example.test?subject=@foo.',
  'Quoted mailbox "team lead"@foo.example and opaque URL data:text/plain,@foo.',
  '',
  '[@foo](https://example.test/existing)',
  '',
  'Keep only prose @foo here.',
].join('\n');
const now = '2026-12-17T10:00:00.000Z';
const code = 'Extended token @foo-' + 'a'.repeat(40);
const pixel = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aL5sAAAAASUVORK5CYII=',
  'base64',
);
const items = [
  {
    kind: 'user',
    text: `Prompt opening.\n${plain}\n${code}`,
    images: [{ k: 0, media_type: 'image/png', bytes: pixel.length }],
  },
  { kind: 'assistant', text: `Reply opening. ${plain} ${code}` },
  { kind: 'user', text: `Prompt exclusions. ${exclusions}` },
  {
    kind: 'assistant',
    text: `Reply exclusions. ${exclusions}\n\n[Open mention spec](file:///fixture/project/specs/a.md)`,
  },
  {
    kind: 'assistant',
    text: '*Emphasis result @foo*\n\n- List result @foo\n\n| Result |\n| --- |\n| Table result @foo |',
  },
  { kind: 'user', text: 'Prompt membership @foo and @later' },
  { kind: 'assistant', text: 'Reply membership @foo and @later' },
  { kind: 'thinking', text: 'Thinking excludes @foo' },
  {
    kind: 'assistant',
    text: '> [12:34 · assistant #1]\n> Quote excerpt @foo\n\nNear the quote @foo',
  },
].map((entry, index) => ({ ...entry, ts: new Date(Date.parse(now) + 1000 * index).toISOString() }));

const scripts = [
  {
    path: 'specs/a.md',
    mtime: now,
    hash: 'fixture-mention-artifact',
    content: '# Spec excludes @foo',
  },
];

async function fixture(page, base) {
  let membership = 'foo';
  let boardSeen = 'foo';
  await page.route('**/api/user-alerts*', (route) =>
    route.fulfill({ json: { items: [], cursor: '1' } }),
  );
  await page.route('**/api/messages*', (route) =>
    route.fulfill({
      json: new URL(route.request().url()).searchParams.has('after')
        ? { items: [], cursor: '1' }
        : [],
    }),
  );
  await page.route(`**${api}/chat/0/images/0`, (route) =>
    route.fulfill({ contentType: 'image/png', body: pixel }),
  );
  await page.route('**/api/board', async (route) => {
    const response = await route.fetch();
    const board = await response.json();
    const source = board.sessions.w1;
    source.dir = '/fixture/project';
    board.sessions[membership] = {
      ...source,
      id: 'mention-running',
      dir: '/fixture/other',
      session_id: 'mention-running-chat',
    };
    board.sessions['foo-bar'] = {
      ...source,
      id: 'mention-stopped',
      running: false,
      status: 'stopped',
      session_id: 'mention-stopped-chat',
    };
    boardSeen = membership;
    await route.fulfill({ response, json: board });
  });
  await page.route(`**${api}/chat*`, (route) => {
    const after = new URL(route.request().url()).searchParams.get('after');
    return route.fulfill({
      json: {
        items: after === null ? items : [],
        from: after === null ? 0 : Number(after),
        cursor: String(items.length),
        session_id: '2b1f6a0e-5d4c-4b8a-9c7e-1f2a3b4c5d6e',
      },
    });
  });
  await page.route(`**${api}/queue`, (route) =>
    route.fulfill({
      json: [
        {
          id: 'mention-queued',
          text: 'Pending message @foo',
          state: 'queued',
          ts: now,
          sent_ts: null,
          reason: null,
        },
      ],
    }),
  );
  await page.route(`**${api}/artifacts`, (route) =>
    route.fulfill({
      json: { specs: [{ path: scripts[0].path, mtime: now }], decision_log: null, docs: [] },
    }),
  );
  await page.route(`**${api}/artifact?*`, (route) => route.fulfill({ json: scripts[0] }));
  return {
    open: async (path = start) => {
      await page.goto(base + path, { waitUntil: 'domcontentloaded' });
      await page.locator('em').filter({ hasText: 'Emphasis result' }).waitFor();
    },
    replace: () => {
      membership = 'later';
    },
    didReplace: () => boardSeen === 'later',
  };
}

function message(page, marker) {
  return page.locator('.flotilla-message-text,.flotilla-md').filter({ hasText: marker });
}

function sessionLinks(scope) {
  return scope
    .locator('a[href^="/sessions/"]:not([href*="/specs"])')
    .evaluateAll((anchors) =>
      anchors.map((anchor) => [anchor.textContent, anchor.getAttribute('href')]),
    );
}

function namedLinks(...names) {
  return names.map((name) => [`@${name}`, `/sessions/${name}`]);
}

async function sourceLinks(page, marker) {
  const scope = message(page, marker);
  await scope.waitFor();
  return sessionLinks(scope);
}

/** D1, D2: Wrap only the right tokens without changing transcript text or formatting. */
async function rendering(page, base) {
  const state = await fixture(page, base);
  await state.open();
  const actual = {};
  for (const marker of [
    'Prompt opening.',
    'Reply opening.',
    'Prompt exclusions.',
    'Reply exclusions.',
  ]) {
    actual[marker] = await sourceLinks(page, marker);
  }
  await page.locator('.flotilla-chat-image').waitFor();
  assert.deepEqual(actual, {
    'Prompt opening.': namedLinks('foo', 'foo-bar', 'foo'),
    'Reply opening.': namedLinks('foo', 'foo-bar', 'foo'),
    'Prompt exclusions.': namedLinks('foo'),
    'Reply exclusions.': namedLinks('foo'),
  });
  const prompt = message(page, 'Prompt opening.');
  assert.equal(await prompt.textContent(), `Prompt opening.\n${plain}\n${code}`);
  const promptExclusions = message(page, 'Prompt exclusions.');
  assert.equal(await promptExclusions.textContent(), `Prompt exclusions. ${exclusions}`);
  const replyExclusions = message(page, 'Reply exclusions.');
  const ordinary = replyExclusions.locator('a[href="https://example.test/existing"]');
  assert.equal(await ordinary.textContent(), '@foo');
  assert.equal(await ordinary.locator('a').count(), 0);
  assert.deepEqual(await sessionLinks(replyExclusions.locator('code')), []);
  for (const [selector, marker] of [
    ['em', 'Emphasis result'],
    ['li', 'List result'],
    ['td', 'Table result'],
  ]) {
    const part = page.locator(selector).filter({ hasText: marker });
    assert.deepEqual(await sessionLinks(part), namedLinks('foo'), marker);
  }
  assert.deepEqual(await sourceLinks(page, 'Pending message'), namedLinks('foo'));

  const citation = page.locator('.flotilla-citation').filter({ hasText: 'Quote excerpt @foo' });
  await citation.waitFor();
  assert.deepEqual(await sessionLinks(citation), []);
  await message(page, 'Near the quote').waitFor();
  const near = await sessionLinks(message(page, 'Near the quote'));
  await page.getByRole('link', { name: 'Open mention spec' }).click();
  await page.waitForURL(
    (url) => url.pathname === '/sessions/w1/specs' && url.searchParams.get('path') === 'specs/a.md',
  );
  const spec = page.getByRole('heading', { name: 'Spec excludes @foo' });
  await spec.waitFor();
  assert.deepEqual(await sessionLinks(spec), []);
  assert.deepEqual(near, namedLinks('foo'));
}

/** D3: The same anchor supports click, keyboard and touch foreground navigation. */
async function foreground(page, base, gesture) {
  const state = await fixture(page, base);
  await state.open();
  const marker = gesture === 'mouse' ? 'Prompt opening.' : 'Reply opening.';
  const scope = message(page, marker);
  await scope.waitFor();
  const link = scope.getByRole('link', { name: '@foo', exact: true }).first();
  assert.equal(await link.count(), 1, `missing ${marker} mention`);
  assert.equal(await link.getAttribute('href'), '/sessions/foo');
  if (gesture === 'keyboard') {
    await link.focus();
    await link.press('Enter');
  } else if (gesture === 'tap') {
    await link.tap();
  } else {
    await link.click();
  }
  await page.waitForURL((url) => url.pathname === '/sessions/foo');
  await page.getByRole('button', { name: 'Actions of foo', exact: true }).waitFor();
}

/** D4: Each modified gesture makes one background board tab, without browser navigation. */
async function background(page, base, gesture) {
  const state = await fixture(page, base);
  await state.open();
  const scope = message(page, 'Reply opening.');
  await scope.waitFor();
  const link = scope.getByRole('link', { name: '@foo', exact: true }).first();
  assert.equal(await link.count(), 1, 'missing reply mention');
  const initialUrl = page.url();
  const open = () =>
    gesture === 'middle' ? link.click({ button: 'middle' }) : link.click({ modifiers: [gesture] });
  const pages = page.context().pages().length;
  const tabs = page.getByRole('tablist', { name: 'Open pages' });
  const destination = tabs.getByRole('tab').filter({
    has: page.getByRole('button', { name: 'Close foo', exact: true }),
  });
  await open();
  await destination.waitFor();
  assert.equal(page.url(), initialUrl);
  assert.equal(page.context().pages().length, pages);
  await open();
  assert.equal(await destination.count(), 1);
  assert.equal(page.url(), initialUrl);
  assert.equal(page.context().pages().length, pages);
  await destination.click();
  await page.waitForURL((url) => url.pathname === '/sessions/foo');
}

/** D5: Rename a known session in place without changing the open transcript. */
async function membership(page, base) {
  const state = await fixture(page, base);
  await state.open();
  const markers = ['Prompt membership', 'Reply membership'];
  for (const marker of markers)
    assert.deepEqual(await sourceLinks(page, marker), namedLinks('foo'));
  state.replace();
  for (const marker of markers) {
    await message(page, marker)
      .getByRole('link', { name: '@later', exact: true })
      .waitFor({ timeout: 8000 });
    assert.deepEqual(await sourceLinks(page, marker), namedLinks('later'));
  }
  assert.equal(state.didReplace(), true);
}

/** D6: The chat inside the session grid uses the same transcript renderer. */
async function grid(page, base) {
  const state = await fixture(page, base);
  await state.open('grid?s=w1');
  const pane = page.locator('.flotilla-pane');
  assert.deepEqual(await sourceLinks(pane, 'Prompt opening.'), namedLinks('foo', 'foo-bar', 'foo'));
  assert.deepEqual(await sourceLinks(pane, 'Reply opening.'), namedLinks('foo', 'foo-bar', 'foo'));
}

/** D6: A subagent transcript in the Agents viewport uses known board names. */
async function agents(page, base) {
  const state = await fixture(page, base);
  await page.route(`**${api}/subagents/d1/chat*`, (route) => {
    const after = new URL(route.request().url()).searchParams.get('after');
    return route.fulfill({
      json: {
        items: after === null ? items : [],
        from: after === null ? 0 : Number(after),
        cursor: String(items.length),
      },
    });
  });
  await state.open('sessions/w1/agents/d1');
  assert.deepEqual(await sourceLinks(page, 'Prompt opening.'), namedLinks('foo', 'foo-bar', 'foo'));
  assert.deepEqual(await sourceLinks(page, 'Reply opening.'), namedLinks('foo', 'foo-bar', 'foo'));
}

/** D8: Link a live mention once it has a boundary or the reply ends. */
async function liveReply(page, base) {
  const stream = await liveStream(page);
  const connected = page.waitForResponse((response) => response.url().endsWith(api + '/live'));
  const state = await fixture(page, base);
  await state.open();
  assert.equal((await connected).status(), 200);
  stream({ type: 'delta', block: 'text', index: 0, text: 'Live boundary @foo' });
  const text = message(page, 'Live boundary');
  await text.waitFor();
  assert.deepEqual(await sessionLinks(text), []);
  stream({ type: 'delta', block: 'text', index: 0, text: '-bar and @foo. Tail @foo' });
  await text.filter({ hasText: 'Tail @foo' }).waitFor();
  const writing = await sessionLinks(text);
  stream({ type: 'block_end' });
  await text.locator('a[href="/sessions/foo"]').nth(1).waitFor();
  assert.deepEqual(writing, namedLinks('foo-bar', 'foo'));
  assert.deepEqual(await sessionLinks(text), namedLinks('foo-bar', 'foo', 'foo'));
}

const server = await startBrowserPreview();
const failures = [];
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [name, run, phone] of [
      ['rendering', rendering],
      ['desktop click', (page, base) => foreground(page, base, 'mouse')],
      ['desktop keyboard', (page, base) => foreground(page, base, 'keyboard')],
      ['phone tap', (page, base) => foreground(page, base, 'tap'), true],
      ['Cmd background', (page, base) => background(page, base, 'Meta')],
      ['middle background', (page, base) => background(page, base, 'middle')],
      ['board membership', membership],
      ['grid chat', grid],
      ['Agents chat', agents],
      ['live reply', liveReply],
    ]) {
      const page = await browser.newPage({
        viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
        hasTouch: phone ?? false,
      });
      page.setDefaultTimeout(4500);
      try {
        await run(page, server.base);
      } catch (error) {
        failures.push(name);
        console.error(name, error);
      } finally {
        try {
          await page.unrouteAll({ behavior: 'wait' });
        } finally {
          await page.close();
        }
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
if (failures.length)
  throw new Error(`Chat mention browser assertions failed: ${failures.join(', ')}`);
