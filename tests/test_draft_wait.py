"""Protect a draft across independent incoming delivery paths."""

import asyncio
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, strategies as st
from inproc_fixtures import inproc as inproc
from test_live_link_hold import (
    HEADERS,
    Sent,
    events,
    record_runner_calls,
    stub_poll,
    tell,
)
from test_overdue_actions import _make_app, _log_flotilla_msg
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright
from test_starred import AUTH, add_session

from flotilla import control, sdk
from flotilla.coordination import board_alerts, say

KEY = "draft_wait_seconds"
BOB = "/api/sessions/bob/"
KINDS = ("peer", "watch", "delegate", "summary")


def test_board_wait(inproc):
    """D1. Validate strict seconds, schema, persistence and the fresh default."""
    inproc.start_server()
    assert inproc.get_json("/api/settings").get(KEY) == 60
    rows = inproc.get_json("/api/settings/schema")["settings"]
    row = next(item for item in rows if item["key"] == KEY)
    assert row["validation"]["minimum"] == 0
    assert row["validation"]["maximum"] == 86400
    assert "draft-wait-settings" in row["session_route"]
    for value in (0, 1, 60, 86400):
        assert inproc.post_json("/api/settings", {KEY: value})[0] == 200
        inproc.stop_server()
        inproc.start_server()
        assert inproc.get_json("/api/settings")[KEY] == value
    for bad in (-1, 86401, True, "60", 1.5):
        assert inproc.post_json("/api/settings", {KEY: bad})[0] == 422
    assert inproc.get_json("/api/settings")[KEY] == 86400


class Inbox:
    """Drive the board and record input at the runner boundary."""

    def __init__(self, path, mp, *, replay=False):
        self.server, self.client, _ = _make_app(path, mp)
        self.client.auth = AUTH
        self.client.headers.update(HEADERS)
        server = self.server
        if not replay:
            add_session(server, path, "alice")
            add_session(server, path, "bob")
            (server.config.home / "graph.json").write_text(
                json.dumps({"edges": [["alice", "bob"]]})
            )
        self.sent = Sent()
        record_runner_calls(mp, self.sent)
        mp.setattr(board_alerts, "HOLD_SECONDS", 0)
        mp.setattr(board_alerts, "BATCH_SECONDS", 0)
        stub_poll(mp, server)

        async def live(srv, name):
            return control.Live(
                name, srv.log.board["sessions"][name], None, 12345, None
            )

        mp.setattr(control, "live", live)
        from _policy_fixtures import _cc_link

        self.link = _cc_link(
            None, session_id=server.log.board["sessions"]["bob"]["session_id"]
        )
        mp.setattr(server, "link", lambda name: self.link if name == "bob" else None)

    def draft(self, text="typing"):
        """Save exactly the text the user entered."""
        response = self.client.put(BOB + "draft", json={"text": text})
        assert response.json() == {"draft": text}
        return datetime.fromisoformat(events(self.server, "session_draft")[-1]["ts"])

    def board(self, name="bob"):
        """Read the session as displayed to a user."""
        return self.client.get("/api/board").json()["sessions"][name]

    def poll(self):
        """Give each delivery path a chance to run, including scheduled watches."""

        async def run():
            self.server.watchers.tick()
            await self.server._poll_actions(self.server.log.board)
            await asyncio.sleep(0)

        asyncio.run(run())

    def incoming(self, kind, i=1, *, notify=True):
        """Submit one item, identified by a unique payload or timer id."""
        server = self.server
        token = f"item-{i:03d}"
        if kind == "peer":
            code, out = asyncio.run(
                say.say(
                    server, dict(tell("alice", "bob", token), kind="ask"), frozenset()
                )
            )
            assert code == 0, out
            return json.loads(out)
        if kind == "watch":
            response = self.client.post(
                "/api/watches",
                json={
                    "session": "bob",
                    "kind": "timer",
                    "params": {"delay_seconds": 30},
                },
            )
            assert response.status_code == 200, response.text
            row = server.watchers.rows[response.json()["id"]]
            server.watchers.finish(row, "matched", row["cursor"], token)
        elif kind == "delegate":
            session = server.log.board["sessions"]["bob"]
            did = f"d{i}"
            server.log.append(
                dict(
                    type="delegate_start",
                    id=did,
                    session=session["id"],
                    agent="antigravity",
                    model=None,
                    access="full",
                    cwd=session["dir"],
                    prompt_head="report",
                    started_by="user",
                    notify_session=notify,
                )
            )
            sdk.take_delegate_end(
                server,
                session["session_id"],
                dict(
                    type="delegate_end",
                    id=did,
                    status="done",
                    tokens={"input": 10, "output": 5},
                    duration=1.2,
                    files_changed=[],
                    answer_head=token,
                    error=None,
                ),
            )
        else:
            board_alerts.queue_alert(server, "bob", kind, token)
        self.poll()

    def four(self):
        """Hold an ask, a watch, a delegate result and a routine alert."""
        self.draft()
        for i, kind in enumerate(KINDS, 1):
            self.incoming(kind, i)

    def release(self, count):
        """Release the draft protection and allow all accepted items to drain."""
        response = self.client.post(BOB + "deliver-held", json={})
        assert (response.status_code, response.json()) == (200, {"released": count})
        for _ in range(count + 2):
            self.poll()

    def inputs(self):
        """Read payloads, preserving order even for batched alert text."""
        return "\n".join(
            call["text"] for call in self.sent.calls if call["op"] in ("send", "peer")
        )


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    """Create connected sessions with a private event log."""
    return Inbox(tmp_path, monkeypatch)


