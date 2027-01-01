import { client, json, read, post, postItem, itemAction } from '../../api/client';
import type { AskQuestion, SecretRequest } from '../sessions/chat';
import type { ProviderIncident } from '../sessions/model';
import type { TelegramKind, UserAlertKind } from './alertRegistry';

export * from './alertRegistry';

type ProviderAlertStatus = ProviderIncident['status'] | 'closed';
type ManagerDecision =
  import('../../api/schema').components['schemas']['ManagerDecision']['decision'];
type ManagerDecisionStatus = 'starting' | 'started' | 'applied' | 'denied' | 'failed';
export type ManagerDecisionResult = {
  request_id: string;
  status: ManagerDecisionStatus;
  session_id?: string;
  detail?: string;
};

type AlertOption = string | AskQuestion['options'][number];
export type AlertQuestion = Partial<Omit<AskQuestion, 'options'>> & { options?: AlertOption[] };

type TextFields<K extends string> = Partial<Record<K, string>>;
type NullableText<K extends string> = Partial<Record<K, string | null>>;
type RoutedQuestion = TextFields<'driver_question_id' | 'approval_id' | 'question_id'> &
  NullableText<
    'routed_to' | 'routed_to_id' | 'routed_message_id' | 'escalated_from' | 'escalated_from_id'
  > &
  NullableText<'escalated_reason' | 'escalated_ts' | 'dismissed_ts'> & {
    resolution?: NullableText<'answer' | 'answered_by' | 'answered_by_id' | 'decision_kind'> & {
      reason?: string;
      answered_via?: 'user' | 'manager' | null;
    };
    multi?: boolean;
    questions?: AlertQuestion[];
    options?: AlertOption[];
  };
type ManagerFields = TextFields<
  'request_id' | 'driver' | 'summary' | 'new_name' | 'target_name' | 'snapshot'
> &
  NullableText<'model' | 'effort' | 'dir' | 'repo' | 'base' | 'workspace' | 'prompt_preview'> & {
    speaks_to?: string[];
    interrupt?: boolean;
    action?: 'add' | 'remove';
    a?: string;
    b?: string;
    detail?: string;
  };

/** Raw alert payload. Session names can change while session_id stays stable. */
export type ApiUserAlert = {
  id: string;
  kind: UserAlertKind;
  session: string | null;
  session_id?: string | null;
  text: string;
  ts: string;
  seen_ts?: string | null;
  resolved_ts?: string | null;
  seen?: boolean;
  resolved?: boolean;
  data: Partial<Omit<SecretRequest, 'name' | 'session' | 'session_id' | 'state' | 'id' | 'ts'>> &
    RoutedQuestion &
    ManagerFields &
    TextFields<
      'source' | 'kind' | 'tool_use_id' | 'tool' | 'input' | 'since' | 'error_id' | 'limit'
    > &
    TextFields<
      'chat_type' | 'text' | 'run_id' | 'run_name' | 'state' | 'oom_id' | 'secret_request_id'
    > &
    TextFields<
      'reply_ts' | 'first_unread_ts' | 'preview' | 'mode' | 'rule' | 'reason' | 'incident_id'
    > &
    NullableText<
      'username' | 'name' | 'resets' | 'outcome' | 'oom_kill_id' | 'host' | 'comm' | 'container'
    > &
    NullableText<'image' | 'finished_at' | 'target' | 'target_session' | 'command'> &
    Partial<Record<'pid' | 'rss_bytes' | 'rss_mb', number | null>> &
    Partial<Record<'threshold' | 'remaining' | 'user_id' | 'count', number>> &
    Partial<Record<'unread_count' | 'delay_minutes' | 'hold_generation', number>> &
    Partial<Record<'ended' | 'oom_killed' | 'cgroup' | 'inferred', boolean>> & {
      last_lines?: string | string[] | null;
      level?: 'warning' | 'critical' | 'default' | 'urgent';
      occurred_ts?: string | number | null;
      scope?: ProviderIncident['scope'];
      status?: ProviderAlertStatus | ManagerDecisionStatus | 'pending_approval';
      cause?: ProviderIncident['cause'];
      resets_at?: ProviderIncident['resets_at'];
      affected_sessions?: { id: string; name: string }[];
    };
};

