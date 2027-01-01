/* global document, requestAnimationFrame, window */
import assert from 'node:assert/strict';
import { mkdirSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { chromiumExecutable, loadPlaywright } from '../e2e/phone-shake.mjs';

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = resolve(SCRIPT_DIR, '..');
const OUTPUT_DIR = resolve(FRONTEND_DIR, '..', 'docs', 'images');
const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

// Keep the failure scenarios in the normal Vite mock. Only the documentation browser sees this team.
const team = {
  'claude-qa': 'test-runner',
  'codex-api': 'codex-driver',
  'antigravity-db': 'db-migrator',
  implementer: 'implementer',
  'doc-sync': 'doc-sync',
  w1: 'w1',
};

function showcaseSession(name, session) {
  // The Codex fixture normally includes a paused rate-limit demo.
  if (name === 'codex-api') session.runs = [];
  for (const run of session.runs ?? []) run.session = name;
  return session;
}

function showcaseBoard(board) {
  board.forgotten_jobs = 0;
  board.sessions = Object.fromEntries(
    Object.entries(team).map(([name, key]) => [name, showcaseSession(name, board.sessions[key])]),
  );
  const worker = board.sessions.w1;
  worker.flotilla_code = null;
  worker.auto_reload_status = null;
  worker.attention = [];
  worker.summary = 'Builds the navigation and chat views.';
  worker.context = { used: 320000, window: 1000000, pct: 32 };
  return board;
}

function showcaseOverview(data) {
  const cards = Object.entries(team).map(([name, key]) => {
    const card = data.cards.find((item) => item.name === key);
    card.name = name;
    if (name === 'codex-api') {
      card.last_reply = 'All 42 API checks passed. I’m adding coverage for streamed responses.';
      card.active_task = 'Verify streaming responses';
    }
    return showcaseSession(name, card);
  });
  for (const card of cards) {
    card.flotilla_code = null;
    card.auto_reload_status = null;
    card.attention = [];
    card.peer_messages = [];
    card.peer_open_in = card.peer_open_out = 0;
  }
  const worker = cards.find((card) => card.name === 'w1');
  worker.last_reply = 'Route changes are ready. I’m checking the mobile layout now.';
  worker.context = { used: 320000, window: 1000000, pct: 32 };
  const feed = [
    ['claude-qa', 'w1', 'The navigation checks passed on desktop and mobile.'],
    ['w1', 'claude-qa', 'Please check the chat layout at 390 px too.'],
    ['antigravity-db', 'implementer', '312 of 500 partitions indexed. The next batch is running.'],
    ['codex-api', 'w1', 'The streaming endpoint is ready for the chat view.'],
    ['implementer', 'doc-sync', 'The new route names are ready for the guide.'],
  ].map(([session, target, text], i) => ({
    id: 'preview-' + i,
    session,
    target,
    text,
    kind: 'message',
    ts: new Date(Date.now() - (8 + 27 * i) * 1000).toISOString(),
  }));
  return {
    ...data,
    cards,
    feed,
    summary: {
      working: cards.filter((card) => card.status === 'working').length,
      waiting: 0,
      runs: cards.flatMap((card) => card.runs).length,
      cost_today_usd: cards.reduce((sum, card) => sum + card.cost_today_usd, 0),
    },
  };
}

function showcaseChat(data, url) {
  const time = (seconds) => new Date(Date.now() - seconds * 1000).toISOString();
  const items = [
    {
      kind: 'user',
      ts: time(170),
      text: 'Make the session list easier to use on a phone. Keep the desktop layout intact.',
    },
    {
      kind: 'assistant',
      ts: time(151),
      text: 'I’ll check how the session list handles narrow screens and update the navigation.',
    },
    {
      kind: 'tool',
      ts: time(140),
      result_ts: time(139),
      id: 'read-list',
      tool: 'Read',
      input: JSON.stringify({ file_path: 'frontend/src/entities/sessions/SessionsTable.tsx' }),
      result: 'SessionsTable.tsx',
      error: false,
    },
    {
      kind: 'assistant',
      ts: time(107),
      text: 'The mobile view now keeps **session names and activity** together. Secondary actions are in the menu.\n\n- Desktop columns stay in place.\n- Tapping a row opens the conversation.',
    },
    { kind: 'user', ts: time(83), text: 'Check the chat layout at 390 px too.' },
    {
      kind: 'tool',
      ts: time(71),
      result_ts: time(52),
      id: 'mobile-check',
      tool: 'Bash',
      input: JSON.stringify({ command: 'npm run typecheck' }),
      result: 'Type check passed.',
      error: false,
    },
    {
      kind: 'assistant',
      ts: time(41),
      text: '**Mobile layout verified** at 390 px. The composer stays visible, and long code blocks scroll inside the message.\n\nType checks passed. I’m running the session tests now.',
    },
  ];
  const from = Number(url.searchParams.get('after') ?? 0);
  return {
    session_id: data.session_id,
    from,
    cursor: String(items.length),
    items: items.slice(from),
  };
}

async function setupShowcase(page) {
  const replies = {
    '/api/board': showcaseBoard,
    '/api/starred': showcaseOverview,
    '/api/usage-left': (data) => ({
      ...data,
      limits: data.limits
        .slice(0, 1)
        .map((limit) => ({ ...limit, status: 'allowed', utilization: 0.36 })),
      last_rejection: null,
    }),
    '/api/user-alerts': () => ({ items: [], cursor: '0' }),
    '/api/messages': (_, url) => (url.searchParams.has('after') ? { items: [], cursor: '0' } : []),
    '/api/telegram': (data) => ({ ...data, pending: [] }),
    '/api/sessions/w1/queue': () => [],
    '/api/sessions/w1/chat': showcaseChat,
    '/api/sessions/w1/doing': (data) => ({
      ...data,
      auto_reload_status: null,
      jobs: [],
      subagents: data.subagents.map((agent) => ({
        ...agent,
        since: new Date(Date.now() - 90000).toISOString(),
      })),
      tasks: data.tasks.map((task, i) => ({
        ...task,
        status: i < 2 ? 'completed' : 'in_progress',
      })),
    }),
  };
  await page.route(
    (url) => Object.hasOwn(replies, url.pathname),
    async (route) => {
      try {
        const url = new URL(route.request().url());
        const response = await route.fetch();
        assert.ok(response.ok(), 'Mock request failed: ' + url.pathname);
        await route.fulfill({ json: replies[url.pathname](await response.json(), url) });
      } catch (err) {
        if (/disposed|closed|Target page/i.test(String(err))) return;
        throw err;
      }
    },
  );
  // Stop the demo stream from appending partial turns while the two chat views are captured.
  await page.route(/\/api\/sessions\/w1\/live(?:\?|$)/, (route) => route.fulfill({ status: 204 }));
}

function mockWorktreesPayload(includeConflicts) {
  const repo = '/home/alice/flotilla';
  const worktrees = [
    ['main', null, 0],
    ['session-tests', 'claude-qa', 5],
    ['streaming-api', 'codex-api', 3],
    ['schema', 'antigravity-db', 1],
    ['frontend-nav', 'w1', 3],
    ['activity-feed', 'implementer', 4],
    ['docs', 'doc-sync', 2],
  ].map(([name, owner, ahead]) => ({
    id: 'wt-' + name,
    repo,
    path: owner ? repo + '-wt/' + name : repo,
    branch: owner ? 'flotilla/' + name : name,
    base: 'main',
    owner,
    owner_session_id: owner ? 's-' + owner : null,
    managed: !!owner,
    primary: !owner,
    dirty_count: 0,
    ahead,
    behind: 0,
    merged: owner ? false : null,
    merged_by: null,
    triage: null,
    stale: false,
    active: true,
    conflicts: includeConflicts ? [] : null,
  }));
  return { worktrees };
}

function mockGitDiffPayload() {
  return {
    truncated: false,
    files: [
      {
        path: 'flotilla/api/board.py',
        status: 'M',
        insertions: 6,
        deletions: 2,
        binary: false,
        truncated: false,
        hunks: [
          {
            header: '@@ -22,9 +22,13 @@ def register(app, R):',
            lines: [
              { old_line: 22, new_line: 22, kind: 'ctx', text: '    @app.get("/api/board")' },
              { old_line: 23, new_line: 23, kind: 'ctx', text: '    def get_board():' },
              {
                old_line: 24,
                new_line: null,
                kind: 'del',
                text: '        board = R.flotilla.board()',
              },
              {
                old_line: 25,
                new_line: null,
                kind: 'del',
                text: '        return {**board, "artifact_roots": artifact_roots()}',
              },
              {
                old_line: null,
                new_line: 24,
                kind: 'add',
                text: '        snapshot = R.flotilla.board()',
              },
              {
                old_line: null,
                new_line: 25,
                kind: 'add',
                text: '        return {',
              },
              {
                old_line: null,
                new_line: 26,
                kind: 'add',
                text: '            **snapshot,',
              },
              {
                old_line: null,
                new_line: 27,
                kind: 'add',
                text: '            "artifact_roots": artifact_roots(),',
              },
              {
                old_line: null,
                new_line: 28,
                kind: 'add',
                text: '            "server_time": now_ts(),',
              },
              {
                old_line: null,
                new_line: 29,
                kind: 'add',
                text: '        }',
              },
            ],
          },
        ],
      },
      {
        path: 'frontend/src/entities/sessions/ChatTab.tsx',
        status: 'M',
        insertions: 4,
        deletions: 2,
        binary: false,
        truncated: false,
        hunks: [
          {
            header: '@@ -108,8 +108,10 @@ export function ChatTab({ name, session }: Props) {',
            lines: [
              {
                old_line: 108,
                new_line: 108,
                kind: 'ctx',
                text: '  const windowSize = narrow ? 60 : 250;',
              },
              {
                old_line: 109,
                new_line: null,
                kind: 'del',
                text: '  const visible = items.slice(-windowSize);',
              },
              {
                old_line: 110,
                new_line: null,
                kind: 'del',
                text: '  return <ChatFrame items={visible} />;',
              },
              {
                old_line: null,
                new_line: 109,
                kind: 'add',
                text: '  const visible = useProgressiveWindow(items, windowSize, openRequests);',
              },
              {
                old_line: null,
                new_line: 110,
                kind: 'add',
                text: '  return <ChatFrame items={visible} onLoadEarlier={expand} />;',
              },
              {
                old_line: null,
                new_line: 111,
                kind: 'add',
                text: '  // Keeps open questions and recent 60 blocks mounted on phones.',
              },
            ],
          },
        ],
      },
    ],
  };
}

const SHOTS = [
  {
    name: 'board-sessions.png',
    path: 'sessions',
    viewport: { width: 1440, height: 900 },
    mobile: false,
    waitForReady: async (page) => {
      await page.locator('table tbody tr.ant-table-row:visible').first().waitFor({
        state: 'visible',
      });
      await waitSettled(page);
    },
  },
  {
    name: 'session-chat.png',
    path: 'sessions/w1',
    viewport: { width: 1440, height: 900 },
    mobile: false,
    waitForReady: async (page) => {
      await page.locator('.flotilla-chat-scroll:visible').waitFor({ state: 'visible' });
      await page
        .locator('.flotilla-chat-scroll:visible [data-chat-source]')
        .first()
        .waitFor({ state: 'visible' });
      await waitSettled(page, 600);
    },
  },
  {
    name: 'overview-grid.png',
    path: 'overview',
    // Three comfortable cards (360 px each) plus the live feed.
    viewport: { width: 1800, height: 1040 },
    mobile: false,
    waitForReady: async (page) => {
      await page.getByRole('heading', { name: 'Overview', level: 1 }).waitFor({ state: 'visible' });
      await page.locator('.flotilla-starred-card-name').first().waitFor({ state: 'visible' });
      await waitSettled(page);
    },
  },
  {
    name: 'worktrees.png',
    path: 'worktrees',
    viewport: { width: 1440, height: 900 },
    mobile: false,
    setupPage: async (page) => {
      await page.route(/\/api\/worktrees(?:[/?]|$)/, async (route) => {
        const url = new URL(route.request().url());
        const includeConflicts = url.searchParams.get('conflicts') === 'true';
        await route.fulfill({ json: mockWorktreesPayload(includeConflicts) });
      });
    },
    waitForReady: async (page) => {
      await page.getByRole('heading', { name: 'Worktrees', level: 1 }).waitFor({
        state: 'visible',
      });
      await page.locator('table tbody tr.ant-table-row:visible').first().waitFor({
        state: 'visible',
      });
      const checkConflicts = page.getByRole('checkbox', { name: 'Check merge conflicts' });
      if (await checkConflicts.isVisible()) {
        await checkConflicts.check();
        await page.waitForLoadState('networkidle');
      }
      await waitSettled(page, 500);
    },
  },
  {
    name: 'diff-review.png',
    path: 'sessions/w1/git',
    viewport: { width: 1440, height: 900 },
    mobile: false,
    allowDiffTags: true,
    setupPage: async (page) => {
      await page.route(/\/api\/sessions\/w1\/git\/diff(?:\?|$)/, async (route) => {
        await route.fulfill({ json: mockGitDiffPayload() });
      });
    },
    waitForReady: async (page) => {
      await page.getByText('Diff Review', { exact: true }).waitFor({ state: 'visible' });
      await page.getByText('Diff Review', { exact: true }).click();
      await page.locator('.flotilla-code-diff details').first().waitFor({ state: 'visible' });
      const splitBtn = page.locator('.flotilla-code-diff').getByText('Split', { exact: true });
      if (await splitBtn.isVisible()) {
        await splitBtn.click();
      }
      const targetLine = page
        .locator('.flotilla-code-diff button.add')
        .filter({ hasText: 'server_time' })
        .first();
      await targetLine.click();
      const box = page.locator('.flotilla-code-diff textarea').first();
      await box.waitFor({ state: 'visible' });
      await box.fill('Add a regression test confirming server_time stays UTC ISO-8601.');
      await page.getByRole('button', { name: 'Save comment' }).click();
      const secondFile = page.locator('.flotilla-code-diff details').nth(1);
      if (!(await secondFile.evaluate((el) => el.open))) {
        await secondFile.locator('summary').click();
      }
      const secondLine = page
        .locator('.flotilla-code-diff button.add')
        .filter({ hasText: 'useProgressiveWindow' })
        .first();
      await secondLine.click();
      const box2 = page.locator('.flotilla-code-diff textarea').first();
      await box2.waitFor({ state: 'visible' });
      await box2.fill('Make sure scroll position stays anchored when loading earlier blocks.');
      await page.evaluate(() => {
        const scroller = document.querySelector('.flotilla-code-diff');
        if (scroller) scroller.scrollTop = 0;
        window.scrollTo(0, 0);
      });
      await waitSettled(page, 400);
    },
  },
  {
    name: 'mobile-chat.png',
    path: 'sessions/w1',
    viewport: { width: 390, height: 844 },
    mobile: true,
    waitForReady: async (page) => {
      await page.locator('.flotilla-chat-scroll:visible').waitFor({ state: 'visible' });
      await page
        .locator('.flotilla-chat-scroll:visible [data-chat-source]')
        .first()
        .waitFor({ state: 'visible' });
      await waitSettled(page, 600);
    },
  },
];

async function dismissToasts(page) {
  const closeButtons = page.locator('button[aria-label="Close notification"]:visible');
  for (let i = 0; i < 6; i++) {
    const count = await closeButtons.count();
    if (count === 0) break;
    await closeButtons.first().click();
    await page.waitForTimeout(100);
  }
}

async function waitSettled(page, extraMs = 350) {
  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) {
      await document.fonts.ready;
    }
    await new Promise((resolveFrame) =>
      requestAnimationFrame(() => requestAnimationFrame(resolveFrame)),
    );
  });
  await page.waitForTimeout(extraMs);
}

