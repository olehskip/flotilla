"""Tests for specs/telegram-topics-and-tidy-delete.md (D1-D20):
dedicated Telegram `Agent alerts` topic, tidy deletion of closed input-requiring cards and best-effort user replies,
permanent refusal fallback edits, transient delete retries, secret_cards isolation, Hypothesis properties, and docs.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from _server_fixtures import (
    TG_WAIT,
    NativeStores,
    board_link,
    delivered_id,
    make_server,
    processed,
    start_linked,
    start_tg,
    tg,  # noqa: F401
    wait_sent,
)
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import post
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import mcp_session
from telegram_fixtures import ALICE, CHAT, TOKEN, TOPICS, FakeTelegram, buttons
from test_telegram import (
    OTHER_PROMPT,
    REPLY_HINT,
    deletes_for,
    edited_to,
    find_kinds,
    press_other,
    question_message,
    reply_text,
    saved_card,
    start_with_topics,
    tg_quiet,
    wait_deleted,
)

from flotilla.coordination import alerts, questions
from flotilla.coordination.alert_types import ALERT_SPECS, alert_metadata
from flotilla.safety import secret_requests
from flotilla.safety import telegram as tg_mod
from flotilla.safety.telegram import (
    DELETE_RETRIES,
    TELEGRAM_MAX_CHARS,
    TEXT_CHARS,
    Telegram,
)

MONITORING_KINDS = (
    "long_tool",
    "usage",
    "session_error",
    "provider_incident",
    "run",
    "resource",
    "oom_kill",
    "new_message",
    "guardrail",
    "telegram_intruder",
    "messages",
    "bug_report",
)

D3_DELIVERED_MONITORING_KINDS = (
    "usage",
    "long_tool",
    "oom_kill",
    "resource",
    "session_error",
    "run",
    "new_message",
    "guardrail",
    "telegram_intruder",
    "messages",
)

LINKED_ALICE = {"chat_id": CHAT, "user_id": ALICE, "name": "Alice", "username": "alice"}


# ---- In-process helpers


def _ts(sec: int) -> str:
    return f"2026-12-28T10:{sec // 60:02d}:{sec % 60:02d}.000Z"


@contextmanager
def _inproc_telegram(
    *,
    topics: dict[str, int] | None = None,
    fast_backoff: float | None = 0.005,
    send_seconds: float | None = 0.0,
    seed_json: dict | None = None,
):
    """Build an isolated in-process Server + Telegram + FakeTelegram without mocking Telegram internals."""
    fake = FakeTelegram()
    saved_env = {
        k: tg_mod.os.environ.get(k)
        for k in (
            "FLOTILLA_TELEGRAM_TOKEN",
            "FLOTILLA_TELEGRAM_CHAT_ID",
            "FLOTILLA_TELEGRAM_API",
        )
    }
    saved_send = tg_mod.SEND_SECONDS
    saved_backoff = tg_mod.BACKOFF_FIRST_SECONDS
    tg_mod.os.environ["FLOTILLA_TELEGRAM_TOKEN"] = TOKEN
    tg_mod.os.environ["FLOTILLA_TELEGRAM_CHAT_ID"] = str(CHAT)
    tg_mod.os.environ["FLOTILLA_TELEGRAM_API"] = fake.url
    if send_seconds is not None:
        tg_mod.SEND_SECONDS = send_seconds
    if fast_backoff is not None:
        tg_mod.BACKOFF_FIRST_SECONDS = fast_backoff
    try:
        with tempfile.TemporaryDirectory(prefix="tg-tidy-") as td:
            base = Path(td)
            stores = NativeStores.under(base)
            server = make_server(stores, base)
            if seed_json is not None:
                path = server.config.state / "telegram.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(seed_json))
                path.chmod(0o600)
            telegram = Telegram(server)
            if seed_json is None:
                telegram.state["linked"] = dict(LINKED_ALICE)
                telegram.state["topics"] = (
                    dict(topics) if topics is not None else dict(TOPICS)
                )
            server.telegram = telegram
            try:
                yield server, telegram, fake
            finally:
                server.log.db.close()
    finally:
        for k, v in saved_env.items():
            if v is None:
                tg_mod.os.environ.pop(k, None)
            else:
                tg_mod.os.environ[k] = v
        tg_mod.SEND_SECONDS = saved_send
        tg_mod.BACKOFF_FIRST_SECONDS = saved_backoff
        fake.close()


def _seed_session(
    server, name: str = "w1", *, sid: str | None = None, role: str = "worker"
) -> str:
    """Seed one running SDK session in an in-process Server and return its stable ID."""
    stable = sid or f"sid-{name}"
    conv = f"conv-{name}"
    d = server.config.home / "work" / name
    d.mkdir(parents=True, exist_ok=True)
    server.log.append(
        {
            "type": "session_new",
            "id": stable,
            "name": name,
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "role": role,
            "screen": f"flotilla_{name}",
            "dir": str(d),
            "session_id": conv,
            "ts": _ts(1),
        }
    )
    server.log.append(
        {
            "type": "session_state",
            "name": name,
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": conv,
            "cwd": str(d),
            "ts": _ts(2),
        }
    )
    return stable


@contextmanager
def _dispatch_events(server, telegram):
    """Notify Telegram once for each event appended during the action, in log order."""
    start = len(server.log.events)
    yield
    for event in server.log.events[start:]:
        telegram.notify(event)


async def _drain_queue(telegram: Telegram, *, timeout: float = 10.0) -> None:
    """Run telegram.send_queue() on the caller's event loop until the queue is empty."""
    task = asyncio.create_task(telegram.send_queue())
    try:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not telegram.queue:
                await asyncio.sleep(0.015)
                if not telegram.queue:
                    break
            await asyncio.sleep(0.005)
        assert not telegram.queue, (
            f"telegram.queue did not drain: {list(telegram.queue)}"
        )
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _session_start_data(rid: str, name: str, summary: str) -> dict:
    """Build a complete session_start user_alert data payload matching manager_actions."""
    return {
        "request_id": rid,
        "status": "pending_approval",
        "manager": "mgr",
        "name": name,
        "driver": "claude",
        "model": None,
        "effort": None,
        "dir": None,
        "repo": None,
        "base": None,
        "summary": summary,
        "speaks_to": [],
        "workspace": None,
        "prompt_preview": None,
    }


def _make_event_for_kind(server, kind: str, sid: str, idx: int) -> dict:
    """Build and append a valid event for any alert kind in ALERT_SPECS."""
    aid = f"ua-{kind}-{idx}"
    if kind == "messages":
        ev = {
            "type": "message",
            "id": f"m{idx}",
            "from": "w1",
            "to": "w2",
            "kind": "info",
            "text": f"peer message {idx}",
            "card": None,
            "re": None,
            "via": "flotilla",
            "ts": _ts(10 + idx),
        }
        server.log.append(ev)
        return ev
    if kind == "question":
        qid = f"q{idx}"
        server.log.append(
            {
                "type": "user_question",
                "id": qid,
                "session": sid,
                "question": f"Ask user {idx}?",
                "options": ["Yes", "No"],
                "multi": False,
                "ts": _ts(10 + idx),
            }
        )
        ev = {
            "type": "user_alert",
            "id": aid,
            "kind": "question",
            "session": sid,
            "text": f"Ask user {idx}?",
            "data": {
                "source": "flotilla",
                "question_id": qid,
                "question": f"Ask user {idx}?",
                "options": ["Yes", "No"],
            },
            "ts": _ts(10 + idx),
        }
        server.log.append(ev)
        return ev
    if kind == "secret_request":
        rid = f"sr{idx}"
        server.log.append(
            {
                "type": "secret_request",
                "id": rid,
                "session": sid,
                "name": f"key_{idx}",
                "label": f"Secret {idx}",
                "description": None,
                "env_var": f"KEY_{idx}",
                "target_file": None,
                "ts": _ts(10 + idx),
            }
        )
        ev = {
            "type": "user_alert",
            "id": aid,
            "kind": "secret_request",
            "session": sid,
            "text": f"Secret {idx}",
            "data": {
                "secret_request_id": rid,
                "name": f"key_{idx}",
                "label": f"Secret {idx}",
                "env_var": f"KEY_{idx}",
            },
            "ts": _ts(10 + idx),
        }
        server.log.append(ev)
        return ev
    if kind in ("session_start", "peer_graph", "session_control"):
        rid = f"ma-{kind}-{idx}"
        if kind == "session_start":
            mgr_data = _session_start_data(rid, f"worker-{idx}", f"Test worker {idx}")
        elif kind == "peer_graph":
            mgr_data = {
                "request_id": rid,
                "status": "pending_approval",
                "manager": "mgr",
                "action": "add",
                "a": "w1",
                "b": "w2",
            }
        else:
            mgr_data = {
                "request_id": rid,
                "status": "pending_approval",
                "manager": "mgr",
                "tool": "set_session_summary",
                "name": "w1",
            }
        server.log.append(
            {
                "type": "manager_action_requested",
                "id": rid,
                "alert_id": aid,
                "kind": kind,
                "manager": sid,
                "manager_name": "mgr",
                "input": {"name": f"worker-{idx}"},
                "ts": _ts(10 + idx),
            }
        )
        ev = {
            "type": "user_alert",
            "id": aid,
            "kind": kind,
            "session": sid,
            "text": f"Manager approval {kind} {idx}",
            "data": mgr_data,
            "ts": _ts(10 + idx),
        }
        server.log.append(ev)
        return ev
    if kind == "provider_incident":
        inc_id = f"inc-{idx}"
        server.log.append(
            {
                "type": "provider_incident_opened",
                "id": inc_id,
                "alert_id": aid,
                "scope": "primary",
                "members": {sid: "claude"},
                "cause": "account_hold",
                "window": None,
                "resets_at": None,
                "ts": _ts(10 + idx),
            }
        )
        ev = {
            "type": "user_alert",
            "id": aid,
            "kind": "provider_incident",
            "session": None,
            "text": f"Provider incident {idx}",
            "data": {
                "incident_id": inc_id,
                "scope": "primary",
                "cause": "account_hold",
            },
            "ts": _ts(10 + idx),
        }
        server.log.append(ev)
        return ev
    data: dict = {}
    if kind == "run":
        data = {
            "run_id": f"r{idx}",
            "name": f"job-{idx}",
            "status": "exited",
            "telegram_eligible": True,
        }
    elif kind == "oom_kill":
        data = {
            "oom_id": f"ok{idx}",
            "pid": 1000 + idx,
            "comm": "python3",
            "host": None,
        }
    elif kind == "resource":
        data = {"level": "warning"}
    elif kind == "guardrail":
        data = {"mode": "observe", "rule": "destructive_command", "tool": "Bash"}
    elif kind == "new_message":
        data = {"message_id": f"nm{idx}", "from": "w1", "to": "w2"}
    elif kind == "bug_report":
        data = {"bug_id": f"b{idx}", "title": f"Bug {idx}"}
    elif kind == "usage":
        data = {"window": "five_hour", "utilization": 0.95}
    elif kind == "long_tool":
        data = {"tool": "Bash", "elapsed": 700}
    elif kind == "session_error":
        data = {"error_ts": _ts(10 + idx)}
    elif kind == "telegram_intruder":
        data = {"user_id": 9000 + idx, "username": f"bad{idx}", "chat_type": "private"}
    ev = {
        "type": "user_alert",
        "id": aid,
        "kind": kind,
        "session": None if kind == "telegram_intruder" else sid,
        "text": f"Notice for {kind} #{idx}",
        "data": data,
        "ts": _ts(10 + idx),
    }
    server.log.append(ev)
    return ev


def _load_tg_json(server) -> dict:
    return json.loads((server.config.state / "telegram.json").read_text())


def _reply_markup_of(call: dict) -> dict | None:
    rm = call["params"].get("reply_markup")
    return json.loads(rm) if isinstance(rm, str) else rm


# =============================================================================
# D1: Alert registry and metadata routing
# =============================================================================


