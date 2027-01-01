"""Contract tests for the board Chat timeline and its raw transcript namespace."""

import json
import subprocess
from datetime import datetime

import pytest
from board_fixtures import assistant, text, tool_use, usage, user_prompt
from conftest import needs_screen, wait_for
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import flotilla_message
from sdk_fixtures import call_tool, sdk, sdk_new, start, tool_text  # noqa: F401
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright
from test_r3_images import RED, image_block, user_with_images
from test_r4_serve import edge, write_subagent
from test_unread_message_alerts import (
    _attach_transcript,
    _new_msg_alerts,
    _session_new,
    _session_state,
)

CHAT = "/api/sessions/alpha/chat"
ALPHA = "alpha-stable"
BETA = "beta-stable"


def ts(minute, hour=12):
    """Return a timestamp within the synthetic conversation day."""
    return f"2026-11-19T{hour:02}:{minute:02}:00.000Z"


def session(name="alpha", stable=ALPHA, conversation="alpha-chat", **fields):
    """Create a stopped scratch session with a fixed identity and opening time."""
    return _session_new(name, stable, conversation, ts=ts(0), **fields)


def alert(minute, number, kind="agent_alert", *, stable=ALPHA, body=None, data=None):
    """Build a durable board alert with an independent bell ID."""
    event = {
        "type": "user_alert",
        "ts": ts(minute),
        "id": f"ua{number}",
        "kind": kind,
        "text": body or f"{kind} {number}",
        "data": data or {},
    }
    if stable is not None:
        event["session"] = stable
    return event


def chat(board, query="", *, url=CHAT):
    """Read the real board HTTP projection."""
    return board.get_json(f"{url}?{query}")


def add(board, *events):
    """Persist fixture events through the scratch Server event log."""
    board._server.log.append_many(list(events))


def attach(board, *records, name="alpha"):
    """Install fake Claude or ACP JSONL for the named scratch session."""
    return _attach_transcript(board._server, name, list(records))


def contents(page):
    """Extract presentation item payloads in display order."""
    return [row["item"] for row in page["timeline"]]


def raw(page):
    """Select transcript-reader fields from the response."""
    return {
        key: page[key]
        for key in (
            "items",
            "from",
            "cursor",
            "session_id",
            "since",
            "turn_updates",
            "user_question_updates",
        )
    }


def message(
    minute,
    mid,
    to="beta",
    kind="info",
    body="A peer update",
    *,
    sender="alpha",
    re=None,
):
    """Build a real-shaped historical Flotilla peer message."""
    return {
        **flotilla_message(ts(minute), mid, sender, to, kind, body, re=re),
        "delivery": "peer",
    }


@pytest.fixture
def board(inproc):
    """Run an isolated board with two stopped sessions and empty transcripts."""
    inproc.start_server()
    add(inproc, session(), session("beta", BETA, "beta-chat"))
    return inproc


def test_d1_scoped_alert_history_keeps_seen_and_resolved_rows_after_replay(board):
    """Keep the original kind, text, instant, and presentation identity for all five alerts."""
    kinds = ("agent_alert", "resource", "usage", "run", "watch")
    events = [alert(i, i, kind) for i, kind in enumerate(kinds, 1)]
    add(
        board,
        *events,
        alert(6, 6, stable=None),
        alert(7, 7, stable=BETA),
        {"type": "user_alert_seen", "id": "ua1", "ts": ts(8)},
        {"type": "user_alert_resolved", "id": "ua2", "ts": ts(9)},
    )
    page = chat(board)
    assert page["items"] == []
    assert page["timeline_from"] == page["from"] == 0
    assert page["timeline_hidden"] == []
    assert [row["before"] for row in page["timeline"]] == [0] * 5
    assert [
        (item["kind"], item["alert"], item["text"], datetime.fromisoformat(item["ts"]))
        for item in contents(page)
    ] == [
        ("alert", event["kind"], event["text"], datetime.fromisoformat(event["ts"]))
        for event in events
    ]
    assert len({row["key"] for row in page["timeline"]}) == 5
    board.stop_server()
    board.start_server()
    assert chat(board)["timeline"] == page["timeline"]


