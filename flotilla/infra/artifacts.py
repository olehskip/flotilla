"""Discover session Markdown and Mermaid files and read requested local text."""

import errno
import hashlib
import os
import re
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from itertools import pairwise as _pairwise
from pathlib import Path

from flotilla.infra.paths import (
    DIRECTORY_FLAGS,
    deepest_root,
    descriptor_path,
    hidden_below,
    within_any,
)
from flotilla.log import format_ts

MAX_BYTES = 512 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
INLINE_MEDIA_TYPES = {
    **IMAGE_MEDIA_TYPES,
    ".pdf": "application/pdf",
    ".txt": "text/plain",
}
MERMAID_SUFFIXES = (".mmd", ".mermaid")
ARTIFACT_SUFFIXES = (".md", *MERMAID_SUFFIXES)
BINARY_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class ArtifactError(Exception):
    """Report a safe filesystem error with its HTTP status."""

    def __init__(self, status: int, message: str):
        """Keep public error fields independent of filesystem exception text."""
        super().__init__(message)
        self.status = status


def open_error(error: OSError) -> ArtifactError:
    """Map filesystem errors to path-free artifact errors."""
    if error.errno == errno.ENOENT:
        return ArtifactError(404, "Artifact path does not exist")
    if error.errno == errno.ENAMETOOLONG:
        return ArtifactError(400, "Invalid artifact path")
    return ArtifactError(403, "Artifact path is inaccessible")


@contextmanager
def _path_errors():
    """Translate filesystem errors without exposing private paths."""
    try:
        yield
    except OSError as error:
        raise open_error(error) from error


def session_root(directory: str | None, protected: set[Path]) -> Path:
    """Reject protected session directories before opening them."""
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise ArtifactError(404, "Session directory does not exist")
    with _path_errors():
        root = Path(directory).resolve(strict=True)
        if forbidden(root, protected):
            raise ArtifactError(403, "Artifact path is forbidden")
        return root


@contextmanager
def open_root(root: Path):
    """Pin the authorized canonical root without resolving it again."""
    with _path_errors():
        try:
            fd = os.open(root, DIRECTORY_FLAGS)
        except NotADirectoryError as error:
            raise ArtifactError(404, "Session directory does not exist") from error
    try:
        with _path_errors():
            if descriptor_path(fd) != root:
                raise ArtifactError(403, "Artifact path is inaccessible")
            yield fd
    finally:
        os.close(fd)


def locator(value: str, absolute: bool) -> Path:
    """Validate path syntax before path normalization or filesystem access."""
    if value.startswith("/") != absolute or "\\" in value or CONTROL.search(value):
        raise ArtifactError(400, "Invalid artifact path")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ArtifactError(400, "Invalid artifact path") from error
    parts = value[int(absolute) :].split("/")
    if "" in parts or "." in parts:
        raise ArtifactError(400, "Invalid artifact path")
    if ".." in parts:
        raise ArtifactError(403, "Artifact path is forbidden")
    return Path(value)


def secret_path(path: Path) -> bool:
    """Recognize protected names even if they occur above a read root."""
    parts = [part.casefold() for part in path.parts]
    if any(
        part == ".ssh"
        or part.endswith((".env", ".pem", ".key"))
        or part.startswith(".env.")
        or "oauth-token" in part
        or "credentials" in part
        for part in parts
    ):
        return True
    return any(
        parent == "state"
        and (name in ("passwd", "secrets") or name.startswith("flotilla.db"))
        for parent, name in _pairwise(parts)
    )


def protected_roots(state: Path) -> set[Path]:
    """Exclude both configured and canonical locations on every read."""
    home = Path.home()
    protected = {
        state,
        state / "secrets",
        home / ".codex",
        home / ".claude",
        home / ".gemini" / "antigravity-cli",
    }
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "FLOTILLA_AGY_HOME"):
        if name := os.environ.get(key):
            protected.add(Path(name).expanduser().absolute())
    return protected | {path.resolve() for path in protected}


def forbidden(path: Path, protected: set[Path]) -> bool:
    """Apply the same exclusions to session roots and file paths."""
    return secret_path(path) or within_any(path, protected)


def _authorize_relative(root: Path, protected: set[Path], path: Path) -> None:
    """Reject hidden, protected, and state paths before the no-follow walk."""
    read_root(root / path, {root}, protected)
    if "state" in path.parts:
        raise ArtifactError(403, "Artifact path is forbidden")


def relative_path(root: Path, protected: set[Path], path: Path) -> Path:
    """Authorize a relative Markdown or Mermaid file in the session directory."""
    _authorize_relative(root, protected, path)
    if path.suffix not in ARTIFACT_SUFFIXES:
        raise ArtifactError(400, "Artifact path must name a Markdown or Mermaid file")
    return path


