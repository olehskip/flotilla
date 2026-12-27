import { useState, useSyncExternalStore } from 'react';

export type TableQueryUrlAdapter = {
  read(): URLSearchParams;
  write(params: URLSearchParams): void;
  subscribe(listener: () => void): () => void;
};

export type TableQuery<T> = {
  value: T;
  query: T;
  set(patch: Partial<T> | ((previous: T) => Partial<T>)): void;
  reset(): void;
  isFiltered: boolean;
  valueFiltered: boolean;
  activeCount: number;
  resetKey: string;
};

type Field = string | string[] | number | boolean | null;
type Options<T> = {
  defaults: T;
  ignore?: (keyof T)[];
  url?: TableQueryUrlAdapter;
  validate?: {
    [K in keyof T]?: (value: T[K] extends string[] ? string : NonNullable<T[K]>) => boolean;
  };
};

type Validator = (item: string | number | boolean) => boolean;

function normalize(base: Field, value: Field, valid?: Validator): Field {
  if (Array.isArray(value)) {
    if (!valid) return value;
    const kept = value.filter(valid);
    return value.length && !kept.length ? base : kept;
  }
  if (value === null || (base === null && value === '')) return base;
  return valid && !valid(value) ? base : value;
}

function readField(params: URLSearchParams, key: string, base: Field): Field {
  const raw = params.get(key);
  if (raw === null) return base;
  if (Array.isArray(base)) return params.getAll(key).filter(Boolean);
  if (typeof base === 'number')
    return raw.trim() && Number.isFinite(Number(raw)) ? Number(raw) : base;
  if (typeof base === 'boolean') return raw === 'true' || (raw !== 'false' && base);
  return raw;
}

const canonical = (value: Field) => (Array.isArray(value) ? [...new Set(value)].sort() : value);

const noSubscription = () => () => {};

/** A page's own URL is the source of truth. Dialogs keep their query locally. */
export function useTableQuery<T extends Record<string, Field>>({
  defaults,
  validate,
  ignore = [],
  url,
}: Options<T>): TableQuery<T> {
  const keys = Object.keys(defaults) as (keyof T & string)[];
  const checks = validate as Partial<Record<keyof T, Validator>> | undefined;
  const [local, setLocal] = useState(defaults);
  const search = useSyncExternalStore(url?.subscribe ?? noSubscription, () =>
    url?.read().toString(),
  );
  function normalized(values: T, params?: URLSearchParams) {
    const result = { ...values };
    for (const key of keys) {
      const value = params ? readField(params, key, defaults[key]) : values[key];
      result[key] = normalize(defaults[key], value, checks?.[key]) as T[typeof key];
    }
    return result;
  }
  const query = url ? normalized(defaults, new URLSearchParams(search)) : local;
  const changed = (key: keyof T, value: Field) =>
    JSON.stringify(canonical(value)) !== JSON.stringify(canonical(defaults[key]));
  const filters = keys.filter((key) => !ignore.includes(key));
  const activeCount = filters.filter((key) => changed(key, query[key])).length;
  const filtered = activeCount > 0;

  function set(patch: Parameters<TableQuery<T>['set']>[0]) {
    const apply = (previous: T) =>
      normalized({ ...previous, ...(typeof patch === 'function' ? patch(previous) : patch) });
    if (!url) return setLocal(apply);
    const params = url.read();
    const next = apply(normalized(defaults, params));
    for (const key of keys) {
      params.delete(key);
      const value = next[key];
      if (!changed(key, value) || value === null) continue;
      if (Array.isArray(value) && value.length) {
        for (const item of value) params.append(key, item);
      } else params.set(key, String(value));
    }
    url.write(params);
    // Adapters may only notify on external navigation.
    setLocal(next);
  }

  return {
    value: query,
    query,
    set,
    reset: () => set(Object.fromEntries(filters.map((key) => [key, defaults[key]])) as Partial<T>),
    activeCount,
    isFiltered: filtered,
    valueFiltered: filtered,
    resetKey: JSON.stringify(keys.map((key) => [key, canonical(query[key])])),
  };
}
