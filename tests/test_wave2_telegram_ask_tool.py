"""Tests for specs/backend-ops-wave2.md (D5-D8, D8b): Telegram interactive Claude AskUserQuestion & board-side button sync."""

from __future__ import annotations

import json

import pytest
from board_fixtures import assistant, at, tool_use, usage
from codex_fake import codex_id, codex_op, install_codex_fake, release as codex_release, requests as codex_requests
from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, now_ts, post
from mcp_fixtures import mcp_session
from night_helpers import edge, seed_events
from sdk_fixtures import result_files, sdk_new
from telegram_fixtures import CHAT, buttons
from test_manager_start_session import (
    MINIMAL,
    PEERS,
    START,
    WORKERS,
    decide as decide_manager,
    manager as make_manager,
    policy as manager_policy,
    terminal as manager_terminal,
)
from test_overdue_actions import _make_app
from test_starred import add_session
from test_telegram import (
    OTHER_PROMPT,
    QUESTION_CAP,
    REPLY_HINT,
    TG_WAIT,
    answers as user_answers,
    ask_bot,
    board_link,
    deletes_for,
    delivered_id,
    edited_to,
    expect_edit,
    keyboard,
    link,
    mark_closed,
    markup_of,
    press_other,
    processed,
    prompts,
    question_message,
    saved_card,
    start_tg,
    tg,  # noqa: F401
    tg_quiet,
    wait_sent,
)

from flotilla.coordination import alerts
from flotilla.safety import telegram as tg_mod, telegram_commands

SINGLE_LAYOUT_QUESTION = [
    {
        "question": "Which layout?",
        "header": "Layout",
        "multiSelect": False,
        "options": [
            {"label": "Table", "description": "A click opens it"},
            {"label": "Side by side"},
        ],
    }
]

TWO_QUESTIONS = [
    {
        "question": "Which layout?",
        "header": "Layout",
        "multiSelect": False,
        "options": [
            {"label": "Table", "description": "A click opens it"},
            {"label": "Side by side"},
        ],
    },
    {
        "question": "Which checks?",
        "header": "Checks",
        "multiSelect": True,
        "options": [
            {"label": "Lint"},
            {"label": "Tests"},
        ],
    },
]


def _ask_tool_answers_from_sdk(flotilla, sid: str, before_count: int) -> dict | None:
    """Return updatedInput.answers from the newly completed fake SDK ask result file, or None."""
    files = sorted(result_files(flotilla, sid))
    if len(files) <= before_count:
        return None
    for path in files[before_count:]:
        payload = json.loads(path.read_text())
        resp = payload.get("response") or {}
        updated = resp.get("updatedInput") or {}
        if "answers" in updated:
            return updated["answers"]
    return None


def _callback_text(fake, update) -> str | None:
    cb_id = update["callback_query"]["id"]
    calls = wait_for(
        lambda: [c for c in fake.of("answerCallbackQuery") if c["params"].get("callback_query_id") == cb_id],
        TG_WAIT,
        0.03,
    )
    assert calls, fake.of("answerCallbackQuery")
    return calls[0]["params"].get("text")


def _reply_markup_clears_for(fake, mid: int, *, after: int = 0) -> list[dict]:
    return [
        c
        for c in fake.of("editMessageReplyMarkup")[after:]
        if int(c["params"].get("message_id", -1)) == mid
        and markup_of(c["params"]) == {"inline_keyboard": []}
    ]


def _ask_alert(flotilla, tool_use_id: str) -> dict | None:
    return next(
        (
            e
            for e in events_of(flotilla, "user_alert")
            if e.get("kind") == "question"
            and (e.get("data") or {}).get("tool_use_id") == tool_use_id
            and (e.get("data") or {}).get("source") is None
        ),
        None,
    )


def _resolution_for(flotilla, alert_id: str) -> dict | None:
    return next(
        (e for e in events_of(flotilla, "user_alert_resolved") if e.get("id") == alert_id),
        None,
    )


def _tg_state(flotilla) -> dict:
    return json.loads((flotilla.state / "telegram.json").read_text())


def _expect_edit_explicit_empty_keyboard(fake, mid: int, expected_text: str) -> None:
    """Assert editMessageText sets exact text and explicit reply_markup: {'inline_keyboard': []}."""
    assert wait_for(lambda: expected_text in edited_to(fake, mid), TG_WAIT, 0.05), edited_to(fake, mid)
    edits = [c for c in fake.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid]
    matching = [c for c in edits if c["params"].get("text") == expected_text]
    assert matching, edits
    assert matching[-1]["params"]["chat_id"] == CHAT
    assert markup_of(matching[-1]["params"]) == {"inline_keyboard": []}, matching[-1]["params"]


# ---- Unit tests for D5/D8 interface helpers


