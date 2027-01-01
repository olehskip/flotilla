"""Schedule and deliver durable serve-owned watches."""

import asyncio
import hashlib
import logging
import math
import secrets
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flotilla.telemetry.alarm_base import AlertLifecycle

if TYPE_CHECKING:
    from flotilla.server import Server

logger = logging.getLogger(__name__)
EVENTS = frozenset(
    f"watch_{event}"
    for event in ("created", "observed", "result", "canceled", "notified")
)
INTERVALS = {
    "timer": None,
    "run": 1,
    "process": 1,
    "log": 2,
    "file": 2,
    "git": 5,
    "gitlab": 30,
    "slack": 60,
    "session": 1,
    "webhook": None,
    "probe": 30,
}
KINDS = tuple(INTERVALS)
ACTIVE_PER_SESSION = 20
ACTIVE_TOTAL = 200
CHECK_SLOTS = 12
POLL_SECONDS = 0.25


class InvalidWatch(ValueError):
    """Reject an invalid watch definition."""


class UnavailableWatch(ValueError):
    """Reject a watch whose target cannot be used."""


class UnknownWatch(LookupError):
    """Reject a watch ID or session outside the caller's scope."""


class RetryCheck(Exception):
    """Keep waiting after a temporary observation failure."""

    def __init__(self, cursor: dict | None = None):
        """Carry a reset cursor when a failed sample breaks continuity."""
        self.cursor = cursor


