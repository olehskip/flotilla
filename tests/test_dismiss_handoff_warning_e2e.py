"""Tests for specs/dismiss-handoff-warning.md, the route against a live serve with fake agents (D6 to D12).

They reuse the fixtures of tests/test_handoff_reason_e2e.py, tests/test_safe_clear.py and
tests/test_safe_clear_compact.py.
"""

import json
import uuid

from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, post, start, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import minutes_ago, seed_events, shift
from sdk_fixtures import sdk, wait_inbox
from test_handoff_reason_e2e import OK_HANDOFF, OK_MISSING, REASON, board_worker, listed, switches
from test_safe_clear import clear, conversations, folder_of, snapshot_paths, tree
from test_safe_clear_compact import HANDOFF, new_conversation, setup_compact

pytestmark = needs_screen

ABSENT = "<key absent>"  # a field the board does not have: fails a comparison, not a KeyError
DISMISS = "/api/sessions/worker/handoff-warning/dismiss"
UNKNOWN = (404, {"detail": "unknown session nope"})
NO_WARNING = (409, {"detail": "worker has no handoff warning to dismiss"})


def dismissed_events(f):
    return [strip_ts(e) for e in events_of(f, "session_compact_dismissed")]


def failed_compact(f):
    """worker whose Safe compact handoff failed: the clear is answered and the board shows compact missing."""
    w = setup_compact(f, "error", HANDOFF)
    assert clear(f, w.name, {"compact": True, "prompt": "Start clean"}) == OK_MISSING
    wait_inbox(f, new_conversation(w), 1)
    f.wait_session(w.name, {"compact": "missing"}, timeout=15)
    return w


def seed_failed_compact(f, compact="missing", reason=REASON, make_snapshot=True):
    """Seed worker (optionally after a cleared/failed snapshot) and start in-process serve."""
    t = minutes_ago(10)
    sid1, sid2, fid = str(uuid.uuid4()), str(uuid.uuid4()), uuid.uuid4().hex
    sdir = f.claude_home / "projects" / "x"
    events = [
        {"ts": t, "type": "session_new", "id": fid, "name": "worker", "agent": "claude",
         "screen": "flotilla_worker", "dir": str(f.tmp("w")), "session_id": sid1, "role": "worker"},
    ]
    t_clear = shift(t, 10)
    if compact is not None:
        ev = {"ts": t_clear, "type": "session_conversation", "name": "worker", "session_id": sid2,
              "previous": sid1, "reason": "clear", "snapshot": "v1", "restored_from": None, "compact": compact}
        if compact == "missing":
            ev["compact_reason"] = reason
        events.append(ev)
        if make_snapshot:
            snap = f.state / "snapshots" / fid / "v1-20261116-140500"
            snap.mkdir(parents=True, mode=0o700)
            (snap / f"{sid1}.jsonl").write_text('{"type": "user"}\n')
            meta = {"version": "v1", "ts": "2026-11-16T14:05:00Z", "name": "worker", "flotilla_id": fid,
                    "driver": "claude", "session_id": sid1, "restored_from": None, "project_dir": str(sdir),
                    "model": "sonnet", "effort": "high", "context_pct": None, "cost_usd": None,
                    "claude_version": None, "flotilla_commit": None, "reason": "clear", "files": 1}
            if compact == "missing":
                meta["handoff_reason"] = reason
            (snap / "meta.json").write_text(json.dumps(meta))
    seed_events(f, events)
    f.start_server()
    return fid, t, t_clear, (f.state / "snapshots" / fid / "v1-20261116-140500" if make_snapshot and compact is not None else None)


# ---- D6: the route logs one event and the board shows the dismissal

def test_d6_dismiss_logs_one_event_and_the_board_shows_it(inproc):
    """D6: POST dismiss with {} gives 200 {"ok": true}, appends one session_compact_dismissed with the worker's stable
    id, and the board then shows compact missing, the same reason and compact_dismissed true."""
    stable, _, _, _ = seed_failed_compact(inproc)

    assert post(inproc, DISMISS, {}) == (200, {"ok": True})

    assert dismissed_events(inproc) == [{"type": "session_compact_dismissed", "session": stable}]
    board = board_worker(inproc)
    assert board.get("compact_dismissed") is True, board
    assert (board["compact"], board.get("compact_reason", ABSENT)) == ("missing", REASON), board


