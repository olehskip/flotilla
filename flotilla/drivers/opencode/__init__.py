"""OpenCode ACP sessions."""

import asyncio
import json
import os
import re
import shutil
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from flotilla.coordination.alerts import normalize_permission_options
from flotilla.drivers import base as shared
from flotilla.drivers.antigravity import _AcpTransport
from flotilla.drivers.antigravity.acp import _prompt_blocks
from flotilla.drivers.base import (
    AcpResponseError,
    DriverError,
    NoQuestion,
    NormalizedDriver,
    SessionConfig,
)
from flotilla.lifecycle import codebase_memory
from flotilla.safety.guardrails import request_guardrail_check
from flotilla.usage.usage import TOKEN_FIELDS

from .delegates import _Delegates
from .models import _Models
from .snapshots import _Snapshots

IDENTITY = (
    "You are a neutral coding agent inside Flotilla. Do not brand yourself "
    "as OpenCode unless explicitly asked about the underlying CLI."
)


@dataclass
class _ToolCall:
    """Keep tool metadata and output until its arguments can be published."""

    title: str
    pending_execute: bool = False
    input: object = None
    output: str = ""
    published: bool = False


class OpenCodeDriver(_Delegates, _Snapshots, _Models, _AcpTransport, NormalizedDriver):
    """Run an OpenCode coding session over ACP."""

    name = "opencode"
    DISPLAY_NAME = "OpenCode"
    PROCESS_NAMES = ("opencode",)
    DELEGATE_SUPPORTED = True
    CAPABILITIES: ClassVar[dict[str, bool]] = {
        "streaming": True,
        "questions": True,
        "interrupt": True,
        "peer_input": True,
        "images": True,
        "thinking": True,
        "delegates": True,
        "set_model": True,
        "snapshots": True,
        "compact_clear": True,
        "fork": True,
    }

    @classmethod
    def resume_metadata(cls, session_id: str, model: str | None) -> dict:
        return {"acp_session_id": session_id, "model": model}

    @classmethod
    def delegate_acp_id(cls, native_id: str | None) -> str | None:
        """Expose the native delegate conversation to follow-up requests."""
        return native_id

    def __init__(self, emit: Callable[[dict], None], **options):
        _AcpTransport.__init__(self)
        NormalizedDriver.__init__(self, emit, **options)
        self._block = "text"
        self._usage_tokens = dict.fromkeys(TOKEN_FIELDS, 0)
        self._usage_cost = 0.0
        self._context = None
        self._catalog_task = None
        self._catalog = {}
        self._metadata = {}
        self._metadata_path = None
        self._inputs: deque[tuple[str, list]] = deque()
        self._turn_task: asyncio.Task | None = None
        self._active = self._interrupted = False
        self._permission_checks: dict[object, object] = {}
        self._bash_calls: dict[str, tuple[str, str | None] | None] = {}
        self._text: list[str] = []
        self._block_index = 0
        self._tools: dict[str, _ToolCall] = {}
        self._closed_tools: set[str] = set()

    async def start(self, config: SessionConfig) -> None:
        self.config = config
        self._stopping = False
        cli = shutil.which("opencode")
        if cli is None:
            raise DriverError("OpenCode executable is not on PATH")
        cwd = str(Path(config.cwd).resolve())
        stage = "read the saved OpenCode session ID"
        try:
            env = dict(os.environ)
            board_env = {}
            saved = {}
            if self.policy.interactive:
                directory = config.serve_socket.parent / self.name
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._transcript = directory / f"{config.session_id}.jsonl"
                self._metadata_path = self._transcript.with_suffix(".json")
                if config.resume:
                    saved = json.loads(self._metadata_path.read_text())
                appendix, digest = config.read_appendix()
                command = codebase_memory.resolve_command(config)
            else:
                self._transcript = self.transcript_path
                shared.delegate_environment(env, config.session_id, self.worktree_env)
                board_env["FLOTILLA_DELEGATE"] = config.session_id
                saved = {"acp_session_id": self.native_session_id}
                command = (
                    codebase_memory.binary_path() if config.codebase_memory else None
                )
                appendix = codebase_memory.delegate_prompt(
                    self.system_prompt, command, cwd=cwd
                )
                digest = None
            servers = []
            if config.flotilla_id and not config.handoff:
                board_env["FLOTILLA_ID"] = config.flotilla_id
                board_env["FLOTILLA_HOME"] = str(config.serve_socket.parent.parent)
                servers.append(
                    shared.acp_board_server(
                        config.role,
                        [{"name": k, "value": v} for k, v in board_env.items()],
                    )
                )
            if command:
                servers.append(codebase_memory.acp_mcp_config(command))
            native_id = saved.get("fork_from") or saved.get("acp_session_id")
            if config.resume and not shared.stripped(native_id):
                raise ValueError
            self._metadata = dict(saved)
            had_instructions = saved.get("append_sha256") is not None
            changed = (
                config.resume
                and digest is not None
                and digest != saved.get("append_sha256")
            )
            self._instructions = None
            if not config.handoff and (
                not config.resume or changed or saved.get("instructions_pending")
            ):
                prefix = (
                    f"{IDENTITY}\n{shared.UPDATED_INSTRUCTIONS}"
                    if changed and (saved.get("child") or had_instructions)
                    else IDENTITY
                )
                self._instructions = f"{prefix}\n\n{appendix}" if appendix else prefix
                self._metadata.update(instructions_pending=True, append_sha256=digest)
            self._set_launch(
                "session/prompt",
                self._instructions,
                (server["name"] for server in servers),
            )
            self._stderr_lines.clear()
            stage = "start the OpenCode ACP process"
            await self._spawn_stdio([cli, "acp"], cwd, env)
            self._catalog_task = asyncio.create_task(self._load_catalog(cli, cwd))
            self.model = None
            self._has_options = False
            stage = "initialize OpenCode ACP"
            async with asyncio.timeout(15):
                initialized = await self._rpc(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "Flotilla", "version": "0.1.0"},
                    },
                )
                params = {"cwd": cwd, "mcpServers": servers}
                method = "session/new"
                if config.resume:
                    stage = "resume the saved OpenCode session"
                    params["sessionId"] = native_id
                    caps = initialized.get("agentCapabilities") or {}
                    methods = caps.get("sessionCapabilities") or {}
                    method = "session/resume" if "resume" in methods else "session/load"
                    if saved.get("fork_from"):
                        method = "session/fork"
                    else:
                        self._acp_session_id = native_id
                result = await self._rpc(method, params) or {}
                if method in ("session/new", "session/fork"):
                    new_id = result.get("sessionId")
                    if not shared.stripped(new_id) or new_id == native_id:
                        raise ValueError
                    native_id = new_id
                self._acp_session_id = native_id
                self._metadata.pop("fork_from", None)
                self._metadata.pop("child", None)
                self._metadata["acp_session_id"] = native_id
                self._read_options(result)
                target = config.model or saved.get("model")
                if target and target != self.model:
                    stage = "select the OpenCode model"
                    await self.set_model(target)
                self._save_metadata()
        except asyncio.CancelledError:
            await self.stop()
            raise
        except (
            DriverError,
            OSError,
            TimeoutError,
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
        ):
            await self.stop()
            raise DriverError(f"Could not {stage}. Check the OpenCode setup.") from None
        self._status("idle")

    async def send(self, text: str, images: list[tuple[str, bytes]]) -> None:
        await self.send_with_ref(text, images, None)

    async def send_with_ref(
        self, text: str, images: list[tuple[str, bytes]], ref: str | None
    ) -> None:
        self._enqueue(text, images, "user", ref)

    def _enqueue(self, text, images, kind, ref):
        """Keep ACP turns and board delivery receipts in the same order."""
        if not self._acp_session_id or self._stopping or self._proc is None:
            raise DriverError("OpenCode is not running")
        self._inputs.append((text, images))
        self._queued_inputs.append({"kind": kind, "ref": ref})
        if self._turn_task is None:
            self._turn_task = asyncio.create_task(self._run_inputs())
            self._status("model")
        else:
            self._emit_input_queue()

    async def peer(self, text: str, meta: dict) -> None:
        peer = "from" in meta and "id" in meta
        self._enqueue(
            shared.peer_block(text, meta),
            [],
            "peer" if peer else "alert",
            meta["id"] if peer else None,
        )

    def drain_queued_inputs(self) -> list[dict]:
        self._inputs.clear()
        return super().drain_queued_inputs()

    def _status(self, phase: str, detail: str | None = None) -> None:
        """Publish the active stage of the current turn."""
        self._emit_status(phase != "idle", phase, detail)

    async def _run_inputs(self) -> None:
        """Send each prompt only after the previous ACP request has finished."""
        try:
            while self._inputs and not self._stopping and self._proc is not None:
                text, images = self._inputs.popleft()
                self._input_started()
                self._active, self._interrupted = True, False
                self._status("model")
                try:
                    await self._prompt(text, images)
                    self.finish_startup_input()
                except (DriverError, OSError) as exc:
                    if not self._interrupted and not self._stopping and self._proc:
                        error = self._format_turn_error(exc, delegate=False)
                        self.finish_startup_input(error)
                        event = shared.provider_turn_error(
                            _strip_rpc_prefix(str(exc)),
                            trusted=isinstance(exc, AcpResponseError),
                        )
                        self.emit({**event, "text": error})
                finally:
                    await self._finish_prompt()
        finally:
            self._turn_task = None
            self._status("idle")

    async def _prompt(self, text, images):
        """Persist only user input and deliver pending instructions over ACP."""
        prompt, content = _prompt_blocks(text, images)
        ts = shared.now_ts()
        self.record_blocks("user", content, ts)
        self._emit_message("user", ts, text=text)
        self._block_index = 0
        self._turn_usage = {}
        if self._instructions:
            prompt.insert(0, {"type": "text", "text": self._instructions + "\n\n"})
        result = (
            await self._rpc(
                "session/prompt", {"sessionId": self._acp_session_id, "prompt": prompt}
            )
            or {}
        )
        self._mark_injected()
        self._flush_text()
        if (result.get("usage") or self._turn_usage) and self._catalog_task:
            await asyncio.wait({self._catalog_task}, timeout=0.25)
        self._record_usage(result.get("usage"))
        if result.get("stopReason") == "refusal":
            raise DriverError("refusal")
        if error := result.get("error"):
            detail = error.get("message") if isinstance(error, dict) else error
            raise AcpResponseError(str(detail or error))
        return result

    def _mark_injected(self):
        """Remember acceptance as soon as the agent starts its response."""
        if self._instructions:
            self._instructions = None
            self._metadata.pop("instructions_pending", None)
            self._save_metadata()

    async def _finish_prompt(self):
        """Retire incomplete tools and permissions at the end of one turn."""
        self._active = False
        await self._cancel_permissions()
        self._flush_text()
        for call_id in list(self._tools):
            self._finish_tool(call_id, "Tool did not complete", True)
        self._closed_tools.clear()

    async def interrupt(self) -> None:
        if not self._active or self._interrupted:
            return
        self._interrupted = True
        try:
            await self._cancel_prompt()
        except DriverError:
            raise DriverError("Could not interrupt OpenCode") from None
        finally:
            await self._cancel_permissions()

    async def stop(self) -> None:
        self._stopping = True
        self.drain_queued_inputs()
        await shared.cancel_task(self._catalog_task)
        with suppress(DriverError):
            await self.interrupt()
        await self._cancel_permissions()
        await self._close_acp_process()
        await shared.cancel_task(self._turn_task)

    async def _handle_unexpected_exit(self, proc, detail: str) -> None:
        """Report a process exit without including provider diagnostics."""
        await super()._handle_unexpected_exit(proc, detail)
        self.drain_queued_inputs()
        await self._cancel_permissions()
        error = "OpenCode ACP exited unexpectedly. Check the OpenCode setup."
        self.finish_startup_input(error)
        self.emit({"type": "error", "text": error, "ended": True})

    def _flush_text(self) -> None:
        """Close the current streamed block and persist it once."""
        if not self._text:
            return
        text = "".join(self._text)
        self._text.clear()
        self.emit({"type": "block_end"})
        self._block_index += 1
        self._publish(*shared.text_block("assistant", text, self._block))

    def _accept_update(self, params):
        """Accept only updates belonging to the active native turn."""
        return (
            (
                self._active
                or (params.get("update") or {}).get("sessionUpdate")
                == "config_option_update"
            )
            and not self._stopping
            and params.get("sessionId") == self._acp_session_id
        )

    def _update_kind(self, update):
        """Acknowledge tool activity even if the call has no usable identifier."""
        kind = update.get("sessionUpdate")
        if kind == "config_option_update":
            self._read_options(update)
            self._save_metadata()
        elif kind == "usage_update":
            self._usage_update(update)
        elif kind in ("tool_call", "tool_call_update"):
            self._mark_injected()
            self.finish_startup_input()
        return kind

    def _receive_chunk(self, kind, text):
        """Buffer a nonempty message chunk and stream it to the board."""
        self._mark_injected()
        self.finish_startup_input()
        block = "thinking" if kind == "agent_thought_chunk" else "text"
        if block != self._block:
            self._flush_text()
            self._block = block
        if not self.policy.interactive and block == "text":
            self._answer.append(text)
        self._text.append(text)
        self._emit_delta(self._block_index, text, block)

    def _handle_tool_update(self, update, call_id, kind):
        """Record one tool invocation and one terminal result per ACP ID."""
        if call_id in self._closed_tools:
            return
        if not self.policy.interactive:
            self._delegate_tool(update, call_id)
        status = update.get("status")
        call = self._tools.get(call_id)
        if call is None:
            self._flush_text()
            call = self._tools[call_id] = _ToolCall(
                update.get("title") or update.get("kind") or "tool",
                pending_execute=(
                    update.get("kind") == "execute" and status == "pending"
                ),
            )
        raw_input = update.get("rawInput")
        if not call.published and raw_input:
            call.input = raw_input
        output = _tool_output(update) or call.output
        if status in ("completed", "failed"):
            self._finish_tool(call_id, output, status == "failed")
            return
        self._remember_bash_call(call_id, update)
        previous = call.output if call.published else ""
        call.output = output
        if not call.published:
            if not call.input or (
                call.pending_execute
                and isinstance(call.input, dict)
                and call.input.keys() <= {"cwd", "workdir"}
            ):
                if not any(other.published for other in self._tools.values()):
                    self._status("preparing", call.title)
                return
            self._publish_tool(call_id, call)
        if output != previous:
            self.emit(
                {
                    "type": "tool_output",
                    "id": call_id,
                    "text": output.removeprefix(previous),
                }
            )

    def _publish_tool(self, call_id: str, call: _ToolCall) -> None:
        """Publish the tool use before its output or result."""
        self._flush_text()
        call.published = True
        if self._active:
            self._status("tool")
        self._publish(*shared.tool_use(call_id, call.title, call.input or {}))

    def _finish_tool(self, call_id: str, output: str, failed: bool) -> None:
        """Persist a terminal tool event and release its live output."""
        call = self._tools.pop(call_id)
        if not call.published:
            self._publish_tool(call_id, call)
        self._bash_calls.pop(call_id, None)
        self._closed_tools.add(call_id)
        self._publish(*shared.tool_result(call_id, output, failed))
        if self._active and not any(call.published for call in self._tools.values()):
            pending = next(reversed(self._tools.values()), None)
            if pending is None:
                self._status("model")
            else:
                self._status("preparing", pending.title)

    def _workdir(self, raw_input: dict) -> str | None:
        """Resolve the directory from explicit ACP tool input."""
        paths = set()
        try:
            for field in ("workdir", "cwd"):
                if field not in raw_input:
                    continue
                value = raw_input[field]
                if not shared.stripped(value):
                    return None
                path = Path(os.path.abspath(Path(self.config.cwd) / value)).resolve(
                    strict=True
                )
                if not path.is_dir():
                    return None
                paths.add(str(path))
            if len(paths) != 1:
                return None
            directory = paths.pop()
            if "workdir" in raw_input or directory == str(
                Path(self.config.cwd).resolve(strict=True)
            ):
                return directory
        except (OSError, ValueError):
            return None
        return None

    def _remember_bash_call(self, call_id: str, update: dict) -> None:
        """Keep command-bearing updates and invalidate conflicting call details."""
        raw_input = update.get("rawInput")
        command = raw_input.get("command") if isinstance(raw_input, dict) else None
        if not shared.stripped(command):
            return
        cwd = self._workdir(raw_input)
        previous = self._bash_calls.get(call_id, (command, None))
        if (
            previous is None
            or update.get("kind") not in (None, "execute")
            or previous[0] != command
            or (cwd is None and ("workdir" in raw_input or "cwd" in raw_input))
            or (previous[1] and cwd and previous[1] != cwd)
        ):
            self._bash_calls[call_id] = None
        else:
            self._bash_calls[call_id] = (command, cwd or previous[1])

    def _bash_directory(self, tool: dict, command: object) -> str | None:
        """Return the directory when the request matches the active call."""
        call_id = tool.get("toolCallId")
        call = self._bash_calls.get(call_id) if isinstance(call_id, str) else None
        if not call or call[0] != command or not call[1]:
            return None
        raw_input = tool["rawInput"]
        if ("workdir" in raw_input or "cwd" in raw_input) and (
            self._workdir(raw_input) != call[1]
        ):
            return None
        return call[1]

    async def _request_permission(self, req_id, params) -> None:
        """Route eligible Bash permission requests through Guardrails."""
        options = params.get("options") if isinstance(params, dict) else None
        if (
            self._interrupted
            or not self._active
            or not isinstance(params, dict)
            or not self._accept_update(params)
            or not isinstance(options, list)
            or not any(
                isinstance(option, dict) and shared.stripped(option.get("optionId"))
                for option in options
            )
        ):
            await self._reply_result(req_id, shared.acp_choice())
            return
        tool = params.get("toolCall")
        tool = tool if isinstance(tool, dict) else {}
        if not self.policy.interactive:
            await self._delegate_permission(req_id, {**params, "toolCall": tool})
            return
        if tool.get("kind") == "execute":
            await self._approve_bash(req_id, tool, options)
            return
        title = tool.get("title") or tool.get("kind") or "OpenCode tool"
        self._open_permission(
            req_id,
            tool.get("toolCallId"),
            title,
            title,
            normalize_permission_options(options),
        )

    async def _approve_bash(self, req_id, tool: dict, options: list) -> None:
        """Check the pending Bash call before approving or opening a permission prompt."""
        one_time = _one_time_options(options)
        if not one_time:
            await self._reply_result(req_id, shared.acp_choice())
            return
        raw_input = tool.get("rawInput")
        command = raw_input.get("command") if isinstance(raw_input, dict) else None
        off = self.guardrails_mode == "off"
        cwd = None if off else self._bash_directory(tool, command)
        known_command = bool(shared.stripped(command))
        label = f"Allow Bash: {command}" if known_command else "Allow this Bash call?"
        call_id = tool.get("toolCallId")
        eligible = (
            known_command and shared.stripped(call_id) if off else cwd is not None
        )
        if not eligible:
            self._open_permission(req_id, call_id, "Bash", label, one_time)
            return
        check = object()
        self._permission_checks[check] = req_id
        result = (
            {"action": "allow"}
            if cwd is None
            else await request_guardrail_check(
                self.config.serve_socket,
                self.config.flotilla_id,
                "Bash",
                {"command": command},
                cwd,
                failure_action="unavailable",
            )
        )
        # A turn can end while an ACP write waits for the lock.
        async with self._write_lock:
            proc = self._proc
            if (
                check not in self._permission_checks
                or not self._active
                or self._interrupted
                or self._stopping
                or proc is None
            ):
                return
            del self._permission_checks[check]
            eligible = (
                self.guardrails_mode == "off"
                if off
                else self._bash_directory(tool, command) == cwd
            )
            if eligible:
                action = result.get("action")
                hit = shared.stripped(result.get("rule")) and shared.stripped(
                    result.get("reason")
                )
                if action == "allow" or (action == "observe" and hit):
                    reply = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": shared.acp_choice(one_time[0][1]),
                    }
                    assert proc.stdin is not None
                    with suppress(OSError):
                        await shared.write_frame(proc.stdin, reply)
                    return
                if action == "ask" and hit:
                    label = shared.guardrail_label(result)
                    one_time = [
                        (label, option_id, kind)
                        for label, (_, option_id, kind) in zip(
                            ("Allow", "Deny"), one_time
                        )
                    ]
            self._open_permission(req_id, call_id, "Bash", label, one_time)

    async def _cancel_permissions(self) -> None:
        """Close pending prompts and cancel them on the ACP side."""
        checks = list(self._permission_checks.values())
        self._permission_checks.clear()
        await self._cancel_open_permissions()
        for req_id in checks:
            await self._reply_result(req_id, shared.acp_choice())

    async def answer(self, question_id: str, answers: dict[str, str]) -> None:
        if self._interrupted or self._stopping:
            raise NoQuestion(f"no open question {question_id}")
        await self._answer_permission(
            question_id,
            answers,
            invalid="Select an option from the OpenCode permission prompt",
        )

    async def subagent_send(self, agent_id: str, text: str, send_id: str) -> str:
        raise DriverError("OpenCode does not expose subagent controls")

    async def stop_subagent(self, agent_id: str) -> None:
        raise DriverError("OpenCode does not expose subagent controls")

    def _format_turn_error(self, exc: BaseException, *, delegate: bool) -> str:
        """Map provider and startup failures to sanitized actionable messages."""
        return _turn_error_message(exc, model=self.model, delegate=delegate)


