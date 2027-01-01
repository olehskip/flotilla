"""The driver interface: what flotilla runner needs from an agent system, and the events it gets back."""

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, NotRequired, TypedDict
from uuid import uuid4

from flotilla.coordination.alerts import (
    DEFAULT_PERMISSION_OPTIONS,
    resolve_permission_choice,
)
from flotilla.infra.jsonl import file_records
from flotilla.infra.subproc import spawn
from flotilla.lifecycle.agents import EFFORTS
from flotilla.lifecycle.transcripts import (
    Transcript,
    build_session_usage,
    delegate_files,
    update_subagent_transcripts,
)
from flotilla.lifecycle.worktrees import ENV_FIELDS
from flotilla.log import now_ts
from flotilla.usage.usage import UsageCounter, session_result

if TYPE_CHECKING:
    from flotilla.infra.host import Processes
    from flotilla.server import Config

STDIO_LIMIT = 16 * 2**20
# What a hook puts before the user's text when it gives it to a running subagent.
DIRECT_FRAME = (
    "Message from the user, sent to you from the flotilla board while you work: "
)

UPDATED_INSTRUCTIONS = "Updated Flotilla instructions (these supersede any earlier Flotilla contract, role, or tool instructions in this conversation):"

# The features a driver may offer; the board and the page show a feature only when the session's driver has it.
CAPABILITIES = (
    "streaming",
    "peer_input",
    "images",
    "questions",
    "subagents",
    "native_spawn",
    "native_auto_compact",
    "interrupt_subagent",
    "recent_subagents",
    "tasks_cover_reload_work",
    "delegates",
    "interrupt",
    "set_model",
    "set_effort",
    "usage_left",
    "thinking",
    "compaction",
    "compact_clear",
    "snapshots",
    "fork",
    "background_tool",
)


ACCOUNT_HOLD = re.compile(
    r"^\s*(?:your|this|the) account (?:is|has been) (?:(?:currently|temporarily) )?(?:on hold|suspended)"
    r"(?=\s*$|\s*[.!:]|\s+(?:due to|because|until|for)\b)",
    re.IGNORECASE,
)


def provider_turn_error(text: str, *, trusted: bool = True) -> dict:
    """Describe a failed turn and mark explicit account holds from provider responses."""
    event = {"type": "error", "text": text}
    if trusted and ACCOUNT_HOLD.search(text):
        event["provider_account_hold"] = True
    return event


NativeAutoCompactMode = Literal["default", "custom", "off"]
MAX_SAFE_INTEGER = 2**53 - 1


class NativeAutoCompact(TypedDict):
    """The native automatic compaction policy for a driver."""

    mode: NativeAutoCompactMode
    value: NotRequired[int | float]


class NativeAutoCompactOptions(TypedDict):
    """The modes and numeric input supported by a driver."""

    modes: tuple[NativeAutoCompactMode, ...]
    unit: Literal["percent", "tokens"]
    maximum: int
    integer: bool


class NativeRetentionError(ValueError):
    """A native retention setting cannot be read or changed safely."""


def format_delegate_answer_with_status(answer: str, status_note: str) -> str:
    """Append the latest child-wait status note to answer when present."""
    if answer and status_note:
        return f"{answer}\n\n[Latest status: {status_note}]"
    return answer or status_note


def delegate_tokens(usage: dict) -> dict:
    """Combine cache write durations for the delegate result schema."""
    tokens = {key: usage[key] for key in ("input", "output", "cache_read")}
    tokens.update(
        cache_write=usage["cache_write_5m"] + usage["cache_write_1h"],
        total=sum(usage.values()),
    )
    return tokens


def delegate_timeout(seconds: float) -> tuple[str, str]:
    """Report the delegate's configured limit in minutes."""
    return "timeout", f"timed out after {seconds / 60:g} min"


class DriverError(Exception):
    """A command the agent system refused or failed; the message says why."""


class NoQuestion(DriverError):
    """An answer to a question the agent is not waiting on."""


@dataclass
class SessionConfig:
    """Provider launch settings. Handoff runs a tool-free summary on a disposable conversation copy."""

    session_id: str
    cwd: str
    serve_socket: Path
    model: str | None = None
    effort: str | None = None
    append_file: Path | None = None
    role: str = "worker"
    add_dirs: list[str] = field(default_factory=list)
    flotilla_id: str | None = None
    resume: bool = False
    handoff: bool = False
    native_auto_compact: NativeAutoCompact | None = None
    codebase_memory: bool = False

    def read_appendix(self) -> tuple[str | None, str | None]:
        """Read and fingerprint exactly the instructions supplied at launch."""
        if self.append_file is None:
            return None, None
        text = self.append_file.read_text(encoding="utf-8")
        return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PermissionPolicy:
    """Use interactive approvals unless a delegate access mode is selected."""

    access: Literal["full", "edit", "read"] | None = None
    cwd: str = ""
    add_dirs: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()

    @property
    def interactive(self) -> bool:
        """Return whether permission requests can go to the board."""
        return self.access is None

    def decide(self, params: dict) -> tuple[bool, str | None]:
        """Check a native tool request against the delegate workspace."""
        from flotilla.coordination.delegates import permission_decision

        return permission_decision(
            self.access, params, self.cwd, self.add_dirs, self.protected_paths
        )

    def violation(self, update: dict) -> str | None:
        """Check paths reported after tool approval."""
        from flotilla.coordination.delegates import path_violation

        return path_violation(
            self.access,
            str(update.get("name") or ""),
            str(update.get("kind") or ""),
            update.get("rawInput", update.get("args")),
            update.get("locations"),
            self.cwd,
            self.add_dirs,
            self.protected_paths,
        )


