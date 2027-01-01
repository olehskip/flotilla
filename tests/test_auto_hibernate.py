"""Event replay, eligibility, and presentation checks for automatic hibernation."""

import asyncio
import json
import shutil
from importlib.util import find_spec
from types import SimpleNamespace

import pytest
from board_fixtures import user_prompt
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from test_auto_continue import iso
from test_auto_reload import (
    W1,
    W2,
    _fake_link,
    _make_server,
    _session_new,
    _session_state,
    _ts,
)
from test_sessions_table import FRONTEND, NODE_PREAMBLE, needs_node

from flotilla import control
from flotilla.lifecycle import snapshots
from flotilla import server as server_module
from flotilla.drivers.base import SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, fold, resolve_renames
from flotilla.coordination.messages import epoch, stuck_reason
from flotilla.runner import Runner
from flotilla.coordination.sends import queue_send
from flotilla.safety.telegram_commands import state_text
from flotilla.infra.timing import seconds
from flotilla.lifecycle.transcripts import SessionTranscripts


def hibernate_module():
    """Load the feature while allowing all tests to collect on the baseline."""
    assert find_spec("flotilla.lifecycle.auto_hibernate") is not None, (
        "auto-hibernate policy is missing"
    )
    from flotilla.lifecycle import auto_hibernate

    return auto_hibernate


def setting(key, value, sec):
    """Build a global setting event."""
    return {"type": "setting", "key": key, "value": value, "ts": _ts(sec)}


def overrides(enabled, minutes, sec, sid=W1):
    """Build stable-ID session hibernation overrides."""
    return {
        "type": "session_hibernate_settings",
        "session": sid,
        "auto_hibernate": enabled,
        "auto_hibernate_minutes": minutes,
        "ts": _ts(sec),
    }


def sleep_event(enabled, sec, sid=W1):
    """Build a sleep or manual stop event for the named stable ID."""
    event = {
        "type": "session_hibernated",
        "session": sid,
        "hibernated": enabled,
        "reason": "idle" if enabled else "user_stop",
        "ts": _ts(sec),
    }
    if enabled:
        event["add_dirs"] = ["/work/extra"]
    return event


def test_defaults_and_enable_timestamp_respect_overrides():
    """D1/D2: per-setting inheritance preserves the time at which a policy took effect."""
    assert (
        DEFAULT_SETTINGS.get("auto_hibernate"),
        DEFAULT_SETTINGS.get("auto_hibernate_minutes"),
    ) == (False, 240)
    hibernate = hibernate_module()
    events = [
        _session_new(sec=1),
        setting("auto_hibernate", True, 2),
        _session_new(name="w2", sid=W2, conv_id="c2", sec=3),
        overrides(True, 37, 4, W2),
        setting("auto_hibernate_minutes", 60, 5),
        setting("auto_hibernate", False, 6),
        overrides(True, None, 7),
        overrides(None, None, 8),
    ]
    first = fold(events[:1])["sessions"]["w1"]
    assert {
        key: first[key]
        for key in (
            "hibernated",
            "hibernated_ts",
            "hibernated_add_dirs",
            "auto_hibernate",
            "auto_hibernate_minutes",
            "auto_hibernate_since",
        )
    } == {
        "hibernated": False,
        "hibernated_ts": None,
        "hibernated_add_dirs": None,
        "auto_hibernate": None,
        "auto_hibernate_minutes": None,
        "auto_hibernate_since": None,
    }
    configured = fold(events[:5])
    first, second = [configured["sessions"][name] for name in ("w1", "w2")]
    assert (first["auto_hibernate_since"], second["auto_hibernate_since"]) == (
        _ts(2),
        _ts(3),
    )
    assert hibernate.effective(configured, first) == (True, 60)
    assert hibernate.effective(configured, second) == (True, 37)
    assert hibernate.effective(configured, {**second, "auto_hibernate": False}) == (
        False,
        37,
    )

    disabled = fold(events[:6])
    assert disabled["sessions"]["w1"]["auto_hibernate_since"] is None
    assert disabled["sessions"]["w2"]["auto_hibernate_since"] == _ts(3)
    assert fold(events[:7])["sessions"]["w1"]["auto_hibernate_since"] == _ts(7)
    assert fold(events)["sessions"]["w1"]["auto_hibernate_since"] is None


