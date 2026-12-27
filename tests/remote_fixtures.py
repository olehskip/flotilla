"""Fixtures of the remote-process tests (specs/remote-processes.md: the shared setup of D18 to D40, and the tests of
D44 to D47).

FakeSsh stands in for OpenSSH on serve's side (FLOTILLA_SSH). It ignores the connection options, records its
arguments, environment and stdin, runs the command words on this machine with the script on stdin, and rewrites the
scan's boot line to `boot fake-<host>`, so this machine passes for a remote one. A host's behaviour is read on each call
from mode-<host> in the fake's folder: ok (the default), down, down_other, slow, slow_stop, fail_stop, noboot,
hold_stop (each stop script holds its connection for 1 s; the fake counts the stops open at once, in file peak).

Because the fake runs everything here, a "remote job" is a process the test starts with the job's environment: it shows
as a local item and as a remote item of worker1.remote.example.com. The fake docker of processes_fixtures is first on serve's
PATH, so the remote scan sees the same containers as the local sampler. Every job is killed by its exact pid at
teardown, and the fake's pids are handed to the flotilla teardown.
"""

import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

import pytest
from conftest import wait_for  # noqa: F401
from ctl_fixtures import make_ctl_flotilla
from flotilla.infra.timing import format_duration
from processes_fixtures import Board, FakeDocker, Jobs, SAMPLE, job_env, plain_env, processes_module  # noqa: F401

RAVEN = "worker1.remote.example.com"
RAVEN2 = "worker2.remote.example.com"
REMOTE_WITHIN = 2 * SAMPLE + 3  # the spec's "within two polls": 2 x 0.5 s and 3 s
REMOTE_ENTRY_KEYS = {"host", "sampled_ts", "error", "error_since", "this_host", "cpus", "cpu_pct", "mem_total",
                     "mem_used", "mem_free", "docker_error"}
PROCESS_KILL_SECONDS = "10"

FAKE_SSH = r'''#!@PY@
import fcntl, json, os, re, shlex, subprocess, sys, time
from pathlib import Path

DIR = Path("@DIR@")


def gauge(delta):
    """Add delta to the count of stop connections open at once (file active), and keep the most seen (file peak);
    the lock file makes the update atomic across the fake's processes."""
    with open(DIR / "gauge.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        act = DIR / "active"
        n = (int(act.read_text() or 0) if act.exists() else 0) + delta
        act.write_text(str(n))
        top = DIR / "peak"
        if n > (int(top.read_text() or 0) if top.exists() else 0):
            top.write_text(str(n))
        fcntl.flock(lk, fcntl.LOCK_UN)


args = sys.argv[1:]
i, dest = 0, None
while i < len(args):
    a = args[i]
    if a in ("-o", "-p", "-l", "-i"):
        i += 2
        continue
    if a.startswith("-"):
        i += 1
        continue
    dest = a
    i += 1
    break
rest = args[i:]
host = (dest or "").split("@")[-1].lower()
data = sys.stdin.buffer.read()
pid = os.getpid()
(DIR / "stdin" / (str(pid) + ".txt")).write_bytes(data)
call = {"pid": pid, "ts": time.time(), "args": args, "dest": dest, "rest": rest,
        "env": {k: os.environ.get(k) for k in ("FLOTILLA_SSH_SHIM", "FLOTILLA_ID", "FLOTILLA_NAME")}}
with open(DIR / "calls.jsonl", "a") as fh:
    fh.write(json.dumps(call) + "\n")
mode_file = DIR / ("mode-" + host)
mode = mode_file.read_text().strip() if mode_file.exists() else "ok"
command = shlex.split(rest[0]) if len(rest) == 1 else rest
is_stop = "stop" in command or "stop-container" in command or "many" in command  # D44: sh -s -- many ...
if mode == "down":
    sys.stderr.write("ssh: connect to host " + host + " port 255: Connection timed out\n")
    sys.exit(255)
if mode == "down_other":
    sys.stderr.write("ssh: Could not resolve hostname " + host + ": Name or service not known\n")
    sys.exit(255)
if mode == "slow" or (mode == "slow_stop" and is_stop):
    time.sleep(600)
if mode == "fail_stop" and is_stop:
    sys.stderr.write("Permission denied (publickey).\nsecond stderr line\n")
    sys.exit(255)
if mode == "hold_stop" and is_stop:
    gauge(1)
    try:
        time.sleep(1)
        res = subprocess.run(command, input=data, capture_output=True)
    finally:
        gauge(-1)
else:
    res = subprocess.run(command, input=data, capture_output=True)
out = res.stdout
if mode != "noboot":
    out = re.sub(rb"(?m)^boot .*$", ("boot fake-" + host).encode(), out)
sys.stdout.buffer.write(out)
sys.stdout.buffer.flush()
sys.stderr.buffer.write(res.stderr)
sys.exit(res.returncode)
'''


