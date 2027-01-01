"""Public HTTP, MCP and replay contracts for the server-side watcher spec."""

import json
import re
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from _telemetry_fixtures import append, progress_line, track_run
from conftest import needs_screen, wait_for
from ctl_fixtures import held_turn, lines, start
from inproc_fixtures import inproc as inproc  # noqa: PLC0414
from mcp_fixtures import ToolError, connect, mcp_session
from processes_fixtures import board as board  # noqa: PLC0414
from processes_fixtures import docker as docker  # noqa: PLC0414
from processes_fixtures import jobs as jobs  # noqa: PLC0414
from remote_fixtures import rb as rb  # noqa: PLC0414
from remote_fixtures import ssh as ssh  # noqa: PLC0414

from flotilla.log import fold
from flotilla.telemetry.watchers import INTERVALS

WATCHES = "/api/watches"
OWNER = "watchowner"
PEER = "watchpeer"
PRIVATE = "private-watcher-test-content"
WATCH_START = datetime(2026, 1, 2, tzinfo=UTC)


def register(server, kind, params, *, owner=OWNER, minutes=2, **fields):
    """Submit registration fields for both success and refusal checks."""
    return server.post_json(
        WATCHES, {"session": owner, "kind": kind, "max_minutes": minutes, "params": params, **fields}
    )


def create(server, kind, params, *, owner=OWNER, **fields):
    """Register using the board's authenticated HTTP endpoint."""
    status, _, body = register(server, kind, params, owner=owner, **fields)
    assert status in (200, 201), (status, body)
    row = json.loads(body)
    assert (row["kind"], row["session"], row["state"], row["fires"]) == (kind, owner, "active", 0)
    return row


def watch_row(server, watch):
    """Read exactly one row identified by its registration."""
    return next(row for row in server.get_json(WATCHES) if row["id"] == watch["id"])


def await_watch(server, watch, *, state="matched", fires=1, timeout=16):
    """Wait for a state and fire count through the public list endpoint."""

    def reached():
        row = watch_row(server, watch)
        return row if (row["state"], row["fires"]) == (state, fires) else None

    actual = wait_for(reached, timeout, 0.1)
    assert actual, watch_row(server, watch)
    return actual


def watcher_clock(server):
    """Freeze only the scratch scheduler's wall clock across serve restarts."""
    clock = server.base / "watch-time"
    now = WATCH_START.timestamp()

    def advance(seconds):
        """Publish the new instant atomically for the next scheduler tick."""
        nonlocal now
        now += seconds
        pending = clock.with_suffix(".tmp")
        pending.write_text(str(now))
        pending.replace(clock)

    advance(0)
    with (server.base / "sitecustomize.py").open("a") as startup:
        startup.write(
            "from pathlib import Path\n"
            "from types import SimpleNamespace\n"
            "from flotilla.telemetry import watchers\n"
            f"watchers.time = SimpleNamespace(time=lambda: float(Path({str(clock)!r}).read_text()))\n"
        )
    return advance


def timer_fence(server, delay, advance=None):
    """Allow a full observation window using an independently matched timer."""
    timer = create(server, "timer", {"delay_seconds": delay})
    if advance:
        advance(delay)
    await_watch(server, timer)


def cancel(server, watch):
    """Cancel using the same authenticated mutation as the board."""
    status, _, body = server.request("DELETE", WATCHES + "/" + watch["id"], headers={"Origin": server.origin})
    assert status == 200, (status, body)
    return json.loads(body)


def watch_events(server, event_type, watch):
    """Return the persisted events for one registration."""
    return [event for event in server.events() if event["type"] == event_type and event.get("id") == watch["id"]]


def notice_texts(server, owner, watch):
    """Read watch notices the fake agent received through its real runner."""
    return [
        text
        for text in lines(server, f"flotilla_{owner}")
        if re.search(r'<[^>]+\bkind="watch"[^>]*>', text) and f'id="{watch["id"]}"' in text
    ]


def session_action(server, name, action, body=None):
    """Send an authenticated session command and require success."""
    status, _, payload = server.post_json(f"/api/sessions/{name}/{action}", body or {})
    assert status == 200, (status, payload)
    return json.loads(payload)


@pytest.fixture
def api(inproc):
    """Start an isolated HTTP harness with two stopped session identities."""
    inproc.start_server()
    inproc.add_session(OWNER)
    inproc.add_session(PEER)
    return inproc


@pytest.fixture
def live(mc):
    """Start scratch serve and one fake runner for delivery and file observations."""
    start(mc)
    mcp_session(mc, OWNER, "--dir", str(mc.home))
    return mc


def test_d1_registration_uses_utc_deadline_and_defaults(api):
    """Return a new active one-shot timer and its normalized UTC deadline."""
    watch = create(api, "timer", {"delay_seconds": 30})
    created = datetime.fromisoformat(watch["created_at"])
    deadline = datetime.fromisoformat(watch["deadline"])
    assert created.utcoffset().total_seconds() == deadline.utcoffset().total_seconds() == 0
    assert (deadline - created).total_seconds() == 120
    assert watch["max_fires"] == 1
    assert watch["params"]["delay_seconds"] == 30
    assert api.get_json(WATCHES + "?session=" + PEER) == []
    assert watch_row(api, watch) == watch
    assert create(api, "timer", {"delay_seconds": 30}, max_fires=100)["max_fires"] == 100


def test_d1_one_shot_timer_derives_max_minutes_and_accepts_delay_minutes(api):
    """One-shot timers may omit max_minutes and accept delay_minutes as a single time parameter."""
    status, _, raw = api.post_json(
        WATCHES, {"session": OWNER, "kind": "timer", "params": {"delay_minutes": 10}}
    )
    assert status == 200, raw
    w_min = json.loads(raw)
    created = datetime.fromisoformat(w_min["created_at"])
    deadline = datetime.fromisoformat(w_min["deadline"])
    assert (deadline - created).total_seconds() == pytest.approx(11 * 60, abs=1)
    assert w_min["params"]["delay_minutes"] == 10

    status, _, raw = api.post_json(
        WATCHES, {"session": OWNER, "kind": "timer", "params": {"delay_seconds": 30}}
    )
    assert status == 200, raw
    w_sec = json.loads(raw)
    c2 = datetime.fromisoformat(w_sec["created_at"])
    d2 = datetime.fromisoformat(w_sec["deadline"])
    assert (d2 - c2).total_seconds() == pytest.approx(90, abs=1)

    target = datetime.now(UTC) + timedelta(minutes=5)
    status, _, raw = api.post_json(
        WATCHES, {"session": OWNER, "kind": "timer", "params": {"at": target.isoformat()}}
    )
    assert status == 200, raw
    w_at = json.loads(raw)
    c3 = datetime.fromisoformat(w_at["created_at"])
    d3 = datetime.fromisoformat(w_at["deadline"])
    assert 5.5 * 60 <= (d3 - c3).total_seconds() <= 6.5 * 60


