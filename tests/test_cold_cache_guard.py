"""Tests for specs/cold-cache-guard-and-coalesced-wakeups.md (D1-D12).

Covers driver prompt-cache TTL constants, UsageCounter 1h cache & last_assistant_ms,
RunnerLink.last_turn_end_mono, cache_warmth computation & HTTP exposure, Cold-Cache Guard
settings/override event log & HTTP validation, holding predicate & explainability, allowlist
holding of alerts/process_pings/peer FYIs/acks, urgent bypass & coalesced single-wake flush,
manual flush endpoint, auto_reload/auto_hibernate non-blocking & sleep-wake loop guard,
Hypothesis properties, and frontend UI/mock/docs checks.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import time
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from _policy_fixtures import (
    FRONTEND,
    _cc_link,
    cold_guarded_server,
    needs_node,
    peer_message,
    policy_server,
    queued_peer,
    run_ssr_node,
)
from board_fixtures import assistant, at, text, usage
from conftest import REPO
from ctl_fixtures import post
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events
from test_auto_reload import (
    W1,
    A,
    B,
    _FakeRunnerSocket,
    _make_server,
    _session_new,
    _session_state,
    _ts,
    _wait_until,
)

from flotilla.lifecycle import auto_continue, auto_hibernate, auto_reload
from flotilla.coordination import board_alerts, questions, say, sends
from flotilla.usage import cold_cache
from flotilla import control, sdk
from flotilla.telemetry import provider_incidents, remote_processes
from flotilla import server as server_module
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import CAPABILITIES, Driver
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.drivers.opencode import OpenCodeDriver
from flotilla.log import (
    DEFAULT_SETTINGS,
    NAME_FIELDS,
    fold,
    resolve_renames,
)
from flotilla.coordination.messages import epoch
from flotilla.sdk import RunnerLink
from flotilla.lifecycle.transcripts import SessionTranscripts
from flotilla.usage.usage import UsageCounter, merged

_run_ssr_node = partial(run_ssr_node, "cache")
SRC = FRONTEND / "src"
T0 = "2026-12-25T10:00:00.000Z"


def _iso_from_epoch(sec: float) -> str:
    return datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _attach_transcript(
    server,
    conv_id: str,
    records: list[dict],
) -> SessionTranscripts:
    """Write a Claude-format JSONL transcript for conv_id and populate server.transcripts."""
    path = server.config.claude_home / "projects" / "x" / f"{conv_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    st_tr = SessionTranscripts(server.config.claude_home, conv_id)
    st_tr.update(server.config.harness)
    server.transcripts[conv_id] = st_tr
    return st_tr


def _attach_subagent(server, conv_id: str, agent_id: str) -> None:
    """Create a main transcript and native Claude subagent transcript under conv_id so control.subagent_send recognizes agent_id."""
    proj = server.config.claude_home / "projects" / "x"
    proj.mkdir(parents=True, exist_ok=True)
    main_path = proj / f"{conv_id}.jsonl"
    if not main_path.exists():
        main_path.write_text(
            json.dumps(assistant(T0, "main-1", [text("parent")], usage(10, 5, 0, 0))) + "\n", encoding="utf-8"
        )
    sub_dir = proj / conv_id / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        **assistant(T0, f"sub-{agent_id}", [text("working")], usage(10, 5, 0, 0)),
        "isSidechain": True,
        "agentId": agent_id,
    }
    (sub_dir / f"agent-{agent_id}.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    (sub_dir / f"agent-{agent_id}.meta.json").write_text(
        json.dumps({"toolUseId": f"toolu_{agent_id}", "agentType": "Explore"}),
        encoding="utf-8",
    )
    st_tr = server.transcripts.get(conv_id) or SessionTranscripts(server.config.claude_home, conv_id)
    st_tr.update(server.config.harness)
    server.transcripts[conv_id] = st_tr


class _RecordedCalls:
    """Record runner_call invocations across all delivery modules."""

    def __init__(self, reply=None):
        self.calls: list[dict] = []
        self._reply = reply or (lambda req: {"ok": True})

    async def __call__(self, server, session, request, *args, **kwargs):
        self.calls.append(dict(request))
        return self._reply(request)

    def ops(self, op: str) -> list[dict]:
        return [c for c in self.calls if c.get("op") == op]


def _patch_runner_call(monkeypatch, recorder) -> None:
    for mod in (sdk, sends, server_module, say, board_alerts, control, remote_processes):
        monkeypatch.setattr(mod, "runner_call", recorder, raising=False)


def _record_delivery(monkeypatch, reply=None):
    """Capture calls through all delivery paths with the same runner reply."""
    recorder = _RecordedCalls(reply)
    _patch_runner_call(monkeypatch, recorder)
    return recorder


def _ping_event(
    ping_id: str,
    *,
    sid: str = W1,
    key: str = "local:process:1234:10",
    command: str = "sleep 600",
    pid: int = 1234,
    ts: str = _ts(20),
) -> dict:
    return {
        "type": "process_ping",
        "id": ping_id,
        "key": key,
        "session": sid,
        "host": None,
        "kind": "process",
        "pid": pid,
        "start": 10,
        "container": None,
        "name": None,
        "image": None,
        "command": command,
        "age_seconds": 120.0,
        "cpu_pct": 0.0,
        "mem_bytes": 1024,
        "ts": ts,
    }


# D1: Driver prompt-cache TTL, UsageCounter, and RunnerLink activity tracking


def test_d1_driver_prompt_cache_ttl_and_unchanged_capabilities():
    """D1: Driver TTL constants match spec (300 for Claude/Antigravity/Codex, None for base/OpenCode) and CAPABILITIES / capabilities() are unchanged."""
    assert Driver.PROMPT_CACHE_TTL_SECONDS is None
    assert ClaudeDriver.PROMPT_CACHE_TTL_SECONDS == 300
    assert AntigravityDriver.PROMPT_CACHE_TTL_SECONDS == 300
    assert CodexDriver.PROMPT_CACHE_TTL_SECONDS == 300
    assert OpenCodeDriver.PROMPT_CACHE_TTL_SECONDS is None

    expected_caps = (
        "streaming",
        "peer_input",
        "images",
        "questions",
        "subagents",
        "native_spawn",
        "native_auto_compact",
        "interrupt_subagent",
        "recent_subagents",
        "tasks_cover_reload_work",
        "delegates",
        "interrupt",
        "set_model",
        "set_effort",
        "usage_left",
        "thinking",
        "compaction",
        "compact_clear",
        "snapshots",
        "fork",
        "background_tool",
    )
    assert CAPABILITIES == expected_caps
    assert "prompt_cache" not in CAPABILITIES
    assert "cache_warmth" not in CAPABILITIES
    for drv_cls in (ClaudeDriver, AntigravityDriver, CodexDriver, OpenCodeDriver):
        assert tuple(drv_cls.capabilities().keys()) == expected_caps


def test_d1_usage_counter_last_assistant_ms_cache_ttl_and_merged():
    """D1: UsageCounter tracks newest non-synthetic last_assistant_ms (ignoring zero-token usageOnly placeholders), tracks 1h vs 5m cache TTL preserving across pure reads, and merged() preserves both."""
    c = UsageCounter()
    assert c.last_assistant_ms is None
    assert c.last_cache_ttl_seconds is None

    # 1. Synthetic assistant record is ignored.
    c.add(assistant(at(T0, 10), "syn-1", [text("err")], usage(10, 5, 100, 0), model="<synthetic>"))
    assert c.last_assistant_ms is None
    assert c.last_cache_ttl_seconds is None

    # 2. Zero-token usageOnly context placeholder (agy_<sid>_context) is ignored.
    c.add(
        {
            "type": "assistant",
            "timestamp": at(T0, 15),
            "usageOnly": True,
            "message": {
                "id": "agy_conv-1_context",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [],
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "context": {"used": 50_000},
                },
            },
        }
    )
    assert c.last_assistant_ms is None
    assert c.last_cache_ttl_seconds is None

    # 3. 5m cache write via ephemeral_5m_input_tokens sets 300 and updates last_assistant_ms.
    t20 = at(T0, 20)
    c.add(assistant(t20, "m1", [text("hello")], usage(10, 20, 500, 0, cw5=500, cw1h=0)))
    assert c.last_assistant_ms == int(epoch(t20) * 1000)
    assert c.last_cache_ttl_seconds == 300

    # 4. usageOnly record with non-zero tokens advances last_assistant_ms.
    t30 = at(T0, 30)
    c.add(
        {
            "type": "assistant",
            "timestamp": t30,
            "usageOnly": True,
            "message": {
                "id": "codex-usage-1",
                "type": "message",
                "role": "assistant",
                "model": "gpt-6.2-sol",
                "content": [],
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 50,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        }
    )
    assert c.last_assistant_ms == int(epoch(t30) * 1000)
    assert c.last_cache_ttl_seconds == 300

    # 5. 1h cache write sets last_cache_ttl_seconds = 3600 (even when write_5m is also > 0).
    t40 = at(T0, 40)
    c.add(assistant(t40, "m2", [text("1h")], usage(10, 20, 1000, 0, cw5=200, cw1h=800)))
    assert c.last_assistant_ms == int(epoch(t40) * 1000)
    assert c.last_cache_ttl_seconds == 3600

    # 6. Pure cache-read turn advances last_assistant_ms and preserves 3600.
    t50 = at(T0, 50)
    c.add(assistant(t50, "m3", [text("read")], usage(5, 10, 0, 1000, cw5=0, cw1h=0)))
    assert c.last_assistant_ms == int(epoch(t50) * 1000)
    assert c.last_cache_ttl_seconds == 3600

    # 7. Zero-token usageOnly placeholder after real turns does NOT advance last_assistant_ms.
    c.add(
        {
            "type": "assistant",
            "timestamp": at(T0, 99),
            "usageOnly": True,
            "message": {
                "id": "agy_conv-1_context",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [],
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        }
    )
    assert c.last_assistant_ms == int(epoch(t50) * 1000)

    # 8. Legacy cache_creation_input_tokens > 0 without cache_creation object sets 300.
    t60 = at(T0, 60)
    c.add(assistant(t60, "m4", [text("legacy 5m")], usage(5, 10, 400, 0)))
    assert c.last_assistant_ms == int(epoch(t60) * 1000)
    assert c.last_cache_ttl_seconds == 300

    # 9. Earlier timestamp does not reduce last_assistant_ms.
    c.add(assistant(at(T0, 25), "m-old", [text("old")], usage(1, 1, 0, 100)))
    assert c.last_assistant_ms == int(epoch(t60) * 1000)

    # 10. merged(counters) preserves max last_assistant_ms and latest non-None last_cache_ttl_seconds.
    c_1h = UsageCounter()
    c_1h.add(assistant(at(T0, 100), "a1", [text("a")], usage(1, 1, 500, 0, cw5=0, cw1h=500)))
    c_read_only = UsageCounter()
    c_read_only.add(assistant(at(T0, 200), "a2", [text("b")], usage(1, 1, 0, 500)))
    assert c_read_only.last_cache_ttl_seconds is None

    m_keep_1h = merged([c_1h, c_read_only])
    assert m_keep_1h.last_assistant_ms == int(epoch(at(T0, 200)) * 1000)
    assert m_keep_1h.last_cache_ttl_seconds == 3600

    m_keep_1h_rev = merged([c_read_only, c_1h])
    assert m_keep_1h_rev.last_assistant_ms == int(epoch(at(T0, 200)) * 1000)
    assert m_keep_1h_rev.last_cache_ttl_seconds == 3600

    c_5m_newer = UsageCounter()
    c_5m_newer.add(assistant(at(T0, 300), "a3", [text("c")], usage(1, 1, 500, 0, cw5=500, cw1h=0)))
    m_latest = merged([c_1h, c_read_only, c_5m_newer])
    assert m_latest.last_assistant_ms == int(epoch(at(T0, 300)) * 1000)
    assert m_latest.last_cache_ttl_seconds == 300


def test_d1_runner_link_last_turn_end_mono_transitions(tmp_path):
    """D1: RunnerLink sets last_turn_end_mono only on busy True -> False, clears on busy True or disconnect, and leaves None on initial idle subscribe."""

    async def run():
        server, home = _make_server(
            tmp_path,
            [_session_new(sec=1), _session_state(running=True, status="idle", sec=2)],
            prefix="rlcc-",
        )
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
            "reload_work": 0,
            "last_error": None,
        }
        fake = _FakeRunnerSocket(sock, sub_reply)
        await fake.start()
        link = RunnerLink(server, "conv-1")
        try:
            assert link.last_turn_end_mono is None
            assert await _wait_until(lambda: link.connected)
            # Initial idle subscribe leaves last_turn_end_mono None (even though idle_since is set).
            assert isinstance(link.idle_since, float)
            assert link.last_turn_end_mono is None

            # Duplicate busy=False while already idle keeps last_turn_end_mono None.
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            await asyncio.sleep(0.05)
            assert link.last_turn_end_mono is None

            # busy=True keeps it None.
            await fake.push({"type": "status", "busy": True, "phase": "model"})
            assert await _wait_until(lambda: link.busy is True)
            assert link.last_turn_end_mono is None

            # True -> False sets last_turn_end_mono to monotonic timestamp.
            t_before = time.monotonic()
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            assert await _wait_until(lambda: not link.busy and isinstance(link.last_turn_end_mono, float))
            first_end = link.last_turn_end_mono
            assert first_end is not None and first_end >= t_before

            # Duplicate busy=False does not overwrite last_turn_end_mono.
            await asyncio.sleep(0.02)
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            await asyncio.sleep(0.04)
            assert link.last_turn_end_mono == first_end

            # Next busy=True clears last_turn_end_mono to None.
            await fake.push({"type": "status", "busy": True, "phase": "tool"})
            assert await _wait_until(lambda: link.busy is True and link.last_turn_end_mono is None)

            # Next True -> False sets a newer last_turn_end_mono.
            await fake.push({"type": "status", "busy": False, "phase": "idle"})
            assert await _wait_until(lambda: not link.busy and isinstance(link.last_turn_end_mono, float))
            assert link.last_turn_end_mono > first_end

            # Disconnect clears last_turn_end_mono to None.
            await fake.close()
            assert await _wait_until(lambda: not link.connected and link.last_turn_end_mono is None)
        finally:
            link.active = False
            link.task.cancel()
            with suppress(asyncio.CancelledError):
                await link.task
            await fake.close()
            shutil.rmtree(home, ignore_errors=True)

    asyncio.run(run())


# D2: cache_warmth computation and API exposure


def _warmth(state, idle, remaining, ttl=300, source="default"):
    """Build the exact expected API shape from independently specified values."""
    return {
        "state": state,
        "idle_seconds": idle,
        "remaining_seconds": remaining,
        "ttl_seconds": ttl,
        "ttl_source": source,
    }


@pytest.mark.parametrize("idle,state,remaining", [(120, "warm", 180), (300, "cold", 0), (420, "cold", 0)])
def test_d2_default_warmth(idle, state, remaining):
    """Check both sides of the default TTL and its exact boundary."""
    assert cold_cache.compute_warmth(idle, 300) == _warmth(state, idle, remaining)


@pytest.mark.parametrize("idle,state,remaining", [(600, "warm", 3000), (3600, "cold", 0)])
def test_d2_hour_warmth(idle, state, remaining):
    """Check the one-hour TTL and explicit provenance."""
    assert cold_cache.compute_warmth(idle, 3600, ttl_source="1h") == _warmth(state, idle, remaining, 3600, "1h")


def test_d2_live_cache_warmth_states(tmp_path, monkeypatch):
    """Check active, idle, transcript, restart and idle-since fallback states."""
    now_mono = 2000.0
    now_epoch = epoch("2026-12-25T11:00:00.000Z")
    with policy_server(
        tmp_path,
        [
            _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
            _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
        ],
        prefix="cw-",
    ) as (server):
        sess = server.log.board["sessions"]["w1"]
        link = _cc_link(idle_since=now_mono - 120.0, last_turn_end_mono=now_mono - 120.0)
        monkeypatch.setattr(server, "link", lambda n: link if n == "w1" else None)

        # Active/busy, non-idle phase, and open questions -> warm with idle_seconds 0, remaining 300.
        expected_active = _warmth("warm", 0, 300)
        link.busy = True
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == expected_active
        link.busy = False
        link.phase = "tool"
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == expected_active
        link.phase = "idle"
        link.questions = {"q1": {"id": "q1"}}
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == expected_active
        link.questions = {}

        # Idle 120 s -> warm, remaining 180.
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth("warm", 120, 180)

        # Idle 300 s and 420 s -> cold, remaining 0.
        link.last_turn_end_mono = now_mono - 300.0
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth("cold", 300, 0)
        link.last_turn_end_mono = now_mono - 420.0
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth("cold", 420, 0)

        # 1h cache write observed in transcript: 600 s idle -> warm 3000 s left; 3600 s idle -> cold.
        _attach_transcript(
            server,
            "conv-1",
            [
                assistant(
                    _iso_from_epoch(now_epoch - 600.0),
                    "m-1h",
                    [text("hi")],
                    usage(10, 20, 500, 0, cw5=0, cw1h=500),
                )
            ],
        )
        link.last_turn_end_mono = None
        link.idle_since = now_mono - 1.0
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth(
            "warm", 600, 3000, 3600, "1h"
        )
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch + 3000.0) == _warmth(
            "cold", 3600, 0, 3600, "1h"
        )

        # Serve restart: last_turn_end_mono is None, idle_since is 1 s ago, transcript last_assistant_ms is 900 s old -> cold 900 s.
        _attach_transcript(
            server,
            "conv-1",
            [
                assistant(
                    _iso_from_epoch(now_epoch - 900.0),
                    "m-5m",
                    [text("old")],
                    usage(10, 20, 500, 0, cw5=500, cw1h=0),
                )
            ],
        )
        link.last_turn_end_mono = None
        link.idle_since = now_mono - 1.0
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth("cold", 900, 0)

        # Both last_turn_end_mono (5 s ago) and last_assistant_ms (600 s ago) -> min = 5 s (warm).
        _attach_transcript(
            server,
            "conv-1",
            [
                assistant(
                    _iso_from_epoch(now_epoch - 600.0),
                    "m-stale",
                    [text("stale")],
                    usage(10, 20, 500, 0, cw5=500, cw1h=0),
                )
            ],
        )
        link.last_turn_end_mono = now_mono - 5.0
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth("warm", 5, 295)

        # Neither last_assistant_ms nor last_turn_end_mono:
        server.transcripts.clear()
        link.last_turn_end_mono = None
        link.idle_since = now_mono - 45.0
        # With non-None context -> fallback to now_mono - link.idle_since (45 s).
        link.context = {"used": 80_000, "window": 200_000, "pct": 40}
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) == _warmth("warm", 45, 255)
        # Brand-new idle session with context=None -> None.
        link.context = None
        assert cold_cache.cache_warmth(server, "w1", sess, now_mono, now_epoch) is None

        # Antigravity & Codex drivers also report ttl_seconds == 300.
        link.last_turn_end_mono = now_mono - 60.0
        for drv in ("antigravity", "codex"):
            got = cold_cache.cache_warmth(server, "w1", {**sess, "driver": drv}, now_mono, now_epoch)
            assert got == _warmth("warm", 60, 240), drv


def test_d2_cache_warmth_none_for_excluded_sessions_and_http_exposure(inproc, monkeypatch):
    """D2: cache_warmth is exposed on GET /api/board and GET /api/sessions/{name}/doing, and is None for ?at=, stopped, sleeping, screen, and opencode sessions."""
    now_mono = 3000.0
    now_epoch = epoch("2026-12-25T11:10:00.000Z")
    seed_events(
        inproc,
        [
            _session_new("w_claude", "id-c", conv_id="conv-c", driver="claude", sec=1),
            _session_state("w_claude", conv_id="conv-c", running=True, status="idle", sec=2),
            _session_new("w_stop", "id-st", conv_id="conv-st", driver="claude", sec=3),
            _session_state("w_stop", conv_id="conv-st", running=False, status="unknown", sec=4),
            _session_new("w_sleep", "id-sl", conv_id="conv-sl", driver="claude", sec=5),
            _session_state("w_sleep", conv_id="conv-sl", running=False, status="unknown", sec=6),
            {"type": "session_hibernated", "session": "id-sl", "hibernated": True, "reason": "idle", "ts": _ts(7)},
            _session_new("w_scr", "id-sc", conv_id="conv-sc", kind="screen", driver="claude", sec=8),
            _session_state("w_scr", conv_id="conv-sc", running=True, status="idle", sec=9),
            _session_new("w_oc", "id-oc", conv_id="conv-oc", driver="opencode", sec=10),
            _session_state("w_oc", conv_id="conv-oc", running=True, status="idle", sec=11),
        ],
    )
    inproc.start_server()
    server = inproc._server
    links = {
        "w_claude": _cc_link(idle_since=now_mono - 120.0, last_turn_end_mono=now_mono - 120.0, session_id="conv-c"),
        "w_oc": _cc_link(idle_since=now_mono - 120.0, last_turn_end_mono=now_mono - 120.0, session_id="conv-oc"),
    }
    monkeypatch.setattr(server, "link", lambda n: links.get(n))
    monkeypatch.setattr(time, "monotonic", lambda: now_mono)
    monkeypatch.setattr(time, "time", lambda: now_epoch)

    board = inproc.get_json("/api/board")
    want_warm = _warmth("warm", 120, 180)
    assert board["sessions"]["w_claude"]["cache_warmth"] == want_warm
    assert board["sessions"]["w_stop"]["cache_warmth"] is None
    assert board["sessions"]["w_sleep"]["cache_warmth"] is None
    assert board["sessions"]["w_scr"]["cache_warmth"] is None
    assert board["sessions"]["w_oc"]["cache_warmth"] is None

    doing_c = inproc.get_json("/api/sessions/w_claude/doing")
    assert doing_c["cache_warmth"] == want_warm
    doing_oc = inproc.get_json("/api/sessions/w_oc/doing")
    assert doing_oc["cache_warmth"] is None


# D3: Board settings and per-session override (log, HTTP, validation, replay, rename)


def test_d3_settings_defaults_validation_overrides_rename_and_replay(inproc):
    """D3: DEFAULT_SETTINGS/NAME_FIELDS/session_new defaults, /api/settings partial update & 422 validation, /cold-cache-settings 200/404/409/422, rename, and EventLog/historical replay."""
    assert DEFAULT_SETTINGS["cold_cache_guard"] is False
    assert DEFAULT_SETTINGS["cold_cache_min_tokens"] == 50_000
    assert DEFAULT_SETTINGS["cold_cache_idle_seconds"] == 300
    assert NAME_FIELDS.get("session_cold_cache_settings") == ()
    assert fold([_session_new("w1", W1)])["sessions"]["w1"]["cold_cache_guard"] is None

    seed_events(
        inproc,
        [
            _session_new("w1", W1, conv_id="conv-1", kind="sdk", driver="claude", sec=1),
            _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
            _session_new("scr1", "id-scr", conv_id="conv-scr", kind="screen", driver="claude", sec=3),
            _session_state("scr1", conv_id="conv-scr", running=True, status="idle", sec=4),
        ],
    )
    inproc.start_server()

    # Defaults on GET /api/settings and GET /api/board (both top level and settings).
    s0 = inproc.get_json("/api/settings")
    assert s0["cold_cache_guard"] is False
    assert s0["cold_cache_min_tokens"] == 50_000
    assert s0["cold_cache_idle_seconds"] == 300

    b0 = inproc.get_json("/api/board")
    for container in (b0, b0["settings"]):
        assert container["cold_cache_guard"] is False
        assert container["cold_cache_min_tokens"] == 50_000
        assert container["cold_cache_idle_seconds"] == 300
    assert b0["sessions"]["w1"]["cold_cache_guard"] is None

    # Partial POST /api/settings updates only supplied keys and logs 1 event per supplied key.
    before_ev = len([e for e in inproc._server.log.events if e["type"] == "setting"])
    code, body = post(inproc, "/api/settings", {"cold_cache_guard": True})
    assert code == 200, body
    assert body["cold_cache_guard"] is True
    assert body["cold_cache_min_tokens"] == 50_000
    assert body["cold_cache_idle_seconds"] == 300
    setting_evs = [e for e in inproc._server.log.events if e["type"] == "setting"]
    assert len(setting_evs) == before_ev + 1
    assert (setting_evs[-1]["key"], setting_evs[-1]["value"]) == ("cold_cache_guard", True)

    # Boundary values return 200.
    code, body = post(inproc, "/api/settings", {"cold_cache_min_tokens": 0, "cold_cache_idle_seconds": 1})
    assert code == 200, body
    assert (body["cold_cache_min_tokens"], body["cold_cache_idle_seconds"]) == (0, 1)
    code, body = post(inproc, "/api/settings", {"cold_cache_idle_seconds": 86_400})
    assert code == 200, body
    assert body["cold_cache_idle_seconds"] == 86_400

    # Invalid POST /api/settings inputs return 422 without logging.
    before_invalid = len([e for e in inproc._server.log.events if e["type"] == "setting"])
    invalid_settings = [
        {"cold_cache_guard": 1},
        {"cold_cache_guard": 0},
        {"cold_cache_guard": "true"},
        {"cold_cache_guard": None},
        {"cold_cache_min_tokens": -1},
        {"cold_cache_min_tokens": True},
        {"cold_cache_min_tokens": "50000"},
        {"cold_cache_min_tokens": None},
        {"cold_cache_min_tokens": 1.5},
        {"cold_cache_idle_seconds": 0},
        {"cold_cache_idle_seconds": -5},
        {"cold_cache_idle_seconds": 86_401},
        {"cold_cache_idle_seconds": True},
        {"cold_cache_idle_seconds": "300"},
        {"cold_cache_idle_seconds": None},
    ]
    for payload in invalid_settings:
        c_bad, b_bad = post(inproc, "/api/settings", payload)
        assert c_bad == 422, (payload, c_bad, b_bad)
    assert len([e for e in inproc._server.log.events if e["type"] == "setting"]) == before_invalid

    # Per-session POST /api/sessions/{name}/cold-cache-settings: True, False, None + 404, 409, 422.
    for val in (True, False, None):
        c_ov, b_ov = post(inproc, "/api/sessions/w1/cold-cache-settings", {"cold_cache_guard": val})
        assert (c_ov, b_ov) == (200, {"cold_cache_guard": val})
        last_ev = [e for e in inproc._server.log.events if e["type"] == "session_cold_cache_settings"][-1]
        assert (last_ev["session"], last_ev["cold_cache_guard"]) == (W1, val)

    assert post(inproc, "/api/sessions/nobody/cold-cache-settings", {"cold_cache_guard": True})[0] == 404
    c_scr, b_scr = post(inproc, "/api/sessions/scr1/cold-cache-settings", {"cold_cache_guard": True})
    assert c_scr == 409, b_scr
    assert "scr1: Cold-Cache Guard needs a runner session" in json.dumps(b_scr), b_scr

    before_ov = len([e for e in inproc._server.log.events if e["type"] == "session_cold_cache_settings"])
    for bad in ({}, {"cold_cache_guard": "true"}, {"cold_cache_guard": 1}):
        c_bad, b_bad = post(inproc, "/api/sessions/w1/cold-cache-settings", bad)
        assert c_bad == 422, (bad, c_bad, b_bad)
    assert len([e for e in inproc._server.log.events if e["type"] == "session_cold_cache_settings"]) == before_ov

    # Final state + rename + full EventLog replay.
    assert (
        post(
            inproc,
            "/api/settings",
            {"cold_cache_guard": True, "cold_cache_min_tokens": 75_000, "cold_cache_idle_seconds": 600},
        )[0]
        == 200
    )
    assert post(inproc, "/api/sessions/w1/cold-cache-settings", {"cold_cache_guard": False})[0] == 200
    inproc._server.log.append({"type": "session_rename", "old": "w1", "new": "w1_renamed"})

    inproc.stop_server()
    inproc.start_server()

    replayed = inproc.get_json("/api/board")
    for container in (replayed, replayed["settings"]):
        assert container["cold_cache_guard"] is True
        assert container["cold_cache_min_tokens"] == 75_000
        assert container["cold_cache_idle_seconds"] == 600
    assert "w1" not in replayed["sessions"]
    assert replayed["sessions"]["w1_renamed"]["cold_cache_guard"] is False


# D4: Cold-Cache Guard activation predicate and cold_cache_status explainability


def test_d4_status_reason_matrix_and_should_hold_equivalence(tmp_path, monkeypatch):
    """D4: cold_cache.status and should_hold agree on every branch and emit exact reason values including 1h cache threshold adjustment."""
    with cold_guarded_server(
        tmp_path,
        monkeypatch,
        guard_enabled=True,
        min_tokens=50_000,
        idle_seconds=300,
        context_used=120_000,
        actual_idle=420.0,
    ) as (server, links, now_mono, now_epoch):
        link = links["w1"]

        def check(sess_override: dict | None = None, *, expect_holding: bool, expect_reason: str):
            base_sess = dict(server.log.board["sessions"]["w1"])
            if sess_override:
                base_sess.update(sess_override)
            st_val = cold_cache.status(server, "w1", base_sess, now_mono, now_epoch)
            sh = cold_cache.should_hold(server, "w1", base_sess, now_mono, now_epoch)
            assert sh is st_val["holding"], (expect_reason, sh, st_val)
            assert st_val["holding"] is expect_holding, st_val
            assert st_val["reason"] == expect_reason, st_val
            return st_val

        # 1. Cold & high context -> holding True, reason "cold_high_context" + exact schema.
        st_hold = check(expect_holding=True, expect_reason="cold_high_context")
        assert st_hold == {
            "enabled": True,
            "holding": True,
            "reason": "cold_high_context",
            "min_tokens": 50_000,
            "idle_threshold_seconds": 300,
            "context_used": 120_000,
            "idle_seconds": 420,
            "held_count": 0,
            "held_wakeups": [],
        }

        # 2. Legacy screen session -> "not_sdk".
        check({"kind": "screen"}, expect_holding=False, expect_reason="not_sdk")

        # 3. Stopped or sleeping session -> "not_running".
        check({"running": False}, expect_holding=False, expect_reason="not_running")
        check({"running": False, "hibernated": True}, expect_holding=False, expect_reason="not_running")

        # 4. Disabled via per-session override False (board True) or board False + None override -> "disabled".
        check({"cold_cache_guard": False}, expect_holding=False, expect_reason="disabled")
        server.log.append({"type": "setting", "key": "cold_cache_guard", "value": False})
        check({"cold_cache_guard": None}, expect_holding=False, expect_reason="disabled")
        # Board False + override True -> enabled & holding!
        check({"cold_cache_guard": True}, expect_holding=True, expect_reason="cold_high_context")
        server.log.append({"type": "setting", "key": "cold_cache_guard", "value": True})

        # 5. OpenCode (PROMPT_CACHE_TTL_SECONDS is None) -> "no_prompt_cache".
        check({"driver": "opencode"}, expect_holding=False, expect_reason="no_prompt_cache")

        # 6. Busy, non-idle phase, or open questions -> "busy".
        link.busy = True
        check(expect_holding=False, expect_reason="busy")
        link.busy = False
        link.phase = "model"
        check(expect_holding=False, expect_reason="busy")
        link.phase = "idle"
        link.questions = {"q1": {"id": "q1"}}
        check(expect_holding=False, expect_reason="busy")
        link.questions = {}

        # 7. cache_warmth is None -> "idle_unknown".
        saved_end, saved_ctx = link.last_turn_end_mono, link.context
        link.last_turn_end_mono = None
        link.context = None
        check(expect_holding=False, expect_reason="idle_unknown")
        link.last_turn_end_mono, link.context = saved_end, saved_ctx

        # 8. Warm (idle < threshold) -> "warm".
        link.last_turn_end_mono = now_mono - 299.0
        check(expect_holding=False, expect_reason="warm")
        link.last_turn_end_mono = now_mono - 300.0
        check(expect_holding=True, expect_reason="cold_high_context")

        # 9. 1h cache write extends effective_idle_threshold to max(cold_cache_idle_seconds, 3600).
        _attach_transcript(
            server,
            "conv-1",
            [
                assistant(
                    _iso_from_epoch(now_epoch - 600.0),
                    "m-1h",
                    [text("ok")],
                    usage(10, 20, 500, 0, cw5=0, cw1h=500),
                )
            ],
        )
        link.last_turn_end_mono = None
        link.idle_since = now_mono - 1.0
        st_1h_warm = check(expect_holding=False, expect_reason="warm")
        assert st_1h_warm["idle_threshold_seconds"] == 3600
        # At 3600 s idle, 1h cache becomes cold and holds.
        _attach_transcript(
            server,
            "conv-1",
            [
                assistant(
                    _iso_from_epoch(now_epoch - 3600.0),
                    "m-1h-old",
                    [text("ok")],
                    usage(10, 20, 500, 0, cw5=0, cw1h=500),
                )
            ],
        )
        st_1h_cold = check(expect_holding=True, expect_reason="cold_high_context")
        assert st_1h_cold["idle_threshold_seconds"] == 3600
        server.transcripts.clear()
        link.last_turn_end_mono = now_mono - 420.0

        # 10. context is None -> "context_unknown".
        link.context = None
        check(expect_holding=False, expect_reason="context_unknown")

        # 11. context["used"] < min_tokens -> "below_min_tokens".
        link.context = {"used": 49_999, "window": 200_000, "pct": 25}
        check(expect_holding=False, expect_reason="below_min_tokens")
        link.context = {"used": 50_000, "window": 200_000, "pct": 25}
        check(expect_holding=True, expect_reason="cold_high_context")

        # 12. Boundary: min_tokens == 0 with context["used"] == 0 holds.
        server.log.append({"type": "setting", "key": "cold_cache_min_tokens", "value": 0})
        link.context = {"used": 0, "window": 200_000, "pct": 0}
        check(expect_holding=True, expect_reason="cold_high_context")


def test_d4_cold_cache_status_exposed_on_board_doing_and_none_on_replay(inproc, monkeypatch):
    """D4: GET /api/board and GET /api/sessions/{name}/doing expose cold_cache_status, and GET /api/board?at= returns None."""
    now_mono = 4000.0
    now_epoch = epoch("2026-12-25T11:20:00.000Z")
    seed_events(
        inproc,
        [
            _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
            _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
            {"type": "setting", "key": "cold_cache_guard", "value": True, "ts": _ts(3)},
        ],
    )
    inproc.start_server()
    server = inproc._server
    link = _cc_link(
        idle_since=now_mono - 420.0,
        last_turn_end_mono=now_mono - 420.0,
        context={"used": 90_000, "window": 200_000, "pct": 45},
    )
    monkeypatch.setattr(server, "link", lambda n: link if n == "w1" else None)
    monkeypatch.setattr(time, "monotonic", lambda: now_mono)
    monkeypatch.setattr(time, "time", lambda: now_epoch)

    board = inproc.get_json("/api/board")
    want = {
        "enabled": True,
        "holding": True,
        "reason": "cold_high_context",
        "min_tokens": 50_000,
        "idle_threshold_seconds": 300,
        "context_used": 90_000,
        "idle_seconds": 420,
        "held_count": 0,
        "held_wakeups": [],
    }
    assert board["sessions"]["w1"]["cold_cache_status"] == want
    assert inproc.get_json("/api/sessions/w1/doing")["cold_cache_status"] == want


# D5: Holding non-urgent alerts, process_ping, and peer FYIs / acks


def test_d5_holding_alerts_process_pings_peer_fyis_and_acks_with_previews(tmp_path, monkeypatch):
    """D5: On a cold guarded session, allowlisted alerts, process_pings, peer FYIs (info reply_required=False), and acks are held without push_peer, ack answers its target immediately, and held_wakeups previews match spec."""
    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 0)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 0)
    with cold_guarded_server(tmp_path, monkeypatch) as (server, _, now_mono, now_epoch):
        sent = _record_delivery(monkeypatch)
        # 1. Queue all 5 holdable board alert kinds and run deliver_alerts -> none sent.
        holdable_board_kinds = ("graph", "summary", "session", "peer_stopped", "role")
        for kind in holdable_board_kinds:
            board_alerts.queue_alert(server, "w1", kind, f"line for {kind}")
        asyncio.run(board_alerts.deliver_alerts(server))
        assert sent.calls == []
        assert [e for e in server.log.events if e["type"] == "alert"] == []
        assert len(server.pending_alerts) == 5
        assert all(isinstance(a.get("ts"), str) and a["ts"] for a in server.pending_alerts)

        # 2. Unnotified process_ping -> held by deliver_process_pings, no process_ping_notified logged.
        server.log.append(_ping_event("g1", sid=W1, key="local:process:1234:10", command="sleep 600", ts=_ts(15)))
        asyncio.run(remote_processes.deliver_process_pings(server))
        assert sent.calls == []
        assert [e for e in server.log.events if e["type"] == "process_ping_notified"] == []

        # 3. Peer FYI (kind="info", reply_required=False) with multi-line >120-char text -> queued, held on deliver_peers.
        long_fyi = "FYI   build\n\tfinished   " + ("x" * 130)
        code, out = asyncio.run(
            say.say(
                server,
                {
                    "from": "w2",
                    "to": "w1",
                    "kind": "info",
                    "text": long_fyi,
                    "card": None,
                    "re": None,
                    "reply_required": False,
                },
                frozenset(),
            )
        )
        assert code == 0 and json.loads(out) == {"id": "m1", "delivery": "queued"}
        assert sent.calls == []
        asyncio.run(say.deliver_peers(server))
        assert sent.calls == []

        # 4. Seed an open info (reply_required=True) from w1 -> w2, then have w2 send an empty-text ack -> queued with message(delivered_ts=None) + peer_queued(requeue=True), target becomes answered immediately.
        server.log.append(peer_message("m_info", "w1", "w2", "info", "status update", _ts(16)))
        code_ack, out_ack = asyncio.run(
            say.say(
                server,
                {"from": "w2", "to": "w1", "kind": "ack", "text": "", "card": None, "re": "m_info"},
                frozenset(),
            )
        )
        ack_reply = json.loads(out_ack)
        assert code_ack == 0 and ack_reply["delivery"] == "queued", (code_ack, out_ack)
        ack_id = ack_reply["id"]
        assert sent.calls == []

        ack_msgs = [e for e in server.log.events if e["type"] == "message" and e.get("id") == ack_id]
        assert len(ack_msgs) == 1 and ack_msgs[0]["delivered_ts"] is None
        ack_pqs = [e for e in server.log.events if e["type"] == "peer_queued" and e.get("id") == ack_id]
        assert len(ack_pqs) == 1 and ack_pqs[0].get("requeue") is True

        # Replied-to message is immediately answered (never overdue even 1 hour later).
        from flotilla.coordination import messages as messages_mod

        rows = {
            r["id"]: r
            for r in messages_mod.flotilla_items(
                server.log.flotilla_messages,
                _iso_from_epoch(now_epoch + 3600),
                closed=server.log.board["closed_messages"],
                redelivered=server.log.board["redelivered"],
            )
        }
        assert rows["m_info"]["state"] == "answered"

        # Empty-text ack with re=None in peer_queue previews as "ack".
        ack2_id = "m_ack_nore"
        server.log.append(queued_peer(ack2_id, "ack", "", _ts(17)))
        asyncio.run(say.deliver_peers(server))
        assert sent.calls == []

        # 5. Inspect cold_cache.status held_count and held_wakeups shape & previews.
        st_val = cold_cache.status(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch)
        assert st_val["holding"] is True
        assert st_val["held_count"] == len(st_val["held_wakeups"]) == 9
        expected_keys = {"category", "kind", "preview", "from", "id", "ts"}
        for item in st_val["held_wakeups"]:
            assert set(item.keys()) == expected_keys, item
            assert "\n" not in item["preview"]
            assert len(item["preview"]) <= 120

        by_id = {it["id"]: it for it in st_val["held_wakeups"] if it["id"] is not None}
        fyi_item = by_id["m1"]
        assert fyi_item["category"] == "peer" and fyi_item["kind"] == "info" and fyi_item["from"] == "w2"
        assert len(fyi_item["preview"]) == 120 and fyi_item["preview"].endswith("…")
        assert fyi_item["preview"].startswith("FYI build finished ")

        assert by_id[ack_id]["category"] == "peer" and by_id[ack_id]["kind"] == "ack"
        assert by_id[ack_id]["preview"] == "ack m_info"
        assert by_id[ack2_id]["preview"] == "ack"

        # Direct preview_text checks.
        assert cold_cache.preview_text("  a\n\tb   c  ") == "a b c"
        trunc = cold_cache.preview_text("a" * 150)
        assert len(trunc) == 120 and trunc == ("a" * 119 + "…")


@pytest.mark.parametrize("case", ["guard_off", "warm_session", "below_min_tokens"])
def test_d5_baseline_delivery_unchanged_when_not_holding(tmp_path, monkeypatch, case):
    """D5: When cold_cache_guard is False (default) or holding is False (warm / below_min_tokens), alerts, process_pings, peer FYIs, and acks deliver immediately."""
    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 0)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 0)
    kwargs = {
        "guard_enabled": case != "guard_off",
        "actual_idle": 60.0 if case == "warm_session" else 420.0,
        "context_used": 10_000 if case == "below_min_tokens" else 120_000,
    }
    with cold_guarded_server(tmp_path, monkeypatch, **kwargs) as (server, _, now_mono, now_epoch):
        sent = _record_delivery(monkeypatch)
        st_val = cold_cache.status(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch)
        assert st_val["holding"] is False
        assert st_val["held_count"] == 0 and st_val["held_wakeups"] == []

        board_alerts.queue_alert(server, "w1", "graph", "graph edge")
        asyncio.run(board_alerts.deliver_alerts(server))
        assert len(sent.ops("peer")) == 1

        server.log.append(_ping_event("g1", sid=W1))
        asyncio.run(remote_processes.deliver_process_pings(server))
        assert len(sent.ops("peer")) == 2
        assert [e["ids"] for e in server.log.events if e["type"] == "process_ping_notified"] == [["g1"]]

        c1, o1 = asyncio.run(
            say.say(
                server,
                {
                    "from": "w2",
                    "to": "w1",
                    "kind": "info",
                    "text": "fyi",
                    "card": None,
                    "re": None,
                    "reply_required": False,
                },
                frozenset(),
            )
        )
        assert c1 == 0 and json.loads(o1)["delivery"] == "peer"
        server.log.append(peer_message("m_info", "w1", "w2", "info", "status update", _ts(16)))
        c2, o2 = asyncio.run(
            say.say(
                server,
                {"from": "w2", "to": "w1", "kind": "ack", "text": "", "card": None, "re": "m_info"},
                frozenset(),
            )
        )
        assert c2 == 0 and json.loads(o2)["delivery"] == "peer", (c2, o2)
        assert len(sent.ops("peer")) == 4


# D6: Urgent items never held and flush held items in one coalesced wake


def _seed_held_mix(server) -> None:
    """Place 3 holdable alerts, 1 process_ping, and 2 held peers (m10 info FYI, m11 ack) on w1."""
    board_alerts.queue_alert(server, "w1", "graph", "You can now message beta.")
    board_alerts.queue_alert(server, "w1", "summary", "beta summary updated.")
    board_alerts.queue_alert(server, "w1", "role", "Role changed to manager.")
    server.log.append(_ping_event("g1", sid=W1, key="local:process:555:10", command="sleep 900", pid=555, ts=_ts(20)))
    server.log.append(queued_peer("m10", "info", "FYI build ok", _ts(21), reply_required=False))
    server.log.append(queued_peer("m11", "ack", "", _ts(22), re="m0"))


def test_d6_coalesced_flush_single_push_peer_dedup_pings_and_peer_order(tmp_path, monkeypatch):
    """D6: Flushing 3 held alerts + 2 process_pings (same key deduped) + 2 peers issues 1 coalesced push_peer for alerts+ping with exact comma-joined kind, logs 1 alert & 1 process_ping_notified covering all ping IDs, then delivers peers in queue order."""
    with cold_guarded_server(tmp_path, monkeypatch) as (server, _, now_mono, now_epoch):
        sent = _record_delivery(monkeypatch)
        _seed_held_mix(server)
        # Add a second ping for the SAME key to verify deduplication in text while both IDs are marked notified.
        server.log.append(
            _ping_event("g2", sid=W1, key="local:process:555:10", command="sleep 900", pid=555, ts=_ts(23))
        )

        result = asyncio.run(cold_cache.flush_held(server, "w1"))
        assert result == {"flushed": 6, "alerts": 4, "peers": 2}

        peer_calls = sent.ops("peer")
        # 1 coalesced alert+ping push_peer + 2 held peers (m10, m11).
        assert len(peer_calls) == 3, peer_calls
        coalesced = peer_calls[0]
        assert coalesced["meta"] == {"kind": "graph,summary,role,process_ping"}
        lines = coalesced["text"].split("\n")
        assert lines[0] == "You can now message beta."
        assert lines[1] == "beta summary updated."
        assert lines[2] == "Role changed to manager."
        assert len(lines) == 4 and "sleep 900" in lines[3]

        # Peers follow in session_peer_queue order: m10 then m11.
        assert [c["meta"].get("id") for c in peer_calls[1:]] == ["m10", "m11"]

        alert_evs = [e for e in server.log.events if e["type"] == "alert"]
        assert len(alert_evs) == 1
        assert alert_evs[0]["kind"] == "graph,summary,role,process_ping"

        notified_evs = [e for e in server.log.events if e["type"] == "process_ping_notified"]
        assert len(notified_evs) == 1
        assert set(notified_evs[0]["ids"]) == {"g1", "g2"}

        st_after = cold_cache.status(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch)
        assert st_after["held_count"] == 0 and st_after["held_wakeups"] == []


@pytest.mark.parametrize(
    "urgent_case",
    [
        "user_send",
        "ask_user_answer",
        "peer_say:ask",
        "peer_say:task",
        "peer_say:info_reply_req",
        "peer_say:answer",
        "peer_say:refuse",
        "peer_say:status",
        "peer_say:blocked",
        "peer_say:done",
        "peer_deliver_peers:ask",
        "board_alert:overdue",
        "board_alert:run",
        "board_alert:delegate",
        "board_alert:child_agent",
        "direct_push:resource",
        "direct_push:oom_kill",
        "direct_push:usage_reset",
        "direct_push:process_stopped",
        "direct_push:file_ping",
        "direct_push:session_start",
        "direct_push:peer_graph",
        "direct_push:session_control",
        "redelivery",
        "subagent_send_main",
    ],
)
def test_d6_every_urgent_path_delivers_immediately_and_flushes_held_items(tmp_path, monkeypatch, urgent_case):
    """D6: Every urgent send, question answer, urgent peer, urgent alert, direct push_peer, redelivery, and main subagent_send bypasses Cold-Cache Guard and flushes all held items in one wake."""
    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 0)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 0)
    with cold_guarded_server(tmp_path, monkeypatch) as (server, _, now_mono, now_epoch):

        def reply(req):
            if req.get("op") == "subagent_send":
                return {"ok": True, "via": "main"}
            return {"ok": True}

        sent = _record_delivery(monkeypatch, reply=reply)
        _seed_held_mix(server)
        assert (
            cold_cache.status(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch)["held_count"] == 6
        )

        if urgent_case == "user_send":
            sends.queue_send(server, W1, "urgent prompt")
            asyncio.run(sends.deliver(server))
            assert len(sent.ops("send")) == 1
        elif urgent_case == "ask_user_answer":
            qid = questions.ask(server, "w1", "Proceed?", None, False)
            questions.answer(server, qid, "Yes")
            asyncio.run(sends.deliver(server))
            assert len(sent.ops("send")) == 1
        elif urgent_case.startswith("peer_say:"):
            sub = urgent_case.split(":", 1)[1]
            kind = "info" if sub == "info_reply_req" else sub
            req = {"from": "w2", "to": "w1", "kind": kind, "text": f"urgent {sub}", "card": None, "re": None}
            if sub == "info_reply_req":
                req["reply_required"] = True
            elif sub == "answer":
                server.log.append(peer_message("m_ask", "w1", "w2", "ask", "which branch?", _ts(17)))
                req["re"] = "m_ask"
                req["reply_required"] = False
            elif sub == "task":
                server.log.append(
                    {
                        "type": "card",
                        "id": "c1",
                        "title": "Urgent task",
                        "spec": None,
                        "by": "w2",
                        "ts": _ts(17),
                    }
                )
                req["card"] = "c1"
            code, out = asyncio.run(say.say(server, req, frozenset()))
            assert code == 0 and json.loads(out)["delivery"] == "peer", (sub, code, out)
        elif urgent_case == "peer_deliver_peers:ask":
            server.log.append(queued_peer("m99", "ask", "queued urgent ask", _ts(25), reply_required=True))
            asyncio.run(say.deliver_peers(server))
            assert any(c["meta"].get("id") == "m99" for c in sent.ops("peer"))
        elif urgent_case.startswith("board_alert:"):
            kind = urgent_case.split(":", 1)[1]
            board_alerts.queue_alert(server, "w1", kind, f"urgent {kind}")
            asyncio.run(board_alerts.deliver_alerts(server))
            assert any(kind in str(c.get("meta", {}).get("kind", "")) for c in sent.ops("peer"))
        elif urgent_case.startswith("direct_push:"):
            kind = urgent_case.split(":", 1)[1]
            ok = asyncio.run(server.push_peer("w1", f"direct {kind}", {"kind": kind}))
            assert ok is True
        elif urgent_case == "redelivery":
            server.log.append(peer_message("m_redel", "w2", "w1", "ask", "redeliver me", _ts(18)))
            server.pending_redeliveries["m_redel"] = {"session": W1}
            asyncio.run(say.deliver_redeliveries(server))
            assert "m_redel" not in server.pending_redeliveries
        elif urgent_case == "subagent_send_main":
            _attach_subagent(server, "conv-1", "a1b2c3d4")
            res = asyncio.run(control.subagent_send(server, "w1", "a1b2c3d4", "check X"))
            assert res["via"] == "main"

        # In every urgent case, all 6 held items were flushed in the same wake.
        st_after = cold_cache.status(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch)
        assert st_after["held_count"] == 0, (urgent_case, st_after)
        assert st_after["held_wakeups"] == [], urgent_case
        assert server.pending_alerts == [], urgent_case
        assert any(
            "graph" in str(c.get("meta", {}).get("kind", ""))
            and "process_ping" in str(c.get("meta", {}).get("kind", ""))
            for c in sent.ops("peer")
        ), (urgent_case, sent.ops("peer"))
        assert any(c.get("meta", {}).get("id") == "m10" for c in sent.ops("peer")), (urgent_case, sent.ops("peer"))


def test_d6_subagent_send_via_hook_does_not_flush_main_held_items(tmp_path, monkeypatch):
    """D6: control.subagent_send is never held; when via == 'hook' it does not wake/flush main agent held items."""
    with cold_guarded_server(tmp_path, monkeypatch) as (server, _, now_mono, now_epoch):
        sent = _record_delivery(monkeypatch, reply=lambda req: {"ok": True, "via": "hook"})
        _attach_subagent(server, "conv-1", "a1b2c3d4")
        _seed_held_mix(server)
        res = asyncio.run(control.subagent_send(server, "w1", "a1b2c3d4", "hook msg"))
        assert res["via"] == "hook"
        assert sent.ops("peer") == []
        assert (
            cold_cache.status(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch)["held_count"] == 6
        )


def test_d6_correlated_run_alert_behind_held_graph_bypasses_batch_and_flushes(tmp_path, monkeypatch):
    """D6: Correlated run alert (with meta['id']) queued behind a held graph alert delivers immediately in its own envelope even with non-zero BATCH_SECONDS, and flushes graph in the same wake."""
    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 60)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 60)
    with cold_guarded_server(tmp_path, monkeypatch) as (server, _, now_mono, now_epoch):
        sent = _record_delivery(monkeypatch)
        board_alerts.queue_alert(server, "w1", "graph", "You can now message beta.")
        board_alerts.queue_alert(
            server,
            "w1",
            "run",
            "Run job failed.",
            meta={"id": "ua1", "state": "failed"},
        )
        asyncio.run(board_alerts.deliver_alerts(server))

        peer_calls = sent.ops("peer")
        assert len(peer_calls) == 2, peer_calls
        assert peer_calls[0]["meta"]["kind"] == "run"
        assert peer_calls[0]["meta"]["id"] == "ua1"
        assert peer_calls[0]["meta"]["state"] == "failed"
        assert peer_calls[0]["text"] == "Run job failed."
        assert peer_calls[1]["meta"] == {"kind": "graph"}
        assert peer_calls[1]["text"] == "You can now message beta."
        assert server.pending_alerts == []


def test_d6_reentrancy_guard_prevents_recursion_and_double_delivery(tmp_path, monkeypatch):
    """D6: server.flushing_wakeups prevents recursive flush_held calls and double delivery, and cleans up on error."""
    with cold_guarded_server(tmp_path, monkeypatch) as (server, _, now_mono, now_epoch):
        assert isinstance(server.flushing_wakeups, set)
        calls: list[dict] = []
        reentered = False

        async def reentrant_runner_call(srv, session, request, *args, **kwargs):
            nonlocal reentered
            calls.append(dict(request))
            if not reentered and request.get("op") == "peer":
                reentered = True
                assert W1 in srv.flushing_wakeups
                # Re-entrant flush_held must be a no-op returning 0.
                nested = await cold_cache.flush_held(srv, "w1")
                assert nested == {"flushed": 0, "alerts": 0, "peers": 0}
            return {"ok": True}

        _patch_runner_call(monkeypatch, reentrant_runner_call)
        _seed_held_mix(server)
        res = asyncio.run(cold_cache.flush_held(server, "w1"))
        assert reentered is True
        assert res == {"flushed": 6, "alerts": 4, "peers": 2}
        assert W1 not in server.flushing_wakeups
        assert len([c for c in calls if c.get("op") == "peer"]) == 3


# D7: Manual flush endpoint POST /api/sessions/{name}/flush-wakeups & disabling guard


def _flush_server(inproc, monkeypatch, peer_text):
    """Start a cold worker holding one process ping and one queued FYI."""
    now_mono = 5000.0
    now_epoch = epoch("2026-12-25T11:30:00.000Z")
    seed_events(
        inproc,
        [
            _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
            _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
            {"type": "setting", "key": "cold_cache_guard", "value": True, "ts": _ts(3)},
            _ping_event("g1", sid=W1, ts=_ts(10)),
            queued_peer("m10", "info", peer_text, _ts(11), reply_required=False),
        ],
    )
    inproc.start_server()
    server = inproc._server
    link = _cc_link(
        idle_since=now_mono - 420.0,
        last_turn_end_mono=now_mono - 420.0,
        context={"used": 100_000, "window": 200_000, "pct": 50},
    )
    monkeypatch.setattr(server, "link", lambda n: link if n == "w1" else None)
    monkeypatch.setattr(time, "monotonic", lambda: now_mono)
    monkeypatch.setattr(time, "time", lambda: now_epoch)
    sent = _record_delivery(monkeypatch)

    return server, sent, now_mono, now_epoch


def test_d7_manual_flush_endpoint_coalesced_and_empty_noop(inproc, monkeypatch):
    """D7: POST /api/sessions/{name}/flush-wakeups flushes 2 alerts + 1 process_ping (1 push_peer) + 1 peer (1 deliver_peer), returning exact counts; second call returns 0s."""
    server, sent, _, _ = _flush_server(inproc, monkeypatch, "FYI done")
    board_alerts.queue_alert(server, "w1", "graph", "edge added")
    board_alerts.queue_alert(server, "w1", "summary", "summary changed")

    code, body = post(inproc, "/api/sessions/w1/flush-wakeups", {})
    assert (code, body) == (200, {"ok": True, "flushed": 4, "alerts": 3, "peers": 1})
    peer_calls = sent.ops("peer")
    assert len(peer_calls) == 2
    assert peer_calls[0]["meta"] == {"kind": "graph,summary,process_ping"}
    assert peer_calls[1]["meta"].get("id") == "m10"
    assert inproc.get_json("/api/board")["sessions"]["w1"]["cold_cache_status"]["held_count"] == 0

    # Calling again with 0 held items returns 200 with 0 counts and makes no runner calls.
    code2, body2 = post(inproc, "/api/sessions/w1/flush-wakeups", {})
    assert (code2, body2) == (200, {"ok": True, "flushed": 0, "alerts": 0, "peers": 0})
    assert len(sent.ops("peer")) == 2


def test_d7_manual_flush_endpoint_404_and_409_conditions(inproc, monkeypatch):
    """D7: flush-wakeups returns 404 for unknown, 409 for screen, and 409 (leaving held items intact) when non-empty held items meet any blocked state."""
    now_mono = 5000.0
    now_epoch = epoch("2026-12-25T11:30:00.000Z")
    seed_events(
        inproc,
        [
            _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
            _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
            _session_new("scr1", "id-scr", conv_id="conv-scr", kind="screen", driver="claude", sec=3),
            _session_state("scr1", conv_id="conv-scr", running=True, status="idle", sec=4),
            {"type": "setting", "key": "cold_cache_guard", "value": True, "ts": _ts(5)},
        ],
    )
    monkeypatch.setenv(
        "FLOTILLA_PROVIDER_INCIDENT_SCOPES",
        json.dumps({"primary": {"members": {W1: "claude"}, "shared_window": "five_hour"}}),
    )
    inproc.start_server()
    server = inproc._server
    link = _cc_link(
        idle_since=now_mono - 420.0,
        last_turn_end_mono=now_mono - 420.0,
        context={"used": 100_000, "window": 200_000, "pct": 50},
    )
    current_link = {"w1": link}
    monkeypatch.setattr(server, "link", lambda n: current_link.get(n))
    monkeypatch.setattr(time, "monotonic", lambda: now_mono)
    monkeypatch.setattr(time, "time", lambda: now_epoch)
    _record_delivery(monkeypatch)

    # 404 unknown, 409 screen.
    assert post(inproc, "/api/sessions/nobody/flush-wakeups", {})[0] == 404
    assert post(inproc, "/api/sessions/scr1/flush-wakeups", {})[0] == 409

    # Seed 1 held alert on w1.
    board_alerts.queue_alert(server, "w1", "graph", "keep me intact")
    sess = server.log.board["sessions"]["w1"]

    def assert_409_intact(label: str):
        c, b = post(inproc, "/api/sessions/w1/flush-wakeups", {})
        assert c == 409, (label, c, b)
        assert len(server.pending_alerts) == 1, (label, server.pending_alerts)

    # Stopped and sleeping.
    sess["running"] = False
    assert_409_intact("stopped")
    sess["hibernated"] = True
    assert_409_intact("sleeping")
    sess["hibernated"] = False
    sess["running"] = True

    # Busy control actions.
    for action in ("reload", "stop", "clear", "restore", "compact", "switch-agent", "hibernate", "wake"):
        server.busy["w1"] = action
        assert_409_intact(f"busy:{action}")
        server.busy.pop("w1", None)

    # Reloading, compact_pending, pending_switches.
    server.reloading.add("w1")
    assert_409_intact("reloading")
    server.reloading.discard("w1")

    server.compact_pending.add("w1")
    assert_409_intact("compact_pending")
    server.compact_pending.discard("w1")

    server.log.pending_switches[W1] = {"phase": "stopping"}
    assert_409_intact("pending_switches")
    server.log.pending_switches.pop(W1, None)

    # Provider-held.
    provider_incidents.observe_failure(server, "primary", "account_hold")
    assert provider_incidents.holding(server, sess) is not None
    assert_409_intact("provider_held")
    server.log.board["open_provider_incidents"].clear()
    assert provider_incidents.holding(server, sess) is None

    # Usage-paused.
    sess["usage_pause"] = {
        "driver": "claude",
        "until": _iso_from_epoch(now_epoch + 600),
        "window": "pause_five_hour_pct",
    }
    assert_409_intact("usage_pause")
    sess["usage_pause"] = None

    # Unlinked runner.
    current_link["w1"] = None
    assert_409_intact("unlinked")
    current_link["w1"] = link

    # Unreachable runner (runner_call returns None).
    _record_delivery(monkeypatch, reply=lambda req: None)
    assert_409_intact("unreachable")
    assert len(server.pending_alerts) == 1


@pytest.mark.parametrize("via", ["board_setting", "session_override"])
def test_d7_disabling_guard_flushes_held_items_on_next_poll(inproc, monkeypatch, via):
    """D7: Disabling Cold-Cache Guard via board setting or per-session override turns holding False so next poll delivers previously held items."""
    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 0)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 0)
    server, sent, now_mono, now_epoch = _flush_server(inproc, monkeypatch, "held fyi")
    board_alerts.queue_alert(server, "w1", "graph", "held graph")
    # While enabled, none deliver.
    asyncio.run(board_alerts.deliver_alerts(server))
    asyncio.run(remote_processes.deliver_process_pings(server))
    asyncio.run(say.deliver_peers(server))
    assert sent.calls == []

    if via == "board_setting":
        assert post(inproc, "/api/settings", {"cold_cache_guard": False})[0] == 200
    else:
        assert post(inproc, "/api/sessions/w1/cold-cache-settings", {"cold_cache_guard": False})[0] == 200

    assert cold_cache.should_hold(server, "w1", server.log.board["sessions"]["w1"], now_mono, now_epoch) is False

    # Next poll delivers all previously held items.
    asyncio.run(board_alerts.deliver_alerts(server))
    asyncio.run(remote_processes.deliver_process_pings(server))
    asyncio.run(say.deliver_peers(server))
    assert len(sent.ops("peer")) == 3
    assert server.pending_alerts == []
    assert [e["ids"] for e in server.log.events if e["type"] == "process_ping_notified"] == [["g1"]]


# D8: auto_reload and auto_hibernate interaction


def test_d8_held_low_urgency_items_do_not_block_auto_reload_or_auto_hibernate(tmp_path, monkeypatch):
    """D8: Held low-urgency alerts, process_pings, peer FYIs, and acks do not block auto_reload or auto_hibernate eligibility or status reasons."""
    with cold_guarded_server(
        tmp_path,
        monkeypatch,
        extra_events=[
            {"type": "setting", "key": "auto_reload", "value": True, "ts": _ts(9)},
            {"type": "setting", "key": "auto_hibernate", "value": True, "ts": _ts(10)},
            {"type": "setting", "key": "auto_hibernate_minutes", "value": 1, "ts": _ts(11)},
        ],
    ) as (server, _, now_mono, now_epoch):
        for kind in ("graph", "summary", "session", "peer_stopped", "role"):
            board_alerts.queue_alert(server, "w1", kind, f"held {kind}")
        server.log.append(_ping_event("g1", sid=W1, ts=_ts(12)))
        server.log.append(queued_peer("m10", "info", "held fyi", _ts(13), reply_required=False))
        server.log.append(queued_peer("m11", "ack", "", _ts(14), re="m0"))
        sess = server.log.board["sessions"]["w1"]
        assert cold_cache.should_hold(server, "w1", sess, now_mono, now_epoch) is True

        assert auto_reload.eligible(server, "w1", sess, now_mono, now_epoch) is True
        ar_st = auto_reload.status(server, "w1", sess, now_mono, now_epoch)
        assert "Pending alert" not in ar_st["reasons"]
        assert "Pending peer message" not in ar_st["reasons"]

        assert auto_hibernate.eligible(server, "w1", sess, now_mono, now_epoch) is True
        ah_st = auto_hibernate.status(server, "w1", sess, now_mono, now_epoch)
        assert "Pending delivery" not in ah_st["reasons"]


@pytest.mark.parametrize(
    "urgent_blocker",
    [
        "user_send",
        "peer:ask",
        "peer:task",
        "peer:answer",
        "alert:overdue",
        "alert:run",
        "alert:delegate",
        "alert:child_agent",
        "process_stop",
        "file_ping",
        "pending_redelivery",
        "subagent_send",
    ],
)
def test_d8_urgent_items_still_block_auto_reload_and_auto_hibernate(tmp_path, monkeypatch, urgent_blocker):
    """D8: Every urgent pending item still blocks both auto_reload.eligible and auto_hibernate.eligible even when Cold-Cache Guard is holding."""
    with cold_guarded_server(
        tmp_path,
        monkeypatch,
        extra_events=[
            {"type": "setting", "key": "auto_reload", "value": True, "ts": _ts(9)},
            {"type": "setting", "key": "auto_hibernate", "value": True, "ts": _ts(10)},
            {"type": "setting", "key": "auto_hibernate_minutes", "value": 1, "ts": _ts(11)},
        ],
    ) as (server, _, now_mono, now_epoch):
        # Hold low-urgency items first; baseline is eligible.
        board_alerts.queue_alert(server, "w1", "graph", "held")
        sess = lambda: server.log.board["sessions"]["w1"]
        assert auto_reload.eligible(server, "w1", sess(), now_mono, now_epoch) is True
        assert auto_hibernate.eligible(server, "w1", sess(), now_mono, now_epoch) is True

        if urgent_blocker == "user_send":
            server.log.append({"type": "user_send", "id": "u1", "to": W1, "text": "go", "ts": _ts(20)})
        elif urgent_blocker.startswith("peer:"):
            kind = urgent_blocker.split(":", 1)[1]
            server.log.append(queued_peer("m50", kind, "urgent", _ts(20), reply_required=kind != "answer"))
        elif urgent_blocker.startswith("alert:"):
            kind = urgent_blocker.split(":", 1)[1]
            board_alerts.queue_alert(server, "w1", kind, f"urgent {kind}")
        elif urgent_blocker == "process_stop":
            server.log.append(
                {
                    "type": "process_stop",
                    "id": "ps1",
                    "session": W1,
                    "host": None,
                    "kind": "process",
                    "pid": 999,
                    "command": "sleep 600",
                    "ts": _ts(20),
                }
            )
        elif urgent_blocker == "file_ping":
            server.log.append(
                {
                    "type": "file_ping",
                    "id": "f1",
                    "key": "k1",
                    "session": W1,
                    "path": "/tmp/big.bin",
                    "size_bytes": 1024,
                    "written_ts": _ts(19),
                    "ts": _ts(20),
                }
            )
        elif urgent_blocker == "pending_redelivery":
            server.pending_redeliveries["m_rd"] = {"session": W1}
        elif urgent_blocker == "subagent_send":
            server.log.append(
                {
                    "type": "subagent_send",
                    "id": "s1",
                    "session": W1,
                    "agent": "ag1",
                    "text": "go",
                    "via": "hook",
                    "ts": _ts(20),
                }
            )

        assert auto_reload.eligible(server, "w1", sess(), now_mono, now_epoch) is False, urgent_blocker
        assert auto_hibernate.eligible(server, "w1", sess(), now_mono, now_epoch) is False, urgent_blocker


def test_d8_sleeping_guarded_high_context_suppresses_process_ping_wake_loop(tmp_path, monkeypatch):
    """D8: Sleeping guarded high-context session suppresses process_ping wakes (no ensure_awake call), while urgent work still wakes it."""
    now_epoch = epoch("2026-12-25T11:30:00.000Z")
    with policy_server(
        tmp_path,
        [
            _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
            _session_state("w1", conv_id="conv-1", running=False, status="unknown", sec=2),
            {"type": "session_hibernated", "session": W1, "hibernated": True, "reason": "idle", "ts": _ts(3)},
            {"type": "setting", "key": "cold_cache_guard", "value": True, "ts": _ts(4)},
            {"type": "setting", "key": "cold_cache_min_tokens", "value": 50_000, "ts": _ts(5)},
            _ping_event("g1", sid=W1, ts=_ts(6)),
        ],
        prefix="cc-sleep-",
    ) as (server):
        # Provide high context via transcript (sleeping session has no live RunnerLink).
        _attach_transcript(
            server,
            "conv-1",
            [assistant(_iso_from_epoch(now_epoch - 900.0), "m1", [text("hi")], usage(20_000, 100, 40_000, 0))],
        )
        sess = server.log.board["sessions"]["w1"]
        assert cold_cache.suppresses_sleep_wake(server, "w1", sess) is True
        assert auto_hibernate._waking_reason(server, "w1", sess) is None

        wakes: list[tuple] = []
        monkeypatch.setattr(auto_hibernate, "ensure_awake", lambda srv, name, **kw: wakes.append((name, kw)))
        asyncio.run(remote_processes.deliver_process_pings(server))
        assert wakes == []

        # Guard off -> does not suppress sleep wake.
        assert cold_cache.suppresses_sleep_wake(server, "w1", {**sess, "cold_cache_guard": False}) is False

        # Urgent work STILL returns a waking reason:
        # 1. user_send
        server.log.append({"type": "user_send", "id": "u1", "to": W1, "text": "wake", "ts": _ts(10)})
        assert auto_hibernate._waking_reason(server, "w1", sess) is not None
        server.log.append({"type": "user_send_state", "id": "u1", "state": "cancelled", "ts": _ts(11)})
        assert auto_hibernate._waking_reason(server, "w1", sess) is None

        # 2. urgent peer ask
        server.log.append(queued_peer("m_ask", "ask", "urgent?", _ts(12), reply_required=True))
        assert auto_hibernate._waking_reason(server, "w1", sess) is not None
        server.log.board["peer_queue"].pop("m_ask", None)

        # 3. urgent alert (run / child_agent)
        for kind in ("run", "child_agent"):
            board_alerts.queue_alert(server, "w1", kind, f"urgent {kind}")
            assert auto_hibernate._waking_reason(server, "w1", sess) is not None, kind
            server.pending_alerts.clear()

        # 4. file_ping
        server.log.append(
            {
                "type": "file_ping",
                "id": "f1",
                "key": "k1",
                "session": W1,
                "path": "/tmp/a.bin",
                "size_bytes": 100,
                "written_ts": _ts(13),
                "ts": _ts(14),
            }
        )
        assert auto_hibernate._waking_reason(server, "w1", sess) is not None
        server.log.append({"type": "file_ping_notified", "ids": ["f1"], "ts": _ts(15)})
        assert auto_hibernate._waking_reason(server, "w1", sess) is None

        # 5. usage_reset (due auto_continue plan)
        with monkeypatch.context() as mp:
            mp.setattr(
                auto_continue,
                "session_plan",
                lambda srv, name, session, now: {"state": "due", "resets_at": _ts(10), "limit": "five_hour"},
            )
            assert auto_hibernate._waking_reason(server, "w1", sess) == "usage_reset"


def test_d8_held_items_survive_auto_reload_and_session_rename(tmp_path, monkeypatch):
    """D8: Held pending_alerts, process_pings, and peer FYIs/acks are keyed by stable ID and survive auto_reload and session_rename."""
    with cold_guarded_server(tmp_path, monkeypatch) as (server, links, now_mono, now_epoch):
        _record_delivery(monkeypatch)
        _seed_held_mix(server)
        # Simulate auto_reload + session_rename.
        server.log.append(
            {
                "type": "session_auto_reload",
                "session": W1,
                "name": "w1",
                "session_id": "conv-1",
                "from_commit": A,
                "commit": B,
                "ts": _ts(30),
            }
        )
        server.log.append({"type": "session_rename", "old": "w1", "new": "w1_new", "ts": _ts(31)})
        links["w1_new"] = links.pop("w1")

        sess = server.log.board["sessions"]["w1_new"]
        st_val = cold_cache.status(server, "w1_new", sess, now_mono, now_epoch)
        assert st_val["held_count"] == 6

        res = asyncio.run(cold_cache.flush_held(server, "w1_new"))
        assert res == {"flushed": 6, "alerts": 4, "peers": 2}
        assert cold_cache.status(server, "w1_new", sess, now_mono, now_epoch)["held_count"] == 0


# D9: Property tests (Hypothesis)


@given(
    idle_a=st.floats(min_value=0.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
    idle_b=st.floats(min_value=0.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
    ttl=st.integers(min_value=1, max_value=86_400),
    ttl_source=st.sampled_from(["default", "1h"]),
)
def test_d9_property_warmth_bounds_and_monotonicity(idle_a, idle_b, ttl, ttl_source):
    """D9 (property 1): compute_warmth satisfies exact state, remaining_seconds bounds, and monotonicity in idle_seconds."""
    lo, hi = (idle_a, idle_b) if idle_a <= idle_b else (idle_b, idle_a)
    w_lo = cold_cache.compute_warmth(lo, ttl, ttl_source=ttl_source)
    w_hi = cold_cache.compute_warmth(hi, ttl, ttl_source=ttl_source)

    for raw, w in ((lo, w_lo), (hi, w_hi)):
        expected_idle = int(raw)
        assert w["idle_seconds"] == expected_idle
        assert w["ttl_seconds"] == ttl
        assert w["ttl_source"] == ttl_source
        assert w["state"] == ("warm" if expected_idle < ttl else "cold")
        assert w["remaining_seconds"] == max(0, ttl - expected_idle)
        assert 0 <= w["remaining_seconds"] <= ttl

    assert w_lo["remaining_seconds"] >= w_hi["remaining_seconds"]


_URGENT_ALERT_KINDS = (
    "overdue",
    "run",
    "delegate",
    "child_agent",
    "resource",
    "oom_kill",
    "usage_reset",
    "process_stopped",
    "file_ping",
    "session_start",
    "peer_graph",
    "session_control",
)
_HOLDABLE_BOARD_KINDS = tuple(sorted(cold_cache.HOLDABLE_ALERT_KINDS - {"process_ping"}))


@given(
    alert_kinds=st.lists(
        st.sampled_from((*sorted(cold_cache.HOLDABLE_ALERT_KINDS), *_URGENT_ALERT_KINDS, None, "unknown_future_kind")),
        min_size=1,
        max_size=12,
    ),
    peer_specs=st.lists(
        st.tuples(st.sampled_from(say.KINDS), st.sampled_from((True, False, None))),
        min_size=1,
        max_size=12,
    ),
    held_alerts=st.lists(st.sampled_from(_HOLDABLE_BOARD_KINDS), min_size=0, max_size=6),
    ping_count=st.integers(min_value=0, max_value=4),
)
def test_d9_property_classification_safety_and_coalescing_partition(alert_kinds, peer_specs, held_alerts, ping_count):
    """D9 (property 2): Urgent alert kinds and urgent peer envelopes are never holdable; flushing N holdable alerts + M distinct-key process_pings issues 1 push_peer preserving every line in order with zero drops/duplicates."""
    for kind in alert_kinds:
        want = kind in cold_cache.HOLDABLE_ALERT_KINDS
        assert cold_cache.is_holdable_alert_kind(kind) is want, kind
        if kind in _URGENT_ALERT_KINDS or kind is None or kind == "unknown_future_kind":
            assert cold_cache.is_holdable_alert_kind(kind) is False, kind

    for kind, rr in peer_specs:
        env = {"kind": kind, "reply_required": rr, "text": "hello"}
        want_peer = kind == "ack" or (kind == "info" and rr is False)
        assert cold_cache.is_holdable_peer(env) is want_peer, env

    if not held_alerts and ping_count == 0:
        return

    with tempfile.TemporaryDirectory(prefix="prop-cc-") as td:
        tmp = Path(td)
        server, home = _make_server(
            tmp,
            [
                _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
                _session_state("w1", conv_id="conv-1", running=True, status="idle", sec=2),
                {"type": "setting", "key": "cold_cache_guard", "value": True, "ts": _ts(3)},
            ],
            prefix="pcc-",
        )
        try:
            now_mono = 5000.0
            link = _cc_link(
                idle_since=now_mono - 420.0,
                last_turn_end_mono=now_mono - 420.0,
                context={"used": 100_000, "window": 200_000, "pct": 50},
            )
            server.link = lambda n: link if n == "w1" else None
            calls: list[dict] = []

            async def fake_push_peer(name, text_val, meta):
                calls.append({"name": name, "text": text_val, "meta": dict(meta)})
                return True

            server.push_peer = fake_push_peer

            expected_markers: list[str] = []
            for idx, kind in enumerate(held_alerts):
                marker = f"ALERT-LINE-{idx}-{kind}"
                board_alerts.queue_alert(server, "w1", kind, marker)
                expected_markers.append(marker)

            ping_ids: list[str] = []
            for idx in range(ping_count):
                pid_id = f"gp{idx}"
                cmd = f"sleep-unique-{idx}"
                ping_ids.append(pid_id)
                server.log.append(
                    _ping_event(
                        pid_id,
                        sid=W1,
                        key=f"local:process:{2000 + idx}:10",
                        command=cmd,
                        pid=2000 + idx,
                        ts=_ts(10 + idx),
                    )
                )
                expected_markers.append(cmd)

            res = asyncio.run(cold_cache.flush_held(server, "w1"))
            assert len(calls) == 1, calls
            assert res == {
                "flushed": len(held_alerts) + ping_count,
                "alerts": len(held_alerts) + ping_count,
                "peers": 0,
            }

            lines = calls[0]["text"].split("\n")
            assert len(lines) == len(expected_markers), (lines, expected_markers)
            for line, marker in zip(lines, expected_markers, strict=True):
                assert marker in line, (line, marker)

            assert server.pending_alerts == []
            notified = [e for e in server.log.events if e["type"] == "process_ping_notified"]
            if ping_count > 0:
                assert len(notified) == 1
                assert set(notified[0]["ids"]) == set(ping_ids)
            else:
                assert notified == []
        finally:
            shutil.rmtree(home, ignore_errors=True)


@given(
    guard=st.booleans(),
    min_tokens=st.integers(min_value=0, max_value=1_000_000),
    idle_secs=st.integers(min_value=1, max_value=86_400),
    override=st.one_of(st.none(), st.booleans()),
    renames=st.lists(st.sampled_from(["w1", "w2", "w3", "alpha", "beta"]), min_size=0, max_size=8),
)
def test_d9_property_settings_and_rename_round_trip(guard, min_tokens, idle_secs, override, renames):
    """D9 (property 3): fold(resolve_renames(events)) preserves all Cold-Cache Guard settings, per-session overrides across renames, and effective_enabled."""
    events: list[dict] = [
        _session_new("w1", W1, conv_id="conv-1", driver="claude", sec=1),
        {"type": "setting", "key": "cold_cache_guard", "value": guard, "ts": _ts(2)},
        {"type": "setting", "key": "cold_cache_min_tokens", "value": min_tokens, "ts": _ts(3)},
        {"type": "setting", "key": "cold_cache_idle_seconds", "value": idle_secs, "ts": _ts(4)},
        {"type": "session_cold_cache_settings", "session": W1, "cold_cache_guard": override, "ts": _ts(5)},
    ]
    cur = "w1"
    for idx, target in enumerate(renames, start=6):
        if target != cur:
            events.append({"type": "session_rename", "old": cur, "new": target, "ts": _ts(idx)})
            cur = target

    board = fold(resolve_renames([dict(e) for e in events]))
    assert board["settings"]["cold_cache_guard"] is guard
    assert board["settings"]["cold_cache_min_tokens"] == min_tokens
    assert board["settings"]["cold_cache_idle_seconds"] == idle_secs
    assert cold_cache.effective_thresholds(board) == (min_tokens, idle_secs)

    sess = board["sessions"][cur]
    assert sess["id"] == W1
    assert sess["cold_cache_guard"] is override
    expected_eff = guard if override is None else override
    assert cold_cache.effective_enabled(board, sess) is expected_eff


# D10, D11, D12: Frontend TS/SSR, dev/mock.ts, and docs checks


@needs_node
def test_d10_format_cache_warmth_badge_summary_and_flush_action_ssr():
    """D10: formatCacheWarmth returns exact strings; CacheWarmthBadge renders null/warm/cold/tooltip/Flush held (N) calling POST /flush-wakeups; ColdCacheStatusSummary renders status/reason/previews/Deliver now."""
    got = _run_ssr_node(
        r"""