/** A user alert as the page uses it: seen and resolved as flags, questions as a list. */
export type UserAlert = Omit<ApiUserAlert, 'seen' | 'resolved'> & {
  seen: boolean;
  /** A question closed, or the status no longer waiting. */
  resolved: boolean;
  questions: AlertQuestion[];
};

export function readAlert(raw: ApiUserAlert, nameOf: (session: string) => string): UserAlert {
  const { questions, options, question_id, multi } = raw.data;
  const legacy =
    options || question_id
      ? [{ question: raw.text, options: options ?? [], multiSelect: multi }]
      : [];
  return {
    ...raw,
    session: raw.session === null ? null : currentName(raw, nameOf),
    seen: Boolean(raw.data.dismissed_ts || (raw.seen ?? !!raw.seen_ts)),
    resolved: raw.resolved ?? !!raw.resolved_ts,
    questions: questions ?? legacy,
  };
}

export const decideManagerRequest = postItem<ManagerDecision, ManagerDecisionResult>(
  '/api/session-start-requests/{request_id}/decision',
  'decision',
);

export const answerUserQuestion = postItem<string | string[]>(
  '/api/user-questions/{question_id}/answer',
  'answer',
);

/** List private secret requests (metadata only), optionally filtered by open state or session. */
export function fetchSecretRequests(
  opts: { open?: boolean; session?: string },
  signal: AbortSignal,
): Promise<SecretRequest[]> {
  const query = {
    open: opts.open ? 1 : undefined,
    session: opts.session || undefined,
  };
  return json(client.GET('/api/secret-requests', { params: { query }, signal }));
}

/** Provide a secret value for a pending secret request; the server stores it only in a mode 0600 file. */
export function provideSecretRequest(
  id: string,
  value: string,
  writeTargetFile: boolean,
  signal: AbortSignal,
) {
  return provide(id, { value, write_target_file: writeTargetFile }, signal);
}

const provide = postItem<object, SecretRequest>('/api/secret-requests/{request_id}/provide');

export const declineSecretRequest = postItem<string | null, SecretRequest>(
  '/api/secret-requests/{request_id}/decline',
  (reason) => {
    const trimmed = reason?.trim();
    return trimmed ? { reason: trimmed } : {};
  },
);

/** Revoke a provided secret request and securely remove its secret file. */
export const revokeSecretRequest = itemAction<SecretRequest>(
  '/api/secret-requests/{request_id}/revoke',
);

export const secretState = (state?: string) =>
  state === 'provided' || state === 'declined' || state === 'revoked' ? state : 'pending';

/** Convert a `secret_request` user alert into a `SecretRequest` metadata view for `SecretRequestCard`. */
export function secretRequestFromAlert(alert: UserAlert): SecretRequest | null {
  const { data, kind, session, ts } = alert;
  if (kind !== 'secret_request' || !data.secret_request_id) return null;
  return {
    id: data.secret_request_id,
    session,
    session_id: alert.session_id ?? null,
    name: data.name ?? data.secret_request_id,
    label: data.label ?? alert.text,
    description: data.description ?? null,
    env_var: data.env_var ?? '',
    target_file: data.target_file ?? null,
    state: secretState(data.state),
    file_path: data.file_path ?? null,
    target_file_written: Boolean(data.target_file_written),
    ts,
    provided_ts: data.provided_ts ?? null,
    declined_ts: data.declined_ts ?? null,
    decline_reason: data.decline_reason ?? null,
    revoked_ts: data.revoked_ts ?? null,
  };
}

/** Confirm recovery for the hold the user reviewed. */
export const recoverProviderIncident = postItem<
  number,
  { id: string; status: ProviderAlertStatus }
>('/api/provider-incidents/{id}/recover', (hold_generation) => ({
  confirmed: true,
  hold_generation,
}));

/** The alert's session by its current board name: by `session_id` when the board knows it. */
function currentName(raw: ApiUserAlert, nameOf: (session: string) => string): string {
  const byId = raw.session_id ? nameOf(raw.session_id) : null;
  if (byId && byId !== raw.session_id) return byId;
  return nameOf(raw.session!);
}