def test_override(inbox):
    """D2. Override bob alone, disable the wait, then restore inheritance."""
    inbox.draft()
    for seconds in (0, 1, None):
        response = inbox.client.post(BOB + "draft-wait-settings", json={KEY: seconds})
        assert response.status_code == 200
        assert response.json() == {KEY: seconds}
        assert inbox.board()[KEY] == seconds
        assert inbox.board("alice")[KEY] is None
        assert inbox.client.get("/api/settings").json()[KEY] == 60
        if seconds == 0:
            assert inbox.incoming("peer")["delivery"] == "peer"
        else:
            start = inbox.draft(str(seconds))
            assert inbox.incoming("peer", 2)["delivery"] == "queued"
            assert datetime.fromisoformat(
                inbox.board()["draft_wait_held"]["release_at"]
            ) == start + timedelta(seconds=seconds or 60)
            inbox.release(1)


def test_more_typing(inbox):
    """D3. Each save resets the deadline and repeated polls keep one ask."""
    inbox.draft()
    assert inbox.incoming("peer") == {"id": "m1", "delivery": "queued"}
    start = inbox.draft("typing more")
    inbox.poll()
    inbox.poll()
    held = inbox.board()["draft_wait_held"]
    assert held["count"] == len(held["previews"]) == 1
    assert held["previews"][0]["sender"] == "alice"
    assert datetime.fromisoformat(held["release_at"]) == start + timedelta(seconds=60)
    assert inbox.sent.calls == []


def test_mixed_previews(inbox):
    """D4. Show FIFO identities without sending or claiming acceptance."""
    inbox.four()
    inbox.incoming("delegate", 5, notify=False)
    assert inbox.sent.calls == []
    held = inbox.board()["draft_wait_held"]
    assert held["count"] == 4
    previews = held["previews"]
    assert [row["kind"] for row in previews] == list(KINDS)
    assert [previews[0]["sender"], previews[1]["id"], previews[2]["id"]] == [
        "alice",
        events(inbox.server, "watch_created")[0]["id"],
        "d3",
    ]
    assert not events(inbox.server, "watch_notified")
    assert not events(inbox.server, "message")
    assert not events(inbox.server, "alert")


def test_bypass(inbox):
    """D5. Resource, OOM and explicit redelivery bypass the four held items."""
    inbox.four()
    inbox.incoming("resource", 5)
    inbox.incoming("oom_kill", 6)
    _log_flotilla_msg(
        inbox.server, "m9", "alice", "bob", text="check again", minutes_old=0
    )
    assert inbox.client.post("/api/messages/m9/deliver", json={}).status_code == 200
    inbox.poll()
    assert all(
        token in inbox.inputs() for token in ("item-005", "item-006", "check again")
    )
    assert "item-001" not in inbox.inputs()
    assert inbox.board()["draft_wait_held"]["count"] == 4