function readPngMetadata(filePath) {
  const bytes = readFileSync(filePath);
  assert.ok(bytes.length >= 24, `PNG too small: ${filePath}`);
  assert.ok(bytes.subarray(0, 8).equals(PNG_SIGNATURE), `Invalid PNG signature: ${filePath}`);
  const width = bytes.readUInt32BE(16);
  const height = bytes.readUInt32BE(20);
  return { width, height, size: bytes.length };
}

async function startMockViteServer() {
  process.env.FLOTILLA_MOCK = '1';
  const { createServer } = await import('vite');
  const server = await createServer({
    root: FRONTEND_DIR,
    logLevel: 'error',
    server: {
      host: '127.0.0.1',
      port: 0,
      strictPort: false,
    },
  });
  await server.listen();
  const base = server.resolvedUrls?.local?.[0];
  if (!base) {
    await server.close();
    throw new Error('Vite dev server did not expose a local URL');
  }
  return { base, close: () => server.close() };
}

async function captureScreenshots() {
  mkdirSync(OUTPUT_DIR, { recursive: true });
  const vite = await startMockViteServer();
  let browser;
  const results = [];
  try {
    const { chromium } = await loadPlaywright();
    browser = await chromium.launch({ executablePath: chromiumExecutable() });
    const only = process.env.ONLY_SHOT;
    const shots = only ? SHOTS.filter((s) => s.name === only) : SHOTS;
    for (const shot of shots) {
      const context = await browser.newContext({
        viewport: shot.viewport,
        deviceScaleFactor: 2,
        isMobile: shot.mobile,
        hasTouch: shot.mobile,
      });
      try {
        await context.addInitScript(() => {
          localStorage.setItem(
            'flotilla.notify',
            JSON.stringify({ on: false, messages: false, messagesChosen: true }),
          );
        });
        const page = await context.newPage();
        page.setDefaultTimeout(45000);
        const pageErrors = [];
        page.on('pageerror', (err) => pageErrors.push(err.message));
        await setupShowcase(page);
        if (shot.setupPage) {
          await shot.setupPage(page);
        }

        await page.goto(vite.base + shot.path, { waitUntil: 'networkidle' });
        await shot.waitForReady(page);
        await dismissToasts(page);
        await waitSettled(page, 150);
        assert.equal(
          await page.locator('.flotilla-toast:visible').count(),
          0,
          `Unexpected visible toast before screenshot on ${shot.path}`,
        );

        if (shot.path === 'sessions' || shot.path === 'overview') {
          const names = page.locator(
            shot.path === 'sessions'
              ? 'table tbody tr.ant-table-row:visible a'
              : '.flotilla-starred-card-name:visible',
          );
          const boxes = [];
          for (const name of ['claude-qa', 'codex-api', 'antigravity-db']) {
            const label = names.filter({ hasText: new RegExp('^' + name + '$') }).first();
            const box = await label.boundingBox();
            assert.ok(
              box &&
                box.x >= 0 &&
                box.x + box.width <= shot.viewport.width &&
                box.y >= 0 &&
                box.y + box.height <= shot.viewport.height,
              name + ' is outside the screenshot',
            );
            boxes.push(box);
          }
          if (shot.path === 'overview') {
            assert.ok(
              Math.max(...boxes.map((box) => box.y)) - Math.min(...boxes.map((box) => box.y)) < 30,
              'Driver cards must share the first row',
            );
          }
        }
        const issues = await page.evaluate((allowDiffTags) => {
          const warnings = [
            ...document.querySelectorAll(
              '.flotilla-doctor-banner, .flotilla-mermaid-error, .ant-alert-error, .ant-alert-warning, .ant-tag-error, .ant-message-error, .ant-typography-danger, .ant-badge-count, .error-icon, .error-text',
            ),
          ]
            .filter((node) => {
              if (!node.getClientRects().length) return false;
              if (
                allowDiffTags &&
                ((node.matches('.ant-tag-error') && node.closest('.flotilla-code-diff')) ||
                  (node.matches('.ant-badge-count') && node.closest('.ant-tabs-tab')))
              ) {
                return false;
              }
              return true;
            })
            .map((node) => node.textContent);
          const broken = [...document.images]
            .filter((image) => image.getClientRects().length && !image.naturalWidth)
            .map((image) => image.src);
          return [...warnings, ...broken];
        }, Boolean(shot.allowDiffTags));
        assert.deepEqual(
          issues,
          [],
          'Unexpected warnings or broken images on ' + shot.path + ': ' + issues.join(', '),
        );
        const outPath = resolve(OUTPUT_DIR, shot.name);
        await page.screenshot({ path: outPath, fullPage: false, animations: 'disabled' });
        assert.deepEqual(pageErrors, [], `Page errors on ${shot.path}: ${pageErrors.join('; ')}`);

        const meta = readPngMetadata(outPath);
        assert.ok(meta.width >= 300 && meta.height >= 300, `Unexpected PNG size for ${shot.name}`);
        assert.ok(meta.size >= 5000, `PNG looks blank/too small (${meta.size} B): ${shot.name}`);
        results.push({ name: shot.name, ...meta });
      } finally {
        await context.close();
      }
    }
  } finally {
    if (browser) await browser.close();
    await vite.close();
  }
  return results;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const results = await captureScreenshots();
  for (const item of results) {
    console.log(
      `Captured docs/images/${item.name} (${item.width}x${item.height}, ${Math.round(item.size / 1024)} KB)`,
    );
  }
}
