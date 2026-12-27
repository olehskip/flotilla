"""Tests for specs/tracked-runs.md D1-D10 and specs/tracked-runs-fixes.md F1-F10 (F11 is a page change)."""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

import pytest
from _telemetry_fixtures import append, progress_line, track_run
from conftest import REPO, _process_start, needs_screen, quiet, wait_for
from ctl_fixtures import events_of, make_ctl_flotilla, now_ts, post, start, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import alert_lines, connect, mcp_session, refusal, stable_id
from night_helpers import seed_events
from telegram_fixtures import CHAT, TOKEN, FakeTelegram
from test_telegram import link

import flotilla.telemetry.runs as runs_mod
from flotilla.safety import telegram as telegram_mod

pytestmark = needs_screen

TG_WAIT = 30
RUN_WAIT = 15


def run_items(flotilla):
    return flotilla.get_json("/api/runs")


def find_run(flotilla, rid):
    for item in run_items(flotilla):
        if item.get("id") == rid:
            return item
    return None


def wait_run(flotilla, rid, predicate, timeout=RUN_WAIT):
    last = None

    def ok():
        nonlocal last
        last = find_run(flotilla, rid)
        return last is not None and predicate(last)

    wait_for(ok, timeout, 0.03)
    return last


def user_run_alerts(flotilla, rid=None):
    return [
        e
        for e in events_of(flotilla, "user_alert")
        if e.get("kind") == "run" and (rid is None or (e.get("data") or {}).get("run_id") == rid)
    ]


def lines_list(value):
    if isinstance(value, str):
        return value.splitlines()
    if isinstance(value, list):
        return value
    return []


def clean_lines(value):
    return [ln.rstrip("\r\n") for ln in lines_list(value)]


def run_states(flotilla, rid):
    return [e for e in events_of(flotilla, "run_state") if e.get("id") == rid]


def epoch(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def find_tg_kinds(obj):
    if isinstance(obj, dict):
        if {"question", "long_tool", "usage", "messages"} <= set(obj):
            return obj
        for v in obj.values():
            found = find_tg_kinds(v)
            if found is not None:
                return found
    return None


@pytest.fixture
def tg(mc):
    """The mc flotilla plus a fake Telegram Bot API server."""
    fake = FakeTelegram()
    mc.telegram = fake
    yield mc
    fake.close()


@pytest.fixture(scope="module")
def _shared_runs_base():
    mc = make_ctl_flotilla()
    try:
        start(mc)
        yield mc
    finally:
        mc.cleanup()


@pytest.fixture
def shared_runs(_shared_runs_base):
    """Share serve but isolate each case's SDK inbox and run ownership (D6)."""
    mc = _shared_runs_base
    name, fake, client = mcp_session(mc)
    pid = fake["pid"]
    started = _process_start(pid)
    mc._shared_w1 = (name, client)
    try:
        assert client.call("runs") == []
        assert alert_lines(mc, f"flotilla_{name}", "run") == []
        yield mc
    finally:
        try:
            for r in client.call("runs"):
                if r.get("state") in ("running", "paused", "stalled"):
                    client.call("untrack_run", id=r["id"])
        finally:
            for p in mc.procs:
                if p.poll() is None:
                    p.kill()
                    p.wait(5)
            mc.procs.clear()
            assert post(mc, f"/api/sessions/{name}/stop", timeout=90)[0] == 200
            assert mc.wait_session(name, {"running": False}, timeout=20)
            assert wait_for(lambda: mc.runner_pid(name) is None, 10, 0.05)
            assert post(mc, f"/api/sessions/{name}/forget")[0] == 200
            # Keep only live test-owned PIDs in the module cleanup list.
            assert started is not None
            assert wait_for(lambda: _process_start(pid) != started, 5, 0.05)
            mc.started_pids.remove(pid)


def start_tg(flotilla, **extra):
    env = {
        "FLOTILLA_TELEGRAM_API": flotilla.telegram.url,
        "FLOTILLA_TELEGRAM_TOKEN": TOKEN,
        "FLOTILLA_TELEGRAM_CHAT_ID": str(CHAT),
    }
    env.update(extra)
    start(flotilla, **env)


def _spawn_waiter(flotilla):
    return flotilla.popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def wait_state(mc, rid, state):
    """Wait for an exact API run state."""
    return wait_run(mc, rid, lambda r: r.get("state") == state)


def wait_done(mc, rid, value):
    """Wait for an exact reported progress count."""
    return wait_run(mc, rid, lambda r: (r.get("progress") or {}).get("done") == value)


def single_user_alert(mc, rid):
    """Wait for the run alert, then verify its uniqueness."""
    assert wait_for(lambda: user_run_alerts(mc, rid), RUN_WAIT, 0.2)
    [alert] = user_run_alerts(mc, rid)
    return alert


class TrackedJob:
    """Register a fresh run in the shared session and record its starting inbox position."""

    def __init__(self, mc, suffix, *, with_pid=False, capture_alerts=True, **options):
        self.mc = mc
        self.owner, self.client = mc._shared_w1
        self.screen = f"flotilla_{self.owner}"
        self.log = empty_log(mc, f"{mc.name()}_{suffix}.log")
        if with_pid:
            self.proc = _spawn_waiter(mc)
            options["pid"] = self.proc.pid
        if capture_alerts:
            self.previous = len(alert_lines(mc, self.screen, "run"))
        self.name = mc.name()
        self.id = track_run(self.client, self.name, self.log, **options)

    def notices(self):
        """Read all new session run alerts since registration."""
        return alert_lines(self.mc, self.screen, "run")[self.previous :]

    def single_notice(self):
        """Require one new run notice in the session inbox."""
        assert wait_for(self.notices, RUN_WAIT, 0.2)
        [text] = self.notices()
        return text


def named_session_alert(mc, screen, name):
    """Require exactly one notice for a named run."""

    def matching():
        return [line for line in alert_lines(mc, screen, "run") if name in line]

    assert wait_for(matching, RUN_WAIT, 0.2)
    [text] = matching()
    return text


def finish_waiter(proc):
    """Let the test process exit normally and reap it."""
    proc.stdin.close()
    proc.wait(5)


def empty_log(mc, filename):
    """Create an empty log before registering the run."""
    log = mc.tmp(filename)
    log.write_text("")
    return log


# ---- D2: parse_progress_line


def normalized_progress(done, **fields):
    """Describe the exact defaults for all omitted progress fields."""
    return (
        dict(
            done=done,
            total=None,
            unit=None,
            rate=None,
            eta=None,
            eta_seconds=None,
            note=None,
            paused=False,
            pause_reason=None,
            finished=False,
            failed=False,
            summary=None,
        )
        | fields
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            '{"done": 683, "total": 4000, "unit": "ranges", "rate": "92k docs/s", "eta": "15 h", "note": "32 workers"}\r\n',
            normalized_progress(683, total=4000, unit="ranges", rate="92k docs/s", eta="15 h", note="32 workers"),
        ),
        ('{"done": 0}\n', normalized_progress(0)),
        ('{"done": 12.5, "total": null, "finished": true}', normalized_progress(12.5, finished=True)),
        ('{"done": 5, "failed": true}', normalized_progress(5, failed=True)),
    ],
    ids=["full-crlf", "minimal", "finished", "failed"],
)
def test_parse_progress_line_normalizes_fields(line, expected):
    """D2: parse all supplied fields, strip CRLF, and normalize missing fields and terminal flags."""
    assert runs_mod.parse_progress_line("FLOTILLA_PROGRESS " + line) == expected


def test_parse_progress_line_eta_seconds_paused_and_summary():
    """D2: parse_progress_line normalizes eta_seconds, paused/pause_reason, and dict summary."""
    parsed = runs_mod.parse_progress_line(
        'FLOTILLA_PROGRESS {"done": 50, "total": 100, "eta_seconds": 54000, '
        '"paused": true, "pause_reason": "rate limit", '
        '"finished": true, "summary": {"written": 4000, "skipped": 2}}\n'
    )
    assert parsed == normalized_progress(
        50,
        total=100,
        eta_seconds=54000,
        paused=True,
        pause_reason="rate limit",
        finished=True,
        summary={"written": 4000, "skipped": 2},
    )
    assert runs_mod.parse_progress_line('FLOTILLA_PROGRESS {"done": 1, "eta_seconds": 0}')["eta_seconds"] == 0
    assert runs_mod.parse_progress_line('FLOTILLA_PROGRESS {"done": 1, "eta_seconds": 12.5}')["eta_seconds"] == 12.5

    for bad_eta in (-1, -0.5, True, False, "10", None, "NaN", "Infinity", "-Infinity"):
        if bad_eta in ("NaN", "Infinity", "-Infinity"):
            line = f'FLOTILLA_PROGRESS {{"done": 1, "eta_seconds": {bad_eta}}}'
        else:
            line = f'FLOTILLA_PROGRESS {{"done": 1, "eta_seconds": {json.dumps(bad_eta)}}}'
        assert runs_mod.parse_progress_line(line)["eta_seconds"] is None, bad_eta

    for bad_reason in (123, None, ["a"], {"a": 1}):
        line = f'FLOTILLA_PROGRESS {{"done": 1, "paused": true, "pause_reason": {json.dumps(bad_reason)}}}'
        got = runs_mod.parse_progress_line(line)
        assert got["paused"] is True and got["pause_reason"] is None, bad_reason

    for bad_summary in ([1, 2], "ok", 42, True, None):
        line = f'FLOTILLA_PROGRESS {{"done": 1, "summary": {json.dumps(bad_summary)}}}'
        assert runs_mod.parse_progress_line(line)["summary"] is None, bad_summary


@pytest.mark.parametrize(
    "line",
    [
        "",
        "plain log line",
        '{"done": 1}',
        'INFO FLOTILLA_PROGRESS {"done": 1}',
        'FLOTILLA_PROGRESS{"done": 1}',
        ' FLOTILLA_PROGRESS {"done": 1}',
        "FLOTILLA_PROGRESS {not json}",
        "FLOTILLA_PROGRESS [1, 2]",
        "FLOTILLA_PROGRESS 42",
        'FLOTILLA_PROGRESS "ok"',
        "FLOTILLA_PROGRESS null",
        'FLOTILLA_PROGRESS {"total": 10}',
        'FLOTILLA_PROGRESS {"done": true}',
        'FLOTILLA_PROGRESS {"done": false}',
        'FLOTILLA_PROGRESS {"done": "10"}',
        'FLOTILLA_PROGRESS {"done": null}',
        'FLOTILLA_PROGRESS {"done": NaN}',
        'FLOTILLA_PROGRESS {"done": Infinity}',
        'FLOTILLA_PROGRESS {"done": -Infinity}',
    ],
)
def test_parse_progress_line_rejects_invalid_lines(line):
    """D2: parse_progress_line returns None for invalid prefix, malformed/non-dict JSON, or invalid done."""
    assert runs_mod.parse_progress_line(line) is None


# ---- D1: track_run


def _track(inproc_f, sess, *, name, log, pid=None, stall_minutes=runs_mod.DEFAULT_STALL_MINUTES):
    return inproc_f.call_tool(sess, "track_run", name=name, log=log, pid=pid, stall_minutes=stall_minutes)


def _track_err(inproc_f, sess, **kw):
    try:
        _track(inproc_f, sess, **kw)
    except RuntimeError as exc:
        return str(exc)
    raise AssertionError(f"track_run({kw}) succeeded, expected refusal")