class EventSink:
    """Route driver events without overwriting the caller's turn or usage."""

    def __init__(self, emit: Callable[[dict], None], *, delegate: bool = False):
        self._emit = emit
        caller = getattr(emit, "__self__", None)
        self._caller = getattr(caller, "driver", None)
        self.delegate = delegate
        self.context: dict | None = None
        self._probe: asyncio.Task | None = None

    def __call__(self, event: dict) -> None:
        """Keep delegate turn data local and share account limits and delivery receipts."""
        if self.delegate:
            if event["type"] == "usage":
                self.context = event["context"]
            if event["type"] not in ("rate_limit", "subagent_delivered"):
                return
            if "incident_source" in event:
                event = event.copy()
                del event["incident_source"]
        if event["type"] == "rate_limit" and isinstance(self._caller, Driver):
            # The server namespaces bare windows with the caller's provider.
            from flotilla.log import provider_limit

            window = event["rate_limit_type"]
            if provider_limit(self._caller.name, window) != window:
                return
        self._emit(event)

    def finish_batch(self, driver: type["Driver"], cwd: str, status: str) -> None:
        """Coalesce provider refreshes across concurrent delegate batches."""
        probe = driver.DELEGATE_USAGE_PROBE
        if (
            probe
            and status not in ("stopped", "timeout")
            and (self._probe is None or self._probe.done())
        ):
            self._probe = asyncio.create_task(probe(cwd, self))

    async def close(self) -> None:
        """Collect any refresh still running when the caller shuts down."""
        await cancel_task(self._probe)
        self._probe = None


@dataclass(frozen=True)
class Snapshot:
    """Identify a conversation copy and its provider storage for a save or restore."""

    folder: Path
    session_id: str
    agy_home: Path | None = None
    fork: bool = False
    handoff: bool = False

    @property
    def mapping(self) -> Path:
        """Locate the native session mapping."""
        return self.folder / f"{self.session_id}.json"

    @property
    def transcript(self) -> Path:
        """Locate the board transcript."""
        return self.folder / f"{self.session_id}.jsonl"


