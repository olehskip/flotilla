import { PauseOutlined } from '@ant-design/icons';
import * as Ant from 'antd';
import type { TextAreaRef } from 'antd/es/input/TextArea';
import * as Board from '#board-ui';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { useBoard } from '../board';
import * as Model from '../model';
import * as Mentions from '../mentions';
import { MentionMenu } from '../MentionMenu';
import * as Quotes from '../quotes';
import { interrupt, interruptKey, send, sendKey } from '../operations';
import * as Attachments from '../attachments';
import { ComposerBox } from '../ComposerBox';
import { HistoryButton, messageHistory, useHistoryRecall } from '../messageHistory';
import { WorkingLine } from '../WorkingLine';
import { useStableCallback } from '../../../ui/useStableCallback';
import { useNarrow } from '../../../ui/useNarrow';
import { useTouchTyping } from '../../../ui/useTouchTyping';
import { useDraftSync } from './useDraftSync';
import { usePress, watchPointers } from './usePress';

function DraftWait({
  name,
  held,
  focused,
}: {
  name: string;
  held: NonNullable<Model.SessionRow['draft_wait_held']>;
  focused: boolean;
}) {
  const { refresh } = useBoard();
  const act = Board.useAction();
  const key = `deliver-held:${name}`;
  const seconds = Math.max(0, Math.ceil((Date.parse(held.release_at) - Board.useNow()) / 1000));
  const deliver = () =>
    act.run(key, (signal) => Model.deliverHeld(name, {}, signal), {
      name: 'Deliver held messages',
      target: name,
      success: null,
      refresh,
    });
  return (
    <Ant.Flex vertical gap={2}>
      <Ant.Flex align="center" gap={8} wrap>
        <Ant.Tag color="gold">Waiting on you</Ant.Tag>
        <Ant.Typography.Text>
          {held.count} incoming {held.count === 1 ? 'message' : 'messages'} held while you type
        </Ant.Typography.Text>
        <Ant.Typography.Text>Auto-delivery in {seconds}s</Ant.Typography.Text>
        <Ant.Button
          size="small"
          loading={act.pending(key)}
          onMouseDown={(event) => {
            // Blurring the composer can move the button before the tap generates a click.
            if (focused && event.button === 0) event.preventDefault();
          }}
          onClick={deliver}
        >
          Deliver now
        </Ant.Button>
      </Ant.Flex>
      <Ant.Typography.Text type="secondary" style={{ overflowWrap: 'anywhere' }}>
        {held.previews
          .slice(0, 4)
          .map(({ kind, sender, id }) => [kind, sender ?? id].filter(Boolean).join(' '))
          .join(' · ')}
      </Ant.Typography.Text>
    </Ant.Flex>
  );
}

export type ComposerHandle = {
  insertQuote: (input: Quotes.QuoteInput) => void;
};
export function composerBlocker(session: Model.SessionRow): string | null {
  if (!session.running && !session.reloading && !session.hibernated && !session.waking) {
    return `${session.name} is not running`;
  }
  return null;
}
const selectionOf = (area: HTMLTextAreaElement) => ({
  start: area.selectionStart,
  end: area.selectionEnd,
});
const inMenu = (target: EventTarget | null) =>
  target instanceof Element && !!target.closest('.flotilla-mention-menu');
const MAX_MENTION_ROWS = 12;