def remote_module():
    """flotilla.telemetry.remote_processes, or a test failure that says the module is not importable."""
    try:
        import flotilla.telemetry.remote_processes as module
    except ImportError as e:
        pytest.fail(f"flotilla/telemetry/remote_processes.py is not importable: {e}")
    return module


class FakeSsh:
    """The fake ssh of FLOTILLA_SSH: `path` is the executable; `calls()` the recorded calls, one dict each."""

    def __init__(self, base):
        self.dir = Path(base) / "ssh"
        (self.dir / "stdin").mkdir(parents=True)
        self.path = self.dir / "ssh"
        self.path.write_text(FAKE_SSH.replace("@PY@", sys.executable).replace("@DIR@", str(self.dir)))
        self.path.chmod(0o755)

    def mode(self, host, value):
        (self.dir / f"mode-{host}").write_text(value)

    def reset(self):
        for p in self.dir.glob("mode-*"):
            p.unlink(missing_ok=True)
        for name in ("calls.jsonl", "active", "peak"):
            (self.dir / name).unlink(missing_ok=True)
        shutil.rmtree(self.dir / "stdin", ignore_errors=True)
        (self.dir / "stdin").mkdir(exist_ok=True)

    def peak(self) -> int:
        """The most stop connections the fake had open at once (hold_stop mode); 0 when none were held."""
        p = self.dir / "peak"
        return int(p.read_text() or 0) if p.exists() else 0

    def calls(self, host=None) -> list[dict]:
        """The recorded calls (args, dest, rest, pid, env, stdin, host), oldest first; only those of host if given."""
        found = []
        p = self.dir / "calls.jsonl"
        if p.exists():
            for line in p.read_text().splitlines():
                if not line.strip():
                    continue
                c = json.loads(line)
                sp = self.dir / "stdin" / f"{c['pid']}.txt"
                c["stdin"] = sp.read_text() if sp.exists() else ""
                c["host"] = (c["dest"] or "").split("@")[-1].lower()
                found.append(c)
        return [c for c in found if host is None or c["host"] == host]


def write_record(home, host, *, session, user="root", port=255, identities=("/k/art",), identities_only="yes",
                 ts=None, end=True, known_hosts=()):
    """A record file of D12 in <home>/state/ssh-hosts/, written by the test (mode 600). known_hosts, when given, adds a
    known_hosts=<file> line for each file, after the identity lines (K1)."""
    folder = Path(home) / "state" / "ssh-hosts"
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9.@_-]", "_", f"{user or '-'}@{host}_{'-' if port is None else port}")
    lines = [f"host={host}", f"user={user or ''}", f"port={'' if port is None else port}"]
    lines += [f"identity={i}" for i in identities] if identities else ["identity="]
    lines += [f"known_hosts={k}" for k in known_hosts]
    lines += [f"identities_only={identities_only or ''}", f"session={session}",
              f"ts={int(time.time() if ts is None else ts)}"]
    if end:
        lines.append("end")
    path = folder / name
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    return path


def scan_args(host=RAVEN, *, user="root", port="255", identity="/k/art", identities_only="yes",
              command=("sh", "-s", "--", "scan")):
    """The argv serve gives ssh (D18): the options of the record, then the destination and the command."""
    args = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if port:
        args += ["-p", port]
    if user:
        args += ["-l", user]
    if identity:
        args += ["-i", identity]
    if identities_only:
        args += ["-o", f"IdentitiesOnly={identities_only}"]
    return args + [host, *command]


def local_item(body, pid):
    """The local process item of this pid (host null), or None."""
    for it in body.get("items", []):
        if it.get("kind") == "process" and it.get("pid") == pid and it.get("host") is None:
            return it
    return None


def remote_item(body, pid, host=RAVEN):
    """The remote process item of this pid on this host, or None."""
    for it in body.get("items", []):
        if it.get("kind") == "process" and it.get("pid") == pid and it.get("host") == host:
            return it
    return None


def local_container(body, cid):
    for it in body.get("items", []):
        if it.get("kind") == "container" and it.get("container") == cid[:12] and it.get("host") is None:
            return it
    return None


def remote_container(body, cid, host=RAVEN):
    for it in body.get("items", []):
        if it.get("kind") == "container" and it.get("container") == cid[:12] and it.get("host") == host:
            return it
    return None


