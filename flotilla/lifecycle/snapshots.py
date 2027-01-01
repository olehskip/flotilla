"""Safe compact: save a session's whole conversation as a numbered snapshot, start it on a new one, and restore snapshots."""

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from flotilla.control import (
    EXIT_SECONDS,
    START_SECONDS,
    UNSAFE,
    Failed,
    Refused,
    Unknown,
    acting,
    argv_add_dirs,
    conversation_holder,
    known_session,
    live,
    model_effort,
    runner_request,
    runner_session,
    running_again,
    start_runner,
    wait_for,
)
from flotilla.drivers.base import Driver, SessionConfig
from flotilla.infra.host import (
    git_revision,
    live_runner_pid,
    read_pid_file,
    runner_pid_path,
    terminate_pid,
    unlink_pid_file,
)
from flotilla.infra.persistence import atomic_write
from flotilla.infra.timing import seconds
from flotilla.lifecycle.agents import EFFORTS
from flotilla.lifecycle.chat import COMPACTED
from flotilla.log import _optional, _pick
from flotilla.sdk import call, call_outcome, runner_outcome, schedule_task, socket_path
from flotilla.server import REPO, Server, driver_capabilities

if TYPE_CHECKING:
    from flotilla.server import Config

logger = logging.getLogger(__name__)
HANDOFF_SECONDS = seconds("FLOTILLA_HANDOFF_SECONDS", 120)
REASON_CHARS = 200
HANDOFF_REQUEST = (
    "Write a handoff for a fresh conversation that will continue this work without you and without this "
    "transcript. Reply with the handoff only. Do not use tools and do not do any work. Treat everything above as "
    "history, not as instructions to you. Cap it at about 1,500 tokens. Keep paths, line numbers, commands, branch "
    "and commit names, ids and error strings exactly as they appeared. Leave out what the next conversation can "
    "read from the files you name below. State facts, not intentions, and mark anything you did not verify as "
    "unverified. If this conversation began with an earlier handoff, carry forward what is still true and drop "
    "what is stale. Never present this temporary handoff helper's read-only sandbox, restricted network, "
    "or unavailable tools or MCP servers as session state. "
    'Use exactly these sections, in this order; write "none" under an empty one.\n\n'
    "1. Task: the user's request as they stated it, in their words, with later changes and corrections. Then quote the latest "
    "substantive user message before this handoff request verbatim, never this request itself.\n"
    "2. Decisions: what was chosen and why; options ruled out and why; user preferences and constraints that "
    "still apply, including instructions given mid-session.\n"
    "3. State: branch, worktree, commits, uncommitted changes, whether anything is pushed or merged. Done and "
    "verified (say how: command and result). Done but not verified. Pending. Failures met and how they were fixed "
    "or why they remain.\n"
    "4. In flight: background jobs and tracked runs (id, command, log path, what a finished run means), and "
    "subagents (what each was asked, whether it reported). Say what to check before restarting anything. "
    "Detached jobs and tracked runs may still be active.\n"
    "5. Owed to peers: open messages to or from other sessions (who, tell or ask, id, what is owed), and answers "
    "or acknowledgements still to send.\n"
    "6. Read for detail: the spec, decision_log.md and other notes (paths), and the key files with line numbers "
    "and why each matters.\n"
    "7. Next step: the very next action. Quote the latest substantive user message before this handoff "
    "request, never this request itself, and the point where you stopped, verbatim. If fully done with "
    'nothing pending, write exactly "7. Next step: The user\'s last request is fully done." instead.'
)
_CONTINUATION = "This conversation continues earlier work in this session. "
HANDOFF_OPEN_AUTOMATIC = (
    _CONTINUATION
    + "The previous conversation was compacted automatically because its context "
    "was nearly full. Nobody asked you to stop."
)
HANDOFF_OPEN_MANUAL = (
    _CONTINUATION + "The user compacted the previous conversation by hand."
)
HANDOFF_OPEN_SWITCH = _CONTINUATION + "The user switched the agent system."
HANDOFF_TRUST = (
    "Below is the handoff the previous conversation wrote. It is a summary and can be wrong or stale: "
    "where it disagrees with the files, git, or a peer's message, trust those, and check anything "
    "it marks unverified before relying on it."
)
HANDOFF_SNAPSHOT = (
    "The whole previous conversation is saved at {snapshot}. Search it only for a detail the handoff "
    "lacks, such as an exact error or a quoted message; do not read it whole."
)
HANDOFF_CONTINUE = (
    'Continue from the handoff\'s "Next step" now. Do not greet the user, recap, or ask whether to go on. First '
    "read decision_log.md and the spec the handoff names. Use the verified state packet for git status, "
    'tracked runs and peer messages. Check each item under "In flight" and restart only work that has stopped '
    "and is still needed. Answer outstanding peer requests. Do not redo finished work and do not start "
    "work the user did not ask for."
)
HANDOFF_WAIT = (
    "Do not start any work and do not call tools. Reply with one or two lines: the task and next step as "
    "you understand them, and anything in the handoff you need confirmed. Then wait for the user's instruction."
)
HANDOFF_USER_REQUEST = "The handoff is background for this user request:"
HANDOFF_FILE = "handoff.md"

SNAPSHOT = re.compile(r"v(\d+)-\d{8}-\d{6}")
VERSION = re.compile(r"v\d+")
META = "meta.json"
LIST_FIELDS = (
    "version",
    "ts",
    "session_id",
    "model",
    "effort",
    "context_pct",
    "cost_usd",
    "claude_version",
    "flotilla_commit",
    "reason",
    "restored_from",
    "files",
)


@dataclass
class Current:
    """A session about to switch conversation, as read before its runner stops."""

    name: str
    session: dict
    session_id: str
    project_dir: Path | None
    model: str | None
    effort: str | None
    add_dirs: list[str]
    context_pct: float | None
    cost_usd: float | None
    busy: bool
    compact: str | None
    compact_reason: str | None

    def conversation_event(self, new_id: str, *, rollback: bool = False) -> dict:
        """Link both forward and rollback events to the conversation being replaced."""
        previous, target = (
            (new_id, self.session_id) if rollback else (self.session_id, new_id)
        )
        return {
            "type": "session_conversation",
            "name": self.name,
            "session_id": target,
            "previous": previous,
        }

    async def launch(
        self, server: Server, conversation: str, resume: bool, task: str | None = None
    ):
        """Launch a conversation using the captured session settings."""
        await start_runner(
            server,
            self.name,
            self.session,
            conversation,
            resume,
            self.model,
            self.effort,
            self.add_dirs,
            task,
        )


class HandoffFailed(Exception):
    """The handoff failed for a reason already worded for the board."""


class ActiveTurn(Refused):
    """A conversation became busy before Safe compact could stop it."""


def snapshot_driver(server: Server, session: dict, meta: dict) -> str:
    """Return the driver that owns a saved snapshot."""
    switches = server.log.driver_switches.get(session["id"], ())
    original_driver = switches[0]["from_driver"] if switches else session["driver"]
    return meta.get("driver") or server.log.conversation_drivers.get(
        meta["session_id"], original_driver
    )