class Driver(ABC):
    """Run one provider session and emit board events as documented in docs/drivers.md."""

    name = ""
    DISPLAY_NAME: ClassVar[str] = ""
    CLI_HOOKS: ClassVar[dict[str, Callable[[], int]]] = {}
    DEFAULT_MODEL: ClassVar[str | None] = None
    PROCESS_NAMES: ClassVar[tuple[str, ...]] = ()
    LEGACY_TRANSCRIPT: ClassVar[bool] = False
    NATIVE_ID_KEY: ClassVar[str | None] = None
    SNAPSHOT_MARKER: ClassVar[str | None] = None
    RATE_LIMIT_PREFIX: ClassVar[str] = ""
    WEEKLY_RATE_LIMIT_KEYS: ClassVar[tuple[str, ...]] = ()
    DELEGATE_SUPPORTED: ClassVar[bool] = False
    DELEGATE_USAGE_PROBE: ClassVar[
        Callable[[str, Callable[[dict], None]], Awaitable[None]] | None
    ] = None
    CAPABILITIES: ClassVar[dict[str, bool]] = {}
    NATIVE_AUTO_COMPACT: ClassVar[NativeAutoCompactOptions | None] = None
    PROMPT_CACHE_TTL_SECONDS: ClassVar[int | None] = None
    native_spawn_mode: str = "allow"
    NATIVE_SPAWN_DENIAL = "Native subagents are disabled by board policy; use Flotilla's delegate(...) tool instead."
    guardrails_mode: str = "off"

    def __init__(self, emit: Callable[[dict], None], **options):
        """Bind the event stream and optional headless turn before launch."""
        self.emit = EventSink(emit, delegate=bool(options))
        self.policy = PermissionPolicy()
        self.busy, self.phase, self.phase_detail = False, "idle", None
        self._queued_inputs: list[dict] = []
        if options:
            self._init_turn(**options)
        self.startup_input_pending = False
        self.guardrails_mode = "off"

    @classmethod
    def is_detached_machinery_argv(cls, argv: Sequence[str]) -> bool:
        """Identify detached driver daemons that must stay outside session jobs."""
        return False

    @classmethod
    def default_effort(
        cls, claude_config_dir: Path, codex_home: Path | None = None
    ) -> str | None:
        """Return the configured effort for drivers that expose an effort setting."""
        return None

    @classmethod
    def is_weekly(cls, key: str) -> bool:
        """Identify weekly rate-limit windows by their board keys."""
        return key in cls.WEEKLY_RATE_LIMIT_KEYS

    @classmethod
    def limit_matches_model(cls, key: str, model: str | None) -> bool:
        """Return whether the model shares this quota window."""
        return True

    @classmethod
    def resume_metadata(cls, session_id: str, model: str | None) -> dict | None:
        """Return the state file payload needed to resume an imported conversation."""
        return None

    @classmethod
    def memory_folder(cls, claude_home: Path, session_id: str) -> Path | None:
        """Locate the session's project memory if the driver exposes it."""
        return None

    @classmethod
    def registry_entry(
        cls, processes: "Processes", agent_pid: int, registry: dict[int, dict]
    ) -> dict | None:
        """Find the agent in the native process registry when available."""
        return None

    @classmethod
    def delegate_acp_id(cls, native_id: str | None) -> str | None:
        """Return the legacy ACP identifier for delegates that use one."""
        return None

    @classmethod
    def delegate_client(cls, **options):
        """Create a client for a delegate turn."""
        if not cls.DELEGATE_SUPPORTED:
            raise DriverError(f"the {cls.name} driver cannot run as a delegate")
        return cls(**options)

    def _init_turn(
        self,
        *,
        transcript_path: Path,
        role: str,
        policy: PermissionPolicy | None = None,
        cwd: str = "",
        add_dirs: tuple[str, ...] = (),
        access: str | None = None,
        model: str | None,
        system_prompt: str | None,
        run_id: str | None = None,
        serve_socket: Path | None = None,
        caller_id: str | None = None,
        native_session_id: str | None = None,
        on_session_id: Callable[[str, str | None], None] | None = None,
        effort: str | None = None,
        codebase_memory: bool = False,
        worktree_env: dict[str, str] | None = None,
        protected_paths: tuple[str, ...] = (),
    ) -> None:
        """Bind one headless turn to the caller's identity and workspace."""
        self.policy = policy or PermissionPolicy(
            access, cwd, tuple(add_dirs), protected_paths
        )
        if self.policy.interactive or not self.policy.cwd:
            raise DriverError("delegate access and workspace are required")
        self.transcript_path, self.run_id = transcript_path, run_id
        self.system_prompt = system_prompt
        self.worktree_env = worktree_env or {}
        self.native_session_id = native_session_id
        self._on_session_id = on_session_id
        self.model = model
        self.codebase_memory = self.policy.access == "full" and codebase_memory
        self._caller_id, self._serve_socket = caller_id, serve_socket
        self.role, self._effort = role, effort
        self._user_queue: deque[tuple[str, str]] = deque()
        self._user_wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._cancelled_by_stop = False
        self._answer: list[str] = []
        self._files_changed: dict[str, None] = {}

    def _delegate_config(self, session_id: str) -> SessionConfig:
        """Build provider launch settings with the caller's MCP identity."""
        return SessionConfig(
            session_id=session_id,
            cwd=self.policy.cwd,
            serve_socket=self._serve_socket,
            model=self.model,
            role=self.role,
            add_dirs=list(self.policy.add_dirs),
            flotilla_id=self._caller_id,
            resume=self.native_session_id is not None,
            effort=self._effort,
            codebase_memory=self.codebase_memory,
        )

    async def run_turn(self, prompt: str, timeout_seconds: float) -> dict:
        """Normalize cancellation and native failures into delegate outcomes."""
        if self.policy.interactive:
            raise DriverError("run_turn requires a delegate configuration")
        started = time.monotonic()
        try:
            return await self._run_turn(prompt, timeout_seconds)
        except asyncio.CancelledError:
            status, error = "stopped", None
        except Exception as exc:  # noqa: BLE001 - always complete the caller’s batch
            status, error = "failed", str(exc)
        return {
            "status": status,
            "error": error,
            "duration": time.monotonic() - started,
            "native_session_id": self.native_session_id,
        }

    async def _run_turn(self, prompt: str, timeout_seconds: float) -> dict:
        """Run the native headless lifecycle on a supporting driver."""
        raise DriverError(f"the {self.name} driver cannot run as a delegate")

    def enqueue_user_message(self, send_id: str, text: str) -> None:
        """Wake the active turn's input watcher with a board message."""
        self._user_queue.append((send_id, text))
        self._user_wake_event.set()

    def _take_input(self) -> tuple[str, str]:
        """Consume the next delegate input and retire the last wake signal."""
        item = self._user_queue.popleft()
        if not self._user_queue:
            self._user_wake_event.clear()
        return item

    def _set_launch(self, channel: str, appendix: str | None, servers) -> None:
        """Expose launch metadata and the delegate's effective appendix."""
        self.launch = {
            "channel": channel if appendix is not None else "none",
            "mcp": list(servers),
        }
        if not self.policy.interactive:
            self.launch["appendix"] = appendix

    def _delivered(self, send_id: str) -> None:
        """Acknowledge board input only once the provider accepts it."""
        self.emit({"type": "subagent_delivered", "ids": [send_id]})

    def _changed_file(self, cwd: Path, path: str | Path) -> None:
        """Report edits relative to the workspace when possible."""
        target = (cwd / path).resolve()
        name = target.relative_to(cwd) if target.is_relative_to(cwd) else target
        self._files_changed[str(name)] = None

    def _append_delegate_record(self, record: dict) -> None:
        """Create the private transcript directory before appending a delegate record."""
        self.transcript_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        append_record(self.transcript_path, record)

    def _outcome(
        self, started, status, error, tokens, context, separator, **extra
    ) -> dict:
        """Report a completed turn with provider-specific accounting."""
        return dict(
            status=status,
            answer=separator.join(self._answer).strip(),
            tokens=tokens,
            **extra,
            duration=round(time.monotonic() - started, 3),
            files_changed=list(self._files_changed),
            error=error,
            native_session_id=self.native_session_id,
            acp_session_id=self.delegate_acp_id(self.native_session_id),
            model=self.model,
            context=context,
        )

    def _close_question(self, question_id: str, reason: str, **fields) -> None:
        """Publish the outcome after the provider releases a pending question."""
        self.emit(
            {"type": "question_closed", "id": question_id, "reason": reason, **fields}
        )

    def _emit_usage(self, context, **fields):
        """Publish the current context and provider billing fields."""
        self.emit({"type": "usage", "context": context, **fields})

    def _emit_rate_limits(self, events, *, live=False):
        """Distinguish provider notifications from polled limits."""
        for event in events:
            self.emit({**event, "incident_source": "primary"} if live else event)

    def _emit_message(self, kind, ts, **fields):
        """Publish a main-thread transcript item."""
        message = {"kind": kind, **fields, "ts": ts, "agent": None}
        self.emit({"type": "message", "message": message})

    def _emit_delta(self, index: int, text: str, block: str = "text") -> None:
        """Stream part of a text or thinking block to the board."""
        self.emit({"type": "delta", "block": block, "index": index, "text": text})

    def set_status(self, busy: bool, phase: str, detail: str | None = None) -> None:
        """Keep detail only while preparing a tool or retrying a request."""
        clean = stripped(detail) if phase in ("retrying", "preparing") else None
        self._update_status(busy, phase, clean or None)

    def _update_status(self, busy: bool, phase: str, detail: str | None) -> None:
        """Suppress repeated phase updates."""
        if (busy, phase, detail) != (self.busy, self.phase, self.phase_detail):
            self.busy, self.phase, self.phase_detail = busy, phase, detail
            self._emit_status(busy, phase, detail)

    def _emit_status(self, busy: bool, phase: str, detail: str | None) -> None:
        """Publish the current phase and optional explanation."""
        event = {"type": "status", "busy": busy, "phase": phase}
        if detail is not None:
            event["detail"] = detail
        self.emit(event)

    def set_native_spawn(self, mode: str | bool) -> None:
        """Apply the policy to subsequent native spawn calls."""
        if isinstance(mode, bool):
            mode = "allow" if mode else "off"
        self.native_spawn_mode = mode

    def set_guardrails(self, mode: str) -> None:
        """Set the active guardrail mode ("off", "observe", or "ask")."""
        self.guardrails_mode = mode

    def finish_startup_input(self, error: str | None = None) -> None:
        """Report whether the provider accepted the runner's opening prompt."""
        if self.startup_input_pending:
            self.startup_input_pending = False
            self.emit({"type": "startup_input", "error": error})

    def emit_models(
        self,
        catalog: object,
        *,
        id_key: str,
        name_key: str,
        default: object = None,
        default_known: bool = True,
    ) -> None:
        """Publish the driver's usable model choices in provider order."""
        if not isinstance(catalog, list):
            return
        models = {}
        for item in catalog:
            if not isinstance(item, dict) or not stripped(model_id := item.get(id_key)):
                continue
            name = item.get(name_key)
            models.setdefault(model_id, name if stripped(name) else model_id)
        if models:
            choices = [{"id": key, "name": name} for key, name in models.items()]
            selected = (
                default
                if default_known and isinstance(default, str) and default in models
                else None
            )
            event = {"type": "models", "models": choices, "default": selected}
            if not default_known:
                event["default_known"] = False
            self.emit(event)

    @classmethod
    def capabilities(cls) -> dict[str, bool]:
        """Return the driver's flag for each of CAPABILITIES."""
        flags = {name: cls.CAPABILITIES.get(name, False) for name in CAPABILITIES}
        flags["native_auto_compact"] = cls.NATIVE_AUTO_COMPACT is not None
        return flags

    @classmethod
    def native_retention(cls, config: "Config", days: int | None = None) -> dict:
        """Read or update the native retention setting when supported."""
        return {"mode": "manual"}

    @classmethod
    @abstractmethod
    def chat_source(cls, claude_home: Path, session_id: str, state: Path | None = None):
        """Return the reader of the session's chat history, usage and harness data."""

    @abstractmethod
    async def start(self, config: SessionConfig) -> None:
        """Start the session: a new one, or with config.resume the existing config.session_id."""

    async def resume(self, session_ref: str) -> None:
        """Start the agent again on session_ref with the same config (its prompt file read again), interrupting a turn first."""
        await self.stop()
        await self.start(replace(self.config, session_id=session_ref, resume=True))

    @abstractmethod
    async def send(self, text: str, images: list[tuple[str, bytes]]) -> None:
        """Send the user's message, with images as (media type, bytes); while a turn runs it joins that turn."""

    async def send_with_ref(
        self, text: str, images: list[tuple[str, bytes]], ref: str | None
    ) -> None:
        """Send the user's message as send does; ref is its user send id (None for the terminal and the startup prompt)."""
        await self.send(text, images)

    def drain_queued_inputs(self) -> list[dict]:
        """Drop and return unstarted queued inputs so a switch can replay them on the replacement."""
        drained, self._queued_inputs = self._queued_inputs, []
        if drained:
            self._emit_input_queue()
        return drained

    def _input_started(self) -> None:
        """Remove the oldest pending reference when its turn starts."""
        if self._queued_inputs:
            self._queued_inputs.pop(0)
            self._emit_input_queue()

    def _emit_input_queue(self) -> None:
        """Publish the inputs waiting for a turn, oldest first."""
        self.emit({"type": "input_queue", "items": list(self._queued_inputs)})

    @abstractmethod
    async def peer(self, text: str, meta: dict) -> None:
        """Send a peer message (meta with from, kind and id) or a flotilla alert (meta with kind only)."""

    @abstractmethod
    async def interrupt(self) -> None:
        """Interrupt the running turn."""

    @abstractmethod
    async def stop(self) -> None:
        """End the session's agent."""

    async def stop_for_reload(self, interrupt: bool) -> None:
        """End the old agent before a replacement resumes its conversation."""
        if interrupt:
            await self.interrupt()
        await self.stop()

    @abstractmethod
    async def set_model(self, model: str) -> None:
        """Switch the model, for the rest of the session."""

    async def set_effort(self, effort: str) -> None:
        """Switch the effort, for the rest of the session; a driver without the set_effort capability refuses."""
        raise DriverError(f"the {self.name} driver cannot switch effort")

    @abstractmethod
    async def answer(self, question_id: str, answers: dict[str, str]) -> None:
        """Answer the open question question_id ({question text: answer}); NoQuestion if there is none."""

    @abstractmethod
    def open_questions(self) -> list[dict]:
        """Return the question events the agent still waits on."""

    @abstractmethod
    async def subagent_send(self, agent_id: str, text: str, send_id: str) -> str:
        """Pass the user's text on to one of the session's subagents; return "hook" if held for the agent itself, "main" if forwarded through the main agent."""

    async def retry_subagent_send(self, agent_id: str, text: str, send_id: str) -> str:
        """Replay a queued send after reload using the driver's normal delivery path."""
        return await self.subagent_send(agent_id, text, send_id)

    @abstractmethod
    async def stop_subagent(self, agent_id: str) -> None:
        """Stop one of the session's subagents."""

    def running_subagents(self) -> list[str]:
        """Return the ids of the subagents the driver knows to be running; none by default."""
        return []

    def background_tasks(self) -> list[dict]:
        """Return the session's active background tasks (shell, monitor, cron, etc.); none by default."""
        return []

    def reload_work(self) -> int:
        """Return the count of running work that a reload would stop."""
        return len(self.running_subagents()) + len(self.background_tasks())

    async def check_reload_work(self) -> int:
        """Asynchronously check and return the count of work that a reload would stop."""
        return self.reload_work()

    def movable_tools(self) -> list[dict]:
        """Return the main agent's running calls that background_tool can move, each {"tool_use_id", "tool", "since"}, oldest first; none by default."""
        return []

    async def background_tool(self, tool_use_id: str) -> bool:
        """Move the running call tool_use_id to the background; return whether the agent moved it. A driver without the background_tool capability refuses."""
        raise DriverError(
            f"the {self.name} driver cannot move a tool to the background"
        )

    @classmethod
    def main_transcript_path(
        cls, claude_home: Path, session_id: str, state: Path
    ) -> Path | None:
        """Locate the normalized main transcript without opening a live reader."""
        return state / cls.name / f"{session_id}.jsonl"

    @classmethod
    def conversation_dir(
        cls, claude_home: Path, session_id: str, state: Path
    ) -> Path | None:
        """Return the folder holding conversation files to snapshot, or None when nothing can be saved yet."""
        if cls.SNAPSHOT_MARKER is None:
            return None
        folder = state / cls.name
        return (
            folder
            if (folder / f"{session_id}{cls.SNAPSHOT_MARKER}").is_file()
            else None
        )

    @classmethod
    def fork_destination(cls, source: Path, source_cwd: str, child_cwd: str) -> Path:
        """Return the storage folder where a forked child resumes its copy."""
        return source

    @classmethod
    def snapshot_has_history(cls, src: Path, session_id: str) -> bool:
        """Check that the saved transcript contains user input."""
        return any(
            row.get("type") == "user" and not row.get("isMeta")
            for row in file_records(src / f"{session_id}.jsonl")
        )

    @classmethod
    def discard_fork(
        cls, project_dir: Path, session_id: str, agy_home: Path | None = None
    ) -> None:
        """Remove an unlaunched fork using only its owned conversation id."""
        for suffix in (".json", ".jsonl"):
            (project_dir / f"{session_id}{suffix}").unlink(missing_ok=True)
        if (project_dir / session_id).is_dir():
            shutil.rmtree(project_dir / session_id)

    @classmethod
    def save_snapshot(
        cls,
        project_dir: Path,
        session_id: str,
        dest: Path,
        agy_home: Path | None = None,
        *,
        fork: bool = False,
    ) -> tuple[int, str | None]:
        """Copy session_id's conversation from project_dir into dest; return (files copied, runtime version or None)."""
        return cls._save_snapshot(
            Snapshot(project_dir, session_id, agy_home, fork), dest
        )

    @classmethod
    def _save_snapshot(cls, source: Snapshot, dest: Path) -> tuple[int, str | None]:
        """Capture the provider's checkpoint and transcript."""
        raise NotImplementedError

    @classmethod
    def restore_snapshot(
        cls,
        src: Path,
        session_id: str,
        project_dir: Path,
        new_id: str,
        agy_home: Path | None = None,
        *,
        fork: bool = False,
        handoff: bool = False,
    ) -> None:
        """Write restored conversation files for new_id into project_dir without overwriting; clean up on error."""
        cls._restore_snapshot(
            Snapshot(src, session_id, agy_home, fork, handoff), project_dir, new_id
        )

    @classmethod
    def _restore_snapshot(
        cls, source: Snapshot, project_dir: Path, new_id: str
    ) -> None:
        """Recreate the provider's checkpoint under an independent board id."""
        raise NotImplementedError

    @classmethod
    def native_conversation(cls, state: Path, session_id: str) -> str | None:
        """The agent system's own id of the conversation session_id runs, when the driver keeps one apart from session_id; None when unknown."""
        if cls.NATIVE_ID_KEY is None:
            return None
        return native_id(state / cls.name / f"{session_id}.json", cls.NATIVE_ID_KEY)

    @classmethod
    def restore_reuses(
        cls, src: Path, session_id: str, agy_home: Path | None = None
    ) -> str | None:
        """The native conversation id restore_snapshot(src, session_id, ...) would resume as it is, or None when the restore makes a new one."""
        return None


