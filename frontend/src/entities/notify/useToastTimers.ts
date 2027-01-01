import { useMemo, useEffect, useRef } from 'react';
import { kindColor } from '../messages/details';
import { alertColor } from './model';
import { useNotify, type Toast } from './NotifyProvider';

type Timer = {
  remaining: number;
  active: boolean;
  hovered: boolean;
  focused: boolean;
  running?: { handle: number; deadline: number };
};

function pause(timer: Timer) {
  if (!timer.running) return;
  window.clearTimeout(timer.running.handle);
  timer.remaining = Math.max(0, timer.running.deadline - performance.now());
  timer.running = undefined;
}

/** Count only active time on screen, retaining the balance while a card is queued. */
export function useToastTimers(visible: number, toasts: Toast[]) {
  const { alerts, messages, closeToast } = useNotify();
  const timers = useRef(new Map<string, Timer>()).current;
  const queued = useRef(new Map<string, number>()).current;
  const labels = useRef(new Map<string, (label: string) => void>()).current;
  const lastInput = useRef(-Infinity);

  const sync = useMemo(
    () => (id: string, timer: Timer) => {
      const label = labels.get(id);
      if (!timer.active || timer.hovered || timer.focused) {
        pause(timer);
        const reason = timer.active ? 'Paused' : 'Waiting for activity';
        label?.(`${reason} · ${Math.ceil(timer.remaining / 1000)}s`);
        return;
      }
      if (timer.running) return;
      const deadline = performance.now() + timer.remaining;
      function tick() {
        const left = deadline - performance.now();
        if (left <= 0) {
          closeToast(id, { seen: false });
          return;
        }
        const seconds = Math.ceil(left / 1000);
        label?.(`Hides in ${seconds}s`);
        timer.running = {
          deadline,
          handle: window.setTimeout(tick, left - (seconds - 1) * 1000),
        };
      }
      tick();
    },
    [closeToast, labels],
  );

  useEffect(() => {
    let focused = document.hasFocus();
    const activity = (event: Event) => {
      if (!focused || document.visibilityState !== 'visible') return;
      if ((event.target as Element | null)?.closest?.('.flotilla-toast')) return;
      lastInput.current = performance.now();
      for (const [id, timer] of timers) {
        if (timer.active) continue;
        timer.active = true;
        sync(id, timer);
      }
    };
    const away = () => {
      lastInput.current = -Infinity;
      for (const [id, timer] of timers) {
        timer.active = false;
        sync(id, timer);
      }
    };
    const blur = () => {
      focused = false;
      away();
    };
    const focus = () => {
      focused = true;
    };
    const visibility = () => {
      if (document.visibilityState !== 'visible') away();
    };
    const inputs = [
      'pointermove',
      'pointerdown',
      'mousedown',
      'keydown',
      'wheel',
      'scroll',
      'touchstart',
    ];
    for (const type of inputs)
      window.addEventListener(type, activity, { capture: true, passive: true });
    window.addEventListener('blur', blur);
    window.addEventListener('focus', focus);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      for (const type of inputs) window.removeEventListener(type, activity, true);
      window.removeEventListener('blur', blur);
      window.removeEventListener('focus', focus);
      document.removeEventListener('visibilitychange', visibility);
      for (const timer of timers.values()) pause(timer);
    };
  }, [timers, sync]);

  useEffect(() => {
    const open = new Set(toasts.map((toast) => toast.id));
    const passing = new Set<string>();
    for (const toast of toasts.slice(0, visible)) {
      if (toast.type === 'alert') {
        const alert = alerts.find((item) => item.id === toast.alertId);
        if (alert && alertColor(alert) === 'warning') passing.add(toast.id);
      } else if (toast.type === 'message' && !toast.overdue) {
        const row = messages.get(toast.key);
        if (row && kindColor(row) === 'processing') passing.add(toast.id);
      }
    }
    for (const [id, timer] of timers) {
      if (passing.has(id)) continue;
      pause(timer);
      labels.get(id)?.('');
      queued.set(id, timer.remaining);
      timers.delete(id);
    }
    for (const id of queued.keys()) if (!open.has(id)) queued.delete(id);
    for (const id of passing) {
      let timer = timers.get(id);
      if (!timer) {
        timer = {
          remaining: queued.get(id) ?? 5000,
          active: performance.now() - lastInput.current <= 3000,
          hovered: false,
          focused: false,
        };
        queued.delete(id);
        timers.set(id, timer);
      }
      sync(id, timer);
    }
  }, [alerts, messages, toasts, timers, queued, visible, sync, labels]);

  const setPaused = (id: string, reason: 'hovered' | 'focused', value: boolean) => {
    const timer = timers.get(id);
    if (!timer) return;
    timer[reason] = value;
    sync(id, timer);
  };
  return { setPaused, labels };
}
