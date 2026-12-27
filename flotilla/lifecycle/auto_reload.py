"""Automatic reload: reload idle stale SDK sessions one at a time without interrupting active work."""

from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING

from flotilla.coordination.messages import epoch
from flotilla.infra import rtk
from flotilla.infra.timing import seconds
from flotilla.lifecycle import codebase_memory
from flotilla.lifecycle import lifecycle_policy as _policy
from flotilla.lifecycle.auto_continue import BLOCKING_CONTINUE_STATES, continue_plan
from flotilla.lifecycle.auto_hibernate import is_sleeping
from flotilla.lifecycle.doing import recent_subagents
from flotilla.log import flotilla_code
from flotilla.sdk import is_sdk

if TYPE_CHECKING:
    from flotilla.server import Server

logger = logging.getLogger(__name__)

IDLE_SECONDS = seconds("FLOTILLA_AUTO_RELOAD_IDLE_SECONDS", 360)
STAGGER_SECONDS = seconds("FLOTILLA_AUTO_RELOAD_STAGGER_SECONDS", 30)
REFUSAL_BACKOFF_SECONDS = seconds("FLOTILLA_AUTO_RELOAD_REFUSAL_SECONDS", 300)
_REASON_LABELS = {
    "code": "code",
    "role": "role",
    "codebase_memory": "codebase memory",
    "rtk": "RTK",
}


def effective(board: dict, session: dict) -> bool:
    return _policy.enabled(board, session, "auto_reload")


def notice_text(commit: str | None, reasons: list[str] | None = None) -> str:
    base = "Reloaded automatically"
    if isinstance(commit, str) and commit and (not reasons or "code" in reasons):
        other = [_REASON_LABELS.get(r, r) for r in reasons or () if r != "code"]
        suffix = f" ({', '.join(other)})" if other else ""
        return f"{base} onto {commit[:7]}{suffix}"
    if not reasons or reasons == ["code"]:
        return base
    labels = ", ".join(_REASON_LABELS.get(reason, reason) for reason in reasons)
    return f"{base} ({labels} changed)"


def desired_config_key(board: dict, session: dict) -> tuple[str | None, bool, bool]:
    return (
        session.get("role"),
        codebase_memory.effective_enabled(board, session),
        rtk.effective_rtk(board, session),
    )


def live_config_key(
    board: dict, session: dict
) -> tuple[str | None, bool | None, bool | None]:
    live = board.get("runner_configs", {}).get(session["id"])
    if not isinstance(live, dict):
        return (None, None, None)

    def reported(key, expected):
        """Ignore fields not reported with their expected type."""
        value = live.get(key)
        return value if isinstance(value, expected) else None

    return (
        reported("role", str),
        reported("codebase_memory", bool),
        reported("rtk_filter", bool),
    )


def config_failure_key(board: dict, session: dict, session_id: str | None) -> tuple:
    return (
        desired_config_key(board, session),
        live_config_key(board, session),
        session_id,
    )


def _code_is_stale(code: dict) -> bool:
    if code["state"] != "stale":
        return False
    serve_code = code["serve_code_commit"]
    return not (
        serve_code is not None
        and (code["runner_code_commit"] or code["runner_commit"]) == serve_code
    )


def _changes(board: dict, session: dict) -> dict[str, str]:
    """Only compare runner settings that the connected runner has reported."""
    if not is_sdk(session) or not session.get("running"):
        return {}
    changes = {}
    code = flotilla_code(board, session)
    if _code_is_stale(code):
        runner = code["runner_code_commit"] or code["runner_commit"]
        serve = code["serve_code_commit"] or code["serve_commit"]
        source = runner[:7] if runner else "unknown"
        changes["code"] = (
            f"Flotilla code stale ({source} -> {serve[:7]})"
            if serve
            else "Flotilla code stale"
        )
    role, memory, filtering = live_config_key(board, session)
    if role is not None and role != session.get("role"):
        changes["role"] = f"Role changed -> {session.get('role')}"
    for key, label, live, effective_value in (
        (
            "codebase_memory",
            "Codebase memory",
            memory,
            codebase_memory.effective_enabled,
        ),
        ("rtk", "RTK filter", filtering, rtk.effective_rtk),
    ):
        if live is not None and live != (target := effective_value(board, session)):
            changes[key] = f"{label} -> {'on' if target else 'off'}"
    return changes


