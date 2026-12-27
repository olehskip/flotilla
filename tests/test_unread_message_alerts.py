"""Tests for specs/unread-message-alerts.md (D1-D14): unread-message alerting, seen sync, Telegram, frontend, and properties."""

import asyncio
import json
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from board_fixtures import assistant, at, text as text_block, tool_result, tool_use, usage, user_prompt
from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from mcp_fixtures import mcp_session, stable_id
from night_helpers import seed_events
from node_runner import run_node_eval
from sdk_fixtures import sdk, sdk_new  # noqa: F401
from test_alert_user_frontend import FRONTEND, PREAMBLE as NOTIFY_PREAMBLE, needs_node
from test_phone_toasts import _run_node as _run_phone_node
from test_starred import AUTH, add_session, make_starred_app
from test_telegram import CHAT, TG_WAIT, board_link, link, reply_text, start_tg, tg, tg_quiet, wait_sent  # noqa: F401

from flotilla.coordination import alerts, questions
from flotilla import control
from flotilla.lifecycle.chat import ChatReader, one_line
from flotilla.drivers.antigravity import AntigravityTranscripts
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, EventLog, empty_board, fold, resolve_renames
from flotilla.coordination.messages import epoch
from flotilla.server import Config, Server
from flotilla.lifecycle.transcripts import SessionTranscripts

W1 = "id-w1"
W2 = "id-w2"
W3 = "id-w3"
T0 = "2026-12-15T10:00:00.000Z"


def _ua():
    """Import flotilla.coordination.unread_alerts lazily."""
    from flotilla.coordination import unread_alerts

    return unread_alerts


def _session_new(
    name: str = "w1",
    sid: str = W1,
    conv_id: str = "conv-1",
    *,
    kind: str = "sdk",
    driver: str = "claude",
    ts: str = T0,
    parent: str | None = None,
) -> dict:
    ev = {
        "type": "session_new",
        "kind": kind,
        "agent": "claude" if driver == "claude" else driver,
        "driver": driver,
        "id": sid,
        "name": name,
        "screen": f"flotilla_{name}",
        "dir": f"/work/{name}",
        "session_id": conv_id,
        "ts": ts,
    }
    if parent is not None:
        ev["parent"] = parent
    return ev


def _session_state(
    name: str = "w1",
    conv_id: str = "conv-1",
    *,
    running: bool = True,
    status: str = "idle",
    ts: str = at(T0, 1),
) -> dict:
    return {
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": status,
        "session_id": conv_id,
        "cwd": f"/work/{name}",
        "ts": ts,
    }


def _make_server(tmp_path: Path, events: list[dict] | None = None) -> tuple[Server, Path]:
    home = Path(tempfile.mkdtemp(prefix="uma-", dir="/tmp"))
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>")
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
    for ev in events or []:
        server.log.append(dict(ev))
    return server, home


def _attach_transcript(server: Server, name: str, records: list[dict]) -> SessionTranscripts | AntigravityTranscripts:
    """Write JSONL transcript records for a session and load them into server.transcripts."""
    session = server.log.board["sessions"][name]
    conv_id = session["session_id"]
    driver = session.get("driver") or "claude"
    if driver == "antigravity":
        path = server.config.state / "antigravity" / f"{conv_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        st_tr: SessionTranscripts | AntigravityTranscripts = AntigravityTranscripts(server.config.state, conv_id)
    else:
        path = server.config.claude_home / "projects" / "x" / f"{conv_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        st_tr = SessionTranscripts(server.config.claude_home, conv_id)
    st_tr.update(server.config.harness)
    server.transcripts[conv_id] = st_tr
    return st_tr


def _new_msg_alerts(server: Server, stable: str | None = None) -> list[dict]:
    return [
        e
        for e in server.log.events
        if e.get("type") == "user_alert"
        and e.get("kind") == "new_message"
        and (stable is None or e.get("session") == stable)
    ]


def _turn(user_ts: str, reply_ts: str, prompt: str, reply: str, mid: str) -> list[dict]:
    return [
        user_prompt(user_ts, prompt),
        assistant(reply_ts, mid, [text_block(reply)], usage(1, 2, 0, 0)),
    ]


def _run_node(body: str, args: dict | None = None, *, preamble: str = NOTIFY_PREAMBLE):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + preamble
        + "\n"
        + body
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---- D1: Event log defaults, folding, rename, and replay


def test_d1_default_settings_and_session_new_init():
    """D1: DEFAULT_SETTINGS and empty_board include new_message_alert False and new_message_alert_minutes 5; session_new initializes the four per-session fields."""
    assert DEFAULT_SETTINGS["new_message_alert"] is False
    assert DEFAULT_SETTINGS["new_message_alert_minutes"] == 5

    empty = empty_board()
    assert empty["settings"]["new_message_alert"] is False
    assert empty["settings"]["new_message_alert_minutes"] == 5

    board_off = fold([_session_new("w1", W1, ts=T0)])
    s_off = board_off["sessions"]["w1"]
    assert s_off["new_message_alert"] is None
    assert s_off["new_message_alert_minutes"] is None
    assert s_off["new_message_alert_since"] is None
    assert s_off["chat_seen_ts"] is None

    t_on = at(T0, 10)
    t_new = at(T0, 20)
    board_on = fold([
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": t_on},
        _session_new("w2", W2, ts=t_new),
    ])
    s_on = board_on["sessions"]["w2"]
    assert s_on["new_message_alert"] is None
    assert s_on["new_message_alert_minutes"] is None
    assert s_on["new_message_alert_since"] == t_new
    assert s_on["chat_seen_ts"] is None


def test_d1_global_setting_transitions_and_minutes_no_reset():
    """D1: Folding global setting new_message_alert updates new_message_alert_since only for inheriting sessions on False<->True transitions; idempotent transitions and minutes changes leave since unchanged."""
    t_on_override = at(T0, 5)
    t_off_override = at(T0, 6)
    t_g_on = at(T0, 10)
    t_g_on_again = at(T0, 15)
    t_g_mins = at(T0, 20)
    t_g_off = at(T0, 25)
    t_g_off_again = at(T0, 30)

    events = [
        _session_new("s_inherit", W1, ts=T0),
        _session_new("s_on", W2, ts=at(T0, 1)),
        _session_new("s_off", W3, ts=at(T0, 2)),
        {"type": "session_message_alert_settings", "session": W2, "new_message_alert": True, "new_message_alert_minutes": None, "ts": t_on_override},
        {"type": "session_message_alert_settings", "session": W3, "new_message_alert": False, "new_message_alert_minutes": None, "ts": t_off_override},
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": t_g_on},
    ]
    b1 = fold(events)
    assert b1["sessions"]["s_inherit"]["new_message_alert_since"] == t_g_on
    assert b1["sessions"]["s_on"]["new_message_alert_since"] == t_on_override
    assert b1["sessions"]["s_off"]["new_message_alert_since"] is None

    # True -> True and new_message_alert_minutes change do NOT reset since.
    events.append({"type": "setting", "key": "new_message_alert", "value": True, "ts": t_g_on_again})
    events.append({"type": "setting", "key": "new_message_alert_minutes", "value": 1, "ts": t_g_mins})
    b2 = fold(events)
    assert b2["settings"]["new_message_alert_minutes"] == 1
    assert b2["sessions"]["s_inherit"]["new_message_alert_since"] == t_g_on
    assert b2["sessions"]["s_on"]["new_message_alert_since"] == t_on_override
    assert b2["sessions"]["s_off"]["new_message_alert_since"] is None

    # True -> False clears inheriting sessions only; explicit True stays unchanged.
    events.append({"type": "setting", "key": "new_message_alert", "value": False, "ts": t_g_off})
    b3 = fold(events)
    assert b3["sessions"]["s_inherit"]["new_message_alert_since"] is None
    assert b3["sessions"]["s_on"]["new_message_alert_since"] == t_on_override
    assert b3["sessions"]["s_off"]["new_message_alert_since"] is None

    # False -> False leaves everything unchanged.
    events.append({"type": "setting", "key": "new_message_alert", "value": False, "ts": t_g_off_again})
    b4 = fold(events)
    assert b4["sessions"]["s_inherit"]["new_message_alert_since"] is None
    assert b4["sessions"]["s_on"]["new_message_alert_since"] == t_on_override
    assert b4["sessions"]["s_off"]["new_message_alert_since"] is None


def test_d1_session_message_alert_settings_transitions():
    """D1: Folding session_message_alert_settings sets since on effective False->True, clears on True->False, and preserves on True->True."""
    t1, t2, t3, t4 = at(T0, 10), at(T0, 20), at(T0, 30), at(T0, 40)
    events = [
        _session_new("w1", W1, ts=T0),
        {"type": "session_message_alert_settings", "session": W1, "new_message_alert": True, "new_message_alert_minutes": 2, "ts": t1},
    ]
    b = fold(events)
    assert (b["sessions"]["w1"]["new_message_alert"], b["sessions"]["w1"]["new_message_alert_minutes"], b["sessions"]["w1"]["new_message_alert_since"]) == (True, 2, t1)

    # Effective True -> True (changing minutes only): since unchanged.
    events.append({"type": "session_message_alert_settings", "session": W1, "new_message_alert": True, "new_message_alert_minutes": 10, "ts": t2})
    b = fold(events)
    assert (b["sessions"]["w1"]["new_message_alert_minutes"], b["sessions"]["w1"]["new_message_alert_since"]) == (10, t1)

    # Effective True -> False: since cleared to None.
    events.append({"type": "session_message_alert_settings", "session": W1, "new_message_alert": False, "new_message_alert_minutes": 10, "ts": t3})
    b = fold(events)
    assert (b["sessions"]["w1"]["new_message_alert"], b["sessions"]["w1"]["new_message_alert_since"]) == (False, None)

    # Global turns True while w1 is explicit False -> still None; then w1 switches False -> None (inherit) -> effective False -> True sets since.
    events.append({"type": "setting", "key": "new_message_alert", "value": True, "ts": at(T0, 35)})
    assert fold(events)["sessions"]["w1"]["new_message_alert_since"] is None
    events.append({"type": "session_message_alert_settings", "session": W1, "new_message_alert": None, "new_message_alert_minutes": None, "ts": t4})
    b = fold(events)
    assert (b["sessions"]["w1"]["new_message_alert"], b["sessions"]["w1"]["new_message_alert_since"]) == (None, t4)

    # Inherit (effective True) -> explicit True (still effective True): since stays t4.
    events.append({"type": "session_message_alert_settings", "session": W1, "new_message_alert": True, "new_message_alert_minutes": 0, "ts": at(T0, 50)})
    b = fold(events)
    assert (b["sessions"]["w1"]["new_message_alert"], b["sessions"]["w1"]["new_message_alert_minutes"], b["sessions"]["w1"]["new_message_alert_since"]) == (True, 0, t4)


def test_d1_session_seen_monotonic_name_fields_and_rename():
    """D1: session_seen is strictly monotonic; NAME_FIELDS entries are (); both event types survive session_rename and resolve_renames."""
    assert NAME_FIELDS["session_message_alert_settings"] == ()
    assert NAME_FIELDS["session_seen"] == ()

    t1, t2, t_older = at(T0, 10), at(T0, 20), at(T0, 15)
    events = [
        _session_new("w1", W1, ts=T0),
        {"type": "session_message_alert_settings", "session": W1, "new_message_alert": True, "new_message_alert_minutes": 3, "ts": at(T0, 5)},
        {"type": "session_seen", "session": W1, "seen_ts": t1, "ts": at(T0, 11)},
        {"type": "session_seen", "session": W1, "seen_ts": t2, "ts": at(T0, 21)},
        {"type": "session_seen", "session": W1, "seen_ts": t_older, "ts": at(T0, 22)},
        {"type": "session_seen", "session": W1, "seen_ts": t2, "ts": at(T0, 23)},
        {"type": "session_rename", "old": "w1", "new": "w1_renamed", "ts": at(T0, 30)},
        {"type": "session_seen", "session": W1, "seen_ts": at(T0, 35), "ts": at(T0, 36)},
    ]
    resolved = resolve_renames(events)
    assert [e["session"] for e in resolved if e["type"] in ("session_message_alert_settings", "session_seen")] == [W1] * 6

    b_before = fold(events[:-1])
    assert b_before["sessions"]["w1_renamed"]["chat_seen_ts"] == t2
    assert b_before["sessions"]["w1_renamed"]["new_message_alert"] is True
    assert b_before["sessions"]["w1_renamed"]["new_message_alert_minutes"] == 3
    assert b_before["sessions"]["w1_renamed"]["new_message_alert_since"] == at(T0, 5)

    b_after = fold(events)
    assert b_after["sessions"]["w1_renamed"]["chat_seen_ts"] == at(T0, 35)


def test_d1_board_api_live_and_at_replay(inproc):
    """D1: GET /api/board and GET /api/board?at=<ts> expose top-level new_message_alert (not new_message_alert_minutes) and all 4 per-session fields."""
    t_new = "2026-12-15T10:00:00.000Z"
    t_on = "2026-12-15T10:01:00.000Z"
    t_over = "2026-12-15T10:02:00.000Z"
    t_seen = "2026-12-15T10:03:00.000Z"
    seed_events(inproc, [
        _session_new("w1", W1, ts=t_new),
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": t_on},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 7, "ts": t_on},
        {"type": "session_message_alert_settings", "session": W1, "new_message_alert": True, "new_message_alert_minutes": 2, "ts": t_over},
        {"type": "session_seen", "session": W1, "seen_ts": t_seen, "ts": t_seen},
    ])
    inproc.start_server()

    live = inproc.board()
    assert live["new_message_alert"] is True
    assert "new_message_alert_minutes" not in live
    s = live["sessions"]["w1"]
    assert s["new_message_alert"] is True
    assert s["new_message_alert_minutes"] == 2
    assert s["new_message_alert_since"] == t_on
    assert s["chat_seen_ts"] == t_seen


