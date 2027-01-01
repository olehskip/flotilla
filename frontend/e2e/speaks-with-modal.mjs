/* global document, getComputedStyle, innerHeight, innerWidth */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const owner = 'rematching-manager';
const longPeer = 'rematching-faiss-indexes-update';
const direct = [
  'a-direct',
  ...Array.from({ length: 12 }, (_, i) => `peer-${String(i).padStart(2, '0')}`),
  longPeer,
  'z-direct',
];
const indirect = 'aa-indirect';
const names = [owner, ...direct, indirect, 'candidate', 'isolated-browser'];
const ordered = [...direct, indirect];
const total = ordered.length;
const mode = process.argv[2];
const phone = mode === 'phone';
const pairLabel = (peer) => `${owner} ↔ ${peer}`;
const longSummary =
  'Index checks, validation results, and reproducible notes for all of the work planned in the next maintenance window.'.repeat(
    3,
  );

function button(scope, name) {
  return scope.getByRole('button', { name, exact: true });
}

async function fixtures(page, refuseDelete) {
  let edges = [
    ...direct.map((peer) => [owner, peer, { manages: true }]),
    [longPeer, '*'],
    [indirect, '*'],
  ];
  const writes = [];
  let aStatus = 'idle';
  await page.route(/\/api\/board(?:\?.*)?$/, async (route) => {
    const response = await route.fetch();
    const board = await response.json();
    const template = board.sessions.manager;
    board.sessions = Object.fromEntries(
      names.map((name) => [
        name,
        {
          ...template,
          id: 'test-' + name,
          kind: 'sdk',
          screen: 'flotilla_' + name,
          session_id: 'test-conversation-' + name,
          parent: null,
          title: null,
          role: name === owner ? 'manager' : 'worker',
          isolated: name === 'isolated-browser',
          running: name !== 'z-direct',
          status: name === longPeer ? 'busy' : name === 'a-direct' ? aStatus : 'idle',
          summary: name === longPeer ? longSummary : name === 'peer-03' ? 'Pomegranate checks' : '',
          activity: null,
          runs: [],
        },
      ]),
    );
    await route.fulfill({ json: board });
  });
  await page.route(/\/api\/graph(?:\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        nodes: names.map((id) => ({ id, flotilla: true, running: id !== 'z-direct' })),
        graph: [],
        edges: [],
      },
    }),
  );
  await page.route(/\/api\/graph\/edges(?:\?.*)?$/, async (route) => {
    const request = route.request();
    const method = request.method();
    if (method === 'GET') return route.fulfill({ json: { edges } });
    const url = new URL(request.url());
    const payload =
      method === 'DELETE' ? Object.fromEntries(url.searchParams) : request.postDataJSON();
    const { a, b, manages } = payload;
    const index = edges.findIndex(
      ([left, right]) => (left === a && right === b) || (left === b && right === a),
    );
    writes.push({ method, payload });
    if (method === 'POST') {
      if (index < 0) edges.push([a, b, { manages: true }]);
      return route.fulfill({ json: { pair: [a, b], added: index < 0 } });
    }
    assert.ok(index >= 0, 'Mutation targets a stored edge');
    if (method === 'PATCH') {
      edges[index] = [a, b, { manages }];
      return route.fulfill({ json: { pair: [a, b], manages } });
    }
    assert.equal(method, 'DELETE');
    if (refuseDelete) return route.fulfill(await refuseDelete());
    edges.splice(index, 1);
    return route.fulfill({ json: { pair: [a, b], removed: true } });
  });
  return {
    writes,
    setBusy: () => {
      aStatus = 'busy';
    },
  };
}

function editor(page, name = owner) {
  return page.getByRole('dialog', { name: new RegExp(`^Speaks with · ${name}(?:\\s|$)`) });
}

function filterBox(dialog) {
  const name = 'Search peers';
  return dialog.getByRole('textbox', { name }).or(dialog.getByRole('searchbox', { name }));
}

function rowFor(dialog, peer) {
  return dialog
    .getByRole('link', { name: peer, exact: true })
    .locator('xpath=ancestor::*[.//button[starts-with(@aria-label,"Remove pair ")]][1]');
}

async function linkedPeers(dialog) {
  return (await dialog.getByRole('link').allTextContents()).filter((name) => names.includes(name));
}

