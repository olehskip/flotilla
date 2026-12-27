/* global document */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';

// Run from frontend with Playwright available, or set PLAYWRIGHT_MODULE to its index.mjs.
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const server = await startBrowserPreview();
const label = 'Native subagent spawning';
const endpoint = '/api/sessions/w1/native-spawn-settings';

async function exercise(browser) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  page.setDefaultTimeout(7500);
  const base = server.base;
  const visit = async (path) => {
    await page.goto(base + path);
    if (path !== 'settings') await actions().waitFor();
  };
  const writes = [];
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().endsWith(endpoint)) writes.push(req.postDataJSON());
  });
  const actions = () => page.getByRole('button', { name: 'Actions of w1', exact: true }).first();
  const quick = page.getByRole('combobox', { name: 'Subagents', exact: true });
  const dialog = page.getByRole('dialog');
  const menu = async (name) => {
    await actions().click();
    const sheet = page.getByRole('dialog', { name: 'Actions of w1' });
    await page.getByRole('menuitem', { name }).or(sheet.getByRole('button', { name })).click();
  };
  const showDesktopDetails = async () => {
    const toggle = page.getByRole('button', { name: 'Details', exact: true });
    if ((await toggle.getAttribute('aria-pressed')) !== 'true') await toggle.click();
    await page.locator('.flotilla-session-details').waitFor();
  };
  const select = async (control, option, boardMode) => {
    await control.waitFor();
    const radio = control.getByRole('radio', { name: option, exact: true });
    if (await radio.count()) await radio.check();
    else {
      await control.click();
      if (boardMode) {
        const popup = page.locator('.ant-select-dropdown:visible');
        for (const name of [`Board default (${boardMode})`, 'Allow', 'Ask', 'Off']) {
          await popup.getByText(name, { exact: true }).waitFor();
        }
      }
      await page
        .locator('.ant-select-dropdown:visible, [role=listbox]:visible')
        .getByText(option, { exact: true })
        .first()
        .click();
    }
  };
  const save = async (path, action, mode, status = 200) => {
    const [r] = await Promise.all([
      page.waitForResponse((r) => r.request().method() === 'POST' && r.url().endsWith(path)),
      action(),
    ]);
    assert.equal(r.status(), status);
    if (path === endpoint) assert.deepEqual(r.request().postDataJSON(), { native_spawn: mode });
    else assert.equal(r.request().postDataJSON().native_spawn, mode);
  };
  const displayed = async (control, text) => {
    await control.waitFor();
    await page.waitForFunction(
      ([element, expected]) => {
        const root = element.closest('.ant-select') ?? element;
        const checked = root.querySelector('input:checked');
        return (
          (checked?.closest('label') ?? root).textContent.trim() === expected ||
          element.value === expected
        );
      },
      [await control.elementHandle(), text],
    );
  };
  await visit('settings');
  await page.getByLabel(label, { exact: true }).waitFor();
  await save('/api/settings', () => select(page.getByLabel(label, { exact: true }), 'Ask'), 'ask');
  await page.reload();
  await displayed(page.getByLabel(label, { exact: true }), 'Ask');
  await visit('sessions/w1/chat');
  await displayed(quick, 'Subagents: Ask');
  await save(endpoint, () => select(quick, 'Off', 'Ask'), 'off');
  await page.reload();
  await displayed(quick, 'Subagents: Off');
  await showDesktopDetails();
  const pill = page.getByText('Subagents: off', { exact: true });
  await pill.waitFor();
  assert.equal(await pill.count(), 1);
  assert.equal(await quick.count(), 1);
  await menu(/Settings…/);
  const editor = dialog.getByLabel(label, { exact: true });
  await displayed(editor, 'Off');
  await select(editor, 'Allow');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(writes, [{ native_spawn: 'off' }]);
  const fail = (route) =>
    route.fulfill({ status: 409, json: { detail: 'Could not save spawning' } });
  await page.route('**' + endpoint, fail, { times: 1 });
  await save(endpoint, () => select(quick, 'Ask'), 'ask', 409);
  await page
    .getByText(/Could not save spawning/)
    .first()
    .waitFor();
  await displayed(quick, 'Subagents: Off');
  await menu(/Settings…/);
  await select(editor, 'Board default (Ask)');
  const saveButton = dialog.getByRole('button').filter({ hasText: /^Save$/ });
  const submit = () => saveButton.click();
  await page.route('**' + endpoint, fail, { times: 1 });
  await save(endpoint, submit, null, 409);
  await dialog.getByText('Could not save spawning', { exact: true }).waitFor();
  await displayed(editor, 'Board default (Ask)');
  await save(endpoint, submit, null);
  await dialog.waitFor({ state: 'hidden' });
  await displayed(quick, 'Subagents: Ask');
  await showDesktopDetails();
  assert.equal(await page.getByText('Subagents: off', { exact: true }).count(), 0);
  await menu(/Settings…/);
  await editor.waitFor();
  await page.request.post(base + 'api/settings', { data: { native_spawn: 'allow' } });
  await displayed(editor, 'Board default (Allow)');
  await displayed(quick, 'Subagents: Allow');
  assert.equal(await saveButton.isDisabled(), true);
  const guard = dialog.getByLabel('Guardrails', { exact: true });
  await select(guard, 'Observe');
  const before = writes.length;
  await page.request.post(base + endpoint.slice(1), { data: { native_spawn: 'allow' } });
  await displayed(editor, 'Allow');
  await displayed(guard, 'Observe');
  await submit();
  await dialog.waitFor({ state: 'hidden' });
  assert.equal(writes.length, before);
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  assert.equal(snapshot.sessions.w1.guardrails, 'observe');
  assert.equal(snapshot.sessions.w1.native_spawn, 'allow');
  await page.reload();
  await showDesktopDetails();
  await page.getByText('Subagents: allow', { exact: true }).waitFor();
  for (const [width, path] of [
    [600, 'sessions/w1/chat'],
    [599, 'sessions/w1/chat'],
    [390, 'sessions/w1/chat'],
    [390, 'grid?s=w1'],
  ]) {
    await page.setViewportSize({ width, height: 844 });
    await visit(path);
    if (width < 600) {
      assert.equal(await quick.isVisible(), false);
      await menu(/Details/);
    }
    await displayed(quick, 'Subagents: Allow');
    assert.equal(await quick.count(), 1);
    if (width < 600) {
      if (path === 'grid?s=w1') {
        await save(endpoint, () => select(quick, 'Ask', 'Allow'), 'ask');
        await displayed(quick, 'Subagents: Ask');
        await save(endpoint, () => select(quick, 'Allow'), 'allow');
        await displayed(quick, 'Subagents: Allow');
      }
      const dimensions = await page.evaluate(() => ({
        width: document.documentElement.clientWidth,
        scroll: document.documentElement.scrollWidth,
      }));
      assert.equal(dimensions.scroll, dimensions.width, path);
    }
  }
  await page.setViewportSize({ width: 1280, height: 900 });
  await visit('grid?s=w1');
  assert.equal(await quick.isVisible(), false);
  await menu(/Settings…/);
  await displayed(editor, 'Allow');
  await page.goto(base + 'sessions/codex-driver/chat');
  const codexActions = page.getByRole('button', { name: 'Actions of codex-driver', exact: true });
  await codexActions.waitFor();
  assert.equal(await quick.count(), 0);
  await codexActions.click();
  await page.getByRole('menuitem', { name: /Settings…/ }).click();
  await dialog.waitFor();
  assert.equal(await editor.count(), 0);
}

try {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM });
  try {
    await exercise(browser);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
