import { Tag } from 'antd';
import { useEffect, useRef } from 'react';
import type { MentionCandidate } from './mentions';

function candidateTag(
  candidate: MentionCandidate,
  currentParent?: string | null,
): { label: string; color: string } {
  if (candidate.kind === 'subagent') {
    return { label: 'subagent', color: candidate.active ? 'processing' : 'default' };
  }
  if (candidate.kind === 'child') {
    if (currentParent && candidate.token === currentParent) {
      return { label: 'parent', color: candidate.active ? 'blue' : 'default' };
    }
    return { label: 'agent', color: candidate.active ? 'purple' : 'default' };
  }
  const color = !candidate.active
    ? 'default'
    : candidate.status === 'busy'
      ? 'processing'
      : candidate.status === 'waiting'
        ? 'warning'
        : candidate.status === 'idle'
          ? 'success'
          : 'default';
  return { label: candidate.status, color };
}

/**
 * Floating `@mentions` autocomplete listbox anchored above the Chat composer. Keeps desktop
 * clicks from blurring the textarea without preventing touch scrolling on mobile.
 */
export function MentionMenu({
  candidates,
  activeIndex,
  currentParent,
  onSelect,
  onHover,
  onPointerInsideChange,
}: {
  candidates: readonly MentionCandidate[];
  activeIndex: number;
  currentParent?: string | null;
  onSelect: (candidate: MentionCandidate) => void;
  onHover: (index: number) => void;
  onPointerInsideChange?: (inside: boolean) => void;
}) {
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const activeEl = listRef.current?.children[activeIndex];
    if (activeEl instanceof HTMLElement && typeof activeEl.scrollIntoView === 'function') {
      activeEl.scrollIntoView({ block: 'nearest' });
    }
  }, [activeIndex, candidates]);

  if (!candidates.length) return null;

  return (
    <div
      ref={listRef}
      role="listbox"
      aria-label="Mention a session or subagent"
      className="flotilla-mention-menu"
      onMouseDown={(event) => event.preventDefault()}
      onPointerDown={() => onPointerInsideChange?.(true)}
      onPointerUp={() => onPointerInsideChange?.(false)}
      onPointerCancel={() => onPointerInsideChange?.(false)}
      onTouchStart={() => onPointerInsideChange?.(true)}
      onTouchEnd={() => onPointerInsideChange?.(false)}
      onTouchCancel={() => onPointerInsideChange?.(false)}
    >
      {candidates.map((candidate, index) => {
        const active = index === activeIndex;
        const tag = candidateTag(candidate, currentParent);
        return (
          <div
            key={candidate.token}
            role="option"
            aria-selected={active}
            className={
              active
                ? 'flotilla-mention-option flotilla-mention-option-active'
                : 'flotilla-mention-option'
            }
            onMouseEnter={() => onHover(index)}
            onClick={() => onSelect(candidate)}
          >
            <div className="flotilla-mention-option-head">
              <Tag color={tag.color} style={{ flexShrink: 0, margin: 0 }}>
                {tag.label}
              </Tag>
              <span className="flotilla-mention-option-label pk-truncate" title={candidate.label}>
                {candidate.label}
              </span>
              {candidate.label !== candidate.token && (
                <span className="pk-text-secondary pk-mono pk-truncate">@{candidate.token}</span>
              )}
            </div>
            {candidate.detail && (
              <div
                className="flotilla-mention-option-detail pk-text-secondary pk-truncate"
                title={candidate.detail}
              >
                {candidate.detail}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
