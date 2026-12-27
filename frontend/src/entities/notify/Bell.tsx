import { BellOutlined } from '@ant-design/icons';
import {
  Badge,
  Button,
  Checkbox,
  Drawer,
  Empty,
  Flex,
  InputNumber,
  Select,
  Switch,
  Tabs,
  Tag,
  Typography,
} from 'antd';
import { EmptyValue, formatTimestamp, useAction, useConfirmAction } from '#board-ui';
import { useEffect, useState } from 'react';
import { setTitleUnread } from '../../app/title';
import { useNarrow } from '../../ui/useNarrow';
import { useBoard } from '../sessions/board';
import { AlertCard, openNotification } from './AlertCard';
import * as model from './model';
import { replyHint } from '../messages/model';
import { messageTag } from '../messages/details';
import { inlineAlert } from './NotifyDrawer';
import { useNotify } from './NotifyProvider';
import { USAGE_THRESHOLDS, setPrefs, toastsLive, useNotifyPrefs } from './prefs';
import { telegramActions, configure, nextMorning, telegramKey, unlink } from './telegramOps';
import { useOpenAlert } from './Toasts';

const MESSAGE_KINDS = 'info ask answer task ack refuse done session agent'.split(' ');
const HOUR_MS = 3_600_000;

/** Unseen first, then newest first (O5). */
const byUnseen = (alerts: model.UserAlert[]) =>
  [...alerts].sort(
    (a, b) => Number(a.seen) - Number(b.seen) || Date.parse(b.ts) - Date.parse(a.ts),
  );

function AlertsList() {
  const { alerts, telegram, refreshTelegram, refreshAlerts } = useNotify();
  const openAlert = useOpenAlert();
  const act = useAction();
  const pending = telegram.data?.pending ?? [];
  const unseen = alerts.some((alert) => !alert.seen);

  const markRead = (alert?: model.UserAlert) => {
    const key = alert ? `alert-seen:${alert.id}` : 'alert-seen-all';
    const mark = alert
      ? (signal: AbortSignal) => model.markAlertSeen(alert.id, signal)
      : model.markAllAlertsSeen;
    const name = alert ? 'Mark alert read' : 'Mark all alerts read';
    return (
      <Button
        size="small"
        loading={act.pending(key)}
        onClick={(event) => {
          if (alert && !model.alertSpec(alert).inline) event.stopPropagation();
          void act.run(key, mark, { name, success: null, refresh: refreshAlerts });
        }}
      >
        {alert ? 'Mark read' : 'Mark all read'}
      </Button>
    );
  };

  if (!alerts.length && !pending.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No alerts" />;
  }
  return (
    <Flex vertical gap={8}>
      {unseen && <Flex justify="flex-end">{markRead()}</Flex>}
      {pending.map((request) => (
        <div key={request.request_id} className="flotilla-bell-item">
          <Flex gap={6} align="center" wrap>
            <Tag color="blue">TELEGRAM</Tag>
            <span>{model.telegramName(request)} wants to control the Telegram forum bot</span>
          </Flex>
          {telegramActions(act, request, refreshTelegram)}
        </div>
      ))}
      {byUnseen(alerts).map((alert) => {
        const inline = inlineAlert(alert);
        const note = alert.data.escalated_reason && model.escalation(alert);
        const open = (background = false) => openAlert(alert, background);
        return (
          <AlertCard
            key={alert.id}
            alert={alert}
            open={open}
            action={!alert.seen && markRead(alert)}
          >
            {inline ?? (
              <>
                {note && <span className="pk-text-secondary pk-truncate">{note}</span>}
                <span className="pk-truncate">{alert.text.split('\n')[0]}</span>
              </>
            )}
          </AlertCard>
        );
      })}
    </Flex>
  );
}

