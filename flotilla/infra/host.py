"""Host process inspection, detached setsid supervision, and the Claude session registry."""

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from flotilla.infra.subproc import capture_command

if TYPE_CHECKING:
    from flotilla.server import Config

_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_PEERCRED_FMT = "3i"


async def git_revision(repo: Path) -> str | None:
    """Return the checkout revision, or None when Git cannot resolve it."""
    if (
        "FLOTILLA_TEST_COMMIT" in os.environ
        and str(repo) == os.environ.get("FLOTILLA_TEST_REPO")
        and shutil.which("git") == os.environ.get("FLOTILLA_TEST_GIT_PATH")
    ):
        return os.environ["FLOTILLA_TEST_COMMIT"] or None
    code, stdout, _ = await capture_command(
        "git", "-C", str(repo), "rev-parse", "HEAD", stdin=None
    )
    return stdout.decode().strip() if code == 0 else None


class Processes:
    """Processes under given pids, read from /proc on demand and kept for one poll."""

    def __init__(self):
        """Start with nothing read."""
        self.children_of: dict[int, list[int]] = {}
        self.argv_of: dict[int, list[str]] = {}

    def children(self, pid: int) -> list[int]:
        """Return the children of pid; none if it has ended."""
        if pid not in self.children_of:
            found = []
            for path in Path(f"/proc/{pid}/task").glob("*/children"):
                with suppress(FileNotFoundError, ProcessLookupError):
                    found += [int(child) for child in path.read_text().split()]
            self.children_of[pid] = found
        return self.children_of[pid]

    def argv(self, pid: int) -> list[str]:
        """Return the argv of pid; empty if it has ended."""
        if pid not in self.argv_of:
            try:
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                cmdline = b""
            self.argv_of[pid] = cmdline.decode(errors="replace").split("\0")[:-1]
        return self.argv_of[pid]

    def descendants(self, pid: int) -> Iterator[int]:
        """Yield the descendants of pid, nearest first, reading /proc only as far as the caller goes."""
        queue = deque(self.children(pid))
        while queue:
            child = queue.popleft()
            yield child
            queue.extend(self.children(child))

    def find_agent(
        self, runner_pid: int, agents: tuple[str, ...] | None = None
    ) -> tuple[int, str] | None:
        """Return (pid, agent) of the nearest process under a runner whose argv[0] or argv[1] is in agents."""
        if agents is None:
            from flotilla.drivers import DEFAULT_DRIVER

            agents = agent_commands(DEFAULT_DRIVER)
        by_command = {agent: agent for agent in agents}
        for pid in self.descendants(runner_pid):
            for arg in self.argv(pid)[:2]:
                name = os.path.basename(arg)
                if name in by_command:
                    return pid, by_command[name]
        return None

    def registry_entry(self, agent_pid: int, registry: dict[int, dict]) -> dict | None:
        """Return the registry entry of the agent process or one of its descendants, or None."""
        if agent_pid in registry:
            return registry[agent_pid]
        return next(
            (registry[pid] for pid in self.descendants(agent_pid) if pid in registry),
            None,
        )


def process_cwd(pid: int) -> str | None:
    """Return the current folder of a process, or None if it has ended."""
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except (FileNotFoundError, ProcessLookupError):
        return None


