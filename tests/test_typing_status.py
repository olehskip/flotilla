"""Typing indicators across runner, board, and presentation surfaces."""

import asyncio
import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from acp_fake import acp_op, acp_sid_of, install_acp_fake
from agy_transcript_fixtures import (
    add,
    live_end,
    live_start,
    live_text,
    transcript,
)
from agy_transcript_fixtures import text as agy_text
from board_fixtures import assistant, tool_use, usage, user_prompt
from codex_fake import codex_id, codex_op, release, requests
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import start
from hypothesis import example, given
from hypothesis import strategies as st
from node_runner import run_node_eval
from sdk_fixtures import (
    emit,
    fake_op,
    runner_request,
    sdk,  # noqa: F401
    sdk_new,
    stream_event,
)
from test_agy_permission_prompts import _perm_question_event
from test_auto_reload import _setup_eligible_server
from test_codex_driver import (
    board,  # noqa: F401
    send,
)
from test_live_link_connect import (
    make_config,
    make_runner,
    socket_of,
    subscribe_reply,
    until,
)
from test_r4_serve import Live
from test_sessions_table import NODE_PREAMBLE, ROWS_JS, needs_node
from test_starred import cards_by_name

from flotilla.lifecycle import auto_reload, doing
from flotilla.coordination import starred
from flotilla.safety import telegram_commands
from flotilla.lifecycle.chat import ChatReader
from flotilla.coordination.messages import epoch
from flotilla.sdk import RunnerLink
from flotilla.server import Server

TS0 = "2026-12-15T10:00:00.000Z"
TS1 = "2026-12-15T10:00:05.000Z"
TS2 = "2026-12-15T10:00:12.000Z"
BLOCK_END = {"type": "block_end"}


def status(phase, **extra):
    """Build a runner status event."""
    return {"type": "status", "busy": phase != "idle", "phase": phase, **extra}


def delta(text, block="text", index=0):
    """Build a stream chunk."""
    return {"type": "delta", "block": block, "index": index, "text": text}


class SocketWriter:
    """Collect JSON lines at the runner socket boundary."""

    def __init__(self, sink):
        self.sink = sink

    def write(self, data):
        """Decode a subscriber line."""
        self.sink(json.loads(data))

    def is_closing(self):
        """Keep the subscriber open."""
        return False


def assert_utc_timestamp(timestamp):
    """Require a parseable UTC timestamp."""
    assert isinstance(timestamp, str) and timestamp.endswith("Z"), timestamp
    datetime.fromisoformat(timestamp)


