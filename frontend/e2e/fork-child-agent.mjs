/* global document, window */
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

  const pageErrors = [];
  const clientErrors = [];
  page.on('pageerror', (error) => {
    if (pageErrors.length < 5) pageErrors.push(error.message.slice(0, 300));
  });
  page.on('request', (request) => {
    if (request.url() === base + 'api/client-errors' && clientErrors.length < 5) {
      clientErrors.push(request.postDataJSON().message.slice(0, 300));
    }
  });
  await page.addInitScript(() => {
    document.addEventListener(
      'click',
      ({ target }) => {
        const control = target.closest('button, [role="menuitem"]');
        window.lastForkClick = {
          tag: target.tagName,
          class: target.getAttribute('class')?.slice(0, 100),
          label: (control?.getAttribute('aria-label') ?? control?.textContent)?.slice(0, 100),
        };
      },
      true,
    );
  });
  await page.goto(base + 'sessions/implementer/chat');
  const dialog = page.getByRole('dialog', { name: 'New agent in implementer' });
  const actions = page.getByRole('button', { name: 'Actions of implementer', exact: true });
  const openDialog = async () => {
    await actions.click();
    // Ant realigns the dropdown when its opening slide finishes.
    const menu = page.locator('.ant-dropdown:not([class*="ant-slide-"])');
    await menu.getByRole('menuitem', { name: /New agent/ }).click();
    await dialog.waitFor();
  };
  try {
    await openDialog();
  } catch (error) {
    const snapshot = await page
      .locator('[role="dialog"] .ant-modal-title:visible')
      .evaluateAll((titles) => ({
        dialogTitles: titles.slice(0, 5).map((title) => title.textContent.slice(0, 100)),
        lastClick: window.lastForkClick ?? null,
      }))
      .catch(() => null);
    console.error(
      'First desktop openDialog failed',
      JSON.stringify({ pageErrors, clientErrors, snapshot }),
    );
    throw error;
  }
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

async function phoneModelDropdown(page, base) {
  await page.route(/\/api\/board(?:\?.*)?$/, async (route) => {
    const response = await route.fetch();
    const board = await response.json();
    board.driver_models = {
      ...(board.driver_models || {}),
      antigravity: {
        default: 'gemini-4-neon-high',
        models: [
          { id: 'gemini-4-neon-high', name: 'Gemini Neon (High)' },
          { id: 'gemini-4-neon-low', name: 'Gemini Neon (Low)' },
          { id: 'gemini-pro-orchestrator-neon', name: 'Orchestrator (Neon)' },
          { id: 'claude-opus-5-5-medium', name: 'Claude Opus 5.5 (Medium)' },
        ],
      },
    };
    board.sessions.implementer = {
      ...board.sessions.implementer,
      driver: 'antigravity',
      agent: 'antigravity',
      model: 'gemini-4-neon-high',
      running: true,
      capabilities: {
        ...(board.sessions.implementer.capabilities || {}),
        set_model: true,
        set_effort: false,
      },
    };
    await route.fulfill({ json: board });
  });
  await page.goto(base + 'sessions/implementer/agents');
  await page
    .getByRole('button', { name: /New agent/i })
    .first()
    .click();
  const dialog = page.getByRole('dialog', { name: 'New agent in implementer' });
  await dialog.waitFor();
  await dialog.getByLabel('Driver').locator('..').locator('..').click();
  await page.locator('.ant-select-item-option').filter({ hasText: 'Antigravity' }).click();
  const dropdown = page.locator('.ant-select-dropdown:visible');
  await dropdown.waitFor({ state: 'hidden' });
  const modelInput = dialog.getByRole('combobox', { name: 'Model' });
  await modelInput.click();
  await modelInput.fill('a');
  await dropdown.waitFor();
  await page.waitForFunction(
    (popup) => popup.getAnimations().every((animation) => animation.playState === 'finished'),
    await dropdown.elementHandle(),
  );
  const checkBounds = async (el, label) => {
    const box = await el.evaluate((node) => {
      const r = node.getBoundingClientRect();
      return {
        left: r.left,
        right: r.right,
        width: r.width,
        vw: node.ownerDocument.documentElement.clientWidth,
      };
    });
    assert.ok(box.left >= 0, `${label} clipped on left: ${JSON.stringify(box)}`);
    assert.ok(box.right <= box.vw, `${label} clipped on right: ${JSON.stringify(box)}`);
  };
  await checkBounds(dropdown, 'Start agent model dropdown');
  await modelInput.fill('gemini-4-hydrogen-high');
  await page.keyboard.press('Escape');
  const overflow = await dialog.evaluate((dlg) => {
    const body = dlg.querySelector('.ant-modal-body');
    const bodyBox = body.getBoundingClientRect();
    const vw = dlg.ownerDocument.documentElement.clientWidth;
    const bad = [];
    for (const el of body.querySelectorAll('.ant-form-item, .ant-select, input, textarea')) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      if (r.left < bodyBox.left - 1 || r.right > bodyBox.right + 1 || r.right > vw) {
        bad.push({
          cls: el.className,
          left: Math.round(r.left),
          right: Math.round(r.right),
          bodyLeft: Math.round(bodyBox.left),
          bodyRight: Math.round(bodyBox.right),
          vw,
        });
      }
    }
    return bad;
  });
  assert.deepEqual(
    overflow,
    [],
    `Start agent modal controls overflowed: ${JSON.stringify(overflow)}`,
  );
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await dialog.waitFor({ state: 'hidden' });

  await page.getByRole('button', { name: 'Actions of implementer', exact: true }).click();
  await page
    .getByRole('button', { name: /Details/i })
    .or(page.getByRole('menuitem', { name: /Details/i }))
    .first()
    .click();
  const details = page.getByRole('dialog', { name: /Details of implementer/i });
  await details.waitFor();
  const headerModel = details.getByRole('combobox', { name: 'Model of implementer' });
  await headerModel.click();
  const detailDropdown = page
    .locator('.ant-select-dropdown:not(.ant-select-dropdown-hidden)')
    .last();
  await detailDropdown.waitFor();
  await checkBounds(detailDropdown, 'ModelEffort plain tap');
  await headerModel.fill('');
  await checkBounds(detailDropdown, 'ModelEffort cleared tap');
  await headerModel.fill('claude-sonnet-4-5-20250929');
  await page.keyboard.press('Escape');
  const detailsOverflow = await details.evaluate((dlg) => {
    const body = dlg.querySelector('.ant-modal-body');
    const bodyBox = body.getBoundingClientRect();
    const vw = dlg.ownerDocument.documentElement.clientWidth;
    const bad = [];
    for (const el of body.querySelectorAll('.flotilla-model-effort, .ant-select, input')) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      if (r.left < bodyBox.left - 1 || r.right > bodyBox.right + 1 || r.right > vw) {
        bad.push({
          cls: el.className,
          left: Math.round(r.left),
          right: Math.round(r.right),
          bodyRight: Math.round(bodyBox.right),
          vw,
        });
      }
    }
    return bad;
  });
  assert.deepEqual(
    detailsOverflow,
    [],
    `Details modal ModelEffort overflowed: ${JSON.stringify(detailsOverflow)}`,
  );
}

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(7500);
    await picker(page, server.base);
    await page.close();
    const phone = await browser.newPage({ viewport: { width: 390, height: 844 } });
    phone.setDefaultTimeout(7500);
    await phoneModelDropdown(phone, server.base);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
