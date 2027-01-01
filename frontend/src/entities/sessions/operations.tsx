import type { useAction, useConfirmAction } from '#board-ui';
import { Checkbox, Flex, Input, Button, Typography } from 'antd';
import type { ReactNode } from 'react';
import * as api from './model';
import type { BoardRunningSubagent, Effort, MemoryFields, SessionRow, Snapshot } from './model';

type Confirm = ReturnType<typeof useConfirmAction>;
type Act = ReturnType<typeof useAction>;
type Refresh = () => Promise<unknown>;
type Subagents = readonly BoardRunningSubagent[];

/** Keep editor shortcuts and action feedback consistent for Markdown fields. */
export function editorActions(
  act: Act,
  key: string,
  label: string,
  save: () => Promise<void>,
  done: () => void,
  { disabled = false, showCount = false } = {},
) {
  const pending = act.pending(key);
  const cancel = () => {
    act.clearError(key);
    done();
  };
  function onKeyDown(event: React.KeyboardEvent) {
    if (event.key === 'Escape') cancel();
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) void save();
  }
  const actions = (
    <>
      {act.error(key) && <Typography.Text type="danger">{act.error(key)}</Typography.Text>}
      {/* Room for the character count, which sits under the text box. */}
      <Flex gap={8} style={showCount ? { marginTop: 16 } : undefined}>
        <Button
          type="primary"
          title="Ctrl+Enter"
          disabled={disabled}
          loading={pending}
          onClick={save}
        >
          {label}
        </Button>
        <Button title="Esc" disabled={pending} onClick={cancel}>
          Cancel
        </Button>
      </Flex>
    </>
  );
  return { onKeyDown, actions };
}

export function modalLock(busy: boolean) {
  return {
    closable: !busy,
    keyboard: !busy,
    mask: { closable: !busy },
    cancelButtonProps: { disabled: busy },
  };
}

const actionKey = (action: string) => (name: string) => `${action}:${name}`;
const itemKey = (action: string) => (name: string, id: string) => `${action}:${name}:${id}`;
export const sendKey = actionKey('send');
export const interruptKey = actionKey('interrupt');
export const stopKey = actionKey('stop');
export const resumeKey = actionKey('resume');
export const reloadKey = actionKey('reload');
export const renameKey = actionKey('rename');
export const forgetKey = actionKey('forget');
export const flagsKey = actionKey('flags');
export const summaryKey = actionKey('summary');
export const safeClearKey = actionKey('safe-clear');
export const restoreKey = itemKey('restore');
export const modelKey = actionKey('model');
export const effortKey = actionKey('effort');
export const queueKey = itemKey('queue');
export const memoryKey = itemKey('memory');
export const deleteMemoryKey = itemKey('delete-memory');
export const newMemoryKey = actionKey('new-memory');
export const memoryIndexKey = actionKey('memory-index');
export const undoMemoryKey = actionKey('undo-memory');

export const SNAPSHOT_TIMEOUT_MS = 7 * 60_000;
export const RESUME_TIMEOUT_MS = 4 * 60_000;
export const RELOAD_TIMEOUT_MS = RESUME_TIMEOUT_MS;

const options = (name: string, target: string, refresh: Refresh) => ({
  name,
  target,
  refresh,
  timeoutMs: 15000,
  success: null,
});
const editor = (name: string, target: string, refresh: Refresh) => ({
  ...options(name, target, refresh),
  inlineError: true,
});
const message = (reply: { message: string }) => reply.message;

export function send(
  act: Act,
  name: string,
  text: string,
  refresh: Refresh,
  key = sendKey(name),
  success: string | null = `Queued for ${name}`,
  expectedDraftVersion?: string,
) {
  return act.run(
    key,
    (signal) => api.sendText(name, text, signal, undefined, expectedDraftVersion),
    {
      ...editor('Send to', name, refresh),
      success,
    },
  );
}
export function cancelItem(act: Act, name: string, id: string, refresh: Refresh) {
  return act.run(
    queueKey(name, id),
    (signal) => api.cancelQueued(name, id, signal),
    options('Cancel message to', name, refresh),
  );
}
export function switchModel(act: Act, name: string, model: string, refresh: Refresh) {
  return act.run(modelKey(name), (signal) => api.setModel(name, model, signal), {
    ...options('Switch the model of', name, refresh),
    success: `${name} now uses ${model}`,
  });
}
export function rename(
  act: Act,
  name: string,
  next: string,
  refresh: Refresh,
  onSuccess?: () => void,
) {
  return act.run(
    renameKey(name),
    async (signal) => {
      const reply = await api.renameSession(name, next, signal);
      onSuccess?.();
      return reply;
    },
    { ...editor('Rename', name, refresh), success: message },
  );
}