def test_hibernation_folds_after_stop_and_resolves_rename():
    """D2: a running session cannot become sleeping, and sleep metadata follows stable IDs."""
    assert NAME_FIELDS.get("session_hibernated") == ()
    assert NAME_FIELDS.get("session_hibernate_settings") == ()
    events = [
        _session_new(sec=1),
        _session_state(sec=2),
        overrides(True, 75, 3),
        sleep_event(True, 4),
        _session_state(running=False, sec=5),
        sleep_event(True, 6),
        {"type": "session_rename", "old": "w1", "new": "renamed", "ts": _ts(7)},
    ]
    active = fold(events[:4])["sessions"]["w1"]
    assert (active["running"], active["hibernated"], active["hibernated_ts"]) == (
        True,
        False,
        None,
    )
    slept = fold(resolve_renames(events))["sessions"]["renamed"]
    assert (slept["id"], slept["hibernated"], slept["hibernated_ts"]) == (
        W1,
        True,
        _ts(6),
    )
    assert slept["hibernated_add_dirs"] == ["/work/extra"]
    assert (slept["auto_hibernate_minutes"], slept["auto_hibernate_since"]) == (
        75,
        _ts(3),
    )
    for event in (sleep_event(False, 8), _session_state(name="renamed", sec=8)):
        cleared = fold(resolve_renames([*events, event]))["sessions"]["renamed"]
        assert (
            cleared["hibernated"],
            cleared["hibernated_ts"],
            cleared["hibernated_add_dirs"],
        ) == (
            False,
            None,
            None,
        )
    forgotten = {"type": "session_forget", "name": "renamed", "ts": _ts(9)}
    assert fold(resolve_renames([*events, forgotten]))["sessions"] == {}


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    """Yield an eligible idle runner with independently controlled elapsed clocks."""
    minute = seconds("FLOTILLA_MINUTE_SECONDS", 60)
    events = [
        _session_new(),
        _session_state(),
        setting("auto_hibernate", True, 3),
        setting("auto_hibernate_minutes", 1, 4),
    ]
    server, home = _make_server(tmp_path, events, prefix="ah-")
    now_mono = 1000.0
    now_epoch = epoch(_ts(5)) + 2 * minute
    link = _fake_link(now_mono - 2 * minute)
    link.hibernate_safe = True
    link.input_queue = []
    link.add_dirs = None
    monkeypatch.setattr(server, "link", lambda name: link if name == "w1" else None)

    def eligible(session_changes=None, *, extra_epoch=0):
        session = server.log.board["sessions"]["w1"]
        return hibernate_module().eligible(
            server,
            "w1",
            {**session, **(session_changes or {})},
            now_mono,
            now_epoch + extra_epoch,
        )

    try:
        yield SimpleNamespace(
            server=server,
            link=link,
            eligible=eligible,
            now_mono=now_mono,
            now_epoch=now_epoch,
            minute=minute,
        )
    finally:
        shutil.rmtree(home)


@pytest.mark.parametrize("advertised", [None, False], ids=["missing", "false"])
def test_idle_runner_requires_hibernate_safety_capability(candidate, advertised):
    """D3: refuse idle runners that do not advertise the atomic stop safety check."""
    assert candidate.eligible() is True
    if advertised is None:
        del candidate.link.hibernate_safe
    else:
        candidate.link.hibernate_safe = advertised
    assert candidate.eligible() is False


