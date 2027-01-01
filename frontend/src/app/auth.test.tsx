import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, expect, it, vi } from 'vitest';
import { fetchAuthMe, loginLocal, logoutAuth } from '../api/auth';
import { getJSON, handleUnauthorized, resetUnauthorizedGuard } from '../api/http';
import { reportError } from '../ui/errorReports';
import { AuthProvider, useAuth } from './auth';
import { LoginView } from './LoginView';

const unauthorized = new Response(null, { status: 401 });

function stubLocation(pathname: string, search = '', hash = '') {
  const location = { pathname, search, hash, assign: vi.fn(), reload: vi.fn() };
  vi.stubGlobal('window', { location, addEventListener: vi.fn() });
  return location;
}

afterEach(() => {
  resetUnauthorizedGuard();
  vi.useRealTimers();
});

it('D7 redirects once per guard to local login with the current path, query and fragment', () => {
  const location = stubLocation('/sessions/w1', '?tab=chat', '#top');
  handleUnauthorized(unauthorized, { login_url: '/auth/login?next=%2Fapi%2Fboard' });
  handleUnauthorized(unauthorized, { login_url: '/auth/login' });
  resetUnauthorizedGuard();
  handleUnauthorized(unauthorized, { login_url: '/auth/oidc' });
  resetUnauthorizedGuard();
  handleUnauthorized(unauthorized, { login_url: '/auth/authentik' });
  expect(location.assign.mock.calls).toEqual([
    ['/auth/login?next=%2Fsessions%2Fw1%3Ftab%3Dchat%23top'],
    ['/auth/oidc?next=%2Fsessions%2Fw1%3Ftab%3Dchat%23top'],
    ['/auth/authentik?next=%2Fsessions%2Fw1%3Ftab%3Dchat%23top'],
  ]);
  expect(location.reload).not.toHaveBeenCalled();
});

it.each([
  { login_url: 'https://evil.example/auth/login' },
  { login_url: '//evil.example/auth/login' },
  { login_url: '/api/board' },
  { login_url: 'javascript:alert(1)' },
  {},
  null,
])('D7 reloads once for an unsafe or missing login URL %j', (body) => {
  const location = stubLocation('/sessions/w1', '?tab=chat', '#top');
  handleUnauthorized(unauthorized, body);
  handleUnauthorized(unauthorized, body);
  expect(location.assign).not.toHaveBeenCalled();
  expect(location.reload).toHaveBeenCalledTimes(1);
});

it('D7 handles unauthorized responses during SSR', () => {
  expect(() => handleUnauthorized(unauthorized, { login_url: '/auth/login' })).not.toThrow();
});

it.each(['/auth/login', '/auth/oidc', '/auth/authentik'])(
  'D7 avoids redirects and reloads on %s',
  (path) => {
    const location = stubLocation(path, '?next=%2F');
    handleUnauthorized(unauthorized, { login_url: '/auth/login' });
    resetUnauthorizedGuard();
    handleUnauthorized(unauthorized, { login_url: '/auth/login?next=%2F' });
    expect(location.assign).not.toHaveBeenCalled();
    expect(location.reload).not.toHaveBeenCalled();
  },
);

