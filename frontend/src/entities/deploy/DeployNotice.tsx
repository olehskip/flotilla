import { CloseOutlined, DownOutlined, UpOutlined } from '@ant-design/icons';
import { Button, Flex } from 'antd';
import { useState } from 'react';
import { useNarrow } from '../../ui/useNarrow';
import { useDeployNotice } from './provider';

/**
 * The deploy notice's card at the top of the toast corner: "Board updated: …" on one line, a
 * "What changed" toggle when more than one commit is counted (an arrow on a phone, so the line
 * keeps room for its text), Reload and a close ×.
 */
export function DeployNotice() {
  const { notice, dismiss } = useDeployNotice();
  const narrow = useNarrow();
  const [open, setOpen] = useState(false);
  if (!notice) return null;
  const changes = notice.changes;
  const total = changes ? changes.changes.length + changes.more : 0;
  const listed = changes && total > 1;
  const toggle = 'What changed';
  return (
    <div className="flotilla-toast flotilla-deploy-notice" role="status">
      <Flex gap={4} align="center">
        <span className="pk-truncate flotilla-deploy-notice-text" title={notice.text}>
          {notice.text}
        </span>
        {listed && (
          <Button
            size="small"
            type={narrow ? 'text' : 'link'}
            aria-expanded={open}
            aria-label={toggle}
            title={toggle}
            icon={narrow ? open ? <UpOutlined /> : <DownOutlined /> : undefined}
            onClick={() => setOpen((value) => !value)}
          >
            {narrow ? null : toggle}
          </Button>
        )}
        <Button size="small" type="primary" onClick={() => window.location.reload()}>
          Reload
        </Button>
        <Button
          size="small"
          type="text"
          aria-label="Close update notice"
          icon={<CloseOutlined />}
          onClick={dismiss}
        />
      </Flex>
      {listed && open && (
        <ul className="flotilla-deploy-notice-list">
          {changes.changes.map((change) => (
            <li key={change.commit} className="pk-truncate" title={change.subject}>
              {change.subject}
            </li>
          ))}
          {changes.more > 0 && <li className="pk-text-secondary">and {changes.more} older</li>}
        </ul>
      )}
    </div>
  );
}