class NormalizedDriver(Driver):
    """Persist completed blocks before publishing their matching board messages."""

    @classmethod
    def chat_source(cls, claude_home: Path, session_id: str, state: Path | None = None):
        """Read board-owned JSONL from the provider's state directory."""
        assert state is not None
        return NormalizedTranscripts(
            cls.main_transcript_path(claude_home, session_id, state),
            state=state if cls.CAPABILITIES.get("delegates") else None,
        )

    def record_blocks(
        self, role: str, content: list[dict], ts: str, item_id: str | None = None
    ) -> None:
        """Assign local IDs to responses when the provider supplies none."""
        fields = {"content": content}
        if role == "assistant":
            fields["id"] = item_id or uuid4().hex
            fields["model"] = self.model
        append_record(self._transcript, transcript_record(role, ts, fields))

    def record_prompt(self, content: list[dict]) -> None:
        """Publish a user message once its text and images are in the transcript."""
        ts = now_ts()
        self.record_blocks("user", content, ts)
        self._emit_message("user", ts, text=content[0].get("text", "") if content else "")

    def _publish(self, block: dict, message: dict, item_id: str | None = None) -> None:
        """Use the same timestamp for the transcript and the live board."""
        ts = now_ts()
        role = "user" if message["kind"] in ("user", "tool_result") else "assistant"
        self.record_blocks(role, [block], ts, item_id)
        self._emit_message(ts=ts, **message)


