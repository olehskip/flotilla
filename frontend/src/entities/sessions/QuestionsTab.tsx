import { useSessionResource, useRefresh } from './useSessionResource';
import { QuestionCircleOutlined } from '@ant-design/icons';
import { LiveStatus, ResourceStatus, formatTimestamp } from '#board-ui';
import { Card, Empty, Flex, Tag, Typography } from 'antd';
import { createElement, type ReactNode } from 'react';
import { getJSON } from '../../api/http';
import { fetchSecretRequests, permissionOutcomeLabel } from '../notify/model';
import { useNotify } from '../notify/NotifyProvider';
import { useOptionalBoard } from './board';
import type { SecretRequest, UserQuestion } from './chat';
import { can, fetchDriverApprovals, type DriverApproval } from './model';
import { QuestionForm } from './QuestionForm';
import { SecretRequestCard } from './SecretRequestCard';
import { UserQuestionCard } from './UserQuestionCard';

const intervalMs = 5_000;
const secondary = (text: ReactNode) => <Typography.Text type="secondary">{text}</Typography.Text>;

type AskedQuestion = UserQuestion & { id: string; ts: string };
type QuestionsData = {
  questions: AskedQuestion[];
  approvals: DriverApproval[];
  secretRequests: SecretRequest[];
};

function approvalOutcomeLabel(approval: DriverApproval): string {
  if (approval.resolution_reason === 'cancelled') return 'Cancelled';
  const base = permissionOutcomeLabel({
    ...approval,
    reason: approval.resolution_reason ?? undefined,
    answered_by: approval.answered_by ?? approval.routed_to,
  });
  if (approval.answered_via === 'user') {
    if (base === 'Allowed' || base === 'Denied') return `${base} by you`;
    return approval.answer ? `Answered by you: ${approval.answer}` : 'Answered by you';
  }
  return base;
}

function metadata(item: AskedQuestion | DriverApproval | SecretRequest) {
  const parts = [item.id];
  const stamp = (label: string, time: string | null) => {
    if (time) parts.push(`${label} ${formatTimestamp(time)}`);
  };
  if ('state' in item) {
    parts.push(`requested ${formatTimestamp(item.ts)}`);
    stamp('provided', item.provided_ts);
    stamp('declined', item.declined_ts);
    stamp('revoked', item.revoked_ts);
  } else {
    const { routed_to: manager, escalated_ts: escalation } = item;
    if ('tool' in item && item.tool) parts.push(item.tool);
    parts.push(`asked ${formatTimestamp(item.ts)}`);
    if (manager)
      parts.push(
        escalation
          ? `escalated from ${manager} ${formatTimestamp(escalation)}`
          : `routed to ${manager}`,
      );
    if ('driver_question_id' in item) {
      if (item.resolved_ts) stamp(approvalOutcomeLabel(item), item.resolved_ts);
    } else if (item.answered_ts) {
      const by =
        item.answered_via === 'manager'
          ? ` by manager (${item.answered_by ?? manager ?? 'manager'})`
          : manager || escalation
            ? ' by you'
            : '';
      stamp(`answered${by}`, item.answered_ts);
    } else stamp('dismissed', item.dismissed_ts);
  }
  return secondary(parts.join(' · '));
}

function approvalCard(
  approval: DriverApproval,
  props: { name: string; answerable: boolean; onDone: () => Promise<unknown> },
) {
  const { routed_to: routedTo, escalated_ts: escalatedTs, escalated_reason: reason } = approval;
  const { question, answer, tool, questions } = approval;
  if (!approval.resolved_ts) {
    const fallback = { header: 'Permission', multiSelect: false, allowOther: false, options: [] };
    return createElement(QuestionForm, {
      ...props,
      key: approval.id,
      id: approval.driver_question_id,
      answer: null,
      routedTo,
      escalatedTs,
      escalatedReason: reason,
      questions: questions.length ? questions : [{ question, ...fallback }],
    });
  }
  const outcome = approvalOutcomeLabel(approval);
  const cancelled = approval.resolution_reason === 'cancelled';
  const denied = outcome.startsWith('Denied');
  const from = routedTo ? ` from ${routedTo}` : '';
  const escalation = reason ? `Escalated${from}: ${reason}` : `Escalated${from}.`;
  const title = (
    <Flex gap={8} align="center" wrap>
      <QuestionCircleOutlined />
      <Tag>Permission</Tag>
      {tool && <Tag>{tool}</Tag>}
      <Tag color={cancelled ? undefined : denied ? 'error' : 'success'}>{outcome}</Tag>
      {routedTo && escalatedTs && <Tag color="orange">escalated from {routedTo}</Tag>}
      {routedTo && !escalatedTs && approval.answered_via !== 'manager' && (
        <Tag color="processing">routed to {routedTo}</Tag>
      )}
    </Flex>
  );
  return (
    <Card size="small" title={title}>
      <Flex vertical gap={8}>
        {escalatedTs && (reason || routedTo) && secondary(escalation)}
        <strong className="flotilla-message-text pk-break">{question}</strong>
        {answer && secondary(`Choice: ${answer}`)}
      </Flex>
    </Card>
  );
}

