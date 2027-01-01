/* global document, window, NodeFilter, getComputedStyle, requestAnimationFrame */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const session = 'w1';
const chatPath = `sessions/${session}/chat`;
const specsPath = `sessions/${session}/specs`;
const apiBase = `/api/sessions/${session}`;
const newest = 'specs/review note.md';
const earlier = 'specs/previous.md';
const first = 'Review the paragraph';
const second = 'Review the heading';
const third = 'Review the older file';
const paused = 'Refused until the session is ready';

const paragraph = `Read the [source][proof] before editing. ${'word'.repeat(90)}`;
const scrollingParagraphs = Array.from(
  { length: 60 },
  (_, index) => `Scroll paragraph ${index}`,
).join('\n\n');
const documentText = [
  '# Main plan',
  paragraph,
  '',
  '- List item',
  '',
  '- Another list item',
  '',
  '| First column | Second column |',
  '| --- | --- |',
  `| ${'wide'.repeat(60)} | ${'table'.repeat(60)} |`,
  '',
  '```txt',
  'Keep this line.',
  '',
  '*[literal]* ' + 'unbroken'.repeat(110),
  '```',
  '',
  '[proof]: https://example.invalid/reference',
].join('\n');

/** Serve deterministic versions of these artifacts at the public API boundary. */
async function mockArtifacts(page, base, content = documentText) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  assert.ok(snapshot.sessions[session], 'The test needs a session in the board fixture');
  const row = { id: 'review-session-stable', dir: '/fixture/project' };
  await page.route('**/api/board', (route) =>
    route.fulfill({
      json: {
        ...snapshot,
        sessions: {
          ...snapshot.sessions,
          [session]: { ...snapshot.sessions[session], ...row },
        },
      },
    }),
  );
  const documents = new Map([
    [newest, content],
    [earlier, '# Earlier plan\n\nEarlier text.'],
    ['decision_log.md', '# Decision log'],
    ['README.md', '# Other documentation'],
  ]);
  let unreadable = false;
  const sends = [];
  let reply = { status: 409, json: { detail: paused } };
  const entry = (path, day = '08') => ({ path, mtime: `2026-12-${day}T08:40:00.000Z` });

  await page.route(`**${apiBase}/artifacts`, (route) =>
    route.fulfill({
      json: {
        specs: [entry(newest), entry(earlier, '07')].filter(({ path }) => documents.has(path)),
        decision_log: entry('decision_log.md'),
        docs: [entry('README.md')],
      },
    }),
  );
  await page.route(`**${apiBase}/artifact?*`, async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const abs = params.get('abs');
    const prefix = row.dir.replace(/\/$/, '') + '/';
    if (abs !== null && !abs.startsWith(prefix)) {
      await route.fulfill({ status: 403, json: { detail: 'Outside the session folder' } });
      return;
    }
    const path = params.get('path') ?? abs?.slice(prefix.length);
    const content = documents.get(path);
    if (unreadable || content === undefined) {
      await route.fulfill({ status: 404, json: { detail: 'Review document could not be read' } });
      return;
    }
    await route.fulfill({
      json: {
        ...entry(path),
        hash: createHash('sha256').update(content).digest('hex'),
        content,
      },
    });
  });
  await page.route(`**${apiBase}/send`, (route) => {
    sends.push(route.request().postDataJSON());
    return route.fulfill(reply);
  });
  const absolute = (path) =>
    'file://' +
    (row.dir.replace(/\/$/, '') + '/' + path).split('/').map(encodeURIComponent).join('/');
  const chat = [
    {
      kind: 'assistant',
      ts: '2026-12-17T10:00:00.000Z',
      text: [
        `[Open local review](${absolute(newest)})`,
        '[Outside review](file:///outside/review.md)',
        '[Normal link](https://example.invalid/chat)',
      ].join('\n\n'),
    },
  ];
  await page.route(`**${apiBase}/chat?*`, (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: {
        items: chat.slice(from),
        from,
        cursor: String(chat.length),
        session_id: snapshot.sessions[session].session_id,
      },
    });
  });
  return {
    ident: row.id,
    replaceSession: (id) => {
      row.id = id;
    },
    sends,
    edit: (path, content) => documents.set(path, content),
    remove: (path) => documents.delete(path),
    readable: (allow) => {
      unreadable = !allow;
    },
    respond: (status, json) => {
      reply = { status, json };
    },
  };
}