def test_idle_clocks_must_each_reach_the_threshold(candidate):
    """D3: reconnect, enable, current conversation, and send times each delay hibernation."""
    item = candidate
    assert item.eligible() is True
    item.link.idle_since = item.now_mono - item.minute + 0.1
    assert item.eligible() is False
    item.link.idle_since = item.now_mono - item.minute
    assert item.eligible() is True

    recent = iso(item.now_epoch - item.minute / 2)
    for field in ("auto_hibernate_since", "started"):
        assert item.eligible({field: recent}) is False, field
        assert item.eligible({field: iso(item.now_epoch - item.minute)}) is True, field

    path = item.server.config.claude_home / "projects" / "x" / "conv-1.jsonl"
    path.write_text(json.dumps(user_prompt(recent, "recent message")) + "\n")
    transcripts = SessionTranscripts(item.server.config.claude_home, "conv-1")
    transcripts.update(item.server.config.harness)
    item.server.transcripts["conv-1"] = transcripts
    assert item.eligible() is False
    assert item.eligible(extra_epoch=item.minute) is True

    item.server.log.append(
        {"type": "user_send", "id": "u1", "to": W1, "text": "later", "ts": _ts(5)}
    )
    item.server.log.append(
        {
            "type": "user_send_state",
            "id": "u1",
            "state": "sent",
            "ts": iso(item.now_epoch),
        }
    )
    assert item.eligible() is False
    assert item.eligible(extra_epoch=item.minute) is True


def test_idle_runner_work_and_transition_gates(candidate, monkeypatch):
    """D3: active work, unsettled runner state, and lifecycle actions each disqualify an idle row."""
    item = candidate
    assert item.eligible() is True
    for changes in (
        {"running": False},
        {"kind": "screen"},
        {"hibernated": True},
        {"status": "waiting"},
        {"auto_hibernate": False},
    ):
        assert item.eligible(changes) is False, changes

    for key, value in {
        "connected": False,
        "busy": True,
        "phase": "typing",
        "idle_since": None,
        "questions": {"q1": {"id": "q1"}},
        "input_queue": [{"kind": "user", "ref": "u1"}],
        "reload_work": 1,
        "background_tasks": [{"id": "b1", "kind": "shell"}],
        "running_subagents": ["a1"],
    }.items():
        with monkeypatch.context() as patch:
            patch.setattr(item.link, key, value)
            assert item.eligible() is False, key

    item.link.reload_work_known = False
    assert (
        item.eligible() is True
    )  # Claude advertises subagents and this runner knows its tasks.
    item.link.tasks_known = False
    assert item.eligible() is False
    item.link.reload_work_known = True
    for attr, value in {
        "busy": {"w1": "stop"},
        "reloading": {"w1"},
        "compact_pending": {"w1"},
        "continue_pending": {"w1"},
        "wake_tasks": {W1: object()},
        "auto_hibernate_backoff": {W1: item.now_mono + 1},
    }.items():
        with monkeypatch.context() as patch:
            patch.setattr(item.server, attr, value)
            assert item.eligible() is False, attr

    item.server.log.pending_switches[W1] = {}
    assert item.eligible() is False
    del item.server.log.pending_switches[W1]
    assert item.eligible() is True


def test_idle_runner_pending_delivery_questions_and_tracked_run(candidate):
    """D3: only the target's unresolved questions, pending deliveries, and active runs block sleep."""
    item = candidate
    board = item.server.log.board
    assert item.eligible() is True
    item.server.log.append(
        {"type": "user_send", "id": "u1", "to": W1, "text": "hi", "ts": _ts(5)}
    )
    assert item.eligible() is False
    item.server.log.append(
        {"type": "user_send_state", "id": "u1", "state": "cancelled", "ts": _ts(6)}
    )
    assert item.eligible() is True

    item.server.pending_alerts.append(
        {"to": W2, "kind": "summary", "text": "other", "ids": []}
    )
    assert item.eligible() is True
    item.server.pending_alerts.append(
        {"to": W1, "kind": "summary", "text": "mine", "ids": []}
    )
    assert item.eligible() is False
    item.server.pending_alerts.clear()
    item.server.pending_redeliveries["m1"] = {"session": W1}
    assert item.eligible() is False
    item.server.pending_redeliveries.clear()

    item.server.log.append(
        {
            "type": "user_question",
            "id": "q1",
            "session": W1,
            "question": "Which plan?",
            "options": None,
            "multi": False,
            "ts": _ts(7),
        }
    )
    assert item.eligible() is False
    item.server.log.append(
        {"type": "user_answer", "id": "q1", "answer": "A", "ts": _ts(8)}
    )
    assert item.eligible() is True

    item.server.log.append(
        {
            "type": "run_track",
            "id": "r1",
            "session": W1,
            "name": "job",
            "log": "/scratch/run.log",
            "pid": None,
            "stall_minutes": 15,
            "ts": _ts(9),
        }
    )
    for state in ("running", "paused", "stalled"):
        board["runs"]["r1"]["state"] = state
        assert item.eligible() is False, state
    board["runs"]["r1"]["state"] = "ended"
    assert item.eligible() is True


