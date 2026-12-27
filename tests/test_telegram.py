"""specs/flotilla-telegram.md TG1-TG6, against the fake Telegram API of telegram_fixtures (FLOTILLA_TELEGRAM_API) with a
fake token in the env. Questions come from ask_user through the board MCP (mcp_fixtures); other alerts from a
registry status waiting (question) or an open tool call over 10 minutes old (long_tool)."""

import html
import json
import stat
import threading
import time

import pytest
from _server_fixtures import (
    tg as tg,
    start_tg,
    texts_to,
    pending,
    pending_ids,
    processed,
    request,
    approve,
    link,
    wait_sent,
    delivered_id,
    board_link,
    TG_WAIT,
    LINKED,
    WAITING,
    start_linked,
)
from board_fixtures import assistant, at, tool_use, usage, user_prompt
from board_fixtures import text as text_block
from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, make_ctl_flotilla, new_idle, now_ts, post, set_status
from mcp_fixtures import mcp_session, say
from night_helpers import edge, minutes_ago, no_default_edges
from telegram_fixtures import ALICE, BOT, CHAT, TOPICS, TOKEN, FakeTelegram, actor, buttons, chat

pytestmark = needs_screen


TG_QUIET = 0.25  # seconds to see that nothing is sent: the fake answers getUpdates fast, serve polls fast


def tg_quiet():
    time.sleep(TG_QUIET)


REPLY_HINT = "Reply to this message to answer in your own words"


@pytest.fixture(scope="module")
def _shared_tg_base():
    fake = FakeTelegram()
    mc = make_ctl_flotilla()
    mc.telegram = fake
    try:
        start_tg(mc)
        link(mc, CHAT)
        no_default_edges(mc)
        w1, _, c1 = mcp_session(mc, name="w1")
        w2, _, c2 = mcp_session(mc, name="w2")
        edge(mc, w1, w2)
        edge(mc, w2, w1)
        mc._shared_w1 = (w1, c1)
        mc._shared_w2 = (w2, c2)
        yield mc
    finally:
        fake.close()
        mc.cleanup()


def _reset_shared_tg(mc):
    fake = mc.telegram
    fake.fail_sends = 0
    fake.delete_failures.clear()
    fake.delete_script.clear()
    fake.delete_always.clear()
    fake.edit_failures.clear()
    fake.hold_send = None
    fake.send_delay = 0.0
    for q in mc.get_json("/api/user-questions?open=1"):
        mc.post_json(f"/api/user-questions/{q['id']}/dismiss", {})
    settings = mc.get_json("/api/telegram")
    kinds = find_kinds(settings)
    if kinds and (not kinds.get("question") or kinds.get("messages")):
        kinds["question"] = True
        kinds["messages"] = False
        mc.post_json("/api/telegram", settings)


@pytest.fixture
def shared_tg(_shared_tg_base):
    try:
        yield _shared_tg_base
    finally:
        _reset_shared_tg(_shared_tg_base)


def long_tool_record(n_input):
    return assistant(
        minutes_ago(11), "lt1", [tool_use("lt1", "Bash", {"command": "x" * n_input + "TAILMARK"})], usage(1, 1, 0, 0)
    )


# ---- TG1 config


def test_no_token_means_no_calls(tg):
    """TG1: without a token the feature is off: an alert is raised and nothing calls Telegram."""
    start_tg(tg, token=False)
    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    wait_for(lambda: [a for a in events_of(tg, "user_alert") if a.get("kind") == "question"], TG_WAIT)
    tg_quiet()
    assert tg.telegram.calls == []


@pytest.mark.parametrize("bad_chat_id", [None, "", "abc", "12345"], ids=["unset", "empty", "non-int", "positive"])
def test_d10_missing_or_invalid_chat_id_disables_telegram(tg, bad_chat_id):
    """D10: with FLOTILLA_TELEGRAM_TOKEN set but FLOTILLA_TELEGRAM_CHAT_ID unset or invalid, Telegram is disabled and makes zero API calls."""
    start_tg(tg, chat_id=bad_chat_id)
    assert tg.get_json("/api/telegram")["enabled"] is False
    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    wait_for(lambda: [a for a in events_of(tg, "user_alert") if a.get("kind") == "question"], TG_WAIT)
    tg_quiet()
    assert tg.telegram.calls == []


def test_d10_chat_id_from_dotenv_enables_telegram(tg):
    """D10: FLOTILLA_TELEGRAM_CHAT_ID read from <home>/.env enables Telegram and supports linking."""
    (tg.home / ".env").write_text(f"FLOTILLA_TELEGRAM_CHAT_ID={CHAT}\n")
    start_tg(tg, chat_id=None)
    assert tg.get_json("/api/telegram")["enabled"] is True
    link(tg, CHAT)


def test_token_never_exposed(tg):
    """TG1/TG5: the token appears nowhere: not in the server log, the event log, the board or /api/telegram."""
    start_linked(tg)
    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    wait_sent(tg.telegram, lambda t: n in t)
    places = {
        "serve.log": tg.server_log.read_text(errors="replace"),
        "export": tg.export(),
        "board": json.dumps(tg.board()),
        "api": json.dumps(tg.get_json("/api/telegram")),
    }
    assert {k: TOKEN in v or TOKEN.split(":")[1] in v for k, v in places.items()} == {k: False for k in places}


# ---- TG2 link, approved on the board


def test_message_from_unlinked_chat_is_a_pending_request(tg):
    """D18: a /status from the allowed supergroup that isn't linked creates a pending request with chat id, user id, username,
    first name and time, and the bot replies once "Waiting for approval on the flotilla board."."""
    start_tg(tg)
    request(tg, thread=707)
    [req] = pending(tg)
    assert (int(req["chat_id"]), req.get("username"), req.get("first_name")) == (CHAT, "alice", "Alice"), req
    assert req["user_id"] == ALICE
    assert any(k in req for k in ("time", "ts", "date")), req
    processed(tg.telegram, tg.telegram.message(CHAT, "hello again", from_id=43, thread=808))
    assert pending(tg) == [req]
    assert tg.telegram.sent()[0]["params"]["message_thread_id"] == 707
    assert texts_to(tg.telegram, CHAT) == [WAITING]
    tg_quiet()
    assert texts_to(tg.telegram, CHAT).count(WAITING) == 1
    assert pending_ids(tg) == [CHAT]


def test_approve_links_the_chat(tg):
    """Supergroup D19. TG2/TG5: POST /api/telegram/approve links the chat, saved to state/telegram.json (mode 600), the bot replies
    "Linked to flotilla.", the request leaves the pending list, and linked turns from null to {chat_id, user_id,
    username, name}."""
    start_tg(tg)
    assert tg.get_json("/api/telegram").get("linked", "missing") is None
    approve(tg, request(tg, CHAT, username="alice", first_name="Alice"))
    path = tg.state / "telegram.json"
    assert (str(CHAT) in path.read_text(), stat.S_IMODE(path.stat().st_mode)) == (True, 0o600)
    assert pending_ids(tg) == []
    assert tg.get_json("/api/telegram").get("linked") == {
        "chat_id": CHAT,
        "user_id": ALICE,
        "username": "alice",
        "name": "Alice",
    }


def test_reject_drops_the_request(tg):
    """Supergroup D20. TG2: POST /api/telegram/reject drops the request; the chat is not linked and gets no alerts."""
    start_tg(tg)
    identity = request(tg)
    status, _, body = tg.post_json("/api/telegram/reject", identity)
    assert status == 200, body[:300]
    assert pending_ids(tg) == []
    assert LINKED not in texts_to(tg.telegram, CHAT)
    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    wait_for(lambda: [a for a in events_of(tg, "user_alert") if a.get("kind") == "question"], TG_WAIT)
    tg_quiet()
    assert [t for t in texts_to(tg.telegram, CHAT) if n in t] == []
    assert request(tg) != identity


def test_unlink_forgets_the_chat(tg):
    """Supergroup D21. TG2: POST /api/telegram/unlink forgets the linked chat: telegram.json no longer holds it, alerts are not sent."""
    start_linked(tg)
    status, _, body = tg.post_json("/api/telegram/unlink", {})
    assert status == 200, body[:300]
    assert json.loads((tg.state / "telegram.json").read_text()).get("linked") is None
    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    wait_for(lambda: [a for a in events_of(tg, "user_alert") if a.get("kind") == "question"], TG_WAIT)
    tg_quiet()
    assert [t for t in texts_to(tg.telegram, CHAT) if n in t] == []


def test_no_new_requests_while_bound(tg):
    """TG2: while an account is bound, a message from another private chat makes no request and gets no reply; it is
    counted as ignored."""
    start_linked(tg)
    before = ignored(tg)
    tg.telegram.message(5151, "/start")
    tg.telegram.message(5151, "please link me")
    tg_quiet()
    assert (pending_ids(tg), texts_to(tg.telegram, 5151)) == ([], [])
    assert ignored(tg) - before == 2


def test_after_unlink_a_request_works_again(tg):
    """D21: Require fresh approval in the same group after unlink."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, _, mid = question_message(tg, client, "Before unlink?")
    saved_card(tg, mid)
    creates = tg.telegram.of("createForumTopic")
    assert tg.post_json("/api/telegram/unlink", {})[0] == 200
    assert not json.loads((tg.state / "telegram.json").read_text()).get("questions")
    link(tg)
    processed(tg.telegram, tg.telegram.message(CHAT, "old reply", reply_to=mid))
    assert answers(tg, qid) == []
    question_message(tg, client, "After reapproval?")
    assert tg.telegram.of("createForumTopic") == creates


def test_only_real_group_users_can_request(tg):
    """D18: Ignore service, anonymous and bot posts even when unlinked."""
    start_tg(tg)
    fake = tg.telegram
    for mid, fields in enumerate(
        [
            {"from": BOT, "text": "/status"},
            {"from": actor(42), "sender_chat": chat(CHAT), "text": "/status"},
            {"from": actor(42), "forum_topic_created": {"name": "News", "icon_color": 7322096}},
        ],
        1,
    ):
        processed(
            fake, fake.push({"message": {"chat": chat(CHAT), "date": int(time.time()), "message_id": mid, **fields}})
        )
    assert pending(tg) == []
    assert fake.sent() == []


def test_group_service_messages_do_not_report_intruders(tg):
    """D18, D22: Ignore forum and migration events but report ordinary unauthorized messages."""
    start_tg(tg)
    fake = tg.telegram
    for linked, sender in ((False, 44), (True, 43)):
        if linked:
            link(tg)
        for mid, fields in enumerate(
            [
                {"forum_topic_created": {"name": "Builds", "icon_color": 7322096}},
                {"forum_topic_edited": {"name": "Build reports"}},
                {"forum_topic_closed": {}},
                {"migrate_from_chat_id": -12345},
            ],
            start=707 if linked else 607,
        ):
            message = {"message_id": mid, "date": int(time.time()), "chat": chat(CHAT), "from": actor(sender), **fields}
            if "migrate_from_chat_id" not in fields:
                message.update(is_topic_message=True, message_thread_id=707 if linked else 607)
            processed(fake, fake.push({"message": message}))
            assert intruder_alerts(tg) == [], fields
            assert pending(tg) == []

    processed(fake, fake.message(CHAT, "/status", from_id=43, thread=707))
    assert len(intruder_alerts(tg)) == 1
    processed(fake, fake.message(-10099, "/status", from_id=45))
    assert len(intruder_alerts(tg)) == 2
    assert fake.sent(-10099) == []


def test_request_older_than_an_hour_expires(tg):
    """D20: Disallow approval of an hour-old group request."""
    start_tg(tg)
    processed(tg.telegram, tg.telegram.message(CHAT, "/start", date=time.time() - 3600))
    assert pending_ids(tg) == []
    assert tg.post_json("/api/telegram/approve", {"chat_id": CHAT, "request_id": "expired"})[0] == 404


def test_group_and_channel_updates_ignored(tg):
    """D7: Foreign group and channel updates are ignored: no request, no reply."""
    start_tg(tg)
    tg.telegram.message(-100777, "/start", chat_type="group")
    tg.telegram.message(-100778, "/start", chat_type="supergroup")
    tg.telegram.channel_post(-100779, "/start")
    tg_quiet()
    assert pending_ids(tg) == []
    assert [texts_to(tg.telegram, c) for c in (-100777, -100778, -100779)] == [[], [], []]


def ignored(flotilla):
    """The counter of ignored updates in GET /api/telegram (the int under a key naming "ignored")."""

    def find(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if "ignored" in k and isinstance(v, int):
                    return v
            for v in obj.values():
                got = find(v)
                if got is not None:
                    return got
        return None

    got = find(flotilla.get_json("/api/telegram"))
    assert got is not None, flotilla.get_json("/api/telegram")
    return got


def test_other_users_dropped_silently_and_counted(tg):
    """Supergroup D22. TG2: while bound, a message, a reply and a button press from another user, including another user in the bound
    chat id, are dropped silently: no answer, no reply, no request, no mute; each is counted as ignored."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, call, mid = question_message(tg, client, "Ship it?", ["yes", "no"])
    before = ignored(tg)
    fake = tg.telegram
    fake.press(CHAT, mid, dict(buttons(call))["1"], from_id=43)  # other user, bound chat id
    fake.message(CHAT, "no", reply_to=mid, from_id=43)  # other user's reply in the bound chat id
    fake.message(CHAT, "/mute 1h", from_id=43)  # other user's command
    fake.press(555, mid, dict(buttons(call))["1"], from_id=555)  # other chat and user
    tg_quiet()
    assert answers(tg, qid) == []
    assert [c for c in fake.of("answerCallbackQuery")] == []
    assert tg.get_json("/api/telegram")["muted_until"] is None
    assert pending_ids(tg) == []
    assert texts_to(fake, 555) == []
    assert ignored(tg) - before == 4
    client.call("ask_user", question="Still not muted?")
    assert wait_sent(fake, lambda t: "Still not muted?" in t)


