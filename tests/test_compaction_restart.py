"""Exercise Safe Compact recovery with a detached SDK runner and an isolated serve."""

import pytest
from conftest import wait_for
from ctl_fixtures import events_of, start
from night_helpers import edge, no_default_edges
from sdk_fixtures import (
    call_tool,
    fdir,
    inbox,
    sdk_new,
    starts,
    tool_text,
    wait_inbox,
    wait_runner,
)
from sdk_fixtures import sdk as sdk  # noqa: PLC0414
from test_compaction_overhaul import DONE
from test_safe_clear import clear, folder_of, slow_exit
from test_safe_clear_compact import (
    HANDOFF,
    attempts,
    new_conversation,
    override,
    report_context,
    send,
    setup_compact,
)
from test_switch_recovery import _in_background, _kill_serve

from flotilla.lifecycle import snapshots


def test_restart_during_source_stop(sdk):
    """D5: Recover the original conversation and its queued input after a crash during stop."""
    w = setup_compact(sdk)
    before = w.session()
    slow_exit(sdk)
    thread, result = _in_background(lambda: clear(sdk, w.name, {"compact": True}))
    assert wait_for((fdir(sdk, w.s1) / "exiting").exists, 15), result
    send(sdk, w.name, "queued during stop")
    _kill_serve(sdk)
    thread.join(timeout=5)
    (sdk.out / "exit_delay").unlink()
    wanted = {
        k: before[k] for k in ("session_id", "driver", "model", "effort", "running")
    }
    expected = ["queued during stop"]
    for restart in range(2):
        if restart:
            sdk.stop_server()
        start(sdk)
        actual = sdk.wait_session(w.name, wanted)
        assert {k: actual[k] for k in wanted} == wanted
        send(sdk, w.name, f"after restart {restart}")
        expected.append(f"after restart {restart}")
        assert wait_inbox(sdk, w.s1, len(expected), timeout=20) == expected
        row = sdk.wait_session(w.name, {"status": "idle"})
        assert row["status"] == "idle" and not row.get("lifecycle_action")
        assert attempts(sdk) == []
        assert events_of(sdk, "session_compaction") == []


@pytest.mark.parametrize(
    "compact", [True, False], ids=["accepted-handoff", "no-opening"]
)
def test_restart_with_live_replacement(sdk, compact):
    """D6/D13: Keep an accepted replacement, or recover a usable plain clear without an opening."""
    w = setup_compact(sdk)
    gate = sdk.out / "pause_fresh_sdk"
    marker = sdk.out / "fresh_starting"
    gate.touch()
    thread, result = _in_background(lambda: clear(sdk, w.name, {"compact": compact}))
    try:
        replacement = wait_for(lambda: marker.exists() and marker.read_text(), 15)
        assert replacement and replacement != w.s1, result
        send(sdk, w.name, "during startup")
        _kill_serve(sdk)
        thread.join(timeout=5)
    finally:
        gate.unlink(missing_ok=True)

    assert wait_runner(sdk, replacement)
    if compact:
        [opening] = wait_inbox(sdk, replacement, 1)
        assert f"<flotilla-handoff>\n{HANDOFF}\n</flotilla-handoff>" in opening
        initial_processes = starts(sdk, replacement)
    else:
        assert inbox(sdk, replacement) == []

    start(sdk)
    assert wait_for(lambda: "during startup" in inbox(sdk, w.sid()), 20)
    recovered = w.sid()
    expected = ["during startup"]
    if compact:
        assert recovered == replacement
        expected.insert(0, opening)
    else:
        assert recovered in {w.s1, replacement}
    saved = folder_of(w, "v1") / "handoff.md"
    for restart in range(2):
        if restart:
            sdk.stop_server()
            start(sdk)
        send(sdk, w.name, f"after startup {restart}")
        expected.append(f"after startup {restart}")
        assert wait_inbox(sdk, recovered, len(expected)) == expected
        assert w.sid() == recovered
        events = events_of(sdk, "session_compaction")
        if compact:
            assert starts(sdk, recovered) == initial_processes
            first, *updates = events
            for event in events:
                assert (event["conversation"], event["index"]) == (recovered, -1)
                assert event["auto"] is False
            if updates:
                [update] = updates
                assert update["observed_ts"] == first["ts"]
                assert update["session"] == first["session"]
                assert update["pre_tokens"] == first["pre_tokens"]
                assert first["post_tokens"] is None
                assert isinstance(update["post_tokens"], int)
            [boundary] = sdk.get_json(f"/api/sessions/{w.name}/compactions")
            assert boundary["ts"] == first["ts"]
            assert boundary["trigger"] == "manual"
            assert boundary["auto"] is False
            assert boundary["pre_tokens"] == first["pre_tokens"]
            if updates:
                assert boundary["post_tokens"] == update["post_tokens"]
            packet = opening.split("<flotilla-state-packet>")[1].split(
                "</flotilla-state-packet>"
            )[0]
            assert saved.read_text().rstrip() == (
                f"{HANDOFF}\n\n<flotilla-state-packet>{packet}</flotilla-state-packet>"
            )
        else:
            assert events == []
            assert not saved.exists()


def test_open_peer_ask_overrides_finished_handoff(sdk):
    """D9: Continue on a verified open peer ask even when the automatic handoff says done."""
    w = setup_compact(sdk, text=DONE)
    no_default_edges(sdk)
    peer, sid = sdk_new(sdk, name="peer")
    edge(sdk, peer, w.name)
    question = "Which build should I ship?"
    error, reply = tool_text(
        call_tool(sdk, sid, "ask", {"to": w.name, "question": question})
    )
    assert not error, reply
    assert wait_for(
        lambda: any(question in message for message in inbox(sdk, w.s1)), 10
    )
    report_context(w, 100000)
    assert override(sdk, w.name, 100000)[0] == 200
    [opening] = wait_inbox(sdk, new_conversation(w), 1)
    assert DONE in opening
    assert (
        question
        in opening.split("<flotilla-state-packet>")[1].split(
            "</flotilla-state-packet>"
        )[0]
    )
    assert opening.endswith(snapshots.HANDOFF_CONTINUE)
