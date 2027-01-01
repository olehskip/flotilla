"""Board session lifecycle, queue, transcript, memory, and CLI controls."""

import asyncio
import base64
import binascii
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from flotilla.coordination.board_alerts import (
    deliver_alerts,
    forgotten_alerts,
    graph_alerts,
    renamed_alerts,
    summary_alerts,
)
from flotilla.coordination.graph import (
    ANY,
    add_speaks_to,
    contract_text,
    is_pair,
    load_edges,
    normalize_edges,
    rename_in_edges,
    save_edges,
)
from flotilla.coordination.messages import epoch, flotilla_items
from flotilla.coordination.say import peer_meta
from flotilla.coordination.sends import item_view, normalized, queue_send
from flotilla.infra.host import (
    Processes,
    agent_commands,
    live_runner_pid,
    proc_start_ticks,
    runner_log_path,
    runner_pid_path,
    scope_unit_name,
    spawn_detached,
    systemd_scope_available,
)
from flotilla.infra.timing import seconds
from flotilla.infra.uploads import image_path, upload_folder, uploaded_path
from flotilla.lifecycle import codebase_memory, worktrees
from flotilla.lifecycle.agents import EFFORTS, session_role
from flotilla.lifecycle.auto_reload import merge_reload_notices
from flotilla.lifecycle.chat import one_line
from flotilla.lifecycle.chat_timeline import project as project_chat_timeline
from flotilla.lifecycle.compaction_events import history as compaction_history
from flotilla.lifecycle.compaction_events import safe_item
from flotilla.lifecycle.doing import (
    AGENT_TOOLS,
    SUBAGENT_SECONDS,
    SubagentWatch,
    claude_context,
    recent_subagents,
    subagent_meta,
)
from flotilla.lifecycle.git_work import public_activity, tool_key
from flotilla.lifecycle.harness import harness_fingerprint
from flotilla.lifecycle.lifecycle_policy import pending_action
from flotilla.lifecycle.memory import (
    INDEX,
    apply_changes,
    check_name,
    current,
    index_line,
    open_folder,
    read_memory,
    with_fields,
    with_line,
    without_file,
)
from flotilla.lifecycle.memory import Refused as MemoryRefused
from flotilla.lifecycle.settings_schema import (
    BY_KEY,
    CHILD,
    SessionSettings,
    child_values,
)
from flotilla.lifecycle.transcripts import Transcript
from flotilla.log import BoardView, SessionView, _optional, _pick, format_ts, now_ts
from flotilla.safety.guardrails import GUARDRAIL_MODES, GuardrailMode, effective_mode
from flotilla.sdk import (
    REPLY_SECONDS,
    delegate_summary,
    has_transcript_source,
    is_sdk,
    publish_live,
    record_subagent_sends,
    runner_call,
    runner_conflict,
    schedule_task,
    send_state,
    socket_path,
)
from flotilla.server import (
    NAME,
    NAME_MAX,
    NAME_RULE,
    Server,
    driver_capabilities,
    runner_env,
)
from flotilla.usage.usage import total_cost

