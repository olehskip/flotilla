import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const literal =
  '<img src="/inspector-canary"><a href="/inspector-canary">click</a><script>window.injected=true</script>';
const cwd = '/workspace/researcher';

function preview(path, text) {
  const bytes = Buffer.byteLength(text);
  const tokens = Math.ceil(bytes / 4);
  return {
    path,
    source: 'disk',
    status: 'available',
    harness: null,
    bytes,
    tokens,
    sections: [{ text, bytes, tokens }],
  };
}

process.env.FLOTILLA_MOCK = '1';
const server = await createServer({
  cacheDir: process.argv[2],
  logLevel: 'error',
  server: { host: '127.0.0.1', port: 0 },
});
try {
  await server.listen();
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(7500);
    const requests = [];
    page.on('request', (request) => {
      if (request.url().endsWith('/inspector-canary')) requests.push(request.url());
    });
    await page.route('**/api/sessions/researcher/inspector', (route) =>
      route.fulfill({
        json: {
          name: 'researcher',
          delegate: null,
          cwd,
          driver: 'claude',
          model: null,
          effort: null,
          access: null,
          channel: 'system',
          shims: { rtk: true },
          mcp: ['flotilla'],
          policy: {
            guardrails: 'observe',
            auto_reload: true,
            auto_continue: true,
            continue_week_left_pct: 20,
            delegate_agy: true,
          },
          prompt: preview('/state/prompts/researcher.md', '# Contract\nprompt ' + literal),
          instructions: [
            { ...preview(cwd + '/AGENTS.md', 'instruction ' + literal), harness: 'current' },
          ],
        },
      }),
    );
    await page.goto(server.resolvedUrls.local[0] + 'sessions/researcher/chat');
    await page.getByRole('button', { name: 'Actions of researcher', exact: true }).click();
    await page.getByRole('menuitem', { name: /Settings…/ }).waitFor();
    const action = page.getByText(/Harness\s*\/\s*Prompt/i);
    assert.equal(await action.count(), 1, 'Expected Harness / Prompt in the session menu');
    await action.click();
    const dialog = page.getByRole('dialog');
    await dialog.waitFor();
    for (const [label, prefix] of [
      [/Contract/, 'prompt '],
      [/AGENTS\.md/, 'instruction '],
    ]) {
      const text = dialog.getByText(prefix + literal, { exact: false });
      if (!(await text.isVisible())) await dialog.getByText(label).first().click();
      await text.waitFor();
    }
    assert.equal(await dialog.locator('a[href="/inspector-canary"], img, script').count(), 0);
    assert.equal(await dialog.getByRole('button', { name: /^(Edit|Send|Reload)$/i }).count(), 0);
    for (const label of [
      'Current policy',
      'Launch channel',
      'MCP servers supplied',
      'Harness load',
    ]) {
      assert.equal(await dialog.getByText(label, { exact: true }).count(), 0, label);
    }
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: 'Actions of researcher', exact: true }).click();
    await page.getByRole('menuitem', { name: /Settings…/ }).click();
    const settings = page.getByRole('dialog', { name: 'Session settings for researcher' });
    await settings.getByText('Runtime information', { exact: true }).waitFor();
    for (const value of ['system', 'flotilla', 'rtk on', 'current']) {
      await settings.getByText(value, { exact: true }).waitFor();
    }
    for (const label of [
      'Current policy',
      'Flotilla prompt',
      'External instructions · current disk files',
    ]) {
      assert.equal(await settings.getByText(label, { exact: true }).count(), 0, label);
    }
    assert.deepEqual(requests, []);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
