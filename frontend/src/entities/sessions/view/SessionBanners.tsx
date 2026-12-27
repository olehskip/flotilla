import * as BoardUI from '#board-ui';
import * as Ant from 'antd';
import { Button, Flex } from 'antd';
import { useState } from 'react';
import { OverdueMessages } from '../../messages/OverdueMessages';
import { useBoard } from '../board';
import * as Cells from '../cells';
import * as api from '../model';
export function useSessionBanners(session: api.SessionRow, active: boolean) {
  const { name } = session;
  const { refresh } = useBoard();
  const [openedError, setOpenedError] = useState<string | null>(null);
  const { error, continue_plan: plan } = session;
  const expanded = openedError === error?.ts;
  const [dismissedError, setDismissedError] = useState<string | null>(null);
  const act = BoardUI.useAction();
  const dismissKey = `dismiss-handoff:${name}`;
  const dismissWarning = () =>
    void act.run(dismissKey, (signal) => api.dismissHandoffWarning(name, signal), {
      name: 'Dismiss the handoff warning of',
      target: name,
      success: null,
      refresh,
    });
  const dismiss = { loading: act.pending(dismissKey), onClick: dismissWarning };
  const toggle = () => setOpenedError(expanded ? null : (error?.ts ?? null));
  return (
    <>
      {api.showsHandoffWarning(session) && (
        <Ant.Alert
          type="warning"
          showIcon
          title={api.MISSING_COMPACT_HANDOFF}
          description={session.compact_reason ? `Reason: ${session.compact_reason}` : undefined}
          action={
            <Button size="small" aria-label="Dismiss handoff warning" {...dismiss}>
              Dismiss
            </Button>
          }
        />
      )}
      {error && error.ts !== dismissedError && (
        <Ant.Alert
          type="error"
          showIcon
          title={
            <Button size="small" type="text" aria-expanded={expanded} onClick={toggle}>
              Turn error
            </Button>
          }
          closable={{
            'aria-label': 'Dismiss turn error',
            onClose: () => setDismissedError(error.ts),
          }}
          description={
            expanded && (
              // The button goes under the text, not beside it: beside it, a narrow screen or pane
              // squeezed the text to a few words per line.
              <Flex vertical gap={4} align="flex-start">
                <Flex gap={8} align="baseline" wrap>
                  <span className="pk-text-secondary">{BoardUI.formatTimestamp(error.ts)}</span>
                  <span className="pk-break">{error.text}</span>
                </Flex>
                <Cells.ContinuePlanLine plan={plan ?? null} />
                {plan?.state === 'off' && (
                  <Cells.AllowAutoContinueButton name={name} refresh={refresh} errorTs={error.ts} />
                )}
              </Flex>
            )
          }
        />
      )}
      <OverdueMessages session={name} active={active} />
    </>
  );
}
