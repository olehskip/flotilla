/* global document, window, getComputedStyle */
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const fence = (language, body, marker = '```') => [marker + language, body + marker].join('\n');

const isRenderMermaidUrl = (url) =>
  /\/renderMermaid(?:[.-][^/?#]*)?\.(?:ts|js)(?:[?#]|$)/i.test(url);

async function mockChatItems(page, items) {
  await page.route('**/api/sessions/w1/chat?*', (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: { from, items: items.slice(from), cursor: String(items.length) },
    });
  });
}

function mockChat(page, text) {
  return mockChatItems(page, [{ kind: 'assistant', ts: '2026-12-20T10:00:00Z', text }]);
}

/** D1: Zero Mermaid requests without a Mermaid fence; on-demand fetch when one is present. */
async function d1OnDemandLoad(browser, base) {
  // Part 1: prose + bash fence -> zero requests for renderMermaid.
  {
    const context = await browser.newContext({
      viewport: { width: 1440, height: 900 },
      colorScheme: 'dark',
    });
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(8000);
      const requests = [];
      page.on('request', (req) => requests.push(req.url()));

      await mockChat(
        page,
        'Plain prose before a shell block.\n\n' + fence('bash', 'if true; then echo lazy; fi\n'),
      );
      await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
      const bashCode = page.locator('pre > code').filter({ hasText: 'echo lazy' }).first();
      await bashCode.locator('span').first().waitFor({ timeout: 5000 });
      await page.waitForTimeout(300);

      assert.equal(await page.locator('.flotilla-mermaid').count(), 0);
      assert.deepEqual(
        requests.filter(isRenderMermaidUrl),
        [],
        'unexpected renderMermaid request without Mermaid block',
      );
    } finally {
      await context.close();
    }
  }

  // Part 2: closed non-empty mermaid fence -> fetches renderMermaid and renders SVG.
  {
    const context = await browser.newContext({
      viewport: { width: 1440, height: 900 },
      colorScheme: 'dark',
    });
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(10000);
      const requests = [];
      page.on('request', (req) => requests.push(req.url()));

      await mockChat(
        page,
        'Lazy diagram:\n\n' + fence('mermaid', 'flowchart TD\n  LazyStart --> LazyFinish\n'),
      );
      await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
      const svg = page.locator('.flotilla-mermaid .flotilla-mermaid-body svg').first();
      await svg.waitFor({ state: 'visible', timeout: 10000 });
      const text = await svg.textContent();
      assert.ok(text.includes('LazyStart') && text.includes('LazyFinish'), text);
      assert.ok(
        requests.some(isRenderMermaidUrl),
        `expected renderMermaid fetch, saw: ${requests.join(', ')}`,
      );
    } finally {
      await context.close();
    }
  }
}

