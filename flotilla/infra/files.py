"""Discover and refresh large local files attributable to sessions."""

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import time
from collections import defaultdict, deque
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from weakref import finalize

from flotilla.coordination.messages import epoch
from flotilla.infra.file_evidence import (
    MAX_EVIDENCE_BYTES,
    READ_ONLY_TOOLS,
    REMOTE_TOOLS,
    SHELL_PROGRAMS,
    SHELL_TOOLS,
    WRITE_PATH_KEYS,
    WRITE_TOOLS,
    bounded_command,
    changed_paths,
    directory_evidence,
    literal_path,
    output_candidates,
    output_options,
)
from flotilla.infra.file_identity import birth_ns
from flotilla.infra.paths import (
    DIRECTORY_FLAGS,
    descriptor_path,
    hidden_below,
    within_any,
)
from flotilla.infra.timing import seconds
from flotilla.log import format_ts, now_ts

if TYPE_CHECKING:
    from flotilla.server import Server
    from flotilla.telemetry.processes import Proc

logger = logging.getLogger(__name__)

MIN_FILE_BYTES = 1 << 30
HISTORY_SECONDS = 30 * 24 * 3600
TIMESTAMP_MARGIN = 2
REFRESH_SECONDS = 300
DIRECTORY_SAMPLE_SECONDS = seconds("FLOTILLA_DIRECTORY_SAMPLE_SECONDS", 60)
GONE_SECONDS = 7 * 24 * 3600
MOVE_DIRECTORIES = 16
SESSION_CANDIDATES = 1024
BATCH = 256
# transcript tool results Files digests per worker call, and the pause between calls that leaves the GIL to the rest
EVIDENCE_CHUNK = 500
EVIDENCE_PAUSE_SECONDS = 0.05
DIRECTORY_EVIDENCE_LIMIT = 64
DETACHED_WINDOW_LIMIT = 24 * 3600
NON_WRITER_COMMANDS = REMOTE_TOOLS.union(
    READ_ONLY_TOOLS,
    {"df", "du", "file", "ls", "ps", "readlink", "realpath", "sleep", "stat", "docker"},
)
SHELL_COMMANDS = SHELL_PROGRAMS | {"ksh"}
STATUS_ORDER = {"present": 0, "gone": 1, "unavailable": 2}
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")
# The common local filesystems can be statted without invoking network or userspace mounts.
LOCAL_FILESYSTEMS = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs"}).union(
    {"f2fs", "jfs", "nilfs2", "bcachefs", "tmpfs", "ramfs", "overlay", "aufs"},
    {"vfat", "exfat", "ntfs", "ntfs3", "udf", "iso9660", "squashfs", "erofs", "ext"},
)


def ts_epoch(value: object) -> float | None:
    """Parse an optional transcript or log timestamp."""
    if isinstance(value, str):
        with suppress(ValueError):
            return epoch(value)
    return None


class Candidate(NamedTuple):
    """A literal output path and the window in which its tool wrote it."""

    path: Path
    start: float
    finish: float


class DirectoryHint(NamedTuple):
    """A timestamped directory mention or detached writer log destination."""

    path: Path
    started: float
    is_log: bool
    last_mentioned: float | None = None

    @property
    def latest(self) -> float:
        """Return the newest mention used for bounded retention."""
        return self.started if self.last_mentioned is None else self.last_mentioned


class JobWindow(NamedTuple):
    """An observed interval of activity scoped to one project."""

    root: Path
    started: float
    last_seen: float
    source: str


def _tool_window(started, completed):
    """Accept only completed tools in the evidence retention window."""
    start, finish = ts_epoch(started), ts_epoch(completed)
    if (
        start is not None
        and finish is not None
        and start <= finish
        and finish >= time.time() - HISTORY_SECONDS
    ):
        return start, finish


def _absolute(*values):
    """Select absolute path strings in priority order."""
    return (
        value for value in values if isinstance(value, str) and value.startswith("/")
    )


class FileTool(NamedTuple):
    """Hold bounded tool arguments and output until the evidence worker runs."""

    tool: str
    args: dict
    result: str
    cwd: object
    started: object
    completed: object


def file_tool(
    tool: str,
    args: object,
    result: str,
    cwd: object,
    started: object,
    completed: object,
) -> FileTool | None:
    """Keep only bounded arguments and output prefixes used by the evidence extractors."""
    name = tool.strip().lower().replace(" ", "_")
    if (
        name not in SHELL_TOOLS | WRITE_TOOLS
        or not isinstance(args, dict)
        or not _tool_window(started, completed)
    ):
        return None
    kept: dict[str, object] = {"cwd": args.get("cwd")}
    if name in SHELL_TOOLS:
        command = args.get("command")
        if bounded_command(command):
            kept["command"] = command
    else:
        kept.update((key, args.get(key)) for key in WRITE_PATH_KEYS)
        if isinstance(changes := args.get("changes"), list):
            kept["changes"] = [{"path": path} for path in changed_paths(changes)]
    prefix = (
        result[: MAX_EVIDENCE_BYTES + 1]
        if "Wrote /" in result[:MAX_EVIDENCE_BYTES]
        else ""
    )
    return FileTool(tool, kept, prefix, cwd, started, completed)


class SourceEvidence:
    """The bounded Files evidence of the tool results one transcript read in one pass."""

    def __init__(self) -> None:
        self.candidates: deque[Candidate] = deque(maxlen=SESSION_CANDIDATES)
        self.directories: dict[Path, DirectoryHint] = {}
        self.logs: deque[DirectoryHint] = deque(maxlen=DIRECTORY_EVIDENCE_LIMIT)

    def add(self, item: FileTool) -> None:
        """Add the output candidates and directory hints of one tool result."""
        if not (window := _tool_window(item.started, item.completed)):
            return
        cwd = Path(next(_absolute(item.args.get("cwd"), item.cwd), "."))
        paths = output_candidates(item.tool, item.args, item.result, cwd)
        self.candidates.extend(Candidate(path, *window) for path in paths)

        # Only shell tools retain a command, and parsing can cross the retention cutoff.
        command = item.args.get("command")
        if command is None or window[1] < time.time() - HISTORY_SECONDS:
            return
        directories, logs = directory_evidence(command, cwd)
        for path in directories[-DIRECTORY_EVIDENCE_LIMIT:]:
            keep_directory(self.directories, DirectoryHint(path, window[0], False))
        self.logs.extend(
            DirectoryHint(path, window[0], True)
            for path in logs[-DIRECTORY_EVIDENCE_LIMIT:]
        )


