"""Tests for specs/agy-usage-left.md D1-D7: Antigravity quotas in Usage left."""

import asyncio
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from acp_fake import acp_config, acp_inbox, acp_op, acp_sid_of, acp_usage_calls, install_acp_fake
from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, post
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver, agy_rate_limit_events
from flotilla.coordination.messages import epoch
from hypothesis import given
from hypothesis import strategies as st
from sdk_fixtures import RunnerConn, install_sdk_fake, runner_request, runner_sock, sdk_new, start, start_runner
from telegram_fixtures import CHAT, TOKEN, FakeTelegram
from test_antigravity_driver import DriverEnv
from test_telegram import link, reply_text


def _groups_payload(groups):
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}


def _usage_payload(buckets, name="default"):
    return _groups_payload([{"name": name, "buckets": buckets}])


def _wait_usage_calls(env, count, timeout=5.0):
    assert wait_for(lambda: len(acp_usage_calls(env)) >= count, timeout, 0.05), acp_usage_calls(env)
    return acp_usage_calls(env)


# ---- D1: Capability flag


def test_d1_capability_flag():
    """D1: AntigravityDriver.CAPABILITIES['usage_left'] and capabilities()['usage_left'] are True."""
    assert AntigravityDriver.CAPABILITIES["usage_left"] is True
    assert AntigravityDriver.capabilities()["usage_left"] is True
    assert AntigravityDriver(lambda _: None).capabilities()["usage_left"] is True


# ---- D2: Parsing agy -p "/usage" --output-format json


def test_d2_parses_valid_buckets_and_computes_utilization_status_resets_at():
    """D2: agy_rate_limit_events parses valid buckets across group['buckets'] into rate_limit dicts with exact type,
    clamped utilization, status thresholds, and epoch resets_at."""
    t1 = "2026-11-16T22:00:00Z"
    t2 = "2026-11-20T00:00:00+02:00"
    payload = _groups_payload([
        {
            "name": "Gemini",
            "buckets": [
                {"id": "gemini-5h", "remaining_fraction": 0.6, "reset_time": t1},
                {"id": "gemini-argon-wtu-weekly", "remaining_fraction": 0.0, "reset_time": None},
            ],
        },
        {
            "name": "Claude & GPT",
            "buckets": [
                {"id": "3p-weekly", "remaining_fraction": 0.2, "reset_time": t2},
            ],
        },
        {
            "name": "Edge bounds",
            "buckets": [
                {"id": "over-one", "remaining_fraction": 1.25},
                {"id": "below-zero", "remaining_fraction": -0.2},
                {"id": "int-one", "remaining_fraction": 1},
                {"id": "just-above-warn", "remaining_fraction": 0.200001},
                {"id": "tiny-positive", "remaining_fraction": 0.0001},
            ],
        },
    ])
    got = agy_rate_limit_events(payload)
    assert got == [
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_gemini_5h",
            "utilization": 0.4,
            "status": "allowed",
            "resets_at": int(datetime.fromisoformat(t1).timestamp()),
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_gemini_argon_wtu_weekly",
            "utilization": 1.0,
            "status": "rejected",
            "resets_at": None,
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_3p_weekly",
            "utilization": 0.8,
            "status": "allowed_warning",
            "resets_at": int(datetime.fromisoformat(t2).timestamp()),
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_over_one",
            "utilization": 0.0,
            "status": "allowed",
            "resets_at": None,
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_below_zero",
            "utilization": 1.0,
            "status": "rejected",
            "resets_at": None,
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_int_one",
            "utilization": 0.0,
            "status": "allowed",
            "resets_at": None,
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_just_above_warn",
            "utilization": 0.799999,
            "status": "allowed",
            "resets_at": None,
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_tiny_positive",
            "utilization": 0.9999,
            "status": "allowed_warning",
            "resets_at": None,
        },
    ]


