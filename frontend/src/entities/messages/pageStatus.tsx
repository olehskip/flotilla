import { ReloadOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import { LiveStatus, PageHeading, ResourceStatus, type Polling } from '#board-ui';
import type { ComponentProps, ReactNode } from 'react';
import { GroupSwitch } from '../../app/GroupSwitch';

type Observation = {
  resource: ComponentProps<typeof LiveStatus>['resource'];
  intervalMs: number;
};

/** Keep the live indicator, manual refresh and retry tied to the same poll. */
export function pageStatus(
  name: string,
  observation: Observation,
  polling: Pick<Polling, 'running' | 'refresh'>,
  group?: ComponentProps<typeof GroupSwitch>['group'],
  extra?: ReactNode,
  title = name,
) {
  const view = name.toLowerCase();
  const actions = (
    <>
      <LiveStatus mode="polling" {...observation} what={name} />
      {extra}
      <Button
        icon={<ReloadOutlined />}
        aria-label={`Refresh ${view}`}
        loading={polling.running}
        onClick={polling.refresh}
      >
        Refresh
      </Button>
    </>
  );
  return {
    heading: (
      <PageHeading actions={actions}>
        {group && <GroupSwitch group={group} current={view} />}
        <h1>{title}</h1>
      </PageHeading>
    ),
    status: <ResourceStatus {...observation} onRetry={polling.refresh} what={view} />,
  };
}
