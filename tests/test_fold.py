"""flotilla.log.fold (D27): a property over session_new and session_state events.

session_state events of old logs carry at_shell and attached, which the fold no longer reads (sdk-only DR5)."""

from hypothesis import given
from hypothesis import strategies as st

from flotilla.log import fold

NAMES = ["a", "b", "c"]
opt_text = st.one_of(st.none(), st.text(alphabet="abcdef0123456789-/", min_size=1, max_size=12))

session_new = st.fixed_dictionaries({
    "type": st.just("session_new"),
    "name": st.sampled_from(NAMES),
    "agent": st.sampled_from(["claude", "codex"]),
    "screen": st.text(alphabet="abcxyz_-0123", min_size=1, max_size=10),
    "dir": st.text(alphabet="abc/", min_size=1, max_size=10).map(lambda s: "/" + s),
    "session_id": opt_text,
})
session_state = st.fixed_dictionaries({
    "type": st.just("session_state"),
    "name": st.sampled_from(NAMES),
    "running": st.booleans(),
    "at_shell": st.booleans(),
    "attached": st.booleans(),
    "status": st.sampled_from(["idle", "busy", "shell", "unknown"]),
    "session_id": opt_text,
    "cwd": opt_text,
})


def with_ts(events):
    for i, e in enumerate(events):
        e["ts"] = f"2026-11-15T01:{i // 60:02d}:{i % 60:02d}.000Z"
    return events


def expected_sessions(events):
    sessions = {}
    for e in events:
        n = e["name"]
        if e["type"] == "session_new":
            sessions[n] = {"agent": e["agent"], "screen": e["screen"], "started": e["ts"],
                           "running": False, "status": "unknown",
                           "session_id": e["session_id"], "dir": e["dir"]}
        elif n in sessions:
            s = sessions[n]
            for k in ("running", "status", "session_id"):
                s[k] = e[k]
            if e["cwd"] is not None:
                s["dir"] = e["cwd"]
    return sessions


@given(st.lists(st.one_of(session_new, session_state), max_size=25))
def test_fold_keeps_last_new_and_last_state_per_name(events):
    """D27: fold keeps agent/screen/started of the last session_new, the last session_state after it, dir rule."""
    events = with_ts(events)
    expected = expected_sessions(events)
    board = fold([dict(e) for e in events])
    assert set(board["sessions"]) == set(expected)
    for n, want in expected.items():
        got = board["sessions"][n]
        assert {k: got.get(k) for k in want} == want, n
        assert "at_shell" not in got and "attached" not in got, n
