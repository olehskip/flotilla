"""Host readings and Docker wire formats shared by local and SSH samplers."""

import asyncio
import json
import math
import os
import re
import time as _time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import NamedTuple

from flotilla.coordination.messages import epoch
from flotilla.infra import subproc
from flotilla.infra.timing import seconds
from flotilla.lifecycle.lifecycle_policy import timestamp
from flotilla.log import _ts_epoch

if _TYPE_CHECKING:
    from flotilla.server import Server

DOCKER_SCOPE = re.compile(r"docker-([0-9a-f]{64})\.scope")
DOCKER_PS = ("ps", "--no-trunc", "--format", "{{json .}}")
EXITED_PS = (
    "ps",
    "-a",
    "--no-trunc",
    "--filter",
    "status=exited",
    "--filter",
    "status=dead",
    "--format",
    "{{json .}}",
)
JOURNAL_ARGS = ("-k", "-b", "--no-pager", "-o", "short-iso", "-n", "1000")


def read_text(path: str | Path) -> str:
    try:
        with open(path, errors="replace") as file:
            return file.read()
    except OSError:
        return ""


def local_boot_id() -> str:
    return read_text("/proc/sys/kernel/random/boot_id").strip()


def local_uptime() -> float:
    return float(read_text("/proc/uptime").split()[0])


def local_pids():
    return (int(name) for name in os.listdir("/proc") if name.isdecimal())


class ProcStat(NamedTuple):
    comm: str
    ppid: int
    start: int
    used: int
    pages: int
    dead: bool
    session: int | None = None

    def process(
        self, pid, uid, argv, uptime, ticks, pagesize, *, env=None, container=None
    ):
        """Build a process from the same stat fields on local and SSH hosts."""
        env = env or {}
        return Proc(
            pid,
            self.ppid,
            self.start,
            uid,
            argv,
            env.get("FLOTILLA_ID") or None,
            env.get("FLOTILLA_NAME") or None,
            container,
            None,
            self.pages * pagesize,
            max(0.0, uptime - self.start / ticks) if uptime is not None else 0.0,
            self.session,
        )


def proc_stat(line: str) -> ProcStat:
    close = line.rindex(")")
    comm = line[line.index("(") + 1 : close]
    fields = line[close + 2 :].split()
    return ProcStat(
        comm,
        int(fields[1]),
        int(fields[19]),
        int(fields[11]) + int(fields[12]),
        int(fields[21]),
        fields[0] in ("Z", "X"),
        int(fields[3]),
    )


def container_id(cgroup: str) -> str | None:
    match = DOCKER_SCOPE.search(cgroup)
    return match[1] if match else None


def docker_rows(text: str):
    try:
        value = json.loads(text)
    except ValueError:
        for line in text.splitlines():
            with suppress(ValueError):
                yield from _objects(json.loads(line))
    else:
        yield from _objects(value)


def _objects(value):
    for row in value if isinstance(value, list) else [value]:
        if isinstance(row, dict):
            yield row


async def run_probe(
    argv: list[str], timeout: float, *, script: str | None = None, env=None
) -> tuple[int, str, str]:
    stdin = subproc.PIPE if script is not None else subproc.DEVNULL
    async with subproc.probe(argv, stdin=stdin, env=env) as process:
        out, err = await asyncio.wait_for(
            process.communicate(script.encode() if script is not None else None),
            timeout,
        )
    return (
        process.returncode or 0,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
    )


HEAVY_CPU_PCT = 10.0
HEAVY_MEM_BYTES = 1 << 30
SHELLS = frozenset({"bash", "sh", "dash", "zsh", "fish"})
NOMAD_LABEL = "com.hashicorp.nomad.alloc_id"
COMMAND_MAX = 200


class Proc(NamedTuple):
    __module__ = "flotilla.telemetry.processes"  # Preserve public type annotations and pickle paths.
    pid: int
    ppid: int
    start: int  # /proc/<pid>/stat field 22, clock ticks
    uid: int
    argv: list[str]
    flotilla_id: str | None  # only when FLOTILLA_HOME matches serve's home
    flotilla_name: str | None
    container: str | None  # 64-hex id from /proc/<pid>/cgroup, or None
    cpu_pct: float | None
    mem_bytes: int  # RSS
    age_seconds: float
    session: int | None = None


def _memory_fields(text):
    """Read kernel memory counters in bytes."""
    fields = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdecimal():
            # Swap keys are exact, while memory labels tolerate surrounding space.
            label = key if key.strip().startswith("Swap") else key.strip()
            fields[label] = int(parts[0]) * 1024
    return fields


def parse_meminfo(text: str) -> dict[str, int]:
    return _memory_summary(_memory_fields(text))


def _memory_summary(fields):
    total = fields.get("MemTotal", 0)
    free = fields.get("MemAvailable", fields.get("MemFree", 0))
    return {"mem_total": total, "mem_used": total - free, "mem_free": free}


