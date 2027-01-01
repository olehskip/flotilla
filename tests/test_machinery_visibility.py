"""Check POSIX session boundaries in local process sampling and stop requests."""

import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from _telemetry_fixtures import session_new
from conftest import wait_for
from inproc_fixtures import inproc as inproc  # noqa: PLC0414
from processes_fixtures import Jobs, start_ticks
from test_agent_process_lineage import AID, DAEMON, RUNNER, A, row
from test_oom_alerts import _session_state

from flotilla import control
from flotilla.infra.host import runner_pid_path, write_pid_file
from flotilla.safety import guardrails
from flotilla.telemetry import host_telemetry as host
from flotilla.telemetry import processes as ps


def sample(pid, parent, sid, argv):
    """Build a process through the kernel stat interface."""
    line = f"{pid} (a ) b) S {parent} 8 {sid} " + "0 " * 15 + f"{pid * 100} 0 {pid}"
    return host.proc_stat(line).process(pid, os.getuid(), argv, 500, 100, 4096)


def test_stat_session():
    """D1. Parse the SID after a comm containing spaces and a closing parenthesis."""
    stat = host.proc_stat("16 (a ) b) S 7 8 9 " + "0 " * 18)
    assert (stat.ppid, getattr(stat, "session", None)) == (7, 9)
    assert stat.process(16, 1000, ["python"], 500, 100, 4096).session == 9
    assert host.ProcStat("worker", 7, 10, 0, 1, False).session is None
    assert (
        ps.Proc(16, 7, 10, 1000, ["python"], None, None, None, 0, 1, 0).session is None
    )


def tree(agent):
    """Include a shell job and a second job with no intervening shell."""
    return {
        p.pid: p
        for p in [
            sample(10, 1, 10, RUNNER),
            sample(11, 10, 11, [agent]),
            sample(12, 11, 11, ["npx", "some-mcp"]),
            sample(13, 12, 11, ["node", "server.js"]),
            sample(14, 11, 11, ["bash", "-c", "python train.py"]),
            sample(15, 14, 11, ["python", "train.py"]),
            sample(16, 11, 16, ["python", "job.py"]),
            sample(17, 16, 16, ["worker"]),
        ]
    }


@pytest.mark.parametrize("agent", ["claude", "codex", "agy", "opencode"])
def test_cut_at_new_session(agent):
    """D2. Keep the agent and its helpers while excluding both job trees."""
    procs = tree(agent)
    assert ps.machinery_pids(procs, 10) == {10, 11, 12, 13}
    procs[18] = row(18, 13, ["bwrap"])
    procs[19] = sample(19, 18, 19, ["node"])
    procs[20] = sample(20, 19, 20, ["python"])
    assert ps.machinery_pids(procs, 10) == {10, 11, 12, 13, 18, 19}


@pytest.mark.parametrize(
    "argv", [DAEMON, ["codebase-memory-mcp", "--cbm-daemon-internal"]]
)
def test_detached_root_respects_nested_session(argv):
    """D3. Stop traversing a recognized daemon subtree at a fresh tool SID."""
    procs = {
        20: sample(20, 1, 20, argv),
        21: sample(21, 20, 20, ["bwrap"]),
        22: sample(22, 21, 22, ["python"]),
    }
    assert ps.detached_machinery_pids(procs, {1: [20], 20: [21], 21: [22], 22: []}) == {
        20,
        21,
    }


def test_inherited_job_trees():
    """D4. Preserve board ownership and count worker memory exactly once."""
    procs, _ = ps.resolve_attribution(
        tree("agy"), serve_pid=99, runner_owners={10: A}, remembered={}
    )
    assert [(procs[p].flotilla_id, procs[p].flotilla_name) for p in (16, 17)] == [A, A]
    jobs = ps.job_trees(procs, ps.machinery_pids(procs, 10))
    assert {j["pid"]: (j["session_id"], j["pids"], j["mem_bytes"]) for j in jobs} == {
        14: (AID, [14, 15], 29 * 4096),
        16: (AID, [16, 17], 33 * 4096),
    }


@pytest.fixture
def server(inproc, monkeypatch):
    """Register a running SDK session on the isolated board."""
    monkeypatch.setenv("FLOTILLA_DOCKER", "/nonexistent/docker")
    inproc.start_server()
    board = inproc._server
    board.log.append(session_new("a", AID, "2026-12-25T10:00:00.000Z"))
    board.log.append(_session_state("a", AID))
    return board