def test_d8_unit_ask_tool_question_resolve_and_open_questions(tmp_path, monkeypatch):
    """D8: ask_tool_question, resolve_ask_tool_alert, and open_ask_tool_questions distinguish SDK vs legacy screen sessions."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    sdk_bid, _ = add_session(server, tmp_path, "w1", kind="sdk", driver="claude", running=True)
    scr_bid, _ = add_session(server, tmp_path, "leg1", kind="screen", driver="claude", running=True)

    alert_sdk = {
        "type": "user_alert",
        "id": "ua-sdk-1",
        "kind": "question",
        "session": sdk_bid,
        "text": "Which layout?",
        "data": {"tool_use_id": "toolu_u1", "questions": SINGLE_LAYOUT_QUESTION},
        "ts": "2026-12-25T10:00:00.000Z",
    }
    alert_scr = {
        "type": "user_alert",
        "id": "ua-scr-1",
        "kind": "question",
        "session": scr_bid,
        "text": "Which layout?",
        "data": {"tool_use_id": "toolu_scr1", "questions": SINGLE_LAYOUT_QUESTION},
        "ts": "2026-12-25T10:00:01.000Z",
    }
    alert_flotilla = {
        "type": "user_alert",
        "id": "ua-flt-1",
        "kind": "question",
        "session": sdk_bid,
        "text": "Flotilla ask_user?",
        "data": {"source": "flotilla", "question_id": "q1", "question": "Flotilla ask_user?", "options": ["A"]},
        "ts": "2026-12-25T10:00:02.000Z",
    }
    for ev in (alert_sdk, alert_scr, alert_flotilla):
        server.log.append(ev)

    meta_sdk = tg_mod.ask_tool_question(server, alert_sdk)
    assert meta_sdk is not None
    assert meta_sdk["id"] == "toolu_u1"
    assert meta_sdk["session_id"] == sdk_bid
    assert meta_sdk["alert_id"] == "ua-sdk-1"
    assert len(meta_sdk["questions"]) == 1

    assert tg_mod.ask_tool_question(server, alert_scr) is None
    assert tg_mod.ask_tool_question(server, alert_flotilla) is None

    open_qs = telegram_commands.open_ask_tool_questions(server)
    assert len(open_qs) == 1, open_qs
    sess_name, prompt = open_qs[0]
    assert sess_name == "w1"
    assert prompt["id"] == "toolu_u1"

    origin = {"chat_id": CHAT, "message_id": 1005}
    resolved = alerts.resolve_ask_tool_alert(
        server,
        sdk_bid,
        "toolu_u1",
        reason="answered",
        answer="Table",
        telegram_message=origin,
    )
    assert resolved is True
    assert alerts.resolve_ask_tool_alert(server, sdk_bid, "toolu_u1", reason="answered", answer="Table") is False
    assert telegram_commands.open_ask_tool_questions(server) == []

    res_evs = [e for e in server.log.events if e.get("type") == "user_alert_resolved" and e.get("id") == "ua-sdk-1"]
    assert len(res_evs) == 1
    assert res_evs[0]["resolution"] == {
        "reason": "answered",
        "answer": "Table",
        "telegram_message": origin,
    }


# ---- D5: Single-question AskUserQuestion card with numbered buttons and Other


@needs_screen
def test_d5_single_question_card_buttons_tap_answers_and_edits(tg):
    """D5: 1-question AskUserQuestion sends exact text + numbered buttons + Other (no Dismiss), tapping '0' answers SDK, resolves alert with origin, acks callback, and edits card."""
    start_tg(tg)
    link(tg)
    n, _, client = mcp_session(tg, name="w1")
    before_s = len(tg.telegram.sent(CHAT))
    before_r = len(result_files(tg, client.sid))

    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_q1", "questions": SINGLE_LAYOUT_QUESTION}, wait=False)
    [call] = wait_sent(tg.telegram, lambda t: "Which layout?" in t, timeout=TG_WAIT, after=before_s)
    mid = delivered_id(tg.telegram, lambda t: "Which layout?" in t)
    saved_card(tg, mid)

    assert call["params"]["message_thread_id"] == 101
    expected_text = (
        f"[question] {n}\n"
        "Which layout?\n\n"
        "1. Table — A click opens it\n"
        "2. Side by side\n\n"
        f"{board_link(tg, n)}\n\n"
        f"{REPLY_HINT}"
    )
    assert call["params"]["text"] == expected_text
    assert markup_of(call["params"]) == {
        "inline_keyboard": [
            [{"text": "1", "callback_data": "0"}, {"text": "2", "callback_data": "1"}],
            [{"text": "Other", "callback_data": "other"}],
        ]
    }
    assert "Dismiss" not in dict(buttons(call))

    alert = wait_for(lambda: _ask_alert(tg, "toolu_q1"), TG_WAIT, 0.03)
    assert alert is not None

    update = tg.telegram.press(CHAT, mid, "0")
    sdk_answers = wait_for(lambda: _ask_tool_answers_from_sdk(tg, client.sid, before_r), TG_WAIT, 0.05)
    assert sdk_answers == {"Which layout?": "Table"}

    res = wait_for(lambda: _resolution_for(tg, alert["id"]), TG_WAIT, 0.03)
    assert res is not None
    assert res["resolution"] == {
        "reason": "answered",
        "answer": "Table",
        "telegram_message": {"chat_id": CHAT, "message_id": mid},
    }

    cb_id = update["callback_query"]["id"]
    assert wait_for(
        lambda: [c for c in tg.telegram.of("answerCallbackQuery") if c["params"].get("callback_query_id") == cb_id],
        TG_WAIT,
        0.03,
    )

    _expect_edit_explicit_empty_keyboard(tg.telegram, mid, expected_text + "\n\nAnswered: Table")


@needs_screen
def test_d5_keyboard_layout_12_options_and_zero_options_and_3500_cap(tg):
    """D5: 12 options list all 12 with buttons 1-10 (5 per row) + Other (no Dismiss); 0 options has no reply_markup; >3500 chars fits cleanly."""
    start_tg(tg)
    link(tg)
    n, _, client = mcp_session(tg, name="w1")

    # 1. 12 options -> 5 per row, max 10 buttons + Other, no Dismiss
    opts12 = [{"label": f"Choice {i}"} for i in range(1, 13)]
    before = len(tg.telegram.sent(CHAT))
    tg.sdk_op(
        client.sid,
        {"op": "ask", "tool_use_id": "toolu_12", "questions": [{"question": "Pick twelve?", "options": opts12}]},
        wait=False,
    )
    [call12] = wait_sent(tg.telegram, lambda t: "Pick twelve?" in t, timeout=TG_WAIT, after=before)
    assert "12. Choice 12" in call12["params"]["text"]
    assert keyboard(call12) == [
        ["1", "2", "3", "4", "5"],
        ["6", "7", "8", "9", "10"],
        ["Other"],
    ]
    assert post(tg, f"/api/sessions/{n}/questions/toolu_12/answer", {"answers": {"Pick twelve?": "Choice 1"}})[0] == 200
    assert wait_for(lambda: tg.board()["sessions"][n]["status"] == "idle", TG_WAIT, 0.05)

    # 2. 0 options -> no reply_markup
    before0 = len(tg.telegram.sent(CHAT))
    tg.sdk_op(
        client.sid,
        {"op": "ask", "tool_use_id": "toolu_0", "questions": [{"question": "Freeform prompt?", "options": []}]},
        wait=False,
    )
    [call0] = wait_sent(tg.telegram, lambda t: "Freeform prompt?" in t, timeout=TG_WAIT, after=before0)
    assert "reply_markup" not in call0["params"]
    assert board_link(tg, n) in call0["params"]["text"]
    assert REPLY_HINT in call0["params"]["text"]
    assert post(tg, f"/api/sessions/{n}/questions/toolu_0/answer", {"answers": {"Freeform prompt?": "custom"}})[0] == 200
    assert wait_for(lambda: tg.board()["sessions"][n]["status"] == "idle", TG_WAIT, 0.05)

    # 3. >3500 chars -> capped to QUESTION_CAP (3500) ending with board link + hint, keeping buttons
    long_q = "Huge layout " + "".join(f"w{i:04d}" for i in range(800))
    before_cap = len(tg.telegram.sent(CHAT))
    tg.sdk_op(
        client.sid,
        {
            "op": "ask",
            "tool_use_id": "toolu_cap",
            "questions": [{"question": long_q, "options": [{"label": "Table"}, {"label": "Side by side"}]}],
        },
        wait=False,
    )
    [call_cap] = wait_sent(tg.telegram, lambda t: "Huge layout" in t, timeout=TG_WAIT, after=before_cap)
    text_cap = call_cap["params"]["text"]
    assert len(text_cap) == QUESTION_CAP
    assert text_cap.startswith(f"[question] {n}\n")
    assert text_cap.endswith(f"\n\n{board_link(tg, n)}\n\n{REPLY_HINT}")
    assert keyboard(call_cap) == [["1", "2"], ["Other"]]
    assert post(tg, f"/api/sessions/{n}/questions/toolu_cap/answer", {"answers": {long_q: "Table"}})[0] == 200


# ---- D6: Other ForceReply and direct text reply, including / answers and whitespace ignore


@needs_screen
def test_d6_other_force_reply_and_whitespace_ignored(tg):
    """D6: tapping 'other' sends force_reply prompt linked to card; whitespace reply ignored; 'Grid' submits answer and edits original card."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, name="w1")
    before_s = len(tg.telegram.sent(CHAT))
    before_r = len(result_files(tg, client.sid))

    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_other", "questions": SINGLE_LAYOUT_QUESTION}, wait=False)
    [call] = wait_sent(tg.telegram, lambda t: "Which layout?" in t, timeout=TG_WAIT, after=before_s)
    mid = delivered_id(tg.telegram, lambda t: "Which layout?" in t)
    saved_card(tg, mid)
    alert = wait_for(lambda: _ask_alert(tg, "toolu_other"), TG_WAIT, 0.03)
    assert alert is not None

    before_p = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    press_other(tg, call, mid)
    assert wait_for(lambda: prompts(tg.telegram, after=before_p), TG_WAIT, 0.03)
    [prompt] = prompts(tg.telegram, after=before_p)
    params = prompt["params"]
    reply_to = params.get("reply_parameters")
    reply_to = json.loads(reply_to) if isinstance(reply_to, str) else reply_to
    assert params["text"] == f"{OTHER_PROMPT}Which layout?"
    assert reply_to == {"message_id": mid}
    assert markup_of(params)["force_reply"] is True

    prompt_mid = delivered_id(tg.telegram, lambda t: t.startswith(OTHER_PROMPT), after=before_d)
    saved_card(tg, prompt_mid)

    # Whitespace-only reply is ignored without answering
    processed(tg.telegram, tg.telegram.message(CHAT, "   \n\t  ", reply_to=prompt_mid))
    tg_quiet()
    assert _ask_tool_answers_from_sdk(tg, client.sid, before_r) is None
    assert _resolution_for(tg, alert["id"]) is None

    # Real reply "Grid" submits answer, resolves alert, edits original card (not prompt)
    tg.telegram.message(CHAT, "Grid", reply_to=prompt_mid)
    sdk_answers = wait_for(lambda: _ask_tool_answers_from_sdk(tg, client.sid, before_r), TG_WAIT, 0.05)
    assert sdk_answers == {"Which layout?": "Grid"}
    assert wait_for(lambda: _resolution_for(tg, alert["id"]), TG_WAIT, 0.03) is not None
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid, call["params"]["text"] + "\n\nAnswered: Grid")
    assert edited_to(tg.telegram, prompt_mid) == []