# ---- D2: Global settings API & validation


def test_d2_global_settings_api_defaults_updates_and_validation(inproc):
    """D2: GET/POST /api/settings exposes defaults, logs one setting event per supplied key, preserves omitted keys, and 422s invalid values without logging."""
    inproc.start_server()
    defaults = inproc.get_json("/api/settings")
    assert defaults["new_message_alert"] is False
    assert defaults["new_message_alert_minutes"] == 5

    st1, b1 = post(inproc, "/api/settings", {"new_message_alert": True})
    assert (st1, b1["new_message_alert"], b1["new_message_alert_minutes"]) == (200, True, 5), (st1, b1)

    for valid_min in (0, 1, 1440):
        st_m, b_m = post(inproc, "/api/settings", {"new_message_alert_minutes": valid_min})
        assert (st_m, b_m["new_message_alert"], b_m["new_message_alert_minutes"]) == (200, True, valid_min), (valid_min, st_m, b_m)

    st_both, b_both = post(inproc, "/api/settings", {"new_message_alert": False, "new_message_alert_minutes": 10})
    assert (st_both, b_both["new_message_alert"], b_both["new_message_alert_minutes"]) == (200, False, 10), (st_both, b_both)

    logged = [strip_ts(e) for e in events_of(inproc, "setting")]
    assert logged == [
        {"type": "setting", "key": "new_message_alert", "value": True},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 1},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 1440},
        {"type": "setting", "key": "new_message_alert", "value": False},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 10},
    ]

    before_count = len(events_of(inproc, "setting"))
    for bad_bool in (0, 1, "true", "false", None, []):
        code, _ = post(inproc, "/api/settings", {"new_message_alert": bad_bool})
        assert code == 422, (bad_bool, code)
    for bad_min in (-1, 1441, True, False, 5.0, 2.5, "5", None):
        code, _ = post(inproc, "/api/settings", {"new_message_alert_minutes": bad_min})
        assert code == 422, (bad_min, code)
    assert len(events_of(inproc, "setting")) == before_count
    assert inproc.get_json("/api/settings")["new_message_alert"] is False
    assert inproc.get_json("/api/settings")["new_message_alert_minutes"] == 10


# ---- D3: Per-session alert settings API & effective inheritance


def test_d3_session_message_alert_settings_api_and_validation(inproc):
    """D3: POST /api/sessions/{name}/message-alert-settings works for SDK, screen, stopped, and child sessions; 404s unknown; 422s invalid or omitted fields without logging."""
    seed_events(inproc, [
        _session_new("sdk1", "id-sdk1", kind="sdk", ts=T0),
        _session_state("sdk1", running=True, status="idle", ts=at(T0, 1)),
        _session_new("scr1", "id-scr1", kind="screen", ts=at(T0, 2)),
        _session_state("scr1", running=True, status="idle", ts=at(T0, 3)),
        _session_new("stopped1", "id-stopped1", kind="sdk", ts=at(T0, 4)),
        _session_state("stopped1", running=False, status="stopped", ts=at(T0, 5)),
        _session_new("child1", "id-child1", kind="sdk", parent="id-sdk1", ts=at(T0, 6)),
        _session_state("child1", running=True, status="idle", ts=at(T0, 7)),
    ])
    inproc.start_server()

    cases = [
        ("sdk1", "id-sdk1", True, 0),
        ("scr1", "id-scr1", False, 1440),
        ("stopped1", "id-stopped1", True, None),
        ("child1", "id-child1", None, 10),
    ]
    for name, stable, flag, mins in cases:
        payload = {"new_message_alert": flag, "new_message_alert_minutes": mins}
        code, body = post(inproc, f"/api/sessions/{name}/message-alert-settings", payload)
        assert (code, body) == (200, payload), (name, code, body)
        s = inproc.board()["sessions"][name]
        assert (s["new_message_alert"], s["new_message_alert_minutes"]) == (flag, mins)

    logged = [strip_ts(e) for e in events_of(inproc, "session_message_alert_settings")]
    assert logged == [
        {"type": "session_message_alert_settings", "session": stable, "new_message_alert": flag, "new_message_alert_minutes": mins}
        for _, stable, flag, mins in cases
    ]

    code_404, body_404 = post(inproc, "/api/sessions/nobody/message-alert-settings", {"new_message_alert": True, "new_message_alert_minutes": None})
    assert code_404 == 404
    assert "unknown session nobody" in json.dumps(body_404)

    before = len(events_of(inproc, "session_message_alert_settings"))
    bad_payloads = [
        {},
        {"new_message_alert": True},
        {"new_message_alert_minutes": 5},
        {"new_message_alert": 1, "new_message_alert_minutes": None},
        {"new_message_alert": "true", "new_message_alert_minutes": None},
        {"new_message_alert": True, "new_message_alert_minutes": -1},
        {"new_message_alert": True, "new_message_alert_minutes": 1441},
        {"new_message_alert": True, "new_message_alert_minutes": True},
        {"new_message_alert": True, "new_message_alert_minutes": False},
        {"new_message_alert": True, "new_message_alert_minutes": 2.5},
        {"new_message_alert": True, "new_message_alert_minutes": "5"},
    ]
    for bad in bad_payloads:
        code_422, _ = post(inproc, "/api/sessions/sdk1/message-alert-settings", bad)
        assert code_422 == 422, (bad, code_422)
    assert len(events_of(inproc, "session_message_alert_settings")) == before


@pytest.mark.parametrize(
    ("global_on", "global_min", "sess_on", "sess_min", "expected"),
    [
        (False, 5, None, None, (False, 5)),
        (False, 5, True, None, (True, 5)),
        (False, 5, True, 0, (True, 0)),
        (True, 5, False, 1, (False, 1)),
        (True, 5, None, 10, (True, 10)),
    ],
)
def test_d3_effective_inheritance_matrix(global_on, global_min, sess_on, sess_min, expected):
    """D3: effective(board, session) resolves all 5 inheritance combinations accurately."""
    ua = _ua()
    board = empty_board()
    board["settings"]["new_message_alert"] = global_on
    board["settings"]["new_message_alert_minutes"] = global_min
    session = {"new_message_alert": sess_on, "new_message_alert_minutes": sess_min}
    assert ua.effective(board, session) == expected


# ---- D4: Timer firing, alert payload, 0-minute immediate mode, and 1440-minute formatting


@pytest.mark.parametrize("running,status", [(True, "idle"), (False, "stopped")])
def test_d4_timer_firing_exact_payload_and_preview(tmp_path, running, status):
    """D4: With effective (True, 5), idle or stopped session raises no alert at T1 + 5m - 1s and raises one exact user_alert at T1 + 5m with one_line(text, 300) preview."""
    ua = _ua()
    t_reply = at(T0, 30)
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        _session_new("w1", W1, ts=at(T0, 1)),
        _session_state("w1", running=running, status=status, ts=at(T0, 2)),
    ])
    try:
        _attach_transcript(server, "w1", _turn(at(T0, 10), t_reply, "run tests", "Tests passed.\nAll green.", "m1"))
        due = epoch(t_reply) + 5 * ua.MINUTE_SECONDS
        ua.check_new_message_alerts(server, due - 1)
        assert _new_msg_alerts(server, W1) == []

        ua.check_new_message_alerts(server, due)
        raised = _new_msg_alerts(server, W1)
        assert len(raised) == 1, raised
        ev = raised[0]
        assert ev["kind"] == "new_message"
        assert ev["session"] == W1
        assert ev["text"] == "Unread for 5 min: Tests passed. All green."
        assert ev["data"] == {
            "reply_ts": t_reply,
            "first_unread_ts": t_reply,
            "unread_count": 1,
            "delay_minutes": 5,
            "preview": "Tests passed. All green.",
        }
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


def test_d4_preview_truncated_via_one_line_300(tmp_path):
    """D4: Long multiline assistant replies have preview collapsed and capped via one_line(text, 300)."""
    ua = _ua()
    long_reply = "Line one " + ("alpha " * 80) + "\nLine two"
    expected_preview = one_line(long_reply, 300)
    t_reply = at(T0, 20)
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0, "ts": T0},
        _session_new("w1", W1, ts=at(T0, 1)),
        _session_state("w1", running=True, status="idle", ts=at(T0, 2)),
    ])
    try:
        _attach_transcript(server, "w1", _turn(at(T0, 10), t_reply, "summarize", long_reply, "m1"))
        ua.check_new_message_alerts(server, epoch(t_reply))
        [ev] = _new_msg_alerts(server, W1)
        assert ev["data"]["preview"] == expected_preview
        assert len(ev["data"]["preview"]) <= 300
        assert ev["text"] == f"New reply: {expected_preview}"
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


def test_d4_immediate_zero_minutes_single_multi_and_clock_skew(tmp_path):
    """D4: With effective (True, 0), check_new_message_alerts fires immediately even when now < epoch(T1) (clock skew), using 'New reply: ' for 1 and 'New replies (N): ' for N > 1."""
    ua = _ua()
    t1, t2 = at(T0, 30), at(T0, 40)
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0, "ts": T0},
        _session_new("w1", W1, "c1", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 2)),
        _session_new("w2", W2, "c2", ts=at(T0, 1)),
        _session_state("w2", "c2", running=True, status="idle", ts=at(T0, 2)),
    ])
    try:
        _attach_transcript(server, "w1", _turn(at(T0, 10), t1, "p1", "Single done", "m1"))
        _attach_transcript(server, "w2", _turn(at(T0, 10), t1, "p1", "First reply", "m1") + _turn(at(T0, 35), t2, "p2", "Second reply", "m2"))

        # Simulate clock skew: now is 5 seconds BEFORE t1
        ua.check_new_message_alerts(server, epoch(t1) - 5)

        [ev1] = _new_msg_alerts(server, W1)
        assert ev1["text"] == "New reply: Single done"
        assert ev1["data"] == {
            "reply_ts": t1,
            "first_unread_ts": t1,
            "unread_count": 1,
            "delay_minutes": 0,
            "preview": "Single done",
        }

        [ev2] = _new_msg_alerts(server, W2)
        assert ev2["text"] == "New replies (2): Second reply"
        assert ev2["data"] == {
            "reply_ts": t2,
            "first_unread_ts": t1,
            "unread_count": 2,
            "delay_minutes": 0,
            "preview": "Second reply",
        }
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


def test_d4_1440_minutes_duration_formatting(tmp_path):
    """D4: With effective (True, 1440), alert text starts with 'Unread for 1 d 0 h: ' using format_duration(1440 * 60)."""
    ua = _ua()
    t_reply = at(T0, 20)
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 1440, "ts": T0},
        _session_new("w1", W1, ts=at(T0, 1)),
        _session_state("w1", running=True, status="idle", ts=at(T0, 2)),
    ])
    try:
        _attach_transcript(server, "w1", _turn(at(T0, 10), t_reply, "hi", "Ready for review", "m1"))
        due = epoch(t_reply) + 1440 * ua.MINUTE_SECONDS
        ua.check_new_message_alerts(server, due - 1)
        assert _new_msg_alerts(server, W1) == []
        ua.check_new_message_alerts(server, due)
        [ev] = _new_msg_alerts(server, W1)
        assert ev["text"] == "Unread for 1 d 0 h: Ready for review"
        assert ev["data"]["delay_minutes"] == 1440
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


def test_d4_empty_whitespace_and_tool_only_turns_ignored(tmp_path):
    """D4: Empty/whitespace assistant blocks and tool/thinking-only completed turns never trigger a new_message alert."""
    ua = _ua()
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0, "ts": T0},
        _session_new("w1", W1, ts=at(T0, 1)),
        _session_state("w1", running=True, status="idle", ts=at(T0, 2)),
    ])
    try:
        records = [
            user_prompt(at(T0, 10), "turn 1"),
            assistant(at(T0, 12), "m1", [{"type": "thinking", "thinking": "pondering"}], usage(1, 1, 0, 0)),
            assistant(at(T0, 13), "m1", [tool_use("tu1", "Bash", {"command": "true"})], usage(1, 1, 0, 0)),
            tool_result(at(T0, 14), "tu1"),
            user_prompt(at(T0, 20), "turn 2"),
            assistant(at(T0, 22), "m2", [text_block("")], usage(1, 1, 0, 0)),
            user_prompt(at(T0, 30), "turn 3"),
            assistant(at(T0, 32), "m3", [text_block("   \n\t  ")], usage(1, 1, 0, 0)),
        ]
        _attach_transcript(server, "w1", records)
        ua.check_new_message_alerts(server, epoch(at(T0, 1000)))
        assert _new_msg_alerts(server, W1) == []
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


# ---- D5: No spam on historical replies, enable transitions, take-over, clear, switch-agent, and restore


