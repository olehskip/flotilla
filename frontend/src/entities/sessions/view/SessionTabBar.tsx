import { Badge, Button, Segmented, Tabs } from 'antd';
import { type SessionTab } from '../../../app/router';
import { LiveDot } from '../../../ui/LiveDot';
import { QuestionsTabLabel } from '../QuestionsTabLabel';
import { useReviewDrafts } from '../reviewDrafts';
import { type SessionChat } from '../useSessionChat';
import type { SessionLayout } from './SessionLayout';
export const tabTitle = (key: SessionTab) => key[0].toUpperCase() + key.slice(1);
export function useSessionTabs(layout: SessionLayout) {
  const { name, session, shown, onTab, subagents, inPane, wide, sideOpen } = layout;
  const { compact, narrow, sideHidden, chatPollMs, sideId, toggleRightPanel } = layout;
  const tabs: SessionTab[] = ['chat', 'questions', 'overview', 'usage', 'messages', 'memory'];
  if (subagents) tabs.splice(1, 0, 'agents');
  if (!inPane) tabs.push('specs');
  if (!wide || !sideOpen || shown === 'git') tabs.push('git');
  const showNotes = narrow || shown === 'notes' || (wide ? !sideOpen : !sideHidden);
  if (!compact && showNotes) tabs.push('notes');
  const reviewDrafts = useReviewDrafts(inPane ? undefined : session.id);
  const reviewCount = Object.values(reviewDrafts).flat().length;
  /** Show the counts of outstanding questions and review drafts in their tab labels. */
  const tabLabel = (key: SessionTab) => {
    if (key === 'questions') return <QuestionsTabLabel name={name} />;
    if (key === 'specs' && reviewCount > 0)
      return (
        <span>
          Specs <Badge count={reviewCount} size="small" title={`${reviewCount} review drafts`} />
        </span>
      );
    return tabTitle(key);
  };
  const items = tabs.map((key) => ({ key, label: tabLabel(key) }));
  const menuSections = narrow
    ? items.map(({ key, label }) => ({
        key,
        label,
        active: shown === key,
        onClick: () => onTab(key),
      }))
    : undefined;
  const toggle = wide && (
    <Button
      size="small"
      type={sideOpen ? 'default' : 'text'}
      title={sideOpen ? 'Hide right panel' : 'Show right panel'}
      className="flotilla-session-panel-toggle"
      aria-label="Toggle right panel"
      aria-expanded={sideOpen}
      aria-controls={sideId}
      onClick={toggleRightPanel}
    >
      {sideOpen ? 'Hide panel' : 'Panel'}
    </Button>
  );
  const tabBar = (chat: SessionChat['chat']) => {
    if (narrow) return false;
    const dot = shown === 'chat' && (
      <LiveDot resource={chat} intervalMs={chatPollMs} what={`Conversation of ${name}`} />
    );
    if (compact) {
      const options = items.map(({ key, label }) => ({ value: key, label }));
      const props = { value: shown, options, onChange: onTab };
      return (
        <div className="flotilla-pane-tabs">
          <div className="flotilla-scroll-x">
            <Segmented<SessionTab> size="small" aria-label={`Tabs of ${name}`} {...props} />
          </div>
          {dot}
        </div>
      );
    }
    const extra = shown === 'chat' && (
      <div className="flotilla-session-actions">
        {dot}
        {toggle}
      </div>
    );
    return (
      <Tabs
        size="small"
        activeKey={shown}
        tabBarStyle={{ marginBottom: 0 }}
        onChange={(key) => onTab(key as SessionTab)}
        items={items}
        tabBarExtraContent={extra}
      />
    );
  };
  return { menuSections, tabBar };
}
