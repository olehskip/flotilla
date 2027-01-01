/* global window, HTMLTextAreaElement, InputEvent, CompositionEvent */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(7500);
    let attempts = 0;
    const held = {
      count: 4,
      release_at: new Date(Date.now() + 58000).toISOString(),
      previews: [
        { kind: 'peer', sender: 'alice' },
        { kind: 'watch', id: 'w1' },
        { kind: 'delegate', id: 'd1' },
        { kind: 'summary' },
      ],
    };
    await page.route(/\/api\/board(\?.*)?$/, async (route) => {
      const response = await route.fetch();
      const json = await response.json();
      json.sessions.w1.draft_wait_held = attempts < 2 ? held : null;
      await route.fulfill({ response, json });
    });
    await page.route('**/api/sessions/w1/deliver-held', async (route) => {
      assert.equal(route.request().method(), 'POST');
      attempts++;
      await route.fulfill(
        attempts === 1 ? { status: 503, json: { detail: 'Retry' } } : { json: { released: 4 } },
      );
    });
    await page.goto(server.base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
    const button = page.getByRole('button', { name: /deliver now/i });
    await button.waitFor();
    const indicators = page.getByText(/Waiting on you/i).filter({ visible: true });
    await indicators.nth(1).waitFor();
    const preview = button.locator(
      'xpath=ancestor::*[contains(., "alice") and contains(., "d1") and contains(., "w1")][1]',
    );
    const initial = await preview.innerText();
    assert.match(initial, /\b4\b/);
    const seconds = (text) => Number(text.match(/(?<!\d)([1-5]\d)(?!\d)/)?.[1]);
    await page.waitForTimeout(1500);
    assert.ok(seconds(await preview.innerText()) < seconds(initial), initial);
    await button.click();
    await page.waitForResponse('**/api/board*');
    assert.equal(attempts, 1);
    assert.ok((await indicators.count()) >= 2);
    await button.click();
    await button.waitFor({ state: 'hidden' });
    await indicators.first().waitFor({ state: 'hidden' });
    assert.equal(attempts, 2);
    await phoneDraft(browser);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}

/** D1 to D3. Exercise phone input without keydown, blur or repeated taps. */
async function phoneDraft(browser) {
  const page = await browser.newPage({
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
  });
  page.setDefaultTimeout(7500);
  const puts = [];
  const sends = [];
  const releases = [];
  let held = null;
  let clearedBoards = 0;
  await page.route('**/api/board*', async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    Object.assign(json.sessions.w1, { status: 'waiting', draft_wait_held: held });
    await route.fulfill({ response, json });
    if (releases.length && !json.sessions.w1.draft_wait_held) clearedBoards++;
  });
  await page.route('**/api/sessions/w1/deliver-held', async (route) => {
    releases.push([route.request().method(), route.request().postDataJSON()]);
    held = null;
    await route.fulfill({ json: { released: 1 } });
  });
  page.on('request', (req) => {
    if (req.url().endsWith('/draft') && req.method() === 'PUT') puts.push(req.postDataJSON().text);
    if (req.url().endsWith('/send')) sends.push(req.postDataJSON().text);
  });
  await page.clock.install();
  await page.goto(server.base + 'sessions/w1');
  await page.clock.pauseAt(new Date(Date.now() + 5000));
  const box = page.getByLabel('Text for w1', { exact: true });
  await box.focus();
  assert.equal(await box.inputValue(), '');
  const values = Array.from({ length: 18 }, (_, i) => 'a note hello wolrd'.slice(0, i + 1));
  values.push('hello wolrd', 'hello world');
  const finalPut = page.waitForRequest(
    (req) =>
      req.url().endsWith('/draft') &&
      req.method() === 'PUT' &&
      req.postDataJSON().text === 'hello world',
  );
  for (const [i, value] of values.entries()) {
    await box.evaluate(
      (input, { i, value }) => {
        const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
        if (i === 1)
          input.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
        if (i === 3)
          input.dispatchEvent(
            new CompositionEvent('compositionend', { bubbles: true, data: 'a n' }),
          );
        const isComposing = i === 1 || i === 2;
        const inputType = isComposing
          ? 'insertCompositionText'
          : i === 19
            ? 'insertReplacementText'
            : 'insertText';
        set.call(input, value);
        input.dispatchEvent(
          new InputEvent('input', { bubbles: true, inputType, isComposing, data: value }),
        );
      },
      { i, value },
    );
    await page.clock.runFor(100);
  }
  await page.clock.runFor(1000);
  await page.clock.resume();
  await finalPut;
  assert.equal(await box.inputValue(), 'hello world');
  assert.equal(puts[0], 'a', JSON.stringify(puts));
  assert.ok(puts.length <= 3, JSON.stringify(puts));
  assert.equal(puts.at(-1), 'hello world');
  assert.deepEqual(sends, []);
  await box.fill('hello');
  await page.evaluate(() => {
    Object.defineProperty(window.visualViewport, 'height', { value: 420 });
    window.visualViewport.dispatchEvent(new Event('resize'));
  });
  held = {
    count: 1,
    release_at: new Date((await page.evaluate(() => Date.now())) + 59000).toISOString(),
    previews: [{ kind: 'delegate', id: 'd1' }],
  };
  const button = page.getByRole('button', { name: /deliver now/i });
  await button.waitFor();
  const preview = button.locator(
    'xpath=ancestor::*[contains(., "Waiting on you") and contains(., "d1")][1]',
  );
  const initial = await preview.innerText();
  assert.match(initial, /\b1\b/);
  const bounds = await preview.boundingBox();
  const composer = await box.boundingBox();
  assert.ok(
    bounds.y >= 0 &&
      bounds.x >= 0 &&
      bounds.x + bounds.width <= 390 &&
      bounds.y + bounds.height <= composer.y &&
      composer.y + composer.height <= 420,
    JSON.stringify({ bounds, composer }),
  );
  const seconds = (text) => Number(text.match(/(\d+)s\b/)?.[1]);
  await page.waitForTimeout(1500);
  assert.ok(seconds(await preview.innerText()) < seconds(initial), initial);
  await button.evaluate((control) => {
    const doc = window.document;
    window.deliveryEvents = [];
    for (const type of ['pointerdown', 'pointerup', 'blur', 'click']) {
      doc.addEventListener(
        type,
        ({ target, clientX, clientY }) => {
          const { x, y, width, height } = control.getBoundingClientRect();
          window.deliveryEvents.push({
            type,
            target: target.tagName,
            deliver: control.contains(target),
            toast: !!target.closest('.flotilla-toasts'),
            point: [clientX, clientY],
            button: [x, y, width, height],
            sync: doc.querySelector('.flotilla-chat-sync [role="status"]')?.textContent,
          });
        },
        { capture: true, once: true },
      );
    }
  });
  try {
    await button.tap();
    await button.waitFor({ state: 'hidden' });
  } catch (error) {
    const events = await page.evaluate(() => window.deliveryEvents).catch(() => null);
    console.error(
      'Phone Deliver now failed',
      JSON.stringify({ events, releases: releases.length, clearedBoards, sends: sends.length }),
    );
    throw error;
  }
  assert.deepEqual(releases, [['POST', {}]]);
  assert.deepEqual(sends, []);
  assert.equal(await box.inputValue(), 'hello');
}