const h = React.createElement;
const fetches = [];
const fetchImpl = async (url, init = {}) => {
  const parsed = typeof init.body === "string" ? JSON.parse(init.body) : null;
  fetches.push({ url: String(url), method: init.method || "GET", body: parsed });
  const resp = { ok: true, flushed: 2, alerts: 1, peers: 1 };
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => resp,
    text: async () => JSON.stringify(resp),
  };
};
const capturedButtons = [];
const load = makeLoader({ fetchImpl, onButton: (b) => capturedButtons.push(b) });
const model = load(path.join(FRONTEND, "src/entities/sessions/model.ts"));
const cells = load(path.join(FRONTEND, "src/entities/sessions/cells.tsx"));

const mkWarmth = (state, rem, ttl = 300, src = "default") => ({
  state,
  idle_seconds: state === "cold" ? ttl + 120 : ttl - rem,
  ttl_seconds: ttl,
  remaining_seconds: rem,
  ttl_source: src,
});

const fmt = {
  cold: cells.formatCacheWarmth(mkWarmth("cold", 0)),
  w45: cells.formatCacheWarmth(mkWarmth("warm", 45)),
  w60: cells.formatCacheWarmth(mkWarmth("warm", 60)),
  w180: cells.formatCacheWarmth(mkWarmth("warm", 180)),
  w300: cells.formatCacheWarmth(mkWarmth("warm", 300)),
  w3000: cells.formatCacheWarmth(mkWarmth("warm", 3000, 3600, "1h")),
  w3600: cells.formatCacheWarmth(mkWarmth("warm", 3600, 3600, "1h")),
  w5400: cells.formatCacheWarmth(mkWarmth("warm", 5400, 7200, "1h")),
};

