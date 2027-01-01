"""Turn existing process samples into resource episodes and bounded notifications."""

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape
from operator import gt as _above
from operator import lt as _below
from typing import TYPE_CHECKING

from flotilla.coordination.alerts import AlertMonitor
from flotilla.log import _pick
from flotilla.sdk import epoch_ts
from flotilla.telemetry import host_telemetry as telemetry
from flotilla.telemetry.alarm_base import AlertLifecycle
from flotilla.telemetry.processes import format_bytes

if TYPE_CHECKING:
    from flotilla.server import Server


GIB = 1024**3
SWAP_WINDOW, CLEAR_SECONDS = 300, 120
MIN_SHARE, MAX_CONTRIBUTORS, MAX_JOBS = 0.1, 3, 3
LEVELS = ("warning", "critical")
REASONS = {
    "memory": "low available memory",
    "swap": "swap growing",
    "load": "high load",
    "rss": "high session RSS",
    "cpu": "high session CPU",
}


@dataclass(frozen=True)
class ResourceRule:
    """Specify the threshold and continuous dwell for one pressure signal."""

    reason: str
    setting: str
    compare: Callable[[float, float], bool]
    dwell: float


_BY_LEVEL = {
    "warning": [
        ResourceRule("memory", "resource_warn_mem_pct", _below, 60),
        ResourceRule("swap", "resource_warn_swap_gib", _above, 60),
        ResourceRule("load", "resource_warn_load", _above, 60),
        ResourceRule("rss", "resource_warn_rss_pct", _above, 60),
        ResourceRule("cpu", "resource_warn_cpu_pct", _above, 180),
    ],
    "critical": [
        ResourceRule("memory", "resource_critical_mem_pct", _below, 30),
        ResourceRule("swap", "resource_critical_swap_gib", _above, 30),
        ResourceRule("load", "resource_critical_load", _above, 30),
    ],
}
_SESSION = {"rss", "cpu"}


parse_pressure = telemetry.parse_pressure
host_resources = telemetry.host_resources


@dataclass
class HostWindow:
    last: float | None = None
    attributed: bool = False
    deadline: float = 0
    swap: deque[tuple[float, int]] = field(default_factory=deque)
    since: dict[tuple[str, str, str | None], float] = field(default_factory=dict)
    clear: dict[str, float] = field(default_factory=dict)

    def _reset(self):
        for history in (self.since, self.clear, self.swap):
            history.clear()

    def _observe(self, now, interval, attributed, stats):
        """Accept increasing timestamps and one attribution upgrade per sample."""
        same = now == self.last
        if self.last is not None and (
            now < self.last or (same and (not attributed or self.attributed))
        ):
            return False
        self.last, self.attributed = now, attributed
        if not same:
            self.deadline = time.monotonic() + interval * 1.5
        used = stats["swap_used"]
        if used is None:
            self.swap.clear()
        elif not same:
            self.swap.append((now, used))
            while self.swap[0][0] < now - SWAP_WINDOW:
                self.swap.popleft()
        stats["swap_growth"] = used - self.swap[0][1] if self.swap else None
        return True


def compact_job(item: dict, now: float, host: str | None) -> dict:
    age = item.get("age_seconds")
    job = {
        key: item.get(key) for key in ("pid", "start", "container", "kind", "stoppable")
    }
    return dict(
        job,
        command=(item.get("command") or "")[:200],
        mem_bytes=item.get("mem_bytes") or 0,
        cpu_pct=item.get("cpu_pct"),
        started=epoch_ts(now - age) if age is not None else None,
        host=host,
    )


def session_totals(server: "Server", items: list[dict]) -> list[dict]:
    sessions = server.log.board["sessions"]
    names = {session["id"]: name for name, session in sessions.items()}
    totals = {}
    for item in items:
        if item.get("owner") != "flotilla":
            continue
        sid = item.get("session_id") or sessions.get(item.get("session"), {}).get("id")
        if sid in names:
            if sid not in totals:
                totals[sid] = {
                    "id": sid,
                    "name": names[sid],
                    "mem_bytes": 0,
                    "cpu_pct": 0,
                    "jobs": [],
                }
            row = totals[sid]
            for metric in ("mem_bytes", "cpu_pct"):
                row[metric] += item.get(metric) or 0
            row["jobs"].append(item)
    return list(totals.values())


