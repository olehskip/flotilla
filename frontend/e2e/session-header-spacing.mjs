/* global document, getComputedStyle, requestAnimationFrame */
import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const [, screenshots] = process.argv.slice(2);
const closeTo = (actual, expected, message) =>
  assert.ok(Math.abs(actual - expected) <= 1, `${message}: ${actual}px, expected ${expected}px`);
const centerX = ({ x, width }) => x + width / 2;
const centerY = ({ y, height }) => y + height / 2;
const right = ({ x, width }) => x + width;
const gap = (left, next) => next.x - right(left);

function header(page, scope = page) {
  const head = scope.locator('.flotilla-session-head');
  return {
    head,
    search: head.getByRole('button', { name: 'Search the chat of w1', exact: true }),
    board: head.getByRole('status', { name: /^Session w1:/ }),
    refresh: head.getByRole('button', { name: 'Refresh session', exact: true }),
    details: head.getByRole('button', { name: 'Details', exact: true }),
    actions: head.getByRole('button', { name: 'Actions of w1', exact: true }),
    conversation: scope.getByRole('status', { name: /^Conversation of w1:/ }),
    panel: scope.getByRole('button', { name: 'Toggle right panel', exact: true }),
  };
}

/** Wait for the layout after a navigation, toggle or resize to reach its next paint. */
async function paint(page) {
  await page.evaluate(
    () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
  );
}

/** Measure the real element box, without focus styles or touch-target pseudo-elements. */
async function rect(locator) {
  await locator.waitFor({ state: 'visible' });
  return locator.boundingBox();
}

/** D1: The session dot and neighboring controls occupy the same centered action row. */
async function actionGaps(controls, showSearch = true) {
  const boxes = await Promise.all(
    [
      ...(showSearch ? [controls.search] : []),
      controls.board,
      controls.refresh,
      controls.details,
      controls.actions,
    ].map(rect),
  );
  for (let index = 1; index < boxes.length; index += 1) {
    closeTo(gap(boxes[index - 1], boxes[index]), 8, `Desktop action gap ${index}`);
    closeTo(centerY(boxes[index - 1]), centerY(boxes[index]), `Desktop action center ${index}`);
  }
}

/** D2/D3: The healthy dots and the end of both rows align. */
async function rowAlignment(controls, finalAction = controls.actions) {
  const [board, conversation, panel, last] = await Promise.all(
    [controls.board, controls.conversation, controls.panel, finalAction].map(rect),
  );
  closeTo(centerX(conversation), centerX(board), 'Polling dots share a column');
  closeTo(right(panel), right(last), 'Header and panel action right edges align');
  closeTo(gap(conversation, panel), 8, 'Conversation dot gap');
  closeTo(centerY(conversation), centerY(panel), 'Conversation dot center');
}

/** D3/D4: The viewport contains horizontal overflow. */
async function assertNoPageOverflow(page) {
  const { clientWidth, scrollWidth } = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  assert.equal(scrollWidth, clientWidth, 'Document horizontal overflow');
}

/** D6: Save equivalent baseline and final browser views. */
async function shot(page, width) {
  if (screenshots) {
    await mkdir(screenshots, { recursive: true });
    const path = join(screenshots, `header-${width}.png`);
    await page.screenshot({
      path,
      animations: 'disabled',
      clip: { x: 0, y: 0, width, height: 420 },
    });
    console.log(path);
  }
}

async function openChat(page, base) {
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  return header(page);
}

/** D1/D2/D5: Check wide geometry, changing panel state, and independent status tooltips. */
async function desktop(page, base, width, verify) {
  const controls = await openChat(page, base);
  await controls.board.waitFor();
  await controls.conversation.waitFor();
  await controls.panel.waitFor();
  assert.equal(await controls.panel.getAttribute('aria-expanded'), 'true');
  assert.equal(await controls.panel.textContent(), 'Hide panel');
  await paint(page);
  await shot(page, width);

  await verify('D1 header spacing', () => actionGaps(controls));
  await verify('D2 open rows', () => rowAlignment(controls));

  await controls.panel.click();
  await controls.panel.getByText('Panel', { exact: true }).waitFor();
  assert.equal(await controls.panel.getAttribute('aria-expanded'), 'false');
  await paint(page);
  await verify('D2 closed rows', () => rowAlignment(controls));

  await controls.panel.click();
  await controls.panel.getByText('Hide panel', { exact: true }).waitFor();
  assert.equal(await controls.panel.getAttribute('aria-expanded'), 'true');
  if ((await controls.details.getAttribute('aria-pressed')) !== 'true') {
    await controls.details.click();
  }
  await controls.head
    .getByRole('button', { name: 'Details', exact: true, pressed: true })
    .waitFor();
  await paint(page);
  await verify('D2 Details rows', () => rowAlignment(controls));

  await verify('D5 polling names and tooltips', async () => {
    await controls.board.hover();
    await page
      .getByRole('tooltip')
      .filter({ hasText: /Session w1/ })
      .waitFor();
    await page.mouse.move(0, 0);
    await controls.conversation.focus();
    await page
      .getByRole('tooltip')
      .filter({ hasText: /Conversation of w1/ })
      .waitFor();
  });
  if (width === 1440) {
    await verify('D5 polling errors remain readable', async () => {
      const boardApi = '**/api/board';
      const chatApi = '**/api/sessions/w1/chat?*';
      const unavailable = (route) =>
        route.fulfill({ status: 503, json: { detail: 'Test polling failure' } });
      await page.route(boardApi, unavailable);
      await page.route(chatApi, unavailable);
      try {
        await controls.refresh.click();
        await controls.board.getByText('Update failed', { exact: true }).waitFor();
        await controls.conversation.getByText('Update failed', { exact: true }).waitFor();
      } finally {
        await page.unroute(boardApi, unavailable);
        await page.unroute(chatApi, unavailable);
      }
      await controls.refresh.click();
      await controls.board.getByText('Update failed', { exact: true }).waitFor({ state: 'hidden' });
    });
  }
  await verify('D5 other tab', async () => {
    await page.getByRole('tab', { name: 'Overview', exact: true }).click();
    await controls.panel.waitFor({ state: 'hidden' });
    await controls.conversation.waitFor({ state: 'hidden' });
    await actionGaps(controls, false);
  });
}

