"""flotilla serve's side of SDK sessions: requests to each runner, and what the board takes from its stream."""

import asyncio
import json
import logging
import re
import time
from collections.abc import Coroutine, Iterable
from contextlib import suppress
from datetime import UTC, datetime
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING
from typing import ClassVar as _ClassVar

from flotilla.coordination.messages import LIMIT_ERROR_RE, epoch
from flotilla.infra.timing import seconds as env_seconds
from flotilla.lifecycle.chat import MESSAGE_TOOLS, message_recipient
from flotilla.lifecycle.compaction_events import complete_safe
from flotilla.log import (
    BoardView,
    SessionView,
    _find_session,
    _session_entry,
    driver_of,
    format_ts,
    now_ts,
    provider_limit,
)
from flotilla.safety import native_spawn

if TYPE_CHECKING:
    from flotilla.server import Config, Server

logger = logging.getLogger(__name__)

CONNECT_SECONDS = 2
REPLY_SECONDS = 15
LINK_RETRY_SECONDS = 2
LINK_FAST_RETRY_SECONDS = 0.1
LINK_FAST_WINDOW_SECONDS = 10
ACTIVITY_CHARS = 200
TOOL_OUTPUT_MAX_CHARS = 32_768
MAX_LIVE_TOOL_OUTPUTS = 16
LIVE_BLOCK_MAX_CHARS = 65_536
MAX_LIVE_BLOCKS = 8
# A tool-output event closes a live stream with this many events queued.
LIVE_BACKLOG_LIMIT = 64
# One point of utilization, and the float slack when comparing to it.
POINT = 0.01
EPSILON = 1e-9
# How long a subagent send waits for the session's SendMessage after it was forwarded, and a held send for its delivery
# or forward, before it fails.
FORWARD_SECONDS = 120
LINE_LIMIT = 16 * 2**20
PUSH_SECONDS = 3
INTERRUPT_ERROR_SECONDS = env_seconds("FLOTILLA_INTERRUPT_ERROR_SECONDS", 30)
MINUTE_SECONDS = env_seconds("FLOTILLA_MINUTE_SECONDS", 60)
_UNSET: object = object()
TIMED_PHASES = ("retrying", "preparing", "typing")
DETAIL_PHASES = ("retrying", "preparing")
THINKING_DETAIL_CHARS = 72
_ATX_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")
_THINKING_LINE_CAP = 256


def _clean_thinking_text(text: str) -> str:
    cleaned = text
    while "**" in cleaned or "__" in cleaned:
        cleaned = cleaned.replace("**", "").replace("__", "")
    return " ".join(cleaned.split())[:THINKING_DETAIL_CHARS].rstrip()


def _parse_thinking_line(raw_line: str) -> tuple[bool, str]:
    stripped = raw_line.lstrip()
    match = _ATX_HEADING_RE.match(stripped)
    if match is not None:
        return True, _clean_thinking_text(match.group(1))
    return stripped.startswith(("**", "__")), _clean_thinking_text(stripped)


class ThinkingHead:
    """Track a live 1-line heading or prose line from streamed thinking deltas."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.heading: str | None = None
        self.latest: str | None = None
        self._line = ""
        self._seeded: str | None = None

    def seed(self, detail: object) -> None:
        """Seed detail from a subscribe replay without altering streamed lines."""
        self.reset()
        if isinstance(detail, str):
            self._seeded = _clean_thinking_text(detail) or None

    def _commit(self, raw_line: str) -> None:
        is_heading, text = _parse_thinking_line(raw_line)
        if not text:
            return
        self._seeded = None
        self.latest = text
        if is_heading:
            self.heading = text

    def feed(self, chunk: object) -> None:
        if not isinstance(chunk, str) or not chunk:
            return
        *lines, tail = (self._line + chunk).split("\n")
        for line in lines:
            self._commit(line[:_THINKING_LINE_CAP])
        self._line = tail[:_THINKING_LINE_CAP]

    @property
    def detail(self) -> str | None:
        is_heading, text = _parse_thinking_line(self._line)
        if is_heading and text:
            return text
        return self.heading or text or self.latest or self._seeded


def _append_tail(entry: dict, chunk: str, limit: int) -> None:
    combined = entry["text"] + chunk
    entry["text"] = combined[-limit:]
    if len(combined) > limit:
        entry["truncated"] = True


def append_tool_output(entry: dict, chunk: str) -> str:
    _append_tail(entry, chunk, TOOL_OUTPUT_MAX_CHARS)
    return chunk[-TOOL_OUTPUT_MAX_CHARS:]


def append_live_block(entry: dict, chunk: str) -> None:
    _append_tail(entry, chunk, LIVE_BLOCK_MAX_CHARS)


def buffer_tool_output(outputs, line, *, metadata=None, replace=False, publish=None):
    """Keep the bounded tool replay buffer and return the outgoing update."""
    tid, text = line.get("id"), line.get("text")
    if not isinstance(tid, str) or not tid or not isinstance(text, str) or not text:
        return None
    entry = None if replace else outputs.get(tid)
    if entry is None:
        if len(outputs) >= MAX_LIVE_TOOL_OUTPUTS:
            evicted = next(iter(outputs))
            del outputs[evicted]
            if publish is not None and not replace:
                publish({"type": "tool_output_end", "id": evicted})
        tool, shown = (
            metadata.get(tid, (None, None)) if metadata is not None else (None, None)
        )
        entry = outputs[tid] = {
            "id": tid,
            "tool": tool,
            "input": shown,
            "text": "",
            "truncated": False,
        }
    if metadata is None:
        for key in ("tool", "input"):
            if line.get(key) is not None:
                entry[key] = line[key]
        if line.get("truncated"):
            entry["truncated"] = True
    capped = append_tool_output(entry, text)
    if replace:
        return {**entry, "type": "tool_output", "replace": True}
    return {"type": "tool_output", **entry, "text": capped}


def _is_count(value):
    """Distinguish JSON integers from booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def buffer_live_delta(blocks: dict, line: dict, *, replace: bool = False) -> None:
    """Buffer a new delta or restore a block from a subscription snapshot."""
    block = line.get("block")
    index = line.get("index")
    text = line.get("text")
    if (
        block not in ("text", "thinking")
        or not _is_count(index)
        or not isinstance(text, str)
        or not text
    ):
        return
    key = (block, index)
    entry = None if replace else blocks.get(key)
    if entry is None:
        if key not in blocks and len(blocks) >= MAX_LIVE_BLOCKS:
            blocks.pop(next(iter(blocks)))
        entry = {
            "block": block,
            "index": index,
            "text": "",
            "truncated": replace and bool(line.get("truncated")),
        }
        blocks[key] = entry
    append_live_block(entry, text)


def stream_phase(busy: bool, phase: str, event: dict) -> str | None:
    """Return a phase change from a live text event, if any."""
    if not busy:
        return None
    kind = event["type"]
    block = event.get("block") if kind == "delta" else None
    if phase == "model" and block == "text":
        text = event.get("text")
        if isinstance(text, str) and text.strip():
            return "typing"
    if phase == "typing" and (kind == "block_end" or block == "thinking"):
        return "model"
    return None


def socket_path(config: "Config", session_id: str) -> Path:
    return config.state / "run" / f"{session_id}.sock"


def session_name(server: "Server", session_id: str) -> str | None:
    return next(
        (name for name, each in server.log.session_ids.items() if each == session_id),
        None,
    )


def has_legacy_transcript(session: dict) -> bool:
    from flotilla.drivers import DRIVERS

    driver = DRIVERS.get(session.get("agent"))
    return driver is not None and driver.LEGACY_TRANSCRIPT


