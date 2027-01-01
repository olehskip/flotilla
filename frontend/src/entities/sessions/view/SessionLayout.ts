import * as React from 'react';
import { useMemo, type ReactNode } from 'react';
import { type SessionTab } from '../../../app/router';
import { useMediaQuery } from '../../../ui/useMediaQuery';
import { useStableCallback } from '../../../ui/useStableCallback';
import * as prefs from '../doingPrefs';
import { canShowAgents } from '../capabilities';
import type { Session, SessionRow } from '../model';
import type { SessionView } from '../SessionView';
import * as side from '../sidePanelPrefs';
export function useSessionLayout(
  props: React.ComponentProps<typeof SessionView> & {
    session: Session;
    allRows: SessionRow[];
    specsPath: string;
    inPane: boolean;
    narrow: boolean;
    phonePage: boolean;
    level: number;
    switcherBar: ReactNode;
    onCreatedChild: (childName: string) => void;
    onRenamed: (newName: string) => void;
  },
) {
  const { tab, session, name, compact, inPane, narrow, collapse } = props;
  const wide = useMediaQuery('(min-width: 1280px)') && !compact;
  const { open: sideOpen, tab: sideTab } = side.useSidePanelPrefs();
  const subagents = canShowAgents(session);
  const shown: SessionTab =
    (compact && tab === 'notes') || (inPane && tab === 'specs') || (tab === 'agents' && !subagents)
      ? 'chat'
      : tab;
  const collapsed = collapse?.collapsed ?? false;
  const { hidden: doingHidden, sideHidden } = prefs.useDoingPrefs();
  const sideId = React.useId();
  const toggleRightPanel = useStableCallback(() => side.setSidePanelOpen(!sideOpen));
  const row = useMemo(() => ({ ...session, name }), [session, name]);
  const phoneDoingHidden = doingHidden || sideHidden;
  const desktop = !narrow && !compact;
  const sessionNames = props.allRows.map((item) => item.name).sort();
  const panel = { sideOpen, sideTab, doingHidden, sideHidden, sideId, toggleRightPanel };
  const display = { wide, desktop, shown, collapsed, phoneDoingHidden };
  return { ...props, ...panel, ...display, row, sessionNames, subagents };
}
export type SessionLayout = ReturnType<typeof useSessionLayout>;