def test_d2_invalid_buckets_and_malformed_payloads_return_empty():
    """D2: malformed payloads, non-dict groups, groups missing a list buckets, or invalid buckets do not raise and
    return [] or skip invalid entries."""
    malformed = [
        {},
        {"command": None},
        {"command": {"name": "status", "data": {"groups": [{"name": "g", "buckets": [{"id": "gemini-5h", "remaining_fraction": 0.5}]}]}}},
        {"command": {"name": "usage", "data": None}},
        {"command": {"name": "usage", "data": {"groups": "not-a-list"}}},
        _groups_payload([
            "not-a-dict",
            {},
            {"name": "missing-list", "buckets": None},
            {"name": "bad-list", "buckets": "not-a-list"},
        ]),
        _usage_payload([
            "not-a-dict",
            {"remaining_fraction": 0.5},
            {"id": "", "remaining_fraction": 0.5},
            {"id": 123, "remaining_fraction": 0.5},
            {"id": "gemini-5h"},
            {"id": "gemini-5h", "remaining_fraction": True},
            {"id": "gemini-5h", "remaining_fraction": False},
            {"id": "gemini-5h", "remaining_fraction": "0.5"},
            {"id": "gemini-5h", "remaining_fraction": None},
            {"id": "gemini-5h", "remaining_fraction": float("nan")},
            {"id": "gemini-5h", "remaining_fraction": float("inf")},
            {"id": "gemini-5h", "remaining_fraction": float("-inf")},
        ]),
    ]
    for payload in malformed:
        assert agy_rate_limit_events(payload) == [], payload

    mixed = _groups_payload([
        "bad-group",
        {"name": "no-buckets"},
        {"name": "bad-buckets", "buckets": "nope"},
        {
            "name": "mixed",
            "buckets": [
                {"id": "", "remaining_fraction": 0.5},
                {"id": "gemini-5h", "remaining_fraction": True},
                {"id": "3p-5h", "remaining_fraction": 0.5, "reset_time": "not-an-iso-ts"},
                {"id": "gemini-weekly", "remaining_fraction": 0.75, "reset_time": 1795000000},
            ],
        },
    ])
    assert agy_rate_limit_events(mixed) == [
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_3p_5h",
            "utilization": 0.5,
            "status": "allowed",
            "resets_at": None,
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_gemini_weekly",
            "utilization": 0.25,
            "status": "allowed",
            "resets_at": None,
        },
    ]


# ---- D3: Property (parser bounds)


_BUCKET_ID = st.one_of(
    st.sampled_from(["gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly", "gemini-argon-wtu-weekly"]),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=24),
    st.just(""),
    st.none(),
    st.integers(),
)
_REMAINING = st.one_of(
    st.floats(min_value=-0.5, max_value=1.5, allow_nan=False, allow_infinity=False),
    st.sampled_from([float("nan"), float("inf"), float("-inf")]),
    st.booleans(),
    st.none(),
    st.text(max_size=6),
)
_RESET_TIME = st.one_of(
    st.none(),
    st.datetimes(min_value=datetime(1970, 1, 2), max_value=datetime(2100, 1, 1), timezones=st.just(UTC)).map(
        lambda d: d.isoformat()
    ),
    st.just("not-a-timestamp"),
    st.just(""),
    st.integers(),
)


@st.composite
def _bucket_lists(draw):
    n = draw(st.integers(min_value=0, max_value=8))
    out = []
    for _ in range(n):
        b = {"id": draw(_BUCKET_ID), "remaining_fraction": draw(_REMAINING)}
        if draw(st.booleans()):
            b["reset_time"] = draw(_RESET_TIME)
        out.append(b)
    return out


@st.composite
def _group_lists(draw):
    n = draw(st.integers(min_value=0, max_value=4))
    out = []
    for i in range(n):
        kind = draw(st.sampled_from(["valid", "valid", "valid", "bad_group", "bad_buckets"]))
        if kind == "bad_group":
            out.append("not-a-dict")
        elif kind == "bad_buckets":
            out.append({"name": f"g{i}", "buckets": draw(st.one_of(st.none(), st.just("bad")))})
        else:
            out.append({"name": f"g{i}", "buckets": draw(_bucket_lists())})
    return out


