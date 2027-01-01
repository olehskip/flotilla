"""Manage local Git checkouts and inspect their live status."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections import Counter
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from flotilla.infra import subproc
from flotilla.lifecycle import git_work
from flotilla.log import now_ts

if TYPE_CHECKING:
    from flotilla.server import Server

TRIAGE_CATEGORIES = ("safe_to_prune", "dirty", "unmerged", "orphan")

ENV_FIELDS = {
    "FLOTILLA_WORKTREE_PATH": "path",
    "FLOTILLA_WORKTREE_REPO": "repo",
    "FLOTILLA_WORKTREE_BRANCH": "branch",
    "FLOTILLA_WORKTREE_BASE": "base",
}


class WorktreeError(ValueError):
    """Report a refused worktree operation."""


async def _git_full(
    repo: str | None, *args: str, timeout: float = 5, isolated: bool = False
) -> tuple[int, str, str]:
    """Run Git with hooks disabled, reaping the child even on cancellation."""
    argv, env = git_work.git_command(repo, args, worktree=True, isolated=isolated)
    try:
        process = await subproc.spawn(argv, stdin=None, env=env)
    except OSError as error:
        return 2, "", str(error)
    result = await subproc.communicate(process, timeout)
    if result is None:
        return 124, "", "Git clone timed out" if repo is None else "Git timed out"
    out, err = result
    return process.returncode, os.fsdecode(out), os.fsdecode(err)


async def git(
    repo: str | None, *args: str, timeout: float = 5, isolated: bool = False
) -> tuple[int, str]:
    """Run a bounded Git command with literal arguments, omitting -C for clones."""
    code, out, err = await _git_full(repo, *args, timeout=timeout, isolated=isolated)
    return code, out if code == 0 else err


async def _checked(repo, args, error="", **options):
    """Raise the operation-specific error when Git rejects a required step."""
    code, output = await git(repo, *args, **options)
    if code:
        raise WorktreeError(error + output.strip())
    return output


async def discover(repo: str) -> list[dict]:
    """Read Git worktree metadata using NUL-delimited records."""
    args = ("worktree", "list", "--porcelain", "-z")
    output = await _checked(repo, args, f"cannot list worktrees in {repo}: ")
    rows = []
    for block in output.split("\0\0"):
        fields = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
        if "worktree" in fields:
            path = Path(fields["worktree"])
            rows.append(
                {
                    "path": str(path.resolve()),
                    "registered_path": fields["worktree"],
                    "branch": fields.get("branch", "").removeprefix("refs/heads/")
                    or None,
                    "tip": fields.get("HEAD"),
                    "stale": "prunable" in fields or not path.is_dir(),
                    "lock": fields.get("locked"),
                }
            )
    return rows


_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
_SCP_RE = re.compile(r"([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):(.+)")
_SCP_BASE_RE = re.compile(r"([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):(.*)")
_REPO_HINT = "repo must be a local Git folder, a GitLab path (e.g. group/project), or a git@ / https:// URL"


def _valid_host(host: str) -> bool:
    """Return whether host is a safe lowercase hostname without traversal."""
    return bool(host) and ".." not in host and bool(_HOST_RE.fullmatch(host))


def _safe_repo_path(
    raw: str, *, min_segments: int = 1, allow_leading_slash: bool = True
) -> str | None:
    """Normalize and validate slash-separated repository path segments."""
    text = raw.removeprefix("/") if allow_leading_slash else raw
    text = text.removesuffix("/").removesuffix(".git")
    segments = text.split("/")
    return (
        text
        if len(segments) >= min_segments
        and all(map(git_work.REPO_SEGMENT.fullmatch, segments))
        else None
    )


def _normalize_file_url(url: str) -> str:
    """Compare local remote paths without trailing slashes or a Git suffix."""
    return url.strip().rstrip("/").removesuffix(".git").rstrip("/")


def _safe_urlsplit(url: str):
    """Parse a URL with urlsplit, returning None on malformed bracketed/IPv6 syntax."""
    try:
        return urlsplit(url)
    except ValueError:
        return None


def canonical_remote(url: str) -> tuple[str, str] | None:
    """Parse a Git remote URL into canonical (host, repo_path), or None."""
    raw = url.strip() if isinstance(url, str) else ""
    if (
        not raw
        or raw.startswith("-")
        or any(ord(ch) < 32 or ch.isspace() for ch in raw)
    ):
        return None
    if raw.lower().startswith(("file:", "ext::")):
        return None
    if "://" in raw:
        parsed = _safe_urlsplit(raw)
        if (
            not parsed
            or parsed.scheme.lower() not in ("ssh", "https", "http")
            or parsed.query
            or parsed.fragment
        ):
            return None
        host, path = (parsed.hostname or "").lower(), parsed.path
    elif match := _SCP_RE.fullmatch(raw):
        host, path = match.group(2).lower(), match.group(3)
    else:
        return None
    repo_path = _safe_repo_path(path)
    return (host, repo_path) if repo_path and _valid_host(host) else None


def _remote_spec(spec: str) -> tuple[str, str, str] | str | None:
    """Distinguish full remotes from slugs without consulting credentials."""
    raw = spec.strip() if isinstance(spec, str) else ""
    if not raw or raw.startswith(("/", "./", "../", "~", "-")):
        return None
    if parsed := canonical_remote(raw):
        return *parsed, raw.rstrip("/")
    return _safe_repo_path(raw, min_segments=2, allow_leading_slash=False)


def is_remote_repo_spec(spec: str) -> bool:
    """Recognize Git URLs and GitLab paths."""
    return _remote_spec(spec) is not None


def _base_url_for_slug(slug: str) -> tuple[str, str, str]:
    """Resolve a bare GitLab slug using FLOTILLA_GIT_BASE_URL or GITLAB_URL."""
    base_url = (os.environ.get("FLOTILLA_GIT_BASE_URL") or "").strip()
    if base_url:
        invalid = WorktreeError(f"invalid FLOTILLA_GIT_BASE_URL: {base_url!r}")
        if "://" in base_url:
            parsed = _safe_urlsplit(base_url)
            if parsed is None:
                raise invalid
            local = base_url.lower().startswith("file://")
            if not local and parsed.scheme.lower() not in ("ssh", "https", "http"):
                raise WorktreeError(f"unsupported FLOTILLA_GIT_BASE_URL: {base_url!r}")
            host = (parsed.hostname or ("local" if local else "")).lower()
            if not _valid_host(host):
                raise invalid
            url = f"{base_url.rstrip('/')}/{slug}"
            if local:
                return host, slug, url
            prefix = parsed.path.strip("/")
            return host, f"{prefix}/{slug}" if prefix else slug, f"{url}.git"
        match = _SCP_BASE_RE.fullmatch(base_url)
        if not match or not _valid_host(host := match.group(2).lower()):
            raise invalid
        prefix = match.group(3).strip("/")
        full_path = f"{prefix}/{slug}" if prefix else slug
        return host, full_path, f"{match.group(1)}@{host}:{full_path}.git"

    gitlab_url, _ = git_work.gitlab_credentials()
    if gitlab_url:
        parsed = _safe_urlsplit(gitlab_url.strip())
        host = (parsed.hostname or "").lower() if parsed is not None else ""
        if _valid_host(host):
            return host, slug, f"git@{host}:{slug}.git"
    raise WorktreeError(
        "cannot resolve GitLab repo path without FLOTILLA_GIT_BASE_URL or GITLAB_URL; "
        f"set one of them or provide a full URL or local folder ({_REPO_HINT})"
    )


def parse_remote_repo(spec: str) -> tuple[str, str, str] | None:
    """Parse a remote Git URL or GitLab path into (host, repo_path, clone_url), or None."""
    parsed = _remote_spec(spec)
    return _base_url_for_slug(parsed) if isinstance(parsed, str) else parsed


def _origin_matches(origin: str, host: str, repo_path: str) -> bool:
    """Return whether a checkout's origin URL matches (host, repo_path)."""
    if canonical_remote(origin) == (host, repo_path):
        return True
    base_url = (os.environ.get("FLOTILLA_GIT_BASE_URL") or "").strip()
    if base_url.lower().startswith("file://"):
        parsed = _safe_urlsplit(base_url)
        if parsed is None:
            return False
        base_host = (parsed.hostname or "local").lower()
        if host == base_host and origin.strip().lower().startswith("file://"):
            expected = _normalize_file_url(f"{base_url.rstrip('/')}/{repo_path}")
            return _normalize_file_url(origin) == expected
    return False


