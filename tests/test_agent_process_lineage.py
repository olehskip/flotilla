"""Local session process ownership, user scopes and safety boundaries."""

import asyncio
import builtins
import hashlib
import inspect
import io
import json
import os
import re
import shlex
import signal
import sys
import time
from collections import Counter
from pathlib import Path

import pytest
from _telemetry_fixtures import sampled_proc, session_new
from conftest import wait_for
from ctl_fixtures import cli, events_of, post
from hypothesis import assume, given
from hypothesis import strategies as st
from inproc_fixtures import inproc as inproc  # noqa: PLC0414
from processes_fixtures import (
    Jobs,
    ppid_of,
    start_ticks,
)
from processes_fixtures import board as board  # noqa: PLC0414
from processes_fixtures import docker as docker  # noqa: PLC0414
from processes_fixtures import jobs as jobs  # noqa: PLC0414
from test_files_api import sparse, wait_file
from test_oom_alerts import _observe, _session_state
from test_processes_summary import refused

from flotilla import control
from flotilla.drivers.base import Driver
from flotilla.drivers.codex import CodexDriver
from flotilla.infra import host
from flotilla.safety import guardrails
from flotilla.telemetry import processes as ps

AID, BID = "aaaa1111", "bbbb2222"
A, B = (AID, "a"), (BID, "b")
RUNNER = ["python3", "-P", "-m", "flotilla", "runner", "--driver", "claude", "conv1"]
DAEMON = ["/opt/codex", "app-server", "daemon"]
PREFIX = "0::/user.slice/user-1000.slice/user@1000.service/flotilla.slice/"
HASH = "abcd1234abcd"
UNIT = f"flotilla-{HASH}-my_sess-1.x-0102abcd.scope"
FLAGS = ["--user", "--scope", "--quiet", "--collect", "--slice=flotilla.slice"]


def test_scope_unit(tmp_path):
    """D1. Bind each launch to the resolved home, stable id and a fresh nonce."""
    home = tmp_path / "sub" / ".."
    digest = hashlib.sha256(str(tmp_path.resolve()).encode()).hexdigest()[:12]
    assert host.home_scope_hash(home) == digest
    assert (
        host.scope_unit_name(home, AID, nonce="0102abcd")
        == f"flotilla-{digest}-{AID}-0102abcd.scope"
    )
    first, second = [host.scope_unit_name(home, AID) for _ in range(2)]
    assert first != second
    for unit in (first, second):
        assert re.fullmatch(rf"flotilla-{digest}-{AID}-[a-f0-9]{{8}}\.scope", unit)
    limit = 255 - len(f"flotilla-{digest}--0102abcd.scope")
    assert len(host.scope_unit_name(home, "a" * limit)) == 255
    for sid in ("", "a/b", "a b", "a\n", "å", "a" * (limit + 1)):
        assert host.scope_unit_name(home, sid) is None
    for nonce in ("", "1234567", "123456789", "ABCDef01", "1234567z", "01234567\n"):
        with pytest.raises(ValueError):
            host.scope_unit_name(home, AID, nonce=nonce)


def test_scope_components():
    """D2. Match complete scope names on any cgroup line, including subgroups."""
    for text in (
        PREFIX + UNIT + "\n",
        "4:cpu:/other\n" + PREFIX + UNIT + "\n1:memory:/x",
        PREFIX + UNIT + "/worker",
    ):
        assert host.scope_session_id(text, HASH) == "my_sess-1.x"
    for text in (
        "",
        PREFIX + UNIT.replace(HASH, "0123456789ab"),
        PREFIX + UNIT.replace("0102", ""),
        PREFIX + UNIT.replace("abcd.scope", "azcd.scope"),
        "0::/system.slice/docker-" + "a" * 64 + ".scope",
        "0::/user.slice/user-1000.slice/session-92755.scope",
    ):
        assert host.scope_session_id(text, HASH) is None


