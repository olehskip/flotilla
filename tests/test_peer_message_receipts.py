"""Peer reply intent and receipts through the board tools, replay, and UI."""

import asyncio
import json
import subprocess
from unittest.mock import AsyncMock

import pytest
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import events_of, post
from inproc_fixtures import inproc as _inproc
from mcp_fixtures import connect, message_lines, refusal, stable_id
from night_helpers import edge, flotilla_message, shift
from sdk_fixtures import (
    fake_op,
    inbox,
    runner_request,
    runner_sock,
    sdk_new,
    start_runner,
    starts,
)
from sdk_fixtures import sdk as _sdk
from test_auto_hibernate_serve import (
    pause_screen_launch,
    release_screen_launch,
    session_action,
    sleeping,
    start_hibernate,
)
from test_live_link_connect import socket_of, until
from test_overdue_reminder import OVERDUE, pair, reminded, wait_overdue
from test_phone_shake import FRONTEND, _has_chromium, _has_playwright
from test_starred import add_session

from flotilla.coordination import say as peer_delivery
from flotilla import server as server_module
from flotilla.coordination.graph import save_edges
from flotilla.sdk import RunnerLink
from flotilla.coordination.tool_ops import answer_tool

inproc = _inproc
sdk = _sdk


def message_rows(board):
    """Return flotilla rows keyed by message ID from the live board."""
    return {row["id"]: row for row in board.get_json("/api/messages") if row["via"] == "flotilla"}


@needs_screen
def test_fyis_reach_idle_runner_and_leave_no_reply_debt(mc):
    """D1–D3, D7: both FYI shapes reach an idle runner, survive a legacy ack, and receive ordered receipts."""
    a, ca, b, cb = pair(mc)
    accepted = [
        ca.call("tell", to=b, text="Build finished"),
        ca.call("tell", to=b, text="Tests finished", require_ack=False),
    ]
    assert [row["delivery"] for row in accepted] == ["peer", "peer"]
    ids = [row["id"] for row in accepted]
    assert len(set(ids)) == 2

    # An actionable message establishes that the reminder clock and polling have advanced.
    confirmation = cb.call(
        "tell", to=a, text="Confirm that this is test data", require_ack=True
    )
    mid = confirmation["id"]
    assert [target for target, _ in wait_overdue(mc, [a, b])] == [a]
    assert reminded(mc, [a, b]) == [{"type": "overdue_reminded", "to": a, "ids": [mid]}]

    rows = message_rows(mc)
    assert [
        (
            rows[mid]["kind"],
            rows[mid]["text"],
            rows[mid]["reply_required"],
            rows[mid]["state"],
            bool(rows[mid]["delivered_ts"]),
        )
        for mid in ids
    ] == [
        ("info", "Build finished", False, "closed", True),
        ("info", "Tests finished", False, "closed", True),
    ]
    assert {item["id"] for item in cb.call("messages")["items"]} >= set(ids)
    assert cb.call("inbox") == []
    peer = next(entry for entry in cb.call("peers") if entry["name"] == a)
    assert (peer["open_to_me"], peer["open_from_me"]) == (0, 1)
    assert {row["id"] for row in mc.get_json("/api/messages?state=overdue")} == {mid}
    assert [
        edge["open"]
        for edge in mc.get_json("/api/graph")["edges"]
        if (edge["from"], edge["to"]) == (a, b)
    ] == [0]
    assert "overdue" not in mc.board()["sessions"][b].get("attention", [])

    errors = events_of(mc, "refused")
    assert cb.call("ack", id=ids[0]) == accepted[0]
    assert cb.call("ack", id=ids[0]) == accepted[0]
    assert events_of(mc, "refused") == errors
    assert set(message_rows(mc)) == {*ids, mid}

    marker = message_lines(mc, f"flotilla_{b}")
    assert wait_for(
        lambda: (
            sum(
                'reply_required="false"' in line
                for line in message_lines(mc, f"flotilla_{b}")
            )
            >= 2
        ),
        15,
        0.1,
    ), marker
    marker = message_lines(mc, f"flotilla_{b}")
    assert [mid for line in marker for mid in ids if f'id="{mid}"' in line] == ids
    assert [
        event["id"]
        for event in events_of(mc, "peer_delivery_receipt")
        if event["id"] in ids
    ] == ids


