import { Button } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { copyText } from './copyText';

export function CopyCodeButton({
  code,
  className,
  label,
}: {
  code: string;
  className?: string;
  label?: string;
}) {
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
    <Button className={className} aria-label={label} type="text" size="small" onClick={copy}>
      {copied ? 'Copied' : 'Copy'}
    </Button>
  );
}
