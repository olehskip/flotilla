"""Continuous chat handoff and session-local refresh events."""

import asyncio
import json
import subprocess

import pytest
from codex_fake import chat, codex_id, release
from conftest import wait_for
from sdk_fixtures import sdk_new
from test_codex_driver import board, send  # noqa: F401
from test_r4_serve import Live
from test_live_stream_replay import _drain_queue, _strip_at
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright
from test_starred import add_session, make_starred_app

from flotilla import control
from flotilla.sdk import RunnerLink


def test_accepted_send_refreshes_only_its_conversation(tmp_path, monkeypatch):
    """D5. A held send has a subscriber but no connected runner."""
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    _, sid = add_session(server, tmp_path, "one")
    _, other = add_session(server, tmp_path, "two")
    server.reloading.add("one")
    here, there = asyncio.Queue(), asyncio.Queue()
    server.live.update({sid: {here}, other: {there}})
    result = asyncio.run(control.send(server, "one", "hello"))
    assert result["state"] == "queued"
    assert [_strip_at(row) for row in _drain_queue(here)] == [{"type": "refresh"}]
    assert there.empty()


def test_completed_messages_refresh_only_main_chat(tmp_path, monkeypatch):
    """D5. Only completed main-thread messages hint, not deltas or subagent messages."""
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    _, sid = add_session(server, tmp_path, "one")
    events = asyncio.Queue()
    server.live[sid] = {events}

    async def scenario():
        """Exercise the real subscription handler without a live runner."""
        link = RunnerLink(server, sid)
        try:
            link.take({"type": "delta", "block": "text", "index": 0, "text": "partial"})
            link.take({"type": "message", "message": {"kind": "assistant", "agent": "child", "text": "reply"}})
            assert not any(row["type"] == "refresh" for row in _drain_queue(events))
            for item in [
                {"kind": "user", "text": "hello"},
                {"kind": "thinking", "text": "thinking"},
                {"kind": "tool_use", "tool": "Read", "input": {}, "id": "t1"},
                {"kind": "tool_result", "id": "t1", "text": "data"},
                {"kind": "assistant", "text": "reply"},
            ]:
                link.take({"type": "message", "message": {**item, "agent": None}})
                hints = [_strip_at(row) for row in _drain_queue(events) if row["type"] == "refresh"]
                assert hints == [{"type": "refresh"}], item
        finally:
            link.stop()

    asyncio.run(scenario())