it('D7 redirects on board and UI state read and write 401s', async () => {
  const location = stubLocation('/board');
  const request = vi.fn<typeof fetch>().mockImplementation(async () =>
    Response.json(
      { detail: 'Authentication required', login_url: '/auth/login' },
      {
        status: 401,
        statusText: 'Unauthorized',
      },
    ),
  );
  vi.stubGlobal('fetch', request);
  vi.useFakeTimers();
  const ui = await import('./uiState');
  const redirect = ['/auth/login?next=%2Fboard'];
  await expect(getJSON('/api/board', new AbortController().signal)).rejects.toMatchObject({
    name: 'ApiError',
    status: 401,
    message: 'login required',
  });
  expect(location.assign.mock.calls).toEqual([redirect]);
  resetUnauthorizedGuard();
  await expect(ui.fetchUiState(new AbortController().signal)).rejects.toMatchObject({
    status: 401,
  });
  expect(location.assign.mock.calls).toEqual([redirect, redirect]);
  resetUnauthorizedGuard();
  ui.applyRemoteUiState({ thinking: 'off' }, undefined, { thinking: 1 });
  ui.setSharedValue('thinking', 'full');
  await ui.flushUiState();
  expect(location.assign.mock.calls).toEqual([redirect, redirect, redirect]);
  const calls = request.mock.calls.filter(([url]) => url === '/api/ui-state');
  expect(calls.map(([, init]) => init?.method ?? 'GET')).toEqual(['GET', 'PUT']);
  for (const [, init] of calls) {
    expect(init?.credentials).toBe('same-origin');
    expect(new Headers(init?.headers).get('accept')).toContain('application/json');
  }
});

it('D7 fetches auth, logs in and out, and ignores a client error report 401', async () => {
  const location = stubLocation('/sessions/w1');
  window.location.href = 'http://localhost/sessions/w1';
  vi.stubGlobal('navigator', { userAgent: 'test-agent' });
  const me = {
    authenticated: true,
    mode: 'local',
    user: 'flotilla',
    login_url: '/auth/login',
    logout_url: '/auth/logout',
  };
  const loggedIn = { authenticated: true, user: 'flotilla', next: '/sessions/w1' };
  const loggedOut = { ok: true, redirect_url: '/auth/login' };
  const request = vi.fn<typeof fetch>().mockImplementation(async (url) => {
    if (url === '/auth/me') return Response.json(me);
    if (url === '/auth/login') return Response.json(loggedIn);
    if (url === '/auth/logout') return Response.json(loggedOut);
    if (url === '/api/client-errors')
      return Response.json({ detail: 'Authentication required' }, { status: 401 });
    return new Response('not found', { status: 404 });
  });
  vi.stubGlobal('fetch', request);
  expect(await fetchAuthMe()).toEqual(me);
  expect(await loginLocal('flotilla', 'pw', '/sessions/w1')).toEqual(loggedIn);
  expect(await logoutAuth()).toEqual(loggedOut);
  reportError({ message: 'boom', stack: null });
  await new Promise((resolve) => setImmediate(resolve));
  expect(location.assign).not.toHaveBeenCalled();
  expect(location.reload).not.toHaveBeenCalled();
  const calls = request.mock.calls.filter(([url]) => url === '/api/client-errors');
  expect(calls).toHaveLength(1);
  const init = calls[0][1];
  expect(init?.credentials).toBe('same-origin');
  expect(new Headers(init?.headers).get('accept')).toContain('application/json');
});

it('D7 server-renders the local login form and OIDC sign-in with errors', () => {
  const local = renderToStaticMarkup(
    <LoginView mode="local" next="/sessions/w1" initialError="Invalid username or password" />,
  );
  expect(local.toLowerCase()).toContain('autocomplete="username"');
  expect(local.toLowerCase()).toContain('autocomplete="current-password"');
  expect(local).toContain('flotilla');
  expect(local).toContain('Invalid username or password');
  const oidc = renderToStaticMarkup(
    <LoginView
      mode="oidc"
      loginUrl="/auth/login"
      next="/sessions/w1"
      initialError="Access denied"
    />,
  );
  expect(oidc.includes('/auth/login') || oidc.toLowerCase().includes('sign in')).toBe(true);
  expect(oidc).toContain('Access denied');
});

it('D7 server-renders AuthProvider children with loading auth', () => {
  function Probe() {
    const { auth } = useAuth();
    return <span>{auth === null ? 'loading' : auth.mode}</span>;
  }
  expect(
    renderToStaticMarkup(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    ),
  ).toBe('<span>loading</span>');
});
