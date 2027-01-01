import { useStableCallback } from '../../ui/useStableCallback';
import { keepEqual } from '../../api/keepEqual';
import { useRefresh, useSessionResource } from '../sessions/useSessionResource';
import { usePolling, type Resource } from '#board-ui';
import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useBoard } from '../sessions/board';
import { fetchMessagesAfter, sessionOf, type MessageRow } from '../messages/model';
import {
  alertSpec,
  fetchTelegram,
  fetchUserAlerts,
  markAlertSeen,
  readAlert,
  type ApiUserAlert,
  type Telegram,
  type UserAlert,
} from './model';
import { toastsLive, useNotifyPrefs, type NotifyPrefs } from './prefs';

const pollOptions = { intervalMs: 3000, timeoutMs: 10_000 };
const TELEGRAM_POLL_MS = 5000;
const FIRST_PAGE = 200;
const KEEP_MESSAGES = 1000;

/** One toast in the corner (spec O1, O5, TG2). */
export type Toast =
  | { id: string; type: 'message'; key: string; overdue?: boolean }
  | { id: string; type: 'alert'; alertId: string }
  | { id: string; type: 'telegram'; requestId: string };

export type DrawerTarget = { type: 'message'; key: string } | { type: 'alert'; id: string };

type Notify = {
  messages: Map<string, MessageRow>;
  /** Messages that arrived while toasts were off or muted, newest first (O3). */
  missed: string[];
  clearMissed: () => void;
  alerts: UserAlert[];
  telegram: Resource<Telegram>;
  refreshMessages: () => Promise<unknown>;
  refreshTelegram: () => Promise<unknown>;
  refreshAlerts: () => Promise<unknown>;
  recordAlertSeen: (id: string | string[], outcome?: QuestionOutcome) => void;
  toasts: Toast[];
  /** Close one toast; marks an alert toast seen unless `opts?.seen === false`. */
  closeToast: (id: string, opts?: { seen?: boolean }) => void;
  /** Close every toast, shown and waiting, and mark any alert toasts among them seen. */
  closeAllToasts: () => void;
  drawer: DrawerTarget | null;
  openDrawer: (target: DrawerTarget | null) => void;
};

export type QuestionOutcome =
  { dismissed_ts: string } | { resolution: NonNullable<ApiUserAlert['data']['resolution']> };

const NotifyContext = createContext<Notify | null>(null);

export function useNotify(): Notify {
  const value = useContext(NotifyContext);
  if (!value) throw new Error('useNotify needs a NotifyProvider above it');
  return value;
}

/** Read notifications when inside `NotifyProvider`, or null in isolated renders. */
export function useOptionalNotify(): Notify | null {
  return useContext(NotifyContext);
}

/** Whether a message passes the user-send, kinds, and workspace filters (O3, phone-toasts D9). */
function wanted(row: MessageRow, prefs: NotifyPrefs, workspaceSessions: string[] | null) {
  if (row.via === 'user') return false;
  if (prefs.kinds && !prefs.kinds.includes(row.kind ?? '')) return false;
  if (!workspaceSessions) return true;
  return [row.from, row.to].some((end) => workspaceSessions.includes(sessionOf(end)));
}

