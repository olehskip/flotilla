type Activity = {
  id: string;
  ts: string;
  repo: string;
  tool_id: string;
  agent_id: string | null;
};

type GitCommit = Activity & {
  kind: 'commit';
  branch: string;
  hash: string;
  message: string;
};

type GitPush = Activity & {
  kind: 'push';
  branch: string;
  remote: string;
  commits: { hash: string; message: string }[];
};

type MergeRequest = Activity & {
  kind: 'merge_request';
  project: string;
  number: number;
  url: string;
  title: string | null;
  state: string;
  pipeline_status: string | null;
};

export type GitActivity = GitCommit | GitPush | MergeRequest;

export type SessionGit = {
  commits: (GitCommit & { pushed: boolean })[];
  pushes: GitPush[];
  merge_requests: (MergeRequest & { live_unavailable: boolean })[];
};