def pending_changes(board: dict, session: dict) -> list[str]:
    """Return stale settings in notice order."""
    return list(_changes(board, session))


def _evaluate(
    server: Server, name: str, session: dict, now_monotonic: float, now_epoch: float
) -> tuple[dict, bool]:
    board = server.log.board
    enabled = effective(board, session)
    changes = _changes(board, session)
    pending = list(changes)
    link = server.link(name)
    elapsed = _policy.idle_elapsed(link, now_monotonic)
    make = _policy.status_builder(
        enabled,
        IDLE_SECONDS,
        elapsed,
        pending_changes=pending,
        change_details=list(changes.values()),
    )

    if name in server.reloading:
        return make("reloading", ["Reloading now"]), False
    if not is_sdk(session):
        return (make("disabled", ["Not a runner session"], idle_seconds=None), False)
    if not session.get("running"):
        reason = "Session sleeping" if is_sleeping(session) else "Session stopped"
        return (make("current", [reason], idle_seconds=None), False)
    if not pending:
        return make("current", []), False
    if not enabled:
        return make("disabled", ["Auto-reload off"]), False

    sid = session["id"]
    session_id = server.log.session_ids.get(name)
    transcripts = server.transcripts.get(session_id) if session_id else None
    blockers = _policy.blockers(
        server,
        name,
        session,
        link,
        transcripts,
        now_monotonic,
        now_epoch,
        recent_subagents,
    )
    plan = continue_plan(
        board, {**session, **server.settings(name, session)}, now_epoch
    )
    if plan is not None and plan["state"] in BLOCKING_CONTINUE_STATES:
        blockers.append("Auto-continue waiting")

    code = flotilla_code(board, session)
    serve_key = _serve_key(code)
    has_code = "code" in pending
    has_config = any(reason != "code" for reason in pending)
    code_already_done = has_code and server.auto_reload_done.get(sid) == serve_key
    code_failed = has_code and server.auto_reload_failures.get(sid) == failure_key(
        board, session, session_id
    )
    cfg_fail_key = config_failure_key(board, session, session_id)
    cfg_target = cfg_fail_key[:2]
    config_already_done = (
        has_config and server.auto_reload_config_done.get(sid) == cfg_target
    )
    config_failed = (
        has_config and server.auto_reload_config_failures.get(sid) == cfg_fail_key
    )
    code_actionable = has_code and not code_already_done and not code_failed
    config_actionable = has_config and not config_already_done and not config_failed
    if not code_actionable and not config_actionable:
        if code_failed or config_failed:
            blockers.append("Last auto-reload failed (waiting for change)")
        if code_already_done or config_already_done:
            blockers.append("Already auto-reloaded for current target")

    if blockers:
        return make("blocked", blockers), False

    assert elapsed is not None
    task = server.auto_reload_task
    return _policy.waiting(
        make,
        elapsed,
        IDLE_SECONDS,
        now_monotonic,
        server.auto_reload_refusals.get(sid, 0.0),
        server.last_auto_reload,
        STAGGER_SECONDS,
        "reload",
        reloading=(task is not None and not task.done()) or bool(server.reloading),
    )


def status(
    server: Server, name: str, session: dict, now_monotonic: float, now_epoch: float
) -> dict:
    return _evaluate(server, name, session, now_monotonic, now_epoch)[0]


def _serve_key(code: dict) -> str | None:
    if code["serve_code_commit"] is not None:
        return code["serve_code_commit"]
    return code["serve_commit"]


def failure_key(
    board: dict, session: dict, session_id: str | None
) -> tuple[str | None, str | None, str | None]:
    code = flotilla_code(board, session)
    serve_code = code["serve_code_commit"]
    runner_code = code["runner_code_commit"]
    if serve_code is not None and runner_code is not None:
        return (serve_code, runner_code, session_id)
    return (code["serve_commit"], code["runner_commit"], session_id)


def _item_epoch(ts: object) -> float:
    return _policy.timestamp(ts, epoch) if isinstance(ts, str) and ts else -math.inf


