"""Drive a Codex thread through the app-server's stdio protocol."""

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from flotilla.drivers import base as shared
from flotilla.drivers.base import (
    MAX_SAFE_INTEGER,
    DriverError,
    NativeAutoCompactOptions,
    NoQuestion,
    NormalizedDriver,
    SessionConfig,
    provider_turn_error,
)
from flotilla.drivers.codex_usage import TOTAL_FIELDS, ThreadUsage, quota_events
from flotilla.infra.persistence import atomic_write
from flotilla.lifecycle import codebase_memory
from flotilla.log import format_ts, now_ts
from flotilla.safety.guardrails import request_guardrail_check

RPC_SECONDS = 20
EXIT_SECONDS = 3
STDIO_LIMIT = shared.STDIO_LIMIT
DEFAULT_REASONING_SUMMARY = "detailed"
ERROR_DETAIL_CHARS = 200
TOOL_ITEMS = ("commandExecution", "fileChange", "mcpToolCall")
MAIN_ITEMS = frozenset(
    (*TOOL_ITEMS, "userMessage", "agentMessage", "reasoning", "contextCompaction")
)
SANDBOX_MODES = {
    "dangerFullAccess": "danger-full-access",
    "readOnly": "read-only",
    "workspaceWrite": "workspace-write",
}

logger = logging.getLogger(__name__)


def _session_start_hook_command() -> str:
    """Return the constant Codex SessionStart hook command string."""
    return f"{shlex.quote(sys.executable)} -P -m flotilla codex-session-start-hook"


def _session_start_hook() -> int:
    """Emit Codex SessionStart additionalContext on resume/fork and record the prompt ack."""
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("source") not in ("resume", "fork"):
        return 0
    prompt_file = os.environ.get("FLOTILLA_CODEX_PROMPT_FILE")
    if not prompt_file:
        return 0
    try:
        raw_text = Path(prompt_file).read_text(encoding="utf-8")
    except OSError:
        return 0
    if not raw_text.strip():
        return 0
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    ack_file = os.environ.get("FLOTILLA_CODEX_PROMPT_ACK")
    if ack_file:
        ack_path = Path(ack_file)
        with suppress(OSError):
            ack_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(ack_path, digest)
    output = {
        "hookEventName": "SessionStart",
        "additionalContext": f"{shared.UPDATED_INSTRUCTIONS}\n\n{raw_text}",
    }
    print(json.dumps({"hookSpecificOutput": output}, ensure_ascii=False))
    return 0


class RpcError(DriverError):
    """JSON-RPC error returned by Codex app-server."""

    def __init__(
        self,
        method: str,
        rpc_message: str,
        code: int | None = None,
        data: object = None,
    ) -> None:
        super().__init__(f"Codex {method}: {rpc_message}")
        self.method, self.code = method, code
        self.rpc_message, self.data = rpc_message, data


GUARD_PY_RE = re.compile(r"""(?:^|[\s/"'])guard\.py(?=$|[\s"';&|])""")
GUARD_DENY_RE = re.compile(r"""(?:^|\s)--deny(?=$|[\s;&|"'])""")


def _list_field(data: object, key: str) -> list:
    """Read an optional provider array without losing its original indices."""
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, list) else []


def codex_guard_deny_hook_keys(codex_home: Path | None = None) -> list[str]:
    """Return Codex hook keys in $CODEX_HOME/hooks.json matching PreToolUse guard.py --deny commands."""
    home = Path(
        codex_home
        if codex_home is not None
        else os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    ).expanduser()
    hooks_path = Path(os.path.abspath(home / "hooks.json"))
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return []
    keys = []
    for group_idx, group in enumerate(_list_field(data["hooks"], "PreToolUse")):
        for hook_idx, hook in enumerate(_list_field(group, "hooks")):
            if isinstance(hook, dict) and hook.get("type") == "command":
                cmd = hook.get("command")
                if (
                    isinstance(cmd, str)
                    and GUARD_PY_RE.search(cmd)
                    and GUARD_DENY_RE.search(cmd)
                ):
                    keys.append(f"{hooks_path}:pre_tool_use:{group_idx}:{hook_idx}")
    return keys


def codex_disable_hooks_args(keys: Sequence[str]) -> list[str]:
    """Return ['-c', 'hooks.state = {...}'] disabling the given hook keys, or [] if empty."""
    unique = list(dict.fromkeys(key for key in keys if isinstance(key, str) and key))
    if not unique:
        return []
    entries = ", ".join(
        f"{json.dumps(key, ensure_ascii=False)} = {{enabled = false}}" for key in unique
    )
    return ["-c", f"hooks.state = {{{entries}}}"]