def test_track_run_registers_returns_id_and_logs_event(inproc):
    """D1: track_run registers a run with r<n> id and logs run_track with stable session id."""
    from flotilla.coordination.tools import tools_for

    inproc.start_server()
    sid = inproc.add_session("w1")
    assert {"track_run", "untrack_run", "runs"} <= {t.name for t in tools_for("worker")}
    log1 = inproc.tmp("run1.log")
    log2 = inproc.tmp("run2.log")
    log1.write_text("")
    log2.write_text("")

    assert _track(inproc, "w1", name="backfill", log=str(log1)) == {"id": "r1"}
    assert _track(inproc, "w1", name="index", log=str(log2), pid=os.getpid(), stall_minutes=5) == {"id": "r2"}

    logged = [strip_ts(e) for e in events_of(inproc, "run_track")]
    assert logged == [
        {
            "type": "run_track",
            "id": "r1",
            "session": sid,
            "name": "backfill",
            "log": str(log1),
            "pid": None,
            "pid_start": None,
            "telegram": False,
            "stall_minutes": 15,
        },
        {
            "type": "run_track",
            "id": "r2",
            "session": sid,
            "name": "index",
            "log": str(log2),
            "pid": os.getpid(),
            "pid_start": _process_start(os.getpid()),
            "telegram": False,
            "stall_minutes": 5,
        },
    ]


def test_track_run_rejects_empty_name_relative_path_and_no_pid_without_stall(inproc):
    """D1: track_run refuses empty name, relative log path, and pid=None with stall_minutes=None."""
    inproc.start_server()
    inproc.add_session("w1")
    existing = inproc.tmp("exists.log")
    existing.write_text("")

    for kw in (
        {"name": "", "log": str(existing)},
        {"name": "job", "log": "relative/run.log"},
        {"name": "job", "log": str(existing), "pid": None, "stall_minutes": None},
        {"name": "job", "log": str(existing), "stall_minutes": None},
    ):
        err = _track_err(inproc, "w1", **kw)
        assert err and "Tool 'track_run' not found" not in err, (kw, err)
    assert events_of(inproc, "run_track") == []


def test_track_run_before_log_exists_reads_from_byte_zero(mc):
    """D1/D2: track_run succeeds immediately before log exists and reads all lines from byte 0 once created."""
    start(mc)
    _, _, client = mcp_session(mc)
    delayed = mc.tmp("delayed.log")

    got = client.call("track_run", name="delayed", log=str(delayed))
    assert got == {"id": "r1"}
    assert [e["log"] for e in events_of(mc, "run_track")] == [str(delayed)]

    delayed.write_text('FLOTILLA_PROGRESS {"done": 1, "total": 10}\n')
    r1 = wait_done(mc, "r1", 1)
    assert r1["progress"]["done"] == 1

    append(delayed, 'FLOTILLA_PROGRESS {"done": 2, "total": 10}\n')
    r2 = wait_done(mc, "r1", 2)
    assert r2["progress"]["done"] == 2


# ---- D2: log tailing, malformed lines, plain lines, truncation/rotation


def test_log_following_starts_at_end_ignores_malformed_and_tracks_plain_lines(shared_runs):
    """D2: serve follows from end at registration, ignores malformed FLOTILLA_PROGRESS, and updates last_line_ts on plain lines."""
    mc = shared_runs
    _, client = mc._shared_w1
    log = mc.tmp(f"{mc.name()}_tail.log")
    log.write_text('FLOTILLA_PROGRESS {"done": 999, "total": 1000}\n')

    rid = track_run(client, mc.name(), log)
    quiet(4)
    initial = find_run(mc, rid)
    assert initial is not None and initial["progress"] is None, initial

    with log.open("a") as fh:
        fh.write(
            'FLOTILLA_PROGRESS {"done": 10, "total": 100, "unit": "batches", '
            '"rate": "5/s", "eta": "18s", "note": "ok"}\n'
        )
    r1 = wait_done(mc, rid, 10)
    assert r1["progress"] == normalized_progress(10, total=100, unit="batches", rate="5/s", eta="18s", note="ok"), r1
    prog_ts = r1["last_progress_ts"]
    line_ts = r1["last_line_ts"]
    assert prog_ts and line_ts

    append(log, "FLOTILLA_PROGRESS {broken json\n")
    quiet(4)
    r2 = find_run(mc, rid)
    assert r2["progress"]["done"] == 10 and r2["last_progress_ts"] == prog_ts, r2

    time.sleep(0.05)
    append(log, "plain status line without prefix\n")
    r3 = wait_run(mc, rid, lambda r: r.get("last_line_ts") != line_ts)
    assert r3["last_line_ts"] > line_ts, r3
    assert r3["last_progress_ts"] == prog_ts, r3
    assert r3["progress"]["done"] == 10, r3


def test_log_truncation_and_rotation_reset_to_start(shared_runs):
    """D2: truncating or rotating a tracked log resets reading to the new start of the file."""
    mc = shared_runs
    _, client = mc._shared_w1
    log = mc.tmp(f"{mc.name()}_rot.log")
    log.write_text("# initial padding\n" * 30)

    rid = track_run(client, mc.name(), log)
    with log.open("a") as fh:
        fh.write('FLOTILLA_PROGRESS {"done": 1, "total": 10}\n')
        fh.write("# trailing padding\n" * 30)
    r1 = wait_done(mc, rid, 1)
    assert r1["progress"]["done"] == 1

    # Truncate to a smaller file starting with a new progress line
    log.write_text('FLOTILLA_PROGRESS {"done": 2, "total": 10}\n')
    r2 = wait_done(mc, rid, 2)
    assert r2["progress"]["done"] == 2

    # Rotate by renaming the old log and writing a fresh one at the same path
    log.rename(mc.tmp("rot.log.1"))
    log.write_text('FLOTILLA_PROGRESS {"done": 3, "total": 10}\n')
    r3 = wait_done(mc, rid, 3)
    assert r3["progress"]["done"] == 3


# ---- D3, D4, D7, D8: APIs, tools, restart, rename


def test_board_doing_runs_api_and_replay_at(mc):
    """D3/D4: GET /api/board, /api/board?at=, /api/sessions/{n}/doing, and /api/runs show live and replayed runs."""
    start(mc)
    n, _, client = mcp_session(mc)
    t_before = now_ts()
    assert mc.board()["sessions"][n]["runs"] == []
    assert mc.get_json(f"/api/sessions/{n}/doing")["runs"] == []
    assert run_items(mc) == []

    log = empty_log(mc, "board.log")
    rid = track_run(client, "backfill", log)
    with log.open("a") as fh:
        fh.write(
            'FLOTILLA_PROGRESS {"done": 683, "total": 4000, "unit": "ranges", '
            '"rate": "92k docs/s", "eta": "15 h", "eta_seconds": 54000}\n'
        )

    b = mc.wait_board(
        lambda bd: any((r.get("progress") or {}).get("done") == 683 for r in bd["sessions"][n].get("runs", [])),
        timeout=RUN_WAIT,
    )
    board_runs = b["sessions"][n]["runs"]
    assert len(board_runs) == 1
    assert board_runs[0]["id"] == rid
    assert board_runs[0]["state"] == "running"
    assert board_runs[0]["pause_reason"] is None
    assert board_runs[0]["from_before_restart"] is False
    assert board_runs[0]["progress"]["done"] == 683
    assert board_runs[0]["progress"]["eta_seconds"] == 54000

    doing_runs = mc.get_json(f"/api/sessions/{n}/doing")["runs"]
    assert len(doing_runs) == 1 and doing_runs[0]["id"] == rid and doing_runs[0]["progress"]["done"] == 683
    assert doing_runs[0]["pause_reason"] is None

    all_runs = run_items(mc)
    assert len(all_runs) == 1
    item = all_runs[0]
    assert {
        "id",
        "session",
        "name",
        "log",
        "pid",
        "stall_minutes",
        "started_ts",
        "state",
        "progress",
        "pause_reason",
        "summary",
        "last_progress_ts",
        "last_line_ts",
        "ended_ts",
        "outcome",
        "last_lines",
        "from_before_restart",
    } <= set(item), item
    assert (item["id"], item["session"], item["name"], item["state"], item["ended_ts"]) == (
        rid,
        n,
        "backfill",
        "running",
        None,
    )
    assert item["pause_reason"] is None and item["summary"] is None

    assert item["last_progress_ts"] is not None, item


@pytest.mark.serial
def test_ended_runs_kept_in_api_runs_until_keep_seconds(mc):
    """D4: ended runs leave board/doing, stay in GET /api/runs for FLOTILLA_RUN_KEEP_SECONDS, then drop off."""
    start(mc, FLOTILLA_RUN_KEEP_SECONDS="0.6")
    n, _, client = mcp_session(mc)
    log = empty_log(mc, "keep.log")
    rid = track_run(client, "short", log)
    append(log, 'FLOTILLA_PROGRESS {"done": 10, "total": 10, "finished": true}\n')

    ended = wait_state(mc, rid, "ended")
    assert ended is not None and ended["state"] == "ended"
    assert mc.board()["sessions"][n]["runs"] == []
    assert mc.get_json(f"/api/sessions/{n}/doing")["runs"] == []
    assert [r["id"] for r in run_items(mc)] == [rid]

    assert wait_for(lambda: run_items(mc) == [], timeout=10.0, interval=0.05), run_items(mc)


def test_runs_tool_isolated_per_session_and_untrack_run(mc):
    """D7: runs() lists only the calling session's runs; untrack_run stops own run and refuses another session's run."""
    start(mc)
    a, _, ca = mcp_session(mc)
    b, _, cb = mcp_session(mc)
    log_a = mc.tmp("a.log")
    log_b = mc.tmp("b.log")
    log_a.write_text("")
    log_b.write_text("")

    ra = track_run(ca, "job_a", log_a)
    rb = track_run(cb, "job_b", log_b)

    runs_a = ca.call("runs", all=True)
    runs_b = cb.call("runs")
    assert [r["id"] for r in runs_a] == [ra]
    assert [r["id"] for r in runs_b] == [rb]
    assert {
        "id",
        "name",
        "log",
        "pid",
        "stall_minutes",
        "state",
        "progress",
        "pause_reason",
        "summary",
        "started_ts",
        "last_progress_ts",
        "last_line_ts",
        "ended_ts",
        "outcome",
        "from_before_restart",
    } <= set(runs_a[0]), runs_a[0]

    assert "untrack_run" in ca.tool_names()
    err_other = refusal(ca.call, "untrack_run", id=rb)
    err_missing = refusal(ca.call, "untrack_run", id="r999")
    assert err_other and "Tool 'untrack_run' not found" not in err_other, err_other
    assert err_missing and "Tool 'untrack_run' not found" not in err_missing, err_missing

    assert ca.call("untrack_run", id=ra) == {"id": ra, "untracked": True}
    assert [strip_ts(e) for e in events_of(mc, "run_untrack")] == [{"type": "run_untrack", "id": ra}]
    assert ca.call("runs") == []
    assert mc.board()["sessions"][a]["runs"] == []
    assert mc.get_json(f"/api/sessions/{a}/doing")["runs"] == []
    assert [r["id"] for r in run_items(mc)] == [rb]

    before_states = len(events_of(mc, "run_state"))
    append(log_a, 'FLOTILLA_PROGRESS {"done": 50}\n')
    quiet(4)
    assert [e for e in events_of(mc, "run_state")[before_states:] if e.get("id") == ra] == []
    assert [r["id"] for r in run_items(mc)] == [rb]


