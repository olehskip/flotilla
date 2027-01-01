import { Alert, Button, Empty, Flex, Input, Segmented, Spin, Tag } from 'antd';
import { Fragment, memo, useCallback, useEffect, useMemo, useState } from 'react';
import { useAction, useResource } from '#board-ui';
import { getJSON } from '../../api/http';
import { highlightCode } from '../../ui/highlightCode';
import '../../ui/markdownCode.css';
import { useNarrow } from '../../ui/useNarrow';
import { useOptionalBoard } from './board';
import { sendText } from './model';
import * as Review from './reviewDrafts';

type Line = {
  old_line: number | null;
  new_line: number | null;
  kind: 'add' | 'del' | 'ctx';
  text: string;
};
type FileDiff = {
  path: string;
  old_path?: string;
  status: 'A' | 'M' | 'D' | 'R';
  insertions: number;
  deletions: number;
  binary: boolean;
  truncated: boolean;
  hunks: { header: string; lines: Line[] }[];
};
type Diff = { files: FileDiff[]; truncated: boolean };
type Props = { name: string; active: boolean; narrow: boolean };
type Pair = [Line | null, Line | null];

const languages = new Map([
  ['py', 'python'],
  ['ts', 'typescript'],
  ['tsx', 'typescript'],
  ['js', 'javascript'],
  ['jsx', 'javascript'],
  ['sh', 'bash'],
  ['json', 'json'],
  ['sql', 'sql'],
  ['yaml', 'yaml'],
  ['yml', 'yaml'],
  ['html', 'xml'],
  ['xml', 'xml'],
  ['toml', 'ini'],
]);

function rows(lines: Line[], split: boolean) {
  const result: Pair[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!split || line.kind === 'ctx') {
      result.push([line, split ? line : null]);
      i++;
      continue;
    }
    const start = i;
    while (lines[i]?.kind === 'del') i++;
    const middle = i;
    while (lines[i]?.kind === 'add') i++;
    for (let j = 0; j < Math.max(middle - start, i - middle); j++) {
      result.push([
        start + j < middle ? lines[start + j] : null,
        middle + j < i ? lines[middle + j] : null,
      ]);
    }
  }
  return result;
}

const Code = memo(function Code({ text, language }: { text: string; language?: string }) {
  if (!language || text.length > 1500) return <code>{text}</code>;
  return (
    <code
      className="flotilla-fenced-code"
      dangerouslySetInnerHTML={{ __html: highlightCode(text, language) }}
    />
  );
});

type Save = (draft: Review.ReviewDraft) => boolean;
function InlineComment({
  heading,
  line,
  save,
  close,
}: {
  heading: string;
  line: Line;
  save: Save;
  close: () => void;
}) {
  const [text, setText] = useState('');
  function submit() {
    const anchor = Review.reviewAnchor(
      { heading, index: line.new_line ?? line.old_line!, source: line.text },
      line.kind,
      line.text,
    );
    if (
      save({ id: Review.newReviewId(), revision: Review.newReviewId(), anchor, text: text.trim() })
    )
      close();
  }
  return (
    <Flex vertical gap={6} style={{ padding: 8 }}>
      <strong>{heading}</strong>
      <Input.TextArea
        autoFocus
        aria-label={`Comment on ${heading}`}
        autoSize={{ minRows: 2, maxRows: 6 }}
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      <Flex gap={6}>
        <Button size="small" type="primary" disabled={!text.trim()} onClick={submit}>
          Save comment
        </Button>
        <Button size="small" onClick={close}>
          Cancel
        </Button>
      </Flex>
    </Flex>
  );
}

