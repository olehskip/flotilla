"""Automatic hibernation and delivery through isolated serve and fake runners."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from acp_fake import acp_sid_of, acp_starts, install_acp_fake
from codex_fake import codex_id, install_codex_fake
from codex_fake import requests as codex_requests
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start
from mcp_fixtures import connect, refusal, say, stable_id
from night_helpers import edge, seed_events
from sdk_fixtures import (
    inbox,
    runner_request,
    sdk_new,
    starts,
    wait_runner,
)
from sdk_fixtures import sdk as _sdk
from test_auto_hibernate import sleep_event
from test_auto_reload import W1, _session_new, _session_state, _ts
from test_reload_runner import pause_screen_launch, release_screen_launch, screen_pid
from test_starred import cards_by_name

pytestmark = needs_screen
sdk = _sdk

WAKE_TIMING = {
    "FLOTILLA_MINUTE_SECONDS": "1.5",
    "FLOTILLA_AUTO_HIBERNATE_STAGGER_SECONDS": "0.2",
    "FLOTILLA_AUTO_HIBERNATE_BACKOFF_SECONDS": "0.5",
    "FLOTILLA_AUTO_WAKE_FAILURE_SECONDS": "15",
}


def start_hibernate(flotilla, **env):
    """Start an isolated server with a short hibernation threshold."""
    start(flotilla, **{**WAKE_TIMING, **env})


def configure(flotilla, enabled):
    """Set the board's automatic hibernate policy to one minute."""
    body = {"auto_hibernate": enabled, "auto_hibernate_minutes": 1}
    status, actual = post(flotilla, "/api/settings", body)
    assert status == 200 and {key: actual.get(key) for key in body} == body, (
        status,
        actual,
    )


def session_action(flotilla, name, action, body=None, timeout=10):
    """Call a session lifecycle action through its public API."""
    return post(flotilla, f"/api/sessions/{name}/{action}", body, timeout=timeout)


def sleeping(flotilla, name):
    """Wait for a fully stopped but auto-wakeable runner."""
    row = flotilla.wait_session(
        name, {"running": False, "hibernated": True}, timeout=15
    )
    assert (row.get("running"), row.get("hibernated"), row.get("waking")) == (
        False,
        True,
        False,
    ), row
    assert row["hibernated_ts"]
    return row


def seed_dormant(
    flotilla, *extra, name="w1", sid="0f2cac1c-8577-4835-8324-61966cec42cf"
):
    """Seed a real-folding sleeping session with an existing native conversation ID."""
    session = {
        **_session_new(name=name, conv_id=sid),
        "dir": str(flotilla.base),
    }
    stopped = {
        **_session_state(name=name, conv_id=sid, running=False),
        "cwd": str(flotilla.base),
    }
    seed_events(
        flotilla,
        [session, stopped, {**sleep_event(True, 3), "add_dirs": None}, *extra],
    )
    return sid


