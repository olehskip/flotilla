"""Messages between sessions and the graph of who speaks to whom."""

import hashlib
import json
import time
from collections import Counter, OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, StrictBool

from flotilla import R, control
from flotilla.api.board import parse_at
from flotilla.api.control import control_errors
from flotilla.coordination import messages as messages_mod
from flotilla.coordination.graph import allows, expand, graph_path, load_edges
from flotilla.coordination.messages import (
    board_items,
    epoch,
    graph,
    involves,
    stuck_reason,
)
from flotilla.log import format_ts

router = APIRouter()
MAX_LIMIT = 1000
# How many cursors of /api/messages?after= are remembered, newest kept.
CURSORS = 64
# cursor -> how many times each item fingerprint occurs in the reply it was given with
cursors: OrderedDict[str, Counter] = OrderedDict()
# Cached live items_at() base state:
# (log, cache_key, next_overdue, base_items, board, edges, open_indices)
_live_cache: tuple | None = None


class PairRequest(BaseModel):
    """A graph.json pair: two session names, or * for every session."""

    a: str
    b: str


class AddPairRequest(PairRequest):
    """Add a pair with an optional explicit Manages value."""

    manages: StrictBool | None = None


class ManagePairRequest(PairRequest):
    """Change the Manages value of an existing pair."""

    manages: StrictBool


def _graph_stat(home: Path) -> tuple[int, int, int] | None:
    """Return (mtime_ns, size, ino) of graph.json, or None when absent."""
    try:
        info = graph_path(home).stat()
    except FileNotFoundError:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def _format_epoch(seconds: float) -> str:
    """Format epoch seconds as a millisecond UTC ISO timestamp without float truncation drift."""
    ms = int(seconds * 1000 + 1e-6)
    return format_ts(datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms))


def items_at() -> tuple[list[dict], dict, list[list]]:
    """Return live message items using the cached base list when log, graph.json and overdue threshold are unchanged."""
    global _live_cache
    now_epoch = time.time()
    log, home = R.log, R.settings.home
    count, last_ts = len(log.events), log.last_ts
    g_stat = _graph_stat(home)
    cache_key = (home, count, last_ts, g_stat)
    if (
        _live_cache is not None
        and _live_cache[0] is log
        and _live_cache[1] == cache_key
        and (_live_cache[2] is None or now_epoch < _live_cache[2])
    ):
        base_items, board, edges, open_indices = _live_cache[3:]
    else:
        board, observed, flotilla, user = log.snapshot()
        edges = load_edges(home)
        base_items = board_items(
            observed,
            flotilla,
            user,
            board["sessions"],
            edges,
            _format_epoch(now_epoch),
            closed=board["closed_messages"],
            redelivered=board["redelivered"],
        )
        open_indices = []
        next_overdue = None
        for index, item in enumerate(base_items):
            if item["via"] != "flotilla":
                continue
            if item["kind"] == "refuse":
                item["user_seen"] = item["id"] in board["seen"]
            item["stuck_reason"] = None
            if item["state"] in ("open", "overdue"):
                open_indices.append(index)
                if item["state"] == "open":
                    threshold = epoch(item["sent"]) + messages_mod.OVERDUE_SECONDS
                    if next_overdue is None or threshold < next_overdue:
                        next_overdue = threshold
        if g_stat is None:
            cache_key = (home, count, last_ts, _graph_stat(home))
        _live_cache = (
            log,
            cache_key,
            next_overdue,
            base_items,
            board,
            edges,
            open_indices,
        )

    result = list(base_items)
    if open_indices:
        server = R.flotilla
        sessions = board["sessions"]
        pending, reloading = server.pending_redeliveries.keys(), server.reloading
        statuses = {
            name: server.board_status(name, session)
            for name, session in sessions.items()
        }
        enriched_sessions = {
            name: {**session, "model": server.settings(name, session).get("model")}
            for name, session in sessions.items()
        }
        receivers = {**board, "sessions": enriched_sessions}
        reasons: dict[tuple[str, bool, bool], str] = {}
        for index in open_indices:
            item = base_items[index]
            to = item["to"]
            key = (to, item["id"] in board["peer_queue"], item["id"] in pending)
            if key not in reasons:
                reasons[key] = stuck_reason(
                    to,
                    item["id"],
                    receivers,
                    now_epoch,
                    status_override=statuses.get(to),
                    reloading=to in reloading,
                    pending_redelivery=key[2],
                )
            result[index] = {**item, "stuck_reason": reasons[key]}
    return result, board, edges


