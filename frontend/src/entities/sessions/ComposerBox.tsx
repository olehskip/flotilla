import { ArrowUpOutlined } from '@ant-design/icons';
import { Button, Flex, Input, type ButtonProps } from 'antd';
import type { TextAreaProps } from 'antd/es/input';
import type { TextAreaRef } from 'antd/es/input/TextArea';
import { useCallback, useEffect, useRef, type ReactNode, type Ref } from 'react';
import { useNarrow } from '../../ui/useNarrow';

export type ComposerButtonSize = ButtonProps['size'];

/**
 * A chat's text box in one compact row on both phones and desktop: small circular `start` (image)
 * button on the left, growing text field in the middle, and `end` (Interrupt when shown) + Send
 * on the right. On phones, scrolls the box fully above the on-screen keyboard on focus or resize.
 */
export function ComposerBox({
  input,
  inputRef,
  start,
  end,
  sendLabel,
  canSend,
  onSend,
}: {
  /** The text area's props: value, placeholder, handlers, `disabled`. */
  input: TextAreaProps;
  /** The text area, to focus it from a button. */
  inputRef?: Ref<TextAreaRef>;
  start?: (size: ComposerButtonSize) => ReactNode;
  end?: (size: ComposerButtonSize) => ReactNode;
  sendLabel: string;
  canSend: boolean;
  onSend: () => void;
}) {
  const narrow = useNarrow();
  const box = useRef<HTMLDivElement>(null);
  const focused = useRef(false);

  const pendingFrame = useRef<number | null>(null);
  const keepVisible = useCallback(() => {
    if (!narrow || !focused.current || pendingFrame.current !== null) return;
    if (box.current?.closest('.flotilla-shell-fill')) return;
    pendingFrame.current = requestAnimationFrame(() => {
      pendingFrame.current = requestAnimationFrame(() => {
        pendingFrame.current = null;
        const el = box.current;
        if (!el || !focused.current) return;
        // Full-height chat shells already fit themselves cleanly to visualViewport in Shell.tsx.
        if (el.closest('.flotilla-shell-fill')) return;
        const vv = window.visualViewport;
        const top = vv ? vv.offsetTop : 0;
        const bottom = vv ? vv.offsetTop + vv.height : window.innerHeight;
        const rect = el.getBoundingClientRect();
        if (rect.bottom > bottom - 2 || rect.top < top) {
          el.scrollIntoView({ block: 'end', inline: 'nearest' });
        }
      });
    });
  }, [narrow]);

  useEffect(() => {
    if (!narrow) return;
    window.addEventListener('resize', keepVisible);
    const vv = window.visualViewport;
    vv?.addEventListener('resize', keepVisible);
    vv?.addEventListener('scroll', keepVisible, { passive: true });
    return () => {
      if (pendingFrame.current !== null) cancelAnimationFrame(pendingFrame.current);
      pendingFrame.current = null;
      window.removeEventListener('resize', keepVisible);
      vv?.removeEventListener('resize', keepVisible);
      vv?.removeEventListener('scroll', keepVisible);
    };
  }, [narrow, keepVisible]);

  useEffect(() => {
    if (narrow && focused.current) keepVisible();
  }, [narrow, input.value, keepVisible]);

  const size: ComposerButtonSize = 'small';
  const text = (
    <Input.TextArea
      ref={inputRef}
      variant="borderless"
      autoSize={{ minRows: 1, maxRows: 8 }}
      style={{ flex: 1, minWidth: 0 }}
      {...input}
    />
  );
  const send = (
    <Button
      type="primary"
      shape="circle"
      size={size}
      icon={<ArrowUpOutlined />}
      aria-label={sendLabel}
      title="Send"
      disabled={!canSend}
      onClick={onSend}
    />
  );
  const className = input.disabled
    ? 'flotilla-composer-box flotilla-composer-box-off'
    : 'flotilla-composer-box';
  return (
    <Flex
      ref={box}
      align="flex-end"
      gap={6}
      className={className}
      onFocusCapture={() => {
        focused.current = true;
        keepVisible();
      }}
      onBlurCapture={(event) => {
        if (!box.current?.contains(event.relatedTarget as Node | null)) focused.current = false;
      }}
    >
      {start?.(size)}
      {text}
      {end?.(size)}
      {send}
    </Flex>
  );
}