export function useComposerInput(
  key: string,
  handleRef: React.RefObject<ComposerHandle | null> | undefined,
  blocker: string | null,
  value: string,
  edit: (text: string) => void,
  beforeInsert?: (history: boolean) => void,
) {
  const act = Board.useAction();
  const touch = useTouchTyping();
  const narrow = useNarrow();
  const [caret, setCaret] = useState(0);
  const textBox = useRef<TextAreaRef>(null);
  const textArea = useCallback(() => textBox.current?.resizableTextArea?.textArea, []);
  const selectionRef = useRef<ReturnType<typeof selectionOf> | null>(null);
  const sends = useRef(0);
  const [lastKey, setLastKey] = useState(key);
  function rememberSelection(area = textArea()) {
    if (!area) return;
    selectionRef.current = selectionOf(area);
    setCaret(selectionRef.current.end);
  }
  const syncSelection = () => rememberSelection();
  function insert({ text, caret }: { text: string; caret: number }, history = false) {
    selectionRef.current = { start: caret, end: caret };
    setCaret(caret);
    beforeInsert?.(history);
    flushSync(() => edit(text));
    const area = textArea();
    if (history || !area) return textBox.current?.focus({ cursor: 'end' });
    area.focus();
    area.setSelectionRange(caret, caret);
  }
  React.useImperativeHandle(handleRef, () => ({
    insertQuote(input: Quotes.QuoteInput) {
      if (blocker) return;
      const formatted = Quotes.formatQuote(input);
      if (!formatted) return;
      const area = textArea();
      const { start, end } =
        area && document.activeElement === area
          ? selectionOf(area)
          : (selectionRef.current ?? { start: value.length, end: value.length });
      insert(Quotes.insertQuoteAt(value, start, end, formatted));
    },
  }));

  function beginSend() {
    const next = `${key}:${++sends.current}`;
    act.clearError(lastKey);
    setLastKey(next);
    selectionRef.current = null;
    setCaret(0);
    return next;
  }
  const input = {
    value,
    disabled: !!blocker,
    onChange: (event: React.ChangeEvent<HTMLTextAreaElement>) => {
      rememberSelection(event.target);
      edit(event.target.value);
      act.clearError(lastKey);
    },
    onSelect: syncSelection,
    onKeyUp: syncSelection,
    onClick: syncSelection,
    onBlur: syncSelection,
  };
  const field = { input, insert, textArea, textBox, selectionRef, caret };
  return { ...field, act, touch, narrow, beginSend, error: act.error(lastKey) };
}

