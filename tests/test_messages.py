"""Messages read from a transcript (D14)."""

import json

from board_fixtures import T0, at, cross_session, fixture_g, queue_op, send_message
from flotilla.coordination.messages import transcript_messages


def write_jsonl(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def test_transcript_messages_of_fixture_g(tmp_path):
    """D14: transcript_messages(G) gives the in message and both SendMessage calls, in file order, without the repeat."""
    f = write_jsonl(tmp_path / "g.jsonl", fixture_g())
    assert transcript_messages(f) == [
        {"ts": at(T0, 0), "direction": "in", "from_name": "acme-app-081126", "from_pid": 4064136,
         "text": "please review MR 19"},
        {"ts": at(T0, 40), "direction": "out", "to": "acme-app-081126", "kind": "session",
         "summary": "review done", "text": "two findings"},
        {"ts": at(T0, 50), "direction": "out", "to": "a044fd2d1e477355e", "kind": "agent",
         "summary": None, "text": "check the fix"},
    ]


def test_attributes_in_any_order_and_non_uds_from(tmp_path):
    """D14: attributes are read by name in any order; from_pid is null when from is not a uds:.../<pid>.sock path."""
    content = cross_session("bridge:remote-42", "other-one", "  hello there  ",
                            order=("from-mode", "from-name", "hop-chain", "from"))
    f = write_jsonl(tmp_path / "g.jsonl", [queue_op(at(T0, 3), "enqueue", content)])
    assert transcript_messages(f) == [
        {"ts": at(T0, 3), "direction": "in", "from_name": "other-one", "from_pid": None, "text": "hello there"}]


def test_only_cross_session_enqueues_count(tmp_path):
    """D14: remove records and enqueues not starting with <cross-session-message  are not messages."""
    g = fixture_g()
    f = write_jsonl(tmp_path / "g.jsonl", [g[1], g[2]])
    assert transcript_messages(f) == []


def test_send_message_content_instead_of_message(tmp_path):
    """D14: a SendMessage input without message uses content."""
    rec = send_message(at(T0, 7), {"to": "peer", "summary": "s", "content": "via content"})
    f = write_jsonl(tmp_path / "g.jsonl", [rec])
    assert transcript_messages(f) == [
        {"ts": at(T0, 7), "direction": "out", "to": "peer", "kind": "session", "summary": "s", "text": "via content"}]


def test_same_ts_direction_text_counts_once_but_other_text_counts(tmp_path):
    """D14: records with the same ts, direction and text count once; same ts with another text is another message."""
    a = cross_session("uds:/run/user/1000/cc-socks/11.sock", "p", "one")
    b = cross_session("uds:/run/user/1000/cc-socks/11.sock", "p", "two")
    recs = [queue_op(at(T0, 1), "enqueue", a), queue_op(at(T0, 1), "enqueue", a), queue_op(at(T0, 1), "enqueue", b)]
    f = write_jsonl(tmp_path / "g.jsonl", recs)
    assert [m["text"] for m in transcript_messages(f)] == ["one", "two"]

