/* global document, window, getComputedStyle, NodeFilter */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { join } from 'node:path';
import { startBrowserPreview } from './browser-preview.mjs';
import { liveStream } from './live-stream.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const path = 'specs/code-review.md';
const bash = "printf '%s\\n' \\\n  'two words'\n";
const json = '{"ok": true}\n\n';
const shellLine = 'echo ' + 'token '.repeat(160).trimEnd() + '\n';
const danger = '<img src=x onerror=alert(1)>\n';
const fence = (language, body) => ['```' + language, body + '```'].join('\n');
const languages = [
  ['bash', 'if true; then echo ok; fi\n'],
  ['sh', 'if true; then echo sh; fi\n'],
  ['shell', '$ echo shell\n'],
  ['console', '$ echo console\n'],
  ['python', 'def example():\n    return True\n'],
  ['ts', 'const n: number = 1\n'],
  ['tsx', 'export const view = <div />\n'],
  ['js', 'const value = 42\n'],
  ['json', json],
  ['yaml', 'enabled: true\n'],
  ['toml', '[package]\nenabled = true\n'],
  ['diff', '-removed\n+added\n'],
  ['sql', 'SELECT 1;\n'],
];

/** Serve a stable stored transcript through the board's normal chat endpoint. */
async function mockChat(page, text) {
  await page.route('**/api/sessions/w1/chat?*', (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    const items = [{ kind: 'assistant', ts: '2026-12-17T10:00:00Z', text }];
    return route.fulfill({ json: { from, items: items.slice(from), cursor: '1' } });
  });
}

function codeContaining(page, text) {
  return page.locator('pre > code').filter({ hasText: text }).first();
}

function controls(code) {
  return code.locator('xpath=ancestor::*[count(.//pre)=1 and .//button][1]');
}

function copyButton(code) {
  return controls(code).getByRole('button', { name: 'Copy', exact: true });
}

function copiedButton(code) {
  return controls(code).getByRole('button', { name: 'Copied', exact: true });
}

/** D5: Check apparent opacity rather than Playwright's layout visibility. */
async function expectOpacity(button, expected) {
  const handle = await button.elementHandle();
  try {
    await button.page().waitForFunction(
      ([element, value]) => {
        let opacity = 1;
        for (let node = element; node; node = node.parentElement) {
          opacity *= Number(getComputedStyle(node).opacity);
        }
        return opacity === value;
      },
      [handle, expected],
      { timeout: 3000 },
    );
  } finally {
    await handle.dispose();
  }
}

function prepareClipboard(context, base, fallback) {
  return Promise.all([
    context.grantPermissions(['clipboard-read', 'clipboard-write'], {
      origin: new URL(base).origin,
    }),
    context.addInitScript((mask) => {
      window.fixtureClipboard = navigator.clipboard;
      window.localStorage.setItem('flotilla.notify', JSON.stringify({ on: false }));
      window.fixtureCopyCalls = 0;
      const exec = document.execCommand.bind(document);
      document.execCommand = (command, ...args) => {
        if (command === 'copy') {
          window.fixtureCopyCalls++;
          if (window.fixtureFailCopy) throw new Error('Unsuccessful browser copy');
        }
        return exec(command, ...args);
      };
      if (mask) Object.defineProperty(navigator, 'clipboard', { value: undefined });
    }, fallback),
  ]);
}

const clipboardText = (page) => page.evaluate(() => window.fixtureClipboard.readText());
const seedClipboard = (page) => page.evaluate(() => window.fixtureClipboard.writeText('sentinel'));

