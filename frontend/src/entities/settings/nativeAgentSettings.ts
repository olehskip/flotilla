export type NativeAutoCompactMode = 'default' | 'custom' | 'off';
export type NativeAutoCompact = { mode: 'default' | 'off' } | { mode: 'custom'; value: number };
export type NativeAutoCompactDraft = NativeAutoCompact | { mode: 'custom'; value: null };
export type NativeAutoCompactOptions = {
  modes: NativeAutoCompactMode[];
  unit: 'percent' | 'tokens';
  maximum: number;
  integer: boolean;
};

export type EditableRetention =
  | { mode: 'days'; days: number; configured: boolean; error: null }
  | { mode: 'days'; days: null; configured: null; error: string };

export type DriverNativeSettings = {
  auto_compact: NativeAutoCompact;
  auto_compact_options: NativeAutoCompactOptions | null;
  retention: EditableRetention | { mode: 'manual' };
};

export type NativeAgentSettings = { drivers: Record<string, DriverNativeSettings> };

/** Compare policy values so reselecting a saved mode leaves the form clean. */
export function sameNativeAutoCompact(
  left: NativeAutoCompactDraft | null | undefined,
  right: NativeAutoCompactDraft | null | undefined,
): boolean {
  return (
    left?.mode === right?.mode &&
    (left?.mode !== 'custom' || (right?.mode === 'custom' && left.value === right.value))
  );
}

/** Check the descriptor's full range before sending a policy. */
export function validNativeAutoCompact(
  draft: NativeAutoCompactDraft,
  options: NativeAutoCompactOptions,
): draft is NativeAutoCompact {
  return (
    options.modes.includes(draft.mode) &&
    (draft.mode !== 'custom' ||
      (draft.value !== null &&
        Number.isFinite(draft.value) &&
        draft.value > 0 &&
        draft.value <= options.maximum &&
        (!options.integer || Number.isSafeInteger(draft.value))))
  );
}
