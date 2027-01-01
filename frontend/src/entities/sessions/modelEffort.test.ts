import { expect, it } from 'vitest';
import {
  splitModelEffort,
  resolveCatalogModelId,
  parseEffortSuffix,
  modelInputWidth,
} from './modelEffort';
const catalog = {
  default: 'gemini-4-neon-medium',
  models: [
    { id: 'gemini-4-neon-low', name: 'Gemini 4 Neon (Low)' },
    { id: 'gemini-4-neon-medium', name: 'Gemini 4 Neon (Medium)' },
    { id: 'gemini-4-neon-high', name: 'Gemini 4 Neon (High)' },
    { id: 'gemini-4-carbon-high', name: 'Gemini 4 Carbon (High)' },
    { id: 'claude-opus-4-6', name: 'Claude Opus 4.6' },
  ],
};
it('D15 recognizes case-insensitive effort suffixes without stripping version numbers', () => {
  for (const effort of ['low', 'medium', 'HIGH', 'max', 'xhigh'])
    expect(parseEffortSuffix('gemini-4-neon-' + effort)).toEqual({
      base: 'gemini-4-neon',
      effort: effort.toLowerCase(),
    });
  expect(parseEffortSuffix('claude-opus-4-6')).toEqual({ base: 'claude-opus-4-6', effort: null });
});
it('D15 groups catalog variants under the plain model name and retains bare or custom ids', () => {
  const split = splitModelEffort(catalog, catalog.default);
  expect(split).toMatchObject({
    hasEffortVariants: true,
    currentBase: 'gemini-4-neon',
    currentEffort: 'medium',
    currentEfforts: ['low', 'medium', 'high'],
  });
  expect(split.models.map((m) => [m.value, m.label])).toEqual([
    ['gemini-4-neon', expect.stringContaining('Gemini 4 Neon')],
    ['gemini-4-carbon', expect.stringContaining('Gemini 4 Carbon')],
    ['claude-opus-4-6', expect.stringContaining('Claude Opus 4.6')],
  ]);
  for (const { label } of split.models) expect(label).not.toMatch(/\((low|medium|high)\)/i);
  for (const id of ['claude-opus-4-6', 'claude-opus-4-6-low'])
    expect(splitModelEffort(catalog, id)).toMatchObject({
      hasEffortVariants: true,
      currentBase: id,
      currentEffort: null,
      currentEfforts: [],
    });
  expect(
    splitModelEffort(
      { models: catalog.models.slice(-1), default: 'claude-opus-4-6' },
      'claude-opus-4-6',
    ).hasEffortVariants,
  ).toBe(false);
  expect(splitModelEffort(undefined, 'custom-1')).toMatchObject({
    hasEffortVariants: false,
    models: [],
  });
});
it.each([
  ['gemini-4-neon', 'low', catalog.default, 'gemini-4-neon-low'],
  ['gemini-4-neon', 'max', catalog.default, catalog.default],
  ['gemini-4-neon', null, 'claude-opus-4-6', 'gemini-4-neon-high'],
  ['gemini-4-carbon', 'low', catalog.default, 'gemini-4-carbon-high'],
  ['claude-opus-4-6', 'high', catalog.default, 'claude-opus-4-6'],
  ['custom-model-v9', 'high', null, 'custom-model-v9'],
] as const)('D15 resolves %s with effort %s and default %s', (base, effort, fallback, expected) => {
  expect(
    resolveCatalogModelId(splitModelEffort(catalog, catalog.default), base, effort, fallback),
  ).toBe(expected);
});
it('D11 round-trips every variant id and preserves all catalog entries', () => {
  const efforts = ['low', 'medium', 'high', 'max', 'xhigh'];
  for (let mask = 0; mask < 32; mask++) {
    const variants = efforts.filter((_, i) => mask & (1 << i)).map((e) => 'm-abc-' + e);
    const ids = ['m-plain', ...variants, 'm-other-high'];
    const reported = { default: ids[0], models: ids.map((id) => ({ id, name: id.toUpperCase() })) };
    for (const id of ids) {
      const split = splitModelEffort(reported, id);
      expect(
        resolveCatalogModelId(split, split.currentBase, split.currentEffort, reported.default),
      ).toBe(id);
      expect(
        split.models
          .flatMap((m) => (m.efforts.length ? Object.values(m.variantIds) : [m.value]))
          .sort(),
      ).toEqual([...ids].sort());
    }
  }
});
it('D15 sizes model inputs within 130–260 pixels', () => {
  expect(
    ['', 'short', 'claude-opus-4-6', 'gemini-4-neon-high', 'x'.repeat(50)].map(modelInputWidth),
  ).toEqual([130, 130, 151, 174, 260]);
});