# How long a stop waits for the runner to exit, and a resume or reload for it to start.
EXIT_SECONDS = seconds("FLOTILLA_EXIT_SECONDS", 60)
START_SECONDS = seconds("FLOTILLA_START_SECONDS", 120)
# Seconds to wait for a runner's restart, which reconnects Claude.
RESTART_SECONDS = seconds("FLOTILLA_RESTART_SECONDS", 90)
WAIT_STEP = 0.5
# How long a tool item without a result holds the chat cursor.
OPEN_TOOL_SECONDS = 600
# Seconds before an AskUserQuestion absent from a running SDK runner's open questions counts as dead.
QUESTION_GRACE_SECONDS = 5
LATER_TURN_KINDS = ("user", "compaction", "message", "alert", "notice")
SAME_TURN_KINDS = ("assistant", "thinking", "tool")
QUEUE_ITEMS = 50
FLAG = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
FLAG_RULE = "flag must match [a-z0-9][a-z0-9_-]{0,23}"
MAX_FLAGS = 8
SUMMARY_CHARS = 2000
MAX_DRAFT_BYTES = 20 * 1024
MAX_MATCHES = 200
SNIPPET_CHARS = 160
MAX_IMAGE_BYTES = 20 * 1024 * 1024
# The file name endings Claude's Read tool knows each image type by; the first is added to a name without one.
IMAGE_SUFFIXES = {
    "image/png": (".png",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/gif": (".gif",),
    "image/webp": (".webp",),
}
IMAGE_TYPES = tuple(IMAGE_SUFFIXES)
IMAGE_BY_SUFFIX = {
    suffix: kind for kind, suffixes in IMAGE_SUFFIXES.items() for suffix in suffixes
}
UPLOAD_NAME_CHARS = 80
UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
MEMORY_TRASH = "memory-trash"
MEMORY_CHANGES = ("memory_write", "memory_delete")


class Refused(Exception):
    """A request flotilla declines; the reason is the message."""


class Unknown(Refused):
    """A request naming a session the board does not have."""


class Failed(Exception):
    """A request that started and did not succeed; the reason is the message."""


@dataclass
class Live:
    """A session as the host shows it now: its runner PID, its agent process, and /proc reader."""

    name: str
    session: dict
    runner_pid: int | None
    agent_pid: int | None
    processes: Processes

    def require_running(self) -> None:
        if self.agent_pid is None:
            raise Refused(f"{self.name} is not running")

    def require_sdk(self) -> None:
        self.require_running()
        if not is_sdk(self.session):
            raise Refused(f"{self.name} is not an SDK session")


def known_session(server: Server, name: str) -> dict:
    """Resolve a session or raise the public control error."""
    row = BoardView(server.log.board).get(name)
    if row is None:
        raise Unknown(f"unknown session {name}")
    return row


def runner_session(server: Server, name: str) -> SessionView:
    """Require a runner-backed session, including a stopped one."""
    session = SessionView(known_session(server, name))
    if not session.is_sdk:
        raise Refused(f"{name} is not an SDK session")
    return session


# Label in refusal messages and whether the operation restarts the runner.
_SWITCHES = {"model": ("models", False), "effort": ("effort", True)}


class SessionController:
    """Bind runner operations to one verified session. Resolve again after acquiring a lock."""

    def __init__(self, server: Server, name: str):
        self.server = server
        self.name = name
        self.session = runner_session(server, name)

    def require_running(self) -> None:
        if not self.session.running:
            raise Refused(f"{self.name} is not running")

    def require_native(self, action: str) -> None:
        if not driver_capabilities(self.session.raw.get("driver")).get("subagents"):
            raise Refused(
                f"the {self.session.driver} driver cannot {action} subagents directly"
            )

    def delegate(self, agent_id: str) -> dict | None:
        row = self.server.log.board["delegates"].get(agent_id)
        return row if row is not None and row["session"] == self.session.id else None

    async def request(self, op: str, **fields: object) -> dict:
        return await runner_request(self.server, self.session.raw, op, **fields)

    async def switch(self, key: str, value: str, interrupt: bool = False) -> dict:
        """Log a switch only after confirmation, reserving a restart for effort changes."""
        server, name, session = self.server, self.name, self.session
        label, restart = _SWITCHES[key]
        op = f"set_{key}"
        if not session.supports(op):
            raise Refused(f"the {session.driver} driver cannot switch {label}")
        change = {key: value}
        previous = {}
        options = {}
        if restart:
            self.require_running()
            if server.board_status(name, session.raw) == "busy" and not interrupt:
                raise Refused(
                    f"{name} is busy; switch the effort with interrupt, or when it is idle"
                )
            previous["previous"] = server.settings(name, session.raw)[key]
            options = {
                "timeout": RESTART_SECONDS,
                "interrupts": interrupt,
                "error": Failed,
            }
        elif not value.strip():
            raise Refused("empty model")
        with acting(server, name, "reload") if restart else nullcontext():
            await self.request(op, **change, **options)
            _event(server, f"session_{key}", name=name, **change, **previous)
            if restart:
                async with server.lock:
                    await server.poll()
        return change


async def apply_settings(
    server: Server, name: str, group: SessionSettings, updates: dict
) -> dict:
    """Guard and log a validated group of session overrides atomically when required."""
    from flotilla.lifecycle.snapshots import require_compact

    async with server.lock if group.locked else nullcontext():
        session = SessionView(known_session(server, name))
        match group.capability:
            case "runner":
                if not session.is_sdk:
                    raise Refused(f"{name}: {group.requirement} a runner session")
            case "manager":
                if session.raw["role"] != "manager":
                    raise Refused("manager action settings are for managers only")
            case "native_spawn":
                if not server.session_capabilities(name, session.raw).get(
                    group.capability
                ):
                    raise Refused(
                        f"{name}: Native subagent spawning needs a supported runner session"
                    )
            case "compact_clear":
                require_compact(name, session.raw)
            case None:
                pass
            case _:
                raise ValueError(f"Unknown settings gate {group.capability}")
        _event(server, group.event_type, session=session.id, **updates)
        if group.after:
            getattr(server, group.after)()
        return updates


def _waking(server: Server, name: str, session: dict) -> bool:
    """Hold both user and peer delivery until any pending wake finishes."""
    from flotilla.lifecycle.auto_hibernate import is_sleeping

    return (
        is_sleeping(session)
        or server.busy.get(name) in ("hibernate", "wake")
        or session["id"] in server.wake_tasks
    )


async def send(
    server: Server,
    name: str,
    text: str,
    *,
    preserve_draft: bool = False,
    expected_draft_version: str | None = None,
    expected_session_id: str | None = None,
) -> dict:
    """Queue user input, waking a sleeping session when necessary."""
    initial = known_session(server, name)
    owner = initial["id"]
    draft_before = initial.get("draft_ts"), initial["draft"]
    if expected_session_id is not None and owner != expected_session_id:
        raise Refused("The session changed")
    if not normalized(text):
        raise Refused("empty text")
    async with server.send_locks.setdefault(owner, asyncio.Lock()):
        checked = None
        state = None
        while True:
            async with server.lock:
                if not server.board_view.matches(name, owner):
                    raise Refused("The session changed")
                session = server.board_view.session(name)
                waking = _waking(server, name, session.raw)
                held = session.is_sdk and (
                    waking
                    or name in server.reloading
                    or server.busy.get(name) in ("compact", "switch-agent")
                    or session.id in server.log.pending_switches
                )
                sid = server.log.session_ids.get(name)
                target = (sid, session.raw["agent"], server.runner_pids.get(sid))
                if held or (state is not None and target == checked):
                    if not held:
                        state.require_sdk()
                    draft_now = session.raw.get("draft_ts"), session.raw["draft"]
                    newer_draft = draft_now != draft_before or (
                        expected_draft_version is not None
                        and expected_draft_version != session.raw.get("draft_version", "")
                    )
                    return _queue_input(
                        server, name, session, text, preserve_draft, waking, newer_draft
                    )
            state = await live(server, name)
            current = server.runner_pids.get(sid)
            checked = (
                (sid, target[1], current)
                if current and current[0] == state.runner_pid
                else target
            )


def _queue_input(server, name, session, text, preserve_draft, waking, newer_draft=False):
    """Commit a validated send and its draft and wake effects under the board lock."""
    from flotilla.lifecycle.auto_hibernate import SESSION_WAKING, ensure_awake
    from flotilla.usage.usage_pause import pause_of

    send_id = queue_send(server, session.id, text, newer_draft=newer_draft)
    if session.raw["draft"] and not preserve_draft and not newer_draft:
        _event(server, "session_draft", session=session.id, text="")
    from flotilla.coordination.unread_alerts import mark_user_responded

    mark_user_responded(server, name)
    if pause := pause_of(session.raw):
        server.queue_reasons[send_id] = f"paused for usage until {pause['until']}"
    elif waking:
        server.queue_reasons[send_id] = SESSION_WAKING
        ensure_awake(server, name, reason="user_send", force=True)
    if conversation := server.log.session_ids.get(name):
        publish_live(server, conversation, {"type": "refresh"})
    return {"id": send_id, "state": "queued"}


async def interrupt(server: Server, name: str) -> str:
    """Interrupt the current turn under the board lock."""
    require_quiet(server, name)
    async with server.lock:
        await _signal(server, name, "interrupt")
    return f"interrupted {name}"


async def stop(server: Server, name: str) -> str:
    """Keep the stop reservation until polling observes the exit."""
    from flotilla.lifecycle.auto_hibernate import is_sleeping

    with ExitStack() as held:
        held.enter_context(acting(server, name, "stop"))
        async with server.lock:
            session = BoardView(server.log.board).get(name)
            if is_sleeping(session):
                stable_id = session["id"]
                _event(
                    server,
                    "session_hibernated",
                    session=stable_id,
                    hibernated=False,
                    reason="user_stop",
                )
                server.wake_failures.pop(stable_id, None)
                return f"stopped {name}"
            await _signal(server, name, "stop")
        # Poll releases this hold only after the runner exits.
        server.stop_holds[name] = held.pop_all()
        schedule_task(server, stopped(server, name))
    return f"stopping {name}"


async def check_forget(server: Server, name: str, session: dict) -> None:
    """Verify a session can be forgotten without mutating board state."""
    if name in server.busy:
        raise Refused(f"{name} is busy with a {server.busy[name]}")
    _check_pending(server, name, session)
    children = sorted(
        other
        for other, each in server.log.board["sessions"].items()
        if each.get("parent") == session["id"]
    )
    if children:
        raise Refused(
            f"{name} has child agents ({', '.join(children)}); forget them first"
        )
    sid = server.log.session_ids.get(name) if is_sdk(session) else None
    from flotilla.lifecycle.snapshots import runner_alive_or_draining

    has_runner = sid is not None and await runner_alive_or_draining(
        server.config, sid, known_pid=server.runner_pids.get(sid)
    )
    if session["running"] or has_runner:
        raise Refused(f"{name} is still running")


async def forget(
    server: Server, name: str, *, expected_session_id: str | None = None
) -> str:
    """Remove a stopped session after checking its children and runner."""
    async with server.lock:
        if expected_session_id is not None:
            session = server.log.board["sessions"].get(name)
            if session is None or session["id"] != expected_session_id:
                raise Refused("the target session is no longer on the board")
        else:
            session = known_session(server, name)
        stable_id = session["id"]
        await check_forget(server, name, session)
        forgotten_alerts(server, name)
        _event(server, "session_forget", name=name)
        from flotilla.safety.secret_requests import cleanup_session

        cleanup_session(server, stable_id)
        _check_routes(server)
        server.forget_transcript_views(stable_id)
        server.auto_hibernate_backoff.pop(stable_id, None)
        server.wake_failures.pop(stable_id, None)
    return f"forgot {name}"


async def reload(
    server: Server, name: str, interrupt: bool = False, check_work: bool = False
) -> str:
    """Replace the runner while preserving its conversation, settings and additional directories."""

    with ExitStack() as hold:
        async with server.lock:
            hold.enter_context(acting(server, name, "reload"))
            server.reloading.add(name)
            hold.callback(server.reloading.remove, name)
            state = await _live_sdk(server, name)
            session = state.session
            if server.board_status(name, session) == "busy" and not interrupt:
                raise Refused(f"{name} is busy; confirm to interrupt its turn")
            session_id = server.log.session_ids.get(name)
            if session_id is None:
                raise Refused(f"{name} has no known conversation ID")
        await server.read_transcripts([name], scope="current")
        if server.log.session_ids.get(name) != session_id:
            raise Refused(f"{name} changed conversations")
        settings = model_effort(server, name, session)
        link = server.link(name)
        add_dirs = (
            link.add_dirs
            if link is not None and link.add_dirs is not None
            else argv_add_dirs(state.processes.argv(state.agent_pid))
        )
        # A refusal during the work check must leave no reload events.
        started_logged = not check_work
        if started_logged:
            _event(server, "reload", name=name, step="started", reason=None)
        try:
            await stop_for_reload(server, name, session, interrupt, check_work)
            if not started_logged:
                _event(server, "reload", name=name, step="started", reason=None)
                started_logged = True
            await confirm_runner_exit(server, session_id)
            async with server.lock:
                release_runner(server, session_id)
            try:
                await restart_runner(
                    server, name, session, session_id, settings, add_dirs
                )
            except (Failed, OSError):
                await clean_failed_reload(server, session_id)
                raise
        except (Refused, Failed, OSError) as error:
            if not started_logged:
                if isinstance(error, Refused):
                    raise
                _event(server, "reload", name=name, step="started", reason=None)
            _event(server, "reload", name=name, step="failed", reason=str(error))
            if isinstance(error, OSError):
                raise Failed(str(error)) from error
            raise
        _event(server, "reload", name=name, step="ok", reason=None)
    return f"reloaded {name}: the new harness loads with its next prompt"


async def resume(server: Server, name: str) -> str:
    """Start a stopped SDK session or join its existing wake without cancelling it."""
    from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
    from flotilla.lifecycle.snapshots import wait_runner_exit

    session = runner_session(server, name)
    stable_id = session.id
    action = pending_action(server, stable_id) or server.busy.get(name)
    if action in ("clear", "restore", "compact", "reload", "switch-agent", "hibernate"):
        raise Refused(f"{name} is busy with a {action}")
    with reserve_runner_launch(server, session.raw.get("dir")):
        if stable_id in server.wake_tasks or is_sleeping(session.raw):
            if action and action != "wake":
                raise Refused(f"{name} is busy with a {action}")
            task = ensure_awake(server, name, reason="resume", force=True)
            if task is None or not await asyncio.shield(task):
                failure = server.wake_failures.get(stable_id)
                raise Failed(failure[1] if failure else f"{name} did not wake")
            return f"resumed {name}"
        if session.running:
            raise Refused(f"{name} is running")
        session_id = server.log.session_ids.get(name)
        if session_id is None:
            raise Refused(f"{name} has no known Claude session id")
        if not await wait_runner_exit(server, session_id):
            raise Refused(f"{name} still has a running runner")
        model, effort = model_effort(server, name, session.raw)
        with acting(server, name, "resume"):
            await start_runner(
                server, name, session.raw, session_id, True, model, effort
            )
            if not await wait_for(lambda: running_again(server, name), START_SECONDS):
                raise Failed(f"{name} did not start within {START_SECONDS}s")
        return f"resumed {name}"


async def set_model(server: Server, name: str, model: str) -> dict:
    """Switch the model and record the confirmed change."""
    return await SessionController(server, name).switch("model", model)


async def set_effort(
    server: Server, name: str, effort: str, interrupt: bool = False
) -> dict:
    """Reserve the runner while switching its effort."""
    return await SessionController(server, name).switch("effort", effort, interrupt)


async def background_tool(server: Server, name: str, tool_use_id: str) -> dict:
    """Move an active tool into the background when supported."""
    runner = SessionController(server, name)
    if not server.can_background(name):
        raise Refused(
            f"the {runner.session.driver} driver cannot move a tool to the background"
        )
    runner.require_running()
    reply = await runner.request(
        "background_tool", tool_use_id=tool_use_id, check=False
    )
    if not reply["ok"]:
        if reply["error"] == UNKNOWN_OP.format(op="background_tool"):
            raise Refused(f"the runner of {name} is older than this feature; Reload it")
        if reply["error"] == STOPPING:
            raise Refused(f"{name} is not running")
        raise AgentError(f"the agent could not move it: {reply['error']}")
    moved = reply["backgrounded"] is True
    if moved:
        after = reply.get("after_seconds")
        if after is None:
            after = open_tool_seconds(server, name, tool_use_id)
        _event(
            server,
            "tool_backgrounded",
            name=name,
            tool_use_id=tool_use_id,
            by="user",
            after_seconds=after,
        )
    return {"backgrounded": moved}


def _check_pending(server, name, session, *, waking=False):
    if session is None:
        return
    if not waking and session["id"] in server.wake_tasks:
        raise Refused(f"{name} is busy with a wake")
    if action := pending_action(server, session["id"]):
        raise Refused(f"{name} is busy with a {action}")


def _event(server: Server, kind: str, **fields: object) -> None:
    server.log.append({"type": kind, **fields})


async def runner_request(
    server: Server,
    session: dict,
    op: str,
    *,
    timeout: float = REPLY_SECONDS,
    interrupts: bool = False,
    error: type[Exception] = Refused,
    check: bool = True,
    **fields: object,
) -> dict:
    """Require a reply. Legacy signals and operations with custom errors check their own status."""
    reply = await runner_call(
        server, session, {"op": op, **fields}, timeout, interrupts=interrupts
    )
    if reply is None:
        raise error("runner not reachable")
    if check and not reply["ok"]:
        raise error(reply["error"])
    return reply


async def _live_sdk(server: Server, name: str) -> Live:
    state = await live(server, name)
    state.require_sdk()
    return state


async def _signal(server: Server, name: str, op: str) -> None:
    state = await _live_sdk(server, name)
    await runner_request(server, state.session, op, check=False)


@contextmanager
def acting(server: Server, name: str, action: str) -> Iterator[None]:
    """Reserve a name for one lifecycle action, releasing it even on cancellation."""
    if name in server.busy:
        raise Refused(f"{name} is busy with a {server.busy[name]}")
    _check_pending(
        server, name, BoardView(server.log.board).get(name), waking=action == "wake"
    )
    server.busy[name] = action
    try:
        yield
    finally:
        del server.busy[name]


def require_quiet(server: Server, name: str) -> None:
    """Refuse operations that conflict with an ongoing lifecycle change."""
    if server.busy.get(name) in (
        "reload",
        "stop",
        "compact",
        "switch-agent",
        "hibernate",
        "wake",
    ):
        raise Refused(f"{name} is busy with a {server.busy[name]}")
    _check_pending(server, name, BoardView(server.log.board).get(name))


async def live(server: Server, name: str) -> Live:
    """Resolve runner and agent PIDs from the host, independent of the last board poll."""
    session = known_session(server, name)
    sid = server.log.session_ids.get(name) if is_sdk(session) else None
    known = server.runner_pids.get(sid)
    config, agent = server.config, session["agent"]

    def inspect_runner():
        """Resolve the PID, start time and descendant command off the event loop."""
        processes = Processes()
        pid = live_runner_pid(config, sid, known_pid=known) if sid is not None else None
        start = None
        if pid is not None and (known is None or known[0] != pid):
            start = proc_start_ticks(pid)
        found = (
            processes.find_agent(pid, agent_commands(agent))
            if pid is not None
            else None
        )
        return Live(name, session, pid, found[0] if found else None, processes), start

    state, start = await asyncio.to_thread(inspect_runner)
    if (
        start is not None
        and server.runner_pids.get(sid) == known
        and server.log.session_ids.get(name) == sid
    ):
        server.runner_pids[sid] = (state.runner_pid, start)
    return state


def session_queue(server: Server, name: str) -> list[dict]:
    """Show the last QUEUE_ITEMS sends, including inputs ahead of each driver-held send."""
    session = known_session(server, name)
    from flotilla.telemetry.provider_incidents import holding

    queue = server.log.board["queues"].get(session["id"], [])
    incident = holding(server, session)
    link = server.link(name) if is_sdk(session) else None
    inputs = link.input_queue if link is not None else []
    user_positions = {
        entry["ref"]: position
        for position, entry in enumerate(inputs)
        if entry["kind"] == "user" and entry["ref"] is not None
    }
    views = []
    for item in queue[-QUEUE_ITEMS:]:
        view = item_view(item)
        if item["state"] == "queued":
            view["reason"] = (
                f"provider incident: {incident['scope']}"
                if incident is not None
                else item["reason"] or server.queue_reasons.get(item["id"])
            )
        position = user_positions.get(item["id"]) if item["state"] == "sent" else None
        if position is not None:
            view["waiting_behind"] = inputs[:position]
        views.append(view)
    return views


def queued_image(server: Server, name: str, send_id: str, k: int) -> tuple[bytes, str]:
    absent = Unknown(f"no image {k} in send {send_id} of {name}")
    session = BoardView(server.log.board).get(name)
    if session is None or k < 0:
        raise absent
    item = server.log.board["sends"].get(send_id)
    if (
        not item
        or item not in server.log.board["queues"].get(session["id"], ())
        or item.get("state") == "cancelled"
    ):
        raise absent
    paths = [path for line in item["text"].splitlines() if (path := image_path(line))]
    if k >= len(paths):
        raise absent
    path = uploaded_path(paths[k], upload_folder(server.config.state, session["id"]))
    if path is None:
        raise absent
    media_type = IMAGE_BY_SUFFIX.get(path.suffix.lower())
    if media_type is None:
        raise absent
    try:
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as file:
            data = file.read(MAX_IMAGE_BYTES + 1)
    except OSError as error:
        raise absent from error
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise absent
    return data, media_type


def cancel_send(server: Server, name: str, send_id: str) -> dict:
    session = known_session(server, name)
    queue = server.log.board["queues"].get(session["id"], ())
    item = next((row for row in queue if row["id"] == send_id), None)
    if item is None:
        raise Unknown(f"unknown item {send_id}")
    if item["state"] != "queued":
        raise Refused(f"{send_id} is {item['state']}")
    _event(server, "user_send_state", id=send_id, state="cancelled")
    return item_view(item)


async def stopped(server: Server, name: str) -> None:

    async def ended() -> bool:
        async with server.lock:
            await server.poll()
        return name not in server.stop_holds

    try:
        if not await wait_for(ended, EXIT_SECONDS):
            _event(
                server,
                "stop",
                name=name,
                step="failed",
                reason=f"the agent did not exit within {EXIT_SECONDS:g}s",
            )
    finally:
        held = server.stop_holds.pop(name, None)
        if held is not None:
            held.close()


async def rename(server: Server, old: str, new: str) -> str:
    with acting(server, old, "rename"):
        async with server.lock:
            sessions = server.log.board["sessions"]
            if old not in sessions:
                raise Unknown(f"unknown session {old}")
            if not NAME.fullmatch(new):
                raise Refused(NAME_RULE)
            if new in sessions:
                raise Refused(f"the name {new} is taken")
            rename_in_edges(server.config.home, old, new, sessions)
            _event(server, "session_rename", old=old, new=new)
            if old in server.argvs:
                server.argvs[new] = server.argvs.pop(old)
            renamed_alerts(server, old, new)
            return f"renamed {old} to {new}"


def summary_text(text: str) -> str:
    if not isinstance(text, str):
        raise Refused("summary must be text")
    text = text.strip()
    if len(text) > SUMMARY_CHARS:
        raise Refused(f"summary must be at most {SUMMARY_CHARS} characters")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise Refused("summary must be valid Unicode text") from error
    return text


def worker_guardrails(
    board: dict, manager: str, mode: GuardrailMode | None, *, launched: bool = False
):
    """Refuse weaker overrides, or tighten one if authority changed after spawn."""
    if mode is None:
        return None
    current = effective_mode(board, board["sessions"][manager])
    if GUARDRAIL_MODES.index(mode) >= GUARDRAIL_MODES.index(current):
        return mode
    if launched:
        return current
    raise Refused(
        f"guardrails cannot be more permissive than your effective mode ({current})"
    )


async def set_guardrails(server: Server, name: str, mode: GuardrailMode) -> str:
    """Apply the validated worker mode using the session settings event and push."""
    await apply_settings(
        server, name, BY_KEY["guardrails"].session, {"guardrails": mode}
    )
    return mode


async def set_summary(server: Server, name: str, text: str) -> str:
    session = known_session(server, name)
    text = summary_text(text)
    async with server.lock:
        changed = text != session["summary"]
        _event(server, "session_summary", session=session["id"], text=text)
        if changed:
            summary_alerts(server, name, text)
            await deliver_alerts(server)
    return text


async def set_draft(
    server: Server, name: str, text: str, draft_version: str = ""
) -> str:
    """Save a draft and restart protection for a genuine edit."""
    async with server.lock:
        session = known_session(server, name)
        if len(text.encode("utf-8")) > MAX_DRAFT_BYTES:
            raise Refused(f"draft exceeds {MAX_DRAFT_BYTES} bytes")
        if session["draft"] != text or (
            draft_version and draft_version != session.get("draft_version")
        ):
            from flotilla.coordination import draft_wait

            fields = {"draft_version": draft_version} if draft_version else {}
            _event(server, "session_draft", session=session["id"], text=text, **fields)
            if text.strip():
                draft_wait.capture_pending(server, name)
    return text


def set_flags(server: Server, name: str, flags: list[str]) -> list[str]:
    if name not in server.log.board["sessions"]:
        raise Unknown(f"unknown session {name}")
    if not all(FLAG.fullmatch(flag) for flag in flags):
        raise Refused(FLAG_RULE)
    flags = list(dict.fromkeys(flags))
    if len(flags) > MAX_FLAGS:
        raise Refused(f"at most {MAX_FLAGS} flags")
    _event(server, "session_flags", name=name, flags=flags)
    return flags


def mark_seen(server: Server, message_id: str) -> None:
    if all(each["id"] != message_id for each in server.log.flotilla_messages):
        raise Unknown(f"unknown message {message_id}")
    if message_id not in server.log.board["seen"]:
        _event(server, "seen", id=message_id)


def _open_message(server, message_id):
    board = server.log.board
    items = flotilla_items(
        server.log.flotilla_messages,
        now_ts(),
        closed=board["closed_messages"],
        redelivered=board["redelivered"],
    )
    item = next((each for each in items if each["id"] == message_id), None)
    if item is None:
        raise Unknown(f"unknown message {message_id}")
    if item["state"] in ("answered", "closed"):
        raise Refused(f"{message_id} is {item['state']}")
    return item


def _check_routes(server: Server) -> None:
    """Reconcile open manager requests when a session or message disappears."""
    from flotilla.coordination import approvals, questions

    questions.check_routed_questions(server)
    approvals.check_routed_approvals(server)


async def close_message(server: Server, message_id: str) -> dict:
    async with server.lock:
        _open_message(server, message_id)
        _event(server, "message_closed", id=message_id, by="user")
        server.pending_redeliveries.pop(message_id, None)
        _check_routes(server)
        closed_ts = server.log.board["closed_messages"][message_id]
    return {"id": message_id, "state": "closed", "closed_ts": closed_ts}


def unlinked(server: Server, name: str) -> bool:
    if BoardView(server.log.board).session(name).running and server.link(name) is None:
        server.wake_link(name)
        return True
    return False


async def deliver_message(server: Server, message_id: str) -> dict:
    from flotilla.lifecycle.auto_hibernate import ensure_awake
    from flotilla.telemetry.provider_incidents import holding

    stopping = frozenset(
        each for each, action in server.busy.items() if action == "stop"
    )
    async with server.lock:
        item = _open_message(server, message_id)
        to = item["to"]
        session = BoardView(server.log.board).get(to)
        if session is None:
            raise Refused(f"unknown session {to}")
        if to in stopping or server.busy.get(to) == "stop":
            raise Refused(f"{to} is busy with a stop")
        if not is_sdk(session):
            raise Refused(f"{to} is not an SDK session")
        meta = peer_meta(item)
        in_hold = (
            to in server.reloading
            or server.busy.get(to)
            in ("reload", "clear", "restore", "compact", "switch-agent")
            or session["id"] in server.log.pending_switches
            or to in server.compact_pending
        )
        held = {
            "id": message_id,
            "session": session["id"],
            "text": item["text"],
            "meta": meta,
        }
        waking = _waking(server, to, session)
        queued = waking or in_hold or unlinked(server, to)
        if not queued:
            await _live_sdk(server, to)
            if not session["running"]:
                await server.poll()
                queued = unlinked(server, to)
            queued = queued or (session["running"] and holding(server, session))
        if queued:
            server.pending_redeliveries[message_id] = held
            if waking:
                ensure_awake(server, to, reason="deliver_message", force=True)
            return {"id": message_id, "delivery": "queued"}
        if not await server.push_peer(to, item["text"], meta):
            raise Refused(f"the runner of {to} is not reachable")
        server.pending_redeliveries.pop(message_id, None)
        _event(server, "message_redelivered", id=message_id, to=to, by="user")
    return {"id": message_id, "delivery": "peer"}


def add_pair(server: Server, a: str, b: str, manages: bool | None = None) -> bool:
    if a == b != ANY:
        raise Refused("a pair needs two different sessions")
    sessions = server.log.board["sessions"]
    for party in (a, b):
        if party != ANY and party not in sessions:
            raise Refused(f"unknown session {party}")
        if party != ANY and sessions[party].get("isolated"):
            raise Refused(f"cannot add graph pair for isolated session {party}")
    home = server.config.home
    edges = load_edges(home, sessions)
    if any(is_pair(edge, a, b) for edge in edges):
        return False
    graph_alerts(server)
    pair = [a, b] if manages is None else [a, b, {"manages": manages}]
    save_edges(home, normalize_edges([*edges, pair], sessions))
    graph_alerts(server)
    return True


def remove_pair(server: Server, a: str, b: str) -> None:
    home = server.config.home
    edges = load_edges(home, server.log.board["sessions"])
    kept = [edge for edge in edges if not is_pair(edge, a, b)]
    if len(kept) == len(edges):
        raise Unknown(f"graph.json has no pair {a} <-> {b}")
    graph_alerts(server)
    save_edges(home, kept)
    graph_alerts(server)


def set_pair_manages(server: Server, a: str, b: str, manages: bool) -> None:
    home = server.config.home
    edges = load_edges(home, server.log.board["sessions"])
    for index, edge in enumerate(edges):
        if is_pair(edge, a, b):
            edges[index] = [*edge[:2], {"manages": manages}]
            save_edges(home, edges)
            return
    raise Unknown(f"graph.json has no pair {a} <-> {b}")


def write_prompt(server: Server, name: str, session: dict) -> Path:
    """Write the session contract, preserving graph initialization on launch."""
    path = server.config.state / "prompts" / f"{name}.md"
    path.parent.mkdir(exist_ok=True)
    load_edges(server.config.home)
    path.write_text(
        contract_text(
            name,
            session["role"],
            codebase_memory=codebase_memory.is_active(server.log.board, session),
            cwd=session.get("dir"),
        )
    )
    return path


async def wait_for(check, seconds: float):
    deadline = time.monotonic() + seconds
    while True:
        value = await check()
        if value or time.monotonic() >= deadline:
            return value
        await asyncio.sleep(WAIT_STEP)


async def confirm_runner_exit(server: Server, session_id: str) -> None:
    """Wait for exit before releasing the old runner's link and guards."""
    from flotilla.lifecycle.snapshots import wait_runner_exit

    if not await wait_runner_exit(server, session_id):
        raise Failed(f"runner did not exit within {EXIT_SECONDS:g}s")


def release_runner(server: Server, session_id: str) -> None:
    """Discard the exited runner under the board lock."""
    server.discard_link(session_id)
    server.runner_pids.pop(session_id, None)
    server.interrupt_guards.pop(session_id, None)


async def stop_for_reload(
    server: Server, name: str, session: dict, interrupt: bool, check_work: bool = False
) -> None:
    """Try atomic stop first. Only fall back when the runner explicitly rejects an unknown op."""

    if check_work and not interrupt:
        link = server.link(name)
        if link is None or not link.connected:
            raise Refused(f"{name}: runner is not connected")
        if not link.reload_work_known:
            if not driver_capabilities(session.get("driver")).get(
                "tasks_cover_reload_work"
            ):
                raise Refused(f"{name}: background work is unknown")
            tasks_reply = await runner_call(server, session, {"op": "tasks"})
            if (
                tasks_reply is None
                or not tasks_reply.get("ok")
                or not isinstance(tasks_reply.get("background_tasks"), list)
                or not isinstance(tasks_reply.get("running"), list)
            ):
                raise Refused(f"{name}: background work is unknown")
            if tasks_reply["background_tasks"] or tasks_reply["running"]:
                raise Refused(f"{name}: background work is running")

    for op in ("stop_for_reload", "stop_for_compact"):
        if check_work and not interrupt and op != "stop_for_reload":
            raise Refused(f"{name}: background work is unknown")
        payload: dict = {"op": op, "interrupt": interrupt}
        if op == "stop_for_reload" and check_work:
            payload["check_work"] = True
        reply = await runner_call(
            server, session, payload, EXIT_SECONDS, interrupts=interrupt
        )
        if reply is None or reply.get("error") != f"unknown op {op}":
            break
    else:
        reply = await runner_call(server, session, {"op": "status"})
        if reply and reply["ok"]:
            if reply["busy"]:
                if not interrupt:
                    raise Refused(f"{name} is busy; confirm to interrupt its turn")
                interrupted = await runner_call(server, session, {"op": "interrupt"})
                if interrupted is None or not interrupted["ok"]:
                    raise Failed("runner could not interrupt")
            reply = await runner_call(server, session, {"op": "stop"}, EXIT_SECONDS)
    if reply is None:
        raise Failed("runner not reachable")
    if reply.get("busy") and not reply["ok"]:
        raise Refused(f"{name} is busy; confirm to interrupt its turn")
    if reply.get("work") and not reply["ok"]:
        raise Refused(f"{name}: {reply.get('error') or 'background work is running'}")
    if not reply["ok"]:
        raise Failed(reply["error"])
    if op == "stop_for_reload":
        record_subagent_sends(server, reply.get("subagent_delivered", []), True)
        record_subagent_sends(server, reply.get("subagent_forwarded", []), False)
        delegates = server.log.board["delegates"]
        for item in server.log.board["subagent_sends"].values():
            if (
                item["session"] == session["id"]
                and item["state"] == "queued"
                and item["agent"] not in delegates
            ):
                server.reloaded_subagent_sends.add(item["id"])


async def clean_failed_reload(server: Server, session_id: str) -> None:
    from flotilla.lifecycle.snapshots import runner_gone, stop_runner_process

    socket = socket_path(server.config, session_id)

    async def replacement_gone() -> bool:
        return not socket.exists() and await runner_gone(
            server.config, session_id, server.runner_pids.get(session_id)
        )

    await stop_runner_process(server, session_id)
    await wait_for(replacement_gone, EXIT_SECONDS)
    if await runner_gone(server.config, session_id, server.runner_pids.get(session_id)):
        socket.unlink(missing_ok=True)
    async with server.lock:
        server.discard_link(session_id)
        server.runner_pids.pop(session_id, None)
        await server.poll()


async def reload_each(server: Server, names: list[str]) -> list[dict]:
    results = []
    for name in dict.fromkeys(names):
        try:
            results.append(
                {"name": name, "ok": True, "message": await reload(server, name)}
            )
        except (Refused, Failed) as error:
            results.append({"name": name, "ok": False, "message": str(error)})
    return results


async def reload_stale(server: Server) -> list[dict]:
    names = [
        name
        for name, session in server.log.board["sessions"].items()
        if is_sdk(session)
        and session["running"]
        and server.board_status(name, session) == "idle"
        and session["harness"]["state"] == "stale"
    ]
    return await reload_each(server, names)


def absolute(home: Path, path: str) -> Path:
    return home / Path(path).expanduser()


async def new_sessions(server: Server, rows: list[dict]) -> list[dict]:
    """Install the batch’s graph edges before launching any session."""
    from flotilla.drivers import DRIVERS, Driver

    home = server.config.home
    results = []
    async with server.lock:
        sessions = {
            **{
                row["name"]: {"role": session_role(row["name"], row.get("role"))}
                for row in rows
            },
            **server.log.board["sessions"],
        }
        known = sessions.keys()
        refusals = {}
        for index, row in enumerate(rows):
            speaks_to = row.get("speaks_to") or []
            unknown = [other for other in speaks_to if other not in known]
            isolated_peers = [
                other for other in speaks_to if sessions.get(other, {}).get("isolated")
            ]
            if not NAME.fullmatch(row["name"]):
                refusals[index] = NAME_RULE
            elif unknown:
                refusals[index] = f"unknown session {unknown[0]} in speaks_to"
            elif isolated_peers:
                refusals[index] = (
                    f"cannot add graph pair for isolated session {isolated_peers[0]}"
                )
            else:
                try:
                    summary_text(row.get("summary") or "")
                except Refused as error:
                    refusals[index] = str(error)
                    continue
                if speaks_to:
                    add_speaks_to(home, row["name"], speaks_to, sessions)
        for index, row in enumerate(rows):
            name = row["name"]
            if index in refusals:
                results.append({"name": name, "ok": False, "detail": refusals[index]})
                continue
            driver = row.get("driver", "claude")
            model = row.get("model") or DRIVERS.get(driver, Driver).DEFAULT_MODEL
            code, message = await server.new(
                name,
                str(absolute(home, row["dir"])) if row.get("dir") else None,
                row.get("task"),
                model,
                repo=row.get("repo") or None,
                driver=driver,
                **_optional(row, "effort role summary base"),
            )
            if code == 0:
                results.append({"name": name, "ok": True, "message": message})
            else:
                detail = message.removeprefix("refused: ")
                results.append({"name": name, "ok": False, "detail": detail})
    return results


def harness_info(server: Server) -> dict:
    path = server.config.harness
    fingerprint = (
        harness_fingerprint(path, tree=server.config.harness_tree)
        if path is not None
        else None
    )
    digest = fingerprint[0] if fingerprint else None
    changed = None
    if fingerprint and path is not None:
        if fingerprint[0] == fingerprint[1]:
            changed = format_ts(datetime.fromtimestamp(path.stat().st_mtime, UTC))
        elif server.log.versions and server.log.versions[-1][1] == digest:
            changed = server.log.versions[-1][0]
    counts = {"current": 0, "stale": 0, "unknown": 0}
    for session in server.log.board["sessions"].values():
        state = session["harness"]["state"]
        counts["stale" if state == "pending" else state] += 1
    return {
        "path": str(path) if path is not None else None,
        "sha1": digest,
        "changed": changed,
        "versions": [
            {"ts": ts, "sha1": sha} for ts, sha in reversed(server.log.versions)
        ],
        "sessions": counts,
    }


def chat_transcript(server: Server, name: str, agent: str | None) -> Transcript | None:
    session_id = server.log.session_ids.get(name)
    transcripts = server.transcripts.get(session_id) if session_id else None
    if agent is None:
        return None if transcripts is None else transcripts.main
    if transcripts is not None and agent in transcripts.subagents:
        return transcripts.subagents[agent]
    session = BoardView(server.log.board).get(name)
    delegate_row = server.log.board["delegates"].get(agent)
    if (
        session is not None
        and delegate_row is not None
        and delegate_row["session"] == session["id"]
    ):
        return None
    raise Unknown(f"unknown subagent {agent}")


async def _read_session(server, name, session, absent=None, **options):
    """Reject transcript reads that raced a rename or a replacement."""
    await server.read_transcripts([name], **options)
    if not BoardView(server.log.board).matches(name, session["id"]):
        raise absent or Unknown(f"unknown session {name}")


async def session_git(server: Server, name: str) -> dict:
    session = known_session(server, name)
    if has_transcript_source(session):
        await _read_session(server, name, session)
    observed = server.log.board["git_activity"].get(session["id"], {})
    records = [record for rows in observed.values() for record in rows]
    return await asyncio.to_thread(server.gitlab.view, records)


async def chat_items(
    server: Server, name: str, agent: str | None = None
) -> tuple[dict, list[dict], dict | None, list[dict], dict | None]:
    session = known_session(server, name)
    items: list[dict] = []
    awaiting = None
    queued: list[dict] = []
    tail = None
    if has_transcript_source(session):
        scope = "current" if agent is not None else "visible"
        await _read_session(server, name, session, scope=scope)
        transcript = chat_transcript(server, name, agent)
        if transcript is not None:
            if agent is not None:
                items = chat_git_activity(
                    server,
                    session["id"],
                    transcript.chat.items,
                    server.log.session_ids[name],
                    agent,
                )
            awaiting = transcript.chat.awaiting_summary
            queued = transcript.chat.queued_items()
            tail = transcript.chat.turn_item()
        if agent is None:
            items, _ = session_chat_history(server, name, session, with_sources=False)
            if tail is not None and server.log.driver_switches.get(session["id"]):
                tail = {**tail, "driver": session["driver"]}
    elif agent is not None:
        raise Unknown(f"unknown subagent {agent}")
    return session, items, awaiting, queued, tail


def chat_git_activity(
    server: Server,
    owner: str,
    items: list[dict],
    conversation: str | None,
    agent: str | None = None,
) -> list[dict]:
    records = server.log.board["git_activity"].get(owner, {})
    pending = {
        candidate[0]["id"]
        for part, subagent, candidate in server.transcript_git_pending.get(owner, ())
        if subagent == agent and (part == conversation or part is None)
    }
    if conversation is None or not (records or pending):
        return list(items)
    projected = []
    for item in items:
        tool = item.get("id")
        if item["kind"] == "tool" and isinstance(tool, str):
            if activity := records.get(tool_key(conversation, agent, tool)):
                item = {
                    **item,
                    "git_activity": [public_activity(record) for record in activity],
                }
            elif tool in pending:
                item = {**item, "_git_pending": True}
        projected.append(item)
    return projected


def session_chat_history(
    server: Server, name: str, session: dict, *, with_sources: bool = True
) -> tuple[list[dict], dict[int, tuple[Transcript, int]]]:
    """Join prior conversations and the current chat, retaining the source of each image."""
    from flotilla.drivers import DRIVERS

    switches = server.log.driver_switches.get(session["id"], ())
    owner_id = session["id"]
    board = server.log.board
    seg_cache = getattr(server, "_chat_segment_cache", None)
    git_records = board["git_activity"].get(owner_id, {})
    git_pending_all = server.transcript_git_pending.get(owner_id, ())
    reloads_all = board.get("auto_reloads", {}).get(owner_id, ())
    items = []
    sources = {}
    segments = [(event["previous"], event) for event in switches]
    segments.append((server.log.session_ids.get(name), None))
    for session_id, event in segments:
        parts = server.transcripts.get(session_id)
        main = parts.main if parts is not None else None
        driver = (
            server.log.conversation_drivers.get(session_id, session["driver"])
            if switches
            else None
        )
        last_turn = (
            main.chat.turn_item()
            if main is not None and event is not None
            else None
        )
        marker = safe_item(board, session_id)
        segment: list[dict] | None = None
        index_map: dict[int, int] | None = None
        cache_key = (owner_id, session_id)
        cache_sig = None
        if seg_cache is not None:
            raw_sig = (
                (
                    id(main.chat.items),
                    getattr(main.chat, "version", len(main.chat.items)),
                    len(main.chat.items),
                )
                if main is not None
                else None
            )
            reload_sig = tuple(
                (entry["ts"], entry.get("commit"), tuple(entry.get("reasons") or ()))
                for entry in reloads_all
                if entry.get("session_id") == session_id
            )
            pending_sig = tuple(
                sorted(
                    candidate[0]["id"]
                    for part, subagent, candidate in git_pending_all
                    if subagent is None and (part == session_id or part is None)
                )
            )
            git_sig = (
                len(git_records),
                sum(len(rows) for rows in git_records.values()),
                pending_sig,
            )
            marker_sig = (
                (
                    marker.get("ts"),
                    marker.get("auto"),
                    marker.get("pre_tokens"),
                    marker.get("post_tokens"),
                    marker.get("duration_ms"),
                    marker.get("summary"),
                )
                if marker is not None
                else None
            )
            turn_sig = (
                (
                    last_turn.get("ts"),
                    last_turn.get("context_added"),
                    last_turn.get("context_tokens"),
                    last_turn.get("tokens"),
                    last_turn.get("cost_usd"),
                )
                if last_turn is not None
                else None
            )
            cache_sig = (raw_sig, reload_sig, git_sig, marker_sig, turn_sig, driver)
            cached = seg_cache.get(cache_key)
            if cached is not None and cached[0] == cache_sig:
                segment, index_map = cached[1], cached[2]
        if segment is None or index_map is None:
            raw = (
                chat_git_activity(server, owner_id, main.chat.items, session_id)
                if main is not None
                else []
            )
            segment, index_map = merge_reload_notices(board, session, session_id, raw)
            if marker is not None:
                segment.insert(0, marker)
                index_map = {
                    index + 1: original for index, original in index_map.items()
                }
            if last_turn is not None:
                segment.append(last_turn)
            if switches:
                segment = [
                    {**item, "driver": driver} if item["kind"] == "turn" else item
                    for item in segment
                ]
            if seg_cache is not None:
                seg_cache[cache_key] = (cache_sig, segment, index_map)
        if with_sources and main is not None:
            base = len(items)
            sources.update(
                {base + index: (main, original) for index, original in index_map.items()}
            )
        items.extend(segment)
        if event is not None:
            source = DRIVERS[event["from_driver"]].DISPLAY_NAME
            target = DRIVERS[event["driver"]].DISPLAY_NAME
            model = event["model"]
            if model is None:
                target_parts = server.transcripts.get(event["session_id"])
                if target_parts and target_parts.main:
                    model = (target_parts.main.settings or {}).get("model")
            model_text = f" ({model})" if model else ""
            items.append(
                {
                    "kind": "notice",
                    "ts": event["ts"],
                    "text": f"Switched from {source} to {target}{model_text}",
                    "driver": event["driver"],
                    "from_driver": event["from_driver"],
                }
            )
    return items, sources


DELEGATE_TOOLS = frozenset(
    {
        "mcp__flotilla__delegate",
        "Run mcp_flotilla_delegate",
        "mcp_flotilla_delegate",
        "delegate",
    }
)


def delegate_call_id(item: dict) -> str | None:
    if (
        item.get("kind") != "tool"
        or item.get("tool") not in DELEGATE_TOOLS
        or item.get("error")
        or not isinstance(item.get("result"), str)
    ):
        return None
    try:
        parsed = json.loads(item["result"])
    except ValueError:
        return None
    d_id = parsed.get("id") if isinstance(parsed, dict) else None
    return d_id if isinstance(d_id, str) and d_id else None


def _subagent_costs(usage: dict) -> dict[str, float | None]:
    """Index the subagent costs from a session or conversation usage report."""
    return {sub["id"]: sub["cost_usd"] for sub in usage["subagents"]}


# Subagent transcript path -> the toolUseId of its meta file, once read; a meta without one is read again.
TOOL_USE_IDS: dict[Path, str] = {}


def tool_use_id(path: Path) -> str | None:
    known = TOOL_USE_IDS.get(path)
    if known is None:
        found = subagent_meta(path).get("toolUseId")
        if isinstance(found, str):
            known = TOOL_USE_IDS[path] = found
    return known


def segment_agent_calls(items: list[dict], index: int) -> set[str]:
    ids = set()
    for position in range(min(index, len(items)) - 1, -1, -1):
        item = items[position]
        if item["kind"] == "turn" or "from_driver" in item:
            break
        if (
            item["kind"] == "tool"
            and (item["tool"] in AGENT_TOOLS or item["tool"] in DELEGATE_TOOLS)
            and isinstance(item["id"], str)
        ):
            ids.add(item["id"])
    return ids


def turn_subagents(
    calls: set[str], by_call: dict[str, list[str]], costs: dict[str, float | None]
) -> dict:
    agents = [agent_id for call in calls for agent_id in by_call.get(call, [])]
    if not agents:
        return {}
    return {
        "subagents": len(agents),
        "subagents_cost_usd": total_cost(costs.get(agent_id) for agent_id in agents),
    }


def turn_updates(
    items: list[dict],
    subagents: list[tuple[str, Path, SubagentWatch]],
    by_call: dict[str, list[str]],
    costs: dict[str, float | None],
    now: float,
) -> list[dict]:
    recent_ids = {agent_id for agent_id, _, _ in recent_subagents(subagents, now)}
    recent = {
        call
        for call, agent_ids in by_call.items()
        if any(agent_id in recent_ids for agent_id in agent_ids)
    }
    if not recent:
        return []
    # Each recent call updates the next turn. Several calls can share that turn.
    turns = []
    pending = False
    for index, item in enumerate(items):
        if item["kind"] == "turn" and pending:
            turns.append(index)
            pending = False
        elif item["kind"] == "tool" and item["id"] in recent:
            pending |= item["tool"] in AGENT_TOOLS or item["tool"] in DELEGATE_TOOLS
    return [
        {
            "index": index,
            **turn_subagents(segment_agent_calls(items, index), by_call, costs),
        }
        for index in turns
    ]


async def chat_image(
    server: Server,
    name: str,
    index: int,
    k: int,
    agent: str | None = None,
    conversation: str | None = None,
) -> tuple[bytes, str]:
    absent = Unknown(f"no image {index}/{k} in {name}")
    oversized = Unknown(f"image {index}/{k} in {name} is over {MAX_IMAGE_BYTES} bytes")
    session = BoardView(server.log.board).get(name)
    if session is None or index < 0 or not has_transcript_source(session):
        raise absent
    scope = "current" if agent is not None else "visible"
    await _read_session(server, name, session, absent, scope=scope)
    current_sid = server.log.session_ids.get(name)
    if conversation is not None and conversation != current_sid:
        raise absent
    if agent is None:
        _, sources = session_chat_history(server, name, session)
        if index not in sources:
            raise absent
        transcript, raw_index = sources[index]
    else:
        transcript, raw_index = chat_transcript(server, name, agent), index
    refs = transcript.chat.image_refs.get(raw_index, []) if transcript else []
    ref = refs[k] if 0 <= k < len(refs) else None
    if ref is None or ref["offset"] is None or ref["media_type"] not in IMAGE_TYPES:
        raise absent
    line = await asyncio.to_thread(line_at, transcript.tail.path, ref["offset"])
    try:
        value = json.loads(line)
        for key in ref["path"]:
            value = value[key]
        data = value["source"]["data"]
        if len(data) * 3 // 4 > MAX_IMAGE_BYTES + 2:
            raise oversized
        image = base64.b64decode(data, validate=True)
    except (ValueError, KeyError, IndexError, TypeError, binascii.Error):
        # The transcript no longer holds the image where it was read.
        raise absent
    if len(image) > MAX_IMAGE_BYTES:
        raise oversized
    return image, ref["media_type"]


def upload_name(name: str, media_type: str) -> str:
    base = UNSAFE.sub("_", re.split(r"[/\\]", name)[-1]).lstrip(".")
    stem, dot, ending = base.rpartition(".")
    if dot and f".{ending}".lower() in IMAGE_SUFFIXES[media_type]:
        suffix = f".{ending}"
    else:
        stem, suffix = base, IMAGE_SUFFIXES[media_type][0]
    return (stem or "image")[: UPLOAD_NAME_CHARS - len(suffix)] + suffix


async def upload(
    server: Server, name: str, file_name: str, media_type: str, data: str
) -> dict:
    session = known_session(server, name)
    if media_type not in IMAGE_TYPES:
        raise Refused(f"media_type must be one of {', '.join(IMAGE_TYPES)}")
    if len(data) * 3 // 4 > MAX_IMAGE_BYTES + 2:
        raise Refused(f"an image must be at most {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    try:
        image = base64.b64decode(data, validate=True)
    except binascii.Error:
        raise Refused("data must be base64")
    if not image:
        raise Refused("empty image")
    if len(image) > MAX_IMAGE_BYTES:
        raise Refused(f"an image must be at most {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    folder = upload_folder(server.config.state, session["id"])
    for path in (folder.parent, folder):
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)
    safe = upload_name(file_name, media_type)
    async with server.lock:
        while (path := folder / f"{now_ts().replace(':', '')}-{safe}").exists():
            await asyncio.sleep(0.001)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(image)
        result = {"path": str(path), "media_type": media_type, "bytes": len(image)}
        _event(server, "upload", session=session["id"], **result)
    return result


def line_at(path: Path, offset: int) -> bytes:
    with path.open("rb") as file:
        file.seek(offset)
        return file.readline()


def search_items(items: list[dict], text: str) -> list[dict]:
    needle = text.lower()
    matches = []
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        for field in ("text", "input", "result", "summary"):
            value = item.get(field)
            found = value.lower().find(needle) if isinstance(value, str) else -1
            if found < 0:
                continue
            start = max(0, found - max(0, SNIPPET_CHARS - len(text)) // 2)
            snippet = " ".join(value[start : start + SNIPPET_CHARS].split())
            matches.append(
                {"index": index, **_pick(item, "ts kind"), "snippet": snippet}
            )
            break
        if len(matches) == MAX_MATCHES:
            break
    return matches


async def chat_search(
    server: Server, name: str, text: str, agent: str | None = None
) -> dict:
    _, items, _, _, _ = await chat_items(server, name, agent)
    return {"matches": search_items(items, text)}


async def chat_start(
    server: Server,
    name: str,
    around: int | None,
    since: str | None,
    limit: int,
    agent: str | None = None,
) -> int | None:
    _, items, _, _, _ = await chat_items(server, name, agent)
    if around is not None:
        return max(0, min(around - limit // 2, len(items) - limit))
    moment = epoch(since)
    # A turn item is no start: it closes the turn before the item after it.
    for index, item in enumerate(items):
        if item["kind"] != "turn" and item["ts"] and epoch(item["ts"]) >= moment:
            return index
    return None


async def compactions(server: Server, name: str) -> list[dict]:
    session, _, _, _, _ = await chat_items(server, name)
    return compaction_history(server.log.board, session["id"])


async def memory_folder(server: Server, name: str) -> Path | None:
    from flotilla.drivers import DRIVERS

    session = known_session(server, name)
    session_id = server.log.session_ids.get(name)
    driver = DRIVERS.get(session["agent"])
    if not session_id or driver is None:
        return None
    return await asyncio.to_thread(
        driver.memory_folder, server.config.claude_home, session_id
    )


async def memory(server: Server, name: str) -> dict:
    folder = await memory_folder(server, name)
    if folder is None:
        return {"dir": None, "index": None, "files": []}
    return await asyncio.to_thread(read_memory, folder)


async def change_memory(
    server: Server,
    name: str,
    kind: str,
    edit: Callable[[int, str], tuple[dict[str, bytes | None], dict]],
    create: bool = False,
) -> dict:
    folder = await memory_folder(server, name)
    if folder is None:
        raise Refused(f"{name} has no Claude transcript, so no memory folder")
    project = folder.parent.name
    async with server.lock:
        fd = open_folder(folder, create)
        try:
            changes, fields = edit(fd, project)
            old = {file: current(fd, file) for file in changes}
            root = server.config.state / MEMORY_TRASH
            while (root / (ts := now_ts()) / project).exists():
                await asyncio.sleep(0.001)
            trash = root / ts / project
            trash.mkdir(parents=True, mode=0o700)
            for file, data in old.items():
                if data is not None:
                    (trash / file).write_bytes(data)
            apply_changes(fd, changes)
        finally:
            os.close(fd)
        server.log.append(
            {
                "type": kind,
                "session": BoardView(server.log.board).session(name).id,
                "project": project,
                **fields,
                "trash": ts,
                "absent": [file for file, data in old.items() if data is None],
            }
        )
    return await asyncio.to_thread(read_memory, folder)


async def write_memory(
    server: Server, name: str, file: str, text: str | None, fields: dict[str, str]
) -> dict:
    check_name(file)

    def edit(fd: int, project: str) -> tuple[dict[str, bytes | None], dict]:
        old = current(fd, file)
        if old is None:
            raise MemoryRefused(f"no memory file {file}")
        return {file: with_fields(old.decode(), fields, text).encode()}, {"file": file}

    return await change_memory(server, name, "memory_write", edit)


async def delete_memory(server: Server, name: str, file: str) -> dict:
    check_name(file)

    def edit(fd: int, project: str) -> tuple[dict[str, bytes | None], dict]:
        if current(fd, file) is None:
            raise MemoryRefused(f"no memory file {file}")
        changes: dict[str, bytes | None] = {file: None}
        index = current(fd, INDEX)
        if index is not None:
            updated = without_file(index.decode(), file).encode()
            if updated != index:
                changes[INDEX] = updated
        return changes, {"file": file}

    return await change_memory(server, name, "memory_delete", edit)


async def new_memory(
    server: Server, name: str, file: str, fields: dict[str, str], text: str
) -> dict:
    check_name(file)

    def edit(fd: int, project: str) -> tuple[dict[str, bytes | None], dict]:
        if current(fd, file) is not None:
            raise MemoryRefused(f"{file} exists")
        index = (current(fd, INDEX) or b"").decode()
        line = index_line(file, fields["name"], fields["description"])
        return {
            file: with_fields("", fields, text).encode(),
            INDEX: with_line(index, line).encode(),
        }, {"file": file}

    return await change_memory(server, name, "memory_write", edit, create=True)


async def write_memory_index(server: Server, name: str, text: str) -> dict:

    def edit(fd: int, project: str) -> tuple[dict[str, bytes | None], dict]:
        return {INDEX: text.encode()}, {"file": INDEX}

    return await change_memory(server, name, "memory_write", edit, create=True)


def last_memory_change(events: list[dict], project: str) -> dict | None:
    undone = set()
    for event in reversed(events):
        if event.get("project") != project:
            continue
        if event["type"] == "memory_undo":
            undone.add(event["undoes"])
        elif event["type"] in MEMORY_CHANGES and event["trash"] not in undone:
            return event
    return None


async def undo_memory(server: Server, name: str) -> dict:

    def edit(fd: int, project: str) -> tuple[dict[str, bytes | None], dict]:
        last = last_memory_change(server.log.events, project)
        if last is None:
            raise MemoryRefused("nothing to undo")
        saved = server.config.state / MEMORY_TRASH / last["trash"] / project
        if not saved.is_dir():
            raise MemoryRefused(f"the trash of {last['trash']} is gone")
        changes: dict[str, bytes | None] = {
            path.name: path.read_bytes() for path in sorted(saved.iterdir())
        }
        changes.update({file: None for file in last["absent"]})
        return changes, {"file": last["file"], "undoes": last["trash"]}

    return await change_memory(server, name, "memory_undo", edit, create=True)


ACK_SNIPPET_CHARS = 80


def _ack_snippet(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    collapsed = " ".join(text.split())
    if not collapsed:
        return None
    if len(collapsed) <= ACK_SNIPPET_CHARS:
        return collapsed
    return f"{one_line(collapsed, ACK_SNIPPET_CHARS - 1).rstrip()}…"


def _enrich_ack_items(server: Server, page_items: list[dict]) -> list[dict]:
    by_id = None
    enriched = page_items
    for index, item in enumerate(page_items):
        if item.get("kind") != "message" or item.get("msg_kind") != "ack":
            continue
        if by_id is None:
            by_id = {
                msg["id"]: msg for msg in server.log.flotilla_messages if msg.get("id")
            }
            enriched = page_items.copy()
        event = by_id.get(item["id"], {}) if item.get("id") else {}
        re_id = event.get("re") or item.get("re")
        orig = by_id.get(re_id) if re_id else None
        re_text = _ack_snippet(orig.get("text")) if orig else None
        enriched[index] = {**item, "re": re_id, "re_text": re_text}
    return enriched


def _has_later_turn(items: list[dict], idx: int) -> bool:
    ts = items[idx].get("ts")
    seen_result = False
    for nxt in items[idx + 1 :]:
        kind = nxt.get("kind")
        if kind in LATER_TURN_KINDS:
            return True
        if kind in SAME_TURN_KINDS and (nxt.get("ts") != ts or seen_result):
            return True
        if kind == "tool" and nxt.get("result") is not None:
            seen_result = True
    return False


def dead_question_indices(
    server: Server,
    name: str,
    session: dict,
    items: list[dict],
    agent: str | None = None,
    now: float | None = None,
) -> set[int]:
    now = time.time() if now is None else now
    sdk = is_sdk(session)
    link = server.link(name) if (agent is None and sdk) else None
    dead: set[int] = set()
    for idx, item in enumerate(items):
        if (
            item.get("kind") != "tool"
            or item.get("tool") != "AskUserQuestion"
            or item.get("result") is not None
        ):
            continue
        has_later = _has_later_turn(items, idx)
        ended = not session["running"]
        if not ended and agent is None and sdk:
            in_link = link is not None and item.get("id") in link.questions
            ts = item.get("ts")
            ended = not in_link and (
                not ts or now - epoch(ts) >= QUESTION_GRACE_SECONDS
            )
        if has_later or ended:
            dead.add(idx)
    return dead


async def chat(
    server: Server,
    name: str,
    after: int | None,
    limit: int,
    agent: str | None = None,
    turns: bool = True,
    timeline: bool = False,
    timeline_from: int | None = None,
) -> dict:
    session, items, awaiting, queued, tail = await chat_items(server, name, agent)
    if not turns:
        items = [item for item in items if item["kind"] != "turn"]
        tail = None
    busy = server.board_status(name, session) == "busy"
    dead = dead_question_indices(server, name, session, items, agent)
    transcripts = server.transcripts.get(server.log.session_ids.get(name))
    subagents, metas = Server._subagents(transcripts)
    costs = _subagent_costs(server.cached_usage(name))
    for run_id, row in server.log.board["delegates"].items():
        if row["session"] == session["id"] and costs.get(run_id) is None:
            costs[run_id] = row.get("cost_usd")
    now = time.time()
    if agent is None:
        from flotilla.coordination.unread_alerts import turn_is_open

        main = transcripts.main if transcripts is not None else None
        chat_reader = main.chat if main is not None else None
        tail_open = (
            turn_is_open(server, name, session, chat_reader)
            if chat_reader is not None
            else bool(
                session["running"] and server.board_status(name, session) != "idle"
            )
        )
    else:
        sub_meta = metas.get(agent)
        if isinstance(sub_meta, dict) and "finished" in sub_meta:
            tail_open = bool(session["running"]) and (
                not sub_meta["finished"]
                or (
                    sub_meta.get("last_activity") is not None
                    and agent in server.board_running_subagents(name, session)
                )
            )
        else:
            tail_open = any(
                agent_id == agent for agent_id, _, _ in recent_subagents(subagents, now)
            )
    page = chat_page(items, awaiting, busy, after, limit, queued, dead, tail, tail_open)
    reply = {
        **page,
        "items": _enrich_ack_items(server, page["items"]),
        "session_id": server.log.session_ids.get(name),
        "since": server.log.conversation_since.get(name) if agent is None else None,
    }
    if agent is None:
        reply["turn_updates"] = []
        if turns:
            switches = server.log.driver_switches.get(session["id"], ())
            dividers = (i for i, item in enumerate(items) if "from_driver" in item)
            start = 0
            for event, stop in zip(switches, dividers):
                parts = server.transcripts.get(event["previous"])
                agents, metadata = Server._subagents(parts)
                prior = costs if parts is None else costs | _subagent_costs(parts.usage)
                add_turn_subagents(
                    reply, items[start:stop], start, agents, prior, now, metadata
                )
                start = stop + 1
            rest = items[start:] if start else items
            add_turn_subagents(reply, rest, start, subagents, costs, now, metas)
    _attach_requests(server, session, items, reply)
    if (
        timeline
        and agent is None
        and limit > 0
        and BoardView(server.log.board).get(name) is session
    ):
        start = page["from"]
        end = min(len(items), start + len(page["items"]))
        presentation = project_chat_timeline(
            server,
            name,
            items,
            min(start, timeline_from) if timeline_from is not None else start,
            end,
        )
        for row in presentation["timeline"]:
            item = row["item"]
            if item.get("msg_kind") == "ack" and item.get("re"):
                original = server.log.chat_peer_acceptances.get(item["re"])
                if original and (snippet := _ack_snippet(original[1]["text"])):
                    item["re_text"] = snippet
        reply.update(presentation)
    return reply


def add_turn_subagents(
    reply: dict,
    items: list[dict],
    offset: int,
    subagents: list[tuple[str, Path, SubagentWatch]],
    costs: dict[str, float | None],
    now: float,
    metas: dict[str, dict],
) -> None:
    by_call: dict[str, list[str]] = {}
    for agent_id, path, _ in subagents:
        call = (
            metas[agent_id].get("toolUseId") if agent_id in metas else tool_use_id(path)
        )
        if call is not None:
            by_call.setdefault(call, []).append(agent_id)
    for item in items:
        if (d_id := delegate_call_id(item)) is not None and isinstance(
            item.get("id"), str
        ):
            by_call.setdefault(item["id"], []).append(d_id)
    if not by_call:
        return
    page_start = reply["from"]
    for index in range(
        max(0, offset - page_start),
        min(len(reply["items"]), offset + len(items) + 1 - page_start),
    ):
        item = reply["items"][index]
        if item["kind"] == "turn":
            calls = segment_agent_calls(items, page_start + index - offset)
            reply["items"][index] = {**item, **turn_subagents(calls, by_call, costs)}
    reply["turn_updates"].extend(
        {**update, "index": offset + update["index"]}
        for update in turn_updates(items, subagents, by_call, costs, now)
    )


def _attach_requests(
    server: Server, session: dict, items: list[dict], reply: dict
) -> None:
    """Attach request views to chat items and include updates outside the page."""
    from flotilla.coordination.questions import chat_user_questions, question_view
    from flotilla.safety.secret_requests import (
        chat_secret_requests,
        secret_request_view,
    )

    for collection, key, view, link in (
        ("questions", "user_question", question_view, chat_user_questions),
        (
            "secret_requests",
            "secret_request",
            secret_request_view,
            chat_secret_requests,
        ),
    ):
        rows = [
            view(server, row)
            for row in server.log.board[collection].values()
            if row["session"] == session["id"]
        ]
        linked = link(items, rows) if rows else {}
        reply["items"] = [
            {**item, key: linked[index]}
            if index in linked and index < len(items)
            else item
            for index, item in enumerate(reply["items"], reply["from"])
        ]
        reply[f"{key}_updates"] = [
            {"index": index, key: value} for index, value in linked.items()
        ]


def chat_page(
    items: list[dict],
    awaiting: dict | None,
    busy: bool,
    after: int | None,
    limit: int,
    queued: Sequence[dict] = (),
    dead_indices: Collection[int] = (),
    tail: dict | None = None,
    tail_open: bool = False,
) -> dict:
    """Keep the cursor at the first item that can still change, excluding the synthetic tail."""
    if after is None or after > len(items):
        start = max(0, len(items) - limit) if after is None else 0
    else:
        start = after
    page = items[start : start + limit]
    now = time.time()
    dead_set = set(dead_indices)

    def young(item: dict) -> bool:
        return bool(item["ts"]) and now - epoch(item["ts"]) < OPEN_TOOL_SECONDS

    queued_ids = {id(item) for item in queued}
    end = pending = start + len(page)
    out_items = []
    for index, item in enumerate(page, start):
        if pending == end and (
            item is awaiting
            or item.get("_git_pending")
            or (id(item) in queued_ids and young(item))
            or (
                item["kind"] == "tool"
                and item["result"] is None
                and index not in dead_set
                and not item.get("dead")
                and (busy or young(item))
            )
        ):
            pending = index
        if index in dead_set:
            item = {**item, "dead": True}
        elif item["kind"] == "turn":
            item = {**item, "open": False}
        if "_git_pending" in item:
            item = {key: value for key, value in item.items() if key != "_git_pending"}
        out_items.append(item)
    if tail is not None and limit > 0 and end == len(items):
        out_items.append({**tail, "open": tail_open})
    return {"items": out_items, "from": start, "cursor": str(pending)}


def validate_chat_last(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise Refused("--last must be a non-negative integer")
    return value


def displayable_chat_items(
    server: Server, raw_items: list[dict], last: int | None = None
) -> list[dict]:
    displayable = [
        item for item in raw_items if item.get("kind") not in ("thinking", "turn")
    ]
    if last is not None:
        displayable = displayable[-last:] if last > 0 else []
    return _enrich_ack_items(server, displayable)


def _chat_hhmm(ts: object) -> str:
    if not isinstance(ts, str) or not ts:
        return "--:--"
    try:
        moment = datetime.fromisoformat(ts)
    except ValueError:
        return "--:--"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%H:%M")


def format_chat_item(item: dict) -> str:
    hhmm = _chat_hhmm(item.get("ts"))
    kind = item.get("kind")
    body = item.get("text", "")
    if kind == "user":
        return f"[{hhmm}] you: {body}"
    if kind == "assistant":
        return f"[{hhmm}] assistant:\n{body}"
    if kind == "tool":
        return f"[{hhmm}] tool {item.get('tool') or '?'}: {one_line(item.get('input') or '', 200)}"
    if kind == "message":
        parts = [p for p in (item.get("msg_kind"), item.get("id")) if p]
        if item.get("msg_kind") == "ack" and item.get("re"):
            parts.append(f"re {item['re']}")
        header = f" ({' '.join(parts)})" if parts else ""
        if (
            item.get("msg_kind") == "ack"
            and not (item.get("text") or "").strip()
            and item.get("re_text")
        ):
            body = item["re_text"]
        return f"[{hhmm}] from {item.get('from')}{header}: {body}"
    if kind == "alert":
        kind = f"alert ({item.get('alert') or 'alert'})"
    if kind == "compaction":
        trigger = f" ({item['trigger']})" if item.get("trigger") else ""
        return f"[{hhmm}] --- compacted{trigger} ---"
    return f"[{hhmm}] {kind}: {body}"


def format_chat_items(items: list[dict]) -> str:
    return "\n".join(format_chat_item(item) for item in items)


def format_questions(open_questions: list[dict]) -> str:
    if not open_questions:
        return "no open questions"
    blocks = []
    for item in open_questions:
        moment = datetime.fromisoformat(item["ts"])
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        when = moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        session = item.get("session") or "(forgotten)"
        multi = "  (multi)" if item.get("multi") else ""
        lines = [f"{item['id']}  {session}  {when}{multi}", item["question"]]
        for idx, option in enumerate(item.get("options") or [], 1):
            lines.append(f"  {idx}. {option}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _parse_option_index(token: str, count: int) -> int:
    idx = int(token)
    if not 1 <= idx <= count:
        raise Refused(f"option {token} out of range (1..{count})")
    return idx


def resolve_question_answer(
    question: dict | None, raw: str | list[str]
) -> str | list[str]:
    from flotilla.coordination.questions import closed_reason

    if (
        question is None
        or closed_reason(question) is not None
        or not isinstance(raw, str)
    ):
        return raw
    options = question.get("options") or []
    if not options:
        return raw
    stripped = raw.strip()
    multi = question.get("multi") and "," in raw
    tokens = [part.strip() for part in raw.split(",")] if multi else [stripped]
    if not all(token.isascii() and token.isdigit() for token in tokens):
        return raw
    choices = [
        options[_parse_option_index(token, len(options)) - 1] for token in tokens
    ]
    return choices if multi else choices[0]


def _live_prompts(server: Server, name: str) -> dict[str, dict]:
    session = BoardView(server.log.board).get(name)
    if not session or not SessionView(session).running_sdk:
        return {}
    link = server.link(name)
    return link.questions if link else {}


def _permission_row(server: Server, name: str, event: dict) -> dict:
    session_id = BoardView(server.log.board).session(name).id
    identity = json.dumps([session_id, name, event], sort_keys=True).encode()
    question = event["questions"][0]
    return {
        "kind": "permission",
        "session": name,
        "id": event["id"],
        "ts": event.get("ts"),
        "tool": event.get("tool"),
        "question": question["question"],
        "options": [option["label"] for option in question["options"]],
        "prompt": hashlib.sha256(identity).hexdigest(),
    }


async def _waiting(server: Server) -> list[dict]:
    from flotilla.coordination.questions import questions

    sessions = server.log.board["sessions"]
    missing_times = [
        name
        for name in sessions
        if any(
            not event.get("ts") and event.get("kind") != "permission"
            for event in _live_prompts(server, name).values()
        )
    ]
    if missing_times:
        await server.read_transcripts(missing_times, scope="current")
    async with server.lock:
        rows = [
            {
                "kind": "ask_user",
                **_pick(q, "id session ts question"),
                "options": q.get("options") or [],
                "multi": bool(q.get("multi")),
            }
            for q in questions(server, True)
            if q["session"] in sessions
        ]
        for name, session in sessions.items():
            for event in _live_prompts(server, name).values():
                if event.get("kind") == "permission":
                    rows.append(_permission_row(server, name, event))
                    continue
                ts = event.get("ts")
                if not ts:
                    transcript = chat_transcript(server, name, None)
                    if transcript:
                        tool_id = event.get("tool_use_id") or event["id"]
                        ts = transcript.chat.open_tools.get(tool_id, {}).get("ts")
                    activity = server.activity(name, session) if not ts else None
                    if activity and activity.get("phase") == "waiting_input":
                        ts = activity.get("since")
                rows.append(
                    {
                        "kind": "native_question",
                        "session": name,
                        "id": event["id"],
                        "ts": ts,
                    }
                )
    return sorted(rows, key=lambda row: epoch(row["ts"]) if row["ts"] else float("inf"))


async def cli_request(server: Server, request: dict) -> tuple[int, str]:
    from flotilla.coordination import questions
    from flotilla.lifecycle import snapshots  # They import this module.

    try:
        op = request["op"]
        if op == "deploy-notice":
            from flotilla.infra.deploy import git
            from flotilla.server import REPO

            text = request.get("text", "")
            if not isinstance(text, str) or len(text) > 500:
                raise Refused("deploy notice text must be at most 500 characters")
            status, revision = await git(REPO, "rev-parse", "HEAD")
            async with server.lock:
                _event(
                    server,
                    "deploy_notice",
                    boot=server.boot_id,
                    commit=revision.strip() if status == 0 else None,
                    text=text,
                )
            return 0, "flotilla restarts in 3 s for a deploy"
        if op == "send":
            res = await send(server, request["name"], request["text"])
            return 0, f"queued {res['id']} for {request['name']}"
        if op == "chat":
            last = validate_chat_last(request.get("last", 20))
            _, raw_items, _, _, _ = await chat_items(server, request["name"])
            return 0, format_chat_items(displayable_chat_items(server, raw_items, last))
        if op == "waiting":
            return 0, json.dumps(await _waiting(server))
        if op == "artifacts":
            from flotilla.api.files import starred_details
            from flotilla.infra import artifacts as session_artifacts

            name = request.get("name")
            if not isinstance(name, str) or not name.strip():
                raise Refused("session name is required")
            session = known_session(server, name)
            directory = session.get("dir")
            state = server.config.state
            saved = list(server.log.board["session_file_stars"].get(session["id"], []))
            try:
                result = await asyncio.to_thread(
                    session_artifacts.discover, directory, state
                )
            except session_artifacts.ArtifactError as error:
                if not saved:
                    raise Refused(str(error)) from error
                result = {"specs": [], "decision_log": None, "docs": []}
            result["starred"] = (
                await asyncio.to_thread(starred_details, directory, state, saved)
                if saved
                else []
            )
            return 0, json.dumps(result)
        if op == "answer_permission":
            name, qid = request["name"], request["id"]
            event = _live_prompts(server, name).get(qid)
            if not event or event.get("kind") != "permission":
                raise Refused(f"no open permission {qid}")
            row = _permission_row(server, name, event)
            if (
                request.get("prompt") != row["prompt"]
                or "ts" not in request
                or request["ts"] != row["ts"]
            ):
                raise Refused(f"no open permission {qid}")
            if request.get("answer") not in row["options"]:
                raise Refused("invalid permission choice")
            await answer_question(
                server, name, qid, {row["question"]: request["answer"]}
            )
            return 0, f"answered {qid} ({name})"
        if op == "questions":
            return 0, format_questions(questions.questions(server, True))
        if op == "retro":
            hours = request.get("hours")
            if hours is not None and (type(hours) is not int or not 1 <= hours <= 168):
                raise Refused("--hours must be between 1 and 168")
            report = await server.retro.run(hours)
            return 0, json.dumps(report) if request.get("json") else report["markdown"]
        if op == "workspaces":
            conflicts = bool(request.get("conflicts", False))
            stale = bool(request.get("stale", False))
            as_json = bool(request.get("json", False))
            rows = await worktrees.inventory(server.log.board, conflicts=conflicts)
            return 0, worktrees.format_workspaces(
                rows, conflicts=conflicts, stale=stale, as_json=as_json
            )
        if op == "answer":
            qid = request["id"]
            async with server.lock:
                question = server.log.board["questions"].get(qid)
                resolved = resolve_question_answer(question, request["answer"])
                view = questions.answer(server, qid, resolved)
            resolved_text = (
                ", ".join(resolved) if isinstance(resolved, list) else resolved
            )
            return 0, f"answered {view['id']} ({view['session']}): {resolved_text}"
        if op in ("clear", "restore", "switch-agent"):
            name = request["name"]
            if op == "restore":
                operation, options = snapshots.restore, {"version": request["version"]}
            elif op == "clear":
                operation = snapshots.safe_clear
                options = _optional(request, "prompt compact")
            else:
                operation = snapshots.switch_agent
                options = _optional(
                    request, "model effort prompt from_driver include_state_packet"
                )
                options["driver"] = request.get("driver")
            message, _ = await operation(
                server, name, interrupt=request.get("interrupt", False), **options
            )
            return 0, message
        if op == "snapshots":
            return 0, snapshots.snapshot_lines(
                request["name"], snapshots.list_snapshots(server, request["name"])
            )
        if op == "handoff":
            return 0, snapshots.read_handoff(
                server, request["name"], request.get("version")
            )["text"]
        if op == "rename":
            return 0, await rename(server, request["old"], request["new"])
        if op == "forget":
            return 0, await forget(server, request["name"])
        if op == "resume":
            return 0, await resume(server, request["name"])
        if op == "import":
            from flotilla.lifecycle.import_sessions import cli_import

            return await cli_import(server, request)
        return 0, await reload(server, request["name"], request.get("interrupt", False))
    except Refused as refusal:
        return 2, f"refused: {refusal}"
    except Failed as failure:
        return 1, str(failure)


SUBAGENT_SEND_FIELDS = ("id", "text", "via", "state", "ts", "sent_ts", "reason")
SUBAGENT_SEND_SCHEMA = " ".join(SUBAGENT_SEND_FIELDS)
# What a runner started before an op existed answers it.
UNKNOWN_OP = "unknown op {op}"
STOPPING = "runner is stopping"


class AgentError(Exception):
    """The agent itself answered a request with an error; the message says what it said."""


def runner_command(
    driver: str,
    session_id: str,
    resume: bool,
    model: str | None,
    effort: str | None,
    prompt_file: Path,
    role: str,
    add_dirs: list[str] | None = None,
) -> list[str]:
    command = [
        sys.executable,
        "-P",
        "-m",
        "flotilla",
        "runner",
        "--driver",
        driver,
        session_id,
    ]
    command += ["--resume"] if resume else []
    command += ["--model", model] if model else []
    command += ["--effort", effort] if effort else []
    command += ["--append-file", str(prompt_file), "--role", role]
    command += ["--add-dirs", os.pathsep.join(add_dirs)] if add_dirs else []
    return command


@contextmanager
def reserve_runner_launch(server: Server, folder: str | None) -> Iterator[None]:
    """Exclude checkout removal until all launches in this directory finish."""
    if not folder:
        yield
        return
    path = str(Path(folder).resolve())
    if worktrees.removal_pending(server, path):
        raise Refused(f"worktree removal is in progress: {path}")
    launches = server.launching_runner_paths
    launches[path] = launches.get(path, 0) + 1
    try:
        yield
    finally:
        if launches[path] == 1:
            del launches[path]
        else:
            launches[path] -= 1


async def _reap_runner(proc: subprocess.Popen) -> None:
    while proc.poll() is None:
        await asyncio.sleep(0.2)


async def _require_checkout(managed):
    """Expose worktree registration failures as control refusals."""
    try:
        await worktrees.registered_checkout(managed)
    except worktrees.WorktreeError as error:
        raise Refused(str(error)) from error


_start_guardrails: ContextVar[tuple[str, str, GuardrailMode | None] | None] = (
    ContextVar("start_guardrails", default=None)
)


@contextmanager
def starting_guardrails(manager: str, name: str, mode: GuardrailMode | None):
    """Carry the worker override through Server.new before its session exists."""
    token = _start_guardrails.set((manager, name, mode))
    try:
        yield
    finally:
        _start_guardrails.reset(token)


async def launch(
    server: Server,
    session_id: str,
    name: str,
    session: dict,
    folder: str,
    command: list[str],
    task: str | None = None,
    *,
    managed: dict | None = None,
) -> int:
    with reserve_runner_launch(server, folder):
        if not Path(folder).is_dir():
            raise Refused(f"the session working directory is missing: {folder}")
        if managed is None and (
            existing := worktrees.current(server.log.board, folder)
        ):
            await _require_checkout(existing)
        override = _start_guardrails.get()
        if override and override[1] == name and override[2] is not None:
            mode = worker_guardrails(server.log.board, override[0], override[2])
            session = {**session, "guardrails": mode}
        env = runner_env(
            server.log.board,
            name,
            session["id"],
            session.get("driver") or "claude",
            {**session, "dir": folder},
            managed=managed,
        )
        scope_unit = None
        if await asyncio.to_thread(systemd_scope_available, env):
            scope_unit = scope_unit_name(server.config.home, session["id"])
        launch_command = list(command)
        task_file: Path | None = None
        if task is not None:
            fd, task_path = tempfile.mkstemp(prefix="prompt-", dir=server.config.state)
            task_file = Path(task_path)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
                file.write(task)
            launch_command += ["--prompt-file", str(task_file)]
        try:
            proc = spawn_detached(
                launch_command,
                cwd=folder,
                env=env,
                log_path=runner_log_path(server.config, session_id),
                pid_path=runner_pid_path(server.config, session_id),
                cmd="runner",
                scope_unit=scope_unit,
                session_id=session_id,
            )
        except OSError as error:
            if task_file is not None:
                task_file.unlink(missing_ok=True)
            raise Failed(f"could not start runner for {name}: {error}") from error
        server.remember_runner_pid(session_id, proc.pid)
        reaper = schedule_task(server, _reap_runner(proc))
        server.reaper_tasks.add(reaper)
        reaper.add_done_callback(server.reaper_tasks.discard)
        return proc.pid


async def start_runner(
    server: Server,
    name: str,
    session: dict,
    session_id: str,
    resume: bool,
    model: str | None,
    effort: str | None,
    add_dirs: list[str] | None = None,
    task: str | None = None,
) -> int:
    command = runner_command(
        session["driver"] or "claude",
        session_id,
        resume,
        model,
        effort,
        write_prompt(server, name, session),
        session["role"],
        add_dirs,
    )
    if (
        session["id"] in server.log.board["runner_revisions"]
        or session["id"] in server.log.board["runner_configs"]
    ):
        # The last runner's revision and config say nothing about this one: unknown until it connects.
        _event(server, "runner_starting", session=session["id"])
    return await launch(
        server, session_id, name, session, session["dir"], command, task
    )


async def restart_runner(
    server: Server,
    name: str,
    session: dict,
    session_id: str,
    settings: tuple[str | None, str | None],
    add_dirs: list[str] | None,
) -> None:
    """Resume a runner after reload or hibernation and confirm its connection."""
    await start_runner(server, name, session, session_id, True, *settings, add_dirs)
    if not await wait_for(lambda: running_again(server, name), START_SECONDS):
        raise Failed(f"runner did not start within {START_SECONDS:g}s")


async def running_again(server: Server, name: str) -> bool:
    async with server.lock:
        await server.poll()
        session = BoardView(server.log.board).get(name)
    if not (session and session["running"]):
        return False
    reply = await runner_call(server, session, {"op": "status"}, WAIT_STEP)
    if not (reply and reply.get("ok")):
        return False
    if "runner_commit" in reply:
        await server.record_runner_revision(
            session["session_id"], reply["runner_commit"]
        )
    if isinstance(reply.get("runner_config"), dict):
        server.record_runner_config(session["session_id"], reply["runner_config"])
    link = server.runners.get(session["session_id"])
    if link is None or not link.connected:
        if link is not None:
            link.wake()
        return False
    return True


def model_effort(
    server: Server, name: str, session: dict
) -> tuple[str | None, str | None]:
    settings = server.settings(name, session)
    return settings["model"], settings["effort"]


def argv_add_dirs(argv: list[str]) -> list[str]:
    return [
        value for option, value in itertools.pairwise(argv) if option == "--add-dir"
    ]


def conversation_holder(
    server: Server, name: str | None, conversation: str
) -> str | None:
    from flotilla.drivers import DRIVERS

    sessions = server.log.board["sessions"]
    for other in sorted(sessions):
        session = sessions[other]
        if other == name or session.get("driver") is None:
            continue
        session_id = server.log.session_ids.get(other)
        if not session_id:
            continue
        if session_id == conversation:
            return other
        native = DRIVERS[session["driver"]].native_conversation(
            server.config.state, session_id
        )
        if native == conversation:
            return other
    return None


def _agent_sends(
    board_sends: dict[str, dict], session_id: str, agent_id: str
) -> list[dict]:
    return [
        _pick(send, SUBAGENT_SEND_SCHEMA)
        for send in board_sends.values()
        if send["session"] == session_id and send["agent"] == agent_id
    ]


def _delegate_subagent_row(server, row, sub, running_delegates):
    from flotilla.coordination.delegates import delegate_identity

    d_id = row["id"]
    running = (
        d_id in running_delegates
        if running_delegates is not None
        else row["status"] == "running"
    )
    state = "running" if running else "finished"
    watch = sub.watch if sub is not None else None
    item = watch.item(d_id) if watch is not None else None
    usage = sub.usage.result() if sub is not None else None
    progress = watch.progress() if watch is not None else {"latest": None, "steps": 0}
    updated = row.get("updated")
    if sub is not None:
        with suppress(FileNotFoundError):
            updated = format_ts(
                datetime.fromtimestamp(sub.tail.path.stat().st_mtime, UTC)
            )
    tokens = sum(usage["tokens"].values()) if usage else 0
    if tokens == 0 and row.get("tokens"):
        recorded = row["tokens"]
        tokens = recorded.get("total") or sum(
            value
            for key, value in recorded.items()
            if key != "total" and isinstance(value, int)
        )
    cost_usd = usage.get("cost_usd") if usage else None
    return {
        "id": d_id,
        "kind": "delegate",
        **delegate_identity(server.config.state, row),
        "access": row.get("access") or "full",
        "status": "running" if running else row["status"],
        "error": row.get("error"),
        "cwd": row.get("cwd") or "",
        "turns": row.get("turns") or 0,
        "duration": row.get("duration") or 0.0,
        "description": row.get("prompt_head")
        or (item["description"] if item else "")
        or "",
        "state": state,
        "activity": item["last_activity"] if item and running else None,
        "started": row.get("started") or (item["since"] if item else None),
        "updated": updated,
        "tokens": tokens,
        "cost_usd": row.get("cost_usd") if cost_usd is None else cost_usd,
        "context": (
            (sub.usage.reported_context or claude_context(sub.usage.last_usage))
            if sub is not None
            else None
        )
        or row.get("context"),
        "latest": progress["latest"] if running else None,
        "steps": progress["steps"],
        "started_by": row.get("started_by") or "agent",
        "notify_session": row.get("notify_session", True),
        "notify_lifecycle": bool(row.get("notify_lifecycle", False)),
        "sends": _agent_sends(server.log.board["subagent_sends"], row["session"], d_id),
    }


def require_runner_available(server: Server, name: str, session: dict) -> None:
    """Require a running session free of conflicting lifecycle operations."""
    if not session.get("running"):
        raise Refused(f"{name} is not running")
    if action := runner_conflict(server, name, session["id"]):
        raise Refused(f"{name} is busy with a {action}")


async def start_delegate(
    server: Server,
    name: str,
    *,
    prompt: str,
    driver: str | None = None,
    model: str | None = None,
    access: str | None = None,
    cwd: str | None = None,
    worktree: bool | str = False,
    timeout_seconds: float | None = None,
    started_by: str = "agent",
    notify_session: bool | None = None,
    notify_lifecycle: bool = False,
    call_runner: Callable[..., Awaitable[dict | None]] | None = None,
) -> dict:
    from flotilla.coordination.delegates import (
        DEFAULT_ACCESS,
        DELEGATE_DRIVERS,
        PROMPT_HEAD_CHARS,
        VALID_ACCESS,
        default_timeout_seconds,
        delegate_enabled,
    )
    from flotilla.drivers import DRIVERS
    from flotilla.sdk import fail_delegate_launch

    if not isinstance(prompt, str) or not prompt.strip():
        raise Refused("prompt must be a non-empty string")
    if not isinstance(worktree, (bool, str)):
        raise Refused("worktree must be a boolean or base ref")
    driver_val = "antigravity" if driver is None else driver
    access_val = DEFAULT_ACCESS if access is None else access
    for field, value, choices in (
        ("driver", driver_val, DELEGATE_DRIVERS),
        ("access", access_val, VALID_ACCESS),
    ):
        if not isinstance(value, str) or value not in choices:
            raise Refused(f"{field} must be one of {', '.join(choices)}")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise Refused("model must be a non-empty string or null")
    model_val = model.strip() if isinstance(model, str) else None
    timeout = (
        timeout_seconds if timeout_seconds is not None else default_timeout_seconds()
    )
    notify = (
        bool(notify_session) if notify_session is not None else (started_by != "user")
    )

    async with server.lock:
        session = known_session(server, name)
        if not delegate_enabled(server.log.board, session):
            raise Refused("delegating is off for this session (board Settings)")
        caps = DRIVERS[session["driver"]].capabilities() if is_sdk(session) else {}
        if not caps.get("delegates"):
            raise Refused(f"{name} cannot start delegates")
        require_runner_available(server, name, session)
        link = server.link(name)
        if driver_val not in getattr(link, "delegate_drivers", ("antigravity",)):
            if link is None:
                raise Refused(f"the runner of {name} is not reachable")
            raise Refused(f"reload {name} to start {driver_val} delegates")
        raw_cwd = (cwd.strip() if isinstance(cwd, str) else None) or session.get("dir")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            raise Refused("cwd is required")
        cwd_path = Path(raw_cwd).expanduser()
        if worktree is not False and not cwd_path.is_absolute() and session.get("dir"):
            cwd_path = Path(session["dir"]) / cwd_path
        if not cwd_path.is_dir():
            raise Refused(f"cwd is not a directory: {raw_cwd}")
        cwd_str = str(cwd_path.resolve())

        settings = server.log.board["settings"]
        effort = None
        if model_val is None and driver_val == session["driver"]:
            parent = server.settings(name, session)
            if parent.get("model"):
                model_val = parent["model"]
                if caps.get("set_effort"):
                    effort = parent.get("effort")
        if model_val is None:
            model_val = settings.get("delegate_models", {}).get(driver_val)
        memory = access_val == "full" and settings.get(
            "delegate_codebase_memory", False
        )
        caller_id = session["id"]

        run_id = f"d{server.log.made['delegate_start'] + 1}"
        managed = None
        if worktree is not False:
            try:
                managed = await worktrees.create(
                    server,
                    run_id,
                    cwd_str,
                    caller_id,
                    kind="delegate",
                    base=worktree if isinstance(worktree, str) else None,
                    delegate_id=run_id,
                )
            except (worktrees.WorktreeError, OSError) as error:
                raise Refused(str(error)) from error
            cwd_str = managed["path"]
            server.pending_delegate_worktrees[run_id] = managed
        launch_worktree = managed or worktrees.current(server.log.board, cwd_str)
        server.delegate_turn_seqs[run_id] = 1
        server.delegate_waiters.setdefault(run_id, asyncio.Event())
        identity = {
            "agent": driver_val,
            "model": model_val,
            "access": access_val,
            "cwd": cwd_str,
        }
        _event(
            server,
            "delegate_start",
            id=run_id,
            session=caller_id,
            **identity,
            prompt_head=prompt[:PROMPT_HEAD_CHARS],
            started_by=started_by,
            notify_session=notify,
            notify_lifecycle=bool(notify_lifecycle),
        )
        if link is not None and run_id not in link.running_delegates:
            link.running_delegates.append(run_id)

    send_to_runner = runner_call if call_runner is None else call_runner
    worktree_env = worktrees.environment(launch_worktree)
    server.pending_delegate_launches.add(run_id)
    try:
        try:
            reply = await send_to_runner(
                server,
                session,
                {
                    "op": "delegate_start",
                    "id": run_id,
                    **identity,
                    "effort": effort,
                    "codebase_memory": memory,
                    "prompt": prompt,
                    "timeout_seconds": timeout,
                    "turn_seq": 1,
                    **({"worktree_env": worktree_env} if worktree_env else {}),
                },
            )
        except OSError:
            reply = None
        error = None
        if reply is not None and not reply.get("ok"):
            error = str(reply.get("error") or "delegate_start failed")
        elif reply is None:
            if managed:
                # The runner can schedule a turn before its reply reaches serve.
                check = await runner_call(
                    server, session, {"op": "delegate_start_status", "id": run_id}
                )
                if check and check.get("ok") and check.get("started") is False:
                    error = f"the runner did not start delegate {run_id}"
            else:
                error = f"the runner of {name} is not reachable"
        async with server.lock:
            if error is not None:
                fail_delegate_launch(server, name, session, run_id, error)
                server.pending_delegate_worktrees.pop(run_id, None)
                if managed:
                    await worktrees.rollback(managed)
                raise Refused(error)
            if managed:
                server.log.append(worktrees.created(managed))
                server.pending_delegate_worktrees.pop(run_id, None)
    except asyncio.CancelledError:
        if managed:
            async with server.lock:
                if server.pending_delegate_worktrees.pop(run_id, None) is not None:
                    server.log.append(worktrees.created(managed))
        raise
    finally:
        server.pending_delegate_launches.remove(run_id)
    row = server.log.board["delegates"][run_id]
    result = _delegate_subagent_row(server, row, None, {run_id})
    if managed:
        result.update(worktree=managed, branch=managed["branch"])
    return result


def _child_title(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError as error:
        raise Refused("title must be valid Unicode text") from error
    trimmed = raw.strip()
    if len(trimmed) > 200:
        raise Refused("title must be at most 200 characters")
    return trimmed or None


def _derive_child_name(parent_name: str, title: str | None, taken: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") if title else ""
    if slug:
        base = f"{parent_name}-{slug}"[:NAME_MAX].rstrip("_-")
        if base and base not in taken and NAME.fullmatch(base):
            return base
    else:
        base = parent_name
    for idx in itertools.count(2 if slug else 1):
        suffix = f"-{idx}"
        stem = (base or parent_name)[: NAME_MAX - len(suffix)].rstrip("_-")
        cand = f"{stem}{suffix}" if stem else f"a{suffix}"
        if cand not in taken and NAME.fullmatch(cand):
            return cand
    raise AssertionError("unreachable")


async def start_child_agent(
    server: Server,
    parent_name: str,
    *,
    title: str | None = None,
    name: str | None = None,
    driver: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    prompt: str | None = None,
    dir: str | None = None,
    isolated: bool = False,
    notify_parent: bool = False,
    fork_from: str | None = None,
    inform_fork: bool = False,
    worktree: bool = False,
    base: str | None = None,
) -> dict:
    from flotilla.drivers import DRIVERS
    from flotilla.lifecycle.snapshots import stage_child_fork

    if base is not None and not worktree:
        raise Refused("base requires a worktree")
    title_val = _child_title(title)
    if isolated and notify_parent:
        raise Refused("isolated child agent cannot notify parent")
    if inform_fork and fork_from is None:
        raise Refused("inform_fork requires fork_from")
    if driver is not None and driver not in DRIVERS:
        raise Refused(f"unknown driver {driver}; drivers: {', '.join(DRIVERS)}")
    model_val = model.strip() or None if isinstance(model, str) else None
    prompt_val = prompt if isinstance(prompt, str) and prompt.strip() else None
    explicit_dir: str | None = None
    if dir is not None:
        if not dir.strip():
            raise Refused("dir must be a non-empty directory")
        dir_path = Path(dir.strip()).expanduser()
        if not dir_path.is_dir():
            raise Refused(f"dir is not a directory: {dir}")
        explicit_dir = str(dir_path.resolve())
    explicit_name: str | None = None
    if name is not None and name.strip():
        if not NAME.fullmatch(name):
            raise Refused(NAME_RULE)
        explicit_name = name

    async with server.lock:
        parent_session = known_session(server, parent_name)
        if parent_session.get("parent") is not None:
            raise Refused("cannot create a child agent inside another child agent")
        source = None
        if fork_from is not None:
            source = known_session(server, fork_from)
            source_driver = source["driver"]
            capabilities = server.session_capabilities(fork_from, source)
            if not capabilities.get("fork"):
                raise Refused(f"session {fork_from} does not support forking")
            if driver is not None and driver != source_driver:
                raise Refused(
                    f"fork source {fork_from} uses {source_driver}, but the requested driver is {driver}"
                )
            driver = source_driver
            settings = server.settings(fork_from, source)
            if model_val is None:
                model_val = settings.get("model")
            inherited_effort = settings.get("effort")
            if (
                effort is None
                and capabilities.get("set_effort")
                and inherited_effort in EFFORTS
            ):
                effort = inherited_effort
        taken = set(server.log.board["sessions"])
        if explicit_name is not None:
            if explicit_name in server.log.board["sessions"]:
                raise Refused(f"the name {explicit_name} is taken")
            child_name = explicit_name
        else:
            child_name = _derive_child_name(parent_name, title_val, taken)
        folder = explicit_dir or (source or parent_session).get("dir")
        if worktree and not folder:
            raise Refused("a Git working directory is required")
        speaks: list[str] | None = None
        if not isolated:
            parent_id = parent_session["id"]
            siblings = [
                s_name
                for s_name, s in server.log.board["sessions"].items()
                if s.get("parent") == parent_id and not s.get("isolated")
            ]
            speaks = [parent_name, *siblings]
        staged_fork = []
        fork_options: dict = {}
        if source is not None:

            async def prepare_fork(target_dir: Path) -> str:
                fork = await asyncio.to_thread(
                    stage_child_fork, server, fork_from, source, str(target_dir)
                )
                staged_fork.append(fork)
                return fork.session_id

            fork_options = {
                "prepare_fork": prepare_fork,
                "forked_from": {
                    "source_id": source["id"],
                    "source_name": fork_from,
                    "inform_fork": inform_fork,
                },
            }
            if inform_fork:
                notice = (
                    f'<flotilla-alert kind="fork">You are an independent fork of {fork_from}, '
                    f"running as {child_name} in {parent_name}.</flotilla-alert>"
                )
                prompt_val = (
                    f"{notice}\n\n{prompt_val}" if prompt_val is not None else notice
                )
        try:
            code, message = await server.new(
                child_name,
                None if worktree else folder,
                prompt_val,
                model_val,
                effort,
                speaks=speaks,
                repo=folder if worktree else None,
                base=base,
                role="worker",
                driver=driver or "antigravity",
                parent=parent_session["id"],
                title=title_val,
                isolated=isolated,
                notify_parent=notify_parent,
                **fork_options,
            )
        finally:
            if staged_fork and child_name not in server.log.board["sessions"]:
                await asyncio.to_thread(staged_fork[0].discard)
        if code == 2:
            raise Refused(message.removeprefix("refused: "))
        if code != 0:
            raise Failed(message)
        if server.graph_session_isolation is not None:
            server.graph_session_isolation[child_name] = bool(isolated)
        created = server.log.board["sessions"][child_name]
        return {
            "name": child_name,
            "id": created["id"],
            "parent": parent_name,
            "driver": created["driver"],
            **child_values(created, defaults=True),
            "message": message,
            **_optional(created, "forked_from"),
        }


async def set_child_settings(
    server: Server,
    name: str,
    *,
    title: str | None = None,
    has_title: bool = False,
    isolated: bool | None = None,
    notify_parent: bool | None = None,
) -> dict:

    update_title = has_title or title is not None
    title_val = _child_title(title) if update_title else None
    async with server.lock:
        session = known_session(server, name)
        if session.get("parent") is None:
            raise Refused(f"{name} is not a child agent")
        old_isolated = bool(session.get("isolated", False))
        new_isolated = old_isolated if isolated is None else bool(isolated)
        new_notify = (
            bool(session.get("notify_parent", False))
            if notify_parent is None
            else bool(notify_parent)
        )
        if new_isolated and new_notify:
            raise Refused("isolated child agent cannot notify parent")
        isolated_changed = new_isolated != old_isolated
        if isolated_changed:
            graph_alerts(server)
        event: dict = {"type": CHILD.event_type, "session": session["id"]}
        if update_title:
            event["title"] = title_val
        if isolated is not None:
            event["isolated"] = new_isolated
        if notify_parent is not None:
            event["notify_parent"] = new_notify
        if len(event) > 2:
            server.log.append(event)
        if isolated_changed:
            sessions = server.log.board["sessions"]
            if old_isolated and not new_isolated:
                parent_id = session["parent"]
                peers = [
                    other
                    for other, other_session in sessions.items()
                    if other != name
                    and not other_session.get("isolated")
                    and (
                        other_session["id"] == parent_id
                        or other_session.get("parent") == parent_id
                    )
                ]
                if peers:
                    add_speaks_to(server.config.home, name, peers, sessions)
            else:
                edges = load_edges(server.config.home, sessions)
                kept = [edge for edge in edges if name not in edge[:2]]
                if len(kept) != len(edges):
                    save_edges(server.config.home, kept)
            from flotilla.coordination import approvals

            approvals.check_routed_approvals(server)
            graph_alerts(server)
        return child_values(server.log.board["sessions"][name], defaults=True)


async def session_transcripts(server: Server, name: str):
    session = known_session(server, name)
    if not has_transcript_source(session):
        raise Refused(f"{name} is not an SDK or Claude session")
    await _read_session(server, name, session, scope="current")
    session_id = server.log.session_ids.get(name)
    return server.transcripts.get(session_id) if session_id else None


async def subagents(server: Server, name: str) -> list[dict]:
    transcripts = await session_transcripts(server, name)
    session = server.log.board["sessions"][name]
    delegates_by_id = {
        d_id: row
        for d_id, row in server.log.board["delegates"].items()
        if row["session"] == session["id"]
    }
    if transcripts is None and not delegates_by_id:
        return []
    reply = (
        await runner_call(server, session, {"op": "tasks"}) if is_sdk(session) else None
    )
    tasks_ok = reply is not None and reply["ok"]
    running_ids = set(reply.get("running") or ()) if tasks_ok else None
    running_delegates = set(reply.get("running_delegates") or ()) if tasks_ok else None
    bg_tasks = (
        reply.get("background_tasks") or ()
        if tasks_ok
        else server.board_background_tasks(name, session)
    )
    bg_subagent_ids = {
        task["id"].removeprefix("subagent:")
        for task in bg_tasks
        if isinstance(task, dict)
        and task.get("kind") == "subagent"
        and isinstance(task.get("id"), str)
        and task["id"].startswith("subagent:")
    }
    driver_has_subagents = driver_capabilities(session.get("driver")).get(
        "subagents", False
    )
    now = time.time()
    found = []
    board_sends = server.log.board["subagent_sends"]
    agents = transcripts.subagents if transcripts else {}
    for agent_id in dict.fromkeys((*agents, *delegates_by_id)):
        sub = agents.get(agent_id)
        if agent_id in delegates_by_id:
            row = delegates_by_id[agent_id]
            found.append(_delegate_subagent_row(server, row, sub, running_delegates))
            continue
        meta = getattr(sub, "meta", None)
        native = meta is not None
        if not native:
            meta = subagent_meta(sub.tail.path)
        try:
            written = sub.tail.path.stat().st_mtime
            updated = format_ts(datetime.fromtimestamp(written, tz=UTC))
        except FileNotFoundError:
            if not native:
                continue
            updated = meta.get("updated")
        item = sub.watch.item(agent_id)
        if native:
            progress = sub.watch.progress()
            # Legacy runners can answer tasks successfully with no native ids.
            running = bool(session.get("running")) and (
                (running_ids is not None and agent_id in running_ids)
                or agent_id in bg_subagent_ids
                or (not running_ids and not meta.get("finished", True))
            )
        elif driver_has_subagents and running_ids is not None:
            running = agent_id in running_ids
        elif "finished" in meta:
            running = not meta["finished"]
        else:
            running = now - written <= SUBAGENT_SECONDS
        usage = sub.usage.result()
        description = meta.get("description") or item["description"]
        row = {
            "id": agent_id,
            "type": meta.get("agentType"),
            "description": (description or "") if native else description,
            "state": "running" if running else "finished",
            "activity": item["last_activity"] if running or not native else None,
            "started": (item["since"] or meta.get("started"))
            if native
            else item["since"],
            "updated": updated,
            "tokens": sum(usage["tokens"].values()),
            "cost_usd": usage["cost_usd"],
        }
        if native:
            row.update(
                model=meta.get("model"),
                context=meta.get("context"),
                latest=progress["latest"] if running else None,
                steps=progress["steps"],
            )
        row["sends"] = _agent_sends(board_sends, session["id"], agent_id)
        found.append(row)
    return sorted(found, key=lambda sub: (sub["started"] or "", sub["id"]))


def _reconcile_finished_delegate(
    server: Server, session: dict, row: dict, summary: object
) -> None:
    from flotilla.coordination.delegates import (
        ANSWER_HEAD_CHARS,
        delegate_transcript_answer,
    )
    from flotilla.sdk import take_delegate_end

    run_id = row["id"]
    caller_id = row["session"]
    info = summary if isinstance(summary, dict) else {}
    answer = str(info.get("answer") or "") or delegate_transcript_answer(
        server.config.state, caller_id, run_id
    )
    payload = delegate_summary(run_id, info, answer)
    payload["answer_head"] = (
        info["answer_head"]
        if info.get("answer_head") is not None
        else answer[:ANSWER_HEAD_CHARS]
    )
    for key in ("turn_seq", "turns", "context"):
        if info.get(key) is not None:
            payload[key] = info[key]
    take_delegate_end(server, session.get("session_id") or "", payload)


async def require_delegate_worktree(server: Server, session: dict, row: dict) -> None:
    """Recheck ownership and registration before sending a follow-up to a managed checkout."""
    run_id = row["id"]
    if run_id in server.pending_delegate_worktrees:
        raise Refused("the delegate's managed worktree is still starting")
    if expected := row.get("worktree"):
        managed = server.log.board["worktrees"].get(expected["id"])
        if (
            managed != expected
            or expected["path"] != row["cwd"]
            or expected["owner_session_id"] != session["id"]
            or expected.get("delegate_id") != run_id
        ):
            raise Refused("the delegate no longer owns its managed worktree")
        await _require_checkout(managed)


@contextmanager
def _pending_send(
    server: Server, session: dict, agent_id: str, text: str
) -> Iterator[dict]:
    """Reserve an event under the caller's lock while delivery races the RPC reply."""
    send_id = f"s{server.log.made['subagent_send'] + 1}"
    server.pending_subagent_sends.add(send_id)
    try:
        yield {
            "type": "subagent_send",
            "id": send_id,
            "session": session["id"],
            "agent": agent_id,
            "text": text,
            "via": "hook",
        }
    finally:
        server.pending_subagent_sends.discard(send_id)
        server.early_delivered_subagent_sends.discard(send_id)
        server.early_forwarded_subagent_sends.discard(send_id)


async def subagent_send(server: Server, name: str, agent_id: str, text: str) -> dict:
    from flotilla.coordination.delegates import PROMPT_HEAD_CHARS

    runner = SessionController(server, name)
    if not text.strip():
        raise Refused("empty text")
    if runner.delegate(agent_id) is None:
        transcripts = await session_transcripts(server, name)
        if transcripts is None or agent_id not in transcripts.subagents:
            raise Unknown(f"unknown subagent {agent_id}")
        runner.require_native("message")
        return await _send_native(server, name, agent_id, text)

    from flotilla.sdk import delegate_send_snapshot, fail_delegate_launch

    # Keep a running task's send id reserved through its reply. A new turn
    # instead reserves a sequence number and releases the lock before launch.
    if not runner.session.raw.get("running"):
        raise Refused(f"{name} is not running")
    async with server.lock:
        session = known_session(server, name)
        delegate_row = server.log.board["delegates"].get(agent_id)
        if delegate_row is None or delegate_row["session"] != session["id"]:
            raise Unknown(f"unknown subagent {agent_id}")
        require_runner_available(server, name, session)
        await require_delegate_worktree(server, session, delegate_row)
        if delegate_row["status"] == "running":
            with _pending_send(server, session, agent_id, text) as event:
                send_id = event["id"]
                reply = await runner_request(
                    server,
                    session,
                    "delegate_send",
                    id=agent_id,
                    text=text,
                    send_id=send_id,
                    expect_running=True,
                    check=False,
                )
                if reply.get("ok"):
                    server.log.append(event)
                    if send_id in server.early_delivered_subagent_sends:
                        server.log.append(send_state(send_id, "sent"))
                    item = server.log.board["subagent_sends"][send_id]
                    return _pick(item, SUBAGENT_SEND_SCHEMA)
                if not reply.get("finished"):
                    raise Refused(str(reply.get("error") or "delegate_send failed"))
            delegate_row = server.log.board["delegates"].get(agent_id)
            if delegate_row is not None and delegate_row["status"] == "running":
                _reconcile_finished_delegate(
                    server, session, delegate_row, reply.get("summary")
                )
                delegate_row = server.log.board["delegates"].get(agent_id)
        if delegate_row is None:
            raise Unknown(f"unknown delegate {agent_id}")
        prev_state = delegate_send_snapshot(delegate_row)
        prev_turn_seq = server.delegate_turn_seqs.get(agent_id)
        next_seq = max(prev_turn_seq or 0, delegate_row.get("turns") or 0) + 1
        server.delegate_turn_seqs[agent_id] = next_seq
        server.delegate_waiters.setdefault(agent_id, asyncio.Event())
        head = text[:PROMPT_HEAD_CHARS]
        _event(server, "delegate_send", id=agent_id, prompt_head=head)
        ts = server.log.last_ts
        link = server.link(name)
        if link is not None and agent_id not in link.running_delegates:
            link.running_delegates.append(agent_id)
    send_id = f"d-{agent_id}-{next_seq}"
    payload = {"op": "delegate_send", "id": agent_id, "text": text}
    payload.update(turn_seq=next_seq, send_id=send_id)
    reply = await runner_call(server, session, payload)
    if reply is None or not reply["ok"]:
        error = "runner not reachable" if reply is None else reply["error"]
        fail_delegate_launch(
            server, name, session, agent_id, error, prev_state, prev_turn_seq, next_seq
        )
        raise Refused(error)
    queued = bool(reply.get("queued"))
    return {
        "id": send_id,
        "text": text,
        "via": "hook",
        "state": "queued" if queued else "sent",
        "ts": ts,
        "sent_ts": None if queued else ts,
        "reason": None,
    }


async def _send_native(server, name, agent_id, text):
    """Send to a native task under the board lock, retaining unconfirmed IDs."""
    async with server.lock:
        from flotilla.usage import cold_cache

        session = known_session(server, name)
        require_runner_available(server, name, session)
        was_holding = cold_cache.should_hold(server, name, session)
        with _pending_send(server, session, agent_id, text) as event:
            send_id = event["id"]
            payload = {
                "op": "subagent_send",
                "id": send_id,
                "agent_id": agent_id,
                "text": text,
            }
            reply = await runner_call(server, session, payload)
            if reply is not None and not reply["ok"]:
                raise Refused(reply["error"])
            if reply is None:
                # The runner may have accepted this ID. Reserve it even across serve restarts.
                failed = send_state(
                    send_id, "failed", "runner reply missing, delivery unconfirmed"
                )
                server.log.append_many([event, failed])
            else:
                # A runner started before direct sends forwarded through the main agent.
                event["via"] = reply.get("via", "main")
                server.log.append(event)
            if send_id in server.early_delivered_subagent_sends:
                record_subagent_sends(server, [send_id], True)
            elif send_id in server.early_forwarded_subagent_sends:
                record_subagent_sends(server, [send_id], False)
            elif reply is None:
                raise Refused("runner not reachable")
        if was_holding and reply is not None and event["via"] == "main":
            await cold_cache.flush_held(server, name)
    item = server.log.board["subagent_sends"][send_id]
    return _pick(item, SUBAGENT_SEND_SCHEMA)


async def stop_agent(server: Server, name: str, agent_id: str) -> str:
    runner = SessionController(server, name)
    session = runner.session.raw
    if (delegate_row := runner.delegate(agent_id)) is not None:
        was_running = delegate_row["status"] == "running"
        turn_index = int(delegate_row.get("turns") or 0)
        reply = await runner.request("delegate_stop", id=agent_id)
        latest = server.log.board["delegates"].get(agent_id)
        target_name = server.log.name_of(session["id"]) or name
        stop_key = (agent_id, turn_index)
        if (
            was_running
            and stop_key not in server.delegate_stop_notified
            and reply.get("status") in (None, "running", "stopped")
            and latest is not None
            and latest.get("status") in ("running", "stopped")
            and latest.get("notify_lifecycle", False)
            and target_name in server.log.board["sessions"]
        ):
            from flotilla.coordination.board_alerts import queue_alert

            server.delegate_stop_notified.add(stop_key)
            queue_alert(
                server,
                target_name,
                "delegate",
                f"the user stopped {agent_id}",
                meta={"id": agent_id, "status": "stopped"},
            )
        return f"stopped delegate {agent_id}"
    runner.require_native("stop")
    await runner.request("stop_task", task_id=agent_id)
    return f"stopped agent {agent_id}"


def open_tool_seconds(server: Server, name: str, tool_use_id: str) -> float | None:
    main = chat_transcript(server, name, None)
    call = main.chat.open_tools.get(tool_use_id) if main is not None else None
    if call is None or not call["ts"]:
        return None
    started = datetime.fromisoformat(call["ts"]).timestamp()
    return round(time.time() - started, 1)


def _question_rows(data):
    return [q for q in (data.get("questions") or []) if isinstance(q, dict)]


def _driver_question_info(
    server: Server, name: str, session_id: str, question_id: str
) -> tuple[str, list[dict], str, bool] | None:
    from flotilla.coordination.alerts import DRIVER_SOURCE, open_alerts

    for alert in open_alerts(
        server,
        "question",
        session_id,
        source=DRIVER_SOURCE,
        driver_question_id=question_id,
    ):
        data = alert["data"]
        kind = data.get("kind")
        if kind in ("permission", "question") and (qs := _question_rows(data)):
            return kind, qs, str(alert.get("text") or ""), True
    link = server.link(name)
    live_q = link.questions.get(question_id) if link is not None else None
    if (
        isinstance(live_q, dict)
        and live_q.get("kind") in ("permission", "question")
        and (qs := _question_rows(live_q))
    ):
        return live_q["kind"], qs, "", False
    from flotilla.coordination.approvals import open_approval_for_question

    approval = open_approval_for_question(server, session_id, question_id)
    if approval is not None and (qs := _question_rows(approval)):
        return "permission", qs, str(approval.get("question") or ""), False
    return None


def _ask_tool_answer_text(
    server: Server, session_id: str, tool_use_id: str, answers: dict[str, str]
) -> str | None:
    if not isinstance(answers, dict) or not answers:
        return None
    from flotilla.coordination.alerts import open_alerts

    alerts = open_alerts(
        server, "question", session_id, source=None, tool_use_id=tool_use_id
    )
    qs = _question_rows(alerts[0]["data"]) if alerts else []
    if len(qs) == 1:
        question = qs[0].get("question")
        keys = [question] if isinstance(question, str) else []
        raw = _answer_value(answers, keys, True)
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    if len(qs) > 1:
        parts = []
        for q in qs:
            q_text = q.get("question")
            raw = answers.get(q_text) if isinstance(q_text, str) else None
            if isinstance(raw, str) and raw.strip():
                label = q.get("header") or q_text
                parts.append(f"{label}: {raw.strip()}")
        if parts:
            return "; ".join(parts)
    if len(answers) == 1:
        raw = next(iter(answers.values()))
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    parts = [
        f"{k}: {v.strip()}"
        for k, v in answers.items()
        if isinstance(v, str) and v.strip()
    ]
    return "; ".join(parts) if parts else None


def _answer_value(answers, keys, single):
    if isinstance(answers, dict):
        for key in keys:
            if key in answers:
                return answers[key]
        if single and len(answers) == 1:
            return next(iter(answers.values()))
    return None


def _choice(question, raw, strict):
    from flotilla.coordination.interactive_requests import driver_options

    value = raw.strip() if isinstance(raw, str) else ""
    labels = [opt["label"] for opt in driver_options(question)]
    if value in labels:
        return value
    matches = [label for label in labels if label.lower() == value.lower()]
    if len(matches) == 1:
        return matches[0]
    if not labels or question.get("allowOther", False):
        return value or None
    for index, label in enumerate(labels, 1):
        if value == str(index):
            return label
    if strict:
        raise Refused(f"invalid choice: {raw!r}; expected one of: {', '.join(labels)}")
    return None


def _answer_details(info, answers, telegram):
    from flotilla.coordination.alerts import resolve_permission_choice
    from flotilla.coordination.approvals import decision_kind_for, permission_options

    if info is None:
        return None, None
    kind, questions, fallback, open_alert = info
    if kind == "permission":
        text = str(questions[0].get("question") or fallback or "")
        options = permission_options(questions)
        if options:
            raw = _answer_value(answers, [text], True)
            resolved = (
                resolve_permission_choice(options, raw) if raw is not None else None
            )
            if resolved is not None:
                option_id, label = resolved
                return label, decision_kind_for(options, option_id, label)
            if telegram and open_alert:
                labels = ", ".join(label for label, _, _ in options)
                raise Refused(
                    f"invalid permission choice: {raw!r}; expected one of: {labels}"
                )
        return None, None
    # Validate every answer, even when a secret prevents storing the display label.
    secret = any(q.get("isSecret") is True for q in questions)
    values = []
    for q in questions:
        keys = [
            key
            for key in (q.get("question"), q.get("id"))
            if isinstance(key, str) and key
        ]
        raw = _answer_value(answers, keys, len(questions) == 1)
        values.append(_choice(q, raw, open_alert))
    if secret or None in values:
        return None, None
    if len(values) == 1:
        return values[0], None
    return "; ".join(
        f"{q.get('header') or q.get('id') or q.get('question')}: {value}"
        for q, value in zip(questions, values)
    ), None


async def answer_question(
    server: Server,
    name: str,
    question_id: str,
    answers: dict[str, str],
    *,
    telegram_message: dict[str, int] | None = None,
    answered_via: str = "user",
    answered_by: str | None = None,
    answered_by_name: str | None = None,
    _locked: bool = False,
) -> dict:
    """Resolve a runner prompt under the board lock. Callers already holding it pass _locked=True."""
    from flotilla.coordination.alerts import (
        resolve_ask_tool_alert,
        resolve_driver_question_alert,
    )
    from flotilla.coordination.approvals import resolve_for_question

    async with nullcontext() if _locked else server.lock:
        runner = SessionController(server, name)
        session_id = runner.session.id
        info = _driver_question_info(server, name, session_id, question_id)
        canonical_label, decision_kind = _answer_details(
            info, answers, telegram_message is not None
        )
        origin_key = (session_id, question_id)
        close_by = "manager" if answered_via == "manager" else "user"
        resolved_by_name = answered_by_name
        if resolved_by_name is None and answered_by is not None:
            resolved_by_name = server.log.name_of(answered_by)
        actor = {
            "answered_via": answered_via,
            "answered_by": answered_by,
            "answered_by_name": resolved_by_name,
            "answer": canonical_label,
            "decision_kind": decision_kind,
        }
        server.pending_permission_actors[origin_key] = {**actor, "close_by": close_by}
        if telegram_message is not None:
            server.pending_permission_origins[origin_key] = telegram_message
        ok = False
        try:
            reply = await runner.request(
                "answer", id=question_id, answers=answers, check=False
            )
            if not reply["ok"]:
                error = str(reply.get("error") or "")
                if (
                    reply.get("code") == "no_question"
                    or "no open question" in error.lower()
                ):
                    raise Unknown(error)
                raise Refused(error)
            ok = True
            resolution = dict(reason="answered", **actor)
            resolve_for_question(server, *origin_key, close_by=close_by, **resolution)
            resolve_driver_question_alert(
                server, *origin_key, telegram_message=telegram_message, **resolution
            )
            resolve_ask_tool_alert(
                server,
                *origin_key,
                reason="answered",
                answer=_ask_tool_answer_text(server, *origin_key, answers),
                answered_via=answered_via,
                telegram_message=telegram_message,
            )
        finally:
            server.pending_permission_actors.pop(origin_key, None)
            if not ok and telegram_message is not None:
                server.pending_permission_origins.pop(origin_key, None)
        current_name = server.log.name_of(session_id)
        if answered_via == "user" and current_name is not None:
            from flotilla.coordination.unread_alerts import mark_user_responded

            mark_user_responded(server, current_name)
        return {"id": question_id, "answered": True}
