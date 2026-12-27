"""External tools & dependencies probing, caching, and doctor report formatting."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flotilla.infra.subproc import capture_command, first_line
from flotilla.safety.auth import auth_mode_from_env

TOOLS_CACHE_SECONDS: float = 60.0
TOOL_PROBE_TIMEOUT_SECONDS: float = 3.0

REPO: Path = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    category: str
    env_var: str | None
    install_hint: str


TOOL_SPECS: tuple[_ToolSpec, ...] = (
    _ToolSpec("git", "required", None, "sudo apt install git"),
    _ToolSpec("claude", "driver", None, "npm install -g @anthropic-ai/claude-code"),
    _ToolSpec("codex", "driver", None, "npm install -g @openai/codex"),
    _ToolSpec(
        "agy", "driver", None, "Install Antigravity CLI (agy) and add it to PATH"
    ),
    _ToolSpec(
        "opencode", "driver", None, "curl -fsSL https://opencode.ai/install | bash"
    ),
    _ToolSpec(
        "codebase-memory-mcp",
        "optional",
        "FLOTILLA_CODEBASE_MEMORY_BIN",
        "Install codebase-memory-mcp on PATH or set FLOTILLA_CODEBASE_MEMORY_BIN",
    ),
    _ToolSpec(
        "rtk",
        "optional",
        "FLOTILLA_RTK_BIN",
        "Install rtk on PATH or set FLOTILLA_RTK_BIN",
    ),
    _ToolSpec("docker", "optional", "FLOTILLA_DOCKER", "sudo apt install docker.io"),
)

_cache_ts: float = 0.0
_cache_key: tuple[str | None, ...] | None = None
_cache_tools: list[dict] | None = None


def _shim_dirs() -> set[str]:
    """Return normalized and resolved paths for Flotilla's own bin and bin/rtk directories."""
    targets = (REPO / "bin", REPO / "bin" / "rtk")
    dirs: set[str] = set()
    for target in targets:
        dirs.add(os.path.normpath(str(target)))
        try:
            dirs.add(str(target.resolve()))
        except OSError:
            pass
    return dirs


def _strip_shim_dirs(raw_path: str) -> str:
    """Remove Flotilla's shim directories from a PATH string."""
    if not raw_path:
        return ""
    excluded = _shim_dirs()
    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        if os.path.abspath(entry) in excluded:
            continue
        try:
            if str(Path(entry).resolve()) in excluded:
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


def _is_flotilla_shim(executable: str) -> bool:
    """Return whether executable begins with a Flotilla docker or rtk shim marker."""
    try:
        with open(executable, "rb") as file:
            head = file.read(2048).decode("utf-8", errors="ignore")
    except OSError:
        return False
    return any(
        line.strip() in ("# flotilla-docker-shim", "# flotilla-rtk-shim")
        for line in head.splitlines()[:12]
    )


def _resolve_tool(
    spec: _ToolSpec, clean_path: str, source_env: Mapping[str, str]
) -> str | None:
    """Resolve the executable path for spec, honoring override env vars and skipping Flotilla shims."""
    if spec.env_var is not None and spec.env_var in source_env:
        override = source_env[spec.env_var].strip()
        if not override:
            return None
        found = shutil.which(override, path=clean_path)
        return os.path.abspath(found) if found else None

    search_dirs = [part for part in clean_path.split(os.pathsep) if part]
    while search_dirs:
        candidate = shutil.which(spec.name, path=os.pathsep.join(search_dirs))
        if candidate is None:
            return None
        if not _is_flotilla_shim(candidate):
            return os.path.abspath(candidate)
        parent = os.path.normpath(os.path.dirname(os.path.abspath(candidate)))
        next_dirs = [
            d for d in search_dirs if os.path.normpath(os.path.abspath(d)) != parent
        ]
        if len(next_dirs) == len(search_dirs):
            return None
        search_dirs = next_dirs
    return None


def _extract_version(returncode: int, stdout: bytes, stderr: bytes) -> str | None:
    """Extract the first non-empty stripped version line (max 120 chars) when exit code is 0."""
    if returncode == 0:
        for stream in (stdout, stderr):
            if line := first_line(stream.decode(errors="replace"), ""):
                return line[:120]
    return None