def test_serve_restart_keeps_following_with_from_before_restart(mc):
    """D8: serve restart keeps previous progress with from_before_restart=True until the next FLOTILLA_PROGRESS line."""
    start(mc)
    n, _, client = mcp_session(mc)
    log = empty_log(mc, "restart.log")
    rid = track_run(client, "backfill", log)
    append(log, 'FLOTILLA_PROGRESS {"done": 42, "total": 100}\n')
    wait_done(mc, rid, 42)

    assert mc.stop_server() == 0
    start(mc)
    mc.wait_session(n, {"running": True})

    b_run = mc.board()["sessions"][n]["runs"][0]
    d_run = mc.get_json(f"/api/sessions/{n}/doing")["runs"][0]
    api_run = find_run(mc, rid)
    mcp_run = connect(mc, n).call("runs", all=True)[0]
    for view in (b_run, d_run, api_run, mcp_run):
        assert (view["id"], view["progress"]["done"], view["from_before_restart"]) == (rid, 42, True), view

    append(log, 'FLOTILLA_PROGRESS {"done": 75, "total": 100}\n')
    updated = wait_done(mc, rid, 75)
    assert updated["from_before_restart"] is False, updated

    b_after = mc.board()["sessions"][n]["runs"][0]
    d_after = mc.get_json(f"/api/sessions/{n}/doing")["runs"][0]
    mcp_after = connect(mc, n).call("runs", all=True)[0]
    for view in (b_after, d_after, mcp_after):
        assert (view["progress"]["done"], view["from_before_restart"]) == (75, False), view


def test_session_rename_keeps_runs_under_new_name(mc):
    """D8/C4: session_rename keeps tracked runs under the new session name."""
    start(mc)
    old, _, client = mcp_session(mc)
    log = empty_log(mc, "rename.log")
    rid = track_run(client, "job", log)
    append(log, 'FLOTILLA_PROGRESS {"done": 5, "total": 10}\n')
    wait_done(mc, rid, 5)

    new = mc.name()
    assert post(mc, f"/api/sessions/{old}/rename", {"name": new})[0] == 200

    b = mc.board()
    assert old not in b["sessions"]
    assert [r["id"] for r in b["sessions"][new]["runs"]] == [rid]
    assert [r["id"] for r in mc.get_json(f"/api/sessions/{new}/doing")["runs"]] == [rid]
    assert find_run(mc, rid)["session"] == new
    assert [r["id"] for r in client.call("runs")] == [rid]
    assert [r["id"] for r in connect(mc, new, screen=f"flotilla_{old}").call("runs")] == [rid]


# ---- D5: stalled runs & Telegram


def test_telegram_run_kind_enabled_by_default(tg):
    """D5: telegram.KINDS and GET /api/telegram have 'run' enabled by default."""
    assert telegram_mod.KINDS.get("run") is True
    start_tg(tg)
    kinds = find_tg_kinds(tg.get_json("/api/telegram"))
    assert kinds is not None and kinds.get("run") is True, kinds


def test_stalled_run_alerts_user_telegram_and_session_then_resolves(tg):
    """Supergroup D11. D5: stall_minutes without a log line sets stalled, sends 1 user_alert, 1 Telegram message, 1 session alert; a new line resolves it."""
    start_tg(tg)
    link(tg)
    n, _, client = mcp_session(tg)
    log = tg.tmp("stall.log")
    log.write_text("")

    rid = track_run(client, "ingest", log, stall_minutes=0.015, telegram=True)
    append(log, 'FLOTILLA_PROGRESS {"done": 1, "total": 10}\n')
    wait_run(tg, rid, lambda r: (r.get("progress") or {}).get("done") == 1)

    stalled = wait_run(tg, rid, lambda r: r.get("state") == "stalled", timeout=RUN_WAIT)
    assert stalled is not None and stalled["state"] == "stalled"
    assert [r["state"] for r in tg.board()["sessions"][n]["runs"]] == ["stalled"]

    assert wait_for(lambda: user_run_alerts(tg, rid), RUN_WAIT, 0.03)
    uas = user_run_alerts(tg, rid)
    assert len(uas) == 1
    ua = uas[0]
    assert (ua["data"].get("run_id"), ua["data"].get("run_name"), ua["data"].get("state")) == (
        rid,
        "ingest",
        "stalled",
    ), ua
    assert n in ua["text"] and "ingest" in ua["text"], ua
    open_api_alerts = [a for a in tg.get_json("/api/user-alerts") if a["id"] == ua["id"]]
    assert len(open_api_alerts) == 1 and open_api_alerts[0]["resolved_ts"] is None, open_api_alerts

    assert wait_for(
        lambda: [c for c in tg.telegram.sent(CHAT) if "ingest" in c["params"].get("text", "")], TG_WAIT, 0.03
    )
    tg_msgs = [c for c in tg.telegram.sent(CHAT) if "ingest" in c["params"].get("text", "")]
    assert len(tg_msgs) == 1 and n in tg_msgs[0]["params"]["text"], tg_msgs
    assert tg_msgs[0]["params"]["message_thread_id"] == 303

    screen = f"flotilla_{n}"
    assert wait_for(lambda: alert_lines(tg, screen, "run"), RUN_WAIT, 0.03)
    sess_alerts = alert_lines(tg, screen, "run")
    assert len(sess_alerts) == 1 and "ingest" in sess_alerts[0], sess_alerts

    # No duplicate alerts across further polls while still stalled
    time.sleep(0.5)
    assert len(user_run_alerts(tg, rid)) == 1
    assert len([c for c in tg.telegram.sent(CHAT) if "ingest" in c["params"].get("text", "")]) == 1
    assert len(alert_lines(tg, screen, "run")) == 1

    # Appending a plain line returns state to running and resolves the user_alert
    append(log, "still alive\n")
    resumed = wait_run(tg, rid, lambda r: r.get("state") == "running", timeout=RUN_WAIT)
    assert resumed is not None and resumed["state"] == "running"
    assert wait_for(lambda: any(e.get("id") == ua["id"] for e in events_of(tg, "user_alert_resolved")), RUN_WAIT, 0.03)
    resolved_api = [a for a in tg.get_json("/api/user-alerts") if a["id"] == ua["id"]]
    assert len(resolved_api) == 1 and resolved_api[0]["resolved_ts"] is not None, resolved_api


def test_paused_progress_prevents_stall_keeps_paused_on_plain_lines_and_resumes(shared_runs):
    """D3/D5/D7: paused=true sets state='paused' with pause_reason, suppresses stalls, stays paused on plain lines, and resumes."""
    mc = shared_runs
    job = TrackedJob(mc, "pause", stall_minutes=0.015)
    append(job.log, 'FLOTILLA_PROGRESS {"done": 50, "total": 100, "paused": true, "pause_reason": "rate limit"}\n')

    paused = wait_state(mc, job.id, "paused")
    assert paused is not None and paused["pause_reason"] == "rate limit", paused
    b_run = next(r for r in mc.board()["sessions"][job.owner]["runs"] if r["id"] == job.id)
    d_run = next(r for r in mc.get_json(f"/api/sessions/{job.owner}/doing")["runs"] if r["id"] == job.id)
    t_run = next(r for r in job.client.call("runs", all=True) if r["id"] == job.id)
    assert b_run["state"] == "paused" and b_run["pause_reason"] == "rate limit"
    assert d_run["pause_reason"] == "rate limit"
    assert t_run["state"] == "paused" and t_run["pause_reason"] == "rate limit"

    # Wait past stall_minutes: paused runs must not raise stall alerts
    time.sleep(1.3)
    assert find_run(mc, job.id)["state"] == "paused"
    assert user_run_alerts(mc, job.id) == []
    assert job.notices() == []

    prev_line_ts = find_run(mc, job.id)["last_line_ts"]
    time.sleep(0.05)
    append(job.log, "waiting for quota reset\n")
    after_plain = wait_run(mc, job.id, lambda r: r.get("last_line_ts") != prev_line_ts)
    assert after_plain["last_line_ts"] > prev_line_ts, after_plain
    assert after_plain["state"] == "paused" and after_plain["pause_reason"] == "rate limit", after_plain

    append(job.log, 'FLOTILLA_PROGRESS {"done": 55, "total": 100}\n')
    resumed = wait_state(mc, job.id, "running")
    assert resumed["pause_reason"] is None and resumed["progress"]["done"] == 55, resumed


def test_stalled_run_recovers_into_paused_and_pid_exit_while_paused_ends(shared_runs):
    """D5/D6: a stalled run recovers into paused (resolving the stall alert), and pid exit while paused transitions to ended."""
    mc = shared_runs
    job = TrackedJob(mc, "stall_pause_end", with_pid=True, stall_minutes=0.04)
    append(job.log, progress_line(done=10, total=100))
    stalled = wait_state(mc, job.id, "stalled")
    assert stalled is not None and stalled["state"] == "stalled"
    ua_stall = single_user_alert(mc, job.id)
    assert ua_stall["data"].get("state") == "stalled", ua_stall

    append(job.log, 'FLOTILLA_PROGRESS {"done": 50, "total": 100, "paused": true, "pause_reason": "quota"}\n')
    paused = wait_state(mc, job.id, "paused")
    assert paused["pause_reason"] == "quota", paused
    assert wait_for(
        lambda: any(e.get("id") == ua_stall["id"] for e in events_of(mc, "user_alert_resolved")), RUN_WAIT, 0.2
    )

    finish_waiter(job.proc)

    ended = wait_state(mc, job.id, "ended")
    assert ended is not None and ended["state"] == "ended"
    assert not any(r["id"] == job.id for r in mc.board()["sessions"][job.owner]["runs"])
    assert not any(r["id"] == job.id for r in mc.get_json(f"/api/sessions/{job.owner}/doing")["runs"])
    assert wait_for(
        lambda: [a for a in user_run_alerts(mc, job.id) if a["data"].get("state") == "ended"], RUN_WAIT, 0.2
    )
    assert wait_for(lambda: any("ended" in ln for ln in job.notices()), RUN_WAIT, 0.2)


# ---- D1/D6/D8: same-name restarts


def test_same_name_restart_replaces_running_run_without_false_old_pid_alert(mc):
    """D1/D6: re-registering same name on same session keeps id, follows new log from end, ignores old pid exit, and alerts on new pid exit."""
    start(mc)
    a, _, ca = mcp_session(mc)
    _, _, cb = mcp_session(mc)
    screen_a = f"flotilla_{a}"
    proc1 = _spawn_waiter(mc)
    proc2 = _spawn_waiter(mc)
    log1 = mc.tmp("r1.log")
    log2 = mc.tmp("r2.log")
    log_other = mc.tmp("other_sess.log")
    log1.write_text("")
    log2.write_text('FLOTILLA_PROGRESS {"done": 999, "total": 1000}\n')
    log_other.write_text("")

    r1 = track_run(ca, "etl", log1, pid=proc1.pid)
    assert r1 == "r1"
    append(log1, 'FLOTILLA_PROGRESS {"done": 50, "total": 100}\n')
    wait_done(mc, r1, 50)

    # Different session with the same run name gets a distinct id
    rb = track_run(cb, "etl", log_other)
    assert rb == "r2"

    # Re-registering same name on session A reuses r1 without inflating id counter
    r1_again = track_run(ca, "etl", log2, pid=proc2.pid)
    assert r1_again == r1
    r_extra = track_run(ca, "second_job", log_other)
    assert r_extra == "r3"

    quiet(4)
    cur = find_run(mc, r1)
    assert (cur["log"], cur["pid"], cur["state"], cur["progress"]) == (str(log2), proc2.pid, "running", None), cur

    # Old replaced pid exiting must not fire ended/failed alerts
    proc1.stdin.close()
    proc1.wait(5)
    quiet(8)
    assert find_run(mc, r1)["state"] == "running"
    assert user_run_alerts(mc, r1) == []
    assert alert_lines(mc, screen_a, "run") == []

    append(log2, 'FLOTILLA_PROGRESS {"done": 1, "total": 10}\n')
    wait_done(mc, r1, 1)

    proc2.stdin.close()
    proc2.wait(5)
    ended = wait_state(mc, r1, "ended")
    assert ended is not None and ended["state"] == "ended"
    assert wait_for(lambda: user_run_alerts(mc, r1), RUN_WAIT, 0.2)
    assert len(user_run_alerts(mc, r1)) == 1
    assert wait_for(lambda: alert_lines(mc, screen_a, "run"), RUN_WAIT, 0.2)
    assert len(alert_lines(mc, screen_a, "run")) == 1


