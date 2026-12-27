"""specs/stale-code-commit.md D1-D3: deploy.code_revision on a temp git repo, its None cases, and its cache.

Every commit id here carries a fresh uuid in its content, so no id is cached by an earlier test in the process."""

import asyncio
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from flotilla.infra import deploy

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git_run(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        text=True,
        env=ENV,
    )
    return done.stdout.strip()


def commit_file(repo: Path, path: str, tag: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{tag} {uuid.uuid4().hex}\n", encoding="utf-8")
    git_run(repo, "add", path)
    git_run(repo, "commit", "-q", "-m", f"{tag} {uuid.uuid4().hex}")
    return git_run(repo, "rev-parse", "HEAD")


@pytest.fixture
def stale_repo(tmp_path: Path) -> dict:
    """The D1 repo: A flotilla/, B frontend/, C docs/, D prompts/, E uv.lock, F README.md, in that order."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git_run(repo, "init", "-q")
    ids = {
        "repo": repo,
        "A": commit_file(repo, "flotilla/x.py", "A"),
        "B": commit_file(repo, "frontend/a.ts", "B"),
        "C": commit_file(repo, "docs/b.md", "C"),
        "D": commit_file(repo, "prompts/p.md", "D"),
        "E": commit_file(repo, "uv.lock", "E"),
        "F": commit_file(repo, "README.md", "F"),
    }
    return ids


@pytest.fixture
def git_calls(monkeypatch) -> list:
    """Count the git runs deploy.code_revision makes, through deploy.git, and let them run."""
    calls: list = []
    real = deploy.git

    async def counted(repo, *args):
        calls.append(args)
        return await real(repo, *args)

    monkeypatch.setattr(deploy, "git", counted)
    return calls


# ---- D1: the code commit of each commit of the shared repo


@pytest.mark.parametrize(
    "x, expected",
    [("A", "A"), ("B", "A"), ("C", "A"), ("D", "D"), ("E", "E"), ("F", "E")],
)
def test_d1_code_revision_is_the_last_runner_code_commit_at_or_before(stale_repo, x, expected):
    """D1: code_revision(repo, X) is the last commit at or before X that changed flotilla/, prompts/, bin/, pyproject.toml or uv.lock, as a full 40-character id."""
    got = asyncio.run(deploy.code_revision(stale_repo["repo"], stale_repo[x]))
    assert got == stale_repo[expected], (x, got)
    assert len(got) == 40


# ---- D2: None, and no raise, for each case the spec lists


def test_d2_a_commit_the_repo_lacks_gives_none(stale_repo):
    """D2: a commit the repo lacks ("f"*40) gives None, and git does run for it."""
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], "f" * 40)) is None


def test_d2_commit_none_gives_none_without_git(stale_repo, git_calls):
    """D2: commit None gives None; no git runs."""
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], None)) is None
    assert git_calls == []


@pytest.mark.parametrize("bad", ["HEAD", "abc", "--all"])
def test_d2_a_commit_that_is_not_hex_gives_none_without_git(stale_repo, git_calls, bad):
    """D2: "HEAD", "abc" and "--all" are not 7 to 40 lowercase hex digits, so code_revision gives None and git does not run."""
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], bad)) is None
    assert git_calls == [], git_calls


def test_d2_a_folder_that_is_not_a_git_repo_gives_none(stale_repo, tmp_path):
    """D2: a repo argument that is a folder but not a git repo gives None."""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert asyncio.run(deploy.code_revision(plain, stale_repo["B"])) is None


def test_d2_git_not_on_path_gives_none(stale_repo, tmp_path, monkeypatch):
    """D2: with git not on PATH, code_revision gives None and does not raise."""
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], stale_repo["B"])) is None


def test_d2_git_past_the_timeout_gives_none_quickly(stale_repo, tmp_path, monkeypatch):
    """D2: a git that runs past deploy.GIT_TIMEOUT_S gives None, and never raises."""
    fake_bin = tmp_path / "slow-bin"
    fake_bin.mkdir()
    slow = fake_bin / "git"
    slow.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    slow.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(deploy, "GIT_TIMEOUT_S", 0.3)
    started = time.monotonic()
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], stale_repo["B"])) is None
    assert time.monotonic() - started < 15


# ---- D3: the cache


def test_d3_second_call_for_the_same_commit_runs_no_git(stale_repo, git_calls):
    """D3: a second code_revision(repo, B) in the same process runs no git; the counting stub on deploy.git sees one call."""
    first = asyncio.run(deploy.code_revision(stale_repo["repo"], stale_repo["B"]))
    assert first == stale_repo["A"]
    assert len(git_calls) == 1, git_calls
    second = asyncio.run(deploy.code_revision(stale_repo["repo"], stale_repo["B"]))
    assert second == stale_repo["A"]
    assert len(git_calls) == 1, git_calls


def test_d3_a_none_result_is_not_cached(stale_repo, git_calls):
    """D3: after "f"*40 gives None, a second call runs git again (None is not cached)."""
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], "f" * 40)) is None
    assert len(git_calls) == 1, git_calls
    assert asyncio.run(deploy.code_revision(stale_repo["repo"], "f" * 40)) is None
    assert len(git_calls) == 2, git_calls
