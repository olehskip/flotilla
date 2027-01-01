"""Prompt-cache warmth calculation, Cold-Cache Guard holding, and coalesced wakeup flushing."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal

from flotilla.coordination.alert_types import HOLDABLE_ALERT_KINDS
from flotilla.lifecycle import lifecycle_policy as _policy
from flotilla.telemetry.alarm_base import AlertLifecycle

if TYPE_CHECKING:
    from flotilla.server import Server

DEFAULT_MIN_TOKENS: int = 50_000
DEFAULT_IDLE_SECONDS: int = 300
MIN_IDLE_SECONDS: int = 1
MAX_IDLE_SECONDS: int = 86_400
EXTENDED_CACHE_TTL_SECONDS: int = 3_600
PREVIEW_CHARS: int = 120


def _driver_ttl(session: dict) -> int | None:
    driver_name = session.get("driver")
    if not driver_name:
        return None
    from flotilla.drivers import DRIVERS

    cls = DRIVERS.get(driver_name)
    return cls.PROMPT_CACHE_TTL_SECONDS if cls is not None else None


def _context_used(server: "Server", name: str) -> int | None:
    ctx = server.context(name)
    used = ctx.get("used") if isinstance(ctx, dict) else None
    return (
        int(used)
        if isinstance(used, (int, float)) and not isinstance(used, bool)
        else None
    )


@contextmanager
def defer_flush(server: "Server", stable_id: str) -> Iterator[None]:
    """Prevent nested delivery from recursively flushing the same session."""
    already = stable_id in server.flushing_wakeups
    if not already:
        server.flushing_wakeups.add(stable_id)
    try:
        yield
    finally:
        if not already:
            server.flushing_wakeups.discard(stable_id)


def is_urgent_push_meta(meta: dict) -> bool:
    if "from" in meta:
        return True
    kind = meta.get("kind")
    if not isinstance(kind, str) or not kind:
        return True
    parts = [part.strip() for part in kind.split(",") if part.strip()]
    return not parts or any(not is_holdable_alert_kind(part) for part in parts)


def effective_enabled(board: dict, session: dict) -> bool:
    return _policy.enabled(board, session, "cold_cache_guard", optional=True)


def effective_thresholds(board: dict) -> tuple[int, int]:
    settings = board.get("settings", {})
    min_tokens = settings.get("cold_cache_min_tokens", DEFAULT_MIN_TOKENS)
    idle_seconds = settings.get("cold_cache_idle_seconds", DEFAULT_IDLE_SECONDS)
    return int(min_tokens), int(idle_seconds)


def is_holdable_alert_kind(kind: str | None) -> bool:
    return isinstance(kind, str) and kind in HOLDABLE_ALERT_KINDS


def is_holdable_peer(envelope: dict) -> bool:
    kind = envelope.get("kind")
    return kind == "ack" or (kind == "info" and envelope.get("reply_required") is False)


def preview_text(text: str, limit: int = PREVIEW_CHARS) -> str:
    collapsed = " ".join((text or "").split())
    if limit <= 0:
        return ""
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def compute_warmth(
    idle_seconds: float,
    ttl_seconds: int,
    *,
    ttl_source: Literal["default", "1h"] = "default",
) -> dict:
    idle = max(0, int(idle_seconds))
    remaining = max(0, ttl_seconds - idle)
    return {
        "state": "warm" if idle < ttl_seconds else "cold",
        "idle_seconds": idle,
        "ttl_seconds": ttl_seconds,
        "remaining_seconds": remaining,
        "ttl_source": ttl_source,
    }


def _busy(link):
    return link is not None and (
        getattr(link, "busy", False)
        or getattr(link, "phase", "idle") != "idle"
        or bool(getattr(link, "questions", None))
    )


def cache_warmth(
    server: "Server",
    name: str,
    session: dict,
    now_monotonic: float | None = None,
    now_epoch: float | None = None,
) -> dict | None:
    """Use the most recent known turn end, falling back to runner idle time when context is known."""
    from flotilla.sdk import is_sdk

    if not is_sdk(session) or not session.get("running"):
        return None
    base_ttl = _driver_ttl(session)
    if base_ttl is None:
        return None

    now_mono = time.monotonic() if now_monotonic is None else now_monotonic
    now_ep = time.time() if now_epoch is None else now_epoch

    session_id = server.log.session_ids.get(name)
    transcripts = server.transcripts.get(session_id) if session_id else None
    main_usage = (
        transcripts.main.usage
        if transcripts is not None and transcripts.main is not None
        else None
    )
    extended = (
        getattr(main_usage, "last_cache_ttl_seconds", None)
        == EXTENDED_CACHE_TTL_SECONDS
    )
    ttl_seconds = EXTENDED_CACHE_TTL_SECONDS if extended else base_ttl
    ttl_source: Literal["default", "1h"] = "1h" if extended else "default"
    link = server.link(name)
    if _busy(link):
        return compute_warmth(0, ttl_seconds, ttl_source=ttl_source)

    candidates: list[float] = []
    last_assistant_ms = getattr(main_usage, "last_assistant_ms", None)
    if last_assistant_ms is not None:
        candidates.append(max(0.0, now_ep - last_assistant_ms / 1000.0))
    last_turn_end = getattr(link, "last_turn_end_mono", None)
    if last_turn_end is not None:
        candidates.append(max(0.0, now_mono - last_turn_end))

    idle_since = getattr(link, "idle_since", None)
    if candidates:
        idle = min(candidates)
    elif (
        link is not None and idle_since is not None and server.context(name) is not None
    ):
        idle = max(0.0, now_mono - idle_since)
    else:
        return None

    return compute_warmth(idle, ttl_seconds, ttl_source=ttl_source)


def _evaluate(
    server: "Server",
    name: str,
    session: dict,
    now_monotonic: float | None = None,
    now_epoch: float | None = None,
    *,
    include_held: bool = True,
) -> tuple[dict, bool]:
    from flotilla.sdk import is_sdk

    board = server.log.board
    enabled = effective_enabled(board, session)
    min_tokens, base_idle_threshold = effective_thresholds(board)
    context_used = _context_used(server, name)

    warmth = cache_warmth(server, name, session, now_monotonic, now_epoch)
    effective_idle_threshold = base_idle_threshold
    if warmth is not None and warmth["ttl_source"] == "1h":
        effective_idle_threshold = max(base_idle_threshold, EXTENDED_CACHE_TTL_SECONDS)
    idle_seconds = warmth["idle_seconds"] if warmth is not None else None

    def make(holding: bool, reason: str) -> tuple[dict, bool]:
        items = (
            held_wakeups(server, name, session) if (holding and include_held) else []
        )
        return {
            "enabled": enabled,
            "holding": holding,
            "reason": reason,
            "min_tokens": min_tokens,
            "idle_threshold_seconds": effective_idle_threshold,
            "context_used": context_used,
            "idle_seconds": idle_seconds,
            "held_count": len(items),
            "held_wakeups": items,
        }, holding

    if not is_sdk(session):
        return make(False, "not_sdk")
    if not session.get("running"):
        return make(False, "not_running")
    if not enabled:
        return make(False, "disabled")
    if _driver_ttl(session) is None:
        return make(False, "no_prompt_cache")
    if _busy(server.link(name)):
        return make(False, "busy")
    if warmth is None:
        return make(False, "idle_unknown")
    if warmth["idle_seconds"] < effective_idle_threshold:
        return make(False, "warm")
    if context_used is None:
        return make(False, "context_unknown")
    if context_used < min_tokens:
        return make(False, "below_min_tokens")
    return make(True, "cold_high_context")


def status(
    server: "Server",
    name: str,
    session: dict,
    now_monotonic: float | None = None,
    now_epoch: float | None = None,
) -> dict:
    return _evaluate(
        server, name, session, now_monotonic, now_epoch, include_held=True
    )[0]


def should_hold(
    server: "Server",
    name: str,
    session: dict | None = None,
    now_monotonic: float | None = None,
    now_epoch: float | None = None,
) -> bool:
    if session is None:
        session = server.log.board["sessions"].get(name)
    return (
        session is not None
        and _evaluate(
            server, name, session, now_monotonic, now_epoch, include_held=False
        )[1]
    )


def suppresses_sleep_wake(server: "Server", name: str, session: dict) -> bool:
    """Sleeping sessions have no live idle clock, so only the token threshold applies."""
    from flotilla.sdk import is_sdk

    if not is_sdk(session) or _driver_ttl(session) is None:
        return False
    board = server.log.board
    if not effective_enabled(board, session):
        return False
    min_tokens, _ = effective_thresholds(board)
    context_used = _context_used(server, name)
    return context_used is not None and context_used >= min_tokens


def holdable_queue(board, queue):
    """Keep an ordered backlog cold only until one item warrants a wake."""
    return all(
        ("peer" in item and is_holdable_peer(board["peer_queue"][item["peer"]]))
        or ("alert" in item and is_holdable_alert_kind(item["alert"]["kind"]))
        for item in queue["items"]
    )


def held_wakeups(server: "Server", name: str, session: dict) -> list[dict]:
    from flotilla.coordination.say import session_peer_queue

    stable_id = session["id"]
    _, alerts, _ = _held_alerts(server, stable_id)
    items = [_preview("alert", alert, alert.get("meta")) for alert in alerts]
    for envelope in session_peer_queue(server, stable_id):
        if is_holdable_peer(envelope):
            items.append(_preview("peer", envelope, envelope))
    board = server.log.board
    queue = board["draft_wait"].get(stable_id)
    if queue and queue.get("cold_cache"):
        for item in queue["items"]:
            if "peer" in item:
                peer = board["peer_queue"][item["peer"]]
                if is_holdable_peer(peer):
                    items.append(_preview("peer", peer, peer))
            elif "alert" in item:
                alert = item["alert"]
                if is_holdable_alert_kind(alert.get("kind")):
                    items.append(_preview("alert", alert, alert.get("meta")))
    return items


def _preview(category, item, meta):
    """Render a held alert or peer message using the envelope's identity."""
    meta = meta if isinstance(meta, dict) else {}
    text = item.get("text") or ""
    if category == "peer" and item["kind"] == "ack" and not text.strip():
        preview = f"ack {item['re']}" if item.get("re") else "ack"
    else:
        preview = preview_text(text)
    return {
        "category": category,
        "kind": item["kind"],
        "preview": preview,
        "from": meta.get("from"),
        "id": meta.get("id"),
        "ts": item.get("ts"),
    }


