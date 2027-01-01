"""Validate watcher targets and run bounded read-only observations."""

import asyncio
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import quote, urlsplit

import httpx2 as httpx

from flotilla.coordination.graph import load_edges, speaks_to
from flotilla.infra import artifacts, subproc
from flotilla.infra.paths import descriptor_path
from flotilla.lifecycle.git_work import gitlab_credentials
from flotilla.log import _find_session
from flotilla.telemetry.processes import SAMPLE_SECONDS
from flotilla.telemetry.remote_processes import REMOTE_SECONDS, ssh_argv, ssh_env
from flotilla.telemetry.watchers import (
    InvalidWatch,
    RetryCheck,
    UnavailableWatch,
    numeric,
)

if TYPE_CHECKING:
    from flotilla.server import Server

FILE_LIMIT = 8 * 1024 * 1024
LOG_LIMIT = 32 * 1024
HTTP_LIMIT = 512 * 1024
COMMAND_LIMIT = LOG_LIMIT + 2048
SUBPROCESS_TIMEOUT = 4
PATTERN_LIMIT = 256
REMOTE_LOG_SCRIPT = r"""
set -eu
root=$1
path=$2
offset=$3
prior=$4
if [ ! -e "$path" ]; then exit 3; fi
canonical=$(realpath -e -- "$path") || exit 4
case "$canonical" in "$root"/*) ;; *) exit 4;; esac
[ "$canonical" = "$path" ] && [ -f "$path" ] || exit 4
exec 3< "$path"
pinned=$(readlink /proc/self/fd/3) || exit 4
[ "$pinned" = "$path" ] || exit 4
metadata=$(stat -Lc '%d:%i %s %h %Y' /proc/self/fd/3) || exit 4
set -- $metadata
[ "$3" = 1 ] || exit 4
printf '%s %s %s\n' "$1" "$2" "$4"
if [ "$offset" = -1 ]; then exit 0; fi
if [ "$1" != "$prior" ] || [ "$2" -lt "$offset" ]; then offset=0; fi
dd bs=1 skip="$offset" count=32768 status=none <&3
"""
REGEX_SCRIPT = """import json, re, sys
pattern, texts = json.load(sys.stdin)
regex = re.compile(pattern)
json.dump(next((i for i, text in enumerate(texts) if regex.search(text)), None), sys.stdout)
"""
RUN_STATES = {"finish": "ended", "fail": "failed", "stall": "stalled"}
EVENT_FIELDS = {
    "run": {**dict.fromkeys(RUN_STATES, ("id",)), "milestone": ("id", "done")},
    "process": {"exit": ("key",), "stall": ("key", "seconds")},
    "log": {"regex": ("path", "pattern"), "silence": ("path", "seconds")},
    "file": {
        "appears": ("path",),
        "stable": ("path", "seconds"),
        "hash_changed": ("path",),
    },
    "git": {
        **dict.fromkeys(("new_commits", "ref_changed"), ("path", "ref")),
        "merged": ("path", "ref", "base"),
        "clean": ("path",),
    },
    "gitlab": {
        **dict.fromkeys(("pipeline", "job"), ("project", "id", "status")),
        **dict.fromkeys(
            ("mr_merged", "mr_comment", "mr_discussion"), ("project", "id")
        ),
    },
    "session": dict.fromkeys(("idle", "turn_finished"), ("peer",)),
}
PROBE_FIELDS = {"file_size_at_least": "path", "process_cpu_at_most": "key"}

_CONTROL = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
_GIT_REF = r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}"
_SLACK_ID = r"[A-Z0-9]{2,40}"
_TIMESTAMP = r"[0-9]{1,14}\.[0-9]{1,9}"
_FORMATS = {
    "ref": (_GIT_REF, "Git ref"),
    "base": (_GIT_REF, "Git base"),
    "project": (r"[A-Za-z0-9_][A-Za-z0-9_.\-/]{0,254}", "GitLab project"),
    "channel": (_SLACK_ID, "Slack channel"),
    "user": (_SLACK_ID, "Slack user"),
    "thread_ts": (_TIMESTAMP, "Slack thread_ts"),
}


def _require(condition, message):
    if not condition:
        raise InvalidWatch(message)


def _available(condition, message):
    if not condition:
        raise UnavailableWatch(message)