def _one_line(value: object) -> str:
    """Collapse whitespace and newlines in a string value into a single line."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def _error_http_code(info: object) -> int | None:
    """Extract an integer httpStatusCode from codexErrorInfo or a nested variant dict."""
    if not isinstance(info, dict):
        return None
    for value in (info, *info.values()):
        code = value.get("httpStatusCode") if isinstance(value, dict) else None
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


def _error_info_label(info: object) -> str:
    """Return a concise label from codexErrorInfo (string or first non-empty dict key)."""
    if isinstance(info, str):
        return _one_line(info)
    if isinstance(info, dict):
        return next((label for key in info if (label := _one_line(key))), "")
    return ""


def format_error_detail(
    error: object, max_chars: int = ERROR_DETAIL_CHARS, *, fallback: str = "retrying"
) -> str:
    """Format a Codex TurnError dict into a single-line string of at most max_chars."""
    text = ""
    http_code: int | None = None
    if isinstance(error, dict):
        message = _one_line(error.get("message"))
        details = _one_line(error.get("additionalDetails"))
        info = error.get("codexErrorInfo")
        http_code = _error_http_code(info)
        text = message or _error_info_label(info)
        if details:
            if not text:
                text = details
            elif details not in text:
                text = f"{text}: {details}"
    elif isinstance(error, str):
        text = _one_line(error)
    if not text:
        text = _one_line(fallback)
    if http_code is not None and str(http_code) not in text:
        text = f"{text} (HTTP {http_code})" if text else f"HTTP {http_code}"
    return text[: max(0, max_chars)].rstrip()


def _contains_token(value: object, token: str) -> bool:
    """Return whether token appears case-insensitively in a string or nested JSON structure."""
    if isinstance(value, str):
        return token in value.lower()
    if isinstance(value, dict):
        return any(
            token in str(key).lower() or _contains_token(item, token)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_token(item, token) for item in value)
    return False


def _is_non_steerable(error: RpcError) -> bool:
    """Return whether a turn/steer JSON-RPC error means the active turn cannot be steered."""
    if error.code == -32601:
        return True
    msg = error.rpc_message.lower()
    return (
        "activeturnnotsteerable" in msg
        or "cannot steer" in msg
        or "not steerable" in msg
        or _contains_token(error.data, "activeturnnotsteerable")
    )


def _is_turn_race(error: RpcError) -> bool:
    """Return whether a turn/steer JSON-RPC error means the active turn ended or changed."""
    msg = error.rpc_message.lower()
    return any(
        phrase in msg
        for phrase in (
            "no active turn",
            "expected active turn",
            "expected turn",
            "turn mismatch",
            "expectedturnid",
            "does not match",
        )
    )


def _normalize_user_input_questions(raw_questions: object) -> list[dict]:
    """Normalize Codex item/tool/requestUserInput questions into canonical flotilla question dicts."""
    if not isinstance(raw_questions, list):
        return []
    seen_ids: set[str] = set()
    normalized: list[dict] = []
    for raw in raw_questions:
        if not isinstance(raw, dict):
            continue
        raw_id, text = raw.get("id"), shared.stripped(raw.get("question"))
        if not shared.stripped(raw_id) or not text or raw_id in seen_ids:
            continue
        seen_ids.add(raw_id)
        header = shared.stripped(raw.get("header"))
        options, used_labels = [], set()
        for opt in _list_field(raw, "options"):
            if not isinstance(opt, dict) or not (
                base := shared.stripped(opt.get("label"))
            ):
                continue
            label, suffix = base, 2
            while label in used_labels:
                label = f"{base} ({suffix})"
                suffix += 1
            used_labels.add(label)
            option = {"label": label}
            if description := shared.stripped(opt.get("description")):
                option["description"] = description
            options.append(option)
        item = {
            "id": raw_id,
            "question": text,
            "multiSelect": False,
            "allowOther": not options or bool(raw.get("isOther")),
            "options": options,
        }
        if header:
            item["header"] = header
        if raw.get("isSecret") is True:
            item["isSecret"] = True
        normalized.append(item)
    counts = Counter(item["question"] for item in normalized)
    single_texts = {text for text, count in counts.items() if count == 1}
    used_texts: set[str] = set()
    for item in normalized:
        text = item["question"]
        if counts[text] > 1 or text in used_texts:
            base = f"{text} ({item['id']})"
            text, suffix = base, 2
            while text in used_texts or text in single_texts:
                text = f"{base} #{suffix}"
                suffix += 1
        used_texts.add(text)
        item["question"] = text
    return normalized


def _resolve_user_input_answers(
    questions: list[dict], answers: object
) -> dict[str, str]:
    """Validate and resolve user answers for normalized requestUserInput questions by Codex sub-question id."""
    if not isinstance(answers, dict):
        raise DriverError("answers must be a mapping")
    resolved: dict[str, str] = {}
    for question in questions:
        q_id, q_text = question["id"], question["question"]
        if q_text in answers:
            raw_val: object = answers[q_text]
        elif q_id in answers:
            raw_val = answers[q_id]
        elif len(questions) == 1 and len(answers) == 1:
            raw_val = next(iter(answers.values()))
        else:
            raise DriverError(f"missing answer for question {q_id!r}")
        if not (val := shared.stripped(raw_val)):
            raise DriverError(f"empty answer for question {q_id!r}")
        labels = [opt["label"] for opt in question["options"]]
        chosen = val
        if labels and val not in labels:
            matches = [label for label in labels if label.lower() == val.lower()]
            if len(matches) == 1:
                chosen = matches[0]
            elif not question["allowOther"]:
                indexed = {str(index): label for index, label in enumerate(labels, 1)}
                if val not in indexed:
                    raise DriverError(
                        f"invalid choice {val!r} for {q_id!r}; expected one of: {', '.join(labels)}"
                    )
                chosen = indexed[val]
        resolved[q_id] = chosen
    return resolved


def tool_details(item: dict) -> tuple[str, dict]:
    """Return the board label and input of a Codex tool item."""
    if item["type"] == "commandExecution":
        return "Bash", {"command": item["command"], "cwd": item.get("cwd")}
    if item["type"] == "fileChange":
        return "Edit", {"changes": item["changes"]}
    return f"mcp__{item['server']}__{item['tool']}", item.get("arguments") or {}


def tool_outcome(item: dict) -> tuple[str, bool]:
    """Return a readable result and whether the native tool failed."""
    status = item.get("status")
    error = status != "completed"
    if item["type"] == "commandExecution":
        code = item.get("exitCode")
        error = error or code not in (None, 0)
        return item.get("aggregatedOutput") or f"Command {status}", error
    if item["type"] == "fileChange":
        return f"File changes {status}", error
    if detail := item.get("error"):
        return detail["message"], True
    result = item.get("result") or {}
    content = result.get("content", [])
    if content and all(part.get("type") == "text" for part in content):
        return "\n".join(part["text"] for part in content), error
    return json.dumps(result, ensure_ascii=False), error


CodexTranscripts = shared.NormalizedTranscripts


@dataclass
class Turn:
    """Track the active turn and the text items being streamed."""

    done: asyncio.Future[dict]
    started: asyncio.Event = field(default_factory=asyncio.Event)
    id: str | None = None
    context_used: int | None = None
    compact_started: str | None = None
    streams: dict[str, tuple[str, list[str]]] = field(default_factory=dict)
    dropped_streams: set[str] = field(default_factory=set)
    completed: set[str] = field(default_factory=set)
    tools: set[str] = field(default_factory=set)
    index: int = 0
    steerable: bool = True
    error_text: str | None = None
    reasoning_parts: dict[str, int] = field(default_factory=dict)
    guardrail_approval: bool = False
    file_changes: dict[str, list[dict]] = field(default_factory=dict)
    approved_file_changes: set[str] = field(default_factory=set)

    @property
    def can_steer(self) -> bool:
        """Accept more input until interrupted, rejected, or completed."""
        return self.steerable and not self.done.done()


class CodexDriver(NormalizedDriver, shared.StdioRpc):
    """Run queued text turns against one Codex app-server thread."""

    name = "codex"
    SNAPSHOT_MARKER = ".json"
    NATIVE_ID_KEY = "thread_id"
    DISPLAY_NAME = "Codex"
    CLI_HOOKS: ClassVar[dict[str, Callable[[], int]]] = {
        "codex-session-start-hook": _session_start_hook
    }
    PROCESS_NAMES = ("codex",)
    RATE_LIMIT_PREFIX = "codex_"
    WEEKLY_RATE_LIMIT_KEYS = ("codex_seven_day",)
    DELEGATE_SUPPORTED = True
    PROMPT_CACHE_TTL_SECONDS: ClassVar[int | None] = 300
    NATIVE_AUTO_COMPACT: ClassVar[NativeAutoCompactOptions] = {
        "modes": ("default", "custom"),
        "unit": "tokens",
        "maximum": MAX_SAFE_INTEGER,
        "integer": True,
    }
    CAPABILITIES: ClassVar[dict[str, bool]] = dict.fromkeys(
        (
            "streaming",
            "peer_input",
            "questions",
            "native_spawn",
            "delegates",
            "interrupt",
            "thinking",
            "compaction",
            "compact_clear",
            "images",
            "set_model",
            "set_effort",
            "snapshots",
            "fork",
            "usage_left",
        ),
        True,
    )

    @classmethod
    def is_detached_machinery_argv(cls, argv: Sequence[str]) -> bool:
        """Identify detached driver daemons that must stay outside session jobs."""
        return (
            len(argv) >= 3
            and os.path.basename(argv[0]) == "codex"
            and argv[1] == "app-server"
            and argv[2] == "daemon"
        )

    @classmethod
    def default_effort(
        cls, claude_config_dir: Path, codex_home: Path | None = None
    ) -> str:
        if codex_home is None:
            codex_home = Path(
                os.environ.get("CODEX_HOME") or Path.home() / ".codex"
            ).expanduser()
        try:
            with (codex_home / "config.toml").open("rb") as file:
                data = tomllib.load(file)
        except (OSError, ValueError):
            data = None
        return shared.configured_effort(data, "model_reasoning_effort", "medium")

    def __init__(self, emit: Callable[[dict], None], **options):
        super().__init__(emit, **options)
        self.config: SessionConfig
        self._init_rpc()
        self.reader: asyncio.Task | None = None
        self.worker: asyncio.Task | None = None
        self.quota_probe: asyncio.Task | None = None
        self.model_probe: asyncio.Task | None = None
        self.thread_id: str | None = None
        self.thread_usage: ThreadUsage
        self.last_turn_id: str | None = None
        self.last_turn_end: int | None = None
        self.append_sha256: str | None = None
        self._pending_append_sha256: str | None = None
        self.start_permissions: dict = {}
        if self.policy.interactive:
            self.model = self.name
        self.reasoning_effort: str | None = None
        self.queue: asyncio.Queue[tuple[list[dict], list[dict]]] = asyncio.Queue()
        self.turn: Turn | None = None
        self.compacted_turn: str | None = None
        self.stopping = False
        self._send_lock = asyncio.Lock()
        self._open_requests: dict[str, dict] = {}
        self._request_ids: dict[tuple[type, object], str] = {}
        self._seen_question_ids: set[str] = set()
        self._question_seq = 0
        self._cancel_tasks: set[asyncio.Task] = set()
        self._steering = 0
        self._deferred_compact: tuple[int | None] | None = None
        self.mcp_startup: asyncio.Future[str | None] | None = None
        self._guardrail_policy_active = self._guard_hook_disabled = (
            self._reconnecting
        ) = False
        self._approval_tasks: dict[tuple[type, object], asyncio.Task] = {}
        self._spawn_disabled = False
        self._observe_tasks: set[asyncio.Task] = set()
        self._permission_seq = 0
        if not self.policy.interactive:
            self.config = self._delegate_config(self.run_id)
            self.model = self.model or self.name
            self.cwd = Path(self.policy.cwd).resolve()
            self._configure_sandbox()

    def _configure_sandbox(self) -> None:
        """Map delegate access to the app-server sandbox."""
        kind = {
            "full": "dangerFullAccess",
            "edit": "workspaceWrite",
            "read": "readOnly",
        }[self.policy.access]
        self.sandbox = {"type": kind}
        if kind == "workspaceWrite":
            self.sandbox["writableRoots"] = list(
                dict.fromkeys(
                    str(Path(path).resolve())
                    for path in [self.policy.cwd, *self.policy.add_dirs]
                )
            )

        self._turn_task: asyncio.Task | None = None
        self._closed = asyncio.Event()

    @property
    def is_stopping(self) -> bool:
        return self.stopping or (self._turn_task is not None and self._turn_task.done())

    @classmethod
    def _save_snapshot(
        cls, source: shared.Snapshot, dest: Path
    ) -> tuple[int, str | None]:
        mapping, transcript = source.mapping, source.transcript
        if source.fork:
            return cls._save_fork_snapshot(mapping, transcript, dest)
        shutil.copyfile(mapping, dest / mapping.name)
        if transcript.is_file():
            shutil.copyfile(transcript, dest / transcript.name)
        return (2 if transcript.is_file() else 1), None

    @classmethod
    def _save_fork_snapshot(
        cls, mapping: Path, transcript: Path, dest: Path
    ) -> tuple[int, str | None]:
        """Capture a checkpoint and copy only its append-only transcript prefix."""
        from flotilla.control import Refused

        try:
            checkpoint = json.loads(mapping.read_bytes())
            turn_id = checkpoint["last_turn_id"]
            end = checkpoint.get("last_turn_end")
        except (ValueError, KeyError, TypeError) as error:
            raise OSError(f"invalid Codex snapshot: {error}") from error
        if not turn_id:
            (dest / mapping.name).write_text(json.dumps(checkpoint))
            return 1, None
        if end is None:
            raise Refused(
                "Codex checkpoint has no matching transcript boundary. "
                "Reload the source, or Resume it if stopped, to start a runner with current code. "
                "Complete a turn before forking."
            )
        with transcript.open("rb") as source:
            if (
                type(end) is not int
                or not 0 <= end <= os.fstat(source.fileno()).st_size
            ):
                raise OSError("invalid Codex checkpoint transcript boundary")
            remaining = end
            with (dest / transcript.name).open("wb") as target:
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise OSError("Codex transcript shortened while staging a fork")
                    target.write(chunk)
                    remaining -= len(chunk)
        (dest / mapping.name).write_text(json.dumps(checkpoint))
        return 2, None

    @classmethod
    def snapshot_has_history(cls, src: Path, session_id: str) -> bool:
        try:
            snapshot = json.loads((src / f"{session_id}.json").read_text())
            return bool(snapshot["last_turn_id"])
        except (ValueError, KeyError, TypeError) as error:
            raise OSError(f"invalid Codex snapshot: {error}") from error

    @classmethod
    def _restore_snapshot(
        cls, source: shared.Snapshot, project_dir: Path, new_id: str
    ) -> None:
        try:
            snapshot = json.loads(source.mapping.read_text())
            thread_id = snapshot["thread_id"]
            last_turn_id = snapshot["last_turn_id"]
            if not isinstance(thread_id, str) or not thread_id:
                raise ValueError("missing native thread ID")
        except (ValueError, TypeError, KeyError) as error:
            raise OSError(f"invalid Codex snapshot: {error}") from error
        source_chat = source.transcript
        target_chat = project_dir / f"{new_id}.jsonl"
        target_mapping = project_dir / f"{new_id}.json"
        created = []
        try:
            with target_chat.open("xb") as chat:
                created.append(target_chat)
                if source_chat.is_file():
                    with source_chat.open("rb") as transcript:
                        shutil.copyfileobj(transcript, chat)
            with target_mapping.open("x") as mapping:
                created.append(target_mapping)
                if last_turn_id:
                    data = {"fork_from": thread_id, "last_turn_id": last_turn_id}
                    if "last_turn_end" in snapshot:
                        data["last_turn_end"] = snapshot["last_turn_end"]
                else:
                    data = {
                        "restore_empty": True,
                        "permissions": snapshot.get("permissions", {}),
                    }
                json.dump(data, mapping)
        except OSError:
            for path in created:
                path.unlink(missing_ok=True)
            raise

    def state_path(self, suffix: str) -> Path:
        if not self.policy.interactive:
            return self.transcript_path.with_suffix(suffix)
        return (
            self.config.serve_socket.parent
            / "codex"
            / f"{self.config.session_id}{suffix}"
        )

    def save_mapping(self) -> None:
        """Persist the native thread, latest completed turn and applied prompt hash."""
        state = self.state_path(".json")
        mapping = {
            "thread_id": self.thread_id,
            "last_turn_id": self.last_turn_id,
            "last_turn_end": self.last_turn_end,
            "permissions": self.start_permissions,
            "append_sha256": self.append_sha256,
        }
        atomic_write(state, json.dumps(mapping), create_mode=0o666)

    def _consume_prompt_ack(self) -> None:
        """Advance append_sha256 once the SessionStart hook acknowledges the pending prompt."""
        pending = self._pending_append_sha256
        if pending is None:
            return
        ack_path = self.state_path(".prompt-ack")
        try:
            acked = ack_path.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if acked == pending:
            self.append_sha256 = pending
            self._pending_append_sha256 = None
            ack_path.unlink(missing_ok=True)

    async def _ensure_session_start_hook_trusted(self, config: SessionConfig) -> None:
        """Trust Flotilla's constant sessionFlags SessionStart hook via config/batchWrite if needed."""
        expected_command = _session_start_hook_command()
        try:
            listing = await self.rpc("hooks/list", {"cwd": config.cwd})
        except RpcError as error:
            logger.warning(
                "Codex hooks/list failed; continuing without trusting SessionStart hook: %s",
                error,
            )
            return
        edits = []
        for entry in _list_field(listing, "data"):
            for hook in _list_field(entry, "hooks"):
                if not isinstance(hook, dict) or hook.get("trustStatus") == "trusted":
                    continue
                if (hook.get("source"), hook.get("eventName"), hook.get("command")) != (
                    "sessionFlags",
                    "sessionStart",
                    expected_command,
                ):
                    continue
                key, digest = hook.get("key"), hook.get("currentHash")
                if isinstance(key, str) and key and isinstance(digest, str) and digest:
                    edits.append(
                        {
                            "keyPath": f"hooks.state.{json.dumps(key)}.trusted_hash",
                            "value": digest,
                            "mergeStrategy": "upsert",
                        }
                    )
        if not edits:
            return
        try:
            await self.rpc("config/batchWrite", {"edits": edits})
        except RpcError as error:
            logger.warning(
                "Codex config/batchWrite failed; continuing without trusting SessionStart hook: %s",
                error,
            )

    async def _open_thread(
        self,
        params: dict,
        thread_id: str | None,
        appendix: str | None,
        *,
        fork_from: str | None = None,
    ) -> dict:
        """Apply launch instructions and verify the identity returned by app-server."""
        if appendix is not None:
            params["developerInstructions"] = appendix
        model = self.config.model
        if model or (not self.policy.interactive and model is not None):
            params["model"] = model
        if thread_id is not None:
            params["threadId"] = thread_id
        if fork_from:
            if self.last_turn_id:
                params["lastTurnId"] = self.last_turn_id
            response = await self.rpc("thread/fork", params)
            if response["thread"]["id"] == fork_from:
                raise DriverError("Codex fork returned the snapshot's original thread")
        elif thread_id is not None:
            response = await self.rpc("thread/resume", params)
            if response["thread"]["id"] != thread_id:
                raise DriverError("Codex resumed a different thread")
        else:
            response = await self.rpc("thread/start", params)
        return response

    async def start(self, config: SessionConfig) -> None:
        self.config = config
        self.stopping = False
        self._deferred_compact = None
        self._guardrail_policy_active = self._guard_hook_disabled = False
        self.start_permissions = {}
        self.append_sha256 = self._pending_append_sha256 = None
        self.thread_usage = ThreadUsage(self.state_path(".jsonl"))
        state = self.state_path(".json")
        state.parent.mkdir(parents=True, exist_ok=True)
        try:
            mapping = (
                json.loads(state.read_text())
                if config.resume and state.exists()
                else {}
            )
            fork_from = mapping.get("fork_from")
            thread_id = None
            if config.resume and not mapping.get("restore_empty"):
                thread_id = fork_from or mapping.get("thread_id", config.session_id)
            self.last_turn_id, self.last_turn_end = (
                mapping.get("last_turn_id"),
                mapping.get("last_turn_end"),
            )
            digest = mapping.get("append_sha256")
            saved_sha = digest if isinstance(digest, str) and digest else None
            append_text, current_sha = config.read_appendix()
            ack_path = self.state_path(".prompt-ack")
            need_hook = False
            if thread_id is not None and not config.handoff and current_sha is not None:
                if ack_path.is_file():
                    with suppress(OSError):
                        saved_sha = (
                            ack_path.read_text(encoding="utf-8").strip() or saved_sha
                        )
                        ack_path.unlink(missing_ok=True)
                need_hook = current_sha != saved_sha
                if need_hook:
                    self._pending_append_sha256 = current_sha
                    ack_path.unlink(missing_ok=True)
            self.append_sha256 = (
                saved_sha if thread_id is not None or config.handoff else current_sha
            )
            hook = (
                (config.append_file, ack_path)
                if need_hook and config.append_file is not None
                else None
            )
            await self.connect_app_server(config, session_start_hook=hook)
            if need_hook:
                await self._ensure_session_start_hook_trusted(config)
            params = {"cwd": config.cwd}
            if mapping.get("restore_empty"):
                params.update(mapping["permissions"])
            elif not config.resume or mapping:
                # Preserve native permissions only on the first takeover of an unmapped CLI thread.
                params.update(approvalPolicy="never", sandbox="danger-full-access")
            if config.handoff:
                settings = await self.rpc("config/read", {"cwd": config.cwd})
                servers = settings["config"].get("mcp_servers") or {}
                params.update(
                    approvalPolicy="never",
                    sandbox="read-only",
                    ephemeral=True,
                    excludeTurns=True,
                    config={
                        "mcp_servers": {name: {"enabled": False} for name in servers}
                    },
                )
            response = await self._open_thread(
                params, thread_id or None, append_text, fork_from=fork_from
            )
            self._set_launch(
                "developerInstructions",
                params.get("developerInstructions"),
                self.launch_mcp,
            )
            thread = response["thread"]
            self.thread_id = thread["id"]
            self.model = response.get("model") or config.model or self.name
            self.reasoning_effort = config.effort or response.get("reasoningEffort")
            self.start_permissions = {
                key: mode
                for key, mode in (
                    ("approvalPolicy", response.get("approvalPolicy")),
                    (
                        "sandbox",
                        SANDBOX_MODES.get((response.get("sandbox") or {}).get("type")),
                    ),
                )
                if mode is not None
            }
            if thread_id and not fork_from:
                turns = thread.get("turns", [])
                transcript = self.state_path(".jsonl")
                if turns and self.last_turn_id != turns[-1]["id"]:
                    self.last_turn_id = turns[-1]["id"]
                    self.last_turn_end = None
                if not transcript.exists():
                    self.backfill(turns)
                    if transcript.exists():
                        self.last_turn_end = transcript.stat().st_size
                elif self.last_turn_end is None:
                    self.last_turn_end = transcript.stat().st_size
            elif not fork_from:
                # Naming forces Codex to persist the thread before the first user turn.
                await self.rpc(
                    "thread/name/set",
                    {
                        "threadId": self.thread_id,
                        "name": os.environ.get("FLOTILLA_NAME") or "flotilla",
                    },
                )
            if not config.handoff:
                await self.wait_for_mcp()
            self.save_mapping()
            self.record_settings()
        except (Exception, asyncio.CancelledError) as error:
            await self.stop()
            if isinstance(error, (DriverError, asyncio.CancelledError)):
                raise
            raise DriverError(f"could not start Codex: {error}") from error
        self.worker = asyncio.create_task(self.run_turns())
        if not config.handoff:
            self.emit(
                {"type": "compact_context", "used": self.thread_usage.context_used}
            )
            self.quota_probe = asyncio.create_task(self.read_quotas())
            self.model_probe = asyncio.create_task(self.read_models())

    async def connect_app_server(
        self,
        config: SessionConfig,
        *,
        delegate_id: str | None = None,
        worktree_env: dict[str, str] | None = None,
        session_start_hook: tuple[Path, Path] | None = None,
    ) -> None:
        """Launch and initialize the app-server with the board MCP identity."""
        self.mcp_startup = asyncio.get_running_loop().create_future()
        env = {**os.environ, "FLOTILLA_HOME": str(config.serve_socket.parent.parent)}
        env.pop("FLOTILLA_CODEX_PROMPT_FILE", None)
        env.pop("FLOTILLA_CODEX_PROMPT_ACK", None)
        if config.flotilla_id is not None:
            env["FLOTILLA_ID"] = config.flotilla_id
        env_vars = ["FLOTILLA_HOME", "FLOTILLA_ID"]
        if delegate_id is not None:
            shared.delegate_environment(env, delegate_id, worktree_env)
            env_vars.append("FLOTILLA_DELEGATE")
        mcp_config = {
            "command": sys.executable,
            "args": ["-P", "-m", "flotilla", "mcp-tools", "--role", config.role],
            "env_vars": env_vars,
            "default_tools_approval_mode": "approve",
        }
        args = [
            arg
            for key, value in mcp_config.items()
            for arg in (
                "-c",
                f"mcp_servers.flotilla.{key}={json.dumps(value, ensure_ascii=False)}",
            )
        ]
        if config.handoff:
            disabled = "shell_tool hooks apps plugins skill_mcp_dependency_install multi_agent multi_agent_v2 browser_use computer_use goals"
            args = [
                arg for feature in disabled.split() for arg in ("--disable", feature)
            ]
            args += ["-c", 'web_search="disabled"']
        # Codex has no per-spawn approval hook, so "ask" must fail closed.
        self._spawn_disabled = self.native_spawn_mode != "allow"
        if self._spawn_disabled and not config.handoff:
            args += [
                "-c",
                "features.multi_agent=false",
                "-c",
                "features.multi_agent_v2=false",
            ]
        self.launch_mcp = [] if config.handoff else ["flotilla"]
        self._memory_command = codebase_memory.resolve_command(config)
        if cbm_cmd := self._memory_command:
            args += codebase_memory.codex_mcp_args(cbm_cmd, env=env)
            self.launch_mcp.append(codebase_memory.SERVER_NAME)
        policy = config.native_auto_compact
        if not config.handoff and policy is not None and policy["mode"] == "custom":
            args += ["-c", f"model_auto_compact_token_limit={policy['value']}"]
        if not config.handoff and session_start_hook is not None:
            prompt_file, ack_path = session_start_hook
            env["FLOTILLA_CODEX_PROMPT_FILE"] = str(prompt_file)
            env["FLOTILLA_CODEX_PROMPT_ACK"] = str(ack_path)
            hook_cmd = _session_start_hook_command()
            args += [
                "-c",
                (
                    'hooks.SessionStart=[{matcher="resume|fork", '
                    f'hooks=[{{type="command", command={json.dumps(hook_cmd, ensure_ascii=False)}, '
                    "additionalContextLimit=100000}]}]"
                ),
            ]
        self._guard_hook_disabled = False
        if not config.handoff and delegate_id is None and self.guardrails_mode == "ask":
            disable_args = codex_disable_hooks_args(codex_guard_deny_hook_keys())
            if disable_args:
                args += disable_args
                self._guard_hook_disabled = True
        await self._launch(["codex", "app-server", *args], config.cwd, env, STDIO_LIMIT)
        self.reader = asyncio.create_task(self.read())
        await self.rpc(
            "initialize",
            {"clientInfo": {"name": "flotilla", "title": "Flotilla", "version": "1"}},
        )
        await self.write({"method": "initialized"})

    async def wait_for_mcp(self) -> None:
        """Wait for the flotilla MCP server to become ready."""
        assert self.mcp_startup is not None
        try:
            error = await asyncio.wait_for(self.mcp_startup, RPC_SECONDS)
        except TimeoutError as error:
            raise DriverError(
                "Codex timed out starting the flotilla MCP server"
            ) from error
        if error:
            raise DriverError(error)

    async def read_models(self) -> None:
        """Read the app-server model catalog without delaying runner startup."""
        models = []
        params = {"limit": 100}
        seen_cursors = set()
        try:
            async with asyncio.timeout(2):
                while True:
                    page = await self.rpc("model/list", params)
                    if not isinstance(page, dict) or not isinstance(
                        page.get("data"), list
                    ):
                        return
                    models.extend(
                        {**item, "model": item.get("model") or item.get("id")}
                        for item in page["data"]
                        if isinstance(item, dict) and not item.get("hidden")
                    )
                    cursor = page.get("nextCursor")
                    if not isinstance(cursor, str) or not cursor:
                        break
                    if cursor in seen_cursors:
                        return
                    seen_cursors.add(cursor)
                    params["cursor"] = cursor
        except (DriverError, TimeoutError):
            return
        default = next(
            (item["model"] for item in models if item.get("isDefault") is True), None
        )
        self.emit_models(
            models, id_key="model", name_key="displayName", default=default
        )

    async def read_quotas(self) -> None:
        """Read plan limits without delaying runner startup."""
        try:
            result = await self.rpc("account/rateLimits/read", {})
        except DriverError:
            return
        snapshots = result.get("rateLimitsByLimitId") or {}
        self.report_quotas(snapshots.get("codex") or result["rateLimits"])

    def report_quotas(self, snapshot: dict, *, live: bool = False) -> None:
        self._emit_rate_limits(quota_events(snapshot), live=live)

    async def resume(self, session_ref: str) -> None:
        await self._cancel_open_requests()
        if self.turn is not None:
            await self.interrupt()
        await super().resume(session_ref)

    def _enqueue(
        self, parts: list[dict], content: list[dict], kind: str, ref: str | None
    ) -> None:
        """Append an input to the turn queue and emit input_queue without clobbering active phase."""
        self._deferred_compact = None
        self.queue.put_nowait((parts, content))
        self._queued_inputs.append({"kind": kind, "ref": ref})
        self._emit_input_queue()
        if not self.busy:
            self.set_status(True, "model")

    async def _steer(self, turn: Turn, parts: list[dict], content: list[dict]) -> bool:
        """Record accepted input and let the caller queue turn-race fallbacks."""
        try:
            await self.rpc(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": turn.id,
                    "input": parts,
                },
            )
        except RpcError as error:
            if _is_non_steerable(error):
                turn.steerable = False
            elif not _is_turn_race(error):
                raise
            elif not self.policy.interactive:
                turn.steerable = False
            return False
        if not self.policy.interactive:
            self._take_input()
        self.record_prompt(content)
        self.thread_usage.advance_segment()
        return True

    def _require_worker(self) -> None:
        """Reject sends if the worker exited while waiting for the lock or turn."""
        if self.worker is None or self.worker.done():
            raise DriverError("Codex is not running")

    async def send(
        self,
        text: str,
        images: list[tuple[str, bytes]],
        *,
        kind: str = "user",
        ref: str | None = None,
    ) -> None:
        self._require_worker()
        if not (text or images):
            return
        parts, content = shared.prompt_blocks(
            text,
            images,
            lambda mime, data: {"type": "image", "url": f"data:{mime};base64,{data}"},
        )
        async with self._send_lock:
            self._require_worker()
            turn = self.turn
            if (
                self.config.handoff
                or not self.queue.empty()
                or turn is None
                or not turn.can_steer
            ):
                self._enqueue(parts, content, kind, ref)
                return
            self._steering += 1
            try:
                await turn.started.wait()
                self._require_worker()
                if (
                    self.turn is turn
                    and turn.id
                    and turn.can_steer
                    and self.queue.empty()
                    and await self._steer(turn, parts, content)
                ):
                    return
                self._enqueue(parts, content, kind, ref)
            finally:
                self._steering -= 1
                if not self._steering and self.turn is None and self.queue.empty():
                    if self._deferred_compact is not None:
                        (used,) = self._deferred_compact
                        self._deferred_compact = None
                        self.emit({"type": "compact_context", "used": used})
                    self.set_status(False, "idle")

    async def send_with_ref(
        self, text: str, images: list[tuple[str, bytes]], ref: str | None
    ) -> None:
        await self.send(text, images, kind="user", ref=ref)

    async def peer(self, text: str, meta: dict) -> None:
        is_peer = "from" in meta and "id" in meta
        kind = "peer" if is_peer else "alert"
        ref = meta["id"] if is_peer else None
        await self.send(shared.peer_block(text, meta), [], kind=kind, ref=ref)

    def drain_queued_inputs(self) -> list[dict]:
        while not self.queue.empty():
            with suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
        return super().drain_queued_inputs()

    async def interrupt(self) -> None:
        await self._cancel_open_requests()
        turn = self.turn
        if turn is None:
            return
        turn.steerable = False
        await turn.started.wait()
        if turn.id and not turn.done.done():
            await self.rpc(
                "turn/interrupt", {"threadId": self.thread_id, "turnId": turn.id}
            )

    async def stop(self) -> None:
        self.stopping = True
        await self._cancel_open_requests()
        await asyncio.gather(*self._cancel_tasks, return_exceptions=True)
        for task in list(self._observe_tasks):
            task.cancel()
        if self._observe_tasks:
            await asyncio.gather(*self._observe_tasks, return_exceptions=True)
            self._observe_tasks.clear()
        await shared.cancel_task(self.model_probe)
        self.model_probe = None
        await shared.cancel_task(self.quota_probe)
        self.quota_probe = None
        await shared.cancel_task(self.worker)
        self.worker = None
        await self.close_app_server()
        self.turn = self.thread_id = self._deferred_compact = None
        self._guard_hook_disabled = False
        self.queue = asyncio.Queue()
        super().drain_queued_inputs()
        self.set_status(False, "idle")

    async def close_app_server(self, timeout: float = EXIT_SECONDS) -> None:
        """Close the owned app-server and reap its reader."""
        proc, self._proc = self._proc, None
        reader, self.reader = self.reader, None
        await self._close_stdio(proc, timeout)
        if reader is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(reader, return_exceptions=True), timeout
                )

    async def set_model(self, model: str) -> None:
        self.config = replace(self.config, model=model)

    async def set_effort(self, effort: str) -> None:
        self.config = replace(self.config, effort=effort)

    def _allocate_qid(self, tool_use_id: str | None, req_id: object) -> str:
        """Assign a unique question id for an interactive server request."""
        preferred, prefix = tool_use_id, f"{tool_use_id}:q:"
        if tool_use_id is None:
            raw = (
                str(req_id).strip()
                if req_id is not None and not isinstance(req_id, bool)
                else ""
            )
            preferred, prefix = (f"q_{raw}" if raw else None), "q_"
        qid, self._question_seq = shared.reserve_id(
            self._seen_question_ids, preferred, prefix, self._question_seq
        )
        return qid

    def _clear_open_requests(self) -> list[object]:
        """Cancel approval checks, close open prompts and return their wire IDs."""
        for task in self._approval_tasks.values():
            task.cancel()
        self._approval_tasks.clear()
        pending = list(self._open_requests.items())
        self._open_requests.clear()
        self._request_ids.clear()
        for qid, _ in pending:
            self._close_question(qid, "cancelled")
        return [entry["req_id"] for _, entry in pending]

    async def _reply_cancelled(self, request_ids: list[object]) -> None:
        """Reply with cancellation for prompts still open when the driver closed them."""
        if self.proc is None or self.proc.returncode is not None:
            return
        for req_id in request_ids:
            with suppress(DriverError):
                await self._reply_error(req_id, -32000, "Cancelled")

    async def _cancel_open_requests(self) -> None:
        """Close open prompts and send cancellation replies while the child is alive."""
        await self._reply_cancelled(self._clear_open_requests())

    def _schedule_cancel_open_requests(self) -> None:
        """Close prompts at turn completion and send their replies asynchronously."""
        request_ids = self._clear_open_requests()
        if request_ids:
            shared.background(self._cancel_tasks, self._reply_cancelled(request_ids))

    def _resolve_server_request(self, req_id: object) -> None:
        """Drop a pending server request resolved by Codex and emit question_closed(cancelled)."""
        req_key = (type(req_id), req_id)
        task = self._approval_tasks.pop(req_key, None)
        if task is not None:
            task.cancel()
        qid = self._request_ids.pop(req_key, None)
        if qid is None:
            return
        self._open_requests.pop(qid)
        self._close_question(qid, "cancelled")

    async def _handle_server_request(
        self, req_id: object, method: str, params: object
    ) -> None:
        """Dispatch interactive app-server requests or send an unsupported response."""
        if (
            self.native_spawn_mode != "allow"
            and method.endswith("/requestApproval")
            and (
                "spawn_agent" in method.split("/")
                or isinstance(params, dict)
                and any(
                    params.get(key) == "spawn_agent"
                    for key in ("tool", "toolName", "name")
                )
            )
        ):
            await self._reply_error(req_id, -32000, self.NATIVE_SPAWN_DENIAL)
            return
        approval = method in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        )
        if not approval and method != "item/tool/requestUserInput":
            await self._reply_error(req_id, -32601, "Unsupported by flotilla")
            return
        if self.stopping:
            await self._reply_error(req_id, -32000, "Cancelled")
            return
        req_key = (type(req_id), req_id)
        if req_key in self._request_ids or req_key in self._approval_tasks:
            return
        if approval:
            self._dispatch_approval_request(req_id, method, params)
            return
        eligible = (
            not self.config.handoff
            and isinstance(params, dict)
            and params.get("threadId") == self.thread_id
        )
        questions = (
            _normalize_user_input_questions(params.get("questions")) if eligible else []
        )
        if not questions:
            await self._reply_error(req_id, -32601, "Unsupported by flotilla")
            return
        if self.turn is not None:
            self._clear_retrying(self.turn)
        tool_use_id = shared.stripped(params.get("itemId")) or None
        qid = self._allocate_qid(tool_use_id, req_id)
        event = {
            "type": "question",
            "id": qid,
            "kind": "question",
            "tool_use_id": tool_use_id,
            "tool": None,
            "ts": now_ts(),
            "questions": questions,
        }
        self._register_open_request(req_id, event)

    def _register_open_request(self, req_id: object, event: dict) -> None:
        """Save an open prompt with its original JSON-RPC request id."""
        qid = event["id"]
        req_key = (type(req_id), req_id)
        self._open_requests[qid] = {
            "kind": event["kind"],
            "req_id": req_id,
            "req_key": req_key,
            "event": event,
        }
        self._request_ids[req_key] = qid
        self.emit(event)

    def _open_permission_prompt(
        self, req_id: object, tool: str, tool_use_id: str | None, question_text: str
    ) -> None:
        """Register and emit one canonical permission question event for req_id."""
        qid, self._permission_seq = shared.reserve_id(
            self._seen_question_ids, None, "codex_perm_", self._permission_seq
        )
        event = shared.permission_event(qid, tool, tool_use_id, question_text, now_ts())
        self._register_open_request(req_id, event)

    def _dispatch_approval_request(
        self, req_id: object, method: str, params: object
    ) -> None:
        """Handle a Codex approval server request asynchronously without blocking read()."""
        payload = params if isinstance(params, dict) else {}
        req_key = (type(req_id), req_id)
        turn = self.turn
        if method == "item/fileChange/requestApproval" and turn is not None:
            raw_item_id = payload.get("itemId")
            if isinstance(raw_item_id, str) and raw_item_id:
                turn.approved_file_changes.add(raw_item_id)
        task = asyncio.create_task(
            self._handle_approval_request(req_id, method, payload, turn)
        )
        self._approval_tasks[req_key] = task
        task.add_done_callback(
            lambda done, key=req_key: (
                self._approval_tasks.pop(key, None)
                if self._approval_tasks.get(key) is done
                else None
            )
        )

    async def _handle_approval_request(
        self, req_id: object, method: str, params: dict, turn: Turn | None
    ) -> None:
        """Evaluate a Codex commandExecution or fileChange approval request and reply or prompt."""
        flotilla_unrestricted = (
            not self.config.handoff
            and self.start_permissions.get("approvalPolicy") == "never"
            and self.start_permissions.get("sandbox") == "danger-full-access"
        )
        req_thread = params.get("threadId")
        is_subagent_thread = (
            isinstance(req_thread, str)
            and bool(req_thread)
            and self.thread_id is not None
            and req_thread != self.thread_id
        )
        guardrail_turn = turn is not None and turn.guardrail_approval
        use_guardrails = guardrail_turn or (
            (turn is None or is_subagent_thread)
            and (self._guardrail_policy_active or flotilla_unrestricted)
        )
        if self.guardrails_mode == "off" and (guardrail_turn or flotilla_unrestricted):
            with suppress(DriverError):
                await self.write({"id": req_id, "result": {"decision": "accept"}})
            return

        item_id = params.get("itemId")
        tool_use_id = item_id if isinstance(item_id, str) and item_id else None
        if method == "item/commandExecution/requestApproval":
            tool = "Bash"
            raw_cmd = params.get("command")
            cmd = (
                shlex.join(str(part) for part in raw_cmd)
                if isinstance(raw_cmd, list)
                else raw_cmd
            )
            if not isinstance(cmd, str):
                cmd = ""
            raw_cwd = params.get("cwd")
            req_cwd = (
                raw_cwd
                if isinstance(raw_cwd, str) and raw_cwd.strip()
                else self.config.cwd
            )
            tool_input: dict = {"command": cmd, "cwd": req_cwd}
            detail = (
                _one_line(cmd)
                or _one_line(params.get("reason"))
                or _one_line(params.get("kind"))
                or "command"
            )
        else:
            tool = "Edit"
            changes = (
                turn.file_changes.get(tool_use_id)
                if turn is not None and tool_use_id is not None
                else None
            )
            if not changes and isinstance(params.get("changes"), list):
                changes = params["changes"]
            grant_root = params.get("grantRoot")
            tool_input = {}
            if changes:
                tool_input["changes"] = changes
            if isinstance(grant_root, str) and grant_root.strip():
                tool_input["grantRoot"] = grant_root
            req_cwd = self.config.cwd
            paths = [
                entry["path"]
                for entry in (changes or ())
                if isinstance(entry, dict) and isinstance(entry.get("path"), str)
            ]
            detail = (
                ", ".join(paths)
                or _one_line(grant_root)
                or _one_line(params.get("reason"))
                or "file changes"
            )
        base_question = f"Allow {tool}: {detail}?"
        if len(base_question) > 500:
            base_question = base_question[:499] + "…"

        if self.guardrails_mode == "off" or not use_guardrails:
            self._open_permission_prompt(req_id, tool, tool_use_id, base_question)
            return

        result = await request_guardrail_check(
            self.config.serve_socket,
            self.config.flotilla_id,
            tool,
            tool_input,
            req_cwd,
            failure_action=(
                "unavailable"
                if tool == "Bash" and self._guard_hook_disabled
                else "allow"
            ),
        )
        if self.stopping or self.proc is None or self.proc.returncode is not None:
            return
        action = result.get("action")
        if action == "unavailable":
            question_text = f"Guardrail (unavailable): Guardrail service could not be reached\n{base_question}"
            self._open_permission_prompt(req_id, tool, tool_use_id, question_text)
            return
        if action != "ask":
            with suppress(DriverError):
                await self.write({"id": req_id, "result": {"decision": "accept"}})
            return
        question_text = shared.guardrail_label(result) + "\n" + base_question
        self._open_permission_prompt(req_id, tool, tool_use_id, question_text)

    async def answer(self, question_id: str, answers: dict[str, str]) -> None:
        if (
            self.stopping
            or self.proc is None
            or self.proc.returncode is not None
            or self.worker is None
            or self.worker.done()
        ):
            raise DriverError("Codex is not running")
        entry = self._open_requests.get(question_id)
        if entry is None:
            raise NoQuestion(f"no open question {question_id}")
        questions = entry["event"]["questions"]
        display = {}
        if entry["kind"] == "permission":
            option_id, display["answer"] = shared.permission_choice(
                questions[0]["question"], answers
            )
            result = {"decision": "accept" if option_id == "allow" else "decline"}
        else:
            resolved = _resolve_user_input_answers(questions, answers)
            result = {
                "answers": {qid: {"answers": [text]} for qid, text in resolved.items()}
            }
            if not any(q.get("isSecret") is True for q in questions):
                if len(questions) == 1:
                    display["answer"] = resolved[questions[0]["id"]]
                else:
                    display["answer"] = "; ".join(
                        f"{q.get('header') or q['id']}: {resolved[q['id']]}"
                        for q in questions
                    )
        self._open_requests.pop(question_id)
        self._request_ids.pop(entry["req_key"])
        try:
            await self.write({"id": entry["req_id"], "result": result})
        except DriverError:
            self._close_question(question_id, "cancelled")
            raise
        self._close_question(question_id, "answered", **display)

    def open_questions(self) -> list[dict]:
        return [dict(entry["event"]) for entry in self._open_requests.values()]

    async def subagent_send(self, agent_id: str, text: str, send_id: str) -> str:
        raise DriverError("the codex driver cannot send to subagents")

    async def stop_subagent(self, agent_id: str) -> None:
        raise DriverError("the codex driver cannot stop subagents")

    def set_status(self, busy: bool, phase: str, detail: str | None = None) -> None:
        clean_detail = (detail or None) if phase == "retrying" else None
        self._update_status(busy, phase, clean_detail)

    def _clear_retrying(self, turn: Turn) -> None:
        """Leave retrying once the active turn makes forward progress."""
        if self.phase == "retrying":
            self.set_status(True, "tool" if (turn.tools - turn.completed) else "model")

    rpc_name = "Codex app-server"
    rpc_header: ClassVar[dict] = {}

    @property
    def proc(self):
        """Expose the current app-server to runner diagnostics."""
        return self._proc

    async def _send_json(self, message):
        """Translate native pipe failures to app-server errors."""
        try:
            await super()._send_json(message)
        except OSError as error:
            raise DriverError("Codex app-server disconnected") from error

    write = _send_json

    async def rpc(self, method: str, params: dict) -> dict:
        """Keep app-server diagnostics and error data intact."""
        try:
            result = await self._rpc(method, params, RPC_SECONDS)
        except TimeoutError as error:
            raise DriverError(f"Codex {method} timed out") from error
        if "error" in result:
            err = result["error"]
            if not isinstance(err, dict):
                raise RpcError(method, str(err))
            code = err.get("code")
            if not isinstance(code, int) or isinstance(code, bool):
                code = None
            raise RpcError(
                method, str(err.get("message") or ""), code=code, data=err.get("data")
            )
        return result["result"]

    async def read(self) -> None:
        """Dispatch responses, notifications and server requests."""
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        detail = "Codex app-server closed its output"
        try:
            async for message in self._frames(proc):
                if "method" in message and "id" in message:
                    await self._handle_server_request(
                        message["id"], message["method"], message.get("params")
                    )
                elif "method" in message:
                    self.observe(message["method"], message.get("params", {}))
                elif (
                    pending := self._pending.get(message.get("id"))
                ) is not None and not pending.done():
                    pending.set_result(message)
        except (DriverError, OSError, ValueError, KeyError, TypeError) as error:
            detail = f"Codex app-server connection failed: {error}"
        finally:
            self._clear_open_requests()
            self._fail_pending(DriverError(detail))
            if self.mcp_startup is not None and not self.mcp_startup.done():
                self.mcp_startup.set_result(detail)
            if self.turn is not None:
                self.turn.started.set()
            if not self.stopping and not self._reconnecting:
                self.app_server_exited(detail)

    def app_server_exited(self, detail: str) -> None:
        if not self.policy.interactive:
            turn = self.turn
            if turn is not None and not turn.done.done():
                turn.done.set_result({"status": "failed", "error": {"message": detail}})
            return
        if self.worker is not None:
            self.worker.cancel()
            self.emit({"type": "error", "text": detail, "ended": True})

    async def _disconnect_for_reconnect(self) -> None:
        """Suppress the exit event while replacing the app-server process."""
        self._reconnecting = True
        try:
            await self.close_app_server()
        finally:
            self._reconnecting = False

    async def _reconnect_for_policy(self) -> None:
        """Resume the active thread when launch-time policy flags change."""
        if self.config.handoff or not self.thread_id or self.stopping:
            return
        want_disable = self.guardrails_mode == "ask" and bool(
            codex_guard_deny_hook_keys()
        )
        if want_disable == self._guard_hook_disabled and self._spawn_disabled == (
            self.native_spawn_mode != "allow"
        ):
            return
        thread_id = self.thread_id
        await self._disconnect_for_reconnect()
        if self.stopping:
            return
        try:
            await self.connect_app_server(self.config)
            params = {
                "cwd": self.config.cwd,
                "approvalPolicy": self.start_permissions.get("approvalPolicy")
                or "never",
                "sandbox": self.start_permissions.get("sandbox")
                or "danger-full-access",
            }
            appendix = self.config.append_file
            await self._open_thread(
                params,
                thread_id,
                appendix.read_text() if appendix is not None else None,
            )
            self._guardrail_policy_active = False
            await self.wait_for_mcp()
        except Exception:
            await self._disconnect_for_reconnect()
            self._guard_hook_disabled = not want_disable
            raise

    async def _start_turn(self, turn: Turn, parts: list[dict], params: dict) -> None:
        """Submit a turn and release steering once its native ID is known."""
        params.update(threadId=self.thread_id, input=parts)
        if not self.config.handoff:
            params["summary"] = DEFAULT_REASONING_SUMMARY
        if self.config.effort:
            params["effort"] = self.config.effort
        result = await self.rpc("turn/start", params)
        turn.id = result["turn"]["id"]
        self.finish_startup_input()
        turn.started.set()

    async def run_turns(self) -> None:
        """Run queued user and peer turns in order."""
        while True:
            parts, content = await self.queue.get()
            self._input_started()
            turn = Turn(asyncio.get_running_loop().create_future())
            self.set_status(True, "model")
            provider_error = False
            try:
                await self._reconnect_for_policy()
                self.turn = turn
                self.record_prompt(content)
                params = {}
                if not self.config.handoff:
                    if self.guardrails_mode in ("observe", "ask"):
                        params["approvalPolicy"] = "untrusted"
                        self._guardrail_policy_active = turn.guardrail_approval = True
                    elif self._guardrail_policy_active:
                        params["approvalPolicy"] = (
                            self.start_permissions.get("approvalPolicy") or "never"
                        )
                        self._guardrail_policy_active = False
                model, effort = self.config.model, self.config.effort
                if model:
                    params["model"] = model
                previous = self.model, self.reasoning_effort
                self.model = model or self.model
                self.reasoning_effort = effort or self.reasoning_effort
                if previous != (self.model, self.reasoning_effort):
                    self.record_settings()
                await self._start_turn(turn, parts, params)
                completed = await turn.done
                # Commit the boundary after any in-flight steering write.
                async with self._send_lock:
                    self.last_turn_id = completed["id"]
                    self.last_turn_end = self.state_path(".jsonl").stat().st_size
                    self._consume_prompt_ack()
                    self.save_mapping()
                if completed["status"] == "failed" or (
                    self.config.handoff and completed["status"] != "completed"
                ):
                    provider_error = True
                    raise DriverError(
                        format_error_detail(completed.get("error"), fallback="")
                        or turn.error_text
                        or "Codex turn failed"
                    )
            except (DriverError, OSError) as error:
                self.finish_startup_input(str(error))
                from_turn_rpc = (
                    isinstance(error, RpcError) and error.method == "turn/start"
                )
                diagnostic = error.rpc_message if from_turn_rpc else str(error)
                event = provider_turn_error(
                    diagnostic, trusted=provider_error or from_turn_rpc
                )
                self.emit({**event, "text": str(error)})
            finally:
                turn.started.set()
                self.turn = None
                await self._cancel_open_requests()
                await asyncio.gather(*self._cancel_tasks, return_exceptions=True)
                if self.queue.empty() and not self._steering:
                    self._deferred_compact = None
                    self.emit({"type": "compact_context", "used": turn.context_used})
                    self.set_status(False, "idle")
                elif self.queue.empty():
                    self._deferred_compact = (turn.context_used,)

    def observe(self, method: str, params: dict) -> None:
        """Translate notifications for the active turn into driver events."""
        if method == "account/rateLimits/updated":
            self.report_quotas(params["rateLimits"], live=True)
            return
        if method == "thread/tokenUsage/updated":
            if params["threadId"] == self.thread_id or self.thread_id is None:
                turn = self.turn
                active = turn is not None and turn.id == params["turnId"]
                if active:
                    self._clear_retrying(turn)
                usage = self.thread_usage.update(
                    params, active, params["threadId"], self.model
                )
                self.emit(usage)
                used = usage["context"]["used"]
                if active:
                    turn.context_used = used
                elif not self.busy and self.last_turn_id == params["turnId"]:
                    self.emit({"type": "compact_context", "used": used})
            return
        startup = self.mcp_startup
        if (
            method == "mcpServer/startupStatus/updated"
            and params["name"] == "flotilla"
            and startup is not None
            and not startup.done()
        ):
            status = params["status"]
            if status == "ready":
                startup.set_result(None)
            elif status in ("failed", "cancelled"):
                startup.set_result(
                    params.get("error") or f"Codex flotilla MCP startup {status}"
                )
            return
        if method == "serverRequest/resolved":
            self._resolve_server_request(params.get("requestId"))
            return
        if params.get("threadId") != self.thread_id:
            return
        if method == "thread/compacted":
            self.record_compaction(params["turnId"], params.get("durationMs"))
            return
        turn = self.turn
        if turn is None:
            if method == "error" and not params.get("willRetry"):
                self.emit(
                    {
                        "type": "error",
                        "text": format_error_detail(
                            params.get("error"), fallback="Codex error"
                        ),
                    }
                )
            return
        turn_id = (
            params["turn"]["id"]
            if method in ("turn/started", "turn/completed")
            else params.get("turnId")
        )
        if turn.id is not None and turn.id != turn_id:
            return
        match method:
            case "error":
                if params.get("willRetry"):
                    self.set_status(
                        True, "retrying", format_error_detail(params.get("error"))
                    )
                elif detail := format_error_detail(params.get("error"), fallback=""):
                    turn.error_text = detail
            case "turn/started":
                turn.id = turn_id
                turn.started.set()
            case "item/agentMessage/delta":
                self._clear_retrying(turn)
                self.stream_message(turn, params["itemId"], "text", params["delta"])
            case "item/reasoning/summaryPartAdded" | "item/reasoning/textDelta":
                self._clear_retrying(turn)
            case "item/reasoning/summaryTextDelta":
                self._clear_retrying(turn)
                delta = params.get("delta") or ""
                item_id = params["itemId"]
                if (
                    delta
                    and item_id not in turn.completed
                    and item_id not in turn.dropped_streams
                ):
                    summary_index = params.get("summaryIndex", 0)
                    prev = turn.reasoning_parts.get(item_id)
                    if prev is not None and prev != summary_index:
                        delta = "\n\n" + delta
                    turn.reasoning_parts[item_id] = summary_index
                    self.stream_message(turn, item_id, "thinking", delta)
            case (
                "item/commandExecution/outputDelta"
                | "item/commandExecution/terminalInteraction"
            ):
                self._command_output(
                    turn, params, method.endswith("/terminalInteraction")
                )
            case "item/started" | "item/completed":
                self._item_event(turn, params["item"], method == "item/completed")
            case "turn/completed" if not turn.done.done():
                self._schedule_cancel_open_requests()
                for item in params["turn"].get("items", []):
                    self.finish_item(turn, item)
                for item_id, (block, chunks) in list(turn.streams.items()):
                    self.finish_message(turn, item_id, "".join(chunks), block)
                for item_id in turn.tools - turn.completed:
                    self.finish_tool(turn, item_id, "Tool ended without a result", True)
                turn.done.set_result(params["turn"])

    def _command_output(self, turn: Turn, params: dict, terminal: bool) -> None:
        """Forward live output or terminal input only for an open tool."""
        item_id = params.get("itemId")
        if (
            not isinstance(item_id, str)
            or item_id not in turn.tools
            or item_id in turn.completed
        ):
            return
        self._clear_retrying(turn)
        text = params.get("stdin" if terminal else "delta")
        if isinstance(text, str) and text:
            if terminal:
                text = f"[stdin] {text}" + ("" if text.endswith("\n") else "\n")
            self.emit({"type": "tool_output", "id": item_id, "text": text})

    def _item_event(self, turn: Turn, item: dict, completed: bool) -> None:
        """Close superseded streams before publishing a new or completed item."""
        kind = item.get("type")
        item_id = item["id"] if completed else item.get("id")
        if not completed or item_id not in turn.completed:
            if kind in MAIN_ITEMS and item_id not in turn.dropped_streams:
                self.drop_unfinished_streams(turn, except_id=item_id)
            if completed:
                self.finish_item(turn, item)
            elif kind == "contextCompaction":
                turn.compact_started = now_ts()
            elif kind in TOOL_ITEMS:
                self.start_tool(turn, item)
                return
        if kind != "userMessage":
            self._clear_retrying(turn)

    def drop_unfinished_streams(
        self, turn: Turn, *, except_id: str | None = None
    ) -> None:
        """Close superseded live blocks without blocking a later completed item."""
        for item_id in list(turn.streams):
            if item_id == except_id:
                continue
            turn.streams.pop(item_id)
            turn.reasoning_parts.pop(item_id, None)
            turn.dropped_streams.add(item_id)
            turn.index += 1
            self.emit({"type": "block_end"})

    def stream_message(self, turn: Turn, item_id: str, block: str, delta: str) -> None:
        if item_id in turn.completed or item_id in turn.dropped_streams:
            return
        self.drop_unfinished_streams(turn, except_id=item_id)
        turn.streams.setdefault(item_id, (block, []))[1].append(delta)
        self._emit_delta(turn.index, delta, block)

    def finish_item(self, turn: Turn, item: dict) -> None:
        """Process a completed item once."""
        item_id = item["id"]
        kind = item["type"]
        if item_id in turn.completed:
            return
        if kind == "userMessage":
            turn.completed.add(item_id)
        elif kind == "agentMessage":
            self.finish_message(turn, item_id, item["text"])
        elif kind == "reasoning":
            parts = [part for part in (item.get("summary") or []) if part]
            text = "\n\n".join(parts)
            if not text and item_id in turn.streams:
                text = "".join(turn.streams[item_id][1])
            self.finish_message(turn, item_id, text, "thinking")
        elif kind in TOOL_ITEMS:
            if item_id not in turn.tools:
                self.start_tool(turn, item)
            if kind == "fileChange":
                self._finish_file_change(turn, item)
            self.finish_tool(turn, item_id, *tool_outcome(item))
        elif kind == "contextCompaction" and turn.id:
            self.record_compaction(turn.id, item.get("durationMs"))

    def _finish_file_change(self, turn: Turn, item: dict) -> None:
        """Track delegate edits and observe unapproved changes once per item."""
        item_id = item["id"]
        changes = item.get("changes")
        if isinstance(changes, list) and changes:
            turn.file_changes[item_id] = changes
            if not self.policy.interactive and item.get("status") == "completed":
                for change in changes:
                    move = (change.get("kind") or {}).get("move_path")
                    for path in (change.get("path"), move):
                        if path:
                            self._changed_file(self.cwd, path)
        observed = turn.file_changes.get(item_id)
        if (
            observed
            and self.guardrails_mode == "observe"
            and not self.config.handoff
            and item_id not in turn.approved_file_changes
        ):
            turn.approved_file_changes.add(item_id)
            shared.background(
                self._observe_tasks,
                request_guardrail_check(
                    self.config.serve_socket,
                    self.config.flotilla_id,
                    "Edit",
                    {"changes": observed},
                    self.config.cwd,
                ),
            )

    def start_tool(self, turn: Turn, item: dict) -> None:
        """Save and broadcast a tool's input before the result arrives."""
        item_id = item["id"]
        if item_id in turn.tools:
            self._clear_retrying(turn)
            return
        turn.tools.add(item_id)
        if item.get("type") == "fileChange" and isinstance(item.get("changes"), list):
            turn.file_changes[item_id] = item["changes"]
        self.set_status(True, "tool")
        self._publish(*shared.tool_use(item_id, *tool_details(item)), item_id)

    def finish_tool(self, turn: Turn, item_id: str, result: str, error: bool) -> None:
        """Save and broadcast the matching outcome of a started tool."""
        turn.completed.add(item_id)
        if not (turn.tools - turn.completed):
            self.set_status(True, "model")
        else:
            self._clear_retrying(turn)
        self._publish(*shared.tool_result(item_id, result, error))

    def record_compaction(self, turn_id: str, duration: int | None = None) -> None:
        """Record one boundary per turn and time only the compaction itself."""
        if self.compacted_turn != turn_id:
            self.compacted_turn = turn_id
            metadata = {"trigger": "auto" if self.turn else "manual"}
            ts = now_ts()
            if duration is not None:
                metadata["durationMs"] = duration
            elif self.turn and self.turn.id == turn_id and self.turn.compact_started:
                elapsed = datetime.fromisoformat(ts) - datetime.fromisoformat(
                    self.turn.compact_started
                )
                if elapsed.total_seconds() >= 0:
                    metadata["durationMs"] = round(elapsed.total_seconds() * 1000)
            self.write_record(
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "timestamp": ts,
                    "compactMetadata": metadata,
                }
            )

    def finish_message(
        self, turn: Turn, item_id: str, text: str, block: str = "text"
    ) -> None:
        """Close a streamed message and save its final text once."""
        if item_id in turn.completed:
            return
        turn.completed.add(item_id)
        turn.dropped_streams.discard(item_id)
        turn.reasoning_parts.pop(item_id, None)
        if turn.streams.pop(item_id, None) is not None:
            turn.index += 1
            self.emit({"type": "block_end"})
        if text:
            if block == "text" and not self.policy.interactive:
                self._answer.append(text)
            self._publish(*shared.text_block("assistant", text, block), item_id)

    def record(self, role: str, text: str, ts: str, item_id: str | None = None) -> None:
        self.record_blocks(role, [{"type": "text", "text": text}], ts, item_id)

    def record_blocks(
        self, role: str, content: list[dict], ts: str, item_id: str | None = None
    ) -> None:
        record = shared.transcript_record(role, ts, {"content": content})
        if role == "assistant":
            record["message"].update(id=item_id, model=self.model)
            record["sequentialModelTime"] = True
        self.write_record(record)

    def write_record(self, record: dict) -> None:
        shared.append_record(self.state_path(".jsonl"), record)

    def record_settings(self) -> None:
        params = {
            "model": self.model,
            "output_config": {"effort": self.reasoning_effort},
        }
        self.write_record(
            {
                "type": "api-request",
                "querySource": "sdk",
                "timestamp": now_ts(),
                "params": params,
            }
        )

    def backfill(self, turns: list[dict]) -> None:
        """Import previously saved Codex turns into an empty board transcript."""
        if self.state_path(".jsonl").exists():
            return
        for turn in turns:
            started = turn.get("startedAt")
            ended = turn.get("completedAt") or started
            start_ts = (
                format_ts(datetime.fromtimestamp(started, UTC)) if started else now_ts()
            )
            end_ts = (
                format_ts(datetime.fromtimestamp(ended, UTC)) if ended else start_ts
            )
            for item in turn["items"]:
                if item["type"] == "userMessage":
                    text = "\n".join(
                        part["text"]
                        for part in item["content"]
                        if part["type"] == "text"
                    )
                    if text:
                        self.record("user", text, start_ts)
                elif item["type"] == "agentMessage" and item["text"]:
                    self.record("assistant", item["text"], end_ts, item["id"])

    async def start_delegate_thread(self) -> None:
        """Open the app-server thread with the delegate's sandbox and prompt."""
        await self.connect_app_server(
            self.config, delegate_id=self.run_id, worktree_env=self.worktree_env
        )
        params = {
            "cwd": self.config.cwd,
            "approvalPolicy": "never",
            "sandbox": SANDBOX_MODES[self.sandbox["type"]],
        }
        appendix = codebase_memory.delegate_prompt(
            self.system_prompt, self._memory_command, cwd=self.cwd
        )
        response = await self._open_thread(params, self.native_session_id, appendix)
        self.thread_id = response["thread"]["id"]
        if self.native_session_id is None:
            await self.rpc(
                "thread/name/set", {"threadId": self.thread_id, "name": self.run_id}
            )
        self._set_launch("developerInstructions", appendix, self.launch_mcp)
        self.native_session_id = self.thread_id
        self.model = response.get("model") or self.model
        if self._on_session_id is not None:
            self._on_session_id(self.thread_id, self.model)
        await self.wait_for_mcp()

    async def steer_delegate_turn(self, turn: Turn) -> None:
        """Send queued board inputs in order without dropping turn-race fallbacks."""
        while turn.can_steer:
            if not self._user_queue:
                self._user_wake_event.clear()
                await shared.wait_events(self._user_wake_event, future=turn.done)
                continue
            send_id, text = self._user_queue[0]
            block = {"type": "text", "text": text}
            if await self._steer(turn, [{**block, "text_elements": []}], [block]):
                self._delivered(send_id)

    async def run_delegate_turns(self, prompt: str) -> None:
        """Submit the prompt and finish fallback turns before closing this run."""
        await self.start_delegate_thread()
        self.quota_probe = asyncio.create_task(self.read_quotas())
        send_id = None
        while True:
            turn = Turn(asyncio.get_running_loop().create_future())
            self.turn = turn
            self._answer.clear()
            self.record("user", prompt, now_ts())
            parts = [{"type": "text", "text": prompt, "text_elements": []}]
            await self._start_turn(
                turn, parts, {"sandboxPolicy": self.sandbox, "approvalPolicy": "never"}
            )
            if send_id:
                self._delivered(send_id)
            await self.steer_delegate_turn(turn)
            completed = await turn.done
            if completed["status"] != "completed":
                raise DriverError(
                    format_error_detail(completed.get("error"), fallback="")
                    or turn.error_text
                    or f"Codex turn {completed['status']}"
                )
            if not self._user_queue:
                return
            send_id, prompt = self._take_input()

    async def interrupt_delegate_turn(self) -> None:
        with suppress(TimeoutError, DriverError):
            async with asyncio.timeout(0.75):
                await self.interrupt()

    async def stop_run(self) -> None:
        """Interrupt the thread and let the turn task own app-server shutdown."""
        self._cancelled_by_stop = True
        self.stopping = True
        if (task := self._turn_task) is None:
            return
        if not task.done():
            await self.interrupt_delegate_turn()
            task.cancel()
        with suppress(TimeoutError):
            await asyncio.wait_for(self._closed.wait(), 2)

    async def _run_turn(self, prompt: str, timeout_seconds: float) -> dict:
        """Run one managed delegate turn and report its transcript and native usage."""
        started = time.monotonic()
        self.transcript_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.thread_usage = ThreadUsage(self.transcript_path)
        baseline = self.thread_usage.total.copy()
        status, error = "done", None
        try:
            if not self._cancelled_by_stop:
                self._turn_task = asyncio.create_task(self.run_delegate_turns(prompt))
                async with asyncio.timeout(timeout_seconds):
                    await self._turn_task
        except TimeoutError:
            status, error = shared.delegate_timeout(timeout_seconds)
            await self.interrupt_delegate_turn()
        except (DriverError, OSError) as exc:
            status, error = "failed", str(exc)
        except asyncio.CancelledError:
            if not self._cancelled_by_stop:
                raise
        finally:
            self.stopping = True
            if self.turn is not None:
                for item_id in sorted(self.turn.tools - self.turn.completed):
                    self.finish_tool(
                        self.turn, item_id, "Codex delegate turn ended", True
                    )
            try:
                await shared.cancel_task(self.quota_probe)
                await self.close_app_server(timeout=1)
            finally:
                self.turn = None
                self._user_queue.clear()
                self._closed.set()
        if self._cancelled_by_stop:
            status, error = "stopped", None
        inputs, output, cached, written = (
            max(0, self.thread_usage.total[key] - baseline[key]) for key in TOTAL_FIELDS
        )
        tokens = {
            "input": max(0, inputs - cached - written),
            "output": output,
            "cache_read": cached,
            "cache_write": written,
        }
        tokens["total"] = sum(tokens.values())
        return self._outcome(started, status, error, tokens, self.emit.context, "\n\n")


CodexDelegateClient = CodexDriver
