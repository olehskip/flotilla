import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const start = {
  key: 'manager_start_session',
  label: /start sessions/i,
  endpoint: '/api/sessions/manager/manager-start-session-settings',
};
const peers = {
  key: 'manager_edit_peers',
  label: /edit managed peers/i,
  endpoint: '/api/sessions/manager/manager-edit-peers-settings',
};
const managerId = 'manager-fixture-stable-id';
const worker = 'researcher';
const renamed = 'renamed-manager';
const postedAt = '2026-12-24T11:00:00.000Z';
const resolvedAt = '2026-12-24T11:01:00.000Z';

function policyControl(scope, policy) {
  return scope.getByLabel(policy.label);
}

function modeChoice(mode) {
  return { name: mode === 'Inherit' ? /^Inherit(?: \([^)]+\))?$/ : mode, exact: true };
}

async function expectMode(control, mode) {
  const radio = control.getByRole('radio', modeChoice(mode));
  if (await radio.count()) {
    assert.equal(await radio.isChecked(), true, mode);
  } else {
    await control.locator('..').getByText(modeChoice(mode).name, { exact: true }).waitFor();
  }
}

async function setMode(page, control, mode) {
  const radio = control.getByRole('radio', modeChoice(mode));
  if (await radio.count()) {
    await radio.check();
  } else {
    await control.click();
    await page
      .locator('.ant-select-dropdown:visible, [role=listbox]:visible')
      .getByText(modeChoice(mode).name, { exact: true })
      .first()
      .click();
  }
}

function button(scope, name) {
  return scope.getByRole('button', { name, exact: true });
}

async function settingsDialog(page, name) {
  await button(page, 'Actions of ' + name).click();
  await page
    .locator('.ant-dropdown:not([class*="ant-slide-"])')
    .getByRole('menuitem', { name: /Settings…/ })
    .or(page.getByRole('button', { name: /Settings…/ }))
    .click();
  const dialog = page.getByRole('dialog', { name: 'Session settings for ' + name });
  await dialog.waitFor();
  return dialog;
}

async function policyFixtures(page, base) {
  const [board, defaults] = await Promise.all(
    ['board', 'settings'].map(async (path) =>
      (await page.request.get(base + 'api/' + path)).json(),
    ),
  );
  const settings = { ...defaults, [start.key]: 'off', [peers.key]: 'off' };
  const overrides = { [start.key]: null, [peers.key]: null };
  const changes = [];
  await page.route('**/api/settings', async (route) => {
    if (route.request().method() === 'POST') {
      const values = route.request().postDataJSON();
      changes.push(values);
      Object.assign(settings, values);
    }
    await route.fulfill({ json: settings });
  });
  await page.route('**/api/board', (route) =>
    route.fulfill({
      json: {
        ...board,
        settings,
        sessions: {
          ...board.sessions,
          manager: { ...board.sessions.manager, id: managerId, ...overrides },
        },
      },
    }),
  );
  for (const policy of [start, peers]) {
    await page.route('**' + policy.endpoint, async (route) => {
      const request = route.request();
      assert.equal(request.method(), 'POST');
      const values = request.postDataJSON();
      overrides[policy.key] = values[policy.key];
      await route.fulfill({ json: { [policy.key]: overrides[policy.key] } });
    });
  }
  return changes;
}

async function checkDefaults(page, base) {
  const changes = await policyFixtures(page, base);
  await page.goto(base + 'settings');
  const startMode = policyControl(page, start);
  const peerMode = policyControl(page, peers);
  await page.getByRole('tab', { name: 'Managers' }).click();
  await startMode.waitFor();
  await peerMode.waitFor();
  await expectMode(startMode, 'Off');
  await expectMode(peerMode, 'Off');
  for (const [control, policy, mode] of [
    [startMode, start, 'Ask'],
    [peerMode, peers, 'On'],
  ]) {
    const [response] = await Promise.all([
      page.waitForResponse(
        (event) => event.url().endsWith('/api/settings') && event.request().method() === 'POST',
      ),
      setMode(page, control, mode),
    ]);
    assert.ok(response.ok());
    assert.deepEqual(response.request().postDataJSON(), { [policy.key]: mode.toLowerCase() });
    await response.finished();
    await page.reload();
    await page.getByRole('tab', { name: 'Managers' }).click();
    await control.waitFor();
    await expectMode(control, mode);
  }
  assert.deepEqual(changes, [{ [start.key]: 'ask' }, { [peers.key]: 'on' }]);
  await expectMode(startMode, 'Ask');
  await expectMode(peerMode, 'On');
}

