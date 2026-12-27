"""Manage the ACP transport, server requests and process lifetime."""

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from contextlib import nullcontext, suppress
from pathlib import Path

from flotilla.drivers import antigravity as settings
from flotilla.drivers import base as _base
from flotilla.drivers.base import DriverError
from flotilla.lifecycle import codebase_memory
from flotilla.lifecycle.doing import context

from .common import STDIO_LIMIT, _as_mapping, _first_string
from .hooks import _install_midturn_hook_plugin

AcpResponseError = _base.AcpResponseError

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "error"})
ERROR_STATUSES = frozenset({"failed", "error"})

WARNING_LINE = re.compile(r"^[^\S\n]*(⚠.*)", re.MULTILINE)


def extract_warning_error(text: str | None) -> str | None:
    """Return the trimmed error message if text ends with a ⚠ warning line, else None."""
    line = (
        _first_string(reversed(text.splitlines()), "") if isinstance(text, str) else ""
    )
    return line.removeprefix("⚠").strip() or None if line.startswith("⚠") else None


def _turn_error(
    result: object,
    last_text: str | None,
    interrupted: bool = False,
    *,
    streamed: bool = True,
) -> tuple[str | None, bool]:
    """Return the error and whether ACP supplied it directly.

    Streamed warnings outrank stop reasons. Transcript-only warnings come last.
    """
    response = _as_mapping(result)
    error = response.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    if error_text := _base.stripped(message):
        return (None, False) if interrupted else (error_text, True)
    reason = _base.stripped(response.get("stopReason"))
    if interrupted and reason == "cancelled":
        return None, False
    warning = extract_warning_error(last_text)
    if reason and reason != "end_turn" and not (streamed and warning):
        return f"turn stopped: {reason}", False
    return warning, False


def acp_tool_result(update: dict) -> str:
    """Extract a readable string result from an ACP tool_call_update payload."""
    raw = update.get("rawOutput")
    if isinstance(raw, str) and raw:
        return raw
    if raw is not None and not isinstance(raw, str):
        return _content_text(_as_mapping(raw).get("content")) or json.dumps(
            raw, ensure_ascii=False
        )
    content = update.get("content")
    if isinstance(content, str):
        return content
    if text := _content_text(content):
        return text
    fallback = update.get("result", update.get("output"))
    if isinstance(fallback, str):
        return fallback
    return json.dumps(fallback, ensure_ascii=False) if fallback is not None else ""


def _content_text(items: list) -> str:
    parts = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        if item.get("type") == "diff":
            parts.append(f"diff {item.get('path', '')}".strip())
        block = item.get("content") if item.get("type") == "content" else item
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            parts.append(block["text"])
    return "\n".join(parts)


def _prompt_blocks(
    text: str, images: list[tuple[str, bytes]]
) -> tuple[list[dict], list[dict]]:
    return _base.prompt_blocks(
        text if text.strip() else "",
        images,
        lambda mime, data: {"type": "image", "data": data, "mimeType": mime},
    )


_OnDelivery = Callable[[Callable[[], None]], None]


def _commit_now(commit: Callable[[], None]) -> None:
    commit()


