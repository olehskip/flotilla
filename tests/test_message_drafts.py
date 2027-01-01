"""Tests for specs/message-drafts.md D1-D3 and D6: backend event fold, PUT /draft, send clear, and docs."""

import re
import time

from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import events_of, json_body, lines, new_idle, post, start, strip_ts
from mcp_fixtures import mcp_session, stable_id
from night_helpers import minutes_ago, seed_events, shift

from flotilla.log import fold


def put_draft(flotilla, name, text, origin="same"):
    """PUT /api/sessions/{name}/draft with JSON {"text": text} and same-origin header by default."""
    headers = {"Content-Type": "application/json"}
    if origin == "same":
        headers["Origin"] = flotilla.origin
    elif origin is not None:
        headers["Origin"] = origin
    status, _, body = flotilla.request("PUT", f"/api/sessions/{name}/draft", {"text": text}, headers=headers)
    return status, json_body(body)


def session_new_event(ts, name, sid):
    return {
        "ts": ts,
        "type": "session_new",
        "id": sid,
        "name": name,
        "agent": "claude",
        "screen": f"flotilla_{name}",
        "dir": f"/tmp/nowhere/{name}",
        "session_id": None,
    }


# ---- D1: event log & fold

def test_fold_initializes_updates_renames_and_forgets_draft():
    """D1: session_new sets draft='', NAME_FIELDS['session_draft']==(), session_draft folds by stable id,
    session_rename preserves draft, session_forget drops session, and stray/post-forget drafts fold safely."""
    from flotilla.log import NAME_FIELDS

    assert NAME_FIELDS.get("session_draft") == ()

    t0 = "2026-11-19T00:00:00.000Z"
    s_new = session_new_event(t0, "a1", "sid1")
    assert fold([s_new])["sessions"]["a1"]["draft"] == ""

    d1 = {"ts": shift(t0, 1), "type": "session_draft", "session": "sid1", "text": "hello\nline 2 "}
    assert fold([s_new, d1])["sessions"]["a1"]["draft"] == "hello\nline 2 "

    ren = {"ts": shift(t0, 2), "type": "session_rename", "old": "a1", "new": "a2"}
    renamed = fold([s_new, d1, ren])["sessions"]
    assert "a1" not in renamed
    assert renamed["a2"]["draft"] == "hello\nline 2 "

    d2 = {"ts": shift(t0, 3), "type": "session_draft", "session": "sid1", "text": "updated"}
    assert fold([s_new, d1, ren, d2])["sessions"]["a2"]["draft"] == "updated"

    stray = {"ts": shift(t0, 4), "type": "session_draft", "session": "missing-id", "text": "ghost"}
    forget = {"ts": shift(t0, 5), "type": "session_forget", "name": "a2"}
    post_forget = {"ts": shift(t0, 6), "type": "session_draft", "session": "sid1", "text": "after forget"}
    after = fold([s_new, d1, ren, d2, stray, forget, post_forget])["sessions"]
    assert after == {}


