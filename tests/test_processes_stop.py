"""Tests for specs/processes.md D21-D29 (stop a job or a container, refusals, the notice that tells the session), D34
(the processes and describe_process tools are offered to every role, in the Claude runner and in `flotilla mcp-tools`)
and D35 (the contract text in prompts/contract-mcp.md).

The serve tests run a real flotilla serve with FLOTILLA_PROCESSES_SECONDS=0.5 and a session `a` started with the fake
SDK agent. A job of `a` is a real process started here with FLOTILLA_HOME, FLOTILLA_ID and FLOTILLA_NAME in its
environment; every such process is killed by its exact pid in teardown. Docker is always the fake script from
`docker_fake` (FLOTILLA_DOCKER) with a temp cgroup folder (FLOTILLA_CGROUP_ROOT); the real docker is never run.
"""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
from conftest import REPO, descendants, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, make_ctl_flotilla, new_idle, post, start
from mcp_fixtures import mcp_session, new_mcp, stable_id
from test_r3_mcp import RawStdio
from flotilla.telemetry.processes import format_bytes
from flotilla.infra.timing import format_duration

SERVE = {"FLOTILLA_PROCESSES_SECONDS": "0.5"}
ALERT_TAG = 'flotilla-alert kind="process_stopped"'
CONTRACT = REPO / "prompts" / "contract-mcp.md"


# ---- helpers: processes, their starts and liveness


def proc_start(pid: int) -> int:
    """Field 22 of /proc/<pid>/stat (the start time in clock ticks)."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[19])


def proc_alive(pid: int) -> bool:
    """True while /proc/<pid> exists and is not a zombie."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return False
    return fields[0] != "Z"


def spawn(flotilla, argv, sid=None, name=None, home=None, **extra):
    """Start a process with an environment like a job's: FLOTILLA_HOME (serve's home by default), FLOTILLA_ID and
    FLOTILLA_NAME when given. Its pid is killed in teardown."""
    env = {"PATH": os.environ["PATH"], "HOME": str(flotilla.user_home),
           "FLOTILLA_HOME": str(home or flotilla.home)}
    if sid is not None:
        env["FLOTILLA_ID"] = sid
    if name is not None:
        env["FLOTILLA_NAME"] = name
    env.update(extra)
    p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, cwd=str(flotilla.base))
    flotilla.procs.append(p)
    return p


def track(flotilla, pid):
    """Have the teardown kill this pid too (a process that is not our child, such as a reparented sleep)."""
    flotilla.started_pids.append(pid)


def stop(flotilla, body):
    """POST /api/processes/stop with this body; return (status, parsed body)."""
    return post(flotilla, "/api/processes/stop", body, timeout=20)


def process_stops(flotilla):
    return events_of(flotilla, "process_stop")


def notices(flotilla, screen):
    """The texts the agent in this screen got that carry a process_stopped alert."""
    return [t for t in flotilla.typed(screen) if ALERT_TAG in t]


def wait_notices(flotilla, screen, count, timeout=20.0):
    """Wait until the agent in this screen has got `count` alert messages; return them."""
    wait_for(lambda: len(notices(flotilla, screen)) >= count, timeout, 0.1)
    return notices(flotilla, screen)


def bytes_text(n: int) -> str:
    """format_bytes as D30 spells it: base 1024, one decimal below 10 with a trailing .0 dropped, an integer from 10 up."""
    if n < 1024:
        return f"{n} B"
    value, i = Decimal(n), 0
    units = ["B", "KB", "MB", "GB", "TB"]
    while value >= 1024 and i < len(units) - 1:
        value /= 1024
        i += 1
    precision = Decimal("0.1") if value < 10 else Decimal(1)
    rounded = value.quantize(precision, rounding=ROUND_HALF_UP)
    if rounded == 1024 and i < len(units) - 1:
        return f"1 {units[i + 1]}"
    return f"{str(rounded).removesuffix('.0')} {units[i]}"


@pytest.mark.parametrize("size, expected", [
    (1280 * 1024, "1.3 MB"),
    (10 * 1024 + 512, "11 KB"),
    (1024 ** 2 - 512, "1 MB"),
])
def test_process_notice_bytes_round_half_up(size, expected):
    """Check that stop notices and the board round ties up and promote 1024 KB."""
    assert bytes_text(size) == expected
    assert format_bytes(size) == bytes_text(size)


