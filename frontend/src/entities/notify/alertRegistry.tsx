import { can } from '../sessions/capabilities';
import type { Session } from '../sessions/model';
import type { UserAlert } from './model';

export type UserAlertKind = keyof typeof registry;
export type NeedsMeAlertCategory = 'questions' | 'agent_alerts' | 'alerts';
type Data = UserAlert['data'];
type AlertSpec = {
  title: string;
  error?: (data: Data) => boolean;
  badge?: (data: Data, drawer: boolean) => string;
  source?: (alert: UserAlert) => string;
  inline?: 'manager' | 'intruder';
  heading?: (session: string, host: string) => string;
  navigateOnly?: boolean;
  telegram?: false;
  threshold?: (data: Data) => number | undefined;
  since?: (data: Data) => string | undefined;
  plain?: boolean;
  status?: 'none' | 'resolved';
  approval?: 'start' | 'control' | 'pair';
  needsMe?: NeedsMeAlertCategory;
  needsAction?: (alert: UserAlert, session?: Session | null) => boolean;
};

const warning = () => false;
const host = ({ session, data }: UserAlert) => session ?? data.host ?? 'local host';
const critical = (data: Data) => data.level === 'critical';
const managerNeedsAction = (a: UserAlert) =>
  !a.resolved && !!a.data.request_id && a.data.status === 'pending_approval';
const manager = {
  inline: 'manager',
  telegram: false,
  needsMe: 'questions',
  needsAction: managerNeedsAction,
} as const;
const from = (subject: string) => (name: string) => `${subject} from ${name}`;
const navigate = { error: warning, navigateOnly: true };
/** Registry order is the order of the device and Telegram switches. */
const registry = {
  question: {
    title: 'QUESTION',
    badge: (d) => (d.kind === 'permission' ? 'PERMISSION' : 'QUESTION'),
    needsMe: 'questions',
    needsAction: (a, session) =>
      !a.resolved &&
      !a.data.dismissed_ts &&
      !!a.session &&
      a.questions.length > 0 &&
      (!!a.data.question_id ||
        (!!(a.data.driver_question_id || a.data.tool_use_id) &&
          !!session?.running &&
          can(session, 'questions'))),
  },
  secret_request: {
    heading: from('Secret request'),
    title: 'SECRET',
    needsMe: 'questions',
    needsAction: (a) =>
      !a.resolved &&
      !!a.data.secret_request_id &&
      (a.data.state == null || a.data.state === 'pending'),
  },
  long_tool: { title: 'LONG TOOL', since: (d) => d.since, ...navigate },
  usage: {
    title: 'USAGE',
    threshold: (d) => d.threshold,
    error: (d) => (d.remaining ?? 0) <= 5,
    navigateOnly: true,
  },
  telegram_intruder: {
    heading: () => 'Telegram intruder',
    title: 'TELEGRAM INTRUDER',
    inline: 'intruder',
    telegram: false,
    source: ({ data }) =>
      `Telegram ${data.username ? '@' + data.username : 'user ' + data.user_id}`,
  },
  session_error: { title: 'SESSION ERROR', navigateOnly: true },
  run: {
    heading: from('Run'),
    title: 'RUN',
    needsAction: (a) => !a.seen && !a.resolved,
    status: 'resolved',
    error: (d) => d.state === 'failed',
  },
  agent_alert: {
    heading: from('Alert'),
    title: 'ALERT',
    badge: (d, drawer) => (d.level === 'urgent' ? (drawer ? 'URGENT' : 'URGENT ALERT') : 'ALERT'),
    error: (d) => d.level === 'urgent',
    status: 'none',
    needsMe: 'agent_alerts',
  },
  resource: {
    heading: (_, host) => `Resource pressure on ${host}`,
    title: 'RESOURCE',
    plain: true,
    error: critical,
    source: host,
    badge: (d, drawer) => (drawer ? '' : 'RESOURCE ') + (critical(d) ? 'CRITICAL' : 'WARNING'),
  },
  oom_kill: {
    heading: (_, host) => `OOM kill on ${host}`,
    title: 'OOM KILL',
    status: 'none',
    source: host,
  },
  new_message: { title: 'NEW MESSAGE', ...navigate },
  guardrail: {
    heading: (name) => `Guardrail for ${name}`,
    title: 'GUARDRAIL',
    status: 'none',
    error: warning,
  },
  provider_incident: {
    heading: () => 'Provider incident',
    title: 'PROVIDER INCIDENT',
    source: (a) => a.session ?? a.data.scope ?? 'flotilla',
    needsAction: (a) =>
      !a.seen ||
      (!a.resolved &&
        a.data.status === 'held' &&
        !!a.data.incident_id &&
        a.data.hold_generation !== undefined),
  },
  session_start: {
    title: 'SESSION START',
    approval: 'start',
    heading: () => 'Session start request',
    ...manager,
  },
  peer_graph: {
    title: 'PEER EDIT',
    approval: 'pair',
    heading: () => 'Peer edit request',
    ...manager,
  },
  session_control: { title: 'SESSION CONTROL', approval: 'control', ...manager },
} as const satisfies Record<string, AlertSpec>;

export const USER_ALERT_KINDS = Object.keys(registry) as UserAlertKind[];
export const defaultAlerts = Object.fromEntries(
  USER_ALERT_KINDS.map((kind) => [kind, true]),
) as Record<UserAlertKind, boolean>;
export const alertSpec = (a: UserAlert): AlertSpec =>
  Object.hasOwn(registry, a.kind)
    ? registry[a.kind]
    : { title: String(a.kind).replace(/_/g, ' ').toUpperCase() };
export const isManagerApproval = (a: UserAlert) => alertSpec(a).inline === 'manager';
export const alertTitle = (a: UserAlert, drawer = false) =>
  alertSpec(a).badge?.(a.data, drawer) ?? alertSpec(a).title;
export const alertColor = (a: UserAlert) =>
  alertSpec(a).error?.(a.data) === false ? 'warning' : 'error';
export const alertSource = (a: UserAlert) => alertSpec(a).source?.(a) ?? a.session ?? 'flotilla';

/** Return the Needs me category declared for this alert kind in the registry. */
export function alertNeedsMeCategory(alert: UserAlert): NeedsMeAlertCategory {
  return alertSpec(alert).needsMe ?? 'alerts';
}

/** Return whether this alert currently needs the user's attention. */
export function alertNeedsMe(alert: UserAlert, session?: Session | null): boolean {
  const spec = alertSpec(alert);
  return spec.needsAction ? spec.needsAction(alert, session) : !alert.seen;
}
export const ALERT_TITLES = Object.fromEntries(
  USER_ALERT_KINDS.map((k) => [k, registry[k].title]),
) as {
  [K in UserAlertKind]: (typeof registry)[K]['title'];
};

export function escalation({ kind, data }: UserAlert) {
  if (kind !== 'question' || !data.escalated_ts) return null;
  const from = data.escalated_from ?? data.routed_to;
  return data.escalated_reason
    ? `Escalated${from ? ' from ' + from : ''}: ${data.escalated_reason}`
    : from
      ? `Escalated from ${from}`
      : null;
}

export type TelegramKind =
  | 'messages'
  | {
      [K in UserAlertKind]: (typeof registry)[K] extends { telegram: false } ? never : K;
    }[UserAlertKind];
export const TELEGRAM_KINDS: TelegramKind[] = [
  ...USER_ALERT_KINDS.filter(
    (k): k is Exclude<TelegramKind, 'messages'> => !('telegram' in registry[k]),
  ),
  'messages',
];
