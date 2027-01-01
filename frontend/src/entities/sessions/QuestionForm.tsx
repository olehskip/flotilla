import { QuestionCircleOutlined } from '@ant-design/icons';
import { Button, Card, Checkbox, Flex, Input, Radio, Tag, Typography } from 'antd';
import { formatTimestamp, useAction } from '#board-ui';
import { createContext, useCallback, useEffect, useState } from 'react';
import * as answers from './answerDrafts';
import type { Draft } from './answerDrafts';
import { useOptionalNotify, type QuestionOutcome } from '../notify/NotifyProvider';
import { dismissUserQuestion } from '../notify/model';
import type { AskQuestion } from './chat';
import { answerQuestion } from './model';

export type QuestionTarget = {
  name: string;
  answerable: boolean;
  refresh?: () => Promise<unknown>;
};

export const QuestionContext = createContext<QuestionTarget | null>(null);
export const answerKey = (name: string, id: string) => `answer:${name}:${id}`;
const OTHER = '\u0000other';
const emptyDraft = (question: AskQuestion): Draft => ({
  picked: question.options.length ? [] : [OTHER],
  other: '',
});

function answerText(question: AskQuestion, draft: Draft): string {
  const labels = draft.picked
    .map((value) => (value === OTHER ? draft.other.trim() : value))
    .filter(Boolean);
  return question.multiSelect ? labels.join(', ') : (labels[0] ?? '');
}

type Fields = {
  question: AskQuestion;
  number?: number;
  draft?: Draft;
  onDraft: (draft: Draft) => void;
  disabled: boolean;
};

