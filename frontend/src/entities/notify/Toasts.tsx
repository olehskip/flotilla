import { AlertCard, openNotification } from './AlertCard';
import { CloseOutlined } from '@ant-design/icons';
import { Button, Flex, Tag } from 'antd';
import { useAction } from '#board-ui';
import { useEffect, useRef, useState } from 'react';
import { navigate, sessionPath } from '../../app/router';
import { useNarrow } from '../../ui/useNarrow';
import { useDeployCountdown } from '../deploy/DeployCountdown';
import { DeployNotice } from '../deploy/DeployNotice';
import { useDeployNotice } from '../deploy/provider';
import { replyHint } from '../messages/model';
import { kindColor, messageTag } from '../messages/details';
import * as model from './model';
import { useNotify, type Toast } from './NotifyProvider';
import { telegramActions } from './telegramOps';

const VISIBLE = 3;
const TOAST_MS = 8000;
/** On a phone a passing toast goes after this long on screen (phone-toasts D1). */
const PHONE_TOAST_MS = 5000;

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
  return (alert: model.UserAlert, background = false) => {
    if (!alert.seen) {
      void act.run(`alert-seen:${alert.id}`, (signal) => model.markAlertSeen(alert.id, signal), {
        name: 'Mark alert seen',
        success: null,
        refresh: notify.refreshAlerts,
      });
    }
    if (background || model.alertSpec(alert).navigateOnly) {
      if (alert.session) navigate(sessionPath(alert.session), { background });
    } else {
      notify.openDrawer({ type: 'alert', id: alert.id });
    }
  };
}

