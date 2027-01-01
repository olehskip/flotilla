/* global document, window, requestAnimationFrame */
import assert from 'node:assert/strict';
import { startBrowserPreview } from './browser-preview.mjs';
import { liveStream } from './live-stream.mjs';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

const api = '/api/sessions/w1';
const stamp = () => new Date().toISOString();
const message = (kind, text) => ({ kind, text, ts: stamp() });
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const composer = (page) => page.locator('.flotilla-chat-composer textarea:visible');
const user = '.flotilla-chat-user';
const pending = '.flotilla-chat-pending';

async function fixture(page, base, run) {
  // Intercepted sends skip the shared mock server’s draft clear between cases.
  await page.request.put(new URL(api + '/draft', base).href, {
    data: { text: '' },
    failOnStatusCode: true,
  });
  const stream = await liveStream(page);
  const connected = page.waitForResponse((response) => response.url().endsWith(api + '/live'));
  const state = {
    items: [message('assistant', 'Ready here')],
    queue: [],
    reads: [],
    queues: [],
    stream,
    opens: 0,
  };
  page.on('request', (request) => {
    if (request.url().endsWith(api + '/live')) state.opens++;
  });
  await page.route('**' + api + '/chat?*', async (route) => {
    const after = new URL(route.request().url()).searchParams.get('after');
    state.reads.push({ at: performance.now(), after });
    const from = Number(after);
    const json = {
      items: state.items.slice(from),
      from,
      cursor: String(state.items.length),
      session_id: state.session?.session_id ?? '2b1f6a0e-5d4c-4b8a-9c7e-1f2a3b4c5d6e',
    };
    state.captured?.resolve();
    await state.hold;
    await route.fulfill({ json });
  });
  await page.route('**' + api + '/queue', (route) => {
    state.queues.push(performance.now());
    return route.fulfill({ json: state.queue });
  });
  if (run === switched) {
    const board = await (await page.request.get(base + 'api/board')).json();
    state.session = board.sessions.w1;
    Object.assign(state.session, { driver: 'antigravity', agent: 'antigravity', activity: null });
    state.items = Array.from({ length: 26 }, (_, n) => message('assistant', 'History ' + n));
    state.items.push(message('assistant', 'Old reply'));
    await page.addInitScript(() => {
      document.addEventListener('DOMContentLoaded', () => {
        const style = document.createElement('style');
        style.textContent = '[data-chat-block="0"] { min-height: 800px }';
        document.head.append(style);
      });
    });
    await page.route('**/api/board', (route) => route.fulfill({ json: board }));
    await page.route('**/api/secret-requests*', (route) => route.fulfill({ json: [] }));
  }
  await page.goto(base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
  await page.getByText(state.items[0].text, { exact: true }).first().waitFor();
  await connected;
  return state;
}
async function submit(page, text = 'hello') {
  const request = page.waitForRequest('**' + api + '/send');
  if (text) await composer(page).fill(text);
  await composer(page).press('Enter');
  await request;
}

async function sample(page) {
  await page.evaluate((selector) => {
    const frames = (window.framesSeen = []);
    function capture() {
      const count = [...document.querySelectorAll(selector)].filter(
        (node) => node.getClientRects().length,
      ).length;
      if (count !== frames.at(-1)?.count) frames.push({ count, at: performance.now() });
      requestAnimationFrame(capture);
    }
    document.addEventListener(
      'keydown',
      (event) => {
        if (event.key === 'Enter') requestAnimationFrame(capture);
      },
      { once: true },
    );
  }, user);
}

async function checkFrames(page, report) {
  await wait(80);
  const frames = await page.evaluate(() => window.framesSeen);
  report.frames = frames.map((frame) => frame.count);
  report.gapMs = Math.round(
    frames.reduce(
      (sum, frame, i) => sum + (frame.count === 0 ? (frames[i + 1]?.at ?? frame.at) - frame.at : 0),
      0,
    ),
  );
  assert.deepEqual(report.frames, [1]);
}

/** D1, D4, D8. Hold the POST and let the next queue poll drain it before the transcript catches up. */
async function handoff(page, state, report) {
  const gate = Promise.withResolvers();
  await page.route('**' + api + '/send', async (route) => {
    await gate.promise;
    await route.fulfill({ json: { id: 'q1', state: 'queued' } });
  });
  await sample(page);
  await submit(page);
  await page.locator(pending).waitFor();
  state.queue = [
    { id: 'q1', state: 'queued', text: 'hello', ts: stamp(), sent_ts: null, reason: null },
  ];
  const accepted = performance.now();
  const queued = page.waitForResponse('**' + api + '/queue');
  gate.resolve();
  await queued;
  await wait(300);
  const drained = page.waitForResponse('**' + api + '/queue');
  state.queue = [];
  await drained;
  const drain = state.queues.at(-1);
  await wait(350);
  state.items.push(message('user', 'hello'));
  const arrival = performance.now();
  state.stream({ type: 'refresh' });
  await page.locator(user + ':not(' + pending + ')').waitFor();
  report.acceptToQueue = Math.round(state.queues.find((at) => at >= accepted) - accepted);
  report.acceptToChat = Math.round(state.reads.find((r) => r.at >= accepted).at - accepted);
  report.drainToChat = Math.round(state.reads.find((r) => r.at >= drain).at - drain);
  report.arrivalToChat = Math.round(state.reads.find((r) => r.at >= arrival).at - arrival);
  await checkFrames(page, report);
  assert.ok(report.acceptToQueue < 500 && report.acceptToChat < 500 && report.drainToChat < 350);
}

/** D1, D2. Identical accepted sends without queue rows cannot match old text or an assistant echo. */
async function repeat(page, state) {
  let seq = 0;
  await page.route('**' + api + '/send', (route) =>
    route.fulfill({ json: { id: 'q' + ++seq, state: 'queued' } }),
  );
  state.items.push(message('user', 'hello'));
  state.stream({ type: 'refresh' });
  await page.locator(user).waitFor();
  for (const count of [2, 3]) {
    await submit(page);
    await wait(250);
    assert.equal(await page.locator(user).count(), count);
  }
  for (const kind of ['assistant', 'user', 'user']) {
    state.items.push(message(kind, 'hello'));
    state.stream({ type: 'refresh' });
    await wait(350);
    assert.equal(await page.locator(user).count(), 3);
    assert.equal(
      await page.locator(pending).count(),
      3 - state.items.filter((item) => item.kind === 'user').length,
    );
  }
}

/** D3. A refused send restores the draft and removes its provisional bubble. */
async function failure(page) {
  await page.route('**' + api + '/send', (route) =>
    route.fulfill({ status: 409, json: { detail: 'Send refused' } }),
  );
  await submit(page);
  await page.waitForFunction(
    () => document.querySelector('textarea[aria-label="Text for w1"]').value === 'hello',
  );
  await page.locator(pending).waitFor({ state: 'hidden' });
}

/** D3. Cancellation clears a send and a failed send displays one bubble with its reason. */
async function terminal(page, state) {
  let seq = 0;
  await page.route('**' + api + '/send', (route) => {
    const id = 'q' + ++seq;
    const row = {
      id,
      text: route.request().postDataJSON().text,
      ts: stamp(),
      sent_ts: null,
      reason: null,
      state: 'queued',
    };
    if (seq === 2) Object.assign(row, { state: 'failed', reason: 'Offline fixture' });
    state.queue = [row];
    return route.fulfill({ json: { id, state: 'queued' } });
  });
  await page.route('**' + api + '/queue/q1/cancel', (route) => {
    state.queue[0].state = 'cancelled';
    return route.fulfill({ json: { id: 'q1', state: 'cancelled' } });
  });
  await submit(page);
  await page.getByRole('button', { name: 'Cancel', exact: true }).first().click();
  await page.locator(user).waitFor({ state: 'hidden' });
  await submit(page, 'retry this');
  await page.getByText('Offline fixture', { exact: false }).first().waitFor();
  assert.equal(await page.locator(user).count(), 1);
}

/** D5–D8. Deltas are cheap, bursts coalesce and hints during a pending read get a trailing read. */
async function stream(page, state, report) {
  state.stream({ type: 'status', busy: false, phase: 'idle' });
  for (let i = 0; i < 20; i++) state.stream({ type: 'delta', block: 'text', index: 0, text: 'a' });
  await wait(300);
  assert.equal(state.reads.length, 1);
  const gate = Promise.withResolvers();
  state.captured = Promise.withResolvers();
  state.hold = gate.promise;
  const requested = page.waitForRequest('**' + api + '/chat?*');
  state.items.push(message('assistant', 'First completed'));
  const start = performance.now();
  for (let i = 0; i < 10; i++) state.stream({ type: 'refresh' });
  const request = await requested;
  report.hintToChat = Math.round(performance.now() - start);
  assert.equal(new URL(request.url()).searchParams.get('after'), '1');
  await state.captured.promise;
  state.items.push(message('user', 'Second completed'));
  state.stream({ type: 'refresh' });
  await wait(300);
  assert.equal(state.reads.length, 2);
  gate.resolve();
  await page.getByText('Second completed', { exact: true }).first().waitFor();
  assert.equal(state.reads.length, 3);
  assert.equal(state.reads[2].after, '2');
  assert.equal(state.opens, 1);
  assert.ok(report.hintToChat <= 200);
  for (const busy of [true, false]) {
    const next = page.waitForRequest('**' + api + '/chat?*', { timeout: 850 });
    state.stream({ type: 'status', busy, phase: busy ? 'model' : 'idle' });
    await next;
  }
}

/** D1, D2. Match an image-only transcript item even if it races ahead of the acknowledgement. */
async function image(page, state, report) {
  const pixel = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aL5sAAAAASUVORK5CYII=',
    'base64',
  );
  await page.route('**' + api + '/uploads', (route) =>
    route.fulfill({
      json: { path: '/fixture/shot.png', media_type: 'image/png', bytes: pixel.length },
    }),
  );
  await page.route('**' + api + '/chat/*/images/0*', (route) =>
    route.fulfill({ body: pixel, contentType: 'image/png' }),
  );
  const gate = Promise.withResolvers();
  await page.route('**' + api + '/send', async (route) => {
    await gate.promise;
    await route.fulfill({ json: { id: 'q1', state: 'queued' } });
  });
  await page
    .locator('.flotilla-chat-composer input[type=file]')
    .setInputFiles({ name: 'shot.png', mimeType: 'image/png', buffer: pixel });
  await sample(page);
  await submit(page, '');
  await page.locator(pending).waitFor();
  state.items.push({
    ...message('user', ''),
    images: [{ k: 0, media_type: 'image/png', bytes: pixel.length }],
  });
  state.stream({ type: 'refresh' });
  await page
    .locator(user + ':not(' + pending + ')')
    .first()
    .waitFor();
  await wait(200);
  gate.resolve();
  await checkFrames(page, report);
}