class NormalizedTranscripts:
    """Read the normalized main and delegate transcripts alongside the persisted thread mapping."""

    def __init__(
        self,
        path: Path | None,
        state: Path | None = None,
        delegates_id: str | None = None,
    ):
        """Keep the reader before the first byte."""
        self.main = Transcript(path, main=True) if path is not None else None
        self.state, self.delegates_id = state, delegates_id
        self.subagents: dict[str, Transcript] = {}
        self.usage = session_result(UsageCounter().result(), [])

    def _update_main(self):
        """Read the board-owned transcript."""
        return self.main.update(None)

    def _update_native_subagents(self, delegate_ids):
        """Allow providers with their own subagent histories to refresh them."""
        return False

    def update(self, harness: Path | None) -> list[tuple[str | None, dict]]:
        """Refresh all readers before computing combined usage."""
        changed, messages = self._update_main()
        delegates = delegate_files(self.state, self.delegates_id)
        sub_changed, sub_messages = update_subagent_transcripts(
            self.subagents, delegates
        )
        native_changed = self._update_native_subagents({key for key, _ in delegates})
        if changed or sub_changed or native_changed:
            usage = self.main.usage if self.main is not None else UsageCounter()
            self.usage = build_session_usage(usage.result(), self.subagents)
        return [(None, message) for message in messages] + sub_messages

    def loads(self) -> list[tuple[str, str]]:
        """Return no harness load records."""
        return []

    def tasks(self) -> list[dict]:
        """Return no task list."""
        return []


def native_id(path: Path, key: str) -> str | None:
    """Read a nonempty native conversation identifier from a saved mapping."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def transcript_record(role: str, ts: str, message: dict) -> dict:
    """Wrap message fields in the board's JSONL envelope."""
    return {"type": role, "timestamp": ts, "message": {"role": role, **message}}


def delegate_environment(
    env: dict, delegate_id: str, worktree_env: dict | None = None
) -> None:
    """Replace inherited worktree labels with the delegate's own checkout and ID."""
    for key in ENV_FIELDS:
        env.pop(key, None)
    env.update(worktree_env or {})
    env["FLOTILLA_DELEGATE"] = delegate_id


