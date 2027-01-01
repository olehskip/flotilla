import { panelPrefs } from './panelPrefs';
import { readStored, writeStored } from './storage';
import { subscriptions } from '../ui/board/subscriptions';
import { useSyncExternalStore } from 'react';
import type { ToolDiff } from '../entities/sessions/chat';

const key = 'flotilla.vscode-ssh-host';
const { subscribe, notify } = subscriptions();
let host = readStored(key)?.trim() ?? '';
const getHost = () => host;
const newWindow = panelPrefs('flotilla.vscode-new-window', (value) => value !== 'false');

/** Open folders in a new window by default on this device. */
export const useVSCodeNewWindow = newWindow.usePrefs;

/** Save the folder window preference, retaining it in memory if storage is blocked. */
export function setVSCodeNewWindow(value: boolean) {
  newWindow.change(() => value);
}

/** Return the saved alias for this device. */
export function useVSCodeHost() {
  return useSyncExternalStore(subscribe, getHost, getHost);
}

/** Keep the alias for this page even if the browser blocks storage. */
export function setVSCodeHost(value: string) {
  host = value.trim();
  writeStored(key, host);
  notify();
}

/** Build a Remote-SSH URL without letting the browser or VS Code reinterpret the path. */
export function vscodeHref(
  host: string | null,
  path: string | null | undefined,
  line?: number,
  options?: { newWindow?: boolean },
): string | null {
  if (!host || !/^[\w.-]+$/.test(host) || !path?.startsWith('/')) return null;
  if (/:\d+$/.test(path) || (line === undefined && /\.code-workspace$/i.test(path))) return null;
  const segments = path.split('/');
  if (segments.some((segment) => segment === '.' || segment === '..')) return null;
  const location = line !== undefined ? `:${line}:1` : options?.newWindow ? '?windowId=_blank' : '';
  return `vscode://vscode-remote/ssh-remote+${host}${segments.map(encodeURIComponent).join('/')}${location}`;
}

/** Prefer the first new line in the first hunk, falling back to an old line for deletions. */
export function firstDiffLine(diff: ToolDiff): number {
  const lines = diff.hunks[0]?.lines ?? [];
  return (
    lines.find((line) => (line.new_line ?? 0) > 0)?.new_line ??
    lines.find((line) => (line.old_line ?? 0) > 0)?.old_line ??
    1
  );
}
