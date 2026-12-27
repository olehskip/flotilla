"""Unit, fold, driver, scheduling, chat-merge, and property tests for specs/auto-reload.md D1-D18."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp_fake import acp_sid_of
from board_fixtures import user_prompt
from ctl_fixtures import assistant, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from test_agy_wakeup import _brain_dirs, _conv_db_path, _set_db_steps, _write_subagent
from test_antigravity_driver import DriverEnv
from test_r3_images import image_block, png, user_with_images

from flotilla import control, log
from flotilla.lifecycle import snapshots
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import Driver, SessionConfig
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, EventLog, empty_board, flotilla_code, fold, resolve_renames
from flotilla.coordination.messages import epoch
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink
from flotilla.server import Config, Server
from flotilla.lifecycle.transcripts import SessionTranscripts

W1 = "id-w1"
W2 = "id-w2"
A = "a" * 40
B = "b" * 40
C = "c" * 40
D = "d" * 40

LIMIT_TEXT = "You've hit your 5-hour limit · resets 8:30pm (UTC)"


def _ar():
    """Import flotilla.lifecycle.auto_reload lazily so baseline collection still runs all non-module tests."""
    from flotilla.lifecycle import auto_reload

    return auto_reload


def _ts(sec: int) -> str:
    return f"2026-12-01T10:00:{sec:02d}.000Z"


def _session_new(name: str = "w1", sid: str = W1, conv_id: str = "conv-1", kind: str = "sdk", driver: str = "claude", sec: int = 1) -> dict:
    return {
        "type": "session_new",
        "kind": kind,
        "agent": "claude" if driver == "claude" else driver,
        "driver": driver,
        "id": sid,
        "name": name,
        "screen": f"flotilla_{name}",
        "dir": f"/work/{name}",
        "session_id": conv_id,
        "ts": _ts(sec),
    }


def _session_state(name: str = "w1", conv_id: str = "conv-1", running: bool = True, status: str = "idle", sec: int = 2) -> dict:
    return {
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": status,
        "session_id": conv_id,
        "cwd": f"/work/{name}",
        "ts": _ts(sec),
    }


def _board_of(events: list[dict]) -> dict:
    return fold([dict(e) for e in events])


def _make_server(tmp_path: Path, events: list[dict] | None = None, prefix: str = "ar-") -> tuple[Server, Path]:
    """Create an isolated Server under /tmp (short socket path) and append initial events."""
    home = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        claude_home=claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
        agy_home=agy_home,
    )
    (cfg.state / "run").mkdir(parents=True, exist_ok=True)
    server = Server(cfg)
    for event in events or []:
        server.log.append(dict(event))
    return server, home


def _stale_events(
    name: str = "w1",
    sid: str = W1,
    conv_id: str = "conv-1",
    driver: str = "claude",
    board_auto_reload: bool = True,
) -> list[dict]:
    """Return baseline events for a stale, running, idle SDK session."""
    return [
        {"type": "serve_revision", "commit": B, "code_commit": B, "ts": _ts(0)},
        _session_new(name=name, sid=sid, conv_id=conv_id, driver=driver, sec=1),
        _session_state(name=name, conv_id=conv_id, running=True, status="idle", sec=2),
        {"type": "runner_revision", "session": sid, "commit": A, "code_commit": A, "ts": _ts(3)},
        {"type": "setting", "key": "auto_reload", "value": board_auto_reload, "ts": _ts(4)},
    ]


def _fake_link(
    idle_since: float,
    *,
    connected: bool = True,
    busy: bool = False,
    phase: str = "idle",
    reload_work: int = 0,
    reload_work_known: bool = True,
    tasks_known: bool = True,
    ordinary_input: bool = False,
    session_id: str = "conv-1",
) -> SimpleNamespace:
    return SimpleNamespace(
        connected=connected,
        native_spawn_supported=False,
        busy=busy,
        phase=phase,
        idle_since=idle_since,
        questions={},
        background_tasks=[],
        running_subagents=[],
        running_delegates=[],
        reload_work=reload_work,
        reload_work_known=reload_work_known,
        tasks_known=tasks_known,
        ordinary_input=ordinary_input,
        session_id=session_id,
    )


def _setup_eligible_server(tmp_path: Path, monkeypatch, events: list[dict] | None = None, idle_age: float = 420.0) -> tuple[Server, Path, SimpleNamespace, float, float]:
    """Return (server, home, fake_link, now_mono, now_epoch) configured for an eligible session w1."""
    now_mono = time.monotonic()
    now_epoch = time.time()
    server, home = _make_server(tmp_path, events if events is not None else _stale_events())
    link = _fake_link(now_mono - idle_age)
    monkeypatch.setattr(server, "link", lambda name: link if name == "w1" else None)
    return server, home, link, now_mono, now_epoch


# ---- D1-D3: defaults, fold, renames, cleanup


def test_d1_board_defaults_session_init_and_setting_fold():
    """D1: DEFAULT_SETTINGS and empty_board initialize auto_reload False and auto_reloads {}; session_new adds None fields; last setting wins."""
    assert DEFAULT_SETTINGS["auto_reload"] is False
    empty = empty_board()
    assert empty["settings"]["auto_reload"] is False
    assert empty["auto_reloads"] == {}

    board = _board_of([_session_new()])
    session = board["sessions"]["w1"]
    assert session["auto_reload"] is None
    assert session["auto_reload_last"] is None

    events = [
        {"type": "setting", "key": "auto_reload", "value": True, "ts": _ts(1)},
        {"type": "setting", "key": "auto_reload", "value": False, "ts": _ts(2)},
        {"type": "setting", "key": "auto_reload", "value": True, "ts": _ts(3)},
    ]
    assert _board_of(events)["settings"]["auto_reload"] is True
    assert _board_of(events[:-1])["settings"]["auto_reload"] is False


@pytest.mark.parametrize("value", [True, False, None])
def test_d2_session_reload_settings_folds_survives_rename_and_clears_on_forget(value):
    """D2: session_reload_settings sets session['auto_reload'] by stable ID, survives rename, NAME_FIELDS is (), and forget/duplicate session_new clean auto_reloads."""
    assert NAME_FIELDS.get("session_reload_settings") == ()

    events = [
        _session_new(),
        {"type": "session_reload_settings", "session": W1, "auto_reload": value, "ts": _ts(2)},
        {"type": "session_reload_settings", "session": "unknown-id", "auto_reload": True, "ts": _ts(3)},
        {"type": "session_rename", "old": "w1", "new": "w2", "ts": _ts(4)},
    ]
    board = _board_of(events)
    assert "w1" not in board["sessions"]
    assert board["sessions"]["w2"]["auto_reload"] is value

    reloaded = {
        "type": "session_auto_reload",
        "session": W1,
        "name": "w2",
        "session_id": "conv-1",
        "from_commit": A,
        "commit": B,
        "ts": _ts(5),
    }
    forgotten = _board_of([*events, reloaded, {"type": "session_forget", "name": "w2", "ts": _ts(6)}])
    assert "w2" not in forgotten["sessions"]
    assert W1 not in forgotten["auto_reloads"]

    # Duplicate session_new replacing the same name clears the old stable ID's auto_reloads entry.
    replaced = _board_of([
        _session_new(),
        {"type": "session_reload_settings", "session": W1, "auto_reload": True, "ts": _ts(2)},
        {**reloaded, "name": "w1"},
        _session_new(name="w1", sid=W2, conv_id="conv-2", sec=6),
    ])
    assert W1 not in replaced["auto_reloads"]
    assert replaced["sessions"]["w1"]["id"] == W2
    assert replaced["sessions"]["w1"]["auto_reload"] is None
    assert replaced["sessions"]["w1"]["auto_reload_last"] is None


def test_d3_session_auto_reload_fold_resolve_renames_and_replay(tmp_path):
    """D3: session_auto_reload appends to board['auto_reloads'][sid], sets session['auto_reload_last'], resolves across renames, and replays identically."""
    ev1 = {
        "type": "session_auto_reload",
        "session": W1,
        "name": "w1",
        "session_id": "conv-1",
        "from_commit": A,
        "commit": B,
        "ts": _ts(5),
    }
    ev2 = {
        "type": "session_auto_reload",
        "session": W1,
        "name": "w2",
        "session_id": "conv-1",
        "from_commit": B,
        "commit": None,
        "ts": _ts(8),
    }
    events = [
        _session_new(),
        ev1,
        {"type": "session_rename", "old": "w1", "new": "w2", "ts": _ts(6)},
        ev2,
        {"type": "session_rename", "old": "w2", "new": "w3", "ts": _ts(9)},
    ]
    board = _board_of(events)
    assert board["auto_reloads"][W1] == [
        {"ts": _ts(5), "session_id": "conv-1", "from_commit": A, "commit": B},
        {"ts": _ts(8), "session_id": "conv-1", "from_commit": B, "commit": None},
    ]
    assert board["sessions"]["w3"]["auto_reload_last"] == {
        "ts": _ts(8),
        "from_commit": B,
        "commit": None,
    }

    resolved = resolve_renames([dict(e) for e in events])
    auto_events = [e for e in resolved if e["type"] == "session_auto_reload"]
    assert [e["name"] for e in auto_events] == ["w3", "w3"]

    db = tmp_path / "flotilla.db"
    live = EventLog(db)
    for event in events:
        live.append(dict(event))
    assert EventLog(db).board == live.board


# ---- D6: effective


@pytest.mark.parametrize(
    "board_val, session_val, expected",
    [
        (False, None, False),
        (True, None, True),
        (False, True, True),
        (True, False, False),
        (False, False, False),
        (True, True, True),
    ],
)
def test_d6_effective_setting_matrix(board_val, session_val, expected):
    """D6: effective returns explicit bool session override when set, otherwise bool(board['settings']['auto_reload'])."""
    ar = _ar()
    board = empty_board()
    board["settings"]["auto_reload"] = board_val
    session = {"kind": "sdk", "auto_reload": session_val}
    assert ar.effective(board, session) is expected


# ---- D7 & D10: RunnerLink idle_since & reload_work


class _FakeRunnerSocket:
    """In-memory fake runner unix socket supporting scripted subscribe replies and pushed status/work events."""

    def __init__(self, path: Path, subscribe_reply: dict, on_op=None):
        self.path = path
        self.subscribe_reply = subscribe_reply
        self.on_op = on_op
        self.ops: list[dict] = []
        self.server = None
        self.writer = None
        self.connected_event = asyncio.Event()

    async def start(self):
        self.server = await asyncio.start_unix_server(self._handle, path=str(self.path))

    async def _handle(self, reader, writer):
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line)
                self.ops.append(req)
                if req.get("op") == "subscribe":
                    self.writer = writer
                    writer.write((json.dumps(self.subscribe_reply) + "\n").encode())
                    await writer.drain()
                    self.connected_event.set()
                else:
                    reply = self.on_op(req) if self.on_op is not None else {"type": "reply", "op": req.get("op"), "ok": True, "context": None}
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
        except OSError:
            pass
        finally:
            if self.writer is writer:
                self.writer = None
            with suppress(OSError):
                writer.close()

    async def push(self, event: dict):
        assert self.writer is not None
        self.writer.write((json.dumps(event) + "\n").encode())
        await self.writer.drain()

    async def drop(self):
        if self.writer is not None:
            self.writer.close()
            with suppress(Exception):
                await self.writer.wait_closed()
            self.writer = None

    async def close(self):
        await self.drop()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


async def _wait_until(pred, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return bool(pred())


def test_d7_d10_runner_link_tracks_idle_since_and_reload_work(tmp_path):
    """D7/D10: RunnerLink tracks idle_since on subscribe/status transitions/disconnect and reload_work on subscribe, reload_work, background_tasks, running_subagents, and disconnect."""

    async def run():
        server, home = _make_server(tmp_path, _stale_events(), prefix="rl-")
        sock = server.config.state / "run" / "conv-1.sock"
        sub_reply = {
            "type": "reply",
            "op": "subscribe",
            "ok": True,
            "busy": False,
            "phase": "idle",
            "questions": [],
            "rate_limits": [],
            "background_tasks": [],
            "running_subagents": [],
            "reload_work": 2,
            "last_error": None,
        }
        fake = _FakeRunnerSocket(sock, sub_reply)
        await fake.start()
        link = RunnerLink(server, "conv-1")
        try:
            assert link.idle_since is None
            assert await _wait_until(lambda: link.connected)
            assert isinstance(link.idle_since, float)
            first_idle = link.idle_since
            assert link.reload_work == 2

            # Duplicate busy=False does not reset idle_since.
            await asyncio.sleep(0.02)
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            await asyncio.sleep(0.05)
            assert link.idle_since == first_idle

            # reload_work event updates reload_work.
            await fake.push({"type": "reload_work", "count": 4})
            assert await _wait_until(lambda: link.reload_work == 4)
            await fake.push({"type": "reload_work", "count": 0})
            assert await _wait_until(lambda: link.reload_work == 0)

            # background_tasks and running_subagents update reload_work.
            await fake.push({"type": "background_tasks", "tasks": [{"id": "b1", "kind": "shell"}]})
            await fake.push({"type": "running_subagents", "ids": ["a1", "a2"]})
            assert await _wait_until(lambda: link.reload_work == 3)

            # Busy=True clears idle_since; busy=False restarts it.
            await fake.push({"type": "status", "busy": True, "phase": "model"})
            assert await _wait_until(lambda: link.busy is True and link.idle_since is None)
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            assert await _wait_until(lambda: link.busy is False and link.idle_since is not None)
            assert link.idle_since > first_idle

            # Disconnect clears idle_since to None and reload_work to 0.
            await fake.close()
            assert await _wait_until(lambda: not link.connected and link.idle_since is None and link.reload_work == 0)
        finally:
            link.active = False
            link.task.cancel()
            with suppress(asyncio.CancelledError):
                await link.task
            await fake.close()
            shutil.rmtree(home, ignore_errors=True)

    asyncio.run(run())


def test_d7_runner_link_subscribe_busy_starts_with_idle_since_none(tmp_path):
    """D7: RunnerLink initialized from a busy=True subscribe starts with idle_since=None until status flips to busy=False."""

    async def run():
        server, home = _make_server(tmp_path, _stale_events(), prefix="rlb-")
        sock = server.config.state / "run" / "conv-1.sock"
        sub_reply = {
            "type": "reply",
            "op": "subscribe",
            "ok": True,
            "busy": True,
            "phase": "tool",
            "questions": [],
            "rate_limits": [],
            "background_tasks": [],
            "last_error": None,
        }
        fake = _FakeRunnerSocket(sock, sub_reply)
        await fake.start()
        link = RunnerLink(server, "conv-1")
        try:
            assert await _wait_until(lambda: link.connected)
            assert link.idle_since is None
            assert link.reload_work == 0
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            assert await _wait_until(lambda: not link.busy and isinstance(link.idle_since, float))
        finally:
            link.active = False
            link.task.cancel()
            with suppress(asyncio.CancelledError):
                await link.task
            await fake.close()
            shutil.rmtree(home, ignore_errors=True)

    asyncio.run(run())


# ---- D8-D12: eligibility gates


@pytest.mark.parametrize("override, cutoff", [(None, 360.0), ("480", 480.0), ("0.5", 0.5)])
def test_cache_cooldown_idle_boundary(tmp_path, monkeypatch, override, cutoff):
    """D1 (lazy reload): default and configured cooldowns gate automatic reload at the exact idle boundary."""
    env = dict(os.environ)
    env.pop("FLOTILLA_AUTO_RELOAD_IDLE_SECONDS", None)
    if override is not None:
        env["FLOTILLA_AUTO_RELOAD_IDLE_SECONDS"] = override
    probe = subprocess.run(
        [sys.executable, "-c", "from flotilla.lifecycle.auto_reload import IDLE_SECONDS; print(IDLE_SECONDS)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    ar = _ar()
    monkeypatch.setattr(ar, "IDLE_SECONDS", float(probe.stdout))
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        sess = server.log.board["sessions"]["w1"]
        link.idle_since = now_mono - (cutoff - 0.001)
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.idle_since = now_mono - cutoff
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is True
    finally:
        server.log.db.close()
        shutil.rmtree(home)


def test_d8_basic_eligibility_gates(tmp_path, monkeypatch):
    """D8/D6: eligible checks effective, is_sdk, running, link.connected, link.busy, link.phase, status!='waiting', stale code (not stale harness), server locks, and idle duration."""
    ar = _ar()
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        sess = server.log.board["sessions"]["w1"]
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is True

        link.idle_since = None
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.idle_since = now_mono - 420.0

        # Link state gates.
        link.connected = False
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.connected = True

        link.busy = True
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.busy = False

        link.phase = "model"
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.phase = "idle"

        monkeypatch.setattr(server, "link", lambda _: None)
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        monkeypatch.setattr(server, "link", lambda name: link if name == "w1" else None)

        # Server lock/pending gates.
        for attr, val in (("busy", {"w1": "stop"}), ("reloading", {"w1"}), ("compact_pending", {"w1"}), ("continue_pending", {"w1"})):
            orig = getattr(server, attr)
            setattr(server, attr, val)
            assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False, attr
            setattr(server, attr, orig)

        # Session status, running, override, kind, and code state gates.
        assert ar.eligible(server, "w1", {**sess, "status": "waiting"}, now_mono, now_epoch) is False
        assert ar.eligible(server, "w1", {**sess, "running": False}, now_mono, now_epoch) is False
        assert ar.eligible(server, "w1", {**sess, "auto_reload": False}, now_mono, now_epoch) is False
        assert ar.eligible(server, "w1", {**sess, "kind": "screen"}, now_mono, now_epoch) is False

        # Current code (even with stale harness) is never eligible.
        server.log.append({"type": "runner_revision", "session": W1, "commit": B, "code_commit": B, "ts": _ts(10)})
        server.log.append({"type": "harness", "name": "w1", "state": "stale", "behind": 1, "since": _ts(11), "loaded": None, "ts": _ts(11)})
        assert flotilla_code(server.log.board, server.log.board["sessions"]["w1"])["state"] == "current"
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch) is False
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d9_queues_alerts_redeliveries_and_subagent_sends_block(tmp_path, monkeypatch):
    """D9: queued user_send, peer_queued, pending_alerts, pending_redeliveries, and queued subagent_send block eligibility; sent/cleared states unblock."""
    ar = _ar()
    server, home, _, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        sess = lambda: server.log.board["sessions"]["w1"]
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        # 1. Queued user_send -> blocks; sent -> unblocks.
        server.log.append({"type": "user_send", "id": "u1", "to": W1, "text": "hi", "ts": _ts(10)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.log.append({"type": "user_send_state", "id": "u1", "state": "sent", "ts": _ts(11)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        # 2. Peer queue item -> blocks; message delivered -> unblocks.
        server.log.append({"type": "peer_queued", "id": "m1", "session": W1, "from": "p1", "to": "w1", "kind": "info", "text": "hi", "ts": _ts(12)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.log.append({"type": "message", "via": "flotilla", "id": "m1", "from": "p1", "to": "w1", "kind": "info", "card": None, "text": "hi", "delivery": "peer", "direction": "in", "seen_in": "w1", "sent": _ts(13), "ts": _ts(13)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        # 3. pending_alerts -> blocks only for matching stable ID.
        server.pending_alerts.append({"to": W2, "kind": "overdue", "text": "x", "ids": [], "since": now_mono})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True
        server.pending_alerts.append({"to": W1, "kind": "overdue", "text": "x", "ids": [], "since": now_mono})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.pending_alerts.clear()

        # 4. pending_redeliveries -> blocks only for matching stable ID.
        server.pending_redeliveries["m-other"] = {"session": W2}
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True
        server.pending_redeliveries["m-mine"] = {"session": W1}
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.pending_redeliveries.clear()

        # 5. Queued subagent_send -> blocks; non-queued -> unblocks.
        server.log.append({"type": "subagent_send", "id": "s1", "session": W1, "agent": "ag1", "text": "go", "via": "hook", "ts": _ts(14)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.log.append({"type": "subagent_send_state", "id": "s1", "state": "sent", "ts": _ts(15)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize(
    ("driver", "reply_required", "requeue", "expected"),
    [
        pytest.param("claude", False, False, True, id="initial-fyi"),
        pytest.param("claude", False, True, False, id="captured-fyi"),
        pytest.param("claude", True, False, False, id="action-request"),
        pytest.param("opencode", True, False, True, id="dormant-action-request"),
    ],
)
def test_peer_intent_controls_automatic_reload_eligibility(
    tmp_path, monkeypatch, driver, reply_required, requeue, expected
):
    """D2–D4: Only peer work the current runner must consume can hold an automatic reload."""
    server, home, _, now_mono, now_epoch = _setup_eligible_server(
        tmp_path, monkeypatch, _stale_events(driver=driver)
    )
    try:
        session = server.log.board["sessions"]["w1"]
        assert _ar().eligible(server, "w1", session, now_mono, now_epoch) is True
        message = {
            "id": "m1",
            "from": "w2",
            "to": "w1",
            "kind": "info",
            "text": "Build finished",
            "card": None,
            "re": None,
            "reply_required": reply_required,
        }
        server.log.append_many([
            {"type": "message", "via": "flotilla", "delivery": "peer", "delivered_ts": None, **message},
            {
                "type": "peer_queued",
                "session": W1,
                "initial_delivery": True,
                "requeue": requeue,
                **message,
            },
        ])
        assert _ar().eligible(server, "w1", session, now_mono, now_epoch) is expected
        assert list(server.log.board["peer_queue"]) == ["m1"]
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d10_background_tasks_subagents_reload_work_block_but_runs_do_not(tmp_path, monkeypatch):
    """D10: background_tasks, running_subagents, link.reload_work > 0, and recent_subagents (when capability) block; active board['runs'] does not."""
    ar = _ar()
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        sess = server.log.board["sessions"]["w1"]

        link.background_tasks = [{"id": "b1", "kind": "shell"}]
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.background_tasks = []

        link.running_subagents = ["sub1"]
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.running_subagents = []

        link.reload_work = 1
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is False
        link.reload_work = 0

        # Active tracked run does NOT block automatic reload.
        server.log.append({"type": "run_track", "id": "r1", "session": W1, "name": "job", "log": str(tmp_path / "r1.log"), "pid": os.getpid(), "stall_minutes": 15, "ts": _ts(10)})
        assert server.log.board["runs"]["r1"]["state"] == "running"
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch) is True

        # Recent Claude subagent transcript written within SUBAGENT_SECONDS blocks.
        main_path = server.config.claude_home / "projects" / "x" / "conv-1.jsonl"
        main_path.parent.mkdir(parents=True, exist_ok=True)
        main_path.write_text(json.dumps(user_prompt(_ts(1), "hi")) + "\n")
        sub_path = server.config.claude_home / "projects" / "x" / "conv-1" / "subagents" / "agent-a1.jsonl"
        sub_path.parent.mkdir(parents=True, exist_ok=True)
        sub_path.write_text(json.dumps(user_prompt(_ts(1), "sub work")) + "\n")
        os.utime(sub_path, (now_epoch - 5, now_epoch - 5))
        tr = SessionTranscripts(server.config.claude_home, "conv-1")
        tr.update(server.config.harness)
        server.transcripts["conv-1"] = tr
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch) is False

        # Subagent transcript older than SUBAGENT_SECONDS does not block.
        os.utime(sub_path, (now_epoch - 120, now_epoch - 120))
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch) is True
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d10_driver_default_reload_work_and_check_reload_work(tmp_path):
    """D10: Driver.reload_work defaults to len(running_subagents()) + len(background_tasks()), and check_reload_work returns reload_work()."""

    class _StubDriver(Driver):
        name = "stub"

        @classmethod
        def chat_source(cls, claude_home, session_id, state=None):
            return None

        async def start(self, config):
            pass

        async def resume(self, session_ref):
            pass

        async def send(self, text, images):
            pass

        async def peer(self, text, meta):
            pass

        async def interrupt(self):
            pass

        async def stop(self):
            pass

        async def set_model(self, model):
            pass

        async def answer(self, question_id, answers):
            pass

        def open_questions(self):
            return []

        async def subagent_send(self, agent_id, text, send_id):
            return "hook"

        async def stop_subagent(self, agent_id):
            pass

        def running_subagents(self):
            return ["s1", "s2"]

        def background_tasks(self):
            return [{"id": "b1"}]

    drv = _StubDriver(lambda _: None)
    assert drv.reload_work() == 3
    assert asyncio.run(drv.check_reload_work()) == 3


def test_d10_antigravity_driver_reload_work_for_oob_subagents(tmp_path, monkeypatch):
    """D10: AntigravityDriver keeps CAPABILITIES['subagents']=True and reports active/unknown/corrupt/unreadable OOB subagents as >0 while killed/unchanged finished count 0."""
    assert AntigravityDriver.CAPABILITIES["subagents"] is True

    env = DriverEnv(tmp_path, monkeypatch)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)

    async def run():
        cfg = env.config()
        drv = AntigravityDriver(lambda _: None)
        # Pre-seed an already-finished subagent before start.
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            _, _, sub_dir, _ = _brain_dirs(agy_home, acp_sid)

            # Empty/absent sub_dir -> 0.
            assert drv.reload_work() == 0
            assert await drv.check_reload_work() == 0

            # Running subagent (non-finished step status 2) -> > 0.
            _write_subagent(sub_dir, "sub-run", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(_conv_db_path(agy_home, "sub-run"), [(1, 2)])
            assert drv.reload_work() >= 1
            assert await drv.check_reload_work() >= 1

            # Killed subagent -> 0.
            _write_subagent(sub_dir, "sub-run", "SUBAGENT_STATE_KILLED")
            assert drv.reload_work() == 0
            assert await drv.check_reload_work() == 0

            # Missing DB -> unknown = running (> 0).
            _write_subagent(sub_dir, "sub-missing-db", "SUBAGENT_STATE_ALIVE")
            assert await drv.check_reload_work() >= 1
            (sub_dir / "sub-missing-db.json").unlink()

            # Corrupt DB -> unknown = running (> 0).
            _write_subagent(sub_dir, "sub-bad-db", "SUBAGENT_STATE_ALIVE")
            bad_db = _conv_db_path(agy_home, "sub-bad-db")
            bad_db.parent.mkdir(parents=True, exist_ok=True)
            bad_db.write_bytes(b"not sqlite")
            assert await drv.check_reload_work() >= 1
            (sub_dir / "sub-bad-db.json").unlink()

            # Corrupt JSON -> unknown = running (> 0).
            (sub_dir / "sub-corrupt.json").write_text("{bad json")
            assert await drv.check_reload_work() >= 1
            (sub_dir / "sub-corrupt.json").unlink()

            # Unreadable sub_dir -> > 0 (skip chmod assertion when running as root).
            if os.geteuid() != 0:
                sub_dir.chmod(0o000)
                try:
                    assert await drv.check_reload_work() >= 1
                finally:
                    sub_dir.chmod(0o755)

            # Finished subagent once woken -> 0.
            _write_subagent(sub_dir, "sub-wake", "SUBAGENT_STATE_ALIVE")
            _set_db_steps(_conv_db_path(agy_home, "sub-wake"), [(1, 2)])
            await asyncio.sleep(0.15)
            _set_db_steps(_conv_db_path(agy_home, "sub-wake"), [(1, 3)])
            assert await _wait_until(lambda: drv.reload_work() == 0, timeout=2.0)
        finally:
            await drv.stop()

    asyncio.run(run())

    # Pre-existing finished subagent before start/resume counts 0 when unchanged.
    async def run_preexisting():
        cfg2 = SessionConfig(
            session_id=str(uuid.uuid4()),
            cwd=str(tmp_path),
            serve_socket=tmp_path / "serve.sock",
            flotilla_id="f-pre",
        )
        # Seed pre-existing finished subagent for fixed ACP id.
        from acp_fake import acp_config

        pre_acp = f"acp-pre-{uuid.uuid4().hex[:8]}"
        acp_config(env, fixed_acp_sid=pre_acp)
        _, _, sub_dir, _ = _brain_dirs(agy_home, pre_acp)
        _write_subagent(sub_dir, "sub-old-done", "SUBAGENT_STATE_ALIVE")
        _set_db_steps(_conv_db_path(agy_home, "sub-old-done"), [(1, 3)])

        drv2 = AntigravityDriver(lambda _: None)
        await drv2.start(cfg2)
        try:
            assert drv2.reload_work() == 0
            assert await drv2.check_reload_work() == 0
        finally:
            await drv2.stop()

    asyncio.run(run_preexisting())


def test_d11_questions_and_ask_user_question_block_while_dead_ignored(tmp_path, monkeypatch):
    """D11: link.questions, open board['questions'], unresolved question user_alerts, and live open AskUserQuestion block; answered/dismissed/dead AskUserQuestion do not."""
    ar = _ar()
    server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        sess = lambda: server.log.board["sessions"]["w1"]
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        # 1. link.questions blocks.
        link.questions = {"q1": {"id": "q1"}}
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        link.questions = {}

        # 2. board["questions"] open ask_user for W1 blocks; answered unblocks; other session ignored.
        server.log.append({"type": "user_question", "id": "uq-other", "session": W2, "question": "other?", "options": ["Yes", "No"], "multi": False, "ts": _ts(10)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True
        server.log.append({"type": "user_question", "id": "uq-1", "session": W1, "question": "mine?", "options": ["Yes", "No"], "multi": False, "ts": _ts(11)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.log.append({"type": "user_answer", "id": "uq-1", "answer": "yes", "ts": _ts(12)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        server.log.append({"type": "user_question", "id": "uq-2", "session": W1, "question": "dismiss?", "options": ["Yes", "No"], "multi": False, "ts": _ts(13)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.log.append({"type": "user_question_dismissed", "id": "uq-2", "ts": _ts(14)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        # 3. board["user_alerts"] unresolved question alert blocks; non-question or resolved unblocks.
        server.log.append({"type": "user_alert", "id": "ua-run", "session": W1, "kind": "run", "text": "run done", "data": {}, "ts": _ts(15)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True
        server.log.append({"type": "user_alert", "id": "ua-q", "session": W1, "kind": "question", "text": "answer me", "data": {}, "ts": _ts(16)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False
        server.log.append({"type": "user_alert_resolved", "id": "ua-q", "ts": _ts(17)})
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        # 4. Transcript AskUserQuestion open tool blocks when not dead; dead AskUserQuestion is ignored.
        tr_path = server.config.claude_home / "projects" / "x" / "conv-1.jsonl"
        live_ts = datetime.fromtimestamp(now_epoch - 1, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        later_ts = datetime.fromtimestamp(now_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        ask_rec = assistant(
            live_ts,
            "msg_ask",
            [{"type": "tool_use", "id": "tu_ask", "name": "AskUserQuestion", "input": {"questions": [{"question": "Q?"}]}}],
        )
        tr_path.write_text(json.dumps(ask_rec) + "\n")
        st_tr = SessionTranscripts(server.config.claude_home, "conv-1")
        st_tr.update(server.config.harness)
        server.transcripts["conv-1"] = st_tr
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is False

        # Appending a newer user prompt makes the earlier AskUserQuestion dead -> eligible again.
        with tr_path.open("a") as fh:
            fh.write(json.dumps(user_prompt(later_ts, "moving on")) + "\n")
        st_tr.update(server.config.harness)
        assert ar.eligible(server, "w1", sess(), now_mono, now_epoch) is True
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize(
    "case, expected",
    [
        ("none", True),
        ("off", True),
        ("waiting", False),
        ("waiting_report", False),
        ("due", False),
        ("skipped", True),
        ("sent", True),
    ],
)
def test_d12_continue_plan_states_gate_eligibility(tmp_path, monkeypatch, case, expected):
    """D12: continue_plan waiting/waiting_report/due block eligibility; None/off/skipped/sent remain eligible."""
    ar = _ar()
    now_epoch = epoch("2026-12-01T19:00:00Z")
    err_ts = "2026-12-01T18:00:05Z"
    events = _stale_events()
    if case != "none":
        events.append({"type": "session_error", "name": "w1", "text": LIMIT_TEXT, "ts": err_ts})
    if case in ("waiting", "waiting_report", "due", "skipped", "sent"):
        events.append({"type": "setting", "key": "auto_continue", "value": True, "ts": _ts(5)})
    if case == "waiting":
        events.append({"type": "rate_limit", "session": W1, "rate_limit_type": "five_hour", "status": "rejected", "utilization": 1, "resets_at": "2026-12-01T20:00:00Z", "ts": _ts(6)})
    elif case in ("due", "skipped", "sent"):
        events.append({"type": "rate_limit", "session": W1, "rate_limit_type": "five_hour", "status": "rejected", "utilization": 1, "resets_at": "2026-12-01T18:30:00Z", "ts": _ts(6)})
    if case == "skipped":
        events.append({"type": "setting", "key": "continue_week_left_pct", "value": 50, "ts": _ts(7)})
        events.append({"type": "rate_limit", "session": W1, "rate_limit_type": "seven_day", "status": "allowed", "utilization": 0.9, "resets_at": "2026-12-05T00:00:00Z", "ts": _ts(8)})
    elif case == "sent":
        events.append({"type": "session_auto_continue", "session": W1, "name": "w1", "error_ts": err_ts, "outcome": "sent", "reason": None, "windows": ["five_hour"], "week_left": 0.5, "ts": _ts(9)})

    server, home, _, now_mono, _ = _setup_eligible_server(tmp_path, monkeypatch, events=events)
    try:
        sess = server.log.board["sessions"]["w1"]
        assert ar.eligible(server, "w1", sess, now_mono, now_epoch) is expected
    finally:
        shutil.rmtree(home, ignore_errors=True)


# ---- D13-D16: poll order, scheduling, race handling, success & failure backoff


def test_d13_schedule_auto_reload_guards_and_longest_idle_tiebreak(tmp_path, monkeypatch):
    """D13: schedule_auto_reload skips during active task/reloading/stagger and otherwise picks smallest (idle_since, name)."""
    ar = _ar()
    events = [
        {"type": "serve_revision", "commit": B, "code_commit": B, "ts": _ts(0)},
        {"type": "setting", "key": "auto_reload", "value": True, "ts": _ts(1)},
        _session_new(name="b_older", sid="id-b", conv_id="conv-b", sec=2),
        _session_state(name="b_older", conv_id="conv-b", sec=3),
        {"type": "runner_revision", "session": "id-b", "commit": A, "code_commit": A, "ts": _ts(4)},
        _session_new(name="a_same", sid="id-a", conv_id="conv-a", sec=5),
        _session_state(name="a_same", conv_id="conv-a", sec=6),
        {"type": "runner_revision", "session": "id-a", "commit": A, "code_commit": A, "ts": _ts(7)},
        _session_new(name="c_same", sid="id-c", conv_id="conv-c", sec=8),
        _session_state(name="c_same", conv_id="conv-c", sec=9),
        {"type": "runner_revision", "session": "id-c", "commit": A, "code_commit": A, "ts": _ts(10)},
    ]
    server, home = _make_server(tmp_path, events)

    async def run():
        now = time.monotonic()
        links = {
            "b_older": _fake_link(now - 540.0),
            "a_same": _fake_link(now - 420.0),
            "c_same": _fake_link(now - 420.0),
        }
        monkeypatch.setattr(server, "link", lambda name: links.get(name))

        started: list[tuple[str, str]] = []

        async def fake_run(srv, name, stable_id):
            started.append((name, stable_id))

        monkeypatch.setattr(ar, "run_auto_reload", fake_run)

        # Active auto_reload_task blocks.
        pending = asyncio.get_running_loop().create_future()
        server.auto_reload_task = pending
        ar.schedule_auto_reload(server)
        await asyncio.sleep(0.02)
        assert started == []
        pending.set_result(None)
        server.auto_reload_task = None

        # Non-empty reloading blocks.
        server.reloading.add("x")
        ar.schedule_auto_reload(server)
        await asyncio.sleep(0.02)
        assert started == []
        server.reloading.clear()

        # Recent last_auto_reload within stagger blocks.
        server.last_auto_reload = time.monotonic()
        ar.schedule_auto_reload(server)
        await asyncio.sleep(0.02)
        assert started == []
        server.last_auto_reload = None

        # Oldest idle_since ("b_older") wins first.
        ar.schedule_auto_reload(server)
        await asyncio.sleep(0.05)
        assert [s[0] for s in started] == ["b_older"]

        # Remove b_older; tie on idle_since picks "a_same" before "c_same".
        links["b_older"].connected = False
        server.last_auto_reload = time.monotonic() - 100.0
        ar.schedule_auto_reload(server)
        await asyncio.sleep(0.05)
        assert [s[0] for s in started] == ["b_older", "a_same"]

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d14_d15_d16_run_auto_reload_recheck_refused_success_and_failure_backoff(tmp_path, monkeypatch):
    """D14/D15/D16: run_auto_reload rechecks under lock, handles Refused without failure, logs session_auto_reload on success, and records failure_key backoff on Failed."""
    ar = _ar()
    server, home, link, _, _ = _setup_eligible_server(tmp_path, monkeypatch)

    async def run():
        sess = server.log.board["sessions"]["w1"]
        fkey = ar.failure_key(server.log.board, sess, sess["session_id"])
        assert fkey == (B, A, "conv-1")

        # 1. Pre-reload re-check race: ineligible before control.reload runs -> no call, no log, no failure.
        calls: list[tuple] = []

        async def fake_reload(srv, name, interrupt=False, check_work=False):
            calls.append((name, interrupt, check_work))
            return "ok"

        monkeypatch.setattr(control, "reload", fake_reload)
        link.busy = True
        await ar.run_auto_reload(server, "w1", W1, fkey)
        assert calls == []
        assert [e for e in server.log.events if e["type"] == "session_auto_reload"] == []
        assert server.auto_reload_failures == {}
        link.busy = False

        # 2. Refused -> no event, no failure recorded, refusal backoff + last_auto_reload set.
        async def refuse_reload(srv, name, interrupt=False, check_work=False):
            calls.append((name, interrupt, check_work))
            raise control.Refused("background work is running")

        monkeypatch.setattr(control, "reload", refuse_reload)
        await ar.run_auto_reload(server, "w1", W1, fkey)
        assert calls == [("w1", False, True)]
        assert [e for e in server.log.events if e["type"] == "session_auto_reload"] == []
        assert server.auto_reload_failures == {}
        assert server.last_auto_reload is not None
        assert server.auto_reload_refusals.get(W1, 0.0) > time.monotonic()
        server.auto_reload_refusals.clear()

        # 3. Failed -> failure_key recorded, eligible returns False until key changes.
        async def fail_reload(srv, name, interrupt=False, check_work=False):
            raise control.Failed("launch failed")

        monkeypatch.setattr(control, "reload", fail_reload)
        await ar.run_auto_reload(server, "w1", W1, fkey)
        assert server.auto_reload_failures[W1] == fkey
        assert server.last_auto_reload is not None
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], time.monotonic() + 420.0, time.time()) is False

        # Changing serve_code_revision clears failure mismatch.
        server.log.append({"type": "serve_revision", "commit": C, "code_commit": C, "ts": _ts(20)})
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], time.monotonic() + 420.0, time.time()) is True

        # 4. Success -> logs session_auto_reload, clears failures, updates last_auto_reload, no user_alert.
        new_fkey = ar.failure_key(server.log.board, server.log.board["sessions"]["w1"], "conv-1")
        assert new_fkey == (C, A, "conv-1")

        async def ok_reload(srv, name, interrupt=False, check_work=False):
            assert interrupt is False and check_work is True
            srv.log.append({"type": "runner_revision", "session": W1, "commit": C, "code_commit": C, "ts": _ts(25)})
            return "reloaded"

        monkeypatch.setattr(control, "reload", ok_reload)
        await ar.run_auto_reload(server, "w1", W1, new_fkey)
        reloads = [strip_ts(e) for e in server.log.events if e["type"] == "session_auto_reload"]
        assert reloads == [{"type": "session_auto_reload", "session": W1, "name": "w1", "session_id": "conv-1", "from_commit": A, "commit": C}]
        assert W1 not in server.auto_reload_failures
        assert [e for e in server.log.events if e["type"] == "user_alert"] == []
        assert flotilla_code(server.log.board, server.log.board["sessions"]["w1"])["state"] == "current"

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d14_runner_stop_for_reload_concurrent_turn_race_and_interrupt_bypass(tmp_path):
    """D14: Runner.answer stop_for_reload refuses without stopping when busy flips True during check_reload_work, and ignores check_work when interrupt=True."""
    server, home = _make_server(tmp_path, prefix="rn-")

    class _RaceDriver(Driver):
        name = "race"

        def __init__(self, emit):
            super().__init__(emit)
            self.check_started = asyncio.Event()
            self.allow_finish = asyncio.Event()
            self.check_calls = 0
            self.work_count = 0
            self.stop_calls: list[bool] = []

        @classmethod
        def chat_source(cls, claude_home, session_id, state=None):
            return None

        async def start(self, config):
            pass

        async def resume(self, session_ref):
            pass

        async def send(self, text, images):
            pass

        async def peer(self, text, meta):
            pass

        async def interrupt(self):
            pass

        async def stop(self):
            pass

        async def stop_for_reload(self, interrupt: bool):
            self.stop_calls.append(interrupt)

        async def set_model(self, model):
            pass

        async def answer(self, question_id, answers):
            pass

        def open_questions(self):
            return []

        async def subagent_send(self, agent_id, text, send_id):
            return "hook"

        async def stop_subagent(self, agent_id):
            pass

        async def check_reload_work(self) -> int:
            self.check_calls += 1
            self.check_started.set()
            await self.allow_finish.wait()
            return self.work_count

    async def run():
        session = SessionConfig(
            session_id="conv-race",
            cwd=str(tmp_path),
            serve_socket=server.config.state / "flotilla.sock",
            flotilla_id=W1,
        )
        runner = Runner(server.config, _RaceDriver, session)
        runner.running = True
        runner.ready.set()
        drv = runner.driver

        # 1. Idle at entry, status flips busy=True while check_reload_work awaits -> refused without stopping.
        task = asyncio.create_task(runner.answer({"op": "stop_for_reload", "interrupt": False, "check_work": True}, None))
        await asyncio.wait_for(drv.check_started.wait(), timeout=2.0)
        drv.emit({"type": "status", "busy": True, "phase": "model"})
        drv.allow_finish.set()
        refused = await asyncio.wait_for(task, timeout=2.0)

        assert refused == {"ok": False, "error": "a turn is running", "busy": True}
        assert drv.check_calls == 1
        assert drv.stop_calls == []
        assert runner.running is True
        assert runner.done.is_set() is False

        # 2. With interrupt=True, check_work is ignored (even with work_count > 0 and busy=True) and stop_for_reload proceeds.
        drv.work_count = 2
        allowed = await runner.answer({"op": "stop_for_reload", "interrupt": True, "check_work": True}, None)
        assert allowed == {"ok": True, "subagent_delivered": [], "subagent_forwarded": []}
        assert drv.check_calls == 1
        assert drv.stop_calls == [True]
        assert runner.running is False
        assert runner.done.is_set() is True

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d16_failure_key_fallback_when_code_commits_missing():
    """D16: failure_key uses (serve_code_commit, runner_code_commit, session_id) when both code commits are non-None, else (serve_commit, runner_commit, session_id)."""
    ar = _ar()
    both = _board_of([
        {"type": "serve_revision", "commit": C, "code_commit": A, "ts": _ts(0)},
        _session_new(),
        {"type": "runner_revision", "session": W1, "commit": D, "code_commit": B, "ts": _ts(1)},
    ])
    assert ar.failure_key(both, both["sessions"]["w1"], "conv-1") == (A, B, "conv-1")

    one_none = _board_of([
        {"type": "serve_revision", "commit": C, "code_commit": A, "ts": _ts(0)},
        _session_new(),
        {"type": "runner_revision", "session": W1, "commit": D, "code_commit": None, "ts": _ts(1)},
    ])
    assert ar.failure_key(one_none, one_none["sessions"]["w1"], "conv-1") == (C, D, "conv-1")


def test_d10_d14_pre_feature_antigravity_without_reload_work_refused(tmp_path, monkeypatch):
    """D10/D14: Antigravity pre-feature runner without reload_work has reload_work_known=False, stays ineligible, and stop_for_reload refuses without touching the socket."""
    ar = _ar()

    async def run():
        server, home = _make_server(tmp_path, _stale_events(driver="antigravity"), prefix="rp-")
        sock = server.config.state / "run" / "conv-1.sock"
        hello = {
            "type": "reply",
            "op": "subscribe",
            "ok": True,
            "busy": False,
            "phase": "idle",
            "questions": [],
            "rate_limits": [],
            "background_tasks": [],
            "running_subagents": [],
            "last_error": None,
        }
        fake = _FakeRunnerSocket(sock, hello)
        await fake.start()
        link = RunnerLink(server, "conv-1")
        try:
            assert await _wait_until(lambda: link.connected)
            assert link.reload_work_known is False
            link.idle_since -= 500
            monkeypatch.setattr(server, "link", lambda n: link if n == "w1" else None)
            sess = server.log.board["sessions"]["w1"]
            assert ar.eligible(server, "w1", sess, time.monotonic(), time.time()) is False

            fake.ops.clear()
            with pytest.raises(control.Refused):
                await control.stop_for_reload(server, "w1", sess, interrupt=False, check_work=True)
            assert fake.ops == []
        finally:
            link.active = False
            link.task.cancel()
            with suppress(asyncio.CancelledError):
                await link.task
            await fake.close()
            shutil.rmtree(home, ignore_errors=True)

    asyncio.run(run())


def test_d10_d14_pre_feature_claude_without_reload_work_tasks_fallback(tmp_path, monkeypatch):
    """D10/D14: Pre-feature Claude runner without reload_work gates eligible() on tasks_known and checks op=tasks before stop_for_reload."""
    ar = _ar()

    async def run():
        # 1. Subscribe missing background_tasks/running_subagents -> tasks_known=False -> eligible() is False.
        server1, home1 = _make_server(tmp_path, _stale_events(driver="claude"), prefix="cl1-")
        sock1 = server1.config.state / "run" / "conv-1.sock"
        hello_no_tasks = {
            "type": "reply",
            "op": "subscribe",
            "ok": True,
            "busy": False,
            "phase": "idle",
            "questions": [],
            "rate_limits": [],
            "last_error": None,
        }
        fake1 = _FakeRunnerSocket(sock1, hello_no_tasks)
        await fake1.start()
        link1 = RunnerLink(server1, "conv-1")
        try:
            assert await _wait_until(lambda: link1.connected)
            assert link1.reload_work_known is False
            assert link1.tasks_known is False
            link1.idle_since -= 500
            monkeypatch.setattr(server1, "link", lambda n: link1 if n == "w1" else None)
            sess1 = server1.log.board["sessions"]["w1"]
            assert ar.eligible(server1, "w1", sess1, time.monotonic(), time.time()) is False
        finally:
            link1.active = False
            link1.task.cancel()
            with suppress(asyncio.CancelledError):
                await link1.task
            await fake1.close()
            shutil.rmtree(home1, ignore_errors=True)

        # 2. Subscribe with empty background_tasks/running_subagents (no reload_work) -> tasks_known=True -> eligible() is True;
        #    control.stop_for_reload(..., check_work=True) falls back to op="tasks" and refuses unknown/running/fallback.
        server2, home2 = _make_server(tmp_path, _stale_events(driver="claude"), prefix="cl2-")
        sock2 = server2.config.state / "run" / "conv-1.sock"
        hello_tasks = {
            "type": "reply",
            "op": "subscribe",
            "ok": True,
            "busy": False,
            "phase": "idle",
            "questions": [],
            "rate_limits": [],
            "background_tasks": [],
            "running_subagents": [],
            "last_error": None,
        }
        scripted_tasks: dict = {"type": "reply", "op": "tasks", "ok": True, "background_tasks": [], "running": []}
        scripted_stop: dict = {"type": "reply", "op": "stop_for_reload", "ok": True, "subagent_delivered": [], "subagent_forwarded": []}

        def on_op(req: dict) -> dict:
            if req.get("op") == "tasks":
                return dict(scripted_tasks)
            if req.get("op") == "stop_for_reload":
                return dict(scripted_stop)
            return {"type": "reply", "op": req.get("op"), "ok": True}

        fake2 = _FakeRunnerSocket(sock2, hello_tasks, on_op=on_op)
        await fake2.start()
        link2 = RunnerLink(server2, "conv-1")
        try:
            assert await _wait_until(lambda: link2.connected)
            # The link connects before the runner receives both startup requests.
            assert await _wait_until(lambda: {"status", "set_auto_background"} <= {r["op"] for r in fake2.ops}), fake2.ops
            assert link2.reload_work_known is False
            assert link2.tasks_known is True
            link2.idle_since -= 500
            monkeypatch.setattr(server2, "link", lambda n: link2 if n == "w1" else None)
            sess2 = server2.log.board["sessions"]["w1"]
            assert ar.eligible(server2, "w1", sess2, time.monotonic(), time.time()) is True

            # Refuses if tasks reply has non-empty running or background_tasks, or missing/non-list fields.
            bad_tasks_replies = [
                {"type": "reply", "op": "tasks", "ok": True, "background_tasks": [], "running": ["sub-1"]},
                {"type": "reply", "op": "tasks", "ok": True, "background_tasks": [{"id": "bg-1"}], "running": []},
                {"type": "reply", "op": "tasks", "ok": True, "background_tasks": []},
                {"type": "reply", "op": "tasks", "ok": True, "running": []},
                {"type": "reply", "op": "tasks", "ok": True, "background_tasks": None, "running": []},
                {"type": "reply", "op": "tasks", "ok": True, "background_tasks": [], "running": "not-a-list"},
            ]
            for reply in bad_tasks_replies:
                fake2.ops.clear()
                scripted_tasks = reply
                with pytest.raises(control.Refused):
                    await control.stop_for_reload(server2, "w1", sess2, interrupt=False, check_work=True)
                assert [r.get("op") for r in fake2.ops] == ["tasks"]

            # Refuses if stop_for_reload falls back to stop_for_compact.
            fake2.ops.clear()
            scripted_tasks = {"type": "reply", "op": "tasks", "ok": True, "background_tasks": [], "running": []}
            scripted_stop = {"type": "reply", "op": "stop_for_reload", "ok": False, "error": "unknown op stop_for_reload"}
            with pytest.raises(control.Refused):
                await control.stop_for_reload(server2, "w1", sess2, interrupt=False, check_work=True)
            assert [r.get("op") for r in fake2.ops] == ["tasks", "stop_for_reload"]

            # Succeeds when tasks has empty [] lists and stop_for_reload succeeds.
            fake2.ops.clear()
            scripted_stop = {"type": "reply", "op": "stop_for_reload", "ok": True, "subagent_delivered": [], "subagent_forwarded": []}
            await control.stop_for_reload(server2, "w1", sess2, interrupt=False, check_work=True)
            assert [r.get("op") for r in fake2.ops] == ["tasks", "stop_for_reload"]
        finally:
            link2.active = False
            link2.task.cancel()
            with suppress(asyncio.CancelledError):
                await link2.task
            await fake2.close()
            shutil.rmtree(home2, ignore_errors=True)

    asyncio.run(run())


def test_d8_d15_stay_stale_reload_once_per_serve_code_commit(tmp_path, monkeypatch):
    """D8/D15: Staying stale after reload runs at most once per serve code commit and skips when runner commit matches serve_code_commit."""
    ar = _ar()
    events = _stale_events()
    events[3] = {"type": "runner_revision", "session": W1, "commit": C, "code_commit": C, "ts": _ts(3)}
    server, home, _, now_mono, now_epoch = _setup_eligible_server(tmp_path, monkeypatch, events)

    calls: list[str] = []

    async def fake_reload(srv, name, interrupt=False, check_work=False):
        calls.append(name)  # new runner reports HEAD = C again
        return "ok"

    monkeypatch.setattr(control, "reload", fake_reload)
    monkeypatch.setattr(ar, "STAGGER_SECONDS", 0)

    async def run():
        for _ in range(3):
            ar.schedule_auto_reload(server)
            if server.auto_reload_task:
                await server.auto_reload_task
        assert len(calls) == 1
        assert len(server.log.board["auto_reloads"][W1]) == 1
        assert server.auto_reload_done[W1] == B
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], time.monotonic() + 500, time.time()) is False

        # Moving serve_revision to a new code_commit unlocks eligibility for one more reload.
        server.log.append({"type": "serve_revision", "commit": D, "code_commit": D, "ts": _ts(10)})
        assert ar.eligible(server, "w1", server.log.board["sessions"]["w1"], time.monotonic() + 500, time.time()) is True
        ar.schedule_auto_reload(server)
        if server.auto_reload_task:
            await server.auto_reload_task
        assert len(calls) == 2
        assert server.auto_reload_done[W1] == D

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)

    # When serve_code_commit is non-None and (runner_code_commit or runner_commit) == serve_code_commit, eligible() is False.
    events2 = _stale_events()
    events2[0] = {"type": "serve_revision", "commit": D, "code_commit": B, "ts": _ts(0)}
    events2[3] = {"type": "runner_revision", "session": W1, "commit": B, "code_commit": None, "ts": _ts(3)}
    server2, home2, _, now_mono2, now_epoch2 = _setup_eligible_server(tmp_path / "c2", monkeypatch, events2)
    try:
        assert ar.eligible(server2, "w1", server2.log.board["sessions"]["w1"], now_mono2, now_epoch2) is False
    finally:
        shutil.rmtree(home2, ignore_errors=True)


def test_d14_refusal_backoff_and_control_reload_no_log_on_refused(tmp_path, monkeypatch):
    """D14: Refusal sets REFUSAL_BACKOFF_SECONDS (300s) and last_auto_reload so repeated polls make 1 attempt; control.reload logs no reload event on Refused."""
    ar = _ar()
    assert ar.REFUSAL_BACKOFF_SECONDS == 300
    server, home, link, _, _ = _setup_eligible_server(tmp_path, monkeypatch)

    attempts: list[str] = []

    async def refuse_reload(srv, name, interrupt=False, check_work=False):
        attempts.append(name)
        raise control.Refused("w1: background work is running")

    async def run():
        with monkeypatch.context() as m:
            m.setattr(control, "reload", refuse_reload)
            m.setattr(ar, "STAGGER_SECONDS", 0)
            for _ in range(5):
                ar.schedule_auto_reload(server)
                if server.auto_reload_task:
                    await server.auto_reload_task
        assert len(attempts) == 1
        assert server.last_auto_reload is not None
        assert server.auto_reload_refusals.get(W1, 0.0) > time.monotonic()

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)

    # Direct control.reload logs 0 reload events when stop_for_reload raises Refused,
    # whereas Failed logs started + failed.
    server2, home2, link2, _, _ = _setup_eligible_server(tmp_path / "r2", monkeypatch)
    link2.add_dirs = []

    async def fake_live(srv, name):
        return control.Live(
            name=name,
            session=srv.log.board["sessions"][name],
            runner_pid=None,
            agent_pid=12345,
            processes=SimpleNamespace(argv=lambda _: []),
        )

    async def run_direct():
        monkeypatch.setattr(control, "live", fake_live)

        async def stop_refused(srv, name, sess, interrupt, check_work=False):
            raise control.Refused("background work is running")

        monkeypatch.setattr(control, "stop_for_reload", stop_refused)
        with pytest.raises(control.Refused):
            await control.reload(server2, "w1", interrupt=False, check_work=True)
        assert [e for e in server2.log.events if e["type"] == "reload"] == []

        async def stop_failed(srv, name, sess, interrupt, check_work=False):
            raise control.Failed("runner not reachable")

        monkeypatch.setattr(control, "stop_for_reload", stop_failed)
        with pytest.raises(control.Failed):
            await control.reload(server2, "w1", interrupt=False, check_work=True)
        assert [(e["step"], e["reason"]) for e in server2.log.events if e["type"] == "reload"] == [
            ("started", None),
            ("failed", "runner not reachable"),
        ]

    try:
        asyncio.run(run_direct())
    finally:
        shutil.rmtree(home2, ignore_errors=True)


# ---- D17-D18: notice_text, merge_reload_notices, chat_items, chat_image, snapshots.automatic_candidate


def test_d17_notice_text_and_merge_reload_notices_edge_cases():
    """D17/D18: notice_text formats commit[:7] or fallback; merge_reload_notices orders by epoch (Z vs .123Z, missing/bad ts), filters by session_id, and maps indices."""
    ar = _ar()
    assert ar.notice_text("abcdef123456") == "Reloaded automatically onto abcdef1"
    assert ar.notice_text(None) == "Reloaded automatically"
    assert ar.notice_text("") == "Reloaded automatically"

    board = _board_of([
        _session_new(conv_id="conv-cur"),
        {"type": "session_auto_reload", "session": W1, "name": "w1", "session_id": "conv-old", "from_commit": A, "commit": B, "ts": "2026-12-01T10:00:00Z"},
        {"type": "session_auto_reload", "session": W1, "name": "w1", "session_id": "conv-cur", "from_commit": A, "commit": "1234567890", "ts": "2026-12-01T10:00:05.000Z"},
        {"type": "session_auto_reload", "session": W1, "name": "w1", "session_id": "conv-cur", "from_commit": "1234567890", "commit": None, "ts": "2026-12-01T10:00:10Z"},
    ])
    sess = board["sessions"]["w1"]
    items = [
        {"kind": "user", "text": "no-ts"},
        {"kind": "user", "ts": "not-a-ts", "text": "bad-ts"},
        {"kind": "user", "ts": "2026-12-01T10:00:05Z", "text": "exact-epoch-before-or-equal"},
        {"kind": "assistant", "ts": "2026-12-01T10:00:05.123Z", "text": "after-05"},
        {"kind": "user", "ts": "2026-12-01T10:00:10.001Z", "text": "after-10"},
    ]
    merged, index_map = ar.merge_reload_notices(board, sess, "conv-cur", items)
    assert [(i["kind"], i.get("text")) for i in merged] == [
        ("user", "no-ts"),
        ("user", "bad-ts"),
        ("user", "exact-epoch-before-or-equal"),
        ("notice", "Reloaded automatically onto 1234567"),
        ("assistant", "after-05"),
        ("notice", "Reloaded automatically"),
        ("user", "after-10"),
    ]
    assert index_map == {0: 0, 1: 1, 2: 2, 4: 3, 6: 4}


def test_d17_d18_chat_items_without_transcript_subagent_and_chat_image_mapping(tmp_path):
    """D17/D18: chat_items merges notices when transcript is None (and excludes them for subagents); chat_image maps indices past notices and rejects notice/invalid indices; automatic_candidate ignores notices."""
    server, home = _make_server(tmp_path, [
        _session_new(conv_id="conv-1"),
        _session_state(conv_id="conv-1"),
        {"type": "session_auto_reload", "session": W1, "name": "w1", "session_id": "conv-1", "from_commit": A, "commit": "deadbeef1234", "ts": "2026-12-01T10:00:05.000Z"},
    ])

    async def run():
        # 1. transcript is None -> chat_items still returns the notice when agent is None.
        _, items_no_tr, _, _, _ = await control.chat_items(server, "w1", agent=None)
        assert items_no_tr == [{"kind": "notice", "ts": "2026-12-01T10:00:05.000Z", "text": "Reloaded automatically onto deadbee"}]

        # 2. Subagent chat excludes main-session reload notice and subagent chat_image stays unshifted.
        red = png((255, 0, 0))
        blue = png((0, 0, 255))
        sub_path = server.config.claude_home / "projects" / "x" / "conv-1" / "subagents" / "agent-sub1.jsonl"
        sub_path.parent.mkdir(parents=True, exist_ok=True)
        sub_recs = [
            {**user_with_images("2026-12-01T10:00:01.000Z", "sub img", image_block(blue)), "isSidechain": True, "agentId": "sub1"},
        ]
        sub_path.write_text("".join(json.dumps(r) + "\n" for r in sub_recs))

        main_path = server.config.claude_home / "projects" / "x" / "conv-1.jsonl"
        main_recs = [
            user_prompt("2026-12-01T10:00:01.000Z", "before"),
            user_with_images("2026-12-01T10:00:08.000Z", "after", image_block(red)),
        ]
        main_path.write_text("".join(json.dumps(r) + "\n" for r in main_recs))

        _, main_items, _, _, _ = await control.chat_items(server, "w1", agent=None)
        assert [(i["kind"], i.get("text")) for i in main_items] == [
            ("user", "before"),
            ("notice", "Reloaded automatically onto deadbee"),
            ("user", "after"),
        ]

        _, sub_items, _, _, _ = await control.chat_items(server, "w1", agent="sub1")
        assert [i["kind"] for i in sub_items] == ["user"]
        assert await control.chat_image(server, "w1", 0, 0, agent="sub1") == (blue, "image/png")

        # 3. Main chat_image maps index 2 -> transcript index 1, and rejects -1, out-of-range, and notice index 1.
        assert await control.chat_image(server, "w1", 2, 0) == (red, "image/png")
        for bad_idx in (-1, 1, 3, 99):
            with pytest.raises(control.Unknown):
                await control.chat_image(server, "w1", bad_idx, 0)

        # 4. snapshots.automatic_candidate ignores notice (does not read chat_items notices as a user turn).
        server.log.append({"type": "setting", "key": "compact_context_tokens", "value": 1000, "ts": _ts(1)})
        link = _fake_link(time.monotonic() - 10)
        link.stop_for_compact = True
        link.compact_context = 2000
        server.runners["conv-1"] = link
        assert snapshots.automatic_candidate(server, "w1", server.log.board["sessions"]["w1"]) == ("conv-1", 1000)

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)


# ---- Property tests (hypothesis)


@given(
    board_on=st.booleans(),
    override=st.one_of(st.none(), st.booleans()),
)
def test_d6_property_effective_matches_spec(board_on, override):
    """D6 (property): effective returns explicit bool override when present, otherwise board setting."""
    ar = _ar()
    board = empty_board()
    board["settings"]["auto_reload"] = board_on
    session = {"kind": "sdk", "auto_reload": override}
    want = override if isinstance(override, bool) else board_on
    assert ar.effective(board, session) is want


_TS_TEXTS = st.one_of(
    st.none(),
    st.just("bad-ts"),
    st.integers(min_value=0, max_value=30).flatmap(
        lambda s: st.sampled_from([f"2026-12-01T10:00:{s:02d}Z", f"2026-12-01T10:00:{s:02d}.123Z"])
    ),
)


@given(
    item_specs=st.lists(st.tuples(_TS_TEXTS, st.text(min_size=1, max_size=8)), max_size=12),
    reload_specs=st.lists(
        st.tuples(
            st.sampled_from(["conv-cur", "conv-other"]),
            st.integers(min_value=0, max_value=30),
            st.booleans(),
            st.one_of(st.none(), st.just(""), st.text(alphabet="0123456789abcdef", min_size=1, max_size=40)),
        ),
        max_size=8,
    ),
)
def test_d17_d18_property_merge_reload_notices_order_and_index_map(item_specs, reload_specs):
    """D17/D18 (property): merge_reload_notices preserves transcript order, places notices by epoch, and keeps an exact inverse index map."""
    ar = _ar()
    board = empty_board()
    log.apply(board, _session_new(conv_id="conv-cur"))
    for cid, sec, with_ms, commit in reload_specs:
        ts = f"2026-12-01T10:00:{sec:02d}.500Z" if with_ms else f"2026-12-01T10:00:{sec:02d}Z"
        log.apply(
            board,
            {
                "type": "session_auto_reload",
                "session": W1,
                "name": "w1",
                "session_id": cid,
                "from_commit": A,
                "commit": commit,
                "ts": ts,
            },
        )
    # Sort only parseable timestamps chronologically (as real transcripts are), leaving None/"bad-ts" in place.
    valid_indices = []
    valid_ts = []
    for idx, (ts, _txt) in enumerate(item_specs):
        if isinstance(ts, str):
            try:
                epoch(ts)
            except ValueError:
                pass
            else:
                valid_indices.append(idx)
                valid_ts.append(ts)
    valid_ts.sort(key=epoch)
    ordered_specs = list(item_specs)
    for idx, ts in zip(valid_indices, valid_ts):
        ordered_specs[idx] = (ts, ordered_specs[idx][1])

    items = [{"kind": "user", "text": f"{i}:{txt}", **({"ts": ts} if ts is not None else {})} for i, (ts, txt) in enumerate(ordered_specs)]
    sess = board["sessions"]["w1"]
    merged, index_map = ar.merge_reload_notices(board, sess, "conv-cur", items)

    expected_notices = [r for r in board["auto_reloads"].get(W1, []) if r["session_id"] == "conv-cur"]
    assert len(merged) == len(items) + len(expected_notices)

    # Every original item appears in exact order and maps back via index_map == i - K.
    seen_orig: list[int] = []
    notices_before = 0
    for merged_i, item in enumerate(merged):
        if item.get("kind") == "notice":
            assert merged_i not in index_map
            notices_before += 1
        else:
            orig_i = index_map[merged_i]
            assert orig_i == merged_i - notices_before
            assert item == items[orig_i]
            seen_orig.append(orig_i)
    assert seen_orig == list(range(len(items)))

    # Parseable timestamps across merged items are monotonic non-decreasing by epoch().
    parsed_epochs: list[float] = []
    for item in merged:
        ts = item.get("ts")
        if isinstance(ts, str):
            try:
                parsed_epochs.append(epoch(ts))
            except ValueError:
                pass
    assert parsed_epochs == sorted(parsed_epochs)


@given(
    renames=st.lists(st.text(alphabet="abcdefg", min_size=2, max_size=5), min_size=1, max_size=5),
    override=st.one_of(st.none(), st.booleans()),
    forget=st.booleans(),
)
def test_d2_d3_property_fold_and_rename_invariants(renames, override, forget):
    """D2/D3 (property): session_reload_settings and session_auto_reload track stable ID across renames, resolve_renames updates names, and session_forget cleans auto_reloads."""
    events: list[dict] = [_session_new(name="w0", sid=W1, conv_id="conv-1", sec=1)]
    cur = "w0"
    sec = 2
    for candidate in renames:
        nxt = f"{candidate}_{sec}"
        events.append({"type": "session_rename", "old": cur, "new": nxt, "ts": _ts(sec)})
        cur = nxt
        sec += 1
        events.append({"type": "session_reload_settings", "session": W1, "auto_reload": override, "ts": _ts(sec)})
        sec += 1
        events.append({
            "type": "session_auto_reload",
            "session": W1,
            "name": cur,
            "session_id": "conv-1",
            "from_commit": A,
            "commit": B,
            "ts": _ts(sec),
        })
        sec += 1
    if forget:
        events.append({"type": "session_forget", "name": cur, "ts": _ts(sec)})

    board = _board_of(events)
    if forget:
        assert cur not in board["sessions"]
        assert W1 not in board["auto_reloads"]
    else:
        assert board["sessions"][cur]["auto_reload"] is override
        assert len(board["auto_reloads"][W1]) == len(renames)
        resolved = resolve_renames([dict(e) for e in events])
        assert all(e["name"] == cur for e in resolved if e["type"] == "session_auto_reload")