def test_d1_empty_window_projects_alert_at_the_raw_end(board):
    """Place an alert at the empty chat's raw end without moving its cursor."""
    initial = chat(board)
    add(board, alert(1, 1))
    page = chat(board)
    assert page["items"] == initial["items"] == []
    assert page["cursor"] == initial["cursor"] == "0"
    assert [(row["before"], row["item"]["text"]) for row in page["timeline"]] == [
        (0, "agent_alert 1")
    ]
    assert page["timeline_hidden"] == []


def test_d2_transcript_preserves_explicit_occurrence_and_future_kind(board):
    """Parse a correlated watch block and a legacy transcript-only alert."""
    attach(
        board,
        user_prompt(
            ts(2),
            '<flotilla-alert kind="watch" id="w1" occurrence="2" state="matched">check finished</flotilla-alert>',
        ),
        user_prompt(ts(3), '<flotilla-alert kind="future">legacy only</flotilla-alert>'),
    )
    watch, legacy = chat(board)["items"]
    assert (
        watch["kind"],
        watch["alert"],
        watch["id"],
        str(watch["occurrence"]),
        watch["state"],
        watch["text"],
        watch["ts"],
    ) == ("alert", "watch", "w1", "2", "matched", "check finished", ts(2))
    assert legacy == {
        "kind": "alert",
        "alert": "future",
        "text": "legacy only",
        "ts": ts(3),
    }


def test_d2_late_copy_suppression_is_scoped_and_one_to_one(board):
    """Replace presentation over the retained window and keep unrelated raw alerts visible."""
    add(
        board,
        alert(
            1,
            1,
            "watch",
            body="board version",
            data={"id": "w1", "occurrence": "2", "state": "matched"},
        ),
        alert(
            2,
            2,
            "watch",
            body="shared text",
            data={"id": "w1", "occurrence": "3", "state": "matched"},
        ),
        alert(
            3,
            3,
            "watch",
            stable=BETA,
            data={"id": "w1", "occurrence": "4", "state": "matched"},
        ),
    )
    first = user_prompt(ts(4), "Retained transcript prompt")
    attach(board, first)
    initial = chat(board)
    attach(
        board,
        first,
        user_prompt(
            ts(5),
            '<flotilla-alert kind="watch" id="w1" occurrence="2" state="matched">transcript version</flotilla-alert>',
        ),
        user_prompt(
            ts(6),
            '<flotilla-alert kind="watch" id="w1" occurrence="4" state="matched">other scope</flotilla-alert>',
        ),
        user_prompt(ts(7), '<flotilla-alert kind="watch">shared text</flotilla-alert>'),
    )
    poll = chat(board, f"after={initial['cursor']}&timeline_from=0")
    assert poll["timeline_from"] == 0
    assert poll["timeline"] == initial["timeline"]
    assert poll["timeline_hidden"] == [1]
    assert [item["text"] for item in poll["items"]] == [
        "transcript version",
        "other scope",
        "shared text",
    ]
    assert chat(board, "around=1")["items"][1]["text"] == "transcript version"