/** D3: Keep a contained header at 900px and the compact desktop grid actions. */
async function constrained(page, base, width) {
  const controls = await openChat(page, base);
  await controls.conversation.waitFor();
  assert.equal(await controls.panel.count(), 0, 'No wide panel toggle at 900px');
  await assertNoPageOverflow(page);
  await controls.actions.scrollIntoViewIfNeeded();
  const actionBox = await rect(controls.actions);
  assert.ok(actionBox.x >= 0 && right(actionBox) <= width, 'Constrained Actions stays reachable');
  await shot(page, width);
}

async function grid(page, base, phone, verify) {
  await page.goto(base + 'grid?s=w1', { waitUntil: 'domcontentloaded' });
  const pane = page.locator('.flotilla-pane');
  const controls = header(page, pane);
  const maximise = controls.head.getByRole('button', { name: 'Maximise w1', exact: true });
  await controls.actions.waitFor();
  await maximise.waitFor();
  assert.equal(await controls.panel.count(), 0);
  assert.equal(await controls.board.count(), 0);
  if (phone) {
    assert.equal(await controls.conversation.count(), 0);
    await assertNoPageOverflow(page);
    return;
  }
  await controls.conversation.waitFor();
  assert.equal(await controls.conversation.count(), 1);
  await pane.getByLabel('Tabs of w1', { exact: true }).waitFor();
  await maximise.click();
  const maximised = header(page);
  const back = page.getByRole('button', { name: 'Back to the grid from w1', exact: true });
  await back.waitFor();
  await maximised.panel.waitFor();
  await paint(page);
  await verify('D3 maximised rows', () => rowAlignment(maximised, back));
}

/** D4: Keep expanded phone controls tappable and the desktop-only polling rows absent. */
async function phoneChat(page, base, width) {
  const controls = await openChat(page, base);
  await controls.search.waitFor();
  await controls.actions.waitFor();
  assert.equal(await controls.board.count(), 0);
  assert.equal(await controls.conversation.count(), 0);
  assert.equal(await controls.panel.count(), 0);
  await assertNoPageOverflow(page);
  await shot(page, width);
  for (const control of [controls.search, controls.actions]) {
    const enlarged = await control.evaluate((element) => {
      const box = element.getBoundingClientRect();
      const hitTarget = getComputedStyle(element, '::after');
      return (
        Math.max(box.width, Number.parseFloat(hitTarget.width)) >= 38 &&
        Math.max(box.height, Number.parseFloat(hitTarget.height)) >= 38
      );
    });
    assert.equal(enlarged, true, 'Phone control keeps its touch extension');
  }
  await controls.search.tap();
  const searchDialog = page.getByRole('dialog', { name: 'Search w1' });
  await searchDialog
    .getByRole('searchbox', { name: 'Search the chat of w1', exact: true })
    .waitFor();
  await searchDialog.getByRole('button', { name: 'Close', exact: true }).tap();
  await searchDialog.waitFor({ state: 'hidden' });
  await controls.actions.tap();
  const menu = page.getByRole('dialog', { name: 'Actions of w1' });
  await menu.getByRole('button', { name: /details/i }).waitFor();
  await menu.getByRole('button', { name: /refresh/i }).waitFor();
  await menu.getByRole('button', { name: 'Hide headers', exact: true }).tap();
  await controls.search.waitFor({ state: 'hidden' });
}

const server = await startBrowserPreview();
const failures = [];
try {
  const base = server.base;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [width, height] of [
      [1440, 900],
      [900, 900],
      [390, 844],
    ]) {
      const phone = width === 390;
      const page = await browser.newPage({
        viewport: { width, height },
        hasTouch: phone,
        colorScheme: 'dark',
      });
      page.setDefaultTimeout(6_000);
      page.setDefaultNavigationTimeout(15_000);
      const verify = async (label, check) => {
        try {
          await check();
        } catch (cause) {
          failures.push(
            `${width}×${height} ${label}: ${cause.message.split('\n').slice(0, 3).join(' ')}`,
          );
        }
      };
      try {
        if (width >= 1280) {
          await verify('D1/D2/D5 desktop Chat', () => desktop(page, base, width, verify));
        } else if (phone) {
          await verify('D4 phone Chat', () => phoneChat(page, base, width));
        } else {
          await verify('D3 constrained Chat', () => constrained(page, base, width));
        }
        if (width === 1440 || phone) {
          await verify(phone ? 'D4 phone grid' : 'D3 desktop grid', () =>
            grid(page, base, phone, verify),
          );
        }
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
if (failures.length) {
  for (const failure of failures) console.error(failure);
  process.exitCode = 1;
}
