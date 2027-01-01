/**
 * Pure unread-seen tracking helpers for ChatTab (no React, antd or kit imports).
 */

export const SEEN_DEBOUNCE_MS = 500;

const TURN_BOUNDARY_KINDS = new Set(['user', 'message', 'alert', 'notice']);

export type ChatSeenItem = {
  kind: string;
  ts?: string | null;
  text?: string;
  open?: boolean;
};

export type ShouldReportSeenParams = {
  active: boolean;
  documentVisible: boolean;
  away: boolean;
  following: boolean;
  chatLoaded: boolean;
  effectiveEnabled: boolean;
  hasOpenAlert: boolean;
  openAlertKey?: string | null;
  newestAssistantTs: string | null;
  serverSeenTs?: string | null;
  enabledSinceTs?: string | null;
  conversationSinceTs?: string | null;
  lastReportedTs?: string | null;
  lastAlertReportKey?: string | null;
  snapshotKey?: string | null;
  lastRejectedKey?: string | null;
};

function parseEpoch(ts: string | null | undefined): number | null {
  if (typeof ts !== 'string' || !ts) return null;
  const ms = Date.parse(ts);
  return Number.isNaN(ms) ? null : ms;
}

function isNonEmptyAssistant(
  item: ChatSeenItem,
): item is ChatSeenItem & { kind: 'assistant'; ts: string; text: string } {
  return (
    item.kind === 'assistant' &&
    typeof item.text === 'string' &&
    item.text.trim() !== '' &&
    parseEpoch(item.ts) !== null
  );
}

/**
 * Extract completed turns from chat items (matching backend `completed_turn_replies`: ignoring
 * `compaction` as a boundary, collapsing preceding segments on closed `kind === 'turn'` records,
 * and excluding the trailing open turn when `turnOpen` is true) and return the `ts` of the newest
 * completed turn's final non-empty assistant item, or `null`.
 */
export function latestCompletedAssistantTs(
  items: readonly ChatSeenItem[],
  turnOpen: boolean,
): string | null {
  const completed: string[] = [];
  let subsegments: (string | null)[] = [null];
  let trailingOpen = false;
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i];
    if (item.kind === 'turn') {
      const isTrailingTail = i === items.length - 1;
      if (item.open || (isTrailingTail && turnOpen)) {
        trailingOpen = true;
      } else {
        let last: string | null = null;
        for (let j = subsegments.length - 1; j >= 0; j -= 1) {
          if (subsegments[j] !== null) {
            last = subsegments[j];
            break;
          }
        }
        if (last !== null) completed.push(last);
        subsegments = [null];
        trailingOpen = false;
      }
    } else if (TURN_BOUNDARY_KINDS.has(item.kind)) {
      subsegments.push(null);
      trailingOpen = false;
    } else if (isNonEmptyAssistant(item)) {
      subsegments[subsegments.length - 1] = item.ts;
    }
  }
  if (!trailingOpen) {
    const trailing = turnOpen ? subsegments.slice(0, -1) : subsegments;
    for (const ts of trailing) {
      if (ts !== null) completed.push(ts);
    }
  }
  return completed.length ? completed[completed.length - 1] : null;
}

/**
 * Decide whether ChatTab should schedule `POST /api/sessions/{name}/seen` and with which `ts`.
 * Returns `{ ts: string | null }` when a report should be scheduled, or `null` otherwise.
 */
export function shouldReportSeen(params: ShouldReportSeenParams): { ts: string | null } | null {
  const {
    active,
    documentVisible,
    away,
    following,
    chatLoaded,
    effectiveEnabled,
    hasOpenAlert,
    openAlertKey,
    newestAssistantTs,
    serverSeenTs,
    enabledSinceTs,
    conversationSinceTs,
    lastReportedTs,
    lastAlertReportKey,
    snapshotKey,
    lastRejectedKey,
  } = params;
  if (!active || !documentVisible || away || !following || !chatLoaded) return null;
  if (!effectiveEnabled && !hasOpenAlert) return null;
  if (snapshotKey && lastRejectedKey === snapshotKey) return null;

  const validTs = parseEpoch(newestAssistantTs) !== null ? newestAssistantTs : null;
  if (hasOpenAlert) {
    const alertKey = openAlertKey ?? '';
    const compositeKey = `${alertKey}|${validTs ?? ''}`;
    if (
      lastAlertReportKey !== null &&
      lastAlertReportKey !== undefined &&
      lastAlertReportKey === compositeKey
    ) {
      return null;
    }
    return { ts: validTs };
  }

  const newestMs = parseEpoch(validTs);
  if (newestMs === null || validTs === null) return null;
  for (const ref of [serverSeenTs, enabledSinceTs, conversationSinceTs, lastReportedTs]) {
    const refMs = parseEpoch(ref);
    if (refMs !== null && newestMs <= refMs) return null;
  }
  return { ts: validTs };
}