@pytest.fixture(scope="module")
def timings():
    """D8. Run each scenario in a fresh Chromium page on the local mock API."""
    proc = subprocess.run(
        ["node", "e2e/chat-handoff.mjs"], cwd=FRONTEND, capture_output=True, text=True, timeout=90
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required")
@pytest.mark.parametrize("case", ["handoff", "repeat", "failure", "terminal", "stream", "image", "switched"])
def test_chat_handoff(timings, case):
    """D1–D8. Check every rendered handoff frame and incremental read timing."""
    assert "error" not in timings[case], timings[case]


def test_codex_user_hint_before_response(board):
    """D5. An accepted POST and the persisted Codex user message each hint before the reply."""
    name, sid = sdk_new(board, "--driver", "codex")
    live = Live(board, name)
    try:
        assert live.resp.status == 200
        send(board, name, "hello [hold]")
        assert wait_for(lambda: any(row["type"] == "delta" for row in live.data()), 10, 0.05)
        assert chat(board, name) == [("user", "hello [hold]")]
        hints = [_strip_at(row) for row in live.data() if row["type"] == "refresh"]
        assert hints == [{"type": "refresh"}, {"type": "refresh"}]
    finally:
        release(board, codex_id(board, sid))
        live.close()


def test_reconcile_sends_waiting_behind_fifo_and_preload():
    """Keep waiting_behind visible, preserve FIFO across local/non-local rows, and guard preload sends."""
    from test_safe_clear_old_sends import PENDING_LIST_JS, run_frontend_node

    out = run_frontend_node(
        PENDING_LIST_JS
        + r"""
const React = require("react");
function check(queue, items, sending, now, since, from = 0) {
  clock = now;
  const arr = React.Children.toArray(PendingList.type({
    name: "test", sessions: new Set(["test"]), refreshQueue: async () => {},
    queue, items, sending, since, from, onSettled: () => {},
  }));
  const settledEl = arr.find((el) => String(el.key).includes("settled"));
  return {
    queued: arr.filter((el) => el.props?.entry).map((el) => el.props.entry.id),
    optimistic: arr.filter((el) => el.key && !String(el.key).includes("settled") && !el.props?.entry).length,
    settled: settledEl ? [...settledEl.props.settled] : [],
    after: settledEl ? [...settledEl.props.after.entries()] : [],
  };
}
console.log(JSON.stringify({
  waiting_behind: check(
    [
      { id: "u1", text: "yes", state: "sent", ts: "2026-11-25T13:45:00.000Z", sent_ts: "2026-11-25T13:45:01.000Z", reason: null },
      { id: "u2", text: "yes", state: "sent", ts: "2026-11-25T13:59:00.000Z", sent_ts: "2026-11-25T13:59:01.000Z", reason: null, waiting_behind: [] },
    ],
    [{ kind: "user", ts: "2026-11-25T14:00:05.000Z", text: "yes" }],
    [],
    Date.parse("2026-11-25T14:00:10.000Z"), "2026-11-25T13:00:00.000Z", 0,
  ),
  fifo_local_first: check(
    [
      { id: "q1", text: "yes", state: "sent", ts: "2026-11-25T14:00:00.000Z", sent_ts: "2026-11-25T14:00:00.500Z", reason: null },
      { id: "q2", text: "yes", state: "queued", ts: "2026-11-25T14:00:01.000Z", sent_ts: null, reason: null },
    ],
    [{ kind: "user", ts: "2026-11-25T14:00:02.000Z", text: "yes" }],
    [{ id: "local1", text: "yes", images: 0, after: 0, known: new Set(), started: Date.parse("2026-11-25T14:00:00.000Z"), sendId: "q1" }],
    Date.parse("2026-11-25T14:00:05.000Z"), "2026-11-25T13:00:00.000Z", 0,
  ),
  fifo_nonlocal_first: check(
    [
      { id: "q1", text: "yes", state: "sent", ts: "2026-11-25T14:00:00.000Z", sent_ts: "2026-11-25T14:00:00.500Z", reason: null },
      { id: "q2", text: "yes", state: "queued", ts: "2026-11-25T14:00:01.000Z", sent_ts: null, reason: null },
    ],
    [{ kind: "user", ts: "2026-11-25T14:00:02.000Z", text: "yes" }],
    [{ id: "local2", text: "yes", images: 0, after: 0, known: new Set(["q1"]), started: Date.parse("2026-11-25T14:00:01.000Z"), sendId: "q2" }],
    Date.parse("2026-11-25T14:00:05.000Z"), "2026-11-25T13:00:00.000Z", 0,
  ),
  preload_with_row: check(
    [{ id: "q200", text: "yes", state: "queued", ts: "2026-11-25T14:00:04.000Z", sent_ts: null, reason: null }],
    [{ kind: "user", ts: "2026-11-25T12:00:00.000Z", text: "yes" }],
    [{ id: "local200", text: "yes", images: 0, after: null, known: new Set(), started: Date.parse("2026-11-25T14:00:04.000Z"), sendId: "q200" }],
    Date.parse("2026-11-25T14:00:05.000Z"), "2026-11-25T10:00:00.000Z", 510,
  ),
  preload_no_row: check(
    [],
    [{ kind: "user", ts: "2026-11-25T12:00:00.000Z", text: "yes" }],
    [{ id: "local201", text: "yes", images: 0, after: null, known: new Set(), started: Date.parse("2026-11-25T14:00:04.000Z") }],
    Date.parse("2026-11-25T14:00:05.000Z"), "2026-11-25T10:00:00.000Z", 510,
  ),
}));
"""
    )
    assert out["waiting_behind"] == {"queued": ["u2"], "optimistic": 0, "settled": [], "after": []}
    assert out["fifo_local_first"] == {"queued": ["q2"], "optimistic": 0, "settled": ["local1"], "after": []}
    assert out["fifo_nonlocal_first"] == {"queued": ["q2"], "optimistic": 0, "settled": [], "after": [["local2", 1]]}
    assert out["preload_with_row"] == {"queued": ["q200"], "optimistic": 0, "settled": [], "after": []}
    assert out["preload_no_row"] == {"queued": [], "optimistic": 1, "settled": [], "after": []}


def test_antigravity_user_prompt_emits_message(tmp_path):
    """Persisting an Antigravity user prompt emits a live user message for SSE refresh."""
    from flotilla.drivers.antigravity import AntigravityDriver
    from flotilla.drivers.base import SessionConfig

    events = []
    driver = AntigravityDriver(events.append)
    driver.config = SessionConfig(
        session_id="sid-1",
        cwd=str(tmp_path),
        serve_socket=tmp_path / "flotilla.sock",
    )
    driver._record_user_prompt([{"type": "text", "text": "midturn hi"}])
    driver._record_user_prompt([{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}])
    msgs = [e["message"] for e in events if e.get("type") == "message"]
    assert [(m["kind"], m["text"]) for m in msgs] == [("user", "midturn hi"), ("user", "")]
