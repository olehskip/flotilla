"""Publish complete files by replacing a sibling on the same filesystem."""

import os
import secrets
from contextlib import suppress
from pathlib import Path


def atomic_write(
    path: Path | str,
    content: str | bytes,
    mode: int | None = None,
    *,
    create_mode: int = 0o600,
    sync: bool = False,
    dir_fd: int | None = None,
    strict_cleanup: bool = False,
) -> None:
    """Replace a file with UTF-8 text or bytes, optionally under a pinned directory.

    The umask applies to create_mode. An explicit mode sets exact permissions
    before publication. Pinned writes start at mode 0600 before any data is written.
    Callers resolve destination symlinks only when needed.
    """
    path = Path(path)
    if dir_fd is not None and (path.parent != Path(".") or path.name == ".."):
        raise ValueError("expected a filename relative to the open directory")
    temporary = path.with_name(f".flotilla-{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temporary, flags, create_mode, dir_fd=dir_fd)
    try:
        try:
            if dir_fd is not None:
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as file:
                file.write(
                    content.encode("utf-8") if isinstance(content, str) else content
                )
            if mode is not None:
                os.fchmod(fd, mode)
            if sync:
                os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with suppress(FileNotFoundError if strict_cleanup else OSError):
            os.unlink(temporary, dir_fd=dir_fd)
        raise
