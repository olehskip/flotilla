"""Tests for specs/agy-internal-errors.md D1-D4: Antigravity/Claude turn errors, alerts, Telegram, and properties."""

import asyncio
import json
import os
import socket
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import get_args

import pytest
from acp_fake import acp_config, acp_inbox, acp_op, acp_sid_of, install_acp_fake
from conftest import TS_RE, needs_screen, quiet, wait_for
from ctl_fixtures import events_of, post, start, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from sdk_fixtures import (
    RunnerConn,
    fake_op,
    inbox,
    install_sdk_fake,
    runner_request,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
    start_runner,
    starts,
)
import agy_transcript_fixtures as fx
from test_alert_fixes import make_server
from test_antigravity_driver import DriverEnv
from test_agy_out_of_band import _await, _chunk, _tool_end, _tool_start, agy_env  # noqa: F401
from test_telegram import board_link, find_kinds, link, set_kind, start_tg, tg, tg_quiet, wait_sent  # noqa: F401

from flotilla.coordination.alerts import check_alerts
from flotilla.api.telegram import Kind
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver, extract_warning_error
from flotilla.drivers.base import SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from flotilla.log import fold
from flotilla.coordination.messages import attention
from flotilla.server import Config, Server
from flotilla.safety.telegram import KINDS


def _idle_idx(events: list[dict], start_at: int = 0) -> int:
    return next(
        i
        for i in range(start_at, len(events))
        if events[i] == {"type": "status", "busy": False, "phase": "idle"}
    )


def _error_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "error"]


def _session_errors(flotilla, name: str | None = None) -> list[dict]:
    return [
        e
        for e in events_of(flotilla, "session_error")
        if name is None or e.get("name") == name
    ]


def _user_error_alerts(flotilla, session_id: str | None = None) -> list[dict]:
    return [
        e
        for e in events_of(flotilla, "user_alert")
        if e.get("kind") == "session_error"
        and (session_id is None or e.get("session") == session_id)
    ]


def _stable_id(flotilla, name: str) -> str:
    ids = [e.get("id") for e in events_of(flotilla, "session_new") if e.get("name") == name]
    assert ids and ids[-1], ids
    return ids[-1]


# ---- D1: extract_warning_error, AntigravityDriver & ClaudeDriver turn error detection


def test_d1_extract_warning_error():
    """D1: extract_warning_error returns trimmed message after leading ⚠ on the last non-empty line, else None."""
    assert extract_warning_error(None) is None
    assert extract_warning_error("") is None
    assert extract_warning_error("   \n\t\n  ") is None
    assert extract_warning_error("⚠") is None
    assert extract_warning_error("  ⚠   \n\n  ") is None
    assert extract_warning_error("normal output") is None
    assert extract_warning_error("⚠ earlier error\nrecovered fine\n") is None
    assert extract_warning_error("inline ⚠ warning") is None

    assert (
        extract_warning_error("⚠ agent executor error: CORTEX_STEP_STATUS_CANCELED")
        == "agent executor error: CORTEX_STEP_STATUS_CANCELED"
    )
    assert (
        extract_warning_error("Working...\n  ⚠   quota exhausted  \n\n  ")
        == "quota exhausted"
    )


def test_d1_warning_error_ending_turn_and_mid_turn_recovery(tmp_path, monkeypatch):
    """D1: mid-turn ⚠ followed by a tool_call or non-⚠ text emits no error; ⚠ ending a turn emits error before idle."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            for prompt in ("one [warn_recover]", "two [warn_recover_tool_only]", "three [warn_recover_text]"):
                events.clear()
                await drv.send(prompt, [])
                await _await(
                    lambda: {"type": "status", "busy": False, "phase": "idle"} in events,
                    timeout=5.0,
                    msg=lambda: events,
                )
                assert _error_events(events) == [], (prompt, events)

            events.clear()
            await drv.send("four [warn_error]", [])
            await _await(
                lambda: {"type": "status", "busy": False, "phase": "idle"} in events,
                timeout=5.0,
                msg=lambda: events,
            )
            errs = _error_events(events)
            assert errs == [{"type": "error", "text": "agent executor error: CORTEX_STEP_STATUS_CANCELED"}], events
            assert events.index(errs[0]) < _idle_idx(events), events
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d1_oob_idle_flush_warning_emits_error_before_idle_and_respects_suppression(agy_env, monkeypatch):
    """D1: _idle_flush_after emits error before idle on non-suppressed ⚠ text without a later tool, never twice."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.15)
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)

            # Non-suppressed OOB ⚠ text flushed by idle debounce
            events.clear()
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk("⚠ oob idle crash")]})
            await _await(
                lambda: {"type": "status", "busy": False, "phase": "idle"} in events,
                timeout=3.0,
                msg=lambda: events,
            )
            errs = _error_events(events)
            assert errs == [{"type": "error", "text": "oob idle crash"}], events
            assert events.index(errs[0]) < _idle_idx(events), events

            # OOB ⚠ followed by a tool call opened before flush -> no error
            events.clear()
            acp_op(
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        _chunk("⚠ recovered by tool"),
                        _tool_start("tc-oob", "Bash", {"command": "echo ok"}),
                        _tool_end("tc-oob", "completed", "ok\n"),
                    ],
                },
            )
            await _await(
                lambda: {"type": "status", "busy": False, "phase": "idle"} in events,
                timeout=3.0,
                msg=lambda: events,
            )
            assert _error_events(events) == [], events

            # A transcript line of a ⚠ text suppresses the duplicate idle flush of the same text (D25)
            events.clear()
            fx.add(fx.transcript(agy_home, acp_sid), fx.text(1, "⚠ synced once"))
            await _await(
                lambda: len(_error_events(events)) == 1 and not drv.busy,
                timeout=3.0,
                msg=lambda: events,
            )
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk("⚠ synced once")]})
            await _await(lambda: {"type": "block_end"} in events, timeout=3.0, msg=lambda: events)
            await asyncio.sleep(0.1)
            assert _error_events(events) == [{"type": "error", "text": "synced once"}], events
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d1_prompt_result_error_field_and_abnormal_stop_reasons(tmp_path, monkeypatch):
    """D1: result.error and abnormal stopReason emit at most one error before idle; missing/None stopReason emits none."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def send_and_collect(prompt: str, **cfg_kw) -> list[dict]:
        events.clear()
        acp_config(env, **cfg_kw)
        await drv.send(prompt, [])
        await _await(
            lambda: {"type": "status", "busy": False, "phase": "idle"} in events,
            timeout=5.0,
            msg=lambda: events,
        )
        return list(events)

    drv = AntigravityDriver(events.append)

    async def run():
        await drv.start(cfg)
        try:
            for err_val, want in [
                ("upstream failed", "upstream failed"),
                ({"code": 500, "message": "gateway timeout"}, "gateway timeout"),
            ]:
                got = await send_and_collect("err field", prompt_result_error=err_val)
                errs = _error_events(got)
                assert errs == [{"type": "error", "text": want}], (err_val, got)
                assert got.index(errs[0]) < _idle_idx(got), got

            for reason in ("refusal", "max_tokens", "max_turn_requests", "error"):
                got = await send_and_collect(f"stop {reason}", prompt_stop_reason=reason)
                errs = _error_events(got)
                assert errs == [{"type": "error", "text": f"turn stopped: {reason}"}], (reason, got)
                assert got.index(errs[0]) < _idle_idx(got), got

            # Combined abnormal stopReason + ⚠ text -> at most one error, preferring extracted ⚠ text
            got = await send_and_collect("both [warn_error]", prompt_stop_reason="error")
            errs = _error_events(got)
            assert errs == [{"type": "error", "text": "agent executor error: CORTEX_STEP_STATUS_CANCELED"}], got
            assert got.index(errs[0]) < _idle_idx(got), got

            # Missing / None result or stopReason -> no error
            for cfg_kw in (
                {"prompt_stop_reason": None},
                {"prompt_stop_reason": None, "null_stop_reason": True},
                {"prompt_result": None},
            ):
                got = await send_and_collect("ok", **cfg_kw)
                assert _error_events(got) == [], (cfg_kw, got)
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d1_unrequested_cancelled_vs_interrupt_cancelled(tmp_path, monkeypatch):
    """D1: stopReason='cancelled' without interrupt() emits error before idle; interrupt() suppresses it for that turn."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            # Unrequested cancelled -> error before idle
            events.clear()
            acp_config(env, prompt_stop_reason="cancelled")
            await drv.send("turn 1", [])
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events, timeout=5.0)
            errs = _error_events(events)
            assert errs == [{"type": "error", "text": "turn stopped: cancelled"}], events
            assert events.index(errs[0]) < _idle_idx(events), events

            # User-initiated interrupt() -> cancelled emits no error
            events.clear()
            acp_config(env)
            await drv.send("turn 2 [hold_bare]", [])
            await _await(lambda: len(acp_inbox(env, cfg.session_id)) == 2, timeout=5.0)
            await drv.interrupt()
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events, timeout=5.0)
            assert _error_events(events) == [], events

            # Subsequent non-interrupted cancelled turn emits error again
            events.clear()
            acp_config(env, prompt_stop_reason="cancelled")
            await drv.send("turn 3", [])
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events, timeout=5.0)
            assert _error_events(events) == [{"type": "error", "text": "turn stopped: cancelled"}], events
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d1_prompt_rpc_error_and_unexpected_exit_emit_error_before_idle(tmp_path, monkeypatch):
    """D1: JSON-RPC error on session/prompt and unexpected subprocess exit emit error BEFORE status: idle."""
    env1 = DriverEnv(tmp_path / "rpc", monkeypatch)
    cfg1 = env1.config()
    events1: list[dict] = []

    async def run_rpc():
        acp_config(env1, prompt_rpc_error={"code": -32000, "message": "quota exceeded"})
        drv = AntigravityDriver(events1.append)
        await drv.start(cfg1)
        try:
            events1.clear()
            await drv.send("hello", [])
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events1, timeout=5.0)
        finally:
            await drv.stop()

    asyncio.run(run_rpc())
    errs1 = _error_events(events1)
    assert len(errs1) == 1 and "quota exceeded" in errs1[0]["text"], events1
    assert events1.index(errs1[0]) < _idle_idx(events1), events1

    env2 = DriverEnv(tmp_path / "eof", monkeypatch)
    cfg2 = env2.config()
    events2: list[dict] = []

    async def run_eof():
        drv = AntigravityDriver(events2.append)
        await drv.start(cfg2)
        events2.clear()
        await drv.send("boom [eof]", [])
        await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events2, timeout=5.0)

    asyncio.run(run_eof())
    errs2 = _error_events(events2)
    assert len(errs2) == 1 and errs2[0].get("ended") is True, events2
    assert events2.index(errs2[0]) < _idle_idx(events2), events2


