import { Button } from 'antd';
import { memo, useEffect, useRef, useState } from 'react';
import { copyText } from './copyText';
import './markdownCode.css';

const grammars = new Map([
  ['bash', 'bash'],
  ['sh', 'bash'],
  ['shell', 'bash'],
  ['console', 'console'],
  ['py', 'python'],
  ['python', 'python'],
  ['ts', 'typescript'],
  ['tsx', 'typescript'],
  ['typescript', 'typescript'],
  ['js', 'javascript'],
  ['jsx', 'javascript'],
  ['javascript', 'javascript'],
  ['json', 'json'],
  ['yaml', 'yaml'],
  ['yml', 'yaml'],
  ['toml', 'ini'],
  ['diff', 'diff'],
  ['sql', 'sql'],
]);

/** Render the same source while a closed, supported fence's grammar loads. */
export const MarkdownCode = memo(function MarkdownCode({
  code,
  language = '',
  closed = false,
}: {
  code: string;
  language?: string;
  closed?: boolean;
}) {
  const grammar = closed && code ? grammars.get(language.toLowerCase()) : undefined;
  const [highlighted, setHighlighted] = useState<{ code: string; grammar: string; html: string }>();
  useEffect(() => {
    if (!grammar) return;
    let active = true;
    void import('./highlightCode')
      .then(({ highlightCode }) => {
        if (active) setHighlighted({ code, grammar, html: highlightCode(code, grammar) });
      })
      .catch(() => {
        // Plain code remains available if the grammar cannot load.
      });
    return () => {
      active = false;
    };
  }, [code, grammar]);
  const html =
    highlighted?.code === code && highlighted.grammar === grammar ? highlighted.html : undefined;
  const className = [language && `language-${language}`, html !== undefined && 'hljs']
    .filter(Boolean)
    .join(' ');
  return (
    <div className="flotilla-fenced-code">
      <pre>
        {html === undefined ? (
          <code className={className}>{code}</code>
        ) : (
          <code className={className} dangerouslySetInnerHTML={{ __html: html }} />
        )}
      </pre>
      <CopyCodeButton code={code} className="flotilla-fenced-copy" />
    </div>
  );
});

export function CopyCodeButton({ code, className }: { code: string; className?: string }) {
  const [copied, setCopied] = useState(false);
  const timeout = useRef<ReturnType<typeof setTimeout>>(undefined);
  const attempt = useRef(0);
  useEffect(
    () => () => {
      attempt.current += 1;
      clearTimeout(timeout.current);
    },
    [],
  );
  async function copy() {
    const request = ++attempt.current;
    const success = await copyText(code);
    if (request !== attempt.current) return;
    clearTimeout(timeout.current);
    setCopied(success);
    if (success) timeout.current = setTimeout(() => setCopied(false), 1600);
  }
  return (
    <Button className={className} type="text" size="small" onClick={copy}>
      {copied ? 'Copied' : 'Copy'}
    </Button>
  );
}