@needs_screen
def test_d6_direct_reply_with_slash_not_intercepted_as_command(tg):
    """D6: replying directly to the original AskUserQuestion card with '/custom/path' answers the question instead of running a bot command."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, name="w1")
    before_s = len(tg.telegram.sent(CHAT))
    before_r = len(result_files(tg, client.sid))

    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_slash", "questions": SINGLE_LAYOUT_QUESTION}, wait=False)
    [call] = wait_sent(tg.telegram, lambda t: "Which layout?" in t, timeout=TG_WAIT, after=before_s)
    mid = delivered_id(tg.telegram, lambda t: "Which layout?" in t)
    saved_card(tg, mid)
    alert = wait_for(lambda: _ask_alert(tg, "toolu_slash"), TG_WAIT, 0.03)
    assert alert is not None

    before_reply = len(tg.telegram.sent(CHAT))
    tg.telegram.message(CHAT, "/custom/path", reply_to=mid)
    sdk_answers = wait_for(lambda: _ask_tool_answers_from_sdk(tg, client.sid, before_r), TG_WAIT, 0.05)
    assert sdk_answers == {"Which layout?": "/custom/path"}
    assert wait_for(lambda: _resolution_for(tg, alert["id"]), TG_WAIT, 0.03) is not None
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid, call["params"]["text"] + "\n\nAnswered: /custom/path")
    tg_quiet()
    assert not any("/help" in c["params"].get("text", "") for c in tg.telegram.sent(CHAT)[before_reply:])


# ---- D7: Multi-question AskUserQuestion sequential flow


@needs_screen
def test_d7_multi_question_sequential_flow_and_double_tap(tg):
    """D7: 2-question AskUserQuestion sends 1/2, stores partial answer in telegram.json, edits 1/2, sends 2/2, blocks double-tap on 1/2, and submits all answers on 2/2."""
    start_tg(tg)
    link(tg)
    n, _, client = mcp_session(tg, name="w1")
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    before_r = len(result_files(tg, client.sid))

    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_multi1", "questions": TWO_QUESTIONS}, wait=False)
    [call1] = wait_sent(tg.telegram, lambda t: "[question 1/2]" in t, timeout=TG_WAIT, after=before_s)
    mid1 = delivered_id(tg.telegram, lambda t: "[question 1/2]" in t, after=before_d)
    saved_card(tg, mid1)
    alert = wait_for(lambda: _ask_alert(tg, "toolu_multi1"), TG_WAIT, 0.03)
    assert alert is not None

    assert call1["params"]["message_thread_id"] == 101
    assert call1["params"]["text"] == (
        f"[question 1/2] {n}\n"
        "Which layout?\n\n"
        "1. Table — A click opens it\n"
        "2. Side by side\n\n"
        f"{board_link(tg, n)}\n\n"
        f"{REPLY_HINT}"
    )
    assert keyboard(call1) == [["1", "2"], ["Other"]]

    # Answer Q1 via button "1" ("Side by side")
    after_q1_s = len(tg.telegram.sent(CHAT))
    after_q1_d = len(tg.telegram.delivered)
    tg.telegram.press(CHAT, mid1, "1")

    [call2] = wait_sent(tg.telegram, lambda t: "[question 2/2]" in t, timeout=TG_WAIT, after=after_q1_s)
    mid2 = delivered_id(tg.telegram, lambda t: "[question 2/2]" in t, after=after_q1_d)
    saved_card(tg, mid2)

    assert _tg_state(tg).get("ask_tool_answers", {}).get(alert["id"]) == {"Which layout?": "Side by side"}
    assert _ask_tool_answers_from_sdk(tg, client.sid, before_r) is None
    assert _resolution_for(tg, alert["id"]) is None
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid1, call1["params"]["text"] + "\n\nAnswered: Side by side")

    assert call2["params"]["message_thread_id"] == 101
    assert call2["params"]["text"] == (
        f"[question 2/2] {n}\n"
        "Which checks?\n\n"
        "1. Lint\n"
        "2. Tests\n\n"
        f"{board_link(tg, n)}\n\n"
        f"{REPLY_HINT}"
    )
    assert keyboard(call2) == [["1", "2"], ["Other"]]

    # Double-tapping card 1/2 replies "Already answered", does not send another 2/2, and clears buttons via editMessageReplyMarkup
    before_dup = len(tg.telegram.sent(CHAT))
    before_rm = len(tg.telegram.of("editMessageReplyMarkup"))
    dup_upd = tg.telegram.press(CHAT, mid1, "0")
    assert _callback_text(tg.telegram, dup_upd) == "Already answered"
    assert wait_for(lambda: _reply_markup_clears_for(tg.telegram, mid1, after=before_rm), TG_WAIT, 0.03)
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT)[before_dup:] if "[question 2/2]" in c["params"].get("text", "")] == []

    # Answer Q2 via button "0" ("Lint") -> submits BOTH answers in one control.answer_question call
    tg.telegram.press(CHAT, mid2, "0")
    sdk_answers = wait_for(lambda: _ask_tool_answers_from_sdk(tg, client.sid, before_r), TG_WAIT, 0.05)
    assert sdk_answers == {"Which layout?": "Side by side", "Which checks?": "Lint"}
    assert wait_for(lambda: _resolution_for(tg, alert["id"]), TG_WAIT, 0.03) is not None
    assert wait_for(
        lambda: any(
            t.startswith(call2["params"]["text"] + "\n\nAnswered: ") and "Lint" in t.split("\n\nAnswered: ", 1)[1]
            for t in edited_to(tg.telegram, mid2)
        ),
        TG_WAIT,
        0.05,
    ), edited_to(tg.telegram, mid2)
    edits_m2 = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid2]
    assert markup_of(edits_m2[-1]["params"]) == {"inline_keyboard": []}
    assert wait_for(lambda: alert["id"] not in _tg_state(tg).get("ask_tool_answers", {}), TG_WAIT, 0.03)


@needs_screen
def test_d7_multi_question_answered_via_other_and_reply(tg):
    """D7: 2-question flow works when Q1 is answered via direct reply and Q2 via Other ForceReply."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, name="w1")
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    before_r = len(result_files(tg, client.sid))

    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_multi2", "questions": TWO_QUESTIONS}, wait=False)
    [call1] = wait_sent(tg.telegram, lambda t: "[question 1/2]" in t, timeout=TG_WAIT, after=before_s)
    mid1 = delivered_id(tg.telegram, lambda t: "[question 1/2]" in t, after=before_d)
    saved_card(tg, mid1)

    after_q1_s = len(tg.telegram.sent(CHAT))
    after_q1_d = len(tg.telegram.delivered)
    tg.telegram.message(CHAT, "Cards", reply_to=mid1)

    [call2] = wait_sent(tg.telegram, lambda t: "[question 2/2]" in t, timeout=TG_WAIT, after=after_q1_s)
    mid2 = delivered_id(tg.telegram, lambda t: "[question 2/2]" in t, after=after_q1_d)
    saved_card(tg, mid2)
    expect_edit(tg.telegram, mid1, call1["params"]["text"] + "\n\nAnswered: Cards")

    before_p = len(tg.telegram.sent(CHAT))
    before_pd = len(tg.telegram.delivered)
    press_other(tg, call2, mid2)
    assert wait_for(lambda: prompts(tg.telegram, after=before_p), TG_WAIT, 0.03)
    prompt_mid = delivered_id(tg.telegram, lambda t: t.startswith(OTHER_PROMPT), after=before_pd)
    saved_card(tg, prompt_mid)
    tg.telegram.message(CHAT, "Lint, Tests", reply_to=prompt_mid)

    sdk_answers = wait_for(lambda: _ask_tool_answers_from_sdk(tg, client.sid, before_r), TG_WAIT, 0.05)
    assert sdk_answers == {"Which layout?": "Cards", "Which checks?": "Lint, Tests"}
    assert wait_for(
        lambda: any(
            t.startswith(call2["params"]["text"] + "\n\nAnswered: ")
            and "Lint, Tests" in t.split("\n\nAnswered: ", 1)[1]
            for t in edited_to(tg.telegram, mid2)
        ),
        TG_WAIT,
        0.05,
    ), edited_to(tg.telegram, mid2)
    edits_other2 = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid2]
    assert markup_of(edits_other2[-1]["params"]) == {"inline_keyboard": []}


