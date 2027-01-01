"""A Claude session's transcripts read in steps: harness loads, usage, messages, chat, model, effort and prompts, from new bytes only."""

import logging
from collections.abc import Callable
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from flotilla.coordination.messages import MessageReader
from flotilla.infra.host import find_transcript
from flotilla.infra.jsonl import Tail, as_mapping, decode_record
from flotilla.lifecycle.chat import ChatReader, command_text, flotilla_item, user_text
from flotilla.lifecycle.doing import MAIN_THREADS, SubagentWatch, TurnWatch
from flotilla.lifecycle.doing import tasks as claude_tasks
from flotilla.lifecycle.harness import lines_loads
from flotilla.usage.usage import UsageCounter, session_result, subagent_files

logger = logging.getLogger(__name__)
DELEGATE_READ: ContextVar["DelegateReaders | None"] = ContextVar(
    "delegate_read", default=None
)


class Transcript:
    """One transcript file and what was read from it so far."""

    def __init__(self, path: Path, main: bool = False):
        self.tail = Tail(path)
        self.main = main
        self._reset(not main, main)

    def _reset(self, watch, turn):
        self.usage, self.messages, self.chat = (
            UsageCounter(),
            MessageReader(),
            ChatReader(),
        )
        self.loads: list[tuple[str, str]] = []
        self.settings: dict | None = None
        self.settings_ts: str | None = None
        self.prompts: list[tuple[str, str]] = []
        self.rejections: list[tuple[str, str]] = []
        self.limit_rejections: list[tuple[str, dict]] = []
        self.watch = SubagentWatch() if watch else None
        self.turn = TurnWatch() if turn else None

    def _main_record(self, record):
        self.turn.add(record)
        ts = record.get("timestamp")
        if (settings := request_settings(record)) is not None:
            self.settings, self.settings_ts = settings, ts
        if record.get("type") != "assistant":
            if (prompt := record_prompt(record)) is not None:
                self.prompts.append((ts, prompt))
            return
        if not isinstance(ts, str):
            return
        message = record.get("message")
        if (
            record.get("isApiErrorMessage")
            and record.get("error") == "rate_limit"
            and isinstance(message, dict)
        ):
            self.rejections.append((ts, user_text(message.get("content")) or ""))
        info = as_mapping(record.get("apiErrorParams")).get("rate_limit_info")
        if as_mapping(info).get("status") == "rejected":
            self.limit_rejections.append((ts, info))

    def update(
        self,
        harness: Path | None,
        *,
        on_record: Callable[[dict], None] | None = None,
        on_restart: Callable[[], None] | None = None,
    ) -> tuple[bool, list[dict]]:
        """Read complete new records, keeping the tail cursor across a file reset."""
        restarted, numbered = self.tail.read_lines()
        if restarted:
            self._reset(self.watch is not None, self.turn is not None)
            if on_restart is not None:
                on_restart()
        new = []
        for offset, line in numbered:
            if (record := decode_record(line)) is None:
                continue
            try:
                self.usage.add(record)
                self.chat.add(record, offset)
                if self.main:
                    self._main_record(record)
                if self.watch is not None:
                    self.watch.add(record)
                new += self.messages.add(record)
            except Exception:
                logger.exception("skipped a record of %s", self.tail.path)
            if on_record is not None:
                on_record(record)
        if harness is not None:
            instructions = [line for _, line in numbered if '"instructions"' in line]
            self.loads += lines_loads(instructions, harness)
        return restarted or bool(numbered), new


def record_prompt(record: dict) -> str | None:
    """Read queued and typed prompts or slash commands, excluding runner deliveries."""
    if not isinstance(record.get("timestamp"), str):
        return None
    kind, content, message = (
        record.get("type"),
        record.get("content"),
        record.get("message"),
    )
    if kind == "queue-operation" and record.get("operation") == "enqueue":
        return (
            content
            if isinstance(content, str) and not flotilla_item(content, None)
            else None
        )
    if kind == "system" and isinstance(content, str):
        return command_text(content)
    if kind == "user" and isinstance(message, dict):
        text = user_text(message.get("content"))
        if text is not None and not flotilla_item(text, None):
            return command_text(text) or text
    return None


