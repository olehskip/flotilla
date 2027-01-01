/** An HTTP error from the flotilla API; `message` is the server's `detail`. */
export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

const SAFE_AUTH_LOGIN_BASES = new Set(['/auth/login', '/auth/oidc', '/auth/authentik']);

let unauthorizedHandled = false;

/** Return the bare local auth login path if `raw` targets `/auth/login`, `/auth/oidc`, or `/auth/authentik`. */
export function safeAuthLoginBase(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const base = raw.split(/[?#]/, 1)[0];
  return SAFE_AUTH_LOGIN_BASES.has(base) ? base : null;
}

/** Reset the one-shot unauthorized redirect guard (for tests). */
export function resetUnauthorizedGuard(): void {
  unauthorizedHandled = false;
}

/** Redirect once to a local auth login URL or reload when an API call receives HTTP 401. */
export function handleUnauthorized(_response: Response, body?: unknown): void {
  if (unauthorizedHandled || typeof window === 'undefined' || !window.location) return;
  unauthorizedHandled = true;

  const loginUrl = typeof body === 'object' && body && 'login_url' in body ? body.login_url : null;
  const base = safeAuthLoginBase(loginUrl);
  const { location } = window;
  if (!base) {
    if (typeof location.reload === 'function') location.reload();
    return;
  }
  if (safeAuthLoginBase(location.pathname)) return;
  const current = `${location.pathname || '/'}${location.search || ''}${location.hash || ''}`;
  if (typeof location.assign === 'function')
    location.assign(`${base}?next=${encodeURIComponent(current)}`);
}

export async function fetchChecked(path: string, init: RequestInit): Promise<Response> {
  const response = await fetch(path, { ...init, credentials: 'same-origin' });
  if (response.status === 401) {
    const body =
      typeof response.json === 'function' ? await response.json().catch(() => null) : null;
    handleUnauthorized(response, body);
    throw new ApiError(401, 'login required');
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = typeof body?.detail === 'string' ? body.detail : response.statusText;
    throw new ApiError(response.status, detail || `HTTP ${response.status}`);
  }
  return response;
}