async function openFromTable(page, base, name = owner) {
  await page.goto(base + 'sessions', { waitUntil: 'domcontentloaded' });
  await button(page, `Edit speaks with of ${name}`).click();
  assert.equal(new URL(page.url()).pathname, '/sessions');
  await editor(page, name).waitFor();
  return editor(page, name);
}

async function detailsEditor(page, base, name = owner) {
  await page.goto(`${base}sessions/${name}/chat`, { waitUntil: 'domcontentloaded' });
  if (phone) {
    await button(page, `Actions of ${name}`).click();
    const actions = page.getByRole('dialog', { name: `Actions of ${name}` });
    await actions.getByRole('button', { name: /details/i }).click();
  } else {
    const details = button(page, 'Details');
    await details.waitFor();
    if ((await details.getAttribute('aria-pressed')) !== 'true') await details.click();
  }
  await page
    .getByRole('button', { name: new RegExp(`^(?:Edit )?Speaks with of ${name}$`, 'i') })
    .click();
  await editor(page, name).waitFor();
  return editor(page, name);
}

async function palette(page, dialog, key, select = false) {
  const peerSearch = filterBox(dialog);
  await peerSearch.fill('a-direct');
  await page.keyboard.press(key);
  const command = page.getByRole('dialog', { name: 'Command palette' });
  await command.waitFor();
  await dialog.waitFor({ state: 'hidden' });
  const search = command.getByRole('combobox', { name: 'Search session names and summaries' });
  await search.waitFor();
  await page.waitForFunction(
    () =>
      document.activeElement?.getAttribute('aria-label') === 'Search session names and summaries',
  );
  await search.fill('candidate');
  const candidate = command.getByRole('option', { name: /^candidate\b/ });
  await candidate.waitFor();
  if (select) {
    await candidate.click();
    await page.waitForURL(/\/sessions\/candidate(?:\/|$)/);
  } else {
    await page.keyboard.press('Escape');
  }
  await command.waitFor({ state: 'hidden' });
  await dialog.waitFor({ state: 'hidden' });
}

async function scrollableList(link) {
  return link.evaluate((element) => {
    for (
      let parent = element.parentElement;
      parent && parent.getAttribute('role') !== 'dialog';
      parent = parent.parentElement
    ) {
      const { overflowY } = getComputedStyle(parent);
      if (['auto', 'scroll'].includes(overflowY) && parent.scrollHeight > parent.clientHeight) {
        return {
          height: parent.getBoundingClientRect().height,
          limit: innerHeight * 0.55,
          top: parent.scrollTop,
        };
      }
    }
    return null;
  });
}

async function layoutSearchAndGrouping(page, dialog, setBusy) {
  await page.waitForFunction(
    (element) => Math.abs(element.getBoundingClientRect().width - element.offsetWidth) <= 0.5,
    await dialog.elementHandle(),
  );
  const box = await dialog.boundingBox();
  if (phone) {
    assert.ok(box.x >= 0 && box.x + box.width <= 391, 'Dialog fits the phone viewport');
    assert.ok(
      await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
      'Board does not overflow horizontally',
    );
  } else {
    assert.ok(Math.abs(box.width - 640) <= 1, `Dialog width ${box.width}`);
  }
  const search = filterBox(dialog);
  const long = dialog.getByRole('link', { name: longPeer, exact: true });
  await long.waitFor();
  const scroll = await scrollableList(long);
  assert.ok(
    scroll && scroll.height <= scroll.limit + 2,
    'Peer list has a bounded vertical scroller',
  );
  assert.equal(scroll.top, 0);
  assert.deepEqual(await linkedPeers(dialog), ordered);
  await dialog.getByText(String(total), { exact: true }).waitFor();
  await search.fill('FAISS-INDEXES');
  assert.deepEqual(await linkedPeers(dialog), [longPeer]);
  await dialog.getByText(String(total), { exact: true }).waitFor();
  const longRow = rowFor(dialog, longPeer);
  await longRow.getByText('busy', { exact: false }).waitFor();
  await longRow.getByText(/also via \*/i).waitFor();
  const manage = longRow.getByRole('switch', { name: 'Manages', exact: true });
  const remove = button(longRow, `Remove pair ${pairLabel(longPeer)}`);
  const [nameBox, manageBox, removeBox] = await Promise.all(
    [long, manage, remove].map((element) => element.boundingBox()),
  );
  const overlaps = (a, b) =>
    a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
  assert.equal(
    overlaps(nameBox, manageBox) || overlaps(nameBox, removeBox),
    false,
    'Peer name does not overlap actions',
  );
  assert.equal(await long.innerText(), longPeer);
  assert.ok(
    Math.abs(manageBox.y + manageBox.height / 2 - (removeBox.y + removeBox.height / 2)) <= 2,
    'Management and removal stay on a shared row',
  );
  const summaryLine = longRow.getByText(longSummary, { exact: true });
  assert.equal(
    await summaryLine.evaluate((element) => getComputedStyle(element).textOverflow),
    'ellipsis',
  );
  await search.fill('POMEGRANATE');
  assert.deepEqual(await linkedPeers(dialog), ['peer-03']);
  await search.fill('missing-browser-peer');
  await dialog.getByText('No matching peers', { exact: false }).waitFor();
  await dialog.getByRole('combobox', { name: `Pair ${owner} with` }).waitFor();
  assert.deepEqual(await linkedPeers(dialog), []);
  await search.clear();
  assert.deepEqual(await linkedPeers(dialog), ordered);
  const idleRow = rowFor(dialog, 'a-direct');
  await idleRow.getByText('idle', { exact: false }).waitFor();
  setBusy();
  await idleRow.getByText('busy', { exact: false }).waitFor();
  await rowFor(dialog, 'z-direct').getByText('stopped', { exact: false }).waitFor();
  await dialog.getByRole('link', { name: indirect, exact: true }).scrollIntoViewIfNeeded();
  assert.equal(
    await dialog
      .getByRole('button', { name: `Remove pair ${pairLabel(indirect)}`, exact: true })
      .count(),
    0,
  );
  await search.fill('a-direct');
}

