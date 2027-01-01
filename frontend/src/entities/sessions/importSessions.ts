import { getJSON, postJSON } from '../../api/http';
import type { Role } from './model';

export const IMPORT_DRIVERS = ['claude', 'codex', 'opencode', 'antigravity'] as const;
export type ImportDriver = (typeof IMPORT_DRIVERS)[number];

export type ImportProject = {
  path: string;
  exists: boolean;
  drivers: ImportDriver[];
  session_count: number;
  latest_ts: string;
};

export type ImportConversation = {
  driver: ImportDriver;
  session_id: string;
  path: string;
  title: string;
  updated_ts: string;
  message_count: number;
  model: string | null;
  already_imported_as: string | null;
};

export type ImportProjectsResponse = {
  projects: ImportProject[];
  drivers: ImportDriver[];
};

export type ImportSessionsResponse = {
  path: string;
  exists: boolean;
  suggested_name: string;
  sessions: ImportConversation[];
};

export type ImportSessionRequest = {
  path: string;
  driver: ImportDriver;
  session_id: string;
  name?: string;
  workspace?: string;
  summary?: string;
  role?: Role;
  speaks_to?: string[];
};

export type ImportSessionResponse = {
  ok: boolean;
  name: string;
  driver: ImportDriver;
  session_id: string;
  path: string;
  message: string;
};

/** List local directories containing native agent conversations on disk. */
export function fetchImportProjects(
  signal: AbortSignal,
  params?: { driver?: ImportDriver; q?: string },
): Promise<ImportProjectsResponse> {
  const search = new URLSearchParams();
  if (params?.driver) search.set('driver', params.driver);
  if (params?.q?.trim()) search.set('q', params.q.trim());
  const query = search.toString();
  return getJSON<ImportProjectsResponse>(
    query ? `/api/import/projects?${query}` : '/api/import/projects',
    signal,
  );
}

/** List resumable native agent conversations for a directory path. */
export function fetchImportSessions(
  signal: AbortSignal,
  params: { path: string; driver?: ImportDriver },
): Promise<ImportSessionsResponse> {
  const search = new URLSearchParams();
  search.set('path', params.path);
  if (params.driver) search.set('driver', params.driver);
  return getJSON<ImportSessionsResponse>(`/api/import/sessions?${search.toString()}`, signal);
}

/** Import and resume an existing native agent conversation as a Flotilla SDK session. */
export function importSession(
  body: ImportSessionRequest,
  signal: AbortSignal,
): Promise<ImportSessionResponse> {
  return postJSON<ImportSessionResponse>('/api/import/session', body, signal);
}

/** Compact relative time label for a UTC ISO timestamp (`just now`, `5m ago`, `2h ago`, `3d ago`). */
export function formatRelativeTime(iso: string | null | undefined, nowMs: number): string {
  if (!iso) return '—';
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return iso;
  const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000));
  if (diffSec < 60) return 'just now';
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHours = Math.floor(diffMin / 60);
  if (diffHours < 24) return `${diffHours}h ago`;
  const diffDays = Math.floor(diffHours / 24);
  if (diffDays < 30) return `${diffDays}d ago`;
  return iso.slice(0, 10);
}
