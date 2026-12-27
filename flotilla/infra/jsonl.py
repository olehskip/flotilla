"""Reading transcript records: whole files, or only the lines added since the last read."""

import json
import os
from collections.abc import Iterable, Iterator
from contextlib import suppress
from pathlib import Path


def as_mapping(value) -> dict:
    """Keep only object values from native records."""
    return value if isinstance(value, dict) else {}


def decode_native(raw):
    """Decode a native JSON string, ignoring malformed values."""
    with suppress(ValueError, RecursionError):
        if isinstance(raw, str):
            return json.loads(raw)


def decode_record(line: str, *, native: bool = False) -> dict | None:
    """Decode one object, tolerating extra whitespace and parser limits on import."""
    try:
        value = decode_native(line.strip()) if native else json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def records(lines: Iterable[str], *, native: bool = False) -> Iterator[dict]:
    """Yield the JSON objects of the supplied lines, including empty objects."""
    for line in lines:
        if (row := decode_record(line, native=native)) is not None:
            yield row


def file_records(path: Path, *, native: bool = False) -> Iterator[dict]:
    """Read an optional board transcript or a required native import file."""
    if not native and not path.exists():
        return
    with path.open(encoding="utf-8", errors="replace") as lines:
        yield from records(lines, native=native)


class Tail:
    """A file read in steps: each read returns the complete lines added since the previous one."""

    def __init__(self, path: Path):
        """Start before the first byte."""
        self.path = path
        self.inode = 0
        self.offset = 0

    def read(self) -> tuple[bool, list[str]]:
        """Return (restarted, new complete lines); restarted is True when the file was replaced or cut and is read from the start."""
        restarted, lines = self.read_lines()
        return restarted, [line for _, line in lines]

    def read_lines(self) -> tuple[bool, list[tuple[int, str]]]:
        """Return (restarted, (byte offset, line) of each new complete line), as read does."""
        try:
            file = self.path.open("rb")
        except FileNotFoundError:
            return False, []
        with file:
            stat = os.fstat(file.fileno())
            restarted = self.offset > 0 and (
                stat.st_ino != self.inode or stat.st_size < self.offset
            )
            if restarted:
                self.offset = 0
            file.seek(self.offset)
            data = file.read()
        complete = data[: data.rfind(b"\n") + 1]
        self.inode = stat.st_ino
        lines = []
        position = self.offset
        for line in complete.split(b"\n"):
            if line:
                lines.append((position, line.decode("utf-8", errors="replace")))
            position += len(line) + 1
        self.offset += len(complete)
        return restarted, lines