def test_d1_invalid_registrations_leave_no_rows_or_events(api):
    """Reject malformed fields, invalid numeric limits and invalid timer conditions."""
    valid = {"session": OWNER, "kind": "timer", "params": {"delay_seconds": 30}, "max_minutes": 2}
    cases = [
        ({"session": OWNER, "kind": "webhook", "params": {}}, {422}),
        ({"session": OWNER, "kind": "timer", "params": {"delay_seconds": 30, "interval_seconds": 10}}, {422}),
        ({"session": OWNER, "kind": "timer", "params": {"delay_seconds": 30}, "max_fires": 2}, {422}),
        ({"session": OWNER, "kind": "timer", "params": {"delay_minutes": 1440}}, {422}),
        ({"session": OWNER, "kind": "timer", "params": {"delay_seconds": 86399.9}}, {422}),
        ({"session": OWNER, "kind": "timer", "params": {"delay_seconds": 86400}}, {422}),
        ({"session": OWNER, "kind": "timer", "params": {"at": "2035-01-01T00:00:00Z"}}, {422}),
        ({**valid, "params": {"delay_minutes": 5, "delay_seconds": 30}}, {409}),
        ({**valid, "params": {"delay_minutes": -1}}, {409}),
        ({**valid, "params": {"delay_minutes": 1441}}, {409}),
        ({**valid, "unexpected": 1}, {422}),
        ({**valid, "session": "absent"}, {404}),
        ({**valid, "kind": "arbitrary"}, {409, 422}),
        ({**valid, "params": {"delay_seconds": 30, "unexpected": 1}}, {409, 422}),
        ({**valid, "params": {}}, {409}),
        ({**valid, "params": {"at": "2035-01-01T00:00:00"}}, {409}),
        ({**valid, "params": {"at": "2035-01-01T00:00:00Z", "delay_seconds": 30}}, {409}),
        ({**valid, "kind": "webhook", "params": {}, "max_fires": 2}, {409, 422}),
    ]
    cases += [({**valid, "max_minutes": value}, {409, 422}) for value in (True, 0, -1, 1441)]
    cases += [({**valid, "max_fires": value}, {409, 422}) for value in (True, 0, 101, 1.5)]
    for payload, expected in cases:
        status, _, body = api.post_json(WATCHES, payload)
        assert status in expected, (payload, status, body)
    for number in ("1e999", "-1e999"):
        payload = json.dumps(valid, separators=(",", ":")).replace('"max_minutes":2', f'"max_minutes":{number}')
        status, _, body = api.post_json(WATCHES, payload.encode())
        assert status in (409, 422), (status, body)
    assert api.get_json(WATCHES) == []
    assert [event for event in api.events() if event["type"] == "watch_created"] == []


@needs_screen
def test_d2_d3_timer_notice_and_receipt_survive_restart(live):
    """Replay the match and its accepted notice without another delivery."""
    watch = create(live, "timer", {"delay_seconds": 2})
    assert notice_texts(live, OWNER, watch) == []
    matched = await_watch(live, watch)
    assert wait_for(lambda: notice_texts(live, OWNER, watch), 10)
    notices = notice_texts(live, OWNER, watch)
    assert len(notices) == 1
    assert 'state="matched"' in notices[0]
    assert wait_for(lambda: watch_events(live, "watch_notified", watch), 10)

    before = live.events()
    replayed = fold(before)
    assert replayed == fold(json.loads(json.dumps(before)))
    assert replayed["watches"][watch["id"]]["state"] == "matched"
    assert replayed["watches"][watch["id"]]["fires"] == 1
    assert len(watch_events(live, "watch_result", watch)) == 1
    live.stop_server()
    start(live)
    assert watch_row(live, watch) == matched
    fence = create(live, "timer", {"delay_seconds": 0.5})
    assert wait_for(lambda: notice_texts(live, OWNER, fence), 12)
    assert notice_texts(live, OWNER, watch) == notices
    assert len(watch_events(live, "watch_notified", watch)) == 1
    assert len(watch_events(live, "watch_result", watch)) == 1


@needs_screen
def test_d2_downtime_past_timer_deadline_expires(live):
    """Expire an overdue watch when serve was absent at its due time."""
    watch = create(live, "timer", {"delay_seconds": 4}, minutes=0.1)
    live.stop_server()
    deadline = datetime.fromisoformat(watch["deadline"]).timestamp()
    time.sleep(max(0, deadline - time.time() + 0.05))
    start(live)
    await_watch(live, watch, state="expired", fires=0)
    assert wait_for(lambda: notice_texts(live, OWNER, watch), 12)
    assert 'state="expired"' in notice_texts(live, OWNER, watch)[0]
    assert len(watch_events(live, "watch_result", watch)) == 1


@needs_screen
def test_d3_manually_stopped_owner_gets_pending_notice_only_on_resume(live):
    """Keep the stopped session stopped and deliver the persisted result on resume."""
    session_action(live, OWNER, "stop")
    watch = create(live, "timer", {"delay_seconds": 0.5})
    await_watch(live, watch)
    assert live.board()["sessions"][OWNER]["running"] is False
    assert watch_events(live, "watch_notified", watch) == []
    live.stop_server()
    start(live)
    assert live.board()["sessions"][OWNER]["running"] is False
    session_action(live, OWNER, "resume")
    assert wait_for(lambda: notice_texts(live, OWNER, watch), 16)
    assert len(notice_texts(live, OWNER, watch)) == 1
    assert wait_for(lambda: watch_events(live, "watch_notified", watch), 10)


