"""Share lexical path checks and Linux descriptor operations."""

import os
from collections.abc import Iterable
from pathlib import Path

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def descriptor_path(fd: int) -> Path:
    """Return the current location of an already opened descriptor."""
    return Path("/proc/self/fd", str(fd)).readlink()


def within_any(path: Path, roots: Iterable[Path]) -> bool:
    """Check lexical containment, including equality, without resolving links."""
    return any(map(path.is_relative_to, roots))


def deepest_root(path: Path, roots: Iterable[Path]) -> Path | None:
    """Select the most specific containing root without resolving links."""
    return max(
        filter(path.is_relative_to, roots),
        key=lambda root: len(root.parts),
        default=None,
    )


def hidden_below(path: Path, root: Path) -> bool:
    """Check for hidden components below an already matched root."""
    return any(part.startswith(".") for part in path.relative_to(root).parts)
