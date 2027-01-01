"""Shared setup of the processes tests (specs/processes.md, Shared setup and Where).

The test serve samples every 0.5 s, with a fake docker (FakeDocker: a shell script that answers `ps` from a file and
records any other call) and a temp cgroup folder, so the real docker never runs. Jobs are real `sleep` and `python3`
processes that the test starts with its own FLOTILLA_HOME; each is killed by exact pid at teardown.
"""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import descendants
from ctl_fixtures import make_ctl_flotilla, start
from mcp_fixtures import connect, new_mcp, stable_id

SAMPLE = 0.2                   # FLOTILLA_PROCESSES_SECONDS of the test serve
WITHIN = 2 * SAMPLE + 2        # the spec's "within two samples": two sample intervals and 2 s
CLK_TCK = os.sysconf("SC_CLK_TCK")
GIB = 1 << 30
BUSY = [sys.executable, "-c", "while True: pass"]  # keeps one core busy (the spec's python3 -c 'while True: pass')


def processes_module():
    """flotilla.telemetry.processes, or a test failure that says the module is not there yet."""
    try:
        import flotilla.telemetry.processes as module
    except ImportError as e:
        pytest.fail(f"flotilla/telemetry/processes.py is not importable yet: {e}")
    return module


# ---- /proc of a pid the test started

def stat_fields(pid: int) -> list[str]:
    """/proc/<pid>/stat after the command name. fields[0] is field 3 (state), so field n is fields[n - 3]."""
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()


def start_ticks(pid: int) -> int:
    """Field 22 of /proc/<pid>/stat: the start time in clock ticks since boot."""
    return int(stat_fields(pid)[22 - 3])


def ppid_of(pid: int) -> int:
    return int(stat_fields(pid)[4 - 3])


def uptime() -> float:
    return float(Path("/proc/uptime").read_text().split()[0])


def cmdline(pid: int) -> list[str]:
    raw = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
    return [a for a in raw.split("\0") if a]


def environ_of(pid: int) -> dict:
    raw = Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace")
    return dict(kv.split("=", 1) for kv in raw.split("\0") if "=" in kv)


# ---- environments

def plain_env() -> dict:
    """This process's environment without any FLOTILLA_* variable: a process of no flotilla home."""
    return {k: v for k, v in os.environ.items() if not k.startswith("FLOTILLA_")}


def job_env(home, sid=None, name=None) -> dict:
    """The environment of a job of session `name` (stable id `sid`) on the board at `home`."""
    env = plain_env()
    env["FLOTILLA_HOME"] = str(home)
    if sid is not None:
        env["FLOTILLA_ID"] = sid
    if name is not None:
        env["FLOTILLA_NAME"] = name
    return env


# ---- the processes a test starts

class Jobs:
    """Processes the test starts. Every one is killed by exact pid at teardown, with the descendants it had."""

    def __init__(self, home):
        self.home = Path(home)
        self.popens: list[subprocess.Popen] = []
        self.pids: set[int] = set()

    def start(self, argv, env=None, sid=None, name=None) -> subprocess.Popen:
        """Start argv; with no env, as a job of session `name` (stable id `sid`) at this test's home."""
        if env is None:
            env = job_env(self.home, sid, name)
        p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.popens.append(p)
        self.pids.add(p.pid)
        return p

    def find(self, argv, timeout=3.0) -> int:
        """The pid of a process of this test (its FLOTILLA_HOME) whose command line is argv, e.g. one reparented when
        its shell exited; the pid is recorded for teardown."""
        end = time.monotonic() + timeout
        while True:
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                try:
                    if cmdline(pid) == argv and environ_of(pid).get("FLOTILLA_HOME") == str(self.home):
                        self.pids.add(pid)
                        return pid
                except OSError:
                    continue
            if time.monotonic() >= end:
                raise AssertionError(f"no process {argv} of this test")
            time.sleep(0.05)

    def kill_all(self):
        """SIGKILL every process this test started, by exact pid (and the descendants of the ones still alive)."""
        for p in self.popens:
            if p.poll() is None:
                self.pids.update(descendants(p.pid))
        for p in self.popens:
            if p.poll() is None:
                p.kill()
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for p in self.popens:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                pass
        self.popens.clear()
        self.pids.clear()


# ---- the fake docker and its cgroup tree

def container_id(name: str) -> str:
    """A full 64-hex container id for a test container name."""
    return hashlib.sha256(name.encode()).hexdigest()