# ---- TG3 sending


def test_question_alert_sent_with_kind_session_text_and_link(shared_tg):
    """TG3: an O5 question alert is sent as one message with the kind tag, the session name, the text and the board
    link http://<bind>:<port>/sessions/<name>."""
    tg = shared_tg
    n, client = tg._shared_w1
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question="Merge now or wait for review?")
    [msg] = wait_sent(tg.telegram, lambda t: "Merge now or wait for review?" in t, after=before)
    text = msg["params"]["text"]
    assert ("question" in text.lower(), n in text, board_link(tg, n) in text) == (True, True, True), text


def test_long_tool_alert_text_cut_to_500(tg):
    """Supergroup D11. TG3: a long_tool alert is sent with its kind tag, the session and the tool; the alert text is cut to 500
    characters, so the end of a long input does not reach Telegram. The session is busy (its runner holds a turn)."""
    start_linked(tg)
    n, _ = new_idle(tg)
    assert post(tg, f"/api/sessions/{n}/send", {"text": "work [hold]"})[0] == 200
    tg.wait_session(n, {"status": "busy"}, timeout=20)
    tg.fake_append(f"flotilla_{n}", [long_tool_record(800)])
    [msg] = wait_sent(tg.telegram, lambda t: "long_tool" in t.lower() or "long tool" in t.lower(), timeout=20)
    assert msg["params"]["message_thread_id"] == 303
    text = msg["params"]["text"]
    assert (n in text, "TAILMARK" in text, board_link(tg, n) in text) == (True, False, True), text
    assert len(text) < 800, len(text)


def question_text(tg, n, question, options=None):
    """The ask_user message text of telegram-questions D1/D8: the question, the numbered options, the link, the hint."""
    if options:
        lines = "\n".join(f"{k}. {label}" for k, label in enumerate(options, 1))
        return f"[question] {n}\n{question}\n\n{lines}\n\n{board_link(tg, n)}\n\n{REPLY_HINT}"
    return f"[question] {n}\n{question}\n{board_link(tg, n)}\n\n{REPLY_HINT}"


def markup_of(params):
    markup = params.get("reply_markup")
    return json.loads(markup) if isinstance(markup, str) else markup


def keyboard(call):
    """The button texts of a sendMessage call, row by row, read from reply_markup.inline_keyboard."""
    return [[b.get("text") for b in row] for row in (markup_of(call["params"]) or {}).get("inline_keyboard", [])]


def assert_dismiss_keyboard(call, answer_rows):
    """Check the existing answer rows and the additional dismissal action (D5)."""
    rows = [[label for label in row if label != "Dismiss"] for row in keyboard(call)]
    assert [row for row in rows if row] == answer_rows
    assert [pair for pair in buttons(call) if pair[0] == "Dismiss"] == [("Dismiss", "dismiss")]


@pytest.mark.parametrize(
    "question,options,rows",
    [
        ("Which database?", ["postgres", "sqlite"], [["1", "2"], ["Other"]]),
        ("Pick of seven", [f"option {i}" for i in range(7)], [["1", "2", "3", "4", "5"], ["6", "7"], ["Other"]]),
        (
            "Pick one",
            [f"option {i}" for i in range(12)],
            [["1", "2", "3", "4", "5"], ["6", "7", "8", "9", "10"], ["Other"]],
        ),
    ],
    ids=["number-buttons", "five-per-row", "twelve-options-ten-buttons"],
)
def test_question_buttons(shared_tg, question, options, rows):
    """D2/D3: show every label, with up to ten numeric buttons and Other."""
    n, client = shared_tg._shared_w1
    fake = shared_tg.telegram
    before = len(fake.sent(CHAT))
    client.call("ask_user", question=question, options=options)
    [msg] = wait_sent(fake, lambda t: question in t, after=before)
    assert msg["params"]["text"] == question_text(shared_tg, n, question, options)
    assert_dismiss_keyboard(msg, rows)
    if len(options) == 2:
        assert [pair for pair in buttons(msg) if pair[0] != "Dismiss"] == [("1", "0"), ("2", "1"), ("Other", "other")]


def test_question_text_lists_numbered_options(shared_tg):
    """telegram-questions D1: ask_user with options sends one message: the question, a numbered line per option, the
    board link and the reply hint."""
    tg = shared_tg
    n, client = tg._shared_w1
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question="Which database?", options=["postgres", "sqlite"])
    [msg] = wait_sent(tg.telegram, lambda t: "Which database?" in t, after=before)
    assert msg["params"]["text"] == question_text(tg, n, "Which database?", ["postgres", "sqlite"])


def test_question_without_options_has_no_buttons(shared_tg):
    """telegram-questions D8: ask_user with options missing, null or [] sends the question, the link and the hint, and
    no reply_markup at all (no Other either)."""
    tg = shared_tg
    n, client = tg._shared_w1
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question="Name the release, missing")
    client.call("ask_user", question="Name the release, null", options=None)
    client.call("ask_user", question="Name the release, empty", options=[])
    for how in ("missing", "null", "empty"):
        question = f"Name the release, {how}"
        [msg] = wait_sent(tg.telegram, lambda t, q=question: q in t, timeout=20, after=before)
        assert (how, msg["params"]["text"]) == (how, question_text(tg, n, question))
        assert (how, "reply_markup" in msg["params"]) == (how, False), msg["params"].get("reply_markup")


QUESTION_CAP = 3500


def test_long_question_sent_in_full(shared_tg):
    """telegram-questions D9: a question of 1200 characters is sent whole (no longer cut to 500)."""
    tg = shared_tg
    n, client = tg._shared_w1
    question = "Long question " + "q" * 1179 + "ENDMARK"
    assert len(question) == 1200
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question=question)
    [msg] = wait_sent(tg.telegram, lambda t: "Long question" in t, after=before)
    assert msg["params"]["text"] == question_text(tg, n, question)


def test_question_over_3500_cut_in_the_middle_without_options(shared_tg):
    """telegram-questions D9: when the whole text would pass 3500 characters, the question is cut and ends with "…",
    so the text is exactly 3500 characters, starts with "[question] n\n" and ends with "\nLINK\n\nHINT"."""
    tg = shared_tg
    n, client = tg._shared_w1
    question = "Huge question " + "".join(f"w{i:04d}" for i in range(800))
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question=question)
    [msg] = wait_sent(tg.telegram, lambda t: "Huge question" in t, after=before)
    head, tail = f"[question] {n}\n", f"\n{board_link(tg, n)}\n\n{REPLY_HINT}"
    keep = QUESTION_CAP - len(head) - len(tail) - 1
    assert msg["params"]["text"] == head + question[:keep] + "…" + tail


def test_question_over_3500_cut_in_the_middle_with_options(shared_tg):
    """telegram-questions D9: with options, the middle part (question and option lines) is cut, ending with "…", to
    exactly 3500 characters ending with "\n\nLINK\n\nHINT"; the buttons stay."""
    tg = shared_tg
    n, client = tg._shared_w1
    question = "Huge pick " + "".join(f"w{i:04d}" for i in range(600))
    options = ["alpha" + "a" * 395, "beta" + "b" * 396, "gamma" + "c" * 395]
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question=question, options=options)
    [msg] = wait_sent(tg.telegram, lambda t: "Huge pick" in t, after=before)
    middle = question + "\n\n" + "\n".join(f"{k}. {label}" for k, label in enumerate(options, 1))
    head, tail = f"[question] {n}\n", f"\n\n{board_link(tg, n)}\n\n{REPLY_HINT}"
    keep = QUESTION_CAP - len(head) - len(tail) - 1
    assert len(head) + len(middle) + len(tail) > QUESTION_CAP
    assert msg["params"]["text"] == head + middle[:keep] + "…" + tail
    assert_dismiss_keyboard(msg, [["1", "2", "3"], ["Other"]])


def test_messages_between_sessions_only_when_enabled(shared_tg):
    """Supergroup D11. TG3/TG5: messages between sessions are not sent by default; with the messages setting on, they are."""
    tg = shared_tg
    a, ca = tg._shared_w1
    b, _ = tg._shared_w2
    before = len(tg.telegram.sent(CHAT))
    say(ca, b, "info", "first note between sessions")
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT)[before:] if "first note" in c["params"].get("text", "")] == []
    set_kind(tg, "messages", True)
    say(ca, b, "info", "second note between sessions")
    [note] = wait_sent(tg.telegram, lambda t: "second note between sessions" in t, after=before)
    assert note["params"]["message_thread_id"] == 303


def test_sends_paced_one_per_second(tg):
    """TG3: sends are queued, at most 1 per second."""
    start_tg(tg, FLOTILLA_TELEGRAM_SEND_SECONDS="0.5")
    link(tg)
    _, _, client = mcp_session(tg)
    for i in range(3):
        client.call("ask_user", question=f"Paced question {i}")
    sent = wait_sent(tg.telegram, lambda t: "Paced question" in t, timeout=20)
    wait_for(lambda: len(wait_sent(tg.telegram, lambda t: "Paced question" in t, 0)) == 3, 20)
    times = [c["t"] for c in tg.telegram.sent(CHAT) if "Paced question" in c["params"].get("text", "")]
    assert len(times) == 3, sent
    assert all(b - a >= 0.4 for a, b in zip(times, times[1:])), times


def test_failed_send_retried_with_backoff(tg):
    """Supergroup D5. TG3: a failed send is retried with backoff 2, 4, ... s, then delivered once Telegram works again."""
    start_tg(tg, FLOTILLA_TELEGRAM_BACKOFF_SECONDS="0.8")
    link(tg)
    tg.telegram.fail_sends = 2
    _, _, client = mcp_session(tg)
    client.call("ask_user", question="Retried question")
    wait_for(lambda: [p for p, _ in tg.telegram.delivered if "Retried question" in p.get("text", "")], 30, 0.03)
    times = [c["t"] for c in tg.telegram.sent(CHAT) if "Retried question" in c["params"].get("text", "")]
    assert len(times) == 3, times
    assert [
        c["params"]["message_thread_id"] for c in tg.telegram.sent(CHAT) if "Retried question" in c["params"]["text"]
    ] == [101] * 3
    assert (times[1] - times[0] >= 0.7, times[2] - times[1] >= 1.4) == (True, True), times


@pytest.mark.serial
def test_slow_telegram_does_not_slow_the_board(tg):
    """TG3: Telegram being slow never slows the page: /api/board answers within 2 s while sends take 2.5 s."""
    start_linked(tg)
    tg.telegram.send_delay = 2.5
    _, _, client = mcp_session(tg)
    client.call("ask_user", question="Slow send")
    assert wait_for(lambda: [c for c in tg.telegram.sent(CHAT) if "Slow send" in c["params"].get("text", "")], 30, 0.1)
    tg.board()
    took = []
    for _ in range(3):
        t = time.monotonic()
        tg.board()
        took.append(time.monotonic() - t)
    assert max(took) < 2.0, took


# ---- TG4 answers


def question_message(tg, client, question, options=None):
    before_d = len(tg.telegram.delivered)
    before_s = len(tg.telegram.sent(CHAT))
    kwargs = {"options": options} if options else {}
    qid = client.call("ask_user", question=question, **kwargs)["id"]
    assert wait_for(
        lambda: [p for p, _ in tg.telegram.delivered[before_d:] if question in p.get("text", "")], TG_WAIT, 0.03
    )
    [call] = [c for c in tg.telegram.sent(CHAT)[before_s:] if question in c["params"].get("text", "")]
    mid = next(m for p, m in tg.telegram.delivered[before_d:] if question in p.get("text", ""))
    assert call["params"]["message_thread_id"] == 101
    return qid, call, mid