def process_notice(pid, command, age, mem):
    """The notice for a stopped process (D25)."""
    return (f"The user stopped `{command}` (pid {pid}, ran {format_duration(age)}, {bytes_text(mem)}) from the "
            "flotilla board. Do not start it again unless the user asks.")


def container_notice(name, image, age, mem):
    """The notice for a stopped container (D25)."""
    return (f"The user stopped container `{name}` ({image}, ran {format_duration(age)}, {bytes_text(mem)}) from the "
            "flotilla board. Do not start it again unless the user asks.")


@pytest.fixture
def served(ctl):
    """A serve with FLOTILLA_PROCESSES_SECONDS=0.5, a running idle session a. Returns (ctl, a's stable id, fake)."""
    start(ctl, **SERVE)
    _, fake = new_idle(ctl, name="a")
    return ctl, stable_id(ctl, "a"), fake


# ---- helpers: the fake docker (FLOTILLA_DOCKER) and its cgroup folder (FLOTILLA_CGROUP_ROOT)


FAKE_DOCKER = r"""#!/bin/bash
# fake docker for tests/test_processes_stop.py: `ps` prints ps.jsonl; `stop` records its arguments in stops.log and
# fails with two stderr lines when the file fail_stop exists
d="@DIR@"
case "$1" in
  ps) cat "$d/ps.jsonl" ;;
  stop) echo "$*" >> "$d/stops.log"
        if [ -e "$d/fail_stop" ]; then printf 'Error: first line\nsecond line\n' >&2; exit 1; fi ;;
  *) echo "fake docker: unexpected $*" >&2; exit 2 ;;
esac
"""


class DockerFake:
    """A fake docker with containers; the ps listing and the cgroup files are written per container."""

    def __init__(self, folder: Path):
        self.dir = folder
        self.dir.mkdir()
        self.bin = folder / "docker"
        self.bin.write_text(FAKE_DOCKER.replace("@DIR@", str(folder)))
        self.bin.chmod(0o755)
        self.cgroup = folder / "cgroup"
        self.cgroup.mkdir()
        self.containers: list[dict] = []

    @staticmethod
    def full_id(name: str) -> str:
        """A 64-hex container id, the same for the same name."""
        return hashlib.sha256(name.encode()).hexdigest()

    def add(self, name, image, labels: dict):
        """Add a running container with these labels; writes its cgroup files (memory 3 MiB) and the ps listing."""
        full = self.full_id(name)
        scope = self.cgroup / "system.slice" / f"docker-{full}.scope"
        scope.mkdir(parents=True)
        (scope / "cpu.stat").write_text("usage_usec 1000\nuser_usec 800\nsystem_usec 200\n")
        (scope / "memory.current").write_text(f"{3 * 1024 ** 2}\n")
        self.containers.append({
            "ID": full, "Names": name, "Image": image, "Command": '"redis-server"',
            "CreatedAt": "2026-11-26 10:00:00 +0000 UTC", "RunningFor": "5 minutes ago", "State": "running",
            "Status": "Up 5 minutes", "Labels": ",".join(f"{k}={v}" for k, v in labels.items()), "Ports": "",
            "Size": "0B", "Mounts": "", "Networks": "bridge", "LocalVolumes": "0",
        })
        (self.dir / "ps.jsonl").write_text("".join(json.dumps(c) + "\n" for c in self.containers))
        return full

    def stops(self) -> list[str]:
        """The `docker` arguments of every stop the fake got, as one line each."""
        p = self.dir / "stops.log"
        return p.read_text().splitlines() if p.exists() else []

    def fail_stop(self):
        (self.dir / "fail_stop").write_text("1")

    def reset(self):
        self.containers.clear()
        (self.dir / "ps.jsonl").write_text("")
        (self.dir / "fail_stop").unlink(missing_ok=True)
        (self.dir / "stops.log").unlink(missing_ok=True)
        shutil.rmtree(self.cgroup / "system.slice", ignore_errors=True)


@pytest.fixture
def docker(tmp_path):
    return DockerFake(tmp_path / "docker")


def start_with_docker(flotilla, fake: DockerFake, **extra):
    """Start serve with the fake docker and the fake cgroup folder, plus the serve timings."""
    start(flotilla, **SERVE, FLOTILLA_DOCKER=str(fake.bin), FLOTILLA_CGROUP_ROOT=str(fake.cgroup), **extra)


