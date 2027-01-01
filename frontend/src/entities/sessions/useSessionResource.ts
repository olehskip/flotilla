import type { Polling } from '#board-ui';
import { useCallback } from 'react';
export { usePolledResource as useSessionResource } from '../../ui/board/resource';

export function useRefresh({ refresh, settled }: Polling, also?: () => Promise<unknown>) {
  return useCallback(() => {
    refresh();
    return also ? Promise.all([settled(), also()]) : settled();
  }, [refresh, settled, also]);
}