async function mutate(page, dialog, writes) {
  const picker = dialog.getByRole('combobox', { name: `Pair ${owner} with` });
  if (phone) {
    await page
      .locator('.ant-modal:visible[class*="ant-zoom-"]')
      .first()
      .waitFor({ state: 'hidden' });
  }
  await picker.press('ArrowDown');
  await picker.fill('candidate');
  await page
    .locator('.ant-select-dropdown:visible:not([class*="ant-slide-"])')
    .locator('.ant-select-item-option')
    .filter({ hasText: /^candidate$/ })
    .click();
  await button(dialog, 'Add').click();
  const candidate = dialog.getByRole('link', { name: 'candidate', exact: true });
  await candidate.waitFor();
  await dialog.getByText(String(total + 1), { exact: true }).waitFor();
  assert.ok(await button(dialog, 'Add').isDisabled(), 'Successful add clears the selected peer');
  const candidateRow = rowFor(dialog, 'candidate');
  const manages = candidateRow.getByRole('switch', { name: 'Manages', exact: true });
  await manages.click();
  await candidateRow
    .getByRole('switch', { name: 'Manages', exact: true, checked: false })
    .waitFor();
  await candidate.waitFor();
  const remove = button(candidateRow, `Remove pair ${pairLabel('candidate')}`);
  await remove.click();
  const confirmation = page
    .getByRole('dialog')
    .or(page.getByRole('alertdialog'))
    .filter({ has: page.getByRole('button', { name: 'Cancel', exact: true }) })
    .last();
  await button(confirmation, 'Cancel').click();
  await candidate.waitFor();
  assert.deepEqual(writes, [
    { method: 'POST', payload: { a: owner, b: 'candidate' } },
    { method: 'PATCH', payload: { a: owner, b: 'candidate', manages: false } },
  ]);
  await remove.click();
  await confirmation.getByRole('button', { name: /^Remove(?: pair)?$/i }).click();
  await candidate.waitFor({ state: 'hidden' });
  await dialog.getByText(String(total), { exact: true }).waitFor();
  assert.deepEqual(writes.at(-1), { method: 'DELETE', payload: { a: owner, b: 'candidate' } });
  assert.equal(writes.length, 3);
}

