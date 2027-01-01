import { pageStatus } from './pageStatus';
import type { ReactNode } from 'react';
import { LiveStatus, LoadMore, ResourceStatus } from '#board-ui';
import type { CollapseControl } from '../../ui/CollapseArrow';
import { useMessageQuery } from './filters';
import { MessagesTable } from './MessagesTable';
import { MESSAGES_POLL_MS, useMessages } from './useMessages';

/**
 * The Messages tab of a session page or a workspace page (spec J4, W8): its own polled table with
 * its tag in the header, and the search, date range and Overdue in the URL query, or in the view only
 * with `inUrl` false.
 */
export function MessagesTab({
  page = false,
  session,
  workspace,
  title,
  enabled,
  renderEnd,
  inUrl = true,
  card = false,
  collapse,
}: {
  page?: boolean;
  session?: string;
  workspace?: string;
  title: string;
  enabled: boolean;
  renderEnd: (end: string) => ReactNode;
  inUrl?: boolean;
  card?: boolean;
  collapse?: CollapseControl;
}) {
  const filters = useMessageQuery(inUrl);
  const { messages, overdue, running, refresh, reread, hasMore, loadMore } = useMessages({
    session,
    workspace,
    enabled: enabled && !(collapse?.collapsed ?? false),
    all: filters.isFiltered,
    onlyOverdue: !!filters.query.overdue,
  });
  const observation = { resource: messages, intervalMs: MESSAGES_POLL_MS };
  const { heading, status } = page
    ? pageStatus('Messages', observation, { running, refresh }, 'other')
    : {
        heading: null,
        status: <ResourceStatus {...observation} onRetry={refresh} what="messages" />,
      };
  return (
    <>
      {heading}
      <MessagesTable
        title={title}
        headingLevel={page ? 2 : 3}
        card={page || card}
        collapse={collapse}
        messages={messages}
        filters={filters}
        overdue={overdue}
        renderEnd={renderEnd}
        onRefresh={reread}
        extra={!page && <LiveStatus mode="polling" {...observation} what={title} />}
        status={status}
        footer={<LoadMore hasMore={hasMore} onLoad={loadMore} noun="messages" />}
      />
    </>
  );
}
