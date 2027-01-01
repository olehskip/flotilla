"""Common event and delivery lifecycle for board alarms."""

from __future__ import annotations

from collections.abc import Container
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from flotilla.server import Server


class UserAlert(TypedDict):
    """Describe the folded fields shared by all user alerts."""

    id: str
    kind: str
    session: str | None
    text: str
    data: dict
    ts: str
    seen_ts: str | None
    resolved_ts: str | None


def seen_events(*alerts: UserAlert | None) -> list[dict]:
    """Build read receipts for existing unread alerts in the action's log batch."""
    return [
        {"type": "user_alert_seen", "id": alert["id"]}
        for alert in alerts
        if alert is not None and not alert.get("seen_ts")
    ]


@dataclass(frozen=True)
class AlertLifecycle:
    """Apply one kind's alert transitions without keeping a second copy of state."""

    server: Server
    kind: str
    resolution_type: str = "user_alert_resolved"

    @staticmethod
    def duplicate(key: str, *histories: Container[str]) -> bool:
        """Check both queued and persisted keys without merging their histories."""
        return any(key in history for history in histories)

    @staticmethod
    def due(now: float, since: float, delay: float) -> bool:
        """Allow delivery at the end of the hold or cooldown."""
        return now - since >= delay

    @staticmethod
    def within(now: float, since: float, ttl: float) -> bool:
        """Include the last instant of an expiry window."""
        return now - since <= ttl

    def open(self, session_id: str | None = None, **fields) -> list[UserAlert]:
        """Snapshot outstanding alerts by their session and deduplication fields."""
        return [
            alert
            for alert in self.server.log.board["user_alerts"].values()
            if alert["kind"] == self.kind
            and alert["resolved_ts"] is None
            and (session_id is None or alert["session"] == session_id)
            and all(alert["data"].get(key) == value for key, value in fields.items())
        ]

    @property
    def next_id(self) -> str:
        """Preview the next ID for a record written together with its alert."""
        return f"ua{self.server.log.made['user_alert'] + 1}"

    def trigger(
        self, session: str | None, text: str, data: dict, *, linked: dict | None = None
    ) -> str:
        """Append a user alert and any linked episode in a single transaction."""
        alert_id = self.next_id
        event = {
            "type": "user_alert",
            "id": alert_id,
            "kind": self.kind,
            "session": session,
            "text": text,
            "data": data,
        }
        if linked is None:
            self.server.log.append(event)
        else:
            self.server.log.append_many([event, linked])
        return alert_id

    def peer_event(self, name: str, text: str) -> dict:
        """Build the audit event for an accepted peer notification."""
        return {
            "type": "alert",
            "kind": self.kind,
            "to": name,
            "text": text,
            "delivery": "peer",
        }

    async def route(self, name: str, text: str, metadata: dict, receipt: dict) -> None:
        """Record both delivery and its deduplication receipt only after acceptance."""
        if await self.server.push_peer(name, text, {"kind": self.kind, **metadata}):
            self.server.log.append_many([self.peer_event(name, text), receipt])

    def resolution_event(self, alert_id: str, resolution: dict | None = None) -> dict:
        """Build a resolution for direct logging or an atomic seen batch."""
        event = {"type": self.resolution_type, "id": alert_id}
        if resolution is not None:
            event["resolution"] = resolution
        return event

    def resolve(self, alert_id: str, resolution: dict | None = None) -> None:
        """Resolve an outstanding user alert."""
        self.server.log.append(self.resolution_event(alert_id, resolution))

    async def deliver_jobs(self, event_type, render, held=()):
        """Group pending job receipts by session and coalesce repeated pings."""
        server, kind = self.server, self.kind
        from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
        from flotilla.usage import cold_cache

        pending = {}
        for key, event in server.log.board[event_type + "s"].items():
            if event["session"] and event["notified_ts"] is None and key not in held:
                pending.setdefault(event["session"], []).append({**event, "id": key})
        for sid, events in pending.items():
            name = server.log.name_of(sid)
            if name is None:
                continue
            shown = events
            if kind == "process_ping":
                session = server.log.board["sessions"][name]
                if is_sleeping(session):
                    if not cold_cache.suppresses_sleep_wake(server, name, session):
                        ensure_awake(server, name, reason=kind)
                    continue
                if cold_cache.should_hold(server, name, session):
                    continue
                # Only show the last ping for each job, in last-ping order. Acknowledge all.
                newest = {}
                for event in events:
                    newest.pop(event["key"], None)
                    newest[event["key"]] = event
                shown = newest.values()
            text = "\n".join(map(render, shown))
            await self.route(
                name,
                text,
                {},
                {
                    "type": event_type + "_notified",
                    "ids": [event["id"] for event in events],
                },
            )

    def thresholds(self, level, rules, values, config, previous, current, now):
        """Carry continuous threshold breaches across samples and apply each dwell."""
        active = set()
        pending = False
        for rule in rules:
            threshold = config[rule.setting]
            for sid, value in values[rule.reason] or ():
                if threshold is None or not rule.compare(value, threshold):
                    continue
                key = level, rule.reason, sid
                current[key] = since = previous.get(key, now)
                pending = True
                if self.due(now, since, rule.dwell):
                    active.add((rule.reason, sid))
        return active, pending