def peer_block(text: str, meta: dict) -> str:
    """Return the query for a peer message ({"from", "kind", "id"}) or an alert."""
    if "from" in meta and "id" in meta:
        attrs = f'from="{meta["from"]}" kind="{meta["kind"]}" id="{meta["id"]}"'
        if "reply_required" in meta:
            reply_required = str(meta["reply_required"]).lower()
            attrs += f' reply_required="{reply_required}"'
        return f"<flotilla-peer {attrs}>{text}</flotilla-peer>"
    attrs = f'kind="{meta["kind"]}"'
    if meta.get("from"):
        attrs += f' from="{meta["from"]}"'
    fields = ("id", "occurrence", "state", "status") + {
        "session_start": ("request_id", "name"),
        "peer_graph": ("request_id", "action", "a", "b"),
        "session_control": ("request_id", "action", "name"),
    }.get(meta["kind"], ())
    for key in fields:
        if meta.get(key) is not None:
            attrs += f' {key}="{escape(str(meta[key]))}"'
    if meta.get("level") in ("warning", "critical"):
        attrs += f' level="{meta["level"]}"'
    return f"<flotilla-alert {attrs}>{text}</flotilla-alert>"


def forward_block(agent_id: str, text: str) -> str:
    """Return the query that asks the session to pass the text on to its subagent with SendMessage (the contract says how)."""
    return f'<flotilla-forward to="{agent_id}">{text}</flotilla-forward>'


def acp_board_server(role: str, env: list[dict]) -> dict:
    """Describe the board's stdio server for ACP clients."""
    return {
        "name": "flotilla",
        "command": sys.executable,
        "args": ["-P", "-m", "flotilla", "mcp-tools", "--role", role],
        "env": env,
    }


def prompt_blocks(text: str, images: list[tuple[str, bytes]], image_block=None):
    """Encode attachments once for the transcript and provider-specific prompt."""
    content = [{"type": "text", "text": text}] if text else []
    prompt = content.copy()
    for media_type, data in images:
        encoded = base64.b64encode(data).decode("ascii")
        source = {"type": "base64", "media_type": media_type, "data": encoded}
        content.append({"type": "image", "source": source})
        if image_block:
            prompt.append(image_block(media_type, encoded))
    return (prompt if image_block else content), content


def append_record(path: Path, record: dict, *, ensure_ascii: bool = False) -> None:
    """Append one UTF-8 transcript line."""
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record, ensure_ascii=ensure_ascii) + "\n")