@pytest.fixture(scope="module")
def _shared_stop():
    ctl = make_ctl_flotilla()
    df = DockerFake(ctl.base / "docker")
    try:
        start_with_docker(ctl, df)
        _, fake = new_idle(ctl, name="a")
        yield ctl, stable_id(ctl, "a"), fake, df
    finally:
        ctl.cleanup()


@pytest.fixture
def shared_stop(_shared_stop):
    ctl, sid, fake, df = _shared_stop
    n_procs = len(ctl.procs)
    n_pids = len(ctl.started_pids)
    try:
        yield ctl, sid, fake, df
    finally:
        df.reset()
        for p in ctl.procs[n_procs:]:
            if p.poll() is None:
                p.kill()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    pass
        for pid in ctl.started_pids[n_pids:]:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        del ctl.procs[n_procs:]
        del ctl.started_pids[n_pids:]


# ---- D21: stop


@needs_screen
@pytest.mark.serial
def test_d21_stop_terminates_a_job_and_logs_it(served):
    """D21: POST /api/processes/stop {pid, start} of a job of a sends SIGTERM and replies within 2 s with
    {id: p1, outcome: terminated, pids: [pid]}; the process is gone, and a process_stop event is logged."""
    ctl, sid, _ = served
    p = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    t0 = time.monotonic()
    status, body = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid)})
    elapsed = time.monotonic() - t0
    assert elapsed < 2, elapsed
    assert (status, body) == (200, {"id": "p1", "outcome": "terminated", "pids": [p.pid]})
    assert p.wait(timeout=5) == -signal.SIGTERM
    got = [(e["id"], e["pid"], e["outcome"], e["by"], e["session"], e["pids"]) for e in process_stops(ctl)]
    assert got == [("p1", p.pid, "terminated", "user", sid, [p.pid])], got


@needs_screen
def test_d22_survivors_of_sigterm_are_killed_after_kill_seconds(ctl):
    """D22: a job `sh -c 'trap "" TERM; sleep 600 & wait'` ignores SIGTERM and so does its sleep; stopped through the
    shell's pid with FLOTILLA_PROCESS_KILL_SECONDS=1, the reply's outcome is killed after at least 1 s, lists both pids,
    and both are gone."""
    start(ctl, **SERVE, FLOTILLA_PROCESS_KILL_SECONDS="1")
    new_idle(ctl, name="a")
    sid = stable_id(ctl, "a")
    sh = spawn(ctl, ["sh", "-c", 'trap "" TERM; sleep 600 & wait'], sid=sid, name="a")
    kids = wait_for(lambda: descendants(sh.pid), timeout=5, interval=0.05)
    assert kids, "the shell has no sleep child yet"
    sleep_pid = kids[0]
    track(ctl, sleep_pid)
    t0 = time.monotonic()
    status, body = stop(ctl, {"pid": sh.pid, "start": proc_start(sh.pid)})
    elapsed = time.monotonic() - t0
    assert status == 200, body
    assert (body["id"], body["outcome"]) == ("p1", "killed"), body
    assert sorted(body["pids"]) == sorted([sh.pid, sleep_pid]), body
    assert elapsed >= 1.0, elapsed
    assert sh.wait(timeout=5) == -signal.SIGKILL
    assert wait_for(lambda: not proc_alive(sleep_pid), timeout=5, interval=0.1), "the sleep survived SIGKILL"


# ---- D23: refusals of a process stop


@needs_screen
def test_d23_pid_1_is_refused_as_another_users(shared_stop):
    """D23: {pid: 1, start} is refused with 409 "pid 1 belongs to another user", and logs no event."""
    if os.getuid() == 0:
        pytest.skip("run as an unprivileged user: pid 1 is then the same user's")
    ctl, _, _, _ = shared_stop
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"pid": 1, "start": proc_start(1)})
    assert (status, body) == (409, {"detail": "pid 1 belongs to another user"})
    assert process_stops(ctl)[before:] == []


@needs_screen
def test_d23_a_start_that_does_not_match_is_refused(shared_stop):
    """D23: a start that does not match the process gives 409 "pid <n> is no longer the process listed"; no event."""
    ctl, _, _, _ = shared_stop
    p = spawn(ctl, ["sleep", "600"])
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid) + 1})
    assert (status, body) == (409, {"detail": f"pid {p.pid} is no longer the process listed"})
    assert proc_alive(p.pid) and p.poll() is None, "a refused stop must not signal the process"
    assert process_stops(ctl)[before:] == []