def answers(flotilla, qid):
    return [e.get("answer") for e in events_of(flotilla, "user_answer") if e.get("id") == qid]


def edited_to(fake, mid):
    return [
        c["params"].get("text", "")
        for c in fake.of("editMessageText")
        if str(c["params"].get("message_id")) == str(mid)
    ]


def test_button_press_answers_the_question(tg):
    """Supergroup D14/D17. telegram-questions D4: pressing "2" answers with the option's label, edits the message to its text plus
    "\n\nAnswered: sqlite" with no buttons, and answers the callback."""
    start_linked(tg)
    n, _, client = mcp_session(tg)
    qid, call, mid = question_message(tg, client, "Which database?", ["postgres", "sqlite"])
    data = dict(buttons(call))["2"]
    update = tg.telegram.press(CHAT, mid, data)
    wait_for(lambda: answers(tg, qid), TG_WAIT)
    assert answers(tg, qid) in (["sqlite"], [["sqlite"]])
    assert wait_for(lambda: edited_to(tg.telegram, mid), TG_WAIT, 0.03)
    assert edited_to(tg.telegram, mid) == [
        question_text(tg, n, "Which database?", ["postgres", "sqlite"]) + "\n\nAnswered: sqlite"
    ]
    [edit] = [c for c in tg.telegram.of("editMessageText") if str(c["params"].get("message_id")) == str(mid)]
    assert (markup_of(edit["params"]) or {}).get("inline_keyboard", []) == []
    assert edit["params"]["chat_id"] == CHAT
    cb = update["callback_query"]["id"]
    assert wait_for(
        lambda: [c for c in tg.telegram.of("answerCallbackQuery") if c["params"].get("callback_query_id") == cb],
        TG_WAIT,
        0.03,
    )
    assert all(not {"chat_id", "message_thread_id"} & c["params"].keys() for c in tg.telegram.of("answerCallbackQuery"))
    queue = [i["text"] for i in tg.get_json(f"/api/sessions/{n}/queue")]
    assert [t for t in queue if t.startswith(f"Answer to your question {qid}") and "sqlite" in t], queue


def test_dismiss_button_closes_question_without_queueing_an_answer(tg):
    """D3/D5: Dismiss edits the option message, and stale actions cannot send an answer."""
    start_linked(tg)
    name, _, client = mcp_session(tg)
    question_text_value = "Should the old plan stay?"
    qid, call, mid = question_message(tg, client, question_text_value, ["Yes", "No"])
    assert_dismiss_keyboard(call, [["1", "2"], ["Other"]])

    before = ignored(tg)
    tg.telegram.press(CHAT, mid, "dismiss", from_id=9999)
    assert wait_for(lambda: ignored(tg) == before + 1, TG_WAIT, 0.03)
    assert events_of(tg, "user_question_dismissed") == []

    def callback_seen(update):
        callback_id = update["callback_query"]["id"]
        return any(c["params"]["callback_query_id"] == callback_id for c in tg.telegram.of("answerCallbackQuery"))

    update = tg.telegram.press(CHAT, mid, "dismiss")
    assert wait_for(lambda: callback_seen(update), TG_WAIT, 0.03)
    assert wait_for(lambda: edited_to(tg.telegram, mid), TG_WAIT, 0.03)
    assert edited_to(tg.telegram, mid) == [call["params"]["text"] + "\n\nDismissed"]
    [edit] = [call for call in tg.telegram.of("editMessageText") if call["params"]["message_id"] == mid]
    assert keyboard(edit) == []
    assert [event["id"] for event in events_of(tg, "user_question_dismissed")] == [qid]
    assert tg.get_json("/api/user-questions?open=1") == []

    for data in ("0", "other", "dismiss"):
        stale = tg.telegram.press(CHAT, mid, data)
        assert wait_for(lambda: callback_seen(stale), TG_WAIT, 0.03)
    tg.telegram.message(CHAT, "A delayed reply", reply_to=mid)
    calls = ask_bot(tg, "/questions")
    assert calls and all(question_text_value not in c["params"]["text"] for c in calls)
    assert prompts(tg.telegram) == []
    assert answers(tg, qid) == []
    assert tg.get_json(f"/api/sessions/{name}/queue") == []


OTHER_PROMPT = "Your answer to: "


def press_other(tg, call, mid):
    """Press Other on a question message; return the callback update."""
    return tg.telegram.press(CHAT, mid, dict(buttons(call))["Other"])


def prompts(fake, after=0):
    return [c for c in fake.sent(CHAT)[after:] if c["params"].get("text", "").startswith(OTHER_PROMPT)]


def test_other_sends_a_force_reply_prompt(shared_tg):
    """telegram-questions D5: pressing Other answers the callback and nothing else, and sends one message replying to
    the question message, "Your answer to: <question>", with a force_reply markup."""
    tg = shared_tg
    _, client = tg._shared_w1
    qid, call, mid = question_message(tg, client, "Which database?", ["postgres", "sqlite"])
    before = len(tg.telegram.sent(CHAT))
    update = press_other(tg, call, mid)
    cb = update["callback_query"]["id"]
    assert wait_for(lambda: prompts(tg.telegram, after=before), TG_WAIT, 0.03)
    tg_quiet()
    [prompt] = prompts(tg.telegram, after=before)
    params = prompt["params"]
    reply_to = params.get("reply_parameters")
    reply_to = json.loads(reply_to) if isinstance(reply_to, str) else reply_to
    assert (params["text"], str(params.get("chat_id")), reply_to, markup_of(params)) == (
        "Your answer to: Which database?",
        str(CHAT),
        {"message_id": mid},
        {"force_reply": True, "input_field_placeholder": "Your answer"},
    )
    assert [c for c in tg.telegram.of("answerCallbackQuery") if c["params"].get("callback_query_id") == cb]
    assert answers(tg, qid) == []


def test_other_prompt_quotes_first_line_cut_to_200(shared_tg):
    """telegram-questions D5: the prompt quotes only the question's first line, cut to 200 characters with "…"."""
    tg = shared_tg
    _, client = tg._shared_w1
    first = "Opening line " + "".join(f"x{i:03d}" for i in range(80))
    question = first + "\nsecond line of the question"
    _, call, mid = question_message(tg, client, question, ["yes", "no"])
    before = len(tg.telegram.sent(CHAT))
    press_other(tg, call, mid)
    assert wait_for(lambda: prompts(tg.telegram, after=before), TG_WAIT, 0.03)
    [prompt] = prompts(tg.telegram, after=before)
    quoted = prompt["params"]["text"][len(OTHER_PROMPT) :]
    assert quoted in (first[:199] + "…", first[:200] + "…"), quoted


def test_reply_to_other_prompt_answers_and_edits_the_question(shared_tg):
    """telegram-questions D6: a text reply to the Other prompt answers the question with the text and edits the question
    message (not the prompt) to its text plus "\n\nAnswered: mysql"."""
    tg = shared_tg
    n, client = tg._shared_w1
    qid, call, mid = question_message(tg, client, "Which database?", ["postgres", "sqlite"])
    before_d = len(tg.telegram.delivered)
    press_other(tg, call, mid)
    assert wait_for(
        lambda: [m for p, m in tg.telegram.delivered[before_d:] if p.get("text", "").startswith(OTHER_PROMPT)],
        TG_WAIT,
        0.03,
    )
    prompt_mid = delivered_id(tg.telegram, lambda t: t.startswith(OTHER_PROMPT), after=before_d)
    tg.telegram.message(CHAT, "mysql", reply_to=prompt_mid)
    wait_for(lambda: answers(tg, qid), TG_WAIT)
    assert answers(tg, qid) == ["mysql"]
    assert wait_for(lambda: edited_to(tg.telegram, mid), TG_WAIT, 0.03)
    assert edited_to(tg.telegram, mid) == [
        question_text(tg, n, "Which database?", ["postgres", "sqlite"]) + "\n\nAnswered: mysql"
    ]
    assert edited_to(tg.telegram, prompt_mid) == []


def test_answered_edit_cuts_the_answer_to_500(shared_tg):
    """telegram-questions D9: the "Answered: <answer>" edit cuts the answer to 500 characters; the answer itself is
    whole."""
    tg = shared_tg
    n, client = tg._shared_w1
    qid, _, mid = question_message(tg, client, "Describe the plan")
    answer = "Plan " + "".join(f"p{i:03d}" for i in range(200))
    tg.telegram.message(CHAT, answer, reply_to=mid)
    wait_for(lambda: answers(tg, qid), TG_WAIT)
    assert answers(tg, qid) == [answer]
    assert wait_for(lambda: edited_to(tg.telegram, mid), TG_WAIT, 0.03)
    [edit] = edited_to(tg.telegram, mid)
    head = question_text(tg, n, "Describe the plan") + "\n\nAnswered: "
    assert edit.startswith(head), edit[:300]
    shown = edit[len(head) :]
    assert shown in (answer[:500], answer[:499] + "…", answer[:500] + "…"), (len(shown), shown[-20:])


def test_text_reply_answers_the_question(shared_tg):
    """TG4: a text reply to the question message calls the answer with the text and edits the message."""
    tg = shared_tg
    _, client = tg._shared_w1
    qid, _, mid = question_message(tg, client, "What should the release be called?")
    tg.telegram.message(CHAT, "Release Aurora", reply_to=mid)
    wait_for(lambda: answers(tg, qid), TG_WAIT)
    assert answers(tg, qid) == ["Release Aurora"]
    assert wait_for(lambda: [t for t in edited_to(tg.telegram, mid) if "Answered: Release Aurora" in t], TG_WAIT, 0.03)


def already_replied(tg, after_cb=0, after_s=0):
    texts = [
        c["params"].get("text", "")
        for c in tg.telegram.of("answerCallbackQuery")[after_cb:] + tg.telegram.sent(CHAT)[after_s:]
    ]
    return [t for t in texts if "Already answered" in t]


@pytest.mark.parametrize("question,button", [("Deploy today?", "1"), ("Deploy tonight?", "Other")])
def test_already_answered(shared_tg, question, button):
    """D12: neither a numbered button nor Other can change an answer submitted on the board."""
    tg = shared_tg
    _, client = tg._shared_w1
    qid, call, mid = question_message(tg, client, question, ["yes", "no"])
    assert tg.post_json(f"/api/user-questions/{qid}/answer", {"answer": "no"})[0] == 200
    after_cb = len(tg.telegram.of("answerCallbackQuery"))
    after_s = len(tg.telegram.sent(CHAT))
    if button == "Other":
        press_other(tg, call, mid)
    else:
        tg.telegram.press(CHAT, mid, dict(buttons(call))[button])
    assert wait_for(lambda: already_replied(tg, after_cb, after_s), TG_WAIT, 0.03)
    if button == "Other":
        tg_quiet()
        assert prompts(tg.telegram, after=after_s) == []
    assert answers(tg, qid) == ["no"]


def saved_card(tg, mid):
    """Wait until the bot stores the message ID needed after restart."""
    path = tg.state / "telegram.json"
    assert wait_for(lambda: str(mid) in json.loads(path.read_text())["questions"], TG_WAIT, 0.2)


def mark_closed(tg, qid, close, given="One"):
    """Close the question through one of the user controls."""
    if close == "cli-answer":
        result = tg.cli("answer", qid, given)
        assert result.returncode == 0, result.stderr
        return
    endpoint = "dismiss" if close == "dismiss" else "answer"
    body = {} if close == "dismiss" else {"answer": given}
    assert tg.post_json(f"/api/user-questions/{qid}/{endpoint}", body)[0] == 200


def deletes_for(fake, mid):
    """Return delete requests for the specified card."""
    return [call["params"] for call in fake.of("deleteMessage") if call["params"]["message_id"] == mid]


def wait_deleted(fake, mid):
    """Check the exact request made for a closed card."""
    assert wait_for(lambda: deletes_for(fake, mid), 12, 0.2), fake.of("deleteMessage")
    assert deletes_for(fake, mid) == [{"chat_id": CHAT, "message_id": mid}]


def expect_edit(fake, mid, text):
    """Check the closed card's displayed outcome and keyboard."""
    assert wait_for(lambda: text in edited_to(fake, mid), 12, 0.2), edited_to(fake, mid)
    [edit] = [call for call in fake.of("editMessageText") if call["params"]["message_id"] == mid]
    assert edit["params"]["chat_id"] == CHAT
    assert markup_of(edit["params"]) == {"inline_keyboard": []}