_QUOTE_STRIP = str.maketrans("", "", "\\\"'")
_RPC_ERROR_PREFIX = re.compile(r"^\s*internal error\s*:\s*", re.IGNORECASE)
_PROVIDER_ERROR_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^refusal$|\b(?:finish_reason|code)(?::\s*|\s+)content_filter\b"),
        "OpenCode: the model provider blocked this turn (content filter or refusal).",
    ),
    (
        re.compile(
            r"\bgo subscription\b.*\b(?:balance|credits?)\b"
            r"|\b(?:balance|credits?)\b.*\bgo subscription\b"
        ),
        "OpenCode: {model_subject} is billed from OpenCode API balance, not your OpenCode Go subscription (balance is empty). Switch to an OpenCode Go model or add balance.",
    ),
    (
        re.compile(
            r"\bhosted outside europe and the united states\b"
            r"|\ballow models hosted in\b"
            r"|settings/privacy#regions"
        ),
        "OpenCode: {model_subject} is blocked by your OpenCode Console privacy region settings (hosted outside Europe and the United States). Switch to a US/EU-hosted model or update your region settings.",
    ),
    (
        re.compile(
            r"\b(?:balance is empty|insufficient (?:balance|credits?|funds)"
            r"|payment required|http\s*402|status(?:_?code|\s+code)?(?::\s*|\s+)402)\b"
        ),
        "OpenCode: provider rejected this turn due to empty balance or billing limits.",
    ),
    (
        re.compile(
            r"\b(?:model not found|unknown model|invalid model"
            r"|model .{0,60} does not exist)\b"
        ),
        "OpenCode: {model_subject} is not available in the configured provider.",
    ),
    (
        re.compile(
            r"\b(?:invalid api key|unauthorized|authentication (?:failed|required)"
            r"|not logged in|login required|http\s*401"
            r"|status(?:_?code|\s+code)?(?::\s*|\s+)401)\b"
        ),
        "OpenCode: provider authentication failed. Check `opencode auth login` or provider credentials.",
    ),
    (
        re.compile(
            r"\b(?:rate limit|too many requests|quota (?:exceeded|reached)"
            r"|http\s*429|status(?:_?code|\s+code)?(?::\s*|\s+)429)\b"
        ),
        "OpenCode: provider rate limit or quota reached.",
    ),
    (
        re.compile(
            r"\b(?:context length|context overflow|maximum context|too many tokens"
            r"|prompt (?:is )?too long|token limit)\b"
        ),
        "OpenCode: prompt exceeded the model context window.",
    ),
    (
        re.compile(
            r"\b(?:bad gateway|service unavailable|gateway timeout"
            r"|connection refused|timed out|http\s*50[234]"
            r"|status(?:_?code|\s+code)?(?::\s*|\s+)50[234])\b"
        ),
        "OpenCode: provider service was temporarily unavailable or unreachable.",
    ),
)