def test_d1_claude_driver_interrupt_and_resume_suppress_cancel_error_while_real_error_emits(sdk, monkeypatch):
    """D1: ClaudeDriver suppresses error on interrupt() and resume()'s interrupt, but emits real ResultMessage(is_error=True)."""
    monkeypatch.setenv("PATH", f"{sdk.bin}:{os.environ.get('PATH', '')}")
    sid = str(uuid.uuid4())
    cfg = SessionConfig(session_id=sid, cwd=str(sdk.base), serve_socket=sdk.sock)
    events: list[dict] = []

    async def run():
        drv = ClaudeDriver(events.append)
        await drv.start(cfg)
        try:
            # 1. User interrupt() suppresses cancellation ResultMessage
            events.clear()
            await drv.send("one [hold]", [])
            await _await(lambda: len(inbox(sdk, sid)) == 1, timeout=10.0)
            await drv.interrupt()
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events, timeout=10.0)
            assert _error_events(events) == [], events

            # 2. resume() during active turn interrupts and suppresses cancellation ResultMessage
            events.clear()
            await drv.send("two [hold]", [])
            await _await(lambda: len(inbox(sdk, sid)) == 2, timeout=10.0)
            await drv.resume(sid)
            await _await(lambda: starts(sdk, sid) == ["new", "resume"], timeout=10.0)
            assert _error_events(events) == [], events

            # 3. Real ResultMessage(is_error=True) without interrupt still emits error before idle
            events.clear()
            await drv.send("three [hold]", [])
            await _await(lambda: len(inbox(sdk, sid)) == 3, timeout=10.0)
            fake_op(
                sdk,
                sid,
                {
                    "op": "emit",
                    "lines": [
                        {
                            "type": "result",
                            "subtype": "error_during_execution",
                            "duration_ms": 5,
                            "duration_api_ms": 4,
                            "is_error": True,
                            "num_turns": 1,
                            "session_id": sid,
                            "result": "real claude failure",
                            "usage": {
                                "input_tokens": 1,
                                "output_tokens": 1,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0,
                            },
                            "total_cost_usd": 0.0,
                            "uuid": str(uuid.uuid4()),
                        }
                    ],
                },
            )
            await _await(lambda: {"type": "status", "busy": False, "phase": "idle"} in events, timeout=10.0)
            errs = _error_events(events)
            assert errs == [{"type": "error", "text": "real claude failure"}], events
            assert events.index(errs[0]) < _idle_idx(events), events
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D2: Runner, RunnerLink, EventLog, fold, attention, alerts, replay, no auto-continue


@needs_screen
def test_d2_runner_enriches_error_holds_last_error_and_clears_on_busy(ctl):
    """D2: Runner.take adds id/ts to error events, subscribe returns last_error, and status busy=True clears last_error."""
    install_acp_fake(ctl)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    r = start_runner(ctl, None, pre=("--driver", "antigravity"))
    c1 = RunnerConn(runner_sock(ctl, r.sid))
    try:
        sub1 = c1.request({"op": "subscribe"})
        assert sub1.get("ok") is True and sub1.get("last_error") is None, sub1

        assert runner_request(ctl, r.sid, {"op": "send", "id": "u1", "text": "fail [warn_error]"})["ok"] is True
        err_line = c1.wait_line(lambda l: l.get("type") == "error", timeout=10.0)
        assert err_line is not None, c1.lines
        assert err_line["text"] == "agent executor error: CORTEX_STEP_STATUS_CANCELED"
        assert isinstance(err_line.get("id"), str) and len(err_line["id"]) == 32 and uuid.UUID(err_line["id"])
        assert TS_RE.match(err_line.get("ts") or ""), err_line

        c2 = RunnerConn(runner_sock(ctl, r.sid))
        try:
            sub2 = c2.request({"op": "subscribe"})
            assert sub2.get("last_error") == err_line, sub2
        finally:
            c2.close()

        assert runner_request(ctl, r.sid, {"op": "send", "id": "u2", "text": "next [hold]"})["ok"] is True
        assert c1.wait_line(lambda l: l.get("type") == "status" and l.get("busy") is True, timeout=10.0) is not None

        c3 = RunnerConn(runner_sock(ctl, r.sid))
        try:
            sub3 = c3.request({"op": "subscribe"})
            assert sub3.get("last_error") is None, sub3
        finally:
            c3.close()

        acp_op(ctl, acp_sid_of(ctl, r.sid), {"op": "release"})
    finally:
        c1.close()
        r.stop()


