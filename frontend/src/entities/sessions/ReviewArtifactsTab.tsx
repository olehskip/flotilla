import { readStored, writeStored } from '../../app/storage';
import { useSessionResource } from './useSessionResource';
import * as Icons from '@ant-design/icons';
import { Alert, Button, Empty, Flex, Input, Segmented, Select, Spin, Typography } from 'antd';
import { useAction, useNow, useResource } from '#board-ui';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { getJSON, postJSON } from '../../api/http';
import { navigate } from '../../app/router';
import { useTab, useTabQueryUrl } from '../../app/tabs';
import { ARTIFACT_TAB_PARAM, artifactTabId } from '../../app/tabRoutes';
import { VSCodeLink } from '../../app/VSCodeLink';
import { copyText } from '../../ui/copyText';
import { HoverTooltip, ToolButton } from '../../ui/HoverTooltip';
import { MarkdownMermaid } from '../../ui/MarkdownMermaid';
import { MarkdownRenderer, type MarkdownBlock } from '../../ui/MarkdownRenderer';
import { useNarrow } from '../../ui/useNarrow';
import { formatElapsed } from './format';
import { sendText, type SessionRow } from './model';
import * as Paths from './reviewArtifactPath';
import { ReviewText, textAnchor, useReviewHighlight } from './ReviewText';
import { useReviewSelection } from './useReviewSelection';
import * as Review from './reviewDrafts';
import type { ReviewDraft } from './reviewDrafts';
type ArtifactEntry = { path: string; mtime: string };
type Locator = { kind: 'path' | 'abs'; value: string };
type StarredFile = Locator & { mtime: string | null; missing: boolean };
type ArtifactIndex = {
  specs: ArtifactEntry[];
  decision_log: ArtifactEntry | null;
  docs: ArtifactEntry[];
  starred?: StarredFile[];
};
type Artifact = ArtifactEntry & { hash: string; content: string; legacyPath?: string };
type ReadableFile = { lookup: string; path: string };
type Editor = { id?: string; text: string; anchor: Review.ReviewAnchor };
type MarkdownView = 'rendered' | 'source';

const artifactApi = (name: string) => `/api/sessions/${encodeURIComponent(name)}/artifact`;
const actionOptions = { inlineError: true, timeoutMs: 15000 };
const pathKind = (path: string) => (path.startsWith('/') ? 'abs' : 'path');
const behavior = () =>
  window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
type DocumentActions = { refresh: () => void; comment: () => void; clearSelection: () => void };
const isMermaidArtifact = (path: string) => /\.(?:mmd|mermaid)$/.test(path);
const errorAlert = (title: string | null, action?: React.ReactNode) =>
  title && <Alert showIcon type="error" title={title} action={action} />;

