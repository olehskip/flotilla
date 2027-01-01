"""Exercise replacing the runner and replaying its revision on a private board."""

import json
import shlex
import shutil
import socket
import struct
import sys
import threading
import time

import pytest
from acp_fake import acp_requests, acp_sid_of, acp_starts
from codex_fake import chat as codex_chat, codex_id, requests as codex_requests
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, held_turn, post, start, strip_ts
from mcp_fixtures import peer_block
from night_helpers import edge, no_default_edges
from sdk_fixtures import (
    RunnerConn,
    call_tool,
    controls,
    fake_argv,
    fake_op,
    inbox,
    runner_sock,
    sdk,
    sdk_new,
    start_sdk_session,
    tool_text,
)
from test_background_tool import proxied
from test_claude_image_chat import (
    get_chat,
    paused_runner_delivery,
    received_images,
    upload_png,
)
from test_codex_driver import board
from test_r3_images import png
from test_r4_serve import Live, value
from test_safe_clear import in_background, make_w1
from test_safe_clear_agy import agy, make_agy_session
from test_starred import cards_by_name
from test_subagent_direct import A, send_states, serve_session, start_task

pytestmark = needs_screen
FIRST = "1" * 40
SECOND = "2" * 40


def reload_api(flotilla, name, body=None):
    """Ask the board to reload a session."""
    return post(flotilla, f"/api/sessions/{name}/reload", body, timeout=60)


def reload_ok(name):
    """Return the existing successful reload response."""
    return 200, {
        "message": f"reloaded {name}: the new harness loads with its next prompt"
    }


def screen_pid(flotilla, name):
    """Return the current detached runner PID for name (kept under historic name for sibling imports)."""
    pid = flotilla.runner_pid(name)
    assert pid is not None, f"no live runner for {name}; live={flotilla.live_runners()}"
    return pid


def runner_pid(flotilla, sid, sock_path=None):
    """Return the PID of the process answering on the conversation socket."""
    target = sock_path or runner_sock(flotilla, sid)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(target))
        credentials = connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
    pid, _, _ = struct.unpack("3i", credentials)
    return pid


def send(flotilla, name, text):
    """Queue a user send through the board."""
    return post(flotilla, f"/api/sessions/{name}/send", {"text": text})


def chat_text(flotilla, name):
    """Return the main user and assistant messages in board chat."""
    return [
        (item["kind"], item["text"])
        for item in get_chat(flotilla, name)["items"]
        if item["kind"] in ("user", "assistant")
    ]


def wait_chat(flotilla, name, expected):
    """Wait until the entire chat matches the expected turns."""
    assert wait_for(lambda: chat_text(flotilla, name) == expected, 15, 0.15), chat_text(
        flotilla, name
    )


def peer_call(flotilla, sid, name, args):
    """Return the error bit and decoded body of one board MCP call."""
    error, text = tool_text(call_tool(flotilla, sid, name, args))
    return error, text if error else json.loads(text)


def settle_edge(flotilla, a, b):
    """Add a graph pair and wait until both sessions have finished its graph-alert turn."""
    edge(flotilla, a, b)
    for recipient, other in ((a, b), (b, a)):
        needle = f"You can now message {other}"
        assert wait_for(
            lambda r=recipient, n=needle: any(
                kind == "assistant" and n in text
                for kind, text in chat_text(flotilla, r)
            ),
            15,
            0.1,
        ), chat_text(flotilla, recipient)
        assert (
            flotilla.wait_session(recipient, {"status": "idle"}, timeout=15)["status"]
            == "idle"
        )


def workers(flotilla):
    """Start a worker and its permitted peer on a private graph."""
    start(flotilla)
    no_default_edges(flotilla)
    name, sid = sdk_new(flotilla, name="worker")
    peer, peer_sid = sdk_new(flotilla, name="peer")
    settle_edge(flotilla, name, peer)
    return name, sid, peer, peer_sid


def pause_screen_launch(flotilla, name):
    """Intercept the next runner launch for `name` via tests/launch_gate/sitecustomize.py."""
    gate = flotilla.out / f"launch-gate-{name}"
    started = flotilla.out / f"launch-paused-{name}"
    started.unlink(missing_ok=True)
    gate.write_text("hold")
    return gate, started


