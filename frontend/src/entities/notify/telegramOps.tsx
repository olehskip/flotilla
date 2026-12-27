import { Button, Flex } from 'antd';
import type { useAction, useConfirmAction } from '#board-ui';
import {
  setTelegram,
  telegramName,
  telegramStep,
  type Telegram,
  type TelegramRequest,
} from './model';

type Confirm = ReturnType<typeof useConfirmAction>;
type Act = ReturnType<typeof useAction>;
type Refresh = () => Promise<unknown>;

export const telegramKey = (step: string, requestId?: string) =>
  requestId === undefined ? `telegram:${step}` : `telegram:${step}:${requestId}`;

const decide =
  (step: 'approve' | 'reject') => (act: Act, request: TelegramRequest, refresh: Refresh) => {
    const target = telegramName(request);
    const accept = step === 'approve';
    const key = telegramKey(step, request.request_id);
    return act.run(key, (signal) => telegramStep(step, request, signal), {
      name: accept ? 'Link Telegram' : 'Reject Telegram request of',
      target,
      success: accept ? `${target} can now use the forum bot` : null,
      timeoutMs: 15_000,
      refresh,
    });
  };
export const accept = decide('approve');
export const reject = decide('reject');

/** Forget the linked chat: it stops receiving alerts (TG2). */
export function unlink(confirm: Confirm, telegram: Telegram, refresh: Refresh) {
  const who = telegram.linked ? telegramName(telegram.linked) : 'the chat';
  return confirm.run({
    key: telegramKey('unlink'),
    title: `Unlink ${who}?`,
    effect: <p>Forum alerts stop. Send a new message in the forum to request access again.</p>,
    okText: 'Unlink',
    name: 'Unlink Telegram',
    target: who,
    danger: true,
    action: (signal) => telegramStep('unlink', null, signal),
    timeoutMs: 15_000,
    success: `${who} unlinked`,
    refresh,
  });
}

/** Turn one kind on or off, or set the mute (TG5, TG6). */
export function configure(act: Act, change: Parameters<typeof setTelegram>[0], refresh: Refresh) {
  return act.run(telegramKey('settings'), (signal) => setTelegram(change, signal), {
    name: 'Save Telegram settings',
    success: null,
    timeoutMs: 15_000,
    refresh,
    inlineError: true,
  });
}

/** The next 08:00 in the browser's time, for "until tomorrow 08:00" (TG6). */
export function nextMorning(): Date {
  const date = new Date();
  if (date.getHours() >= 8) date.setDate(date.getDate() + 1);
  date.setHours(8, 0, 0, 0);
  return date;
}

export function telegramActions(act: Act, request: TelegramRequest, refresh: Refresh) {
  return (
    <Flex gap={8}>
      <Button
        size="small"
        type="primary"
        loading={act.pending(telegramKey('approve', request.request_id))}
        onClick={() => void accept(act, request, refresh)}
      >
        Accept
      </Button>
      <Button
        size="small"
        loading={act.pending(telegramKey('reject', request.request_id))}
        onClick={() => void reject(act, request, refresh)}
      >
        Reject
      </Button>
    </Flex>
  );
}
