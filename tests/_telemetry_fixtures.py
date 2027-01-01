"""Shared sampler inputs, alert boundaries and tracked run logs."""

import json
from contextlib import contextmanager

import pytest
from ctl_fixtures import post
from processes_fixtures import OneCore, describe_error, plain_env

from flotilla.telemetry import processes, remote_processes
from flotilla.log import EventLog


def session_new(name, session_id, ts, *, kind="sdk"):
    """Return one managed session for the replayable scratch board."""
    return {
        "type": "session_new",
        "id": session_id,
        "name": name,
        "session_id": f"{session_id}-conv",
        "agent": "claude",
        "driver": "claude",
        "kind": kind,
        "role": "worker",
        "screen": f"flotilla_{name}",
        "dir": f"/work/{name}",
        "ts": ts,
    }


@contextmanager
def scratch_log(path):
    """Close the temporary database even if an assertion fails."""
    log = EventLog(path)
    try:
        yield log
    finally:
        log.db.close()


def events(server, kind):
    """Select events in log order, preserving duplicates."""
    return [event for event in server.log.events if event["type"] == kind]


@pytest.fixture(autouse=True)
def refuse_real_stops(monkeypatch):
    """Fail on any local or remote stop unless the test installs its own fake."""

    async def unexpected_stop(*args, **kwargs):
        pytest.fail("the detector requested an unexpected stop")

    for module, methods in (
        (processes, ("stop_process", "stop_container")),
        (remote_processes, ("stop_remote_process", "stop_remote_container")),
    ):
        for method in methods:
            monkeypatch.setattr(module, method, unexpected_stop)


def sampled_proc(pid, ppid, argv, sid, name, *, cpu=0.0, mem=1000, uid=1000, age=10.0, module=processes):
    """Build one sampler row with a deterministic process start time."""
    return module.Proc(
        pid=pid,
        ppid=ppid,
        start=pid * 100,
        uid=uid,
        argv=list(argv),
        flotilla_id=sid,
        flotilla_name=name,
        container=None,
        cpu_pct=cpu,
        mem_bytes=mem,
        age_seconds=age,
    )


def other_home(sid):
    """Tag a job with the right session but a different board home."""
    return {**plain_env(), "FLOTILLA_HOME": "/tmp/other-home", "FLOTILLA_ID": sid, "FLOTILLA_NAME": "a"}


def assert_container_cpu(board, sid, name):
    """Wait for two samples of a fake Docker container consuming one core."""
    docker = board.docker
    cid = docker.container("c-busy", name=name, labels={"flotilla.id": sid, "flotilla.session": "a"}, mem=10)
    one = OneCore(docker, cid)
    try:
        it, body = board.wait_container(cid, pred=lambda i: i["cpu_pct"] is not None)
    finally:
        one.stop()
    assert it is not None and it["cpu_pct"] is not None, describe_error(body)
    assert 70 <= it["cpu_pct"] <= 130, it["cpu_pct"]


def progress_line(**fields):
    """Encode a newline-terminated progress record."""
    return "FLOTILLA_PROGRESS " + json.dumps(fields) + "\n"


def append(path, *lines):
    """Append raw log fragments without adding delimiters."""
    with path.open("a") as fh:
        fh.write("".join(lines))


def track_run(client, name, log, **fields):
    """Register a run through MCP and return its id."""
    return client.call("track_run", name=name, log=str(log), **fields)["id"]


def assert_stopped_job(board, name, pid):
    """Verify the job becomes forgotten only after a successful session stop."""
    it, body = board.wait_item(pid)
    assert it is not None and it["forgotten"] is None, describe_error(body)
    status, _ = post(board.mc, f"/api/sessions/{name}/stop", timeout=60)
    assert status == 200
    it, body = board.wait_item(pid, pred=lambda i: i["forgotten"] == "stopped")
    assert it is not None and it["forgotten"] == "stopped", describe_error(body)


def record_host(board, **options):
    """Start sampling and register the default fake SSH host for session a."""
    board.start()
    sid = board.session("a")
    board.record(session=sid, **options)
    return sid
