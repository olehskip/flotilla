/* global document */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const settingsLabel = 'Built-in auto-compaction';
const root = '/api/native-agent-settings';
const sessionName = 'researcher';
const sessionEndpoint = `/api/sessions/${sessionName}/native-auto-compact-settings`;

function labelled(scope, label) {
  return scope.getByLabel(label, { exact: true });
}

function choices(page) {
  return page.locator('.ant-select-dropdown:visible, [role=listbox]:visible');
}

async function select(page, control, label) {
  const radio = control.getByRole('radio', { name: label });
  if (await radio.count()) {
    await radio.check();
  } else {
    await control.click();
    await choices(page).getByText(label, { exact: false }).first().click();
  }
}

async function boardSettings(page, base) {
  await page.goto(base + 'settings');
  await page.getByRole('tab', { name: 'Lifecycle' }).click();
  await page.getByText('Native agent settings', { exact: true }).waitFor();
  const dimensions = await page.evaluate(() => ({
    width: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }));
  assert.equal(dimensions.scroll, dimensions.width);
  for (const driver of ['Claude', 'Antigravity', 'Codex']) {
    await page.getByText(driver, { exact: true }).first().waitFor();
  }
  assert.equal(await page.getByText('Manual cleanup only', { exact: false }).count(), 2);
  assert.match(
    await page
      .getByText(/next Reload/)
      .first()
      .textContent(),
    /Reload/,
  );
  const controls = labelled(page, settingsLabel);
  assert.equal(await controls.count(), 3);
  const claude = controls.nth(0);
  const defaultRadio = claude.getByRole('radio', { name: 'Default', exact: true });
  const offRadio = claude.getByRole('radio', { name: 'Off', exact: true });
  await defaultRadio.focus();
  await page.keyboard.press('ArrowLeft');
  assert.equal(await offRadio.isChecked(), true);
  await page.keyboard.press('ArrowRight');
  assert.equal(await defaultRadio.isChecked(), true);
  for (const index of [1, 2]) {
    const control = controls.nth(index);
    await control.getByRole('radio', { name: 'Custom', exact: true }).waitFor();
    assert.equal(await control.getByRole('radio', { name: 'Off', exact: true }).count(), 0);
  }

  const original = await (await page.request.get(base + root.slice(1))).json();
  await page.route('**' + root, async (route) => {
    const response = await route.fetch();
    const snapshot = await response.json();
    snapshot.drivers.claude.retention = {
      mode: 'days',
      days: null,
      configured: null,
      error: 'Could not read native retention',
    };
    await route.fulfill({ json: snapshot });
  });
  await page.reload();
  await page.getByRole('tab', { name: 'Lifecycle' }).click();
  await page.getByText('Could not read native retention', { exact: false }).first().waitFor();
  assert.equal(await labelled(page, settingsLabel).nth(1).isEnabled(), true);
  assert.equal(await labelled(page, settingsLabel).nth(2).isEnabled(), true);
  assert.equal(original.drivers.claude.retention.days, 30);
}

async function sessionSettings(page, base) {
  await page.goto(base + `sessions/${sessionName}/chat`);
  const actions = page.getByRole('button', { name: `Actions of ${sessionName}`, exact: true });
  const dialog = page.getByRole('dialog');
  const open = async () => {
    await actions.click();
    await page.getByRole('menuitem', { name: /Settings…/ }).click();
    await dialog.waitFor();
  };
  const editor = labelled(dialog, settingsLabel);
  const save = dialog.getByRole('button').filter({ hasText: /^Save$/ });
  const saveAndCheck = async (policy, expectedStatus) => {
    const [result] = await Promise.all([
      page.waitForResponse(
        (res) => res.url().endsWith(sessionEndpoint) && res.request().method() === 'POST',
      ),
      save.click(),
    ]);
    assert.equal(result.status(), expectedStatus);
    assert.deepEqual(result.request().postDataJSON(), {
      driver: 'antigravity',
      native_auto_compact: policy,
    });
  };

  await open();
  await editor.waitFor();
  await dialog
    .getByText(/next Reload/)
    .first()
    .waitFor();
  assert.equal(await save.isDisabled(), true);
  const spinbuttons = dialog.getByRole('spinbutton');
  const existing = await spinbuttons.elementHandles();
  await select(page, editor, 'Custom');
  const updated = await spinbuttons.elementHandles();
  const added = await page.evaluate(
    ([before, after]) => after.findIndex((element) => !before.includes(element)),
    [existing, updated],
  );
  assert.ok(added >= 0, 'Custom mode exposes a numeric threshold');
  const threshold = spinbuttons.nth(added);
  await threshold.fill('80');
  await threshold.press('Tab');
  const policy = { mode: 'custom', value: 80 };
  await page.route(
    '**' + sessionEndpoint,
    (route) => route.fulfill({ status: 409, json: { detail: 'Could not save compaction' } }),
    { times: 1 },
  );
  await saveAndCheck(policy, 409);
  await dialog.getByText('Could not save compaction', { exact: false }).first().waitFor();
  assert.equal(await threshold.inputValue(), '80');
  await saveAndCheck(policy, 200);
  await dialog.waitFor({ state: 'hidden' });

  const details = page.getByRole('button', { name: 'Details', exact: true });
  if ((await details.getAttribute('aria-pressed')) !== 'true') await details.click();
  const pill = page.getByText('Built-in compact: 80%', { exact: true });
  await pill.waitFor();
  await open();
  assert.equal(await save.isDisabled(), true);
  await select(page, editor, 'Board default');
  await saveAndCheck(null, 200);
  await dialog.waitFor({ state: 'hidden' });
  await pill.waitFor({ state: 'hidden' });
}

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const board = process.argv[2] === 'board';
    const page = await browser.newPage({
      viewport: board ? { width: 390, height: 844 } : { width: 1280, height: 900 },
    });
    page.setDefaultTimeout(7500);
    await (board ? boardSettings : sessionSettings)(page, server.base);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
