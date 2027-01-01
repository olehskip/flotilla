"""Bound the board-tool result text sent over serve's socket."""

import asyncio
import json
import logging
import os
import uuid
from bisect import bisect_right as _bisect_right
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger(__name__)
MIN_OUTPUT_BYTES = 1024
MAX_OUTPUT_BYTES = 1048576


def configured_output_cap() -> int:
    """Read the serve-only limit for the inline tool result."""
    try:
        cap = int(os.environ.get("FLOTILLA_TOOL_OUTPUT_MAX_BYTES", "32768"))
    except ValueError:
        cap = 0
    if not MIN_OUTPUT_BYTES <= cap <= MAX_OUTPUT_BYTES:
        raise ValueError(
            "FLOTILLA_TOOL_OUTPUT_MAX_BYTES must be an integer from 1024 to 1048576"
        )
    return cap


def unknown_tool(name: str) -> str:
    """Return a refusal without echoing an oversized unregistered tool name."""
    refusal = f"unknown tool {name}"
    return (
        "unknown tool"
        if len(refusal.encode("utf-8", "backslashreplace")) > MIN_OUTPUT_BYTES
        else refusal
    )


@contextmanager
def private_directory(parent: int, name: str) -> Iterator[int]:
    """Open an owner-only spill directory relative to an open directory."""
    with suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=parent)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def save_output(state: Path, path: Path, payload: bytes) -> None:
    """Create a private result file and remove it if the write fails."""
    root, session, filename = path.relative_to(state).parts
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    state_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (
            private_directory(state_fd, root) as spill_fd,
            private_directory(spill_fd, session) as session_fd,
        ):
            fd = os.open(filename, flags, 0o600, dir_fd=session_fd)
            try:
                with os.fdopen(fd, "wb") as file:
                    os.fchmod(file.fileno(), 0o600)
                    file.write(payload)
            except OSError:
                with suppress(OSError):
                    os.unlink(filename, dir_fd=session_fd)
                raise
    finally:
        os.close(state_fd)


async def bound_result(
    state: Path, session_id: str, tool: str, message: str, cap: int
) -> str:
    """Return the original text or a size-bounded descriptor of its saved output."""
    payload = message.encode("utf-8", "backslashreplace")
    if len(payload) <= cap:
        return message

    # Legacy IDs contain a slash between the timestamp and screen name.
    session_dir = quote(session_id, safe="")
    if session_dir in (".", ".."):
        session_dir = session_dir.replace(".", "%2E")
    state = state.absolute()
    path = state / "tool-results" / session_dir / f"{uuid.uuid4().hex}.txt"
    info = {
        "truncated": True,
        "tool": tool,
        "total_bytes": len(payload),
        "path": str(path),
    }

    def descriptor(preview: str) -> bytes:
        """Serialize one prefix and count the bytes after escaping."""
        return json.dumps(
            {**info, "preview": preview}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8", "backslashreplace")

    try:
        if len(descriptor("")) > cap:
            raise OSError("the result path does not fit the reply")
        await asyncio.to_thread(save_output, state, path, payload)
    except OSError as error:
        logger.warning("Could not save board tool output: %s", error)
        info["path"] = None
        info["spill_error"] = "full tool output could not be saved"

    preview = payload[:2048].decode("utf-8", "ignore")
    lengths = range(1, len(preview) + 1)
    fit = _bisect_right(lengths, cap, key=lambda size: len(descriptor(preview[:size])))
    return descriptor(preview[:fit]).decode("utf-8")
