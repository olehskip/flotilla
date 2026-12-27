"""Tests for specs/failed-write-turn.md D1-D4 adapted for agy-loop-fix-v2: failed writes at turn start, cleanup/idle flush, multiple open tools, ClaudeDriver/Runner, and first stdin write."""

import asyncio
import errno
import os
import time
import uuid
from pathlib import Path

import pytest
from acp_fake import acp_config, acp_inbox, acp_op, acp_sid_of
from agy_transcript_fixtures import add, calls, text, transcript
from claude_agent_sdk import ClaudeSDKError
from codex_fake import install_codex_fake
from sdk_fake import FAKE_SDK
from sdk_fixtures import RunnerConn
from test_agy_out_of_band import _await, _chunk, _tool_start, agy_env  # noqa: F401
from test_agy_wakeup import _brain_dirs, _prompt_requests, _prompt_texts, _write_message
from test_antigravity_driver import agy_jsonl
from test_live_link_connect import make_config, stub_driver, until

from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import DriverError, SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.runner import Runner

IDLE = {"type": "status", "busy": False, "phase": "idle"}
QUOTA_TEXT = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in {}."


def _error_events(events: list[dict]) -> list[dict]:
    """Return all error events in order."""
    return [e for e in events if e.get("type") == "error"]


def _idle_idx(events: list[dict], start_at: int = 0) -> int:
    """Return the index of the first idle status event at or after start_at."""
    return next(i for i in range(start_at, len(events)) if events[i] == IDLE)


def _tool_result_ids(events: list[dict]) -> list[str]:
    """Return tool_result message ids emitted in order."""
    return [
        e["message"]["id"]
        for e in events
        if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "tool_result"
    ]


def _tool_results_by_id(events: list[dict]) -> dict[str, dict]:
    """Return a mapping of tool_result id to message payload."""
    return {
        e["message"]["id"]: e["message"]
        for e in events
        if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "tool_result"
    }


def _tool_use_ids(events: list[dict]) -> set[str]:
    """Return all tool_use message ids emitted so far."""
    return {
        e["message"]["id"]
        for e in events
        if e.get("type") == "message" and (e.get("message") or {}).get("kind") == "tool_use"
    }


