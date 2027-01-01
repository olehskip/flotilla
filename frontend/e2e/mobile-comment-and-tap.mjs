/* global document, window, getComputedStyle, requestAnimationFrame */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const markdown = 'specs/review.md';
const plain = '/fixture/project/source.txt';
const stamp = '2026-12-20T08:00:00.000Z';
const lines = Array.from({ length: 60 }, (_, index) => `Prefix exact quote ${index + 1} suffix`);
const prose = '# Dock fixture\n\n' + lines.join('\n\n');
const longQuote = Array.from(
  { length: 140 },
  (_, index) => 'Prefix exact quote ' + (index + 1) + ' suffix',
).join(' ');
const longProse = '# Dock fixture\n\n' + longQuote;
const code = lines.join('\n') + '\n';
const button = (page, name) => page.getByRole('button', { name, exact: true });
const bar = (page) => page.locator('.flotilla-review-selection-bar');
const toolbarButton = (page, name) =>
  page.locator('.flotilla-review-toolbar').getByRole('button', { name, exact: true });

async function fixture(page, scenario) {
  const requests = [];
  let starred = [];
  await page.route('**/api/telegram', (route) =>
    route.fulfill({
      json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
    }),
  );
  await page.route('**/api/user-alerts*', (route) =>
    route.fulfill({ json: { items: [], cursor: '1' } }),
  );
  await page.route('**/api/messages*', (route) =>
    route.fulfill({
      json: new URL(route.request().url()).searchParams.has('after')
        ? { items: [], cursor: '1' }
        : [],
    }),
  );
  await page.route('**/api/sessions/w1/artifacts', (route) =>
    route.fulfill({
      json: { specs: [{ path: markdown, mtime: stamp }], docs: [], decision_log: null, starred },
    }),
  );
  await page.route('**/api/sessions/w1/artifact?*', (route) => {
    const query = new URL(route.request().url()).searchParams;
    const path = query.get('abs') ?? query.get('path');
    assert.ok(path === markdown || path === plain, path);
    const content = path === plain ? code : scenario === 'long-selection' ? longProse : prose;
    return route.fulfill({
      json: {
        path,
        mtime: stamp,
        hash: createHash('sha256').update(content).digest('hex'),
        content,
      },
    });
  });
  await page.route('**/api/sessions/w1/artifacts/star', (route) => {
    const request = route.request().postDataJSON();
    requests.push(request);
    starred = request.starred
      ? [{ kind: request.kind, value: request.value, mtime: stamp, missing: false }]
      : [];
    return route.fulfill({ json: { starred } });
  });
  return requests;
}

async function open(page, base, isPlain) {
  const query = new URLSearchParams(isPlain ? { abs: plain } : { path: markdown });
  await page.goto(base + 'sessions/w1/specs?' + query, { waitUntil: 'domcontentloaded' });
  if (isPlain) await page.getByLabel('File contents', { exact: true }).waitFor();
  else await page.getByRole('heading', { name: 'Dock fixture' }).waitFor();
}

function selectVisible(page, side, isPlain) {
  return page.evaluate(
    ({ side, isPlain }) => {
      const viewport = window.visualViewport;
      const top = Math.max(
        viewport.offsetTop,
        document.querySelector('.flotilla-head').getBoundingClientRect().bottom,
      );
      const bottom = viewport.offsetTop + viewport.height;
      const middle = (top + bottom) / 2;
      const target = side === 'upper' ? (top + middle) / 2 : (middle + bottom) / 2;
      const sources = [...document.querySelectorAll('[data-review-source]')];
      const candidates = sources
        .flatMap((source) => {
          const nodes = isPlain
            ? [...source.querySelectorAll('.flotilla-review-line-text')].flatMap((element) => {
                const collected = [];
                const walker = document.createTreeWalker(element, 4);
                for (let n = walker.nextNode(); n; n = walker.nextNode()) {
                  if (n.textContent) collected.push(n);
                }
                return collected;
              })
            : [source.querySelector('p')?.firstChild].filter((node) => Boolean(node?.textContent));
          if (!nodes.length) return [];
          const clip = (source.closest('.flotilla-review-text') ?? source).getBoundingClientRect();
          return nodes.flatMap((node) =>
            [...node.textContent.matchAll(/exact quote \d+/g)].flatMap((match) => {
              const range = document.createRange();
              range.setStart(node, match.index);
              range.setEnd(node, match.index + match[0].length);
              const rect = range.getBoundingClientRect();
              if (
                rect.top < Math.max(top, clip.top) ||
                rect.bottom > Math.min(bottom, clip.bottom) ||
                (side === 'upper' ? rect.bottom >= middle : rect.top <= middle)
              )
                return [];
              return [{ range, distance: Math.abs(rect.top - target) }];
            }),
          );
        })
        .sort((a, b) => a.distance - b.distance);
      if (!candidates.length) return null;
      const range = candidates[0].range;
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      const rect = range.getBoundingClientRect();
      return { quote: range.toString(), top: rect.top, bottom: rect.bottom };
    },
    { side, isPlain },
  );
}

