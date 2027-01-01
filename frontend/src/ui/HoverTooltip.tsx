import type { ComponentProps } from 'react';
import { Button, Tooltip, type TooltipProps } from 'antd';
import { useMediaQuery } from './useMediaQuery';

/** Detect whether the primary pointer can hover precisely. */
export function useCanHover(): boolean {
  return useMediaQuery('(hover: hover) and (pointer: fine)');
}

/** Show action hints only where the primary pointer supports hover. */
export function HoverTooltip(props: TooltipProps) {
  return useCanHover() ? <Tooltip {...props} /> : props.children;
}

/** Keep the accessible action name available when a touch pointer hides the hint. */
export function ToolButton({ label, ...props }: ComponentProps<typeof Button> & { label: string }) {
  return (
    <HoverTooltip title={label}>
      <Button type="text" size="small" aria-label={label} {...props} />
    </HoverTooltip>
  );
}
