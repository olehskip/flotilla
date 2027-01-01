"""Normalize shell commands and resolve operands for host and delegate policies."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from flotilla.infra import shell


@dataclass
class Command:
    """Keep original operands for policy checks alongside the unwrapped invocation."""

    raw: list[str]
    tokens: list[str]
    words: list[str]
    wrappers: set[str]
    writes: list[tuple[str, str]]
    program: str
    script: str | None

    @property
    def args(self):
        """Return operands after the program name."""
        return self.words[1:]


def invocation(tokens, mode):
    """Apply the mode's redirect, assignment and wrapper rules in shell order."""
    raw = tokens
    if mode == "read":
        writes = [(t, t) for t in tokens if t.startswith(shell.WRITE_REDIRECTS)]
    else:
        tokens, writes = shell.redirects(tokens, mode)
    words, wrappers = shell.unwrap(tokens, mode)
    program = os.path.basename(words[0]) if words else ""
    script = shell.nested_script(program, words[1:], mode)
    return Command(raw, tokens, words, wrappers, writes, program, script)


def pipeline(text: str, mode: shell.Mode):
    """Retain scope markers and raw substitution operands for the guardrail walker."""
    return [
        invocation(item, mode) if isinstance(item, list) else item
        for item in shell.segments(text, mode)
    ]


def resolve_path(path, base=None, home_dir=None, follow=True):
    """Resolve links before traversal, optionally preserving a removed leaf."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    if path == "~" or path.startswith("~/"):
        path = (home_dir or os.path.expanduser("~")) + path[1:]
    elif base:
        path = os.path.join(base, path)
    try:
        parent, leaf = os.path.split(path)
        if not follow and leaf not in ("", ".", ".."):
            return os.path.join(os.path.realpath(parent or "."), leaf)
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def token_path(raw: str, current_dir: Path) -> Path | None:
    """Expand delegate home references and ignore options."""
    if not raw or raw.startswith("-"):
        return None
    home = str(Path.home())
    try:
        path = Path(raw.replace("$HOME", home).replace("${HOME}", home)).expanduser()
    except RuntimeError:
        return None
    if resolved := resolve_path(str(path), current_dir):
        return Path(resolved)


def git_options(args, values, *, attached):
    """Split Git globals from the subcommand, retaining option order and missing values."""
    flags = []
    rest = iter(args)
    for word in rest:
        if not word.startswith("-"):
            return flags, [word, *rest]
        head, eq, value = word.partition("=")
        if word in values:
            flags.append((word, next(rest, None)))
        elif attached and word.startswith("-C"):
            flags.append(("-C", word[2:]))
        elif eq and head.startswith("--") and head in values:
            flags.append((head, value))
        else:
            flags.append((word, None))
    return flags, []