@given(groups=_group_lists())
def test_d3_property_parser_bounds(groups):
    """D3: for generated groups/buckets with remaining_fraction in [-0.5, 1.5] (+ NaN/inf) and valid/invalid
    reset_time, agy_rate_limit_events never raises and emits bounded utilization, valid status, and int|None
    resets_at."""
    events = agy_rate_limit_events(_groups_payload(groups))
    assert isinstance(events, list)
    expected_count = sum(
        1
        for g in groups
        if isinstance(g, dict) and isinstance(g.get("buckets"), list)
        for b in g["buckets"]
        if isinstance(b, dict)
        and isinstance(b.get("id"), str)
        and b["id"]
        and isinstance(b.get("remaining_fraction"), (int, float))
        and not isinstance(b.get("remaining_fraction"), bool)
        and math.isfinite(b["remaining_fraction"])
    )
    assert len(events) == expected_count
    for ev in events:
        assert ev["type"] == "rate_limit"
        assert isinstance(ev["rate_limit_type"], str) and ev["rate_limit_type"].startswith("agy_")
        assert 0.0 <= ev["utilization"] <= 1.0
        assert ev["status"] in {"allowed", "allowed_warning", "rejected"}
        assert ev["resets_at"] is None or type(ev["resets_at"]) is int


# ---- D4: Startup refresh


def test_d4_startup_refresh_runs_nonblocking_and_emits_events(tmp_path, monkeypatch):
    """D4: start() schedules background `agy -p /usage --output-format json` with cwd=config.cwd and stdin=DEVNULL
    without blocking start(), and emits one rate_limit event per bucket."""
    env = DriverEnv(tmp_path, monkeypatch)
    t_reset = "2026-11-16T22:00:00Z"
    acp_config(
        env,
        usage_delay=1.2,
        usage_response=_usage_payload([
            {"id": "gemini-5h", "remaining_fraction": 0.6, "reset_time": t_reset},
            {"id": "3p-weekly", "remaining_fraction": 0.15, "reset_time": None},
        ]),
    )
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await asyncio.wait_for(drv.start(cfg), timeout=0.6)
        try:
            await asyncio.to_thread(
                wait_for,
                lambda: len([e for e in events if e.get("type") == "rate_limit"]) == 2,
                5.0,
                0.05,
            )
        finally:
            await drv.stop()

    asyncio.run(run())

    rate_events = [e for e in events if e.get("type") == "rate_limit"]
    assert rate_events == [
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_gemini_5h",
            "utilization": 0.4,
            "status": "allowed",
            "resets_at": int(datetime.fromisoformat(t_reset).timestamp()),
        },
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_3p_weekly",
            "utilization": 0.85,
            "status": "allowed_warning",
            "resets_at": None,
        },
    ]
    calls = acp_usage_calls(env)
    assert len(calls) == 1
    assert calls[0]["args"] == ["-p", "/usage", "--output-format", "json"]
    assert calls[0]["cwd"] == cfg.cwd
    assert calls[0]["stdin"] == "/dev/null"


def test_d4_usage_recovers_after_oversized_fraction(tmp_path, monkeypatch):
    """D4: A malformed startup quota must not prevent the next turn's healthy refresh."""
    env = DriverEnv(tmp_path, monkeypatch)
    monkeypatch.setattr(antigravity, "USAGE_POLL_INTERVAL", 600)
    acp_config(env, usage_sequence=[
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 10**400}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.75}]),
    ])
    events = []
    expected = {
        "type": "rate_limit",
        "rate_limit_type": "agy_gemini_5h",
        "utilization": 0.25,
        "status": "allowed",
        "resets_at": None,
    }

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(env.config())
        try:
            await asyncio.to_thread(_wait_usage_calls, env, 1)
            await drv.send("refresh quota", [])
            assert await asyncio.to_thread(wait_for, lambda: expected in events, 5.0, 0.05), events
        finally:
            await drv.stop()

    asyncio.run(run())
    assert [event for event in events if event["type"] == "rate_limit"] == [expected]