@needs_screen
def test_new_session_starts_with_empty_draft_and_put_persists_across_restart(ctl):
    """D1: new session starts with draft '' in /api/board; PUT saves verbatim, logs session_draft keyed by stable id,
    and survives a serve restart."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert ctl.board()["sessions"][n]["draft"] == ""

    draft = "hello\nline 2 "
    assert put_draft(ctl, n, draft) == (200, {"draft": draft})
    assert ctl.board()["sessions"][n]["draft"] == draft

    sid = stable_id(ctl, n)
    assert [strip_ts(e) for e in events_of(ctl, "session_draft")] == [
        {"type": "session_draft", "session": sid, "text": draft},
    ]

    assert ctl.stop_server() == 0
    ctl.start_server(password=False)
    s = ctl.wait_session(n, {"running": True})
    assert s and s["draft"] == draft, s
    assert ctl.board()["sessions"][n]["draft"] == draft



@needs_screen
def test_rename_preserves_draft_and_forget_drops_session(ctl):
    """D1: session_rename preserves the draft under the new session name; session_forget cleanly drops the session."""
    start(ctl)
    old, _ = new_idle(ctl)
    sid = stable_id(ctl, old)
    assert put_draft(ctl, old, "keep across rename")[0] == 200

    new_name = ctl.name()
    assert post(ctl, f"/api/sessions/{old}/rename", {"name": new_name})[0] == 200
    b = ctl.wait_board(lambda b: new_name in b["sessions"] and old not in b["sessions"])
    assert old not in b["sessions"]
    assert b["sessions"][new_name]["draft"] == "keep across rename"

    assert put_draft(ctl, new_name, "updated after rename")[0] == 200
    assert ctl.board()["sessions"][new_name]["draft"] == "updated after rename"
    assert [e["session"] for e in events_of(ctl, "session_draft")] == [sid, sid]

    ctl.kill_runner(new_name)
    ctl.wait_session(new_name, {"running": False})
    assert post(ctl, f"/api/sessions/{new_name}/forget")[0] == 200
    b = ctl.wait_board(lambda b: new_name not in b["sessions"])
    assert new_name not in b["sessions"]


@needs_screen
def test_seeded_stray_and_post_forget_draft_events_replay_safely(flotilla):
    """D1: stray and post-forget session_draft events in the event log import and replay cleanly in EventLog."""
    t = minutes_ago(5)
    name = flotilla.name()
    seed_events(flotilla, [
        session_new_event(t, name, "sid1"),
        {"ts": shift(t, 1), "type": "session_draft", "session": "sid1", "text": "before forget"},
        {"ts": shift(t, 2), "type": "session_forget", "name": name},
        {"ts": shift(t, 3), "type": "session_draft", "session": "sid1", "text": "after forget"},
        {"ts": shift(t, 4), "type": "session_draft", "session": "unknown-sid", "text": "stray"},
    ])
    flotilla.start_server()
    assert flotilla.board()["sessions"] == {}
    assert len(events_of(flotilla, "session_draft")) == 3


# ---- D2: validation & deduplication

@needs_screen
def test_put_draft_unknown_session_returns_404(ctl):
    """D2: PUT /api/sessions/nope/draft returns HTTP 404 and logs no event."""
    start(ctl)
    status, body = put_draft(ctl, "nope", "hello")
    assert status == 404 and isinstance(body.get("detail"), str), (status, body)
    assert events_of(ctl, "session_draft") == []


@needs_screen
def test_put_draft_size_limit_utf8_bytes(ctl):
    """D2: drafts > 20 KB UTF-8 return HTTP 409, leave previous draft untouched and log no event; exactly 20 * 1024
    UTF-8 bytes returns HTTP 200."""
    from flotilla.control import MAX_DRAFT_BYTES

    assert MAX_DRAFT_BYTES == 20 * 1024

    start(ctl)
    n, _ = new_idle(ctl)
    assert put_draft(ctl, n, "prev") == (200, {"draft": "prev"})

    over_ascii = "a" * (MAX_DRAFT_BYTES + 1)
    over_two_byte = "é" * (MAX_DRAFT_BYTES // 2 + 1)      # 10241 chars, 20482 UTF-8 bytes
    over_four_byte = "😀" * (MAX_DRAFT_BYTES // 4) + "x"  # 5121 chars, 20481 UTF-8 bytes
    for text in (over_ascii, over_two_byte, over_four_byte):
        assert len(text.encode("utf-8")) > MAX_DRAFT_BYTES
        status, body = put_draft(ctl, n, text)
        assert status == 409 and isinstance(body.get("detail"), str), (len(text.encode("utf-8")), status, body)
        assert ctl.board()["sessions"][n]["draft"] == "prev"
        assert len(events_of(ctl, "session_draft")) == 1

    exact_ascii = "b" * MAX_DRAFT_BYTES
    assert len(exact_ascii.encode("utf-8")) == MAX_DRAFT_BYTES
    assert put_draft(ctl, n, exact_ascii) == (200, {"draft": exact_ascii})
    assert ctl.board()["sessions"][n]["draft"] == exact_ascii

    exact_utf8 = "é" * (MAX_DRAFT_BYTES // 2)
    assert len(exact_utf8.encode("utf-8")) == MAX_DRAFT_BYTES
    assert put_draft(ctl, n, exact_utf8) == (200, {"draft": exact_utf8})
    assert ctl.board()["sessions"][n]["draft"] == exact_utf8
    assert [e["text"] for e in events_of(ctl, "session_draft")] == ["prev", exact_ascii, exact_utf8]


@needs_screen
def test_put_draft_deduplicates_identical_and_clears_to_empty(ctl):
    """D2: saving '' on an empty draft logs zero events; saving identical text twice logs one event; clearing via
    PUT {text: ''} clears draft to '' and logs session_draft."""
    start(ctl)
    n, _ = new_idle(ctl)

    assert put_draft(ctl, n, "") == (200, {"draft": ""})
    assert events_of(ctl, "session_draft") == []

    assert put_draft(ctl, n, "same") == (200, {"draft": "same"})
    assert put_draft(ctl, n, "same") == (200, {"draft": "same"})
    assert [e["text"] for e in events_of(ctl, "session_draft")] == ["same"]

    assert put_draft(ctl, n, "") == (200, {"draft": ""})
    assert ctl.board()["sessions"][n]["draft"] == ""
    assert [e["text"] for e in events_of(ctl, "session_draft")] == ["same", ""]


# ---- D3: clearing on send vs ask_user

@needs_screen
def test_send_clears_non_empty_draft_and_skips_when_empty(ctl):
    """D3: POST /api/sessions/{name}/send clears non-empty draft to '' and logs session_draft right after user_send;
    sending when draft is already '' logs no extra session_draft."""
    start(ctl)
    n, _ = new_idle(ctl)

    assert post(ctl, f"/api/sessions/{n}/send", {"text": "first msg"})[0] == 200
    assert ctl.board()["sessions"][n]["draft"] == ""
    assert events_of(ctl, "session_draft") == []

    assert put_draft(ctl, n, "unsent draft") == (200, {"draft": "unsent draft"})
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "second msg"})[0] == 200
    assert ctl.board()["sessions"][n]["draft"] == ""

    all_events = ctl.events()
    draft_events = [e for e in all_events if e.get("type") == "session_draft"]
    assert [e["text"] for e in draft_events] == ["unsent draft", ""]

    user_send_idx = max(
        i for i, e in enumerate(all_events)
        if e.get("type") == "user_send" and e.get("text") == "second msg"
    )
    draft_clear_idx = max(i for i, e in enumerate(all_events) if e.get("type") == "session_draft")
    assert user_send_idx < draft_clear_idx


@needs_screen
def test_failed_send_preserves_non_empty_draft(ctl):
    """D3: failed send (empty text 409 or stopped session 409) leaves non-empty draft untouched and logs no event."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert put_draft(ctl, n, "keep on failure")[0] == 200

    assert post(ctl, f"/api/sessions/{n}/send", {"text": "  \n "}) == (409, {"detail": "empty text"})
    assert ctl.board()["sessions"][n]["draft"] == "keep on failure"
    assert len(events_of(ctl, "session_draft")) == 1

    ctl.kill_runner(n)
    ctl.wait_session(n, {"running": False})
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "hi"}) == (409, {"detail": f"{n} is not running"})
    assert ctl.board()["sessions"][n]["draft"] == "keep on failure"
    assert len(events_of(ctl, "session_draft")) == 1


