/* global document, window, NodeFilter */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const root = '/fixture/project';
const local = 'overview.mmd';
const external = '/fixture/shared/map.mermaid';
const markdown = 'docs/embedded.md';
const diagram = 'flowchart TD\r\n  A --> B\r\n  B --> C\r\n';
const documents = new Map([
  [local, diagram],
  [external, 'flowchart TD\n  RemoteStart --> RemoteFinish\n'],
  [markdown, '# Embedded\n\n```mermaid\nflowchart TD\n  EmbeddedStart --> EmbeddedFinish\n```\n'],
]);
const entry = (path) => ({ path, mtime: '2026-12-17T10:00:00.000Z' });
const button = (scope, name) => scope.getByRole('button', { name, exact: true });
const fileContents = (page) => page.getByLabel('File contents', { exact: true });
const inlineDiagram = (page) => page.locator('.flotilla-mermaid');
const inlineSvg = (page) => inlineDiagram(page).locator('.flotilla-mermaid-body svg');
const fileView = (page, name) =>
  page.locator('.flotilla-review-toolbar').getByRole('radio', { name, exact: true });
const sourceLine = (page, number) => page.locator(`.flotilla-review-line[data-line="${number}"]`);
const pathUrl = (base, locator) => base + `sessions/w1/specs?${new URLSearchParams(locator)}`;

async function mockArtifacts(page, base) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  const session = { ...snapshot.sessions.w1, id: 'mermaid-artifact-stable', dir: root };
  const chat = [
    {
      kind: 'assistant',
      ts: entry(local).mtime,
      text: [
        `Review [${root}/${local}](${root}/${local}).`,
        `[Open local range](${root}/${local}#L2-L3)`,
        `[Open external diagram](file://${external})`,
      ].join('\n\n'),
    },
  ];
  const sends = [];
  await page.route('**/api/board', (route) =>
    route.fulfill({
      json: {
        ...snapshot,
        artifact_roots: [root, '/fixture/shared'],
        sessions: { ...snapshot.sessions, w1: session },
      },
    }),
  );
  await page.route('**/api/sessions/w1/artifacts', (route) =>
    route.fulfill({
      json: { specs: [], docs: [entry(markdown), entry(local)], decision_log: null, starred: [] },
    }),
  );
  await page.route('**/api/sessions/w1/artifact?*', (route) => {
    const query = new URL(route.request().url()).searchParams;
    const abs = query.get('abs');
    const path = abs === `${root}/${local}` ? local : (abs ?? query.get('path'));
    const content = documents.get(path);
    if (content === undefined)
      return route.fulfill({ status: 404, json: { detail: 'Missing file' } });
    return route.fulfill({
      json: { ...entry(path), hash: createHash('sha256').update(content).digest('hex'), content },
    });
  });
  await page.route('**/api/sessions/w1/chat?*', (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: {
        items: chat.slice(from),
        from,
        cursor: String(chat.length),
        session_id: session.session_id,
      },
    });
  });
  await page.route('**/api/sessions/w1/send', (route) => {
    sends.push(route.request().postDataJSON());
    return route.fulfill({ json: { state: 'queued', id: 'mermaid-review' } });
  });
  return sends;
}

async function chooseView(page, name) {
  await fileView(page, name).locator('xpath=ancestor::label').click();
}

async function assertDiagram(page, expected) {
  const svg = inlineSvg(page);
  await svg.waitFor();
  assert.ok((await svg.textContent()).includes(expected), expected);
}