def test_d4_usage_subprocess_gets_devnull_even_with_open_pipe_stdin(tmp_path):
    """D4: `agy -p /usage` receives stdin=/dev/null rather than inheriting a parent pipe."""
    env = DriverEnv(tmp_path, monkeypatch=None)
    acp_config(env, usage_response=_usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.8}]))
    script = f"""
import asyncio
from pathlib import Path
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import SessionConfig
from conftest import wait_for
from acp_fake import acp_usage_calls

class E:
    out = Path({str(env.out)!r})

cfg = SessionConfig(session_id="s-pipe", cwd={str(env.cwd)!r}, serve_socket=Path({str(env.state / 'flotilla.sock')!r}))
events = []
async def main():
    drv = AntigravityDriver(events.append)
    await drv.start(cfg)
    try:
        await asyncio.to_thread(wait_for, lambda: len(acp_usage_calls(E())) >= 1, 5.0, 0.05)
    finally:
        await drv.stop()
asyncio.run(main())
"""
    repo_root = Path(__file__).resolve().parent.parent
    child_env = dict(os.environ)
    child_env["PATH"] = f"{env.bin}:/usr/bin:/bin"
    child_env["HOME"] = str(env.home)
    child_env["PYTHONPATH"] = f"{repo_root}:{repo_root / 'tests'}"
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_env,
    )
    try:
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, (out, err)
    except Exception:
        proc.kill()
        raise
    calls = acp_usage_calls(env)
    assert len(calls) == 1
    assert calls[0]["stdin"] == "/dev/null"


