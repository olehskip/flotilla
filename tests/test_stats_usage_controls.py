"""Stats aggregation and threshold-based queue holds."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import date
from unittest.mock import AsyncMock, Mock

from flotilla.lifecycle import auto_hibernate
from flotilla import control
from flotilla.coordination import sends
from flotilla.usage import usage_pause
from flotilla.usage.activity_stats import activity, mcp_tools, memory_tools
from flotilla.lifecycle.compaction_events import record_native, record_safe, safe_item
from flotilla.sdk import epoch_ts
from test_alert_fixes import make_server


def test_usage_hold_releases_on_reset_only_for_auto_continue(tmp_path, monkeypatch):
    """Hold the queue as utilization crosses its threshold without sending a runner command."""
    server, _ = make_server(tmp_path)
    board = server.log.board
    session = board["sessions"]["w1"]
    session.update(kind="sdk", driver="claude")
    now = 1_900_000_000
    monkeypatch.setattr(usage_pause.time, "time", lambda: now)
    monkeypatch.setattr(server, "settings", lambda *_: {"model": "sonnet"})
    board["settings"]["pause_five_hour_pct"] = 80
    board["rate_limits"]["five_hour"] = {
        "utilization": 0.8,
        "resets_at": epoch_ts(now + 100),
    }
    board["rate_limits"]["codex_seven_day"] = {
        "utilization": 1,
        "resets_at": epoch_ts(now + 400),
    }
    usage_pause.advance(server)
    assert session["usage_pause"] == {
        "driver": "claude",
        "until": epoch_ts(now + 100),
        "window": usage_pause.FIVE_HOUR,
    }

    call = AsyncMock()
    monkeypatch.setattr(sends, "runner_call", call)
    asyncio.run(sends.send_item(server, "w1", session, {}))
    call.assert_not_awaited()
    monkeypatch.setattr(auto_hibernate, "is_sleeping", lambda _: True)
    wake = Mock()
    monkeypatch.setattr(auto_hibernate, "ensure_awake", wake)
    queued = asyncio.run(control.send(server, "w1", "hold this prompt"))
    assert queued["state"] == "queued"
    assert server.queue_reasons[queued["id"]].startswith("paused for usage until ")
    wake.assert_not_called()

    # 1-2s resets_at clock jitter does not spam duplicate session_usage_pause events.
    before_events = len(server.log.events)
    board["rate_limits"]["five_hour"]["resets_at"] = epoch_ts(now + 101)
    usage_pause.advance(server)
    assert len(server.log.events) == before_events

    # Window reset with auto_continue=False stays held until manual resume.
    now += 105
    usage_pause.advance(server)
    assert session["usage_pause"] is not None
    assert usage_pause.resume(server, "w1", session)
    assert session["usage_pause"] is None
    assert not usage_pause.resume(server, "w1", session)

    # Window reset with auto_continue=True releases automatically.
    board["rate_limits"]["five_hour"]["resets_at"] = epoch_ts(now + 100)
    board["settings"]["auto_continue"] = True
    usage_pause.advance(server)
    assert session["usage_pause"] is not None
    now += 100
    usage_pause.advance(server)
    assert session["usage_pause"] is None

    # Manual "Resume now" before window reset bypasses the current window (including jitter)
    # without touching the threshold, and re-arms automatically on the next window.
    board["rate_limits"]["five_hour"]["resets_at"] = epoch_ts(now + 100)
    board["settings"]["pause_weekly_pct"] = 80
    usage_pause.advance(server)
    assert session["usage_pause"] is not None
    assert usage_pause.resume(server, "w1", session)
    assert session["usage_pause"] is None
    assert session["usage_pause_bypass"]["windows"] == {
        usage_pause.FIVE_HOUR: epoch_ts(now + 100)
    }
    # Second resume while already unpaused/bypassed is a no-op (no duplicate events).
    before_dup = len(server.log.events)
    assert not usage_pause.resume(server, "w1", session)
    assert len(server.log.events) == before_dup
    # Subsequent polls (even with 1s jitter) do not re-pause the bypassed window.
    board["rate_limits"]["five_hour"]["resets_at"] = epoch_ts(now + 101)
    usage_pause.advance(server)
    assert session["usage_pause"] is None
    # Changing the global threshold clears bypass on inheriting sessions and re-evaluates.
    server.log.append(
        {"type": "setting", "key": usage_pause.FIVE_HOUR, "value": 75}
    )
    assert session["usage_pause_bypass"] is None
    usage_pause.advance(server)
    assert session["usage_pause"] is not None
    assert usage_pause.resume(server, "w1", session)
    assert session["usage_pause"] is None
    # Next window (hours later) re-arms the pause automatically.
    board["rate_limits"]["five_hour"]["resets_at"] = epoch_ts(now + 18_000)
    usage_pause.advance(server)
    assert session["usage_pause"] is not None
    # Updating the session override clears bypass and disabling the threshold releases immediately.
    server.log.append(
        {
            "type": "session_continue_settings",
            "session": session["id"],
            "auto_continue": None,
            "continue_week_left_pct": None,
            "pause_five_hour_pct": 0,
            "pause_weekly_pct": None,
        }
    )
    assert session["usage_pause_bypass"] is None
    assert usage_pause.resume(server, "w1", session)
    assert session["usage_pause"] is None


def test_usage_session_override_and_driver_windows(tmp_path):
    """Respect explicit zero, match the driver, and use the later overlapping reset."""
    server, _ = make_server(tmp_path)
    board = server.log.board
    session = board["sessions"]["w1"]
    session.update(kind="sdk", driver="claude")
    now = 1_900_000_000
    board["settings"].update(pause_five_hour_pct=70, pause_weekly_pct=85)
    board["rate_limits"].update(
        {
            "five_hour": {"utilization": 0.7, "resets_at": epoch_ts(now + 100)},
            "seven_day": {"utilization": 0.85, "resets_at": epoch_ts(now + 200)},
            "codex_seven_day": {"utilization": 1, "resets_at": epoch_ts(now + 300)},
        }
    )
    assert usage_pause.active_window(board, session, now) == (epoch_ts(now + 200), usage_pause.WEEKLY)
    session["pause_weekly_pct"] = 0
    assert usage_pause.active_window(board, session, now) == (epoch_ts(now + 100), usage_pause.FIVE_HOUR)
    session["pause_five_hour_pct"] = 0
    assert usage_pause.active_window(board, session, now) is None


def test_stats_count_only_local_tool_names_and_event_totals(tmp_path):
    """Aggregate a read-only scratch activity database without returning arguments."""
    path = tmp_path / "activity.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE agent_events (payload TEXT)")
        db.executemany(
            "INSERT INTO agent_events VALUES (?)",
            [
                (
                    json.dumps(
                        {"tool": "search_graph", "phase": "start", "detail": "private"}
                    ),
                ),
                (
                    json.dumps(
                        {
                            "tool": "mcp__codebase-memory-mcp__search_graph",
                            "phase": "start",
                        }
                    ),
                ),
                (json.dumps({"tool": "search_graph", "phase": "end"}),),
                (json.dumps({"tool": "Read", "phase": "start"}),),
                ("malformed",),
            ],
        )
        db.commit()
    assert mcp_tools(
        [{"tool": "mcp__flotilla__runs", "calls": 3}], memory_tools(path)
    ) == [
        {"server": "flotilla", "tool": "runs", "source": "Transcript", "calls": 3},
        {
            "server": "codebase-memory-mcp",
            "tool": "search_graph",
            "source": "Local activity",
            "calls": 2,
        },
    ]
    assert not memory_tools(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()
    inaccessible = Mock()
    inaccessible.is_file.side_effect = PermissionError
    assert not memory_tools(inaccessible)
    rows = activity(
        [
            {"type": "session_error", "ts": "2026-02-01T10:00:00Z", "text": "boom"},
            {"type": "run_state", "ts": "2026-02-01T10:00:00Z", "state": "ended"},
            {"type": "session_compaction", "ts": "2026-02-01T10:00:00Z", "auto": True},
            {
                "type": "session_compaction",
                "ts": "2026-02-01T10:00:00Z",
                "observed_ts": "2026-01-30T10:00:00Z",
                "auto": True,
            },
            {"type": "reload", "ts": "2026-01-30T10:00:00Z", "step": "ok"},
        ],
        date(2026, 2, 1),
        1,
    )
    assert {row["name"]: row["count"] for row in rows if row["count"]} == {
        "Turn errors": 1,
        "Runs ended": 1,
        "Compactions": 1,
        "Auto-compactions": 1,
    }


def test_compaction_tracks_trigger_and_counts_without_relogging(tmp_path):
    """Use one durable native event and one Safe compact marker per observation."""
    server, _ = make_server(tmp_path)
    item = {
        "ts": "2026-02-01T10:00:00Z",
        "auto": True,
        "pre_tokens": 700,
        "post_tokens": 100,
        "trigger": "auto",
        "duration_ms": None,
    }
    record_native(server, "w1", "native", [item])
    record_native(server, "w1", "native", [item])
    record_safe(server, "w1", "safe", False, 1200)
    events = [
        event for event in server.log.events if event["type"] == "session_compaction"
    ]
    assert [(e["auto"], e["pre_tokens"], e["post_tokens"]) for e in events] == [
        (True, 700, 100),
        (False, 1200, None),
    ]
    assert safe_item(server.log.board, "safe") == {
        "kind": "compaction",
        "ts": events[1]["ts"],
        "trigger": "manual",
        "auto": False,
        "pre_tokens": 1200,
        "post_tokens": None,
        "duration_ms": None,
        "summary": None,
    }
