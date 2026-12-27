"""Tracked run and delegate summaries, terminal decisions and board controls."""
# ruff: noqa: F811

import asyncio
import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import post, start
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import InprocFlotilla, inproc  # noqa: F401
from mcp_fixtures import alert_lines, mcp_session, stable_id
from test_processes_stop import (
    proc_alive,
    proc_start,
    process_stops,
    spawn,
    wait_notices,
)
from test_tracked_runs import (
    _shared_runs_base,  # noqa: F401
    _spawn_waiter,
    append,
    find_run,
    progress_line,
    shared_runs,  # noqa: F401
    user_run_alerts,
    wait_run,
)

from flotilla.telemetry import runs
from flotilla.coordination import tool_ops, tools
from flotilla.safety.telegram import Telegram


def stamp(age):
    """Build a UTC event timestamp relative to now."""
    return (datetime.now(UTC) - timedelta(seconds=age)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def history(f, tool, rows):
    """Append (owner, state, start, end) records using the public event formats."""
    log = f._server.log
    for i, (owner, state, started, ended) in enumerate(rows, 1):
        if tool == "runs":
            rid = f"r{i}"
            log.append(
                {
                    "type": "run_track",
                    "id": rid,
                    "ts": started,
                    "session": owner,
                    "name": f"job{i}",
                    "log": str(f.tmp(rid)),
                    "pid": None,
                    "stall_minutes": 15,
                }
            )
            if state != "running":
                log.append(
                    {
                        "type": "run_state",
                        "id": rid,
                        "ts": ended or started,
                        "state": state,
                        "ended_ts": ended,
                        "progress": {"done": i},
                        "last_progress_ts": started,
                        "last_line_ts": started,
                        "pause_reason": None,
                        "summary": None,
                        "outcome": None,
                        "last_lines": "",
                    }
                )
        else:
            rid = f"d{i}"
            log.append(
                {
                    "type": "delegate_start",
                    "id": rid,
                    "ts": started,
                    "session": owner,
                    "agent": "claude",
                    "model": "test",
                    "access": "read",
                    "cwd": str(f.home),
                    "prompt_head": "P" * 300,
                }
            )
            if ended:
                log.append(
                    {
                        "type": "delegate_end",
                        "id": rid,
                        "ts": ended,
                        "status": state,
                        "tokens": {"input": i},
                        "duration": 0.7,
                        "cost_usd": 0.005,
                        "answer_head": "A" * 300,
                        "files_changed": [],
                        "error": None,
                    }
                )


@pytest.fixture(params=["runs", "delegates"])
def listing(inproc, request):
    """Seed six terminal rows and two active rows plus a newer foreign row."""
    f = inproc
    f.start_server()
    a, b = f.add_session("a"), f.add_session("b")
    f.add_session("empty")
    tool = request.param
    states = ["ended", "failed"] if tool == "runs" else ["done", "stopped", "failed", "timeout"]
    rows = [(a, states[i % len(states)], stamp(100 + i), stamp(30 - i)) for i in range(6)]
    rows += [
        (a, "paused" if tool == "runs" else "running", stamp(90), None),
        (a, "stalled" if tool == "runs" else "running", stamp(85), None),
        (b, "running", stamp(1), None),
    ]
    history(f, tool, rows)
    return f, tool


def test_history_limits(listing):
    """D1–D2. Select by completion after active rows, retaining scope and explicit limits."""
    f, tool = listing
    assert f.call_tool("empty", tool) == []
    for args, count in [
        ({}, 5),
        ({"limit": None}, 5),
        ({"limit": 0}, 0),
        ({"limit": 1}, 1),
        ({"limit": 100}, 6),
        ({"all": True}, 6),
        ({"all": True, "limit": 1}, 1),
    ]:
        rows = f.call_tool("a", tool, **args)
        assert [r["id"] for r in rows] == [tool[0] + str(i) for i in range(8, 6 - count, -1)], args
        if args.get("all"):
            assert all(("log" if tool == "runs" else "prompt_head") in row for row in rows)


def test_list_projections(listing):
    """D3. Exclude all detail fields and retain the original listing values."""
    f, tool = listing
    keys = (
        "id name state progress outcome"
        if tool == "runs"
        else "id status agent model started updated duration tokens cost_usd context"
    ).split()
    full = f.call_tool("a", tool, all=True)
    assert f.call_tool("a", tool) == [{k: row[k] for k in keys} for row in full[:7]]


@pytest.mark.parametrize("tool", ["runs", "delegates"])
def test_list_validation(inproc, tool):
    """D4. Refuse invalid arguments at the serve boundary without type coercion."""
    inproc.start_server()
    inproc.add_session("a")
    for value in [-1, 101, True, 1.5, "1"]:
        assert asyncio.run(tool_ops.answer_tool(inproc._server, "a", {"tool": tool, "args": {"limit": value}})) == (
            2,
            "limit must be an integer from 0 to 100",
        )
    assert asyncio.run(tool_ops.answer_tool(inproc._server, "a", {"tool": tool, "args": {"all": 1}})) == (
        2,
        "all must be a boolean",
    )


@pytest.mark.parametrize("tool", ["runs", "delegates"])
@given(
    records=st.lists(
        st.tuples(st.booleans(), st.booleans(), st.integers(1, 3), st.integers(1, 3)),
        min_size=1,
        max_size=14,
    ),
    limit=st.integers(0, 100),
)
def test_mixed_history(tool, records, limit):
    """D5. Select exactly the owner's active rows and requested terminal prefix, including lexical ties."""
    f = InprocFlotilla()
    try:
        f.start_server()
        a, b = f.add_session("a"), f.add_session("b")
        times = [stamp(i) for i in range(8)]
        rows, active, terminal = [], [], []
        for i, (mine, done, start_age, end_age) in enumerate(records, 1):
            started = times[4 + start_age]
            ended = times[end_age] if done else None
            rows.append((a if mine else b, "failed" if done else "running", started, ended))
            if mine:
                (terminal if done else active).append((ended or started, f"{tool[0]}{i}"))
        history(f, tool, rows)
        expected = sorted(active, reverse=True) + sorted(terminal, reverse=True)[:limit]
        assert [r["id"] for r in f.call_tool("a", tool, limit=limit)] == [rid for _, rid in expected]
    finally:
        f.cleanup()


@pytest.fixture
def job(inproc):
    """Register a disposable empty log."""
    inproc.start_server()
    inproc.add_session("a")
    path = inproc.tmp("job.log")
    path.touch()
    assert inproc.call_tool("a", "track_run", name="job", log=str(path), pid=None, stall_minutes=15) == {"id": "r1"}
    return inproc, path


def test_compact_live_progress(job):
    """D3. Omit null fields and clip free text."""
    f, path = job
    fields = {k: "é" * 500 for k in ("note", "eta", "rate", "unit")}
    append(path, progress_line(done=2, total=4, **fields))
    runs.poll_runs(f._server)
    clipped = {k: v[:160] for k, v in fields.items()}
    assert f.call_tool("a", "runs") == [
        {
            "id": "r1",
            "name": "job",
            "state": "running",
            "outcome": None,
            "progress": dict(done=2, total=4, **clipped),
        }
    ]


def get_log(f, rid="r1", query=""):
    """Read the run log as a board client."""
    status, _, body = f.http(f"/api/runs/{rid}/log{query}")
    return status, json.loads(body)


def test_log_refresh(job):
    """D11–D12. Follow replacement and append independently of the progress reader and ignore path selectors."""
    f, path = job
    other = f.tmp("other")
    other.write_text("wrong")
    assert get_log(f) == (200, {"text": "", "truncated": False})
    path.write_text("alpha\nBeta\n")
    assert get_log(f, query=f"?path={other}") == (
        200,
        {"text": "alpha\nBeta\n", "truncated": False},
    )
    append(path, "C\n")
    assert get_log(f) == (200, {"text": "alpha\nBeta\nC\n", "truncated": False})
    other.write_text("D\n")
    other.replace(path)
    assert get_log(f) == (200, {"text": "D\n", "truncated": False})
    append(path, progress_line(done=3))
    assert get_log(f)[1]["text"] == path.read_text()
    runs.poll_runs(f._server)
    assert f.call_tool("a", "runs")[0]["progress"]["done"] == 3


@pytest.mark.parametrize("prefix", [b"", b"y"])
def test_log_window(job, prefix):
    """D12. Bound the raw tail in bytes and replace invalid UTF-8."""
    f, path = job
    path.write_bytes(prefix + b"x" * 65536)
    assert get_log(f) == (200, {"text": "x" * 65536, "truncated": bool(prefix)})
    path.write_bytes(b"\xff")
    assert get_log(f) == (200, {"text": "\ufffd", "truncated": False})


@pytest.mark.parametrize("kind", ["missing", "directory", "fifo", "unreadable"])
def test_unavailable_log(job, kind):
    """D12. Refuse unavailable and nonregular logs."""
    f, path = job
    path.unlink()
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "unreadable":
        path.touch(mode=0)
    assert get_log(f) == (409, {"detail": "log unavailable"})


def test_retention_and_untracking(inproc):
    """D2, D5, D12, D15. Board history spans owners while removed or expired jobs cannot be fetched or stopped."""
    f = inproc
    f.start_server()
    a, b = f.add_session("a"), f.add_session("b")
    history(
        f,
        "runs",
        [
            (a, "ended", stamp(90000), stamp(86401)),
            (a, "ended", stamp(50), stamp(20)),
            (a, "running", stamp(10), None),
            (b, "running", stamp(1), None),
        ],
    )
    assert {r["id"] for r in f.get_json("/api/runs")} == {"r2", "r3", "r4"}
    assert [r["id"] for r in f.get_json("/api/sessions/a/doing")["runs"]] == ["r3"]
    assert [r["id"] for r in f.board()["sessions"]["a"]["runs"]] == ["r3"]
    cards = {card["name"]: card for card in f.get_json("/api/starred")["cards"]}
    assert [r["id"] for r in cards["a"]["runs"]] == ["r3"]
    assert [r["id"] for r in f.call_tool("a", "runs", all=True)] == ["r3", "r2"]
    assert asyncio.run(tool_ops.answer_tool(f._server, "a", {"tool": "untrack_run", "args": {"id": "r3"}}))[0] == 0
    for full in [True, False]:
        assert [r["id"] for r in f.call_tool("a", "runs", all=full)] == ["r2"]
    for rid in ["r1", "r3", "r999"]:
        expected = (404, {"detail": "run not found"})
        assert get_log(f, rid) == expected
        assert (
            post(
                f,
                f"/api/runs/{rid}/stop",
                {"started_ts": stamp(10), "pid": 123, "pid_start": 4},
            )
            == expected
        )


@needs_screen
@pytest.mark.parametrize("with_pid", [False, True])
def test_finished_beats_traceback(shared_runs, with_pid):
    """D6, D8. Defer a live PID, preserve counts and send one clean local notice per surface."""
    f = shared_runs
    name, client = f._shared_w1
    proc = _spawn_waiter(f) if with_pid else None
    path = f.tmp(f"{name}.log")
    path.touch()
    rid = client.call("track_run", name="import", log=str(path), pid=proc.pid if proc else None)["id"]
    append(
        path,
        progress_line(done=3, total=5, unit="files"),
        "Traceback (most recent call last):\n",
        "RuntimeError: recovered\n",
        progress_line(finished=True, summary={"ok": 3}),
    )
    if proc:
        live = wait_run(f, rid, lambda r: (r["progress"] or {}).get("finished"))
        assert live["state"] == "running"
        assert user_run_alerts(f, rid) == []
        proc.stdin.close()
        proc.wait(5)
    row = wait_run(f, rid, lambda r: r["state"] in {"ended", "failed"})
    assert (row["state"], row["outcome"], row["summary"]) == (
        "ended",
        "finished",
        {"ok": 3},
    )
    assert [row["progress"][k] for k in ("done", "total", "unit")] == [3, 5, "files"]
    [board] = user_run_alerts(f, rid)
    [notice] = wait_for(lambda: alert_lines(f, f"flotilla_{name}", "run"), 10)
    for text in [board["text"], notice]:
        assert "ended" in text and "Traceback" not in text and "recovered" not in text
    assert board["data"]["telegram_eligible"] is False


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("", ("failed", "traceback in log")),
        ("FLOTILLA_PROGRESS {bad json}\n", ("failed", "traceback in log")),
        ("ordinary\n" * 20, ("ended", "process exited")),
        (progress_line(failed=True) + progress_line(finished=True), ("failed", None)),
        (progress_line(finished=True, failed=True), ("failed", None)),
    ],
)
def test_pid_exit_raw_tail(inproc, suffix, expected):
    """D7. Use the last 20 raw lines and give explicit failure highest priority."""
    f = inproc
    f.start_server()
    f.add_session("a")
    proc = _spawn_waiter(f)
    path = f.tmp("job.log")
    path.touch()
    f.call_tool("a", "track_run", name="job", log=str(path), pid=proc.pid, stall_minutes=15)
    append(
        path,
        progress_line(done=3),
        "Traceback (most recent call last):\nRuntimeError: failed\n" if expected[1] else "",
        suffix,
    )
    proc.stdin.close()
    proc.wait(5)
    runs.poll_runs(f._server)
    [row] = f.call_tool("a", "runs", all=True)
    assert row["state"] == expected[0]
    if expected[1]:
        assert row["outcome"] == expected[1]