def test_d4_resume_start_triggers_startup_refresh(tmp_path, monkeypatch):
    """D4: start(resume=True) via session/resume also triggers the startup usage refresh."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events1: list[dict] = []
    events2: list[dict] = []

    async def run():
        drv1 = AntigravityDriver(events1.append)
        await drv1.start(cfg)
        await asyncio.to_thread(wait_for, lambda: len(acp_usage_calls(env)) >= 1, 5.0, 0.05)
        await drv1.stop()

        acp_config(env, usage_response=_usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.5}]))
        drv2 = AntigravityDriver(events2.append)
        await drv2.start(replace(cfg, resume=True))
        try:
            await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "rate_limit" for e in events2),
                5.0,
                0.05,
            )
        finally:
            await drv2.stop()

    asyncio.run(run())
    assert [e for e in events2 if e.get("type") == "rate_limit"] == [
        {
            "type": "rate_limit",
            "rate_limit_type": "agy_gemini_5h",
            "utilization": 0.5,
            "status": "allowed",
            "resets_at": None,
        }
    ]


# ---- D5: Post-turn refresh & coalescing


def test_d5_post_turn_refresh_nonblocking_and_runs_on_complete_cancel_and_fail(tmp_path, monkeypatch):
    """D5: post-turn refresh runs after turn completion, cancellation, and RPC failure without blocking idle status or
    the next queued turn."""
    env = DriverEnv(tmp_path, monkeypatch)
    seq = [
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.9}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.8}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.7}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.6}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.5}]),
    ]
    acp_config(env, usage_sequence=seq)
    cfg = env.config()
    events: list[dict] = []

    def idle_count():
        return sum(1 for e in events if e == {"type": "status", "busy": False, "phase": "idle"})

    def rate_utils():
        return [e["utilization"] for e in events if e.get("type") == "rate_limit"]

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            await asyncio.to_thread(wait_for, lambda: len(rate_utils()) >= 1, 5.0, 0.05)

            # Turn 1 + Turn 2 with slow usage refresh: idle & queued turn must not block on usage_delay=1.0
            acp_config(env, usage_delay=1.0, usage_sequence=seq)
            before_idle = idle_count()
            await drv.send("turn 1", [])
            assert await asyncio.to_thread(wait_for, lambda: idle_count() >= before_idle + 1, 0.6, 0.02), events
            await drv.send("turn 2", [])
            assert await asyncio.to_thread(wait_for, lambda: idle_count() >= before_idle + 2, 0.6, 0.02), events

            # Wait for in-flight + coalesced refresh to finish
            await asyncio.to_thread(wait_for, lambda: len(rate_utils()) >= 3, 5.0, 0.05)

            # Cancelled turn triggers post-turn refresh
            acp_config(env, usage_delay=0.0, usage_sequence=seq)
            await drv.send("cancel me [hold]", [])
            await asyncio.to_thread(wait_for, lambda: "cancel me [hold]" in acp_inbox(env, cfg.session_id), 5.0, 0.05)
            calls_before_cancel = len(acp_usage_calls(env))
            await drv.interrupt()
            await asyncio.to_thread(wait_for, lambda: len(acp_usage_calls(env)) >= calls_before_cancel + 1, 5.0, 0.05)

            # Failed turn (RPC error on session/prompt) also triggers post-turn refresh
            acp_config(env, error_on="session/prompt", usage_delay=0.0, usage_sequence=seq)
            calls_before_fail = len(acp_usage_calls(env))
            await drv.send("will fail", [])
            await asyncio.to_thread(wait_for, lambda: len(acp_usage_calls(env)) >= calls_before_fail + 1, 5.0, 0.05)
            await asyncio.to_thread(wait_for, lambda: len(rate_utils()) >= 5, 5.0, 0.05)
        finally:
            await drv.stop()

    asyncio.run(run())
    assert rate_utils()[:5] == [0.1, 0.2, 0.3, 0.4, 0.5]


def test_d5_coalesces_concurrent_refresh_requests(tmp_path, monkeypatch):
    """D5: when multiple turns finish while one usage refresh is in flight, at most one pending refresh runs after."""
    env = DriverEnv(tmp_path, monkeypatch)
    seq = [
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.9}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.8}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.7}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.6}]),
    ]
    acp_config(env, usage_sequence=seq)
    cfg = env.config()
    events: list[dict] = []

    def idle_count():
        return sum(1 for e in events if e == {"type": "status", "busy": False, "phase": "idle"})

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            await asyncio.to_thread(_wait_usage_calls, env, 1)
            acp_config(env, usage_delay=1.0, usage_sequence=seq)

            # Trigger refresh #2 (sleeps 1.0 s)
            base_idle = idle_count()
            await drv.send("t1", [])
            await asyncio.to_thread(wait_for, lambda: idle_count() >= base_idle + 1, 2.0, 0.02)
            await asyncio.to_thread(_wait_usage_calls, env, 2)

            # Complete 3 more turns quickly while refresh #2 is still sleeping
            for i in range(3):
                target = idle_count() + 1
                await drv.send(f"burst-{i}", [])
                await asyncio.to_thread(wait_for, lambda t=target: idle_count() >= t, 0.6, 0.02)

            # Wait for the single coalesced pending refresh (#3) to finish, then confirm no #4 spawns
            await asyncio.to_thread(
                wait_for,
                lambda: [e["utilization"] for e in events if e.get("type") == "rate_limit"] == [0.1, 0.2, 0.3],
                5.0,
                0.05,
            )
            await asyncio.sleep(0.4)
        finally:
            await drv.stop()

    asyncio.run(run())
    assert len(acp_usage_calls(env)) == 3


# ---- D6: Failure and stop resilience


def test_d6_usage_timeout_default_and_env_override():
    """D6: USAGE_TIMEOUT defaults to 15 s and reads FLOTILLA_AGY_USAGE_TIMEOUT."""
    assert antigravity.USAGE_TIMEOUT == 15
    repo_root = Path(__file__).resolve().parent.parent
    child_env = dict(os.environ)
    child_env["FLOTILLA_AGY_USAGE_TIMEOUT"] = "3.5"
    child_env["PYTHONPATH"] = str(repo_root)
    r = subprocess.run(
        [sys.executable, "-c", "from flotilla.drivers import antigravity; print(antigravity.USAGE_TIMEOUT)"],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=10,
    )
    assert r.returncode == 0, r.stderr
    assert float(r.stdout.strip()) == 3.5


@pytest.mark.parametrize("usage_error", [2, "OAuth required"])
def test_d6_nonzero_exit_emits_no_error_and_keeps_session_usable(tmp_path, monkeypatch, usage_error):
    """D6: non-zero exit from `agy -p /usage` emits no error event and keeps the session running and usable."""
    env = DriverEnv(tmp_path, monkeypatch)
    acp_config(env, usage_error=usage_error)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            await asyncio.to_thread(_wait_usage_calls, env, 1)
            await asyncio.sleep(0.15)
            await drv.send("still alive", [])
            await asyncio.to_thread(wait_for, lambda: "still alive" in acp_inbox(env, cfg.session_id), 5.0, 0.05)
            await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "message" and "ack: still alive" in str(e) for e in events),
                5.0,
                0.05,
            )
        finally:
            await drv.stop()

    asyncio.run(run())
    assert not [e for e in events if e.get("type") == "error"], events


def test_d6_invalid_json_emits_no_error_and_keeps_session_usable(tmp_path, monkeypatch):
    """D6: invalid JSON from `agy -p /usage` emits no error event and keeps the session running and usable."""
    env = DriverEnv(tmp_path, monkeypatch)
    acp_config(env, usage_response="{not valid json")
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            await asyncio.to_thread(_wait_usage_calls, env, 1)
            await asyncio.sleep(0.15)
            await drv.send("after bad json", [])
            await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "message" and "ack: after bad json" in str(e) for e in events),
                5.0,
                0.05,
            )
        finally:
            await drv.stop()

    asyncio.run(run())
    assert not [e for e in events if e.get("type") == "error"], events


def test_d6_timeout_kills_usage_process_emits_no_error_and_keeps_session_usable(tmp_path, monkeypatch):
    """D6: hitting USAGE_TIMEOUT terminates/reaps the usage subprocess, emits no error, and keeps session usable."""
    env = DriverEnv(tmp_path, monkeypatch)
    monkeypatch.setattr(antigravity, "USAGE_TIMEOUT", 1.5)
    acp_config(env, usage_delay=5.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            calls = await asyncio.to_thread(_wait_usage_calls, env, 1, timeout=15.0)
            usage_pid = calls[0]["pid"]
            assert await asyncio.to_thread(wait_for, lambda: not Path(f"/proc/{usage_pid}").exists(), 5.0, 0.05)

            await drv.send("after timeout", [])
            assert await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "message" and "ack: after timeout" in str(e) for e in events),
                15.0,
                0.05,
            )
        finally:
            await drv.stop()

    asyncio.run(run())
    assert not [e for e in events if e.get("type") == "error"], events


def test_d6_spawn_failure_emits_no_error_and_keeps_session_usable(tmp_path, monkeypatch):
    """D6: failure to spawn `agy -p /usage` (e.g. missing binary) emits no error and keeps the session usable."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            await asyncio.to_thread(_wait_usage_calls, env, 1)
            (env.bin / "agy").unlink()
            await drv.send("first after unlink", [])
            await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "message" and "ack: first after unlink" in str(e) for e in events),
                5.0,
                0.05,
            )
            await asyncio.sleep(0.2)
            await drv.send("second after unlink", [])
            await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "message" and "ack: second after unlink" in str(e) for e in events),
                5.0,
                0.05,
            )
        finally:
            await drv.stop()

    asyncio.run(run())
    assert not [e for e in events if e.get("type") == "error"], events