class FakeDocker:
    """A stand-in for docker, given as FLOTILLA_DOCKER. `ps` prints the containers set by container() as `docker ps
    --no-trunc --format {{json .}}` does (one JSON object per line, Labels as "k=v,k=v"), or `Cannot connect` and exit 1
    while fail() is on. Any other command is appended to calls.txt and exits 0. The cgroup tree of the containers
    (cgroup v2 layout) is in self.cgroup."""

    def __init__(self, base):
        self.dir = Path(base) / "docker"
        self.dir.mkdir()
        self.path = self.dir / "docker"
        self.ps_file = self.dir / "ps.jsonl"
        self.ps_file.write_text("")
        self.fail_flag = self.dir / "fail"
        self.calls = self.dir / "calls.txt"
        self.cgroup = Path(base) / "cgroup"
        self.cgroup.mkdir()
        self.path.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = ps ]; then\n"
            f"  if [ -f '{self.fail_flag}' ]; then echo 'Cannot connect' >&2; exit 1; fi\n"
            f"  cat '{self.ps_file}'\n"
            "  exit 0\n"
            "fi\n"
            f"echo \"$@\" >> '{self.calls}'\n"
            "exit 0\n")
        self.path.chmod(0o755)
        self.rows: dict[str, dict] = {}

    def container(self, key, *, name, labels: dict, mem: int, image="redis:7", usage_usec=0) -> str:
        """Add a running container (name `name`, id derived from `key`) with these labels and memory.current; return its
        full id."""
        cid = container_id(key)
        self.rows[cid] = {
            "ID": cid, "Names": name, "Image": image, "Command": "\"redis-server\"", "CreatedAt": "2026-11-26 10:00:00",
            "RunningFor": "1 minute ago", "Ports": "", "State": "running", "Status": "Up 1 minute", "Size": "",
            "Labels": ",".join(f"{k}={v}" for k, v in labels.items()), "Mounts": "", "Networks": "bridge",
            "LocalVolumes": "0",
        }
        scope = self.scope(cid)
        scope.mkdir(parents=True, exist_ok=True)
        self._write(scope / "memory.current", f"{mem}\n")
        self.set_usage(cid, usage_usec)
        self._write_ps()
        return cid

    def scope(self, cid) -> Path:
        return self.cgroup / "system.slice" / f"docker-{cid}.scope"

    def set_usage(self, cid, usec: int):
        """The container's cpu.stat usage_usec, written atomically (the sampler may read at any time)."""
        self._write(self.scope(cid) / "cpu.stat", f"usage_usec {usec}\nuser_usec 0\nsystem_usec 0\n")

    def fail(self, on=True):
        if on:
            self.fail_flag.write_text("1")
        else:
            self.fail_flag.unlink(missing_ok=True)

    def reset(self):
        self.rows.clear()
        self._write_ps()
        self.fail(False)
        self.calls.unlink(missing_ok=True)
        shutil.rmtree(self.cgroup / "system.slice", ignore_errors=True)

    def _write_ps(self):
        self.ps_file.write_text("".join(json.dumps(row) + "\n" for row in self.rows.values()))

    @staticmethod
    def _write(path: Path, text: str):
        tmp = path.with_name("." + path.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, path)


class OneCore:
    """Keeps a container's usage_usec rising at exactly one core (a daemon thread) until stop()."""

    def __init__(self, docker: FakeDocker, cid: str):
        self.docker, self.cid = docker, cid
        self.done = threading.Event()
        t0 = time.monotonic()

        def run():
            while not self.done.is_set():
                docker.set_usage(cid, int((time.monotonic() - t0) * 1_000_000))
                time.sleep(0.02)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def stop(self):
        self.done.set()
        self.thread.join(2)


# ---- the test serve

def item_of(body: dict, pid: int, kind="process") -> dict | None:
    """The item of GET /api/processes for this pid (kind "process"), or None."""
    for it in body.get("items", []):
        if it.get("kind") == kind and it.get("pid") == pid:
            return it
    return None


def container_item(body: dict, cid: str) -> dict | None:
    for it in body.get("items", []):
        if it.get("kind") == "container" and it.get("container") == cid[:12]:
            return it
    return None