@needs_screen
def test_answering_ask_user_does_not_clear_composer_draft(mc):
    """D3: answering an ask_user question (POST /api/user-questions/{qid}/answer) does not clear an unrelated
    non-empty composer draft on that session."""
    start(mc)
    n, _, client = mcp_session(mc)
    qid = client.call("ask_user", question="Proceed?")["id"]

    assert put_draft(mc, n, "unrelated draft") == (200, {"draft": "unrelated draft"})
    assert post(mc, f"/api/user-questions/{qid}/answer", {"answer": "yes"})[0] == 200
    want = f'Answer to your question {qid} ("Proceed?"): yes'
    assert wait_for(lambda: want in lines(mc, f"flotilla_{n}"), 15, 0.2), lines(mc, f"flotilla_{n}")

    assert mc.board()["sessions"][n]["draft"] == "unrelated draft"
    assert [strip_ts(e) for e in events_of(mc, "session_draft")] == [
        {"type": "session_draft", "session": stable_id(mc, n), "text": "unrelated draft"},
    ]


# ---- D6: docs sanity

def test_docs_document_message_drafts():
    """D6: docs/api.md documents session_draft and the draft endpoint, docs/behaviour.md mentions synced message
    drafts, and docs/roadmap.md no longer lists 'Message drafts kept across devices'."""
    api_doc = (REPO / "docs" / "api.md").read_text()
    behaviour_doc = (REPO / "docs" / "behaviour.md").read_text()
    roadmap_doc = (REPO / "docs" / "roadmap.md").read_text()

    assert "session_draft" in api_doc
    assert re.search(r"/sessions/\{[^}]+\}/draft", api_doc)
    assert "draft" in behaviour_doc.lower() and any(
        word in behaviour_doc.lower() for word in ("device", "sync", "tab")
    )
    assert "Message drafts kept across devices" not in roadmap_doc
