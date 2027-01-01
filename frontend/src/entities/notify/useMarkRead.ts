import { markAlertSeen, markAllAlertsSeen, type UserAlert } from './model';
import { useNotify } from './NotifyProvider';

/** Mark the selected alerts or the current snapshot read and reconcile in the background. */
export function useMarkRead() {
  const { alerts, recordAlertSeen, refreshAlerts } = useNotify();
  return async (signal: AbortSignal, items?: UserAlert[]) => {
    if (items) {
      await Promise.all(
        items.map(async ({ id }) => {
          await markAlertSeen(id, signal);
          recordAlertSeen(id);
        }),
      );
    } else {
      await markAllAlertsSeen(signal);
      recordAlertSeen(alerts.map((a) => a.id));
    }
    void refreshAlerts();
  };
}
