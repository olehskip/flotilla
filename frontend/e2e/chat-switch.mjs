/* global document */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const ts = '2026-12-01T10:00:00Z';
const reply = (text) => ({ kind: 'assistant', ts, text });
const chat = (page) => page.locator('.flotilla-chat-scroll:visible');

function transcript(name) {
  const items = [];
  for (let i = 0; i < 60; i++) {
    const id = name + '-' + i;
    items.push(
      { kind: 'user', ts, text: 'Check batch ' + id },
      {
        kind: 'tool',
        ts,
        id,
        tool: 'Bash',
        input: 'ls',
        result: 'report.txt',
        result_ts: ts,
        error: false,
      },
      reply('**Batch ' + id + '**\n\n```js\nconst batch = ' + i + ';\n```'),
      {
        kind: 'turn',
        ts,
        calls: 2,
        cost_usd: 0.01,
        context: 200,
        tokens: 240,
        context_added: 40,
        open: false,
      },
    );
  }
  items.push(reply(name + '-last'));
  return { id: name, session_id: name + '-conv', items };
}

async function fixture(page, sessions) {
  await page.route('**/api/sessions/*/live', (route) => route.fulfill({ status: 204 }));
  await page.route('**/api/user-alerts*', (route) =>
    route.fulfill({ json: { items: [], cursor: '1' } }),
  );
  await page.route('**/api/messages*', (route) =>
    route.fulfill({
      json: route.request().url().includes('after=') ? { items: [], cursor: '1' } : [],
    }),
  );
  await page.route('**/api/board', async (route) => {
    const response = await route.fetch();
    const board = await response.json();
    for (const [name, { id, session_id }] of Object.entries(sessions)) {
      board.sessions[name] = { ...board.sessions.w1, id, session_id };
    }
    await route.fulfill({ response, json: board });
  });
  await page.route('**/api/sessions/*/queue', (route) => route.fulfill({ json: [] }));
  await page.route('**/api/sessions/*/chat?*', async (route) => {
    const url = new URL(route.request().url());
    const q = url.searchParams;
    const source = sessions[url.pathname.split('/')[3]];
    const { items, session_id } = source;
    if (q.has('q'))
      return route.fulfill({
        json: { matches: [{ index: 2, kind: 'assistant', ts, snippet: items[2].text }] },
      });
    const end = q.has('around') ? 40 : items.length;
    const from = q.has('after')
      ? Number(q.get('after'))
      : Math.max(0, end - Number(q.get('limit')));
    const json = {
      items: items.slice(from, end),
      from,
      cursor: String(source.replay ?? end),
      session_id,
    };
    if (source.gate) await source.gate.promise;
    await route.fulfill({ json });
  });
}

async function visible(page, marker) {
  await page.waitForFunction(
    (text) =>
      [...document.querySelectorAll('.flotilla-chat-scroll')].some((panel) => {
        const box = panel.getBoundingClientRect();
        return [...panel.querySelectorAll('p')].some((p) => {
          const row = p.getBoundingClientRect();
          return (
            p.textContent === text &&
            row.height > 0 &&
            row.top >= box.top &&
            row.bottom <= box.bottom
          );
        });
      }),
    marker,
  );
  assert.equal(await chat(page).getByText(marker, { exact: true }).count(), 1);
}

async function select(page, name) {
  await page.getByRole('button', { name: 'Go to a session' }).click();
  const search = page.getByRole('combobox', { name: 'Search session names and summaries' });
  await search.fill(name);
  await page.getByRole('option', { selected: true }).filter({ hasText: name }).waitFor();
  await search.press('Enter');
  await page.waitForURL((url) => url.pathname === '/sessions/' + name);
}

function tab(page, name) {
  return page
    .getByRole('tablist', { name: 'Open pages' })
    .getByRole('tab')
    .filter({ hasText: name })
    .click();
}

function delay(page, source) {
  source.gate = Promise.withResolvers();
  return {
    started: page.waitForRequest('**/api/sessions/w2/chat?*'),
    release: source.gate.resolve,
  };
}

/** D1-D3, D7: Switch during a read, then revisit after another reply. */
async function switching(page, sessions) {
  const gate = delay(page, sessions.w2);
  await select(page, 'w2');
  await gate.started;
  assert.equal(await chat(page).getByText('A-last').count(), 0);
  await tab(page, 'w1');
  gate.release();
  await visible(page, 'A-last');
  assert.equal(await chat(page).getByText('B-last').count(), 0);
  await tab(page, 'w2');
  await visible(page, 'B-last');
  await tab(page, 'w1');
  await visible(page, 'A-last');
  sessions.w2.items.push(reply('B-new'));
  await tab(page, 'w2');
  await visible(page, 'B-new');
  assert.deepEqual(
    await chat(page)
      .locator('p')
      .allTextContents()
      .then((text) => text.slice(-2)),
    ['B-last', 'B-new'],
  );
  await select(page, 'w3');
  await page
    .getByText('No conversation yet, or the agent keeps no transcript flotilla can read.', {
      exact: true,
    })
    .waitFor();
  assert.equal(await chat(page).locator('[data-chat-index]').count(), 0);
}