def test_d5_no_spam_on_all_five_historical_cases(tmp_path):
    """D5: Old reply at T_old triggers 0 alerts on global False->True, session False/None->True, False->None inherit, session_new/take_over, and clear/switch-agent/restore; only replies > watermark fire."""
    ua = _ua()
    t_old = at(T0, -7200)  # 2 hours ago
    t_g_early = at(T0, -8000)
    t_enable = at(T0, 100)
    t_new_reply = at(T0, 200)

    # Case 1: global False -> True at t_enable > t_old
    # Case 2: session override None/False -> True at t_enable > t_old
    # Case 4: session_new / take_over resuming transcript with reply <= session_new.ts
    # Case 5: clear / switch-agent / restore with conversation_since[name] >= t_old
    server, home = _make_server(tmp_path, [
        _session_new("s_global", "id-1", "c1", ts=at(T0, -9000)),
        _session_state("s_global", "c1", running=True, status="idle", ts=at(T0, -8999)),
        _session_new("s_override", "id-2", "c2", ts=at(T0, -9000)),
        _session_state("s_override", "c2", running=True, status="idle", ts=at(T0, -8999)),
        _session_new("s_takeover", "id-4", "c4", ts=t_enable),
        _session_state("s_takeover", "c4", running=True, status="idle", ts=at(t_enable, 1)),
        _session_new("s_cleared", "id-5", "c5", ts=at(T0, -9000)),
        _session_state("s_cleared", "c5", running=True, status="idle", ts=at(T0, -8999)),
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0, "ts": at(T0, -9000)},
        {"type": "session_message_alert_settings", "session": "id-2", "new_message_alert": True, "new_message_alert_minutes": 0, "ts": t_enable},
        {"type": "session_message_alert_settings", "session": "id-4", "new_message_alert": True, "new_message_alert_minutes": 0, "ts": t_enable},
        {"type": "session_message_alert_settings", "session": "id-5", "new_message_alert": True, "new_message_alert_minutes": 0, "ts": t_g_early},
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": t_enable},
    ])
    try:
        server.log.conversation_since["s_cleared"] = t_enable
        for name in ("s_global", "s_override", "s_takeover", "s_cleared"):
            _attach_transcript(server, name, _turn(at(t_old, -10), t_old, "old q", "old answer", "m0"))

        ua.check_new_message_alerts(server, epoch(at(t_enable, 600)))
        assert _new_msg_alerts(server) == []

        # New reply strictly after watermark DOES fire.
        _attach_transcript(
            server,
            "s_global",
            _turn(at(t_old, -10), t_old, "old q", "old answer", "m0")
            + _turn(at(t_new_reply, -5), t_new_reply, "new q", "fresh answer", "m1"),
        )
        ua.check_new_message_alerts(server, epoch(t_new_reply))
        raised = _new_msg_alerts(server, "id-1")
        assert len(raised) == 1 and raised[0]["data"]["reply_ts"] == t_new_reply
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)

    # Case 3: global True from t_g_early < t_old, session overridden False when t_old arrived, then False -> None (inherit) at t_enable > t_old.
    server3, home3 = _make_server(tmp_path / "case3", [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": t_g_early},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0, "ts": t_g_early},
        _session_new("s_inherit", "id-3", "c3", ts=at(t_g_early, 1)),
        _session_state("s_inherit", "c3", running=True, status="idle", ts=at(t_g_early, 2)),
        {"type": "session_message_alert_settings", "session": "id-3", "new_message_alert": False, "new_message_alert_minutes": None, "ts": at(t_g_early, 3)},
        {"type": "session_message_alert_settings", "session": "id-3", "new_message_alert": None, "new_message_alert_minutes": None, "ts": t_enable},
    ])
    try:
        _attach_transcript(server3, "s_inherit", _turn(at(t_old, -10), t_old, "old q", "old answer", "m0"))
        ua.check_new_message_alerts(server3, epoch(at(t_enable, 600)))
        assert _new_msg_alerts(server3, "id-3") == []
    finally:
        server3.log.db.close()
        shutil.rmtree(home3, ignore_errors=True)


def test_d5_changing_minutes_does_not_reset_since_global_and_session(tmp_path):
    """D5: Changing new_message_alert_minutes (5 -> 1) globally or per-session while alerting stays True keeps new_message_alert_since and fires immediately for a 2-min-old reply."""
    ua = _ua()
    t_reply = at(T0, 10)
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 5, "ts": T0},
        _session_new("w1", W1, "c1", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 2)),
        _session_new("w2", W2, "c2", ts=at(T0, 1)),
        _session_state("w2", "c2", running=True, status="idle", ts=at(T0, 2)),
    ])
    try:
        _attach_transcript(server, "w1", _turn(at(T0, 5), t_reply, "q1", "reply 1", "m1"))
        _attach_transcript(server, "w2", _turn(at(T0, 5), t_reply, "q2", "reply 2", "m2"))

        t_2min = epoch(t_reply) + 2 * ua.MINUTE_SECONDS
        ua.check_new_message_alerts(server, t_2min)
        assert _new_msg_alerts(server) == []

        # Per-session minutes change 5 -> 1 for w2 (still effective True)
        since_w2_before = server.log.board["sessions"]["w2"]["new_message_alert_since"]
        server.log.append({
            "type": "session_message_alert_settings",
            "session": W2,
            "new_message_alert": None,
            "new_message_alert_minutes": 1,
            "ts": at(t_reply, 2 * ua.MINUTE_SECONDS),
        })
        assert server.log.board["sessions"]["w2"]["new_message_alert_since"] == since_w2_before
        ua.check_new_message_alerts(server, t_2min)
        assert len(_new_msg_alerts(server, W2)) == 1
        assert _new_msg_alerts(server, W1) == []

        # Global minutes change 5 -> 1 for w1
        since_w1_before = server.log.board["sessions"]["w1"]["new_message_alert_since"]
        server.log.append({
            "type": "setting",
            "key": "new_message_alert_minutes",
            "value": 1,
            "ts": at(t_reply, 2 * ua.MINUTE_SECONDS + 1),
        })
        assert server.log.board["sessions"]["w1"]["new_message_alert_since"] == since_w1_before
        ua.check_new_message_alerts(server, t_2min + 1)
        assert len(_new_msg_alerts(server, W1)) == 1
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


# ---- D6: Multi-step turns, busy/waiting/unknown gating, and mid-turn boundaries


def test_d6_turn_is_open_gating_busy_waiting_unknown_and_open_tools(tmp_path, monkeypatch):
    """D6: turn_is_open gates running sessions when status is busy/waiting/unknown or open_tools is non-empty, even at 0 min; idle without open_tools (including Antigravity parked) and stopped sessions alert."""
    ua = _ua()
    t_reply = at(T0, 15)
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 0, "ts": T0},
        _session_new("w1", W1, "c1", driver="antigravity", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 2)),
    ])
    try:
        st_tr = _attach_transcript(server, "w1", _turn(at(T0, 5), t_reply, "q", "mid-turn narration", "m1"))
        session = server.log.board["sessions"]["w1"]

        for non_idle in ("busy", "waiting", "unknown"):
            monkeypatch.setattr(server, "board_status", lambda n, s, _st=non_idle: _st)
            assert ua.turn_is_open(server, "w1", session, st_tr.main.chat) is True
            ua.check_new_message_alerts(server, epoch(t_reply) + 3600)
            assert _new_msg_alerts(server, W1) == [], non_idle

        # Status idle, but an open tool call is still in transcript -> turn_is_open True, no alert.
        monkeypatch.setattr(server, "board_status", lambda n, s: "idle")
        st_open = _attach_transcript(server, "w1", [
            user_prompt(at(T0, 5), "q"),
            assistant(t_reply, "m1", [text_block("running tool"), tool_use("tu1", "Bash", {"command": "sleep 60"})], usage(1, 1, 0, 0)),
        ])
        assert bool(st_open.main.chat.open_tools) is True
        assert ua.turn_is_open(server, "w1", session, st_open.main.chat) is True
        ua.check_new_message_alerts(server, epoch(t_reply) + 3600)
        assert _new_msg_alerts(server, W1) == []

        # Antigravity parked on background task/subagent: status == "idle", open_tools empty -> turn_is_open False -> alerts!
        server.runners["c1"] = SimpleNamespace(
            connected=True,
            busy=False,
            phase="idle",
            questions={},
            background_tasks=[{"id": "subagent:s1", "kind": "subagent", "label": "worker"}],
            running_subagents=["s1"],
            running_delegates=[],
        )
        st_parked = _attach_transcript(server, "w1", [
            user_prompt(at(T0, 5), "q"),
            assistant(t_reply, "m1", [text_block("Started subagent; I'll let you know.")], usage(1, 1, 0, 0)),
        ])
        assert ua.turn_is_open(server, "w1", session, st_parked.main.chat) is False
        ua.check_new_message_alerts(server, epoch(t_reply))
        raised = _new_msg_alerts(server, W1)
        assert len(raised) == 1 and raised[0]["data"]["preview"] == "Started subagent; I'll let you know."
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


def test_d6_completed_turn_replies_compaction_queued_turn_marker_and_timer_start(tmp_path, monkeypatch):
    """D6: compaction, queued prompts, and mid-turn steer/enqueue before kind=='turn' do not split turns; timer starts at T_final (not T_early); completed Turn 1 still alerts while Turn 2 is busy."""
    ua = _ua()
    t_early = at(T0, 10)
    t_mid = at(T0, 200)
    t_final = at(T0, 500)  # ~8 min after t_early
    t_turn2_narr = at(T0, 550)

    # 1. Pure completed_turn_replies tests: compaction + queued prompt while open do NOT split an open turn.
    queued_user = {"kind": "user", "ts": at(T0, 250), "text": "queued while busy"}
    open_items = [
        {"kind": "user", "ts": at(T0, 5), "text": "start"},
        {"kind": "assistant", "ts": t_early, "text": "early narration"},
        {"kind": "compaction", "ts": at(T0, 100), "text": "compacted"},
        {"kind": "assistant", "ts": t_mid, "text": "mid narration"},
        queued_user,
    ]
    assert ua.completed_turn_replies(open_items, busy=True, queued_item_ids={id(queued_user)}) == []

    # 2. Mid-turn steer/enqueue preceding kind=="turn" collapses entire segment into ONE reply (T_final).
    closed_multi = [
        {"kind": "user", "ts": at(T0, 5), "text": "start"},
        {"kind": "assistant", "ts": t_early, "text": "early narration"},
        {"kind": "user", "ts": at(T0, 150), "text": "mid-turn steer"},
        {"kind": "compaction", "ts": at(T0, 180), "text": "compacted"},
        {"kind": "assistant", "ts": t_mid, "text": "still working"},
        {"kind": "assistant", "ts": t_final, "text": "Final answer"},
        {"kind": "turn", "ts": t_final, "calls": 3},
    ]
    res_closed = ua.completed_turn_replies(closed_multi, busy=False)
    assert [(r["ts"], r["text"]) for r in res_closed] == [(t_final, "Final answer")]

    # 3. Turn 1 completed + Turn 2 currently open (busy=True): only Turn 1 returned; Turn 2 narration not leaked.
    with_turn2 = closed_multi + [
        {"kind": "message", "ts": at(T0, 520), "from": "peer", "text": "check this"},
        {"kind": "assistant", "ts": t_turn2_narr, "text": "Turn 2 in progress"},
    ]
    res_busy = ua.completed_turn_replies(with_turn2, busy=True)
    assert [(r["ts"], r["text"]) for r in res_busy] == [(t_final, "Final answer")]

    # 4. End-to-end check_new_message_alerts: timer starts from T_final (not T_early), and Turn 1 fires while Turn 2 is busy.
    server, home = _make_server(tmp_path, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 5, "ts": T0},
        _session_new("w1", W1, "c1", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="busy", ts=at(T0, 2)),
    ])
    try:
        # Attach a synthetic transcript whose ChatReader items match `with_turn2`.
        fake_chat = SimpleNamespace(items=with_turn2, open_tools={}, queued_prompts=[], queued_flotilla=[])
        server.transcripts["c1"] = SimpleNamespace(main=SimpleNamespace(chat=fake_chat))
        monkeypatch.setattr(server, "board_status", lambda n, s: "busy")

        # 10s after t_final (which is > 8 min after t_early!): MUST NOT fire yet!
        ua.check_new_message_alerts(server, epoch(t_final) + 10)
        assert _new_msg_alerts(server, W1) == []

        # At t_final + 5 * MINUTE_SECONDS: Turn 1 fires even while Turn 2 is busy, without leaking Turn 2 narration.
        ua.check_new_message_alerts(server, epoch(t_final) + 5 * ua.MINUTE_SECONDS)
        [ev] = _new_msg_alerts(server, W1)
        assert ev["data"] == {
            "reply_ts": t_final,
            "first_unread_ts": t_final,
            "unread_count": 1,
            "delay_minutes": 5,
            "preview": "Final answer",
        }
        assert ev["text"] == "Unread for 5 min: Final answer"
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


def test_d6_control_chat_tail_turn_open_parity(tmp_path, monkeypatch):
    """D6: control.chat trailing kind=='turn' item has open=True when running session is waiting, unknown, or has open_tools, and open=False when idle with no open_tools."""
    server, home = _make_server(tmp_path, [
        _session_new("w1", W1, "c1", ts=T0),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 1)),
    ])
    try:
        _attach_transcript(server, "w1", _turn(at(T0, 5), at(T0, 15), "q", "reply", "m1"))

        # Idle with no open tools -> trailing turn item has open is False.
        monkeypatch.setattr(server, "board_status", lambda n, s: "idle")
        page_idle = asyncio.run(control.chat(server, "w1", None, 200))
        tail_idle = page_idle["items"][-1]
        assert tail_idle["kind"] == "turn" and tail_idle["open"] is False, page_idle["items"]

        # Running with waiting or unknown status -> trailing turn item has open is True.
        for offset, status in ((20, "waiting"), (21, "unknown")):
            server.log.append(_session_state("w1", "c1", running=True, status=status, ts=at(T0, offset)))
            monkeypatch.setattr(server, "board_status", lambda n, s, _st=status: _st)
            page = asyncio.run(control.chat(server, "w1", None, 200))
            tail = page["items"][-1]
            assert tail["kind"] == "turn" and tail["open"] is True, (status, page["items"])

        # Idle status, but transcript has an open tool call in chat.open_tools -> open is True.
        server.log.append(_session_state("w1", "c1", running=True, status="idle", ts=at(T0, 25)))
        monkeypatch.setattr(server, "board_status", lambda n, s: "idle")
        st_open = _attach_transcript(server, "w1", [
            user_prompt(at(T0, 5), "q"),
            assistant(
                at(T0, 15),
                "m1",
                [text_block("running tool"), tool_use("tu1", "Bash", {"command": "sleep 60"})],
                usage(1, 1, 0, 0),
            ),
        ])
        assert bool(st_open.main.chat.open_tools) is True
        page_open_tool = asyncio.run(control.chat(server, "w1", None, 200))
        tail_open_tool = page_open_tool["items"][-1]
        assert tail_open_tool["kind"] == "turn" and tail_open_tool["open"] is True, page_open_tool["items"]
    finally:
        server.log.db.close()
        shutil.rmtree(home, ignore_errors=True)


