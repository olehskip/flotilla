"""Messages between sessions and the graph of who speaks to whom."""

import asyncio
import hashlib
import json
import time
from bisect import bisect_right
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import islice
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


@dataclass
class MessageSnapshot:
    """Hold immutable base rows and derived indexes for one message revision."""

    key: tuple
    items: list[dict]
    edges: list[list]
    between: list[dict]
    overdue: list[dict]
    refused: list[dict]
    next_overdue: float | None
    filtered: OrderedDict = field(default_factory=OrderedDict)
    graphs: OrderedDict = field(default_factory=OrderedDict)
    fingerprints: dict[int, str] = field(default_factory=dict)
    daily: OrderedDict = field(default_factory=OrderedDict)


_live_cache: MessageSnapshot | None = None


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


def _build_snapshot(
    key, observed, flotilla, user, sessions, edges, now, closed, redelivered, seen
):
    """Build the sorted rows and common filter indexes from a frozen input."""
    items = board_items(
        observed,
        flotilla,
        user,
        sessions,
        edges,
        _format_epoch(now),
        closed=closed,
        redelivered=redelivered,
    )
    snapshot = MessageSnapshot(key, items, edges, [], [], [], None)
    for item in items:
        if item["via"] != "user":
            snapshot.between.append(item)
        if item["via"] != "flotilla":
            continue
        if item["kind"] == "refuse":
            item["user_seen"] = item["id"] in seen
            if not item["user_seen"]:
                snapshot.refused.append(item)
        item["stuck_reason"] = None
        if item["state"] == "overdue":
            snapshot.overdue.append(item)
        elif item["state"] == "open":
            threshold = epoch(item["sent"]) + messages_mod.OVERDUE_SECONDS
            if snapshot.next_overdue is None or threshold < snapshot.next_overdue:
                snapshot.next_overdue = threshold
    return snapshot


def _session_key() -> tuple:
    """Identify session membership and isolation for a message snapshot."""
    return tuple(
        (name, session.get("id"), bool(session.get("isolated")))
        for name, session in R.log.board["sessions"].items()
    )


def _prepare_snapshot():
    """Capture message inputs on the loop, leaving expensive merging and sorting to a worker."""
    now = time.time()
    log, home = R.log, R.settings.home
    board, observed, flotilla, user = log.snapshot()
    directory = _session_key()
    key = (log, log.message_revision, home, directory, _graph_stat(home))
    cached = _live_cache
    if (
        cached
        and cached.key == key
        and (cached.next_overdue is None or now < cached.next_overdue)
    ):
        return cached
    edges = load_edges(home)
    if key[-1] is None:
        key = (*key[:-1], _graph_stat(home))
    return partial(
        _build_snapshot,
        key,
        observed.copy(),
        flotilla.copy(),
        user.copy(),
        {name: {"isolated": isolated} for name, _, isolated in directory},
        edges,
        now,
        board["closed_messages"].copy(),
        board["redelivered"].copy(),
        set(board["seen"]),
    )


async def message_snapshot() -> MessageSnapshot:
    """Read the shared snapshot, offloading cold rebuilds."""
    global _live_cache
    async with R.flotilla.message_snapshot_lock:
        while True:
            prepared = _prepare_snapshot()
            if isinstance(prepared, MessageSnapshot):
                return prepared
            directory = _session_key()
            _live_cache = await asyncio.to_thread(prepared)
            # Never mix old names with live sessions. New traffic can wait for the next poll.
            if directory == _session_key():
                return _live_cache


def items_at() -> tuple[list[dict], dict, list[list]]:
    """Read all messages synchronously with current receiver diagnostics."""
    global _live_cache
    prepared = _prepare_snapshot()
    _live_cache = prepared if isinstance(prepared, MessageSnapshot) else prepared()
    return _enrich(_live_cache.items), R.log.board, _live_cache.edges


