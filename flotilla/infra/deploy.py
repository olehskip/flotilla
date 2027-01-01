"""Read the deployed page and runner versions and compare Git revisions."""

import json
import os
import re
import shutil
from pathlib import Path

from flotilla.infra.subproc import capture_command

CHANGES_LIMIT = 10
COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")
GIT_TIMEOUT_S = 10
UNKNOWN = {"changes": [], "more": 0, "history": "unknown"}
RUNNER_CODE_PATHS = ("flotilla", "prompts", "bin", "pyproject.toml", "uv.lock")
CODE_COMMITS: dict[tuple[str, str], str] = {}


def page_version(dist: Path) -> dict | None:
    """Return a valid page build with its optional commit."""
    try:
        data = json.loads((dist / "version.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    build = data.get("build") if isinstance(data, dict) else None
    if not isinstance(build, str) or not build:
        return None
    commit = data.get("commit")
    return {"build": build, "commit": commit if isinstance(commit, str) else None}


async def git(repo: Path, *args: str) -> tuple[int, str]:
    """Return Git's exit code and stdout or (-1, "") on launch failure or timeout."""
    code, stdout, _ = await capture_command(
        "git", "-C", str(repo), *args, timeout=GIT_TIMEOUT_S
    )
    return code, stdout.decode(errors="replace")


async def full_id(repo: Path, commit: str) -> str | None:
    """Resolve a commit to a full id."""
    code, out = await git(
        repo,
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{commit}^{{commit}}",
    )
    return None if code else out.strip() or None


async def commit_subjects(
    repo: Path, since: str, until: str, limit: int = CHANGES_LIMIT
) -> dict:
    """List commits unique to until, with a count of omitted subjects and a history classification."""
    try:
        if not (COMMIT_ID.fullmatch(since) and COMMIT_ID.fullmatch(until)):
            return dict(UNKNOWN)
        start, end = await full_id(repo, since), await full_id(repo, until)
        if start is None or end is None:
            return dict(UNKNOWN)
        span = f"{start}..{end}"
        code, count = await git(repo, "rev-list", "--count", span)
        if code != 0:
            return dict(UNKNOWN)
        code, log = await git(
            repo, "log", f"--max-count={max(limit, 0)}", "--format=%H%x1f%B%x1e", span
        )
        if code != 0:
            return dict(UNKNOWN)
        ancestor, _ = await git(repo, "merge-base", "--is-ancestor", start, end)
        if ancestor not in (0, 1):
            return dict(UNKNOWN)
        changes = []
        for record in log.split("\x1e"):
            commit, sep, message = record.strip("\n").partition("\x1f")
            if sep:
                lines = message.strip().splitlines()
                changes.append({"commit": commit, "subject": lines[0] if lines else ""})
        return {
            "changes": changes,
            "more": max(int(count.strip()) - len(changes), 0),
            "history": "linear" if ancestor == 0 else "diverged",
        }
    except Exception:  # noqa: BLE001 - revision metadata is best effort
        return dict(UNKNOWN)


async def code_revision(repo: Path, commit: str | None) -> str | None:
    """Cache successful lookups of the last runner code change at or before commit."""
    try:
        if not (isinstance(commit, str) and COMMIT_ID.fullmatch(commit)):
            return None
        if (
            "FLOTILLA_TEST_CODE_COMMIT" in os.environ
            and commit == os.environ.get("FLOTILLA_TEST_COMMIT")
            and str(repo) == os.environ.get("FLOTILLA_TEST_REPO")
            and shutil.which("git") == os.environ.get("FLOTILLA_TEST_GIT_PATH")
        ):
            return os.environ["FLOTILLA_TEST_CODE_COMMIT"] or None
        key = (str(repo), commit)
        if key not in CODE_COMMITS:
            code, out = await git(
                repo, "log", "-1", "--format=%H", commit, "--", *RUNNER_CODE_PATHS
            )
            found = out.strip()
            if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", found):
                return None
            CODE_COMMITS[key] = found
        return CODE_COMMITS[key]
    except Exception:  # noqa: BLE001 - revision metadata is best effort
        return None