def test_settings_api_validates_global_and_session_types(sdk):
    """D1: settings and stable-ID overrides validate ranges and exact JSON types."""
    seed_events(
        sdk,
        [
            {**_session_new(), "dir": str(sdk.base)},
            {
                **_session_new(
                    name="screen1", sid="sid-screen", kind="screen", conv_id=None
                ),
                "dir": str(sdk.base),
            },
        ],
    )
    start_hibernate(sdk)
    defaults = sdk.get_json("/api/settings")
    assert (defaults.get("auto_hibernate"), defaults.get("auto_hibernate_minutes")) == (
        False,
        240,
    )

    status, updated = post(
        sdk, "/api/settings", {"auto_hibernate": True, "auto_hibernate_minutes": 60}
    )
    assert (status, updated["auto_hibernate"], updated["auto_hibernate_minutes"]) == (
        200,
        True,
        60,
    )
    settings = events_of(sdk, "setting")
    assert {row["key"]: row["value"] for row in settings} == {
        "auto_hibernate": True,
        "auto_hibernate_minutes": 60,
    }
    for bad in (0, 10081, True, 1.0, "60"):
        assert post(sdk, "/api/settings", {"auto_hibernate_minutes": bad})[0] == 422, (
            bad
        )
    for bad in (1, "true", None):
        assert post(sdk, "/api/settings", {"auto_hibernate": bad})[0] == 422, bad
    assert events_of(sdk, "setting") == settings

    valid = {"auto_hibernate": False, "auto_hibernate_minutes": 10080}
    assert session_action(sdk, "w1", "hibernate-settings", valid) == (200, valid)
    inherit = {"auto_hibernate": None, "auto_hibernate_minutes": None}
    assert session_action(sdk, "w1", "hibernate-settings", inherit) == (200, inherit)
    overrides = events_of(sdk, "session_hibernate_settings")
    assert [
        (e["session"], e["auto_hibernate"], e["auto_hibernate_minutes"])
        for e in overrides
    ] == [(W1, False, 10080), (W1, None, None)]
    assert session_action(sdk, "missing", "hibernate-settings", valid)[0] == 404
    status, refusal_body = session_action(sdk, "screen1", "hibernate-settings", valid)
    assert (
        status == 409
        and "screen1: Automatic hibernate needs a runner session" in str(refusal_body)
    )
    for bad in (0, 10081, False, 1.0, "1"):
        body = {**valid, "auto_hibernate_minutes": bad}
        assert session_action(sdk, "w1", "hibernate-settings", body)[0] == 422, bad
    assert (
        session_action(sdk, "w1", "hibernate-settings", {**valid, "auto_hibernate": 1})[
            0
        ]
        == 422
    )
    assert events_of(sdk, "session_hibernate_settings") == overrides


@pytest.mark.parametrize("driver", ["claude", "antigravity", "codex"])
def test_idle_runner_sleeps_and_cli_send_resumes_same_conversation(
    sdk, monkeypatch, driver
):
    """D4/D6/D10: all drivers sleep after runner exit and a CLI send wakes the same conversation."""
    if driver == "antigravity":
        install_acp_fake(sdk)
    elif driver == "codex":
        monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
        install_codex_fake(sdk)
    start_hibernate(sdk)
    name, sid = sdk_new(sdk, "--driver", driver, name="worker")

    stable = stable_id(sdk, name)
    native = sid
    if driver == "antigravity":
        native = acp_sid_of(sdk, sid)
    elif driver == "codex":
        native = codex_id(sdk, sid)

    def has_chat(text):
        return any(
            item.get("text") == text
            for item in sdk.get_json(f"/api/sessions/{name}/chat")["items"]
        )

    assert session_action(sdk, name, "send", {"text": "before sleep"})[0] == 200
    assert wait_for(lambda: has_chat("before sleep"), 15, 0.1)
    alive = sdk.wait_session(name, {"running": True, "status": "idle"})
    assert alive["session_id"] == sid
    assert runner_request(sdk, sid, {"op": "subscribe"}).get("hibernate_safe") is True
    old_screen = screen_pid(sdk, name)
    configure(sdk, True)

    row = sleeping(sdk, name)
    assert row["session_id"] == sid
    before_wake = sdk.events()
    stopped = [
        i
        for i, event in enumerate(before_wake)
        if event["type"] == "session_state"
        and event.get("name") == name
        and not event["running"]
    ]
    [sleep_index] = [
        i
        for i, event in enumerate(before_wake)
        if event["type"] == "session_hibernated"
        and event["session"] == stable
        and event["hibernated"]
    ]
    assert stopped and stopped[-1] < sleep_index
    assert before_wake[sleep_index]["reason"] == "idle"
    assert row["hibernated_ts"] == before_wake[sleep_index]["ts"]
    assert "hibernated_add_dirs" not in row
    card = cards_by_name(sdk.get_json("/api/starred"))[name]
    assert (card["status"], card["status_since"]) == ("sleeping", row["hibernated_ts"])
    assert has_chat("before sleep")

    configure(sdk, False)
    result = cli(sdk, "send", name, "wake from terminal")
    assert (result.returncode, result.stdout.strip()) == (0, f"queued u2 for {name}"), (
        result.stderr
    )
    awake = sdk.wait_session(
        name, {"running": True, "hibernated": False, "waking": False}
    )
    assert (awake["running"], awake["hibernated"], awake["session_id"]) == (
        True,
        False,
        sid,
    )
    assert screen_pid(sdk, name) != old_screen
    assert wait_for(lambda: has_chat("wake from terminal"), 15, 0.1)
    assert has_chat("before sleep")
    if driver == "claude":
        assert starts(sdk, sid) == ["new", "resume"]
    elif driver == "antigravity":
        assert acp_starts(sdk, sid) == ["new", "resume"]
        assert acp_sid_of(sdk, sid) == native
    else:
        assert [
            req["params"]["threadId"]
            for req in codex_requests(sdk, "thread/resume", native)
        ] == [native]