class CodexEnv:
    """Minimal isolated environment with fake `codex` on PATH for direct CodexDriver unit tests."""

    def __init__(self, root: Path, monkeypatch):
        """Set up temporary directories and install the fake codex CLI on PATH."""
        self.base = root
        self.bin = root / "bin"
        self.out = root / "out"
        self.state = root / "state"
        self.cwd = root / "cwd"
        self.codex_home = root / "codex_home"
        for d in (self.bin, self.out, self.state, self.cwd, self.codex_home):
            d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("PATH", f"{self.bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("CODEX_HOME", str(self.codex_home))
        install_codex_fake(self)

    def env(self) -> dict[str, str]:
        """Return process environment variables configured for the fake codex CLI."""
        return {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "CODEX_HOME": str(self.codex_home),
        }

    def config(self, session_id: str | None = None) -> SessionConfig:
        """Build a SessionConfig pointing at this isolated CodexEnv."""
        return SessionConfig(
            session_id=session_id or str(uuid.uuid4()),
            cwd=str(self.cwd),
            serve_socket=self.state / "flotilla.sock",
        )


def _install_sdk_bin(root: Path, monkeypatch) -> tuple[Path, Path, Path]:
    """Install fake `claude` CLI on PATH with isolated output, claude_home, and harness."""
    bin_dir = root / "bin"
    out_dir = root / "out"
    claude_home = root / "claude_home"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    (claude_home / "sessions").mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    harness = root / "harness.md"
    harness.write_text("rules\n")

    claude_bin = bin_dir / "claude"
    screen_bin = bin_dir / "claude-screen"
    screen_bin.write_text("#!/bin/sh\nexit 0\n")
    screen_bin.chmod(0o755)
    claude_bin.write_text(
        FAKE_SDK.format(
            python=os.sys.executable,
            out=str(out_dir),
            claude_home=str(claude_home),
            harness=str(harness),
            screen_fake=str(screen_bin),
        )
    )
    claude_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    for k in [k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    return bin_dir, out_dir, claude_home


# ---- D1: AntigravityDriver turn-start JSONL failure ----


def test_d1_agy_turn_start_unwritable_jsonl_recovers_and_keeps_prompt_loop_alive(agy_env):
    """D1: unwritable state/antigravity/<id>.jsonl at _run_turn start resets _in_turn, emits error before idle, and keeps _prompt_loop alive."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            assert jsonl_path.exists()
            jsonl_path.chmod(0o444)
            events.clear()
            await drv.send("first fail", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events

            # Restore permissions and verify _prompt_loop still processes subsequent turns
            jsonl_path.chmod(0o644)
            events.clear()
            await drv.send("second ok", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert _error_events(events) == [], events
            assistants = [
                e["message"]["text"]
                for e in events
                if e.get("type") == "message" and e["message"].get("kind") == "assistant"
            ]
            assert any("ack: second ok" in t for t in assistants), events
            assert "second ok" in acp_inbox(env, cfg.session_id)
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d1_agy_turn_start_oserror_in_jsonl_open_recovers(agy_env, monkeypatch):
    """D1: OSError (ENOSPC) writing JSONL at _run_turn start resets _in_turn, emits error before idle, and allows later turns."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    orig_open = Path.open
    fail_writes = True

    def guarded_open(self: Path, mode="r", *args, **kwargs):
        if fail_writes and self == jsonl_path and any(ch in mode for ch in ("a", "w", "+")):
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_open(self, mode, *args, **kwargs)

    async def run():
        nonlocal fail_writes
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            monkeypatch.setattr(Path, "open", guarded_open)
            events.clear()
            await drv.send("disk full turn", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events

            fail_writes = False
            events.clear()
            await drv.send("recovered turn", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)
            assert _error_events(events) == [], events
            assert "recovered turn" in acp_inbox(env, cfg.session_id)
        finally:
            fail_writes = False
            await drv.stop()

    asyncio.run(run())


def test_d1_agy_runner_turn_start_unwritable_jsonl_stays_alive(agy_env):
    """D1: through a real Runner, unwritable JSONL at turn start emits error + idle without hanging busy or crashing runner."""
    env, _ = agy_env
    runner_cfg = make_config(env.base)
    sid = str(uuid.uuid4())
    session = SessionConfig(
        session_id=sid,
        cwd=str(env.cwd),
        serve_socket=env.state / "flotilla.sock",
        flotilla_id=uuid.uuid4().hex,
    )
    jsonl_path = agy_jsonl(env.state, sid)
    runner = Runner(runner_cfg, AntigravityDriver, session)

    async def scenario():
        task = asyncio.create_task(runner.run())
        conn = None
        try:
            assert await until(runner.ready.is_set, 10.0), "runner never became ready"
            conn = await asyncio.to_thread(RunnerConn, runner.socket)
            sub = await asyncio.to_thread(conn.request, {"op": "subscribe"})
            assert sub.get("ok") is True, sub

            assert jsonl_path.exists()
            jsonl_path.chmod(0o444)

            started = time.time()
            rep1 = await asyncio.to_thread(conn.request, {"op": "send", "id": "u1", "text": "fail turn"})
            assert rep1.get("ok") is True, rep1

            err_line = await asyncio.to_thread(conn.wait_line, lambda l: l.get("type") == "error", 5.0)
            assert err_line is not None and err_line.get("text"), conn.lines
            idle_line = await asyncio.to_thread(conn.wait_line, lambda line: line.get("phase") == "idle", 5.0)
            assert idle_line and started <= idle_line["turn_finished_at"] <= time.time(), conn.lines
            assert idle_line == {**IDLE, "turn_finished_at": idle_line["turn_finished_at"]}
            assert not task.done()

            st = await asyncio.to_thread(conn.request, {"op": "status"})
            assert st.get("ok") is True and st.get("busy") is False, st

            jsonl_path.chmod(0o644)
            started = time.time()
            rep2 = await asyncio.to_thread(conn.request, {"op": "send", "id": "u2", "text": "succeed turn"})
            assert rep2.get("ok") is True, rep2
            msg_line = await asyncio.to_thread(
                conn.wait_line,
                lambda l: l.get("type") == "message"
                and (l.get("message") or {}).get("kind") == "assistant"
                and "ack: succeed turn" in (l.get("message") or {}).get("text", ""),
                5.0,
            )
            assert msg_line is not None, conn.lines
            idle2 = await asyncio.to_thread(conn.wait_line, lambda line: line.get("phase") == "idle", 5.0)
            assert idle2 and started <= idle2["turn_finished_at"] <= time.time(), conn.lines
            assert idle2 == {**IDLE, "turn_finished_at": idle2["turn_finished_at"]}
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            if conn is not None:
                conn.close()
            runner.done.set()
            await asyncio.wait_for(task, 15.0)

    asyncio.run(scenario())


# ---- D2: AntigravityDriver cleanup / idle-flush / unexpected-exit JSONL failure ----


def test_d2_agy_finally_flush_and_close_tools_oserror_keeps_idle_and_error(agy_env):
    """D2: OSError in _flush_text() or _close_open_tools() during _end_turn cleanup does not skip idle, error reporting, _open_calls clearing, or _in_turn reset."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        try:
            # Case A: _flush_text() hits OSError during turn cleanup
            events.clear()
            await drv.send("work [hold]", [])
            await _await(
                lambda: any(e.get("type") == "delta" and "working: work [hold]" in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )
            jsonl_path.chmod(0o444)
            acp_op(env, acp_sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert not drv._text_parts
            assert IDLE in events
            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events

            # Case B: _close_open_tools() hits OSError during turn cleanup on an open tool call
            jsonl_path.chmod(0o644)
            acp_config(env)
            events.clear()
            await drv.send("tool [hold_bare]", [])
            await _await(lambda: len(acp_inbox(env, cfg.session_id)) == 2, timeout=5.0)
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_tool_start("tc-open", "Bash", {"command": "sleep 9"})]})
            await _await(
                lambda: "tc-open" in _tool_use_ids(events),
                timeout=5.0,
                msg=lambda: events,
            )
            jsonl_path.chmod(0o444)
            acp_op(env, acp_sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert drv._open_calls == []
            assert not drv._text_parts
            assert "tc-open" in _tool_result_ids(events), events
            assert _tool_results_by_id(events)["tc-open"]["error"] is True
            assert IDLE in events
            errs_b = _error_events(events)
            assert len(errs_b) >= 1 and errs_b[0].get("text"), events
            assert events.index(errs_b[0]) < _idle_idx(events), events

            # Subsequent turn after restoring permissions still succeeds
            jsonl_path.chmod(0o644)
            events.clear()
            await drv.send("after finally", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)
            assert _error_events(events) == [], events
            assert "after finally" in acp_inbox(env, cfg.session_id)
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d2_agy_finally_cleanup_oserror_after_driver_error_preserves_prior_error(agy_env, monkeypatch):
    """D2: when session/prompt fails with DriverError and _end_turn cleanup hits OSError, prior DriverError is emitted before idle and _worker_task stays alive."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        orig_rpc = drv._rpc

        async def failing_prompt_rpc(method: str, *args, **kwargs):
            res = await orig_rpc(method, *args, **kwargs)
            if method == "session/prompt":
                raise DriverError("upstream rpc failure")
            return res

        try:
            monkeypatch.setattr(drv, "_rpc", failing_prompt_rpc)
            events.clear()
            await drv.send("work [hold]", [])
            await _await(
                lambda: any(e.get("type") == "delta" and "working: work [hold]" in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )
            acp_op(
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        _tool_start("tc-err-finally", "Bash", {"command": "sleep 9"}),
                        _chunk("trailing before rpc fail"),
                    ],
                },
            )
            await _await(
                lambda: "tc-err-finally" in _tool_use_ids(events)
                and any(e.get("type") == "delta" and "trailing before rpc fail" in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )
            assert drv._open_calls

            jsonl_path.chmod(0o444)
            acp_config(env, release_silent=True)
            acp_op(env, acp_sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert drv._open_calls == []
            assert not drv._text_parts
            assert "tc-err-finally" in _tool_result_ids(events), events

            errs = _error_events(events)
            prior_err = next((e for e in errs if "upstream rpc failure" in e.get("text", "")), None)
            assert prior_err is not None, events
            assert events.index(prior_err) < _idle_idx(events), events

            # Driver remains usable for subsequent turns after restoring write access
            monkeypatch.setattr(drv, "_rpc", orig_rpc)
            jsonl_path.chmod(0o644)
            acp_config(env)
            events.clear()
            await drv.send("recovered after rpc+cleanup failure", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)
            assert _error_events(events) == [], events
            assert "recovered after rpc+cleanup failure" in acp_inbox(env, cfg.session_id)

            assert drv._worker_task is not None and not drv._worker_task.done()
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d2_agy_post_rpc_flush_oserror_with_open_tools_clears_state_and_allows_wakeup(agy_env, monkeypatch):
    """D2: post-RPC flush OSError while tools are open still closes _open_calls, clears buffered text, emits error before idle, and does not block subsequent wakeups."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        try:
            events.clear()
            await drv.send("work [hold]", [])
            await _await(
                lambda: any(e.get("type") == "delta" and "working: work [hold]" in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )
            acp_op(
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        _tool_start("tc-flush-open", "Bash", {"command": "sleep 9"}),
                        _chunk("trailing before post-rpc flush"),
                    ],
                },
            )
            await _await(
                lambda: "tc-flush-open" in _tool_use_ids(events)
                and any(
                    e.get("type") == "delta" and "trailing before post-rpc flush" in e.get("text", "")
                    for e in events
                ),
                timeout=5.0,
                msg=lambda: events,
            )
            assert drv._open_calls

            jsonl_path.chmod(0o444)
            acp_op(env, acp_sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert drv._open_calls == []
            assert not drv._text_parts
            assert "tc-flush-open" in _tool_result_ids(events), events
            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events

            # Subsequent out-of-band wakeup must not be blocked by stale _open_calls or buffered text
            jsonl_path.chmod(0o644)
            events.clear()
            msg_dir, undel_dir, _, _ = _brain_dirs(agy_home, acp_sid)
            _write_message(
                msg_dir,
                undel_dir,
                "m-after-flush-err",
                priority="MESSAGE_PRIORITY_HIGH",
                sender=f"{acp_sid}/task-1",
                content="Wake up after failed flush.",
            )
            await _await(
                lambda: len(_prompt_requests(env, acp_sid)) == 2 and IDLE in events,
                timeout=3.0,
                msg=lambda: (_prompt_texts(env, acp_sid), events),
            )
            assert _prompt_texts(env, acp_sid)[-1] == antigravity.OOB_WAKE_PROMPT
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d2_agy_post_rpc_flush_oserror_still_emits_quota_rate_limit_and_error(agy_env):
    """D2: when post-RPC flush fails with OSError on a buffered quota ⚠ warning, the quota error and rejected agy_individual_quota rate_limit event are still emitted before idle."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    quota_warn = QUOTA_TEXT.format("1h47m32s")
    expected_seconds = 1 * 3600 + 47 * 60 + 32

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        try:
            events.clear()
            await drv.send("work [hold]", [])
            await _await(
                lambda: any(e.get("type") == "delta" and "working: work [hold]" in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk(f"\n⚠ {quota_warn}")]})
            await _await(
                lambda: any(e.get("type") == "delta" and quota_warn in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )

            before = time.time()
            jsonl_path.chmod(0o444)
            acp_config(env, release_silent=True)
            acp_op(env, acp_sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)
            after = time.time()

            assert drv.busy is False
            assert drv._in_turn is False
            assert not drv._text_parts

            errs = _error_events(events)
            quota_err = next((e for e in errs if quota_warn in e.get("text", "")), None)
            assert quota_err is not None, events
            assert events.index(quota_err) < _idle_idx(events), events

            rate_limits = [
                e for e in events if e.get("type") == "rate_limit" and e.get("rate_limit_type") == "agy_individual_quota"
            ]
            assert len(rate_limits) == 1, events
            rl = rate_limits[0]
            assert rl["status"] == "rejected" and rl["utilization"] == 1.0, rl
            assert isinstance(rl["resets_at"], int) and not isinstance(rl["resets_at"], bool), rl
            assert before + expected_seconds - 2 <= rl["resets_at"] <= after + expected_seconds + 2, (rl, before, after)

            # Subsequent turn after restoring permissions succeeds
            jsonl_path.chmod(0o644)
            acp_config(env)
            events.clear()
            await drv.send("after quota flush fail", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)
            assert _error_events(events) == [], events
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d2_agy_idle_flush_oserror_still_sets_idle_and_reports_warning(agy_env, monkeypatch):
    """D2: OSError in _flush_text() or _close_open_tools() during _idle_flush_after() still sets status idle and reports warning error."""
    env, _ = agy_env
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.1)
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        try:
            jsonl_path.chmod(0o444)

            # _flush_text() OSError on OOB warning text
            events.clear()
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_chunk("⚠ oob crash")]})
            await _await(lambda: IDLE in events, timeout=3.0, msg=lambda: events)
            assert drv.busy is False
            assert drv._in_turn is False
            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events

            # _close_open_tools() + _flush_text() OSError on OOB tool + text
            events.clear()
            acp_op(
                env,
                acp_sid,
                {"op": "emit", "notifications": [_tool_start("tc-oob", "Bash", {"command": "echo 1"}), _chunk("tail")]},
            )
            await _await(lambda: IDLE in events, timeout=3.0, msg=lambda: events)
            assert drv.busy is False
            assert drv._in_turn is False
            assert drv._open_calls == []
            assert "tc-oob" in _tool_result_ids(events), events
            assert IDLE in events
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d2_agy_unexpected_exit_jsonl_oserror_still_emits_ended_and_idle(agy_env):
    """D2: OSError in _flush_text() or _close_open_tools() during _handle_unexpected_exit() still emits error(ended=True), status idle, closes _open_calls, and resets _in_turn."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        try:
            events.clear()
            await drv.send("work [hold]", [])
            await _await(
                lambda: any(e.get("type") == "delta" and "working: work [hold]" in e.get("text", "") for e in events),
                timeout=5.0,
                msg=lambda: events,
            )
            acp_op(env, acp_sid, {"op": "emit", "notifications": [_tool_start("tc-exit", "Bash", {"command": "sleep 9"})]})
            await _await(
                lambda: "tc-exit" in _tool_use_ids(events),
                timeout=5.0,
                msg=lambda: events,
            )

            jsonl_path.chmod(0o444)
            acp_op(env, acp_sid, {"op": "exit", "code": 1}, wait=False)
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert drv._open_calls == []
            assert "tc-exit" in _tool_result_ids(events), events
            ended_errs = [e for e in events if e.get("type") == "error" and e.get("ended") is True]
            assert len(ended_errs) == 1, events
            assert events.index(ended_errs[0]) < _idle_idx(events), events
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize("path", ["end_turn", "idle_flush", "unexpected_exit"])
def test_d2_agy_multiple_open_tools_write_oserror_emits_tool_result_for_every_tool(agy_env, monkeypatch, path):
    """D2: when multiple tools (t1, t2, t3) are open and JSONL write fails with OSError during _end_turn, _idle_flush_after, or _handle_unexpected_exit, a tool_result event is emitted for every tool and _open_calls is emptied."""
    env, _ = agy_env
    if path == "idle_flush":
        monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.1)
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    tool_ids = ("t1", "t2", "t3")

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        try:
            events.clear()
            if path in ("end_turn", "unexpected_exit"):
                await drv.send("multi [hold_bare]", [])
                await _await(lambda: len(acp_inbox(env, cfg.session_id)) == 1, timeout=5.0)

            acp_op(
                env,
                acp_sid,
                {
                    "op": "emit",
                    "notifications": [
                        _tool_start(tid, "Bash", {"command": f"sleep {i}"})
                        for i, tid in enumerate(tool_ids, start=1)
                    ],
                },
            )
            await _await(
                lambda: set(tool_ids) <= _tool_use_ids(events) and len(drv._open_calls) == 3,
                timeout=5.0,
                msg=lambda: (events, drv._open_calls),
            )

            jsonl_path.chmod(0o444)
            if path == "end_turn":
                acp_op(env, acp_sid, {"op": "release"})
            elif path == "unexpected_exit":
                acp_op(env, acp_sid, {"op": "exit", "code": 1}, wait=False)

            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            assert drv._open_calls == []

            results = _tool_results_by_id(events)
            for tid in tool_ids:
                assert tid in results, (path, tid, events)
                assert results[tid]["error"] is True, (path, tid, results[tid])

            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events
            if path == "unexpected_exit":
                ended_errs = [e for e in errs if e.get("ended") is True]
                assert len(ended_errs) == 1, events
                assert events.index(ended_errs[0]) < _idle_idx(events), events
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    "streamed,in_transcript,broken",
    [
        (True, True, False),
        (True, True, True),
        (False, True, False),
        (False, True, True),
        (True, False, True),
    ],
    ids=[
        "streamed_and_transcript_writable",
        "streamed_and_transcript_unwritable",
        "transcript_only_writable",
        "transcript_only_unwritable",
        "streamed_only_unwritable",
    ],
)
def test_d2_agy_quota_rate_limit_preserved_across_stream_transcript_and_flush_failure(
    agy_env, monkeypatch, streamed, in_transcript, broken
):
    """D2: quota rate_limit and error text before idle are preserved across streamed, transcript, and turn-end JSONL write-failure variants."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.3)
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)
    quota_warn = QUOTA_TEXT.format("1h2m3s")
    expected_seconds = 1 * 3600 + 2 * 60 + 3

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        try:
            events.clear()
            await drv.send("[hold_bare] w", [])
            await _await(
                lambda: any(e.get("type") == "status" and e.get("busy") is True for e in events),
                timeout=5.0,
                msg=lambda: events,
            )

            before = time.time()
            if streamed:
                acp_op(env, sid, {"op": "emit", "notifications": [_chunk("⚠ " + quota_warn)]})
                await asyncio.sleep(0.2)
            if in_transcript:
                add(transcript(agy_home, sid), text(1, "⚠ " + quota_warn))
                await asyncio.sleep(0.4)
            if broken:
                jsonl_path.chmod(0o444)

            acp_op(env, sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)
            after = time.time()

            assert drv.busy is False
            assert drv._in_turn is False

            rate_limits = [
                e for e in events if e.get("type") == "rate_limit" and e.get("rate_limit_type") == "agy_individual_quota"
            ]
            assert len(rate_limits) == 1, events
            rl = rate_limits[0]
            assert rl["status"] == "rejected" and rl["utilization"] == 1.0, rl
            assert isinstance(rl["resets_at"], int) and not isinstance(rl["resets_at"], bool), rl
            assert before + expected_seconds - 2 <= rl["resets_at"] <= after + expected_seconds + 2, (rl, before, after)

            errs = _error_events(events)
            quota_err = next((e for e in errs if quota_warn in e.get("text", "")), None)
            assert quota_err is not None, events
            assert events.index(quota_err) < _idle_idx(events), events
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