/** D1/D2/D5: Exercise the browser clipboard and the exact code, including empty bodies. */
async function copyAndLayout(page, base, phone, fallback, output) {
  const bodies = [bash, json, '', '\n', '  echo quoted\t\n', '  echo listed\n', shellLine];
  await mockChat(
    page,
    [
      '# Code copy fixture',
      fence('bash', bash),
      fence('json', json),
      fence('', ''),
      fence('', '\n'),
      '> ```bash\n>   echo quoted\t\n> ```',
      '- ```bash\n    echo listed\n  ```',
      fence('bash', shellLine),
    ].join('\n\n'),
  );
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  const code = page
    .locator('.flotilla-md')
    .filter({
      has: page.getByRole('heading', { name: 'Code copy fixture', exact: true }),
    })
    .locator('pre > code');
  await code.nth(6).waitFor();
  assert.equal(await code.count(), bodies.length);
  const twoLine = code.first();
  await twoLine.scrollIntoViewIfNeeded();
  await page.screenshot({
    path: join(output, `code-${phone ? 'phone' : fallback ? 'fallback' : 'desktop'}.png`),
  });

  const bodyTextareas = page.locator('body > textarea');
  const copies = fallback ? bodies.slice(0, 1) : bodies;
  for (const [index, body] of copies.entries()) {
    const block = code.nth(index);
    const button = copyButton(block);
    const keyboard = !phone && (fallback || index === 0);
    await block.locator('..').scrollIntoViewIfNeeded();
    if (phone) {
      await button.waitFor();
      await expectOpacity(button, 1);
    } else if (index === 0) {
      await page.mouse.move(0, 0);
      await expectOpacity(button, 0);
      await button.focus();
      await expectOpacity(button, 1);
    }

    if (index === 0) {
      await page.screenshot({
        path: join(output, `code-${phone ? 'phone' : fallback ? 'fallback' : 'desktop'}-copy.png`),
      });
    }
    await seedClipboard(page);
    const layout = await block.boundingBox();
    const textareasBeforeCopy = await bodyTextareas.count();
    if (phone) {
      await button.tap();
    } else if (keyboard) {
      await button.focus();
      await expectOpacity(button, 1);
      await button.press('Enter');
    } else {
      await block.locator('..').hover();
      await expectOpacity(button, 1);
      await button.click();
    }

    await copiedButton(block).waitFor();
    assert.equal(await clipboardText(page), body, `clipboard body ${index}`);
    const after = await block.boundingBox();
    assert.deepEqual([after.width, after.height], [layout.width, layout.height]);
    assert.equal(await bodyTextareas.count(), textareasBeforeCopy);
    if (keyboard) {
      assert.equal(
        await copiedButton(block).evaluate((element) => element === document.activeElement),
        true,
      );
      if (index === 0) await copyButton(block).waitFor({ timeout: 3000 });
    }
  }

  assert.equal(await page.evaluate(() => window.fixtureCopyCalls), fallback ? copies.length : 0);
  if (fallback && !phone) {
    await page.evaluate(() => {
      window.fixtureFailCopy = true;
    });
    const button = copyButton(twoLine);
    await twoLine.locator('..').hover();
    await button.focus();
    await seedClipboard(page);
    const textareasBeforeCopy = await bodyTextareas.count();
    await button.press('Enter');
    await page.waitForFunction((count) => window.fixtureCopyCalls === count, copies.length + 1);
    assert.equal(await clipboardText(page), 'sentinel');
    assert.equal(await bodyTextareas.count(), textareasBeforeCopy);
    assert.equal(await copiedButton(twoLine).count(), 0);
    assert.equal(await button.evaluate((element) => element === document.activeElement), true);
  }
}

/** D5: Consecutive lines use code spacing, and wide source scrolls inside its own block. */
async function codeLayout(page, base, phone) {
  await mockChat(page, [fence('bash', bash), fence('bash', shellLine)].join('\n\n'));
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  const twoLine = codeContaining(page, 'two words');
  const long = codeContaining(page, 'token token token');
  await long.waitFor();
  await twoLine.scrollIntoViewIfNeeded();
  const spacing = await twoLine.evaluate((element) => {
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    const tops = new Set();
    while (walker.nextNode()) {
      const node = walker.currentNode;
      for (let index = 0; index < node.textContent.length; index++) {
        if (node.textContent[index] === '\n') continue;
        const range = document.createRange();
        range.setStart(node, index);
        range.setEnd(node, index + 1);
        tops.add(range.getBoundingClientRect().top);
      }
    }
    const [first, second] = [...tops].sort((a, b) => a - b);
    return {
      lines: tops.size,
      step: second - first,
      fontSize: parseFloat(getComputedStyle(element).fontSize),
    };
  });
  assert.equal(spacing.lines, 2);
  assert.ok(
    spacing.step >= spacing.fontSize && spacing.step <= spacing.fontSize * 1.65,
    JSON.stringify(spacing),
  );
  assert.deepEqual(
    await page.evaluate(() => [
      document.documentElement.clientWidth,
      document.documentElement.scrollWidth,
    ]),
    phone ? [390, 390] : [1440, 1440],
  );

  const pre = long.locator('..');
  const overflow = await pre.evaluate((element) => {
    element.scrollLeft = element.scrollWidth;
    return {
      viewport: element.clientWidth,
      source: element.scrollWidth,
      offset: element.scrollLeft,
    };
  });
  assert.ok(overflow.source > overflow.viewport && overflow.offset > 0, JSON.stringify(overflow));
  const longCopy = copyButton(long);
  if (!phone) {
    await pre.hover();
  }
  await longCopy.waitFor();

  const position = await longCopy.boundingBox();
  assert.ok(position.x >= 0 && position.x + position.width <= (phone ? 390 : 1440));
  await longCopy.click();
  await copiedButton(long).waitFor();
  assert.equal(await clipboardText(page), shellLine);
}