def contributor_rows(
    rows: list[dict],
    stats: dict,
    active: set[tuple[str, str | None]],
    now: float,
    host: str | None,
) -> list[dict]:
    reasons = {reason for reason, _ in active}
    chosen = {}
    for enabled, reason, metric, denominator in (
        (reasons & {"memory", "swap"}, "rss", "mem_bytes", stats.get("mem_total")),
        ("load" in reasons, "cpu", "cpu_pct", (stats.get("cpus") or 0) * 100),
    ):
        if not denominator:
            continue
        eligible = [
            row
            for row in rows
            if (enabled or (reason, row["id"]) in active)
            and row[metric] / denominator >= MIN_SHARE
        ]
        eligible.sort(key=lambda row: (-(row[metric] or 0), row["name"]))
        for row in eligible[:MAX_CONTRIBUTORS]:
            jobs = chosen.setdefault(row["id"], {**row, "jobs": []})["jobs"]
            for item in sorted(row["jobs"], key=lambda job: -(job.get(metric) or 0))[
                :MAX_JOBS
            ]:
                job = compact_job(item, now, host)
                if job not in jobs:
                    jobs.append(job)
    return list(chosen.values())


def alert_data(episode: dict, sessions: list[dict] | None = None) -> dict:
    data = _pick(episode, "level host sessions stats reasons")
    if sessions is not None:
        data["sessions"] = sessions
    if episode.get("stop"):
        data["stop"] = episode["stop"]
    return data


def job_target(job: dict) -> str:
    return (
        f"PID {job['pid']}"
        if job["pid"] is not None
        else f"container {job['container']}"
    )


def alert_text(data: dict) -> str:
    host = data["host"] or "local host"
    causes = ", ".join(REASONS[reason] for reason in data["reasons"])
    stats = data["stats"]
    parts = []
    if stats.get("mem_total") and stats.get("mem_free") is not None:
        parts.append(
            f"{format_bytes(stats['mem_free'])} available of {format_bytes(stats['mem_total'])} RAM"
        )
    if stats.get("swap_used") is not None:
        part = f"{format_bytes(stats['swap_used'])} swap used"
        if (growth := stats.get("swap_growth")) is not None:
            part += f" ({'+' if growth >= 0 else '-'}{format_bytes(abs(growth))} in up to 5 min)"
        parts.append(part)
    if stats.get("load_1") is not None:
        cores = f" on {stats['cpus']} cores" if stats.get("cpus") else ""
        parts.append(f"1-min load {stats['load_1']:g}{cores}")
    lines = [
        f"{data['level'].capitalize()} resource pressure on {host}: {causes}.",
        ", ".join(parts),
    ]
    for session in data["sessions"]:
        lines.append(
            f"{session['name']}: {format_bytes(session['mem_bytes'])} RSS, "
            f"{session['cpu_pct']:.0f}% CPU (100% per core)"
        )
        for job in session["jobs"]:
            started = f", started {job['started']}" if job["started"] else ""
            cpu = f", {job['cpu_pct']:.0f}% CPU" if job["cpu_pct"] is not None else ""
            lines.append(
                f"  {job_target(job)}: {job['command']} ({format_bytes(job['mem_bytes'])} RSS{cpu}{started})"
            )
    return "\n".join(line for line in [*lines, data.get("stop")] if line)


def _readings(stats, rows):
    """Distinguish unavailable readings from a valid sample with zero jobs."""
    ram, cpus = stats["mem_total"], stats["cpus"]
    free, growth, load = stats["mem_free"], stats["swap_growth"], stats["load_1"]
    return {
        "memory": [(None, 100 * free / ram)] if ram and free is not None else None,
        "swap": [(None, growth / GIB)] if growth is not None else None,
        "load": [(None, load / cpus)] if cpus and load is not None else None,
        "rss": [(r["id"], 100 * r["mem_bytes"] / ram) for r in rows]
        if ram and rows is not None
        else None,
        "cpu": [(r["id"], r["cpu_pct"] / cpus) for r in rows]
        if cpus and rows is not None
        else None,
    }


def _memory_target(sessions, total):
    """Consider only the largest job of the leading memory contributor."""
    eligible = (row for row in sessions if row["mem_bytes"] / total >= MIN_SHARE)
    leader = max(eligible, key=lambda row: row["mem_bytes"], default=None)
    if leader:
        job = max(leader["jobs"], key=lambda job: job["mem_bytes"])
        if job["stoppable"] and job["mem_bytes"] > 0:
            return leader["id"], job


def _with_stop(data, target):
    return (
        {**data, "stop": f"Automatic stop enabled for {job_target(target[1])}."}
        if target
        else data
    )