def has_transcript_source(session: dict) -> bool:
    return is_sdk(session) or has_legacy_transcript(session)


def is_sdk(session: dict) -> bool:
    return SessionView(session).is_sdk


async def _connect(path: Path):
    """Open a runner socket with the same limits for calls and subscriptions."""
    return await asyncio.wait_for(
        asyncio.open_unix_connection(path, limit=LINE_LIMIT), CONNECT_SECONDS
    )


async def write_frame(writer, payload: dict) -> None:
    """Send one newline-delimited socket message with backpressure."""
    writer.write(json.dumps(payload).encode() + b"\n")
    await writer.drain()


async def call_outcome(
    path: Path, request: dict, seconds: float = REPLY_SECONDS
) -> tuple[str, dict | None]:
    try:
        reader, writer = await _connect(path)
    except (OSError, TimeoutError):
        return "unreachable", None
    try:
        async with asyncio.timeout(seconds):
            await write_frame(writer, request)
            line = await reader.readline()
    except TimeoutError:
        return "timeout", None
    except OSError:
        return "unreachable", None
    finally:
        writer.close()
    return ("ok", json.loads(line)) if line else ("unreachable", None)


async def call(
    path: Path, request: dict, seconds: float = REPLY_SECONDS
) -> dict | None:
    _, reply = await call_outcome(path, request, seconds)
    return reply


def _active_guard(server: "Server", session_id: str) -> tuple[float, bool] | None:
    guard = server.interrupt_guards.get(session_id)
    if guard is not None and time.monotonic() > guard[0]:
        server.interrupt_guards.pop(session_id, None)
        return None
    return guard


async def runner_outcome(
    server: "Server",
    session: dict,
    request: dict,
    seconds: float = REPLY_SECONDS,
    *,
    interrupts: bool = False,
) -> tuple[str, dict | None]:
    session_id = session["session_id"]
    op = request.get("op")
    if op == "interrupt" or interrupts:
        link = server.runners.get(session_id)
        seen_idle = (
            op == "interrupt" and link is not None and link.connected and not link.busy
        )
        server.interrupt_guards[session_id] = (
            time.monotonic() + INTERRUPT_ERROR_SECONDS,
            seen_idle,
        )
    try:
        return await call_outcome(
            socket_path(server.config, session_id), request, seconds
        )
    finally:
        if interrupts and op in ("restart", "set_effort"):
            guard = _active_guard(server, session_id)
            if guard is not None:
                server.interrupt_guards[session_id] = (guard[0], True)


async def runner_call(
    server: "Server",
    session: dict,
    request: dict,
    seconds: float = REPLY_SECONDS,
    *,
    interrupts: bool = False,
) -> dict | None:
    _, reply = await runner_outcome(
        server, session, request, seconds, interrupts=interrupts
    )
    return reply


def runner_conflict(server: "Server", name: str, stable_id: str) -> str | None:
    """Identify operations that block subagent sends and child completion notices."""
    from flotilla.lifecycle.lifecycle_policy import pending_action

    busy = server.busy.get(name)
    if name in server.reloading:
        return busy or "reload"
    if busy in ("stop", "reload", "clear", "restore", "compact", "switch-agent"):
        return busy
    if action := pending_action(server, stable_id):
        return busy or action
    return None


def schedule_task[T](
    server: "Server", coro: Coroutine[object, object, T]
) -> asyncio.Task[T]:
    """Keep a background operation alive until completion or server shutdown."""
    task = asyncio.create_task(coro)
    server.tasks.add(task)
    task.add_done_callback(server.tasks.discard)
    return task


class RunnerStatus:
    """Track the same turn phases and thinking stream on both sides of the socket."""

    def __init__(self):
        """Start idle with no active thinking block."""
        self.busy = False
        self.phase = "idle"
        self.phase_detail: str | None = None
        self.phase_since: str | None = None
        self._thinking = ThinkingHead()

    @property
    def thinking_detail(self) -> str | None:
        """Return the live 1-line thinking heading while busy in model phase, else None."""
        return self._thinking.detail if self.busy and self.phase == "model" else None

    def _advance_stream(self, line, blocks, publish, set_phase):
        """Publish the buffered delta before any status change it causes."""
        if line["type"] == "delta":
            buffer_live_delta(blocks, line)
        else:
            blocks.clear()
        publish(line)
        if phase := stream_phase(self.busy, self.phase, line):
            set_phase(True, phase)
        if line["type"] == "block_end":
            self._thinking.reset()
        elif line.get("block") == "thinking" and self.busy and self.phase == "model":
            self._thinking.feed(line.get("text"))

    def _change_phase(self, busy, phase, detail, *, since=_UNSET, from_runner=False):
        """Apply a status, respecting authoritative timestamps and suppressing link echoes."""
        detail = (
            (detail.strip() or None)
            if phase in DETAIL_PHASES and isinstance(detail, str)
            else None
        )
        changed = (busy, phase, detail) != (self.busy, self.phase, self.phase_detail)
        if since is not _UNSET:
            self.phase_since = (
                since if phase in TIMED_PHASES and isinstance(since, str) else None
            )
        if from_runner and not changed:
            return None
        if since is _UNSET and (
            phase != self.phase or (from_runner and self.phase_since is None)
        ):
            self.phase_since = now_ts() if phase in TIMED_PHASES else None
        if not busy or phase != "model" or not self.busy:
            self._thinking.reset()
        self.busy, self.phase, self.phase_detail = busy, phase, detail
        event = {"type": "status", "busy": busy, "phase": phase}
        if detail:
            event["detail"] = detail
        return event


def _store_field(attribute, read):
    """Adapt single-field wire updates to the runner event dispatch table."""

    def store(link, line):
        setattr(link, attribute, read(line))

    return store