def _probe_inputs(path, env):
    """Resolve each tool against the same shim-free search path."""
    source = os.environ if env is None else env
    clean = _strip_shim_dirs(source.get("PATH", "") if path is None else path)

    def resolve(spec):
        return _resolve_tool(spec, clean, source)

    return dict(source, PATH=clean), resolve


def _probe_version_sync(
    executable: str, probe_env: Mapping[str, str], timeout: float
) -> str | None:
    """Run '<executable> --version' synchronously and return the parsed version or None."""
    try:
        completed = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=dict(probe_env),
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _extract_version(completed.returncode, completed.stdout, completed.stderr)


def _tool_entry(spec: _ToolSpec, resolved: str | None, version: str | None) -> dict:
    """Build the canonical status dict for one external tool."""
    return {
        "name": spec.name,
        "category": spec.category,
        "available": resolved is not None,
        "path": resolved,
        "version": version if resolved is not None else None,
        "install_hint": spec.install_hint,
    }


def probe_tools(
    *,
    path: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = TOOL_PROBE_TIMEOUT_SECONDS,
) -> list[dict]:
    """Probe all 8 required, driver, and optional tools synchronously and return their status dicts."""
    sub_env, resolve = _probe_inputs(path, env)
    results = []
    for spec in TOOL_SPECS:
        exe = resolve(spec)
        version = (
            _probe_version_sync(exe, sub_env, timeout) if exe is not None else None
        )
        results.append(_tool_entry(spec, exe, version))
    return results


async def probe_tools_async(
    *,
    path: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = TOOL_PROBE_TIMEOUT_SECONDS,
) -> list[dict]:
    """Probe all 8 tools concurrently without blocking the event loop."""
    sub_env, resolve = _probe_inputs(path, env)

    async def probe_one(spec):
        exe = resolve(spec)
        version = None
        if exe is not None:
            result = await capture_command(
                exe, "--version", stderr=subprocess.PIPE, env=sub_env, timeout=timeout
            )
            version = _extract_version(*result)
        return _tool_entry(spec, exe, version)

    return list(await asyncio.gather(*(probe_one(spec) for spec in TOOL_SPECS)))


def _env_cache_key() -> tuple[str | None, ...]:
    """Return the cache key for current PATH and tool override environment variables."""
    return (
        os.environ.get("PATH", ""),
        *(os.environ.get(spec.env_var) for spec in TOOL_SPECS if spec.env_var),
    )


async def cached_tools_async(*, refresh: bool = False) -> list[dict]:
    """Return cached tool statuses (60 s TTL, keyed on PATH and tool override env vars), refreshing when requested."""
    global _cache_ts, _cache_key, _cache_tools
    key = _env_cache_key()
    now = time.monotonic()
    if (
        refresh
        or _cache_tools is None
        or _cache_key != key
        or not now - _cache_ts < TOOLS_CACHE_SECONDS
    ):
        tools = await probe_tools_async()
        _cache_ts, _cache_key = time.monotonic(), key
        _cache_tools = [dict(tool) for tool in tools]
    return [dict(tool) for tool in _cache_tools]


def format_doctor_report(tools: Sequence[dict]) -> str:
    """Format a human-readable CLI report for flotilla doctor."""
    name_width = max((len(str(tool["name"])) for tool in tools), default=4)
    category_width = max((len(str(tool["category"])) for tool in tools), default=8)
    lines: list[str] = []
    for tool in tools:
        status = "OK" if tool["available"] else "MISSING"
        version = tool["version"] or "-"
        detail = tool["path"] if tool["available"] else tool["install_hint"]
        lines.append(
            f"{status:<7}  {tool['name']:<{name_width}}  [{tool['category']:<{category_width}}]  {version}  {detail}"
        )
    return "\n".join(lines)


def doctor_ok(tools: Sequence[dict]) -> bool:
    """Return True iff every required tool (git) is available."""
    by_name = {tool["name"]: tool for tool in tools}
    required = [tool for tool in tools if tool.get("category") == "required"]
    return all(bool(tool.get("available")) for tool in required) and bool(
        by_name.get("git", {}).get("available")
    )


STARTUP_WARNING_IDS: tuple[str, ...] = (
    "missing_git",
    "no_driver_cli",
    "missing_codebase_memory",
    "missing_rtk",
    "harness_unreadable",
    "missing_passwd",
)