def notify_count(server, alert, mode="linked"):
    """Count outgoing messages at the Telegram queue boundary."""
    bot = Telegram(server)
    if mode != "unlinked":
        bot.state["linked"] = {"chat_id": 404}
    if mode == "muted":
        bot.mute(stamp(-3600))
    if mode == "disabled":
        bot.set_kinds({"run": False})
    bot.notify(alert)
    return sum(item["method"] == "sendMessage" and item["params"]["chat_id"] == 404 for item in bot.queue)


@pytest.mark.parametrize("state", ["stalled", "ended", "failed"])
@pytest.mark.parametrize("age", [1199, 1200, 1201])
def test_telegram_age(inproc, state, age):
    """D8, D10. Evaluate legacy registrations at alert creation and keep local alerts at all ages."""
    f = inproc
    f.start_server()
    a = f.add_session("a")
    server = f._server
    started = stamp(age)
    history(f, "runs", [(a, "running", started, None)])
    server.log.append(
        {
            "type": "run_state",
            "id": "r1",
            "state": "running",
            "progress": {"done": 1},
            "ts": started,
            "last_line_ts": started,
            "last_progress_ts": started,
            "ended_ts": None,
            "outcome": None,
            "pause_reason": None,
            "summary": None,
            "last_lines": "",
        }
    )
    if state != "stalled":
        proc = _spawn_waiter(f)
        server.log.append(
            {
                "type": "run_track",
                "id": "r1",
                "name": "job1",
                "log": str(f.tmp("r1")),
                "session": a,
                "ts": started,
                "pid": proc.pid,
                "stall_minutes": 60,
            }
        )
        append(
            f.tmp("r1"),
            progress_line(**{"finished" if state == "ended" else "failed": True}),
        )
        proc.stdin.close()
        proc.wait(5)
    runs.poll_runs(server)
    [alert] = [e for e in server.log.events if e["type"] == "user_alert"]
    assert alert["data"]["state"] == state
    assert notify_count(server, alert) == int(age >= 1200)
    assert alert["data"].get("telegram_eligible") is (age >= 1200)
    if age < 1200:
        assert notify_count(server, {**alert, "ts": stamp(2400)}) == 0