def parse_pressure(meminfo: str, loadavg: str) -> dict:
    return _pressure(_memory_fields(meminfo), loadavg)


def host_resources(meminfo: str, loadavg: str, cpus: int | None) -> dict:
    fields = _memory_fields(meminfo)
    memory = _memory_summary(fields)
    if not any(line.startswith("MemAvailable:") for line in meminfo.splitlines()):
        memory["mem_free"] = None
    return {**memory, **_pressure(fields, loadavg), "cpus": cpus}


def _pressure(fields, loadavg):
    """Report unknown swap and load readings separately from healthy zero values."""
    try:
        load = float(loadavg.split()[0])
    except (IndexError, ValueError):
        load = -1
    used = None
    if "SwapTotal" in fields and "SwapFree" in fields:
        used = max(0, fields["SwapTotal"] - fields["SwapFree"])
    return {
        "swap_used": used,
        "load_1": load if math.isfinite(load) and load >= 0 else None,
    }


def parse_cpu_line(text: str) -> tuple[int, int]:
    line = next(
        (line for line in text.splitlines() if line.split()[:1] == ["cpu"]), text
    )
    values = [int(value) for value in line.split()[1:9]]
    total = sum(values)
    return total - sum(values[3:5]), total


def host_cpu_pct(prev: tuple[int, int], cur: tuple[int, int]) -> float:
    total = cur[1] - prev[1]
    return (cur[0] - prev[0]) / total * 100 if total > 0 else 0.0


def is_shell(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]).removeprefix("-") in SHELLS