async def find_local_checkout(
    server: "Server", host: str, repo_path: str
) -> str | None:
    """Find an existing local checkout whose origin remote matches (host, repo_path)."""
    candidates = {}

    def add_candidate(path: Path) -> None:
        """Keep the original search order while deduplicating canonical paths."""
        try:
            resolved = path.expanduser().resolve()
        except (OSError, RuntimeError):
            return
        if str(resolved) not in candidates and resolved.is_dir():
            candidates[str(resolved)] = None

    for collection, fields in (
        ("sessions", ("repo", "dir")),
        ("worktrees", ("repo", "path")),
    ):
        for row in server.log.board.get(collection, {}).values():
            for field in fields:
                if value := row.get(field):
                    add_candidate(Path(value))

    repos_root = server.config.repos_dir
    if repos_root.is_dir():
        direct = repos_root / host / repo_path
        if (direct / ".git").exists():
            add_candidate(direct)
        for current_root, dirnames, filenames in os.walk(repos_root):
            if ".git" in dirnames or ".git" in filenames:
                add_candidate(Path(current_root))
                dirnames[:] = []
                continue
            dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))

    home_entries = []
    with suppress(OSError):
        home_entries = sorted(Path.home().iterdir(), key=lambda entry: entry.name)
    for entry in home_entries:
        if (
            not entry.name.startswith(".")
            and entry.is_dir()
            and (entry / ".git").exists()
        ):
            add_candidate(entry)

    for candidate in candidates:
        code, output = await git(candidate, "remote", "get-url", "origin", timeout=2)
        if not code and _origin_matches(output.strip(), host, repo_path):
            with suppress(WorktreeError):
                return await repository(candidate)
    return None


