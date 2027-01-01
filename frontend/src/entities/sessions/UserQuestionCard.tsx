import { CheckOutlined, QuestionCircleOutlined } from '@ant-design/icons';
import { Card, Flex, Tag, Typography } from 'antd';
import { answerUserQuestion } from '../notify/model';
import type { UserQuestion } from './chat';
import { QuestionForm, routingTag } from './QuestionForm';
import { answerMarks } from './userQuestions';

/**
 * An ask_user question of session `name`, as the chat and the Questions tab show it: open, the
 * answerable form with Dismiss (drafts under `<name>:<id>`); dismissed, the form's dismissed card
 * with its time; answered, the question with the picked options marked and any free text under
 * "Answer". `onDone` runs after an answer or a dismissal made here.
 */
export function UserQuestionCard({
  name,
  question: userQuestion,
  onDone,
}: {
  name: string;
  question: UserQuestion & { id: string };
  onDone?: () => Promise<unknown> | void;
}) {
  const {
    id,
    question,
    options,
    multi,
    answer,
    dismissed_ts,
    routed_to,
    escalated_ts,
    escalated_reason,
    answered_via,
    answered_by,
  } = userQuestion;
  if (answer === null) {
    return (
      <QuestionForm
        key={id}
        name={name}
        id={id}
        questions={[
          {
            question,
            multiSelect: multi,
            options: (options ?? []).map((label) => ({ label })),
          },
        ]}
        answerable
        answer={null}
        dismissible
        dismissedTs={dismissed_ts}
        routedTo={routed_to}
        escalatedTs={escalated_ts}
        escalatedReason={escalated_reason}
        onAnswer={(texts, signal) => answerUserQuestion(id, texts[0] ?? '', signal)}
        onDone={onDone}
      />
    );
  }
  const { picked, other } = answerMarks(options, multi, answer);
  const answeredByManager = answered_via === 'manager';
  const managerName = answered_by ?? routed_to;
  const wasRouted = Boolean(routed_to || escalated_ts);
  return (
    <Card
      size="small"
      title={
        <Flex gap={8} align="center" wrap>
          <QuestionCircleOutlined />
          <span>Asks</span>
          <Tag color="success">answered</Tag>
          {answeredByManager ? (
            <Tag color="blue">{managerName ? `by manager (${managerName})` : 'by manager'}</Tag>
          ) : wasRouted ? (
            <>
              <Tag>by you</Tag>
              {routingTag(routed_to, escalated_ts)}
            </>
          ) : null}
        </Flex>
      }
    >
      <Flex vertical gap={8}>
        {escalated_ts && escalated_reason && (
          <Typography.Text type="secondary">
            Escalated{routed_to ? ` from ${routed_to}` : ''}: {escalated_reason}
          </Typography.Text>
        )}
        <Flex gap={8} align="baseline" wrap>
          <strong className="flotilla-message-text pk-break">{question}</strong>
          {multi && <span className="pk-text-secondary">choose any</span>}
        </Flex>
        {options?.length ? (
          <Flex vertical gap={4} style={{ paddingLeft: 16 }}>
            {options.map((label) =>
              picked.includes(label) ? (
                <Flex key={label} gap={6} align="baseline">
                  <CheckOutlined aria-label="picked" />
                  <strong className="pk-break">{label}</strong>
                </Flex>
              ) : (
                <Typography.Text
                  key={label}
                  type="secondary"
                  className="pk-break"
                  style={{ paddingLeft: 20 }}
                >
                  {label}
                </Typography.Text>
              ),
            )}
          </Flex>
        ) : null}
        {other !== null && (
          <>
            <span className="pk-text-secondary">Answer</span>
            <div className="flotilla-message-text pk-break">{other}</div>
          </>
        )}
      </Flex>
    </Card>
  );
}