def test_closed_telegram_card_is_deleted_after_external_close(tg):
    """backend-ops-wave2 D8b: API and CLI closes and dismiss edit the card in place with empty keyboard, retaining their normal queue behavior."""
    start_linked(tg)
    for close, ending in (
        ("api-answer", "Answered on board: One"),
        ("cli-answer", "Answered on board: One"),
        ("dismiss", "Dismissed on board"),
    ):
        name, _, client = mcp_session(tg)
        qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
        saved_card(tg, mid)

        mark_closed(tg, qid, close)
        assert tg.get_json("/api/user-questions?open=1") == []
        queued = [item["text"] for item in tg.get_json(f"/api/sessions/{name}/queue")]
        expected = [] if close == "dismiss" else [f'Answer to your question {qid} ("Which report?"): One']
        assert queued == expected
        expect_edit(tg.telegram, mid, call["params"]["text"] + "\n\n" + ending)
        tg_quiet()
        assert deletes_for(tg.telegram, mid) == []


def test_closed_telegram_card_falls_back_to_edit_when_delete_is_refused(tg):
    """backend-ops-wave2 D8b: external close edits each card once in place with empty keyboard (no delete), also across restart."""
    start_linked(tg)
    edits = []
    for close, given, ending in (
        ("api-answer", ["One", "Two"], "Answered on board: One, Two"),
        ("dismiss", None, "Dismissed on board"),
    ):
        _, _, client = mcp_session(tg)
        qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
        saved_card(tg, mid)

        mark_closed(tg, qid, close, given)
        edit_text = call["params"]["text"] + "\n\n" + ending
        expect_edit(tg.telegram, mid, edit_text)
        edits.append((mid, edit_text))
    # Let serve record both API results before the graceful restart.
    tg_quiet()
    tg.stop_server()
    start_tg(tg)
    tg_quiet()
    for mid, edit_text in edits:
        assert deletes_for(tg.telegram, mid) == []
        assert edited_to(tg.telegram, mid) == [edit_text]


def test_closed_telegram_card_edits_only_the_origin_and_deletes_duplicates(shared_tg):
    """Supergroup D16. backend-ops-wave2 D8b: Both the Telegram origin and duplicate copy are edited in place with empty keyboard (no deleteMessage)."""
    for source, ending in (
        ("option", "Answered: One"),
        ("dismiss", "Dismissed"),
        ("reply", "Answered: One"),
        ("other", "Answered: One"),
    ):
        tg = shared_tg
        _, client = tg._shared_w1
        qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
        saved_card(tg, mid)
        before_d = len(tg.telegram.delivered)
        tg.telegram.message(CHAT, "/questions", thread=707)

        def second_card():
            """Return a delivered duplicate question card."""
            return next(
                (
                    card
                    for params, card in tg.telegram.delivered[before_d:]
                    if card != mid and "Which report?" in params.get("text", "")
                ),
                None,
            )

        duplicate = wait_for(second_card, TG_WAIT, 0.03)
        assert duplicate, tg.telegram.delivered[before_d:]
        saved_card(tg, duplicate)
        assert tg.telegram.bot_message(CHAT, duplicate)["message_thread_id"] == 707
        mid, duplicate = duplicate, mid

        if source == "other":
            before_other = len(tg.telegram.delivered)
            press_other(tg, call, mid)
            assert wait_for(
                lambda: any(
                    params.get("text", "").startswith(OTHER_PROMPT)
                    for params, _ in tg.telegram.delivered[before_other:]
                ),
                TG_WAIT,
                0.2,
            )
            prompt = delivered_id(tg.telegram, lambda text: text.startswith(OTHER_PROMPT), after=before_other)
            tg.telegram.message(CHAT, "One", reply_to=prompt)
        elif source == "reply":
            tg.telegram.message(CHAT, "One", reply_to=mid)
        else:
            label = "Dismiss" if source == "dismiss" else "1"
            tg.telegram.press(CHAT, mid, dict(buttons(call))[label])

        expect_edit(tg.telegram, mid, call["params"]["text"] + "\n\n" + ending)
        expect_edit(tg.telegram, duplicate, call["params"]["text"] + "\n\n" + ending)
        kind = "user_question_dismissed" if source == "dismiss" else "user_answer"
        [event] = [event for event in events_of(tg, kind) if event["id"] == qid]
        assert event["telegram_message"] == {"chat_id": CHAT, "message_id": mid}
        assert deletes_for(tg.telegram, mid) == deletes_for(tg.telegram, duplicate) == []
        if source == "other":
            assert deletes_for(tg.telegram, prompt) == edited_to(tg.telegram, prompt) == []


def test_closed_telegram_card_reconciles_external_close_after_restart(tg):
    """backend-ops-wave2 D8b: Edit both copies in place after restart despite mute and disabled notifications."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
    before = len(tg.telegram.delivered)
    copy_call = reply(tg, "/questions")
    copy = delivered_id(tg.telegram, lambda t: "Which report?" in t, after=before)
    saved_card(tg, copy)
    _, _, open_mid = question_message(tg, client, "Which day?")
    saved_card(tg, mid)
    saved_card(tg, open_mid)
    set_kind(tg, "question", False)
    processed(tg.telegram, tg.telegram.message(CHAT, "/mute 1h"))

    tg.stop_server()
    start_tg(tg, token=False)
    mark_closed(tg, qid, "dismiss")
    assert deletes_for(tg.telegram, mid) == []
    tg.stop_server()

    start_tg(tg)
    expect_edit(tg.telegram, mid, call["params"]["text"] + "\n\nDismissed on board")
    expect_edit(tg.telegram, copy, copy_call["params"]["text"] + "\n\nDismissed on board")
    assert deletes_for(tg.telegram, mid) == deletes_for(tg.telegram, copy) == []
    assert deletes_for(tg.telegram, open_mid) == edited_to(tg.telegram, open_mid) == []


@pytest.mark.parametrize("origin", ["telegram", "board"])
def test_failed_card_edit_recovers_after_restart(tg, origin):
    """Replay a failed edit once, preserving the original answer source and avoiding deletion."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
    saved_card(tg, mid)
    tg.telegram.edit_failures.add(mid)
    text = call["params"]["text"]
    if origin == "telegram":
        tg.telegram.press(CHAT, mid, dict(buttons(call))["1"])
        expected = text + "\n\nAnswered: One"
        assert wait_for(lambda: edited_to(tg.telegram, mid) == [expected], TG_WAIT, 0.02)
        assert answers(tg, qid) == ["One"]
    else:
        expected = text + "\n\nAnswered on board: One"
        mark_closed(tg, qid, "api-answer", "One")
        assert wait_for(lambda: expected in edited_to(tg.telegram, mid), TG_WAIT, 0.03), edited_to(tg.telegram, mid)
    tg.stop_server()
    attempts = edited_to(tg.telegram, mid)
    tg.telegram.edit_failures.clear()
    start_tg(tg)
    assert wait_for(lambda: edited_to(tg.telegram, mid) == [*attempts, expected], 12, 0.2)
    assert deletes_for(tg.telegram, mid) == []


@pytest.mark.parametrize("source", ["alert", "command"])
def test_closed_telegram_card_cleans_up_when_send_was_in_flight(tg, source):
    """D5: Closing during the Bot API request cleans the message returned later."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    if source == "command":
        set_kind(tg, "question", False)
    gate = threading.Event()
    tg.telegram.hold_send = ("Which report?", gate)
    try:
        qid = client.call("ask_user", question="Which report?", options=["One", "Two"])["id"]
        if source == "command":
            tg.telegram.message(CHAT, "/questions")
        assert wait_sent(tg.telegram, lambda text: "Which report?" in text)
        assert [mid for params, mid in tg.telegram.delivered if "Which report?" in params["text"]] == []
        mark_closed(tg, qid, "dismiss")
        assert tg.get_json("/api/user-questions?open=1") == []
    finally:
        gate.set()

    assert wait_for(lambda: any("Which report?" in params["text"] for params, _ in tg.telegram.delivered), TG_WAIT, 0.2)
    mid = delivered_id(tg.telegram, lambda text: "Which report?" in text)
    sent_text = next(params["text"] for params, m in tg.telegram.delivered if m == mid)
    expect_edit(tg.telegram, mid, sent_text + "\n\nDismissed on board")
    assert deletes_for(tg.telegram, mid) == []


def test_closed_telegram_card_discards_an_unsent_question(tg):
    """D5: An alert queued behind an in-flight request is discarded after its question closes."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    gate = threading.Event()
    tg.telegram.hold_send = ("Which earlier report?", gate)
    try:
        first = client.call("ask_user", question="Which earlier report?")["id"]
        assert wait_sent(tg.telegram, lambda text: "Which earlier report?" in text)
        second = client.call("ask_user", question="Which later report?")["id"]
        command = tg.telegram.message(CHAT, "/questions")
        assert wait_for(
            lambda: any(
                int(call["params"].get("offset", 0)) > command["update_id"] for call in tg.telegram.of("getUpdates")
            ),
            TG_WAIT,
            0.2,
        )
        mark_closed(tg, second, "dismiss")
    finally:
        gate.set()

    tg.telegram.message(CHAT, "/help")
    assert wait_sent(tg.telegram, lambda text: all(command in text for command in ("/questions", "/sessions")))
    assert [item["id"] for item in tg.get_json("/api/user-questions?open=1")] == [first]
    assert wait_sent(tg.telegram, lambda text: "Which later report?" in text, timeout=0) == []


def test_closed_telegram_card_is_cleaned_with_question_notifications_disabled(shared_tg):
    """backend-ops-wave2 D8b: Disabled question notifications still allow edit-in-place cleanup of an already delivered card."""
    tg = shared_tg
    _, client = tg._shared_w1
    qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
    _, _, unchanged = question_message(tg, client, "Which day?")
    saved_card(tg, mid)
    set_kind(tg, "question", False)

    mark_closed(tg, qid, "dismiss")
    assert tg.post_json(f"/api/user-questions/{qid}/dismiss", {})[0] == 409
    expect_edit(tg.telegram, mid, call["params"]["text"] + "\n\nDismissed on board")
    tg_quiet()
    assert deletes_for(tg.telegram, mid) == []
    assert deletes_for(tg.telegram, unchanged) == edited_to(tg.telegram, unchanged) == []


def closed_card_with_one_option_answer(tg):
    """Return (qid, call, mid, closed text) for a saved two-option question card on shared_tg."""
    _, client = tg._shared_w1
    qid, call, mid = question_message(tg, client, "Which report?", ["One", "Two"])
    saved_card(tg, mid)
    assert call["params"]["message_thread_id"] == 101
    return qid, call, mid, call["params"]["text"] + "\n\nAnswered on board: One"


def test_external_close_edits_in_place_without_deleting(shared_tg):
    """backend-ops-wave2 D8b: Board-side answer edits the card directly to 'Answered on board: One' with empty
    inline keyboard and never calls deleteMessage."""
    tg = shared_tg
    qid, _, mid, closed_text = closed_card_with_one_option_answer(tg)
    tg.telegram.delete_always[mid] = 400

    mark_closed(tg, qid, "api-answer", "One")
    expect_edit(tg.telegram, mid, closed_text)
    tg_quiet()
    assert deletes_for(tg.telegram, mid) == []
    assert edited_to(tg.telegram, mid) == [closed_text]


# ---- telegram-questions D10, D13: other alerts

LAYOUT_QUESTIONS = [
    {
        "question": "Which layout?",
        "header": "Layout",
        "multiSelect": False,
        "options": [{"label": "Table", "description": "A click opens it"}, {"label": "Side by side"}],
    },
    {"question": "Which checks?", "header": "Checks", "multiSelect": True, "options": [{"label": "Lint"}]},
]


def test_ask_user_question_alert_lists_questions_and_options(shared_tg):
    """Supergroup D9. backend-ops-wave2 D5/D7: an SDK Claude AskUserQuestion alert sends interactive step 1/2
    with numbered options (" — description" when present), board link, reply hint, and number + Other buttons."""
    tg = shared_tg
    n, client = tg._shared_w1
    before = len(tg.telegram.sent(CHAT))
    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_tg1", "questions": LAYOUT_QUESTIONS}, wait=False)
    try:
        [msg] = wait_sent(tg.telegram, lambda t: "Which layout?" in t, timeout=20, after=before)
        assert msg["params"]["message_thread_id"] == 101
        assert msg["params"]["text"] == (
            f"[question 1/2] {n}\nWhich layout?\n\n1. Table — A click opens it\n2. Side by side\n\n"
            f"{board_link(tg, n)}\n\n{REPLY_HINT}"
        )
        assert keyboard(msg) == [["1", "2"], ["Other"]]
        assert buttons(msg) == [("1", "0"), ("2", "1"), ("Other", "other")]
    finally:
        post(
            tg,
            f"/api/sessions/{n}/questions/toolu_tg1/answer",
            {"answers": {"Which layout?": "Table", "Which checks?": "Lint"}},
        )
        wait_for(lambda: tg.board()["sessions"][n]["status"] == "idle", TG_WAIT, 0.05)