_TOOL_HINTS: dict[str, str] = {spec.name: spec.install_hint for spec in TOOL_SPECS}
_DRIVER_TOOL_NAMES: frozenset[str] = frozenset(
    spec.name for spec in TOOL_SPECS if spec.category == "driver"
)


def _tool_install_hint(tool: Mapping[str, Any] | None, name: str) -> str:
    """Return a non-empty install hint for name, preferring the tool dict's hint."""
    raw = tool.get("install_hint") if tool is not None else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else _TOOL_HINTS[name]


def _check_harness_readable(harness: Path) -> str | None:
    """Return a detail string if harness is missing, not a regular file, or unreadable."""
    path = Path(harness)
    try:
        if not path.exists():
            return f"Configured FLOTILLA_HARNESS path does not exist: {path}."
        if not path.is_file():
            return f"Configured FLOTILLA_HARNESS path is not a regular file: {path}."
        with path.open("rb") as fh:
            fh.read(1)
    except OSError as error:
        return f"Configured FLOTILLA_HARNESS file could not be read ({path}): {error}."
    return None


def _resolve_auth_mode(auth_mode: str | None, env: Mapping[str, str] | None) -> str:
    """Resolve effective auth mode from explicit auth_mode or FLOTILLA_AUTH_* env without raising."""
    if auth_mode is not None and (normalized := auth_mode.strip().lower()):
        return normalized
    mode, _ = auth_mode_from_env(os.environ if env is None else env, validate=False)
    return mode if mode in ("local", "basic", "oidc", "proxy") else "local"


def evaluate_startup_warnings(
    tools: Sequence[Mapping[str, Any]],
    *,
    settings: Mapping[str, Any],
    config: Any,
    auth_mode: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return actionable startup doctor warnings ordered errors-first, then warnings."""
    by_name = {tool["name"]: tool for tool in tools if "name" in tool}
    warnings: list[dict[str, Any]] = []

    def warn(identifier, severity, title, detail, fix_hint, tool=None):
        warnings.append(
            {
                "id": identifier,
                "severity": severity,
                "title": title,
                "detail": detail,
                "fix_hint": fix_hint,
                "tool": tool,
            }
        )

    if not by_name.get("git", {}).get("available"):
        warn(
            "missing_git",
            "error",
            "Git is not installed or not on PATH",
            "Required external tool git was not found on PATH.",
            _tool_install_hint(by_name.get("git"), "git"),
            "git",
        )

    has_driver = any(
        bool(tool.get("available"))
        and (
            tool.get("category") == "driver"
            or ("category" not in tool and tool.get("name") in _DRIVER_TOOL_NAMES)
        )
        for tool in tools
    )
    if not has_driver:
        warn(
            "no_driver_cli",
            "error",
            "No agent driver CLI is installed",
            "None of the supported driver CLIs (claude, codex, agy, opencode) were found on PATH.",
            "Install at least one agent CLI (claude, codex, agy, or opencode) and add it to PATH.",
        )

    for setting, name, identifier, label in (
        (
            "codebase_memory",
            "codebase-memory-mcp",
            "missing_codebase_memory",
            "Codebase memory MCP",
        ),
        ("rtk_filter", "rtk", "missing_rtk", "RTK command filter"),
    ):
        if settings.get(setting) and not by_name.get(name, {}).get("available"):
            warn(
                identifier,
                "warning",
                f"{label} is enabled but unavailable",
                f"Board setting {setting} is on, but {name} was not found.",
                f"{_tool_install_hint(by_name.get(name), name)}, or turn off {label} in Settings.",
                name,
            )

    if (
        config.harness is not None
        and (detail := _check_harness_readable(config.harness)) is not None
    ):
        warn(
            "harness_unreadable",
            "warning",
            "Harness file is unreadable",
            detail,
            "Ensure FLOTILLA_HARNESS points to a readable file, or unset FLOTILLA_HARNESS.",
        )

    mode = _resolve_auth_mode(auth_mode, env)
    if mode in ("local", "basic"):
        passwd = Path(config.state) / "passwd"
        try:
            configured = passwd.is_file()
        except OSError:
            configured = False
        if not configured:
            warn(
                "missing_passwd",
                "warning",
                "Board password is not configured",
                f"Auth mode is {mode}, but {passwd} does not exist.",
                "Set a password with flotilla passwd before signing in.",
            )
    return warnings