function QuestionFields({ question, number, draft, onDraft, disabled }: Fields) {
  const { options, header, multiSelect, isSecret } = question;
  const title = (
    <Flex gap={8} align="baseline" wrap>
      {number !== undefined && <strong>{number}.</strong>}
      {header && <Tag>{header}</Tag>}
      <strong>{question.question}</strong>
      {multiSelect && <span className="pk-text-secondary">choose any</span>}
    </Flex>
  );
  const Choice = multiSelect ? Checkbox : Radio;
  const allowOther = question.allowOther !== false;
  const option = (value: string, label: React.ReactNode) => (
    <Choice key={value} value={value}>
      {label}
    </Choice>
  );
  const labels = options.map(({ label, description }) => {
    const text = (
      <Flex key={label} vertical>
        <span>{label}</span>
        {description && <span className="pk-text-secondary">{description}</span>}
      </Flex>
    );
    return draft ? option(label, text) : text;
  });
  if (draft && allowOther) labels.push(option(OTHER, 'Other'));
  const choices = (
    <Flex vertical gap={4} style={draft ? undefined : { paddingLeft: 16 }}>
      {labels}
    </Flex>
  );
  if (!draft)
    return (
      <Flex vertical gap={2}>
        {title}
        {choices}
      </Flex>
    );
  const pick = (picked: string[]) => onDraft({ ...draft, picked });
  const group = { 'aria-label': question.question, disabled, children: choices };
  const input = {
    'aria-label': `Other answer to: ${question.question}`,
    placeholder: 'Your answer',
    value: draft.other,
    disabled,
    onChange: ({ target }: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
      onDraft({ ...draft, other: target.value }),
  };
  return (
    <Flex vertical gap={6} data-question-fields>
      {title}
      {options.length > 0 &&
        (multiSelect ? (
          <Checkbox.Group {...group} value={draft.picked} onChange={pick} />
        ) : (
          <Radio.Group
            {...group}
            value={draft.picked[0]}
            onChange={(event) => pick([event.target.value])}
          />
        ))}
      {(!options.length || (allowOther && draft.picked.includes(OTHER))) &&
        (isSecret === true ? (
          <Input.Password {...input} />
        ) : (
          <Input.TextArea {...input} autoSize={{ minRows: 1, maxRows: 6 }} />
        ))}
    </Flex>
  );
}

type QuestionProps = Pick<QuestionTarget, 'name' | 'answerable'> & {
  id: string;
  questions: AskQuestion[];
  answer: string | null;
  dead?: boolean;
  dismissible?: boolean;
  dismissedTs?: string | null;
  routedTo?: string | null;
  escalatedTs?: string | null;
  escalatedReason?: string | null;
  onAnswer?: (texts: string[], signal: AbortSignal) => Promise<unknown>;
  onDone?: () => Promise<unknown> | void;
};

function directChoice(questions: AskQuestion[]) {
  const [first] = questions;
  return questions.length === 1 &&
    first.allowOther === false &&
    !first.multiSelect &&
    first.options.length &&
    first.options.every((option) => !option.description)
    ? first
    : null;
}

export function routingTag(manager?: string | null, escalated?: string | null) {
  return (
    manager && (
      <Tag color={escalated ? 'orange' : 'processing'}>
        {escalated ? 'escalated from' : 'routed to'} {manager}
      </Tag>
    )
  );
}

const keepFocus = (event: React.MouseEvent) => event.preventDefault();

export function QuestionForm(props: QuestionProps) {
  const { name, id, questions, answerable, answer, dead, dismissible, onAnswer, onDone } = props;
  const { routedTo, escalatedTs, escalatedReason, dismissedTs } = props;
  const act = useAction();
  const notify = useOptionalNotify();
  const key = answerKey(name, id);
  const dismissKey = `dismiss-question:${id}`;
  const answering = act.pending(key);
  const dismissing = act.pending(dismissKey);
  const error = act.error(key) ?? (dismissible ? act.error(dismissKey) : null);
  const [dismissedHere, setDismissedHere] = useState<string | null>(null);
  const dismissed = dismissedTs ?? dismissedHere;
  const store = answers.draftKey(name, id);
  // A single secret keeps the whole form out of session storage.
  const hasSecret = questions.some((question) => question.isSecret === true);
  const stored = answers.useAnswerDrafts(store);
  const [localDrafts, setLocalDrafts] = useState<Draft[] | null>(null);
  const [sentDrafts, setSentDrafts] = useState<Draft[] | null>(null);
  const [picking, setPicking] = useState<string | null>(null);
  const sent = sentDrafts !== null;
  const disabled = sent || answering || dismissing;
  const active = sentDrafts ?? (hasSecret ? localDrafts : stored);
  const drafts = questions.map((question, index) => active?.[index] ?? emptyDraft(question));
  const texts = questions.map((question, index) => answerText(question, drafts[index]));
  const open = texts.flatMap((text, index) => (text ? [] : [index + 1]));
  const choice = directChoice(questions);
  const clear = useCallback(() => {
    setLocalDrafts(null);
    if (!hasSecret) answers.clearAnswerDrafts(store);
  }, [hasSecret, store]);
  useEffect(() => setLocalDrafts(null), [store]);
  useEffect(() => {
    if (answer !== null || dismissed) clear();
  }, [answer, dismissed, clear]);

  function edit(index: number, draft: Draft) {
    act.clearError(key);
    act.clearError(dismissKey);
    if (hasSecret) setLocalDrafts(drafts.map((item, at) => (at === index ? draft : item)));
    else answers.setAnswerDraft(store, index, draft, drafts);
  }

  function recordOutcome(outcome: QuestionOutcome) {
    if (!notify) return;
    const ids = notify.alerts
      .filter(
        (alert) =>
          alert.kind === 'question' &&
          !alert.resolved &&
          alert.session === name &&
          (dismissible
            ? alert.data.question_id
            : alert.data.driver_question_id || alert.data.tool_use_id) === id,
      )
      .map((alert) => alert.id);
    if (ids.length) notify.recordAlertSeen(ids, outcome);
  }

  const action = {
    target: name,
    timeoutMs: 15_000,
    success: null,
    refresh: () => void onDone?.(),
    inlineError: true,
  };
  async function submit(label?: string) {
    const direct = label !== undefined;
    if ((direct && act.pending(key)) || act.pending(dismissKey)) return;
    act.clearError(direct ? key : dismissKey);
    if (direct) setPicking(label);
    const values = direct ? [label] : texts;
    const payload = Object.fromEntries(questions.map((q, i) => [q.question, values[i]]));
    const outcome = await act.run(
      key,
      (signal) => (onAnswer ? onAnswer(values, signal) : answerQuestion(name, id, payload, signal)),
      { ...action, name: 'Answer the question of' },
    );
    if (direct) setPicking(null);
    if (outcome.status === 'ok') {
      recordOutcome({
        resolution: { answer: hasSecret ? undefined : values.join('\n'), answered_via: 'user' },
      });
      setSentDrafts(direct ? [{ picked: [label], other: '' }] : drafts);
      clear();
    }
  }
  async function dismiss() {
    if (act.pending(key)) return;
    act.clearError(key);
    const outcome = await act.run(dismissKey, (signal) => dismissUserQuestion(id, signal), {
      ...action,
      name: 'Dismiss the question of',
    });
    if (outcome.status === 'ok') {
      recordOutcome({ dismissed_ts: outcome.value.dismissed_ts });
      setDismissedHere(outcome.value.dismissed_ts);
      clear();
    }
  }

  const closed = !!dismissed || answer !== null || dead;
  const editable = answerable && !closed;
  const heading = questions.length === 1 ? 'Asks' : `Asks ${questions.length} questions`;
  function badge() {
    if (dismissed) return <Tag>Dismissed</Tag>;
    if (answer !== null) return <Tag color="success">answered</Tag>;
    if (dead) return <Tag color="default">not answered (the session restarted)</Tag>;
    if (!routedTo || escalatedTs) return <Tag color="warning">waiting for you</Tag>;
  }
  const title = (
    <Flex gap={8} align="center" wrap>
      <QuestionCircleOutlined />
      {choice?.header ? <Tag>{choice.header}</Tag> : <span>{heading}</span>}
      {badge()}
      {(dismissed || !closed) && routingTag(routedTo, escalatedTs)}
    </Flex>
  );
  let notice = '';
  if (!closed && escalatedTs && (escalatedReason || routedTo)) {
    notice = escalatedReason
      ? `Escalated${routedTo ? ` from ${routedTo}` : ''}: ${escalatedReason}`
      : `Escalated from ${routedTo}.`;
  } else if (!closed && routedTo && !escalatedTs) {
    notice = `Routed to ${routedTo}.`;
    if (answerable) notice += ` You can still answer${dismissible ? ' or dismiss' : ''} directly.`;
  }
  const fields = questions.map((question, index) => (
    <QuestionFields
      key={index}
      question={question}
      number={editable && questions.length > 1 ? index + 1 : undefined}
      draft={editable ? drafts[index] : undefined}
      disabled={disabled}
      onDraft={(draft) => edit(index, draft)}
    />
  ));
  const expired = !dismissed && answer === null && dead;
  const status = dismissed
    ? formatTimestamp(dismissed)
    : answer !== null
      ? 'Answer'
      : dead
        ? 'The session moved on or restarted before this question was answered.'
        : "This session can't take an answer from the board now.";
  return (
    <Card size="small" title={title} className={expired ? 'flotilla-question-dead' : undefined}>
      <Flex vertical gap={editable ? 12 : 8}>
        {notice && <Typography.Text type="secondary">{notice}</Typography.Text>}
        {editable && choice ? <strong className="pk-break">{choice.question}</strong> : fields}
        {!editable ? (
          <>
            <span className="pk-text-secondary">{status}</span>
            {!dismissed && answer !== null && (
              <div className="flotilla-message-text pk-break">{answer}</div>
            )}
          </>
        ) : (
          <Flex gap={8} align="center" wrap>
            {choice ? (
              choice.options.map(({ optionId, label, kind }) => (
                <Button
                  key={optionId ?? label}
                  type={kind?.startsWith('allow') ? 'primary' : 'default'}
                  danger={kind?.startsWith('reject') ?? false}
                  disabled={disabled}
                  loading={answering && picking === label}
                  onClick={() => void submit(label)}
                >
                  {label}
                </Button>
              ))
            ) : (
              <>
                <Button
                  type="primary"
                  disabled={!!open.length || sent || dismissing}
                  loading={answering}
                  onMouseDown={keepFocus}
                  onClick={() => void submit()}
                >
                  Submit
                </Button>
                {dismissible && (
                  <Button
                    disabled={sent || answering}
                    loading={dismissing}
                    onMouseDown={keepFocus}
                    onClick={() => void dismiss()}
                  >
                    Dismiss
                  </Button>
                )}
              </>
            )}
            {sent && (
              <span className="pk-text-secondary">Sent; the session goes on with the answer.</span>
            )}
            {!choice && !!open.length && !sent && (
              <span className="pk-text-secondary">
                {questions.length > 1
                  ? `Answer every question to submit: ${open.join(', ')} open.`
                  : 'Answer every question to submit.'}
              </span>
            )}
          </Flex>
        )}
        {editable && error && <Typography.Text type="danger">{error}</Typography.Text>}
      </Flex>
    </Card>
  );
}
