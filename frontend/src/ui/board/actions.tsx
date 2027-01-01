import { subscriptions } from './subscriptions';
import { Alert, App } from 'antd';
import { createElement, Fragment, useSyncExternalStore, type ReactNode } from 'react';
type Failure = 'failed' | 'unknown';
type Outcome<T> =
  { status: 'ok'; value: T } | { status: Failure; error: string } | { status: 'cancelled' };
type Action<T> = (signal: AbortSignal) => Promise<T>;
type Options<T> = {
  name: string;
  target?: string;
  timeoutMs?: number;
  success?: string | null | ((value: T) => string | null);
  refresh?: () => unknown;
  classify?: (error: unknown) => Failure;
  inlineError?: boolean | (() => boolean);
};
type Confirmation<T> = Options<T> & {
  key: string;
  action: Action<T>;
  title: ReactNode;
  effect: ReactNode;
  okText: string;
  danger?: boolean;
  background?: boolean;
  dismissSignal?: AbortSignal;
};
/** Distinguish a refused write from a lost reply. */
export function classifyActionError(error: unknown): Failure {
  if (error && typeof error === 'object' && 'status' in error) {
    const { status } = error;
    return status === 408 || status === 502 || status === 504 ? 'unknown' : 'failed';
  }
  const lost = error instanceof Error && ['AbortError', 'TimeoutError'].includes(error.name);
  return error instanceof TypeError || lost ? 'unknown' : 'failed';
}
const pending = new Set<string>();
const errors = new Map<string, string>();
const { subscribe, notify } = subscriptions();
let revision = 0;
function changed() {
  revision++;
  notify();
}
const snapshot = () => revision;
const state = {
  pending: (key: string) => pending.has(key),
  error: (key: string) => errors.get(key) ?? null,
  clearError(key: string) {
    if (errors.delete(key)) changed();
  },
};
/** Reserve the key before opening a dialog or dispatching a request. */
async function guard<T>(key: string, perform: () => Promise<Outcome<T>>): Promise<Outcome<T>> {
  if (pending.has(key)) return { status: 'cancelled' };
  pending.add(key);
  errors.delete(key);
  changed();
  try {
    return await perform();
  } finally {
    pending.delete(key);
    changed();
  }
}
/** Enforce the caller's deadline even if its transport fails to react to abort. */
async function request<T>(action: Action<T>, timeoutMs?: number) {
  const controller = new AbortController();
  if (timeoutMs === undefined) return action(controller.signal);
  let timer: ReturnType<typeof setTimeout>;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      const error = new DOMException('Request timed out', 'TimeoutError');
      controller.abort(error);
      reject(error);
    }, timeoutMs);
  });
  try {
    return await Promise.race([action(controller.signal), deadline]);
  } finally {
    clearTimeout(timer!);
  }
}
/** Report the write independently of any failure refreshing the view afterwards. */
function useWrite() {
  useSyncExternalStore(subscribe, snapshot, snapshot);
  const { message, notification, modal } = App.useApp();
  async function write<T>(key: string, action: Action<T>, options: Options<T>) {
    const { name, target, success, refresh, classify = classifyActionError } = options;
    const label = target ? name + ' ' + target : name;
    let result: Outcome<T>;
    const warn = (suffix: string, description: string) =>
      notification.warning({ title: label + ' — ' + suffix, description });
    try {
      result = { status: 'ok', value: await request(action, options.timeoutMs) };
    } catch (failure) {
      const error = failure instanceof Error ? failure.message : String(failure);
      const status = classify(failure);
      const { inlineError } = options;
      const inline = typeof inlineError === 'function' ? inlineError() : inlineError;
      result = { status, error };
      if (inline) {
        errors.set(key, error);
        changed();
      }
      if (status === 'failed') {
        if (!inline) notification.error({ title: label, description: error });
        return result;
      }
      warn('outcome unknown', error);
    }
    if (result.status === 'ok') {
      const text = typeof success === 'function' ? success(result.value) : success;
      if (text) void message.success(text);
    }
    try {
      if (refresh) await request(async () => refresh(), 30_000);
    } catch (failure) {
      warn('refresh failed', String(failure));
    }
    return result;
  }
  return { write, modal };
}

export function useAction() {
  const { write } = useWrite();
  const run = <T,>(key: string, action: Action<T>, options: Options<T>) =>
    guard(key, () => write(key, action, options));
  return { ...state, run };
}
/** Keep a refused foreground action in the dialog for an explicit retry. */
export function useConfirmAction() {
  const { write, modal } = useWrite();
  function run<T>(options: Confirmation<T>) {
    const { key, title, effect, okText, danger, background, action, dismissSignal } = options;
    const confirm = () =>
      new Promise<Outcome<T>>((resolve, reject) => {
        let last: Outcome<T> = { status: 'cancelled' };
        let submitting = false;
        if (dismissSignal?.aborted) return resolve(last);
        const foreground = () => !background && !dismissSignal?.aborted;
        const cleanup = () => dismissSignal?.removeEventListener('abort', dismiss);
        function finish(result: Outcome<T>) {
          cleanup();
          resolve(result);
        }
        const cancel = () => {
          if (!submitting) finish(last);
        };
        function dismiss() {
          dialog.update({ transitionName: '', maskTransitionName: '' });
          dialog.destroy();
          cancel();
        }
        function update(loading: boolean, content = effect) {
          dialog.update({
            keyboard: !loading,
            cancelButtonProps: { disabled: loading },
            okButtonProps: { danger, loading },
            content,
          });
        }
        async function submit(close: () => void) {
          if (submitting) return;
          submitting = true;
          if (background) close();
          else update(true);
          state.clearError(key);
          const result = await write(key, action, { ...options, inlineError: foreground });
          if (foreground() && result.status === 'failed') {
            last = result;
            submitting = false;
            const alert = <Alert type="error" showIcon title={result.error} />;
            return update(false, createElement(Fragment, null, effect, alert));
          }
          if (foreground()) close();
          finish(result);
        }
        const dialog = modal.confirm({
          title,
          content: effect,
          okText,
          focusable: { autoFocusButton: danger ? 'cancel' : 'ok' },
          okButtonProps: { danger },
          mask: { closable: false },
          onCancel: cancel,
          onOk(close: () => void) {
            void submit(close).catch((error) => {
              cleanup();
              reject(error);
            });
          },
        });
        dismissSignal?.addEventListener('abort', dismiss, { once: true });
      });
    return guard(key, confirm);
  }
  return { ...state, run };
}