class StdioRpc:
    """Own one newline-delimited RPC connection and its outstanding requests."""

    rpc_header: ClassVar[dict] = {"jsonrpc": "2.0"}

    def _init_rpc(self):
        """Keep request numbers increasing across reconnects."""
        self._proc = None
        self._next_id = 1
        self._pending: dict[object, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()

    async def _launch(self, cmd, cwd, env, limit, *, stderr=None):
        """Give each server a private process group for forced shutdown."""
        self._proc = await spawn(
            cmd,
            stdin=asyncio.subprocess.PIPE,
            stderr=stderr,
            cwd=cwd,
            env=env,
            limit=limit,
            process_group=0,
        )
        return self._proc

    async def _frames(self, proc, *, tolerant=False):
        """Read ACP's noisy stdout or the app-server's strict JSON stream."""
        assert proc.stdout is not None
        async for line in proc.stdout:
            try:
                yield json.loads(
                    line.decode(errors="replace").strip() if tolerant else line
                )
            except json.JSONDecodeError:
                if not tolerant:
                    raise

    async def _send_json(self, message):
        """Serialize writes and never send a queued frame on a replacement process."""
        proc = self._proc
        async with self._write_lock:
            if (
                proc is None
                or proc is not self._proc
                or proc.stdin is None
                or proc.returncode is not None
            ):
                raise DriverError(f"{self.rpc_name} is not running")
            await write_frame(proc.stdin, message, ensure_ascii=not self.rpc_header)

    async def _reply_error(self, req_id, code, message):
        """Return a protocol error using the caller's original request ID."""
        error = {"code": code, "message": message}
        await self._send_json({**self.rpc_header, "id": req_id, "error": error})

    def _alloc_rpc(self) -> tuple[object, asyncio.Future]:
        req_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        return req_id, future

    async def _send_rpc(
        self, req_id: object, future: asyncio.Future, method: str, params: dict
    ) -> None:
        try:
            await self._send_json(
                {**self.rpc_header, "id": req_id, "method": method, "params": params}
            )
        except BaseException as error:
            self._release_rpc(req_id, future)
            if isinstance(error, OSError):
                raise DriverError(str(error)) from error
            raise

    async def _rpc(self, method: str, params: dict, timeout=None) -> dict:
        req_id, future = self._alloc_rpc()
        await self._send_rpc(req_id, future, method, params)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self._release_rpc(req_id, future)

    def _release_rpc(self, req_id, future):
        # A concurrent reader failure may have set an exception during drain.
        self._pending.pop(req_id, None)
        if future.done() and not future.cancelled():
            future.exception()

    def _fail_pending(self, error: DriverError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _close_stdio(self, proc, timeout, *, terminate=False):
        """Close input first, then escalate when the server does not exit."""
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            with suppress(OSError):
                proc.stdin.close()
        if proc.returncode is not None:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except TimeoutError:
            if terminate:
                await terminate_process(proc, timeout, group=True)
            else:
                await kill_and_wait(proc, group=True)
        except asyncio.CancelledError:
            await kill_and_wait(proc, group=True)
            raise


def acp_prompt_blocks(
    text: str, images: list[tuple[str, bytes]]
) -> tuple[list[dict], list[dict]]:
    """Build ACP image blocks and the matching transcript content."""
    return prompt_blocks(
        text if text.strip() else "",
        images,
        lambda mime, data: {"type": "image", "data": data, "mimeType": mime},
    )


def acp_edited_paths(update: dict, cwd: str) -> dict[str, None]:
    """Collect edited paths in encounter order for the delegate outcome."""
    paths = []
    if (
        update.get("name") in ("write_file", "edit_file")
        or update.get("kind") == "edit"
    ):
        args = update.get("rawInput") or update.get("args")
        if isinstance(args, dict):
            keys = (
                "TargetFile",
                "target_file",
                "AbsolutePath",
                "Path",
                "path",
                "file_path",
            )
            for key in keys:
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


class AcpResponseError(DriverError):
    """A failure supplied by the ACP server in a JSON-RPC response."""


class AcpTransport(StdioRpc):
    """Route ACP notifications, permission requests and session control."""

    NATIVE_ID_KEY = "acp_session_id"
    STOP_TIMEOUT = 3.0
    CLOSE_TIMEOUT = 2.0

    @classmethod
    def resume_metadata(cls, session_id: str, model: str | None) -> dict:
        """Save the conversation and model for a native resume."""
        return {cls.NATIVE_ID_KEY: session_id, "model": model}

    @classmethod
    def delegate_acp_id(cls, native_id: str | None) -> str | None:
        """Expose the native conversation ID to delegate follow-ups."""
        return native_id

    async def _stop_hook_server(self):
        """Close a provider's optional hook listener."""

    def __init__(self, settings=None) -> None:
        self.acp_settings = settings or AcpTransport
        self._init_rpc()
        self._exited_proc = self._acp_session_id = None
        self._open_permissions = {}
        self._reader_task = self._stderr_task = None
        self._stderr_lines: deque[str] = deque(maxlen=20)
        self._stopping = False

    async def _spawn_stdio(
        self, cmd: list[str], cwd: str, env: dict[str, str] | None = None
    ) -> asyncio.subprocess.Process:
        try:
            proc = await self._launch(
                cmd, cwd, env, STDIO_LIMIT, stderr=asyncio.subprocess.PIPE
            )
        except OSError as error:
            raise DriverError(str(error)) from error
        self._exited_proc = None
        self._reader_task = asyncio.create_task(self._reader_loop(proc))
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
        return proc

    async def _notify(self, method: str, params: dict) -> None:
        try:
            await self._send_json(
                {"jsonrpc": "2.0", "method": method, "params": params}
            )
        except OSError as error:
            raise DriverError(str(error)) from error

    async def _reply_result(self, req_id, result: dict) -> None:
        with suppress(DriverError, OSError):
            await self._send_json({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _open_permission(
        self, req_id, call_id, tool, text, options, *, qid=None, spawn=False
    ):
        """Keep the original ACP options until the board answers or the turn closes."""
        qid = qid or uuid4().hex
        event = permission_event(qid, tool, call_id, text, now_ts(), options)
        self._open_permissions[qid] = {
            "req_id": req_id,
            "spawn": spawn,
            "event": event,
            "options": options,
        }
        self.emit(event)

    def open_questions(self):
        """Return unanswered tool requests in delivery order."""
        return [dict(entry["event"]) for entry in self._open_permissions.values()]

    def _take_permissions(self):
        """Detach a batch before the first asynchronous cancellation."""
        pending, self._open_permissions = self._open_permissions, {}
        return pending.items()

    async def _cancel_open_permissions(self):
        """Cancel unanswered requests on the wire and the board."""
        for qid, entry in self._take_permissions():
            await self._reply_result(entry["req_id"], acp_choice())
            self._close_question(qid, "cancelled")

    async def _answer_permission(self, qid, answers, *, strict=False, invalid=None):
        """Consume the prompt only after validating the native option."""
        entry = self._open_permissions.get(qid)
        if entry is None:
            raise NoQuestion(f"no open question {qid}")
        text = entry["event"]["questions"][0]["question"]
        option, label = permission_choice(
            text, answers, entry["options"], invalid=invalid
        )
        del self._open_permissions[qid]
        try:
            await self._send_json(
                {"jsonrpc": "2.0", "id": entry["req_id"], "result": acp_choice(option)}
            )
        except (OSError, DriverError) as error:
            if strict:
                self._close_question(qid, "cancelled")
                raise DriverError(str(error)) from error
        self._close_question(qid, "answered", answer=label)

    async def _on_server_request(self, req_id, method: str, params) -> None:
        """Route permission requests to the provider's validation and policy."""
        if method == "session/request_permission":
            await self._request_permission(req_id, params)
        else:
            await self._reply_method_not_found(req_id, method)

    async def _reply_method_not_found(self, req_id, method):
        """Reject unknown ACP methods and malformed permission requests."""
        with suppress(DriverError, OSError):
            await self._reply_error(req_id, -32601, f"Method not found: {method}")

    def _handle_notification(self, method: str, params) -> None:
        """Decode ACP session updates after applying the provider's replay rules."""
        if method != "session/update" or not isinstance(params, dict):
            return
        update = params.get("update")
        if not isinstance(update, dict) or not self._accept_update(params):
            return
        kind = self._update_kind(update)
        match kind:
            case "agent_message_chunk" | "agent_thought_chunk":
                content = update.get("content")
                if isinstance(content, dict) and content.get("type") == "text":
                    chunk = content.get("text")
                    if isinstance(chunk, str) and chunk:
                        self._receive_chunk(kind, chunk)
            case "tool_call" | "tool_call_update":
                call_id = update.get("toolCallId")
                if isinstance(call_id, str) and call_id:
                    self._handle_tool_update(update, call_id, kind)

    async def _handle_unexpected_exit(
        self, proc: asyncio.subprocess.Process, detail: str
    ) -> None:
        self._proc, self._exited_proc = None, proc
        self._on_disconnect(detail)
        await self._stop_hook_server()
        await terminate_process(proc, self.acp_settings.STOP_TIMEOUT, group=True)

    def _on_disconnect(self, detail):
        """Let the client retire outstanding work before hook and process cleanup."""

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        with suppress(Exception):
            while raw := await proc.stderr.readline():
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_lines.append(line)

    def _dispatch_frame(self, msg):
        if not isinstance(msg, dict):
            return
        if "id" in msg and ("result" in msg or "error" in msg):
            future = self._pending.pop(msg["id"], None)
            if future is None or future.done():
                return
            if "error" in msg:
                error = msg["error"]
                detail = error.get("message") if isinstance(error, dict) else None
                future.set_exception(AcpResponseError(detail or str(error)))
            else:
                future.set_result(msg["result"])
        elif "method" in msg:
            method, params = msg["method"], msg.get("params")
            if "id" in msg:
                asyncio.create_task(self._on_server_request(msg["id"], method, params))
            else:
                self._handle_notification(method, params)

    async def _reader_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            async for msg in self._frames(proc, tolerant=True):
                self._dispatch_frame(msg)
        except Exception as error:  # noqa: BLE001 - fail every pending RPC on a reader failure
            detail = str(error)
            self._fail_pending(DriverError(detail))
        else:
            if self._stopping or self._proc is not proc:
                return
            self._fail_pending(DriverError(self.exit_error))
            detail = self._stderr_lines[-1] if self._stderr_lines else self.exit_detail
        if not self._stopping and self._proc is proc:
            await self._handle_unexpected_exit(proc, detail)

    def _session_alive(self):
        """Check that the current ACP session can receive control requests."""
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._acp_session_id is not None
        )

    async def _cancel_prompt(self):
        """Cancel the active ACP prompt without closing its conversation."""
        await self._notify("session/cancel", {"sessionId": self._acp_session_id})

    async def _prompt_text(self, session_id: str, text: str) -> dict:
        """Send a single text block to an ACP session."""
        prompt = [{"type": "text", "text": text}]
        return await self._rpc(
            "session/prompt", {"sessionId": session_id, "prompt": prompt}
        )

    async def _close_session(self, *, before_close=None):
        if self._session_alive():
            if before_close is not None:
                await before_close()
            with suppress(DriverError, TimeoutError, OSError):
                await asyncio.wait_for(
                    self._rpc("session/close", {"sessionId": self._acp_session_id}),
                    self.acp_settings.CLOSE_TIMEOUT,
                )

    async def _close_acp_process(self, *, close_session: bool = True) -> None:
        if close_session:
            await self._close_session()
        proc = self._proc or self._exited_proc
        self._proc = self._exited_proc = self._acp_session_id = None
        self._fail_pending(DriverError(f"{self.rpc_name} stopped"))
        await self._close_stdio(proc, self.acp_settings.STOP_TIMEOUT, terminate=True)
        await cancel_task(self._reader_task)
        await cancel_task(self._stderr_task)
        self._reader_task = self._stderr_task = None
        await self._stop_hook_server()


async def terminate_process(proc, timeout, *, group=False):
    """Allow a child to shut down before forcing it to exit."""
    if proc.returncode is not None and not group:
        return
    with suppress(ProcessLookupError):
        if group:
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except TimeoutError:
        pass
    finally:
        # The group may outlive its leader if a worker ignores SIGTERM.
        if group or proc.returncode is None:
            await kill_and_wait(proc, group=group)


async def write_frame(stdin, message: dict, *, ensure_ascii: bool = True) -> None:
    """Send one newline-delimited protocol frame under the caller's lock."""
    stdin.write((json.dumps(message, ensure_ascii=ensure_ascii) + "\n").encode())
    await stdin.drain()


async def kill_and_wait(process, timeout: float | None = None, *, group=False) -> None:
    """Reap an owned child after graceful shutdown fails."""
    with suppress(ProcessLookupError):
        if group:
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    if timeout is None:
        await process.wait()
    else:
        with suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout)


def configured_effort(data: object, key: str, default: str) -> str:
    """Use only supported effort settings."""
    value = data.get(key) if isinstance(data, dict) else None
    return value if value in EFFORTS else default


def permission_event(
    qid, tool, call_id, text, ts, options=DEFAULT_PERMISSION_OPTIONS
) -> dict:
    """Build the board prompt with the native option identifiers intact."""
    choices = [
        {"label": label, "optionId": option_id, "kind": kind}
        for label, option_id, kind in options
    ]
    question = {
        "question": text,
        "header": "Permission",
        "multiSelect": False,
        "allowOther": False,
        "options": choices,
    }
    return {
        "type": "question",
        "id": qid,
        "kind": "permission",
        "tool_use_id": call_id,
        "tool": tool,
        "ts": ts,
        "questions": [question],
    }


def acp_choice(option_id=None):
    """Reply with the native option id or cancel the ACP request."""
    if option_id is None:
        return {"outcome": {"outcome": "cancelled"}}
    return {"outcome": {"outcome": "selected", "optionId": option_id}}


def permission_choice(
    text: str,
    answers: dict[str, str],
    options=DEFAULT_PERMISSION_OPTIONS,
    *,
    invalid=None,
) -> tuple[str, str]:
    """Accept an answer by prompt or a single unambiguous choice."""
    value = answers
    if isinstance(answers, dict) and (text in answers or len(answers) == 1):
        value = answers[text] if text in answers else next(iter(answers.values()))
        if (resolved := resolve_permission_choice(options, value)) is not None:
            return resolved
    if invalid:
        raise DriverError(invalid)
    labels = ", ".join(label for label, _, _ in options)
    raise DriverError(
        f"invalid permission choice: {value!r}; expected one of: {labels}"
    )


def guardrail_label(result: dict) -> str:
    """Describe a guardrail that requires confirmation."""
    rule = str(result.get("rule") or "guardrail")
    reason = str(result.get("reason") or "Guardrail check requires approval")
    return f"Guardrail ({rule}): {reason}"


def reserve_id(
    seen: set[str], preferred: str | None, prefix: str, sequence: int, pending=()
) -> tuple[str, int]:
    """Reserve a stable question ID, using a numbered fallback on collision."""
    candidate = preferred
    while candidate is None or candidate in seen or candidate in pending:
        sequence += 1
        candidate = f"{prefix}{sequence}"
    seen.add(candidate)
    return candidate, sequence


def stripped(value: object) -> str:
    """Normalize an optional string field from a provider."""
    return value.strip() if isinstance(value, str) else ""


def background(tasks: set[asyncio.Task], coroutine) -> None:
    """Keep a background operation alive until completion."""
    task = asyncio.create_task(coroutine)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def cancel_task(task: asyncio.Task | None) -> None:
    """Cancel an owned task and collect its result."""
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def text_block(role: str, text: str, block: str = "text") -> tuple[dict, dict]:
    """Pair a text or thinking block with its board message."""
    kind = "thinking" if block == "thinking" else role
    return {"type": block, block: text}, {"kind": kind, "text": text}


def tool_use(call_id, name, arguments) -> tuple[dict, dict]:
    """Pair a provider tool block with its board message."""
    block = {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
    return block, {"kind": "tool_use", "id": call_id, "tool": name, "input": arguments}


def result_block(call_id, output, failed) -> dict:
    """Encode a tool result for a normalized transcript."""
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": output,
        "is_error": failed,
    }


def tool_result(call_id, output, failed) -> tuple[dict, dict]:
    """Pair a provider tool result with its board message."""
    block = result_block(call_id, output, failed)
    return block, {
        "kind": "tool_result",
        "id": call_id,
        "result": output,
        "error": failed,
    }


async def wait_events(*events, future=None, timeout=None):
    """Wait for the first signal, cleaning up owned waiters but leaving the RPC alive."""
    waiters = [asyncio.create_task(event.wait()) for event in events]
    try:
        watched = waiters if future is None else [*waiters, future]
        await asyncio.wait(
            watched, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
