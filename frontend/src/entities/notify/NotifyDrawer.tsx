import { Button, Drawer, Empty, Flex, Tag, Typography } from 'antd';
import { formatTimestamp, orEmpty, useAction, useConfirmAction } from '#board-ui';
import { Link, sessionPath } from '../../app/router';
import { MarkdownText } from '../../ui/MarkdownText';
import { formatBytes } from '../processes/model';
import { useBoard } from '../sessions/board';
import { RunStateTag } from '../sessions/cells';
import { can, runLastLinesText, type Session } from '../sessions/model';
import { QuestionForm } from '../sessions/QuestionForm';
import { SecretRequestCard } from '../sessions/SecretRequestCard';
import { MessageActions } from '../messages/actions';
import { pending, replyStateLabel, sessionOf, type MessageRow } from '../messages/model';
import { ManagerApproval } from './ManagerApproval';
import { useNotify } from './NotifyProvider';
import { AlertCard } from './AlertCard';
import { details, replyDetails, messageTag } from '../messages/details';
import * as model from './model';

const mono = (value: string | number | null | undefined, wrap = false) =>
  value == null ? null : <span className={wrap ? 'pk-mono pk-break' : 'pk-mono'}>{value}</span>;
const code = (label: string, value?: string | null) =>
  value && (
    <Flex vertical gap={4}>
      <Typography.Text strong>{label}</Typography.Text>
      <pre className="flotilla-chat-code">{value}</pre>
    </Flex>
  );

/** A message end as a link that opens the session in a tab, or plain text outside flotilla. */
function End({ end, sessions }: { end: string; sessions: ReadonlySet<string> }) {
  return sessions.has(sessionOf(end)) ? (
    <Link to={sessionPath(sessionOf(end))}>{end}</Link>
  ) : (
    <span className="pk-mono">{end}</span>
  );
}

function MessageView({ row, sessions }: { row: MessageRow; sessions: ReadonlySet<string> }) {
  const { messages, openDrawer } = useNotify();
  const all = [...messages.values()];
  const flotilla = row.via === 'flotilla' ? row : null;
  const answers = flotilla?.re
    ? all.find((item) => item.via === 'flotilla' && item.id === flotilla.re)
    : null;
  const replies = flotilla
    ? all
        .filter((item) => item.via === 'flotilla' && item.re === flotilla.id)
        .sort((a, b) => Date.parse(a.sent) - Date.parse(b.sent))
    : [];
  const open = pending(row);
  const end = (end: string) => <End end={end} sessions={sessions} />;
  const delivery = flotilla?.delivery;
  const threadLine = (row: MessageRow, current = false) => (
    <Flex
      key={row.key}
      vertical
      gap={2}
      className={current ? 'flotilla-thread-line flotilla-thread-current' : 'flotilla-thread-line'}
      role={current ? undefined : 'button'}
      tabIndex={current ? undefined : 0}
      onClick={() => !current && openDrawer({ type: 'message', key: row.key })}
    >
      <Flex gap={6} align="center" wrap>
        {messageTag(row)}
        <End end={row.from} sessions={sessions} /> → <End end={row.to} sessions={sessions} />
        <span className="pk-text-secondary">{formatTimestamp(row.sent)}</span>
      </Flex>
      {!current && <span className="pk-truncate">{row.text.split('\n')[0]}</span>}
    </Flex>
  );
  return (
    <Flex vertical gap={16}>
      {details({
        From: end(row.from),
        To: end(row.to),
        Kind: messageTag(row),
        Card: mono(flotilla?.card || null),
        'Reply state': flotilla ? replyStateLabel(flotilla) : null,
        ...replyDetails(row, end),
        Delivery: flotilla ? (
          <span>
            {delivery === 'inline' ? 'typed' : delivery}
            {(delivery === 'peer' || delivery === 'channel') &&
              (flotilla.delivered_ts
                ? `, delivered ${formatTimestamp(flotilla.delivered_ts)}`
                : ', not delivered yet')}
          </span>
        ) : null,
        Time: orEmpty(formatTimestamp(row.sent)),
      })}
      {open && <MessageActions row={row} />}
      <MarkdownText text={row.text} />
      {(answers || replies.length > 0) && (
        <Flex vertical gap={8}>
          <Typography.Text strong>Thread</Typography.Text>
          {answers && threadLine(answers)}
          {threadLine(row, true)}
          {replies.map((reply) => threadLine(reply))}
        </Flex>
      )}
    </Flex>
  );
}

