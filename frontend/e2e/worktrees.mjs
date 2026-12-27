import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const common = {
  repo: '/tmp/worktree-source',
  parent_session_id: null,
  dirty_count: 0,
  ahead: null,
  behind: null,
  merged: null,
  conflicts: null,
  stale: false,
};
const managed = {
  ...common,
  id: 'managed-test',
  path: '/tmp/managed-test',
  branch: 'flotilla/managed-test',
  base: 'main',
  base_commit: 'a'.repeat(40),
  created_ts: '2026-01-01T00:00:00.000Z',
  kind: 'session',
  owner: 'alpha',
  owner_session_id: 'owner-test',
  managed: true,
  active: false,
  ahead: 0,
  behind: 0,
  merged: true,
};
const active = {
  ...managed,
  id: 'active-test',
  branch: 'flotilla/active-test',
  path: '/tmp/active-test',
  active: true,
};
const stale = {
  ...managed,
  id: 'stale-managed-test',
  path: '/tmp/stale-managed-test',
  branch: 'flotilla/stale-managed-test',
  stale: true,
};
const external = {
  ...common,
  id: 'external-test',
  path: '/tmp/external-test',
  branch: 'external-test',
  managed: false,
  owner: null,
  owner_session_id: null,
  active: false,
  stale: true,
};

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(10000);
    const mutations = [];
    let rows = [managed, active, stale, external];
    await page.route(/\/api\/worktrees(?:[/?]|$)/, async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.method() === 'GET') {
        return route.fulfill({ json: { worktrees: rows } });
      }
      mutations.push([request.method(), url.pathname, url.search, request.postDataJSON()]);
      rows = rows.filter((entry) => entry.id !== stale.id);
      return route.fulfill({
        json: { removed: [{ id: stale.id, path: stale.path, branch: stale.branch }], refused: [] },
      });
    });
    await page.goto(server.base + 'sessions');
    const navigation = page
      .getByRole('link', { name: 'Worktrees', exact: true })
      .or(page.getByRole('button', { name: 'Worktrees', exact: true }))
      .or(page.getByText('Worktrees', { exact: true }));
    await navigation.filter({ visible: true }).first().click();
    await page.waitForURL(/\/worktrees(?:[/?#]|$)/);

    const row = (branch) => page.getByRole('row').filter({ hasText: branch });
    await row(managed.branch).waitFor();
    await row(active.branch).waitFor();
    await row(external.branch).waitFor();
    const remove = (entry) => row(entry.branch).getByRole('button', { name: /remove/i });
    assert.equal(await remove(managed).count(), 1);
    assert.equal(await remove(active).count(), 0);
    assert.equal(await remove(external).count(), 0);
    await row(stale.branch).getByText('Stale', { exact: true }).waitFor();
    await row(external.branch).getByText('Stale', { exact: true }).waitFor();
    assert.deepEqual(mutations, []);

    await page.getByRole('button', { name: 'Prune', exact: true }).click();
    const confirmation = page
      .getByRole('dialog')
      .or(page.getByRole('alertdialog'))
      .filter({ hasText: 'Prune stale worktrees?' });
    await confirmation.waitFor();
    assert.deepEqual(mutations, []);
    const pruned = page.waitForResponse(
      (response) =>
        response.request().method() === 'POST' &&
        new URL(response.url()).pathname === '/api/worktrees/prune',
    );
    await confirmation.getByRole('button', { name: 'Prune', exact: true }).click();
    await pruned;
    assert.deepEqual(mutations, [['POST', '/api/worktrees/prune', '', {}]]);
    await row(stale.branch).waitFor({ state: 'hidden' });
    await row(external.branch).waitFor();
    assert.equal(await remove(external).count(), 0);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