def children_map(procs: dict[int, Proc]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for pid in sorted(procs):
        children.setdefault(procs[pid].ppid, []).append(pid)
    return children


def job_command(
    procs: dict[int, Proc],
    root: int,
    children: dict[int, list[int]],
    comms: dict[int, str],
) -> str:
    pid, seen = root, set()
    while (
        pid not in seen
        and is_shell(procs[pid].argv)
        and len(children.get(pid, [])) == 1
    ):
        seen.add(pid)
        pid = children[pid][0]
    return short_command(procs[pid].argv, comms.get(pid, ""))


def _walk(children, queue, visited):
    while queue:
        pid = queue.pop()
        if pid not in visited:
            visited.add(pid)
            yield pid
            queue.extend(children.get(pid, ()))


def job_trees(
    procs: dict[int, Proc], machinery: set[int], comms: dict[int, str] | None = None
) -> list[dict]:
    comms = comms or {}
    candidates = {
        pid
        for pid, proc in procs.items()
        if proc.flotilla_id is not None and pid not in machinery
    }
    children: dict[int, list[int]] = {}
    roots = []
    for pid in sorted(candidates):
        parent = procs[pid].ppid
        if (
            parent in candidates
            and parent != pid
            and procs[parent].flotilla_id == procs[pid].flotilla_id
        ):
            children.setdefault(parent, []).append(pid)
        else:
            roots.append(pid)
    jobs, visited = [], set()
    # Normal roots first, then any disconnected cycles in malformed process tables.
    for root in roots + sorted(candidates):
        if root in visited:
            continue
        pids = list(_walk(children, [root], visited))
        cpus = [procs[pid].cpu_pct for pid in pids if procs[pid].cpu_pct is not None]
        cpu = sum(cpus) if cpus else None
        mem = sum(procs[pid].mem_bytes for pid in pids)
        jobs.append(
            {
                "pid": root,
                "pids": sorted(pids),
                "command": job_command(procs, root, children, comms),
                "cpu_pct": cpu,
                "mem_bytes": mem,
                "age_seconds": procs[root].age_seconds,
                "heavy": is_heavy(cpu, mem),
                "session_id": procs[root].flotilla_id,
                "flotilla_name": procs[root].flotilla_name,
            }
        )
    return jobs


def is_heavy(cpu_pct: float | None, mem_bytes: int) -> bool:
    return (cpu_pct or 0) >= HEAVY_CPU_PCT or mem_bytes >= HEAVY_MEM_BYTES


def short_command(argv: list[str], comm: str = "") -> str:
    if not argv:
        return f"[{comm}]"
    text = " ".join(argv)
    return text if len(text) <= COMMAND_MAX else text[: COMMAND_MAX - 1] + "…"


def sort_key(item: dict) -> tuple:
    pid = item.get("pid")
    return (
        -(item.get("cpu_pct") or 0),
        -(item.get("mem_bytes") or 0),
        pid is None,
        pid or 0,
        item.get("container") or "",
    )


HOST_FIELDS = ("cpus", "cpu_pct", "mem_total", "mem_used", "mem_free")

JOB_FIELDS = (
    "kind",
    "pid",
    "start",
    "container",
    "name",
    "image",
    "command",
    "age_seconds",
    "cpu_pct",
    "mem_bytes",
)


def _job_item(**fields) -> dict:
    """Add common board fields to an attributed process or container."""
    return {
        **dict.fromkeys(JOB_FIELDS),
        "host": None,
        "kind": "process",
        "pids": [],
        "uid": None,
        "owner": "flotilla",
        "forgotten": None,
        "summary": None,
        "run": None,
        "no_summary": None,
        "stoppable": True,
        "pingable": False,
        "pinged_ts": None,
        "ping_seconds": None,
        **fields,
    }


def parse_labels(text: str | dict | None) -> dict[str, str]:
    if isinstance(text, dict):
        return {str(key): str(value) for key, value in text.items()}
    labels = {}
    for part in (text or "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            labels[key.strip()] = value
    return labels


def parse_docker_ps(text: str) -> list[dict]:
    containers = []
    for row in docker_rows(text):
        if not row.get("ID"):
            continue
        command = str(row.get("Command") or "")
        if len(command) >= 2 and command[0] == command[-1] == '"':
            command = command[1:-1]
        containers.append(
            {
                "id": str(row["ID"]),
                "name": str(row.get("Names") or "").split(",")[0],
                "image": str(row.get("Image") or ""),
                "command": command,
                "labels": parse_labels(row.get("Labels")),
                "created": parse_created(str(row.get("CreatedAt") or "")),
            }
        )
    return containers


def parse_created(text: str) -> float | None:
    try:
        return datetime.strptime(
            " ".join(text.split()[:3]), "%Y-%m-%d %H:%M:%S %z"
        ).timestamp()
    except ValueError:
        return None


def container_owner(labels: dict[str, str]) -> str:
    if "flotilla.id" in labels or "flotilla.session" in labels:
        return "flotilla"
    return "nomad" if NOMAD_LABEL in labels else "other"


def sample_containers(containers, previous, now, *, stats=None, clients=None):
    usage_now, items = {}, []
    for row in containers:
        cid, labels = row["id"], row["labels"]
        fallback = row.get("usage_usec"), row.get("mem_bytes") or 0
        usage, memory = stats.get(cid, (None, 0)) if stats is not None else fallback
        cpu = None
        if usage is not None:
            usage_now[cid] = (usage, now)
            if (before := previous.get(cid)) is not None:
                cpu = process_cpu(before[0], usage, (now - before[1]) * 1_000_000)
        session, sid = labels.get("flotilla.session"), labels.get("flotilla.id")
        if container_owner(labels) != "flotilla":
            client = clients.get(row["name"]) if clients is not None else None
            if client is None:
                continue
            session, sid = client.flotilla_name, client.flotilla_id
        items.append(
            _job_item(
                key=f"c:{cid[:12]}",
                session=session,
                session_id=sid,
                heavy=is_heavy(cpu, memory),
                **_container_fields(row, memory, cpu),
            )
        )
    return items, usage_now


def pinged_by_key(board: dict) -> dict[str, str]:
    newest: dict[str, str] = {}
    for ping in board["process_pings"].values():
        key, ts = ping["key"], ping["ts"]
        if key and ts and ts > newest.get(key, ""):
            newest[key] = ts
    return newest


def process_cpu(before: int | None, used: int, elapsed: float) -> float | None:
    return (
        (used - before) / elapsed * 100 if before is not None and elapsed > 0 else None
    )


def session_of_job(server: "Server", flotilla_id: str | None) -> str | None:
    return (
        flotilla_id
        if flotilla_id and server.log.name_of(flotilla_id) is not None
        else None
    )


def latest_item(server: "Server", key: str) -> dict | None:
    latest = server.processes.latest
    items = latest["items"] if latest is not None else []
    return next((item for item in items if item["key"] == key), None)


def _container_fields(row, memory, cpu):
    created, command = row["created"], row["command"]
    return {
        "kind": "container",
        "container": row["id"][:12],
        "name": row["name"],
        "image": row["image"],
        "command": short_command([command] if command else []),
        "age_seconds": max(0.0, _time.time() - created)
        if created is not None
        else None,
        "mem_bytes": memory,
        "cpu_pct": cpu,
    }


def _container_session(server, labels, fallback=None):
    if labels.get("flotilla.id"):
        return session_of_job(server, labels["flotilla.id"])
    if name := labels.get("flotilla.session"):
        session = server.log.board["sessions"].get(name)
        return session["id"] if session else None
    return session_of_job(server, fallback)


def _host_summary(previous, line, cpus, meminfo):
    cpu = parse_cpu_line(line) if line else None
    percent = (
        host_cpu_pct(previous, cpu)
        if previous is not None and cpu is not None
        else None
    )
    return dict(cpus=cpus, cpu_pct=percent, **parse_meminfo(meminfo)), cpu


def _active_run(board, item):
    from flotilla.telemetry.runs import ACTIVE_STATES

    if item["host"] is None and item["pids"]:
        pids = set(item["pids"])
        return next(
            (
                run
                for run in board["runs"].values()
                if run["session"] == item["session_id"]
                and run["state"] in ACTIVE_STATES
                and run.get("pid") in pids
            ),
            None,
        )


def _attribute(server, item, idle, now, threshold):
    from flotilla.lifecycle.auto_hibernate import is_sleeping

    board = server.log.board
    if item["session_id"]:
        name = server.log.name_of(item["session_id"])
    else:
        name = item["session"] if item["session"] in board["sessions"] else None
    if name is None:
        item["forgotten"] = "off_board"
        return _active_run(board, item)
    session = board["sessions"][name]
    item["session"], item["session_id"] = name, session["id"]
    item["pingable"] = bool(session["id"])
    sid = session["id"]
    run = _active_run(board, item)
    if server.busy.get(name) in ("hibernate", "wake") or sid in server.wake_tasks:
        item["forgotten"] = None
    elif not session["running"] and not is_sleeping(session):
        item["forgotten"] = None if name in server.reloading else "stopped"
    elif (
        idle.get(sid) is not None
        and min(now - idle[sid], item["age_seconds"] or 0) >= threshold
        and run is None
    ):
        item["forgotten"] = "idle"
    return run


def _summary(summary, limit):
    from flotilla import control

    text = (summary or "").strip()
    if not text:
        raise control.Refused("summary is empty")
    if len(text) > limit:
        raise control.Refused(f"summary is longer than {limit} characters")
    return text


def _record_summary(server, session, pid, start, text, **location):
    result = dict(pid=pid, **location, summary=text)
    server.log.append(
        dict(type="process_summary", session=session["id"], start=start, **result)
    )
    return result


async def _repeat(sample, interval, logger, message):
    last_error = None
    while True:
        try:
            await sample()
        except Exception as error:
            if repr(error) != last_error:
                logger.exception(message)
            last_error = repr(error)
        else:
            last_error = None
        await asyncio.sleep(interval)


@dataclass
class HostBackend:
    """Apply one sampling and control policy to a host's native readings."""

    server: "Server"
    host: str | None = None

    @staticmethod
    def sample_processes(readings, uptime, previous_uptime, frequency, previous):
        """Diff only identical PID/start pairs and discard vanished identities."""
        elapsed = (
            (uptime - previous_uptime) * frequency if previous_uptime is not None else 0
        )
        procs, ticks, comms = {}, {}, {}
        for proc, used, comm in readings:
            key = proc.pid, proc.start
            ticks[key] = used
            comms[proc.pid] = comm
            procs[proc.pid] = proc._replace(
                cpu_pct=process_cpu(previous.get(key), used, elapsed)
            )
        return procs, ticks, comms

    def jobs(self, procs, comms, containers, machinery=frozenset()):
        """Keep attributed jobs and namespace their identities by host."""
        outside = {pid: proc for pid, proc in procs.items() if proc.container is None}
        jobs = []
        for job in job_trees(outside, machinery, comms):
            root = procs[job["pid"]]
            jobs.append(
                _job_item(
                    key=f"{root.pid}:{root.start}",
                    start=root.start,
                    uid=root.uid,
                    session=job.pop("flotilla_name"),
                    **job,
                )
            )
        jobs.extend(containers)
        if self.host:
            for item in jobs:
                item.update(host=self.host, key=f"{self.host}/{item['key']}")
        return jobs

    def publish(self, resources, items, interval, *, now=None):
        """Publish the attributed sample after any early pressure reading."""
        self.server.resources.sample(
            self.host, resources, items, interval=interval, now=now
        )
        self.server.resources.schedule_delivery()

    def record_oom(
        self, procs, comms, containers, *, stats=None, serve_tree=frozenset()
    ):
        """Cache ownership before consuming kernel and Docker evidence."""
        monitor = getattr(self.server, "oom", None)
        if monitor is not None:
            monitor.record_processes(self.host, procs, comms, serve_tree)
            monitor.record_containers(self.host, containers, stats)
        return monitor

    def observe_oom(
        self, monitor, live_pids, boot_id, uptime, *, periodic=True, **readings
    ):
        """Apply one host snapshot and schedule delivery after ownership is known."""
        emitted = monitor.observe(
            self.host, live_pids=live_pids, boot_id=boot_id, uptime=uptime, **readings
        )
        if emitted or periodic:
            monitor.schedule_delivery()
        return emitted

    async def stop(self, job: dict, *, expected_session: str | None = None) -> dict:
        """Dispatch a sampled job with its identity and optional owner guard."""
        from flotilla.telemetry import processes, remote_processes

        container = job["kind"] == "container"
        target = (job["container"],) if container else (job["pid"], job["start"])
        if self.host:
            stop = (
                remote_processes.stop_remote_container
                if container
                else remote_processes.stop_remote_process
            )
            target = (self.host, *target)
        else:
            stop = processes.stop_container if container else processes.stop_process
        return await stop(self.server, *target, expected_session=expected_session)

    def stopped_container(self, session, row, memory, listed, expected_session):
        """Report a Docker stop after the host has verified the container labels."""
        fields = _container_fields(row, memory, listed["cpu_pct"] if listed else None)
        fields.update(session=session, pid=None, start=None, pids=[], outcome="stopped")
        return self._log_stop(fields, expected_session is not None, {})

    def stopped_process(self, session, pids, outcome, details, *, resource, **job):
        """Write the same stop receipt for local signals and SSH script outcomes."""
        fields = dict.fromkeys(JOB_FIELDS)
        fields.update(
            session=session,
            kind="process",
            pids=sorted(set(pids)),
            outcome=outcome,
            **job,
            **details,
        )
        return self._log_stop(fields, resource, details)

    def _log_stop(self, fields, resource, details):
        """Log host provenance and return the shared stop response."""
        from flotilla.telemetry.processes import log_stop

        if resource:
            fields["by"] = "resource"
        if self.host:
            fields["host"] = self.host
        stop_id = log_stop(self.server, fields)
        return {
            "id": stop_id,
            "outcome": fields["outcome"],
            "pids": fields["pids"],
            **details,
        }


ATTRIBUTION_CACHE_MAX = 4096
ATTRIBUTION_CACHE_TTL_SECONDS = seconds("FLOTILLA_OOM_CACHE_TTL_SECONDS", 3600)
COUNTER_INFER_MIN_BYTES = 256 * 1024 * 1024
KLOG_TIMEOUT_SECONDS = 3


_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2}))\b"
)
_KTIME_RE = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\s*\]")
_OOM_PREFIX_RE = re.compile(
    r"(Memory cgroup out of memory|Out of memory):\s+Kill(?:ed)? process\s+(\d+)\s+(\(.*)",
    re.IGNORECASE,
)
_COMM_KNOWN_TAIL_RE = re.compile(
    r"^\((.+?)\)(?:\s+((?:total-vm:|anon-rss:|file-rss:|shmem-rss:|UID:|pgtables:|oom_score_adj:|score\b).*)|$)"
)
_COMM_FALLBACK_RE = re.compile(r"^\((.+)\)(.*)$")
_RSS_KB_RE = re.compile(r"\b(?:anon-rss|file-rss|shmem-rss):(\d+)kB\b", re.IGNORECASE)