@pytest.mark.parametrize("preserve", [False, True])
def test_user_priority(inbox, preserve):
    """D1, D5. Release only after a valid send and deliver the user first."""
    inbox.four()
    before = inbox.board()["draft_wait_held"]
    assert (
        inbox.client.post(
            BOB + "send", json={"text": "bad", "preserve_draft": "yes"}
        ).status_code
        == 422
    )
    inbox.poll()
    assert inbox.sent.calls == []
    assert inbox.board()["draft_wait_held"] == before
    assert inbox.board()["draft"] == "typing"
    receipt = inbox.client.post(
        BOB + "send", json={"text": "mine", "preserve_draft": preserve}
    )
    assert receipt.json()["state"] == "queued"
    for _ in range(7):
        inbox.poll()
    assert inbox.inputs().startswith("mine")
    assert_tokens(inbox, 4)
    assert inbox.board()["draft"] == ("typing" if preserve else "")


@pytest.mark.parametrize("seconds", [0, 4, 60])
def test_preserved_draft_expires_after_send(inbox, monkeypatch, seconds):
    """D2. A later peer sees at most ten seconds and no extended shorter wait."""
    assert inbox.client.post(BOB + "draft-wait-settings", json={KEY: seconds}).status_code == 200
    start = inbox.draft()
    response = inbox.client.post(BOB + "send", json={"text": "mine", "preserve_draft": True})
    assert response.json()["state"] == "queued"
    accepted = datetime.fromisoformat(events(inbox.server, "user_send")[-1]["ts"])
    inbox.poll()
    deadline = min(start.timestamp() + seconds, accepted.timestamp() + 10)
    monkeypatch.setattr("time.time", lambda: deadline + 1)
    assert inbox.incoming("peer")["delivery"] == "peer"
    assert inbox.board()["draft"] == "typing"
    assert_tokens(inbox, 1)


@pytest.mark.parametrize("override", [None, 30])
def test_runner_acceptance_keeps_followup_hold(inbox, override):
    """D3. A fresh edit before runner acceptance restores the configured wait."""
    assert inbox.client.post(BOB + "draft-wait-settings", json={KEY: override}).status_code == 200
    inbox.draft()
    inbox.incoming("peer")
    assert inbox.client.post(BOB + "send", json={"text": "mine"}).json()["state"] == "queued"
    edited = inbox.draft("next")
    inbox.poll()
    assert inbox.inputs() == "mine"
    held = inbox.board()["draft_wait_held"]
    assert datetime.fromisoformat(held["release_at"]) == edited + timedelta(seconds=override or 60)
    inbox.release(1)
    assert_tokens(inbox, 1)


def test_late_send_keeps_identical_followup(inbox):
    """D4. A delayed request cannot clear or shorten a newer identical draft."""
    for version in ("first", "second"):
        body = {"text": "repeat", "draft_version": version}
        assert inbox.client.put(BOB + "draft", json=body).status_code == 200
        assert inbox.board()["draft_version"] == version
    inbox.incoming("peer")
    edited = datetime.fromisoformat(events(inbox.server, "session_draft")[-1]["ts"])
    body = {"text": "repeat", "expected_draft_version": "first"}
    assert inbox.client.post(BOB + "send", json=body).json()["state"] == "queued"
    inbox.poll()
    assert inbox.inputs() == "repeat"
    row = inbox.board()
    assert (row["draft"], row["draft_version"]) == ("repeat", "second")
    assert datetime.fromisoformat(row["draft_wait_held"]["release_at"]) == edited + timedelta(seconds=60)


def test_post_send_deadline_does_not_bypass_runner_link(inbox, monkeypatch):
    """D1, D6. Keep user priority across disconnection and drain once on reconnect."""
    inbox.draft()
    inbox.incoming("peer")
    inbox.incoming("peer", 2)
    assert inbox.client.post(BOB + "send", json={"text": "mine"}).json()["state"] == "queued"
    accepted = datetime.fromisoformat(events(inbox.server, "user_send")[-1]["ts"])
    link, inbox.link = inbox.link, None
    monkeypatch.setattr("time.time", lambda: accepted.timestamp() + 11)
    inbox.poll()
    assert inbox.inputs() == ""
    inbox.link = link
    inbox.poll()
    inbox.poll()
    assert inbox.inputs().startswith("mine")
    assert len(inbox.sent.ops("send")) == 1
    assert_tokens(inbox, 2)


def assert_tokens(inbox, count):
    """Check exact multiplicity and FIFO independently of envelope formatting."""
    import re

    assert re.findall(r"item-\d+", inbox.inputs()) == [
        f"item-{i:03d}" for i in range(1, count + 1)
    ]


