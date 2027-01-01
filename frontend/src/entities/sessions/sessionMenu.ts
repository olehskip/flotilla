import { useSyncExternalStore } from 'react';
import { subscriptions } from '../../ui/board/subscriptions';

type MenuAction = {
  key: string;
  blocker?: string | null;
  loading: boolean;
  onClick: () => void;
};

const changes = subscriptions();
let visible: { name: string; actions: MenuAction[] } | undefined;

/** Share the visible header's exact menu callbacks and availability with the palette. */
export function publishSessionMenu(name: string, actions: MenuAction[]) {
  visible = { name, actions };
  changes.notify();
  return () => {
    if (visible?.actions !== actions) return;
    visible = undefined;
    changes.notify();
  };
}

export function useSessionMenu(name: string | null) {
  const snapshot = () => (visible?.name === name ? visible.actions : undefined);
  const actions = useSyncExternalStore(changes.subscribe, snapshot, snapshot);
  return (key: string) =>
    actions?.find((action) => action.key === key && !action.blocker && !action.loading)?.onClick;
}
