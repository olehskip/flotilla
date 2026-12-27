"""specs/sent-shows-at-once.md: a prompt shows in the chat from its queue-operation enqueue record; the later user
record or queued_command attachment with the same text adds nothing (D1-D8, D10)."""

import base64

from hypothesis import given, settings
from hypothesis import strategies as st

from board_fixtures import at
from conftest import needs_screen, wait_for
from ctl_fixtures import held_turn, new_idle, now_ts, start
from flotilla.lifecycle.chat import ChatReader

T1 = "2026-11-16T10:00:00.000Z"
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nnot really an image").decode()
PEER = '<flotilla-peer from="lead" kind="ask" id="m12">can you review MR 4?</flotilla-peer>'
ALERT = '<flotilla-alert kind="session">lead stopped.</flotilla-alert>'
NOTIFICATION = ("<task-notification>\n<task-id>b7f3</task-id>\n<status>completed</status>\n"
                "<summary>Background command finished</summary>\n</task-notification>")
CROSS = ('<cross-session-message from="uds:/run/user/1000/cc-socks/4064.sock" hop-chain="e80e" from-name="other" '
         'from-mode="bypass">\nhello there\n</cross-session-message>')


# ---- transcript records as Claude writes them

def enqueue(ts, content):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": ts, "sessionId": "s", "content": content}


def user(ts, content):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}}


def queued_command(ts, prompt):
    return {"type": "attachment", "timestamp": ts, "attachment": {"type": "queued_command", "prompt": prompt}}


def image_block():
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}


def read(*records):
    reader = ChatReader()
    for r in records:
        reader.add(r)
    return reader


def users(items):
    return [i for i in items if i.get("kind") == "user"]


# ---- D1-D7: the chat reader

def test_enqueue_shows_the_prompt_and_its_queued_command_adds_nothing():
    """D1: enqueue("fix the bug", t1) alone gives one user item with ts t1; the later queued_command with the same
    text and timestamp adds no second item."""
    reader = read(enqueue(T1, "fix the bug"))
    assert reader.items == [{"kind": "user", "ts": T1, "text": "fix the bug"}]
    reader.add(queued_command(T1, "fix the bug"))
    assert reader.items == [{"kind": "user", "ts": T1, "text": "fix the bug"}]


def test_idle_enqueue_then_user_record_is_one_item_with_the_enqueue_ts():
    """D2: enqueue("hi", t1) then the user record "hi" at t1+0.01 s gives exactly one user item "hi" with ts t1."""
    reader = read(enqueue(T1, "hi"), user(at(T1, 0.01), "hi"))
    assert reader.items == [{"kind": "user", "ts": T1, "text": "hi"}]


def test_two_sends_of_the_same_text_are_two_items():
    """D3 (with D1 for the state after the enqueues): two enqueues "yep" then two queued_command "yep" give exactly
    two user items "yep"; each queued text is matched once."""
    t2 = at(T1, 5)
    reader = read(enqueue(T1, "yep"), enqueue(t2, "yep"))
    assert [(i["kind"], i["text"]) for i in reader.items] == [("user", "yep"), ("user", "yep")]
    reader.add(queued_command(T1, "yep"))
    reader.add(queued_command(t2, "yep"))
    assert [(i["kind"], i["text"]) for i in reader.items] == [("user", "yep"), ("user", "yep")]


def test_image_prompt_shows_from_its_queued_command_only():
    """D4: an enqueue with content null adds no item; the queued_command whose prompt is [text "look", image] then
    gives one user item "look" with one image."""
    reader = read(enqueue(T1, None))
    assert reader.items == []
    reader.add(queued_command(T1, [{"type": "text", "text": "look"}, image_block()]))
    assert [(i["kind"], i["text"], len(i.get("images") or [])) for i in reader.items] == [("user", "look", 1)]


def test_text_match_ignores_surrounding_whitespace():
    """D5 (with D1 for the state after the enqueue): enqueue("  hi\\n") then the user record "hi" is one user item."""
    reader = read(enqueue(T1, "  hi\n"))
    assert len(users(reader.items)) == 1, reader.items
    reader.add(user(at(T1, 0.01), "hi"))
    assert len(users(reader.items)) == 1, reader.items
    assert len(reader.items) == 1, reader.items


