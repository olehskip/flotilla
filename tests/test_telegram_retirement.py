"""Check Telegram cleanup after the lifecycle event closes requests in the fold."""

import asyncio
from copy import deepcopy

import pytest
from _policy_fixtures import _session_event
from telegram_fixtures import CHAT, buttons
from test_telegram_tidy import (
    _drain_queue,
    _inproc_telegram,
    _load_tg_json,
    _make_event_for_kind,
    _reply_markup_of,
)

from flotilla.coordination import alerts

A, B = "sid-a", "sid-b"
FORGET = {"type": "session_forget", "name": "mgr"}
REPLACE = {"type": "runner_starting", "session": A}


@pytest.fixture
def linked():
    """Create a linked group with two running sessions and isolated storage."""
    with asyncio.Runner() as runner, _inproc_telegram(fast_backoff=0.1) as group:
        server, telegram, fake = group
        server.log.append_many(_session_event("mgr", A, role="manager"))
        server.log.append_many(_session_event("worker", B))
        yield server, telegram, fake, runner.run


def _notify(server, event):
    """Notify Telegram only after the real lifecycle fold."""
    server.log.append(dict(event))
    server.telegram.notify(server.log.events[-1])


def _deliver(linked, mid, event):
    """Send an alert to the fake group and return the saved message text."""
    _, telegram, fake, run = linked
    fake.next_message_id[CHAT] = mid - 1
    telegram.notify(event)
    run(_drain_queue(telegram))
    params, delivered = fake.delivered[-1]
    assert delivered == mid
    return params["text"]


def _driver(server, sid, key, kind="question", *, multiple=False):
    """Open a driver prompt and return its alert event."""
    prompt = {
        "id": key,
        "kind": kind,
        "tool": "Bash" if kind == "permission" else "requestUserInput",
        "tool_use_id": f"tool-{key}",
        "questions": [
            {"question": "Proceed?", "options": [{"label": "Allow"}, {"label": "Deny"}]}
        ],
    }
    if multiple:
        prompt["questions"].append({"question": "Why?", "options": []})
    alert = alerts.ensure_driver_question_alert(server, sid, prompt)
    return next(e for e in reversed(server.log.events) if e.get("id") == alert["id"])


def _question_with_prompt(linked):
    """Deliver an ordinary question, its copy and an Other reply prompt."""
    server, telegram, fake, run = linked
    _deliver(linked, 11, _make_event_for_kind(server, "question", A, 1))
    telegram.send_questions(CHAT)
    run(_drain_queue(telegram))
    other = dict(buttons(fake.sent()[0]))["Other"]
    run(telegram.handle(fake.press(CHAT, 11, other)))
    run(_drain_queue(telegram))
    assert [mid for _, mid in fake.delivered] == [11, 12, 13]


def _assert_deletes(telegram, *mids):
    """Check all queued deletes, including duplicates and the destination."""
    params = [
        item["params"] for item in telegram.queue if item["method"] == "deleteMessage"
    ]
    assert sorted(params, key=lambda p: p["message_id"]) == [
        {"chat_id": CHAT, "message_id": mid} for mid in mids
    ]


def test_stop_keeps_secret_until_forget(linked):
    """D1. Delete the pending secret only on forget and persist success."""
    server, telegram, fake, run = linked
    _deliver(linked, 1007, _make_event_for_kind(server, "secret_request", A, 1))
    _notify(server, _session_event("mgr", A, running=False)[-1])
    assert server.log.board["secret_requests"]["sr1"]["state"] == "pending"
    _assert_deletes(telegram)
    _notify(server, FORGET)
    _assert_deletes(telegram, 1007)
    run(_drain_queue(telegram))
    assert [c["params"] for c in fake.of("deleteMessage")] == [
        {"chat_id": CHAT, "message_id": 1007}
    ]
    assert _load_tg_json(server)["secret_cards"]["sr1"]["cleaned"] is True


@pytest.mark.parametrize("preference", ["muted", "disabled"])
def test_forget_cleans_owned_cards_despite_preferences(linked, preference):
    """D2. Delete every copy, prompt and approval belonging to the forgotten session."""
    server, telegram, _, run = linked
    _question_with_prompt(linked)
    _deliver(linked, 14, _make_event_for_kind(server, "session_start", A, 2))
    _deliver(linked, 15, _make_event_for_kind(server, "question", B, 3))
    if preference == "muted":
        telegram.mute("2099-01-01T00:00:00.000Z")
    else:
        telegram.set_kinds({"question": False})
    _notify(server, FORGET)
    _assert_deletes(telegram, 11, 12, 13, 14)
    run(_drain_queue(telegram))
    saved = _load_tg_json(server)
    assert saved["manager_cards"]["ma-session_start-2"]["cleaned"] is True
    assert all(saved["questions"][str(mid)]["cleaned"] for mid in (11, 12, 13))
    assert not saved["questions"]["15"].get("cleaned")