async def resolve_repo(
    server: "Server",
    spec: str,
    *,
    allow_clone: bool = True,
    base_dir: Path | None = None,
) -> str:
    """Resolve a local path, GitLab repo path, or Git URL to a primary repository path."""
    if not isinstance(spec, str):
        raise WorktreeError(_REPO_HINT)
    raw = spec.strip()
    if (
        not raw
        or raw.startswith("-")
        or any(ord(ch) < 32 for ch in raw)
        or ".." in raw.replace("\\", "/").split("/")
    ):
        raise WorktreeError(f"invalid repo {spec!r}: {_REPO_HINT}")
    if raw.lower().startswith(("file:", "ext::")):
        raise WorktreeError(f"unsupported repo transport {spec!r}: {_REPO_HINT}")
    if raw.startswith(("/", "~", "./")):
        local_path = (
            str(base_dir / raw)
            if raw.startswith("./") and base_dir is not None
            else raw
        )
        return await repository(local_path)
    if canonical_remote(raw) is None and "://" not in raw:
        candidate = (base_dir / raw) if base_dir is not None else Path(raw)
        if candidate.exists():
            return await repository(str(candidate))

    parsed = parse_remote_repo(raw)
    if parsed is None:
        raise WorktreeError(f"cannot resolve repo {spec!r}: {_REPO_HINT}")
    host, repo_path, clone_url = parsed
    existing = await find_local_checkout(server, host, repo_path)
    if existing is not None:
        return existing
    if not allow_clone:
        raise WorktreeError(f"no local checkout found for {spec!r}")

    repos_root = server.config.repos_dir.resolve()
    target = (repos_root / host / repo_path).resolve()
    if target == repos_root or not target.is_relative_to(repos_root):
        raise WorktreeError(f"clone target escapes repos_dir: {spec!r}")
    if target.exists() or target.is_symlink():
        raise WorktreeError(f"clone destination already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    timeout = float(os.environ.get("FLOTILLA_GIT_CLONE_TIMEOUT", "120"))
    try:
        args = ("clone", "--", clone_url, str(target))
        await _checked(None, args, f"cannot clone {spec}: ", timeout=timeout)
        return await repository(str(target))
    except (WorktreeError, OSError, asyncio.CancelledError):
        shutil.rmtree(target, ignore_errors=True)
        raise


async def repository(path: str) -> str:
    """Resolve a local checkout to the canonical primary repository path."""
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise WorktreeError("repo must be a local Git directory")
    try:
        folder = str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError) as error:
        raise WorktreeError(f"cannot resolve Git directory {path}: {error}") from error
    code, _ = await git(folder, "rev-parse", "--show-toplevel")
    if code:
        raise WorktreeError(f"{path} is not a git repository")
    rows = await discover(folder)
    if not rows:
        raise WorktreeError(f"no Git worktrees found in {path}")
    return rows[0]["path"]


async def _verify(repo, ref, obj_type="commit", **options):
    """Peel a literal ref to the requested Git object type."""
    args = ("rev-parse", "--verify", "--end-of-options", f"{ref}^{{{obj_type}}}")
    code, output = await git(repo, *args, **options)
    return None if code else output.strip()


async def commit(repo: str, ref: str) -> str | None:
    """Resolve a ref to a commit without treating it as an option."""
    return await _verify(repo, ref)


async def default_base(repo: str) -> str:
    """Choose local main, a locally known remote default, or primary HEAD."""
    if await commit(repo, "refs/heads/main"):
        return "main"
    code, output = await git(
        repo, "for-each-ref", "--format=%(refname) %(symref)", "refs/remotes"
    )
    if code == 0:
        refs = sorted(
            output.splitlines(),
            key=lambda line: not line.startswith("refs/remotes/origin/"),
        )
        for line in refs:
            ref, _, target = line.partition(" ")
            if ref.endswith("/HEAD") and target and await commit(repo, target):
                return ref.removeprefix("refs/remotes/")
    return "HEAD"


async def base_tip(repo: str, base: str) -> str | None:
    """Resolve the live comparison ref in the primary checkout."""
    if base == "main" and (tip := await commit(repo, "refs/heads/main")):
        return tip
    return await commit(repo, base)