# ---- D8: Board-side answer (edit in place), /questions, stale/cancelled cleanup, legacy non-SDK fallback


@needs_screen
def test_d8_board_answer_edits_card_in_place_clears_partial_and_stale_tap_clears_buttons(tg):
    """D8/D8b: board-side AskUserQuestion answer edits card in place with 'Answered on board: ...' & empty keyboard (no delete), clears ask_tool_answers, and stale tap clears buttons."""
    start_tg(tg)
    link(tg)
    n, _, client = mcp_session(tg, name="w1")

    # 1. Single-question answered on board -> exact "\n\nAnswered on board: Side by side" + empty keyboard, no deleteMessage
    before_s1 = len(tg.telegram.sent(CHAT))
    before_d1 = len(tg.telegram.delivered)
    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_brd1", "questions": SINGLE_LAYOUT_QUESTION}, wait=False)
    [call1] = wait_sent(tg.telegram, lambda t: "Which layout?" in t, timeout=TG_WAIT, after=before_s1)
    mid1 = delivered_id(tg.telegram, lambda t: "Which layout?" in t, after=before_d1)
    saved_card(tg, mid1)
    alert1 = wait_for(lambda: _ask_alert(tg, "toolu_brd1"), TG_WAIT, 0.03)
    assert alert1 is not None

    st, body = post(tg, f"/api/sessions/{n}/questions/toolu_brd1/answer", {"answers": {"Which layout?": "Side by side"}})
    assert st == 200, body
    res1 = wait_for(lambda: _resolution_for(tg, alert1["id"]), TG_WAIT, 0.03)
    assert res1 is not None and (res1.get("resolution") or {}).get("telegram_message") is None
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid1, call1["params"]["text"] + "\n\nAnswered on board: Side by side")
    assert deletes_for(tg.telegram, mid1) == []
    assert wait_for(lambda: tg.board()["sessions"][n]["status"] == "idle", TG_WAIT, 0.05)

    # Stale tap replies "Already answered" and clears buttons via editMessageReplyMarkup
    before_rm = len(tg.telegram.of("editMessageReplyMarkup"))
    stale_ans = tg.telegram.press(CHAT, mid1, "0")
    assert _callback_text(tg.telegram, stale_ans) == "Already answered"
    assert wait_for(lambda: _reply_markup_clears_for(tg.telegram, mid1, after=before_rm), TG_WAIT, 0.03)

    # 2. Multi-question with partial Q1 answered in Telegram, then board answers both -> edits Q2 card in place, clears ask_tool_answers
    before_s2 = len(tg.telegram.sent(CHAT))
    before_d2 = len(tg.telegram.delivered)
    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_brd2", "questions": TWO_QUESTIONS}, wait=False)
    wait_sent(tg.telegram, lambda t: "[question 1/2]" in t, timeout=TG_WAIT, after=before_s2)
    mid_q1 = delivered_id(tg.telegram, lambda t: "[question 1/2]" in t, after=before_d2)
    saved_card(tg, mid_q1)
    alert2 = wait_for(lambda: _ask_alert(tg, "toolu_brd2"), TG_WAIT, 0.03)
    assert alert2 is not None

    after_q1_s = len(tg.telegram.sent(CHAT))
    after_q1_d = len(tg.telegram.delivered)
    tg.telegram.press(CHAT, mid_q1, "0")
    [call_q2] = wait_sent(tg.telegram, lambda t: "[question 2/2]" in t, timeout=TG_WAIT, after=after_q1_s)
    mid_q2 = delivered_id(tg.telegram, lambda t: "[question 2/2]" in t, after=after_q1_d)
    saved_card(tg, mid_q2)
    assert alert2["id"] in _tg_state(tg).get("ask_tool_answers", {})

    st2, body2 = post(
        tg,
        f"/api/sessions/{n}/questions/toolu_brd2/answer",
        {"answers": {"Which layout?": "Table", "Which checks?": "Tests"}},
    )
    assert st2 == 200, body2
    assert wait_for(
        lambda: any(
            t.startswith(call_q2["params"]["text"] + "\n\nAnswered on board")
            for t in edited_to(tg.telegram, mid_q2)
        ),
        TG_WAIT,
        0.05,
    ), edited_to(tg.telegram, mid_q2)
    edits_q2 = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid_q2]
    assert markup_of(edits_q2[-1]["params"]) == {"inline_keyboard": []}
    assert deletes_for(tg.telegram, mid_q2) == []
    assert wait_for(lambda: alert2["id"] not in _tg_state(tg).get("ask_tool_answers", {}), TG_WAIT, 0.03)