def _strip_rpc_prefix(text: str) -> str:
    """Remove OpenCode's generic JSON-RPC 'Internal error:' wrapper before matching."""
    return _RPC_ERROR_PREFIX.sub("", text, count=1)


def _turn_error_message(
    exc: BaseException, *, model: str | None = None, delegate: bool = False
) -> str:
    """Return a sanitized user-facing error without echoing raw provider diagnostics."""
    if isinstance(exc, DriverError):
        raw = str(exc)
        if shared.ACCOUNT_HOLD.search(_strip_rpc_prefix(raw)):
            return (
                "OpenCode: provider reported that the account is on hold or suspended."
            )
        detail = raw.casefold().translate(_QUOTE_STRIP)
        model_subject = (
            f"model {chosen}"
            if (chosen := shared.stripped(model))
            else "the selected model"
        )
        for pattern, template in _PROVIDER_ERROR_RULES:
            if pattern.search(detail):
                return template.format(model_subject=model_subject)
        if (
            delegate
            and not isinstance(exc, AcpResponseError)
            and raw.startswith(("Could not ", "OpenCode "))
        ):
            return raw
    return (
        "OpenCode could not complete the delegate turn."
        if delegate
        else "OpenCode could not complete the prompt. Check the configured provider."
    )


def _one_time_options(options: list) -> list[tuple[str, str, str | None]]:
    """Return one unambiguous allow and reject option in that order."""
    valid = [
        option
        for option in options
        if isinstance(option, dict)
        and (value := shared.stripped(option.get("optionId")))
        and value == option["optionId"]
    ]
    ids = [option["optionId"] for option in valid]
    pair = []
    for kind in ("allow_once", "reject_once"):
        matching = [option for option in valid if option.get("kind") == kind]
        if len(matching) != 1 or ids.count(matching[0]["optionId"]) != 1:
            return []
        pair.extend(matching)
    return normalize_permission_options(pair)


def _tool_output(update: dict) -> str:
    """Extract text from tool content or its raw output."""
    parts = [
        content.get("text", "")
        for item in update.get("content") or []
        if isinstance(item, dict)
        and isinstance(content := item.get("content"), dict)
        and content.get("type") == "text"
    ]
    if parts:
        return "\n".join(parts)
    output = update.get("rawOutput")
    if isinstance(output, str):
        return output
    return json.dumps(output, ensure_ascii=False) if output is not None else ""