const heldStatus = {
  enabled: true,
  holding: true,
  reason: "cold_high_context",
  min_tokens: 50000,
  idle_threshold_seconds: 300,
  context_used: 120000,
  idle_seconds: 420,
  held_count: 2,
  held_wakeups: [
    { category: "alert", kind: "graph", preview: "You can now message beta.", from: null, id: null, ts: "2026-12-25T10:00:00.000Z" },
    { category: "peer", kind: "info", preview: "FYI build finished", from: "alpha", id: "m10", ts: "2026-12-25T10:01:00.000Z" },
  ],
};
const emptyStatus = { ...heldStatus, holding: false, reason: "warm", held_count: 0, held_wakeups: [] };

const nullBadge = ReactDOMServer.renderToStaticMarkup(
  h(cells.CacheWarmthBadge, { warmth: null, coldCache: null, name: "w1" })
);
const undefZeroBadge = ReactDOMServer.renderToStaticMarkup(
  h(cells.CacheWarmthBadge, { warmth: undefined, coldCache: emptyStatus, name: "w1" })
);
const warmBadge = ReactDOMServer.renderToStaticMarkup(
  h(cells.CacheWarmthBadge, { warmth: mkWarmth("warm", 180), coldCache: emptyStatus, name: "w1" })
);
capturedButtons.length = 0;
const coldHeldBadge = ReactDOMServer.renderToStaticMarkup(
  h(cells.CacheWarmthBadge, { warmth: mkWarmth("cold", 0), coldCache: heldStatus, name: "w1", refresh: () => {} })
);
const flatText = (node) => {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(flatText).join("");
  if (typeof node === "object" && node.props) return flatText(node.props.children);
  return "";
};
const flushBtn = capturedButtons.find((b) => flatText(b.children).includes("Flush held (2)"));
if (flushBtn && typeof flushBtn.onClick === "function") {
  await flushBtn.onClick({ stopPropagation() {}, preventDefault() {} });
}

