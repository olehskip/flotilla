"""Tests for specs/starred.md D1-D10: GET /api/starred endpoint and compact UI contract."""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from board_fixtures import assistant, at, fixture_f, text, tool_result, tool_use, usage, user_prompt
from conftest import needs_screen
from fastapi.testclient import TestClient
from support.frontend_harness import needs_node, session_event

from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.coordination.messages import epoch
from flotilla.server import Config, Server

REPO = Path(__file__).resolve().parent.parent

REQUIRED_CARD_KEYS = {
    "name",
    "driver",
    "model",
    "status",
    "status_since",
    "attention",
    "flotilla_code",
    "needs_user",
    "error",
    "activities",
    "last_reply",
    "last_reply_ts",
    "runs",
    "tasks_done",
    "tasks_total",
    "active_task",
    "subagents",
    "background_tasks",
    "open_questions",
    "overdue_count",
    "peer_open_in",
    "peer_open_out",
    "peer_messages",
    "context",
    "cost_today_usd",
    "capabilities",
    "seq",
}

AUTH = ("flotilla", "pw")


def utc_today_t0() -> str:
    """Midnight UTC today in transcript/log ISO form, so +N seconds stays on today's UTC date."""
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def utc_yesterday_t0() -> str:
    """Midnight UTC yesterday in transcript/log ISO form."""
    day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    return day.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def recent_ts(minutes_ago: float = 0.0, seconds_ago: float = 0.0) -> str:
    dt = datetime.now(UTC) - timedelta(minutes=minutes_ago, seconds=seconds_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def future_ts(hours: float = 2.0) -> str:
    dt = datetime.now(UTC) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def make_starred_app(tmp_path: Path, monkeypatch) -> tuple[Server, TestClient, Path]:
    """Create an isolated Server + FastAPI TestClient wired via R.flotilla without starting background polls."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>")

    cfg = Config(
        home=home,
        claude_home=claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
    )
    server = Server(cfg)
    passwd = cfg.state / "passwd"
    passwd.write_text(hash_password("pw") + "\n")
    passwd.chmod(0o600)

    monkeypatch.setattr(R, "flotilla", server)
    client = TestClient(create_app(passwd, dist))
    return server, client, claude_home


def add_session(
    server: Server,
    tmp_path: Path,
    name: str,
    *,
    running: bool = True,
    status: str = "idle",
    kind: str = "sdk",
    driver: str = "claude",
    busy: bool = False,
    context: dict | None = None,
    transcript_records: list[dict] | None = None,
    ts: str = "2026-11-15T22:00:00.000Z",
) -> tuple[str, str]:
    """Append session_new and session_state, optionally write transcript and attach a fake runner link."""
    board_id = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    server.log.append(session_event(name, tmp_path / name, kind, ts=ts, driver=driver, board_id=board_id, session_id=claude_sid))
    server.log.append(
        {
            "ts": at(ts, 1),
            "type": "session_state",
            "name": name,
            "running": running,
            "at_shell": False,
            "attached": False,
            "status": status,
            "session_id": claude_sid,
            "cwd": str(tmp_path / name),
        }
    )
    if transcript_records is not None:
        path = server.config.claude_home / "projects" / "x" / f"{claude_sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in transcript_records))
    if running and kind == "sdk" and (busy or context is not None):
        server.runners[claude_sid] = SimpleNamespace(
            connected=True,
            busy=busy,
            phase="model" if busy else "idle",
            context=context,
            questions={},
            background_tasks=[],
            running_subagents=[],
            running_delegates=[],
            movable_tools=[],
        )
    return board_id, claude_sid


def peer_message(server, ts, message_id, sender, to, kind, text, *, re=None):
    """Append an inline board message with its optional reply reference."""
    server.log.append(
        {
            "ts": ts,
            "type": "message",
            "via": "flotilla",
            "id": message_id,
            "from": sender,
            "to": to,
            "kind": kind,
            "card": None,
            "re": re,
            "text": text,
            "delivery": "inline",
        }
    )


def track_run(server, ts, run_id, session, name, log, pid, *, stall_minutes=15):
    """Register a tracked run for a session card."""
    server.log.append(
        {
            "ts": ts,
            "type": "run_track",
            "id": run_id,
            "session": session,
            "name": name,
            "log": str(log),
            "pid": pid,
            "stall_minutes": stall_minutes,
        }
    )


def run_state(server, ts, run_id, state, **details):
    """Append the exact state and optional progress fields supplied by a scenario."""
    server.log.append({"ts": ts, "type": "run_state", "id": run_id, "state": state, **details})


def user_alert(server, ts, alert_id, kind, session, text, *, data):
    """Record a session alert with its original payload."""
    server.log.append({"ts": ts, "type": "user_alert", "id": alert_id, "kind": kind, "session": session, "text": text, "data": data})


def cards_by_name(payload: dict) -> dict[str, dict]:
    return {card["name"]: card for card in payload["cards"]}


# ---- D1, D3, D9, Interface: auth, top-level shape, summary, all sessions


def test_starred_requires_auth_and_returns_contract_shape(tmp_path, monkeypatch):
    """D9 / Interface: GET /api/starred rejects unauthenticated requests with 401 and returns 200 with summary, cards, and feed."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    unauth = client.get("/api/starred")
    assert unauth.status_code == 401

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"summary", "cards", "feed", "settings"}
    assert body["summary"] == {"working": 0, "waiting": 0, "runs": 0, "cost_today_usd": 0}
    assert body["cards"] == []
    assert body["feed"] == []


