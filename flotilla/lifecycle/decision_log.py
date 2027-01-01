"""Decision log trimmer and archiver."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from flotilla.infra.persistence import atomic_write

DEFAULT_KEEP_ENTRIES: int = 20
DEFAULT_MAX_KB: int = 32

ARCHIVE_PREAMBLE: str = "# Decision Log Archive\n\n"
_BACKTICK_FENCE = re.compile(r"^ {0,3}(`{3,})[^`]*$")
_TILDE_FENCE = re.compile(r"^ {0,3}(~{3,}).*$")


def _fence_open(line: str) -> tuple[str, int] | None:
    """Return (char, length) if line opens a CommonMark fenced code block, else None."""
    stripped = line.rstrip("\r\n")
    for pattern in (_BACKTICK_FENCE, _TILDE_FENCE):
        match = pattern.match(stripped)
        if match:
            fence = match.group(1)
            return fence[0], len(fence)
    return None


def _fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    """Return whether line closes an open fenced code block of (fence_char, fence_len)."""
    stripped = line.rstrip("\r\n")
    return bool(
        re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped)
    )


def parse_decision_log(text: str) -> tuple[str, list[str]]:
    """Split decision_log.md text into (preamble, entries) at top-level '## ' headings outside fenced code blocks."""
    chunks: list[list[str]] = [[]]
    fence = None
    for line in text.splitlines(keepends=True):
        if fence:
            if _fence_close(line, *fence):
                fence = None
        elif line.startswith("## "):
            chunks.append([])
        else:
            fence = _fence_open(line)
        chunks[-1].append(line)
    return "".join(chunks[0]), ["".join(chunk).rstrip("\r\n") for chunk in chunks[1:]]


def _serialize_decision_log(preamble: str, entries: list[str]) -> str:
    """Format preamble and entries back into canonical Markdown text."""
    if not entries:
        return preamble
    body = "\n\n".join(entries) + "\n"
    if preamble and not preamble.endswith("\n\n"):
        preamble += "\n" if preamble.endswith("\n") else "\n\n"
    return preamble + body


def _ensure_git_excluded(archive_path: Path) -> bool:
    """Ensure archive_path is ignored in git info/exclude when inside a git repo or linked worktree."""
    resolved = archive_path.expanduser().resolve()
    probe_dir = resolved.parent
    while not probe_dir.exists() and probe_dir != probe_dir.parent:
        probe_dir = probe_dir.parent

    def git(directory, *args):
        return subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    try:
        top = git(probe_dir, "rev-parse", "--show-toplevel")
    except OSError:
        return False
    if top.returncode != 0 or not top.stdout.strip():
        return False

    repo_root = Path(top.stdout.strip()).resolve()
    try:
        rel_posix = resolved.relative_to(repo_root).as_posix()
    except ValueError:
        return False

    if git(repo_root, "check-ignore", "-q", "--", rel_posix).returncode == 0:
        return True
    git_path = git(repo_root, "rev-parse", "--git-path", "info/exclude")
    if git_path.returncode != 0 or not git_path.stdout.strip():
        return False

    exclude_file = repo_root / git_path.stdout.strip()
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    if rel_posix in existing.splitlines():
        return True
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    atomic_write(exclude_file, f"{existing}{prefix}{rel_posix}\n")
    return True


def trim_decision_log(
    path: Path,
    *,
    keep: int | None = None,
    max_kb: int | None = None,
    archive_path: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Archive old entries while retaining at least the newest entry."""
    if keep is not None and keep < 1:
        raise ValueError("keep must be at least 1")
    if max_kb is not None and max_kb < 1:
        raise ValueError("max_kb must be at least 1")

    target = Path(path).expanduser()
    if target.is_dir():
        target = target / "decision_log.md"
    if not target.is_file():
        raise FileNotFoundError(f"decision log not found: {target}")

    archive = (
        Path(archive_path).expanduser()
        if archive_path is not None
        else target.parent / "decision_log_archive.md"
    )

    if keep is None and max_kb is None:
        keep, max_kb = DEFAULT_KEEP_ENTRIES, DEFAULT_MAX_KB
    raw = target.read_bytes()
    preamble, entries = parse_decision_log(raw.decode("utf-8"))
    total = len(entries)
    start = max(0, total - keep) if keep is not None else 0
    size = len(raw)
    while start < total:
        if start:
            active = _serialize_decision_log(preamble, entries[start:])
            size = len(active.encode("utf-8"))
        if max_kb is None or size <= max_kb * 1024 or start == total - 1:
            break
        start += 1

    excluded = False
    if start and not dry_run:
        existing = archive.read_text(encoding="utf-8") if archive.exists() else ""
        header, history = parse_decision_log(existing or ARCHIVE_PREAMBLE)
        archive.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(
            archive, _serialize_decision_log(header, history + entries[:start])
        )
        atomic_write(target, active)
        excluded = _ensure_git_excluded(archive)
    return {
        "path": str(target),
        "archive_path": str(archive),
        "total": total,
        "retained": total - start,
        "archived": start,
        "before_bytes": len(raw),
        "after_bytes": size,
        "excluded": excluded,
        "dry_run": dry_run,
    }