# ---- D7: the snapshot, the conversation and the runner are left alone

def test_d7_dismiss_leaves_the_snapshot_the_conversation_and_the_runner_alone(inproc):
    """D7: after a dismiss the snapshot list is unchanged (v1 still handoff false with the reason), the v1 folder is
    byte for byte the same, session_id and running are unchanged, and no session_conversation is logged."""
    _, _, _, v1_dir = seed_failed_compact(inproc)
    list_before = listed(inproc, "worker")
    tree_before = tree(v1_dir)
    paths_before = snapshot_paths(inproc)
    board_before = board_worker(inproc)
    conversations_before = conversations(inproc)

    assert post(inproc, DISMISS, {})[0] == 200

    assert listed(inproc, "worker") == list_before
    assert (listed(inproc, "worker")["v1"]["handoff"], listed(inproc, "worker")["v1"].get("handoff_reason", ABSENT)) == (
        False, REASON)
    assert tree(v1_dir) == tree_before
    assert snapshot_paths(inproc) == paths_before
    board = board_worker(inproc)
    assert (board["session_id"], board["running"]) == (board_before["session_id"], board_before["running"])
    assert conversations(inproc) == conversations_before


# ---- D8: the dismissal survives a restart, and an earlier board time does not show it

def test_d8_the_dismissal_survives_a_restart_and_is_absent_before_it(inproc):
    """D8: after a restart of serve the board still shows compact_dismissed true."""
    seed_failed_compact(inproc)
    assert post(inproc, DISMISS, {})[0] == 200

    assert inproc.stop_server() == 0
    inproc.start_server()
    board = board_worker(inproc)

    assert board.get("compact_dismissed", ABSENT) is True, board


# ---- D9: an unknown session

def test_d9_dismiss_for_an_unknown_session_is_404(inproc):
    """D9: POST /api/sessions/nope/handoff-warning/dismiss gives 404 {"detail": "unknown session nope"}."""
    seed_failed_compact(inproc, compact=None)

    assert post(inproc, "/api/sessions/nope/handoff-warning/dismiss", {}) == UNKNOWN


# ---- D10: no warning to dismiss

def test_d10_no_compact_yet_is_409_and_logs_nothing(inproc):
    """D10: a session whose compact is null gives 409 with the worker's detail and logs no dismiss."""
    seed_failed_compact(inproc, compact=None)
    assert board_worker(inproc).get("compact") is None

    assert post(inproc, DISMISS, {}) == NO_WARNING
    assert dismissed_events(inproc) == []


def test_d10_a_good_handoff_is_409_and_logs_nothing(inproc):
    """D10: a session whose compact is 'handoff' gives 409 with the worker's detail and logs no dismiss."""
    seed_failed_compact(inproc, compact="handoff")

    assert post(inproc, DISMISS, {}) == NO_WARNING
    assert dismissed_events(inproc) == []


# ---- D11: a second dismiss

def test_d11_a_second_dismiss_is_409_and_logs_nothing(inproc):
    """D11: after a dismiss, a second dismiss gives the same 409 as D10 and logs no second event."""
    seed_failed_compact(inproc)
    assert post(inproc, DISMISS, {}) == (200, {"ok": True})

    assert post(inproc, DISMISS, {}) == NO_WARNING
    assert len(dismissed_events(inproc)) == 1


# ---- D12: a new failed compact shows the warning again and takes a new dismiss

def test_d12_a_second_failed_compact_shows_the_warning_again_and_takes_a_dismiss(sdk):
    """D12: after a dismiss, a second Safe compact whose handoff fails again gives compact_dismissed false on the
    board, and the route accepts a new dismiss with 200."""
    w = failed_compact(sdk)
    assert post(sdk, DISMISS, {}) == (200, {"ok": True})
    sdk.wait_session(w.name, {"compact_dismissed": True}, timeout=15)
    sdk.wait_session(w.name, {"running": True, "status": "idle"}, timeout=15)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"})[0] == 200
    assert wait_for(lambda: len(switches(sdk)) == 2, 15), switches(sdk)

    board = sdk.wait_session(w.name, {"compact": "missing", "compact_dismissed": False}, timeout=15)
    assert board.get("compact_reason", ABSENT) == REASON, board
    assert post(sdk, DISMISS, {}) == (200, {"ok": True})
    assert len(dismissed_events(sdk)) == 2