def test_sleeping_receiver_text_distinguishes_queued_messages():
    """D10: sleeping and waking text distinguish a dormant receiver from a manually stopped one."""
    board = fold([_session_new(), _session_state(running=False)])
    receiver = board["sessions"]["w1"]
    receiver["hibernated"] = True
    assert state_text(receiver) == "sleeping"
    now = epoch(_ts(20))
    assert stuck_reason("w1", "m1", board, now) == "receiver sleeping"
    assert (
        stuck_reason("w1", "m1", board, now, pending_redelivery=True)
        == "waking receiver"
    )
    board["peer_queue"]["m1"] = {"session": W1, "to": "w1"}
    assert stuck_reason("w1", "m1", board, now) == "waking receiver"
    receiver["hibernated"] = False
    assert state_text(receiver) == "stopped"
    assert stuck_reason("w1", "m1", board, now) == "receiver stopped"


@needs_node
def test_frontend_session_state_and_waking_status():
    """D11: shared frontend state labels preserve sleeping and identify a waking session."""
    result = run_node_eval(
        NODE_PREAMBLE
        + r"""
const dir = path.join(__dirname, "src/entities/sessions");
const cells = loadModule(path.join(dir, "cells.tsx"));
const model = loadModule(path.join(dir, "model.ts"));
const sleeping = { running: false, hibernated: true, status: "idle" };
console.log(JSON.stringify({
  options: cells.SESSION_STATES,
  states: [
    cells.sessionState({ ...sleeping, running: true }),
    cells.sessionState(sleeping),
    cells.sessionState({ ...sleeping, hibernated: false }),
  ],
  waking: model.sessionStatusInfo({ ...sleeping, waking: true }),
}));
""",
        FRONTEND,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "options": ["running", "sleeping", "stopped"],
        "states": ["running", "sleeping", "stopped"],
        "waking": {"label": "waking", "color": "processing", "tips": []},
    }


ACTIONS = st.lists(
    st.tuples(
        st.sampled_from(
            ("setting", "minutes", "override", "sleep", "state", "rename", "forget")
        ),
        st.booleans(),
        st.one_of(st.none(), st.integers(min_value=1, max_value=10080)),
    ),
    min_size=1,
    max_size=30,
)


@given(actions=ACTIONS)
def test_property_event_replay_preserves_sleep_invariants(actions):
    """D12: replay, rename, and resume preserve stable hibernation state over generated events."""
    hibernate = hibernate_module()
    events = [_session_new()]
    name = "w1"
    for sec, (action, enabled, minutes) in enumerate(actions, 2):
        if action == "setting":
            event = setting("auto_hibernate", enabled, sec)
        elif action == "minutes":
            event = setting("auto_hibernate_minutes", minutes or 240, sec)
        elif action == "override":
            event = overrides(enabled if minutes is not None else None, minutes, sec)
        elif action == "sleep":
            event = sleep_event(enabled, sec)
        elif action == "state":
            event = _session_state(name=name, running=enabled, sec=sec)
        elif action == "rename":
            replacement = f"w{sec}"
            event = {
                "type": "session_rename",
                "old": name,
                "new": replacement,
                "ts": _ts(sec),
            }
            before = fold(resolve_renames(events))["sessions"].get(name)
            events.append(event)
            after = fold(resolve_renames(events))["sessions"].get(replacement)
            fields = (
                "hibernated",
                "hibernated_ts",
                "hibernated_add_dirs",
                "auto_hibernate",
                "auto_hibernate_minutes",
                "auto_hibernate_since",
            )
            if before is not None:
                assert {key: after[key] for key in fields} == {
                    key: before[key] for key in fields
                }
            name = replacement
            continue
        else:
            event = {"type": "session_forget", "name": name, "ts": _ts(sec)}
        events.append(event)
        board = fold(resolve_renames(events))
        assert board == fold(resolve_renames(events))
        session = board["sessions"].get(name)
        if session is None:
            continue
        enabled, minutes = hibernate.effective(board, session)
        settings = board["settings"]
        assert 1 <= minutes <= 10080
        expected_minutes = session["auto_hibernate_minutes"]
        if expected_minutes is None:
            expected_minutes = settings["auto_hibernate_minutes"]
        assert minutes == expected_minutes
        expected_enabled = session["auto_hibernate"]
        if expected_enabled is None:
            expected_enabled = settings["auto_hibernate"]
        assert enabled is expected_enabled
        if session["running"]:
            assert (session["hibernated"], session["hibernated_ts"]) == (False, None)
        assert hibernate.is_sleeping(session) is (
            not session["running"] and session["hibernated"]
        )
        assert hibernate.is_sleeping({**session, "kind": "screen"}) is False


