export type ManagedWorktree = {
  id: string;
  path: string;
  repo: string;
  branch: string;
  base: string;
  base_commit: string;
  owner_session_id: string;
  parent_session_id: string | null;
  kind: 'session' | 'child' | 'delegate' | 'subagent';
  created_ts: string;
  delegate_id?: string;
};

export type TriageCategory = 'safe_to_prune' | 'dirty' | 'unmerged' | 'orphan';

export type MergedBy = 'ancestry' | 'content' | null;

export type WorktreeConflict = {
  branch: string | null;
  path: string;
  owner?: string | null;
  files?: string[];
};

export type WorktreeFilter = {
  repo: string | null;
  conflictsOnly: boolean;
  staleTriage: 'all' | 'stale' | TriageCategory;
};

export type Worktree = Pick<ManagedWorktree, 'id' | 'path' | 'repo'> & {
  branch: string | null;
  base: string | null;
  owner: string | null;
  owner_session_id: string | null;
  managed: boolean;
  primary?: boolean;
  dirty_count: number | null;
  ahead: number | null;
  behind: number | null;
  merged: boolean | null;
  merged_by?: MergedBy;
  triage?: TriageCategory | null;
  stale: boolean;
  active: boolean;
  conflicts: WorktreeConflict[] | null;
};

export function triageCounts(rows: readonly Worktree[]): Record<TriageCategory, number> {
  const counts: Record<TriageCategory, number> = {
    safe_to_prune: 0,
    dirty: 0,
    unmerged: 0,
    orphan: 0,
  };
  for (const row of rows) {
    if (row.triage && row.triage in counts) {
      counts[row.triage] += 1;
    }
  }
  return counts;
}

export function filterWorktrees(rows: readonly Worktree[], filter: WorktreeFilter): Worktree[] {
  return rows.filter((row) => {
    if (filter.repo !== null && filter.repo !== '' && row.repo !== filter.repo) {
      return false;
    }
    if (filter.conflictsOnly && !(Array.isArray(row.conflicts) && row.conflicts.length > 0)) {
      return false;
    }
    if (filter.staleTriage === 'stale') {
      const isStaleTriage = row.triage !== undefined ? row.triage !== null : row.stale;
      if (!isStaleTriage) return false;
    } else if (filter.staleTriage !== 'all' && row.triage !== filter.staleTriage) {
      return false;
    }
    return true;
  });
}

export type WorktreeInventory = { worktrees: Worktree[] };

export type RemovedWorktree = Pick<ManagedWorktree, 'id' | 'path' | 'branch'>;

export type PruneResult = {
  removed: RemovedWorktree[];
  refused: { id: string; reason: string }[];
};