def test_starred_lists_all_board_sessions_and_aggregates_summary(tmp_path, monkeypatch):
    """D1 / D3 / D9: all board sessions (busy, idle, waiting, error, stopped) appear as cards and summary aggregates working, waiting, live runs, and today's UTC cost."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()

    bid_work, sid_work = add_session(
        server,
        tmp_path,
        "w_work",
        running=True,
        busy=True,
        transcript_records=fixture_f(today, "s-work"),
    )
    bid_idle, _ = add_session(
        server,
        tmp_path,
        "w_idle",
        running=True,
        busy=False,
        transcript_records=[
            user_prompt(today, "check"),
            assistant(at(today, 2), "m-idle", [text("answer")], usage(2, 3, 0, 0)),
        ],
    )
    bid_wait, _ = add_session(server, tmp_path, "w_wait", running=True)
    bid_err, _ = add_session(server, tmp_path, "w_err", running=True)
    add_session(server, tmp_path, "w_stop", running=False, status="unknown")

    # 1 running run + 1 paused run (both live) + 1 finished run (not live)
    track_run(server, recent_ts(minutes_ago=2), "r1", bid_work, "backfill", tmp_path / "r1.log", 1001)
    track_run(server, recent_ts(minutes_ago=3), "r2", bid_idle, "indexer", tmp_path / "r2.log", 1002)
    run_state(server, recent_ts(minutes_ago=1), "r2", "paused", pause_reason="cooldown")
    track_run(server, recent_ts(minutes_ago=5), "r3", bid_idle, "old-job", tmp_path / "r3.log", 1003)
    run_state(server, recent_ts(minutes_ago=4), "r3", "finished", ended_ts=recent_ts(minutes_ago=4), outcome="finished")

    # Unresolved question alert on w_wait; unresolved usage alert on w_err
    user_alert(
        server,
        recent_ts(minutes_ago=1),
        "ua1",
        "question",
        bid_wait,
        "Proceed with deploy?",
        data={"source": "flotilla", "options": ["yes", "no"], "multi": False},
    )
    user_alert(
        server,
        recent_ts(minutes_ago=1),
        "ua2",
        "usage",
        bid_err,
        "Claude five_hour limit reached: 0% left, resets 4:36am",
        data={"limit": "five_hour", "threshold": 0, "remaining": 0, "resets_at": future_ts()},
    )

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    cards = cards_by_name(body)
    assert set(cards) == {"w_work", "w_idle", "w_wait", "w_err", "w_stop"}
    for card in cards.values():
        assert REQUIRED_CARD_KEYS <= set(card)

    assert cards["w_work"]["status"] == "working"
    assert cards["w_idle"]["status"] == "idle"
    assert cards["w_wait"]["status"] == "waiting"
    assert cards["w_err"]["status"] == "error"
    assert cards["w_stop"]["status"] == "stopped"

    # fixture_f = 0.001504, single opus-5-5 subagent-shape reply = 0.000068 -> total 0.001572
    assert body["summary"]["working"] == 1
    assert body["summary"]["waiting"] == 1
    assert body["summary"]["runs"] == 2
    assert body["summary"]["cost_today_usd"] == pytest.approx(0.001572, abs=1e-6)
    assert cards["w_work"]["runs"][0]["id"] == "r1"
    assert sid_work


# ---- D3, D4, D9: Card status & needs_user


def test_card_status_stopped_when_not_running(tmp_path, monkeypatch):
    """D9: a session with running=False gets status 'stopped' regardless of prior busy/waiting status."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "s_busy_stopped", running=False, status="busy", kind="screen", driver=None)
    add_session(server, tmp_path, "s_wait_stopped", running=False, status="waiting", kind="screen", driver=None)

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    cards = cards_by_name(resp.json())
    assert cards["s_busy_stopped"]["status"] == "stopped"
    assert cards["s_wait_stopped"]["status"] == "stopped"


