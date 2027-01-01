import { MANAGER_POLICIES } from '../settings/model';
import type { SettingsSubsection } from '../settings/settingsSections';
import {
  SETTING_FIELDS,
  type SessionSettingKey,
  type SessionSettingsDraft,
} from './sessionSettings';

export const SESSION_SETTINGS_SECTIONS = ['general', 'lifecycle', 'tools', 'managers'] as const;
export type SessionSettingsSubsection = (typeof SESSION_SETTINGS_SECTIONS)[number];
export type SessionSettingsSection = SessionSettingsSubsection | 'all';

export const SESSION_SECTION_META: Record<
  SessionSettingsSection,
  { id: SessionSettingsSection; label: string }
> = {
  general: { id: 'general', label: 'General & Safety' },
  lifecycle: { id: 'lifecycle', label: 'Lifecycle & Cache' },
  tools: { id: 'tools', label: 'Tools & Delegation' },
  managers: { id: 'managers', label: 'Managers & Routing' },
  all: { id: 'all', label: 'All' },
};

export type SessionSectionFlags = {
  sdk: boolean;
  manager: boolean;
  nativeSpawn: boolean;
  compact: boolean;
  nativeAutoCompact: boolean;
};

/** Keep session display order and gates independent of the order of the schema response. */
export function visibleSessionSections(
  flags: SessionSectionFlags,
  sectionFor?: (field: keyof SessionSettingsDraft) => SettingsSubsection | undefined,
): { id: SessionSettingsSubsection; label: string; keys: SessionSettingKey[] }[] {
  const groups: Record<SessionSettingsSubsection, SessionSettingKey[]> = {
    general: [],
    lifecycle: [],
    tools: [],
    managers: [],
  };
  // Delegation, role and manager policies use the session grouping even with board metadata.
  const layout: [SessionSettingKey, SessionSettingsSubsection, boolean, boolean?][] = [
    ['guardrails', 'general', flags.sdk],
    ['draft_wait', 'general', flags.sdk],
    ['message_alert', 'general', true],
    ['native_auto_compact', 'lifecycle', flags.sdk && flags.nativeAutoCompact],
    ['compact', 'lifecycle', flags.sdk && flags.compact],
    ['continue', 'lifecycle', flags.sdk],
    ['reload', 'lifecycle', flags.sdk],
    ['hibernate', 'lifecycle', flags.sdk],
    ['cold_cache_guard', 'lifecycle', flags.sdk],
    ['native_spawn', 'tools', flags.sdk && flags.nativeSpawn, true],
    ['delegate', 'tools', flags.sdk, true],
    ['codebase_memory', 'tools', flags.sdk],
    ['rtk', 'tools', flags.sdk],
    ['role', 'managers', flags.sdk, true],
    ['question_redirect', 'managers', flags.sdk && !flags.manager],
    ['approval_redirect', 'managers', flags.sdk && !flags.manager],
  ];
  for (const [key, fallback, visible, fixed] of layout) {
    if (!visible) continue;
    const section = fixed ? fallback : (sectionFor?.(SETTING_FIELDS[key][0]) ?? fallback);
    groups[section === 'safety' ? 'general' : section].push(key);
  }
  if (flags.sdk && flags.manager)
    groups.managers.push(...MANAGER_POLICIES.map(({ field }) => field));
  return SESSION_SETTINGS_SECTIONS.filter((id) => groups[id].length).map((id) => ({
    id,
    label: SESSION_SECTION_META[id].label,
    keys: groups[id],
  }));
}