def test_same_name_restart_clears_stalled_paused_and_from_before_restart(mc):
    """D1/D6/D8: same-name replacement resolves open stalled alert, clears pause_reason, and clears from_before_restart."""
    start(mc)
    n, _, client = mcp_session(mc)
    log1 = mc.tmp("sp1.log")
    log2 = mc.tmp("sp2.log")
    log3 = mc.tmp("sp3.log")
    log1.write_text("")
    log2.write_text("")
    log3.write_text("")

    rid = track_run(client, "job", log1, stall_minutes=0.03)
    append(log1, progress_line(done=1, total=10))
    wait_state(mc, rid, "stalled")
    ua_stall = single_user_alert(mc, rid)

    assert track_run(client, "job", log2) == rid
    assert wait_for(
        lambda: any(e.get("id") == ua_stall["id"] for e in events_of(mc, "user_alert_resolved")), RUN_WAIT, 0.2
    )
    assert find_run(mc, rid)["state"] == "running"

    append(log2, 'FLOTILLA_PROGRESS {"done": 5, "total": 10, "paused": true, "pause_reason": "wait"}\n')
    wait_state(mc, rid, "paused")

    assert mc.stop_server() == 0
    start(mc)
    mc.wait_session(n, {"running": True})
    assert find_run(mc, rid)["from_before_restart"] is True
    assert find_run(mc, rid)["state"] == "paused"

    assert connect(mc, n).call("track_run", name="job", log=str(log3))["id"] == rid
    restarted = find_run(mc, rid)
    assert (restarted["state"], restarted["pause_reason"], restarted["from_before_restart"]) == (
        "running",
        None,
        False,
    ), restarted


def test_same_name_restart_reuses_recently_ended_run_id_and_alerts_again(shared_runs):
    """D1/D6: re-registering same name as a kept ended run reuses its id, resets state, and alerts again on second end."""
    mc = shared_runs
    n, client = mc._shared_w1
    screen = f"flotilla_{n}"
    log1 = mc.tmp(f"{mc.name()}_re_end1.log")
    log2 = mc.tmp(f"{mc.name()}_re_end2.log")
    log1.write_text("")
    log2.write_text("")
    rname = mc.name()
    prev_alerts = len(alert_lines(mc, screen, "run"))

    rid = track_run(client, rname, log1)
    append(log1, 'FLOTILLA_PROGRESS {"done": 10, "total": 10, "finished": true, "summary": {"rows": 10}}\n')
    wait_state(mc, rid, "ended")
    assert wait_for(lambda: user_run_alerts(mc, rid), RUN_WAIT, 0.2)
    assert wait_for(lambda: alert_lines(mc, screen, "run")[prev_alerts:], RUN_WAIT, 0.2)

    assert track_run(client, rname, log2) == rid
    reset = find_run(mc, rid)
    assert (reset["state"], reset["ended_ts"], reset["outcome"], reset["summary"], reset["progress"]) == (
        "running",
        None,
        None,
        None,
        None,
    ), reset

    append(log2, 'FLOTILLA_PROGRESS {"done": 20, "total": 20, "finished": true}\n')
    wait_state(mc, rid, "ended")
    assert wait_for(lambda: len(user_run_alerts(mc, rid)) == 2, RUN_WAIT, 0.2), user_run_alerts(mc, rid)
    assert wait_for(lambda: len(alert_lines(mc, screen, "run")[prev_alerts:]) == 2, RUN_WAIT, 0.2), alert_lines(
        mc, screen, "run"
    )[prev_alerts:]


# ---- D6: ended and failed runs


def test_pid_exit_clean_ends_run_keeps_last_20_lines_and_alerts_once(shared_runs):
    """D6/F6: clean pid exit marks run 'ended', keeps last 20 lines, and sends one user + session alert without log lines."""
    mc = shared_runs
    job = TrackedJob(mc, "pid_ok", with_pid=True)
    with job.log.open("a") as fh:
        fh.write(progress_line(done=1, total=25))
        for i in range(1, 26):
            fh.write(f"LINE_{i:02d}\n")
    wait_run(mc, job.id, lambda r: r.get("last_line_ts") is not None)

    finish_waiter(job.proc)

    ended = wait_state(mc, job.id, "ended")
    assert ended is not None and ended["state"] == "ended"
    assert ended["ended_ts"] is not None and ended["outcome"]
    assert not any(r["id"] == job.id for r in mc.board()["sessions"][job.owner]["runs"])
    assert not any(r["id"] == job.id for r in mc.get_json(f"/api/sessions/{job.owner}/doing")["runs"])

    kept = lines_list(ended["last_lines"])
    assert len(kept) == 20, kept
    assert "LINE_05" not in "\n".join(kept) and "LINE_06" in kept[0] and "LINE_25" in kept[-1], kept

    assert wait_for(lambda: user_run_alerts(mc, job.id), RUN_WAIT, 0.2)
    uas = user_run_alerts(mc, job.id)
    assert len(uas) == 1
    ua = uas[0]
    assert (ua["data"].get("run_id"), ua["data"].get("run_name"), ua["data"].get("state")) == (
        job.id,
        job.name,
        "ended",
    ), ua
    assert ua["data"].get("outcome"), ua
    assert job.name in ua["text"] and "LINE_" not in ua["text"], ua

    assert wait_for(lambda: job.notices(), RUN_WAIT, 0.2)
    sess_alerts = job.notices()
    assert len(sess_alerts) == 1 and job.name in sess_alerts[0] and "LINE_" not in sess_alerts[0], sess_alerts

    quiet(6)
    assert len(user_run_alerts(mc, job.id)) == 1
    assert len(job.notices()) == 1


def test_pid_exit_with_traceback_marks_run_failed(shared_runs):
    """D6: pid exit with a Python traceback in the last 20 lines sets state='failed' and alerts."""
    mc = shared_runs
    job = TrackedJob(mc, "pid_tb", with_pid=True)
    with job.log.open("a") as fh:
        fh.write(progress_line(done=1, total=10))
        fh.write("starting job\n")
        fh.write("Traceback (most recent call last):\n")
        fh.write('  File "job.py", line 12, in <module>\n')
        fh.write("RuntimeError: db down\n")
    wait_run(mc, job.id, lambda r: r.get("last_line_ts") is not None)

    finish_waiter(job.proc)

    failed = wait_state(mc, job.id, "failed")
    assert failed is not None and failed["state"] == "failed"

    ua = single_user_alert(mc, job.id)
    assert ua["data"].get("state") == "failed" and "RuntimeError: db down" in ua["text"], ua

    sa = job.single_notice()
    assert "failed" in sa.lower() and "RuntimeError: db down" in sa, sa


TRACEBACK = (
    "Traceback (most recent call last):\n",
    '  File "job.py", line 12, in <module>\n',
    "RuntimeError: retrying\n",
)


def test_traceback_older_than_last_20_lines_counting_progress_does_not_fail_run(shared_runs):
    """D6 (with F7): a traceback followed by 31 progress lines, the last one finished, then pid exit: 'ended', no failure alert."""
    mc = shared_runs
    job = TrackedJob(mc, "tb_then_progress", with_pid=True)
    append(job.log, "starting job\n", *TRACEBACK)
    append(job.log, *(progress_line(done=i, total=31) for i in range(1, 31)))
    append(job.log, progress_line(done=31, total=31, finished=True))
    wait_run(mc, job.id, lambda r: (r.get("progress") or {}).get("finished") is True or r.get("state") != "running")

    finish_waiter(job.proc)

    done = wait_run(mc, job.id, lambda r: r.get("state") in ("ended", "failed"), timeout=RUN_WAIT)
    assert done is not None and done["state"] == "ended", done
    assert "finish" in (done.get("outcome") or "").lower(), done
    assert "Traceback (most recent call last):" in clean_lines(done["last_lines"]), done["last_lines"]

    assert wait_for(lambda: user_run_alerts(mc, job.id), RUN_WAIT, 0.2)
    quiet(3)
    uas = user_run_alerts(mc, job.id)
    assert [ua["data"].get("state") for ua in uas] == ["ended"], uas
    assert "RuntimeError" not in uas[0]["text"], uas[0]["text"]

    assert wait_for(lambda: job.notices(), RUN_WAIT, 0.2)
    sas = job.notices()
    assert len(sas) == 1 and "failed" not in sas[0].lower() and "RuntimeError" not in sas[0], sas


def test_traceback_within_last_20_lines_counting_progress_fails_run(shared_runs):
    """D6: a traceback followed by 15 progress lines (within the last 20 lines, progress lines counted), then pid exit: 'failed'."""
    mc = shared_runs
    job = TrackedJob(mc, "tb_recent", with_pid=True, capture_alerts=False)
    append(job.log, "starting job\n", *TRACEBACK)
    append(job.log, *(progress_line(done=i, total=40) for i in range(1, 16)))
    wait_done(mc, job.id, 15)

    finish_waiter(job.proc)

    done = wait_run(mc, job.id, lambda r: r.get("state") in ("ended", "failed"), timeout=RUN_WAIT)
    assert done is not None and done["state"] == "failed", done
    ua = single_user_alert(mc, job.id)
    assert ua["data"].get("state") == "failed" and "RuntimeError: retrying" in ua["text"], ua


def test_pid_exit_with_failed_progress_line_marks_run_failed(shared_runs):
    """D6: pid exit with FLOTILLA_PROGRESS failed=true in last 20 lines sets state='failed'."""
    mc = shared_runs
    job = TrackedJob(mc, "pid_fail_json", with_pid=True, capture_alerts=False)
    append(job.log, 'FLOTILLA_PROGRESS {"done": 5, "total": 10, "failed": true}\n')
    wait_done(mc, job.id, 5)

    finish_waiter(job.proc)

    failed = wait_state(mc, job.id, "failed")
    assert failed is not None and failed["state"] == "failed"


def test_failed_last_lines_drop_whole_lines_from_start_within_2000_chars(shared_runs):
    """F7/F6: a failed run's last lines keep whole lines only; lines over the 2000-char budget are dropped from the start."""
    mc = shared_runs
    job = TrackedJob(mc, "long_tail")
    long_lines = [f"L{i}_" + ("x" * 397) for i in range(10)]  # 401 chars each: 4 fit in 2000, 5 do not
    with job.log.open("a") as fh:
        for i, line in enumerate(long_lines):
            fh.write(line + "\n")
            fh.write(f'FLOTILLA_PROGRESS {{"done": {i}, "total": 10}}\n')
        fh.write('FLOTILLA_PROGRESS {"done": 10, "total": 10, "failed": true}\n')

    failed = wait_state(mc, job.id, "failed")
    assert clean_lines(failed["last_lines"]) == long_lines[6:], failed["last_lines"]

    ua = single_user_alert(mc, job.id)
    assert clean_lines(ua["data"]["last_lines"]) == long_lines[6:], ua["data"]
    for line in long_lines[6:]:
        assert line in ua["text"], ua["text"]
    assert "L5_" not in ua["text"] and "FLOTILLA_PROGRESS" not in ua["text"], ua["text"]
    assert len(ua["text"]) <= 2250, len(ua["text"])

    sa = job.single_notice()
    for line in long_lines[6:]:
        assert line in sa, sa
    assert "L5_" not in sa and "FLOTILLA_PROGRESS" not in sa, sa
    assert len(sa) <= 2300, len(sa)