def test_two_sends_share_wake_and_deliver_in_queue_order(sdk):
    """D5/D6/D9: simultaneous sends and an explicit Wake share one runner launch."""
    start_hibernate(sdk)
    name, sid = sdk_new(sdk, name="worker")
    configure(sdk, True)
    sleeping(sdk, name)
    configure(sdk, False)

    gate, entered = pause_screen_launch(sdk, name)
    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            texts = ("first queued message", "second queued message")
            requests = [
                pool.submit(session_action, sdk, name, "send", {"text": text})
                for text in texts
            ]
            replies = [request.result(timeout=12) for request in requests]
            assert all(
                status == 200 and body["state"] == "queued" for status, body in replies
            )
            expected = {body["id"]: text for (_, body), text in zip(replies, texts)}
            assert wait_for(entered.exists, 10, 0.05)
            row = sdk.wait_session(name, {"waking": True}, timeout=2)
            assert row["waking"] is True
            queue = sdk.get_json(f"/api/sessions/{name}/queue")
            assert [(item["id"], item["reason"]) for item in queue] == [
                (send_id, "waking session") for send_id in sorted(expected)
            ]
            code, body = session_action(sdk, name, "stop", timeout=5)
            assert code == 409 and "busy with a wake" in str(body), (code, body)
            manual = pool.submit(session_action, sdk, name, "resume", None, 25)
            quiet(2)
            assert not manual.done()
        finally:
            release_screen_launch(gate, "start")
        assert manual.result(timeout=26)[0] == 200

    assert wait_for(lambda: all(text in inbox(sdk, sid) for text in texts), 15, 0.05)
    assert [text for text in inbox(sdk, sid) if text in texts] == [
        expected[send_id] for send_id in sorted(expected)
    ]
    assert starts(sdk, sid) == ["new", "resume"]


def test_manual_stop_disarms_sleep_without_resuming(sdk):
    """D5: Stop converts sleeping to ordinary stopped, and a later send stays refused."""
    sid = seed_dormant(sdk)
    start_hibernate(sdk)
    sleeping(sdk, "w1")
    assert session_action(sdk, "w1", "stop") == (200, {"message": "stopped w1"})
    events = events_of(sdk, "session_hibernated")
    assert [(event["hibernated"], event["reason"]) for event in events] == [
        (True, "idle"),
        (False, "user_stop"),
    ]
    row = sdk.board()["sessions"]["w1"]
    assert (row["running"], row["hibernated"], row["hibernated_ts"], row["waking"]) == (
        False,
        False,
        None,
        False,
    )
    assert session_action(sdk, "w1", "stop")[0] == 409
    assert session_action(sdk, "w1", "send", {"text": "do not wake"})[0] == 409
    assert starts(sdk, sid) == []