def test_runner_derives_typing_and_replays_its_timestamp(tmp_path, capsys):
    """D1/D7: track typed text, exit on reasoning or block end, and replay the live clock."""

    async def scenario():
        runner = make_runner(tmp_path, [])
        runner.ready.set()
        events = []
        writer = SocketWriter(events.append)
        await runner.answer({"op": "subscribe"}, writer)

        def take(event, *expected):
            events.clear()
            runner.take(event)
            frames = list(expected) if expected else [event]
            if frames[-1].get("phase") in ("typing", "retrying"):
                assert_utc_timestamp(runner.phase_since)
                frames[-1] = {**frames[-1], "phase_since": runner.phase_since}
            assert events == frames

        take(status("model"))
        assert (runner.busy, runner.phase, runner.phase_detail, runner.phase_since) == (
            True,
            "model",
            None,
            None,
        )
        for event in (
            delta(""),
            delta(" "),
            delta("\n\n"),
            delta(None),
            delta("hmm", "thinking", 1),
            BLOCK_END,
        ):
            take(event)
            assert (runner.phase, runner.phase_since) == ("model", None)

        first = delta("Hello")
        take(first, first, status("typing"))
        since = runner.phase_since
        assert_utc_timestamp(since)
        assert (runner.phase, runner.phase_detail) == ("typing", None)
        for text in (" world", " ", "\n"):
            take(delta(text))
            assert (runner.phase, runner.phase_since) == ("typing", since)

        replay = await runner.answer({"op": "subscribe"}, writer)
        assert (replay["phase"], replay["phase_detail"], replay["phase_since"]) == (
            "typing",
            None,
            since,
        )
        thought = delta("hmm", "thinking", 1)
        take(thought, thought, status("model"))
        assert (runner.phase, runner.phase_since) == ("model", None)
        take(first, first, status("typing"))
        take(BLOCK_END, BLOCK_END, status("model"))
        assert (runner.phase, runner.phase_since) == ("model", None)
        assert "typing" not in capsys.readouterr().out

        for phase in ("model", "tool", "idle", "retrying"):
            take(status("typing", detail="ignored"), status("typing"))
            since = runner.phase_since
            assert_utc_timestamp(since)
            take(status("typing", detail="also ignored"), status("typing"))
            assert (runner.phase, runner.phase_detail, runner.phase_since) == (
                "typing",
                None,
                since,
            )
            explicit = (
                status(phase, detail="Reconnecting...")
                if phase == "retrying"
                else status(phase)
            )
            if phase == "idle":
                events.clear()
                runner.take(explicit)
                assert isinstance(runner.turn_finished_at, float) and runner.turn_finished_at > 0
                assert events == [{**explicit, "turn_finished_at": runner.turn_finished_at}]
            else:
                take(explicit)
            assert runner.phase == phase
            if phase == "retrying":
                assert runner.phase_detail == "Reconnecting..."
                assert_utc_timestamp(runner.phase_since)
            else:
                assert (runner.phase_detail, runner.phase_since) == (None, None)
            if phase != "model":
                since = runner.phase_since
                take(first)
                take(BLOCK_END)
                assert (runner.phase, runner.phase_since) == (phase, since)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "timestamps", [{"phase_since": TS1}, {"phase_since": None}, {}]
)
def test_link_restores_typing_from_subscribe_and_clears_on_disconnect(
    tmp_path, timestamps
):
    """D2: restore the socket timestamp verbatim and reset on disconnect."""

    async def scenario():
        server = Server(make_config(tmp_path))
        sid = str(uuid.uuid4())
        release_peer = asyncio.Event()
        peer_done = asyncio.Event()

        async def handler(reader, writer):
            try:
                while line := await reader.readline():
                    request = json.loads(line)
                    if request["op"] == "subscribe":
                        reply = {
                            **subscribe_reply(),
                            **status("typing"),
                            "type": "reply",
                            **timestamps,
                        }
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        await release_peer.wait()
                        return
                    reply = {
                        "type": "reply",
                        "op": request["op"],
                        "ok": True,
                        "context": None,
                    }
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                peer_done.set()

        listener = await asyncio.start_unix_server(
            handler, path=str(socket_of(server.config, sid))
        )
        link = RunnerLink(server, sid)
        try:
            assert await until(lambda: link.connected, 5)
            assert (link.busy, link.phase, link.phase_detail, link.phase_since) == (
                True,
                "typing",
                None,
                timestamps.get("phase_since"),
            )
            listener.close()
            release_peer.set()
            assert await until(lambda: not link.connected, 5)
            assert (link.busy, link.phase, link.phase_detail, link.phase_since) == (
                False,
                "idle",
                None,
                None,
            )
        finally:
            listener.close()
            release_peer.set()
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)
            await listener.wait_closed()
            await asyncio.wait_for(peer_done.wait(), 5)

    asyncio.run(scenario())