def test_d3_incoming_peer_keeps_its_raw_index_and_ack_context(board):
    """Preserve rich and legacy incoming text, plus the compact ack's original reference."""
    add(
        board,
        message(1, "m11", body="Please check the changelog"),
        message(3, "m13", "alpha", "ack", "", sender="beta", re="m11"),
        alert(1, 1),
    )
    attach(
        board,
        user_prompt(
            ts(2),
            '<flotilla-peer from="beta" kind="ask" id="m12">Which file?</flotilla-peer>',
        ),
        user_prompt(ts(3), '<flotilla-peer from="beta" kind="ack" id="m13"></flotilla-peer>'),
        user_prompt(ts(4), '<flotilla-peer from="beta">Legacy body</flotilla-peer>'),
    )
    page = chat(board)
    assert [row["before"] for row in page["timeline"]] == [0, 0]
    ask, ack, legacy = page["items"]
    assert (ask["from"], ask["msg_kind"], ask["id"], ask["ts"], ask["text"]) == (
        "beta",
        "ask",
        "m12",
        ts(2),
        "Which file?",
    )
    assert (ack["msg_kind"], ack["re"], ack["re_text"], ack["ts"], ack["text"]) == (
        "ack",
        "m11",
        "Please check the changelog",
        ts(3),
        "",
    )
    assert (legacy["from"], legacy["text"]) == ("beta", "Legacy body")
    assert chat(board, "around=0")["items"][0] == ask


def test_d4_outgoing_identity_survives_queue_commit_receipt_and_redelivery(board):
    """Project first acceptance once and exclude refused, observed, and other-session messages."""
    original = message(1, "m1", "beta", "ask", "What changed?")
    queued = {**original, "type": "peer_queued", "session": BETA}
    queued.pop("via")
    add(board, queued)
    [first] = chat(board)["timeline"]
    expected = {
        "kind": "message",
        "direction": "out",
        "id": "m1",
        "to": "beta",
        "msg_kind": "ask",
        "text": "What changed?",
        "ts": ts(1),
    }
    assert {key: first["item"][key] for key in expected} == expected
    add(
        board,
        {**original, "ts": ts(2)},
        {"type": "peer_delivery_receipt", "ts": ts(3), "id": "m1", "session": BETA},
        {
            "type": "message_redelivered",
            "ts": ts(4),
            "id": "m1",
            "to": "beta",
            "by": "user",
        },
        {**message(5, "m2"), "type": "refused", "reason": "denied"},
        {**message(6, "m3"), "via": "observed"},
        message(7, "m4", "alpha", sender="beta"),
    )
    assert chat(board)["timeline"] == [first]


def test_d4_outgoing_reply_kinds_do_not_replace_the_mcp_tool_row(board):
    """Keep accepted sender payloads separate from the transcript's tool call and result."""
    add(
        board,
        message(1, "m1", "alpha", "ask", "Original question", sender="beta"),
        message(2, "m2", kind="info"),
        message(3, "m3", kind="answer", body="Yes", re="m1"),
        message(4, "m4", kind="refuse", body="Cannot", re="m1"),
        message(5, "m5", kind="ack", body="", re="m1"),
    )
    attach(
        board,
        user_prompt(ts(1), "Send an acknowledgment"),
        assistant(
            ts(5),
            "ack-call",
            [tool_use("t1", "mcp__flotilla__ack", {"id": "m1"})],
            usage(1, 1, 0, 0),
        ),
        {
            "type": "user",
            "timestamp": ts(5),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": '{"id":"m5"}',
                    },
                ],
            },
        },
    )
    page = chat(board)
    assert [(item["id"], item["msg_kind"], item["text"]) for item in contents(page)] == [
        ("m2", "info", "A peer update"),
        ("m3", "answer", "Yes"),
        ("m4", "refuse", "Cannot"),
        ("m5", "ack", ""),
    ]
    assert contents(page)[-1]["re_text"] == "Original question"
    [tool] = [item for item in page["items"] if item["kind"] == "tool"]
    assert tool["id"] == "t1"
    assert '"m5"' in tool["result"]


