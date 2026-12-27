import { ApiError } from './http';

export type AuthMode = 'local' | 'basic' | 'oidc' | 'proxy';

export type AuthMe = {
  authenticated: boolean;
  mode: AuthMode;
  user: string | null;
  email?: string | null;
  groups?: string[];
  login_url: string | null;
  logout_url: string | null;
};

function hasControlChar(value: string): boolean {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i);
    if (code < 32 || code === 127) return true;
  }
  return false;
}

/** Sanitize a post-login redirect path so it can only target a clean same-origin path. */
export function sanitizeLocalNext(raw: string | null | undefined): string {
  if (typeof raw !== 'string' || !raw.startsWith('/')) return '/';
  if (hasControlChar(raw) || /\s/.test(raw) || raw.includes('\\') || raw.startsWith('//')) {
    return '/';
  }
  let decoded = raw;
  for (let i = 0; i < 8; i++) {
    let nextDecoded: string;
    try {
      nextDecoded = decodeURIComponent(decoded);
    } catch {
      return '/';
    }
    if (hasControlChar(nextDecoded) || nextDecoded.includes('\\') || nextDecoded.startsWith('//')) {
      return '/';
    }
    if (nextDecoded === decoded) break;
    decoded = nextDecoded;
  }
  try {
    const parsed = new URL(raw, 'http://local.invalid');
    if (parsed.origin !== 'http://local.invalid' || !parsed.pathname.startsWith('/')) return '/';
  } catch {
    return '/';
  }
  return raw;
}

/** Validate a logout redirect target, allowing clean same-origin paths or http(s) URLs. */
export function safeLogoutRedirect(raw: string | null | undefined): string {
  if (typeof raw !== 'string') return '/auth/login';
  const trimmed = raw.trim();
  if (!trimmed || hasControlChar(trimmed)) return '/auth/login';
  if (trimmed.startsWith('/')) {
    return sanitizeLocalNext(trimmed);
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return trimmed;
  } catch {
    // Fall through to safe default.
  }
  return '/auth/login';
}

async function readErrorDetail(response: Response): Promise<string> {
  const fallback = response.statusText || `HTTP ${response.status}`;
  let body: { detail?: unknown } | null;
  if (typeof response.text === 'function') {
    const text = await response.text().catch(() => '');
    try {
      body = JSON.parse(text);
    } catch {
      return text.trim() || fallback;
    }
  } else {
    body = typeof response.json === 'function' ? await response.json().catch(() => null) : null;
  }
  return typeof body?.detail === 'string' && body.detail ? body.detail : fallback;
}

async function auth<T>(path: string, init: RequestInit): Promise<T> {
  const response = await fetch(path, {
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
    ...init,
  });
  if (!response.ok) throw new ApiError(response.status, await readErrorDetail(response));
  return response.json();
}

/** Fetch current authentication status and mode from `/auth/me`. */
export async function fetchAuthMe(signal?: AbortSignal): Promise<AuthMe> {
  return auth('/auth/me', { signal });
}

/** Authenticate against `local` mode with username and password. */
export async function loginLocal(
  username: string,
  password: string,
  next: string,
  signal?: AbortSignal,
): Promise<{ authenticated: boolean; user: string; next: string }> {
  return auth('/auth/login', {
    method: 'POST',
    signal,
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password, next: sanitizeLocalNext(next) }),
  });
}

/** End the current session via `POST /auth/logout`. */
export async function logoutAuth(
  signal?: AbortSignal,
): Promise<{ ok: boolean; redirect_url: string }> {
  return auth('/auth/logout', { method: 'POST', signal });
}
