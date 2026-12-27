"""specs/stale-code-commit.md D4-D6: the fold of serve_revision and runner_revision code commits, unknown cases,
removal, and replay. Pure fold tests: no server, no git."""

import ast
import asyncio
import subprocess
from pathlib import Path

import pytest

from flotilla.infra import deploy
from flotilla import log
from flotilla.log import EventLog

A, B, C, D, E = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)
MISSING = object()
LOG_PY = Path(log.__file__)


def ts(i: int) -> str:
    return f"2026-11-25T10:00:{i:02d}.000Z"


def session_events(kind: str = "sdk") -> list[dict]:
    """A running session with id s, named w."""
    return [
        {"type": "session_new", "kind": kind, "agent": "claude", "driver": "claude", "id": "s",
         "name": "w", "screen": "flotilla_w", "dir": "/work/w", "session_id": "sid-s", "ts": ts(1)},
        {"type": "session_state", "name": "w", "running": True, "status": "idle",
         "session_id": "sid-s", "cwd": "/work/w", "ts": ts(2)},
    ]


def serve_event(commit, code=MISSING, i=3) -> dict:
    event = {"type": "serve_revision", "commit": commit, "ts": ts(i)}
    if code is not MISSING:
        event["code_commit"] = code
    return event


def runner_event(commit, code=MISSING, i=4, session="s") -> dict:
    event = {"type": "runner_revision", "session": session, "commit": commit, "ts": ts(i)}
    if code is not MISSING:
        event["code_commit"] = code
    return event


def fold_board(events: list[dict]) -> dict:
    board = log.empty_board()
    for event in events:
        log.apply(board, event)
    return board


def code_of(board: dict, name: str = "w") -> dict:
    return log.flotilla_code(board, board["sessions"][name])


def coded(state, runner, serve, runner_code, serve_code) -> dict:
    return {"state": state, "runner_commit": runner, "serve_commit": serve,
            "runner_code_commit": runner_code, "serve_code_commit": serve_code}


# ---- D4: the fold of the two code commits


@pytest.mark.parametrize(
    "serve_ev, runner_ev, expected",
    [
        # row 1: same runner code, serve code A on both sides
        (serve_event(C, A), runner_event(B, A), coded("current", B, C, A, A)),
        # row 2: runner code D, serve code A (a page-only or docs change made the runner ahead)
        (serve_event(C, A), runner_event(B, D), coded("stale", B, C, D, A)),
        # row 3: old events with no code_commit field fold as null, and the full commits differ
        (serve_event(C), runner_event(B), coded("stale", B, C, None, None)),
        # row 4: the runner's code commit is None, so the full commits B and C are compared
        (serve_event(C, A), runner_event(B, None), coded("stale", B, C, None, A)),
        # both commits C, both code commits None: current, as today
        (serve_event(C, None), runner_event(C, None), coded("current", C, C, None, None)),
        # runner commit None (connected, reported none), serve C with code A: stale, as today
        (serve_event(C, A), runner_event(None, None), coded("stale", None, C, None, A)),
    ],
    ids=["row1-current", "row2-runner-code-ahead", "row3-old-events", "row4-runner-code-none",
         "both-commits-same-codes-none", "runner-commit-none"],
)
def test_d4_flotilla_code_compares_the_code_commits_when_both_are_known(serve_ev, runner_ev, expected):
    """D4: flotilla_code compares serve_revision and runner_revision code commits when both are known, otherwise the full commits, and returns the five keys."""
    events = [*session_events(), serve_ev, runner_ev]
    assert code_of(fold_board(events)) == expected


# ---- D5: unknown cases keep the code commits as folded; removal leaves no key


def test_d5_runner_starting_gives_unknown_with_runner_code_none():
    """D5: after runner_starting for s, the state is unknown, runner_code_commit is None, and the serve code commit is kept."""
    events = [*session_events(), serve_event(C, A), runner_event(B, A),
              {"type": "runner_starting", "session": "s", "ts": ts(5)}]
    assert code_of(fold_board(events)) == {
        "state": "unknown", "runner_commit": None, "serve_commit": C,
        "runner_code_commit": None, "serve_code_commit": A,
    }


