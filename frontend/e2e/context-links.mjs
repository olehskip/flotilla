/* global document */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const empty = { ahead: 0, behind: 0, review: null, specs: [] };
const longName = 'long-'.repeat(30) + '.md';

/** Keep desktop session controls and the sticky Telegram request clickable together. */
async function checkDesktopRequest(page) {
  const request = page.locator('.flotilla-toasts .flotilla-toast:visible', {
    hasText: /telegram/i,
  });
  await request.waitFor();
  const header = page.locator('header:has(.flotilla-session-head):visible');
  const head = await header.boundingBox();
  const card = await request.boundingBox();
  assert.ok(card.y >= head.y + head.height, 'Telegram overlaps session controls or links');
  await page.getByRole('button', { name: 'Actions of w1', exact: true }).click({ trial: true });
  for (const name of ['Accept', 'Reject']) {
    await request.getByRole('button', { name, exact: true }).click({ trial: true });
  }
}

/** D1-D3, D9: Exercise each link using the ordinary session routes. */
async function check(page, base, phone) {
  const review = {
    provider: phone ? 'github' : 'gitlab',
    number: phone ? 42 : 142,
    title: 'Ship cockpit links',
    url: phone
      ? 'https://github.com/team/repo/pull/42'
      : 'https://gitlab.example/team/repo/-/merge_requests/142',
    target: 'release-branch',
    status: 'failed',
  };
  const specs = ['specs/' + longName, 'specs/a.md', 'specs/b.md'];
  const context = { ahead: 2, behind: 1, review, specs };
  await page.route('**/api/sessions/*/context-links', (route) =>
    route.fulfill({ json: route.request().url().includes('/w1/') ? context : empty }),
  );
  const chat = base + 'sessions/w1/chat';
  await page.goto(chat);
  const external = page.locator('a[href="' + review.url + '"]');
  await external.waitFor();
  assert.ok((await external.innerText()).includes(phone ? '#42' : '!142'));
  assert.equal(await external.getAttribute('target'), '_blank');
  assert.equal(await external.getAttribute('rel'), 'noopener noreferrer');
  await page.getByText('↑2', { exact: false }).first().waitFor();
  await page.getByText('↓1', { exact: false }).first().waitFor();
  if (!phone) {
    await external.hover();
    const tooltip = page.getByRole('tooltip').filter({ hasText: review.title });
    await tooltip.waitFor();
    assert.match(await tooltip.innerText(), /release-branch/);
    assert.match(await tooltip.innerText(), /failed/i);
  }
  const spec = page.getByText('a.md', { exact: true }).first();
  const overflow = page.getByText('+1', { exact: true }).first();
  for (const locator of [external, page.getByText(longName).first(), spec, overflow]) {
    await locator.waitFor();
    const rect = await locator.boundingBox();
    assert.ok(
      rect.width > 0 && rect.x >= 0 && rect.x + rect.width <= page.viewportSize().width + 1,
    );
  }
  assert.ok(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= document.documentElement.clientWidth,
    ),
  );
  if (!phone) await checkDesktopRequest(page);
  await spec.click();
  await page.waitForURL(
    (u) => u.pathname === '/sessions/w1/specs' && u.searchParams.get('path') === 'specs/a.md',
  );
  await page.getByText('Another review artifact.', { exact: true }).waitFor();
  await page.goto(chat);
  await overflow.click();
  await page.waitForURL((u) => u.pathname === '/sessions/w1/specs');
  await page.goto(base + 'sessions/w2/chat');
  await page.getByRole('button', { name: 'Actions of w2', exact: true }).waitFor();
  assert.equal(await external.count(), 0);
  assert.equal(await page.getByText(longName).count(), 0);
}

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const width of [1440, 390]) {
      const phone = width === 390;
      const page = await browser.newPage({ viewport: { width, height: 844 }, hasTouch: phone });
      page.setDefaultTimeout(6000);
      try {
        await check(page, server.base, phone);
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