def test_task_notification_enqueue_gives_one_notice_as_today():
    """D6: a <task-notification> enqueue followed by its user record gives one notice item, as the record alone does
    today, and no user item."""
    got = read(enqueue(T1, NOTIFICATION), user(at(T1, 0.01), NOTIFICATION)).items
    assert [i["kind"] for i in got] == ["notice"], got
    assert got == read(user(at(T1, 0.01), NOTIFICATION)).items


def test_peer_enqueue_gives_one_message_item_as_today():
    """D6: a <flotilla-peer> enqueue followed by its user record gives one message item (as today)."""
    got = read(enqueue(T1, PEER), user(at(T1, 0.01), PEER)).items
    assert [(i["kind"], i["text"]) for i in got] == [("message", "can you review MR 4?")], got


def test_alert_enqueue_gives_one_alert_item_as_today():
    """D6: a <flotilla-alert> enqueue followed by its queued_command gives one alert item (as today)."""
    got = read(enqueue(T1, ALERT), queued_command(T1, ALERT)).items
    assert [(i["kind"], i["text"]) for i in got] == [("alert", "lead stopped.")], got


def test_cross_session_message_enqueue_gives_no_user_item():
    """D6: a <cross-session-message ...> enqueue gives no user item."""
    assert users(read(enqueue(T1, CROSS)).items) == []


def test_user_record_never_enqueued_shows_as_today():
    """D7: a user record whose text was never enqueued gives its user item, with the record's ts."""
    assert read(user(T1, "typed in a screen")).items == [{"kind": "user", "ts": T1, "text": "typed in a screen"}]


def test_enqueue_of_another_text_does_not_take_a_user_record():
    """D7: a user record whose text differs from an earlier enqueue's text is its own user item."""
    t2 = at(T1, 3)
    got = read(enqueue(T1, "first"), user(t2, "second")).items
    assert got == [{"kind": "user", "ts": T1, "text": "first"}, {"kind": "user", "ts": t2, "text": "second"}]


# ---- D10: property

TEXT = st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), min_size=1, max_size=20).filter(
    lambda s: s.strip() == s and not s.startswith("<"))


@settings(max_examples=300, deadline=None)
@given(st.lists(st.tuples(TEXT, st.booleans()), max_size=6), st.data())
def test_each_prompt_shows_once_in_enqueue_order(sends, data):
    """D10: texts each written as an enqueue and later, in the same order, as a user record or a queued_command, with
    other sends' enqueues possibly interleaved before the later records, give user items that are exactly the texts,
    once each, in enqueue order, each with its enqueue's ts (D1, D2)."""
    ts = [at(T1, 10 * i) for i in range(len(sends))]
    records, enqueued, recorded = [], 0, 0
    while recorded < len(sends):
        can_enqueue = enqueued < len(sends)
        can_record = recorded < enqueued
        if can_enqueue and (not can_record or data.draw(st.booleans())):
            records.append(enqueue(ts[enqueued], sends[enqueued][0]))
            enqueued += 1
        else:
            text, as_user = sends[recorded]
            records.append(user(at(ts[recorded], 0.01), text) if as_user else queued_command(ts[recorded], text))
            recorded += 1
    got = read(*records).items
    assert [(i["kind"], i["ts"], i["text"]) for i in got] == [("user", t, s) for t, (s, _) in zip(ts, sends)]


# ---- D8: the chat API returns the item on the next poll while the session is busy

def chat(flotilla, n, query=""):
    return flotilla.get_json(f"/api/sessions/{n}/chat{query}")


@needs_screen
def test_enqueued_prompt_is_on_the_next_poll_while_busy(ctl):
    """D8: during a held (busy) turn, an enqueue record makes GET chat?after=<previous cursor> return the user item at
    once; the session is still busy; the later queued_command adds no item."""
    start(ctl)
    n, _ = new_idle(ctl)
    held_turn(ctl, n)
    first = chat(ctl, n)
    t1 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [enqueue(t1, "also check the lexer")])
    assert wait_for(lambda: chat(ctl, n, f"?after={first['cursor']}")["items"], 5)
    got = chat(ctl, n, f"?after={first['cursor']}")
    assert got["items"] == [{"kind": "user", "ts": t1, "text": "also check the lexer"}]
    assert ctl.board()["sessions"][n]["status"] == "busy"
    ctl.fake_append(f"flotilla_{n}", [queued_command(t1, "also check the lexer")])
    assert users(chat(ctl, n)["items"]) == users(first["items"]) + got["items"]