def wait_launch_paused(paused, thread, result):
    """Wait for the reload launch gate, failing fast if reload exited early."""
    assert wait_for(lambda: paused.exists() or not thread.is_alive(), 20, 0.05), (
        f"Reload never launched a replacement screen (alive={thread.is_alive()}, result={result})"
    )
    assert paused.exists(), (
        f"Reload ended before launching a replacement screen: {result}"
    )


def release_screen_launch(gate, command):
    """Publish a launch result without an empty-file race for the waiting serve gate."""
    temporary = gate.with_suffix(".next")
    temporary.write_text(command)
    temporary.replace(gate)


@pytest.mark.parametrize("entry", ["http", "cli"])
def test_reload_replaces_claude_runner_and_preserves_chat(sdk, entry):
    """D1: Both entry points replace the screen and runner while resuming A and retaining chat."""
    name, sid = start_sdk_session(sdk, name="worker")
    old_screen, old_runner = screen_pid(sdk, name), runner_pid(sdk, sid)
    assert send(sdk, name, "before reload") == (200, {"id": "u1", "state": "queued"})
    first = [("user", "before reload"), ("assistant", "ack: before reload")]
    wait_chat(sdk, name, first)
    assert sdk.wait_session(name, {"status": "idle"})["status"] == "idle"

    if entry == "http":
        assert reload_api(sdk, name) == reload_ok(name)
    else:
        result = cli(sdk, "reload", name, "--yes", timeout=60)
        assert (result.returncode, result.stdout.strip()) == (
            0,
            reload_ok(name)[1]["message"],
        )

    assert screen_pid(sdk, name) != old_screen
    assert runner_pid(sdk, sid) != old_runner
    assert (
        sdk.board()["sessions"][name]["session_id"],
        get_chat(sdk, name)["session_id"],
    ) == (sid, sid)
    assert chat_text(sdk, name) == first
    assert sdk.get_json(f"/api/sessions/{name}/snapshots") == []
    assert events_of(sdk, "session_conversation") == []


def test_reload_resumes_same_native_antigravity_conversation(agy):
    """D1: Antigravity reload replaces the runner and resumes the original ACP session."""
    f, _ = agy
    name, sid, _, acp_id = make_agy_session(f, "worker")
    old = (screen_pid(f, name), runner_pid(f, sid))
    assert reload_api(f, name) == reload_ok(name)
    assert all(
        actual != before
        for actual, before in zip((screen_pid(f, name), runner_pid(f, sid)), old)
    )
    assert f.board()["sessions"][name]["session_id"] == sid
    assert acp_sid_of(f, sid) == acp_id
    assert acp_starts(f, sid) == ["new", "resume"]
    assert [
        req["params"]["sessionId"] for req in acp_requests(f, acp_id, "session/resume")
    ] == [acp_id]
    assert events_of(f, "session_conversation") == []


def test_reload_resumes_same_native_codex_thread(board):
    """D1: Codex reload replaces the runner and resumes the exact native thread."""
    name, sid = sdk_new(board, "--driver", "codex", name="worker")
    old = (screen_pid(board, name), runner_pid(board, sid))
    native = codex_id(board, sid)
    send(board, name, "before reload")
    first = [("user", "before reload"), ("assistant", "ack: before reload")]
    assert wait_for(lambda: codex_chat(board, name) == first, 10, 0.15)
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    assert reload_api(board, name) == reload_ok(name)
    assert all(
        actual != before
        for actual, before in zip(
            (screen_pid(board, name), runner_pid(board, sid)), old
        )
    )
    assert board.board()["sessions"][name]["session_id"] == sid
    assert codex_id(board, sid) == native
    assert [
        req["params"]["threadId"]
        for req in codex_requests(board, "thread/resume", native)
    ] == [native]
    assert len(codex_requests(board, "thread/start")) == 1
    assert codex_chat(board, name) == first