function usePreference(key: string, fallback = false) {
  const [value, setValue] = useState(() => {
    const saved = readStored(key);
    return saved === 'true' || saved === 'false' ? saved === 'true' : fallback;
  });
  const toggle = () => {
    setValue(!value);
    writeStored(key, String(!value));
  };
  return [value, toggle] as const;
}
export function ReviewArtifactsTab({ session, active }: { session: SessionRow; active: boolean }) {
  const { url } = useTab();
  const query = useTabQueryUrl();
  const [route, search] = url.split('?', 2);
  const params = new URLSearchParams(search);
  const viewerTab = artifactTabId(url);
  const path = params.get('path');
  const abs = params.get('abs');
  const line = params.get('line'),
    end = params.get('end');
  const lines = useMemo(() => Paths.reviewLines(line, end), [line, end]);
  const index = useResource<ArtifactIndex>();
  const { load } = index;
  const refreshIndex = useCallback(
    () => load((signal) => getJSON<ArtifactIndex>(artifactApi(session.name) + 's', signal)),
    [load, session.name],
  );
  useEffect(() => {
    if (active) void refreshIndex();
  }, [active, refreshIndex]);
  const documentActions = useRef<DocumentActions>(null);
  const [input, setInput] = useState('');
  const [hidden, setHidden] = useState(false);
  const [wrap, toggleWrap] = usePreference('flotilla.review-wrap');
  const [readable, setReadable] = useState<ReadableFile | null>(null);
  const reader = useRef<HTMLElement>(null);
  const action = useAction();
  const starKey = `review-star:${session.id}`;
  const starPending = action.pending(starKey);
  const now = useNow(60_000);
  const data = index.data;
  const stars = data?.starred ?? [];
  const starredPaths = new Set(stars.map((file) => file.value));
  const decision = data?.decision_log ? [data.decision_log] : [];
  const first = data?.specs[0] ?? decision[0] ?? data?.docs[0];
  const value = path ?? abs ?? first?.path;
  const kind = path === null && abs !== null ? 'abs' : 'path';
  const selected: Locator | null = value === undefined ? null : { kind, value };
  const keyOf = (kind: Locator['kind'], value: string) => `${session.id ?? ''}:${kind}:${value}`;
  const docKey = selected ? keyOf(selected.kind, selected.value) : '';
  const [sourceKey, setSourceKey] = useState<string | null>(null);
  if (sourceKey !== null && sourceKey !== docKey) setSourceKey(null);
  const markdownView = sourceKey === docKey ? 'source' : 'rendered';
  useEffect(() => {
    if (path === null && abs === null && first)
      query.write(new URLSearchParams({ path: first.path }));
  }, [abs, first, path, query]);
  const canonicalize = useCallback(
    (value: string) => {
      const params = new URLSearchParams(
        Paths.reviewArtifactPath('', pathKind(value), value, lines),
      );
      if (viewerTab) params.set(ARTIFACT_TAB_PARAM, viewerTab);
      query.write(params);
    },
    [lines, query, viewerTab],
  );
  const openFile = (kind: Locator['kind'], value: string) => {
    const next = keyOf(kind, value);
    if (next === docKey && markdownView !== 'rendered') documentActions.current?.clearSelection();
    setSourceKey(null);
    const to = Paths.reviewArtifactPath(route, kind, value);
    navigate(viewerTab ? `${to}&${new URLSearchParams({ [ARTIFACT_TAB_PARAM]: viewerTab })}` : to);
  };

  const displayPath = Paths.fullArtifactPath(selected, session.dir);
  const currentPath = readable?.lookup === selected?.value ? readable?.path : undefined;
  const currentIsMermaid = isMermaidArtifact(currentPath ?? '');
  const currentIsRenderable = currentIsMermaid || currentPath?.endsWith('.md');
  const showWrapToggle =
    currentPath !== undefined && (!currentIsRenderable || markdownView === 'source');
  const currentStar = currentPath !== undefined && starredPaths.has(currentPath);
  const starLabel = currentStar ? 'Unstar file' : 'Star file';
  const setStar = async (value: string, starred: boolean) => {
    const sessionId = session.id;
    if (!sessionId) return;
    await action.run(
      starKey,
      async (signal) => {
        const saved = await postJSON<{ starred: StarredFile[] }>(
          artifactApi(session.name) + 's/star',
          { kind: pathKind(value), value, starred, expected_session_id: sessionId },
          signal,
        );
        index.update((previous) => ({
          ...(previous ?? { specs: [], docs: [], decision_log: null }),
          starred: saved.starred,
        }));
        if (data === null) void refreshIndex();
      },
      { name: starred ? 'Star file' : 'Unstar file', ...actionOptions },
    );
  };
  const group = (label: string, entries: ArtifactEntry[]) => ({
    label,
    options: entries
      .filter((entry) => !starredPaths.has(entry.path))
      .map((entry) => ({
        value: entry.path,
        label: `${entry.path} · ${formatElapsed((now - Date.parse(entry.mtime)) / 1000)} ago`,
      })),
  });
  const groups = [
    {
      label: 'Starred',
      options: stars.map((file) => ({
        value: file.value,
        label: file.missing ? `${file.value} · Missing` : file.value,
      })),
    },
    group('Specs', data?.specs ?? []),
    group('Decision log', decision),
    group('Docs', data?.docs ?? []),
  ].filter((entry) => entry.options.length);
  const refresh = () => {
    void refreshIndex();
    documentActions.current?.refresh();
  };
  function starredFiles() {
    const counts = new Map<string, number>();
    const files = stars.map((file) => {
      const split = file.value.lastIndexOf('/') + 1;
      const name = file.value.slice(split);
      counts.set(name, (counts.get(name) ?? 0) + 1);
      return { ...file, name, parent: file.value.slice(0, split) || './' };
    });
    return (
      <section aria-label="Starred" className="flotilla-review-stars">
        <Typography.Text type="secondary" strong>
          Starred
        </Typography.Text>
        <ul>
          {files.map(({ kind, value, missing, name, parent }) => {
            const hint = counts.get(name) === 1 ? '' : parent;
            const removeLabel = `Unstar ${name}${hint ? ' · ' + hint : ''}`;
            return (
              <li key={value}>
                <Button
                  type="text"
                  className="flotilla-review-star-open"
                  title={value}
                  onClick={() => openFile(kind, value)}
                >
                  <span className="pk-truncate">{name}</span>
                  {hint && (
                    <Typography.Text type="secondary" className="pk-truncate">
                      {hint}
                    </Typography.Text>
                  )}
                  {missing && <Typography.Text type="secondary">Missing</Typography.Text>}
                </Button>
                <Button
                  type="text"
                  icon={<Icons.StarFilled />}
                  className="flotilla-review-star-remove"
                  aria-label={removeLabel}
                  title={removeLabel}
                  disabled={starPending}
                  onClick={() => setStar(value, false)}
                />
              </li>
            );
          })}
        </ul>
      </section>
    );
  }
  const documentProps = {
    session,
    reader,
    active,
    documentActions,
    hidden,
    markdownView,
    wrap,
    lines,
    canonicalize,
    onReadable: setReadable,
  } as const;
  return (
    <section ref={reader} className="flotilla-review-artifacts" aria-label="Review artifacts">
      <Flex gap={8} wrap align="center" className="flotilla-review-toolbar">
        <Select<string>
          aria-label="Artifact file"
          popupMatchSelectWidth
          value={
            selected && (selected.kind === 'path' || starredPaths.has(selected.value))
              ? selected.value
              : undefined
          }
          placeholder="Choose a file"
          options={groups}
          onChange={(value) => openFile(pathKind(value), value)}
        />
        {session.id && currentPath && (
          <HoverTooltip title={starLabel}>
            <Button
              className="flotilla-review-star-toggle"
              aria-label={starLabel}
              aria-pressed={currentStar}
              icon={currentStar ? <Icons.StarFilled /> : <Icons.StarOutlined />}
              disabled={starPending}
              onClick={() => void setStar(currentPath, !currentStar)}
            />
          </HoverTooltip>
        )}
        {currentIsRenderable && (
          <Segmented<MarkdownView>
            aria-label={currentIsMermaid ? 'Mermaid view' : 'Markdown view'}
            options={[
              { value: 'rendered', label: 'Rendered' },
              { value: 'source', label: 'Source' },
            ]}
            value={markdownView}
            onChange={(mode) => {
              documentActions.current?.clearSelection();
              setSourceKey(mode === 'source' ? docKey : null);
            }}
          />
        )}
        {showWrapToggle && (
          <Button aria-pressed={wrap} type={wrap ? 'primary' : 'default'} onClick={toggleWrap}>
            Wrap
          </Button>
        )}
        {session.id && !hidden && currentPath && (
          <Button onClick={() => documentActions.current?.comment()}>Comment on file</Button>
        )}
        <Button aria-label="Refresh" onClick={refresh} loading={index.loading}>
          Refresh
        </Button>
        <Button onClick={() => setHidden(!hidden)}>
          {hidden ? 'Show Comments' : 'Hide Comments'}
        </Button>
      </Flex>
      {stars.length > 0 && starredFiles()}
      {errorAlert(action.error(starKey))}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          openFile('abs', input);
          setInput('');
        }}
      >
        <Flex gap={8}>
          <Input
            aria-label="Absolute file path"
            placeholder="Absolute file path"
            value={input}
            onChange={(event) => setInput(event.target.value)}
          />
          <Button htmlType="submit" disabled={!input}>
            Open
          </Button>
        </Flex>
      </form>
      {displayPath && (
        <Flex gap={6} align="center" wrap className="flotilla-review-path-bar">
          <Typography.Text type="secondary" className="flotilla-review-path">
            {displayPath}
          </Typography.Text>
          <CopyPath key={displayPath} path={displayPath} />
          {displayPath.startsWith('/') && <VSCodeLink path={displayPath} line={lines?.line} />}
        </Flex>
      )}
      {errorAlert(index.error)}
      {!data && !selected && !index.error && <Spin aria-label="Loading artifacts" />}
      {data && !selected && stars.length === 0 && (
        <Empty description="No Markdown or Mermaid files found" />
      )}
      {selected && <ReviewDocument key={docKey} locator={selected} {...documentProps} />}
    </section>
  );
}

