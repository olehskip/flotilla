import { once } from 'node:events';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { createServer as createViteServer } from 'vite';
import { it, expect } from 'vitest';
import { mockApi } from '../../../dev/mock';

it('D6 serves healthy tools on both dev API routes', async () => {
  const vite = await createViteServer({
    configFile: false,
    plugins: [mockApi()],
    server: { middlewareMode: true, watch: null, hmr: false },
    optimizeDeps: { noDiscovery: true },
  });
  const server = createServer(vite.middlewares).listen(0, '127.0.0.1');
  try {
    await once(server, 'listening');
    const { port } = server.address() as AddressInfo;
    for (const query of ['', '?refresh=1']) {
      const response = await fetch(`http://127.0.0.1:${port}/api/tools${query}`);
      expect(response.status).toBe(200);
      const body = await response.json();
      expect(body.tools).toBeInstanceOf(Array);
      expect(body.tools.length).toBeGreaterThan(0);
      expect(body.startup_warnings).toEqual([]);
    }
  } finally {
    server.close();
    await vite.close();
  }
});