/** Who wrote to the bot without being the linked account, what they sent, and Block (TG2). */
function IntruderView({ alert }: { alert: model.UserAlert }) {
  const act = useAction();
  const { refreshAlerts, recordAlertSeen } = useNotify();
  const { user_id: userId, username, name, chat_type: chatType, text } = alert.data;
  const key = `telegram:block:${userId}`;
  return (
    <Flex vertical gap={8}>
      {details({
        User: username ? `@${username}` : null,
        'User id': <span className="pk-mono">{userId}</span>,
        Name: orEmpty(name),
        Chat: orEmpty(chatType),
        Sent: orEmpty(text),
        Time: orEmpty(formatTimestamp(alert.ts)),
      })}
      {userId !== undefined && (
        <Button
          danger
          loading={act.pending(key)}
          onClick={() =>
            void act.run(
              key,
              async (signal) => {
                const reply = await model.blockTelegramUser(userId, signal);
                recordAlertSeen(alert.id);
                return reply;
              },
              {
                name: 'Block Telegram user',
                target: username ? `@${username}` : String(userId),
                success: 'No more alerts from this user; their messages are still dropped.',
                timeoutMs: 15_000,
                refresh: refreshAlerts,
              },
            )
          }
        >
          Block
        </Button>
      )}
    </Flex>
  );
}

export type AlertViewProps = {
  alert: model.UserAlert;
  session: Session | null;
  sessions: ReadonlySet<string>;
  action?: React.ReactNode;
  inlineCard?: boolean;
};
type Context = AlertViewProps;
const runName = ({ run_name, run_id }: model.UserAlert['data']) => (
  <Flex gap={8} align="center" wrap>
    {run_name && <span>{run_name}</span>}
    {run_id && <span className="pk-mono pk-text-secondary">{run_id}</span>}
  </Flex>
);

function RunAlertView({ alert, action, inlineCard }: Context) {
  const { data } = alert;
  const state = data.state ? <RunStateTag state={data.state} /> : null;
  return (
    <AlertCard
      alert={alert}
      status={model.alertSpec(alert).status}
      action={action}
      showNewBadge={inlineCard}
      extra={
        <>
          {state}
          {data.oom_killed && <Tag color="error">OOM-killed</Tag>}
        </>
      }
    >
      {details({
        Run: data.run_name ? runName(data) : null,
        State: state,
        Outcome: orEmpty(data.outcome),
      })}
      <MarkdownText text={alert.text} />
      {code('Last lines', runLastLinesText(data.last_lines))}
    </AlertCard>
  );
}

function OomKillAlertView({ alert, sessions, action, inlineCard }: Context) {
  const { data, session } = alert;
  const { host, kind, comm, pid, container, image, command } = data;
  const { rss_bytes, rss_mb, source, cgroup, inferred, count, finished_at } = data;
  const isContainer = kind === 'container' || !!container;
  const rss =
    typeof rss_bytes === 'number' && Number.isFinite(rss_bytes)
      ? formatBytes(rss_bytes)
      : typeof rss_mb === 'number' && Number.isFinite(rss_mb)
        ? formatBytes(rss_mb * 1024 * 1024)
        : null;
  const origin = [
    source,
    cgroup && source !== 'cgroup' && 'cgroup',
    inferred && 'inferred',
    typeof count === 'number' && count > 1 && `×${count}`,
  ]
    .filter(Boolean)
    .join(' · ');
  const owner = session ? <End end={session} sessions={sessions} /> : 'Unattributed host process';
  return (
    <AlertCard
      alert={alert}
      status={model.alertSpec(alert).status}
      action={action}
      showNewBadge={inlineCard}
      source={session ? owner : <span className="pk-text-secondary">{owner}</span>}
    >
      {details({
        Host: host ?? 'local host',
        Session: owner,
        [isContainer ? 'Container' : 'Process']: comm ? mono(comm, true) : mono(container || null),
        ...(isContainer ? { 'Container ID': mono(container || null, true) } : { PID: mono(pid) }),
        Image: image ? mono(image, true) : undefined,
        RSS: rss,
        Source: mono(origin || null),
        Finished: finished_at ? orEmpty(formatTimestamp(finished_at) ?? finished_at) : undefined,
        'Tracked run': data.run_name || data.run_id ? runName(data) : undefined,
      })}
      <div className="flotilla-message-text pk-break">{alert.text}</div>
      {code('Command', command)}
    </AlertCard>
  );
}