const summaryHeld = ReactDOMServer.renderToStaticMarkup(
  h(cells.ColdCacheStatusSummary, { status: heldStatus, name: "w1", refresh: () => {} })
);
const summaryEmpty = ReactDOMServer.renderToStaticMarkup(
  h(cells.ColdCacheStatusSummary, { status: emptyStatus, name: "w1", refresh: () => {} })
);

const flushRes = await model.flushWakeups("w1", new AbortController().signal);

console.log(JSON.stringify({
  fmt,
  nullBadge,
  undefZeroBadge,
  warmBadge,
  coldHeldBadge,
  summaryHeld,
  summaryEmpty,
  flushRes,
  fetches,
  hadFlushBtnClick: Boolean(flushBtn && typeof flushBtn.onClick === "function"),
}));
"""
    )

    assert got["fmt"] == {
        "cold": "cold",
        "w45": "warm <1m",
        "w60": "warm 1m",
        "w180": "warm 3m",
        "w300": "warm 5m",
        "w3000": "warm 50m",
        "w3600": "warm 1h",
        "w5400": "warm 1h 30m",
    }
    assert got["nullBadge"] == ""
    assert got["undefZeroBadge"] == ""
    assert "warm 3m" in got["warmBadge"]
    assert "Flush held" not in got["warmBadge"]

    assert "cold" in got["coldHeldBadge"]
    assert "Flush held (2)" in got["coldHeldBadge"]
    assert "You can now message beta." in got["coldHeldBadge"]
    assert "FYI build finished" in got["coldHeldBadge"]

    assert "Deliver now" in got["summaryHeld"]
    assert "You can now message beta." in got["summaryHeld"]
    assert "FYI build finished" in got["summaryHeld"]
    assert "Deliver now" not in got["summaryEmpty"]

    assert got["hadFlushBtnClick"] is True
    assert got["flushRes"] == {"ok": True, "flushed": 2, "alerts": 1, "peers": 1}
    assert got["fetches"] == [
        {"url": "/api/sessions/w1/flush-wakeups", "method": "POST", "body": {}},
        {"url": "/api/sessions/w1/flush-wakeups", "method": "POST", "body": {}},
    ]


@needs_node
def test_d10_session_view_and_doing_panel_mount_warmth_and_cold_cache_guard():
    """D10: SessionView renders CacheWarmthBadge beside ContextBar/WeeklyShareBadge in both desktop and narrow Details; DoingPanel renders Cold-Cache Guard with ColdCacheStatusSummary inside Automation."""
    sessions = SRC / "entities" / "sessions"
    assert "useSessionHeader" in (sessions / "SessionView.tsx").read_text(encoding="utf-8")
    header = (sessions / "view" / "SessionHeader.tsx").read_text(encoding="utf-8")
    assert "useSessionDetails(" in header
    details = (sessions / "view" / "SessionDetails.tsx").read_text(encoding="utf-8")
    assert re.search(
        r"<Cells\.ContextBar\b[^>]*/>\s*<Cells\.WeeklyShareBadge\b[^>]*/>\s*<Cells\.CacheWarmthBadge\b",
        details,
    )
    assert "{!narrow && context}" in header
    assert re.search(r"\{narrow && \(.*?\{context\}", details, re.S)

    # Render DoingPanel via SSR with cold_cache_status holding wakeups inside Automation.
    dp_src = (SRC / "entities" / "sessions" / "DoingPanel.tsx").read_text(encoding="utf-8")
    assert "ColdCacheStatusSummary" in dp_src
    assert "Cold-Cache Guard" in dp_src

    got = _run_ssr_node(
        r"""
