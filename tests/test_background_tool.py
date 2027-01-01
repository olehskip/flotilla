"""specs/background-tool.md (D1-D10): move a running foreground tool call of a Claude session to the background, by a
board button (POST /api/sessions/{n}/tools/{tool_use_id}/background) or after the board setting's minutes.

A real flotilla serve runs real runners on the SDK fake (tests/sdk_fake.py). The fake keeps a foreground Bash or Agent
call open (op "tool"), emits its task_started as the CLI does, and answers the `background_tasks` control request as
CLI 2.1.326 does (scratch/bgtool-research.md): {"backgrounded": true} for an open call whose task_started is out, then
task_updated {"is_backgrounded": true} and the call's tool_result; {"backgrounded": false} for any other id.

The auto move is driven at the runner with its op `set_auto_background {seconds}`, so a test waits seconds, not the
board's minutes; what serve sends runners is checked through a proxy on the runner socket.
"""

import asyncio
import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path

import pytest
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import events_of, held_turn, post, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from sdk_fixtures import (
    controls,
    fake_op,
    fdir,
    runner_request,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
    start,
    start_runner,
    task_message,
)
from test_safe_clear import antigravity_session

from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import CAPABILITIES, DriverError
from flotilla.drivers.claude import ClaudeDriver

MOVE_SECONDS = 0.5  # the auto timer used at the runner
LONG = 60


# ---- helpers

def open_call(f, sid, name="Bash", task_delay=0, parent=None, wait=True, **extra):
    """Have the fake claude start a foreground Bash or Agent call and keep it open; return (tool_use_id, task_id)."""
    uid = f"toolu_{uuid.uuid4().hex[:16]}"
    task_id = f"task_{uuid.uuid4().hex[:8]}"
    op = {"op": "tool", "name": name, "tool_use_id": uid, "task_id": task_id, "task_delay": task_delay,
          "parent_tool_use_id": parent, **extra}
    if name == "Bash" and "input" not in op:
        op["input"] = {"command": "python3 long.py", "description": "run the long job"}
    res = fake_op(f, sid, op, wait=wait)
    if wait:
        assert res.get("ok") is True, res
    return uid, task_id


def end_call(f, sid, uid):
    assert fake_op(f, sid, {"op": "tool_end", "tool_use_id": uid}).get("ok") is True


def bg_requests(f, sid):
    return controls(f, sid, "background_tasks")


def move(f, n, uid):
    return post(f, f"/api/sessions/{n}/tools/{uid}/background", timeout=LONG)


def entry(f, n):
    return f.board()["sessions"][n]


def doing(f, n):
    return f.get_json(f"/api/sessions/{n}/doing")


def movable(f, n):
    return entry(f, n).get("movable_tools")


def wait_movable(f, n, ids, timeout=10.0):
    """Wait until the board's movable_tools of n lists exactly these tool_use_ids; return the list."""
    def listed():
        m = movable(f, n)
        return m if m is not None and sorted(t.get("tool_use_id") for t in m) == sorted(ids) else None
    got = wait_for(listed, timeout, 0.2)
    assert got is not None, f"movable_tools of {n}: {movable(f, n)}, want ids {ids}"
    return got


def busy_with_bash(f, task_delay=0):
    """Serve, an SDK session in a held turn with an open foreground Bash call; return (name, sid, uid, task_id)."""
    start(f)
    n, sid = sdk_new(f)
    held_turn(f, n)
    uid, task_id = open_call(f, sid, task_delay=task_delay)
    return n, sid, uid, task_id


def tool_events(f, n=None):
    return [strip_ts(e) for e in events_of(f, "tool_backgrounded") if n is None or e.get("name") == n]


def setting_events(f):
    return [strip_ts(e) for e in events_of(f, "setting")]


def get_settings(f):
    return f.get_json("/api/settings")