/** D6: Keep the phone's reading position across new replies and expanding history. */
async function reading(page, sessions) {
  sessions.w2.replay = sessions.w2.items.length - 3;
  await select(page, 'w2');
  await visible(page, 'B-last');
  const panel = chat(page);
  sessions.w2.items.at(-3).text += '\n\n' + 'Extra details from the completed batch. '.repeat(30);
  delete sessions.w2.replay;
  sessions.w2.items.push(reply('B-new'));
  await visible(page, 'B-new');
  await panel.getByText(/Extra details/).waitFor({ state: 'attached' });
  await panel.evaluate((el) => {
    el.scrollTop = 0;
  });
  const earlier = panel.getByRole('button', { name: 'Show earlier messages' });
  await earlier.waitFor();
  const anchor = panel.locator('[data-chat-index]').first();
  const index = await anchor.getAttribute('data-chat-index');
  const position = () =>
    panel
      .locator('[data-chat-index="' + index + '"]')
      .evaluate((el) => el.getBoundingClientRect().top);
  const top = await position();
  sessions.w2.items.push(reply('B-next'));
  await panel.getByText('B-next', { exact: true }).waitFor({ state: 'attached' });
  assert.ok(Math.abs((await position()) - top) <= 1);
  await earlier.click();
  await panel
    .locator('[data-chat-index="' + (Number(index) - 2) + '"]')
    .waitFor({ state: 'attached' });
  assert.ok(Math.abs((await position()) - top) <= 2);
  await page
    .locator('.flotilla-chat-frame:visible')
    .getByRole('button', { name: /Newest|\d+ new/ })
    .click();
  await visible(page, 'B-next');
}

/** D8: A search page must never replace a live tail. */
async function history(page) {
  await select(page, 'w2');
  await visible(page, 'B-last');
  await page.getByRole('button', { name: 'Search the chat of w2' }).press('Enter');
  const search = page.getByRole('searchbox', { name: 'Search the chat of w2' });
  await search.fill('Batch B-0');
  await search.press('Enter');
  await page
    .getByText(/Batch B-0/)
    .first()
    .click();
  await visible(page, 'Batch B-0');
  await page.getByText('Back to latest', { exact: true }).click();
  await visible(page, 'B-last');
  await tab(page, 'w1');
  await visible(page, 'A-last');
  await tab(page, 'w2');
  await visible(page, 'B-last');
}

/** D4: Changing a conversation or reusing its name invalidates the displayed tail. */
async function identities(page, sessions) {
  await select(page, 'w2');
  await visible(page, 'B-last');
  for (const [id, session_id, marker] of [
    ['B', 'second', 'second-last'],
    ['replacement', 'second', 'replacement-last'],
  ]) {
    await tab(page, 'w1');
    await visible(page, 'A-last');
    const changed = page.waitForResponse(async (response) => {
      if (!response.url().endsWith('/api/board')) return false;
      const row = (await response.json()).sessions.w2;
      return row.id === id && row.session_id === session_id;
    });
    const old = sessions.w2.items.at(-1).text;
    sessions.w2 = { id, session_id, items: [reply(marker)] };
    const gate = delay(page, sessions.w2);
    await changed;
    await tab(page, 'w2');
    await gate.started;
    assert.equal(await chat(page).getByText(old, { exact: true }).count(), 0);
    gate.release();
    await visible(page, marker);
    assert.equal(await chat(page).getByText(old, { exact: true }).count(), 0);
  }
  sessions.w2.session_id = 'fresh';
  sessions.w2.items = [reply('fresh-last')];
  await visible(page, 'fresh-last');
  assert.equal(await chat(page).getByText('replacement-last', { exact: true }).count(), 0);
}

/** D5: Two live views receive an append, and leaving one doesn't cancel the other. */
async function concurrent(page, sessions, base) {
  await select(page, 'w2');
  await visible(page, 'B-last');
  const grid = await browser.newPage();
  grid.setDefaultTimeout(6000);
  try {
    await fixture(grid, sessions);
    await grid.goto(base + 'grid?s=w2', { waitUntil: 'domcontentloaded' });
    await visible(grid, 'B-last');
    sessions.w2.items.push(reply('B-new'));
    await Promise.all([visible(page, 'B-new'), visible(grid, 'B-new')]);
    sessions.w2.items.push(reply('B-next'));
    const gate = delay(grid, sessions.w2);
    await gate.started;
    await tab(page, 'w1');
    gate.release();
    await visible(grid, 'B-next');
    await visible(page, 'A-last');
  } finally {
    await grid.close();
  }
}

const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
try {
  for (const scenario of [switching, reading, history, identities, concurrent]) {
    const server = await startBrowserPreview();
    const phone = scenario === reading;
    const page = await browser.newPage({
      viewport: { width: phone ? 390 : 1440, height: 844 },
      hasTouch: phone,
    });
    page.setDefaultTimeout(6000);
    const sessions = {
      w1: transcript('A'),
      w2: transcript('B'),
      w3: { id: 'C', session_id: 'C-conv', items: [] },
    };
    try {
      await fixture(page, sessions);
      await page.goto(server.base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
      await visible(page, 'A-last');
      if (!phone) {
        await page
          .getByRole('tablist', { name: 'Open pages' })
          .getByRole('tab', { selected: true })
          .click({ button: 'right' });
        await page.getByRole('menuitem', { name: 'Pin tab', exact: true }).click();
      }
      await scenario(page, sessions, server.base);
    } catch (error) {
      console.error(scenario.name, error);
      process.exitCode = 1;
    } finally {
      await page.close();
      await server.close();
    }
  }
} finally {
  await browser.close();
}