def test_reload_preserves_settings_and_identity_but_rebuilds_prompt(sdk):
    """D2, D4: Reload preserves board identity, settings and instructions after a graph change."""
    w = make_w1(sdk, name="worker")
    before = w.session()
    assert (
        post(sdk, "/api/notes", {"session": w.name, "text": "Keep this note"})[0] == 200
    )
    assert post(sdk, f"/api/sessions/{w.name}/flags", {"flags": ["review"]}) == (
        200,
        {"flags": ["review"]},
    )
    assert (
        post(sdk, f"/api/sessions/{w.name}/summary", {"text": "Owns the parser"})[0]
        == 200
    )
    original = value(fake_argv(sdk, w.s1), "--append-system-prompt")
    peer, _ = sdk_new(sdk, name="peer")
    settle_edge(sdk, w.name, peer)
    stable = {
        key: w.session()[key]
        for key in (
            "id",
            "dir",
            "role",
            "notes",
            "workspaces",
            "flags",
            "summary",
            "draft",
        )
    }
    old = runner_pid(sdk, w.s1)

    assert reload_api(sdk, w.name) == reload_ok(w.name)
    assert runner_pid(sdk, w.s1) != old
    after = w.session()
    assert {key: after[key] for key in stable} == stable
    assert (after["model"], after["effort"]) == (before["model"], before["effort"])
    args = fake_argv(sdk, w.s1)
    assert [value(args, "--resume"), value(args, "--add-dir")] == [
        w.s1,
        w.add_dir,
    ]
    assert original and value(args, "--append-system-prompt") == original


def test_confirmed_busy_reload_interrupts_before_replacing_runner(sdk):
    """D3: Only a confirmed busy reload interrupts the original turn."""
    name, sid = start_sdk_session(sdk, name="worker")
    old = runner_pid(sdk, sid)
    held_turn(sdk, name, "keep this turn open")
    assert reload_api(sdk, name) == (
        409,
        {"detail": "worker is busy; confirm to interrupt its turn"},
    )
    assert (runner_pid(sdk, sid), controls(sdk, sid, "interrupt")) == (old, [])
    assert reload_api(sdk, name, {"interrupt": True}) == reload_ok(name)
    assert runner_pid(sdk, sid) != old
    assert [event["subtype"] for event in controls(sdk, sid, "interrupt")] == [
        "interrupt"
    ]
    assert sdk.board()["sessions"][name]["session_id"] == sid


def test_reload_refuses_when_input_wins_the_stop_race(sdk):
    """D3: An input accepted after the idle check blocks unconfirmed runner replacement."""
    name, sid = start_sdk_session(sdk, name="worker")
    old_screen, old_runner = screen_pid(sdk, name), runner_pid(sdk, sid)
    won = threading.Event()
    replies = []

    def intercept(proxy, request):
        """Put work on the idle runner just before the lifecycle operation arrives."""
        if (
            request["op"] not in ("subscribe", "status", "set_auto_background")
            and not won.is_set()
        ):
            client = RunnerConn(proxy.real)
            try:
                replies.append(
                    client.request(
                        {"op": "send", "id": "race", "text": "Terminal work [hold]"}
                    )
                )
            finally:
                client.close()
                won.set()

    (proxy,) = proxied(sdk, [sid], before=intercept)
    try:
        result = reload_api(sdk, name)
        assert won.is_set() and [reply["ok"] for reply in replies] == [True], (
            proxy.requests
        )
        assert result == (
            409,
            {"detail": "worker is busy; confirm to interrupt its turn"},
        )
        assert sdk.wait_session(name, {"status": "busy"})["status"] == "busy"
        assert controls(sdk, sid, "interrupt") == []
        assert runner_pid(sdk, sid, proxy.real) == old_runner
        assert screen_pid(sdk, name) == old_screen
    finally:
        proxy.close()


def test_reload_forwards_a_held_subagent_send_via_same_board_session(sdk):
    """D2/D3: A send queued for a missing subagent goes through the replacement runner."""
    n, sid, connection = serve_session(sdk)
    try:
        start_task(sdk, sid, connection, A)
        result, body = post(
            sdk, f"/api/sessions/{n}/subagents/{A}/send", {"text": "check parser"}
        )
        assert (result, body["state"]) == (200, "queued"), body
        old = runner_pid(sdk, sid)
        gate, paused = pause_screen_launch(sdk, n)
        thread, response = in_background(lambda: reload_api(sdk, n))
        try:
            wait_launch_paused(paused, thread, response)
            assert inbox(sdk, sid) == []
            assert send_states(sdk, body["id"]) == []
        finally:
            release_screen_launch(gate, "start")
            thread.join(60)
        assert response["r"] == reload_ok(n)
        assert runner_pid(sdk, sid) != old
        assert wait_for(
            lambda: send_states(sdk, body["id"]) == ["forwarded", "sent"], 10, 0.15
        )
        assert inbox(sdk, sid) == [
            f'<flotilla-forward to="{A}">check parser</flotilla-forward>'
        ]
    finally:
        connection.close()


