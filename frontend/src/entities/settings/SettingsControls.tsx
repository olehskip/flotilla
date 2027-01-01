import { Flex, Typography } from 'antd';
import { useEffect, useState, type ReactNode } from 'react';
import { loadSettingsSchema, settingsFields } from './settingsSections';

const { Text } = Typography;

/** Share labels and units while each form owns its input state and commit behavior. */
export function useSettingsFields() {
  const [fields, setFields] = useState(settingsFields);
  useEffect(() => loadSettingsSchema(setFields), []);

  type PauseField = (typeof fields.pauseFields)[number];
  function pauseControls(input: (field: PauseField) => ReactNode, hint?: ReactNode) {
    return (
      <Flex gap={8} wrap align="center">
        {fields.pauseFields.map((field) => (
          <label key={field}>
            {fields.number(field).props['aria-label']} {input(field)}
          </label>
        ))}
        {hint}
      </Flex>
    );
  }
  return { ...fields, pauseControls };
}

export function settingsTabs<T extends { id: string; label: string }>(
  tabs: readonly T[],
  active: string | null,
  select: (id: T['id']) => void,
  badge: (tab: T) => ReactNode,
  session = false,
) {
  const prefix = session ? 'flotilla-session-settings' : 'flotilla-settings';
  const label = session ? 'Session settings sections' : 'Settings sections';
  return (
    <div className={prefix + '-nav'} role="tablist" aria-label={label}>
      {tabs.map((tab) => (
        <button
          key={tab.id}
          type="button"
          role="tab"
          aria-selected={active === tab.id}
          className={prefix + '-tab' + (active === tab.id ? ' ' + prefix + '-tab--active' : '')}
          onClick={() => select(tab.id)}
        >
          <span>{tab.label}</span>
          {badge(tab)}
        </button>
      ))}
    </div>
  );
}

const units = {
  draft_wait_seconds: ['', 'seconds (0 disables waiting)'],
  continue_week_left_pct: [
    'Only when more than',
    '% of the week is left (0 to 99; 0 ignores the week)',
    '% of the weekly limit is left',
  ],
  auto_hibernate_minutes: ['', 'idle minutes', 'Idle minutes (blank uses board default)'],
  new_message_alert_minutes: ['After', 'minutes unread (0 alerts immediately)'],
  cold_cache_min_tokens: ['Min context', 'tokens · idle'],
  cold_cache_idle_seconds: ['', 'seconds'],
} as const;

export function withUnits(field: keyof typeof units, control: ReactNode, session = false) {
  const [before, after, override] = units[field];
  return (
    <>
      {before && <Text>{before}</Text>}
      {control}
      <Text type={session && field === 'auto_hibernate_minutes' ? 'secondary' : undefined}>
        {session && override ? override : after}
      </Text>
    </>
  );
}

export function settingHelp(session: boolean, memoryAvailable?: boolean) {
  const subject = session ? "this worker's" : "managed workers'";
  const manager = session ? 'its' : 'their';
  const override = session ? '' : ' Sessions can override this.';
  const routing = `to ${manager} active managing manager first, falling back or escalating to you if refused or unavailable.${override}`;
  return {
    redirect_questions_to_manager: (
      <>
        Routes {subject} <code>ask_user</code> questions {routing}
      </>
    ),
    redirect_approvals_to_manager: `Routes ${subject} driver permission prompts (including Guardrails Ask prompts) ${routing}`,
    codebase_memory: (
      <>
        Attaches the <code>codebase-memory-mcp</code> MCP server and prompt hint on the next start
        or Reload{session ? '.' : ' across all drivers. Sessions can override this.'}
      </>
    ),
    warning: memoryAvailable === false && (
      <Text type="warning">
        <code>codebase-memory-mcp</code> is not installed on <code>PATH</code>;{' '}
        {session ? 'this session' : 'sessions'} will start without it until installed.
      </Text>
    ),
    rtk_filter: (
      <>
        Filters safe <code>rg</code>, <code>grep</code>, <code>ls</code>, <code>git status</code>,
        and <code>git log</code> commands via <code>rtk</code>
        {session
          ? '. Applies on the next start or Reload.'
          : ", preserving raw output on pipes and failures. Applies on a session's next start or Reload. Sessions can override this."}
      </>
    ),
  };
}
