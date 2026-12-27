import { sessionState } from '../cells';
import { Tag } from 'antd';
import type { Session } from '../model';
const colors: Record<string, string> = {
  busy: 'processing',
  waking: 'processing',
  sleeping: 'cyan',
  waiting: 'warning',
};
export function statusTag(session: Session) {
  const state = sessionState(session);
  const status = session.status === 'unknown' ? 'idle' : session.status;
  const label = session.waking ? 'waking' : state === 'running' ? status : state;
  return (
    <Tag color={colors[label] ?? 'default'} style={{ margin: 0 }}>
      {label}
    </Tag>
  );
}
export function SwitcherAttentionDot({ attention }: { attention: Session['attention'] }) {
  const shown = attention.filter((reason) => reason !== 'stale flotilla');
  if (!shown.length) return null;
  return (
    <span
      className="flotilla-tab-dot flotilla-tab-attention"
      title={shown.join(', ')}
      aria-label="needs attention"
    />
  );
}

export const isolatedTag = (
  <Tag color="purple" style={{ margin: 0 }}>
    isolated
  </Tag>
);
