import { FileImageOutlined } from '@ant-design/icons';
import type { Element, ElementContent, Root, RootContent, Text } from 'hast';
import { createContext, memo, useContext, useState, type ReactNode } from 'react';
import Markdown, { defaultUrlTransform, type Components, type ExtraProps } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { usePeek } from '../app/Peek';
import { Link, sessionPath } from '../app/router';
import { artifactTabUrl } from '../app/tabRoutes';
import { ImageButton } from '../entities/sessions/ChatImages';
import { MarkdownFileLinkContext } from './markdownFileLink';
import { MarkdownImageContext, classifyChatImageSrc } from './markdownImage';
import { markdownBlocks } from './markdownBlocks';
import { MarkdownCode } from './MarkdownCode';
import { MarkdownMermaid } from './MarkdownMermaid';
import { isMermaidLanguage } from './mermaidUtils';
import { mentionAddressPrefixes, sessionMentionParts } from './sessionMentions';

const PLUGINS = [remarkGfm];

export type MarkdownBlock = {
  index: number;
  source: string;
  heading: string;
  startLine?: number;
  endLine?: number;
};

type ListItem = { tag: 'li'; className?: string };
type Review = {
  block: (
    block: MarkdownBlock,
    body: ReactNode,
    all: MarkdownBlock[],
    item?: ListItem,
  ) => ReactNode;
  end: (blocks: MarkdownBlock[]) => ReactNode;
};
/** Read the visible heading text from its parsed inline elements. */
function textOf(children: ElementContent[]): string {
  return children
    .map((item) =>
      item.type === 'text' ? item.value : item.type === 'element' ? textOf(item.children) : '',
    )
    .join('');
}

type Properties = Element['properties'];
function element(tagName: string, properties: Properties, ...children: ElementContent[]): Element {
  return { type: 'element', tagName, properties, children };
}
function hasSource(node: RootContent): node is Element {
  return (
    node.type === 'element' &&
    node.position?.start.offset !== undefined &&
    node.position.end.offset !== undefined
  );
}

// Only top-level lists are split into individual review targets.
function reviewBlocks(root: Root, text: string, blocks: MarkdownBlock[]) {
  blocks.length = 0;
  const headings: string[] = [];
  function record(node: Element) {
    const { start, end } = node.position!;
    const index = blocks.length;
    blocks.push({
      index,
      source: text.slice(start.offset!, end.offset!),
      heading: headings.filter(Boolean).join(' › '),
      startLine: start.line,
      endLine: end.line,
    });
    return index;
  }
  root.children = root.children.map((node) => {
    if (!hasSource(node)) return node;
    if (/^h[1-6]$/.test(node.tagName)) {
      headings.length = Number(node.tagName[1]) - 1;
      headings.push(textOf(node.children).trim().replace(/\s+/g, ' '));
    }
    if (node.tagName === 'ul' || node.tagName === 'ol') {
      const before = blocks.length;
      for (const child of node.children) {
        if (hasSource(child) && child.tagName === 'li')
          child.properties.dataReviewBlock = record(child);
      }
      if (blocks.length > before) return node;
    }
    return element('div', { dataReviewBlock: record(node) }, node);
  });
  root.children.push(element('div', { dataReviewEnd: true }));
}

const literal = (value: string): Text => ({ type: 'text', value });

type PartProps = {
  text: string;
  plain?: boolean;
  mentionSessions?: ReadonlySet<string>;
  unfinished?: boolean;
};
type FileLink = React.ContextType<typeof MarkdownFileLinkContext>;
/** Plain mode preserves source syntax except for file links and prose mentions. */
function linkProse(root: Root, part: PartProps, fileLink: FileLink) {
  const { text: source, plain, unfinished, mentionSessions: sessions } = part;
  const prefix = sessions?.size && source.includes('@') && mentionAddressPrefixes(source);
  function prose(value: string, start?: number, end?: number) {
    if (!sessions || !prefix) return [literal(value)];
    const pending = unfinished && end === source.length;
    return sessionMentionParts(value, sessions, pending, prefix(start)).map(({ text, name }) =>
      name
        ? element('a', { href: sessionPath(name), dataSessionMention: name }, literal(text))
        : literal(text),
    );
  }
  const excluded: Element[] = [];
  function visit<T extends RootContent>(nodes: T[]): (T | Element | Text)[] {
    return nodes.flatMap((node): (T | Element | Text)[] => {
      if (node.type === 'element') {
        const tag = node.tagName;
        if (
          plain &&
          hasSource(node) &&
          (['code', 'pre', 'img'].includes(tag) ||
            (tag === 'a' && '[<'.includes(source[node.position!.start.offset!])))
        ) {
          excluded.push(node);
        } else if (plain || !['a', 'code', 'pre'].includes(tag))
          node.children = visit(node.children);
      } else if (!plain && node.type === 'text' && node.value.includes('@')) {
        return prose(node.value, node.position?.start.offset, node.position?.end.offset);
      }
      return [node];
    });
  }
  root.children = visit(root.children);
  if (!plain) return;
  const nodes: (Element | Text)[] = [];
  let cursor = 0;
  const offset = (node: Element) => node.position!.start.offset!;
  for (const node of excluded.sort((a, b) => offset(a) - offset(b))) {
    const start = offset(node);
    if (start < cursor) continue;
    for (const part of prose(source.slice(cursor, start), cursor)) nodes.push(part);
    cursor = node.position!.end.offset!;
    const href = node.properties.href;
    const link = node.tagName === 'a' && typeof href === 'string' && fileLink?.(href);
    nodes.push(link ? node : literal(source.slice(start, cursor)));
  }
  root.children = nodes.concat(prose(source.slice(cursor), cursor));
}