/** Choose a document through the picker, regardless of its visual placement. */
async function chooseFile(page, path) {
  const control = page.getByRole('combobox', { name: /spec|artifact|file|document/i });
  if (await control.count()) await control.first().click();
  else if (await page.getByRole('combobox').count())
    await page.getByRole('combobox').first().click();
  const escapedPath = path.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const label = new RegExp(`^${escapedPath}(?:\\s*·\\s*.+)?$`);
  const options = page.locator('.ant-select-dropdown:visible, [role="listbox"]:visible');
  await options.getByText(label).last().click();
  await page.waitForURL((url) => url.searchParams.get('path') === path);
}

async function goSpecs(page, base, phone) {
  await page.goto(base + chatPath, { waitUntil: 'domcontentloaded' });
  if (phone) {
    await page.getByRole('button', { name: `Actions of ${session}`, exact: true }).click();
    const sections = page.getByRole('navigation', { name: `Sections of ${session}`, exact: true });
    await sections.getByText('Specs', { exact: true }).click();
  } else {
    await page.getByRole('tab', { name: /^Specs/ }).click();
  }
  await page.waitForURL((url) => url.pathname === '/' + specsPath);
  await page.getByRole('heading', { name: 'Main plan', exact: true }).waitFor();
}

function addButtons(page) {
  return page.getByRole('button', { name: 'Add comment', exact: true });
}

function blockAt(page, index) {
  return page.locator('.flotilla-review-block').nth(index);
}

function isTouch(page) {
  return page.evaluate(() => window.matchMedia('(pointer: coarse)').matches);
}

async function openBlockEditor(page, index) {
  const block = blockAt(page, index);
  const button = block.getByRole('button', { name: 'Add comment', exact: true });
  if (await isTouch(page)) {
    await block.tap({ position: { x: 2, y: 2 } });
    await button.tap();
  } else {
    await button.focus();
    await button.press('Enter');
  }
  await page.getByRole('textbox', { name: 'Review comment' }).waitFor();
}

async function addDraft(page, block, text) {
  await openBlockEditor(page, block);
  const input = page.getByRole('textbox', { name: 'Review comment' });
  await input.fill(text);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.getByText(text, { exact: true }).waitFor();
}

async function verifyBlocks(page) {
  await page.getByRole('cell', { name: /widewide/ }).waitFor();
  await page.getByText(/Keep this line/).waitFor();
  assert.equal(await addButtons(page).count(), 6);
  assert.equal(
    await page.getByRole('link', { name: 'source' }).getAttribute('href'),
    'https://example.invalid/reference',
  );
}