# ---- D7: One alert per unread burst, alert dismissal, and re-alerting


def test_board_unread_count_uses_cross_device_read_cursor(inproc):
    """Completed replies count independently of alert preferences and clear by timestamp."""
    seed_events(inproc, [
        _session_new("w1", W1, "c1", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 2)),
    ])
    inproc.start_server()
    _attach_transcript(inproc._server, "w1", (
        _turn(at(T0, 5), at(T0, 10), "q1", "First reply", "m1")
        + _turn(at(T0, 25), at(T0, 30), "q2", "Second reply", "m2")
    ))
    def count():
        return inproc.board()["sessions"]["w1"]["chat_unread_count"]

    assert count() == 2
    assert post(inproc, "/api/sessions/w1/read", {"ts": at(T0, 10)})[0] == 200
    assert count() == 1
    assert post(inproc, "/api/sessions/w1/read", {"ts": at(T0, 30)})[0] == 200
    assert count() == 0


def test_d7_burst_of_three_replies_single_alert_dismissal_and_realert(inproc):
    """D7: 3 unread turns raise 1 alert timed from T1 with reply_ts==T3 and unread_count==3; 4th suppressed while open; Bell dismissal suppresses <= max(...) and re-alerts on newer R5."""
    ua = _ua()
    t1, t2, t3, t4 = at(T0, 10), at(T0, 30), at(T0, 50), at(T0, 70)
    seed_events(inproc, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 5, "ts": T0},
        _session_new("w1", W1, "c1", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 2)),
    ])
    inproc.start_server()
    server = inproc._server
    records = (
        _turn(at(T0, 5), t1, "q1", "First reply", "m1")
        + _turn(at(T0, 25), t2, "q2", "Second reply", "m2")
        + _turn(at(T0, 45), t3, "q3", "Third reply", "m3")
    )
    _attach_transcript(server, "w1", records)

    due1 = epoch(t1) + 5 * ua.MINUTE_SECONDS
    ua.check_new_message_alerts(server, due1 - 1)
    assert _new_msg_alerts(server, W1) == []

    ua.check_new_message_alerts(server, due1)
    alerts_now = _new_msg_alerts(server, W1)
    assert len(alerts_now) == 1
    ua1 = alerts_now[0]
    assert ua1["text"] == "Unread for 5 min (3 replies): Third reply"
    assert ua1["data"] == {
        "reply_ts": t3,
        "first_unread_ts": t1,
        "unread_count": 3,
        "delay_minutes": 5,
        "preview": "Third reply",
    }

    # Subsequent polls and a 4th reply while ua1 is unseen & unresolved raise NO second alert.
    records_4 = records + _turn(at(T0, 65), t4, "q4", "Fourth reply", "m4")
    _attach_transcript(server, "w1", records_4)
    ua.check_new_message_alerts(server, due1 + 600)
    assert len(_new_msg_alerts(server, W1)) == 1

    # User marks alert seen in Bell without opening chat.
    code, _ = post(inproc, f"/api/user-alerts/{ua1['id']}/seen", {})
    assert code == 200
    dismissed = server.log.board["user_alerts"][ua1["id"]]
    assert dismissed["seen_ts"] is not None
    assert dismissed["resolved_ts"] is None

    # Ceiling after Bell dismissal: max(reply_ts, seen_ts, alert.ts). Neither R1..R3 nor R4 triggers another alert.
    ceiling_epoch = max(epoch(t3), epoch(dismissed["seen_ts"]), epoch(ua1["ts"]))
    ua.check_new_message_alerts(server, ceiling_epoch + 1000)
    assert len(_new_msg_alerts(server, W1)) == 1

    # R5 strictly newer than ceiling starts a fresh timer from R5.ts.
    t5 = at(dismissed["seen_ts"], 10)
    if epoch(t5) <= ceiling_epoch:
        t5 = at(ua1["ts"], 10)
    records_5 = records_4 + _turn(at(t5, -2), t5, "q5", "Fifth reply", "m5")
    _attach_transcript(server, "w1", records_5)

    due5 = epoch(t5) + 5 * ua.MINUTE_SECONDS
    ua.check_new_message_alerts(server, due5 - 1)
    assert len(_new_msg_alerts(server, W1)) == 1

    ua.check_new_message_alerts(server, due5)
    alerts_final = _new_msg_alerts(server, W1)
    assert len(alerts_final) == 2
    ua2 = alerts_final[1]
    assert ua2["text"] == "Unread for 5 min: Fifth reply"
    assert ua2["data"] == {
        "reply_ts": t5,
        "first_unread_ts": t5,
        "unread_count": 1,
        "delay_minutes": 5,
        "preview": "Fifth reply",
    }

    # Verify POST /api/user-alerts/seen (bulk seen) also suppresses re-alerting on ua2.
    code_all, _ = post(inproc, "/api/user-alerts/seen", {})
    assert code_all == 200
    ua.check_new_message_alerts(server, due5 + 10000)
    assert len(_new_msg_alerts(server, W1)) == 2


# ---- D8: POST /api/sessions/{name}/seen, auto-resolve, race safety, and zero log bloat


def test_d8_seen_api_validation_advance_resolve_and_anti_bloat(inproc, monkeypatch):
    """D8: POST /api/sessions/{name}/seen validates 404/422, prevents alerting, resolves+marks-seen open alerts atomically, and appends 0 events on no-ops."""
    ua = _ua()
    t1 = at(T0, 20)
    t2 = at(T0, 40)
    seed_events(inproc, [
        _session_new("w1", W1, "c1", ts=T0),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 1)),
    ])
    inproc.start_server()
    server = inproc._server
    _attach_transcript(server, "w1", _turn(at(T0, 10), t1, "q1", "First reply", "m1"))

    def append_turn(records):
        """Extend the same Claude transcript as replies arrive."""
        path = server.config.claude_home / "projects" / "x" / "c1.jsonl"
        with path.open("a") as stream:
            stream.writelines(json.dumps(record) + "\n" for record in records)
        server.transcripts["c1"].update(server.config.harness)

    # 404 unknown session, 422 invalid ts
    assert post(inproc, "/api/sessions/nobody/seen", {})[0] == 404
    for bad in ({"ts": "not-a-timestamp"}, {"ts": 12345}, {"ts": []}):
        assert post(inproc, "/api/sessions/w1/seen", bad)[0] == 422, bad

    # Anti-bloat: alerts OFF and no open alert -> 0 events appended for {}, {"ts": null}, {"ts": t1}.
    ev_before = len(server.log.events)
    for body in ({}, {"ts": None}, {"ts": t1}):
        code, resp = post(inproc, "/api/sessions/w1/seen", body)
        assert (code, resp) == (200, {"chat_seen_ts": None, "changed": False, "resolved": 0}), (body, code, resp)
    assert len(server.log.events) == ev_before

    # Enable alerts; simulate busy/open turn (no completed unseen reply yet) -> 0 events appended!
    assert post(inproc, "/api/settings", {"new_message_alert": True, "new_message_alert_minutes": 5})[0] == 200
    t_enabled = server.log.board["sessions"]["w1"]["new_message_alert_since"]
    t_after = at(t_enabled, 20)
    append_turn(_turn(at(t_enabled, 10), t_after, "q2", "Mid-turn text", "m2"))
    monkeypatch.setattr(server, "board_status", lambda n, s: "busy")
    ev_before_busy = len(server.log.events)
    code_b, resp_b = post(inproc, "/api/sessions/w1/seen", {"ts": t_after})
    assert (code_b, resp_b) == (200, {"chat_seen_ts": None, "changed": False, "resolved": 0})
    assert len(server.log.events) == ev_before_busy

    # Turn finishes (idle): unseen completed reply at t_after -> logs 1 session_seen, prevents alert.
    monkeypatch.setattr(server, "board_status", lambda n, s: "idle")
    code_s, resp_s = post(inproc, "/api/sessions/w1/seen", {"ts": t_after})
    assert (code_s, resp_s) == (200, {"chat_seen_ts": t_after, "changed": True, "resolved": 0})
    assert server.log.board["sessions"]["w1"]["chat_seen_ts"] == t_after
    ua.check_new_message_alerts(server, epoch(t_after) + 1000)
    assert _new_msg_alerts(server, W1) == []

    # Anti-bloat: same or older ts -> 0 events appended.
    ev_before_dup = len(server.log.events)
    for repeat_ts in (t_after, at(t_after, -5)):
        code_r, resp_r = post(inproc, "/api/sessions/w1/seen", {"ts": repeat_ts})
        assert (code_r, resp_r) == (200, {"chat_seen_ts": t_after, "changed": False, "resolved": 0})
    assert len(server.log.events) == ev_before_dup

    # New reply at t_after2 raises an alert; then turn alerts OFF & stop session -> POST /seen still resolves + marks seen!
    t_after2 = at(t_after, 30)
    append_turn(_turn(at(t_after, 20), t_after2, "q3", "Second reply", "m3"))
    ua.check_new_message_alerts(server, epoch(t_after2) + 5 * ua.MINUTE_SECONDS)
    [ua_ev] = _new_msg_alerts(server, W1)
    assert post(inproc, "/api/settings", {"new_message_alert": False})[0] == 200
    server.log.append(_session_state("w1", "c1", running=False, status="stopped", ts=at(t_after2, 400)))

    code_res, resp_res = post(inproc, "/api/sessions/w1/seen", {"ts": t_after2})
    assert (code_res, resp_res) == (200, {"chat_seen_ts": t_after2, "changed": True, "resolved": 1})
    resolved_alert = server.log.board["user_alerts"][ua_ev["id"]]
    assert resolved_alert["resolved_ts"] is not None
    assert resolved_alert["seen_ts"] is not None

    # Also verify {} and {"ts": null} mark seen using max(now_ts(), latest_assistant_ts).
    assert post(inproc, "/api/settings", {"new_message_alert": True, "new_message_alert_minutes": 5})[0] == 200
    server.log.append(_session_state("w1", "c1", running=True, status="idle", ts=at(t_after2, 410)))
    t_after3 = at(t_after2, 420)
    append_turn(_turn(at(t_after2, 415), t_after3, "q4", "Third reply", "m4"))
    code_empty, resp_empty = post(inproc, "/api/sessions/w1/seen", {})
    assert code_empty == 200 and resp_empty["changed"] is True and resp_empty["resolved"] == 0
    assert epoch(resp_empty["chat_seen_ts"]) >= epoch(t_after3)

    t_after4 = at(resp_empty["chat_seen_ts"], 30)
    append_turn(_turn(at(t_after4, -5), t_after4, "q5", "Fourth reply", "m5"))
    code_null, resp_null = post(inproc, "/api/sessions/w1/seen", {"ts": None})
    assert code_null == 200 and resp_null["changed"] is True and resp_null["resolved"] == 0
    assert epoch(resp_null["chat_seen_ts"]) >= epoch(t_after4)


def test_d8_seen_race_safety_resolves_r1_leaves_r2_unseen(inproc):
    """D8: When R1 alerts (ua1) and R2 arrives before POST /seen {"ts": T1}, ua1 resolves without advancing watermark past T1 so R2 still alerts."""
    ua = _ua()
    t1 = at(T0, 20)
    t2 = at(T0, 40)
    seed_events(inproc, [
        {"type": "setting", "key": "new_message_alert", "value": True, "ts": T0},
        {"type": "setting", "key": "new_message_alert_minutes", "value": 5, "ts": T0},
        _session_new("w1", W1, "c1", ts=at(T0, 1)),
        _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 2)),
    ])
    inproc.start_server()
    server = inproc._server

    rec1 = _turn(at(T0, 10), t1, "q1", "Reply 1", "m1")
    _attach_transcript(server, "w1", rec1)
    ua.check_new_message_alerts(server, epoch(t1) + 5 * ua.MINUTE_SECONDS)
    [ua1] = _new_msg_alerts(server, W1)
    assert ua1["data"]["reply_ts"] == t1

    # R2 arrives while ua1 is open (suppressed).
    rec2 = rec1 + _turn(at(T0, 30), t2, "q2", "Reply 2", "m2")
    _attach_transcript(server, "w1", rec2)
    ua.check_new_message_alerts(server, epoch(t2) + 5 * ua.MINUTE_SECONDS)
    assert len(_new_msg_alerts(server, W1)) == 1

    # Client reports seen up to T1 (the message it had loaded before R2 arrived).
    # Note: wall-clock resolved_ts is NOW (much later than T2), yet watermark MUST stay at T1!
    code, resp = post(inproc, "/api/sessions/w1/seen", {"ts": t1})
    assert (code, resp) == (200, {"chat_seen_ts": t1, "changed": True, "resolved": 1})
    assert server.log.board["user_alerts"][ua1["id"]]["resolved_ts"] is not None

    # R2 (T2 > T1) must still be unseen and alert at T2 + 5 min.
    due2 = epoch(t2) + 5 * ua.MINUTE_SECONDS
    ua.check_new_message_alerts(server, due2 - 1)
    assert len(_new_msg_alerts(server, W1)) == 1

    ua.check_new_message_alerts(server, due2)
    raised = _new_msg_alerts(server, W1)
    assert len(raised) == 2
    assert raised[1]["data"] == {
        "reply_ts": t2,
        "first_unread_ts": t2,
        "unread_count": 1,
        "delay_minutes": 5,
        "preview": "Reply 2",
    }