def test_d1_alert_registry_metadata_and_delete_retries():
    """D1: ALERT_SPECS and alert_metadata() route agent_alert to 'Agent alerts', all 12 monitoring kinds to 'Alerts',
    question/secret_request to 'Questions' (question empty_topic 'Approvals'), and manager approvals to 'Approvals'."""
    assert DELETE_RETRIES == 3

    meta = alert_metadata()
    assert ALERT_SPECS["agent_alert"].telegram_topic == "Agent alerts"
    assert meta["agent_alert"]["telegram_topic"] == "Agent alerts"

    for kind in MONITORING_KINDS:
        assert ALERT_SPECS[kind].telegram_topic == "Alerts", kind
        assert meta[kind]["telegram_topic"] == "Alerts", kind

    assert ALERT_SPECS["question"].telegram_topic == "Questions"
    assert ALERT_SPECS["question"].empty_topic == "Approvals"
    assert meta["question"]["telegram_topic"] == "Questions"
    assert meta["question"]["empty_topic"] == "Approvals"

    assert ALERT_SPECS["secret_request"].telegram_topic == "Questions"
    assert meta["secret_request"]["telegram_topic"] == "Questions"

    for kind in ("session_start", "peer_graph", "session_control"):
        assert ALERT_SPECS[kind].telegram_topic == "Approvals", kind
        assert meta[kind]["telegram_topic"] == "Approvals", kind


# =============================================================================
# D2: Agent alerts topic creation, delivery, persistence, and settings
# =============================================================================


@needs_screen
def test_d2_agent_alerts_topic_lazy_creation_persistence_restart_and_controls(tg):
    """D2: Existing install with Questions/Approvals/Alerts lazily creates 'Agent alerts' (505) on first alert_user,
    persists alongside untouched topics (mode 0600), reuses 505 across restart with zero extra createForumTopic calls,
    respects kinds.agent_alert=false and /mute, and lists in /alerts until seen."""
    preexisting = {"Questions": 101, "Approvals": 202, "Alerts": 303}
    start_with_topics(tg, preexisting)
    fake = tg.telegram

    assert find_kinds(tg.get_json("/api/telegram"))["agent_alert"] is True

    _, _, client = mcp_session(tg, "w1")
    before = len(fake.sent(CHAT))
    ua = client.call("alert_user", text="Build ready")["id"]
    [msg1] = wait_sent(fake, lambda t: "Build ready" in t, after=before)
    assert msg1["params"]["chat_id"] in (CHAT, str(CHAT))
    assert msg1["params"]["message_thread_id"] == 505
    assert (
        msg1["params"]["text"]
        == f"[agent_alert] w1\nBuild ready\n{board_link(tg, 'w1')}"
    )
    assert "reply_markup" not in msg1["params"]
    assert "disable_notification" not in msg1["params"]

    assert [
        (c["params"]["chat_id"], c["params"]["name"])
        for c in fake.of("createForumTopic")
    ] == [(CHAT, "Agent alerts")]
    tg_path = tg.state / "telegram.json"
    assert stat.S_IMODE(tg_path.stat().st_mode) == 0o600
    assert json.loads(tg_path.read_text())["topics"] == {
        "Questions": 101,
        "Approvals": 202,
        "Alerts": 303,
        "Agent alerts": 505,
    }

    # Appears in /alerts until marked seen
    assert "w1" in reply_text(tg, "/alerts")
    assert tg.post_json(f"/api/user-alerts/{ua}/seen", {})[0] == 200
    assert "w1" not in reply_text(tg, "/alerts")

    # Restart serve -> second alert_user reuses thread 505 with zero additional createForumTopic calls
    tg.stop_server()
    start_tg(tg)
    _, _, client2 = mcp_session(tg, "w2")
    before2 = len(fake.sent(CHAT))
    client2.call("alert_user", text="Second build ready")
    [msg2] = wait_sent(fake, lambda t: "Second build ready" in t, after=before2)
    assert msg2["params"]["message_thread_id"] == 505
    assert len(fake.of("createForumTopic")) == 1

    # Disabling kinds.agent_alert suppresses delivery
    assert post(tg, "/api/telegram", {"kinds": {"agent_alert": False}})[0] == 200
    before3 = len(fake.sent(CHAT))
    client2.call("alert_user", text="Disabled alert")
    tg_quiet()
    assert not any(
        "Disabled alert" in c["params"].get("text", "")
        for c in fake.sent(CHAT)[before3:]
    )

    # Re-enable and mute -> /mute also suppresses delivery
    assert post(tg, "/api/telegram", {"kinds": {"agent_alert": True}})[0] == 200
    processed(fake, fake.message(CHAT, "/mute 1h"))
    before4 = len(fake.sent(CHAT))
    client2.call("alert_user", text="Muted alert")
    tg_quiet()
    assert not any(
        "Muted alert" in c["params"].get("text", "") for c in fake.sent(CHAT)[before4:]
    )


# =============================================================================
# D3: Flotilla monitoring alerts stay in Alerts
# =============================================================================


def test_d3_monitoring_alerts_stay_in_alerts_topic():
    """D3: Raising all Flotilla monitoring alerts delivers every sendMessage to TOPICS['Alerts'] (303), never to
    TOPICS['Agent alerts'] (505)."""
    with _inproc_telegram() as (server, telegram, fake):
        sid = _seed_session(server, "w1")
        _seed_session(server, "w2")
        for kind in D3_DELIVERED_MONITORING_KINDS:
            telegram.state["kinds"][kind] = True

        for idx, kind in enumerate(D3_DELIVERED_MONITORING_KINDS, start=1):
            ev = _make_event_for_kind(server, kind, sid, idx)
            telegram.notify(ev)

        asyncio.run(_drain_queue(telegram))

        assert len(fake.delivered) == len(D3_DELIVERED_MONITORING_KINDS), [
            p["text"] for p, _ in fake.delivered
        ]
        for params, _ in fake.delivered:
            assert params["chat_id"] == CHAT
            assert params["message_thread_id"] == TOPICS["Alerts"]
            assert params["message_thread_id"] != TOPICS["Agent alerts"]


# =============================================================================
# D4: Agent alerts topic error handling and recovery
# =============================================================================


@pytest.mark.parametrize(
    "error_desc",
    [
        "Bad Request: message thread not found",
        "Bad Request: topic not found",
        "Bad Request: topic deleted",
    ],
)
def test_d4_missing_agent_alerts_topic_recreates_only_agent_alerts_and_delivers_in_order(
    error_desc,
):
    """D4: Missing-topic 400 on 'Agent alerts' deletes only topics['Agent alerts'], recreates it once, persists the
    replacement ID, and delivers queued agent_alert messages in order on the new thread."""
    with _inproc_telegram(topics=TOPICS) as (server, telegram, fake):
        sid = _seed_session(server, "w1")
        fake.topic_script["Agent alerts"] = [606]
        fake.send_errors.append((400, error_desc))

        for label in ("first", "second"):
            ev = {
                "type": "user_alert",
                "id": f"ua-{label}",
                "kind": "agent_alert",
                "session": sid,
                "text": f"order {label}",
                "data": {},
                "ts": _ts(10),
            }
            server.log.append(ev)
            telegram.notify(ev)

        asyncio.run(_drain_queue(telegram))

        assert [
            (c["params"]["chat_id"], c["params"]["name"])
            for c in fake.of("createForumTopic")
        ] == [(CHAT, "Agent alerts")]
        saved_topics = _load_tg_json(server)["topics"]
        assert saved_topics == {
            "Questions": 101,
            "Approvals": 202,
            "Alerts": 303,
            "Agent alerts": 606,
        }
        assert [
            (p["message_thread_id"], p["text"].splitlines()[1])
            for p, _ in fake.delivered
        ] == [(606, "order first"), (606, "order second")]


def test_d4_create_topic_400_drops_agent_alert_and_non_missing_errors_keep_topic():
    """D4: createForumTopic 400 drops agent_alert without falling back to General or Alerts; non-missing 400 and 500
    do not recreate 'Agent alerts'."""
    with _inproc_telegram(
        topics={"Questions": 101, "Approvals": 202, "Alerts": 303}
    ) as (server, telegram, fake):
        sid = _seed_session(server, "w1")
        fake.topic_script["Agent alerts"] = ["Bad Request: not enough rights"] * 5
        ev = {
            "type": "user_alert",
            "id": "ua-norights",
            "kind": "agent_alert",
            "session": sid,
            "text": "Should drop",
            "data": {},
            "ts": _ts(10),
        }
        server.log.append(ev)
        telegram.notify(ev)
        asyncio.run(_drain_queue(telegram))

        assert fake.of("createForumTopic")
        assert fake.sent(CHAT) == []
        assert "Agent alerts" not in telegram.state["topics"]

    with _inproc_telegram(topics=TOPICS) as (server, telegram, fake):
        sid = _seed_session(server, "w1")
        fake.send_errors.append((500, "Internal Server Error"))
        fake.send_errors.append((400, "Bad Request: can't parse entities"))
        for idx, text in enumerate(("retry-500", "drop-400", "keep-505"), start=1):
            ev = {
                "type": "user_alert",
                "id": f"ua-err-{idx}",
                "kind": "agent_alert",
                "session": sid,
                "text": text,
                "data": {},
                "ts": _ts(10 + idx),
            }
            server.log.append(ev)
            telegram.notify(ev)
        asyncio.run(_drain_queue(telegram))

        assert fake.of("createForumTopic") == []
        assert telegram.state["topics"]["Agent alerts"] == 505
        assert [
            (c["params"]["message_thread_id"], c["params"]["text"].splitlines()[1])
            for c in fake.sent(CHAT)
        ] == [
            (505, "retry-500"),
            (505, "retry-500"),
            (505, "drop-400"),
            (505, "keep-505"),
        ]


# =============================================================================
# D5: ask_user cards deleted on close from any channel (incl. manager answer)
# =============================================================================


