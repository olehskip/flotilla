import type { useAction, useConfirmAction } from '#board-ui';
import { addNote, deleteNote, updateNote, type Note, type NoteOwner } from './model';

type Confirm = ReturnType<typeof useConfirmAction>;
type Act = ReturnType<typeof useAction>;
type Refresh = () => Promise<unknown>;

export const ownerKey = (owner: NoteOwner) =>
  'workspace' in owner ? `workspace:${owner.workspace}` : `session:${owner.session}`;
export const addNoteKey = (owner: NoteOwner) => `add-note:${ownerKey(owner)}`;
export const noteKey = (id: string) => `note:${id}`;
export const deleteNoteKey = (id: string) => `delete-note:${id}`;

/** The first line of a note, to name it in messages. */
export const noteLabel = (note: Pick<Note, 'text'>) => {
  const line = note.text.split('\n')[0];
  return line.length > 60 ? `${line.slice(0, 60)}…` : line;
};

/** Add a note at the end of the list; the input shows a refusal and keeps the text. */
export function add(act: Act, owner: NoteOwner, text: string, refresh: Refresh) {
  return act.run(addNoteKey(owner), (signal) => addNote(owner, text, signal), {
    name: 'Add note',
    success: null,
    timeoutMs: 15_000,
    refresh,
    inlineError: true,
  });
}

/**
 * Change a note: its text (the editor shows a refusal), its done mark or its place. A refusal
 * of a tick or a move shows as a message.
 */
export function change(
  act: Act,
  note: Note,
  update: { text?: string; done?: boolean; before?: string | null },
  refresh: Refresh,
) {
  return act.run(noteKey(note.id), (signal) => updateNote(note.id, update, signal), {
    name: update.text !== undefined ? 'Edit note' : 'Change note',
    target: noteLabel(note),
    success: null,
    timeoutMs: 15_000,
    refresh,
    inlineError: update.text !== undefined,
  });
}

/** Delete a note, confirmed: it cannot be brought back from the page. */
export function remove(confirm: Confirm, note: Note, refresh: Refresh) {
  return confirm.run({
    key: deleteNoteKey(note.id),
    title: 'Delete this note?',
    effect: <p>The note “{noteLabel(note)}” is removed from its list. This cannot be undone.</p>,
    okText: 'Delete note',
    name: 'Delete note',
    target: noteLabel(note),
    danger: true,
    action: (signal) => deleteNote(note.id, signal),
    timeoutMs: 15_000,
    success: null,
    refresh,
  });
}
