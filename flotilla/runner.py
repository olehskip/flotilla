"""flotilla runner: one agent session behind a driver, driven over state/run/<session id>.sock and from its terminal."""

import asyncio
import json
import mimetypes
import os
import signal
import sys
import termios
import time
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import ClassVar as _ClassVar

import flotilla
from flotilla.coordination.delegates import DELEGATE_DRIVERS, DelegateManager
from flotilla.coordination.interactive_requests import (
    redact_secret_answers as _redact_secret_answers,
)
from flotilla.coordination.messages import epoch
from flotilla.drivers import DRIVERS, Driver
from flotilla.drivers.base import DriverError, NoQuestion, SessionConfig, cancel_task
from flotilla.infra.host import (
    git_revision,
    runner_pid_path,
    unlink_pid_file,
    write_pid_file,
)
from flotilla.infra.persistence import atomic_write
from flotilla.infra.timing import seconds
from flotilla.infra.uploads import image_path, upload_folders, uploaded_path
from flotilla.lifecycle import codebase_memory, inspector
from flotilla.log import now_ts
from flotilla.safety import native_spawn
from flotilla.safety.guardrails import GUARDRAIL_MODES
from flotilla.sdk import (
    ACTIVITY_CHARS,
    RunnerStatus,
    buffer_tool_output,
    socket_path,
)
from flotilla.server import REPO, SOCKET_LIMIT, Config, make_state

_REPLAY_FIELDS = (
    "phase phase_detail phase_since turn_finished_at thinking_detail ordinary_input "
    "compact_context models input_queue last_error"
)
TOOL_INPUT_CHARS = 120
TERMINAL_READ_BYTES = 65536
CTRL_C = "\x03"  # End the typed line without signalling the agent.
AUTO_CHECK_SECONDS = seconds("FLOTILLA_AUTO_CHECK_SECONDS", 1)
STARTUP_SUBSCRIBER_SECONDS = 5
TOOL_OUTPUT_SOCKET_BACKLOG_BYTES = 512 * 1024


def log_line(who: str, text: str) -> None:
    """Print one line of the conversation to the runner's log."""
    print(f"{time.strftime('%H:%M:%S')} {who}: {text}", flush=True)


def _upload_lines(text, uploads):
    """Resolve only existing upload references."""
    for line in text.split("\n"):
        value = image_path(line)
        yield line, uploaded_path(value, uploads) if value is not None else None


def uploaded_files(text: str, uploads: Path | Iterable[Path]) -> list[Path]:
    """Return all uploaded paths in a send."""
    return [path for _, path in _upload_lines(text, uploads) if path is not None]


def split_images(
    text: str, uploads: Path | Iterable[Path]
) -> tuple[str, list[tuple[str, bytes]]]:
    """Split out uploaded images, leaving missing or external paths in the text."""
    return _split_uploads(_upload_lines(text, uploads), [])


def _split_uploads(lines, files):
    """Read each already resolved upload and preserve the other lines."""
    kept, images = [], []
    for line, path in lines:
        if path is None:
            kept.append(line)
        else:
            files.append(path)
            images.append(
                (
                    mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                    path.read_bytes(),
                )
            )
    return "\n".join(kept), images


def _ok(**fields):
    """Build a successful socket reply."""
    return {"ok": True, **fields}


def _error(message, **fields):
    """Build a socket error reply."""
    return {"ok": False, "error": message, **fields}


def _delegate_error(count):
    """Report the delegate work a reload would stop."""
    noun = "delegate" if count == 1 else "delegates"
    return _error(f"stops {count} running {noun}", work=True, delegates=count)


