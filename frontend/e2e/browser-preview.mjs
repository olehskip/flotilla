import { fileURLToPath } from 'node:url';
import { preview } from 'vite';

/** Serve pytest's prebuilt dist with a fresh mock API on a private loopback port. */
export async function startBrowserPreview(plugins = []) {
  process.env.FLOTILLA_MOCK = '1';
  const server = await preview({
    plugins,
    root: fileURLToPath(new URL('../', import.meta.url)),
    logLevel: 'error',
    preview: { host: '127.0.0.1', port: 0 },
  });
  return { base: server.resolvedUrls.local[0], close: () => server.close() };
}