const ReviewContext = createContext<Review | null>(null);
const PartContext = createContext({ text: '', unfinished: false, blocks: [] as MarkdownBlock[] });
/** Restore original line breaks for fenced code. Leave indented code untouched. */
function MarkdownPre({ node, ...props }: React.ComponentProps<'pre'> & ExtraProps) {
  const { text: source, unfinished } = useContext(PartContext);
  const code = node?.children[0];
  if (!node || !hasSource(node) || code?.type !== 'element') return <pre {...props} />;
  const end = node.position!.end.offset!;
  const literal = source.slice(node.position!.start.offset, end);
  const marker = /^(?:`{3,}|~{3,})/.exec(literal)?.[0];
  if (!marker) return <pre {...props} />;
  const text = code.children[0];
  // mdast adds a synthetic LF to nonempty code.
  const value = text?.type === 'text' ? text.value.slice(0, -1) : '';
  const lines = literal.split(/\r\n?|\n/);
  const last = lines[lines.length - 1];
  const parsedBreaks = value.match(/\r\n?|\n/g)?.length ?? 0;
  const closing = /^(?:[ \t]*>[ \t]?)*[ \t]*(`{3,}|~{3,})[ \t]*$/.exec(last)?.[1];
  // A deeply indented run kept as body text cannot close the fence.
  const closed =
    lines.length > 1 &&
    !!closing?.startsWith(marker) &&
    (!value || parsedBreaks < lines.length - 2);
  const sourceBreaks: string[] = literal.match(/\r\n?|\n/g) ?? [];
  // An unclosed fence in a container can end just before its last body's line break.
  if (!closed && lines.length > 1 && last) {
    const finalBreak = /^(?:\r\n?|\n)/.exec(source.slice(end, end + 2))?.[0];
    if (finalBreak) sourceBreaks.push(finalBreak);
  }
  const classes = code.properties.className;
  const language = Array.isArray(classes) ? String(classes[0]).slice('language-'.length) : '';
  const fence = { language, closed, code: value + sourceBreaks.slice(1 + parsedBreaks).join('') };
  if (isMermaidLanguage(language)) return <MarkdownMermaid {...fence} unfinished={unfinished} />;
  return <MarkdownCode {...fence} />;
}
// The editor can update these wrappers without reparsing the source.
type NodeProps = ExtraProps & { children?: ReactNode; className?: string };
function ReviewNode({ node, ...props }: NodeProps) {
  const review = useContext(ReviewContext);
  const { blocks } = useContext(PartContext);
  const item = node?.tagName === 'li';
  const index = node?.properties.dataReviewBlock;
  if (review && node?.properties.dataReviewEnd) return review.end(blocks);
  if (!review || typeof index !== 'number')
    return item ? <li {...props} /> : <div>{props.children}</div>;
  const { children, className } = props;
  const block = blocks[index];
  if (item) return review.block(block, children, blocks, { tag: 'li', className });
  return review.block(block, children, blocks);
}
/** Render chat file and session links with board navigation. */
const ChatLink: NonNullable<Components['a']> = function ChatLink({ href, children, node }) {
  const fileLink = useContext(MarkdownFileLinkContext);
  const peek = usePeek();
  const mention = node?.properties.dataSessionMention;
  if (href && typeof mention === 'string') {
    return (
      <Link to={href} title="Alt+click to peek" onAltClick={() => peek({ name: mention })}>
        {children}
      </Link>
    );
  }
  const file = href && fileLink?.(href);
  if (file) {
    return (
      <>
        {file.specs ? (
          <Link to={file.specs} backgroundTo={artifactTabUrl(file.specs)}>
            {children}
          </Link>
        ) : file.open ? (
          <a href={file.open} target="_blank" rel="noreferrer">
            {children}
          </a>
        ) : (
          <a href={file.download} download>
            {children}
          </a>
        )}
        {file.specs && file.open && (
          <a className="flotilla-file-action" href={file.open} target="_blank" rel="noreferrer">
            Open in browser
          </a>
        )}
        <a className="flotilla-file-action" href={file.download} download>
          Download
        </a>
      </>
    );
  }
  return (
    <a href={href} target="_blank" rel="noreferrer">
      {children}
    </a>
  );
};
const ChatImage: NonNullable<Components['img']> = function ChatImage({ src, alt }) {
  const config = useContext(MarkdownImageContext);
  const [failedUrl, setFailedUrl] = useState<string>();
  if (!config) return <img src={src} alt={alt ?? ''} />;
  const target = classifyChatImageSrc(src ?? '', config.sessionName);
  if (target.kind === 'external') return <img src={target.url} alt={alt ?? ''} />;
  if (target.kind === 'blocked' || failedUrl === target.apiUrl) {
    const path = target.displayPath;
    return (
      <span className="flotilla-chat-image-unavailable" title={path || undefined}>
        <FileImageOutlined aria-hidden /> <span className="pk-mono">{path || alt || 'image'}</span>{' '}
        (not available)
      </span>
    );
  }
  const title = alt ? `${alt} (${target.displayPath})` : target.displayPath;
  return (
    <ImageButton
      src={target.apiUrl}
      label={`Open image ${title}`}
      placeholder={
        <>
          <FileImageOutlined /> <span className="pk-truncate">{alt || target.displayPath}</span>
        </>
      }
      onOpen={() => config.openImage({ key: target.apiUrl, src: target.apiUrl, title })}
      onError={() => setFailedUrl(target.apiUrl)}
    />
  );
};

