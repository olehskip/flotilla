"""What loads the host: processes and docker containers, each attributed to the board session it belongs to."""

import asyncio
import logging
import math
import os
import signal
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from flotilla.infra import subproc
from flotilla.infra.host import live_runner_pid, live_runners
from flotilla.infra.timing import format_duration, seconds
from flotilla.lifecycle import codebase_memory
from flotilla.lifecycle.auto_hibernate import is_sleeping
from flotilla.log import _pick, now_ts
from flotilla.sdk import is_sdk
from flotilla.telemetry import host_telemetry as _telemetry
from flotilla.telemetry.alarm_base import AlertLifecycle
from flotilla.telemetry.host_telemetry import (
    DOCKER_PS,
    Proc,
    children_map,
    container_id,
    container_owner,
    is_shell,
    job_command,
    latest_item,
    local_boot_id,
    local_pids,
    local_uptime,
    parse_docker_ps,
    pinged_by_key,
    proc_stat,
    read_text,
    run_probe,
    session_of_job,
    sort_key,
)
from flotilla.telemetry.runs import ACTIVE_STATES, _newest

if TYPE_CHECKING:
    from flotilla.server import Server

logger = logging.getLogger(__name__)

# Keep the original sampler API for callers of the shared telemetry helpers.
host_cpu_pct = _telemetry.host_cpu_pct
job_trees = _telemetry.job_trees
parse_cpu_line = _telemetry.parse_cpu_line
parse_meminfo = _telemetry.parse_meminfo
short_command = _telemetry.short_command

SAMPLE_SECONDS = seconds("FLOTILLA_PROCESSES_SECONDS", 10)
KILL_SECONDS = seconds("FLOTILLA_PROCESS_KILL_SECONDS", 10)
FORGOTTEN_IDLE_SECONDS = seconds("FLOTILLA_FORGOTTEN_IDLE_SECONDS", 10800)
NO_SUMMARY_SECONDS = seconds("FLOTILLA_NO_SUMMARY_SECONDS", 600)
SUMMARY_MAX = 500

ALERT_KIND = "process_stopped"
# a docker ps slower than this counts as failed
DOCKER_TIMEOUT_SECONDS = 5
# docker stop may take its -t 10 grace plus this before Stop gives up on it
DOCKER_STOP_SLACK_SECONDS = 10

CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
PAGE_BYTES = os.sysconf("SC_PAGE_SIZE")


def machinery_pids(procs: dict[int, Proc], runner_pid: int, children=None) -> set[int]:
    runner = procs.get(runner_pid)
    if runner is None:
        return set()
    if children is None:
        children = children_map(procs)
    found = {runner_pid}
    parent = procs.get(runner.ppid)
    if (
        parent
        and parent.argv
        and os.path.basename(parent.argv[0]) in ("screen", "SCREEN")
        and runner.flotilla_id is not None
        and parent.flotilla_id == runner.flotilla_id
    ):
        found.add(parent.pid)
    level = [child for child in children.get(runner_pid, []) if child not in found]
    return _expand_machinery(procs, children, found, level)


def _expand_machinery(procs, children, found, queue):
    found.update(queue)
    while queue:
        pid = queue.pop()
        for child in children.get(pid, []):
            if child not in found and not is_shell(procs[child].argv):
                found.add(child)
                queue.append(child)
    return found