def merge_reload_notices(
    board: dict, session: dict, session_id: str | None, items: list[dict]
) -> tuple[list[dict], dict[int, int]]:
    """Interleave notices and map each original message’s new position to its raw index."""
    entries = [
        entry
        for entry in board.get("auto_reloads", {}).get(session["id"], ())
        if entry.get("session_id") == session_id
    ]
    if not entries:
        return list(items), {index: index for index in range(len(items))}
    notices = sorted(
        (
            {
                "kind": "notice",
                "ts": entry["ts"],
                "text": notice_text(entry.get("commit"), entry.get("reasons")),
            }
            for entry in entries
        ),
        key=lambda item: _item_epoch(item.get("ts")),
    )
    merged: list[dict] = []
    index_map: dict[int, int] = {}
    notice_idx = 0
    for raw_idx, item in enumerate(items):
        item_ts = _item_epoch(item.get("ts"))
        while (
            notice_idx < len(notices)
            and _item_epoch(notices[notice_idx].get("ts")) < item_ts
        ):
            merged.append(notices[notice_idx])
            notice_idx += 1
        index_map[len(merged)] = raw_idx
        merged.append(item)
    merged.extend(notices[notice_idx:])
    return merged, index_map


def eligible(
    server: Server, name: str, session: dict, now_monotonic: float, now_epoch: float
) -> bool:
    return _evaluate(server, name, session, now_monotonic, now_epoch)[1]


def schedule_auto_reload(server: Server) -> None:
    if server.reloading:
        return

    _policy.schedule(
        server,
        "auto_reload_task",
        server.last_auto_reload,
        STAGGER_SECONDS,
        eligible,
        run_auto_reload,
    )


async def run_auto_reload(
    server: Server,
    name: str,
    stable_id: str,
    fail_key: tuple[str | None, str | None, str | None] | None = None,
) -> None:
    from flotilla import control

    async with server.lock:
        session = _policy.recheck(server, name, stable_id, eligible)
        if session is None:
            return
        board = server.log.board
        session_id = server.log.session_ids.get(name)
        pending = pending_changes(board, session)
        has_code = "code" in pending
        has_config = any(reason != "code" for reason in pending)
        fail_key = failure_key(board, session, session_id)
        cfg_fail_key = config_failure_key(board, session, session_id)
        cfg_target = cfg_fail_key[:2]
        serve_key = _serve_key(flotilla_code(board, session))
        from_commit = board["runner_revisions"].get(stable_id)
    try:
        await control.reload(server, name, interrupt=False, check_work=True)
    except control.Refused:
        now_mono = time.monotonic()
        server.auto_reload_refusals[stable_id] = now_mono + REFUSAL_BACKOFF_SECONDS
        server.last_auto_reload = now_mono
        return
    except control.Failed as error:
        logger.warning("Automatic reload of %s failed: %s", name, error)
        if has_code:
            server.auto_reload_failures[stable_id] = fail_key
        if has_config:
            server.auto_reload_config_failures[stable_id] = cfg_fail_key
        server.last_auto_reload = time.monotonic()
        return
    async with server.lock:
        board = server.log.board
        current_name = server.log.name_of(stable_id) or name
        current_sid = server.log.session_ids.get(current_name) or session_id
        commit = board["runner_revisions"].get(stable_id) or board["serve_revision"]
        event: dict = {
            "type": "session_auto_reload",
            "session": stable_id,
            "name": current_name,
            "session_id": current_sid,
            "from_commit": from_commit,
            "commit": commit,
        }
        if has_config:
            event["reasons"] = list(pending)
        server.log.append(event)
        if has_code:
            server.auto_reload_done[stable_id] = serve_key
            server.auto_reload_failures.pop(stable_id, None)
        if has_config:
            current_session = board["sessions"].get(current_name)
            current_live = (
                live_config_key(board, current_session)
                if current_session is not None
                else (None, None, None)
            )
            if current_live == cfg_target[1] or current_live == (None, None, None):
                server.auto_reload_config_done[stable_id] = cfg_target
            else:
                server.auto_reload_config_done.pop(stable_id, None)
            server.auto_reload_config_failures.pop(stable_id, None)
        server.pending_alerts = [
            alert
            for alert in server.pending_alerts
            if not (alert.get("to") == stable_id and alert.get("kind") == "role")
        ]
        server.auto_reload_refusals.pop(stable_id, None)
        server.last_auto_reload = time.monotonic()