def test_manual_release(inbox):
    """D9. Drain once, keeping the draft intact and rejecting unknown names."""
    inbox.four()
    assert inbox.sent.calls == []
    inbox.release(4)
    inbox.release(0)
    assert_tokens(inbox, 4)
    assert inbox.board()["draft"] == "typing"
    assert inbox.board()["draft_wait_held"] is None
    assert (
        inbox.client.post("/api/sessions/missing/deliver-held", json={}).status_code
        == 404
    )


def test_clear_grace(inbox):
    """D7. Protect a rewrite during the grace period, then drain a true clear."""
    import time

    inbox.draft()
    inbox.incoming("peer")
    cleared = inbox.draft("")
    inbox.poll()
    assert inbox.sent.calls == []
    held = inbox.board()["draft_wait_held"]
    assert datetime.fromisoformat(held["release_at"]) == cleared + timedelta(seconds=2)
    edited = inbox.draft("restarted")
    assert datetime.fromisoformat(
        inbox.board()["draft_wait_held"]["release_at"]
    ) == edited + timedelta(seconds=60)
    inbox.draft("")
    time.sleep(2.05)
    inbox.poll()
    assert_tokens(inbox, 1)


def test_expiry_and_zero(inbox):
    """D8. Expiry and disabling protection each drain without clearing the draft."""
    import time

    assert inbox.client.post("/api/settings", json={KEY: 1}).status_code == 200
    inbox.draft()
    inbox.incoming("peer")
    assert inbox.sent.calls == []
    time.sleep(1.05)
    inbox.poll()
    assert_tokens(inbox, 1)
    assert inbox.board()["draft"] == "typing"
    assert inbox.client.post("/api/settings", json={KEY: 60}).status_code == 200
    inbox.draft("typing more")
    inbox.incoming("peer", 2)
    assert_tokens(inbox, 1)
    assert inbox.client.post("/api/settings", json={KEY: 0}).status_code == 200
    inbox.poll()
    assert_tokens(inbox, 2)


def test_retry_and_replay(inbox, tmp_path, monkeypatch):
    """D10. Preserve the backlog across restart and retry only unaccepted content."""
    inbox.four()
    assert inbox.sent.calls == []
    before = inbox.board()["draft_wait_held"]
    inbox.server.log.db.close()
    restarted = Inbox(tmp_path, monkeypatch, replay=True)
    assert restarted.board()["draft_wait_held"] == before
    restarted.sent.reply = lambda request: {"ok": False, "error": "busy"}
    restarted.release(4)
    assert restarted.sent.calls
    assert all(call["text"] == "item-001" for call in restarted.sent.calls)
    restarted.sent.calls.clear()
    restarted.sent.reply = lambda request: {"ok": True}
    for _ in range(7):
        restarted.poll()
    assert_tokens(restarted, 4)
    assert len(events(restarted.server, "watch_notified")) == 1
    restarted.server.log.db.close()
    final = Inbox(tmp_path, monkeypatch, replay=True)
    final.poll()
    assert final.board()["draft_wait_held"] is None
    assert final.sent.calls == []


def test_reused_name(inbox, tmp_path):
    """D10. A new bob cannot inherit the previous bob's backlog."""
    inbox.four()
    assert inbox.sent.calls == []
    inbox.server.log.append({"type": "session_forget", "name": "bob"})
    add_session(inbox.server, tmp_path, "bob")
    inbox.poll()
    assert inbox.board()["draft_wait_held"] is None
    assert inbox.sent.calls == []