def test_ack_is_recorded_without_wake_then_peer_message_wakes(sdk):
    """D7/D10: sleeping peers accept a non-waking ack and wake for a later tell."""
    start_hibernate(sdk)
    worker, worker_sid = sdk_new(sdk, name="worker")
    peer, _ = sdk_new(sdk, name="peer")
    edge(sdk, worker, peer)
    edge(sdk, peer, worker)
    peer_tools = connect(sdk, peer)
    worker_tools = connect(sdk, worker)
    initial = say(worker_tools, to=peer, text="Here is the parser result.")
    assert wait_for(
        lambda: any(
            e.get("id") == initial["id"] and e.get("kind") == "info"
            for e in events_of(sdk, "message")
        ),
        10,
        0.1,
    )

    override = {"auto_hibernate": True, "auto_hibernate_minutes": 1}
    assert session_action(sdk, worker, "hibernate-settings", override) == (
        200,
        override,
    )
    sleeping(sdk, worker)
    assert (
        next(
            item["state"] for item in peer_tools.call("peers") if item["name"] == worker
        )
        == "sleeping"
    )
    acknowledgement = say(peer_tools, kind="ack", re=initial["id"])
    assert acknowledgement["delivery"] == "queued"
    ack_id = acknowledgement["id"]
    events = sdk.events()
    sequence = [e for e in events if e.get("id") == ack_id]
    assert [e["type"] for e in sequence] == ["message", "peer_queued"]
    assert sequence[0]["delivered_ts"] is None
    assert sequence[1]["requeue"] is True
    quiet(4)
    assert (sdk.board()["sessions"][worker]["hibernated"], starts(sdk, worker_sid)) == (
        True,
        ["new"],
    )

    override["auto_hibernate"] = False
    assert session_action(sdk, worker, "hibernate-settings", override) == (
        200,
        override,
    )
    message = say(peer_tools, to=worker, text="Now check the tests.")
    assert message["delivery"] == "queued"
    assert (
        sdk.wait_session(worker, {"running": True, "waking": False})["running"] is True
    )
    assert wait_for(
        lambda: any(message["id"] in text for text in inbox(sdk, worker_sid)), 15, 0.1
    )
    assert starts(sdk, worker_sid) == ["new", "resume"]
    assert len([e for e in events_of(sdk, "message") if e.get("id") == ack_id]) == 1
    assert [e["id"] for e in events_of(sdk, "peer_delivered") if e["id"] == ack_id] == [
        ack_id
    ]

    assert session_action(sdk, worker, "stop")[0] == 200
    assert sdk.wait_session(worker, {"running": False})["running"] is False
    assert "not running" in refusal(
        say, peer_tools, to=worker, text="Never wake stopped."
    )


def test_answer_to_sleeping_session_wakes_and_delivers(sdk):
    """D8: a recorded open question answer queues user input and wakes its sleeping recipient."""
    qid = "q1"
    sid = seed_dormant(
        sdk,
        {
            "type": "user_question",
            "id": qid,
            "session": W1,
            "question": "Choose a plan?",
            "options": None,
            "multi": False,
            "ts": _ts(4),
        },
    )
    start_hibernate(sdk)
    sleeping(sdk, "w1")
    assert (
        post(sdk, f"/api/user-questions/{qid}/answer", {"answer": "Plan A"})[0] == 200
    )
    expected = f'Answer to your question {qid} ("Choose a plan?"): Plan A'
    assert wait_for(lambda: expected in inbox(sdk, sid), 15, 0.1)
    assert starts(sdk, sid) == ["resume"]
    assert [(e["id"], e["answer"]) for e in events_of(sdk, "user_answer")] == [
        (qid, "Plan A")
    ]


