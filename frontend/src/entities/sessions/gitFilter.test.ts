import { expect, it } from 'vitest';
import { filterGitActivity, GIT_PAGE_SIZE } from './gitFilter';
const common = { ts: '2026-12-16T10:00:00Z', tool_id: 't1', agent_id: null, repo: 'flotilla' };
const data: Parameters<typeof filterGitActivity>[0] = {
  commits: [
    {
      ...common,
      id: 'c1',
      kind: 'commit',
      branch: 'ui-polish',
      hash: 'abc12345deadbeef',
      message: 'Fast narrow git panel',
      pushed: true,
    },
    {
      ...common,
      id: 'c2',
      kind: 'commit',
      repo: 'backend-svc',
      branch: 'main',
      hash: '9999888877776666',
      message: 'Fix auth token',
      pushed: false,
    },
  ],
  pushes: [
    {
      ...common,
      id: 'p1',
      kind: 'push',
      branch: 'release',
      remote: 'upstream',
      commits: [{ hash: 'face1234', message: 'Ship v2 metrics' }],
    },
  ],
  merge_requests: [
    {
      ...common,
      id: 'm1',
      kind: 'merge_request',
      project: 'team/flotilla',
      number: 42,
      title: 'Polish UI layout',
      state: 'merged',
      pipeline_status: 'success',
      url: 'https://git.example/team/flotilla/-/merge_requests/42',
      live_unavailable: false,
    },
    {
      ...common,
      id: 'm2',
      kind: 'merge_request',
      repo: '',
      project: 'ops/infra',
      number: 7,
      title: null,
      state: 'opened',
      pipeline_status: null,
      url: 'https://git.example/ops/infra/-/merge_requests/7',
      live_unavailable: true,
    },
  ],
};
it('D3 keeps the original paged activity on blank queries', () => {
  expect(GIT_PAGE_SIZE).toBe(50);
  for (const query of ['', '   \t\n ']) expect(filterGitActivity(data, query)).toBe(data);
});
it.each([
  ['commits', 'ABC12345 ui-polish', ['c1']],
  ['commits', 'flotilla auth', []],
  ['pushes', 'UPSTREAM metrics', ['p1']],
  ['pushes', 'face1234', ['p1']],
  ['merge_requests', '!42', ['m1']],
  ['merge_requests', '42 SUCCESS', ['m1']],
  ['merge_requests', 'ops/infra merge_requests/7', ['m2']],
  ['merge_requests', 'MERGED', ['m1']],
] as const)('D3 matches %s across fields for %s', (section, q, ids) => {
  expect(filterGitActivity(data, q)[section].map((row) => row.id)).toEqual(ids);
});
it('D11 adding words can only remove rows and preserves their order', () => {
  for (const q of ['', 'a', 'git', 'flotilla', 'ops', 'metrics', '!42']) {
    const first = filterGitActivity(data, q);
    for (const next of ['a', 'ui', 'git', '42', 'flotilla']) {
      const second = filterGitActivity(data, q + ' ' + next);
      for (const key of ['commits', 'pushes', 'merge_requests'] as const) {
        const ids = (rows: { id: string }[]) => rows.map((r) => r.id);
        expect(ids(first[key])).toEqual(
          ids(data[key]).filter((id) => ids(first[key]).includes(id)),
        );
        expect(ids(second[key])).toEqual(
          ids(first[key]).filter((id) => ids(second[key]).includes(id)),
        );
      }
    }
  }
});