def test_d5_ask_user_manager_answer_deletes_original_and_copy_and_marks_cleaned():
    """D5: Closing an ask_user card (plus a /questions duplicate copy) via questions.complete_manager_answer calls
    deleteMessage once for each copy with zero editMessageText calls and marks both cleaned=True."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            w_sid = _seed_session(server, "w1", sid="sid-w1")
            m_sid = _seed_session(server, "mgr", sid="sid-mgr", role="manager")
            server.log.append(
                {
                    "type": "user_question",
                    "id": "q1",
                    "session": w_sid,
                    "question": "Which queue?",
                    "options": ["Fast", "Slow"],
                    "multi": False,
                    "ts": _ts(5),
                }
            )
            alert_ev = {
                "type": "user_alert",
                "id": "ua1",
                "kind": "question",
                "session": w_sid,
                "text": "Which queue?",
                "data": {
                    "source": "flotilla",
                    "question_id": "q1",
                    "question": "Which queue?",
                    "options": ["Fast", "Slow"],
                },
                "ts": _ts(5),
            }
            server.log.append(alert_ev)
            telegram.notify(alert_ev)
            await _drain_queue(telegram)
            mid1 = fake.delivered[0][1]

            mid2 = mid1 + 10
            telegram.state["questions"][str(mid2)] = dict(
                telegram.state["questions"][str(mid1)]
            )

            with _dispatch_events(server, telegram):
                questions.complete_manager_answer(server, "q1", m_sid, "mgr", "Fast", "m10")
            await _drain_queue(telegram)

            assert deletes_for(fake, mid1) == [{"chat_id": CHAT, "message_id": mid1}]
            assert deletes_for(fake, mid2) == [{"chat_id": CHAT, "message_id": mid2}]
            assert edited_to(fake, mid1) == edited_to(fake, mid2) == []
            saved = _load_tg_json(server)["questions"]
            assert saved[str(mid1)].get("cleaned") is True
            assert saved[str(mid2)].get("cleaned") is True

    asyncio.run(scenario())


# =============================================================================
# D6: Driver permission cards (plus /questions copy) deleted on close
# =============================================================================


@pytest.mark.parametrize("close_mode", ["telegram", "board", "manager", "cancelled"])
def test_d6_driver_permission_card_and_copy_deleted_on_close(close_mode):
    """D6: Driver permission card in Approvals plus a /questions duplicate copy are both deleted via deleteMessage with
    zero editMessageText calls when closed via Telegram, board, manager, or cancellation."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            w_sid = _seed_session(server, "w1", sid="sid-w1")
            m_sid = _seed_session(server, "mgr", sid="sid-mgr", role="manager")
            q_ev = {
                "id": "perm-1",
                "kind": "permission",
                "tool": "Bash",
                "tool_use_id": "tu-1",
                "questions": [
                    {
                        "question": "Allow Bash: ls?",
                        "header": "Permission",
                        "multiSelect": False,
                        "allowOther": False,
                        "options": [
                            {
                                "label": "Allow",
                                "optionId": "allow",
                                "kind": "allow_once",
                            },
                            {
                                "label": "Deny",
                                "optionId": "deny",
                                "kind": "reject_once",
                            },
                        ],
                    }
                ],
            }
            alert = alerts.ensure_driver_question_alert(server, w_sid, q_ev)
            assert alert is not None
            alert_ev = next(
                e for e in reversed(server.log.events) if e.get("id") == alert["id"]
            )
            telegram.notify(alert_ev)
            await _drain_queue(telegram)
            mid1 = fake.delivered[0][1]
            assert fake.delivered[0][0]["message_thread_id"] == TOPICS["Approvals"]

            mid2 = mid1 + 10
            telegram.state["questions"][str(mid2)] = dict(
                telegram.state["questions"][str(mid1)]
            )

            kwargs: dict = {"reason": "answered", "answer": "Allow"}
            if close_mode == "telegram":
                kwargs["telegram_message"] = {"chat_id": CHAT, "message_id": mid1}
            elif close_mode == "manager":
                kwargs.update(
                    answered_via="manager",
                    answered_by=m_sid,
                    answered_by_name="mgr",
                    decision_kind="allow_once",
                )
            elif close_mode == "cancelled":
                kwargs = {"reason": "cancelled"}

            with _dispatch_events(server, telegram):
                alerts.resolve_driver_question_alert(server, w_sid, "perm-1", **kwargs)
            await _drain_queue(telegram)

            assert deletes_for(fake, mid1) == [{"chat_id": CHAT, "message_id": mid1}]
            assert deletes_for(fake, mid2) == [{"chat_id": CHAT, "message_id": mid2}]
            assert edited_to(fake, mid1) == edited_to(fake, mid2) == []

    asyncio.run(scenario())


# =============================================================================
# D7: Driver structured question cards deleted across all shapes & copies
# =============================================================================


@pytest.mark.parametrize(
    "shape,questions_payload,close_reason",
    [
        (
            "options_answered",
            [
                {
                    "question": "Pick env?",
                    "options": [{"label": "Dev"}, {"label": "Prod"}],
                    "allowOther": False,
                }
            ],
            "answered",
        ),
        (
            "allow_other_cancelled",
            [
                {
                    "question": "Pick branch?",
                    "options": [{"label": "main"}],
                    "allowOther": True,
                }
            ],
            "cancelled",
        ),
        (
            "empty_options_answered",
            [{"question": "Commit note?", "options": [], "allowOther": False}],
            "answered",
        ),
        (
            "secret_answered",
            [{"question": "API token?", "options": [], "isSecret": True}],
            "answered",
        ),
        (
            "multi_board_cancelled",
            [
                {"question": "Env?", "options": [{"label": "Dev"}]},
                {"question": "Region?", "options": []},
            ],
            "cancelled",
        ),
    ],
)
def test_d7_driver_structured_question_shapes_and_copies_deleted(
    shape, questions_payload, close_reason
):
    """D7: Every driver structured question shape (options, allowOther, empty options, isSecret, multi-question) and its
    /questions duplicate copy are deleted via deleteMessage with zero editMessageText calls."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            w_sid = _seed_session(server, "w1", sid="sid-w1")
            q_ev = {
                "id": f"dq-{shape}",
                "kind": "question",
                "tool": "requestUserInput",
                "tool_use_id": f"tu-{shape}",
                "questions": questions_payload,
            }
            alert = alerts.ensure_driver_question_alert(server, w_sid, q_ev)
            assert alert is not None
            alert_ev = next(
                e for e in reversed(server.log.events) if e.get("id") == alert["id"]
            )
            telegram.notify(alert_ev)
            await _drain_queue(telegram)
            mid1 = fake.delivered[0][1]
            assert fake.delivered[0][0]["message_thread_id"] == TOPICS["Questions"]

            mid2 = mid1 + 10
            telegram.state["questions"][str(mid2)] = dict(
                telegram.state["questions"][str(mid1)]
            )

            with _dispatch_events(server, telegram):
                if close_reason == "cancelled":
                    alerts.resolve_driver_question_alert(
                        server, w_sid, q_ev["id"], reason="cancelled"
                    )
                else:
                    ans = None if shape == "secret_answered" else "Dev"
                    alerts.resolve_driver_question_alert(
                        server, w_sid, q_ev["id"], reason="answered", answer=ans
                    )
            await _drain_queue(telegram)

            assert deletes_for(fake, mid1) == [{"chat_id": CHAT, "message_id": mid1}]
            assert deletes_for(fake, mid2) == [{"chat_id": CHAT, "message_id": mid2}]
            assert edited_to(fake, mid1) == edited_to(fake, mid2) == []

    asyncio.run(scenario())


# =============================================================================
# D8: Multi-step ask_tool restart reconciliation of uncleaned step 1/2
# =============================================================================


def test_d8_ask_tool_multistep_copy_and_restart_reconciles_uncleaned_step1():
    """D8: If serve restarts after step 1/2 of a 2-question ask_tool was answered (with step 1/2 and its /questions copy
    still uncleaned while step 2/2 is open), restart reconciliation still deletes step 1/2 cards; answering step 2/2 on
    the board deletes step 2/2 and clears ask_tool_answers."""
    two_qs = [
        {
            "question": "Step 1?",
            "header": "S1",
            "multiSelect": False,
            "options": [{"label": "A"}, {"label": "B"}],
        },
        {
            "question": "Step 2?",
            "header": "S2",
            "multiSelect": False,
            "options": [{"label": "X"}, {"label": "Y"}],
        },
    ]

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            w_sid = _seed_session(server, "w1", sid="sid-w1")
            alert_ev = {
                "type": "user_alert",
                "id": "ua-ask-2",
                "kind": "question",
                "session": w_sid,
                "text": "Step 1?",
                "data": {"tool_use_id": "toolu_two", "questions": two_qs},
                "ts": _ts(10),
            }
            server.log.append(alert_ev)
            telegram.notify(alert_ev)
            await _drain_queue(telegram)
            mid1 = fake.delivered[0][1]
            mid1_copy = mid1 + 10
            telegram.state["questions"][str(mid1_copy)] = dict(
                telegram.state["questions"][str(mid1)]
            )

            # Step 1/2 answered in Telegram and step 2/2 delivered, but serve crashed before mid1/mid1_copy deleted
            telegram.state["ask_tool_answers"]["ua-ask-2"] = {"Step 1?": "A"}
            mid2 = mid1 + 20
            step2_card = dict(telegram.state["questions"][str(mid1)])
            step2_card["question"] = "Step 2?"
            step2_card["question_index"] = 1
            step2_card["text"] = "[question 2/2] w1\nStep 2?"
            telegram.state["questions"][str(mid2)] = step2_card
            telegram.save()

            # Restart: fresh Telegram loaded from state/telegram.json reconciles step 1/2 cards
            restarted = Telegram(server)
            server.telegram = restarted
            restarted.reconcile_questions()
            await _drain_queue(restarted)

            assert deletes_for(fake, mid1) == [{"chat_id": CHAT, "message_id": mid1}]
            assert deletes_for(fake, mid1_copy) == [
                {"chat_id": CHAT, "message_id": mid1_copy}
            ]
            assert deletes_for(fake, mid2) == []
            assert (
                edited_to(fake, mid1)
                == edited_to(fake, mid1_copy)
                == edited_to(fake, mid2)
                == []
            )

            # Now board answers the alert -> mid2 deleted and ask_tool_answers cleared
            with _dispatch_events(server, restarted):
                alerts.resolve_ask_tool_alert(
                    server, w_sid, "toolu_two", reason="answered", answer="A; X"
                )
            await _drain_queue(restarted)

            assert deletes_for(fake, mid2) == [{"chat_id": CHAT, "message_id": mid2}]
            assert edited_to(fake, mid2) == []
            assert "ua-ask-2" not in restarted.state["ask_tool_answers"]

    asyncio.run(scenario())


# =============================================================================
# D9: Manager approval cards (session_start, peer_graph, session_control + legacy int)
# =============================================================================


@pytest.mark.parametrize("kind", ["session_start", "peer_graph", "session_control"])
@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_d9_manager_approval_cards_deleted_for_all_kinds(kind, decision):
    """D9: session_start, peer_graph, and session_control approval cards in Approvals are deleted once with zero
    editMessageText calls on allow/deny and marked manager_cards[req_id]['cleaned'] = True."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            m_sid = _seed_session(server, "mgr", sid="sid-mgr", role="manager")
            alert_ev = _make_event_for_kind(server, kind, m_sid, 1)
            req_id = alert_ev["data"]["request_id"]
            telegram.notify(alert_ev)
            await _drain_queue(telegram)
            mid = fake.delivered[0][1]
            assert fake.delivered[0][0]["message_thread_id"] == TOPICS["Approvals"]

            decided_ev = {
                "type": "manager_action_decided",
                "id": req_id,
                "decision": decision,
                "ts": _ts(20),
            }
            finished_ev = {
                "type": "manager_action_finished",
                "id": req_id,
                "status": "applied" if decision == "allow" else "denied",
                "ts": _ts(21),
            }
            resolved_ev = {
                "type": "user_alert_resolved",
                "id": alert_ev["id"],
                "ts": _ts(22),
            }
            for ev in (decided_ev, finished_ev, resolved_ev):
                server.log.append(ev)
                telegram.notify(ev)
            await _drain_queue(telegram)

            assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
            assert edited_to(fake, mid) == []
            assert _load_tg_json(server)["manager_cards"][req_id]["cleaned"] is True

    asyncio.run(scenario())


