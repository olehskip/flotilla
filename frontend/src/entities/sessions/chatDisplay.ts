import { mcpBadgeInfo, type ToolItem } from './chat';
import type { ChatBlock } from './ChatItems';
import type { ChatVisibility } from './chatVisibility';
import type { Activity } from './model';

const delegateTools = new Set([
  'delegate',
  'delegates',
  'delegate_send',
  'delegate_result',
  'delegate_stop',
]);

type Call = Pick<ToolItem, 'mcp'> & { tool: string | null; input: string | null };

export function showCall(call: Call, visibility: ChatVisibility) {
  if (visibility.delegates === visibility.tools) return visibility.tools;
  const badge = mcpBadgeInfo({ tool: call.tool ?? '', input: call.input ?? '', mcp: call.mcp });
  const delegate = badge
    ? badge.server === 'flotilla' && delegateTools.has(badge.tool)
    : delegateTools.has(call.tool ?? '');
  return delegate ? visibility.delegates : visibility.tools;
}

export function showActivity(activity: Activity, visibility: ChatVisibility) {
  switch (activity.phase) {
    case 'model':
      return visibility.thinking !== 'off';
    case 'subagents':
      return visibility.delegates;
    case 'tool':
    case 'preparing':
      return showCall(activity, visibility);
    case 'background':
      return visibility.tools;
    default:
      return true;
  }
}

/** Split groups at hidden calls so every remaining offset still addresses the transcript. */
export function visibleBlocks(blocks: ChatBlock[], visibility: ChatVisibility, hit: number | null) {
  const { thinking, delegates, tools } = visibility;
  if (thinking !== 'off' && delegates && tools) return blocks;
  const shown: ChatBlock[] = [];
  for (const block of blocks) {
    const first = Number(block.key);
    if ('tools' in block && (!tools || !delegates)) {
      let run: ToolItem[] | undefined;
      block.tools.forEach((tool, i) => {
        const request = tool.user_question || tool.secret_request || tool.questions?.length;
        if (first + i !== hit && !tool.error && !request && !showCall(tool, visibility)) {
          run = undefined;
          return;
        }
        if (!run) {
          run = [];
          shown.push({ key: String(first + i), tools: run });
        }
        run.push(tool);
      });
      continue;
    }
    if ('item' in block && first !== hit) {
      const { item } = block;
      if (item.kind === 'thinking' && thinking === 'off') continue;
      if (
        item.kind === 'alert' &&
        item.alert === 'delegate' &&
        !delegates &&
        item.status !== 'failed' &&
        item.status !== 'timeout' &&
        item.level !== 'error'
      )
        continue;
      if (item.kind === 'turn' && !delegates && item.subagents !== undefined) {
        shown.push({ ...block, item: { ...item, subagents: undefined } });
        continue;
      }
    }
    shown.push(block);
  }
  return shown;
}