def test_link_derives_typing_for_old_runner_without_duplicate_sse(tmp_path):
    """D2: derive typing from an old runner and coalesce the modern runner status."""

    async def scenario():
        server = Server(make_config(tmp_path))
        sid = str(uuid.uuid4())
        queue = asyncio.Queue()
        server.live.setdefault(sid, set()).add(queue)
        link = RunnerLink(server, sid)

        def next_event():
            event = dict(queue.get_nowait())
            event.pop("at", None)
            return event

        try:
            link.take(status("model"))
            assert next_event() == status("model")
            for event in (
                delta(""),
                delta(" "),
                delta("\n\n"),
                delta(None),
                delta("hmm", "thinking"),
            ):
                link.take(event)
                assert next_event() == event
                assert queue.empty()

            first = delta("Hello")
            link.take(first)
            assert next_event() == first
            assert link.phase == "typing"
            assert next_event() == status("typing")
            since = link.phase_since
            assert_utc_timestamp(since)
            link.take(status("typing", detail="ignored"))
            link.take(delta(" world"))
            assert next_event() == delta(" world")
            assert queue.empty()
            assert (link.phase, link.phase_detail, link.phase_since) == (
                "typing",
                None,
                since,
            )

            for event in (delta("next thought", "thinking"), BLOCK_END):
                link.take(event)
                assert next_event() == event
                assert next_event() == status("model")
                assert link.phase_since is None
                link.take(status("model"))
                assert queue.empty()
                link.take(status("typing"))
                assert next_event() == status("typing")
                assert_utc_timestamp(link.phase_since)

            for phase in ("model", "tool", "retrying", "idle"):
                link.take(status(phase))
                assert next_event() == status(phase)
                if phase != "retrying":
                    assert link.phase_since is None
                if phase != "model":
                    link.take(first)
                    assert next_event() == first
                    assert queue.empty()
                    assert link.phase == phase
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)

    asyncio.run(scenario())


def test_activity_typing_precedence_and_timestamp_fallback():
    """D3: typing survives a thinking record and yields to existing priority phases."""
    chat = ChatReader()
    chat.add(user_prompt(TS0, "go"))
    turn = doing.TurnWatch()
    turn.call_start = TS0
    turn.answered = True

    def activity(status="busy", **extra):
        return doing.phase_activity(chat, turn, [], status, TS2, epoch(TS2), **extra)

    typing = {"typing": True, "typing_since": TS1}
    act = activity(**typing)
    assert (act["phase"], act["since"]) == ("typing", TS1)
    act = activity(typing=True)
    assert (act["phase"], act["since"]) == ("typing", TS0)
    turn.call_start = None
    act = activity(typing=True)
    assert (act["phase"], act["since"]) == ("typing", activity()["since"])
    assert activity("idle", **typing)["phase"] == "idle"
    assert activity(typing_since=TS1)["phase"] == "idle"
    turn.answered = False
    assert activity(typing_since=TS1)["phase"] == "model"

    chat.add(
        assistant(
            TS1, "agent-msg", [tool_use("agent-call", "Agent", {})], usage(1, 1, 0, 0)
        )
    )
    assert activity(**typing)["phase"] == "subagents"
    chat.add(
        assistant(
            TS1,
            "bash-msg",
            [tool_use("bash-call", "Bash", {"command": "pwd"})],
            usage(1, 1, 0, 0),
        )
    )
    assert activity(**typing)["phase"] == "tool"
    assert activity(retry=("Reconnecting...", TS1), **typing)["phase"] == "retrying"
    assert (
        activity("waiting", retry=("Reconnecting...", TS1), **typing)["phase"]
        == "waiting_input"
    )