/** D3/D4: Each requested grammar tokenizes source. Plain and inline code stay inert. */
async function syntaxAndPlain(page, base) {
  await mockChat(
    page,
    [
      '# Code language fixture',
      ...languages.map(([language, body]) => fence(language, body)),
      fence('made-up-grammar', danger),
      fence('', 'plain source\n'),
      'Inline `one line`.',
      '    indented source',
    ].join('\n\n'),
  );
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  const fixture = page.locator('.flotilla-md').filter({
    has: page.getByRole('heading', { name: 'Code language fixture', exact: true }),
  });
  const blocks = fixture.locator('pre > code');
  await blocks.nth(languages.length + 2).waitFor();
  assert.equal(await blocks.count(), languages.length + 3);
  assert.equal(await blocks.nth(languages.length).textContent(), danger);
  assert.equal(await blocks.nth(languages.length).locator('img').count(), 0);
  assert.equal(await blocks.nth(languages.length).locator('span').count(), 0);
  assert.equal(
    await blocks
      .nth(languages.length + 1)
      .locator('span')
      .count(),
    0,
  );
  const inline = fixture.locator('p').filter({ hasText: 'Inline one line.' });
  assert.equal(await inline.locator('code').textContent(), 'one line');
  assert.equal(await inline.getByRole('button', { name: 'Copy', exact: true }).count(), 0);
  assert.equal(await copyButton(blocks.last()).count(), 0);
  for (const [index, [language, body]] of languages.entries()) {
    const code = blocks.nth(index);
    await code.locator('span').first().waitFor({ timeout: 3000 });
    assert.equal(await code.textContent(), body, `${language} source`);
    if (['bash', 'python', 'tsx', 'sql'].includes(language)) {
      assert.equal(
        await code.evaluate((element) =>
          [...element.querySelectorAll('span')].some(
            (token) => getComputedStyle(token).color !== getComputedStyle(element).color,
          ),
        ),
        true,
        `${language} tokens should have distinct foreground colors`,
      );
    }
    if (language === 'tsx') {
      assert.equal(await code.locator('span').getByText('div', { exact: true }).count(), 1);
    }
  }
  const unknown = blocks.nth(languages.length);
  await unknown.locator('..').hover();
  await copyButton(unknown).click();
  assert.equal(await clipboardText(page), danger);
}

/** D6: Drive the board's fixture through its real stream events. */
async function streaming(page, base) {
  await mockChat(page, 'Stored reply before the live stream.');
  const stream = await liveStream(page);
  const [connected] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith('/api/sessions/w1/live')),
    page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' }),
  ]);
  assert.equal(connected.ok(), true, 'fixture opened the live stream');
  await page.getByText('Stored reply before the live stream.', { exact: true }).waitFor();
  const delta = (text) => stream({ type: 'delta', block: 'text', index: 1, text });
  delta(
    '\n\n' +
      fence('bash', 'if true; then echo closed; fi\n') +
      '\n\n- ```sh\n  if true; then echo nested; fi\n  ```\n\n' +
      'Prose after both fences.\n\n~~~~python\ndef partial():',
  );
  const closed = codeContaining(page, 'echo closed');
  const nested = codeContaining(page, 'echo nested');
  const open = codeContaining(page, 'def partial');
  await open.waitFor();
  assert.equal(await open.locator('span').count(), 0);
  const openCopy = copyButton(open);
  if (await openCopy.count()) {
    await open.locator('..').hover();
    await openCopy.click();
    assert.equal(await clipboardText(page), 'def partial():');
  }
  for (const code of [closed, nested]) {
    await code.locator('span').first().waitFor();
    await code.evaluate((element) => {
      window.fixtureCode ??= [];
      const record = { element, mutations: 0 };
      const observer = new window.MutationObserver((events) => {
        record.mutations += events.length;
      });
      observer.observe(element, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
      });
      window.fixtureCode.push(record);
    });
  }
  for (const [text, marker] of [
    ['\n    return 17', 'return 17'],
    ['\n~~~\n', '~~~'],
    ['~~~~ still open\n', 'still open'],
  ]) {
    delta(text);
    await open.filter({ hasText: marker }).waitFor();
    assert.equal(await open.locator('span').count(), 0);
  }
  for (const [index, code] of [closed, nested].entries()) {
    assert.deepEqual(
      await code.evaluate((element, ordinal) => {
        const { element: original, mutations } = window.fixtureCode[ordinal];
        return { sameNode: element === original, mutations };
      }, index),
      { sameNode: true, mutations: 0 },
    );
  }
  const source = await open.textContent();
  delta('~~~~\n');
  await open.locator('span').first().waitFor();
  assert.equal(await open.textContent(), source);

  delta('\n> ```bash\n> echo quoted stream\n> \n>\n');
  const quoted = codeContaining(page, 'echo quoted stream');
  await quoted.waitFor();
  assert.equal(await quoted.locator('span').count(), 0);
  await copyButton(quoted).focus();
  await copyButton(quoted).press('Enter');
  await copiedButton(quoted).waitFor();
  assert.equal(await clipboardText(page), 'echo quoted stream\n\n\n', 'open quoted fence body');
}