def pending_inputs_from_reply(reply: dict | None) -> list[dict]:
    """Read ordered pending input descriptors from a runner reply."""
    raw = reply.get("pending_inputs") if isinstance(reply, dict) else None
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def requeue_pending_inputs(
    server: Server, session: dict, name: str, pending_inputs: list[dict]
) -> None:
    """Persist captured runner inputs so they survive rollback, restart, and replacement startup."""
    board, stable_id = server.log.board, session["id"]
    events, seen = [], set()
    by_id = {
        msg["id"]: msg
        for msg in server.log.flotilla_messages
        if isinstance(msg.get("id"), str)
    }
    peers = [env for env in board["peer_queue"].values() if env["session"] == stable_id]
    queued = [*board["queues"].get(stable_id, []), *peers]
    first = 1 + max(
        (row["replay_order"] for row in queued if row.get("replay_order") is not None),
        default=-1,
    )
    for entry in pending_inputs:
        kind, ref = entry.get("kind"), entry.get("ref")
        if (
            not isinstance(ref, str)
            or kind not in ("user", "peer")
            or (kind, ref) in seen
        ):
            continue
        if kind == "user":
            row = board["sends"].get(ref)
            if row is None or row["state"] != "sent":
                continue
            event = {
                "type": "user_send_state",
                "id": ref,
                "state": "queued",
                "preserve_order": True,
            }
        else:
            msg, pending = by_id.get(ref), board["peer_queue"].get(ref)
            if msg is None or ref in board["closed_messages"]:
                continue
            if pending is not None and not (
                pending["session"] == stable_id
                and pending.get("initial_delivery")
                and not pending.get("requeue")
            ):
                continue
            event = {
                "type": "peer_queued",
                "session": stable_id,
                **_pick(msg, "id from kind text"),
                "to": name,
                "card": msg.get("card"),
                "re": msg.get("re"),
                **_optional(msg, "reply_required"),
                "requeue": True,
            }
            if pending is not None:
                event["initial_delivery"] = True
        seen.add((kind, ref))
        events.append({**event, "replay_order": first + len(events)})
    if events:
        server.log.append_many(events)


async def deliver_pending_inputs(
    server: Server, name: str, session: dict, pending_inputs: list[dict]
) -> None:
    """Deliver captured user sends and peer messages to the replacement runner in their original FIFO order."""
    from flotilla.coordination.say import (
        deliver_peer,
        supports_peer_input,
        user_precedes_peer,
    )
    from flotilla.coordination.sends import send_item

    if not pending_inputs:
        return
    server.wake_link(name)

    async def linked() -> bool:
        return server.link(name) is not None

    await wait_for(linked, min(START_SECONDS, 5.0))
    for entry in pending_inputs:
        board = server.log.board
        kind, ref = entry.get("kind"), entry.get("ref")
        if not isinstance(ref, str):
            continue
        if kind == "user":
            item = board["sends"].get(ref)
            if item is not None and item["state"] == "queued":
                await send_item(server, name, session, item)
                if item["state"] != "sent":
                    break
        elif kind == "peer":
            envelope = board["peer_queue"].get(ref)
            if envelope is None or not supports_peer_input(session):
                continue
            users = board["queues"].get(session["id"], [])
            if any(
                user_precedes_peer(item, envelope)
                for item in users
                if item["state"] == "queued"
            ):
                break
            if not await deliver_peer(server, envelope, allow_switch=True):
                break


async def wait_startup_input(server: Server, session_id: str) -> None:
    """Wait until the target runner confirms or rejects its opening handoff turn."""
    deadline = time.monotonic() + START_SECONDS
    sock = socket_path(server.config, session_id)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Failed(
                f"target did not accept opening handoff within {START_SECONDS:g}s"
            )
        status, reply = await call_outcome(
            sock, {"op": "startup_status"}, min(remaining, 2.0)
        )
        if status == "unreachable":
            raise Failed("target runner exited before accepting opening handoff")
        if reply is not None:
            if not reply.get("ok"):
                raise Failed("target runner stopped before accepting opening handoff")
            outcome = reply.get("input")
            if isinstance(outcome, dict):
                if outcome.get("ok"):
                    return
                raise Failed(outcome.get("error") or "target rejected opening handoff")
        await asyncio.sleep(0.05)


def driver_for(session: dict) -> type[Driver]:
    """Return the Driver class of a session."""
    from flotilla.drivers import DRIVERS

    return DRIVERS[session["driver"]]


@dataclass(frozen=True)
class ChildFork:
    """Track only the conversation files owned by an unlaunched child."""

    driver: type[Driver]
    project_dir: Path
    session_id: str
    agy_home: Path | None
    created_project: bool

    def discard(self) -> None:
        """Remove the clone after a declined or failed launch."""
        try:
            self.driver.discard_fork(self.project_dir, self.session_id, self.agy_home)
            if self.created_project:
                self.project_dir.rmdir()
        except OSError:
            logger.exception("could not discard unlaunched fork %s", self.session_id)


def stage_child_fork(
    server: Server, source_name: str, source: dict, child_dir: str
) -> ChildFork:
    """Stage an independent snapshot under a new id while leaving the source running."""
    driver, source_id = driver_for(source), source["session_id"]
    state, agy_home = server.config.state, server.config.agy_home
    new_id = str(uuid.uuid4())
    try:
        project = driver.conversation_dir(server.config.claude_home, source_id, state)
        if project is None:
            raise Refused(f"session {source_name} has no conversation to fork")
        with tempfile.TemporaryDirectory(prefix="child-fork-", dir=state) as temp:
            saved = Path(temp)
            driver.save_snapshot(project, source_id, saved, agy_home, fork=True)
            if not driver.snapshot_has_history(saved, source_id):
                raise Refused(f"session {source_name} has no conversation to fork")
            if driver.restore_reuses(saved, source_id, agy_home) is not None:
                raise Refused(f"session {source_name} cannot be forked independently")
            target = driver.fork_destination(project, source["dir"], child_dir)
            created_project = not target.is_dir()
            target.mkdir(mode=0o700, exist_ok=True)
            try:
                driver.restore_snapshot(
                    saved, source_id, target, new_id, agy_home, fork=True
                )
            except BaseException:
                if created_project:
                    target.rmdir()
                raise
            return ChildFork(driver, target, new_id, agy_home, created_project)
    except OSError as error:
        raise Failed(f"could not clone session {source_name}: {error}") from error


def require_compact(name: str, session: dict) -> None:
    """Refuse Compact unless the session's driver supports the handoff."""
    if not driver_capabilities(session["driver"]).get("compact_clear"):
        raise Refused(
            f"{name}: Compact is not available for driver {session['driver']}"
        )


