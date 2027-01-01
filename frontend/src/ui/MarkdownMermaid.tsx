import { CloseOutlined, FullscreenOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import { memo, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { useDarkTheme } from '../app/theme';
import { HoverTooltip, ToolButton } from './HoverTooltip';
import { CopyCodeButton } from './CopyCodeButton';
import { MarkdownCode } from './MarkdownCode';
import { formatMermaidError, formatZoomPercent, shouldRenderMermaid } from './mermaidUtils';
import type { MermaidRenderResult } from './renderMermaid';
import type { ZoomPanViewport } from './ZoomPanViewport';
import './markdownCode.css';

type Diagram = MermaidRenderResult & { code: string; Viewport: typeof ZoomPanViewport };

/** Keep a single live SVG while the inline and expanded views retain separate controls. */
export const MarkdownMermaid = memo(function MarkdownMermaid({
  code,
  language = '',
  closed = false,
  unfinished = false,
}: {
  code: string;
  language?: string;
  closed?: boolean;
  unfinished?: boolean;
}) {
  const theme = useDarkTheme() ? 'dark' : 'light';
  const canRender = shouldRenderMermaid(code, closed, unfinished);
  const [state, setState] = useState<Diagram | { code: string; message: string }>();
  const [expanded, setExpanded] = useState(false);
  const [height, setHeight] = useState(0);
  const dialog = useRef<HTMLDivElement>(null);
  const expand = useRef<HTMLButtonElement>(null);
  const inline = useRef<HTMLDivElement>(null);
  const backdropDown = useRef(false);
  const wasExpanded = useRef(false);

  useEffect(() => {
    if (!canRender) {
      setExpanded(false);
      return;
    }
    let active = true;
    void Promise.all([import('./renderMermaid'), import('./ZoomPanViewport')])
      .then(async ([{ renderMermaid }, { ZoomPanViewport }]) => ({
        ...(await renderMermaid(code, theme)),
        code,
        Viewport: ZoomPanViewport,
      }))
      .then(
        (result) => {
          if (active) setState(result);
        },
        (error: unknown) => {
          if (!active) return;
          setExpanded(false);
          setState({ code, message: formatMermaidError(error) });
        },
      );
    return () => {
      active = false;
    };
  }, [canRender, code, theme]);

  useLayoutEffect(() => {
    if (wasExpanded.current && !expanded) expand.current?.focus({ preventScroll: true });
    wasExpanded.current = expanded;
    if (!expanded) return;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    dialog.current?.focus({ preventScroll: true });
    function escape(event: KeyboardEvent) {
      if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented) return;
      event.preventDefault();
      event.stopPropagation();
      setExpanded(false);
    }
    window.addEventListener('keydown', escape, true);
    return () => {
      window.removeEventListener('keydown', escape, true);
      document.body.style.overflow = overflow;
    };
  }, [expanded]);

  const fallback = <MarkdownCode code={code} language={language} closed={false} />;
  if (!canRender || !state || (!expanded && state.code !== code)) return fallback;
  if ('message' in state) {
    return (
      <div className="flotilla-mermaid-fallback">
        {fallback}
        <div className="flotilla-mermaid-error" role="note">
          {state.message}
        </div>
      </div>
    );
  }

  return (
    <>
      <div className="flotilla-mermaid" ref={inline} data-mermaid-theme={state.theme}>
        <DiagramView
          key={state.code}
          diagram={state}
          language={language}
          placeholder={expanded ? height : undefined}
          expandButton={
            <ToolButton
              label="Full screen"
              ref={expand}
              icon={<FullscreenOutlined />}
              onClick={() => {
                setHeight(
                  inline.current?.querySelector('.flotilla-mermaid-body')?.clientHeight ?? 0,
                );
                setExpanded(true);
              }}
            />
          }
        />
      </div>
      {expanded &&
        createPortal(
          <div
            className="flotilla-mermaid-modal-backdrop"
            onPointerDown={(event) => {
              backdropDown.current = event.target === event.currentTarget;
            }}
            onClick={(event) => {
              if (backdropDown.current && event.target === event.currentTarget) setExpanded(false);
              backdropDown.current = false;
            }}
          >
            <div
              ref={dialog}
              className="flotilla-mermaid-modal"
              role="dialog"
              aria-modal="true"
              aria-label="Mermaid diagram"
              data-mermaid-theme={state.theme}
              tabIndex={-1}
            >
              <DiagramView
                key={state.code}
                diagram={state}
                language={language}
                close={() => setExpanded(false)}
              />
            </div>
          </div>,
          document.querySelector('.ant-app') ?? document.body,
        )}
    </>
  );
});

function DiagramView({
  diagram: { code, svg, Viewport },
  language,
  placeholder,
  expandButton,
  close,
}: {
  diagram: Diagram;
  language: string;
  placeholder?: number;
  expandButton?: ReactNode;
  close?: () => void;
}) {
  const [source, setSource] = useState(false);
  function toolbar(controls: ReactNode) {
    return (
      <div className="flotilla-mermaid-bar">
        <span className="flotilla-mermaid-lang">mermaid</span>
        <div className="flotilla-mermaid-actions">
          {!source && controls}
          {!source && expandButton}
          <HoverTooltip title={source ? 'Show diagram' : 'Show source'}>
            <Button type="text" size="small" onClick={() => setSource(!source)}>
              {source ? 'Diagram' : 'Source'}
            </Button>
          </HoverTooltip>
          <CopyCodeButton code={code} />
          {close && <ToolButton label="Close" icon={<CloseOutlined />} onClick={close} />}
        </div>
      </div>
    );
  }

  return (
    <>
      <Viewport
        toolbar={toolbar}
        hideStage={source}
        formatScale={formatZoomPercent}
        centerOnInit={!!close}
        className={close ? 'flotilla-mermaid-modal-stage' : 'flotilla-mermaid-body'}
      >
        {placeholder !== undefined ? (
          <div style={{ height: placeholder }} />
        ) : (
          <div className="flotilla-mermaid-svg" dangerouslySetInnerHTML={{ __html: svg }} />
        )}
      </Viewport>
      {source && (
        <pre className={close ? 'flotilla-mermaid-modal-source' : 'flotilla-mermaid-source'}>
          <code className={language ? `language-${language}` : undefined}>{code}</code>
        </pre>
      )}
    </>
  );
}
