"""The Claude driver: one Claude Code session through the Claude Agent SDK."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
import uuid
import warnings
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from flotilla.drivers import base as shared
from flotilla.drivers.base import CAPABILITIES as CAPABILITY_NAMES
from flotilla.drivers.base import (
    Driver,
    DriverError,
    NativeAutoCompactOptions,
    NoQuestion,
    SessionConfig,
    Snapshot,
    provider_turn_error,
)
from flotilla.drivers.claude_retention import retention
from flotilla.infra.host import find_transcript
from flotilla.lifecycle import codebase_memory
from flotilla.lifecycle.doing import claude_context, context
from flotilla.lifecycle.transcripts import SessionTranscripts
from flotilla.lifecycle.worktrees import ENV_FIELDS
from flotilla.log import now_ts as now
from flotilla.safety import native_spawn
from flotilla.safety.guardrails import request_guardrail_check
from flotilla.usage.usage import SYNTHETIC, UsageCounter

if TYPE_CHECKING:
    from flotilla.coordination.tools import Tool
    from flotilla.infra.host import Processes
    from flotilla.server import Config

_SDK_NAMES = (
    "TERMINAL_TASK_STATUSES",
    "AssistantMessage",
    "ClaudeAgentOptions",
    "ClaudeSDKClient",
    "ClaudeSDKError",
    "HookContext",
    "HookMatcher",
    "PermissionResultAllow",
    "PermissionResultDeny",
    "RateLimitEvent",
    "RateLimitInfo",
    "ResultMessage",
    "SdkMcpTool",
    "StreamEvent",
    "SystemMessage",
    "TaskNotificationMessage",
    "TaskStartedMessage",
    "TaskUpdatedMessage",
    "TextBlock",
    "ThinkingBlock",
    "ToolResultBlock",
    "ToolUseBlock",
    "UserMessage",
    "create_sdk_mcp_server",
    "CanUseToolShadowedWarning",
    "ToolPermissionContext",
)
_sdk = None


def _ensure_sdk() -> None:
    """Load Claude only in processes that need its SDK."""
    global _sdk
    if _sdk is None:
        import claude_agent_sdk as sdk

        warnings.filterwarnings("ignore", category=sdk.types.CanUseToolShadowedWarning)
        _sdk = sdk


def __getattr__(name: str):
    if name in _SDK_NAMES:
        _ensure_sdk()
        return getattr(_sdk.types if name in _SDK_NAMES[-2:] else _sdk, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


SETTING_SOURCES = ["user", "project", "local"]
# The StreamEvent deltas passed on, and the field of each that holds the text.
DELTAS = {"text_delta": ("text", "text"), "thinking_delta": ("thinking", "thinking")}
QUESTION_TOOL = "AskUserQuestion"
# The longest line read from the CLI: a board tool call carries a whole message, up to the serve socket's 16 MiB.
MAX_LINE_BYTES = shared.STDIO_LIMIT
DIRECT_FRAME = shared.DIRECT_FRAME
peer_block = shared.peer_block
forward_block = shared.forward_block
SUBAGENT_TASK_TYPES = (None, "local_agent")
AMBIENT_TASK_TYPES = {
    "dream",
    "auto_mode_scan",
    "local_memory_import",
    "post_turn_memory",
}
TASK_KINDS = {
    "local_bash": "shell",
    "monitor_mcp": "monitor",
    "monitor_ws": "monitor",
    "cron": "cron",
    "local_workflow": "workflow",
    "mcp_task": "mcp",
}
CRON_JOB_RE = re.compile(
    r"(?:Scheduled recurring job|Scheduled one-shot task)\s+([A-Za-z0-9_-]+)"
)
TOOL_USE_CACHE = 500
# The task types of a foreground call the CLI's background_tasks request can move: a Bash command and a subagent.
MOVABLE_TASK_TYPES = ("local_bash", "local_agent")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
# Seconds to wait for the CLI's answer to a background_tasks request, below serve's wait for the runner's reply.
BACKGROUND_REQUEST_SECONDS = 10


def cron_job_id(result: str, fallback: str) -> str:
    """Return the job id from CronCreate's tool result text, else fallback."""
    match = CRON_JOB_RE.search(result)
    if match:
        return match.group(1)
    try:
        parsed = json.loads(result)
    except json.JSONDecodeError:
        return fallback
    if isinstance(parsed, dict) and isinstance(parsed.get("id"), str) and parsed["id"]:
        return parsed["id"]
    return fallback


def background_task_entry(
    message: _sdk.TaskStartedMessage, call: dict | None, started_at: str
) -> dict:
    """Build one normalized background task entry from TaskStartedMessage and its originating tool call."""
    data = message.data if isinstance(message.data, dict) else {}
    inp = call["input"] if call and isinstance(call.get("input"), dict) else {}
    task_type = message.task_type or ""
    description = message.description or ""
    command = data.get("command")
    waits_for = None
    if (
        (call and call.get("tool") == "Monitor")
        or task_type in ("monitor_mcp", "monitor_ws")
        or data.get("kind") == "monitor"
    ):
        kind = "monitor"
        command = inp.get("command") or inp.get("ws") or command or data.get("url")
        waits_for = str(inp.get("description") or description).strip() or None
    elif task_type == "local_bash":
        kind = "shell"
        command = inp.get("command") or command
    else:
        kind = TASK_KINDS.get(task_type, task_type or "background")
        command = (
            inp.get("prompt")
            or inp.get("command")
            or command
            or data.get("workflow_name")
        )
        waits_for = str(description).strip() or None
        if waits_for == str(command or description).strip():
            waits_for = None
    return {
        "id": message.task_id,
        "kind": kind,
        "command": str(command or description).strip(),
        "waits_for": waits_for,
        "started_at": started_at,
    }


def rate_limit_events(info: _sdk.RateLimitInfo) -> list[dict]:
    """Report each unified window, falling back to the event itself."""
    _ensure_sdk()
    windows = info.raw.get("unifiedWindows") or {
        info.rate_limit_type: {
            "status": info.status,
            "utilization": info.utilization,
            "resetsAt": info.resets_at,
        }
    }
    return [
        {
            "type": "rate_limit",
            "rate_limit_type": name,
            "status": window.get("status"),
            "utilization": window.get("utilization"),
            "resets_at": window.get("resetsAt"),
        }
        for name, window in windows.items()
    ]


