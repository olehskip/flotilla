"""Exercise status reports, parser selection and detached command execution."""
# ruff: noqa: F811  (pytest fixtures imported for discovery)

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _telemetry_fixtures import append, progress_line
from conftest import REPO, _process_start, wait_for
from ctl_fixtures import cli, events_of, post
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import mcp_session, refusal, stable_id
from test_tracked_runs import (
    TrackedJob,
    _shared_runs_base,  # noqa: F401
    _spawn_waiter,
    clean_lines,
    empty_log,
    find_run,
    finish_waiter,
    shared_runs,  # noqa: F401
    user_run_alerts,
    wait_done,
    wait_state,
)
from flotilla.coordination.tools import TOOLS, tool
from flotilla.telemetry import runs
from flotilla.telemetry.runs import poll_runs


@pytest.fixture
def board(inproc):
    """Provide one session and a log with manual polling."""
    inproc.start_server()
    inproc.add_session("worker")
    empty_log(inproc, "job.log")
    return inproc


def register(board, **options):
    """Register or replace the same job through the board tools."""
    result = board.call_tool(
        "worker", "track_run", name="job", log=str(board.tmp("job.log")), **options
    )
    assert result == {"id": "r1"}


def poll(board, *fragments):
    """Write raw fragments and observe a single poll via the live API."""
    if fragments:
        append(board.tmp("job.log"), *fragments)
    board._server.last_run_check = None
    poll_runs(board._server)
    return find_run(board, "r1")


def status(state, **fields):
    """Encode a status log record."""
    return "FLOTILLA_STATUS " + json.dumps(dict(state=state, **fields)) + "\n"


def counts(row):
    """Read both counters from the API."""
    progress = row["progress"]
    assert progress, row
    return progress["done"], progress["total"]


def test_progress_ignores_percent_and_bad_status(board):
    """D6. Reject malformed reports and expire ordinary output."""
    register(board, parser="progress", stall_minutes=0.01)
    row = poll(
        board, "42%\nFLOTILLA_STATUS {\n", status("bogus"), status("working", done="3")
    )
    assert row["progress"] is None
    time.sleep(0.65)
    assert poll(board, "still printing\n") is None


def test_pause_survives_log_growth_and_deadline(board):
    """D2. Preserve a pause until a working report resumes it."""
    register(board, stall_minutes=0.01)
    row = poll(board, status("working", note="sync"))
    assert row["state"] == "running"
    assert (row["progress"] or {}).get("note") == "sync"
    assert row["progress"].get("done") is None
    assert row["last_progress_ts"]
    assert poll(board, status("paused", pause_reason="lunch"))["state"] == "paused"
    time.sleep(0.65)
    paused = poll(board, "ordinary output\n")
    assert (paused["state"], paused["pause_reason"]) == ("paused", "lunch")
    resumed = poll(board, status("working"))
    assert (resumed["state"], resumed["pause_reason"]) == ("running", None)


def assert_blocked(row):
    """Check that the blocking condition remains visible."""
    assert row["state"] == "paused"
    reason = row["pause_reason"].lower()
    assert "blocked" in reason and "quota" in reason


def test_done_preserves_working_counts(board):
    """D3. Display blocked reasons and keep counts on successful completion."""
    register(board)
    assert_blocked(poll(board, status("blocked", note="quota")))
    assert counts(poll(board, status("working", done=3, total=5, unit="files"))) == (
        3,
        5,
    )
    ended = poll(board, status("done"))
    assert (ended["state"], ended["outcome"]) == ("ended", "finished")
    assert counts(ended) == (3, 5)
    assert ended["progress"]["unit"] == "files"


def test_error_tail_excludes_status(board):
    """D3. Keep the error summary and display only ordinary output."""
    register(board)
    row = poll(
        board, status("working"), "bad row\n", status("error", summary={"exit": 2})
    )
    assert (row["state"], row["summary"]) == ("failed", {"exit": 2})
    assert clean_lines(row["last_lines"]) == ["bad row"]


URL = "/api/runs/r1/status"