@needs_screen
def test_d23_a_pid_that_does_not_exist_is_404(shared_stop):
    """D23: a pid that does not exist gives 404 "no process <n>"; no event."""
    ctl, _, _, _ = shared_stop
    dead = subprocess.Popen(["true"])
    dead.wait()
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"pid": dead.pid, "start": 1})
    assert (status, body) == (404, {"detail": f"no process {dead.pid}"})
    assert process_stops(ctl)[before:] == []


@needs_screen
def test_d23_session_a_runner_child_is_machinery_and_is_refused(shared_stop):
    """D23: a pid of session a's machinery (the fake SDK agent is a runner child) gives 409 "pid <n> is part of session
    a's machinery; stop the session instead", and nothing is signalled."""
    ctl, _, fake, _ = shared_stop
    pid = fake["pid"]
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"pid": pid, "start": proc_start(pid)})
    assert (status, body) == (409, {"detail": f"pid {pid} is part of session a's machinery; stop the session instead"})
    assert proc_alive(pid), "the machinery must not be signalled"
    assert process_stops(ctl)[before:] == []


@needs_screen
def test_d23_serve_itself_is_refused(shared_stop):
    """D23: serve's own pid gives 409 "pid <n> is flotilla serve"; no event."""
    ctl, _, _, _ = shared_stop
    pid = ctl.server.pid
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"pid": pid, "start": proc_start(pid)})
    assert (status, body) == (409, {"detail": f"pid {pid} is flotilla serve"})
    assert ctl.server.poll() is None, "serve must still be running"
    assert process_stops(ctl)[before:] == []


@needs_screen
@pytest.mark.parametrize("body", [
    {},
    {"start": 1},
    {"pid": 1, "start": 1, "container": "abc"},
], ids=["neither", "start-only", "both"])
def test_d23_a_body_with_neither_or_both_targets_is_422(shared_stop, body):
    """D23: a body with neither pid nor container, or with both, gives 422; no event."""
    ctl, _, _, _ = shared_stop
    before = len(process_stops(ctl))
    status, _ = stop(ctl, body)
    assert status == 422
    assert process_stops(ctl)[before:] == []


# ---- D24: container stop


@needs_screen
def test_d24_a_labelled_container_is_stopped_with_docker_stop(ctl, docker):
    """D24: POST {container: <a's 12-char id>} runs `docker stop -t 10 <full id>` and replies {id: p1, outcome: stopped,
    pids: []}; a process_stop event of kind container is logged."""
    start_with_docker(ctl, docker)
    _, _ = new_idle(ctl, name="a")
    sid = stable_id(ctl, "a")
    full = docker.add("web-a", "redis:7", {"flotilla.session": "a", "flotilla.id": sid})
    status, body = stop(ctl, {"container": full[:12]})
    assert (status, body) == (200, {"id": "p1", "outcome": "stopped", "pids": []}), body
    assert docker.stops() == [f"stop -t 10 {full}"]
    got = [(e["kind"], e["outcome"], e["by"], e["container"] in (full, full[:12]), e["name"], e["image"])
           for e in process_stops(ctl)]
    assert got == [("container", "stopped", "user", True, "web-a", "redis:7")], got


@needs_screen
@pytest.mark.parametrize("name, labels", [
    ("loose", {}),
    ("nomad-task", {"com.hashicorp.nomad.alloc_id": "5e4c3b2a-0000-0000-0000-000000000000"}),
], ids=["unlabelled", "nomad"])
def test_d24_a_container_without_a_flotilla_label_is_refused(shared_stop, name, labels):
    """D24: a container with neither flotilla.id nor flotilla.session (unlabelled, or a Nomad one) gives 409
    "container <id12> has no flotilla label"; docker stop is not run and no event is logged."""
    ctl, _, _, docker = shared_stop
    full = docker.add(name, "busybox", labels)
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"container": full[:12]})
    assert (status, body) == (409, {"detail": f"container {full[:12]} has no flotilla label"}), body
    assert docker.stops() == []
    assert process_stops(ctl)[before:] == []