def result_text(content) -> str:
    """Return a tool result's content as text."""
    if content is None or isinstance(content, str):
        return content or ""
    return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))


def sdk_tool(
    tool: Tool, config: SessionConfig, *, delegate_id: str | None = None
) -> _sdk.SdkMcpTool:
    """Return a board tool as an in-process SDK MCP tool, answered by flotilla serve."""
    _ensure_sdk()

    async def handler(args: dict) -> dict:
        ok, text = await tool.call(
            config.serve_socket, config.flotilla_id, args, delegate_id=delegate_id
        )
        result = {"content": [{"type": "text", "text": text}]}
        return result if ok else {**result, "is_error": True}

    return _sdk.SdkMcpTool(tool.name, tool.description, tool.schema, handler)


async def one_message(
    content: str | list[dict], prompt_id: str | None = None
) -> AsyncIterator[dict]:
    """Yield one user message with these content blocks, as ClaudeSDKClient.query takes a streamed prompt."""
    frame = {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }
    if prompt_id is not None:
        frame["uuid"] = prompt_id
    yield frame


def _claude_cli() -> str:
    """Locate the CLI before setting up the SDK."""
    if (path := shutil.which("claude")) is None:
        raise DriverError("claude is not on PATH")
    return path


def _sdk_servers(config: SessionConfig, delegate_id: str | None = None):
    """Build the board server and optional memory server for this identity."""
    from flotilla.coordination.tools import tools_for

    tools = [
        sdk_tool(tool, config, delegate_id=delegate_id)
        for tool in tools_for(config.role, delegate_id=delegate_id)
    ]
    servers = {"flotilla": _sdk.create_sdk_mcp_server("flotilla", tools=tools)}
    if command := codebase_memory.resolve_command(config):
        servers[codebase_memory.SERVER_NAME] = codebase_memory.claude_mcp_config(
            command
        )
    return servers, command