@pytest.mark.parametrize(
    ("state", "expected"), [("done", "ended"), ("error", "failed")]
)
def test_http_lifecycle(board, state, expected):
    """D4, D5. Persist terminal status, refuse reopening and alert once."""
    register(board)
    fields = {
        "done": 1,
        "total": 4,
        "unit": "files",
        "rate": "2/s",
        "eta": "soon",
        "eta_seconds": 2,
        "note": "copy",
    }
    assert post(board, URL, dict(state="working", **fields))[0] == 200
    row = find_run(board, "r1")
    assert row["state"] == "running"
    assert fields.items() <= row["progress"].items()
    assert post(board, URL, {"state": "paused", "pause_reason": "lunch"})[0] == 200
    assert find_run(board, "r1")["state"] == "paused"
    summary = {"written": 1}
    assert post(board, URL, {"state": state, "summary": summary})[0] == 200
    assert find_run(board, "r1")["state"] == expected
    board.stop_server()
    board.start_server()
    assert post(board, URL, {"state": "working"})[0] == 409
    final = find_run(board, "r1")
    assert (final["state"], final["summary"]) == (expected, summary)
    assert len(user_run_alerts(board, "r1")) == 1


def test_http_validation_and_auth(board):
    """D5. Enforce authentication, known targets and typed status fields."""
    register(board)
    body = {"state": "working"}
    assert board.post_json(URL, body, auth=False)[0] == 401
    assert post(board, "/api/runs/r99/status", body)[0] == 404
    for bad in (
        {"state": "other"},
        {"done": "1"},
        {"eta_seconds": -1},
        {"summary": []},
        {"done": True},
    ):
        assert post(board, URL, body | bad)[0] == 422, bad
    assert find_run(board, "r1")["progress"] is None


def test_parser_mcp_contract(shared_runs):
    """D7. Accept parser names through MCP and reject unknown ones without registering."""
    mc = shared_runs
    _, client = mc._shared_w1
    log = empty_log(mc, "parsers.log")
    before = events_of(mc, "run_track")
    assert refusal(client.call, "track_run", name="bad", log=str(log), parser="bogus")
    assert events_of(mc, "run_track") == before
    for parser in ("progress", "auto", "percent", "heartbeat", "pytest", "tqdm"):
        result = client.call("track_run", name=parser, log=str(log), parser=parser)
        append(log, progress_line(done=8, total=15))
        assert counts(wait_done(mc, result["id"], 8)) == (8, 15)
        append(log, status("paused", pause_reason="tea"))
        assert wait_state(mc, result["id"], "paused")["pause_reason"] == "tea"


def test_parser_replay_and_reset(board):
    """D7. Replay a custom parser and replace it with auto."""
    register(board, parser="percent")
    board.stop_server()
    board.start_server()
    poll(board)
    assert counts(poll(board, "42%\n")) == (42, 100)
    register(board)
    board.stop_server()
    board.start_server()
    poll(board)
    assert board._server.log.board["runs"]["r1"]["parser"] == "auto"
    assert counts(poll(board, "17%\n")) == (17, 100)
    assert counts(poll(board, progress_line(done=1, total=2))) == (1, 2)


@pytest.mark.parametrize("parser", ["pytest", "auto"])
@pytest.mark.parametrize(
    ("header", "update", "summary", "expected"),
    [
        ("collected 200 items", ".... [ 42%]", "200 passed", "ended"),
        (
            "4 workers [200 items]",
            "[gw0] [ 42%] PASSED tests/test_a.py::test_a",
            "1 failed, 199 passed",
            "failed",
        ),
    ],
)
def test_pytest_output(board, parser, header, update, summary, expected):
    """D8. Infer counts and outcome from ordinary and parallel pytest output."""
    register(board, parser=parser)
    poll(board, header + "\n")
    assert counts(poll(board, update + "\n")) == (84, 200)
    assert poll(board, f"=== {summary} in 1.00s ===\n")["state"] == expected


def test_pytest_defers_result(board):
    """D8. Wait for a live PID to exit before announcing success."""
    proc = _spawn_waiter(board)
    register(board, parser="pytest", pid=proc.pid)
    assert poll(board, "=== 200 passed in 1.00s ===\n")["state"] == "running"
    finish_waiter(proc)
    row = poll(board)
    assert (row["state"], row["outcome"]) == ("ended", "finished")


