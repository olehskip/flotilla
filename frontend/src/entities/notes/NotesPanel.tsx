import { editorControls, itemActions } from './editor';
import { HolderOutlined } from '@ant-design/icons';
import { Card, Checkbox, Collapse, Empty, Flex, Input } from 'antd';
import { useAction, useConfirmAction } from '#board-ui';
import { useRef, useState, type DragEvent } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { collapseTitle, type CollapseControl } from '../../ui/CollapseArrow';
import { MarkdownText } from '../../ui/MarkdownText';
import { noteTime, noteTimes, notesCount, type Note, type NoteOwner } from './model';
import * as ops from './operations';

export type NoteEdits = Partial<Record<string, string>>;
type State<T> = readonly [T, React.Dispatch<React.SetStateAction<T>>];
type Props = {
  owner: NoteOwner;
  notes: Note[];
  refresh: () => Promise<unknown>;
  strip?: { open: boolean; onOpen: (open: boolean) => void };
  collapse?: CollapseControl;
  draft?: State<string>;
  edits?: State<NoteEdits>;
};

type Drop = { id: string; place: 'before' | 'after' };

/** Keep the move relative to the full list even while completed notes are hidden. */
function useNoteDrag({ notes, refresh }: Props, act: ReturnType<typeof useAction>) {
  const [drop, setDrop] = useState<Drop | null>(null);
  const dragged = useRef<string | null>(null);
  function onDragEnd() {
    dragged.current = null;
    setDrop(null);
  }
  function onDrop(event: DragEvent) {
    event.preventDefault();
    const id = dragged.current;
    onDragEnd();
    if (!id || !drop) return;
    const index = notes.findIndex((item) => item.id === id);
    if (index < 0) return;
    const rest = notes.filter((item) => item.id !== id);
    const target = rest.findIndex((item) => item.id === drop.id);
    const before = drop.place === 'before' ? drop.id : (rest[target + 1]?.id ?? null);
    if (before !== (notes[index + 1]?.id ?? null))
      void ops.change(act, notes[index], { before }, refresh);
  }
  return (id: string) => ({
    row: {
      className: 'flotilla-note' + (drop?.id === id ? ` flotilla-note-drop-${drop.place}` : ''),
      onDrop,
      onDragOver(event: DragEvent) {
        if (!dragged.current || dragged.current === id) return;
        event.preventDefault();
        const { top, height } = event.currentTarget.getBoundingClientRect();
        const place = event.clientY < top + height / 2 ? 'before' : 'after';
        if (drop?.id !== id || drop.place !== place) setDrop({ id, place });
      },
    },
    handle: {
      className: 'flotilla-note-handle',
      title: 'Drag to reorder',
      onDragEnd,
      onDragStart({ dataTransfer, currentTarget }: DragEvent) {
        dragged.current = id;
        dataTransfer.effectAllowed = 'move';
        dataTransfer.setData('text/plain', id);
        const row = currentTarget.closest('.flotilla-note');
        if (row) dataTransfer.setDragImage(row, 0, 0);
      },
    },
  });
}

