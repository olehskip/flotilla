type Part = { text: string; name?: string };

const EMAIL_PUNCTUATION = String.raw`.!#$%&'*+/=?^_\x60{|}~-`;
const EMAIL_ATOM = String.raw`[\p{L}\p{N}${EMAIL_PUNCTUATION}]`;
const HOST_LABEL = String.raw`[\p{L}\p{N}-]+`;
// Balanced groups belong to a URL; a closing prose delimiter ends it.
const URI_BODY = String.raw`(?:[^\s<>"()[\]{}]|\([^\s<>"()]*\)|\[[^\s<>"[\]]*\]|\{[^\s<>"{}]*\})+`;
const ADDRESS = [
  String.raw`(?:(?<![a-z\d+.-])[a-z][a-z\d+.-]*:(?=[a-z\d%/+,?])|\bwww\.|(?<!\S)/)${URI_BODY}`,
  String.raw`"(?:[^"\\\r\n]|\\[^\r\n])*"@${HOST_LABEL}(?:\.${HOST_LABEL})*`,
  String.raw`(?<!${EMAIL_ATOM})(?:[${EMAIL_PUNCTUATION}]*[\p{L}\p{N}]${EMAIL_ATOM}*@${HOST_LABEL}(?:\.${HOST_LABEL})*|[${EMAIL_PUNCTUATION}]+@${HOST_LABEL}(?:\.${HOST_LABEL})+)`,
].join('|');
// Consume a whole address or name before checking membership, so a known prefix cannot link.
const TOKEN = new RegExp(
  String.raw`(?<address>${ADDRESS})|(?<![\p{L}\p{N}_@/])@(?<name>[a-z0-9][a-z0-9_-]*)`,
  'giu',
);

/** Recover an address prefix when Markdown divides a raw address between text nodes. */
export function mentionAddressPrefixes(source: string) {
  const addresses: { start: number; end: number }[] = [];
  for (const match of source.matchAll(TOKEN)) {
    if (match.groups?.address) {
      addresses.push({ start: match.index, end: match.index + match[0].length });
    }
  }
  return (offset = 0): string => {
    let left = 0;
    let right = addresses.length;
    while (left < right) {
      const middle = Math.floor((left + right) / 2);
      if (addresses[middle].end <= offset) left = middle + 1;
      else right = middle;
    }
    const address = addresses[left];
    return address && address.start < offset ? source.slice(address.start, offset) : '';
  };
}

/** Find known mention tokens in prose while keeping the original text at every position. */
export function sessionMentionParts(
  text: string,
  sessions: ReadonlySet<string>,
  unfinished = false,
  addressPrefix = '',
): Part[] {
  const parts: Part[] = [];
  let end = 0;
  for (const match of (addressPrefix + text).matchAll(TOKEN)) {
    const name = match.groups?.name;
    const start = match.index - addressPrefix.length;
    if (!name || start < 0 || !sessions.has(name)) continue;
    const next = start + match[0].length;
    if (unfinished && next === text.length) break;
    if (start > end) parts.push({ text: text.slice(end, start) });
    parts.push({ text: match[0], name });
    end = next;
  }
  if (end < text.length) parts.push({ text: text.slice(end) });
  return parts;
}