def test_no_pid_finished_and_failed_progress_lines_end_run(mc):
    """D6: without pid, FLOTILLA_PROGRESS finished=true ends as 'ended' and failed=true ends as 'failed'."""
    start(mc)
    n, _, client = mcp_session(mc)
    log1 = mc.tmp(f"{mc.name()}_nopid_ok.log")
    log2 = mc.tmp(f"{mc.name()}_nopid_fail.log")
    log1.write_text("")
    log2.write_text("")
    prev_ua = len(user_run_alerts(mc))
    prev_sa = len(alert_lines(mc, f"flotilla_{n}", "run"))

    r_ok = track_run(client, mc.name(), log1)
    r_fail = track_run(client, mc.name(), log2)

    append(log1, 'FLOTILLA_PROGRESS {"done": 100, "total": 100, "finished": true}\n')
    append(log2, 'FLOTILLA_PROGRESS {"done": 5, "failed": true}\n')

    assert wait_state(mc, r_ok, "ended")["state"] == "ended"
    assert wait_state(mc, r_fail, "failed")["state"] == "failed"

    assert wait_for(lambda: len(user_run_alerts(mc)[prev_ua:]) >= 2, RUN_WAIT, 0.2)
    got_ua = user_run_alerts(mc)[prev_ua:]
    assert [(a["data"]["run_id"], a["data"]["state"]) for a in got_ua] == [
        (r_ok, "ended"),
        (r_fail, "failed"),
    ] or sorted((a["data"]["run_id"], a["data"]["state"]) for a in got_ua) == sorted(
        [(r_ok, "ended"), (r_fail, "failed")]
    )

    def run_alerts_complete():
        joined = "\n".join(alert_lines(mc, f"flotilla_{n}", "run")[prev_sa:])
        return all(token in joined for token in (r_ok, r_fail, "ended", "failed"))

    assert wait_for(run_alerts_complete, RUN_WAIT, 0.2), alert_lines(mc, f"flotilla_{n}", "run")[prev_sa:]


def test_final_summary_preserved_in_runs_and_alerts_for_finished_and_pid_exit(shared_runs):
    """D4/D6/D7: final summary dict is preserved in runs() and /api/runs and shown compactly in user and session alerts."""
    mc = shared_runs
    n, client = mc._shared_w1
    screen = f"flotilla_{n}"

    summary = {"written": 4000, "skipped": 2}
    for with_pid, tokens in ((False, ("written", "4000", "skipped", "2")), (True, ("written", "4000"))):
        proc = _spawn_waiter(mc) if with_pid else None
        log = empty_log(mc, f"{mc.name()}_sum_{'pid' if with_pid else 'nopid'}.log")
        name = mc.name()
        rid = track_run(client, name, log, **({"pid": proc.pid} if with_pid else {}))
        append(log, progress_line(done=100, total=100, finished=True, summary=summary))
        if with_pid:
            wait_done(mc, rid, 100)
            finish_waiter(proc)
        ended = wait_state(mc, rid, "ended")
        assert ended["summary"] == summary, ended
        assert [r for r in client.call("runs", all=True) if r["id"] == rid][0]["summary"] == summary
        ua = single_user_alert(mc, rid)
        assert ua["data"].get("summary") == summary, ua
        for token in tokens:
            assert token in ua["text"], (token, ua["text"])
        session_text = named_session_alert(mc, screen, name)
        for token in tokens:
            assert token in session_text, (token, session_text)


def test_final_summary_with_large_tail_and_huge_summary_within_2000_chars(shared_runs):
    """D6/F6: summary + tail in ended alerts stay within the 2000-char detail cut while preserving compact summary."""
    mc = shared_runs
    n, client = mc._shared_w1
    screen = f"flotilla_{n}"

    proc = _spawn_waiter(mc)
    log1 = empty_log(mc, f"{mc.name()}_sum_bigtail.log")
    big_name = mc.name()
    r1 = track_run(client, big_name, log1, pid=proc.pid)
    with log1.open("a") as fh:
        for i in range(10):
            fh.write(f"L{i}_" + ("x" * 397) + "\n")
        fh.write(
            'FLOTILLA_PROGRESS {"done": 100, "total": 100, "finished": true, '
            '"summary": {"written": 4000, "skipped": 2}}\n'
        )
    wait_done(mc, r1, 100)
    finish_waiter(proc)

    ua1 = single_user_alert(mc, r1)
    assert ua1["data"].get("summary") == {"written": 4000, "skipped": 2}, ua1
    for tok in ("written", "4000", "skipped"):
        assert tok in ua1["text"], (tok, ua1["text"])
    assert "L9_" not in ua1["text"] and "FLOTILLA_PROGRESS" not in ua1["text"], ua1["text"]
    assert len(ua1["text"]) <= 2250, len(ua1["text"])

    sa1 = named_session_alert(mc, screen, big_name)
    for tok in ("written", "4000", "skipped"):
        assert tok in sa1, (tok, sa1)
    assert "L9_" not in sa1 and "FLOTILLA_PROGRESS" not in sa1, sa1
    assert len(sa1) <= 2300, len(sa1)

    log2 = empty_log(mc, f"{mc.name()}_sum_huge.log")
    huge_name = mc.name()
    r2 = track_run(client, huge_name, log2)
    huge = {"blob": "z" * 3000}
    with log2.open("a") as fh:
        fh.write("tail line 1\n")
        fh.write("FLOTILLA_PROGRESS " + json.dumps({"done": 1, "total": 1, "finished": True, "summary": huge}) + "\n")

    ended2 = wait_state(mc, r2, "ended")
    assert ended2["summary"] == huge
    ua2 = single_user_alert(mc, r2)
    assert ua2["data"].get("summary") == huge
    assert len(ua2["text"]) <= 2250, len(ua2["text"])
    sa2 = named_session_alert(mc, screen, huge_name)
    assert len(sa2) <= 2300, len(sa2)


# ---- D9: limits


def test_limit_20_active_runs_per_session(inproc):
    """D9: a session can have at most 20 active runs; replacing an active run keeps its slot; the 21st is refused until one is untracked."""
    inproc.start_server()
    inproc.add_session("w1")
    log = inproc.tmp("limit20.log")
    log.write_text("")

    ids = [_track(inproc, "w1", name=f"j{i}", log=str(log))["id"] for i in range(20)]
    assert len(ids) == 20
    assert _track(inproc, "w1", name="j0", log=str(log)) == {"id": ids[0]}
    err = _track_err(inproc, "w1", name="j20", log=str(log))
    assert err and "Tool 'track_run' not found" not in err, err

    assert inproc.call_tool("w1", "untrack_run", id=ids[0]) == {"id": ids[0], "untracked": True}
    assert _track(inproc, "w1", name="j20", log=str(log)) == {"id": "r21"}


def test_limit_100_active_runs_total(inproc):
    """D9: at most 100 active runs across all sessions; the 101st is refused."""
    ts = now_ts()
    events = []
    idx = 0
    for s_i in range(5):
        sid = f"seed-sess-{s_i}"
        sname = f"seed{s_i}"
        events.append(
            {
                "ts": ts,
                "type": "session_new",
                "id": sid,
                "name": sname,
                "agent": "claude",
                "screen": f"flotilla_{sname}",
                "dir": str(inproc.tmp()),
                "session_id": None,
                "role": "worker",
            }
        )
        for _ in range(20):
            idx += 1
            log = inproc.tmp(f"seed_{idx}.log")
            log.write_text("")
            events.append(
                {
                    "ts": ts,
                    "type": "run_track",
                    "id": f"r{idx}",
                    "session": sid,
                    "name": f"run{idx}",
                    "log": str(log),
                    "pid": None,
                    "stall_minutes": 15,
                }
            )
    seed_events(inproc, events)
    inproc.start_server()
    inproc.add_session("w1")
    assert len(run_items(inproc)) == 100
    extra_log = inproc.tmp("run101.log")
    extra_log.write_text("")
    err = _track_err(inproc, "w1", name="run101", log=str(extra_log))
    assert err and "Tool 'track_run' not found" not in err, err


# ---- D10: speaking contract


def test_contract_mcp_documents_tracked_runs():
    """D10: prompts/contract-mcp.md documents track_run, untrack_run, runs, FLOTILLA_PROGRESS fields, pre-log/same-name, stall_minutes, and not polling."""
    text = (REPO / "prompts" / "contract-mcp.md").read_text()
    lower = text.lower()
    _, _, detached = text.partition("## Detached runs")
    detached_lower = detached.lower()
    assert "track_run" in text
    assert "untrack_run" in text
    assert re.search(r"\bruns\b", text)
    assert "FLOTILLA_PROGRESS " in text
    assert "eta_seconds" in text
    assert "paused" in text and "pause_reason" in text
    assert "summary" in text
    assert "finished" in text and "failed" in text
    assert "stall_minutes" in text
    assert re.search(r"(before.*log|not exist|doesn't exist|does not exist)", detached_lower), detached
    assert re.search(r"(same\s+name|re-?register|restart|replace)", detached_lower), detached
    assert "detached" in lower or "setsid" in lower or "nohup" in lower
    assert "poll" in lower


# ---- specs/tracked-runs-fixes.md F1-F7


def test_chatty_progress_logs_run_state_at_most_once_per_progress_log_interval(mc):
    """F1: progress lines every 0.25 s log a run_state event at most once per FLOTILLA_RUN_PROGRESS_LOG_SECONDS."""
    interval = 0.8
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS=str(interval))
    _, _, client = mcp_session(mc)
    log = empty_log(mc, "chatty.log")
    rid = track_run(client, "chatty", log)

    t0 = time.monotonic()
    last = 20
    for i in range(1, last + 1):
        append(log, f"working on item {i}\n", progress_line(done=i, total=100, unit="items"))
        time.sleep(0.1)
    wait_done(mc, rid, last)
    elapsed = time.monotonic() - t0

    logged = [e for e in run_states(mc, rid) if e.get("progress") is not None]
    assert 2 <= len(logged) <= int(elapsed / interval) + 2, (
        elapsed,
        [(e["ts"], e["progress"]["done"]) for e in logged],
    )
    assert all(e["state"] == "running" for e in logged), logged
    gaps = [epoch(b["ts"]) - epoch(a["ts"]) for a, b in zip(logged, logged[1:])]
    assert all(g >= interval - 0.3 for g in gaps), gaps


def test_plain_lines_never_log_run_state_without_state_change(mc):
    """F1: lines without a progress line never log a run_state event while the state stays the same."""
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS="0.5")
    _, _, client = mcp_session(mc)
    log = empty_log(mc, "plain.log")
    rid = track_run(client, "plain", log)
    append(log, progress_line(done=1, total=10))
    wait_done(mc, rid, 1)
    quiet(4)
    base = len(run_states(mc, rid))

    for i in range(6):
        append(log, f"plain line {i}\n")
        time.sleep(0.1)
    quiet(4)
    assert find_run(mc, rid)["state"] == "running"
    assert run_states(mc, rid)[base:] == []