class KernelOomRecord(NamedTuple):
    pid: int
    comm: str
    cgroup: bool
    rss_bytes: int | None
    ktime: float | None
    wall_epoch: float | None
    time_token: str

    def occurred(self, state, now, uptime):
        """Reject historical lines at the precision of the kernel timestamp."""
        if self.wall_epoch is not None:
            cutoff = state.baseline_wall
            if not re.search(r"[.,]", self.time_token):
                cutoff = math.floor(cutoff)
            return self.wall_epoch if self.wall_epoch >= cutoff else None
        if self.ktime is not None:
            if state.baseline_uptime is not None and self.ktime < state.baseline_uptime:
                return None
            if uptime is not None:
                return max(0.0, now - max(0.0, uptime - self.ktime))
        return now


class DockerOomRecord(NamedTuple):
    container_id: str
    container: str
    name: str
    image: str
    command: str
    finished_at: str
    finished_epoch: float | None
    labels: dict[str, str]
    mem_limit_bytes: int | None


class CachedProc(NamedTuple):
    host: str | None
    pid: int
    session_id: str | None
    session_name: str | None
    comm: str = ""
    cmdline: str = ""
    mem_bytes: int | None = None
    run_id: str | None = None
    run_name: str | None = None
    seen_at: float = 0
    start: int | None = None

    def priority(self):
        """Retain attributed and newer samples first."""
        return (
            self.session_id is not None or self.run_id is not None,
            self.seen_at,
            self.host or "",
            self.pid,
        )

    def fields(self):
        """Map the last process sample to its alert fields."""
        return {
            "kind": "process",
            "pid": self.pid,
            "comm": self.comm or None,
            "command": self.cmdline or None,
            "rss_bytes": self.mem_bytes,
            "run_id": self.run_id,
            "run_name": self.run_name,
        }