async function panFullscreen(page, phone) {
  await button(inlineDiagram(page), 'Full screen').click();
  const modal = page.getByRole('dialog', { name: 'Mermaid diagram' });
  const diagram = modal.locator('svg').filter({ hasText: 'RemoteStart' });
  await diagram.waitFor();
  const zoom = button(modal, 'Reset zoom');
  await zoom.click();
  const beforeZoom = await zoom.textContent();
  await button(modal, 'Zoom in').click();
  assert.notEqual(await zoom.textContent(), beforeZoom);
  const beforePan = await diagram.boundingBox();
  const stage = await modal.locator('.flotilla-mermaid-modal-stage').boundingBox();
  const x = Math.round(stage.x + stage.width * 0.5);
  const y = Math.round(stage.y + stage.height * 0.5);
  if (phone) {
    const client = await page.context().newCDPSession(page);
    await client.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    for (const distance of [12, 30, 65]) {
      await client.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x: x + distance, y: y + distance }],
      });
    }
    await client.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await client.detach();
  } else {
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 65, y + 65, { steps: 4 });
    await page.mouse.up();
  }
  const afterPan = await diagram.boundingBox();
  assert.ok(
    Math.hypot(afterPan.x - beforePan.x, afterPan.y - beforePan.y) > 5,
    JSON.stringify({ beforePan, afterPan }),
  );
  const beforeGesture = parseInt(await zoom.textContent());
  if (phone) {
    const client = await page.context().newCDPSession(page);
    for (const distance of [25, 35, 45, 55]) {
      await client.send('Input.dispatchTouchEvent', {
        type: distance === 25 ? 'touchStart' : 'touchMove',
        touchPoints: [
          { x: x - distance, y },
          { x: x + distance, y },
        ],
      });
    }
    await client.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await client.detach();
  } else {
    await page.mouse.move(x, y);
    await page.mouse.wheel(0, -120);
  }
  await page.waitForFunction(
    ([readout, before]) => parseInt(readout.textContent) > before,
    [await zoom.elementHandle(), beforeGesture],
  );
  await button(modal, 'Close').click();
  await modal.waitFor({ state: 'hidden' });
  await assertDiagram(page, 'RemoteStart');
}

async function checkLinks(page, base, phone) {
  await mockArtifacts(page, base);
  await page.goto(base + 'sessions/w1/chat');
  await page.getByRole('link', { name: `${root}/${local}`, exact: true }).click();
  await page.waitForURL(
    (url) => url.pathname.endsWith('/specs') && url.searchParams.get('path') === local,
  );
  await assertDiagram(page, 'A');
  await page.goBack();
  await page.getByRole('link', { name: 'Open local range', exact: true }).click();
  await assertDiagram(page, 'B');
  const canonical = new URL(page.url());
  assert.equal(canonical.searchParams.get('path'), local);
  assert.equal(canonical.searchParams.get('line'), '2');
  assert.equal(canonical.searchParams.get('end'), '3');
  await chooseView(page, 'Source');
  await fileContents(page).waitFor();
  assert.equal(page.url(), canonical.href);
  assert.deepEqual(
    await page
      .locator('.flotilla-review-line[data-line-highlighted]')
      .evaluateAll((rows) => rows.map((row) => row.getAttribute('data-line'))),
    ['2', '3'],
  );
  await page.goBack();
  await page.getByRole('link', { name: 'Open external diagram', exact: true }).click();
  await page.waitForURL(
    (url) => url.pathname.endsWith('/specs') && url.searchParams.get('abs') === external,
  );
  await assertDiagram(page, 'RemoteFinish');
  await panFullscreen(page, phone);
}