@needs_screen
def test_d24_an_unknown_container_is_404(shared_stop):
    """D24: an id that no container has gives 404 "no container <id>"; no event."""
    ctl, _, _, _ = shared_stop
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"container": "deadbeef0000"})
    assert (status, body) == (404, {"detail": "no container deadbeef0000"}), body
    assert process_stops(ctl)[before:] == []


@needs_screen
def test_d24_a_failed_docker_stop_is_500_and_logs_nothing(shared_stop):
    """D24: when docker stop exits non-zero, the reply is 500 "docker stop failed: <first stderr line>" and no event is
    logged."""
    ctl, sid, _, docker = shared_stop
    full = docker.add("web-a", "redis:7", {"flotilla.session": "a", "flotilla.id": sid})
    docker.fail_stop()
    before = len(process_stops(ctl))
    status, body = stop(ctl, {"container": full[:12]})
    assert (status, body) == (500, {"detail": "docker stop failed: Error: first line"}), body
    assert process_stops(ctl)[before:] == []


# ---- D25: the notice tells the session, straight through push_peer


@needs_screen
@pytest.mark.serial
def test_d25_a_stopped_job_is_told_to_the_running_session_at_once(served):
    """D25: after a stop of a job of a while a runs, a gets one <flotilla-alert kind="process_stopped"> with the text
    "The user stopped `sleep 600` (pid N, ran <duration>, <bytes>) from the flotilla board. Do not start it again unless
    the user asks.", delivered within 3 s (outside the 5 s alert batching); the alert and process_stop_notified
    {ids: ["p1"]} are logged."""
    ctl, sid, _ = served
    p = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    status, _ = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid)})
    assert status == 200
    t0 = time.monotonic()
    got = wait_notices(ctl, "flotilla_a", 1, timeout=3)
    assert time.monotonic() - t0 < 3
    ev = [e for e in process_stops(ctl) if e["pid"] == p.pid][0]
    want = process_notice(p.pid, "sleep 600", ev["age_seconds"], ev["mem_bytes"])
    assert len(got) == 1 and want in got[0], (got, want)
    alerts = [e for e in events_of(ctl, "alert") if e.get("kind") == "process_stopped"]
    assert len(alerts) == 1, alerts
    assert (alerts[0]["to"], alerts[0]["delivery"]) == ("a", "peer"), alerts[0]
    assert want in alerts[0]["text"], alerts[0]
    assert [e["ids"] for e in events_of(ctl, "process_stop_notified")] == [["p1"]]


@needs_screen
def test_d25_a_stopped_container_is_told_by_its_name_and_image(ctl, docker):
    """D25: after a stop of container web-a (redis:7) of a, a is told "The user stopped container `web-a` (redis:7,
    ran <duration>, <bytes>) from the flotilla board. Do not start it again unless the user asks."."""
    start_with_docker(ctl, docker)
    _, fake = new_idle(ctl, name="a")
    sid = stable_id(ctl, "a")
    full = docker.add("web-a", "redis:7", {"flotilla.session": "a", "flotilla.id": sid})
    status, body = stop(ctl, {"container": full[:12]})
    assert status == 200, body
    got = wait_notices(ctl, "flotilla_a", 1, timeout=10)
    ev = process_stops(ctl)[0]
    want = container_notice("web-a", "redis:7", ev["age_seconds"], ev["mem_bytes"])
    assert len(got) == 1 and want in got[0], (got, want)
    assert [e["ids"] for e in events_of(ctl, "process_stop_notified")] == [["p1"]]


# ---- D26: not running: the notice waits for the resume


@needs_screen
def test_d26_a_stop_while_a_is_stopped_is_told_once_after_resume(served):
    """D26: a job of a stopped while a is stopped sends no alert; after `flotilla resume a` the alert goes out once."""
    ctl, sid, _ = served
    p = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    status, _ = post(ctl, "/api/sessions/a/stop", {}, timeout=60)
    assert status == 200
    ctl.wait_session("a", {"running": False})
    status, body = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid)})
    assert (status, body.get("outcome")) == (200, "terminated"), body
    quiet(10)
    assert notices(ctl, "flotilla_a") == [], "a stopped session must get no alert"
    assert [e for e in events_of(ctl, "alert") if e.get("kind") == "process_stopped"] == []

    r = cli(ctl, "resume", "a", timeout=60)
    assert r.returncode == 0, r.stderr
    ctl.wait_session("a", {"running": True, "status": "idle"})
    got = wait_notices(ctl, "flotilla_a", 1, timeout=30)
    quiet(10)
    assert len(notices(ctl, "flotilla_a")) == 1 and len(got) == 1, notices(ctl, "flotilla_a")