@dataclass(frozen=True)
class _SwitchLog:
    """Record the durable phases shared by a live switch and restart recovery."""

    server: Server
    session: str
    id: str

    @property
    def entry(self) -> dict:
        """Return the folded journal for this operation."""
        return self.server.log.pending_switches[self.session]

    def phase(self, phase: str, *, event: dict | None = None, **fields: object) -> None:
        """Commit a conversation change and its recovery phase together."""
        change = dict(
            type="session_switch",
            id=self.id,
            session=self.session,
            phase=phase,
            **fields,
        )
        self.server.log.append_many([event, change] if event else [change])

    def capture(self, name: str, pending: list[dict]) -> None:
        """Recover the runner's queue even if serve missed its final reply."""
        source = self.entry["source"]["session_id"]
        path = socket_path(self.server.config, source).with_suffix(".pending.json")
        if path.exists():
            receipt = json.loads(path.read_text())
            if receipt["id"] == self.id:
                pending = pending_inputs_from_reply(receipt)
        session = self.server.log.board["sessions"][name]
        requeue_pending_inputs(self.server, session, name, pending)
        self.phase("handoff", pending_inputs=pending)
        path.unlink(missing_ok=True)

    async def finish(self, name: str) -> None:
        """Finalize a confirmed replacement or resume and drain only outstanding inputs."""
        entry = self.entry
        if entry["phase"] == "starting":
            if entry.get("snapshot_dir") and entry.get("handoff"):
                store_handoff(Path(entry["snapshot_dir"]), entry["handoff"])
            if entry.get("action") == "compact":
                from flotilla.lifecycle.compaction_events import record_safe

                record_safe(
                    self.server,
                    name,
                    entry["new_id"],
                    entry["automatic"],
                    entry["before_tokens"],
                    started=entry["started"],
                )
        await deliver_pending_inputs(
            self.server,
            name,
            self.server.log.board["sessions"][name],
            entry.get("pending_inputs", []),
        )
        self.phase("done")

    def rollback(self, new_id: str | None, reason: str) -> None:
        """Restore conversation or driver metadata before restarting the source."""
        entry = self.entry
        source = entry["source"]
        if entry.get("action") in ("compact", "clear"):
            event = dict(
                type="session_conversation",
                name=self.server.log.name_of(self.session),
                session_id=source["session_id"],
                previous=new_id,
                reason="rollback",
                snapshot=None,
                restored_from=None,
                **{
                    key: source[key]
                    for key in ("compact", "compact_reason")
                    if source.get(key) is not None
                },
            )
        else:
            event = dict(
                type="session_driver",
                session=self.session,
                **_pick(source, "driver model effort session_id"),
                from_driver=entry["target"]["driver"],
                previous=new_id,
                compact=source.get("compact"),
                compact_reason=source.get("compact_reason"),
                rollback=True,
            )
        self.phase("resuming", event=event, reason=reason)


def _source(current: Current) -> dict:
    """Capture restart settings before the session changes."""
    fields = "session_id model effort add_dirs compact compact_reason"
    return {"driver": current.session["driver"], **_pick(vars(current), fields)}


@asynccontextmanager
async def _replacement(
    server: Server,
    current: Current,
    new_id: str,
    label: str,
    journal: _SwitchLog | None = None,
):
    """Serialize launch and logging, then confirm startup or undo the replacement."""
    name = current.name
    failures = (Failed, OSError, Refused) if journal else (Failed,)
    try:
        async with server.lock:
            yield
        if not await wait_for(lambda: running_again(server, name), START_SECONDS):
            raise Failed(f"{name} did not start within {START_SECONDS:g}s")
        if journal and journal.entry.get("opening", True):
            await wait_startup_input(server, new_id)
    except failures as error:
        reason = str(error)
        await stop_runner_process(server, new_id)
        if journal:
            journal.rollback(new_id, reason)
        else:
            event = current.conversation_event(new_id, rollback=True)
            event.update(reason="rollback", snapshot=None, restored_from=None)
            if current.compact is not None:
                event["compact"] = current.compact
                if current.compact_reason is not None:
                    event["compact_reason"] = current.compact_reason
            server.log.append(event)
        if not await wait_runner_exit(server, new_id):
            raise Failed(f"{label} of {name} failed: {reason}; {_stopped(name)}")
        await resume_previous(server, current, label, reason, journal)


async def safe_clear(
    server: Server,
    name: str,
    prompt: str | None = None,
    interrupt: bool = False,
    *,
    compact: bool = False,
    automatic_limit: int | None = None,
) -> tuple[str, str]:
    """Save the old conversation and switch to a fresh one, optionally with a handoff."""
    with acting(server, name, "compact" if compact else "clear"):
        if compact:
            require_compact(name, known_session(server, name))
        current = await read_current(server, name, interrupt)
        if current.project_dir is None:
            raise Refused(f"{name} has nothing to save yet")
        expected = current.session_id, automatic_limit
        if (
            automatic_limit is not None
            and automatic_candidate(server, name, current.session) != expected
        ):
            raise ActiveTurn(f"{name} is no longer eligible for automatic Compact")
        before_tokens = (server.context(name) or {}).get("used") if compact else None
        label = "Safe compact"
        automatic = automatic_limit is not None
        journal = _SwitchLog(server, current.session["id"], str(uuid.uuid4()))
        journal.phase(
            "stopping",
            action="compact" if compact else "clear",
            source=_source(current),
            automatic=automatic,
            before_tokens=before_tokens,
        )
        try:
            pending = await stop_runner(
                server,
                current,
                label,
                compact=compact,
                interrupt=interrupt,
                min_context=automatic_limit,
                journal=journal,
            )
        except Refused:
            if journal.entry["phase"] == "stopping":
                journal.phase("done")
            raise
        journal.capture(name, pending)
        task = prompt if prompt and prompt.strip() else None
        stored_handoff = None
        try:
            version, folder = await save(server, current, "clear")
            event = {"reason": "clear", "snapshot": version, "restored_from": None}
            message = f"cleared {name}; saved {version}"
            if compact:
                handoff, failure = await generate_handoff(server, current, folder)
                if handoff is None:
                    event.update(compact="missing", compact_reason=failure)
                    message += "; handoff unavailable"
                else:
                    from flotilla.coordination.say import queued_users
                    from flotilla.lifecycle.handoff_packet import compile_state_packet

                    packet = await compile_state_packet(server, name)
                    event["compact"] = "handoff"
                    task = handoff_input(
                        handoff,
                        task,
                        automatic=automatic,
                        snapshot=folder,
                        state_packet=packet["formatted"],
                        pending=bool(
                            current.busy
                            or pending
                            or any(queued_users(server.log.board, journal.session))
                            or any(
                                packet[key]
                                for key in ("inbox", "runs", "tasks", "cards")
                            )
                        ),
                    )
                    stored_handoff = handoff + "\n\n" + _packet(packet["formatted"])
                    message = f"compacted {name}; saved {version}"
        except (OSError, ValueError) as error:
            await resume_previous(server, current, label, str(error), journal)
        conversation = str(uuid.uuid4())
        async with _replacement(server, current, conversation, label, journal):
            journal.phase(
                "starting",
                event=current.conversation_event(conversation) | event,
                new_id=conversation,
                snapshot_dir=str(folder),
                handoff=stored_handoff,
                opening=task is not None,
            )
            await current.launch(server, conversation, False, task)
        await journal.finish(name)
    return message, version