function saveField<T, R>(
  key: (name: string) => string,
  label: string,
  save: (name: string, value: T, signal: AbortSignal) => Promise<R>,
) {
  return (act: Act, name: string, value: T, refresh: Refresh) =>
    act.run(key(name), (signal) => save(name, value, signal), editor(label, name, refresh));
}
export const saveFlags = saveField(flagsKey, 'Set flags of', api.setFlags);
export const saveSummary = saveField(summaryKey, 'Save summary of', api.setSummary);
export const saveIndex = saveField(memoryIndexKey, 'Save memory index of', api.saveMemoryIndex);

function memoryEditor<T>(
  key: (name: string, file: string) => string,
  label: string,
  save: (name: string, file: string, fields: T, signal: AbortSignal) => Promise<unknown>,
) {
  return (act: Act, name: string, file: string, fields: T, refresh: Refresh) =>
    act.run(
      key(name, file),
      (signal) => save(name, file, fields, signal),
      editor(label, file, refresh),
    );
}
export const saveMemory = memoryEditor<Partial<MemoryFields>>(
  memoryKey,
  'Save memory',
  api.saveMemoryFile,
);
export const createMemory = memoryEditor<MemoryFields>(
  newMemoryKey,
  'Add memory',
  api.createMemoryFile,
);

export function subagentCancelWarning(subagents?: Subagents): string | null {
  if (!subagents?.length) return null;
  const count = subagents.length;
  const names = subagents.map((item) => item.name || item.id).join(', ');
  const noun = count === 1 ? 'running subagent' : 'running subagents';
  return `This also cancels ${count} ${noun} (${names}), which can't be resumed.`;
}

/** Only runner-reported work can be cancelled. Delegates outlive a driver interrupt. */
export function affectedSubagents(session: SessionRow, endsRunner = false) {
  if (!session.running || session.hibernated) return [];
  return (session.running_subagents ?? []).filter(
    (item) => item.reported !== false && (endsRunner || item.kind !== 'delegate'),
  );
}

export function confirmationEffect(description: ReactNode, subagents?: Subagents) {
  const warning = subagentCancelWarning(subagents);
  return (
    <>
      <p>{description}</p>
      {warning && (
        <p style={{ overflowWrap: 'anywhere' }}>
          <strong>{warning}</strong>
        </p>
      )}
    </>
  );
}

function runner(name: string, target: string, refresh: Refresh) {
  return {
    ...options(name, target, refresh),
    title: `${name} ${target}?`,
    okText: `${name} session`,
    success: message,
  };
}

export function interrupt(confirm: Confirm, session: SessionRow, refresh: Refresh) {
  const { name } = session;
  return confirm.run({
    ...runner('Interrupt', name, refresh),
    key: interruptKey(name),
    action: (signal) => api.interruptSession(name, signal),
    effect: confirmationEffect(
      `flotilla tells the runner of ${name} to interrupt. The agent stops its current turn: a running tool call or answer is cut off and not resumed. The session keeps running and waits for the next prompt.`,
      affectedSubagents(session),
    ),
  });
}

export function stop(confirm: Confirm, session: SessionRow, refresh: Refresh) {
  const { name, hibernated } = session;
  return confirm.run({
    ...runner('Stop', name, refresh),
    key: stopKey(name),
    danger: true,
    action: (signal) => api.stopSession(name, signal),
    effect: hibernated ? (
      <p>Mark {name} as stopped and disable automatic wake until you resume it.</p>
    ) : (
      confirmationEffect(
        <>
          flotilla tells the runner of {name} to stop: it disconnects and exits. The current turn
          and background tasks end. The conversation stays; use Resume or{' '}
          <code>flotilla resume {name}</code> to start it again.
        </>,
        affectedSubagents(session, true),
      )
    ),
  });
}

export function resume(confirm: Confirm, { name, hibernated }: SessionRow, refresh: Refresh) {
  return confirm.run({
    ...runner(hibernated ? 'Wake' : 'Resume', name, refresh),
    key: resumeKey(name),
    action: (signal) => api.resumeSession(name, signal),
    timeoutMs: RESUME_TIMEOUT_MS,
    background: true,
    effect: confirmationEffect(
      `flotilla starts the runner for ${name} again, resuming its conversation with its current prompt and settings.`,
    ),
  });
}

export function forget(confirm: Confirm, { name }: SessionRow, refresh: Refresh) {
  return confirm.run({
    ...runner('Forget', name, refresh),
    key: forgetKey(name),
    action: (signal) => api.forgetSession(name, signal),
    danger: true,
    effect: confirmationEffect(
      `${name} disappears from the board, the graph and the attention count. Its log events, messages and transcript stay on disk, and so does a worktree it was started in. This cannot be undone from the page.`,
    ),
  });
}

export function reload(confirm: Confirm, session: SessionRow, refresh: Refresh) {
  const { name, status } = session;
  const count = session.delegates_running ?? 0;
  const busy = status === 'busy';
  return confirm.run({
    ...runner('Reload', name, refresh),
    key: reloadKey(name),
    action: (signal) => api.reloadSession(name, busy || count > 0, signal),
    timeoutMs: RELOAD_TIMEOUT_MS,
    background: true,
    effect: confirmationEffect(
      `${name} resumes the same conversation in a new runner with the current flotilla code and prompts. Background tasks end.` +
        (busy ? ` The current turn of ${name} is interrupted first.` : '') +
        (count > 0 ? ` Stops ${count} running ${count === 1 ? 'delegate' : 'delegates'}.` : ''),
      affectedSubagents(session, true),
    ),
  });
}