@given(
    st.lists(st.from_regex(r"[a-zA-Z0-9_. -]{1,30}", fullmatch=True), max_size=5),
    st.from_regex(r"[A-Za-z0-9_.-]{1,180}", fullmatch=True),
    st.from_regex("[0-9a-f]{8}", fullmatch=True),
    st.from_regex("[0-9a-f]{12}", fullmatch=True),
)
def test_scope_round_trip(parts, sid, nonce, other):
    """D3. Round-trip a valid stable id exclusively within its home."""
    home = Path("/tmp", *parts)
    digest = host.home_scope_hash(home)
    assume(other != digest)
    unit = host.scope_unit_name(home, sid, nonce=nonce)
    assert unit == f"flotilla-{digest}-{sid}-{nonce}.scope"
    assert len(unit) <= 255
    assert host.scope_session_id(PREFIX + unit + "\n", digest) == sid
    assert host.scope_session_id(PREFIX + unit + "\n", other) is None


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    """Record both command boundaries and exec the wrapped command in place."""
    scripts = {}
    for name in ("loginctl", "systemd-run"):
        path = tmp_path / name
        path.write_text(f"""#!{sys.executable}
import json,sys,os,time
from pathlib import Path
path = Path(__file__)
with path.with_suffix('.log').open('a') as log:
    print(json.dumps([sys.argv[1:],os.getenv('XDG_RUNTIME_DIR'),os.getpid(),Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]]), file=log)
if path.name == 'loginctl':
    task = Path('/proc') / str(os.getppid()) / 'task'
    for children in task.glob('*/children'):
        try:
            if str(os.getpid()) in children.read_text().split():
                path.with_suffix('.tid').write_text(children.parent.name)
                break
        except FileNotFoundError:
            continue
    print('Linger=yes')
else:
    cmd=sys.argv[sys.argv.index('--')+1:]
    os.execvp(cmd[0],cmd)
""")
        path.chmod(0o755)
        key = "FLOTILLA_" + name.upper().replace("-", "_")
        scripts[key] = str(path)
        monkeypatch.setenv(key, str(path))
    return scripts


def calls(tmp_path, name="systemd-run"):
    """Read calls made by the host or scratch serve."""
    log = tmp_path / (name + ".log")
    return (
        [json.loads(line) for line in log.read_text().splitlines()]
        if log.exists()
        else []
    )


@pytest.mark.parametrize(
    "tool,mode",
    [
        (tool, mode)
        for tool in ("loginctl", "systemd-run")
        for mode in ("disabled", "missing", "error", "timeout")
    ]
    + [("loginctl", "no"), ("loginctl", "empty")],
)
def test_probe_fails_closed(systemd, tmp_path, monkeypatch, tool, mode):
    """D4. Never invoke systemd-run without successful explicit linger consent."""
    path = tmp_path / tool
    if mode == "disabled":
        monkeypatch.setenv("FLOTILLA_" + tool.upper().replace("-", "_"), "")
    elif mode == "missing":
        path.unlink()
    else:
        body = {
            "error": "echo Linger=yes; exit 1",
            "timeout": "exec sleep 5",
            "empty": "exit 0",
            "no": "echo Linger=no",
        }[mode]
        path.write_text("#!/bin/sh\n" + body + "\n")
    start = time.monotonic()
    assert host.systemd_scope_available(dict(os.environ)) is False
    if tool == "loginctl":
        assert calls(tmp_path) == []
    if mode == "timeout":
        assert 1.8 < time.monotonic() - start < 4.5


@pytest.mark.parametrize("scoped", [True, False])
def test_probe_and_spawn(systemd, tmp_path, monkeypatch, scoped):
    """D5 D6. Probe the user bus and preserve process identity and launch settings."""
    runtime = f"/run/user/{os.getuid()}"
    original = Path.exists
    monkeypatch.setattr(
        Path, "exists", lambda path: str(path) == runtime + "/bus" or original(path)
    )
    env = {**systemd, "PATH": os.environ["PATH"], "SENTINEL": "passed"}
    assert host.systemd_scope_available(env) is True
    [(args, _, _, _)] = calls(tmp_path, "loginctl")
    assert args == ["show-user", str(os.getuid()), "-p", "Linger"]
    [(probe, xdg, _, _)] = calls(tmp_path)
    assert probe[:-1] == [*FLAGS, "--"] and Path(probe[-1]).name == "true"
    assert xdg == runtime
    log, pidfile = tmp_path / "output", tmp_path / "job.pid"
    cmd = ["/bin/sh", "-c", 'echo "$SENTINEL $PWD $$"; exec sleep 30']
    proc = host.spawn_detached(
        cmd,
        cwd=tmp_path,
        env=env,
        log_path=log,
        pid_path=pidfile,
        scope_unit=UNIT if scoped else None,
    )
    try:
        assert wait_for(lambda: log.exists() and log.read_text().strip())
        assert log.read_text().strip() == f"passed {tmp_path} {proc.pid}"
        assert os.getsid(proc.pid) == proc.pid
        assert host.read_pid_file(pidfile) == (proc.pid, start_ticks(proc.pid))
        launches = calls(tmp_path)[1:]
        assert (
            launches
            == [
                [
                    [*FLAGS, f"--unit={UNIT}", "--", *cmd],
                    runtime,
                    proc.pid,
                    str(start_ticks(proc.pid)),
                ]
            ]
            if scoped
            else launches == []
        )
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_reload_rotates_runner_scope(board, systemd, tmp_path):
    """D7. Reload the same session through distinct scopes without wrapping serve."""
    board.start(**systemd)
    sid = board.session("a")
    probe_thread = tmp_path / "loginctl.tid"
    assert (
        probe_thread.exists() and int(probe_thread.read_text()) != board.mc.server.pid
    )
    units = []
    shell, first, second = spawn_job(board, tmp_path)
    os.kill(shell, signal.SIGKILL)
    assert wait_for(lambda: ppid_of(first) != shell)
    starts = {pid: start_ticks(pid) for pid in (first, second)}
    for launch in range(2):
        if launch:
            result = cli(board.mc, "reload", "a", "--yes", timeout=60)
            assert result.returncode == 0, result.stderr
        wrapped = [
            row
            for row in calls(tmp_path)
            if any(arg.startswith("--unit=") for arg in row[0])
        ]
        assert len(wrapped) == launch + 1
        args, _, pid, ticks = wrapped[-1]
        assert "runner" in args and "serve" not in args
        assert pid == board.mc.runner_pid("a")
        assert int(ticks) == start_ticks(pid)
        unit = args[len(FLAGS)]
        assert re.fullmatch(
            rf"--unit=flotilla-{host.home_scope_hash(board.mc.home)}-{sid}-[0-9a-f]{{8}}\.scope",
            unit,
        )
        units.append(unit)
    assert units[0] != units[1]
    assert {pid: start_ticks(pid) for pid in (first, second)} == starts