def test_state_and_pause_reason_changes_log_at_once_progress_within_interval_does_not(mc):
    """F1: running->paused, a new pause_reason and paused->running each log one run_state at once; other progress within the interval logs none."""
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS="600")
    _, _, client = mcp_session(mc)
    log = empty_log(mc, "changes.log")
    rid = track_run(client, "changes", log)
    append(log, progress_line(done=1, total=10))
    wait_done(mc, rid, 1)
    quiet(4)
    base = len(run_states(mc, rid))

    append(log, progress_line(done=2, total=10), "plain\n")
    wait_done(mc, rid, 2)
    quiet(4)
    assert run_states(mc, rid)[base:] == []

    def new_states(count):
        assert wait_for(lambda: len(run_states(mc, rid)) >= base + count, RUN_WAIT, 0.2), run_states(mc, rid)[base:]
        quiet(4)
        got = run_states(mc, rid)[base:]
        assert len(got) == count, got
        return got[-1]

    append(log, progress_line(done=3, total=10, paused=True, pause_reason="quota"))
    e = new_states(1)
    assert (e["state"], e["pause_reason"], e["progress"]["done"]) == ("paused", "quota", 3), e

    append(log, progress_line(done=4, total=10, paused=True, pause_reason="rate limit"))
    e = new_states(2)
    assert (e["state"], e["pause_reason"], e["progress"]["done"]) == ("paused", "rate limit", 4), e

    append(log, progress_line(done=5, total=10, paused=True, pause_reason="rate limit"))
    wait_done(mc, rid, 5)
    quiet(4)
    assert len(run_states(mc, rid)[base:]) == 2, run_states(mc, rid)[base:]

    append(log, progress_line(done=6, total=10))
    e = new_states(3)
    assert (e["state"], e["pause_reason"], e["progress"]["done"]) == ("running", None, 6), e


def test_stalled_to_running_logs_one_run_state_and_later_lines_none(mc):
    """F1: a stalled run that moves again logs one run_state 'running'; further plain lines log none."""
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS="600")
    _, _, client = mcp_session(mc)
    log = empty_log(mc, "stall_back.log")
    rid = track_run(client, "stallback", log, stall_minutes=0.04)
    append(log, progress_line(done=1, total=10))
    wait_state(mc, rid, "stalled")
    assert wait_for(lambda: any(e["state"] == "stalled" for e in run_states(mc, rid)), RUN_WAIT, 0.2)
    base = len(run_states(mc, rid))

    append(log, "alive again\n")
    wait_state(mc, rid, "running")
    assert wait_for(lambda: len(run_states(mc, rid)) > base, RUN_WAIT, 0.2)
    [back] = run_states(mc, rid)[base:]
    assert back["state"] == "running", back

    for i in range(5):
        append(log, f"more {i}\n")
        time.sleep(0.2)
    quiet(4)
    assert len(run_states(mc, rid)[base:]) == 1, run_states(mc, rid)[base:]


def test_views_show_in_memory_progress_and_line_times_between_logged_events(mc):
    """F2: board runs, GET /api/runs and runs() show the newest progress, last_progress_ts and last_line_ts within one poll, though not logged."""
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS="600")
    n, _, client = mcp_session(mc)
    log = empty_log(mc, "fresh.log")
    rid = track_run(client, "fresh", log)
    append(log, progress_line(done=1, total=10))
    first = wait_done(mc, rid, 1)

    time.sleep(0.05)
    append(log, progress_line(done=2, total=10, rate="3/s", eta="4 s"))
    second = wait_done(mc, rid, 2)
    assert second["last_progress_ts"] > first["last_progress_ts"], (first, second)

    time.sleep(0.05)
    append(log, "plain line\n")
    third = wait_run(mc, rid, lambda r: r.get("last_line_ts") != second["last_line_ts"])
    assert third["last_line_ts"] > second["last_line_ts"], third
    assert third["last_progress_ts"] == second["last_progress_ts"], third

    expected = (
        (third["progress"]["done"], third["progress"]["rate"], third["progress"]["eta"]),
        third["last_progress_ts"],
        third["last_line_ts"],
    )
    [board_run] = mc.board()["sessions"][n]["runs"]
    [compact] = client.call("runs")
    assert compact["progress"] == {"done": 2, "total": 10, "rate": "3/s", "eta": "4 s"}
    [tool_run] = client.call("runs", all=True)
    for view in (board_run, tool_run):
        got = (
            (view["progress"]["done"], view["progress"]["rate"], view["progress"]["eta"]),
            view["last_progress_ts"],
            view["last_line_ts"],
        )
        assert got == expected == ((2, "3/s", "4 s"), third["last_progress_ts"], third["last_line_ts"]), view

    assert [e for e in run_states(mc, rid) if (e.get("progress") or {}).get("done") == 2] == []


def test_log_moving_every_few_seconds_never_stalls_without_logged_events(mc):
    """F3: a log that moves every 0.5 s never stalls with stall_minutes of 3 s, though no run_state is logged meanwhile."""
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS="600")
    n, _, client = mcp_session(mc)
    log = empty_log(mc, "moving.log")
    rid = track_run(client, "moving", log, stall_minutes=0.025)
    append(log, progress_line(done=1, total=10))
    wait_done(mc, rid, 1)

    seen = set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        append(log, "tick\n")
        seen.add(find_run(mc, rid)["state"])
        time.sleep(0.25)
    assert seen == {"running"}, seen
    assert [e for e in run_states(mc, rid) if e.get("state") == "stalled"] == []
    assert user_run_alerts(mc, rid) == []
    assert alert_lines(mc, f"flotilla_{n}", "run") == []


def test_ended_event_carries_newest_unlogged_progress_and_replay_shows_it(mc):
    """F4: the 'ended' run_state carries the newest progress from memory, and after a restart the ended run shows it."""
    env = {"FLOTILLA_RUN_PROGRESS_LOG_SECONDS": "600"}
    start(mc, **env)
    _, _, client = mcp_session(mc)
    proc = _spawn_waiter(mc)
    log = empty_log(mc, "end_progress.log")
    rid = track_run(client, "endprog", log, pid=proc.pid)
    append(log, progress_line(done=1, total=10))
    wait_done(mc, rid, 1)
    append(log, progress_line(done=7, total=10, rate="2/s"))
    newest = wait_done(mc, rid, 7)
    quiet(4)
    assert [e for e in run_states(mc, rid) if (e.get("progress") or {}).get("done") == 7] == []

    finish_waiter(proc)
    wait_state(mc, rid, "ended")
    assert wait_for(lambda: any(e["state"] == "ended" for e in run_states(mc, rid)), RUN_WAIT, 0.2)
    [ended] = [e for e in run_states(mc, rid) if e["state"] == "ended"]
    assert (ended["progress"]["done"], ended["progress"]["rate"], ended["last_progress_ts"]) == (
        7,
        "2/s",
        newest["last_progress_ts"],
    ), ended

    assert mc.stop_server() == 0
    start(mc, **env)
    replayed = find_run(mc, rid)
    assert (replayed["state"], replayed["progress"]["done"], replayed["last_progress_ts"]) == (
        "ended",
        7,
        newest["last_progress_ts"],
    ), replayed


def test_stalled_event_carries_newest_unlogged_progress(mc):
    """F4: the 'stalled' run_state carries the newest progress from memory, not the last logged one."""
    start(mc, FLOTILLA_RUN_PROGRESS_LOG_SECONDS="600")
    _, _, client = mcp_session(mc)
    log = empty_log(mc, "stall_progress.log")
    rid = track_run(client, "stallprog", log, stall_minutes=0.05)
    append(log, progress_line(done=1, total=10))
    wait_done(mc, rid, 1)
    append(log, progress_line(done=5, total=10))
    newest = wait_done(mc, rid, 5)
    assert [e for e in run_states(mc, rid) if (e.get("progress") or {}).get("done") == 5] == []

    wait_state(mc, rid, "stalled")
    assert wait_for(lambda: any(e["state"] == "stalled" for e in run_states(mc, rid)), RUN_WAIT, 0.2)
    [stalled] = [e for e in run_states(mc, rid) if e["state"] == "stalled"]
    assert (stalled["progress"]["done"], stalled["last_progress_ts"]) == (5, newest["last_progress_ts"]), stalled


def test_restart_shows_last_logged_progress_at_most_interval_old(mc):
    """F5: after a serve restart a run shows its last logged progress, at most FLOTILLA_RUN_PROGRESS_LOG_SECONDS older than the newest, marked from before the restart."""
    interval = 2.0
    env = {"FLOTILLA_RUN_PROGRESS_LOG_SECONDS": str(interval)}
    start(mc, **env)
    n, _, client = mcp_session(mc)
    log = empty_log(mc, "restart_logged.log")
    rid = track_run(client, "restartlog", log)
    last = 24
    for i in range(1, last + 1):
        append(log, progress_line(done=i, total=100))
        time.sleep(0.25)
    newest = wait_done(mc, rid, last)

    assert mc.stop_server() == 0
    logged = [e for e in run_states(mc, rid) if e.get("progress") is not None]
    assert logged, run_states(mc, rid)
    final_logged = logged[-1]
    assert epoch(newest["last_progress_ts"]) - epoch(final_logged["last_progress_ts"]) <= interval + 1.0, (
        newest,
        final_logged,
    )

    start(mc, **env)
    mc.wait_session(n, {"running": True})
    for view in (find_run(mc, rid), mc.board()["sessions"][n]["runs"][0], connect(mc, n).call("runs", all=True)[0]):
        assert (view["progress"]["done"], view["last_progress_ts"], view["from_before_restart"]) == (
            final_logged["progress"]["done"],
            final_logged["last_progress_ts"],
            True,
        ), view

    append(log, progress_line(done=last + 1, total=100))
    updated = wait_done(mc, rid, last + 1)
    assert updated["from_before_restart"] is False, updated


def test_ended_alert_gives_outcome_and_summary_without_log_lines(shared_runs):
    """F6: an ended run's user alert and session alert give the outcome and summary, and no log lines."""
    mc = shared_runs
    job = TrackedJob(mc, "ended_detail", with_pid=True)
    for i in range(1, 6):
        append(job.log, f"LINE_{i:02d} step\n", progress_line(done=i, total=5))
    append(job.log, progress_line(done=5, total=5, finished=True, summary={"written": 4000, "skipped": 2}))
    wait_run(mc, job.id, lambda r: (r.get("progress") or {}).get("finished") is True)
    finish_waiter(job.proc)

    wait_state(mc, job.id, "ended")
    ua = single_user_alert(mc, job.id)
    assert ua["data"]["state"] == "ended" and ua["data"].get("outcome"), ua
    for tok in (ua["data"]["run_name"], "written", "4000", "skipped"):
        assert tok in ua["text"], (tok, ua["text"])
    assert "LINE_" not in ua["text"] and "FLOTILLA_PROGRESS" not in ua["text"], ua["text"]

    sa = job.single_notice()
    for tok in (ua["data"]["run_name"], "ended", "written", "4000", "skipped"):
        assert tok in sa, (tok, sa)
    assert "LINE_" not in sa and "FLOTILLA_PROGRESS" not in sa, sa


def test_failed_alert_gives_outcome_summary_and_last_non_progress_lines(shared_runs):
    """F6/F7: a failed run's user alert and session alert give the outcome, the summary and the last lines without progress lines."""
    mc = shared_runs
    job = TrackedJob(mc, "failed_detail", with_pid=True)
    append(
        job.log,
        "starting job\n",
        progress_line(done=1, total=10),
        "Traceback (most recent call last):\n",
        '  File "job.py", line 12, in <module>\n',
        progress_line(done=2, total=10),
        "RuntimeError: db down\n",
        progress_line(done=2, total=10, failed=True, summary={"written": 17}),
    )
    wait_run(mc, job.id, lambda r: (r.get("progress") or {}).get("failed") is True or r.get("state") == "failed")
    finish_waiter(job.proc)

    failed = wait_state(mc, job.id, "failed")
    expected = [
        "starting job",
        "Traceback (most recent call last):",
        '  File "job.py", line 12, in <module>',
        "RuntimeError: db down",
    ]
    assert clean_lines(failed["last_lines"]) == expected, failed["last_lines"]

    ua = single_user_alert(mc, job.id)
    assert ua["data"]["state"] == "failed" and ua["data"].get("outcome"), ua
    assert ua["data"].get("summary") == {"written": 17}, ua
    for tok in (job.name, "written", "17", "RuntimeError: db down", "starting job"):
        assert tok in ua["text"], (tok, ua["text"])
    assert "FLOTILLA_PROGRESS" not in ua["text"], ua["text"]

    sa = job.single_notice()
    for tok in (job.name, "failed", "written", "17", "RuntimeError: db down", "starting job"):
        assert tok in sa, (tok, sa)
    assert "FLOTILLA_PROGRESS" not in sa, sa