/** D1, D3, D4. Keep following through a switch, a layout shift and a mid-turn send. */
async function switched(page, state) {
  const panel = page.locator('.flotilla-chat-scroll');
  const atEnd = () =>
    page.waitForFunction(() => {
      const node = document.querySelector('.flotilla-chat-scroll');
      return node.scrollTop > 500 && node.scrollHeight - node.clientHeight - node.scrollTop <= 2;
    });
  await atEnd();
  const notice = 'Switched from Antigravity to Codex (gpt-5)';
  const connected = page.waitForResponse('**' + api + '/live', { timeout: 8500 });
  Object.assign(state.session, {
    session_id: 'target',
    driver: 'codex',
    agent: 'codex',
    model: 'gpt-5',
  });
  state.items.push({ ...message('notice', notice), from_driver: 'antigravity', driver: 'codex' });
  const divider = panel.getByRole('separator').filter({ hasText: notice });
  await divider.waitFor({ timeout: 8500 });
  await connected;
  state.stream({ type: 'status', busy: true, phase: 'typing' });
  state.stream({ type: 'delta', block: 'text', index: 0, text: 'Checking history' });
  const live = panel.locator('.flotilla-chat-live');
  await live.filter({ hasText: 'Checking history' }).waitFor();
  await atEnd();

  // An old block contracts as the live bubble expands in the same layout pass.
  await page.addStyleTag({
    content:
      '[data-chat-block="0"] { min-height: 100px } .flotilla-chat-live { min-height: 330px }',
  });
  await page.evaluate(
    () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
  );
  await page.route('**' + api + '/send', async (route) => {
    state.items.push(message('user', route.request().postDataJSON().text));
    await route.fulfill({ json: { id: 'q1', state: 'sent' } });
    state.stream({ type: 'refresh' });
  });
  await submit(page, 'Check the divider');
  await panel.locator(user + ':not(' + pending + ')').waitFor();
  state.stream({ type: 'delta', block: 'text', index: 0, text: ' now' });
  state.stream({ type: 'block_end' });
  state.items.push(message('assistant', 'Checking history now'));
  state.stream({ type: 'refresh' });
  await panel
    .locator('[data-chat-source="assistant"]')
    .filter({ hasText: 'Checking history now' })
    .waitFor();
  await live.filter({ hasText: 'Checking history' }).waitFor({ state: 'hidden' });
  state.items.push(
    message('assistant', 'Reading the transcript'),
    message('assistant', 'Finished'),
  );
  state.session.status = 'idle';
  state.stream({ type: 'status', busy: false, phase: 'idle' });
  for (const reload of [false, true]) {
    if (reload) await page.reload({ waitUntil: 'domcontentloaded' });
    await panel.getByText('Finished', { exact: true }).waitFor();
    await atEnd();
    assert.equal(await panel.locator(user).count(), 1);
    await panel.locator(user).getByText('Check the divider', { exact: true }).waitFor();
    assert.equal(await divider.count(), 1);
    const rows = panel.locator(
      '[data-chat-source="assistant"] :is(.flotilla-md,.flotilla-message-text), [data-chat-block] [role="separator"]',
    );
    assert.deepEqual((await rows.allInnerTexts()).slice(26), [
      'Old reply',
      notice,
      'Checking history now',
      'Reading the transcript',
      'Finished',
    ]);
  }
}

const server = await startBrowserPreview();
const results = {};
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    for (const run of [handoff, repeat, failure, terminal, stream, image, switched]) {
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
      page.setDefaultTimeout(4500);
      const report = (results[run.name] = {});
      try {
        await run(page, await fixture(page, server.base, run), report);
      } catch (error) {
        if (run === switched)
          report.scroll = await page
            .evaluate(() => {
              const node = document.querySelector('.flotilla-chat-scroll');
              if (!node) return null;
              return {
                top: node.scrollTop,
                height: node.scrollHeight,
                viewport: node.clientHeight,
                following: node.dataset.following,
                rows: node.querySelectorAll('[data-chat-block]').length,
              };
            })
            .catch(() => null);
        report.error = String(error.stack);
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
console.log(JSON.stringify(results));