def row(pid, ppid, argv=None, owner=(None, None), **fields):
    """Make a stable /proc sample with optional overrides."""
    return sampled_proc(pid, ppid, argv or ["worker"], *owner)._replace(**fields)


def processes():
    """Model the current board with its own runner and a test board beneath pytest."""
    return {
        p.pid: p
        for p in [
            row(499, 1),
            row(500, 499, ["flotilla", "serve"], A),
            row(501, 500, ["git", "status"], A),
            row(510, 500, RUNNER),
            row(511, 510, ["claude"]),
            row(512, 511, ["bash", "-c", "pytest"], A),
            row(513, 512, ["pytest"], start=100),
            row(514, 513, ["flotilla", "serve"], start=101),
            row(515, 514, RUNNER),
            row(516, 515),
            row(600, 499),
        ]
    }


@pytest.mark.parametrize("by_argv", [False, True])
def test_runner_boundary(by_argv):
    """D8 D11. Preserve the runner subtree while clearing stale serve and helper owners."""
    rows = processes()
    if not by_argv:
        rows[510] = row(510, 500)
    assert ps.serve_tree_pids(rows, 500, () if by_argv else {510}) == {499, 500, 501}
    resolved, excluded = ps.resolve_attribution(
        rows,
        serve_pid=500,
        runner_owners={510: A},
        remembered={(510, 51000): B, (512, 51200): B},
    )
    assert excluded == {499, 500, 501}
    for pid, p in resolved.items():
        assert (p.flotilla_id, p.flotilla_name) == (
            A if 510 <= pid <= 516 else (None, None)
        )
    [job] = ps.job_trees(resolved, ps.machinery_pids(resolved, 510))
    assert (job["session_id"], job["pids"]) == (AID, list(range(512, 517)))


@pytest.mark.parametrize(
    "argv,expected",
    [
        (DAEMON, True),
        ([*DAEMON, "--debug"], True),
        (["codex", "app-server"], False),
        (["bash", "-c", "codex app-server daemon"], False),
        ([], False),
        (["other", "app-server", "daemon"], False),
        (["codex", "daemon", "app-server"], False),
    ],
)
def test_daemon_dispatch(argv, expected):
    """D9. Recognize only the detached Codex daemon through the driver registry."""
    assert Driver.is_detached_machinery_argv(argv) is False
    assert CodexDriver.is_detached_machinery_argv(argv) is expected
    assert ps.is_detached_machinery_argv(argv) is expected
    assert (
        ps.is_detached_machinery_argv(["codebase-memory-mcp", "--cbm-daemon-internal"])
        is True
    )


@pytest.fixture
def server(inproc, monkeypatch):
    """Create an isolated board with two sessions and no background samplers."""
    monkeypatch.setenv("FLOTILLA_DOCKER", "/nonexistent/docker")
    inproc.start_server()
    inproc.add_session("a", AID)
    inproc.add_session("b", BID)
    return inproc._server


def fake_proc_files(monkeypatch, files):
    """Supply synthetic kernel files to both pathlib and built-in open."""
    original = builtins.open

    def read(path, mode="r", *args, **kwargs):
        """Pass unrelated reads through unchanged."""
        if str(path) in files:
            raw = files[str(path)]
            return io.BytesIO(raw) if "b" in mode else io.StringIO(raw.decode())
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", read)
    monkeypatch.setattr(io, "open", read)