def threshold_process(value, script):
    """Set the threshold before the child interpreter imports Flotilla's timing constants."""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(map(str, (REPO, REPO / "tests"))),
            "FLOTILLA_RUN_TELEGRAM_MIN_SECONDS": value,
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize(("age", "opt_in", "expected"), [(1, False, 0), (2, False, 1), (1, True, 1)])
def test_telegram_override(age, opt_in, expected):
    """D9. Apply the configured threshold and preserve explicit opt-in through replay and chat preferences."""
    result = threshold_process(
        "2", f"from test_tracked_runs_ux import check_override; check_override({age}, {opt_in}, {expected})"
    )
    assert result.returncode == 0, result.stderr


def check_override(age, opt_in, expected):
    """Exercise a fresh server and clean up its disposable home in the child process."""
    f = InprocFlotilla()
    try:
        check_replayed_alert(f, age, opt_in, expected)
    finally:
        f.cleanup()


def check_replayed_alert(f, age, opt_in, expected):
    """Check delivery at the specified age after replaying the registration."""
    f.start_server()
    a = f.add_session("a")
    path = f.tmp("short")
    path.touch()
    proc = _spawn_waiter(f)
    f._server.log.append(
        {
            "type": "run_track",
            "id": "r1",
            "name": "short",
            "log": str(path),
            "session": a,
            "ts": stamp(age),
            "pid": proc.pid,
            "stall_minutes": 15,
            "telegram": opt_in,
        }
    )
    f.stop_server()
    f.start_server()
    server = f._server
    append(path, progress_line(finished=True))
    proc.stdin.close()
    proc.wait(5)
    runs.poll_runs(server)
    [alert] = [e for e in server.log.events if e["type"] == "user_alert"]
    assert notify_count(server, alert) == expected
    assert alert["data"].get("telegram_eligible") is bool(expected)
    for mode in ("muted", "disabled", "unlinked"):
        assert notify_count(server, alert, mode) == 0