class Runner(RunnerStatus):
    """The driver of one session, its socket, its terminal and whether it is busy."""

    def __init__(self, config: Config, driver: type[Driver], session: SessionConfig):
        """Keep the session's settings; nothing runs until run()."""
        self.config, self.session = config, session
        self.driver = driver(self.take)
        initial_guardrails = os.environ.get("FLOTILLA_GUARDRAILS", "off")
        if initial_guardrails in GUARDRAIL_MODES:
            self.driver.set_guardrails(initial_guardrails)
        self.native_spawn_supported = self.driver.capabilities().get(
            "native_spawn", False
        )
        if self.native_spawn_supported:
            initial = os.environ.get("FLOTILLA_NATIVE_SPAWN", "allow")
            if initial not in native_spawn.MODES:
                raise ValueError(f"invalid native spawn mode {initial!r}")
            self.driver.set_native_spawn(initial)
        self.socket = socket_path(config, session.session_id)
        self.lock = asyncio.Lock()
        super().__init__()
        self.running = self.ordinary_input = self._preserving_uploads = False
        self.commit = self.turn_finished_at = None
        self.startup_input: dict | None = None
        self.cancelled_switches: set[str] = set()
        self.stopped_pending: list[dict] = []
        self.accepted_initial_peers: set[str] = set()
        self.pending_upload_files: dict[str, list[Path]] = {}
        self.last_error = self.context = self.models = self.compact_context = None
        # Replay turn state and accepted sends to each new subscriber.
        self.rate_limits: dict[str, dict] = {}
        self.subagent_sends: dict[str, list[str]] = {
            "subagent_delivered": [],
            "subagent_forwarded": [],
        }
        self.input_queue: list[dict] = []
        self.subscribers: set[asyncio.StreamWriter] = set()
        self._subscribe_backlog: dict[asyncio.StreamWriter, int] = {}
        self.subscribed, self.done, self.ready = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        self.typed = ""
        self.code = self.auto_seconds = self._driver_reload_work = 0
        self.auto_tried: set[str] = set()
        self._tool_meta: dict[str, tuple[str | None, str | None]] = {}
        self._tool_outputs: dict[str, dict] = {}
        self._live_blocks: dict[tuple[str, int], dict] = {}
        state_dir = make_state(config)
        caller_name = os.environ.get("FLOTILLA_NAME") or session.session_id
        parts = os.get_exec_path()
        shim = str(REPO / "bin")
        rtk = parts[0] == str(REPO / "bin" / "rtk")
        shims = parts[1:] if rtk else parts
        self.shims = (
            {"docker": True, "ssh": True, "rtk": rtk}
            if shims and shims[0] == shim
            else None
        )
        self.rtk_filter = bool(
            (self.shims and rtk) or os.environ.get("FLOTILLA_RTK_FILTER") == "1"
        )
        self.delegates = DelegateManager(
            state_dir=state_dir,
            caller_id=session.flotilla_id or session.session_id,
            caller_name=caller_name,
            role=session.role,
            default_cwd=session.cwd,
            add_dirs=list(session.add_dirs),
            protected_paths=(
                str(state_dir.resolve()),
                str((config.home / "graph.json").resolve()),
            ),
            contract_prompt=_delegate_contract(session.append_file),
            emit=self._take_delegate,
        )

    def _take_delegate(self, event: dict) -> None:
        """Handle events emitted by DelegateManager without clobbering driver reload_work."""
        if event["type"] == "reload_work":
            return self.broadcast(
                {"type": "reload_work", "count": self.total_reload_work()}
            )
        if event["type"] == "running_delegates":
            return self.broadcast(event)
        if event["type"] in ("rate_limit", "error"):
            private = ("incident_source", "provider_account_hold", "provider_quota")
            event = {key: value for key, value in event.items() if key not in private}
        self.take(event)

    def total_reload_work(self) -> int:
        """Return total background work from both the session driver and running delegates."""
        return self._driver_reload_work + self.delegates.reload_work()

    def attached_mcp_servers(self) -> list[str]:
        """Return the names of MCP servers attached at driver launch."""
        launch = getattr(self.driver, "launch", None)
        raw = launch.get("mcp") if isinstance(launch, dict) else None
        return (
            [str(server) for server in raw if isinstance(server, str) and server]
            if isinstance(raw, list)
            else []
        )

    def _runner_config(self) -> dict:
        """Return the live runner configuration reported on subscribe and status replies."""
        return {
            "role": self.session.role,
            "codebase_memory": bool(self.session.codebase_memory),
            "rtk_filter": bool(self.rtk_filter),
            "mcp_servers": self.attached_mcp_servers(),
        }

    def _clear_turn(self):
        """Discard replay buffers at the end of a turn."""
        self._tool_meta.clear()
        self._tool_outputs.clear()
        self._live_blocks.clear()

    def _status_event(self, event):
        """Reset turn state on a driver status change."""
        was_busy = self.busy
        status = self.set_status(event["busy"], event["phase"], event.get("detail"))
        if self.busy:
            if not was_busy:
                self._live_blocks.clear()
            self.last_error = self.compact_context = None
        else:
            self._clear_turn()
            log_line("result", "idle")
        return status

    def _message(self, event):
        """Track main-thread tool metadata and finished text blocks."""
        item = event["message"]
        if item["agent"] is None:
            if item["kind"] in ("assistant", "thinking"):
                self._live_blocks.clear()
                if item["kind"] == "assistant":
                    log_line("assistant", item["text"])
            elif item["kind"] == "tool_use":
                shown = json.dumps(item["input"], ensure_ascii=False)
                self._tool_meta[item["id"]] = (item["tool"], shown[:ACTIVITY_CHARS])
                log_line("tool", f"{item['tool']} {shown[:TOOL_INPUT_CHARS]}")
            elif item["kind"] == "tool_result":
                self._tool_meta.pop(item["id"], None)
                self._tool_outputs.pop(item["id"], None)
        return event

    def _tool_output(self, event):
        """Cap the outgoing delta and retain the bounded replay text."""
        return buffer_tool_output(self._tool_outputs, event, metadata=self._tool_meta)

    def _queue(self, event):
        """Release uploads as the driver dequeues their sends."""
        self.input_queue = event["items"]
        if self.running and not self._preserving_uploads and self.pending_upload_files:
            refs = set(self._queued_refs())
            for ref in list(self.pending_upload_files):
                if ref not in refs:
                    self._unlink_uploads(self.pending_upload_files.pop(ref, ()))
        return event

    def _queued_refs(self):
        """Return queued user send ids."""
        return (
            item["ref"]
            for item in self.input_queue
            if item.get("kind") == "user" and item.get("ref") is not None
        )

    def _driver_error(self, event):
        """Surface driver failure and release any startup waiter."""
        if event.get("ended"):
            self.driver.finish_startup_input(event["text"])
        self.last_error = {**event, "id": uuid.uuid4().hex, "ts": now_ts()}
        log_line("error", event["text"])
        if event.get("ended"):
            self._clear_turn()
            self.code = 1
            self.done.set()
        return self.last_error

    _EVENTS: _ClassVar = {
        "status": _status_event,
        "message": _message,
        "tool_output": _tool_output,
        "input_queue": _queue,
        "error": _driver_error,
    }

    def take(self, event: dict) -> None:
        """Track driver events and broadcast the resulting updates."""
        kind = event["type"]
        if handler := self._EVENTS.get(kind):
            event = handler(self, event)
            if event is None:
                return
        elif kind in self.subagent_sends:
            self.subagent_sends[kind] += event["ids"]
            log_line(kind.removeprefix("subagent_"), ", ".join(event["ids"]))
        else:
            match kind:
                case "startup_input":
                    self.startup_input = {
                        "ok": event["error"] is None,
                        "error": event["error"],
                    }
                    return
                case "compact_context":
                    self.compact_context = event["used"]
                case "usage":
                    self.context = event["context"]
                case "rate_limit":
                    self.rate_limits[event["rate_limit_type"]] = event
                case "models":
                    event = self.models = {**event, "reported_ns": time.time_ns()}
                case "reload_work":
                    raw = event.get("count")
                    if isinstance(raw, int) and not isinstance(raw, bool):
                        self._driver_reload_work = max(0, raw)
                    event = {**event, "count": self.total_reload_work()}
                case "delegate_end":
                    log_line("delegate", f"{event['id']} {event['status']}")
                case "question":
                    for question in event["questions"]:
                        labels = ", ".join(
                            option["label"] for option in question["options"]
                        )
                        log_line("question", f"{question['question']} [{labels}]")
                case "question_closed":
                    suffix = f" ({event['answer']})" if event.get("answer") else ""
                    log_line(kind, f"{event['id']} {event['reason']}{suffix}")
                case "delta" | "block_end":
                    self._advance_stream(
                        event, self._live_blocks, self.broadcast, self._stream_status
                    )
                    return
        self.broadcast(event)

    def _stream_status(self, busy, phase):
        """Broadcast the phase inferred from the live stream."""
        self.broadcast(self.set_status(busy, phase))

    def set_status(self, busy: bool, phase: str, detail: str | None = None) -> dict:
        """Track the live phase and return its subscriber status event."""
        prev_busy, prev_phase, prev_detail = self.busy, self.phase, self.phase_detail
        event = self._change_phase(busy, phase, detail)
        if prev_busy and not busy:
            self.turn_finished_at = time.time()
            event["turn_finished_at"] = self.turn_finished_at
        if (
            self.phase_detail
            and phase == "retrying"
            and (phase != prev_phase or self.phase_detail != prev_detail)
        ):
            log_line("retrying", self.phase_detail)
        return event

    def broadcast(self, line: dict) -> None:
        """Write a line to subscribers and detach sockets stalled on tool output."""
        # Live subscribers and reconnects must use the same phase start time.
        if line["type"] == "status" and self.phase_since is not None:
            line = {**line, "phase_since": self.phase_since}
        data = json.dumps(line, default=str).encode() + b"\n"
        tool_output = line["type"] == "tool_output"
        for writer in list(self.subscribers):
            if writer.is_closing():
                self.subscribers.discard(writer)
            elif tool_output and writer.transport.get_write_buffer_size() + len(
                data
            ) > (
                TOOL_OUTPUT_SOCKET_BACKLOG_BYTES
                + self._subscribe_backlog.get(writer, 0)
            ):
                self.subscribers.discard(writer)
                writer.transport.abort()
            else:
                writer.write(data)

    def _unlink_uploads(self, paths: Iterable[Path]) -> None:
        """Unlink uploaded files that no remaining queued user send still references."""
        retained = {
            path for queued in self.pending_upload_files.values() for path in queued
        }
        for path in paths:
            if path not in retained:
                path.unlink(missing_ok=True)

    async def send(
        self, text: str, who: str, *, startup: bool = False, ref: str | None = None
    ) -> None:
        """Send input and keep queued uploads until the driver dequeues them."""
        uploads = upload_folders(
            self.config.state, self.session.flotilla_id, self.session.session_id
        )
        files = []
        text, images = _split_uploads(_upload_lines(text, uploads), files)
        log_line(who, text + "".join(f" [image {kind}]" for kind, _ in images))
        await self.driver.send_with_ref(text, images, ref)
        if not startup:
            self.note_ordinary_input()
        if files and ref is not None and ref in self._queued_refs():
            self.pending_upload_files[ref] = files
        elif files:
            self._unlink_uploads(files)

    def note_ordinary_input(self) -> None:
        """Indicate that a normal send followed any startup input."""
        if not self.ordinary_input:
            self.ordinary_input = True
            self.broadcast({"type": "ordinary_input"})

    def _inspect(self, request):
        """Only expose launch evidence to the owning session."""
        if request.get("owner") != self.session.flotilla_id:
            return {"ok": False}
        run_id = request.get("delegate")
        launch = (
            self.delegates.launch_evidence(run_id)
            if run_id
            else getattr(self.driver, "launch", None)
        )
        if (
            launch
            and (text := launch.get("appendix"))
            and inspector.SENSITIVE.search(text)
        ):
            launch = {**launch, "appendix": None, "withheld": True}
        return _ok(launch=launch, shims=self.shims if launch else None)

    def _set_auto(self, request):
        """Update the background delay without waiting on the driver."""
        delay = request["seconds"]
        if delay != self.auto_seconds:
            log_line(
                "runner",
                f"move calls to the background after {delay:g} s"
                if delay
                else "auto background off",
            )
        self.auto_seconds = delay
        return _ok()

    def _set_mode(self, request):
        """Validate live policy changes before applying them."""
        mode = request.get("mode")
        if request["op"] == "set_native_spawn":
            if mode not in native_spawn.MODES:
                return _error(f"invalid native spawn mode {mode!r}")
            if not self.native_spawn_supported:
                return _error("native spawn unsupported")
            self.driver.set_native_spawn(mode)
        else:
            if mode not in GUARDRAIL_MODES:
                return _error(f"invalid guardrail mode {mode!r}")
            if mode != self.driver.guardrails_mode:
                log_line("runner", f"guardrails {mode}")
            self.driver.set_guardrails(mode)
        return _ok()

    def _status_fields(self):
        """Share live runner identity between status and subscription replies."""
        return {
            "busy": self.busy,
            "runner_commit": self.commit,
            "runner_config": self._runner_config(),
        }

    def _subscribe(self, request, writer):
        """Register a subscriber and snapshot the live turn."""
        driver = self.driver
        if request.get("guardrails") in GUARDRAIL_MODES:
            driver.set_guardrails(request["guardrails"])
        if (
            self.native_spawn_supported
            and request.get("native_spawn") in native_spawn.MODES
        ):
            driver.set_native_spawn(request["native_spawn"])
        self.subscribers.add(writer)
        self.subscribed.set()
        self._driver_reload_work = driver.reload_work()
        return {
            "ok": True,
            **(
                {"native_spawn": driver.native_spawn_mode}
                if self.native_spawn_supported
                else {}
            ),
            **self._status_fields(),
            **{key: getattr(self, key) for key in _REPLAY_FIELDS.split()},
            "stop_for_compact": True,
            "hibernate_safe": True,
            "add_dirs": self.session.add_dirs,
            "questions": driver.open_questions(),
            "tool_outputs": [dict(entry) for entry in self._tool_outputs.values()],
            "live_blocks": [dict(entry) for entry in self._live_blocks.values()],
            "rate_limits": list(self.rate_limits.values()),
            "background_tasks": driver.background_tasks(),
            "running_subagents": driver.running_subagents(),
            "running_delegates": self.delegates.running_ids(),
            "delegates": self.delegates.snapshot(),
            "delegate_drivers": DELEGATE_DRIVERS,
            "reload_work": self.total_reload_work(),
            "movable_tools": driver.movable_tools(),
            "accepted_initial_peers": sorted(self.accepted_initial_peers),
            **self.subagent_sends,
        }

    async def _answer_question(self, request):
        """Capture secret labels before answering closes the question."""
        qid, answers = request["id"], request["answers"]
        question = next(
            (q for q in self.driver.open_questions() if q.get("id") == qid), None
        )
        await self.driver.answer(qid, answers)
        log_line(
            "answers",
            json.dumps(_redact_secret_answers(question, answers), ensure_ascii=False),
        )
        return _ok()

    async def _send_user(self, request):
        """Echo the accepted send id."""
        await self.send(request["text"], "user", ref=request["id"])
        return {"ok": True, "id": request["id"]}

    async def _peer(self, request):
        """Deduplicate initial peer delivery."""
        meta = request["meta"]
        initial_id = meta["id"] if request.get("initial_delivery") else None
        if initial_id not in self.accepted_initial_peers:
            log_line("peer", request["text"])
            await self.driver.peer(request["text"], meta)
            if initial_id is not None:
                self.accepted_initial_peers.add(initial_id)
            self.note_ordinary_input()
        return _ok()

    async def _subagent_send(self, request):
        """Track whether the message went through the main agent."""
        send = (
            self.driver.retry_subagent_send
            if request.get("retry")
            else self.driver.subagent_send
        )
        via = await send(request["agent_id"], request["text"], request["id"])
        log_line(
            "held" if via == "hook" else "forward",
            f"{request['agent_id']}: {request['text']}",
        )
        if via == "main":
            self.note_ordinary_input()
        return _ok(via=via)

    async def _background_tool(self, request):
        """Measure elapsed time before the driver moves the tool."""
        tid = request["tool_use_id"]
        ran = self.ran_seconds(tid)
        moved = await self.driver.background_tool(tid)
        if moved:
            log_line("runner", f"moved {tid} to the background")
        return _ok(backgrounded=moved, after_seconds=ran)

    async def _reconfigure(self, request):
        """End the runner on failed resume or effort change."""
        driver, op = self.driver, request["op"]
        if op == "set_effort" and not driver.capabilities()["set_effort"]:
            return _error(f"the {driver.name} driver cannot switch effort")
        try:
            if op == "restart":
                log_line("runner", "restarting with resume")
                await driver.resume(self.session.session_id)
            elif op == "set_effort":
                log_line("runner", f"switching effort to {request['effort']}")
                await driver.set_effort(request["effort"])
                self.session.effort = request["effort"]
            else:
                await driver.set_model(request["model"])
                self.session.model = request["model"]
        except DriverError:
            if op != "set_model":
                self.running = False
                self.done.set()
            raise
        return _ok()

    async def _reload(self, request):
        """Recheck queued work after the driver's asynchronous probe."""
        count = self.delegates.reload_work()
        if not request["interrupt"]:
            if request.get("check_work"):
                if self.busy:
                    return _error("a turn is running", busy=True)
                if self.input_queue or self.driver.open_questions():
                    return _error("pending input or open question", busy=True)
                if count > 0:
                    return _delegate_error(count)
                if await self.driver.check_reload_work() > 0:
                    return _error("background work is running", work=True)
                if self.input_queue or self.driver.open_questions():
                    return _error("pending input or open question", busy=True)
                count = self.delegates.reload_work()
            if count > 0:
                return _delegate_error(count)
            if self.busy:
                return _error("a turn is running", busy=True)
        self.running = False
        await self.delegates.stop_all()
        try:
            await self.driver.stop_for_reload(self.busy and request["interrupt"])
        except DriverError:
            self.running = True
            raise
        self._stopped()
        return {"ok": True, **self.subagent_sends}

    def _stopped(self):
        """Signal successful shutdown after both driver and delegates stop."""
        log_line("runner", "stopped")
        self.done.set()

    def _preserve_inputs(self):
        """Transfer queued sends and upload ownership to serve for an agent switch."""
        self._preserving_uploads = True
        pending = self.driver.drain_queued_inputs() or self.input_queue
        self.stopped_pending = [
            {"kind": item["kind"], "ref": item["ref"]}
            for item in pending
            if item.get("kind") in ("user", "peer") and item.get("ref") is not None
        ]
        for item in self.stopped_pending:
            if item["kind"] == "user":
                self.pending_upload_files.pop(item["ref"], None)
        return self.stopped_pending

    async def _stop(self, request):
        """Transfer queued messages before stopping for a replacement."""
        compact = request["op"] == "stop_for_compact" or request.get("preserve_inputs")
        if request.get("switch_id") in self.cancelled_switches:
            return _error("switch cancelled by serve")
        if request.get("switch_agent") and self.delegates.running_ids():
            return _error("wait for running delegates before switching agent")
        if compact and self.busy and not request["interrupt"]:
            return _error("a turn is running", busy=True)
        limit = request.get("min_context") if compact else None
        if limit is not None and (
            self.compact_context is None or self.compact_context < limit
        ):
            return _error("context changed", context_changed=True)
        if request.get("switch_agent") or request.get("preserve_inputs"):
            pending = self._preserve_inputs()
            if pending and request.get("switch_id"):
                atomic_write(
                    self.socket.with_suffix(".pending.json"),
                    json.dumps({"id": request["switch_id"], "pending_inputs": pending}),
                )
            self.running = False
            try:
                if compact and self.busy:
                    await self.driver.interrupt()
            finally:
                await self.driver.stop()
                await self.delegates.stop_all()
                self._stopped()
        else:
            pending = []
            if compact and self.busy:
                await self.driver.interrupt()
            self.running = False
            await self.delegates.stop_all()
            await self.driver.stop()
            for paths in list(self.pending_upload_files.values()):
                for path in paths:
                    path.unlink(missing_ok=True)
            self.pending_upload_files.clear()
            self._stopped()
        return _ok(pending_inputs=pending)

    _IMMEDIATE: _ClassVar = {
        "inspector": _inspect,
        "set_auto_background": _set_auto,
        "set_guardrails": _set_mode,
        "set_native_spawn": _set_mode,
    }
    _UNLOCKED: _ClassVar = {
        "answer": _answer_question,
        "delegate_start": lambda self, req: self.delegates.start(req),
        "delegate_send": lambda self, req: self.delegates.send(req),
        "delegate_stop": lambda self, req: self.delegates.stop(req["id"]),
    }
    _LOCKED: _ClassVar = {
        "send": _send_user,
        "peer": _peer,
        "subagent_send": _subagent_send,
        "background_tool": _background_tool,
        "set_model": _reconfigure,
        "set_effort": _reconfigure,
        "restart": _reconfigure,
        "stop": _stop,
        "stop_for_compact": _stop,
        "stop_for_reload": _reload,
        "interrupt": lambda self, req: self.driver.interrupt(),
        "stop_task": lambda self, req: self.driver.stop_subagent(req["task_id"]),
    }

    async def answer(self, request: dict, writer: asyncio.StreamWriter) -> dict:
        """Route socket requests by startup and locking requirements."""
        op = request["op"]
        key = op if isinstance(op, str) else None
        if handler := self._IMMEDIATE.get(key):
            return handler(self, request)
        await self.ready.wait()
        if handler := self._UNLOCKED.get(key):
            if op in ("delegate_start", "delegate_send") and not self.running:
                return _error("runner is stopping")
            return await handler(self, request)
        if op == "startup_status":
            return {"ok": self.running, "input": self.startup_input}
        if op == "status" and (switch_id := request.get("cancel_switch")) is not None:
            self.cancelled_switches.add(switch_id)
            return {
                "ok": self.running,
                "stopping": not self.running,
                "done": self.done.is_set(),
                "pending_inputs": list(self.stopped_pending),
            }
        if op == "subscribe":
            return self._subscribe(request, writer)
        if op == "tasks":
            return _ok(
                running=self.driver.running_subagents(),
                background_tasks=self.driver.background_tasks(),
                running_delegates=self.delegates.running_ids(),
            )
        if op == "delegate_start_status":
            return _ok(started=self.delegates.start_status(request["id"]))
        async with self.lock:
            if not self.running:
                return _error("runner is stopping")
            if op == "status":
                return _ok(
                    **self._status_fields(),
                    session_id=self.session.session_id,
                    cwd=self.session.cwd,
                    model=self.session.model,
                    effort=self.session.effort,
                    context=self.context,
                    driver=self.driver.name,
                    capabilities=self.driver.capabilities(),
                )
            if handler := self._LOCKED.get(key):
                result = await handler(self, request)
                return {"ok": True} if op in ("interrupt", "stop_task") else result
            return _error(f"unknown op {op}")

    def ran_seconds(self, tool_use_id: str) -> float | None:
        """Return how long a movable call has run since the agent registered it, or None if it is not movable."""
        for call in self.driver.movable_tools():
            if call["tool_use_id"] == tool_use_id:
                return round(time.time() - epoch(call["since"]), 1)
        return None

    async def auto_background(self) -> None:
        """Try each movable call once after auto_seconds and notify subscribers."""
        while True:
            await asyncio.sleep(AUTO_CHECK_SECONDS)
            calls = self.driver.movable_tools()
            self.auto_tried &= {call["tool_use_id"] for call in calls}
            if not self.auto_seconds:
                continue
            for call in calls:
                tool_use_id = call["tool_use_id"]
                ran = time.time() - epoch(call["since"])
                if tool_use_id in self.auto_tried or ran < self.auto_seconds:
                    continue
                self.auto_tried.add(tool_use_id)
                try:
                    async with self.lock:
                        if not self.running:
                            return
                        ran = self.ran_seconds(tool_use_id)
                        if ran is None:
                            continue
                        moved = await self.driver.background_tool(tool_use_id)
                except DriverError as error:
                    log_line(
                        "error", f"moving {tool_use_id} to the background: {error}"
                    )
                    continue
                if not moved:
                    continue
                log_line(
                    "runner",
                    f"moved {call['tool']} {tool_use_id} to the background after {ran:g} s",
                )
                self.broadcast(
                    {
                        "type": "tool_backgrounded",
                        "tool_use_id": tool_use_id,
                        "tool": call["tool"],
                        "by": "auto",
                        "after_seconds": ran,
                    }
                )

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Reply to JSON lines until the client disconnects."""
        try:
            while line := await reader.readline():
                request = json.loads(line)
                try:
                    reply = await self.answer(request, writer)
                except NoQuestion as error:
                    reply = _error(str(error), code="no_question")
                except DriverError as error:
                    reply = _error(str(error))
                op = request["op"]
                if op == "peer" and request.get("initial_delivery") and reply["ok"]:
                    self.broadcast(
                        {"type": "initial_peer_accepted", "id": request["meta"]["id"]}
                    )
                writer.write(
                    json.dumps({"type": "reply", "op": op, **reply}).encode() + b"\n"
                )
                if op == "subscribe" and reply["ok"]:
                    self._subscribe_backlog[writer] = (
                        writer.transport.get_write_buffer_size()
                    )
                await writer.drain()
                self._subscribe_backlog.pop(writer, None)
        except ConnectionError:
            pass
        finally:
            self._subscribe_backlog.pop(writer, None)
            self.subscribers.discard(writer)
            writer.close()

    def read_terminal(self) -> None:
        """Send each line typed into the terminal as a user message; Ctrl-C drops the line and interrupts the turn."""
        data = os.read(sys.stdin.fileno(), TERMINAL_READ_BYTES)
        if not data:
            asyncio.get_running_loop().remove_reader(sys.stdin.fileno())
            return
        *lines, self.typed = (self.typed + data.decode(errors="replace")).split("\n")
        for line in lines:
            if line.strip():
                asyncio.create_task(self.locked(self.send, line, "terminal"))
        if CTRL_C in self.typed:
            self.typed = ""
            log_line("runner", "interrupt")
            asyncio.create_task(self.locked(self.driver.interrupt))

    async def locked(self, action, *args) -> None:
        """Run a driver action of the terminal under the lock, unless the runner is stopping."""
        async with self.lock:
            if self.running:
                await action(*args)

    async def start_driver(self) -> bool:
        """Cancel incomplete driver startup when the runner is asked to exit."""
        starting = asyncio.create_task(self.driver.start(self.session))
        stopping = asyncio.create_task(self.done.wait())
        try:
            await asyncio.wait(
                (starting, stopping), return_when=asyncio.FIRST_COMPLETED
            )
            if self.done.is_set():
                await cancel_task(starting)
                await self.driver.stop()
                return False
            await starting
            return True
        finally:
            await cancel_task(stopping)

    async def wait_subscriber(self) -> bool:
        """Wait for a subscriber or timeout, returning False if interrupted by shutdown."""
        tasks = [
            asyncio.create_task(event.wait()) for event in (self.subscribed, self.done)
        ]
        try:
            await asyncio.wait(
                tasks,
                timeout=STARTUP_SUBSCRIBER_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return not self.done.is_set()

    async def run(self, prompt: str | None = None) -> int:
        """Run until stop, a signal or driver exit; send any prompt after the first subscription or timeout."""
        self.commit = await git_revision(REPO)
        (make_state(self.config) / "run").mkdir(mode=0o700, exist_ok=True)
        try:
            _, writer = await asyncio.open_unix_connection(self.socket)
            writer.close()
            print(
                f"refused: a runner for {self.session.session_id} already runs",
                file=sys.stderr,
            )
            return 2
        except (FileNotFoundError, ConnectionRefusedError):
            self.socket.unlink(missing_ok=True)
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(signum, self.done.set)
        suffix = " (resume)" if self.session.resume else ""
        log_line(
            "runner",
            f"{self.driver.name} session {self.session.session_id} in {self.session.cwd}{suffix}",
        )
        log_line("runner", f"flotilla from {Path(flotilla.__file__).parent}")
        server = await asyncio.start_unix_server(
            self.handle_client, self.socket, limit=SOCKET_LIMIT
        )
        self.socket.chmod(0o600)
        pid_path = runner_pid_path(self.config, self.session.session_id)
        write_pid_file(
            pid_path, os.getpid(), cmd="runner", session_id=self.session.session_id
        )
        if os.environ.get("FLOTILLA_RTK_FILTER") == "1":
            os.environ["FLOTILLA_RUNNER_PID"] = str(os.getpid())
        try:
            if not await self.start_driver():
                return self.code
            self.running = True
        finally:
            if not self.running:
                server.close()
                self.socket.unlink(missing_ok=True)
                unlink_pid_file(pid_path, expected_pid=os.getpid())
        self.ready.set()
        auto = asyncio.create_task(self.auto_background())
        terminal = sys.stdin.fileno() if sys.stdin.isatty() else None
        if terminal is not None:
            saved = termios.tcgetattr(terminal)
            mode = termios.tcgetattr(terminal)
            mode[3] &= ~termios.ISIG
            mode[6][termios.VEOL] = CTRL_C.encode()
            termios.tcsetattr(terminal, termios.TCSANOW, mode)
            loop.add_reader(terminal, self.read_terminal)
        try:
            if prompt:
                async with self.lock:
                    if await self.wait_subscriber():
                        self.driver.startup_input_pending = True
                        try:
                            await self.send(prompt, "user", startup=True)
                        except (DriverError, OSError) as error:
                            self.driver.finish_startup_input(str(error))
                            self.take({"type": "error", "text": str(error)})
            await self.done.wait()
        finally:
            try:
                if terminal is not None:
                    termios.tcsetattr(terminal, termios.TCSANOW, saved)
                auto.cancel()
                server.close()
                self.socket.unlink(missing_ok=True)
                running, self.running = self.running, False
                await self.delegates.stop_all()
                if running:
                    await self.driver.stop()
            finally:
                unlink_pid_file(pid_path, expected_pid=os.getpid())
        return self.code


def _delegate_contract(append_file: Path | None) -> str | None:
    """Extract the caller's tool/rules contract section from append_file for delegate system prompts."""
    if append_file is None:
        return None
    try:
        text = append_file.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    for index, line in enumerate(lines[1:], start=1):
        if line.startswith("# "):
            text = "\n".join(lines[:index])
            break
    marker = "## The tools"
    pos = text.find(marker)
    return text[pos:].strip() if pos != -1 else text.strip()