async function dock(page, edge, expected) {
  assert.ok(expected?.quote, `fixture has a visible ${edge} selection`);
  await button(page, 'Comment').waitFor();
  const selection = await page.evaluate(() => {
    const range = window.getSelection().getRangeAt(0);
    const { top, bottom } = range.getBoundingClientRect();
    return { quote: range.toString(), top, bottom };
  });
  assert.equal(selection.quote, expected.quote);
  assert.equal(await bar(page).count(), 1, 'touch selection renders one fixed dock');
  assert.equal(await bar(page).getAttribute('data-dock'), edge);
  assert.match(await bar(page).textContent(), new RegExp(selection.quote));
  const box = await bar(page).boundingBox();
  const viewport = await page.evaluate(() => ({
    left: window.visualViewport.offsetLeft,
    width: window.visualViewport.width,
    bottom: window.visualViewport.offsetTop + window.visualViewport.height,
    header: document.querySelector('.flotilla-head').getBoundingClientRect().bottom,
  }));
  assert.equal(await bar(page).evaluate((element) => getComputedStyle(element).position), 'fixed');
  const middle = (viewport.header + viewport.bottom) / 2;
  assert.ok(
    edge === 'top' ? selection.top > middle : selection.bottom < middle,
    JSON.stringify({ selection, middle }),
  );
  assert.ok(Math.abs(box.x - viewport.left) < 3, JSON.stringify(box));
  assert.ok(Math.abs(box.width - viewport.width) < 3, JSON.stringify(box));
  if (edge === 'top') {
    assert.ok(Math.abs(box.y - viewport.header) < 10, JSON.stringify({ box, viewport }));
    assert.ok(box.y + box.height + 35 < selection.top, JSON.stringify({ box, selection }));
  } else {
    assert.ok(
      Math.abs(box.y + box.height - viewport.bottom) < 10,
      JSON.stringify({ box, viewport }),
    );
    assert.ok(box.y > selection.bottom + 35, JSON.stringify({ box, selection }));
  }
}

async function tapAfterCollapse(page, control) {
  const point = await control.boundingBox();
  assert.ok(point, 'Comment is available at touch start');
  const cdp = await page.context().newCDPSession(page);
  try {
    await page.evaluate(() => {
      window.selectionPresses = 0;
      document.addEventListener(
        'pointerdown',
        (event) => {
          if (event.pointerType === 'touch') window.selectionPresses += 1;
        },
        { capture: true, once: true },
      );
    });
    const touchPoints = [{ x: point.x + point.width / 2, y: point.y + point.height / 2 }];
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints });
    await page.waitForFunction(() => window.selectionPresses === 1);
    await page.evaluate(async () => {
      window.getSelection().removeAllRanges();
      document.dispatchEvent(new Event('selectionchange'));
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } finally {
    await cdp.detach();
  }
}

/** D14. Wait for the rendered dock to follow the resized visual viewport. */
async function resizeWithBottomDock(page, height) {
  await page.setViewportSize({ width: 390, height });
  await page.waitForFunction((height) => {
    const viewport = window.visualViewport;
    const dock = document.querySelector('.flotilla-review-selection-bar');
    return (
      viewport.height === height &&
      dock?.dataset.dock === 'bottom' &&
      Math.abs(dock.getBoundingClientRect().bottom - viewport.offsetTop - viewport.height) < 10
    );
  }, height);
}