@pytest.mark.parametrize("kind", ["input", "question"])
@pytest.mark.parametrize("arrives_during_check", [False, True])
def test_atomic_runner_stop_refuses_pending_input_or_questions(
    tmp_path, kind, arrives_during_check
):
    """D4: check queue and questions both before and after the driver's work query."""

    class DriverWithControlledWork(ClaudeDriver):
        """Fake the live agent boundary and expose a controllable work query."""

        def __init__(self, emit):
            super().__init__(emit)
            self.check_started = asyncio.Event()
            self.release_check = asyncio.Event()
            self.questions_for_test = []
            self.stop_calls = []

        def open_questions(self):
            return self.questions_for_test

        async def check_reload_work(self):
            self.check_started.set()
            await self.release_check.wait()
            return 0

        async def stop_for_reload(self, interrupt):
            self.stop_calls.append(interrupt)

    server, home = _make_server(tmp_path, prefix="ah-atomic-")

    async def drive():
        session = SessionConfig(
            session_id="conv-race",
            cwd=str(tmp_path),
            serve_socket=server.config.state / "flotilla.sock",
            flotilla_id=W1,
        )
        runner = Runner(server.config, DriverWithControlledWork, session)
        runner.running = True
        runner.ready.set()
        driver = runner.driver

        def new_work():
            if kind == "input":
                driver.emit(
                    {"type": "input_queue", "items": [{"kind": "user", "ref": "u1"}]}
                )
            else:
                driver.questions_for_test = [
                    {"type": "question", "id": "q1", "questions": []}
                ]

        if not arrives_during_check:
            new_work()
            driver.release_check.set()
        task = asyncio.create_task(
            runner.answer(
                {"op": "stop_for_reload", "interrupt": False, "check_work": True}, None
            )
        )
        if arrives_during_check:
            await asyncio.wait_for(driver.check_started.wait(), timeout=2)
            new_work()
            driver.release_check.set()
        reply = await asyncio.wait_for(task, timeout=2)

        assert reply == {
            "ok": False,
            "error": "pending input or open question",
            "busy": True,
        }
        assert driver.stop_calls == []
        assert runner.running is True and not runner.done.is_set()

    try:
        asyncio.run(drive())
    finally:
        shutil.rmtree(home)