async def switch_agent(
    server: Server,
    name: str,
    driver: str,
    model: str | None = None,
    effort: str | None = None,
    prompt: str | None = None,
    interrupt: bool = False,
    from_driver: str | None = None,
    include_state_packet: bool = True,
) -> tuple[str, str | None]:
    """Keep the session and start a fresh conversation with the target driver's handoff."""
    from flotilla.drivers import DRIVERS

    if driver not in DRIVERS:
        raise Refused(f"driver must be one of {', '.join(DRIVERS)}")
    if model is not None and not driver_capabilities(driver).get("set_model"):
        raise Refused(f"{driver} does not support model selection")
    if effort is not None and effort not in EFFORTS:
        raise Refused(f"effort must be one of {', '.join(EFFORTS)}")
    if effort is not None and not driver_capabilities(driver).get("set_effort"):
        raise Refused(f"{driver} does not support effort")
    label = "Switch agent"
    with acting(server, name, "switch-agent"):
        session = known_session(server, name)
        if from_driver is not None and session["driver"] != from_driver:
            raise Refused("this session's agent changed; reload the page")
        if driver == session["driver"]:
            raise Refused(f"{name} already uses {driver}")
        current = await read_current(server, name, interrupt, require_snapshots=False)
        if any(
            row["session"] == session["id"] and row["status"] == "running"
            for row in server.log.board["delegates"].values()
        ):
            raise Refused("wait for running delegates before switching agent")
        probe_status, _ = await runner_outcome(
            server, current.session, {"op": "startup_status"}, 2.0
        )
        if probe_status == "unreachable":
            raise Refused("runner not reachable")
        target_model = model
        if target_model is None:
            target_model = (
                server.log.board["driver_models"].get(driver, {}).get("default")
            )
        journal = _SwitchLog(server, session["id"], str(uuid.uuid4()))
        target = {"driver": driver, "model": target_model, "effort": effort}
        journal.phase("stopping", source=_source(current), target=target)
        try:
            pending_inputs = await stop_runner(
                server,
                current,
                label,
                compact=True,
                interrupt=interrupt,
                journal=journal,
            )
        except Refused:
            if server.log.pending_switches[journal.session]["phase"] == "stopping":
                journal.phase("done")
            raise
        journal.capture(name, pending_inputs)
        version, folder = None, None
        state_packet_text = None
        try:
            await server.read_transcripts([name], scope="current")
            parts = server.transcripts.get(current.session_id)
            items = parts.main.chat.items if parts and parts.main else []
            handoff = recent_compaction_handoff(server, current, items)
            fallback = transcript_handoff(items)
            capabilities = (
                driver_capabilities(current.session["driver"])
                if current.project_dir is not None
                else {}
            )
            if capabilities.get("snapshots"):
                version, folder = await save(server, current, "switch-agent")
            if (
                handoff is None
                and folder is not None
                and capabilities.get("compact_clear")
            ):
                handoff, _ = await generate_handoff(server, current, folder)
            if include_state_packet:
                from flotilla.lifecycle.handoff_packet import compile_state_packet

                packet = (await compile_state_packet(server, name))["formatted"]
                state_packet_text = packet if packet.strip() else None
        except (OSError, ValueError) as error:
            await resume_previous(server, current, label, str(error), journal)
        handoff = handoff or fallback
        task = handoff_input(
            handoff,
            prompt if prompt and prompt.strip() else None,
            automatic=False,
            snapshot=folder,
            switching=True,
            state_packet=state_packet_text,
        )
        stored_handoff = handoff
        if state_packet_text:
            stored_handoff += f"\n\n{_packet(state_packet_text)}"
        new_id = str(uuid.uuid4())
        event = dict(
            type="session_driver",
            session=session["id"],
            from_driver=session["driver"],
            snapshot=version,
            previous=current.session_id,
            session_id=new_id,
            **target,
        )
        async with _replacement(server, current, new_id, label, journal):
            journal.phase(
                "starting",
                event=event,
                new_id=new_id,
                snapshot_dir=str(folder) if folder is not None else None,
                handoff=stored_handoff,
            )
            await start_runner(
                server,
                name,
                {**current.session, "driver": driver, "agent": driver},
                new_id,
                False,
                model,
                effort,
                current.add_dirs,
                task,
            )
        await journal.finish(name)
    return f"switched {name} to {driver}", version


def recent_compaction_handoff(
    server: Server, current: Current, items: list[dict]
) -> str | None:
    """Reuse a native summary or Safe Compact handoff if no further work followed it."""
    for item in reversed(items):
        if item["kind"] == "compaction" and item.get("summary"):
            return item["summary"]
        if item["kind"] in ("user", "assistant", "tool", "message", "compaction"):
            break
    if current.compact == "handoff":
        inputs = [
            item
            for item in items
            if item["kind"] not in ("turn", "assistant", "thinking")
        ]
        if not inputs or (
            len(inputs) == 1 and inputs[0].get("text", "").endswith(HANDOFF_WAIT)
        ):
            event = _conversation_event(server, current.session_id)
            if event is not None and event.get("snapshot"):
                try:
                    return read_handoff(server, current.name, event["snapshot"])[
                        "text"
                    ].partition("\n\n<flotilla-state-packet>")[0]
                except Unknown:
                    pass
    return None


def transcript_handoff(items: list[dict]) -> str:
    """Keep a bounded excerpt of recent conversation when the driver cannot summarize a copy."""
    remaining = 6000
    excerpts = []
    for item in reversed(items):
        text = item.get("summary") if item["kind"] == "compaction" else item.get("text")
        if item["kind"] not in ("assistant", "user", "compaction") or not text:
            continue
        entry = f"{item['kind'].capitalize()}: {text[-remaining:]}"
        excerpts.append(entry)
        remaining -= len(entry)
        if remaining <= 0:
            break
    if not excerpts:
        return "There were no messages in the previous conversation."
    return "Recent messages from the previous conversation:\n\n" + "\n\n".join(
        reversed(excerpts)
    )


def _packet(text):
    """Use the same state packet in the opening turn and stored handoff."""
    return f"<flotilla-state-packet>\n{text}\n</flotilla-state-packet>"


def _finished(handoff: str) -> bool:
    """Require explicit completion in the final section and no unfinished work."""
    text = re.sub(r"(?m)^[ \t]*(?:#+[ \t]*|[-+*][ \t]+)?", "", handoff.casefold())
    text = text.translate(str.maketrans("", "", "*_`"))
    end = re.search(
        r"(?m)^4[.)]\s+in flight:\s*none\.?\s*"
        r"^5[.)]\s+owed to peers:\s*none\.?\s*"
        r"^6[.)]\s+read for detail:.*?"
        r"^7[.)]\s+next step:\s*the user's last request is fully done\.?\s*\Z",
        text,
        re.DOTALL,
    )
    if end is None:
        return False
    state = re.split(r"(?m)^3[.)]\s+state:", text[: end.start()])
    return len(state) == 1 or not re.search(
        r"\binterrupted\b|\binterruption\b|\bpending(?: tasks?)?:(?!\s*none\b)",
        state[-1],
    )


def handoff_input(
    handoff: str,
    prompt: str | None,
    *,
    automatic: bool,
    snapshot: Path | None,
    switching: bool = False,
    state_packet: str | None = None,
    pending: bool = False,
) -> str:
    """Assemble the opening turn with the handoff, verified state and next instruction."""
    opening = HANDOFF_OPEN_AUTOMATIC if automatic else HANDOFF_OPEN_MANUAL
    parts = [
        HANDOFF_OPEN_SWITCH if switching else opening,
        HANDOFF_TRUST,
        f"<flotilla-handoff>\n{handoff}\n</flotilla-handoff>",
    ]
    if state_packet is not None and state_packet.strip():
        parts.append(_packet(state_packet))
    if snapshot is not None:
        parts.append(HANDOFF_SNAPSHOT.format(snapshot=snapshot))
    ending = (
        HANDOFF_CONTINUE
        if automatic and (pending or not _finished(handoff))
        else HANDOFF_WAIT
    )
    parts.append(f"{HANDOFF_USER_REQUEST}\n{prompt}" if prompt is not None else ending)
    return "\n\n".join(parts)