async function checkLegacyDraft(page, base) {
  const sends = await mockArtifacts(page, base);
  const preference = 'flotilla.review-drafts:mermaid-artifact-stable';
  const absolute = `${root}/${local}`;
  const comment = 'Keep my old diagram review draft';
  const source = '  A --> B';
  const hash = createHash('sha256').update(diagram).digest('hex');
  await page.addInitScript(
    ({ key, path, text, source, hash }) =>
      window.localStorage.setItem(
        key,
        JSON.stringify({
          [path]: [
            {
              id: 'legacy',
              revision: 'original',
              text,
              anchor: {
                index: 1,
                source,
                heading: 'Line 2',
                startLine: 2,
                endLine: 2,
                excerpt: source.trim(),
                quote: source.trim(),
                hash,
              },
            },
          ],
        }),
      ),
    { key: preference, path: absolute, text: comment, source, hash },
  );

  await page.goto(pathUrl(base, { path: local }));
  await assertDiagram(page, 'C');
  await chooseView(page, 'Source');
  await sourceLine(page, 2).waitFor();
  const draft = page.getByText(comment, { exact: true });
  await draft.waitFor();
  assert.equal(await draft.count(), 1);
  await page.getByText('Line 2', { exact: true }).waitFor();
  await button(page, 'Send This').click();
  await draft.waitFor({ state: 'hidden' });
  assert.equal(sends.length, 1);
  assert.ok(sends[0].text.includes(local));
  assert.match(sends[0].text, /^### Line 2$/m);
  assert.ok(sends[0].text.endsWith(comment));
  const remaining = await page.evaluate(
    (key) => JSON.parse(window.localStorage.getItem(key)),
    preference,
  );
  assert.equal(remaining?.[absolute], undefined);
  assert.equal(remaining?.[local], undefined);
}

async function checkSourceReview(page, base) {
  const sends = await mockArtifacts(page, base);
  await page.goto(pathUrl(base, { path: markdown }));
  await assertDiagram(page, 'EmbeddedFinish');
  await inlineDiagram(page)
    .locator('xpath=ancestor::*[contains(@class,"flotilla-review-block")][1]')
    .getByRole('button', { name: 'Add comment', exact: true })
    .waitFor({ state: 'attached' });
  await chooseView(page, 'Source');
  await sourceLine(page, 3).filter({ hasText: '```mermaid' }).waitFor();
  await chooseView(page, 'Rendered');
  await assertDiagram(page, 'EmbeddedFinish');

  const picker = page.getByRole('combobox', { name: 'Artifact file', exact: true });
  await picker.press('ArrowDown');
  await page
    .locator('.ant-select-dropdown:visible')
    .getByText(/^overview\.mmd(?:\s*·.*)?$/)
    .last()
    .click();
  await page.waitForURL((url) => url.searchParams.get('path') === local);
  await assertDiagram(page, 'C');
  assert.equal(await fileView(page, 'Rendered').isChecked(), true);
  await chooseView(page, 'Source');
  const source = fileContents(page);
  await source.waitFor();
  assert.ok((await source.textContent()).includes('flowchart TD'));
  assert.ok(!(await source.textContent()).includes('```'));
  assert.deepEqual(
    await page
      .locator('.flotilla-review-line')
      .evaluateAll((rows) => rows.map((row) => row.getAttribute('data-line'))),
    ['1', '2', '3'],
  );
  assert.equal(
    await sourceLine(page, 2).evaluate((row) => {
      const phrase = 'A --> B';
      const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
      let node = walker.nextNode();
      while (node && !node.data.includes(phrase)) node = walker.nextNode();
      const range = document.createRange();
      const start = node.data.indexOf(phrase);
      range.setStart(node, start);
      range.setEnd(node, start + phrase.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      return selection.toString();
    }),
    'A --> B',
  );
  await button(page, 'Comment').click();
  const comment = 'Verify transition from A to B';
  await page.getByRole('textbox', { name: 'Review comment' }).fill(comment);
  await button(page, 'Save').click();
  await page.getByText('Line 2', { exact: true }).waitFor();
  await chooseView(page, 'Rendered');
  await assertDiagram(page, 'C');
  await page.reload();
  await assertDiagram(page, 'C');
  await chooseView(page, 'Source');
  await page.getByText(comment, { exact: true }).waitFor();
  await page.getByText('Line 2', { exact: true }).waitFor();
  await button(page, 'Comment on file').waitFor();
  await button(page, 'Send This').click();
  await page.getByText(comment, { exact: true }).waitFor({ state: 'hidden' });
  assert.equal(sends.length, 1);
  assert.ok(sends[0].text.includes(local));
  assert.match(sends[0].text, /^### Line 2$/m);
  assert.match(sends[0].text, /A --> B/);

  await page.getByRole('textbox', { name: 'Absolute file path', exact: true }).fill(external);
  await button(page, 'Open').click();
  await page.waitForURL((url) => url.searchParams.get('abs') === external);
  await assertDiagram(page, 'RemoteStart');
  assert.equal(await fileView(page, 'Rendered').isChecked(), true);
}

const server = await startBrowserPreview();
const failures = [];
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [scenario, phone] of [
      [checkSourceReview, false],
      [checkLegacyDraft, false],
      [checkLinks, false],
      [checkLinks, true],
    ]) {
      const viewport = phone ? { width: 390, height: 844 } : { width: 1440, height: 900 };
      const page = await browser.newPage({ viewport, hasTouch: phone });
      await page.addInitScript(() =>
        window.localStorage.setItem('flotilla.notify', JSON.stringify({ on: false })),
      );
      page.setDefaultTimeout(7_500);
      try {
        await scenario(page, server.base, phone);
      } catch (error) {
        failures.push(
          new Error(`${scenario.name} (${phone ? 'phone' : 'desktop'})`, { cause: error }),
        );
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
if (failures.length)
  throw new AggregateError(failures, 'Standalone Mermaid artifact browser checks');
