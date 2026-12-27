const MERMAID_ERROR_PREFIX = 'Mermaid diagram could not be rendered';
const MAX_ERROR_DETAIL_CHARS = 160;

/** Format a clamped zoom scale as an integer percentage string (for example `100%`). */
export function formatZoomPercent(scale: number): string {
  return `${Math.round(Math.min(4, Math.max(0.25, Number.isFinite(scale) ? scale : 1)) * 100)}%`;
}

/** Return whether a fenced code block's language tag selects Mermaid. */
export function isMermaidLanguage(language: string): boolean {
  return language.trim().toLowerCase() === 'mermaid';
}

/** Return whether a Mermaid fence is complete, finished streaming, and non-empty. */
export function shouldRenderMermaid(code: string, closed: boolean, unfinished: boolean): boolean {
  return closed && !unfinished && code.trim().length > 0;
}

/** Format a Mermaid load or syntax error as one compact, bounded status line. */
export function formatMermaidError(error: unknown): string {
  const raw = error instanceof Error ? error.message : typeof error === 'string' ? error : '';
  const firstLine = raw.split(/\r\n?|\n/).find((line) => line.trim().length > 0);
  if (!firstLine) return MERMAID_ERROR_PREFIX;
  const cleaned = firstLine.trim().replace(/\s+/g, ' ');
  const chars = Array.from(cleaned);
  const detail =
    chars.length > MAX_ERROR_DETAIL_CHARS
      ? `${chars.slice(0, MAX_ERROR_DETAIL_CHARS).join('')}…`
      : cleaned;
  return `${MERMAID_ERROR_PREFIX}: ${detail}`;
}

/** Replace width="100%" on the opening SVG tag with its viewBox width so wide diagrams scroll. */
export function normalizeMermaidSvgWidth(svg: string): string {
  const match = /<svg\b(?:[^>"']|"[^"]*"|'[^']*')*>/i.exec(svg);
  if (!match) return svg;
  const openTag = match[0];
  if (!/(\s)width="100%"/.test(openTag)) return svg;
  const viewBoxMatch = /\sviewBox\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(openTag);
  const viewBoxRaw = viewBoxMatch?.[1] ?? viewBoxMatch?.[2];
  if (!viewBoxRaw) return svg;
  const parts = viewBoxRaw.trim().split(/[\s,]+/);
  if (parts.length !== 4 || !parts.every((part) => part.length > 0)) return svg;
  const nums = parts.map(Number);
  if (!nums.every(Number.isFinite)) return svg;
  const width = nums[2];
  const height = nums[3];
  if (width <= 0 || height <= 0) return svg;

  let updated = openTag.replace(/(\s)width="100%"/, `$1width="${width}"`);
  updated = updated.replace(
    /(\sstyle=")([^"]*)(")/i,
    (_full, prefix: string, value: string, suffix: string) => {
      const cleaned = value.replace(/(^|;)\s*max-width\s*:[^;"]*;?/gi, '$1').trim();
      return `${prefix}${cleaned}${suffix}`;
    },
  );
  return svg.slice(0, match.index) + updated + svg.slice(match.index + openTag.length);
}