def run(config: Config, session_id: str, options: dict) -> int:
    """Run flotilla runner for a session in the current folder, with the options of the command line."""
    prompt = options.get("--prompt")
    if "--prompt-file" in options:
        prompt_path = Path(options["--prompt-file"])
        try:
            with prompt_path.open("r", encoding="utf-8", newline="") as file:
                prompt = file.read()
        finally:
            prompt_path.unlink(missing_ok=True)
    append_file = options.get("--append-file")
    session = SessionConfig(
        session_id=session_id,
        cwd=os.getcwd(),
        serve_socket=config.state / "flotilla.sock",
        model=options.get("--model"),
        effort=options.get("--effort"),
        append_file=Path(append_file).absolute() if append_file else None,
        role=options.get("--role", "worker"),
        add_dirs=options["--add-dirs"].split(os.pathsep)
        if "--add-dirs" in options
        else [],
        flotilla_id=os.environ.get("FLOTILLA_ID"),
        resume="--resume" in options,
        native_auto_compact=json.loads(
            os.environ.get("FLOTILLA_NATIVE_AUTO_COMPACT", "null")
        ),
        codebase_memory=os.environ.get(codebase_memory.ENV_VAR) == "1",
    )
    runner = Runner(config, DRIVERS[options.get("--driver", "claude")], session)
    return asyncio.run(runner.run(prompt))