def test_d2_fold_initializes_sets_clears_session_error():
    """D2: fold() initializes error=None on session_new, sets {text, ts} on session_error, and clears on text=None, session_conversation, session_new."""
    base = [
        {
            "ts": "2026-11-18T10:00:00.000Z",
            "type": "session_new",
            "id": "sid1",
            "name": "a1",
            "agent": "antigravity",
            "screen": "flotilla_a1",
            "dir": "/tmp/a1",
            "session_id": "s1",
            "role": "worker",
        },
        # Unknown session error is ignored safely
        {
            "ts": "2026-11-18T10:00:01.000Z",
            "type": "session_error",
            "name": "missing",
            "text": "ignored",
            "ended": False,
        },
    ]
    b0 = fold(base)
    assert "missing" not in b0["sessions"]
    assert b0["sessions"]["a1"]["error"] is None

    err1 = {
        "ts": "2026-11-18T10:00:02.000Z",
        "type": "session_error",
        "name": "a1",
        "text": "executor failed",
        "ended": False,
        "error_id": "e1",
    }
    b1 = fold([*base, err1])
    assert b1["sessions"]["a1"]["error"] == {"text": "executor failed", "ts": "2026-11-18T10:00:02.000Z"}

    clear1 = {"ts": "2026-11-18T10:00:03.000Z", "type": "session_error", "name": "a1", "text": None}
    assert fold([*base, err1, clear1])["sessions"]["a1"]["error"] is None

    err2 = {
        "ts": "2026-11-18T10:00:04.000Z",
        "type": "session_error",
        "name": "a1",
        "text": "second error",
        "ended": False,
        "error_id": "e2",
    }
    conv = {"ts": "2026-11-18T10:00:05.000Z", "type": "session_conversation", "name": "a1", "session_id": "s2"}
    assert fold([*base, err2, conv])["sessions"]["a1"]["error"] is None

    renew = {**base[0], "ts": "2026-11-18T10:00:06.000Z", "session_id": "s3"}
    assert fold([*base, err2, renew])["sessions"]["a1"]["error"] is None


def test_d2_attention_includes_error_when_session_error_set():
    """D2: attention() includes 'error' whenever session.get('error') is not None."""
    sess_ok = {"status": "idle", "running": True, "harness": {"state": "current"}, "error": None}
    assert "error" not in attention("a1", sess_ok, [], [])

    sess_err = {
        "status": "idle",
        "running": True,
        "harness": {"state": "current"},
        "error": {"text": "boom", "ts": "2026-11-18T10:00:00.000Z"},
    }
    assert "error" in attention("a1", sess_err, [], [])


def test_d2_check_alerts_resolves_session_error_on_clear_or_forgotten(tmp_path):
    """D2: Resolve an error on clear and close it atomically on forget."""
    srv1, bid1 = make_server(tmp_path / "clear")
    srv1.log.append({
        "ts": "2026-11-15T22:01:00.000Z",
        "type": "session_error",
        "name": "w1",
        "text": "executor failed",
        "ended": False,
        "error_id": "e1",
    })
    srv1.log.append({
        "ts": "2026-11-15T22:01:00.000Z",
        "type": "user_alert",
        "id": "ua-err-1",
        "kind": "session_error",
        "session": bid1,
        "text": "executor failed",
        "data": {"ended": False, "error_id": "e1"},
    })
    check_alerts(srv1)
    assert [e for e in srv1.log.events if e["type"] == "user_alert_resolved"] == []

    srv1.log.append({
        "ts": "2026-11-15T22:02:00.000Z",
        "type": "session_error",
        "name": "w1",
        "text": None,
    })
    check_alerts(srv1)
    resolved = [e for e in srv1.log.events if e["type"] == "user_alert_resolved"]
    assert len(resolved) == 1 and resolved[0]["id"] == "ua-err-1", resolved

    srv2, bid2 = make_server(tmp_path / "gone")
    srv2.log.append({
        "ts": "2026-11-15T22:01:00.000Z",
        "type": "session_error",
        "name": "w1",
        "text": "crashed",
        "ended": True,
        "error_id": "e2",
    })
    srv2.log.append({
        "ts": "2026-11-15T22:01:00.000Z",
        "type": "user_alert",
        "id": "ua-err-2",
        "kind": "session_error",
        "session": bid2,
        "text": "crashed",
        "data": {"ended": True, "error_id": "e2"},
    })
    forgotten_at = "2026-11-15T22:02:00.000Z"
    srv2.log.append({"ts": forgotten_at, "type": "session_forget", "name": "w1"})
    alert = srv2.log.board["user_alerts"]["ua-err-2"]
    assert alert["resolved_ts"] == alert["seen_ts"] == forgotten_at
    check_alerts(srv2)
    assert [e for e in srv2.log.events if e["type"] == "user_alert_resolved"] == []