def _timer_fields(params):
    choices = {"delay_seconds", "delay_minutes", "at"} & params.keys()
    _require(
        len(choices) == 1,
        "timer requires exactly one of delay_seconds, delay_minutes, or at",
    )
    return choices


def _probe_fields(params):
    key = params.get("check")
    _require(isinstance(key, str) and key in PROBE_FIELDS, "unknown probe check")
    return {"check", PROBE_FIELDS[key], "threshold"}


def validate(kind: str, params: object) -> dict:
    """Reject missing, malformed and extraneous checker parameters."""
    _require(isinstance(params, dict), "params must be an object")
    spec = _CHECKERS.get(kind, _EMPTY)
    if kind in EVENT_FIELDS:
        event = params.get("event")
        _require(
            isinstance(event, str) and event in EVENT_FIELDS[kind],
            f"unknown {kind} event",
        )
        required = {"event", *EVENT_FIELDS[kind][event]}
    else:
        required = spec.fields(params)
    _require(
        required <= params.keys() <= required.union(spec.optional),
        f"unexpected or missing {kind} parameters",
    )
    for key, value in params.items():
        if key in {
            "seconds",
            "delay_seconds",
            "delay_minutes",
            "interval_seconds",
            "done",
            "threshold",
        }:
            if key == "delay_minutes":
                limit = 1440
            elif key.endswith("seconds"):
                limit = 86_400
            else:
                limit = 1e15
            low = 0.25 if key == "interval_seconds" else 0
            _require(
                numeric(value, low, limit, inclusive=key != "seconds"), f"invalid {key}"
            )
        elif key == "cancel_on_input":
            _require(type(value) is bool, "cancel_on_input must be a boolean")
        elif key == "id" and spec.numeric_id:
            _require(
                type(value) is int and 1 <= value <= 2**53 - 1,
                "GitLab id must be a positive integer",
            )
        elif (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 1024
            or _CONTROL.search(value)
        ):
            raise InvalidWatch(f"invalid {key}")
    if "at" in params:
        aware = False
        with suppress(ValueError):
            aware = datetime.fromisoformat(params["at"]).utcoffset() is not None
        _require(aware, "at must be an offset-aware ISO timestamp")
    if "pattern" in params:
        _require(len(params["pattern"]) <= PATTERN_LIMIT, "regex is too long")
        try:
            re.compile(params["pattern"])
        except (re.error, OverflowError, RecursionError):
            raise InvalidWatch("invalid regex") from None
    for key, (pattern, label) in _FORMATS.items():
        if key in params and not re.fullmatch(pattern, params[key]):
            raise InvalidWatch(f"invalid {label}")
    return dict(params)


def allowed_peer(server: "Server", owner: str, peer: str) -> bool:
    """Verify the current graph using stable identities."""
    name, target = server.log.name_of(owner), server.log.name_of(peer)
    if not name or not target:
        return False
    sessions = server.log.board["sessions"]
    try:
        edges = load_edges(server.config.home, sessions, write=False)
    except (OSError, KeyError, TypeError, ValueError):
        return False
    return target in speaks_to(name, edges, sessions)


def process_target(server: "Server", owner: str, key: str) -> dict:
    """Bind the matching sampled process or container identity owned by the session."""
    item = next(
        (item for item in server.processes.jobs_of(owner) if item["key"] == key), None
    )
    _available(
        item is not None, "No sampled job with that key is owned by this session."
    )
    return {"host": item["host"], "key": key, "container": item["container"]}


def see_process(
    server: "Server", owner: str, target: dict
) -> tuple[dict | None, float]:
    """Read an authoritative fresh sample, distinguishing absence from failure."""
    host = target["host"]
    sample = server.remote.hosts.get(host) if host else server.processes.latest
    max_age = (REMOTE_SECONDS if host else SAMPLE_SECONDS) * 2 + 5
    if not sample or not sample["sampled_ts"] or sample.get("error"):
        raise RetryCheck
    measured = datetime.fromisoformat(sample["sampled_ts"]).timestamp()
    if time.time() - measured > max_age or (
        target["container"] and sample.get("docker_error")
    ):
        raise RetryCheck
    for item in sample["items"]:
        if (
            item["key"] == target["key"]
            and item["session_id"] == owner
            and item["container"] == target["container"]
            and item["host"] == host
        ):
            return item, measured
    return None, measured


