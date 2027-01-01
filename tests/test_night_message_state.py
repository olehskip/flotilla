"""The reply rule of flotilla messages: message_state (specs/flotilla-night.md A6)."""

from board_fixtures import at
from flotilla.coordination.messages import message_state
from night_helpers import flotilla_message

SENT = "2026-11-15T01:00:00.000Z"


def ask(kind="ask", mid="m1"):
    return flotilla_message(SENT, mid, "w1", "w2", kind, "which file?")


def test_unanswered_message_is_open_before_15_minutes():
    """A6: a message other than an ack with no reply is open 14 min 59 s after it was sent."""
    assert message_state(ask(), [], at(SENT, 899)) == "open"


def test_unanswered_message_is_overdue_after_15_minutes():
    """A6: a message still open 15 min 1 s after it was sent is overdue."""
    assert message_state(ask(), [], at(SENT, 901)) == "overdue"


def test_reply_from_recipient_to_sender_with_re_answers():
    """A6: a later message from the recipient to the sender with re = its id makes it answered, also past 15 minutes."""
    reply = flotilla_message(at(SENT, 60), "m2", "w2", "w1", "answer", "parser.py", re="m1")
    assert message_state(ask(), [reply], at(SENT, 3600)) == "answered"


def test_an_ack_reply_also_answers():
    """A6: the reply may be of any kind, an ack included."""
    reply = flotilla_message(at(SENT, 60), "m2", "w2", "w1", "ack", "", re="m1")
    assert message_state(ask("info"), [reply], at(SENT, 120)) == "answered"


def test_messages_that_are_not_replies_leave_it_open():
    """A6: only recipient -> sender with re = id counts: another sender, the other direction or another re do not."""
    others = [
        flotilla_message(at(SENT, 10), "m2", "w3", "w1", "answer", "a", re="m1"),
        flotilla_message(at(SENT, 20), "m3", "w1", "w2", "info", "b", re="m1"),
        flotilla_message(at(SENT, 30), "m4", "w2", "w1", "answer", "c", re="m9"),
        flotilla_message(at(SENT, 40), "m5", "w2", "w1", "info", "d"),
    ]
    assert message_state(ask(), others, at(SENT, 60)) == "open"
    assert message_state(ask(), others, at(SENT, 1000)) == "overdue"


def test_ack_is_closed():
    """A6: an ack is closed, with or without later messages, at any time."""
    ack = flotilla_message(SENT, "m3", "w2", "w1", "ack", "", re="m1")
    assert message_state(ack, [], at(SENT, 3600)) == "closed"
    assert message_state(ack, [], at(SENT, 1)) == "closed"


def test_answer_itself_needs_a_reply():
    """A6: an answer is a message other than an ack, so it is open until the other side replies to it."""
    answer = flotilla_message(SENT, "m2", "w2", "w1", "answer", "parser.py", re="m1")
    assert message_state(answer, [], at(SENT, 60)) == "open"
    ack = flotilla_message(at(SENT, 70), "m3", "w1", "w2", "ack", "", re="m2")
    assert message_state(answer, [ack], at(SENT, 3600)) == "answered"