def _held_alerts(server, stable_id):
    """Show only the newest ping per job, but acknowledge all after delivery."""
    from flotilla.telemetry.remote_processes import PING_KIND, ping_text

    queued = [
        a
        for a in server.pending_alerts
        if a.get("to") == stable_id and is_holdable_alert_kind(a.get("kind"))
    ]
    ping_ids = []
    newest = {}
    for ping_id, ping in server.log.board["process_pings"].items():
        if ping.get("session") == stable_id and ping.get("notified_ts") is None:
            ping_ids.append(ping_id)
            newest.pop(ping["key"], None)
            newest[ping["key"]] = {**ping, "id": ping_id}
    alerts = queued.copy()
    for ping in newest.values():
        alerts.append(
            {
                "kind": PING_KIND,
                "text": ping_text(ping),
                "meta": {"id": ping["id"]},
                "ts": ping.get("ts"),
            }
        )
    return queued, alerts, ping_ids


async def flush_held(server: "Server", name: str) -> dict:
    from flotilla.coordination.board_alerts import push_alerts
    from flotilla.coordination.say import deliver_peer, session_peer_queue

    session = server.log.board["sessions"].get(name)
    if session is None or session["id"] in server.flushing_wakeups:
        return {"flushed": 0, "alerts": 0, "peers": 0}

    stable_id = session["id"]
    alerts_flushed = peers_flushed = 0
    with defer_flush(server, stable_id):
        queued, alerts, ping_ids = _held_alerts(server, stable_id)
        if alerts:
            accepted = await push_alerts(server, name, queued, alerts, coalesced=True)
            if accepted is None:
                return {"flushed": 0, "alerts": 0, "peers": 0}
            kind, text = accepted
            if queued:
                server.alerts_sent[stable_id] = time.monotonic()
            target_name = server.log.name_of(stable_id) or name
            events = [AlertLifecycle(server, kind).peer_event(target_name, text)]
            if ping_ids:
                events.append({"type": "process_ping_notified", "ids": ping_ids})
            server.log.append_many(events)
            alerts_flushed = len(alerts)

        for envelope in session_peer_queue(server, stable_id):
            if not is_holdable_peer(envelope):
                continue
            if envelope["id"] not in server.log.board["peer_queue"]:
                continue
            if not await deliver_peer(server, envelope):
                break
            peers_flushed += 1

        queue = server.log.board["draft_wait"].get(stable_id)
        if queue and queue.get("cold_cache"):
            from flotilla.coordination import draft_wait

            pending = queue["items"].copy()
            await draft_wait.release(server, name, session)
            for item in pending[: len(pending) - len(queue["items"])]:
                alerts_flushed += "alert" in item
                peers_flushed += "peer" in item

    return {
        "flushed": alerts_flushed + peers_flushed,
        "alerts": alerts_flushed,
        "peers": peers_flushed,
    }