@needs_screen
def test_d26_a_serve_restart_between_stop_and_resume_still_delivers(served):
    """D26: a serve restart between the stop and the resume still delivers the notice, once."""
    ctl, sid, _ = served
    p = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    post(ctl, "/api/sessions/a/stop", {}, timeout=60)
    ctl.wait_session("a", {"running": False})
    status, _ = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid)})
    assert status == 200
    ctl.stop_server()
    start(ctl, **SERVE)
    r = cli(ctl, "resume", "a", timeout=60)
    assert r.returncode == 0, r.stderr
    ctl.wait_session("a", {"running": True, "status": "idle"})
    wait_notices(ctl, "flotilla_a", 1, timeout=30)
    quiet(10)
    assert len(notices(ctl, "flotilla_a")) == 1, notices(ctl, "flotilla_a")


@needs_screen
def test_d26_a_serve_restart_after_delivery_never_sends_it_again(served):
    """D26: once delivered, a serve restart does not send the notice again (the fold's notified_ts)."""
    ctl, sid, fake = served
    p = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    status, _ = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid)})
    assert status == 200
    wait_notices(ctl, "flotilla_a", 1, timeout=10)
    ctl.stop_server()
    start(ctl, **SERVE)
    quiet(10)
    assert len(notices(ctl, "flotilla_a")) == 1, notices(ctl, "flotilla_a")
    assert [e["ids"] for e in events_of(ctl, "process_stop_notified")] == [["p1"]]


# ---- D27: two stops while stopped: one alert, two lines, in stop order


@needs_screen
def test_d27_two_stops_while_stopped_give_one_alert_with_two_lines_in_order(served):
    """D27: two stops of a's jobs while a is stopped give one alert after the resume: two lines in stop order, and
    process_stop_notified {ids: ["p1", "p2"]}."""
    ctl, sid, _ = served
    j1 = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    j2 = spawn(ctl, ["sleep", "601"], sid=sid, name="a")
    post(ctl, "/api/sessions/a/stop", {}, timeout=60)
    ctl.wait_session("a", {"running": False})
    for j in (j1, j2):
        status, _ = stop(ctl, {"pid": j.pid, "start": proc_start(j.pid)})
        assert status == 200
    r = cli(ctl, "resume", "a", timeout=60)
    assert r.returncode == 0, r.stderr
    ctl.wait_session("a", {"running": True, "status": "idle"})
    wait_notices(ctl, "flotilla_a", 1, timeout=30)
    quiet(10)
    msgs = notices(ctl, "flotilla_a")
    assert len(msgs) == 1, msgs
    by_pid = {e["pid"]: e for e in process_stops(ctl)}
    first = process_notice(j1.pid, "sleep 600", by_pid[j1.pid]["age_seconds"], by_pid[j1.pid]["mem_bytes"])
    second = process_notice(j2.pid, "sleep 601", by_pid[j2.pid]["age_seconds"], by_pid[j2.pid]["mem_bytes"])
    lines = msgs[0].splitlines()
    assert first in msgs[0]
    assert second in msgs[0]
    where = [next(i for i, ln in enumerate(lines) if want in ln) for want in (first, second)]
    assert where[0] < where[1], (where, lines)
    assert [e["ids"] for e in events_of(ctl, "process_stop_notified")] == [["p1", "p2"]]


# ---- D28: no one to tell


@needs_screen
def test_d28_off_board_and_self_process_stops_tell_nobody(shared_stop):
    """D28: a stop of an off_board job (FLOTILLA_ID names no session on the board) and of a self process (same uid,
    no FLOTILLA_ID) logs process_stop with session null and sends no alert to anyone."""
    ctl, _, _, _ = shared_stop
    before_stops = len(process_stops(ctl))
    before_alerts = len([e for e in events_of(ctl, "alert") if e.get("kind") == "process_stopped"])
    before_notified = len(events_of(ctl, "process_stop_notified"))
    before_notices = len(notices(ctl, "flotilla_a"))
    off = spawn(ctl, ["sleep", "600"], sid="0000dead", name="gone")
    selfish = spawn(ctl, [sys.executable, "-c", "while True: pass"])
    for proc in (off, selfish):
        status, body = stop(ctl, {"pid": proc.pid, "start": proc_start(proc.pid)})
        assert (status, body.get("outcome")) == (200, "terminated"), body
    quiet(10)
    got = process_stops(ctl)[before_stops:]
    assert [e["session"] for e in got] == [None, None], got
    assert [e for e in events_of(ctl, "alert") if e.get("kind") == "process_stopped"][before_alerts:] == []
    assert events_of(ctl, "process_stop_notified")[before_notified:] == []
    assert notices(ctl, "flotilla_a")[before_notices:] == []