export function NotesPanel(props: Props) {
  const { owner, notes, refresh, strip, collapse } = props;
  const act = useAction();
  const confirm = useConfirmAction();
  const drag = useNoteDrag(props, act);
  const localDraft = useState('');
  const localEdits = useState<NoteEdits>({});
  const [edits, setEdits] = props.edits ?? localEdits;
  const [draft, setDraft] = props.draft ?? localDraft;
  const [hideDone, setHideDone] = useState(false);
  const shown = hideDone ? notes.filter((note) => !note.done) : notes;
  const edit = (id: string, text: string) => setEdits((prev) => ({ ...prev, [id]: text }));

  function editor(text: string, note?: Note) {
    const key = note ? ops.noteKey(note.id) : ops.addNoteKey(owner);
    const { field, onKeyDown, submit, render } = editorControls(
      act,
      key,
      text,
      save,
      note ? finish : undefined,
    );
    function finish() {
      if (!note) return setDraft((current) => (current === text ? '' : current));
      setEdits((current) => {
        if (current[note.id] !== text) return current;
        const next = { ...current };
        delete next[note.id];
        return next;
      });
    }
    async function save() {
      if (submit.disabled || act.pending(key)) return;
      const outcome = await (note
        ? ops.change(act, note, { text }, refresh)
        : ops.add(act, owner, text, refresh));
      if (outcome.status === 'ok') finish();
    }
    const label = note
      ? { 'aria-label': `Text of note ${ops.noteLabel(note)}`, autoFocus: true }
      : { 'aria-label': 'New note', placeholder: 'Add a note…' };
    const autoSize = { minRows: 1, maxRows: note ? 12 : 8 };
    const update = note ? (value: string) => edit(note.id, value) : setDraft;
    const input = (
      <Input.TextArea
        {...label}
        {...field(text, update)}
        autoSize={autoSize}
        onKeyDown={onKeyDown}
      />
    );
    const fields = note ? (
      input
    ) : (
      <HoverTooltip title="Enter adds, Shift+Enter new line">{input}</HoverTooltip>
    );
    const form = render(fields, 'Add note');
    return note ? (
      <Flex vertical gap={4}>
        {form}
      </Flex>
    ) : (
      form
    );
  }

  function row(note: Note) {
    const { id, done, text } = note;
    const value = edits[id];
    const editing = value !== undefined;
    const label = ops.noteLabel(note);
    const handlers = drag(id);
    const disabled = act.pending(ops.noteKey(id)) && !editing;
    const toggle = (done: boolean) => void ops.change(act, note, { done }, refresh);
    const checkbox = { checked: done, disabled, 'aria-label': `Done: ${label}` };
    const remove = () => void ops.remove(confirm, note, refresh);
    const loading = confirm.pending(ops.deleteNoteKey(id));
    return (
      <div role="listitem" key={id}>
        <div {...handlers.row} data-note={id}>
          <span draggable={!editing} {...handlers.handle}>
            <HolderOutlined aria-hidden />
          </span>
          <Checkbox {...checkbox} onChange={({ target }) => toggle(target.checked)} />
          <div className={done ? 'flotilla-note-text flotilla-note-done' : 'flotilla-note-text'}>
            {editing ? editor(value, note) : <MarkdownText text={text} />}
          </div>
          {!editing && (
            <Flex gap={2} align="center">
              <span className="pk-text-secondary" title={noteTimes(note)}>
                {noteTime(note.ts)}
              </span>
              {itemActions('note', label, () => edit(id, text), remove, loading)}
            </Flex>
          )}
        </div>
      </div>
    );
  }

  const title = (
    <Flex gap={8} align="baseline">
      <span>Notes</span>
      <span className="pk-text-secondary" title="open/total">
        {notesCount(notes)}
      </span>
    </Flex>
  );
  const filter = (
    <Checkbox checked={hideDone} onChange={({ target }) => setHideDone(target.checked)}>
      Hide done
    </Checkbox>
  );
  const body = (
    <Flex vertical gap={8}>
      {shown.length ? (
        <div role="list" aria-label="Notes" key={ops.ownerKey(owner)}>
          {shown.map(row)}
        </div>
      ) : notes.length ? (
        <span className="pk-text-secondary">All notes are done.</span>
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No notes yet" />
      )}
      {editor(draft)}
    </Flex>
  );
  if (strip) {
    const extra = strip.open && <span onClick={(event) => event.stopPropagation()}>{filter}</span>;
    const items = [{ key: 'notes', label: title, extra, children: body }];
    const activeKey = strip.open ? ['notes'] : [];
    const onChange = (keys: string[]) => strip.onOpen(keys.includes('notes'));
    return <Collapse size="small" activeKey={activeKey} onChange={onChange} items={items} />;
  }
  const collapsed = collapse?.collapsed;
  return (
    <Card
      size="small"
      title={collapseTitle(title, collapse, 'Notes')}
      extra={!collapsed && filter}
      styles={collapsed ? { body: { display: 'none' } } : undefined}
    >
      {!collapsed && body}
    </Card>
  );
}