class RunnerLink(RunnerStatus):
    """The subscription to one runner: busy, open questions and context, passed on to the page's live streams."""

    def __init__(
        self, server: "Server", session_id: str, runner_pid: int | None = None
    ):
        self.server = server
        self.session_id = session_id
        self.runner_pid = runner_pid
        self.add_dirs: list[str] | None = None
        self.active = True
        self.path = socket_path(server.config, session_id)
        super().__init__()
        self.had_turn_error = False
        self.ordinary_input = False
        self.stop_for_compact = False
        self.compact_context: int | None = None
        self.context: dict | None = None
        self.first_context: int | None = None
        self.auto_push: asyncio.Task | None = None
        self.native_spawn_supported = False
        self.native_spawn_sent: str | None = None
        self.native_spawn_push: asyncio.Task | None = None
        self.guardrails_push: asyncio.Task | None = None
        self._reset_subscription()
        self.awaiting_initial_subscription = True
        self.retry = asyncio.Event()
        self.created = time.monotonic()
        self.task = asyncio.create_task(self.run())

    def _reset_subscription(self):
        self.connected = False
        self.idle_since: float | None = None
        self.last_turn_end_mono: float | None = None
        self.hibernate_safe = False
        self.questions: dict[str, dict] = {}
        self.tool_outputs: dict[str, dict] = {}
        self.live_blocks: dict[tuple[str, int], dict] = {}
        self.background_tasks: list[dict] = []
        self.running_subagents: list[str] = []
        self.running_delegates: list[str] = []
        self.delegate_drivers: tuple[str, ...] = ("antigravity",)
        self.reload_work: int = 0
        self.reload_work_known: bool = False
        self.tasks_known: bool = False
        self.movable_tools: list[dict] = []
        self.input_queue: list[dict] = []
        self.auto_sent: float | None = None
        self.guardrails_sent: str | None = None
        self._subscribed_guardrails: str | None = None

    def wake(self) -> None:
        self.retry.set()

    async def wait_retry(self) -> None:
        fast = time.monotonic() - self.created < LINK_FAST_WINDOW_SECONDS
        with suppress(TimeoutError):
            await asyncio.wait_for(
                self.retry.wait(),
                LINK_FAST_RETRY_SECONDS if fast else LINK_RETRY_SECONDS,
            )

    def stop(self) -> None:
        self.active = False
        self.questions.clear()
        self._reconcile_prompt_alerts()
        self.task.cancel()
        self._reset_native_spawn()
        for task in (self.auto_push, self.guardrails_push):
            if task is not None:
                task.cancel()

    async def run(self) -> None:
        while True:
            self.retry.clear()
            try:
                reader, writer = await _connect(self.path)
            except (OSError, TimeoutError):
                if self.awaiting_initial_subscription:
                    self.awaiting_initial_subscription = False
                    self._reconcile_prompt_alerts()
                await self.wait_retry()
                continue
            try:
                self._subscribed_guardrails = self._effective_guardrails()
                request = {"op": "subscribe", "guardrails": self._subscribed_guardrails}
                if (mode := self._effective_native_spawn()) is not None:
                    request["native_spawn"] = mode
                await write_frame(writer, request)
                while line := await reader.readline():
                    self.take(json.loads(line))
            except OSError:
                pass
            except Exception:
                # A bad line must not end the link: sends wait for it (live-link-race review).
                logger.exception(
                    "runner link %s: dropped the connection after an error", self.path
                )
            finally:
                writer.close()
                had_bg = bool(self.background_tasks)
                had_questions = list(self.questions)
                had_outputs = list(self.tool_outputs)
                had_live = bool(self.live_blocks)
                was_busy = self.busy
                self._reset_subscription()
                self.awaiting_initial_subscription = False
                if self.active and not self.task.cancelling():
                    self._reconcile_prompt_alerts()
                self._reset_native_spawn()
                self.set_busy(False, "idle")
                if had_live and not was_busy:
                    self.publish({"type": "block_end"})
                for qid in had_questions:
                    self.publish(
                        {"type": "question_closed", "id": qid, "reason": "disconnected"}
                    )
                for tid in had_outputs:
                    self.publish({"type": "tool_output_end", "id": tid})
                if had_bg:
                    self.publish({"type": "background_tasks", "tasks": []})
            await self.wait_retry()

    def _session(self) -> tuple[str | None, dict | None]:
        """Resolve the runner again after possible renames or removals."""
        name = session_name(self.server, self.session_id)
        return name, BoardView(self.server.log.board).get(name)

    def _subscribe(self, line):
        if line["op"] != "subscribe":
            return
        self._reset_native_spawn()
        self.connected = True
        self.awaiting_initial_subscription = False
        if line.get("ok") is True and line.get("native_spawn") in native_spawn.MODES:
            self.native_spawn_supported = True
            self.native_spawn_sent = line["native_spawn"]
            self.push_native_spawn()
        self.server.record_runner_revision(self.session_id, line.get("runner_commit"))
        if isinstance(line.get("runner_config"), dict):
            self.server.record_runner_config(self.session_id, line["runner_config"])
        self.add_dirs = line.get("add_dirs")
        self.ordinary_input = line.get("ordinary_input", False)
        self.stop_for_compact = line.get("stop_for_compact", False)
        self.hibernate_safe = line.get("hibernate_safe") is True
        self.compact_context = line.get("compact_context")
        self.update_interrupt_guard(line["busy"])
        phase = line.get("phase") or ("model" if line["busy"] else "idle")
        detail = (line.get("phase_detail") or None) if phase in DETAIL_PHASES else None
        since = line.get("phase_since")
        self.set_busy(line["busy"], phase, detail, phase_since=since)
        if self.busy and self.phase == "model":
            self._thinking.seed(line.get("thinking_detail"))
        else:
            self._thinking.reset()
        self.idle_since = None if line["busy"] else time.monotonic()
        self.last_turn_end_mono = None
        self.questions = {question["id"]: question for question in line["questions"]}
        self.reconcile_driver_questions()
        _, session = self._session()
        stable_id = session["id"] if session is not None else None
        for question in self.questions.values():
            self._publish_question(question, stable_id)
        self._restore_stream(line)
        self.background_tasks = list(line.get("background_tasks") or [])
        if self.background_tasks:
            self.publish(
                {"type": "background_tasks", "tasks": list(self.background_tasks)}
            )
        for rate_limit in line["rate_limits"]:
            take_rate_limit(self.server, rate_limit, self.session_id, replay=True)
        if models := line.get("models"):
            self.take_models(models)
        self.running_subagents = list(line.get("running_subagents") or [])
        self.running_delegates = list(line.get("running_delegates") or [])
        self.delegate_drivers = tuple(line.get("delegate_drivers", ("antigravity",)))
        for send_kind in ("subagent_delivered", "subagent_forwarded"):
            self.take_send_event({"type": send_kind, "ids": line.get(send_kind, [])})
        reconcile_delegates(self.server, self.session_id, line.get("delegates") or ())
        self.tasks_known = "background_tasks" in line and "running_subagents" in line
        if not self._set_reload_work(line.get("reload_work")):
            self.reload_work = self._work_count()
            self.reload_work_known = False
        self.movable_tools = list(line.get("movable_tools") or [])
        self.input_queue = list(line.get("input_queue") or [])
        self.take_peer_acceptances(line.get("accepted_initial_peers") or ())
        last_error = line.get("last_error")
        if last_error is not None:
            self.take_error(last_error, replay=True)
        elif line["busy"]:
            self.clear_error()
        self.refresh_context()
        self.push_auto_background()
        self.guardrails_sent = self._subscribed_guardrails
        self.push_guardrails()
        self.report_watch_turn(line)

    def _restore_stream(self, line):
        self.tool_outputs = {}
        for output in line.get("tool_outputs") or ():
            if isinstance(output, dict):
                self.take_tool_output(output, replace=True)
        self.live_blocks = {}
        blocks = line.get("live_blocks")
        if isinstance(blocks, (list, tuple)):
            for block in blocks:
                if isinstance(block, dict):
                    buffer_live_delta(self.live_blocks, block, replace=True)
            for entry in self.live_blocks.values():
                self.publish({**entry, "type": "delta", "replace": True})

    def _status(self, line):
        busy, phase = line["busy"], line["phase"]
        if busy and self.busy and phase == self.phase and phase in ("model", "typing"):
            return
        was_busy = self.busy
        had_live = bool(self.live_blocks)
        if not busy or not was_busy:
            self.live_blocks.clear()
        self.update_interrupt_guard(busy)
        self.set_busy(
            busy, phase, line.get("detail"), phase_since=line.get("phase_since", _UNSET)
        )
        if was_busy and not busy and self.connected:
            self.report_watch_turn(line, live=True)
        if busy:
            self.compact_context = None
            self.clear_error()
        else:
            if had_live and not was_busy:
                self.publish({"type": "block_end"})
            if self.tool_outputs:
                for tid in list(self.tool_outputs):
                    self.publish({"type": "tool_output_end", "id": tid})
                self.tool_outputs.clear()

    def _error(self, line):
        if line.get("ended") and self.live_blocks:
            self.live_blocks.clear()
            self.publish({"type": "block_end"})
        self.take_error(line, replay=False)

    def _work_count(self):
        return len(self.running_subagents) + len(self.background_tasks)

    def _work(self, line):
        extra = max(0, self.reload_work - self._work_count())
        background = line["type"] == "background_tasks"
        setattr(
            self, line["type"], list(line.get("tasks" if background else "ids") or ())
        )
        self.reload_work = extra + self._work_count()
        if background:
            self.publish(line)

    def _set_reload_work(self, count):
        if not _is_count(count):
            return False
        self.reload_work = max(0, count)
        self.reload_work_known = True
        return True

    def _stream(self, line):
        self._advance_stream(line, self.live_blocks, self.publish, self.set_busy)

    def _publish_question(self, line, stable_id):
        if stable_id is not None:
            from flotilla.coordination.approvals import enrich_question_event

            line = enrich_question_event(self.server, stable_id, line)
        self.publish(line)

    def _open_question(self, line, stable_id):
        if line.get("kind") == "permission":
            from flotilla.coordination.approvals import handle_driver_permission

            handle_driver_permission(self, stable_id, line)
        elif line.get("kind") == "question":
            from flotilla.coordination.alerts import ensure_driver_question_alert

            ensure_driver_question_alert(self.server, stable_id, line)

    def _question(self, line):
        qid = line["id"]
        closed = line["type"] == "question_closed"
        if closed:
            self.questions.pop(qid, None)
        else:
            self.questions[qid] = line
        _, session = self._session()
        if session is None:
            return self.publish(line)
        stable_id = session["id"]
        if closed:
            from flotilla.coordination.alerts import resolve_driver_question_alert
            from flotilla.coordination.approvals import resolve_for_question

            for resolve in (resolve_for_question, resolve_driver_question_alert):
                resolve(
                    self.server,
                    stable_id,
                    qid,
                    reason=line.get("reason") or "cancelled",
                    answer=line.get("answer"),
                )
        else:
            self._open_question(line, stable_id)
            if line.get("kind") != "permission":
                return self.publish(line)
        self._publish_question(line, stable_id)

    def _rate_limit(self, line):
        from flotilla.telemetry.provider_incidents import observe_limit

        observe_limit(self, line)
        take_rate_limit(self.server, line, self.session_id)

    def _delegate_end(self, line):
        if (
            take_delegate_end(self.server, self.session_id, line)
            and line["id"] in self.running_delegates
        ):
            self.running_delegates.remove(line["id"])

    def take_peer_acceptances(self, message_ids: Iterable[str]) -> None:
        from flotilla.coordination.say import record_peer_delivery

        if not message_ids:
            return
        name = session_name(self.server, self.session_id)
        if name is None or self.server.link(name) is not self:
            return
        stable_id = BoardView(self.server.log.board).session(name).id
        for message_id in message_ids:
            record_peer_delivery(self.server, message_id, stable_id)

    def take_models(self, line: dict) -> None:
        name = session_name(self.server, self.session_id)
        if name is None:
            return
        board = self.server.log.board
        driver = BoardView(board).session(name).driver
        if not driver:
            return
        reported_ns = line["reported_ns"]
        if reported_ns <= board["driver_model_reports"].get(driver, 0):
            return
        previous = board["driver_models"].get(driver, {})
        models, default = line["models"], line["default"]
        if line.get("default_known") is False:
            known = previous.get("default")
            default = known if any(model["id"] == known for model in models) else None
        report = {"models": models, "default": default}
        event = {"driver": driver, "reported_ns": reported_ns}
        if report == previous:
            log = self.server.log
            if driver not in log.driver_models_checkpointed:
                log.append({"type": "driver_models_seen", **event})
                log.driver_models_checkpointed.add(driver)
            else:
                board["driver_model_reports"][driver] = reported_ns
        else:
            self.server.log.append({"type": "driver_models", **event, **report})

    def update_interrupt_guard(self, busy: bool) -> None:
        guard = _active_guard(self.server, self.session_id)
        if guard is None:
            return
        deadline, seen_idle = guard
        if not busy and not seen_idle:
            self.server.interrupt_guards[self.session_id] = (deadline, True)
        elif busy and seen_idle:
            self.server.interrupt_guards.pop(self.session_id, None)

    def take_error(self, line: dict, *, replay: bool = False) -> None:
        text = line.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        name, session = self._session()
        if session is None:
            return
        error_id = line.get("id")
        if error_id is not None and (
            error_id in self.server.log.error_ids
            or error_id in self.server.suppressed_error_ids
        ):
            return
        ended = bool(line.get("ended"))
        if not ended and _active_guard(self.server, self.session_id) is not None:
            if error_id is not None:
                self.server.suppressed_error_ids.add(error_id)
            return
        event = {"type": "session_error", "name": name, "text": text, "ended": ended}
        if error_id is not None:
            event["error_id"] = error_id
        from flotilla.coordination.alerts import (
            raise_alert,
            resolve_session_error_alerts,
        )
        from flotilla.telemetry.provider_incidents import grouped_error

        grouped = grouped_error(self, name, session, line, replay)
        self.server.log.append(event)
        resolve_session_error_alerts(self.server, session["id"])
        data: dict = {"ended": ended}
        if LIMIT_ERROR_RE.search(text):
            data["error_ts"] = session["error"]["ts"]
        if error_id is not None:
            data["error_id"] = error_id
        if not grouped:
            raise_alert(self.server, "session_error", session["id"], text, data)
        if not replay:
            self.had_turn_error = True
            if session.get("parent") is not None and session.get("notify_parent"):
                parent = self.server.log.name_of(session["parent"])
                if parent is not None:
                    self._notify_parent(parent, name, session, "error", text)

    def _notify_parent(self, parent, name, session, status, text):
        """Address the child's result to its parent's current name."""
        from flotilla.coordination.board_alerts import queue_alert

        queue_alert(
            self.server,
            parent,
            "child_agent",
            _child_agent_alert_body(name, session.get("title"), status, text),
            meta={"from": name, "status": status},
        )

    def clear_error(self) -> None:
        name, session = self._session()
        if session is None:
            return
        if session.get("error") is not None:
            self.server.log.append(
                {"type": "session_error", "name": name, "text": None}
            )
        from flotilla.coordination.alerts import resolve_session_error_alerts

        resolve_session_error_alerts(self.server, session["id"])

    def take_backgrounded(self, line: dict) -> None:
        name = session_name(self.server, self.session_id)
        if name is not None:
            data = {key: line[key] for key in ("tool_use_id", "by", "after_seconds")}
            self.server.log.append({"type": "tool_backgrounded", "name": name, **data})

    def _needs_push(self, task, sent, target):
        """Keep at most one legacy setting update in flight per setting."""
        return self.connected and sent != target and (task is None or task.done())

    async def _push_setting(self, op, **values):
        """Older runners acknowledge settings with any reply."""
        reply = await call(self.path, {"op": op, **values}, PUSH_SECONDS)
        return reply is not None and self.connected

    def push_auto_background(self) -> None:
        settings = self.server.log.board["settings"]
        seconds = MINUTE_SECONDS * settings["auto_background_minutes"]
        if not self._needs_push(self.auto_push, self.auto_sent, seconds):
            return
        if not self.server.can_background(session_name(self.server, self.session_id)):
            return

        async def push() -> None:
            if await self._push_setting("set_auto_background", seconds=seconds):
                self.auto_sent = seconds

        self.auto_push = schedule_task(self.server, push())

    def _reset_native_spawn(self) -> None:
        """Invalidate support and any pending confirmation from this connection."""
        self.native_spawn_supported = False
        self.native_spawn_sent = None
        if self.native_spawn_push is not None:
            self.native_spawn_push.cancel()
            self.native_spawn_push = None

    def _effective_native_spawn(self) -> str | None:
        _, session = self._session()
        if session:
            view = SessionView(session)
            if view.is_sdk and view.supports("native_spawn"):
                return native_spawn.effective_mode(self.server.log.board, session)
        return None

    def push_native_spawn(self) -> None:
        """Serialize changes and trust acknowledgements only from the current subscription."""
        if (
            not self.connected
            or not self.native_spawn_supported
            or self.native_spawn_push is not None
        ):
            return
        target = self._effective_native_spawn()
        if target is None or self.native_spawn_sent == target:
            return
        self.native_spawn_sent = None

        async def push() -> None:
            """Retry changed targets immediately and unconfirmed targets at the next poll."""
            try:
                reply = await call(
                    self.path, {"op": "set_native_spawn", "mode": target}, PUSH_SECONDS
                )
                if (
                    self.native_spawn_push is asyncio.current_task()
                    and self.connected
                    and reply
                    and reply.get("ok") is True
                ):
                    self.native_spawn_sent = target
            finally:
                if self.native_spawn_push is asyncio.current_task():
                    self.native_spawn_push = None
                    if self.connected and self._effective_native_spawn() != target:
                        self.push_native_spawn()

        self.native_spawn_push = schedule_task(self.server, push())

    def _effective_guardrails(self) -> str:
        from flotilla.safety.guardrails import effective_mode

        _, session = self._session()
        if session is None:
            return self.server.log.board["settings"].get("guardrails", "off")
        return effective_mode(self.server.log.board, session)

    def push_guardrails(self) -> None:
        mode = self._effective_guardrails()
        if not self._needs_push(self.guardrails_push, self.guardrails_sent, mode):
            return

        async def push(target: str) -> None:
            try:
                if await self._push_setting("set_guardrails", mode=target):
                    self.guardrails_sent = target
            finally:
                if self.guardrails_push is asyncio.current_task():
                    self.guardrails_push = None
            if (
                self.connected
                and self.guardrails_sent == target
                and self._effective_guardrails() != target
            ):
                self.push_guardrails()

        self.guardrails_push = schedule_task(self.server, push(mode))

    def take_send_event(self, line: dict) -> None:
        record_subagent_sends(
            self.server, line["ids"], line["type"] == "subagent_delivered"
        )

    def take_tool_output(self, line: dict, *, replace: bool = False) -> None:
        """Publish the capped delta or the complete restored output."""
        update = buffer_tool_output(
            self.tool_outputs, line, replace=replace, publish=self.publish
        )
        if update is not None:
            self.publish(update)

    def _usage(self, line: dict) -> None:
        """Keep the first live context for Safe Compact when there is no transcript sample."""
        self.context = line["context"]
        if self.first_context is None and self.context:
            self.first_context = self.context.get("used")
            complete_safe(self.server, self.session_id)

    _handlers: _ClassVar = {
        "reply": _subscribe,
        "status": _status,
        "error": _error,
        "question": _question,
        "question_closed": _question,
        "background_tasks": _work,
        "running_subagents": _work,
        "delta": _stream,
        "block_end": _stream,
        "rate_limit": _rate_limit,
        "delegate_end": _delegate_end,
        "tool_backgrounded": take_backgrounded,
        "tool_output": take_tool_output,
        "models": take_models,
        "message": lambda link, line: link.take_item(line["message"]),
        "subagent_delivered": take_send_event,
        "subagent_forwarded": take_send_event,
        "initial_peer_accepted": lambda link, line: link.take_peer_acceptances(
            (line["id"],)
        ),
        "reload_work": lambda link, line: link._set_reload_work(line.get("count")),
        "compact_context": _store_field("compact_context", itemgetter("used")),
        "ordinary_input": _store_field("ordinary_input", lambda line: True),
        "usage": _usage,
        "running_delegates": _store_field(
            "running_delegates", lambda line: list(line.get("ids") or ())
        ),
        "movable_tools": _store_field(
            "movable_tools", lambda line: list(line.get("tools") or ())
        ),
        "input_queue": _store_field("input_queue", lambda line: list(line["items"])),
    }

    def take(self, line: dict) -> None:
        """Ignore unfamiliar events from newer runners, including non-string JSON types."""
        kind = line["type"]
        if isinstance(kind, str) and (handler := self._handlers.get(kind)):
            handler(self, line)

    def take_item(self, item: dict) -> None:
        if item["agent"] is not None:
            return
        if item["kind"] in ("assistant", "thinking"):
            self.live_blocks.clear()
        elif item["kind"] == "tool_use":
            tool = item["tool"]
            shown = json.dumps(item["input"], ensure_ascii=False)[:ACTIVITY_CHARS]
            self.publish({"type": "activity", "tool": tool, "input": shown})
        elif item["kind"] == "tool_result":
            existing = self.questions.get(item["id"])
            if existing is not None and existing.get("kind") not in (
                "permission",
                "question",
            ):
                self.questions.pop(item["id"], None)
            if self.tool_outputs.pop(item["id"], None) is not None:
                self.publish({"type": "tool_output_end", "id": item["id"]})
        if item["kind"] in ("user", "assistant", "thinking", "tool_use", "tool_result"):
            self.publish({"type": "refresh"})

    def reconcile_driver_questions(self) -> None:
        _, session = self._session()
        if session is None:
            return
        stable_id = session["id"]
        from flotilla.coordination.approvals import resolve_for_question

        active_ids: set[str] = set()
        for question in self.questions.values():
            if question.get("kind") in ("permission", "question"):
                active_ids.add(question["id"])
                self._open_question(question, stable_id)
        for approval in list(self.server.log.board["driver_approvals"].values()):
            if (
                approval.get("resolved_ts") is None
                and approval["session"] == stable_id
                and approval["driver_question_id"] not in active_ids
            ):
                resolve_for_question(
                    self.server,
                    stable_id,
                    approval["driver_question_id"],
                    reason="cancelled",
                    close_by="flotilla",
                )
        self._reconcile_prompt_alerts()

    def _reconcile_prompt_alerts(self) -> None:
        """Expire user prompts on disconnect without cancelling routed manager requests."""
        from flotilla.coordination.alert_types import DRIVER_SOURCE, is_driver_prompt
        from flotilla.coordination.alerts import cancel_prompt
        from flotilla.telemetry.alarm_base import AlertLifecycle

        _, session = self._session()
        if session is None:
            return
        alerts = AlertLifecycle(self.server, "question")
        live_calls = set(self.questions)
        live_calls.update(
            q["tool_use_id"] for q in self.questions.values() if q.get("tool_use_id")
        )
        for alert in alerts.open(session["id"]):
            data = alert["data"]
            if not is_driver_prompt(alert):
                continue
            if data.get("source") == DRIVER_SOURCE:
                if data.get("driver_question_id") in self.questions:
                    continue
            elif data.get("tool_use_id") in live_calls:
                continue
            cancel_prompt(self.server, alert)

    def set_busy(
        self,
        busy: bool,
        phase: str,
        detail: str | None = None,
        *,
        phase_since: object = _UNSET,
    ) -> None:
        was_busy = self.busy
        event = self._change_phase(
            busy, phase, detail, since=phase_since, from_runner=True
        )
        if event is None:
            return
        if busy and not was_busy:
            self.had_turn_error = False
        if busy or not self.connected:
            self.idle_since = self.last_turn_end_mono = None
        elif was_busy:
            self.idle_since = self.last_turn_end_mono = time.monotonic()
            if not self.had_turn_error:
                self._maybe_notify_parent_done()
        self.publish(event)

    def report_watch_turn(self, line: dict, *, live: bool = False) -> None:
        finished = line.get("turn_finished_at")
        if type(finished) not in (int, float):
            if not live:
                return
            finished = time.time()
        server = self.server
        name = session_name(server, self.session_id)
        if name is None or name in server.busy or name in server.reloading:
            return
        stable_id = BoardView(server.log.board).session(name).id
        if stable_id not in server.log.pending_switches:
            server.watchers.turn_finished(stable_id, finished)

    def _maybe_notify_parent_done(self) -> None:
        server = self.server
        name, session = self._session()
        if (
            session is None
            or session.get("parent") is None
            or not session.get("notify_parent")
        ):
            return
        parent_id = session["parent"]
        child_stable_id = session["id"]
        expected_sid = self.session_id
        if (
            runner_conflict(server, name, child_stable_id)
            or server.log.name_of(parent_id) is None
        ):
            return

        def current_child():
            """Validate the child and parent around each transcript await."""
            child, row = _session_entry(server.log.board, child_stable_id)
            parent = server.log.name_of(parent_id)
            if (
                row is not None
                and row.get("notify_parent")
                and not runner_conflict(server, child, child_stable_id)
                and server.log.session_ids.get(child) == expected_sid
                and parent is not None
            ):
                return parent, child, row

        async def _notify() -> None:
            if not (current := current_child()):
                return
            parent, child, row = current
            if row.get("driver") is not None or has_legacy_transcript(row):
                # A poll already in flight may have captured the turn before idle.
                pending = server.transcript_reads.get((child_stable_id, expected_sid))
                if pending is not None:
                    await asyncio.shield(pending)
                    if not (current := current_child()):
                        return
                    parent, child, row = current
                if server.transcript_reads_closed:
                    return
                await server.read_transcripts([child], scope="current")
                if server.transcript_reads_closed or not (current := current_child()):
                    return
                parent, child, row = current
            transcripts = server.transcripts.get(expected_sid)
            main = transcripts.main if transcripts is not None else None
            items = main.chat.items if main is not None else []
            self._notify_parent(parent, child, row, "done", _last_turn_reply(items))

        schedule_task(server, _notify())

    def refresh_context(self) -> None:

        async def read() -> None:
            reply = await call(self.path, {"op": "status"})
            if reply is not None and reply["ok"]:
                self.context = reply["context"]

        schedule_task(self.server, read())

    def publish(self, line: dict) -> None:
        if not self.active:
            return
        publish_live(self.server, self.session_id, line)