@needs_screen
def test_fyi_alone_does_not_wake_hibernated_recipient_after_restart(sdk):
    """D2/D3: hibernated FYI survives restart and records delivery after an explicit wake."""
    start_hibernate(sdk)
    a, _ = sdk_new(sdk, name="sender")
    b, sid_b = sdk_new(sdk, name="sleeper")
    edge(sdk, a, b)
    settings = {"auto_hibernate": True, "auto_hibernate_minutes": 1}
    assert session_action(sdk, b, "hibernate-settings", settings) == (200, settings)
    sleeping(sdk, b)
    result = connect(sdk, a).call("tell", to=b, text="Passive update")
    assert result["delivery"] == "queued"
    mid = result["id"]
    assert mid in message_rows(sdk)
    assert message_rows(sdk)[mid]["delivered_ts"] is None
    quiet(4)
    assert (sdk.board()["sessions"][b]["hibernated"], starts(sdk, sid_b)) == (
        True,
        ["new"],
    )

    assert sdk.stop_server() == 0
    start_hibernate(sdk)
    sleeping(sdk, b)
    assert message_rows(sdk)[mid]["delivered_ts"] is None
    assert post(sdk, f"/api/sessions/{b}/resume", {})[0] == 200
    assert wait_for(lambda: message_rows(sdk)[mid]["delivered_ts"], 15, 0.1)
    assert starts(sdk, sid_b) == ["new", "resume"]
    assert [
        event["session"]
        for event in events_of(sdk, "peer_delivery_receipt")
        if event["id"] == mid
    ] == [stable_id(sdk, b)]


@needs_screen
def test_answer_closes_question_while_recipient_stays_held(sdk):
    """D5/D7: a sleeping asker has no reply debt for a queued answer; bare ack cannot answer a question."""
    start_hibernate(sdk, FLOTILLA_OVERDUE_SECONDS=str(OVERDUE))
    a, sid_a = sdk_new(sdk, name="asker")
    b, _ = sdk_new(sdk, name="responder")
    edge(sdk, a, b)
    ca, cb = connect(sdk, a), connect(sdk, b)
    question = ca.call("ask", to=b, question="Which branch?")["id"]
    refusal(cb.call, "ack", id=question)
    assert message_rows(sdk)[question]["state"] in {"open", "overdue"}
    assert refusal(ca.call, "answer", id=question, text="wrong party")

    settings = {"auto_hibernate": True, "auto_hibernate_minutes": 1}
    assert session_action(sdk, a, "hibernate-settings", settings) == (200, settings)
    sleeping(sdk, a)
    gate, entered = pause_screen_launch(sdk, a)
    try:
        answer = cb.call("answer", id=question, text="topic-a")
        assert answer["delivery"] == "queued"
        assert wait_for(entered.exists, 10, 0.05)
        question_row, answer_row = (
            message_rows(sdk)[mid] for mid in [question, answer["id"]]
        )
        assert question_row["state"] == "answered"
        assert (
            answer_row["kind"],
            answer_row["re"],
            answer_row["state"],
            answer_row["reply_required"],
            answer_row["delivered_ts"],
        ) == (
            "answer",
            question,
            "closed",
            False,
            None,
        )
        assert cb.call("inbox") == []
        assert sdk.get_json("/api/messages?state=overdue") == []
    finally:
        release_screen_launch(gate, "start")
    assert sdk.wait_session(a, {"running": True, "waking": False})
    assert wait_for(lambda: message_rows(sdk)[answer["id"]]["delivered_ts"], 15, 0.1)
    assert starts(sdk, sid_a) == ["new", "resume"]
    assert wait_for(
        lambda: any(
            answer["id"] in line and "topic-a" in line for line in inbox(sdk, sid_a)
        ),
        15,
        0.1,
    )


@needs_screen
def test_invalid_confirmation_flag_has_no_side_effects(mc):
    """D6: validation refuses a string require_ack without creating a message or queue entry."""
    _, ca, b, _ = pair(mc)
    assert (
        refusal(ca.call, "tell", to=b, text="bad boolean", require_ack="false")
        == "Input validation error: 'false' is not of type 'boolean'"
    )
    assert message_rows(mc) == {}
    assert events_of(mc, "peer_queued") == []