def scope(
    server: "Server", owner: str, value: str, *, git: bool = False
) -> tuple[Path, Path]:
    """Find an allowed path relative to the owning session's project."""
    session = _find_session(server.log.board, owner)
    _available(session is not None, "Session is no longer available.")
    directory = session["dir"]
    protected = artifacts.protected_roots(server.config.state)
    try:
        root = artifacts.session_root(directory, protected)
        _available(
            root not in (Path.home(), Path("/")), "A project directory is required."
        )
        requested = (
            Path(".")
            if git and value == "."
            else artifacts.locator(value, value.startswith("/"))
        )
        if requested.is_absolute() and requested.is_relative_to(directory):
            requested = requested.relative_to(directory)
        path = root / requested
        if not (git and path == root):
            artifacts.read_root(path, {root}, protected)
        return root, path
    except artifacts.ArtifactError as error:
        raise UnavailableWatch(
            "Path is outside the session's project or inaccessible."
        ) from error


@contextmanager
def file_descriptor(root: Path, path: Path) -> Iterator[tuple[int, os.stat_result]]:
    """Pin an allowed file by descriptor without following descendant symlinks."""
    fd = None
    try:
        with (
            artifacts.open_root(root) as root_fd,
            artifacts.open_folder(
                root_fd, path.relative_to(root).parts[:-1]
            ) as directory_fd,
        ):
            fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory_fd)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or descriptor_path(fd) != path
            ):
                raise UnavailableWatch("Watched file is inaccessible.")
            yield fd, info
    except FileNotFoundError:
        raise
    except (artifacts.ArtifactError, OSError) as error:
        if isinstance(error, artifacts.ArtifactError) and error.status == 404:
            raise FileNotFoundError from None
        raise UnavailableWatch("Watched file is inaccessible.") from None
    finally:
        if fd is not None:
            os.close(fd)


def read_at(fd: int, path: Path, offset: int, limit: int) -> bytes:
    """Read a bounded slice of an already checked regular file."""
    source = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_NONBLOCK)
    try:
        data = os.pread(source, limit, offset)
        if descriptor_path(fd) != path or os.fstat(fd).st_nlink != 1:
            raise RetryCheck
        return data
    finally:
        os.close(source)


def see_file(server: "Server", row: dict, *, digest: bool = False) -> tuple | None:
    """Read file metadata and optionally the digest of a bounded file."""
    root, path = scope(server, row["owner"], row["params"]["path"])
    try:
        with file_descriptor(root, path) as (fd, info):
            signature = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
            if not digest:
                return signature, None
            _available(
                info.st_size <= FILE_LIMIT, "Watched file exceeds the hash size limit."
            )
            contents = read_at(fd, path, 0, info.st_size + 1)
            final = os.fstat(fd)
            if len(contents) != info.st_size or final.st_mtime_ns != info.st_mtime_ns:
                raise RetryCheck
            return signature, hashlib.sha256(contents).hexdigest()
    except FileNotFoundError:
        return None


async def command(
    argv: list[str],
    *,
    data: bytes = b"",
    cwd: Path | None = None,
    env: dict | None = None,
    limit: int = COMMAND_LIMIT,
) -> tuple[int, bytes]:
    """Run fixed read operations within time and output limits."""
    async with (
        subproc.probe(
            argv, cwd=cwd, env=env, stdin=subproc.PIPE, stderr=subproc.DEVNULL
        ) as process,
        asyncio.timeout(SUBPROCESS_TIMEOUT),
    ):
        if data:
            process.stdin.write(data)
            await process.stdin.drain()
        process.stdin.close()
        out = bytearray()
        while chunk := await process.stdout.read(min(8192, limit + 1 - len(out))):
            out.extend(chunk)
            _available(len(out) <= limit, "Checker output exceeds its limit.")
        return await process.wait(), bytes(out)


async def first_regex_match(pattern: str, texts: list[str]) -> int | None:
    """Find the earliest matching text in a short-lived child process."""
    if not texts:
        return None
    try:
        argv = [sys.executable, "-I", "-c", REGEX_SCRIPT]
        code, result = await command(
            argv, data=json.dumps([pattern, texts]).encode(), limit=32
        )
    except TimeoutError:
        raise UnavailableWatch("Regex evaluation timed out.") from None
    _available(code == 0, "Regex evaluation failed.")
    return json.loads(result)


