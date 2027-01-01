/* global window, document, requestAnimationFrame */
import assert from 'node:assert/strict';
import { build } from 'vite';
import { chromiumExecutable, loadPlaywright } from './phone-shake.mjs';

// A memory-only development bundle keeps StrictMode's extra effect cycle.
const [bundle] = await build({
  configFile: false,
  cacheDir: process.argv[2],
  logLevel: 'error',
  define: { 'process.env.NODE_ENV': '"development"' },
  build: {
    write: false,
    minify: false,
    lib: { entry: 'e2e/board-ui-fixture.mjs', name: 'boardProbe', formats: ['iife'] },
  },
});
const script = bundle.output.find((file) => file.type === 'chunk').code;
const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
const results = {};
async function check(name, run) {
  const page = await browser.newPage();
  const timeout = setTimeout(() => page.close(), 10000);
  try {
    await page.route('**/*', (route) =>
      route.fulfill({ contentType: 'text/html', body: '<!doctype html><body></body>' }),
    );
    await page.goto('https://board.invalid/');
    await page.addScriptTag({ content: script });
    await run(page);
    results[name] = 'ok';
  } catch (error) {
    results[name] = error.stack;
  } finally {
    clearTimeout(timeout);
    await page.close();
  }
}

await check('resource', async (page) => {
  const states = await page.evaluate(async () => {
    const { act, mount, ui, read, requests, root } = window;
    mount(ui.useResource);
    const start = () => window.current.load(read);
    const state = () => {
      const { data, error, loading, interrupted, updatedAt } = window.current;
      return [data?.value ?? null, error, loading, interrupted, updatedAt];
    };
    await act(async () => {
      const a = start();
      const b = start();
      Date.now = () => 123456;
      requests[1].resolve({ value: 'B' });
      await b;
      requests[0].resolve({ value: 'A' });
      await a;
    });
    const snapshots = [requests[0].signal.aborted, state()];
    await act(async () => {
      const failure = start();
      requests[2].reject(new Error('offline'));
      await failure;
    });
    let retry;
    await act(() => {
      retry = start();
    });
    snapshots.push(state());
    await act(async () => {
      window.current.update(() => ({ value: 'local' }));
      requests[3].resolve({ value: 'stale' });
      await retry;
    });
    snapshots.push(state());
    await act(async () => {
      const cancelled = start();
      window.current.cancel();
      requests[4].resolve({ value: 'late' });
      await cancelled;
    });
    snapshots.push(
      requests[4].signal.aborted,
      window.current.interrupted,
      window.current.data.value,
    );
    await act(() => window.current.load(async () => ({ value: 'fresh' })));
    snapshots.push(state());
    await act(() =>
      window.current.load(async () => {
        throw new DOMException('abort', 'AbortError');
      }),
    );
    snapshots.push(state());
    await act(async () => {
      const reset = start();
      window.current.reset();
      requests[5].resolve({ value: 'late' });
      await reset;
    });
    snapshots.push(requests[5].signal.aborted, state());
    start();
    root.unmount();
    return [...snapshots, requests[6].signal.aborted];
  });
  assert.deepEqual(states, [
    true,
    ['B', null, false, false, 123456],
    ['B', 'offline', true, false, 123456],
    ['local', 'offline', false, false, 123456],
    true,
    true,
    'local',
    ['fresh', null, false, false, 123456],
    ['fresh', null, false, true, 123456],
    true,
    [null, null, false, false, null],
    true,
  ]);
});

await check('poll', async (page) => {
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
  await page.clock.pauseAt(new Date('2026-01-01T00:00:10Z'));
  await page.evaluate(() => {
    const { mount, ui, read } = window;
    window.options = { intervalMs: 20, timeoutMs: 50, scope: 'alpha' };
    mount(() => ui.usePolling(read, window.options), { strict: true });
  });
  const signals = () => page.evaluate(() => window.requests.map((r) => r.signal.aborted));
  await page.clock.runFor(45);
  assert.deepEqual(await signals(), [false]);
  await page.clock.runFor(10);
  assert.equal((await signals())[0], true);
  await page.evaluate(() => {
    window.current.refresh();
  });
  await page.clock.runFor(1);
  assert.deepEqual(await signals(), [true, false]);
  await page.evaluate(() => window.requests[1].reject(new Error('offline')));
  await page.clock.runFor(30);
  assert.equal((await signals()).length, 2);
  await page.clock.runFor(15);
  assert.equal((await signals()).length, 3);
  await page.evaluate(() => window.requests[2].resolve());
  await page.clock.runFor(25);
  assert.equal((await signals()).length, 4);
  await page.evaluate(() => window.root.unmount());
  assert.equal((await signals()).at(-1), true);
});