async function checkOverrides(page, base) {
  await policyFixtures(page, base);
  await page.goto(base + 'sessions/manager/chat');
  let dialog = await settingsDialog(page, 'manager');
  const expectOverride = async (policy, value, label) => {
    const control = policyControl(dialog, policy);
    await control.waitFor();
    const [response] = await Promise.all([
      page.waitForResponse(
        (event) => event.url().endsWith(policy.endpoint) && event.request().method() === 'POST',
      ),
      (async () => {
        await setMode(page, control, label);
        const save = button(dialog, 'Save');
        if ((await save.isVisible()) && (await save.isEnabled())) await save.click();
      })(),
    ]);
    assert.ok(response.ok());
    assert.deepEqual(response.request().postDataJSON(), { [policy.key]: value });
  };

  await policyControl(dialog, start).waitFor();
  await policyControl(dialog, peers).waitFor();
  await expectOverride(start, 'ask', 'Ask');
  await page.reload();
  dialog = await settingsDialog(page, 'manager');
  await expectMode(policyControl(dialog, start), 'Ask');
  await expectOverride(peers, 'on', 'On');
  await page.reload();
  dialog = await settingsDialog(page, 'manager');
  await expectMode(policyControl(dialog, start), 'Ask');
  await expectMode(policyControl(dialog, peers), 'On');
  await expectOverride(start, null, 'Inherit');
  await page.reload();
  dialog = await settingsDialog(page, 'manager');
  await expectMode(policyControl(dialog, start), 'Inherit');
  await expectMode(policyControl(dialog, peers), 'On');
  await page.goto(base + 'sessions/' + worker + '/chat');
  dialog = await settingsDialog(page, worker);
  assert.equal(await policyControl(dialog, start).count(), 0);
  assert.equal(await policyControl(dialog, peers).count(), 0);
}

async function checkApprovals(page, base) {
  const requests = [
    {
      kind: 'session_start',
      text: 'Start request for release-auditor',
      decision: 'allow',
      status: 'started',
      data: {
        name: 'release-auditor',
        driver: 'codex',
        model: 'gpt-5.4-mini',
        effort: 'high',
        dir: '/fixture/checkout',
        repo: '/fixture/repository',
        base: 'release',
        summary: 'Audit the release notes.',
        speaks_to: ['release-owner'],
        workspace: 'Release QA',
        prompt_preview: 'Check the release checklist.',
      },
    },
    {
      kind: 'peer_graph',
      text: 'Remove the pair between audit-a and audit-b',
      decision: 'deny',
      status: 'denied',
      data: { a: 'audit-a', b: 'audit-b', action: 'remove' },
    },
  ];
  const pending = requests.map((request, index) => {
    const requestId = 'approval-' + index;
    return {
      id: 'manager-alert-' + index,
      kind: request.kind,
      session: 'manager',
      session_id: managerId,
      text: request.text,
      ts: postedAt,
      seen_ts: null,
      resolved_ts: null,
      data: { request_id: requestId, status: 'pending_approval', ...request.data },
    };
  });
  const posts = [];
  let cursor = 1;
  await page.route('**/api/user-alerts*', (route) => {
    const after = new URL(route.request().url()).searchParams.get('after');
    return route.fulfill({
      json: after === null ? pending : { items: Number(after) < cursor ? pending : [], cursor },
    });
  });
  for (const [index, request] of requests.entries()) {
    const alert = pending[index];
    await page.route(
      '**/api/session-start-requests/' + alert.data.request_id + '/decision',
      (route) => {
        const body = route.request().postDataJSON();
        posts.push({ method: route.request().method(), id: alert.data.request_id, body });
        if (body.decision !== request.decision) {
          return route.fulfill({ status: 422, json: { detail: 'Unexpected decision' } });
        }
        alert.data.status = request.status;
        alert.resolved_ts = resolvedAt;
        cursor += 1;
        return route.fulfill({
          json: {
            request_id: alert.data.request_id,
            status: request.decision === 'allow' ? 'starting' : 'denied',
          },
        });
      },
    );
  }

  for (const [index, request] of requests.entries()) {
    await page.goto(base + (index === 0 ? 'sessions/manager/chat' : 'sessions'));
    let scope;
    if (index === 0) {
      scope = page.locator('.flotilla-chat');
    } else {
      await page
        .getByRole('button', { name: /^Notifications/ })
        .first()
        .click();
      scope = page.getByRole('dialog').last();
    }
    const marker = request.kind === 'session_start' ? request.data.name : /audit-a.*audit-b/;
    const label = scope.getByText(marker, { exact: true });
    await label.waitFor();
    assert.equal(posts.length, index, 'Opening notifications or chat cannot apply an approval');
    const details = label.locator('xpath=ancestor::div[.//button[normalize-space(.)="Allow"]][1]');
    await button(details, 'Allow').waitFor();
    await button(details, 'Deny').waitFor();
    const shown = (await details.innerText()).toLowerCase();
    for (const value of [...Object.values(request.data).flat()]) {
      assert.ok(shown.includes(value.toLowerCase()), 'Approval must show ' + value);
    }
    const action = button(details, request.decision === 'allow' ? 'Allow' : 'Deny');
    const [response] = await Promise.all([
      page.waitForResponse((event) => event.url().includes('/session-start-requests/')),
      action.click(),
    ]);
    assert.ok(response.ok());
    if (index === 0) {
      await details.waitFor({ state: 'detached' });
    }
  }
  assert.deepEqual(
    posts,
    requests.map((request, index) => ({
      method: 'POST',
      id: 'approval-' + index,
      body: { decision: request.decision },
    })),
  );
}