def local_log(server: "Server", row: dict, cursor: dict | None) -> tuple:
    """Capture a local log identity and the next bounded bytes."""
    root, path = scope(server, row["owner"], row["params"]["path"])
    try:
        with file_descriptor(root, path) as (fd, info):
            identity = f"{info.st_dev}:{info.st_ino}"
            offset = log_offset(cursor, identity, info.st_size)
            data = (
                read_at(fd, path, offset, min(LOG_LIMIT, info.st_size - offset))
                if cursor
                else b""
            )
            return identity, info.st_size, offset, data
    except FileNotFoundError:
        return None, 0, 0, b""


def log_offset(cursor: dict | None, identity: str, size: int) -> int:
    """Start at existing end, or at offset zero after rotation or truncation."""
    if cursor is None:
        return size
    if cursor["identity"] != identity or cursor["offset"] > size:
        return 0
    return cursor["offset"]


async def see_log(server: "Server", row: dict, cursor: dict | None) -> tuple:
    """Read a local or recorded remote log in a bounded window."""
    if not (host := row["params"].get("host")):
        return await server.watchers.blocking(local_log, server, row, cursor)
    entry = server.remote.hosts.get(host)
    if entry is None:
        raise RetryCheck
    record = entry["record"]
    _available(
        record.session == row["owner"], "SSH host is outside this session's ownership."
    )
    root, path = await server.watchers.blocking(
        scope, server, row["owner"], row["params"]["path"]
    )
    offset = str(cursor["offset"] if cursor else -1)
    prior = cursor["identity"] if cursor and cursor["identity"] else "-"
    remote = "sh -s -- " + shlex.join([str(root), str(path), offset, prior])
    try:
        code, out = await command(
            ssh_argv(server.remote.ssh, record, remote),
            data=REMOTE_LOG_SCRIPT.encode(),
            env=ssh_env(),
        )
    except (TimeoutError, OSError):
        raise RetryCheck from None
    if code == 3:
        return None, 0, 0, b""
    _available(code != 4, "Remote log is inaccessible.")
    if code != 0:
        raise RetryCheck
    header, separator, data = out.partition(b"\n")
    match = re.fullmatch(rb"([0-9]+:[0-9]+) ([0-9]+) [0-9]+", header)
    if not separator or match is None:
        raise RetryCheck
    identity, size = match[1].decode(), int(match[2])
    return identity, size, log_offset(cursor, identity, size), data[:LOG_LIMIT]


@asynccontextmanager
async def git_directory(
    server: "Server", row: dict
) -> AsyncIterator[tuple[Path, dict]]:
    """Pin an authorized repository directory for the duration of a read."""
    root, path = await server.watchers.blocking(
        scope, server, row["owner"], row["params"]["path"], git=True
    )
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CEILING_DIRECTORIES": str(root.parent),
        "GIT_NO_LAZY_FETCH": "1",
    }
    try:
        with (
            artifacts.open_root(root) as root_fd,
            artifacts.open_folder(root_fd, path.relative_to(root).parts) as folder_fd,
        ):
            pinned = Path(f"/proc/{os.getpid()}/fd/{folder_fd}")
            code, top = await git_command(pinned, env, "rev-parse", "--show-toplevel")
            if code or not Path(os.fsdecode(top.rstrip(b"\n"))).is_relative_to(root):
                raise UnavailableWatch("No authorized Git worktree was found.")
            _available(
                descriptor_path(folder_fd) == path,
                "Git worktree is inaccessible.",
            )
            yield pinned, env
    except artifacts.ArtifactError:
        raise UnavailableWatch("Git worktree is inaccessible.") from None


async def git_command(
    cwd: Path, env: dict, *args: str, overrides: tuple[str, ...] = ()
) -> tuple[int, bytes]:
    """Run a bounded read-only Git command with optional configuration overrides."""
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    for override in overrides:
        argv.extend(("-c", override))
    return await command([*argv, *args], cwd=cwd, env=env)


async def git_ref(cwd: Path, env: dict, ref: str) -> str | None:
    """Resolve a ref without interpreting it as an option or pathspec."""
    code, output = await git_command(
        cwd, env, "rev-parse", "--verify", "--end-of-options", ref
    )
    if code != 0:
        return None
    result = output.decode().strip()
    _available(
        re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", result),
        "Git returned an invalid object identity.",
    )
    return result


async def git_ancestor(cwd: Path, env: dict, first: str, second: str) -> bool:
    """Check ancestry without modifying the repository."""
    code, _ = await git_command(cwd, env, "merge-base", "--is-ancestor", first, second)
    return code == 0


