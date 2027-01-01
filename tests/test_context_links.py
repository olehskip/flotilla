"""Session context through scratch Git repositories, HTTP and provider transports."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from night_helpers import seed_events
from support.frontend_harness import session_event
from test_review_artifacts import boot, put
from test_session_git_work import commit, git, repository

from flotilla.lifecycle import context_links

EMPTY = {"ahead": 0, "behind": 0, "specs": [], "review": None}
ENDPOINT = "/api/sessions/writer/context-links"
GITHUB = "https://github.com/team/repo.git"
GITLAB = "git@gitlab.example:group/sub/repo.git"
SHA = "ad" * 20
PR = {
    "number": 42,
    "state": "open",
    "title": "Ship",
    "base": {"ref": "main"},
    "head": {"ref": "feat/a", "sha": SHA},
    "html_url": "https://github.com/team/repo/pull/42",
}


def test_session_context_http(flotilla, tmp_path):
    """D1, D3: Resolve the named session and list only admitted Markdown specs in mtime order."""
    root = tmp_path / "work"
    empty = tmp_path / "empty"
    empty.mkdir()
    for index, name in enumerate(["c.md", "b c.md", "a.md", "skip.mmd", "nested/x.md"]):
        put(root, f"specs/{name}", mtime=1700000000 + index)
    (root / "specs/link.md").symlink_to(put(root, "docs/out.md"))
    boot(flotilla, root, session_event("empty", empty))
    for name, status, expected in [
        ("missing", 404, {"detail": "Unknown session"}),
        ("empty", 200, EMPTY),
        ("writer", 200, {**EMPTY, "specs": ["specs/a.md", "specs/b c.md", "specs/c.md"]}),
    ]:
        code, _, body = flotilla.http(f"/api/sessions/{name}/context-links")
        assert code == status
        assert json.loads(body) == expected


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """D2: Start on a local branch without any upstream or ambient credentials."""
    for name in ("GITLAB_URL", "GITLAB_TOKEN", "FLOTILLA_GITLAB_ENV", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    root = repository(tmp_path)
    commit(root, "base")
    git(root, "switch", "-c", "feat/a")
    return root


def read(repo):
    """D2: Read a cold snapshot through the public async interface."""
    return asyncio.run(context_links.ContextLinks().get(str(repo), repo.parent / "state"))


def test_upstream_counts(repo):
    """D2: Compare both directions locally, including untracked, synced and detached."""
    assert read(repo) == EMPTY
    git(repo, "branch", "--set-upstream-to=main")
    assert read(repo) == EMPTY
    git(repo, "switch", "main")
    commit(repo, "upstream")
    git(repo, "switch", "feat/a")
    assert read(repo) == {**EMPTY, "behind": 1}
    commit(repo, "local 1")
    commit(repo, "local 2")
    before = git(repo, "show-ref")
    assert read(repo) == {**EMPTY, "ahead": 2, "behind": 1}
    assert git(repo, "show-ref") == before
    git(repo, "branch", "-f", "main", "HEAD~2")
    commit(repo, "local 3")
    assert read(repo) == {**EMPTY, "ahead": 3}
    git(repo, "switch", "--detach")
    assert read(repo) == EMPTY


@pytest.fixture
def provider(monkeypatch):
    """D4-D7: Intercept only outbound HTTP and record every request."""
    requests = []
    replies = []
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example")
    monkeypatch.setenv("GITLAB_TOKEN", "fixture-gitlab-token")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-github-token")

    async def respond(self, request):
        """D7: Yield once to expose duplicate in-flight requests."""
        requests.append(request)
        await asyncio.sleep(0)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx2.Response) else httpx2.Response(200, json=reply)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", respond)
    return requests, replies


@pytest.mark.parametrize(
    "pipeline,expected",
    [
        ("success", "passing"),
        ("running", "running"),
        ("failed", "failed"),
        ("canceled", "canceled"),
        ("pending", "pending"),
    ],
)
def test_gitlab_review(repo, provider, pipeline, expected):
    """D4: Resolve a nested project and a branch containing a slash, then read MR detail."""
    requests, replies = provider
    git(
        repo,
        "remote",
        "add",
        "origin",
        GITLAB if pipeline == "success" else "https://gitlab.example/group/sub/repo.git",
    )
    url = "https://gitlab.example/group/sub/repo/-/merge_requests/142"
    mr = {
        "iid": 142,
        "state": "opened",
        "source_branch": "feat/a",
        "target_branch": "main",
        "title": "Ship",
        "web_url": url,
    }
    replies.extend([[mr], {**mr, "head_pipeline": {"status": pipeline}}])
    assert read(repo) == {
        **EMPTY,
        "review": {
            "provider": "gitlab",
            "number": 142,
            "title": "Ship",
            "target": "main",
            "url": url,
            "status": expected,
        },
    }
    endpoint = "https://gitlab.example/api/v4/projects/group%2Fsub%2Frepo/merge_requests"
    assert [str(r.url).split("?")[0] for r in requests] == [endpoint, endpoint + "/142"]
    assert requests[0].url.params["source_branch"] == "feat/a"
    assert requests[0].url.params["state"] == "opened"
    assert all(r.headers["PRIVATE-TOKEN"] == "fixture-gitlab-token" for r in requests)


@pytest.mark.parametrize(
    "checks,expected",
    [
        (["success", "failure"], "failed"),
        (["success"], "passing"),
        (["in_progress"], "running"),
        (["cancelled"], "canceled"),
        (["queued"], "pending"),
        ([], "pending"),
    ],
)
def test_github_review(repo, provider, checks, expected):
    """D5: Resolve the PR for this owner and branch, aggregating checks for its exact head."""
    requests, replies = provider
    git(repo, "remote", "add", "origin", GITHUB if checks else "git@github.com:team/repo.git")
    runs = [
        {"name": str(i), "status": value, "conclusion": None}
        if value in ("queued", "in_progress")
        else {"name": str(i), "status": "completed", "conclusion": value}
        for i, value in enumerate(checks)
    ]
    replies.extend([[PR], {"total_count": len(runs), "check_runs": runs}])
    assert read(repo) == {
        **EMPTY,
        "review": {
            "provider": "github",
            "number": 42,
            "title": "Ship",
            "target": "main",
            "url": PR["html_url"],
            "status": expected,
        },
    }
    base = "https://api.github.com/repos/team/repo"
    assert [str(r.url).split("?")[0] for r in requests] == [base + "/pulls", f"{base}/commits/{SHA}/check-runs"]
    assert requests[0].url.params["head"] == "team:feat/a"
    assert requests[0].url.params["state"] == "open"
    assert all(r.headers["Authorization"].split()[-1] == "fixture-github-token" for r in requests)


@pytest.mark.parametrize(
    "reply",
    [
        [],
        {"bad": True},
        httpx2.ConnectError("offline"),
        httpx2.ReadTimeout("timeout"),
        httpx2.Response(403),
        httpx2.Response(302, headers={"Location": "https://other.invalid"}),
        *[[{**PR, "html_url": url}] for url in ("javascript:alert(1)", "https:///bad", "https://user:pw@github.com/p")],
    ],
)
def test_review_failure_is_local_only(repo, provider, caplog, reply):
    """D6: Preserve local data without secrets or redirects on bad and unavailable responses."""
    requests, replies = provider
    put(repo, "specs/local.md")
    git(repo, "remote", "add", "origin", "https://user:fixture-private@github.com/team/repo.git")
    replies.extend([reply, {"check_runs": []}])
    result = read(repo)
    assert result == {**EMPTY, "specs": ["specs/local.md"]}
    assert requests and all(request.url.host == "api.github.com" for request in requests)
    for secret in ("fixture-private", "fixture-github-token", "fixture-gitlab-token"):
        assert secret not in caplog.text + str(result) + str([r.url for r in requests])


def test_unsupported_or_unconfigured_remote(repo, provider, monkeypatch):
    """D2, D6: No provider requests for similar hosts, detached HEAD or absent credentials."""
    requests, _ = provider
    git(repo, "remote", "add", "origin", "https://github.com.invalid/team/repo.git")
    assert read(repo) == EMPTY
    git(repo, "remote", "set-url", "origin", GITHUB)
    git(repo, "switch", "--detach")
    assert read(repo) == EMPTY
    git(repo, "switch", "feat/a")
    monkeypatch.delenv("GITHUB_TOKEN")
    assert read(repo) == EMPTY
    assert requests == []


def test_cache_boundaries(repo, provider, monkeypatch):
    """D7: Deduplicate concurrent misses, invalidate by branch and root, honor both TTLs."""
    requests, replies = provider
    replies.extend([[] for _ in range(4)])
    git(repo, "remote", "add", "origin", GITHUB)
    second = repository(repo.parent, "second")
    commit(second, "base")
    git(second, "switch", "-c", "feat/a")
    git(second, "remote", "add", "origin", GITHUB)
    now = 100
    monkeypatch.setattr(context_links, "monotonic", lambda: now)
    cache = context_links.ContextLinks()

    async def exercise():
        """D7: Advance only the snapshot clock while the same cache serves several sessions."""
        nonlocal now

        def get(root):
            """D7: Request one checkout from the shared cache."""
            return cache.get(str(root), repo.parent / "state")

        assert await asyncio.gather(get(repo), get(repo)) == [EMPTY, EMPTY]
        put(repo, "specs/added.md")
        now += 10
        assert await get(repo) == EMPTY
        now += 11
        fresh = {**EMPTY, "specs": ["specs/added.md"]}
        assert await get(repo) == fresh
        assert len(requests) == 1
        assert await get(second) == EMPTY
        git(second, "switch", "-c", "next")
        now += 21
        assert await get(second) == EMPTY
        now += 19
        assert await get(repo) == fresh
        assert [r.url.params["head"] for r in requests] == ["team:feat/a", "team:feat/a", "team:next", "team:feat/a"]

    asyncio.run(exercise())


def test_board_independent_of_context(flotilla, repo):
    """D8: Board polling starts no context work and completes during a blocked provider read."""
    entered, release = threading.Event(), threading.Event()

    class Provider(BaseHTTPRequestHandler):
        """D8: Hold the MR list until the board has responded."""

        def do_GET(self):
            """D8: Return no open requests after the test releases this lookup."""
            entered.set()
            release.wait(8)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        git(repo, "remote", "add", "origin", origin + "/team/repo.git")
        seed_events(flotilla, [session_event("writer", repo)])
        flotilla.start_server(GITLAB_URL=origin, GITLAB_TOKEN="fixture-token")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert flotilla.http("/api/board")[0] == 200
            assert not entered.is_set()
            with ThreadPoolExecutor(2) as pool:
                try:
                    pending = pool.submit(flotilla.http, ENDPOINT)
                    assert entered.wait(2)
                    assert pool.submit(flotilla.http, "/api/board").result(timeout=2)[0] == 200
                    assert not pending.done()
                finally:
                    release.set()
                assert json.loads(pending.result()[2]) == EMPTY
        finally:
            server.shutdown()
            thread.join(5)


def test_github_failure_on_second_page(repo, provider):
    """D5: Include a failing 101st check when aggregating the PR head."""
    requests, replies = provider
    git(repo, "remote", "add", "origin", GITHUB)
    passing = [{"name": str(i), "status": "completed", "conclusion": "success"} for i in range(100)]
    failed = {"name": "last", "status": "completed", "conclusion": "failure"}
    replies.extend([[PR], {"total_count": 101, "check_runs": passing}, {"total_count": 101, "check_runs": [failed]}])
    assert read(repo)["review"]["status"] == "failed"
    assert requests[2].url.params["page"] == "2"
    assert requests[2].url.path == f"/repos/team/repo/commits/{SHA}/check-runs"


def test_github_upstream_with_mirror_origin(repo, provider):
    """D5: Use an eligible upstream when origin points to an unsupported mirror."""
    requests, replies = provider
    git(repo, "remote", "add", "origin", "https://mirror.invalid/team/repo.git")
    git(repo, "remote", "add", "upstream", GITHUB)
    replies.extend([[PR], {"total_count": 0, "check_runs": []}])
    assert read(repo)["review"] == {
        "provider": "github",
        "number": 42,
        "title": "Ship",
        "target": "main",
        "url": PR["html_url"],
        "status": "pending",
    }
    assert [r.url.host for r in requests] == ["api.github.com", "api.github.com"]


def test_malformed_compressed_provider_response_and_cache_eviction(repo, monkeypatch):
    """D6: Decompression errors degrade to review=None and failing cache tasks evict cleanly."""
    git(repo, "remote", "add", "origin", GITHUB)
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    calls = [0]

    async def responder(self, request):
        calls[0] += 1
        return httpx2.Response(200, headers={"Content-Encoding": "gzip"}, content=b"not-gzip")

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", responder)
    cache = context_links.ContextLinks()
    result = asyncio.run(cache.get(str(repo), repo.parent / "state"))
    assert result["review"] is None
    assert calls[0] == 1

    # Also verify _cached evicts a failed task instead of pinning the exception for TTL.
    attempts = [0]

    async def flaky():
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("boom")
        return "ok"

    async def check_eviction():
        store = {}
        with pytest.raises(RuntimeError, match="boom"):
            await context_links.ContextLinks._cached(store, "k", 60, flaky)
        assert "k" not in store
        assert await context_links.ContextLinks._cached(store, "k", 60, flaky) == "ok"
        assert attempts[0] == 2

    asyncio.run(check_eviction())
