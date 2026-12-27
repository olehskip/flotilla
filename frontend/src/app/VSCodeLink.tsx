import { CodeOutlined } from '@ant-design/icons';
import { useVSCodeHost, useVSCodeNewWindow, vscodeHref } from './vscodeLinks';

/** Open a remote folder or diff location without activating the surrounding row. */
export function VSCodeLink({ path, line }: { path?: string | null; line?: number }) {
  const href = vscodeHref(useVSCodeHost(), path, line, { newWindow: useVSCodeNewWindow() });
  if (!href) return null;
  return (
    <a
      href={href}
      aria-label="Open in VS Code"
      title="Open in VS Code"
      onClick={(event) => event.stopPropagation()}
      onAuxClick={(event) => event.stopPropagation()}
    >
      {' '}
      <CodeOutlined />
    </a>
  );
}
