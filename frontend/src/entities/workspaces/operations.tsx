import { noteLabel as factLabel } from '../notes/operations';
import type { useAction, useConfirmAction } from '#board-ui';
import { closeWorkspaceTabs } from '../../app/tabs';
import * as api from './model';
import type { Workspace, WorkspaceFact } from './model';

type Confirm = ReturnType<typeof useConfirmAction>;
type Act = ReturnType<typeof useAction>;
type Refresh = () => Promise<unknown>;
type FactInput = Pick<WorkspaceFact, 'text'> & { source?: string | null };

export const NEW_WORKSPACE_KEY = 'new-workspace';
export const renameWorkspaceKey = (id: string) => `rename-workspace:${id}`;
export const deleteWorkspaceKey = (id: string) => `delete-workspace:${id}`;
export const workspaceSessionsKey = (id: string) => `workspace-sessions:${id}`;
export const sessionWorkspacesKey = (name: string) => `session-workspaces:${name}`;
export const addFactKey = (workspaceId: string) => `add-workspace-fact:${workspaceId}`;
export const factKey = (factId: string) => `workspace-fact:${factId}`;
export const deleteFactKey = (factId: string) => `delete-workspace-fact:${factId}`;

export { factLabel };

const options = (name: string, refresh: Refresh) => ({
  name,
  refresh,
  timeoutMs: 15_000,
  success: null,
});
const form = (name: string, refresh: Refresh) => ({ ...options(name, refresh), inlineError: true });

export function create(act: Act, name: string, refresh: Refresh) {
  return act.run(NEW_WORKSPACE_KEY, (signal) => api.createWorkspace(name, signal), {
    ...form('New workspace', refresh),
    target: name,
    success: `Workspace ${name} added`,
  });
}

export function rename(act: Act, { id, name: target }: Workspace, name: string, refresh: Refresh) {
  return act.run(renameWorkspaceKey(id), (signal) => api.updateWorkspace(id, { name }, signal), {
    ...form('Rename workspace', refresh),
    target,
    success: `Workspace ${target} renamed to ${name}`,
  });
}

export function remove(confirm: Confirm, workspace: Workspace, refresh: Refresh) {
  const { id, name, notes, sessions } = workspace;
  return confirm.run({
    ...options('Delete workspace', refresh),
    key: deleteWorkspaceKey(id),
    title: `Delete workspace ${name}?`,
    effect: (
      <p>
        The workspace {name} and its {notes.length} notes are removed. Its {sessions.length}{' '}
        sessions stay on the board and in their other workspaces. This cannot be undone from the
        page.
      </p>
    ),
    okText: 'Delete workspace',
    target: name,
    danger: true,
    action: async (signal) => {
      const result = await api.deleteWorkspace(id, signal);
      closeWorkspaceTabs(id);
      return result;
    },
    success: `Workspace ${name} deleted`,
  });
}

export function setSessions(
  act: Act,
  { id, name }: Workspace,
  sessions: string[],
  refresh: Refresh,
) {
  const save = (signal: AbortSignal) => api.updateWorkspace(id, { sessions }, signal);
  return act.run(workspaceSessionsKey(id), save, {
    ...options('Change sessions of', refresh),
    target: name,
  });
}

export function setWorkspacesOf(
  act: Act,
  name: string,
  chosen: string[],
  workspaces: Workspace[],
  refresh: Refresh,
) {
  const changed = workspaces.filter(
    ({ sessions, id }) => sessions.includes(name) !== chosen.includes(id),
  );
  async function save(signal: AbortSignal) {
    for (const { id, sessions } of changed) {
      const next = chosen.includes(id) ? [...sessions, name] : sessions.filter((s) => s !== name);
      await api.updateWorkspace(id, { sessions: next }, signal);
    }
  }
  return act.run(sessionWorkspacesKey(name), save, {
    ...form('Change workspaces of', refresh),
    target: name,
  });
}

export function addFact(act: Act, id: string, input: FactInput, refresh: Refresh) {
  const save = (signal: AbortSignal) => api.addWorkspaceFact(id, input, signal);
  return act.run(addFactKey(id), save, form('Add workspace fact', refresh));
}

export function editFact(
  act: Act,
  fact: WorkspaceFact,
  changes: Partial<FactInput>,
  refresh: Refresh,
) {
  const save = (signal: AbortSignal) => api.updateWorkspaceFact(fact.id, changes, signal);
  return act.run(factKey(fact.id), save, {
    ...form('Edit workspace fact', refresh),
    target: factLabel(fact),
  });
}

export function removeFact(confirm: Confirm, fact: WorkspaceFact, refresh: Refresh) {
  const target = factLabel(fact);
  return confirm.run({
    ...options('Delete workspace fact', refresh),
    key: deleteFactKey(fact.id),
    title: 'Delete this workspace fact?',
    effect: (
      <p>The fact “{target}” is removed from the workspace. This cannot be undone from the page.</p>
    ),
    okText: 'Delete fact',
    target,
    danger: true,
    action: (signal) => api.deleteWorkspaceFact(fact.id, signal),
  });
}