def test_card_status_error_with_usage_alert_and_clears_when_resolved(tmp_path, monkeypatch):
    """D4 / D9: an unresolved 'usage' alert sets card status='error', needs_user=True, and populates error details; resolving it restores 'idle' and clears error."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    bid, _ = add_session(server, tmp_path, "w1", running=True)
    reset_iso = future_ts()
    alert_text = "Claude five_hour limit reached: 0% left, resets 4:36am"

    user_alert(
        server,
        recent_ts(seconds_ago=30),
        "ua_usage",
        "usage",
        bid,
        alert_text,
        data={"limit": "five_hour", "threshold": 0, "remaining": 0, "resets_at": reset_iso, "resets": "4:36am"},
    )

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    card = cards_by_name(resp.json())["w1"]
    assert card["status"] == "error"
    assert card["needs_user"] is True
    assert card["error"] is not None
    assert card["error"].get("resets_at") == reset_iso
    msg = card["error"].get("text") or card["error"].get("message") or ""
    assert "4:36am" in msg and "limit" in msg.lower()

    server.log.append({"ts": recent_ts(seconds_ago=5), "type": "user_alert_resolved", "id": "ua_usage"})
    after = cards_by_name(client.get("/api/starred", auth=AUTH).json())["w1"]
    assert after["status"] == "idle"
    assert after["error"] is None
    assert after["needs_user"] is False


def test_card_status_waiting_for_question_alert_or_waiting_input(tmp_path, monkeypatch):
    """D9: card status is 'waiting' and needs_user=True when an open 'question' alert exists or board status is 'waiting'."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    bid_q, _ = add_session(server, tmp_path, "w_question", running=True)
    add_session(server, tmp_path, "w_perm", running=True, status="waiting", kind="screen", driver=None)

    user_alert(
        server,
        recent_ts(seconds_ago=20),
        "ua_q",
        "question",
        bid_q,
        "Which DB?",
        data={"source": "flotilla", "options": ["postgres", "sqlite"], "multi": False},
    )

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    cards = cards_by_name(resp.json())

    q_card = cards["w_question"]
    assert q_card["status"] == "waiting"
    assert q_card["needs_user"] is True
    assert len(q_card["open_questions"]) == 1
    assert q_card["open_questions"][0]["question"] == "Which DB?"
    assert q_card["open_questions"][0]["options"] == ["postgres", "sqlite"]

    p_card = cards["w_perm"]
    assert p_card["status"] == "waiting"
    assert p_card["needs_user"] is True