@pytest.fixture
def sleeping_with_unquittable_screen(tmp_path, monkeypatch):
    """Provide a sleeping session with simulated launch, screen, and process boundaries."""
    server, home = _make_server(
        tmp_path,
        [
            {**_session_new(), "dir": str(tmp_path)},
            _session_state(running=False),
            sleep_event(True, 3),
        ],
        prefix="ah-late-wake-",
    )
    row = server.log.board["sessions"]["w1"]
    runner_pid_base = 40001
    runners: dict[str, int] = {}
    launches: list[int] = []
    attempted_stops: list[int] = []
    agent_process = [(runner_pid_base + 1, "claude")]

    def live_runners_fake(config, session_ids, *, known_pids=None):
        return {sid: pid for sid, pid in runners.items() if sid in set(session_ids.values())}

    def live_runner_pid_fake(config, session_id, *, known_pid=None, allow_proc_scan=False):
        return runners.get(session_id)

    async def launch(*args, **kwargs):
        launch_pid = runner_pid_base + len(launches)
        launches.append(launch_pid)
        runners[row["session_id"]] = launch_pid
        return launch_pid

    def refuse_terminate(pid, **kwargs):
        attempted_stops.append(pid)
        return "timeout"

    monkeypatch.setattr(control, "launch", launch)
    monkeypatch.setattr(server_module, "live_runners", live_runners_fake)
    monkeypatch.setattr(snapshots, "live_runner_pid", live_runner_pid_fake, raising=False)
    monkeypatch.setattr(snapshots, "terminate_pid", refuse_terminate, raising=False)
    monkeypatch.setattr(hibernate_module(), "live_runner_pid", live_runner_pid_fake, raising=False)
    monkeypatch.setattr(hibernate_module(), "terminate_pid", refuse_terminate, raising=False)
    monkeypatch.setattr(server_module, "process_cwd", lambda _pid: str(tmp_path))
    monkeypatch.setattr(
        server_module,
        "Processes",
        lambda: SimpleNamespace(
            find_agent=lambda *_: agent_process[0],
            registry_entry=lambda *_: None,
            argv=lambda _pid: [],
        ),
    )
    monkeypatch.setattr(control, "START_SECONDS", 0.02)
    monkeypatch.setattr(control, "EXIT_SECONDS", 0.02)
    monkeypatch.setattr(control, "WAIT_STEP", 0.001)
    try:
        yield server, row, runners, launches, attempted_stops, agent_process
    finally:
        shutil.rmtree(home)


@pytest.mark.parametrize("agent_visible", [True, False], ids=["agent", "runner-only"])
def test_failed_wake_restores_sleep_after_the_partial_runner_exits(
    sleeping_with_unquittable_screen, agent_visible
):
    """D9 / D5: retain the wake hold until the failed runner and agent are both gone."""
    hibernate = hibernate_module()
    server, row, runners, launches, attempted_stops, agent_process = (
        sleeping_with_unquittable_screen
    )
    if not agent_visible:
        agent_process[0] = (None, None)

    async def drive():
        assert (row["running"], row["hibernated"], row["hibernated_add_dirs"]) == (
            False,
            True,
            ["/work/extra"],
        )
        send_id = queue_send(server, W1, "Deliver after a successful wake")
        wake = hibernate.ensure_awake(server, "w1", reason="user_send")
        assert await asyncio.wait_for(wake, timeout=2) is False
        assert launches[0] in attempted_stops
        assert [item["state"] for item in server.log.board["queues"][W1]] == ["queued"]
        failure = server.wake_failures[W1]

        async with server.lock:
            await server.poll()
        retry = hibernate.ensure_awake(server, "w1", reason="manual", force=True)
        if retry is not None:
            assert await asyncio.wait_for(retry, timeout=2) is False
        assert len(launches) == 1
        assert runners == {row["session_id"]: launches[0]}
        assert server.busy.get("w1") == "wake"

        runners.clear()
        async with server.lock:
            await server.poll()

        assert (row["running"], row["hibernated"], row["hibernated_add_dirs"]) == (
            False,
            True,
            ["/work/extra"],
        )
        assert server.busy.get("w1") is None
        assert [item["state"] for item in server.log.board["queues"][W1]] == ["queued"]
        assert server.wake_failures[W1] == failure
        assert server.queue_reasons[send_id] == f"wake failed: {failure[1]}"
        assert hibernate.ensure_awake(server, "w1", reason="user_send") is None

    asyncio.run(drive())


def test_wake_does_not_launch_or_stop_when_runner_already_exists(
    sleeping_with_unquittable_screen,
):
    """D9 / D5: a preexisting live runner blocks wake launch and is left alone."""
    hibernate = hibernate_module()
    server, row, runners, launches, attempted_stops, agent_process = (
        sleeping_with_unquittable_screen
    )
    agent_process[0] = (None, None)
    original_pid = 40000
    runners[row["session_id"]] = original_pid

    async def drive():
        wake = hibernate.ensure_awake(server, "w1", reason="manual", force=True)
        if wake is not None:
            assert await asyncio.wait_for(wake, timeout=2) is False
        assert launches == []
        assert attempted_stops == []
        assert runners == {row["session_id"]: original_pid}
        assert (row["running"], row["hibernated"], row["hibernated_add_dirs"]) == (
            False,
            True,
            ["/work/extra"],
        )

    asyncio.run(drive())