@contextmanager
def registered_runner(server, tmp_path):
    """Keep the test process tree under a registered runner outside serve machinery."""
    sid = server.log.board["sessions"]["a"]["session_id"]
    (tmp_path / "flotilla.py").write_text("""
import subprocess, sys
subprocess.run([sys.executable, "agent.py"])
""")
    owned = Jobs(server.config.home)
    try:
        runner = subprocess.Popen(
            [sys.executable, *RUNNER[1:-1], sid],
            cwd=tmp_path,
            start_new_session=True,
            env={
                "PYTHONPATH": str(tmp_path),
                "FLOTILLA_HOME": str(server.config.home),
                "FLOTILLA_ID": AID,
                "FLOTILLA_NAME": "a",
            },
        )
        owned.popens.append(runner)
        write_pid_file(
            runner_pid_path(server.config, sid),
            runner.pid,
            cmd="runner",
            session_id=sid,
        )
        server.remember_runner_pid(sid, runner.pid)
        yield {sid: runner.pid}
    finally:
        owned.kill_all()


@pytest.fixture
def runner_tree(server, tmp_path):
    """Run a fake agent which owns and reaps two direct children."""
    (tmp_path / "agent.py").write_text("""
import pathlib, subprocess, sys
cmd = [sys.executable, "-c", "import time; time.sleep(120)"]
helper = subprocess.Popen(cmd)
job = subprocess.Popen(cmd, start_new_session=True, env={})
pathlib.Path("children").write_text(f"{helper.pid} {job.pid}")
job.wait()
helper.wait()
""")
    with registered_runner(server, tmp_path) as runners:
        path = tmp_path / "children"
        assert wait_for(lambda: path.exists() and len(path.read_text().split()) == 2)
        helper, job = map(int, path.read_text().split())
        yield runners, helper, job


def test_stop_only_the_new_session(server, runner_tree):
    """D5. Stop the job by start ticks and refuse a stop of the same-session helper."""
    runners, helper, job = runner_tree
    machinery = ps.machinery_of(server, runners)
    assert helper in machinery and job not in machinery
    with pytest.raises(control.Refused):
        asyncio.run(
            ps.stop_process(server, helper, start_ticks(helper), expected_session=AID)
        )
    result = asyncio.run(
        ps.stop_process(server, job, start_ticks(job), expected_session=AID)
    )
    assert result["pids"] == [job]
    assert wait_for(lambda: not Path(f"/proc/{job}").exists())
    assert ps.read_one(helper).pid == helper


def test_sampled_job_visibility(server, runner_tree):
    """D4. Show the stripped job in Doing, OOM tracking and sibling guardrails."""
    _, _, job = runner_tree
    asyncio.run(server.processes.sample())
    doing = asyncio.run(server.doing("a"))
    assert [j["pid"] for j in doing["jobs"]] == [job]
    assert server.oom.lookup(None, job, now=time.time()).session_id == AID
    rows = guardrails.snapshot_sibling_procs(server.config.home, os.getuid())
    assert [(r["pid"], r["flotilla_id"]) for r in rows if r["pid"] == job] == [
        (job, AID)
    ]


def test_tagged_tool_below_daemon(server, tmp_path):
    """D3 D4. Protect a daemon and helper while allowing the tagged tool below them."""
    (tmp_path / "codex").symlink_to(sys.executable)
    (tmp_path / "app-server").write_text("""
import subprocess, sys
subprocess.run([sys.executable, "helper.py"])
""")
    (tmp_path / "helper.py").write_text("""
import os, pathlib, subprocess, sys
tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
pathlib.Path("pids").write_text(f"{os.getppid()} {os.getpid()} {tool.pid}")
tool.wait()
""")
    (tmp_path / "agent.py").write_text("""
import subprocess
subprocess.run(["./codex", "app-server", "daemon"], start_new_session=True)
""")
    with registered_runner(server, tmp_path):
        path = tmp_path / "pids"
        assert wait_for(lambda: path.exists() and len(path.read_text().split()) == 3)
        daemon, helper, tool = map(int, path.read_text().split())
        for pid in (daemon, helper):
            with pytest.raises(control.Refused):
                asyncio.run(
                    ps.stop_process(server, pid, start_ticks(pid), expected_session=AID)
                )
        inspector = """
import json, os, sys
from pathlib import Path
from flotilla.safety.guardrails import snapshot_sibling_procs
print(json.dumps(snapshot_sibling_procs(Path(sys.argv[1]), os.getuid())))
"""
        rows = json.loads(
            subprocess.check_output(
                [sys.executable, "-c", inspector, str(server.config.home)], timeout=15
            )
        )
        assert {r["pid"] for r in rows if r["pid"] in (daemon, helper, tool)} == {tool}
        asyncio.run(server.processes.sample())
        assert [j["pid"] for j in asyncio.run(server.doing("a"))["jobs"]] == [tool]
