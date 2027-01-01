import { EditOutlined } from '@ant-design/icons';
import { Button, Flex, Input } from 'antd';
import { EmptyValue, useAction } from '#board-ui';
import { useClippedText } from './chat/TextTools';
import { useState } from 'react';
import { MarkdownText } from '../../ui/MarkdownText';
import { SUMMARY_CHARS } from './model';
import { editorActions, saveSummary, summaryKey } from './operations';

/**
 * The first line of a summary as plain text, for a table cell or a pane header: a leading list
 * or heading mark, bold marks and backticks are dropped.
 */
export const summaryLine = (summary: string) =>
  summary
    .trim()
    .split('\n')[0]
    .replace(/^(#+|[-*]|\d+\.)\s+/, '')
    .replace(/\*\*|`/g, '');

/**
 * The session's summary in the page header (spec U3): Markdown cut to 3 lines with "more", and
 * Edit, which opens a text box with Save and Cancel under it.
 */
export function SessionSummary({
  name,
  summary,
  refresh,
}: {
  name: string;
  summary: string;
  refresh: () => Promise<unknown>;
}) {
  const act = useAction();
  const key = summaryKey(name);
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(summary);
  const [expanded, setExpanded] = useState(false);
  const { clipped, box } = useClippedText(summary, !editing && !expanded);
  const start = () => {
    setText(summary);
    setEditing(true);
  };
  const done = () => setEditing(false);
  const save = async () => {
    const outcome = await saveSummary(act, name, text, refresh);
    if (outcome.status === 'ok') done();
  };

  if (editing) {
    const { onKeyDown, actions } = editorActions(act, key, 'Save summary', save, done, {
      showCount: true,
    });
    return (
      <Flex vertical gap={8} className="flotilla-summary">
        <Input.TextArea
          aria-label={`Summary of ${name}`}
          placeholder="What this session is responsible for (Markdown)"
          autoFocus
          autoSize={{ minRows: 3, maxRows: 12 }}
          showCount
          maxLength={SUMMARY_CHARS}
          value={text}
          readOnly={act.pending(key)}
          onChange={(event) => {
            setText(event.target.value);
            act.clearError(key);
          }}
          onKeyDown={onKeyDown}
        />
        {actions}
      </Flex>
    );
  }
  return (
    <Flex vertical gap={2} className="flotilla-summary">
      {summary ? (
        <div ref={box} className={expanded ? undefined : 'flotilla-summary-clamp'}>
          <MarkdownText text={summary} />
        </div>
      ) : (
        <EmptyValue>no summary</EmptyValue>
      )}
      <Flex gap={8} align="center">
        {(clipped || expanded) && (
          <Button size="small" type="link" onClick={() => setExpanded(!expanded)}>
            {expanded ? 'less' : 'more'}
          </Button>
        )}
        <Button size="small" type="text" icon={<EditOutlined />} onClick={start}>
          {summary ? 'Edit summary' : 'Add summary'}
        </Button>
      </Flex>
    </Flex>
  );
}
