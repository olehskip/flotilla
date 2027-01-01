"""Review fixes: U+2028/U+2029 inside transcript records (D1, D6, D14), unclosed cross-session tags (D14, D15)."""

import json
import time

from board_fixtures import (T0, at, fixture_f, fixture_g, incoming, queue_op, rounded, send_message,
                            usage_f)
from conftest import needs_screen, quiet
from flotilla.coordination.messages import transcript_messages
from flotilla.usage.usage import transcript_usage

LS, PS = " ", " "


def write_raw_jsonl(path, records):
    """Write records as Claude does: UTF-8, non-ASCII characters (U+2028/U+2029 included) not escaped."""
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    return path


def f_with_separators(t0=T0, sid="s"):
    """Fixture F with U+2028 inside record 2's text and U+2029 inside record 4's tool result."""
    records = fixture_f(t0, sid)
    records[1]["message"]["content"][0]["text"] = f"I will{LS}list them."
    records[3]["message"]["content"][0]["content"] = f"a.txt{PS}b.txt"
    return records


# ---- (1) U+2028 / U+2029

def test_usage_counts_record_with_line_separator_in_text(tmp_path):
    """D1: F with U+2028 inside record 2's text gives the same result as F."""
    records = fixture_f()
    records[1]["message"]["content"][0]["text"] = f"I will{LS}list them."
    assert rounded(transcript_usage(write_raw_jsonl(tmp_path / "f.jsonl", records))) == usage_f()


def test_usage_counts_tool_result_with_paragraph_separator(tmp_path):
    """D1: F with U+2029 inside record 4's tool result keeps Bash's 10 s (tool time) and the same result as F."""
    records = fixture_f()
    records[3]["message"]["content"][0]["content"] = f"a.txt{PS}b.txt"
    assert rounded(transcript_usage(write_raw_jsonl(tmp_path / "f.jsonl", records))) == usage_f()


def test_message_with_paragraph_separator_is_one_message(tmp_path):
    """D14: a G enqueue whose text holds U+2029 is still one message, its text kept whole."""
    records = fixture_g()
    body = f"please review{PS}MR 19"
    content = records[0]["content"].replace("please review MR 19", body)
    records[0]["content"] = content
    records[1]["content"] = content
    records[5]["content"] = content
    got = transcript_messages(write_raw_jsonl(tmp_path / "g.jsonl", records))
    assert got == [
        {"ts": at(T0, 0), "direction": "in", "from_name": "acme-app-081126", "from_pid": 4064136, "text": body},
        {"ts": at(T0, 40), "direction": "out", "to": "acme-app-081126", "kind": "session",
         "summary": "review done", "text": "two findings"},
        {"ts": at(T0, 50), "direction": "out", "to": "a044fd2d1e477355e", "kind": "agent",
         "summary": None, "text": "check the fix"},
    ]


def test_send_message_with_line_separator_is_one_message(tmp_path):
    """D14: a SendMessage whose message holds U+2028 is one out message with that text."""
    rec = send_message(at(T0, 7), {"to": "peer", "message": f"line one{LS}line two"})
    assert transcript_messages(write_raw_jsonl(tmp_path / "g.jsonl", [rec])) == [
        {"ts": at(T0, 7), "direction": "out", "to": "peer", "kind": "session", "summary": None,
         "text": f"line one{LS}line two"}]


def new_claude(flotilla):
    n = flotilla.name()
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    return n, flotilla.wait_fake(f"flotilla_{n}")