/** D7: Test responsive navigation, persistence, anchor rebasing and review queue receipts. */
async function phoneReview(page, base) {
  const state = await mockArtifacts(page, base);
  await goSpecs(page, base, true);
  await verifyBlocks(page);
  assert.deepEqual(
    await page.evaluate(() => [
      document.documentElement.clientWidth,
      document.documentElement.scrollWidth,
    ]),
    [390, 390],
  );
  await openBlockEditor(page, 1);
  const input = page.getByRole('textbox', { name: 'Review comment', exact: true });
  await input.fill('   ');
  assert.equal(await page.getByRole('button', { name: 'Save', exact: true }).isDisabled(), true);
  await input.fill('Cancel this comment');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  assert.equal(await page.getByText('Cancel this comment', { exact: true }).count(), 0);

  await addDraft(page, 1, first);
  await addDraft(page, 0, second);
  await page.getByRole('button', { name: 'Hide Comments', exact: true }).click();
  await page.getByText(first, { exact: true }).waitFor({ state: 'hidden' });
  await page.getByRole('button', { name: 'Show Comments', exact: true }).click();
  await page.getByText(first, { exact: true }).waitFor();
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.getByText(first, { exact: true }).waitFor();
  await page.getByText(second, { exact: true }).waitFor();

  await chooseFile(page, earlier);
  await page.getByRole('heading', { name: 'Earlier plan', exact: true }).waitFor();
  assert.equal(await page.getByText(first, { exact: true }).count(), 0);
  await addDraft(page, 1, third);
  await page.goBack();
  await page.waitForURL((url) => url.searchParams.get('path') === newest);
  await page.getByText(first, { exact: true }).waitFor();
  await page.goForward();
  await page.getByText(third, { exact: true }).waitFor();
  await chooseFile(page, newest);

  const refresh = page
    .getByRole('button', { name: /refresh/i })
    .filter({ visible: true })
    .last();
  state.edit(newest, documentText.replace(paragraph, `Inserted before review.\n\n${paragraph}`));
  await refresh.click();
  await page.getByText('Inserted before review.', { exact: true }).waitFor();
  await page.getByText('Updated on disk', { exact: false }).waitFor();
  await page.getByText(first, { exact: true }).waitFor();
  assert.equal(await page.getByText('Unplaced comments', { exact: false }).count(), 0);

  state.edit(newest, documentText.replace(paragraph, 'Edited beyond recognition.'));
  await page.getByText('Edited beyond recognition.', { exact: true }).waitFor();
  await page.getByText('Unplaced comments', { exact: false }).waitFor();
  await page.getByText(first, { exact: true }).waitFor();
  state.readable(false);
  await refresh.click();
  await page.getByText('Edited beyond recognition.', { exact: true }).waitFor();
  await page.getByText(first, { exact: true }).waitFor();
  state.readable(true);
  await refresh.click();

  const send = page.getByRole('button', { name: `Send 2 comments to ${session}`, exact: true });
  const readySend = send.and(
    page.locator(
      'button:not(.ant-btn-loading):not([aria-busy="true"]):not(:disabled):not([aria-disabled="true"])',
    ),
  );
  async function sendAndWait(status) {
    const [response] = await Promise.all([
      page.waitForResponse(
        (result) =>
          result.url().endsWith(`${apiBase}/send`) && result.request().method() === 'POST',
      ),
      readySend.click(),
    ]);
    assert.equal(response.status(), status);
  }

  await sendAndWait(409);
  await page.getByText(paused, { exact: false }).first().waitFor();
  await page.getByText(first, { exact: true }).waitFor();
  assert.equal(state.sends.length, 1);
  const payload = state.sends[0];
  assert.equal(payload.preserve_draft, true);
  assert.equal(payload.expected_session_id, state.ident);
  assert.match(payload.text, /Review comments for/);
  assert.ok(payload.text.includes(newest), payload.text);
  assert.ok(payload.text.includes('Main plan'), payload.text);
  const literalExcerpts = payload.text.replaceAll('\\[', '[').replaceAll('\\]', ']');
  assert.match(literalExcerpts, /^> .*Read the \[source\]\[proof\] before editing\./m);
  assert.ok(payload.text.indexOf(second) < payload.text.indexOf(first), payload.text);

  state.respond(200, { state: 'queued' });
  await sendAndWait(200);
  await page
    .getByText('The board did not confirm the review message was queued.', { exact: false })
    .first()
    .waitFor();
  await readySend.waitFor();
  await page.getByText(first, { exact: true }).waitFor();
  await page.getByText(second, { exact: true }).waitFor();
  assert.equal(state.sends.length, 2);
  assert.deepEqual(state.sends[1], payload);
  state.respond(200, { id: 'test-review-send', state: 'queued' });
  await sendAndWait(200);
  await page.getByText(first, { exact: true }).waitFor({ state: 'hidden' });
  await page.getByText(second, { exact: true }).waitFor({ state: 'hidden' });
  assert.equal(state.sends.length, 3);
  await chooseFile(page, earlier);
  await page.getByText(third, { exact: true }).waitFor();
  await openBlockEditor(page, 0);
  const unsaved = page.getByRole('textbox', { name: 'Review comment', exact: true });
  const unsavedText = 'Unsubmitted comment independent of the saved review';
  await unsaved.fill(unsavedText);
  await page.getByRole('button', { name: 'Clear', exact: true }).click();
  const confirmClear = page.getByRole('dialog').getByRole('button', { name: 'Clear', exact: true });
  if (await confirmClear.isVisible()) await confirmClear.click();
  await page.getByText(third, { exact: true }).waitFor({ state: 'hidden' });
  assert.equal(await unsaved.inputValue(), unsavedText);
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await unsaved.waitFor({ state: 'hidden' });
  await goLocalReview(page, base);
}

