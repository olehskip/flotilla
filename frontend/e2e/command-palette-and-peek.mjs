/* global document */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const button = (scope, name) => scope.getByRole('button', { name, exact: true });
const palette = (page) => page.getByRole('dialog', { name: 'Command palette' });
const hidden = (locator) => locator.waitFor({ state: 'hidden' });
const drawer = (page, name) =>
  page
    .getByRole('dialog')
    .filter({ hasText: name })
    .filter({
      has: button(page, 'Open in tab'),
    });

async function search(page, query, key = 'Control+k') {
  await page.keyboard.press(key);
  const input = palette(page).getByRole('combobox', { name: 'Search session names and summaries' });
  await input.waitFor();
  await page.waitForFunction(
    () =>
      document.activeElement?.getAttribute('aria-label') === 'Search session names and summaries',
  );
  await input.fill(query);
  return input;
}

async function execute(page, command) {
  const input = await search(page, '> ' + command);
  const choice = palette(page).getByRole('option', { selected: true });
  await choice.filter({ hasText: command }).waitFor();
  await input.press('Enter');
  await hidden(palette(page));
}

async function fixture(page, base) {
  const state = {
    writes: [],
    peer: [{ kind: 'assistant', text: 'Private peer output' }],
    overrides: {},
  };
  const sessionIds = {};
  await page.route('**/api/board', async (route) => {
    const response = await route.fetch();
    const board = await response.json();
    for (const name of ['w1', 'w2']) sessionIds[name] = board.sessions[name].session_id;
    const owner = board.sessions.w1;
    Object.assign(owner, {
      capabilities: {
        ...owner.capabilities,
        snapshots: true,
        compact_clear: true,
        interrupt: true,
        subagents: true,
      },
      ...state.overrides,
    });
    Object.assign(board.sessions.w2, {
      running: true,
      status: 'idle',
      model: 'peek-model',
      context: { used: 42000, window: 100000, pct: 42 },
    });
    board.sessions.refresh = {
      ...owner,
      id: 'fixture-refresh',
      summary: 'board',
      title: null,
      session_id: 'fixture-refresh-chat',
    };
    await route.fulfill({ response, json: board });
  });
  const chat = (path, items) =>
    page.route('**/api/sessions/' + path + '/chat*', (route) => {
      const from = Number(new URL(route.request().url()).searchParams.get('after'));
      return route.fulfill({
        json: {
          from,
          cursor: String(items.length),
          session_id: sessionIds[path] ?? null,
          items: items.slice(from).map((item, i) => ({
            ...item,
            ts: new Date(1770000000000 + 1000 * (i + from)).toISOString(),
          })),
        },
      });
    });
  await chat('w1', [
    ...Array.from({ length: 40 }, (_, i) => ({ kind: 'assistant', text: 'Earlier reply ' + i })),
    { kind: 'user', text: 'Ask @w2' },
    { kind: 'assistant', text: '**Reply** from @w2' },
    { kind: 'alert', alert: 'delegate', id: 'd1', status: 'running', text: 'Check delegated work' },
  ]);
  await chat('w2', state.peer);
  await chat('w1/subagents/d1', [{ kind: 'assistant', text: 'Targeted delegate output' }]);
  await page.route(/\/api\/sessions\/[^/]+\/(stop|reload|interrupt|clear|send)$/, (route) => {
    const req = route.request();
    state.writes.push([new URL(req.url()).pathname, req.postDataJSON()?.text]);
    return state.reject
      ? route.fulfill({ status: 409, json: { detail: 'Message refused' } })
      : route.fulfill({ json: { id: 'q1', state: 'queued' } });
  });
  await page.goto(base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
  await page.getByText('Check delegated work', { exact: true }).waitFor();
  return state;
}

/** D1-D4: Shortcuts, action filtering, keyboard wrapping, theme and navigation. */
async function navigation(page, base) {
  await fixture(page, base);
  const composer = page.locator('.flotilla-chat-composer textarea:visible');
  await composer.focus();
  for (const key of ['Control+k', 'Meta+k', 'Control+Shift+p', 'Meta+Shift+p']) {
    await search(page, '', key);
    await page.keyboard.press('Escape');
    await hidden(palette(page));
  }
  const input = await search(page, 'refresh board');
  const options = palette(page).getByRole('option');
  assert.equal(await options.count(), 2);
  await input.fill('> refresh board');
  assert.equal(await options.count(), 1);
  assert.match(await options.innerText(), /Refresh board/);
  await input.fill('>');
  await input.press('ArrowUp');
  assert.equal(await options.last().getAttribute('aria-selected'), 'true');
  await input.press('ArrowDown');
  assert.equal(await options.first().getAttribute('aria-selected'), 'true');
  await input.fill('> unavailable-xyz');
  await input.press('Enter');
  assert.equal(await options.count(), 0);
  assert.equal(await input.isVisible(), true);
  await input.fill('> Toggle light/dark theme');
  await input.press('Enter');
  await page.waitForFunction(() => localStorage.getItem('flotilla.theme') === 'dark');
  await execute(page, 'Open Needs me');
  await page.waitForURL(/\/needs-me(?:[?#]|$)/);
  await execute(page, 'Open Worktrees');
  await page.waitForURL(/\/worktrees(?:[?#]|$)/);
  const source = page.url();
  const usage = await search(page, '> Open Usage');
  const [background] = await Promise.all([
    page.context().waitForEvent('page', { timeout: 7500 }),
    usage.press('Control+Enter'),
  ]);
  await background.waitForURL(/\/usage-left(?:[?#]|$)/, { waitUntil: 'domcontentloaded' });
  await hidden(palette(page));
  assert.equal(page.url(), source);
  await background.close();
  await execute(page, 'Open Usage');
  await page.waitForURL(/\/usage-left(?:[?#]|$)/);
  const boardSearch = await search(page, '> Stop');
  assert.equal(await options.count(), 0);
  await boardSearch.fill('Board round 2');
  await palette(page).getByRole('option').filter({ hasText: 'Board round 2' }).last().click();
  await hidden(boardSearch);
  await page.waitForURL(/\/workspaces\/w1(?:[?#]|$)/);
}

/** D5-D7: Confirmations preserve handoff defaults and follow live session gates. */
async function actions(page, base) {
  const state = await fixture(page, base);
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await execute(page, 'Copy session ID');
  await page.waitForFunction(
    async () => (await navigator.clipboard.readText()) === '2b1f6a0e-5d4c-4b8a-9c7e-1f2a3b4c5d6e',
  );
  for (const command of ['Safe compact', 'Safe clear', 'Interrupt', 'Reload', 'Stop']) {
    await execute(page, command);
    const dialog = page.getByRole('dialog').filter({ has: button(page, 'Cancel') });
    await dialog.waitFor();
    assert.match(await dialog.innerText(), /w1/);
    if (command.startsWith('Safe')) {
      assert.equal(
        await dialog.getByRole('checkbox', { name: 'With handoff' }).isChecked(),
        command === 'Safe compact',
      );
    }
    assert.deepEqual(state.writes, []);
    await button(dialog, 'Cancel').click();
    await hidden(dialog);
  }
  await execute(page, 'Stop');
  const confirm = page.getByRole('dialog', { name: /Stop w1/ });
  await confirm.getByRole('button', { name: /^Stop/ }).click();
  await hidden(confirm);
  assert.deepEqual(
    state.writes.map(([path]) => path),
    ['/api/sessions/w1/stop'],
  );
  state.overrides = { running: false, status: 'stopped', capabilities: {} };
  await search(page, '>');
  const options = palette(page).getByRole('option');
  await options.filter({ hasText: 'Resume' }).waitFor({ timeout: 15000 });
  assert.equal(
    await options
      .filter({
        hasText:
          /Safe compact|Safe clear|Interrupt|Reload current session|Switch driver|Open Agents/,
      })
      .count(),
    0,
  );
  await page.keyboard.press('Escape');
  await hidden(palette(page));
  await execute(page, 'Open Questions');
  await page.waitForURL(/\/sessions\/w1\/questions(?:[?#]|$)/);
}

/** D8, D10-D12: Keep the original draft and scroll while reading and sending to a peer. */
async function peer(page, base) {
  const state = await fixture(page, base);
  const url = page.url();
  const draft = page.locator('.flotilla-chat-composer textarea:visible');
  await draft.fill('Original draft');
  const scroll = page.locator('.flotilla-chat-scroll');
  const chat = await scroll.elementHandle();
  await page.waitForFunction(
    (node) =>
      node.dataset.following === 'true' &&
      node.scrollTop > 180 &&
      node.scrollHeight - node.clientHeight - node.scrollTop <= 2,
    chat,
  );
  const top = await scroll.evaluate((node) => {
    node.scrollTop = 180;
    return node.scrollTop;
  });
  assert.equal(top, 180);
  await page.waitForFunction((node) => node.dataset.following === 'false', chat);
  await execute(page, 'Peek session: w2');
  const peek = drawer(page, 'w2');
  await peek.getByText('Private peer output', { exact: true }).waitFor();
  assert.match(await peek.innerText(), /peek-model/);
  assert.match(await peek.innerText(), /42%/);
  const input = peek.getByRole('textbox', { name: 'Quick message' });
  const send = button(peek, 'Send');
  assert.equal(await send.isDisabled(), true);
  state.reject = true;
  await input.fill('hello');
  await send.click();
  await page
    .getByText(/Message refused/)
    .first()
    .waitFor();
  assert.equal(await input.inputValue(), 'hello');
  state.reject = false;
  await send.click();
  await page.waitForFunction((node) => node.value === '', await input.elementHandle());
  assert.deepEqual(state.writes, [
    ['/api/sessions/w2/send', 'hello'],
    ['/api/sessions/w2/send', 'hello'],
  ]);
  state.peer.push({ kind: 'assistant', text: 'Updated peer output' });
  await peek.getByText('Updated peer output', { exact: true }).waitFor({ timeout: 15000 });
  await input.press('Escape');
  await hidden(peek);
  assert.equal(page.url(), url);
  assert.equal(await draft.inputValue(), 'Original draft');
  assert.equal(await scroll.evaluate((node) => node.scrollTop), top);
  for (const link of [
    page.getByRole('link', { name: '@w2' }).first(),
    page.getByRole('link', { name: '@w2' }).last(),
  ]) {
    await link.click({ modifiers: ['Alt'] });
    await peek.waitFor();
    assert.equal(page.url(), url);
    await page.keyboard.press('Escape');
    await hidden(peek);
  }
  await search(page, '');
  await palette(page)
    .getByText(/↑ ↓ Select/)
    .waitFor();
  await page.keyboard.press('Escape');
  await hidden(palette(page));
  await page.setViewportSize({ width: 390, height: 844 });
  await search(page, '');
  assert.equal(
    await palette(page)
      .getByText(/↑ ↓ Select/)
      .count(),
    0,
  );
  await page.keyboard.press('Escape');
  await hidden(palette(page));
  await execute(page, 'Peek session: w2');
  await peek.waitFor();
  await page.waitForFunction(
    (node) => node.getBoundingClientRect().right === document.documentElement.clientWidth,
    await peek.elementHandle(),
  );
  const box = await peek.boundingBox();
  assert.ok(box.x >= 0 && box.x + box.width <= 390);
  await button(peek, 'Open in tab').click();
  await page.waitForURL(/\/sessions\/w2(?:\/chat)?(?:[?#]|$)/);
  await hidden(peek);
}

/** D9: Chat alerts and the Agents table inspect the same delegate without navigating. */
async function delegate(page, base) {
  await fixture(page, base);
  const peek = drawer(page, 'd1');
  for (const path of ['sessions/w1', 'sessions/w1/agents']) {
    if (path.endsWith('/agents')) await page.goto(base + path, { waitUntil: 'domcontentloaded' });
    await button(page, 'Peek d1').click();
    await peek.getByText('Targeted delegate output', { exact: true }).waitFor();
    assert.equal(new URL(page.url()).pathname, '/' + path);
    if (path.endsWith('/agents')) await button(peek, 'Open in tab').click();
    else await page.keyboard.press('Escape');
    await hidden(peek);
  }
  await page.waitForURL(/\/sessions\/w1\/agents\/d1(?:[?#]|$)/);
}

/** D8, D12: Escape dismisses the drawer alone over the peer editor. */
async function editor(page, base) {
  await fixture(page, base);
  await page.route('**/api/graph/edges*', (route) =>
    route.fulfill({ json: { edges: [['w1', 'w2']] } }),
  );
  await page.goto(base + 'sessions', { waitUntil: 'domcontentloaded' });
  await button(page, 'Edit speaks with of w1').click();
  const modal = page.getByRole('dialog', { name: /Speaks with · w1/ });
  await modal.getByRole('link', { name: 'w2', exact: true }).waitFor();
  await button(modal, 'Peek w2').click();
  const peek = drawer(page, 'w2');
  await peek.getByRole('textbox', { name: 'Quick message' }).press('Escape');
  await hidden(peek);
  assert.equal(await modal.isVisible(), true);
}

const preview = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({
      viewport: { width: 1440, height: 900 },
      colorScheme: 'light',
    });
    page.setDefaultTimeout(7500);
    await { navigation, actions, peer, delegate, editor }[process.argv[2]](page, preview.base);
  } finally {
    await browser.close();
  }
} finally {
  await preview.close();
}