def queued_states(flotilla, name):
    """Return user queue IDs with their delivery states."""
    return [
        (item["id"], item["state"])
        for item in flotilla.get_json(f"/api/sessions/{name}/queue")
    ]


def peer_events(flotilla, name, ids):
    """Return the logged messages for a known set of IDs."""
    return [
        (
            event["id"],
            event["from"],
            event["kind"],
            event["text"],
            event["re"],
            event["delivery"],
        )
        for event in events_of(flotilla, "message")
        if event.get("id") in ids and event["to"] == name
    ]


def test_reload_holds_messages_through_the_physical_gap(sdk):
    """D4–D6: Queue user sends, images and ordered peer messages while the old screen is absent."""
    name, sid, peer, peer_sid = workers(sdk)
    assert peer_call(sdk, sid, "ask", {"to": peer, "question": "Which parser?"}) == (
        False,
        {"id": "m1", "delivery": "peer"},
    )
    picture = png()
    status, upload = upload_png(sdk, name, picture)
    assert status == 200, upload
    gate, paused = pause_screen_launch(sdk, name)
    thread, result = in_background(lambda: reload_api(sdk, name))
    try:
        wait_launch_paused(paused, thread, result)
        gap = sdk.wait_session(name, {"running": False}, timeout=10)
        assert (gap["running"], gap["reloading"], gap["session_id"]) == (
            False,
            True,
            sid,
        )
        assert [event["step"] for event in events_of(sdk, "reload")] == ["started"]
        assert send(sdk, name, "first user send") == (
            200,
            {"id": "u1", "state": "queued"},
        )
        assert send(sdk, name, f"second user send\n[image: {upload['path']}]") == (
            200,
            {"id": "u2", "state": "queued"},
        )
        assert peer_call(
            sdk, peer_sid, "answer", {"id": "m1", "text": "Use the public parser"}
        ) == (False, {"id": "m2", "delivery": "queued"})
        assert peer_call(
            sdk, peer_sid, "tell", {"to": name, "text": "Review after linting", "require_ack": True}
        ) == (False, {"id": "m3", "delivery": "queued"})
        assert queued_states(sdk, name) == [("u1", "queued"), ("u2", "queued")]
        assert peer_events(sdk, name, {"m2", "m3"}) == [
            ("m2", peer, "answer", "Use the public parser", "m1", "peer"),
        ]
        [pending] = [row for row in sdk.get_json("/api/messages") if row["id"] == "m2"]
        assert (pending["delivered_ts"], pending["state"]) == (None, "closed")
        assert [
            (event["id"], event["session"], event["from"], event["re"])
            for event in events_of(sdk, "peer_queued")
        ] == [("m2", gap["id"], peer, "m1"), ("m3", gap["id"], peer, None)]
    finally:
        release_screen_launch(gate, "start")
        thread.join(60)
    assert result["r"] == reload_ok(name)
    assert [event["step"] for event in events_of(sdk, "reload")] == ["started", "ok"]
    assert wait_for(
        lambda: queued_states(sdk, name) == [("u1", "sent"), ("u2", "sent")], 15, 0.15
    )
    expected = [
        ("m2", peer, "answer", "Use the public parser", "m1", "peer"),
        ("m3", peer, "info", "Review after linting", None, "peer"),
    ]
    assert wait_for(lambda: peer_events(sdk, name, {"m2", "m3"}) == expected, 15, 0.15)
    assert wait_for(
        lambda: received_images(sdk, sid) == [("image/png", picture)], 10, 0.15
    )
    quiet(2)
    messages = chat_text(sdk, name)
    assert [
        text.strip()
        for kind, text in messages
        if kind == "user" and "user send" in text
    ] == ["first user send", "second user send"]
    assert peer_events(sdk, name, {"m2", "m3"}) == expected
    receipt = [event for event in events_of(sdk, "peer_delivery_receipt") if event["id"] == "m2"]
    assert [event["session"] for event in receipt] == [gap["id"]]
    assert [
        event["text"]
        for event in events_of(sdk, "alert")
        if f"{name} stopped" in event["text"]
        or f"{name} is running again" in event["text"]
    ] == []


