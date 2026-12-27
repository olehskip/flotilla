"""state/client-errors.log: the errors the board's page reports, one JSON line each, rotated like state/access.log."""

import os
from pathlib import Path

FILE = "client-errors.log"
MAX_BYTES = 5 * 2**20
BACKUPS = 3


def append(state: Path, line: str) -> None:
    """Append one line to state/client-errors.log (mode 600), first rotating it to .1 to .3 when the line would pass 5 MB."""
    path = state / FILE
    data = (line + "\n").encode()
    if path.exists() and path.stat().st_size + len(data) > MAX_BYTES:
        for number in range(BACKUPS - 1, 0, -1):
            older = path.with_name(f"{FILE}.{number}")
            if older.exists():
                older.replace(path.with_name(f"{FILE}.{number + 1}"))
        path.replace(path.with_name(f"{FILE}.1"))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)


def lines(state: Path) -> list[str]:
    """Return the lines of state/client-errors.log and its rotated files, oldest first."""
    files = [state / f"{FILE}.{number}" for number in range(BACKUPS, 0, -1)]
    return [
        line
        for path in [*files, state / FILE]
        if path.exists()
        for line in path.read_text().splitlines()
        if line
    ]