def test_d2_agy_turn_end_failed_write_preserves_whole_transcript_read(agy_env, monkeypatch):
    """D2: when turn-end JSONL write fails on a multi-item transcript read, all items are emitted live without dropping the rest while reporting error before idle."""
    env, agy_home = agy_env
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.05)
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.3)
    cfg = env.config()
    events: list[dict] = []
    jsonl_path = agy_jsonl(env.state, cfg.session_id)

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        sid = acp_sid_of(env, cfg.session_id)
        try:
            events.clear()
            await drv.send("[hold_bare] w", [])
            await _await(
                lambda: any(e.get("type") == "status" and e.get("busy") is True for e in events),
                timeout=5.0,
                msg=lambda: events,
            )

            add(
                transcript(agy_home, sid),
                text(1, "first line"),
                calls(2, [("run_command", {"CommandLine": "echo hi"})]),
                text(4, "second line"),
            )
            await asyncio.sleep(0.3)

            jsonl_path.chmod(0o444)
            acp_op(env, sid, {"op": "release"})
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            jsonl_path.chmod(0o644)
            await asyncio.sleep(0.6)

            assert drv.busy is False
            assert drv._in_turn is False

            messages = [e["message"] for e in events if e.get("type") == "message"]
            kinds_and_values = [(m.get("kind"), m.get("text") or m.get("tool")) for m in messages]
            assert any(k == "assistant" and v == "first line" for k, v in kinds_and_values), kinds_and_values
            assert any(k == "tool_use" for k, _ in kinds_and_values), kinds_and_values
            assert any(k == "assistant" and v == "second line" for k, v in kinds_and_values), kinds_and_values

            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events
        finally:
            if jsonl_path.exists():
                jsonl_path.chmod(0o644)
            await drv.stop()

    asyncio.run(run())


