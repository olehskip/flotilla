import { Button, Collapse, Descriptions, Empty, Flex, Modal, Spin } from 'antd';
import { useEffect, useState } from 'react';
import { getJSON } from '../../api/http';
import type { ForkedFrom } from './model';

type Document = {
  path: string | null;
  source: 'disk' | 'captured' | 'unknown';
  status: 'available' | 'unavailable' | 'withheld';
  harness: string | null;
  bytes: number | null;
  tokens: number | null;
  sections: { text: string; bytes: number; tokens: number }[];
};

type Inspection = {
  driver: string | null;
  model: string | null;
  effort: string | null;
  cwd: string | null;
  access: string | null;
  channel: string | null;
  mcp: string[] | null;
  shims: Record<string, boolean> | null;
  prompt: Document;
  instructions: Document[];
  forked_from?: ForkedFrom;
};

function summary(doc: Document) {
  return [
    doc.path,
    doc.source,
    doc.status === 'available' ? `${doc.bytes} bytes · ≈${doc.tokens} tokens` : doc.status,
  ]
    .filter(Boolean)
    .join(' · ');
}

function Literal({ text }: { text: string }) {
  return (
    <pre
      style={{
        whiteSpace: 'pre-wrap',
        overflowWrap: 'anywhere',
        maxHeight: '45vh',
        overflow: 'auto',
      }}
    >
      {text}
    </pre>
  );
}

function Preview({ doc }: { doc: Document }) {
  if (!doc.sections.length) return null;
  return (
    <Collapse
      size="small"
      items={doc.sections.map(({ text, bytes, tokens }, index) => ({
        key: index,
        label: `${text.match(/^#[ \t]+([^\r\n]+)/)?.[1] ?? 'Section ' + (index + 1)} · ${bytes} bytes · ≈${tokens} tokens`,
        children: <Literal text={text} />,
      }))}
    />
  );
}

function fields(data: Inspection, session = false) {
  const values = {
    Driver: data.driver,
    Model: data.model,
    Effort: data.effort,
    Directory: data.cwd,
    ...(data.forked_from && { 'Forked from': data.forked_from.source_name }),
    ...(data.access && { Access: data.access }),
    'Launch channel': data.channel,
    'MCP servers supplied': data.mcp?.join(', ') ?? 'unknown',
    'Shim configuration':
      data.shims &&
      Object.entries(data.shims)
        .map(([k, v]) => k + ' ' + (v ? 'on' : 'off'))
        .join(', '),
    ...(session && { 'Harness load': data.instructions.find((doc) => doc.harness)?.harness }),
  };
  return Object.entries(values).map(([key, value]) => ({
    key,
    label: key,
    children: value === '' ? 'none' : (value ?? 'unknown'),
  }));
}

function useInspection(name: string, delegate?: string) {
  const [data, setData] = useState<Inspection>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const target =
      '/api/sessions/' +
      encodeURIComponent(name) +
      (delegate ? '/delegates/' + encodeURIComponent(delegate) : '');
    void getJSON<Inspection>(target + '/inspector', controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setData(result);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [name, delegate]);
  return { data, failed };
}

/** Show observed runtime information with the editable session settings. */
export function SessionRuntime({ name }: { name: string }) {
  const { data, failed } = useInspection(name);
  return (
    <Descriptions
      title="Runtime information"
      size="small"
      column={{ xs: 1, sm: 2 }}
      items={
        data
          ? fields(data, true)
          : [{ key: 'status', children: failed ? 'Inspection unavailable' : 'Loading…' }]
      }
      style={{ overflowWrap: 'anywhere' }}
    />
  );
}

export function PromptInspector({
  name,
  delegate,
  onClose,
}: {
  name: string;
  delegate?: string;
  onClose: () => void;
}) {
  const { data, failed } = useInspection(name, delegate);
  return (
    <Modal
      open
      onCancel={onClose}
      footer={null}
      width={820}
      title={`Harness / Prompt · ${name}${delegate ? ' / ' + delegate : ''}`}
    >
      {failed ? (
        <Empty description="Inspection unavailable" />
      ) : !data ? (
        <Spin />
      ) : (
        <Flex vertical gap={12} style={{ overflowWrap: 'anywhere' }}>
          {delegate && <Descriptions size="small" column={1} items={fields(data)} />}
          <strong>Flotilla prompt</strong>
          {summary(data.prompt)}
          <Preview doc={data.prompt} />
          <strong>External instructions · current disk files</strong>
          {data.instructions.length ? (
            <Collapse
              items={data.instructions.map((doc) => ({
                key: doc.path!,
                label: summary(doc),
                collapsible: doc.status !== 'available' ? 'disabled' : undefined,
                children: <Literal text={doc.sections.map((part) => part.text).join('')} />,
              }))}
            />
          ) : (
            'No files available'
          )}
          <small>
            Token counts are estimates. Files on disk may have changed since launch. Launch settings
            do not confirm a load, connection or command use.
          </small>
        </Flex>
      )}
    </Modal>
  );
}

export function DelegateInspector({ name, id }: { name: string; id: string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button onClick={() => setOpen(true)}>Harness / Prompt</Button>
      {open && <PromptInspector name={name} delegate={id} onClose={() => setOpen(false)} />}
    </>
  );
}