def digest_chunk(work: list[tuple[SourceEvidence, FileTool]]) -> None:
    """Digest a chunk of tool results into their transcripts' evidence; run on a worker thread."""
    for evidence, item in work:
        evidence.add(item)


def _recent_candidates(previous, items):
    """Bound each session by completion time across transcripts and read passes."""
    return sorted([*previous, *items], key=lambda item: item.finish)[
        -SESSION_CANDIDATES:
    ]


def merge_evidence(
    sources: list[tuple[str, Path, SourceEvidence]],
) -> tuple[dict[str, list[Candidate]], dict[str, list[DirectoryHint]]]:
    """Merge one pass's evidence per stable session, with paths made absolute from the session's folder."""
    candidates, directories = {}, {}
    for stable_id, directory, evidence in sources:
        if evidence.candidates:
            items = (
                item._replace(path=directory / item.path)
                for item in evidence.candidates
            )
            candidates[stable_id] = _recent_candidates(
                candidates.get(stable_id, ()), items
            )
        if evidence.directories or evidence.logs:
            hints = (*evidence.directories.values(), *evidence.logs)
            directories[stable_id] = recent_hints(
                [
                    *directories.get(stable_id, []),
                    *(item._replace(path=directory / item.path) for item in hints),
                ]
            )
    return candidates, directories


def _utf8(path: Path) -> None:
    """Reject undecodable paths before they enter the event log."""
    try:
        str(path).encode("utf-8")
    except UnicodeEncodeError as error:
        raise OSError("file path is not UTF-8") from error


class Mounts:
    """The current mount table, used to keep file metadata reads local."""

    def __init__(self) -> None:
        self.entries = {}
        with (
            suppress(OSError),
            open(
                "/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape"
            ) as mountinfo,
        ):
            for line in mountinfo:
                left, sep, right = line.partition(" - ")
                fields, filesystem = left.split(), right.split()
                if sep and len(fields) >= 5 and filesystem:
                    name = MOUNT_ESCAPE.sub(
                        lambda match: chr(int(match[1], 8)), fields[4]
                    )
                    mount = Path(name)
                    self.entries[mount] = (
                        mount if filesystem[0] in LOCAL_FILESYSTEMS else None
                    )

    def local(self, path: Path) -> Path | None:
        """Return the most specific supported local volume for a path."""
        for mount in (path, *path.parents):
            if mount in self.entries:
                return self.entries[mount]
        return None

    def resolve(self, path: Path, *, follow_final: bool = True) -> Path:
        """Resolve local links one component at a time without following them onto other mounts."""
        if not path.is_absolute():
            raise FileNotFoundError("file evidence needs an absolute path")
        _utf8(path)
        pending = deque(path.parts[1:])
        current, links = Path("/"), 0
        while pending:
            part = pending.popleft()
            if part == "..":
                current = current.parent
                continue
            target = current / part
            if self.local(target) is None:
                raise PermissionError("outside supported local filesystems")
            if not follow_final and not pending:
                return target
            if stat.S_ISLNK(target.lstat().st_mode):
                if links >= 40:
                    raise OSError("too many symbolic links")
                links += 1
                value = target.readlink()
                _utf8(value)
                if value.is_absolute():
                    current = Path("/")
                pending.extendleft(
                    reversed(value.parts[1:] if value.is_absolute() else value.parts)
                )
            else:
                current = target
        return current


def _lstat(path):
    """Skip inaccessible evidence without following a final symlink."""
    with suppress(OSError):
        return path.lstat()


def _eligible(info: os.stat_result, uid: int) -> bool:
    """Check ownership, type and minimum size at discovery."""
    return (
        info.st_uid == uid
        and stat.S_ISREG(info.st_mode)
        and info.st_size >= MIN_FILE_BYTES
    )


def observation(session: str, path: Path, info: os.stat_result, source: str) -> dict:
    """Build a replayable observation keyed by session, path and file identity."""
    birth = birth_ns(path, info)
    identity = (session, str(path), info.st_dev, info.st_ino)
    identity += (birth,) if birth is not None else ()
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    row = dict(
        type="file_observed",
        key=key,
        session=session,
        path=str(path),
        device=info.st_dev,
        inode=info.st_ino,
        **file_metadata(info),
        source=source,
    )
    if birth is not None:
        row["birth_ns"] = birth
    return row


def _process_start(process: Path) -> int | None:
    """Read one process's start tick, or None when it disappeared."""
    try:
        return int((process / "stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def fd_observations(
    procs: dict[int, "Proc"], sessions: set[str], mounts: Mounts, uid: int
) -> list[dict]:
    """Read tagged same-user writable descriptors still naming their own local file."""
    observations = []
    for process in procs.values():
        if process.uid != uid or process.flotilla_id not in sessions:
            continue
        root = Path("/proc") / str(process.pid)
        if _process_start(root) != process.start:
            continue
        found = []
        try:
            with os.scandir(root / "fd") as handles:
                for handle in handles:
                    with suppress(OSError, ValueError, StopIteration, IndexError):
                        target = os.readlink(handle.path)
                        if not target.startswith("/") or target.endswith(" (deleted)"):
                            continue
                        if mounts.local(path := Path(target)) is None:
                            continue
                        if not _eligible(info := handle.stat(), uid):
                            continue
                        lines = (root / "fdinfo" / handle.name).read_text().splitlines()
                        flags = next(
                            line.split()[1]
                            for line in lines
                            if line.startswith("flags:")
                        )
                        if int(flags, 8) & os.O_ACCMODE not in (os.O_WRONLY, os.O_RDWR):
                            continue
                        resolved = mounts.resolve(path)
                        named = resolved.lstat()
                        if os.path.samestat(named, info):
                            found.append(
                                observation(process.flotilla_id, resolved, named, "fd")
                            )
        except OSError:
            continue
        if _process_start(root) == process.start:
            observations.extend(found)
    return observations


def candidate_observation(
    session: str, candidate: Candidate, mounts: Mounts, uid: int, source: str
) -> dict | None:
    """Record a local file only if its write time corroborates the candidate."""
    try:
        path = mounts.resolve(candidate.path)
        info = path.lstat()
    except OSError:
        return None
    if (
        _eligible(info, uid)
        and candidate.start - TIMESTAMP_MARGIN
        <= info.st_mtime
        <= candidate.finish + TIMESTAMP_MARGIN
    ):
        return observation(session, path, info, source)
    return None


def check_file(
    row: dict, mounts: Mounts, uid: int
) -> tuple[str, os.stat_result | None]:
    """Return whether the recorded identity is present and its current metadata."""
    path = Path(row["path"])
    try:
        if mounts.resolve(path, follow_final=False) != path:
            return "gone", None
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return "gone", None
    except OSError:
        return "unavailable", None
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
        row["device"],
        row["inode"],
    ):
        return "gone", None
    if info.st_uid != uid:
        return "unavailable", None
    if row.get("birth_ns") is not None:
        birth = birth_ns(path, info)
        if birth is None:
            return "unavailable", None
        if birth != row["birth_ns"]:
            return "gone", None
    return "present", info