def test_card_needs_user_for_overdue_incoming_and_stalled_run(tmp_path, monkeypatch):
    """D3 / D9: needs_user is True for overdue incoming peer messages (overdue_count > 0) and for stalled tracked runs, and False when idle with none."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "w_sender", running=True)
    add_session(server, tmp_path, "w_overdue", running=True)
    bid_stalled, _ = add_session(server, tmp_path, "w_stalled", running=True)
    add_session(server, tmp_path, "w_clean", running=True)

    # Overdue incoming peer message to w_overdue (default FLOTILLA_OVERDUE_SECONDS=900 -> 20 min ago is overdue)
    peer_message(server, recent_ts(minutes_ago=20), "m1", "w_sender", "w_overdue", "ask", "still waiting?")

    # Stalled tracked run on w_stalled
    track_run(server, recent_ts(minutes_ago=20), "r_stall", bid_stalled, "dump", tmp_path / "dump.log", 2001, stall_minutes=10)
    run_state(server, recent_ts(minutes_ago=2), "r_stall", "stalled")

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    cards = cards_by_name(resp.json())

    assert cards["w_overdue"]["overdue_count"] == 1
    assert cards["w_overdue"]["needs_user"] is True
    assert cards["w_stalled"]["needs_user"] is True
    assert cards["w_clean"]["overdue_count"] == 0
    assert cards["w_clean"]["needs_user"] is False


# ---- D4, D9, Boundaries: Card content


def test_last_reply_only_from_latest_assistant_never_user_or_draft(tmp_path, monkeypatch):
    """D4 / D9 / Boundaries: last_reply comes strictly from the latest 'assistant' chat item, never user prompts or session drafts."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    t0 = utc_today_t0()

    bid_with, _ = add_session(
        server,
        tmp_path,
        "w_with_reply",
        running=True,
        transcript_records=[
            user_prompt(at(t0, 0), "first user prompt"),
            assistant(at(t0, 5), "a1", [text("earlier assistant reply")], usage(1, 2, 0, 0)),
            assistant(at(t0, 10), "a2", [text("latest assistant conclusion")], usage(1, 2, 0, 0)),
            user_prompt(at(t0, 20), "follow-up user prompt that must not appear"),
        ],
    )
    bid_no_reply, _ = add_session(
        server,
        tmp_path,
        "w_user_only",
        running=True,
        transcript_records=[
            user_prompt(at(t0, 0), "only a user prompt"),
        ],
    )

    server.log.append({"type": "session_draft", "session": bid_with, "text": "unsent draft text"})
    server.log.append({"type": "session_draft", "session": bid_no_reply, "text": "another unsent draft"})

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    cards = cards_by_name(resp.json())

    assert cards["w_with_reply"]["last_reply"] == "latest assistant conclusion"
    assert cards["w_with_reply"]["last_reply_ts"] == at(t0, 10)
    assert cards["w_user_only"]["last_reply"] is None
    assert cards["w_user_only"]["last_reply_ts"] is None


def test_activities_up_to_3_chronological_plain_words_and_durations(tmp_path, monkeypatch):
    """D4 / D9: activities has at most 3 chronological plain-word entries with duration_s on completed tools and omitted/None on the open tool."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    t0 = utc_today_t0()

    records = [
        user_prompt(at(t0, 0), "fix it"),
        assistant(at(t0, 1), "m1", [tool_use("u0", "Read", {"file_path": "/repo/older.py"})], usage(1, 1, 0, 0)),
        tool_result(at(t0, 3), "u0"),
        assistant(at(t0, 10), "m2", [tool_use("u1", "Read", {"file_path": "/repo/runs.py"})], usage(1, 1, 0, 0)),
        tool_result(at(t0, 14), "u1"),
        assistant(
            at(t0, 20),
            "m3",
            [tool_use("u2", "Edit", {"file_path": "/repo/ChatTab.tsx", "old_string": "a", "new_string": "b"})],
            usage(1, 1, 0, 0),
        ),
        tool_result(at(t0, 25), "u2"),
        assistant(at(t0, 30), "m4", [tool_use("u3", "Bash", {"command": "npm test"})], usage(1, 1, 0, 0)),
    ]
    add_session(server, tmp_path, "w_act", running=True, busy=True, transcript_records=records)

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    acts = cards_by_name(resp.json())["w_act"]["activities"]

    assert len(acts) == 3
    assert [a["started_ts"] for a in acts] == [at(t0, 10), at(t0, 20), at(t0, 30)]
    for a in acts:
        assert isinstance(a["id"], str) and a["id"]

    assert "reading" in acts[0]["text"].lower() and "runs.py" in acts[0]["text"]
    assert acts[0]["duration_s"] == pytest.approx(4.0, abs=1e-3)

    assert "editing" in acts[1]["text"].lower() and "ChatTab.tsx" in acts[1]["text"]
    assert acts[1]["duration_s"] == pytest.approx(5.0, abs=1e-3)

    assert "running Bash:" in acts[2]["text"] and "npm test" in acts[2]["text"]
    assert acts[2].get("duration_s") is None


def test_activities_include_thinking_and_peer_message(tmp_path, monkeypatch):
    """D4 / D9: activities formats thinking blocks as 'thinking' and peer sends as '→ <peer>: <kind> …'."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    t0 = utc_today_t0()

    records = [
        user_prompt(at(t0, 0), "coordinate"),
        assistant(
            at(t0, 2),
            "m1",
            [{"type": "thinking", "thinking": "checking interface", "signature": "sig"}],
            usage(1, 1, 0, 0),
        ),
        assistant(
            at(t0, 5),
            "m2",
            [tool_use("u_peer", "mcp__flotilla__tell", {"to": "manager", "text": "ready for review"})],
            usage(1, 1, 0, 0),
        ),
        tool_result(at(t0, 6), "u_peer"),
    ]
    add_session(server, tmp_path, "w_peer_act", running=True, transcript_records=records)

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    acts = cards_by_name(resp.json())["w_peer_act"]["activities"]

    texts = [a["text"] for a in acts]
    assert any("thinking" in t.lower() for t in texts), texts
    assert any("→" in t and "manager" in t for t in texts), texts


