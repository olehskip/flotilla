import { read, post, postItem, itemAction } from '../../api/client';
import type { Note } from '../notes/model';

/** One shared fact recorded on a workspace. */
export type WorkspaceFact = {
  id: string;
  workspace: string;
  text: string;
  source: string | null;
  by: string;
  by_session: string | null;
  ts: string;
  updated_ts: string | null;
};

/** One file starred by one or more sessions in a workspace. */
export type WorkspaceStarredFile = {
  kind: 'path' | 'abs';
  value: string;
  sessions: string[];
};

/** A workspace: a named group of sessions with its own notes, shared facts and shared starred files (spec W1, W2). */
export type Workspace = {
  id: string;
  name: string;
  sessions: string[];
  notes: Note[];
  facts?: WorkspaceFact[];
  starred_files?: WorkspaceStarredFile[];
};

/** The workspaces in id order (spec W2). */
export const fetchWorkspaces = read<Workspace[]>('/api/workspaces');

export const createWorkspace = post<string, { id: string }>('/api/workspaces', 'name');

/** Rename a workspace and/or set its full list of sessions (spec W1). */
export const updateWorkspace = postItem<{ name?: string; sessions?: string[] }, Workspace>(
  '/api/workspaces/{workspace_id}',
);

export const deleteWorkspace = itemAction('/api/workspaces/{workspace_id}/delete');

/** Add a shared fact to a workspace. */
export const addWorkspaceFact = postItem<
  { text: string; source?: string | null },
  { id: string; fact: WorkspaceFact }
>('/api/workspaces/{workspace_id}/facts');

/** Update a shared workspace fact's text and/or source. */
export const updateWorkspaceFact = postItem<
  { text?: string; source?: string | null },
  WorkspaceFact
>('/api/workspace-facts/{fact_id}');

/** Delete a shared workspace fact. */
export const deleteWorkspaceFact = itemAction<{ id: string }>(
  '/api/workspace-facts/{fact_id}/delete',
);