def publish_live(server: "Server", session_id: str, line: dict) -> None:
    """Notify subscribers to the current conversation, even while its runner wakes."""
    subscribers = server.live.get(session_id)
    if not subscribers:
        return
    event = {**line, "at": time.time()}
    for queue in tuple(subscribers):
        if line["type"] == "tool_output" and queue.qsize() >= LIVE_BACKLOG_LIMIT:
            subscribers.discard(queue)
            for _ in range(queue.qsize()):
                queue.get_nowait()
            queue.put_nowait(None)
        else:
            queue.put_nowait(event)


def epoch_ts(seconds: int | None) -> str | None:
    return (
        None if seconds is None else format_ts(datetime.fromtimestamp(seconds, tz=UTC))
    )


STALE_RESET_SECONDS = 60
# A window's status from best to worst; a replay of the same window with a worse status is newer.
STATUS_RANK = {"allowed": 0, "allowed_warning": 1, "rejected": 2}


def take_rate_limit(
    server: "Server", line: dict, session_id: str, replay: bool = False
) -> None:
    """Only newer windows or worsening readings can supersede a cached reading on replay."""
    driver = line.get("driver")
    limit = provider_limit(
        driver or driver_of(server.log.board, session_id), line["rate_limit_type"]
    )
    utilization = None if line["utilization"] is None else round(line["utilization"], 4)
    resets_at = epoch_ts(line["resets_at"])
    last = server.log.board["rate_limits"].get(limit)
    comparable = (
        last is not None and resets_at is not None and last["resets_at"] is not None
    )
    if comparable:
        current, previous_reset = epoch(resets_at), epoch(last["resets_at"])
        if current + STALE_RESET_SECONDS < previous_reset:
            return
    unchanged = False
    if last is not None:
        if last["status"] == line["status"] and last["resets_at"] == resets_at:
            prior = last["utilization"]
            unchanged = (prior is None) == (utilization is None) and (
                utilization is None or abs(utilization - prior) < POINT - EPSILON
            )
        if replay and not unchanged:
            if not comparable:
                return
            newer = current > previous_reset + STALE_RESET_SECONDS
            same_window = abs(current - previous_reset) <= STALE_RESET_SECONDS
            if not newer and not (same_window and _worsened(last, line, utilization)):
                return
    server.rate_limit_checked[limit] = now_ts()
    name = session_name(server, session_id)
    session = BoardView(server.log.board).get(name)
    # A session-bound rejection applies to the session regardless of provider.
    if driver and session and driver != session.get("driver"):
        session = None
    if unchanged:
        # A scoped grouped notice cannot replace another account's ordinary zero-percent notice.
        if (
            replay
            or limit != "five_hour"
            or utilization != 1
            or session is None
            or last["session"] == session["id"]
            or not server.log.board.get("provider_incidents")
        ):
            return
        from flotilla.telemetry.provider_incidents import suppress_usage

        previous = _find_session(server.log.board, last["session"])
        if (
            previous is None
            or not suppress_usage(server, previous, limit, resets_at)
            or suppress_usage(server, session, limit, resets_at)
        ):
            return
    server.log.append(
        {
            "type": "rate_limit",
            "rate_limit_type": limit,
            **({"driver": driver} if driver else {}),
            "status": line["status"],
            "utilization": utilization,
            "resets_at": resets_at,
            "session": session["id"] if session else None,
            "source": "sdk",
        }
    )
    server.rate_limit_checked[limit] = server.log.board["rate_limits"][limit]["ts"]