def test_failed_launch_keeps_accepted_messages_for_resume_after_serve_restart(sdk):
    """D7: A replacement that cannot launch leaves A stopped and keeps its ordered sends durably."""
    name, sid, peer, peer_sid = workers(sdk)
    original = screen_pid(sdk, name)
    gate, paused = pause_screen_launch(sdk, name)
    thread, result = in_background(lambda: reload_api(sdk, name))
    try:
        wait_launch_paused(paused, thread, result)
        assert sdk.wait_session(name, {"running": False})["running"] is False
        assert send(sdk, name, "keep this user send") == (
            200,
            {"id": "u1", "state": "queued"},
        )
        assert peer_call(
            sdk, peer_sid, "tell", {"to": name, "text": "keep this peer send", "require_ack": True}
        ) == (False, {"id": "m1", "delivery": "queued"})
    finally:
        release_screen_launch(gate, "fail")
        thread.join(60)
    status, body = result["r"]
    assert status == 500, body
    assert [event["step"] for event in events_of(sdk, "reload")] == [
        "started",
        "failed",
    ]
    reason = events_of(sdk, "reload")[-1]["reason"]
    assert reason and reason in body["detail"], body
    assert sdk.runner_pid(name) is None
    assert sdk.wait_session(name, {"running": False})["session_id"] == sid

    sdk.stop_server()
    start(sdk)
    release_screen_launch(gate, "start")
    resumed = cli(sdk, "resume", name, timeout=60)
    assert resumed.returncode == 0, resumed.stderr
    assert screen_pid(sdk, name) != original
    assert sdk.wait_session(name, {"running": True})["session_id"] == sid
    expected = [("m1", peer, "info", "keep this peer send", None, "peer")]
    assert wait_for(lambda: peer_events(sdk, name, {"m1"}) == expected, 15, 0.15)
    assert wait_for(lambda: queued_states(sdk, name) == [("u1", "sent")], 15, 0.15)
    accepted = [
        "keep this user send",
        peer_block(peer, "info", "m1", "keep this peer send", reply_required=True),
    ]
    assert sorted(item for item in inbox(sdk, sid) if item in accepted) == sorted(
        accepted
    )


def test_reload_refuses_unreachable_old_runner_without_replacing_it(sdk):
    """D7: An unreachable old runner fails reload without a replacement or new conversation."""
    name, sid = start_sdk_session(sdk, name="worker")
    old = (screen_pid(sdk, name), runner_pid(sdk, sid))
    with paused_runner_delivery(sdk, sid):
        status, body = reload_api(sdk, name)
        assert status == 500, body
        assert sdk.runner_pid(name) == old[0]
        assert [event["step"] for event in events_of(sdk, "reload")] == [
            "started",
            "failed",
        ]
    assert runner_pid(sdk, sid) == old[1]
    assert sdk.board()["sessions"][name]["session_id"] == sid