async def check_creation(
    server: "Server",
    name: str,
    repo: str,
    *,
    base: str | None = None,
    folder: Path | None = None,
) -> tuple[str, str, str, Path, str, bool]:
    """Resolve and validate a prospective checkout without changing Git or files."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", name):
        raise WorktreeError(
            "worktree name must be 1-48 lowercase letters, digits, - or _, "
            "starting with a letter or digit"
        )
    if base is not None and (
        not isinstance(base, str)
        or not base
        or base.startswith("-")
        or "\0" in base
        or any(map(str.isspace, base))
        or (
            base != "HEAD"
            and (await git(".", "check-ref-format", "--allow-onelevel", base))[0]
        )
    ):
        raise WorktreeError("base must be a non-empty Git ref")
    repo = await repository(repo)
    selected = base if base is not None else await default_base(repo)
    revision = await base_tip(repo, selected)
    if revision is None:
        raise WorktreeError(f"base {selected!r} does not resolve to a commit in {repo}")
    target = (
        folder if folder is not None else server.config.worktrees_dir / name
    ).expanduser()
    path = target.resolve()
    branch = f"flotilla/{name}"
    preserve_dir = folder is not None and target.is_dir() and not any(target.iterdir())
    known = await discover(repo)
    if (
        Path(os.path.abspath(target)) != path
        or target.is_symlink()
        or (path.exists() and not preserve_dir)
        or any(
            item["path"] == str(path)
            for item in [*known, *server.log.board["worktrees"].values()]
        )
    ):
        raise WorktreeError(f"worktree path already exists: {path}")
    if await commit(repo, f"refs/heads/{branch}"):
        raise WorktreeError(f"branch {branch} exists in {repo}")
    return repo, selected, revision, path, branch, preserve_dir


async def create(
    server: "Server",
    name: str,
    repo: str,
    owner: str,
    *,
    base: str | None = None,
    kind: str = "session",
    parent: str | None = None,
    delegate_id: str | None = None,
    folder: Path | None = None,
) -> dict:
    """Prepare a locked checkout under the caller's lifecycle lock."""
    repo = await resolve_repo(
        server, repo, allow_clone=True, base_dir=server.config.home
    )
    repo, selected, revision, path, branch, preserve_dir = await check_creation(
        server, name, repo, base=base, folder=folder
    )
    row = {
        "id": uuid.uuid4().hex,
        "path": str(path),
        "repo": repo,
        "branch": branch,
        "base": selected,
        "base_commit": revision,
        "owner_session_id": owner,
        "parent_session_id": parent,
        "kind": kind,
        "created_ts": now_ts(),
    }
    if delegate_id is not None:
        row["delegate_id"] = delegate_id
    path.parent.mkdir(parents=True, exist_ok=True)
    ref = f"refs/heads/{branch}"
    code, error = await git(repo, "update-ref", ref, revision, "0" * len(revision))
    if code:
        if await commit(repo, ref):
            raise WorktreeError(f"branch {branch} exists in {repo}")
        raise WorktreeError(f"cannot create {branch}: {error.strip()}")
    try:
        lock = f"flotilla:{row['id']}"
        args = ("worktree", "add", "--lock", "--reason", lock, str(path), branch)
        await _checked(repo, args, f"cannot add a worktree at {path}: ", timeout=30)
    except (OSError, WorktreeError, asyncio.CancelledError):
        await rollback(row, allow_unlocked=True, preserve_dir=preserve_dir)
        raise
    return row


async def rollback(
    row: dict, *, allow_unlocked: bool = False, preserve_dir: bool = False
) -> None:
    """Remove a failed creation's checkout and delete its unchanged new ref."""
    repo, path = row["repo"], row["path"]
    entry = await registered_checkout(
        row, allow_missing=True, allow_unlocked=allow_unlocked, allow_empty=preserve_dir
    )
    if entry:
        if entry["branch"] != row["branch"]:
            raise WorktreeError(f"cannot roll back changed checkout {path}")
        args = ("worktree", "remove", "--force", "--force", path)
        await _checked(repo, args, f"cannot roll back {path}: ")
    if preserve_dir and not Path(path).exists():
        Path(path).mkdir()
    branch = row["branch"]
    args = ("update-ref", "-d", f"refs/heads/{branch}", row["base_commit"])
    await _checked(repo, args, f"cannot roll back branch {branch}: ")


def created(row: dict) -> dict:
    """Build the lifecycle event for a successful creation."""
    return {"type": "worktree_created", **row}


def contains(root: str, cwd: str | None) -> bool:
    """Check whether the canonical working directory is in a checkout."""
    return bool(cwd and Path(cwd).resolve().is_relative_to(root))


async def _resident_checkout(
    all_paths: list[str], cwd: str | None, gate: asyncio.Semaphore
) -> str | None:
    """Return the checkout path that truly owns cwd, excluding nested repos and git-ignored subdirs."""
    try:
        if not cwd:
            return None
        resolved_cwd = Path(cwd).resolve()
        best = max(
            (path for path in all_paths if resolved_cwd.is_relative_to(path)),
            key=len,
            default=None,
        )
        if best is None:
            return None
        resolved_root = Path(best).resolve()
        if resolved_cwd == resolved_root:
            return best
        cur = resolved_cwd
        while cur != resolved_root and cur != cur.parent:
            if (cur / ".git").exists():
                return None
            cur = cur.parent
        rel = str(resolved_cwd.relative_to(resolved_root))
        check_path = f"{rel}/" if not resolved_cwd.is_file() else rel
    except (OSError, ValueError):
        return None
    async with gate:
        code, _ = await git(
            best, "check-ignore", "-q", "--", check_path, timeout=1, isolated=True
        )
    return None if code == 0 else best


async def _by_path(paths, operation, gate=None, fallback=...):
    """Gather inspections in order with an optional concurrency bound and fallback."""

    async def inspect_one(path):
        """Keep failures visible unless the caller tolerates missing checkouts."""
        async with gate if gate is not None else nullcontext():
            try:
                return await operation(path)
            except WorktreeError:
                if fallback is ...:
                    raise
                return fallback

    ordered = sorted(paths)
    return dict(zip(ordered, await asyncio.gather(*map(inspect_one, ordered))))


def _contains_resolved(root: str, resolved_cwd: str) -> bool:
    if root == "/":
        return resolved_cwd.startswith("/")
    trimmed = root.rstrip("/")
    return resolved_cwd == trimmed or resolved_cwd.startswith(trimmed + "/")


def current(
    board: dict, cwd: str | None, *, resolved_cache: dict[str, str] | None = None
) -> dict | None:
    """Find the most specific managed checkout containing cwd."""
    if not cwd:
        return None
    worktrees = board.get("worktrees")
    if not worktrees:
        return None
    if resolved_cache is not None and cwd in resolved_cache:
        resolved = resolved_cache[cwd]
    else:
        resolved = os.path.realpath(cwd)
        if resolved_cache is not None:
            resolved_cache[cwd] = resolved
    rows = (
        row for row in worktrees.values() if _contains_resolved(row["path"], resolved)
    )
    return max(rows, key=lambda row: len(row["path"]), default=None)


