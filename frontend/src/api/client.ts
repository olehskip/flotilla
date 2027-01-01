import createClient, { type ClientPathsWithMethod, type FetchOptions } from 'openapi-fetch';
import type { paths } from './schema';
import { fetchChecked } from './transport';

// FastAPI omits bodies read directly from the request (most writes).
type WithBody<T> = T extends { requestBody?: never }
  ? Omit<T, 'requestBody'> & { requestBody: { content: { 'application/json': unknown } } }
  : T;
type JsonPaths = {
  [P in keyof paths]: {
    [M in keyof paths[P]]: M extends 'post' | 'put' ? WithBody<paths[P][M]> : paths[P][M];
  };
};

export const client = createClient<JsonPaths>({
  // Request requires an absolute URL even in standalone contexts. Only the path goes on the wire.
  baseUrl: 'https://flotilla.invalid',
  querySerializer: serializeQuery,
  fetch: async (request) => {
    const { pathname, search } = new URL(request.url);
    const init: RequestInit = { signal: request.signal, headers: { Accept: 'application/json' } };
    if (request.method !== 'GET') init.method = request.method;
    if (request.body) {
      init.headers = { Accept: 'application/json', 'Content-Type': 'application/json' };
      init.body = await request.text();
    }
    const response = await fetchChecked(pathname + search, init);
    return typeof response.headers?.get === 'function' && typeof response.text === 'function'
      ? response
      : Response.json(await response.json());
  },
});

/** FastAPI describes these responses only as objects or arrays of objects. */
export async function json<T>(request: Promise<{ data?: unknown }>): Promise<T> {
  const { data } = await request;
  if (data === undefined) throw new SyntaxError('Unexpected end of JSON input');
  return data as T;
}

type Route<Method extends 'get' | 'post'> = ClientPathsWithMethod<typeof client, Method>;
type StaticRead = {
  [P in Route<'get'>]: paths[P]['get']['parameters'] extends { path?: never; query?: never }
    ? P
    : never;
}[Route<'get'>];

type Action<Path> = Path extends `/api/sessions/{name}/${infer Tail}`
  ? Tail extends `${string}{${string}`
    ? never
    : Tail
  : never;
export type SessionAction<Method extends 'get' | 'post'> = Action<Route<Method>>;
type SettingName<T> = T extends `${infer Key}-settings` ? Key : never;
export type SessionSetting = SettingName<SessionAction<'post'>>;
type SessionRead = `/api/sessions/{name}/${SessionAction<'get'>}`;
type ReadArgs =
  [path: StaticRead, signal: AbortSignal] | [path: SessionRead, signal: AbortSignal, name: string];

export function apiGet<T>(...[path, signal, name]: ReadArgs) {
  return json<T>(
    name === undefined
      ? client.GET(path, { signal })
      : client.GET(path, { signal, params: { path: { name } } }),
  );
}

export const read =
  <T>(path: StaticRead) =>
  (signal: AbortSignal) =>
    apiGet<T>(path, signal);

/** Preserve empty cursors while omitting absent filters. */
function serializeQuery(query: object) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value != null) params.set(key, String(value));
  }
  return params.toString();
}

type PostPath = Route<'post'>;
type WithId = Extract<PostPath, `${string}{${string}`>;
type ItemPath = Exclude<WithId, `${string}{${string}}/${string}{${string}`>;
type Body<T> = string | ((value: T) => unknown);

function bodyOf<T>(value: T, body?: Body<T>) {
  if (typeof body === 'function') return body(value);
  return body ? { [body]: value } : value;
}

export const post =
  <Input, Result = unknown>(path: Exclude<PostPath, WithId>, body?: Body<Input>) =>
  (value: Input, signal: AbortSignal) =>
    json<Result>(client.POST(path, { body: bodyOf(value, body), signal }));

type PostOptions = FetchOptions<JsonPaths[WithId]['post']>;
/** Bind positional model arguments to the parameter names in an OpenAPI route. */
function itemPost<Result>(route: WithId, ids: string[], body: unknown, signal: AbortSignal) {
  const entries = Array.from(route.matchAll(/\{([^}]+)\}/g), ([, key], i) => [key, ids[i]]);
  const params = { path: Object.fromEntries(entries) };
  return json<Result>(client.POST(route, { params, body, signal } as PostOptions));
}

export const postItem =
  <Input, Result = unknown>(path: ItemPath, body?: Body<Input>) =>
  (id: string, value: Input, signal: AbortSignal) =>
    itemPost<Result>(path, [id], bodyOf(value, body), signal);

type Nested = Extract<Exclude<WithId, ItemPath>, `/api/sessions/{name}/${string}`>;
export const sessionItem =
  <Input, Result = unknown>(path: Nested, body?: Body<Input>) =>
  (name: string, id: string, value: Input, signal: AbortSignal) =>
    itemPost<Result>(path, [name, id], bodyOf(value, body), signal);

export const sessionItemAction =
  <Result = unknown>(path: Nested, body = {}, action?: string) =>
  (name: string, id: string, signal: AbortSignal) =>
    itemPost<Result>(path, action ? [name, id, action] : [name, id], body, signal);

export const itemAction =
  <Result = unknown>(path: ItemPath) =>
  (id: string, signal: AbortSignal) =>
    itemPost<Result>(path, [id], {}, signal);

export const sessionPath = (name: string, action: string) =>
  `/api/sessions/${encodeURIComponent(name)}/${action}`;

export const sessionGet =
  <T>(action: SessionAction<'get'>) =>
  (name: string, signal: AbortSignal) =>
    apiGet<T>(`/api/sessions/{name}/${action}`, signal, name);