@needs_screen
def test_d4_mcp_isolates_watches_and_applies_graph_revocation(live):
    """Hide foreign IDs and fail an existing target watch when its graph edge is removed."""
    owner = connect(live, OWNER)
    _, _, other = mcp_session(live, PEER)
    own = owner.call("watch", kind="timer", max_minutes=2, params={"delay_seconds": 90})
    assert [watch["id"] for watch in owner.call("watches")] == [own["id"]]
    assert other.call("watches") == []
    with pytest.raises(ToolError, match=r"(?i)unknown|not found|no such"):
        other.call("unwatch", id=own["id"])
    assert watch_row(live, own)["state"] == "active"

    session_action(live, PEER, "stop")
    target = {"peer": PEER, "event": "idle"}
    with pytest.raises(ToolError):
        owner.call("watch", kind="session", max_minutes=2, params=target)
    assert live.post_json("/api/graph/edges", {"a": OWNER, "b": PEER})[0] == 200
    watch = owner.call("watch", kind="session", max_minutes=2, params=target)
    assert live.request("DELETE", f"/api/graph/edges?a={OWNER}&b={PEER}", headers={"Origin": live.origin})[0] == 200
    await_watch(live, watch, state="failed", fires=0)
    assert watch_events(live, "watch_result", watch)
    assert owner.call("unwatch", id=own["id"])["state"] == "canceled"
    one_shot = owner.call("watch", kind="timer", params={"delay_minutes": 0.01})
    assert one_shot["params"]["delay_minutes"] == 0.01
    await_watch(live, one_shot, state="matched", fires=1)


@needs_screen
def test_d4_rename_and_forget_use_stable_identities(live):
    """Track renamed endpoints and refuse to follow a replacement with an old name."""
    mcp_session(live, PEER)
    session_action(live, PEER, "stop")
    assert live.post_json("/api/graph/edges", {"a": OWNER, "b": PEER})[0] == 200
    target = create(live, "session", {"peer": PEER, "event": "idle"})
    owned = create(live, "timer", {"delay_seconds": 90}, owner=PEER)
    session_action(live, OWNER, "rename", {"name": "newowner"})
    session_action(live, PEER, "rename", {"name": "newpeer"})
    assert watch_row(live, target)["session"] == "newowner"
    assert watch_row(live, owned)["session"] == "newpeer"
    assert watch_row(live, target)["state"] == "active"
    session_action(live, "newpeer", "forget")
    mcp_session(live, "newpeer")
    assert live.post_json("/api/graph/edges", {"a": "newowner", "b": "newpeer"})[0] == 200
    await_watch(live, target, state="failed", fires=0)
    assert owned["id"] not in {row["id"] for row in live.get_json(WATCHES)}
    assert watch_events(live, "watch_result", owned) == []


@needs_screen
def test_d5_only_accepted_owner_input_cancels_opted_in_timers(live):
    """Keep the timer on draft edits and unrelated input, then cancel on owner send."""
    mcp_session(live, PEER)
    watch = create(live, "timer", {"delay_seconds": 40, "cancel_on_input": True})
    ordinary = create(live, "timer", {"delay_seconds": 40})
    assert (
        live.request(
            "PUT",
            f"/api/sessions/{OWNER}/draft",
            {"text": "draft"},
            {"Origin": live.origin, "Content-Type": "application/json"},
        )[0]
        == 200
    )
    connect(live, OWNER).call("peers")
    session_action(live, PEER, "send", {"text": "different owner"})
    assert watch_row(live, watch)["state"] == "active"
    session_action(live, OWNER, "send", {"text": "cancel opted-in timer"})
    await_watch(live, watch, state="canceled", fires=0)
    assert cancel(live, watch)["state"] == "canceled"
    assert cancel(live, ordinary)["state"] == "canceled"
    assert cancel(live, ordinary)["state"] == "canceled"
    assert watch_events(live, "watch_result", watch) == []
    assert watch_events(live, "watch_result", ordinary) == []


@needs_screen
def test_d6_recurring_timer_coalesces_downtime_and_stops_at_max_fires(live):
    """Deliver one catch-up result and preserve the original timer schedule."""
    watch = create(live, "timer", {"delay_seconds": 2, "interval_seconds": 5}, max_fires=2)
    live.stop_server()
    created = datetime.fromisoformat(watch["created_at"]).timestamp()
    time.sleep(max(0, created + 12.1 - time.time()))
    start(live)
    await_watch(live, watch, state="active", fires=1)
    await_watch(live, watch, state="matched", fires=2)
    assert len(watch_events(live, "watch_result", watch)) == 2
    assert watch_row(live, watch)["max_fires"] == 2


@needs_screen
def test_d7_run_milestone_is_edge_triggered_and_removed_run_fails(live):
    """Match the first qualifying progress and fail when a registered run is removed."""
    client = connect(live, OWNER)
    path = live.home / "training.log"
    path.touch()
    run = track_run(client, "training", path)
    milestone = create(live, "run", {"id": run, "event": "milestone", "done": 5}, max_fires=2)
    failure = create(live, "run", {"id": run, "event": "fail"})
    append(path, progress_line(done=4), progress_line(done=6))
    await_watch(live, milestone, state="active", fires=1)
    append(path, progress_line(done=7))
    assert wait_for(lambda: any((item.get("progress") or {}).get("done") == 7 for item in client.call("runs")), 12)
    client.call("untrack_run", id=run)
    await_watch(live, failure, state="failed", fires=0)
    await_watch(live, milestone, state="failed", fires=1)
    status, _, body = register(live, "run", {"id": run, "event": "finish"})
    assert status == 409, (status, body)


@needs_screen
def test_d7_completed_run_matches_on_registration(live):
    """A finish watch can observe an already ended registration."""
    client = connect(live, OWNER)
    path = live.home / "done.log"
    path.touch()
    run = track_run(client, "finished", path)
    append(path, progress_line(finished=True))
    assert wait_for(
        lambda: any(item["id"] == run and item["state"] == "ended" for item in live.get_json("/api/runs")), 12
    )
    watch = create(live, "run", {"id": run, "event": "finish"})
    await_watch(live, watch)


@needs_screen
def test_d8_remote_read_failure_preserves_exit_watch_until_next_good_sample(rb):
    """A stale remote process disappears only when a good sample confirms exit."""
    from processes_fixtures import job_env
    from remote_fixtures import RAVEN

    rb.start()
    sid = rb.session(OWNER)
    rb.record(session=sid)
    process = rb.jobs.start(["sleep", "60"], env=job_env(rb.mc.home, sid, OWNER))
    item, snapshot = rb.wait_item(process.pid, RAVEN)
    assert item, snapshot
    watch = create(rb.mc, "process", {"key": item["key"], "event": "exit"})

    rb.ssh.mode(RAVEN, "down")
    entry, snapshot = rb.wait_entry(pred=lambda value: value["error"] is not None, host=RAVEN)
    assert entry, snapshot
    process.terminate()
    process.wait(timeout=5)
    timer_fence(rb.mc, 2)
    assert watch_row(rb.mc, watch)["state"] == "active"

    rb.ssh.mode(RAVEN, "ok")
    await_watch(rb.mc, watch)
    assert not [call for call in rb.ssh.calls(RAVEN) if "stop" in call["rest"]]