def test_d2_runner_link_ignores_blank_error_and_clears_when_subscribe_is_busy():
    """D2: RunnerLink ignores whitespace-only error events and clears stale session['error'] when subscribe reports busy=True, last_error=None."""
    from flotilla.sdk import RunnerLink

    with tempfile.TemporaryDirectory(prefix="fl-") as td:
        base = Path(td)
        home = base / "h"
        run_dir = home / "state" / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        claude_home = base / "cl"
        (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
        harness = base / "harness.md"
        harness.write_text("rules\n")
        dist = base / "dist"
        dist.mkdir(parents=True, exist_ok=True)

        server = Server(Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1", frontend_dist=dist))
        bid = uuid.uuid4().hex
        sid = str(uuid.uuid4())
        server.log.append({
            "ts": "2026-11-18T10:00:00.000Z",
            "type": "session_new",
            "id": bid,
            "name": "a1",
            "agent": "antigravity",
            "screen": "flotilla_a1",
            "dir": str(base),
            "session_id": sid,
            "role": "worker",
        })
        server.log.append({
            "ts": "2026-11-18T10:00:01.000Z",
            "type": "session_state",
            "name": "a1",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": sid,
            "cwd": str(base),
        })

        sock_path = run_dir / f"{sid}.sock"
        stop_ev = threading.Event()
        phase = {"busy": False, "send_blank": True}

        def handle_conn(conn: socket.socket):
            with conn, suppress(BrokenPipeError, ConnectionResetError, OSError):
                buf = b""
                while not stop_ev.is_set():
                    conn.settimeout(0.1)
                    try:
                        chunk = conn.recv(4096)
                    except TimeoutError:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        if stop_ev.is_set():
                            return
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line)
                        if req.get("op") == "subscribe":
                            reply = {
                                "type": "reply",
                                "op": "subscribe",
                                "ok": True,
                                "busy": phase["busy"],
                                "phase": "model" if phase["busy"] else "idle",
                                "questions": [],
                                "rate_limits": [],
                                "background_tasks": [],
                                "last_error": None,
                            }
                            conn.sendall((json.dumps(reply) + "\n").encode())
                            if phase["send_blank"]:
                                blank_err = {
                                    "type": "error",
                                    "text": "   \n ",
                                    "ended": False,
                                    "id": "e_blank",
                                    "ts": "2026-11-18T10:00:02.000Z",
                                }
                                conn.sendall((json.dumps(blank_err) + "\n").encode())
                                real_err = {
                                    "type": "error",
                                    "text": "non-blank error",
                                    "ended": False,
                                    "id": "e_real",
                                    "ts": "2026-11-18T10:00:03.000Z",
                                }
                                conn.sendall((json.dumps(real_err) + "\n").encode())
                                phase["send_blank"] = False
                        else:
                            reply = {
                                "type": "reply",
                                "op": req.get("op"),
                                "ok": True,
                                "context": None,
                            }
                            conn.sendall((json.dumps(reply) + "\n").encode())
                            return

        def fake_runner_sock():
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(16)
            srv.settimeout(0.1)
            workers: list[threading.Thread] = []
            try:
                while not stop_ev.is_set():
                    try:
                        conn, _ = srv.accept()
                    except TimeoutError:
                        continue
                    wt = threading.Thread(target=handle_conn, args=(conn,), daemon=True)
                    workers.append(wt)
                    wt.start()
            finally:
                with suppress(OSError):
                    srv.close()
                for wt in workers:
                    wt.join(timeout=1)

        t = threading.Thread(target=fake_runner_sock, daemon=True)
        t.start()

        async def run_links():
            link1 = RunnerLink(server, sid)
            try:
                await _await(
                    lambda: any(e["type"] == "session_error" and e.get("error_id") == "e_real" for e in server.log.events),
                    timeout=3.0,
                    msg=lambda: server.log.events,
                )
                se = [e for e in server.log.events if e["type"] == "session_error"]
                assert [(e["text"], e.get("error_id")) for e in se] == [("non-blank error", "e_real")], se
                assert "e_blank" not in server.log.error_ids
                assert "e_real" in server.log.error_ids
            finally:
                link1.stop()
                await asyncio.gather(link1.task, return_exceptions=True)

            phase["busy"] = True
            link2 = RunnerLink(server, sid)
            try:
                await _await(
                    lambda: server.log.board["sessions"]["a1"]["error"] is None,
                    timeout=3.0,
                    msg=lambda: server.log.events,
                )
                assert [e.get("text") for e in server.log.events if e["type"] == "session_error"] == ["non-blank error", None]
            finally:
                link2.stop()
                await asyncio.gather(link2.task, return_exceptions=True)

        try:
            asyncio.run(run_links())
        finally:
            stop_ev.set()
            t.join(timeout=2)


@needs_screen
def test_d2_antigravity_error_end_to_end_board_alerts_clear_replay_and_no_auto_continue(ctl):
    """D2: Antigravity error logs session_error + user_alert, sets board error + attention, never auto-continues, clears on busy, replays via ?at=."""
    install_acp_fake(ctl)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)

    name, sid = sdk_new(ctl, "--driver", "antigravity")
    ctl.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=15)
    board_id = _stable_id(ctl, name)

    t_before = events_of(ctl, "session_new")[-1]["ts"]
    assert post(ctl, f"/api/sessions/{name}/send", {"text": "run [warn_error]"})[0] == 200

    assert wait_for(lambda: _session_errors(ctl, name), 10.0, 0.1)
    [se] = _session_errors(ctl, name)
    want_text = "agent executor error: CORTEX_STEP_STATUS_CANCELED"
    assert (se["name"], se["text"], se["ended"]) == (name, want_text, False), se
    err_id = se["error_id"]
    assert isinstance(err_id, str) and err_id

    assert wait_for(lambda: _user_error_alerts(ctl, board_id), 10.0, 0.1)
    [ua] = _user_error_alerts(ctl, board_id)
    assert ua["text"] == want_text and ua["data"] == {"ended": False, "error_id": err_id}, ua

    bd = ctl.wait_board(lambda b: b["sessions"].get(name, {}).get("error") is not None, timeout=10.0)
    assert bd["sessions"][name]["error"] == {"text": want_text, "ts": se["ts"]}
    assert "error" in bd["sessions"][name]["attention"], bd["sessions"][name]

    open_alerts = [a for a in ctl.get_json("/api/user-alerts") if a["id"] == ua["id"]]
    assert len(open_alerts) == 1 and open_alerts[0]["resolved_ts"] is None, open_alerts

    # Never auto-continues: no extra user_send, no pending queued items, and ACP inbox has only our prompt
    quiet(polls=6)
    assert [e["text"] for e in events_of(ctl, "user_send")] == ["run [warn_error]"]
    queue = ctl.get_json(f"/api/sessions/{name}/queue")
    assert [q for q in queue if q["state"] == "queued"] == [], queue
    assert [q["text"] for q in queue] == ["run [warn_error]"]
    assert acp_inbox(ctl, sid) == ["run [warn_error]"]

    # Next busy turn clears error and resolves user_alert
    assert post(ctl, f"/api/sessions/{name}/send", {"text": "next [hold]"})[0] == 200
    assert wait_for(lambda: len(_session_errors(ctl, name)) == 2, 10.0, 0.1)
    clear_ev = _session_errors(ctl, name)[1]
    assert clear_ev["text"] is None, clear_ev

    bd_after = ctl.wait_board(lambda b: b["sessions"].get(name, {}).get("error") is None, timeout=10.0)
    assert "error" not in bd_after["sessions"][name]["attention"], bd_after["sessions"][name]
    assert wait_for(
        lambda: any(e.get("id") == ua["id"] for e in events_of(ctl, "user_alert_resolved")),
        10.0,
        0.1,
    )
    resolved_alerts = [a for a in ctl.get_json("/api/user-alerts") if a["id"] == ua["id"]]
    assert len(resolved_alerts) == 1 and resolved_alerts[0]["resolved_ts"] is not None, resolved_alerts

    acp_op(ctl, acp_sid_of(ctl, sid), {"op": "release"})


@needs_screen
def test_d2_serve_restart_dedups_error_id_and_recovers_unseen_last_error(ctl):
    """D2: serve restart does not duplicate already-logged error_id (EventLog.error_ids), but logs unseen last_error on subscribe."""
    install_acp_fake(ctl)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)

    name, sid = sdk_new(ctl, "--driver", "antigravity")
    ctl.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=15)
    board_id = _stable_id(ctl, name)

    assert post(ctl, f"/api/sessions/{name}/send", {"text": "err1 [warn_error]"})[0] == 200
    assert wait_for(lambda: _session_errors(ctl, name), 10.0, 0.1)
    assert wait_for(lambda: _user_error_alerts(ctl, board_id), 10.0, 0.1)
    err_id_1 = _session_errors(ctl, name)[0]["error_id"]

    # Restart serve while runner holds last_error == err_id_1 -> must NOT duplicate
    ctl.stop_server()
    ctl.start_server()
    ctl.wait_session(name, {"driver": "antigravity", "running": True}, timeout=15)
    quiet(polls=5)
    assert [e.get("error_id") for e in _session_errors(ctl, name)] == [err_id_1]
    assert len(_user_error_alerts(ctl, board_id)) == 1

    # Stop serve, trigger a NEW error directly on runner while serve is down, then restart serve -> MUST log it
    ctl.stop_server()
    acp_config(ctl, warn_error_text="⚠ missed while serve down")
    assert runner_request(ctl, sid, {"op": "send", "id": "u_down", "text": "err2 [warn_error]"})["ok"] is True

    def runner_has_new_err():
        c = RunnerConn(runner_sock(ctl, sid))
        try:
            rep = c.request({"op": "subscribe"})
            le = rep.get("last_error")
            return bool(le and le.get("id") != err_id_1)
        finally:
            c.close()

    assert wait_for(runner_has_new_err, 10.0, 0.1)
    ctl.start_server()
    ctl.wait_session(name, {"driver": "antigravity", "running": True}, timeout=15)
    assert wait_for(lambda: len(_session_errors(ctl, name)) == 2, 10.0, 0.1)
    se2 = _session_errors(ctl, name)[1]
    assert se2["text"] == "missed while serve down" and se2["error_id"] != err_id_1
    assert wait_for(lambda: len(_user_error_alerts(ctl, board_id)) == 2, 10.0, 0.1)