def environment(row: dict | None) -> dict[str, str]:
    """Build the four launch variables for a managed checkout."""
    return {key: row[field] for key, field in ENV_FIELDS.items()} if row else {}


def active(board: dict, path: str) -> bool:
    """Check whether a session or delegate is using the checkout."""
    return any(
        s.get("running") and contains(path, s.get("dir"))
        for s in board["sessions"].values()
    ) or any(
        r["status"] == "running" and contains(path, r.get("cwd"))
        for r in board["delegates"].values()
    )


async def _config_absent(repo: str, pattern: str) -> bool:
    """Require Git to confirm no matching config, including included files."""
    code, _ = await git(
        repo,
        "config",
        "--includes",
        "--get-regexp",
        pattern,
        timeout=1,
        isolated=True,
    )
    return code == 1


async def safe_status_config(path: str) -> bool:
    """Check executable filters in the checkout and its initialized submodules."""
    root = Path(path).resolve()
    pending = [root]
    seen = {root}
    try:
        async with asyncio.timeout(3):
            while pending:
                checkout = pending.pop()
                if not await _config_absent(
                    str(checkout), r"^filter\..*\.(clean|process)$"
                ):
                    return False
                code, staged = await git(
                    str(checkout),
                    "ls-files",
                    "--stage",
                    "-z",
                    timeout=1,
                    isolated=True,
                )
                if code:
                    return False
                for entry in staged.split("\0"):
                    if not entry.startswith("160000 "):
                        continue
                    _, separator, relative = entry.partition("\t")
                    if not separator or not relative:
                        return False
                    child = checkout / relative
                    try:
                        (child / ".git").lstat()
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    child = child.resolve()
                    if child in seen:
                        continue
                    if len(seen) >= 16:
                        return False
                    seen.add(child)
                    pending.append(child)
    except (OSError, RuntimeError, TimeoutError):
        return False
    return True


async def dirty_count(path: str) -> int | None:
    """Count changed paths, including untracked paths, from porcelain status."""
    if not await safe_status_config(path):
        return None
    code, output = await git(
        path,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=none",
        isolated=True,
    )
    if code:
        return None
    entries = iter(output.rstrip("\0").split("\0")) if output else iter(())
    count = 0
    for entry in entries:
        count += 1
        if "R" in entry[:2] or "C" in entry[:2]:
            next(entries, None)
    return count


async def comparison(
    row: dict, tip: str | None
) -> tuple[int | None, int | None, str | None]:
    """Return ahead, behind and the currently resolvable local base commit."""
    base = await base_tip(row["repo"], row["base"]) if row.get("base") else None
    if not base or not tip:
        return None, None, base
    code, output = await git(
        row["repo"], "rev-list", "--left-right", "--count", f"{tip}...{base}"
    )
    if code:
        return None, None, base
    ahead, behind = map(int, output.split())
    return ahead, behind, base


async def _merge_status(repo, ahead, base, tip, gate=None):
    """Apply the same ancestry and content checks to removal and inventory."""
    if ahead is None:
        return None, None
    if ahead == 0:
        return True, "ancestry"
    if repo and base and tip and await is_content_merged(repo, base, tip, gate):
        return True, "content"
    return False, None


async def registered_checkout(
    row: dict,
    *,
    allow_missing: bool = False,
    allow_unlocked: bool = False,
    allow_empty: bool = False,
) -> dict | None:
    """Verify that the recorded path and lock still identify the same Git checkout."""
    repo, path = row["repo"], row["path"]
    folder = Path(path)
    entries = await discover(repo)
    if not entries or entries[0]["registered_path"] != repo:
        raise WorktreeError(f"Git repository identity changed: {repo}")
    if entries[0]["path"] == path:
        raise WorktreeError(
            f"cannot use the primary checkout as a managed worktree: {path}"
        )
    matches = [item for item in entries if item["path"] == path]
    entry = matches[0] if len(matches) == 1 else None
    expected_locks = {f"flotilla:{row['id']}"}
    if allow_unlocked:
        expected_locks.add(None)
    if matches and (
        entry is None
        or entry["registered_path"] != path
        or entry["lock"] not in expected_locks
    ):
        raise WorktreeError(
            f"worktree no longer has its exact managed registration and lock: {path}"
        )
    if not folder.exists() and not folder.is_symlink() and allow_missing:
        return entry
    if (
        allow_empty
        and entry is None
        and folder.resolve() == folder
        and folder.is_dir()
        and not any(folder.iterdir())
    ):
        return None
    if entry is None or folder.resolve() != folder:
        raise WorktreeError(f"path is no longer a registered Git worktree: {path}")
    code, git_dir = await git(path, "rev-parse", "--absolute-git-dir")
    if code or await repository(path) != repo:
        raise WorktreeError(f"the checkout at {path} belongs to a different repository")
    admin = Path(git_dir.removesuffix("\n"))
    try:
        backlink = (admin / "gitdir").read_text().removesuffix("\n")
        lock = (
            (admin / "locked").read_text().removesuffix("\n")
            if entry["lock"] is not None
            else None
        )
    except (OSError, UnicodeError) as error:
        raise WorktreeError(f"cannot verify Git checkout metadata at {path}") from error
    if (admin / backlink).resolve() != folder / ".git" or lock != entry["lock"]:
        raise WorktreeError(f"the checkout at {path} no longer owns its managed lock")
    return entry