def test_last_lines_are_last_20_non_progress_lines(shared_runs):
    """F7: the stored last_lines are the last 20 lines that are not FLOTILLA_PROGRESS lines."""
    mc = shared_runs
    job = TrackedJob(mc, "mixed", capture_alerts=False)
    for i in range(1, 26):
        append(job.log, f"LINE_{i:02d}\n", progress_line(done=i, total=40))
    for i in range(26, 36):
        append(job.log, progress_line(done=i, total=40))
    append(job.log, progress_line(done=40, total=40, finished=True))

    ended = wait_state(mc, job.id, "ended")
    assert clean_lines(ended["last_lines"]) == [f"LINE_{i:02d}" for i in range(6, 26)], ended["last_lines"]


def test_single_line_over_budget_keeps_its_end_with_ellipsis(shared_runs):
    """F7: when one remaining line exceeds 2000 chars, the earlier lines are dropped and it keeps its last characters after '…'."""
    mc = shared_runs
    job = TrackedJob(mc, "one_long")
    long_line = "HEAD" + ("y" * 2990) + "TAILEND"
    append(job.log, "short before\n", long_line + "\n", progress_line(done=1, total=1, failed=True))

    failed = wait_state(mc, job.id, "failed")
    kept_lines = clean_lines(failed["last_lines"])
    assert len(kept_lines) == 1, kept_lines
    kept = kept_lines[0]
    assert kept.startswith("…"), kept[:20]
    rest = kept[1:]
    assert long_line.endswith(rest) and 1990 <= len(rest) <= 2000, len(rest)

    ua = single_user_alert(mc, job.id)
    assert clean_lines(ua["data"]["last_lines"]) == [kept], ua["data"]["last_lines"]
    assert "TAILEND" in ua["text"] and "HEAD" not in ua["text"] and "short before" not in ua["text"], ua["text"]

    sa = job.single_notice()
    assert "TAILEND" in sa and "HEAD" not in sa and "short before" not in sa, sa


# ---- specs/tracked-runs-fixes.md Round 2: F8-F10

NO_PROGRESS_REFUSAL = "tracked runs must report progress; stall_minutes can't be off"


def untrack_events(flotilla, rid):
    return [strip_ts(e) for e in events_of(flotilla, "run_untrack") if e.get("id") == rid]


def wait_untracked(flotilla, rid, timeout=RUN_WAIT):
    assert wait_for(lambda: untrack_events(flotilla, rid), timeout, 0.2), find_run(flotilla, rid)


def event_ts(flotilla, etype, rid):
    [e] = [e for e in events_of(flotilla, etype) if e.get("id") == rid]
    return epoch(e["ts"])


def assert_untracked_everywhere(flotilla, n, client, rid):
    assert find_run(flotilla, rid) is None, find_run(flotilla, rid)
    assert not any(r["id"] == rid for r in flotilla.board()["sessions"][n]["runs"])
    assert not any(r["id"] == rid for r in client.call("runs"))


def detached_section(text):
    _, _, rest = text.partition("## Detached runs")
    section, _, _ = rest.partition("\n## ")
    return section


def bullets(section):
    return [b.strip() for b in re.split(r"\n\s*\* ", "\n" + section) if b.strip()]


def test_track_run_refuses_stall_minutes_none_with_pid(inproc):
    """F8: track_run refuses stall_minutes=None even with a pid, with the message that tracked runs must report progress."""
    inproc.start_server()
    inproc.add_session("w1")
    log = inproc.tmp("nostall.log")
    log.write_text("")
    err = _track_err(inproc, "w1", name="daemon", log=str(log), pid=os.getpid(), stall_minutes=None)
    assert err is not None and NO_PROGRESS_REFUSAL in err, err
    err = _track_err(inproc, "w1", name="daemon", log=str(log), stall_minutes=None)
    assert err is not None and NO_PROGRESS_REFUSAL in err, err
    assert events_of(inproc, "run_track") == []


def test_track_run_refuses_non_positive_stall_minutes(inproc):
    """F8: stall_minutes stays a positive number: 0 and negative values are refused and nothing is logged."""
    inproc.start_server()
    inproc.add_session("w1")
    log = inproc.tmp("nonpos.log")
    log.write_text("")
    for bad in (0, -1, -0.5):
        err = _track_err(inproc, "w1", name="job", log=str(log), stall_minutes=bad)
        assert err and "Tool 'track_run' not found" not in err, err
        assert events_of(inproc, "run_track") == []


def test_run_printing_no_progress_is_untracked_after_stall_minutes_with_session_alert_only(shared_runs):
    """F9: a live run whose log moves but prints no FLOTILLA_PROGRESS line is untracked stall_minutes after registration:
    one run_untrack event, one session alert naming it, no user alert and no stall."""
    mc = shared_runs
    n, client = mc._shared_w1
    screen = f"flotilla_{n}"
    log = empty_log(mc, f"{mc.name()}_noprog.log")
    proc = _spawn_waiter(mc)
    prev_alerts = len(alert_lines(mc, screen, "run"))
    rname = mc.name()
    try:
        rid = track_run(client, rname, log, pid=proc.pid, stall_minutes=0.025)
        deadline = time.monotonic() + RUN_WAIT
        while not untrack_events(mc, rid) and time.monotonic() < deadline:
            append(log, "plain line, no progress\n")
            time.sleep(0.25)
        assert untrack_events(mc, rid) == [{"type": "run_untrack", "id": rid}], find_run(mc, rid)
        assert event_ts(mc, "run_untrack", rid) - event_ts(mc, "run_track", rid) >= 1.5 - 0.1

        assert wait_for(lambda: alert_lines(mc, screen, "run")[prev_alerts:], RUN_WAIT, 0.03)
        quiet(6)
        [sa] = alert_lines(mc, screen, "run")[prev_alerts:]
        for tok in (rid, rname, "untracked", "FLOTILLA_PROGRESS"):
            assert tok in sa, (tok, sa)
        assert user_run_alerts(mc, rid) == []
        assert [e for e in run_states(mc, rid) if e.get("state") == "stalled"] == []
        assert untrack_events(mc, rid) == [{"type": "run_untrack", "id": rid}]
        assert_untracked_everywhere(mc, n, client, rid)
    finally:
        finish_waiter(proc)


def test_untracked_run_raises_no_end_alert_when_its_pid_exits(shared_runs):
    """F9: once a no-progress run is untracked, its pid exiting logs no run_state and sends no further alert."""
    mc = shared_runs
    job = TrackedJob(mc, "noprog_exit", with_pid=True, stall_minutes=0.015)
    wait_untracked(mc, job.id)
    assert wait_for(lambda: job.notices(), RUN_WAIT, 0.03)
    states_before = run_states(mc, job.id)

    finish_waiter(job.proc)
    quiet(10)
    assert run_states(mc, job.id) == states_before
    assert len(job.notices()) == 1, job.notices()
    assert user_run_alerts(mc, job.id) == []


def test_missing_log_never_created_is_untracked_after_stall_minutes(mc):
    """F8/F9: a run registered before its log exists, whose log never appears, is untracked after stall_minutes (not
    FLOTILLA_RUN_MISSING_SECONDS), with a session alert and no user alert."""
    start(mc, FLOTILLA_RUN_MISSING_SECONDS="600")
    n, _, client = mcp_session(mc)
    screen = f"flotilla_{n}"
    missing = mc.tmp("never_created.log")
    rid = track_run(client, "ghost", missing, stall_minutes=0.015)

    wait_untracked(mc, rid)
    assert untrack_events(mc, rid) == [{"type": "run_untrack", "id": rid}]
    assert wait_for(lambda: alert_lines(mc, screen, "run"), RUN_WAIT, 0.03)
    quiet(4)
    [sa] = alert_lines(mc, screen, "run")
    for tok in (rid, "ghost", "untracked", "FLOTILLA_PROGRESS"):
        assert tok in sa, (tok, sa)
    assert user_run_alerts(mc, rid) == []
    assert [e for e in run_states(mc, rid) if e.get("state") == "stalled"] == []
    assert_untracked_everywhere(mc, n, client, rid)


def test_run_that_printed_progress_once_stalls_and_is_never_untracked(shared_runs):
    """F9: a run that printed one progress line and then goes quiet stalls as before (user alert) and is never untracked."""
    mc = shared_runs
    job = TrackedJob(mc, "once", stall_minutes=0.015, capture_alerts=False)
    append(job.log, progress_line(done=1, total=10))
    wait_done(mc, job.id, 1)

    wait_state(mc, job.id, "stalled")
    assert wait_for(lambda: user_run_alerts(mc, job.id), RUN_WAIT, 0.03)
    quiet(10)
    assert untrack_events(mc, job.id) == []
    assert find_run(mc, job.id)["state"] == "stalled"
    assert [r["id"] for r in mc.board()["sessions"][job.owner]["runs"] if r["id"] == job.id] == [job.id]
    assert [ua["data"]["state"] for ua in user_run_alerts(mc, job.id)] == ["stalled"]


def test_run_printing_progress_within_stall_minutes_stays_tracked(shared_runs):
    """F9: a run that prints progress lines keeps being tracked past stall_minutes after registration."""
    mc = shared_runs
    job = TrackedJob(mc, "steady", stall_minutes=0.015)
    for i in range(1, 9):
        append(job.log, progress_line(done=i, total=100))
        time.sleep(0.15)
    assert untrack_events(mc, job.id) == []
    assert find_run(mc, job.id)["state"] == "running"
    assert job.notices() == []


def test_reregistration_restarts_the_no_progress_window(shared_runs):
    """F9: re-registering the same name restarts the window: the run is not untracked stall_minutes after its first
    registration, but is stall_minutes after the re-registration."""
    mc = shared_runs
    _, client = mc._shared_w1
    log1 = mc.tmp(f"{mc.name()}_win1.log")
    log2 = mc.tmp(f"{mc.name()}_win2.log")
    log1.write_text("")
    log2.write_text("")
    rname = mc.name()
    window = 1.5  # stall_minutes=0.025
    t0 = time.monotonic()
    rid = track_run(client, rname, log1, stall_minutes=0.025)
    time.sleep(max(0.0, t0 + 0.6 - time.monotonic()))
    assert untrack_events(mc, rid) == []
    assert track_run(client, rname, log2, stall_minutes=0.025) == rid

    time.sleep(max(0.0, t0 + window + 0.3 - time.monotonic()))
    assert untrack_events(mc, rid) == [], "untracked by the first registration's window"
    assert find_run(mc, rid) is not None

    wait_untracked(mc, rid, timeout=RUN_WAIT + window)
    tracks = [epoch(e["ts"]) for e in events_of(mc, "run_track") if e.get("id") == rid]
    assert len(tracks) == 2, tracks
    assert event_ts(mc, "run_untrack", rid) - tracks[1] >= window - 0.1