@dataclass
class _HostState:
    boot_id: str | None
    baseline_uptime: float | None
    baseline_wall: float
    last_vmstat: int | None
    last_cgroup: int | None
    seen: set[str] = field(default_factory=set)
    prev_live_pids: set[int] = field(default_factory=set)


def parse_kernel_oom_line(line: str) -> KernelOomRecord | None:
    """Decode a kernel kill, allowing parentheses in comm and either kernel or wall time."""
    line = line.strip()
    match = _OOM_PREFIX_RE.search(line)
    if not match:
        return None
    prefix, pid, rest = match.groups()
    comm = _COMM_KNOWN_TAIL_RE.match(rest) or _COMM_FALLBACK_RE.match(rest)
    if not comm:
        return None
    parts = _RSS_KB_RE.findall(comm[2] or "")
    iso = _ISO_TS_RE.match(line)
    boot = _KTIME_RE.match(line)
    return KernelOomRecord(
        int(pid),
        comm[1],
        "cgroup" in prefix.lower(),
        sum(map(int, parts)) * 1024 if parts else None,
        float(boot[1]) if boot else None,
        wall if (wall := timestamp(iso[1] if iso else None, _ts_epoch)) > 0 else None,
        (iso or boot)[1] if iso or boot else "",
    )


def parse_vmstat_oom_kill(text: str) -> int | None:
    """Find the oom_kill counter in a kernel key/value file."""
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "oom_kill" and fields[1].isdecimal():
            return int(fields[1])
    return None


