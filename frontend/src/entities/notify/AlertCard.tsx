import { Badge, Flex, Tag } from 'antd';
import { formatTimestamp } from '#board-ui';
import { Link, sessionPath, openOnClick } from '../../app/router';
import { SecretStateTag } from '../sessions/SecretRequestCard';
import * as model from './model';

function outcome({ kind, data, resolved }: model.UserAlert) {
  if (!resolved) return null;
  if (kind !== 'question') return <Tag color="success">resolved</Tag>;
  const label = model.permissionOutcomeLabel(data.resolution);
  if (data.resolution?.reason === 'cancelled') return <Tag>cancelled</Tag>;
  const personal =
    data.resolution?.answered_via === 'user' &&
    (data.escalated_from || data.routed_to || data.kind === 'permission') &&
    (label === 'Allowed' || label === 'Denied');
  return (
    <Tag color={label.startsWith('Denied') ? 'error' : 'success'}>
      {personal ? label + ' by you' : label}
    </Tag>
  );
}

const time = (ts: string) => <span className="pk-text-secondary">{formatTimestamp(ts)}</span>;

export function openNotification(open: (background?: boolean) => void, page = false) {
  return {
    role: 'button',
    tabIndex: 0,
    ...(page ? openOnClick(open) : { onClick: () => open() }),
    onKeyDown: (event: React.KeyboardEvent) => event.key === 'Enter' && open(),
  };
}

export function AlertCard({
  alert,
  open,
  action,
  children,
  extra,
  source,
  compact,
  status = 'full',
  title = model.alertTitle(alert),
  showNewBadge = false,
}: {
  alert: model.UserAlert;
  open?: (background?: boolean) => void;
  action?: React.ReactNode;
  children: React.ReactNode;
  extra?: React.ReactNode;
  source?: React.ReactNode;
  status?: 'full' | 'resolved' | 'none';
  compact?: boolean;
  title?: string;
  showNewBadge?: boolean;
}) {
  const { kind, data, seen, session, resolved } = alert;
  const tag = <Tag color={model.alertColor(alert)}>{title}</Tag>;
  if (compact)
    return (
      <>
        {tag}
        {children}
      </>
    );
  const bell = !!open;
  const inline = bell && model.alertSpec(alert).inline;
  const dismissed = !inline && status === 'full' && data.dismissed_ts;
  const from = kind === 'question' && status === 'full' && (data.escalated_from ?? data.routed_to);
  const header = (
    <Flex gap={bell ? 6 : 8} align="center" wrap={inline !== 'intruder'}>
      {tag}
      {extra}
      {!inline &&
        (bell ? (
          <strong>{model.alertSource(alert)}</strong>
        ) : (
          (source ?? (session && <Link to={sessionPath(session)}>{session}</Link>))
        ))}
      {inline !== 'intruder' && !(bell && dismissed) && time(alert.ts)}
      {dismissed && (
        <>
          <Tag>Dismissed</Tag>
          {time(dismissed)}
        </>
      )}
      {(bell || showNewBadge) && !seen && !dismissed && <Badge status="error" text="new" />}
      {!inline &&
        status !== 'none' &&
        !dismissed &&
        (bell && kind === 'secret_request' ? (
          <SecretStateTag state={model.secretState(data.state)} />
        ) : (
          outcome(alert)
        ))}
      {from &&
        !(bell && dismissed) &&
        (data.escalated_ts ? (
          <Tag color="orange">Escalated from {from}</Tag>
        ) : (
          !resolved &&
          !dismissed && (
            <Tag color="processing">Routed to {bell ? (data.routed_to ?? from) : from}</Tag>
          )
        ))}
    </Flex>
  );

  if (!open)
    return (
      <Flex vertical gap={12}>
        {action ? (
          <Flex gap={8} align="center" justify="space-between" wrap>
            {header}
            {action}
          </Flex>
        ) : (
          header
        )}
        {children}
      </Flex>
    );
  return (
    <div
      className={inline ? 'flotilla-bell-item' : 'flotilla-bell-item flotilla-toast-open'}
      {...(!inline && openNotification(open, !!session))}
    >
      <Flex gap={6} align="center" justify="space-between" wrap>
        {header}
        {action}
      </Flex>
      {children}
    </div>
  );
}