# ---- D3: ClaudeDriver.call and Runner startup prompt DriverError ----


@pytest.mark.parametrize(
    "exc",
    [
        BrokenPipeError("broken stdin pipe"),
        OSError(errno.EIO, "i/o failure"),
        ClaudeSDKError("sdk failure"),
    ],
    ids=["broken_pipe", "oserror", "claude_sdk_error"],
)
def test_d3_claude_driver_call_wraps_oserror_as_driver_error(exc):
    """D3: ClaudeDriver.call wraps unwrapped OSError alongside ClaudeSDKError as DriverError."""
    drv = ClaudeDriver(lambda _: None)

    async def boom():
        raise exc

    async def run():
        with pytest.raises(DriverError) as exc_info:
            await drv.call(boom())
        assert str(exc) in str(exc_info.value)

    asyncio.run(run())


def test_d3_claude_runner_send_stdin_oserror_replies_error_without_dropping_socket(tmp_path, monkeypatch):
    """D3: a failed stdin write inside client.query() turns into a DriverError reply on the runner socket instead of dropping it."""
    _install_sdk_bin(tmp_path, monkeypatch)
    runner_cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())
    session = SessionConfig(
        session_id=sid,
        cwd=str(tmp_path),
        serve_socket=tmp_path / "serve.sock",
        flotilla_id=uuid.uuid4().hex,
    )
    runner = Runner(runner_cfg, ClaudeDriver, session)

    async def failing_query(*args, **kwargs):
        raise BrokenPipeError("stdin write failed")

    async def scenario():
        task = asyncio.create_task(runner.run())
        conn = None
        try:
            assert await until(runner.ready.is_set, 10.0), "runner never became ready"
            monkeypatch.setattr(runner.driver.client, "query", failing_query)
            conn = await asyncio.to_thread(RunnerConn, runner.socket)

            reply = await asyncio.to_thread(conn.request, {"op": "send", "id": "u1", "text": "hello"})
            assert reply["type"] == "reply" and reply["op"] == "send", reply
            assert reply["ok"] is False and "stdin write failed" in reply.get("error", ""), reply

            status_reply = await asyncio.to_thread(conn.request, {"op": "status"})
            assert status_reply["type"] == "reply" and status_reply["op"] == "status" and status_reply["ok"] is True, status_reply
        finally:
            if conn is not None:
                conn.close()
            runner.done.set()
            await asyncio.wait_for(task, 15.0)

    asyncio.run(scenario())