def test_d5_stable_identity_survives_rename_but_never_crosses_forget(board):
    """Keep history across reload and rename and own child timelines independently."""
    add(
        board,
        alert(1, 1),
        {
            "type": "session_auto_reload",
            "session": ALPHA,
            "name": "alpha",
            "session_id": "alpha-chat",
            "from_commit": "old",
            "commit": "new",
            "ts": ts(2),
        },
        alert(2, 2),
        {"type": "session_rename", "ts": ts(3), "old": "alpha", "new": "renamed"},
        session("child", "child-stable", "child-chat", parent=ALPHA),
        alert(4, 3, stable="child-stable"),
    )
    parent = chat(board, url="/api/sessions/renamed/chat")
    assert [item["text"] for item in contents(parent)] == [
        "agent_alert 1",
        "agent_alert 2",
    ]
    assert [item["kind"] for item in parent["items"]] == ["notice"]
    assert [item["text"] for item in contents(chat(board, url="/api/sessions/child/chat"))] == [
        "agent_alert 3"
    ]
    add(
        board,
        {"type": "session_forget", "ts": ts(5), "name": "renamed"},
        {**session("renamed", "replacement", "new-chat"), "ts": ts(6)},
        alert(7, 4, stable=ALPHA),
        alert(8, 5, stable="replacement"),
    )
    assert [item["text"] for item in contents(chat(board, url="/api/sessions/renamed/chat"))] == [
        "agent_alert 5"
    ]


def test_d5_switch_boundary_and_clear_follow_visible_conversations(board):
    """Join switch segments and clear only the current conversation history."""
    add(board, {**alert(59, 1), "ts": ts(59, 11)}, alert(15, 2))
    attach(board, user_prompt(ts(20), "Old conversation"))
    add(
        board,
        {
            "type": "session_driver",
            "ts": ts(30),
            "session": ALPHA,
            "from_driver": "claude",
            "driver": "antigravity",
            "previous": "alpha-chat",
            "session_id": "alpha-acp",
            "model": None,
            "effort": None,
            "snapshot": None,
        },
        alert(30, 3),
        alert(35, 4),
    )
    page = chat(board)
    old_index = next(
        i for i, item in enumerate(page["items"]) if item.get("text") == "Old conversation"
    )
    assert [(row["item"]["text"], row["before"] <= old_index) for row in page["timeline"]] == [
        ("agent_alert 2", True),
        ("agent_alert 3", False),
        ("agent_alert 4", False),
    ]
    add(
        board,
        {
            "type": "session_conversation",
            "ts": ts(40),
            "name": "alpha",
            "previous": "alpha-acp",
            "session_id": "alpha-cleared",
            "reason": "clear",
            "snapshot": None,
            "restored_from": None,
        },
        alert(41, 5),
    )
    assert [item["text"] for item in contents(chat(board))] == ["agent_alert 2", "agent_alert 5"]


def test_d6_time_order_preserves_ties_and_compares_offsets_as_instants(board):
    """Put added entries at their raw anchors and keep log order for equal instants."""
    attach(board, user_prompt(ts(1), "First"), user_prompt(ts(4), "Second"))
    add(
        board,
        alert(0, 1),
        {**message(2, "m1"), "ts": "2026-11-19T13:02:00+01:00"},
        alert(2, 2),
        alert(3, 3),
        alert(4, 4),
        alert(5, 5),
    )
    page = chat(board)
    assert [item["text"] for item in page["items"]] == ["First", "Second"]
    assert [(row["before"], row["item"]["text"]) for row in page["timeline"]] == [
        (0, "agent_alert 1"),
        (1, "A peer update"),
        (1, "agent_alert 2"),
        (1, "agent_alert 3"),
        (2, "agent_alert 4"),
        (2, "agent_alert 5"),
    ]