async def git_view(server: "Server", row: dict, cursor: dict) -> tuple[bool, dict]:
    """Observe branch, ref, merged or worktree state."""
    params, event = row["params"], row["params"]["event"]
    async with git_directory(server, row) as (cwd, env):
        if event == "clean":
            filters = r"^filter\..*\.(process|clean|required)$"
            args = ("config", "--includes", "--null", "--name-only", "--get-regexp")
            code, output = await git_command(cwd, env, *args, filters)
            _available(code in (0, 1), "Git configuration cannot be read.")
            fields = (os.fsdecode(key) for key in output.split(b"\x00") if key)
            overrides = tuple(
                f"{key}={'false' if key.endswith('.required') else ''}"
                for key in fields
            )
            args = ("status", "--porcelain=v1", "--ignore-submodules=all")
            code, output = await git_command(cwd, env, *args, overrides=overrides)
            _available(code == 0, "Git worktree status is unavailable.")
            return true_edge(not output, cursor, event)
        tip = await git_ref(cwd, env, params["ref"])
        if event == "merged":
            base = await git_ref(cwd, env, params["base"])
            if tip is None or base is None:
                return False, cursor
            merged = await git_ancestor(cwd, env, tip, base)
            return true_edge(merged, cursor, event)
        before = cursor.get("tip")
        if event == "ref_changed":
            return "tip" in cursor and tip != before, {"tip": tip}
        advanced = bool(
            before
            and tip
            and tip != before
            and await git_ancestor(cwd, env, before, tip)
        )
        return advanced, {"tip": tip}


def slack_token() -> str:
    """Read the Slack token from the configured environment or FLOTILLA_SLACK_ENV file."""
    if token := os.environ.get("SLACK_BOT_TOKEN"):
        return token
    if env_file := os.environ.get("FLOTILLA_SLACK_ENV", "").strip():
        with suppress(OSError, UnicodeError, ValueError):
            with Path(env_file).expanduser().open(encoding="utf-8") as file:
                body = file.read(16 * 1024 + 1)
            if len(body) <= 16 * 1024:
                for line in body.splitlines():
                    field, equals, value = (
                        line.strip().removeprefix("export ").partition("=")
                    )
                    if equals and field == "SLACK_BOT_TOKEN":
                        parts = shlex.split(value, comments=True)
                        if len(parts) == 1 and parts[0]:
                            return parts[0]
    raise UnavailableWatch("Slack credentials are unavailable.")


async def request_json(url: str, headers: dict, params: dict | None = None) -> object:
    """Make one bounded GET with no redirects or environment proxy credentials."""
    try:
        client = httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=4)
        async with (
            client,
            client.stream("GET", url, headers=headers, params=params) as response,
        ):
            if response.status_code in (408, 429) or response.status_code >= 500:
                raise RetryCheck
            _available(response.status_code == 200, "Provider denied the check.")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                body.extend(chunk)
                _available(
                    len(body) <= HTTP_LIMIT, "Provider response exceeds its size limit."
                )
            return json.loads(body)
    except httpx.TransportError:
        raise RetryCheck from None
    except (UnicodeError, ValueError):
        raise UnavailableWatch("Provider returned invalid data.") from None


def service_origin(value: str) -> str:
    """Accept the configured GitLab HTTP origin without user-info or redirects."""
    with suppress(ValueError):
        origin = urlsplit(value)
        valid = (
            origin.scheme in ("https", "http")
            and origin.hostname
            and origin.path in ("", "/")
            and origin.username is None
            and origin.password is None
            and not origin.query
            and not origin.fragment
        )
        _ = origin.port
        if valid:
            return value.rstrip("/")
    raise UnavailableWatch("GitLab origin is invalid.")


def provider_moment(value: object) -> float | None:
    """Parse provider creation times without leaking invalid values."""
    with suppress(ValueError, TypeError, OverflowError):
        return datetime.fromisoformat(value).timestamp()
    return None