await check('ownership', async (page) => {
  const events = await page.evaluate(async () => {
    const { ui, read, requests, h, flushSync, root } = window;
    function Owner({ enabled, scope }) {
      ui.usePolling(read, { enabled, scope, intervalMs: 5000 });
      return null;
    }
    const render = (enabled, scope) => flushSync(() => root.render(h(Owner, { enabled, scope })));
    const visible = (shown) => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: !shown });
      Object.defineProperty(document, 'visibilityState', {
        configurable: true,
        value: shown ? 'visible' : 'hidden',
      });
      document.dispatchEvent(new Event('visibilitychange'));
    };
    const counts = [];
    async function record() {
      await new Promise(requestAnimationFrame);
      counts.push(requests.length);
    }
    render(false, 'A');
    await record();
    visible(false);
    render(true, 'A');
    await record();
    visible(true);
    await record();
    visible(false);
    visible(true);
    await record();
    render(true, 'B');
    await record();
    return [counts, requests.map((r) => r.signal.aborted)];
  });
  assert.deepEqual(events, [
    [0, 0, 1, 1, 2],
    [true, false],
  ]);
});

await check('refresh', async (page) => {
  const state = await page.evaluate(async () => {
    const { mount, ui, read, requests } = window;
    mount(() => ui.usePolling(read, { enabled: false, intervalMs: 5000 }));
    let settled = false;
    const poll = window.current;
    poll.refresh();
    const waiting = poll.settled().then(() => {
      settled = true;
    });
    for (let i = 0; i < 2; i++) {
      await new Promise(requestAnimationFrame);
      poll.refresh();
      requests[i].resolve();
    }
    await new Promise(requestAnimationFrame);
    const before = [settled, requests.map((r) => r.signal.aborted)];
    requests[2].resolve();
    await waiting;
    return [...before, settled];
  });
  assert.deepEqual(state, [false, [true, true, false], true]);
});

await check('status', async (page) => {
  const labels = await page.evaluate(() => {
    const { liveStatusOf } = window.ui;
    const status = (data, error, updatedAt, staleAfterMs) =>
      liveStatusOf(
        {
          mode: 'polling',
          intervalMs: 5000,
          what: 'Cards',
          staleAfterMs,
          resource: { data, error, loading: data === null && !error, updatedAt },
        },
        20000,
      ).label;
    return [
      status(null, null, null),
      status(null, 'offline', null),
      status([], null, 1),
      status([], 'offline', 10000),
      status([], 'offline', 9999),
      status([], 'offline', 19000, 1000),
      status([], 'offline', 18999, 1000),
    ];
  });
  assert.deepEqual(labels, [
    'Loading…',
    'Not loaded',
    'Every 5 s',
    'Update failed',
    'Not updating',
    'Update failed',
    'Not updating',
  ]);
});

await check('snapshot', async (page) => {
  const text = await page.evaluate(() => {
    const { h, ui, root, flushSync, Panel } = window;
    const resource = { data: [], loading: false, error: null, updatedAt: Date.now() };
    flushSync(() =>
      root.render(
        h(
          Panel,
          null,
          h(ui.LiveStatus, { mode: 'snapshot', what: 'Cards', resource }),
          h(ui.ResourceStatus, {
            what: 'cards',
            onRetry: () => {},
            resource: {
              ...resource,
              error: 'offline',
              updatedAt: Date.parse('2026-11-21T10:31:15Z'),
            },
          }),
        ),
      ),
    );
    return document.querySelector('main').innerText;
  });
  assert.match(text, /Updated just now/);
  assert.match(text, /Last successful update\s+2026-11-21 12:31:15/);
});

await check('clock', async (page) => {
  const counts = await page.evaluate(() => {
    const { h, ui, root, flushSync, setInterval, clearInterval } = window;
    const active = new Set();
    window.setInterval = (fn, delay, ...args) => {
      const id = setInterval(fn, delay, ...args);
      if (delay === 1000) active.add(id);
      return id;
    };
    window.clearInterval = (id) => {
      active.delete(id);
      clearInterval(id);
    };
    function Clock() {
      return ui.useNow(1000);
    }
    return [2, 1, 0].map((count) => {
      flushSync(() => root.render(Array.from({ length: count }, (_, key) => h(Clock, { key }))));
      return active.size;
    });
  });
  assert.deepEqual(counts, [1, 1, 0]);
});

await check('retry', async (page) => {
  await page.evaluate(() => {
    const { h, ui, root, flushSync } = window;
    if (!ui.ResourceStatus) throw new Error('Missing #board-ui export ResourceStatus');
    window.retries = 0;
    window.renderStatus = (updatedAt) => {
      const props = {
        what: 'cards',
        intervalMs: 5000,
        resource: { data: [], error: 'offline', loading: false, updatedAt },
        onRetry: () => {
          window.retries++;
        },
      };
      flushSync(() => root.render(h(window.Panel, null, h(ui.ResourceStatus, props))));
    };
    window.renderStatus(Date.now());
  });
  const retry = page.getByRole('button', { name: /retry/i });
  assert.equal(await retry.count(), 0);
  await page.evaluate(() => window.renderStatus(null));
  await retry.focus();
  await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(() => window.retries), 1);
});