def test_card_runs_tasks_peers_and_today_utc_cost(tmp_path, monkeypatch):
    """D4 / D9: card includes session runs with state/progress, task counts + active_task, peer counts + overdue + messages, and today's UTC cost only."""
    server, client, claude_home = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    yesterday = utc_yesterday_t0()

    # Transcript has usage from yesterday AND usage from today (fixture_f = 0.001504)
    records = [
        user_prompt(yesterday, "yesterday prompt"),
        assistant(at(yesterday, 5), "y1", [text("yesterday reply")], usage(100, 200, 0, 0)),
        *fixture_f(today, "s-today"),
    ]
    bid, sid = add_session(server, tmp_path, "w_main", running=True, transcript_records=records)
    add_session(server, tmp_path, "w_other", running=True)

    # Tracked run with progress
    track_run(server, recent_ts(minutes_ago=3), "r1", bid, "migrate", tmp_path / "migrate.log", 3001)
    run_state(server, recent_ts(minutes_ago=1), "r1", "running", progress={"done": 42, "total": 100, "unit": "files"})

    # Claude task files
    tasks_dir = claude_home / "tasks" / sid
    tasks_dir.mkdir(parents=True, exist_ok=True)
    for tid, subj, st, af in [
        ("1", "plan schema", "completed", "Planning schema"),
        ("2", "build endpoint", "in_progress", "Building endpoint"),
        ("3", "write docs", "pending", "Writing docs"),
    ]:
        (tasks_dir / f"{tid}.json").write_text(
            json.dumps(
                {
                    "id": tid,
                    "subject": subj,
                    "description": subj,
                    "activeForm": af,
                    "status": st,
                    "blocks": [],
                    "blockedBy": [],
                }
            )
        )

    # Peer messages: 1 overdue incoming, 1 answered incoming, 1 open outgoing
    peer_message(server, recent_ts(minutes_ago=25), "m_done", "w_other", "w_main", "ask", "ready?")
    peer_message(server, recent_ts(minutes_ago=24), "m_ans", "w_main", "w_other", "answer", "yes", re="m_done")
    peer_message(server, recent_ts(minutes_ago=23), "m_ack", "w_other", "w_main", "ack", "got it", re="m_ans")
    peer_message(server, recent_ts(minutes_ago=20), "m_overdue", "w_other", "w_main", "ask", "need review")
    peer_message(server, recent_ts(minutes_ago=1), "m_out", "w_main", "w_other", "info", "pushed branch")

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    card = cards_by_name(resp.json())["w_main"]

    # Runs
    assert len(card["runs"]) == 1
    assert card["runs"][0]["id"] == "r1"
    assert card["runs"][0]["state"] == "running"
    assert card["runs"][0]["progress"]["done"] == 42
    assert card["runs"][0]["progress"]["total"] == 100

    # Tasks
    assert card["tasks_done"] == 1
    assert card["tasks_total"] == 3
    assert isinstance(card["active_task"], str) and "endpoint" in card["active_task"].lower()

    # Peer traffic
    assert card["peer_open_in"] == 1
    assert card["peer_open_out"] == 1
    assert card["overdue_count"] == 1
    assert len(card["peer_messages"]) <= 3
    peer_texts = {m["text"] for m in card["peer_messages"]}
    assert {"need review", "pushed branch"} <= peer_texts

    # Cost today UTC only (excludes yesterday's usage)
    assert card["cost_today_usd"] == pytest.approx(0.001504, abs=1e-6)