def inspect_volume(path: Path) -> dict | None:
    """Return available and total bytes for a volume, when readable."""
    try:
        capacity = os.statvfs(path)
    except OSError:
        return None
    return {
        "path": str(path),
        "free_bytes": capacity.f_bavail * capacity.f_frsize,
        "total_bytes": capacity.f_blocks * capacity.f_frsize,
    }


def keep_directory(
    hints: dict[Path, DirectoryHint],
    hint: DirectoryHint,
    *,
    limit: int | None = DIRECTORY_EVIDENCE_LIMIT,
) -> None:
    """Keep the first and latest mentions for each of the 64 newest distinct paths."""
    previous = hints.get(hint.path)
    if previous is not None:
        hint = hint._replace(
            started=min(previous.started, hint.started),
            last_mentioned=max(previous.latest, hint.latest),
        )
    hints[hint.path] = hint
    if limit is not None and len(hints) > limit:
        oldest = min(hints.values(), key=lambda item: (item.latest, str(item.path)))
        del hints[oldest.path]


def recent_hints(hints: list[DirectoryHint]) -> list[DirectoryHint]:
    """Merge distinct directories and keep separate bounded detached launches."""
    directories = {}
    for hint in hints:
        if not hint.is_log:
            keep_directory(directories, hint, limit=None)
    paths = sorted(directories.values(), key=lambda item: (item.latest, str(item.path)))
    logs = sorted(
        {hint for hint in hints if hint.is_log},
        key=lambda hint: (hint.started, str(hint.path)),
    )
    return [*paths[-DIRECTORY_EVIDENCE_LIMIT:], *logs[-DIRECTORY_EVIDENCE_LIMIT:]]


def path_scope(
    path: Path, roots: tuple[Path, ...], private: tuple[Path, ...]
) -> Path | None:
    """Find the deepest eligible project root without entering private paths."""
    if within_any(path, private):
        return None
    containing = filter(path.is_relative_to, roots)
    return next((root for root in containing if not hidden_below(path, root)), None)


def project_roots(
    directories: tuple[str, ...], mounts: Mounts, uid: int, private: tuple[Path, ...]
) -> tuple[Path, ...]:
    """Resolve configured same-user project roots without walking beneath them."""
    found = set()
    for directory in directories:
        try:
            root = mounts.resolve(Path(directory))
            info = root.lstat()
        except OSError:
            continue
        if (
            len(root.parts) >= 3
            and root != Path.home()
            and not hidden_below(root, Path(root.anchor))
            and root.parts[1] not in {"dev", "proc", "sys", "run", "etc", "usr"}
            and not within_any(root, private)
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == uid
        ):
            found.add(root)
    return tuple(sorted(found, key=lambda path: (-len(path.parts), str(path))))


def scoped_path(
    path: Path, roots: tuple[Path, ...], private: tuple[Path, ...], mounts: Mounts
) -> tuple[Path, Path] | None:
    """Resolve a literal evidence path only within its accepted project."""
    if path_scope(path, roots, private) is None:
        return None
    try:
        canonical = mounts.resolve(path, follow_final=False)
    except OSError:
        return None
    root = path_scope(canonical, roots, private)
    return (canonical, root) if root is not None else None


def process_output_paths(argv: list[str], cwd: Path) -> list[Path]:
    """Return literal paths from the known explicit live-job output flags."""
    values = output_options(
        argv, {"--out", "--output", "--output-dir"}, stop_at_separator=True
    )
    paths = (path for value in values if (path := literal_path(value, cwd)))
    return list(dict.fromkeys(paths))[:DIRECTORY_EVIDENCE_LIMIT]


def likely_observation(
    session: str, path: Path, info: os.stat_result, mentioned: float, window: JobWindow
) -> dict:
    """Build a qualified observation from a matching path and job window."""
    row = observation(session, path, info, "directory")
    row["evidence"] = {
        "directory": str(path.parent),
        "mentioned_ts": format_ts(datetime.fromtimestamp(mentioned, UTC)),
        "job_started_ts": format_ts(datetime.fromtimestamp(window.started, UTC)),
        "job_last_seen_ts": format_ts(datetime.fromtimestamp(window.last_seen, UTC)),
        "job_source": window.source,
    }
    return row