/** Only mouse hover pauses the timer. Phone toasts retain elapsed time across remounts. */
function ToastCard({
  toast,
  narrow,
  shown,
  waiting = 0,
}: {
  toast: Toast;
  narrow: boolean;
  shown: Map<string, number>;
  waiting?: number;
}) {
  const notify = useNotify();
  const act = useAction();
  const openAlert = useOpenAlert();
  const [hovered, setHovered] = useState(false);
  const { closeToast, closeAllToasts } = notify;
  const row = toast.type === 'message' ? notify.messages.get(toast.key) : undefined;
  const alert =
    toast.type === 'alert' ? notify.alerts.find((item) => item.id === toast.alertId) : undefined;
  const sticky =
    toast.type === 'telegram' ||
    (alert && model.alertColor(alert) === 'error') ||
    (row && kindColor(row) === 'error');
  const auto = narrow ? !sticky : !toast.sticky;
  const limit = narrow ? PHONE_TOAST_MS : TOAST_MS;

  const mounted = useRef(0);

  useEffect(() => {
    if (!auto || hovered) return;
    // A phone carries the time over when the toast shows again; a wide screen starts afresh (D6).
    const spent = () => (narrow ? (shown.get(toast.id) ?? 0) : mounted.current);
    const started = Date.now();
    const left = Math.max(0, limit - spent());
    const timer = window.setTimeout(() => closeToast(toast.id, { seen: false }), left);
    return () => {
      window.clearTimeout(timer);
      const total = spent() + Date.now() - started;
      if (narrow) shown.set(toast.id, total);
      else mounted.current = total;
    };
  }, [auto, limit, narrow, toast.id, hovered, closeToast, shown]);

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
      // An intruder alert stays until closed (TG2); the others leave once opened without duplicating model.markAlertSeen.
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
      onPointerEnter={(event) => event.pointerType === 'mouse' && setHovered(true)}
      onPointerLeave={() => setHovered(false)}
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

export type RectLike = { top: number; bottom: number; width: number; height: number };

export type ViewportMetrics = {
  layoutHeight: number;
  visualTop?: number;
  visualHeight?: number;
};

const DOCK_BAND_PX = 48;

const isVisibleRect = (rect: RectLike) => rect.width > 0 && rect.height > 0;

/**
 * Compute how far above the bottom of the layout viewport `.flotilla-toasts` must sit to clear
 * every docked composer and chat jump button (including when `visualViewport` is shrunk by a
 * virtual keyboard), or `null` when nothing occupies the dock band.
 */
export function computeToastClearance(
  composers: readonly RectLike[],
  jumps: readonly RectLike[],
  viewport: ViewportMetrics,
): number | null {
  if (viewport.layoutHeight < 0) return null;
  const { visualHeight = 0, visualTop = 0 } = viewport;
  const visibleBottom = visualHeight > 0 ? visualTop + visualHeight : viewport.layoutHeight;

  const top = (rects: readonly RectLike[], bottom: number) =>
    rects.reduce(
      (min, rect) =>
        isVisibleRect(rect) && rect.top < visibleBottom && rect.bottom >= bottom - DOCK_BAND_PX
          ? Math.min(min, rect.top)
          : min,
      Infinity,
    );
  const composerTop = top(composers, visibleBottom);
  const jumpTop = top(jumps, Math.min(visibleBottom, composerTop));
  const minTop = Math.min(composerTop, jumpTop);
  if (minTop === Infinity) return null;
  let clearance = Math.max(0, Math.ceil(viewport.layoutHeight - minTop)) || 0;
  if (viewport.layoutHeight - clearance > minTop) clearance += 1;
  return clearance;
}

function useComposerClearance(active: boolean): number | null {
  const [clearance, setClearance] = useState<number | null>(null);
  useEffect(() => {
    if (!active) return;
    let raf = 0;
    const measure = () => {
      const rects = (selector: string) =>
        Array.from(document.querySelectorAll(selector), (el) => el.getBoundingClientRect());
      const composers = [...rects('.flotilla-chat-composer'), ...rects('.flotilla-review-footer')];
      const jumps = rects('.flotilla-chat-jump');
      const vv = window.visualViewport;
      const next = computeToastClearance(composers, jumps, {
        layoutHeight: window.innerHeight,
        visualTop: vv?.offsetTop,
        visualHeight: vv?.height,
      });
      setClearance(next);
    };
    const schedule = () => {
      if (raf) return;
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        measure();
      });
    };
    measure();
    window.addEventListener('resize', schedule);
    const vv = window.visualViewport;
    vv?.addEventListener('resize', schedule);
    vv?.addEventListener('scroll', schedule);
    document.addEventListener('scroll', schedule, true);
    const observer = new MutationObserver((records) => {
      const inChat = ({ target }: MutationRecord) =>
        typeof Element !== 'undefined' &&
        target instanceof Element &&
        target.closest('.flotilla-chat-scroll');
      if (!records?.length || !records.every(inChat)) schedule();
    });
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['class', 'hidden', 'style'],
    });
    return () => {
      if (raf) window.cancelAnimationFrame(raf);
      window.removeEventListener('resize', schedule);
      vv?.removeEventListener('resize', schedule);
      vv?.removeEventListener('scroll', schedule);
      document.removeEventListener('scroll', schedule, true);
      observer.disconnect();
    };
  }, [active]);
  return active ? clearance : null;
}

export function Toasts() {
  const { toasts } = useNotify();
  const deploy = useDeployNotice().notice;
  const countdown = useDeployCountdown();
  const narrow = useNarrow();
  const clearance = useComposerClearance(
    narrow && (toasts.length > 0 || deploy !== null || countdown !== null),
  );
  const shown = useRef(new Map<string, number>()).current;
  // Forget the screen time of toasts that are gone.
  useEffect(() => {
    const open = new Set(toasts.map((toast) => toast.id));
    for (const id of shown.keys()) if (!open.has(id)) shown.delete(id);
  }, [toasts, shown]);
  if (!toasts.length && !deploy && !countdown) return null;
  const visible = narrow ? 1 : VISIBLE;
  const waiting = Math.max(0, toasts.length - visible);
  return (
    <div
      className="flotilla-toasts"
      aria-live="polite"
      style={clearance === null ? undefined : { bottom: clearance + 8 }}
    >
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
          shown={shown}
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