@pytest.mark.parametrize("parser", ["tqdm", "auto"])
def test_redrawn_progress(board, parser):
    """D9. Read CR redraws immediately and buffer incomplete structured lines."""
    register(board, parser=parser)
    row = poll(board, "42%|####      | 420/1000 [00:12<00:18, 25.1it/s]\r")
    assert counts(row) == (420, 1000)
    assert (row["progress"]["rate"], row["progress"]["eta_seconds"]) == ("25.1it/s", 18)
    row = poll(
        board,
        "43%|####      | 430/1000 [00:13<00:17, 26it/s]\r44%|####      | 440/1000 [00:14<00:16, 27it/s]\r",
    )
    assert counts(row) == (440, 1000)
    assert counts(poll(board, "Loading ━━━━━ 42% 0:00:18\n")) == (42, 100)
    assert counts(poll(board, progress_line(done=7, total=20).rstrip())) == (42, 100)
    assert counts(poll(board, "\n")) == (7, 20)


@pytest.mark.parametrize("parser", ["percent", "auto"])
def test_percent_and_fraction(board, parser):
    """D10. Read a fraction and a standalone percent."""
    register(board, parser=parser)
    assert counts(poll(board, "processed 7/20\n")) == (7, 20)
    assert counts(poll(board, "42%\n")) == (42, 100)


@pytest.mark.parametrize("parser", ["heartbeat", "auto"])
def test_live_pid_heartbeat(board, parser):
    """D10, D11. Preserve explicit progress and pauses and end neutrally on PID loss."""
    proc = _spawn_waiter(board)
    register(board, parser=parser, pid=proc.pid, stall_minutes=0.01)
    time.sleep(0.65)
    assert (poll(board) or {}).get("state") == "running"
    if parser == "heartbeat":
        assert (poll(board, "processed 7/20\n42%\n")["progress"] or {}).get(
            "done"
        ) is None
    poll(board, progress_line(done=3, total=10))
    assert counts(poll(board, "ordinary output\n")) == (3, 10)
    poll(board, status("paused", pause_reason="later"))
    assert poll(board, "ordinary output\n")["state"] == "paused"
    poll(board, status("working"))
    finish_waiter(proc)
    row = poll(board)
    assert (row["state"], row["outcome"]) == ("ended", "process exited")


def test_plain_auto_liveness(board):
    """D11. Keep an auto run alive on growing ordinary output without a PID."""
    register(board, parser="auto", stall_minutes=0.01)
    for _ in range(3):
        time.sleep(0.25)
        assert (poll(board, "more output\n") or {}).get("state") == "running"


def owner(mc):
    """Use the stable identity of the SDK session."""
    return stable_id(mc, mc._shared_w1[0])


def test_run_status_identity(mc):
    """D6. Allow only the owner to send blocked and error reports."""
    mc.start_server()
    name, _, client = mcp_session(mc)
    other, _, _ = mcp_session(mc)
    mc._shared_w1 = (name, client)
    job = TrackedJob(mc, "cli")
    args = ("run-status", job.id, "--state", "blocked", "--note", "quota")
    for identity in (None, stable_id(mc, other)):
        assert cli(mc, *args, FLOTILLA_ID=identity).returncode != 0
        assert find_run(mc, job.id)["state"] == "running"
    result = cli(mc, *args, FLOTILLA_ID=owner(mc))
    assert result.returncode == 0, result.stderr
    assert_blocked(find_run(mc, job.id))
    result = cli(
        mc,
        "run-status",
        job.id,
        "--state",
        "error",
        "--summary",
        '{"exit":2}',
        FLOTILLA_ID=owner(mc),
    )
    assert result.returncode == 0, result.stderr
    assert wait_state(mc, job.id, "failed")["summary"] == {"exit": 2}


