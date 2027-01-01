/* global document, window, NodeFilter, getComputedStyle */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const session = 'w1';
const markdown = 'specs/review.md';
const code = '/fixture/home/peer/source #.py';
const alias = '/fixture/home/peer/alias.py';
const other = '/fixture/home/other/source #.py';
const peerSpec = '/fixture/home/peer/design.md';
const refused = '/fixture/outside/config.txt';
const selected = 'return **literal** <node>\n\t# review target';
const content =
  'def alpha():\r\n\treturn **literal** <node>\r\n\t# review target\r\n\r\ntail = "' +
  'x'.repeat(220) +
  '"\r\n';

const fileURL = (path, authority = '') =>
  'file://' + authority + path.split('/').map(encodeURIComponent).join('/');
const viewerURL = (name, path) => `sessions/${name}/specs?${new URLSearchParams({ abs: path })}`;

async function mockFiles(page, base) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  assert.ok(snapshot.sessions[session]);
  let name = session;
  const row = { ...snapshot.sessions[session], id: 'text-review-stable', dir: '/fixture/project' };
  const documents = new Map([
    [markdown, '# Local review'],
    [
      peerSpec,
      '# Peer review\n\nRead [the evidence][link].\n\n[link]: https://example.invalid/proof',
    ],
    [code, content],
    [other, 'print("separate file")\n'],
  ]);
  let reply = { status: 409, json: { detail: 'Refused until ready' } };
  const sends = [];
  const entry = (path) => ({ path, mtime: '2026-12-17T10:00:00.000Z' });

  await page.route('**/api/board', (route) => {
    const sessions = { ...snapshot.sessions };
    if (name !== session) delete sessions[session];
    sessions[name] = { ...row, name };
    return route.fulfill({ json: { ...snapshot, sessions } });
  });
  await page.route('**/api/sessions/*/artifacts', (route) =>
    route.fulfill({ json: { specs: [entry(markdown)], decision_log: null, docs: [] } }),
  );
  await page.route('**/api/sessions/*/artifact?*', (route) => {
    const query = new URL(route.request().url()).searchParams;
    const abs = query.get('abs');
    if (abs === refused)
      return route.fulfill({ status: 403, json: { detail: 'File is forbidden' } });
    const path =
      abs === alias
        ? code
        : abs === row.dir + '/' + markdown
          ? markdown
          : (abs ?? query.get('path'));
    const text = documents.get(path);
    if (text === undefined)
      return route.fulfill({ status: 404, json: { detail: 'File no longer exists' } });
    return route.fulfill({
      json: {
        ...entry(path),
        hash: createHash('sha256').update(text).digest('hex'),
        content: text,
      },
    });
  });
  await page.route('**/api/sessions/*/send', (route) => {
    sends.push({
      path: new URL(route.request().url()).pathname,
      ...route.request().postDataJSON(),
    });
    return route.fulfill(reply);
  });
  const chat = [
    {
      kind: 'assistant',
      ts: '2026-12-17T10:00:00.000Z',
      text: [
        `[Open local review](${fileURL(row.dir + '/' + markdown)})`,
        `[Open text source](${fileURL(alias)})`,
        `[Open localhost source](${fileURL(code, 'localhost')})`,
        `[Open refused source](${fileURL(refused)})`,
        '[Remote file](file://remote.invalid/source.py)',
        '[Malformed file](file:///malformed%ZZ.py)',
        '[Fragment file](file:///source.py#fragment)',
        '[Query file](file:///source.py?param=value)',
        '[Control file](file:///source%0A.py)',
        '[Web link](https://example.invalid/reference)',
      ].join('\n\n'),
    },
  ];
  await page.route('**/api/sessions/*/chat?*', (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: {
        items: chat.slice(from),
        from,
        cursor: String(chat.length),
        session_id: row.session_id,
      },
    });
  });
  return {
    sends,
    edit: (path, text) => documents.set(path, text),
    remove: (path) => documents.delete(path),
    useSessionId: (identity) => {
      row.id = identity;
    },
    rename: (updated) => {
      name = updated;
    },
    accept: () => {
      reply = { status: 200, json: { state: 'queued', id: 'accepted-text-review' } };
    },
  };
}