def test_server_reports_typing_only_for_connected_running_sdk_session(
    tmp_path, monkeypatch
):
    """D4: ignore stale typing states and hold auto-reload during typing."""
    with monkeypatch.context() as setup:
        server, home, link, now_mono, now_epoch = _setup_eligible_server(tmp_path, setup)
    monkeypatch.setattr(server, "_runner", lambda name: link if name == "w1" else None)
    try:
        session = server.log.board["sessions"]["w1"]
        assert auto_reload.eligible(server, "w1", session, now_mono, now_epoch)
        link.phase = "typing"
        link.phase_since = TS1
        assert not auto_reload.eligible(server, "w1", session, now_mono, now_epoch)

        path = (
            server.config.claude_home
            / "projects"
            / "x"
            / f"{session['session_id']}.jsonl"
        )
        path.write_text(json.dumps(user_prompt(TS0, "go")) + "\n")
        asyncio.run(server.read_transcripts(["w1"]))

        busy = {**session, "status": "busy"}
        link.busy = True
        activity = server.activity("w1", busy)
        assert activity is not None
        assert (activity["phase"], activity["since"]) == ("typing", TS1)
        for overrides in ({"running": False}, {"kind": "screen"}):
            assert (server.activity("w1", {**busy, **overrides}) or {}).get(
                "phase"
            ) != "typing"
        link.connected = False
        assert (server.activity("w1", busy) or {}).get("phase") != "typing"
        monkeypatch.setattr(
            server, "_runner", lambda name: SimpleNamespace(connected=True, busy=True)
        )
        assert (server.activity("w1", busy) or {}).get("phase") != "typing"
    finally:
        shutil.rmtree(home)


@pytest.mark.parametrize(
    ("permission_open", "expected"),
    [
        (False, ("typing", TS1, None)),
        (True, ("waiting_input", TS2, "run_command")),
    ],
    ids=["typing", "permission"],
)
def test_board_and_doing_report_live_activity_before_transcript_discovery(
    tmp_path, monkeypatch, permission_open, expected
):
    """D4: show typing from the connected runner while transcript discovery is pending."""
    server, home, link, _, _ = _setup_eligible_server(tmp_path, monkeypatch)
    try:
        link.busy = True
        link.phase = "typing"
        link.phase_since = TS1
        link.movable_tools = []
        link.context = None
        link.stop_for_compact = False
        if permission_open:
            link.questions = {"call_1": _perm_question_event(ts=TS2)}

        doing_activity = asyncio.run(server.doing("w1"))["activity"]
        board_activity = server.board()["sessions"]["w1"]["activity"]
        for activity in (board_activity, doing_activity):
            assert activity is not None
            assert (activity["phase"], activity["since"], activity["tool"]) == expected
    finally:
        shutil.rmtree(home)


def test_starred_typing_follows_an_open_thinking_entry():
    """D5: append precise live typing ticker data after thinking, only when active."""
    chat = ChatReader()
    chat.add(
        assistant(
            TS0,
            "m1",
            [{"type": "thinking", "thinking": "hmm", "signature": "sig"}],
            usage(1, 1, 0, 0),
        )
    )
    activity = {"phase": "typing", "since": TS1}
    inactive = starred._extract_activities("s1", chat.items, activity, is_active=False)
    assert [(entry["text"], entry["duration_s"]) for entry in inactive] == [
        ("thinking", None)
    ]
    assert starred._extract_activities("s1", chat.items, activity, is_active=True) == [
        *inactive,
        {
            "id": f"s1:live:typing:{TS1}",
            "text": "typing",
            "started_ts": TS1,
            "duration_s": None,
        },
    ]


def test_telegram_typing_elapsed_time():
    """D5: label typing and format its duration when available."""
    assert (
        telegram_commands.phase_text({"phase": "typing", "since": TS0}, epoch(TS2))
        == "typing · 12 s"
    )
    assert (
        telegram_commands.phase_text({"phase": "typing", "since": None}, epoch(TS2))
        == "typing"
    )


@needs_node
def test_frontend_typing_text_and_sort_rank():
    """D6: render elapsed typing time and sort typing as working even when idle."""
    script = (
        NODE_PREAMBLE
        + ROWS_JS
        + r"""
const dir = path.join(__dirname, "src/entities/sessions");
const { activityParts, activityText } = loadModule(path.join(dir, "activity.ts"));
const { sortRows } = loadModule(path.join(dir, "sessionColumns.tsx"));
const now = Date.parse("2026-12-15T10:00:12.000Z");
const typing = act("typing", "2026-12-15T10:00:00.000Z");
const noSince = { ...typing, since: null };
const rows = [
  row("a-idle", { activity: act("idle", null) }),
  row("c-typing", { activity: typing }),
  row("b-model", { activity: act("model", typing.since) }),
  row("d-waiting", { activity: act("waiting_input", typing.since) }),
];
console.log(JSON.stringify({
  parts: [activityParts(typing, now), activityParts(noSince, now)],
  text: [typing, noSince].map((value) => activityParts(value, now) && activityText(value, now)),
  sorted: names(sortRows(rows, "-activity")),
}));
"""
    )
    result = run_node_eval(script, REPO / "frontend")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "parts": [
            {"words": "typing", "time": "12 s"},
            {"words": "typing", "time": None},
        ],
        "text": ["typing · 12 s", "typing"],
        "sorted": ["b-model", "c-typing", "d-waiting", "a-idle"],
    }