const FileCard = memo(function FileCard({
  file,
  split,
  save,
  initial,
}: {
  file: FileDiff;
  split: boolean;
  save: Save;
  initial: boolean;
}) {
  const [open, setOpen] = useState(initial);
  const [selected, select] = useState<Line>();
  const [limit, setLimit] = useState(300);
  const language = languages.get(file.path.split('.').pop()!.toLowerCase());
  const hunks = useMemo(
    () => (open ? file.hunks.map((h) => ({ ...h, pairs: rows(h.lines, split) })) : []),
    [file, open, split],
  );
  let count = 0;
  const heading = (line: Line) =>
    line.kind === 'del'
      ? `${file.old_path || file.path}:${line.old_line} (deleted)`
      : `${file.path}:${line.new_line}`;
  function cell(line: Line | null, right = false) {
    if (!line) return <span />;
    return (
      <button
        type="button"
        className={line.kind}
        aria-label={`Comment on ${heading(line)} — ${line.text.slice(0, 100)}`}
        onClick={() => select(line)}
      >
        <span>{right ? line.new_line : line.old_line}</span>
        {!split && <span>{line.new_line}</span>}
        <span>{line.kind === 'add' ? '+' : line.kind === 'del' ? '−' : ' '}</span>
        <Code text={line.text} language={language} />
      </button>
    );
  }
  return (
    <details open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        <Tag>{file.status}</Tag>
        {file.old_path && file.old_path !== file.path && `${file.old_path} → `}
        {file.path} <Tag color="success">+{file.insertions}</Tag>
        <Tag color="error">−{file.deletions}</Tag>
        {file.binary && ' Binary'}
        {file.truncated && ' Truncated'}
      </summary>
      {open && !file.hunks.length && (
        <div style={{ padding: 8 }}>
          {file.binary ? 'Binary file' : file.truncated ? 'Diff truncated' : 'No text changes'}
        </div>
      )}
      {hunks.map(({ header, pairs }, i) => {
        const visible = pairs.slice(0, Math.max(0, limit - count));
        count += pairs.length;
        return (
          visible.length > 0 && (
            <Fragment key={i}>
              <div className="diff-header">{header}</div>
              {visible.map(([left, right], j) => (
                <Fragment key={j}>
                  <div className={split ? 'diff-row split' : 'diff-row'}>
                    {cell(left)}
                    {split && cell(right, true)}
                  </div>
                  {selected && (selected === left || selected === right) && (
                    <InlineComment
                      key={heading(selected)}
                      line={selected}
                      heading={heading(selected)}
                      save={save}
                      close={() => select(undefined)}
                    />
                  )}
                </Fragment>
              ))}
            </Fragment>
          )
        );
      })}
      {count > limit && (
        <Button size="small" onClick={() => setLimit(limit + 300)}>
          Show more ({count - limit} rows left)
        </Button>
      )}
    </details>
  );
});

const styles = `
.flotilla-code-diff {min-width:0; overflow-wrap:anywhere; flex:0 0 auto}
.flotilla-code-diff details {flex:0 0 auto; border:1px solid var(--ant-color-border-secondary); border-radius:var(--ant-border-radius); overflow:hidden}
.flotilla-code-diff summary {cursor:pointer;padding:8px 10px;background:var(--ant-color-fill-quaternary);font-weight:500}
.flotilla-code-diff .diff-header {background:var(--ant-color-primary-bg);color:var(--ant-color-primary-text);padding:4px 8px;font:12px/1.6 var(--pk-font-mono,monospace)}
.flotilla-code-diff .diff-row {display:grid;grid-template-columns:minmax(0,1fr)}
.flotilla-code-diff .split {grid-template-columns:repeat(2,minmax(0,1fr))}
.flotilla-code-diff .diff-row button {display:grid;grid-template-columns:5ch 5ch 2ch minmax(0,1fr);padding:2px 4px;border:0;text-align:left;background:none;color:inherit;cursor:pointer;font:12px/1.6 var(--pk-font-mono,monospace)}
.flotilla-code-diff .split button {grid-template-columns:5ch 2ch minmax(0,1fr)}
.flotilla-code-diff .split button:last-child {border-left:1px solid var(--ant-color-border-secondary)}
.flotilla-code-diff .diff-row button > span {color:var(--ant-color-text-secondary);text-align:right}
.flotilla-code-diff .diff-row button code {display:block;background:none;margin:0;font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;padding-left:1ch;tab-size:4}
.flotilla-code-diff .diff-row .add {background:var(--ant-color-success-bg)}
.flotilla-code-diff .diff-row .del {background:var(--ant-color-error-bg)}
.flotilla-code-diff .diff-row button:is(:hover,:focus-visible) {outline:1px solid var(--ant-color-primary);outline-offset:-1px}
@media (max-width:599px) {.flotilla-code-diff .diff-row button {padding:5px 2px;grid-template-columns:4ch 4ch 1.5ch minmax(0,1fr)}}
`;