/** Resolve an encoded Markdown link from the current session's chat. */
async function goLocalReview(page, base) {
  await page.goto(base + chatPath, { waitUntil: 'domcontentloaded' });
  const direct = page.getByRole('link', { name: 'Open local review', exact: true });
  await direct.waitFor();
  assert.equal(
    await page.getByRole('link', { name: 'Normal link', exact: true }).getAttribute('href'),
    'https://example.invalid/chat',
  );
  const outside = page.getByText('Outside review', { exact: true });
  if (await outside.count()) assert.ok(!(await outside.getAttribute('href'))?.startsWith('file:'));
  if (await isTouch(page)) await direct.tap();
  else await direct.click();
  await page.waitForURL(
    (url) => url.pathname === '/' + specsPath && url.searchParams.get('path') === newest,
  );
  await page.getByRole('heading', { name: 'Main plan', exact: true }).waitFor();
}

/** D7: Reusing a name in an open editor leaves saved and unsaved review text with its owner. */
async function verifyReplacement(page, state) {
  const initialUrl = page.url();
  const oldText = 'Unsubmitted text for the original session';
  const replacementText = 'Saved for the replacement session';
  const replacementId = 'review-session-replacement';

  async function switchIdentity(id, content) {
    const updated = page.waitForResponse(async (response) => {
      if (new URL(response.url()).pathname !== '/api/board' || !response.ok()) return false;
      const board = await response.json();
      return board.sessions[session]?.id === id;
    });
    state.edit(newest, content);
    state.replaceSession(id);
    await updated;
    assert.equal(page.url(), initialUrl);
  }

  await openBlockEditor(page, 1);
  const editor = page.getByRole('textbox', { name: 'Review comment', exact: true });
  await editor.fill(oldText);
  assert.equal(await editor.inputValue(), oldText);

  await switchIdentity(replacementId, documentText.replace('# Main plan', '# Replacement plan'));
  await page.getByRole('button', { name: 'Save', exact: true }).waitFor({ state: 'hidden' });
  await page.getByRole('heading', { name: 'Replacement plan', exact: true }).waitFor();
  await page.getByText(second, { exact: true }).waitFor({ state: 'hidden' });

  await addDraft(page, 0, replacementText);
  await switchIdentity(state.ident, documentText);
  await page.getByRole('heading', { name: 'Main plan', exact: true }).waitFor();
  await page.getByText(second, { exact: true }).waitFor();
  await page.getByText(replacementText, { exact: true }).waitFor({ state: 'hidden' });
}