def read_root(path: Path, roots: set[Path], protected: set[Path]) -> Path:
    """Authorize one spelling using the most specific matching directory."""
    root = deepest_root(path, roots)
    if (
        root is None
        or root == path
        or forbidden(path, protected)
        or hidden_below(path, root)
    ):
        raise ArtifactError(403, "Artifact path is forbidden")
    return root


def configured_artifact_roots() -> list[str]:
    """Return the extra roots selected by the serve configuration."""
    configured = os.environ.get("FLOTILLA_ARTIFACT_ROOTS")
    return [str(Path.home())] if configured is None else configured.split(os.pathsep)


def artifact_directories(names: list[str | None]) -> Iterator[tuple[str, Path, Path]]:
    """Yield the configured and resolved spellings of existing absolute directories."""
    for name in names:
        if not isinstance(name, str) or not Path(name).is_absolute():
            continue
        path = Path(name)
        with suppress(OSError, ValueError):
            root = path.resolve(strict=True)
            if root.is_dir():
                yield name, path, root


def artifact_roots() -> list[str]:
    """Return the valid extra root spellings used for board link classification."""
    return sorted(
        {
            str(directory)
            for _, path, root in artifact_directories(configured_artifact_roots())
            for directory in (path, root)
        }
    )


def absolute_path(
    directory: str | None, state: Path, value: str
) -> tuple[Path, Path, Path]:
    """Authorize the request and target separately, returning the display identity."""
    requested = locator(value, True)
    roots = set()
    spellings = set()
    session = None
    for name, path, root in artifact_directories(
        [directory, *configured_artifact_roots()]
    ):
        roots.add(root)
        spellings.add(path)
        if name == directory:
            session = root

    protected = protected_roots(state)
    read_root(requested, spellings | roots, protected)
    target = requested.resolve()
    root = read_root(target, roots, protected)
    # A symlink target must also be representable as a reusable locator.
    locator(str(target), True)
    identity = target
    if session and target.is_relative_to(session):
        # Expanded access can admit e.g. code or a nested hidden worktree.
        with suppress(ArtifactError):
            identity = relative_path(session, protected, target.relative_to(session))
    return root, target.relative_to(root), identity


@contextmanager
def open_folder(root: int, parts: tuple[str, ...]):
    """Descend from the pinned root one directory at a time."""
    folder = os.dup(root)
    try:
        for part in parts:
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=folder)
            os.close(folder)
            folder = child
        yield folder
    finally:
        os.close(folder)


def pinned_bytes(
    root: Path,
    folder: int,
    path: Path,
    limit: int | None = None,
    *,
    kind: str = "Artifact",
) -> tuple[os.stat_result, bytes]:
    """Read a pinned regular file, keeping its bytes beneath the given root."""
    fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or descriptor_path(fd) != root / path
        ):
            raise ArtifactError(403, "Artifact path is inaccessible")
        if limit is not None and info.st_size > limit:
            raise ArtifactError(400, f"{kind} exceeds the size limit")
        # O_PATH checks the type without opening devices or FIFOs for reading.
        source = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(source, "rb") as file:
            data = file.read(limit + 1 if limit is not None else -1)
        if descriptor_path(fd) != root / path or os.fstat(fd).st_nlink != 1:
            raise ArtifactError(403, "Artifact path is inaccessible")
    finally:
        os.close(fd)
    return info, data


def read_file(root: Path, folder: int, path: Path) -> tuple[os.stat_result, bytes, str]:
    """Read an artifact within the preview size and encoding limits."""
    info, data = pinned_bytes(root, folder, path, MAX_BYTES)
    if len(data) > MAX_BYTES:
        raise ArtifactError(400, "Artifact exceeds the size limit")
    if BINARY_BYTES.search(data):
        raise ArtifactError(400, "Artifact is not UTF-8 text")
    try:
        return info, data, data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ArtifactError(400, "Artifact is not UTF-8 text") from error


def entry(path: Path, info: os.stat_result) -> dict:
    """Describe an artifact without including its contents."""
    return {
        "path": path.as_posix(),
        "mtime": format_ts(datetime.fromtimestamp(info.st_mtime, UTC)),
    }