const h = React.createElement;
const heldStatus = {
  enabled: true,
  holding: true,
  reason: "cold_high_context",
  min_tokens: 50000,
  idle_threshold_seconds: 300,
  context_used: 120000,
  idle_seconds: 420,
  held_count: 1,
  held_wakeups: [
    { category: "alert", kind: "graph", preview: "You can now message beta.", from: null, id: null, ts: "2026-12-25T10:00:00.000Z" },
  ],
};
const doingData = {
  activity: null,
  tasks: [],
  subagents: [],
  background_tasks: [],
  movable_tools: [],
  runs: [],
  jobs: [],
  auto_reload_status: { state: "current", enabled: true, pending_changes: [], change_details: [], reasons: [], next_in_seconds: null, idle_seconds: 420, idle_threshold_seconds: 360 },
  auto_hibernate_status: { state: "disabled", enabled: false, reasons: [], next_in_seconds: null, idle_seconds: 420, idle_threshold_seconds: 14400 },
  cold_cache_status: heldStatus,
  cache_warmth: { state: "cold", idle_seconds: 420, ttl_seconds: 300, remaining_seconds: 0, ttl_source: "default" },
  mcp_activity: { attached: [], counts: {}, recent: [] },
};
const boardState = {
  board: { data: { sessions: { w1: { name: "w1", running: true, driver: "claude", status: "idle", kind: "sdk", capabilities: {}, cold_cache_status: heldStatus } } }, loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const load = makeLoader({
  boardUiOpts: { resourceData: doingData },
  moduleMocks: {
    "/src/ui/board/resource.ts": {
      usePolledResource: (_read, { intervalMs }) => ({
        resource: { data: doingData, loading: false, error: null },
        polling: { refresh: boardState.refresh, settled: async () => {} },
        intervalMs,
      }),
    },
    "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
    "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
    "/src/app/tabs.tsx": { usePageActive: () => true },
    "/src/app/tabs.ts": { usePageActive: () => true },
    "/src/app/router.tsx": { Link: ({ children }) => h("a", {}, children), sessionPath: (n) => `/sessions/${n}` },
    "/src/app/router.ts": { Link: ({ children }) => h("a", {}, children), sessionPath: (n) => `/sessions/${n}` },
  },
});
const { DoingPanel } = load(path.join(FRONTEND, "src/entities/sessions/DoingPanel.tsx"));
const html = ReactDOMServer.renderToStaticMarkup(
  h(DoingPanel, {
    name: "w1",
    enabled: true,
  })
);
console.log(JSON.stringify({ html }));
"""
    )
    html = got["html"]
    assert "Cold-Cache Guard" in html, html
    assert "You can now message beta." in html, html
    assert "Deliver now" in html, html


@needs_node
def test_d11_settings_page_session_dialog_and_session_settings_helpers():
    """D11: SettingsPage renders Cold-Cache Guard controls with exact aria-labels; SessionSettingsDialog renders tri-state OverrideRadio + ColdCacheStatusSummary; sessionSettings.ts handles cold_cache_guard draft/changed/pills; setColdCacheSettings posts properly."""
    got = _run_ssr_node(
        r"""
const h = React.createElement;
const fetches = [];
const fetchImpl = async (url, init = {}) => {
  const parsed = typeof init.body === "string" ? JSON.parse(init.body) : null;
  fetches.push({ url: String(url), method: init.method || "GET", body: parsed });
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => parsed,
    text: async () => JSON.stringify(parsed),
  };
};
const settingsData = {
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 240,
  cold_cache_guard: false,
  cold_cache_min_tokens: 50000,
  cold_cache_idle_seconds: 300,
  delegate_agy: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_stop_session: "ask",
  manager_hibernate_session: "ask",
  manager_reload_session: "ask",
  manager_rename_session: "ask",
  manager_edit_graph: "ask",
};
const boardState = {
  board: {
    data: {
      sessions: {},
      settings: settingsData,
      cold_cache_guard: false,
      cold_cache_min_tokens: 50000,
      cold_cache_idle_seconds: 300,
    },
    loading: false,
    error: null,
  },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
};

const load = makeLoader({ fetchImpl, boardUiOpts: { resourceData: settingsData }, moduleMocks: sharedMocks });
const model = load(path.join(FRONTEND, "src/entities/sessions/model.ts"));
const ss = load(path.join(FRONTEND, "src/entities/sessions/sessionSettings.ts"));
const { SettingsPage } = load(path.join(FRONTEND, "src/entities/settings/SettingsPage.tsx"));

const ac = new AbortController();
const rTrue = await model.setColdCacheSettings("w1", true, ac.signal);
const rFalse = await model.setColdCacheSettings("w1", false, ac.signal);
const rNull = await model.setColdCacheSettings("w1", null, ac.signal);

const pillsOn = ss.activeOverridePills({ cold_cache_guard: true });
const pillsOff = ss.activeOverridePills({ cold_cache_guard: false });
const pillsNull = ss.activeOverridePills({ cold_cache_guard: null });
const baseDraft = {
  guardrails: null,
  compact_context_tokens: null,
  auto_continue: null,
  continue_week_left_pct: null,
  auto_reload: null,
  auto_hibernate: null,
  auto_hibernate_minutes: null,
  cold_cache_guard: null,
  delegate_agy: null,
  codebase_memory: null,
  rtk_filter: null,
  native_spawn: null,
  native_auto_compact: null,
  new_message_alert: null,
  new_message_alert_minutes: null,
  redirect_questions_to_manager: null,
  redirect_approvals_to_manager: null,
};
const changed = ss.changedSettingKeys(baseDraft, { ...baseDraft, cold_cache_guard: true });

const settingsHtml = ReactDOMServer.renderToStaticMarkup(h(SettingsPage, { initialSection: "lifecycle" }));

const loadDialog = makeLoader({
  boardUiOpts: { resourceData: { ...settingsData, drivers: { claude: {} } } },
  moduleMocks: sharedMocks,
});
const { SessionSettingsDialog } = loadDialog(path.join(FRONTEND, "src/entities/sessions/SessionSettingsDialog.tsx"));
const dialogHtml = ReactDOMServer.renderToStaticMarkup(
  h(SessionSettingsDialog, {
    session: {
      name: "w1",
      id: "id-w1",
      kind: "sdk",
      driver: "claude",
      role: "worker",
      running: true,
      status: "idle",
      capabilities: { peer_input: true },
      cold_cache_guard: null,
      cold_cache_status: {
        enabled: true,
        holding: true,
        reason: "cold_high_context",
        min_tokens: 50000,
        idle_threshold_seconds: 300,
        context_used: 120000,
        idle_seconds: 420,
        held_count: 1,
        held_wakeups: [
          { category: "alert", kind: "graph", preview: "Edge added", from: null, id: null, ts: "2026-12-25T10:00:00.000Z" },
        ],
      },
      context: { used: 120000, window: 200000, pct: 60 },
    },
    refresh: async () => {},
    onClose: () => {},
  })
);

console.log(JSON.stringify({
  rTrue, rFalse, rNull, fetches, pillsOn, pillsOff, pillsNull, changed, settingsHtml, dialogHtml,
}));
"""
    )

    assert got["rTrue"] == {"cold_cache_guard": True}
    assert got["rFalse"] == {"cold_cache_guard": False}
    assert got["rNull"] == {"cold_cache_guard": None}
    assert got["fetches"] == [
        {"url": "/api/sessions/w1/cold-cache-settings", "method": "POST", "body": {"cold_cache_guard": True}},
        {"url": "/api/sessions/w1/cold-cache-settings", "method": "POST", "body": {"cold_cache_guard": False}},
        {"url": "/api/sessions/w1/cold-cache-settings", "method": "POST", "body": {"cold_cache_guard": None}},
    ]
    assert [p["label"] for p in got["pillsOn"]] == ["Cold-cache guard: on"]
    assert [p["label"] for p in got["pillsOff"]] == ["Cold-cache guard: off"]
    assert got["pillsNull"] == []
    assert "cold_cache_guard" in got["changed"]

    assert 'aria-label="Cold-Cache Guard"' in got["settingsHtml"], got["settingsHtml"]
    assert 'aria-label="Cold-Cache Guard minimum context tokens"' in got["settingsHtml"], got["settingsHtml"]
    assert 'aria-label="Cold-Cache Guard idle seconds"' in got["settingsHtml"], got["settingsHtml"]

    assert "Cold-Cache Guard" in got["dialogHtml"], got["dialogHtml"]
    assert "Board default (Off)" in got["dialogHtml"], got["dialogHtml"]
    assert "Deliver now" in got["dialogHtml"], got["dialogHtml"]
    assert "Edge added" in got["dialogHtml"], got["dialogHtml"]

    dialog_src = (SRC / "entities" / "sessions" / "SessionSettingsDialog.tsx").read_text(encoding="utf-8")
    assert "setColdCacheSettings" in dialog_src


@needs_node
def test_d12_dev_mock_serves_cold_cache_fields_and_routes():
    """D12: frontend/dev/mock.ts serves Cold-Cache Guard settings, board/doing warmth & status fields, /cold-cache-settings, and /flush-wakeups."""
    got = _run_ssr_node(
        r"""
const load = makeLoader();
const { mockApi } = load(path.join(FRONTEND, "dev/mock.ts"));
let middleware = null;
mockApi().configureServer({ middlewares: { use: (fn) => { middleware = fn; } } });

function callMock(method, url, bodyObj) {
  return new Promise((resolve) => {
    const req = {
      method,
      url,
      headers: { "content-type": "application/json" },
      async *[Symbol.asyncIterator]() {
        if (bodyObj !== undefined) yield Buffer.from(JSON.stringify(bodyObj));
      },
      on(ev, cb) {
        if (ev === "data" && bodyObj !== undefined) cb(Buffer.from(JSON.stringify(bodyObj)));
        if (ev === "end") cb();
      },
    };
    const res = {
      statusCode: 0,
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      end(payload) {
        const text = payload ? String(payload) : "";
        let json = null;
        try { json = JSON.parse(text); } catch {}
        resolve({ status: this.statusCode || 200, json, text });
      },
    };
    middleware(req, res, () => resolve({ status: 404, json: null, text: "next" }));
  });
}

const s0 = await callMock("GET", "/api/settings");
const b0 = await callMock("GET", "/api/board");
const names = Object.keys(b0.json.sessions);
const target = names.find((n) => (b0.json.sessions[n].cold_cache_status?.held_count ?? 0) > 0) || names[0];
const d0 = await callMock("GET", `/api/sessions/${target}/doing`);
const s1 = await callMock("POST", "/api/settings", { cold_cache_guard: true, cold_cache_min_tokens: 60000, cold_cache_idle_seconds: 400 });
const b1 = await callMock("GET", "/api/board");
const ov1 = await callMock("POST", `/api/sessions/${target}/cold-cache-settings`, { cold_cache_guard: false });
const b2 = await callMock("GET", "/api/board");
const ov2 = await callMock("POST", `/api/sessions/${target}/cold-cache-settings`, { cold_cache_guard: null });
const fl = await callMock("POST", `/api/sessions/${target}/flush-wakeups`, {});
const b3 = await callMock("GET", "/api/board");

console.log(JSON.stringify({
  s0: { g: s0.json?.cold_cache_guard, m: s0.json?.cold_cache_min_tokens, i: s0.json?.cold_cache_idle_seconds },
  b0Top: { g: b0.json?.cold_cache_guard, m: b0.json?.cold_cache_min_tokens, i: b0.json?.cold_cache_idle_seconds },
  b0SessKeys: {
    hasGuard: Object.prototype.hasOwnProperty.call(b0.json.sessions[target], "cold_cache_guard"),
    hasWarmth: Object.prototype.hasOwnProperty.call(b0.json.sessions[target], "cache_warmth"),
    hasStatus: Object.prototype.hasOwnProperty.call(b0.json.sessions[target], "cold_cache_status"),
  },
  d0Keys: {
    hasWarmth: Object.prototype.hasOwnProperty.call(d0.json || {}, "cache_warmth"),
    hasStatus: Object.prototype.hasOwnProperty.call(d0.json || {}, "cold_cache_status"),
  },
  s1: { status: s1.status, g: s1.json?.cold_cache_guard, m: s1.json?.cold_cache_min_tokens, i: s1.json?.cold_cache_idle_seconds },
  b1Top: { g: b1.json?.cold_cache_guard, m: b1.json?.cold_cache_min_tokens, i: b1.json?.cold_cache_idle_seconds },
  ov1: { status: ov1.status, json: ov1.json, sessVal: b2.json.sessions[target].cold_cache_guard },
  ov2: { status: ov2.status, json: ov2.json },
  fl: { status: fl.status, json: fl.json, heldAfter: b3.json.sessions[target].cold_cache_status?.held_count },
}));
"""
    )

    assert got["s0"] == {"g": False, "m": 50_000, "i": 300}
    assert got["b0Top"] == {"g": False, "m": 50_000, "i": 300}
    assert got["b0SessKeys"] == {"hasGuard": True, "hasWarmth": True, "hasStatus": True}
    assert got["d0Keys"] == {"hasWarmth": True, "hasStatus": True}
    assert got["s1"] == {"status": 200, "g": True, "m": 60_000, "i": 400}
    assert got["b1Top"] == {"g": True, "m": 60_000, "i": 400}
    assert got["ov1"] == {"status": 200, "json": {"cold_cache_guard": False}, "sessVal": False}
    assert got["ov2"] == {"status": 200, "json": {"cold_cache_guard": None}}
    assert got["fl"]["status"] == 200
    assert got["fl"]["json"]["ok"] is True
    assert set(got["fl"]["json"].keys()) == {"ok", "flushed", "alerts", "peers"}
    assert got["fl"]["heldAfter"] == 0


def test_d12_docs_cover_cache_warmth_and_cold_cache_guard():
    """D12: docs/behaviour.md, docs/api.md, docs/design.md, and frontend/docs/panel-ui.md document Cache Warmth, Cold-Cache Guard, coalesced wakeups, settings, routes, events, and UI controls."""
    behaviour = (REPO / "docs" / "behaviour.md").read_text(encoding="utf-8")
    api = (REPO / "docs" / "api.md").read_text(encoding="utf-8")
    design = (REPO / "docs" / "design.md").read_text(encoding="utf-8")
    panel_ui = (REPO / "frontend" / "docs" / "panel-ui.md").read_text(encoding="utf-8")

    assert "Cold-Cache Guard" in behaviour
    assert "cache" in behaviour.lower() and "coalesc" in behaviour.lower()

    for token in (
        "cold_cache_guard",
        "cold_cache_min_tokens",
        "cold_cache_idle_seconds",
        "cache_warmth",
        "cold_cache_status",
        "cold-cache-settings",
        "flush-wakeups",
        "session_cold_cache_settings",
    ):
        assert token in api, f"docs/api.md missing {token!r}"

    assert "cold_cache" in design or "Cold-Cache Guard" in design
    assert "PROMPT_CACHE_TTL_SECONDS" in design or "cache warmth" in design.lower()

    assert "Cold-Cache Guard" in panel_ui
    assert "CacheWarmthBadge" in panel_ui or "cache warmth" in panel_ui.lower()
