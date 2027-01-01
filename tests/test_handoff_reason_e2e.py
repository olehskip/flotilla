"""Tests for specs/handoff-reason.md, end to end: the reason of a failed handoff on the session_conversation event, on the
board, in the serve log and in the snapshot list (D12-D19), and the CLI and automatic callers (D25).

They reuse the fixtures of tests/test_safe_clear_compact.py and tests/test_compact_handoff.py.
"""

from datetime import UTC, datetime

from conftest import FAILING_START_SECONDS, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post
from sdk_fixtures import sdk, wait_inbox
from test_safe_clear import LONG, RESUMED, clear, restore
from test_safe_clear_compact import (
    HANDOFF,
    board_limit,
    new_conversation,
    report_context,
    setup_compact,
)

pytestmark = needs_screen

REASON = "the agent reported an error: handoff failed"
ABSENT = "<key absent>"  # a field the board or list does not have: fails a comparison, not a KeyError
LOG_LINE = f"Compact handoff unavailable for worker: {REASON}"
OK_MISSING = (200, {"ok": True, "message": "cleared worker; saved v1; handoff unavailable", "snapshot": "v1"})
OK_PLAIN = (200, {"ok": True, "message": "cleared worker; saved v1", "snapshot": "v1"})
OK_HANDOFF = (200, {"ok": True, "message": "compacted worker; saved v1", "snapshot": "v1"})


def switches(f, reason="clear"):
    """The session_conversation events of one reason, oldest first."""
    return [e for e in events_of(f, "session_conversation") if e.get("reason") == reason]


def board_worker(f):
    return f.get_json("/api/board")["sessions"]["worker"]


def listed(f, name):
    """The snapshot list of a session, keyed by version."""
    return {item["version"]: item for item in f.get_json(f"/api/sessions/{name}/snapshots")}


def test_d12_the_failed_handoff_is_on_the_event_the_board_and_the_log(sdk):
    """D12: a failed handoff gives the reply unchanged, a compact_reason on the clear event and the board, and a log line."""
    w = setup_compact(sdk, "error", HANDOFF)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == OK_MISSING
    wait_inbox(sdk, new_conversation(w), 1)

    assert sdk.wait_session(w.name, {"compact": "missing"}, timeout=15).get("compact_reason", ABSENT) == REASON
    event = switches(sdk)[-1]
    assert (event["compact"], event.get("compact_reason", ABSENT)) == ("missing", REASON), event
    assert (board_worker(sdk)["compact"], board_worker(sdk).get("compact_reason", ABSENT)) == ("missing", REASON)
    assert wait_for(lambda: LOG_LINE in sdk.server_log.read_text(errors="replace"), 10), LOG_LINE

    item = listed(sdk, w.name)["v1"]
    assert (item["handoff"], item.get("handoff_reason", ABSENT)) == (False, REASON), item

    new_name = sdk.name()
    assert post(sdk, f"/api/sessions/{w.name}/rename", {"name": new_name})[0] == 200
    item = listed(sdk, new_name)["v1"]
    assert (item["handoff"], item.get("handoff_reason", ABSENT)) == (False, REASON), item


def test_d13_a_timed_out_handoff_gives_the_timeout_reason_on_the_board(sdk):
    """D13: a handoff that times out gives compact_reason 'no handoff within 4s' on the board."""
    w = setup_compact(sdk, "hold", FLOTILLA_HANDOFF_SECONDS="4")

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}, timeout=40) == OK_MISSING

    assert sdk.wait_session(w.name, {"compact": "missing"}, timeout=15).get("compact_reason", ABSENT) == "no handoff within 4s"


def test_d14_an_empty_answer_gives_the_empty_reason_on_the_board(sdk):
    """D14: a whitespace-only handoff gives compact_reason "the agent's answer was empty" on the board."""
    w = setup_compact(sdk, "success", " \t ")

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == OK_MISSING

    assert sdk.wait_session(w.name, {"compact": "missing"}, timeout=15).get("compact_reason", ABSENT) == "the agent's answer was empty"