def test_ask_user_question_alert_cut_to_3500(shared_tg):
    """backend-ops-wave2 D5: an SDK AskUserQuestion alert over 3500 characters has its middle part cut, ending with
    "…", to exactly 3500 characters, ending with "\n\nLINK\n\nHINT", keeping its numbered and Other buttons."""
    tg = shared_tg
    n, client = tg._shared_w1
    question = "Huge layout " + "".join(f"w{i:04d}" for i in range(800))
    questions = [
        {
            "question": question,
            "header": "Layout",
            "multiSelect": False,
            "options": [{"label": "Table"}, {"label": "Side by side"}],
        }
    ]
    before = len(tg.telegram.sent(CHAT))
    tg.sdk_op(client.sid, {"op": "ask", "tool_use_id": "toolu_tg2", "questions": questions}, wait=False)
    try:
        [msg] = wait_sent(tg.telegram, lambda t: "Huge layout" in t, timeout=20, after=before)
        head, tail = f"[question] {n}\n", f"\n\n{board_link(tg, n)}\n\n{REPLY_HINT}"
        keep = QUESTION_CAP - len(head) - len(tail) - 1
        assert msg["params"]["text"] == head + question[:keep] + "…" + tail
        assert keyboard(msg) == [["1", "2"], ["Other"]]
    finally:
        post(tg, f"/api/sessions/{n}/questions/toolu_tg2/answer", {"answers": {question: "Table"}})
        wait_for(lambda: tg.board()["sessions"][n]["status"] == "idle", TG_WAIT, 0.05)


def test_permission_prompt_alert_unchanged(tg):
    """Supergroup D10. telegram-questions D13: the permission-prompt question alert ("<n> waits for you: a permission prompt") is sent
    as before, with no buttons."""
    start_linked(tg)
    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    [msg] = wait_sent(tg.telegram, lambda t: f"{n} waits for you: a permission prompt" in t)
    assert msg["params"]["message_thread_id"] == 202
    assert ("reply_markup" in msg["params"], board_link(tg, n) in msg["params"]["text"]) == (False, True)


def test_message_between_sessions_cut_to_500_without_buttons(shared_tg):
    """telegram-questions D13: a message between sessions is sent as before: cut to 500 characters, no buttons."""
    tg = shared_tg
    set_kind(tg, "messages", True)
    _, ca = tg._shared_w1
    b, _ = tg._shared_w2
    before = len(tg.telegram.sent(CHAT))
    say(ca, b, "info", "long note between sessions " + "m" * 800 + "TAILMARK")
    [msg] = wait_sent(tg.telegram, lambda t: "long note between sessions" in t, after=before)
    assert ("TAILMARK" in msg["params"]["text"], "reply_markup" in msg["params"]) == (False, False)
    assert len(msg["params"]["text"]) < 800, len(msg["params"]["text"])


def message_pair(tg):
    """Linked chat, messages setting on, two MCP sessions a and b with edges both ways: (a, b, tools of a, of b)."""
    set_kind(tg, "messages", True)
    a, ca = tg._shared_w1
    b, cb = tg._shared_w2
    return a, b, ca, cb


def test_tell_header_is_kind_id_from_to(shared_tg):
    """tg-msg header: a tell (kind info) is sent as `[info <id>] A → B`, then its text, then the board link; no
    `[message]` label."""
    tg = shared_tg
    a, b, ca, _ = message_pair(tg)
    before = len(tg.telegram.sent(CHAT))
    mid = say(ca, b, "info", "header note between sessions")["id"]
    [msg] = wait_sent(tg.telegram, lambda t: "header note between sessions" in t, after=before)
    lines = msg["params"]["text"].split("\n")
    assert (lines[0], lines[1]) == (f"[info {mid}] {a} → {b}", "header note between sessions"), lines
    assert "[message]" not in msg["params"]["text"]
    assert "http://127.0.0.1:" in msg["params"]["text"], msg["params"]["text"]


def test_answer_header_carries_re(shared_tg):
    """tg-msg header: an answer to a message has `, re <id>` inside the brackets: `[answer <id> re <qid>] B → A`."""
    tg = shared_tg
    a, b, ca, cb = message_pair(tg)
    before = len(tg.telegram.sent(CHAT))
    qid = say(ca, b, "ask", "which file holds the parser?")["id"]
    aid = say(cb, a, "answer", "parser answer text", re=qid)["id"]
    [msg] = wait_sent(tg.telegram, lambda t: "parser answer text" in t, after=before)
    lines = msg["params"]["text"].split("\n")
    assert (lines[0], lines[1]) == (f"[answer {aid} re {qid}] {b} → {a}", "parser answer text"), lines


def test_ack_without_text_not_sent(shared_tg):
    """tg-msg ack: an ack with empty or whitespace-only text is not sent to the chat at all (no empty message)."""
    tg = shared_tg
    a, b, ca, cb = message_pair(tg)
    before_init = len(tg.telegram.sent(CHAT))
    t1 = say(ca, b, "info", "first fyi to ack")["id"]
    t2 = say(ca, b, "info", "second fyi to ack")["id"]
    wait_sent(tg.telegram, lambda t: "second fyi to ack" in t, after=before_init)
    before = len(tg.telegram.sent(CHAT))
    say(cb, a, "ack", "", re=t1)
    say(cb, a, "ack", "   \n ", re=t2)
    say(ca, b, "info", "sentinel after the acks")
    assert wait_sent(tg.telegram, lambda t: "sentinel after the acks" in t, after=before)
    tg_quiet()
    after = [c["params"].get("text", "") for c in tg.telegram.sent(CHAT)[before:]]
    assert [t for t in after if "sentinel after the acks" not in t] == [], after
    assert all(t.strip() for t in texts_to(tg.telegram, CHAT)), texts_to(tg.telegram, CHAT)


def test_ack_with_text_sent_with_re_header(shared_tg):
    """tg-msg ack: an ack with text is sent with header `[ack <id> re <id>] B → A`, then its text."""
    tg = shared_tg
    a, b, ca, cb = message_pair(tg)
    before = len(tg.telegram.sent(CHAT))
    tid = say(ca, b, "info", "fyi that gets a worded ack")["id"]
    kid = say(cb, a, "ack", "on it, thanks", re=tid)["id"]
    [msg] = wait_sent(tg.telegram, lambda t: "on it, thanks" in t, after=before)
    lines = msg["params"]["text"].split("\n")
    assert (lines[0], lines[1]) == (f"[ack {kid} re {tid}] {b} → {a}", "on it, thanks"), lines


# ---- TG5 settings


def find_kinds(obj):
    """The dict in the settings that holds the per-kind switches (question, long_tool, usage, messages)."""
    if isinstance(obj, dict):
        if {"question", "long_tool", "usage", "messages"} <= set(obj):
            return obj
        for v in obj.values():
            found = find_kinds(v)
            if found is not None:
                return found
    return None


def set_kind(flotilla, kind, on):
    """Turn one kind on or off by posting the settings back with that switch changed."""
    settings = flotilla.get_json("/api/telegram")
    find_kinds(settings)[kind] = on
    status, _, body = flotilla.post_json("/api/telegram", settings)
    assert status == 200, body[:300]


def test_settings_defaults_and_linked(tg):
    """Supergroup D1/D19. TG5: GET /api/telegram has the per-kind switches, question, long_tool and usage on and messages off by default,
    and linked is null, then {chat_id, user_id, username, name} once a chat is linked; no token in it."""
    start_tg(tg)
    before = tg.get_json("/api/telegram")
    kinds = find_kinds(before)
    assert kinds is not None, before
    assert {k: kinds[k] for k in ("question", "long_tool", "usage", "messages")} == {
        "question": True,
        "long_tool": True,
        "usage": True,
        "messages": False,
    }
    link(tg)
    after = tg.get_json("/api/telegram")
    linked = after.get("linked") or {}
    assert (before.get("linked", "missing"), linked.get("chat_id"), linked.get("user_id")) == (None, CHAT, ALICE), (
        before,
        after,
    )
    assert {"chat_id", "user_id", "username", "name"} <= set(linked), linked
    assert TOKEN not in json.dumps(after)


def test_kind_turned_off_is_not_sent(shared_tg):
    """TG5: with question off, a question alert is not sent; the setting is kept in state/telegram.json."""
    tg = shared_tg
    set_kind(tg, "question", False)
    assert find_kinds(tg.get_json("/api/telegram"))["question"] is False
    assert "question" in (tg.state / "telegram.json").read_text()
    _, client = tg._shared_w1
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question="Silent question")
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT)[before:] if "Silent question" in c["params"].get("text", "")] == []


# ---- TG6 mute


def test_mute_from_chat(tg):
    """TG6: /mute 1h from the linked chat stops alerts from being sent."""
    start_linked(tg)
    tg.telegram.message(CHAT, "/mute 1h")
    tg_quiet()
    _, _, client = mcp_session(tg)
    client.call("ask_user", question="Muted question")
    tg_quiet()
    assert [c for c in tg.telegram.sent(CHAT) if "Muted question" in c["params"].get("text", "")] == []


# ---- TG2 intruder alerts


def intruder_alerts(flotilla):
    return [e for e in events_of(flotilla, "user_alert") if e.get("kind") == "telegram_intruder"]


def test_intruder_alert_carries_who_and_what(tg):
    """TG2: a dropped update from another Telegram user raises a user alert of kind telegram_intruder with their user
    id, @username, name, chat type and the first 100 characters of their text; the intruder gets no reply."""
    start_linked(tg)
    text = "A" * 100 + "BEYOND-THE-SNIPPET"
    tg.telegram.message(9999, text, username="intruder_bob", first_name="Bob")
    assert wait_for(lambda: intruder_alerts(tg), TG_WAIT, 0.03)
    [alert] = intruder_alerts(tg)
    dumped = json.dumps(alert)
    assert (
        "9999" in dumped,
        "intruder_bob" in dumped,
        "Bob" in dumped,
        "private" in dumped,
        "A" * 100 in dumped,
        "BEYOND" in dumped,
    ) == (True, True, True, True, True, False), alert
    tg_quiet()
    assert texts_to(tg.telegram, 9999) == []


def test_intruder_button_press_raises_alert(tg):
    """TG2: a button press by another user in the bound chat id raises a telegram_intruder alert naming that user and
    answers nothing."""
    start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, call, mid = question_message(tg, client, "Deploy?", ["yes", "no"])
    tg.telegram.press(CHAT, mid, dict(buttons(call))["1"], from_id=8888)
    assert wait_for(lambda: intruder_alerts(tg), TG_WAIT, 0.03)
    assert "8888" in json.dumps(intruder_alerts(tg)) and answers(tg, qid) == []


def test_intruder_alert_once_per_hour_counter_counts_all(tg):
    """TG2: one alert per intruder per hour: three messages give one alert, and the ignored counter counts all three."""
    start_linked(tg)
    before = ignored(tg)
    for i in range(3):
        tg.telegram.message(9999, f"try {i}", username="intruder_bob")
    wait_for(lambda: ignored(tg) - before >= 3, TG_WAIT, 0.03)
    tg_quiet()
    assert (len(intruder_alerts(tg)), ignored(tg) - before) == (1, 3)


def test_blocked_intruder_raises_no_alert_but_is_counted(tg):
    """TG2: POST /api/telegram/block {"user_id"} silences alerts from that user; their updates are still dropped and
    counted, and never answered."""
    start_linked(tg)
    tg.telegram.message(9999, "first try", username="intruder_bob")
    assert wait_for(lambda: intruder_alerts(tg), TG_WAIT, 0.03)
    assert tg.post_json("/api/telegram/block", {"user_id": 9999})[0] == 200
    assert tg.post_json("/api/telegram/block", {"user_id": 7777})[0] == 200
    before = ignored(tg)
    tg.telegram.message(9999, "second try", username="intruder_bob")
    tg.telegram.message(7777, "never seen before", username="intruder_eve")
    wait_for(lambda: ignored(tg) - before >= 2, TG_WAIT, 0.03)
    tg_quiet()
    assert (len(intruder_alerts(tg)), ignored(tg) - before) == (1, 2)
    assert "7777" not in json.dumps(intruder_alerts(tg))
    assert (texts_to(tg.telegram, 9999), texts_to(tg.telegram, 7777)) == ([], [])


