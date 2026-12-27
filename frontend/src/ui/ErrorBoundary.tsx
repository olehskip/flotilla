import { CheckOutlined } from '@ant-design/icons';
import { Alert, Button, Flex } from 'antd';
import { Component, useState, type ErrorInfo, type ReactNode } from 'react';
import {
  isMissingChunk,
  readReloadAt,
  reloadOnce,
  reloadPending,
  shouldReload,
} from '../app/chunkReload';
import { describeError, itemJson, reportError } from './errorReports';
import { copyText } from './copyText';

type Props = {
  children: ReactNode;
  /** What failed, the start of the box's text: "This item", "The chat", "This page". */
  what: string;
  /** The chat item, tool group or question the children show, for the report and the details. */
  item?: unknown;
  /** A new value tries the children again: new data for the item, another page. */
  resetKey?: unknown;
  /** The last-resort box of the whole app, with "Reload page". */
  reload?: boolean;
};

/** `reloading`: the error is a page piece missing after a deploy, and the page reloads instead. */
type State = { error: Error | null; componentStack: string | null; reloading?: boolean };

/**
 * Catches a render error of its children, reports it to serve and shows it in their place, so the
 * rest of the page keeps working (spec page-crash C3, C4). A page piece missing after a deploy
 * reloads the page once instead, at most once a minute, and shows nothing meanwhile (spec chunk-reload D4').
 *
 */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, componentStack: null };

  static getDerivedStateFromError(error: unknown): State {
    return {
      error: error instanceof Error ? error : new Error(String(error)),
      componentStack: null,
      // A second boundary hitting the same missing chunk waits for the reload the first started.
      reloading:
        isMissingChunk(error) &&
        (reloadPending(window) || shouldReload(readReloadAt(window), Date.now())),
    };
  }

  componentDidCatch(error: unknown, info: ErrorInfo) {
    if (this.state.reloading) {
      if (reloadPending(window) || reloadOnce(window)) return;
      this.setState({ reloading: false });
    }
    const componentStack = info.componentStack ?? null;
    this.setState({ componentStack });
    reportError({ ...describeError(error), componentStack, item: this.props.item });
  }

  componentDidUpdate(previous: Props) {
    if (this.state.error !== null && previous.resetKey !== this.props.resetKey) {
      this.setState({ error: null, componentStack: null, reloading: false });
    }
  }

  render() {
    if (this.state.error === null) return this.props.children;
    if (this.state.reloading) return null;
    const { message, stack } = describeError(this.state.error);
    const details = [
      `Error: ${message}`,
      `Page: ${window.location.href}`,
      `Time: ${new Date().toISOString()}`,
      stack && `Stack:\n${stack}`,
      this.state.componentStack && `Component stack:${this.state.componentStack}`,
      this.props.item !== undefined && `Item:\n${itemJson(this.props.item)}`,
    ]
      .filter(Boolean)
      .join('\n\n');
    return (
      <Alert
        type="error"
        showIcon
        role="alert"
        title={`${this.props.what} could not be shown: ${message}`}
        action={
          <Flex gap={8} align="center">
            <CopyDetails text={details} />
            {this.props.reload && (
              <Button size="small" onClick={() => window.location.reload()}>
                Reload page
              </Button>
            )}
          </Flex>
        }
      />
    );
  }
}

/** "Copy details": the error, its stacks, the item and the page address, for a bug report. */
function CopyDetails({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      size="small"
      icon={copied ? <CheckOutlined /> : undefined}
      onClick={() => void copyText(text).then(setCopied)}
    >
      Copy details
    </Button>
  );
}
