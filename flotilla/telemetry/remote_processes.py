"""Jobs that sessions start on other hosts over ssh: the records the ssh shim writes, and serve's poll of those hosts."""

import asyncio
import fnmatch
import logging
import math
import os
import re
import shlex
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from flotilla.infra.subproc import first_line
from flotilla.infra.timing import seconds
from flotilla.log import _pick, now_ts
from flotilla.telemetry import host_telemetry as _telemetry
from flotilla.telemetry.alarm_base import AlertLifecycle
from flotilla.telemetry.host_telemetry import (
    DOCKER_PS,
    EXITED_PS,
    JOURNAL_ARGS,
    Proc,
    container_id,
    is_shell,
    local_boot_id,
    parse_cpu_line,
    parse_docker_inspect_oom,
    parse_docker_ps,
    proc_stat,
    run_probe,
)
from flotilla.telemetry.processes import SAMPLE_SECONDS

if TYPE_CHECKING:
    from flotilla.server import Server

logger = logging.getLogger(__name__)

REMOTE_SECONDS = seconds("FLOTILLA_REMOTE_PROCESSES_SECONDS", 60)
REMOTE_TIMEOUT_SECONDS = seconds("FLOTILLA_REMOTE_TIMEOUT_SECONDS", 20)
REMOTE_HOST_SECONDS = seconds("FLOTILLA_REMOTE_HOST_SECONDS", 86400)
PING_SECONDS = seconds("FLOTILLA_PROCESS_PING_SECONDS", 10)
STOP_SLACK_SECONDS = seconds("FLOTILLA_REMOTE_STOP_SLACK_SECONDS", 20)
PING_KIND = "process_ping"
SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")
# Characters a known_hosts path may not hold: ssh splits UserKnownHostsFile on whitespace, reads quotes and backslashes,
# and expands %-tokens and ${VAR}.
UNSAFE_KNOWN_HOSTS = re.compile(r"[\s\x00-\x1f\x7f\"'\\%$]")
PROC_LINE = re.compile(
    r"/proc/(\d+)/(stat|status|environ|cgroup|cmdline):(.*)", re.DOTALL
)

# The scan reads only tagged processes. Shell helpers are shared by scan, stop and describe.
_SHELL_READ = r"""
read_line() { _v=; { IFS= read -r _v < "$1"; } 2>/dev/null; printf '%s' "$_v"; }
json_field() {
    _fv=
    case "$1" in
        *"\"$2\":\""*) _fv=${1#*"\"$2\":\""};;
        *"\"$2\": \""*) _fv=${1#*"\"$2\": \""};;
        *) return 0;;
    esac
    _fv=${_fv%%\"*}
}
"""
_SHELL_START = r"""
start_of() {
    _s=$(read_line /proc/$1/stat)
    [ -n "$_s" ] || return 0
    _s=${_s##*) }
    set -- $_s
    case "$1" in Z|X) return 0;; esac
    shift 19
    printf '%s' "$1"
}
"""
SCAN_SCRIPT = (
    _SHELL_READ
    + r"""
scan() {
    echo "boot $(read_line /proc/sys/kernel/random/boot_id)"
    echo "ticks $(getconf CLK_TCK 2>/dev/null)"
    echo "pagesize $(getconf PAGESIZE 2>/dev/null)"
    echo "cpus $(getconf _NPROCESSORS_ONLN 2>/dev/null)"
    echo "loadavg $(read_line /proc/loadavg)"
    _u=$(read_line /proc/uptime)
    echo "uptime ${_u%% *}"
    while IFS= read -r _l; do
        case "$_l" in "cpu "*) echo "cpu $_l"; break;; esac
    done < /proc/stat
    while IFS= read -r _l; do
        case "$_l" in MemTotal:*|MemAvailable:*|MemFree:*|SwapTotal:*|SwapFree:*) echo "meminfo $_l";; esac
    done < /proc/meminfo
    echo "procs"
    _stat= _status= _environ= _cgroup= _cmdline=
    for _f in $(grep -l -s FLOTILLA_ID= /proc/[0-9]*/environ); do
        _d=${_f%/environ}
        _stat="$_stat $_d/stat"
        _status="$_status $_d/status"
        _environ="$_environ $_f"
        _cgroup="$_cgroup $_d/cgroup"
        _cmdline="$_cmdline $_d/cmdline"
    done
    if [ -n "$_stat" ]; then
        grep -H -s '' $_stat
        grep -H -s '^Uid:' $_status
        grep -a -z -H -s -E '^(FLOTILLA_ID|FLOTILLA_NAME|FLOTILLA_HOME)=' $_environ | tr '\000' '\n'
        grep -H -s 'docker-' $_cgroup
        grep -a -z -H -s '' $_cmdline | tr '\000' '\n'
    fi
    echo "procs_end"
    _root=${FLOTILLA_CGROUP_ROOT:-/sys/fs/cgroup}
    while read -r _k _v; do
        case "$_k" in oom_kill) echo "oom_vmstat $_v"; break;; esac
    done < /proc/vmstat 2>/dev/null
    _uid=$(id -u 2>/dev/null)
    if [ -n "$_uid" ] && [ -r "$_root/user.slice/user-$_uid.slice/memory.events" ]; then
        while read -r _k _v; do
            case "$_k" in oom_kill) echo "oom_cgroup $_v"; break;; esac
        done < "$_root/user.slice/user-$_uid.slice/memory.events" 2>/dev/null
    fi
    _kt=
    command -v timeout >/dev/null 2>&1 && _kt="timeout 3"
    if _log=$($_kt journalctl @journal@ 2>/dev/null) &&
        printf '%s\n' "$_log" | grep -v '^-- ' | grep -q '[^[:space:]]'; then
        _ksrc=journalctl
    elif _log=$($_kt dmesg 2>/dev/null); then
        _ksrc=dmesg
    else
        _ksrc=none
    fi
    echo "oom_klog_source $_ksrc"
    if [ "$_ksrc" != none ]; then
        printf '%s\n' "$_log" | grep -iE 'Out of memory:[[:space:]]+Kill(ed)? process' | sed 's/^/oom_klog /'
    fi
    if ! command -v docker >/dev/null 2>&1; then
        echo "docker_error docker not found"
        return 0
    fi
    _t=
    command -v timeout >/dev/null 2>&1 && _t="timeout 5"
    if ! _out=$($_t docker @running@ 2>&1); then
        _first=$(printf '%s\n' "$_out" | sed -n '/[^[:space:]]/{p;q;}')
        echo "docker_error docker ps failed: ${_first:-exit status}"
        return 0
    fi
    printf '%s\n' "$_out" | while IFS= read -r _l; do
        [ -n "$_l" ] || continue
        echo "docker $_l"
        json_field "$_l" ID
        _id=$_fv
        case "$_id" in *[!0-9a-f]*|'') continue;; esac
        _scope="$_root/system.slice/docker-$_id.scope"
        _usage=
        while read -r _k _v; do
            case "$_k" in usage_usec) _usage=$_v; break;; esac
        done < "$_scope/cpu.stat" 2>/dev/null
        _mem=$(read_line "$_scope/memory.current")
        echo "cgroup_stats $_id ${_usage:--} ${_mem:--}"
    done
    if _exited=$($_t docker @exited@ 2>/dev/null); then
        _ids=$(printf '%s\n' "$_exited" | while IFS= read -r _el; do
            json_field "$_el" State
            case "$_fv" in exited|dead|Exited|Dead) ;; *) continue;; esac
            case "$_el" in *flotilla.id*|*flotilla.session*) ;; *) continue;; esac
            json_field "$_el" ID
            case "$_fv" in *[!0-9a-f]*|'') continue;; esac
            printf '%s\n' "$_fv"
        done)
        if [ -n "$_ids" ]; then
            $_t docker inspect --format '{{json .}}' $_ids 2>/dev/null | sed '/^$/d; s/^/docker_oom_inspect /'
        fi
    fi
}
case "$1" in
    scan) scan;;
esac
""".replace("@running@", shlex.join(DOCKER_PS))
    .replace("@exited@", shlex.join(EXITED_PS))
    .replace("@journal@", shlex.join(JOURNAL_ARGS))
)