@needs_screen
def test_d8_replacement_container_with_same_name_is_a_different_identity(board):
    """An exit uses the sampled container key and makes no Docker stop call."""
    board.start()
    sid = board.session(OWNER)
    docker = board.docker
    old = docker.container("old", name="reused", labels={"flotilla.id": sid}, mem=1024)
    key = f"c:{old[:12]}"
    assert wait_for(lambda: any(item["key"] == key for item in board.get()["items"]), 8)
    watch = create(board.mc, "process", {"key": key, "event": "exit"})
    docker.reset()
    new = docker.container("new", name="reused", labels={"flotilla.id": sid}, mem=1024)
    assert wait_for(lambda: any(item["key"] == f"c:{new[:12]}" for item in board.get()["items"]), 8)
    await_watch(board.mc, watch)
    assert not docker.calls.exists() or docker.calls.read_text() == ""


@needs_screen
def test_d9_log_cursor_ignores_old_lines_and_survives_rotation_and_replay(live):
    """Follow new lines across a restart and rotation without exposing their data."""
    path = live.home / "application.log"
    path.write_text(f"ALERT {PRIVATE} from before registration\n")
    watch = create(live, "log", {"path": str(path), "event": "regex", "pattern": "^ALERT"}, max_fires=2)
    timer_fence(live, 1)
    assert (watch_row(live, watch)["state"], watch_row(live, watch)["fires"]) == ("active", 0)

    append(path, f"ALERT {PRIVATE} from after registration\n")
    await_watch(live, watch, state="active", fires=1)
    assert wait_for(lambda: len(notice_texts(live, OWNER, watch)) == 1, 10)
    assert wait_for(lambda: watch_events(live, "watch_notified", watch), 10)
    live.stop_server()
    start(live)
    timer_fence(live, 1)
    assert watch_row(live, watch)["fires"] == 1

    path.rename(path.with_suffix(".old"))
    path.write_text(f"ALERT {PRIVATE} after rotation\n")
    await_watch(live, watch, state="matched", fires=2)
    assert wait_for(lambda: len(notice_texts(live, OWNER, watch)) == 2, 10)
    assert PRIVATE not in json.dumps(notice_texts(live, OWNER, watch))
    assert PRIVATE not in json.dumps(watch_row(live, watch))


@needs_screen
def test_d2_d9_remote_log_first_success_after_transport_failures_sets_eof(rb):
    """Baseline existing lines on the first successful read and match a later append."""
    from remote_fixtures import RAVEN

    rb.start()
    mcp_session(rb.mc, OWNER, "--dir", str(rb.mc.home))
    sid = rb.mc.board()["sessions"][OWNER]["id"]
    rb.ssh.mode(RAVEN, "down")
    rb.record(session=sid)
    assert rb.wait_entry(host=RAVEN)[0]
    path = rb.mc.home / "recovering-watcher.log"
    path.write_text(f"ALERT {PRIVATE} from before registration\n")

    def reads():
        """Count log requests independently of remote process sampling."""
        return [
            call for call in rb.ssh.calls(RAVEN) if path.name in " ".join(call["rest"]) or path.name in call["stdin"]
        ]

    watch = create(rb.mc, "log", {"host": RAVEN, "path": str(path), "event": "regex", "pattern": "^ALERT"}, max_fires=2)
    assert wait_for(lambda: len(reads()) >= 2, 45, 0.2)
    assert watch_row(rb.mc, watch)["state"] == "active"
    assert watch_events(rb.mc, "watch_result", watch) == []

    previous_observations = len(watch_events(rb.mc, "watch_observed", watch))
    rb.ssh.mode(RAVEN, "ok")
    assert wait_for(
        lambda: (
            len(watch_events(rb.mc, "watch_observed", watch)) > previous_observations
            or watch_events(rb.mc, "watch_result", watch)
        ),
        45,
        0.2,
    )
    assert watch_row(rb.mc, watch)["fires"] == 0
    assert watch_events(rb.mc, "watch_result", watch) == []

    rb.board.restart()
    append(path, f"ALERT {PRIVATE} after the first good sample\n")
    await_watch(rb.mc, watch, state="active", fires=1, timeout=45)
    assert wait_for(lambda: notice_texts(rb.mc, OWNER, watch), 10)
    notices = notice_texts(rb.mc, OWNER, watch)
    assert len(notices) == len(watch_events(rb.mc, "watch_result", watch)) == 1
    assert PRIVATE not in notices[0]


@needs_screen
def test_d9_dense_regex_chunk_matches_its_first_line(live):
    """Match the first line even when every line in a bounded chunk matches."""
    path = live.home / "dense.log"
    path.touch()
    watch = create(live, "log", {"path": str(path), "event": "regex", "pattern": "^E$"})
    path.write_bytes(b"E\n" * 16_384)

    await_watch(live, watch)
    assert len(watch_events(live, "watch_result", watch)) == 1


@needs_screen
def test_d9_missing_log_can_appear(live):
    """Start an absent log at offset zero when it is created."""
    path = live.home / "later.log"
    watch = create(live, "log", {"path": str(path), "event": "regex", "pattern": "ready"})
    path.write_text("ready\n")
    await_watch(live, watch)


@needs_screen
def test_d10_file_appears_and_same_size_hash_change(live):
    """Observe a missing file and a content edit that leaves length unchanged."""
    path = live.home / "report.txt"
    appears = create(live, "file", {"path": str(path), "event": "appears"})
    path.write_text(PRIVATE + "A")
    await_watch(live, appears)
    changed = create(live, "file", {"path": str(path), "event": "hash_changed"})
    path.write_text(PRIVATE + "B")
    await_watch(live, changed)
    assert wait_for(lambda: notice_texts(live, OWNER, changed), 10)
    assert PRIVATE not in json.dumps(watch_row(live, changed))
    assert PRIVATE not in json.dumps(notice_texts(live, OWNER, changed))


def test_d10_file_watch_refuses_secret_and_symlink_escape(api, tmp_path):
    """Reject protected files and paths resolving outside the owner's root."""
    outside = tmp_path / "outside.txt"
    outside.write_text(PRIVATE)
    link = api.home / "linked.txt"
    link.symlink_to(outside)
    secret = api.home / ".env"
    secret.write_text("TOKEN=" + PRIVATE)
    for path in (link, secret):
        status, _, body = register(api, "file", {"path": str(path), "event": "hash_changed"})
        assert status == 409, (status, body)
        assert PRIVATE.encode() not in body
    assert api.get_json(WATCHES) == []