def _batch(items, cursor):
    """Rotate through at most a quarter batch, retaining the cursor across empty samples."""
    if not items:
        return [], cursor
    offset = cursor % len(items)
    count = min(len(items), BATCH // 4)
    return (items[offset:] + items[:offset])[:count], offset + count


class _PinnedDirectory:
    """Keep a single owned directory open across bounded reads."""

    def __init__(self):
        self.directory = self.entries = self.fd = self.close_fd = None

    def close_directory(self) -> None:
        """Release the iterator and pinned directory descriptor."""
        if self.entries is not None:
            self.entries.close()
        if self.close_fd is not None:
            self.close_fd()
        self.entries = self.close_fd = self.fd = self.directory = None

    def same_directory(self, directory: Path) -> bool:
        """Check that an open scan still names the intended directory."""
        try:
            return descriptor_path(self.fd) == directory
        except OSError:
            return False

    def _open(self, path, uid, device=None):
        """Validate the pinned directory before reading any entries."""
        with suppress(OSError):
            self.fd = os.open(path, DIRECTORY_FLAGS)
            self.close_fd = finalize(self, os.close, self.fd)
            info = os.fstat(self.fd)
            if (
                info.st_uid == uid
                and (device is None or info.st_dev == device)
                and self.same_directory(path)
            ):
                self.entries, self.directory = os.scandir(self.fd), path
                return True
        self.close_directory()
        return False

    def _next_entry(self):
        """Treat a failed directory read like end of iteration."""
        with suppress(OSError):
            return next(self.entries, None)


def _recent_paths(paths: dict[Path, float]):
    """Keep the most recent directory evidence in stable timestamp order."""
    return sorted(paths.items(), key=lambda item: item[1])[-DIRECTORY_EVIDENCE_LIMIT:]


def _bounded_paths(paths):
    """Retain the newest mentions when a job exceeds its evidence budget."""
    return (
        dict(_recent_paths(paths)) if len(paths) > DIRECTORY_EVIDENCE_LIMIT else paths
    )


class DirectoryScanner(_PinnedDirectory):
    """Inspect bounded direct directory entries for corroborated local writes."""

    def __init__(self, private: tuple[Path, ...]) -> None:
        super().__init__()
        self.private = private
        self.jobs: dict[
            tuple[int, int], tuple[str, JobWindow, dict[Path, float], dict[Path, float]]
        ] = {}
        self.output_cursor = 0
        self.locations: dict[str, tuple[Path, ...]] = {}
        self.checked: dict[Path, float] = {}
        self.more = False

    def _scope(self, session, path, mounts):
        """Resolve evidence against the session's most recently validated roots."""
        return scoped_path(path, self.locations.get(session, ()), self.private, mounts)

    def observe_jobs(
        self,
        processes: dict[int, "Proc"],
        mounts: Mounts,
        uid: int,
        now: float,
    ) -> None:
        """Extend process windows only while their sampled PID identity matches."""
        for key, (session, window, _, _) in tuple(self.jobs.items()):
            if (
                session not in self.locations
                or window.last_seen < now - HISTORY_SECONDS
            ):
                del self.jobs[key]
        for proc in processes.values():
            roots = self.locations.get(proc.flotilla_id, ())
            if not roots or proc.uid != uid or not proc.argv:
                continue
            command = Path(proc.argv[0]).name
            if command in NON_WRITER_COMMANDS or (
                command in SHELL_COMMANDS
                and any(
                    arg.startswith("-") and not arg.startswith("--") and "c" in arg
                    for arg in proc.argv[1:]
                )
            ):
                continue
            handle = Path("/proc") / str(proc.pid)
            if _process_start(handle) != proc.start:
                continue
            try:
                directory = handle.joinpath("cwd").readlink()
            except OSError:
                continue
            scope = scoped_path(directory, roots, self.private, mounts)
            if scope is None or _process_start(handle) != proc.start:
                continue
            directory, root = scope
            key = (proc.pid, proc.start)
            old = self.jobs.get(key)
            started = old[1].started if old is not None else now - proc.age_seconds
            mentions, outputs = old[2:] if old else ({}, {})
            mentions.setdefault(directory, now)
            for path in process_output_paths(proc.argv, directory):
                outputs.setdefault(path, now)
            self.jobs[key] = (
                proc.flotilla_id,
                JobWindow(root, started, now, "process"),
                _bounded_paths(mentions),
                _bounded_paths(outputs),
            )
        by_session = defaultdict(list)
        for key, (session, window, _, _) in self.jobs.items():
            by_session[session].append((window.last_seen, key))
        for entries in by_session.values():
            for _, key in sorted(entries)[:-DIRECTORY_EVIDENCE_LIMIT]:
                del self.jobs[key]

    def scopes(
        self,
        hints: dict[str, list[DirectoryHint]],
        runs: list[dict],
        mounts: Mounts,
        uid: int,
        now: float,
    ) -> dict[Path, list[tuple[str, float, JobWindow]]]:
        """Match session directory hints to positive activity in their project."""
        windows, directories = defaultdict(list), defaultdict(dict)
        cutoff = now - HISTORY_SECONDS

        def mention(session, path, stamp):
            """Retain the earliest supporting mention across evidence sources."""
            paths = directories[session]
            paths[path] = min(paths.get(path, stamp), stamp)

        for session, window, mentions, _ in self.jobs.values():
            windows[session].append(window)
            for path, first_seen in mentions.items():
                mention(session, path, first_seen)
        for session, entries in hints.items():
            for hint in entries:
                if hint.latest < cutoff:
                    continue
                if not hint.is_log:
                    mention(
                        session,
                        hint.path,
                        hint.started if hint.started >= cutoff else hint.latest,
                    )
                    continue
                if not (scope := self._scope(session, hint.path, mounts)):
                    continue
                log, root = scope
                if not (info := _lstat(log)):
                    continue
                end = min(now, hint.started + DETACHED_WINDOW_LIMIT)
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == uid
                    and hint.started < info.st_mtime <= end
                ):
                    windows[session].append(
                        JobWindow(root, hint.started, info.st_mtime, "detached_log")
                    )
        for run in runs:
            session = run["session"]
            started = ts_epoch(run["started_ts"])
            last = ts_epoch(run["ended_ts"] or run["last_progress_ts"])
            if started is None or started < cutoff:
                continue
            if not (scope := self._scope(session, Path(run["log"]).parent, mounts)):
                continue
            directory, root = scope
            mention(session, directory, started)
            if last is not None and started < last <= now:
                windows[session].append(JobWindow(root, started, last, "tracked_run"))
        eligible = defaultdict(list)
        for session, mentions in directories.items():
            if not windows.get(session):
                continue
            for path, mentioned in _recent_paths(mentions):
                if not (scope := self._scope(session, path, mounts)):
                    continue
                directory, root = scope
                if directory != root:
                    eligible[directory].extend(
                        (session, mentioned, w)
                        for w in windows[session]
                        if w.root == root and mentioned <= w.last_seen
                    )
        return {path: claims for path, claims in eligible.items() if claims}

    def explicit_outputs(
        self,
        claims: dict[Path, list[tuple[str, float, JobWindow]]],
        mounts: Mounts,
        uid: int,
    ) -> list[dict]:
        """Check bounded explicit output hints against the originating job."""
        hints = [
            (session, window, path, stamp)
            for session, window, _, outputs in self.jobs.values()
            for path, stamp in outputs.items()
        ]
        picked, self.output_cursor = _batch(hints, self.output_cursor)
        observed = []
        for session, window, candidate, first_seen in picked:
            if not (scope := self._scope(session, candidate, mounts)):
                continue
            path, root = scope
            if root != window.root or path == root or not (info := _lstat(path)):
                continue
            if stat.S_ISDIR(info.st_mode) and info.st_uid == uid:
                claims.setdefault(path, []).append((session, first_seen, window))
            elif (
                _eligible(info, uid)
                and max(first_seen, window.started) <= info.st_mtime <= window.last_seen
            ):
                observed.append(
                    likely_observation(session, path, info, first_seen, window)
                )
        return observed

    def scan(
        self,
        project_paths: dict[str, tuple[str, ...]],
        hints: dict[str, list[DirectoryHint]],
        runs: list[dict],
        processes: dict[int, "Proc"],
        mounts: Mounts,
        uid: int,
        now: float,
    ) -> list[dict]:
        """Inspect at most one batch of directory entries and retain the scan position."""
        self.locations = {
            sid: project_roots(roots, mounts, uid, self.private)
            for sid, roots in project_paths.items()
        }
        self.observe_jobs(processes, mounts, uid, now)
        claims = self.scopes(hints, runs, mounts, uid, now)
        observed = self.explicit_outputs(claims, mounts, uid)
        self.checked = {path: ts for path, ts in self.checked.items() if path in claims}
        if self.directory is not None and (
            self.directory not in claims or not self.same_directory(self.directory)
        ):
            self.close_directory()
        due = iter(
            path
            for path in sorted(claims)
            if now >= self.checked.get(path, 0) + REFRESH_SECONDS
        )
        remaining = BATCH
        while remaining:
            if self.entries is None:
                if (directory := next(due, None)) is None:
                    break
                if self.checked.get(directory) == now:
                    continue
                self.checked[directory] = now
                remaining -= 1
                if not self._open(directory, uid):
                    continue
            directory = self.directory
            if (entry := self._next_entry()) is None:
                self.checked[directory] = now
                self.close_directory()
                continue
            remaining -= 1
            path = directory / entry.name
            if entry.name.startswith(".") or mounts.local(path) is None:
                continue
            try:
                _utf8(path)
                info = entry.stat(follow_symlinks=False)
            except (OSError, UnicodeError):
                continue
            if not _eligible(info, uid):
                continue
            supported = {}
            for session, mentioned, window in claims[directory]:
                if max(mentioned, window.started) <= info.st_mtime <= window.last_seen:
                    supported.setdefault(session, (mentioned, window))
            for session, (mentioned, window) in supported.items():
                observed.append(
                    likely_observation(session, path, info, mentioned, window)
                )
        self.more = remaining == 0
        return observed