def test_d6_stop_cancels_inflight_usage_and_clears_pending(tmp_path, monkeypatch):
    """D6: stop() clears pending refresh flag and terminates/awaits any in-flight usage subprocess."""
    env = DriverEnv(tmp_path, monkeypatch)
    acp_config(env, usage_delay=5.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        calls = await asyncio.to_thread(_wait_usage_calls, env, 1)
        usage_pid = calls[0]["pid"]

        # Trigger a turn so a pending refresh is queued while #1 is in flight
        await drv.send("queue pending", [])
        await asyncio.to_thread(
            wait_for,
            lambda: any(e.get("type") == "message" and "ack: queue pending" in str(e) for e in events),
            5.0,
            0.05,
        )

        t0 = time.monotonic()
        await drv.stop()
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert not Path(f"/proc/{usage_pid}").exists()
        await asyncio.sleep(0.2)

    asyncio.run(run())
    assert len(acp_usage_calls(env)) == 1


def test_d6_unexpected_acp_exit_cancels_inflight_usage_and_clears_pending(tmp_path, monkeypatch):
    """D6: unexpected ACP exit clears pending refresh flag and terminates/awaits in-flight usage before _reader_loop
    finishes."""
    env = DriverEnv(tmp_path, monkeypatch)
    acp_config(env, usage_delay=5.0)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        calls = await asyncio.to_thread(_wait_usage_calls, env, 1)
        usage_pid = calls[0]["pid"]

        # Queue a pending refresh while #1 is in flight
        await drv.send("queue pending", [])
        await asyncio.to_thread(
            wait_for,
            lambda: any(e.get("type") == "message" and "ack: queue pending" in str(e) for e in events),
            5.0,
            0.05,
        )

        t0 = time.monotonic()
        acp_op(env, acp_sid, {"op": "exit", "code": 1}, wait=False)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            ended = any(e.get("type") == "error" and e.get("ended") for e in events)
            if ended and not drv.busy and (drv._reader_task is None or drv._reader_task.done()):
                break
            await asyncio.sleep(0.02)
        assert any(e.get("type") == "error" and e.get("ended") for e in events), events
        assert not drv.busy
        assert drv._reader_task is None or drv._reader_task.done()
        assert not Path(f"/proc/{usage_pid}").exists()
        assert time.monotonic() - t0 < 2.0
        await asyncio.sleep(0.2)
        await drv.stop()

    asyncio.run(run())
    assert len(acp_usage_calls(env)) == 1


# ---- D7: Runner, serve, /api/usage-left, Telegram


@needs_screen
def test_d7_runner_stores_and_streams_antigravity_rate_limits(ctl, monkeypatch):
    """D7: rate_limit events emitted by an antigravity session flow through Runner (self.rate_limits) and stream to
    subscribers."""
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)

    r1 = _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.6, "reset_time": "2026-11-16T22:00:00Z"}])
    r2 = _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.4, "reset_time": "2026-11-16T22:00:00Z"}])
    acp_config(ctl, usage_sequence=[r1, r2])

    r = start_runner(ctl, None, pre=("--driver", "antigravity"))
    c = RunnerConn(runner_sock(ctl, r.sid))
    try:
        sub = c.request({"op": "subscribe"})
        assert sub.get("ok") is True, sub
        initial = sub.get("rate_limits", [])
        if not initial:
            line = c.wait_line(lambda l: l.get("type") == "rate_limit", timeout=10)
            assert line is not None
            initial = [line]
        assert initial[0]["rate_limit_type"] == "agy_gemini_5h"
        assert initial[0]["utilization"] == 0.4

        # Fresh subscriber sees Runner.rate_limits from subscribe reply
        late1 = RunnerConn(runner_sock(ctl, r.sid))
        try:
            sub1 = late1.request({"op": "subscribe"})
            assert [rl["utilization"] for rl in sub1.get("rate_limits", [])] == [0.4]
        finally:
            late1.close()

        # Trigger a turn -> post-turn refresh streams updated rate_limit and updates Runner.rate_limits
        reply = runner_request(ctl, r.sid, {"op": "send", "id": "u1", "text": "go"})
        assert reply.get("ok") is True, reply
        updated = c.wait_line(
            lambda l: l.get("type") == "rate_limit" and l.get("utilization") == 0.6,
            timeout=10,
        )
        assert updated is not None
        late2 = RunnerConn(runner_sock(ctl, r.sid))
        try:
            sub2 = late2.request({"op": "subscribe"})
            assert [rl["utilization"] for rl in sub2.get("rate_limits", [])] == [0.6]
        finally:
            late2.close()
    finally:
        c.close()
        r.stop()