@given(st.lists(st.sampled_from(KINDS), min_size=1, max_size=8))
def test_fifo(kinds):
    """D11. Deliver exactly once in arrival order for mixed and repeated kinds."""
    with TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        inbox = Inbox(Path(tmp), mp)
        inbox.draft()
        for i, kind in enumerate(kinds, 1):
            inbox.incoming(kind, i)
            inbox.poll()
        assert inbox.sent.calls == []
        inbox.release(len(kinds))
        assert_tokens(inbox, len(kinds))
        inbox.server.log.db.close()
        replay = Inbox(Path(tmp), mp, replay=True)
        replay.poll()
        assert replay.sent.calls == []
        replay.server.log.db.close()


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_waiting_display():
    """D12. Show both wait indicators until a successful release."""
    result = subprocess.run(
        ["node", "e2e/draft-wait.mjs"],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr


def test_unprotected_delivery(inbox):
    """D5. Neither an empty draft nor a busy runner creates a new hold."""
    assert inbox.board()["draft"] == ""
    assert inbox.incoming("peer")["delivery"] == "peer"
    inbox.draft()
    inbox.link.busy = True
    inbox.link.phase = "model"
    assert inbox.incoming("peer", 2)["delivery"] == "peer"
    assert_tokens(inbox, 2)
    assert "draft_wait_held" in inbox.board()
    assert inbox.board()["draft_wait_held"] is None


@pytest.mark.parametrize("filename", ["behaviour.md", "design.md", "api.md"])
def test_draft_wait_documentation(filename):
    """D13. Make the setting discoverable in all three reference documents."""
    docs = FRONTEND.parent / "docs"
    text = (docs / filename).read_text()
    assert KEY in text
    if filename == "api.md":
        assert "deliver-held" in text
        assert "draft_wait_held" in text


def test_new_draft_protects_refused_release(inbox):
    """D10. Protect the refused head again when the user starts a new draft."""
    inbox.draft()
    assert inbox.incoming("peer")["delivery"] == "queued"
    inbox.sent.reply = lambda request: {"ok": False, "error": "busy"}
    inbox.release(1)
    assert inbox.sent.calls
    assert all(call["text"] == "item-001" for call in inbox.sent.calls)
    inbox.sent.calls.clear()
    inbox.draft("new draft")
    inbox.sent.reply = lambda request: {"ok": True}
    assert inbox.incoming("peer", 2)["delivery"] == "queued"
    inbox.poll()
    assert inbox.sent.calls == []
    assert inbox.board()["draft_wait_held"]["count"] == 2
    inbox.release(2)
    assert_tokens(inbox, 2)


def test_disabling_draft_wait_respects_cold_cache(inbox):
    """D9, D10. Keep an FYI under Cold-Cache Guard until the user flushes it."""
    import time

    inbox.link.idle_since = time.monotonic() - 1000
    inbox.link.context = {"used": 120000, "window": 200000, "pct": 60}
    settings = "/api/settings"
    assert (
        inbox.client.post(settings, json={"cold_cache_guard": True}).status_code == 200
    )
    inbox.draft()
    assert inbox.board()["cold_cache_status"]["holding"] is True
    fyi = dict(tell("alice", "bob", "FYI"), reply_required=False)
    code, out = asyncio.run(say.say(inbox.server, fyi, frozenset()))
    assert code == 0, out
    assert json.loads(out)["delivery"] == "queued"
    assert inbox.client.post(settings, json={KEY: 0}).status_code == 200
    inbox.poll()
    assert inbox.sent.calls == []
    assert inbox.board()["draft_wait_held"] is None
    assert inbox.board()["cold_cache_status"]["held_count"] == 1
    inbox.release(0)
    assert inbox.sent.calls == []
    assert inbox.board()["cold_cache_status"]["held_count"] == 1
    response = inbox.client.post(BOB + "flush-wakeups", json={})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "flushed": 1, "alerts": 0, "peers": 1}
    inbox.poll()
    assert inbox.inputs() == "FYI"
    assert inbox.board()["cold_cache_status"]["held_count"] == 0


def test_whitespace_draft_does_not_hold_or_extend_clear_grace(inbox):
    """Whitespace-only drafts count as empty for both initial holds and clear grace."""
    inbox.draft("   \n\t ")
    assert inbox.incoming("peer")["delivery"] == "peer"
    assert inbox.board()["draft_wait_held"] is None

    inbox.draft("real text")
    assert inbox.incoming("peer", 2)["delivery"] == "queued"
    inbox.draft("  \t ")
    held = inbox.board()["draft_wait_held"]
    assert held is not None
    saved = datetime.fromisoformat(inbox.server.log.board["sessions"]["bob"]["draft_ts"]).timestamp()
    release_at = datetime.fromisoformat(held["release_at"]).timestamp()
    assert release_at - saved <= 2.5


