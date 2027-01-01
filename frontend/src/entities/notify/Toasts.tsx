import { useLayoutEffect, useState } from 'react';
import { AlertCard, openNotification } from './AlertCard';
import { CloseOutlined } from '@ant-design/icons';
import { Button, Flex, Tag } from 'antd';
import { useAction } from '#board-ui';
import { navigate, sessionPath } from '../../app/router';
import { useNarrow } from '../../ui/useNarrow';
import { useVisualViewportBox } from '../../ui/useVisualViewportBox';
import { useDeployCountdown } from '../deploy/DeployCountdown';
import { DeployNotice } from '../deploy/DeployNotice';
import { useDeployNotice } from '../deploy/provider';
import { replyHint } from '../messages/model';
import { messageTag } from '../messages/details';
import * as model from './model';
import { useNotify, type Toast } from './NotifyProvider';
import { useMarkRead } from './useMarkRead';
import { telegramActions } from './telegramOps';
import { useToastTimers } from './useToastTimers';

const VISIBLE = 3;

/** The first line as plain text: bold marks and backticks dropped. */
const firstLine = (text: string) =>
  text
    .trim()
    .split('\n')[0]
    .replace(/\*\*|`/g, '');

export { ALERT_TITLES, alertColor, alertTitle } from './model';

// Detail alerts (including 'guardrail') open a drawer only in the foreground.
export function useOpenAlert() {
  const act = useAction();
  const notify = useNotify();
  const markRead = useMarkRead();
  return (alert: model.UserAlert, background = false) => {
    if (!alert.seen) {
      void act.run(`alert-seen:${alert.id}`, (signal) => markRead(signal, [alert]), {
        name: 'Mark alert seen',
        success: null,
      });
    }
    if (background || model.alertSpec(alert).navigateOnly) {
      if (alert.session) navigate(sessionPath(alert.session), { background });
    } else {
      notify.openDrawer({ type: 'alert', id: alert.id });
    }
  };
}

type ToastTimers = ReturnType<typeof useToastTimers>;

function ToastCountdown({ id, labels }: { id: string; labels: ToastTimers['labels'] }) {
  const [label, setLabel] = useState('');
  useLayoutEffect(() => {
    labels.set(id, setLabel);
    return () => {
      labels.delete(id);
    };
  }, [id, labels]);
  return label ? (
    <span role="timer" aria-live="off" className="pk-text-secondary flotilla-toast-countdown">
      {label}
    </span>
  ) : null;
}

function ToastCard({
  toast,
  narrow,
  timers: { setPaused, labels },
  waiting = 0,
}: {
  toast: Toast;
  narrow: boolean;
  timers: ToastTimers;
  waiting?: number;
}) {
  const notify = useNotify();
  const act = useAction();
  const openAlert = useOpenAlert();
  const { closeToast, closeAllToasts } = notify;
  const row = toast.type === 'message' ? notify.messages.get(toast.key) : undefined;
  const alert =
    toast.type === 'alert' ? notify.alerts.find((item) => item.id === toast.alertId) : undefined;
  const title = (text: string) => <strong className="pk-truncate">{text}</strong>;
  let header: React.ReactNode;
  let body: string;
  let meta: string | null = null;
  let open: ((background?: boolean) => void) | null = null;
  let actions = null;
  if (toast.type === 'message') {
    if (!row) return null;
    header = (
      <>
        {messageTag(row, toast.overdue)}
        {title(`${row.from} → ${row.to}`)}
      </>
    );
    body = firstLine(row.text);
    meta = replyHint(row);
    open = () => notify.openDrawer({ type: 'message', key: row.key });
  } else if (toast.type === 'alert') {
    if (!alert) return null;
    header = (
      <AlertCard alert={alert} compact>
        {title(model.alertSource(alert))}
      </AlertCard>
    );
    body = firstLine(alert.text);
    meta = model.escalation(alert);
    open = (background = false) => {
      openAlert(alert, background);
      // Opening an intruder alert leaves its popup in place.
      if (model.alertSpec(alert).inline !== 'intruder') closeToast(toast.id, { seen: false });
    };
  } else {
    const telegram = notify.telegram.data;
    const request = telegram?.pending.find((item) => item.request_id === toast.requestId);
    if (!telegram || !request) return null;
    header = (
      <>
        <Tag color="blue">TELEGRAM</Tag>
        {title(`Telegram user ${model.telegramName(request)}`)}
      </>
    );
    body = 'wants to control the Telegram forum bot';
    actions = telegramActions(act, request, notify.refreshTelegram);
  }

  return (
    <div
      className={narrow ? 'flotilla-toast flotilla-toast-collapsed' : 'flotilla-toast'}
      role="status"
      onPointerEnter={(event) =>
        event.pointerType === 'mouse' && setPaused(toast.id, 'hovered', true)
      }
      onPointerLeave={(event) =>
        event.pointerType === 'mouse' && setPaused(toast.id, 'hovered', false)
      }
      onFocus={() => setPaused(toast.id, 'focused', true)}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget))
          setPaused(toast.id, 'focused', false);
      }}
    >
      <Flex gap={8} align="flex-start">
        <Flex
          vertical
          gap={2}
          className={open ? 'flotilla-toast-body flotilla-toast-open' : 'flotilla-toast-body'}
          {...(open && openNotification(open, !!alert?.session))}
        >
          <Flex gap={6} align="center">
            {header}
          </Flex>
          {!narrow && <span className="pk-truncate">{body}</span>}
          {!narrow && meta && <span className="pk-text-secondary pk-truncate">{meta}</span>}
        </Flex>
        <Button
          size="small"
          type="text"
          aria-label="Close notification"
          icon={<CloseOutlined />}
          onClick={() => closeToast(toast.id)}
        />
      </Flex>
      <ToastCountdown id={toast.id} labels={labels} />
      {actions}
      {narrow && waiting > 0 && (
        <Flex gap={8} align="center" justify="space-between" className="flotilla-toast-waiting">
          <span className="pk-text-secondary">{waiting} more waiting</span>
          <Button
            size="small"
            type="link"
            className="flotilla-toast-close-all"
            onClick={closeAllToasts}
          >
            Close all
          </Button>
        </Flex>
      )}
    </div>
  );
}

function reserveToastSpace(stack: HTMLDivElement | null) {
  if (!stack) return;
  const root = document.documentElement.style;
  const measure = () => root.setProperty('--flotilla-toast-height', `${stack.offsetHeight}px`);
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(stack);
  return () => {
    observer.disconnect();
    root.removeProperty('--flotilla-toast-height');
  };
}

export function Toasts() {
  const { toasts: pending, messages } = useNotify();
  const toasts = pending.filter((toast) => toast.type !== 'message' || messages.has(toast.key));
  const deploy = useDeployNotice().notice;
  const countdown = useDeployCountdown();
  const narrow = useNarrow();
  const hasItems = toasts.length > 0 || deploy !== null || countdown !== null;
  const vvBox = useVisualViewportBox(narrow && hasItems);
  const visible = narrow ? 1 : VISIBLE;
  const timers = useToastTimers(visible, toasts);
  if (!hasItems) return null;
  const waiting = Math.max(0, toasts.length - visible);
  const style =
    narrow && vvBox && vvBox.top > 0
      ? { top: `calc(var(--flotilla-head, 56px) + ${vvBox.top + 6}px)` }
      : undefined;
  return (
    <div ref={reserveToastSpace} className="flotilla-toasts" aria-live="polite" style={style}>
      {countdown && (
        <div className="flotilla-toast flotilla-deploy-notice" role="status">
          <Flex gap={4} align="center" wrap>
            <strong>{countdown.headline}</strong>
            {countdown.commit && <code>{countdown.commit.slice(0, 8)}</code>}
            {countdown.text && <span className="pk-break">{countdown.text}</span>}
          </Flex>
        </div>
      )}
      <DeployNotice />
      {toasts.slice(0, visible).map((toast) => (
        <ToastCard
          key={toast.id}
          toast={toast}
          narrow={narrow}
          timers={timers}
          waiting={narrow ? waiting : 0}
        />
      ))}
      {!narrow && waiting > 0 && (
        <div className="flotilla-toast-more">
          <span className="pk-text-secondary">{waiting} more waiting</span>
        </div>
      )}
    </div>
  );
}