def read_registry(claude_home: Path) -> dict[int, dict]:
    """Skip partial registry entries and normalize optional status and name fields."""
    entries = {}
    for path in (claude_home / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        if not (
            isinstance(entry, dict)
            and type(entry.get("pid")) is int
            and isinstance(entry.get("sessionId"), str)
        ):
            continue
        status = entry.get("status")
        entry["status"] = status if isinstance(status, str) and status else "unknown"
        for field in ("name", "nameSource"):
            if not isinstance(entry.get(field), str):
                entry.pop(field, None)
        entries[entry["pid"]] = entry
    return entries


def agent_commands(agent: str) -> tuple[str, ...]:
    """Return the process command basenames looked up under a session's runner."""
    from flotilla.drivers import DRIVERS

    return DRIVERS[agent].PROCESS_NAMES if agent in DRIVERS else (agent,)


def find_transcript(claude_home: Path, session_id: str) -> Path | None:
    """Return the transcript file of a Claude session, or None if there is none yet."""
    return next((claude_home / "projects").glob(f"*/{session_id}.jsonl"), None)


def proc_start_ticks(pid: int) -> int | None:
    """Return /proc/<pid>/stat field 22 start_time ticks for a live non-zombie process, else None."""
    if pid <= 0:
        return None
    with suppress(OSError, ValueError):
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        _, sep, rest = stat.rpartition(")")
        fields = rest.split()
        if sep and len(fields) > 19 and fields[0] not in ("Z", "X"):
            return int(fields[19])
    return None


def proc_cmdline(pid: int) -> list[str]:
    """Return /proc/<pid>/cmdline argv list for pid, or [] if unreadable."""
    if pid > 0:
        with suppress(OSError):
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            return (
                raw.removesuffix(b"\0").decode(errors="replace").split("\0")
                if raw
                else []
            )
    return []


def _token_matches(argv: Sequence[str], token: str) -> bool:
    """Return True iff token matches an entry in argv (basename match allowed for 'flotilla')."""
    if token == "flotilla":
        return any(
            arg == "flotilla" or os.path.basename(arg) == "flotilla" for arg in argv
        )
    return token in argv


def proc_matches(
    pid: int, *, start: int | None = None, tokens: Sequence[str] = ()
) -> bool:
    """Return True iff pid is live, non-zombie, matches start (if given), and matches all tokens."""
    actual = proc_start_ticks(pid)
    if actual is None or (start is not None and actual != start):
        return False
    argv = proc_cmdline(pid) if tokens else []
    return all(_token_matches(argv, token) for token in tokens)


def read_pid_file(path: Path) -> tuple[int, int | None] | None:
    """Read JSON or legacy integer PID file, returning (pid, start) or None."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if text.isdecimal():
        pid = int(text)
        return (pid, None) if pid > 0 else None
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    pid, start = data.get("pid"), data.get("start")
    if (
        type(pid) is not int
        or pid <= 0
        or (start is not None and (type(start) is not int or start < 0))
    ):
        return None
    return pid, start


def write_pid_file(
    path: Path,
    pid: int,
    *,
    start: int | None = None,
    cmd: str | None = None,
    session_id: str | None = None,
) -> None:
    """Atomically write a mode-0600 JSON PID file."""
    if start is None:
        start = proc_start_ticks(pid)
    payload: dict[str, object] = {"pid": pid, "start": start}
    if cmd is not None:
        payload["cmd"] = cmd
    if session_id is not None:
        payload["session_id"] = session_id
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(json.dumps(payload) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def unlink_pid_file(path: Path, *, expected_pid: int | None = None) -> None:
    """Remove path if expected_pid is None or matches the PID recorded in path."""
    if expected_pid is not None:
        recorded = read_pid_file(path)
        if recorded is None or recorded[0] != expected_pid:
            return
    path.unlink(missing_ok=True)


def live_pid(path: Path, *, tokens: Sequence[str] = ()) -> int | None:
    """Return the verified live PID recorded in path, or None."""
    recorded = read_pid_file(path)
    if recorded is None:
        return None
    pid, start = recorded
    return pid if proc_matches(pid, start=start, tokens=tokens) else None


FLOTILLA_SLICE = "flotilla.slice"
SYSTEMD_PROBE_TIMEOUT_SECONDS = 2.0

_SCOPE_ID = r"[A-Za-z0-9_.-]+"
_SCOPE_UNIT = re.compile(
    rf"flotilla-([0-9a-f]{{12}})-({_SCOPE_ID})-[0-9a-f]{{8}}\.scope"
)


def home_scope_hash(home: Path) -> str:
    """Identify a board by its canonical home directory."""
    return hashlib.sha256(str(home.expanduser().resolve()).encode("utf-8")).hexdigest()[
        :12
    ]


def scope_unit_name(
    home: Path, stable_id: str, *, nonce: str | None = None
) -> str | None:
    """Build a distinct systemd scope for one runner launch."""
    if nonce is None:
        nonce = secrets.token_hex(4)
    elif not re.fullmatch(r"[0-9a-f]{8}", nonce):
        raise ValueError("nonce must be eight lowercase hex digits")
    if not re.fullmatch(_SCOPE_ID, stable_id):
        return None
    unit = f"flotilla-{home_scope_hash(home)}-{stable_id}-{nonce}.scope"
    return unit if len(unit) <= 255 else None


def scope_session_id(cgroup: str, home_hash: str) -> str | None:
    """Find this board's scope among the cgroup path components."""
    for line in cgroup.splitlines():
        for component in line.split("/")[1:]:
            if (
                len(component) <= 255
                and (match := _SCOPE_UNIT.fullmatch(component))
                and match[1] == home_hash
            ):
                return match[2]
    return None


def is_runner_argv(argv: Sequence[str]) -> bool:
    """Recognize the Python module invocation used by control.launch."""
    return list(argv[1:5]) == ["-P", "-m", "flotilla", "runner"] or list(argv[1:4]) == [
        "-m",
        "flotilla",
        "runner",
    ]


def _scope_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Locate the user bus when the caller has no session environment."""
    result = dict(os.environ if env is None else env)
    if "DBUS_SESSION_BUS_ADDRESS" not in result and "XDG_RUNTIME_DIR" not in result:
        runtime = Path(f"/run/user/{os.getuid()}")
        if (runtime / "bus").exists():
            result["XDG_RUNTIME_DIR"] = str(runtime)
    return result


def _scope_prefix(slice_name: str) -> list[str]:
    """Use the same transient scope settings for probing and launching."""
    return [
        os.environ.get("FLOTILLA_SYSTEMD_RUN", "systemd-run"),
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--slice={slice_name}",
    ]


def systemd_scope_available(env: Mapping[str, str] | None = None) -> bool:
    """Probe transient user scopes only when they survive logout."""
    loginctl = os.environ.get("FLOTILLA_LOGINCTL", "loginctl")
    prefix = _scope_prefix(FLOTILLA_SLICE)
    if not loginctl or not prefix[0]:
        return False
    try:
        scope_env = _scope_env(env)
        linger = subprocess.run(
            [loginctl, "show-user", str(os.getuid()), "-p", "Linger"],
            check=False,
            env=scope_env,
            capture_output=True,
            timeout=SYSTEMD_PROBE_TIMEOUT_SECONDS,
        )
        if linger.returncode or linger.stdout.strip() != b"Linger=yes":
            return False
        probe = subprocess.run(
            [*prefix, "--", "/bin/true"],
            check=False,
            env=scope_env,
            capture_output=True,
            timeout=SYSTEMD_PROBE_TIMEOUT_SECONDS,
        )
        return probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def systemd_scope_argv(
    unit: str, command: Sequence[str], *, slice_name: str = FLOTILLA_SLICE
) -> list[str]:
    """Run command in a named transient user scope."""
    return [*_scope_prefix(slice_name), f"--unit={unit}", "--", *command]


def spawn_detached(
    command: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    log_path: Path,
    pid_path: Path | None = None,
    cmd: str | None = None,
    session_id: str | None = None,
    scope_unit: str | None = None,
) -> subprocess.Popen:
    """Spawn command detached with start_new_session=True, logging to log_path and writing pid_path."""
    if scope_unit is not None:
        command = systemd_scope_argv(scope_unit, command)
        env = _scope_env(env)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "ab") as log_file:
        proc = subprocess.Popen(
            list(command),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    if pid_path is not None:
        write_pid_file(pid_path, proc.pid, cmd=cmd, session_id=session_id)
    return proc


def terminate_pid(
    pid: int,
    *,
    start: int | None = None,
    tokens: Sequence[str] = (),
    timeout: float = 10.0,
    kill_timeout: float = 5.0,
) -> Literal["gone", "terminated", "killed", "timeout"]:
    """Verify proc_matches then send SIGTERM, wait up to timeout, escalate to SIGKILL if needed."""
    if not proc_matches(pid, start=start, tokens=tokens):
        return "gone"
    actual_start = start if start is not None else proc_start_ticks(pid)
    if actual_start is None:
        return "gone"
    for sig, wait, previous, result in (
        (signal.SIGTERM, timeout, "gone", "terminated"),
        (signal.SIGKILL, kill_timeout, "terminated", "killed"),
    ):
        if sig == signal.SIGKILL and not proc_matches(
            pid, start=actual_start, tokens=tokens
        ):
            return previous
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return previous
        deadline = time.monotonic() + max(0.0, wait)
        while proc_matches(pid, start=actual_start, tokens=tokens):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        else:
            return result
    return "timeout"


def serve_pid_path(config: "Config") -> Path:
    """Return state/serve.pid for config."""
    return config.state / "serve.pid"


def runner_pid_path(config: "Config", session_id: str) -> Path:
    """Return state/run/<session_id>.pid for config."""
    return config.state / "run" / f"{session_id}.pid"


def runner_log_path(config: "Config", session_id: str) -> Path:
    """Return state/run/<session_id>.log for config."""
    return config.state / "run" / f"{session_id}.log"


def socket_peer_pid(path: Path) -> int | None:
    """Return the peer PID listening on a Unix domain socket via SO_PEERCRED, or None."""
    if not path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(1.0)
            conn.connect(str(path))
            raw = conn.getsockopt(
                socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize(_PEERCRED_FMT)
            )
    except OSError:
        return None
    pid, uid, _gid = struct.unpack(_PEERCRED_FMT, raw)
    if pid <= 0 or uid != os.getuid():
        return None
    return pid


def _proc_home(pid: int) -> Path | None:
    """Return the resolved FLOTILLA_HOME from /proc/<pid>/environ, or None if unreadable."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
    raw_home = env.get(b"FLOTILLA_HOME", b"~/flotilla").decode(errors="replace")
    user_home = env.get(b"HOME")
    if raw_home.startswith("~") and user_home:
        raw_home = user_home.decode(errors="replace") + raw_home[1:]
    try:
        return Path(raw_home).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(raw_home)


def find_runner_pid_in_proc(config: "Config", session_id: str) -> int | None:
    """Scan /proc for a live flotilla runner matching session_id and config.home."""
    uid = os.getuid()
    try:
        target_home = config.home.resolve()
    except (OSError, RuntimeError):
        target_home = config.home
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        pid = int(entry.name)
        if not proc_matches(pid, tokens=("flotilla", "runner", session_id)):
            continue
        if _proc_home(pid) == target_home:
            return pid
    return None


def live_runner_pid(
    config: "Config",
    session_id: str,
    *,
    known_pid: tuple[int, int] | None = None,
    allow_proc_scan: bool = False,
) -> int | None:
    """Resolve the live runner PID for session_id via PID file, SO_PEERCRED, known_pid, or /proc."""
    pid = live_pid(
        runner_pid_path(config, session_id), tokens=("flotilla", "runner", session_id)
    )
    if pid is not None:
        return pid
    peer = socket_peer_pid(config.state / "run" / f"{session_id}.sock")
    if peer is not None and proc_matches(peer, tokens=("flotilla", "runner")):
        return peer
    if known_pid is not None:
        known, start = known_pid
        if proc_matches(known, start=start, tokens=("flotilla", "runner")):
            return known
    if allow_proc_scan:
        return find_runner_pid_in_proc(config, session_id)
    return None


def live_runners(
    config: "Config",
    session_ids: Mapping[str, str],
    *,
    known_pids: Mapping[str, tuple[int, int]] | None = None,
) -> dict[str, int]:
    """Return {session_id: runner_pid} for all live SDK session runners."""
    return {
        sid: pid
        for sid in dict.fromkeys(session_ids.values())
        if sid
        and (
            pid := live_runner_pid(
                config, sid, known_pid=known_pids.get(sid) if known_pids else None
            )
        )
        is not None
    }