export function switchEffort(
  confirm: Confirm,
  session: SessionRow,
  effort: Effort,
  refresh: Refresh,
) {
  const { name, status } = session;
  const busy = status === 'busy';
  return confirm.run({
    ...options('Switch the effort of', name, refresh),
    key: effortKey(name),
    title: `Switch ${name} to effort ${effort}?`,
    okText: busy ? 'Interrupt and switch' : 'Switch effort',
    action: (signal) => api.setEffort(name, effort, busy, signal),
    timeoutMs: 120_000,
    background: true,
    success: `${name} now runs with effort ${effort}`,
    effect: confirmationEffect(
      (busy ? `${name} is busy: its current turn is interrupted first. ` : '') +
        `${name} will use effort ${effort} on its next turn. If the driver reconnects, background tasks end.`,
      affectedSubagents(session),
    ),
  });
}

const snapshotOptions = (name: string, target: string, refresh: Refresh) => ({
  ...runner(name, target, refresh),
  okText: name,
  timeoutMs: SNAPSHOT_TIMEOUT_MS,
  background: true,
});

export function safeClear(
  confirm: Confirm,
  session: SessionRow,
  refresh: Refresh,
  withHandoff = true,
) {
  const { name } = session;
  const compactId = `safe-clear-compact-${name}`;
  const promptId = `safe-clear-prompt-${name}`;
  let prompt = '';
  const supportsHandoff = api.can(session, 'compact_clear');
  let compact = supportsHandoff && withHandoff;
  return confirm.run({
    ...snapshotOptions(withHandoff ? 'Safe compact' : 'Safe clear', name, refresh),
    key: safeClearKey(name),
    action: (signal) => api.clearSession(name, prompt, signal, compact),
    effect: (
      <Flex vertical gap={8}>
        <p>{`Saves the whole conversation of ${name} as the next snapshot, then starts a fresh conversation. A busy turn is interrupted first. Name, notes, summary, messages and workspaces stay.`}</p>
        {supportsHandoff && (
          <Flex vertical gap={4}>
            <Checkbox
              aria-describedby={compactId}
              defaultChecked={compact}
              onChange={(event) => {
                compact = event.target.checked;
              }}
            >
              With handoff
            </Checkbox>
            <span className="pk-text-secondary" id={compactId}>
              The fresh conversation starts with a handoff from the previous one. Untick for an
              empty conversation.
            </span>
          </Flex>
        )}
        <label className="pk-text-secondary" htmlFor={promptId}>
          First message
        </label>
        <Input.TextArea
          id={promptId}
          aria-label="First message"
          placeholder="Optional"
          autoSize={{ minRows: 2, maxRows: 8 }}
          onChange={(event) => {
            prompt = event.target.value;
          }}
        />
      </Flex>
    ),
  });
}
export function restore(
  confirm: Confirm,
  { name }: SessionRow,
  { version, ts }: Snapshot,
  refresh: Refresh,
) {
  return confirm.run({
    ...snapshotOptions('Restore', name, refresh),
    key: restoreKey(name, version),
    title: `Restore ${name} to ${version}?`,
    action: (signal) => api.restoreSnapshot(name, version, signal),
    effect: confirmationEffect(
      `Saves the current conversation of ${name} as the next snapshot, then resumes ${name} on a copy of ${version} (${api.snapshotTime(ts)}). A busy turn is interrupted first.`,
    ),
  });
}
export function deleteMemory(confirm: Confirm, name: string, file: string, refresh: Refresh) {
  return confirm.run({
    ...options('Delete memory', file, refresh),
    key: deleteMemoryKey(name, file),
    title: `Delete the memory ${file}?`,
    okText: 'Delete memory',
    danger: true,
    action: (signal) => api.deleteMemoryFile(name, file, signal),
    success: `Deleted ${file}`,
    effect: confirmationEffect(
      `flotilla removes ${file} from the memory folder of ${name}'s project, which every session of that project shares, and its line from MEMORY.md. A copy is kept: Undo, before any other memory change, puts the file back.`,
    ),
  });
}
export function undoMemoryChange(confirm: Confirm, name: string, refresh: Refresh) {
  return confirm.run({
    ...options('Undo memory change of', name, refresh),
    key: undoMemoryKey(name),
    title: `Undo the last memory change of ${name}?`,
    okText: 'Undo change',
    action: (signal) => api.undoMemory(name, signal),
    success: 'Memory change undone',
    effect: confirmationEffect(
      `flotilla puts back, as it was before, the file of the last change or delete in the memory folder of ${name}'s project, whoever made that change.`,
    ),
  });
}