def test_d3_runner_startup_prompt_driver_error_emits_error_and_stays_alive(tmp_path):
    """D3: when Runner.run(prompt=...) fails with DriverError on startup send, Runner emits an error event and stays running."""
    calls: list = []
    driver_cls = stub_driver(calls)

    async def failing_send(self, text, images):
        calls.append(("send", text))
        raise DriverError("startup write failed")

    driver_cls.send = failing_send
    runner_cfg = make_config(tmp_path)
    session = SessionConfig(
        session_id=str(uuid.uuid4()),
        cwd=str(tmp_path),
        serve_socket=tmp_path / "serve.sock",
        flotilla_id=uuid.uuid4().hex,
    )
    runner = Runner(runner_cfg, driver_cls, session)

    async def scenario():
        task = asyncio.create_task(runner.run(prompt="initial boot prompt"))
        c1 = None
        c2 = None
        try:
            assert await until(runner.ready.is_set, 10.0), "runner never became ready"
            c1 = await asyncio.to_thread(RunnerConn, runner.socket)
            sub1 = await asyncio.to_thread(c1.request, {"op": "subscribe"})
            assert sub1.get("ok") is True, sub1

            err_line = await asyncio.to_thread(c1.wait_line, lambda l: l.get("type") == "error", 5.0)
            assert err_line is not None and err_line.get("text") == "startup write failed", (err_line, c1.lines)
            assert not task.done(), "Runner.run aborted instead of staying alive until stopped"

            c2 = await asyncio.to_thread(RunnerConn, runner.socket)
            sub2 = await asyncio.to_thread(c2.request, {"op": "subscribe"})
            assert (sub2.get("last_error") or {}).get("text") == "startup write failed", sub2

            status_reply = await asyncio.to_thread(c1.request, {"op": "status"})
            assert status_reply.get("ok") is True, status_reply
        finally:
            if c1 is not None:
                c1.close()
            if c2 is not None:
                c2.close()
            runner.done.set()
            rc = await asyncio.wait_for(task, 15.0)
            assert rc == 0

    asyncio.run(scenario())