def removal_pending(server: "Server", cwd: str | None) -> bool:
    """Check whether the requested launch directory is reserved for removal."""
    return any(contains(path, cwd) for path in server.removing_worktree_paths)


async def remove(
    server: "Server", row: dict, *, force: bool = False, cwd: str | None = None
) -> dict:
    """Remove an inactive managed checkout with its original lock and keep its branch."""
    path = row["path"]
    if path in server.removing_worktree_paths:
        raise WorktreeError(f"worktree removal is already in progress: {path}")
    if any(contains(path, folder) for folder in server.launching_runner_paths):
        raise WorktreeError(f"a runner is starting in the worktree: {path}")
    server.removing_worktree_paths.add(path)
    try:
        return await _remove_reserved(server, row, force=force, cwd=cwd)
    finally:
        server.removing_worktree_paths.remove(path)


async def _remove_reserved(
    server: "Server", row: dict, *, force: bool = False, cwd: str | None = None
) -> dict:
    """Inspect and remove a worktree while launches into its path are excluded."""
    from flotilla.infra.host import live_runners
    from flotilla.sdk import is_sdk

    board = server.log.board
    path, repo = row["path"], row["repo"]
    if contains(path, cwd) or active(board, path):
        raise WorktreeError(f"worktree is active: {path}")
    if any(
        session["id"] in server.wake_tasks and contains(path, session.get("dir"))
        for session in board["sessions"].values()
    ):
        raise WorktreeError(f"a runner is waking in the worktree: {path}")
    residents = {
        name: server.log.session_ids.get(name) if is_sdk(session) else None
        for name, session in board["sessions"].items()
        if contains(path, session.get("dir"))
    }
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 1
    sdk_residents = {name: sid for name, sid in residents.items() if sid is not None}
    while residents:
        try:
            runners = {}
            if sdk_residents:
                runners = await asyncio.to_thread(
                    live_runners,
                    server.config,
                    sdk_residents,
                    known_pids=server.runner_pids,
                )
        except OSError as error:
            raise WorktreeError("cannot confirm which sessions are active") from error
        for name, sid in residents.items():
            action = server.busy.get(name)
            if action not in (None, "stop"):
                raise WorktreeError(f"worktree is active: {path}")
            if (sid is not None and sid in runners) or server.link(name) is not None:
                break
        else:
            break
        if loop.time() >= deadline:
            raise WorktreeError(f"worktree is active: {path}")
        await asyncio.sleep(0.05)
    entry = await registered_checkout(row, allow_missing=True)
    if not force:
        tip = (
            entry["tip"] if entry else await commit(repo, f"refs/heads/{row['branch']}")
        )
        ahead, _, base = await comparison(row, tip)
        merged, _ = await _merge_status(repo, ahead, base, tip)
        if not merged:
            raise WorktreeError(
                "worktree is unmerged or its comparison base is unavailable"
            )
        if Path(path).exists() and await dirty_count(path) != 0:
            raise WorktreeError("worktree is dirty or its status is unavailable")
    latest = await registered_checkout(row, allow_missing=True)
    if not force and latest != entry:
        raise WorktreeError(
            f"worktree registration or tip changed during inspection: {path}"
        )
    entry = latest
    if entry:
        await _checked(repo, ("worktree", "unlock", path))
        try:
            if not force and Path(path).exists() and not await safe_status_config(path):
                raise WorktreeError("worktree status is unavailable")
            flags = ("--force",) if force or not Path(path).exists() else ()
            await _checked(repo, ("worktree", "remove", *flags, path), isolated=True)
        except (WorktreeError, asyncio.CancelledError) as error:
            relock, detail = await git(
                repo, "worktree", "lock", "--reason", entry["lock"], path
            )
            if relock and isinstance(error, WorktreeError):
                raise WorktreeError(
                    f"{error}. Could not restore the managed lock: {detail.strip()}"
                ) from error
            raise
    server.log.append({"type": "worktree_removed", "id": row["id"]})
    return {key: row[key] for key in ("id", "path", "branch")}


