"""Presentation entries for the board's main chat, anchored to transcript indices."""

import re
from bisect import bisect_right
from collections import defaultdict, deque
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla.log import EventLog, _pick

if TYPE_CHECKING:
    from flotilla.server import Server

LEGACY_RUN = re.compile(
    r"^Tracked run (\S+) \([^\n]*?\) (stalled|ended|failed)(?=[:.\s]|$)"
)
ALERT_FIELDS = ("occurrence", "state", "level", "status")


def instant(ts: str | None) -> float:
    """Compare ISO timestamps as instants, sorting untimed records first."""
    if not ts:
        return float("-inf")
    try:
        time = datetime.fromisoformat(ts)
    except ValueError:
        return float("-inf")
    return (time if time.tzinfo else time.replace(tzinfo=UTC)).timestamp()


def alert_field(event: dict, field: str) -> object:
    """Read an optional correlation field from an alert envelope or its data."""
    return event.get(field, event.get("data", {}).get(field))


def explicit_keys(event: dict) -> set[tuple[str, str, str | None]]:
    """Return the board ID and any producer ID for this alert occurrence."""
    occurrence = alert_field(event, "occurrence")
    occurrence = str(occurrence) if occurrence is not None else None
    ids = {event["id"]}
    if (source_id := event["data"].get("id")) is not None:
        ids.add(str(source_id))
    if (
        occurrence is not None
        and (source_id := event["data"].get(f"{event['kind']}_id")) is not None
    ):
        ids.add(str(source_id))
    return {(event["kind"], alert_id, occurrence) for alert_id in ids}


def run_signature(item: dict) -> tuple[str, str, str] | None:
    """Recognize legacy run envelopes by run ID and state in their structured header."""
    state = item.get("state") or item.get("status")
    if item.get("id") and state:
        return ("run", item["id"], state)
    if match := LEGACY_RUN.match(item["text"]):
        return ("run", *match.groups())
    return None


def _alerts(items, start, end):
    return [(i, items[i]) for i in range(start, end) if items[i]["kind"] == "alert"]


def _pair_explicit(transcripts, explicit, watches=None):
    """Reserve each matching delivery once before applying timestamp heuristics."""
    hidden, used = set(), set()
    pending = {key: iter(deliveries) for key, deliveries in explicit.items()}
    for idx, item in transcripts:
        key = (item["alert"], item.get("id"), item.get("occurrence"))
        if watches and key[0] == "watch" and key[1:] in watches:
            hidden.add(idx)
            continue
        for delivery in pending.get(key, ()):
            if delivery not in used:
                used.add(delivery)
                hidden.add(idx)
                break
    return hidden, used


def hidden_alerts(
    alerts: list[tuple[float, int, dict]],
    items: list[dict],
    start: int,
    end: int,
    watches: set[tuple[str, str]] | None = None,
) -> set[int]:
    """Pair explicit identities before matching legacy runs by timestamp."""
    if not alerts and not watches:
        return set()
    explicit, runs = defaultdict(list), defaultdict(deque)
    for ts, pos, event in alerts:
        for key in explicit_keys(event):
            explicit[key].append(pos)
        data = event["data"]
        if event["kind"] == "run" and data.get("run_id"):
            state = data.get("state") or data.get("status") or data.get("outcome")
            if state:
                runs["run", data["run_id"], state].append((ts, pos))
    transcripts = _alerts(items, start, end)
    identified = ((i, item) for i, item in transcripts if item.get("id"))
    hidden, used = _pair_explicit(identified, explicit, watches)
    for idx, item in transcripts:
        if (
            item["alert"] != "run"
            or idx in hidden
            or item.get("occurrence") is not None
        ):
            continue
        candidates = runs.get(run_signature(item))
        while candidates and candidates[0][1] in used:
            candidates.popleft()
        if candidates and candidates[0][0] <= instant(item["ts"]):
            used.add(candidates.popleft()[1])
            hidden.add(idx)
    return hidden


