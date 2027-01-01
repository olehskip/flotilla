import { expect, it } from 'vitest';
import {
  SETTINGS_SECTIONS,
  SETTINGS_SECTION_META,
  SETTINGS_ITEMS,
  parseSettingsHash,
  filterSettingsKeys,
} from './settingsSections';
import {
  SESSION_SECTION_META,
  SESSION_SETTINGS_SECTIONS,
  visibleSessionSections,
} from '../sessions/sessionSettingsSections';

const keys = {
  general: [
    'retro_enabled',
    'draft_wait_seconds',
    'new_message_alert',
    'auto_background_minutes',
    'vscode_ssh_host',
    'show_tab_strip',
    'chat_visibility',
  ],
  lifecycle: [
    'compact_context_tokens',
    'auto_continue',
    'auto_reload',
    'auto_hibernate',
    'cold_cache_guard',
    'native_agent_settings',
  ],
  managers: [
    'manager_start_session',
    'manager_edit_peers',
    'manager_control_sessions',
    'manager_forget_sessions',
    'redirect_questions_to_manager',
    'redirect_approvals_to_manager',
    'native_spawn',
    'delegate_agy',
    'delegate_defaults',
  ],
  safety: ['guardrails', 'resource_alerts'],
  tools: ['codebase_memory', 'rtk_filter', 'external_tools'],
};
it('D7 maps each setting to one section and parses hashes case-insensitively', () => {
  const labels = [
    'General',
    'Lifecycle & Cost',
    'Managers & Delegation',
    'Safety & Resources',
    'Tools & Doctor',
    'All',
  ];
  expect(SETTINGS_SECTIONS).toEqual(Object.keys(keys));
  expect(Object.keys(SETTINGS_SECTION_META).sort()).toEqual([...SETTINGS_SECTIONS, 'all'].sort());
  for (const [i, id] of ([...SETTINGS_SECTIONS, 'all'] as const).entries()) {
    expect(SETTINGS_SECTION_META[id]).toEqual({ id, label: labels[i], hash: '#' + id });
    for (const value of ['#' + id, id.toUpperCase(), '#' + id.toUpperCase()])
      expect(parseSettingsHash(value)).toBe(id);
    const sections = id === 'all' ? SETTINGS_SECTIONS : [id];
    expect(filterSettingsKeys('   ', id)).toEqual({
      searching: false,
      sections,
      keys: new Set(sections.flatMap((s) => keys[s])),
    });
  }
  for (const hash of ['', null, undefined, '#nonexistent', '#'])
    expect(parseSettingsHash(hash)).toBe('general');
  expect(SETTINGS_ITEMS).toHaveLength(27);
  for (const item of SETTINGS_ITEMS) {
    expect(keys[item.section]).toContain(item.key);
    expect(item.label).toMatch(/\S/);
    expect(typeof item.keywords).toBe('string');
  }
  expect(new Set(SETTINGS_ITEMS.map((i) => i.key)).size).toBe(27);
});
it('D7 searches labels, keywords and section names across tabs', () => {
  expect(filterSettingsKeys('rtk', 'general').keys.has('rtk_filter')).toBe(true);
  expect(filterSettingsKeys('cold cache', 'tools').sections).toEqual(['lifecycle']);
  expect(filterSettingsKeys('cold cache', 'tools').keys.has('cold_cache_guard')).toBe(true);
  expect(filterSettingsKeys('Safety & Resources', 'general')).toEqual({
    searching: true,
    sections: ['safety'],
    keys: new Set(keys.safety),
  });
  expect(filterSettingsKeys('zzz_none', 'all')).toEqual({
    searching: true,
    sections: [],
    keys: new Set(),
  });
  for (const query of [
    'rtk',
    'cold cache',
    'manager',
    'delegate',
    'doctor',
    'ssh',
    'compact',
    'zzz_none',
    ...SETTINGS_ITEMS.map((i) => i.label),
  ]) {
    const result = filterSettingsKeys(query, 'all');
    expect(result.searching).toBe(true);
    expect(new Set(result.sections)).toEqual(
      new Set(SETTINGS_ITEMS.filter((i) => result.keys.has(i.key)).map((i) => i.section)),
    );
    for (const section of SETTINGS_SECTIONS)
      expect(filterSettingsKeys(query, section)).toEqual(result);
  }
});
it('D9 assigns settings to unique sections according to role and capabilities', () => {
  const labels = [
    'General & Safety',
    'Lifecycle & Cache',
    'Tools & Delegation',
    'Managers & Routing',
    'All',
  ];
  expect(SESSION_SETTINGS_SECTIONS).toEqual(['general', 'lifecycle', 'tools', 'managers']);
  expect(SESSION_SECTION_META).toEqual(
    Object.fromEntries(
      [...SESSION_SETTINGS_SECTIONS, 'all'].map((id, i) => [id, { id, label: labels[i] }]),
    ),
  );
  for (const manager of [true, false]) {
    for (let mask = 0; mask < 8; mask++) {
      const flags = {
        manager,
        nativeSpawn: !!(mask & 1),
        compact: !!(mask & 2),
        nativeAutoCompact: !!(mask & 4),
      };
      expect(visibleSessionSections({ ...flags, sdk: false })).toEqual([
        { id: 'general', label: labels[0], keys: ['message_alert'] },
      ]);
      const sections = visibleSessionSections({ ...flags, sdk: true });
      expect(sections).toEqual([
        { ...SESSION_SECTION_META.general, keys: ['guardrails', 'draft_wait', 'message_alert'] },
        {
          ...SESSION_SECTION_META.lifecycle,
          keys: [
            ...(flags.nativeAutoCompact ? ['native_auto_compact'] : []),
            ...(flags.compact ? ['compact'] : []),
            'continue',
            'reload',
            'hibernate',
            'cold_cache_guard',
          ],
        },
        {
          ...SESSION_SECTION_META.tools,
          keys: [
            ...(flags.nativeSpawn ? ['native_spawn'] : []),
            'delegate',
            'codebase_memory',
            'rtk',
          ],
        },
        {
          ...SESSION_SECTION_META.managers,
          keys: manager
            ? [
                'role',
                'manager_start_session',
                'manager_edit_peers',
                'manager_control_sessions',
                'manager_forget_sessions',
              ]
            : ['role', 'question_redirect', 'approval_redirect'],
        },
      ]);
      const all = sections.flatMap((s) => s.keys);
      expect(new Set(all).size).toBe(all.length);
    }
  }
});
