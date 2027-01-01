/* global document, Node */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const sections = [
  'Sessions',
  'Overview',
  'Needs me',
  'Resources',
  'Worktrees',
  'Harness',
  'Usage',
  'Settings',
  'Other',
];
const members = {
  Messages: { path: '/messages', heading: 'Messages', action: 'Refresh messages' },
  Graph: { path: '/graph', heading: 'Who speaks to whom', action: 'Refresh graph' },
  Stats: { path: '/stats', heading: 'Stats', action: 'Refresh stats' },
  Retro: { path: '/retro', heading: 'Retro', action: 'Run retro now' },
};

function names(snapshot, role) {
  return [...snapshot.matchAll(new RegExp(`- ${role} "([^"]+)"`, 'g'))].map(([, name]) =>
    name.replace(/^(Needs me|Resources) \d+$/, '$1'),
  );
}

function view(page) {
  return page.getByRole('radiogroup', { name: 'View', exact: true });
}

function otherPages(page) {
  return page.getByRole('radiogroup', { name: 'Other pages', exact: true });
}

function memberRadio(page, name) {
  return otherPages(page).getByRole('radio', { name, exact: true });
}

async function checkPage(page, url, member) {
  await page.waitForURL(url);
  const { heading, action } = members[member];
  const title = page.getByRole('heading', { name: heading, exact: true, level: 1 });
  await title.waitFor();
  await page.getByRole('button', { name: action, exact: true }).waitFor();
  const group = otherPages(page);
  await group.waitFor();
  assert.deepEqual(names(await group.ariaSnapshot(), 'radio'), Object.keys(members));
  assert.equal(await memberRadio(page, member).isChecked(), true);
  assert.ok(
    await group.evaluate((switchElement, headingText) => {
      const heading = [...document.querySelectorAll('h1')].find(
        (element) =>
          element.textContent.trim() === headingText && element.getClientRects().length > 0,
      );
      return (
        heading &&
        Boolean(
          switchElement.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING,
        ) &&
        switchElement.getBoundingClientRect().top <= heading.getBoundingClientRect().top
      );
    }, heading),
    'The Other switch precedes the visible page heading',
  );
  for (const radio of await group.getByRole('radio').all()) {
    assert.equal(
      await radio.evaluate((input) => Boolean(input.closest('label')?.querySelector('svg'))),
      true,
    );
  }
}

async function followMember(page, name, touch = false) {
  const option = memberRadio(page, name).locator('xpath=ancestor::label');
  if (touch) {
    const box = await option.boundingBox();
    assert.ok(box && box.x >= 0 && box.x + box.width <= 390.5, `${name} must fit in the viewport`);
    await option.tap();
  } else {
    await option.click();
  }
}

/** D1, D3 and Retro D11: Top navigation, member switch and remembered Other destination on desktop. */
async function desktop(page, base) {
  await page.goto(base + 'sessions', { waitUntil: 'domcontentloaded' });
  await view(page).waitFor();
  assert.deepEqual(names(await view(page).ariaSnapshot(), 'radio'), sections);
  const other = view(page).getByRole('radio', { name: 'Other', exact: true });
  assert.equal(
    await other.evaluate((input) =>
      Boolean(input.closest('label')?.querySelector('svg[data-icon]')),
    ),
    true,
  );
  await other.locator('xpath=ancestor::label').click();
  await checkPage(page, base + 'messages', 'Messages');
  assert.equal(await other.isChecked(), true);

  await followMember(page, 'Graph');
  await checkPage(page, base + 'graph', 'Graph');
  assert.equal(await other.isChecked(), true);
  await view(page)
    .getByRole('radio', { name: 'Overview', exact: true })
    .locator('xpath=ancestor::label')
    .click();
  await page.waitForURL(base + 'overview');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await other.locator('xpath=ancestor::label').click();
  await checkPage(page, base + 'graph', 'Graph');

  await followMember(page, 'Stats');
  await checkPage(page, base + 'stats', 'Stats');
  assert.equal(await other.isChecked(), true);

  await followMember(page, 'Retro');
  await checkPage(page, base + 'retro', 'Retro');
  assert.equal(await other.isChecked(), true);
}

