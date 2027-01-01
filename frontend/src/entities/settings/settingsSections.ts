import { getJSON } from '../../api/http';
import * as model from './model';

export const SETTINGS_SECTIONS = ['general', 'lifecycle', 'managers', 'safety', 'tools'] as const;
export type SettingsSubsection = (typeof SETTINGS_SECTIONS)[number];
export type SettingsSection = SettingsSubsection | 'all';

function section(id: SettingsSection, label: string) {
  return { id, label, hash: '#' + id };
}
export const SETTINGS_SECTION_META: Record<
  SettingsSection,
  { id: SettingsSection; label: string; hash: string }
> = {
  general: section('general', 'General'),
  lifecycle: section('lifecycle', 'Lifecycle & Cost'),
  managers: section('managers', 'Managers & Delegation'),
  safety: section('safety', 'Safety & Resources'),
  tools: section('tools', 'Tools & Doctor'),
  all: section('all', 'All'),
};

export type SettingsItemMeta = {
  key: string;
  section: SettingsSubsection;
  label: string;
  keywords: string;
};

type SearchItem = [label: string, keywords: string];
const managerKeywords = {
  manager_start_session: 'manager policy ask approve launch',
  manager_edit_peers: 'manager policy graph speaks with pair',
  manager_control_sessions: 'manager policy stop reload hibernate interrupt rename',
  manager_forget_sessions: 'manager policy forget remove delete stopped session',
};
const searchItems: Record<SettingsSubsection, Record<string, SearchItem>> = {
  general: {
    retro_enabled: ['Daily retro', 'schedule time hours audit synthesis driver model telegram'],
    draft_wait_seconds: ['Draft wait', 'seconds typing hold delivery messages alerts'],
    new_message_alert: [
      'Alert on new messages',
      'unread reply notification delay minutes telegram alert',
    ],
    auto_background_minutes: [
      'Move a running tool to the background after',
      'bash agent foreground timeout background minutes',
    ],
    vscode_ssh_host: ['VS Code SSH host', 'remote ssh alias deep link editor device'],
    show_tab_strip: ['Session tab bar', 'tabs strip navigation bar device'],
    chat_visibility: ['Chat visibility', 'thinking delegates tools hide show activity'],
  },
  lifecycle: {
    compact_context_tokens: ['Automatic compact', 'context tokens limit safe compact idle'],
    auto_continue: [
      'Automatic continue after a usage limit',
      'rate limit weekly five hour pause threshold resume usage',
    ],
    auto_reload: [
      'Automatic reload of stale sessions',
      'stale runner code launch settings idle reload',
    ],
    auto_hibernate: ['Automatic hibernate idle sessions', 'sleep idle minutes wake hibernate'],
    cold_cache_guard: [
      'Cold-Cache Guard',
      'prompt cache warmth hold wakeups min context tokens idle seconds',
    ],
    native_agent_settings: [
      'Native agent settings',
      'chat retention days built-in auto-compaction claude antigravity codex driver',
    ],
  },
  managers: {
    ...Object.fromEntries(
      model.MANAGER_POLICIES.map(({ field, label }) => [
        field,
        [label, managerKeywords[field]] as SearchItem,
      ]),
    ),
    redirect_questions_to_manager: [
      'Redirect worker questions to manager',
      'ask_user route escalate worker manager question',
    ],
    redirect_approvals_to_manager: [
      'Redirect worker approvals to manager',
      'permission prompts guardrails ask route escalate worker manager approval',
    ],
    native_spawn: ['Native subagent spawning', 'subagents allow ask off claude antigravity spawn'],
    delegate_agy: [
      'Delegating subagents',
      'delegate tool claude antigravity codex opencode subagents',
    ],
    delegate_defaults: [
      'Delegate',
      'delegate models default codebase memory claude antigravity codex opencode',
    ],
  },
  safety: {
    guardrails: [
      'Guardrails',
      'cross-worktree writes kill sibling processes destructive shell observe ask off',
    ],
    resource_alerts: [
      'Resource alerts',
      'memory swap cpu load rss pressure auto stop oom kill thresholds',
    ],
  },
  tools: {
    codebase_memory: ['Codebase memory MCP', 'codebase-memory-mcp graph index mcp server'],
    rtk_filter: ['RTK command filter', 'rtk rg grep ls git status log filter'],
    external_tools: [
      'External tools & dependencies',
      'doctor startup warnings binaries path git claude codex agy opencode docker version install hint',
    ],
  },
};

export const SETTINGS_ITEMS: readonly SettingsItemMeta[] = SETTINGS_SECTIONS.flatMap((section) =>
  Object.entries(searchItems[section]).map(([key, [label, keywords]]) => ({
    key,
    label,
    keywords,
    section,
  })),
);

