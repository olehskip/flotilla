import { useAction } from '#board-ui';
import { Button, Flex, Tag, Typography } from 'antd';
import { details } from '../messages/details';
import { useState } from 'react';
import { driverName } from '../sessions/model';
import { useNotify } from './NotifyProvider';
import {
  alertSpec,
  decideManagerRequest,
  type ManagerDecisionResult,
  type UserAlert,
} from './model';

const STATUS_LABELS = {
  pending_approval: 'Pending approval',
  starting: 'In progress',
  started: 'Started',
  applied: 'Applied',
  denied: 'Denied',
  failed: 'Failed',
} as const;

/** Render and decide either manager request from the Bell, alert drawer, or session chat. */
export function ManagerApproval({
  alert,
  onDecided,
}: {
  alert: UserAlert;
  onDecided?: () => Promise<unknown>;
}) {
  const { refreshAlerts, recordAlertSeen } = useNotify();
  const act = useAction();
  const [receipt, setReceipt] = useState<ManagerDecisionResult>();
  const { data } = alert;
  const approval = alertSpec(alert).approval;
  const id = data.request_id;
  const key = `manager-approval:${id}`;
  const status =
    data.status === 'pending_approval' || data.status === 'starting'
      ? (receipt?.status ?? data.status)
      : data.status;
  const detail = data.detail ?? receipt?.detail;
  const statusLabel =
    status && status in STATUS_LABELS
      ? STATUS_LABELS[status as keyof typeof STATUS_LABELS]
      : undefined;
  const canDecide = !alert.resolved && status === 'pending_approval';
  const pending = act.pending(key);
  const error = act.error(key);
  const warning = (text?: string | null) =>
    text && (
      <Typography.Text type="danger" className="pk-break">
        {text}
      </Typography.Text>
    );

  async function decide(id: string, decision: 'allow' | 'deny') {
    await act.run(
      key,
      async (signal) => {
        setReceipt(await decideManagerRequest(id, decision, signal));
        recordAlertSeen(alert.id);
      },
      { name: 'Decide manager request', timeoutMs: 15_000, inlineError: true, success: null },
    );
    await (onDecided ?? refreshAlerts)();
  }

  const fields =
    approval === 'start'
      ? {
          Session: data.name,
          Driver: driverName(data.driver ?? 'claude'),
          Model: data.model ?? 'Driver default',
          Effort: data.effort ?? 'Driver default',
          Directory: data.dir ?? 'Default launch directory',
          Repository: data.repo ?? 'None',
          Base: data.base ?? (data.repo ? 'Repository default' : 'None'),
          Summary: data.summary,
          Peers: data.speaks_to?.join(', ') || 'None',
          Workspace: data.workspace ?? 'None',
          Prompt: data.prompt_preview ?? 'None',
        }
      : approval === 'control'
        ? {
            Action: data.tool ?? 'Session control',
            Target: data.target_name ?? data.name ?? 'Unknown session',
            Mode: data.mode,
            Model: data.model ?? undefined,
            Effort: data.effort ?? undefined,
            Interrupt: data.interrupt === undefined ? undefined : data.interrupt ? 'Yes' : 'No',
            Summary: data.summary === '' ? '(clear)' : data.summary,
            'New name': data.new_name,
            Prompt: data.prompt_preview === '' ? 'None' : (data.prompt_preview ?? undefined),
          }
        : {
            Action: data.action === 'add' ? 'Add direct pair' : 'Remove direct pair',
            Pair: `${data.a} ↔ ${data.b}`,
          };
  const items = Object.entries(fields).map(([label, value]) => [
    label,
    approval === 'control' && value === undefined ? undefined : (
      <span className="pk-break">{value}</span>
    ),
  ]);
  return (
    <Flex vertical gap={8}>
      <Flex gap={6} wrap align="center">
        <Typography.Text strong className="pk-break">
          Requested by {alert.session ?? 'a former session'}
        </Typography.Text>
        {statusLabel && <Tag color={status === 'failed' ? 'error' : undefined}>{statusLabel}</Tag>}
      </Flex>
      {details(Object.fromEntries(items), false)}
      {warning(detail)}
      {canDecide && id && (
        <>
          <Flex gap={8} wrap>
            <Button
              size="small"
              type="primary"
              disabled={pending}
              onClick={() => void decide(id, 'allow')}
            >
              Allow
            </Button>
            <Button size="small" disabled={pending} onClick={() => void decide(id, 'deny')}>
              Deny
            </Button>
          </Flex>
          {warning(error)}
        </>
      )}
    </Flex>
  );
}