@needs_screen
def test_d8_session_stop_edits_card_cancelled_and_stale_tap_clears_buttons(tg):
    """D8/D8b: stopping a session while AskUserQuestion is open edits open card with 'Cancelled' & empty keyboard, clears ask_tool_answers, and stale tap replies cleanly & clears buttons."""
    start_tg(tg)
    link(tg)
    n, _, client = mcp_session(tg, name="w1")

    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_stop", "questions": TWO_QUESTIONS}, wait=False)
    wait_sent(tg.telegram, lambda t: "[question 1/2]" in t, timeout=TG_WAIT, after=before_s)
    mid1 = delivered_id(tg.telegram, lambda t: "[question 1/2]" in t, after=before_d)
    saved_card(tg, mid1)
    alert = wait_for(lambda: _ask_alert(tg, "toolu_stop"), TG_WAIT, 0.03)
    assert alert is not None

    after_q1_s = len(tg.telegram.sent(CHAT))
    after_q1_d = len(tg.telegram.delivered)
    tg.telegram.press(CHAT, mid1, "0")
    [call2] = wait_sent(tg.telegram, lambda t: "[question 2/2]" in t, timeout=TG_WAIT, after=after_q1_s)
    mid2 = delivered_id(tg.telegram, lambda t: "[question 2/2]" in t, after=after_q1_d)
    saved_card(tg, mid2)
    assert alert["id"] in _tg_state(tg).get("ask_tool_answers", {})

    assert post(tg, f"/api/sessions/{n}/stop", {})[0] == 200
    assert wait_for(lambda: _resolution_for(tg, alert["id"]), TG_WAIT, 0.05) is not None
    assert wait_for(
        lambda: any(
            t in (call2["params"]["text"] + "\n\nCancelled", call2["params"]["text"] + "\n\nAnswered on board")
            for t in edited_to(tg.telegram, mid2)
        ),
        TG_WAIT,
        0.05,
    ), edited_to(tg.telegram, mid2)
    edits = [c for c in tg.telegram.of("editMessageText") if int(c["params"].get("message_id", -1)) == mid2]
    assert markup_of(edits[-1]["params"]) == {"inline_keyboard": []}
    assert deletes_for(tg.telegram, mid2) == []
    assert wait_for(lambda: alert["id"] not in _tg_state(tg).get("ask_tool_answers", {}), TG_WAIT, 0.03)

    before_rm = len(tg.telegram.of("editMessageReplyMarkup"))
    stale_upd = tg.telegram.press(CHAT, mid2, "0")
    ack_text = _callback_text(tg.telegram, stale_upd)
    assert ack_text in ("Already cancelled", "Already answered"), ack_text
    assert wait_for(lambda: _reply_markup_clears_for(tg.telegram, mid2, after=before_rm), TG_WAIT, 0.03)


