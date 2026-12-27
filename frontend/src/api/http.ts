import { fetchChecked } from './transport';
export {
  ApiError,
  handleUnauthorized,
  resetUnauthorizedGuard,
  safeAuthLoginBase,
} from './transport';

async function request<T>(
  path: string,
  init: RequestInit,
  withHeaders?: (data: T, headers: Headers) => T,
): Promise<T> {
  const response = await fetchChecked(path, init);
  const data = (await response.json()) as T;
  return withHeaders ? withHeaders(data, response.headers) : data;
}

/** GET a JSON resource of the same origin. */
export function getJSON<T>(
  path: string,
  signal: AbortSignal,
  withHeaders?: (data: T, headers: Headers) => T,
): Promise<T> {
  return request<T>(path, { signal, headers: { Accept: 'application/json' } }, withHeaders);
}

export function postJSON<T>(path: string, body: unknown, signal: AbortSignal): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    signal,
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/** DELETE a resource of the same origin; the browser adds the `Origin` header the server checks. */
export function deleteJSON<T>(path: string, signal: AbortSignal): Promise<T> {
  return request<T>(path, { method: 'DELETE', signal, headers: { Accept: 'application/json' } });
}