function GuardrailAlertView({ alert, sessions, action, inlineCard }: Context) {
  const { rule, mode, tool, target, target_session: to, reason, command } = alert.data;
  return (
    <AlertCard
      alert={alert}
      status={model.alertSpec(alert).status}
      action={action}
      showNewBadge={inlineCard}
    >
      {details({
        Rule: mono(rule || null),
        Mode: orEmpty(mode),
        Tool: mono(tool || null),
        'Target session':
          to && sessions.has(to) ? <Link to={sessionPath(to)}>{to}</Link> : mono(to || null),
        Target: mono(target || null, true),
        Reason: orEmpty(reason ?? alert.text),
      })}
      {code('Command', command)}
    </AlertCard>
  );
}

function ProviderIncidentView({ alert, sessions, action, inlineCard }: Context) {
  const confirm = useConfirmAction();
  const { refreshAlerts } = useNotify();
  const { refresh: refreshBoard } = useBoard();
  const {
    incident_id: id,
    hold_generation: holdGeneration,
    scope,
    status,
    cause,
    resets_at: resetsAt,
    affected_sessions: affected = [],
  } = alert.data;
  const key = `provider-recover:${id}`;
  const body = (
    <Flex vertical gap={12}>
      {details({
        'Account scope': <span className="pk-break">{scope}</span>,
        Cause: cause === 'account_hold' ? 'Account hold' : 'Shared quota exhausted',
        Status:
          status === 'held' ? (
            <Tag color="warning">Held</Tag>
          ) : status === 'recovering' ? (
            <Tag color="processing">Recovering</Tag>
          ) : (
            <Tag color="success">Closed</Tag>
          ),
        Reset: resetsAt ? formatTimestamp(resetsAt) : undefined,
        'Affected sessions': affected.length ? (
          <Flex gap={8} wrap>
            {affected.map(({ id, name }) => (
              <span key={id} className="pk-break">
                <End end={name} sessions={sessions} />
              </span>
            ))}
          </Flex>
        ) : null,
      })}
      {status === 'held' && id && holdGeneration !== undefined && (
        <Flex>
          <Button
            type="primary"
            loading={confirm.pending(key)}
            onClick={() =>
              void confirm.run({
                key,
                title: 'Resume queued work?',
                effect: (
                  <span className="pk-break">
                    Confirm that {scope} is available again. Queued work will resume in stages.
                  </span>
                ),
                okText: 'Resume queued work',
                name: 'Resume queued work',
                action: (signal) => model.recoverProviderIncident(id, holdGeneration, signal),
                success: null,
                refresh: () => Promise.all([refreshAlerts(), refreshBoard()]),
              })
            }
          >
            Resume queued work
          </Button>
        </Flex>
      )}
    </Flex>
  );
  if (!inlineCard) return body;
  return (
    <AlertCard alert={alert} status="none" action={action} showNewBadge>
      {body}
    </AlertCard>
  );
}

/** Resolved, dismissed, and cancelled questions show their outcome in AlertCard instead of a form. */
function questionForm({ alert, session }: Context, onDone: () => Promise<unknown>) {
  const { data, questions, resolved, session: name } = alert;
  if (!name || resolved || data.dismissed_ts || !questions.length) return null;
  const questionId = data.question_id;
  const driverId = data.driver_question_id ?? data.tool_use_id;
  if (!questionId && !(driverId && session && can(session, 'questions') && session.running))
    return null;
  return (
    <QuestionForm
      key={alert.id}
      name={name}
      id={(questionId ?? driverId)!}
      questions={model.askQuestions(alert)}
      answerable
      answer={null}
      dismissible={!!questionId}
      routedTo={data.escalated_from ?? data.routed_to ?? null}
      escalatedTs={data.escalated_ts ?? null}
      escalatedReason={data.escalated_reason ?? null}
      onAnswer={
        questionId
          ? (texts, signal) => model.answerUserQuestion(questionId, texts[0] ?? '', signal)
          : undefined
      }
      onDone={onDone}
    />
  );
}