# memory.events uses the same kernel counter format.
parse_cgroup_oom_kill = parse_vmstat_oom_kill


def _command(*fields) -> list[str]:
    """Flatten Docker command fields without splitting quoted arguments."""
    argv = []
    for value in fields:
        if isinstance(value, list):
            argv.extend(str(arg) for arg in value if arg is not None)
        elif isinstance(value, str) and value:
            argv.append(value)
    return argv


def parse_docker_inspect_oom(text: str) -> list[DockerOomRecord]:
    """Keep only labeled containers whose inspect state confirms an OOM kill."""
    records = []
    for row in docker_rows(text):
        state, config, host = row.get("State"), row.get("Config"), row.get("HostConfig")
        if (
            not isinstance(state, dict)
            or state.get("OOMKilled") is not True
            or not isinstance(config, dict)
        ):
            continue
        labels = parse_labels(config.get("Labels"))
        cid = str(row.get("Id") or row.get("ID") or "").strip()
        if not cid or container_owner(labels) != "flotilla":
            continue
        argv = _command(config.get("Entrypoint"), config.get("Cmd"))
        if not argv:
            path, args = row.get("Path"), row.get("Args")
            argv = _command(
                path if isinstance(path, str) else None,
                args if isinstance(args, list) else None,
            )
        finished = str(state.get("FinishedAt") or "").strip()
        limit = host.get("Memory") if isinstance(host, dict) else None
        records.append(
            DockerOomRecord(
                cid,
                cid[:12],
                str(row.get("Name") or "").lstrip("/"),
                str(config.get("Image") or ""),
                short_command(argv) if argv else "",
                finished,
                wall if (wall := timestamp(finished, _ts_epoch)) > 0 else None,
                labels,
                limit if type(limit) is int and limit > 0 else None,
            )
        )
    return records


async def probe_local_kernel(
    *, cgroup_root: Path | None = None, uid: int | None = None
) -> dict:
    """Read both counters even when journalctl or dmesg is available."""
    root = cgroup_root or Path(os.getenv("FLOTILLA_CGROUP_ROOT", "/sys/fs/cgroup"))
    uid = os.getuid() if uid is None else uid
    events = (
        os.getenv("FLOTILLA_CGROUP_MEMORY_EVENTS")
        or root / "user.slice" / f"user-{uid}.slice" / "memory.events"
    )
    vmstat = os.getenv("FLOTILLA_VMSTAT_PATH", "/proc/vmstat")
    vm, cg = await asyncio.to_thread(lambda: (read_text(vmstat), read_text(events)))
    source, lines = "none", []
    for name, args in (("journalctl", JOURNAL_ARGS), ("dmesg", ())):
        executable = os.getenv(f"FLOTILLA_{name.upper()}", name)
        try:
            code, output, _ = await run_probe([executable, *args], KLOG_TIMEOUT_SECONDS)
        except (OSError, TimeoutError):
            continue
        if code:
            continue
        rows = output.splitlines()
        if name == "journalctl":
            rows = [
                line
                for line in rows
                if line.strip() and not line.lstrip().startswith("-- ")
            ]
            if not rows:
                continue
        source, lines = name, [line for line in rows if parse_kernel_oom_line(line)]
        break
    return {
        "klog_source": source,
        "klog_lines": lines,
        "vmstat_oom_kill": parse_vmstat_oom_kill(vm),
        "cgroup_oom_kill": parse_cgroup_oom_kill(cg),
    }


async def probe_local_docker_ooms(
    docker: str, timeout: float = 5
) -> list[DockerOomRecord]:
    """Inspect only exited or dead Flotilla containers."""
    with suppress(OSError, TimeoutError):
        code, output, _ = await run_probe([docker, *EXITED_PS], timeout)
        if code:
            return []
        ids = dict.fromkeys(
            cid
            for row in docker_rows(output)
            if (cid := str(row.get("ID") or "").strip())
            and str(row.get("State") or "").strip().lower() in ("exited", "dead")
            and container_owner(parse_labels(row.get("Labels"))) == "flotilla"
        )
        if ids:
            code, output, _ = await run_probe([docker, "inspect", *ids], timeout)
            if not code:
                return parse_docker_inspect_oom(output)
    return []


