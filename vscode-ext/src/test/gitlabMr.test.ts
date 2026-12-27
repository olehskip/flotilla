import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, it } from "node:test";

import {
  fetchGitLabMr,
  formatMrBadge,
  matchSessionForMr,
  parseGitLabMrInput,
  parseGitRemote,
  readGitLabCredentials,
} from "../gitlabMr.js";
import type { HttpJsonFetcher } from "../gitlabMr.js";
import type { BoardSession } from "../socket.js";

const tempDirs: string[] = [];

function makeTempDir(prefix = "flotilla-gitlab-mr-test-"): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

function makeSession(overrides: Partial<BoardSession> = {}): BoardSession {
  return {
    dir: "/w/app",
    running: true,
    status: "idle",
    driver: "claude",
    kind: "sdk",
    ...overrides,
  };
}

function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("D12: parseGitLabMrInput", () => {
  it("D12: parses !iid inputs with optional surrounding whitespace", () => {
    assert.deepEqual(parseGitLabMrInput("!24"), { kind: "iid", iid: 24 });
    assert.deepEqual(parseGitLabMrInput("  !24  "), { kind: "iid", iid: 24 });
    assert.deepEqual(parseGitLabMrInput("\t!1\n"), { kind: "iid", iid: 1 });
  });

  it("D12: parses GitLab MR URLs and strips credentials, suffixes, query, and fragment", () => {
    assert.deepEqual(
      parseGitLabMrInput("https://gitlab.example.com/art/tools/app/-/merge_requests/24"),
      {
        kind: "url",
        origin: "https://gitlab.example.com",
        host: "gitlab.example.com",
        projectPath: "art/tools/app",
        iid: 24,
        cleanUrl: "https://gitlab.example.com/art/tools/app/-/merge_requests/24",
      },
    );

    assert.deepEqual(
      parseGitLabMrInput("https://gitlab.example.com/art/tools/app/-/merge_requests/24/diffs#note_9"),
      {
        kind: "url",
        origin: "https://gitlab.example.com",
        host: "gitlab.example.com",
        projectPath: "art/tools/app",
        iid: 24,
        cleanUrl: "https://gitlab.example.com/art/tools/app/-/merge_requests/24",
      },
    );

    assert.deepEqual(
      parseGitLabMrInput("  https://user:secret@gitlab.example.com/art/tools/app/-/merge_requests/24/commits?tab=1#top  "),
      {
        kind: "url",
        origin: "https://gitlab.example.com",
        host: "gitlab.example.com",
        projectPath: "art/tools/app",
        iid: 24,
        cleanUrl: "https://gitlab.example.com/art/tools/app/-/merge_requests/24",
      },
    );

    assert.deepEqual(
      parseGitLabMrInput("http://gitlab.local:8080/a/b/c/-/merge_requests/7?view=inline"),
      {
        kind: "url",
        origin: "http://gitlab.local:8080",
        host: "gitlab.local",
        projectPath: "a/b/c",
        iid: 7,
        cleanUrl: "http://gitlab.local:8080/a/b/c/-/merge_requests/7",
      },
    );
  });

  it("D12: rejects invalid !iid and non-MR / malformed URLs with null", () => {
    const invalids = [
      "",
      "   ",
      "!0",
      "!-3",
      "!abc",
      "!12abc",
      "24",
      "https://gitlab.example.com/group/proj/issues/24",
      "https://gitlab.example.com/onlyone/-/merge_requests/5",
      "ftp://gitlab.example.com/a/b/-/merge_requests/5",
      "https://gitlab.example.com/a/b/-/merge_requests/0",
      "https://gitlab.example.com/a/b/-/merge_requests/-2",
      "https://gitlab.example.com/a/b/-/merge_requests/notanumber",
      "not a url at all",
    ];
    for (const raw of invalids) {
      assert.equal(parseGitLabMrInput(raw), null, `expected null for ${JSON.stringify(raw)}`);
    }
  });
});