/** Dismiss an ask_user question without sending input to the session. */
export const dismissUserQuestion = itemAction<{ dismissed_ts: string }>(
  '/api/user-questions/{question_id}/dismiss',
);

export function dismissUserQuestions(
  ids: string[],
  signal: AbortSignal,
): Promise<{ dismissed: string[] }> {
  return json(client.POST('/api/user-questions/dismiss', { body: { ids }, signal }));
}

export function fetchUserAlerts(
  after: string,
  signal: AbortSignal,
): Promise<{ items: ApiUserAlert[]; cursor: string }> {
  return json(client.GET('/api/user-alerts', { params: { query: { after } }, signal }));
}

export const markAlertSeen = itemAction('/api/user-alerts/{alert_id}/seen');

export function markAllAlertsSeen(signal: AbortSignal): Promise<{ count: number }> {
  return json(client.POST('/api/user-alerts/seen', { body: {}, signal }));
}

/** An alert's questions as `QuestionForm` takes them: each with a text and labelled options. */
export function askQuestions(alert: UserAlert): AskQuestion[] {
  return alert.questions.map((question) => ({
    question: question.question ?? alert.text,
    header: question.header,
    multiSelect: question.multiSelect,
    allowOther: question.allowOther,
    ...(question.isSecret !== undefined ? { isSecret: question.isSecret } : {}),
    options: (question.options ?? []).map((option) =>
      typeof option === 'string' ? { label: option } : option,
    ),
  }));
}

/** A forum user who requested bot access (TG2). */
export type TelegramRequest = {
  request_id: string;
  chat_id: number;
  user_id: number;
  username: string | null;
  first_name: string | null;
  ts: string;
};

/** The server's Telegram settings (TG2, TG5, TG6); the token is never part of them. */
export type Telegram = {
  /** Whether a bot token is configured. */
  enabled: boolean;
  linked: { chat_id: number; user_id: number; username: string | null; name: string } | null;
  pending: TelegramRequest[];
  kinds: Record<TelegramKind, boolean>;
  muted_until: string | null;
};

export const fetchTelegram = read<Telegram>('/api/telegram');

/** Set the per-kind switches and the mute (TG5, TG6). */
export const setTelegram = post<
  { kinds?: Partial<Record<TelegramKind, boolean>>; muted_until?: string | null },
  Telegram
>('/api/telegram');

export function telegramStep(
  step: 'approve' | 'reject' | 'unlink',
  request: TelegramRequest | null,
  signal: AbortSignal,
): Promise<unknown> {
  const body = request === null ? {} : { chat_id: request.chat_id, request_id: request.request_id };
  return json(client.POST(`/api/telegram/${step}`, { body, signal }));
}

/** Silence further intruder alerts from this Telegram user (TG2). */
export const blockTelegramUser = post<number>('/api/telegram/block', 'user_id');

/** "@name", else the display name or user id. */
export function telegramName(who: {
  username: string | null;
  first_name?: string | null;
  name?: string;
  user_id: number;
}) {
  return who.username ? `@${who.username}` : who.name || who.first_name || String(who.user_id);
}

/** Summarize how a driver permission or question prompt was resolved, including manager provenance. */
export function permissionOutcomeLabel(resolution?: ApiUserAlert['data']['resolution']): string {
  if (!resolution) return 'answered';
  if (resolution.reason === 'cancelled') return 'cancelled';
  const kind = (resolution.decision_kind ?? '').toLowerCase();
  const answer = resolution.answer?.trim() ?? '';
  const decision = kind || answer.toLowerCase();
  const matches = (verb: string) => (kind ? decision.startsWith(verb) : decision === verb);
  const label = matches('allow')
    ? 'Allowed'
    : matches('reject') || matches('deny')
      ? 'Denied'
      : null;
  if (resolution.answered_via !== 'manager') return label ?? 'answered';
  const actor = resolution.answered_by?.trim() || 'manager';
  return `${label ?? 'Answered'} by ${actor}${!label && answer ? ': ' + answer : ''}`;
}
