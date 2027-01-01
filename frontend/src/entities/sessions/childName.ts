/** Valid session name pattern matching backend `NAME_RULE`. */
const SESSION_NAME_MAX = 48;
export const SESSION_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,47}$/;

/** Derive a unique valid child session name from `parentName` and optional `title`. */
export function deriveChildName(
  parentName: string,
  title: string,
  existingNames: ReadonlySet<string> = new Set(),
): string {
  const trimmedTitle = title.trim();
  if (!trimmedTitle) return '';
  const prefix =
    parentName
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, '-')
      .replace(/^[^a-z0-9]+|[-_]+$/g, '') || 'agent';
  const slug =
    trimmedTitle
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '') || '1';
  const base = `${prefix}-${slug}`;
  const fit = (maxLen: number) => {
    const sliced = base.slice(0, maxLen).replace(/[-_]+$/g, '');
    return sliced || prefix.slice(0, maxLen) || 'a';
  };
  const first = fit(SESSION_NAME_MAX);
  if (!existingNames.has(first)) return first;
  for (let n = 2; n < 1000; n++) {
    const suffix = `-${n}`;
    const candidate = `${fit(SESSION_NAME_MAX - suffix.length)}${suffix}`;
    if (!existingNames.has(candidate)) return candidate;
  }
  return first;
}