def test_d15_a_successful_handoff_has_no_reason(sdk):
    """D15: a good handoff gives compact handoff on the event with no compact_reason key, and null on the board."""
    w = setup_compact(sdk)

    assert clear(sdk, w.name, {"compact": True}) == OK_HANDOFF
    wait_inbox(sdk, new_conversation(w), 1)

    event = switches(sdk)[-1]
    assert event["compact"] == "handoff" and "compact_reason" not in event, event
    board = sdk.wait_session(w.name, {"compact": "handoff"}, timeout=15)
    assert board.get("compact_reason", ABSENT) is None

    assert clear(sdk, w.name, {}) == (200, {"ok": True, "message": "cleared worker; saved v2", "snapshot": "v2"})
    new_conversation(w)
    assert restore(sdk, w.name, "v1")[0] == 200

    items = listed(sdk, w.name)
    assert (items["v1"]["handoff"], items["v1"].get("handoff_reason", ABSENT)) == (True, None), items["v1"]
    assert items["v2"].get("handoff_reason", ABSENT) is None, items["v2"]
    restored = [item for version, item in items.items() if version not in ("v1", "v2")]
    assert all(item.get("handoff_reason", ABSENT) is None for item in restored), restored


def test_d16_a_plain_clear_has_neither_field(sdk):
    """D16: a Safe compact without handoff logs no compact or compact_reason, and the board shows null for both."""
    w = setup_compact(sdk)

    assert clear(sdk, w.name, {}) == OK_PLAIN
    new_conversation(w)

    event = switches(sdk)[-1]
    assert "compact" not in event and "compact_reason" not in event, event
    board = sdk.wait_session(w.name, {"running": True}, timeout=15)
    assert (board.get("compact", ABSENT), board.get("compact_reason", ABSENT)) == (None, None)



def test_d18_a_rollback_after_a_missing_handoff_keeps_its_reason(sdk):
    """D18: a Safe compact whose switch fails rolls back; the rollback event copies the reason of the missing outcome."""
    w = setup_compact(sdk, "error", HANDOFF, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == OK_MISSING
    wait_inbox(sdk, new_conversation(w), 1)
    sdk.wait_session(w.name, {"compact": "missing"}, timeout=15)
    (sdk.out / "fail_fresh_sdk").touch()

    status, body = clear(sdk, w.name, {"compact": True})

    assert status == 500 and body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    rollback = switches(sdk, "rollback")[-1]
    assert (rollback["compact"], rollback.get("compact_reason", ABSENT)) == ("missing", REASON), rollback
    assert sdk.wait_session(w.name, {"compact": "missing"}, timeout=15).get("compact_reason", ABSENT) == REASON


def test_d18_a_rollback_after_a_good_handoff_has_no_reason(sdk):
    """D18: when the current conversation's handoff was good, the rollback event has no compact_reason."""
    w = setup_compact(sdk, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    assert clear(sdk, w.name, {"compact": True}) == OK_HANDOFF
    wait_inbox(sdk, new_conversation(w), 1)
    sdk.wait_session(w.name, {"compact": "handoff"}, timeout=15)
    (sdk.out / "fail_fresh_sdk").touch()

    status, body = clear(sdk, w.name, {"compact": True})

    assert status == 500 and body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    rollback = switches(sdk, "rollback")[-1]
    assert "compact_reason" not in rollback, rollback


def test_d25_the_cli_compact_records_the_reason_too(sdk):
    """D25: flotilla clear --compact with a failed handoff records the same compact_reason."""
    w = setup_compact(sdk, "error", HANDOFF)

    reply = cli(sdk, "clear", w.name, "--yes", "--compact", timeout=LONG)

    assert reply.returncode == 0, reply.stderr
    wait_inbox(sdk, new_conversation(w), 1)
    assert sdk.wait_session(w.name, {"compact": "missing"}, timeout=15).get("compact_reason", ABSENT) == REASON
    assert switches(sdk)[-1].get("compact_reason", ABSENT) == REASON


def test_d25_the_automatic_compact_records_the_reason_too(sdk):
    """D25: an automatic compact whose handoff fails records the same compact_reason."""
    w = setup_compact(sdk, "error", HANDOFF)
    report_context(w, 43210)
    assert board_limit(sdk, 1)[0] == 200

    assert sdk.wait_session(w.name, {"compact": "missing"}, timeout=30).get("compact_reason", ABSENT) == REASON
    assert switches(sdk)[-1].get("compact_reason", ABSENT) == REASON
