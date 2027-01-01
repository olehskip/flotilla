/* global document, window */
import assert from 'node:assert/strict';
import { unlink } from 'node:fs/promises';
import { basename, dirname } from 'node:path';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const [, upstream, checkout, report, outside] = process.argv.slice(2);
const api = '/api/sessions/w1';
const reviewPath = 'docs/report.md';
const reportName = basename(report);
const outsideName = basename(outside);
const origin = new URL(upstream).origin;
const authorized = Buffer.from('flotilla:pw').toString('base64');
const starRequests = [];
const server = await startBrowserPreview();

async function fixture(context, base) {
  const snapshot = await (await context.request.get(base + 'api/board')).json();
  const session = {
    ...snapshot.sessions.w1,
    id: 'stable-w1',
    dir: checkout,
    running: false,
  };
  await context.route('**/api/board', (route) =>
    route.fulfill({
      json: {
        ...snapshot,
        artifact_roots: [checkout, dirname(outside)],
        sessions: { ...snapshot.sessions, w1: session },
      },
    }),
  );
  const items = [
    {
      kind: 'assistant',
      text: `[Open local report](${report}) and [Open outside source](${outside}#L1)`,
      ts: '2026-12-20T08:00:00.000Z',
      index: 0,
    },
  ];
  await context.route('**' + api + '/chat?*', (route) => {
    const from = Number(new URL(route.request().url()).searchParams.get('after') ?? 0);
    return route.fulfill({
      json: {
        items: items.slice(from),
        from,
        cursor: String(items.length),
        session_id: session.session_id,
      },
    });
  });
  await context.route(/\/api\/sessions\/w1\/artifacts?(?:\/star|\?|$)/, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname.endsWith('/star') && request.method() === 'POST')
      starRequests.push(request.postDataJSON());
    const response = await route.fetch({
      url: origin + url.pathname + url.search,
      headers: {
        ...request.headers(),
        origin,
        host: new URL(origin).host,
        authorization: 'Basic ' + authorized,
      },
    });
    try {
      await route.fulfill({ response });
    } finally {
      await response.dispose();
    }
  });
}

const link = (page, name) => page.getByRole('link', { name, exact: true });
const button = (page, name) => page.getByRole('button', { name, exact: true });
const toolbarButton = (page, name) =>
  page.locator('.flotilla-review-toolbar').getByRole('button', { name, exact: true });

async function press(locator, phone) {
  if (phone) await locator.tap();
  else await locator.click();
}

async function startChat(page, base) {
  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  await link(page, 'Open local report').waitFor();
}

async function reportOpen(page) {
  await page.getByRole('heading', { name: 'Session report', exact: true }).waitFor();
  await page.waitForURL((url) => url.searchParams.get('path') === reviewPath);
}

async function outsideOpen(page) {
  await page.getByLabel('File contents', { exact: true }).getByText('outside = 1').waitFor();
  assert.equal(new URL(page.url()).searchParams.get('abs'), outside);
}

async function comment(page, text, draft, phone) {
  await page.getByText(text, { exact: true }).evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  });
  await press(button(page, 'Comment'), phone);
  await page.getByRole('textbox', { name: 'Review comment' }).fill(draft);
  await press(button(page, 'Save'), phone);
  await page.getByText(draft, { exact: true }).waitFor();
}

function starOpen(page, name) {
  const pattern = new RegExp('^(?!.*(?:unstar|remove)).*' + name.replaceAll('.', '\\.'), 'i');
  return page.getByRole('button', { name: pattern }).or(page.getByRole('link', { name: pattern }));
}

