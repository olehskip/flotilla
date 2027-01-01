import { parseRoute } from '../../app/router';
import { overviewUrl } from '../../app/tabRoutes';

export type ReviewLines = { line: number; end?: number };

export type MarkdownLineSpan = {
  index: number;
  startLine?: number;
  endLine?: number;
};

export type MarkdownHeading = {
  level: number;
  text: string;
  line: number;
};

/** Render inline Markdown heading text cleanly without mangling code spans or snake_case. */
function plainHeadingText(raw: string): string {
  const codeSpans: string[] = [];
  function placeholder(text: string) {
    const index = codeSpans.length;
    codeSpans.push(text);
    return `\uE000${index}\uE001`;
  }
  const withoutCode = raw
    .replace(/(`+)([\s\S]*?)\1/g, (_, _ticks, inner: string) => placeholder(inner.trim()))
    .replace(/\\([\\`*_{}[\]()#+\-.!~])/g, (_, ch: string) => placeholder(ch))
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/\*\*(.+?)\*\*/g, '$1')
    .replace(/~~(.+?)~~/g, '$1')
    .replace(/(^|[^\w])__(.+?)__(?=$|[^\w])/g, '$1$2')
    .replace(/\*(.+?)\*/g, '$1')
    .replace(/(^|[^\w])_(.+?)_(?=$|[^\w])/g, '$1$2');
  return withoutCode
    .replace(/\uE000(\d+)\uE001/g, (_, idx: string) => codeSpans[Number(idx)])
    .trim();
}

/** Extract ATX headings (H1–H4) outside fenced code blocks for a lightweight outline. */
export function markdownHeadings(source: string): MarkdownHeading[] {
  const headings: MarkdownHeading[] = [];
  const lines = source.split('\n');
  let fence: string | null = null;
  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];
    const open = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(raw);
    if (fence) {
      if (open?.[1].startsWith(fence) && /^[ \t]*$/.test(open[2])) fence = null;
      continue;
    }
    if (open && !(open[1][0] === '`' && open[2].includes('`'))) {
      fence = open[1];
      continue;
    }
    const match = /^ {0,3}(#{1,4})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$/.exec(raw);
    if (!match) continue;
    const text = plainHeadingText(match[2]);
    if (text) headings.push({ level: match[1].length, text, line: i + 1 });
  }
  return headings;
}

/** Return the block indices in document order matching a 1-based line or range reference. */
export function matchedMarkdownBlocks(
  blocks: readonly MarkdownLineSpan[],
  lines: ReviewLines | undefined,
  totalLines: number,
): number[] {
  if (!lines || !blocks.length || totalLines < 1 || lines.line < 1 || lines.line > totalLines)
    return [];
  const reqStart = lines.line;
  const reqEnd = lines.end !== undefined ? Math.max(lines.end, reqStart) : reqStart;
  const positioned = blocks.filter(
    (block): block is { index: number; startLine: number; endLine: number } =>
      block.startLine !== undefined && block.endLine !== undefined,
  );
  if (!positioned.length) return [];
  const overlapping = positioned
    .filter((block) => block.startLine <= reqEnd && block.endLine >= reqStart)
    .map((block) => block.index);
  if (overlapping.length) return overlapping;
  const following = positioned.find((block) => block.startLine > reqEnd);
  return [following ? following.index : positioned[positioned.length - 1].index];
}

/** Split LF-normalized source into display lines, keeping each line's trailing newline. */
export function splitSourceLines(source: string): string[] {
  return source ? source.split(/(?<=\n)/) : [];
}

/** Read a positive, safe line number or range. */
export function reviewLines(line: string | null, end: string | null): ReviewLines | undefined {
  const start = Number(line);
  if (!line || !/^\d+$/.test(line) || !Number.isSafeInteger(start) || start < 1) return;
  const last = Number(end);
  return end && /^\d+$/.test(end) && Number.isSafeInteger(last) && last >= start
    ? { line: start, end: last }
    : { line: start };
}