class MoveScanner(_PinnedDirectory):
    """Search a bounded set of direct directories for a displaced file identity."""

    def __init__(self) -> None:
        super().__init__()
        self.queue: dict[str, tuple[dict, deque[Path]]] = {}
        self.active = self.match = None
        self.ambiguous = False

    def pin(self, path: Path, mounts: Mounts, row: dict, uid: int) -> bool:
        """Open only a same-device, same-owner local directory at its recorded path."""
        try:
            return mounts.resolve(path) == path and self._open(path, uid, row["device"])
        except OSError:
            self.close_directory()
            return False

    def inspect(
        self, mounts: Mounts, uid: int, active: set[str]
    ) -> tuple[dict[str, dict], list[tuple[int, str]]]:
        """Advance one batch and return completed metadata and moved locations."""
        current, moved = {}, []
        remaining = BATCH
        while self.queue and remaining:
            key, (row, directories) = next(iter(self.queue.items()))
            if self.active != key:
                self.close_directory()
                self.active, self.match, self.ambiguous = key, None, False
            if row["session"] not in active:
                del self.queue[key]
                continue
            if self.entries is None and directories and not self.ambiguous:
                remaining -= 1
                self.pin(directories.popleft(), mounts, row, uid)
                continue
            if self.entries is not None and not self.ambiguous:
                if (entry := self._next_entry()) is None:
                    self.close_directory()
                    continue
                remaining -= 1
                if entry.inode() != row["inode"] or entry.name.startswith("."):
                    continue
                path = self.directory / entry.name
                if (
                    str(path) == row["path"]
                    or self.compatible(row, path, mounts, uid) is None
                ):
                    continue
                self.ambiguous = self.match is not None and self.match != path
                self.match = path
                continue
            status, info = check_file(row, mounts, uid)
            path = self.match if status == "gone" and not self.ambiguous else None
            if path is not None and (info := self.compatible(row, path, mounts, uid)):
                current[key] = {**_file_status("present", info), "path": str(path)}
                moved.append((row["device"], str(path)))
            else:
                current[key] = _file_status(status, info)
            del self.queue[key]
        if not self.queue:
            self.close_directory()
            self.active = None
        return current, moved

    def compatible(
        self, row: dict, path: Path, mounts: Mounts, uid: int
    ) -> os.stat_result | None:
        """Verify one candidate still names the displaced inode with compatible metadata."""
        if row.get("birth_ns") is None:
            return None
        status, info = check_file({**row, "path": str(path)}, mounts, uid)
        # The persisted ISO timestamp can round a write into the next millisecond.
        if status == "present" and info.st_mtime >= epoch(row["written_ts"]) - 0.001:
            return info
        return None


def _file_status(status, info):
    """Include current metadata only when the file could be verified."""
    return {"status": status, **(file_metadata(info) if info is not None else {})}