function CopyPath({ path }: { path: string }) {
  const sequence = useRef(0);
  const [copied, setCopied] = useState(0);
  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(0), 1500);
    return () => window.clearTimeout(timer);
  }, [copied]);
  const copy = async () => {
    const id = ++sequence.current;
    if ((await copyText(path)) && id === sequence.current) setCopied(id);
  };
  return (
    <ToolButton
      label={copied ? 'Copied' : 'Copy path'}
      className="flotilla-review-path-copy"
      aria-label="Copy path"
      icon={copied ? <Icons.CheckOutlined /> : <Icons.CopyOutlined />}
      onClick={copy}
    >
      {copied ? 'Copied' : 'Copy'}
    </ToolButton>
  );
}

function ReviewDocument(props: {
  session: SessionRow;
  locator: Locator;
  reader: React.RefObject<HTMLElement | null>;
  active: boolean;
  documentActions: React.RefObject<DocumentActions | null>;
  hidden: boolean;
  markdownView: MarkdownView;
  wrap: boolean;
  lines?: Paths.ReviewLines;
  canonicalize: (path: string) => void;
  onReadable: (file: ReadableFile | null) => void;
}) {
  const { session, locator, reader, active, markdownView, lines, canonicalize, onReadable } = props;
  const {
    resource,
    polling: { refresh: refreshDocument },
  } = useSessionResource(
    (signal) =>
      getJSON<Artifact>(
        Paths.reviewArtifactPath(artifactApi(session.name), locator.kind, locator.value),
        signal,
        (file, headers) => {
          const encodedPath = headers.get('X-Flotilla-Legacy-Artifact-Path');
          return encodedPath ? { ...file, legacyPath: decodeURIComponent(encodedPath) } : file;
        },
      ),
    { intervalMs: 5000, enabled: active },
  );
  const artifact = resource.data;
  const readablePath = resource.error ? undefined : artifact?.path;
  useEffect(() => {
    onReadable(readablePath ? { lookup: locator.value, path: readablePath } : null);
  }, [locator.value, onReadable, readablePath]);
  useEffect(() => {
    if (active && locator.kind === 'abs' && artifact && artifact.path !== locator.value)
      canonicalize(artifact.path);
  }, [active, artifact, canonicalize, locator.kind, locator.value]);
  const [observation, setObservation] = useState<{ hash: string; changed: boolean } | null>(null);
  if (artifact && artifact.hash !== observation?.hash) {
    setObservation({ hash: artifact.hash, changed: observation !== null });
  }
  const sessionId = session.id ?? '';
  const sessionDrafts = Review.useReviewDrafts(sessionId);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [storageError, setStorageError] = useState('');
  const [outlineOpen, toggleOutline] = usePreference(
    'flotilla.review-outline',
    typeof window !== 'undefined' && window.innerWidth >= 1100,
  );
  const [showScrollTop, setShowScrollTop] = useState(false);
  const narrow = useNarrow();
  const act = useAction();
  const actionKey = `review-send:${sessionId}`;
  const path =
    artifact?.path ??
    ((locator.kind === 'abs') === locator.value.startsWith('/') ? locator.value : '');
  const markdown = path.endsWith('.md');
  const mermaid = isMermaidArtifact(path);
  const absolutePath =
    mermaid && !path.startsWith('/')
      ? (artifact?.legacyPath ?? Paths.fullArtifactPath({ kind: 'path', value: path }, session.dir))
      : null;
  const legacyPath = absolutePath?.startsWith('/') ? absolutePath : undefined;
  const content = artifact?.content ?? '';
  const normalizedContent = useMemo(() => content.replace(/\r\n?/g, '\n'), [content]);
  const totalLines = useMemo(
    () => Paths.splitSourceLines(normalizedContent).length,
    [normalizedContent],
  );
  const headings = useMemo(
    () => (markdown && artifact ? Paths.markdownHeadings(normalizedContent) : []),
    [markdown, artifact, normalizedContent],
  );
  const minHeadingLevel = Math.min(...headings.map((item) => item.level));
  const phonePage = useCallback(
    () => reader.current?.closest<HTMLElement>('.flotilla-shell-phone > .flotilla-page'),
    [reader],
  );
  useEffect(() => {
    if (!active || !artifact) {
      setShowScrollTop(false);
      return;
    }
    const root = reader.current;
    const scroller = phonePage();
    const check = () => {
      const top = scroller?.scrollTop ?? window.scrollY;
      const viewHeight =
        scroller?.clientHeight ?? window.visualViewport?.height ?? window.innerHeight;
      const totalHeight = scroller?.scrollHeight ?? document.documentElement.scrollHeight;
      setShowScrollTop(totalHeight > viewHeight + 40 && top > Math.min(240, viewHeight * 0.35));
    };
    check();
    const target: EventTarget = scroller ?? window;
    target.addEventListener('scroll', check, { passive: true });
    window.addEventListener('resize', check);
    const observer =
      root && typeof ResizeObserver !== 'undefined' ? new ResizeObserver(check) : null;
    if (root) observer?.observe(root);
    if (scroller) observer?.observe(scroller);
    return () => {
      target.removeEventListener('scroll', check);
      window.removeEventListener('resize', check);
      observer?.disconnect();
    };
  }, [active, artifact, markdownView, narrow, reader, phonePage]);
  const scrollToTop = () => (phonePage() ?? window).scrollTo({ top: 0, behavior: behavior() });
  const jumpToHeading = ({ line }: Paths.MarkdownHeading) => {
    const root = reader.current;
    const selector =
      source !== undefined
        ? `.flotilla-review-line[data-line="${line}"]`
        : `.flotilla-review-block[data-review-line="${line}"]`;
    const heading =
      source === undefined
        ? root?.querySelector(selector + ' > .flotilla-review-source > :is(h1, h2, h3, h4)')
        : null;
    (heading ?? root?.querySelector(selector))?.scrollIntoView({
      behavior: behavior(),
      block: 'start',
      inline: 'nearest',
    });
  };
  const showingSource = !!artifact && ((!markdown && !mermaid) || markdownView === 'source');
  const source = showingSource ? normalizedContent : undefined;
  const reviewSource = artifact && mermaid ? normalizedContent : source;
  const drafts = Review.reviewDraftsAt(sessionDrafts, path, legacyPath);
  const showReview = !props.hidden && !!sessionId;
  const hash = artifact?.hash ?? '';
  const { selection, dockRef, touchBlock, holdSelection, clearSelection } = useReviewSelection(
    reader,
    active && showReview && !!artifact,
    `${hash}:${markdownView}`,
  );
  React.useImperativeHandle(props.documentActions, () => ({
    refresh: refreshDocument,
    clearSelection,
    comment() {
      clearSelection();
      setEditor((current) =>
        current && current.id === undefined && current.anchor.kind === 'file'
          ? current
          : { text: '', anchor: Review.fileReviewAnchor(hash) },
      );
    },
  }));
  const highlight =
    artifact && markdown && markdownView === 'rendered' && lines
      ? `${path}:${lines.line}:${lines.end ?? ''}`
      : null;
  useReviewHighlight(
    reader,
    active,
    highlight,
    '.flotilla-review-block[data-review-highlighted]',
    totalLines,
  );
  if (!artifact && !resource.error) return <Spin aria-label="Loading file" />;
  type Change = (previous: ReviewDraft[]) => ReviewDraft[];
  const update = (change: Change) => Review.updateReviewDrafts(sessionId, path, change, legacyPath);
  function saveChange(change: Change) {
    try {
      update(change);
      setStorageError('');
      return true;
    } catch {
      setStorageError('Could not save changes to review drafts in this browser.');
      return false;
    }
  }
  const save = () => {
    if (!editor?.text.trim()) return;
    const draft = {
      ...editor,
      id: editor.id ?? Review.newReviewId(),
      revision: Review.newReviewId(),
    };
    const saved = saveChange((list) =>
      editor.id ? list.map((item) => (item.id === draft.id ? draft : item)) : [...list, draft],
    );
    if (saved) setEditor(null);
  };
  const remove = (id?: string) => {
    if (saveChange((list) => (id === undefined ? [] : list.filter((item) => item.id !== id))))
      setEditor((current) =>
        current?.id !== undefined && (id === undefined || current.id === id) ? null : current,
      );
  };
  const send = async (submitted: ReviewDraft[]) => {
    if (!sessionId || !submitted.length) return;
    await act.run(
      actionKey,
      async (signal) => {
        const message = Review.reviewMessage(path, submitted);
        const queued = await sendText(session.name, message, signal, sessionId);
        if (queued?.state !== 'queued' || typeof queued.id !== 'string' || !queued.id.trim()) {
          throw new Error('The board did not confirm the review message was queued.');
        }
        const revisions = new Map(submitted.map((draft) => [draft.id, draft.revision]));
        try {
          update((previous) =>
            previous.filter((draft) => revisions.get(draft.id) !== draft.revision),
          );
        } catch {
          throw new Error('Review message queued. Drafts could not be removed from this browser.');
        }
        setEditor((current) =>
          current &&
          submitted.some((draft) => draft.id === current.id && draft.text === current.text)
            ? null
            : current,
        );
      },
      { ...actionOptions, name: 'Send review comments to', target: session.name },
    );
  };
  const pending = act.pending(actionKey);
  const sendCaption = `Send ${drafts.length} ${drafts.length === 1 ? 'comment' : 'comments'} to ${session.name}`;
  const editorForm = (
    <div className="flotilla-review-editor">
      <Input.TextArea
        aria-label="Review comment"
        autoFocus
        autoSize={{ minRows: 2, maxRows: 8 }}
        value={editor?.text ?? ''}
        onChange={(event) => {
          const text = event.target.value;
          setEditor((previous) => previous && { ...previous, text });
        }}
      />
      <Flex gap={8} wrap>
        <Button type="primary" onClick={save} disabled={!editor?.text.trim()}>
          Save
        </Button>
        <Button onClick={() => setEditor(null)}>Cancel</Button>
      </Flex>
    </div>
  );
  const comment = (draft: ReviewDraft, unplaced = false) => (
    <div key={draft.id} className="flotilla-review-comment">
      {draft.anchor.kind !== 'file' && (unplaced || source !== undefined) && (
        <Typography.Text type="secondary">
          {draft.anchor.heading || 'Document'}
          {draft.anchor.quote === undefined && ` · ${draft.anchor.excerpt}`}
        </Typography.Text>
      )}
      {draft.anchor.kind !== 'file' && draft.anchor.quote !== undefined && (
        <blockquote className="flotilla-review-quote">{draft.anchor.quote}</blockquote>
      )}
      {editor?.id === draft.id ? (
        editorForm
      ) : (
        <>
          <div className="flotilla-review-comment-text">{draft.text}</div>
          <Flex gap={8} wrap>
            <Button size="small" onClick={() => setEditor(draft)}>
              Edit
            </Button>
            <Button size="small" onClick={() => remove(draft.id)}>
              Delete
            </Button>
            <Button size="small" disabled={pending} onClick={() => void send([draft])}>
              Send This
            </Button>
          </Flex>
        </>
      )}
    </div>
  );
  // Place the unsaved editor like a draft but never include it in a submission.
  const trial = editor && editor.id === undefined ? { ...editor, id: '', revision: '' } : null;
  const visibleDrafts = trial ? [...drafts, trial] : drafts;
  const fileDrafts = visibleDrafts.filter((d) => d.anchor.kind === 'file');
  let placed: ReturnType<typeof Review.placeReviewDrafts> | undefined;
  const placement = (blocks: MarkdownBlock[]) =>
    (placed ??= Review.placeReviewDrafts(visibleDrafts, hash, blocks, reviewSource));
  const comments = (list: ReviewDraft[] = [], unplaced = false) => (
    <>
      {list.map((draft) => (draft === trial ? null : comment(draft, unplaced)))}
      {trial && list.includes(trial) && editorForm}
    </>
  );
  function commentSection(list: ReviewDraft[], unplaced = false) {
    if (!list.length) return null;
    const title = unplaced ? 'Unplaced comments' : 'File comments';
    const className = unplaced ? 'flotilla-review-unplaced' : 'flotilla-review-file-comments';
    return (
      <section aria-label={title} className={className}>
        <Typography.Title level={5}>{title}</Typography.Title>
        {comments(list, unplaced)}
      </section>
    );
  }
  const renderEnd = (blocks: MarkdownBlock[]) => {
    const { file, placement: attached, unplaced } = placement(blocks);
    const placedDrafts = [...attached].sort(([a], [b]) => a - b).flatMap(([, group]) => group);
    const ordered = [
      ...file,
      ...placedDrafts,
      ...[...unplaced].sort((a, b) => a.anchor.index - b.anchor.index),
    ].filter((d) => d !== trial);
    return (
      <>
        {reviewSource !== undefined && comments(placedDrafts)}
        {commentSection(unplaced, true)}
        {drafts.length > 0 && (
          <Flex gap={8} wrap className="flotilla-review-footer">
            <Button
              type="primary"
              aria-label={sendCaption}
              loading={pending}
              disabled={pending}
              onClick={() => void send(ordered)}
            >
              {sendCaption}
            </Button>
            <Button onClick={() => remove()}>Clear</Button>
          </Flex>
        )}
      </>
    );
  };
  const startComment = (anchor: Review.ReviewAnchor) => setEditor({ text: '', anchor });
  const selectionAction = (selectedBlock: MarkdownBlock | string) => {
    if (!selection) return null;
    const { dock, position, quote, start } = selection;
    const button = (
      <Button
        className="flotilla-review-selection"
        size={dock ? 'middle' : 'small'}
        type="primary"
        style={dock ? undefined : position}
        onPointerDownCapture={holdSelection}
        onClick={() => {
          startComment(
            typeof selectedBlock === 'string'
              ? textAnchor(selectedBlock, hash, start, quote)
              : Review.reviewAnchor(selectedBlock, hash, quote),
          );
          clearSelection();
        }}
      >
        Comment
      </Button>
    );
    if (!dock) return button;
    // Keep the dock above toasts outside the phone shell's stacking context.
    return createPortal(
      <div
        ref={dockRef}
        className="flotilla-review-selection-bar"
        data-dock={dock}
        style={position}
      >
        <span className="pk-truncate">{quote}</span>
        {button}
        <Button
          type="text"
          icon={<Icons.CloseOutlined />}
          aria-label="Dismiss selection comment"
          onPointerDownCapture={holdSelection}
          onClick={clearSelection}
        />
      </div>,
      document.querySelector('.ant-app') ?? document.body,
    );
  };
  const sendError = artifact || drafts.length > 0 ? act.error(actionKey) : null;
  let highlightedSet: ReadonlySet<number> | undefined;
  const highlightedBlocks = (blocks: MarkdownBlock[]) =>
    (highlightedSet ??= new Set(Paths.matchedMarkdownBlocks(blocks, lines, totalLines)));
  const documentBody =
    artifact && markdown && source === undefined ? (
      <MarkdownRenderer
        text={artifact.content}
        review={{
          block: (block, children, blocks, wrapper) => {
            const Tag = wrapper?.tag ?? 'div';
            const group = showReview ? placement(blocks).placement.get(block.index) : undefined;
            const className = ['flotilla-review-block', wrapper?.className]
              .filter(Boolean)
              .join(' ');
            return (
              <Tag
                className={className}
                data-review-line={block.startLine}
                data-review-highlighted={
                  highlightedBlocks(blocks).has(block.index) ? '' : undefined
                }
                data-review-touch-active={(showReview && touchBlock === block.index) || undefined}
              >
                <div className="flotilla-review-source" data-review-source={block.index}>
                  {children}
                </div>
                {showReview && (
                  <>
                    {comments(group)}
                    {!(trial && group?.includes(trial)) && (
                      <Button
                        className="flotilla-review-add"
                        size="small"
                        type="text"
                        icon={<Icons.CommentOutlined />}
                        aria-label="Add comment"
                        onClick={() => startComment(Review.reviewAnchor(block, hash))}
                      />
                    )}
                    {selection?.block === block.index && selectionAction(block)}
                  </>
                )}
              </Tag>
            );
          },
          end: (blocks) => (showReview ? renderEnd(blocks) : null),
        }}
      />
    ) : (
      <>
        {source !== undefined ? (
          <>
            <ReviewText source={source} lines={lines} active={active} wrap={props.wrap} />
            {showReview && selectionAction(source)}
          </>
        ) : (
          artifact &&
          mermaid &&
          normalizedContent.trim() && (
            <div className="flotilla-md">
              <MarkdownMermaid code={normalizedContent} language="mermaid" closed />
            </div>
          )
        )}
        {showReview && (artifact || drafts.length > 0) && renderEnd([])}
      </>
    );
  return (
    <>
      {observation?.changed && (
        <Typography.Text type="secondary" role="status">
          Updated on disk
        </Typography.Text>
      )}
      {errorAlert(resource.error, <Button onClick={refreshDocument}>Retry</Button>)}
      {errorAlert(storageError)}
      {errorAlert(sendError)}
      {showReview && commentSection(fileDrafts)}
      {headings.length >= 2 ? (
        <div className="flotilla-review-body" data-outline={outlineOpen ? 'open' : 'collapsed'}>
          <div className="flotilla-review-main">{documentBody}</div>
          <aside aria-label="Outline" className="flotilla-review-outline">
            <div className="flotilla-review-outline-head">
              {outlineOpen && (
                <Typography.Text type="secondary" strong>
                  Outline
                </Typography.Text>
              )}
              <Button
                size="small"
                type="text"
                className="flotilla-review-outline-toggle"
                aria-expanded={outlineOpen}
                aria-label={outlineOpen ? 'Collapse outline' : 'Expand outline'}
                icon={outlineOpen ? <Icons.RightOutlined /> : <Icons.UnorderedListOutlined />}
                onClick={toggleOutline}
              >
                {outlineOpen ? undefined : 'Outline'}
              </Button>
            </div>
            {outlineOpen && (
              <nav className="flotilla-review-outline-nav">
                {headings.map((heading, idx) => (
                  <button
                    key={`${heading.line}:${idx}`}
                    type="button"
                    className="flotilla-review-outline-item"
                    data-depth={Math.min(3, Math.max(0, heading.level - minHeadingLevel))}
                    title={heading.text}
                    onClick={() => jumpToHeading(heading)}
                  >
                    {heading.text}
                  </button>
                ))}
              </nav>
            )}
          </aside>
        </div>
      ) : (
        documentBody
      )}
      {showScrollTop && (
        <Button
          shape="round"
          className="flotilla-review-top"
          data-above-footer={(showReview && drafts.length > 0) || undefined}
          icon={<Icons.ArrowUpOutlined />}
          aria-label="Go to top"
          onClick={scrollToTop}
        >
          Top
        </Button>
      )}
    </>
  );
}