class ClaudeDriver(Driver):
    """A Claude Code session on the Agent SDK: bypassPermissions, the user's settings and CLAUDE.md, the board tools in-process."""

    name = "claude"
    DISPLAY_NAME = "Claude"
    DEFAULT_MODEL = "opus"
    PROCESS_NAMES = ("claude",)
    LEGACY_TRANSCRIPT = True
    WEEKLY_RATE_LIMIT_KEYS = ("seven_day",)
    DELEGATE_SUPPORTED = True
    CAPABILITIES: ClassVar[dict[str, bool]] = dict.fromkeys(CAPABILITY_NAMES, True)
    PROMPT_CACHE_TTL_SECONDS: ClassVar[int | None] = 300
    NATIVE_AUTO_COMPACT: ClassVar[NativeAutoCompactOptions] = {
        "modes": ("default", "custom", "off"),
        "unit": "percent",
        "maximum": 100,
        "integer": False,
    }

    @classmethod
    def default_effort(
        cls, claude_config_dir: Path, codex_home: Path | None = None
    ) -> str:
        try:
            data = json.loads((claude_config_dir / "settings.json").read_text())
        except (OSError, ValueError):
            data = None
        return shared.configured_effort(data, "effortLevel", "high")

    @classmethod
    def is_weekly(cls, key: str) -> bool:
        return super().is_weekly(key) or key.startswith("seven_day_")

    @classmethod
    def limit_matches_model(cls, key: str, model: str | None) -> bool:
        if key in ("seven_day_opus", "seven_day_sonnet"):
            return (
                isinstance(model, str)
                and key.removeprefix("seven_day_") in model.lower()
            )
        return True

    @classmethod
    def memory_folder(cls, claude_home: Path, session_id: str) -> Path | None:
        transcript = find_transcript(claude_home, session_id)
        return transcript.parent / "memory" if transcript else None

    @classmethod
    def registry_entry(
        cls, processes: Processes, agent_pid: int, registry: dict[int, dict]
    ) -> dict | None:
        return processes.registry_entry(agent_pid, registry)

    @classmethod
    def native_retention(cls, config: Config, days: int | None = None) -> dict:
        return retention(config.claude_config_dir, days)

    def __init__(self, emit, **options):
        _ensure_sdk()
        super().__init__(emit, **options)
        self.config: SessionConfig | None = None
        self.client: _sdk.ClaudeSDKClient | None = None
        self._connecting = False
        if not self.policy.interactive:
            self.config = self._delegate_config(
                self.native_session_id or str(uuid.uuid4())
            )
            self._closed_event = asyncio.Event()
            self._is_stopping = False
            self._usage = UsageCounter()
            self._open_calls: dict[str, None] = {}
            return
        self.usage_generation = 0
        self.questions: dict[str, tuple[dict, asyncio.Future]] = {}
        self._seen_permission_ids: set[str] = set()
        self._permission_seq = 0
        self.tasks: set[asyncio.Task] = set()
        self.running_agents: set[str] = set()
        # agent id -> (send id, text) of each user send held for that subagent's next hook
        self.held: dict[str, list[tuple[str, str]]] = {}
        self.tool_uses: dict[str, dict] = {}
        self.bg_tasks: dict[str, dict] = {}
        self.foreground_tasks: dict[str, dict] = {}
        self.movable: dict[str, dict] = {}
        self.one_shot_crons: dict[str, str] = {}
        self._interrupted_turn = self._awaiting_result = self.reloading = False

    @classmethod
    def chat_source(
        cls, claude_home: Path, session_id: str, state: Path | None = None
    ) -> SessionTranscripts:
        return SessionTranscripts(claude_home, session_id, state=state)

    @classmethod
    def main_transcript_path(
        cls, claude_home: Path, session_id: str, state: Path
    ) -> Path | None:
        """Locate a native project transcript."""
        return find_transcript(claude_home, session_id)

    @classmethod
    def conversation_dir(
        cls, claude_home: Path, session_id: str, state: Path
    ) -> Path | None:
        path = cls.main_transcript_path(claude_home, session_id, state)
        return path.parent if path is not None else None

    @classmethod
    def _save_snapshot(cls, source: Snapshot, dest: Path) -> tuple[int, str | None]:
        from flotilla.lifecycle.snapshots import claude_version, copy_conversation

        files = copy_conversation(source.folder, source.session_id, dest)
        return files, claude_version(dest / source.transcript.name)

    @classmethod
    def fork_destination(cls, source: Path, source_cwd: str, child_cwd: str) -> Path:
        from claude_agent_sdk import project_key_for_directory

        if Path(child_cwd).resolve() == Path(source_cwd).resolve():
            return source
        return source.parent / project_key_for_directory(child_cwd)

    @classmethod
    def _restore_snapshot(
        cls, source: Snapshot, project_dir: Path, new_id: str
    ) -> None:
        from flotilla.lifecycle.snapshots import copy_as

        copy_as(source.folder, source.session_id, project_dir, new_id, fork=source.fork)

    def options(self) -> _sdk.ClaudeAgentOptions:
        """Return the client options of the config: a new session with its id, or resume."""
        config = self.config
        common = {
            "cli_path": _claude_cli(),
            "cwd": config.cwd,
            "model": config.model,
            "effort": config.effort,
            "max_buffer_size": MAX_LINE_BYTES,
        }
        system_prompt = {"type": "preset", "preset": "claude_code"}
        if config.append_file is not None:
            system_prompt["append"] = config.append_file.read_text()
        if config.handoff:
            return _sdk.ClaudeAgentOptions(
                **common,
                resume=config.session_id,
                tools=[],
                max_turns=1,
                extra_args={
                    "safe-mode": None,
                    "strict-mcp-config": None,
                    "no-session-persistence": None,
                },
            )
        policy = config.native_auto_compact
        settings = None
        if policy is not None:
            if policy["mode"] == "off":
                settings = json.dumps({"env": {"DISABLE_AUTO_COMPACT": "1"}})
            elif policy["mode"] == "custom":
                env = {
                    "DISABLE_AUTO_COMPACT": "0",
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(policy["value"]),
                }
                settings = json.dumps({"autoCompactEnabled": True, "env": env})
        interactive = self.policy.interactive
        servers, command = _sdk_servers(config, None if interactive else self.run_id)
        disallowed_tools = [QUESTION_TOOL]
        env = {}
        if interactive:
            hooks = {
                "PreToolUse": [
                    _sdk.HookMatcher(
                        matcher="Bash|Edit|MultiEdit|Write|NotebookEdit|^Agent$|^Task$",
                        hooks=[self.pre_tool_use],
                        timeout=86400,
                    )
                ],
                "PostToolUse": [_sdk.HookMatcher(hooks=[self.post_tool_use])],
                "SubagentStop": [_sdk.HookMatcher(hooks=[self.subagent_stop])],
            }
        else:
            hooks = {"PreToolUse": [_sdk.HookMatcher(hooks=[self.pre_tool_use])]}
            appendix = codebase_memory.delegate_prompt(
                self.system_prompt, command, cwd=config.cwd
            )
            if appendix is not None:
                system_prompt["append"] = appendix
            if self.policy.access == "read":
                disallowed_tools.extend(EDIT_TOOLS)
            env = {
                **dict.fromkeys(ENV_FIELDS.keys() & os.environ.keys(), ""),
                **self.worktree_env,
                "FLOTILLA_DELEGATE": self.run_id,
                "STY": "",
            }
        return _sdk.ClaudeAgentOptions(
            **common,
            permission_mode="bypassPermissions"
            if interactive or self.policy.access == "full"
            else "default",
            disallowed_tools=disallowed_tools,
            add_dirs=config.add_dirs,
            setting_sources=SETTING_SOURCES,
            settings=settings,
            session_id=None if config.resume else config.session_id,
            resume=config.session_id if config.resume else None,
            system_prompt=system_prompt,
            include_partial_messages=interactive,
            can_use_tool=self.can_use_tool,
            mcp_servers=servers,
            env=env,
            hooks=hooks,
        )

    _options = options

    async def _connect(self) -> _sdk.ClaudeSDKClient:
        """Connect the SDK client and retain the resolved launch settings."""
        options = self.options()
        client = _sdk.ClaudeSDKClient(options=options)
        self.client = client
        self._connecting = True
        try:
            await client.connect()
        except BaseException:
            self.client = None
            raise
        finally:
            self._connecting = False
        appendix = (
            options.system_prompt.get("append")
            if isinstance(options.system_prompt, dict)
            else None
        )
        self._set_launch("system_prompt.append", appendix, options.mcp_servers or {})
        return client

    async def start(self, config: SessionConfig) -> None:
        self.config = config
        try:
            client = await self._connect()
        except _sdk.ClaudeSDKError as error:
            raise DriverError(str(error)) from error
        shared.background(self.tasks, self.pump(client))
        if not config.handoff:
            await self.report_models(client)
            await self.report_usage()

    async def report_models(self, client: _sdk.ClaudeSDKClient) -> None:
        """Publish model aliases from the SDK's cached initialization response."""
        try:
            info = await client.get_server_info()
        except _sdk.ClaudeSDKError:
            return
        if isinstance(info, dict):
            self.emit_models(
                info.get("models"),
                id_key="value",
                name_key="displayName",
                default="default",
            )

    async def resume(self, session_ref: str) -> None:
        if self.busy:
            try:
                await self.interrupt()
            except Exception:
                self._interrupted_turn = False
                raise
        await self.disconnect()
        await self.start(replace(self.config, session_id=session_ref, resume=True))
        await self.forward_held(list(self.held))

    async def stop(self) -> None:
        self._cancel_permission_questions()
        await self.forward_held(list(self.held))
        await self.disconnect()

    async def stop_for_reload(self, interrupt: bool) -> None:
        self.reloading = True
        try:
            if interrupt:
                await self.interrupt()
        except Exception:
            self.reloading = False
            raise
        await self.disconnect()

    async def disconnect(self) -> None:
        """End the client and its subagents; its pump ends without reporting an end."""
        self._cancel_permission_questions()
        client, self.client = self.client, None
        self.usage_generation += 1
        try:
            if client is not None:
                await client.disconnect()
        finally:
            self._interrupted_turn = False
            self._awaiting_result = False
        for entries, publish in (
            (self.running_agents, self.emit_running_subagents),
            (self.movable, self.emit_movable_tools),
            (self.bg_tasks, self.emit_background_tasks),
        ):
            if entries:
                entries.clear()
                publish()
        self.foreground_tasks.clear()
        self.one_shot_crons.clear()
        self.tool_uses.clear()
        self.set_status(False, "idle")

    async def call(self, coroutine):
        try:
            return await coroutine
        except (_sdk.ClaudeSDKError, OSError) as error:
            raise DriverError(str(error)) from error

    async def query(self, prompt) -> None:
        """Send a query, merged into the running turn if busy; busy until a ResultMessage."""
        self._interrupted_turn = False
        awaiting, self._awaiting_result = self._awaiting_result, True
        try:
            await self.call(self.client.query(prompt))
        except Exception:
            self._awaiting_result = awaiting
            raise
        self.set_status(True, "model")

    async def send(self, text: str, images: list[tuple[str, bytes]]) -> None:
        if not images:
            await self.query(text)
            return
        content, _ = shared.prompt_blocks(text if text.strip() else "", images)
        await self.query(one_message(content))

    async def peer(self, text: str, meta: dict) -> None:
        await self.query(peer_block(text, meta))

    async def subagent_send(self, agent_id: str, text: str, send_id: str) -> str:
        if agent_id in self.running_agents:
            self.held.setdefault(agent_id, []).append((send_id, text))
            return "hook"
        await self.query(forward_block(agent_id, text))
        return "main"

    def take_held(self, agent_id: str | None) -> str | None:
        sends = self.held.pop(agent_id, [])
        if not sends:
            return None
        self.emit(
            {"type": "subagent_delivered", "ids": [send_id for send_id, _ in sends]}
        )
        return "\n\n".join(DIRECT_FRAME + text for _, text in sends)

    async def forward_held(self, agent_ids: list[str]) -> None:
        """Forward the texts held for these agents through the main agent, one block per send, and report them forwarded."""
        sends = [
            (agent_id, send)
            for agent_id in agent_ids
            for send in self.held.pop(agent_id, [])
        ]
        if not sends:
            return
        for agent_id, (_, text) in sends:
            await self.query(forward_block(agent_id, text))
        self.emit(
            {
                "type": "subagent_forwarded",
                "ids": [send_id for _, (send_id, _) in sends],
            }
        )

    def _allocate_permission_id(self, tool_use_id: str | None) -> str:
        """Assign a unique non-empty question id for a PreToolUse permission prompt."""
        base = shared.stripped(tool_use_id)
        prefix = f"{base}:perm:" if base else "perm_"
        qid, self._permission_seq = shared.reserve_id(
            self._seen_permission_ids,
            base or None,
            prefix,
            self._permission_seq,
            self.questions,
        )
        return qid

    def _cancel_permission_questions(self) -> None:
        """Cancel and deny open guardrail permission prompts while leaving AskUserQuestion untouched."""
        for qid, (event, future) in list(self.questions.items()):
            if event.get("kind") != "permission" or qid not in self.questions:
                continue
            del self.questions[qid]
            if not future.done():
                future.set_result("deny")
            self._close_question(qid, "cancelled")

    async def pre_tool_use(
        self, hook_input: dict, tool_use_id: str | None, hook_context: _sdk.HookContext
    ) -> dict:
        """Gate native spawning separately from host checks on Bash and file writes."""
        tool = hook_input.get("tool_name")
        tool_input = hook_input.get("tool_input")
        if not self.policy.interactive:
            allowed, reason = _claude_permission(self.policy, tool, tool_input)
            return {} if allowed else self._deny_tool(reason)
        if tool in ("Agent", "Task"):
            if self.native_spawn_mode == "allow":
                return {}
            if self.native_spawn_mode == "off":
                return self._deny_tool(native_spawn.OFF_REASON)
            return await self._ask_permission(
                tool,
                tool_use_id,
                native_spawn.question(tool, tool_input),
                uuid.uuid4().hex,
            )
        if self.guardrails_mode == "off" or self.config is None:
            return {}
        if tool not in ("Bash", *EDIT_TOOLS):
            return {}
        if not isinstance(tool_input, dict):
            return {}
        cwd = hook_input.get("cwd")
        eff_cwd = cwd if isinstance(cwd, str) and cwd else self.config.cwd
        client = self.client
        result = await request_guardrail_check(
            self.config.serve_socket, self.config.flotilla_id, tool, tool_input, eff_cwd
        )
        if result.get("action") != "ask" or self.client is not client or client is None:
            return {}
        question_text = shared.guardrail_label(result)
        return await self._ask_permission(
            tool, tool_use_id, question_text, self._allocate_permission_id(tool_use_id)
        )

    async def _ask_permission(
        self, tool: str, tool_use_id: str | None, question_text: str, qid: str
    ) -> dict:
        """Wait for one decision and close the permission on cancellation."""
        call_id = tool_use_id if isinstance(tool_use_id, str) and tool_use_id else None
        event = shared.permission_event(qid, tool, call_id, question_text, now())
        if await self._ask(event) == "allow":
            return {}
        return self._deny_tool(f"Denied by user: {question_text}")

    async def _ask(self, event: dict):
        """Publish a question and release its waiter even if the SDK cancels."""
        qid = event["id"]
        future = asyncio.get_running_loop().create_future()
        self.questions[qid] = (event, future)
        self.emit(event)
        try:
            return await future
        finally:
            if self.questions.pop(qid, None) and event.get("kind") == "permission":
                self._close_question(qid, "cancelled")

    @staticmethod
    def _deny_tool(reason: str) -> dict:
        """Block this call using the SDK hook response."""
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    async def post_tool_use(
        self, hook_input: dict, tool_use_id: str | None, hook_context: _sdk.HookContext
    ) -> dict:
        text = self.take_held(hook_input.get("agent_id"))
        if text is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": text,
            }
        }

    async def subagent_stop(
        self, hook_input: dict, tool_use_id: str | None, hook_context: _sdk.HookContext
    ) -> dict:
        """Keep a subagent that is about to finish going with the texts held for it, unless a stop hook already did."""
        if hook_input.get("stop_hook_active"):
            return {}
        text = self.take_held(hook_input["agent_id"])
        if text is None:
            return {}
        return {"decision": "block", "reason": text}

    def running_subagents(self) -> list[str]:
        return sorted(self.running_agents)

    def background_tasks(self) -> list[dict]:
        return [
            dict(task)
            for task in sorted(
                self.bg_tasks.values(),
                key=lambda task: (task["started_at"], task["id"]),
            )
        ]

    def emit_running_subagents(self) -> None:
        self.emit({"type": "running_subagents", "ids": self.running_subagents()})

    def emit_background_tasks(self) -> None:
        self.emit({"type": "background_tasks", "tasks": self.background_tasks()})

    def movable_tools(self) -> list[dict]:
        return [dict(call) for call in self.movable.values()]

    def emit_movable_tools(self) -> None:
        self.emit({"type": "movable_tools", "tools": self.movable_tools()})

    async def background_tool(self, tool_use_id: str) -> bool:
        if self.client is None:
            raise DriverError("claude is not connected")
        try:
            response = await self.client._query._send_control_request(
                {"subtype": "background_tasks", "tool_use_id": tool_use_id},
                BACKGROUND_REQUEST_SECONDS,
            )
        except Exception as error:
            raise DriverError(str(error) or type(error).__name__) from error
        return response.get("backgrounded") is True

    async def stop_subagent(self, agent_id: str) -> None:
        await self.call(self.client.stop_task(agent_id))

    async def interrupt(self) -> None:
        self._cancel_permission_questions()
        if self.busy:
            self._interrupted_turn = True
        try:
            await self.call(self.client.interrupt())
        except DriverError:
            self._interrupted_turn = False
            raise

    async def set_model(self, model: str) -> None:
        await self.call(self.client.set_model(model))
        self.config = replace(self.config, model=model)

    async def set_effort(self, effort: str) -> None:
        self.config = replace(self.config, effort=effort)
        await self.resume(self.config.session_id)

    async def answer(self, question_id: str, answers: dict[str, str]) -> None:
        waiting = self.questions.get(question_id)
        if waiting is None or waiting[1].done():
            raise NoQuestion(f"no open question {question_id}")
        event, future = waiting
        if event.get("kind") == "permission":
            question_text = event["questions"][0]["question"]
            option_id, label = shared.permission_choice(question_text, answers)
            self.questions.pop(question_id, None)
            future.set_result(option_id)
            self._close_question(question_id, "answered", answer=label)
            return
        future.set_result(answers)

    def open_questions(self) -> list[dict]:
        return [event for event, _ in self.questions.values()]

    async def can_use_tool(
        self, tool: str, tool_input: dict, permission: _sdk.types.ToolPermissionContext
    ) -> _sdk.PermissionResultAllow | _sdk.PermissionResultDeny:
        """Enforce delegate restrictions or ask interactive users for answers."""
        if not self.policy.interactive:
            allowed, reason = _claude_permission(self.policy, tool, tool_input)
            return (
                _sdk.PermissionResultAllow()
                if allowed
                else _sdk.PermissionResultDeny(message=reason)
            )
        if tool != QUESTION_TOOL:
            return _sdk.PermissionResultAllow()
        event = {
            "type": "question",
            "id": permission.tool_use_id,
            "questions": tool_input["questions"],
        }
        given = await self._ask(event)
        return _sdk.PermissionResultAllow(
            updated_input={**tool_input, "answers": given}
        )

    async def pump(self, client: _sdk.ClaudeSDKClient) -> None:
        """Turn each message of a client into events; if Claude ends while this is the driver's client, emit the end."""
        try:
            async for message in client.receive_messages():
                await self.observe(message)
        finally:
            self._cancel_permission_questions()
            if self.client is client:
                self.emit({"type": "error", "text": "claude ended", "ended": True})

    def _stream_event(self, event: dict) -> None:
        """Route main-thread content starts and deltas."""
        kind = event.get("type")
        if kind in ("message_start", "content_block_start", "content_block_delta"):
            self.finish_startup_input()
        if kind == "content_block_start" and isinstance(
            block := event.get("content_block"), dict
        ):
            match block:
                case {"type": "tool_use", "name": name} if shared.stripped(name):
                    self.set_status(True, "preparing", name.strip())
                case {"type": "text" | "thinking"}:
                    self.set_status(True, "model")
        delta = event.get("delta", {})
        if delta.get("type") in DELTAS:
            self.set_status(True, "model")
            block, field = DELTAS[delta["type"]]
            self._emit_delta(event["index"], delta[field], block)

    async def observe(self, message) -> None:
        """Emit the events of one SDK message."""
        if isinstance(message, _sdk.RateLimitEvent):
            self._emit_rate_limits(
                rate_limit_events(message.rate_limit_info), live=True
            )
        elif isinstance(message, (_sdk.AssistantMessage, _sdk.UserMessage)):
            self._observe_content(message)
        elif not self.policy.interactive:
            if isinstance(message, _sdk.SystemMessage) and message.subtype == "init":
                self._remember_session(
                    message.data.get("session_id") or self.config.session_id,
                    message.data.get("model"),
                )
        elif isinstance(message, _sdk.StreamEvent):
            if self.phase == "idle":
                self.set_status(True, "model")
            if message.parent_tool_use_id is None:
                self._stream_event(message.event)
        elif isinstance(message, _sdk.TaskStartedMessage):
            self.observe_task_started(message)
        elif isinstance(message, _sdk.TaskNotificationMessage):
            await self.observe_task_ended(message.task_id)
        elif isinstance(message, _sdk.TaskUpdatedMessage):
            if message.status in _sdk.TERMINAL_TASK_STATUSES:
                await self.observe_task_ended(message.task_id)
            else:
                self.observe_task_updated(message)
        elif isinstance(message, _sdk.ResultMessage):
            if self._awaiting_result and task_notification_prelude(message):
                return
            self._cancel_permission_questions()
            self._awaiting_result = False
            interrupted, self._interrupted_turn = self._interrupted_turn, False
            self.finish_startup_input(
                (message.result or message.subtype) if message.is_error else None
            )
            if message.is_error and not interrupted:
                self.emit(provider_turn_error(message.result or message.subtype))
            self.set_status(False, "idle")
            if not self.config.handoff:
                shared.background(
                    self.tasks,
                    self.report_usage(message.total_cost_usd, self.usage_generation),
                )

    def observe_user_items(self, items: list[dict]) -> None:
        """Track CronCreate/CronDelete results and clear one-shot crons when their prompt fires."""
        changed = False
        for item in items:
            if item["kind"] == "tool_result" and not item["error"]:
                call = self.tool_uses.get(item["id"])
                if call is None or call["agent"] is not None:
                    continue
                inp = call["input"] if isinstance(call["input"], dict) else {}
                if call["tool"] == "CronCreate":
                    job_id = cron_job_id(item["result"], item["id"])
                    cron_expr = str(inp.get("cron") or "").strip()
                    prompt = str(inp.get("prompt") or "").strip()
                    recurring = bool(inp.get("recurring", True))
                    tag = "recurring" if recurring else "one-shot"
                    schedule = f"{cron_expr} ({tag})" if cron_expr else f"({tag})"
                    self.bg_tasks[job_id] = {
                        "id": job_id,
                        "kind": "cron",
                        "command": prompt or cron_expr or schedule,
                        "waits_for": schedule,
                        "started_at": now(),
                    }
                    if recurring:
                        self.one_shot_crons.pop(job_id, None)
                    else:
                        self.one_shot_crons[job_id] = prompt
                    changed = True
                elif call["tool"] == "CronDelete":
                    job_id = str(inp.get("id") or "").strip()
                    if job_id in self.bg_tasks:
                        self.bg_tasks.pop(job_id, None)
                        self.one_shot_crons.pop(job_id, None)
                        changed = True
            elif (
                item["kind"] == "user" and item["agent"] is None and self.one_shot_crons
            ):
                text = item["text"].strip()
                fired = [
                    job_id
                    for job_id, prompt in self.one_shot_crons.items()
                    if f"[cron:{job_id}" in text or (prompt and text == prompt)
                ]
                for job_id in fired:
                    self.one_shot_crons.pop(job_id, None)
                    if self.bg_tasks.pop(job_id, None) is not None:
                        changed = True
        if changed:
            self.emit_background_tasks()

    def drop_movable(self, tool_use_ids: list[str]) -> None:
        gone = [
            task_id
            for task_id, call in self.movable.items()
            if call["tool_use_id"] in tool_use_ids
        ]
        for task_id in gone:
            del self.movable[task_id]
        if gone:
            self.emit_movable_tools()

    def observe_movable(self, message: _sdk.TaskStartedMessage, data: dict) -> None:
        """Keep a started foreground Bash or Agent task of the main agent as a movable call."""
        if (
            data.get("is_backgrounded") is not False
            or message.task_type not in MOVABLE_TASK_TYPES
            or not message.tool_use_id
        ):
            return
        call = self.tool_uses.get(message.tool_use_id)
        if call is None or call["agent"] is not None:
            return
        self.movable[message.task_id] = {
            "tool_use_id": message.tool_use_id,
            "tool": call["tool"],
            "since": now(),
        }
        self.emit_movable_tools()

    def observe_task_started(self, message: _sdk.TaskStartedMessage) -> None:
        """Register a started subagent or non-ambient background task, and a movable foreground call."""
        data = message.data if isinstance(message.data, dict) else {}
        if data.get("ambient") or message.task_type in AMBIENT_TASK_TYPES:
            return
        self.observe_movable(message, data)
        if message.task_type in SUBAGENT_TASK_TYPES:
            if message.task_id not in self.running_agents:
                self.running_agents.add(message.task_id)
                self.emit_running_subagents()
            return
        call = self.tool_uses.get(message.tool_use_id) if message.tool_use_id else None
        entry = background_task_entry(message, call, now())
        if data.get("is_backgrounded") is False:
            self.foreground_tasks[message.task_id] = entry
            return
        self.bg_tasks[message.task_id] = entry
        self.emit_background_tasks()

    def observe_task_updated(self, message: _sdk.TaskUpdatedMessage) -> None:
        """Promote a backgrounded shell task or update a background task's description."""
        patch = message.patch if isinstance(message.patch, dict) else {}
        if patch.get("is_backgrounded") is True:
            if self.movable.pop(message.task_id, None):
                self.emit_movable_tools()
            if message.task_id in self.foreground_tasks:
                self.bg_tasks[message.task_id] = self.foreground_tasks.pop(
                    message.task_id
                )
                self.emit_background_tasks()
                return
        entry = self.bg_tasks.get(message.task_id)
        desc = patch.get("description")
        if entry is not None and isinstance(desc, str) and desc.strip():
            text = desc.strip()
            if entry["kind"] == "monitor":
                entry["waits_for"] = text
            elif not entry["command"]:
                entry["command"] = text
            self.emit_background_tasks()

    async def observe_task_ended(self, task_id: str) -> None:
        """End a subagent or background task, emitting the running subagents if it was one, and forward any held subagent sends."""
        if task_id in self.running_agents:
            self.running_agents.discard(task_id)
            self.emit_running_subagents()
        if not self.reloading:
            await self.forward_held([task_id])
        self.foreground_tasks.pop(task_id, None)
        if self.movable.pop(task_id, None) is not None:
            self.emit_movable_tools()
        if self.bg_tasks.pop(task_id, None) is not None:
            self.emit_background_tasks()

    def _assistant_blocks(self, message):
        """Translate SDK content once for the live board or delegate transcript."""
        for block in message.content:
            if isinstance(block, _sdk.TextBlock):
                if not self.policy.interactive:
                    self._answer.append(block.text)
                yield shared.text_block("assistant", block.text)
            elif isinstance(block, _sdk.ThinkingBlock):
                if self.policy.interactive and not block.thinking:
                    continue
                record, item = shared.text_block(
                    "assistant", block.thinking, "thinking"
                )
                if not self.policy.interactive:
                    record["signature"] = block.signature
                yield record, item
            elif isinstance(block, _sdk.ToolUseBlock):
                if not self.policy.interactive:
                    self._open_calls[block.id] = None
                    self._record_file(block)
                yield shared.tool_use(block.id, block.name, block.input)

    def _user_blocks(self, message):
        """Keep raw tool results on disk and render their text on the board."""
        if isinstance(message.content, str):
            if self.policy.interactive:
                yield shared.text_block("user", message.content)
            return
        if not self.policy.interactive and not isinstance(message.content, list):
            return
        for block in message.content:
            if self.policy.interactive and isinstance(block, _sdk.TextBlock):
                yield shared.text_block("user", block.text)
            elif isinstance(block, _sdk.ToolResultBlock):
                content = block.content
                if self.policy.interactive:
                    content = result_text(content)
                else:
                    self._open_calls.pop(block.tool_use_id, None)
                yield shared.tool_result(
                    block.tool_use_id, content, bool(block.is_error)
                )

    def _observe_content(self, message) -> None:
        """Route one SDK message to the delegate transcript or live board."""
        assistant = isinstance(message, _sdk.AssistantMessage)
        agent = message.parent_tool_use_id
        blocks = (
            self._assistant_blocks(message) if assistant else self._user_blocks(message)
        )
        if not self.policy.interactive:
            if agent is not None:
                return
            if assistant:
                self._remember_session(
                    message.session_id or self.config.session_id, message.model
                )
            content = [record for record, _ in blocks]
            if assistant:
                self._record(
                    "assistant",
                    {
                        "id": message.message_id or message.uuid or uuid.uuid4().hex,
                        "model": message.model,
                        "content": content,
                        "usage": message.usage or {},
                    },
                )
            elif content:
                self._record("user", {"content": content})
            return
        if assistant and agent is None:
            if message.error is None:
                self.finish_startup_input()
            self.emit({"type": "block_end"})
        ts = now()
        items = [{"ts": ts, "agent": agent, **item} for _, item in blocks]
        if agent is None and (items or self.phase == "preparing"):
            self.set_status(
                True, "tool" if items and items[-1]["kind"] == "tool_use" else "model"
            )
        for item in items:
            if item["kind"] == "tool_use":
                if len(self.tool_uses) >= TOOL_USE_CACHE:
                    self.tool_uses.pop(next(iter(self.tool_uses)))
                self.tool_uses[item["id"]] = {
                    key: item[key] for key in ("tool", "input", "agent")
                }
            self.emit({"type": "message", "message": item})
        if not assistant:
            self.observe_user_items(items)
            self.drop_movable(
                [item["id"] for item in items if item["kind"] == "tool_result"]
            )

    def set_status(self, busy: bool, phase: str, detail: str | None = None) -> None:
        """Emit status when busy, the phase, or its detail changes."""
        if busy and not self.busy:
            self.usage_generation += 1
        super().set_status(busy, phase, detail)

    async def report_usage(
        self, cost_usd: float | None = None, generation: int | None = None
    ) -> None:
        """Report context fill, confirming it for compact only if the turn is still current."""
        client = self.client
        if client is None:
            return
        if generation is None:
            generation = self.usage_generation
        usage = await self.call(client.get_context_usage())
        self._emit_usage(
            context(usage["totalTokens"], usage["rawMaxTokens"]), cost_usd=cost_usd
        )
        if (
            generation == self.usage_generation
            and client is self.client
            and not self.busy
        ):
            self.emit({"type": "compact_context", "used": usage["totalTokens"]})

    @property
    def is_stopping(self) -> bool:
        return self._is_stopping

    def _record(self, kind: str, message: dict, **metadata) -> None:
        """Append one Claude-compatible JSONL record and count its usage."""
        record = shared.transcript_record(kind, now(), message)
        record.update(metadata)
        self._append_delegate_record(record)
        self._usage.add(record)

    def _remember_session(self, session_id: str, model: str | None = None) -> None:
        """Persist the conversation ID and the effective model once known."""
        if model == SYNTHETIC:
            model = None
        changed = session_id != self.native_session_id or (
            model is not None and model != self.model
        )
        self.native_session_id = session_id
        if model is not None:
            self.model = model
        if changed and self._on_session_id is not None:
            self._on_session_id(session_id, self.model)

    def _record_file(self, tool: _sdk.ToolUseBlock) -> None:
        """Remember edited or written paths relative to the delegate workspace."""
        if tool.name not in EDIT_TOOLS:
            return
        path = (
            tool.input.get("file_path")
            or tool.input.get("notebook_path")
            or tool.input.get("path")
        )
        if not isinstance(path, str) or not path:
            return
        with suppress(OSError, ValueError, RuntimeError):
            self._changed_file(Path(self.config.cwd).resolve(), Path(path).expanduser())

    async def _send_pending(
        self, client: _sdk.ClaudeSDKClient, awaiting_answers: set[str]
    ) -> None:
        """Deliver board input FIFO and track its native prompt ID until answered."""
        while self._user_queue:
            send_id, text = self._user_queue[0]
            prompt_id = str(uuid.uuid4())
            await client.query(one_message(text, prompt_id))
            awaiting_answers.add(prompt_id)
            self._take_input()
            self._record("user", {"content": text})
            self._delivered(send_id)

    async def _run(self, prompt: str) -> _sdk.ResultMessage:
        """Submit a delegate prompt and inject board input while awaiting answers."""
        from claude_agent_sdk._internal.message_parser import parse_message

        client = await self._connect()
        await client.query(one_message(prompt, str(uuid.uuid4())))
        self._remember_session(self.config.session_id)
        self._record("user", {"content": prompt})

        # The SDK's public parser drops the prompt UUIDs identifying which inputs a result answered.
        messages = client._query.receive_messages()
        awaiting_answers: set[str] = set()
        next_message = asyncio.create_task(anext(messages))
        input_ready = asyncio.create_task(self._user_wake_event.wait())
        try:
            while True:
                ready, _ = await asyncio.wait(
                    (next_message, input_ready), return_when=asyncio.FIRST_COMPLETED
                )
                if next_message in ready:
                    try:
                        frame = next_message.result()
                    except StopAsyncIteration as error:
                        raise DriverError("claude ended unexpectedly") from error
                    message = parse_message(frame)
                    if not isinstance(message, _sdk.ResultMessage):
                        await self.observe(message)
                    elif not task_notification_prelude(message):
                        self._remember_session(message.session_id)
                        if not message.is_error and (text := message.result):
                            self._record_result_text(text)
                        # Older CLIs without attribution answer all submitted inputs.
                        answered = frame.get("user_message_uuids")
                        if answered is None:
                            awaiting_answers.clear()
                        else:
                            awaiting_answers.difference_update(answered)
                        if message.is_error or not (
                            awaiting_answers or self._user_queue
                        ):
                            self._is_stopping = True
                            return message
                        self._record("system", {}, subtype="delegate_turn_boundary")
                        self._answer.clear()
                    next_message = asyncio.create_task(anext(messages))
                if input_ready in ready:
                    await self._send_pending(client, awaiting_answers)
                    input_ready = asyncio.create_task(self._user_wake_event.wait())
        finally:
            next_message.cancel()
            input_ready.cancel()
            await asyncio.gather(next_message, input_ready, return_exceptions=True)
            await messages.aclose()

    def _record_result_text(self, text: str) -> None:
        """Persist result-only text without counting another model call."""
        if any(part.strip() for part in self._answer):
            return
        self._answer.append(text)
        self._record(
            "assistant",
            {"model": SYNTHETIC, "content": [{"type": "text", "text": text}]},
        )

    async def _report_context(self, client: _sdk.ClaudeSDKClient) -> None:
        """Record context separately from billable API messages."""
        try:
            usage = await asyncio.wait_for(client.get_context_usage(), timeout=1.0)
        except (_sdk.ClaudeSDKError, OSError, TimeoutError):
            return
        model = self.model or usage.get("model")
        if model and model != SYNTHETIC:
            fields = (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
            tokens = dict.fromkeys(fields, 0)
            tokens["context"] = context(usage["totalTokens"], usage["rawMaxTokens"])
            self._record(
                "assistant",
                {
                    "id": uuid.uuid4().hex,
                    "model": model,
                    "content": [],
                    "usage": tokens,
                },
                usageOnly=True,
            )

    async def _disconnect(self, *, interrupt: bool = False) -> None:
        """Interrupt when requested, then close the SDK client once."""
        client, self.client = self.client, None
        if client is None:
            return
        if interrupt:
            with suppress(_sdk.ClaudeSDKError, OSError, TimeoutError):
                await asyncio.wait_for(client.interrupt(), timeout=0.5)
        try:
            await asyncio.wait_for(client.disconnect(), timeout=1.8)
        except (_sdk.ClaudeSDKError, OSError, TimeoutError):
            await self._kill_client_process(client)

    @staticmethod
    async def _kill_client_process(client: _sdk.ClaudeSDKClient) -> None:
        """End this SDK subprocess if the SDK's longer shutdown deadline stalls."""
        process = getattr(getattr(client, "_transport", None), "_process", None)
        if process is not None and process.returncode is None:
            await shared.kill_and_wait(process, 0.25)

    async def stop_run(self) -> None:
        self._is_stopping = True
        self._stop_event.set()
        with suppress(TimeoutError):
            await asyncio.wait_for(self._closed_event.wait(), timeout=2.8)

    async def _run_turn(self, prompt: str, timeout_seconds: float) -> dict:
        """Run one turn and return its outcome, context and token totals."""
        started = time.monotonic()
        work = asyncio.create_task(self._run(prompt))
        stop = asyncio.create_task(self._stop_event.wait())
        status = "failed"
        error = None
        try:
            ready, _ = await asyncio.wait(
                (work, stop),
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._stop_event.is_set():
                status = "stopped"
            elif work not in ready:
                status, error = shared.delegate_timeout(timeout_seconds)
            else:
                result = work.result()
                if result.is_error:
                    error = (
                        result.result
                        or "\n".join(result.errors or ())
                        or result.subtype
                    )
                else:
                    status = "done"
                    await self._report_context(self.client)
        except (_sdk.ClaudeSDKError, DriverError, OSError) as exc:
            error = str(exc) or "claude ended unexpectedly"
        finally:
            self._is_stopping = True
            try:
                connecting = self.client if self._connecting else None
                work.cancel()
                stop.cancel()
                if connecting is not None:
                    await asyncio.wait((work,), timeout=1.8)
                    await self._kill_client_process(connecting)
                await asyncio.gather(work, stop, return_exceptions=True)
                await self._disconnect(interrupt=status in ("stopped", "timeout"))
            finally:
                self._closed_event.set()

        if status != "done" and self._open_calls:
            failures = [
                shared.result_block(call_id, error or "delegate stopped", True)
                for call_id in self._open_calls
            ]
            self._record("user", {"content": failures})
            self._open_calls.clear()
        counts = self._usage.result()
        tokens = shared.delegate_tokens(counts["tokens"])
        reported = self._usage.reported_context or claude_context(
            self._usage.last_usage
        )
        return self._outcome(
            started, status, error, tokens, reported, "\n", cost_usd=counts["cost_usd"]
        )


ClaudeDelegateClient = ClaudeDriver


def task_notification_prelude(message: _sdk.ResultMessage) -> bool:
    """Identify the empty result sent for orphaned tasks when Claude resumes."""
    return (
        message.num_turns == 0
        and not message.is_error
        and isinstance(message.origin, dict)
        and message.origin.get("kind") == "task-notification"
    )


def claude_permission_decision(
    access: str,
    tool_name: str,
    tool_input: dict,
    cwd: str,
    add_dirs: list[str] | tuple[str, ...] = (),
    protected: tuple[str, ...] = (),
) -> tuple[bool, str | None]:
    """Apply the delegate access rules to a Claude tool call."""
    policy = shared.PermissionPolicy(access, cwd, tuple(add_dirs), protected)
    return _claude_permission(policy, tool_name, tool_input)


def _claude_permission(
    policy: shared.PermissionPolicy, tool_name: str, tool_input: dict
) -> tuple[bool, str | None]:
    """Translate SDK tools to the workspace policy's native requests."""
    from flotilla.coordination.delegates import READ_EDIT_ALLOWED_MCP_TOOLS
    from flotilla.coordination.tools import DELEGATE_CONTROL_TOOLS

    access = policy.access
    mcp_name = tool_name.removeprefix("mcp__flotilla__")
    is_flotilla_tool = mcp_name != tool_name
    if tool_name == "AskUserQuestion" or (
        is_flotilla_tool and mcp_name in DELEGATE_CONTROL_TOOLS
    ):
        return False, f"{tool_name} is unavailable to delegates"
    if access == "full" or tool_name in ("Read", "Glob", "Grep", "LS", "ToolSearch"):
        return True, None
    if is_flotilla_tool and (
        mcp_name in READ_EDIT_ALLOWED_MCP_TOOLS
        or (access == "edit" and mcp_name == "request_secret")
    ):
        return True, None
    if tool_name in EDIT_TOOLS:
        if access == "read":
            return False, "file modifications are denied in read mode"
        if not any(
            isinstance(path := tool_input.get(key), str) and path.strip()
            for key in ("file_path", "notebook_path", "path")
        ):
            return False, "a file path is required in edit mode"
        violation = policy.violation(
            {"name": tool_name, "kind": "edit", "rawInput": tool_input}
        )
        return violation is None, violation
    if tool_name == "Bash":
        return policy.decide(
            {"toolCall": {"name": "run_command", "rawInput": tool_input}}
        )
    return False, f"tool '{tool_name}' is not allowed in {access} mode"