def test_scope_and_environment(server, monkeypatch):
    """D10. Prefer the local scope, preserve matching names and respect UID and Docker."""
    sampler = server.processes
    home = str(server.config.home)
    digest = hashlib.sha256(home.encode()).hexdigest()[:12]
    scope = f"{PREFIX}flotilla-{digest}-{AID}-0102abcd.scope\n"
    container = "a" * 64
    files = {}
    fake_proc_files(monkeypatch, files)

    def read(cgroup, env, uid=None):
        """Read a synthetic procfs environment and cgroup."""
        files["/proc/9001/cgroup"] = cgroup.encode()
        files["/proc/9001/environ"] = env.encode()
        return sampler.read_attribution(9001, os.getuid() if uid is None else uid)

    env = f"FLOTILLA_HOME={home}/.\0FLOTILLA_ID={AID}\0FLOTILLA_NAME=a\0"
    assert read(scope, env) == (*A, None)
    for conflict in ("", env.replace(home, "/tmp/other-home"), env.replace(AID, BID)):
        assert read(scope, conflict) == (AID, None, None)
    assert read("", env) == (*A, None)
    assert read("", env.replace(AID, "")) == (None, None, None)
    assert read("", env.replace(home, "/tmp/other-home")) == (None, None, None)
    assert read(scope, env, os.getuid() + 1) == (None, None, None)
    docker_path = f"{scope.rstrip()}/docker-{container}.scope"
    assert read(docker_path, "") == (None, None, container)
    assert read(docker_path, env, os.getuid() + 1) == (None, None, container)


def test_ownership_barriers():
    """D11. Stop at UID, container, daemon, init and cycle boundaries."""
    rows = {
        p.pid: p
        for p in [
            row(1, 0, owner=B),
            row(2, 1),
            row(3, 1, owner=A),
            row(4, 3, uid=0),
            row(5, 4),
            row(6, 3, container="a" * 64),
            row(7, 6),
            row(8, 3, DAEMON, A),
            row(9, 8),
            row(10, 11),
            row(11, 10),
            row(12, 3),
            row(13, 12),
            row(500, 1),
        ]
    }
    result, _ = ps.resolve_attribution(
        rows,
        serve_pid=500,
        runner_owners={},
        remembered={(8, 800): A, (12, 1200): B},
        detached_machinery={8},
    )
    assert [
        (result[i].flotilla_id, result[i].flotilla_name)
        for i in [2, 4, 5, 7, 8, 9, 10, 11, 12, 13]
    ] == [(None, None)] * 8 + [B, B]


def build(server, rows):
    """Build one sample with the scratch session's runner."""
    conv = next(
        e["session_id"]
        for e in server.log.events
        if e["type"] == "session_new" and e["id"] == AID
    )
    return server.processes.build(
        {conv: 510},
        rows,
        {pid: Path(p.argv[0]).name for pid, p in rows.items()},
        1000.0,
        "MemTotal: 1000000 kB\nMemAvailable: 600000 kB\n",
        "cpu 100 0 100 800 0 0 0 0",
        [],
        {},
        None,
    )


def test_reparent_then_pid_reuse(inproc):
    """D8 D9 D12. Remember jobs only while the same process incarnation is alive."""
    inproc.start_server()
    server = inproc._server
    server.log.append(session_new("a", AID, "2026-12-25T10:00:00.000Z"))
    server.log.append(_session_state("a", AID))
    sampler = server.processes
    rows = {pid: p for pid, p in processes().items() if 510 <= pid <= 514}
    rows[510] = row(510, os.getpid(), [*RUNNER[:-1], f"{AID}-conv"], A)
    rows[511] = row(511, 510, ["claude"], A)
    rows.update(
        {
            os.getpid(): row(os.getpid(), 1, ["flotilla", "serve"], A),
            700: row(700, 1, DAEMON, A),
            701: row(701, 700, ["node"], A),
        }
    )
    sample = build(server, rows)
    assert [(i["pid"], i["pids"]) for i in sample["items"]] == [(512, [512, 513, 514])]
    assert sampler.lineage == {(512, 51200): A, (513, 100): A, (514, 101): A}
    assert [sampler._attributed_procs[pid].flotilla_id for pid in (700, 701)] == [
        None,
        None,
    ]
    del rows[512], rows[513]
    rows[514] = rows[514]._replace(ppid=1)
    rows[515] = row(515, 514, start=102)
    sample = build(server, rows)
    assert [(i["pid"], i["pids"], i["session_id"]) for i in sample["items"]] == [
        (514, [514, 515], AID)
    ]
    assert sampler.lineage == {(514, 101): A, (515, 102): A}
    del rows[515]
    rows[514] = row(514, 1, start=999)
    assert build(server, rows)["items"] == []
    assert sampler.lineage == {}