def test_d7_paging_and_late_poll_keep_image_and_search_indices(board):
    """Assign the boundary once and preserve all raw values during re-poll and navigation."""
    attach(
        board,
        user_prompt(ts(1), "Opening"),
        user_with_images(ts(4), "Indexable screenshot", image_block(RED)),
        user_prompt(ts(6), "Final"),
    )
    initial = chat(board)
    search = chat(board, "q=Indexable")
    assert [match["index"] for match in search["matches"]] == [1]
    add(board, alert(2, 1), alert(3, 2), alert(7, 3))
    full = chat(board)
    assert raw(full) == raw(initial)
    assert chat(board, "q=Indexable") == search
    assert chat(board, "around=1")["items"][1] == full["items"][1]
    assert board.http(f"{CHAT}/1/images/0")[::2] == (200, RED)
    first = chat(board, "after=0&limit=1")
    second = chat(board, "after=1&limit=2")
    assert (first["timeline_from"], second["timeline_from"]) == (0, 1)
    assert first["timeline"] == []
    assert second["timeline"] == full["timeline"]
    assert chat(board, "limit=0").get("timeline", []) == []
    poll = chat(board, f"after={initial['cursor']}&timeline_from=0")
    assert (poll["cursor"], poll["from"], poll["items"]) == (initial["cursor"], 3, [])
    assert poll["timeline"] == full["timeline"]


def test_d8_presentation_does_not_close_pending_tool_or_mark_anything_read(board):
    """Keep the pending raw cursor and unread state unchanged when late entries arrive."""
    add(
        board,
        _session_state("alpha", "alpha-chat", running=True, status="busy", ts=ts(1)),
    )
    attach(
        board,
        user_prompt(ts(1), "Run the checks"),
        assistant(
            ts(2),
            "running",
            [text("Working"), tool_use("t1", "Bash", {"command": "pytest"})],
            usage(1, 1, 0, 0),
        ),
    )
    initial = chat(board)
    pending = int(initial["cursor"])
    assert initial["items"][pending]["id"] == "t1"
    assert initial["items"][pending]["result"] is None
    add(board, alert(3, 1), message(4, "m1"))
    before = board.board()["sessions"]["alpha"]
    unread_alerts = _new_msg_alerts(board._server, ALPHA)
    events = list(board._server.log.events)
    poll = chat(board, f"after={initial['cursor']}&timeline_from=0")
    assert poll["cursor"] == initial["cursor"]
    assert [(item["kind"], item["text"]) for item in contents(poll)] == [
        ("alert", "agent_alert 1"),
        ("message", "A peer update"),
    ]
    assert raw(chat(board)) == raw(initial)
    assert list(board._server.log.events) == events
    after = board.board()["sessions"]["alpha"]
    assert (after.get("chat_seen_ts"), after["chat_unread_count"]) == (
        before.get("chat_seen_ts"),
        before["chat_unread_count"],
    )
    assert _new_msg_alerts(board._server, ALPHA) == unread_alerts


def test_d9_opencode_alerts_work_without_enabling_peer_delivery(inproc, monkeypatch):
    """Allow board alert history on a driver whose peer-input capability is false."""
    from flotilla.drivers import DRIVERS

    monkeypatch.setitem(DRIVERS["opencode"].CAPABILITIES, "peer_input", False)
    inproc.start_server()
    add(
        inproc,
        session(driver="opencode"),
        session("beta", BETA, "beta-chat"),
        alert(1, 1),
    )
    assert inproc.board()["sessions"]["alpha"]["capabilities"]["peer_input"] is False
    [item] = contents(chat(inproc))
    assert (item["kind"], item["alert"], item["text"]) == (
        "alert",
        "agent_alert",
        "agent_alert 1",
    )


def test_d9_native_subagent_reader_keeps_its_own_items_and_indices(board):
    """Keep the native subagent reader independent of the main Chat presentation."""
    attach(board, user_prompt(ts(1), "Main prompt"))
    write_subagent(board, "alpha-chat", "ab12cd", [user_prompt(ts(3), "Native subagent prompt")])
    url = "/api/sessions/alpha/subagents/ab12cd/chat"
    initial = chat(board, url=url)
    assert [item["text"] for item in initial["items"]] == ["Native subagent prompt"]
    add(board, alert(1, 1), message(2, "m1"))
    assert [item["text"] for item in contents(chat(board))] == [
        "agent_alert 1",
        "A peer update",
    ]
    assert chat(board, url=url) == initial