describe("D13: parseGitRemote", () => {
  it("D13: parses SCP SSH, ssh:// with port, and HTTPS remotes with/without credentials and .git", () => {
    assert.deepEqual(parseGitRemote("git@gitlab.example.com:art/tools/app.git"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
    assert.deepEqual(parseGitRemote("git@gitlab.example.com:art/tools/app"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
    assert.deepEqual(parseGitRemote("ssh://git@gitlab.example.com:2222/art/tools/app.git"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
    assert.deepEqual(parseGitRemote("https://gitlab.example.com/art/tools/app.git"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
    assert.deepEqual(parseGitRemote("https://oauth2:tok@gitlab.example.com/art/tools/app"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
    assert.deepEqual(parseGitRemote("https://gitlab.example.com/art/tools/app/"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
    assert.deepEqual(parseGitRemote("https://GITLAB.EXAMPLE.COM/art/tools/app.git"), {
      host: "gitlab.example.com",
      projectPath: "art/tools/app",
    });
  });

  it("D13: returns null for local paths and unparseable strings", () => {
    const invalids = [
      "",
      "   ",
      "/local/path/to/repo",
      "/local/path/to/repo.git",
      "../relative/repo",
      "./relative/repo",
      "file:///tmp/repo.git",
      "not-a-remote",
      "https://gitlab.example.com/",
      "git@gitlab.example.com:",
    ];
    for (const remote of invalids) {
      assert.equal(parseGitRemote(remote), null, `expected null for ${JSON.stringify(remote)}`);
    }
  });
});

describe("D7/D14: readGitLabCredentials", () => {
  it("D7/D14: prefers non-empty env.GITLAB_URL and env.GITLAB_TOKEN over FLOTILLA_GITLAB_ENV file", () => {
    const home = makeTempDir();
    const envPath = path.join(home, "gitlab.env");
    fs.writeFileSync(
      envPath,
      "GITLAB_URL=https://file.example\nGITLAB_TOKEN=file-token\n",
    );

    const creds = readGitLabCredentials(
      {
        GITLAB_URL: "https://gitlab.example.com",
        GITLAB_TOKEN: "glpat-env-123",
        FLOTILLA_GITLAB_ENV: envPath,
      },
      home,
    );
    assert.deepEqual(creds, {
      url: "https://gitlab.example.com",
      token: "glpat-env-123",
    });
  });

  it("D7/D14: reads FLOTILLA_GITLAB_ENV with ~ expansion, export prefix, quotes, comments, and per-field env override", () => {
    const home = makeTempDir();
    const cfgDir = path.join(home, "cfg");
    fs.mkdirSync(cfgDir, { recursive: true });
    fs.writeFileSync(
      path.join(cfgDir, "gitlab.env"),
      [
        "# GitLab credentials",
        "",
        'export GITLAB_URL="https://gitlab.example.com"',
        "export GITLAB_TOKEN='glpat-quoted-tok'",
      ].join("\n"),
    );

    assert.deepEqual(
      readGitLabCredentials({ FLOTILLA_GITLAB_ENV: "~/cfg/gitlab.env" }, home),
      {
        url: "https://gitlab.example.com",
        token: "glpat-quoted-tok",
      },
    );

    // Partial env merges with file while non-empty env field still wins.
    assert.deepEqual(
      readGitLabCredentials(
        {
          GITLAB_URL: "https://override.example.com",
          GITLAB_TOKEN: "   ",
          FLOTILLA_GITLAB_ENV: "~/cfg/gitlab.env",
        },
        home,
      ),
      {
        url: "https://override.example.com",
        token: "glpat-quoted-tok",
      },
    );
  });

  it("D7: never reads legacy internal path under homedir when FLOTILLA_GITLAB_ENV is unset or blank", () => {
    const home = makeTempDir();
    const legacyDir = path.join(home, "example-workspace");
    fs.mkdirSync(legacyDir, { recursive: true });
    fs.writeFileSync(
      path.join(legacyDir, "gitlab.env"),
      "GITLAB_URL=https://gitlab.example.com\nGITLAB_TOKEN=glpat-legacy-tok\n",
    );

    assert.equal(readGitLabCredentials({}, home), null);
    assert.equal(readGitLabCredentials({ FLOTILLA_GITLAB_ENV: "" }, home), null);
    assert.equal(readGitLabCredentials({ FLOTILLA_GITLAB_ENV: "   " }, home), null);
    assert.equal(
      readGitLabCredentials({ GITLAB_URL: "https://gitlab.example.com" }, home),
      null,
    );
    assert.equal(readGitLabCredentials({ GITLAB_TOKEN: "glpat-only" }, home), null);

    const partialPath = path.join(home, "partial.env");
    fs.writeFileSync(partialPath, "GITLAB_URL=https://gitlab.example.com\n");
    assert.equal(readGitLabCredentials({ FLOTILLA_GITLAB_ENV: partialPath }, home), null);
  });
});

describe("D15: fetchGitLabMr", () => {
  const credentials = { url: "https://gitlab.example.com/", token: "glpat-TOPSECRET-999" };

  it("D15: requests encoded project MR endpoint with PRIVATE-TOKEN and Accept headers and parses head_pipeline + diff_refs", async () => {
    const calls: { url: string; headers: Record<string, string> }[] = [];
    const fetcher: HttpJsonFetcher = async (url, headers) => {
      calls.push({ url, headers });
      return {
        status: 200,
        body: JSON.stringify({
          iid: 24,
          title: "Add branch review MR support",
          state: "opened",
          web_url: "https://gitlab.example.com/art/tools/app/-/merge_requests/24",
          source_branch: "feat/mr",
          target_branch: "main",
          sha: "0000000000000000000000000000000000000000",
          diff_refs: {
            head_sha: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            base_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
          },
          head_pipeline: {
            status: "success",
            web_url: "https://gitlab.example.com/art/tools/app/-/pipelines/101",
          },
          pipeline: {
            status: "failed",
            web_url: "https://gitlab.example.com/art/tools/app/-/pipelines/99",
          },
        }),
      };
    };

    const mr = await fetchGitLabMr(
      {
        credentials,
        projectPath: "art/tools/app",
        iid: 24,
        expectedOrigin: "https://gitlab.example.com",
      },
      fetcher,
    );

    assert.equal(calls.length, 1);
    assert.equal(
      calls[0].url,
      "https://gitlab.example.com/api/v4/projects/art%2Ftools%2Fapp/merge_requests/24",
    );
    assert.equal(calls[0].headers["PRIVATE-TOKEN"], credentials.token);
    assert.equal(calls[0].headers.Accept, "application/json");

    assert.deepEqual(mr, {
      iid: 24,
      projectPath: "art/tools/app",
      title: "Add branch review MR support",
      state: "opened",
      webUrl: "https://gitlab.example.com/art/tools/app/-/merge_requests/24",
      sourceBranch: "feat/mr",
      targetBranch: "main",
      headSha: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      baseSha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      pipelineStatus: "success",
      pipelineUrl: "https://gitlab.example.com/art/tools/app/-/pipelines/101",
    });
  });

  it("D15: falls back to pipeline, sha, and null baseSha/pipeline fields when head_pipeline or diff_refs are absent", async () => {
    const fetcher: HttpJsonFetcher = async () => ({
      status: 200,
      body: JSON.stringify({
        iid: 7,
        title: "Fallback fields",
        state: "merged",
        web_url: "https://gitlab.example.com/art/tools/app/-/merge_requests/7",
        source_branch: "fix/a",
        target_branch: "main",
        sha: "cccccccccccccccccccccccccccccccccccccccc",
        pipeline: {
          status: "running",
          web_url: "https://gitlab.example.com/art/tools/app/-/pipelines/55",
        },
      }),
    });

    const mr = await fetchGitLabMr(
      { credentials, projectPath: "art/tools/app", iid: 7 },
      fetcher,
    );
    assert.deepEqual(mr, {
      iid: 7,
      projectPath: "art/tools/app",
      title: "Fallback fields",
      state: "merged",
      webUrl: "https://gitlab.example.com/art/tools/app/-/merge_requests/7",
      sourceBranch: "fix/a",
      targetBranch: "main",
      headSha: "cccccccccccccccccccccccccccccccccccccccc",
      baseSha: null,
      pipelineStatus: "running",
      pipelineUrl: "https://gitlab.example.com/art/tools/app/-/pipelines/55",
    });

    const noPipeFetcher: HttpJsonFetcher = async () => ({
      status: 200,
      body: JSON.stringify({
        iid: 8,
        title: "No pipeline",
        state: "opened",
        web_url: "https://gitlab.example.com/art/tools/app/-/merge_requests/8",
        source_branch: "fix/b",
        target_branch: "main",
        sha: "dddddddddddddddddddddddddddddddddddddddd",
      }),
    });
    const mr2 = await fetchGitLabMr(
      { credentials, projectPath: "art/tools/app", iid: 8 },
      noPipeFetcher,
    );
    assert.equal(mr2.pipelineStatus, null);
    assert.equal(mr2.pipelineUrl, null);
    assert.equal(mr2.baseSha, null);
  });

  it("D15: refuses origin mismatch without calling fetcher or leaking token", async () => {
    let called = 0;
    const fetcher: HttpJsonFetcher = async () => {
      called += 1;
      return { status: 200, body: "{}" };
    };

    await assert.rejects(
      () =>
        fetchGitLabMr(
          {
            credentials,
            projectPath: "art/tools/app",
            iid: 24,
            expectedOrigin: "https://other-gitlab.example",
          },
          fetcher,
        ),
      (err: Error) => {
        assert.notEqual(err.message, "NotImplementedError");
        assert.match(err.message, /origin|host|mismatch|gitlab/i);
        assert.equal(called, 0, "must not send request on origin mismatch");
        assert.equal(err.message.includes(credentials.token), false, "must not leak token");
        return true;
      },
    );
  });

  it("D15: rejects 3xx redirects and non-2xx errors cleanly without leaking token", async () => {
    let redirectCalls = 0;
    const redirectFetcher: HttpJsonFetcher = async () => {
      redirectCalls += 1;
      return {
        status: 302,
        body: `Redirecting with ${credentials.token}`,
      };
    };
    await assert.rejects(
      () => fetchGitLabMr({ credentials, projectPath: "art/tools/app", iid: 24 }, redirectFetcher),
      (err: Error) => {
        assert.equal(redirectCalls, 1, "must invoke fetcher before rejecting 302");
        assert.notEqual(err.message, "NotImplementedError");
        assert.match(err.message, /302|redirect/i);
        assert.equal(err.message.includes(credentials.token), false, "must not leak token");
        return true;
      },
    );

    let errCalls = 0;
    const errorFetcher: HttpJsonFetcher = async () => {
      errCalls += 1;
      return {
        status: 401,
        body: `Unauthorized token ${credentials.token}`,
      };
    };
    await assert.rejects(
      () => fetchGitLabMr({ credentials, projectPath: "art/tools/app", iid: 24 }, errorFetcher),
      (err: Error) => {
        assert.equal(errCalls, 1, "must invoke fetcher before rejecting 401");
        assert.notEqual(err.message, "NotImplementedError");
        assert.match(err.message, /401|http|gitlab|unauthorized/i);
        assert.equal(err.message.includes(credentials.token), false, "must not leak token");
        return true;
      },
    );
  });

  it("D15: default HTTP client does not follow 3xx redirects and never transmits PRIVATE-TOKEN to redirect target", async () => {
    let mainHits = 0;
    let trapHits = 0;
    const trapServer = http.createServer((_req, res) => {
      trapHits += 1;
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end("{}");
    });
    await new Promise<void>((resolve) => trapServer.listen(0, "127.0.0.1", resolve));
    const trapPort = (trapServer.address() as { port: number }).port;

    const mainServer = http.createServer((_req, res) => {
      mainHits += 1;
      res.writeHead(302, { Location: `http://127.0.0.1:${trapPort}/steal` });
      res.end("Moved");
    });
    await new Promise<void>((resolve) => mainServer.listen(0, "127.0.0.1", resolve));
    const mainPort = (mainServer.address() as { port: number }).port;

    try {
      const localToken = "glpat-local-tok";
      await assert.rejects(
        () =>
          fetchGitLabMr({
            credentials: { url: `http://127.0.0.1:${mainPort}`, token: localToken },
            projectPath: "art/tools/app",
            iid: 24,
          }),
        (err: Error) => {
          assert.notEqual(err.message, "NotImplementedError");
          assert.equal(err.message.includes(localToken), false);
          return true;
        },
      );
      assert.equal(mainHits, 1, "must send initial request to configured GitLab origin");
      assert.equal(trapHits, 0, "redirect target must never be contacted");
    } finally {
      await new Promise<void>((resolve) => mainServer.close(() => resolve()));
      await new Promise<void>((resolve) => trapServer.close(() => resolve()));
    }
  });
});

describe("D16: matchSessionForMr and formatMrBadge", () => {
  it("D16: matchSessionForMr prefers session on sourceBranch, falls back to unique repo session, and returns null when ambiguous or unmatched", () => {
    const sessions: Record<string, BoardSession> = {
      other: makeSession({ dir: "/w/other", worktree: { branch: "feat/mr" } }),
      mainSess: makeSession({ dir: "/w/app", worktree: { branch: "main" } }),
      mrSess: makeSession({ dir: "/w/app", worktree: { branch: "feat/mr" } }),
    };

    const byBranch = matchSessionForMr(sessions, "/w/app", "feat/mr");
    assert.deepEqual(byBranch, { name: "mrSess", session: sessions.mrSess });

    // Multiple sessions in repoRoot and none matches sourceBranch -> null (ambiguous).
    assert.equal(matchSessionForMr(sessions, "/w/app", "feat/unmatched"), null);

    // Unique session in repoRoot without matching branch -> matches that unique session.
    const uniqueSessions: Record<string, BoardSession> = {
      only: makeSession({ dir: "/w/app/sub" }),
      sibling: makeSession({ dir: "/w/app-wt", worktree: { branch: "feat/mr" } }),
    };
    const byUnique = matchSessionForMr(uniqueSessions, "/w/app", "feat/mr");
    assert.deepEqual(byUnique, { name: "only", session: uniqueSessions.only });

    // No session inside repoRoot (path.sep boundary respected).
    assert.equal(
      matchSessionForMr({ sibling: uniqueSessions.sibling }, "/w/app", "feat/mr"),
      null,
    );

    // Symlink resolution via custom realpath.
    const symlinkSessions: Record<string, BoardSession> = {
      linked: makeSession({ dir: "/links/app", worktree: { branch: "feat/mr" } }),
    };
    const realpath = (p: string) => (p === "/links/app" ? "/real/app" : p);
    assert.deepEqual(matchSessionForMr(symlinkSessions, "/real/app", "feat/mr", realpath), {
      name: "linked",
      session: symlinkSessions.linked,
    });
  });

  it("D16: formatMrBadge renders MR iid and pipeline status cleanly", () => {
    const okBadge = formatMrBadge({ iid: 24, pipelineStatus: "success", state: "opened" });
    assert.match(okBadge, /MR !24/);
    assert.match(okBadge, /CI:\s*success/i);
    assert.doesNotMatch(okBadge, /\b(null|undefined)\b/i);

    const noCiBadge = formatMrBadge({ iid: 9, pipelineStatus: null, state: "opened" });
    assert.match(noCiBadge, /MR !9/);
    assert.doesNotMatch(noCiBadge, /CI:/i);
    assert.doesNotMatch(noCiBadge, /\b(null|undefined)\b/i);

    const failedBadge = formatMrBadge({ iid: 12, pipelineStatus: "failed", state: "merged" });
    assert.match(failedBadge, /MR !12/);
    assert.match(failedBadge, /CI:\s*failed/i);
  });
});

describe("D38 (Property): parseGitLabMrInput & parseGitRemote safety", () => {
  it("D38: arbitrary strings never throw and valid results always satisfy invariants", () => {
    const rand = mulberry32(0x5eed1234);
    const alphabet = [
      "a", "b", "0", "1", "9", "-", "_", ".", "/", ":", "@", "?", "#", "!", " ", "\t", "\n",
      "https://", "http://", "ssh://", "ftp://", "git@", "/-/merge_requests/", ".git",
      "gitlab.example.com", "user:pass@", "art/tools/app", "diffs", "%2F", "\u0000", "🔥",
    ];

    const samples: string[] = [
      "",
      "!",
      "!0",
      "!-1",
      "!99999999999999999999999",
      "!1.5",
      "!1e2",
      "https://u:p@host/a/b/-/merge_requests/1?x=1#y",
      "http://[::1]:8080/a/b/-/merge_requests/3",
      "git@host:a/b.git",
      "ssh://git@host:22/a/b/.git",
      "://broken",
    ];

    for (let i = 0; i < 400; i++) {
      const parts = 1 + Math.floor(rand() * 8);
      let s = "";
      for (let j = 0; j < parts; j++) {
        s += alphabet[Math.floor(rand() * alphabet.length)];
      }
      samples.push(s);
    }

    for (const input of samples) {
      const mr = parseGitLabMrInput(input);
      if (mr !== null) {
        assert.equal(Number.isInteger(mr.iid), true, `non-integer iid for ${JSON.stringify(input)}`);
        assert.ok(mr.iid >= 1, `non-positive iid ${mr.iid} for ${JSON.stringify(input)}`);
        if (mr.kind === "url") {
          assert.equal(mr.cleanUrl.includes("@"), false, `userinfo leaked in ${mr.cleanUrl}`);
          assert.equal(mr.cleanUrl.includes("?"), false, `query leaked in ${mr.cleanUrl}`);
          assert.equal(mr.cleanUrl.includes("#"), false, `fragment leaked in ${mr.cleanUrl}`);
          assert.ok(mr.host.length > 0, `empty host for ${JSON.stringify(input)}`);
          assert.ok(mr.projectPath.length > 0, `empty projectPath for ${JSON.stringify(input)}`);
        }
      }

      const remote = parseGitRemote(input);
      if (remote !== null) {
        assert.ok(remote.host.length > 0, `empty host for ${JSON.stringify(input)}`);
        assert.ok(remote.projectPath.length > 0, `empty projectPath for ${JSON.stringify(input)}`);
        assert.equal(remote.projectPath.endsWith(".git"), false, `trailing .git in ${remote.projectPath}`);
        assert.equal(remote.projectPath.startsWith("/"), false, `leading / in ${remote.projectPath}`);
        assert.equal(remote.projectPath.endsWith("/"), false, `trailing / in ${remote.projectPath}`);
      }
    }
  });
});