async function scenario(page, base) {
  const { writes, setBusy } = await fixtures(page);
  const dialog = await (phone ? detailsEditor : openFromTable)(page, base);
  await layoutSearchAndGrouping(page, dialog, setBusy);
  await page.keyboard.press('Escape');
  await dialog.waitFor({ state: 'hidden' });
  if (phone) await detailsEditor(page, base);
  else await button(page, `Edit speaks with of ${owner}`).click();
  const search = filterBox(dialog);
  await search.waitFor();
  assert.equal(await search.inputValue(), '');
  assert.equal(
    (await scrollableList(dialog.getByRole('link', { name: longPeer, exact: true }))).top,
    0,
  );
  await mutate(page, dialog, writes);
  if (!phone) {
    await page.mouse.click(2, 2);
    await dialog.waitFor({ state: 'hidden' });
    await button(page, `Edit speaks with of ${owner}`).click();
    await dialog.waitFor();
  }
  await palette(page, dialog, 'Control+k');
  const details = await detailsEditor(page, base);
  await palette(page, details, 'Meta+k', true);
  await detailsEditor(page, base);
  await details.getByRole('link', { name: longPeer, exact: true }).click();
  await page.waitForURL(new RegExp(`/sessions/${longPeer}(?:/|$)`));
  await details.waitFor({ state: 'hidden' });
  assert.equal(writes.length, 3, 'Dismissal and navigation do not write pairs');
  const isolated = await (phone ? detailsEditor : openFromTable)(page, base, 'isolated-browser');
  await isolated.getByText('isolated', { exact: true }).waitFor();
  assert.ok(await button(isolated, 'Add').isDisabled());
  assert.deepEqual(await linkedPeers(isolated), []);
}

async function overviewScenario(page, base) {
  await fixtures(page);
  await page.goto(`${base}sessions/${owner}/overview`, { waitUntil: 'domcontentloaded' });
  const heading = page.getByRole('heading', { name: 'Speaks with', exact: true });
  await heading.waitFor();
  const tableSection = heading.locator('xpath=ancestor::*[.//table][1]');
  const directRow = tableSection
    .getByRole('row')
    .filter({ has: page.getByRole('link', { name: longPeer, exact: true }) });
  await directRow.getByRole('switch', { name: 'Manages', exact: true }).waitFor();
  await button(directRow, `Remove pair ${pairLabel(longPeer)}`).waitFor();
  await tableSection.getByRole('combobox', { name: `Pair ${owner} with` }).waitFor();
  const indirectRow = tableSection
    .getByRole('row')
    .filter({ has: page.getByRole('link', { name: indirect, exact: true }) });
  await indirectRow.getByText(/^through /).waitFor();
  assert.equal(await indirectRow.getByRole('switch').count(), 0);
}

async function lateRemoveRefusal(page, base) {
  const reason = 'Pair remove was refused by the server';
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  try {
    const { writes } = await fixtures(page, async () => {
      await gate;
      return { status: 409, json: { detail: reason } };
    });
    const dialog = await openFromTable(page, base);
    const removeName = `Remove pair ${pairLabel(longPeer)}`;
    await button(rowFor(dialog, longPeer), removeName).click();
    const confirm = page.getByRole('dialog', { name: `${removeName}?`, exact: true });
    const isDelete = (request) =>
      request.method() === 'DELETE' && new URL(request.url()).pathname === '/api/graph/edges';
    const requested = page.waitForRequest(isDelete);
    await button(confirm, 'Remove pair').click();
    await requested;
    await page.keyboard.press('Control+k');
    const palette = page.getByRole('dialog', { name: 'Command palette', exact: true });
    await palette.waitFor();
    await dialog.waitFor({ state: 'hidden' });
    await confirm.waitFor({ state: 'hidden' });
    await page.keyboard.press('Escape');
    await palette.waitFor({ state: 'hidden' });
    const responseReceived = page.waitForResponse((response) => isDelete(response.request()));
    release();
    const response = await responseReceived;
    assert.equal(response.status(), 409);
    assert.deepEqual(await response.json(), { detail: reason });
    await page.getByText(reason, { exact: true }).filter({ visible: true }).waitFor();
    await button(page, `Edit speaks with of ${owner}`).click();
    await button(rowFor(dialog, longPeer), removeName).waitFor();
    assert.deepEqual(writes, [{ method: 'DELETE', payload: { a: owner, b: longPeer } }]);
  } finally {
    release();
  }
}

const preview = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({
      viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      hasTouch: phone,
    });
    page.setDefaultTimeout(7500);
    const run = { overview: overviewScenario, refusal: lateRemoveRefusal }[mode] ?? scenario;
    await run(page, preview.base);
  } finally {
    await browser.close();
  }
} finally {
  await preview.close();
}