def _worsened(last, line, utilization):
    if STATUS_RANK.get(line["status"], 0) > STATUS_RANK.get(last["status"], 0):
        return True
    prior = last["utilization"]
    return (
        utilization is not None
        and prior is not None
        and utilization - prior > POINT - EPSILON
    )


def send_state(send_id: str, state: str, reason: str | None = None) -> dict:
    """Build the same delivery event for individual and batched updates."""
    event = {"type": "subagent_send_state", "id": send_id, "state": state}
    if reason is not None:
        event["reason"] = reason
    return event


def record_subagent_sends(server: "Server", ids: list[str], delivered: bool) -> None:
    sends = server.log.board["subagent_sends"]
    for send_id in ids:
        item = sends.get(send_id)
        if item is None:
            if send_id in server.pending_subagent_sends:
                if delivered:
                    server.early_delivered_subagent_sends.add(send_id)
                else:
                    server.early_forwarded_subagent_sends.add(send_id)
            continue
        if item["state"] == "sent" or (
            not delivered and item["forwarded_ts"] is not None
        ):
            continue
        server.log.append(send_state(send_id, "sent" if delivered else "forwarded"))


async def deliver_reloaded_subagent_sends(server: "Server") -> None:
    from flotilla.telemetry.provider_incidents import holding

    pending = server.reloaded_subagent_sends
    if not pending:
        return
    delegates = server.log.board["delegates"]
    sends = server.log.board["subagent_sends"]
    pending.intersection_update(sends)
    blocked = set()
    for send_id in [sid for sid in sends if sid in pending]:
        item = sends[send_id]
        if item["state"] != "queued" or item["agent"] in delegates:
            pending.discard(send_id)
            continue
        child = (item["session"], item["agent"])
        if child in blocked:
            continue
        name, session = _session_entry(server.log.board, item["session"])
        link = server.link(name) if name is not None else None
        if name is None or name in server.busy or link is None or not link.connected:
            continue
        if not SessionView(session).running or holding(server, session):
            continue
        reply = await runner_call(
            server,
            session,
            {
                "op": "subagent_send",
                "id": item["id"],
                "agent_id": item["agent"],
                "text": item["text"],
                "retry": True,
            },
        )
        if not reply or not reply["ok"]:
            blocked.add(child)
            continue
        pending.discard(send_id)
        if item["state"] == "queued" and reply.get("via") != "hook":
            server.log.append(send_state(item["id"], "forwarded"))