def git(repo, *args):
    """Run fixture setup Git commands against one isolated repository."""
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Watcher Test", "-c", "user.email=watcher@example.test", *args],
        text=True,
    ).strip()


@needs_screen
def test_d11_git_watch_matches_ancestry_tag_and_clean_transitions(live):
    """Observe commit ancestry, tag identity, merging and removal of dirty work."""
    repo = live.home / "repository"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    tracked = repo / "work.txt"
    tracked.write_text("base\n")
    git(repo, "add", "work.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "tag", "release")
    git(repo, "switch", "-c", "source")
    tracked.write_text("descendant\n")
    ancestry = create(live, "git", {"path": str(repo), "event": "new_commits", "ref": "source"})
    tag = create(live, "git", {"path": str(repo), "event": "ref_changed", "ref": "refs/tags/release"})
    git(repo, "commit", "-am", "descendant")
    merged = create(live, "git", {"path": str(repo), "event": "merged", "ref": "source", "base": "main"})
    git(repo, "tag", "-f", "release")
    git(repo, "branch", "-f", "main", "source")
    for watch in (ancestry, tag, merged):
        await_watch(live, watch)

    tracked.write_text("dirty\n")
    clean = create(live, "git", {"path": str(repo), "event": "clean"})
    tracked.write_text("descendant\n")
    await_watch(live, clean)
    assert git(repo, "branch", "--show-current") == "source"
    assert git(repo, "status", "--porcelain", "--untracked-files=no") == ""


@needs_screen
def test_d14_session_checks_require_new_peer_transitions(live):
    """Baseline the idle peer and count only a subsequent completed turn."""
    _, _, peer = mcp_session(live, PEER)
    assert live.post_json("/api/graph/edges", {"a": OWNER, "b": PEER})[0] == 200
    session_action(live, PEER, "send", {"text": "old completed turn"})
    assert wait_for(lambda: any("old completed turn" in text for text in lines(live, f"flotilla_{PEER}")), 8)
    assert live.wait_session(PEER, {"status": "idle"})
    idle = create(live, "session", {"peer": PEER, "event": "idle"})
    finished = create(live, "session", {"peer": PEER, "event": "turn_finished"})
    timer_fence(live, 1)
    assert watch_row(live, idle)["fires"] == watch_row(live, finished)["fires"] == 0
    held_turn(live, PEER)
    assert watch_row(live, idle)["state"] == "active"
    live.sdk_op(peer.sid, {"op": "release"})
    await_watch(live, idle)
    await_watch(live, finished)


def hook_request(server, hook, token=None, body=None, *, board_auth=False):
    """Send an isolated callback with caller-selected authentication."""
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return server.request("POST", hook["path"], body, headers, auth=board_auth)[0]


@needs_screen
def test_d15_concurrent_webhooks_match_once_without_leaking_secret_or_body(live):
    """A one-use capability consumes only one valid request and survives replay."""
    watch = create(live, "webhook", {})
    hook = watch["hook"]
    token = hook["token"]
    assert hook["path"] == f"{WATCHES}/{watch['id']}/hook"
    assert live.http(WATCHES, auth=False)[0] == 401
    assert hook_request(live, hook) == 404
    assert hook_request(live, hook, "incorrect") == 404
    assert hook_request(live, hook, board_auth=True) == 404
    assert watch_row(live, watch)["fires"] == 0
    assert "hook" not in watch_row(live, watch)

    barrier = threading.Barrier(2)

    def invoke():
        barrier.wait(timeout=5)
        return hook_request(live, hook, token, body={"untrusted": PRIVATE})

    with ThreadPoolExecutor(max_workers=2) as workers:
        calls = [workers.submit(invoke) for _ in range(2)]
        assert sorted(future.result(timeout=12) for future in calls) == [204, 404]
    await_watch(live, watch)
    assert wait_for(lambda: notice_texts(live, OWNER, watch), 10)
    assert len(watch_events(live, "watch_result", watch)) == 1
    live.stop_server()
    start(live)
    assert hook_request(live, hook, token) == 404
    access = live.state / "access.log"
    assert access.is_file()
    for data in (
        json.dumps(live.events()),
        json.dumps(live.get_json(WATCHES)),
        json.dumps(notice_texts(live, OWNER, watch)),
        access.read_text(),
    ):
        assert token not in data
        assert PRIVATE not in data


@needs_screen
def test_d15_canceled_or_expired_webhook_cannot_match(live):
    """Reject valid secrets on callbacks whose registration is no longer active."""
    canceled = create(live, "webhook", {})
    assert cancel(live, canceled)["state"] == "canceled"
    expiring = create(live, "webhook", {}, minutes=0.03)
    await_watch(live, expiring, state="expired", fires=0)
    for watch in (canceled, expiring):
        assert hook_request(live, watch["hook"], watch["hook"]["token"]) == 404
        assert watch_row(live, watch)["fires"] == 0


@needs_screen
def test_d16_probe_replay_preserves_sample_interval(mc):
    """Keep a sampled probe active and defer its next eligible observation after restart."""
    assert INTERVALS["probe"] == 30
    advance = watcher_clock(mc)
    env = {"PYTHONPATH": str(mc.base)}
    start(mc, **env)
    mcp_session(mc, OWNER, "--dir", str(mc.home))
    path = mc.home / "metric.txt"
    path.write_text("x")
    watch = create(mc, "probe", {"check": "file_size_at_least", "path": str(path), "threshold": 2})
    assert wait_for(
        lambda: any(ev.get("cursor", {}).get("true") is False for ev in watch_events(mc, "watch_observed", watch)), 15
    )
    observations = watch_events(mc, "watch_observed", watch)
    next_probe = observations[0]["next_probe_at"]
    assert next_probe == WATCH_START.timestamp() + 30
    original = watch_row(mc, watch)
    assert (original["state"], original["fires"]) == ("active", 0)

    mc.stop_server()
    path.write_text("xx")
    start(mc, **env)
    timer_fence(mc, 29, advance)
    clock = mc.base / "watch-time"
    assert float(clock.read_text()) == next_probe - 1
    assert watch_row(mc, watch) == original
    assert watch_events(mc, "watch_observed", watch) == observations
    assert watch_events(mc, "watch_result", watch) == []

    advance(1)
    assert float(clock.read_text()) == next_probe
    await_watch(mc, watch, timeout=40)


@needs_screen
def test_d16_probe_validates_builtin_targets_and_thresholds(live):
    """Allow a bounded read of a regular file and reject unsupported probe shapes."""
    path = live.home / "probe.txt"
    path.write_text("12345")
    valid = {"check": "file_size_at_least", "path": str(path), "threshold": 5}
    for params in (
        {**valid, "command": "echo unwanted"},
        {**valid, "url": "https://example.test/"},
        {**valid, "threshold": True},
        {**valid, "threshold": "5"},
        {"check": "process_cpu_at_most", "path": str(path), "threshold": 1},
        {"check": "unknown", "path": str(path), "threshold": 1},
    ):
        status, _, body = register(live, "probe", params)
        assert status in (409, 422), (status, body)
    watch = create(live, "probe", valid)
    await_watch(live, watch)


def test_d17_doing_and_global_watches_expose_same_cancellation(api):
    """Provide the refreshable lists used by Doing and the global Watches view."""
    watch = create(api, "timer", {"delay_seconds": 60})
    params = ("kind", "state", "deadline", "fires")

    def snapshot():
        global_row = watch_row(api, watch)
        doing_rows = api.get_json(f"/api/sessions/{OWNER}/doing")["watches"]
        doing_row = next(row for row in doing_rows if row["id"] == watch["id"])
        assert {k: global_row[k] for k in params} == {k: doing_row[k] for k in params}
        return doing_row["state"]

    assert snapshot() == "active"
    assert cancel(api, watch)["state"] == "canceled"
    assert snapshot() == "canceled"


@contextmanager
def http_service(server, response):
    """Offer TLS on loopback and route fixed service DNS there inside scratch serve."""
    calls = []

    class ServiceHandler(BaseHTTPRequestHandler):
        """Return synthetic service JSON and record exactly what crossed HTTP."""

        def log_message(self, *_):
            """Keep routine fake API traffic out of the test output."""

        def reply(self):
            """Record the request and write the caller's configured response."""
            path = urlsplit(self.path)
            headers = dict(self.headers.items())
            status, value = response(path)
            calls.append((self.command, path, headers))
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                pass

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = reply

    cert = server.base / "watcher-fake-cert.pem"
    key = server.base / "watcher-fake-key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=slack.com",
            "-addext",
            "subjectAltName=DNS:slack.com,DNS:gitlab.example.test",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_context.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.2", 0), ServiceHandler) as listener:
        listener.socket = ssl_context.wrap_socket(listener.socket, server_side=True)
        worker = threading.Thread(target=listener.serve_forever, daemon=True)
        worker.start()
        (server.base / "sitecustomize.py").write_text(
            "import socket\n"
            "import ssl\n"
            "hosts = ('slack.com', 'gitlab.example.test')\n"
            f"verify = ssl.create_default_context(cafile={str(cert)!r})\n"
            "_real_getaddrinfo = socket.getaddrinfo\n"
            "def test_getaddrinfo(host, port, *args, **kwargs):\n"
            "    if isinstance(host, bytes):\n"
            "        host = host.decode('ascii')\n"
            "    if host in hosts:\n"
            "        host = '127.0.0.2'\n"
            "    elif host not in (None, 'localhost', '127.0.0.1', '127.0.0.2', '::1'):\n"
            "        raise socket.gaierror('external DNS disabled by watch test')\n"
            "    return _real_getaddrinfo(host, port, *args, **kwargs)\n"
            "socket.getaddrinfo = test_getaddrinfo\n"
            "def with_fixture_port(connect):\n"
            "    def connect_to_fixture(sock, address):\n"
            "        if isinstance(address, tuple) and address[0] == '127.0.0.2':\n"
            f"            address = ('127.0.0.2', {listener.server_port})\n"
            "        return connect(sock, address)\n"
            "    return connect_to_fixture\n"
            "socket.socket.connect = with_fixture_port(socket.socket.connect)\n"
            "socket.socket.connect_ex = with_fixture_port(socket.socket.connect_ex)\n"
            "def with_fixture_verify(wrap):\n"
            "    def wrap_with_verify(context, *args, server_hostname=None, **kwargs):\n"
            "        name = server_hostname.decode('ascii') if isinstance(server_hostname, bytes) else server_hostname\n"
            "        if name in hosts:\n"
            "            context = verify\n"
            "        return wrap(context, *args, server_hostname=server_hostname, **kwargs)\n"
            "    return wrap_with_verify\n"
            "ssl.SSLContext.wrap_socket = with_fixture_verify(ssl.SSLContext.wrap_socket)\n"
            "ssl.SSLContext.wrap_bio = with_fixture_verify(ssl.SSLContext.wrap_bio)\n"
        )
        env = {
            "PYTHONPATH": str(server.base),
            "NO_PROXY": "*",
            "GITLAB_URL": "https://gitlab.example.test",
            "GITLAB_TOKEN": "fixture-gitlab-token",
            "SLACK_BOT_TOKEN": "fixture-slack-token",
        }
        try:
            yield env, calls
        finally:
            listener.shutdown()
            worker.join(timeout=3)


@needs_screen
def test_d12_gitlab_pipeline_recovers_and_notes_start_at_cursor(mc):
    """Use only the configured origin, recover from HTTP 503 and ignore existing notes."""
    old_note = {"id": 40, "body": PRIVATE, "created_at": "2026-01-01T00:00:00Z", "system": False}
    pipeline_reads = 0
    notes = [old_note]
    pipeline_path = "/api/v4/projects/13/pipelines/72"
    notes_path = "/api/v4/projects/13/merge_requests/8/notes"

    def response(path):
        """Return a retryable pipeline result and a mutable MR note history."""
        nonlocal pipeline_reads
        if path.path == pipeline_path:
            pipeline_reads += 1
            if pipeline_reads == 1:
                return 503, {"message": PRIVATE}
            return 200, {"id": 72, "status": "success"}
        if path.path == notes_path:
            return 200, list(notes)
        return 404, {"message": "unexpected service path"}

    with http_service(mc, response) as (env, calls):
        assert INTERVALS["gitlab"] == 30
        advance = watcher_clock(mc)
        start(mc, **env)
        mcp_session(mc, OWNER)
        pipeline = create(mc, "gitlab", {"project": "13", "event": "pipeline", "id": 72, "status": "success"})
        comments = create(mc, "gitlab", {"project": "13", "event": "mr_comment", "id": 8})
        assert wait_for(lambda: watch_events(mc, "watch_observed", comments), 45)
        assert watch_row(mc, comments)["fires"] == 0
        assert wait_for(lambda: pipeline_reads == 1, 45)
        created = WATCH_START + timedelta(seconds=1)
        notes.append({**old_note, "id": 41, "created_at": created.isoformat()})
        advance(30)
        await_watch(mc, pipeline, timeout=45)
        await_watch(mc, comments, timeout=45)
        assert pipeline_reads >= 2
        assert {path.path for _, path, _ in calls} == {pipeline_path, notes_path}
        for method, _, headers in calls:
            normalized = {key.lower(): value for key, value in headers.items()}
            assert method == "GET"
            assert normalized["host"] == "gitlab.example.test"
            assert (
                normalized.get("private-token") == env["GITLAB_TOKEN"]
                or normalized.get("authorization") == f"Bearer {env['GITLAB_TOKEN']}"
            )
        assert env["GITLAB_TOKEN"] not in json.dumps(mc.events())
        assert PRIVATE not in json.dumps(mc.events())


@needs_screen
def test_d13_slack_thread_cursor_filters_and_replays_without_duplicate(mc):
    """Filter thread replies by exact author and regex, preserving the cursor on restart."""
    root = "1767225600.000000"
    path_expected = "/api/conversations.replies"
    messages = [{"ts": root, "thread_ts": root, "user": "U123456", "text": f"ready {PRIVATE}"}]

    reply_ts = WATCH_START.timestamp()

    def reply(**fields):
        """Return a fresh thread reply using Slack's decimal epoch timestamp."""
        nonlocal reply_ts
        reply_ts += 1
        return {**messages[0], "ts": f"{reply_ts:.6f}", **fields}

    def response(path):
        """Return a Slack thread, preserving full timestamp strings."""
        if path.path == path_expected:
            return 200, {"ok": True, "messages": list(messages), "has_more": False}
        return 200, {"ok": False, "error": "method_not_supported"}

    with http_service(mc, response) as (env, calls):
        assert INTERVALS["slack"] == 60
        advance = watcher_clock(mc)
        start(mc, **env)
        mcp_session(mc, OWNER)
        watch = create(
            mc,
            "slack",
            {"channel": "C123456", "thread_ts": root, "user": "U123456", "pattern": "^ready"},
            max_fires=2,
            minutes=8,
        )
        assert wait_for(lambda: watch_events(mc, "watch_observed", watch), 75)
        assert watch_row(mc, watch)["fires"] == 0

        prior_observations = len(watch_events(mc, "watch_observed", watch))
        messages.extend([reply(user="U1234567"), reply(text="almost ready")])
        advance(60)
        assert wait_for(lambda: len(watch_events(mc, "watch_observed", watch)) > prior_observations, 75, 0.2)
        assert watch_row(mc, watch)["fires"] == 0
        messages.append(reply())
        advance(60)
        await_watch(mc, watch, state="active", fires=1, timeout=75)
        mc.stop_server()
        before = len(calls)
        start(mc, **env)
        assert wait_for(lambda: len(calls) > before, 75, 0.2)
        timer_fence(mc, 1, advance)
        assert watch_row(mc, watch)["fires"] == 1
        messages.append(reply())
        advance(59)
        await_watch(mc, watch, state="matched", fires=2, timeout=75)
        assert all(path.path == path_expected for _, path, _ in calls)
        for _, _, headers in calls:
            normalized = {key.lower(): value for key, value in headers.items()}
            assert normalized["authorization"] == f"Bearer {env['SLACK_BOT_TOKEN']}"
        assert env["SLACK_BOT_TOKEN"] not in json.dumps(mc.events())
        assert PRIVATE not in json.dumps(mc.events())


@needs_screen
def test_d2_d5_d16_late_http_cannot_beat_cancel_or_expiry_and_does_not_block_timer(mc):
    """Hold checker responses while a timer fires, then resolve after terminal transitions."""
    release = threading.Event()
    entered = {"/3": threading.Event(), "/4": threading.Event()}

    def response(path):
        """Hold the first request before returning a matching status."""
        key = "/" + path.path.rsplit("/", 1)[-1]
        if key not in entered:
            return 404, {}
        entered[key].set()
        release.wait(timeout=8)
        return 200, {"status": "success"}

    with http_service(mc, response) as (env, _):
        start(mc, **env)
        mcp_session(mc, OWNER)

        def pipeline(number, minutes):
            return create(
                mc, "gitlab", {"project": "13", "event": "pipeline", "id": number, "status": "success"}, minutes=minutes
            )

        try:
            canceled = pipeline(3, 2)
            expiring = pipeline(4, 0.07)
            assert all(signal.wait(5) for signal in entered.values())
            assert cancel(mc, canceled)["state"] == "canceled"
            timer = create(mc, "timer", {"delay_seconds": 0.5})
            await_watch(mc, timer, timeout=4)
            assert not release.is_set()
            deadline = datetime.fromisoformat(expiring["deadline"]).timestamp()
            time.sleep(max(0, deadline - time.time() + 0.05))
        finally:
            release.set()
        await_watch(mc, expiring, state="expired", fires=0, timeout=10)
        timer_fence(mc, 1)
        assert watch_row(mc, canceled)["state"] == "canceled"
        assert watch_row(mc, canceled)["fires"] == 0
        assert watch_row(mc, expiring)["state"] == "expired"
        assert watch_row(mc, expiring)["fires"] == 0
        assert watch_events(mc, "watch_result", canceled) == []


@needs_screen
def test_d3_rejected_runner_delivery_remains_pending_across_restart(live):
    """Retry the same watcher occurrence after the runner rejects delivery."""
    from test_background_tool import proxied

    conversation = live.board()["sessions"][OWNER]["session_id"]
    (proxy,) = proxied(live, [conversation], answers={"peer": {"ok": False, "error": "runner reloading"}})
    try:
        watch = create(live, "timer", {"delay_seconds": 0.5})
        await_watch(live, watch)

        def attempts():
            """Return only peer requests for the specific watch occurrence."""
            return [request for request in proxy.ops("peer") if request.get("meta", {}).get("id") == watch["id"]]

        assert wait_for(attempts, 12)
        first = attempts()[0]["meta"]
        assert {k: first[k] for k in ("kind", "id", "state")} == {
            "kind": "watch",
            "id": watch["id"],
            "state": "matched",
        }
        assert watch_events(live, "watch_notified", watch) == []
        assert notice_texts(live, OWNER, watch) == []
        live.stop_server()
        before = len(attempts())
        proxy.answers.pop("peer")
        start(live)
        assert wait_for(lambda: notice_texts(live, OWNER, watch), 16)
        assert attempts()[before]["meta"] == first
        assert wait_for(lambda: watch_events(live, "watch_notified", watch), 10)
        assert len(watch_events(live, "watch_result", watch)) == 1
        assert len(notice_texts(live, OWNER, watch)) == 1
    finally:
        proxy.close()


@needs_screen
@pytest.mark.parametrize("send_input", [False, True], ids=["watch-wakes-owner", "queued-input-cancels"])
def test_d3_d5_hibernated_owner_uses_guarded_wake_path(mc, send_input):
    """Wake a sleeping owner for a result or cancel when its user input is queued."""
    from test_auto_hibernate_serve import configure, sleeping, start_hibernate

    start_hibernate(mc)
    mcp_session(mc, OWNER)
    configure(mc, True)
    sleeping(mc, OWNER)
    watch = create(mc, "timer", {"delay_seconds": 30 if send_input else 0.5, "cancel_on_input": True})
    if send_input:
        assert session_action(mc, OWNER, "send", {"text": "input during hibernation"})["state"] == "queued"
        await_watch(mc, watch, state="canceled", fires=0)
        assert watch_events(mc, "watch_result", watch) == []
    else:
        await_watch(mc, watch)
        assert wait_for(lambda: notice_texts(mc, OWNER, watch), 16)
        assert 'state="matched"' in notice_texts(mc, OWNER, watch)[0]
    assert mc.wait_session(OWNER, {"running": True, "hibernated": False})


@needs_screen
def test_d10_stable_file_requires_unchanged_size_and_mtime_across_observations(live):
    """Reset the stability interval after a same-size modification."""
    import os

    path = live.home / "stable.txt"
    path.write_text("before")
    watch = create(live, "file", {"path": str(path), "event": "stable", "seconds": 2})
    initial_mtime = path.stat().st_mtime_ns
    path.write_text("edited")
    os.utime(path, ns=(initial_mtime, initial_mtime + 1_000_000_000))
    timer_fence(live, 0.5)
    assert watch_row(live, watch)["fires"] == 0
    await_watch(live, watch)


WATCH_BROWSER = """
import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { chromiumExecutable, loadPlaywright } from './e2e/phone-shake.mjs';

process.env.FLOTILLA_MOCK = '1';
const server = await createServer({
  cacheDir: process.argv[1],
  logLevel: 'error',
  server: { host: '127.0.0.1', port: 0 },
});
const { chromium } = await loadPlaywright();
const browser = await chromium.launch({ executablePath: chromiumExecutable(), args: ['--no-sandbox'] });
const row = {
  id: 'w101', session: 'w1', kind: 'timer', fires: 1, max_fires: 2, state: 'active',
  created_at: '2026-01-10T12:15:00Z', deadline: '2026-01-10T13:15:00Z',
  params: { delay_seconds: 30, interval_seconds: 60 },
};

try {
  await server.listen();
  const base = server.resolvedUrls.local[0];
  const page = await browser.newPage({ viewport: { width: 1550, height: 950 } });
  page.setDefaultTimeout(7500);
  const legacyBoard = await (await page.request.get(base + 'api/board')).json();
  delete legacyBoard.watches;
  for (const session of Object.values(legacyBoard.sessions)) delete session.watches;
  const legacyDoing = await (await page.request.get(base + 'api/sessions/w1/doing')).json();
  delete legacyDoing.watches;
  const history = ['matched', 'failed', 'expired', 'matched'].map((state, index) => ({
    ...row, kind: 'file', id: 'old-' + index, state,
  }));
  let state = null;
  const watches = () => state ? [...history, { ...row, state }] : [];
  let mutations = [];
  let pageErrors = [];
  page.on('pageerror', error => pageErrors.push(error.message));
  await page.route('**/api/board', route => route.fulfill({ json: legacyBoard }));
  await page.route('**/api/sessions/w1/doing', route => route.fulfill({
    json: state ? { ...legacyDoing, watches: watches() } : legacyDoing,
  }));
  await page.route('**/api/watches*', route => route.fulfill({
    json: watches(),
  }));
  await page.route('**/api/watches/w101', route => {
    mutations.push(route.request().method());
    state = 'canceled';
    return route.fulfill({ json: { ...row, state } });
  });
  const control = page.getByRole('button', { name: 'Cancel watch w101', exact: true });
  await page.goto(base + 'watches', { waitUntil: 'domcontentloaded' });
  await page.getByText('Watches', { exact: true }).filter({ visible: true }).first().waitFor();
  assert.equal(await control.count(), 0);
  assert.deepEqual(pageErrors, []);

  state = 'active';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.getByText(/^timer$/i).filter({ visible: true }).first().waitFor();
  await control.waitFor();
  assert.equal(await control.count(), 1);
  await page.getByText('1/2 fires', { exact: true }).filter({ visible: true }).first().waitFor();
  await page.getByText('Finished (4)', { exact: true }).waitFor();
  const files = page.getByText('file', { exact: true }).filter({ visible: true });
  assert.equal(await files.count(), 0);
  let navigations = 0;
  page.on('framenavigated', frame => { if (frame === page.mainFrame()) navigations++; });
  await control.click();
  const finished = page.getByText('Finished (5)', { exact: true });
  await finished.waitFor();
  assert.equal(await page.getByText('w101', { exact: true }).isVisible(), false);
  await finished.click();
  assert.equal(await files.count(), 4);
  await page.getByText(/^canceled$/i).filter({ visible: true }).first().waitFor();
  assert.deepEqual(mutations, ['DELETE']);
  assert.equal(navigations, 0);
  assert.equal(await control.filter({ visible: true }).count(), 0);

  await page.goto(base + 'sessions/w1/chat', { waitUntil: 'domcontentloaded' });
  await finished.waitFor();
  assert.equal(await files.count(), 0);
  assert.equal(await page.getByText('w101', { exact: true }).isVisible(), false);
  await finished.click();
  assert.equal(await files.count(), 4);
  await page.getByText(/^timer$/i).filter({ visible: true }).first().waitFor();
  await page.getByText(/^canceled$/i).filter({ visible: true }).first().waitFor();
  assert.deepEqual(pageErrors, []);
} finally {
  await browser.close();
  await server.close();
}
"""


def test_d17_browser_cancel_refreshes_and_legacy_board_renders(tmp_path):
    """Render the global and Doing views and verify the terminal cancel control."""
    from test_phone_shake import FRONTEND, _has_chromium, _has_playwright

    if not (_has_chromium() and _has_playwright()):
        pytest.skip("Playwright Chromium required")
    result = subprocess.run(
        ["node", "--input-type=module", "-e", WATCH_BROWSER, str(tmp_path / "vite")],
        check=False,
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=35,
    )
    assert result.returncode == 0, result.stdout + result.stderr
