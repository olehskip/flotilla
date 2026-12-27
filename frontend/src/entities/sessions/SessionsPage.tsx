import { ReloadOutlined, RocketOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import { LiveStatus, PageHeading, StatCard, StatGroup } from '#board-ui';
import { GroupSwitch } from '../../app/GroupSwitch';
import { OverdueMessages } from '../messages/OverdueMessages';
import { UnseenRefusals } from '../messages/Refusals';
import { useNarrow } from '../../ui/useNarrow';
import { BOARD_POLL_MS, useBoard } from './board';
import { formatCost } from './format';
import { boardRows, type SessionRow } from './model';
import { NEEDS_ATTENTION } from './sessionColumns';
import { useOpenNewSessions } from './newSessions';
import { SessionsTable, useSessionsQuery } from './SessionsTable';

/** Total cost of the sessions that have one, and how many have a model without a price. */
function costSummary(rows: SessionRow[]) {
  const priced = rows.filter((row) => row.usage.cost_usd !== null);
  const total = priced.reduce((sum, row) => sum + (row.usage.cost_usd ?? 0), 0);
  return { total, unpriced: rows.length - priced.length };
}

/** The flotilla sessions, polled every 3 s, with summary cards, actions and New sessions. */
export function SessionsPage() {
  const { board, polling } = useBoard();
  const openNewSessions = useOpenNewSessions();
  const query = useSessionsQuery();
  const narrow = useNarrow();
  const allRows = board.data ? boardRows(board.data) : [];
  const firstLoad = board.loading && !board.data;
  const cost = costSummary(allRows);
  const stale = allRows.filter((row) => row.harness.state === 'stale').length;
  const sleeping = allRows.filter((row) => row.hibernated && !row.running).length;
  const attention = allRows.filter((row) => row.attention.length > 0).length;

  return (
    <>
      <PageHeading
        actions={
          <>
            <LiveStatus
              mode="polling"
              resource={board}
              intervalMs={BOARD_POLL_MS}
              what="Sessions"
            />
            <Button
              icon={<ReloadOutlined />}
              aria-label="Refresh sessions"
              loading={polling.running}
              onClick={polling.refresh}
            >
              Refresh
            </Button>
          </>
        }
      >
        <GroupSwitch group="sessions" current="sessions" />
        <h1>Sessions</h1>
      </PageHeading>
      <UnseenRefusals />
      <OverdueMessages />
      {narrow ? (
        // A phone gets one row of compact chips instead of the tiles (spec MB3).
        <div className="flotilla-scroll-x">
          <div className="flotilla-chips" role="group" aria-label="Session summary">
            <span className="flotilla-chip">
              Running {allRows.filter((row) => row.running).length}/{allRows.length}
            </span>
            <span className="flotilla-chip">
              Busy {allRows.filter((row) => row.status === 'busy').length}
            </span>
            {sleeping > 0 && <span className="flotilla-chip">Sleeping {sleeping}</span>}
            <button
              type="button"
              className="flotilla-chip flotilla-chip-button"
              onClick={() => query.set({ attention: NEEDS_ATTENTION })}
            >
              Attention {attention}
            </button>
            <button
              type="button"
              className="flotilla-chip flotilla-chip-button"
              onClick={() => query.set({ stale: true })}
            >
              Stale {stale}
            </button>
            <span className="flotilla-chip">{formatCost(cost.total)}</span>
          </div>
        </div>
      ) : (
        <StatGroup label="Session summary" loading={firstLoad}>
          <StatCard
            label="Running"
            value={board.data && allRows.filter((row) => row.running).length}
            caption={board.data && `of ${allRows.length} sessions`}
          />
          <StatCard
            label="Busy"
            value={board.data && allRows.filter((row) => row.status === 'busy').length}
          />
          {sleeping > 0 && <StatCard label="Sleeping" value={sleeping} />}
          <StatCard
            label="Need attention"
            value={board.data && attention}
            tone={attention ? 'warning' : 'neutral'}
            onClick={() => query.set({ attention: NEEDS_ATTENTION })}
          />
          <StatCard
            label="Stale harness"
            value={board.data && stale}
            tone={stale ? 'warning' : 'neutral'}
            onClick={() => query.set({ stale: true })}
          />
          <StatCard
            label="Total cost"
            value={board.data && formatCost(cost.total)}
            caption={
              board.data && cost.unpriced
                ? `${cost.unpriced} ${cost.unpriced === 1 ? 'session uses' : 'sessions use'} a model without a price`
                : undefined
            }
          />
        </StatGroup>
      )}
      <SessionsTable
        title="Flotilla sessions"
        rows={allRows}
        query={query}
        workspaceFilter
        openInGrid
        extra={
          <Button type="primary" icon={<RocketOutlined />} onClick={openNewSessions}>
            New sessions
          </Button>
        }
        empty="No flotilla sessions yet: start some with New sessions."
      />
    </>
  );
}