@pytest.mark.browser
@pytest.mark.skipif(
    not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required"
)
def test_d3_d7_d8_d9_browser_late_timeline_keeps_retained_rows():
    """Render a late alert and an outgoing peer beside legacy content without losing raw citation indices."""
    script = r"""
import assert from 'node:assert/strict';
import { startBrowserPreview } from './e2e/browser-preview.mjs';
import { chromiumExecutable, loadPlaywright } from './e2e/phone-shake.mjs';

const server = await startBrowserPreview();
try {
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ executablePath: chromiumExecutable() });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true });
    const stamp = '2026-11-19T12:04:00.000Z';
    const items = [
      { kind: 'message', from: 'w1', msg_kind: 'ask', id: 'm12', ts: stamp, text: 'Which file?' },
      { kind: 'alert', alert: 'watch', ts: stamp, text: 'Retained transcript duplicate' },
      { kind: 'assistant', ts: stamp, text: 'Retained assistant reply' },
    ];
    let changed = false;
    await page.route('**/api/sessions/w1/chat*', (route) => {
      const after = new URL(route.request().url()).searchParams.get('after');
      return route.fulfill({ json: {
        items: after === null ? items : [], from: after === null ? 0 : Number(after),
        cursor: '3', session_id: '2b1f6a0e-5d4c-4b8a-9c7e-1f2a3b4c5d6e', since: '2026-11-19T12:00:00.000Z',
        turn_updates: [], user_question_updates: [],
        ...(changed ? {
          timeline_from: 0, timeline_hidden: [1], timeline: [
            { key: 'watch-2', before: 0,
              item: { kind: 'alert', alert: 'watch', ts: stamp, text: 'Late board watch', state: 'matched' } },
            { key: 'peer-13', before: 2,
              item: { kind: 'message', direction: 'out', to: 'w1', ts: stamp,
                msg_kind: 'answer', id: 'm13', text: 'Sent an answer' } },
          ],
        } : {}),
      } });
    });
    await page.goto(server.base + 'sessions/w1', { waitUntil: 'domcontentloaded' });
    const exact = (value) => page.getByText(value, { exact: true });
    const duplicate = page.getByText('Retained transcript duplicate');
    await duplicate.waitFor({ timeout: 5000 });
    await exact('Retained assistant reply').waitFor();
    changed = true;
    await exact('Late board watch').waitFor({ timeout: 10000 });
    await exact('Sent an answer').waitFor();
    await duplicate.waitFor({ state: 'detached' });
    const locate = async (value) => exact(value).evaluate((element) => element.getBoundingClientRect().top);
    assert(await locate('Late board watch') < await locate('Which file?'));
    assert(await locate('Sent an answer') < await locate('Retained assistant reply'));
    const incoming = page.locator('[data-chat-index="0"]').filter({ hasText: 'Which file?' });
    assert.equal(await incoming.count(), 1);
    assert.equal(await incoming.getByRole('link', { name: 'w1' }).getAttribute('href'), '/sessions/w1');
    assert.equal(await incoming.getByRole('button', { name: 'Quote', exact: true }).count(), 1);
    assert.equal(await page.locator('[data-chat-index="2"]').getByText('Retained assistant reply').count(), 1);
    assert.equal(await exact('Retained assistant reply').count(), 1);
    assert.equal(await exact('Late board watch').count(), 1);
  } finally {
    await browser.close();
  }
} finally {
  await server.close();
}
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-"],
        input=script,
        cwd=FRONTEND,
        check=False,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_d2_repeated_legacy_run_episodes_correlate_once_each(board):
    """Match legacy copies by scoped run ID, outcome and event occurrence."""
    run_result = {
        "run_id": "r1",
        "run_name": "index",
        "state": "ended",
        "outcome": "completed",
    }
    add(
        board,
        alert(1, 1, "run", body="Run index (r1) ended: completed", data=run_result),
        alert(3, 2, "run", body="Run index (r1) ended: completed", data=run_result),
    )
    attach(
        board,
        user_prompt(
            ts(2),
            '<flotilla-alert kind="run">Tracked run r1 (index) ended: completed.</flotilla-alert>',
        ),
        user_prompt(
            ts(4),
            '<flotilla-alert kind="run">Tracked run r1 (index) ended: completed.</flotilla-alert>',
        ),
        user_prompt(
            ts(5),
            '<flotilla-alert kind="run">Tracked run r2 (index) ended: completed.</flotilla-alert>',
        ),
    )
    page = chat(board)
    assert page["timeline_hidden"] == [0, 1]
    assert len({row["key"] for row in page["timeline"]}) == 2
    assert [item["ts"] for item in contents(page)] == [ts(1), ts(3)]
    assert page["items"][2]["text"] == "Tracked run r2 (index) ended: completed."


@needs_screen
def test_d4_fake_runner_tell_reaches_both_histories_but_denial_does_not(sdk):
    """Project a real accepted tool call for the sender and keep the recipient's transcript copy."""
    start(sdk)
    sender, sender_id = sdk_new(sdk, name="sender")
    receiver, _ = sdk_new(sdk, name="receiver")
    sender_chat = f"/api/sessions/{sender}/chat"
    receiver_chat = f"/api/sessions/{receiver}/chat"
    refused, _ = tool_text(
        call_tool(sdk, sender_id, "tell", {"to": receiver, "text": "Denied message"})
    )
    assert refused is True
    edge(sdk, sender, receiver)
    refused, result = tool_text(
        call_tool(
            sdk,
            sender_id,
            "tell",
            {"to": receiver, "text": "Accepted message", "require_ack": True},
        ),
    )
    assert refused is False
    mid = json.loads(result)["id"]

    def incoming():
        """Find the fake runner's normalized peer transcript after it receives the message."""
        return [item for item in chat(sdk, url=receiver_chat)["items"] if item.get("id") == mid]

    [received] = wait_for(incoming, 10)
    assert (received["from"], received["msg_kind"], received["text"]) == (
        sender,
        "info",
        "Accepted message",
    )
    assert [
        item for item in contents(chat(sdk, url=receiver_chat)) if item.get("direction") == "out"
    ] == []
    outgoing = [
        item for item in contents(chat(sdk, url=sender_chat)) if item.get("direction") == "out"
    ]
    assert [(item["id"], item["to"], item["msg_kind"], item["text"]) for item in outgoing] == [
        (mid, receiver, "info", "Accepted message"),
    ]