def test_d3_claude_runner_startup_prompt_stdin_oserror_emits_error_and_stays_alive(tmp_path, monkeypatch):
    """D3: Runner.run(prompt=...) with ClaudeDriver whose first client.query write raises BrokenPipeError emits error and stays running."""
    _install_sdk_bin(tmp_path, monkeypatch)
    runner_cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())
    session = SessionConfig(
        session_id=sid,
        cwd=str(tmp_path),
        serve_socket=tmp_path / "serve.sock",
        flotilla_id=uuid.uuid4().hex,
    )
    runner = Runner(runner_cfg, ClaudeDriver, session)

    async def failing_query(*args, **kwargs):
        raise BrokenPipeError("first query write failed")

    async def scenario():
        task = asyncio.create_task(runner.run(prompt="initial prompt"))
        conn = None
        try:
            assert await until(runner.ready.is_set, 10.0), "runner never became ready"
            monkeypatch.setattr(runner.driver.client, "query", failing_query)

            conn = await asyncio.to_thread(RunnerConn, runner.socket)
            sub = await asyncio.to_thread(conn.request, {"op": "subscribe"})
            assert sub.get("ok") is True, sub

            err_line = await asyncio.to_thread(conn.wait_line, lambda l: l.get("type") == "error", 5.0)
            assert err_line is not None and "first query write failed" in err_line.get("text", ""), (err_line, conn.lines)
            assert not task.done(), "Runner.run aborted on startup DriverError"

            status_reply = await asyncio.to_thread(conn.request, {"op": "status"})
            assert status_reply.get("ok") is True, status_reply

            stop_reply = await asyncio.to_thread(conn.request, {"op": "stop"})
            assert stop_reply.get("ok") is True, stop_reply
            await asyncio.wait_for(task, 15.0)
        finally:
            if conn is not None:
                conn.close()
            if not task.done():
                runner.done.set()
                await asyncio.wait_for(task, 15.0)

    asyncio.run(scenario())


