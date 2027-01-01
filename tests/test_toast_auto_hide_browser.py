"""Check presence and popup-only expiry on the Chromium board."""

import subprocess

from support.frontend_harness import FRONTEND, browser_marks, node_json

pytestmark = browser_marks


def test_toast_expiry_leaves_pending_work(tmp_path):
    """D2-D6, D8, D11. Pause on interaction and preserve pending work after expiry."""
    result = subprocess.run(
        ["node", "--input-type=module", "-", str(tmp_path)],
        input=BROWSER,
        cwd=FRONTEND,
        text=True,
        capture_output=True,
        timeout=120,
    )
    got = node_json(result)
    assert got["cards"] == [3, 3, 3, 3, 3, 3, 3, 3, 3, 2], got
    assert got["writes"] == []
    assert got["needs"] == [True, True]
    assert got["bell"] == [True, True, True]


BROWSER = r"""
import { createServer } from 'vite';
import { chromiumExecutable, loadPlaywright } from './e2e/phone-shake.mjs';
process.env.FLOTILLA_MOCK = '1';
const server = await createServer({
  cacheDir: process.argv[2], logLevel: 'error', server: { host: '127.0.0.1', port: 0 },
});
await server.listen();
const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable() });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(15000);
  const writes = [], cards = [];
  const rows = ['Tool running', 'Allow this tool?'].map((text, index) => ({
    id: 'ua' + index, kind: index ? 'question' : 'long_tool', session: 'w1', text, seen: false, resolved: false,
    ts: '2026-12-20T10:00:00Z', seen_ts: null, resolved_ts: null, questions: [],
    data: index ? { question_id: 'q1', kind: 'permission' } : {tool: 'Bash', since: '2026-12-20T09:30:00Z'},
  }));
  const pending = { request_id: 'req', chat_id: 123, user_id: 42, name: 'LinkTester',
    first_name: 'LinkTester', username: 'linktester' };
  let send = false;
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET' && /user-alerts|telegram|questions|approv|answer|resolve/.test(path))
      writes.push(path);
  });
  await page.route('**/api/messages*', route => {
    const paged = new URL(route.request().url()).searchParams.has('after');
    return route.fulfill({ json: paged ? { items: [], cursor: '1' } : [] });
  });
  await page.route('**/api/user-alerts*', route => {
    const after = new URL(route.request().url()).searchParams.get('after');
    const items = send && after !== '3' ? rows : [];
    return route.fulfill({ json: after === null ? items : { items, cursor: send ? 3 : 1 } });
  });
  await page.route('**/api/telegram', route => route.fulfill({ json: {
    enabled: true, pending: send ? [pending] : [], linked: null, kinds: {}, muted_until: null,
  }}));
  await page.clock.install({ time: new Date('2026-12-20T10:00:00Z') });
  await page.goto(server.resolvedUrls.local[0] + 'needs-me');
  const bell = page.getByRole('button', { name: /^Notifications/ }).first();
  await bell.waitFor();
  await page.clock.pauseAt(new Date('2026-12-20T10:01:00Z'));
  send = true;
  await page.clock.fastForward(30000);
  const stack = page.locator('.flotilla-toast[role=status]').filter({
    hasText: /Tool running|Allow this tool|linktester/i,
  });
  const passing = stack.filter({hasText: /Tool running/});
  await passing.waitFor();
  const urgent = stack.filter({hasText: /linktester|Allow this tool/i});
  await urgent.nth(1).waitFor();
  const record = async (ms, expiring) => {
    await page.clock.fastForward(ms);
    if (expiring) await expiring.first().waitFor({state: 'detached', timeout: 2000});
    cards.push(await stack.count());
  };
  await record(10000);
  const close = passing.locator('button');
  const body = passing.locator('div[tabindex="0"]');
  await passing.dispatchEvent('pointermove', {pointerType:'mouse'});
  await passing.dispatchEvent('mousedown');
  await close.focus();
  await close.press('Shift');
  await record(10000);
  await close.blur();
  await page.mouse.move(10, 10);
  await record(1000);
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  await record(10000);
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await record(10000);
  await page.mouse.move(20, 10);
  await passing.dispatchEvent('pointerover', {pointerType:'mouse'});
  await close.focus();
  await body.focus();
  await record(10000);
  await body.blur();
  await record(10000);
  await close.focus();
  await passing.dispatchEvent('pointerout', {pointerType:'mouse'});
  await record(10000);
  await close.blur();
  await record(3999);
  await record(1, passing);
  const needs = await Promise.all(rows.map(row =>
    page.getByText(row.text, {exact:true}).evaluateAll(nodes =>
      nodes.some(node => !node.closest('.flotilla-toast')))));
  await bell.evaluate(button => button.click());
  const drawer = page.getByRole('dialog').last();
  await drawer.waitFor();
  const text = await drawer.innerText();
  console.log(JSON.stringify({cards, needs, writes, bell: [
    ...rows.map(row => text.includes(row.text)), /linktester/i.test(text)
  ]}));
} finally {
  await browser.close();
  await server.close();
}
"""