def timestamp(seconds: float) -> str:
    """Format a watch time in the event log's UTC notation."""
    moment = datetime.fromtimestamp(seconds, UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def numeric(value: object, low: float, high: float, *, inclusive: bool = True) -> bool:
    """Check a bounded real number, excluding booleans and non-finite values."""
    return (
        type(value) in (int, float)
        and (low <= value if inclusive else low < value)
        and value <= high
    )


def apply(board: dict, event: dict) -> None:
    """Fold a watcher event into the board."""
    rows = board["watches"]
    kind = event["type"]
    watch_id = event["id"]
    if kind == "watch_created":
        from flotilla.log import _pick

        rows[watch_id] = _pick(
            event, "id owner kind created deadline max_fires params target cursor"
        )
        rows[watch_id].update(
            hook_digest=event.get("hook_digest"),
            state="active",
            fires=0,
            occurrences=0,
            pending={},
        )
        return
    row = rows.get(watch_id)
    if row is None:
        return
    if kind == "watch_notified":
        row["pending"].pop(event["occurrence"], None)
        prune(board, row["owner"])
        return
    if row["state"] != "active":
        return
    if kind == "watch_observed":
        row["cursor"] = event["cursor"]
        if "next_probe_at" in event:
            row["next_probe_at"] = event["next_probe_at"]
    elif kind == "watch_canceled":
        row["state"] = "canceled"
    elif kind == "watch_result":
        occurrence = event["occurrence"]
        if occurrence <= row["occurrences"]:
            return
        state = event["state"]
        row.update(occurrences=occurrence, cursor=event["cursor"])
        row["pending"][occurrence] = {
            "state": state,
            "text": event["text"],
            "ts": event["ts"],
        }
        if state == "matched":
            row["fires"] += 1
        if state != "matched" or row["fires"] == row["max_fires"]:
            row["state"] = state
    if row["state"] != "active":
        row["ended"] = event["ts"]
        prune(board, row["owner"])


def recent_terminal(rows: dict, owner: str | None = None) -> list[str]:
    """Keep 20 completions per owner, preferring newer registrations on ties."""
    groups = defaultdict(list)
    for row in reversed(rows.values()):
        if row["state"] != "active" and (owner is None or row["owner"] == owner):
            groups[row["owner"]].append(row)
    return [
        row["id"]
        for group in groups.values()
        for row in sorted(group, key=lambda row: row["ended"], reverse=True)[:20]
    ]


def prune(board: dict, owner: str) -> None:
    """Keep recent terminal rows and every undelivered notice."""
    rows = board["watches"]
    recent = set(recent_terminal(rows, owner))
    for watch_id, row in list(rows.items()):
        if (
            row["owner"] == owner
            and row["state"] != "active"
            and not row["pending"]
            and watch_id not in recent
        ):
            del rows[watch_id]


def forget_owner(board: dict, owner: str) -> None:
    """Discard a departed owner's watches and delivery backlog."""
    for watch_id, row in list(board["watches"].items()):
        if row["owner"] == owner:
            del board["watches"][watch_id]


def cancel_on_input(board: dict, event: dict) -> None:
    """Cancel applicable timers when the user send enters the durable queue."""
    for row in list(board["watches"].values()):
        if (
            row["owner"] == event["to"]
            and row["state"] == "active"
            and row["kind"] == "timer"
            and row["params"].get("cancel_on_input")
        ):
            row.update(state="canceled", ended=event["ts"])
    if board["watches"]:
        prune(board, event["to"])


def _hook_digest(token: str) -> str:
    """Return a verifier for the random callback bearer."""
    return hashlib.sha256(token.encode()).hexdigest()


class WatchEngine:
    """Own scheduling, state transitions and notice retries for one serve."""

    def __init__(self, server: "Server"):
        """Take the replayed state and prepare transient scheduling state."""
        self.server = server
        self.checks: dict[str, asyncio.Task] = {}
        self.due: dict[str, float] = {}
        self.deliveries: dict[str, asyncio.Task] = {}
        self.sending: set[tuple[str, int]] = set()
        self.setup_slots = asyncio.Semaphore(CHECK_SLOTS)
        self.blocking_slots = asyncio.Semaphore(CHECK_SLOTS)

    async def blocking[T](self, call: Callable[..., T], *args, **kwargs) -> T:
        """Bound running synchronous reads even when their caller times out."""
        await self.blocking_slots.acquire()
        work = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))

        def release(finished: asyncio.Task) -> None:
            """Free the slot only after the actual blocking operation completes."""
            self.blocking_slots.release()
            if not finished.cancelled():
                finished.exception()

        work.add_done_callback(release)
        return await asyncio.shield(work)

    @property
    def rows(self) -> dict:
        """Return the replayed watch rows."""
        return self.server.log.board["watches"]

    def view(self, row: dict) -> dict:
        """Return a watch without its cursor or callback verifier."""
        from flotilla.log import _pick

        params = dict(row["params"])
        if row["kind"] == "session":
            params["peer"] = (
                self.server.log.name_of(row["target"]["peer"]) or params["peer"]
            )
        return {
            **_pick(row, "id kind state fires max_fires"),
            "session": self.server.log.name_of(row["owner"]),
            "created_at": timestamp(row["created"]),
            "deadline": timestamp(row["deadline"]),
            "params": params,
        }

    def list(self, owner: str | None = None) -> list[dict]:
        """List active watches and up to 20 recent terminal results per owner."""
        rows = self.rows
        recent = set(recent_terminal(rows, owner))
        return [
            self.view(row)
            for row in reversed(rows.values())
            if (owner is None or row["owner"] == owner)
            and (row["state"] == "active" or row["id"] in recent)
        ]

    async def create(self, owner: str, definition: dict) -> dict:
        """Validate and baseline a watch before publishing it."""
        from flotilla.telemetry.watch_checks import prepare, validate

        allowed = {"kind", "params", "max_minutes", "max_fires"}
        if not isinstance(definition, dict) or definition.keys() - allowed:
            raise InvalidWatch("unknown watch fields")
        kind = definition.get("kind")
        minutes = definition.get("max_minutes")
        max_fires = definition.get("max_fires", 1)
        if kind not in KINDS:
            raise InvalidWatch("unknown watch kind")
        if type(max_fires) is not int or not 1 <= max_fires <= 100:
            raise InvalidWatch("max_fires must be an integer from 1 through 100")
        if kind == "webhook" and max_fires != 1:
            raise InvalidWatch("webhook watches fire once")
        if not isinstance(definition.get("params"), dict):
            raise InvalidWatch("params must be an object")
        one_shot_timer = (
            kind == "timer"
            and max_fires == 1
            and "interval_seconds" not in definition["params"]
        )
        if minutes is None:
            if not one_shot_timer:
                raise InvalidWatch("max_minutes must be greater than 0 and at most 1440")
        elif not numeric(minutes, 0, 1440, inclusive=False):
            raise InvalidWatch("max_minutes must be greater than 0 and at most 1440")
        try:
            params = validate(kind, definition["params"])
        except InvalidWatch as error:
            raise UnavailableWatch(str(error)) from None
        created = time.time()
        if minutes is None:
            if "delay_minutes" in params:
                wait_seconds = params["delay_minutes"] * 60
            elif "delay_seconds" in params:
                wait_seconds = params["delay_seconds"]
            else:
                wait_seconds = max(
                    0.0, datetime.fromisoformat(params["at"]).timestamp() - created
                )
            if wait_seconds > 1439 * 60:
                raise InvalidWatch(
                    "timer target must be at most 1439 minutes when max_minutes is omitted"
                )
            minutes = (wait_seconds / 60.0) + 1.0
        self._check_limit(owner)
        try:
            async with asyncio.timeout(5), self.setup_slots:
                target, cursor = await prepare(
                    self.server, owner, kind, params, created
                )
        except TimeoutError:
            raise UnavailableWatch("watch setup timed out") from None
        async with self.server.lock:
            self._check_limit(owner)
            watch_id = "w" + secrets.token_hex(10)
            event = {
                "type": "watch_created",
                "id": watch_id,
                "owner": owner,
                "kind": kind,
                "created": created,
                "deadline": created + minutes * 60,
                "max_fires": max_fires,
                "params": params,
                "target": target,
                "cursor": cursor,
            }
            token = None
            if kind == "webhook":
                token = secrets.token_urlsafe(32)
                event["hook_digest"] = _hook_digest(token)
            self.server.log.append(event)
            result = self.view(self.rows[watch_id])
            if token is not None:
                result["hook"] = {
                    "path": f"/api/watches/{watch_id}/hook",
                    "token": token,
                }
            return result

    def _check_limit(self, owner: str) -> None:
        """Apply registration limits before setup and again before commit."""
        if self.server.log.name_of(owner) is None:
            raise UnknownWatch("unknown session")
        active = [row for row in self.rows.values() if row["state"] == "active"]
        if (
            len(active) >= ACTIVE_TOTAL
            or sum(row["owner"] == owner for row in active) >= ACTIVE_PER_SESSION
        ):
            raise UnavailableWatch("too many active watches")

    def cancel(self, watch_id: str, owner: str | None = None) -> dict:
        """Cancel an active watch with the caller holding the serve lock."""
        row = self.rows.get(watch_id) if isinstance(watch_id, str) else None
        if row is None or (owner is not None and row["owner"] != owner):
            raise UnknownWatch("unknown watch")
        if row["state"] == "active":
            self.server.log.append({"type": "watch_canceled", "id": watch_id})
            self._cancel_check(watch_id)
        return self.view(row)

    def _cancel_check(self, watch_id):
        if task := self.checks.get(watch_id):
            task.cancel()

    def hook(self, watch_id: str, token: str) -> None:
        """Consume a matching one-shot bearer with the caller holding the lock."""
        row = self.rows.get(watch_id)
        if (
            row is None
            or row["kind"] != "webhook"
            or row["state"] != "active"
            or time.time() >= row["deadline"]
            or not token
            or len(token) > 128
            or not secrets.compare_digest(_hook_digest(token), row["hook_digest"])
        ):
            raise UnknownWatch("unknown watch")
        self.finish(row, "matched", row["cursor"])

    def finish(
        self, row: dict, state: str, cursor: dict, reason: str | None = None
    ) -> None:
        """Persist a result and its pending notice in one event."""
        from flotilla.coordination import draft_wait

        text = f"{row['kind']} watch {row['id']} {state}."
        if reason:
            text += f" {reason}"
        owner = row["owner"]
        name = self.server.log.name_of(owner)
        occurrence = row["occurrences"] + 1
        events = [
            {
                "type": "watch_result",
                "id": row["id"],
                "cursor": cursor,
                "state": state,
                "occurrence": occurrence,
                "text": text,
            }
        ]
        if name is not None and draft_wait.protects(self.server, name):
            events.append(
                draft_wait.hold(owner, watch=row["id"], occurrence=occurrence)
            )
        self.server.log.append_many(events)

    def turn_finished(self, peer: str, finished: float) -> None:
        """Record a peer turn while its transition is visible on the runner link."""
        from flotilla.log import _session_entry
        from flotilla.telemetry.watch_checks import allowed_peer

        name, session = _session_entry(self.server.log.board, peer)
        idle = session is not None and self.server.board_status(name, session) == "idle"
        for row in list(self.rows.values()):
            if (
                row["kind"] == "session"
                and (row["params"]["event"] == "turn_finished" or idle)
                and row["state"] == "active"
                and row["target"]["peer"] == peer
                and row["created"] <= finished < row["deadline"]
                and finished > row["cursor"].get("finished", 0)
                and time.time() < row["deadline"]
                and allowed_peer(self.server, row["owner"], peer)
            ):
                self.finish(row, "matched", {"finished": finished})

    def _timer(self, row: dict, now: float) -> None:
        """Fire a due timer and coalesce elapsed recurrence intervals."""
        due = row["cursor"]["due"]
        if now < due:
            return
        interval = row["params"].get("interval_seconds")
        cursor = dict(row["cursor"])
        if interval:
            cursor["due"] = due + (math.floor((now - due) / interval) + 1) * interval
        else:
            cursor["due"] = row["deadline"]
        self.finish(row, "matched", cursor)

    async def run(self) -> None:
        """Schedule independent checks and per-owner deliveries until shutdown."""
        try:
            while True:
                try:
                    self.tick()
                except Exception:
                    logger.exception("watch scheduler failed")
                await asyncio.sleep(POLL_SECONDS)
        finally:
            pending = [*self.checks.values(), *self.deliveries.values()]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def tick(self) -> None:
        """Expire watches, fire timers and allocate worker slots to due checks."""
        now = time.time()
        for watch_id in self.due.keys() - self.rows.keys():
            del self.due[watch_id]
        ready = []
        for watch_id, row in list(self.rows.items()):
            if row["state"] != "active":
                self.due.pop(watch_id, None)
                continue
            if now >= row["deadline"]:
                self.finish(row, "expired", row["cursor"])
                self._cancel_check(watch_id)
            elif row["kind"] == "timer":
                self._timer(row, now)
            elif (
                INTERVALS.get(row["kind"], 1) is not None
                and watch_id not in self.checks
            ):
                due = self.due.get(watch_id, row.get("next_probe_at", 0))
                if due <= now:
                    ready.append((due, watch_id, row))
        for _, watch_id, row in sorted(ready)[: max(0, CHECK_SLOTS - len(self.checks))]:
            self.checks[watch_id] = asyncio.create_task(self._check(row))
        for row in self.rows.values():
            owner = row["owner"]
            notice = next(iter(row["pending"].values()), None)
            if notice and not notice.get("draft_wait") and owner not in self.deliveries:
                self.deliveries[owner] = asyncio.create_task(self._deliver(row))

    def _active(self, row):
        return self.rows.get(row["id"]) is row and row["state"] == "active"

    def _event(self, watch_id, kind, cursor, **extra):
        """Persist a check cursor together with its result or scheduling metadata."""
        self.server.log.append(
            {"type": kind, "id": watch_id, "cursor": cursor, **extra}
        )

    async def _check(self, row: dict) -> None:
        """Observe outside the serve lock, then discard a stale result."""
        from flotilla.telemetry.watch_checks import check

        watch_id = row["id"]
        try:
            if not self._active(row):
                return
            due = time.time() + INTERVALS.get(row["kind"], 1)
            self.due[watch_id] = due
            if row["kind"] == "probe":
                self._event(
                    watch_id, "watch_observed", row["cursor"], next_probe_at=due
                )
            original_cursor = cursor = row["cursor"]
            state = reason = None
            try:
                async with asyncio.timeout(5):
                    matched, cursor, reason = await check(self.server, row)
                if matched:
                    state = "matched"
            except RetryCheck as retry:
                if retry.cursor is not None:
                    cursor = retry.cursor
            except TimeoutError:
                if row["kind"] == "probe":
                    state, reason = "failed", "Probe timed out."
            except UnavailableWatch as error:
                state, reason = "failed", str(error)
            except Exception:  # noqa: BLE001 - Keep provider exception data out of logs.
                logger.warning("unexpected checker error for watch %s", watch_id)
                state, reason = "failed", "The check failed."
            async with self.server.lock:
                if not self._active(row) or row["cursor"] is not original_cursor:
                    return
                if time.time() >= row["deadline"]:
                    self.finish(row, "expired", original_cursor)
                elif state:
                    self.finish(row, state, cursor, reason)
                elif cursor != original_cursor:
                    self._event(watch_id, "watch_observed", cursor)
        finally:
            self.checks.pop(watch_id, None)

    async def _deliver(self, row: dict) -> None:
        """Retry the oldest pending notice for one owner using runner delivery."""
        from flotilla.lifecycle.auto_hibernate import ensure_awake, is_sleeping
        from flotilla.log import _session_entry

        owner = row["owner"]
        try:
            name, session = _session_entry(self.server.log.board, owner)
            if name is None:
                return
            if is_sleeping(session):
                ensure_awake(self.server, name, reason="watch")
                return
            if not session["running"] or not row["pending"]:
                return
            occurrence, notice = next(iter(row["pending"].items()))
            if not notice.get("draft_wait"):
                key = (row["id"], occurrence)
                self.sending.add(key)
                try:
                    await self.push_notice(name, row, occurrence)
                finally:
                    self.sending.remove(key)
        except Exception:  # noqa: BLE001 - Keep runner exception data out of logs.
            logger.warning("watch notice delivery failed for watch %s", row["id"])
        finally:
            self.deliveries.pop(owner, None)

    async def push_notice(self, name, row, occurrence, done=None):
        """Commit a watch receipt only after runner acceptance."""
        from flotilla.usage import cold_cache

        owner = row["owner"]
        notice = row["pending"][occurrence]
        delivery = {"id": row["id"], "occurrence": occurrence}
        meta = {"kind": "watch", "state": notice["state"], **delivery}
        session = self.server.log.board["sessions"].get(name)
        should_flush = (
            not done
            and session is not None
            and owner not in self.server.flushing_wakeups
            and cold_cache.should_hold(self.server, name, session)
        )
        with cold_cache.defer_flush(self.server, owner):
            accepted = (
                await self.server.push_peer(name, notice["text"], meta)
                and row["id"] in self.rows
            )
        if accepted:
            alerts = AlertLifecycle(self.server, "watch")
            alert = alerts.peer_event(self.server.log.name_of(owner), notice["text"])
            alert.update(meta)
            events = [alert, {"type": "watch_notified", **delivery}]
            if done:
                events.append(done)
            self.server.log.append_many(events)
            if should_flush:
                await cold_cache.flush_held(self.server, name)
            return True
        return False