export const ChatComposer = React.memo(function ChatComposer(props: {
  session: Model.SessionRow;
  queue: Model.QueueItem[] | null;
  refreshChat: () => Promise<unknown>;
  refreshAfterSend: () => Promise<unknown>;
  onWorking?: () => void;
  onSendStart?: (entry: { id: string; text: string; images: number }) => void;
  onSendEnd?: (id: string, sendId?: string) => void;
  handleRef?: React.RefObject<ComposerHandle | null>;
}) {
  const {
    session,
    queue,
    refreshChat,
    refreshAfterSend,
    onWorking,
    onSendStart,
    onSendEnd,
    handleRef,
  } = props;
  const { name } = session;
  const { board, updateDraftLocal } = useBoard();
  const draft = useDraftSync(session, updateDraftLocal);
  const history = useMemo(() => messageHistory(queue ?? []), [queue]);
  const recall = useHistoryRecall(history, draft.onEdit);
  const attachments = Attachments.useAttachments();
  const [dropping, setDropping] = useState(false);
  const blocker = composerBlocker(session);
  const [focused, setFocused] = useState(false);
  const composer = useComposerInput(
    sendKey(name),
    handleRef,
    blocker,
    draft.text,
    draft.onEdit,
    (history) => {
      if (!history) setFocused(true);
      recall.reset();
    },
  );
  const { input, textArea, insert, act, touch, narrow, selectionRef } = composer;
  const error = composer.error ?? attachments.refused ?? draft.error;
  const takesImages = Model.can(session, 'images');
  const canSubagents = Model.can(session, 'subagents') || Model.can(session, 'delegates');
  const confirm = Board.useConfirmAction();
  // Interrupt goes with the working line: while the turn runs or waits for the user.
  const interruptible =
    session.running &&
    !session.waking &&
    !session.reloading &&
    Model.can(session, 'interrupt') &&
    (session.status === 'busy' || session.status === 'waiting');
  const next = useMemo(() => (queue ? Model.nextInLine(queue) : null), [queue]);
  const [dismissedStart, setDismissedStart] = useState<number | null>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const [subagents, setSubagents] = useState<Model.Subagent[]>([]);
  const menuPress = usePress(150);
  useEffect(() => {
    selectionRef.current = null;
    setDismissedStart(null);
    setSubagents([]);
  }, [session.id, session.name, selectionRef]);
  const rawMention =
    !blocker && focused ? Mentions.findMentionQuery(draft.text, composer.caret) : null;
  if (dismissedStart !== null && rawMention?.start !== dismissedStart) setDismissedStart(null);
  const mentionMatch = rawMention?.start === dismissedStart ? null : rawMention;
  const mentionOpen = mentionMatch !== null;
  useEffect(() => {
    if (!mentionOpen || !canSubagents) return;
    const controller = new AbortController();
    void Model.fetchSubagents(name, controller.signal)
      .catch(() => [])
      .then((list) => {
        if (!controller.signal.aborted) setSubagents(list);
      });
    return () => controller.abort();
  }, [mentionOpen, canSubagents, name]);
  const rows = board.data?.sessions;
  const available = useMemo(() => {
    if (!mentionOpen) return [];
    const inputs = Object.entries(rows ?? {}).map(([name, row]) => ({ ...row, name }));
    return Mentions.buildMentionCandidates(name, inputs, subagents);
  }, [mentionOpen, name, rows, subagents]);
  const candidates = mentionMatch
    ? Mentions.filterMentionCandidates(available, mentionMatch.query).slice(0, MAX_MENTION_ROWS)
    : [];
  const showMentionMenu = candidates.length > 0;
  const mentionKey = mentionMatch ? `${mentionMatch.start}:${mentionMatch.query}` : '';
  const [prevMentionKey, setPrevMentionKey] = useState(mentionKey);
  if (mentionKey !== prevMentionKey) {
    setPrevMentionKey(mentionKey);
    setActiveIndex(0);
  }
  const safeIndex = Math.max(0, Math.min(activeIndex, candidates.length - 1));
  const blur = useStableCallback(() => {
    setFocused(false);
    draft.onBlur();
  });
  useEffect(() => {
    if (!showMentionMenu) return;
    const outside = ({ target }: Event) => {
      if (target !== textArea() && !inMenu(target)) finish();
    };
    function finish() {
      menuPress.set(false);
      if (document.activeElement !== textArea()) blur();
    }
    return watchPointers(({ target }) => {
      if (!menuPress.held.current) return;
      if (inMenu(target)) menuPress.later();
      else finish();
    }, outside);
  }, [showMentionMenu, menuPress, blur, textArea]);
  function pickMention(candidate: Mentions.MentionCandidate) {
    if (!mentionMatch) return;
    const next = Mentions.applyMention(draft.text, mentionMatch, candidate);
    const match = Mentions.findMentionQuery(next.text, next.caret);
    setDismissedStart(match?.start === mentionMatch.start ? mentionMatch.start : null);
    insert(next);
  }
  const canSend =
    !attachments.checking && !blocker && (!!draft.text.trim() || attachments.items.length > 0);
  const submit = async () => {
    if (!canSend) return;
    const sent = draft.text;
    const key = composer.beginSend();
    setDismissedStart(null);
    const submission = draft.prepareSubmit();
    recall.reset();
    const images = attachments.take();
    const giveBack = () => {
      submission.restoreOnFailure(sent);
      attachments.restore(images);
    };
    let sendId: string | undefined;
    onSendStart?.({ id: key, text: sent, images: images.length });
    try {
      const version = await submission.version;
      let uploads: Model.Upload[] = [];
      if (images.length) {
        const uploaded = await act.run(
          key,
          (signal) => Attachments.uploadAll(name, images, signal),
          {
            name: 'Upload images for',
            target: name,
            timeoutMs: 120_000,
            success: null,
            inlineError: true,
          },
        );
        if (uploaded.status !== 'ok') return giveBack();
        uploads = uploaded.value;
      }
      const prompt = Attachments.withImageLines(sent, uploads);
      const outcome = await send(act, name, prompt, refreshAfterSend, key, null, version);
      if (outcome.status !== 'ok') return giveBack();
      sendId = outcome.value.id;
      submission.markSent();
    } finally {
      onSendEnd?.(key, sendId);
    }
  };
  const composerClass = 'flotilla-chat-column flotilla-chat-composer';
  const working = useMemo(
    () => <WorkingLine session={session} onOpen={onWorking} />,
    [session, onWorking],
  );
  const { disabled } = input;
  const recipient = session.hibernated ? `wake ${name}` : name;
  const placeholder =
    blocker ??
    (session.waking
      ? `Waking ${name}…`
      : touch || narrow
        ? `Type to ${recipient}${session.hibernated ? '…' : ''}`
        : `Type to ${recipient}: Enter sends, Shift+Enter starts a new line`);
  const onKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    const { key, shiftKey } = event;
    const { isComposing } = event.nativeEvent;
    const enter = key === 'Enter' && !shiftKey;
    if (showMentionMenu && !isComposing) {
      if (key === 'ArrowDown' || key === 'ArrowUp') {
        event.preventDefault();
        const count = candidates.length;
        const delta = key === 'ArrowDown' ? 1 : -1;
        setActiveIndex((i) => (i + delta + count) % count);
        return;
      }
      if (enter || key === 'Tab') {
        event.preventDefault();
        return pickMention(candidates[safeIndex]);
      }
      if (key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        if (mentionMatch) setDismissedStart(mentionMatch.start);
        return;
      }
    }
    recall.onKeyDown(event);
    if (!enter || isComposing || touch) return;
    event.preventDefault();
    void submit();
  };
  return (
    <div
      data-main-composer
      className={dropping ? `${composerClass} flotilla-composer-drop` : composerClass}
      onDragOver={(event) => {
        if (blocker || !takesImages || !event.dataTransfer.types.includes('Files')) return;
        event.preventDefault();
        setDropping(true);
      }}
      onDragLeave={() => setDropping(false)}
      onDrop={(event) => {
        setDropping(false);
        if (blocker || !takesImages || !event.dataTransfer.files.length) return;
        event.preventDefault();
        attachments.add(event.dataTransfer.files);
      }}
    >
      {session.draft_wait_held && (
        <DraftWait name={name} held={session.draft_wait_held} focused={focused} />
      )}
      {blocker ? (
        <Ant.Typography.Text type="secondary">{blocker}: the text box is off.</Ant.Typography.Text>
      ) : session.waking ? (
        <Ant.Flex gap={8} align="center" role="status">
          <Ant.Spin size="small" />
          <Ant.Typography.Text>Waking {name}…</Ant.Typography.Text>
        </Ant.Flex>
      ) : session.hibernated ? (
        <Ant.Typography.Text type="secondary">
          Sleeping — send a message to wake {name}
        </Ant.Typography.Text>
      ) : narrow ? (
        <div className="flotilla-phone-working">{working}</div>
      ) : (
        working
      )}
      <Attachments.AttachmentChips items={attachments.items} onRemove={attachments.remove} />
      {showMentionMenu && (
        <MentionMenu
          candidates={candidates}
          activeIndex={safeIndex}
          currentParent={session.parent}
          onSelect={pickMention}
          onHover={setActiveIndex}
          onPointerInsideChange={(inside) => (inside ? menuPress.set(true) : menuPress.later())}
        />
      )}
      <ComposerBox
        input={{
          'aria-label': `Text for ${name}`,
          placeholder,
          ...input,
          onFocus: () => {
            setFocused(true);
            input.onSelect();
            draft.onFocus();
          },
          onBlur: (event) => {
            input.onSelect();
            if (menuPress.held.current || inMenu(event.relatedTarget)) return;
            blur();
          },
          onKeyDown,
          onPaste: (event) => {
            if (!takesImages) return;
            const pasted = [...event.clipboardData.files].filter((file) =>
              file.type.startsWith('image/'),
            );
            if (!pasted.length) return;
            event.preventDefault();
            attachments.add(pasted);
          },
        }}
        inputRef={composer.textBox}
        start={(size) => (
          <>
            {takesImages && (
              <Attachments.AttachButton disabled={disabled} onFiles={attachments.add} size={size} />
            )}
            {touch && !draft.text && history.length > 0 && (
              <HistoryButton
                history={history}
                disabled={disabled}
                size={size}
                onPick={(text) => insert({ text, caret: text.length }, true)}
              />
            )}
          </>
        )}
        end={(size) =>
          interruptible && (
            <Ant.Button
              shape="circle"
              size={size}
              icon={<PauseOutlined />}
              aria-label={`Interrupt ${name}`}
              title={
                next
                  ? `Stop the turn; next in line: ${Model.queuedInputLabel(next)}`
                  : 'Interrupt the current turn'
              }
              loading={confirm.pending(interruptKey(name))}
              onClick={() => void interrupt(confirm, session, refreshChat)}
            />
          )
        }
        sendLabel={`Send to ${name}`}
        canSend={canSend}
        onSend={() => void submit()}
      />
      {error && <Ant.Typography.Text type="danger">{error}</Ant.Typography.Text>}
    </div>
  );
});