def remote_entry(body, host=RAVEN):
    """The "remote" entry of GET /api/processes for this host, or None."""
    for e in body.get("remote") or []:
        if e.get("host") == host:
            return e
    return None


def proc_alive(pid: int) -> bool:
    """True while /proc/<pid> exists and is not a zombie."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return False
    return fields[0] != "Z"


def dead_pid() -> int:
    """The pid of a process that has ended and been reaped."""
    import subprocess
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def alerts_of(mc, screen, kind) -> list[str]:
    """The messages the agent in this screen got that carry an alert of this kind."""
    return [t for t in mc.typed(screen) if f'<flotilla-alert kind="{kind}"' in t]


def wait_alerts(mc, screen, kind, count=1, timeout=10.0) -> list[str]:
    end = time.monotonic() + timeout
    while True:
        found = alerts_of(mc, screen, kind)
        if len(found) >= count or time.monotonic() >= end:
            return found
        time.sleep(0.03)


def log_count(path: Path, needle: str) -> int:
    assert path.exists(), f"{path} does not exist"
    return sum(needle in ln for ln in path.read_text(errors="replace").splitlines())


def fmt_bytes(n) -> str:
    return processes_module().format_bytes(n)


def fmt_duration(seconds) -> str:
    return format_duration(seconds)


def cpu_text(cpu) -> str:
    return "unknown" if cpu is None else f"{round(cpu)}%"


def remote_stop_notice(command, pid, host, age, mem) -> str:
    """D38: the notice of a stopped remote process."""
    return (f"The user stopped `{command}` (pid {pid} on {host}, ran {fmt_duration(age)}, {fmt_bytes(mem)}) from the "
            "flotilla board. Do not start it again unless the user asks.")


def local_stop_notice(command, pid, age, mem) -> str:
    """The notice of a stopped local process (processes spec D25)."""
    return (f"The user stopped `{command}` (pid {pid}, ran {fmt_duration(age)}, {fmt_bytes(mem)}) from the flotilla "
            "board. Do not start it again unless the user asks.")


def container_stop_notice(name, image, host, age, mem) -> str:
    """D38: the notice of a stopped container; host None for a local one."""
    on = f" on {host}" if host else ""
    return (f"The user stopped container `{name}` ({image}{on}, ran {fmt_duration(age)}, {fmt_bytes(mem)}) from the "
            "flotilla board. Do not start it again unless the user asks.")


def ping_text_of(ev) -> str:
    """D40: the ping alert a process_ping event gives (process or container, local or remote)."""
    dur, mem, cpu = fmt_duration(ev["age_seconds"]), fmt_bytes(ev["mem_bytes"]), cpu_text(ev["cpu_pct"])
    host = ev.get("host")
    if ev["kind"] == "container":
        on = f" on {host}" if host else ""
        return (f"The user asks about your container `{ev['name']}` ({ev['image']}{on}, running {dur}, {cpu} CPU, "
                f"{mem}): it is still running. Decide whether you still need it: if not, stop it with docker stop; "
                "if it should keep running, leave it. No reply needed.")
    where = f" on {host}" if host else ""
    how = f' and host "{host}"' if host else ""
    return (f"The user asks about your process `{ev['command']}` (pid {ev['pid']}{where}, running {dur}, {cpu} CPU, "
            f"{mem}): it is still running. Decide whether you still need it: if not, stop it; if it should keep "
            f"running, call describe_process with its pid{how} to say what it is and why. No reply needed.")


ATTACHED_SCRIPT = "#!/bin/sh\nwhile :; do sleep 1; done\n"


def attached_client(jobs, home, sid, words, name="a"):
    """A process that looks like `docker <words>` and runs until killed: the attached client of D25, which the remote
    docker function does not reach. It is an executable file named docker in a new temp dir under home, started as
    [<dir>/docker, *words], so its argv is [/bin/sh, <dir>/docker, *words], as a real client's script would be."""
    folder = Path(tempfile.mkdtemp(prefix="attached-", dir=home))
    script = folder / "docker"
    script.write_text(ATTACHED_SCRIPT)
    script.chmod(0o755)
    return jobs.start([str(script), *words], env=job_env(home, sid, name))