@pytest.mark.parametrize(
    "board", [{"FLOTILLA_START_SECONDS": "8", "FLOTILLA_RESTART_SECONDS": "5"}],
    indirect=True,
)
def test_reload_cleans_up_replacement_stalled_before_readiness(board):
    """D7: A replacement stuck starting MCP leaves A stopped and allows a later Resume."""
    name, sid = sdk_new(board, "--driver", "codex", name="worker")
    native = codex_id(board, sid)
    hold = board.out / "codex" / "hold-mcp"
    hold.touch()
    try:
        status, body = reload_api(board, name)
        assert status == 500, body
        assert [req["params"]["threadId"] for req in codex_requests(board, "thread/resume", native)] == [
            native
        ]
        started, failed = events_of(board, "reload")
        assert (started["step"], failed["step"]) == ("started", "failed")
        assert failed["reason"] and failed["reason"] in body["detail"], body
        assert board.runner_pid(name) is None
        assert not runner_sock(board, sid).exists()
        session = board.board()["sessions"][name]
        assert (session["running"], session["session_id"]) == (False, sid)
        assert events_of(board, "session_conversation") == []
    finally:
        hold.unlink(missing_ok=True)

    result = cli(board, "resume", name, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    session = board.wait_session(name, {"running": True, "session_id": sid})
    assert (session["running"], session["session_id"], codex_id(board, sid)) == (True, sid, native)


def test_reload_keeps_live_subscription_on_the_same_conversation(sdk):
    """D2: An open board stream receives live events from the replacement runner."""
    name, sid = start_sdk_session(sdk, name="worker")
    live = Live(sdk, name)
    old = runner_pid(sdk, sid)

    def saw_delta(text):
        return any(
            event.get("type") == "delta" and event.get("text") == text
            for event in live.data()
        )

    try:
        assert live.resp.status == 200
        # Let the initial subscription attach before the fake emits its rapid stream burst.
        time.sleep(1)
        assert send(sdk, name, "original live turn [hold]") == (
            200,
            {"id": "u1", "state": "queued"},
        )
        assert wait_for(lambda: saw_delta("original live turn [hold]"), 15, 0.1), (
            live.data()
        )
        assert fake_op(sdk, sid, {"op": "release"}) == {"ok": True}
        assert sdk.wait_session(name, {"status": "idle"})["status"] == "idle"
        assert reload_api(sdk, name) == reload_ok(name)
        assert runner_pid(sdk, sid) != old
        assert send(sdk, name, "replacement live turn [hold]") == (
            200,
            {"id": "u2", "state": "queued"},
        )
        assert wait_for(lambda: saw_delta("replacement live turn [hold]"), 15, 0.1), (
            live.data()
        )
        assert fake_op(sdk, sid, {"op": "release"}) == {"ok": True}
    finally:
        live.close()


def restart_on(flotilla, head_file, head: str, **env):
    """Change the checkout revision and restart serve with the requested environment."""
    head_file.write_text(head)
    flotilla.stop_server()
    start(flotilla, **env)


def install_revision_git(flotilla, revision):
    """Provide each isolated process a controlled Git checkout revision."""
    git = shutil.which("git")
    head = flotilla.out / "checkout-head"
    head.write_text(revision)
    script = flotilla.bin / "git"
    script.write_text(f"""#!/bin/sh
case " $* " in
  *" rev-parse "*HEAD*)
    if [ ! -s {shlex.quote(str(head))} ]; then exit 128; fi
    cat {shlex.quote(str(head))}
    printf '\\n'
    ;;
  *) exec {shlex.quote(git)} "$@" ;;
esac
""")
    script.chmod(0o755)
    return head


def code(state, runner, serve):
    """Form the public flotilla code payload; the fake commits have no code commit (D12), so both are null."""
    return {
        "state": state,
        "runner_commit": runner,
        "serve_commit": serve,
        "runner_code_commit": None,
        "serve_code_commit": None,
    }


def board_code(flotilla, name, expected):
    """Wait until the board emits the expected revision information."""
    return flotilla.wait_session(name, {"flotilla_code": expected}, timeout=6).get(
        "flotilla_code"
    )


def projection_codes(flotilla, name, peer_sid):
    """Return revision payloads from the live board, overview, CLI and sender's peers."""
    card = cards_by_name(flotilla.get_json("/api/starred"))[name]
    error, peers = peer_call(flotilla, peer_sid, "peers", {})
    assert error is False, peers
    result = cli(flotilla, "board")
    assert result.returncode == 0, result.stderr
    sessions = json.loads(result.stdout)["sessions"]
    cli_row = (
        sessions[name]
        if isinstance(sessions, dict)
        else next(row for row in sessions if row["name"] == name)
    )
    return [
        flotilla.board()["sessions"][name]["flotilla_code"],
        card["flotilla_code"],
        cli_row["flotilla_code"],
        {peer["name"]: peer for peer in peers}[name]["flotilla_code"],
    ]


def test_revision_mismatch_across_serve_restart_and_reload_replays(sdk):
    """D8/D9/D11: Board, cards and peers agree before deploy, after serve restart and after reload."""
    head = install_revision_git(sdk, FIRST)
    name, sid, _, peer_sid = workers(sdk)
    current = code("current", FIRST, FIRST)
    assert board_code(sdk, name, current) == current
    assert projection_codes(sdk, name, peer_sid) == [current] * 4
    before = events_of(sdk, "runner_revision")[-1]["ts"]
    fid = sdk.board()["sessions"][name]["id"]

    head.write_text(SECOND)
    assert projection_codes(sdk, name, peer_sid) == [current] * 4
    sdk.stop_server()
    start(sdk)
    stale = code("stale", FIRST, SECOND)
    assert board_code(sdk, name, stale) == stale
    assert projection_codes(sdk, name, peer_sid) == [stale] * 4
    assert "stale flotilla" in sdk.board()["sessions"][name]["attention"]
    assert (
        "stale flotilla"
        in cards_by_name(sdk.get_json("/api/starred"))[name]["attention"]
    )
    during = events_of(sdk, "serve_revision")[-1]["ts"]

    assert reload_api(sdk, name) == reload_ok(name)
    reloaded = code("current", SECOND, SECOND)
    assert board_code(sdk, name, reloaded) == reloaded
    assert projection_codes(sdk, name, peer_sid) == [reloaded] * 4
    revisions = [
        strip_ts(event)
        for event in events_of(sdk, "runner_revision")
        if event["session"] == fid
    ]
    assert revisions == [
        {"type": "runner_revision", "session": fid, "commit": FIRST, "code_commit": None},
        {"type": "runner_revision", "session": fid, "commit": SECOND, "code_commit": None},
    ]
    assert sdk.board()["sessions"][name]["session_id"] == sid
    assert post(sdk, f"/api/sessions/{name}/rename", {"name": "renamed"})[0] == 200
    assert board_code(sdk, "renamed", reloaded) == reloaded


def test_missing_runner_revision_is_stale_until_reload(sdk):
    """D10: A running session whose runner never reported a revision is stale once serve has one (runner_commit None); Reload makes it current. With no serve revision it stays unknown."""
    head = install_revision_git(sdk, "")
    name, sid = start_sdk_session(sdk, name="worker")
    assert board_code(sdk, name, code("unknown", None, None)) == code(
        "unknown", None, None
    )
    restart_on(sdk, head, FIRST)
    assert board_code(sdk, name, code("stale", None, FIRST)) == code(
        "stale", None, FIRST
    )
    assert reload_api(sdk, name) == reload_ok(name)
    known = code("current", FIRST, FIRST)
    assert board_code(sdk, name, known) == known
    assert post(sdk, f"/api/sessions/{name}/stop", timeout=60)[0] == 200
    row = sdk.wait_session(name, {"running": False})
    assert row["flotilla_code"]["state"] == "unknown"
    assert row["flotilla_code"]["serve_commit"] == FIRST
    assert row["session_id"] == sid


def test_stopped_session_without_runner_revision_stays_unknown(sdk):
    """D10: A stopped session whose runner never reported a revision stays unknown (runner_commit None) even once serve has a revision."""
    head = install_revision_git(sdk, "")
    name, sid = start_sdk_session(sdk, name="worker")
    assert board_code(sdk, name, code("unknown", None, None)) == code(
        "unknown", None, None
    )
    assert post(sdk, f"/api/sessions/{name}/stop", timeout=60)[0] == 200
    row = sdk.wait_session(name, {"running": False})
    assert row["session_id"] == sid
    restart_on(sdk, head, FIRST)
    assert board_code(sdk, name, code("unknown", None, FIRST)) == code(
        "unknown", None, FIRST
    )


SLOW_START = 2.5


def slow_claude_start(flotilla, seconds=SLOW_START):
    """Make every fake claude take `seconds` to start, as on a loaded host, so a runner is absent or silent for a while."""
    script = flotilla.bin / "claude"
    head, rest = script.read_text().split("\n", 1)
    script.write_text(f"{head}\nimport time as _slow_t; _slow_t.sleep({seconds})\n{rest}")


def pid_running(pid):
    """True while the process exists and is not a zombie."""
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def board_reading(flotilla, name, old_pid=None):
    """One board poll of the session: running, the revision code, whether it shows stale flotilla, and whether the old runner lives."""
    row = flotilla.board()["sessions"].get(name) or {}
    now = row.get("flotilla_code") or {}
    return {
        "at": time.monotonic(),
        "running": row.get("running"),
        "state": now.get("state"),
        "runner": now.get("runner_commit"),
        "serve": now.get("serve_commit"),
        "stale": "stale flotilla" in (row.get("attention") or ""),
        "old_alive": pid_running(old_pid) if old_pid else None,
    }


def poll_while_acting(flotilla, name, action, done, old_pid=None, timeout=40):
    """Run action in a thread, poll the board every 0.1 s until done(reading) holds or the timeout ends; return (readings, action result)."""
    outcome = {}

    def run():
        try:
            outcome["result"] = action()
        except Exception as error:
            outcome["error"] = error

    worker = threading.Thread(target=run)
    worker.start()
    readings = []
    end = time.monotonic() + timeout
    while True:
        readings.append(board_reading(flotilla, name, old_pid))
        if done(readings[-1]) or time.monotonic() >= end:
            break
        time.sleep(0.1)
    worker.join(60)
    assert "error" not in outcome, outcome.get("error")
    return readings, outcome.get("result")


def test_new_session_with_slow_runner_is_never_stale_before_it_connects(sdk):
    """S1 (behaviour.md Stale flotilla: a session whose runner is still starting, new included, is not stale; api.md runner_starting): a new session whose agent starts slowly is never stale, and is current once its runner reports."""
    install_revision_git(sdk, FIRST)
    start(sdk)
    slow_claude_start(sdk)
    readings, result = poll_while_acting(
        sdk,
        "worker",
        lambda: sdk_new(sdk, name="worker"),
        lambda r: r["state"] == "current" and r["runner"] == FIRST,
    )
    assert readings[-1]["state"] == "current" and readings[-1]["runner"] == FIRST, (
        readings[-3:]
    )
    starting = [r for r in readings if r["state"] != "current"]
    assert len(starting) >= 3, readings
    assert not [r for r in readings if r["stale"] or r["state"] == "stale"], readings
    assert result is not None
    assert sdk.board()["sessions"]["worker"]["flotilla_code"] == code(
        "current", FIRST, FIRST
    )


def test_replacement_runner_is_never_stale_until_it_reports(sdk):
    """D12 / S2 (behaviour.md Stale flotilla: a session whose runner is still starting (Resume, Reload, Safe compact) is not stale; api.md runner_starting drops the recorded revision): once the old runner from an older commit has stopped, the session is not stale until the replacement reports, then it is current."""
    head = install_revision_git(sdk, FIRST)
    start(sdk)
    sessions = [(op, *sdk_new(sdk, name=f"worker-{op}")) for op in ("resume", "reload", "compact")]
    current = code("current", FIRST, FIRST)
    for _, name, _ in sessions:
        assert board_code(sdk, name, current) == current
    restart_on(sdk, head, SECOND)
    stale = code("stale", FIRST, SECOND)
    for _, name, _ in sessions:
        assert board_code(sdk, name, stale) == stale
    slow_claude_start(sdk)
    for op, name, sid in sessions:
        old_pid = runner_pid(sdk, sid)
        if op == "resume":
            assert post(sdk, f"/api/sessions/{name}/stop", timeout=60)[0] == 200
            assert sdk.wait_session(name, {"running": False})
            assert wait_for(lambda: not pid_running(old_pid), 20, 0.1)
        action = {
            "resume": lambda: post(sdk, f"/api/sessions/{name}/resume", timeout=90),
            "reload": lambda: reload_api(sdk, name),
            "compact": lambda: post(sdk, f"/api/sessions/{name}/clear", {}, timeout=90),
        }[op]
        readings, result = poll_while_acting(
            sdk,
            name,
            action,
            lambda r: r["state"] == "current" and r["runner"] == SECOND and r["serve"] == SECOND,
            old_pid=old_pid,
        )
        assert result[0] == 200, result
        assert readings[-1]["state"] == "current" and readings[-1]["runner"] == SECOND, (
            readings[-3:]
        )
        window = [r for r in readings if r["old_alive"] is False and r["state"] != "current"]
        assert len(window) >= 3, readings
        assert not [r for r in window if r["stale"] or r["state"] == "stale"], window
        assert board_code(sdk, name, code("current", SECOND, SECOND)) == code(
            "current", SECOND, SECOND
        )


def test_runner_reporting_no_commit_is_recorded_null_and_stale_over_restarts(sdk):
    """S3 (api.md runner_revision: a null commit is a runner that connected and reported none; behaviour.md Stale flotilla: connected and reports none counts as stale): the runner's null revision is recorded once, and the session stays stale through repeated serve restarts once serve has a commit."""
    head = install_revision_git(sdk, "")
    name, sid = start_sdk_session(sdk, name="worker")
    fid = sdk.board()["sessions"][name]["id"]
    unknown = code("unknown", None, None)
    assert board_code(sdk, name, unknown) == unknown

    def null_revisions():
        return [
            strip_ts(event)
            for event in events_of(sdk, "runner_revision")
            if event["session"] == fid
        ]

    recorded = {"type": "runner_revision", "session": fid, "commit": None, "code_commit": None}
    assert wait_for(lambda: null_revisions() == [recorded], 15, 0.2), null_revisions()
    head.write_text(SECOND)
    for restart in range(3):
        sdk.stop_server()
        start(sdk)
        stale = code("stale", None, SECOND)
        assert board_code(sdk, name, stale) == stale, restart
        assert "stale flotilla" in sdk.board()["sessions"][name]["attention"], restart
        assert null_revisions() == [recorded], restart
    assert sdk.board()["sessions"][name]["session_id"] == sid