async def inventory(board: dict, *, conflicts: bool = False) -> list[dict]:
    """Merge managed and discovered checkouts with bounded local inspection."""
    managed = {row["path"]: row for row in board["worktrees"].values()}
    owners = {session["id"]: name for name, session in board["sessions"].items()}
    repos = {row["repo"] for row in managed.values()}
    repo_paths = {
        s[key]
        for s in board["sessions"].values()
        for key in ("dir", "repo")
        if s.get(key)
    }
    gate = asyncio.Semaphore(8)

    identities = await _by_path(repo_paths | managed.keys(), repository, gate, None)
    repos.update(filter(None, identities.values()))
    groups = await _by_path(repos, discover, gate, [])
    discovered = {
        entry["path"]: {**entry, "repo": repo}
        for repo, group in groups.items()
        for entry in group
        if identities.get(entry["path"]) in (None, repo)
    }
    all_paths = sorted(managed.keys() | discovered.keys())
    default_bases = await _by_path(repos, default_base, gate)

    def delegate_cwds():
        """Read running delegates again after resident resolution can yield."""
        return [
            run.get("cwd")
            for run in board.get("delegates", {}).values()
            if run.get("status") == "running"
        ]

    cwds = [s.get("dir") for s in board["sessions"].values()] + delegate_cwds()
    residents = await _by_path(
        {cwd for cwd in cwds if isinstance(cwd, str) and cwd},
        lambda cwd: _resident_checkout(all_paths, cwd, gate),
    )
    active_paths = {
        residents.get(cwd) for cwd in delegate_cwds() if isinstance(cwd, str)
    }
    matched = {}
    for name, session in board["sessions"].items():
        cwd = session.get("dir")
        path = residents.get(cwd) if isinstance(cwd, str) else None
        if path is not None:
            if session.get("running"):
                active_paths.add(path)
            candidate = (not session.get("running"), name, session["id"])
            matched[path] = min(matched.get(path, candidate), candidate)

    async def inspect(path: str) -> tuple[dict, str | None, str | None]:
        """Get live checkout status and tips without changing the registry."""
        entry = discovered.get(path, {})
        row = managed.get(path)
        if row and (entry or Path(path).exists() or Path(path).is_symlink()):
            async with gate:
                try:
                    await registered_checkout(row, allow_missing=True)
                except WorktreeError:
                    row = None
        stale = entry.get("stale", not Path(path).is_dir())
        repo = entry.get("repo") or managed.get(path, {}).get("repo")
        tip = entry.get("tip")
        unmanaged_base = default_bases.get(repo) if row is None else None
        compare_row = row if row is not None else {"repo": repo, "base": unmanaged_base}
        async with gate:
            dirty = None if stale else await dirty_count(path)
            ahead, behind, base = await comparison(compare_row, tip)
        merged, merged_by = await _merge_status(repo, ahead, base, tip, gate)
        _, owner_name, owner_id = matched.get(path, (None, None, None))
        if row is not None:
            owner_id = row["owner_session_id"]
            owner_name = owners.get(owner_id)
        item = {
            "id": hashlib.sha256(os.fsencode(path)).hexdigest(),
            "path": path,
            "repo": repo,
            "branch": entry.get("branch"),
            "base": unmanaged_base,
            "base_commit": base if row is None else None,
            "owner_session_id": owner_id,
            "parent_session_id": None,
            "kind": None,
            "created_ts": None,
        }
        item.update(row or {})
        item.update(
            managed=row is not None,
            owner=owner_name,
            dirty_count=dirty,
            ahead=ahead,
            behind=behind,
            merged=merged,
            merged_by=merged_by,
            stale=stale,
            active=path in active_paths,
            primary=repo is not None and path == repo,
            conflicts=None,
        )
        item["triage"] = classify_triage(item)
        return item, tip, base

    inspected = await asyncio.gather(*(inspect(path) for path in all_paths))
    if conflicts:
        await inspect_conflicts(inspected, gate)
    return [item for item, _, _ in inspected]


async def _merge_tree_repo_info(
    repo: str, gate: asyncio.Semaphore | None = None
) -> tuple[str, str] | None:
    """Return (object_format, objects_dir) when repo has no custom merge drivers, else None."""
    async with gate if gate is not None else nullcontext():
        if not await _config_absent(repo, r"^merge\..*\.driver$"):
            return None
        code, source = await git(
            repo,
            "rev-parse",
            "--show-object-format",
            "--path-format=absolute",
            "--git-path",
            "objects",
            timeout=1,
        )
    locations = source.splitlines()
    if code or len(locations) != 2 or not Path(locations[1]).is_absolute():
        return None
    return locations[0], locations[1]


@asynccontextmanager
async def _merge_repo(
    info: tuple[str, str], gate: asyncio.Semaphore | None, timeout: int
):
    """Write merge objects only to an isolated temporary bare repo."""
    object_format, objects = info
    with tempfile.TemporaryDirectory(prefix="flotilla-merge-") as scratch:
        async with gate if gate is not None else nullcontext():
            code, _ = await git(
                scratch,
                "init",
                "--bare",
                "--template=",
                f"--object-format={object_format}",
                timeout=timeout,
                isolated=True,
            )
        if not code:
            (Path(scratch) / "objects" / "info" / "alternates").write_bytes(
                os.fsencode(objects) + b"\n"
            )
        yield None if code else scratch


async def _merge_tree(scratch, gate, first, second, *, paths=False):
    """Simulate a merge in the isolated object store, retaining conflict output."""
    flags = ("--name-only", "-z") if paths else ("--no-messages",)
    args = ("merge-tree", "--write-tree", *flags, first, second)
    async with gate if gate is not None else nullcontext():
        code, out, _ = await _git_full(scratch, *args, timeout=2, isolated=True)
        return code, out


