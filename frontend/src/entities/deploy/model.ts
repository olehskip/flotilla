/** Deploy notice: is this tab's page or serve older than what's live, and what changed. */

export type PageVersion = { build: string; commit: string | null };
export type LiveVersion = { serve_commit: string | null; page: PageVersion | null };
export type Baked = { build: string | null; commit: string | null };
export type Changes = {
  changes: { commit: string; subject: string }[];
  more: number;
  history: 'linear' | 'diverged' | 'unknown';
};
export type Outdated = {
  page: boolean;
  serve: boolean;
  key: string;
  since: string | null;
  until: string | null;
};
export const VERSION_POLL_MS = 30_000;

/**
 * Whether this tab is older than what is live (D12-D16), or null. The page is new when both builds
 * are known and differ; serve is new when both serve commits are known and differ. `since` and
 * `until` are the commits to count the changes between: the page's when the page is new (the build
 * follows the checkout), else serve's; null where a side's commit is unknown.
 */
export function outdated(
  baked: Baked,
  firstServe: string | null,
  live: LiveVersion,
): Outdated | null {
  // A dev page (no baked build) never shows the notice (D16).
  if (baked.build === null) return null;
  const liveBuild = live.page?.build ?? null;
  const page = baked.build !== null && liveBuild !== null && baked.build !== liveBuild;
  const serve =
    firstServe !== null && live.serve_commit !== null && firstServe !== live.serve_commit;
  if (!page && !serve) return null;
  return {
    page,
    serve,
    key: `${live.page?.build ?? ''}|${live.serve_commit ?? ''}`,
    since: page ? baked.commit : firstServe,
    until: page ? (live.page?.commit ?? null) : live.serve_commit,
  };
}

/** The notice's line (D17): the newest change and how many more, or what is known without them. */
export function noticeText(changes: Changes | null): string {
  if (!changes || changes.history === 'unknown') return 'Board updated: a new version is live';
  const [newest] = changes.changes;
  if (!newest) return 'Board updated: rebuilt from the same commit';
  const others = changes.changes.length - 1 + changes.more;
  return `Board updated: ${newest.subject}${others > 0 ? ` and ${others} more` : ''}`;
}