# Additional board defaults shared by the exact settings response checks.
OTHER_DEFAULTS = {
    "resource_mode": "alert",
    "resource_warn_mem_pct": 15,
    "resource_warn_swap_gib": 8,
    "resource_warn_load": 1.5,
    "resource_warn_rss_pct": 25,
    "resource_warn_cpu_pct": 50,
    "resource_critical_mem_pct": 5,
    "resource_critical_swap_gib": 32,
    "resource_critical_load": 4,
    "resource_auto_stop": False,
    "pause_five_hour_pct": 0,
    "pause_weekly_pct": 0,
    "delegate_models": {},
    "delegate_codebase_memory": False,
    "manager_start_session": "off",
    "manager_edit_peers": "off",
    "manager_control_sessions": "off",
    "manager_forget_sessions": "off",
    "resource_oom_kill": True,
    "redirect_questions_to_manager": False,
    "redirect_approvals_to_manager": False,
    "cold_cache_guard": False,
    "cold_cache_min_tokens": 50000,
    "cold_cache_idle_seconds": 300,
    "retro_enabled": False,
    "retro_time": "08:00",
    "retro_hours": 24,
    "retro_synthesis": False,
    "retro_driver": "",
    "retro_model": "",
    "retro_telegram": False,
    "draft_wait_seconds": 60,
}


def set_minutes(f, value, timeout=30):
    return post(f, "/api/settings", {"auto_background_minutes": value}, timeout=timeout)


def set_auto(f, sid, seconds):
    reply = runner_request(f, sid, {"op": "set_auto_background", "seconds": seconds})
    assert reply.get("ok") is True, reply


class RunnerProxy:
    """Sits on a runner's socket path in front of the real socket: records every request it gets, can answer some ops
    itself (`answers`: op -> reply fields), swallow others without answering (`hang`), and go down and up again."""

    def __init__(self, path: Path, real: Path, answers=None, hang=(), before=None):
        self.path, self.real = path, real
        self.answers = answers or {}
        self.hang = set(hang)
        self.before = before
        self.requests: list[dict] = []
        self.conns: list[socket.socket] = []
        self.s = None
        self.up()

    def up(self):
        if self.path.exists():
            self.path.unlink()
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self.s.listen(16)
        self.s.settimeout(0.2)
        self.running = True
        threading.Thread(target=self._loop, args=(self.s,), daemon=True).start()

    def down(self):
        """Stop answering: close the listener and every open connection; the path no longer takes connections."""
        self.running = False
        self.s.close()
        for c in list(self.conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()
        self.conns.clear()
        if self.path.exists():
            self.path.unlink()

    def ops(self, op):
        return [r for r in list(self.requests) if r.get("op") == op]

    def _loop(self, s):
        while self.running:
            try:
                conn, _ = s.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.connect(str(self.real))
            self.conns += [conn, up]
            lock = threading.Lock()
            threading.Thread(target=self._client, args=(conn, up, lock), daemon=True).start()
            threading.Thread(target=self._pump, args=(up, conn, lock), daemon=True).start()

    def _client(self, src, up, lock):
        buf = b""
        while True:
            try:
                chunk = src.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    req = json.loads(line)
                except ValueError:
                    req = {}
                self.requests.append(req)
                op = req.get("op")
                if self.before is not None:
                    self.before(self, req)
                if op in self.hang:
                    continue
                if op in self.answers:
                    with lock:
                        try:
                            src.sendall(json.dumps({"type": "reply", "op": op, **self.answers[op]}).encode() + b"\n")
                        except OSError:
                            return
                    continue
                try:
                    up.sendall(line + b"\n")
                except OSError:
                    return
        try:
            up.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def _pump(self, src, dst, lock):
        buf = b""
        while True:
            try:
                chunk = src.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                with lock:
                    try:
                        dst.sendall(line + b"\n")
                    except OSError:
                        return
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self):
        self.down()


def proxied(f, sids, **kw) -> list[RunnerProxy]:
    """Stop serve, put a RunnerProxy in front of each runner socket, start serve again (it links through them)."""
    assert f.stop_server() == 0
    proxies = []
    for sid in sids:
        path = runner_sock(f, sid)
        real = path.with_name(f"{sid}-real.sock")
        os.rename(path, real)
        proxies.append(RunnerProxy(path, real, **kw))
    start(f)
    return proxies


# ---- D4: the capability

def test_background_tool_is_a_capability_key():
    """D4: background_tool is in drivers/base.py's capability list."""
    assert "background_tool" in CAPABILITIES


def test_background_tool_capability_per_driver():
    """D4: the claude driver declares background_tool true, antigravity false."""
    assert (ClaudeDriver.capabilities().get("background_tool"),
            AntigravityDriver.capabilities().get("background_tool")) == (True, False)