def request_settings(record: dict) -> dict | None:
    if (
        record.get("type") != "api-request"
        or record.get("querySource") not in MAIN_THREADS
    ):
        return None
    params = as_mapping(record.get("params"))
    model = params.get("model")
    effort = as_mapping(params.get("output_config")).get("effort")
    return {
        "model": model if isinstance(model, str) else None,
        "effort": effort if isinstance(effort, str) else None,
    }


def delegate_files(state: Path | None, caller_id: str | None) -> list[tuple[str, Path]]:
    """Return [(run_id, path), ...] for delegate JSONL transcripts of caller_id under state/delegates."""
    if state is None or not caller_id:
        return []
    from flotilla.coordination.delegates import list_delegate_files

    return list_delegate_files(state, caller_id)


def update_subagent_transcripts(
    subagents: dict[str, "Transcript"],
    files: list[tuple[str, Path]],
) -> tuple[bool, list[tuple[str, dict]]]:
    """Update subagent/delegate Transcripts from files; return (changed, messages)."""
    changed = False
    new: list[tuple[str, dict]] = []
    delegate_read = DELEGATE_READ.get()
    for agent_id, path in files:
        if delegate_read is not None and path.is_relative_to(delegate_read.directory):
            previous = subagents.get(agent_id)
            view = delegate_read.read(agent_id, path)
            changed = changed or view is not previous
            subagents[agent_id] = view
            continue
        if agent_id not in subagents:
            subagents[agent_id] = Transcript(path)
            changed = True
        sub_changed, messages = subagents[agent_id].update(None)
        changed = changed or sub_changed
        new.extend((agent_id, message) for message in messages)
    return changed, new


def build_session_usage(main_usage: dict, subagents: dict[str, "Transcript"]) -> dict:
    """Combine main usage dict and subagent/delegate Transcripts into session_result."""
    agents = [
        (agent, sub.usage.description(), sub.usage.first_ms, sub.usage.result())
        for agent, sub in subagents.items()
    ]
    return session_result(main_usage, agents)


class SessionTranscripts:
    """The main transcript of a Claude session and its subagents and delegates."""

    def __init__(
        self,
        claude_home: Path,
        session_id: str,
        state: Path | None = None,
        delegates_id: str | None = None,
    ):
        self.claude_home, self.session_id = claude_home, session_id
        self.state, self.delegates_id = state, delegates_id
        self.main: Transcript | None = None
        self.subagents: dict[str, Transcript] = {}
        self.usage = session_result(UsageCounter().result(), [])

    def update(self, harness: Path | None) -> list[tuple[str | None, dict]]:
        """Read new lines of every transcript, refresh usage and return (subagent id or None, message) for each new message."""
        if self.main is None:
            path = find_transcript(self.claude_home, self.session_id)
            if path is None:
                return []
            self.main = Transcript(path, main=True)
        changed, messages = self.main.update(harness)
        new: list[tuple[str | None, dict]] = [(None, message) for message in messages]
        files = subagent_files(self.main.tail.path)
        files.extend(delegate_files(self.state, self.delegates_id))
        sub_changed, sub_messages = update_subagent_transcripts(self.subagents, files)
        new += sub_messages
        if changed or sub_changed:
            self.usage = build_session_usage(self.main.usage.result(), self.subagents)
        return new

    def loads(self) -> list[tuple[str, str]]:
        """Return the harness loads of the main transcript."""
        return self.main.loads if self.main else []

    def tasks(self) -> list[dict]:
        """Return Claude's task list for this session."""
        return claude_tasks(self.claude_home, self.session_id)