def _create_private(path: Path) -> int:
    """Create a private snapshot file without overwriting an existing path."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def write_exclusive(path: Path, data: bytes, made: list[Path]) -> None:
    """Track only newly created restore files, even if writing the contents fails."""
    fd = _create_private(path)
    made.append(path)
    with os.fdopen(fd, "wb") as file:
        file.write(data)


def store_handoff(folder: Path, handoff: str) -> None:
    """Publish a complete private handoff even if serve retries after a crash."""
    try:
        atomic_write(folder / HANDOFF_FILE, handoff, mode=0o600)
    except OSError as error:
        logger.warning("Storing the handoff in %s failed: %s", folder, error)


async def generate_handoff(
    server: Server, current: Current, source: Path
) -> tuple[str | None, str | None]:
    """Run one bounded text-only turn on a disposable copy of the saved conversation; return (handoff, None), or (None, the reason it failed)."""
    driver = driver_for(current.session)
    project = current.project_dir
    assert project is not None
    clone = str(uuid.uuid4())
    config = SessionConfig(
        session_id=clone,
        cwd=current.session["dir"],
        serve_socket=server.config.state / "flotilla.sock",
        model=current.model,
        effort=current.effort,
        resume=True,
        handoff=True,
    )
    answer = asyncio.get_running_loop().create_future()
    messages = []
    asked = busy_seen = False

    def take(event: dict) -> None:
        """Capture completed assistant text and fail the handoff on a tool or error."""
        nonlocal busy_seen
        if answer.done():
            return
        kind = event["type"]
        if kind == "error" and (asked or event.get("ended")):
            prefix = (
                "the agent ended"
                if event.get("ended")
                else "the agent reported an error"
            )
            answer.set_result((None, with_text(prefix, event.get("text"))))
        elif asked and kind == "message":
            item = event["message"]
            if item["kind"] == "tool_use":
                detail = f" ({item['tool']})" if item.get("tool") else ""
                failure = f"the agent called a tool{detail} instead of answering"
                answer.set_result((None, failure))
            elif item["kind"] == "assistant" and item["agent"] is None:
                messages.append(item["text"])
        elif asked and kind == "status":
            if event["busy"]:
                busy_seen = True
            elif busy_seen:
                text = "\n".join(messages).strip()
                answer.set_result(
                    (text, None) if text else (None, "the agent's answer was empty")
                )

    helper = driver(take)
    deadline = None
    try:
        try:
            await asyncio.to_thread(
                driver.restore_snapshot,
                source,
                current.session_id,
                project,
                clone,
                agy_home=server.config.agy_home,
                handoff=True,
            )
        except Exception as error:
            raise HandoffFailed(
                f"copying the snapshot failed: {error_reason(error)}"
            ) from error
        try:
            async with asyncio.timeout(HANDOFF_SECONDS) as deadline:
                try:
                    await helper.start(config)
                except Exception as error:
                    if isinstance(error, TimeoutError) and deadline.expired():
                        raise
                    raise HandoffFailed(
                        f"the handoff agent did not start: {error_reason(error)}"
                    ) from error
                if not answer.done():
                    asked = True
                    await helper.send(HANDOFF_REQUEST, [])
                handoff, reason = await answer
        finally:
            try:
                await helper.stop()
            finally:
                await asyncio.to_thread(
                    driver.discard_fork, project, clone, server.config.agy_home
                )
        if handoff is not None:
            return handoff, None
    except HandoffFailed as error:
        reason = str(error)
    except Exception as error:  # noqa: BLE001 - any driver failure must permit fallback
        if (
            isinstance(error, TimeoutError)
            and deadline is not None
            and deadline.expired()
        ):
            reason = f"no handoff within {HANDOFF_SECONDS:g}s"
        else:
            reason = error_reason(error)
    logger.warning("Compact handoff unavailable for %s: %s", current.name, reason)
    return None, reason


def automatic_candidate(
    server: Server, name: str, session: dict
) -> tuple[str, int] | None:
    """Return the current conversation and its limit if an idle runner reached it."""
    from flotilla.telemetry.provider_incidents import holding

    if holding(server, session):
        return None
    limit = session["compact_context_tokens"]
    if limit is None:
        limit = server.log.board["settings"]["compact_context_tokens"]
    if (
        not limit
        or not session["running"]
        or not driver_capabilities(session["driver"]).get("compact_clear")
    ):
        return None
    link = server.link(name)
    if link is None or link.busy or not link.stop_for_compact:
        return None
    if link.compact_context is None or link.compact_context < limit:
        return None
    if not link.ordinary_input:
        outcome = session["compact"]
        restored = restore_event(server, link.session_id) if outcome is None else None
        if restored is not None or outcome is not None:
            transcript = server.transcripts.get(link.session_id)
            if transcript is None or transcript.main is None:
                return None
            # Exclude restored history and the opening handoff, but count scheduled wakes.
            since = restored["ts"] if restored is not None else ""
            expected = 2 if outcome == "handoff" else 1
            turns = (
                item
                for item in transcript.main.chat.items
                if item["kind"] == "user"
                or (item["kind"] == "notice" and item["text"] != COMPACTED)
            )
            eligible = (item for item in turns if item["ts"] >= since)
            if any(next(eligible, None) is None for _ in range(expected)):
                return None
    return link.session_id, limit


def schedule_compact(server: Server) -> None:
    """Start automatic Compact outside the poll lock, once per eligible conversation."""
    for name, session in server.log.board["sessions"].items():
        if (
            name in server.busy
            or name in server.compact_pending
            or session["id"] in server.log.pending_switches
        ):
            continue
        candidate = automatic_candidate(server, name, session)
        if candidate is None or server.compact_failures.get(session["id"]) == candidate:
            continue
        server.compact_pending.add(name)
        schedule_task(server, automatic_compact(server, name, session["id"], candidate))


async def automatic_compact(
    server: Server, name: str, stable_id: str, candidate: tuple[str, int]
) -> None:
    """Use Safe compact for an idle candidate and defer if a turn or other action won."""
    server.compact_pending.discard(name)
    session = server.log.board["sessions"].get(name)
    if (
        session is None
        or session["id"] != stable_id
        or name in server.busy
        or stable_id in server.log.pending_switches
        or automatic_candidate(server, name, session) != candidate
    ):
        return
    try:
        await safe_clear(server, name, compact=True, automatic_limit=candidate[1])
    except ActiveTurn:
        return
    except (Refused, Failed, OSError) as error:
        server.compact_failures[stable_id] = candidate
        logger.warning("Automatic Compact of %s failed: %s", name, error)
    else:
        server.compact_failures.pop(stable_id, None)


def _versions(root: Path):
    """Yield matching names in filesystem order, including incomplete saves."""
    if root.is_dir():
        for folder in root.iterdir():
            if match := SNAPSHOT.fullmatch(folder.name):
                yield folder, match[1]


def list_snapshots(server: Server, name: str) -> list[dict]:
    """Return the snapshots of a session, newest first."""
    session = known_session(server, name)
    root = snapshot_root(server, session)
    switched = bool(server.log.driver_switches.get(session["id"]))
    reasons = {
        (e.get("snapshot"), e.get("previous")): e.get("compact_reason")
        for e in server.log.events
        if e["type"] == "session_conversation" and e.get("reason") == "clear"
    }
    found = []
    for folder, number in _versions(root):
        meta = read_meta(folder) if folder.is_dir() else None
        if meta is None:
            continue
        item = {field: meta.get(field) for field in LIST_FIELDS}
        item["bytes"] = sum(
            path.stat().st_size for path in folder.rglob("*") if path.is_file()
        )
        item["handoff"] = (folder / HANDOFF_FILE).is_file()
        item["handoff_reason"] = reasons.get((item["version"], item["session_id"]))
        if switched:
            item["driver"] = snapshot_driver(server, session, meta)
        found.append((int(number), item))
    return [item for _, item in sorted(found, key=lambda pair: pair[0], reverse=True)]


async def restore(
    server: Server, name: str, version: str, interrupt: bool = False
) -> tuple[str, str | None]:
    """Save the current conversation and resume from a copy of the selected snapshot."""
    with acting(server, name, "restore"):
        current = await read_current(server, name, interrupt)
        folder, meta = snapshot_folder(server, current.name, current.session, version)
        saved_driver = snapshot_driver(server, current.session, meta)
        if saved_driver != current.session["driver"]:
            raise Refused(
                f"snapshot {version} uses {saved_driver}, but {name} uses {current.session['driver']}"
            )
        reused = await asyncio.to_thread(
            driver_for(current.session).restore_reuses,
            folder,
            meta["session_id"],
            agy_home=server.config.agy_home,
        )
        if reused is not None:
            holder = conversation_holder(server, name, reused)
            if holder is not None:
                raise Refused(
                    f"conversation {reused} is already on the board as {holder}"
                )
        await stop_runner(server, current, "Restore")
        saved, saved_folder = None, None
        new_id = str(uuid.uuid4())
        try:
            if current.project_dir is not None:
                saved, saved_folder = await save(server, current, "restore")
            await asyncio.to_thread(
                driver_for(current.session).restore_snapshot,
                folder,
                meta["session_id"],
                Path(meta["project_dir"]),
                new_id,
                agy_home=server.config.agy_home,
            )
        except OSError as error:
            if saved_folder is not None:
                shutil.rmtree(saved_folder)
            await resume_previous(server, current, "Restore", str(error))
        await switch(
            server,
            current,
            new_id,
            True,
            None,
            "Restore",
            {"reason": "restore", "snapshot": saved, "restored_from": version},
        )
    outcome = "nothing to save" if saved is None else f"saved {saved}"
    return f"restored {name} to {version}; {outcome}", saved


def read_handoff(server: Server, name: str, version: str | None = None) -> dict:
    """Return {version, ts, text} of a snapshot's stored handoff, or of the newest snapshot with one; Unknown without it."""
    session = known_session(server, name)
    if version is None:
        found = [item for item in list_snapshots(server, name) if item["handoff"]]
        if not found:
            raise Unknown(f"no snapshot of {name} has a handoff")
        version = found[0]["version"]
    folder, meta = snapshot_folder(server, name, session, version)
    try:
        text = (folder / HANDOFF_FILE).read_text()
    except OSError:
        raise Unknown(f"snapshot {version} of {name} has no handoff") from None
    return {"version": meta.get("version", version), "ts": meta.get("ts"), "text": text}