export function NotifyProvider({ children }: { children: ReactNode }) {
  const prefs = useNotifyPrefs();
  const { board, workspaces } = useBoard();
  const [messages, setMessages] = useState(new Map<string, MessageRow>());
  const [missed, setMissed] = useState<string[]>([]);
  const [rawAlerts, setAlerts] = useState<ApiUserAlert[]>([]);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [drawer, openDrawer] = useState<DrawerTarget | null>(null);
  const latest = useRef({ prefs, board: board.data, workspaces: workspaces.data });
  latest.current = { prefs, board: board.data, workspaces: workspaces.data };
  // Idle and usage clocks change on board polls. Only names and IDs affect alert routing.
  const identities = useMemo(
    () =>
      JSON.stringify(
        Object.entries(board.data?.sessions ?? {}).map(([name, session]) => [name, session.id]),
      ),
    [board.data?.sessions],
  );
  const nameOf = useMemo(() => {
    const pairs: [string, string | null][] = JSON.parse(identities);
    const names = new Map<string, string>();
    for (const [name, id] of pairs) if (id) names.set(id, name);
    for (const [name] of pairs) names.set(name, name);
    return (session: string) => names.get(session) ?? session;
  }, [identities]);
  const alerts = useMemo(() => rawAlerts.map((raw) => readAlert(raw, nameOf)), [rawAlerts, nameOf]);
  const cursor = useRef<string | null>(null);
  const alertCursor = useRef<string | null>(null);
  const known = useRef(new Map<string, MessageRow>());
  const knownAlerts = useRef(new Map<string, ApiUserAlert>());
  const firstAlertTs = useRef(-Infinity);
  const shownTelegram = useRef(new Set<string>()).current;
  const toastsRef = useRef(toasts);
  toastsRef.current = toasts;

  const publishAlerts = () =>
    setAlerts(
      [...knownAlerts.current.values()].sort((a, b) => Date.parse(b.ts) - Date.parse(a.ts)),
    );

  const push = (toast: Toast) =>
    setToasts((current) =>
      current.some((item) => item.id === toast.id) ? current : [toast, ...current],
    );

  function dismiss(ids: Set<string>) {
    if (ids.size) setToasts((current) => current.filter((toast) => !ids.has(toast.id)));
  }

  const messagesPoll = usePolling(async (signal) => {
    const first = cursor.current === null;
    const page = await fetchMessagesAfter(
      { limit: FIRST_PAGE, after: cursor.current ?? '' },
      signal,
    );
    cursor.current = page.cursor;
    const { prefs: now, workspaces: spaces } = latest.current;
    const sessions = now.workspace
      ? (spaces?.find((space) => space.id === now.workspace)?.sessions ?? [])
      : null;
    const live = toastsLive(now, Date.now());
    const fresh: string[] = [];
    const dismissed = new Set<string>();
    for (const row of page.items) {
      const before = known.current.get(row.key);
      known.current.set(row.key, row);
      if (row.via === 'flotilla' && row.state !== 'overdue') {
        dismissed.add(`m:${row.key}:overdue`);
      }
      if (first || !wanted(row, now, sessions)) continue;
      const becameOverdue =
        before?.via === 'flotilla' &&
        row.via === 'flotilla' &&
        before.state !== 'overdue' &&
        row.state === 'overdue';
      if (before && !becameOverdue) continue;
      const bypassMessagePreference =
        row.via === 'flotilla' && (row.kind === 'refuse' || row.state === 'overdue');
      if (!live || (!now.messages && !bypassMessagePreference)) {
        fresh.push(row.key);
        continue;
      }
      push({
        id: `m:${row.key}:${becameOverdue ? 'overdue' : 'new'}`,
        type: 'message',
        key: row.key,
        overdue: becameOverdue,
      });
    }
    dismiss(dismissed);
    if (known.current.size > KEEP_MESSAGES) {
      const newest = [...known.current.values()]
        .sort((a, b) => Date.parse(b.sent) - Date.parse(a.sent))
        .slice(0, KEEP_MESSAGES);
      known.current = new Map(newest.map((row) => [row.key, row]));
    }
    if (page.items.length) setMessages(new Map(known.current));
    if (fresh.length)
      setMissed((current) => [...new Set([...fresh.reverse(), ...current])].slice(0, 200));
  }, pollOptions);

  const alertPoll = usePolling(async (signal) => {
    const first = alertCursor.current === null;
    const page = await fetchUserAlerts(alertCursor.current ?? '', signal);
    alertCursor.current = page.cursor;
    const dismissed = new Set<string>();
    for (const raw of page.items) {
      const before = knownAlerts.current.get(raw.id);
      // A cursor response can predate a confirmed read or question action.
      if (before?.seen) raw.seen = true;
      if (
        before?.kind === 'question' &&
        (before.resolved || before.resolved_ts) &&
        !raw.resolved &&
        !raw.resolved_ts
      ) {
        raw.resolved = true;
        raw.data = before.data;
      }
      knownAlerts.current.set(raw.id, raw);
      const alert = readAlert(raw, nameOf);
      const ts = Date.parse(alert.ts);
      if (first && !Number.isNaN(ts)) firstAlertTs.current = Math.max(firstAlertTs.current, ts);
      // knownAlerts retains every id, including the first page. Older pages are history.
      if (alert.resolved || alert.seen) dismissed.add(`a:${alert.id}`);
      else if (!first && !before && !(ts < firstAlertTs.current)) schedule(alert);
    }
    dismiss(dismissed);
    if (page.items.length) publishAlerts();
  }, pollOptions);

  function setSeen(id: string, timestamp: string) {
    const prior = knownAlerts.current.get(id);
    if (!prior || prior.seen || prior.seen_ts) return;
    knownAlerts.current.set(id, { ...prior, seen_ts: timestamp });
    return prior;
  }

  /** Apply a read already recorded by the action on serve, before the next refresh. */
  const recordAlertSeen = useStableCallback((id: string | string[], outcome?: QuestionOutcome) => {
    const ids = Array.isArray(id) ? id : [id];
    for (const key of ids) {
      const prior = knownAlerts.current.get(key);
      if (!prior) continue;
      knownAlerts.current.set(
        key,
        outcome
          ? { ...prior, seen: true, resolved: true, data: { ...prior.data, ...outcome } }
          : { ...prior, seen: true },
      );
    }
    publishAlerts();
    dismiss(new Set(ids.map((key) => `a:${key}`)));
  });

  /** Optimistically mark alert toasts seen locally and persist on serve (toasts-come-back D2). */
  function markAlertsSeen(alertIds: string[]) {
    const now = new Date().toISOString();
    const unseen = [...new Set(alertIds)].flatMap((id) => setSeen(id, now) ?? []);
    if (!unseen.length) return;
    publishAlerts();
    const writes = unseen.map(({ id }) => markAlertSeen(id, AbortSignal.timeout(10_000)));
    void Promise.allSettled(writes).then((results) => {
      let restored = false;
      results.forEach((result, i) => {
        const prior = unseen[i];
        if (
          result.status === 'rejected' &&
          !knownAlerts.current.get(prior.id)?.seen &&
          knownAlerts.current.get(prior.id)?.seen_ts === (prior.seen_ts ?? now)
        ) {
          knownAlerts.current.set(prior.id, prior);
          restored = true;
        }
      });
      if (restored) publishAlerts();
      alertPoll.refresh();
    });
  }

  /** Toast an alert now, or a long tool call once it has run as long as the setting says. */
  function schedule(alert: UserAlert) {
    const now = latest.current.prefs;
    if (!now.alerts[alert.kind] || !toastsLive(now, Date.now())) return;
    const spec = alertSpec(alert);
    const threshold = spec.threshold?.(alert.data);
    if (threshold !== undefined && !now.thresholds.includes(threshold)) return;
    const toast: Toast = { id: `a:${alert.id}`, type: 'alert', alertId: alert.id };
    const since = spec.since?.(alert.data);
    if (!since) return push(toast);
    const due = Date.parse(since) + now.longToolMinutes * 60_000 - Date.now();
    if (due <= 0) push(toast);
    else window.setTimeout(() => push(toast), due);
  }

  const { resource: telegram, polling: telegramPoll } = useSessionResource(
    async (signal, previous: Telegram | null) => {
      const data = await fetchTelegram(signal);
      if (data === null) throw new Error('Empty Telegram settings response');
      const reply = keepEqual(previous, data);
      for (const request of reply.pending) {
        if (shownTelegram.has(request.request_id)) continue;
        shownTelegram.add(request.request_id);
        if (!toastsLive(latest.current.prefs, Date.now())) continue;
        push({
          id: `t:${request.request_id}`,
          type: 'telegram',
          requestId: request.request_id,
        });
      }
      return reply;
    },
    { intervalMs: TELEGRAM_POLL_MS, timeoutMs: 10_000 },
  );

  // A Telegram request no longer pending (accepted, rejected, expired) leaves its toast.
  const pending = telegram.data?.pending;
  useEffect(() => {
    if (!pending) return;
    const open = new Set(pending.map((request) => request.request_id));
    setToasts((current) =>
      current.filter((toast) => toast.type !== 'telegram' || open.has(toast.requestId)),
    );
  }, [pending]);

  const refreshMessages = useRefresh(messagesPoll);
  const refreshTelegram = useRefresh(telegramPoll);
  const refreshAlerts = useRefresh(alertPoll);
  const closeToast = useStableCallback<Parameters<Notify['closeToast']>, void>((id, opts) => {
    const target = toastsRef.current.find((toast) => toast.id === id);
    toastsRef.current = toastsRef.current.filter((toast) => toast.id !== id);
    setToasts((current) => current.filter((toast) => toast.id !== id));
    if (target?.type === 'alert' && opts?.seen !== false) markAlertsSeen([target.alertId]);
  });
  const closeAllToasts = useStableCallback(() => {
    const alertIds = toastsRef.current
      .filter((toast): toast is Extract<Toast, { type: 'alert' }> => toast.type === 'alert')
      .map((toast) => toast.alertId);
    toastsRef.current = [];
    setToasts([]);
    if (alertIds.length) markAlertsSeen(alertIds);
  });
  const value = useMemo<Notify>(
    () => ({
      messages,
      missed,
      clearMissed: () => setMissed([]),
      alerts,
      telegram,
      refreshMessages,
      refreshTelegram,
      refreshAlerts,
      recordAlertSeen,
      toasts,
      closeToast,
      closeAllToasts,
      drawer,
      openDrawer,
    }),
    [
      messages,
      missed,
      alerts,
      telegram,
      refreshMessages,
      refreshTelegram,
      refreshAlerts,
      recordAlertSeen,
      toasts,
      closeToast,
      closeAllToasts,
      drawer,
    ],
  );
  return <NotifyContext.Provider value={value}>{children}</NotifyContext.Provider>;
}