class Board:
    """The test serve (flotilla serve sampling every 0.5 s, the fake docker, a temp cgroup root), the sessions made
    with the fake SDK agent, and the jobs of this test."""

    def __init__(self, mc, jobs: Jobs, docker: FakeDocker):
        self.mc, self.jobs, self.docker = mc, jobs, docker
        self.serve_env: dict = {}
        self.fakes: dict[str, dict] = {}

    def start(self, **env):
        """Start flotilla serve; env overrides the defaults (FLOTILLA_PROCESSES_SECONDS=0.5, the fake docker)."""
        self.serve_env = {
            "FLOTILLA_PROCESSES_SECONDS": str(SAMPLE),
            "FLOTILLA_DOCKER": str(self.docker.path),
            "FLOTILLA_CGROUP_ROOT": str(self.docker.cgroup),
            **env,
        }
        start(self.mc, **self.serve_env)

    def restart(self):
        self.mc.stop_server()
        start(self.mc, **self.serve_env)

    def session(self, name) -> str:
        """A session made with the fake SDK agent; returns its stable id."""
        _, fake = new_mcp(self.mc, name)
        self.fakes[name] = fake
        return stable_id(self.mc, name)

    def client(self, name):
        """The board tools of session `name`, called the way its fake agent calls them."""
        return connect(self.mc, name)

    def get(self) -> dict:
        return self.mc.get_json("/api/processes")

    def wait_item(self, pid, pred=None, within=WITHIN):
        """Poll GET /api/processes until the item of pid exists and pred(item) holds, for at most `within` s.
        Returns (item or None, the last reply)."""
        end = time.monotonic() + within
        while True:
            body = self.get()
            it = item_of(body, pid)
            if it is not None and (pred is None or pred(it)):
                return it, body
            if time.monotonic() >= end:
                return it, body
            time.sleep(0.03)

    def wait_container(self, cid, pred=None, within=WITHIN):
        end = time.monotonic() + within
        while True:
            body = self.get()
            it = container_item(body, cid)
            if it is not None and (pred is None or pred(it)):
                return it, body
            if time.monotonic() >= end:
                return it, body
            time.sleep(0.03)

    def wait_gone(self, pid, within=WITHIN) -> dict:
        """Poll until pid has no item (it ended); returns the last reply."""
        end = time.monotonic() + within
        while True:
            body = self.get()
            if item_of(body, pid) is None or time.monotonic() >= end:
                return body
            time.sleep(0.03)

    def wait_sampled(self, within=WITHIN) -> dict:
        """Wait for a sample (sampled_ts and host figures are set); returns the reply."""
        end = time.monotonic() + within
        body = self.get()
        while (body.get("sampled_ts") is None or body.get("host") is None) and time.monotonic() < end:
            time.sleep(0.03)
            body = self.get()
        return body


def describe_error(body: dict) -> str:
    """A short text of a reply, for an assertion message."""
    return json.dumps(body)[:1200]


@pytest.fixture
def jobs(mc) -> Jobs:
    j = Jobs(mc.home)
    yield j
    j.kill_all()


@pytest.fixture
def docker(mc) -> FakeDocker:
    return FakeDocker(mc.base)


@pytest.fixture
def board(mc, jobs, docker) -> Board:
    return Board(mc, jobs, docker)


class _SharedBoard(Board):
    """Module-shared Board: serve and session 'a' are started once per module; start(**env) is a no-op."""

    def __init__(self, mc, jobs: Jobs, docker: FakeDocker):
        super().__init__(mc, jobs, docker)
        self._sid_a: str | None = None

    def start(self, **env):
        if env:
            raise RuntimeError(f"shared_board does not accept custom start() env: {env}")

    def session(self, name) -> str:
        if name == "a" and self._sid_a is not None:
            return self._sid_a
        return super().session(name)


@pytest.fixture(scope="module")
def _shared_board_base():
    mc = make_ctl_flotilla()
    jobs = Jobs(mc.home)
    docker = FakeDocker(mc.base)
    b = _SharedBoard(mc, jobs, docker)
    try:
        Board.start(b)
        b._sid_a = Board.session(b, "a")
        yield b
    finally:
        jobs.kill_all()
        mc.cleanup()


def _reset_shared_board(b: _SharedBoard):
    dead_pids = set(b.jobs.pids)
    dead_cids = {cid[:12] for cid in b.docker.rows}
    b.jobs.kill_all()
    b.docker.reset()
    if dead_pids or dead_cids:
        end = time.monotonic() + max(WITHIN, 5.0)
        while True:
            items = b.get().get("items", [])
            if not any(i.get("pid") in dead_pids or i.get("container") in dead_cids for i in items) or time.monotonic() >= end:
                break
            time.sleep(0.03)


@pytest.fixture
def shared_board(_shared_board_base):
    try:
        yield _shared_board_base
    finally:
        _reset_shared_board(_shared_board_base)