def test_registration_resets_telegram(job):
    """D10. Preserve prior alert eligibility across same-name registration and old alert replay."""
    f, path = job
    for extra in [{"telegram": True}, {}]:
        proc = _spawn_waiter(f)
        assert f.call_tool(
            "a",
            "track_run",
            name="job",
            log=str(path),
            pid=proc.pid,
            stall_minutes=15,
            **extra,
        ) == {"id": "r1"}
        if extra:
            registration = f._server.log.events[-1]
            f._server.log.append({**registration, "ts": stamp(2400)})
        append(path, progress_line(finished=True))
        proc.stdin.close()
        proc.wait(5)
        f.stop_server()
        f.start_server()
        server = f._server
        runs.poll_runs(server)
    first, second = [e for e in server.log.events if e["type"] == "user_alert"]
    old = {
        **second,
        "data": {k: v for k, v in second["data"].items() if k != "telegram_eligible"},
    }
    assert [notify_count(server, alert) for alert in (first, second, old)] == [1, 0, 1]


def test_telegram_type(job):
    """D9. Reject a nonboolean Telegram switch without registering a job."""
    f, path = job
    args = {"name": "bad", "log": str(path), "pid": None, "stall_minutes": 15, "telegram": 1}
    assert asyncio.run(tool_ops.answer_tool(f._server, "a", {"tool": "track_run", "args": args})) == (
        2,
        "telegram must be a boolean",
    )


