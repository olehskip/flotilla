import { HoverTooltip } from './HoverTooltip';
import { CaretDownOutlined, CaretRightOutlined } from '@ant-design/icons';
import { Button, Flex } from 'antd';
import type { ReactNode } from 'react';

export type CollapseControl = {
  collapsed: boolean;
  onToggle: () => void;
};

/** Small header toggle arrow (▾/▸) used to fold session panes and workspace blocks. */
export function CollapseArrow({ collapse, label }: { collapse: CollapseControl; label: string }) {
  return (
    <HoverTooltip title={collapse.collapsed ? 'Expand' : 'Collapse'}>
      <Button
        size="small"
        type="text"
        aria-label={collapse.collapsed ? `Expand ${label}` : `Collapse ${label}`}
        aria-expanded={!collapse.collapsed}
        icon={collapse.collapsed ? <CaretRightOutlined /> : <CaretDownOutlined />}
        onClick={collapse.onToggle}
      />
    </HoverTooltip>
  );
}

/** Prefix a section or card title with its collapse arrow when `collapse` is given. */
export function collapseTitle(
  title: ReactNode,
  collapse: CollapseControl | undefined,
  label: string,
): ReactNode {
  if (!collapse) return title;
  return (
    <Flex gap={6} align="center">
      <CollapseArrow collapse={collapse} label={label} />
      <span>{title}</span>
    </Flex>
  );
}