function button(page, name) {
  return page.getByRole('button', { name, exact: true });
}

function link(page, name) {
  return page.getByRole('link', { name, exact: true });
}

async function press(locator, phone) {
  if (phone) await locator.tap();
  else await locator.click();
}

async function expectPath(page, key, path, name = session) {
  await page.waitForURL(
    (url) =>
      url.pathname === `/sessions/${name}/specs` &&
      url.searchParams.get(key) === path &&
      url.searchParams.get(key === 'abs' ? 'path' : 'abs') === null,
  );
}

async function openEnteredPath(page, path, phone) {
  await page.getByRole('textbox', { name: 'Absolute file path', exact: true }).fill(path);
  await press(button(page, 'Open'), phone);
  await expectPath(page, 'abs', path);
}

async function checkNavigation(page, base, phone) {
  await mockFiles(page, base);
  await page.goto(base + `sessions/${session}`);
  const webLink = link(page, 'Web link');
  await webLink.waitFor();
  assert.equal(await webLink.getAttribute('href'), 'https://example.invalid/reference');
  const textLink = link(page, 'Open text source');
  await textLink.waitFor();
  const textDestination = new URL(await textLink.getAttribute('href'), base);
  assert.equal(textDestination.pathname, `/sessions/${session}/specs`);
  assert.equal(textDestination.searchParams.get('abs'), alias);
  for (const label of [
    'Remote file',
    'Malformed file',
    'Fragment file',
    'Query file',
    'Control file',
  ]) {
    const invalidLink = page.locator('a').filter({ hasText: label });
    for (const href of await invalidLink.evaluateAll((elements) =>
      elements.map((element) => element.getAttribute('href') ?? ''),
    )) {
      assert.equal(href.startsWith('file:'), false, label);
      assert.equal(href.includes('/specs?'), false, label);
    }
  }

  await press(link(page, 'Open local review'), phone);
  await expectPath(page, 'path', markdown);
  await page.getByRole('heading', { name: 'Local review' }).waitFor();
  await page.goBack();

  await press(link(page, 'Open text source'), phone);
  await expectPath(page, 'abs', code);
  await page.getByText(code, { exact: true }).waitFor();
  await codeBlock(page).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  const picker = page.getByRole('combobox', { name: /artifact|spec|file/i });
  await press(picker, phone);
  const options = page.locator('.ant-select-dropdown:visible, [role="listbox"]:visible');
  await options
    .getByText(/^specs\/review\.md(?:\s*·\s*.+)?$/)
    .last()
    .waitFor();
  assert.equal(await options.getByText(/source|alias|design/i).count(), 0);
  await picker.press('Escape');
  await openEnteredPath(page, peerSpec, phone);
  await page.getByRole('heading', { name: 'Peer review' }).waitFor();
  assert.equal(
    await link(page, 'the evidence').getAttribute('href'),
    'https://example.invalid/proof',
  );
  await page.goBack();
  await expectPath(page, 'abs', code);
  await page.goForward();
  await expectPath(page, 'abs', peerSpec);
  await page.reload();
  await page.getByRole('heading', { name: 'Peer review' }).waitFor();

  await page.goto(base + `sessions/${session}`);
  await press(link(page, 'Open localhost source'), phone);
  await expectPath(page, 'abs', code);
  await page.goBack();
  await press(link(page, 'Open refused source'), phone);
  await expectPath(page, 'abs', refused);
  await page.getByText('File is forbidden', { exact: true }).waitFor();
}

function codeBlock(page) {
  return page.locator('pre').filter({ hasText: 'def alpha():' });
}