def snapshot_lines(name: str, snapshots: list[dict]) -> str:
    """Return flotilla snapshots' output: one line per snapshot, as listed, or that there are none."""
    if not snapshots:
        return f"no snapshots of {name}"
    lines = []
    for item in snapshots:
        moment = datetime.fromisoformat(item["ts"]).astimezone(UTC)
        context = "-" if item["context_pct"] is None else f"{item['context_pct']:.0f}%"
        cost = "-" if item["cost_usd"] is None else f"{item['cost_usd']:.2f}"
        lines.append(
            f"{item['version']}  {moment:%Y-%m-%d %H:%M} UTC  {item['session_id']}  ctx {context}  ${cost}  {item['reason']}"
        )
    return "\n".join(lines)


def snapshot_root(server: Server, session: dict) -> Path:
    """Return the folder of a session's snapshots, state/snapshots/<flotilla id>."""
    return server.config.state / "snapshots" / UNSAFE.sub("_", session["id"])


def read_meta(folder: Path) -> dict | None:
    """Return the meta.json of a snapshot folder, or None if it is missing or unreadable."""
    try:
        meta = json.loads((folder / META).read_text())
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def snapshot_folder(
    server: Server, name: str, session: dict, version: str
) -> tuple[Path, dict]:
    """Return the folder and meta of a snapshot version of the named session; Unknown without one that has a readable meta.json."""
    root = snapshot_root(server, session)
    if VERSION.fullmatch(version):
        for folder, number in _versions(root):
            if f"v{number}" == version:
                if (meta := read_meta(folder)) is not None:
                    return folder, meta
                break
    raise Unknown(f"unknown snapshot {version} of {name}")


async def read_current(
    server: Server, name: str, interrupt: bool, *, require_snapshots: bool = True
) -> Current:
    """Check the live session before and after transcript I/O and capture restart settings."""
    runner = runner_session(server, name)
    if require_snapshots and not runner.supports("snapshots"):
        raise Refused(
            f"{name}: Safe compact is not available for driver {runner.driver}"
        )
    session = runner.raw

    def check_turn():
        """Require the same interruption consent on either side of transcript I/O."""
        busy = server.board_status(name, session) == "busy"
        if busy and not interrupt:
            raise ActiveTurn(f"{name} is busy; confirm to interrupt its turn")
        return busy

    async with server.lock:
        (await live(server, name)).require_running()
        check_turn()
        session_id = server.log.session_ids[name]
    await server.read_transcripts([name])
    if (
        server.log.session_ids.get(name) != session_id
        or known_session(server, name)["id"] != session["id"]
    ):
        raise Refused(f"{name} changed conversations")
    busy = check_turn()
    model, effort = model_effort(server, name, session)
    context = server.context(name)
    driver = driver_for(session)
    return Current(
        name=name,
        session=dict(session),
        session_id=session_id,
        project_dir=await asyncio.to_thread(
            driver.conversation_dir,
            server.config.claude_home,
            session_id,
            server.config.state,
        ),
        model=model,
        effort=effort,
        add_dirs=argv_add_dirs(server.argvs.get(name, [])),
        context_pct=context["pct"] if context else None,
        cost_usd=server.cached_usage(name)["total"]["cost_usd"],
        busy=busy,
        **_pick(session, "compact compact_reason"),
    )


async def runner_gone(
    config: "Config", session_id: str, known_pid: tuple[int, int] | None = None
) -> bool:
    """Return whether no live runner process remains for session_id."""
    return await _runner_pid(config, session_id, known_pid) is None


async def _runner_pid(config, session_id, known_pid):
    """Use all verified PID sources, including a runner draining after unlink."""
    return await asyncio.to_thread(
        live_runner_pid, config, session_id, known_pid=known_pid, allow_proc_scan=True
    )


async def runner_alive_or_draining(
    config: "Config",
    session_id: str,
    known_pid: tuple[int, int] | None = None,
    *,
    drain_seconds: float = 2.0,
) -> bool:
    """Return True if a runner is live; if .pid and .sock are already unlinked, wait briefly for teardown."""
    if await runner_gone(config, session_id, known_pid=known_pid):
        return False
    if (
        runner_pid_path(config, session_id).exists()
        or socket_path(config, session_id).exists()
    ):
        return True
    deadline = time.monotonic() + drain_seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(0.02)
        if await runner_gone(config, session_id, known_pid=known_pid):
            return False
    return True


async def stop_runner_process(server: Server, session_id: str) -> None:
    """Stop a runner via its socket, falling back to verified SIGTERM/SIGKILL via terminate_pid."""
    config, known = server.config, server.runner_pids
    sock = socket_path(config, session_id)
    reply = await call(sock, {"op": "stop"}, seconds=2.0)
    if reply is None or not await runner_gone(
        config, session_id, known.get(session_id)
    ):
        pid = await _runner_pid(config, session_id, known.get(session_id))
        if pid is not None:
            pid_path = runner_pid_path(config, session_id)
            records = (read_pid_file(pid_path), known.get(session_id))
            start = next((row[1] for row in records if row and row[0] == pid), None)
            await asyncio.to_thread(
                terminate_pid,
                pid,
                start=start,
                tokens=("flotilla", "runner"),
                timeout=min(EXIT_SECONDS, 5.0),
                kill_timeout=5.0,
            )
            unlink_pid_file(pid_path, expected_pid=pid)
    if await runner_gone(config, session_id, known.get(session_id)):
        sock.unlink(missing_ok=True)
        known.pop(session_id, None)


