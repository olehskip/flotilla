"""Common gates for automatic session work. Callers supply their own clocks and thresholds."""

import asyncio
import math
import time
from itertools import chain


def pending_action(server, stable_id: str) -> str | None:
    """Identify a journaled replacement, including switches recorded before clear support."""
    entry = server.log.pending_switches.get(stable_id)
    return entry.get("action", "switch-agent") if entry is not None else None


def setting(board, session, key):
    value = session.get(key)
    return board["settings"][key] if value is None else value


def enabled(board, session, key, *, optional=False):
    value = session.get(key)
    if isinstance(value, bool):
        return value
    return bool(
        board.get("settings", {}).get(key, False)
        if optional
        else board["settings"][key]
    )


def timestamp(ts, parse, *, ignore_overflow=False):
    try:
        return parse(ts)
    except (TypeError, ValueError):
        return -math.inf
    except OverflowError:
        if not ignore_overflow:
            raise
        return -math.inf


def idle_elapsed(link, now):
    if (
        link is not None
        and link.connected
        and not link.busy
        and link.phase == "idle"
        and link.idle_since is not None
    ):
        return now - link.idle_since
    return None


def transitioning(server, name, sid, *, include_wake=True):
    return (
        name in server.busy
        or name in server.reloading
        or sid in server.log.pending_switches
        or (include_wake and sid in server.wake_tasks)
    )


def wake_delayed(server, sid):
    failure = server.wake_failures.get(sid)
    return failure is not None and time.monotonic() < failure[0]


def redelivery(server, sid):
    return any(item["session"] == sid for item in server.pending_redeliveries.values())


def pending_peer(server, sid, holding, *, wake=False):
    from flotilla.coordination.say import passive_peer
    from flotilla.usage.cold_cache import is_holdable_peer

    return any(
        item["session"] == sid
        and (not wake or item["kind"] != "ack")
        and not passive_peer(item)
        and not (holding and is_holdable_peer(item))
        for item in server.log.board["peer_queue"].values()
    )


def _is_ask_user_alert(alert: dict) -> bool:
    data = alert["data"]
    return data.get("question_id") is not None or data.get("source") == "flotilla"


def board_policy_index(board: dict) -> dict:
    """Build per-session open question, alert, delegate, and active run indexes in one pass."""
    from flotilla.telemetry.runs import ACTIVE_STATES

    questions: dict[str, int] = {}
    for q in board["questions"].values():
        if q.get("answered_ts") is None and q.get("dismissed_ts") is None:
            sid = q.get("session")
            if sid is not None:
                questions[sid] = questions.get(sid, 0) + 1
    all_alerts: dict[str, int] = {}
    non_ask_alerts: dict[str, int] = {}
    for a in board["user_alerts"].values():
        if a.get("kind") == "question" and a.get("resolved_ts") is None:
            sid = a.get("session")
            if sid is not None:
                all_alerts[sid] = all_alerts.get(sid, 0) + 1
                if not _is_ask_user_alert(a):
                    non_ask_alerts[sid] = non_ask_alerts.get(sid, 0) + 1
    running_delegates: dict[str, set[str]] = {}
    for key, d in board["delegates"].items():
        if d.get("status") == "running":
            sid = d.get("session")
            if sid is not None:
                running_delegates.setdefault(sid, set()).add(key)
    active_runs: dict[str, int] = {}
    run_rows = []
    for r in board["runs"].values():
        if r.get("state") in ACTIVE_STATES:
            run_rows.append(r)
            sid = r.get("session")
            if sid is not None:
                active_runs[sid] = active_runs.get(sid, 0) + 1
    return {
        "question_counts": (questions, all_alerts, non_ask_alerts),
        "running_delegates": running_delegates,
        "active_runs": active_runs,
        "run_rows": run_rows,
    }


def _question_count(server, name, session, link, chat, now, *, include_ask_user=True):
    from flotilla.control import dead_question_indices

    board, sid = server.log.board, session["id"]
    board_cache = getattr(server, "_board_cache", None)
    if board_cache is not None:
        q_map, all_a_map, non_ask_a_map = board_cache["question_counts"]
        questions = q_map.get(sid, 0) if include_ask_user else 0
        alerts = (all_a_map if include_ask_user else non_ask_a_map).get(sid, 0)
    else:
        questions = (
            sum(
                q.get("session") == sid
                and q.get("answered_ts") is None
                and q.get("dismissed_ts") is None
                for q in board["questions"].values()
            )
            if include_ask_user
            else 0
        )
        alerts = sum(
            a.get("session") == sid
            and a.get("kind") == "question"
            and a.get("resolved_ts") is None
            and (include_ask_user or not _is_ask_user_alert(a))
            for a in board["user_alerts"].values()
        )
    calls = (
        []
        if chat is None
        else [t for t in chat.open_tools.values() if t.get("tool") == "AskUserQuestion"]
    )
    dead = (
        dead_question_indices(server, name, session, chat.items, now=now)
        if calls
        else ()
    )
    return max(
        questions,
        alerts,
        len(getattr(link, "questions", None) or {}),
        sum(t.get("index") not in dead for t in calls),
    )