def _enrich(items: list[dict]) -> list[dict]:
    """Resolve stuck reasons only for open messages on the requested page."""
    result = list(items)
    open_indices = [
        i for i, item in enumerate(items) if item.get("state") in ("open", "overdue")
    ]
    if open_indices:
        now_epoch = time.time()
        server = R.flotilla
        board = R.log.board
        sessions = board["sessions"]
        pending, reloading = server.pending_redeliveries.keys(), server.reloading
        names = {items[i]["to"] for i in open_indices} & sessions.keys()
        statuses = {name: server.board_status(name, sessions[name]) for name in names}
        enriched_sessions = {
            name: {
                **sessions[name],
                "model": server.settings(name, sessions[name]).get("model"),
            }
            for name in names
        }
        receivers = {**board, "sessions": enriched_sessions}
        reasons: dict[tuple[str, bool, bool], str] = {}
        for index in open_indices:
            item = items[index]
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
    return result


def _matching_rows(
    items: list[dict], session: str | None, names: tuple[str, ...] | None
) -> list[dict]:
    """Collect at most the largest requestable window for a filter."""
    matches = (
        item
        for item in items
        if (session is None or involves(item, session))
        and (names is None or any(involves(item, name) for name in names))
    )
    return list(islice(matches, MAX_LIMIT))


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
    snapshot = await message_snapshot()
    board = R.log.board
    items = {
        "overdue": snapshot.overdue,
        "refused": snapshot.refused,
        None: snapshot.items,
    }[state]
    names = None
    if workspace is not None:
        if workspace not in board["workspaces"]:
            raise HTTPException(404, f"unknown workspace {workspace}")
        held = board["workspaces"][workspace]["sessions"]
        names = tuple(
            name for name, each in board["sessions"].items() if each["id"] in held
        )
    if session is not None or names is not None:
        key = state, session, names
        if key not in snapshot.filtered:
            snapshot.filtered[key] = await asyncio.to_thread(
                _matching_rows, items, session, names
            )
            if len(snapshot.filtered) > CURSORS:
                snapshot.filtered.popitem(last=False)
        items = snapshot.filtered[key]
    items = _enrich(items[: max(0, min(limit, MAX_LIMIT))])
    if after is None:
        return items
    prints = await asyncio.to_thread(_fingerprints, items, snapshot.fingerprints)
    return changed_since(items, after, prints)


def _fingerprints(items: list[dict], cache: dict[int, str]) -> list[str]:
    """Reuse fingerprints only for immutable rows owned by the snapshot."""
    prints = []
    for item in items:
        fingerprint = cache.get(id(item))
        if fingerprint is None:
            fingerprint = hashlib.sha1(
                json.dumps(item, sort_keys=True).encode()
            ).hexdigest()
            if item.get("state") not in ("open", "overdue"):
                cache[id(item)] = fingerprint
        prints.append(fingerprint)
    return prints


def changed_since(items: list[dict], after: str, prints: list[str]) -> dict:
    """Return the items absent from the previous cursor, preserving multiplicity."""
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
    snapshot = await message_snapshot()
    sessions = {
        name: {"running": session["running"], "isolated": session.get("isolated")}
        for name, session in R.log.board["sessions"].items()
    }
    # A moving cutoff changes no traffic until it passes a message.
    between = snapshot.between
    boundary = (
        len(between)
        if since_epoch is None
        else bisect_right(between, -since_epoch, key=lambda row: -epoch(row["sent"]))
    )
    key = agents, boundary, tuple((name, s["running"]) for name, s in sessions.items())
    if key in snapshot.graphs:
        return snapshot.graphs[key]
    edges = snapshot.edges
    result = await asyncio.to_thread(
        graph, between, sessions, agents == 1, since_epoch=since_epoch
    )
    for edge in result["edges"]:
        edge["allowed"] = allows(edges, sessions, edge["from"], edge["to"])
    result["graph"] = expand(edges, sessions)
    snapshot.graphs[key] = result
    if len(snapshot.graphs) > 8:
        snapshot.graphs.popitem(last=False)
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