def check_subagent_sends(server: "Server") -> None:
    """Fail forwarded sends that time out waiting for the parent's SendMessage."""
    delegates = server.log.board["delegates"]
    for item in list(server.log.board["subagent_sends"].values()):
        if item["state"] == "queued":
            if item["agent"] in delegates:
                continue
            name = server.log.name_of(item["session"])
            if item["id"] in server.reloaded_subagent_sends or name in server.reloading:
                continue
            if time.time() - epoch(item["ts"]) > FORWARD_SECONDS:
                server.log.append(send_state(item["id"], "failed", "not delivered"))
            continue
        if item["state"] != "forwarded":
            continue
        name = server.log.name_of(item["session"])
        session_id = server.log.session_ids.get(name) if name else None
        transcripts = server.transcripts.get(session_id) if session_id else None
        items = transcripts.main.chat.items if transcripts and transcripts.main else []
        if any(
            each["kind"] == "tool"
            and each["tool"] in MESSAGE_TOOLS
            and (each["ts"] or "") >= item["ts"]
            and (each.get("recipient") or message_recipient(each["input"]))
            == item["agent"]
            for each in items
        ):
            server.log.append(send_state(item["id"], "sent"))
        elif time.time() - epoch(item["forwarded_ts"]) > FORWARD_SECONDS:
            server.log.append(
                send_state(
                    item["id"],
                    "failed",
                    "the session did not forward it with SendMessage",
                )
            )