/** D7: Reload an explicit missing path and keep its saved comments usable. */
async function verifyMissingArtifact(page, state) {
  const removeDraft = 'Delete this review for a missing artifact';
  const revised = 'Continue reviewing the missing artifact';
  await addDraft(page, 1, removeDraft);
  const initialUrl = page.url();
  assert.equal(new URL(initialUrl).searchParams.get('path'), newest);
  state.remove(newest);
  await page.reload({ waitUntil: 'domcontentloaded' });

  assert.equal(page.url(), initialUrl);
  await page.getByText('Review document could not be read', { exact: false }).first().waitFor();
  await page.getByRole('button', { name: 'Retry', exact: true }).waitFor();
  await page.getByText('Unplaced comments', { exact: false }).waitFor();
  await page.getByText(second, { exact: true }).waitFor();
  await page.getByText(removeDraft, { exact: true }).waitFor();

  await page.getByRole('button', { name: 'Edit', exact: true }).first().click();
  await page.getByRole('textbox', { name: 'Review comment', exact: true }).fill(revised);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.getByText(revised, { exact: true }).waitFor();
  await page.getByText(second, { exact: true }).waitFor({ state: 'hidden' });

  await page.getByRole('button', { name: 'Delete', exact: true }).last().click();
  await page.getByText(removeDraft, { exact: true }).waitFor({ state: 'hidden' });
  await page.getByText(revised, { exact: true }).waitFor();
  state.respond(200, { id: 'test-missing-artifact-send', state: 'queued' });
  const count = state.sends.length;
  const [response] = await Promise.all([
    page.waitForResponse(
      (result) => result.url().endsWith(`${apiBase}/send`) && result.request().method() === 'POST',
    ),
    page.getByRole('button', { name: 'Send This', exact: true }).click(),
  ]);
  assert.equal(response.status(), 200);
  assert.equal(state.sends.length, count + 1);
  const payload = state.sends.at(-1);
  assert.equal(payload.expected_session_id, state.ident);
  assert.equal(payload.preserve_draft, true);
  assert.ok(payload.text.includes(newest), payload.text);
  assert.match(payload.text, /^> .*Main plan/m);
  assert.ok(payload.text.includes(revised), payload.text);
  assert.ok(!payload.text.includes(removeDraft), payload.text);
  await page.getByText(revised, { exact: true }).waitFor({ state: 'hidden' });
}

/** D7: Test desktop deep linking, per-draft editing and single review sends. */
async function desktopReview(page, base) {
  const state = await mockArtifacts(page, base);
  await goSpecs(page, base, false);
  await verifyBlocks(page);
  await addDraft(page, 1, first);
  await addDraft(page, 0, second);
  const edit = page.getByRole('button', { name: 'Edit', exact: true }).filter({ visible: true });
  await edit.last().click();
  await page
    .getByRole('textbox', { name: 'Review comment', exact: true })
    .fill('Edited first review');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.getByText('Edited first review', { exact: true }).waitFor();
  state.respond(200, { id: 'test-single-send', state: 'queued' });
  await page.getByRole('button', { name: 'Send This', exact: true }).last().click();
  await page.getByText('Edited first review', { exact: true }).waitFor({ state: 'hidden' });
  await page.getByText(second, { exact: true }).waitFor();
  assert.equal(state.sends.length, 1);
  assert.ok(state.sends[0].text.includes('Edited first review'));
  assert.ok(!state.sends[0].text.includes(second));

  await goLocalReview(page, base);
  await page.getByText(second, { exact: true }).waitFor();
  assert.equal(await page.getByText(first, { exact: true }).count(), 0);
  await verifyReplacement(page, state);
  await verifyMissingArtifact(page, state);
}

function visibleIcons(page, expected) {
  return page.waitForFunction(
    (indices) => {
      const blocks = [...document.querySelectorAll('.flotilla-review-block')];
      const shown = blocks.flatMap((block, index) => {
        let control = block.querySelector('button[aria-label="Add comment"]');
        if (!control || !control.getClientRects().length) return [];
        for (; control !== block; control = control.parentElement) {
          const style = getComputedStyle(control);
          if (style.visibility === 'hidden' || Number(style.opacity) < 0.99) return [];
        }
        return [index];
      });
      return JSON.stringify(shown) === JSON.stringify(indices);
    },
    expected,
    { timeout: 2_500 },
  );
}

function blockLayout(page) {
  return page.locator('.flotilla-review-block').evaluateAll((blocks) =>
    blocks.map((block) => {
      const { height, top } = block.getBoundingClientRect();
      return [height, top - blocks[0].getBoundingClientRect().top];
    }),
  );
}

async function assertParagraphIconDoesNotCoverSource(page) {
  const block = blockAt(page, 1);
  const [icon, source] = await Promise.all([
    block.getByRole('button', { name: 'Add comment', exact: true }).boundingBox(),
    block.locator('p').boundingBox(),
  ]);
  assert.ok(icon && source, 'Expected source and active comment icon bounds');
  assert.ok(
    icon.x + icon.width <= source.x ||
      source.x + source.width <= icon.x ||
      icon.y + icon.height <= source.y ||
      source.y + source.height <= icon.y,
    `The comment icon overlaps Markdown source: ${JSON.stringify({ icon, source })}`,
  );
}