def test_wake_failure_retains_queue_and_explicit_wake_retries(sdk):
    """D9: failed startup stays sleeping, records an error, and explicit Wake bypasses backoff."""
    start_hibernate(sdk)
    name, sid = sdk_new(sdk, name="worker")
    configure(sdk, True)
    sleeping(sdk, name)
    configure(sdk, False)
    stable = stable_id(sdk, name)

    gate, entered = pause_screen_launch(sdk, name)
    release_screen_launch(gate, "fail")
    status, body = session_action(sdk, name, "send", {"text": "survives failure"})
    assert (status, body["state"]) == (200, "queued")
    assert wait_for(entered.exists, 10, 0.05)

    def failure():
        return next(
            (
                e
                for e in events_of(sdk, "user_alert")
                if e["session"] == stable
                and e["kind"] == "session_error"
                and e["text"].startswith("Auto-wake failed: ")
            ),
            None,
        )

    report = wait_for(failure, 15, 0.1)
    assert report
    row = sleeping(sdk, name)
    assert row["error"]["text"] == report["text"]
    [queued] = sdk.get_json(f"/api/sessions/{name}/queue")
    assert queued["state"] == "queued"
    assert queued["reason"] == report["text"].replace(
        "Auto-wake failed: ", "wake failed: ", 1
    )

    release_screen_launch(gate, "start")
    assert session_action(sdk, name, "resume", timeout=25)[0] == 200
    assert wait_runner(sdk, sid)
    assert wait_for(lambda: "survives failure" in inbox(sdk, sid), 15, 0.1)
    row = sdk.wait_session(name, {"running": True, "waking": False})
    assert row["running"] is True and row["error"] is None
    assert starts(sdk, sid) == ["new", "resume"]



def test_deliver_again_wakes_receiver_and_logs_one_redelivery(sdk):
    """D7: a saved message can be delivered again to a sleeping recipient exactly once."""
    start_hibernate(sdk)
    target, target_sid = sdk_new(sdk, name="target")
    peer, _ = sdk_new(sdk, name="peer")
    edge(sdk, peer, target)
    first = say(connect(sdk, peer), to=target, text="Review the generated output.")
    mid = first["id"]
    assert wait_for(
        lambda: sum(mid in line for line in inbox(sdk, target_sid)) == 1, 10, 0.1
    )

    body = {"auto_hibernate": True, "auto_hibernate_minutes": 1}
    assert session_action(sdk, target, "hibernate-settings", body) == (200, body)
    sleeping(sdk, target)
    body["auto_hibernate"] = False
    assert session_action(sdk, target, "hibernate-settings", body) == (200, body)
    assert post(sdk, f"/api/messages/{mid}/deliver") == (
        200,
        {"id": mid, "delivery": "queued"},
    )
    assert wait_for(
        lambda: sum(mid in line for line in inbox(sdk, target_sid)) == 2, 15, 0.1
    )
    assert [
        event["id"]
        for event in events_of(sdk, "message_redelivered")
        if event["id"] == mid
    ] == [mid]
    assert (
        len([event for event in events_of(sdk, "message") if event.get("id") == mid])
        == 1
    )
    assert starts(sdk, target_sid) == ["new", "resume"]


def test_child_completion_wakes_sleeping_parent(sdk):
    """D3/D8: a running child leaves its idle parent eligible, and its completion wakes the parent."""
    start_hibernate(sdk)
    parent, parent_sid = sdk_new(sdk, name="parent")
    status, child = session_action(
        sdk,
        parent,
        "agents",
        {"title": "Child", "name": "child", "driver": "claude", "notify_parent": True},
    )
    assert status == 200 and child["name"] == "child", (status, child)
    assert sdk.wait_session("child", {"running": True})["running"] is True

    body = {"auto_hibernate": True, "auto_hibernate_minutes": 1}
    assert session_action(sdk, parent, "hibernate-settings", body) == (200, body)
    sleeping(sdk, parent)
    assert sdk.board()["sessions"]["child"]["running"] is True
    body["auto_hibernate"] = False
    assert session_action(sdk, parent, "hibernate-settings", body) == (200, body)

    assert session_action(sdk, "child", "send", {"text": "Finish the audit"})[0] == 200
    assert wait_for(
        lambda: any(
            '<flotilla-alert kind="child_agent"' in line and "Finish the audit" in line
            for line in inbox(sdk, parent_sid)
        ),
        15,
        0.1,
    )
    assert starts(sdk, parent_sid) == ["new", "resume"]