@st.composite
def forests(draw):
    """Generate changing credentials, cycles, direct owners and detached processes."""
    pids = list(range(500, 500 + draw(st.integers(1, 30))))
    serve = draw(st.sampled_from(pids))
    other = [pid for pid in pids if pid != serve]
    runners = draw(st.sets(st.sampled_from(other), max_size=2)) if other else set()
    detached = draw(st.sets(st.sampled_from(pids), max_size=2))
    rows = {}
    remembered = {}
    for pid in pids:
        parent = serve if pid in runners else draw(st.sampled_from([1, *pids]))
        owner = draw(st.sampled_from([(None, None), A, B]))
        rows[pid] = row(
            pid,
            parent,
            owner=owner,
            uid=draw(st.sampled_from([1000, 0])),
            container=draw(st.sampled_from([None, None, "d" * 64])),
        )
        if draw(st.booleans()):
            remembered[pid, rows[pid].start] = draw(st.sampled_from([A, B]))
    return rows, serve, {pid: A for pid in runners}, detached, remembered


@given(forests())
def test_nearest_owner_and_job_partition(forest):
    """D13. Inherit the nearest eligible owner and count each non-container job PID once."""
    rows, serve, runners, detached, remembered = forest
    actual, excluded = ps.resolve_attribution(
        rows,
        serve_pid=serve,
        runner_owners=runners,
        remembered=remembered,
        detached_machinery=detached,
    )
    blocked = excluded | detached
    for pid, p in rows.items():
        expected = (None, None)
        seen = set()
        parent = pid
        if p.container and pid not in blocked:
            continue
        while parent in rows and parent not in blocked and parent not in seen:
            seen.add(parent)
            ancestor = rows[parent]
            if ancestor.uid != p.uid or ancestor.container:
                break
            if ancestor.flotilla_id:
                expected = (ancestor.flotilla_id, ancestor.flotilla_name)
                break
            owner = runners.get(parent) or remembered.get((parent, ancestor.start))
            if owner:
                expected = owner
                break
            parent = ancestor.ppid
        assert (actual[pid].flotilla_id, actual[pid].flotilla_name) == expected
    outside = {pid: p for pid, p in actual.items() if not p.container}
    machinery = blocked | set(runners)
    counts = Counter(
        pid for job in ps.job_trees(outside, machinery) for pid in job["pids"]
    )
    assert counts == Counter(
        pid for pid, p in outside.items() if p.flotilla_id and pid not in machinery
    )


def spawn_job(board, tmp_path, *, nested=False):
    """Run a detached shell and two differently untagged children of the SDK fake."""
    pidfile = tmp_path / "pids"
    path = sparse(tmp_path / "data.bin")
    first, second = "/bin/sleep 120", "/bin/sleep 121"
    if nested:
        (tmp_path / "flotilla.py").write_text("import time; time.sleep(120)")
        command = shlex.join(
            [f"PYTHONPATH={tmp_path}", sys.executable, "-S", "-P", "-m", "flotilla"]
        )
        first, second = f"{command} serve", f"{command} runner conv2"
    script = f"""
env -i {first} 3>>{shlex.quote(str(path))} &
first=$!
env -i FLOTILLA_HOME=/tmp/other-home FLOTILLA_ID=other {second} &
echo "$first $!" > {shlex.quote(str(pidfile))}
wait
"""
    shell = board.mc.sdk_op(
        board.mc.sdk_sid("flotilla_a"), {"op": "spawn_shell", "script": script}
    )["pid"]
    board.jobs.pids.add(shell)
    assert wait_for(lambda: pidfile.exists() and pidfile.read_text().strip())
    children = list(map(int, pidfile.read_text().split()))
    board.jobs.pids.update(children)
    return shell, *children


