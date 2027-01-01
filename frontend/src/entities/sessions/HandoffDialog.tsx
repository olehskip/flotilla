import { CheckOutlined, CopyOutlined } from '@ant-design/icons';
import { ResourceStatus, useResource } from '#board-ui';
import { Button, Modal } from 'antd';
import { useEffect, useState } from 'react';
import { copyText } from '../../ui/copyText';
import { MarkdownText } from '../../ui/MarkdownText';
import { fetchHandoff, snapshotTime, type Handoff } from './model';

/**
 * The handoff stored with a snapshot (Safe compact with handoff), the text the new conversation received: Markdown
 * in a scrollable body, with Copy. Read once when it opens.
 */
export function HandoffDialog({
  name,
  version,
  onClose,
}: {
  name: string;
  version: string;
  onClose: () => void;
}) {
  const handoff = useResource<Handoff>();
  const [copied, setCopied] = useState(false);
  const load = () => handoff.load((signal) => fetchHandoff(name, version, signal));
  useEffect(() => {
    void handoff.load((signal) => fetchHandoff(name, version, signal));
    // A snapshot: read once when the dialog opens, then by Retry.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [name, version]);
  const text = handoff.data?.text;
  return (
    <Modal
      title={`Handoff of ${name} ${version}${handoff.data ? ` (${snapshotTime(handoff.data.ts)})` : ''}`}
      open
      width={800}
      onCancel={onClose}
      styles={{ body: { maxHeight: '60vh', overflowY: 'auto' } }}
      footer={[
        <Button
          key="copy"
          icon={copied ? <CheckOutlined /> : <CopyOutlined />}
          disabled={text === undefined}
          onClick={() => text !== undefined && void copyText(text).then(setCopied)}
        >
          Copy
        </Button>,
        <Button key="close" type="primary" onClick={onClose}>
          Close
        </Button>,
      ]}
    >
      <ResourceStatus
        resource={handoff}
        onRetry={() => void load()}
        what={`the handoff of ${version}`}
      />
      {text !== undefined && <MarkdownText text={text} />}
    </Modal>
  );
}