# ---- D5, D9, Interface: Live feed


def test_feed_merges_messages_runs_and_alerts_newest_first_bounded_at_40(tmp_path, monkeypatch):
    """D5 / D9 / Interface: feed includes peer messages, run events, and user alerts newest-first and bounded to <= 40 items."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    bid1, _ = add_session(server, tmp_path, "w1", running=True)
    add_session(server, tmp_path, "w2", running=True)

    base = utc_today_t0()
    # 41 peer messages at +1..+41
    for i in range(1, 42):
        peer_message(server, at(base, i), f"m{i}", "w1", "w2", "info", f"msg {i}")

    # Run track + stalled state at +42, +43
    track_run(server, at(base, 42), "r_feed", bid1, "ingest", tmp_path / "ingest.log", 4001)
    run_state(server, at(base, 43), "r_feed", "stalled")

    # Question alert + usage alert at +44, +45
    user_alert(server, at(base, 44), "ua_q_feed", "question", bid1, "Continue?", data={"source": "flotilla"})
    user_alert(
        server,
        at(base, 45),
        "ua_e_feed",
        "usage",
        bid1,
        "Claude five_hour limit reached: 0% left, resets 4:36am",
        data={"limit": "five_hour", "threshold": 0, "remaining": 0, "resets_at": "2026-11-19T04:36:00.000Z"},
    )

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200
    feed = resp.json()["feed"]

    assert len(feed) == 40
    epochs = [epoch(item["ts"]) for item in feed]
    assert epochs == sorted(epochs, reverse=True)

    for item in feed:
        assert {"id", "ts", "session", "kind", "text"} <= set(item)
        assert item["kind"] in {"message", "run", "question", "error"}

    kinds = {item["kind"] for item in feed}
    assert {"message", "run", "question", "error"} <= kinds


def track_feed_run(server, tmp_path: Path, session: str, timestamp: str) -> None:
    """Register the run whose state transitions will appear in the live feed."""
    track_run(server, timestamp, "r_feed", session, "backfill", tmp_path / "backfill.log", 4001)


def test_feed_reports_only_run_transitions(tmp_path, monkeypatch):
    """Overview feed D2: repeated progress reports leave the transition list unchanged."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    session, _ = add_session(server, tmp_path, "worker")
    base = "2026-11-16T11:19:00.000Z"
    track_feed_run(server, tmp_path, session, base)

    for offset, state, reason in (
        (1, "running", None),
        (2, "running", None),
        (3, "paused", "cooldown"),
        (4, "paused", "cooldown"),
        (5, "running", None),
        (6, "ended", None),
    ):
        run_state(server, at(base, offset), "r_feed", state, pause_reason=reason)

    response = client.get("/api/starred", auth=AUTH)
    assert response.status_code == 200
    assert [(item["ts"], item["kind"], item["text"]) for item in response.json()["feed"]] == [
        (at(base, 6), "run", "backfill ended"),
        (at(base, 5), "run", "backfill resumed"),
        (at(base, 3), "run", "backfill paused: cooldown"),
        (base, "run", "started backfill"),
    ]