@needs_screen
def test_d2_unexpected_exit_and_claude_error_vs_interrupt_end_to_end(ctl, monkeypatch):
    """D2: Antigravity eof and Claude ResultMessage(is_error=True) trigger session_error/alert/attention; interrupt() does not."""
    install_sdk_fake(ctl)
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)

    # 1. Antigravity interrupt -> no error; Antigravity [eof] -> error(ended=True)
    agy_name, agy_sid = sdk_new(ctl, "--driver", "antigravity")
    ctl.wait_session(agy_name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=15)
    agy_bid = _stable_id(ctl, agy_name)

    assert post(ctl, f"/api/sessions/{agy_name}/send", {"text": "work [hold_bare]"})[0] == 200
    ctl.wait_session(agy_name, {"status": "busy"}, timeout=10)
    assert post(ctl, f"/api/sessions/{agy_name}/interrupt")[0] == 200
    ctl.wait_session(agy_name, {"status": "idle"}, timeout=10)
    quiet(polls=4)
    assert _session_errors(ctl, agy_name) == []
    assert _user_error_alerts(ctl, agy_bid) == []
    assert ctl.board()["sessions"][agy_name]["error"] is None
    assert "error" not in ctl.board()["sessions"][agy_name]["attention"]

    assert post(ctl, f"/api/sessions/{agy_name}/send", {"text": "crash [eof]"})[0] == 200
    assert wait_for(lambda: _session_errors(ctl, agy_name), 10.0, 0.1)
    [agy_se] = _session_errors(ctl, agy_name)
    assert agy_se["ended"] is True and agy_se["text"]
    assert wait_for(lambda: _user_error_alerts(ctl, agy_bid), 10.0, 0.1)
    assert ctl.board()["sessions"][agy_name]["error"] is not None
    assert "error" in ctl.board()["sessions"][agy_name]["attention"]
    quiet(polls=4)
    assert acp_inbox(ctl, agy_sid) == ["work [hold_bare]", "crash [eof]"]

    # 2. Claude interrupt -> no error; Claude ResultMessage(is_error=True) -> error, cleared by next turn
    cl_name, cl_sid = sdk_new(ctl)
    ctl.wait_session(cl_name, {"driver": "claude", "running": True, "status": "idle"}, timeout=15)
    cl_bid = _stable_id(ctl, cl_name)

    assert post(ctl, f"/api/sessions/{cl_name}/send", {"text": "work [hold]"})[0] == 200
    ctl.wait_session(cl_name, {"status": "busy"}, timeout=10)
    assert post(ctl, f"/api/sessions/{cl_name}/interrupt")[0] == 200
    ctl.wait_session(cl_name, {"status": "idle"}, timeout=10)
    quiet(polls=4)
    assert _session_errors(ctl, cl_name) == []
    assert _user_error_alerts(ctl, cl_bid) == []
    assert ctl.board()["sessions"][cl_name]["error"] is None
    assert "error" not in ctl.board()["sessions"][cl_name]["attention"]

    assert post(ctl, f"/api/sessions/{cl_name}/send", {"text": "fail [hold]"})[0] == 200
    ctl.wait_session(cl_name, {"status": "busy"}, timeout=10)
    fake_op(
        ctl,
        cl_sid,
        {
            "op": "emit",
            "lines": [
                {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "duration_ms": 5,
                    "duration_api_ms": 4,
                    "is_error": True,
                    "num_turns": 1,
                    "session_id": cl_sid,
                    "result": "claude runtime error",
                    "usage": {
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                    "total_cost_usd": 0.0,
                    "uuid": str(uuid.uuid4()),
                }
            ],
        },
    )
    assert wait_for(lambda: _session_errors(ctl, cl_name), 10.0, 0.1)
    [cl_se] = _session_errors(ctl, cl_name)
    assert cl_se["text"] == "claude runtime error" and cl_se["ended"] is False
    assert wait_for(lambda: _user_error_alerts(ctl, cl_bid), 10.0, 0.1)
    bd = ctl.wait_board(lambda b: b["sessions"][cl_name].get("error") is not None, timeout=10.0)
    assert bd["sessions"][cl_name]["error"]["text"] == "claude runtime error"
    assert "error" in bd["sessions"][cl_name]["attention"]
    quiet(polls=4)
    assert inbox(ctl, cl_sid) == ["work [hold]", "fail [hold]"]

    assert post(ctl, f"/api/sessions/{cl_name}/send", {"text": "recover"})[0] == 200
    ctl.wait_board(lambda b: b["sessions"][cl_name].get("error") is None, timeout=10.0)
    assert wait_for(
        lambda: any(e.get("id") == _user_error_alerts(ctl, cl_bid)[0]["id"] for e in events_of(ctl, "user_alert_resolved")),
        10.0,
        0.1,
    )


# ---- D3: Telegram kinds and delivery


def test_d3_telegram_kinds_include_session_error_and_api_accepts_toggle(tg):
    """D3: KINDS and Kind include 'session_error' (default True); /api/telegram exposes and toggles it."""
    assert KINDS.get("session_error") is True
    assert "session_error" in get_args(Kind)

    start_tg(tg)
    got = tg.get_json("/api/telegram")
    kinds = find_kinds(got)
    assert kinds is not None and kinds.get("session_error") is True, got

    status, _, body = tg.post_json("/api/telegram", {"kinds": {"session_error": False}})
    assert status == 200, body[:300]
    assert find_kinds(tg.get_json("/api/telegram")).get("session_error") is False


def test_d3_telegram_sends_session_error_alert_and_respects_disabled_kind(tg):
    """Supergroup D11. D3: enabled session_error alert sends '[session_error] <name>\\n<text>\\n<board_link>'; disabled sends nothing."""
    install_acp_fake(tg)
    start_tg(tg)
    link(tg)

    name, sid = sdk_new(tg, "--driver", "antigravity")
    tg.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=15)

    assert post(tg, f"/api/sessions/{name}/send", {"text": "boom [warn_error]"})[0] == 200
    [msg] = wait_sent(tg.telegram, lambda t: "[session_error]" in t, timeout=15.0)
    assert msg["params"]["message_thread_id"] == 303
    assert msg["params"]["text"] == (
        f"[session_error] {name}\n"
        f"agent executor error: CORTEX_STEP_STATUS_CANCELED\n"
        f"{board_link(tg, name)}"
    )
    assert "reply_markup" not in msg["params"]

    # Clear error on next turn, disable session_error in Telegram settings, trigger another error
    assert post(tg, f"/api/sessions/{name}/send", {"text": "clear [hold]"})[0] == 200
    tg.wait_board(lambda b: b["sessions"][name].get("error") is None, timeout=10.0)
    acp_op(tg, acp_sid_of(tg, sid), {"op": "release"})
    tg.wait_session(name, {"status": "idle"}, timeout=10.0)

    set_kind(tg, "session_error", False)
    acp_config(tg, warn_error_text="⚠ silenced tg error")
    assert post(tg, f"/api/sessions/{name}/send", {"text": "boom2 [warn_error]"})[0] == 200
    assert wait_for(lambda: len(_session_errors(tg, name)) >= 3, 10.0, 0.1)
    tg_quiet()
    sent_errors = [c for c in tg.telegram.sent() if "[session_error]" in c["params"].get("text", "")]
    assert len(sent_errors) == 1, sent_errors