/** Split each kind of card into newest-first open and closed sections. */
function sections<T extends AskedQuestion | DriverApproval | SecretRequest>(
  items: T[],
  isOpen: (item: T) => boolean,
  render: (item: T) => ReactNode,
  openTitle: string,
  closedTitle: string,
  empty?: [string, string],
) {
  const open: ReactNode[] = [];
  const closed: ReactNode[] = [];
  for (const item of [...items].reverse()) {
    const group = isOpen(item) ? open : closed;
    const layout = { key: item.id, vertical: true, gap: 4 };
    group.push(createElement(Flex, layout, metadata(item), render(item)));
  }
  function section(title: string, cards: ReactNode[], empty?: string) {
    if (!cards.length && !(items.length && empty)) return null;
    return (
      <section aria-label={empty ? `${title} questions` : title}>
        <Typography.Title level={5}>{`${title} (${cards.length})`}</Typography.Title>
        {cards.length ? createElement(Flex, { vertical: true, gap: 12 }, cards) : secondary(empty)}
      </section>
    );
  }
  return {
    open: section(openTitle, open, empty?.[0]),
    closed: section(closedTitle, closed, empty?.[1]),
  };
}

export function QuestionsTab({ name, active }: { name: string; active: boolean }) {
  const session = useOptionalBoard()?.board.data?.sessions[name] ?? null;
  const answerable = Boolean(session && session.running && can(session, 'questions'));
  const { resource, polling } = useSessionResource<QuestionsData>(
    async (combined) => {
      const session = { session: name };
      const url = `/api/user-questions?${new URLSearchParams(session)}`;
      const [questions, approvals, secretRequests] = await Promise.all([
        getJSON<AskedQuestion[]>(url, combined),
        fetchDriverApprovals(name, combined),
        fetchSecretRequests(session, combined),
      ]);
      return { questions, approvals, secretRequests };
    },
    { intervalMs, enabled: active, scope: name, timeoutMs: 10_000 },
  );
  const { refreshAlerts } = useNotify();
  const refresh = useRefresh(polling, refreshAlerts);
  const { questions = [], approvals = [], secretRequests = [] } = resource.data ?? {};
  const shared = { name, onDone: refresh };
  const secrets = sections(
    secretRequests,
    (r) => r.state === 'pending',
    (request) => <SecretRequestCard request={request} onDone={refresh} />,
    'Open secret requests',
    'Secret requests history',
  );
  const permissions = sections(
    approvals,
    (a) => !a.resolved_ts,
    (approval) => approvalCard(approval, { ...shared, answerable }),
    'Open approvals',
    'Resolved approvals',
  );
  const asked = sections(
    questions,
    (q) => !q.answered_ts && !q.dismissed_ts,
    (question) => <UserQuestionCard {...shared} question={question} />,
    'Open',
    'Answered and dismissed',
    ['No open questions', 'No answered or dismissed questions'],
  );
  const status = { resource, intervalMs, what: `Questions of ${name}` };
  return (
    <Flex vertical gap={12}>
      <Flex justify="end">
        <LiveStatus mode="polling" {...status} />
      </Flex>
      <ResourceStatus {...status} onRetry={polling.refresh} />
      {resource.data && !questions.length && !approvals.length && !secretRequests.length && (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="This session has not asked any questions"
        />
      )}
      {secrets.open}
      {permissions.open}
      {asked.open}
      {asked.closed}
      {permissions.closed}
      {secrets.closed}
    </Flex>
  );
}