def file_metadata(info: os.stat_result) -> dict:
    """Return the size and last-write time of one sampled identity."""
    return {
        "size_bytes": info.st_size,
        "written_ts": format_ts(datetime.fromtimestamp(info.st_mtime, UTC)),
    }


def sample_files(
    procs: dict[int, "Proc"],
    sessions: set[str],
    candidates: list[tuple[str, Candidate, str]],
    refresh: list[dict],
    volume_devices: set[int],
    refresh_root: bool,
    uid: int,
    directories=None,
    moves: MoveScanner | None = None,
    later_directories: dict[str, list[tuple[str, Path]]] | None = None,
) -> tuple[list[dict], dict[str, dict], dict[int, dict]]:
    """Read process and path metadata off the serve event loop."""
    mounts = Mounts()
    observed = fd_observations(procs, sessions, mounts, uid)
    if directories is not None:
        observed.extend(directories(mounts))
    for session, candidate, source in candidates:
        if row := candidate_observation(session, candidate, mounts, uid, source):
            observed.append(row)
    volumes, devices = {}, set(volume_devices)
    if refresh_root:
        with suppress(OSError):
            root_device = Path("/").stat().st_dev
            devices.add(root_device)
            if root := inspect_volume(Path("/")):
                volumes[root_device] = root
    current, write_dirs = {}, defaultdict(list)
    if refresh:
        for row in observed:
            if row["source"] != "directory":
                write_dirs[row["session"]].append(
                    (row["written_ts"], Path(row["path"]).parent)
                )
    for row in refresh:
        status, info = check_file(row, mounts, uid)
        key = row["key"]
        if (
            status == "gone"
            and moves is not None
            and row["source"] != "directory"
            and row.get("birth_ns") is not None
        ):
            parent = Path(row["path"]).parent
            later = sorted(
                [
                    *(later_directories or {}).get(row["session"], ()),
                    *write_dirs[row["session"]],
                ],
                reverse=True,
            )
            relevant = dict.fromkeys(
                path
                for stamp, path in later
                if stamp >= row["written_ts"] and path != parent
            )
            moves.queue.setdefault(
                key, (row, deque([parent, *list(relevant)[:MOVE_DIRECTORIES]]))
            )
            continue
        current[key] = _file_status(status, info)
    locations = [(row["device"], row["path"]) for row in observed]
    locations.extend(
        (row["device"], row["path"])
        for row in refresh
        if current.get(row["key"], {}).get("status") == "present"
    )
    if moves is not None:
        finished, relocated = moves.inspect(mounts, uid, sessions)
        current.update(finished)
        locations.extend(relocated)
    for device, path in locations:
        if device not in devices:
            devices.add(device)
            mount = mounts.local(Path(path))
            if mount is not None and (volume := inspect_volume(mount)) is not None:
                volumes[device] = volume
    return observed, current, volumes


def identity_at_path(row: dict) -> tuple:
    """Identify one recorded generation at its current path for a session."""
    return row["session"], row["device"], row["inode"], row.get("birth_ns"), row["path"]


def _metadata(row):
    """Project persisted size and write time without transient status fields."""
    return {"size_bytes": row["size_bytes"], "written_ts": row["written_ts"]}


