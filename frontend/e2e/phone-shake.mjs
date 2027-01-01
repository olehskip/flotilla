/* global window, document, requestAnimationFrame */
import assert from 'node:assert/strict';
import { existsSync, readdirSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

/** Find Playwright from node_modules or the cached npx download so the script runs standalone. */
export async function loadPlaywright() {
  try {
    return await import('playwright');
  } catch {
    // ignore and search ~/.npm/_npx
  }
  const npxDir = join(homedir(), '.npm', '_npx');
  if (existsSync(npxDir)) {
    for (const entry of readdirSync(npxDir)) {
      const candidate = join(npxDir, entry, 'node_modules', 'playwright', 'index.mjs');
      if (existsSync(candidate)) {
        return await import(pathToFileURL(candidate).href);
      }
    }
  }
  throw new Error('Playwright not found. Install playwright or populate ~/.npm/_npx.');
}

export function chromiumExecutable() {
  const cached = join(
    homedir(),
    '.cache',
    'ms-playwright',
    'chromium-1248',
    'chrome-linux64',
    'chrome',
  );
  return existsSync(cached) ? cached : undefined;
}

async function scrollPanel(page, base) {
  await page.goto(base + 'settings', { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => {
    const main = document.querySelector('main');
    return main && main.scrollHeight - main.clientHeight >= 320;
  });
  const position = await page.getByRole('main').evaluate(async (panel) => {
    const before = panel.scrollTop;
    panel.scrollTop = 320;
    window.scrollTo(0, 400);
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return {
      before,
      after: panel.scrollTop,
      windowY: window.scrollY,
      documentTop: document.scrollingElement.scrollTop,
    };
  });
  assert.ok(position.after > position.before);
  assert.equal(position.windowY, 0);
  assert.equal(position.documentTop, 0);
}

async function navigateFromHeader(page, base) {
  await page.goto(base + 'sessions', { waitUntil: 'domcontentloaded' });
  await page.getByRole('button', { name: 'Sections', exact: true }).tap();
  await page
    .getByRole('navigation', { name: 'Sections' })
    .getByRole('button', { name: 'Other', exact: true })
    .tap();
  await page.waitForURL(base + 'messages');
  await page.getByRole('heading', { name: 'Messages', level: 1, exact: true }).waitFor();
  assert.equal(await page.locator('.flotilla-tab-strip:visible').count(), 0);
}

async function readDuringUpdate(page, base) {
  const shake = async (data) => {
    const response = await page.request.post(base + 'api/mock/shake', { data });
    assert.ok(response.ok(), await response.text());
  };
  await shake({ action: 'seed_long', count: 25 });
  await page.goto(base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
  const chat = page.locator('.flotilla-chat-scroll');
  await page.waitForFunction(() => {
    const panel = document.querySelector('.flotilla-chat-scroll');
    return (
      panel &&
      panel.scrollTop > 600 &&
      panel.scrollHeight - panel.clientHeight - panel.scrollTop <= 2
    );
  });
  // Wait for mixed-height history to settle before the reader scrolls up.
  await chat.evaluate(
    (panel) =>
      new Promise((resolve) => {
        let height = panel.scrollHeight;
        let since = performance.now();
        function check(now) {
          if (panel.scrollHeight !== height) {
            height = panel.scrollHeight;
            since = now;
          }
          if (now - since >= 350) resolve();
          else requestAnimationFrame(check);
        }
        requestAnimationFrame(check);
      }),
  );
  await chat.hover();
  await page.mouse.wheel(0, -500);
  await page.waitForFunction(() => {
    const panel = document.querySelector('.flotilla-chat-scroll');
    return panel.scrollHeight - panel.clientHeight - panel.scrollTop > 450;
  });
  const selected = await chat.evaluate((panel) => {
    const bounds = panel.getBoundingClientRect();
    const paragraph = [...panel.querySelectorAll('[data-chat-source] p')].find((item) => {
      const rect = item.getBoundingClientRect();
      return item.textContent.trim() && rect.top >= bounds.top && rect.bottom <= bounds.bottom;
    });
    if (!paragraph) throw new Error('No settled chat paragraph in view');
    const range = document.createRange();
    range.selectNodeContents(paragraph);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    return selection.toString();
  });
  const quote = page
    .locator('.flotilla-quote-float')
    .getByRole('button', { name: 'Quote', exact: true });
  await quote.waitFor();
  const before = await chat.evaluate((panel) => panel.scrollTop);
  const text = 'Live update while the user is reading earlier messages';
  await shake({ action: 'delta', text });
  await chat.getByText(text, { exact: false }).first().waitFor({ state: 'attached' });
  const after = await chat.evaluate(async (panel) => {
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return panel.scrollTop;
  });
  assert.ok(Math.abs(after - before) <= 1, 'Chat moved from ' + before + ' to ' + after);
  assert.equal(await page.evaluate(() => window.getSelection().toString()), selected);
  assert.ok(await quote.isVisible(), 'The Quote control remains visible after a live update');
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { startBrowserPreview } = await import('./browser-preview.mjs');
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const checks = {};
  try {
    for (const [id, scenario] of Object.entries({
      po1: scrollPanel,
      po4: navigateFromHeader,
      po5: readDuringUpdate,
    })) {
      const preview = await startBrowserPreview();
      try {
        const context = await browser.newContext({
          viewport: { width: 390, height: 664 },
          isMobile: true,
          hasTouch: true,
        });
        try {
          const page = await context.newPage();
          page.setDefaultTimeout(10000);
          const errors = [];
          page.on('pageerror', (error) => errors.push(error.message));
          await scenario(page, preview.base);
          assert.deepEqual(errors, []);
          checks[id] = { ok: true };
        } finally {
          await context.close();
        }
      } catch (error) {
        checks[id] = { ok: false, error: error.stack };
      } finally {
        await preview.close();
      }
    }
  } finally {
    await browser.close();
  }
  const report = JSON.stringify({ checks }, null, 2);
  const output = process.argv.find((arg) => arg.startsWith('--report='));
  if (output) writeFileSync(output.slice('--report='.length), report);
  else console.log(report);
  if (!output || process.argv.includes('--assert'))
    assert.ok(
      Object.values(checks).every((check) => check.ok),
      report,
    );
}