@needs_screen
def test_d8_questions_command_shows_current_step_of_open_ask_tool(tg):
    """D8: /questions includes open SDK AskUserQuestion alerts at their current unanswered question index with buttons."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, name="w1")

    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_cmd", "questions": TWO_QUESTIONS}, wait=False)
    wait_sent(tg.telegram, lambda t: "[question 1/2]" in t, timeout=TG_WAIT, after=before_s)
    mid1 = delivered_id(tg.telegram, lambda t: "[question 1/2]" in t, after=before_d)
    saved_card(tg, mid1)

    calls_step1 = ask_bot(tg, "/questions")
    q1_copies = [c for c in calls_step1 if "[question 1/2]" in c["params"].get("text", "")]
    assert len(q1_copies) == 1, [c["params"].get("text") for c in calls_step1]
    assert keyboard(q1_copies[0]) == [["1", "2"], ["Other"]]

    after_q1_s = len(tg.telegram.sent(CHAT))
    tg.telegram.press(CHAT, mid1, "0")
    wait_sent(tg.telegram, lambda t: "[question 2/2]" in t, timeout=TG_WAIT, after=after_q1_s)

    calls_step2 = ask_bot(tg, "/questions")
    q2_copies = [c for c in calls_step2 if "[question 2/2]" in c["params"].get("text", "")]
    assert len(q2_copies) == 1, [c["params"].get("text") for c in calls_step2]
    assert "Which checks?" in q2_copies[0]["params"]["text"]
    assert keyboard(q2_copies[0]) == [["1", "2"], ["Other"]]


def test_d8_legacy_non_sdk_claude_ask_tool_stays_plain_text_no_buttons(tmp_path, monkeypatch):
    """D8: a historical non-SDK (screen) Claude session's AskUserQuestion alert is not treated as an interactive SDK prompt."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    scr_bid, _ = add_session(server, tmp_path, "leg1", kind="screen", driver="claude", running=False)
    alert_scr = {
        "type": "user_alert",
        "id": "ua-leg-1",
        "kind": "question",
        "session": scr_bid,
        "text": "Which layout?",
        "data": {"tool_use_id": "toolu_leg1", "questions": TWO_QUESTIONS},
        "ts": "2026-12-25T10:00:00.000Z",
    }
    server.log.append(alert_scr)
    assert tg_mod.ask_tool_question(server, alert_scr) is None
    assert telegram_commands.open_ask_tool_questions(server) == []


# ---- D8b: Telegram button sync on board answer/decision/dismissal across all interactive cards