def _cache_ttl() -> float:
    """Honor runtime overrides of the attribution lifetime."""
    return seconds("FLOTILLA_OOM_CACHE_TTL_SECONDS", ATTRIBUTION_CACHE_TTL_SECONDS)


def _trim(cache, now, priority):
    """Expire samples before ranking overflow by ownership and age."""
    cutoff = now - _cache_ttl()
    for key, entry in list(cache.items()):
        seen = entry.seen_at if isinstance(entry, CachedProc) else entry[1]
        if seen < cutoff:
            del cache[key]
    excess = len(cache) - ATTRIBUTION_CACHE_MAX
    if excess > 0:
        for key in sorted(cache, key=lambda key: priority(cache[key]))[:excess]:
            del cache[key]


def _unfinished(run):
    """Exclude clean exits even before the run poller has consumed the last log line."""
    from flotilla.telemetry.runs import ACTIVE_STATES, _reports, read_tail_lines

    progress = run.get("progress")
    if run["state"] not in ACTIVE_STATES or (
        isinstance(progress, dict) and progress.get("finished")
    ):
        return False
    lines = read_tail_lines(Path(run["log"]), 20) if run.get("log") else ()
    return not any(report["finished"] for report in _reports(lines))


def _counter(previous, current):
    """Keep the high-water mark and count only increases from a known baseline."""
    if previous is None or current is None:
        return (previous if current is None else current), 0
    return max(previous, current), max(0, current - previous)


def _local_snapshot():
    """Read live PIDs independently of the slower Docker sampler."""
    from flotilla.telemetry.runs import pid_alive

    try:
        uptime = local_uptime()
    except (ValueError, IndexError):
        uptime = None
    try:
        pids = local_pids()
    except OSError:
        pids = ()
    live = {pid for pid in pids if pid_alive(pid)}
    return local_boot_id() or None, uptime, live