class _AcpTransport(_base.AcpTransport):
    """ACP stdio, hook delivery and subprocess lifetime shared with OpenCode."""

    rpc_name = "antigravity session"
    exit_error = "agy exited unexpectedly"
    exit_detail = "antigravity ended"

    acp_settings = settings
    stdio_limit = STDIO_LIMIT

    def __init__(self):
        super().__init__()
        self._hook_delivery = asyncio.Lock()
        self._hook_server: asyncio.AbstractServer | None = None
        self._hook_sock_path: Path | None = None

    def _handle_pre_invocation(
        self, payload: dict, on_delivery: _OnDelivery = _commit_now
    ) -> dict:
        """Handle one PreInvocation hook payload; defaults to fail-open empty dict."""
        return {}

    def _handle_stop(
        self, payload: dict, on_delivery: _OnDelivery = _commit_now
    ) -> dict:
        """Let a delegate finish normally."""
        return {}

    async def _handle_pre_tool_use(
        self, payload: dict, *, writer: asyncio.StreamWriter | None = None
    ) -> dict:
        """Handle one PreToolUse hook payload; defaults to allow (used by AcpDelegateClient)."""
        return {"decision": "allow"}

    async def _handle_hook_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
                payload = _as_mapping(json.loads(raw.decode("utf-8", errors="replace")))
            except (TimeoutError, ValueError):
                payload = {}
            tool = payload.get("_hook") == "PreToolUse"
            async with nullcontext() if tool else self._hook_delivery:
                commits: list[Callable[[], None]] = []
                try:
                    if tool:
                        response = await self._handle_pre_tool_use(
                            _as_mapping(payload.get("payload")), writer=writer
                        )
                    elif payload.get("_hook") == "Stop":
                        response = self._handle_stop(payload["payload"], commits.append)
                    else:
                        response = self._handle_pre_invocation(payload, commits.append)
                except Exception:  # noqa: BLE001 - malformed hooks must still receive a reply
                    commits.clear()
                    response = {}
                writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode())
                async with asyncio.timeout(2.0):
                    await writer.drain()
                for commit in commits:
                    commit()
        except TimeoutError:
            writer.transport.abort()
        except OSError:
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _start_hook_server(self) -> str:
        _install_midturn_hook_plugin()
        await self._stop_hook_server()
        tmp_base = tempfile.gettempdir()
        if len(tmp_base) > 75 and Path("/tmp").is_dir():
            tmp_base = "/tmp"
        sock_dir = Path(tempfile.mkdtemp(prefix="fl-agy-", dir=tmp_base))
        sock_path = sock_dir / "hook.sock"
        try:
            os.chmod(sock_dir, 0o700)
            server = await asyncio.start_unix_server(
                self._handle_hook_client, path=str(sock_path), limit=STDIO_LIMIT
            )
            os.chmod(sock_path, 0o600)
        except BaseException:
            self._remove_socket(sock_path)
            raise
        self._hook_server, self._hook_sock_path = server, sock_path
        return str(sock_path)

    async def _stop_hook_server(self) -> None:
        server, self._hook_server = self._hook_server, None
        sock_path, self._hook_sock_path = self._hook_sock_path, None
        if server is not None:
            server.close()
            with suppress(TimeoutError, OSError, asyncio.CancelledError):
                await asyncio.wait_for(server.wait_closed(), timeout=0.5)
        if sock_path is not None:
            self._remove_socket(sock_path)

    @staticmethod
    def _remove_socket(path):
        with suppress(OSError):
            path.unlink(missing_ok=True)
        with suppress(OSError):
            shutil.rmtree(path.parent, ignore_errors=True)


def _tool_outcome(update):
    """Treat cancellation as terminal without marking it as a tool error."""
    return acp_tool_result(update), update.get("status") in ERROR_STATUSES


