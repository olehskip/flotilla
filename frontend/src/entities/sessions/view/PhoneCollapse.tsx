import * as React from 'react';
import { useEffect, useRef, type ReactNode } from 'react';
import * as prefs from '../doingPrefs';
import { useStableCallback } from '../../../ui/useStableCallback';
function isComposerText(target: EventTarget): boolean {
  return target instanceof HTMLTextAreaElement && !!target.closest('[data-main-composer]');
}

const HEADER_SELECTOR =
  '.flotilla-head, .flotilla-session-head, .flotilla-session-provenance, ' +
  '.flotilla-pane-tabs, .flotilla-chat-sync';
const TAP_WINDOW_MS = 1000;

function inHeader(target: EventTarget | null): boolean {
  return target instanceof Element && !!target.closest(HEADER_SELECTOR);
}

// A tap blurs the composer before its click. Keep the header in place until the click runs.
export function useTypingCollapse(enabled: boolean) {
  const lastDown = useRef<Pick<PointerEvent, 'target' | 'timeStamp'> | null>(null);
  const pending = useRef<(() => void) | null>(null);
  const cancelPending = () => {
    pending.current?.();
    pending.current = null;
  };

  const restore = useStableCallback(() => {
    cancelPending();
    prefs.blurPhoneComposer();
  });
  useEffect(() => {
    if (!enabled) return;
    const onDown = ({ target, timeStamp }: PointerEvent) => {
      lastDown.current = { target, timeStamp };
    };
    document.addEventListener('pointerdown', onDown, true);
    return () => {
      document.removeEventListener('pointerdown', onDown, true);
      restore();
    };
  }, [enabled, restore]);

  const restoreAfterClick = () => {
    cancelPending();
    // The window hears the click after React's root listener has handled it.
    let timer = window.setTimeout(restore, TAP_WINDOW_MS);
    const onClick = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(restore, 0);
    };
    window.addEventListener('click', onClick, { once: true });
    pending.current = () => {
      window.removeEventListener('click', onClick);
      window.clearTimeout(timer);
    };
  };

  const onFocus = (event: React.FocusEvent) => {
    if (!enabled || !isComposerText(event.target)) return;
    cancelPending();
    prefs.focusPhoneComposer();
  };
  const onBlur = (event: React.FocusEvent) => {
    if (!enabled || !isComposerText(event.target)) return;
    const down = lastDown.current;
    const tapped =
      down && event.nativeEvent.timeStamp - down.timeStamp < TAP_WINDOW_MS && inHeader(down.target);
    if (inHeader(event.relatedTarget) || tapped) restoreAfterClick();
    else prefs.blurPhoneComposer();
  };
  return { onFocus, onBlur };
}

type CollapseProps = { collapsed: boolean; children: ReactNode };
export function PhoneCollapse({ collapsed, children }: CollapseProps) {
  return (
    <div
      className="flotilla-collapse"
      data-collapsed={collapsed ? '' : undefined}
      inert={collapsed}
    >
      <div className="flotilla-collapse-clip">{children}</div>
    </div>
  );
}