async def gitlab_view(server: "Server", row: dict, cursor: dict) -> tuple[bool, dict]:
    """Observe a configured GitLab pipeline, job, MR or new MR note."""
    base, token = await server.watchers.blocking(gitlab_credentials)
    _available(base and token, "GitLab credentials are unavailable.")
    params, event = row["params"], row["params"]["event"]
    headers = {"PRIVATE-TOKEN": token}
    origin, project = service_origin(base), quote(params["project"], safe="")
    resource = {"pipeline": "pipelines", "job": "jobs"}.get(event, "merge_requests")
    url = f"{origin}/api/v4/projects/{project}/{resource}/{params['id']}"
    if event in ("mr_comment", "mr_discussion"):
        url += "/notes" if event == "mr_comment" else "/discussions"
        page_params = {"per_page": 50}
        if event == "mr_comment":
            page_params.update(order_by="created_at", sort="desc")
        before, notes = cursor.get("note", 0), {}
        for page in range(1, 6):
            batch = await request_json(url, headers, {**page_params, "page": page})
            if not isinstance(batch, list) or not all(
                isinstance(item, dict) for item in batch
            ):
                raise UnavailableWatch("GitLab returned invalid notes.")
            for item in batch:
                group = item.get("notes", []) if event == "mr_discussion" else (item,)
                for note in group:
                    if isinstance(note, dict) and type(note.get("id")) is int:
                        notes[note["id"]] = note
            if len(batch) < 50 or (
                event == "mr_comment" and notes and min(notes) <= before
            ):
                break
        for note_id, note in sorted(notes.items()):
            created = provider_moment(note.get("created_at"))
            if (
                note_id > before
                and created is not None
                and created >= row["created"]
                and not note.get("system")
            ):
                return True, {"note": note_id}
        return False, {"note": max(before, *notes) if notes else before}
    response = await request_json(url, headers)
    _available(isinstance(response, dict), "GitLab returned invalid status.")
    matched = (
        response.get("state") == "merged"
        if event == "mr_merged"
        else response.get("status") == params["status"]
    )
    if event == "mr_merged" and matched and "true" not in cursor:
        merged = provider_moment(response.get("merged_at"))
        cursor = {"true": merged is None or merged < row["created"]}
    return true_edge(matched, cursor)


async def slack_view(server: "Server", row: dict, cursor: dict) -> tuple[bool, dict]:
    """Observe the next matching Slack message without exposing its contents."""
    token = await server.watchers.blocking(slack_token)
    params, thread = row["params"], row["params"].get("thread_ts")
    url = f"https://slack.com/api/conversations.{'replies' if thread else 'history'}"
    headers = {"Authorization": f"Bearer {token}"}
    before = cursor.get("oldest", f"{row['created']:.6f}")
    query = {"channel": params["channel"], "oldest": before, "limit": 50}
    query.update({"ts": thread} if thread else {})
    new = []
    for _ in range(5):
        response = await request_json(url, headers, query)
        _available(isinstance(response, dict), "Slack denied the check.")
        if not response.get("ok") and response.get("error") == "ratelimited":
            raise RetryCheck
        _available(response.get("ok"), "Slack denied the check.")
        batch = response.get("messages", [])
        _available(isinstance(batch, list), "Slack returned invalid messages.")
        for item in batch:
            ts = item.get("ts") if isinstance(item, dict) else None
            if (
                isinstance(ts, str)
                and re.fullmatch(_TIMESTAMP, ts)
                and float(ts) > float(before)
                and ts != thread
            ):
                new.append(item)
        metadata = response.get("response_metadata") or {}
        if not (next_page := metadata.get("next_cursor")):
            break
        query["cursor"] = next_page
    new.sort(key=lambda item: float(item["ts"]))
    candidates = [
        item
        for item in new
        if "user" not in params or item.get("user") == params["user"]
    ]
    first = 0 if candidates else None
    if "pattern" in params:
        first = await first_regex_match(
            params["pattern"], [str(item.get("text", ""))[:2048] for item in candidates]
        )
    if first is not None:
        return True, {"oldest": candidates[first]["ts"]}
    return False, {"oldest": new[-1]["ts"] if new else before}


async def _timer(server, row, created):
    params = row["params"]
    if "at" in params:
        due = datetime.fromisoformat(params["at"]).timestamp()
    elif "delay_minutes" in params:
        due = created + params["delay_minutes"] * 60
    else:
        due = created + params["delay_seconds"]
    return {}, {"due": due}


async def _process(server, row, created):
    return process_target(server, row["owner"], row["params"]["key"]), {}


async def _session(server, row, created):
    peer = server.log.board["sessions"].get(row["params"]["peer"])
    _available(
        peer is not None and allowed_peer(server, row["owner"], peer["id"]),
        "Peer is outside the session's graph.",
    )
    return {"peer": peer["id"]}, {}