await check('actions', async (page) => {
  const result = await page.evaluate(async () => {
    const { mount, ui, read, requests } = window;
    mount(() => [ui.useAction(), ui.useAction()], { panel: true });
    const [a, b] = window.current;
    const options = { name: 'Save', target: 'alpha', success: null, inlineError: true };
    const refresh = Promise.withResolvers();
    const first = a.run('save:alpha', read, { ...options, refresh: () => refresh.promise });
    const duplicate = b.run('save:alpha', read, options);
    const other = b.run('save:beta', read, options);
    await new Promise(requestAnimationFrame);
    const count = requests.length;
    requests.forEach((r) => r.resolve('saved'));
    await new Promise(requestAnimationFrame);
    const pending = window.current[0].pending('save:alpha');
    refresh.resolve();
    const outcomes = await Promise.all([first, duplicate, other]);
    const errors = [409, 500, 408, 502, 504].map(
      (status) => new window.ApiError(status, 'offline'),
    );
    errors.push(
      new TypeError('network'),
      new DOMException('abort', 'AbortError'),
      new DOMException('timeout', 'TimeoutError'),
    );
    const failures = [];
    for (const [index, error] of [...errors, errors[3]].entries()) {
      let reads = 0;
      const outcome = await a.run(
        'save:alpha',
        async () => {
          throw error;
        },
        {
          ...options,
          refresh: async () => {
            reads++;
          },
          ...(index === errors.length ? { classify: () => 'failed' } : {}),
        },
      );
      failures.push([outcome.status, reads]);
    }
    return { count, pending, outcomes, failures };
  });
  assert.deepEqual(result, {
    count: 2,
    pending: true,
    outcomes: [
      { status: 'ok', value: 'saved' },
      { status: 'cancelled' },
      { status: 'ok', value: 'saved' },
    ],
    failures: [['failed', 0], ['failed', 0], ...Array(6).fill(['unknown', 1]), ['failed', 0]],
  });
});

await check('refreshDeadline', async (page) => {
  const outcome = await page.evaluate(async () => {
    const { mount, ui, setTimeout } = window;
    mount(ui.useAction, { panel: true });
    let deadlines = 0;
    window.setTimeout = (fn, delay, ...args) => {
      if (delay === 30000) {
        deadlines++;
        delay = 20;
      }
      return setTimeout(fn, delay, ...args);
    };
    const options = { name: 'Save', target: 'alpha', success: null };
    const first = window.current.run('save:alpha', async () => 42, {
      ...options,
      refresh: () => new Promise(() => {}),
    });
    const result = await Promise.race([
      first,
      new Promise((resolve) => setTimeout(() => resolve('still pending'), 500)),
    ]);
    const pending = window.current.pending('save:alpha');
    const next = await window.current.run('save:alpha', async () => 43, options);
    return { result, pending, next, deadlines };
  });
  assert.deepEqual(outcome, {
    result: { status: 'ok', value: 42 },
    pending: false,
    next: { status: 'ok', value: 43 },
    deadlines: 1,
  });
});

async function openConfirmation(page, background) {
  await page.evaluate((background) => {
    const { mount, ui, read } = window;
    mount(() => [ui.useConfirmAction(), ui.useAction()], { panel: true });
    window.refresh = Promise.withResolvers();
    window.openDialog = () => {
      window.outcome = window.current[0].run({
        key: 'stop:alpha',
        name: 'Stop',
        target: 'alpha',
        title: 'Stop alpha?',
        okText: 'Stop now',
        danger: true,
        background,
        action: read,
        success: null,
        refresh: () => window.refresh.promise,
      });
    };
    window.openDialog();
  }, background);
  await page.getByRole('dialog', { name: 'Stop alpha?', exact: true }).waitFor();
}
await check('confirm', async (page) => {
  await openConfirmation(page, false);
  const cancel = page.getByRole('button', { name: 'Cancel' });
  const submit = page.getByRole('button', { name: 'Stop now' });
  await page.waitForFunction(() => document.activeElement?.textContent.trim() === 'Cancel');
  await page.keyboard.press('Escape');
  assert.equal(await page.evaluate(async () => (await window.outcome).status), 'cancelled');
  await cancel.waitFor({ state: 'hidden' });
  assert.equal(await page.evaluate(() => window.requests.length), 0);
  await page.evaluate(() => window.openDialog());
  await submit.click();
  await page.waitForFunction(() => window.requests.length === 1);
  assert.equal(await cancel.isDisabled(), true);
  await page.keyboard.press('Escape');
  await page.mouse.click(5, 5);
  await page.evaluate(() => window.requests[0].reject(new window.ApiError(409, 'Denied')));
  await page.getByText('Denied', { exact: false }).first().waitFor();
  await cancel.click();
  assert.equal(await page.evaluate(async () => (await window.outcome).status), 'failed');
});
await check('background', async (page) => {
  await openConfirmation(page, true);
  const submit = page.getByRole('button', { name: 'Stop now' });
  await submit.click();
  await submit.waitFor({ state: 'hidden' });
  await page.evaluate(() => {
    window.mount(window.ui.useAction, { panel: true });
    window.requests[0].resolve('stopped');
  });
  const duplicate = await page.evaluate(() =>
    window.current.run('stop:alpha', async () => 'duplicate', { name: 'Stop', target: 'alpha' }),
  );
  assert.deepEqual(duplicate, { status: 'cancelled' });
  await page.evaluate(() => window.refresh.resolve());
  assert.equal(await page.evaluate(async () => (await window.outcome).status), 'ok');
});

