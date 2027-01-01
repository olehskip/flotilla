"""specs/alert-fixes.md D1-D3: usage alert deduplication, Claude attribution, and batch POST /api/user-alerts/seen."""

import json
import uuid
from pathlib import Path

from flotilla.coordination.alerts import check_alerts, usage_alert, usage_key, usage_threshold_alert
from flotilla.coordination.messages import epoch
from flotilla.server import Config, Server
from flotilla.lifecycle.transcripts import SessionTranscripts
from night_helpers import seed_events


def make_server(tmp_path: Path) -> tuple[Server, str]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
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
    server.log.append({
        "ts": "2026-11-15T22:00:00.000Z",
        "type": "session_new",
        "id": board_id,
        "name": "w1",
        "agent": "claude",
        "screen": "flotilla_w1",
        "dir": str(tmp_path / "w1"),
        "session_id": claude_sid,
        "role": "worker",
    })
    server.log.append({
        "ts": "2026-11-15T22:00:01.000Z",
        "type": "session_state",
        "name": "w1",
        "running": True,
        "at_shell": False,
        "attached": False,
        "status": "idle",
        "session_id": claude_sid,
        "cwd": str(tmp_path / "w1"),
    })
    return server, board_id


def attach_rejection_transcript(server: Server, name: str, ts: str, text: str) -> None:
    claude_sid = server.log.board["sessions"][name]["session_id"]
    path = server.config.claude_home / "projects" / "x" / f"{claude_sid}.jsonl"
    record = {
        "type": "assistant",
        "timestamp": ts,
        "isApiErrorMessage": True,
        "error": "rate_limit",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
        },
    }
    path.write_text(json.dumps(record) + "\n")
    st = SessionTranscripts(server.config.claude_home, claude_sid)
    st.update(server.config.harness)
    server.transcripts[claude_sid] = st


# ---- D1: deduplication

def test_usage_key_normalizes_limit_and_epoch_with_fallback():
    """D1: usage_key normalizes REJECTION_LIMITS and integer epoch seconds for resets_at, falling back to resets."""
    iso_a = "2026-11-16T00:20:00.000Z"
    iso_b = "2026-11-16T00:20:00.789Z"
    iso_c = "2026-11-16T00:20:00Z"
    want_epoch = int(epoch(iso_a))

    assert usage_key({"limit": "5-hour", "resets_at": iso_a, "resets": "12:20am"}) == ("five_hour", want_epoch)
    assert usage_key({"limit": "session", "resets_at": iso_b, "resets": "12:20am"}) == ("five_hour", want_epoch)
    assert usage_key({"limit": "five_hour", "resets_at": iso_c, "resets": None}) == ("five_hour", want_epoch)
    assert usage_key({"limit": "weekly", "resets_at": None, "resets": "Nov 20"}) == ("seven_day", "Nov 20")
    assert usage_key({"limit": "5-hour", "resets_at": "bad-ts", "resets": "12:20am"}) == ("five_hour", "12:20am")


def test_transcript_rejection_and_sdk_utilization_1_raise_one_usage_alert(tmp_path, monkeypatch):
    """D1/D2: transcript 5-hour rejection + rate_limits.five_hour utilization=1 within same minute raise 1 usage alert."""
    now = epoch("2026-11-15T23:05:00.000Z")
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: now)

    server, board_id = make_server(tmp_path)
    attach_rejection_transcript(
        server,
        "w1",
        "2026-11-15T23:04:00.000Z",
        "You've hit your 5-hour limit · resets 12:20am (UTC)",
    )
    server.log.append({
        "ts": "2026-11-15T23:04:30.000Z",
        "type": "rate_limit",
        "rate_limit_type": "five_hour",
        "status": "rejected",
        "utilization": 1,
        "resets_at": "2026-11-16T00:20:23.000Z",
        "session": board_id,
    })

    check_alerts(server)
    usage_events = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "usage"]
    assert len(usage_events) == 1, usage_events
    assert usage_events[0]["session"] is None
    assert usage_events[0]["text"].startswith("Claude ")

    # Second poll does not duplicate either
    check_alerts(server)
    usage_events_after = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "usage"]
    assert len(usage_events_after) == 1


