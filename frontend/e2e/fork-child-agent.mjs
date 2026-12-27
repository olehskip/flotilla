import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const parent = 'implementer';
const source = 'fork-codex-source';
const parentDir = '/parent-workspace';
const sourceDir = '/source-workspace';
const editedDir = '/edited-workspace';

async function picker(page, base) {
  let polls = 0;
  let latestPayload;
  await page.route(/\/api\/board(?:\?.*)?$/, async (route) => {
    const response = await route.fetch();
    const board = await response.json();
    polls += 1;
    const template = board.sessions[parent];
    const row = (name, overrides) => ({
      ...template,
      id: 'test-' + name,
      kind: 'sdk',
      screen: 'flotilla_' + name,
      title: null,
      parent: null,
      capabilities: { ...template.capabilities, fork: true },
      ...overrides,
    });
    board.sessions = {
      [parent]: { ...row(parent, {}), dir: parentDir },
      'child-a': row('child-a', { parent }),
      'child-b': row('child-b', { parent }),
      [source]: row(source, {
        driver: 'codex',
        agent: 'codex',
        dir: sourceDir,
        model: 'gpt-5.2',
        effort: 'high',
        running: false,
        status: 'stopped',
      }),
      'screen-only': row('screen-only', { kind: 'screen' }),
      'disabled-driver': row('disabled-driver', { capabilities: { fork: false } }),
      'missing-capability': row('missing-capability', { capabilities: {} }),
    };
    await route.fulfill({ json: board });
  });
  await page.route('**/api/sessions/implementer/agents', async (route) => {
    latestPayload = route.request().postDataJSON();
    await route.fulfill({ status: 409, json: { detail: 'Keep the dialog open for assertions' } });
  });

  await page.goto(base + 'sessions/implementer/chat');
  const dialog = page.getByRole('dialog', { name: 'New agent in implementer' });
  const actions = page.getByRole('button', { name: 'Actions of implementer', exact: true });
  const openDialog = async () => {
    await actions.click();
    await page.getByRole('menuitem', { name: /New agent/ }).click();
    await dialog.waitFor();
  };
  await openDialog();
  const select = dialog.getByRole('combobox', { name: 'Fork from' });
  const input = dialog.getByRole('textbox', { name: 'Folder' });
  const driver = dialog.getByRole('combobox', { name: 'Driver' });
  const notice = dialog.getByRole('checkbox', { name: "Tell the agent it's a fork" });
  assert.equal(await notice.count(), 0);
  assert.equal(await driver.isEnabled(), true);
  assert.equal(await input.inputValue(), parentDir);

  await select.press('ArrowDown');
  const options = page.locator('.ant-select-dropdown:visible');
  await options.getByText('In this session', { exact: true }).waitFor();
  const labels = await options.innerText();
  assert.match(
    labels,
    /In this session[\s\S]*implementer[\s\S]*child-a[\s\S]*child-b[\s\S]*Other sessions[\s\S]*fork-codex-source/,
  );
  assert.doesNotMatch(labels, /screen-only|disabled-driver|missing-capability/);
  await options.getByText(source, { exact: true }).click();
  assert.equal(await driver.isDisabled(), true);
  assert.equal(await input.inputValue(), sourceDir);
  assert.equal(await dialog.getByRole('combobox', { name: 'Model' }).inputValue(), 'gpt-5.2');
  assert.equal(await notice.isChecked(), false);
  await input.fill(editedDir);
  await notice.check();
  const before = polls;
  await page.waitForResponse(
    (response) => new URL(response.url()).pathname === '/api/board' && polls > before,
  );
  assert.equal(await input.inputValue(), editedDir);
  assert.equal(await notice.isChecked(), true);

  const [submitted] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith('/api/sessions/implementer/agents')),
    dialog.getByRole('button', { name: 'Start agent' }).click(),
  ]);
  assert.equal(submitted.status(), 409);
  assert.equal(latestPayload.driver, 'codex');
  assert.equal(latestPayload.dir, editedDir);
  assert.equal(latestPayload.model, 'gpt-5.2');
  assert.equal(latestPayload.effort, 'high');
  assert.equal(latestPayload.fork_from, source);
  assert.equal(latestPayload.inform_fork, true);
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await dialog.waitFor({ state: 'hidden' });
  await openDialog();
  assert.equal(await notice.count(), 0);
  assert.equal(await driver.isEnabled(), true);
  assert.equal(await input.inputValue(), parentDir);
}

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(7500);
    await picker(page, server.base);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
