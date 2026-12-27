import { App } from 'antd';
import { useEffect } from 'react';
import { subscribeUiStateSaveFailures } from './uiState';

const NOTICE_KEY = 'ui-state-save-failed';

/**
 * Tells the viewer when `serve` refused to save a shared view setting (tabs, sort, layout); the
 * change is dropped and the page shows the saved value again. Repeated refusals reuse one notice.
 */
export function UiStateSaveNotice() {
  const { notification } = App.useApp();
  useEffect(
    () =>
      subscribeUiStateSaveFailures(() => {
        notification.error({
          key: NOTICE_KEY,
          title: 'A change could not be saved',
          description: 'The server refused it, so the page shows the saved value again.',
          duration: false,
        });
      }),
    [notification],
  );
  return null;
}