def append_raw(flotilla, sid, records):
    with open(flotilla.transcript(sid), "a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))


@needs_screen
def test_board_usage_counts_records_with_separators(flotilla):
    """D6: records holding U+2028/U+2029, read by the server's polling, count in the board's usage within 5 s."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    sid, t0 = fake["session_id"], fake["loaded_ts"]
    flotilla.wait_session(n, {"status": "idle"})
    quiet(5)
    append_raw(flotilla, sid, f_with_separators(t0, sid))
    want = {k: usage_f(t0)[k] for k in ("busy_s", "model_s", "tools_s", "wall_s", "tokens", "cost_usd")}
    want["cache_hit_rate"] = round(200 / (200 + 100 + 16), 6)
    b = flotilla.wait_board(lambda b: rounded(b["sessions"][n].get("usage")) == want)
    assert rounded(b["sessions"][n].get("usage")) == want


@needs_screen
def test_message_with_separator_logged_once_by_server(flotilla):
    """D15: an enqueue whose text holds U+2029 is logged as one message event with the text whole."""
    flotilla.start_server()
    n, fake = new_claude(flotilla)
    body = f"please review{PS}MR 19"
    append_raw(flotilla, fake["session_id"], [incoming(at(T0, 0), 4064136, "acme-app-081126", body)])

    def events():
        return [e for e in flotilla.events() if e.get("type") == "message"]
    deadline = time.monotonic() + 5
    while not events() and time.monotonic() < deadline:
        time.sleep(0.2)
    quiet(5)
    assert [(e["seen_in"], e["direction"], e["text"]) for e in events()] == [(n, "in", body)]


# ---- (2) unclosed <cross-session-message

UNCLOSED = '<cross-session-message from="uds:/run/user/1000/cc-socks/4064136.sock" from-name="acme-app-081126" ' \
           'from-mode="bypass"\nplease review MR 19'


def test_unclosed_cross_session_tag_is_ignored(tmp_path):
    """D14: an enqueue starting with <cross-session-message  but with no closing > is not a message."""
    f = write_raw_jsonl(tmp_path / "g.jsonl", [queue_op(at(T0, 1), "enqueue", UNCLOSED)])
    assert transcript_messages(f) == []


def test_unclosed_tag_does_not_hide_other_messages(tmp_path):
    """D14: with an unclosed enqueue first, G's messages are still all read."""
    records = [queue_op(at(T0, -1), "enqueue", UNCLOSED)] + fixture_g()
    got = transcript_messages(write_raw_jsonl(tmp_path / "g.jsonl", records))
    assert [(m["ts"], m["direction"], m["text"]) for m in got] == [
        (at(T0, 0), "in", "please review MR 19"), (at(T0, 40), "out", "two findings"),
        (at(T0, 50), "out", "check the fix")]


def set_registry_name(flotilla, pid, name):
    reg = flotilla.claude_home / "sessions" / f"{pid}.json"
    data = json.loads(reg.read_text())
    data["name"] = name
    tmp = reg.with_name(f".{name}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(reg)


@needs_screen
def test_unclosed_tag_keeps_server_polling_also_after_restart(flotilla):
    """D15/D13: an unclosed enqueue in w1's transcript leaves flotilla serve running and polling: w2's change (its
    registry name) shows within 5 s, also after a restart."""
    flotilla.start_server()
    w1, f1 = new_claude(flotilla)
    w2, f2 = new_claude(flotilla)
    flotilla.wait_session(w2, {"status": "idle"})
    append_raw(flotilla, f1["session_id"], [queue_op(at(T0, 1), "enqueue", UNCLOSED)])
    quiet(5)
    set_registry_name(flotilla, f2["pid"], "first")
    assert flotilla.server.poll() is None
    assert flotilla.wait_session(w2, {"claude_name": "first"})["claude_name"] == "first"
    assert flotilla.server.poll() is None

    assert flotilla.stop_server() == 0
    flotilla.start_server(password=False)
    quiet(5)
    set_registry_name(flotilla, f2["pid"], "second")
    assert flotilla.server.poll() is None
    assert flotilla.wait_session(w2, {"claude_name": "second"})["claude_name"] == "second"
    assert flotilla.server.poll() is None
    assert [e for e in flotilla.events() if e.get("type") == "message"] == []