class ResourceMonitor(AlertMonitor):
    def __init__(self, server: "Server"):
        super().__init__(
            AlertLifecycle(
                server, "resource", resolution_type="resource_alert_resolved"
            )
        )
        self.windows: dict[str | None, HostWindow] = {}
        self.open = {
            (row["host"], row["level"]): row["id"]
            for row in server.log.board["resource_alerts"].values()
            if row["resolved_ts"] is None
        }
        self.ready: set[str] = set()
        self.stop_targets: dict[str, tuple[str, dict]] = {}

    def _disarm(self, alert_id):
        self.ready.discard(alert_id)
        self.stop_targets.pop(alert_id, None)

    def forget_sample(self, host: str | None) -> None:
        """Drop continuity on failed polls and disarm any action on stale data."""
        self.windows.pop(host, None)
        for level in LEVELS:
            if episode := self.open.get((host, level)):
                self._disarm(episode)

    def _disabled_reasons(self, config: dict) -> dict[str, set[str]]:
        return {
            level: {rule.reason for rule in rules if config.get(rule.setting) is None}
            for level, rules in _BY_LEVEL.items()
        }

    def _open_episode(self, host: str | None, level: str) -> tuple[str | None, dict | None]:
        """Drop any tracked episode whose board row was retired (e.g. session_forget)."""
        key = host, level
        alert_id = self.open.get(key)
        if alert_id is None:
            return None, None
        episode = self.log.board["resource_alerts"].get(alert_id)
        if episode is None or episode["resolved_ts"] is not None:
            self.open.pop(key, None)
            self._disarm(alert_id)
            return None, None
        return alert_id, episode

    def _resolve_episode(self, host: str | None, level: str) -> None:
        if (alert_id := self.open.pop((host, level), None)) is not None:
            self._disarm(alert_id)
            episode = self.log.board["resource_alerts"].get(alert_id)
            if episode is not None and episode["resolved_ts"] is None:
                self.lifecycle.resolve(alert_id)

    def apply_settings(self) -> None:
        board = self.server.log.board
        config = board["settings"]
        mode = config.get("resource_mode", "alert")
        if mode == "off":
            for window in self.windows.values():
                window._reset()
            for host, level in list(self.open):
                self._resolve_episode(host, level)
            return
        if mode != "auto_stop" or config.get("resource_critical_mem_pct") is None:
            self.stop_targets.clear()
        disabled = self._disabled_reasons(config)
        for window in self.windows.values():
            for key in [k for k in window.since if k[1] in disabled[k[0]]]:
                del window.since[key]
        for (host, level), alert_id in list(self.open.items()):
            episode = board["resource_alerts"].get(alert_id)
            if episode is not None and set(episode["reasons"]) <= disabled[level]:
                self._resolve_episode(host, level)
                if window := self.windows.get(host):
                    window.clear.pop(level, None)

    def sample(
        self,
        host: str | None,
        stats: dict,
        items: list[dict] | None,
        *,
        now: float | None = None,
        interval: float = 10,
    ) -> None:
        now = time.time() if now is None else now
        config = self.server.log.board["settings"]
        if config.get("resource_mode") == "off":
            if window := self.windows.get(host):
                window._reset()
            for level in LEVELS:
                self._resolve_episode(host, level)
            return
        window = self.windows.setdefault(host, HostWindow())
        stats = {
            key: stats.get(key)
            for key in ("mem_total", "mem_free", "swap_used", "load_1", "cpus")
        }
        if not window._observe(now, interval, items is not None, stats):
            return
        rows = session_totals(self.server, items) if items is not None else None
        values = _readings(stats, rows)
        missing = {reason for reason, readings in values.items() if readings is None}
        disabled = self._disabled_reasons(config)
        previous = window.since
        window.since = {
            k: t for k, t in previous.items() if rows is None and k[1] in _SESSION
        }
        for level, rules in _BY_LEVEL.items():
            active, pending = self.lifecycle.thresholds(
                level, rules, values, config, previous, window.since, now
            )
            alert_id, episode = self._open_episode(host, level)
            reasons = set(episode["reasons"]) if episode is not None else set()
            unverified = (reasons & missing) - disabled[level]
            if active:
                window.clear.pop(level, None)
                self._publish(
                    host, level, now, stats, rows, active, unverified, episode
                )
                continue
            if alert_id is None:
                continue
            self._disarm(alert_id)
            if pending or unverified - _SESSION:
                window.clear.pop(level, None)
            # A host-only sample cannot clear an unverified job episode.
            elif not unverified and (
                episode is not None
                and reasons <= disabled[level]
                or self.lifecycle.due(
                    now, window.clear.setdefault(level, now), CLEAR_SECONDS
                )
            ):
                self._resolve_episode(host, level)
                window.clear.pop(level, None)

    def _publish(self, host, level, now, stats, rows, active, unverified, episode):
        """Create or refresh one active episode and arm only attributed samples."""
        key = host, level
        alert_id, active_episode = self._open_episode(host, level)
        episode = active_episode if alert_id is not None else None
        log = self.log
        sessions = (
            contributor_rows(rows, stats, active, now, host)
            if rows is not None
            else episode["sessions"]
            if episode is not None
            else []
        )
        data = {
            "level": level,
            "host": host,
            "sessions": sessions,
            "stats": stats,
            "reasons": sorted({reason for reason, _ in active} | unverified),
        }
        can_stop = (
            rows is not None and level == "critical" and ("memory", None) in active
        )
        target = _memory_target(sessions, stats["mem_total"]) if can_stop else None
        subject = sessions[0]["id"] if sessions else None
        if alert_id is None:
            initial = (
                _with_stop(data, target)
                if target and log.board["settings"].get("resource_mode") == "auto_stop"
                else data
            )
            alert_id = self.lifecycle.trigger(
                subject,
                alert_text(initial),
                initial,
                linked={"type": "resource_alert", "id": self.lifecycle.next_id, **data},
            )
            self.open[key] = alert_id
        self._disarm(alert_id)
        if rows is not None:
            self.ready.add(alert_id)
        episode = log.board["resource_alerts"][alert_id]
        episode.update(data)
        # Preserve the bell alert's notification and seen state.
        data = alert_data(episode)
        log.board["user_alerts"][alert_id].update(
            data=data, text=alert_text(data), session=subject
        )
        if target:
            self.stop_targets[alert_id] = target

    def awaiting_attribution(self, alert_id: str) -> bool:
        episode = self.server.log.board["resource_alerts"].get(alert_id)
        window = (
            self.windows.get(episode["host"])
            if episode and episode["resolved_ts"] is None
            else None
        )
        return window is not None and not window.attributed

    def schedule_delivery(self) -> None:
        """Keep stop grace periods and slow runners out of the main serve poll."""
        if self.ready and (self.delivery is None or self.delivery.done()):
            self.start_delivery(self.server.tasks, "resource alert delivery failed")

    async def deliver(self) -> None:
        """Warn contributors before rechecking the sample for a guarded stop."""
        log = self.server.log
        if log.board["settings"].get("resource_mode") == "off":
            return
        for key, alert_id in list(self.open.items()):
            if alert_id not in self.ready:
                continue
            episode = log.board["resource_alerts"].get(alert_id)
            if episode is None or episode["resolved_ts"] is not None:
                self.open.pop(key, None)
                self._disarm(alert_id)
                continue
            for session in episode["sessions"]:
                sid = session["id"]
                if (
                    alert_id not in self.ready
                    or sid in episode["notified"]
                    or (name := log.name_of(sid)) is None
                ):
                    continue
                data = _with_stop(
                    alert_data(episode, [session]), self.automatic_target(episode)
                )
                text = escape(alert_text(data), quote=False)
                text += "\nStop or shrink these jobs now (fewer workers, smaller batches); report to the user."
                await self.lifecycle.route(
                    name,
                    text,
                    {"id": alert_id, "level": episode["level"]},
                    {"type": "resource_alert_notified", "id": alert_id, "session": sid},
                )
            if target := self.automatic_target(episode):
                await self.auto_stop(episode, *target)

    def automatic_target(self, episode: dict) -> tuple[str, dict] | None:
        window = self.windows.get(episode["host"])
        config = self.server.log.board["settings"]
        fresh = (
            episode["id"] in self.ready
            and window is not None
            and time.monotonic() <= window.deadline
        )
        if (
            fresh
            and episode["stop"] is None
            and config.get("resource_mode") == "auto_stop"
            and config.get("resource_critical_mem_pct") is not None
        ):
            return self.stop_targets.get(episode["id"])
        return None

    async def auto_stop(self, episode: dict, session_id: str, job: dict) -> None:
        """Reserve one action before awaiting the existing guarded stop and record the outcome."""
        from flotilla import control
        from flotilla.telemetry import processes
        from flotilla.telemetry.host_telemetry import HostBackend

        log = self.server.log

        def record_stop(text: str) -> None:
            log.append(
                {
                    "type": "resource_alert_stop",
                    "id": episode["id"],
                    "stop": text,
                    "text": alert_text({**alert_data(episode), "stop": text}),
                }
            )

        description = job_target(job)
        record_stop(f"Automatic stop requested for {description}.")
        try:
            result = await HostBackend(self.server, job["host"]).stop(
                job, expected_session=session_id
            )
        except (control.Refused, control.Unknown, control.Failed) as error:
            status = f"Automatic stop could not stop {description}: {error}"
        else:
            if isinstance(result, dict) and result.get("outcome") == "partial":
                status = f"Automatic stop partially completed for {description}. {processes.partial_stop_text(result)}"
            else:
                status = f"Automatic stop completed for {description}."
        record_stop(status)