async function testStarred(desktop, phone, base) {
  await startChat(desktop, base);
  await link(desktop, 'Open local report').click();
  await reportOpen(desktop);
  await toolbarButton(desktop, 'Star file').waitFor();
  await comment(desktop, 'Save this synthetic report.', 'Draft kept while starring', false);
  await toolbarButton(desktop, 'Star file').click();
  await toolbarButton(desktop, 'Unstar file').waitFor();
  await desktop.getByText('Draft kept while starring', { exact: true }).waitFor();
  await desktop.getByText('Starred', { exact: true }).waitFor();
  await starOpen(desktop, reportName).waitFor();
  assert.equal(new URL(desktop.url()).searchParams.get('path'), reviewPath);
  await desktop.reload({ waitUntil: 'domcontentloaded' });
  await reportOpen(desktop);
  await toolbarButton(desktop, 'Unstar file').waitFor();

  await startChat(phone, base);
  await link(phone, 'Open local report').tap();
  await reportOpen(phone);
  await toolbarButton(phone, 'Unstar file').waitFor();
  await starOpen(phone, reportName).tap();
  await reportOpen(phone);

  await startChat(phone, base);
  await link(phone, 'Open outside source').tap();
  await outsideOpen(phone);
  assert.equal(new URL(phone.url()).searchParams.get('line'), '1');
  await comment(phone, 'outside = 1', 'Phone draft kept while starring', true);
  await toolbarButton(phone, 'Star file').tap();
  await toolbarButton(phone, 'Unstar file').waitFor();
  await phone.getByText('Phone draft kept while starring', { exact: true }).waitFor();
  assert.equal(new URL(phone.url()).searchParams.get('line'), '1');
  await starOpen(phone, reportName).tap();
  await reportOpen(phone);
  await starOpen(phone, outsideName).tap();
  await outsideOpen(phone);

  await startChat(desktop, base);
  await link(desktop, 'Open local report').click();
  await reportOpen(desktop);
  await starOpen(desktop, outsideName).waitFor();
  const picker = desktop.getByRole('combobox', { name: 'Artifact file' });
  await picker.click();
  const groups = desktop.locator('.ant-select-item-group');
  await groups.first().waitFor();
  assert.equal(await groups.first().innerText(), 'Starred');
  await desktop.locator('.ant-select-item-option').filter({ hasText: outsideName }).click();
  await outsideOpen(desktop);
  await toolbarButton(desktop, 'Unstar file').waitFor();

  const absolute = desktop.getByRole('textbox', { name: 'Absolute file path' });
  await absolute.fill(report);
  await absolute.press('Enter');
  await reportOpen(desktop);
  await toolbarButton(desktop, 'Unstar file').click();
  await toolbarButton(desktop, 'Star file').waitFor();
  await starOpen(desktop, reportName).waitFor({ state: 'hidden' });

  await unlink(outside);
  await startChat(phone, base);
  await link(phone, 'Open outside source').tap();
  await phone.getByText('Artifact path does not exist', { exact: true }).waitFor();
  await starOpen(phone, outsideName).waitFor();
  await phone
    .getByText(/\bmissing\b/i)
    .first()
    .waitFor();
  await phone
    .getByRole('button', { name: /unstar.*outside\.txt/i })
    .first()
    .tap();
  await starOpen(phone, outsideName).waitFor({ state: 'hidden' });
  await phone.getByText('Starred', { exact: true }).waitFor({ state: 'hidden' });
  await startChat(desktop, base);
  await link(desktop, 'Open local report').click();
  await reportOpen(desktop);
  await toolbarButton(desktop, 'Star file').waitFor();
  assert.equal(await desktop.getByText('Starred', { exact: true }).count(), 0);
  assert.deepEqual(starRequests, [
    { kind: 'path', value: reviewPath, starred: true, expected_session_id: 'stable-w1' },
    { kind: 'abs', value: outside, starred: true, expected_session_id: 'stable-w1' },
    { kind: 'path', value: reviewPath, starred: false, expected_session_id: 'stable-w1' },
    { kind: 'abs', value: outside, starred: false, expected_session_id: 'stable-w1' },
  ]);
}

try {
  const base = server.base;
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  const contexts = [];
  try {
    for (const mobile of [false, true]) {
      const context = await browser.newContext({
        viewport: mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 },
        hasTouch: mobile,
      });
      contexts.push(context);
      await fixture(context, base);
    }
    const pages = await Promise.all(contexts.map((context) => context.newPage()));
    pages.forEach((page) => page.setDefaultTimeout(7500));
    await testStarred(...pages, base);
  } finally {
    for (const context of contexts) {
      await context.unrouteAll({ behavior: 'wait' });
      await context.close();
    }
    await browser.close();
  }
} finally {
  await server.close();
}
