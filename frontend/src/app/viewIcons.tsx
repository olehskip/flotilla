import {
  ApartmentOutlined,
  AppstoreOutlined,
  BarChartOutlined,
  ClockCircleOutlined,
  DashboardOutlined,
  EllipsisOutlined,
  FieldTimeOutlined,
  FileOutlined,
  FileSearchOutlined,
  FolderOutlined,
  BranchesOutlined,
  HddOutlined,
  IdcardOutlined,
  InboxOutlined,
  MessageOutlined,
  SettingOutlined,
  ToolOutlined,
  UnorderedListOutlined,
} from '@ant-design/icons';
import type { NavGroupId } from './navGroups';
import type { View } from './router';
import type { ReactNode } from 'react';

/**
 * The outlined icon before each static view's name, in the nav, the narrow header, the menu
 * drawer and the tab strip; Overview has its gold star instead (Shell.tsx, TabStrip.tsx).
 */
export const VIEW_ICONS: Record<Exclude<View, 'overview'> | NavGroupId, ReactNode> = {
  sessions: <UnorderedListOutlined aria-hidden="true" />,
  'needs-me': <InboxOutlined aria-hidden="true" />,
  resources: <HddOutlined aria-hidden="true" />,
  runs: <FieldTimeOutlined aria-hidden="true" />,
  watches: <ClockCircleOutlined aria-hidden="true" />,
  processes: <DashboardOutlined aria-hidden="true" />,
  files: <FileOutlined aria-hidden="true" />,
  workspaces: <FolderOutlined aria-hidden="true" />,
  worktrees: <BranchesOutlined aria-hidden="true" />,
  other: <EllipsisOutlined aria-hidden="true" />,
  messages: <MessageOutlined aria-hidden="true" />,
  graph: <ApartmentOutlined aria-hidden="true" />,
  cards: <IdcardOutlined aria-hidden="true" />,
  stats: <BarChartOutlined aria-hidden="true" />,
  retro: <FileSearchOutlined aria-hidden="true" />,
  harness: <ToolOutlined aria-hidden="true" />,
  'usage-left': <DashboardOutlined aria-hidden="true" />,
  settings: <SettingOutlined aria-hidden="true" />,
  grid: <AppstoreOutlined aria-hidden="true" />,
};