# ---- D4: Property tests (hypothesis)


_NORMAL_LINE = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 .,:-_/", min_size=1, max_size=24).filter(
    lambda s: bool(s.strip()) and not s.lstrip().startswith("⚠")
)
_WARN_MSG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 .:-_/", min_size=1, max_size=24).map(
    lambda s: s.strip()
).filter(lambda s: bool(s) and not s.startswith("⚠"))
_WS = st.sampled_from(["", " ", "  ", "\t"])
_BLANK_LINES = st.lists(st.sampled_from(["", " ", "   \t "]), min_size=0, max_size=2)


@given(
    prefix=st.lists(_NORMAL_LINE, min_size=0, max_size=3),
    blanks_mid=_BLANK_LINES,
    blanks_end=_BLANK_LINES,
    lead_ws=_WS,
    mid_ws=_WS,
    trail_ws=_WS,
    warn_msg=_WARN_MSG,
    trailing_normal=st.one_of(st.none(), _NORMAL_LINE),
)
def test_d4_property_extract_warning_error(
    prefix, blanks_mid, blanks_end, lead_ws, mid_ws, trail_ws, warn_msg, trailing_normal
):
    """D4: extract_warning_error extracts trimmed message iff last non-empty line starts with ⚠ and has text after it."""
    warn_line = f"{lead_ws}⚠{mid_ws}{warn_msg}{trail_ws}"
    lines = [*prefix, *blanks_mid, warn_line, *blanks_end]
    if trailing_normal is not None:
        lines.extend([trailing_normal, *blanks_end])
        assert extract_warning_error("\n".join(lines)) is None
    else:
        assert extract_warning_error("\n".join(lines)) == warn_msg

    bare = "\n".join([*prefix, *blanks_mid, f"{lead_ws}⚠{trail_ws}", *blanks_end])
    assert extract_warning_error(bare) is None