function MissedList() {
  const { missed, messages, openDrawer, clearMissed } = useNotify();
  const rows = missed.map((key) => messages.get(key)).filter((row) => row !== undefined);
  if (!rows.length) {
    return (
      <Empty
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        description="No messages came in while notifications or Messages between sessions were off or muted."
      />
    );
  }
  return (
    <Flex vertical gap={8}>
      <Button size="small" onClick={clearMissed}>
        Clear the list
      </Button>
      {rows.map((row) => (
        <div
          key={row.key}
          className="flotilla-bell-item flotilla-toast-open"
          {...openNotification(() => openDrawer({ type: 'message', key: row.key }))}
        >
          <Flex gap={6} align="center" wrap>
            {messageTag(row)}
            <strong>
              {row.from} → {row.to}
            </strong>
            <span className="pk-text-secondary">{formatTimestamp(row.sent)}</span>
          </Flex>
          {replyHint(row) && (
            <span className="pk-text-secondary pk-truncate">{replyHint(row)}</span>
          )}
          <span className="pk-truncate">{row.text.split('\n')[0]}</span>
        </div>
      ))}
    </Flex>
  );
}

function muteControls(
  until: number | string | null,
  change: (until: number) => void,
  morning = false,
) {
  const muted = typeof until === 'number' ? until : Date.parse(until ?? '');
  const option = (label: string, time: () => number) => (
    <Button size="small" onClick={() => change(time())}>
      {label}
    </Button>
  );
  const active = muted > Date.now();
  return (
    <Flex gap={8} align="center" wrap>
      {active && <span>Muted until {formatTimestamp(until)}</span>}
      {active ? option('Unmute', () => 0) : option('Mute for 1 h', () => Date.now() + HOUR_MS)}
      {!active && morning && option('Mute until 08:00', () => nextMorning().getTime())}
    </Flex>
  );
}

function toggle(
  label: string,
  checked: boolean,
  onChange: (value: boolean) => void,
  options: { aria?: string; loading?: boolean; small?: boolean } = {},
) {
  const { aria = label, small, loading } = options;
  return (
    <Flex key={aria} gap={8} align="center">
      <Switch
        size={small ? 'small' : undefined}
        aria-label={aria}
        {...{ checked, loading, onChange }}
      />
      <span>{label}</span>
    </Flex>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Flex vertical gap={8}>
      <Typography.Text strong>{title}</Typography.Text>
      {children}
    </Flex>
  );
}

/** The viewer's settings for toasts and user alerts, kept in localStorage (O3, O5). */
function Settings() {
  const prefs = useNotifyPrefs();
  const { workspaces } = useBoard();
  return (
    <Flex vertical gap={16}>
      <Typography.Text type="secondary">These settings apply to this device only.</Typography.Text>
      <Section title="Toasts">
        {toggle(`Notifications ${prefs.on ? 'on' : 'off'}`, prefs.on, (on) => setPrefs({ on }), {
          aria: 'Notifications',
        })}
        {toggle('Messages between sessions', prefs.messages, (messages) => setPrefs({ messages }))}
        {muteControls(prefs.mutedUntil, (mutedUntil) => setPrefs({ mutedUntil }))}
        <Select<string[]>
          mode="multiple"
          aria-label="Kinds that toast"
          placeholder="All kinds"
          allowClear
          value={prefs.kinds ?? []}
          options={MESSAGE_KINDS.map((kind) => ({ value: kind, label: kind.toUpperCase() }))}
          onChange={(kinds) => setPrefs({ kinds: kinds.length ? kinds : null })}
        />
        <Select<string>
          aria-label="Only sessions of a workspace"
          placeholder="All sessions"
          allowClear
          showSearch={{ optionFilterProp: 'label' }}
          value={prefs.workspace ?? undefined}
          options={(workspaces.data ?? []).map((space) => ({ value: space.id, label: space.name }))}
          onChange={(workspace) => setPrefs({ workspace: workspace ?? null })}
        />
      </Section>
      <Section title="Alerts">
        {model.USER_ALERT_KINDS.map((kind) =>
          toggle(
            model.ALERT_TITLES[kind].toLowerCase(),
            prefs.alerts[kind],
            (on) => setPrefs({ alerts: { ...prefs.alerts, [kind]: on } }),
            { aria: `${model.ALERT_TITLES[kind]} alerts`, small: true },
          ),
        )}
        <Flex gap={8} align="center" wrap>
          <span>Usage left at</span>
          <Checkbox.Group
            value={prefs.thresholds}
            options={USAGE_THRESHOLDS.map((value) => ({ value, label: `${value}%` }))}
            onChange={(thresholds) => setPrefs({ thresholds })}
          />
        </Flex>
        <Flex gap={8} align="center">
          <span>A tool call open for</span>
          <InputNumber
            aria-label="Long tool minutes"
            min={1}
            max={600}
            value={prefs.longToolMinutes}
            onChange={(value) => value && setPrefs({ longToolMinutes: value })}
            style={{ width: 80 }}
          />
          <span>minutes</span>
        </Flex>
      </Section>
    </Flex>
  );
}

