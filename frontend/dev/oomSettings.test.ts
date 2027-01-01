import type { ServerResponse } from 'node:http';
import { Readable } from 'node:stream';
import type { Connect, ViteDevServer } from 'vite';
import { expect, it, vi } from 'vitest';
import { mockApi } from './mock';

it('D7 serves, validates and persists OOM settings and Telegram kinds', async () => {
  const use = vi.fn<(handler: Connect.NextHandleFunction) => void>();
  const plugin = mockApi();
  if (typeof plugin.configureServer !== 'function') throw new Error('Missing mock server hook');
  const configure: OmitThisParameter<typeof plugin.configureServer> = plugin.configureServer;
  await configure({ middlewares: { use } } as unknown as ViteDevServer);
  const [[handler]] = use.mock.calls;

  function request(method: string, url: string, body?: object) {
    const req = Readable.from(
      body ? [Buffer.from(JSON.stringify(body))] : [],
    ) as Connect.IncomingMessage;
    req.method = method;
    req.url = url;
    return new Promise<{ status: number; body: unknown }>((resolve) => {
      const response = {
        statusCode: 200,
        setHeader: vi.fn(),
        end(chunk: string) {
          resolve({ status: response.statusCode, body: chunk ? JSON.parse(String(chunk)) : null });
        },
      };
      handler(req, response as unknown as ServerResponse, () =>
        resolve({ status: 404, body: null }),
      );
    });
  }

  const settings = '/api/settings';
  const telegram = '/api/telegram';
  expect(await request('GET', settings)).toMatchObject({
    status: 200,
    body: { resource_oom_kill: true },
  });
  expect(await request('POST', settings, { resource_oom_kill: false })).toMatchObject({
    status: 200,
    body: { resource_oom_kill: false },
  });
  expect(await request('GET', settings)).toMatchObject({
    status: 200,
    body: { resource_oom_kill: false },
  });
  expect((await request('POST', settings, { resource_oom_kill: 'yes' })).status).toBe(422);
  expect(await request('GET', telegram)).toMatchObject({
    status: 200,
    body: { kinds: { oom_kill: true } },
  });
  expect((await request('POST', telegram, { kinds: { oom_kill: false } })).status).toBe(200);
  expect(await request('GET', telegram)).toMatchObject({
    status: 200,
    body: { kinds: { oom_kill: false } },
  });
});