@needs_screen
def test_d28_a_container_with_no_session_on_the_board_tells_nobody(shared_stop):
    """D28: a stop of a container whose labels name no session on the board logs process_stop with session null and
    sends nothing."""
    ctl, _, _, docker = shared_stop
    before_stops = len(process_stops(ctl))
    before_alerts = len([e for e in events_of(ctl, "alert") if e.get("kind") == "process_stopped"])
    before_notified = len(events_of(ctl, "process_stop_notified"))
    before_notices = len(notices(ctl, "flotilla_a"))
    full = docker.add("ghost", "redis:7", {"flotilla.id": "0000dead"})
    status, body = stop(ctl, {"container": full[:12]})
    assert (status, body.get("outcome")) == (200, "stopped"), body
    quiet(10)
    got = process_stops(ctl)[before_stops:]
    assert [(e["kind"], e["session"]) for e in got] == [("container", None)], got
    assert [e for e in events_of(ctl, "alert") if e.get("kind") == "process_stopped"][before_alerts:] == []
    assert events_of(ctl, "process_stop_notified")[before_notified:] == []
    assert notices(ctl, "flotilla_a")[before_notices:] == []


# ---- D29: stops are keyed by the stable id, so a rename keeps the notice


@needs_screen
def test_d29_a_renamed_session_gets_the_notice_of_a_stop_made_before_the_rename(served):
    """D29: a job of a is stopped while a is stopped; a is renamed to b and resumed, and b gets the alert (the stop is
    keyed by a's stable id)."""
    ctl, sid, _ = served
    p = spawn(ctl, ["sleep", "600"], sid=sid, name="a")
    post(ctl, "/api/sessions/a/stop", {}, timeout=60)
    ctl.wait_session("a", {"running": False})
    status, _ = stop(ctl, {"pid": p.pid, "start": proc_start(p.pid)})
    assert status == 200
    r = cli(ctl, "rename", "a", "b")
    assert r.returncode == 0, r.stderr
    r = cli(ctl, "resume", "b", timeout=60)
    assert r.returncode == 0, r.stderr
    ctl.wait_session("b", {"running": True, "status": "idle"})
    got = wait_notices(ctl, "flotilla_b", 1, timeout=30)
    ev = [e for e in process_stops(ctl) if e["pid"] == p.pid][0]
    want = process_notice(p.pid, "sleep 600", ev["age_seconds"], ev["mem_bytes"])
    assert len(got) == 1 and want in got[0], (got, want)
    assert ev["session"] == sid, ev
    quiet(10)
    assert len(notices(ctl, "flotilla_b")) == 1


# ---- D34: the tools are offered to every role, in the Claude runner and in flotilla mcp-tools

ROLES = ["worker", "verifier", "manager"]


@needs_screen
@pytest.mark.parametrize("role", ROLES)
def test_d34_claude_runner_offers_processes_and_describe_process(shared_stop, role):
    """D34: an SDK session of role <role> has processes and describe_process among its in-process board tools."""
    ctl, _, _, _ = shared_stop
    _, _, tools = mcp_session(ctl, None, "--role", role)
    names = tools.tool_names()
    assert "processes" in names and "describe_process" in names, names


