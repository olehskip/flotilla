import { Button, Spin, Drawer, Segmented } from 'antd';
import * as React from 'react';
import { Suspense, useMemo, useState, type ReactNode } from 'react';
import { ErrorBoundary } from '../../../ui/ErrorBoundary';
import { useStableCallback } from '../../../ui/useStableCallback';
import { NotesPanel, type NoteEdits } from '../../notes/NotesPanel';
import { useBoard } from '../board';
import { DoingPanel } from '../DoingPanel';
import * as prefs from '../doingPrefs';
import { can } from '../model';
import * as side from '../sidePanelPrefs';
import { PhoneCollapse } from './PhoneCollapse';
import type { SessionLayout } from './SessionLayout';
export function lazyTab<K extends string, P extends object>(
  key: K,
  load: () => Promise<Record<K, (props: P) => ReactNode>>,
) {
  return React.lazy(async () => ({ default: (await load())[key] }));
}
export const GitTab = lazyTab('GitTab', () => import('../GitTab'));
// The side panels skip the view's renders for the chat and queue polls while their props stay.
const MemoDoingPanel = React.memo(DoingPanel);
const MemoNotesPanel = React.memo(NotesPanel);
export function useSessionPanels(layout: SessionLayout) {
  const { name, session, active, compact, onTab, tab, onAgent, subagents } = layout;
  const { doingHidden, sideHidden, narrow, wide, phoneDoingHidden, level } = layout;
  const { sideOpen, sideId, sideTab } = layout;
  const { refresh } = useBoard();
  const [ownAgent, setOwnAgent] = useState<string | null>(null);
  const agent = onAgent ? (layout.agent ?? null) : ownAgent;
  const [doingOpen, setDoingOpen] = useState(false);
  const draft = useState('');
  const edits = useState<NoteEdits>({});
  const [notesOpen, setNotesOpen] = useState(false);
  const [previousDoingHidden, setPreviousDoingHidden] = useState(doingHidden);
  if (previousDoingHidden !== doingHidden) {
    setPreviousDoingHidden(doingHidden);
    if (doingHidden) setDoingOpen(false);
  }
  /** Show one subagent's chat on the Agents tab, or the list with null. */
  const openAgent = useStableCallback((id: string | null) => {
    setDoingOpen(false);
    if (onAgent) onAgent(id);
    else {
      setOwnAgent(id);
      if (tab !== 'agents') onTab('agents');
    }
  });
  const openDoing = useStableCallback(() => setDoingOpen(true));
  const agentLink = subagents ? openAgent : undefined;
  const owner = useMemo(() => ({ session: name }), [name]);
  const toggleSide = () => prefs.setDoingSideHidden(!sideHidden);
  const notesProps = { owner, notes: session.notes, refresh, draft, edits };
  const notesPanel = (strip?: React.ComponentProps<typeof NotesPanel>['strip']) => (
    <ErrorBoundary what="Notes">
      <MemoNotesPanel {...notesProps} strip={strip} />
    </ErrorBoundary>
  );
  const notes = notesPanel();
  const doingProps = { name, canBackground: can(session, 'background_tool') };
  type DoingProps = Omit<React.ComponentProps<typeof DoingPanel>, keyof typeof doingProps>;
  const doing = (props: DoingProps) => (
    <ErrorBoundary what="Doing">
      <MemoDoingPanel {...doingProps} {...props} />
    </ErrorBoundary>
  );
  const openNotes = () => (compact ? setNotesOpen(true) : onTab('notes'));
  const setNotesStrip = (notes: boolean) => compact?.onStrips({ ...compact.strips, notes });
  const strips = compact && !narrow && compact.strips.notes && (
    <div className="flotilla-strip" hidden={sideHidden}>
      {notesPanel({ open: true, onOpen: setNotesStrip })}
    </div>
  );
  // Made outside the chat's render, so its polls skip them.
  const drawer = (
    title: string,
    [open, setOpen]: [boolean, (value: boolean) => void],
    content: ReactNode,
  ) => (
    <Drawer
      title={title}
      placement={narrow ? 'bottom' : 'right'}
      size={narrow ? '70%' : 'default'}
      open={open}
      onClose={() => setOpen(false)}
      styles={{ body: { overscrollBehavior: 'contain' } }}
      destroyOnHidden
    >
      {content}
    </Drawer>
  );
  const doingDrawer = drawer(
    `What ${name} is doing`,
    [doingOpen, setDoingOpen],
    doing({ enabled: doingOpen && active, sheet: true, onAgent: agentLink }),
  );
  const notesDrawer = compact && drawer(`Notes of ${name}`, [notesOpen, setNotesOpen], notes);
  const compactDoing = { enabled: active, compact: true, onAgent: agentLink };
  const phoneDoing = { enabled: active && !doingOpen && level !== 2, onSheet: openDoing };
  const doingBar = !compact && !wide && (!narrow || !phoneDoingHidden) && (
    <PhoneCollapse collapsed={level === 2}>
      {!narrow && sideHidden && (
        <div>
          <Button size="small" title="Show Doing and Notes on this device" onClick={toggleSide}>
            Doing &amp; notes (hidden)
          </Button>
        </div>
      )}
      {narrow ? doing(phoneDoing) : !sideHidden && doing(compactDoing)}
    </PhoneCollapse>
  );
  const sidePanel = wide && sideOpen && (
    <div id={sideId} className="flotilla-side">
      <div className="flotilla-side-head">
        <Segmented<side.SidePanelTab>
          block
          size="small"
          aria-label="Right panel tab"
          value={sideTab}
          options={[
            { value: 'doing', label: 'Doing' },
            { value: 'git', label: 'Git' },
            { value: 'notes', label: 'Notes' },
          ]}
          onChange={side.setSidePanelTab}
        />
      </div>
      {sideTab === 'doing' && doing({ enabled: active, onAgent: agentLink })}
      {sideTab === 'git' && (
        <ErrorBoundary what="Git">
          <Suspense fallback={<Spin />}>
            <GitTab key={name} name={name} active={active} narrow />
          </Suspense>
        </ErrorBoundary>
      )}
      {sideTab === 'notes' && notes}
    </div>
  );
  const actions = { openDoing, openNotes, toggleSide, setNotesStrip };
  const content = { notes, doingDrawer, notesDrawer, doingBar, sidePanel, strips };
  return { ...actions, ...content, agent, openAgent };
}