# ---- D4: First proc.stdin.write failure in Antigravity and Codex ----


def test_d4_agy_first_stdin_write_failure_ends_turn_with_error_and_idle(agy_env, monkeypatch):
    """D4: failed first proc.stdin.write on session/prompt in Antigravity ends the turn with error + status: idle without hanging busy=True."""
    env, _ = agy_env
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        orig_write = drv._proc.stdin.write
        try:
            def failing_write(data: bytes):
                if b"session/prompt" in data:
                    raise BrokenPipeError("agy stdin write failed")
                return orig_write(data)

            monkeypatch.setattr(drv._proc.stdin, "write", failing_write)
            events.clear()
            await drv.send("hello agy", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            assert drv._in_turn is False
            errs = _error_events(events)
            assert len(errs) >= 1 and "agy stdin write failed" in errs[0].get("text", ""), events
            assert events.index(errs[0]) < _idle_idx(events), events
            assert IDLE in events
        finally:
            monkeypatch.setattr(drv._proc.stdin, "write", orig_write)
            await drv.stop()

    asyncio.run(run())


def test_d4_codex_first_stdin_write_failure_ends_turn_with_error_and_idle(tmp_path, monkeypatch):
    """D4: failed first proc.stdin.write on turn/start in Codex ends the turn with error + status: idle without hanging busy=True."""
    env = CodexEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = CodexDriver(events.append)
        await drv.start(cfg)
        orig_write = drv.proc.stdin.write
        try:
            def failing_write(data: bytes):
                if b"turn/start" in data:
                    raise BrokenPipeError("codex stdin write failed")
                return orig_write(data)

            monkeypatch.setattr(drv.proc.stdin, "write", failing_write)
            events.clear()
            await drv.send("hello codex", [])
            await _await(lambda: IDLE in events, timeout=5.0, msg=lambda: events)

            assert drv.busy is False
            errs = _error_events(events)
            assert len(errs) >= 1 and errs[0].get("text"), events
            assert events.index(errs[0]) < _idle_idx(events), events
            assert IDLE in events
        finally:
            monkeypatch.setattr(drv.proc.stdin, "write", orig_write)
            await drv.stop()

    asyncio.run(run())
