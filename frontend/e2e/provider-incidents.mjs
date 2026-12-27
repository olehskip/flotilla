import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const heldAt = '2026-12-20T10:01:00.000Z';
const incident = {
  id: 'pi1',
  scope: 'primary',
  status: 'held',
  cause: 'account_hold',
  resets_at: null,
};
const text = 'Provider account primary is on hold. Affected sessions: w1, w2.';
const affected = [
  { id: 'stable-w1', name: 'w1' },
  { id: 'stable-w2', name: 'w2' },
];

async function fixture(page, base) {
  const snapshot = await (await page.request.get(base + 'api/board')).json();
  const posted = [];
  let status = 'held';
  let cursor = 1;

  await page.route('**/api/board*', (route) => {
    const sessions = Object.fromEntries(
      Object.entries(snapshot.sessions).map(([name, row]) => [
        name,
        affected.some((member) => member.name === name)
          ? { ...row, provider_incident: { ...incident, status } }
          : row,
      ]),
    );
    return route.fulfill({ json: { ...snapshot, sessions } });
  });

  await page.route('**/api/telegram', (route) =>
    route.fulfill({
      json: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null },
    }),
  );
  await page.route('**/api/user-alerts*', (route) => {
    const url = new URL(route.request().url());
    const after = url.searchParams.get('after');
    const row = {
      id: 'ua1',
      kind: 'provider_incident',
      session: null,
      session_id: null,
      text,
      ts: heldAt,
      seen_ts: null,
      resolved_ts: null,
      data: {
        incident_id: incident.id,
        hold_generation: 1,
        scope: incident.scope,
        status,
        cause: incident.cause,
        resets_at: null,
        affected_sessions: affected,
      },
    };
    return route.fulfill({
      json: after === null ? [row] : { items: Number(after) < cursor ? [row] : [], cursor },
    });
  });
  await page.route('**/api/provider-incidents/pi1/recover', (route) => {
    posted.push({ method: route.request().method(), payload: route.request().postDataJSON() });
    status = 'recovering';
    cursor += 1;
    return route.fulfill({ json: { id: incident.id, status } });
  });
  return posted;
}

async function action(locator, phone) {
  if (phone) await locator.tap();
  else await locator.click();
}

async function verify(page, base, phone) {
  const posted = await fixture(page, base);
  await page.goto(base + 'sessions', { waitUntil: 'domcontentloaded' });

  const notifications = page.getByRole('button', { name: /^Notifications/ }).first();
  await action(notifications, phone);
  const drawer = page.getByRole('dialog').last();
  await drawer.waitFor();
  await action(drawer.getByText(text, { exact: true }).first(), phone);
  const details = page.getByRole('dialog').last();
  const resume = details.getByRole('button', { name: 'Resume queued work', exact: true });
  await resume.waitFor();
  await details
    .getByText(/provider incident/i)
    .first()
    .waitFor();
  const detailsText = (await details.innerText()).toLowerCase();
  for (const word of ['primary', 'w1', 'w2', 'hold']) {
    assert.match(detailsText, new RegExp(`\\b${word}\\b`));
  }
  await action(resume, phone);
  assert.deepEqual(posted, [], 'Showing the confirmation must not recover the incident');
  const confirm = page
    .getByRole('button', { name: /^(Confirm|OK|Resume(?: queued work)?)$/i })
    .last();
  const recovered = page.waitForResponse('**/api/provider-incidents/pi1/recover');
  await action(confirm, phone);
  await recovered;
  assert.deepEqual(posted, [{ method: 'POST', payload: { confirmed: true, hold_generation: 1 } }]);
}

const [cacheDir, profile] = process.argv.slice(2);
process.env.FLOTILLA_MOCK = '1';
const server = await createServer({
  cacheDir,
  logLevel: 'error',
  server: { host: '127.0.0.1', port: 0 },
});

try {
  await server.listen();
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const phone = profile === 'phone';
    const page = await browser.newPage({
      viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      hasTouch: phone,
      isMobile: phone,
    });
    try {
      page.setDefaultTimeout(15000);
      await verify(page, server.resolvedUrls.local[0], phone);
    } finally {
      await page.unrouteAll({ behavior: 'wait' });
      await page.close();
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