def test_feed_ignores_pause_alert_when_run_remains_running(tmp_path, monkeypatch):
    """Overview feed D2: conflicting pause notification text does not create a transition."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    session, _ = add_session(server, tmp_path, "worker")
    base = "2026-11-16T11:19:00.000Z"
    track_feed_run(server, tmp_path, session, base)

    for offset in (1, 121):
        run_state(server, at(base, offset), "r_feed", "running", pause_reason=None)
        user_alert(
            server,
            at(base, offset + 1),
            f"ua_feed_{offset}",
            "run",
            session,
            "backfill paused: cooldown",
            data={"run_id": "r_feed", "state": "paused"},
        )

    response = client.get("/api/starred", auth=AUTH)
    assert response.status_code == 200
    assert [(item["ts"], item["kind"], item["text"]) for item in response.json()["feed"]] == [
        (base, "run", "started backfill"),
    ]


# ---- D9 / D10: Real flotilla serve smoke check


@needs_screen
def test_starred_live_serve_http_smoke(flotilla):
    """D9 / D10: real flotilla serve answers 401 without auth and 200 on GET /api/starred with live sessions."""
    flotilla.start_server()
    n = flotilla.name()
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    flotilla.wait_session(n, {"running": True, "status": "idle"})

    assert flotilla.http("/api/starred", auth=False)[0] == 401
    data = flotilla.get_json("/api/starred")
    assert set(data) == {"summary", "cards", "feed", "settings"}
    assert n in cards_by_name(data)


# ---- D8: Compact layout & card contract


def test_compact_css_grid_and_panel_ui_docs_contract():
    """D8: styles.css defines .flotilla-starred-grid--compact multi-column grid (minmax 230px, 8px gap) and panel-ui.md documents .flotilla-starred-* under Local classes."""
    css = (REPO / "frontend" / "src" / "styles.css").read_text(encoding="utf-8")
    match = re.search(r"\.flotilla-starred-grid--compact\s*\{([^}]*)\}", css, re.DOTALL)
    assert match is not None, ".flotilla-starred-grid--compact rule missing in styles.css"
    rule = match.group(1)
    assert re.search(r"grid-template-columns\s*:\s*repeat\(\s*auto-fill\s*,\s*minmax\(\s*230px\s*,\s*1fr\s*\)\s*\)", rule), rule
    assert re.search(r"gap\s*:\s*8px\b", rule), rule

    panel_doc = (REPO / "frontend" / "docs" / "panel-ui.md").read_text(encoding="utf-8")
    local_idx = panel_doc.find("## Local classes")
    assert local_idx != -1, "## Local classes section missing in panel-ui.md"
    local_section = panel_doc[local_idx:]
    assert ".flotilla-starred-" in local_section, "panel-ui.md Local classes must document .flotilla-starred-* classes"


@needs_node
def test_compact_card_renders_essentials_without_reply_health_or_peers():
    """D8: omit reply, health and peer details only in compact cards."""
    cards = _render_starred_layouts()
    assert "p1" in cards["compactHtml"]
    for marker in ("recent reply", "peer message", "flotilla-starred-health", "flotilla-starred-model"):
        assert marker in cards["cardsHtml"], cards["cardsHtml"]
        assert marker not in cards["compactHtml"], cards["compactHtml"]


# ---- D8 & D15 (session-agents): child grouping, cost rollup, orphan fallback, and StarredCard child strip


def test_d8_d15_starred_omits_children_rolls_cost_and_keeps_orphan(tmp_path, monkeypatch):
    """D8/D15: GET /api/starred omits child sessions whose parent is present, attaches compact children array on parent card, rolls child cost_today_usd into parent and summary, and keeps orphan children as top-level cards."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()

    p_bid, _ = add_session(
        server,
        tmp_path,
        "parent1",
        running=True,
        transcript_records=[
            user_prompt(today, "parent"),
            assistant(at(today, 2), "m-p", [text("parent reply")], usage(2, 3, 0, 0)),
        ],
    )
    c1_bid, _ = add_session(
        server,
        tmp_path,
        "child1",
        running=True,
        busy=True,
        transcript_records=fixture_f(today, "s-child"),
    )
    # Mark child1 as child of parent1 via session_new field (and event log for replay)
    server.log.board["sessions"]["child1"]["parent"] = p_bid
    server.log.board["sessions"]["child1"]["title"] = "Auth research"
    server.log.board["sessions"]["child1"]["isolated"] = True
    # Unresolved question alert on child1 -> needs_user=True
    user_alert(
        server,
        recent_ts(minutes_ago=1),
        "ua_child",
        "question",
        c1_bid,
        "Proceed?",
        data={"source": "flotilla", "options": ["yes"], "multi": False},
    )

    # Orphan child whose parent id is absent from board["sessions"] -> stays top-level card
    add_session(server, tmp_path, "orphan_c", running=True)
    server.log.board["sessions"]["orphan_c"]["parent"] = "missing-parent-id"
    server.log.board["sessions"]["orphan_c"]["title"] = "Orphan"

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    cards = cards_by_name(body)

    assert "child1" not in cards
    assert "parent1" in cards
    assert "orphan_c" in cards

    p_card = cards["parent1"]
    assert len(p_card.get("children") or []) == 1, p_card
    ch = p_card["children"][0]
    assert set(ch) >= {"name", "title", "driver", "model", "status", "needs_user", "isolated", "cost_today_usd"}
    assert ch["name"] == "child1"
    assert ch["title"] == "Auth research"
    assert ch["isolated"] is True
    assert ch["needs_user"] is True
    assert ch["cost_today_usd"] == pytest.approx(0.001504, abs=1e-6)

    # Parent cost_today_usd and summary.cost_today_usd roll up child cost (0.000068 + 0.001504 = 0.001572)
    assert p_card["cost_today_usd"] == pytest.approx(0.001572, abs=1e-6)
    assert body["summary"]["cost_today_usd"] == pytest.approx(0.001572, abs=1e-6)