def test_base_driver_background_tool_raises_driver_error():
    """D3/Interface: a driver without the feature (antigravity, through the base method) raises DriverError from
    background_tool, as for other unsupported ops."""
    drv = AntigravityDriver(lambda _: None)
    with pytest.raises(DriverError):
        asyncio.run(drv.background_tool("toolu_x"))


def test_drivers_doc_lists_background_tool():
    """D4: docs/drivers.md's capability table names background_tool."""
    assert "background_tool" in (REPO / "docs" / "drivers.md").read_text()


@needs_screen
def test_board_carries_background_tool_capability(sdk):
    """D4: the board's capabilities of a Claude SDK session say background_tool true, of an Antigravity one false."""
    start(sdk)
    n, _ = sdk_new(sdk)
    g, _ = antigravity_session(sdk)
    b = sdk.board()["sessions"]
    assert (b[n]["capabilities"].get("background_tool"), b[g]["capabilities"].get("background_tool")) == (True, False)


# ---- D1/D2: the runner op

@needs_screen
def test_runner_op_moves_an_open_foreground_bash(sdk):
    """D1: runner op background_tool {tool_use_id} on an open foreground Bash call (task_started out) replies
    {"ok": true, "backgrounded": true}; the runner sent the CLI background_tasks with that id."""
    r = start_runner(sdk)
    try:
        uid, _ = open_call(sdk, r.sid)
        reply = runner_request(sdk, r.sid, {"op": "background_tool", "tool_use_id": uid}, timeout=30)
        assert (reply.get("ok"), reply.get("backgrounded")) == (True, True), reply
        assert bg_requests(sdk, r.sid) == [{"subtype": "background_tasks", "tool_use_id": uid}]
    finally:
        r.stop()


@needs_screen
def test_runner_op_answers_false_for_unknown_and_not_yet_started_calls(sdk):
    """D2: the runner op replies backgrounded false when the CLI answers false: an unknown id, and a Bash call whose
    task_started has not come yet (the first ~3 s)."""
    r = start_runner(sdk)
    try:
        unknown = runner_request(sdk, r.sid, {"op": "background_tool", "tool_use_id": "toolu_unknown"}, timeout=30)
        uid, _ = open_call(sdk, r.sid, task_delay=8, wait=False)
        assert wait_for(lambda: (fdir(sdk, r.sid) / "busy").read_text() == "1", 5, 0.05)
        early = runner_request(sdk, r.sid, {"op": "background_tool", "tool_use_id": uid}, timeout=30)
        assert [(unknown.get("ok"), unknown.get("backgrounded")), (early.get("ok"), early.get("backgrounded"))] == [
            (True, False), (True, False)], (unknown, early)
    finally:
        r.stop()


# ---- D1: the route

@needs_screen
def test_route_moves_a_running_foreground_bash(sdk):
    """D1: POST .../tools/{id}/background on a running Bash call answers 200 {"backgrounded": true} and the runner sent
    the control request with that id."""
    n, sid, uid, _ = busy_with_bash(sdk)
    wait_movable(sdk, n, [uid])
    assert move(sdk, n, uid) == (200, {"backgrounded": True})
    assert bg_requests(sdk, sid) == [{"subtype": "background_tasks", "tool_use_id": uid}]


@needs_screen
def test_moved_call_shows_as_background_task_and_leaves_the_activity(sdk):
    """D1 (and the activity field tool_use_id): before the move the activity is the Bash call with its tool_use_id;
    after it, the call is a background task on the board and in /doing, and the activity no longer shows it as the
    running tool."""
    n, sid, uid, task_id = busy_with_bash(sdk)
    wait_movable(sdk, n, [uid])
    act = sdk.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("tool_use_id") == uid,
                         timeout=10)["sessions"][n]["activity"]
    assert (act.get("kind"), act.get("tool"), act.get("tool_use_id")) == ("tool", "Bash", uid), act
    assert move(sdk, n, uid)[0] == 200
    b = sdk.wait_board(lambda b: any(t.get("id") == task_id for t in b["sessions"][n].get("background_tasks") or []),
                       timeout=10)
    assert [t["id"] for t in b["sessions"][n]["background_tasks"]] == [task_id]
    assert [t["id"] for t in doing(sdk, n)["background_tasks"]] == [task_id]
    wait_for(lambda: (entry(sdk, n).get("activity") or {}).get("tool_use_id") != uid, 10, 0.2)
    act = entry(sdk, n).get("activity") or {}
    assert (act.get("tool_use_id") == uid, (act.get("kind"), act.get("tool")) == ("tool", "Bash")) == (False, False), act