@needs_screen
def test_d8b_driver_permission_board_answer_cancel_and_stale_click(tg, monkeypatch, tmp_path):
    """D8b: driver permission prompt answered on board edits card with 'Answered on board: Allow' & empty keyboard; cancelled edits 'Cancelled'; stale click clears buttons."""
    install_codex_fake(tg)
    codex_home = tg.user_home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    tg.state.mkdir(mode=0o700, exist_ok=True)
    tg.state.chmod(0o700)

    start_tg(tg, CODEX_HOME=str(codex_home))
    link(tg)
    assert post(tg, "/api/settings", {"guardrails": "ask"})[0] == 200

    work = tmp_path / "work"
    work.mkdir()
    name, sid = sdk_new(tg, "--driver", "codex", "--dir", str(work))
    tid = codex_id(tg, sid)
    assert post(tg, f"/api/sessions/{name}/send", {"text": "work [hold]"})[0] == 200
    assert wait_for(lambda: len(codex_requests(tg, "turn/start", tid)) == 1, 10, 0.05)

    # 1. Answered on board with Allow -> editMessageText with "\n\nAnswered on board: Allow" and empty keyboard
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    codex_op(
        tg,
        tid,
        {
            "op": "server_request",
            "id": "req-d8b-allow",
            "method": "item/commandExecution/requestApproval",
            "params": {
                "threadId": "__SELF__",
                "turnId": "__TURN__",
                "itemId": "cmd-d8b-allow",
                "command": "git push --force origin feat-d8b",
                "cwd": str(work),
            },
        },
    )
    [call_a] = wait_sent(tg.telegram, lambda t: "git push --force origin feat-d8b" in t, timeout=TG_WAIT, after=before_s)
    mid_a = delivered_id(tg.telegram, lambda t: "git push --force origin feat-d8b" in t, after=before_d)
    saved_card(tg, mid_a)
    q_a = wait_for(
        lambda: next(
            (
                e
                for e in events_of(tg, "user_alert")
                if e.get("kind") == "question" and (e.get("data") or {}).get("tool_use_id") == "cmd-d8b-allow"
            ),
            None,
        ),
        10,
        0.05,
    )
    assert q_a is not None
    qid_a = q_a["data"]["driver_question_id"]
    qtext_a = q_a["data"]["questions"][0]["question"]
    assert post(tg, f"/api/sessions/{name}/questions/{qid_a}/answer", {"answers": {qtext_a: "Allow"}})[0] == 200
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid_a, call_a["params"]["text"] + "\n\nAnswered on board: Allow")
    assert deletes_for(tg.telegram, mid_a) == []

    # Stale click on closed permission card replies cleanly and clears buttons via editMessageReplyMarkup
    before_rm = len(tg.telegram.of("editMessageReplyMarkup"))
    stale_p = tg.telegram.press(CHAT, mid_a, dict(buttons(call_a))["Allow"])
    assert _callback_text(tg.telegram, stale_p) is not None
    assert wait_for(lambda: _reply_markup_clears_for(tg.telegram, mid_a, after=before_rm), TG_WAIT, 0.03)

    # 2. Cancelled via serverRequest/resolved -> editMessageText with "\n\nCancelled" and empty keyboard
    before_s2 = len(tg.telegram.sent(CHAT))
    before_d2 = len(tg.telegram.delivered)
    codex_op(
        tg,
        tid,
        {
            "op": "server_request",
            "id": "req-d8b-cancel",
            "method": "item/commandExecution/requestApproval",
            "params": {
                "threadId": "__SELF__",
                "turnId": "__TURN__",
                "itemId": "cmd-d8b-cancel",
                "command": "git push origin main",
                "cwd": str(work),
            },
        },
    )
    [call_c] = wait_sent(tg.telegram, lambda t: "git push origin main" in t, timeout=TG_WAIT, after=before_s2)
    mid_c = delivered_id(tg.telegram, lambda t: "git push origin main" in t, after=before_d2)
    saved_card(tg, mid_c)

    codex_op(
        tg,
        tid,
        {
            "op": "notify",
            "method": "serverRequest/resolved",
            "params": {"threadId": "__SELF__", "requestId": "req-d8b-cancel"},
        },
    )
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid_c, call_c["params"]["text"] + "\n\nCancelled")
    assert deletes_for(tg.telegram, mid_c) == []

    codex_release(tg, tid)


@needs_screen
def test_d8b_ask_user_board_and_telegram_outcomes_and_stale_clicks(tg):
    """D8b: ask_user board answer/dismiss edit in place with 'Answered on board: ...' / 'Dismissed on board'; Telegram keeps 'Answered: ...' / 'Dismissed'; stale press/other/dismiss clear buttons."""
    start_tg(tg)
    link(tg)
    _, _, client = mcp_session(tg, name="w1")

    # 1. Board answer -> "\n\nAnswered on board: One" + empty keyboard, no delete
    qid1, call1, mid1 = question_message(tg, client, "Board answered?", ["One", "Two"])
    saved_card(tg, mid1)
    mark_closed(tg, qid1, "api-answer", "One")
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid1, call1["params"]["text"] + "\n\nAnswered on board: One")
    assert deletes_for(tg.telegram, mid1) == []

    # Stale press, ask_other, and dismiss on closed card all reply cleanly without mutating state AND clear buttons
    for data in ("0", "other", "dismiss"):
        before_rm = len(tg.telegram.of("editMessageReplyMarkup"))
        upd = tg.telegram.press(CHAT, mid1, data)
        assert _callback_text(tg.telegram, upd) is not None
        assert wait_for(lambda: _reply_markup_clears_for(tg.telegram, mid1, after=before_rm), TG_WAIT, 0.03)
    assert user_answers(tg, qid1) == ["One"]

    # 2. Board dismiss -> "\n\nDismissed on board" + empty keyboard, no delete
    qid2, call2, mid2 = question_message(tg, client, "Board dismissed?", ["One", "Two"])
    saved_card(tg, mid2)
    mark_closed(tg, qid2, "dismiss")
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid2, call2["params"]["text"] + "\n\nDismissed on board")
    assert deletes_for(tg.telegram, mid2) == []

    # 3. Telegram answer -> "\n\nAnswered: Two" + empty keyboard
    _, call3, mid3 = question_message(tg, client, "TG answered?", ["One", "Two"])
    saved_card(tg, mid3)
    tg.telegram.press(CHAT, mid3, "1")
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid3, call3["params"]["text"] + "\n\nAnswered: Two")

    # 4. Telegram dismiss -> "\n\nDismissed" + empty keyboard
    _, call4, mid4 = question_message(tg, client, "TG dismissed?", ["One", "Two"])
    saved_card(tg, mid4)
    tg.telegram.press(CHAT, mid4, "dismiss")
    _expect_edit_explicit_empty_keyboard(tg.telegram, mid4, call4["params"]["text"] + "\n\nDismissed")