@needs_screen
def test_d7_serve_usage_left_logging_checked_and_telegram_usage(mc, monkeypatch):
    """D7: end-to-end through RunnerLink.take_rate_limit into GET /api/usage-left (limits, history, checked, updated,
    source_session) and Telegram /usage, following the 1-point / status / reset logging and checked rules."""
    fake_tg = FakeTelegram()
    mc.telegram = fake_tg
    try:
        install_sdk_fake(mc)
        install_acp_fake(mc)
        for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
            monkeypatch.delenv(k)
        mc.state.mkdir(mode=0o700, exist_ok=True)
        mc.state.chmod(0o700)

        now = datetime.now(UTC).replace(microsecond=0)
        t_a = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_b = (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_w = (now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        seq = [
            _usage_payload([
                {"id": "gemini-5h", "remaining_fraction": 0.40, "reset_time": t_a},
                {"id": "3p-weekly", "remaining_fraction": 0.20, "reset_time": t_w},
            ]),
            _usage_payload([
                {"id": "gemini-5h", "remaining_fraction": 0.396, "reset_time": t_a},
                {"id": "3p-weekly", "remaining_fraction": 0.20, "reset_time": t_w},
            ]),
            _usage_payload([
                {"id": "gemini-5h", "remaining_fraction": 0.35, "reset_time": t_a},
                {"id": "3p-weekly", "remaining_fraction": 0.20, "reset_time": t_w},
            ]),
            _usage_payload([
                {"id": "gemini-5h", "remaining_fraction": 0.35, "reset_time": t_b},
                {"id": "3p-weekly", "remaining_fraction": 0.20, "reset_time": t_w},
            ]),
            _usage_payload([
                {"id": "gemini-5h", "remaining_fraction": 0.0, "reset_time": t_b},
                {"id": "3p-weekly", "remaining_fraction": 0.20, "reset_time": t_w},
            ]),
        ]
        acp_config(mc, usage_sequence=seq)
        start(mc, FLOTILLA_TELEGRAM_API=fake_tg.url, FLOTILLA_TELEGRAM_TOKEN=TOKEN, FLOTILLA_TELEGRAM_CHAT_ID=str(CHAT))
        link(mc)

        n, _ = sdk_new(mc, "--driver", "antigravity")

        def limits():
            return {item["type"]: item for item in mc.get_json("/api/usage-left").get("limits", [])}

        def gem_events():
            return [e for e in events_of(mc, "rate_limit") if e.get("rate_limit_type") == "agy_gemini_5h"]

        # 1. Startup limits appear in /api/usage-left and Telegram /usage
        got1 = wait_for(lambda: len(limits()) >= 2 and limits(), 15, 0.2)
        assert got1 and {"agy_gemini_5h", "agy_3p_weekly"} <= set(got1), mc.get_json("/api/usage-left")
        gem1 = got1["agy_gemini_5h"]
        w1 = got1["agy_3p_weekly"]
        assert (gem1["utilization"], gem1["status"], gem1["source_session"]) == (0.6, "allowed", n)
        assert (w1["utilization"], w1["status"], w1["source_session"]) == (0.8, "allowed_warning", n)
        assert gem1["resets_at"] and w1["resets_at"]
        assert gem1["updated"] and gem1["checked"]

        tg_text = reply_text(mc, "/usage")
        assert "<b>Antigravity: Gemini (5h)</b> 60% used (allowed), resets " in tg_text, tg_text
        assert "<b>Antigravity: Claude &amp; GPT (7d)</b> 80% used (allowed_warning), resets " in tg_text, tg_text

        # 2. Sub-1-point move (0.60 -> 0.604): not logged, but updates `checked`
        time.sleep(0.05)
        assert post(mc, f"/api/sessions/{n}/send", {"text": "turn 1"})[0] == 200
        got2 = wait_for(
            lambda: (g := limits().get("agy_gemini_5h")) and g["checked"] != g["updated"] and g,
            15,
            0.2,
        )
        assert got2, limits()
        assert len(gem_events()) == 1
        assert epoch(got2["checked"]) > epoch(got2["updated"])

        # 3. >= 1-point move (0.60 -> 0.65): logged, history grows, updated == checked
        assert post(mc, f"/api/sessions/{n}/send", {"text": "turn 2"})[0] == 200
        assert wait_for(lambda: len(gem_events()) == 2, 15, 0.2), gem_events()
        got3 = limits()["agy_gemini_5h"]
        assert (got3["utilization"], got3["updated"], got3["checked"]) == (0.65, gem_events()[-1]["ts"], gem_events()[-1]["ts"])

        # 4. Reset timestamp change (same utilization & status): logged
        assert post(mc, f"/api/sessions/{n}/send", {"text": "turn 3"})[0] == 200
        assert wait_for(lambda: len(gem_events()) == 3, 15, 0.2), gem_events()
        assert epoch(limits()["agy_gemini_5h"]["resets_at"]) == epoch(t_b)

        # 5. Status change to rejected: logged and appears as last_rejection
        assert post(mc, f"/api/sessions/{n}/send", {"text": "turn 4"})[0] == 200
        assert wait_for(lambda: len(gem_events()) == 4, 15, 0.2), gem_events()
        body = mc.get_json("/api/usage-left")
        assert limits()["agy_gemini_5h"]["status"] == "rejected"
        assert body["last_rejection"] and body["last_rejection"]["type"] == "agy_gemini_5h"
        assert len([h for h in body["history"] if h["type"] == "agy_gemini_5h"]) == 4
    finally:
        fake_tg.close()