def test_d2_legacy_resource_dedup_needs_persisted_recipient_proof(board):
    """Correlate the legacy resource copy only for the episode's notified session."""
    level = {"level": "warning"}
    delivered = "Memory is low. Stop or shrink your jobs."
    unproven = "Pressure persists. Reduce workers."
    add(
        board,
        alert(1, 1, "resource", body="Host memory pressure warning", data=level),
        {
            "type": "resource_alert",
            "ts": ts(1),
            "id": "ua1",
            "level": "warning",
            "host": "fixture-host",
            "sessions": [{"id": ALPHA, "name": "alpha"}],
            "stats": {},
            "reasons": [],
        },
        {
            "type": "alert",
            "ts": ts(2),
            "kind": "resource",
            "to": "alpha",
            "text": delivered,
            "delivery": "peer",
        },
        {"type": "resource_alert_notified", "ts": ts(2), "id": "ua1", "session": ALPHA},
        alert(4, 2, "resource", body=unproven, data=level),
        {
            "type": "resource_alert",
            "ts": ts(4),
            "id": "ua2",
            "level": "warning",
            "host": "fixture-host",
            "sessions": [{"id": BETA, "name": "beta"}],
            "stats": {},
            "reasons": [],
        },
        {"type": "resource_alert_notified", "ts": ts(5), "id": "ua2", "session": BETA},
    )
    attach(
        board,
        user_prompt(ts(3), f'<flotilla-alert kind="resource">{delivered}</flotilla-alert>'),
        user_prompt(ts(6), f'<flotilla-alert kind="resource">{unproven}</flotilla-alert>'),
    )
    board.stop_server()
    board.start_server()
    page = chat(board)
    assert page["timeline_hidden"] == [0]
    assert [(item["text"], item["ts"]) for item in contents(page)] == [
        ("Host memory pressure warning", ts(1)),
        (unproven, ts(4)),
    ]
    assert [item["text"] for item in page["items"]] == [delivered, unproven]


