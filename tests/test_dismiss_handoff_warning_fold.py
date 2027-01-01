"""Tests for specs/dismiss-handoff-warning.md, the fold: compact_dismissed on a session (D1 to D5).

They reuse WORKER_NEW, REASON and switch() from tests/test_handoff_reason.py. The stable id of worker is the
session_new's ts and screen, as the spec's ID says.
"""

import pytest
from flotilla.log import fold
from test_handoff_reason import REASON, WORKER_NEW, switch

ID = "2026-11-23T10:00:00.000Z/flotilla_worker"
ABSENT = "<key absent>"  # a field the fold does not have: fails a comparison, not a KeyError

MISSING = switch("2026-11-23T10:01:00.000Z", "s2", "clear", snapshot="v1", compact="missing", compact_reason=REASON)
DISMISS = {"type": "session_compact_dismissed", "session": ID, "ts": "2026-11-23T10:02:00.000Z"}
MISSING2 = switch("2026-11-23T10:03:00.000Z", "s3", "clear", snapshot="v2", compact="missing", compact_reason=REASON)


def sessions(events):
    return fold([dict(e) for e in events])["sessions"]


def worker(events):
    return sessions(events)["worker"]


# ---- D1: a new session is not dismissed

def test_d1_a_new_session_starts_not_dismissed():
    """D1: fold([WORKER_NEW])['sessions']['worker']['compact_dismissed'] is False."""
    assert worker([WORKER_NEW]).get("compact_dismissed", ABSENT) is False


# ---- D2: dismissing changes only the flag

def test_d2_dismissing_keeps_the_missing_outcome_and_its_reason():
    """D2: after a dismiss, worker keeps compact 'missing' and its compact_reason, and compact_dismissed is True."""
    s = worker([WORKER_NEW, MISSING, DISMISS])

    assert (s.get("compact"), s.get("compact_reason", ABSENT), s.get("compact_dismissed", ABSENT)) == (
        "missing", REASON, True), s


# ---- D3: the next session_conversation shows the warning again

LATER = [
    pytest.param(MISSING2, id="a second failed clear"),
    pytest.param(switch("2026-11-23T10:03:00.000Z", "s3", "clear", snapshot="v2", compact="handoff"),
                 id="a clear with a good handoff"),
    pytest.param(switch("2026-11-23T10:03:00.000Z", "s3", "clear", snapshot="v2"), id="a plain clear"),
    pytest.param(switch("2026-11-23T10:03:00.000Z", "s3", "restore", snapshot="v2", restored_from="v1"),
                 id="a restore"),
    pytest.param(switch("2026-11-23T10:03:00.000Z", "s2", "rollback", compact="missing", compact_reason=REASON),
                 id="a rollback"),
]


@pytest.mark.parametrize("later", LATER)
def test_d3_a_later_session_conversation_clears_the_dismissal(later):
    """D3: after a dismiss, any later session_conversation (failed clear, good clear, plain clear, restore,
    rollback) gives compact_dismissed False."""
    s = worker([WORKER_NEW, MISSING, DISMISS, later])

    assert s.get("compact_dismissed", ABSENT) is False, s


# ---- D4: a dismiss for no session changes nothing

def test_d4_a_dismiss_naming_no_session_folds_and_changes_nothing():
    """D4: a session_compact_dismissed whose session matches no session folds without error and leaves worker as it was."""
    stray = {"type": "session_compact_dismissed", "session": "nope/flotilla_x", "ts": "2026-11-23T10:02:00.000Z"}

    all_sessions = sessions([WORKER_NEW, MISSING, stray])
    s = all_sessions["worker"]

    assert set(all_sessions) == {"worker"}, all_sessions
    assert (s.get("compact"), s.get("compact_reason", ABSENT), s.get("compact_dismissed", ABSENT)) == (
        "missing", REASON, False), s


# ---- D5: a rename keeps the dismissal (the event names the session by its stable id)

def test_d5_a_rename_after_a_dismiss_keeps_it():
    """D5: session_rename of worker to w2 after a dismiss gives w2 with compact_dismissed True."""
    rename = {"type": "session_rename", "old": "worker", "new": "w2", "ts": "2026-11-23T10:04:00.000Z"}

    all_sessions = sessions([WORKER_NEW, MISSING, DISMISS, rename])

    assert "w2" in all_sessions, all_sessions
    assert all_sessions["w2"].get("compact_dismissed", ABSENT) is True, all_sessions["w2"]
