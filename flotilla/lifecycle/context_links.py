"""Read session Git, review and spec context."""

import asyncio
import os
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlsplit

import httpx2 as httpx

from flotilla.infra import artifacts
from flotilla.lifecycle import git_work
from flotilla.lifecycle.worktrees import canonical_remote
from flotilla.telemetry.watch_checks import request_json, service_origin
from flotilla.telemetry.watchers import RetryCheck


def _local(directory: str | None, state: Path) -> tuple[dict, tuple | None]:
    """Inspect the working directory without contacting a remote."""
    result = {"ahead": 0, "behind": 0, "specs": []}
    try:
        index = artifacts.discover(directory, state, specs_only=True)
        result["specs"] = [row["path"] for row in index["specs"]]
    except (OSError, artifacts.ArtifactError):
        pass
    if not directory or not (root := git_work.repository(Path(directory))):
        return result, None
    branch = git_work.git(root, "branch", "--show-current")
    if not branch:
        return result, None
    counts = git_work.git(
        root, "rev-list", "--left-right", "--count", "HEAD...@{upstream}"
    )
    if counts:
        result["ahead"], result["behind"] = map(int, counts.split())
    remotes = git_work.git(root, "config", "--get-regexp", r"^remote\..*\.url$")
    urls = {}
    for line in remotes.splitlines():
        key, _, url = line.partition(" ")
        if remote := canonical_remote(url):
            urls[key.removeprefix("remote.").removesuffix(".url")] = remote
    if not urls:
        return result, None
    tracking = git_work.git(root, "config", "--get", f"branch.{branch}.remote")
    ordered = dict.fromkeys((tracking, "origin", *urls))
    return result, (root, branch, tuple(urls[key] for key in ordered if key in urls))


def _review(provider, number, title, target, url, host, token):
    """Admit only public review fields and credential-free provider links."""
    if (
        type(number) is not int
        or number < 1
        or not all(
            isinstance(value, str) and value and token not in value
            for value in (title, target, url)
        )
    ):
        raise ValueError
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or parsed.hostname != host
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or "\\" in url
        or any(c.isspace() or ord(c) < 32 for c in url)
    ):
        raise ValueError
    _ = parsed.port
    return {
        "provider": provider,
        "number": number,
        "title": title,
        "target": target,
        "url": url,
    }


async def _gitlab(host, project, branch, base, token):
    """Look up the open merge request and the pipeline for its head."""
    endpoint = (
        f"{base.rstrip('/')}/api/v4/projects/{quote(project, safe='')}/merge_requests"
    )
    headers = {"PRIVATE-TOKEN": token}
    rows = await request_json(
        endpoint, headers, {"state": "opened", "source_branch": branch}
    )
    if not isinstance(rows, list):
        return None
    for row in rows:
        if (
            row.get("state", "opened") != "opened"
            or row.get("source_branch", branch) != branch
        ):
            continue
        if row.get("source_project_id", row.get("target_project_id")) != row.get(
            "target_project_id"
        ):
            continue
        review = _review(
            "gitlab",
            row["iid"],
            row["title"],
            row["target_branch"],
            row["web_url"],
            host,
            token,
        )
        if "head_pipeline" not in row:
            row = await request_json(f"{endpoint}/{review['number']}", headers)
            if row.get("state", "opened") != "opened":
                continue
        status = git_work.mr_metadata(row)["pipeline_status"]
        review["status"] = {
            "success": "passing",
            "running": "running",
            "failed": "failed",
            "canceled": "canceled",
        }.get(status, "pending")
        return review
    return None