def test_d9_legacy_int_manager_card_deleted_across_restart():
    """D9: A legacy integer entry manager_cards[req_id] = mid loaded across restart is deleted via deleteMessage and
    stored back as {'message_id': mid, 'cleaned': True}."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            m_sid = _seed_session(server, "mgr", sid="sid-mgr", role="manager")
            alert_ev = _make_event_for_kind(server, "session_control", m_sid, 1)
            req_id = alert_ev["data"]["request_id"]
            legacy_mid = 4242

            telegram.state["manager_cards"][req_id] = legacy_mid
            telegram.save()

            restarted = Telegram(server)
            server.telegram = restarted
            decided_ev = {
                "type": "manager_action_decided",
                "id": req_id,
                "decision": "deny",
                "ts": _ts(20),
            }
            server.log.append(decided_ev)
            restarted.notify(decided_ev)
            await _drain_queue(restarted)

            assert deletes_for(fake, legacy_mid) == [
                {"chat_id": CHAT, "message_id": legacy_mid}
            ]
            assert edited_to(fake, legacy_mid) == []
            assert _load_tg_json(server)["manager_cards"][req_id] == {
                "message_id": legacy_mid,
                "cleaned": True,
            }

    asyncio.run(scenario())


# =============================================================================
# D10: secret_request cards tracked separately, reply ignored, deleted on close
# =============================================================================


@needs_screen
def test_d10_secret_request_provide_decline_and_forget_delete_cards_and_ignore_replies(
    tg,
):
    """D10: secret_request sends notification-only card to Questions (101), stores in secret_cards (never questions),
    completely ignores Telegram replies, and deletes the card on provide, decline, or forgetting the session."""
    fake = start_linked(tg)
    name, _, client = mcp_session(tg, "alpha")

    # 1. Provide -> deleted and cleaned=True
    before_s = len(fake.sent(CHAT))
    before_d = len(fake.delivered)
    r1 = client.call("request_secret", name="stripe_key", label="Stripe Key")["id"]
    [c1] = wait_sent(fake, lambda t: "Stripe Key" in t, after=before_s)
    mid1 = delivered_id(fake, lambda t: "Stripe Key" in t, after=before_d)
    assert c1["params"]["message_thread_id"] == TOPICS["Questions"]
    assert "reply_markup" not in c1["params"]
    assert REPLY_HINT not in c1["params"]["text"]
    assert wait_for(
        lambda: (
            r1
            in json.loads((tg.state / "telegram.json").read_text()).get(
                "secret_cards", {}
            )
        ),
        TG_WAIT,
    )
    state1 = json.loads((tg.state / "telegram.json").read_text())
    assert str(mid1) not in state1.get("questions", {})
    assert state1["secret_cards"][r1]["message_id"] == mid1
    assert state1["secret_cards"][r1]["text"] == c1["params"]["text"]

    # Reply on Telegram is ignored with zero outbound calls and zero delete of user message
    before_calls = len(fake.calls)
    secret_reply_text = "SUPER_SECRET_NEVER_LEAK_123"
    reply_upd = fake.message(CHAT, secret_reply_text, reply_to=mid1)
    processed(fake, reply_upd)
    tg_quiet()
    assert [
        c
        for c in fake.calls[before_calls:]
        if c["method"] in ("sendMessage", "editMessageText", "deleteMessage")
    ] == []
    assert secret_reply_text not in tg.export()

    assert (
        post(tg, f"/api/secret-requests/{r1}/provide", {"value": "sk-live-secret-1"})[0]
        == 200
    )
    wait_deleted(fake, mid1)
    assert edited_to(fake, mid1) == []
    assert wait_for(
        lambda: (
            json.loads((tg.state / "telegram.json").read_text())["secret_cards"][
                r1
            ].get("cleaned")
            is True
        ),
        TG_WAIT,
    )
    assert "sk-live-secret-1" not in json.dumps(fake.non_polling())

    # 2. Decline -> deleted and cleaned=True
    before_s = len(fake.sent(CHAT))
    before_d = len(fake.delivered)
    r2 = client.call("request_secret", name="github_tok", label="GitHub Token")["id"]
    wait_sent(fake, lambda t: "GitHub Token" in t, after=before_s)
    mid2 = delivered_id(fake, lambda t: "GitHub Token" in t, after=before_d)
    assert wait_for(
        lambda: (
            r2
            in json.loads((tg.state / "telegram.json").read_text()).get(
                "secret_cards", {}
            )
        ),
        TG_WAIT,
    )
    assert (
        post(tg, f"/api/secret-requests/{r2}/decline", {"reason": "Not needed"})[0]
        == 200
    )
    wait_deleted(fake, mid2)
    assert edited_to(fake, mid2) == []
    assert wait_for(
        lambda: (
            json.loads((tg.state / "telegram.json").read_text())["secret_cards"][
                r2
            ].get("cleaned")
            is True
        ),
        TG_WAIT,
    )

    # 3. Forget owning session -> deletes pending secret_request card
    before_s = len(fake.sent(CHAT))
    before_d = len(fake.delivered)
    r3 = client.call("request_secret", name="aws_key", label="AWS Secret Key")["id"]
    wait_sent(fake, lambda t: "AWS Secret Key" in t, after=before_s)
    mid3 = delivered_id(fake, lambda t: "AWS Secret Key" in t, after=before_d)
    assert wait_for(
        lambda: (
            r3
            in json.loads((tg.state / "telegram.json").read_text()).get(
                "secret_cards", {}
            )
        ),
        TG_WAIT,
    )
    assert post(tg, f"/api/sessions/{name}/stop", {})[0] == 200
    tg.wait_session(name, {"running": False})
    assert tg.cli("forget", name, "--yes").returncode == 0
    wait_deleted(fake, mid3)
    assert edited_to(fake, mid3) == []
    assert wait_for(
        lambda: (
            json.loads((tg.state / "telegram.json").read_text())["secret_cards"][
                r3
            ].get("cleaned")
            is True
        ),
        TG_WAIT,
    )


def test_d10_secret_request_unsent_drop_and_inflight_delete():
    """D10, D15: An unsent secret_request still in self.queue when provided/declined is dropped without sendMessage;
    an in-flight sendMessage whose secret closes before message_id returns is deleted immediately once returned."""
    with _inproc_telegram() as (server, telegram, fake):
        sid = _seed_session(server, "w1", sid="sid-w1")
        ev = _make_event_for_kind(server, "secret_request", sid, 1)
        rid = ev["data"]["secret_request_id"]
        telegram.notify(ev)
        assert len(telegram.queue) == 1

        declined = {
            "type": "secret_declined",
            "id": rid,
            "session": sid,
            "name": "key_1",
            "label": "Secret 1",
            "env_var": "KEY_1",
            "reason": "skip",
            "ts": _ts(25),
        }
        server.log.append(declined)
        telegram.notify(declined)
        asyncio.run(_drain_queue(telegram))
        assert fake.sent(CHAT) == []

    with _inproc_telegram() as (server, telegram, fake):
        sid = _seed_session(server, "w1", sid="sid-w1")
        ev = _make_event_for_kind(server, "secret_request", sid, 2)
        rid = ev["data"]["secret_request_id"]
        gate = threading.Event()
        fake.hold_send = ("Secret 2", gate)
        telegram.notify(ev)

        async def run_inflight():
            sender = asyncio.create_task(telegram.send_queue())
            try:
                end = time.monotonic() + 5.0
                while time.monotonic() < end and not fake.sent(CHAT):
                    await asyncio.sleep(0.01)
                assert fake.sent(CHAT), "sendMessage did not start"
                assert fake.delivered == []

                provided = {
                    "type": "secret_provided",
                    "id": rid,
                    "session": sid,
                    "name": "key_2",
                    "label": "Secret 2",
                    "env_var": "KEY_2",
                    "file_path": "/tmp/fake.env",
                    "target_file": None,
                    "target_file_written": False,
                    "ts": _ts(26),
                }
                server.log.append(provided)
                telegram.notify(provided)
                gate.set()

                end2 = time.monotonic() + 5.0
                while time.monotonic() < end2 and not fake.of("deleteMessage"):
                    await asyncio.sleep(0.01)
            finally:
                gate.set()
                sender.cancel()
                try:
                    await sender
                except asyncio.CancelledError:
                    pass

        asyncio.run(run_inflight())
        assert len(fake.delivered) == 1
        mid = fake.delivered[0][1]
        assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
        assert edited_to(fake, mid) == []


# =============================================================================
# D11: Best-effort deletion of user's own Telegram reply message
# =============================================================================


@pytest.mark.parametrize("failure_mode", [400, 403, 500])
@needs_screen
def test_d11_user_reply_delete_failures_drop_quietly_and_queue_continues(
    tg, failure_mode
):
    """D11: If Telegram rejects deleting user_mid with 400, 403, or persistent 500 past DELETE_RETRIES, the bot drops
    user-message deletion quietly with zero editMessageText/editMessageReplyMarkup calls and subsequent sends proceed."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg, "w1")
    _, _, mid = question_message(tg, client, "Answer me?")
    saved_card(tg, mid)

    next_user_mid = fake.next_message_id[CHAT] + 1
    fake.delete_always[next_user_mid] = failure_mode

    upd = fake.message(CHAT, "My reply", reply_to=mid)
    user_mid = upd["message"]["message_id"]
    assert user_mid == next_user_mid

    wait_deleted(fake, mid)
    expected_attempts = 1 if failure_mode in (400, 403) else 1 + DELETE_RETRIES
    assert wait_for(
        lambda: len(deletes_for(fake, user_mid)) == expected_attempts, TG_WAIT, 0.05
    ), deletes_for(fake, user_mid)

    before = len(fake.sent(CHAT))
    client.call("ask_user", question="Still alive after user delete failure?")
    assert wait_sent(
        fake, lambda t: "Still alive after user delete failure?" in t, after=before
    )
    assert edited_to(fake, user_mid) == []
    assert [
        c
        for c in fake.of("editMessageReplyMarkup")
        if c["params"].get("message_id") == user_mid
    ] == []


@needs_screen
def test_d11_rejected_and_ignored_user_messages_are_never_deleted(tg):
    """D11: Empty/whitespace replies, replies to closed cards, commands (/status), and unrelated messages never trigger
    deleteMessage on the user's message."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg, "w1")
    qid, _, mid = question_message(tg, client, "Open question?")
    saved_card(tg, mid)

    ws_upd = fake.message(CHAT, "   \t\n ", reply_to=mid)
    processed(fake, ws_upd)

    cmd_upd = fake.message(CHAT, "/status", thread=707)
    processed(fake, cmd_upd)

    unrel_upd = fake.message(CHAT, "just chatting in topic", thread=707)
    processed(fake, unrel_upd)

    assert tg.post_json(f"/api/user-questions/{qid}/dismiss", {})[0] == 200
    wait_deleted(fake, mid)

    closed_upd = fake.message(CHAT, "too late", reply_to=mid)
    processed(fake, closed_upd)
    tg_quiet()

    for upd in (ws_upd, cmd_upd, unrel_upd, closed_upd):
        umid = upd["message"]["message_id"]
        assert deletes_for(fake, umid) == [], (
            upd["message"]["text"],
            deletes_for(fake, umid),
        )


# =============================================================================
# D12: ForceReply Other prompt deletion, refusal without fallback, unsent drop
# =============================================================================


@pytest.mark.parametrize(
    "close_via", ["card_button", "board_answer", "board_dismiss", "cli_answer"]
)
@needs_screen
def test_d12_force_reply_other_prompt_deleted_when_closed_from_any_channel(
    tg, close_via
):
    """D12: ForceReply 'Your answer to: ...' prompt is deleted and marked cleaned=True when its question closes via
    card button tap, board answer, board dismiss, or CLI answer."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg, "w1")
    qid, call, mid = question_message(tg, client, "Pick a mode?", ["Fast", "Safe"])
    saved_card(tg, mid)

    before_d = len(fake.delivered)
    press_other(tg, call, mid)
    assert wait_for(
        lambda: any(
            p.get("text", "").startswith(OTHER_PROMPT)
            for p, _ in fake.delivered[before_d:]
        ),
        TG_WAIT,
        0.03,
    )
    prompt_mid = delivered_id(
        fake, lambda t: t.startswith(OTHER_PROMPT), after=before_d
    )
    saved_card(tg, prompt_mid)

    if close_via == "card_button":
        fake.press(CHAT, mid, dict(buttons(call))["1"])
    elif close_via == "board_answer":
        assert (
            tg.post_json(f"/api/user-questions/{qid}/answer", {"answer": "Fast"})[0]
            == 200
        )
    elif close_via == "board_dismiss":
        assert tg.post_json(f"/api/user-questions/{qid}/dismiss", {})[0] == 200
    elif close_via == "cli_answer":
        assert tg.cli("answer", qid, "Fast").returncode == 0

    wait_deleted(fake, mid)
    wait_deleted(fake, prompt_mid)
    assert edited_to(fake, mid) == edited_to(fake, prompt_mid) == []
    assert wait_for(
        lambda: (
            json.loads((tg.state / "telegram.json").read_text())["questions"][
                str(prompt_mid)
            ].get("cleaned")
            is True
        ),
        TG_WAIT,
    )


