"""Hibernate idle SDK sessions and resume them when work arrives."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from contextlib import ExitStack
from typing import TYPE_CHECKING

from flotilla.coordination.alert_types import WAKING_ALERT_KINDS
from flotilla.infra.timing import seconds
from flotilla.lifecycle import lifecycle_policy as _policy

if TYPE_CHECKING:
    from flotilla.server import Server

logger = logging.getLogger(__name__)

MIN_IDLE_MINUTES = 1
MAX_IDLE_MINUTES = 10080
DEFAULT_IDLE_MINUTES = 240
MINUTE_SECONDS = seconds("FLOTILLA_MINUTE_SECONDS", 60)
STAGGER_SECONDS = seconds("FLOTILLA_AUTO_HIBERNATE_STAGGER_SECONDS", 30)
BACKOFF_SECONDS = seconds("FLOTILLA_AUTO_HIBERNATE_BACKOFF_SECONDS", 300)
WAKE_FAILURE_BACKOFF_SECONDS = seconds("FLOTILLA_AUTO_WAKE_FAILURE_SECONDS", 60)
WAKE_ERROR_PREFIX = "Auto-wake failed: "
SESSION_WAKING = "waking session"


def effective(board: dict, session: dict) -> tuple[bool, int]:
    return _policy.setting(board, session, "auto_hibernate"), _policy.setting(
        board, session, "auto_hibernate_minutes"
    )


def is_sleeping(session: dict | None) -> bool:
    return bool(
        session is not None
        and session.get("kind") == "sdk"
        and not session["running"]
        and session.get("hibernated")
    )


def _event_epoch(ts: str | None) -> float:
    from flotilla.coordination.messages import epoch

    return _policy.timestamp(ts, epoch, ignore_overflow=True)


def _queued_sends(board: dict, stable_id: str) -> list[dict]:
    return [
        item for item in board["queues"].get(stable_id, ()) if item["state"] == "queued"
    ]


def _unnotified(board: dict, field: str, stable_id: str) -> bool:
    return any(
        item["session"] == stable_id and item["notified_ts"] is None
        for item in board[field].values()
    )


def _waking_reason(server: Server, name: str, session: dict) -> str | None:
    from flotilla.coordination.say import supports_peer_input
    from flotilla.lifecycle.auto_continue import session_plan
    from flotilla.telemetry.provider_incidents import holding
    from flotilla.usage import cold_cache

    if holding(server, session):
        return None
    stable_id = session["id"]
    board = server.log.board
    suppress = cold_cache.suppresses_sleep_wake(server, name, session)
    if _queued_sends(board, stable_id):
        return "user_send"
    if supports_peer_input(session):
        if _policy.pending_peer(server, stable_id, suppress, wake=True):
            return "peer_message"
        if _policy.redelivery(server, stable_id):
            return "deliver_message"
    for alert in server.pending_alerts:
        if alert["to"] == stable_id and alert["kind"] in WAKING_ALERT_KINDS:
            return alert["kind"]
    if _unnotified(board, "process_pings", stable_id) and not suppress:
        return "process_ping"
    if _unnotified(board, "file_pings", stable_id):
        return "file_ping"
    plan = session_plan(server, name, session, time.time())
    if plan is not None and plan["state"] == "due":
        return "usage_reset"
    return None


def _latest_activity_epoch(board: dict, session: dict, chat: object | None) -> float:
    """Bound runner idle time by chat activity and sends, including queued input."""
    sends = (
        _event_epoch(i.get("sent_ts") or i.get("ts"))
        for i in board["queues"].get(session["id"], ())
        if i["state"] != "cancelled"
    )
    return max(
        _event_epoch(session.get("auto_hibernate_since")),
        _event_epoch(session.get("started")),
        _event_epoch(chat.last_ts if chat is not None else None),
        max(sends, default=-math.inf),
    )


def _evaluate(
    server: Server, name: str, session: dict, now_monotonic: float, now_epoch: float
) -> tuple[dict, bool]:
    from flotilla.lifecycle.auto_continue import session_plan
    from flotilla.lifecycle.doing import recent_subagents
    from flotilla.sdk import is_sdk

    board = server.log.board
    stable_id = session["id"]
    enabled, minutes = effective(board, session)
    threshold = minutes * MINUTE_SECONDS
    make = _policy.status_builder(enabled, threshold)

    if is_sleeping(session):
        return make("sleeping", ["Sleeping (wakes on new work)"]), False
    if not is_sdk(session):
        return make("disabled", ["Not a runner session"]), False
    if not session.get("running"):
        return make("stopped", ["Session stopped"]), False

    link = server.link(name)
    transcripts = server.transcripts.get(server.log.session_ids.get(name))
    chat = (
        transcripts.main.chat
        if transcripts is not None and transcripts.main is not None
        else None
    )
    latest_activity = _latest_activity_epoch(board, session, chat)
    effective_idle = _policy.idle_elapsed(link, now_monotonic)
    if effective_idle is not None:
        effective_idle = min(effective_idle, now_epoch - latest_activity)
    idle_seconds = max(0, int(effective_idle)) if effective_idle is not None else None
    if not enabled:
        return make(
            "disabled", ["Auto-hibernate off"], idle_seconds=idle_seconds
        ), False

    blockers = _policy.blockers(
        server,
        name,
        session,
        link,
        transcripts,
        now_monotonic,
        now_epoch,
        recent_subagents,
        hibernate=True,
    )
    plan = session_plan(server, name, session, now_epoch)
    if plan is not None and plan["state"] in ("due", "waiting_report"):
        blockers.append("Auto-continue waiting")

    if blockers:
        return make("blocked", blockers, idle_seconds=idle_seconds), False

    assert effective_idle is not None
    return _policy.waiting(
        make,
        effective_idle,
        threshold,
        now_monotonic,
        server.auto_hibernate_backoff.get(stable_id, 0.0),
        server.last_auto_hibernate,
        STAGGER_SECONDS,
        "hibernate",
    )


def status(
    server: Server, name: str, session: dict, now_monotonic: float, now_epoch: float
) -> dict:
    return _evaluate(server, name, session, now_monotonic, now_epoch)[0]


def eligible(
    server: Server, name: str, session: dict, now_monotonic: float, now_epoch: float
) -> bool:
    return _evaluate(server, name, session, now_monotonic, now_epoch)[1]


def schedule_auto_hibernate(server: Server) -> None:
    _policy.schedule(
        server,
        "auto_hibernate_task",
        server.last_auto_hibernate,
        STAGGER_SECONDS,
        eligible,
        run_auto_hibernate,
    )


async def run_auto_hibernate(server: Server, name: str, stable_id: str) -> None:
    from flotilla import control

    with ExitStack() as hold:
        async with server.lock:
            session = _policy.recheck(server, name, stable_id, eligible)
            if session is None:
                return
            hold.enter_context(control.acting(server, name, "hibernate"))
            session_id = server.log.session_ids[name]
            link = server.link(name)
            add_dirs = link.add_dirs or control.argv_add_dirs(
                server.argvs.get(name, [])
            )
        try:
            await control.stop_for_reload(
                server, name, session, interrupt=False, check_work=True
            )
            await control.confirm_runner_exit(server, session_id)
            async with server.lock:
                control.release_runner(server, session_id)
                await server.poll()
                if session["running"]:
                    raise control.Failed(
                        "session is still running after its runner exited"
                    )
                _record_hibernation(server, stable_id, add_dirs, "idle")
                from flotilla.coordination import approvals, questions

                questions.check_routed_questions(server)
                approvals.check_routed_approvals(server)
                server.last_auto_hibernate = time.monotonic()
                server.auto_hibernate_backoff.pop(stable_id, None)
                hold.close()
                if reason := _waking_reason(server, name, session):
                    ensure_awake(server, name, reason=reason)
        except (control.Refused, control.Failed, OSError) as error:
            now = time.monotonic()
            server.last_auto_hibernate = now
            server.auto_hibernate_backoff[stable_id] = now + BACKOFF_SECONDS
            if not isinstance(error, control.Refused):
                logger.warning("Automatic hibernate of %s failed: %s", name, error)


def ensure_awake(
    server: Server, name: str, *, reason: str, force: bool = False
) -> asyncio.Task | None:
    """Coalesce wake requests by stable ID. A resume can promote a pending automatic wake."""
    from flotilla.lifecycle import worktrees
    from flotilla.telemetry.provider_incidents import holding

    session = server.log.board["sessions"].get(name)
    if session is None or (reason != "resume" and holding(server, session)):
        return None
    stable_id = session["id"]
    if (task := server.wake_tasks.get(stable_id)) is not None and not task.done():
        if reason == "resume":
            server.explicit_wakes.add(task)
        return task
    if (
        name in server.busy
        or stable_id in server.log.pending_switches
        or not is_sleeping(session)
    ):
        return None
    if not force and _policy.wake_delayed(server, stable_id):
        return None
    if worktrees.removal_pending(server, session.get("dir")):
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(run_wake(server, stable_id, reason))
    server.wake_tasks[stable_id] = task
    server.tasks.add(task)

    def done(finished: asyncio.Task) -> None:
        server.tasks.discard(finished)
        server.explicit_wakes.discard(finished)
        if server.wake_tasks.get(stable_id) is finished:
            del server.wake_tasks[stable_id]

    task.add_done_callback(done)
    return task


def _clear_wake_error(server: Server, name: str, session: dict) -> None:
    stable_id = session["id"]
    server.wake_failures.pop(stable_id, None)
    if (session.get("error") or {}).get("text", "").startswith(WAKE_ERROR_PREFIX):
        server.log.append({"type": "session_error", "name": name, "text": None})
    for alert in server.log.board["user_alerts"].values():
        if (
            alert["session"] == stable_id
            and alert["kind"] == "session_error"
            and alert["resolved_ts"] is None
            and alert["text"].startswith(WAKE_ERROR_PREFIX)
        ):
            server.log.append({"type": "user_alert_resolved", "id": alert["id"]})


def restore_failed_wake(
    server: Server, stable_id: str, add_dirs: list[str] | None
) -> None:
    _record_hibernation(server, stable_id, add_dirs, "wake_failed")


def _record_hibernation(server, stable_id, add_dirs, reason):
    """Persist the directories needed to resume a sleeping runner."""
    server.log.append(
        {
            "type": "session_hibernated",
            "session": stable_id,
            "hibernated": True,
            "reason": reason,
            "add_dirs": add_dirs,
        }
    )


async def run_wake(server: Server, stable_id: str, reason: str) -> bool:
    from flotilla import control
    from flotilla.coordination.alerts import raise_alert, resolve_session_error_alerts
    from flotilla.lifecycle.auto_continue import BLOCKING_CONTINUE_STATES, session_plan
    from flotilla.lifecycle.snapshots import runner_gone
    from flotilla.telemetry.provider_incidents import holding

    with ExitStack() as hold:
        async with server.lock:
            name = server.log.name_of(stable_id)
            if (
                name is None
                or name in server.busy
                or stable_id in server.log.pending_switches
            ):
                return False
            session = server.log.board["sessions"][name]
            if not is_sleeping(session):
                return False
            hold.enter_context(control.acting(server, name, "wake"))
            session_id = server.log.session_ids.get(name)
            add_dirs = session["hibernated_add_dirs"]
            settings = control.model_effort(server, name, session)
        launch_attempted = False
        try:
            if session_id is None:
                raise control.Failed(f"{name} has no known conversation ID")
            if not await runner_gone(
                server.config, session_id, server.runner_pids.get(session_id)
            ):
                raise control.Failed(f"{name} still has a running runner")
            if (
                reason != "resume"
                and holding(server, session)
                and asyncio.current_task() not in server.explicit_wakes
            ):
                return False
            launch_attempted = True
            await control.restart_runner(
                server, name, session, session_id, settings, add_dirs
            )
        except (control.Failed, OSError) as error:
            logger.warning("Auto-wake of %s for %s failed: %s", name, reason, error)
            if launch_attempted:
                try:
                    await control.clean_failed_reload(server, session_id)
                except (control.Failed, OSError) as cleanup_error:
                    logger.warning(
                        "Cleaning up failed wake of %s: %s", name, cleanup_error
                    )
            try:
                runner_remains = session_id is not None and not await runner_gone(
                    server.config, session_id, server.runner_pids.get(session_id)
                )
            except OSError as cleanup_error:
                logger.warning(
                    "Checking failed wake runner of %s: %s", name, cleanup_error
                )
                runner_remains = True
            async with server.lock:
                if session["running"] or runner_remains:
                    server.wake_restore[stable_id] = add_dirs
                    server.stop_holds[name] = hold.pop_all()
                elif not session["hibernated"]:
                    restore_failed_wake(server, stable_id, add_dirs)
                server.wake_failures[stable_id] = (
                    time.monotonic() + WAKE_FAILURE_BACKOFF_SECONDS,
                    str(error),
                )
                for item in _queued_sends(server.log.board, stable_id):
                    server.queue_reasons[item["id"]] = f"wake failed: {error}"
                resolve_session_error_alerts(server, stable_id)
                text = f"{WAKE_ERROR_PREFIX}{error}"
                plan = session_plan(server, name, session, time.time())
                if plan is None or plan["state"] not in BLOCKING_CONTINUE_STATES:
                    server.log.append(
                        {
                            "type": "session_error",
                            "name": name,
                            "text": text,
                            "ended": True,
                        }
                    )
                raise_alert(server, "session_error", stable_id, text, {})
            return False
        async with server.lock:
            _clear_wake_error(server, name, session)
            hold.close()
            if server.wake_tasks.get(stable_id) is asyncio.current_task():
                del server.wake_tasks[stable_id]
            await server.poll()
        return True