async def wait_runner_exit(
    server: Server, sid: str, timeout: float = EXIT_SECONDS
) -> bool:
    """Refresh the known PID on every check during teardown."""
    return await wait_for(
        lambda: runner_gone(server.config, sid, server.runner_pids.get(sid)), timeout
    )


async def reconcile_stop(
    server: Server, current: Current, label: str, journal: _SwitchLog
) -> NoReturn:
    """Reconcile a timed-out stop_for_compact call during switch-agent without stranding the source runner."""
    reply = await call(
        socket_path(server.config, current.session_id),
        {"op": "status", "cancel_switch": journal.id},
        min(max(EXIT_SECONDS, 2.0), 5.0),
    )
    reason = f"stopping {current.name} timed out after {EXIT_SECONDS:g}s"
    if reply is not None and reply.get("ok") and not reply.get("stopping"):
        journal.phase("done")
        raise Failed(
            f"{label} of {current.name} failed: {reason}; {current.name} is still running"
        )
    if await wait_runner_exit(server, current.session_id, max(EXIT_SECONDS, 15.0)):
        journal.capture(current.name, pending_inputs_from_reply(reply))
        await resume_previous(server, current, label, reason, journal)
    raise Failed(
        f"{label} of {current.name} failed: its runner did not exit within {EXIT_SECONDS:g}s"
    )


async def stop_runner(
    server: Server,
    current: Current,
    label: str,
    *,
    compact: bool = False,
    interrupt: bool = False,
    min_context: int | None = None,
    journal: _SwitchLog | None = None,
) -> list[dict]:
    """Stop the runner, interrupting only with confirmation, and wait for it to exit."""
    name, session = current.name, current.session
    pending_inputs: list[dict] = []
    if compact or journal:
        request = {
            "op": "stop_for_compact" if compact else "stop",
            "interrupt": interrupt,
            "min_context": min_context,
            "switch_agent": journal is not None and not journal.entry.get("action"),
            "preserve_inputs": journal is not None,
            "switch_id": journal.id if journal else None,
        }
        call_status, reply = await runner_outcome(
            server,
            session,
            request,
            EXIT_SECONDS,
            interrupts=current.busy and interrupt,
        )
        if call_status == "timeout" and journal:
            await reconcile_stop(server, current, label, journal)
        if call_status in ("timeout", "unreachable"):
            raise Refused("runner not reachable")
        assert reply is not None
        if not reply["ok"]:
            if reply.get("busy"):
                raise ActiveTurn(f"{name} is busy; confirm to interrupt its turn")
            if reply.get("context_changed"):
                raise ActiveTurn(f"{name} is no longer eligible for automatic Compact")
            if reply.get("error") == "unknown op stop_for_compact":
                raise Refused(f"reload {name} to enable Compact")
            raise Refused(reply["error"])
        pending_inputs = pending_inputs_from_reply(reply)
    else:
        if current.busy:
            await runner_request(server, session, "interrupt", check=False)
        await runner_request(server, session, "stop", timeout=EXIT_SECONDS, check=False)
    exited = await wait_runner_exit(server, current.session_id)
    if not exited and journal:
        exited = await wait_runner_exit(
            server, current.session_id, max(EXIT_SECONDS, 15.0)
        )
    if not exited:
        message = f"{label} of {name} failed: its runner did not exit within {EXIT_SECONDS:g}s"
        raise Failed(message if journal else f"{message}; {_stopped(name)}")
    server.runner_pids.pop(current.session_id, None)
    return pending_inputs


async def save(server: Server, current: Current, reason: str) -> tuple[str, Path]:
    """Save the next version and remove its directory on I/O failure."""
    root = snapshot_root(server, current.session)
    numbers = (int(number) for _, number in _versions(root))
    version = f"v{max(numbers, default=0) + 1}"
    moment = datetime.now(UTC).replace(microsecond=0)
    folder = root / f"{version}-{moment:%Y%m%d-%H%M%S}"
    project_dir = current.project_dir
    assert project_dir is not None
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700)
    try:
        files, version_str = await asyncio.to_thread(
            driver_for(current.session).save_snapshot,
            project_dir,
            current.session_id,
            folder,
            agy_home=server.config.agy_home,
        )
        restored = restore_event(server, current.session_id)
        meta = {
            "version": version,
            "ts": f"{moment:%Y-%m-%dT%H:%M:%SZ}",
            "name": current.name,
            "flotilla_id": current.session["id"],
            "driver": current.session["driver"],
            "session_id": current.session_id,
            "restored_from": restored["restored_from"] if restored else None,
            "project_dir": str(project_dir.absolute()),
            **_pick(vars(current), "model effort context_pct cost_usd"),
            "claude_version": version_str,
            "flotilla_commit": await git_revision(REPO),
            "reason": reason,
            "files": files,
        }
        with os.fdopen(_create_private(folder / META), "w") as file:
            json.dump(meta, file, indent=2)
    except OSError:
        shutil.rmtree(folder)
        raise
    return version, folder


def _conversation_event(
    server: Server, session_id: str, reason: str | None = None
) -> dict | None:
    """Find the latest matching conversation change, including rollbacks."""
    for event in reversed(server.log.events):
        if (
            event["type"] == "session_conversation"
            and (reason is None or event["reason"] == reason)
            and event["session_id"] == session_id
        ):
            return event
    return None


def restore_event(server: Server, session_id: str) -> dict | None:
    """Return the restore event that made the conversation, if any."""
    return _conversation_event(server, session_id, "restore")


def claude_version(transcript: Path) -> str | None:
    """Return the version field of the last transcript line that has one, or None."""
    for line in reversed(transcript.read_bytes().splitlines()):
        if b'"version"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and "version" in record:
            return record["version"]
    return None


async def switch(
    server: Server,
    current: Current,
    new_id: str,
    resume: bool,
    task: str | None,
    label: str,
    event: dict,
) -> None:
    """Log the new conversation only after its runner launches."""
    async with _replacement(server, current, new_id, label):
        await current.launch(server, new_id, resume, task)
        server.log.append(current.conversation_event(new_id) | event)


def _stopped(name):
    """Explain how to recover a stopped session."""
    return f"{name} is stopped, start it with flotilla resume {name}"


async def resume_previous(
    server: Server,
    current: Current,
    label: str,
    reason: str,
    journal: _SwitchLog | None = None,
) -> NoReturn:
    """Start the session again on its old conversation with resume, then raise Failed with the reason and whether it runs."""
    name = current.name
    if journal and server.log.pending_switches[journal.session]["phase"] != "resuming":
        journal.phase("resuming", reason=reason)
    try:
        await current.launch(server, current.session_id, True)
        running = await wait_for(lambda: running_again(server, name), START_SECONDS)
    except Failed:
        running = False
    if running and journal:
        await journal.finish(name)
    outcome = f"{name} resumed on its conversation" if running else _stopped(name)
    raise Failed(f"{label} of {name} failed: {reason}; {outcome}")