async function selectCode(block, from, to) {
  await block.scrollIntoViewIfNeeded();
  return block.evaluate(
    (element, [firstText, lastText]) => {
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      let first;
      let last;
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (!first && node.data.includes(firstText)) first = node;
        if (first && node.data.includes(lastText)) {
          last = node;
          break;
        }
      }
      const range = document.createRange();
      range.setStart(first, first.data.indexOf(firstText));
      range.setEnd(last, last.data.indexOf(lastText) + lastText.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      return selection.toString().replace(/\r\n/g, '\n');
    },
    [from, to],
  );
}

async function saveSelection(page, phone, message) {
  await press(button(page, 'Comment'), phone);
  await page.getByRole('textbox', { name: 'Review comment' }).fill(message);
  await press(button(page, 'Save'), phone);
  await page.getByText(message, { exact: true }).waitFor();
}

function quoteIn(message) {
  const block = /^(`{3,}|~{3,})\n([\s\S]*?)\n\1$/m.exec(message);
  assert.ok(block, message);
  return block[2];
}

async function checkTextReview(page, base, phone) {
  const state = await mockFiles(page, base);
  await page.goto(base + viewerURL(session, code));
  await expectPath(page, 'abs', code);
  const block = codeBlock(page);
  await block.waitFor();
  const layout = await block.evaluate((element) => {
    const source = element.querySelector('code') ?? element;
    let container = element;
    while (container !== document.body && container.scrollWidth <= container.clientWidth) {
      container = container.parentElement;
    }
    return {
      literal: source.textContent.replace(/\r\n/g, '\n').includes('\treturn **literal** <node>'),
      injectedElement: Boolean(source.querySelector('node')),
      numbers: element.parentElement.innerText
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => /^\d+$/.test(line)),
      monospace: /mono/i.test(getComputedStyle(source).fontFamily),
      scrollable: container !== document.body && container.scrollWidth > container.clientWidth,
    };
  });
  assert.equal(layout.literal, true);
  assert.equal(layout.injectedElement, false);
  assert.deepEqual(layout.numbers, ['1', '2', '3', '4', '5']);
  assert.equal(layout.monospace, true);
  assert.equal(layout.scrollable, true);

  const firstDraft = 'Check literal source';
  const secondDraft = 'Review both code lines';
  assert.equal(await selectCode(block, '**literal**', '**literal**'), '**literal**');
  await saveSelection(page, phone, firstDraft);
  await page.getByText('Line 2', { exact: true }).waitFor();
  assert.equal(await selectCode(block, 'return', '# review target'), selected);
  await saveSelection(page, phone, secondDraft);
  await page.getByText('Lines 2–3', { exact: true }).waitFor();

  await page.goto(base + viewerURL(session, other));
  await page.getByText('print("separate file")', { exact: true }).waitFor();
  assert.equal(await page.getByText(secondDraft, { exact: true }).count(), 0);
  await page.goto(base + viewerURL(session, alias));
  await expectPath(page, 'abs', code);
  await page.getByText(secondDraft, { exact: true }).waitFor();
  await page.reload();
  await page.getByText(secondDraft, { exact: true }).waitFor();
  state.useSessionId('different-text-review-session');
  await page.reload();
  await block.waitFor();
  assert.equal(await page.getByText(secondDraft, { exact: true }).count(), 0);
  state.useSessionId('text-review-stable');
  await page.reload();
  await page.getByText(secondDraft, { exact: true }).waitFor();

  state.edit(code, '# Inserted\r\n' + content);
  await press(button(page, 'Refresh'), phone);
  await page.getByText('Updated on disk', { exact: true }).waitFor();
  assert.equal(await page.getByRole('region', { name: 'Unplaced comments' }).count(), 0);
  await page.getByText('Lines 2–3', { exact: true }).waitFor();
  state.edit(code, '# Inserted\r\n' + content.replace('# review target', '# changed'));
  await press(button(page, 'Refresh'), phone);
  const unplaced = page.getByRole('region', { name: 'Unplaced comments' });
  await unplaced.getByText(secondDraft, { exact: true }).waitFor();

  state.rename('writer-renamed');
  await page.goto(base + viewerURL('writer-renamed', code));
  await page.getByText(secondDraft, { exact: true }).waitFor();
  state.remove(code);
  await page.reload();
  await page.getByText('File no longer exists', { exact: true }).waitFor();
  await unplaced.getByText(secondDraft, { exact: true }).waitFor();
  const sendThis = unplaced
    .getByText(secondDraft, { exact: true })
    .locator('xpath=ancestor::div[.//button[normalize-space(.)="Send This"]][1]')
    .getByRole('button', { name: 'Send This', exact: true });
  await press(sendThis, phone);
  await page.getByText('Refused until ready', { exact: true }).waitFor();
  assert.equal(await unplaced.getByText(secondDraft, { exact: true }).count(), 1);
  state.accept();
  await press(sendThis, phone);
  await unplaced.getByText(secondDraft, { exact: true }).waitFor({ state: 'hidden' });
  const queued = state.sends.at(-1);
  assert.equal(queued.path, '/api/sessions/writer-renamed/send');
  assert.equal(queued.expected_session_id, 'text-review-stable');
  assert.equal(queued.preserve_draft, true);
  assert.match(queued.text, /^### Lines 2–3$/m);
  assert.ok(queued.text.replaceAll('\\#', '#').includes(code));
  assert.ok(queued.text.endsWith(secondDraft));
  assert.equal(quoteIn(queued.text), selected);

  await press(button(page, 'Send 1 comment to writer-renamed'), phone);
  await unplaced.waitFor({ state: 'hidden' });
  const footer = state.sends.at(-1).text;
  assert.match(footer, /^### Line 2$/m);
  assert.ok(footer.endsWith(firstDraft));
  assert.equal(quoteIn(footer), '**literal**');

  const line = 'last source line before the blank line';
  const draft = 'Review the final blank line';
  state.edit(code, line + '\n\n');
  await press(button(page, 'Refresh'), phone);
  const finalBlock = page.locator('pre').filter({ hasText: line });
  const selectedFinal = await finalBlock.evaluate((element) => {
    const texts = [...element.querySelectorAll('.flotilla-review-line-text')];
    if (texts.length < 2) return null;
    const firstWalker = document.createTreeWalker(texts[0], NodeFilter.SHOW_TEXT);
    const lastWalker = document.createTreeWalker(texts[1], NodeFilter.SHOW_TEXT);
    const first = firstWalker.nextNode();
    let last = null;
    for (let node = lastWalker.nextNode(); node; node = lastWalker.nextNode()) last = node;
    if (!first || !last) return null;
    const range = document.createRange();
    range.setStart(first, 0);
    range.setEnd(last, last.data.length);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    return selection.toString().replace(/\r\n/g, '\n');
  });
  assert.ok(
    selectedFinal === line + '\n' || selectedFinal === line + '\n\n',
    JSON.stringify(selectedFinal),
  );
  await saveSelection(page, phone, draft);
  await page.getByText('Lines 1–2', { exact: true }).waitFor();
  assert.equal(await unplaced.count(), 0);

  state.edit(code, line + '\n');
  await press(button(page, 'Refresh'), phone);
  await unplaced.getByText(draft, { exact: true }).waitFor();
  await unplaced.getByText('Lines 1–2', { exact: true }).waitFor();
}

const server = await startBrowserPreview();
const failures = [];
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [phone, viewport, scenario] of [
      [true, { width: 390, height: 844 }, checkNavigation],
      [false, { width: 1440, height: 900 }, checkTextReview],
    ]) {
      const page = await browser.newPage({ viewport, hasTouch: phone });
      await page.addInitScript(() =>
        window.localStorage.setItem('flotilla.notify', JSON.stringify({ on: false })),
      );
      page.setDefaultTimeout(7_500);
      try {
        await scenario(page, server.base, phone);
      } catch (error) {
        failures.push(
          new Error(`${phone ? 'phone' : 'desktop'}: ${scenario.name}`, { cause: error }),
        );
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
if (failures.length) throw new AggregateError(failures, 'Text artifact browser assertions failed');