def discover(directory: str | None, state: Path, *, specs_only: bool = False) -> dict:
    """List reviewable files in standard folders in newest order."""
    groups = {"specs": [], "docs": []}
    decision_log = None
    protected = protected_roots(state)
    root = session_root(directory, protected)
    with open_root(root) as fd:
        prefixes = ("specs",) if specs_only else ("", "specs", "docs", "diagrams")
        for prefix in prefixes:
            suffixes = MERMAID_SUFFIXES if prefix == "diagrams" else ARTIFACT_SUFFIXES
            if specs_only:
                suffixes = (".md",)
            try:
                with open_folder(fd, (prefix,) if prefix else ()) as folder:
                    for name in os.listdir(folder):
                        candidate = f"{prefix}/{name}" if prefix else name
                        if not name.endswith(suffixes):
                            continue
                        try:
                            path = relative_path(
                                root, protected, locator(candidate, False)
                            )
                            info, _, _ = read_file(root, folder, path)
                        except (ArtifactError, OSError):
                            continue
                        if candidate == "decision_log.md":
                            decision_log = entry(path, info)
                        else:
                            groups["specs" if prefix == "specs" else "docs"].append(
                                (-info.st_mtime_ns, candidate, entry(path, info))
                            )
            except OSError:
                if not prefix:
                    raise
    return {
        "specs": [item for _, _, item in sorted(groups["specs"])],
        "decision_log": decision_log,
        "docs": [item for _, _, item in sorted(groups["docs"])],
    }


def read(
    directory: str | None,
    state: Path,
    value: str,
    absolute: bool,
    *,
    include_legacy_path: bool = False,
) -> dict:
    """Open one admitted text file with its canonical identity and content hash."""
    with _path_errors():
        if absolute:
            root, path, identity = absolute_path(directory, state, value)
        else:
            protected = protected_roots(state)
            root = session_root(directory, protected)
            identity = path = relative_path(root, protected, locator(value, False))
    with open_root(root) as fd, open_folder(fd, path.parts[:-1]) as folder:
        info, data, content = read_file(root, folder, path)
    result = {
        **entry(identity, info),
        "hash": hashlib.sha256(data).hexdigest(),
        "content": content,
    }
    if (
        include_legacy_path
        and not identity.is_absolute()
        and identity.suffix in MERMAID_SUFFIXES
    ):
        legacy_path = str(root / path)
        # A relative read can work when its root is not a valid absolute locator.
        with suppress(ArtifactError):
            locator(legacy_path, True)
            result["legacy_path"] = legacy_path
    return result


def read_download(
    directory: str | None, state: Path, value: str
) -> tuple[bytes, str | None]:
    """Read an authorized file and return its safe inline type, if any."""
    with _path_errors():
        root, path, _ = absolute_path(directory, state, value)
    with open_root(root) as fd, open_folder(fd, path.parts[:-1]) as folder:
        _, data = pinned_bytes(root, folder, path, MAX_IMAGE_BYTES)
    if len(data) > MAX_IMAGE_BYTES:
        raise ArtifactError(400, "Artifact exceeds the size limit")
    media_type = INLINE_MEDIA_TYPES.get(path.suffix.lower())
    if media_type != INLINE_MEDIA_TYPES.get(Path(value).suffix.lower()):
        media_type = None
    return data, media_type


def read_image(
    directory: str | None, add_dirs: Sequence[str], state: Path, value: str
) -> tuple[bytes, str]:
    """Read an allowed image file from the session folder or its --add-dir folders."""
    if not isinstance(value, str) or not value:
        raise ArtifactError(400, "Invalid image path")
    absolute = value.startswith("/")
    protected = protected_roots(state)
    with _path_errors():
        if absolute:
            requested = locator(value, True)
            spelling_to_root: dict[Path, Path] = {}
            for _, path, resolved_root in artifact_directories([directory, *add_dirs]):
                if forbidden(resolved_root, protected) or forbidden(path, protected):
                    continue
                spelling_to_root[resolved_root] = resolved_root
                spelling_to_root.setdefault(path, resolved_root)
            matched = read_root(requested, set(spelling_to_root), protected)
            root = spelling_to_root[matched]
            rel = requested.relative_to(matched)
        else:
            normalized = value
            while normalized.startswith("./"):
                normalized = normalized[2:]
            if not normalized:
                raise ArtifactError(400, "Invalid image path")
            rel = locator(normalized, False)
            root = session_root(directory, protected)
        _authorize_relative(root, protected, rel)
    media_type = IMAGE_MEDIA_TYPES.get(rel.suffix.lower())
    if media_type is None:
        raise ArtifactError(400, "Image path must name a PNG, JPEG, GIF or WebP file")

    with open_root(root) as fd, open_folder(fd, rel.parts[:-1]) as folder:
        _, data = pinned_bytes(root, folder, rel, MAX_IMAGE_BYTES, kind="Image")
    if len(data) > MAX_IMAGE_BYTES:
        raise ArtifactError(400, "Image exceeds the size limit")
    return data, media_type
