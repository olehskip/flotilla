import { client, json, itemAction, postItem } from '../../api/client';

/** A checklist item of a workspace or a session (spec K1, K4). */
export type Note = {
  id: string;
  text: string;
  done: boolean;
  ts: string;
  /** The last change, or null when never changed. */
  updated_ts: string | null;
  /** When it was ticked, or null while it is not done. */
  done_ts: string | null;
};

/** Whose list a note belongs to. */
export type NoteOwner = { workspace: string } | { session: string };

/** Add a note at the end of its owner's list (spec K1). */
export const addNote = (owner: NoteOwner, text: string, signal: AbortSignal) =>
  json<{ id: string }>(client.POST('/api/notes', { body: { ...owner, text }, signal }));

/** Change a note's text or done, or move it before another note (null: to the end). */
export const updateNote = postItem<{ text?: string; done?: boolean; before?: string | null }, Note>(
  '/api/notes/{note_id}',
);

export const deleteNote = itemAction('/api/notes/{note_id}/delete');

/** `open/total`, for example `2/5` (spec K3). */
export function notesCount(notes: Note[]): string {
  return `${notes.filter((note) => !note.done).length}/${notes.length}`;
}

const TIME = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit' });
const DAY = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric' });
const FULL = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short' });

/** A note's time in the browser's zone: `14:05` today, `Nov 14 14:05` on another day (spec K4). */
export function noteTime(ts: string): string {
  const date = new Date(ts);
  const today = new Date().toDateString() === date.toDateString();
  return today ? TIME.format(date) : `${DAY.format(date)} ${TIME.format(date)}`;
}

/** The hover text of a note's time: created, and edited and done when they happened. */
export function noteTimes(note: Note): string {
  return [
    `Created ${FULL.format(new Date(note.ts))}`,
    note.updated_ts && `Edited ${FULL.format(new Date(note.updated_ts))}`,
    note.done_ts && `Done ${FULL.format(new Date(note.done_ts))}`,
  ]
    .filter(Boolean)
    .join('\n');
}