def phase(flotilla, name, want, timeout=5):
    """Wait for and return a visible board phase."""

    def activity():
        result = flotilla.board()["sessions"][name].get("activity")
        return result if result and result["phase"] == want else None

    actual = wait_for(activity, timeout, 0.05)
    assert actual, flotilla.board()["sessions"][name].get("activity")
    return actual


def assert_typing_surfaces(flotilla, name, sid):
    """Check all public live activity surfaces and runner replay."""
    activity = phase(flotilla, name, "typing")
    since = activity["since"]
    assert_utc_timestamp(since)
    assert flotilla.get_json(f"/api/sessions/{name}/doing")["activity"] == activity
    ticker = cards_by_name(flotilla.get_json("/api/starred"))[name]["activities"]
    assert ticker[-1]["text"] == "typing", ticker
    assert ticker[-1]["started_ts"] == since
    assert ticker[-1]["duration_s"] is None
    replay = runner_request(flotilla, sid, {"op": "subscribe"})
    assert (replay["busy"], replay["phase"], replay["phase_detail"]) == (
        True,
        "typing",
        None,
    )
    assert_utc_timestamp(replay["phase_since"])
    live = Live(flotilla, name)
    try:
        assert live.resp.status == 200
        initial = wait_for(
            lambda: next(
                (event for event in live.data() if event.get("type") == "status"), None
            ),
            5,
            0.05,
        )
        assert initial is not None
        assert {k: v for k, v in initial.items() if k != "at"} == status("typing")
    finally:
        live.close()
    return since


@needs_screen
def test_claude_typing_after_reasoning_record(sdk):  # noqa: F811
    """D7: show typing after an answered thinking block and clear on tool and idle."""
    start(sdk)
    name, sid = sdk_new(sdk)
    send(sdk, name, "work [hold]")
    assert sdk.wait_session(name, {"status": "busy"})

    def stream(index, block, value):
        emit(
            sdk,
            sid,
            stream_event(
                sid,
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": f"{block}_delta", block: value},
                },
            ),
        )

    # The fake sends its default chunks before holding. Start the controlled
    # sequence with a thinking delta, then a whitespace-only text delta.
    stream(2, "thinking", "hmm")
    phase(sdk, name, "model")
    stream(3, "text", "\n\n")
    phase(sdk, name, "model")

    thought = {"type": "thinking", "thinking": "hmm", "signature": "sig"}
    thinking_record = assistant(TS0, "msg-typing-thought", [thought], usage(1, 1, 0, 0))
    fake_op(sdk, sid, {"op": "append", "records": [thinking_record]})
    emit(
        sdk,
        sid,
        {
            **thinking_record,
            "parent_tool_use_id": None,
            "session_id": sid,
            "uuid": str(uuid.uuid4()),
        },
    )
    stream(3, "text", "Hello")
    assert_typing_surfaces(sdk, name, sid)
    fake_op(
        sdk,
        sid,
        {
            "op": "tool",
            "tool_use_id": "toolu_typing",
            "name": "Bash",
            "input": {"command": "pwd"},
        },
    )
    phase(sdk, name, "tool")
    fake_op(
        sdk, sid, {"op": "tool_end", "tool_use_id": "toolu_typing", "output": "/work"}
    )
    fake_op(sdk, sid, {"op": "release"})
    phase(sdk, name, "idle")