# ---- D6b: prompts the user never typed

def dequeue(ts):
    return {"type": "queue-operation", "operation": "dequeue", "timestamp": ts, "sessionId": "s"}


def scheduled_task_fire(ts):
    return {"type": "system", "subtype": "scheduled_task_fire", "timestamp": ts, "sessionId": "s"}


def meta_user(ts, content):
    return {**user(ts, content), "isMeta": True}


def cron_fire(ts, text):
    return [enqueue(ts, text), dequeue(ts), scheduled_task_fire(ts), meta_user(at(ts, 0.01), text)]


IDLE_NOTICE = "[Cross-session idle notice] acme-app-081126 has been idle for 10 minutes."


def test_cron_fire_is_one_scheduled_task_notice():
    """D6b (a): enqueue "check X", dequeue, system scheduled_task_fire, isMeta user "check X" give one notice item
    {"kind": "notice", "ts": t1, "text": "Scheduled task: check X"} and no user item."""
    assert read(*cron_fire(T1, "check X")).items == [{"kind": "notice", "ts": T1, "text": "Scheduled task: check X"}]


def test_cron_fire_notice_is_the_first_line_cut_to_80():
    """D6b (a): the notice text is "Scheduled task: " and the first line of the prompt, cut to 80 characters."""
    first = "run the nightly check " + "x" * 100
    got = read(*cron_fire(T1, first + "\nsecond line")).items
    assert got == [{"kind": "notice", "ts": T1, "text": "Scheduled task: " + first[:80]}]


def test_cron_fire_consumes_its_queued_text():
    """D6b (a) with D7: after a cron fire, a user record with the same text that was never enqueued is its own user
    item (the fire's queued text was consumed)."""
    t2 = at(T1, 60)
    got = read(*cron_fire(T1, "check X"), user(t2, "check X")).items
    assert got == [{"kind": "notice", "ts": T1, "text": "Scheduled task: check X"},
                   {"kind": "user", "ts": t2, "text": "check X"}]


def test_idle_notice_enqueue_alone_is_a_notice():
    """D6b (b): an enqueue "[Cross-session idle notice] ..." alone gives one notice "Cross-session idle notice" and no
    user item."""
    got = read(enqueue(T1, IDLE_NOTICE)).items
    assert [(i["kind"], i["text"]) for i in got] == [("notice", "Cross-session idle notice")], got


def test_idle_notice_enqueue_then_its_record_is_one_notice():
    """D6b (b): with its user record or queued_command following, the idle notice enqueue still gives one notice
    "Cross-session idle notice" and no user item."""
    for later in (user(at(T1, 0.01), IDLE_NOTICE), queued_command(T1, IDLE_NOTICE)):
        got = read(enqueue(T1, IDLE_NOTICE), later).items
        assert [(i["kind"], i["text"]) for i in got] == [("notice", "Cross-session idle notice")], (later, got)


@needs_screen
def test_enqueue_item_is_returned_again_in_its_final_kind(ctl):
    """D6b (c): on an idle session, the cursor stops at an item made from an enqueue whose later record has not come;
    once the cron-fire records arrive, chat?after=<cursor> returns that item again as the scheduled task notice."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    t1 = at(t0, 1)
    ctl.fake_append(f"flotilla_{n}", [user(t0, "first"), enqueue(t1, "check X")])
    first = chat(ctl, n)
    dated = [i for i in first["items"] if i.get("ts") in (t0, t1)]
    assert [(i["kind"], i["text"]) for i in dated] == [("user", "first"), ("user", "check X")], first
    index = first["items"].index(dated[1]) + (first.get("from") or 0)
    assert str(first["cursor"]) == str(index), first
    ctl.fake_append(f"flotilla_{n}", cron_fire(t1, "check X")[1:])
    second = chat(ctl, n, f"?after={first['cursor']}")
    assert second["items"] == [{"kind": "notice", "ts": t1, "text": "Scheduled task: check X"}], second
    assert second.get("from") == index, second
