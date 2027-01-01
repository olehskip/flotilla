"""Cross-session responsiveness under slow host I/O."""

import asyncio
import subprocess
import threading
from datetime import UTC, datetime, timedelta

import pytest

from flotilla import control
from flotilla.infra.host import Processes
from test_alert_fixes import make_server
from test_overview_order import add_session
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """Provide two SDK sessions with distinct synthetic runner and agent PIDs."""
    server, _ = make_server(tmp_path)
    server.log.append({"type": "session_forget", "name": "w1"})
    _, sid_a = add_session(server, tmp_path, "A")
    _, sid_b = add_session(server, tmp_path, "B")
    runners = {sid_a: 101, sid_b: 102}
    server.runner_pids.update({sid: (pid, 1) for sid, pid in runners.items()})
    monkeypatch.setattr(
        control, "live_runner_pid", lambda config, sid, **kw: runners[sid]
    )
    monkeypatch.setattr(
        Processes, "find_agent", lambda self, pid, *args: (pid + 100, "claude")
    )
    try:
        yield server
    finally:
        server.log.db.close()


def hold_probe(monkeypatch, owner, method, target):
    """Block the selected host probe until the test releases it."""
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    probe = getattr(owner, method)

    def delayed(first, key, *args, **kwargs):
        """Notify the loop when the host probe starts."""
        if key == target:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "host probe blocked the event loop"
        return probe(first, key, *args, **kwargs)

    monkeypatch.setattr(owner, method, delayed)
    return entered, release


def test_slow_send_does_not_hold_other_sessions(sessions, monkeypatch):
    """D1. Queue B while A's host lookup is still pending."""
    server = sessions

    async def scenario():
        entered, release = hold_probe(
            monkeypatch, control, "live_runner_pid", server.log.session_ids["A"]
        )
        pending = asyncio.create_task(control.send(server, "A", "first"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            receipt_b = await asyncio.wait_for(control.send(server, "B", "hello"), 2)
            assert not pending.done()
        finally:
            release.set()
            receipt_a = await pending
        for name, receipt, text in [
            ("A", receipt_a, "first"),
            ("B", receipt_b, "hello"),
        ]:
            session_id = server.log.board["sessions"][name]["id"]
            queue = server.log.board["queues"][session_id]
            assert receipt == {"id": queue[0]["id"], "state": "queued"}
            assert [(item["text"], item["state"]) for item in queue] == [
                (text, "queued")
            ]

    asyncio.run(scenario())


def test_replaced_send_target_is_refused(sessions, tmp_path, monkeypatch):
    """D2. A host lookup for an old identity cannot authorize a replacement."""
    server = sessions

    async def scenario():
        with pytest.raises(control.Refused, match="^empty text$"):
            await control.send(server, "A", "  ")
        old_id = server.log.board["sessions"]["A"]["id"]
        entered, release = hold_probe(
            monkeypatch, control, "live_runner_pid", server.log.session_ids["A"]
        )
        pending = asyncio.create_task(
            control.send(server, "A", "first", expected_session_id=old_id)
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            server.log.append({"type": "session_forget", "name": "A"})
            replacement, _ = add_session(server, tmp_path, "A")
        finally:
            release.set()
        with pytest.raises(control.Refused, match="^The session changed$"):
            await pending
        assert server.log.board["queues"].get(replacement, []) == []

    asyncio.run(scenario())


def test_slow_process_tree_allows_board_and_chat(sessions, monkeypatch):
    """D3. Read the board and B's chat during A's stalled process tree traversal."""
    server = sessions

    async def scenario():
        entered, release = hold_probe(monkeypatch, Processes, "find_agent", 101)
        pending = asyncio.create_task(control.send(server, "A", "first"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert set(server.board()["sessions"]) == {"A", "B"}
            chat = await control.chat(server, "B", after=None, limit=20)
            assert chat["session_id"] == server.log.session_ids["B"]
            assert not pending.done()
        finally:
            release.set()
            await pending

    asyncio.run(scenario())


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_chat_survives_timeout_and_focus_bursts():
    """D4–D5. Exercise retry, focus, timeout recovery and late chat replies in Chromium."""
    result = subprocess.run(
        ["node", "e2e/stress-contention.mjs"],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_usage_history_tracks_source_identity_and_retention(sessions):
    """D6. Preserve usage history across rename, forget, old events and unknown windows."""
    from flotilla.usage.usage_left import usage_left
    from flotilla.log import format_ts
    from test_ux_qol_wave2 import _rate_limit_event

    server = sessions
    now = datetime.now(UTC)
    for name, window, day in [
        ("A", "five_hour", 10),
        ("A", "five_hour", 2),
        ("B", "seven_day", 1),
        ("A", "unknown_window", 1),
    ]:
        server.log.append(
            _rate_limit_event(
                window,
                0.4,
                format_ts(now + timedelta(days=1)),
                ts=format_ts(now - timedelta(days=day)),
                session=server.log.board["sessions"][name]["id"],
            )
        )
    server.log.append(
        {
            "type": "session_rename",
            "old": "A",
            "new": "renamed",
            "screen": "flotilla_renamed",
        }
    )
    server.log.append({"type": "session_forget", "name": "B"})
    usage = usage_left(server)
    assert [(row["type"], row["session"]) for row in usage["history"]] == [
        ("five_hour", "renamed"),
        ("seven_day", None),
        ("unknown_window", "renamed"),
    ]


def test_runner_write_deadline_closes_socket(tmp_path, monkeypatch):
    """D3. A stalled runner write consumes the RPC deadline and closes its socket."""
    from unittest.mock import AsyncMock, Mock

    from flotilla.sdk import call_outcome

    async def scenario():
        writer = Mock()
        writer.drain = AsyncMock(side_effect=asyncio.Event().wait)
        writer.wait_closed = AsyncMock()
        monkeypatch.setattr(
            asyncio,
            "open_unix_connection",
            AsyncMock(return_value=(asyncio.StreamReader(), writer)),
        )
        outcome = await asyncio.wait_for(
            call_outcome(tmp_path / "runner.sock", {"op": "status"}, 0.05), timeout=1
        )
        assert outcome == ("timeout", None)
        writer.drain.assert_awaited_once()
        writer.close.assert_called_once()

    asyncio.run(scenario())


def test_explicit_poll_retries_when_runner_pids_mutates_concurrently(sessions, monkeypatch):
    """Explicit lifecycle Server.poll() must re-sample instead of silently dropping state on concurrent runner_pids changes."""
    from flotilla.server import _HostSample

    server = sessions
    sid_a = server.log.session_ids["A"]
    sid_b = server.log.session_ids["B"]
    server.log.append(
        {
            "type": "session_state",
            "name": "A",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": sid_a,
            "cwd": None,
        }
    )
    reads = 0
    orig_read = _HostSample.read

    def mutated_read(config, targets, known):
        nonlocal reads
        reads += 1
        if reads == 1:
            server.runner_pids[sid_b] = (999902, 999)
        return orig_read(config, targets, known)

    monkeypatch.setattr(_HostSample, "read", staticmethod(mutated_read))

    async def scenario():
        async with server.lock:
            await server.poll()

    asyncio.run(scenario())
    assert reads == 2
    assert server.log.board["sessions"]["A"]["running"] is False