@given(
    normal_lines=st.lists(_NORMAL_LINE, min_size=0, max_size=2),
    warn_msg=_WARN_MSG,
    lead_ws=_WS,
    trail_ws=_WS,
    blanks=_BLANK_LINES,
    case=st.sampled_from([
        "warn_end",
        "recover_text",
        "recover_tool",
        "interrupted_cancel",
        "abnormal_stop_plain",
        "abnormal_stop_warn",
    ]),
    stop_reason=st.sampled_from(["refusal", "max_tokens", "max_turn_requests", "error", "cancelled"]),
)
def test_d4_property_antigravity_turn_error_classification(
    normal_lines, warn_msg, lead_ws, trail_ws, blanks, case, stop_reason
):
    """D4: generated turn sequences classify terminal ⚠, mid-turn text/tool recovery, interrupt(), and abnormal stopReason."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        env = DriverEnv(root, monkeypatch=None)
        old_path = os.environ.get("PATH", "")
        old_home = os.environ.get("HOME")
        os.environ["PATH"] = f"{env.bin}:{old_path}"
        os.environ["HOME"] = str(env.home)
        try:
            cfg = env.config()
            events: list[dict] = []

            async def run():
                drv = AntigravityDriver(events.append)
                await drv.start(cfg)
                try:
                    acp_sid = acp_sid_of(env, cfg.session_id)
                    events.clear()
                    if case in ("abnormal_stop_plain", "abnormal_stop_warn"):
                        acp_config(env, prompt_stop_reason=stop_reason)
                    else:
                        acp_config(env, prompt_stop_reason="end_turn")

                    await drv.send("run [hold_bare]", [])
                    await _await(lambda: len(acp_inbox(env, cfg.session_id)) == 1, timeout=5.0)

                    warn_text = "\n".join([*normal_lines, f"{lead_ws}⚠ {warn_msg}{trail_ws}", *blanks])
                    notifs: list[dict] = []
                    if case == "warn_end":
                        notifs.append(_chunk(warn_text))
                    elif case == "recover_text":
                        notifs.append(_chunk(warn_text + "\nrecovered cleanly"))
                    elif case == "recover_tool":
                        notifs.append(_chunk(warn_text))
                        notifs.append(_tool_start("tc-prop", "Bash", {"command": "echo ok"}))
                        notifs.append(_tool_end("tc-prop", "completed", "ok\n"))
                    elif case == "interrupted_cancel":
                        notifs.append(_chunk(warn_text))
                    elif case == "abnormal_stop_plain":
                        notifs.append(_chunk("\n".join(normal_lines) if normal_lines else "partial output"))
                    elif case == "abnormal_stop_warn":
                        notifs.append(_chunk(warn_text))

                    if notifs:
                        acp_op(env, acp_sid, {"op": "emit", "notifications": notifs})

                    if case == "interrupted_cancel":
                        await drv.interrupt()
                    else:
                        acp_op(env, acp_sid, {"op": "release"})

                    await _await(
                        lambda: {"type": "status", "busy": False, "phase": "idle"} in events,
                        timeout=5.0,
                        msg=lambda: events,
                    )
                finally:
                    await drv.stop()

            asyncio.run(run())

            errs = _error_events(events)
            idle_i = _idle_idx(events)
            if case == "warn_end":
                assert errs == [{"type": "error", "text": warn_msg}], events
                assert events.index(errs[0]) < idle_i
            elif case in ("recover_text", "recover_tool", "interrupted_cancel"):
                assert errs == [], (case, events)
            elif case == "abnormal_stop_plain":
                assert errs == [{"type": "error", "text": f"turn stopped: {stop_reason}"}], events
                assert events.index(errs[0]) < idle_i
            elif case == "abnormal_stop_warn":
                assert errs == [{"type": "error", "text": warn_msg}], events
                assert events.index(errs[0]) < idle_i
        finally:
            os.environ["PATH"] = old_path
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home


# ---- Interrupt error guard (specs/interrupt-error-guard.md D1-D3)


class _OldStyleRunnerSocket:
    """Mock pre-e8683ac runner socket: omits last_error in subscribe and emits bare error events."""

    def __init__(
        self,
        path: Path,
        sid: str,
        cwd: str,
        *,
        busy: bool = True,
        model: str = "opus",
        effort: str = "high",
        on_op=None,
    ):
        self.path = path
        self.sid = sid
        self.cwd = cwd
        self.busy = busy
        self.phase = "model" if busy else "idle"
        self.model = model
        self.effort = effort
        self.on_op = on_op
        self.include_last_error = False
        self.last_error: dict | None = None
        self.ops: list[dict] = []
        self.subscribes = 0
        self._lock = threading.Lock()
        self._subs: list[socket.socket] = []
        self._conns: list[socket.socket] = []
        self._stop = threading.Event()
        if path.exists():
            path.unlink()
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(path))
        os.chmod(path, 0o600)
        self.srv.listen(16)
        self.srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def emit(self, event: dict):
        if event.get("type") == "status":
            self.busy = bool(event.get("busy"))
            self.phase = event.get("phase", "model" if self.busy else "idle")
        payload = (json.dumps(event) + "\n").encode()
        with self._lock:
            subs = list(self._subs)
        dead: list[socket.socket] = []
        for sub in subs:
            try:
                sub.sendall(payload)
            except OSError:
                dead.append(sub)
        if dead:
            with self._lock:
                for sub in dead:
                    if sub in self._subs:
                        self._subs.remove(sub)

    def drop_subscribers(self):
        with self._lock:
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            with suppress(OSError):
                sub.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sub.close()

    def _handle_conn(self, conn: socket.socket):
        buf = b""
        try:
            while not self._stop.is_set():
                conn.settimeout(0.1)
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    if not raw.strip():
                        continue
                    req = json.loads(raw)
                    op = req.get("op")
                    if op == "subscribe":
                        with self._lock:
                            self.subscribes += 1
                            reply = {
                                "type": "reply",
                                "op": "subscribe",
                                "ok": True,
                                "busy": self.busy,
                                "phase": self.phase,
                                "questions": [],
                                "rate_limits": [],
                                "background_tasks": [],
                                "model": self.model,
                                "effort": self.effort,
                            }
                            if self.include_last_error:
                                reply["last_error"] = self.last_error
                            conn.sendall((json.dumps(reply) + "\n").encode())
                            self._subs.append(conn)
                        continue
                    with self._lock:
                        self.ops.append(req)
                    reply = self.on_op(self, op, req) if self.on_op else None
                    if reply is None:
                        if op == "status":
                            reply = {
                                "type": "reply",
                                "op": "status",
                                "ok": True,
                                "busy": self.busy,
                                "phase": self.phase,
                                "session_id": self.sid,
                                "cwd": self.cwd,
                                "model": self.model,
                                "effort": self.effort,
                                "context": None,
                            }
                        elif op in ("interrupt", "restart", "set_effort"):
                            if op == "set_effort":
                                self.effort = req.get("effort", self.effort)
                            self.emit({"type": "error", "text": "error_during_execution"})
                            self.emit({"type": "status", "busy": False, "phase": "idle"})
                            reply = {"type": "reply", "op": op, "ok": True}
                            if op == "set_effort":
                                reply["effort"] = self.effort
                        else:
                            reply = {"type": "reply", "op": op, "ok": True}
                    conn.sendall((json.dumps(reply) + "\n").encode())
                    return
        except OSError:
            pass
        finally:
            with self._lock:
                if conn in self._subs:
                    self._subs.remove(conn)
                if conn in self._conns:
                    self._conns.remove(conn)
            with suppress(OSError):
                conn.close()

    def close(self):
        self._stop.set()
        self.drop_subscribers()
        with self._lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                conn.close()
        with suppress(OSError):
            self.srv.close()
        self._thread.join(timeout=2)


def _mount_old_runner(sdk, *, busy: bool = True, on_op=None, **serve_env):
    start(sdk)
    name, sid = sdk_new(sdk, "--model", "opus", "--effort", "high")
    board_id = _stable_id(sdk, name)
    cwd = sdk.board()["sessions"][name]["dir"]
    assert sdk.stop_server() == 0
    sock_path = runner_sock(sdk, sid)
    real_path = sock_path.with_name(f"{sid}-real.sock")
    if sock_path.exists():
        os.rename(sock_path, real_path)
    mock = _OldStyleRunnerSocket(sock_path, sid, cwd, busy=busy, on_op=on_op)
    start(sdk, **serve_env)
    assert wait_for(lambda: mock.subscribes >= 1, 15.0, 0.1), "serve did not subscribe to old runner"
    want_status = "busy" if busy else "idle"
    s = sdk.wait_session(name, {"running": True, "status": want_status}, timeout=15)
    assert s and s.get("status") == want_status, s
    return name, sid, board_id, mock


@needs_screen
@pytest.mark.parametrize("action", ["interrupt", "reload", "effort"])
def test_interrupt_guard_suppresses_old_runner_errors_on_interrupt_reload_and_effort(sdk, action):
    """D1, D2, D3: old-style runner bare errors after interrupt, reload(interrupt=True), or effort(interrupt=True) are suppressed."""
    def old_lifecycle(mock, op, request):
        """Relay the legacy stop to the old process while keeping its simulated event stream."""
        if op.startswith("stop_for_"):
            return {"type": "reply", "op": op, "ok": False, "error": f"unknown op {op}"}
        if op == "stop":
            real = mock.path.with_name(f"{mock.sid}-real.sock")
            connection = RunnerConn(real)
            try:
                response = connection.request(request)
            finally:
                connection.close()
            mock.path.unlink(missing_ok=True)
            return response
        return None

    name, _sid, board_id, mock = _mount_old_runner(sdk, busy=True, on_op=old_lifecycle)
    try:
        if action == "interrupt":
            status, body = post(sdk, f"/api/sessions/{name}/interrupt")
            assert status == 200, body
            want_op = "interrupt"
        elif action == "reload":
            status, body = post(sdk, f"/api/sessions/{name}/reload", {"interrupt": True}, timeout=30)
            assert status == 200, body
            want_op = "stop"
            assert any(op.get("op") == "interrupt" for op in mock.ops), mock.ops
        else:
            status, body = post(sdk, f"/api/sessions/{name}/effort", {"effort": "low", "interrupt": True}, timeout=30)
            assert (status, body) == (200, {"effort": "low"})
            want_op = "set_effort"

        assert any(op.get("op") == want_op for op in mock.ops), mock.ops
        s = sdk.wait_session(name, {"status": "idle"}, timeout=10)
        assert s and s.get("status") == "idle", s
        quiet(polls=5)
        assert _session_errors(sdk, name) == []
        assert _user_error_alerts(sdk, board_id) == []
        sess = sdk.board()["sessions"][name]
        assert sess["error"] is None
        assert "error" not in sess["attention"]
    finally:
        mock.close()


@needs_screen
def test_interrupt_guard_does_not_suppress_ended_error_after_interrupt(sdk):
    """D2, D3: an error with ended=True right after interrupt still logs session_error and raises user_alert."""

    def on_op(mock, op, _req):
        if op == "interrupt":
            mock.emit({"type": "error", "text": "unexpected subprocess crash", "ended": True})
            mock.emit({"type": "status", "busy": False, "phase": "idle"})
            return {"type": "reply", "op": "interrupt", "ok": True}
        return None

    name, _sid, board_id, mock = _mount_old_runner(sdk, busy=True, on_op=on_op)
    try:
        status, body = post(sdk, f"/api/sessions/{name}/interrupt")
        assert status == 200, body

        assert wait_for(lambda: _session_errors(sdk, name), 10.0, 0.1)
        [se] = _session_errors(sdk, name)
        assert (se["text"], se["ended"]) == ("unexpected subprocess crash", True), se

        assert wait_for(lambda: _user_error_alerts(sdk, board_id), 10.0, 0.1)
        [ua] = _user_error_alerts(sdk, board_id)
        assert ua["text"] == "unexpected subprocess crash" and ua["data"].get("ended") is True, ua

        bd = sdk.wait_board(lambda b: b["sessions"][name].get("error") is not None, timeout=10.0)
        assert bd["sessions"][name]["error"]["text"] == "unexpected subprocess crash"
        assert "error" in bd["sessions"][name]["attention"]
    finally:
        mock.close()


@needs_screen
def test_interrupt_guard_expires_after_window(sdk):
    """D1, D2, D3: an error arriving after FLOTILLA_INTERRUPT_ERROR_SECONDS still logs session_error and raises user_alert."""

    def on_op(mock, op, _req):
        if op == "interrupt":
            mock.emit({"type": "status", "busy": False, "phase": "idle"})
            return {"type": "reply", "op": "interrupt", "ok": True}
        return None

    name, _sid, board_id, mock = _mount_old_runner(
        sdk, busy=True, on_op=on_op, FLOTILLA_INTERRUPT_ERROR_SECONDS="0.2"
    )
    try:
        status, body = post(sdk, f"/api/sessions/{name}/interrupt")
        assert status == 200, body
        s = sdk.wait_session(name, {"status": "idle"}, timeout=10)
        assert s and s.get("status") == "idle", s

        time.sleep(0.35)
        mock.emit({"type": "error", "text": "late error after window"})

        assert wait_for(lambda: _session_errors(sdk, name), 10.0, 0.1)
        [se] = _session_errors(sdk, name)
        assert (se["text"], se["ended"]) == ("late error after window", False), se

        assert wait_for(lambda: _user_error_alerts(sdk, board_id), 10.0, 0.1)
        [ua] = _user_error_alerts(sdk, board_id)
        assert ua["text"] == "late error after window"

        bd = sdk.wait_board(lambda b: b["sessions"][name].get("error") is not None, timeout=10.0)
        assert bd["sessions"][name]["error"]["text"] == "late error after window"
    finally:
        mock.close()


@needs_screen
def test_interrupt_guard_clears_on_next_busy_turn_within_window(sdk):
    """D2, D3: a new busy=True turn after busy=False within 30 s clears the guard so its error raises session_error and user_alert."""
    name, _sid, board_id, mock = _mount_old_runner(sdk, busy=True)
    try:
        status, body = post(sdk, f"/api/sessions/{name}/interrupt")
        assert status == 200, body
        assert sdk.wait_session(name, {"status": "idle"}, timeout=10).get("status") == "idle"
        quiet(polls=3)
        assert _session_errors(sdk, name) == []
        assert _user_error_alerts(sdk, board_id) == []

        mock.emit({"type": "status", "busy": True, "phase": "model"})
        assert sdk.wait_session(name, {"status": "busy"}, timeout=10).get("status") == "busy"

        mock.emit({"type": "error", "text": "error in new turn"})
        mock.emit({"type": "status", "busy": False, "phase": "idle"})

        assert wait_for(lambda: _session_errors(sdk, name), 10.0, 0.1)
        [se] = _session_errors(sdk, name)
        assert (se["text"], se["ended"]) == ("error in new turn", False), se

        assert wait_for(lambda: _user_error_alerts(sdk, board_id), 10.0, 0.1)
        [ua] = _user_error_alerts(sdk, board_id)
        assert ua["text"] == "error in new turn"

        bd = sdk.wait_board(lambda b: b["sessions"][name].get("error") is not None, timeout=10.0)
        assert bd["sessions"][name]["error"]["text"] == "error in new turn"
    finally:
        mock.close()


@needs_screen
def test_uninterrupted_old_runner_error_still_raises_session_error_and_alert(sdk):
    """D2, D3: an un-interrupted old-style error still logs session_error, raises user_alert, and sets session['error']."""
    name, _sid, board_id, mock = _mount_old_runner(sdk, busy=True)
    try:
        mock.emit({"type": "error", "text": "error_during_execution"})
        mock.emit({"type": "status", "busy": False, "phase": "idle"})

        assert wait_for(lambda: _session_errors(sdk, name), 10.0, 0.1)
        [se] = _session_errors(sdk, name)
        assert (se["text"], se["ended"]) == ("error_during_execution", False), se

        assert wait_for(lambda: _user_error_alerts(sdk, board_id), 10.0, 0.1)
        [ua] = _user_error_alerts(sdk, board_id)
        assert ua["text"] == "error_during_execution"

        bd = sdk.wait_board(lambda b: b["sessions"][name].get("error") is not None, timeout=10.0)
        assert bd["sessions"][name]["error"]["text"] == "error_during_execution"
    finally:
        mock.close()


@needs_screen
def test_interrupt_guard_resubscribe_after_expiry_dedups_suppressed_error_id(sdk):
    """D2, D3: re-subscribing after a suppressed error with id does not raise session_error even after the guard expires."""
    err_event = {
        "type": "error",
        "text": "interrupted",
        "ended": False,
        "id": "suppressed-err-1",
        "ts": "2026-11-18T12:00:00.000Z",
    }

    def on_op(mock, op, _req):
        if op == "interrupt":
            mock.last_error = err_event
            mock.emit(err_event)
            mock.emit({"type": "status", "busy": False, "phase": "idle"})
            return {"type": "reply", "op": "interrupt", "ok": True}
        return None

    name, _sid, board_id, mock = _mount_old_runner(
        sdk, busy=True, on_op=on_op, FLOTILLA_INTERRUPT_ERROR_SECONDS="0.2"
    )
    mock.include_last_error = True
    try:
        status, body = post(sdk, f"/api/sessions/{name}/interrupt")
        assert status == 200, body
        assert sdk.wait_session(name, {"status": "idle"}, timeout=10).get("status") == "idle"
        time.sleep(0.35)
        assert _session_errors(sdk, name) == []
        assert _user_error_alerts(sdk, board_id) == []

        subs_before = mock.subscribes
        mock.drop_subscribers()
        assert wait_for(lambda: mock.subscribes > subs_before, 10.0, 0.1), "RunnerLink did not re-subscribe"
        quiet(polls=5)

        assert _session_errors(sdk, name) == []
        assert _user_error_alerts(sdk, board_id) == []
        assert sdk.board()["sessions"][name]["error"] is None
    finally:
        mock.close()


def test_d1_oob_transcript_warning_emits_error_before_idle(agy_env, monkeypatch):
    """D24: an unstreamed transcript line ending in a ⚠ text raises one error when read by a poll; a ⚠ text followed in
    the same read by a call raises none; the error comes before the idle status."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            t = fx.transcript(agy_home, acp_sid)
            events.clear()
            fx.add(t, fx.text(1, "⚠ early"), fx.calls(2, [("run_command", {"CommandLine": "ls"})]))
            await asyncio.sleep(0.5)
            assert _error_events(events) == [], events
            events.clear()
            fx.add(t, fx.result(3, "ok"), fx.user(4, "retry"), fx.text(5, "⚠ synced executor crash"))
            await _await(lambda: bool(_error_events(events)) and not drv.busy, timeout=3.0, msg=lambda: events)
            assert _error_events(events) == [{"type": "error", "text": "synced executor crash"}], events
            if {"type": "status", "busy": False, "phase": "idle"} in events:
                assert events.index(_error_events(events)[0]) < _idle_idx(events), events
        finally:
            await drv.stop()

    asyncio.run(run())