def test_runner_jobs_survive_detachment(board, tmp_path, systemd):
    """D7 D14 D15 D17. Keep shell children visible to HTTP, MCP and Files across detachment."""
    Path(systemd["FLOTILLA_LOGINCTL"]).write_text("#!/bin/sh\necho Linger=no\n")
    board.start(**systemd)
    sid = board.session("a")
    assert calls(tmp_path) == []
    runner = board.mc.runner_pid("a")
    assert ppid_of(runner) == board.mc.server.pid
    client = board.client("a")
    shell, first, second = spawn_job(board, tmp_path)
    previous = board.get()["sampled_ts"]

    def next_sample():
        """Return the next distinct public snapshot."""
        current = board.get()
        return current if current["sampled_ts"] != previous else None

    for _ in range(2):
        body = wait_for(next_sample, timeout=5, interval=0.02)
        assert body
        previous = body["sampled_ts"]
        item = next(
            (
                i
                for i in body["items"]
                if i["pid"] == shell and {first, second} <= set(i["pids"])
            ),
            None,
        )
        if item:
            break
    assert item and item["session_id"] == sid, body["items"]
    assert set(body) == {
        "sampled_ts",
        "interval_seconds",
        "host",
        "items",
        "forgotten",
        "docker_error",
        "remote",
    }
    assert shell in {j["pid"] for j in client.call("processes")["jobs"]}
    assert client.call("describe_process", pid=first, summary="writer") == {
        "pid": first,
        "summary": "writer",
    }
    assert wait_file(board.mc, tmp_path / "data.bin", session_id=sid)["source"] == "fd"
    os.kill(shell, signal.SIGKILL)
    assert wait_for(lambda: ppid_of(first) != shell)
    for pid in (first, second):
        item, _ = board.wait_item(pid)
        assert item and item["session_id"] == sid
    assert {first, second} <= {j["pid"] for j in client.call("processes")["jobs"]}
    assert client.call("describe_process", pid=second, summary="other") == {
        "pid": second,
        "summary": "other",
    }
    assert [
        (e["session"], e["pid"]) for e in events_of(board.mc, "process_summary")
    ] == [(sid, first), (sid, second)]
    for pid in [
        board.mc.server.pid,
        ppid_of(board.mc.server.pid),
        runner,
        board.fakes["a"]["pid"],
    ]:
        assert (
            refused(client, "describe_process", {"pid": pid, "summary": "no"})
            == f"pid {pid} is not one of your jobs"
        )
    assert post(board.mc, "/api/sessions/a/stop", timeout=60)[0] == 200
    item, _ = board.wait_item(first, pred=lambda i: i["forgotten"] == "stopped")
    assert item and (item["session_id"], item["forgotten"]) == (sid, "stopped")


def test_stop_reparented_jobs(board, tmp_path):
    """D16. Log and deliver both single and batched stops for remembered children."""
    board.start()
    sid = board.session("a")
    shell, first, second = spawn_job(board, tmp_path, nested=True)
    assert wait_for(
        lambda: (
            host.proc_cmdline(first)[-2:] == ["flotilla", "serve"]
            and host.proc_cmdline(second)[-3:] == ["flotilla", "runner", "conv2"]
        )
    )
    item, _ = board.wait_item(shell, pred=lambda i: {first, second} <= set(i["pids"]))
    assert item and item["session_id"] == sid
    os.kill(shell, signal.SIGKILL)
    assert wait_for(lambda: all(ppid_of(pid) != shell for pid in (first, second)))
    for pid in (first, second):
        target = {"pid": pid, "start": start_ticks(pid)}
        if pid == first:
            status, reply = post(board.mc, "/api/processes/stop", target, timeout=20)
        else:
            status, body = post(
                board.mc, "/api/processes/stop-many", {"targets": [target]}, timeout=20
            )
            assert status == 200 and body["results"][0]["status"] == 200, body
            reply = body["results"][0]["reply"]
        assert status == 200 and reply["outcome"] in {"terminated", "killed"}
        assert reply["pids"] == [pid]
        assert wait_for(lambda pid=pid, target=target: ps.is_gone(pid, target["start"]))
    assert [(e["session"], e["pid"]) for e in events_of(board.mc, "process_stop")] == [
        (sid, first),
        (sid, second),
    ]
    assert wait_for(
        lambda: any(
            e.get("kind") == "process_stopped" and e["to"] == "a"
            for e in events_of(board.mc, "alert")
        )
    )


@pytest.fixture
def runner_job(server, tmp_path):
    """Start a runner-shaped child with a stripped grandchild under the in-process board."""
    root = tmp_path / "runner"
    root.mkdir()
    pidfile = root / "child.pid"
    (root / "flotilla.py").write_text("""
import subprocess, pathlib, time
child=subprocess.Popen(['/bin/sleep','120'],env={})
pathlib.Path('child.pid').write_text(str(child.pid))
time.sleep(120)
""")
    owned = Jobs(server.config.home)
    try:
        import subprocess

        runner = subprocess.Popen(
            [sys.executable, *RUNNER[1:]],
            cwd=root,
            env={
                "PYTHONPATH": str(root),
                "FLOTILLA_HOME": str(server.config.home),
                "FLOTILLA_ID": AID,
                "FLOTILLA_NAME": "a",
            },
        )
        owned.popens.append(runner)
        assert wait_for(lambda: pidfile.exists() and pidfile.read_text().strip())
        pid = int(pidfile.read_text())
        owned.pids.add(pid)
        yield runner, pid
    finally:
        owned.kill_all()