async def _check_status(url, headers):
    """Summarize every reported page of GitHub checks, stopping on failure."""
    states = set()
    seen = 0
    expected = None
    page = 1
    while True:
        data = await request_json(url, headers, {"per_page": 100, "page": page})
        checks = data["check_runs"]
        if not isinstance(checks, list):
            raise TypeError
        total = data.get("total_count", len(checks))
        if expected is not None and total != expected:
            raise ValueError
        expected = total
        if type(total) is not int or total < seen + len(checks):
            raise ValueError
        for check in checks:
            if check["status"] == "completed":
                state = {
                    "success": "passing",
                    "skipped": "passing",
                    "neutral": "passing",
                    "cancelled": "canceled",
                }.get(check["conclusion"], "failed")
                if state == "failed":
                    return state
                states.add(state)
            else:
                states.add("running" if check["status"] == "in_progress" else "pending")
        seen += len(checks)
        if seen == total:
            break
        if not checks:
            raise ValueError
        page += 1
    return next(
        (
            state
            for state in ("running", "canceled", "pending", "passing")
            if state in states
        ),
        "pending",
    )


async def _github(host, project, branch, token):
    """Look up a pull request and checks on its head commit."""
    endpoint = f"https://api.github.com/repos/{project}"
    headers = {"Authorization": f"Bearer {token}"}
    owner = project.split("/")[0]
    rows = await request_json(
        f"{endpoint}/pulls", headers, {"state": "open", "head": f"{owner}:{branch}"}
    )
    if not isinstance(rows, list):
        return None
    for row in rows:
        if (
            row.get("state", "open") != "open"
            or row["head"].get("ref", branch) != branch
        ):
            continue
        review = _review(
            "github",
            row["number"],
            row["title"],
            row["base"]["ref"],
            row["html_url"],
            host,
            token,
        )
        sha = row["head"]["sha"]
        if not isinstance(sha, str) or not sha.isalnum():
            return None
        review["status"] = await _check_status(
            f"{endpoint}/commits/{sha}/check-runs", headers
        )
        return review
    return None


def _credentials():
    """Load optional provider configuration outside the event loop."""
    github = os.environ.get("GITHUB_TOKEN", "").strip()
    try:
        base, token = git_work.gitlab_credentials()
        if token:
            return github, service_origin(base), token
    except ValueError:
        pass
    return github, "", ""


async def _remote(branch, remotes):
    """Choose the first configured provider, skipping unsupported mirrors."""
    try:
        async with asyncio.timeout(5):
            github, base, token = await asyncio.to_thread(_credentials)
            for host, project in remotes:
                if host == "github.com" and github and project.count("/") == 1:
                    return await _github(host, project, branch, github)
                if token and host == urlsplit(base).hostname:
                    return await _gitlab(host, project, branch, base, token)
            return None
    except (
        RetryCheck,
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ):
        return None


class ContextLinks:
    """Cache session context outside board polling."""

    def __init__(self):
        """Keep directory discovery and per-branch reviews on separate timers."""
        self.local = {}
        self.reviews = {}

    @staticmethod
    async def _cached(cache, key, ttl, load):
        """Share in-flight work even when a waiting client disconnects."""
        now = monotonic()
        for old, (expires, task) in list(cache.items()):
            if task.done() and (
                expires <= now or task.cancelled() or task.exception() is not None
            ):
                del cache[old]
        if key not in cache:
            task = asyncio.create_task(load())

            def _cleanup(done: asyncio.Task) -> None:
                if done.cancelled() or done.exception() is not None:
                    entry = cache.get(key)
                    if entry is not None and entry[1] is done:
                        del cache[key]

            task.add_done_callback(_cleanup)
            cache[key] = now + ttl, task
        return await asyncio.shield(cache[key][1])

    async def get(self, directory: str | None, state: Path) -> dict:
        """Return the directory's current context links."""
        local, key = await self._cached(
            self.local,
            (directory, state),
            20,
            lambda: asyncio.to_thread(_local, directory, state),
        )
        review = None
        if key:
            _, branch, remotes = key
            review = await self._cached(
                self.reviews, key, 60, lambda: _remote(branch, remotes)
            )
        return {**local, "review": review}