class _AcpSession(_AcpTransport):
    """Negotiate Antigravity sessions and route ACP updates for interactive and delegate turns."""

    _loading = False

    @staticmethod
    def _session_appendix(config, fork_append_pending, saved_append_sha256):
        """Apply changed instructions on resume, including the cloned session contract."""
        text, digest = config.read_appendix()
        if not config.resume:
            return text, digest
        if (
            config.handoff
            or text is None
            or (not fork_append_pending and digest == saved_append_sha256)
        ):
            return None, saved_append_sha256
        prefix = (
            "Use the following Flotilla contract as the current session's instructions. "
            "Earlier session names, roles and speaking permissions in this conversation are historical."
            if fork_append_pending
            else _base.UPDATED_INSTRUCTIONS
        )
        return f"{prefix}\n\n{text}", digest

    async def _open_session(
        self, config, fallback, fork_append_pending=False, saved_append_sha256=None
    ):
        """Start the hook and agent, then negotiate a fresh or saved conversation."""
        delegate = not self.policy.interactive
        hook_sock = await self._start_hook_server()
        env = dict(os.environ)
        mcp_env = []
        if delegate:
            _base.delegate_environment(env, config.session_id, self.worktree_env)
            mcp_env.append({"name": "FLOTILLA_DELEGATE", "value": config.session_id})
        elif (
            not config.handoff
            and (policy := config.native_auto_compact) is not None
            and policy["mode"] == "custom"
        ):
            env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = f"{policy['value']}%"
        env["FLOTILLA_AGY_MIDTURN_SOCK"] = hook_sock
        cli = shutil.which("agy")
        if cli is None:
            raise DriverError("agy is not on PATH")
        cmd = [cli, "acp", "--stdio"]
        if not delegate or self.policy.access == "full":
            cmd.append("--dangerously-skip-permissions")
        for directory in config.add_dirs:
            cmd.extend(("--add-dir", directory))
        await self._spawn_stdio(cmd, config.cwd, env)
        if delegate and (self._cancelled_by_stop or self._timed_out):
            raise DriverError("antigravity delegate run cancelled during start")
        await self._rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        args = ["-P", "-m", "flotilla", "mcp-tools", "--role", config.role]
        servers = [
            {
                "name": "flotilla",
                "command": sys.executable,
                "args": args,
                "env": mcp_env,
            }
        ]
        if delegate:
            command = codebase_memory.binary_path() if config.codebase_memory else None
        else:
            command = codebase_memory.resolve_command(config)
        if command:
            servers.append(codebase_memory.acp_mcp_config(command))
        if delegate:
            appendix = (
                None
                if config.resume
                else codebase_memory.delegate_prompt(
                    self.system_prompt, command, cwd=config.cwd
                )
            )
        else:
            appendix, saved_append_sha256 = self._session_appendix(
                config, fork_append_pending, saved_append_sha256
            )
        method = "session/new"
        params = {"cwd": config.cwd, "mcpServers": servers}
        if config.resume:
            method = "session/load" if delegate else "session/resume"
            params["sessionId"] = fallback
        if appendix is not None and (not delegate or appendix):
            params["_meta"] = {"antigravity": {"systemPrompt": {"append": appendix}}}
        # A load replays historical updates that must not enter the delegate's live turn.
        self._loading = method == "session/load"
        try:
            result = await self._rpc(method, params)
        finally:
            self._loading = False
        sid = _as_mapping(result).get("sessionId")
        if not isinstance(sid, str):
            if method == "session/new":
                raise DriverError("ACP session/new returned no sessionId")
            sid = fallback
        self.launch = {
            "channel": "_meta.antigravity.systemPrompt.append"
            if "_meta" in params
            else "none",
            "mcp": [server["name"] for server in servers],
        }
        if delegate:
            self.launch["appendix"] = appendix
        return sid, result, saved_append_sha256

    async def _select_model(self, sid, result, target, *, force=False):
        models = _as_mapping(_as_mapping(result).get("models"))
        current = models.get("currentModelId")
        current = current if isinstance(current, str) else None
        changed = bool(target and (force or target != current))
        if changed:
            await self._rpc("session/set_model", {"sessionId": sid, "modelId": target})
        return target or current, changed, models, current

    def _accept_update(self, params):
        """Suppress historical notifications replayed by session/load."""
        return not self._loading

    def _update_kind(self, update):
        """Track activity and context, including legacy update names."""
        kind = update.get("sessionUpdate") or update.get("type")
        if self.policy.interactive:
            self._note_update(kind)
        if kind == "usage_update":
            used, size = update.get("used"), update.get("size")
            if isinstance(used, int):
                self._set_context(
                    context(used, size if isinstance(size, int) and size > 0 else None)
                )
        return kind


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    await _base.terminate_process(proc, settings.STOP_TIMEOUT)


def _edited_paths_from_update(update: dict, cwd: str) -> dict[str, None]:
    """Collect edited paths in encounter order for the delegate outcome."""
    paths = []
    if (
        update.get("name") in ("write_file", "edit_file")
        or update.get("kind") == "edit"
    ):
        args = update.get("rawInput") or update.get("args")
        if isinstance(args, dict):
            for key in (
                "TargetFile",
                "target_file",
                "AbsolutePath",
                "Path",
                "path",
                "file_path",
            ):
                if isinstance(path := args.get(key), str) and path:
                    paths.append(path)
                    break
        paths.extend(
            loc.get("path")
            for loc in update.get("locations") or ()
            if isinstance(loc, dict)
        )
    content = update.get("content")
    if isinstance(content, list):
        paths.extend(
            item.get("path")
            for item in content
            if isinstance(item, dict) and item.get("type") == "diff"
        )
    normalized = {}
    for path in paths:
        if isinstance(path, str):
            rel = os.path.relpath(os.path.join(cwd, path), cwd)
            normalized[path if rel.startswith("..") else rel] = None
    return normalized