@pytest.mark.parametrize("value", ["0", "bogus"])
def test_telegram_threshold_validation(value):
    """D9. Reject invalid minimum durations with timing.seconds diagnostics."""
    key = "FLOTILLA_RUN_TELEGRAM_MIN_SECONDS"
    result = threshold_process(value, "import flotilla.telemetry.runs")
    assert result.returncode != 0
    assert result.stderr.splitlines()[-1] == f"ValueError: {key} must be a positive number of seconds, not {value!r}"


def test_stop_ineligible(job):
    """D15. Refuse PID-less, legacy and ended registrations and malformed confirmations."""
    f, path = job
    body = {"started_ts": stamp(10), "pid": 123, "pid_start": 4}
    url = "/api/runs/r1/stop"
    assert post(f, url, {})[0] == 422
    refused = (409, {"detail": "run is not stoppable"})
    assert post(f, url, body) == refused
    proc = _spawn_waiter(f)
    server = f._server
    a = server.log.board["runs"]["r1"]["session"]
    server.log.append(
        {
            "type": "run_track",
            "id": "r1",
            "name": "job",
            "log": str(path),
            "session": a,
            "pid": proc.pid,
            "stall_minutes": 15,
        }
    )
    row = find_run(f, "r1")
    assert row["pid_start"] is None
    body.update(pid=proc.pid, pid_start=proc_start(proc.pid), started_ts=row["started_ts"])
    assert post(f, url, body) == refused
    server.log.append(
        {
            "type": "run_track",
            "id": "r1",
            "name": "job",
            "log": str(path),
            "session": a,
            "pid": proc.pid,
            "pid_start": body["pid_start"],
            "stall_minutes": 15,
        }
    )
    body.update(started_ts=find_run(f, "r1")["started_ts"])
    server.log.append(
        {
            "type": "run_state",
            "id": "r1",
            "state": "ended",
            "ended_ts": stamp(0),
            "progress": None,
            "last_line_ts": None,
            "last_progress_ts": None,
            "outcome": "finished",
            "summary": None,
            "pause_reason": None,
            "last_lines": "",
        }
    )
    assert post(f, url, body) == refused
    assert proc.poll() is None