@needs_screen
@pytest.mark.parametrize("role", ROLES)
def test_d34_mcp_tools_offers_processes_and_describe_process(shared_stop, role):
    """D34: `flotilla mcp-tools --role <role>`, the stdio server the other drivers use, lists processes and
    describe_process in tools/list."""
    ctl, _, _, _ = shared_stop
    n, _ = new_mcp(ctl, None, "--role", role)
    process = subprocess.Popen([sys.executable, "-m", "flotilla", "mcp-tools", "--role", role],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                               cwd=str(REPO), env=ctl.env(FLOTILLA_ID=stable_id(ctl, n), FLOTILLA_NAME=n))
    ctl.procs.append(process)
    raw = RawStdio(process)
    try:
        init = raw.request(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                             "clientInfo": {"name": "claude-code", "version": "2.1.325"}})
        assert init["result"]["protocolVersion"] == "2025-11-25", init
        raw.notify("notifications/initialized")
        tools = raw.request(2, "tools/list", {})
        names = [t["name"] for t in tools["result"]["tools"]]
    finally:
        process.stdin.close()
        process.wait(10)
    assert "processes" in names and "describe_process" in names, names


# ---- D35: the contract text (prompts/contract-mcp.md)


def contract_bullets(heading: str) -> list[str]:
    """The bullets of one "## " section of the contract, each with its continuation lines joined by one space."""
    lines = CONTRACT.read_text().splitlines()
    start_at = lines.index(heading)
    end = next((k for k in range(start_at + 1, len(lines)) if lines[k].startswith("## ")), len(lines))
    bullets: list[str] = []
    for ln in lines[start_at + 1:end]:
        if ln.startswith("* "):
            bullets.append(ln)
        elif ln.startswith("  ") and bullets and ln.strip():
            bullets[-1] += " " + ln.strip()
    return bullets


def index_of(bullets, prefix):
    found = [i for i, b in enumerate(bullets) if b.startswith(prefix)]
    assert len(found) == 1, (prefix, found, bullets)
    return found[0]


# The processes() bullet is not fixed by the remote spec's text (D46 and D53 only say what it gains and loses), so it is
# pinned to the contract's current wording; the describe_process bullet is D47's exact text.
PROCESSES_BULLET = ("* `processes()`: the host's CPU and memory use, your own jobs (processes and containers, also on hosts "
                    "you reached with ssh) and those hosts' CPU and memory. Use it to see the load before a heavy run.")
DESCRIBE_BULLET = ("* `describe_process(pid, summary, host)`: say in one line what a process of yours is and why it runs; "
                   "it shows on the board next to the process. Give `host` for a process on another machine.")
ALERT_BULLET = ('* `<flotilla-alert kind="process_stopped">`: your user stopped a process or container of yours from the '
                "board, on purpose. Do not start it again unless your user asks. No reply needed.")
DOCKER_BULLET = ("* Start docker containers with `--label flotilla.session=$FLOTILLA_NAME --label flotilla.id=$FLOTILLA_ID` "
                 "(the `docker` on your PATH adds them to `docker run` and `docker create`); in a compose file, put both "
                 "labels on each service.")
SSH_BULLET = ("* On remote hosts matching `FLOTILLA_SSH_HOSTS`, the `ssh` on your PATH tags the remote command, so its "
              "processes show on the board as yours and carry `FLOTILLA_NAME` and `FLOTILLA_ID`. A `docker run` written "
              "in the command, or in a bash script it runs, gets the labels; under `nohup` or `setsid`, give `--name` or "
              "the labels yourself. Run `/usr/bin/ssh` only when the tagging breaks a command (a remote shell that is not "
              "sh or bash, a forced command).")


def test_d35_the_tools_section_lists_processes_and_describe_after_runs():
    """D35: in "The tools", processes() and describe_process(pid, summary) follow the runs() bullet, with the exact text."""
    bullets = contract_bullets("## The tools")
    at = index_of(bullets, "* `runs(all=false, limit=null)`")
    assert bullets[at + 1:at + 3] == [PROCESSES_BULLET, DESCRIBE_BULLET], bullets


def test_d35_what_reaches_you_lists_the_process_stopped_alert_after_usage_reset():
    """D35: in "What reaches you", the process_stopped alert bullet follows the usage_reset bullet, with the exact text."""
    bullets = contract_bullets("## What reaches you")
    at = index_of(bullets, '* `<flotilla-alert kind="usage_reset">`')
    assert bullets[at + 1] == ALERT_BULLET, bullets


def test_d35_detached_runs_end_with_the_docker_line_then_the_ssh_line():
    """D35, D47: in "Detached runs", the ssh tagging bullet comes after the docker label line, exactly, and so is the
    last bullet."""
    bullets = contract_bullets("## Detached runs")
    assert bullets[-2:] == [DOCKER_BULLET, SSH_BULLET], bullets