async def _probe(server, row, created):
    if row["params"]["check"] == "process_cpu_at_most":
        return await _process(server, row, created)
    await server.watchers.blocking(scope, server, row["owner"], row["params"]["path"])
    return {}, {}


async def _file_observation(server, row):
    return await server.watchers.blocking(
        see_file, server, row, digest=row["params"].get("event") == "hash_changed"
    )


async def _file(server, row, created):
    with suppress(RetryCheck):
        return {}, file_cursor(await _file_observation(server, row), created)
    return {}, file_cursor(None, created)


async def _log(server, row, created):
    if host := row["params"].get("host"):
        entry = server.remote.hosts.get(host)
        if entry is None or entry["record"].session != row["owner"]:
            raise UnavailableWatch(
                "No SSH connection to that host is recorded for this session."
            )
    with suppress(RetryCheck):
        identity, size, offset, _ = await see_log(server, row, None)
        return {}, _log_cursor(identity, size, offset, created)
    return {}, {}


async def _git(server, row, created):
    with suppress(RetryCheck):
        return {}, (await git_view(server, row, {}))[1]
    return {}, {}


async def _run(server, row, created):
    owned_run(server, row["owner"], row["params"]["id"])
    return {}, {}


async def prepare(
    server: "Server", owner: str, kind: str, params: dict, created: float
) -> tuple[dict, dict]:
    """Bind identities and establish baselines before making a watch visible."""
    bind = _CHECKERS.get(kind, _EMPTY).bind
    return (
        await bind(server, {"owner": owner, "params": params}, created)
        if bind
        else ({}, {})
    )


def owned_run(server: "Server", owner: str, run_id: str) -> dict:
    """Return a tracked run owned by the registering session."""
    run = server.log.board["runs"].get(run_id)
    _available(
        run is not None and run["session"] == owner, "The tracked run is unavailable."
    )
    return run


def file_cursor(observation: tuple | None, now: float) -> dict:
    """Remember file metadata, digest, and the start of the stable interval."""
    if observation is None:
        return {"present": False}
    signature, digest = observation
    return {
        "present": True,
        "signature": signature,
        "digest": digest,
        "since": now,
        "stable": False,
    }


def true_edge(matched: bool, cursor: dict, field: str = "true") -> tuple[bool, dict]:
    """Arm ordinary checks immediately. Git edges require a known false baseline."""
    armed = not cursor.get(field) if field == "true" else cursor.get(field) is False
    return matched and armed, {field: matched}


def _log_cursor(identity, size, offset, growth):
    """Track the bounded read position and last known growth together."""
    return {"identity": identity, "size": size, "offset": offset, "growth": growth}


def _interval_edge(cursor, observed, field, reached):
    """Carry interval state forward and fire once per continuous interval."""
    observed[field] = reached
    return reached and not cursor.get(field), observed, None


async def check_log(server: "Server", row: dict) -> tuple[bool, dict, None]:
    """Check appended complete lines or a period of known silence."""
    cursor, params = row["cursor"], row["params"]
    baseline = cursor if "offset" in cursor else None
    try:
        identity, size, offset, data = await see_log(server, row, baseline)
    except RetryCheck:
        reset = {**baseline, "growth": None, "silent": False} if baseline else None
        raise RetryCheck(reset) from None
    now = time.time()
    changed = identity != cursor.get("identity") or size != cursor.get("size")
    growth = now if changed or cursor.get("growth") is None else cursor["growth"]
    observed = _log_cursor(identity, size, offset, growth)
    if params["event"] == "silence":
        silent = identity is not None and now - growth >= params["seconds"]
        return _interval_edge(cursor, observed, "silent", silent)
    # Carry partial lines forward unless a single line fills the bounded window.
    boundary = data.rfind(b"\n")
    if baseline is None or not data or (boundary < 0 and len(data) < LOG_LIMIT):
        return False, observed, None
    chunk = data[: boundary + 1] if boundary >= 0 else data
    lines = chunk.splitlines(keepends=True)
    first = await first_regex_match(
        params["pattern"],
        [line.decode(errors="replace").rstrip("\r\n") for line in lines],
    )
    observed["offset"] += (
        len(chunk) if first is None else sum(map(len, lines[: first + 1]))
    )
    return first is not None, observed, None