def test_oom_cache_uses_resolved_jobs(server, runner_job):
    """D15. Attribute a kernel OOM kill after the stripped child has disappeared."""
    _, pid = runner_job
    asyncio.run(server.processes.sample())
    cached = server.oom.lookup(None, pid, now=time.time())
    assert cached and cached.session_id == AID
    now = time.time()
    _observe(server.oom, 5000, vm=1, cg=0, now=now, live={pid})
    os.kill(pid, signal.SIGKILL)
    line = f"[5002.0] Out of memory: Killed process {pid} (sleep) total-vm:8192kB, anon-rss:2048kB, file-rss:0kB, shmem-rss:0kB"
    [event] = _observe(server.oom, 5003, vm=2, cg=0, now=now + 3, lines=[line])
    assert (event["pid"], event["session"]) == (pid, AID)
    assert [
        e["data"]["pid"]
        for e in server.log.events
        if e.get("kind") == "oom_kill" and e["type"] == "user_alert"
    ] == [pid]


def test_resource_stop_live_and_remembered(server, runner_job):
    """D16. Require the exact owner and a safe live job for automatic stops."""
    runner, pid = runner_job
    sampler = server.processes
    proc = ps.read_one(pid)
    assert sampler.resolve_pid(pid, proc) == (*A, None)
    assert ps.resource_stop_processes(sampler, {pid: proc}, AID) is True
    assert ps.resource_stop_processes(sampler, {pid: proc}, BID) is False
    assert (
        ps.resource_stop_processes(
            sampler, {pid: proc._replace(uid=os.getuid() + 1)}, AID
        )
        is False
    )
    assert (
        ps.resource_stop_processes(
            sampler, {pid: proc._replace(argv=["/bin/claude"])}, AID
        )
        is False
    )
    runner.kill()
    runner.wait(timeout=5)
    assert sampler.resolve_pid(pid) == (None, None, None)
    assert ps.resource_stop_processes(sampler, {pid: ps.read_one(pid)}, AID) is False
    sampler.lineage = {(pid, proc.start): A}
    assert sampler.resolve_pid(pid) == (*A, None)
    assert ps.resource_stop_processes(sampler, {pid: ps.read_one(pid)}, AID) is True
    result = asyncio.run(ps.stop_process(server, pid, proc.start, expected_session=AID))
    assert result["pids"] == [pid] and result["outcome"] in {"terminated", "killed"}


def test_sibling_snapshot_and_remembered_guardrail(server, runner_job):
    """D18. Guard stripped jobs below a runner and recheck remembered start ticks."""
    runner, pid = runner_job
    assert tuple(inspect.signature(guardrails.snapshot_sibling_procs).parameters) == (
        "flotilla_home",
        "uid",
    )
    home = server.config.home
    rows = guardrails.snapshot_sibling_procs(home, os.getuid())
    assert [(r["pid"], r["flotilla_id"]) for r in rows if r["pid"] == pid] == [
        (pid, AID)
    ]
    runner.kill()
    runner.wait(timeout=5)
    server.log.append(
        {
            "type": "setting",
            "key": "guardrails",
            "value": "ask",
            "ts": "2026-12-20T00:00:00.000Z",
        }
    )
    request = {
        "op": "guardrail_check",
        "id": BID,
        "tool": "Bash",
        "cwd": str(home),
        "input": {"command": f"kill {pid}"},
    }
    start = start_ticks(pid)
    for ticks, expected in [(start + 1, "allow"), (start, "ask")]:
        server.processes.lineage = {(pid, ticks): A}
        code, text = asyncio.run(guardrails.handle_check(server, request))
        assert code == 0
        reply = json.loads(text)
        assert reply["action"] == expected
        if expected == "ask":
            assert reply["rule"] == "sibling_process_kill"


def test_scoped_orphan_after_restart(server, runner_job, inproc, monkeypatch):
    """D14 D16 D17 D18. Recover a detached job from its kernel scope after a cold restart."""
    runner, pid = runner_job
    runner.kill()
    runner.wait(timeout=5)
    digest = hashlib.sha256(str(server.config.home.resolve()).encode()).hexdigest()[:12]
    inproc.stop_server()
    inproc.start_server()
    sampler = inproc._server.processes
    fake_proc_files(
        monkeypatch,
        {
            f"/proc/{pid}/cgroup": f"{PREFIX}flotilla-{digest}-{AID}-0102abcd.scope\n".encode()
        },
    )
    asyncio.run(sampler.sample())
    items = inproc.get_json("/api/processes")["items"]
    assert [(i["pid"], i["session_id"]) for i in items if i["pid"] == pid] == [
        (pid, AID)
    ]
    assert ps.resource_stop_processes(sampler, {pid: ps.read_one(pid)}, AID) is True
    assert ps.describe_process(inproc._server, "a", pid, "scoped") == {
        "pid": pid,
        "summary": "scoped",
    }
    assert [
        (e["session"], e["pid"])
        for e in inproc._server.log.events
        if e["type"] == "process_summary"
    ] == [(AID, pid)]
    siblings = guardrails.snapshot_sibling_procs(inproc.home, os.getuid())
    assert [(p["pid"], p["flotilla_id"]) for p in siblings if p["pid"] == pid] == [
        (pid, AID)
    ]


