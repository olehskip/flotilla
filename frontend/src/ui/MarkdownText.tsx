import { Suspense, lazy, memo } from 'react';

const MarkdownRenderer = lazy(() =>
  import('./MarkdownRenderer').then((module) => ({ default: module.MarkdownRenderer })),
);

// Chat and notes text in panels that show agent output.
/**
 * Text as GitHub Markdown: tables, code blocks, lists, links in a new tab; raw HTML stays text.
 * The renderer loads on first use and shows the plain text meanwhile (spec L3); memoized by
 * text, so an unchanged text is not parsed again (spec L6). A `growing` text (one being streamed)
 * parses again only its last block as it grows.
 */
export const MarkdownText = memo(function MarkdownText({
  text,
  growing = false,
  plain = false,
  inline = false,
  mentionSessions,
  unfinished = false,
}: {
  text: string;
  growing?: boolean;
  plain?: boolean;
  inline?: boolean;
  mentionSessions?: ReadonlySet<string>;
  unfinished?: boolean;
}) {
  return (
    <Suspense
      fallback={
        inline ? (
          text
        ) : (
          <div className={plain ? 'flotilla-message-text pk-break' : 'flotilla-message-text'}>
            {text}
          </div>
        )
      }
    >
      <MarkdownRenderer
        text={text}
        growing={growing}
        plain={plain}
        inline={inline}
        mentionSessions={mentionSessions}
        unfinished={unfinished}
      />
    </Suspense>
  );
});
