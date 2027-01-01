"""The append-only event log in SQLite and the board folded from it."""

import json
import logging
import os
import sqlite3
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from pathlib import Path

from flotilla.coordination.alert_types import is_driver_prompt
from flotilla.lifecycle.settings_schema import (
    BOARD_EVENT,
    BOARD_SETTINGS,
    BY_KEY,
    CHILD,
    NATIVE_GROUP,
    NATIVE_POLICY,
    SESSION_DEFAULTS,
    SESSION_EVENTS,
    child_values,
)
from flotilla.telemetry import watchers

logger = logging.getLogger(__name__)

UNKNOWN_HARNESS = {"state": "unknown", "behind": None, "since": None, "loaded": None}
DRIVER_HISTORY_EVENTS = frozenset(
    {
        "session_new",
        "session_convert",
        "session_driver",
        "session_forget",
        "session_rename",
    }
)
STATE_FIELDS = ("running", "status", "session_id")
HARNESS_FIELDS = ("state", "behind", "since", "loaded")
WORKSPACE_EVENTS = ("workspace", "workspace_update", "workspace_delete")
WORKSPACE_FACT_EVENTS = (
    "workspace_fact",
    "workspace_fact_update",
    "workspace_fact_delete",
)
NOTE_EVENTS = ("note", "note_update", "note_delete")
SEND_EVENTS = ("user_send", "user_send_state")
USER_ALERT_EVENTS = (
    "user_alert",
    "user_alert_seen",
    "user_alert_resolved",
    "resource_alert_resolved",
    "resource_alert_stop",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, type TEXT NOT NULL, event TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_type ON events(type);
"""
INSERT_EVENT = "INSERT INTO events(ts, type, event) VALUES (?, ?, ?)"
SELECT_EVENTS = "SELECT event FROM events ORDER BY seq"
# What a message from a card's owner does to the card's state.
OWNER_CARD_STATES = {
    "ack": "doing",
    "status": "doing",
    "blocked": "blocked",
    "done": "done",
}

# The settings of the board page and their values before any setting event.
DEFAULT_SETTINGS = {spec.key: spec.default for spec in BOARD_SETTINGS}

STARRED_SECTIONS = (
    "model",
    "last_reply",
    "activity",
    "runs",
    "tasks",
    "pending",
    "peer_traffic",
    "health",
    "live_feed",
    "summary",
)

# Historical message events encode the transcript source in via, independently of the session driver.
TRANSCRIPT_VIA = "claude"


def provider_limit(driver: str | None, name: str) -> str:
    """Namespace a rate-limit window once, leaving unknown providers unchanged."""
    from flotilla.drivers import DRIVERS, RATE_LIMIT_PREFIXES

    if name.startswith(tuple(RATE_LIMIT_PREFIXES)) or driver not in DRIVERS:
        return name
    return DRIVERS[driver].RATE_LIMIT_PREFIX + name


def driver_capabilities(driver: str | None) -> dict[str, bool]:
    """Return the driver's declared capabilities before runtime restrictions."""
    if driver is None:
        return {}
    from flotilla.drivers import DRIVERS

    return DRIVERS[driver].capabilities()


@dataclass(frozen=True, slots=True)
class SessionView:
    """Read the fields of a folded session without copying or changing it."""

    raw: dict

    @property
    def id(self) -> str:
        """Return the stable board id, independent of the current conversation."""
        return self.raw["id"]

    @property
    def driver(self) -> str | None:
        """Return the current driver, if any."""
        return self.raw["driver"]

    @property
    def running(self) -> bool:
        """Return the last observed running state."""
        return self.raw["running"]

    @property
    def status(self) -> str:
        """Return the last logged status before live runner updates."""
        return self.raw["status"]

    @property
    def is_sdk(self) -> bool:
        """Identify runner sessions, including stopped ones."""
        return self.raw["kind"] == "sdk"

    @property
    def running_sdk(self) -> bool:
        """Return whether this row represents a running SDK session."""
        return self.running and self.is_sdk

    def supports(self, capability: str) -> bool:
        """Check static support, treating absent capabilities as unavailable."""
        return driver_capabilities(self.driver).get(capability, False)


@dataclass(frozen=True, slots=True)
class BoardView:
    """Resolve mutable session names in a live or snapshotted board."""

    raw: dict

    def get(self, name: str | None) -> dict | None:
        """Look up a row when the name may have disappeared."""
        return self.raw["sessions"].get(name) if name is not None else None

    def session(self, name: str) -> SessionView:
        """Resolve a required session by name."""
        return SessionView(self.raw["sessions"][name])

    def matches(self, name: str, stable_id: str) -> bool:
        """Check that a name still refers to the same session after an await."""
        row = self.get(name)
        return row is not None and row.get("id") == stable_id


def driver_of(board: dict, session_id: str | None) -> str | None:
    """Return the driver of the board's session with this stable id, or None."""
    if not session_id:
        return None
    session = _find_session(board, session_id)
    return session.get("driver") if session is not None else None


_COLLECTIONS = (
    "runner_revisions",
    "runner_configs",
    "driver_models",
    "driver_model_reports",
    "runner_code_revisions",
    "peer_queue",
    "peer_delivery_receipts",
    "draft_wait",
    "sessions",
    "worktrees",
    "cards",
    "workspaces",
    "note_lists",
    "fact_lists",
    "queues",
    "sends",
    "questions",
    "secret_requests",
    "bug_reports",
    "driver_approvals",
    "seen",
    "user_alerts",
    "manager_actions",
    "provider_incidents",
    "open_provider_incidents",
    "resource_alerts",
    "oom_kills",
    "oom_kill_keys",
    "watches",
    "rate_limits",
    "compaction_events",
    "subagent_sends",
    "overdue_reminded",
    "closed_messages",
    "redelivered",
)
_ACTIVITY = (
    "runs",
    "git_activity",
    "process_summaries",
    "process_stops",
    "process_pings",
    "files",
    "file_pings",
    "session_file_stars",
    "ui_state",
    "ui_state_revs",
    "auto_reloads",
    "delegates",
)


def empty_board() -> dict:
    """Return the board before any event."""
    # Keep insertion order stable for exports. Each collection needs its own mapping.
    return {
        **dict.fromkeys(
            ("harness_sha", "serve_revision", "deploy_notice", "serve_code_revision")
        ),
        **{key: {} for key in _COLLECTIONS},
        "settings": deepcopy(DEFAULT_SETTINGS),
        "native_auto_compact": {},
        "starred_order": None,
        "starred_hidden": [],
        "starred_settings": dict.fromkeys(STARRED_SECTIONS, True),
        **{key: {} for key in _ACTIVITY},
    }


def fold(events: list[dict]) -> dict:
    """Return the board for these events."""
    board = empty_board()
    for event in events:
        apply(board, event)
    return board


def _clear_usage_pause_bypass(session: dict, key: str) -> None:
    """Drop a single window from a session's manual usage-pause bypass."""
    bypass = session.get("usage_pause_bypass")
    if not bypass:
        return
    windows = dict(bypass.get("windows") or {})
    if key not in windows:
        return
    windows.pop(key, None)
    session["usage_pause_bypass"] = {**bypass, "windows": windows} if windows else None


def _session_entry(board: dict, session_id: str) -> tuple[str | None, dict | None]:
    """The board is keyed by mutable name, but most events carry a stable id."""
    for name, session in board["sessions"].items():
        if session.get("id") == session_id:
            return name, session
    return None, None


def _find_session(board: dict, session_id: str) -> dict | None:
    return _session_entry(board, session_id)[1]


def _required_session(board: dict, session_id: str) -> dict:
    session = _find_session(board, session_id)
    if session is None:
        raise StopIteration
    return session


def _pick(event: dict, fields: str) -> dict:
    """Copy required fields in schema order, failing at the first missing key."""
    return {key: event[key] for key in fields.split()}


def _optional(event: dict, fields: str) -> dict:
    """Copy only fields present in a partial update."""
    return {key: event[key] for key in fields.split() if key in event}


def _nullable(event: dict, fields: str) -> dict:
    """Materialize missing fields as null instead of omitting them."""
    return {key: event.get(key) for key in fields.split()}


def _record(collection, fields, *, nullable="", **defaults):
    """Project required fields and give each new row its own mutable defaults."""

    def project(event):
        return {
            **_pick(event, fields),
            **_nullable(event, nullable),
            **deepcopy(defaults),
        }

    return _store(collection, project)


def _store(collection, project, key="id"):
    """Build a row before indexing it, preserving replay's missing-field order."""

    def store(board, event):
        board[collection][event[key]] = project(event)

    return store


def _drop(*collections, key="id"):
    """Remove a key from related indexes."""

    def drop(board, event):
        for collection in collections:
            board[collection].pop(event[key], None)

    return drop


def _existing(collection, handler, key="id"):
    """Update an existing row, ignoring events after removal."""

    def update(board, event):
        row = board[collection].get(event[key])
        if row is not None:
            handler(row, event)

    return update


def _assign(field, value):
    """Set one board or session field from an event."""

    def assign(row, event):
        row[field] = value(event)

    return assign


# Board and runner metadata
def _serve_revision(board: dict, event: dict) -> None:
    board["serve_revision"] = event["commit"]
    board["serve_code_revision"] = event.get("code_commit")


def _driver_models(board: dict, event: dict) -> None:
    driver = event["driver"]
    if event["type"] == "driver_models":
        board["driver_models"][driver] = _pick(event, "models default")
    board["driver_model_reports"][driver] = event.get("reported_ns", 0)


def _runner_revision(board: dict, event: dict) -> None:
    board["runner_revisions"][event["session"]] = event["commit"]
    board["runner_code_revisions"][event["session"]] = event.get("code_commit")


_RUNNER_FIELDS = ("runner_revisions", "runner_code_revisions", "runner_configs")


def _runner_config(board: dict, event: dict) -> None:
    board["runner_configs"][event["session"]] = {
        **{
            key: event.get(key) if isinstance(event.get(key), expected) else None
            for key, expected in (
                ("role", str),
                ("codebase_memory", bool),
                ("rtk_filter", bool),
            )
        },
        "mcp_servers": [
            server
            for server in event.get("mcp_servers") or []
            if isinstance(server, str) and server
        ],
    }


def _rate_limit(board: dict, event: dict) -> None:
    limit = provider_limit(
        event.get("driver") or driver_of(board, event.get("session")),
        event["rate_limit_type"],
    )
    board["rate_limits"][limit] = (
        event
        if limit == event["rate_limit_type"]
        else {**event, "rate_limit_type": limit}
    )


# Messages, peers and cards
def _peer_queued(board: dict, event: dict) -> None:
    existing = board["peer_queue"].get(event["id"])
    board["peer_queue"][event["id"]] = (
        dict(event, draft_wait=True)
        if existing and existing.get("draft_wait") and not event.get("draft_wait")
        else event
    )


def _remove_peer(board, event):
    """Retire the draft reference together with its peer on receipt or closure."""
    peer = board["peer_queue"].pop(event["id"], None)
    if not peer:
        return
    owner = peer["session"]
    queue = board["draft_wait"].get(owner)
    ref = {"peer": event["id"]}
    if queue and ref in queue["items"]:
        queue["items"].remove(ref)
        if not queue["items"]:
            del board["draft_wait"][owner]


def _peer_delivery_receipt(board: dict, event: dict) -> None:
    message_id = event["id"]
    envelope = board["peer_queue"].get(message_id)
    receipts = board["peer_delivery_receipts"]
    if (
        envelope is not None
        and envelope["session"] == event["session"]
        and envelope.get("initial_delivery")
        and message_id not in receipts
    ):
        receipts[message_id] = event["ts"]
        _remove_peer(board, event)


def _subagent_send(event: dict) -> dict:
    via = event.get("via", "main")
    return {
        **_pick(event, "id session agent text ts"),
        "via": via,
        "state": "queued" if via == "hook" else "forwarded",
        "forwarded_ts": None if via == "hook" else event["ts"],
        "sent_ts": None,
        "reason": None,
    }


def _subagent_send_state(board: dict, event: dict) -> None:
    item = board["subagent_sends"][event["id"]]
    item.update(state=event["state"], reason=event.get("reason"))
    if event["state"] == "sent":
        item["sent_ts"] = event["ts"]
    elif event["state"] == "forwarded":
        item["forwarded_ts"] = event["ts"]


def _message(board: dict, event: dict) -> None:
    if event.get("via") != "flotilla":
        return
    _remove_peer(board, event)
    if event["card"]:
        apply_card_message(board["cards"][event["card"]], event)


def _message_closed(board: dict, event: dict) -> None:
    board["closed_messages"][event["id"]] = event["ts"]
    _remove_peer(board, event)


def _overdue_reminded(board: dict, event: dict) -> None:
    for message_id in event["ids"]:
        board["overdue_reminded"][message_id] = event["ts"]


# Delegates and worktrees
def _worktree_created(board: dict, event: dict) -> None:
    row = {key: value for key, value in event.items() if key not in ("type", "ts")}
    board["worktrees"][row["id"]] = row
    delegate = board["delegates"].get(row.get("delegate_id"))
    if delegate is not None and delegate["cwd"] == row["path"]:
        delegate["worktree"] = row


def _delegate_start(event: dict) -> dict:
    return {
        **_pick(event, "id session"),
        "agent": event.get("agent") or "antigravity",
        "model": event.get("model"),
        "access": event.get("access") or "full",
        "cwd": event.get("cwd") or "",
        "prompt_head": event.get("prompt_head") or "",
        "started_by": event.get("started_by") or "agent",
        "notify_session": event.get("notify_session", True),
        "notify_lifecycle": event.get("notify_lifecycle", False),
        "started": event["ts"],
        "updated": event["ts"],
        "ended_ts": None,
        "status": "running",
        "state": "running",
        "turns": 0,
        "tokens": {},
        "duration": 0.0,
        "cost_usd": None,
        "files_changed": [],
        "answer_head": None,
        "error": None,
        "acp_session_id": event.get("acp_session_id"),
        "native_session_id": event.get("native_session_id")
        or event.get("acp_session_id"),
        "context": None,
    }


def _delegate_notify(row: dict, event: dict) -> None:
    for key in ("notify_session", "notify_lifecycle"):
        if key in event:
            row[key] = bool(event[key])


def _delegate_send(row: dict, event: dict) -> None:
    row.update(
        status="running",
        state="running",
        ended_ts=None,
        updated=event["ts"],
        error=None,
    )
    if event.get("prompt_head"):
        row["prompt_head"] = event["prompt_head"]


def _delegate_send_failed(row: dict, event: dict) -> None:
    row.update(
        status=event["status"],
        state=event["state"],
        prompt_head=event.get("prompt_head", row["prompt_head"]),
        ended_ts=event.get("ended_ts"),
        updated=event.get("updated"),
        error=event.get("error"),
    )


def _delegate_end(row: dict, event: dict) -> None:
    status = event["status"]
    state = "failed" if status in ("failed", "timeout") else "done"
    if status == "stopped":
        state = "stopped"
    cost_usd = event.get("cost_usd")
    added_files = event.get("files_changed")
    raw_turns = event.get("turns")
    turns_added = event.get("turns_added")
    has_turns = isinstance(raw_turns, int) and not isinstance(raw_turns, bool)
    has_added = isinstance(turns_added, int) and not isinstance(turns_added, bool)
    if has_added:
        total = row["turns"] + turns_added
        turns = max(raw_turns, total) if has_turns else total
    else:
        turns = raw_turns if has_turns else row["turns"] + 1
    row.update(
        status=status,
        state=state,
        tokens=dict(event.get("tokens") or row["tokens"]),
        duration=float(event["duration"])
        if event.get("duration") is not None
        else row["duration"],
        cost_usd=cost_usd if cost_usd is not None else row["cost_usd"],
        files_changed=(
            list(dict.fromkeys([*row["files_changed"], *added_files]))
            if added_files is not None
            else list(row["files_changed"])
        ),
        answer_head=event.get("answer_head", row["answer_head"]),
        error=event.get("error"),
        ended_ts=event["ts"],
        updated=event["ts"],
        turns=turns,
    )
    for field in ("model", "acp_session_id", "context"):
        if event.get(field):
            row[field] = event[field]
    if native_id := event.get("native_session_id") or event.get("acp_session_id"):
        row["native_session_id"] = native_id


# Session lifecycle and state
def _on_session(handler):
    """Apply a stable-ID event only while its session exists."""

    def update(board, event):
        if (row := _find_session(board, event["session"])) is not None:
            handler(row, event)

    return update


def _session_draft(board: dict, event: dict) -> None:
    """Protect unsent retries again when a new draft edit arrives."""
    owner = event["session"]
    if (session := _find_session(board, owner)) is None:
        return
    session.update(draft=event["text"], draft_ts=event["ts"])
    session.pop("draft_send_ts", None)
    if version := event.get("draft_version"):
        session["draft_version"] = version
    else:
        session.pop("draft_version", None)
    limit = session.get("draft_wait_seconds")
    if limit is None:
        limit = board["settings"]["draft_wait_seconds"]
    if (
        event["text"].strip()
        and limit > 0
        and (queue := board["draft_wait"].get(owner))
        and not queue.get("cold_cache")
    ):
        queue.update(released=None, cold_cache=False)


def _draft_wait_held(board: dict, event: dict) -> None:
    """Index a held item in arrival order, sharing existing durable envelopes."""
    queue = board["draft_wait"].setdefault(
        event["session"], {"items": [], "released": None}
    )
    if queue.get("cold_cache"):
        queue.update(released=None, cold_cache=False)
    item = event["item"]
    queue["items"].append(item)
    if "peer" in item:
        peers = board["peer_queue"]
        peers[item["peer"]] = dict(peers[item["peer"]], draft_wait=True)
    if "watch" in item:
        pending = board["watches"][item["watch"]]["pending"]
        pending[item["occurrence"]]["draft_wait"] = True


def _draft_wait_released(board: dict, event: dict) -> None:
    """Keep the queue eligible through retries even if the draft remains."""
    board["draft_wait"][event["session"]].update(
        released=event["ts"], cold_cache=event.get("cold_cache", False)
    )


def _draft_wait_done(board: dict, event: dict) -> None:
    """Retire the head on acceptance or cancellation."""
    queues = board["draft_wait"]
    items = queues[event["session"]]["items"]
    items.pop(0)
    if not items:
        del queues[event["session"]]


def _session_new(board: dict, event: dict) -> list[str] | None:
    sessions = board["sessions"]
    changed = _session_forget(board, event)
    sessions[event["name"]] = {
        "agent": event["agent"],
        "screen": event.get("screen"),
        "dir": event["dir"],
        "started": event["ts"],
        "running": False,
        "status": "unknown",
        "session_id": event["session_id"],
        "harness": dict(UNKNOWN_HARNESS),
        "role": event.get("role", "worker"),
        **_nullable(event, "repo branch"),
        # Sessions logged before stable ids get one made from their first event.
        "id": event.get("id")
        or f"{event['ts']}/{event.get('screen') or event['name']}",
        "flags": [],
        "notes": [],
        "summary": "",
        "draft": "",
        **dict.fromkeys(("claude_name", "model_switch", "effort_switch")),
        "kind": event.get("kind", "screen"),
        "driver": event.get("driver")
        or ("claude" if event.get("kind") == "sdk" else None),
        "error": None,
        # the rate-limit windows rejected or at their warning when error was logged
        "error_limits": {},
        **SESSION_DEFAULTS["compact"],
        **dict.fromkeys(("compact", "compact_reason")),
        "compact_dismissed": False,
        **dict.fromkeys(
            (
                "last_clear_ts",
                "_prev_last_clear_ts",
                *SESSION_DEFAULTS["continue"],
                "usage_pause",
                "usage_pause_bypass",
                "auto_continue_last",
                *SESSION_DEFAULTS["reload"],
                "auto_reload_last",
            )
        ),
        "hibernated": False,
        **dict.fromkeys(
            (
                "hibernated_ts",
                "hibernated_add_dirs",
                *SESSION_DEFAULTS["hibernate"],
            )
        ),
        "auto_hibernate_since": event["ts"]
        if board["settings"]["auto_hibernate"]
        else None,
        # None inherits the board setting.
        **SESSION_DEFAULTS["preferences"],
        **SESSION_DEFAULTS["message_alert"],
        "new_message_alert_since": (
            event["ts"] if board["settings"].get("new_message_alert") else None
        ),
        "chat_seen_ts": None,
        "chat_read_ts": None,
        "parent": event.get("parent"),
        **child_values(event, defaults=True),
        **_optional(event, "forked_from imported_from started_by"),
    }
    if request_id := event.get("start_request_id"):
        board["manager_actions"][request_id]["created_session_id"] = event["id"]
    return changed


def expires_prompts(session: dict, state: dict) -> bool:
    """Identify a stop or a change of an established runner conversation."""
    previous = session["session_id"]
    return not state["running"] or bool(previous and previous != state["session_id"])


def _session_state(board: dict, event: dict) -> list[str] | None:
    """Expire prompts on stop or a change of runner conversation."""
    session = board["sessions"].get(event["name"])
    if session is None:
        return
    expire = expires_prompts(session, event)
    session.update({field: event[field] for field in STATE_FIELDS})
    if session["running"]:
        session.update(hibernated=False, hibernated_ts=None, hibernated_add_dirs=None)
    session["claude_name"] = event.get("claude_name")
    if event["cwd"] is not None:
        session["dir"] = event["cwd"]
    if expire:
        return _expire_prompts(board, session["id"], event["ts"])


def _session_compaction(board: dict, event: dict) -> None:
    board["compaction_events"].setdefault(event["conversation"], {})[event["index"]] = (
        event
    )


def _session_hibernated(session: dict, event: dict) -> None:
    if not event["hibernated"]:
        session.update(hibernated=False, hibernated_ts=None, hibernated_add_dirs=None)
    elif not session["running"]:
        session.update(
            hibernated=True,
            hibernated_ts=event["ts"],
            hibernated_add_dirs=list(event["add_dirs"])
            if event.get("add_dirs")
            else None,
        )


def _session_auto_reload(board: dict, event: dict) -> None:
    entry = {
        "ts": event["ts"],
        **_nullable(event, "session_id from_commit commit"),
    }
    if isinstance(event.get("reasons"), list):
        entry["reasons"] = list(event["reasons"])
    board["auto_reloads"].setdefault(event["session"], []).append(entry)
    if (session := _find_session(board, event["session"])) is not None:
        last = {field: entry[field] for field in ("ts", "from_commit", "commit")}
        if "reasons" in entry:
            last["reasons"] = list(entry["reasons"])
        session["auto_reload_last"] = last


def _session_convert(session: dict, event: dict) -> None:
    screen = f"flotilla_{event['name']}"
    session.update(kind="sdk", driver="claude", screen=screen)


def _session_conversation(session: dict, event: dict) -> None:
    reason = event.get("reason")
    if reason == "rollback":
        session["last_clear_ts"] = session.get("_prev_last_clear_ts")
    else:
        session["_prev_last_clear_ts"] = session.get("last_clear_ts")
        if reason == "clear":
            session["last_clear_ts"] = event["ts"]
    session.update(
        session_id=event["session_id"],
        error=None,
        error_limits={},
        compact=event.get("compact"),
        compact_reason=event.get("compact_reason"),
        compact_dismissed=False,
    )


def _session_driver(session: dict, event: dict) -> None:
    driver = event["driver"]
    session.update(
        driver=driver,
        agent=driver,
        model_switch={"model": event["model"], "ts": event["ts"]},
        effort_switch={"effort": event["effort"], "ts": event["ts"]},
        error=None,
        error_limits={},
        auto_continue_last=None,
        session_id=event["session_id"],
        compact=event.get("compact"),
        compact_reason=event.get("compact_reason"),
        compact_dismissed=event.get("compact_dismissed", False),
        claude_name=None,
        harness=dict(UNKNOWN_HARNESS),
    )


def _session_error(board: dict, event: dict) -> None:
    session = board["sessions"].get(event["name"])
    if session is None:
        return
    text = event.get("text")
    failed = isinstance(text, str) and text.strip()
    session["error"] = {"text": text, "ts": event["ts"]} if failed else None
    session["error_limits"] = {
        limit: each
        for limit, each in (board["rate_limits"] if failed else {}).items()
        if each.get("status") in ("allowed_warning", "rejected")
    }


def _session_switch(session: dict, event: dict) -> None:
    field = "model" if event["type"] == "session_model" else "effort"
    session[f"{field}_switch"] = {field: event[field], "ts": event["ts"]}


def _session_rename(board: dict, event: dict) -> None:
    sessions = board["sessions"]
    old, new = event["old"], event["new"]
    if old not in sessions and new not in sessions:
        return
    # Events resolved by resolve_renames already name the session new.
    session = sessions.pop(old, None) or sessions[new]
    if "screen" in event:
        session["screen"] = event["screen"]
    elif session.get("screen") == f"flotilla_{old}":
        session["screen"] = f"flotilla_{new}"
    sessions[new] = session
    for message_id, queued in board["peer_queue"].items():
        board["peer_queue"][message_id] = renamed(queued, {old: new})
    for card in board["cards"].values():
        card.update({field: new for field in ("owner", "by") if card[field] == old})
    for workspace in board["workspaces"].values():
        for fact in workspace["facts"]:
            if fact["author_session"] == session["id"]:
                fact["author_name"] = new


def _expire_prompts(board: dict, sid: str, ts: str, *, forget=False) -> list[str]:
    """Cancel ephemeral prompts and, on forget, retire every alert of the session."""
    changed = []
    for alert in board["user_alerts"].values():
        if alert["session"] != sid:
            continue
        prompt = is_driver_prompt(alert)
        if not forget and (not prompt or alert["resolved_ts"] is not None):
            continue
        if alert["resolved_ts"] is None:
            alert["resolved_ts"] = ts
            if prompt:
                alert["resolution"] = {"reason": "cancelled"}
        if alert["seen_ts"] is None:
            alert["seen_ts"] = ts
        if forget and (resource := board["resource_alerts"].get(alert["id"])) is not None:
            if resource["resolved_ts"] is None:
                resource["resolved_ts"] = ts
        changed.append(alert["id"])
    return changed


def _close_route(board, row, ts):
    """Retire an unanswered peer request without delivering a reply."""
    mid = row["routed_message_id"]
    if mid and mid not in board["closed_messages"]:
        _message_closed(board, {"id": mid, "ts": ts})


def _runner_starting(board, event):
    """Discard the previous runner's configuration and open prompts."""
    sid = event["session"]
    for field in _RUNNER_FIELDS:
        board[field].pop(sid, None)
    return _expire_prompts(board, sid, event["ts"])


def _session_forget(board: dict, event: dict) -> list[str] | None:
    """Retire outstanding requests using only the forgotten session's stable ID."""
    session = board["sessions"].pop(event["name"], None)
    if session is None:
        return
    sid, ts = session["id"], event["ts"]
    drop_session(board, session)
    for row in board["questions"].values():
        if (
            row["session"] == sid
            and row["answered_ts"] is None
            and row["dismissed_ts"] is None
        ):
            row["dismissed_ts"] = ts
            _close_route(board, row, ts)
    for row in board["secret_requests"].values():
        if row["session"] == sid and row["state"] == "pending":
            row.update(state="declined", declined_ts=ts)
    for row in board["manager_actions"].values():
        if row["manager"] == sid and row["status"] == "pending_approval":
            row.update(status="denied", decision="deny")
            alert = board["user_alerts"][row["alert_id"]]
            alert["data"] = {**alert["data"], "status": "denied"}
    return _expire_prompts(board, sid, ts, forget=True)


# Session preferences and activity
def _session_summary(board: dict, event: dict) -> None:
    _required_session(board, event["session"])["summary"] = event["text"]


def _session_settings(board: dict, event: dict) -> None:
    """Apply one group of overrides without validating historical input."""
    if (session := _find_session(board, event["session"])) is None:
        return
    for spec in SESSION_EVENTS[event["type"]]:
        key = spec.key
        if spec.optional and key not in event:
            continue
        value = event[key]
        previous = session.get(key)
        if spec.clear_bypass and previous != value:
            _clear_usage_pause_bypass(session, key)
        session[key] = value
        if spec.timer:
            inherited = board["settings"][key]
            old = spec.timer(inherited if previous is None else previous)
            new = spec.timer(inherited if value is None else value)
            if old != new:
                session[key + "_since"] = event["ts"] if new else None


def _session_usage_pause(session: dict, event: dict) -> None:
    session["usage_pause"] = event["pause"]
    if "bypass" in event:
        session["usage_pause_bypass"] = event["bypass"]


def _session_native_auto_compact_settings(session: dict, event: dict) -> None:
    overrides = dict(session.get("native_auto_compact_overrides", {}))
    if event["native_auto_compact"] is None:
        overrides.pop(event["driver"], None)
    else:
        overrides[event["driver"]] = event["native_auto_compact"]
    session["native_auto_compact_overrides"] = overrides


def _chat_timestamp(board: dict, event: dict) -> None:
    field = "chat_seen_ts" if event["type"] == "session_seen" else "chat_read_ts"
    seen_ts = event["seen_ts"]
    session = _find_session(board, event["session"])
    if session is None:
        return
    current = session.get(field)
    if current is None or _ts_epoch(seen_ts) > _ts_epoch(current):
        session[field] = seen_ts


def _session_child_settings(session: dict, event: dict) -> None:
    session.update(child_values(event))


# Runs, processes and files
def _session_file_star(board: dict, event: dict) -> None:
    saved = board["session_file_stars"]
    session_id = event["session"]
    locator = _pick(event, "kind value")
    current = saved.get(session_id, [])
    if event["starred"] and locator not in current:
        saved[session_id] = [locator, *current]
    elif not event["starred"] and locator in current:
        remaining = [entry for entry in current if entry != locator]
        if remaining:
            saved[session_id] = remaining
        else:
            del saved[session_id]


_RUN_FIELDS = "progress pause_reason summary last_progress_ts last_line_ts ended_ts outcome last_lines oom_killed oom_kill_id"


def _run_track(event: dict) -> dict:
    return {
        **_pick(event, "id session name log pid stall_minutes"),
        "parser": event.get("parser", "progress"),
        **_optional(event, "unit supervised"),
        "telegram": event.get("telegram", False),
        "pid_start": event.get("pid_start"),
        "started_ts": event["ts"],
        "state": "running",
        **dict.fromkeys(_RUN_FIELDS.split()),
        "oom_killed": False,
    }


def _run_state(run: dict, event: dict) -> None:
    run["state"] = event["state"]
    run.update(_optional(event, _RUN_FIELDS))


def _git_activity(board: dict, event: dict) -> None:
    activity = board["git_activity"].setdefault(event["session"], {})
    activity.setdefault(event["tool"], event["records"])


def _process_summary(board: dict, event: dict) -> None:
    host = event.get("host")
    prefix = f"{host}/" if host else ""
    board["process_summaries"][f"{prefix}{event['pid']}:{event['start']}"] = _pick(
        event, "session pid start summary ts"
    )


def _record_notification(board: dict, event: dict) -> None:
    board[event["type"] + "s"][event["id"]] = {
        **{field: value for field, value in event.items() if field != "type"},
        "notified_ts": None,
    }


def _mark_notified(board: dict, event: dict) -> None:
    rows = board[event["type"].removesuffix("_notified") + "s"]
    for item_id in event["ids"]:
        if item_id in rows:
            rows[item_id]["notified_ts"] = event["ts"]


def _file_observed(board: dict, event: dict) -> None:
    key = event["key"]
    prior = board["files"].get(key)
    if prior is None or (
        prior["source"] == "directory" and event["source"] != "directory"
    ):
        board["files"][key] = {
            field: value for field, value in event.items() if field != "type"
        }


def _file_change(board: dict, event: dict) -> None:
    key = event["key"]
    row = board["files"].get(key)
    if row is not None and event["type"] == "file_expired":
        del board["files"][key]
    elif row is not None:
        row.update((field, event[field]) for field in ("size_bytes", "written_ts"))
        if event["type"] == "file_gone":
            row.setdefault("gone_ts", event["ts"])
        else:
            row.pop("gone_ts", None)
        if event["type"] == "file_moved":
            row["path"] = event["path"]
            if replaced := event.get("replaced_key"):
                board["files"].pop(replaced, None)
                for ping in board["file_pings"].values():
                    if ping["key"] == replaced:
                        ping["key"] = key


# Questions, approvals and secrets
_ANSWER_FIELDS = "answered_via answered_by answered_by_name"


def _question_routing(event: dict) -> dict:
    return {
        **_nullable(event, "routed_to routed_to_name routed_message_id"),
        "escalated_ts": None,
        "escalated_reason": None,
    }


def _user_question(event: dict) -> dict:
    return {
        **_pick(event, "id session question options multi ts"),
        "answer": None,
        "answered_ts": None,
        "dismissed_ts": None,
        **_question_routing(event),
        **dict.fromkeys(_ANSWER_FIELDS.split()),
    }


def _escalate_question(board: dict, event: dict) -> None:
    rows = board[
        "questions"
        if event["type"] == "user_question_escalated"
        else "driver_approvals"
    ]
    row = rows.get(event["id"])
    if row is not None:
        row["escalated_ts"] = event["ts"]
        row["escalated_reason"] = event.get("reason")
        if row.get("routed_to") is None and event.get("from_manager") is not None:
            row["routed_to"] = event["from_manager"]


def _close_question(board: dict, event: dict) -> None:
    question = board["questions"][event["id"]]
    if event["type"] == "user_answer":
        question.update(
            answer=event["answer"],
            answered_ts=event["ts"],
            answered_via=event.get("answered_via") or "user",
            answered_by=event.get("answered_by"),
            answered_by_name=event.get("answered_by_name"),
        )
        if "message_id" in event:
            question["message_id"] = event["message_id"]
    else:
        question["dismissed_ts"] = event["ts"]
        question.update(_optional(event, "dismissed_by dismiss_reason"))
    if "telegram_message" in event:
        question["telegram_message"] = event["telegram_message"]


def _secret_request(event: dict) -> dict:
    return {
        **_pick(event, "id session name label"),
        "description": event.get("description"),
        "env_var": event["env_var"],
        "target_file": event.get("target_file"),
        "state": "pending",
        "file_path": None,
        "target_file_written": False,
        "ts": event["ts"],
        "provided_ts": None,
        "declined_ts": None,
        "decline_reason": None,
        "revoked_ts": None,
    }


def _update_secret(row: dict, event: dict) -> None:
    state = event["type"].removeprefix("secret_")
    if state == "provided":
        row.update(
            state=state,
            file_path=event["file_path"],
            target_file_written=bool(event.get("target_file_written", False)),
            provided_ts=event["ts"],
        )
    elif state == "declined":
        row.update(
            state=state, declined_ts=event["ts"], decline_reason=event.get("reason")
        )
    else:
        row.update(state=state, revoked_ts=event["ts"])


def _driver_approval_routed(event: dict) -> dict:
    return {
        **_pick(event, "id session driver_question_id"),
        **_nullable(event, "tool_use_id tool"),
        "question": event.get("question") or "",
        "questions": list(event.get("questions") or []),
        "ts": event["ts"],
        **_question_routing(event),
        "resolved_ts": None,
        "resolution_reason": None,
        "answer": None,
        "decision_kind": None,
        **dict.fromkeys(_ANSWER_FIELDS.split()),
    }


def _driver_approval_resolved(approval: dict, event: dict) -> None:
    approval.update(
        resolved_ts=event["ts"],
        resolution_reason=event.get("reason"),
        **_nullable(event, "answer decision_kind " + _ANSWER_FIELDS),
    )


# Alerts and manager actions
def _update_manager_action(board: dict, event: dict) -> None:
    row = board["manager_actions"][event["id"]]
    details = "detail a b target_name snapshot model effort summary new_name"
    if event["type"] == "manager_action_decided":
        row.update(decision=event["decision"], status="starting")
    else:
        row.update(_optional(event, "status session_id " + details))
    alert = board["user_alerts"][row["alert_id"]]
    alert["data"] = {**alert["data"], **_optional(row, "status " + details)}


def _resource_alert_resolved(board: dict, event: dict) -> None:
    row = board["resource_alerts"][event["id"]]
    row["resolved_ts"] = event["ts"]
    board["user_alerts"][event["id"]]["resolved_ts"] = event["ts"]


def _resource_alert_notified(board: dict, event: dict) -> None:
    board["resource_alerts"][event["id"]]["notified"].append(event["session"])


def _resource_alert_stop(board: dict, event: dict) -> None:
    row = board["resource_alerts"][event["id"]]
    row["stop"] = event["stop"]
    alert = board["user_alerts"][event["id"]]
    alert["data"] = {**alert["data"], "stop": event["stop"]}
    alert["text"] = event["text"]


def _oom_kill(board: dict, event: dict) -> None:
    _record_notification(board, event)
    if dedup_key := event.get("dedup_key"):
        board["oom_kill_keys"][dedup_key] = event["id"]


def _set_row_field(collection, field, value):
    """Read the value before indexing a required row, including during legacy replay."""

    def assign(board, event):
        board[collection][event["id"]][field] = value(event)

    return assign


def _resolve_bug(row: dict, event: dict) -> None:
    """Record the resolution without changing the original report."""
    row.update(status="resolved", resolved_ts=event["ts"], note=event.get("note"))


def _user_alert_resolved(board: dict, event: dict) -> None:
    alert = board["user_alerts"][event["id"]]
    alert["resolved_ts"] = event["ts"]
    if "resolution" in event:
        alert["resolution"] = event["resolution"]


# Settings and UI
def _setting(board: dict, event: dict) -> None:
    key, value = event["key"], event["value"]
    if key == "worktree_conflict_radar":
        return  # Retired setting; tolerated on replay.
    prev = board["settings"].get(key)
    board["settings"][key] = value
    if key == "resource_mode":
        board["settings"]["resource_auto_stop"] = value == "auto_stop"
    elif key == "resource_auto_stop":
        if value:
            board["settings"]["resource_mode"] = "auto_stop"
        elif board["settings"].get("resource_mode") == "auto_stop":
            board["settings"]["resource_mode"] = "alert"
    spec = BY_KEY.get(key)
    if spec is None:
        return
    update_since = spec.timer and bool(value) != bool(prev)
    clear_bypass = spec.clear_bypass and value != prev
    if update_since or clear_bypass:
        for session in board["sessions"].values():
            if session.get(key) is None:
                if update_since:
                    session[f"{key}_since"] = event["ts"] if value else None
                else:
                    _clear_usage_pause_bypass(session, key)


def _starred_settings(board: dict, event: dict) -> None:
    board["starred_settings"].update(event["settings"])


def _starred_hidden(board: dict, event: dict) -> None:
    others = [item for item in board["starred_hidden"] if item != event["session"]]
    board["starred_hidden"] = [*others, event["session"]] if event["hidden"] else others


def _ui_state(board: dict, event: dict) -> None:
    for key, value in event["state"].items():
        board["ui_state"][key] = value
        board["ui_state_revs"][key] = board["ui_state_revs"].get(key, 0) + 1


def drop_session(board: dict, session: dict) -> None:
    """Remove a departed session's links and related board state."""
    watchers.forget_owner(board, session["id"])
    session_id = session["id"]
    for field in (
        "draft_wait",
        "git_activity",
        "auto_reloads",
        "session_file_stars",
        *_RUNNER_FIELDS,
    ):
        board[field].pop(session_id, None)
    for field in ("files", "peer_queue", "runs", "delegates"):
        rows = board[field]
        for key in [key for key, row in rows.items() if row["session"] == session_id]:
            del rows[key]
    for field in ("starred_order", "starred_hidden"):
        if board[field] is not None:
            board[field] = [item for item in board[field] if item != session_id]
    for workspace in board["workspaces"].values():
        if session_id in workspace["sessions"]:
            workspace["sessions"].remove(session_id)
    for note in session["notes"]:
        del board["note_lists"][note["id"]]
    for item in board["queues"].pop(session_id, []):
        del board["sends"][item["id"]]


def flotilla_code(board: dict, session: dict) -> dict:
    """Compare the runner and serve revisions recorded at the board's point in time."""
    runners = board["runner_revisions"]
    runner = runners.get(session["id"])
    serve = board["serve_revision"]
    runner_code = board["runner_code_revisions"].get(session["id"])
    serve_code = board["serve_code_revision"]
    state = "unknown"
    if (
        session["kind"] == "sdk"
        and session["running"]
        and serve
        and session["id"] in runners
    ):
        if runner_code is not None and serve_code is not None:
            state = "current" if runner_code == serve_code else "stale"
        else:
            state = "current" if runner == serve else "stale"
    return {
        "state": state,
        "runner_commit": runner,
        "serve_commit": serve,
        "runner_code_commit": runner_code,
        "serve_code_commit": serve_code,
    }


def apply_send(board: dict, event: dict) -> None:
    """Update the board with a user_send or user_send_state event."""
    if event["type"] == "user_send":
        item = {
            **_pick(event, "id text"),
            "state": "queued",
            "ts": event["ts"],
            "sent_ts": None,
            "reason": None,
        }
        board["queues"].setdefault(event["to"], []).append(item)
        board["sends"][event["id"]] = item
        session = _find_session(board, event["to"])
        if session and session.get("draft") and not event.get("newer_draft"):
            session.setdefault("draft_send_ts", event["ts"])
        watchers.cancel_on_input(board, event)
        return
    item = board["sends"][event["id"]]
    item.update(state=event["state"], reason=event.get("reason"))
    if event["state"] == "sent":
        item["sent_ts"] = event["ts"]
        item.pop("replay_order", None)
    elif event["state"] == "queued":
        if "replay_order" in event:
            item["replay_order"] = event["replay_order"]
        if not event.get("preserve_order"):
            # A retry of a failed item, in logs from before SDK sessions.
            item["sent_ts"] = None
            queue = next(queue for queue in board["queues"].values() if item in queue)
            queue.remove(item)
            queue.append(item)


def apply_workspace(board: dict, event: dict) -> None:
    """Update the board with a workspace, workspace_update or workspace_delete event."""
    workspaces = board["workspaces"]
    if event["type"] == "workspace":
        workspaces[event["id"]] = {
            **_pick(event, "id name"),
            "sessions": [],
            "notes": [],
            "facts": [],
        }
    elif event["type"] == "workspace_update":
        workspace = workspaces[event["id"]]
        if "name" in event:
            workspace["name"] = event["name"]
        if "sessions" in event:
            # A copy, since a forget changes it and the event stays in the log.
            workspace["sessions"] = list(event["sessions"])
    else:
        removed = workspaces.pop(event["id"])
        for note in removed["notes"]:
            del board["note_lists"][note["id"]]
        for fact in removed["facts"]:
            del board["fact_lists"][fact["id"]]


def apply_workspace_fact(board: dict, event: dict) -> None:
    """Update the board with a workspace_fact, workspace_fact_update or workspace_fact_delete event."""
    lists = board["fact_lists"]
    if event["type"] == "workspace_fact":
        facts = board["workspaces"][event["workspace"]]["facts"]
        facts.append(
            {
                **_pick(event, "id workspace text"),
                "source": event.get("source"),
                "by": event.get("by", "user"),
                "author_session": event.get("author_session"),
                "author_name": event.get("author_name", "user"),
                "ts": event["ts"],
                "updated_ts": None,
            }
        )
        lists[event["id"]] = facts
        return
    _edit_entry(lists, event, fact=True)


def apply_note(board: dict, event: dict) -> None:
    """Add, edit, move or remove a workspace or session note."""
    lists = board["note_lists"]
    if event["type"] != "note":
        _edit_entry(lists, event, fact=False)
        return
    owner = (
        board["workspaces"][event["workspace"]]
        if event.get("workspace")
        else _required_session(board, event["session"])
    )
    notes = owner["notes"]
    notes.append(
        {
            **_pick(event, "id text"),
            "done": False,
            "ts": event["ts"],
            "updated_ts": None,
            "done_ts": None,
        }
    )
    lists[event["id"]] = notes


def _edit_entry(lists, event, *, fact):
    """Update an indexed list in place so the owner's view stays current."""
    key = event["id"]
    entries = lists[key]
    index = next(i for i, row in enumerate(entries) if row["id"] == key)
    if event["type"] == ("workspace_fact_delete" if fact else "note_delete"):
        del entries[index]
        del lists[key]
        return
    row = entries[index]
    if not fact and "done" in event and event["done"] != row["done"]:
        row["done_ts"] = event["ts"] if event["done"] else None
    row.update(_optional(event, "text source" if fact else "text done"))
    row["updated_ts"] = event["ts"]
    before = key if fact else event.get("before", key)
    if before != key:
        del entries[index]
        if before is None:
            entries.append(row)
        else:
            entries.insert(
                next(i for i, other in enumerate(entries) if other["id"] == before), row
            )


def apply_card_message(card: dict, message: dict) -> None:
    """Update a card with a flotilla message about it: a task assigns it, its owner's messages move it."""
    card["messages"].append(message["id"])
    if message["kind"] == "task":
        card["state"], card["owner"] = "assigned", message["to"]
    elif message["from"] == card["owner"] and message["kind"] == "refuse":
        card["state"], card["owner"] = "open", None
    elif message["from"] == card["owner"] and message["kind"] in OWNER_CARD_STATES:
        card["state"] = OWNER_CARD_STATES[message["kind"]]


# Events addressed by stable IDs never rewrite a payload's "name" on rename.
_STABLE_HANDLERS = {
    "deploy_notice": _assign(
        "deploy_notice", lambda e: _pick(e, "ts boot commit text")
    ),
    "serve_revision": _serve_revision,
    **dict.fromkeys(("driver_models", "driver_models_seen"), _driver_models),
    "runner_revision": _runner_revision,
    "runner_config": _runner_config,
    "runner_starting": _runner_starting,
    "rate_limit": _rate_limit,
    "peer_delivered": _remove_peer,
    "peer_delivery_receipt": _peer_delivery_receipt,
    "subagent_send": _store("subagent_sends", _subagent_send),
    "subagent_send_state": _subagent_send_state,
    "seen": _store("seen", itemgetter("ts")),
    "message_closed": _message_closed,
    "worktree_created": _worktree_created,
    "worktree_removed": _drop("worktrees"),
    "delegate_start": _store("delegates", _delegate_start),
    "delegate_notify": _existing("delegates", _delegate_notify),
    "delegate_send": _existing("delegates", _delegate_send),
    "delegate_send_failed": _existing("delegates", _delegate_send_failed),
    "delegate_end": _existing("delegates", _delegate_end),
    "session_compaction": _session_compaction,
    "session_hibernated": _on_session(_session_hibernated),
    "session_driver": _on_session(_session_driver),
    "session_draft": _session_draft,
    "draft_wait_held": _draft_wait_held,
    "draft_wait_released": _draft_wait_released,
    "draft_wait_done": _draft_wait_done,
    "session_role": _on_session(_assign("role", itemgetter("role"))),
    "session_usage_pause": _on_session(_session_usage_pause),
    NATIVE_POLICY.board_event: _store(
        "native_auto_compact", itemgetter("auto_compact"), "driver"
    ),
    NATIVE_GROUP.event_type: _on_session(_session_native_auto_compact_settings),
    **dict.fromkeys(("session_seen", "session_read"), _chat_timestamp),
    CHILD.event_type: _on_session(_session_child_settings),
    "session_compact_dismissed": _on_session(
        _assign("compact_dismissed", lambda e: True)
    ),
    "session_file_star": _session_file_star,
    "run_track": _store("runs", _run_track),
    "run_state": _existing("runs", _run_state),
    "run_untrack": _drop("runs"),
    "process_summary": _process_summary,
    **dict.fromkeys(
        ("process_stop", "process_ping", "file_ping"), _record_notification
    ),
    **dict.fromkeys(
        ("process_stop_notified", "process_ping_notified", "file_ping_notified"),
        _mark_notified,
    ),
    "file_observed": _file_observed,
    **dict.fromkeys(
        ("file_moved", "file_gone", "file_returned", "file_expired"), _file_change
    ),
    "user_question": _store("questions", _user_question),
    **dict.fromkeys(
        ("user_question_escalated", "driver_approval_escalated"), _escalate_question
    ),
    **dict.fromkeys(("user_answer", "user_question_dismissed"), _close_question),
    "secret_request": _store("secret_requests", _secret_request),
    **dict.fromkeys(
        ("secret_provided", "secret_declined", "secret_revoked"),
        _existing("secret_requests", _update_secret),
    ),
    "driver_approval_routed": _store("driver_approvals", _driver_approval_routed),
    "driver_approval_resolved": _existing(
        "driver_approvals", _driver_approval_resolved
    ),
    "manager_action_requested": _record(
        "manager_actions",
        "id kind manager manager_name input alert_id",
        status="pending_approval",
    ),
    **dict.fromkeys(
        ("manager_action_decided", "manager_action_finished"), _update_manager_action
    ),
    "manager_action_notified": _set_row_field(
        "manager_actions", "notified", lambda e: True
    ),
    "resource_alert": _record(
        "resource_alerts",
        "id ts host level sessions stats reasons",
        notified=[],
        stop=None,
        resolved_ts=None,
    ),
    "resource_alert_resolved": _resource_alert_resolved,
    "resource_alert_notified": _resource_alert_notified,
    "resource_alert_stop": _resource_alert_stop,
    "oom_kill": _oom_kill,
    "oom_kill_notified": _existing(
        "oom_kills", _assign("notified_ts", itemgetter("ts"))
    ),
    "starred_order": _assign("starred_order", lambda e: list(e["order"])),
    "starred_settings": _starred_settings,
    "starred_hidden": _starred_hidden,
    "ui_state": _ui_state,
    **dict.fromkeys(WORKSPACE_EVENTS, apply_workspace),
    **dict.fromkeys(WORKSPACE_FACT_EVENTS, apply_workspace_fact),
    **dict.fromkeys(NOTE_EVENTS, apply_note),
}

_EVENT_HANDLERS: dict[str, Callable[[dict, dict], list[str] | None]] = {
    **_STABLE_HANDLERS,
    "harness_file": _assign("harness_sha", itemgetter("sha1")),
    "peer_queued": _peer_queued,
    "card": _record("cards", "id title spec by", state="open", owner=None, messages=[]),
    "message": _message,
    "message_redelivered": _store("redelivered", itemgetter("ts")),
    "overdue_reminded": _overdue_reminded,
    "session_new": _session_new,
    "session_state": _session_state,
    "harness": _existing(
        "sessions",
        _assign("harness", lambda e: {k: e[k] for k in HARNESS_FIELDS}),
        "name",
    ),
    "session_flags": _existing(
        "sessions", _assign("flags", lambda e: list(e["flags"])), "name"
    ),
    "session_auto_reload": _session_auto_reload,
    "session_convert": _existing("sessions", _session_convert, "name"),
    "session_conversation": _existing("sessions", _session_conversation, "name"),
    "session_error": _session_error,
    "session_model": _existing("sessions", _session_switch, "name"),
    "session_effort": _existing("sessions", _session_switch, "name"),
    "session_rename": _session_rename,
    "session_forget": _session_forget,
    "session_summary": _session_summary,
    **dict.fromkeys(SESSION_EVENTS, _session_settings),
    "session_auto_continue": _on_session(
        _assign(
            "auto_continue_last", lambda e: _nullable(e, "error_ts outcome reason ts")
        )
    ),
    "git_activity": _git_activity,
    "bug_report": _record(
        "bug_reports",
        "id ts session session_name driver model cwd commit summary details severity alert_id",
        nullable="repro",
        status="open",
        resolved_ts=None,
        note=None,
    ),
    "bug_report_resolve": _existing("bug_reports", _resolve_bug),
    "user_alert": _record(
        "user_alerts",
        "id ts kind text data",
        nullable="session",
        seen_ts=None,
        resolved_ts=None,
    ),
    "user_alert_seen": _set_row_field("user_alerts", "seen_ts", itemgetter("ts")),
    "user_alert_resolved": _user_alert_resolved,
    BOARD_EVENT: _setting,
    **dict.fromkeys(watchers.EVENTS, watchers.apply),
    **dict.fromkeys(SEND_EVENTS, apply_send),
}

# Unlisted events use "name", including the legacy compact settings event.
NAME_FIELDS = {
    **dict.fromkeys(_STABLE_HANDLERS, ()),
    **dict.fromkeys(
        (kind for kind in SESSION_EVENTS if kind != "session_compact_settings"), ()
    ),
    **dict.fromkeys(
        ("session_mcp", "session_switch", "manager_session_control", "radar_alert"), ()
    ),
    "message": ("from", "to", "seen_in"),
    "refused": ("from", "to"),
    "card": ("by",),
    "alert": ("to",),
    "overdue_reminded": ("to",),
    "peer_queued": ("from", "to"),
    "message_redelivered": ("to",),
}


def apply(board: dict, event: dict) -> list[str] | None:
    """Fold one event and return alert IDs implicitly changed by session events."""
    kind = event["type"]
    handler = _EVENT_HANDLERS.get(kind)
    if handler is not None:
        return handler(board, event)
    elif kind.startswith("provider_incident_"):
        from flotilla.telemetry.provider_incidents import apply as apply_incident

        apply_incident(board, event)


def renamed(event: dict, renames: dict[str, str]) -> dict:
    """Return the event with the session names it holds renamed, a subagent's <name>/<id> included; the event itself if nothing changes."""
    changes = {}
    for field in NAME_FIELDS.get(event["type"], ("name",)):
        party = event.get(field)
        if party is not None:
            head, slash, rest = party.partition("/")
            if head in renames:
                changes[field] = renames[head] + slash + rest
    return {**event, **changes} if changes else event


def resolve_renames(events: list[dict]) -> list[dict]:
    """Return the events with every session_rename applied to the events before it, so each names the session as it is called at the end."""
    final: dict[str, str] = {}
    resolved = []
    for event in reversed(events):
        if event["type"] == "session_rename":
            new = final.get(event["new"], event["new"])
            resolved.append({**event, "new": new})
            final[event["old"]] = new
        else:
            resolved.append(renamed(event, final) if final else event)
    return resolved[::-1]


def _peer_event(event: dict) -> bool:
    """Identify initial queue entries and delivered peer messages."""
    return event["type"] == "peer_queued" or (
        event["type"] == "message" and event.get("via") == "flotilla"
    )


def is_observed(event: dict) -> bool:
    """Return whether a message event is one flotilla read from a transcript, not one sent through flotilla (the board MCP tools) or by the user."""
    return event.get("via", TRANSCRIPT_VIA) == TRANSCRIPT_VIA


def message_key(event: dict) -> tuple:
    """Return what makes a logged message the same message: where it was seen, its time, direction and text."""
    return (event["seen_in"], event["sent"], event["direction"], event["text"])


def _ts_epoch(ts: str) -> float:
    """Return an ISO timestamp as UTC epoch seconds."""
    moment = datetime.fromisoformat(ts)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def now_ts() -> str:
    """Return the current UTC time as 2026-11-15T01:50:00.123Z."""
    return format_ts(datetime.now(UTC))


def format_ts(moment: datetime) -> str:
    """Return a UTC time as 2026-11-15T01:50:00.123Z."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_ts(text: str) -> str:
    """Return an ISO time given by a user in the log's form; a time without zone is UTC."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return format_ts(moment.astimezone(UTC))


class LogConflict(Exception):
    """Both the old events.jsonl and the db have events."""


def connect(path: Path) -> sqlite3.Connection:
    """Open the db for writing, creating it with mode 600, in WAL mode, with the events table and its indexes."""
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    path.chmod(0o600)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(SCHEMA)
    return connection


def compact(event: dict) -> str:
    """Return an event as compact JSON on one line."""
    return json.dumps(event, separators=(",", ":"))


def import_jsonl(jsonl: Path, db: Path) -> None:
    """Copy the events of the old JSONL log into the db when the db has none, in file order and one transaction, then rename the file to <name>.imported."""
    if not jsonl.exists():
        return
    events = []
    with jsonl.open(errors="replace") as lines:
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                event = None
            if not (
                isinstance(event, dict)
                and isinstance(event.get("ts"), str)
                and isinstance(event.get("type"), str)
            ):
                logger.warning("skipped malformed line %d of %s", number, jsonl)
                continue
            events.append(event)
    connection = connect(db)
    try:
        if connection.execute("SELECT 1 FROM events LIMIT 1").fetchone():
            if events:
                raise LogConflict
            return
        with connection:
            connection.executemany(
                INSERT_EVENT,
                [(event["ts"], event["type"], compact(event)) for event in events],
            )
    finally:
        connection.close()
    jsonl.rename(jsonl.with_name(f"{jsonl.name}.imported"))


class EventLog:
    """The events table of state/flotilla.db, the only writer of it, and what the server needs folded from it."""

    def __init__(self, path: Path):
        """Open the db, creating it with mode 600, and fold its events in seq order."""
        from flotilla.usage.activity_stats import ActivityIndex

        self.db = connect(path)
        self.activity = ActivityIndex()
        self.driver_events: list[dict] = []
        self.message_revision = 0
        self.driver_models_checkpointed: set[str] = set()
        self.board = empty_board()
        self.events: list[dict] = []
        self.session_alert_changes: dict[int, list[str]] = {}
        self.rate_limit_events: list[dict] = []
        self.rejected_windows: set[tuple[str, str | None]] = set()
        self.chat_events: dict[str, list[tuple[int, dict]]] = {}
        self.chat_watch_owners: dict[str, str] = {}
        self.chat_peer_acceptances: dict[str, tuple[int, dict]] = {}
        self.chat_peer_recipients: dict[str, str] = {}
        self.chat_resource_notifications: dict[str, dict[str, dict]] = {}
        self.chat_unscoped_resource_alerts: dict[str, tuple[int, dict]] = {}
        self.chat_restored_windows: dict[str, tuple[tuple[str, str], ...]] = {}
        self.chat_closed_windows: dict[
            tuple[str, str], tuple[tuple[str, str], ...]
        ] = {}
        self.chat_snapshots: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
        self.flotilla_messages: list[dict] = []
        self._flotilla_message_indexes: dict[str, int] = {}
        self.peer_message_number = 0
        self.user_messages: list[dict] = []
        self.versions: list[tuple[str, str]] = []
        self.harness_instructions: dict[str, str] = {}
        self.last_state: dict[str, dict] = {}
        self.status_since: dict[str, str] = {}
        self.session_ids: dict[str, str | None] = {}
        self.conversations: dict[str, list[str]] = {}
        self.conversation_drivers: dict[str, str | None] = {}
        self.driver_switches: dict[str, list[dict]] = {}
        self.pending_switches: dict[str, dict] = {}
        self.conversation_since: dict[str, str] = {}
        self.messages: list[dict] = []
        self.reloaded: dict[str, str] = {}
        self.ran: set[str] = set()
        self.message_keys: set[tuple] = set()
        self.error_ids: set[str] = set()
        self.last_ts = ""
        self.made = dict.fromkeys(
            (
                "workspace",
                "workspace_fact",
                "note",
                "user_send",
                "user_question",
                "secret_request",
                "bug_report",
                "driver_approval_routed",
                "user_alert",
                "provider_incident_opened",
                "subagent_send",
                "run_track",
                "delegate_start",
                "process_stop",
                "process_ping",
                "file_ping",
                "oom_kill",
            ),
            0,
        )
        self._listeners: list = []
        for (text,) in self.db.execute(SELECT_EVENTS):
            self.track(json.loads(text))

    def add_listener(self, callback) -> None:
        """Register a zero-arg callback invoked after new events are appended."""
        self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        """Unregister a previously added append listener if present."""
        try:
            self._listeners.remove(callback)
        except ValueError:
            pass

    def _notify_listeners(self) -> None:
        for callback in tuple(self._listeners):
            callback()

    def _session_indexes(self):
        """Return the name-keyed indexes cleared on forget and moved on rename."""
        return (
            self.last_state,
            self.status_since,
            self.session_ids,
            self.conversations,
            self.conversation_since,
        )

    def track(self, event: dict) -> None:
        """Fold the event and update the conversation, chat and message indexes."""
        kind = event["type"]
        is_new_run = kind == "run_track" and event["id"] not in self.board["runs"]
        closed_before = len(self.board["closed_messages"])
        if changed := apply(self.board, event):
            self.session_alert_changes[len(self.events)] = changed
        self.events.append(event)
        self.activity.track(event)
        if kind in DRIVER_HISTORY_EVENTS:
            self.driver_events.append(event)
        if (
            kind
            in {
                "message",
                "peer_delivery_receipt",
                "message_closed",
                "message_redelivered",
                "seen",
                "session_rename",
            }
            or len(self.board["closed_messages"]) != closed_before
        ):
            self.message_revision += 1
        if kind == "rate_limit":
            self.rate_limit_events.append(event)
            if event["status"] == "rejected":
                self.rejected_windows.add(
                    (event["rate_limit_type"], event["resets_at"])
                )
        self.index_chat_event(event)
        self.last_ts = event["ts"]
        if _peer_event(event):
            suffix = event["id"].removeprefix("m")
            if suffix.isdecimal():
                self.peer_message_number = max(self.peer_message_number, int(suffix))
        if kind == "harness_file":
            self.versions.append((event["ts"], event["sha1"]))
            if "instructions_sha1" in event:
                self.harness_instructions[event["sha1"]] = event["instructions_sha1"]
        elif kind == "session_switch":
            stable_id = event["session"]
            if event["phase"] == "done":
                self.pending_switches.pop(stable_id, None)
            else:
                self.pending_switches.setdefault(
                    stable_id, {"started": event["ts"]}
                ).update(event)
        elif kind == "session_new":
            name = event["name"]
            self.ran.discard(name)
            self.last_state.pop(name, None)
            self.status_since.pop(name, None)
            self.conversations[name] = []
            self.track_conversation(name, event["session_id"], None, event["ts"])
        elif kind == "session_driver":
            name = self.name_of(event["session"])
            if name is not None:
                previous, current = event["previous"], event["session_id"]
                switches = self.driver_switches.setdefault(event["session"], [])
                since = event["ts"]
                if event.get("rollback"):
                    attempt = switches.pop()
                    self.conversations[name].remove(previous)
                    self.conversation_drivers.pop(previous, None)
                    since = attempt["previous_since"]
                    windows = self.chat_closed_windows[event["session"], current]
                    self.chat_restored_windows[event["session"]] = windows[:-1]
                else:
                    self.close_chat_window(name, event)
                    switches.append(
                        {**event, "previous_since": self.chat_window_start(name)}
                    )
                    self.conversation_drivers[previous] = event["from_driver"]
                self.track_conversation(
                    name,
                    current,
                    previous,
                    since,
                    keep_previous=not event.get("rollback"),
                )
        elif kind == "session_conversation" and event["name"] in self.session_ids:
            self.close_chat_window(event["name"], event)
            self.track_conversation(
                event["name"], event["session_id"], event["previous"], event["ts"]
            )
        elif kind == "session_state":
            name = event["name"]
            last = self.last_state.get(name)
            if last is None or last["status"] != event["status"]:
                self.status_since[name] = event["ts"]
            self.last_state[name] = {
                **{k: event[k] for k in (*STATE_FIELDS, "cwd")},
                "claude_name": event.get("claude_name"),
            }
            if event["session_id"] and name in self.session_ids:
                self.session_ids[name] = event["session_id"]
                self.conversation_drivers.setdefault(
                    event["session_id"], self.board["sessions"][name]["driver"]
                )
            if event["running"]:
                self.ran.add(name)
        elif kind == "session_rename":
            renames = {event["old"]: event["new"]}
            for messages in (self.messages, self.flotilla_messages, self.user_messages):
                messages[:] = [renamed(message, renames) for message in messages]
            self.message_keys = {message_key(message) for message in self.messages}
            for by_name in (*self._session_indexes(), self.reloaded):
                if event["old"] in by_name:
                    by_name[event["new"]] = by_name.pop(event["old"])
            if event["old"] in self.ran:
                self.ran.discard(event["old"])
                self.ran.add(event["new"])
        elif kind in self.made:
            if kind != "run_track" or is_new_run:
                self.made[kind] += 1
        elif kind == "session_forget":
            self.ran.discard(event["name"])
            for index in self._session_indexes():
                index.pop(event["name"], None)
        elif kind == "message" and event.get("via") == "flotilla":
            self._flotilla_message_indexes[event["id"]] = len(self.flotilla_messages)
            self.flotilla_messages.append(event)
        elif kind == "peer_delivery_receipt":
            message_id = event["id"]
            receipt = self.board["peer_delivery_receipts"].get(message_id)
            if receipt is not None and message_id in self._flotilla_message_indexes:
                index = self._flotilla_message_indexes[message_id]
                message = self.flotilla_messages[index]
                if not message.get("delivered_ts"):
                    self.flotilla_messages[index] = {**message, "delivered_ts": receipt}
        elif kind == "message" and event.get("via") == "user":
            self.user_messages.append(event)
        elif kind == "message" and is_observed(event):
            self.messages.append(event)
            self.message_keys.add(message_key(event))
        elif kind == "reload" and event["step"] == "ok":
            self.reloaded[event["name"]] = event["ts"]
        elif kind == "session_error" and event.get("error_id"):
            self.error_ids.add(event["error_id"])

    def index_chat_event(self, event: dict) -> None:
        """Index original alert creations and first peer acceptances by stable session ID."""
        kind = event["type"]
        position = len(self.events) - 1
        if (
            kind == "user_alert"
            and event.get("session")
            and event["kind"] not in ("question", "new_message", "secret_request")
        ):
            self.chat_events.setdefault(event["session"], []).append((position, event))
        elif kind == "user_alert" and event["kind"] == "resource":
            self.chat_unscoped_resource_alerts[event["id"]] = (position, event)
        elif kind == "watch_created":
            self.chat_watch_owners[event["id"]] = event["owner"]
        elif kind == "watch_result":
            owner = self.chat_watch_owners.get(event["id"])
            if owner:
                self.chat_events.setdefault(owner, []).append((position, event))
        elif kind == "resource_alert_notified":
            owner, episode_id = event["session"], event["id"]
            notifications = self.chat_resource_notifications.setdefault(owner, {})
            if episode_id not in notifications:
                notifications[episode_id] = event
                if alert := self.chat_unscoped_resource_alerts.get(episode_id):
                    self.chat_events.setdefault(owner, []).append(alert)
        elif _peer_event(event):
            message_id = event["id"]
            if message_id in self.chat_peer_acceptances:
                return
            sender = self.board["sessions"].get(event.get("from"))
            recipient = self.board["sessions"].get(event.get("to"))
            owner = event.get("from_id") or (sender and sender["id"])
            target = event.get("to_id") or (
                event.get("session") if kind == "peer_queued" else None
            )
            if target or recipient:
                self.chat_peer_recipients[message_id] = target or recipient["id"]
            accepted = (position, event)
            self.chat_peer_acceptances[message_id] = accepted
            if owner:
                self.chat_events.setdefault(owner, []).append(accepted)

    def chat_window_start(self, name: str) -> str:
        """Return the conversation start or the stable session's start for legacy sessions."""
        return (
            self.conversation_since.get(name) or self.board["sessions"][name]["started"]
        )

    def close_chat_window(self, name: str, event: dict) -> None:
        """Close a transcript window and recover the visible history of a restored snapshot."""
        owner = self.board["sessions"][name]["id"]
        previous = event["previous"]
        end = event["ts"]
        windows = (
            *self.chat_restored_windows.pop(owner, ()),
            (self.chat_window_start(name), end),
        )
        self.chat_closed_windows[owner, previous] = windows
        if snapshot := event.get("snapshot"):
            self.chat_snapshots[owner, snapshot] = windows
        if restored_from := event.get("restored_from"):
            restored = self.chat_snapshots.get((owner, restored_from), ())
        elif event.get("reason") == "rollback":
            restored = self.chat_closed_windows.get((owner, event["session_id"]), ())
        else:
            restored = ()
        if restored:
            self.chat_restored_windows[owner] = restored

    def track_conversation(
        self,
        name: str,
        current: str,
        previous: str | None,
        ts: str,
        *,
        keep_previous: bool = True,
    ) -> None:
        """Track the active conversation and the driver that owns its transcript."""
        self.session_ids[name] = current
        seen = self.conversations[name]
        if keep_previous and previous and previous not in seen:
            seen.append(previous)
        if current in seen:
            seen.remove(current)
        seen.append(current)
        self.conversation_since[name] = ts
        self.conversation_drivers[current] = self.board["sessions"][name]["driver"]

    def name_of(self, session_id: str) -> str | None:
        """Return the current name of the session with this stable id, or None if the board has none."""
        return _session_entry(self.board, session_id)[0]

    def append(self, event: dict) -> None:
        """Stamp the event with a ts never older than the last one, write it and fold it."""
        stamp = max(now_ts(), self.last_ts)
        if stamp == self.last_ts and (
            (event["type"] == "session_error" and event.get("text"))
            or (
                event["type"] == "run_track"
                and event["id"] in self.board["runs"]
                and self.board["runs"][event["id"]]["started_ts"] == stamp
            )
        ):
            # Error timestamps and run stop confirmations identify a specific occurrence.
            stamp = format_ts(datetime.fromisoformat(stamp) + timedelta(milliseconds=1))
        event = {"ts": stamp, **event}
        with self.db:
            self.db.execute(INSERT_EVENT, (event["ts"], event["type"], compact(event)))
        self.track(event)
        self._notify_listeners()

    def append_many(self, events: list[dict]) -> None:
        """Commit related events together before folding them in order."""
        stamp = max(now_ts(), self.last_ts)
        events = [{"ts": stamp, **event} for event in events]
        with self.db:
            self.db.executemany(
                INSERT_EVENT,
                [(event["ts"], event["type"], compact(event)) for event in events],
            )
        for event in events:
            self.track(event)
        if events:
            self._notify_listeners()

    def snapshot(self) -> tuple[dict, list[dict], list[dict], list[dict]]:
        """Return the live board and the observed, flotilla and user messages."""
        return self.board, self.messages, self.flotilla_messages, self.user_messages
