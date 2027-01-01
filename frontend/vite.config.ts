/// <reference types="vitest/config" />
import react from '@vitejs/plugin-react';
import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { defineConfig, type Plugin } from 'vite';
import { mockApi } from './dev/mock.ts';

// Dev: /api and /auth go to a running `flotilla serve` (FLOTILLA_BACKEND), or to fixtures with FLOTILLA_MOCK=1.
// The proxy keeps the browser's Host, so POST /api/* and POST /auth/* pass the server's Origin check.
const useMock = process.env.FLOTILLA_MOCK === '1';
const backend = process.env.FLOTILLA_BACKEND ?? 'http://127.0.0.1:8005';

/** The checkout's commit, or null when git cannot tell. */
function gitCommit(): string | null {
  try {
    const out = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd: import.meta.dirname,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
    return out || null;
  } catch {
    return null;
  }
}

/** The deploy notice's page version: a fresh id per build, baked in and written to version.json. */
function pageVersion(build: boolean): { build: string | null; commit: string | null } {
  if (!build) return { build: null, commit: null };
  return {
    build: `${Date.now().toString(36)}-${randomBytes(4).toString('hex')}`,
    commit: gitCommit(),
  };
}

/** Writes version.json at the top of the out dir, for serve's GET /api/version. */
function versionFile(version: { build: string | null; commit: string | null }): Plugin {
  return {
    name: 'flotilla-version',
    apply: 'build',
    generateBundle() {
      this.emitFile({ type: 'asset', fileName: 'version.json', source: JSON.stringify(version) });
    },
  };
}

export default defineConfig(({ command }) => {
  const version = pageVersion(command === 'build');
  return {
    plugins: [react(), useMock && mockApi(), versionFile(version)],
    test: {
      environment: 'node',
      setupFiles: ['./dev/testSetup.ts'],
      restoreMocks: true,
      unstubGlobals: true,
    },
    define: { __FLOTILLA_VERSION__: JSON.stringify(version) },
    build: { outDir: 'dist', assetsDir: 'assets', emptyOutDir: true },
    server: {
      proxy: useMock ? undefined : { '/api': { target: backend }, '/auth': { target: backend } },
    },
  };
});