def launch(mc, name, *command, options=()):
    """Launch a detached command and return its sole JSON response."""
    result = cli(
        mc,
        "run",
        "--name",
        name,
        *options,
        "--",
        *command,
        FLOTILLA_ID=owner(mc),
        TEST_PRIVATE="env-sentinel",
        timeout=12,
    )
    assert result.returncode == 0, result.stderr
    for secret in ("env-sentinel", "arg-sentinel"):
        assert secret not in result.stdout + result.stderr
        assert secret not in json.dumps(events_of(mc, "run_track"))
    return json.loads(result.stdout)


def test_detached_streams(shared_runs):
    """D12. Return before completion, preserve argv and cwd, and stream both descriptors."""
    mc = shared_runs
    directory = mc.tmp(mc.name())
    directory.mkdir()
    gate = directory / "continue"
    log = directory / "demo.log"
    arg = "--literal $HOME ; *"
    code = """
import os, sys, time
from pathlib import Path
print(os.getcwd(), sys.argv[1], flush=True)
print("stderr message", file=sys.stderr, flush=True)
print("3/8", flush=True)
for _ in range(600):
    if Path("continue").exists():
        break
    time.sleep(0.05)
else:
    sys.exit(9)
"""
    options = (
        "--cwd",
        str(directory),
        "--unit",
        "files",
        "--parser",
        "percent",
        "--stall",
        "1",
        "--log",
        str(log),
    )
    try:
        job = launch(mc, "demo", sys.executable, "-c", code, arg, options=options)
        row = wait_done(mc, job["id"], 3)
        assert job["name"] == row["name"] == "demo"
        assert job["status"] == row["state"] == "running"
        assert job["log"] == row["log"] == str(log)
        assert job["pid"] == row["pid"] == os.getsid(job["pid"])
        assert row["stall_minutes"] == 1
        assert counts(row) == (3, 8)
        assert row["progress"]["unit"] == "files"
        assert {f"{directory} {arg}", "stderr message", "3/8"} <= set(
            log.read_text().splitlines()
        )
    finally:
        gate.touch()
    assert wait_state(mc, job["id"], "ended")["summary"]["exit"] == 0


def last_report(job):
    """Read the supervisor's last standalone record."""
    line = Path(job["log"]).read_text().splitlines()[-1]
    assert line.startswith("FLOTILLA_PROGRESS ")
    return json.loads(line.split(" ", 1)[1])


def test_fast_commands(shared_runs):
    """D8, D13. Use private logs and actual exits even after contradictory or incomplete output."""
    mc = shared_runs
    logs = set()
    for i, (output, code) in enumerate(
        [
            ("", 0),
            ("", 7),
            ("=== 1 failed in 1.00s ===\n", 0),
            ("=== 200 passed in 1.00s ===\npartial", 7),
        ]
    ):
        script = f"import sys; sys.stdout.write({output!r}); sys.exit({code})"
        job = launch(mc, f"fast{i}", sys.executable, "-c", script, "arg-sentinel")
        row = wait_state(mc, job["id"], "failed" if code else "ended")
        [registration] = [e for e in events_of(mc, "run_track") if e["id"] == job["id"]]
        assert registration["parser"] == "auto"
        assert row["stall_minutes"] == 15
        assert row["summary"]["exit"] == code
        path = Path(job["log"])
        assert path.stat().st_mode & 0o077 == 0
        assert path not in logs
        logs.add(path)
        assert path.read_text().startswith(output)
        final = last_report(job)
        assert final["failed" if code else "finished"] is True
        assert final["summary"]["exit"] == code
        assert final["summary"]["elapsed_seconds"] >= 0


def test_missing_executable(shared_runs):
    """D13. Report a launch failure without exposing arguments in diagnostics."""
    mc = shared_runs
    job = launch(mc, "missing", str(mc.tmp("not-installed")), "arg-sentinel")
    failed = wait_state(mc, job["id"], "failed")
    assert failed["summary"]["exit"] != 0
    assert last_report(job)["failed"] is True
    assert "arg-sentinel" not in Path(job["log"]).read_text()