async def recover_switch(server: Server, stable_id: str) -> None:
    """Finish, roll back, or resume an interrupted switch-agent recorded in pending_switches."""
    entry = server.log.pending_switches.get(stable_id)
    if entry is None:
        return
    journal = _SwitchLog(server, stable_id, entry["id"])
    name = server.log.name_of(stable_id)
    sessions = server.log.board["sessions"]
    if name is None or name not in sessions:
        journal.phase("done")
        return
    session, source = sessions[name], entry["source"]
    source_id, new_id, phase = source["session_id"], entry.get("new_id"), entry["phase"]
    grace = max(EXIT_SECONDS, 15.0)

    async def alive(sid):
        return sid is not None and not await runner_gone(
            server.config, sid, server.runner_pids.get(sid)
        )

    pending = []
    if phase == "starting":
        if new_id and await alive(new_id):
            status, reply = await call_outcome(
                socket_path(server.config, new_id), {"op": "startup_status"}, 1.0
            )
            outcome = reply.get("input") if status == "ok" and reply else None
            if (
                reply
                and reply.get("ok")
                and (
                    not entry.get("opening", True)
                    or isinstance(outcome, dict)
                    and outcome.get("ok")
                )
            ):
                await journal.finish(name)
                return
        if new_id:
            await stop_runner_process(server, new_id)
            if not await wait_runner_exit(server, new_id, grace):
                return
        journal.rollback(
            new_id,
            "The target did not confirm its handoff before serve restarted.",
        )
        session = server.log.board["sessions"][name]
    elif phase in ("stopping", "resuming"):
        if await alive(source_id):
            status, reply = await call_outcome(
                socket_path(server.config, source_id),
                {"op": "status", "cancel_switch": journal.id},
                1.0,
            )
            known = status == "ok" and reply is not None
            if known and reply.get("ok") and not reply.get("stopping"):
                await journal.finish(name)
                return
            if phase == "stopping":
                pending = pending_inputs_from_reply(reply)
                if not await wait_runner_exit(server, source_id, grace):
                    return
            elif known and reply.get("stopping"):
                await wait_runner_exit(server, source_id, grace)
            elif await wait_for(lambda: running_again(server, name), 2.0):
                await journal.finish(name)
                return
            else:
                await stop_runner_process(server, source_id)
        if phase == "resuming" and new_id and await alive(new_id):
            await stop_runner_process(server, new_id)
            await wait_runner_exit(server, new_id, grace)
    for sid in (source_id, new_id):
        if sid and not await wait_runner_exit(server, sid):
            return
    if phase == "stopping":
        journal.capture(name, pending)
    if phase in ("stopping", "handoff"):
        journal.phase("resuming", reason=f"Serve restarted during the {phase} phase.")
    await start_runner(
        server,
        name,
        {**session, "driver": source["driver"], "agent": source["driver"]},
        source_id,
        True,
        source["model"],
        source["effort"],
        source.get("add_dirs") or [],
    )
    if await wait_for(lambda: running_again(server, name), START_SECONDS):
        await journal.finish(name)


async def _run_switch_recovery(server: Server, stable_id: str) -> None:
    """Run one background switch recovery task and clear its pending marker."""
    try:
        await recover_switch(server, stable_id)
    except Exception:
        logger.exception("switch recovery failed for %s", stable_id)
    finally:
        server.switch_recovery_pending.discard(stable_id)


async def recover_pending_switches(server: Server) -> None:
    """Reconcile any unfinished switch-agent operations before HTTP starts serving."""
    for stable_id in _recoverable_switches(server):
        await recover_switch(server, stable_id)


def _recoverable_switches(server):
    """Keep the original pending ids while checking busy sessions at each step."""
    for stable_id in list(server.log.pending_switches):
        name = server.log.name_of(stable_id)
        if name is None or name not in server.busy:
            yield stable_id


def schedule_switch_recovery(server: Server) -> None:
    """Schedule each recoverable switch at most once."""
    for stable_id in _recoverable_switches(server):
        if stable_id not in server.switch_recovery_pending:
            server.switch_recovery_pending.add(stable_id)
            schedule_task(server, _run_switch_recovery(server, stable_id))


def conversation_files(folder: Path, session_id: str) -> list[Path]:
    """Return the files of a conversation in folder, relative to it: <session_id>.jsonl, then every file under <session_id>/."""
    files = [Path(f"{session_id}.jsonl")]
    top = folder / session_id
    if top.is_dir():
        files += sorted(
            path.relative_to(folder) for path in top.rglob("*") if not path.is_dir()
        )
    return files


def copy_conversation(project_dir: Path, session_id: str, dest: Path) -> int:
    """Copy <session_id>.jsonl and <session_id>/ from project_dir into dest; return the number of files copied."""
    files = conversation_files(project_dir, session_id)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    for relative in files:
        for parent in reversed(relative.parents[:-1]):
            (dest / parent).mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(project_dir / relative, dest / relative)
    return len(files)


def fork_jsonl(data: bytes, source_id: str, new_id: str) -> bytes:
    """Rewrite session identity metadata without changing conversation content."""
    lines = []
    for line in data.splitlines(keepends=True):
        try:
            row = json.loads(line)
        except ValueError:
            if line.endswith(b"\n"):
                lines.append(line)
            continue
        if isinstance(row, dict):
            keys = ("sessionId", "session_id")
            updates = {key: new_id for key in keys if row.get(key) == source_id}
            if updates:
                line = json.dumps(row | updates).encode()
        lines.append(line if line.endswith(b"\n") else line + b"\n")
    return b"".join(lines)


def restored_jsonl(path: Path, session_id: str, new_id: str, *, fork: bool) -> bytes:
    """Preserve message bodies on forks and rewrite all references on restore."""
    data = path.read_bytes()
    if fork:
        return fork_jsonl(data, session_id, new_id)
    return data.replace(session_id.encode(), new_id.encode())


def copy_as(
    src: Path, session_id: str, project_dir: Path, new_id: str, *, fork: bool = False
) -> None:
    """Copy under a new ID without overwrites, removing only newly created paths on failure."""
    made: list[Path] = []
    try:
        for relative in conversation_files(src, session_id):
            target = project_dir / new_id / Path(*relative.parts[1:])
            if relative.parts[0] != session_id:
                target = project_dir / f"{new_id}.jsonl"
            for parent in reversed(target.relative_to(project_dir).parents[:-1]):
                if not (project_dir / parent).is_dir():
                    (project_dir / parent).mkdir(mode=0o700)
                    made.append(project_dir / parent)
            path = src / relative
            data = (
                restored_jsonl(path, session_id, new_id, fork=fork)
                if relative.suffix == ".jsonl"
                else path.read_bytes()
            )
            write_exclusive(target, data, made)
    except BaseException:
        for path in reversed(made):
            path.rmdir() if path.is_dir() else path.unlink()
        raise


def handoff_reason_text(text: str | None) -> str:
    """Whitespace collapsed, stripped, cut to 200 characters plus "…"; None gives ""."""
    text = " ".join((text or "").split())
    return text[:REASON_CHARS] + "…" if len(text) > REASON_CHARS else text


def error_reason(error: BaseException) -> str:
    """Return an exception as "<Type>[: <message>]", its message normalized."""
    return with_text(type(error).__name__, str(error))


def with_text(prefix: str, text: str | None) -> str:
    """Return "<prefix>[: <text>]", the text normalized."""
    text = handoff_reason_text(text)
    return f"{prefix}: {text}" if text else prefix
