"""Resolve the optional codebase-memory-mcp server and its launch settings."""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flotilla.drivers.base import SessionConfig

logger = logging.getLogger(__name__)
BINARY_NAME: str = "codebase-memory-mcp"
SERVER_NAME: str = BINARY_NAME
ENV_VAR: str = "FLOTILLA_CODEBASE_MEMORY"
BIN_ENV_VAR: str = "FLOTILLA_CODEBASE_MEMORY_BIN"
MCP_ENV: dict[str, str] = {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""}
PROMPT_FILE: Path = (
    Path(__file__).resolve().parents[2] / "prompts" / "codebase-memory.md"
)


def effective_enabled(board: dict, session: dict) -> bool:
    """Apply the session override before the board default."""
    override = session.get("codebase_memory")
    return bool(
        board.get("settings", {}).get("codebase_memory", True)
        if override is None
        else override
    )


def binary_path(path: str | None = None) -> str | None:
    """Resolve the configured executable, treating an empty override as disabled."""
    command = os.environ.get(BIN_ENV_VAR, BINARY_NAME).strip()
    return shutil.which(command, path=path) if command else None


def is_active(board: dict, session: dict, *, path: str | None = None) -> bool:
    """Check both settings and installation."""
    return effective_enabled(board, session) and binary_path(path) is not None


def resolve_command(config: SessionConfig, *, path: str | None = None) -> str | None:
    """Resolve the executable for a runner launch."""
    if not config.codebase_memory or config.handoff:
        return None
    command = binary_path(path)
    if command is None:
        logger.warning(
            "%s is enabled but %s is not on PATH; skipping", SERVER_NAME, BINARY_NAME
        )
    return command


def project_slug(path: str | Path) -> str:
    """Return the deterministic codebase-memory-mcp slug."""
    return str(Path(path).resolve()).lstrip("/").replace("/", "-")


def worktree_main_repo(cwd: str | Path) -> Path | None:
    """Follow a linked worktree's .git and commondir pointers to its main repository."""
    try:
        root = Path(cwd).resolve()
        dot_git = root / ".git"
        if not dot_git.is_file():
            return None
        lines = dot_git.read_text(encoding="utf-8").splitlines()
        if not lines or not lines[0].strip().startswith("gitdir:"):
            return None
        target = lines[0].strip().removeprefix("gitdir:").strip()
        if not target:
            return None
        gitdir = (root / target).resolve()
        pointer = gitdir / "commondir"
        if not pointer.is_file() or not (
            common := pointer.read_text(encoding="utf-8").strip()
        ):
            return None
        directory = (gitdir / common).resolve()
    except (OSError, UnicodeDecodeError):
        return None
    return directory.parent if directory.is_dir() and directory.parent != root else None


def prompt_appendix(cwd: str | Path | None = None) -> str:
    """Append distinct workspace and main repository slugs to the instructions."""
    base = PROMPT_FILE.read_text(encoding="utf-8")
    if cwd is None or not (slug := project_slug(cwd)):
        return base
    line = f'* Current workspace: `project="{slug}"`'
    main = worktree_main_repo(cwd)
    if main is not None and (main_slug := project_slug(main)) and main_slug != slug:
        line += f' (main repo: "{main_slug}")'
    return f"{base.rstrip()}\n{line}.\n"


def delegate_prompt(
    prompt: str | None, command: str | None, *, cwd: str | Path | None = None
) -> str | None:
    """Add navigation instructions only when attaching the server."""
    if not command:
        return prompt
    appendix = prompt_appendix(cwd)
    return f"{prompt}\n\n{appendix}" if prompt else appendix


def claude_mcp_config(command: str) -> dict[str, object]:
    """Build the Claude SDK stdio configuration."""
    return {"command": command, "args": [], "env": dict(MCP_ENV)}


def acp_mcp_config(command: str) -> dict[str, object]:
    """Build the ACP mcpServers entry."""
    return {
        "name": SERVER_NAME,
        "command": command,
        "args": [],
        "env": [{"name": key, "value": value} for key, value in MCP_ENV.items()],
    }


def codex_mcp_args(command: str, *, env: Mapping[str, str] | None = None) -> list[str]:
    """Build Codex app-server overrides in launch order."""
    settings = [
        f"command={json.dumps(command, ensure_ascii=False)}",
        "args=[]",
        'default_tools_approval_mode="approve"',
        'env.FLOTILLA_ID=""',
        'env.FLOTILLA_NAME=""',
    ]
    if "CBM_CACHE_DIR" in (os.environ if env is None else env):
        settings.append('env_vars=["CBM_CACHE_DIR"]')
    return [
        arg
        for setting in settings
        for arg in ("-c", f"mcp_servers.{SERVER_NAME}.{setting}")
    ]


def is_machinery_argv(argv: list[str]) -> bool:
    """Recognize the MCP server and its internal daemon."""
    return (
        bool(argv)
        and os.path.basename(argv[0]) == BINARY_NAME
        and (len(argv) == 1 or "--cbm-daemon-internal" in argv[1:])
    )
