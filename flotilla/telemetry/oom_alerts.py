"""Attribute kernel, Docker and counter evidence and deliver durable OOM alerts."""

from __future__ import annotations

import asyncio
import time
from html import escape
from typing import TYPE_CHECKING

from flotilla.coordination.alerts import AlertMonitor
from flotilla.coordination.messages import epoch
from flotilla.lifecycle.auto_hibernate import is_sleeping
from flotilla.lifecycle.lifecycle_policy import timestamp
from flotilla.sdk import epoch_ts, is_sdk
from flotilla.telemetry import host_telemetry as telemetry
from flotilla.telemetry.alarm_base import AlertLifecycle
from flotilla.telemetry.host_telemetry import DockerOomRecord, parse_kernel_oom_line
from flotilla.telemetry.processes import format_bytes

if TYPE_CHECKING:
    from flotilla.server import Server

ATTRIBUTION_CACHE_MAX = telemetry.ATTRIBUTION_CACHE_MAX
COUNTER_INFER_MIN_BYTES = telemetry.COUNTER_INFER_MIN_BYTES
CachedProc = telemetry.CachedProc
KernelOomRecord = telemetry.KernelOomRecord
parse_cgroup_oom_kill = telemetry.parse_cgroup_oom_kill
parse_docker_inspect_oom = telemetry.parse_docker_inspect_oom
parse_vmstat_oom_kill = telemetry.parse_vmstat_oom_kill
probe_local_docker_ooms = telemetry.probe_local_docker_ooms
probe_local_kernel = telemetry.probe_local_kernel
DELIVERY_TTL_SECONDS = 60


def oom_enabled(board: dict) -> bool:
    """Check both resource and OOM alert settings."""
    settings = board["settings"]
    return settings.get("resource_mode", "alert") != "off" and bool(
        settings.get("resource_oom_kill", True)
    )


def _alert(record: dict, session_name: str | None, *, peer: bool) -> str:
    """Render the common subject and details in board or peer wording."""
    host = record.get("host") or "local host"
    owner = session_name or "unattributed host process"
    scope = "Cgroup" if record.get("cgroup") else "Kernel"
    if not peer and record.get("kind") == "host":
        count = record.get("count") or 1
        what = "OOM kill" if count == 1 else f"{count} OOM kills"
        return f"{scope} {what} on {host} ({owner}; kernel log unreadable)"
    container = record.get("kind") == "container"
    details = []
    if container:
        cid = record.get("container")
        name = record.get("comm") or cid or "container"
        subject = f"{name} ({cid})" if cid and cid != name else name
        head = (
            f"Your Docker container {subject} on {host} was OOM-killed"
            if peer
            else f"Docker OOM kill on {host} ({owner}): container {subject}"
        )
        if record.get("image"):
            details.append(f"image {record['image']}")
    else:
        pid, comm = record.get("pid"), record.get("comm") or "process"
        subject = f"{comm} (PID {pid})" if pid is not None else comm
        head = (
            f"Your process {subject} on {host} was killed by the {scope.lower()} OOM killer"
            if peer
            else f"{scope} OOM kill on {host} ({owner}): {subject}"
        )
    if record.get("rss_bytes") is not None:
        details.append(f"{format_bytes(record['rss_bytes'])} RSS")
    elif container and record.get("mem_limit_bytes") is not None:
        details.append(
            ("memory " if peer else "")
            + f"limit {format_bytes(record['mem_limit_bytes'])}"
        )
    if not container:
        name, rid = record.get("run_name"), record.get("run_id")
        if name or rid:
            run = f"{name} ({rid})" if name and rid else name or rid
            details.append(("tracked " if peer else "") + f"run {run}")
        if record.get("inferred"):
            details.append(
                "inferred from OOM counter"
                if peer
                else "inferred from kernel OOM counter"
            )
    if details:
        info = ", ".join(details)
        head += f" ({info})" if peer else f" — {info}"
    lines = [head + ("." if peer else "")]
    if record.get("command"):
        lines.append(("Command: " if peer else "command: ") + record["command"][:200])
    if peer:
        lines.append(
            "Reduce memory usage (fewer workers, smaller batches, or streaming) before retrying, and report to the user if work was interrupted."
        )
        return escape("\n".join(lines), quote=False)
    return "\n".join(lines)