def _work_blockers(
    server, name, session, link, caps, transcripts, now, recent, hibernate
):
    from flotilla.telemetry.runs import ACTIVE_STATES

    board, sid = server.log.board, session["id"]
    board_cache = getattr(server, "_board_cache", None)
    if (
        link is not None
        and not getattr(link, "reload_work_known", False)
        and not (
            caps.get("tasks_cover_reload_work") and getattr(link, "tasks_known", False)
        )
    ):
        yield "Runner work state unknown"
    delegates = set()
    if hibernate:
        if board_cache is not None:
            delegates = set(board_cache["running_delegates"].get(sid, ()))
        else:
            delegates = {
                key
                for key, d in board["delegates"].items()
                if d["session"] == sid and d["status"] == "running"
            }
        delegates.update(getattr(link, "running_delegates", ()))
    subs = set(server.board_running_subagents(name, session)) - delegates
    if caps.get("recent_subagents") and transcripts is not None:
        paths = [
            (key, sub.tail.path, sub.watch)
            for key, sub in transcripts.subagents.items()
            if key not in board["delegates"]
        ]
        subs.update(key for key, _, _ in recent(paths, now))
    tasks = server.board_background_tasks(name, session)
    for items, label in (
        (subs, "Running subagent"),
        (delegates, "Running delegate"),
        (tasks, "Background task"),
    ):
        if items:
            yield label if len(items) == 1 else f"{len(items)} {label.lower()}s"
    if hibernate:
        if board_cache is not None:
            runs = board_cache["active_runs"].get(sid, 0)
        else:
            runs = sum(
                r["session"] == sid and r["state"] in ACTIVE_STATES
                for r in board["runs"].values()
            )
        if runs:
            yield "Active tracked run" if runs == 1 else f"{runs} active tracked runs"
    work = getattr(link, "reload_work", 0)
    if (work != 0 if hibernate else work > 0) and not (tasks or subs or delegates):
        yield "Active background work"


def blockers(
    server, name, session, link, transcripts, monotonic, now, recent, *, hibernate=False
):
    """Keep the UI order stable. Hibernate also requires a safe stop and accounts for detached work."""
    from flotilla.safety.secret_requests import pending_count
    from flotilla.server import driver_capabilities

    sid = session["id"]
    caps = driver_capabilities(session.get("driver"))
    reasons = []
    if hibernate and session.get("hibernated"):
        reasons.append("Session hibernated")
    if name in server.busy:
        reasons.append("Session busy")
    if hibernate and name in server.reloading:
        reasons.append("Reloading")
    if name in server.compact_pending:
        reasons.append("Compaction pending")
    if name in server.continue_pending:
        reasons.append("Auto-continue pending")
    if action := pending_action(server, sid):
        reasons.append(
            "Agent switch in progress"
            if action == "switch-agent"
            else "Compaction pending"
        )
    if hibernate and sid in server.wake_tasks:
        reasons.append("Waking session")
    if session.get("status") == "waiting":
        reasons.append("Waiting for user input")
    if link is None or not link.connected:
        reasons.append("Runner disconnected")
        link = None
    else:
        if hibernate and getattr(link, "hibernate_safe", False) is not True:
            reasons.append("Runner does not support hibernate")
        active = link.busy or link.phase != "idle"
        if active:
            reasons.append("Active turn")
        elif link.idle_since is None:
            reasons.append("Runner idle time unknown")
        if hibernate and getattr(link, "input_queue", None):
            reasons.append("Queued runner input")
        if (
            hibernate
            and server.board_status(name, session) != "idle"
            and not active
            and not getattr(link, "questions", None)
        ):
            reasons.append("Session busy")
    chat = None
    if (
        (hibernate or caps.get("questions"))
        and transcripts is not None
        and transcripts.main is not None
    ):
        chat = transcripts.main.chat
    questions = _question_count(
        server, name, session, link, chat, now, include_ask_user=hibernate
    )
    if questions:
        reasons.append(
            "1 open question" if questions == 1 else f"{questions} open questions"
        )
    secrets = pending_count(server.log.board, sid)
    if secrets:
        reasons.append(
            "1 open secret request"
            if secrets == 1
            else f"{secrets} open secret requests"
        )
    reasons.extend(
        _work_blockers(
            server, name, session, link, caps, transcripts, now, recent, hibernate
        )
    )
    from flotilla.usage import cold_cache

    holding = cold_cache.should_hold(server, name, session, monotonic, now)
    delivery = _deliveries(server, sid, caps.get("peer_input"), holding, hibernate)
    if hibernate:
        if next(delivery, None):
            reasons.append("Pending delivery")
    else:
        reasons.extend(delivery)
    return reasons


