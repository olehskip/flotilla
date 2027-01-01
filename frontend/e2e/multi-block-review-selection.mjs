/* global document, window */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { writeFileSync } from 'node:fs';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const SESSION = 'w1';
const API = `/api/sessions/${SESSION}`;
const CHECKOUT = '/fixture/project';
const TIMESTAMP = '2026-12-21T12:00:00.000Z';

const MAIN_PATH = 'specs/multi.md';

const MAIN_MD = '# Main plan\n\nFirst paragraph ends here.\n\nSecond paragraph starts here.';

async function setupMockBoard(context, base) {
  const snapshot = await (await context.request.get(base + 'api/board')).json();
  const session = {
    ...snapshot.sessions[SESSION],
    id: 'multi-block-stable',
    dir: CHECKOUT,
  };
  const board = {
    ...snapshot,
    artifact_roots: [CHECKOUT],
    sessions: { ...snapshot.sessions, [SESSION]: session },
  };
  const sends = [];

  await context.route('**/api/board', (route) => route.fulfill({ json: board }));
  await context.route('**/api/telegram', (route) =>
    route.fulfill({
      json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
    }),
  );
  await context.route('**/api/user-alerts*', (route) =>
    route.fulfill({ json: { items: [], cursor: '1' } }),
  );
  await context.route('**/api/messages*', (route) =>
    route.fulfill({
      json: new URL(route.request().url()).searchParams.has('after')
        ? { items: [], cursor: '1' }
        : [],
    }),
  );
  await context.route(`**${API}/artifacts`, (route) =>
    route.fulfill({
      json: {
        specs: [{ path: MAIN_PATH, mtime: TIMESTAMP }],
        docs: [],
        decision_log: null,
        starred: [],
      },
    }),
  );
  await context.route(`**${API}/artifact?*`, (route) => {
    assert.equal(new URL(route.request().url()).searchParams.get('path'), MAIN_PATH);
    return route.fulfill({
      json: {
        path: MAIN_PATH,
        mtime: TIMESTAMP,
        hash: createHash('sha256').update(MAIN_MD).digest('hex'),
        content: MAIN_MD,
      },
    });
  });
  await context.route(`**${API}/chat?*`, (route) =>
    route.fulfill({
      json: { items: [], from: 0, cursor: '0', session_id: session.session_id },
    }),
  );
  await context.route(`**${API}/send`, (route) => {
    const body = route.request().postDataJSON();
    sends.push(body);
    return route.fulfill({ status: 200, json: { state: 'queued', id: `send-${sends.length}` } });
  });

  return sends;
}

function selectionButton(page) {
  return page.getByRole('button', { name: 'Comment', exact: true });
}

function commentOnFileButton(page) {
  return page
    .locator('.flotilla-review-toolbar')
    .getByRole('button', { name: 'Comment on file', exact: true });
}

function fileCommentsSection(page) {
  return page.locator('section.flotilla-review-file-comments[aria-label="File comments"]');
}

function blockAt(page, index) {
  return page.locator('.flotilla-review-block').nth(index);
}

async function addBlockDraft(page, index, text) {
  const block = blockAt(page, index);
  const button = block.getByRole('button', { name: 'Add comment', exact: true });
  await button.focus();
  await button.press('Enter');
  const editor = block.getByRole('textbox', { name: 'Review comment', exact: true });
  await editor.waitFor();
  await editor.fill(text);
  await block.getByRole('button', { name: 'Save', exact: true }).click();
  await blockAt(page, index).getByText(text, { exact: true }).waitFor();
}

async function addFileDraft(page, text) {
  await commentOnFileButton(page).click();
  const section = fileCommentsSection(page);
  await section.waitFor();
  const editor = section.getByRole('textbox', { name: 'Review comment', exact: true });
  await editor.waitFor();
  await editor.fill(text);
  await section.getByRole('button', { name: 'Save', exact: true }).click();
  await section.getByText(text, { exact: true }).waitFor();
}