@needs_screen
def test_antigravity_typing_persists_across_text_chunks(sdk):  # noqa: F811
    """D8: track live chunks while busy and keep transcript sync idle."""
    install_acp_fake(sdk)
    agy_home = sdk.tmp("agy-home")
    agy_home.mkdir()
    start(sdk, FLOTILLA_AGY_HOME=str(agy_home))
    name, sid = sdk_new(sdk, "--driver", "antigravity")
    acp_sid = acp_sid_of(sdk, sid)
    send(sdk, name, "work [hold_bare]")
    phase(sdk, name, "model")

    def update(notification):
        acp_op(sdk, acp_sid, {"op": "emit", "notifications": [notification]})

    update(live_text("Hello"))
    since = assert_typing_surfaces(sdk, name, sid)
    live = Live(sdk, name)
    try:
        update(live_text(" world"))
        assert wait_for(
            lambda: any(
                event.get("type") == "delta" and event.get("text") == " world"
                for event in live.data()
            ),
            5,
            0.05,
        )
        assert phase(sdk, name, "typing")["since"] == since
        statuses = [
            {k: v for k, v in event.items() if k != "at"}
            for event in live.data()
            if event.get("type") == "status"
        ]
        assert statuses == [status("typing")]
    finally:
        live.close()
    update(live_start("typing-tool", "Run run_command", {"CommandLine": "pwd"}))
    phase(sdk, name, "tool")
    update(live_end("typing-tool"))
    phase(sdk, name, "model")
    update(live_text("again"))
    phase(sdk, name, "typing")
    acp_op(sdk, acp_sid, {"op": "release"})
    phase(sdk, name, "idle")

    live = Live(sdk, name)
    try:
        # Wait until this subscriber is attached before writing the transcript.
        assert wait_for(
            lambda: {"type": "status", "busy": False, "phase": "idle"} in live.data()
        )
        reply = "Out-of-band reply"
        add(transcript(agy_home, acp_sid), agy_text(1000, reply))
        chat_url = f"/api/sessions/{name}/chat"
        assert wait_for(
            lambda: any(
                item.get("kind") == "assistant" and item.get("text") == reply
                for item in sdk.get_json(chat_url)["items"]
            ),
            10,
            0.05,
        )
        assert sdk.board()["sessions"][name]["activity"]["phase"] == "idle"
        assert not any(event.get("phase") == "typing" for event in live.data())
    finally:
        live.close()


@needs_screen
def test_codex_typing_after_reasoning_and_retry(board):  # noqa: F811
    """D9: show agent message deltas after reasoning and resume typing after retry."""
    name, sid = sdk_new(board, "--driver", "codex")
    thread = codex_id(board, sid)
    send(board, name, "work [hold] [quiet]")
    assert wait_for(lambda: len(requests(board, "turn/start", thread)) == 1, 5, 0.05)
    phase(board, name, "model")

    def notify(method, **params):
        codex_op(
            board,
            thread,
            {
                "op": "notify",
                "method": method,
                "params": {"threadId": "__SELF__", "turnId": "__TURN__", **params},
            },
        )

    reasoning = {"type": "reasoning", "id": "r1", "summary": [], "content": []}
    notify("item/started", item=reasoning)
    notify("item/reasoning/summaryTextDelta", itemId="r1", summaryIndex=0, delta="hmm")
    notify("item/completed", item={**reasoning, "summary": ["hmm"]})
    notify("item/started", item={"type": "agentMessage", "id": "a1", "text": ""})
    replay = runner_request(board, sid, {"op": "subscribe"})
    assert replay["phase"] != "typing"

    notify("item/agentMessage/delta", itemId="a1", delta="Hello")
    assert_typing_surfaces(board, name, sid)
    notify("error", willRetry=True, error={"message": "Reconnecting..."})
    phase(board, name, "retrying")
    notify("item/agentMessage/delta", itemId="a1", delta=" world")
    phase(board, name, "typing")
    notify(
        "item/completed",
        item={"type": "agentMessage", "id": "a1", "text": "Hello world"},
    )
    assert wait_for(
        lambda: runner_request(board, sid, {"op": "subscribe"})["phase"] == "model", 5
    )
    notify(
        "item/started",
        item={
            "type": "commandExecution",
            "id": "c1",
            "command": "pwd",
            "cwd": "/work",
            "status": "inProgress",
        },
    )
    phase(board, name, "tool")
    release(board, thread)
    phase(board, name, "idle")