@pytest.mark.parametrize(
    ("state", "after_any", "starts"),
    [("done", False, True), ("error", False, False), ("error", True, True)],
)
def test_after(shared_runs, state, after_any, starts):
    """D14. Wait for the prerequisite and start exactly once only when permitted."""
    mc = shared_runs
    first = TrackedJob(mc, "first")
    marker = mc.tmp(mc.name())
    options = ["--after", first.id]
    if after_any:
        options.append("--after-any")
    job = launch(
        mc,
        "second",
        sys.executable,
        "-c",
        "import sys; open(sys.argv[1], 'a').write('started')",
        str(marker),
        options=options,
    )
    assert job["status"] == "paused"
    row = find_run(mc, job["id"])
    assert (row["state"], row["pause_reason"]) == ("paused", f"Waiting for {first.id}")
    assert not marker.exists()
    append(first.log, status(state))
    wait_state(mc, job["id"], "ended" if starts else "failed")
    if starts:
        assert marker.read_text() == "started"
    else:
        assert not marker.exists()


def test_term_reaches_group(shared_runs):
    """D15. Signal the detached supervisor and observe termination in its grandchild."""
    mc = shared_runs
    marker = mc.tmp(mc.name())
    child = """
import signal, sys, time
from pathlib import Path
marker = Path(sys.argv[1])
def stopped(*args):
    marker.write_text("stopped")
    sys.exit(2)
signal.signal(signal.SIGTERM, stopped)
marker.write_text("ready")
time.sleep(25)
"""
    parent = "import subprocess, sys; subprocess.run([sys.executable, '-c', *sys.argv[1:]], check=True)"
    job = launch(mc, "term", sys.executable, "-c", parent, child, str(marker))
    assert wait_for(lambda: marker.exists() and marker.read_text() == "ready", 10)
    assert job["pid"] == find_run(mc, job["id"])["pid"] == os.getsid(job["pid"])
    os.kill(job["pid"], signal.SIGTERM)
    assert wait_for(lambda: marker.read_text() == "stopped", 10)
    wait_state(mc, job["id"], "failed")
    assert last_report(job)["failed"] is True


def test_refused_launch(shared_runs):
    """D15. Refuse an unknown identity and a protected log before executing anything."""
    mc = shared_runs
    marker = mc.tmp(mc.name())
    protected = mc.state / "passwd"
    before = protected.read_bytes()
    for identity, options in (("absent", []), (owner(mc), ["--log", str(protected)])):
        result = cli(
            mc,
            "run",
            "--name",
            "refused",
            *options,
            "--",
            "touch",
            str(marker),
            FLOTILLA_ID=identity,
        )
        assert result.returncode != 0
        assert "Traceback" not in result.stderr
        assert not marker.exists()
        assert protected.read_bytes() == before


@pytest.mark.parametrize(
    "filename",
    ["prompts/contract-mcp.md", "docs/behaviour.md", "docs/design.md", "docs/api.md"],
)
def test_run_docs(filename):
    """D16. Document the launch, waiting, parser and status interfaces."""
    text = (REPO / filename).read_text()
    for token in (
        "flotilla run",
        "run-status",
        "FLOTILLA_STATUS",
        "heartbeat",
        "--after",
    ):
        assert token in text, token


@pytest.mark.parametrize(
    ("previous", "total"),
    [("7/20\n", 20), (status("working", done=7, total=1e308), 1e308)],
    ids=["ordinary-fraction", "large-status-total"],
)
def test_auto_percentage_without_collection(board, previous, total):
    """D8, D10. Scale a bracketed percentage by a pytest total only after collection."""
    register(board, parser="auto")
    assert counts(poll(board, previous)) == (7, total)
    assert counts(poll(board, "[ 42%]\n")) == (42, 100)


def test_refuse_overlapping_command_log(shared_runs):
    """D13. Refuse a second command while the first still owns its explicit log."""
    mc = shared_runs
    log = mc.tmp(mc.name() + ".log")
    gate = mc.tmp(mc.name())
    marker = mc.tmp(mc.name())
    code = """
import sys, time
from pathlib import Path
print("first ready", flush=True)
for _ in range(600):
    if Path(sys.argv[1]).exists():
        break
    time.sleep(0.05)
else:
    sys.exit(9)
"""
    options = ("--log", str(log))
    try:
        job = launch(
            mc, "first", sys.executable, "-c", code, str(gate), options=options
        )
        assert wait_for(lambda: log.exists() and "first ready" in log.read_text(), 10)
        result = cli(
            mc,
            "run",
            "--name",
            "second",
            *options,
            "--",
            "touch",
            str(marker),
            FLOTILLA_ID=owner(mc),
        )
        assert result.returncode != 0
        assert find_run(mc, job["id"])["state"] == "running"
    finally:
        gate.touch()
    assert wait_state(mc, job["id"], "ended")["summary"]["exit"] == 0
    assert "first ready" in log.read_text()
    assert not marker.exists()


