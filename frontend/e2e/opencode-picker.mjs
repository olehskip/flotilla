import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const trial = process.argv[3] === 'trial';
const folder = trial ? '/tmp/opencode-trial' : '/tmp/custom-checkout';
// The board reads the trial folder at compile time, including its absence in the generic build.
process.env.FLOTILLA_MOCK = '1';
if (trial) process.env.VITE_FLOTILLA_OPENCODE_TRIAL_DIR = folder;
else delete process.env.VITE_FLOTILLA_OPENCODE_TRIAL_DIR;

const server = await createServer({
  cacheDir: process.argv[2],
  logLevel: 'error',
  server: { host: '127.0.0.1', port: 0 },
});

async function launchFromBoard(browser, base, capabilities, openCode) {
  const page = await browser.newPage();
  page.setDefaultTimeout(15000);
  const requests = [];
  const name = openCode ? 'deepseek-test' : 'claude-test';
  try {
    await page.route('**/api/board', async (route) => {
      const response = await route.fetch();
      const board = await response.json();
      delete board.driver_capabilities;
      if (capabilities !== undefined) board.driver_capabilities = capabilities;
      await route.fulfill({ response, json: board });
    });
    await page.route('**/api/sessions', async (route) => {
      if (route.request().method() !== 'POST') return route.fallback();
      requests.push(route.request().postDataJSON());
      await route.fulfill({ json: [{ name, ok: true, message: 'Started test session' }] });
    });
    await page.goto(base + 'sessions');
    await page.getByRole('button', { name: /New sessions$/i }).press('Enter');
    const dialog = page.getByRole('dialog', { name: 'New sessions' });
    await dialog.getByLabel('Name', { exact: true }).fill(name);
    const driverControl = dialog.getByLabel('Driver', { exact: true });
    const dropdown = page.locator('.ant-select-dropdown:visible');
    const options = dropdown.locator('.ant-select-item-option');
    const active = dropdown.locator('.ant-select-item-option-active');
    const openDrivers = async () => {
      await driverControl.press('ArrowDown');
      await dropdown
        .locator('.ant-select-item-option-selected.ant-select-item-option-active')
        .waitFor();
      await page.waitForFunction(
        (popup) => popup.getAnimations().every((animation) => animation.playState === 'finished'),
        await dropdown.elementHandle(),
      );
    };
    const choose = async (label) => {
      const labels = await options.allTextContents();
      for (let step = 0; step < labels.length; step++) {
        const current = await active.textContent();
        if (label.test(current)) break;
        const previous = labels.at(labels.indexOf(current) - 1);
        await driverControl.press(label.test(previous) ? 'ArrowUp' : 'ArrowDown');
        await active.filter({ hasText: current }).waitFor({ state: 'hidden' });
      }
      assert.match(await active.innerText(), label);
      await driverControl.press('Enter');
      await dropdown.waitFor({ state: 'hidden' });
      await driverControl.locator('..').filter({ hasText: label }).waitFor();
    };
    await openDrivers();
    for (const driver of ['claude', 'antigravity', 'codex']) {
      await options.filter({ hasText: new RegExp('^' + driver + '$', 'i') }).waitFor();
    }
    const option = options.filter({ hasText: /^OpenCode$/ });
    assert.equal(await option.count(), openCode ? 1 : 0, 'OpenCode requires its board capability');
    if (openCode) {
      await choose(/^OpenCode$/);
      assert.equal(await dialog.getByLabel('Model', { exact: true }).count(), 0);
      assert.equal(await dialog.getByLabel('Effort', { exact: true }).count(), 0);
      const input = dialog.getByLabel('Folder', { exact: true });
      assert.equal(await input.inputValue(), trial ? folder : '');
      if (trial) {
        const select = async (label) => {
          await openDrivers();
          await choose(label);
        };
        await select(/^claude$/i);
        assert.equal(
          await input.inputValue(),
          '',
          'The OpenCode trial default belongs to OpenCode',
        );
        await select(/^OpenCode$/);
        assert.equal(await input.inputValue(), folder);
        await input.fill('/tmp/user-folder');
        await select(/^codex$/i);
        assert.equal(await input.inputValue(), '/tmp/user-folder');
        await select(/^OpenCode$/);
        assert.equal(await input.inputValue(), '/tmp/user-folder');
      }
      await input.fill(folder);
    } else {
      await choose(/^claude$/i);
      assert.equal(await dialog.getByLabel('Model', { exact: true }).inputValue(), 'opus');
    }

    await dialog.getByRole('button', { name: /^Start\b/ }).click();
    await page.waitForURL(new RegExp('/sessions/' + name + '(?:/chat)?(?:[?#].*)?$'));
    assert.deepEqual(requests, [
      {
        sessions: [
          {
            name,
            driver: openCode ? 'opencode' : 'claude',
            role: 'worker',
            speaks_to: [],
            ...(openCode ? { dir: folder } : { model: 'opus' }),
          },
        ],
      },
    ]);
  } finally {
    await page.unrouteAll({ behavior: 'wait' });
    await page.close();
  }
}

try {
  await server.listen();
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const base = server.resolvedUrls.local[0];
    const launches = [launchFromBoard(browser, base, { opencode: { streaming: true } }, true)];
    if (!trial) {
      launches.push(launchFromBoard(browser, base, undefined, false));
    }
    const results = await Promise.allSettled(launches);
    for (const result of results) {
      if (result.status === 'rejected') throw result.reason;
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