@needs_screen
def test_d8b_manager_approval_board_vs_telegram_legacy_int_and_stale_click(tg):
    """D8b: manager approvals store {message_id, text}, edit in place on board/Telegram allow/deny, support legacy int fallback, and clear buttons on stale click."""
    start_tg(tg)
    link(tg)
    fake = tg.telegram
    tools = make_manager(tg)
    manager_policy(tg, START, "ask")

    def _wait_mgr_card(prior: int, marker: str):
        def find():
            for params, mid in fake.delivered[prior:]:
                kb = dict(buttons({"params": params}))
                if marker in params.get("text", "") and {"Allow", "Deny"} <= kb.keys():
                    return mid, params["text"], kb
            return None

        got = wait_for(find, TG_WAIT, 0.05)
        assert got is not None, (marker, fake.delivered[prior:])
        return got

    # 1. session_start Allowed on board -> "\n\nAllowed on board" + empty keyboard, persisted {message_id, text}
    prior1 = len(fake.delivered)
    req1 = tools.call("start_session", **{**MINIMAL, "name": "brd-allowed"})["request_id"]
    mid1, text1, kb1 = _wait_mgr_card(prior1, "brd-allowed")
    assert wait_for(lambda: req1 in _tg_state(tg).get("manager_cards", {}), TG_WAIT, 0.05)
    assert _tg_state(tg)["manager_cards"][req1] == {"message_id": mid1, "text": text1}

    assert decide_manager(tg, req1, "allow")[0] == 200
    manager_terminal(tg, req1, "started")
    _expect_edit_explicit_empty_keyboard(fake, mid1, text1 + "\n\nAllowed on board")

    # Stale click on already-decided manager card replies cleanly without mutating state AND clears buttons
    before_rm = len(fake.of("editMessageReplyMarkup"))
    stale_m = fake.press(CHAT, mid1, kb1["Deny"])
    assert _callback_text(fake, stale_m) is not None
    assert wait_for(lambda: _reply_markup_clears_for(fake, mid1, after=before_rm), TG_WAIT, 0.03)

    # 2. session_start Denied on board -> "\n\nDenied on board" + empty keyboard
    prior2 = len(fake.delivered)
    req2 = tools.call("start_session", **{**MINIMAL, "name": "brd-denied"})["request_id"]
    mid2, text2, _ = _wait_mgr_card(prior2, "brd-denied")
    assert wait_for(lambda: req2 in _tg_state(tg).get("manager_cards", {}), TG_WAIT, 0.05)
    assert decide_manager(tg, req2, "deny")[0] == 200
    manager_terminal(tg, req2, "denied")
    _expect_edit_explicit_empty_keyboard(fake, mid2, text2 + "\n\nDenied on board")

    # 3. peer_graph Allowed on Telegram -> "\n\nAllowed" + empty keyboard; Denied on Telegram -> "\n\nDenied" + empty keyboard
    mcp_session(tg, "worker-a")
    mcp_session(tg, "worker-b")
    edge(tg, "creator", "worker-a")
    edge(tg, "creator", "worker-b")
    manager_policy(tg, PEERS, "ask")
    prior3 = len(fake.delivered)
    req3 = tools.call("set_pair", **WORKERS)["request_id"]
    mid3, text3, kb3 = _wait_mgr_card(prior3, "worker-a")
    fake.press(CHAT, mid3, kb3["Allow"])
    manager_terminal(tg, req3, "applied")
    _expect_edit_explicit_empty_keyboard(fake, mid3, text3 + "\n\nAllowed")

    prior4 = len(fake.delivered)
    req4 = tools.call("set_pair", **{**WORKERS, "action": "remove"})["request_id"]
    mid4, text4, kb4 = _wait_mgr_card(prior4, "worker-a")
    fake.press(CHAT, mid4, kb4["Deny"])
    manager_terminal(tg, req4, "denied")
    _expect_edit_explicit_empty_keyboard(fake, mid4, text4 + "\n\nDenied")

    # 4. Legacy int manager_cards entry across restart falls back to editMessageReplyMarkup({"inline_keyboard": []})
    prior5 = len(fake.delivered)
    req5 = tools.call("start_session", **{**MINIMAL, "name": "legacy-int-worker"})["request_id"]
    mid5, _, _ = _wait_mgr_card(prior5, "legacy-int-worker")
    assert wait_for(lambda: req5 in _tg_state(tg).get("manager_cards", {}), TG_WAIT, 0.05)
    tg.stop_server()
    tg_json = tg.state / "telegram.json"
    saved = json.loads(tg_json.read_text())
    saved["manager_cards"][req5] = mid5  # legacy int format
    tg_json.write_text(json.dumps(saved))
    start_tg(tg)

    before_rm5 = len(fake.of("editMessageReplyMarkup"))
    assert decide_manager(tg, req5, "deny")[0] == 200
    manager_terminal(tg, req5, "denied")
    assert wait_for(lambda: _reply_markup_clears_for(fake, mid5, after=before_rm5), TG_WAIT, 0.05)
