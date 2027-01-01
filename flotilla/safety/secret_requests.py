"""Private in-thread secret request cards and protected file delivery."""

from __future__ import annotations

import os
import re
import shlex
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import quote

from flotilla import control
from flotilla.coordination import interactive_requests as _requests
from flotilla.coordination.board_alerts import queue_alert, record_with_alert
from flotilla.coordination.sends import normalized
from flotilla.infra import artifacts
from flotilla.infra.persistence import atomic_write
from flotilla.lifecycle.chat import (
    CALL_MCP_TOOLS,
    REQUEST_SECRET_TOOLS,
    is_request_secret_call,
    request_secret_input,
)
from flotilla.log import _pick, _session_entry
from flotilla.telemetry.alarm_base import AlertLifecycle, seen_events

if TYPE_CHECKING:
    from flotilla.server import Server

SECRET_NAME: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_VAR: re.Pattern[str] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
MAX_VALUE_BYTES: int = 65536
SECRET_EVENTS: tuple[str, ...] = (
    "secret_request",
    "secret_provided",
    "secret_declined",
    "secret_revoked",
)

TARGET_BASENAME = re.compile(r"^(?:\.env|\.env\.[A-Za-z0-9._-]+|[A-Za-z0-9._-]+\.env)$")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_LABEL_CHARS = 200
MAX_DESCRIPTION_CHARS = 1000
MAX_DECLINE_REASON_CHARS = 500
LINK_SLACK_SECONDS = 60
_SECRETS = _requests.Requests(
    "secret_requests", "secret request", lambda row: row["state"], "pending"
)


def derive_env_var(name: str) -> str:
    """Derive a valid shell environment variable name from a secret name."""
    derived = re.sub(r"[^A-Za-z0-9_]", "_", name).upper()
    if not derived or derived[0].isdigit():
        derived = f"_{derived}"
    return derived[:128]


def safe_session_dir_name(session_id: str) -> str:
    """Encode a stable session ID into a safe single directory component."""
    encoded = quote(session_id, safe="")
    if not encoded:
        raise ValueError("session_id must not be empty")
    if encoded in (".", ".."):
        encoded = encoded.replace(".", "%2E")
    return encoded


@contextmanager
def _private_directory(parent: int, name: str) -> Iterator[int]:
    """Open an owner-only (0700) directory relative to an open directory descriptor."""
    with suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=parent)
    fd = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
    try:
        os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_target_parent(
    root: Path, parent_parts: tuple[str, ...], protected: set[Path]
) -> Iterator[int]:
    """Walk parent_parts from canonical root with O_NOFOLLOW and yield the parent directory fd."""
    try:
        folder = os.open(root, DIRECTORY_FLAGS)
    except OSError as error:
        raise control.Refused("session working directory is inaccessible") from error
    try:
        if artifacts.descriptor_path(folder) != root:
            raise control.Refused("session working directory changed")
        for part in parent_parts:
            try:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=folder)
            except FileNotFoundError as error:
                raise control.Refused(
                    "target_file parent directory does not exist"
                ) from error
            except OSError as error:
                raise control.Refused(
                    "target_file path contains a symlink or invalid directory"
                ) from error
            os.close(folder)
            folder = child
            resolved_dir = artifacts.descriptor_path(folder)
            if not resolved_dir.is_relative_to(root) or any(
                resolved_dir.is_relative_to(item) for item in protected
            ):
                raise control.Refused("target_file escapes the session directory")
        yield folder
    finally:
        os.close(folder)