def test_unsupported_peer_input_does_not_get_queued(inproc, monkeypatch):
    """D2: a recipient without peer input must refuse before durable acceptance."""
    inproc.start_server()
    server = inproc._server
    from flotilla.server import driver_capabilities as _driver_capabilities

    add_session(server, inproc.base, "sender")
    add_session(server, inproc.base, "receiver", driver="opencode")
    monkeypatch.setattr(
        "flotilla.server.driver_capabilities",
        lambda d: (
            {**_driver_capabilities(d), "peer_input": False}
            if d == "opencode"
            else _driver_capabilities(d)
        ),
    )
    save_edges(inproc.home, [["sender", "receiver"]])
    monkeypatch.setattr(server, "poll", AsyncMock())
    with pytest.raises(RuntimeError, match="peer"):
        inproc.call_tool("sender", "tell", to="receiver", text="unsupported")
    assert message_rows(inproc) == {}
    assert events_of(inproc, "peer_queued") == []
    assert events_of(inproc, "peer_delivery_receipt") == []


@needs_screen
def test_same_runner_retry_after_lost_reply_does_not_repeat_input(
    sdk, inproc, monkeypatch
):
    """D4: lose the first socket reply after real runner acceptance and retry the original ID."""
    inproc.start_server()
    server = inproc._server
    add_session(server, inproc.base, "answerer")
    sid_b, _ = add_session(server, inproc.base, "asker", busy=True)
    save_edges(inproc.home, [["answerer", "asker"]])
    sent = shift(server.log.events[-1]["ts"], 1)
    server.log.append(
        flotilla_message(sent, "m1", "asker", "answerer", "ask", "Which branch?")
    )
    monkeypatch.setattr(server, "poll", AsyncMock())
    runner = start_runner(sdk)
    calls = []

    async def transport(_server, session, request):
        """Forward to the real runner and discard only its first successful socket reply."""
        assert session["id"] == sid_b and request["op"] == "peer"
        result = await asyncio.to_thread(runner_request, sdk, runner.sid, request)
        assert result["ok"] is True, result
        calls.append(request["meta"]["id"])
        return result if len(calls) > 1 else None

    monkeypatch.setattr(server_module, "runner_call", transport)
    try:
        try:
            result = inproc.call_tool("answerer", "answer", id="m1", text="topic-a")
        except RuntimeError as err:
            pytest.fail(
                f"Accepted input lost its durable answer after the socket reply was lost: {err}"
            )
        mid = result["id"]
        if not calls:
            asyncio.run(peer_delivery.deliver_peers(server))
        assert calls == [mid]
        assert message_rows(inproc)[mid]["delivered_ts"] is None
        asyncio.run(peer_delivery.deliver_peers(server))
        assert calls == [mid, mid]
        assert wait_for(
            lambda: sum("topic-a" in text for text in inbox(sdk, runner.sid)) >= 1,
            10,
            0.1,
        )
        quiet(4)
        assert sum("topic-a" in text for text in inbox(sdk, runner.sid)) == 1
        assert message_rows(inproc)[mid]["delivered_ts"]
        assert [
            event["id"] for event in events_of(inproc, "peer_delivery_receipt")
        ] == [mid]
    finally:
        runner.stop()