const views: Partial<Record<model.UserAlert['kind'], React.ComponentType<Context>>> = {
  run: RunAlertView,
  oom_kill: OomKillAlertView,
  ['guardrail']: GuardrailAlertView,
  provider_incident: ProviderIncidentView,
};

export function inlineAlert(alert: model.UserAlert) {
  const inline = model.alertSpec(alert).inline;
  if (inline === 'manager') return <ManagerApproval key={alert.id} alert={alert} />;
  return inline && <IntruderView alert={alert} />;
}

export function AlertView(ctx: AlertViewProps) {
  const { alert, action, inlineCard } = ctx;
  const { kind, data } = alert;
  const { refreshAlerts } = useNotify();
  const spec = model.alertSpec(alert);
  if (spec.inline) {
    const body = inlineAlert(alert);
    if (!inlineCard) return body;
    return (
      <AlertCard alert={alert} status="none" action={action} showNewBadge>
        {body}
      </AlertCard>
    );
  }
  const View = views[kind];
  if (View) return <View {...ctx} />;
  const request = model.secretRequestFromAlert(alert);
  const form = request ? (
    <SecretRequestCard request={request} onDone={refreshAlerts} />
  ) : kind === 'question' ? (
    questionForm(ctx, refreshAlerts)
  ) : null;
  const simple = !!form || spec.status === 'none';
  const title = model.alertTitle(alert, !inlineCard);
  const note = model.escalation(alert);
  return (
    <AlertCard
      alert={alert}
      status={simple ? 'none' : 'full'}
      title={kind === 'secret_request' && !request ? 'SECRET REQUEST' : title}
      action={action}
      showNewBadge={inlineCard}
    >
      {form ?? (
        <>
          {note && (
            <Typography.Text type="secondary">
              {note}
              {!data.escalated_reason && '.'}
            </Typography.Text>
          )}
          {spec.plain ? (
            <div className="flotilla-message-text pk-break">{alert.text}</div>
          ) : (
            <MarkdownText text={alert.text} />
          )}
          {!simple &&
            model.askQuestions(alert).map(
              ({ options, question }, i) =>
                options.length > 0 && (
                  <Flex key={i} vertical gap={4}>
                    <Typography.Text strong>
                      {alert.questions.length > 1 && alert.questions[i].question
                        ? question
                        : 'Options'}
                    </Typography.Text>
                    <ol className="flotilla-alert-options">
                      {options.map(({ label, description }, j) => (
                        <li key={j}>
                          {label}
                          {description && (
                            <span className="pk-text-secondary"> · {description}</span>
                          )}
                        </li>
                      ))}
                    </ol>
                  </Flex>
                ),
            )}
        </>
      )}
    </AlertCard>
  );
}

function drawerTitle(alert: model.UserAlert) {
  const { kind, data, session } = alert;
  const name = session ?? 'a session';
  const spec = model.alertSpec(alert);
  if (spec.heading) return spec.heading(name, data.host ?? 'local host');
  if (spec.approval === 'control') return 'Session control request';
  if (kind === 'new_message') return `New message from ${name}`;
  return kind === 'question' && data.kind === 'permission'
    ? `Permission for ${name}`
    : `Question from ${name}`;
}

/** The drawer for a toast or bell item: the whole message and its thread, or a question (O2). */
export function NotifyDrawer() {
  const { drawer, openDrawer, messages, alerts } = useNotify();
  const { board } = useBoard();
  const sessions = new Set(Object.keys(board.data?.sessions ?? {}));
  const row = drawer?.type === 'message' ? messages.get(drawer.key) : undefined;
  const alert = drawer?.type === 'alert' ? alerts.find((item) => item.id === drawer.id) : undefined;
  const session = alert?.session ? (board.data?.sessions[alert.session] ?? null) : null;
  return (
    <Drawer
      open={!!drawer}
      onClose={() => openDrawer(null)}
      title={row ? `${row.from} → ${row.to}` : alert ? drawerTitle(alert) : ''}
      size="large"
      destroyOnHidden
    >
      {row && <MessageView row={row} sessions={sessions} />}
      {alert && <AlertView alert={alert} session={session} sessions={sessions} />}
      {drawer && !row && !alert && <Empty description="This item is no longer loaded." />}
    </Drawer>
  );
}
