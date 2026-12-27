import { HistoryOutlined } from '@ant-design/icons';
import { Button, Flex, Popover, type ButtonProps } from 'antd';
import { useRef, useState, type KeyboardEvent } from 'react';
import { flushSync } from 'react-dom';
import { splitImageLines } from './attachments';
import type { QueueItem } from './model';

/** How many earlier messages the phone's history list offers. */
const LISTED = 20;

/**
 * A session's message history: the texts of its send queue, newest first, each text equal to the
 * newer one before it dropped (spec message-history). `[image: …]` lines are left out, since
 * their files are gone once the agent has them; an image-only send leaves nothing.
 */
export function messageHistory(queue: QueueItem[]): string[] {
  const texts: string[] = [];
  for (let index = queue.length - 1; index >= 0; index--) {
    const { text } = splitImageLines(queue[index].text);
    if (text && texts[texts.length - 1] !== text) texts.push(text);
  }
  return texts;
}

/** Text-layout styles a hidden copy of a text box needs to wrap its text the same way. */
const MIRRORED = [
  'fontFamily',
  'fontSize',
  'fontWeight',
  'fontStyle',
  'letterSpacing',
  'lineHeight',
  'textTransform',
  'wordSpacing',
  'tabSize',
  'textIndent',
  'overflowWrap',
  'wordBreak',
] as const;

/**
 * The top of the visual row the caret at `position` sits on in the text box, measured in a hidden
 * copy of the box with the same width and text styles.
 */
function rowTop(box: HTMLTextAreaElement, position: number): number {
  const style = getComputedStyle(box);
  const mirror = document.createElement('div');
  for (const key of MIRRORED) mirror.style[key] = style[key];
  mirror.style.position = 'absolute';
  mirror.style.visibility = 'hidden';
  mirror.style.top = '0';
  mirror.style.left = '-9999px';
  mirror.style.whiteSpace = 'pre-wrap';
  mirror.style.width = `${box.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)}px`;
  mirror.textContent = box.value.slice(0, position);
  const caret = document.createElement('span');
  caret.textContent = box.value.slice(position) || '.';
  mirror.appendChild(caret);
  document.body.appendChild(mirror);
  const top = caret.offsetTop;
  mirror.remove();
  return top;
}

/**
 * Arrow-key recall in a text box, as in a shell: Up on the first visual row puts the next older
 * message into the box, Down on the last visual row the next newer one and, past the newest, the draft typed
 * before the first Up. An edit of a recalled message is dropped when moving on. The history is
 * taken at the first Up and kept until the box is back at the draft or `reset` is called.
 */
export function useHistoryRecall(history: string[], setText: (text: string) => void) {
  const position = useRef(-1);
  const draft = useRef('');
  const shown = useRef<string[]>([]);

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    const up = event.key === 'ArrowUp';
    if (!up && event.key !== 'ArrowDown') return;
    if (event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.nativeEvent.isComposing) return;
    const box = event.currentTarget;
    const { value, selectionStart, selectionEnd } = box;
    const onEdge = up
      ? rowTop(box, selectionStart) === rowTop(box, 0)
      : rowTop(box, selectionEnd) === rowTop(box, value.length);
    if (!onEdge) return;
    if (position.current === -1) {
      if (!up) return;
      shown.current = history;
      draft.current = value;
    }
    const next = position.current + (up ? 1 : -1);
    if (next >= shown.current.length) return;
    event.preventDefault();
    position.current = next;
    const recalled = next === -1 ? draft.current : shown.current[next];
    flushSync(() => setText(recalled));
    box.setSelectionRange(recalled.length, recalled.length);
  };

  const reset = () => {
    position.current = -1;
  };

  return { onKeyDown, reset };
}

/**
 * The phone's history button: a list of the newest earlier messages, each cut to two lines; a
 * tap on one hands its full text to `onPick` and closes the list.
 */
export function HistoryButton({
  history,
  disabled,
  size,
  onPick,
}: {
  history: string[];
  disabled: boolean;
  size?: ButtonProps['size'];
  onPick: (text: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const list = (
    <Flex vertical gap={2} role="listbox" aria-label="Sent messages" className="flotilla-history">
      {history.slice(0, LISTED).map((text, index) => (
        <Button
          key={index}
          type="text"
          block
          role="option"
          aria-selected={false}
          className="flotilla-history-option"
          onClick={() => {
            setOpen(false);
            onPick(text);
          }}
        >
          <span className="flotilla-history-text">{text}</span>
        </Button>
      ))}
    </Flex>
  );
  return (
    <Popover
      trigger="click"
      placement="top"
      arrow={false}
      open={open}
      onOpenChange={setOpen}
      content={list}
      destroyOnHidden
    >
      <Button
        size={size}
        shape="circle"
        icon={<HistoryOutlined />}
        aria-label="Earlier messages"
        title="Earlier messages"
        disabled={disabled}
      />
    </Popover>
  );
}