class RBoard:
    """The test serve of the remote tests: the board of processes_fixtures with FLOTILLA_SSH on a FakeSsh, the fake
    docker first on PATH, and remote polls every 0.5 s unless the test says otherwise."""

    def __init__(self, board, ssh: FakeSsh, mc):
        self.board, self.ssh, self.mc = board, ssh, mc

    @property
    def jobs(self):
        return self.board.jobs

    @property
    def docker(self):
        return self.board.docker

    def start(self, **env):
        base = {
            "FLOTILLA_SSH": str(self.ssh.path),
            "FLOTILLA_SSH_HOSTS": "*.remote.example.com",
            "FLOTILLA_REMOTE_PROCESSES_SECONDS": str(SAMPLE),
            "FLOTILLA_PROCESS_KILL_SECONDS": PROCESS_KILL_SECONDS,
            "PATH": f"{self.board.docker.dir}:{self.mc.bin}:{os.environ.get('PATH', '')}",
        }
        base.update(env)
        self.board.start(**base)

    def session(self, name) -> str:
        return self.board.session(name)

    def record(self, host=RAVEN, **kw) -> Path:
        return write_record(self.mc.home, host, **kw)

    def get(self) -> dict:
        return self.board.get()

    def wait(self, pred, within=REMOTE_WITHIN) -> dict:
        end = time.monotonic() + within
        while True:
            body = self.get()
            if pred(body) or time.monotonic() >= end:
                return body
            time.sleep(0.03)

    def wait_item(self, pid, host=RAVEN, pred=None, within=REMOTE_WITHIN):
        """(the remote item of pid on host or None, the last reply)."""
        def ok(b):
            it = remote_item(b, pid, host)
            return it is not None and (pred is None or pred(it))
        body = self.wait(ok, within)
        return remote_item(body, pid, host), body

    def wait_container(self, cid, host=RAVEN, pred=None, within=REMOTE_WITHIN):
        def ok(b):
            it = remote_container(b, cid, host)
            return it is not None and (pred is None or pred(it))
        body = self.wait(ok, within)
        return remote_container(body, cid, host), body

    def wait_entry(self, host=RAVEN, pred=None, within=REMOTE_WITHIN):
        """(the remote entry of host or None, the last reply)."""
        def ok(b):
            e = remote_entry(b, host)
            return e is not None and (pred is None or pred(e))
        body = self.wait(ok, within)
        return remote_entry(body, host), body


@pytest.fixture
def ssh(mc):
    f = FakeSsh(mc.base)
    yield f
    for c in f.calls():
        mc.started_pids.append(c["pid"])


@pytest.fixture
def rb(board, ssh, mc) -> RBoard:
    return RBoard(board, ssh, mc)


class _SharedRBoard(RBoard):
    """Module-shared RBoard: serve and session 'a' start once per module."""

    def __init__(self, board, ssh: FakeSsh, mc):
        super().__init__(board, ssh, mc)
        self._sid_a: str | None = None

    def start(self, **env):
        if env:
            raise RuntimeError(f"shared_rb does not accept custom start() env: {env}")

    def session(self, name) -> str:
        if name == "a" and self._sid_a is not None:
            return self._sid_a
        return super().session(name)


@pytest.fixture(scope="module")
def _shared_rb_base():
    mc = make_ctl_flotilla()
    jobs = Jobs(mc.home)
    docker = FakeDocker(mc.base)
    ssh = FakeSsh(mc.base)
    rb_obj = _SharedRBoard(Board(mc, jobs, docker), ssh, mc)
    try:
        RBoard.start(rb_obj)
        rb_obj._sid_a = Board.session(rb_obj.board, "a")
        yield rb_obj
    finally:
        jobs.kill_all()
        for c in ssh.calls():
            mc.started_pids.append(c["pid"])
        mc.cleanup()


def _reset_shared_rb(rb_obj: _SharedRBoard):
    """Clear per-test jobs and reset remote poll history without recreating the session."""
    records = rb_obj.mc.home / "state" / "ssh-hosts"
    # A remote host remains polled while it has jobs, including the shared session's
    # runner. Removing the records alone therefore cannot isolate the next test.
    # Stop serve before resetting the fake so in-flight scans cannot write stale calls.
    restart = records.exists() or bool(rb_obj.get().get("remote"))
    if restart:
        rb_obj.mc.stop_server()
    rb_obj.jobs.kill_all()
    rb_obj.docker.reset()
    shutil.rmtree(records, ignore_errors=True)
    for c in rb_obj.ssh.calls():
        pid = c.get("pid")
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    rb_obj.ssh.reset()
    if restart:
        start = rb_obj.board.serve_env
        rb_obj.mc.start_server(**start)
        body = rb_obj.get()
        assert not body.get("remote"), "the fresh serve retained remote host state"


@pytest.fixture
def shared_rb(_shared_rb_base):
    try:
        yield _shared_rb_base
    finally:
        _reset_shared_rb(_shared_rb_base)