def test_d2_independent_watch_result_replays_before_runner_delivery(board):
    """Show a durable watcher result before its matching transcript occurrence arrives."""
    status, _, body = board.post_json(
        "/api/watches",
        {"session": "alpha", "kind": "timer", "params": {"delay_seconds": 60}, "max_minutes": 5, "max_fires": 2},
    )
    assert status in (200, 201), body
    watch_id = json.loads(body)["id"]
    add(
        board,
        {
            "type": "watch_result",
            "ts": ts(2),
            "id": watch_id,
            "cursor": {},
            "state": "matched",
            "occurrence": 2,
            "text": "Independent watcher finished",
        },
    )
    board.stop_server()
    board.start_server()
    before = chat(board)
    assert before["items"] == []
    assert before["timeline_hidden"] == []
    [item] = contents(before)
    assert (
        item["kind"],
        item["alert"],
        item["id"],
        str(item["occurrence"]),
        item["state"],
        item["ts"],
        item["text"],
    ) == (
        "alert",
        "watch",
        watch_id,
        "2",
        "matched",
        ts(2),
        "Independent watcher finished",
    )
    assert contents(chat(board, url="/api/sessions/beta/chat")) == []

    attach(
        board,
        user_prompt(
            ts(3),
            f'<flotilla-alert kind="watch" id="{watch_id}" occurrence="2" state="matched">Runner copy</flotilla-alert>',
        ),
    )
    after = chat(board, f"after={before['cursor']}&timeline_from=0")
    assert after["timeline"] == before["timeline"]
    assert after["timeline_hidden"] == [0]
    assert [item["text"] for item in after["items"]] == ["Runner copy"]


def test_d5_safe_compact_and_restore_open_new_alert_windows(board):
    """Restore the saved transcript and its alert window alongside fresh alerts."""
    original = user_prompt(ts(1), "Prompt saved in the snapshot")
    attach(board, original)
    add(
        board,
        alert(2, 1),
        {
            "type": "session_conversation",
            "ts": ts(10),
            "name": "alpha",
            "previous": "alpha-chat",
            "session_id": "alpha-compacted",
            "reason": "clear",
            "snapshot": "v1",
            "restored_from": None,
            "compact": "handoff",
        },
        alert(11, 2),
    )
    compacted = chat(board)
    assert compacted["since"] == ts(10)
    assert [item["text"] for item in contents(compacted)] == ["agent_alert 2"]
    add(
        board,
        {
            "type": "session_conversation",
            "ts": ts(20),
            "name": "alpha",
            "previous": "alpha-compacted",
            "session_id": "alpha-restored",
            "reason": "restore",
            "snapshot": "v2",
            "restored_from": "v1",
        },
        alert(20, 3),
    )
    attach(board, original)
    restored = chat(board)
    assert restored["since"] == ts(20)
    [(prompt_index, prompt)] = [
        (restored["from"] + offset, item)
        for offset, item in enumerate(restored["items"])
        if item["kind"] == "user"
    ]
    assert (prompt["text"], prompt["ts"]) == ("Prompt saved in the snapshot", ts(1))
    assert [(item["text"], item["ts"]) for item in contents(restored)] == [
        ("agent_alert 1", ts(2)),
        ("agent_alert 3", ts(20)),
    ]
    assert all(row["before"] > prompt_index for row in restored["timeline"])