await check('query', async (page) => {
  const result = await page.evaluate(async () => {
    const { mount, ui, flushSync } = window;
    let params = new URLSearchParams(
      'tab=mine&sort=name&state=running&state=bad&state=failed&limit=5',
    );
    const listeners = new Set();
    const options = {
      defaults: { q: '', sort: 'activity', state: [], limit: 10 },
      url: {
        read: () => new URLSearchParams(params),
        write: (value) => {
          params = new URLSearchParams(value);
        },
        subscribe: (fn) => {
          listeners.add(fn);
          return () => listeners.delete(fn);
        },
      },
      ignore: ['sort'],
      validate: { state: (value) => ['running', 'failed'].includes(value) },
    };
    mount(() => ui.useTableQuery(options));
    const first = window.current.value;
    flushSync(() => window.current.set({ q: 'beta' }));
    const search = [window.current.value.q, params.get('q'), params.getAll('state')];
    flushSync(() => window.current.reset());
    const cleared = [
      window.current.activeCount,
      params.get('sort'),
      params.get('tab'),
      params.get('q'),
    ];
    params = new URLSearchParams('q=alpha&sort=folder');
    flushSync(() => listeners.forEach((fn) => fn()));
    return [first, search, cleared, window.current.value.q];
  });
  assert.deepEqual(result, [
    { q: '', sort: 'name', state: ['running', 'failed'], limit: 5 },
    ['beta', 'beta', ['running', 'failed']],
    [0, 'name', 'mine', null],
    'alpha',
  ]);
});

await check('popups', async (page) => {
  await page.evaluate(() => {
    const { h, ui, root, flushSync } = window;
    if (!ui.defineEntityKind) throw new Error('Missing #board-ui export defineEntityKind');
    window.events = [];
    function Card({ id, popup }) {
      ui.useActivation(popup, (tab, reason) => window.events.push([id, tab, reason]));
      return h(ui.EntityPopup, {
        title: 'Card ' + id,
        popup,
        tabs: [
          { key: 'general', label: 'General', children: 'Details ' + id },
          { key: 'thread', label: 'Thread', children: 'Messages ' + id },
        ],
      });
    }
    const card = ui.defineEntityKind({
      kind: 'card',
      identity: (id) => [id],
      label: (id) => 'Card ' + id,
      tabs: ['general', 'thread'],
      component: Card,
    });
    const registry = ui.createEntityRegistry([card]);
    flushSync(() =>
      root.render(
        h(
          window.Panel,
          null,
          h(
            ui.EntityPopupProvider,
            { registry },
            h(ui.EntityLink, { to: card.ref('A') }, 'First'),
            h(ui.EntityLink, { to: card.ref('B', { tab: 'thread' }) }, 'Second'),
            h(ui.EntityPopupHost),
          ),
        ),
      ),
    );
  });
  const first = page.getByText('First', { exact: true });
  const second = page.getByText('Second', { exact: true });
  await first.click();
  await page.getByText('Details A').waitFor();
  await page.getByRole('tab', { name: 'General' }).click();
  await second.evaluate((node) => node.click());
  await page.getByText('Messages B').waitFor();
  await page.keyboard.press('Escape');
  await page.getByText('Messages B').waitFor({ state: 'hidden' });
  assert.deepEqual(await page.evaluate(() => window.events.map(([id, tab]) => [id, tab])), [
    ['A', 'general'],
    ['A', 'general'],
    ['B', 'thread'],
    ['A', 'general'],
  ]);
  assert.equal(await page.evaluate(() => window.events[0][2]), 'open');
  await page.keyboard.press('Escape');
  await page.getByText('Details A').waitFor({ state: 'hidden' });
  await page.waitForFunction(() => document.activeElement?.textContent === 'First');
});

await browser.close();
process.stdout.write(JSON.stringify(results));