def test_intruder_alert_forwarded_to_bound_chat(tg):
    """Supergroup D11. TG2/TG3: the intruder alert is sent to the bound chat (the kind is on by default), naming the intruder."""
    start_linked(tg)
    tg.telegram.message(9999, "let me in", username="intruder_bob")
    got = wait_sent(tg.telegram, lambda t: "intruder_bob" in t or "9999" in t)
    assert got[0]["params"]["message_thread_id"] == 303
    assert got and "intruder" in got[0]["params"]["text"].lower(), got


# ---- TG7 read-only commands

COMMANDS = ["/status", "/sessions", "/s", "/alerts", "/questions", "/messages", "/usage", "/help"]
CUT = "… (more on the board)"


def ask_bot(tg, text, from_id=None, settle=0.1, html=False):
    """Send a command from the bound chat (or another user in it); return the new sendMessage calls to that chat."""
    fake = tg.telegram
    before = len(fake.sent(CHAT))
    fake.message(CHAT, text, from_id=from_id, thread=707)
    if html:
        return wait_for(
            lambda: [c for c in fake.sent(CHAT)[before:] if c["params"].get("parse_mode") == "HTML"], 30, 0.03
        )
    wait_for(lambda: len(fake.sent(CHAT)) > before, 30, 0.03)
    time.sleep(settle)
    return fake.sent(CHAT)[before:]


def reply(tg, text, html=False):
    calls = ask_bot(tg, text, html=html)
    assert calls, f"no reply to {text}"
    assert calls[-1]["params"]["message_thread_id"] == 707
    return calls[-1]


def reply_text(tg, text):
    call = reply(tg, text, html=True)
    assert call["params"].get("parse_mode") == "HTML", call["params"]
    return call["params"]["text"]


def test_commands_registered_with_set_my_commands(tg):
    """TG7: the bot registers its commands with setMyCommands."""
    start_tg(tg)
    assert wait_for(lambda: tg.telegram.of("setMyCommands"), TG_WAIT, 0.03)
    commands = tg.telegram.of("setMyCommands")[-1]["params"]["commands"]
    commands = json.loads(commands) if isinstance(commands, str) else commands
    names = {c["command"] for c in commands}
    assert {"status", "sessions", "alerts", "questions", "messages", "usage", "help"} <= names, names


def test_status_lists_running_sessions(tg):
    """TG7: /status has one line per running session; a stopped session is not among them."""
    start_linked(tg)
    a, _ = new_idle(tg)
    b, _ = new_idle(tg)
    c, _ = new_idle(tg)
    tg.kill_runner(c)
    tg.wait_session(c, {"running": False})
    text = reply_text(tg, "/status")
    assert (a in text, b in text, c in text) == (True, True, False), text

    status, body = post(tg, "/api/workspaces", {"name": "Parser"})
    assert status == 200, body
    assert post(tg, f"/api/workspaces/{body['id']}", {"sessions": [a]})[0] == 200
    every = reply_text(tg, "/sessions")
    assert (a in every, b in every, c in every) == (True, True, True), every
    only = reply_text(tg, "/sessions Parser")
    assert (a in only, b in only, c in only) == (True, False, False), only

    n, fake_agent = new_idle(tg)
    set_status(tg, fake_agent["pid"], "waiting")
    wait_for(lambda: [a for a in events_of(tg, "user_alert") if a.get("kind") == "question"], TG_WAIT)
    tg_quiet()
    text = reply_text(tg, "/alerts")
    assert n in text and "question" in text.lower(), text


def test_session_detail(shared_tg):
    """TG7: /s <name> has the summary's first line, the last 3 chat items each cut to 300 characters, the open
    questions and the board link; /session <name> is the same."""
    tg = shared_tg
    a, _, client = mcp_session(tg)
    assert post(tg, f"/api/sessions/{a}/summary", {"text": "Owns the parser\nsecond line of the summary"})[0] == 200
    # the summary alert reaches the session (and the fake acks it) before the chat items below
    assert wait_for(
        lambda: [
            i
            for i in tg.get_json(f"/api/sessions/{a}/chat")["items"]
            if "second line of the summary" in (i.get("text") or "") and i.get("kind") == "assistant"
        ],
        TG_WAIT,
        0.03,
    )
    t0 = now_ts()
    tg.fake_append(
        f"flotilla_{a}",
        [
            user_prompt(at(t0, 0), "first prompt p1"),
            assistant(at(t0, 1), "r1", [text_block("reply r1")], usage(1, 1, 0, 0)),
            user_prompt(at(t0, 2), "second prompt p3"),
            assistant(at(t0, 3), "r2", [text_block("y" * 400 + "TAILMARK")], usage(1, 1, 0, 0)),
        ],
    )
    client.call("ask_user", question="Which parser generator?")
    tg_quiet()
    got = reply_text(tg, f"/s {a}")
    assert ("Owns the parser" in got, "second line of the summary" in got) == (True, False), got
    assert ("reply r1" in got, "second prompt p3" in got, "first prompt p1" in got, "TAILMARK" in got) == (
        True,
        True,
        False,
        False,
    ), got
    assert ("Which parser generator?" in got, board_link(tg, a) in got) == (True, True), got
    alias = reply_text(tg, f"/session {a}")
    assert "Owns the parser" in alias and board_link(tg, a) in alias, alias


def test_questions_with_answer_buttons(shared_tg):
    """TG7, telegram-questions D11: /questions sends each open ask_user question as the alert does: the full text with
    numbered options and number buttons plus Other, and a question without options with no buttons."""
    tg = shared_tg
    n, client = tg._shared_w1
    before = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question="Which database?", options=["postgres", "sqlite"])
    client.call("ask_user", question="What is the release called?")
    wait_sent(tg.telegram, lambda t: "What is the release called?" in t, after=before)
    tg_quiet()
    calls = ask_bot(tg, "/questions")
    with_q = [c for c in calls if "Which database?" in c["params"].get("text", "")]
    assert with_q, [c["params"].get("text") for c in calls]
    assert with_q[-1]["params"]["text"] == question_text(tg, n, "Which database?", ["postgres", "sqlite"])
    assert_dismiss_keyboard(with_q[-1], [["1", "2"], ["Other"]])
    plain = [c for c in calls if "What is the release called?" in c["params"].get("text", "")]
    assert plain, [c["params"].get("text") for c in calls]
    assert plain[-1]["params"]["text"] == question_text(tg, n, "What is the release called?")
    assert "reply_markup" not in plain[-1]["params"]


def test_messages_last_n(shared_tg):
    """TG7: /messages <n> gives the last n messages between sessions as `kind from → to: first line`."""
    tg = shared_tg
    a, ca = tg._shared_w1
    b, _ = tg._shared_w2
    for word in ("first", "second", "third"):
        say(ca, b, "info", f"{word} note\nmore lines")
    got = reply_text(tg, "/messages 2")
    assert (
        f"info {a} → {b}: second note" in got,
        f"info {a} → {b}: third note" in got,
        "first note" in got,
        "more lines" in got,
    ) == (True, True, False, False), got


def test_usage_and_help_and_unknown_command(shared_tg):
    """TG7: /usage is answered; /help lists the commands; an unknown command gets the help."""
    tg = shared_tg
    assert reply_text(tg, "/usage").strip()
    helped = reply_text(tg, "/help")
    assert [c for c in COMMANDS if c not in helped] == [], helped
    assert reply_text(tg, "/frobnicate") == helped
    usage_line = next((line for line in html.unescape(helped).splitlines() if "/usage" in line), "")
    assert USAGE_HELP in usage_line, helped


def test_commands_change_nothing(tg):
    """TG7: none of the commands changes anything: the event log and state/telegram.json are the same after all."""
    start_linked(tg)
    a, _ = new_idle(tg)
    tg_quiet()
    before_log, before_state = tg.export(), (tg.state / "telegram.json").read_text()
    for cmd in ("/status", "/sessions", f"/s {a}", "/alerts", "/questions", "/messages", "/usage", "/help"):
        reply(tg, cmd)
    assert (tg.export(), (tg.state / "telegram.json").read_text()) == (before_log, before_state)


def test_commands_from_other_users_get_no_reply(shared_tg):
    """TG7: a command from another user, in another chat or in the bound chat id, gets no reply."""
    tg = shared_tg
    a, _ = tg._shared_w1
    before_9999 = len(texts_to(tg.telegram, 9999))
    before_chat = len(texts_to(tg.telegram, CHAT))
    tg.telegram.message(9999, "/status")
    tg.telegram.message(CHAT, f"/s {a}", from_id=9999)
    tg_quiet()
    assert texts_to(tg.telegram, 9999)[before_9999:] == []
    assert [t for t in texts_to(tg.telegram, CHAT)[before_chat:] if a in t and "intruder" not in t.lower()] == []


def test_reply_cut_to_4000(shared_tg):
    """TG7: a reply is at most 4,000 characters, cut with "… (more on the board)"."""
    tg = shared_tg
    _, ca = tg._shared_w1
    b, _ = tg._shared_w2
    for i in range(20):
        say(ca, b, "info", f"note {i:02d} " + "z" * 280)
    got = reply_text(tg, "/messages 20")
    assert (len(got) <= 4000, got.endswith(CUT)) == (True, True), (len(got), got[-80:])


def test_session_text_is_html_escaped(shared_tg):
    """TG7: session text is HTML-escaped in replies: <script> and & in a summary arrive as &lt;script&gt; and &amp;."""
    tg = shared_tg
    a, _ = new_idle(tg)
    assert post(tg, f"/api/sessions/{a}/summary", {"text": "<script>alert(1)</script> & co"})[0] == 200
    got = reply_text(tg, f"/s {a}")
    assert ("&lt;script&gt;" in got, "<script>" in got, "&amp; co" in got) == (True, False, True), got


# ---- /usage like the board's Usage page

USAGE_HELP = "usage per limit (% used), today's tokens and cost"


def emit_windows(tg, n, windows):
    """Have session n's fake claude report these unifiedWindows (name -> {status, utilization, resetsAt})."""
    sid = tg.sdk_sid(f"flotilla_{n}")
    first = next(iter(windows))
    info = {
        "status": windows[first]["status"],
        "rateLimitType": first,
        "utilization": None,
        "resetsAt": windows[first]["resetsAt"],
        "unifiedWindows": windows,
    }
    tg.sdk_op(
        sid,
        {
            "op": "emit",
            "lines": [{"type": "rate_limit_event", "rate_limit_info": info, "uuid": f"rl-{first}", "session_id": sid}],
        },
    )
    assert wait_for(
        lambda: set(windows) <= {i["type"] for i in tg.get_json("/api/usage-left").get("limits", [])}, TG_WAIT, 0.03
    ), tg.get_json("/api/usage-left")


def day_hhmm(epoch_s):
    return time.strftime("%a %H:%M", time.localtime(epoch_s))


def usage_lines(tg):
    return [line.strip() for line in html.unescape(reply_text(tg, "/usage")).splitlines() if line.strip()]


