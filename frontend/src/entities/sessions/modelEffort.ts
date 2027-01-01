import type { DriverModels } from './model';

export const phoneModelAlign = { overflow: { adjustX: true, adjustY: true, shiftX: 8 } };

export type EffortSplitModel = {
  value: string;
  label: string;
  efforts: string[];
  variantIds: Record<string, string>;
};

export type ModelEffortSplit = {
  hasEffortVariants: boolean;
  models: EffortSplitModel[];
  currentBase: string;
  currentEffort: string | null;
  currentEfforts: string[];
};

const EFFORT_SUFFIX = /^(.+)-(low|medium|high|max|xhigh)$/i;
const EFFORT_FALLBACK_ORDER = ['high', 'medium', 'low', 'max', 'xhigh'] as const;

export function parseEffortSuffix(id: string) {
  const match = EFFORT_SUFFIX.exec(id);
  return match ? { base: match[1], effort: match[2].toLowerCase() } : { base: id, effort: null };
}

function cleanDisplayName(name: string, id: string, base: string, effort: string): string {
  if (!name || name === id) return base;
  const stripped = name.replace(new RegExp(`\\s*\\(\\s*${effort}\\s*\\)\\s*$`, 'i'), '').trim();
  return stripped || base;
}

function formatModelLabel(label: string, id: string, isDefault: boolean) {
  const named = isDefault && /\bdefault\b/i.test(label);
  if (label !== id && !(id === 'default' && named)) label += ` (${id})`;
  return isDefault && !named ? label + ' (default)' : label;
}

export function splitModelEffort(
  reported: DriverModels | undefined,
  currentModel: string | null | undefined,
): ModelEffortSplit {
  const catalog = reported?.models ?? [];
  const bare = new Set(catalog.map(({ id }) => id).filter((id) => !EFFORT_SUFFIX.test(id)));
  type Group = EffortSplitModel & { isDefault: boolean };
  const groups: Group[] = [];
  const variants = new Map<string, Group>();
  function add(value: string, label: string, isDefault: boolean) {
    const group: Group = { value, label, efforts: [], variantIds: {}, isDefault };
    groups.push(group);
    return group;
  }
  for (const { id, name } of catalog) {
    const { base, effort } = parseEffortSuffix(id);
    const isDefault = id === reported?.default;
    const existing = variants.get(base);
    // Keep bare models and duplicate effort keys as independent options.
    if (!effort || bare.has(base) || existing?.variantIds[effort]) {
      add(id, name || id, isDefault);
      continue;
    }
    const group = existing ?? add(base, cleanDisplayName(name, id, base, effort), isDefault);
    variants.set(base, group);
    group.efforts.push(effort);
    group.variantIds[effort] = id;
    group.isDefault ||= isDefault;
  }
  const models = groups.map(({ isDefault, ...model }) => {
    model.label = formatModelLabel(model.label, model.value, isDefault);
    return model;
  });
  const raw = currentModel ?? '';
  const { base, effort } = parseEffortSuffix(raw);
  const group = variants.get(base);
  // A known variant wins over a literal ID, which wins over an inferred variant.
  const direct = models.find((model) => model.value === raw);
  const selected = effort && group && (group.variantIds[effort] === raw || !direct) ? group : null;
  return {
    hasEffortVariants: variants.size > 0,
    models,
    currentBase: selected?.value ?? raw,
    currentEffort: selected ? effort : null,
    currentEfforts: (selected ?? direct)?.efforts ?? [],
  };
}

export function resolveCatalogModelId(
  split: ModelEffortSplit,
  baseOrRaw: string,
  preferredEffort: string | null,
  defaultModelId?: string | null,
): string {
  const entry = split.models.find((model) => model.value === baseOrRaw);
  if (!entry?.efforts.length) return baseOrRaw;
  const { efforts, variantIds } = entry;
  if (preferredEffort && Object.hasOwn(variantIds, preferredEffort))
    return variantIds[preferredEffort];
  if (defaultModelId && Object.values(variantIds).includes(defaultModelId)) return defaultModelId;
  const fallback = EFFORT_FALLBACK_ORDER.find((key) => Object.hasOwn(variantIds, key));
  return variantIds[fallback ?? efforts[0]] ?? baseOrRaw;
}

export function modelInputWidth(text: string): number {
  return Math.max(130, Math.min(260, Math.round(text.length * 7.8 + 34)));
}

export function defaultEffortPlaceholder(
  driver: string,
  model: string,
  reportedModels?: DriverModels,
  defaultEfforts?: Partial<Record<string, string>>,
): string {
  const effectiveModel = model.trim() || reportedModels?.default?.trim() || '';
  if (driver === 'claude' && /haiku/i.test(effectiveModel)) return 'default';
  const suffix = driver === 'antigravity' ? parseEffortSuffix(effectiveModel).effort : null;
  const effort = suffix ?? defaultEfforts?.[driver]?.trim();
  return effort ? `default (${effort})` : 'default';
}