function ReviewScope({
  name,
  active,
  split,
  scope,
  sessionId,
}: Pick<Props, 'name' | 'active'> & { split: boolean; scope: string; sessionId: string }) {
  const { load, data, error, loading } = useResource<Diff>();
  const refresh = useCallback(
    () =>
      load((signal) =>
        getJSON<Diff>(`/api/sessions/${encodeURIComponent(name)}/git/diff?scope=${scope}`, signal),
      ),
    [load, name, scope],
  );
  useEffect(() => {
    if (active) void refresh();
  }, [active, refresh]);
  const key = `\0git-diff:${scope}`;
  const drafts = Review.reviewDraftsAt(Review.useReviewDrafts(sessionId), key);
  const [storageError, setStorageError] = useState('');
  const update = useCallback(
    (change: (list: Review.ReviewDraft[]) => Review.ReviewDraft[]) => {
      try {
        if (!sessionId) throw new Error();
        Review.updateReviewDrafts(sessionId, key, change);
        setStorageError('');
        return true;
      } catch {
        setStorageError('Could not save changes to review drafts in this browser.');
        return false;
      }
    },
    [sessionId, key],
  );
  const save = useCallback(
    (draft: Review.ReviewDraft) => update((list) => [...list, draft]),
    [update],
  );
  const act = useAction();
  const actionKey = `review-send:${sessionId}`;
  const pending = act.pending(actionKey);
  function send() {
    const message = Review.reviewMessage(scope === 'working' ? 'working tree' : 'branch', drafts);
    void act.run(
      actionKey,
      async (signal) => {
        const queued = await sendText(name, message, signal, sessionId);
        if (queued?.state !== 'queued' || typeof queued.id !== 'string' || !queued.id.trim())
          throw new Error('The board did not confirm the review message was queued.');
        const revisions = new Map(drafts.map((d) => [d.id, d.revision]));
        if (!update((list) => list.filter((d) => revisions.get(d.id) !== d.revision)))
          throw new Error('Review message queued. Drafts could not be removed from this browser.');
      },
      { inlineError: true, timeoutMs: 15000, name: 'Send review comments to', target: name },
    );
  }
  const problem = act.error(actionKey) || storageError || error;
  return (
    <>
      <Flex align="center" gap={8} wrap>
        <Button size="small" loading={loading} onClick={refresh}>
          Refresh
        </Button>
        <span className="pk-text-secondary">Select a line to comment.</span>
      </Flex>
      {problem && <Alert type="error" title={problem} />}
      {drafts.length > 0 && (
        <>
          {drafts.map((d) => (
            <div key={d.id}>
              <strong>{d.anchor.heading}</strong> {d.text}{' '}
              <Button
                size="small"
                type="link"
                disabled={pending}
                onClick={() => update((list) => list.filter((item) => item.id !== d.id))}
              >
                Remove
              </Button>
            </div>
          ))}
          <Button
            type="primary"
            style={{
              alignSelf: 'flex-start',
              maxWidth: '100%',
              whiteSpace: 'normal',
              height: 'auto',
            }}
            loading={pending}
            onClick={send}
          >
            Send {drafts.length} review {drafts.length === 1 ? 'comment' : 'comments'} to chat
          </Button>
        </>
      )}
      {loading && !data && <Spin />}
      {data?.truncated && (
        <Alert type="warning" title="Diff truncated. Some files or lines are omitted." />
      )}
      {data && !data.files.length && !data.truncated && (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No changes" />
      )}
      {data?.files.map((file, i) => (
        <FileCard key={file.path} initial={i === 0} file={file} split={split} save={save} />
      ))}
    </>
  );
}

export default function CodeDiffViewer({ name, active, narrow }: Props) {
  const sessionId = useOptionalBoard()?.board.data?.sessions[name]?.id ?? '';
  const [scope, setScope] = useState('working');
  const [layout, setLayout] = useState('Unified');
  const phone = useNarrow();
  const compact = narrow || phone;
  return (
    <Flex vertical gap={8} className="flotilla-code-diff">
      <style>{styles}</style>
      <Flex gap={8} wrap justify="space-between">
        <Segmented
          size="small"
          options={[
            { label: 'Working Tree', value: 'working' },
            { label: 'Branch', value: 'branch' },
          ]}
          value={scope}
          onChange={setScope}
        />
        {!compact && (
          <Segmented
            size="small"
            options={['Unified', 'Split']}
            value={layout}
            onChange={setLayout}
          />
        )}
      </Flex>
      <ReviewScope
        key={sessionId + scope}
        name={name}
        active={active}
        sessionId={sessionId}
        scope={scope}
        split={!compact && layout === 'Split'}
      />
    </Flex>
  );
}
