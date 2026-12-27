import { ReloadOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import * as UI from '#board-ui';
import { usePolledResource as useResourcePoll } from './board/resource';
import type { ReactNode } from 'react';
import { GroupSwitch } from '../app/GroupSwitch';
import type { NavGroupId } from '../app/navGroups';

/** Cancel reads on both resource replacement and poll timeout. */
export function usePolledResource<T>(
  read: (signal: AbortSignal) => Promise<T>,
  intervalMs: number,
  enabled: boolean,
) {
  return useResourcePoll(read, { intervalMs, timeoutMs: 10_000, enabled });
}

type PageProps = ReturnType<typeof usePolledResource> & {
  title: string;
  group?: NavGroupId;
  what?: string;
  beforeStatus?: ReactNode;
  beforeRefresh?: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  statusOnly?: boolean;
};

/** Keep refresh, freshness and retry bound to the same observation. */
export function PolledPage(props: PageProps) {
  const { resource, polling, intervalMs, title, group, statusOnly } = props;
  const what = props.what ?? title.toLowerCase();
  const status = { resource, intervalMs };
  const actions = (
    <>
      {props.beforeStatus}
      <UI.LiveStatus mode="polling" {...status} what={title} />
      {props.beforeRefresh}
      <Button
        icon={<ReloadOutlined />}
        aria-label={statusOnly ? undefined : `Refresh ${what}`}
        loading={polling.running}
        onClick={polling.refresh}
      >
        Refresh
      </Button>
    </>
  );
  return (
    <>
      <UI.PageHeading actions={actions}>
        {group && <GroupSwitch group={group} current={title.toLowerCase()} />}
        <h1>{title}</h1>
        {props.description}
      </UI.PageHeading>
      {props.children}
      {!statusOnly && <UI.ResourceStatus {...status} onRetry={polling.refresh} what={what} />}
    </>
  );
}