async def flush_request(server: "Server", name: str) -> dict:
    from flotilla import control
    from flotilla.lifecycle.auto_hibernate import is_sleeping
    from flotilla.sdk import is_sdk
    from flotilla.telemetry.provider_incidents import holding as provider_holding
    from flotilla.usage.usage_pause import pause_of

    async with server.lock:
        session = control.known_session(server, name)
        if not is_sdk(session):
            raise control.Refused(f"{name}: Cold-Cache Guard needs a runner session")
        items = held_wakeups(server, name, session)
        if not items:
            return {"ok": True, "flushed": 0, "alerts": 0, "peers": 0}
        stable_id = session["id"]
        if is_sleeping(session):
            raise control.Refused(f"{name} is sleeping")
        if not session.get("running"):
            raise control.Refused(f"{name} is not running")
        if name in server.busy:
            raise control.Refused(f"{name} is busy with a {server.busy[name]}")
        if name in server.reloading:
            raise control.Refused(f"{name} is reloading")
        if name in server.compact_pending:
            raise control.Refused(f"{name} is busy with a compact")
        from flotilla.lifecycle.lifecycle_policy import pending_action

        if action := pending_action(server, stable_id):
            detail = (
                "is switching agents"
                if action == "switch-agent"
                else f"is busy with a {action}"
            )
            raise control.Refused(f"{name} {detail}")
        if stable_id in server.wake_tasks:
            raise control.Refused(f"{name} is waking")
        if provider_holding(server, session):
            raise control.Refused(f"{name} is held for a provider incident")
        if pause_of(session):
            raise control.Refused(f"{name} is paused for usage")
        if server.link(name) is None:
            server.wake_link(name)
            raise control.Refused(f"the runner of {name} is not reachable")
        result = await flush_held(server, name)
        if result["flushed"] == 0:
            raise control.Refused(f"the runner of {name} is not reachable")
        return {"ok": True, **result}