async def inspect_conflicts(
    inspected: list[tuple[dict, str | None, str | None]], gate: asyncio.Semaphore
) -> None:
    """Run at most 64 local merge simulations and report exact conflicting paths."""
    budget = 64
    checks = []

    async def inspect_pairs(
        item: dict, tip: str, pairs: list[tuple[str, dict]]
    ) -> None:
        """Distinguish a clean merge from a conflict or unavailable inspection."""
        info = infos[item["repo"]]
        if info is None:
            return
        if not pairs:
            item["conflicts"] = []
            return
        found = []
        try:
            async with _merge_repo(info, gate, 1) as scratch:
                if not scratch:
                    return
                for other, label in pairs:
                    code, out = await _merge_tree(scratch, gate, tip, other, paths=True)
                    if code == 1:
                        found.append(
                            {**label, "files": parse_merge_tree_conflicts(out)}
                        )
                    elif code:
                        return
        except OSError:
            return
        item["conflicts"] = found

    active_by_repo = {}
    for item, tip, _ in inspected:
        if tip and item["active"]:
            active_by_repo.setdefault(item["repo"], []).append((item, tip))
    for item, tip, base in inspected:
        if not (item["managed"] or item["active"]) or not tip or not base:
            continue
        pairs = []
        if base != tip:
            pairs.append(
                (base, {"branch": item["base"], "path": item["repo"], "owner": None})
            )
        for other, other_tip in active_by_repo.get(item["repo"], ()):
            if other_tip != tip and other["path"] != item["path"]:
                label = {key: other[key] for key in ("branch", "path", "owner")}
                pairs.append((other_tip, label))
        if len(pairs) <= budget:
            budget -= len(pairs)
            checks.append((item, tip, pairs))
    repos = {item["repo"] for item, _, _ in checks}
    infos = await _by_path(repos, lambda repo: _merge_tree_repo_info(repo, gate))
    await asyncio.gather(*(inspect_pairs(*check) for check in checks))


def parse_merge_tree_conflicts(stdout: str) -> list[str]:
    """Return sorted deduplicated conflicting paths from git merge-tree --write-tree --name-only -z stdout."""
    paths = stdout.partition("\0\0")[0].split("\0")[1:]
    return sorted(set(filter(None, paths)))


def classify_triage(item: dict) -> str | None:
    """Return 'safe_to_prune', 'dirty', 'unmerged', 'orphan', or None for an inventory worktree item."""
    if item.get("active") or item.get("primary"):
        return None
    dirty = item.get("dirty_count")
    if dirty is not None and dirty > 0:
        return "dirty"
    if item.get("merged") is False:
        return "unmerged"
    if (
        item.get("merged") is True
        and (item.get("stale") or dirty == 0)
        and (item.get("managed") or item.get("owner") is not None)
    ):
        return "safe_to_prune"
    return "orphan" if item.get("owner") is None else None


def triage_counts(items: list[dict]) -> dict[str, int]:
    """Return counts for each category in TRIAGE_CATEGORIES."""
    counts = Counter(map(classify_triage, items))
    return {category: counts[category] for category in TRIAGE_CATEGORIES}


async def is_content_merged(
    repo: str, base_commit: str, tip: str, gate: asyncio.Semaphore | None = None
) -> bool:
    """Return whether tip merges into base_commit with a tree identical to base_commit^{tree}."""
    if not repo or not base_commit or not tip:
        return False
    info = await _merge_tree_repo_info(repo, gate)
    if info is None:
        return False

    commits = []
    for ref in (base_commit, tip):
        async with gate if gate is not None else nullcontext():
            oid = await _verify(repo, ref, timeout=2)
        if oid is None:
            return False
        commits.append(oid)
    try:
        async with _merge_repo(info, gate, 2) as scratch:
            if not scratch:
                return False
            async with gate if gate is not None else nullcontext():
                base_tree = await _verify(
                    scratch, commits[0], "tree", timeout=2, isolated=True
                )
            if base_tree is None:
                return False
            code, out = await _merge_tree(scratch, gate, *commits)
            merged_tree = out.splitlines()[0].strip() if out and out.strip() else ""
            return not code and bool(merged_tree) and merged_tree == base_tree
    except OSError:
        return False


def format_workspaces(
    rows: list[dict],
    *,
    conflicts: bool = False,
    stale: bool = False,
    as_json: bool = False,
) -> str:
    """Format worktree inventory rows for `flotilla workspaces`."""

    def category(row: dict) -> str | None:
        """Respect explicit triage, including null."""
        return row["triage"] if "triage" in row else classify_triage(row)

    shown = [row for row in rows if not stale or category(row) is not None]
    if as_json:
        return json.dumps({"worktrees": shown, "triage_counts": triage_counts(rows)})
    if not shown:
        return "no workspaces"
    lines: list[str] = []
    for row in shown:
        owner = row.get("owner") or "-"
        branch = row.get("branch") or "(detached)"
        dirty = row.get("dirty_count")
        status = (
            "status=?" if dirty is None else f"dirty={dirty}" if dirty > 0 else "clean"
        )
        if row.get("merged") is True:
            status += (
                " merged(squash)" if row.get("merged_by") == "content" else " merged"
            )
        ahead, behind = row.get("ahead"), row.get("behind")
        divergence = (
            f"+{ahead}/-{behind}" if ahead is not None and behind is not None else "+/-"
        )
        if row.get("active"):
            state = "active"
        else:
            state = "primary" if row.get("primary") else category(row) or "-"
        lines.append(
            f"{owner}  {branch}  {status}  {divergence}  {state}  {row['path']}"
        )
        if conflicts and row.get("conflicts"):
            for conflict in row["conflicts"]:
                target = conflict.get("branch") or conflict["path"]
                if conflict.get("owner"):
                    target = f"{target} ({conflict['owner']})"
                file_list = ", ".join(conflict.get("files") or [])
                lines.append(f"  conflict: {target}: {file_list}")
    return "\n".join(lines)
