import type { SessionGit } from './gitActivity';

export const GIT_PAGE_SIZE = 50;

function matchesWords(fields: readonly (string | null | undefined)[], words: string[]): boolean {
  const lowered = fields
    .filter((field): field is string => typeof field === 'string' && field.length > 0)
    .map((field) => field.toLowerCase());
  return words.every((word) => lowered.some((field) => field.includes(word)));
}

/** Filter a session's commits, pushes, and merge requests by case-insensitive whitespace words. */
export function filterGitActivity(data: SessionGit, query: string): SessionGit {
  const words = query
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter((word) => word.length > 0);
  if (words.length === 0) return data;
  return {
    commits: data.commits.filter((commit) =>
      matchesWords([commit.hash, commit.message, commit.branch, commit.repo], words),
    ),
    pushes: data.pushes.filter((push) =>
      matchesWords(
        [
          push.branch,
          push.repo,
          push.remote,
          ...push.commits.flatMap((commit) => [commit.hash, commit.message]),
        ],
        words,
      ),
    ),
    merge_requests: data.merge_requests.filter((mr) =>
      matchesWords(
        [
          mr.project,
          mr.repo,
          mr.title,
          String(mr.number),
          `!${mr.number}`,
          mr.state,
          mr.pipeline_status,
          mr.url,
        ],
        words,
      ),
    ),
  };
}