class AttributionHistory:
    """Retain ownership and last readings for OOMs observed after process exit."""

    def _init_history(self, started_epoch):
        from flotilla.telemetry.runs import ACTIVE_STATES

        self.started_epoch = _time.time() if started_epoch is None else started_epoch
        self.cache: dict[tuple[str | None, int], CachedProc] = {
            (None, run["pid"]): self._run_sample(run, self.started_epoch)
            for run in self.log.board["runs"].values()
            if run["state"] in ACTIVE_STATES and run.get("pid")
        }
        _trim(self.cache, self.started_epoch, CachedProc.priority)
        self.container_cache: dict[
            tuple[str | None, str], tuple[int | None, float]
        ] = {}

    def _run_sample(self, run, now):
        """Recover local ownership when the tracked PID has no process sample."""
        sid = run["session"]
        return CachedProc(
            None,
            run["pid"],
            sid,
            self.log.name_of(sid),
            run_id=run["id"],
            run_name=run["name"],
            seen_at=now,
        )

    def record_processes(
        self,
        host: str | None,
        procs: dict[int, Proc],
        comms: dict[int, str],
        serve_tree: set[int] = frozenset(),
        *,
        now: float | None = None,
    ) -> None:
        """Preserve run ownership across untagged samples, excluding serve's own tree."""
        ts = _time.time() if now is None else now
        for pid, proc in procs.items():
            sid, name = (
                (None, None)
                if pid in serve_tree
                else (proc.flotilla_id, proc.flotilla_name)
            )
            old = self.cache.get((host, pid))
            if (
                old
                and old.run_id is not None
                and old.start in (None, proc.start)
                and pid not in serve_tree
                and sid in (None, old.session_id)
            ):
                sample = old if sid is None else old._replace(session_name=name)
            else:
                sample = CachedProc(host, pid, sid, name)
            comm = comms.get(pid) or (
                os.path.basename(proc.argv[0]) if proc.argv else ""
            )
            self.cache[host, pid] = sample._replace(
                start=proc.start,
                comm=comm,
                cmdline=short_command(proc.argv, comm) if proc.argv or comm else "",
                mem_bytes=proc.mem_bytes,
                seen_at=ts,
            )
        _trim(self.cache, ts, CachedProc.priority)

    def record_containers(
        self,
        host: str | None,
        containers: list[dict],
        stats: dict[str, tuple[int | None, int]] | None = None,
        *,
        now: float | None = None,
    ) -> None:
        """Remember the last measured RSS of each container."""
        ts = _time.time() if now is None else now
        for row in containers:
            if cid := row.get("id"):
                memory = (
                    stats[cid][1] if stats and cid in stats else row.get("mem_bytes")
                )
                self.container_cache[host, cid] = memory, ts
        _trim(self.container_cache, ts, lambda row: row[1])

    def record_run(
        self,
        run_id: str,
        run_name: str,
        session_id: str,
        session_name: str | None,
        pid: int,
        log_path: str | None = None,
        *,
        now: float | None = None,
    ) -> None:
        """Attach a tracked run to a local PID without losing its last reading."""
        ts = _time.time() if now is None else now
        old = self.cache.get((None, pid)) or CachedProc(None, pid, None, None)
        self.cache[None, pid] = old._replace(
            session_id=session_id,
            session_name=self.log.name_of(session_id) or session_name,
            run_id=run_id,
            run_name=run_name,
            start=None,
            seen_at=ts,
        )
        _trim(self.cache, ts, CachedProc.priority)

    def lookup(
        self, host: str | None, pid: int, *, now: float | None = None
    ) -> CachedProc | None:
        """Expire stale samples and follow session renames."""
        entry = self.cache.get((host, pid))
        if (
            entry
            and (_time.time() if now is None else now) - entry.seen_at > _cache_ttl()
        ):
            del self.cache[host, pid]
            return None
        if entry and entry.session_id:
            name = self.log.name_of(entry.session_id)
            if name is not None and name != entry.session_name:
                self.cache[host, pid] = entry = entry._replace(session_name=name)
        return entry

    def _vanished_candidates(self, host, previous, live, now):
        """Rank vanished tracked runs before large processes, ignoring explicit stops."""
        from flotilla.telemetry.runs import ACTIVE_STATES

        board = self.log.board
        stopped = {
            pid
            for stop in board["process_stops"].values()
            if stop.get("host") == host
            for pid in (stop.get("pid"), *(stop.get("pids") or ()))
            if isinstance(pid, int)
        }
        known = {
            row.get("pid")
            for row in board["oom_kills"].values()
            if row.get("host") == host
        }
        candidates = {}
        for pid in previous - live - stopped:
            entry = self.lookup(host, pid, now=now)
            if not entry or not entry.session_id:
                continue
            if entry.run_id is not None:
                run = board["runs"].get(entry.run_id)
                if (run and not _unfinished(run)) or (run is None and pid in known):
                    continue
            elif (entry.mem_bytes or 0) < COUNTER_INFER_MIN_BYTES:
                continue
            candidates[pid] = entry
        if host is None:
            for run in board["runs"].values():
                pid = run.get("pid")
                if (
                    not isinstance(pid, int)
                    or pid in live
                    or pid in stopped
                    or pid in candidates
                ):
                    continue
                if (
                    run["state"] in ACTIVE_STATES
                    and not self.match_run(run)
                    and _unfinished(run)
                ):
                    cached = self.lookup(None, pid, now=now)
                    if cached and not cached.session_id:
                        continue
                    candidates[pid] = cached or self._run_sample(run, now)
        return sorted(
            candidates.values(),
            key=lambda p: (p.run_id is None, -(p.mem_bytes or 0), -p.seen_at, p.pid),
        )

    def match_run(self, run: dict) -> dict | None:
        """Return the matching local board['oom_kills'] row for a tracked run's PID, or None."""
        pid = run.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        started = timestamp(run.get("started_ts"), epoch)
        if started == -math.inf:
            return None
        matched: dict | None = None
        matched_ts = float("-inf")
        for row in self.log.board["oom_kills"].values():
            if row.get("host") is not None or row.get("pid") != pid:
                continue
            row_epoch = timestamp(row.get("occurred_ts") or row.get("ts"), epoch)
            if row_epoch >= started - 5.0 and row_epoch >= matched_ts:
                matched = row
                matched_ts = row_epoch
        return matched

    async def poll_local(
        self,
        *,
        live_pids: set[int],
        boot_id: str | None,
        uptime: float | None,
        docker: str | None = None,
        cgroup_root: Path | None,
    ) -> list[dict]:
        """Observe local counters, including Docker only on the periodic poll."""
        kernel = probe_local_kernel(cgroup_root=cgroup_root)
        if docker is None:
            readings, containers = await kernel, []
        else:
            readings, containers = await asyncio.gather(
                kernel, probe_local_docker_ooms(docker)
            )
        return HostBackend(self.server).observe_oom(
            self,
            live_pids,
            boot_id,
            uptime,
            periodic=docker is not None,
            docker_ooms=containers,
            **readings,
        )

    async def probe_local(self) -> list[dict]:
        """Check local OOMs before evaluating exited tracked runs."""
        root = getattr(getattr(self.server, "processes", None), "cgroup_root", None)
        boot, uptime, live = await asyncio.to_thread(_local_snapshot)
        return await self.poll_local(
            boot_id=boot, uptime=uptime, live_pids=live, cgroup_root=root
        )