async function d2NoUiLeakage(page) {
  await addBlockDraft(page, 1, 'INTERVENING_SAVED_CARD_NOISE');
  await page.evaluate(() => {
    const blocks = document.querySelectorAll('.flotilla-review-block');
    const start = blocks[1].querySelector('[data-review-source] p').firstChild;
    const end = blocks[2].querySelector('[data-review-source] p').firstChild;
    const selection = window.getSelection();
    selection.setBaseAndExtent(start, 'First '.length, end, 'Second paragraph'.length);
  });
  await selectionButton(page).waitFor({ timeout: 3_000 });
  await selectionButton(page).click();
  const editor = blockAt(page, 2).getByRole('textbox', { name: 'Review comment', exact: true });
  await editor.waitFor();
  await editor.fill('No saved card leak');
  await blockAt(page, 2).getByRole('button', { name: 'Save', exact: true }).click();

  const expected = 'paragraph ends here.\n\nSecond paragraph';
  const quote = await blockAt(page, 2)
    .locator('.flotilla-review-comment')
    .filter({ hasText: 'No saved card leak' })
    .getByText(expected, { exact: true })
    .textContent();
  assert.equal(quote, expected);
}

async function d7FileLifecycle(page) {
  await addFileDraft(page, 'File note one');
  await page.reload({ waitUntil: 'domcontentloaded' });
  const section = fileCommentsSection(page);
  await section.getByRole('button', { name: 'Edit', exact: true }).click();
  assert.equal(
    await section.getByRole('textbox', { name: 'Review comment' }).inputValue(),
    'File note one',
  );
}

async function sendReview(page, sends) {
  await addBlockDraft(page, 2, 'Second note');
  await addFileDraft(page, 'File note');
  await addBlockDraft(page, 1, 'First note');
  await page.getByRole('button', { name: `Send 3 comments to ${SESSION}`, exact: true }).click();
  await fileCommentsSection(page).waitFor({ state: 'hidden' });
  assert.equal(sends.length, 1);
  assert.deepEqual(sends[0].text.split(/\n\n(?=### )/).slice(1), [
    '### File comment\n\nFile note',
    '### Main plan\n\n> First paragraph ends here.\n\nFirst note',
    '### Main plan\n\n> Second paragraph starts here.\n\nSecond note',
  ]);
}

const args = process.argv.slice(2);
const reportArg = args.find((a) => a.startsWith('--report='));
const reportPath = reportArg ? reportArg.slice('--report='.length) : null;
const allowFailures = args.includes('--allow-failures');
const onlyArg = args.find((a) => a.startsWith('--only='));
const onlySet = onlyArg ? new Set(onlyArg.slice('--only='.length).split(',')) : null;

const SCENARIOS = [
  ['d2_no_ui_leakage', d2NoUiLeakage],
  ['d7_file_lifecycle_desktop', d7FileLifecycle],
  ['d8_message_order_and_legacy', sendReview],
];

const server = await startBrowserPreview();
const results = {};
const failures = [];
try {
  const { base } = server;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const [id, fn] of SCENARIOS) {
      if (onlySet && !onlySet.has(id)) continue;
      try {
        const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
        try {
          const sends = await setupMockBoard(context, base);
          const page = await context.newPage();
          page.setDefaultTimeout(8000);
          const pageErrors = [];
          page.on('pageerror', (err) => pageErrors.push(err.message));
          await page.goto(`${base}sessions/${SESSION}/specs?path=${MAIN_PATH}`, {
            waitUntil: 'domcontentloaded',
          });
          await page.getByRole('heading', { name: 'Main plan', exact: true }).waitFor();
          await fn(page, sends);
          assert.deepEqual(pageErrors, []);
        } finally {
          await context.close();
        }
        results[id] = { ok: true };
      } catch (error) {
        const message = error instanceof Error ? (error.stack ?? error.message) : String(error);
        results[id] = { ok: false, error: message };
        failures.push(new Error(`${id}: ${message}`, { cause: error }));
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}

if (reportPath) {
  writeFileSync(reportPath, JSON.stringify({ scenarios: results }, null, 2));
}
if (failures.length && !allowFailures) {
  throw new AggregateError(failures, 'Multi-block review selection browser assertions failed');
}