def test_d5_stopped_session_gives_unknown_and_keeps_the_serve_code():
    """D5: a stopped session gives unknown; the serve commit and serve code commit are kept as folded."""
    events = [*session_events(), serve_event(C, A), runner_event(B, A),
              {"type": "session_state", "name": "w", "running": False, "status": "unknown",
               "session_id": "sid-s", "cwd": "/work/w", "ts": ts(6)}]
    got = code_of(fold_board(events))
    assert got["state"] == "unknown", got
    assert (got["serve_commit"], got["serve_code_commit"]) == (C, A), got


def test_d5_screen_session_gives_unknown_and_keeps_the_serve_code():
    """D5: a screen session gives unknown; the serve commit and serve code commit are kept as folded."""
    events = [*session_events(kind="screen"), serve_event(C, A), runner_event(B, A)]
    got = code_of(fold_board(events))
    assert got["state"] == "unknown", got
    assert (got["serve_commit"], got["serve_code_commit"]) == (C, A), got


def test_d5_no_serve_revision_gives_unknown_and_keeps_the_runner_code():
    """D5: with no serve_revision commit the state is unknown; the runner code commit is kept as folded and the serve code is None."""
    events = [*session_events(), runner_event(B, A)]
    assert code_of(fold_board(events)) == {
        "state": "unknown", "runner_commit": B, "serve_commit": None,
        "runner_code_commit": A, "serve_code_commit": None,
    }


def test_d5_removed_session_leaves_no_key_in_either_revision_map():
    """D5: a session removed by the fold (session_forget) leaves no key in runner_revisions or runner_code_revisions; empty_board has serve_code_revision None and runner_code_revisions {}."""
    empty = log.empty_board()
    assert empty["serve_code_revision"] is None
    assert empty["runner_code_revisions"] == {}
    events = [*session_events(), serve_event(C, A), runner_event(B, A),
              {"type": "session_forget", "name": "w", "ts": ts(7)}]
    board = fold_board(events)
    assert "s" not in board["runner_revisions"]
    assert "s" not in board["runner_code_revisions"]


# ---- D6: replay, and no git in the fold


ROW1_EVENTS = [*session_events(), serve_event(C, A, i=3), runner_event(B, A, i=4)]
ROW1 = coded("current", B, C, A, A)


def test_d6_live_fold_and_fresh_replay_give_the_same_flotilla_code(tmp_path):
    """D6: the D4 row-1 events give the same flotilla_code from the live board, from snapshot(), and from a fresh EventLog over the same db."""
    db = tmp_path / "flotilla.db"
    live = EventLog(db)
    for event in ROW1_EVENTS:
        live.append(dict(event))
    assert code_of(live.board) == ROW1
    assert code_of(live.snapshot()[0]) == ROW1
    fresh = EventLog(db)
    assert code_of(fresh.board) == ROW1


def test_d6_fold_and_replay_run_no_git(tmp_path, monkeypatch):
    """D6: no git runs during the fold or the replay; any git or subprocess call fails the test."""

    def no_git(real):
        """Wrap a process starter so that a git command fails the test; other commands run as before."""

        def guarded(*args, **kwargs):
            argv = args[0] if args else kwargs.get("args", [])
            first = argv[0] if isinstance(argv, (list, tuple)) and argv else argv
            if str(first).rsplit("/", 1)[-1] == "git":
                raise AssertionError(f"git ran during the fold or replay: {args!r}")
            return real(*args, **kwargs)

        return guarded

    def git_forbidden(*args, **kwargs):
        raise AssertionError(f"deploy.git ran during the fold or replay: {args!r}")

    monkeypatch.setattr(deploy, "git", git_forbidden)
    monkeypatch.setattr(subprocess, "run", no_git(subprocess.run))
    monkeypatch.setattr(subprocess, "Popen", no_git(subprocess.Popen))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_git(asyncio.create_subprocess_exec))
    db = tmp_path / "flotilla.db"
    live = EventLog(db)
    for event in ROW1_EVENTS:
        live.append(dict(event))
    assert code_of(fold_board(ROW1_EVENTS)) == ROW1
    assert code_of(EventLog(db).board) == ROW1


def test_d6_log_module_imports_neither_deploy_nor_subprocess():
    """D6: flotilla/log.py does not import deploy or subprocess."""
    tree = ast.parse(LOG_PY.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module)
            imported.update(alias.name for alias in node.names)
    assert "subprocess" not in imported, sorted(imported)
    assert not [name for name in imported if "deploy" in name.split(".")], sorted(imported)
