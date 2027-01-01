import { Badge } from 'antd';
import { useNotify } from '../notify/NotifyProvider';

/** The number of open ask_user questions and pending secret requests of session `name`. */
function useOpenQuestionCount(name: string): number {
  const { alerts } = useNotify();
  return alerts.filter(
    (alert) =>
      !alert.resolved &&
      alert.session === name &&
      ((alert.kind === 'question' && !!alert.data.question_id) ||
        (alert.kind === 'secret_request' &&
          !!alert.data.secret_request_id &&
          (alert.data.state ?? 'pending') === 'pending')),
  ).length;
}

/** The Questions tab's label, with the count of open questions when there are any. */
export function QuestionsTabLabel({ name }: { name: string }) {
  const count = useOpenQuestionCount(name);
  if (!count) return 'Questions';
  return (
    <span>
      Questions{' '}
      <Badge
        count={count}
        size="small"
        title={count === 1 ? '1 open question' : `${count} open questions`}
      />
    </span>
  );
}