class FileSampler:
    """Keep live metadata alongside the replayable discoveries and queued pings."""

    def __init__(self, server: "Server") -> None:
        self.server = server
        self.uid = os.getuid()
        self.pending: dict[str, deque[Candidate]] = {}
        self.directory_hints: dict[str, list[DirectoryHint]] = {}
        self.directory_scanner = DirectoryScanner(
            (server.config.home / "state", Path.home() / "flotilla" / "state")
        )
        self.run_cursor = 0
        self.next_refresh = self.next_directory_sample = 0.0
        self.directories_changed = True
        self.moves = MoveScanner()
        self.open_files: set[str] = set()
        self.closed_files: set[str] = set()
        self.refresh_keys: deque[str] = deque()
        self.current: dict[str, dict] = {}
        self.volumes: dict[int, dict] = {}
        self.sampled_ts: str | None = None
        self.backlog: deque[list[tuple[str, Path, list[FileTool]]]] = deque()
        self.digest_task: asyncio.Task | None = None
        # Only a sample started after the first poll has been digested ends the initial scan.
        self.polled, self.scanning = False, True

    def queue_evidence(self, sources: list[tuple[str, Path, list[FileTool]]]) -> None:
        """Queue one read pass's tool results (stable session, its folder, the results) for the digest task."""
        if not sources:
            return
        self.backlog.append(sources)
        if self.digest_task is None or self.digest_task.done():
            self.digest_task = asyncio.create_task(self.digest())

    async def digest(self) -> None:
        """Digest passes in order, dropping failed passes so the first scan can finish."""
        while self.backlog:
            sources = self.backlog.popleft()
            try:
                await self.digest_pass(sources)
            except Exception:
                logger.exception("Files digest pass failed; dropped it")

    async def digest_pass(
        self, sources: list[tuple[str, Path, list[FileTool]]]
    ) -> None:
        """Digest one read pass's tool results and remember its candidates and directory hints."""
        evidence = [
            (stable_id, directory, SourceEvidence())
            for stable_id, directory, _ in sources
        ]
        work = (
            (each, item)
            for (_, _, each), (_, _, tools) in zip(evidence, sources)
            for item in tools
        )
        for index, chunk in enumerate(batched(work, EVIDENCE_CHUNK)):
            if index:
                await asyncio.sleep(EVIDENCE_PAUSE_SECONDS)
            await asyncio.to_thread(digest_chunk, list(chunk))
        candidates, directories = merge_evidence(evidence)
        for stable_id, hints in directories.items():
            self.remember_directories(stable_id, hints)
        for stable_id, found in candidates.items():
            self.remember(stable_id, found)

    def remember(self, session: str, candidates: list[Candidate]) -> None:
        """Queue up to 1,024 recent candidates per stable session."""
        if candidates:
            recent = _recent_candidates(self.pending.get(session, ()), candidates)
            self.pending[session] = deque(recent)

    def remember_directories(self, session: str, hints: list[DirectoryHint]) -> None:
        """Retain timestamped clues for bounded directory discovery."""
        old = self.directory_hints.get(session, [])
        recent = recent_hints([*old, *hints])
        if old != recent:
            self.directory_hints[session] = recent
            self.directories_changed = True

    def candidates(self, sessions: set[str]) -> list[tuple[str, Candidate, str]]:
        """Take bounded work from tracked logs and pending transcripts."""
        now = time.time()
        runs = [
            run
            for run in self.server.log.board["runs"].values()
            if run["session"] in sessions
        ]
        picked, self.run_cursor = _batch(runs, self.run_cursor)
        results = [
            (
                run["session"],
                Candidate(Path(run["log"]), ts_epoch(run["started_ts"]), now),
                "run",
            )
            for run in picked
        ]
        for session in self.pending.keys() - sessions:
            del self.pending[session]
        while self.pending and len(results) < BATCH:
            session = next(iter(self.pending))
            queue = self.pending.pop(session)
            candidate = queue.popleft()
            if queue:
                self.pending[session] = queue
            if candidate.finish >= now - HISTORY_SECONDS:
                results.append((session, candidate, "transcript"))
        return results

    async def sample(
        self, procs: dict[int, "Proc"], jobs: dict[int, "Proc"] | None = None
    ) -> None:
        """Discover or refresh files during the local Processes sample."""
        board = self.server.log.board
        records = board["files"]
        sessions = {row["id"] for row in board["sessions"].values()}
        now, sampled = time.monotonic(), time.time()
        jobs = jobs or {}
        digested = (
            self.polled
            and not self.backlog
            and (self.digest_task is None or self.digest_task.done())
        )
        scanner = self.directory_scanner
        full_scan = (
            self.directories_changed
            or scanner.more
            or now >= self.next_directory_sample
        )
        if full_scan:
            self.next_directory_sample = now + DIRECTORY_SAMPLE_SECONDS
            self.directories_changed = False
            projects = {
                r["id"]: tuple(_absolute(r.get("dir"), r.get("repo")))
                for r in board["sessions"].values()
            }
            self.directory_hints = {
                sid: hints
                for sid, hints in self.directory_hints.items()
                if sid in sessions
            }
            hints = self.directory_hints.copy()
            runs = [
                run.copy()
                for run in board["runs"].values()
                if run["session"] in sessions
            ]

        def discover(mounts):
            """Sample live outputs between full directory scans."""
            if full_scan:
                return scanner.scan(
                    projects, hints, runs, jobs, mounts, self.uid, sampled
                )
            scanner.observe_jobs(jobs, mounts, self.uid, sampled)
            return scanner.explicit_outputs({}, mounts, self.uid)

        refresh = not self.refresh_keys and now >= self.next_refresh
        if refresh:
            self.next_refresh = now + REFRESH_SECONDS
            self.refresh_keys.extend(records)
        drop = [
            key
            for key, row in records.items()
            if (gone := row.get("gone_ts")) and sampled >= epoch(gone) + GONE_SECONDS
        ]
        pending = set(self.moves.queue)
        requested, self.closed_files = self.closed_files, set()
        while self.refresh_keys and len(requested) < BATCH:
            requested.add(self.refresh_keys.popleft())
        rows = [
            {**records[key], **self.current.get(key, {})}
            for key in requested - pending
            if key in records
        ]
        later_directories = defaultdict(list)
        if rows:
            by_session = defaultdict(dict)
            for key, record in records.items():
                if record["source"] == "directory" or record.get("gone_ts"):
                    continue
                stamp = self.current.get(key, {}).get(
                    "written_ts", record["written_ts"]
                )
                parent = Path(record["path"]).parent
                directories = by_session[record["session"]]
                directories[parent] = max(stamp, directories.get(parent, stamp))
            for session, directories in by_session.items():
                latest = sorted(
                    directories.items(), key=lambda item: item[1], reverse=True
                )
                later_directories[session] = [
                    (stamp, path) for path, stamp in latest[:MOVE_DIRECTORIES]
                ]
        observed, current, volumes = await asyncio.to_thread(
            sample_files,
            procs,
            sessions,
            self.candidates(sessions),
            rows,
            set() if refresh else set(self.volumes),
            refresh,
            self.uid,
            discover if full_scan or jobs else None,
            self.moves,
            later_directories,
        )
        sessions = {row["id"] for row in board["sessions"].values()}
        self.persist_refresh(records, current, drop, observed, sessions)
        self.current = {
            key: item for key, item in self.current.items() if key in records
        }
        for key, row in current.items():
            if key in records:
                self.current.setdefault(key, {}).update(
                    (field, value) for field, value in row.items() if field != "path"
                )
        if refresh:
            self.volumes = {}
        self.volumes.update(volumes)
        by_path = {identity_at_path(row): key for key, row in records.items()}
        seen = {key: record["source"] for key, record in records.items()}
        events, open_files = [], set()
        for row in observed:
            if row["session"] not in sessions:
                continue
            key = by_path.setdefault(identity_at_path(row), row["key"])
            source = row["source"]
            if source == "fd":
                open_files.add(key)
            self.current[key] = {"status": "present", **_metadata(row)}
            if key not in seen or (seen[key] == "directory" and source != "directory"):
                seen[key] = source
                events.append({**row, "key": key})
        self.closed_files, self.open_files = self.open_files - open_files, open_files
        if events:
            self.server.log.append_many(events)
        self.sampled_ts = now_ts()
        if digested:
            self.scanning = False

    def persist_refresh(
        self,
        records: dict[str, dict],
        current: dict[str, dict],
        expired: list[str],
        observed: list[dict],
        sessions: set[str],
    ) -> None:
        """Fold moves, first disappearances, restorations and expiry once."""
        observed_paths = {identity_at_path(row): row for row in observed}
        paths = {identity_at_path(row): key for key, row in records.items()}
        events = []
        for key, detail in current.items():
            row = records.get(key)
            if row is None or row["session"] not in sessions:
                continue
            identity = identity_at_path(row)[:-1]
            if path := detail.get("path"):
                replaced = paths.pop((*identity, path), None)
                paths.pop((*identity, row["path"]), None)
                paths[(*identity, path)] = key
                event = dict(type="file_moved", key=key, path=path, **_metadata(detail))
                if replaced and replaced != key:
                    event["replaced_key"] = replaced
                events.append(event)
            elif detail["status"] == "gone" and not row.get("gone_ts"):
                last = {**row, **self.current.get(key, {})}
                events.append(dict(type="file_gone", key=key, **_metadata(last)))
            elif detail["status"] == "present" and row.get("gone_ts"):
                events.append(dict(type="file_returned", key=key, **_metadata(detail)))
        for logical, recent in observed_paths.items():
            key = paths.get(logical)
            row = records.get(key)
            if row is not None and row.get("gone_ts") and key not in current:
                # An FD or fresh write can rediscover the original path between rechecks.
                events.append(dict(type="file_returned", key=key, **_metadata(recent)))
        returned = {
            event["key"]
            for event in events
            if event["type"] in {"file_returned", "file_moved"}
        }
        returned.update(
            event["replaced_key"] for event in events if "replaced_key" in event
        )
        events.extend(
            {"type": "file_expired", "key": key}
            for key in expired
            if key in records and key not in returned
        )
        if events:
            self.server.log.append_many(events)

    def visible_files(self) -> dict[str, dict]:
        """Suppress ambiguous likely claims and those superseded by direct evidence."""
        board = self.server.log.board
        active = {row["id"] for row in board["sessions"].values()}
        groups = defaultdict(list)
        for row in board["files"].values():
            if row["session"] in active:
                groups[identity_at_path(row)[1:]].append(row)
        visible = {}
        for rows in groups.values():
            confirmed = [row for row in rows if row["source"] != "directory"]
            for row in confirmed or (rows if len(rows) == 1 else []):
                visible[row["key"]] = row
        return visible

    def reply(self) -> dict:
        """Return the file rows and their present volumes in deterministic order."""
        from flotilla.telemetry.remote_processes import PING_SECONDS

        board = self.server.log.board
        sessions = {row["id"]: name for name, row in board["sessions"].items()}
        pinged = {ping["key"]: ping["ts"] for ping in board["file_pings"].values()}
        items, present = [], set()
        for key, record in self.visible_files().items():
            name = sessions.get(record["session"])
            if name is None:
                continue
            row = {
                field: record[field]
                for field in ("path", "size_bytes", "written_ts", "source")
            }
            row.update(
                self.current.get(
                    key, {"status": "gone" if record.get("gone_ts") else "unavailable"}
                )
            )
            row.update(
                key=key,
                session_id=record["session"],
                session=name,
                pinged_ts=pinged.get(key),
                confidence="likely" if record["source"] == "directory" else "confirmed",
                evidence=record.get("evidence"),
            )
            if row["status"] == "present":
                present.add(record["device"])
            items.append(row)
        items.sort(
            key=lambda row: (
                STATUS_ORDER[row["status"]],
                -row["size_bytes"],
                row["path"],
                row["session"],
            )
        )
        volumes = (
            v
            for device, v in self.volumes.items()
            if device in present or v["path"] == "/"
        )
        return {
            "sampled_ts": self.sampled_ts,
            "scanning": self.scanning,
            "ping_seconds": PING_SECONDS,
            "items": items,
            "volumes": sorted(volumes, key=lambda value: value["path"]),
        }