# ---- D9: User responses auto-mark seen across every caller


def test_d9_questions_answer_and_sdk_answer_question_mark_seen_and_noop_when_off(tmp_path, monkeypatch):
    """D9: questions.answer and control.answer_question (including rename during await runner_call) advance chat_seen_ts and resolve open new_message alerts when enabled/open, and append 0 session_seen events when OFF with no open alert."""
    ua = _ua()
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    server.log.db.close()
    server.log.db = sqlite3.connect(str(server.config.state / "flotilla.db"), check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    try:
        # 1. Alerts OFF, no open alert -> questions.answer appends 0 session_seen events.
        b1, s1 = add_session(server, tmp_path, "w_off", running=True, status="idle", ts=T0)
        q_off = questions.ask(server, "w_off", "Pick one?", ["A", "B"], False)
        questions.answer(server, q_off, "A")
        assert [e for e in server.log.events if e["type"] == "session_seen"] == []

        # 2. Alerts ON + open new_message alert -> POST /api/user-questions/{id}/answer advances chat_seen_ts & resolves+marks-seen.
        b2, s2 = add_session(server, tmp_path, "w_on", running=True, status="idle", ts=T0)
        server.log.append({"type": "session_message_alert_settings", "session": b2, "new_message_alert": True, "new_message_alert_minutes": 0, "ts": at(T0, 2)})
        t_future_reply = "2099-01-01T00:00:00.000Z"
        _attach_transcript(server, "w_on", _turn(at(T0, 10), t_future_reply, "q", "Future reply", "m1"))
        ua.check_new_message_alerts(server, epoch(t_future_reply))
        [ua_on] = _new_msg_alerts(server, b2)

        q_on = questions.ask(server, "w_on", "Continue?", ["Yes", "No"], False)
        r = client.post(f"/api/user-questions/{q_on}/answer", json={"answer": "Yes"}, auth=AUTH, headers={"Origin": "http://testserver"})
        assert r.status_code == 200, r.text
        # Must be >= max(now_ts(), latest_assistant_reply_ts) -> >= t_future_reply
        assert epoch(server.log.board["sessions"]["w_on"]["chat_seen_ts"]) >= epoch(t_future_reply)
        resolved = server.log.board["user_alerts"][ua_on["id"]]
        assert resolved["resolved_ts"] is not None and resolved["seen_ts"] is not None

        # 3. control.answer_question: when OFF & no open alert -> 0 session_seen.
        b3, s3 = add_session(server, tmp_path, "w_sdk_off", driver="antigravity", running=True, status="idle", ts=T0)
        q_ev_off = {"id": "call_off", "tool_use_id": "call_off", "kind": "permission", "questions": [{"question": "Allow?", "options": [{"label": "Allow"}]}]}
        server.runners[s3] = SimpleNamespace(connected=True, busy=True, phase="tool", questions={"call_off": q_ev_off})

        async def _fake_runner_call_off(server, session, request, seconds=15, *, interrupts=False):
            assert request["op"] == "answer"
            return {"ok": True}

        monkeypatch.setattr(control, "runner_call", _fake_runner_call_off)
        before_seen = len([e for e in server.log.events if e["type"] == "session_seen"])
        asyncio.run(control.answer_question(server, "w_sdk_off", "call_off", {"Allow?": "Allow"}))
        assert len([e for e in server.log.events if e["type"] == "session_seen"]) == before_seen

        # 4. control.answer_question with rename happening DURING await runner_call!
        b4, s4 = add_session(server, tmp_path, "w_ren", driver="antigravity", running=True, status="idle", ts=T0)
        server.log.append({"type": "session_message_alert_settings", "session": b4, "new_message_alert": True, "new_message_alert_minutes": 0, "ts": at(T0, 2)})
        t_rep4 = at(T0, 20)
        _attach_transcript(server, "w_ren", _turn(at(T0, 10), t_rep4, "q", "Need approval", "m1"))
        ua.check_new_message_alerts(server, epoch(t_rep4))
        [ua4] = _new_msg_alerts(server, b4)

        q_ev_4 = {"id": "call_4", "tool_use_id": "call_4", "kind": "permission", "questions": [{"question": "Allow?", "options": [{"label": "Allow"}]}]}
        server.runners[s4] = SimpleNamespace(connected=True, busy=True, phase="tool", questions={"call_4": q_ev_4})

        async def _fake_runner_call_ren(server, session, request, seconds=15, *, interrupts=False):
            assert request["op"] == "answer"
            # Simulate concurrent rename while runner_call is awaited.
            server.log.append({"type": "session_rename", "old": "w_ren", "new": "w_ren_after", "ts": at(T0, 50)})
            return {"ok": True}

        monkeypatch.setattr(control, "runner_call", _fake_runner_call_ren)
        asyncio.run(control.answer_question(server, "w_ren", "call_4", {"Allow?": "Allow"}))
        assert "w_ren_after" in server.log.board["sessions"]
        assert server.log.board["sessions"]["w_ren_after"]["chat_seen_ts"] is not None
        assert epoch(server.log.board["sessions"]["w_ren_after"]["chat_seen_ts"]) >= epoch(t_rep4)
        res4 = server.log.board["user_alerts"][ua4["id"]]
        assert res4["resolved_ts"] is not None and res4["seen_ts"] is not None
    finally:
        server.log.db.close()


# ---- D10: Agent-neutrality, child sessions, rename, restart, and forget


def test_d10_agent_neutral_child_rename_and_forget_unit(tmp_path, monkeypatch):
    """D10: alerts.check_alerts raises new_message identically for Claude SDK, Antigravity SDK, Codex SDK, screen, and child sessions; rename keeps state & API alert name; session_forget resolves open alerts."""
    ua = _ua()
    t_reply = at(T0, 30)
    now = epoch(t_reply) + 5 * ua.MINUTE_SECONDS
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: now)

    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    server.log.db.close()
    server.log.db = sqlite3.connect(str(server.config.state / "flotilla.db"), check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    try:
        server.log.append({"type": "setting", "key": "new_message_alert", "value": True, "ts": T0})
        server.log.append({"type": "setting", "key": "new_message_alert_minutes", "value": 5, "ts": T0})

        specs = [
            ("s_claude", "id-cl", "c-cl", "sdk", "claude", None),
            ("s_agy", "id-ag", "c-ag", "sdk", "antigravity", None),
            ("s_codex", "id-cx", "c-cx", "sdk", "codex", None),
            ("s_screen", "id-sc", "c-sc", "screen", "claude", None),
            ("s_child", "id-ch", "c-ch", "sdk", "claude", "id-cl"),
        ]
        for name, stable, conv, kind, driver, parent in specs:
            server.log.append(_session_new(name, stable, conv, kind=kind, driver=driver, ts=at(T0, 1), parent=parent))
            server.log.append(_session_state(name, conv, running=True, status="idle", ts=at(T0, 2)))
            _attach_transcript(server, name, _turn(at(T0, 10), t_reply, "hi", f"hello from {name}", f"m-{name}"))

        alerts.check_alerts(server)
        for name, stable, *_ in specs:
            raised = _new_msg_alerts(server, stable)
            assert len(raised) == 1, (name, raised)
            assert raised[0]["text"] == f"Unread for 5 min: hello from {name}"

        # Rename s_codex -> s_codex_new: overrides, since, seen, and API alert session name all follow.
        server.log.append({"type": "session_message_alert_settings", "session": "id-cx", "new_message_alert": True, "new_message_alert_minutes": 2, "ts": at(T0, 3)})
        server.log.append({"type": "session_seen", "session": "id-cx", "seen_ts": at(T0, 15), "ts": at(T0, 16)})
        server.log.append({"type": "session_rename", "old": "s_codex", "new": "s_codex_new", "ts": at(T0, 40)})
        s_ren = server.log.board["sessions"]["s_codex_new"]
        assert (s_ren["new_message_alert"], s_ren["new_message_alert_minutes"], s_ren["chat_seen_ts"]) == (True, 2, at(T0, 15))
        r_alerts = client.get("/api/user-alerts", auth=AUTH)
        assert r_alerts.status_code == 200
        codex_api_alerts = [a for a in r_alerts.json() if a["kind"] == "new_message" and a["session"] == "s_codex_new"]
        assert len(codex_api_alerts) == 1, r_alerts.json()

        # session_forget resolves open new_message alert on next check_alerts.
        [child_alert] = _new_msg_alerts(server, "id-ch")
        server.log.append({"type": "session_forget", "name": "s_child", "ts": at(T0, 50)})
        assert server.log.board["user_alerts"][child_alert["id"]]["resolved_ts"] is None
        alerts.check_alerts(server)
        assert server.log.board["user_alerts"][child_alert["id"]]["resolved_ts"] is not None
    finally:
        server.log.db.close()


@needs_screen
def test_d9_d10_live_serve_restart_mid_timer_post_alert_and_send_marks_seen(sdk):
    """D9/D10: Restarting serve mid-timer fires on schedule; restart post-alert and post-seen never duplicates; HTTP send and CLI flotilla send auto-mark seen (and no-op when OFF)."""
    start(sdk, FLOTILLA_MINUTE_SECONDS="0.5")
    n, sid = sdk_new(sdk, name="w1")
    fid = stable_id(sdk, n)

    # D9 no-op when alerts OFF & no open alert: send appends 0 session_seen events.
    assert post(sdk, f"/api/sessions/{n}/send", {"text": "while off"})[0] == 200
    assert wait_for(lambda: any(i["kind"] == "assistant" for i in sdk.get_json(f"/api/sessions/{n}/chat")["items"]), 15, 0.1)
    assert sdk.wait_session(n, {"status": "idle"}, timeout=15)
    assert events_of(sdk, "session_seen") == []

    # Enable alerting with 4 minutes (4 * 0.5s = 2.0s) so we can restart serve mid-timer!
    assert post(sdk, "/api/settings", {"new_message_alert": True, "new_message_alert_minutes": 4})[0] == 200
    assert post(sdk, f"/api/sessions/{n}/send", {"text": "trigger mid-timer"})[0] == 200
    assert wait_for(lambda: len([i for i in sdk.get_json(f"/api/sessions/{n}/chat")["items"] if i["kind"] == "assistant"]) >= 2, 15, 0.1)
    assert sdk.wait_session(n, {"status": "idle"}, timeout=15)

    # Restart serve immediately (mid-timer or right around timer) -> alert fires once on schedule.
    assert sdk.stop_server() == 0
    start(sdk, FLOTILLA_MINUTE_SECONDS="0.5")
    assert wait_for(
        lambda: len([e for e in events_of(sdk, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) == 1,
        20,
        0.1,
    ), events_of(sdk, "user_alert")

    # Restart serve again post-alert -> never duplicates!
    assert sdk.stop_server() == 0
    start(sdk, FLOTILLA_MINUTE_SECONDS="0.5")
    quiet(10)
    assert len([e for e in events_of(sdk, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) == 1

    # D9: CLI `flotilla send` resolves the open new_message alert and advances chat_seen_ts.
    r_cli = cli(sdk, "send", n, "reply via cli")
    assert r_cli.returncode == 0, r_cli.stderr
    assert wait_for(
        lambda: all(a["resolved_ts"] is not None and a["seen_ts"] is not None for a in sdk.get_json("/api/user-alerts") if a["kind"] == "new_message"),
        10,
        0.1,
    )
    assert sdk.board()["sessions"][n]["chat_seen_ts"] is not None

    # Wait for the CLI send's reply to complete and alert, then resolve via POST /api/sessions/{n}/send.
    assert wait_for(
        lambda: len([e for e in events_of(sdk, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) == 2,
        20,
        0.1,
    )
    assert post(sdk, f"/api/sessions/{n}/send", {"text": "reply via http"})[0] == 200
    assert wait_for(
        lambda: all(a["resolved_ts"] is not None and a["seen_ts"] is not None for a in sdk.get_json("/api/user-alerts") if a["kind"] == "new_message"),
        10,
        0.1,
    )

    # Mark seen explicitly and restart serve -> still no duplicate after seen.
    assert wait_for(lambda: sdk.wait_session(n, {"status": "idle"}, timeout=15), 15, 0.1)
    assert post(sdk, f"/api/sessions/{n}/seen", {})[0] == 200
    count_before_restart = len([e for e in events_of(sdk, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid])
    assert sdk.stop_server() == 0
    start(sdk, FLOTILLA_MINUTE_SECONDS="0.5")
    quiet(12)
    assert len([e for e in events_of(sdk, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) == count_before_restart


# ---- D11: Telegram delivery, kind toggle, mute, and /alerts


@needs_screen
def test_d11_telegram_default_legacy_migration_delivery_toggle_mute_and_alerts_cmd(tg):
    """D11: Legacy telegram.json migrates kinds.new_message=True; delivery uses exact 3-line format; /alerts lists open alerts and omits seen/resolved; toggle off, mute, and unlink suppress sends."""
    # Pre-seed a legacy state/telegram.json omitting "new_message" in kinds.
    tg.state.mkdir(mode=0o700, exist_ok=True)
    legacy_path = tg.state / "telegram.json"
    legacy_path.write_text(json.dumps({
        "linked": None,
        "pending": [],
        "kinds": {"question": True, "long_tool": True, "usage": True, "messages": False},
        "muted_until": None,
    }))
    legacy_path.chmod(0o600)

    start_tg(tg)
    tg_info = tg.get_json("/api/telegram")
    assert tg_info["kinds"]["new_message"] is True, tg_info

    link(tg, CHAT)
    n, _, _ = mcp_session(tg, name="w1")
    fid = stable_id(tg, n)

    assert post(tg, "/api/settings", {"new_message_alert": True, "new_message_alert_minutes": 0})[0] == 200

    # Turn 1: linked, unmuted, kinds.new_message == True -> exact 3-line Telegram message!
    before_s = len(tg.telegram.sent(CHAT))
    assert post(tg, f"/api/sessions/{n}/send", {"text": "hello telegram 1"})[0] == 200
    sent_calls = wait_sent(tg.telegram, lambda t: t.startswith(f"[new_message] {n}\n"), after=before_s)
    assert len(sent_calls) == 1, sent_calls
    [ua1] = [e for e in events_of(tg, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]
    expected_msg = f"[new_message] {n}\n{ua1['text'][:500]}\n{board_link(tg, n)}"
    assert sent_calls[0]["params"]["text"] == expected_msg
    assert sent_calls[0]["params"]["message_thread_id"] == 303

    # /alerts lists the open new_message alert, then omits it once seen/resolved.
    alerts_open_txt = reply_text(tg, "/alerts")
    assert n in alerts_open_txt and ("new_message" in alerts_open_txt or ua1["text"][:30] in alerts_open_txt), alerts_open_txt

    assert post(tg, f"/api/sessions/{n}/seen", {})[0] == 200
    alerts_closed_txt = reply_text(tg, "/alerts")
    assert ua1["text"][:30] not in alerts_closed_txt, alerts_closed_txt

    # Toggle kinds.new_message = False -> persisted, board alert still raised, NO Telegram sendMessage.
    st_off, body_off = post(tg, "/api/telegram", {"kinds": {"new_message": False}})
    assert st_off == 200 and body_off["kinds"]["new_message"] is False, (st_off, body_off)
    assert tg.get_json("/api/telegram")["kinds"]["new_message"] is False

    before_off = len(tg.telegram.sent(CHAT))
    assert post(tg, f"/api/sessions/{n}/send", {"text": "hello telegram 2"})[0] == 200
    assert wait_for(
        lambda: len([e for e in events_of(tg, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) >= 2,
        TG_WAIT,
        0.1,
    )
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT)[before_off:] if "[new_message]" in c["params"].get("text", "")] == []

    # Re-enable kind, then mute -> board alert raised, NO Telegram sendMessage.
    assert post(tg, "/api/telegram", {"kinds": {"new_message": True}})[0] == 200
    tg.telegram.message(CHAT, "/mute 1h")
    assert wait_for(lambda: tg.get_json("/api/telegram").get("muted_until") is not None, TG_WAIT, 0.05)

    assert post(tg, f"/api/sessions/{n}/seen", {})[0] == 200
    before_muted = len(tg.telegram.sent(CHAT))
    assert post(tg, f"/api/sessions/{n}/send", {"text": "hello telegram 3"})[0] == 200
    assert wait_for(
        lambda: len([e for e in events_of(tg, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) >= 3,
        TG_WAIT,
        0.1,
    )
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT)[before_muted:] if "[new_message]" in c["params"].get("text", "")] == []

    # Unlink -> board alert raised, NO Telegram sendMessage.
    assert post(tg, "/api/telegram/unlink", {})[0] == 200
    assert post(tg, f"/api/sessions/{n}/seen", {})[0] == 200
    before_unlinked = len(tg.telegram.sent(CHAT))
    assert post(tg, f"/api/sessions/{n}/send", {"text": "hello telegram 4"})[0] == 200
    assert wait_for(
        lambda: len([e for e in events_of(tg, "user_alert") if e.get("kind") == "new_message" and e.get("session") == fid]) >= 4,
        TG_WAIT,
        0.1,
    )
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT)[before_unlinked:] if "[new_message]" in c["params"].get("text", "")] == []


# ---- D12: Frontend settings, per-session dialog, and notification UI


@needs_node
def test_d12_frontend_notify_model_prefs_toasts_and_sessions_api():
    """D12: notify model/prefs/Toasts include new_message ('NEW MESSAGE', 'warning', default true); sessions/model exports setMessageAlertSettings and markSessionSeen."""
    body = r"""
const model = loadModule(path.join(FRONTEND, "src/entities/notify/model.ts"));
const toasts = loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
React.useSyncExternalStore = (_sub, getSnap) => getSnap();
const prefs = loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const sessModel = loadModule(path.join(FRONTEND, "src/entities/sessions/model.ts"));

const sampleAlert = {
  id: "ua-nm-1",
  kind: "new_message",
  session: "w1",
  text: "Unread for 5 min: All done",
  data: { reply_ts: "2026-12-15T10:00:00.000Z", first_unread_ts: "2026-12-15T10:00:00.000Z", unread_count: 1, delay_minutes: 5, preview: "All done" },
  seen: false,
  resolved: false,
  seen_ts: null,
  resolved_ts: null,
  ts: "2026-12-15T10:05:00.000Z",
};

console.log(JSON.stringify({
  userKinds: Array.from(model.USER_ALERT_KINDS),
  telegramKinds: Array.from(model.TELEGRAM_KINDS),
  prefDefault: prefs.useNotifyPrefs().alerts.new_message ?? null,
  title: toasts.ALERT_TITLES.new_message ?? null,
  color: toasts.alertColor(sampleAlert) ?? null,
  hasSetAlert: typeof sessModel.setMessageAlertSettings === "function",
  hasMarkSeen: typeof sessModel.markSessionSeen === "function",
}));
"""
    got = _run_node(body, preamble=NOTIFY_PREAMBLE.replace("globalThis: undefined,", ""))
    assert "new_message" in got["userKinds"], got
    assert "new_message" in got["telegramKinds"], got
    assert got["prefDefault"] is True, got
    assert got["title"] == "NEW MESSAGE", got
    assert got["color"] == "warning", got
    assert got["hasSetAlert"] is True, got
    assert got["hasMarkSeen"] is True, got


@needs_node
def test_d12_frontend_mark_session_seen_payload_and_ui_wiring():
    """D12: markSessionSeen posts {ts} for non-empty string and {} for null; SettingsPage, SessionActions, MessageAlertDialog, and NotifyDrawer expose the required labels/routes/behavior."""
    got = _run_phone_node(
        r"""
const { sb } = makePhoneSandbox({
  fetchHandler: async () => Response.json({ chat_seen_ts: "2026-12-15T10:05:00.000Z", changed: true, resolved: 0 }),
  moduleOverrides: { "openapi-fetch": require("openapi-fetch") },
});
sb.window.location = new URL("https://board.test");
const sessModel = sb.loadModule(path.join(FRONTEND, "src/entities/sessions/model.ts"));
await sessModel.markSessionSeen("w1", "2026-12-15T10:05:00.000Z");
await sessModel.markSessionSeen("w1", null);
await sessModel.setMessageAlertSettings("w1", { new_message_alert: true, new_message_alert_minutes: 0 });
console.log(JSON.stringify({
  calls: sb.fetchRequests.map(({ url, method, body }) => ({ url, method, body })),
}));
"""
    )
    assert got["calls"] == [
        {"url": "/api/sessions/w1/seen", "method": "POST", "body": {"ts": "2026-12-15T10:05:00.000Z"}},
        {"url": "/api/sessions/w1/seen", "method": "POST", "body": {}},
        {"url": "/api/sessions/w1/message-alert-settings", "method": "POST", "body": {"new_message_alert": True, "new_message_alert_minutes": 0}},
    ], got

    # Verify UI copy, aria-labels, and gating in SettingsPage, SessionActions, MessageAlertDialog, NotifyDrawer, SessionView, ChatTab.
    settings_src = (FRONTEND / "src/entities/settings/SettingsPage.tsx").read_text(encoding="utf-8")
    sections_src = (FRONTEND / "src/entities/settings/settingsSections.ts").read_text(encoding="utf-8")
    assert "Alert on new messages" in sections_src
    assert "New message alert delay minutes" in sections_src
    assert "new_message_alert" in settings_src
    assert "new_message_alert_minutes" in settings_src

    actions_src = (FRONTEND / "src/entities/sessions/SessionActions.tsx").read_text(encoding="utf-8")
    assert "Settings…" in actions_src
    assert "session-settings" in actions_src

    dialog_src = (FRONTEND / "src/entities/sessions/SessionSettingsDialog.tsx").read_text(encoding="utf-8")
    assert "New message alerts" in dialog_src
    assert "Board default" in dialog_src
    assert "setMessageAlertSettings" in dialog_src

    drawer_src = (FRONTEND / "src/entities/notify/NotifyDrawer.tsx").read_text(encoding="utf-8")
    assert "New message from" in drawer_src

    grid_src = (FRONTEND / "src/entities/sessions/ChatGrid.tsx").read_text(encoding="utf-8")
    assert "active && !collapsed" in grid_src

    chat_tab_src = (FRONTEND / "src/entities/sessions/ChatTab.tsx").read_text(encoding="utf-8")
    assert "visibilitychange" in chat_tab_src
    assert "shouldReportSeen" in chat_tab_src
    assert "refreshAlerts" in chat_tab_src


_NOTIFY_RUNTIME = r"""
const rt = makePhoneRuntime();
const R = rt.ReactStub;
R.Component = require("react").Component;
const media = makeMediaControl(false);
const navigated = [];
const seenPosts = [];
const actionPromises = [];

const alert1 = {
  id: "ua-nm-1",
  kind: "new_message",
  session: "w1",
  text: "Unread for 5 min: Ready",
  data: { reply_ts: "2026-12-15T10:00:00.000Z", first_unread_ts: "2026-12-15T10:00:00.000Z", unread_count: 1, delay_minutes: 5, preview: "Ready" },
  seen: false,
  resolved: false,
  seen_ts: null,
  resolved_ts: null,
  ts: "2026-12-15T10:05:00.000Z",
};

const decisions = [];
if (ARGS.decision) {
  Object.assign(alert1, {
    kind: "session_start",
    text: "Start worker",
    data: { request_id: "r1", status: "pending_approval", name: "worker", driver: "claude", speaks_to: [] },
  });
}
const alertPages = [
  { items: [], cursor: "c0" },
  { items: [alert1], cursor: "c1" },
  { items: [{ ...alert1, seen: true, resolved: true, seen_ts: "2026-12-15T10:05:30.000Z", resolved_ts: "2026-12-15T10:05:30.000Z" }], cursor: "c2" },
];
let aIdx = 0;

const { sb } = makePhoneSandbox({
  matchMedia: media.matchMedia,
  fetchHandler: async (rec) => {
    if (rec.url === "/api/session-start-requests/r1/decision") {
      const { decision } = rec.body;
      decisions.push(decision);
      return Response.json({ request_id: "r1", status: decision === "allow" ? "starting" : "denied" });
    }
    if (rec.method === "POST" && rec.url.startsWith("/api/user-alerts/") && rec.url.endsWith("/seen")) {
      seenPosts.push(rec.url);
      alert1.seen = true;
      return Response.json({ ok: true });
    }
    if (rec.url.startsWith("/api/user-alerts")) {
      if (ARGS.decision && decisions.length) {
        return Response.json({ items: [{ ...alert1, resolved: true, resolved_ts: "2026-12-15T10:06:00.000Z" }], cursor: "c2" });
      }
      return Response.json(alertPages[Math.min(aIdx++, alertPages.length - 1)]);
    }
    if (rec.url.startsWith("/api/messages")) return Response.json({ items: [], cursor: "m0" });
    if (rec.url === "/api/telegram") return Response.json({ enabled: false, linked: null, pending: [], kinds: {}, muted_until: null });
    return Response.json({});
  },
  moduleOverrides: {
    "openapi-fetch": require("openapi-fetch"),
    [path.resolve(FRONTEND, "src/ui/board/resource.ts")]: {
      usePolledResource(read, options) {
        const resource = rt.boardUiStub.useResource();
        const polling = rt.boardUiStub.usePolling(
          () => resource.load((signal) => read(signal, resource.data)), options,
        );
        return { resource, polling, intervalMs: options.intervalMs };
      },
    },
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "antd": makeAntdStub(R),
    "@ant-design/icons": { BellOutlined: () => R.createElement("span", null, "bell") },
    "#board-ui": {
      ...rt.boardUiStub,
      useAction() {
        return {
          run: (_key, fn) => {
            const p = (async () => (typeof fn === "function" ? await fn(new AbortController().signal) : undefined))();
            actionPromises.push(p);
            return p;
          },
          pending: () => false,
          error: () => null,
        };
      },
    },
    [path.resolve(FRONTEND, "src/app/router.tsx")]: {
      sessionPath: (name) => `/sessions/${name}`,
      navigate: (u, opts) => navigated.push([u, opts.background]),
      openUrl: (u) => navigated.push(u),
      useNavigate: () => (u, opts) => navigated.push([u, opts.background]),
      openOnClick: (u) => () => navigated.push(u),
    },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => false },
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({ board: { data: { sessions: { w1: { id: "id-w1", workspaces: [] } }, workspaces: {} } }, workspaces: { data: [] } }),
    },
  },
});

sb.window.location = new URL("https://board.test");
const { NotifyProvider, useNotify } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/NotifyProvider.tsx"));
const toastsMod = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
const { Bell } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Bell.tsx"));

let api = null;
let openAlertFn = null;
const Probe = () => {
  api = useNotify();
  openAlertFn = toastsMod.useOpenAlert();
  return R.createElement(Bell, {});
};

const renderAndPoll = async () => {
  rt.renderTree(NotifyProvider, { children: R.createElement(Probe) });
  await rt.flushEffects();
  for (const p of rt.getPollers()) await p.fn(new AbortController().signal);
  return rt.renderTree(NotifyProvider, { children: R.createElement(Probe) });
};

"""


@needs_node
def test_d12_frontend_notify_provider_click_navigation_and_auto_resolve_removal():
    """D12: Clicking a new_message alert navigates to sessionPath(alert.session) without opening the drawer and marks it seen; auto-resolving removes its toast and decrements Bell unseen count."""
    got = _run_phone_node(
        _NOTIFY_RUNTIME + r"""
// Poll 1: baseline empty
await renderAndPoll();

// Poll 2: alert1 arrives
const tree2 = await renderAndPoll();
const badge2 = rt.findAll(tree2, (n) => rt.hasClass(n, "ant-badge"))[0];
const toastsAfterRaise = api.toasts.map((t) => t.id);
const badgeAfterRaise = badge2 ? badge2.props["data-count"] : null;

// Poll 3: alert1 auto-resolved & marked seen via POST /seen
const tree3 = await renderAndPoll();
const badge3 = rt.findAll(tree3, (n) => rt.hasClass(n, "ant-badge"))[0];
const toastsAfterResolve = api.toasts.map((t) => t.id);
const badgeAfterResolve = badge3 ? badge3.props["data-count"] : null;

// Click handler test via useOpenAlert
await openAlertFn(alert1);
while (actionPromises.length) {
  await Promise.all(actionPromises.splice(0));
}
rt.renderTree(NotifyProvider, { children: R.createElement(Probe) });
console.log(JSON.stringify({
  badgeAfterRaise,
  badgeAfterResolve,
  toastsAfterRaise,
  toastsAfterResolve,
  navigated,
  seenPosts,
  drawerAfterClick: api.drawer,
}));
"""
    )
    assert got["badgeAfterRaise"] == "1", got
    assert got["badgeAfterResolve"] == "0", got
    assert len(got["toastsAfterRaise"]) == 1, got
    assert got["toastsAfterResolve"] == [], got
    assert got["navigated"] == [["/sessions/w1", False]], got
    assert any("/api/user-alerts/ua-nm-1/seen" in u for u in got["seenPosts"]), got
    assert got["drawerAfterClick"] is None, got


@needs_node
@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_manager_decision_clears_bell_without_polling(decision):
    """D1/D2. A successful inline approval clears the badge before the next poll."""
    got = _run_phone_node(
        _NOTIFY_RUNTIME + r"""
await renderAndPoll();
const tree = await renderAndPoll();
const badge = tree => rt.findAll(tree, n => rt.hasClass(n, "ant-badge"))[0].props["data-count"];
const button = rt.findAll(tree, n => n.tag === "button" && rt.textOf(n).trim().toLowerCase() === ARGS.decision)[0];
if (!button) throw Error("Missing decision button: " + rt.textOf(tree));
await button.props.onClick({ stopPropagation() {} });
while (actionPromises.length) await Promise.all(actionPromises.splice(0));
const after = rt.renderTree(NotifyProvider, { children: R.createElement(Probe) });
console.log(JSON.stringify({ decisions, before: badge(tree), after: badge(after), seen: api.alerts[0].seen }));
""",
        {"decision": decision},
    )
    assert got == {"decisions": [decision], "before": "1", "after": "0", "seen": True}


@needs_node
@pytest.mark.parametrize("kind,session,background", [
    ("question", "w1", False),
    ("provider_incident", None, False),
    ("question", "w1", True),
    ("new_message", "w1", True),
])
def test_notification_drawer_navigation(kind, session, background):
    """D10/D11. Foreground details stay in place and background opens only navigate."""
    got = _run_phone_node(
        _NOTIFY_RUNTIME + r"""
await renderAndPoll();
await renderAndPoll();
await openAlertFn({ ...alert1, kind: ARGS.kind, session: ARGS.session }, ARGS.background);
while (actionPromises.length) await Promise.all(actionPromises.splice(0));
rt.renderTree(NotifyProvider, { children: R.createElement(Probe) });
console.log(JSON.stringify({ navigated, seenPosts, drawer: api.drawer }));
""",
        {"kind": kind, "session": session, "background": background},
    )
    assert got == {
        "navigated": [["/sessions/w1", True]] if background else [],
        "seenPosts": ["/api/user-alerts/ua-nm-1/seen"],
        "drawer": None if background else {"type": "alert", "id": "ua-nm-1"},
    }


# ---- D13: Frontend ChatTab seen tracking (pure chatSeen.ts)


@needs_node
def test_d13_frontend_chat_seen_latest_completed_and_should_report_seen():
    """D13: chatSeen.ts exports SEEN_DEBOUNCE_MS=500, latestCompletedAssistantTs (matching backend completed_turn_replies), and shouldReportSeen across all guards and open-alert cases."""
    body = r"""
const chatSeen = loadModule(path.join(FRONTEND, "src/entities/sessions/chatSeen.ts"));

const t1 = "2026-12-15T10:01:00.000Z";
const t2 = "2026-12-15T10:02:00.000Z";
const t3 = "2026-12-15T10:03:00.000Z";
const t4 = "2026-12-15T10:04:00.000Z";

// 1. latestCompletedAssistantTs cases
const emptyRes = chatSeen.latestCompletedAssistantTs([], false);
const openTrailingExcluded = chatSeen.latestCompletedAssistantTs([
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "answer 1" },
  { kind: "turn", ts: t1 },
  { kind: "user", ts: "2026-12-15T10:01:30.000Z", text: "q2" },
  { kind: "compaction", ts: "2026-12-15T10:01:40.000Z", text: "compact" },
  { kind: "assistant", ts: t2, text: "working on q2" },
], true);
const closedTrailingIncluded = chatSeen.latestCompletedAssistantTs([
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "early" },
  { kind: "user", ts: "2026-12-15T10:01:20.000Z", text: "steer" },
  { kind: "assistant", ts: t2, text: "final of turn 1" },
  { kind: "turn", ts: t2 },
  { kind: "user", ts: "2026-12-15T10:02:30.000Z", text: "q2" },
  { kind: "assistant", ts: t3, text: "   \n " },
], false);
const onlyOpenTurn = chatSeen.latestCompletedAssistantTs([
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "early" },
  { kind: "compaction", ts: "2026-12-15T10:01:10.000Z", text: "compact" },
  { kind: "assistant", ts: t2, text: "still open" },
], true);
const toolOnlyTurn = chatSeen.latestCompletedAssistantTs([
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "thinking", ts: t1, text: "hmm" },
  { kind: "tool", ts: t2, tool: "Bash" },
], false);

// 2. shouldReportSeen guard cases
const base = {
  active: true,
  documentVisible: true,
  away: false,
  following: true,
  chatLoaded: true,
  effectiveEnabled: true,
  hasOpenAlert: false,
  openAlertKey: "",
  newestAssistantTs: t3,
  serverSeenTs: t1,
  enabledSinceTs: t1,
  lastReportedTs: t2,
  lastAlertReportKey: null,
};

const guards = {
  inactive: chatSeen.shouldReportSeen({ ...base, active: false }),
  hidden: chatSeen.shouldReportSeen({ ...base, documentVisible: false }),
  away: chatSeen.shouldReportSeen({ ...base, away: true }),
  notFollowing: chatSeen.shouldReportSeen({ ...base, following: false }),
  notLoaded: chatSeen.shouldReportSeen({ ...base, chatLoaded: false }),
  disabledNoAlert: chatSeen.shouldReportSeen({ ...base, effectiveEnabled: false, hasOpenAlert: false }),
};

const normal = {
  newer: chatSeen.shouldReportSeen(base),
  eqServerSeen: chatSeen.shouldReportSeen({ ...base, serverSeenTs: t3 }),
  olderThanEnabledSince: chatSeen.shouldReportSeen({ ...base, enabledSinceTs: t4 }),
  eqLastReported: chatSeen.shouldReportSeen({ ...base, lastReportedTs: t3 }),
  nullNewest: chatSeen.shouldReportSeen({ ...base, newestAssistantTs: null }),
  invalidNewest: chatSeen.shouldReportSeen({ ...base, newestAssistantTs: "not-a-date" }),
};

// 3. hasOpenAlert cases (including effectiveEnabled=false and newestAssistantTs=null)
const openAlertWithTs = chatSeen.shouldReportSeen({
  ...base,
  effectiveEnabled: false,
  hasOpenAlert: true,
  openAlertKey: "ua1,ua2",
  newestAssistantTs: t1,
  serverSeenTs: t3,
  lastAlertReportKey: null,
});
const openAlertNullTs = chatSeen.shouldReportSeen({
  ...base,
  effectiveEnabled: false,
  hasOpenAlert: true,
  openAlertKey: "ua1",
  newestAssistantTs: null,
  lastAlertReportKey: null,
});

console.log(JSON.stringify({
  debounceMs: chatSeen.SEEN_DEBOUNCE_MS,
  emptyRes,
  openTrailingExcluded,
  closedTrailingIncluded,
  onlyOpenTurn,
  toolOnlyTurn,
  guards,
  normal,
  openAlertWithTs,
  openAlertNullTs,
}));
"""
    got = _run_node(body)
    assert got["debounceMs"] == 500, got
    assert got["emptyRes"] is None, got
    assert got["openTrailingExcluded"] == "2026-12-15T10:01:00.000Z", got
    assert got["closedTrailingIncluded"] == "2026-12-15T10:02:00.000Z", got
    assert got["onlyOpenTurn"] is None, got
    assert got["toolOnlyTurn"] is None, got

    assert got["guards"] == {
        "inactive": None,
        "hidden": None,
        "away": None,
        "notFollowing": None,
        "notLoaded": None,
        "disabledNoAlert": None,
    }, got["guards"]

    assert got["normal"]["newer"] is not None and got["normal"]["newer"]["ts"] == "2026-12-15T10:03:00.000Z", got["normal"]
    assert got["normal"]["eqServerSeen"] is None, got["normal"]
    assert got["normal"]["olderThanEnabledSince"] is None, got["normal"]
    assert got["normal"]["eqLastReported"] is None, got["normal"]
    assert got["normal"]["nullNewest"] is None, got["normal"]
    assert got["normal"]["invalidNewest"] is None, got["normal"]

    assert got["openAlertWithTs"] is not None and got["openAlertWithTs"]["ts"] == "2026-12-15T10:01:00.000Z", got
    assert got["openAlertNullTs"] is not None and got["openAlertNullTs"]["ts"] is None, got


@needs_node
def test_d13_frontend_latest_completed_open_turn_tail_parity():
    """D13: latestCompletedAssistantTs excludes open trailing turns across stale turnOpen/tail.open mismatches and unconsumed queued peer/user items inside an open trailing turn."""
    body = r"""
const chatSeen = loadModule(path.join(FRONTEND, "src/entities/sessions/chatSeen.ts"));

const t1 = "2026-12-15T10:01:00.000Z";
const t2 = "2026-12-15T10:02:00.000Z";

// 1. turnOpen=true with stale trailing { kind: "turn", open: false }
const twoTurnsClosedTail = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "answer 1" },
  { kind: "turn", ts: t1, open: false },
  { kind: "user", ts: "2026-12-15T10:01:30.000Z", text: "q2" },
  { kind: "assistant", ts: t2, text: "turn 2 text" },
  { kind: "turn", ts: t2, open: false },
];
const oneTurnClosedTail = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "turn 1 text" },
  { kind: "turn", ts: t1, open: false },
];

// 2. turnOpen=false (stale board poll) with trailing { kind: "turn", open: true }
const twoTurnsOpenTail = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "answer 1" },
  { kind: "turn", ts: t1, open: false },
  { kind: "user", ts: "2026-12-15T10:01:30.000Z", text: "q2" },
  { kind: "assistant", ts: t2, text: "turn 2 text" },
  { kind: "turn", ts: t2, open: true },
];
const oneTurnOpenTail = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "turn 1 text" },
  { kind: "turn", ts: t1, open: true },
];

// 3. Unconsumed queued peer/user item after assistant inside an open trailing turn
const queuedPeerSingle = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "mid-turn narration" },
  { kind: "message", ts: "2026-12-15T10:01:10.000Z", from: "peer", text: "queued peer" },
  { kind: "turn", ts: t1, open: true },
];
const queuedUserSingle = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q1" },
  { kind: "assistant", ts: t1, text: "mid-turn narration" },
  { kind: "user", ts: "2026-12-15T10:01:10.000Z", text: "queued user" },
  { kind: "turn", ts: t1, open: true },
];
const queuedPeerAfterClosed = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q0" },
  { kind: "assistant", ts: t1, text: "closed answer" },
  { kind: "turn", ts: t1, open: false },
  { kind: "user", ts: "2026-12-15T10:01:30.000Z", text: "q1" },
  { kind: "assistant", ts: t2, text: "mid-turn narration" },
  { kind: "message", ts: "2026-12-15T10:02:10.000Z", from: "peer", text: "queued peer" },
  { kind: "turn", ts: t2, open: true },
];
const queuedUserAfterClosed = [
  { kind: "user", ts: "2026-12-15T10:00:00.000Z", text: "q0" },
  { kind: "assistant", ts: t1, text: "closed answer" },
  { kind: "turn", ts: t1, open: false },
  { kind: "user", ts: "2026-12-15T10:01:30.000Z", text: "q1" },
  { kind: "assistant", ts: t2, text: "mid-turn narration" },
  { kind: "user", ts: "2026-12-15T10:02:10.000Z", text: "queued user" },
  { kind: "turn", ts: t2, open: true },
];

console.log(JSON.stringify({
  turnOpenTrueTwoClosedTail: chatSeen.latestCompletedAssistantTs(twoTurnsClosedTail, true),
  turnOpenTrueOneClosedTail: chatSeen.latestCompletedAssistantTs(oneTurnClosedTail, true),
  turnOpenFalseTwoOpenTail: chatSeen.latestCompletedAssistantTs(twoTurnsOpenTail, false),
  turnOpenFalseOneOpenTail: chatSeen.latestCompletedAssistantTs(oneTurnOpenTail, false),
  queuedPeerSingleTrue: chatSeen.latestCompletedAssistantTs(queuedPeerSingle, true),
  queuedPeerSingleFalse: chatSeen.latestCompletedAssistantTs(queuedPeerSingle, false),
  queuedUserSingleTrue: chatSeen.latestCompletedAssistantTs(queuedUserSingle, true),
  queuedUserSingleFalse: chatSeen.latestCompletedAssistantTs(queuedUserSingle, false),
  queuedPeerAfterClosedTrue: chatSeen.latestCompletedAssistantTs(queuedPeerAfterClosed, true),
  queuedPeerAfterClosedFalse: chatSeen.latestCompletedAssistantTs(queuedPeerAfterClosed, false),
  queuedUserAfterClosedTrue: chatSeen.latestCompletedAssistantTs(queuedUserAfterClosed, true),
  queuedUserAfterClosedFalse: chatSeen.latestCompletedAssistantTs(queuedUserAfterClosed, false),
}));
"""
    got = _run_node(body)
    assert got == {
        "turnOpenTrueTwoClosedTail": "2026-12-15T10:01:00.000Z",
        "turnOpenTrueOneClosedTail": None,
        "turnOpenFalseTwoOpenTail": "2026-12-15T10:01:00.000Z",
        "turnOpenFalseOneOpenTail": None,
        "queuedPeerSingleTrue": None,
        "queuedPeerSingleFalse": None,
        "queuedUserSingleTrue": None,
        "queuedUserSingleFalse": None,
        "queuedPeerAfterClosedTrue": "2026-12-15T10:01:00.000Z",
        "queuedPeerAfterClosedFalse": "2026-12-15T10:01:00.000Z",
        "queuedUserAfterClosedTrue": "2026-12-15T10:01:00.000Z",
        "queuedUserAfterClosedFalse": "2026-12-15T10:01:00.000Z",
    }, got


@needs_node
def test_d13_frontend_should_report_seen_conversation_since_and_snapshot_rejection():
    """D13: shouldReportSeen enforces conversationSinceTs floor when no open alert exists and suppresses repeats for matching non-empty snapshotKey/lastRejectedKey until snapshotKey changes."""
    body = r"""
const chatSeen = loadModule(path.join(FRONTEND, "src/entities/sessions/chatSeen.ts"));

const t1 = "2026-12-15T10:01:00.000Z";
const t2 = "2026-12-15T10:02:00.000Z";
const t3 = "2026-12-15T10:03:00.000Z";
const t4 = "2026-12-15T10:04:00.000Z";

const base = {
  active: true,
  documentVisible: true,
  away: false,
  following: true,
  chatLoaded: true,
  effectiveEnabled: true,
  hasOpenAlert: false,
  openAlertKey: "",
  newestAssistantTs: t3,
  serverSeenTs: t1,
  enabledSinceTs: t1,
  conversationSinceTs: null,
  lastReportedTs: t2,
  lastAlertReportKey: null,
  snapshotKey: "snap-open",
  lastRejectedKey: null,
};

console.log(JSON.stringify({
  eqConversationSince: chatSeen.shouldReportSeen({ ...base, conversationSinceTs: t3 }),
  olderThanConversationSince: chatSeen.shouldReportSeen({ ...base, conversationSinceTs: t4 }),
  newerThanConversationSince: chatSeen.shouldReportSeen({ ...base, conversationSinceTs: t2 }),
  openAlertBelowConversationSince: chatSeen.shouldReportSeen({
    ...base,
    hasOpenAlert: true,
    openAlertKey: "ua-1",
    conversationSinceTs: t4,
    lastAlertReportKey: null,
  }),
  rejectedSameSnapshot: chatSeen.shouldReportSeen({
    ...base,
    snapshotKey: "t3|open",
    lastRejectedKey: "t3|open",
  }),
  snapshotChangedAfterReject: chatSeen.shouldReportSeen({
    ...base,
    snapshotKey: "t3|closed",
    lastRejectedKey: "t3|open",
  }),
  emptySnapshotKeyNotSuppressed: chatSeen.shouldReportSeen({
    ...base,
    snapshotKey: "",
    lastRejectedKey: "",
  }),
  nonEmptySnapshotWithNullRejected: chatSeen.shouldReportSeen({
    ...base,
    snapshotKey: "t3|open",
    lastRejectedKey: null,
  }),
}));
"""
    got = _run_node(body)
    assert got["eqConversationSince"] is None, got
    assert got["olderThanConversationSince"] is None, got
    assert got["newerThanConversationSince"] is not None and got["newerThanConversationSince"]["ts"] == "2026-12-15T10:03:00.000Z", got
    assert got["openAlertBelowConversationSince"] is not None and got["openAlertBelowConversationSince"]["ts"] == "2026-12-15T10:03:00.000Z", got
    assert got["rejectedSameSnapshot"] is None, got
    assert got["snapshotChangedAfterReject"] is not None and got["snapshotChangedAfterReject"]["ts"] == "2026-12-15T10:03:00.000Z", got
    assert got["emptySnapshotKeyNotSuppressed"] is not None and got["emptySnapshotKeyNotSuppressed"]["ts"] == "2026-12-15T10:03:00.000Z", got
    assert got["nonEmptySnapshotWithNullRejected"] is not None and got["nonEmptySnapshotWithNullRejected"]["ts"] == "2026-12-15T10:03:00.000Z", got


def test_d13_frontend_chat_tab_seen_report_no_poisoning_wiring():
    """D13: ChatTab.tsx passes conversationSinceTs/snapshotKey/lastRejectedKey, advances setSeenReport ts only from result.chat_seen_ts (never newerTs(reportTs, result.chat_seen_ts)), and tracks rejectedKey on !result.changed && result.resolved === 0."""
    chat_tab_src = (FRONTEND / "src/entities/sessions/ChatTab.tsx").read_text(encoding="utf-8")
    assert "setSeenReport" in chat_tab_src
    assert "result.chat_seen_ts" in chat_tab_src
    assert not re.search(r"newerTs\(\s*reportTs\s*,\s*result\.chat_seen_ts\s*\)", chat_tab_src)
    assert not re.search(r"newerTs\(\s*result\.chat_seen_ts\s*,\s*reportTs\s*\)", chat_tab_src)
    assert not re.search(r"newerTs\(\s*prev\.ts\s*,\s*reportTs\s*\)", chat_tab_src)
    assert "rejectedKey" in chat_tab_src
    assert "result.changed || result.resolved > 0" in chat_tab_src
    assert "rejectedKey: accepted ? null : seenSnapshotKey" in chat_tab_src
    assert "lastRejectedKey" in chat_tab_src
    assert "snapshotKey" in chat_tab_src
    assert "conversationSinceTs" in chat_tab_src


# ---- D14: Property — Hypothesis


@st.composite
def _alert_scenario(draw):
    """Generate a sequence of session/settings/reply/seen/rename/dismiss/check actions with ordered timestamps."""
    n_steps = draw(st.integers(min_value=4, max_value=18))
    actions = []
    t_offset = 10
    for _ in range(n_steps):
        t_offset += draw(st.integers(min_value=1, max_value=120))
        kind = draw(
            st.sampled_from([
                "global_flag",
                "global_minutes",
                "session_settings",
                "reply",
                "seen",
                "rename",
                "dismiss",
                "check",
            ])
        )
        if kind == "global_flag":
            actions.append((t_offset, kind, draw(st.booleans())))
        elif kind == "global_minutes":
            actions.append((t_offset, kind, draw(st.sampled_from([0, 1, 2, 5, 10]))))
        elif kind == "session_settings":
            actions.append((
                t_offset,
                kind,
                (draw(st.sampled_from([None, True, False])), draw(st.sampled_from([None, 0, 1, 5]))),
            ))
        elif kind == "reply":
            actions.append((t_offset, kind, draw(st.text(alphabet="abcdef012345 ", min_size=1, max_size=20).filter(str.strip))))
        elif kind == "seen":
            delta = draw(st.integers(min_value=-200, max_value=30))
            actions.append((t_offset, kind, delta))
        elif kind == "rename":
            actions.append((t_offset, kind, None))
        elif kind == "dismiss":
            actions.append((t_offset, kind, None))
        else:
            actions.append((t_offset, kind, None))
    return actions


@given(actions=_alert_scenario())
def test_d14_property_monotonic_seen_watermark_single_open_alert_and_replay_equivalence(actions):
    """D14: Across arbitrary sequences of settings, overrides, replies, seen, rename, dismiss, and check_alerts:
    1. chat_seen_ts is monotonically non-decreasing;
    2. every raised new_message alert obeys baseline and delay invariants;
    3. at most 1 unseen+unresolved new_message alert exists per session and repeat check_alerts never duplicates;
    4. fold(events) reproduces identical settings, session alert state, chat_seen_ts, and user_alerts."""
    ua = _ua()
    with tempfile.TemporaryDirectory(prefix="uma-hyp-") as td:
        tmp = Path(td)
        server, home = _make_server(tmp, [
            _session_new("w1", W1, "c1", ts=T0),
            _session_state("w1", "c1", running=True, status="idle", ts=at(T0, 1)),
        ])
        try:
            cur_name = "w1"
            rename_idx = 0
            msg_idx = 0
            transcript_records: list[dict] = []
            prev_seen_epoch: float | None = None
            alert_count = 0

            for t_off, kind, arg in actions:
                ts = at(T0, t_off)
                now = epoch(ts)
                if kind == "global_flag":
                    server.log.append({"type": "setting", "key": "new_message_alert", "value": arg, "ts": ts})
                elif kind == "global_minutes":
                    server.log.append({"type": "setting", "key": "new_message_alert_minutes", "value": arg, "ts": ts})
                elif kind == "session_settings":
                    flag, mins = arg
                    server.log.append({
                        "type": "session_message_alert_settings",
                        "session": W1,
                        "new_message_alert": flag,
                        "new_message_alert_minutes": mins,
                        "ts": ts,
                    })
                elif kind == "reply":
                    msg_idx += 1
                    transcript_records.extend(_turn(at(ts, -0.5), ts, f"p{msg_idx}", arg, f"m{msg_idx}"))
                    _attach_transcript(server, cur_name, transcript_records)
                elif kind == "seen":
                    seen_target = at(T0, max(1, t_off + arg))
                    server.log.append({"type": "session_seen", "session": W1, "seen_ts": seen_target, "ts": ts})
                elif kind == "rename":
                    rename_idx += 1
                    new_name = f"w1_r{rename_idx}"
                    server.log.append({"type": "session_rename", "old": cur_name, "new": new_name, "ts": ts})
                    cur_name = new_name
                elif kind == "dismiss":
                    for aid, a in list(server.log.board["user_alerts"].items()):
                        if a.get("kind") == "new_message" and a.get("session") == W1 and a.get("seen_ts") is None:
                            server.log.append({"type": "user_alert_seen", "id": aid, "ts": ts})
                elif kind == "check":
                    board = server.log.board
                    session = board["sessions"][cur_name]
                    baseline_before = ua.unread_watermark(board, session, server.log.conversation_since.get(cur_name))
                    on, delay = ua.effective(board, session)
                    ua.check_new_message_alerts(server, now)

                    new_alerts = _new_msg_alerts(server, W1)
                    if len(new_alerts) > alert_count:
                        assert on is True
                        for raised in new_alerts[alert_count:]:
                            data = raised["data"]
                            assert epoch(data["reply_ts"]) > baseline_before
                            assert delay == 0 or now - epoch(data["first_unread_ts"]) >= delay * ua.MINUTE_SECONDS
                        alert_count = len(new_alerts)

                    # Invariant 3: at most 1 open unseen new_message alert, and re-running check_alerts never duplicates.
                    open_unseen = [
                        a
                        for a in server.log.board["user_alerts"].values()
                        if a.get("kind") == "new_message"
                        and a.get("session") == W1
                        and a.get("seen_ts") is None
                        and a.get("resolved_ts") is None
                    ]
                    assert len(open_unseen) <= 1, open_unseen
                    ua.check_new_message_alerts(server, now)
                    assert len(_new_msg_alerts(server, W1)) == alert_count

                # Invariant 1: chat_seen_ts is monotonically non-decreasing after every step.
                cur_seen = server.log.board["sessions"][cur_name]["chat_seen_ts"]
                if cur_seen is not None:
                    cur_seen_ep = epoch(cur_seen)
                    if prev_seen_epoch is not None:
                        assert cur_seen_ep >= prev_seen_epoch
                    prev_seen_epoch = cur_seen_ep
                else:
                    assert prev_seen_epoch is None

            # Invariant 4: full replay from scratch matches live board.
            replayed = fold([dict(e) for e in server.log.events])
            assert replayed["settings"] == server.log.board["settings"]
            assert replayed["user_alerts"] == server.log.board["user_alerts"]
            for field in ("new_message_alert", "new_message_alert_minutes", "new_message_alert_since", "chat_seen_ts"):
                assert replayed["sessions"][cur_name][field] == server.log.board["sessions"][cur_name][field], field
        finally:
            server.log.db.close()
            shutil.rmtree(home, ignore_errors=True)