def _last_turn_reply(items: list[dict]) -> str:
    boundary = ("user", "message", "alert", "notice", "compaction")
    for item in reversed(items):
        kind = item.get("kind")
        if kind in boundary:
            break
        if kind == "assistant":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                return text
    return ""


def _child_agent_alert_body(
    name: str, title: str | None, status: str, body: str
) -> str:
    from flotilla.coordination.delegates import ALERT_ANSWER_BYTES

    label = f"{name} ({title})" if title else name
    text_body = body.strip()
    if status == "error":
        content = f"{label} error: {text_body}" if text_body else f"{label} failed."
    else:
        content = (
            f"{label}:\n{text_body}" if text_body else f"{label} finished its turn."
        )
    return _truncate(content, ALERT_ANSWER_BYTES, "\n… (truncated)")


def _cut_utf8(text: str, max_bytes: int) -> str:
    return _truncate(
        text, max_bytes, "\n… (truncated; call delegate_result for the full answer)"
    )


def _truncate(text, max_bytes, suffix):
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    cut = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{cut}{suffix}"


def _delegate_alert_body(line: dict) -> str:
    from flotilla.coordination.delegates import ALERT_ANSWER_BYTES

    status = line.get("status") or "done"
    answer = str(line.get("answer") or line.get("answer_head") or "").strip()
    error = line.get("error")
    parts: list[str] = []
    if error:
        parts.append(f"error: {error}")
    if answer:
        parts.append(answer)
    if not parts:
        parts.append(f"Delegate {line['id']} ended ({status}).")
    return _cut_utf8("\n".join(parts), ALERT_ANSWER_BYTES)


def _delegate_cost(
    server: "Server", caller_id: str, run_id: str, model: str | None, tokens: dict
) -> float | None:
    from flotilla.coordination.delegates import delegate_transcript_path
    from flotilla.lifecycle.transcripts import Transcript
    from flotilla.usage.prices import cost

    path = delegate_transcript_path(server.config.state, caller_id, run_id)
    if path.is_file():
        transcript = Transcript(path)
        transcript.update(None)
        usd = transcript.usage.result().get("cost_usd")
        if usd is not None:
            return usd
    if model and tokens:
        return cost(
            model,
            {
                "input": tokens.get("input", 0),
                "output": tokens.get("output", 0),
                "cache_write_5m": tokens.get("cache_write", 0),
                "cache_write_1h": 0,
                "cache_read": tokens.get("cache_read", 0),
            },
        )
    return None


def _fail_queued_delegate_sends(
    server: "Server", caller_id: str, run_id: str, status: str
) -> None:
    if status not in ("stopped", "timeout", "failed"):
        return
    reason = f"delegate {status}"
    for item in list(server.log.board["subagent_sends"].values()):
        if (
            item["session"] == caller_id
            and item["agent"] == run_id
            and item["state"] == "queued"
        ):
            server.log.append(send_state(item["id"], "failed", reason))


def _turn_value(line: dict, field: str):
    """Read a per-turn delta or the legacy runner's unprefixed value."""
    value = line.get(f"turn_{field}")
    return value if value is not None else line.get(field)


def _merge_token_counts(base: dict, delta: object) -> dict[str, int]:
    merged = {key: val for key, val in base.items() if isinstance(val, int)}
    if isinstance(delta, dict):
        for key, val in delta.items():
            if isinstance(val, int):
                merged[key] = merged.get(key, 0) + val
    return merged


def _merge_duration(previous, added):
    """Round cumulative delegate durations at every turn boundary."""
    return round(previous + float(added), 3)


def _merge_files(previous, added):
    """Preserve first-seen file order across delegate turns."""
    return list(dict.fromkeys([*previous, *added]))


# Per-turn reducer, empty delta factory, and the wire values that override a legacy aggregate.
_TURN_FIELDS = {
    "tokens": (_merge_token_counts, dict, lambda value: isinstance(value, dict)),
    "duration": (_merge_duration, float, lambda value: value is not None),
    "files_changed": (_merge_files, list, lambda value: value is not None),
}
_DELEGATE_METADATA = ("model", "acp_session_id", "native_session_id", "context")


def _buffer_stale_delegate_end(server: "Server", run_id: str, line: dict) -> None:
    """Save turn deltas from a stale delegate_end so the active turn keeps prior turns' stats."""
    if run_id not in server.delegate_stale_deltas:
        server.delegate_stale_deltas[run_id] = {
            "turns_added": 0,
            **{f"turn_{key}": empty() for key, (_, empty, _) in _TURN_FIELDS.items()},
        }
    bucket = server.delegate_stale_deltas[run_id]
    if isinstance(line.get("turns_added"), int):
        bucket["turns_added"] += line["turns_added"]
    for field, (merge, _, _) in _TURN_FIELDS.items():
        key = f"turn_{field}"
        if (value := _turn_value(line, field)) is not None:
            bucket[key] = merge(bucket[key], value)
    for field in _DELEGATE_METADATA:
        if line.get(field):
            bucket[field] = line[field]
    bucket["last_line"] = dict(line)


def _apply_stale_delegate_deltas(stale: dict | None, line: dict) -> dict:
    """Merge any buffered stale-turn deltas into an accepted delegate_end payload."""
    if stale is None:
        return line
    merged = dict(line)
    prior_turns = stale["turns_added"]
    if isinstance(line.get("turns_added"), int):
        merged["turns_added"] = prior_turns + line["turns_added"]
    elif prior_turns:
        merged["turns_added"] = prior_turns
    for field, (merge, empty, is_delta) in _TURN_FIELDS.items():
        key = f"turn_{field}"
        prior = stale[key]
        if not prior:
            continue
        value = line.get(key)
        # A legacy aggregate already includes previous turns. Only combine deltas.
        if is_delta(value) or line.get(field) is None:
            merged[key] = merge(prior, value or empty())
    for field in _DELEGATE_METADATA:
        if not merged.get(field) and stale.get(field):
            merged[field] = stale[field]
    return merged