def test_reused_pid(job):
    """D15. Refuse even a matching confirmation when the PID's live start ticks have changed."""
    f, path = job
    server = f._server
    owner = server.log.board["runs"]["r1"]["session"]
    proc = spawn(f, ["sleep", "600"], sid=owner, name="a")
    ticks = proc_start(proc.pid) - 1
    server.log.append(
        {
            "type": "run_track",
            "id": "r1",
            "name": "job",
            "log": str(path),
            "session": owner,
            "pid": proc.pid,
            "pid_start": ticks,
            "stall_minutes": 15,
        }
    )
    body = {"pid": proc.pid, "pid_start": ticks, "started_ts": find_run(f, "r1")["started_ts"]}
    assert post(f, "/api/runs/r1/stop", body)[0] == 409
    assert proc.poll() is None and process_stops(f) == []


@needs_screen
@pytest.mark.parametrize("outcome", ["terminated", "killed"])
def test_stop_job(mc, outcome):
    """D14–D15. Bind confirmation to a registration and reuse process notices and escalation."""
    start(mc, FLOTILLA_PROCESS_KILL_SECONDS="1")
    name, _, client = mcp_session(mc)
    ready = mc.tmp("ready")
    ignore = "signal.signal(signal.SIGTERM, signal.SIG_IGN)" if outcome == "killed" else "pass"
    script = f"import signal,time,pathlib; {ignore}; pathlib.Path({str(ready)!r}).touch(); time.sleep(600)"
    proc = spawn(mc, [sys.executable, "-c", script], sid=stable_id(mc, name), name=name)
    assert wait_for(ready.exists, 5)
    args = {"name": "job", "log": str(mc.tmp("job.log")), "pid": proc.pid}
    rid = client.call("track_run", **args)["id"]
    url = f"/api/runs/{rid}/stop"
    row = find_run(mc, rid)
    assert row.get("pid_start") == proc_start(proc.pid)
    body = {k: row[k] for k in ("started_ts", "pid", "pid_start")}
    assert client.call("track_run", **args)["id"] == rid
    refused = (409, {"detail": "run is not stoppable"})
    assert post(mc, url, body) == refused
    body.update(started_ts=find_run(mc, rid)["started_ts"])
    assert post(mc, url, {**body, "pid_start": body["pid_start"] + 1}) == refused
    assert proc.poll() is None and process_stops(mc) == []
    assert post(mc, url, body, timeout=20) == (
        200,
        {"id": "p1", "outcome": outcome, "pids": [proc.pid]},
    )
    assert proc.wait(5) == (-signal.SIGKILL if outcome == "killed" else -signal.SIGTERM)
    [event] = process_stops(mc)
    assert (event["pid"], event["outcome"]) == (proc.pid, outcome)
    [message] = wait_notices(mc, f"flotilla_{name}", 1)
    assert str(proc.pid) in message
    wait_run(mc, rid, lambda r: r["state"] == "ended")


@needs_screen
def test_stop_foreign_and_protected(mc):
    """D15. A registration confers no authority over another session or protected machinery."""
    start(mc)
    _, fake, client = mcp_session(mc)
    b, _, _ = mcp_session(mc)
    foreign = spawn(mc, ["sleep", "600"], sid=stable_id(mc, b), name=b)
    for pid in (foreign.pid, fake["pid"]):
        rid = client.call("track_run", name=f"job{pid}", log=str(mc.tmp(str(pid))), pid=pid)["id"]
        row = find_run(mc, rid)
        body = {"started_ts": row["started_ts"], "pid": pid, "pid_start": proc_start(pid)}
        status, response = post(mc, f"/api/runs/{rid}/stop", body)
        assert status == 409, response
        assert proc_alive(pid) and process_stops(mc) == []


def test_tool_discovery():
    """D17. Advertise the optional list controls and explicit Telegram switch."""
    for name, keys in [
        ("runs", {"all", "limit"}),
        ("delegates", {"all", "limit"}),
        ("track_run", {"telegram"}),
    ]:
        schema = tools.tool(name).schema
        assert keys <= set(schema["properties"])
        assert keys.isdisjoint(schema.get("required", []))
    text = (REPO / "prompts/contract-mcp.md").read_text()
    for word in ("all", "limit", "telegram"):
        assert word in text
    assert "FLOTILLA_RUN_TELEGRAM_MIN_SECONDS" in (REPO / "docs/api.md").read_text()