async function checkDock(page, base, isPlain) {
  await open(page, base, isPlain);
  if (!isPlain)
    await page
      .getByRole('heading', { name: 'Dock fixture' })
      .evaluate((heading) => heading.scrollIntoView());
  const upper = await selectVisible(page, 'upper', isPlain);
  await dock(page, 'bottom', upper);
  await resizeWithBottomDock(page, 744);
  await dock(page, 'bottom', upper);
  await resizeWithBottomDock(page, 844);
  const lower = await selectVisible(page, 'lower', isPlain);
  await dock(page, 'top', lower);
  await button(page, 'Dismiss selection comment').tap();
  await bar(page).waitFor({ state: 'hidden' });
  assert.equal(await page.evaluate(() => window.getSelection().isCollapsed), true);
  assert.equal(await page.getByRole('textbox', { name: 'Review comment' }).count(), 0);

  const selected = await selectVisible(page, 'lower', isPlain);
  await dock(page, 'top', selected);
  await tapAfterCollapse(page, button(page, 'Comment'));
  const editor = page.getByRole('textbox', { name: 'Review comment' });
  await editor.waitFor();
  assert.equal(await editor.count(), 1, 'a single tap creates one editor');
  await bar(page).waitFor({ state: 'hidden' });
  await editor.fill('A comment from the saved tap selection');
  await button(page, 'Save').tap();
  await page.getByText('A comment from the saved tap selection', { exact: true }).waitFor();
  assert.equal(await page.getByText(selected.quote, { exact: true }).textContent(), selected.quote);
}

async function checkLongSelection(page, base) {
  await open(page, base, false);
  const paragraph = page.locator('[data-review-source] p').filter({ hasText: 'exact quote 140' });
  const spansViewport = await paragraph.evaluate((element) => {
    for (
      let parent = element.parentElement;
      parent && parent !== document.body;
      parent = parent.parentElement
    ) {
      if (parent.scrollHeight > parent.clientHeight + 20) parent.scrollTop = 480;
    }
    const range = document.createRange();
    range.selectNodeContents(element);
    const rect = range.getBoundingClientRect();
    const viewport = window.visualViewport;
    const top = Math.max(
      viewport.offsetTop,
      document.querySelector('.flotilla-head').getBoundingClientRect().bottom,
    );
    const bottom = viewport.offsetTop + viewport.height;
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    return rect.top < top && rect.bottom > bottom;
  });
  assert.equal(spansViewport, true, 'the long selection occupies both dock edges');
  await bar(page).waitFor();
  await button(page, 'Comment').waitFor();
  const bounds = await bar(page).evaluate((element) => element.getBoundingClientRect().toJSON());
  assert.equal(await page.evaluate(() => window.getSelection().toString()), longQuote);
  assert.equal(
    await glyphsVisibleInside(paragraph, bounds),
    false,
    'the dock leaves visible selected text unobstructed',
  );
  await button(page, 'Dismiss selection comment').tap();
  await bar(page).waitFor({ state: 'hidden' });
  assert.equal(await page.evaluate(() => window.getSelection().isCollapsed), true);
  assert.equal(await glyphsVisibleInside(paragraph, bounds), true, 'dismiss restores the reader');
}

function glyphsVisibleInside(paragraph, bounds) {
  return paragraph.evaluate(async (element, dock) => {
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const range = document.createRange();
    range.selectNodeContents(element);
    return [...range.getClientRects()].some((rect) => {
      const left = Math.max(rect.left, dock.left);
      const right = Math.min(rect.right, dock.right);
      const top = Math.max(rect.top, dock.top);
      const bottom = Math.min(rect.bottom, dock.bottom);
      if (right <= left || bottom <= top) return false;
      // Range rectangles include clipped text. Browser hit testing still sees content under the
      // dock but excludes glyph regions outside the reader's actual overflow or clip boundary.
      return [0.25, 0.5, 0.75].some((fraction) =>
        document
          .elementsFromPoint(left + (right - left) * fraction, (top + bottom) / 2)
          .some((hit) => element.contains(hit)),
      );
    });
  }, bounds);
}