def oom_alert_text(record: dict, session_name: str | None) -> str:
    """Render the board alert."""
    return _alert(record, session_name, peer=False)


def oom_peer_text(record: dict) -> str:
    """Render an escaped alert for the owning session."""
    return _alert(record, None, peer=True)


class OomMonitor(telemetry.AttributionHistory, AlertMonitor):
    """Track host baselines, recent ownership and durable OOM notifications."""

    def __init__(self, server: Server, *, started_epoch: float | None = None) -> None:
        """Seed the cache with active tracked runs."""
        super().__init__(AlertLifecycle(server, "oom_kill"))
        self._init_history(started_epoch)
        self.hosts: dict[str | None, telemetry._HostState] = {}

    def apply_settings(self) -> None:
        """Cancel delivery when alerts are disabled."""
        if self.delivery and not oom_enabled(self.log.board):
            self.delivery.cancel()

    def _emit(self, host, key, source, occurred, owner, **fields):
        """Write the kill and its board alert in one transaction."""
        log = self.log
        oid = f"oom{log.made['oom_kill'] + 1}"
        if isinstance(owner, CachedProc):
            sid, name = owner.session_id, owner.session_name
            fields = {**owner.fields(), **fields}
        else:
            sid, name = owner
        if sid:
            name = log.name_of(sid) or name
        record = {
            "type": "oom_kill",
            "id": oid,
            "alert_id": self.lifecycle.next_id,
            "dedup_key": key,
            "session": sid,
            "session_name": name,
            "container_id": fields.pop("container_id", None),
            "mem_limit_bytes": fields.pop("mem_limit_bytes", None),
        }
        rss = fields["rss_bytes"]
        data = dict.fromkeys(
            ("pid", "container", "image", "finished_at", "run_id", "run_name")
        )
        data.update(
            source=source,
            host=host,
            occurred_ts=epoch_ts(occurred),
            count=1,
            rss_mb=round(rss / 2**20, 1) if rss is not None else None,
            inferred=source in ("vmstat", "cgroup"),
            **fields,
        )
        record.update(data)
        self.lifecycle.trigger(
            sid, oom_alert_text(record, name), dict(oom_id=oid, **data), linked=record
        )
        return log.events[-1]

    def observe(
        self,
        host: str | None,
        *,
        boot_id: str | None,
        uptime: float | None,
        klog_source: str,
        klog_lines: list[str],
        vmstat_oom_kill: int | None,
        cgroup_oom_kill: int | None,
        docker_ooms: list[DockerOomRecord],
        live_pids: set[int],
        now: float | None = None,
    ) -> list[dict]:
        """Baseline each boot and consume readings even while alerts are disabled."""
        ts = time.time() if now is None else now
        board = self.log.board
        enabled = oom_enabled(board)
        label = host or "local"
        state = self.hosts.get(host)
        baseline = state is None or (
            boot_id is not None and state.boot_id not in (None, boot_id)
        )
        if baseline:
            self.hosts[host] = state = telemetry._HostState(
                boot_id, uptime, ts, None, None
            )
        elif boot_id is not None:
            state.boot_id = boot_id
        boot = state.boot_id or "unknown"
        previous, state.prev_live_pids = state.prev_live_pids, set(live_pids)
        state.last_vmstat, vm = telemetry._counter(state.last_vmstat, vmstat_oom_kill)
        state.last_cgroup, cg = telemetry._counter(state.last_cgroup, cgroup_oom_kill)
        emitted = []
        for rec in docker_ooms:
            if (
                not rec.container_id
                or not rec.finished_at
                or rec.finished_epoch is None
                or rec.finished_epoch < self.started_epoch
            ):
                continue
            key = f"docker:{label}:{rec.container_id}:{rec.finished_at}"
            if self.lifecycle.duplicate(key, state.seen, board["oom_kill_keys"]):
                continue
            state.seen.add(key)
            vm -= 1
            if not enabled:
                continue
            name = rec.labels.get("flotilla.session")
            sid = rec.labels.get("flotilla.id")
            if not (sid or name):
                continue
            sid = sid or board["sessions"].get(name, {}).get("id", sid)
            memory, _ = self.container_cache.get((host, rec.container_id), (None, None))
            emitted.append(
                self._emit(
                    host,
                    key,
                    "docker",
                    rec.finished_epoch,
                    (sid, name),
                    kind="container",
                    comm=rec.name or None,
                    command=rec.command or None,
                    container=rec.container,
                    container_id=rec.container_id,
                    image=rec.image or None,
                    finished_at=rec.finished_at,
                    rss_bytes=memory,
                    mem_limit_bytes=rec.mem_limit_bytes,
                    cgroup=True,
                )
            )
        if baseline or klog_source in ("journalctl", "dmesg"):
            for line in klog_lines:
                rec = parse_kernel_oom_line(line)
                if not rec:
                    continue
                key = f"klog:{label}:{boot}:{rec.time_token}:{rec.pid}:{rec.comm}"
                if key in state.seen:
                    continue
                state.seen.add(key)
                if baseline or not enabled or key in board["oom_kill_keys"]:
                    continue
                occurred = rec.occurred(state, ts, uptime)
                if occurred is None:
                    continue
                cached = self.lookup(host, rec.pid, now=ts)
                if not cached or not cached.session_id:
                    continue
                rss = cached.mem_bytes if rec.rss_bytes is None else rec.rss_bytes
                emitted.append(
                    self._emit(
                        host,
                        key,
                        klog_source,
                        occurred,
                        cached,
                        comm=rec.comm,
                        rss_bytes=rss,
                        cgroup=rec.cgroup,
                    )
                )
        elif enabled and (cg or vm > 0):
            candidates = iter(self._vanished_candidates(host, previous, live_pids, ts))
            for source, count, value in (
                ("cgroup", cg, cgroup_oom_kill),
                ("vmstat", vm - cg, vmstat_oom_kill),
            ):
                key = f"{source}:{label}:{boot}:{value}"
                if count <= 0 or self.lifecycle.duplicate(
                    key, state.seen, board["oom_kill_keys"]
                ):
                    continue
                state.seen.add(key)
                candidate = next(candidates, None)
                if candidate is None:
                    break
                emitted.append(
                    self._emit(
                        host,
                        key,
                        source,
                        ts,
                        candidate,
                        cgroup=source == "cgroup",
                    )
                )
        return emitted

    def _pending(self):
        """Yield recent attributed kills awaiting delivery."""
        if not oom_enabled(self.log.board):
            return
        now = time.time()
        for row in list(self.log.board["oom_kills"].values()):
            if row.get("notified_ts") is not None or not row.get("session"):
                continue
            if self.lifecycle.within(
                now, timestamp(row.get("ts"), epoch), DELIVERY_TTL_SECONDS
            ):
                yield row

    def schedule_delivery(self) -> None:
        """Schedule one background delivery task at a time."""
        if (self.delivery and not self.delivery.done()) or not any(self._pending()):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.start_delivery(
            getattr(self.server, "tasks", None), "OOM alert delivery failed"
        )

    async def deliver(self) -> None:
        """Mark a kill notified only after its owning SDK session accepts the alert."""
        for row in self._pending():
            sid = row["session"]
            name = self.log.name_of(sid)
            if name is None:
                continue
            session = self.log.board["sessions"][name]
            if (
                not is_sdk(session)
                or not session.get("running")
                or is_sleeping(session)
                or session.get("error") is not None
            ):
                continue
            await self.lifecycle.route(
                name,
                oom_peer_text(row),
                {"id": row["alert_id"]},
                {"type": "oom_kill_notified", "id": row["id"], "session": sid},
            )
