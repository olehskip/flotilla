import { secretRequestFromAlert, type UserAlert } from '../notify/model';
import type { ChatItem, SecretRequest } from './chat';

/** How the page's form joins the labels of a multi answer (QuestionForm's `answerText`). */
const JOIN = ', ';

/**
 * Which options an answer picked, and its free text when it matches none (ask-user-in-chat D16).
 * A list answer is matched entry by entry; a string answer of a multi question is first matched
 * whole, then split at ", " with the longest runs of parts that make an option taken first. Parts
 * that make no option are the free text, joined by ", ". `picked` is in option order.
 */
export function answerMarks(
  options: string[] | null,
  multi: boolean,
  answer: string | string[] | null,
): { picked: string[]; other: string | null } {
  if (answer === null) return { picked: [], other: null };
  const labels = options ?? [];
  const known = new Set(labels);
  let chosen: string[];
  let rest: string[];
  if (Array.isArray(answer)) {
    chosen = answer.filter((entry) => known.has(entry));
    rest = answer.filter((entry) => !known.has(entry));
  } else if (known.has(answer)) {
    chosen = [answer];
    rest = [];
  } else if (!multi) {
    chosen = [];
    rest = [answer];
  } else {
    ({ chosen, rest } = splitAnswer(answer, known));
  }
  const picked = labels.filter((label) => chosen.includes(label));
  const other = rest.join(JOIN).trim();
  return { picked, other: other ? other : null };
}

/** A multi answer the form joined with ", ", split back into the options it names and the rest. */
function splitAnswer(answer: string, known: Set<string>): { chosen: string[]; rest: string[] } {
  const parts = answer.split(JOIN);
  const chosen: string[] = [];
  const rest: string[] = [];
  let at = 0;
  while (at < parts.length) {
    let end = parts.length;
    while (end > at && !known.has(parts.slice(at, end).join(JOIN))) end -= 1;
    if (end > at) {
      chosen.push(parts.slice(at, end).join(JOIN));
      at = end;
    } else {
      rest.push(parts[at]);
      at += 1;
    }
  }
  return { chosen, rest };
}

/**
 * Open questions of this session whose ask_user call is not among the items (they keep the bottom
 * card, D19): today's filter, newest first, without those the chat shows in place.
 */
export function unplacedQuestions(
  alerts: UserAlert[],
  name: string,
  items: ChatItem[],
): UserAlert[] {
  const placed = new Set<string>();
  for (const item of items) {
    if (item.kind === 'tool' && item.user_question?.id) placed.add(item.user_question.id);
  }
  return alerts
    .filter(
      (alert) =>
        alert.kind === 'question' &&
        !alert.resolved &&
        alert.session === name &&
        alert.data.question_id &&
        alert.questions.length &&
        !placed.has(alert.data.question_id),
    )
    .reverse();
}

/**
 * Pending secret requests of this session whose `request_secret` call is not among the items
 * (shown below the chat like unplaced ask_user questions).
 */
export function unplacedSecretRequests(
  alerts: UserAlert[],
  name: string,
  items: ChatItem[],
): SecretRequest[] {
  const placed = new Set<string>();
  for (const item of items) {
    if (item.kind === 'tool' && item.secret_request?.id) placed.add(item.secret_request.id);
  }
  const result: SecretRequest[] = [];
  for (let i = alerts.length - 1; i >= 0; i -= 1) {
    const alert = alerts[i];
    if (alert.kind !== 'secret_request' || alert.resolved || alert.session !== name) continue;
    const req = secretRequestFromAlert(alert);
    if (!req || req.state !== 'pending' || placed.has(req.id)) continue;
    result.push(req);
  }
  return result;
}
