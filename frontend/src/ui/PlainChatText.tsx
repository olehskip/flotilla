import { useContext } from 'react';
import { MarkdownFileLinkContext } from './markdownFileLink';
import { MarkdownText } from './MarkdownText';

/** Link recognized file destinations and mentions inside otherwise plain chat text. */
export function PlainChatText({
  text,
  mentionSessions,
}: {
  text: string;
  mentionSessions?: ReadonlySet<string>;
}) {
  const fileLink = useContext(MarkdownFileLinkContext);
  return (fileLink && (text.includes('[') || text.includes('<'))) ||
    (mentionSessions?.size && text.includes('@')) ? (
    <MarkdownText text={text} plain inline mentionSessions={mentionSessions} />
  ) : (
    text
  );
}