def _deliveries(server, sid, peers, holding, hibernate):
    from flotilla.usage.cold_cache import is_holdable_alert_kind

    board = server.log.board
    if any(item.get("state") == "queued" for item in board["queues"].get(sid, ())):
        yield "Queued send"
    if peers and (pending_peer(server, sid, holding) or redelivery(server, sid)):
        yield "Pending peer message"
    fields = ("process_stops", "file_pings")
    if hibernate and not holding:
        fields += ("process_pings",)
    held_alerts = (
        item["alert"]
        for item in board["draft_wait"].get(sid, {}).get("items", ())
        if "alert" in item
    )
    if any(
        a.get("to") == sid
        and (hibernate or a.get("kind") != "role")
        and not (holding and is_holdable_alert_kind(a.get("kind")))
        for a in chain(server.pending_alerts, held_alerts)
    ) or any(
        item.get("session") == sid and item.get("notified_ts") is None
        for field in fields
        for item in board.get(field, {}).values()
    ):
        yield "Pending alert"
    if any(
        item.get("session") == sid and item.get("state") == "queued"
        for item in board["subagent_sends"].values()
    ):
        yield "Queued subagent send"


def status_builder(enabled, threshold, idle=None, **details):
    """Build matching idle status payloads for both lifecycle sweeps."""
    shown = max(0, int(idle)) if idle is not None else None

    def make(state, reasons, *, next_in_seconds=None, idle_seconds=shown):
        """Include action-specific fields even when disabled or blocked."""
        return {
            "state": state,
            "enabled": bool(enabled),
            **details,
            "reasons": reasons,
            "next_in_seconds": next_in_seconds,
            "idle_seconds": idle_seconds,
            "idle_threshold_seconds": int(threshold),
        }

    return make


def waiting(
    make, idle, threshold, now, retry_at, last, stagger, action, *, reloading=False
):
    """Stagger and concurrent reloads gate the sweep, never the individual eligibility recheck."""
    remaining = max(0.0, threshold - idle)
    retry = max(0.0, retry_at - now)
    cooldown = 0.0 if last is None else max(0.0, stagger - (now - last))
    shown = max(0, int(idle))
    reasons = []
    if retry:
        reasons.append(f"Retry backoff ({math.ceil(retry)}s)")
    if remaining:
        scale, unit = (1, "s") if threshold < 60 else (60, "m")
        reasons.append(f"Idle {shown // scale}{unit} / {int(threshold) // scale}{unit}")
    if cooldown:
        reasons.append(f"Stagger cooldown ({math.ceil(cooldown)}s)")
    if reloading:
        reasons.append("Another session reloading")
    delay = math.ceil(max(remaining, retry, cooldown))
    result = make(
        "waiting_idle",
        reasons or [f"Ready to {action}"],
        next_in_seconds=delay,
        idle_seconds=shown,
    )
    return result, not (remaining or retry)


def recheck(server, name, stable_id, eligible):
    """Revalidate the selected session under the server lock before acting."""
    session = server.log.board["sessions"].get(name)
    if (
        session is not None
        and session["id"] == stable_id
        and eligible(server, name, session, time.monotonic(), time.time())
    ):
        return session


def schedule(server, slot, last, stagger, eligible, launch):
    """Launch the longest-idle eligible session when this sweep is free."""
    task = getattr(server, slot)
    if task is not None and not task.done():
        return
    now, epoch = time.monotonic(), time.time()
    if last is not None and now - last < stagger:
        return
    candidates = []
    for name, session in server.log.board["sessions"].items():
        if eligible(server, name, session, now, epoch):
            link = server.link(name)
            if link is not None and link.idle_since is not None:
                candidates.append((link.idle_since, name, session))
    if not candidates:
        return
    _, name, session = min(candidates)
    task = asyncio.create_task(launch(server, name, session["id"]))
    setattr(server, slot, task)
    server.tasks.add(task)

    def done(finished):
        server.tasks.discard(finished)
        if getattr(server, slot) is finished:
            setattr(server, slot, None)

    task.add_done_callback(done)