/** Resolve the full filesystem path to display and copy for the selected artifact. */
export function fullArtifactPath(
  locator: { kind: 'path' | 'abs'; value: string } | null,
  directory?: string | null,
): string | null {
  if (!locator || !locator.value) return null;
  if (locator.kind === 'abs' || locator.value.startsWith('/')) return locator.value;
  if (directory?.startsWith('/')) {
    return `${directory.replace(/\/+$/, '')}/${locator.value}`;
  }
  return locator.value;
}

/** Build the viewer address for one file selection. */
export function reviewArtifactPath(
  specsPath: string,
  kind: 'path' | 'abs',
  value: string,
  lines?: ReviewLines,
): string {
  const params = new URLSearchParams({ [kind]: value });
  if (lines) {
    params.set('line', String(lines.line));
    if (lines.end !== undefined) params.set('end', String(lines.end));
  }
  return `${specsPath}?${params}`;
}

type FileOptions = { roots?: readonly string[]; directory?: string | null };

/** Build a Specs URL for an admitted local chat destination. */
export function reviewFileLink(
  specsPath: string,
  href: string,
  options: FileOptions = {},
): string | null {
  const target = chatFileTarget(href, options);
  return target && reviewArtifactPath(specsPath, 'abs', target.path, target.lines);
}

/** Select native browser actions while preserving Specs navigation for line links. */
export function chatFileLink(name: string, specsPath: string, href: string, options: FileOptions) {
  const file = chatFileTarget(href, options);
  if (!file) return null;
  const { path, lines } = file;
  const download = `/api/sessions/${encodeURIComponent(name)}/artifact/file?${new URLSearchParams({ abs: path })}`;
  const inline = `${download}&inline=1`;
  const specs = reviewArtifactPath(specsPath, 'abs', path, lines);
  if (!lines && /\.(?:png|jpe?g|gif|webp|pdf)$/i.test(path)) return { download, open: inline };
  if (!lines && /\.(?:html?|svg)$/i.test(path)) return { download };
  return { download, specs, open: /\.txt$/i.test(path) ? inline : undefined };
}

/** Resolve one absolute file path and optional line range for all chat actions. */
function chatFileTarget(href: string, { roots = [], directory }: FileOptions) {
  const file = /^file:\/\/(?:localhost)?(?=\/)/i.exec(href);
  const local = href.slice(file?.[0].length ?? 0);
  if (/^(?:\/\/|[?#]|(?:https?|ircs?|mailto|xmpp|tel|sms|file|ftp|data|javascript):)/i.test(local))
    return null;
  try {
    const route = overviewUrl(local.replace(/^\.\//, '').replace(/^\/?/, '/').split(/[?#]/, 1)[0]);
    if (!file && parseRoute(route).view) return null;
    const hash = /#L(\d+)(?:-L(\d+))?$/.exec(local);
    const suffix = hash ?? /:(\d+)(?::\d+)?$/.exec(local);
    const pathname = suffix ? local.slice(0, suffix.index) : local;
    if (/[?#]/.test(pathname) || /^[a-z][a-z\d+.-]*:/i.test(pathname)) return null;
    const path = decodeURIComponent(pathname);
    if (!path || path.startsWith('//') || path.includes('\\') || /[\p{Cc}\u2028\u2029]/u.test(path))
      return null;
    if (path.split('/').includes('..')) return null;
    const lines = suffix ? reviewLines(suffix[1], hash?.[2] ?? null) : undefined;
    if (suffix && !lines) return null;
    if (file) return { path, lines };
    if (path.startsWith('/')) {
      const allowed = directory?.startsWith('/') ? [directory, ...roots] : roots;
      if (!allowed.some((root) => path.startsWith(root.replace(/\/$/, '') + '/'))) return null;
      return { path, lines };
    }
    if (!directory?.startsWith('/')) return null;
    const relative = path
      .split('/')
      .filter((part) => part && part !== '.')
      .join('/');
    if (!relative) return null;
    return { path: directory.replace(/\/$/, '') + '/' + relative, lines };
  } catch {
    return null;
  }
}
