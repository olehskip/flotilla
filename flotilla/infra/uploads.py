"""Find the uploaded image files named in a session's sends."""

import re
from collections.abc import Iterable
from pathlib import Path

IMAGE_LINE = re.compile(r"^\[image: (.+)\]$")
UNSAFE_SESSION = re.compile(r"[^a-zA-Z0-9._-]")


def upload_folder(state: Path, session_id: str) -> Path:
    """Return the upload directory of the session's stable board ID."""
    return state / "uploads" / UNSAFE_SESSION.sub("_", session_id)


def upload_folders(state: Path, *session_ids: str | None) -> tuple[Path, ...]:
    """Return the distinct upload directories for one session's IDs."""
    return tuple(dict.fromkeys(upload_folder(state, sid) for sid in session_ids if sid))


def image_path(line: str) -> str | None:
    """Return the path named by one image line, when present."""
    match = IMAGE_LINE.fullmatch(line.strip())
    return match[1] if match else None


def uploaded_path(value: str, folders: Path | Iterable[Path]) -> Path | None:
    """Return an existing file directly in one of the session's upload directories."""
    roots = (folders,) if isinstance(folders, Path) else tuple(folders)
    try:
        path = Path(value).resolve()
        return (
            path
            if any(path.parent == folder.resolve() for folder in roots)
            and path.is_file()
            else None
        )
    except (OSError, ValueError):
        return None