/** D1–D3: Source is continuous, and only the active block's icon is shown. */
async function readingControls(page, base, phone) {
  const state = await mockArtifacts(page, base);
  await goSpecs(page, base, phone);
  await verifyBlocks(page);
  const dimensions = await page.locator('.flotilla-review-block').evaluateAll((blocks) =>
    blocks.map((block) => {
      const style = getComputedStyle(block);
      const button = block.querySelector('button[aria-label="Add comment"]');
      return [style.borderBottomWidth, style.paddingTop, style.paddingBottom, button?.textContent];
    }),
  );
  assert.deepEqual(dimensions, Array(6).fill(['0px', '0px', '0px', '']));
  for (const selector of [
    '.flotilla-review-block pre',
    '.flotilla-review-block .flotilla-md-table',
  ]) {
    assert.equal(
      await page.locator(selector).evaluate((element) => element.scrollWidth > element.clientWidth),
      true,
      selector,
    );
  }
  const layout = await blockLayout(page);
  await visibleIcons(page, []);
  const heading = page.getByRole('heading', { name: 'Main plan', exact: true });
  if (phone) {
    await heading.tap();
    await visibleIcons(page, [0]);
    await blockAt(page, 1).tap({ position: { x: 2, y: 2 } });
    await visibleIcons(page, [1]);
    await assertParagraphIconDoesNotCoverSource(page);
    assert.deepEqual(await blockLayout(page), layout);
    const specsUrl = page.url();
    await page
      .getByRole('region', { name: 'Review artifacts' })
      .getByRole('button', { name: 'Refresh', exact: true })
      .tap();
    await visibleIcons(page, []);
    assert.equal(page.url(), specsUrl);
    assert.deepEqual(
      await page.evaluate(() => [
        document.documentElement.clientWidth,
        document.documentElement.scrollWidth,
      ]),
      [390, 390],
    );
    await page
      .context()
      .route('https://example.invalid/reference', (route) =>
        route.fulfill({ contentType: 'text/plain', body: 'Reference link test' }),
      );
    const [popup] = await Promise.all([
      page.waitForEvent('popup'),
      page.getByRole('link', { name: 'source', exact: true }).tap(),
    ]);
    await popup.waitForURL('https://example.invalid/reference');
    await popup.close();
    await openBlockEditor(page, 0);
  } else {
    await heading.hover();
    await visibleIcons(page, [0]);
    assert.deepEqual(await blockLayout(page), layout);
    await page.mouse.move(0, 0);
    await visibleIcons(page, []);
    await addButtons(page).nth(1).focus();
    await visibleIcons(page, [1]);
    await assertParagraphIconDoesNotCoverSource(page);
    assert.deepEqual(await blockLayout(page), layout);
    await addButtons(page).nth(1).press('Enter');
  }
  await blockAt(page, phone ? 0 : 1)
    .getByRole('textbox', { name: 'Review comment' })
    .waitFor();
  if (phone) {
    state.edit(earlier, `# Earlier plan\n\n${scrollingParagraphs}`);
    await chooseFile(page, earlier);
    await assertSwipeDoesNotActivateBlock(page);
  }
}

/** D3: A real touch move scrolls the source without activating its comment icon. */
async function assertSwipeDoesNotActivateBlock(page) {
  const source = page.getByText('Scroll paragraph 2', { exact: true });
  await source.scrollIntoViewIfNeeded();
  await visibleIcons(page, []);
  const bounds = await source.boundingBox();
  assert.ok(bounds);
  const x = bounds.x + 40;
  const y = bounds.y + bounds.height / 2;
  const client = await page.context().newCDPSession(page);
  try {
    await client.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    for (let step = 1; step <= 8; step++) {
      await client.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x, y: y - 8 * step }],
      });
    }
    await client.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } finally {
    await client.detach();
  }
  await page.waitForFunction((initialTop) => {
    const paragraph = [...document.querySelectorAll('.flotilla-review-block p')].find(
      (element) => element.textContent === 'Scroll paragraph 2',
    );
    return paragraph.getBoundingClientRect().top < initialTop - 8;
  }, bounds.y);
  await visibleIcons(page, []);
}