async function observeAntTooltips(page) {
  await page.evaluate(() => {
    window.actionTooltips = [];
    const record = (node) => {
      if (!(node instanceof window.Element)) return;
      for (const tooltip of [
        ...(node.matches('.ant-tooltip') ? [node] : []),
        ...node.querySelectorAll('.ant-tooltip'),
      ]) {
        const value = tooltip.textContent;
        if (value) window.actionTooltips.push(value.trim());
      }
    };
    new window.MutationObserver((mutations) => {
      for (const mutation of mutations) {
        mutation.addedNodes.forEach(record);
        if (mutation.target instanceof window.Element) {
          const tooltip = mutation.target.closest('.ant-tooltip');
          if (tooltip) record(tooltip);
        }
      }
    }).observe(document.body, { childList: true, subtree: true, attributes: true });
  });
}

async function checkActions(page, base, requests, touch) {
  await open(page, base, false);
  await observeAntTooltips(page);
  const star = toolbarButton(page, 'Star file');
  const switcher = button(page, 'Go to a session');
  if (touch) await star.tap();
  else {
    await star.hover();
    await page.getByRole('tooltip').filter({ hasText: 'Star file' }).waitFor();
    await star.click();
  }
  await toolbarButton(page, 'Unstar file').waitFor();
  assert.deepEqual(
    requests.map(({ kind, value, starred }) => ({ kind, value, starred })),
    [{ kind: 'path', value: markdown, starred: true }],
  );
  if (touch) {
    await switcher.tap();
    await page.locator('input[aria-label="Search session names and summaries"]').waitFor();
    const seen = await page.evaluate(() => window.actionTooltips);
    assert.deepEqual(
      seen.filter((item) => /star file|session/i.test(item)),
      [],
    );
  }
}

async function checkDesktop(page, base, requests) {
  for (const isPlain of [false, true]) {
    await open(page, base, isPlain);
    const selection = await selectVisible(page, 'upper', isPlain);
    assert.ok(selection?.quote);
    const control = button(page, 'Comment');
    await control.waitFor();
    assert.equal(await bar(page).count(), 0);
    const box = await control.boundingBox();
    assert.ok(
      box.y + box.height <= selection.top && selection.top - box.y < 55,
      JSON.stringify(box),
    );
    await control.click();
    await page.getByRole('textbox', { name: 'Review comment' }).waitFor();
  }
  await checkActions(page, base, requests, false);
  await page.mouse.move(10, 10);
  const unstar = toolbarButton(page, 'Unstar file');
  const tooltip = page.getByRole('tooltip').filter({ hasText: 'Unstar file' });
  await unstar.hover();
  await tooltip.waitFor();
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 });
    await page.waitForFunction(
      () => window.matchMedia('(pointer: coarse) and (hover: none)').matches,
    );
    await tooltip.waitFor({ state: 'hidden' });
    await unstar.waitFor();
  } finally {
    await cdp.detach();
  }
}

const [, scenario] = process.argv.slice(2);
const server = await startBrowserPreview();
try {
  const base = server.base;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const touch = scenario !== 'desktop';
    const page = await browser.newPage({
      viewport: touch ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      hasTouch: touch,
    });
    page.setDefaultTimeout(7500);
    try {
      assert.deepEqual(
        await page.evaluate(() => ({
          touch: window.matchMedia('(pointer: coarse) and (hover: none)').matches,
          fine: window.matchMedia('(pointer: fine) and (hover: hover)').matches,
        })),
        { touch, fine: !touch },
      );
      const requests = await fixture(page, scenario);
      if (scenario === 'desktop') await checkDesktop(page, base, requests);
      else if (scenario === 'long-selection') await checkLongSelection(page, base);
      else if (scenario === 'tap-actions') await checkActions(page, base, requests, true);
      else await checkDock(page, base, scenario === 'text');
    } finally {
      await page.context().unrouteAll({ behavior: 'wait' });
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