@pytest.mark.parametrize("status_code", [400, 403])
@needs_screen
def test_d12_force_reply_prompt_refusal_marks_cleaned_without_edit_fallback(
    tg, status_code
):
    """D12: If Telegram refuses deleteMessage on a ForceReply prompt with 400 or 403, the bot marks prompt_mid
    cleaned=True with zero editMessageText or editMessageReplyMarkup calls."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg, "w1")
    qid, call, mid = question_message(
        tg, client, "Refuse prompt delete?", ["Yes", "No"]
    )
    saved_card(tg, mid)

    before_d = len(fake.delivered)
    press_other(tg, call, mid)
    assert wait_for(
        lambda: any(
            p.get("text", "").startswith(OTHER_PROMPT)
            for p, _ in fake.delivered[before_d:]
        ),
        TG_WAIT,
        0.03,
    )
    prompt_mid = delivered_id(
        fake, lambda t: t.startswith(OTHER_PROMPT), after=before_d
    )
    saved_card(tg, prompt_mid)
    fake.delete_always[prompt_mid] = status_code

    assert tg.post_json(f"/api/user-questions/{qid}/dismiss", {})[0] == 200
    wait_deleted(fake, mid)
    assert wait_for(
        lambda: (
            deletes_for(fake, prompt_mid)
            == [{"chat_id": CHAT, "message_id": prompt_mid}]
        ),
        TG_WAIT,
    )
    tg_quiet()
    assert edited_to(fake, prompt_mid) == []
    assert [
        c
        for c in fake.of("editMessageReplyMarkup")
        if c["params"].get("message_id") == prompt_mid
    ] == []
    assert (
        json.loads((tg.state / "telegram.json").read_text())["questions"][
            str(prompt_mid)
        ].get("cleaned")
        is True
    )


@needs_screen
def test_d12_unsent_force_reply_prompt_dropped_for_ask_user_and_ask_tool_step(tg):
    """D12: An unsent Other ForceReply prompt still in self.queue when its ask_user question or ask_tool step 1/2
    closes is dropped without calling sendMessage."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg, "w1")

    # 1. ask_user ForceReply dropped when question dismissed
    qid, call, mid = question_message(tg, client, "Queue hold other?", ["Yes", "No"])
    saved_card(tg, mid)
    gate = threading.Event()
    fake.hold_send = ("HOLD_BLOCKER_D12A", gate)
    try:
        client.call("ask_user", question="HOLD_BLOCKER_D12A")
        assert wait_sent(fake, lambda t: "HOLD_BLOCKER_D12A" in t)
        processed(fake, press_other(tg, call, mid))
        assert tg.post_json(f"/api/user-questions/{qid}/dismiss", {})[0] == 200
        client.call("ask_user", question="AFTER_D12A_DROP")
    finally:
        gate.set()
        fake.hold_send = None
    assert wait_sent(fake, lambda t: "AFTER_D12A_DROP" in t)
    assert not any(
        c["params"].get("text", "").startswith(OTHER_PROMPT) for c in fake.sent(CHAT)
    )

    # 2. Multi-step ask_tool step 1/2 ForceReply dropped when step 1/2 is answered by button while step 2/2 stays open
    two_qs = [
        {
            "question": "Step one pick?",
            "options": [{"label": "OptA"}, {"label": "OptB"}],
        },
        {
            "question": "Step two pick?",
            "options": [{"label": "OptX"}, {"label": "OptY"}],
        },
    ]
    before_s = len(fake.sent(CHAT))
    before_d = len(fake.delivered)
    tg.sdk_op(
        client.sid,
        {"op": "ask", "tool_use_id": "toolu_d12", "questions": two_qs},
        wait=False,
    )
    [step1_call] = wait_sent(fake, lambda t: "Step one pick?" in t, after=before_s)
    step1_mid = delivered_id(fake, lambda t: "Step one pick?" in t, after=before_d)
    saved_card(tg, step1_mid)

    gate2 = threading.Event()
    fake.hold_send = ("HOLD_BLOCKER_D12B", gate2)
    try:
        client.call("ask_user", question="HOLD_BLOCKER_D12B")
        assert wait_sent(fake, lambda t: "HOLD_BLOCKER_D12B" in t)
        processed(fake, press_other(tg, step1_call, step1_mid))
        # Answer step 1/2 via button while its ForceReply prompt is still queued behind HOLD_BLOCKER_D12B
        processed(fake, fake.press(CHAT, step1_mid, "0"))
    finally:
        gate2.set()
        fake.hold_send = None
    assert wait_sent(fake, lambda t: "Step two pick?" in t)
    assert not any(
        c["params"].get("text", "").startswith(OTHER_PROMPT) for c in fake.sent(CHAT)
    )


# =============================================================================
# D13: Safe edit-in-place fallback on permanent refusal & not-found handling
# =============================================================================


@pytest.mark.parametrize("refusal_outcome", [400, 403])
def test_d13_permanent_delete_refusal_falls_back_with_exact_suffixes_and_caps(
    refusal_outcome,
):
    """D13: Permanent 400/403 deleteMessage refusal makes zero delete retries and immediately falls back to exact
    closed-state edits with empty inline keyboard across ask_user, driver permission/question/secret, manager dict &
    legacy int, and secret_request (provided/revoked/declined/cancelled), respecting TEXT_CHARS and TELEGRAM_MAX_CHARS."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            w_sid = _seed_session(server, "w1", sid="sid-w1")
            m_sid = _seed_session(server, "mgr", sid="sid-mgr", role="manager")

            async def send_and_refuse(event: dict) -> tuple[int, str]:
                before = len(fake.delivered)
                telegram.notify(event)
                await _drain_queue(telegram)
                params, mid = fake.delivered[before]
                fake.delete_always[mid] = refusal_outcome
                return mid, params["text"]

            # 1. ask_user outcomes: Telegram answer, board answer, manager answer, Telegram dismiss, board dismiss, >500 cap
            ask_cases = [
                ("q-tg", "answer", "tg", "Alpha", "\n\nAnswered: Alpha"),
                ("q-brd", "answer", "board", "Beta", "\n\nAnswered on board: Beta"),
                ("q-mgr", "manager", "mgr", "Gamma", "\n\nAnswered by mgr: Gamma"),
                ("q-dtg", "dismiss", "tg", None, "\n\nDismissed"),
                ("q-dbrd", "dismiss", "board", None, "\n\nDismissed on board"),
                ("q-long", "answer", "board", "Z" * 700, None),
            ]
            for idx, (qid, mode, origin, ans, expected_suffix) in enumerate(
                ask_cases, start=1
            ):
                q_body = f"Ask {qid}?" if qid != "q-long" else "Q" * 3400
                server.log.append(
                    {
                        "type": "user_question",
                        "id": qid,
                        "session": w_sid,
                        "question": q_body,
                        "options": ["Alpha", "Beta"],
                        "multi": False,
                        "ts": _ts(idx),
                    }
                )
                a_ev = {
                    "type": "user_alert",
                    "id": f"ua-{qid}",
                    "kind": "question",
                    "session": w_sid,
                    "text": q_body,
                    "data": {
                        "source": "flotilla",
                        "question_id": qid,
                        "question": q_body,
                        "options": ["Alpha", "Beta"],
                    },
                    "ts": _ts(idx),
                }
                server.log.append(a_ev)
                mid, body = await send_and_refuse(a_ev)

                if mode == "manager":
                    with _dispatch_events(server, telegram):
                        questions.complete_manager_answer(
                            server, qid, m_sid, "mgr", ans, f"m-{qid}"
                        )
                elif mode == "dismiss":
                    ev = {
                        "type": "user_question_dismissed",
                        "id": qid,
                        "ts": _ts(50 + idx),
                    }
                    if origin == "tg":
                        ev["telegram_message"] = {"chat_id": CHAT, "message_id": mid}
                    server.log.append(ev)
                    telegram.notify(ev)
                else:
                    ev = {
                        "type": "user_answer",
                        "id": qid,
                        "answer": ans,
                        "ts": _ts(50 + idx),
                    }
                    if origin == "tg":
                        ev["telegram_message"] = {"chat_id": CHAT, "message_id": mid}
                    server.log.append(ev)
                    telegram.notify(ev)
                await _drain_queue(telegram)

                assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
                [edit] = [
                    c
                    for c in fake.of("editMessageText")
                    if c["params"]["message_id"] == mid
                ]
                assert _reply_markup_of(edit) == {"inline_keyboard": []}
                edit_text = edit["params"]["text"]
                assert len(edit_text) <= TELEGRAM_MAX_CHARS
                if expected_suffix is not None:
                    assert edit_text == body + expected_suffix
                else:
                    after = edit_text.split("\n\nAnswered on board: ", 1)[1]
                    assert len(after) <= TEXT_CHARS

            # 2. Driver question/permission outcomes incl. isSecret (Telegram & board) and Cancelled
            driver_cases = [
                (
                    "dq-tg",
                    "permission",
                    False,
                    {"reason": "answered", "answer": "Allow", "telegram_message": True},
                    "\n\nAnswered: Allow",
                ),
                (
                    "dq-brd",
                    "permission",
                    False,
                    {"reason": "answered", "answer": "Deny"},
                    "\n\nAnswered on board: Deny",
                ),
                (
                    "dq-can",
                    "permission",
                    False,
                    {"reason": "cancelled"},
                    "\n\nCancelled",
                ),
                (
                    "dq-sec-tg",
                    "question",
                    True,
                    {"reason": "answered", "answer": None, "telegram_message": True},
                    "\n\nAnswered",
                ),
                (
                    "dq-sec-brd",
                    "question",
                    True,
                    {"reason": "answered", "answer": None},
                    "\n\nAnswered on board",
                ),
            ]
            for qid, dkind, is_sec, res_kw, suffix in driver_cases:
                q_ev = {
                    "id": qid,
                    "kind": dkind,
                    "tool": "Bash" if dkind == "permission" else "requestUserInput",
                    "tool_use_id": f"tu-{qid}",
                    "questions": [
                        {
                            "question": f"Prompt {qid}?",
                            "options": [{"label": "Allow"}, {"label": "Deny"}]
                            if dkind == "permission"
                            else [],
                            "isSecret": is_sec,
                        }
                    ],
                }
                alert = alerts.ensure_driver_question_alert(server, w_sid, q_ev)
                a_ev = next(
                    e for e in reversed(server.log.events) if e.get("id") == alert["id"]
                )
                mid, body = await send_and_refuse(a_ev)
                kw = dict(res_kw)
                if kw.get("telegram_message") is True:
                    kw["telegram_message"] = {"chat_id": CHAT, "message_id": mid}
                with _dispatch_events(server, telegram):
                    alerts.resolve_driver_question_alert(server, w_sid, qid, **kw)
                await _drain_queue(telegram)

                assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
                [edit] = [
                    c
                    for c in fake.of("editMessageText")
                    if c["params"]["message_id"] == mid
                ]
                assert edit["params"]["text"] == body + suffix
                assert _reply_markup_of(edit) == {"inline_keyboard": []}

            # 3. Manager approvals: dict entries (Telegram/board Allow/Deny) + legacy int -> editMessageReplyMarkup
            mgr_cases = [
                ("ma-tg-a", "allow", True, "\n\nAllowed"),
                ("ma-tg-d", "deny", True, "\n\nDenied"),
                ("ma-brd-a", "allow", False, "\n\nAllowed on board"),
                ("ma-brd-d", "deny", False, "\n\nDenied on board"),
            ]
            for idx, (rid, decision, from_tg, suffix) in enumerate(mgr_cases, start=10):
                aid = f"ua-{rid}"
                server.log.append(
                    {
                        "type": "manager_action_requested",
                        "id": rid,
                        "alert_id": aid,
                        "kind": "session_start",
                        "manager": m_sid,
                        "manager_name": "mgr",
                        "input": {"name": f"w-{rid}"},
                        "ts": _ts(idx),
                    }
                )
                a_ev = {
                    "type": "user_alert",
                    "id": aid,
                    "kind": "session_start",
                    "session": m_sid,
                    "text": f"Start {rid}",
                    "data": _session_start_data(rid, f"w-{rid}", f"Start {rid}"),
                    "ts": _ts(idx),
                }
                server.log.append(a_ev)
                mid, body = await send_and_refuse(a_ev)
                dec = {
                    "type": "manager_action_decided",
                    "id": rid,
                    "decision": decision,
                    "ts": _ts(80 + idx),
                }
                if from_tg:
                    telegram.state["manager_cards"][rid]["decided_on_telegram"] = True
                server.log.append(dec)
                telegram.notify(dec)
                await _drain_queue(telegram)

                assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
                [edit] = [
                    c
                    for c in fake.of("editMessageText")
                    if c["params"]["message_id"] == mid
                ]
                assert edit["params"]["text"] == body + suffix
                assert _reply_markup_of(edit) == {"inline_keyboard": []}

            # Legacy integer manager_cards entry -> editMessageReplyMarkup({"inline_keyboard": []})
            legacy_rid = "ma-legacy-refuse"
            legacy_mid = 7777
            server.log.append(
                {
                    "type": "manager_action_requested",
                    "id": legacy_rid,
                    "alert_id": "ua-legacy-refuse",
                    "kind": "peer_graph",
                    "manager": m_sid,
                    "manager_name": "mgr",
                    "input": {},
                    "ts": _ts(90),
                }
            )
            server.log.append(
                {
                    "type": "user_alert",
                    "id": "ua-legacy-refuse",
                    "kind": "peer_graph",
                    "session": m_sid,
                    "text": "Legacy peer graph approval",
                    "data": {
                        "request_id": legacy_rid,
                        "status": "pending_approval",
                        "manager": "mgr",
                        "action": "add",
                        "a": "w1",
                        "b": "w2",
                    },
                    "ts": _ts(90),
                }
            )
            telegram.state["manager_cards"][legacy_rid] = legacy_mid
            fake.delete_always[legacy_mid] = refusal_outcome
            dec_leg = {
                "type": "manager_action_decided",
                "id": legacy_rid,
                "decision": "deny",
                "ts": _ts(91),
            }
            server.log.append(dec_leg)
            telegram.notify(dec_leg)
            await _drain_queue(telegram)
            assert deletes_for(fake, legacy_mid) == [
                {"chat_id": CHAT, "message_id": legacy_mid}
            ]
            assert edited_to(fake, legacy_mid) == []
            [rm_call] = [
                c
                for c in fake.of("editMessageReplyMarkup")
                if c["params"]["message_id"] == legacy_mid
            ]
            assert _reply_markup_of(rm_call) == {"inline_keyboard": []}

            # 4. secret_request outcomes: provided, revoked, declined, cancelled (resolved while pending)
            secret_cases = [
                ("provided", "\n\nProvided on board"),
                ("revoked", "\n\nProvided on board"),
                ("declined", "\n\nDeclined on board"),
                ("cancelled", "\n\nCancelled"),
            ]
            for idx, (outcome, suffix) in enumerate(secret_cases, start=100):
                ev = _make_event_for_kind(server, "secret_request", w_sid, idx)
                rid = ev["data"]["secret_request_id"]
                mid, body = await send_and_refuse(ev)
                if outcome in ("provided", "revoked"):
                    p_ev = {
                        "type": "secret_provided",
                        "id": rid,
                        "session": w_sid,
                        "name": f"key_{idx}",
                        "label": f"Secret {idx}",
                        "env_var": f"KEY_{idx}",
                        "file_path": "/tmp/x.env",
                        "target_file": None,
                        "target_file_written": False,
                        "ts": _ts(150 + idx),
                    }
                    server.log.append(p_ev)
                    if outcome == "revoked":
                        rev_ev = {
                            "type": "secret_revoked",
                            "id": rid,
                            "session": w_sid,
                            "name": f"key_{idx}",
                            "label": f"Secret {idx}",
                            "env_var": f"KEY_{idx}",
                            "ts": _ts(151 + idx),
                        }
                        server.log.append(rev_ev)
                    telegram.notify(p_ev)
                elif outcome == "declined":
                    d_ev = {
                        "type": "secret_declined",
                        "id": rid,
                        "session": w_sid,
                        "name": f"key_{idx}",
                        "label": f"Secret {idx}",
                        "env_var": f"KEY_{idx}",
                        "reason": "no",
                        "ts": _ts(150 + idx),
                    }
                    server.log.append(d_ev)
                    telegram.notify(d_ev)
                else:
                    r_ev = {
                        "type": "user_alert_resolved",
                        "id": ev["id"],
                        "ts": _ts(150 + idx),
                    }
                    server.log.append(r_ev)
                    telegram.notify(r_ev)
                await _drain_queue(telegram)

                assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
                [edit] = [
                    c
                    for c in fake.of("editMessageText")
                    if c["params"]["message_id"] == mid
                ]
                assert edit["params"]["text"] == body + suffix
                assert _reply_markup_of(edit) == {"inline_keyboard": []}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "not_found_desc",
    [
        "Bad Request: message to delete not found",
        "Bad Request: message_id_invalid",
    ],
)
def test_d13_delete_not_found_marks_cleaned_with_zero_fallback_edits(not_found_desc):
    """D13: When deleteMessage returns 400 with 'message to delete not found' or 'message_id_invalid', the card is
    marked cleaned=True with zero editMessageText or editMessageReplyMarkup calls."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            sid = _seed_session(server, "w1", sid="sid-w1")
            ev = _make_event_for_kind(server, "question", sid, 1)
            qid = ev["data"]["question_id"]
            telegram.notify(ev)
            await _drain_queue(telegram)
            mid = fake.delivered[0][1]
            fake.delete_always[mid] = (400, not_found_desc)

            close_ev = {
                "type": "user_answer",
                "id": qid,
                "answer": "Yes",
                "ts": _ts(50),
            }
            server.log.append(close_ev)
            telegram.notify(close_ev)
            await _drain_queue(telegram)

            assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]
            assert edited_to(fake, mid) == []
            assert fake.of("editMessageReplyMarkup") == []
            assert _load_tg_json(server)["questions"][str(mid)].get("cleaned") is True

    asyncio.run(scenario())