async def ping(server: "Server", key: str) -> str:
    """Validate a current identity and queue a file Ping by opaque key."""
    from flotilla.control import Refused, Unknown
    from flotilla.sdk import is_sdk
    from flotilla.telemetry.remote_processes import PING_SECONDS

    board = server.log.board
    record = board["files"].get(key)
    if record is None:
        raise Unknown("unknown file")
    if server.files.current.get(key, {}).get("status") not in {None, "present"}:
        raise Refused("file is no longer present")
    record = record.copy()

    def inspect():
        """Revalidate the recorded identity off the event loop."""
        return check_file(record, Mounts(), server.files.uid)

    status, info = await asyncio.to_thread(inspect)
    if status != "present":
        raise Refused("file is no longer present")
    current = server.files.visible_files().get(key)
    if current is None or current["path"] != record["path"]:
        raise Refused("file attribution is no longer available")
    name = server.log.name_of(record["session"])
    if name is None or not is_sdk(board["sessions"][name]):
        raise Refused("file has no managed session to tell")
    last = max(
        (item["ts"] for item in board["file_pings"].values() if item["key"] == key),
        default=None,
    )
    if last is not None and datetime.now(UTC) < datetime.fromisoformat(
        last
    ) + timedelta(seconds=PING_SECONDS):
        raise Refused(f"file was pinged less than {PING_SECONDS:g} seconds ago")
    ping_id = f"f{server.log.made['file_ping'] + 1}"
    event = dict(
        type="file_ping",
        id=ping_id,
        key=key,
        session=record["session"],
        path=record["path"],
        **file_metadata(info),
    )
    if record["source"] == "directory":
        event["likely"] = True
    server.log.append(event)
    return ping_id


def ping_text(ping: dict) -> str:
    """Write the user's file question, quoting path data literally."""
    from flotilla.telemetry.processes import format_bytes

    path = (
        json.dumps(ping["path"], ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    details = f"{path} ({format_bytes(ping['size_bytes'])}, last written {ping['written_ts']})"
    if ping.get("likely"):
        return (
            f"The user asks whether you recognize the file {details}. It may have been created by one of your jobs. "
            "Reply to the user about whether it is still needed and leave the file intact."
        )
    return (
        f"The user asks whether your file {details} is still needed. "
        "Reply to the user and leave the file intact."
    )


async def deliver_file_pings(server: "Server") -> None:
    """Deliver pending file questions through the existing peer alert channel."""
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping

    for ping_id, each in tuple(server.log.board["file_pings"].items()):
        if each["notified_ts"] is not None:
            continue
        name = server.log.name_of(each["session"])
        if name is None:
            continue
        if is_sleeping(server.log.board["sessions"][name]):
            ensure_awake(server, name, reason="file_ping")
            continue
        text = ping_text(each)
        if await server.push_peer(name, text, {"kind": "file_ping"}):
            alert = {
                "type": "alert",
                "to": name,
                "kind": "file_ping",
                "text": text,
                "delivery": "peer",
            }
            server.log.append_many(
                [alert, {"type": "file_ping_notified", "ids": [ping_id]}]
            )