def take_delegate_end(
    server: "Server", session_id: str, line: dict, *, alert: bool = True
) -> bool:
    """Buffer out-of-order turns until the active delegate turn completes."""
    from flotilla.coordination.board_alerts import queue_alert
    from flotilla.coordination.delegates import ANSWER_HEAD_CHARS

    run_id = line.get("id")
    if not isinstance(run_id, str):
        return False
    row = server.log.board["delegates"].get(run_id)
    turns = line.get("turns")
    if row is not None and _is_count(turns) and turns <= (row.get("turns") or 0):
        return False
    turn_seq = line.get("turn_seq")
    if turn_seq is not None and turn_seq < server.delegate_turn_seqs.get(run_id, 0):
        _buffer_stale_delegate_end(server, run_id, line)
        return False
    line = _apply_stale_delegate_deltas(
        server.delegate_stale_deltas.pop(run_id, None), line
    )
    if line.get("status") != "running":
        server.delegate_turn_seqs.pop(run_id, None)
    if row is None:
        return True
    name = server.log.name_of(row["session"]) or session_name(server, session_id)
    if row["status"] == "running":
        turn_tokens = line.get("turn_tokens")
        if isinstance(turn_tokens, dict):
            merged_tokens = _merge_token_counts(row["tokens"], turn_tokens)
        else:
            merged_tokens = dict(line.get("tokens") or row["tokens"])

        if line.get("turn_duration") is not None:
            total_duration = _merge_duration(
                float(row["duration"]), line["turn_duration"]
            )
        else:
            duration = line.get("duration")
            total_duration = float(row["duration"] if duration is None else duration)

        added_files = _turn_value(line, "files_changed")
        files = row["files_changed"]
        merged_files = (
            list(files) if added_files is None else _merge_files(files, added_files)
        )

        model = line.get("model") or row.get("model")
        cost_usd = line.get("cost_usd")
        if cost_usd is None:
            cost_usd = _delegate_cost(
                server, row["session"], run_id, model, merged_tokens
            )
        if cost_usd is None:
            cost_usd = row.get("cost_usd")
        answer_head = line.get("answer_head")
        if answer_head is None and isinstance(line.get("answer"), str):
            answer_head = line["answer"][:ANSWER_HEAD_CHARS]
        event: dict = {
            "type": "delegate_end",
            "id": run_id,
            "status": line["status"],
            "tokens": merged_tokens,
            "duration": total_duration,
            "cost_usd": cost_usd,
            "files_changed": merged_files,
            "answer_head": answer_head
            if answer_head is not None
            else (row.get("answer_head") or ""),
            "error": line.get("error"),
        }
        for field in ("turns", "turns_added"):
            value = line.get(field)
            if _is_count(value):
                event[field] = value
        if model:
            event["model"] = model
        if line.get("acp_session_id"):
            event["acp_session_id"] = line["acp_session_id"]
        if native_id := line.get("native_session_id") or line.get("acp_session_id"):
            event["native_session_id"] = native_id
        if line.get("context"):
            event["context"] = line["context"]
        server.log.append(event)
        _fail_queued_delegate_sends(server, row["session"], run_id, line["status"])
        if alert and row.get("notify_session", True) and name is not None:
            queue_alert(
                server,
                name,
                "delegate",
                _delegate_alert_body(line),
                meta={"id": run_id, "status": line["status"]},
            )
    waiter = server.delegate_waiters.pop(run_id, None)
    if waiter is not None:
        waiter.set()
    return True


def delegate_send_snapshot(row: dict) -> dict:
    return {
        "status": row["status"],
        "state": row["state"],
        "prompt_head": row.get("prompt_head") or "",
        "ended_ts": row.get("ended_ts"),
        "updated": row.get("updated"),
        "error": row.get("error"),
    }


def fail_delegate_launch(
    server: "Server",
    name: str,
    session: dict,
    run_id: str,
    error_msg: str,
    prev_state: dict | None = None,
    prev_turn_seq: int | None = None,
    turn_seq: int | None = None,
) -> None:
    """Clean up an already-logged delegate_start/send row when runner_call did not launch it, without alerting."""
    if prev_state is not None:
        if turn_seq is not None and server.delegate_turn_seqs.get(run_id, 0) > turn_seq:
            return
        stale = server.delegate_stale_deltas.pop(run_id, None)
        if prev_turn_seq is None:
            server.delegate_turn_seqs.pop(run_id, None)
        else:
            server.delegate_turn_seqs[run_id] = prev_turn_seq
        server.log.append({"type": "delegate_send_failed", "id": run_id, **prev_state})
        if prev_state.get("status") == "running":
            last_line = stale.get("last_line") if stale else None
            if last_line is not None and (
                prev_turn_seq is None
                or (last_line.get("turn_seq") or 0) >= prev_turn_seq
            ):
                restored_line = dict(last_line)
                for key in (
                    "turns_added",
                    *(f"turn_{field}" for field in _TURN_FIELDS),
                ):
                    if stale.get(key):
                        restored_line[key] = stale[key]
                take_delegate_end(
                    server, session.get("session_id") or "", restored_line, alert=True
                )
            elif stale is not None:
                server.delegate_stale_deltas[run_id] = stale
            return
    link = server.link(name)
    if link is not None and run_id in link.running_delegates:
        link.running_delegates.remove(run_id)
    if prev_state is not None:
        waiter = server.delegate_waiters.pop(run_id, None)
        if waiter is not None:
            waiter.set()
        return
    take_delegate_end(
        server,
        session.get("session_id") or "",
        {"id": run_id, "status": "failed", "error": error_msg},
        alert=False,
    )


def delegate_summary(run_id: str, source: dict, answer: str) -> dict:
    """Normalize a finished runner snapshot for the delegate_end handler."""
    payload = {
        "id": run_id,
        "status": source.get("status") or "stopped",
        "model": source.get("model"),
        "answer": answer,
        "error": source.get("error"),
        "acp_session_id": source.get("acp_session_id"),
        "native_session_id": source.get("native_session_id")
        or source.get("acp_session_id"),
    }
    for key in ("tokens", "duration", "files_changed"):
        if source.get(key) is not None:
            payload[key] = source[key]
    return payload


def reconcile_delegates(
    server: "Server", session_id: str, runner_delegates: object
) -> None:
    """Reconcile running board delegates against the runner's subscribe snapshot after a restart."""
    from flotilla.coordination import delegates

    name = session_name(server, session_id)
    session = BoardView(server.log.board).get(name)
    if session is None:
        return
    caller_id = session["id"]
    by_id = {
        item["id"]: item
        for item in (runner_delegates or ())
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    for run_id, row in list(server.log.board["delegates"].items()):
        if row["session"] != caller_id:
            continue
        if row["status"] != "running":
            _fail_queued_delegate_sends(server, caller_id, run_id, row["status"])
            continue
        info = by_id.get(run_id)
        if info is not None and info.get("running"):
            continue
        if info is None and run_id in server.pending_delegate_worktrees:
            continue
        meta = delegates.load_delegate_meta(
            delegates.delegate_meta_path(server.config.state, caller_id, run_id)
        )
        source = info or meta
        answer = (
            source.get("answer") if source else None
        ) or delegates.delegate_transcript_answer(
            server.config.state, caller_id, run_id
        )
        if source is not None and not source.get("running", False):
            event = delegate_summary(run_id, source, answer or "")
        elif info is None and meta is None:
            if run_id in server.pending_delegate_launches:
                continue
            event = {"id": run_id, "status": "stopped"}
            if answer:
                event["answer"] = answer
        else:
            continue
        take_delegate_end(server, session_id, event)
