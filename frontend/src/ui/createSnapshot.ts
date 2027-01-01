import { useSyncExternalStore } from 'react';
import { subscriptions } from './board/subscriptions';

/** Retain action outcomes across panels and page unmounts. */
export function createSnapshot<T>(initial: T) {
  let value = initial;
  const { subscribe, notify } = subscriptions();
  const read = () => value;
  return {
    get value() {
      return value;
    },
    set(next: T) {
      value = next;
      notify();
    },
    useValue: () => useSyncExternalStore(subscribe, read),
  };
}