def test_usage_one_line_per_window_in_page_order(shared_tg):
    """/usage: one line per window in the page's order (Claude's windows, then Antigravity's; in each the known
    types, then others by name), each `<b>Name</b> N% used (status), resets Day HH:MM` with the page's names;
    N = 100 × utilization rounded, a half up; the reply is HTML, so & is escaped."""
    tg = shared_tg
    n, _ = tg._shared_w1
    resets = (int(time.time()) // 60 + 2 * 24 * 60 + 7) * 60
    rows = [  # (type, utilization, status, expected name), in the expected order
        ("five_hour", 0.13, "allowed", "Five hours"),
        ("seven_day", 0.5, "allowed_warning", "Seven days"),
        ("seven_day_opus", 0.006, "allowed", "Seven days, Opus"),
        ("seven_day_sonnet", 0.987, "allowed", "Seven days, Sonnet"),
        ("overage", 0.125, "allowed", "Overage"),
        ("beta_c", 0.42, "allowed", "beta c"),
        ("seven_day_oauth_apps", 0.44, "allowed", "seven day oauth apps"),
        ("zeta_b", 0.43, "allowed", "zeta b"),
        ("agy_gemini_5h", 0.31, "allowed", "Antigravity: Gemini (5h)"),
        ("agy_gemini_weekly", 0.32, "allowed", "Antigravity: Gemini (7d)"),
        ("agy_3p_5h", 0.33, "allowed", "Antigravity: Claude & GPT (5h)"),
        ("agy_3p_weekly", 0.34, "allowed", "Antigravity: Claude & GPT (7d)"),
        ("agy_gemini_argon_wtu_weekly", 1.0, "rejected", "Antigravity: Gemini Argon (7d)"),
        ("agy_x_y", 0.41, "allowed", "Antigravity: x y"),
    ]
    used = {"overage": 13}  # 0.125: a half rounds up
    shuffled = [rows[i] for i in (12, 3, 0, 10, 7, 1, 11, 5, 9, 2, 8, 4, 6, 13)]
    emit_windows(
        tg,
        n,
        {t: {"status": s, "utilization": u, "resetsAt": resets + i * 60} for i, (t, u, s, _) in enumerate(shuffled)},
    )
    when = {t: day_hhmm(resets + i * 60) for i, (t, _, _, _) in enumerate(shuffled)}
    want = [f"<b>{name}</b> {used.get(t, round(100 * u))}% used ({s}), resets {when[t]}" for t, u, s, name in rows]
    raw = reply_text(tg, "/usage")
    assert f"<b>Antigravity: Claude &amp; GPT (5h)</b> 33% used (allowed), resets {when['agy_3p_5h']}" in raw, raw
    lines = [line.strip() for line in html.unescape(raw).splitlines() if line.strip()]
    assert [line for line in lines if line.startswith("<b>")] == want, lines
    assert lines[-1].startswith("Today: ") and " tokens, $" in lines[-1], lines


def test_usage_null_utilization_is_unknown(tg):
    """/usage: a window whose utilization is null shows `unknown` instead of `N% used`."""
    start_linked(tg)
    lines = usage_lines(tg)
    assert lines[0] == "Usage: unknown." and lines[-1].startswith("Today: ") and len(lines) == 2, lines
    n, _ = new_idle(tg)
    resets = (int(time.time()) // 60 + 3 * 60) * 60
    emit_windows(tg, n, {"seven_day": {"status": "allowed", "utilization": None, "resetsAt": resets}})
    got = [line for line in usage_lines(tg) if line.startswith("<b>")]
    assert got == [f"<b>Seven days</b> unknown (allowed), resets {day_hhmm(resets)}"], got


def continue_notice(tg):
    """Start a scratch session and return its usage-limit alert and Telegram notice."""
    from sdk_fixtures import sdk_new
    from test_auto_continue_e2e import LIMIT, error_text, limit, say as user_send

    start_linked(tg)
    set_kind(tg, "session_error", True)
    name, sid = sdk_new(tg, name="worker")
    limit(tg, sid, resets_in=3600, times=1)
    user_send(tg, "Hit the test limit", name=name)
    assert wait_for(lambda: error_text(tg, name) == LIMIT, TG_WAIT, 0.03)
    [alert] = [e for e in events_of(tg, "user_alert") if e["kind"] == "session_error"]
    [call] = wait_sent(tg.telegram, lambda text: LIMIT in text)
    assert call["params"]["message_thread_id"] == 303
    mid = delivered_id(tg.telegram, lambda text: LIMIT in text)
    return name, alert, call, mid


def continue_callback_text(fake, update):
    """Return the bot's callback acknowledgment for this exact update."""
    callback_id = update["callback_query"]["id"]
    calls = wait_for(
        lambda: [c for c in fake.of("answerCallbackQuery") if c["params"].get("callback_query_id") == callback_id],
        TG_WAIT,
        0.2,
    )
    assert calls, fake.of("answerCallbackQuery")
    return calls[0]["params"].get("text")


def test_continue_telegram_callback_survives_rename_and_restart(tg):
    """Supergroup D11/D22. D6: A linked Telegram click enables the same renamed session after serve restarts."""
    name, alert, call, mid = continue_notice(tg)
    data = f"continue:{alert['id']}"
    assert buttons(call) == [("Allow automatic continue", data)]
    assert alert["data"]["error_ts"] == tg.board()["sessions"][name]["error"]["ts"]
    path = f"/api/sessions/{name}/continue-settings"
    assert post(tg, path, {"auto_continue": False, "continue_week_left_pct": 35})[0] == 200
    before = len(events_of(tg, "session_continue_settings"))
    before_ignored = ignored(tg)
    tg.telegram.message(CHAT, "/status", from_id=43)
    tg.telegram.message(CHAT, "/mute 1h", from_id=43)
    unauthorized = tg.telegram.press(CHAT, mid, data, from_id=43)
    processed(tg.telegram, unauthorized)
    assert ignored(tg) - before_ignored == 3
    assert pending(tg) == [] and tg.get_json("/api/telegram")["muted_until"] is None
    assert wait_for(lambda: intruder_alerts(tg), TG_WAIT, 0.03), unauthorized
    assert len(events_of(tg, "session_continue_settings")) == before
    assert post(tg, f"/api/sessions/{name}/rename", {"name": "renamed"})[0] == 200
    tg.stop_server()
    start_tg(tg)
    assert continue_callback_text(tg.telegram, tg.telegram.press(CHAT, mid, data)) == ("Automatic continue is on")
    row = tg.board()["sessions"]["renamed"]
    assert (row["auto_continue"], row["continue_week_left_pct"]) == (True, 35)
    assert len(events_of(tg, "session_continue_settings")) == before + 1
    assert continue_callback_text(tg.telegram, tg.telegram.press(CHAT, mid, data)) == (
        "Automatic continue is already on"
    )
    assert len(events_of(tg, "session_continue_settings")) == before + 1
    edits = wait_for(
        lambda: [
            c
            for c in tg.telegram.non_polling()
            if c["method"] in ("editMessageReplyMarkup", "editMessageText") and c["params"].get("message_id") == mid
        ],
        TG_WAIT,
        0.2,
    )
    assert edits and buttons(edits[0]) == [], edits


def test_continue_telegram_callback_rejects_a_cleared_error(tg):
    """D6: A Telegram button for a cleared usage-limit error expires without changing settings."""
    from test_auto_continue_e2e import say as user_send

    name, alert, call, mid = continue_notice(tg)
    data = f"continue:{alert['id']}"
    assert buttons(call) == [("Allow automatic continue", data)]
    user_send(tg, "Clear the prior error", name=name)
    assert wait_for(lambda: tg.board()["sessions"][name]["error"] is None, TG_WAIT, 0.03)
    assert continue_callback_text(tg.telegram, tg.telegram.press(CHAT, mid, data)) == (
        "This usage-limit notice has expired"
    )
    assert events_of(tg, "session_continue_settings") == []


def continue_removed(tg, mid):
    """The notice's keyboard is edited to no buttons."""
    edits = wait_for(
        lambda: [
            c
            for c in tg.telegram.non_polling()
            if c["method"] in ("editMessageReplyMarkup", "editMessageText") and c["params"].get("message_id") == mid
        ],
        TG_WAIT,
        0.2,
    )
    assert edits and buttons(edits[0]) == [], edits


@pytest.mark.parametrize("scope", ["board", "session"])
def test_continue_telegram_already_on_removes_button(tg, scope):
    """D6: a click on an already enabled notice removes the button without another settings event."""
    name, alert, call, mid = continue_notice(tg)
    data = f"continue:{alert['id']}"
    assert buttons(call) == [("Allow automatic continue", data)]
    path, settings = "/api/settings", {"auto_continue": True}
    if scope == "session":
        path = f"/api/sessions/{name}/continue-settings"
        settings["continue_week_left_pct"] = 35
    assert post(tg, path, settings)[0] == 200
    assert tg.board()["sessions"][name]["error"]["ts"] == alert["data"]["error_ts"]
    before = len(events_of(tg, "session_continue_settings"))
    assert continue_callback_text(tg.telegram, tg.telegram.press(CHAT, mid, data)) == (
        "Automatic continue is already on"
    )
    assert len(events_of(tg, "session_continue_settings")) == before
    continue_removed(tg, mid)


def test_continue_telegram_cleared_error_removes_button(tg):
    """D6: a linked click for a usage-limit error that has cleared answers that the notice expired, removes that
    notice's button and changes no settings."""
    from test_auto_continue_e2e import say as user_send

    name, alert, call, mid = continue_notice(tg)
    data = f"continue:{alert['id']}"
    assert buttons(call) == [("Allow automatic continue", data)]
    user_send(tg, "Clear the prior error", name=name)
    assert wait_for(lambda: tg.board()["sessions"][name]["error"] is None, TG_WAIT, 0.03)
    assert continue_callback_text(tg.telegram, tg.telegram.press(CHAT, mid, data)) == (
        "This usage-limit notice has expired"
    )
    assert events_of(tg, "session_continue_settings") == []
    continue_removed(tg, mid)


def test_private_card_migration(tg):
    """D2: Retire private links and mappings permanently while keeping user settings."""
    start_tg(tg, token=False)
    _, _, client = mcp_session(tg)
    qid = client.call("ask_user", question="Legacy card?")["id"]
    tg.stop_server()
    path = tg.state / "telegram.json"
    mute = minutes_ago(-60)
    path.write_text(
        json.dumps(
            {
                "linked": {"chat_id": 42, "user_id": 42, "name": "Alice", "username": "alice"},
                "questions": {"17": {"id": qid, "options": [], "text": "Legacy card?"}},
                "blocked": [8],
                "kinds": {"usage": False},
                "muted_until": mute,
            }
        )
    )
    path.chmod(0o600)
    start_tg(tg)
    for _ in range(2):
        view = tg.get_json("/api/telegram")
        assert view["linked"] is None
        assert view["kinds"]["usage"] is False
        assert view["muted_until"] == mute
        set_kind(tg, "messages", True)
        saved = json.loads(path.read_text())
        assert saved["blocked"] == [8]
        assert not saved.get("questions") and not saved.get("linked")
        tg.stop_server()
        start_tg(tg)
    link(tg)
    processed(tg.telegram, tg.telegram.message(CHAT, "stale", reply_to=17, thread=101))
    assert answers(tg, qid) == []
    mark_closed(tg, qid, "dismiss")
    tg_quiet()
    assert not deletes_for(tg.telegram, 17) and not edited_to(tg.telegram, 17)
    for method in ("sendMessage", "editMessageText", "deleteMessage"):
        assert not tg.telegram.of(method, 42)


@pytest.mark.parametrize("linked", [False, True])
def test_membership_polling_and_foreign_entry(tg, linked):
    """D6: Report only the foreign entry, including its actor and group."""
    start_tg(tg)
    fake = tg.telegram
    if linked:
        link(tg)
    processed(fake, fake.membership(CHAT, 71))
    allowed = fake.of("getUpdates")[-1]["params"].get("allowed_updates", [])
    assert {"message", "callback_query", "my_chat_member"} <= set(
        json.loads(allowed) if isinstance(allowed, str) else allowed
    )
    assert intruder_alerts(tg) == [] and pending(tg) == []
    processed(fake, fake.membership(-10099, 76543))
    [event] = intruder_alerts(tg)
    assert "76543" in json.dumps(event) and "-10099" in json.dumps(event)
    assert pending(tg) == []
    assert not fake.sent(-10099) and not fake.of("createForumTopic", -10099)


@pytest.mark.parametrize("linked", [False, True])
def test_foreign_updates_do_not_authorize_actions(tg, linked):
    """D7, D22: Reject private and foreign messages and callbacks, including Alice's."""
    start_tg(tg)
    fake = tg.telegram
    mid, data = 17, "0"
    if linked:
        link(tg)
        _, _, client = mcp_session(tg)
        qid, call, mid = question_message(tg, client, "Approve release?", ["Yes", "No"])
        data = dict(buttons(call))["1"]
    before = ignored(tg)
    fake.message(ALICE, "/start")
    fake.message(-10099, "/mute 1h", from_id=52)
    fake.message(-10099, "Yes", from_id=53, reply_to=mid)
    processed(fake, fake.press(-10099, mid, data, from_id=54))
    assert ignored(tg) - before == 4
    assert len(intruder_alerts(tg)) == 4
    assert pending(tg) == [] and tg.get_json("/api/telegram")["muted_until"] is None
    assert not fake.sent(ALICE) and not fake.sent(-10099) and not fake.of("answerCallbackQuery")
    if linked:
        processed(fake, fake.press(-10099, mid, data, from_id=ALICE))
        processed(
            fake,
            fake.push(
                {
                    "callback_query": {
                        "from": actor(ALICE),
                        "id": "inline",
                        "inline_message_id": "unscoped",
                        "data": data,
                    }
                }
            ),
        )
        assert answers(tg, qid) == []
        assert [q["id"] for q in tg.get_json("/api/user-questions?open=1")] == [qid]


def test_reporting_survives_mute_and_toggle(tg):
    """D8: Count blocked and repeated attempts while forwarding is suppressed."""
    fake = start_linked(tg)
    processed(fake, fake.message(CHAT, "/mute 1h"))
    before = ignored(tg)
    fake.message(7, "/start")
    processed(fake, fake.message(7, "/start"))
    assert (ignored(tg) - before, len(intruder_alerts(tg))) == (2, 1)
    assert tg.post_json("/api/telegram/block", {"user_id": 7})[0] == 200
    processed(fake, fake.message(7, "again"))
    assert (ignored(tg) - before, len(intruder_alerts(tg))) == (3, 1)
    set_kind(tg, "telegram_intruder", False)
    assert reply(tg, "/mute off")["params"]["text"] == "Unmuted."
    processed(fake, fake.message(8, "/start"))
    assert (ignored(tg) - before, len(intruder_alerts(tg))) == (4, 2)
    assert not any("intruder" in t.lower() for t in texts_to(fake, CHAT))


@pytest.mark.parametrize("thread", [None, 707])
def test_link_origin_and_restart(tg, thread):
    """D18–D20: Keep both acknowledgements in the request topic and persist the approved pair."""
    start_tg(tg)
    identity = request(tg, thread=thread)
    pending_before = pending(tg)
    for action in ("approve", "reject"):
        status, _, body = tg.post_json(f"/api/telegram/{action}", {**identity, "chat_id": 42})
        assert status == 404 and json.loads(body)["detail"] == "no pending request from chat 42"
        assert pending(tg) == pending_before
    approve(tg, identity)
    assert texts_to(tg.telegram, CHAT) == [WAITING, LINKED]
    for call in tg.telegram.sent():
        params = call["params"]
        assert params["chat_id"] == CHAT and params.get("message_thread_id") == thread
        assert ("message_thread_id" in params) == (thread is not None)
    tg.stop_server()
    start_tg(tg)
    assert tg.get_json("/api/telegram")["linked"] == {
        "chat_id": CHAT,
        "user_id": ALICE,
        "name": "Alice",
        "username": "alice",
    }


def test_missing_link_origin_never_falls_back(tg):
    """D19: Never redirect the link acknowledgement from a vanished topic."""
    start_tg(tg)
    identity = request(tg, thread=707)
    tg.telegram.send_errors.append((400, "Bad Request: message thread not found"))
    approve(tg, identity)
    assert reply(tg, "/mute off")["params"]["text"] == "Unmuted."
    assert {c["params"]["message_thread_id"] for c in tg.telegram.sent() if c["params"]["text"] == LINKED} == {707}
    assert not any(p["text"] == LINKED for p, _ in tg.telegram.delivered)


def test_empty_questions_and_general_help(tg):
    """D12, D13: Keep empty questions in 707 and omit the thread for General."""
    start_linked(tg)
    assert reply(tg, "/questions")["params"]["text"] == "No open questions."
    before = len(tg.telegram.sent())
    tg.telegram.message(CHAT, "/help")
    [help_call] = wait_sent(tg.telegram, lambda t: "/questions" in t, after=before)
    assert "message_thread_id" not in help_call["params"]
    assert all(c["params"]["name"] in TOPICS for c in tg.telegram.of("createForumTopic"))


def test_other_on_topic_copy_after_restart(tg):
    """D14, D16, backend-ops-wave2 D8b: A persisted Other prompt answers the copy and edits both cards in place with empty keyboard."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, orig_call, original = question_message(tg, client, "Release branch?", ["main"])
    before = len(fake.delivered)
    copy = reply(tg, "/questions")
    mid = delivered_id(fake, lambda t: "Release branch?" in t, after=before)
    saved_card(tg, mid)
    press_other(tg, copy, mid)
    [prompt] = wait_sent(fake, lambda t: t.startswith(OTHER_PROMPT))
    assert prompt["params"]["message_thread_id"] == 707 and markup_of(prompt["params"])["force_reply"]
    prompt_mid = delivered_id(fake, lambda t: t.startswith(OTHER_PROMPT))
    tg_quiet()
    tg.stop_server()
    start_tg(tg)
    processed(fake, fake.message(CHAT, "unrelated", thread=707))
    assert answers(tg, qid) == []
    processed(fake, fake.message(CHAT, "release", reply_to=prompt_mid))
    expect_edit(fake, original, orig_call["params"]["text"] + "\n\nAnswered: release")
    expect_edit(fake, mid, copy["params"]["text"] + "\n\nAnswered: release")
    assert deletes_for(fake, original) == deletes_for(fake, mid) == []
    assert answers(tg, qid) in (["release"], [["release"]])
    assert deletes_for(fake, prompt_mid) == edited_to(fake, prompt_mid) == []


def start_with_topics(tg, topics):
    """Load known topic IDs, then approve Alice through the board."""
    tg.state.mkdir(exist_ok=True)
    path = tg.state / "telegram.json"
    path.write_text(json.dumps({"topics": topics}))
    path.chmod(0o600)
    start_linked(tg)


def test_missing_alert_topic_recovered_once(tg):
    """D4: Replace only Alerts, retry in order and persist the replacement."""
    start_with_topics(tg, TOPICS)
    fake = tg.telegram
    _, _, client = mcp_session(tg)
    fake.topic_script["Alerts"] = [404]
    fake.send_errors.append((400, "Bad Request: message thread not found"))
    for text in ("notice one", "notice two"):
        client.call("alert_user", text=text)
    assert wait_for(lambda: any("notice two" in p["text"] for p, _ in fake.delivered), TG_WAIT)
    assert json.loads((tg.state / "telegram.json").read_text())["topics"] == {**TOPICS, "Alerts": 404}
    tg.stop_server()
    start_tg(tg)
    _, _, client = mcp_session(tg, name="later")
    client.call("alert_user", text="notice three")
    assert wait_for(lambda: any("notice three" in p["text"] for p, _ in fake.delivered), TG_WAIT)
    assert [(c["params"]["chat_id"], c["params"]["name"]) for c in fake.of("createForumTopic")] == [(CHAT, "Alerts")]
    assert [c["params"]["message_thread_id"] for c in fake.sent() if "notice " in c["params"]["text"]] == [
        303,
        404,
        404,
        404,
    ]
    assert [
        (p["chat_id"], p["message_thread_id"], p["text"].splitlines()[1])
        for p, _ in fake.delivered
        if "notice " in p["text"]
    ] == [(CHAT, 404, f"notice {word}") for word in ("one", "two", "three")]


def test_send_errors_do_not_replace_topics(tg):
    """D5: Retry a 500 on the same thread and drop an unrelated 400."""
    start_with_topics(tg, TOPICS)
    fake = tg.telegram
    _, _, client = mcp_session(tg)
    fake.send_errors.append((500, "Internal Server Error"))
    client.call("alert_user", text="retry this")
    assert wait_for(lambda: any("retry this" in p["text"] for p, _ in fake.delivered), TG_WAIT)
    fake.send_errors.append((400, "Bad Request: can't parse entities"))
    client.call("alert_user", text="drop this")
    client.call("alert_user", text="last notice")
    assert wait_for(lambda: any("last notice" in p["text"] for p, _ in fake.delivered), TG_WAIT)
    assert fake.of("createForumTopic") == []
    assert [
        (p["message_thread_id"], p["text"].splitlines()[1])
        for p in (c["params"] for c in fake.sent())
        if "[agent_alert]" in p["text"]
    ] == [(303, "retry this"), (303, "retry this"), (303, "drop this"), (303, "last notice")]


def test_failed_topic_creation_never_sends_to_general(tg):
    """D5: A failed Questions creation cannot leak the card to General or Alerts."""
    fake = tg.telegram
    fake.topic_script["Questions"] = ["Bad Request: not enough rights"] * 10
    start_with_topics(tg, {"Approvals": 202, "Alerts": 303})
    _, _, client = mcp_session(tg)
    client.call("ask_user", question="Missing topic?")
    client.call("alert_user", text="Finished dispatch")
    assert wait_sent(fake, lambda t: "Finished dispatch" in t)
    assert fake.of("createForumTopic", CHAT)
    assert not any("Missing topic?" in c["params"]["text"] for c in fake.sent())


def test_unlink_drops_already_queued_alerts(tg):
    """D21: Drop pending deliveries even if another send is in flight at unlink."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg)
    gate = threading.Event()
    fake.hold_send = ("hold delivery", gate)
    try:
        client.call("alert_user", text="hold delivery")
        assert wait_sent(fake, lambda t: "hold delivery" in t)
        client.call("alert_user", text="queued before unlink")
        assert tg.post_json("/api/telegram/unlink", {})[0] == 200
        client.call("alert_user", text="raised after unlink")
    finally:
        gate.set()
    link(tg)
    assert not any("unlink" in t for t in texts_to(fake, CHAT))


def test_usage_goes_to_alerts(tg):
    """D11: Forward the usage threshold alert to Alerts."""
    start_linked(tg)
    name, _, _ = mcp_session(tg)
    emit_windows(tg, name, {"five_hour": {"status": "rejected", "utilization": 1, "resetsAt": int(time.time()) + 3600}})
    [call] = wait_sent(tg.telegram, lambda t: t.startswith("[usage]"))
    assert call["params"]["message_thread_id"] == 303


def test_expired_request_cannot_decide_replacement(tg):
    """D20, D23: Neither stale button for Alice can decide Bob's request in the same group."""
    start_tg(tg)
    expires = int(time.time()) + 4
    alice = request(tg, date=expires - 3600, thread=707)
    assert wait_for(lambda: time.time() >= expires + 0.1, 6, 0.05)
    bob = request(tg, from_id=43, thread=808)
    assert alice["request_id"] != bob["request_id"]
    [current] = pending(tg)
    assert current["user_id"] == 43 and current["first_name"] == "Bob"
    for action in ("approve", "reject"):
        status, _, _ = tg.post_json(f"/api/telegram/{action}", alice)
        assert status == 404
        assert pending(tg) == [current]
        assert tg.get_json("/api/telegram")["linked"] is None
    assert texts_to(tg.telegram, CHAT) == [WAITING, WAITING]
    approve(tg, bob)
    linked = tg.get_json("/api/telegram")["linked"]
    assert (linked["user_id"], linked["name"]) == (43, "Bob")
    assert tg.telegram.sent(CHAT)[-1]["params"]["message_thread_id"] == 808


def test_membership_entries_only(tg):
    """D6: Report additions from left or kicked, excluding promotions, removals and private blocks."""
    start_tg(tg)
    fake = tg.telegram
    for uid, (cid, old, new) in enumerate(
        [
            (-10099, "member", "administrator"),
            (-10099, "administrator", "left"),
            (-10099, "member", "kicked"),
            (-10099, "left", "restricted"),
            (84, "member", "kicked"),
            (85, "kicked", "member"),
        ],
        80,
    ):
        processed(fake, fake.membership(cid, uid, old, new, is_member=False))
    assert intruder_alerts(tg) == []
    for old in ("left", "kicked"):
        for new in ("member", "administrator", "restricted"):
            before = len(intruder_alerts(tg))
            uid = 65430 + before
            processed(fake, fake.membership(-10099, uid, old, new))
            events = intruder_alerts(tg)[before:]
            assert len(events) == 1, (old, new, events)
            [event] = events
            assert str(uid) in json.dumps(event) and "-10099" in json.dumps(event)
    assert pending(tg) == [] and not fake.sent() and not fake.of("createForumTopic")


def test_inaccessible_other_never_uses_general(tg):
    """D14: Recover the saved topic or decline Other when Telegram omits the message thread."""
    fake = start_linked(tg)
    _, _, client = mcp_session(tg)
    qid, _, _ = question_message(tg, client, "Choose build?", ["Stable", "Canary"])
    before = len(fake.delivered)
    copy = reply(tg, "/questions")
    mid = delivered_id(fake, lambda t: "Choose build?" in t, after=before)
    saved_card(tg, mid)
    before = len(fake.sent())
    processed(
        fake,
        fake.push(
            {
                "callback_query": {
                    "id": "inaccessible",
                    "from": actor(ALICE),
                    "data": dict(buttons(copy))["Other"],
                    "message": {"chat": chat(CHAT), "message_id": mid, "date": 0},
                }
            }
        ),
    )
    fake.message(CHAT, "/mute off", thread=707)
    assert wait_sent(fake, lambda t: t == "Unmuted.", after=before)
    followups = [c["params"] for c in fake.sent()[before:] if c["params"]["text"] != "Unmuted."]
    assert [(p["chat_id"], p.get("message_thread_id")) for p in followups] in ([], [(CHAT, 707)])
    assert answers(tg, qid) == []