async def check_file(server: "Server", row: dict) -> tuple[bool, dict, None]:
    """Check presence, stability or a same-path digest change."""
    event, cursor = row["params"]["event"], row["cursor"]
    current = file_cursor(await _file_observation(server, row), time.time())
    if not current["present"]:
        return False, current, None
    if event == "appears":
        return not cursor["present"], {"present": True}, None
    if event == "hash_changed":
        matched = bool(cursor.get("digest") and cursor["digest"] != current["digest"])
        return matched, {"present": True, "digest": current["digest"]}, None
    if cursor.get("signature") != current["signature"]:
        return False, current, None
    current["since"] = cursor["since"]
    stable = time.time() - current["since"] >= row["params"]["seconds"]
    return _interval_edge(cursor, current, "stable", stable)


async def check_process(server: "Server", row: dict) -> tuple[bool, dict, None]:
    """Signal a sampled identity exit or continuous near-zero CPU."""
    event, cursor = row["params"]["event"], row["cursor"]
    try:
        item, measured = see_process(server, row["owner"], row["target"])
    except RetryCheck:
        raise RetryCheck({}) from None
    if event == "exit":
        return *true_edge(item is None, cursor), None
    _available(item is not None, "The sampled job exited.")
    if (cpu := item["cpu_pct"]) is None or cpu > 0.1:
        return False, {}, None
    since = cursor.get("since", measured)
    stalled = measured - since >= row["params"]["seconds"]
    return _interval_edge(cursor, {"since": since}, "stalled", stalled)


async def check_probe(server: "Server", row: dict) -> tuple[bool, dict, str | None]:
    """Run one typed, read-only metric comparison."""
    params = row["params"]
    if params["check"] == "file_size_at_least":
        file = await server.watchers.blocking(see_file, server, row)
        value = file[0][2] if file else None
        matched = value is not None and value >= params["threshold"]
    else:
        item, _ = see_process(server, row["owner"], row["target"])
        value = item["cpu_pct"] if item else None
        matched = value is not None and value <= params["threshold"]
    fired, cursor = true_edge(matched, row["cursor"])
    return fired, cursor, f"Observed value: {value:.3g}." if fired else None


async def _check_session(server, row):
    _available(
        allowed_peer(server, row["owner"], row["target"]["peer"]),
        "Peer is no longer available in the session's graph.",
    )
    # Runner links capture transitions between checks.
    return False, row["cursor"], None


async def _check_run(server, row):
    params, event = row["params"], row["params"]["event"]
    run = owned_run(server, row["owner"], params["id"])
    if event == "milestone":
        progress = (
            server.run_live.get(run["id"], {}).get("progress") or run["progress"] or {}
        )
        done = progress.get("done")
        matched = done is not None and done >= params["done"]
    else:
        matched = run["state"] == RUN_STATES[event]
    return *true_edge(matched, row["cursor"]), None


def _view(observe):
    async def evaluate(server, row):
        return *await observe(server, row, row["cursor"]), None

    return evaluate


class _WatchChecker(NamedTuple):
    """Pair validation rules and an optional registration baseline with each observation."""

    evaluate: Callable | None = None
    bind: Callable | None = None
    fields: Callable = lambda params: set()
    optional: tuple = ()
    numeric_id: bool = False


_EMPTY = _WatchChecker()
_CHECKERS = {
    "timer": _WatchChecker(
        bind=_timer,
        fields=_timer_fields,
        optional=("interval_seconds", "cancel_on_input"),
    ),
    "run": _WatchChecker(_check_run, _run),
    "log": _WatchChecker(check_log, _log, optional=("host",)),
    "file": _WatchChecker(check_file, _file),
    "process": _WatchChecker(check_process, _process),
    "session": _WatchChecker(_check_session, _session),
    "probe": _WatchChecker(check_probe, _probe, _probe_fields),
    "git": _WatchChecker(_view(git_view), _git),
    "gitlab": _WatchChecker(_view(gitlab_view), numeric_id=True),
    "slack": _WatchChecker(
        _view(slack_view),
        fields=lambda params: {"channel"},
        optional=("thread_ts", "user", "pattern"),
    ),
}


async def check(server: "Server", row: dict) -> tuple[bool, dict, str | None]:
    """Dispatch an observation to its checker and return match, cursor and safe detail."""
    evaluate = _CHECKERS[row["kind"]].evaluate
    if evaluate is None:
        raise KeyError(row["kind"])
    return await evaluate(server, row)