/** Map a URL hash fragment to a valid SettingsSection, defaulting to `general`. */
export function parseSettingsHash(hash: string | null | undefined): SettingsSection {
  if (!hash) return 'general';
  const cleaned = hash.trim().replace(/^#/, '').toLowerCase();
  return Object.hasOwn(SETTINGS_SECTION_META, cleaned) ? (cleaned as SettingsSection) : 'general';
}

/** Search all sections when a query is present, in navigation order. */
export function filterSettingsKeys(
  query: string,
  activeSection: SettingsSection,
  items = SETTINGS_ITEMS,
): { sections: SettingsSubsection[]; keys: Set<string>; searching: boolean } {
  const words = query.toLowerCase().match(/\S+/g) ?? [];
  const searching = words.length > 0;
  const matched = items.filter(({ label, key, keywords, section }) => {
    if (!searching) return activeSection === 'all' || section === activeSection;
    const haystack =
      `${label} ${key} ${keywords} ${SETTINGS_SECTION_META[section].label}`.toLowerCase();
    return words.every((word) => haystack.includes(word));
  });
  const keys = new Set(matched.map((item) => item.key));
  const sections = SETTINGS_SECTIONS.filter((id) => matched.some((item) => item.section === id));
  return { sections, keys, searching };
}

type Metadata = {
  key: string;
  section: SettingsSubsection;
  default: unknown;
  validation: { minimum?: number; maximum?: number; enum?: unknown[] };
};
type Schema = Map<string, Metadata>;

/** Load optional metadata without delaying controls or overwriting edited values. */
export function loadSettingsSchema(apply: (fields: ReturnType<typeof settingsFields>) => void) {
  const controller = new AbortController();
  async function load() {
    const { settings } = await getJSON<{ settings: Metadata[] }>(
      '/api/settings/schema',
      controller.signal,
    );
    if (!controller.signal.aborted && Array.isArray(settings)) {
      const entries = settings.filter((item) => typeof item?.key === 'string');
      apply(settingsFields(new Map(entries.map((item) => [item.key, item]))));
    }
  }
  void load().catch(() => {
    /* Older servers and offline clients use the local descriptors. */
  });
  return () => controller.abort();
}

const numbers = {
  draft_wait_seconds: ['Draft wait seconds', 0, 86400, 60],
  compact_context_tokens: ['Automatic compact context tokens', 0, Number.MAX_SAFE_INTEGER, 0],
  continue_week_left_pct: ['Automatic continue weekly percent left', 0, 99, 0, 80],
  pause_five_hour_pct: ['Pause at five-hour usage (%)', 0, 100, 0, 80],
  pause_weekly_pct: ['Pause at weekly usage (%)', 0, 100, 0, 80],
  auto_hibernate_minutes: ['Minutes before automatic hibernate', 1, 10080, 240],
  new_message_alert_minutes: ['New message alert delay minutes', 0, 1440, 5, 90],
  cold_cache_min_tokens: [
    'Cold-Cache Guard minimum context tokens',
    0,
    Number.MAX_SAFE_INTEGER,
    50000,
    120,
  ],
  cold_cache_idle_seconds: ['Cold-Cache Guard idle seconds', 1, 86400, 300, 100],
} as const;

const labels = Object.fromEntries(SETTINGS_ITEMS.map(({ key, label }) => [key, label]));
const guardrails = { off: 'Off', observe: 'Observe', ask: 'Ask' };
const groups: Record<string, string> = {
  resource_alerts: 'resource_mode',
  delegate_defaults: 'delegate_models',
};

/** Resolve presentation and validation together for board values and session overrides. */
export function settingsFields(schema: Schema = new Map()) {
  function number(field: keyof typeof numbers) {
    const [label, low, high, initial, width] = numbers[field];
    const meta = schema.get(field);
    const { minimum = low, maximum = high } = meta?.validation ?? {};
    const [min, max] =
      Number.isSafeInteger(minimum) && Number.isSafeInteger(maximum) && minimum <= maximum
        ? [minimum, maximum]
        : [low, high];
    const valid = (value: unknown): value is number =>
      typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max;
    return {
      props: { 'aria-label': label, min, max, precision: 0, style: width ? { width } : undefined },
      valid,
      fallback: valid(meta?.default) ? meta.default : initial,
    };
  }
  function policy<
    K extends model.ManagerPolicy | 'guardrails' | 'native_spawn' | 'auto_background_minutes',
  >(field: K) {
    const meta = schema.get(field);
    const values = meta?.validation?.enum;
    if (field === 'auto_background_minutes') {
      const minutes =
        Array.isArray(values) && values.length && values.every(Number.isSafeInteger)
          ? (values as number[])
          : model.AUTO_BACKGROUND_MINUTES;
      return {
        options: minutes.map((value) => ({ value, label: value === 0 ? 'Off' : `${value} min` })),
        fallback: minutes.find((value) => value === meta?.default) as model.Settings[K] | undefined,
      };
    }
    const options =
      field === 'native_spawn'
        ? model.NATIVE_SPAWN_OPTIONS
        : field === 'guardrails'
          ? model.GUARDRAIL_MODES.map((value) => ({ value, label: guardrails[value] }))
          : model.MANAGER_MODE_OPTIONS;
    const choices = Array.isArray(values)
      ? values.flatMap((value) => options.filter((option) => option.value === value))
      : [];
    const fallback =
      options.find((option) => option.value === meta?.default)?.value ??
      (field === 'guardrails' ? undefined : options[0].value);
    return {
      options: choices.length ? choices : options,
      fallback: fallback as model.Settings[K] | undefined,
    };
  }
  function checked(field: keyof model.Settings) {
    const value = schema.get(field)?.default;
    return typeof value === 'boolean'
      ? value
      : field === 'delegate_agy' || field === 'codebase_memory';
  }
  function sectionFor(key: string) {
    const section = schema.get(groups[key] ?? key)?.section;
    return section && SETTINGS_SECTIONS.includes(section) ? section : undefined;
  }
  const items = SETTINGS_ITEMS.map((item) => ({
    ...item,
    section: sectionFor(item.key) ?? item.section,
  }));
  return {
    items,
    sectionFor,
    labels,
    number,
    policy,
    checked,
    guardrails,
    pauseFields: ['pause_five_hour_pct', 'pause_weekly_pct'] as const,
  };
}