/** D2 and Retro D11: The drawer and page switch work with touch at 390×844. */
async function phone(page, base) {
  await page.goto(base + 'sessions', { waitUntil: 'domcontentloaded' });
  const sectionsButton = page.getByRole('button', { name: 'Sections', exact: true });
  const drawer = page.getByRole('navigation', { name: 'Sections', exact: true });
  const otherButton = drawer.getByRole('button', { name: 'Other', exact: true });
  const topLabel = page.getByRole('banner').getByText('Other', { exact: true });
  await sectionsButton.tap();
  await drawer.waitFor();
  assert.deepEqual(
    names(await drawer.ariaSnapshot(), 'button').filter(
      (name) => name !== 'Usage summary' && !name.startsWith('Theme:'),
    ),
    [...sections, 'logout Sign out'],
  );
  await otherButton.tap();
  await drawer.waitFor({ state: 'hidden' });
  await checkPage(page, base + 'messages', 'Messages');
  await topLabel.waitFor();

  for (const name of ['Graph', 'Stats', 'Retro']) {
    await followMember(page, name, true);
    await checkPage(page, new URL(members[name].path, base).href, name);
    await topLabel.waitFor();
  }
  await sectionsButton.tap();
  await otherButton.waitFor();
  assert.equal(
    await drawer.locator('button.ant-btn-primary').textContent(),
    'Other',
    'The active drawer item must be Other',
  );
}

/** D4 and Retro D11: Direct routes, navigation history, Quick Switcher and the session back link. */
async function routes(page, base) {
  const messages = base + 'messages?overdue=1';
  const openPages = page.getByRole('tablist', { name: 'Open pages', exact: true });
  for (const [member, { path, heading }] of Object.entries(members)) {
    const url = new URL(path, base).href;
    await page.goto(url, { waitUntil: 'domcontentloaded' });
    await page.getByRole('heading', { name: heading, exact: true, level: 1 }).waitFor();
    assert.equal(page.url(), url, `${member} must use its direct URL`);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('heading', { name: heading, exact: true, level: 1 }).waitFor();
    assert.equal(page.url(), url);
    await openPages.waitFor({ state: 'attached' });
    assert.equal(await openPages.getByRole('tab', { selected: true }).count(), 0);
  }

  await page.goto(messages, { waitUntil: 'domcontentloaded' });
  const overdue = page.getByRole('checkbox', { name: /^Overdue(?: \(\d+\))?$/ });
  await overdue.waitFor();
  assert.equal(await overdue.isChecked(), true);
  await page.keyboard.press('Meta+k');
  const search = page.getByRole('combobox', { name: 'Search session names and summaries' });
  await search.fill('w2');
  await page.getByRole('option', { name: /^w2\b/ }).waitFor();
  await search.press('Enter');
  await page.waitForURL(base + 'sessions/w2');
  await openPages.getByRole('tab', { selected: true }).waitFor();
  const back = page.getByRole('link', { name: 'Back to Messages', exact: true });
  assert.equal(await back.getAttribute('href'), '/messages?overdue=1');
  await back.click();
  await page.waitForURL(messages);
  assert.equal(await overdue.isChecked(), true);
  assert.equal(await openPages.getByRole('tab', { selected: true }).count(), 0);

  assert.equal(await otherPages(page).count(), 1, 'Messages must have an Other page switch');
  await followMember(page, 'Graph');
  await page.waitForURL(base + 'graph');
  await followMember(page, 'Stats');
  await page.waitForURL(base + 'stats');
  await page.goBack();
  await page.waitForURL(base + 'graph');
  await page.goBack();
  await page.waitForURL(messages);
  assert.equal(await overdue.isChecked(), true);
  await page.goForward();
  await page.waitForURL(base + 'graph');
  await page.goForward();
  await page.waitForURL(base + 'stats');

  await page.goto(base + 'other', { waitUntil: 'domcontentloaded' });
  await page.getByText('no page /other', { exact: true }).waitFor();
}

const [, scenario] = process.argv.slice(2);
const scenarios = { desktop, phone, routes };
assert.ok(Object.hasOwn(scenarios, scenario), `Unknown scenario ${scenario}`);
const server = await startBrowserPreview();

try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const isPhone = scenario === 'phone';
    const page = await browser.newPage({
      viewport: isPhone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      hasTouch: isPhone,
      isMobile: isPhone,
    });
    await page.route('**/api/telegram', (route) =>
      route.fulfill({
        json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
      }),
    );
    page.setDefaultTimeout(15000);
    await scenarios[scenario](page, server.base);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