@pytest.mark.parametrize("event", [FORGET, REPLACE], ids=["forget", "replace"])
def test_retirement_cleans_cancelled_driver_copies(linked, event):
    """D3. Delete both kinds of cancelled prompt and preserve the other session."""
    server, telegram, _, _ = linked
    permission = _driver(server, A, "permission", "permission")
    question = _driver(server, A, "question")
    _deliver(linked, 21, permission)
    _deliver(linked, 22, question)
    cards = telegram.state["questions"]
    cards["23"], cards["24"] = dict(cards["21"]), dict(cards["22"])
    other = _driver(server, B, "other")
    _deliver(linked, 25, other)
    _notify(server, event)
    _assert_deletes(telegram, 21, 22, 23, 24)
    rows = server.log.board["user_alerts"]
    for prompt in (permission, question):
        row = rows[prompt["id"]]
        assert row["resolved_ts"] == row["seen_ts"] == server.log.events[-1]["ts"]
    assert rows[other["id"]]["resolved_ts"] is None


def test_runner_replacement_preserves_durable_requests_and_other_answers(linked):
    """D4. Persist only the surviving partial answers and keep durable cards open."""
    server, telegram, _, _ = linked
    for mid, kind in enumerate(("secret_request", "session_start", "question"), 1):
        _deliver(linked, mid, _make_event_for_kind(server, kind, A, mid))
    first = _driver(server, A, "first", multiple=True)
    other = _driver(server, B, "other", multiple=True)
    retained = {other["id"]: {"Proceed?": "Deny"}}
    telegram.state["ask_tool_answers"] = {
        first["id"]: {"Proceed?": "Allow"}, **deepcopy(retained)
    }
    telegram.save()
    _notify(server, REPLACE)
    assert _load_tg_json(server)["ask_tool_answers"] == retained
    _assert_deletes(telegram)
    board = server.log.board
    assert board["secret_requests"]["sr1"]["state"] == "pending"
    assert board["manager_actions"]["ma-session_start-2"]["status"] == "pending_approval"
    assert board["questions"]["q3"]["dismissed_ts"] is None


def test_repeated_notification_preserves_pending_retry(linked):
    """D5. Preserve retry progress and skip an already cleaned secret."""
    server, telegram, fake, run = linked
    _deliver(linked, 1007, _make_event_for_kind(server, "secret_request", A, 1))
    fake.delete_script[1007] = [500, 200]
    _notify(server, FORGET)
    _assert_deletes(telegram, 1007)
    [original] = telegram.queue
    fresh = deepcopy(original)

    async def retry():
        """Notify again during the backoff after the first failed call."""
        sender = asyncio.create_task(_drain_queue(telegram))
        async with asyncio.timeout(5):
            while not fake.of("deleteMessage") or original == fresh:
                assert not sender.done()
                await asyncio.sleep(0)
            pending = deepcopy(original)
            _notify(server, {"type": "runner_starting", "session": B})
            assert list(telegram.queue) == [pending]
            assert telegram.queue[0] is original
            await sender

    run(retry())
    assert len(fake.of("deleteMessage")) == 2
    assert _load_tg_json(server)["secret_cards"]["sr1"]["cleaned"] is True
    telegram.reconcile_questions()
    _assert_deletes(telegram)


def test_refusals_use_folded_outcomes_and_skip_force_reply(linked):
    """D6. Edit declined secrets and cancelled driver cards only on refusal."""
    server, telegram, fake, run = linked
    _question_with_prompt(linked)
    driver = _deliver(linked, 21, _driver(server, A, "permission", "permission"))
    secret = _deliver(linked, 1007, _make_event_for_kind(server, "secret_request", A, 2))
    fake.delete_always.update({13: 403, 21: 403, 1007: 403})
    _notify(server, FORGET)
    _assert_deletes(telegram, 11, 12, 13, 21, 1007)
    run(_drain_queue(telegram))
    edits = fake.of("editMessageText")
    assert sorted((c["params"]["message_id"], c["params"]["text"]) for c in edits) == [
        (21, driver + "\n\nCancelled"),
        (1007, secret + "\n\nDeclined on board"),
    ]
    assert all(_reply_markup_of(c) == {"inline_keyboard": []} for c in edits)
    assert fake.of("editMessageReplyMarkup") == []