class Record(NamedTuple):
    host: str
    user: str
    port: int | None
    identities: list[str]
    identities_only: str
    session: str
    ts: float
    known_hosts: tuple[str, ...] = ()


class RemoteProc(NamedTuple):
    home: str | None
    used: int
    comm: str


def host_patterns() -> list[str]:
    raw = os.environ.get("FLOTILLA_SSH_HOSTS", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def host_allowed(host: str, patterns: list[str]) -> bool:
    return any(
        fnmatch.fnmatchcase(host.lower(), pattern.lower()) for pattern in patterns
    )


def parse_record(text: str, patterns: list[str]) -> Record | None:
    fields, identities, known_hosts = {}, [], []
    for line in text.splitlines():
        if line == "end":
            break
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "identity":
            if value:
                identities.append(value)
        elif key == "known_hosts":
            if value.startswith("/") and not UNSAFE_KNOWN_HOSTS.search(value):
                known_hosts.append(value)
        else:
            fields[key] = value
    else:
        return None
    host = fields.get("host", "").lower()
    user = fields.get("user", "")
    if not SAFE_NAME.fullmatch(host) or not host_allowed(host, patterns):
        return None
    if user and not SAFE_NAME.fullmatch(user):
        return None
    port = None
    if fields.get("port"):
        if not fields["port"].isdecimal() or not 1 <= int(fields["port"]) <= 65535:
            return None
        port = int(fields["port"])
    if any(not identity.startswith("/") for identity in identities):
        return None
    try:
        ts = float(fields.get("ts", ""))
    except ValueError:
        return None
    only = fields.get("identities_only", "").lower()
    return Record(
        host=host,
        user=user,
        port=port,
        identities=identities,
        identities_only=only if only in ("yes", "no") else "",
        session=fields.get("session", ""),
        ts=ts,
        known_hosts=tuple(known_hosts),
    )


def read_records(folder: Path, patterns: list[str]) -> dict[str, Record]:
    found: dict[str, Record] = {}
    try:
        paths = sorted(folder.iterdir())
    except OSError:
        return found
    for path in paths:
        try:
            if not path.is_file():
                continue
            text = path.read_text(errors="replace")
        except OSError:
            continue
        record = parse_record(text, patterns)
        if record and (record.host not in found or record.ts > found[record.host].ts):
            found[record.host] = record
    return found


def ssh_argv(ssh: str, record: Record, *command: str) -> list[str]:
    argv = [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if record.port is not None:
        argv += ["-p", str(record.port)]
    if record.user:
        argv += ["-l", record.user]
    for identity in record.identities:
        argv += ["-i", identity]
    if record.identities_only:
        argv += ["-o", f"IdentitiesOnly={record.identities_only}"]
    known = [path for path in record.known_hosts if readable_file(path)]
    if known:
        argv += ["-o", "UserKnownHostsFile=" + " ".join(known)]
    return [*argv, record.host, *command]


def readable_file(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.R_OK)


def ssh_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("FLOTILLA_ID", "FLOTILLA_NAME")
    }
    env["FLOTILLA_SSH_SHIM"] = "1"
    return env


async def _ssh(ssh, record, script, timeout, *command):
    """Run one SSH probe, preserving separate scan and control diagnostics."""
    from flotilla import control

    argv = ssh_argv(ssh, record, "sh", "-s", "--", *command)
    scan = command == ("scan",)
    prefix = "" if scan else f"ssh to {record.host} failed: "
    try:
        code, out, err = await run_probe(argv, timeout, script=script, env=ssh_env())
    except TimeoutError:
        raise control.Failed(f"{prefix or 'ssh '}timed out after {timeout:g} s")
    except OSError as error:
        raise control.Failed(f"{prefix or 'ssh failed: '}{error.strerror or error}")
    if code:
        fallback = f"ssh exited with {code}" if scan else f"exit status {code}"
        raise control.Failed(prefix + first_line(err, fallback))
    if not scan and not out.strip():
        raise control.Failed(prefix + first_line(err, "the script printed nothing"))
    return out, err


_SCAN_FIELDS = ("boot", "ticks", "cpus", "uptime", "cpu_line", "docker_error")


def read_scan(text: str) -> tuple[dict, dict[int, "RemoteProc"]]:
    result: dict = {
        **dict.fromkeys(_SCAN_FIELDS),
        "loadavg": "",
        "procs": {},
        "oom_vmstat": None,
        "oom_cgroup": None,
        "oom_klog_source": "none",
        "oom_klog": [],
        "docker_ooms": [],
    }
    pagesize = 4096
    meminfo, docker_lines, stats, files = [], [], {}, {}
    in_procs = False
    last_arg: list[str] | None = None
    # Only newlines end lines: argv words and environ values may hold other line breaks.
    for line in text.split("\n"):
        if in_procs:
            if line == "procs_end":
                in_procs = False
                continue
            match = PROC_LINE.match(line)
            if match is None:
                # an argv word with a newline in it goes on in this line
                if last_arg:
                    last_arg[-1] += "\n" + line
                continue
            pid, name, rest = int(match.group(1)), match.group(2), match.group(3)
            found = files.setdefault(
                pid, {"stat": None, "uid": None, "env": {}, "cgroup": [], "argv": []}
            )
            last_arg = None
            if name == "stat":
                found["stat"] = rest
            elif name == "status":
                parts = rest.split()
                if len(parts) > 1 and parts[1].isdecimal():
                    found["uid"] = int(parts[1])
            elif name == "environ":
                key, sep, value = rest.partition("=")
                if sep:
                    found["env"][key] = value
            elif name == "cgroup":
                found["cgroup"].append(rest)
            else:
                found["argv"].append(rest)
                last_arg = found["argv"]
            continue
        kind, _, rest = line.partition(" ")
        try:
            if kind == "boot":
                result["boot"] = rest.strip() or None
            elif kind in ("ticks", "cpus", "oom_vmstat", "oom_cgroup"):
                result[kind] = int(rest)
            elif kind == "pagesize":
                pagesize = int(rest)
            elif kind == "uptime":
                result["uptime"] = float(rest)
            elif kind == "cpu":
                parse_cpu_line(rest)
                result["cpu_line"] = rest
            elif kind == "loadavg":
                result["loadavg"] = rest
            elif kind == "meminfo":
                meminfo.append(rest)
            elif line == "procs":
                in_procs = True
            elif kind == "docker":
                docker_lines.append(rest)
            elif kind == "docker_error":
                result["docker_error"] = rest.strip() or "docker failed"
            elif kind == "cgroup_stats":
                container, usage, memory = rest.split()
                stats[container] = (
                    int(usage) if usage.isdecimal() else None,
                    int(memory) if memory.isdecimal() else 0,
                )
            elif kind == "oom_klog_source":
                src = rest.strip()
                if src in ("journalctl", "dmesg", "none"):
                    result["oom_klog_source"] = src
            elif kind == "oom_klog" and rest:
                result["oom_klog"].append(rest)
            elif kind == "docker_oom_inspect":
                result["docker_ooms"].extend(parse_docker_inspect_oom(rest))
        except (ValueError, IndexError):
            continue
    result["meminfo"] = "\n".join(meminfo)
    ticks, uptime = result["ticks"] or 100, result["uptime"]
    extra: dict[int, RemoteProc] = {}
    for pid, raw in sorted(files.items()):
        try:
            stat = proc_stat(raw["stat"] or "")
        except (ValueError, IndexError):
            continue
        if stat.dead or raw["uid"] is None:
            continue
        env = raw["env"]
        result["procs"][pid] = stat.process(
            pid,
            raw["uid"],
            raw["argv"],
            uptime,
            ticks,
            pagesize,
            env=env,
            container=container_id("\n".join(raw["cgroup"])),
        )
        extra[pid] = RemoteProc(
            home=env.get("FLOTILLA_HOME"), used=stat.used, comm=stat.comm
        )
    containers = parse_docker_ps("\n".join(docker_lines))
    for container in containers:
        usage, memory = stats.get(container["id"], (None, 0))
        container.update(usage_usec=usage, mem_bytes=memory)
    result["containers"] = containers
    return result, extra


def parse_scan(text: str) -> dict:
    scan, _ = read_scan(text)
    return {
        key: scan[key]
        for key in (*_SCAN_FIELDS, "loadavg", "meminfo", "procs", "containers")
    }


def docker_run_name(argv: list[str]) -> str | None:
    if argv and is_shell(argv) and len(argv) > 1:
        argv = argv[1:]
    if not argv or os.path.basename(argv[0]) != "docker":
        return None
    words = argv[1:]
    if words[:1] == ["container"]:
        words = words[1:]
    if words[:1] != ["run"]:
        return None
    words = words[1:]
    for index, word in enumerate(words):
        if word == "--":
            break
        if word == "--name" and index + 1 < len(words):
            return words[index + 1]
        if word.startswith("--name="):
            return word.removeprefix("--name=")
    return None


_ENTRY_FIELDS = (
    "sampled_ts",
    "error",
    "error_since",
    "this_host",
    *_telemetry.HOST_FIELDS,
    "docker_error",
)


def blank_entry(record: Record) -> dict:
    return {
        "record": record,
        **dict.fromkeys(_ENTRY_FIELDS),
        "logged_error": None,
        "this_host": False,
        "items": [],
        "procs": {},
        "found_items": False,
        "ticks": {},
        "uptime": None,
        "host_cpu": None,
        "container_usage": {},
        "next_poll": 0.0,
        "task": None,
    }


class RemotePoller:
    def __init__(self, server: "Server"):
        self.server = server
        self.ssh = os.environ.get("FLOTILLA_SSH", "ssh")
        self.folder = server.config.state / "ssh-hosts"
        home = server.config.home
        self.homes = {
            os.path.normpath(str(home)),
            os.path.normpath(str(home.resolve())),
        }
        self.boot = local_boot_id()
        self.hosts: dict[str, dict] = {}

    async def run(self) -> None:
        try:
            await _telemetry._repeat(
                self.tick,
                min(SAMPLE_SECONDS, REMOTE_SECONDS),
                logger,
                "remote process poll failed; polling goes on",
            )
        finally:
            for entry in self.hosts.values():
                if entry["task"] is not None:
                    entry["task"].cancel()

    async def tick(self) -> None:
        records = await asyncio.to_thread(read_records, self.folder, host_patterns())
        now = time.time()
        for host, record in records.items():
            if host in self.hosts:
                self.hosts[host]["record"] = record
            elif now - record.ts < REMOTE_HOST_SECONDS:
                self.hosts[host] = blank_entry(record)
        for host, entry in list(self.hosts.items()):
            if entry["found_items"] or (
                host in records and now - records[host].ts < REMOTE_HOST_SECONDS
            ):
                continue
            if entry["task"] is not None:
                entry["task"].cancel()
            del self.hosts[host]
            self.server.resources.forget_sample(host)
        moment = time.monotonic()
        for host, entry in self.hosts.items():
            if entry["task"] is None and entry["next_poll"] <= moment:
                entry["next_poll"] = moment + REMOTE_SECONDS
                entry["task"] = asyncio.create_task(self.poll(host))

    async def poll(self, host: str) -> None:
        from flotilla import control

        entry = self.hosts.get(host)
        if entry is None:
            return
        try:
            out, err = await _ssh(
                self.ssh, entry["record"], SCAN_SCRIPT, REMOTE_TIMEOUT_SECONDS, "scan"
            )
            scan, extra = read_scan(out)
            if scan["boot"] is None or scan["uptime"] is None:
                return self.failed(
                    host, entry, first_line(err, "the scan printed nothing")
                )
            self.succeeded(host, entry, scan, extra)
        except control.Failed as error:
            self.failed(host, entry, str(error))
        except Exception:
            logger.exception("remote poll of %s failed", host)
        finally:
            if self.hosts.get(host) is entry:
                entry["task"] = None

    def failed(self, host: str, entry: dict, error: str) -> None:
        if entry["error"] is None:
            entry["error_since"] = now_ts()
        entry["error"] = error
        self.server.resources.forget_sample(host)
        entry.update(items=[], procs={})
        if entry["logged_error"] != error:
            logger.warning("remote host %s: %s", host, error)
            entry["logged_error"] = error

    def succeeded(
        self, host: str, entry: dict, scan: dict, extra: dict[int, RemoteProc]
    ) -> None:
        if entry["logged_error"] is not None:
            logger.warning("%s reachable again", host)
            entry["logged_error"] = None
        entry.update(
            error=None,
            error_since=None,
            sampled_ts=now_ts(),
            docker_error=scan["docker_error"],
        )
        summary, entry["host_cpu"] = _telemetry._host_summary(
            entry["host_cpu"], scan["cpu_line"], scan["cpus"], scan["meminfo"]
        )
        entry.update(summary)
        uptime, ticks = scan["uptime"], scan["ticks"] or 100
        backend = _telemetry.HostBackend(self.server, host)
        procs, entry["ticks"], comms = backend.sample_processes(
            self.readings(scan["procs"], extra),
            uptime,
            entry["uptime"],
            ticks,
            entry["ticks"],
        )
        clients = {}
        for pid in sorted(procs):
            proc = procs[pid]
            if (
                proc.flotilla_id
                and proc.container is None
                and (name := docker_run_name(proc.argv))
            ):
                clients.setdefault(name, proc)
        items, entry["container_usage"] = _telemetry.sample_containers(
            scan["containers"], entry["container_usage"], uptime, clients=clients
        )
        entry.update(uptime=uptime, this_host=scan["boot"] == self.boot)
        if entry["this_host"]:
            entry.update(items=[], procs={}, found_items=False)
            return
        items = backend.jobs(procs, comms, items)
        entry.update(items=items, procs=procs, found_items=bool(items))

        backend.publish(
            _telemetry.host_resources(scan["meminfo"], scan["loadavg"], scan["cpus"]),
            items,
            REMOTE_SECONDS,
        )
        oom = backend.record_oom(procs, comms, scan["containers"])
        if oom is not None:
            backend.observe_oom(
                oom,
                set(procs),
                scan["boot"],
                uptime,
                klog_source=scan.get("oom_klog_source", "none"),
                klog_lines=scan.get("oom_klog", []),
                vmstat_oom_kill=scan.get("oom_vmstat"),
                cgroup_oom_kill=scan.get("oom_cgroup"),
                docker_ooms=scan.get("docker_ooms", []),
            )

    def readings(self, procs, extra):
        """Trust session tags only for homes recognized by this poller."""
        for pid, proc in procs.items():
            more = extra[pid]
            sid = (
                proc.flotilla_id
                if more.home is not None and os.path.normpath(more.home) in self.homes
                else None
            )
            yield (
                proc._replace(
                    flotilla_id=sid, flotilla_name=proc.flotilla_name if sid else None
                ),
                more.used,
                more.comm,
            )

    def items(self) -> list[dict]:
        return [
            {**item, "pids": list(item["pids"])}
            for host in sorted(self.hosts)
            for item in self.hosts[host]["items"]
        ]

    def procs_of(self, host: str) -> dict[int, Proc]:
        entry = self.hosts.get(host)
        return entry["procs"] if entry else {}

    def entries(self) -> list[dict]:
        return [
            {"host": host, **{key: self.hosts[host][key] for key in _ENTRY_FIELDS}}
            for host in sorted(self.hosts)
        ]


# The stop script rechecks start times before signalling and multiplexes bulk stops by target index.
STOP_SCRIPT = (
    _SHELL_READ
    + _SHELL_START
    + r"""
_tag=
centi() {
    _u=$(read_line /proc/uptime)
    _u=${_u%% *}
    _ui=${_u%.*}
    case "$_u" in *.*) _uf=${_u#*.};; *) _uf=;; esac
    _uf=${_uf}00
    _uf=${_uf%"${_uf#??}"}
    _uf=${_uf#0}
    _centi=$(( _ui * 100 + _uf ))
}
signal_same() {
    _p=${2%%:*}
    [ "$(start_of $_p)" = "${2#*:}" ] && kill -s $1 $_p 2>/dev/null
}
collect() {
    while [ -n "$_queue" ]; do
        set -- $_queue
        _p=$1
        shift
        _queue=$*
        _kids=
        for _t in /proc/$_p/task/*/children; do
            _kids="$_kids $(read_line $_t)"
        done
        for _c in $_kids; do
            case " $_tree " in *" $_c:"*) continue;; esac
            _cs=$(start_of $_c)
            [ -n "$_cs" ] || continue
            _tree="$_tree $_c:$_cs"
            _queue="$_queue $_c"
        done
    done
}
eligible_resource_pid() {
    _resource_comm=$(read_line /proc/$1/comm)
    case "$_resource_comm" in
        ''|claude|codex|agy|flotilla|screen|SCREEN) return 1;;
    esac
    grep -q -s -a -z -x -F "FLOTILLA_ID=$_sid" /proc/$1/environ || return 1
    if grep -q -s -a -z -x -E '(.*/)?(flotilla(\.runner)?|claude|codex|agy|screen|SCREEN)' /proc/$1/cmdline; then return 1; fi
    return 0
}
stop() {
    _pid=$1 _start=$2 _sid=$3 _wait=$4 _resource=${5:-}
    _now=$(start_of $_pid)
    if [ -z "$_now" ]; then echo "${_tag}error unknown"; return 0; fi
    if [ "$_now" != "$_start" ]; then echo "${_tag}error changed"; return 0; fi
    if ! grep -q -s -a -z -x -F "FLOTILLA_ID=$_sid" /proc/$_pid/environ; then
        echo "${_tag}error not_flotilla"
        return 0
    fi
    _tree="$_pid:$_start"
    _queue=$_pid
    collect
    if [ "$_resource" = resource ]; then
        for _e in $_tree; do
            if ! eligible_resource_pid "${_e%%:*}"; then
                echo "${_tag}error not_flotilla"
                return 0
            fi
        done
    fi
    _term=
    for _e in $_tree; do
        if signal_same TERM $_e; then _term="$_term ${_e%%:*}"; fi
    done
    _wi=${_wait%%.*}
    case "$_wait" in *.*) _wf=${_wait#*.};; *) _wf=;; esac
    _wf=${_wf}00
    _wf=${_wf%"${_wf#??}"}
    _wf=${_wf#0}
    centi
    _deadline=$(( _centi + ${_wi:-0} * 100 + _wf ))
    _outcome=terminated
    while :; do
        _alive=
        for _e in $_tree; do
            [ "$(start_of ${_e%%:*})" = "${_e#*:}" ] && _alive="$_alive $_e"
        done
        [ -n "$_alive" ] || break
        centi
        if [ "$_centi" -ge "$_deadline" ]; then
            # a survivor may have forked meanwhile; its new children are killed with it
            _queue=
            for _e in $_alive; do _queue="$_queue ${_e%%:*}"; done
            collect
            if [ "$_resource" = resource ]; then
                for _e in $_tree; do
                    _p=${_e%%:*}
                    if [ "$(start_of $_p)" = "${_e#*:}" ] && ! eligible_resource_pid "$_p"; then
                        echo "${_tag}reason pid $_p is no longer an eligible job after SIGTERM"
                        _outcome=partial
                        break
                    fi
                done
            fi
            if [ "$_outcome" != partial ]; then
                for _e in $_tree; do signal_same KILL $_e; done
                _outcome=killed
            fi
            break
        fi
        sleep 0.1
    done
    for _e in $_tree; do echo "${_tag}pid ${_e%%:*}"; done
    if [ "$_outcome" = partial ]; then
        for _p in $_term; do echo "${_tag}term_pid $_p"; done
    fi
    echo "${_tag}outcome $_outcome"
}
runs_client() {
    for _f in $(grep -l -s -a -z -x -F "FLOTILLA_ID=$1" /proc/[0-9]*/environ); do
        _prev=
        _run=
        _hit=
        _words=$(tr '\000' '\n' < ${_f%/environ}/cmdline 2>/dev/null)
        while IFS= read -r _w; do
            case "$_w" in run) _run=1;; esac
            if [ -n "$_run" ]; then
                [ "$_prev" = "--name" ] && [ "$_w" = "$2" ] && _hit=1
                [ "$_w" = "--name=$2" ] && _hit=1
            fi
            _prev=$_w
        done <<EOF
$_words
EOF
        [ -n "$_hit" ] && return 0
    done
    return 1
}
stop_container() {
    _want=$1 _sid=$2 _resource_name=${3:-}
    if ! command -v docker >/dev/null 2>&1; then echo "${_tag}error unknown"; return 0; fi
    _t=
    command -v timeout >/dev/null 2>&1 && _t="timeout 5"
    if ! _out=$($_t docker @running@ 2>/dev/null); then echo "${_tag}error unknown"; return 0; fi
    _found=
    while IFS= read -r _l; do
        json_field "$_l" ID
        _id=$_fv
        case "$_id" in *[!0-9a-f]*|'') continue;; esac
        if [ "$_id" = "$_want" ] || { [ ${#_want} -ge 12 ] && case "$_id" in "$_want"*) true;; *) false;; esac; }; then
            _found=$_l
            break
        fi
    done <<EOF
$_out
EOF
    if [ -z "$_found" ]; then echo "${_tag}error unknown"; return 0; fi
    json_field "$_found" Labels
    _lab=$_fv
    json_field "$_found" Names
    _name=${_fv%%,*}
    if [ -n "$_resource_name" ]; then
        case ",$_lab," in
            *,flotilla.id="$_sid",*) ;;
            *,flotilla.id=*,*) echo "${_tag}error no_label"; return 0;;
            *,flotilla.session="$_resource_name",*) ;;
            *,flotilla.session=*,*) echo "${_tag}error no_label"; return 0;;
            *)
                if [ -z "$_name" ] || ! runs_client "$_sid" "$_name"; then
                    echo "${_tag}error no_label"
                    return 0
                fi;;
        esac
    fi
    case ",$_lab" in
        *,flotilla.id=*|*,flotilla.session=*) ;;
        *)
            if [ "$_sid" = - ] || [ -z "$_name" ] || ! runs_client "$_sid" "$_name"; then
                echo "${_tag}docker $_found"
                echo "${_tag}error no_label"
                return 0
            fi;;
    esac
    echo "${_tag}docker $_found"
    _root=${FLOTILLA_CGROUP_ROOT:-/sys/fs/cgroup}
    echo "${_tag}mem $(read_line "$_root/system.slice/docker-$_id.scope/memory.current")"
    _t=
    command -v timeout >/dev/null 2>&1 && _t="timeout 20"
    if ! _err=$($_t docker stop -t 10 "$_id" 2>&1 >/dev/null); then
        _first=$(printf '%s\n' "$_err" | sed -n '/[^[:space:]]/{p;q;}')
        echo "${_tag}error docker ${_first:-exit status}"
        return 0
    fi
    echo "${_tag}outcome stopped"
}
many() {
    _i=0
    while [ $# -gt 0 ]; do
        case "$1" in
            stop) (_tag="$_i "; stop "$2" "$3" "$4" "$5") & shift 5;;
            stop-container) (_tag="$_i "; stop_container "$2" "$3") & shift 3;;
            *) break;;
        esac
        _i=$((_i + 1))
    done
    wait
}
case "$1" in
    stop) stop "$2" "$3" "$4" "$5" "${6:-}";;
    stop-container) stop_container "$2" "$3" "${4:-}";;
    many) shift; many "$@";;
esac
""".replace("@running@", shlex.join(DOCKER_PS))
)

# Run as `sh -s -- describe <pid>`. Prints `start <n>`, then FLOTILLA_ID=... and FLOTILLA_HOME=... lines from its
# environ and `container` when it runs in a docker scope; or `error unknown` when the pid is gone or a zombie.
DESCRIBE_SCRIPT = (
    _SHELL_READ
    + _SHELL_START
    + r"""
describe() {
    _pid=$1
    _start=$(start_of "$_pid")
    if [ -z "$_start" ]; then echo "error unknown"; return 0; fi
    echo "start $_start"
    grep -a -z -s -E '^(FLOTILLA_ID|FLOTILLA_HOME)=' /proc/$_pid/environ | tr '\000' '\n'
    grep -q -s 'docker-' /proc/$_pid/cgroup && echo "container"
    return 0
}
case "$1" in
    describe) describe "$2";;
esac
"""
)

SESSION_ID = re.compile(r"[a-z0-9_-]+")
CONTAINER_ID = re.compile(r"[0-9a-f]+")
KEYS_MAX = 200


def script_lines(out: str) -> dict:
    found = dict.fromkeys(("error", "outcome", "docker", "mem", "start"))
    found.update(pids=[], env={}, container=False)
    for line in out.split("\n"):
        kind, _, rest = line.partition(" ")
        if kind == "error" and found["error"] is None:
            found["error"] = rest.strip()
        elif kind in ("outcome", "reason"):
            found[kind] = rest.strip()
        elif kind in ("pid", "term_pid") and rest.strip().isdecimal():
            found.setdefault(kind + "s", []).append(int(rest))
        elif kind == "docker":
            found["docker"] = rest
        elif kind in ("mem", "start") and rest.strip().isdecimal():
            found[kind] = int(rest)
        elif line == "container":
            found["container"] = True
        elif line.startswith(("FLOTILLA_ID=", "FLOTILLA_HOME=")):
            key, _, value = line.partition("=")
            found["env"][key] = value
    return found


def polled_record(server: "Server", host: str) -> Record:
    from flotilla import control

    entry = server.remote.hosts.get((host or "").lower())
    if entry is None:
        raise control.Unknown(f"no host {host}")
    return entry["record"]


def remote_item(server: "Server", host: str, key: str) -> dict | None:
    for item in server.remote.hosts.get(host, {}).get("items", []):
        if item["key"] == key:
            return item
    return _telemetry.latest_item(server, key)


def _stop_owner(server, listed, kind, expected_session, target):
    """Match the sampled owner before building the SSH command."""
    from flotilla import control

    owner = listed["session_id"] if listed and listed["kind"] == kind else None
    name = None
    if expected_session is not None:
        name = server.log.name_of(expected_session)
        if (
            kind == "container"
            and name is not None
            and owner is None
            and listed
            and listed["kind"] == kind
            and listed["session"] == name
        ):
            owner = expected_session
        if name is None or owner != expected_session:
            raise control.Refused(f"{target} is no longer attributed to this session")
    return owner if owner and SESSION_ID.fullmatch(owner) else "-", name


def _check_outcome(host, reply, allowed):
    """Reject missing or inconsistent SSH stop receipts."""
    from flotilla import control

    if reply["error"] is not None or reply["outcome"] not in allowed:
        raise control.Failed(
            f"ssh to {host} failed: the stop script printed no outcome"
        )


class StopPlan(NamedTuple):
    command: tuple[str, ...]
    timeout: float
    finish: Callable[[dict], dict]

    async def execute(self, server, record):
        """Run the guarded stop and validate its receipt."""
        out, _ = await _ssh(
            server.remote.ssh, record, STOP_SCRIPT, self.timeout, *self.command
        )
        return self.finish(script_lines(out))


def plan_process_stop(
    server: "Server",
    record: Record,
    pid: int,
    start: int,
    *,
    expected_session: str | None = None,
) -> StopPlan:
    from flotilla import control
    from flotilla.telemetry.processes import KILL_SECONDS

    host = record.host
    listed = remote_item(server, host, f"{host}/{pid}:{start}")
    expected, _ = _stop_owner(
        server, listed, "process", expected_session, f"pid {pid} on {host}"
    )

    def finish(reply: dict) -> dict:
        error = reply["error"]
        if error == "unknown":
            raise control.Unknown(f"no process {pid} on {host}")
        if error == "changed":
            raise control.Refused(
                f"pid {pid} on {host} is no longer the process listed"
            )
        if error == "not_flotilla":
            raise control.Refused(f"pid {pid} on {host} is not a flotilla job")
        outcomes = (
            ("terminated", "killed", "partial")
            if expected_session
            else ("terminated", "killed")
        )
        _check_outcome(host, reply, outcomes)
        detail = (
            {
                "term_pids": sorted(set(reply.get("term_pids", []))),
                "reason": reply.get("reason")
                or "could not verify the surviving processes",
            }
            if reply["outcome"] == "partial"
            else {}
        )
        return _telemetry.HostBackend(server, host).stopped_process(
            _telemetry.session_of_job(server, expected if expected != "-" else None),
            reply["pids"] or [pid],
            reply["outcome"],
            detail,
            pid=pid,
            start=start,
            **_pick(listed, "command age_seconds mem_bytes cpu_pct")
            if listed
            else {"mem_bytes": 0},
            resource=expected_session is not None,
        )

    command = ("stop", str(int(pid)), str(int(start)), expected, f"{KILL_SECONDS:g}")
    if expected_session is not None:
        command += ("resource",)
    return StopPlan(command, KILL_SECONDS + STOP_SLACK_SECONDS, finish)


def plan_container_stop(
    server: "Server",
    record: Record,
    container: str,
    *,
    expected_session: str | None = None,
) -> StopPlan:
    from flotilla import control
    from flotilla.telemetry.processes import DOCKER_STOP_SLACK_SECONDS

    host = record.host
    wanted = (container or "").strip().lower()
    if not CONTAINER_ID.fullmatch(wanted):
        raise control.Unknown(f"no container {container} on {host}")
    listed = remote_item(server, host, f"{host}/c:{wanted[:12]}")
    expected, name = _stop_owner(
        server,
        listed,
        "container",
        expected_session,
        f"container {container} on {host}",
    )

    def finish(reply: dict) -> dict:
        found = parse_docker_ps(reply["docker"] or "")
        full = found[0]["id"] if found else wanted
        error = reply["error"]
        if error == "unknown":
            raise control.Unknown(f"no container {container} on {host}")
        if error == "no_label":
            raise control.Refused(
                f"container {full[:12]} on {host} has no flotilla label"
            )
        if error is not None and error.startswith("docker "):
            raise control.Failed(f"docker stop failed: {error.removeprefix('docker ')}")
        _check_outcome(host, reply, ("stopped",) if found else ())
        row = found[0]
        session = _telemetry._container_session(
            server, row["labels"], expected if expected != "-" else None
        )
        memory = (
            reply["mem"]
            if reply["mem"] is not None
            else (listed["mem_bytes"] if listed else 0)
        )
        return _telemetry.HostBackend(server, host).stopped_container(
            session, row, memory, listed, expected_session
        )

    command = ("stop-container", wanted, expected)
    if name is not None:
        command += (name,)
    return StopPlan(
        command, 10 + DOCKER_STOP_SLACK_SECONDS + STOP_SLACK_SECONDS, finish
    )


async def stop_remote_process(
    server: "Server",
    host: str,
    pid: int,
    start: int,
    *,
    expected_session: str | None = None,
) -> dict:
    record = polled_record(server, host)
    plan = plan_process_stop(
        server, record, pid, start, expected_session=expected_session
    )
    return await plan.execute(server, record)


async def stop_remote_container(
    server: "Server", host: str, container: str, *, expected_session: str | None = None
) -> dict:
    record = polled_record(server, host)
    plan = plan_container_stop(
        server, record, container, expected_session=expected_session
    )
    return await plan.execute(server, record)


async def stop_remote_many(
    server: "Server",
    host: str,
    targets: list[tuple[int | None, int | None, str | None]],
) -> list[dict | Exception]:
    from flotilla import control

    results: list[dict | Exception | None] = [None] * len(targets)
    try:
        record = polled_record(server, host)
    except control.Unknown as unknown:
        return [unknown] * len(targets)
    plans: list[tuple[int, StopPlan]] = []
    for index, (pid, start, container) in enumerate(targets):
        try:
            if container is not None:
                plans.append((index, plan_container_stop(server, record, container)))
            else:
                plans.append((index, plan_process_stop(server, record, pid, start)))
        except control.Unknown as unknown:
            results[index] = unknown
    command = [word for _, plan in plans for word in plan.command]
    if len(plans) > 1:
        command.insert(0, "many")
    if plans:
        timeout = max(plan.timeout for _, plan in plans)
        try:
            out, _ = await _ssh(
                server.remote.ssh, record, STOP_SCRIPT, timeout, *command
            )
        except control.Failed as failure:
            for index, _ in plans:
                results[index] = failure
        else:
            lines: dict[int, list[str]] = {}
            for line in out.split("\n"):
                tag, _, rest = line.partition(" ")
                if len(plans) == 1:
                    lines.setdefault(0, []).append(line)
                elif tag.isdecimal():
                    lines.setdefault(int(tag), []).append(rest)
            for position, (index, plan) in enumerate(plans):
                try:
                    results[index] = plan.finish(
                        script_lines("\n".join(lines.get(position, [])))
                    )
                except (control.Unknown, control.Refused, control.Failed) as error:
                    results[index] = error
    return results  # type: ignore[return-value]


async def describe_remote(
    server: "Server", name: str, host: str, pid: int, summary: str
) -> dict:
    from flotilla import control
    from flotilla.telemetry.processes import SUMMARY_MAX

    if isinstance(pid, bool) or not isinstance(pid, int):
        raise control.Refused("pid must be an integer")
    session = server.log.board["sessions"][name]
    try:
        record = polled_record(server, host)
    except control.Unknown as unknown:
        raise control.Refused(str(unknown))
    host = record.host
    text = _telemetry._summary(summary, SUMMARY_MAX)
    try:
        out, _ = await _ssh(
            server.remote.ssh,
            record,
            DESCRIBE_SCRIPT,
            REMOTE_TIMEOUT_SECONDS,
            "describe",
            str(pid),
        )
    except control.Failed as failure:
        raise control.Refused(str(failure))
    reply = script_lines(out)
    if reply["error"] == "unknown" or reply["start"] is None:
        raise control.Refused(f"no process {pid} on {host}")
    env = reply["env"]
    home = env.get("FLOTILLA_HOME")
    if (
        env.get("FLOTILLA_ID") != session["id"]
        or home is None
        or os.path.normpath(home) not in server.remote.homes
        or reply["container"]
    ):
        raise control.Refused(f"pid {pid} on {host} is not one of your jobs")
    return _telemetry._record_summary(
        server, session, pid, reply["start"], text, host=host
    )


def ping(server: "Server", keys: list[str]) -> list[dict]:
    """Validate local and remote keys against the latest sample and rate-limit each job."""
    results = []
    pinged_at = _telemetry.pinged_by_key(server.log.board)
    for key in keys:
        found = _telemetry.latest_item(server, key)
        error = None
        if found is None:
            error = "no such job in the last sample"
        elif found["owner"] != "flotilla":
            error = "not a flotilla job"
        elif not found["session_id"] or server.log.name_of(found["session_id"]) is None:
            error = "no session to tell"
        else:
            last = pinged_at.get(key)
            if last is not None:
                pinged = datetime.fromisoformat(last)
                again = pinged + timedelta(seconds=PING_SECONDS)
                wait = (again - datetime.now(UTC)).total_seconds()
                if wait > 0:
                    error = f"pinged at {pinged:%H:%M UTC} already; again in {math.ceil(wait)} s"
        if error is not None:
            results.append({"key": key, "id": None, "error": error})
            continue
        ping_id = f"g{server.log.made['process_ping'] + 1}"
        server.log.append(
            dict(
                type="process_ping",
                id=ping_id,
                key=key,
                session=found["session_id"],
                host=found["host"],
                **{field: found[field] for field in _telemetry.JOB_FIELDS},
            )
        )
        pinged_at[key] = server.log.board["process_pings"][ping_id]["ts"]
        results.append({"key": key, "id": ping_id, "error": None})
    return results


def ping_text(ping: dict) -> str:
    from flotilla.infra.timing import format_duration
    from flotilla.telemetry.processes import format_bytes

    running = format_duration(ping.get("age_seconds"))
    cpu = f"{round(ping['cpu_pct'])}%" if ping.get("cpu_pct") is not None else "unknown"
    memory = format_bytes(ping.get("mem_bytes") or 0)
    host = ping.get("host")
    where = f" on {host}" if host else ""
    if ping["kind"] == "container":
        return (
            f"The user asks about your container `{ping['name']}` ({ping['image']}{where}, running {running}, "
            f"{cpu} CPU, {memory}): it is still running. Decide whether you still need it: if not, stop it with "
            "docker stop; if it should keep running, leave it. No reply needed."
        )
    describe = f'its pid and host "{host}"' if host else "its pid"
    return (
        f"The user asks about your process `{ping['command']}` (pid {ping['pid']}{where}, running {running}, "
        f"{cpu} CPU, {memory}): it is still running. Decide whether you still need it: if not, stop it; if it should "
        f"keep running, call describe_process with {describe} to say what it is and why. No reply needed."
    )


async def deliver_process_pings(server: "Server") -> None:
    await AlertLifecycle(server, PING_KIND).deliver_jobs("process_ping", ping_text)
