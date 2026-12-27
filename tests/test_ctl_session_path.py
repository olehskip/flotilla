"""Sessions can run flotilla (Rulings: A7 found at integration), with flotilla-mvp D29 still holding."""

import json
import os
import subprocess

from conftest import REPO, needs_screen
from ctl_fixtures import new, start

pytestmark = needs_screen


# a fixed PATH for serve: the outer shell's PATH may hold <repo>/bin and duplicates (a board session's does)
CLEAN_PATH = ["/usr/local/bin", "/usr/bin", "/bin"]


def uv_run_env(flotilla):
    """flotilla serve's env as `uv run` gives it (as tests/test_review_items.py D29), on a fixed clean PATH."""
    venv_bin = str(REPO / ".venv" / "bin")
    rest = [str(flotilla.bin), *CLEAN_PATH]
    return {"VIRTUAL_ENV": str(REPO / ".venv"), "UV_RUN_RECURSION_DEPTH": "1",
            "PATH": ":".join([venv_bin, *rest])}, venv_bin, rest


def session_names(board):
    sessions = board.get("sessions")
    if isinstance(sessions, dict):
        return sorted(sessions)
    return sorted(s.get("name") for s in sessions or [])


def test_session_runs_flotilla_board(ctl):
    """A7 ruling: with the env Claude got from a session started by flotilla new, `flotilla board` (found on the
    session's PATH) exits 0 and prints the board JSON of the same server, listing the session."""
    extra, _, _ = uv_run_env(ctl)
    start(ctl, **extra)
    n, fake = new(ctl)
    run = subprocess.run(["bash", "-c", "flotilla board"], env=fake["env"], cwd=fake["cwd"], capture_output=True,
                         text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert n in session_names(json.loads(run.stdout))


def test_session_path_has_repo_bin_first_and_d29_holds(ctl):
    """A7 ruling with flotilla-mvp D29: the session's PATH starts with <repo>/bin, has no <repo>/.venv/bin, keeps the rest
    of serve's PATH in order; no VIRTUAL_ENV or UV_RUN_RECURSION_DEPTH; FLOTILLA_HOME is serve's."""
    extra, venv_bin, rest = uv_run_env(ctl)
    start(ctl, **extra)
    _, fake = new(ctl)
    env = fake["env"]
    path = env["PATH"].split(":")
    assert path[0] == str(REPO / "bin"), path[:3]
    assert venv_bin not in path
    assert [p for p in path if p in rest] == rest
    assert sorted(k for k in env if k in ("VIRTUAL_ENV", "UV_RUN_RECURSION_DEPTH")) == []
    assert env.get("FLOTILLA_HOME") == str(ctl.home)
    assert os.path.realpath(REPO / "bin" / "flotilla") == os.path.realpath(REPO / ".venv" / "bin" / "flotilla")