def test_detached_daemon_refused(board, tmp_path):
    """D9 D17. Protect a tagged detached Codex daemon against description and stop."""
    board.start()
    sid = board.session("a")
    (tmp_path / "codex").symlink_to(sys.executable)
    (tmp_path / "app-server").write_text("import time; time.sleep(120)")
    daemon = board.jobs.start(
        [
            "/bin/sh",
            "-c",
            f"cd {shlex.quote(str(tmp_path))} && exec ./codex app-server daemon",
        ],
        sid=sid,
        name="a",
    )
    pid = daemon.pid
    assert wait_for(
        lambda: host.proc_cmdline(pid) == ["./codex", "app-server", "daemon"]
    )
    assert (
        refused(
            board.client("a"), "describe_process", {"pid": pid, "summary": "daemon"}
        )
        == f"pid {pid} is not one of your jobs"
    )
    status, _ = post(
        board.mc, "/api/processes/stop", {"pid": pid, "start": start_ticks(pid)}
    )
    assert status == 409 and daemon.poll() is None


def test_cli_up_never_wraps_serve(flotilla, systemd, tmp_path):
    """D7. Start the board outside session scopes even on a linger-enabled host."""
    env = flotilla.env(**systemd)
    try:
        result = flotilla.cli("up", env=env, timeout=60)
        assert result.returncode == 0, result.stderr
        assert host.live_pid(flotilla.state / "serve.pid", tokens=("flotilla", "serve"))
        assert not any("serve" in args for args, *_ in calls(tmp_path))
    finally:
        flotilla.cli("down", env=env, timeout=30)


def orphan(owned, tmp_path, script):
    """Detach a tagged or untagged test job and register its PID for cleanup."""
    record = tmp_path / "orphan.pid"
    launcher = owned.start(
        ["/bin/sh", "-c", f"{script} & echo $! > {shlex.quote(str(record))}"],
        sid=AID,
        name="a",
    )
    assert launcher.wait(timeout=5) == 0
    pid = int(record.read_text())
    owned.pids.add(pid)
    assert ppid_of(pid) != launcher.pid
    return pid


def test_new_child_of_remembered_orphan(server, tmp_path):
    """D18. Guard a stripped child born between the last sample and a sibling kill."""
    home = server.config.home
    owned = Jobs(home)
    ready = tmp_path / "spawn"
    child_file = tmp_path / "child"
    script = f'while [ ! -e "{ready}" ]; do /bin/sleep 0.02; done; /bin/sleep 120 & echo $! > "{child_file}"; wait'
    try:
        parent = orphan(
            owned, tmp_path, shlex.join(["env", "-i", "/bin/sh", "-c", script])
        )
        server.processes.lineage = {(parent, start_ticks(parent)): A}
        ready.touch()
        assert wait_for(lambda: child_file.exists() and child_file.read_text().strip())
        child = int(child_file.read_text())
        owned.pids.add(child)
        assert ppid_of(child) == parent
        server.log.append(
            {
                "type": "setting",
                "key": "guardrails",
                "value": "ask",
                "ts": "2026-12-20T00:00:00.000Z",
            }
        )
        request = {
            "op": "guardrail_check",
            "id": BID,
            "tool": "Bash",
            "cwd": str(home),
            "input": {"command": f"kill {child}"},
        }
        code, text = asyncio.run(guardrails.handle_check(server, request))
        assert code == 0
        reply = json.loads(text)
        assert reply["action"] == "ask" and reply["rule"] == "sibling_process_kill", (
            reply
        )
        assert reply["detail"]["pids"] == [child]
    finally:
        owned.kill_all()


@pytest.mark.parametrize("container", [False, True])
def test_tagged_helper_and_container_are_not_jobs(
    server, tmp_path, monkeypatch, container
):
    """D17. Refuse tagged serve helpers and detached Docker processes."""
    owned = Jobs(server.config.home)
    try:
        if container:
            pid = orphan(owned, tmp_path, "/bin/sleep 120")
            fake_proc_files(
                monkeypatch,
                {
                    f"/proc/{pid}/cgroup": b"0::/system.slice/docker-"
                    + b"a" * 64
                    + b".scope\n"
                },
            )
        else:
            pid = owned.start(["/bin/sleep", "120"], sid=AID, name="a").pid
        with pytest.raises(
            control.Refused, match=f"^pid {pid} is not one of your jobs$"
        ):
            ps.describe_process(server, "a", pid, "not a job")
    finally:
        owned.kill_all()