def hidden_resource_alerts(
    log: EventLog, owner: str, alerts: dict[str, dict], items: list[dict]
) -> set[int]:
    """Pair resource deliveries across all visible conversations."""
    if not alerts:
        return set()
    explicit = {
        key: (aid,) for aid, event in alerts.items() for key in explicit_keys(event)
    }
    notifications = []
    for aid, event in log.chat_resource_notifications.get(owner, {}).items():
        episode = log.board["resource_alerts"][aid]
        notifications.append(
            (instant(episode["ts"]), instant(event["ts"]), episode["level"], aid)
        )
    transcripts = [
        (i, item)
        for i, item in _alerts(items, 0, len(items))
        if item["alert"] == "resource"
    ]
    hidden, used = _pair_explicit(transcripts, explicit)
    for idx, item in transcripts:
        if item.get("id") or item.get("occurrence") is not None:
            continue
        ts, level = instant(item["ts"]), item.get("level")
        # A runner can record the prompt before or after serve logs acceptance.
        candidates = (
            n
            for n in notifications
            if n[0] <= ts and (not level or n[2] == level) and n[3] not in used
        )
        nearest = min(candidates, key=lambda n: (abs(ts - n[1]), -n[0]), default=None)
        if nearest is not None:
            used.add(nearest[3])
            if nearest[3] in alerts:
                hidden.add(idx)
    return hidden


def _segments(log, owner, name, items, events):
    dividers = (index for index, item in enumerate(items) if "from_driver" in item)
    segments = [
        (log.chat_closed_windows[owner, event["previous"]], divider)
        for event, divider in zip(log.driver_switches.get(owner, ()), dividers)
    ]
    active = (
        *log.chat_restored_windows.get(owner, ()),
        (log.chat_window_start(name), None),
    )
    segments.append((active, len(items)))
    start = 0
    for windows, end in segments:
        visible = []
        for since, until in windows:
            first = bisect_right(events, (instant(since), -1))
            stop = (
                bisect_right(events, (instant(until), -1), lo=first)
                if until
                else len(events)
            )
            visible.extend(events[first:stop])
        yield start, end, sorted(visible)
        start = end + 1


def _entry(log, peers, event, anchor):
    eid = event["id"]
    item = _pick(event, "ts id text")
    if event["type"] in ("user_alert", "watch_result"):
        watch = event["type"] == "watch_result"
        key = f"watch:{eid}:{event['occurrence']}" if watch else f"alert:{eid}"
        item.update(kind="alert", alert="watch" if watch else event["kind"])
        for field in ALERT_FIELDS:
            if (value := alert_field(event, field)) is not None:
                item[field] = str(value) if field == "occurrence" else value
    else:
        key = f"peer:{eid}"
        target = log.chat_peer_recipients.get(eid)
        item.update(
            kind="message",
            direction="out",
            to=peers.get(target, event["to"]),
            msg_kind=event["kind"],
        )
        if event.get("re"):
            item["re"] = event["re"]
    return {"key": key, "before": anchor, "item": item}


def project(
    server: "Server", name: str, items: list[dict], start: int, end: int
) -> dict:
    """Project session events into the raw index window owned by this page."""
    log = server.log
    owner = log.board["sessions"][name]["id"]
    timeline = []
    page = {"timeline": timeline, "timeline_hidden": [], "timeline_from": start}
    if not (source := log.chat_events.get(owner)):
        return page
    events = sorted((instant(event["ts"]), pos, event) for pos, event in source)
    peers = {session["id"]: peer for peer, session in log.board["sessions"].items()}
    segments = list(_segments(log, owner, name, items, events))
    watches, resources = set(), {}
    for _, _, visible in segments:
        for _, _, event in visible:
            if event["type"] == "watch_result":
                watches.add((event["id"], str(event["occurrence"])))
            elif event["type"] == "user_alert" and event["kind"] == "resource":
                resources[event["id"]] = event

    hidden = hidden_resource_alerts(log, owner, resources, items)
    included = set()
    for raw_start, raw_end, visible in segments:
        if raw_end >= start and raw_start <= end:
            alerts = [
                entry
                for entry in visible
                if entry[2]["type"] == "user_alert" and entry[2]["kind"] != "resource"
            ]
            hidden.update(hidden_alerts(alerts, items, raw_start, raw_end, watches))
            anchor = raw_start
            for ts, pos, event in visible:
                if pos in included:
                    continue
                while anchor < raw_end and instant(items[anchor].get("ts")) <= ts:
                    anchor += 1
                if anchor > end or (anchor == end and end < len(items)):
                    break
                if anchor >= start:
                    timeline.append(_entry(log, peers, event, anchor))
        included.update(pos for _, pos, _ in visible)
    page["timeline_hidden"] = sorted(idx for idx in hidden if start <= idx < end)
    return page