def transcript_view(source, previous):
    """Publish a transcript whose data the incremental reader can no longer mutate."""
    if source is None or getattr(source, "published", False):
        return source
    if previous is not None and (
        vars(source.tail) == vars(previous.tail)
        and source.chat.last_ts == previous.chat.last_ts
        and getattr(source, "meta", None) == getattr(previous, "meta", None)
    ):
        return previous

    view = copy(source)
    view.published = True
    view.tail = copy(source.tail)
    if hasattr(source, "meta"):
        view.meta = source.meta.copy()
    if source.watch is not None:
        view.watch = copy(source.watch)
        view.watch.open_tools = source.watch.open_tools.copy()
    if getattr(source, "turn", None) is not None:
        view.turn = copy(source.turn)
    for key in ("loads", "prompts", "rejections", "limit_rejections"):
        if hasattr(source, key):
            setattr(view, key, getattr(source, key).copy())

    usage = view.usage = copy(source.usage)
    for key in (
        "messages",
        "charges",
        "unmeasured",
        "message_hours",
        "open_tools",
        "calls",
        "slowest",
    ):
        setattr(usage, key, getattr(usage, key).copy())
    for key in ("days", "day_tokens", "hour_tokens", "by_model", "tools"):
        setattr(
            usage,
            key,
            {name: counts.copy() for name, counts in getattr(usage, key).items()},
        )

    chat = source.chat
    public = view.chat = copy(chat)
    # Copy items that the next incremental read can still change.
    mutable = {id(each["item"]) for each in chat.open_tools.values()}
    mutable.update(id(item) for _, item in chat.queued_prompts)
    mutable.add(id(chat.awaiting_summary))
    if chat.compactions and chat.compactions[-1]["post_tokens"] is None:
        mutable.add(id(chat.compactions[-1]))
    items = {id(item): item.copy() for item in chat.items if id(item) in mutable}

    def published(item):
        return items.get(id(item), item)

    public.items = (
        [published(item) for item in chat.items] if items else chat.items.copy()
    )
    public.open_tools = {
        key: {**tool, "item": items[id(tool["item"])]}
        for key, tool in chat.open_tools.items()
    }
    public.queued_prompts = [
        (text, published(item)) for text, item in chat.queued_prompts
    ]
    public.awaiting_summary = items.get(id(chat.awaiting_summary))
    public.compactions = [published(item) for item in chat.compactions]
    public.image_refs = {index: refs.copy() for index, refs in chat.image_refs.items()}
    public.calls = chat.calls.copy()
    public.closed_calls = chat.closed_calls.copy()
    public.queued_flotilla = chat.queued_flotilla.copy()
    public.git_candidates = []
    public.file_tools = []
    return view


def conversation_view(source, previous):
    """Publish main and subagent transcript data without copying unchanged views."""
    view = copy(source)
    view.main = transcript_view(source.main, previous.main if previous else None)
    old_subagents = previous.subagents if previous else {}
    view.subagents = {
        agent: transcript_view(sub, old_subagents.get(agent))
        for agent, sub in source.subagents.items()
    }
    return view


@dataclass
class DelegateReaders:
    """Share incremental delegate readers across one session's conversations."""

    directory: Path
    lock: Lock = field(default_factory=Lock)
    sources: dict[Path, Transcript] = field(default_factory=dict)
    views: dict[Path, Transcript] = field(default_factory=dict)

    messages: list[tuple[str, dict]] = field(default_factory=list)
    candidates: list[tuple] = field(default_factory=list)
    file_tools: list[list] = field(default_factory=list)

    def read(self, agent: str, path: Path) -> Transcript:
        """Update a shared delegate source and retain effects until a conversation publishes."""
        with self.lock:
            source = self.sources.get(path)
            if source is None:
                source = self.sources[path] = Transcript(path)
            try:
                _, messages = source.update(None)
            except Exception:
                self.sources.pop(path, None)
                self.views.pop(path, None)
                raise
            self.messages.extend((agent, message) for message in messages)
            self.candidates.extend(
                (None, agent, item) for item in source.chat.git_candidates
            )
            source.chat.git_candidates.clear()
            if source.chat.file_tools:
                self.file_tools.append(source.chat.file_tools)
                source.chat.file_tools = []
            view = self.views[path] = transcript_view(source, self.views.get(path))
            return view

    def take_effects(self) -> tuple[list[tuple[str, dict]], list[tuple], list[list]]:
        """Take the delegate changes pending publication exactly once."""
        with self.lock:
            effects = self.messages, self.candidates, self.file_tools
            self.messages, self.candidates, self.file_tools = [], [], []
            return effects