def test_reregistered_run_must_print_progress_again(shared_runs):
    """F9: after a same-name re-registration, progress printed under the earlier registration does not count; with no
    progress line within stall_minutes of the re-registration the run is untracked."""
    mc = shared_runs
    n, client = mc._shared_w1
    log1 = mc.tmp(f"{mc.name()}_again1.log")
    log2 = mc.tmp(f"{mc.name()}_again2.log")
    log1.write_text("")
    log2.write_text("")
    rname = mc.name()
    rid = track_run(client, rname, log1, stall_minutes=0.015)
    append(log1, progress_line(done=3, total=10))
    wait_done(mc, rid, 3)

    assert track_run(client, rname, log2, stall_minutes=0.015) == rid
    wait_untracked(mc, rid)
    assert untrack_events(mc, rid) == [{"type": "run_untrack", "id": rid}]
    assert user_run_alerts(mc, rid) == []
    assert_untracked_everywhere(mc, n, client, rid)


def test_contract_detached_runs_limits_track_run_to_runs_printing_progress(mc):
    """F10: the session's prompt (from prompts/contract-mcp.md), section "Detached runs", says track_run is only for runs
    printing FLOTILLA_PROGRESS lines (own log or a sidecar), never for helper processes, and that a run printing no
    progress line within stall_minutes is dropped; it no longer offers stall_minutes=None (F8)."""
    start(mc)
    n, _, _ = mcp_session(mc)
    text = (mc.state / "prompts" / f"{n}.md").read_text()
    section = detached_section(text)
    assert section, text
    items = [b.lower() for b in bullets(section)]

    def some_bullet(*patterns):
        return any(all(re.search(p, b) for p in patterns) for b in items)

    assert some_bullet(r"track_run", r"\bonly\b", r"flotilla_progress"), section
    assert some_bullet(r"track_run", r"sidecar"), section
    assert some_bullet(r"helper", r"\b(never|not|don't|do not)\b"), section
    assert some_bullet(r"stall_minutes", r"\b(dropped|untracked|drops|untracks)\b", r"(no|without)\b.*progress"), (
        section
    )
    assert "stall_minutes=None" not in text and "stall_minutes=none" not in text.lower(), section

    final = [b for b in bullets(section) if re.search(r'"finished":\s*true', b)]
    assert final, section
    examples = [
        m.group(0)
        for b in final
        for m in re.finditer(r'\{\s*"finished"\s*:\s*true\s*,\s*"summary"\s*:\s*\{[^{}]*\}\s*\}', b)
    ]
    assert examples, final
    assert all('"done"' not in ex for ex in examples), examples
    assert any(re.search(r"\b(just|only)\b", b.lower()) for b in final if any(ex in b for ex in examples)), final


# ---- specs/runs-end-icons.md R1, R2, R5 (R3, R4 and I1 are page items)

REAL_SUMMARY = {"docs_read_this_run": 5294876841, "fields_on_no_list": "{'scores_final': 995}"}
REAL_FINAL_LINE = 'FLOTILLA_PROGRESS {"finished": true, "summary": ' + json.dumps(REAL_SUMMARY) + "}\n"


def _spawn_final_writer(flotilla, log, line):
    """A run that, once its stdin closes, appends its final line to log and exits right after it."""
    code = "import sys; sys.stdin.read(); fh = open(sys.argv[1], 'a'); fh.write(sys.argv[2]); fh.close()"
    return flotilla.popen(
        [sys.executable, "-c", code, str(log), line],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_parse_progress_line_accepts_real_finished_line_without_done():
    """R1: the real final line {"finished": true, "summary": {...}} without done is accepted, with its summary."""
    parsed = runs_mod.parse_progress_line(REAL_FINAL_LINE)
    assert parsed is not None
    assert (parsed["finished"], parsed["failed"], parsed["summary"]) == (True, False, REAL_SUMMARY), parsed


def test_parse_progress_line_accepts_failed_line_without_done_with_note():
    """R1: {"failed": true, "note": ..., "summary": ...} without done is accepted, with its note and summary."""
    parsed = runs_mod.parse_progress_line(
        'FLOTILLA_PROGRESS {"failed": true, "note": "db down", "summary": {"written": 17}}\n'
    )
    assert parsed is not None
    assert (parsed["finished"], parsed["failed"], parsed["note"], parsed["summary"]) == (
        False,
        True,
        "db down",
        {"written": 17},
    ), parsed


def test_parse_progress_line_accepts_bare_finished_and_bare_failed():
    """R1: {"finished": true} and {"failed": true} alone (no done, total, unit, rate or eta) are accepted."""
    fin = runs_mod.parse_progress_line('FLOTILLA_PROGRESS {"finished": true}')
    fail = runs_mod.parse_progress_line('FLOTILLA_PROGRESS {"failed": true}')
    assert fin is not None and (fin["finished"], fin["failed"], fin["summary"]) == (True, False, None), fin
    assert fail is not None and (fail["finished"], fail["failed"], fail["summary"]) == (False, True, None), fail


@pytest.mark.parametrize(
    "line",
    [
        "FLOTILLA_PROGRESS {}",
        'FLOTILLA_PROGRESS {"summary": {"written": 1}}',
        'FLOTILLA_PROGRESS {"note": "almost"}',
        'FLOTILLA_PROGRESS {"finished": false, "summary": {"written": 1}}',
        'FLOTILLA_PROGRESS {"failed": false}',
        'FLOTILLA_PROGRESS {"paused": true, "pause_reason": "rate limit"}',
    ],
)
def test_parse_progress_line_without_done_finished_or_failed_is_rejected(line):
    """R1: a line with neither finished/failed true nor done is still rejected."""
    assert runs_mod.parse_progress_line(line) is None


def test_finished_line_without_done_ends_run_keeping_last_done_total_unit_and_summary(shared_runs):
    """R1/R2: without pid, a final {"finished": true, "summary"} after done 3999 of 4000 ends the run 'ended' (finished),
    keeps done/total/unit from the last line, and takes the summary."""
    mc = shared_runs
    job = TrackedJob(mc, "divide", capture_alerts=False)
    append(
        job.log,
        progress_line(done=3998, total=4000, unit="ranges"),
        progress_line(done=3999, total=4000, unit="ranges"),
    )
    wait_done(mc, job.id, 3999)
    append(job.log, REAL_FINAL_LINE)

    ended = wait_run(mc, job.id, lambda r: r.get("state") != "running", timeout=RUN_WAIT)
    assert ended["state"] == "ended", ended
    assert "finish" in (ended.get("outcome") or "").lower(), ended
    prog = ended["progress"]
    assert (prog["done"], prog["total"], prog["unit"], prog["finished"]) == (3999, 4000, "ranges", True), prog
    assert ended["summary"] == REAL_SUMMARY, ended
    assert [r for r in job.client.call("runs", all=True) if r["id"] == job.id][0]["summary"] == REAL_SUMMARY


def test_failed_line_without_done_fails_run_keeping_last_done_and_taking_note_and_summary(shared_runs):
    """R1/R2: without pid, a final {"failed": true, "note", "summary"} ends the run 'failed', keeps done/total/unit,
    and takes the line's note and summary."""
    mc = shared_runs
    job = TrackedJob(mc, "failing", capture_alerts=False)
    append(job.log, progress_line(done=12, total=40, unit="batches", note="32 workers"))
    wait_done(mc, job.id, 12)
    append(job.log, 'FLOTILLA_PROGRESS {"failed": true, "note": "db down", "summary": {"written": 17}}\n')

    failed = wait_run(mc, job.id, lambda r: r.get("state") != "running", timeout=RUN_WAIT)
    assert failed["state"] == "failed", failed
    prog = failed["progress"]
    assert (prog["done"], prog["total"], prog["unit"], prog["note"], prog["failed"]) == (
        12,
        40,
        "batches",
        "db down",
        True,
    ), prog
    assert failed["summary"] == {"written": 17}, failed
    ua = single_user_alert(mc, job.id)
    assert ua["data"]["state"] == "failed" and ua["data"].get("summary") == {"written": 17}, ua


def _assert_real_case_ended_with_summary(mc, n, client, rid, name):
    ended = wait_run(mc, rid, lambda r: r.get("state") in ("ended", "failed"), timeout=RUN_WAIT)
    assert ended["state"] == "ended", ended
    assert "finish" in (ended.get("outcome") or "").lower(), ended
    prog = ended["progress"]
    assert (prog["done"], prog["total"], prog["unit"], prog["finished"]) == (3999, 4000, "ranges", True), prog
    assert ended["summary"] == REAL_SUMMARY, ended
    assert [r for r in client.call("runs", all=True) if r["id"] == rid][0]["summary"] == REAL_SUMMARY

    assert wait_for(lambda: user_run_alerts(mc, rid), RUN_WAIT, 0.2)
    quiet(2)
    [ua] = user_run_alerts(mc, rid)
    assert ua["data"]["state"] == "ended" and "finish" in (ua["data"].get("outcome") or "").lower(), ua
    assert ua["data"].get("summary") == REAL_SUMMARY, ua
    for tok in (name, "docs_read_this_run", "5294876841"):
        assert tok in ua["text"], (tok, ua["text"])

    screen = f"flotilla_{n}"
    sa = named_session_alert(mc, screen, name)
    for tok in (name, "docs_read_this_run", "5294876841"):
        assert tok in sa, (tok, sa)


def test_real_case_pid_exits_right_after_final_line_ends_finished_with_summary(shared_runs):
    """R2 (real case): done 3999 of 4000, then the process writes {"finished": true, "summary"} and exits at once: the run
    ends 'ended' (finished) with done 3999/4000 kept and the summary in runs(), /api/runs and both alerts."""
    mc = shared_runs
    n, client = mc._shared_w1
    log = empty_log(mc, f"{mc.name()}_photo_divide.log")
    proc = _spawn_final_writer(mc, log, REAL_FINAL_LINE)
    rname = mc.name()
    rid = track_run(client, rname, log, pid=proc.pid)
    append(log, *(progress_line(done=i, total=4000, unit="ranges") for i in (3990, 3995, 3999)))
    wait_done(mc, rid, 3999)

    finish_waiter(proc)

    _assert_real_case_ended_with_summary(mc, n, client, rid, rname)


def test_pid_gone_before_final_line_is_read_reads_log_to_end_and_ends_finished(mc):
    """D13 / R2: both real final outcomes are read after the writer process exits between slow checks."""
    start(mc, FLOTILLA_RUN_CHECK_SECONDS="3")
    n, _, client = mcp_session(mc)
    log = empty_log(mc, "gone_first.log")
    proc = _spawn_final_writer(mc, log, REAL_FINAL_LINE)
    rid = track_run(client, "gone_first", log, pid=proc.pid)

    failed_log = empty_log(mc, "gone_failed.log")
    failed_proc = _spawn_final_writer(
        mc, failed_log, 'FLOTILLA_PROGRESS {"failed": true, "summary": {"written": 17}}\n'
    )
    failed_id = track_run(client, "gone_failed", failed_log, pid=failed_proc.pid)

    append(log, progress_line(done=3999, total=4000, unit="ranges"))
    append(failed_log, progress_line(done=7, total=10))
    wait_done(mc, rid, 3999)
    wait_done(mc, failed_id, 7)

    proc.stdin.close()
    failed_proc.stdin.close()
    proc.wait(5)
    failed_proc.wait(5)

    _assert_real_case_ended_with_summary(mc, n, client, rid, "gone_first")

    failed = wait_run(mc, failed_id, lambda r: r.get("state") in ("ended", "failed"), timeout=RUN_WAIT)
    assert failed["state"] == "failed", failed
    assert failed["summary"] == {"written": 17}, failed
    assert (failed["progress"]["done"], failed["progress"]["total"]) == (7, 10), failed
    ua = single_user_alert(mc, failed_id)
    assert ua["data"]["state"] == "failed" and ua["data"].get("summary") == {"written": 17}, ua
