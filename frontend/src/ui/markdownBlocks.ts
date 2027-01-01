/** A list item's marker at the start of a line: `-`, `+`, `*`, `1.` or `1)`. */
const LIST_ITEM = /^([-+*]|\d{1,9}[.)])(\s|$)/;
/** A code fence can begin after a list marker or inside a quote. */
const FENCE = /^([ \t]*)((?:[-+*]|\d{1,9}[.)])[ \t]+)?(`{3,}|~{3,})([^\r]*)/;
const QUOTE = /^(?: {0,3}>[ \t]?)*/;

/**
 * Markdown cut into parts that render alone as they render together, so a text that grows at its
 * end parses again only its last part. A cut falls at a blank line outside a code fence, before a
 * whole line that starts at its first column and is not a list item (so a list with blank lines
 * between its items, or an item's indented paragraph, stays in one part). An open fence keeps
 * everything after it in the last part.
 */
export function markdownBlocks(text: string): string[] {
  const lines = text.split('\n');
  const blocks: string[] = [];
  let start = 0;
  let fence: { char: string; size: number; depth: number; indent: number } | null = null;
  lines.forEach((line, index) => {
    const quote = QUOTE.exec(line)![0];
    const depth = quote.split('>').length - 1;
    const body = line.slice(quote.length);
    const mark = FENCE.exec(body);
    if (fence && (depth < fence.depth || (body.trim() && body.search(/[^ \t]/) < fence.indent))) {
      fence = null;
    }
    if (fence) {
      if (
        depth === fence.depth &&
        mark &&
        !mark[2] &&
        mark[3][0] === fence.char &&
        mark[3].length >= fence.size &&
        /^[ \t]*$/.test(mark[4])
      ) {
        fence = null;
      }
      return;
    }
    const whole = index < lines.length - 1;
    if (
      index > start &&
      whole &&
      !lines[index - 1].trim() &&
      /^\S/.test(line) &&
      !LIST_ITEM.test(line)
    ) {
      // The preceding part can end in an unclosed fence inside a container.
      blocks.push(lines.slice(start, index).join('\n') + '\n');
      start = index;
    }
    // A backtick fence's info string has no backtick; such a line is inline code.
    if (mark && !(mark[3][0] === '`' && mark[4].includes('`'))) {
      fence = {
        char: mark[3][0],
        size: mark[3].length,
        depth,
        indent: mark[2] ? mark[1].length + mark[2].length : 0,
      };
    }
  });
  blocks.push(lines.slice(start).join('\n'));
  return blocks;
}