def _parse_target_parts(
    session_dir: str | None, state: Path, target_file: str
) -> tuple[Path, PurePosixPath, set[Path]]:
    """Resolve session_dir and parse target_file into a validated relative POSIX path."""
    if not isinstance(session_dir, str) or not session_dir.strip():
        raise control.Refused("session has no working directory")
    try:
        root = Path(session_dir).resolve(strict=True)
    except (OSError, ValueError) as error:
        raise control.Refused("session working directory does not exist") from error
    if not root.is_dir():
        raise control.Refused("session working directory is not a directory")
    if not isinstance(target_file, str) or not target_file or target_file.endswith("/"):
        raise control.Refused("invalid target_file path")
    if "\\" in target_file or artifacts.CONTROL.search(target_file):
        raise control.Refused("invalid target_file path")
    if ".." in target_file.split("/"):
        raise control.Refused("target_file must not contain '..'")
    rel = PurePosixPath(target_file)
    if rel.is_absolute():
        for base in (root, Path(session_dir)):
            if rel.is_relative_to(base):
                rel = rel.relative_to(base)
                break
        else:
            raise control.Refused("target_file must be inside the session directory")
    if not rel.parts:
        raise control.Refused("invalid target_file path")
    if {".git", "state"}.intersection(rel.parts):
        raise control.Refused("target_file cannot be inside .git or state")
    if not TARGET_BASENAME.fullmatch(rel.name):
        raise control.Refused(
            "target_file must name a .env file (e.g. .env, .env.local, or app.env)"
        )
    protected = artifacts.protected_roots(state)
    if any((root / rel).is_relative_to(item) for item in protected):
        raise control.Refused("target_file is in a protected directory")
    return root, rel, protected


def _regular_file(parent: int, leaf: str, *, recheck: bool = False) -> bool:
    """Allow missing leaves and reject symlinks or special files without following them."""
    try:
        mode = os.lstat(leaf, dir_fd=parent).st_mode
    except FileNotFoundError:
        return False
    if not recheck and stat.S_ISLNK(mode):
        raise control.Refused("target_file must not be a symlink")
    if not stat.S_ISREG(mode):
        raise control.Refused("target_file must be a regular file")
    return True


def validate_target_file(
    session_dir: str | None, state: Path, target_file: str
) -> tuple[str, Path]:
    """Validate an optional session-local .env target file path."""
    root, rel, protected = _parse_target_parts(session_dir, state, target_file)
    with _open_target_parent(root, rel.parts[:-1], protected) as parent:
        _regular_file(parent, rel.name)
    return rel.as_posix(), root / rel


def _find_env_span(lines: list[str], env_var: str) -> slice | None:
    """Return the (start, end) slice of the first env_var assignment in lines, or None."""
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(env_var)}\s*=")
    for index, line in enumerate(lines):
        if not pattern.match(line):
            continue
        rhs = line.split("=", 1)[1].lstrip()
        if rhs.startswith("'"):
            for end in range(index + 1, len(lines) + 1):
                chunk = "".join(lines[index:end]).split("=", 1)[1].lstrip()
                with suppress(ValueError):
                    shlex.split(chunk, comments=True)
                    return slice(index, end)
        return slice(index, index + 1)
    return None


