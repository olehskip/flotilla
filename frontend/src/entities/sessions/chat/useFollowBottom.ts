import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useNarrow } from '../../../ui/useNarrow';

const NEAR_BOTTOM_PX = 80;
export const BOTTOM_EPS_PX = 2;
const SCROLL_IDLE_MS = 150;
export const distanceFromEnd = (el: HTMLElement) =>
  el.scrollHeight - el.scrollTop - el.clientHeight;
const noBottom = { top: 0, clientHeight: 0 };
// Follow only while idle. Wheel, touch and pointer gestures take priority over resize and polling.
export function useFollowBottom(end: number, paused: boolean) {
  const narrow = useNarrow();
  const upwardTolerance = narrow ? BOTTOM_EPS_PX : 4;
  const scroller = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const scroll = useRef({
    following: true,
    bottom: noBottom,
    own: null as number | null,
    held: false,
    scrolling: false,
    jumping: false,
    settle: () => {},
    paused,
  }).current;
  scroll.paused = paused;
  if (paused) {
    scroll.following = false;
    scroll.bottom = noBottom;
  }
  const [following, setFollowing] = useState(true);
  const [seenEnd, setSeenEnd] = useState(end);
  const follow = useCallback(
    (value: boolean) => {
      scroll.following = value;
      if (!value) scroll.bottom = noBottom;
      setFollowing(value);
    },
    [scroll],
  );
  const toBottom = useCallback(() => {
    const element = scroller.current;
    if (!element || scroll.held || scroll.scrolling || scroll.jumping) return;
    const selection = window.getSelection?.();
    if (selection && !selection.isCollapsed && element.contains(selection.anchorNode)) return;
    const { scrollTop, clientHeight, scrollHeight } = element;
    const target = Math.max(0, scrollHeight - clientHeight);
    const left = target - scrollTop;
    const grown = Math.max(0, clientHeight - scroll.bottom.clientHeight);
    if (
      scroll.bottom.clientHeight &&
      scrollTop < scroll.bottom.top - grown - upwardTolerance &&
      left > BOTTOM_EPS_PX
    )
      return follow(false);
    if (left > BOTTOM_EPS_PX) {
      element.scrollTop = target;
      scroll.own = target;
    } else if (scrollTop < scroll.bottom.top) {
      // Layout clamped the end. Its scroll event can arrive after the next live row grows.
      scroll.own = scrollTop;
    }
    scroll.bottom = { top: left > BOTTOM_EPS_PX ? target : scrollTop, clientHeight };
  }, [scroll, follow, upwardTolerance]);
  const syncBottom = useCallback(() => {
    if (scroll.following) toBottom();
  }, [toBottom, scroll]);
  React.useLayoutEffect(syncBottom, [end, paused, syncBottom]);
  useEffect(() => {
    if (following) setSeenEnd(end);
  }, [following, end]);
  useEffect(() => {
    const element = scroller.current;
    if (!element || !content.current) return;
    let lastTop = element.scrollTop;
    let resumeAtEnd = false;
    let idle: number | undefined;
    const stop = () => {
      follow(false);
      resumeAtEnd = false;
    };
    const distance = () => distanceFromEnd(element);
    const canResume = (left: number) => (narrow ? left <= BOTTOM_EPS_PX : left < NEAR_BOTTOM_PX);
    const settle = () => {
      window.clearTimeout(idle);
      idle = window.setTimeout(() => {
        scroll.scrolling = false;
        scroll.jumping = false;
        if (scroll.held || scroll.paused) return;
        if (!scroll.following && resumeAtEnd && canResume(distance())) follow(true);
        resumeAtEnd = false;
        syncBottom();
      }, SCROLL_IDLE_MS);
    };
    scroll.settle = settle;
    const onScroll = () => {
      const top = element.scrollTop;
      const up = top < lastTop - 0.5;
      lastTop = top;
      if (scroll.paused) return;
      if (scroll.own !== null && Math.abs(top - scroll.own) <= BOTTOM_EPS_PX) {
        scroll.own = null;
        return;
      }
      scroll.own = null;
      // While reading history, only check the end once momentum has settled.
      if (!scroll.following && !scroll.jumping) {
        scroll.scrolling = true;
        // Safari bounces back upward after overscrolling the end. Keep the intent
        // to resume, but don't apply desktop's wider tolerance to an upward gesture.
        if (!up) resumeAtEnd = true;
        else if (!narrow && resumeAtEnd && distance() > BOTTOM_EPS_PX) resumeAtEnd = false;
        settle();
        return;
      }
      const left = distance();
      // Following and still at the end: browser/subpixel adjustment; never triggers follow writes.
      if (scroll.following && left <= BOTTOM_EPS_PX) {
        scroll.bottom = { top, clientHeight: element.clientHeight };
        if (scroll.jumping) {
          scroll.jumping = false;
          scroll.scrolling = false;
          window.clearTimeout(idle);
        }
        return;
      }
      scroll.scrolling = true;
      if (scroll.jumping && !up) {
        resumeAtEnd = true;
        if (left <= BOTTOM_EPS_PX) scroll.jumping = false;
      } else {
        scroll.jumping = false;
        if (up && left > BOTTOM_EPS_PX) stop();
        else if (!up) resumeAtEnd = canResume(left);
      }
      settle();
    };
    const onWheel = (event: WheelEvent) => {
      if (event.deltaY < 0 && element.scrollTop > 0 && !scroll.paused) {
        scroll.jumping = false;
        stop();
      }
    };
    const hold = () => {
      scroll.held = true;
      scroll.jumping = false;
    };
    const onTouchMove = () => {
      scroll.scrolling = true;
      if (
        scroll.following &&
        !scroll.paused &&
        element.scrollTop < lastTop - 1.5 &&
        distance() > BOTTOM_EPS_PX
      ) {
        stop();
      }
      settle();
    };
    const release = () => {
      if (!scroll.held) return;
      scroll.held = false;
      // Keep the scroll guard armed past touchend so delayed scroll events / iOS momentum run free.
      scroll.scrolling = true;
      const left = distance();
      if (
        scroll.bottom.clientHeight > 0 &&
        element.scrollTop < scroll.bottom.top - upwardTolerance &&
        left > BOTTOM_EPS_PX &&
        !scroll.paused
      ) {
        stop();
      } else {
        resumeAtEnd = canResume(left);
      }
      settle();
    };
    const onPointerDown = (event: PointerEvent) => {
      // A touch is held from touchstart to touchend: the browser cancels its pointer once it scrolls.
      if (event.pointerType !== 'touch') hold();
    };
    // The composer growing, a group opening or a result arriving keep the end in view.
    const observer = new ResizeObserver(syncBottom);
    observer.observe(element);
    observer.observe(content.current);
    const controller = new AbortController();
    const { signal } = controller;
    const options = { passive: true, signal };
    element.addEventListener('scroll', onScroll, options);
    element.addEventListener('wheel', onWheel, options);
    element.addEventListener('touchstart', hold, options);
    element.addEventListener('touchmove', onTouchMove, options);
    element.addEventListener('pointerdown', onPointerDown, { signal });
    for (const event of ['touchend', 'touchcancel', 'pointerup'])
      window.addEventListener(event, release, options);
    return () => {
      window.clearTimeout(idle);
      scroll.settle = () => {};
      observer.disconnect();
      controller.abort();
    };
  }, [narrow, syncBottom, upwardTolerance, scroll, follow]);
  const jump = () => {
    const element = scroller.current;
    if (!element) return;
    scroll.bottom = noBottom;
    follow(true);
    if (distanceFromEnd(element) <= BOTTOM_EPS_PX) return;
    scroll.jumping = scroll.scrolling = true;
    element.scrollTo({ top: element.scrollHeight, behavior: 'smooth' });
    scroll.settle();
  };
  const unfollow = useCallback(() => {
    scroll.jumping = false;
    follow(false);
  }, [scroll, follow]);
  const resume = useCallback(() => {
    scroll.jumping = scroll.scrolling = false;
    scroll.bottom = noBottom;
    follow(true);
    scroll.settle();
  }, [scroll, follow]);
  return {
    scroller,
    content,
    following: following && !paused,
    unseen: Math.max(0, end - seenEnd),
    seenEnd,
    jump,
    unfollow,
    resume,
    syncBottom,
  };
}
