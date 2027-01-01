import { Button } from 'antd';
import { navigate } from '../../app/router';
import { useBoard } from '../sessions/board';
import { countPendingQuestions } from './needsMe';
import { useNotify } from './NotifyProvider';

export function PhoneQuestions() {
  const { alerts } = useNotify();
  const count = countPendingQuestions(alerts, useBoard().board.data?.sessions);
  if (!count) return null;
  return (
    <Button
      type="primary"
      style={{ paddingInline: 8 }}
      aria-label={`${count} pending question${count === 1 ? '' : 's'}`}
      onClick={() => navigate('/needs-me?filter=questions')}
    >
      {count} Q
    </Button>
  );
}