def test_replaced_waiter_exits_without_resuming_replacement(shared_runs):
    """D14. Abandon the waiting command when another registration takes its id."""
    mc = shared_runs
    first = TrackedJob(mc, "prerequisite")
    marker = mc.tmp(mc.name())
    job = launch(mc, "waiting", "touch", str(marker), options=("--after", first.id))
    assert job["status"] == "paused"
    started = _process_start(job["pid"])
    assert started is not None

    replacement = empty_log(mc, mc.name() + ".log")
    result = first.client.call("track_run", name="waiting", log=str(replacement))
    assert result == {"id": job["id"]}
    pause = {"state": "paused", "pause_reason": "manual hold"}
    assert post(mc, f"/api/runs/{job['id']}/status", pause)[0] == 200
    assert find_run(mc, job["id"])["pause_reason"] == "manual hold"

    append(first.log, status("done"))
    wait_state(mc, first.id, "ended")
    assert wait_for(lambda: _process_start(job["pid"]) != started, 15)
    assert not marker.exists()
    row = find_run(mc, job["id"])
    assert (row["log"], row["state"], row["pause_reason"]) == (
        str(replacement),
        "paused",
        "manual hold",
    )


def test_supervisor_ignores_cwd_shadow_module(shared_runs, tmp_path):
    """Supervisor launches with Python -P so CWD files like signal.py cannot shadow stdlib."""
    mc = shared_runs
    shadow_dir = tmp_path / "shadow"
    shadow_dir.mkdir()
    marker = shadow_dir / "shadowed"
    (shadow_dir / "signal.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('hit')\nraise RuntimeError('shadow')\n"
    )
    result = subprocess.run(
        [sys.executable, "-P", "-m", "flotilla", "run", "--name", "shadow-safe", "--", "echo", "ok"],
        cwd=str(shadow_dir),
        env=mc.env(FLOTILLA_ID=owner(mc)),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    job = json.loads(result.stdout)
    assert wait_state(mc, job["id"], "ended")["summary"]["exit"] == 0


def test_replaced_waiter_exits_promptly_without_corrupting_shared_log(shared_runs):
    """Replaced --after waiter exits immediately and leaves the shared log untouched."""
    mc = shared_runs
    first = TrackedJob(mc, "prereq-shared")
    shared_log = mc.tmp(mc.name() + ".log")
    marker = mc.tmp(mc.name())
    job = launch(
        mc,
        "waiting-shared",
        "touch",
        str(marker),
        options=("--after", first.id, "--log", str(shared_log)),
    )
    started = _process_start(job["pid"])
    assert started is not None

    first.client.call("track_run", name="waiting-shared", log=str(shared_log))
    append(shared_log, status("working", note="replacement active"))
    assert wait_for(lambda: _process_start(job["pid"]) != started, 10)
    assert not marker.exists()

    append(first.log, status("done"))
    wait_state(mc, first.id, "ended")
    time.sleep(0.6)
    row = find_run(mc, job["id"])
    assert row["state"] == "running"
    assert '"failed": true' not in shared_log.read_text()
    append(shared_log, status("done"))
    wait_state(mc, job["id"], "ended")


def test_after_waiter_survives_serve_restart(flotilla):
    """A queued --after command retries transient socket outages across a serve restart."""
    flotilla.start_server()
    _, _, client = mcp_session(flotilla, "worker")
    first_log = empty_log(flotilla, "before-restart.log")
    first_id = client.call(
        "track_run", name="before-restart", log=str(first_log), parser="auto"
    )["id"]
    marker = flotilla.tmp("after-restart-ran")
    result = cli(
        flotilla,
        "run",
        "--name",
        "after-restart",
        "--after",
        first_id,
        "--",
        "touch",
        str(marker),
        FLOTILLA_ID=stable_id(flotilla, "worker"),
        timeout=12,
    )
    assert result.returncode == 0, result.stderr
    job = json.loads(result.stdout)
    assert job["status"] == "paused"

    flotilla.stop_server()
    time.sleep(0.8)
    flotilla.start_server()

    append(first_log, status("done"))
    wait_state(flotilla, first_id, "ended")
    assert wait_state(flotilla, job["id"], "ended")["summary"]["exit"] == 0
    assert marker.exists()


def test_refused_run_does_not_leave_new_explicit_log(shared_runs):
    """Refused flotilla run --log <new_path> cleans up the newly created empty log."""
    mc = shared_runs
    log = mc.tmp(mc.name() + ".log")
    assert not log.exists()
    result = cli(
        mc,
        "run",
        "--name",
        "refused-log",
        "--log",
        str(log),
        "--",
        "echo",
        "hi",
        FLOTILLA_ID="absent",
    )
    assert result.returncode != 0
    assert not log.exists()


def test_sigterm_while_waiting_on_after_records_failed(shared_runs):
    """SIGTERM delivered during --after wait records a failed run instead of neutral exit."""
    mc = shared_runs
    first = TrackedJob(mc, "prereq-term")
    marker = mc.tmp(mc.name())
    job = launch(
        mc,
        "waiting-term",
        "touch",
        str(marker),
        options=("--after", first.id),
    )
    assert job["status"] == "paused"
    os.kill(job["pid"], signal.SIGTERM)
    row = wait_state(mc, job["id"], "failed")
    assert row["summary"]["exit"] != 0
    assert not marker.exists()
    append(first.log, status("done"))
    wait_state(mc, first.id, "ended")


def test_track_run_schema():
    """D8. Advertise the same automatic parser to tool callers and schema readers."""
    definition = tool("track_run")
    assert TOOLS["track_run"][1]["parser"][1] == "auto"
    assert definition.schema["properties"]["parser"]["default"] == "auto"
    interval = definition.schema["properties"]["stall_minutes"]
    assert interval["type"] == "number" and interval["exclusiveMinimum"] == 0
    assert interval["default"] == 15 and "stall_minutes" not in definition.schema.get("required", [])
    description = definition.description.lower()
    assert "auto" in description and "default" in description
    assert any(word in description for word in ("optional", "not required", "without", "no need"))


def test_python_default_and_replacement(board):
    """D1. Select auto directly and when replacing an active progress registration."""
    args = (board._server, "worker", "build", str(board.tmp("job.log")))
    assert asyncio.run(runs.track_run(*args)) == "r1"
    assert asyncio.run(runs.track_run(*args, parser="progress")) == "r1"
    assert asyncio.run(runs.track_run(*args)) == "r1"
    assert [event.get("parser", "progress") for event in events_of(board, "run_track")] == [
        "auto",
        "progress",
        "auto",
    ]
    assert counts(poll(board, "3/10\n")) == (3, 10)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"parser": "bogus"}, "unknown run parser"),
        ({"stall_minutes": None}, "stall_minutes must be a positive number"),
        ({"stall_minutes": 0}, "stall_minutes must be a positive number"),
    ],
)
def test_invalid_registration(board, kwargs, message):
    """D7. Reject unsupported modes and invalid intervals without registering."""
    with pytest.raises(ValueError) as error:
        asyncio.run(runs.track_run(board._server, "worker", "build", str(board.tmp("job.log")), **kwargs))
    assert str(error.value) == message
    assert events_of(board, "run_track") == []


