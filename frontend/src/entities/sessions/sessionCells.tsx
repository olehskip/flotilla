import { sessionPath, childSessionPath } from '../../app/router';
import { TableEmpty, useTableProps, type Resource } from '#board-ui';
import { Tag } from 'antd';
import type { MouseEvent } from 'react';
import {
  ContextBar,
  ProviderIncidentTag,
  ActivityCell,
  AttentionTags,
  Cost,
  StateTag,
  StatusTag,
} from './cells';
import type { SessionRow } from './model';

/** Clicks on links and buttons inside a row do their own thing, not open the row's page. */
const stop = (event: MouseEvent) => event.stopPropagation();
export const stopRowClick = { onClick: stop, onAuxClick: stop };

/** Open a child on its own when its parent is missing from the board. */
export function sessionRowPath({ name, parent }: SessionRow, names?: ReadonlySet<string>) {
  return parent && (!names || names.has(parent))
    ? childSessionPath(parent, name)
    : sessionPath(name);
}

/** Overview is read-only. Only rows with a refresh callback offer continue actions. */
export function sessionCells(row: SessionRow, refresh?: () => Promise<unknown>) {
  const { name, status, waking, reloading, runs, background_tasks: backgroundTasks } = row;
  const background = { backgroundTasks, runs };
  return {
    context: <ContextBar context={row.context} />,
    incident: row.provider_incident && <ProviderIncidentTag incident={row.provider_incident} />,
    isolated: row.isolated && <Tag color="purple">isolated</Tag>,
    state: <StateTag session={row} />,
    status: <StatusTag {...{ status, waking, reloading }} {...background} />,
    activity: <ActivityCell activity={row.activity} {...background} />,
    attention: (
      <AttentionTags
        attention={row.attention}
        error={row.error}
        continuePlan={row.continue_plan}
        continueAction={refresh && { name, refresh }}
        flotillaCode={row.flotilla_code}
        reloadStatus={row.auto_reload_status}
      />
    ),
    cost: <Cost usd={row.usage.cost_usd} />,
  };
}

export function useResourceTable<T>(
  resource: Resource<T>,
  noun: string,
  empty: string,
  filters?: { filtered: boolean; onClear: () => void },
) {
  const loading = resource.loading && !resource.data;
  const error = !!resource.error && !resource.data;
  const emptyText = <TableEmpty {...{ noun, empty, loading, error }} {...filters} />;
  return { ...useTableProps(), pagination: false as const, loading, locale: { emptyText } };
}