# ---- D2: false and errors

@needs_screen
def test_route_answers_false_for_unknown_and_finished_calls_and_logs_nothing(sdk):
    """D2/D6: an unknown id and a call that already ended answer 200 {"backgrounded": false}; no tool_backgrounded
    event is logged."""
    n, sid, uid, _ = busy_with_bash(sdk)
    end_call(sdk, sid, uid)
    assert [move(sdk, n, "toolu_nosuchcall"), move(sdk, n, uid)] == [
        (200, {"backgrounded": False}), (200, {"backgrounded": False})]
    assert [c.get("tool_use_id") for c in bg_requests(sdk, sid)] == ["toolu_nosuchcall", uid]
    assert tool_events(sdk) == []


@needs_screen
def test_route_turns_a_cli_error_into_502_with_its_message(sdk):
    """D2: the CLI answering the control request with an error gives 502 {"detail": "the agent could not move it:
    <the CLI's message>"}; the session stays running and nothing is logged."""
    n, sid, uid, _ = busy_with_bash(sdk)
    (fdir(sdk, sid) / "bg_error").write_text("Background tasks are disabled\n")
    assert move(sdk, n, uid) == (502, {"detail": "the agent could not move it: Background tasks are disabled"})
    assert entry(sdk, n)["running"] is True
    assert tool_events(sdk) == []


# ---- D3 / D3a: refusals