async function checkProvenance(page, base) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  const manager = snapshot.sessions.manager;
  const workerRow = snapshot.sessions[worker];
  const startedBy = { session_id: managerId, session_name: 'manager', mode: 'ask' };
  let originalPresent = true;
  await page.route('**/api/board', (route) =>
    route.fulfill({
      json: {
        ...snapshot,
        sessions: {
          ...snapshot.sessions,
          manager: { ...manager, id: 'replacement-stable-id' },
          ...(originalPresent ? { [renamed]: { ...manager, id: managerId } } : {}),
          [worker]: { ...workerRow, role: 'worker', started_by: startedBy },
        },
      },
    }),
  );
  await page.goto(base + 'sessions/' + worker + '/chat');
  await button(page, 'Actions of ' + worker).waitFor();
  const details = button(page, 'Details');
  if ((await details.isVisible()) && (await details.getAttribute('aria-pressed')) !== 'true') {
    await details.click();
  }
  const header = page.getByText(/started by/i).first();
  await header.waitFor();
  const assertCurrentLink = async (scope) => {
    const label = scope.getByText(/started by/i).first();
    await label.waitFor();
    const link = label.locator('..').getByRole('link', { name: renamed, exact: true });
    await link.waitFor();
    assert.match(await link.getAttribute('href'), /^\/sessions\/renamed-manager(?:\/|$)/);
  };
  await assertCurrentLink(page);
  let dialog = await settingsDialog(page, worker);
  await assertCurrentLink(dialog);

  await page.goto(base + 'sessions/' + worker + '/overview');
  await page.getByText('Overview', { exact: true }).filter({ visible: true }).first().waitFor();
  const visibleProvenance = page.getByText(/started by/i).filter({ visible: true });
  await visibleProvenance.nth(1).waitFor();
  const overviewLink = visibleProvenance
    .last()
    .locator(`xpath=ancestor::*[.//a[normalize-space(.)="${renamed}"]][1]`)
    .getByRole('link', { name: renamed, exact: true });
  assert.match(await overviewLink.getAttribute('href'), /^\/sessions\/renamed-manager(?:\/|$)/);

  originalPresent = false;
  await page.goto(base + 'sessions/' + worker + '/chat');
  dialog = await settingsDialog(page, worker);
  const historical = dialog.getByText(/started by/i).first();
  await historical.waitFor();
  const row = historical.locator('..');
  assert.match(await row.innerText(), /\bmanager\b/);
  assert.equal(await row.getByRole('link', { name: 'manager', exact: true }).count(), 0);
}

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const phone = process.argv[2] === 'phone';
    const failures = [];
    for (const verify of [checkDefaults, checkOverrides, checkApprovals, checkProvenance]) {
      const page = await browser.newPage({
        viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
        hasTouch: phone,
        isMobile: phone,
      });
      page.setDefaultTimeout(7500);
      try {
        await verify(page, server.base);
      } catch (error) {
        failures.push(new Error(verify.name, { cause: error }));
      } finally {
        await page.unrouteAll({ behavior: 'wait' });
        await page.close();
      }
    }
    if (failures.length)
      throw new AggregateError(failures, 'Manager policy and approval browser checks');
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