def test_earlier_nonzero_threshold_warning_does_not_suppress_rejection_alert(tmp_path, monkeypatch):
    """D1: an earlier 25%/10%/5%/1% usage alert (threshold > 0) does not suppress a 0% transcript rejection alert."""
    now = epoch("2026-11-15T23:05:00.000Z")
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: now)

    server, _ = make_server(tmp_path)
    server.log.append({
        "ts": "2026-11-15T22:30:00.000Z",
        "type": "user_alert",
        "id": "ua1",
        "kind": "usage",
        "session": None,
        "text": "Claude 5-hour limit: 24% left",
        "data": {
            "limit": "five_hour",
            "threshold": 25,
            "remaining": 24.0,
            "resets_at": "2026-11-16T00:20:00.000Z",
            "resets": None,
        },
    })
    attach_rejection_transcript(
        server,
        "w1",
        "2026-11-15T23:04:00.000Z",
        "You've hit your 5-hour limit · resets 12:20am (UTC)",
    )

    check_alerts(server)
    usage_events = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "usage"]
    assert [e["data"]["threshold"] for e in usage_events] == [25, 0]


def test_usage_threshold_alert_dedups_against_5_hour_alert_within_60s(tmp_path):
    """D1: usage_threshold_alert normalizes 5-hour -> five_hour and treats resets_at within 60 s as the same window."""
    server, board_id = make_server(tmp_path)
    server.log.append({
        "ts": "2026-11-15T23:04:00.000Z",
        "type": "rate_limit",
        "rate_limit_type": "five_hour",
        "status": "rejected",
        "utilization": 1,
        "resets_at": "2026-11-16T00:20:45.000Z",
        "session": board_id,
    })
    existing = [{
        "id": "ua1",
        "kind": "usage",
        "data": {
            "limit": "5-hour",
            "threshold": 0,
            "remaining": 0,
            "resets_at": "2026-11-16T00:20:00.000Z",
            "resets": "12:20am",
        },
    }]
    before = len(server.log.events)
    usage_threshold_alert(server, existing)
    assert len(server.log.events) == before


# ---- D2: Claude attribution

def test_usage_alert_text_prefixed_with_claude():
    """D2: usage_alert prefixes text with 'Claude '."""
    now = epoch("2026-11-15T23:05:00.000Z")
    got = usage_alert(
        "2026-11-15T23:00:00.000Z",
        "You've hit your 5-hour limit · resets 12:20am (UTC)",
        now,
    )
    assert got is not None
    assert got["text"] == "Claude 5-hour limit reached: 0% left, resets 12:20am"


def test_usage_alerts_have_null_session_and_claude_prefix_while_rate_limit_keeps_session(tmp_path, monkeypatch):
    """D2: rejection & threshold user_alerts log session=None and 'Claude ' prefix; rate_limit still logs session id."""
    now = epoch("2026-11-15T23:05:00.000Z")
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: now)

    # Rejection path
    srv1, sid1 = make_server(tmp_path / "rej")
    attach_rejection_transcript(
        srv1,
        "w1",
        "2026-11-15T23:04:00.000Z",
        "You've hit your 5-hour limit · resets 12:20am (UTC)",
    )
    check_alerts(srv1)
    rej_alerts = [e for e in srv1.log.events if e["type"] == "user_alert" and e["kind"] == "usage"]
    rate_limits = [e for e in srv1.log.events if e["type"] == "rate_limit"]
    assert len(rej_alerts) == 1
    assert rej_alerts[0]["session"] is None
    assert rej_alerts[0]["text"] == "Claude 5-hour limit reached: 0% left, resets 12:20am"
    assert len(rate_limits) == 1 and rate_limits[0]["session"] == sid1

    # Threshold path
    srv2, sid2 = make_server(tmp_path / "thr")
    srv2.log.append({
        "ts": "2026-11-15T23:04:00.000Z",
        "type": "rate_limit",
        "rate_limit_type": "five_hour",
        "status": "allowed",
        "utilization": 0.80,
        "resets_at": "2026-11-16T00:20:00.000Z",
        "session": sid2,
    })
    check_alerts(srv2)
    thr_alerts = [e for e in srv2.log.events if e["type"] == "user_alert" and e["kind"] == "usage"]
    assert len(thr_alerts) == 1
    assert thr_alerts[0]["session"] is None
    assert thr_alerts[0]["text"] == "Claude 5-hour limit: 20% left"


# ---- D3: batch POST /api/user-alerts/seen