@pytest.mark.parametrize("parser", ["progress", "auto", "percent", "heartbeat", "pytest", "tqdm"])
def test_selected_parser_survives_restart(board, parser):
    """D6, D7. Keep each explicit selection when rebuilding the board."""
    register(board, parser=parser)
    assert board._server.log.board["runs"]["r1"]["parser"] == parser
    board.stop_server()
    board.start_server()
    assert board._server.log.board["runs"]["r1"]["parser"] == parser


def test_historical_parser_is_progress(board):
    """D6. Read a pre-parser registration as a strict progress run."""
    register(board)
    [registration] = events_of(board, "run_track")
    registration = {key: value for key, value in registration.items() if key != "parser"}
    board._server.log.append(dict(registration, id="r2", name="legacy"))
    board.stop_server()
    board.start_server()
    tracked = board._server.log.board["runs"]
    assert (tracked["r1"]["parser"], tracked["r2"]["parser"]) == ("auto", "progress")


@pytest.fixture
def poll_at(board, monkeypatch):
    """Set elapsed seconds since registration for both timestamp and deadline reads."""
    def at(seconds, *fragments):
        """Advance the clock and poll once."""
        event = events_of(board, "run_track")[0]
        stamp = datetime.fromisoformat(event["ts"]).timestamp() + seconds
        iso = datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        monkeypatch.setattr(time, "time", lambda: stamp)
        monkeypatch.setattr(runs, "now_ts", lambda: iso)
        return poll(board, *fragments)

    return at