def test_disabled_draft_wait_never_resurrects_cold_cache_or_blocks_urgent_ask(inbox):
    """With draft_wait_seconds=0, draft edits keep cold_cache intact and urgent asks deliver immediately."""
    import time

    inbox.link.idle_since = time.monotonic() - 1000
    inbox.link.context = {"used": 120000, "window": 200000, "pct": 60}
    assert inbox.client.post("/api/settings", json={"cold_cache_guard": True}).status_code == 200
    inbox.draft("typing")
    fyi = dict(tell("alice", "bob", "FYI"), reply_required=False)
    assert asyncio.run(say.say(inbox.server, fyi, frozenset()))[0] == 0
    assert inbox.client.post("/api/settings", json={KEY: 0}).status_code == 200
    inbox.poll()
    assert inbox.board()["draft_wait_held"] is None
    assert inbox.board()["cold_cache_status"]["held_count"] == 1

    # Editing draft while disabled must not resurrect Waiting on you or let deliver-held wake cold session.
    inbox.draft("more typing")
    assert inbox.board()["draft_wait_held"] is None
    assert inbox.board()["cold_cache_status"]["held_count"] == 1
    inbox.release(0)
    assert inbox.sent.calls == []

    # Urgent ask arrives while cold_cache holds FYI -> delivers immediately and flushes FYI.
    urgent = {"from": "alice", "to": "bob", "kind": "ask", "text": "URGENT-ASK", "card": None, "re": None}
    code, out = asyncio.run(say.say(inbox.server, urgent, frozenset()))
    assert code == 0, out
    assert json.loads(out)["delivery"] == "peer"
    assert "URGENT-ASK" in inbox.inputs()
    assert "FYI" in inbox.inputs()
    assert inbox.board()["cold_cache_status"]["held_count"] == 0


def test_requeue_pending_inputs_preserves_draft_wait_without_orphan_keyerror(inbox):
    """Requeuing a draft-held peer preserves cleanup so receipt never leaves an orphan reference."""
    from flotilla.lifecycle.snapshots import requeue_pending_inputs

    inbox.draft("typing")
    assert inbox.incoming("peer")["delivery"] == "queued"
    session = inbox.server.log.board["sessions"]["bob"]
    msg_id = next(iter(inbox.server.log.board["peer_queue"]))
    requeue_pending_inputs(inbox.server, session, "bob", [{"kind": "peer", "ref": msg_id}])
    assert inbox.server.log.board["peer_queue"][msg_id].get("draft_wait") is True
    inbox.server.log.append({"type": "peer_delivered", "id": msg_id, "session": session["id"]})
    assert inbox.board()["draft_wait_held"] is None
    inbox.release(0)


def test_watch_release_defers_cold_cache_flush_until_draft_wait_drains(inbox):
    """Watch push_notice defers cold_cache.flush_held until watch_notified and draft_wait drain commit."""
    import time

    inbox.link.idle_since = time.monotonic() - 1000
    inbox.link.context = {"used": 120000, "window": 200000, "pct": 60}
    assert inbox.client.post("/api/settings", json={"cold_cache_guard": True}).status_code == 200
    session = inbox.server.log.board["sessions"]["bob"]
    inbox.server.log.append(
        {
            "type": "process_ping",
            "id": "pp1",
            "key": "99999:1",
            "session": session["id"],
            "kind": "process",
            "pid": 99999,
            "command": "sleep 60",
            "host": None,
        }
    )
    inbox.draft("typing")
    inbox.incoming("watch", 1)
    inbox.incoming("peer", 2)
    seen_order = []
    draft_wait_left_at_ping = []

    def spy_reply(request):
        kind = request.get("meta", {}).get("kind") or request.get("kind")
        seen_order.append(kind)
        if kind == "process_ping":
            q = inbox.server.log.board["draft_wait"].get(session["id"])
            draft_wait_left_at_ping.append(len(q["items"]) if q else 0)
        return {"ok": True}

    inbox.sent.reply = spy_reply
    inbox.release(2)
    assert seen_order[:2] == ["watch", "ask"]
    assert "process_ping" in seen_order[2:]
    assert draft_wait_left_at_ping == [0]


def test_delegate_during_phone_edit(inbox):
    """D1 to D3. Hold d1 from the first save and renew until manual release."""
    inbox.draft("a")
    inbox.incoming("delegate")
    held = inbox.board()["draft_wait_held"]
    assert held["count"] == 1
    assert held["previews"][0]["kind"] == "delegate"
    assert held["previews"][0]["id"] == "d1"
    saved = inbox.draft("hello world")
    inbox.poll()
    deadline = inbox.board()["draft_wait_held"]["release_at"]
    assert datetime.fromisoformat(deadline) == saved + timedelta(seconds=60)
    assert inbox.sent.calls == []
    inbox.release(1)
    assert_tokens(inbox, 1)
    assert inbox.board()["draft"] == "hello world"