def _render_starred_layouts():
    """Render the same populated card in each supported layout."""
    from test_switch_recovery import _run_frontend_node

    script = r"""
antdStub.theme = {
  useToken: () => ({
    token: {
      colorPrimary: "#1677ff",
      colorError: "#ff4d4f",
      colorWarning: "#faad14",
      colorTextSecondary: "#8c8c8c",
      colorBorder: "#d9d9d9",
      colorBgContainer: "#ffffff",
    },
  }),
};
const cardPath = path.join(FRONTEND, "src", "entities", "starred", "StarredCard.tsx");
const { StarredCard } = loadModule(cardPath);

const settings = {
  last_reply: true, activity: true, runs: true, tasks: true,
  pending: true, peer_traffic: true, health: true, live_feed: true, summary: true,
  model: true,
};
const card = {
  id: "id-p1",
  name: "p1",
  driver: "claude",
  model: "claude-opus-4-6",
  status: "idle",
  status_since: null,
  attention: [],
  flotilla_code: null,
  needs_user: false,
  error: null,
  activities: [],
  last_reply: "recent reply",
  last_reply_ts: null,
  runs: [],
  tasks_done: 0,
  tasks_total: 0,
  active_task: null,
  subagents: [],
  background_tasks: [],
  open_questions: [],
  peer_open_in: 0,
  peer_open_out: 0,
  peer_messages: [{id:"m1", direction:"in", peer:"p2", kind:"ask", text:"peer message", ts:"2026-11-22T00:00:00.000Z"}],
  context: null,
  cost_today_usd: 0.25,
  capabilities: {},
  children: [
    {
      name: "p1-auth",
      title: "Auth research",
      driver: "antigravity",
      model: "gemini-2.5-pro",
      status: "waiting",
      needs_user: true,
      isolated: true,
      cost_today_usd: 0.1,
    },
  ],
  seq: 1,
};

function render(layout, density) {
  resetHooks();
  resetCaptured();
  const props = { card, settings, layout, density, unread: 0, onOpen: () => {} };
  return ReactDOMServer.renderToStaticMarkup(realReact.createElement(StarredCard, props));
}

console.log(JSON.stringify({
  rowsHtml: render("rows", "comfortable"),
  compactHtml: render("cards", "compact"),
  cardsHtml: render("cards", "comfortable"),
}));
"""
    return _run_frontend_node(script, {})


@needs_node
def test_d15_starred_card_renders_child_strip_and_attention_across_all_layouts():
    """D15: StarredCard.tsx flags needs_user / child attention callout in buildCallouts and renders the child strip across rows, isCompactCard, and default cards layouts."""
    got = _render_starred_layouts()
    for layout_name in ("rowsHtml", "compactHtml", "cardsHtml"):
        html = got[layout_name]
        assert "Auth research" in html, (layout_name, html)
    # Child attention callout appears in cardsHtml (buildCallouts)
    assert "Auth research" in got["cardsHtml"] and (
        "needs attention" in got["cardsHtml"].lower() or "waiting" in got["cardsHtml"].lower()
    ), got["cardsHtml"]