/** D1, D3–D5: Exercise the rendered diagram and its toolbar through the browser. */
async function viewport(page, base) {
  const source = 'flowchart TD\n  Alpha --> Beta\n';
  await page
    .context()
    .grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(base).origin });
  await mockChat(page, fence('Mermaid', source, '~~~'));
  await page.goto(base + 'sessions/w1/chat');
  const inline = page.locator('.flotilla-mermaid');
  const svg = inline.locator('.flotilla-mermaid-body svg');
  const button = (scope, name) => scope.getByRole('button', { name, exact: true });
  const reset = button(inline, 'Reset zoom');
  await svg.waitFor();
  const fill = await svg
    .locator('g.node rect')
    .first()
    .evaluate((rect) => getComputedStyle(rect).fill);
  await page.emulateMedia({ colorScheme: 'light' });
  await page.waitForFunction((dark) => {
    const rect = document.querySelector('.flotilla-mermaid g.node rect');
    return rect && getComputedStyle(rect).fill !== dark;
  }, fill);

  assert.equal(await reset.textContent(), '100%');
  const initial = await svg.boundingBox();
  await button(inline, 'Zoom in').click();
  assert.ok(parseInt(await reset.textContent()) > 100);
  assert.ok((await svg.boundingBox()).width > initial.width);
  await reset.click();
  await button(inline, 'Zoom out').click();
  assert.ok(parseInt(await reset.textContent()) < 100);
  await reset.click();
  assert.equal(await reset.textContent(), '100%');

  async function checkSource(scope) {
    await button(scope, /^(Show )?source$/i).click();
    assert.equal(await scope.locator('pre > code').textContent(), source);
    assert.equal(await button(scope, 'Zoom in').isVisible(), false);
    await page.evaluate(() => navigator.clipboard.writeText('sentinel'));
    await button(scope, 'Copy').click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), source);
    await button(scope, /^(Show )?diagram$/i).click();
    await button(scope, 'Zoom in').waitFor();
  }
  await checkSource(inline);
  const expand = button(inline, 'Full screen');
  const modal = page.getByRole('dialog', { name: 'Mermaid diagram' });
  await expand.click();
  await modal.locator('svg g.node').first().waitFor();
  assert.equal(await page.locator('svg').filter({ hasText: 'Alpha' }).count(), 1);
  await button(modal, 'Fit').click();
  await checkSource(modal);
  await page.keyboard.press('Escape');
  await modal.waitFor({ state: 'hidden' });
  await svg.waitFor();
  assert.ok(await expand.evaluate((el) => el === document.activeElement));
  await expand.click();
  await modal.waitFor();
  await page.mouse.click(2, 2);
  await modal.waitFor({ state: 'hidden' });
  await svg.waitFor();
}

/** D4: Strict XSS protection prevents script tags, onerror attributes, and javascript: click execution. */
async function d4StrictXss(page, base) {
  const xssDiagram = [
    'flowchart TD',
    '  A["<img src=x onerror=window.__mermaidXss=1>"] --> B[Safe]',
    '  click A "javascript:window.__mermaidXss=2"',
  ].join('\n');
  await mockChat(page, fence('mermaid', xssDiagram + '\n'));
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });

  const body = page.locator('.flotilla-mermaid .flotilla-mermaid-body').first();
  const svg = body.locator('svg');
  await svg.waitFor({ state: 'visible' });

  const audit = await body.evaluate((el) => ({
    scripts: el.querySelectorAll('script').length,
    onerrorAttrs: el.querySelectorAll('[onerror]').length,
    xss: window.__mermaidXss,
  }));
  assert.equal(audit.scripts, 0, 'SVG must contain zero <script> elements');
  assert.equal(audit.onerrorAttrs, 0, 'SVG must contain zero [onerror] attributes');
  assert.equal(audit.xss, undefined, 'XSS payload executed during render');

  const nodeA = svg.locator('g.node').first();
  await nodeA.waitFor({ state: 'visible' });
  await nodeA.click({ force: true });
  await page.waitForTimeout(250);
  assert.equal(
    await page.evaluate(() => window.__mermaidXss === undefined),
    true,
    'clicking node A must not execute javascript: URI',
  );
}

