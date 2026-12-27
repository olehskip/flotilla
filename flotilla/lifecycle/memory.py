"""Claude Code's memory folder of a project: read it, and change its files atomically."""

import errno
import json
import os
import re
import secrets
import stat
from contextlib import suppress as _suppress
from datetime import UTC, datetime
from pathlib import Path

from flotilla.infra.paths import DIRECTORY_FLAGS
from flotilla.log import format_ts

INDEX = "MEMORY.md"
MAX_BYTES = 256 * 1024
# What os.open gives for a path that is gone, is not a folder, or is a symlink under O_NOFOLLOW.
NOT_READ = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
FILE_NAME = re.compile(r"[A-Za-z0-9_.-]+\.md")
# First characters that make a YAML scalar mean something else when plain.
YAML_INDICATORS = tuple("-?:,[]{}#&*!|>'\"%@`")


class Refused(Exception):
    """A memory change flotilla declines; the reason is the message."""


def scalar(value: str) -> str | None:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return json.loads(value)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value or None


def _split_header(text):
    lines = text.split("\n")
    if lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return lines[1:i], "\n".join(lines[i + 1 :])
    return None, text


def frontmatter(text: str) -> tuple[dict[str, str | None], str]:
    head, body = _split_header(text)
    if head is None:
        return {}, body
    fields: dict[str, str | None] = {}
    parent = None
    for line in head:
        key, colon, value = line.strip().partition(":")
        if not colon or not key:
            continue
        if line[:1] in (" ", "\t") and parent is not None:
            key = f"{parent}.{key}"
        else:
            parent = key
        fields[key] = scalar(value.strip())
    return fields, body.lstrip("\n")


def _open_read(path, flags, folder=None):
    """Skip missing paths and links during scans. Writes use stricter checks."""
    try:
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=folder)
    except OSError as error:
        if error.errno not in NOT_READ:
            raise
        return None


def read_file(folder: int, name: str) -> tuple[str, float] | None:
    if (fd := _open_read(name, os.O_NONBLOCK, folder)) is None:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        data = file.read(MAX_BYTES)
    return data.decode("utf-8", errors="replace"), info.st_mtime


def read_memory(folder: Path) -> dict:
    result = {"dir": str(folder), "index": None, "files": []}
    if (fd := _open_read(folder, os.O_DIRECTORY)) is None:
        return result
    try:
        for name in sorted(n for n in os.listdir(fd) if n.endswith(".md")):
            if (found := read_file(fd, name)) is None:
                continue
            text, mtime = found
            if name == INDEX:
                result["index"] = text
                continue
            fields, body = frontmatter(text)
            result["files"].append(
                {
                    "file": name,
                    "name": fields.get("name"),
                    "description": fields.get("description"),
                    "type": fields.get("metadata.type") or fields.get("type"),
                    "text": body,
                    "mtime": format_ts(datetime.fromtimestamp(mtime, UTC)),
                }
            )
    finally:
        os.close(fd)
    result["files"].sort(key=lambda file: file["mtime"], reverse=True)
    return result


def check_name(file: str) -> None:
    if not FILE_NAME.fullmatch(file):
        raise Refused("memory file names must match [A-Za-z0-9_.-]+\\.md")
    if file == INDEX:
        raise Refused(f"{INDEX} is changed with memory-index")


def open_folder(folder: Path, create: bool) -> int:
    if create:
        with _suppress(FileExistsError):
            os.mkdir(folder)
    try:
        return os.open(folder, DIRECTORY_FLAGS)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise Refused("the memory folder is a symlink")
        if error.errno == errno.ENOENT:
            raise Refused("there is no memory folder")
        raise


def current(folder: int, name: str) -> bytes | None:
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise Refused(f"{name} is a symlink")
    if not stat.S_ISREG(info.st_mode):
        raise Refused(f"{name} is not a regular file")
    if info.st_size > MAX_BYTES:
        raise Refused(f"{name} is over {MAX_BYTES // 1024} KB")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
    with os.fdopen(fd, "rb") as file:
        return file.read()


def write_atomic(folder: int, name: str, data: bytes) -> None:
    if len(data) > MAX_BYTES:
        raise Refused(f"{name} would be over {MAX_BYTES // 1024} KB")
    try:
        mode = stat.S_IMODE(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        mode = None
    temp = f".{name}.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o666, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as file:
            if mode is not None:
                os.fchmod(file.fileno(), mode)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(temp, dir_fd=folder)
        raise


def apply_changes(folder: int, changes: dict[str, bytes | None]) -> None:
    for name, data in changes.items():
        if data is not None:
            write_atomic(folder, name, data)
        elif current(folder, name) is not None:
            os.unlink(name, dir_fd=folder)


def yaml_value(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise Refused("name, description and type must be one line")
    plain = (
        value
        and value == value.strip()
        and not value.startswith(YAML_INDICATORS)
        and ": " not in value
        and " #" not in value
        and not value.endswith(":")
    )
    return value if plain else json.dumps(value, ensure_ascii=False)


def set_field(head: list[str], key: str, value: str) -> list[str]:
    top = [i for i, line in enumerate(head) if line[:1] not in (" ", "\t")]
    named = {head[i].partition(":")[0].strip(): i for i in top}
    nested = key == "type" and "metadata" in named
    section = "metadata" if nested else key
    if section in named:
        start = named[section]
        end = next((i for i in top if i > start), len(head))
        if not nested:
            return [*head[:start], f"{key}: {value}", *head[end:]]
        for i in range(start + 1, end):
            if head[i].strip().partition(":")[0] == "type":
                indent = head[i][: len(head[i]) - len(head[i].lstrip())]
                return [*head[:i], f"{indent}type: {value}", *head[i + 1 :]]
        return [*head[: start + 1], f"  type: {value}", *head[start + 1 :]]
    if key == "type":
        return [*head, "metadata:", f"  type: {value}"]
    return [*head, f"{key}: {value}"]


def with_fields(text: str, fields: dict[str, str], body: str | None) -> str:
    head, rest = _split_header(text)
    if head is None:
        head, rest = [], "\n" + text
    for key, value in fields.items():
        head = set_field(head, key, yaml_value(value))
    if body is not None:
        rest = "\n" + body
    return "\n".join(["---", *head, "---", rest])


def index_line(file: str, name: str, description: str) -> str:
    return f"- [{name}]({file}) — {description}"


def with_line(index: str, line: str) -> str:
    separator = "\n" if index and not index.endswith("\n") else ""
    return f"{index}{separator}{line}\n"


def without_file(index: str, file: str) -> str:
    return "".join(
        line for line in index.splitlines(keepends=True) if f"({file})" not in line
    )