@pytest.mark.parametrize("missing", [False, True])
def test_quiet_live_pid(board, poll_at, missing):
    """D2. Keep a live job with an empty or missing log visible and quiet."""
    if missing:
        board.tmp("job.log").unlink()
    register(board, pid=os.getpid(), stall_minutes=1)
    for row in (poll_at(60), poll_at(120), poll_at(121, "warming cache\n")):
        assert row["state"] == "running"
        assert [(row["progress"] or {}).get(key) for key in ("done", "total")] == [None, None]
    assert events_of(board, "run_untrack") == []
    assert user_run_alerts(board, "r1") == []
    assert not board._server.pending_alerts


def test_partial_line_growth(board, poll_at):
    """D3. Count raw growth as activity and wait for a real fraction before showing counts."""
    register(board, stall_minutes=1)
    for seconds in (45, 90, 135, 180):
        row = poll_at(seconds, "warming cache")
        assert (row["state"], row["outcome"]) == ("running", None)
        assert [(row["progress"] or {}).get(key) for key in ("done", "total")] == [None, None]
    assert user_run_alerts(board, "r1") == []
    assert counts(poll_at(181, "\n3/10\n")) == (3, 10)


@pytest.mark.parametrize("options", [{}, {"parser": "auto"}])
@pytest.mark.parametrize("missing", [False, True])
def test_silence_stalls_once_per_episode(board, poll_at, options, missing):
    """D4. Stall at the deadline, resolve on growth and alert again after fresh silence."""
    if missing:
        board.tmp("job.log").unlink()
    register(board, stall_minutes=1, **options)
    assert poll_at(59)["state"] == "running"
    assert user_run_alerts(board, "r1") == []
    assert poll_at(60)["state"] == "stalled"
    assert poll_at(90)["state"] == "stalled"
    [first] = user_run_alerts(board, "r1")
    assert first["data"]["state"] == "stalled"
    assert poll_at(100, "warming cache\n")["state"] == "running"
    assert [e["id"] for e in events_of(board, "user_alert_resolved")] == [first["id"]]
    assert poll_at(159)["state"] == "running"
    assert poll_at(160)["state"] == "stalled"
    assert poll_at(180)["state"] == "stalled"
    assert [e["data"]["state"] for e in user_run_alerts(board, "r1")] == ["stalled", "stalled"]
    assert events_of(board, "run_untrack") == []
    assert all("untrack" not in notice["text"].lower() for notice in board._server.pending_alerts)


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ("warming cache", ("ended", "process exited")),
        ('FLOTILLA_PROGRESS {"failed":true,"note":"bad input"}', ("failed", "failed: bad input")),
        (status("done"), ("ended", "finished")),
    ],
)
def test_default_waits_for_pid_and_reads_final_tail(board, tail, expected):
    """D5. Defer completion and read the final fragment on PID exit."""
    proc = _spawn_waiter(board)
    try:
        register(board, pid=proc.pid, stall_minutes=1)
        assert poll(board, tail)["state"] == "running"
    finally:
        finish_waiter(proc)
    row = poll(board)
    assert (row["state"], row["outcome"]) == expected