/** D8: Invalid syntax shows fallback with source & error note, no orphans/pageerrors, and valid sibling renders. */
async function d8InvalidSyntaxFallback(page, base) {
  const invalidSource = 'flowchart TD\n  A --> --> B\n  %%% {{{\n';
  const validSource = 'flowchart TD\n  ValidBelowA --> ValidBelowB\n';
  const pageErrors = [];
  page.on('pageerror', (err) => pageErrors.push(err));

  await mockChat(
    page,
    [fence('mermaid', invalidSource), fence('mermaid', validSource)].join('\n\n'),
  );
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });

  const fallback = page.locator('.flotilla-mermaid-fallback');
  await fallback.waitFor({ state: 'visible', timeout: 10000 });
  assert.equal(await fallback.count(), 1);

  const code = fallback.locator('.flotilla-fenced-code pre > code');
  await code.waitFor({ state: 'visible' });
  assert.equal(await code.textContent(), invalidSource);
  assert.equal(await fallback.getByRole('button', { name: 'Source', exact: true }).count(), 0);
  assert.equal(await fallback.getByRole('button', { name: 'Diagram', exact: true }).count(), 0);

  const errorNote = fallback.locator('.flotilla-mermaid-error[role="note"]');
  await errorNote.waitFor({ state: 'visible' });
  const errorText = (await errorNote.textContent()) ?? '';
  assert.ok(
    errorText.startsWith('Mermaid diagram could not be rendered'),
    `unexpected error note: ${errorText}`,
  );
  assert.equal(/[\r\n]/.test(errorText), false, `error note must be single-line: ${errorText}`);

  // Valid diagram below renders normally.
  const validSvg = page.locator('.flotilla-mermaid .flotilla-mermaid-body svg').first();
  await validSvg.waitFor({ state: 'visible', timeout: 10000 });
  const validText = await validSvg.textContent();
  assert.ok(validText.includes('ValidBelowA') && validText.includes('ValidBelowB'), validText);

  assert.deepEqual(pageErrors, [], `unexpected pageerrors: ${pageErrors.map(String).join('; ')}`);
  assert.equal(
    await page.locator('[role="alert"]').filter({ hasText: 'could not be shown' }).count(),
    0,
    'ErrorBoundary alert must not appear',
  );
  assert.equal(
    await page.getByRole('button', { name: 'Copy details', exact: true }).count(),
    0,
    'ErrorBoundary Copy details button must not appear',
  );

  const orphans = await page.evaluate(() => ({
    mermaid: document.querySelectorAll('body > [id^="flotilla-mermaid-"]').length,
    dmermaid: document.querySelectorAll('body > [id^="dflotilla-mermaid-"]').length,
    errSvg: document.querySelectorAll('body > svg[aria-roledescription="error"]').length,
  }));
  assert.deepEqual(orphans, { mermaid: 0, dmermaid: 0, errSvg: 0 });
}

function parseArgs(argv) {
  const positional = [];
  let reportPath = null;
  let allowFailures = false;
  let only = null;
  for (const arg of argv) {
    if (arg.startsWith('--report=')) reportPath = arg.slice('--report='.length);
    else if (arg === '--allow-failures') allowFailures = true;
    else if (arg.startsWith('--only=')) only = arg.slice('--only='.length);
    else positional.push(arg);
  }
  return { output: positional[0], reportPath, allowFailures, only };
}

const { output, reportPath, allowFailures, only } = parseArgs(process.argv.slice(2));
assert.ok(output, 'Usage: node e2e/mermaid-diagrams.mjs <output-dir> [--report=path]');

const scenarios = [
  ['d1_on_demand_load', d1OnDemandLoad],
  ['viewport', viewport],
  ['d4_strict_xss', d4StrictXss],
  ['d8_invalid_syntax_fallback', d8InvalidSyntaxFallback],
];

const server = await startBrowserPreview();
const results = {};
const failures = [];

try {
  const { base } = server;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [id, run] of scenarios) {
      if (only && id !== only) continue;
      try {
        if (run === d1OnDemandLoad) {
          await run(browser, base);
        } else {
          const context = await browser.newContext({
            viewport: { width: 1440, height: 900 },
            colorScheme: 'dark',
          });
          try {
            const page = await context.newPage();
            page.setDefaultTimeout(8000);
            page.setDefaultNavigationTimeout(15000);
            await run(page, base);
          } finally {
            await context.close();
          }
        }
        results[id] = { ok: true, error: null };
      } catch (error) {
        results[id] = {
          ok: false,
          error: error instanceof Error ? `${error.message}\n${error.stack ?? ''}` : String(error),
        };
        failures.push(new Error(id, { cause: error }));
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}

if (reportPath) {
  writeFileSync(reportPath, JSON.stringify({ scenarios: results }, null, 2), 'utf8');
}

if (failures.length && !allowFailures) {
  throw new AggregateError(failures, 'Mermaid diagram expectations failed');
}