@needs_screen
def test_route_on_a_stopped_session_is_409_not_running(sdk):
    """D3: a session that is not running: 409 {"detail": "<n> is not running"}; nothing sent to any CLI."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert post(sdk, f"/api/sessions/{n}/stop", timeout=LONG)[0] == 200
    assert sdk.wait_session(n, {"running": False}, timeout=20)["running"] is False
    assert move(sdk, n, "toolu_abc") == (409, {"detail": f"{n} is not running"})
    assert bg_requests(sdk, sid) == []


@needs_screen
def test_route_on_an_antigravity_session_is_409_no_capability(sdk):
    """D3: a driver without the capability: 409 {"detail": "the antigravity driver cannot move a tool to the
    background"}."""
    g, _ = antigravity_session(sdk)
    assert move(sdk, g, "toolu_abc") == (409, {"detail": "the antigravity driver cannot move a tool to the background"})


@needs_screen
def test_route_on_an_unknown_session_is_404(sdk):
    """D3: an unknown session gives 404 as other session routes: {"detail": "unknown session <n>"}."""
    start(sdk)
    assert move(sdk, "nosuch", "toolu_abc") == (404, {"detail": "unknown session nosuch"})


@needs_screen
def test_route_on_a_runner_older_than_the_feature_is_409(sdk):
    """D3a: a runner whose ops don't include background_tool (it answers "unknown op background_tool"): 409
    {"detail": "the runner of <n> is older than this feature; Reload it"}."""
    start(sdk)
    n, sid = sdk_new(sdk)
    old = {"ok": False, "error": "unknown op background_tool"}
    (proxy,) = proxied(sdk, [sid], answers={"background_tool": old, "set_auto_background": {
        "ok": False, "error": "unknown op set_auto_background"}})
    try:
        assert sdk.wait_session(n, {"running": True}, timeout=20)["running"] is True
        assert move(sdk, n, "toolu_abc") == (409, {"detail": f"the runner of {n} is older than this feature; "
                                                             "Reload it"})
        assert bg_requests(sdk, sid) == []
    finally:
        proxy.close()


# ---- D6: the event

@needs_screen
def test_button_move_logs_tool_backgrounded_by_user(sdk):
    """D6: a move by the route logs {"type": "tool_backgrounded", "name", "tool_use_id", "by": "user",
    "after_seconds"}, after_seconds being how long the call had run (here 3 s, give or take)."""
    n, sid, uid, _ = busy_with_bash(sdk)
    wait_movable(sdk, n, [uid])
    time.sleep(1.5)
    assert move(sdk, n, uid) == (200, {"backgrounded": True})
    (e,) = tool_events(sdk, n)
    after = e.pop("after_seconds", None)
    assert e == {"type": "tool_backgrounded", "name": n, "tool_use_id": uid, "by": "user"}
    assert isinstance(after, (int, float)) and 1.0 <= after <= 15, after


@pytest.mark.serial
@needs_screen
def test_auto_move_logs_tool_backgrounded_by_auto(sdk):
    """D5/D6/D10: with the board setting at 1 minute (POST /api/settings, which serve pushes to the runner), a
    foreground Bash call open for a minute is moved by the runner, reported over its link and logged with "by": "auto"
    and the seconds it had run."""
    start(sdk, FLOTILLA_MINUTE_SECONDS="2")
    n, sid = sdk_new(sdk)
    assert set_minutes(sdk, 1) == (
        200,
        {"auto_background_minutes": 1, "compact_context_tokens": 0, "auto_continue": False, "continue_week_left_pct": 0, "auto_reload": False, "auto_hibernate": False, "auto_hibernate_minutes": 240, "new_message_alert": False, "new_message_alert_minutes": 5, "delegate_agy": True, "native_spawn": "allow", "guardrails": "off", "codebase_memory": True, "rtk_filter": False, **OTHER_DEFAULTS},
    )
    held_turn(sdk, n)
    uid, _ = open_call(sdk, sid)
    assert wait_for(lambda: tool_events(sdk, n), 20, 0.05), bg_requests(sdk, sid)
    assert bg_requests(sdk, sid) == [{"subtype": "background_tasks", "tool_use_id": uid}]
    (e,) = tool_events(sdk, n)
    after = e.pop("after_seconds", None)
    assert e == {"type": "tool_backgrounded", "name": n, "tool_use_id": uid, "by": "auto"}
    assert isinstance(after, (int, float)) and 1.5 <= after <= 15, after


def test_api_doc_has_the_new_events():
    """D6/D10: docs/api.md documents the tool_backgrounded and setting events."""
    text = (REPO / "docs" / "api.md").read_text()
    assert ("tool_backgrounded" in text, "auto_background_minutes" in text) == (True, True)


# ---- D5: the auto move at the runner

def wait_bg(f, sid, count=1, timeout=12.0):
    assert wait_for(lambda: len(bg_requests(f, sid)) >= count, timeout, 0.05), bg_requests(f, sid)
    return time.monotonic()


@needs_screen
def test_auto_moves_main_bash_once_n_seconds_after_task_started(sdk):
    """D5: with the runner's auto time N, a foreground Bash call of the main agent is moved with background_tasks
    {tool_use_id} no earlier than N after its task_started (here 0.6 s after the tool_use), and once only."""
    r = start_runner(sdk)
    try:
        set_auto(sdk, r.sid, MOVE_SECONDS)
        uid, _ = open_call(sdk, r.sid, task_delay=0.6)
        started = time.monotonic()  # the fake answers the op once task_started is out
        moved = wait_bg(sdk, r.sid)
        assert moved - started >= MOVE_SECONDS - 0.15, moved - started
        time.sleep(MOVE_SECONDS + 0.5)
        assert bg_requests(sdk, r.sid) == [{"subtype": "background_tasks", "tool_use_id": uid}]
    finally:
        r.stop()


@needs_screen
def test_auto_moves_a_foreground_agent_call(sdk):
    """D5: a foreground Agent call of the main agent is moved too, once."""
    r = start_runner(sdk)
    try:
        set_auto(sdk, r.sid, MOVE_SECONDS)
        uid, _ = open_call(sdk, r.sid, name="Agent")
        wait_bg(sdk, r.sid)
        time.sleep(MOVE_SECONDS + 0.5)
        assert bg_requests(sdk, r.sid) == [{"subtype": "background_tasks", "tool_use_id": uid}]
    finally:
        r.stop()


@needs_screen
def test_auto_off_moves_nothing(sdk):
    """D5: Off (0) never moves: set to N, then to 0 before any call; a call open longer than N gets no request."""
    r = start_runner(sdk)
    try:
        set_auto(sdk, r.sid, MOVE_SECONDS)
        set_auto(sdk, r.sid, 0)
        open_call(sdk, r.sid)
        time.sleep(MOVE_SECONDS + 0.6)
        assert bg_requests(sdk, r.sid) == []
    finally:
        r.stop()


@needs_screen
def test_auto_sends_nothing_for_a_call_that_ends_before_n(sdk):
    """D5: a call that ends before N gets no request."""
    r = start_runner(sdk)
    try:
        set_auto(sdk, r.sid, 1.0)
        uid, _ = open_call(sdk, r.sid)
        time.sleep(0.25)
        end_call(sdk, r.sid, uid)
        time.sleep(1.1)
        assert bg_requests(sdk, r.sid) == []
    finally:
        r.stop()


@needs_screen
def test_auto_leaves_a_subagents_own_bash_alone(sdk):
    """D5: a subagent's own Bash call (its assistant message has the subagent's parent_tool_use_id) is not moved, however
    long it runs."""
    r = start_runner(sdk)
    try:
        set_auto(sdk, r.sid, MOVE_SECONDS)
        task_message(sdk, r.sid, "task_started", "agent_bg1", task_type="local_agent", tool_use_id="toolu_agent_bg1",
                     is_backgrounded=True, description="a background subagent")
        open_call(sdk, r.sid, parent="toolu_agent_bg1")
        time.sleep(MOVE_SECONDS + 0.6)
        assert bg_requests(sdk, r.sid) == []
    finally:
        r.stop()


@needs_screen
def test_auto_time_change_applies_without_restart(sdk):
    """D5: a later set_auto_background reaches the live runner: a call open under Off is moved once the time is set,
    with no reload or restart of the CLI."""
    r = start_runner(sdk)
    try:
        uid, _ = open_call(sdk, r.sid)
        time.sleep(0.3)
        assert bg_requests(sdk, r.sid) == []
        set_auto(sdk, r.sid, MOVE_SECONDS)
        wait_bg(sdk, r.sid, timeout=MOVE_SECONDS + 8)
        assert bg_requests(sdk, r.sid) == [{"subtype": "background_tasks", "tool_use_id": uid}]
        assert (fdir(sdk, r.sid) / "starts").read_text().split() == ["new"]
    finally:
        r.stop()


# ---- D5: serve pushes the setting to runners

@needs_screen
def test_setting_change_reaches_every_running_claude_runner(sdk):
    """D5: POST /api/settings reaches each running Claude session's runner as set_auto_background {seconds: minutes *
    60} within a poll; Off as seconds 0."""
    start(sdk)
    n1, sid1 = sdk_new(sdk)
    n2, sid2 = sdk_new(sdk)
    proxies = proxied(sdk, [sid1, sid2])
    try:
        for n in (n1, n2):
            assert sdk.wait_session(n, {"running": True}, timeout=20)["running"] is True
        assert set_minutes(sdk, 3)[0] == 200
        assert wait_for(lambda: all({"op": "set_auto_background", "seconds": 180} in [
            {k: r.get(k) for k in ("op", "seconds")} for r in p.ops("set_auto_background")] for p in proxies), 10, 0.2), \
            [p.ops("set_auto_background") for p in proxies]
        assert set_minutes(sdk, 0)[0] == 200
        assert wait_for(lambda: all([r.get("seconds") for r in p.ops("set_auto_background")][-1:] == [0]
                                    for p in proxies), 10, 0.2), [p.ops("set_auto_background") for p in proxies]
    finally:
        for p in proxies:
            p.close()


@needs_screen
def test_runner_linked_later_gets_the_current_setting(sdk):
    """D5/D10: a runner serve links to after the setting was made (here: serve restarted, so also from the replayed
    log) gets set_auto_background with the current value."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert set_minutes(sdk, 5)[0] == 200
    (proxy,) = proxied(sdk, [sid])
    try:
        assert wait_for(lambda: [r.get("seconds") for r in proxy.ops("set_auto_background")][-1:] == [300], 20, 0.2), \
            proxy.ops("set_auto_background")
    finally:
        proxy.close()


@needs_screen
def test_unreachable_runner_gets_the_setting_at_its_next_link(sdk):
    """D5: a runner that cannot be reached when the setting changes gets it when serve links to it again; the POST
    does not wait for it."""
    start(sdk)
    n, sid = sdk_new(sdk)
    (proxy,) = proxied(sdk, [sid])
    try:
        assert sdk.wait_session(n, {"running": True}, timeout=20)["running"] is True
        proxy.down()
        t0 = time.monotonic()
        assert set_minutes(sdk, 2)[0] == 200
        assert time.monotonic() - t0 < 8
        time.sleep(1)
        proxy.up()
        assert wait_for(lambda: [r.get("seconds") for r in proxy.ops("set_auto_background")][-1:] == [120], 30, 0.2), \
            proxy.ops("set_auto_background")
    finally:
        proxy.close()


@needs_screen
def test_setting_post_does_not_wait_on_a_runner_that_does_not_answer(sdk):
    """D5: the push never waits on a runner (its reload lock held) more than a few seconds: with a runner that never
    answers set_auto_background, POST /api/settings still answers 200 with the new settings within 8 s."""
    start(sdk)
    n, sid = sdk_new(sdk)
    (proxy,) = proxied(sdk, [sid], hang=("set_auto_background",))
    try:
        assert sdk.wait_session(n, {"running": True}, timeout=20)["running"] is True
        t0 = time.monotonic()
        status, body = set_minutes(sdk, 10, timeout=30)
        took = time.monotonic() - t0
        assert (status, body, took < 8) == (
            200,
            {"auto_background_minutes": 10, "compact_context_tokens": 0, "auto_continue": False, "continue_week_left_pct": 0, "auto_reload": False, "auto_hibernate": False, "auto_hibernate_minutes": 240, "new_message_alert": False, "new_message_alert_minutes": 5, "delegate_agy": True, "native_spawn": "allow", "guardrails": "off", "codebase_memory": True, "rtk_filter": False, **OTHER_DEFAULTS},
            True,
        ), took
    finally:
        proxy.close()


# ---- D8: movable_tools

@needs_screen
def test_movable_tools_lists_a_running_bash_after_its_task_started(sdk):
    """D8: the board entry and /doing carry movable_tools: [] while the Bash call has no task_started yet, then
    [{"tool_use_id", "tool": "Bash", "since"}]; [] again once it ends."""
    start(sdk)
    n, sid = sdk_new(sdk)
    held_turn(sdk, n)
    assert movable(sdk, n) == []
    uid, _ = open_call(sdk, sid, task_delay=6, wait=False)
    sdk.wait_board(lambda b: (b["sessions"][n].get("activity") or {}).get("tool") == "Bash", timeout=5)
    assert movable(sdk, n) == []
    got = wait_movable(sdk, n, [uid], timeout=15)
    assert [(set(t), t["tool_use_id"], t["tool"], bool(t["since"])) for t in got] == [
        ({"tool_use_id", "tool", "since"}, uid, "Bash", True)], got
    assert doing(sdk, n)["movable_tools"] == got
    end_call(sdk, sid, uid)
    assert wait_for(lambda: movable(sdk, n) == [], 10, 0.2), movable(sdk, n)
    assert doing(sdk, n)["movable_tools"] == []


@needs_screen
def test_movable_tools_has_foreground_agent_not_a_subagents_bash(sdk):
    """D8: a foreground Agent call of the main agent is listed with tool "Agent"; the Bash call of a subagent is not."""
    start(sdk)
    n, sid = sdk_new(sdk)
    held_turn(sdk, n)
    agent_uid, _ = open_call(sdk, sid, name="Agent")
    open_call(sdk, sid, parent=agent_uid)
    got = wait_movable(sdk, n, [agent_uid])
    time.sleep(1)
    got = movable(sdk, n)
    assert [(t["tool_use_id"], t["tool"]) for t in got] == [(agent_uid, "Agent")], got


@needs_screen
def test_movable_tools_empty_after_the_move(sdk):
    """D8: once moved, the call is no longer listed."""
    n, sid, uid, _ = busy_with_bash(sdk)
    wait_movable(sdk, n, [uid])
    assert move(sdk, n, uid)[0] == 200
    assert wait_for(lambda: movable(sdk, n) == [], 10, 0.2), movable(sdk, n)


@needs_screen
def test_movable_tools_empty_without_the_capability(sdk):
    """D8: an Antigravity session's board entry and /doing have movable_tools []."""
    g, _ = antigravity_session(sdk)
    assert (entry(sdk, g).get("movable_tools"), doing(sdk, g).get("movable_tools")) == ([], [])


# ---- D10: settings

def test_settings_default_off(inproc):
    """D10 and auto-hibernate D1: GET /api/settings returns the defaults on a fresh log."""
    inproc.start_server()
    assert get_settings(inproc) == {
        "auto_background_minutes": 0,
        "compact_context_tokens": 0,
        "auto_continue": False,
        "continue_week_left_pct": 0,
        "auto_reload": False,
        "auto_hibernate": False,
        "auto_hibernate_minutes": 240,
        "new_message_alert": False,
        "new_message_alert_minutes": 5,
        "delegate_agy": True,
        "native_spawn": "allow",
        "guardrails": "off",
        "codebase_memory": True,
        "rtk_filter": False,
        **OTHER_DEFAULTS,
    }


def test_settings_post_each_choice_logs_and_answers(inproc):
    """D10: Each allowed value returns and logs the settings, and GET shows it."""
    inproc.start_server()
    logged = []
    for minutes in (0, 1, 2, 3, 5, 10):
        expected = {
            "auto_background_minutes": minutes,
            "compact_context_tokens": 0,
            "auto_continue": False,
            "continue_week_left_pct": 0,
            "auto_reload": False,
            "auto_hibernate": False,
            "auto_hibernate_minutes": 240,
            "new_message_alert": False,
            "new_message_alert_minutes": 5,
            "delegate_agy": True,
            "native_spawn": "allow",
            "guardrails": "off",
            "codebase_memory": True,
            "rtk_filter": False,
            **OTHER_DEFAULTS,
        }
        assert set_minutes(inproc, minutes) == (200, expected), minutes
        logged.append({"type": "setting", "key": "auto_background_minutes", "value": minutes})
        assert setting_events(inproc) == logged, minutes
        assert get_settings(inproc) == expected, minutes


def test_settings_post_other_values_is_422_and_changes_nothing(inproc):
    """D10: Each refused value gives 422, logs no event and leaves the setting unchanged."""
    inproc.start_server()
    assert set_minutes(inproc, 3)[0] == 200
    for bad in (4, -1, 15, "3", None, 2.5):
        assert set_minutes(inproc, bad)[0] == 422, bad
        assert (len(setting_events(inproc)), get_settings(inproc)) == (
            1,
            {"auto_background_minutes": 3, "compact_context_tokens": 0, "auto_continue": False, "continue_week_left_pct": 0, "auto_reload": False, "auto_hibernate": False, "auto_hibernate_minutes": 240, "new_message_alert": False, "new_message_alert_minutes": 5, "delegate_agy": True, "native_spawn": "allow", "guardrails": "off", "codebase_memory": True, "rtk_filter": False, **OTHER_DEFAULTS},
        ), bad


def test_settings_last_wins_and_survive_a_serve_restart(inproc):
    """D10: the last setting event wins, and replay keeps it: after a serve restart GET shows it."""
    inproc.start_server()
    assert set_minutes(inproc, 5)[0] == 200
    assert set_minutes(inproc, 1)[0] == 200
    expected = {
        "auto_background_minutes": 1,
        "compact_context_tokens": 0,
        "auto_continue": False,
        "continue_week_left_pct": 0,
        "auto_reload": False,
        "auto_hibernate": False,
        "auto_hibernate_minutes": 240,
        "new_message_alert": False,
        "new_message_alert_minutes": 5,
        "delegate_agy": True,
        "native_spawn": "allow",
        "guardrails": "off",
        "codebase_memory": True,
        "rtk_filter": False,
        **OTHER_DEFAULTS,
    }
    assert get_settings(inproc) == expected
    assert inproc.stop_server() == 0
    inproc.start_server()
    assert get_settings(inproc) == expected


# ---- D9: the docs

def test_behaviour_doc_describes_the_button_and_the_setting():
    """D9: docs/behaviour.md describes the "To background" button and the "Move a running tool to the background
    after" setting."""
    text = (REPO / "docs" / "behaviour.md").read_text()
    assert ("To background" in text, "Move a running tool to the background after" in text) == (True, True)