type Part = PartProps & { reviewing?: boolean };
const MarkdownPart = memo(function MarkdownPart(part: Part) {
  const { text, reviewing, plain, mentionSessions, unfinished = false } = part;
  const fileLink = useContext(MarkdownFileLinkContext);
  const useChatImages = useContext(MarkdownImageContext) !== null && !plain;
  const blocks: MarkdownBlock[] = [];
  const mentions = mentionSessions?.size && text.includes('@');
  const components: Components = { pre: MarkdownPre, a: ChatLink, table: MarkdownTable };
  if (useChatImages) components.img = ChatImage;
  if (reviewing) components.div = components.li = ReviewNode;
  const transform = () => (root: Root) => {
    if (reviewing) reviewBlocks(root, text, blocks);
    else if (mentions || plain) linkProse(root, part, fileLink);
  };
  function urlTransform(value: string, key: string, node: Element) {
    if (key === 'href' && node.tagName === 'a' && fileLink?.(value)) return value;
    if (key === 'src' && node.tagName === 'img' && useChatImages) return value;
    return defaultUrlTransform(value);
  }
  const options = { remarkPlugins: PLUGINS, components, urlTransform, rehypePlugins: [transform] };
  return (
    <PartContext value={{ text, unfinished, blocks }}>
      <Markdown {...options}>{text}</Markdown>
    </PartContext>
  );
});

function MarkdownTable({ children }: { children?: ReactNode }) {
  return (
    <div className="flotilla-md-table">
      <table>{children}</table>
    </div>
  );
}

type RendererProps = PartProps & { growing?: boolean; review?: Review; inline?: boolean };
/** Stream by block for memoization. Reviews need the complete document for reference links. */
export function MarkdownRenderer({ growing, review, inline, ...part }: RendererProps) {
  const Wrapper = inline ? 'span' : 'div';
  const className = part.plain ? 'flotilla-message-text pk-break' : 'flotilla-md';
  const renderBlock = (text: string, index: number, blocks: string[]) => {
    const unfinished = part.unfinished && index === blocks.length - 1;
    const props = { text, unfinished, mentionSessions: part.mentionSessions };
    return <MarkdownPart key={index} {...props} />;
  };
  return (
    <Wrapper className={inline ? undefined : className}>
      {growing && !review ? (
        markdownBlocks(part.text).map(renderBlock)
      ) : (
        <ReviewContext value={review ?? null}>
          <MarkdownPart {...part} reviewing={!!review} />
        </ReviewContext>
      )}
    </Wrapper>
  );
}
