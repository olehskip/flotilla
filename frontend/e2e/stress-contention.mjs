/* global document, window */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
const preview = await startBrowserPreview();

/** Serve the same delta format as a normal chat poll. */
function reply(route, messages) {
  const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
  const items = messages.map((text, i) => ({
    kind: 'assistant',
    ts: `2026-12-17T10:00:0${i}Z`,
    text,
  }));
  return route.fulfill({ json: { from, items: items.slice(from), cursor: String(items.length) } });
}

try {
  const page = await browser.newPage();
  page.setDefaultTimeout(15_000);
  await page.clock.install();
  let requests = 0;
  const slow = Promise.withResolvers();
  const late = Promise.withResolvers();
  await page.route('**/api/sessions/w1/chat?*', (route) => {
    requests++;
    if (requests === 1) return route.fulfill({ status: 503, json: { detail: 'unavailable' } });
    if (requests === 2) return reply(route, ['hello']);
    if (requests === 3) return slow.resolve(route);
    if (requests === 4) return reply(route, ['hello', 'Next message for @w2']);
    return late.resolve(route);
  });
  await page.route('**/api/sessions/w2/chat?*', (route) => reply(route, ['Second conversation']));
  await page.goto(preview.base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
  const retry = page.getByRole('button', { name: 'Retry', exact: true }).first();
  await retry.waitFor();
  const focusBurst = () =>
    page.evaluate(() => {
      for (let i = 0; i < 4; i++) {
        document.dispatchEvent(new Event('visibilitychange'));
        window.dispatchEvent(new Event('focus'));
      }
    });
  await focusBurst();
  await page.clock.fastForward(250);
  assert.equal(requests, 1, 'focus must respect backoff after a failed read');
  await retry.click();
  const hello = page.getByText('hello', { exact: true }).first();
  await hello.waitFor();
  await slow.promise;
  await focusBurst();
  const timedOut = page.waitForEvent('requestfailed', (req) => req.url().includes('/w1/chat?'));
  await page.clock.fastForward(30_001);
  await timedOut;
  assert.equal(requests, 3);
  assert.ok(await hello.isVisible());
  await focusBurst();
  await page.clock.fastForward(250);
  assert.equal(requests, 3, 'focus must respect backoff after a timed-out refresh');
  const link = page.getByRole('link', { name: '@w2', exact: true });
  await link.waitFor();
  const held = await late.promise;
  await link.click();
  const second = page.getByText('Second conversation', { exact: true }).first();
  await second.waitFor();
  await reply(held, ['hello', 'Next message for @w2', 'Late reply']);
  assert.ok(await second.isVisible());
  assert.equal(await page.getByText('Late reply', { exact: true }).count(), 0);
} finally {
  await browser.close();
  await preview.close();
}
