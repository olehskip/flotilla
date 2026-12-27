import mermaid from 'mermaid';
import { normalizeMermaidSvgWidth } from './mermaidUtils';

export type MermaidTheme = 'light' | 'dark';
export type MermaidRenderResult = { svg: string; theme: MermaidTheme };

let sequence = 0;
let queue: Promise<unknown> = Promise.resolve();

/** Render Mermaid source with strict security and serialized global theme configuration. */
export function renderMermaid(code: string, theme: MermaidTheme): Promise<MermaidRenderResult> {
  const task = queue.then(async (): Promise<MermaidRenderResult> => {
    const id = `flotilla-mermaid-${++sequence}`;
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      suppressErrorRendering: true,
      theme: theme === 'dark' ? 'dark' : 'default',
    });
    try {
      const { svg } = await mermaid.render(id, code.trim());
      return { svg: normalizeMermaidSvgWidth(svg), theme };
    } finally {
      if (typeof document !== 'undefined') {
        document.getElementById(id)?.remove();
        document.getElementById(`d${id}`)?.remove();
        document.querySelectorAll('body > svg[aria-roledescription="error"]').forEach((node) => {
          node.remove();
        });
      }
    }
  });
  queue = task.catch(() => {});
  return task;
}