@needs_screen
def test_passive_receipt_recovers_after_lost_reply_and_runner_goes_idle(
    sdk, inproc, monkeypatch
):
    """D4: rediscover a FYI the same runner accepted before its subscription and reply were lost."""
    inproc.start_server()
    server = inproc._server
    add_session(server, inproc.base, "sender")
    stable, sid = add_session(server, inproc.base, "recipient")
    save_edges(inproc.home, [["sender", "recipient"]])
    monkeypatch.setattr(server, "poll", AsyncMock())
    runner = start_runner(sdk, sid)
    socket_path = socket_of(server.config, sid)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.symlink_to(runner_sock(sdk, sid))
    text = "FYI accepted in the existing turn"

    async def scenario():
        """Close the old subscription at RPC entry, then reconnect after the runner is idle."""
        link = RunnerLink(server, sid)
        server.runners[sid] = link
        calls = []

        async def transport(_server, session, request):
            """Drop the first successful RPC while the subscription is unavailable."""
            assert session["id"] == stable and request["op"] == "peer"
            calls.append(request["meta"]["id"])
            if len(calls) == 1:
                link.stop()
                await asyncio.gather(link.task, return_exceptions=True)
            result = await asyncio.to_thread(runner_request, sdk, sid, request)
            if len(calls) == 1:
                assert result["ok"] is True, result
                return None
            return result

        monkeypatch.setattr(server_module, "runner_call", transport)
        try:
            assert await until(lambda: link.connected, 10)
            status = await asyncio.to_thread(
                runner_request,
                sdk,
                sid,
                {"op": "send", "id": "u1", "text": "Independent work [hold]"},
            )
            assert status["ok"] is True, status
            assert await until(lambda: link.busy, 10)
            code, result = await answer_tool(
                server,
                "sender",
                {"tool": "tell", "args": {"to": "recipient", "text": text}},
            )
            assert code == 0, result
            mid = json.loads(result)["id"]
            assert calls == [mid]
            assert message_rows(inproc)[mid]["delivered_ts"] is None
            assert await until(
                lambda: any(text in line for line in inbox(sdk, sid)), 10
            )

            await asyncio.to_thread(fake_op, sdk, sid, {"op": "release"})
            assert await asyncio.to_thread(
                wait_for,
                lambda: not runner_request(sdk, sid, {"op": "status"})["busy"],
                10,
                0.1,
            )
            link = RunnerLink(server, sid)
            server.runners[sid] = link
            assert await until(lambda: link.connected and not link.busy, 10)
            await peer_delivery.deliver_peers(server)
            assert await until(
                lambda: bool(message_rows(inproc)[mid]["delivered_ts"]), 10
            )
            assert [
                event["id"] for event in events_of(inproc, "peer_delivery_receipt")
            ] == [mid]
            assert sum(text in line for line in inbox(sdk, sid)) == 1
            assert (
                await asyncio.to_thread(runner_request, sdk, sid, {"op": "status"})
            )["busy"] is False
        finally:
            link.stop()
            await asyncio.gather(link.task, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        runner.stop()


def test_receipt_replays_without_mutating_the_initial_message(inproc):
    """D3/D7: first receipt is projected only past its timestamp on live and reopened logs."""
    inproc.start_server()
    sid_a = inproc.add_session("asker")
    sid_b = inproc.add_session("responder")
    log = inproc._server.log
    base = shift(log.events[-1]["ts"], 1)
    moment = [shift(base, i) for i in range(7)]
    original = {
        **flotilla_message(moment[1], "m1", "asker", "responder", "info", "FYI"),
        "reply_required": False,
        "delivered_ts": None,
        "delivery": "peer",
    }
    legacy = flotilla_message(moment[2], "m2", "responder", "asker", "info", "Legacy")
    queue = {
        **original,
        "type": "peer_queued",
        "initial_delivery": True,
        "session": sid_b,
    }
    log.append_many([original, queue, legacy])
    assert message_rows(inproc)["m1"]["delivered_ts"] is None
    log.append_many(
        [
            {
                "type": "peer_delivery_receipt",
                "ts": moment[3],
                "id": "m1",
                "session": sid_a,
            },
            {
                "type": "peer_delivery_receipt",
                "ts": moment[4],
                "id": "m1",
                "session": sid_b,
            },
            {
                "type": "peer_delivery_receipt",
                "ts": moment[5],
                "id": "m1",
                "session": sid_b,
            },
        ]
    )

    def check_live():
        """Compare valid receipt and repeated receipt state across restart."""
        rows = message_rows(inproc)
        assert rows["m1"]["delivered_ts"] == moment[4]
        row = rows["m2"]
        assert ("reply_required" in row, row["text"]) == (False, "Legacy")

    check_live()
    assert inproc.stop_server() == 0
    inproc.start_server()
    check_live()


@pytest.mark.browser
@pytest.mark.xdist_group("phone-browser")
@pytest.mark.skipif(
    not (_has_chromium() and _has_playwright()), reason="Playwright Chromium required"
)
@pytest.mark.parametrize("profile", ["desktop", "phone"])
def test_message_state_and_receipt_in_messages_and_replay(vite_cache, profile):
    """D8: independently render reply obligation and machine delivery on both layouts."""
    result = subprocess.run(
        ["node", "e2e/peer-message-receipts.mjs", str(vite_cache), profile],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