events = st.one_of(
    st.sampled_from([status("idle"), status("model"), status("tool"), BLOCK_END]),
    st.builds(
        lambda detail: status("retrying", detail=detail),
        st.sampled_from([None, "", "Reconnecting... 1/5", "Reconnecting... 2/5"]),
    ),
    st.builds(
        delta,
        st.sampled_from(["", " ", "\n\n", "a", "hi"]),
        st.sampled_from(["text", "thinking"]),
        st.integers(0, 1),
    ),
)


@given(st.lists(events, min_size=1, max_size=50))
@example([status("model"), delta("a"), delta("\n\n"), delta("hi"), BLOCK_END])
def test_runner_and_link_derive_the_same_typing_transitions(sequence):
    """D10: old and updated runner streams yield the same state and no duplicate SSE status."""

    async def scenario(tmp_path):
        runner = make_runner(tmp_path, [])
        server = Server(runner.config)
        new, old = (RunnerLink(server, str(uuid.uuid4())) for _ in range(2))
        queues = [asyncio.Queue(), asyncio.Queue()]
        for link, queue in zip((new, old), queues, strict=True):
            server.live.setdefault(link.session_id, set()).add(queue)
        runner.ready.set()
        await runner.answer({"op": "subscribe"}, SocketWriter(new.take))
        last_statuses = [None, None]
        try:
            for event in sequence:
                was_typing = runner.phase == "typing"
                started = [state.phase_since for state in (runner, new, old)]
                should_enter = (
                    runner.phase == "model"
                    and event.get("block") == "text"
                    and bool(event["text"].strip())
                )
                runner.take(event)
                old.take(event)
                if should_enter:
                    assert runner.phase == "typing"
                for state, initial in zip((runner, new, old), started, strict=True):
                    assert (state.busy, state.phase, state.phase_detail) == (
                        runner.busy,
                        runner.phase,
                        runner.phase_detail,
                    )
                    assert (state.phase_since is not None) == (
                        state.phase in ("retrying", "typing")
                    )
                    assert state.phase_detail is None or state.phase == "retrying"
                    assert state.busy or state.phase != "typing"
                    if was_typing and event.get("block") == "text":
                        assert state.phase == "typing"
                        assert state.phase_since == initial
                for index, queue in enumerate(queues):
                    while not queue.empty():
                        emitted = queue.get_nowait()
                        if emitted["type"] == "status":
                            current = {
                                key: value
                                for key, value in emitted.items()
                                if key != "at"
                            }
                            assert current != last_statuses[index]
                            last_statuses[index] = current
        finally:
            new.stop()
            old.stop()
            await asyncio.gather(new.task, old.task, return_exceptions=True)

    with TemporaryDirectory() as temp:
        asyncio.run(scenario(Path(temp)))


def test_docs_describe_typing_derivation_and_surfaces():
    """D11: describe typing, presentation, timestamps, and old runner compatibility."""
    docs = REPO / "docs"
    behavior = (docs / "behaviour.md").read_text()
    assert "thinking · 12 s" in behavior and "typing · 12 s" in behavior
    for filename, terms in {
        "design.md": ("RunnerLink", "phase_since", "typing", "block_end"),
        "api.md": ("typing", "phase_since"),
        "drivers.md": ("typing", "RunnerLink", "block_end"),
    }.items():
        contents = (docs / filename).read_text()
        assert all(term in contents for term in terms), filename