def _edit_target(
    root: Path,
    rel: PurePosixPath,
    protected: set[Path],
    env_var: str,
    value: str | None,
) -> None:
    """Replace an assignment atomically, or remove it when revoking a secret."""
    with _open_target_parent(root, rel.parts[:-1], protected) as parent:
        lines = []
        if _regular_file(parent, rel.name):
            fd = os.open(rel.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(
                fd, "r", encoding="utf-8", errors="surrogateescape"
            ) as handle:
                lines = handle.read().splitlines(keepends=True)
        span = _find_env_span(lines, env_var)
        if span is None:
            if value is None:
                return
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            span = slice(len(lines), len(lines))
        lines[span] = [] if value is None else [f"{env_var}={shlex.quote(value)}\n"]
        payload = "".join(lines).encode("utf-8", errors="surrogateescape")
        if value is not None:
            _regular_file(parent, rel.name, recheck=True)
        atomic_write(rel.name, payload, sync=True, dir_fd=parent)


def _check_size(value: str, message: str) -> None:
    """Validate byte length without including the value in errors."""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("value must be valid UTF-8") from error
    if size > MAX_VALUE_BYTES:
        raise ValueError(message)


def write_secret_file(
    state: Path,
    session_id: str,
    request_id: str,
    secret_name: str,
    env_var: str,
    value: str,
) -> Path:
    """Atomically write a shell-sourceable mode 0600 secret file under state/secrets."""
    if not isinstance(env_var, str) or not ENV_VAR.fullmatch(env_var):
        raise ValueError("invalid env_var")
    if not isinstance(secret_name, str) or not SECRET_NAME.fullmatch(secret_name):
        raise ValueError("invalid secret_name")
    if (
        not isinstance(request_id, str)
        or not request_id
        or any(c in request_id for c in ("/", "\\", "..", "\x00"))
    ):
        raise ValueError("invalid request_id")
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("invalid secret value")
    _check_size(value, f"secret value exceeds {MAX_VALUE_BYTES} bytes")
    state = state.absolute()
    state.mkdir(parents=True, exist_ok=True)
    session_dir = safe_session_dir_name(session_id)
    filename = f"{request_id}-{secret_name}.env"
    payload = f"{env_var}={shlex.quote(value)}\n".encode()

    state_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (
            _private_directory(state_fd, "secrets") as secrets_fd,
            _private_directory(secrets_fd, session_dir) as session_fd,
        ):
            atomic_write(filename, payload, sync=True, dir_fd=session_fd)
    finally:
        os.close(state_fd)
    return state / "secrets" / session_dir / filename


def secure_unlink(path: Path) -> bool:
    """Overwrite a regular secret file with zero bytes, fsync, and unlink it."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False
        remaining = info.st_size
        chunk = bytes(min(remaining, 65536))
        os.lseek(fd, 0, os.SEEK_SET)
        while remaining > 0:
            written = os.write(fd, chunk[:remaining])
            if written <= 0:
                break
            remaining -= written
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    if path.parent.parent.name == "secrets":
        with suppress(OSError):
            os.rmdir(path.parent)
    return True


def _text(field: str, value: object, limit: int, error=control.Refused) -> str | None:
    """Normalize required labels and optional user-facing text."""
    if value is None and field != "label":
        return None
    if not isinstance(value, str):
        suffix = "" if field == "label" else " or null"
        raise error(f"{field} must be a string{suffix}")
    text = normalized(value)
    if len(text) > limit:
        raise error(f"{field} must be at most {limit} characters")
    return text or None


def request_secret(
    server: Server,
    name: str,
    secret_name: object,
    label: object,
    description: object = None,
    env_var: object = None,
    target_file: object = None,
) -> dict:
    """Record a pending secret request and raise its user alert."""
    session = control.known_session(server, name)

    if not isinstance(secret_name, str) or artifacts.CONTROL.search(secret_name):
        raise control.Refused("invalid secret name")
    clean_name = secret_name.strip()
    if not SECRET_NAME.fullmatch(clean_name):
        raise control.Refused(f"secret name must match {SECRET_NAME.pattern}")
    label = _text("label", label, MAX_LABEL_CHARS)
    if not label:
        raise control.Refused("empty label")
    description = _text("description", description, MAX_DESCRIPTION_CHARS)
    if env_var is None:
        env_var = derive_env_var(clean_name)
    elif not isinstance(env_var, str) or not ENV_VAR.fullmatch(env_var):
        raise control.Refused(f"env_var must match {ENV_VAR.pattern}")
    if target_file is not None:
        if not isinstance(target_file, str) or artifacts.CONTROL.search(target_file):
            raise control.Refused("invalid target_file path")
        target_file = target_file.strip() or None
        if target_file:
            target_file, _ = validate_target_file(
                session.get("dir"), server.config.state, target_file
            )

    request_id = f"sr{server.log.made['secret_request'] + 1}"
    lifecycle = AlertLifecycle(server, "secret_request")
    fields = {
        "name": clean_name,
        "label": label,
        "description": description,
        "env_var": env_var,
        "target_file": target_file,
    }
    record = dict(type="secret_request", id=request_id, session=session["id"], **fields)
    record_with_alert(
        lifecycle,
        record,
        f"Secret requested: {label}",
        dict(secret_request_id=request_id, **fields),
    )
    return dict(id=request_id, **fields, state="pending")


def _event(row: dict, kind: str, **details) -> dict:
    """Select only public request metadata for the log."""
    return dict(
        type=kind,
        **_pick(row, "id session name label env_var"),
        **details,
    )


def _resolve(server: Server, event: dict) -> None:
    """Resolve the request and its alerts in the same log batch."""
    lifecycle = AlertLifecycle(server, "secret_request")
    alerts = lifecycle.open(secret_request_id=event["id"])
    server.log.append_many(
        [
            event,
            *(lifecycle.resolution_event(a["id"]) for a in alerts),
            *seen_events(*alerts),
        ]
    )


def provide(
    server: Server, request_id: str, value: str, *, write_target_file: bool = True
) -> dict:
    """Deliver a secret to a mode 0600 file and notify the session without plaintext."""
    row = _SECRETS.require(server, request_id)
    name = server.log.name_of(row["session"])
    if name is None:
        raise control.Refused(
            f"the session that requested {request_id} is not on the board"
        )
    if not isinstance(value, str) or not value.strip():
        raise ValueError("value must not be empty")
    if "\x00" in value:
        raise ValueError("value must not contain NUL bytes")
    _check_size(value, f"value must be at most {MAX_VALUE_BYTES} bytes")
    if type(write_target_file) is not bool:
        raise ValueError("write_target_file must be a boolean")

    session = server.log.board["sessions"][name]
    state = server.config.state
    target = row["target_file"]
    target_file_written = bool(write_target_file and target)
    if target_file_written:
        validate_target_file(session.get("dir"), state, target)
    file_path = write_secret_file(
        state, row["session"], request_id, row["name"], row["env_var"], value
    )
    if target_file_written:
        try:
            _edit_target(
                *_parse_target_parts(session.get("dir"), state, target),
                row["env_var"],
                value,
            )
        except BaseException:
            secure_unlink(file_path)
            raise

    event = _event(
        row,
        "secret_provided",
        file_path=str(file_path),
        target_file=target,
        target_file_written=target_file_written,
    )
    _resolve(server, event)
    lines = [
        f'Secret {request_id} ("{row["label"]}") was provided and saved to a mode 0600 file:',
        str(file_path),
        "Load it in your shell with:",
        f"set -a; source {shlex.quote(str(file_path))}; set +a",
        f"Environment variable: {row['env_var']}",
    ]
    if target_file_written:
        lines.append(f"Also updated {row['target_file']} with {row['env_var']}.")
    lines.append(
        "Never print, echo, log, paste into chat, or commit the secret value or this file."
    )
    _requests.notify(server, name, row, "\n".join(lines), "secret_provided")
    return secret_request_view(server, row)


def decline(server: Server, request_id: str, reason: str | None = None) -> dict:
    """Decline a pending secret request and notify the session."""
    row = _SECRETS.require(server, request_id)
    reason = _text("reason", reason, MAX_DECLINE_REASON_CHARS, ValueError)
    _resolve(server, _event(row, "secret_declined", reason=reason))
    name = server.log.name_of(row["session"])
    if name is not None:
        notice = (
            f'Secret request {request_id} ("{row["label"]}") was declined by the user'
        )
        notice += f": {reason}" if reason else "."
        _requests.notify(server, name, row, notice, "secret_declined")
    return secret_request_view(server, row)


def _revocation(row: dict) -> dict:
    """Unlink the private file and prepare its revocation event."""
    if row.get("file_path"):
        secure_unlink(Path(row["file_path"]))
    return _event(row, "secret_revoked", file_path=row.get("file_path"))


def revoke(server: Server, request_id: str) -> dict:
    """Revoke a provided secret, securely unlinking its protected file."""
    row = _SECRETS.require(server, request_id, "provided")
    event = _revocation(row)
    name = server.log.name_of(row["session"])
    if row.get("target_file_written") and row.get("target_file") and name is not None:
        session = server.log.board["sessions"][name]
        with suppress(control.Refused):
            parts = _parse_target_parts(
                session.get("dir"), server.config.state, row["target_file"]
            )
            with suppress(OSError):
                _edit_target(*parts, row["env_var"], None)
    server.log.append(event)
    if name is not None and server.log.board["sessions"][name]["running"]:
        queue_alert(
            server,
            name,
            "secret",
            f'Secret {request_id} ("{row["label"]}", {row["env_var"]}) was revoked by the user and its secret file was removed.',
        )
    return secret_request_view(server, row)


def cleanup_session(server: Server, session_id: str) -> None:
    """Securely unlink all secret files and revoke open records for a forgotten session."""
    folder = server.config.state / "secrets" / safe_session_dir_name(session_id)
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        info = None
    if info is not None and stat.S_ISDIR(info.st_mode):
        for entry in os.listdir(folder):
            entry_path = folder / entry
            if not secure_unlink(entry_path):
                with suppress(OSError):
                    entry_path.unlink(missing_ok=True)
        with suppress(OSError):
            os.rmdir(folder)

    events = [
        _revocation(row)
        for row in server.log.board["secret_requests"].values()
        if row["session"] == session_id and row["state"] == "provided"
    ]
    lifecycle = AlertLifecycle(server, "secret_request")
    events.extend(
        lifecycle.resolution_event(a["id"]) for a in lifecycle.open(session_id)
    )
    if events:
        server.log.append_many(events)


def secret_request_view(
    server: Server, row: dict, *, board: dict | None = None
) -> dict:
    """Build the API representation using an allowlist of public fields."""
    sid = row["session"]
    name = server.log.name_of(sid) if board is None else _session_entry(board, sid)[0]
    public = (
        "name label description env_var target_file state file_path target_file_written "
        "ts provided_ts declined_ts decline_reason revoked_ts"
    )
    return dict(id=row["id"], session=name, session_id=sid, **_pick(row, public))


def list_requests(
    server: Server, *, only_open: bool = False, session: str | None = None
) -> list[dict]:
    """List secret requests in log order, optionally filtered by state or session."""
    board = server.log.board
    rows = _SECRETS.rows(board, session, only_open)
    return [secret_request_view(server, row, board=board) for row in rows]


def _call_name_label(item: dict) -> tuple[str, str] | None:
    """Return normalized (name, label) from a request_secret chat item, or None."""
    view = item.get("secret_request")
    if not (
        isinstance(view, dict)
        and isinstance(view.get("name"), str)
        and isinstance(view.get("label"), str)
    ):
        view = request_secret_input(_requests.tool_input(item))
    return (view["name"].strip(), normalized(view["label"])) if view else None


def chat_secret_requests(items: list[dict], requests: list[dict]) -> dict[int, dict]:
    """Match request_secret tool items in a chat transcript to recorded secret requests."""
    linked = _requests.linked_calls(
        items,
        requests,
        "secret_request",
        REQUEST_SECRET_TOOLS,
        is_request_secret_call,
        _call_name_label,
        lambda row: (row["name"], row["label"]),
        LINK_SLACK_SECONDS,
        wrapped_tools=CALL_MCP_TOOLS,
    )
    return {index: dict(req) for index, req in linked.items()}


def pending_count(board: dict, session_id: str) -> int:
    """Return the number of pending secret requests for a session."""
    return sum(row["session"] == session_id for row in _SECRETS.rows(board))
