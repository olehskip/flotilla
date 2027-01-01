import assert from 'node:assert/strict';
import test from 'node:test';
import { createServer } from 'vite';

const server = await createServer({
  configFile: false,
  server: { middlewareMode: true, ws: false },
});
const { chatFileLink, reviewFileLink } = await server.ssrLoadModule(
  '/src/entities/sessions/reviewArtifactPath.ts',
);
test.after(() => server.close());

const directory = '/home/alice/flotilla/sessions/rematching-tiktok';
const specs = '/sessions/w1/specs';
const options = { roots: ['/home/alice', '/work'], directory };
const file = (href, config = options) => reviewFileLink(specs, href, config);
const viewer = (abs, reference = {}) => specs + '?' + new URLSearchParams({ abs, ...reference });

test('D1: absolute paths use authorized root components and decode once', () => {
  for (const href of [
    'file:///home/alice/a.md',
    'file://localhost/home/alice/a.md',
    '/home/alice/a.md',
  ]) {
    assert.equal(file(href), viewer('/home/alice/a.md'), href);
  }
  assert.equal(file('/work/a.txt'), viewer('/work/a.txt'));
  assert.equal(file('/home/alice/a%20b%2520.md'), viewer('/home/alice/a b%20.md'));
  for (const href of ['/home/alice-other/a.md', '/outside/a.md']) {
    assert.equal(file(href), null, href);
  }
});

test('absolute session files offer Download without extra roots', () => {
  const session = { directory: '/work/demo', roots: [] };
  const download = '/api/sessions/w1/artifact/file?abs=%2Fwork%2Fdemo%2Freport.pdf';
  assert.deepEqual(chatFileLink('w1', specs, '/work/demo/report.pdf', session), {
    download,
    open: download + '&inline=1',
  });
  assert.equal(file('/work/demo-other/report.pdf', session), null);
  assert.equal(file('/sessions/x', { directory: '/sessions' }), null);
});

test('D2: relative paths resolve against the session checkout', () => {
  for (const path of ['docs/a.md', './docs/a.md', 'src/a.ts']) {
    assert.equal(file(path), viewer(directory + '/' + path.replace(/^\.\//, '')), path);
  }
  assert.equal(file('docs/a.md', { roots: options.roots }), null);
  for (const href of [
    '../a.md',
    'docs/../a.md',
    'docs/%2e%2e/a.md',
    'docs/a%ZZ.md',
    'docs/a%5Cb.md',
    'docs/a%0Ab.md',
  ]) {
    assert.equal(file(href), null, href);
  }
});

test('D3: web URLs and reserved board routes stay outside the file viewer', () => {
  const withOverlap = { ...options, roots: [...options.roots, '/sessions', '/settings'] };
  for (const href of [
    '//host/x',
    'https://host/x',
    'http://host/x',
    'mailto:x@host',
    'tel:123',
    'sms:123',
    'file://host/a.md',
    '#section',
    '/sessions/x',
    '/settings',
    '/workspaces/x',
    'sessions/x',
  ]) {
    assert.equal(file(href, withOverlap), null, href);
  }
  assert.equal(file('/settings/a.md', withOverlap), viewer('/settings/a.md'));
});

test('D4: file locators exclude line and column references', () => {
  for (const [prefix, abs] of [
    ['file:///home/alice/a.md', '/home/alice/a.md'],
    ['/home/alice/a.md', '/home/alice/a.md'],
    ['docs/a.md', directory + '/docs/a.md'],
  ]) {
    for (const suffix of [':42', ':42:7', '#L42']) {
      assert.equal(file(prefix + suffix), viewer(abs, { line: '42' }), prefix + suffix);
    }
    assert.equal(file(prefix + '#L42-L50'), viewer(abs, { line: '42', end: '50' }));
  }
});

test('D7: a legacy explicit local file link reaches the server authorization check', () => {
  assert.equal(
    reviewFileLink(specs, 'file:///legacy/session/a.md'),
    viewer('/legacy/session/a.md'),
  );
});
