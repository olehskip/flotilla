// @vitest-environment jsdom
import { act, fireEvent, render, renderHook, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import * as viewport from '../../ui/useNarrow';
import * as deploy from '../deploy/provider';
import * as countdown from '../deploy/DeployCountdown';
import * as notify from './NotifyProvider';
import type { Toast } from './NotifyProvider';
import { alert, message, request } from './notify.fixtures';
import { Toasts } from './Toasts';
import { useToastTimers } from './useToastTimers';

const info: Toast = { type: 'message', id: 'm:info:new', key: 'info' };
const refused: Toast = { type: 'message', id: 'm:refuse:new', key: 'refuse' };
const overdue: Toast = { type: 'message', id: 'm:overdue:overdue', key: 'overdue', overdue: true };
const link: Toast = { type: 'telegram', id: 't:first', requestId: 'first' };
const passing = [
  alert('new_message'),
  alert('long_tool'),
  alert('guardrail'),
  alert('usage', { remaining: 6 }),
  alert('resource', { level: 'warning' }),
  alert('run', { state: 'ended' }),
  alert('agent_alert'),
];
const urgent = [
  alert('question', { kind: 'permission' }, { id: 'permission' }),
  alert('resource', { level: 'critical' }, { id: 'critical' }),
  alert('run', { state: 'failed' }, { id: 'failed' }),
  alert('usage', { remaining: 5 }, { id: 'low' }),
  alert('usage', { remaining: 0 }, { id: 'empty' }),
  alert('agent_alert', { level: 'urgent' }, { id: 'urgent' }),
  ...(
    [
      'question',
      'secret_request',
      'telegram_intruder',
      'session_start',
      'peer_graph',
      'session_control',
      'oom_kill',
      'session_error',
      'provider_incident',
    ] as const
  ).map((kind) => alert(kind)),
];
const toast = ({ id }: { id: string }): Toast => ({ type: 'alert', id: 'a:' + id, alertId: id });
const [second, third, , , warning, ended] = passing.map(toast);
const closeToast = vi.fn();
const closeAllToasts = vi.fn();
const notice = { key: 'v2', text: 'Board updated: 2 commits', changes: null };
const cards = () =>
  document.querySelectorAll<HTMLElement>('.flotilla-toast:not(.flotilla-deploy-notice)');
const tick = (ms: number) =>
  act(() => {
    vi.advanceTimersByTime(ms);
  });
const fire = (event = 'wheel') => fireEvent(document.body, new Event(event));

function scene(phone = false) {
  vi.spyOn(viewport, 'useNarrow').mockReturnValue(phone);
  const rows = [message('info'), message('refuse', 'refuse'), message('overdue', 'ask', 'overdue')];
  const state = {
    messages: new Map(rows.map((row) => [row.key, row])),
    alerts: [...passing, ...urgent],
    telegram: { data: { pending: [request('first')] } },
    closeToast,
    closeAllToasts,
    toasts: [] as Toast[],
  };
  vi.spyOn(notify, 'useNotify').mockReturnValue(
    state as unknown as ReturnType<typeof notify.useNotify>,
  );
  const { rerender } = render(<Toasts />);
  function show(...toasts: Toast[]) {
    state.toasts = toasts;
    rerender(<Toasts />);
  }
  return { show, state };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  vi.spyOn(document, 'hasFocus').mockReturnValue(true);
  vi.spyOn(countdown, 'useDeployCountdown').mockReturnValue(null);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([true, false])('shows an ended run’s remaining active seconds, phone=%s', (phone) => {
  const { show } = scene(phone);
  show(ended);
  const timer = screen.getByRole('timer');
  tick(10000);
  expect(timer.textContent).toBe('Waiting for activity · 5s');
  fire(phone ? 'touchstart' : 'pointermove');
  expect(timer.textContent).toBe('Hides in 5s');
  const renders = vi.mocked(notify.useNotify).mock.calls.length;
  tick(1250);
  expect(timer.textContent).toBe('Hides in 4s');
  expect(notify.useNotify).toHaveBeenCalledTimes(renders);
  const close = screen.getByRole('button', { name: 'Close notification' });
  fireEvent.focus(close);
  tick(10000);
  expect(timer.textContent).toBe('Paused · 4s');
  fireEvent.blur(close);
  tick(749);
  expect(timer.textContent).toBe('Hides in 4s');
  tick(1);
  expect(timer.textContent).toBe('Hides in 3s');
  tick(2999);
  expect(timer.textContent).toBe('Hides in 1s');
  expect(closeToast).not.toHaveBeenCalled();
  tick(1);
  expect(closeToast.mock.calls).toEqual([[ended.id, { seen: false }]]);
});

it.each([true, false])(
  'D1, D8 expires passing cards once at exactly five active seconds, phone=%s',
  (phone) => {
    const { show } = scene(phone);
    const stack = [info, ...passing.map(toast)];
    for (const [i, card] of stack.entries()) {
      fire('pointermove');
      tick(2000);
      show(card);
      expect(cards()).toHaveLength(1);
      tick(4999);
      expect(closeToast).toHaveBeenCalledTimes(i);
      tick(1);
      expect(closeToast).toHaveBeenNthCalledWith(i + 1, card.id, { seen: false });
      show();
    }
    tick(10000);
    expect(closeToast).toHaveBeenCalledTimes(stack.length);
  },
);

it.each([true, false])('D8 keeps urgent cards visible during activity, phone=%s', (phone) => {
  const { show } = scene(phone);
  for (const card of [refused, overdue, link, ...urgent.map(toast)]) {
    fire();
    show(card, ...(phone ? [info] : []));
    expect(screen.queryByRole('timer')).toBeNull();
    for (let i = 0; i < 10; i++) {
      fire();
      tick(1000);
    }
    expect(cards()).toHaveLength(1);
    show();
  }
  expect(closeToast).not.toHaveBeenCalled();
});

it('D12 cancels expiry on escalation', () => {
  const { show, state } = scene();
  fire();
  show(warning, info);
  tick(4999);
  state.alerts = state.alerts.map((a) =>
    a.id === 'resource' ? alert('resource', { level: 'critical' }) : a,
  );
  show(warning, info);
  expect(within(cards()[0]).queryByRole('timer')).toBeNull();
  tick(10000);
  expect(closeToast.mock.calls).toEqual([[info.id, { seen: false }]]);
});

it.each(['pointermove', 'pointerdown', 'mousedown', 'keydown', 'wheel', 'scroll', 'touchstart'])(
  'D2 starts idle cards once on %s',
  (event) => {
    const { show } = scene();
    fire();
    tick(3001);
    show(info);
    tick(10000);
    fire(event);
    for (let i = 0; i < 4; i++) {
      tick(1000);
      fire('pointermove');
    }
    tick(999);
    expect(closeToast).not.toHaveBeenCalled();
    tick(1);
    expect(closeToast).toHaveBeenCalledOnce();
  },
);

it.each(['hidden', 'blur'])('D6, D11 waits for fresh input after %s', (away) => {
  const { show } = scene();
  function setAway(value: boolean) {
    if (away === 'hidden') {
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(value ? 'hidden' : 'visible');
      fireEvent(document, new Event('visibilitychange'));
    } else {
      vi.mocked(document.hasFocus).mockReturnValue(!value);
      fireEvent(window, new Event(value ? 'blur' : 'focus'));
    }
  }
  fire();
  tick(3000);
  show(info);
  tick(1500);
  setAway(true);
  show(second, info);
  tick(9999);
  fire();
  tick(1);
  setAway(false);
  expect(within(cards()[1]).getByRole('timer').textContent).toBe('Waiting for activity · 4s');
  tick(10000);
  fire('keydown');
  tick(3499);
  expect(closeToast).not.toHaveBeenCalled();
  tick(1);
  expect(closeToast).toHaveBeenCalledWith(info.id, { seen: false });
  tick(1499);
  expect(closeToast).toHaveBeenCalledOnce();
  tick(1);
  expect(closeToast.mock.calls.map(([id]) => id)).toEqual([info.id, second.id]);
});

it('D7 counts only visible time for displaced and queued phone cards', () => {
  const { show } = scene(true);
  fire();
  show(info, third);
  tick(2000);
  show(second, info, third);
  tick(10000);
  fire('touchstart');
  show(info, third);
  expect(screen.getByRole('timer').textContent).toBe('Hides in 3s');
  tick(2999);
  expect(closeToast).toHaveBeenCalledOnce();
  tick(1);
  fire('touchstart');
  show(third);
  tick(4999);
  expect(closeToast).toHaveBeenCalledTimes(2);
  tick(1);
  expect(closeToast.mock.calls.map(([id]) => id)).toEqual([second.id, info.id, third.id]);
});

it('D10 avoids rerenders on pointer bursts and removes listeners and timers', () => {
  const listeners = [window, document].map((target: EventTarget) => ({
    added: vi.spyOn(target, 'addEventListener'),
    removed: vi.spyOn(target, 'removeEventListener'),
  }));
  vi.spyOn(notify, 'useNotify').mockReturnValue({
    messages: new Map([['info', message('info')]]),
    alerts: [],
    closeToast,
  } as unknown as ReturnType<typeof notify.useNotify>);
  let renders = 0;
  const { unmount } = renderHook(() => {
    renders++;
    return useToastTimers(1, [info]);
  });
  fire('pointermove');
  const before = renders;
  for (let i = 0; i < 100; i++) fire('pointermove');
  expect(renders).toBe(before);
  unmount();
  const capture = (options?: boolean | EventListenerOptions) =>
    typeof options === 'boolean' ? options : !!options?.capture;
  for (const { added, removed } of listeners) {
    for (const [type, callback, options] of added.mock.calls) {
      if (type === 'selectionchange') continue; // React's root listener
      expect(
        removed.mock.calls.some(
          ([event, listener, opts]) =>
            event === type && listener === callback && capture(opts) === capture(options),
        ),
        type,
      ).toBe(true);
    }
  }
  expect(vi.getTimerCount()).toBe(0);
  tick(10000);
  expect(closeToast).not.toHaveBeenCalled();
});

it('D3 pauses on mouse hover but not touch', () => {
  const { show } = scene();
  fire();
  show(info);
  tick(2000);
  const [card] = cards();
  fireEvent.pointerOver(card, { pointerType: 'mouse' });
  tick(10000);
  fireEvent.pointerOut(card, { pointerType: 'mouse' });
  fireEvent.pointerOver(card, { pointerType: 'touch' });
  tick(2999);
  expect(closeToast).not.toHaveBeenCalled();
  fireEvent.pointerOut(card, { pointerType: 'touch' });
  tick(1);
  expect(closeToast).toHaveBeenCalledOnce();
});

it('D7 resets the budget after removal', () => {
  const { show } = scene();
  fire();
  show(info);
  tick(2000);
  show();
  tick(5000);
  fire();
  show(info);
  tick(4999);
  expect(closeToast).not.toHaveBeenCalled();
  tick(1);
  expect(closeToast).toHaveBeenCalledOnce();
});

it('D13 immediately replaces an evicted message with a queued permission', () => {
  const { state, show } = scene(true);
  fire();
  show(info, toast(urgent[0]));
  const body = () => document.querySelector('.flotilla-toast-body')?.textContent;
  expect(body()).toBe('INFOa → b');
  state.messages = new Map([['newer', message('newer')]]);
  show(info, toast(urgent[0]));
  expect(body()).toBe('PERMISSIONw1');
  for (let i = 0; i < 10; i++) {
    fire();
    tick(1000);
  }
  expect(body()).toBe('PERMISSIONw1');
  expect(closeToast).not.toHaveBeenCalledWith('a:permission', expect.anything());
});

it('D1-D3 puts waiting controls inside one collapsed phone card, after the deploy notice', () => {
  const { show } = scene(true);
  show(info);
  expect(cards()).toHaveLength(1);
  expect(cards()[0].classList.contains('flotilla-toast-collapsed')).toBe(true);
  expect(cards()[0].textContent).toContain('a → b');
  expect(screen.queryByText(/more waiting|Close all/)).toBeNull();
  vi.spyOn(deploy, 'useDeployNotice').mockReturnValue({ notice, dismiss: vi.fn() });
  show();
  expect(cards()).toHaveLength(0);
  expect(screen.queryByText(/more waiting|Close all/)).toBeNull();
  for (const rest of [[], [second], [second, third]]) {
    fire();
    show(info, ...rest);
    expect(document.querySelector('.flotilla-toasts')?.firstElementChild?.textContent).toContain(
      notice.text,
    );
    expect(cards()).toHaveLength(1);
    expect(document.querySelector('.flotilla-toast-more')).toBeNull();
    expect(cards()[0].textContent).not.toMatch(/new_message|long_tool/);
    expect(document.querySelector('.flotilla-toast-body')?.textContent).toBe('INFOa → b');
    if (rest.length) expect(cards()[0].textContent).toContain(rest.length + ' more waiting');
    else expect(screen.queryByText(/more waiting|Close all/)).toBeNull();
  }
  const card = cards()[0];
  const close = within(card).getByRole('button', { name: 'Close all' });
  expect(close.classList.contains('flotilla-toast-close-all')).toBe(true);
  expect(close.closest('.flotilla-toast-body')).toBeNull();
  fireEvent.click(close);
  expect(closeAllToasts).toHaveBeenCalledOnce();
  tick(5000);
  expect(closeToast.mock.calls).toEqual([[info.id, { seen: false }]]);
  expect(screen.getByText(notice.text)).toBeTruthy();
});

it('D4 shows three expanded desktop cards followed by a separate waiting pill', () => {
  const { show } = scene();
  for (const n of [3, 5]) {
    show(...passing.slice(0, n).map(toast));
    expect(cards()).toHaveLength(3);
    expect(document.querySelector('.flotilla-toast-collapsed')).toBeNull();
    expect(screen.queryByText('Close all')).toBeNull();
    if (n === 5)
      expect(document.querySelector('.flotilla-toasts')?.lastElementChild).toBe(
        screen.getByText('2 more waiting').closest('.flotilla-toast-more'),
      );
    else expect(document.querySelector('.flotilla-toast-more')).toBeNull();
  }
});

it.each([true, false])(
  'D10 follows the visual viewport below the board header only on phones, phone=%s',
  (phone) => {
    const visual = Object.assign(new EventTarget(), { height: 844, offsetTop: 0 });
    vi.stubGlobal('visualViewport', visual);
    vi.stubGlobal('innerHeight', 844);
    const { show } = scene(phone);
    show(info);
    const style = () => document.querySelector<HTMLElement>('.flotilla-toasts')?.style.cssText;
    expect(style()).toBe('');
    visual.height = 450;
    for (const offset of [0, 96, 64]) {
      if (offset === 64) {
        vi.spyOn(deploy, 'useDeployNotice').mockReturnValue({ notice, dismiss: vi.fn() });
        show();
      }
      visual.offsetTop = offset;
      act(() => {
        visual.dispatchEvent(new Event('resize'));
      });
      tick(50);
      expect(style()).toBe(
        phone && offset ? `top: calc(var(--flotilla-head, 56px) + ${offset + 6}px);` : '',
      );
    }
  },
);