/** D7: Specs still reviews exactly the selected characters in the highlighted block. */
async function specsQuote(page, base) {
  const content =
    '# Code review\n\n' +
    fence('js', 'const reviewValue = 7;\n') +
    '\n\n[Reference][target]\n\n[target]: https://example.invalid/evidence';
  const mtime = '2026-12-17T10:00:00Z';
  await page.route('**/api/sessions/w1/artifacts', (route) =>
    route.fulfill({ json: { specs: [{ path, mtime }], docs: [], decision_log: null } }),
  );
  await page.route('**/api/sessions/w1/artifact?*', (route) =>
    route.fulfill({
      json: { path, mtime, content, hash: createHash('sha256').update(content).digest('hex') },
    }),
  );
  await page.goto(base + 'sessions/w1/specs?path=' + encodeURIComponent(path), {
    waitUntil: 'domcontentloaded',
  });
  const block = page.locator('.flotilla-review-block').filter({ has: page.locator('pre > code') });
  const code = block.locator('pre > code');
  await code.waitFor();
  assert.equal(await block.count(), 1);
  assert.equal(
    await page.getByRole('link', { name: 'Reference', exact: true }).getAttribute('href'),
    'https://example.invalid/evidence',
  );
  await code.locator('span').first().waitFor({ timeout: 3000 });
  await code.scrollIntoViewIfNeeded();
  const selected = await code.evaluate((element) => {
    const target = 'reviewValue';
    const offset = element.textContent.indexOf(target);
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    const points = [offset, offset + target.length].map((position) => {
      walker.currentNode = element;
      let consumed = 0;
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (position <= consumed + node.textContent.length) return [node, position - consumed];
        consumed += node.textContent.length;
      }
    });
    const selection = window.getSelection();
    selection.setBaseAndExtent(...points.flat());
    return selection.toString();
  });
  assert.equal(selected, 'reviewValue');
  await page.getByRole('button', { name: 'Comment', exact: true }).click();
  await block.getByRole('textbox', { name: 'Review comment' }).fill('Preserve the code selection');
  await block.getByRole('button', { name: 'Save', exact: true }).click();
  await block.getByText('reviewValue', { exact: true }).waitFor();
  assert.equal(await block.locator('pre > code').count(), 1);
}

/** D7: Session notes use the same code block controls as an assistant reply. */
async function notesCode(page, base) {
  const note = await page.request.post(base + 'api/notes', {
    data: { session: 'w1', text: fence('json', '{"fixtureNote": true}\n') },
  });
  assert.equal(note.ok(), true);
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  const panel = page.getByRole('button', { name: 'Toggle right panel' });
  await panel.waitFor();
  if ((await panel.getAttribute('aria-expanded')) === 'false') await panel.click();
  await page.getByRole('radio', { name: 'Notes' }).locator('..').click();
  const noteCode = codeContaining(page, 'fixtureNote');
  await noteCode.waitFor();
  await noteCode.locator('span').first().waitFor({ timeout: 3000 });
  await noteCode.locator('..').hover();
  await copyButton(noteCode).click();
  assert.equal(await clipboardText(page), '{"fixtureNote": true}\n');
}

const output = process.argv[2];
const server = await startBrowserPreview();
const failures = [];
try {
  const base = server.base;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [name, phone, fallback, verify] of [
      ['desktop clipboard and layout', false, false, copyAndLayout],
      ['phone fallback and layout', true, true, copyAndLayout],
      ['keyboard fallback and failure', false, true, copyAndLayout],
      ['desktop code geometry', false, false, codeLayout],
      ['phone code geometry', true, false, codeLayout],
      ['language tokens and plain source', false, false, syntaxAndPlain],
      ['live streamed code', false, false, streaming],
      ['Specs selection', false, false, specsQuote],
      ['Notes code', false, false, notesCode],
    ]) {
      const context = await browser.newContext({
        viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
        hasTouch: phone,
        colorScheme: 'dark',
      });
      try {
        await prepareClipboard(context, base, fallback);
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.setDefaultNavigationTimeout(15000);
        await verify(page, base, phone, fallback, output);
      } catch (error) {
        failures.push(new Error(name, { cause: error }));
      } finally {
        await context.close();
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
if (failures.length) throw new AggregateError(failures, 'Chat code block expectations failed');