function selectionButton(page) {
  return page.getByRole('button', { name: 'Comment', exact: true });
}

function selectRenderedPhrase(page) {
  return page.getByRole('link', { name: 'source', exact: true }).evaluate((link) => {
    const selection = window.getSelection();
    const range = document.createRange();
    range.setStart(link.firstChild, 0);
    range.setEnd(link.nextSibling, ' before'.length);
    selection.removeAllRanges();
    selection.addRange(range);
    return selection.toString();
  });
}

async function openSelectedEditor(page, block) {
  const button = selectionButton(page);
  await button.waitFor({ timeout: 2_500 });
  const position = await button.boundingBox();
  const { width, height } = page.viewportSize();
  assert.ok(
    position.x >= 0 &&
      position.y >= 0 &&
      position.x + position.width <= width &&
      position.y + position.height <= height,
    JSON.stringify(position),
  );
  await button.tap();
  const editor = blockAt(page, block).getByRole('textbox', { name: 'Review comment' });
  await editor.waitFor();
  await button.waitFor({ state: 'hidden' });
  return editor;
}

async function noSelectionAction(page) {
  await page.evaluate(
    () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
  );
  assert.equal(await selectionButton(page).isVisible(), false);
}

function sentQuote(text) {
  return text
    .split('\n')
    .filter((line) => /^>(?: |$)/.test(line))
    .map((line) => line.replace(/^> ?/, '').replace(/\\([!-/:-@[-`{-~])/g, '$1'))
    .join('\n');
}

/** D4–D6: A rendered selection becomes the exact persistent and sent quote. */
async function selectionReview(page, base, phone) {
  const state = await mockArtifacts(
    page,
    base,
    phone ? documentText : `${documentText}\n\n${scrollingParagraphs}`,
  );
  await goSpecs(page, base, phone);
  const link = page.getByRole('link', { name: 'source', exact: true });
  await link.scrollIntoViewIfNeeded();
  await noSelectionAction(page);
  assert.equal(await selectRenderedPhrase(page), 'source before');
  const layout = await blockLayout(page);
  await selectionButton(page).waitFor({ timeout: 2_500 });
  assert.deepEqual(await blockLayout(page), layout);
  if (!phone) {
    await page.evaluate(() => {
      const selection = window.getSelection().getRangeAt(0).getBoundingClientRect();
      const header = document.querySelector('.flotilla-head').getBoundingClientRect();
      window.scrollBy(0, selection.bottom - (header.top + header.bottom) / 2);
    });
    await page.waitForFunction(() => {
      const selection = window.getSelection().getRangeAt(0).getBoundingClientRect();
      const header = document.querySelector('.flotilla-head').getBoundingClientRect();
      return selection.top > header.top && selection.bottom < header.bottom;
    });
    await selectionButton(page).waitFor({ state: 'hidden' });
    return;
  }

  await page.evaluate(() => window.getSelection().removeAllRanges());
  await selectionButton(page).waitFor({ state: 'hidden' });
  await link.evaluate((element) => {
    const selection = window.getSelection();
    const heading = document.querySelector('.flotilla-review-block h1');
    selection.setBaseAndExtent(heading.firstChild, 0, element.firstChild, 2);
  });
  await selectionButton(page).waitFor({ timeout: 2_500 });

  await page.evaluate(() => window.getSelection().removeAllRanges());
  await selectionButton(page).waitFor({ state: 'hidden' });
  await page.evaluate(() => {
    const toolbar = document.querySelector('.flotilla-review-toolbar');
    const heading = document.querySelector('.flotilla-review-block h1');
    const walker = document.createTreeWalker(toolbar, NodeFilter.SHOW_TEXT);
    let toolbarText = null;
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node.data.trim()) {
        toolbarText = node;
        break;
      }
    }
    const selection = window.getSelection();
    selection.setBaseAndExtent(toolbarText, 0, heading.firstChild, 4);
  });
  await noSelectionAction(page);

  await selectRenderedPhrase(page);
  await selectionButton(page).waitFor();
  await page.getByRole('button', { name: 'Hide Comments', exact: true }).click();
  await selectionButton(page).waitFor({ state: 'hidden' });
  assert.equal(await addButtons(page).count(), 0);
  await page.getByRole('button', { name: 'Show Comments', exact: true }).click();
  await selectRenderedPhrase(page);
  await selectionButton(page).waitFor();
  await chooseFile(page, earlier);
  await selectionButton(page).waitFor({ state: 'hidden' });
  await chooseFile(page, newest);

  const draft = 'Quote from the rendered paragraph';
  assert.equal(await selectRenderedPhrase(page), 'source before');
  await (await openSelectedEditor(page, 1)).fill(draft);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const quote = page.getByText('source before', { exact: true });
  await blockAt(page, 1).getByText(draft, { exact: true }).waitFor();
  await quote.waitFor();
  await quote.evaluate((element) => window.getSelection().selectAllChildren(element));
  await noSelectionAction(page);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await quote.waitFor();
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  const edited = 'Edited review of selected text';
  await page.getByRole('textbox', { name: 'Review comment' }).fill(edited);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await quote.waitFor();

  const refresh = page.getByRole('button', { name: 'Refresh', exact: true });
  const inserted = 'Read this before the reviewed block.';
  state.edit(newest, documentText.replace(paragraph, `${inserted}\n\n${paragraph}`));
  await refresh.click();
  await blockAt(page, 2).getByText(edited, { exact: true }).waitFor();
  state.edit(newest, documentText.replace(paragraph, inserted));
  await refresh.click();
  const unplaced = page.getByRole('region', { name: 'Unplaced comments' });
  await unplaced.getByText(edited, { exact: true }).waitFor();
  assert.match(await unplaced.textContent(), /source before/);
  state.respond(200, { id: 'selection-single-send', state: 'queued' });
  await unplaced.getByRole('button', { name: 'Send This', exact: true }).click();
  await unplaced.waitFor({ state: 'hidden' });
  assert.equal(sentQuote(state.sends[0].text), 'source before');

  const code = page.locator('.flotilla-review-block pre code');
  await code.scrollIntoViewIfNeeded();
  const selected = await code.evaluate((element) => {
    const text = element.firstChild;
    const selection = window.getSelection();
    selection.setBaseAndExtent(text, 0, text, 220);
    return selection.toString();
  });
  assert.equal(selected, 'Keep this line.\n\n*[literal]* ' + 'unbroken'.repeat(110).slice(0, 191));
  const codeDraft = 'Review the exact multiline excerpt';
  await (await openSelectedEditor(page, 5)).fill(codeDraft);
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const display = blockAt(page, 5).getByText(selected, { exact: true });
  await display.waitFor();
  assert.equal(await display.textContent(), selected);
  state.respond(200, { id: 'selection-footer-send', state: 'queued' });
  await page.getByRole('button', { name: `Send 1 comment to ${session}`, exact: true }).click();
  await display.waitFor({ state: 'hidden' });
  assert.equal(sentQuote(state.sends[1].text), selected);
}

const failures = [];
const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
try {
  const layouts = [
    ['phone', { width: 390, height: 844 }, phoneReview],
    ['desktop', { width: 1440, height: 900 }, desktopReview],
  ];
  await Promise.all(
    layouts.map(async ([view, viewport, existingReview]) => {
      const server = await startBrowserPreview();
      try {
        const phone = view === 'phone';
        for (const verify of [readingControls, selectionReview, existingReview]) {
          const page = await browser.newPage({ viewport, hasTouch: phone });
          await page.addInitScript(() =>
            window.localStorage.setItem('flotilla.notify', JSON.stringify({ on: false })),
          );
          page.setDefaultTimeout(10_000);
          try {
            await verify(page, server.base, phone);
          } catch (error) {
            failures.push(new Error(`${view}: ${verify.name}`, { cause: error }));
          } finally {
            await page.close();
          }
        }
      } finally {
        await server.close();
      }
    }),
  );
} finally {
  await browser.close();
}
if (failures.length)
  throw new AggregateError(failures, 'Review artifacts browser assertions failed');