@router.get("/messages")
async def get_messages(
    session: str | None = None,
    limit: int = 200,
    after: str | None = None,
    workspace: str | None = None,
    state: str | None = None,
) -> list[dict] | dict:
    """Return messages newest first, optionally filtered by session, workspace, or state.

    A session counts with its subagents. A workspace's sessions are those it holds by stable id on the board;
    an unknown workspace is 404. state=overdue gives only the overdue flotilla messages, and state=refused
    gives only the unseen flotilla refusals, whatever their position; another state is 422.

    With after, return {"items", "cursor"}: the items new or changed since the reply that gave that cursor, newest
    first; an empty or unknown cursor gives every item.
    """
    if state not in (None, "overdue", "refused"):
        raise HTTPException(422, f"unknown state {state}; states: overdue, refused")
    items, board, _ = items_at()
    if state == "overdue":
        items = [
            item
            for item in items
            if item["via"] == "flotilla" and item["state"] == "overdue"
        ]
    elif state == "refused":
        items = [
            item
            for item in items
            if item["via"] == "flotilla"
            and item["kind"] == "refuse"
            and not item.get("user_seen")
        ]
    if session is not None:
        items = [item for item in items if involves(item, session)]
    if workspace is not None:
        if workspace not in board["workspaces"]:
            raise HTTPException(404, f"unknown workspace {workspace}")
        held = board["workspaces"][workspace]["sessions"]
        names = [name for name, each in board["sessions"].items() if each["id"] in held]
        items = [item for item in items if any(involves(item, name) for name in names)]
    items = items[: max(0, min(limit, MAX_LIMIT))]
    return items if after is None else changed_since(items, after)


def changed_since(items: list[dict], after: str) -> dict:
    """Return {"items", "cursor"}: the items whose content was not in the reply of cursor after, and this reply's cursor."""
    prints = [
        hashlib.sha1(json.dumps(item, sort_keys=True).encode()).hexdigest()
        for item in items
    ]
    had = Counter(cursors.get(after, ()))
    changed = []
    for item, fingerprint in zip(items, prints):
        if had[fingerprint] > 0:
            had[fingerprint] -= 1
        else:
            changed.append(item)
    cursor = hashlib.sha1(" ".join(sorted(prints)).encode()).hexdigest()[:20]
    cursors[cursor] = Counter(prints)
    cursors.move_to_end(cursor)
    while len(cursors) > CURSORS:
        cursors.popitem(last=False)
    return {"items": changed, "cursor": cursor}


@router.post("/messages/{message_id}/seen")
async def post_seen(message_id: str) -> dict:
    """Mark a flotilla message seen by the user, so a refusal leaves the board's attention; unknown messages are 404."""
    with control_errors(control.Unknown):
        control.mark_seen(R.flotilla, message_id)
    return {"id": message_id, "seen": True}


@router.post("/messages/{message_id}/close")
async def post_close_message(message_id: str) -> dict:
    """Close an open or overdue flotilla message; unknown messages are 404, answered/closed are 409."""
    with control_errors(control.Refused):
        return await control.close_message(R.flotilla, message_id)


@router.post("/messages/{message_id}/deliver")
async def post_deliver_message(message_id: str) -> dict:
    """Redeliver an open or overdue flotilla message to its receiver; unknown messages are 404, invalid states are 409."""
    with control_errors(control.Refused):
        return await control.deliver_message(R.flotilla, message_id)


@router.get("/graph")
async def get_graph(
    agents: int = Query(0, ge=0, le=1), since: str | None = None
) -> dict:
    """Return the sessions and names that exchanged messages (not the user), one edge per sender and receiver flagged with whether graph.json allows it, and each pair of sessions graph.json allows."""
    since_ts = parse_at(since, parameter="since")
    since_epoch = epoch(since_ts) if since_ts is not None else None
    items, board, edges = items_at()
    sessions = board["sessions"]
    between_sessions = [item for item in items if item["via"] != "user"]
    result = graph(between_sessions, sessions, agents == 1, since_epoch=since_epoch)
    for edge in result["edges"]:
        edge["allowed"] = allows(edges, sessions, edge["from"], edge["to"])
    result["graph"] = expand(edges, sessions)
    return result


@router.get("/graph/edges")
async def get_graph_edges() -> dict:
    """Return the graph.json pairs as they are, * standing for every session."""
    return {"edges": load_edges(R.settings.home, R.log.board["sessions"])}


@router.post("/graph/edges")
async def post_graph_edge(pair: AddPairRequest) -> dict:
    """Add a graph.json pair; added is false when it was there already, in either order."""
    try:
        added = control.add_pair(R.flotilla, pair.a, pair.b, pair.manages)
    except control.Refused as refusal:
        raise HTTPException(409, str(refusal))
    return {"pair": [pair.a, pair.b], "added": added}


@router.patch("/graph/edges")
async def patch_graph_edge(pair: ManagePairRequest) -> dict:
    """Change the management setting without changing messaging rights."""
    with control_errors(control.Unknown):
        control.set_pair_manages(R.flotilla, pair.a, pair.b, pair.manages)
    return {"pair": [pair.a, pair.b], "manages": pair.manages}


@router.delete("/graph/edges")
async def delete_graph_edge(a: str, b: str) -> dict:
    """Remove a graph.json pair, in either order; a missing pair is 404."""
    with control_errors(control.Unknown):
        control.remove_pair(R.flotilla, a, b)
    return {"pair": [a, b], "removed": True}
