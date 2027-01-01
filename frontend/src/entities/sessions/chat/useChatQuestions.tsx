import * as Ant from 'antd';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { type AskQuestion, type ChatItem } from '../chat';
import { type LiveQuestionEvent } from '../LiveBubble';
import * as Model from '../model';
import { QuestionForm, type QuestionTarget } from '../QuestionForm';
import { ManagerApproval } from '../../notify/ManagerApproval';
import * as Notify from '../../notify/model';
import { unplacedQuestions, unplacedSecretRequests } from '../userQuestions';
import { SecretRequestCard } from '../SecretRequestCard';
import { useNotify } from '../../notify/NotifyProvider';

function routing(
  data: Pick<
    Notify.UserAlert['data'],
    'escalated_from' | 'escalated_reason' | 'escalated_ts' | 'routed_to'
  >,
) {
  return {
    routedTo: data.escalated_from ?? data.routed_to ?? null,
    escalatedTs: data.escalated_ts ?? null,
    escalatedReason: data.escalated_reason ?? null,
  };
}
type Permission = ReturnType<typeof routing> & {
  id: string;
  questions: AskQuestion[];
  ts?: string;
};
export function useChatQuestions(
  session: Model.SessionRow,
  liveItems: ChatItem[],
  refreshChat: () => Promise<unknown>,
  refreshQueue: () => Promise<unknown>,
) {
  const { alerts, refreshAlerts } = useNotify();
  const { name, running } = session;
  // A null value suppresses a closed question until the next open event or session.
  const [liveQuestions, setLiveQuestions] = useState(() => new Map<string, Permission | null>());
  useEffect(() => setLiveQuestions(new Map()), [name, session.session_id]);
  const update = useCallback((id: string, item: Permission | null) => {
    setLiveQuestions((prev) => new Map(prev).set(id, item));
  }, []);
  const onQuestionEvent = useCallback(
    (event: LiveQuestionEvent) => {
      if (event.type === 'question_reset') {
        setLiveQuestions((prev) => new Map([...prev].filter(([, item]) => item === null)));
        return;
      }
      const { id } = event;
      if (event.type !== 'question') return update(id, null);
      if (event.kind === 'permission' || event.kind === 'question')
        update(id, { id, ts: event.ts, questions: event.questions, ...routing(event) });
    },
    [update],
  );
  const openPermissions = useMemo(() => {
    const merged = new Map<string, Permission>();
    const resolvedAt = new Map<string, string | null>();
    for (let i = alerts.length - 1; i >= 0; i--) {
      const alert = alerts[i];
      const { data } = alert;
      if (alert.kind !== 'question' || alert.session !== name || data.source !== 'driver') continue;
      if (data.kind !== 'permission' && data.kind !== 'question') continue;
      const qid = data.driver_question_id ?? data.tool_use_id;
      if (!qid) continue;
      if (alert.resolved) {
        if (!resolvedAt.has(qid)) resolvedAt.set(qid, alert.resolved_ts ?? null);
        continue;
      }
      if (liveQuestions.get(qid) === null) continue;
      const qs = Notify.askQuestions(alert);
      if (!qs.length) continue;
      merged.set(qid, { id: qid, questions: qs, ...routing(alert.data) });
    }
    if (running)
      for (const [id, item] of liveQuestions) {
        if (!item?.questions.length) continue;
        const saved = merged.get(id);
        const resolved = resolvedAt.get(id);
        if (saved) {
          saved.routedTo ??= item.routedTo;
          saved.escalatedTs ??= item.escalatedTs;
          saved.escalatedReason ??= item.escalatedReason;
        } else if (resolved === undefined || (item.ts && resolved && resolved < item.ts)) {
          merged.set(id, item);
        }
      }
    return [...merged.values()];
  }, [alerts, liveQuestions, name, running]);
  // Open ask_user questions whose call the chat shows in place answer there (ask-user-in-chat D19).
  const { openQuestions, openSecretRequests, openManagerApprovals } = useMemo(() => {
    const openQuestions = unplacedQuestions(alerts, name, liveItems);
    const openSecretRequests = unplacedSecretRequests(alerts, name, liveItems);
    const openManagerApprovals = alerts
      .filter(
        (alert) =>
          Notify.isManagerApproval(alert) &&
          !alert.resolved &&
          alert.session === name &&
          ['pending_approval', 'starting'].includes(alert.data.status ?? ''),
      )
      .reverse();
    return { openQuestions, openSecretRequests, openManagerApprovals };
  }, [alerts, name, liveItems]);
  const answerable = Model.can(session, 'questions') && running;
  const refreshAnswered = useCallback(
    () => Promise.all([refreshAlerts(), refreshQueue(), refreshChat()]),
    [refreshAlerts, refreshQueue, refreshChat],
  );
  const questions = useMemo<QuestionTarget>(
    () => ({ name, answerable, refresh: refreshAnswered }),
    [name, answerable, refreshAnswered],
  );
  const shared = { name, answer: null, onDone: refreshAnswered };
  const cards = () => (
    <>
      {openPermissions.map((permission) => (
        <QuestionForm
          key={`perm:${permission.id}`}
          {...shared}
          {...permission}
          answerable={answerable}
          onDone={() => {
            update(permission.id, null);
            return refreshAnswered();
          }}
        />
      ))}
      {openQuestions.map((alert) => {
        const id = alert.data.question_id!;
        return (
          <QuestionForm
            key={alert.id}
            {...shared}
            id={id}
            questions={Notify.askQuestions(alert)}
            answerable
            dismissible
            {...routing(alert.data)}
            onAnswer={(texts, signal) => Notify.answerUserQuestion(id, texts[0] ?? '', signal)}
          />
        );
      })}
      {openSecretRequests.map((request) => (
        <SecretRequestCard key={`sr:${request.id}`} request={request} onDone={refreshAnswered} />
      ))}
      {openManagerApprovals.map((alert) => (
        <Ant.Card
          key={alert.id}
          size="small"
          title={
            <Ant.Flex gap={8} align="center" wrap>
              <Ant.Tag color={Notify.alertColor(alert)}>{Notify.alertTitle(alert)}</Ant.Tag>
              <span>
                {alert.kind === 'session_start'
                  ? `Start ${alert.data.name ?? 'session'}?`
                  : alert.kind === 'session_control'
                    ? `${alert.data.tool ?? 'Control'} ${alert.data.name ?? 'session'}?`
                    : 'Edit managed peers?'}
              </span>
            </Ant.Flex>
          }
        >
          <ManagerApproval alert={alert} onDecided={refreshAnswered} />
        </Ant.Card>
      ))}
    </>
  );
  return { questions, onQuestionEvent, cards };
}