def format_bytes(n: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    value, unit = float(n), 0
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    tenths = math.floor(value * 10 + 0.5) / 10
    if tenths < 10:
        text = f"{tenths:.1f}".removesuffix(".0")
    else:
        whole = math.floor(value + 0.5)
        if whole >= 1024 and unit < len(units) - 1:
            whole, unit = 1, unit + 1
        text = str(whole)
    return f"{text} {units[unit]}"


def read_cgroup_stats(root: Path, container: str) -> tuple[int | None, int]:
    scope = root / "system.slice" / f"docker-{container}.scope"
    usage = None
    try:
        for line in (scope / "cpu.stat").read_text().splitlines():
            key, _, value = line.partition(" ")
            if key == "usage_usec":
                usage = int(value)
    except (OSError, ValueError):
        pass
    try:
        memory = int((scope / "memory.current").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        memory = 0
    return usage, memory


def read_pressure() -> tuple[str, str]:
    return read_text("/proc/meminfo"), read_text("/proc/loadavg")


def flotilla_home(env: dict[bytes, bytes]) -> Path:
    raw = env.get(b"FLOTILLA_HOME", b"~/flotilla").decode(errors="replace")
    home = env.get(b"HOME")
    if raw.startswith("~") and home:
        raw = home.decode(errors="replace") + raw[1:]
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(raw)


async def _live_runners(server):
    return await asyncio.to_thread(
        live_runners,
        server.config,
        server.sdk_session_ids(),
        known_pids=server.runner_pids,
    )


class Sampler:
    def __init__(self, server: "Server"):
        self.server = server
        self.backend = _telemetry.HostBackend(server)
        self.latest: dict | None = None
        self.docker = os.environ.get("FLOTILLA_DOCKER", "docker")
        self.cgroup_root = Path(
            os.environ.get("FLOTILLA_CGROUP_ROOT", "/sys/fs/cgroup")
        )
        self.home = server.config.home.resolve()
        self.uid, self.pid = os.getuid(), os.getpid()
        # Cache identity and CPU by (pid, start) so a reused PID starts a fresh sample.
        self.attribution, self.ticks, self.container_usage = {}, {}, {}
        self.uptime = self.host_cpu = None
        self.idle_since, self.runners, self._dead_pids = {}, {}, set()
        self.lock = asyncio.Lock()

    async def run(self) -> None:
        await _telemetry._repeat(
            self.sample,
            SAMPLE_SECONDS,
            logger,
            "process sample failed; sampling goes on",
        )

    async def sample(self) -> None:
        async with self.lock:
            meminfo, loadavg = await asyncio.to_thread(read_pressure)
            sampled = time.time()
            resources = _telemetry.host_resources(meminfo, loadavg, os.cpu_count())
            self.server.resources.sample(
                None, resources, None, now=sampled, interval=SAMPLE_SECONDS
            )
            self.runners = runners = await _live_runners(self.server)
            containers, docker_error = await self.read_docker()
            ids = [row["id"] for row in containers]
            procs, comms, uptime, cpu_line, stats = await asyncio.to_thread(
                self.read_host, ids
            )
            self.latest = self.build(
                runners,
                procs,
                comms,
                uptime,
                meminfo,
                cpu_line,
                containers,
                stats,
                docker_error,
            )
            self.backend.publish(
                resources,
                [item for item in self.latest["items"] if not item["host"]],
                SAMPLE_SECONDS,
                now=sampled,
            )
            if getattr(self.server, "oom", None) is not None:
                live_procs = {
                    pid: proc
                    for pid, proc in procs.items()
                    if pid not in self._dead_pids
                }
                oom = self.backend.record_oom(
                    live_procs,
                    comms,
                    containers,
                    stats=stats,
                    serve_tree=self._serve_tree,
                )
                boot_id = await asyncio.to_thread(local_boot_id) or None
                await oom.poll_local(
                    live_pids=set(live_procs),
                    boot_id=boot_id,
                    uptime=uptime,
                    docker=self.docker,
                    cgroup_root=self.cgroup_root,
                )
            jobs = {
                pid: procs[pid]
                for item in self.latest["items"]
                if item["owner"] == "flotilla" and not item.get("host")
                for pid in item["pids"]
            }
            await self.server.files.sample(procs, jobs)

    async def read_docker(self) -> tuple[list[dict], str | None]:
        try:
            code, out, err = await run_probe(
                [self.docker, *DOCKER_PS], DOCKER_TIMEOUT_SECONDS
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            return [], "docker not found"
        except TimeoutError:
            return [], f"docker ps failed: timed out after {DOCKER_TIMEOUT_SECONDS} s"
        if code:
            first = subproc.first_line(err, f"exit {code}")
            return [], f"docker ps failed: {first}"
        return parse_docker_ps(out), None

    def readings(self, uptime):
        """Skip disappearing processes and refresh attribution only for new identities."""
        attribution, dead = {}, set()
        for pid in local_pids():
            try:
                proc, stat = _read_process(pid, uptime)
            except (OSError, ValueError, IndexError):
                continue
            if stat.dead:
                dead.add(pid)
            key = pid, stat.start
            identity = self.attribution.get(key) or self.read_attribution(pid, proc.uid)
            attribution[key] = identity
            sid, name, container = identity
            yield (
                proc._replace(flotilla_id=sid, flotilla_name=name, container=container),
                stat.used,
                stat.comm,
            )
        self.attribution, self._dead_pids = attribution, dead

    def read_host(
        self, container_ids: list[str]
    ) -> tuple[
        dict[int, Proc], dict[int, str], float, str, dict[str, tuple[int | None, int]]
    ]:
        uptime = local_uptime()
        procs, self.ticks, comms = self.backend.sample_processes(
            self.readings(uptime), uptime, self.uptime, CLOCK_TICKS, self.ticks
        )
        self.uptime = uptime
        stats = {
            container: read_cgroup_stats(self.cgroup_root, container)
            for container in container_ids
        }
        return procs, comms, uptime, read_text("/proc/stat"), stats

    def read_attribution(
        self, pid: int, uid: int
    ) -> tuple[str | None, str | None, str | None]:
        container = container_id(read_text(f"/proc/{pid}/cgroup"))
        if uid != self.uid:
            return None, None, container
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            return None, None, container
        env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
        flotilla_id = env.get(b"FLOTILLA_ID")
        if not flotilla_id or flotilla_home(env) != self.home:
            return None, None, container
        name = env.get(b"FLOTILLA_NAME")
        return (
            flotilla_id.decode(errors="replace"),
            name.decode(errors="replace") if name else None,
            container,
        )

    def build(
        self,
        runners: Mapping[str, int],
        procs: dict[int, Proc],
        comms: dict[int, str],
        uptime: float,
        meminfo: str,
        cpu_line: str,
        containers: list[dict],
        stats: dict[str, tuple[int | None, int]],
        docker_error: str | None,
    ) -> dict:
        server, board = self.server, self.server.log.board
        # Serve's inherited environment must never make it a session job.
        children = children_map(procs)
        self._serve_tree = ancestors(procs, self.pid)
        self._serve_tree.update(
            _telemetry._walk(children, list(children.get(self.pid, ())), set())
        )
        procs = procs.copy()
        for pid in self._serve_tree:
            procs[pid] = procs[pid]._replace(flotilla_id=None, flotilla_name=None)
        roots = [
            pid
            for pid, proc in procs.items()
            if codebase_memory.is_machinery_argv(proc.argv)
        ]
        machinery = _expand_machinery(procs, children, set(), roots)
        for _, runner_pid in _session_runners(server, runners):
            machinery |= machinery_pids(procs, runner_pid, children)
        remote = server.remote
        sampled, self.container_usage = _telemetry.sample_containers(
            containers, self.container_usage, time.monotonic(), stats=stats
        )
        items = self.backend.jobs(procs, comms, sampled, machinery)
        items.extend(remote.items())
        now = time.time()
        idle = self.idle_sessions(now)
        from flotilla.telemetry.remote_processes import PING_SECONDS

        pinged = pinged_by_key(board)
        for item in items:
            run = _telemetry._attribute(server, item, idle, now, FORGOTTEN_IDLE_SECONDS)
            self.describe(
                item, remote.procs_of(item["host"]) if item["host"] else procs, run
            )
            item["pinged_ts"], item["ping_seconds"] = (
                pinged.get(item["key"]),
                PING_SECONDS,
            )
        items.sort(key=sort_key)
        host, self.host_cpu = _telemetry._host_summary(
            self.host_cpu, cpu_line, os.cpu_count(), meminfo
        )
        return {
            "sampled_ts": now_ts(),
            "interval_seconds": SAMPLE_SECONDS,
            "host": host,
            "items": items,
            "forgotten": sum(1 for item in items if item["forgotten"] is not None),
            "docker_error": docker_error,
            "remote": remote.entries(),
        }

    def idle_sessions(self, now: float) -> dict[str, float]:
        server = self.server
        idle = {}
        for name, session in server.log.board["sessions"].items():
            if is_sleeping(session) or (
                session["running"]
                and server.board_status(name, session) == "idle"
                and not server.board_background_tasks(name, session)
                and not server.board_running_subagents(name, session)
            ):
                idle[session["id"]] = self.idle_since.get(session["id"], now)
        self.idle_since = idle
        return idle

    def describe(self, item: dict, procs: dict[int, Proc], run=None) -> None:
        server, board = self.server, self.server.log.board
        pids = item["pids"]
        best = None
        if pids:
            children = children_map({pid: procs[pid] for pid in pids})
            depth, queue = {item["pid"]: 0}, [item["pid"]]
            for parent in queue:
                for child in children.get(parent, []):
                    if child not in depth:
                        depth[child] = depth[parent] + 1
                        queue.append(child)
            summaries = board["process_summaries"]
            prefix = f"{item['host']}/" if item["host"] else ""
            for pid in pids:
                found = summaries.get(f"{prefix}{pid}:{procs[pid].start}")
                if found is None or found["session"] != item["session_id"]:
                    continue
                rank = (-depth.get(pid, len(pids)), found["ts"])
                if best is None or rank >= best[0]:
                    best = (rank, found["summary"])
        if run is not None:
            item["run"] = {
                **_pick(run, "id name state"),
                "progress": _newest(server, run)["progress"],
            }
        item["summary"] = best[1] if best else run["name"] if run else None
        item["no_summary"] = item["summary"] is None and (
            item["heavy"] or (item["age_seconds"] or 0) >= NO_SUMMARY_SECONDS
        )

    def jobs_of(self, session_id: str) -> list[dict]:
        items = self.latest["items"] if self.latest is not None else []
        return [
            item
            for item in items
            if item["owner"] == "flotilla" and item["session_id"] == session_id
        ]

    def reply(self) -> dict:
        if self.latest is not None:
            return self.latest
        return {
            "sampled_ts": None,
            "interval_seconds": SAMPLE_SECONDS,
            "host": None,
            "items": [],
            "forgotten": None,
            "docker_error": None,
            "remote": [],
        }


def ancestors(procs: dict[int, Proc], pid: int) -> set[int]:
    found: set[int] = set()
    while pid in procs and pid > 1 and pid not in found:
        found.add(pid)
        pid = procs[pid].ppid
    return found


def partial_stop_text(stop: dict) -> str:
    pids = ", ".join(str(pid) for pid in stop.get("term_pids", []))
    sent = f"Sent SIGTERM to {pids}." if pids else "No SIGTERM delivery was confirmed."
    return f"{sent} Withheld SIGKILL: {stop['reason']}."


def notice_text(stop: dict) -> str:
    ran = format_duration(stop.get("age_seconds"))
    memory = format_bytes(stop.get("mem_bytes") or 0)
    where = f" on {stop['host']}" if stop.get("host") else ""
    if stop["kind"] == "container":
        what = (
            f"container `{stop['name']}` ({stop['image']}{where}, ran {ran}, {memory})"
        )
    else:
        what = f"`{stop['command']}` (pid {stop['pid']}{where}, ran {ran}, {memory})"
    if stop.get("by") == "resource":
        if stop["outcome"] == "partial":
            return f"Flotilla attempted a stop of {what} under critical memory pressure. {partial_stop_text(stop)}"
        return f"Flotilla automatically stopped {what} under critical memory pressure."
    return f"The user stopped {what} from the flotilla board. Do not start it again unless the user asks."


def _read_process(pid: int, uptime: float | None):
    root = Path(f"/proc/{pid}")
    stat = proc_stat((root / "stat").read_bytes().decode(errors="replace"))
    uid = root.stat().st_uid
    cmdline = (root / "cmdline").read_bytes()
    argv = [arg.decode(errors="replace") for arg in cmdline.split(b"\0")[:-1]]
    if uptime is None:
        uptime = local_uptime()
    return stat.process(pid, uid, argv, uptime, CLOCK_TICKS, PAGE_BYTES), stat


def read_one(pid: int, uptime: float | None = None) -> Proc | None:
    try:
        proc, stat = _read_process(pid, uptime)
        return None if stat.dead else proc
    except (OSError, ValueError, IndexError):
        return None


def child_pids(pid: int) -> list[int]:
    found = []
    for path in Path(f"/proc/{pid}/task").glob("*/children"):
        try:
            found += [int(each) for each in path.read_text().split()]
        except (OSError, ValueError):
            continue
    return sorted(set(found))


def read_tree(root: int) -> dict[int, Proc]:
    uptime = local_uptime()
    procs: dict[int, Proc] = {}
    queue = [root]
    while queue:
        pid = queue.pop()
        if pid in procs or (proc := read_one(pid, uptime)) is None:
            continue
        procs[pid] = proc
        queue += child_pids(pid)
    return procs


def chain_up(pid: int) -> list[int]:
    chain: list[int] = []
    while pid > 1 and pid not in chain and (proc := read_one(pid)) is not None:
        chain.append(pid)
        pid = proc.ppid
    return chain


def _runner_id(server, name, session):
    """Resolve the current SDK session before falling back to its saved ID."""
    if is_sdk(session):
        return server.log.session_ids.get(name) or session.get("session_id")


def _session_runners(server, runners):
    """Match SDK sessions to their live runner PIDs."""
    for name, session in server.log.board["sessions"].items():
        sid = _runner_id(server, name, session)
        runner_pid = runners.get(sid) if sid is not None else None
        if runner_pid is not None:
            yield name, runner_pid


def machinery_of(server: "Server", runners: Mapping[str, int]) -> dict[int, str]:
    owners: dict[int, str] = {}
    for name, runner_pid in _session_runners(server, runners):
        for pid in machinery_pids(read_tree(runner_pid), runner_pid):
            owners.setdefault(pid, name)
    return owners


def is_gone(pid: int, start: int) -> bool:
    proc = read_one(pid)
    return proc is None or proc.start != start


def signal_if_same(pid: int, start: int, sig: int) -> bool:
    if is_gone(pid, start):
        return False
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


# The registration confirmed by a manual run stop, scoped to this request.
RUN_STOP: ContextVar[dict | None] = ContextVar("run_stop", default=None)

# The stop ids a running bulk stop logged; set by held_stops for the stops it runs.
BULK_STOPS: ContextVar[set[str] | None] = ContextVar("bulk_stops", default=None)


@contextmanager
def held_stops(server: "Server") -> Iterator[None]:
    held: set[str] = set()
    token = BULK_STOPS.set(held)
    try:
        yield
    finally:
        BULK_STOPS.reset(token)
        server.held_stops -= held


def log_stop(server: "Server", fields: dict) -> str:
    stop_id = f"p{server.log.made['process_stop'] + 1}"
    held = BULK_STOPS.get()
    if held is not None:
        held.add(stop_id)
        server.held_stops.add(stop_id)
    server.log.append({"type": "process_stop", "id": stop_id, "by": "user", **fields})
    return stop_id


def resource_stop_processes(
    sampler: Sampler, tree: dict[int, Proc], expected_session: str
) -> bool:
    from flotilla.drivers import DRIVERS

    protected = {
        *(command for cls in DRIVERS.values() for command in cls.PROCESS_NAMES),
        "flotilla",
        "flotilla.runner",
        "screen",
        "SCREEN",
        codebase_memory.BINARY_NAME,
    }
    for proc in tree.values():
        if any(Path(arg).name in protected for arg in proc.argv[:3]):
            return False
        sid, _, _ = sampler.read_attribution(proc.pid, proc.uid)
        if proc.uid != os.getuid() or sid != expected_session:
            return False
    return True


async def stop_process(
    server: "Server", pid: int, start: int, *, expected_session: str | None = None
) -> dict:
    from flotilla import control

    root = read_one(pid)
    if root is None:
        raise control.Unknown(f"no process {pid}")
    if root.uid != os.getuid():
        raise control.Refused(f"pid {pid} belongs to another user")
    if root.start != start:
        raise control.Refused(f"pid {pid} is no longer the process listed")
    serve_pid = os.getpid()
    if pid == serve_pid:
        raise control.Refused(f"pid {pid} is flotilla serve")
    tree = read_tree(pid)
    if serve_pid in tree:
        raise control.Refused(f"the tree of pid {pid} holds flotilla serve")
    if codebase_memory.is_machinery_argv(root.argv):
        raise control.Refused(f"pid {pid} is {codebase_memory.SERVER_NAME} machinery")
    if any(codebase_memory.is_machinery_argv(proc.argv) for proc in tree.values()):
        raise control.Refused(
            f"the tree of pid {pid} holds {codebase_memory.SERVER_NAME} machinery"
        )
    try:
        machinery = machinery_of(server, await _live_runners(server))
    except (OSError, TimeoutError) as error:
        raise control.Refused(
            "could not verify session machinery before stopping"
        ) from error
    if pid in machinery:
        raise control.Refused(
            f"pid {pid} is part of session {machinery[pid]}'s machinery; stop the session instead"
        )
    held = next((machinery[each] for each in sorted(tree) if each in machinery), None)
    if held is not None:
        raise control.Refused(f"the tree of pid {pid} holds session {held}'s machinery")
    flotilla_id, _, _ = server.processes.read_attribution(pid, root.uid)
    if expected_session is not None and (
        session_of_job(server, flotilla_id) != expected_session
        or pid not in tree
        or tree[pid].start != start
        or not resource_stop_processes(server.processes, tree, expected_session)
    ):
        raise control.Refused(
            f"the tree of pid {pid} is no longer an eligible job of this session"
        )
    listed = latest_item(server, f"{pid}:{start}")
    starts = {each: proc.start for each, proc in tree.items()}
    session = session_of_job(server, flotilla_id)
    cpu = listed["cpu_pct"] if listed else None
    command = job_command(tree, pid, children_map(tree), {})
    memory = sum(proc.mem_bytes for proc in tree.values())
    run = RUN_STOP.get()
    if run is not None and (
        server.log.board["runs"].get(run["id"]) is not run
        or run["state"] not in ACTIVE_STATES
    ):
        raise control.Refused("run is not stoppable")
    term_pids = [
        each
        for each, each_start in starts.items()
        if signal_if_same(each, each_start, signal.SIGTERM)
    ]
    reason, outcome = None, "terminated"
    deadline = time.monotonic() + KILL_SECONDS
    while alive := {each: s for each, s in starts.items() if not is_gone(each, s)}:
        if time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            continue
        # Survivors may have forked after TERM. Check the new children before including them.
        for each in list(alive):
            for child, proc in read_tree(each).items():
                if (
                    child in starts
                    or proc.uid != os.getuid()
                    or codebase_memory.is_machinery_argv(proc.argv)
                ):
                    continue
                if expected_session is None or resource_stop_processes(
                    server.processes, {child: proc}, expected_session
                ):
                    starts[child] = alive[child] = proc.start
        if expected_session is not None:
            try:
                current = machinery_of(server, await _live_runners(server))
            except (OSError, TimeoutError):
                reason = "could not recheck session machinery"
            else:
                for each, each_start in alive.items():
                    proc = read_one(each)
                    if proc is None or proc.start != each_start:
                        continue
                    if each in current or not resource_stop_processes(
                        server.processes, {each: proc}, expected_session
                    ):
                        reason = (
                            f"pid {each} is no longer an eligible job after SIGTERM"
                        )
                        break
        if reason is None:
            for each, each_start in alive.items():
                signal_if_same(each, each_start, signal.SIGKILL)
        outcome = "partial" if reason else "killed"
        break
    detail = (
        {"term_pids": sorted(term_pids), "reason": reason} if reason is not None else {}
    )
    return _telemetry.HostBackend(server).stopped_process(
        session,
        starts,
        outcome,
        detail,
        pid=pid,
        start=start,
        command=command,
        age_seconds=root.age_seconds,
        mem_bytes=memory,
        cpu_pct=cpu,
        resource=expected_session is not None and run is None,
    )


async def stop_container(
    server: "Server", container: str, *, expected_session: str | None = None
) -> dict:
    from flotilla import control

    sampler = server.processes
    # A failing docker ps lists nothing, so the container is unknown; the page shows docker's error.
    containers, _ = await sampler.read_docker()
    wanted = container.strip().lower()
    for found in containers:
        cid = found["id"]
        if wanted and (cid == wanted or len(wanted) >= 12 and cid.startswith(wanted)):
            break
    else:
        raise control.Unknown(f"no container {container}")
    full, labels = found["id"], found["labels"]
    if container_owner(labels) != "flotilla":
        raise control.Refused(f"container {full[:12]} has no flotilla label")
    session = _telemetry._container_session(server, labels)
    if expected_session is not None and session != expected_session:
        raise control.Refused(
            f"container {full[:12]} is no longer attributed to this session"
        )
    try:
        process = await subproc.spawn(
            [sampler.docker, "stop", "-t", "10", full], stdout=subproc.DEVNULL
        )
    except OSError:
        raise control.Failed("docker stop failed: docker not found")
    limit = 10 + DOCKER_STOP_SLACK_SECONDS
    result = await subproc.communicate(process, limit, reap_on_cancel=False)
    if result is None:
        raise control.Failed(f"docker stop failed: timed out after {limit} s")
    if process.returncode != 0:
        _, err = result
        first = subproc.first_line(
            err.decode(errors="replace"), f"exit {process.returncode}"
        )
        raise control.Failed(f"docker stop failed: {first}")
    _, memory = read_cgroup_stats(sampler.cgroup_root, full)
    listed = latest_item(server, f"c:{full[:12]}")
    return _telemetry.HostBackend(server).stopped_container(
        session, found, memory, listed, expected_session
    )


def describe_process(server: "Server", name: str, pid: int, summary: str) -> dict:
    from flotilla import control

    if isinstance(pid, bool) or not isinstance(pid, int):
        raise control.Refused("pid must be an integer")
    session = server.log.board["sessions"][name]
    proc = read_one(pid)
    if proc is None:
        raise control.Refused(f"no process {pid}")
    sampler = server.processes
    not_yours = control.Refused(f"pid {pid} is not one of your jobs")
    if codebase_memory.is_machinery_argv(proc.argv):
        raise not_yours
    flotilla_id, _, container = sampler.read_attribution(pid, proc.uid)
    if flotilla_id != session["id"] or container is not None:
        raise not_yours
    chain = chain_up(pid)
    serve_pid = os.getpid()
    if serve_pid in chain or pid in chain_up(serve_pid):
        raise not_yours
    sid = _runner_id(server, name, session)
    runner_pid = sampler.runners.get(sid) if sid is not None else None
    if runner_pid is None and sid is not None:
        runner_pid = live_runner_pid(
            server.config, sid, known_pid=server.runner_pids.get(sid)
        )
    if (
        runner_pid is not None
        and runner_pid in chain
        and pid in machinery_pids(read_tree(runner_pid), runner_pid)
    ):
        raise not_yours
    return _telemetry._record_summary(
        server, session, pid, proc.start, _telemetry._summary(summary, SUMMARY_MAX)
    )


def processes_tool(server: "Server", name: str) -> dict:
    latest = server.processes.latest
    if latest is None:
        return {
            "sampled_ts": None,
            "host": dict.fromkeys(_telemetry.HOST_FIELDS),
            "jobs": [],
            "remote": [],
        }
    session_id = server.log.board["sessions"][name]["id"]
    shown = "key host pid container command age_seconds cpu_pct mem_bytes forgotten summary no_summary"
    jobs = [_pick(item, shown) for item in server.processes.jobs_of(session_id)]
    remote = [
        {key: value for key, value in entry.items() if key != "docker_error"}
        for entry in latest["remote"]
    ]
    return {
        "sampled_ts": latest["sampled_ts"],
        "host": latest["host"],
        "jobs": jobs,
        "remote": remote,
    }


async def deliver_process_stops(server: "Server") -> None:
    await AlertLifecycle(server, ALERT_KIND).deliver_jobs(
        "process_stop", notice_text, server.held_stops
    )