# =============================================================================
# D14: Transient deleteMessage retries, exponential backoff, and fallback
# =============================================================================


def test_d14_transient_delete_retries_succeed_on_fourth_attempt_with_exponential_backoff():
    """D14: delete_script[mid] = [500, 429, 'drop'] followed by 200 makes 4 total deleteMessage attempts with
    exponential backoff (1x, 2x, 4x) and marks cleaned=True with zero editMessageText calls."""
    backoff_base = 0.05

    async def scenario():
        with _inproc_telegram(fast_backoff=backoff_base, send_seconds=0.0) as (
            server,
            telegram,
            fake,
        ):
            sid = _seed_session(server, "w1", sid="sid-w1")
            ev = _make_event_for_kind(server, "question", sid, 1)
            qid = ev["data"]["question_id"]
            telegram.notify(ev)
            await _drain_queue(telegram)
            mid = fake.delivered[0][1]

            fake.delete_script[mid] = [500, 429, "drop"]
            close_ev = {
                "type": "user_answer",
                "id": qid,
                "answer": "Yes",
                "ts": _ts(50),
            }
            server.log.append(close_ev)
            telegram.notify(close_ev)
            await _drain_queue(telegram)

            del_calls = [
                c for c in fake.of("deleteMessage") if c["params"]["message_id"] == mid
            ]
            assert len(del_calls) == 1 + DELETE_RETRIES == 4
            gaps = [b["t"] - a["t"] for a, b in itertools.pairwise(del_calls)]
            assert gaps[0] >= backoff_base * 0.75, gaps
            assert gaps[1] >= backoff_base * 1.5, gaps
            assert gaps[2] >= backoff_base * 3.0, gaps
            assert edited_to(fake, mid) == []
            assert _load_tg_json(server)["questions"][str(mid)].get("cleaned") is True

    asyncio.run(scenario())


def test_d14_transient_delete_exhaustion_falls_back_and_resets_backoff():
    """D14: Persistent 500 past DELETE_RETRIES makes 4 deleteMessage attempts, resets backoff, falls back to the D13
    closed-state edit, and continues delivering subsequent queue items."""

    async def scenario():
        with _inproc_telegram(fast_backoff=0.01, send_seconds=0.0) as (
            server,
            telegram,
            fake,
        ):
            sid = _seed_session(server, "w1", sid="sid-w1")
            ev1 = _make_event_for_kind(server, "question", sid, 1)
            qid1 = ev1["data"]["question_id"]
            telegram.notify(ev1)
            await _drain_queue(telegram)
            mid1 = fake.delivered[0][1]
            body1 = fake.delivered[0][0]["text"]

            fake.delete_always[mid1] = 500
            close_ev = {
                "type": "user_answer",
                "id": qid1,
                "answer": "Yes",
                "ts": _ts(50),
            }
            server.log.append(close_ev)
            telegram.notify(close_ev)

            after_ev = _make_event_for_kind(server, "agent_alert", sid, 2)
            telegram.notify(after_ev)
            await _drain_queue(telegram)

            assert len(deletes_for(fake, mid1)) == 1 + DELETE_RETRIES == 4
            assert edited_to(fake, mid1) == [body1 + "\n\nAnswered on board: Yes"]
            assert any(
                "Notice for agent_alert #2" in p["text"] for p, _ in fake.delivered
            )

    asyncio.run(scenario())


# =============================================================================
# D15: Mute, disabled kinds, restart recovery, in-flight & unsent drops
# =============================================================================


