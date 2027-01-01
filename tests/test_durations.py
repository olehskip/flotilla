"""Tests for specs/durations-rollover.md (D1-D5): shared rolled-over duration formatting across backend and frontend."""

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

import pytest
from conftest import REPO

from flotilla.coordination import alerts, board_alerts
from flotilla.telemetry import runs
from flotilla.safety import telegram_commands
from flotilla.infra import timing
from flotilla.coordination.messages import epoch
from flotilla.server import Config, Server
from flotilla.lifecycle.transcripts import SessionTranscripts


def _make_server(tmp_path: Path) -> tuple[Server, str, str]:
    """Create an isolated Server with one running Claude session 'w1'."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n", encoding="utf-8")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    server = Server(
        Config(
            home=home,
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
        )
    )
    board_id = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    server.log.append(
        {
            "ts": "2026-11-18T10:00:00.000Z",
            "type": "session_new",
            "id": board_id,
            "name": "w1",
            "agent": "claude",
            "screen": "flotilla_w1",
            "dir": str(tmp_path / "w1"),
            "session_id": claude_sid,
            "role": "worker",
        }
    )
    server.log.append(
        {
            "ts": "2026-11-18T10:00:01.000Z",
            "type": "session_state",
            "name": "w1",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": claude_sid,
            "cwd": str(tmp_path / "w1"),
        }
    )
    return server, board_id, claude_sid


# ---- D3: flotilla.infra.timing.format_duration


def test_format_duration_seconds():
    """D3: format_duration formats values under 60 s as whole seconds."""
    assert timing.format_duration(0) == "0 s"
    assert timing.format_duration(42) == "42 s"
    assert timing.format_duration(59) == "59 s"


def test_format_duration_minutes():
    """D3: format_duration formats 60..3599 s as 'm min' on exact minutes and 'm min ss s' otherwise."""
    assert timing.format_duration(60) == "1 min"
    assert timing.format_duration(125) == "2 min 05 s"
    assert timing.format_duration(3599) == "59 min 59 s"


def test_format_duration_hours():
    """D3: format_duration formats 3600..86399 s as 'h h' on exact hours and 'h h mm min' otherwise."""
    assert timing.format_duration(3600) == "1 h"
    assert timing.format_duration(3660) == "1 h 01 min"
    assert timing.format_duration(5400) == "1 h 30 min"
    assert timing.format_duration(86399) == "23 h 59 min"


def test_format_duration_days():
    """D3: format_duration rolls 86400+ s into days and hours."""
    assert timing.format_duration(86400) == "1 d 0 h"
    assert timing.format_duration(108000) == "1 d 6 h"
    assert timing.format_duration(2 * 86400 + 3 * 3600) == "2 d 3 h"


def test_format_duration_clamps_negative_and_nan():
    """D3: format_duration clamps negative and NaN values to '0 s'."""
    assert timing.format_duration(-1) == "0 s"
    assert timing.format_duration(-125.5) == "0 s"
    assert timing.format_duration(float("nan")) == "0 s"


# ---- D4: flotilla.safety.telegram_commands.elapsed


def test_telegram_elapsed_rolls_over_and_handles_missing():
    """D4: telegram_commands.elapsed uses format_duration for s, min, h, d and returns None without a ts."""
    since = "2026-11-18T10:00:00.000Z"
    base = epoch(since)
    assert telegram_commands.elapsed(None, base + 42) is None
    assert telegram_commands.elapsed("", base + 42) is None
    assert telegram_commands.elapsed(since, base - 10) == "0 s"
    assert telegram_commands.elapsed(since, base + 42) == "42 s"
    got_min = telegram_commands.elapsed(since, base + 125)
    got_hour = telegram_commands.elapsed(since, base + 5400)
    got_day = telegram_commands.elapsed(since, base + 108000)
    assert got_min == "2 min 05 s" and got_min != "125 s"
    assert got_hour == "1 h 30 min" and got_hour != "90 min"
    assert got_day == "1 d 6 h" and got_day != "30 h"


# ---- D4: Serve alert formatters (board_alerts, alerts, runs)


def _seed_overdue_message(server: Server, tmp_path: Path) -> None:
    w2_id = uuid.uuid4().hex
    w2_sid = str(uuid.uuid4())
    server.log.append(
        {
            "ts": "2026-11-18T10:00:00.000Z",
            "type": "session_new",
            "id": w2_id,
            "name": "w2",
            "agent": "claude",
            "screen": "flotilla_w2",
            "dir": str(tmp_path / "w2"),
            "session_id": w2_sid,
            "role": "worker",
        }
    )
    server.log.append(
        {
            "ts": "2026-11-18T10:05:00.000Z",
            "type": "message",
            "via": "flotilla",
            "id": "m1",
            "from": "w1",
            "to": "w2",
            "kind": "ask",
            "text": "status?",
            "card": None,
            "re": None,
            "delivery": "peer",
        }
    )


def test_overdue_reminder_rolls_over_hours(tmp_path, monkeypatch):
    """D4: board_alerts.overdue_alerts formats OVERDUE_SECONDS=5400 as '1 h 30 min', never '90 min'."""
    server, _, _ = _make_server(tmp_path)
    _seed_overdue_message(server, tmp_path)
    monkeypatch.setattr("flotilla.coordination.board_alerts.OVERDUE_SECONDS", 5400)
    monkeypatch.setattr("flotilla.coordination.messages.OVERDUE_SECONDS", 5400)
    monkeypatch.setattr("flotilla.coordination.board_alerts.now_ts", lambda: "2026-11-18T11:36:00.000Z")

    board_alerts.overdue_alerts(server)
    assert len(server.pending_alerts) == 1
    text = server.pending_alerts[0]["text"]
    assert "1 h 30 min" in text
    assert "90 min" not in text


def test_overdue_reminder_preserves_one_minute_at_4s(tmp_path, monkeypatch):
    """D4 (Boundaries): board_alerts.overdue_alerts preserves '1 min' when OVERDUE_SECONDS=4."""
    server, _, _ = _make_server(tmp_path)
    _seed_overdue_message(server, tmp_path)
    monkeypatch.setattr("flotilla.coordination.board_alerts.OVERDUE_SECONDS", 4)
    monkeypatch.setattr("flotilla.coordination.messages.OVERDUE_SECONDS", 4)
    monkeypatch.setattr("flotilla.coordination.board_alerts.now_ts", lambda: "2026-11-18T10:05:10.000Z")

    board_alerts.overdue_alerts(server)
    assert len(server.pending_alerts) == 1
    text = server.pending_alerts[0]["text"]
    assert "has waited 1 min for your reply" in text


def _attach_open_tool(server: Server, claude_sid: str, ts: str) -> None:
    server.log.append(
        {
            "ts": "2026-11-18T10:00:02.000Z",
            "type": "session_state",
            "name": "w1",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "busy",
            "session_id": claude_sid,
            "cwd": str(server.config.home / "w1"),
        }
    )
    path = server.config.claude_home / "projects" / "x" / f"{claude_sid}.jsonl"
    records = [
        {"type": "user", "timestamp": ts, "message": {"role": "user", "content": "run"}},
        {
            "type": "assistant",
            "timestamp": ts,
            "message": {
                "id": "m-lt1",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "lt1",
                        "name": "Bash",
                        "input": {"command": "sleep 9999"},
                    }
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    st = SessionTranscripts(server.config.claude_home, claude_sid)
    st.update(server.config.harness)
    server.transcripts[claude_sid] = st


def test_long_tool_alert_rolls_over_hours(tmp_path, monkeypatch):
    """D4: alerts.check_alerts formats LONG_TOOL_SECONDS=5400 as '1 h 30 min', never '90 min'."""
    server, _, claude_sid = _make_server(tmp_path)
    tool_ts = "2026-11-18T10:00:00.000Z"
    _attach_open_tool(server, claude_sid, tool_ts)
    monkeypatch.setattr("flotilla.coordination.alerts.LONG_TOOL_SECONDS", 5400)
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: epoch(tool_ts) + 6000)

    alerts.check_alerts(server)
    got = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "long_tool"]
    assert len(got) == 1
    assert "1 h 30 min" in got[0]["text"]
    assert "90 min" not in got[0]["text"]


def test_long_tool_alert_subminute_seconds(tmp_path, monkeypatch):
    """D4: alerts.check_alerts formats LONG_TOOL_SECONDS=30 as '30 s', never '0.5 min'."""
    server, _, claude_sid = _make_server(tmp_path)
    tool_ts = "2026-11-18T10:00:00.000Z"
    _attach_open_tool(server, claude_sid, tool_ts)
    monkeypatch.setattr("flotilla.coordination.alerts.LONG_TOOL_SECONDS", 30)
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: epoch(tool_ts) + 60)

    alerts.check_alerts(server)
    got = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "long_tool"]
    assert len(got) == 1
    assert "30 s" in got[0]["text"]
    assert "0.5 min" not in got[0]["text"]


def test_stalled_run_alert_rolls_over_hours(tmp_path, monkeypatch):
    """D4: runs.poll_runs formats stall_minutes=90 as '1 h 30 min' (never '90 min') in user and session alerts."""
    server, board_id, _ = _make_server(tmp_path)
    log_file = tmp_path / "job.log"
    log_file.write_text("started\n", encoding="utf-8")
    started = "2026-11-18T10:00:00.000Z"
    server.log.append(
        {
            "ts": started,
            "type": "run_track",
            "id": "r1",
            "session": board_id,
            "name": "ingest",
            "log": str(log_file),
            "pid": None,
            "stall_minutes": 90.0,
        }
    )
    server.log.append(
        {
            "ts": started,
            "type": "run_state",
            "id": "r1",
            "state": "running",
            "progress": {"done": 1, "total": 10},
            "last_progress_ts": started,
            "last_line_ts": started,
        }
    )
    monkeypatch.setattr("flotilla.telemetry.runs.time.time", lambda: epoch(started) + 91 * 60)

    runs.poll_runs(server)
    user_alerts = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "run"]
    assert len(user_alerts) == 1
    assert "1 h 30 min" in user_alerts[0]["text"]
    assert "90 min" not in user_alerts[0]["text"]
    assert len(server.pending_alerts) == 1
    session_text = server.pending_alerts[0]["text"]
    assert "1 h 30 min" in session_text
    assert "90 min" not in session_text


def test_untracked_no_progress_alert_rolls_over_hours(tmp_path, monkeypatch):
    """D4: runs.poll_runs formats stall_minutes=90 as '1 h 30 min' (never '90 min') when untracking a run with no progress."""
    server, board_id, _ = _make_server(tmp_path)
    missing_log = tmp_path / "missing.log"
    started = "2026-11-18T10:00:00.000Z"
    server.log.append(
        {
            "ts": started,
            "type": "run_track",
            "id": "r2",
            "session": board_id,
            "name": "daemon",
            "log": str(missing_log),
            "pid": os.getpid(),
            "stall_minutes": 90.0,
        }
    )
    monkeypatch.setattr("flotilla.telemetry.runs.time.time", lambda: epoch(started) + 91 * 60)

    runs.poll_runs(server)
    assert len(server.pending_alerts) == 1
    session_text = server.pending_alerts[0]["text"]
    assert "1 h 30 min" in session_text
    assert "90 min" not in session_text


# ---- D1 & D2: Frontend formatters and call sites


def _run_format_ts(expr: str):
    format_ts = (REPO / "frontend" / "src" / "entities" / "sessions" / "format.ts").as_uri()
    script = (
        f"import * as fmt from {json.dumps(format_ts)};\n"
        f"const result = ({expr})(fmt);\n"
        f"console.log(JSON.stringify(result));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout)


def test_frontend_format_elapsed_rolls_over_and_clamps():
    """D1: format.ts exports formatElapsed rolling over s -> min -> h -> d and clamping negative/non-finite to '0 s'."""
    got = _run_format_ts(
        """(fmt) => {
            if (typeof fmt.formatElapsed !== 'function') {
                throw new Error('formatElapsed is not exported from format.ts');
            }
            return {
                zero: fmt.formatElapsed(0),
                sec: fmt.formatElapsed(42),
                sec_max: fmt.formatElapsed(59),
                min_sec: fmt.formatElapsed(125),
                min_max: fmt.formatElapsed(3599),
                hour_min: fmt.formatElapsed(5400),
                hour_max: fmt.formatElapsed(86399),
                day_zero: fmt.formatElapsed(86400),
                day_hour: fmt.formatElapsed(108000),
                two_days: fmt.formatElapsed(2 * 86400 + 3 * 3600),
                neg: fmt.formatElapsed(-5),
                nan: fmt.formatElapsed(Number.NaN),
                inf: fmt.formatElapsed(Number.POSITIVE_INFINITY),
            };
        }"""
    )
    assert got == {
        "zero": "0 s",
        "sec": "42 s",
        "sec_max": "59 s",
        "min_sec": "2 min 05 s",
        "min_max": "59 min 59 s",
        "hour_min": "1 h 30 min",
        "hour_max": "23 h 59 min",
        "day_zero": "1 d 0 h",
        "day_hour": "1 d 6 h",
        "two_days": "2 d 3 h",
        "neg": "0 s",
        "nan": "0 s",
        "inf": "0 s",
    }


def test_frontend_format_duration_keeps_tenths_and_rolls_over_days():
    """D1, DT1: format.ts formatDuration returns '<0.1 s' when rounded tenths are 0, keeps tenths under 59.95 s, and rolls >= 59.95 s through min, h, d."""
    got = _run_format_ts(
        """(fmt) => {
            if (typeof fmt.formatDuration !== 'function') {
                throw new Error('formatDuration is not exported from format.ts');
            }
            return {
                zero: fmt.formatDuration(0),
                sub_50ms_tiny: fmt.formatDuration(0.002),
                sub_50ms_edge: fmt.formatDuration(0.049),
                at_50ms: fmt.formatDuration(0.05),
                tenths: fmt.formatDuration(42.3),
                before_rollover: fmt.formatDuration(59.94),
                at_rollover: fmt.formatDuration(59.95),
                min_sec: fmt.formatDuration(125),
                hour_min: fmt.formatDuration(5400),
                day_zero: fmt.formatDuration(86400),
                day_hour: fmt.formatDuration(108000),
                two_days: fmt.formatDuration(2 * 86400 + 3 * 3600),
                neg: fmt.formatDuration(-5),
                nan: fmt.formatDuration(Number.NaN),
                inf: fmt.formatDuration(Number.POSITIVE_INFINITY),
                neg_inf: fmt.formatDuration(Number.NEGATIVE_INFINITY),
            };
        }"""
    )
    assert got == {
        "zero": "<0.1 s",
        "sub_50ms_tiny": "<0.1 s",
        "sub_50ms_edge": "<0.1 s",
        "at_50ms": "0.1 s",
        "tenths": "42.3 s",
        "before_rollover": "59.9 s",
        "at_rollover": "1 min 00 s",
        "min_sec": "2 min 05 s",
        "hour_min": "1 h 30 min",
        "day_zero": "1 d 0 h",
        "day_hour": "1 d 6 h",
        "two_days": "2 d 3 h",
        "neg": "<0.1 s",
        "nan": "<0.1 s",
        "inf": "<0.1 s",
        "neg_inf": "<0.1 s",
    }


FRONTEND_CALL_SITES = [
    (
        "frontend/src/entities/sessions/activity.ts",
        ["formatAge"],
    ),
    (
        "frontend/src/app/Shell.tsx",
        ["shortLeft", "formatDuration"],
    ),
    (
        "frontend/src/entities/usage/UsageLeftPage.tsx",
        ["formatAge", "formatDuration"],
    ),
    (
        "frontend/src/entities/sessions/DoingPanel.tsx",
        ["formatAge"],
    ),
    (
        "frontend/src/entities/sessions/AgentsTab.tsx",
        ["formatAge"],
    ),
    (
        "frontend/src/entities/harness/HarnessPage.tsx",
        ["formatAge"],
    ),
    (
        "frontend/src/entities/runs/RunsPage.tsx",
        ["${selected.stall_minutes} min"],
    ),
]


@pytest.mark.parametrize("rel_path,forbidden", FRONTEND_CALL_SITES, ids=[p.split("/")[-1] for p, _ in FRONTEND_CALL_SITES])
def test_frontend_call_site_uses_format_elapsed(rel_path, forbidden):
    """D2: Each frontend duration/age call site imports and calls formatElapsed and removes its old formatter."""
    text = (REPO / rel_path).read_text(encoding="utf-8")
    assert re.search(
        r"import\s*\{[^}]*\bformatElapsed\b[^}]*\}\s*from\s*['\"][^'\"]*format['\"]",
        text,
        re.DOTALL,
    ), f"{rel_path} does not import formatElapsed from format.ts"
    assert re.search(r"\bformatElapsed\(", text), f"{rel_path} does not call formatElapsed("
    for needle in forbidden:
        assert needle not in text, f"{rel_path} still contains {needle!r}"


# ---- D5: docs/roadmap.md


def test_roadmap_removes_completed_durations_item():
    """D5: docs/roadmap.md removes 'Durations roll over into the next unit everywhere'."""
    roadmap = (REPO / "docs" / "roadmap.md").read_text(encoding="utf-8")
    assert "Durations roll over into the next unit everywhere" not in roadmap