/** The server's Telegram settings: the linked chat, the kinds sent and the mute (TG2, TG5, TG6). */
function TelegramSettings() {
  const { telegram, refreshTelegram } = useNotify();
  const act = useAction();
  const confirm = useConfirmAction();
  const key = telegramKey('settings');
  const error = act.error(key);
  const save = (change: Parameters<typeof configure>[1]) =>
    void configure(act, change, refreshTelegram);
  const data = telegram.data;
  const notice = (
    <Typography.Text type="secondary">
      These settings are stored on the server and apply to the Telegram chat everywhere.
    </Typography.Text>
  );
  if (!data?.enabled)
    return (
      <Flex vertical gap={16}>
        {notice}
        {data ? (
          <Typography.Text type="secondary">
            Telegram is off until both FLOTILLA_TELEGRAM_TOKEN and FLOTILLA_TELEGRAM_CHAT_ID are set
            on the server.
          </Typography.Text>
        ) : (
          <EmptyValue>loading</EmptyValue>
        )}
      </Flex>
    );
  return (
    <Flex vertical gap={16}>
      {notice}
      <Section title="Approved Telegram user">
        {data.linked ? (
          <Flex gap={8} align="center">
            <span>{model.telegramName(data.linked)}</span>
            <Button
              size="small"
              danger
              loading={confirm.pending(telegramKey('unlink'))}
              onClick={() => void unlink(confirm, data, refreshTelegram)}
            >
              Unlink
            </Button>
          </Flex>
        ) : (
          <Typography.Text type="secondary">
            None. Send a message in the private Telegram forum, then approve the request here.
          </Typography.Text>
        )}
      </Section>
      <Section title="Sent to Telegram">
        {model.TELEGRAM_KINDS.map((kind) =>
          toggle(
            kind === 'messages' ? 'messages between sessions' : kind.replace('_', ' '),
            !!data.kinds[kind],
            (on) => save({ kinds: { [kind]: on } }),
            { aria: `Telegram ${kind}`, small: true, loading: act.pending(key) },
          ),
        )}
      </Section>
      <Section title="Mute">
        {muteControls(
          data.muted_until,
          (until) => save({ muted_until: until ? new Date(until).toISOString() : null }),
          true,
        )}
      </Section>
      {error && <Typography.Text type="danger">{error}</Typography.Text>}
    </Flex>
  );
}

export function Bell() {
  const { alerts, missed, telegram } = useNotify();
  const prefs = useNotifyPrefs();
  const [open, setOpen] = useState(false);
  const narrow = useNarrow();
  const unseen = alerts.filter((alert) => !alert.seen).length;
  const count = unseen + missed.length + (telegram.data?.pending.length ?? 0);
  useEffect(() => {
    setTitleUnread(count);
  }, [count]);
  const tab = (label: string, count: number, children: React.ReactNode) => ({
    key: label.toLowerCase(),
    label: count ? `${label} (${count})` : label,
    children,
  });
  const quiet = !toastsLive(prefs, Date.now());
  return (
    <>
      <Badge count={count} size="small" offset={[-4, 4]}>
        <Button
          type="text"
          size={narrow ? 'large' : undefined}
          aria-label={`Notifications${count ? `, ${count} new` : ''}${quiet ? ', toasts off' : ''}`}
          icon={<BellOutlined />}
          className={quiet ? 'flotilla-bell-quiet' : undefined}
          onClick={() => setOpen(true)}
        />
      </Badge>
      <Drawer title="Notifications" open={open} onClose={() => setOpen(false)} size="default">
        <Tabs
          items={[
            tab('Alerts', unseen, <AlertsList />),
            tab('Missed', missed.length, <MissedList />),
            tab('Settings', 0, <Settings />),
            tab('Telegram', 0, <TelegramSettings />),
          ]}
        />
      </Drawer>
    </>
  );
}