def test_post_all_user_alerts_seen_marks_only_unseen_once_and_returns_count(flotilla):
    """D3: POST /api/user-alerts/seen marks every unseen alert once, returns {"count": n}, and repeats return 0."""
    seed_events(flotilla, [
        {
            "ts": "2026-11-15T10:00:00.000Z",
            "type": "user_alert",
            "id": "ua1",
            "kind": "usage",
            "session": None,
            "text": "Claude 5-hour limit: 20% left",
            "data": {},
        },
        {
            "ts": "2026-11-15T10:01:00.000Z",
            "type": "user_alert",
            "id": "ua2",
            "kind": "usage",
            "session": None,
            "text": "Claude 5-hour limit: 10% left",
            "data": {},
        },
        {
            "ts": "2026-11-15T10:01:30.000Z",
            "type": "user_alert_seen",
            "id": "ua2",
        },
        {
            "ts": "2026-11-15T10:02:00.000Z",
            "type": "user_alert",
            "id": "ua3",
            "kind": "usage",
            "session": None,
            "text": "Claude 5-hour limit: 5% left",
            "data": {},
        },
    ])
    flotilla.start_server()

    status, _, body = flotilla.post_json("/api/user-alerts/seen", {})
    assert status == 200, body
    assert json.loads(body) == {"count": 2}

    seen_ids = [e["id"] for e in flotilla.events() if e["type"] == "user_alert_seen"]
    assert sorted(seen_ids) == ["ua1", "ua2", "ua3"]

    # Second call finds 0 unseen and appends no duplicate user_alert_seen events
    status2, _, body2 = flotilla.post_json("/api/user-alerts/seen", {})
    assert status2 == 200, body2
    assert json.loads(body2) == {"count": 0}
    assert sorted(e["id"] for e in flotilla.events() if e["type"] == "user_alert_seen") == ["ua1", "ua2", "ua3"]


def test_post_all_user_alerts_seen_empty_and_single_alert_seen_route(flotilla):
    """D3: POST /api/user-alerts/seen returns 0 when empty, and POST /api/user-alerts/{id}/seen still works."""
    seed_events(flotilla, [
        {
            "ts": "2026-11-15T10:00:00.000Z",
            "type": "user_alert",
            "id": "ua1",
            "kind": "usage",
            "session": None,
            "text": "Claude 5-hour limit: 5% left",
            "data": {},
        },
    ])
    flotilla.start_server()

    # Single alert route still works
    status, _, body = flotilla.post_json("/api/user-alerts/ua1/seen", {})
    assert status == 200, body
    alert = json.loads(body)
    assert alert["id"] == "ua1" and isinstance(alert["seen_ts"], str)

    # Batch route now sees 0 unseen
    status2, _, body2 = flotilla.post_json("/api/user-alerts/seen", {})
    assert status2 == 200, body2
    assert json.loads(body2) == {"count": 0}


def test_duplicate_transcript_rejections_emit_one_alert(tmp_path, monkeypatch):
    """D10. Deduplicate structured rejection records for the same reset."""
    now = epoch("2026-11-15T23:05:00.000Z")
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: now)
    server, board_id = make_server(tmp_path)
    sid = server.log.board["sessions"]["w1"]["session_id"]
    path = server.config.claude_home / "projects" / "x" / f"{sid}.jsonl"
    info = {
        "status": "rejected",
        "rateLimitType": "five_hour",
        "resetsAt": int(epoch("2026-11-16T00:20:00.000Z")),
    }
    with path.open("w") as stream:
        for index in range(2):
            record = {
                "type": "assistant",
                "timestamp": f"2026-11-15T23:04:0{index}.000Z",
                "isApiErrorMessage": True,
                "apiErrorParams": {"rate_limit_info": info},
                "message": {
                    "id": f"err{index}",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Claude usage limit reached"}],
                },
            }
            stream.write(json.dumps(record) + "\n")
    transcripts = SessionTranscripts(server.config.claude_home, sid)
    transcripts.update(server.config.harness)
    server.transcripts[sid] = transcripts
    check_alerts(server)
    check_alerts(server)
    [limit] = [e for e in server.log.events if e["type"] == "rate_limit"]
    assert (limit["session"], limit["status"], limit["rate_limit_type"]) == (board_id, "rejected", "five_hour")
    assert [a["kind"] for a in server.log.board["user_alerts"].values() if a["kind"] == "usage"] == ["usage"]