def test_d15_cleanup_and_fallback_run_while_muted_or_disabled_and_restart_skips_cleaned():
    """D15: Both deleteMessage and fallback edit execute while muted or with kinds['question']/kinds['secret_request']
    disabled; restart reconciles uncleaned closed cards while making zero calls for cleaned=True or still-open cards."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            sid = _seed_session(server, "w1", sid="sid-w1")
            q_ev1 = _make_event_for_kind(server, "question", sid, 1)
            q_ev2 = _make_event_for_kind(server, "question", sid, 2)
            q_ev3 = _make_event_for_kind(server, "question", sid, 3)
            s_ev = _make_event_for_kind(server, "secret_request", sid, 4)
            for ev in (q_ev1, q_ev2, q_ev3, s_ev):
                telegram.notify(ev)
            await _drain_queue(telegram)
            mid1, mid2, mid3, mid_s = [m for _, m in fake.delivered]

            telegram.state["muted_until"] = "2099-01-01T00:00:00.000Z"
            telegram.state["kinds"]["question"] = False
            telegram.state["kinds"]["secret_request"] = False
            fake.delete_always[mid2] = 400

            for ev in (
                {
                    "type": "user_answer",
                    "id": q_ev1["data"]["question_id"],
                    "answer": "Yes",
                    "ts": _ts(50),
                },
                {
                    "type": "user_answer",
                    "id": q_ev2["data"]["question_id"],
                    "answer": "No",
                    "ts": _ts(51),
                },
                {
                    "type": "secret_declined",
                    "id": s_ev["data"]["secret_request_id"],
                    "session": sid,
                    "name": "key_4",
                    "label": "Secret 4",
                    "env_var": "KEY_4",
                    "reason": "no",
                    "ts": _ts(52),
                },
            ):
                server.log.append(ev)
                telegram.notify(ev)
            await _drain_queue(telegram)

            assert deletes_for(fake, mid1) == [{"chat_id": CHAT, "message_id": mid1}]
            assert edited_to(fake, mid1) == []
            assert deletes_for(fake, mid2) == [{"chat_id": CHAT, "message_id": mid2}]
            assert len(edited_to(fake, mid2)) == 1
            assert deletes_for(fake, mid_s) == [{"chat_id": CHAT, "message_id": mid_s}]
            assert edited_to(fake, mid_s) == []
            assert deletes_for(fake, mid3) == edited_to(fake, mid3) == []

            calls_before_restart = len(fake.calls)
            restarted = Telegram(server)
            restarted.reconcile_questions()
            await _drain_queue(restarted)
            assert [
                c
                for c in fake.calls[calls_before_restart:]
                if c["method"] in ("deleteMessage", "editMessageText")
            ] == []

    asyncio.run(scenario())


# =============================================================================
# D16: ID-space isolation, stale buttons, unlink, and private-chat migration
# =============================================================================


def test_d16_id_space_isolation_unlink_and_private_migration():
    """D16: reconcile_questions scopes strictly by question_id, alert_id, and secret_request_id; unlink clears
    questions/ask_tool_answers/manager_cards/secret_cards and cancels queued items; legacy linked.chat_id != forum_id
    clears all card maps with zero calls to the legacy chat."""

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            sid = _seed_session(server, "w1", sid="sid-w1")
            q_ev = _make_event_for_kind(
                server, "question", sid, 1
            )  # question_id = "q1"
            s_ev = _make_event_for_kind(
                server, "secret_request", sid, 1
            )  # secret_request_id = "sr1"
            drv_q = {
                "id": "q1",
                "kind": "permission",
                "tool": "Bash",
                "tool_use_id": "tu-collide",
                "questions": [
                    {
                        "question": "Allow Bash?",
                        "options": [{"label": "Allow"}, {"label": "Deny"}],
                    }
                ],
            }
            drv_alert = alerts.ensure_driver_question_alert(server, sid, drv_q)
            drv_ev = next(
                e for e in reversed(server.log.events) if e.get("id") == drv_alert["id"]
            )

            for ev in (q_ev, s_ev, drv_ev):
                telegram.notify(ev)
            await _drain_queue(telegram)
            mid_ask, mid_sec, mid_drv = [m for _, m in fake.delivered]

            server.log.append(
                {"type": "user_answer", "id": "q1", "answer": "Yes", "ts": _ts(50)}
            )
            alerts.resolve_driver_question_alert(
                server, sid, "q1", reason="answered", answer="Allow"
            )
            server.log.append(
                {
                    "type": "secret_declined",
                    "id": "sr1",
                    "session": sid,
                    "name": "key_1",
                    "label": "Secret 1",
                    "env_var": "KEY_1",
                    "reason": "no",
                    "ts": _ts(51),
                }
            )

            telegram.reconcile_questions(question_id="q1")
            await _drain_queue(telegram)
            assert deletes_for(fake, mid_ask) == [
                {"chat_id": CHAT, "message_id": mid_ask}
            ]
            assert deletes_for(fake, mid_drv) == []
            assert deletes_for(fake, mid_sec) == []

            telegram.reconcile_questions(alert_id=drv_alert["id"])
            await _drain_queue(telegram)
            assert deletes_for(fake, mid_drv) == [
                {"chat_id": CHAT, "message_id": mid_drv}
            ]
            assert deletes_for(fake, mid_sec) == []

            telegram.reconcile_questions(secret_request_id="sr1")
            await _drain_queue(telegram)
            assert deletes_for(fake, mid_sec) == [
                {"chat_id": CHAT, "message_id": mid_sec}
            ]

            telegram.state["questions"]["9001"] = {"id": "q9", "text": "x"}
            telegram.state["ask_tool_answers"]["ua9"] = {"Q?": "A"}
            telegram.state["manager_cards"]["ma9"] = {"message_id": 9002, "text": "y"}
            telegram.state["secret_cards"]["sr9"] = {
                "message_id": 9003,
                "alert_id": "ua9s",
                "text": "z",
            }
            telegram.queue.append(
                {"method": "sendMessage", "params": {"chat_id": CHAT, "text": "queued"}}
            )
            telegram.unlink()
            assert list(telegram.queue) == []
            saved = _load_tg_json(server)
            assert saved["linked"] is None
            assert saved["questions"] == {}
            assert saved["ask_tool_answers"] == {}
            assert saved["manager_cards"] == {}
            assert saved["secret_cards"] == {}

        legacy_state = {
            "linked": {
                "chat_id": 42,
                "user_id": 42,
                "name": "Alice",
                "username": "alice",
            },
            "questions": {"17": {"id": "q1", "options": [], "text": "Legacy?"}},
            "ask_tool_answers": {"ua1": {"Q?": "A"}},
            "manager_cards": {"ma1": {"message_id": 18, "text": "Approve?"}},
            "secret_cards": {
                "sr1": {"message_id": 19, "alert_id": "ua2", "text": "[secret]"}
            },
            "topics": {"Questions": 101},
        }
        with _inproc_telegram(seed_json=legacy_state) as (server, telegram, fake):
            telegram.reconcile_questions()
            await _drain_queue(telegram)
            assert telegram.state["linked"] is None
            assert telegram.state["questions"] == {}
            assert telegram.state["ask_tool_answers"] == {}
            assert telegram.state["manager_cards"] == {}
            assert telegram.state["secret_cards"] == {}
            telegram.save()
            saved = _load_tg_json(server)
            assert saved["linked"] is None
            assert saved["questions"] == {}
            assert saved["ask_tool_answers"] == {}
            assert saved["manager_cards"] == {}
            assert saved["secret_cards"] == {}
            for method in ("sendMessage", "editMessageText", "deleteMessage"):
                assert fake.of(method, 42) == []

    asyncio.run(scenario())


# =============================================================================
# D17: Non-input alerts and usage-limit continue notices remain untouched
# =============================================================================


def test_d17_non_input_alerts_never_deleted_when_seen_or_resolved():
    """D17: Non-input alerts (agent_alert, usage, long_tool, oom_kill, resource, run, new_message, guardrail,
    provider_incident, telegram_intruder, messages) are never deleted when marked seen or resolved."""
    non_input_kinds = (
        "agent_alert",
        "usage",
        "long_tool",
        "oom_kill",
        "resource",
        "run",
        "new_message",
        "guardrail",
        "provider_incident",
        "telegram_intruder",
        "messages",
    )

    async def scenario():
        with _inproc_telegram() as (server, telegram, fake):
            sid = _seed_session(server, "w1", sid="sid-w1")
            _seed_session(server, "w2", sid="sid-w2")
            for kind in non_input_kinds:
                telegram.state["kinds"][kind] = True

            events = []
            for idx, kind in enumerate(non_input_kinds, start=1):
                ev = _make_event_for_kind(server, kind, sid, idx)
                telegram.notify(ev)
                events.append(ev)
            await _drain_queue(telegram)
            assert len(fake.delivered) == len(non_input_kinds)

            for idx, ev in enumerate(events, start=1):
                if ev["type"] == "user_alert":
                    seen = {
                        "type": "user_alert_seen",
                        "id": ev["id"],
                        "ts": _ts(100 + idx),
                    }
                    resolved = {
                        "type": "user_alert_resolved",
                        "id": ev["id"],
                        "ts": _ts(150 + idx),
                    }
                    server.log.append(seen)
                    server.log.append(resolved)
                    telegram.notify(seen)
                    telegram.notify(resolved)
            telegram.reconcile_questions()
            await _drain_queue(telegram)

            assert fake.of("deleteMessage") == []
            assert fake.of("editMessageText") == []

    asyncio.run(scenario())


@needs_screen
def test_d17_usage_limit_continue_button_keeps_message_in_alerts_with_zero_deletes(tg):
    """D17: session_error usage-limit notice stays in Alerts (303) and removes only its inline keyboard via
    editMessageReplyMarkup on button press with zero deleteMessage calls."""
    from test_telegram import continue_callback_text, continue_notice, continue_removed

    _, alert, _, mid = continue_notice(tg)
    data = f"continue:{alert['id']}"
    assert (
        continue_callback_text(tg.telegram, tg.telegram.press(CHAT, mid, data))
        == "Automatic continue is on"
    )
    continue_removed(tg, mid)
    tg_quiet()
    assert deletes_for(tg.telegram, mid) == []


# =============================================================================
# D18 (Property): Topic routing and lazy topic creation
# =============================================================================

_TOPIC_NAMES = ("Questions", "Approvals", "Alerts", "Agent alerts")
_ROUTABLE_KINDS = tuple(ALERT_SPECS.keys())


@given(
    missing_topics=st.frozensets(st.sampled_from(_TOPIC_NAMES)),
    selected_kinds=st.lists(st.sampled_from(_ROUTABLE_KINDS), min_size=1, max_size=8),
)
def test_d18_property_topic_routing_and_lazy_topic_creation(
    missing_topics, selected_kinds
):
    """D18: For any subset of alert kinds and any initial topics dict missing any subset of the 4 topics, agent_alert
    resolves to 'Agent alerts', all 12 monitoring kinds resolve to 'Alerts', only actually needed missing topics are
    created, no topic is created twice, and pre-existing topic IDs are never overwritten."""
    preexisting = {
        name: 1000 + i
        for i, name in enumerate(_TOPIC_NAMES)
        if name not in missing_topics
    }

    async def scenario():
        with _inproc_telegram(
            topics=preexisting, fast_backoff=0.001, send_seconds=0.0
        ) as (server, telegram, fake):
            sid = _seed_session(server, "w1", sid="sid-w1")
            _seed_session(server, "w2", sid="sid-w2")
            for kind in _ROUTABLE_KINDS:
                telegram.state["kinds"][kind] = True

            needed_topics: set[str] = set()
            for idx, kind in enumerate(selected_kinds, start=1):
                spec = ALERT_SPECS[kind]
                if kind == "agent_alert":
                    assert spec.telegram_topic == "Agent alerts"
                elif kind in MONITORING_KINDS:
                    assert spec.telegram_topic == "Alerts"
                before_q = len(telegram.queue)
                ev = _make_event_for_kind(server, kind, sid, idx)
                telegram.notify(ev)
                if len(telegram.queue) > before_q:
                    needed_topics.add(spec.telegram_topic)

            await _drain_queue(telegram)

            created_names = [c["params"]["name"] for c in fake.of("createForumTopic")]
            assert len(created_names) == len(set(created_names)), created_names
            expected_created = needed_topics - preexisting.keys()
            assert set(created_names) == expected_created, (
                created_names,
                expected_created,
                selected_kinds,
            )
            for name, tid in preexisting.items():
                assert telegram.state["topics"][name] == tid
            for params, _ in fake.delivered:
                assert params["message_thread_id"] in set(
                    telegram.state["topics"].values()
                )

    asyncio.run(scenario())


# =============================================================================
# D19 (Property): Reconciliation and deletion state machine
# =============================================================================

_FAMILIES = (
    "ask_user",
    "permission",
    "driver_question",
    "driver_secret",
    "ask_tool",
    "manager",
    "manager_legacy",
    "secret_request",
)
_OUTCOME_SPECS = (
    ("ok", 0),
    ("refuse_400", 0),
    ("refuse_403", 0),
    ("not_found", 0),
    ("transient_1", 1),
    ("transient_3", 3),
    ("transient_4", 4),
    ("transient_5", 5),
)
_TRANSIENT_ERRORS = (500, 429, "drop")


@st.composite
def _card_scenario(draw):
    cards = draw(
        st.lists(
            st.tuples(
                st.sampled_from(_FAMILIES),
                st.booleans(),
                st.sampled_from(("board", "telegram", "cancel")),
                st.sampled_from(_OUTCOME_SPECS),
                st.lists(st.sampled_from(_TRANSIENT_ERRORS), min_size=5, max_size=5),
            ),
            min_size=1,
            max_size=6,
        )
    )
    secret_val = draw(st.from_regex(r"SECRET_[A-Z0-9]{8,16}", fullmatch=True))
    return cards, secret_val


@given(scenario=_card_scenario())
def test_d19_property_reconciliation_and_deletion_state_machine(scenario):
    """D19: Across generated combinations of open/closed cards from all 6 families, closure sources, secret strings,
    and scripted deleteMessage outcomes (200, 400 refused, 400 not found, 403, k transient errors with 0 <= k <= 5),
    every closed card makes 1..1+DELETE_RETRIES deleteMessage calls, succeeds/not-found makes zero edits, refusal or
    exhausted retries falls back to exactly one closed-state edit, open cards are untouched, and zero secrets leak."""
    cards, secret_val = scenario

    async def run():
        with _inproc_telegram(fast_backoff=0.001, send_seconds=0.0) as (
            server,
            telegram,
            fake,
        ):
            w_sid = _seed_session(server, "w1", sid="sid-w1")
            m_sid = _seed_session(server, "mgr", sid="sid-mgr", role="manager")

            tracked = []
            ignored_reply_mids: list[int] = []
            for idx, (
                family,
                is_closed,
                source,
                (outcome_kind, k_transient),
                transient_seq,
            ) in enumerate(cards, start=1):
                before = len(fake.delivered)
                if family == "ask_user":
                    qid = f"qp{idx}"
                    server.log.append(
                        {
                            "type": "user_question",
                            "id": qid,
                            "session": w_sid,
                            "question": f"Ask {idx}?",
                            "options": ["Yes", "No"],
                            "multi": False,
                            "ts": _ts(idx),
                        }
                    )
                    ev = {
                        "type": "user_alert",
                        "id": f"ua-ask-{idx}",
                        "kind": "question",
                        "session": w_sid,
                        "text": f"Ask {idx}?",
                        "data": {
                            "source": "flotilla",
                            "question_id": qid,
                            "question": f"Ask {idx}?",
                            "options": ["Yes", "No"],
                        },
                        "ts": _ts(idx),
                    }
                    server.log.append(ev)
                    telegram.notify(ev)
                    await _drain_queue(telegram)
                    mid = fake.delivered[before][1]
                    close_meta = ("ask_user", qid, ev["id"])
                elif family in ("permission", "driver_question", "driver_secret"):
                    dqid = f"dq-{idx}"
                    is_sec = family == "driver_secret"
                    q_ev = {
                        "id": dqid,
                        "kind": "permission" if family == "permission" else "question",
                        "tool": "Bash"
                        if family == "permission"
                        else "requestUserInput",
                        "tool_use_id": f"tu-{idx}",
                        "questions": [
                            {
                                "question": f"Driver {idx}?",
                                "options": [{"label": "Allow"}, {"label": "Deny"}]
                                if family == "permission"
                                else [],
                                "isSecret": is_sec,
                            }
                        ],
                    }
                    alert = alerts.ensure_driver_question_alert(server, w_sid, q_ev)
                    a_ev = next(
                        e
                        for e in reversed(server.log.events)
                        if e.get("id") == alert["id"]
                    )
                    telegram.notify(a_ev)
                    await _drain_queue(telegram)
                    mid = fake.delivered[before][1]
                    close_meta = (family, dqid, alert["id"])
                elif family == "ask_tool":
                    tuid = f"toolu-{idx}"
                    ev = {
                        "type": "user_alert",
                        "id": f"ua-at-{idx}",
                        "kind": "question",
                        "session": w_sid,
                        "text": f"AskTool {idx}?",
                        "data": {
                            "tool_use_id": tuid,
                            "questions": [
                                {
                                    "question": f"AskTool {idx}?",
                                    "options": [{"label": "A"}],
                                }
                            ],
                        },
                        "ts": _ts(idx),
                    }
                    server.log.append(ev)
                    telegram.notify(ev)
                    await _drain_queue(telegram)
                    mid = fake.delivered[before][1]
                    close_meta = ("ask_tool", tuid, ev["id"])
                elif family in ("manager", "manager_legacy"):
                    rid = f"ma-{idx}"
                    aid = f"ua-ma-{idx}"
                    server.log.append(
                        {
                            "type": "manager_action_requested",
                            "id": rid,
                            "alert_id": aid,
                            "kind": "session_start",
                            "manager": m_sid,
                            "manager_name": "mgr",
                            "input": {"name": f"w-{idx}"},
                            "ts": _ts(idx),
                        }
                    )
                    ev = {
                        "type": "user_alert",
                        "id": aid,
                        "kind": "session_start",
                        "session": m_sid,
                        "text": f"Start {idx}",
                        "data": _session_start_data(rid, f"w-{idx}", f"Start {idx}"),
                        "ts": _ts(idx),
                    }
                    server.log.append(ev)
                    if family == "manager_legacy":
                        mid = 8000 + idx
                        telegram.state["manager_cards"][rid] = mid
                    else:
                        telegram.notify(ev)
                        await _drain_queue(telegram)
                        mid = fake.delivered[before][1]
                    close_meta = (family, rid, aid)
                else:
                    ev = _make_event_for_kind(server, "secret_request", w_sid, idx)
                    telegram.notify(ev)
                    await _drain_queue(telegram)
                    mid = fake.delivered[before][1]
                    reply_msg = fake.message(CHAT, secret_val, reply_to=mid)["message"]
                    await telegram.reply(reply_msg)
                    ignored_reply_mids.append(reply_msg["message_id"])
                    close_meta = (
                        "secret_request",
                        ev["data"]["secret_request_id"],
                        ev["id"],
                    )

                if outcome_kind == "refuse_400":
                    fake.delete_always[mid] = (
                        400,
                        "Bad Request: message can't be deleted",
                    )
                elif outcome_kind == "refuse_403":
                    fake.delete_always[mid] = (
                        403,
                        "Forbidden: message can't be deleted",
                    )
                elif outcome_kind == "not_found":
                    fake.delete_always[mid] = (
                        400,
                        "Bad Request: message to delete not found",
                    )
                elif outcome_kind.startswith("transient_"):
                    fake.delete_script[mid] = list(transient_seq[:k_transient])

                tracked.append(
                    (
                        family,
                        mid,
                        is_closed,
                        outcome_kind,
                        k_transient,
                        source,
                        close_meta,
                    )
                )

            for idx, (family, mid, is_closed, _, _, source, close_meta) in enumerate(
                tracked, start=100
            ):
                if not is_closed:
                    continue
                fam, item_id, alert_id = close_meta
                if fam == "ask_user":
                    if source == "cancel":
                        ev = {
                            "type": "user_question_dismissed",
                            "id": item_id,
                            "ts": _ts(idx),
                        }
                    else:
                        ev = {
                            "type": "user_answer",
                            "id": item_id,
                            "answer": "Yes",
                            "ts": _ts(idx),
                        }
                        if source == "telegram":
                            ev["telegram_message"] = {
                                "chat_id": CHAT,
                                "message_id": mid,
                            }
                    server.log.append(ev)
                    telegram.notify(ev)
                elif fam in ("permission", "driver_question", "driver_secret"):
                    if fam == "driver_secret" and source == "telegram":
                        reply_msg = fake.message(CHAT, secret_val, reply_to=mid)[
                            "message"
                        ]
                        await telegram.reply(reply_msg)
                        ignored_reply_mids.append(reply_msg["message_id"])
                    with _dispatch_events(server, telegram):
                        if source == "cancel":
                            alerts.resolve_driver_question_alert(
                                server, w_sid, item_id, reason="cancelled"
                            )
                        else:
                            ans = (
                                None
                                if fam == "driver_secret"
                                else ("Allow" if fam == "permission" else "Yes")
                            )
                            kw: dict = {"reason": "answered", "answer": ans}
                            if source == "telegram":
                                kw["telegram_message"] = {
                                    "chat_id": CHAT,
                                    "message_id": mid,
                                }
                            alerts.resolve_driver_question_alert(
                                server, w_sid, item_id, **kw
                            )
                elif fam == "ask_tool":
                    reason = "cancelled" if source == "cancel" else "answered"
                    kw = {"reason": reason}
                    if reason == "answered":
                        kw["answer"] = "A"
                        if source == "telegram":
                            kw["telegram_message"] = {
                                "chat_id": CHAT,
                                "message_id": mid,
                            }
                    with _dispatch_events(server, telegram):
                        alerts.resolve_ask_tool_alert(server, w_sid, item_id, **kw)
                elif fam in ("manager", "manager_legacy"):
                    dec = {
                        "type": "manager_action_decided",
                        "id": item_id,
                        "decision": "deny" if source == "cancel" else "allow",
                        "ts": _ts(idx),
                    }
                    if source == "telegram" and fam == "manager":
                        telegram.state["manager_cards"][item_id][
                            "decided_on_telegram"
                        ] = True
                    server.log.append(dec)
                    telegram.notify(dec)
                elif fam == "secret_request":
                    if source == "cancel":
                        ev = {
                            "type": "user_alert_resolved",
                            "id": alert_id,
                            "ts": _ts(idx),
                        }
                        server.log.append(ev)
                        telegram.notify(ev)
                    elif source == "telegram":
                        ev = {
                            "type": "secret_declined",
                            "id": item_id,
                            "session": w_sid,
                            "name": f"key_{idx}",
                            "label": f"Secret {idx}",
                            "env_var": f"KEY_{idx}",
                            "reason": "no",
                            "ts": _ts(idx),
                        }
                        server.log.append(ev)
                        telegram.notify(ev)
                    else:
                        with _dispatch_events(server, telegram):
                            secret_requests.provide(
                                server, item_id, secret_val, write_target_file=False
                            )

            await _drain_queue(telegram)

            for family, mid, is_closed, outcome_kind, k_transient, _, _ in tracked:
                dels = deletes_for(fake, mid)
                edits = [
                    c
                    for c in fake.of("editMessageText")
                    if c["params"]["message_id"] == mid
                ]
                rm_edits = [
                    c
                    for c in fake.of("editMessageReplyMarkup")
                    if c["params"]["message_id"] == mid
                ]
                if not is_closed:
                    assert dels == [], (family, mid, dels)
                    assert edits == [] and rm_edits == [], (
                        family,
                        mid,
                        edits,
                        rm_edits,
                    )
                    continue

                assert 1 <= len(dels) <= 1 + DELETE_RETRIES, (
                    family,
                    outcome_kind,
                    k_transient,
                    len(dels),
                )
                if outcome_kind in ("ok", "not_found") or (
                    outcome_kind.startswith("transient_")
                    and k_transient <= DELETE_RETRIES
                ):
                    assert edits == [] and rm_edits == [], (
                        family,
                        outcome_kind,
                        k_transient,
                        edits,
                        rm_edits,
                    )
                else:
                    if family == "manager_legacy":
                        assert len(rm_edits) == 1 and edits == [], (
                            family,
                            outcome_kind,
                            rm_edits,
                            edits,
                        )
                    else:
                        assert len(edits) == 1 and rm_edits == [], (
                            family,
                            outcome_kind,
                            edits,
                            rm_edits,
                        )
                        assert _reply_markup_of(edits[0]) == {"inline_keyboard": []}

            for rmid in ignored_reply_mids:
                assert deletes_for(fake, rmid) == [], (rmid, deletes_for(fake, rmid))

            outbound = [
                c
                for c in fake.calls
                if c["method"]
                in (
                    "sendMessage",
                    "editMessageText",
                    "deleteMessage",
                    "editMessageReplyMarkup",
                )
            ]
            assert secret_val not in json.dumps(outbound)
            assert secret_val not in json.dumps(server.log.events)

    asyncio.run(run())


# =============================================================================
# D20: Documentation updated without long dashes
# =============================================================================


def test_d20_docs_updated_for_four_topics_tidy_delete_secret_cards_and_no_long_dashes():
    """D20: docs/behaviour.md, docs/design.md, docs/api.md, and docs/guides/auth-and-remote.md document the 4 forum
    topics (Questions, Approvals, Alerts, Agent alerts), tidy deletion + fallback edit, and secret_cards in
    state/telegram.json, with no long dashes (U+2014 or U+2013) in the updated Telegram documentation."""
    behaviour = (REPO / "docs/behaviour.md").read_text(encoding="utf-8")
    design = (REPO / "docs/design.md").read_text(encoding="utf-8")
    api = (REPO / "docs/api.md").read_text(encoding="utf-8")
    guide = (REPO / "docs/guides/auth-and-remote.md").read_text(encoding="utf-8")

    for name, doc in (
        ("docs/behaviour.md", behaviour),
        ("docs/design.md", design),
        ("docs/guides/auth-and-remote.md", guide),
    ):
        for topic in ("Questions", "Approvals", "Alerts", "Agent alerts"):
            assert topic in doc, (name, topic)
        lower = doc.lower()
        assert "delete" in lower and ("fallback" in lower or "edit" in lower), name

    assert "secret_cards" in api, (
        "docs/api.md must document secret_cards in state/telegram.json"
    )
    assert "secret_cards" in design, "docs/design.md must document secret_cards"

    for name, doc in (
        ("docs/behaviour.md", behaviour),
        ("docs/design.md", design),
        ("docs/api.md", api),
        ("docs/guides/auth-and-remote.md", guide),
    ):
        for line in doc.splitlines():
            if "Agent alerts" in line or "secret_cards" in line:
                assert "\u2014" not in line and "\u2013" not in line, (name, line)
