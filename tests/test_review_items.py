"""Items added after review: clean session env (D29), bad --dir (D30), flotilla up (D31), incremental transcripts (D32)."""

import json
import os
import socket
import subprocess
import time
from datetime import datetime, timezone

from conftest import REPO, listening_addresses, needs_screen, wait_for, quiet

pytestmark = needs_screen


def now_ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def sha1(text):
    import hashlib
    return hashlib.sha1(text.encode()).hexdigest()


# ---- D29

# a fixed PATH for serve: the outer shell's PATH may hold <repo>/bin and duplicates (a board session's does)
CLEAN_PATH = ["/usr/local/bin", "/usr/bin", "/bin"]


def uv_run_env(flotilla):
    """The env of flotilla serve as `uv run` gives it: VIRTUAL_ENV, UV_RUN_RECURSION_DEPTH, <repo>/.venv/bin first,
    then the fakes and a fixed clean PATH (not the outer shell's)."""
    venv_bin = str(REPO / ".venv" / "bin")
    rest = [str(flotilla.bin), *CLEAN_PATH]
    extra = {"VIRTUAL_ENV": str(REPO / ".venv"), "UV_RUN_RECURSION_DEPTH": "1",
             "PATH": ":".join([venv_bin] + rest)}
    return extra, venv_bin, rest


def start_under_uv_run(flotilla):
    extra, venv_bin, rest = uv_run_env(flotilla)
    flotilla.start_server(**extra)
    n = flotilla.name()
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    return flotilla.wait_fake(f"flotilla_{n}")["env"], venv_bin, rest


def test_session_env_has_no_uv_variables(flotilla):
    """D29: with flotilla serve under uv run, the agent's env has no VIRTUAL_ENV and no UV_RUN_RECURSION_DEPTH."""
    env, _, _ = start_under_uv_run(flotilla)
    assert sorted(k for k in env if k in ("VIRTUAL_ENV", "UV_RUN_RECURSION_DEPTH")) == []


def test_session_path_drops_venv_bin_and_keeps_order(flotilla):
    """D29: the agent's PATH has no <repo>/.venv/bin, and the rest of PATH keeps its order."""
    env, venv_bin, rest = start_under_uv_run(flotilla)
    path = env["PATH"].split(":")
    assert venv_bin not in path
    assert [p for p in path if p in rest] == rest


# ---- D30

def test_new_with_uncreatable_dir_refused(flotilla):
    """D30: flotilla new --dir /proc/nope... is refused with the OS error, exit 2; serve keeps running; no event."""
    flotilla.start_server()
    n = flotilla.name()
    bad = f"/proc/nope{flotilla.token}"
    try:
        os.mkdir(bad)
    except OSError as e:
        reasons = {e.strerror, str(e)}
    else:
        os.rmdir(bad)
        raise AssertionError(f"{bad} could be created")
    r = flotilla.cli("new", n, "--dir", bad)
    assert r.returncode == 2, (r.stdout, r.stderr)
    prefix = f"refused: cannot create {bad}: "
    msg = r.stderr.strip()
    assert msg.startswith(prefix) and msg[len(prefix):] in reasons, msg
    quiet(5)
    assert flotilla.server.poll() is None
    assert flotilla.http("/api/board")[0] == 200
    assert [e for e in flotilla.events() if e.get("name") == n] == []
    assert flotilla.live_runners() == {}


# ---- D31 (flotilla up)

def flotilla_up(flotilla, timeout=120, **env):
    start = time.monotonic()
    r = flotilla.cli("up", env=flotilla.env(**env), timeout=timeout)
    return r, time.monotonic() - start


def test_up_starts_server_and_prints_board_line(flotilla):
    """D31 / D2: flotilla up starts detached flotilla serve, writes state/serve.pid, answers on socket, prints line."""
    r, _ = flotilla_up(flotilla)
    port = flotilla.port
    lines = {f"started flotilla serve; board on http://127.0.0.1:{port}, from your machine: "
             f"ssh -L {port}:127.0.0.1:{port} {h}" for h in {socket.gethostname(), socket.gethostname().split(".")[0]}}
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() in lines, r.stdout
    assert (flotilla.state / "serve.pid").exists()
    assert flotilla.sock.exists()


def test_up_keeps_serve_output_in_serve_log(flotilla):
    """D31 / D2: flotilla up keeps flotilla serve's output in state/serve.log."""
    r, _ = flotilla_up(flotilla)
    assert r.returncode == 0, r.stderr
    assert (flotilla.state / "serve.log").exists()


def test_up_refused_when_flotilla_serve_already_runs(flotilla):
    """Interface (flotilla up): a second flotilla up while serve runs is refused, exit 2."""
    r, _ = flotilla_up(flotilla)
    assert r.returncode == 0, r.stderr
    r2 = flotilla.cli("up")
    assert (r2.returncode, r2.stderr.strip()) == (2, "refused: flotilla serve already runs")


def test_up_reports_server_that_did_not_start(flotilla):
    """D31 with flaky-tests D4: with the port taken, serve exits and flotilla up says the server did not start and
    points at serve.log, exit 1, well before FLOTILLA_UP_SECONDS (30 s by default) runs out."""
    with socket.socket() as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", flotilla.port))
        blocker.listen()
        r, took = flotilla_up(flotilla)
    assert (r.returncode, r.stderr.strip()) == (
        1, f"flotilla serve did not start; see {flotilla.home}/state/serve.log"), r.stdout
    assert took < 25
    log = flotilla.state / "serve.log"
    assert log.exists() and log.read_text().strip() != ""


def test_flotilla_bind_sets_http_address(flotilla):
    """D31: FLOTILLA_BIND sets the address the HTTP server listens on."""
    flotilla.start_server(FLOTILLA_BIND="127.0.0.2")
    assert listening_addresses(flotilla.port, flotilla.server.pid) == ["0200007F"]


def test_flotilla_bind_defaults_to_loopback(flotilla):
    """D31: without FLOTILLA_BIND the HTTP server listens on 127.0.0.1."""
    flotilla.start_server()
    assert listening_addresses(flotilla.port, flotilla.server.pid) == ["0100007F"]


# ---- D32

def append_load(flotilla, session_id, content, ts):
    record = {"type": "attachment", "timestamp": ts, "attachment": {"type": "instructions",
              "files": [{"path": str(flotilla.harness), "type": "User", "content": content}]}}
    with open(flotilla.claude_home / "projects" / "x" / f"{session_id}.jsonl", "a") as fh:
        fh.write(json.dumps(record) + "\n")


def started_current(flotilla):
    flotilla.start_server()
    n = flotilla.name()
    assert flotilla.cli("new", n).returncode == 0
    fake = flotilla.wait_fake(f"flotilla_{n}")
    s = flotilla.wait_session(n, {"harness": {"state": "current", "behind": 0, "since": None,
                                          "loaded": fake["loaded_ts"]}})
    assert s["harness"]["state"] == "current"
    quiet(5)
    return n, fake


def test_load_appended_after_polls_changes_harness_state(flotilla):
    """D32: a later load with a new sha appended to the transcript is seen: stale with unlogged sha, then current."""
    n, fake = started_current(flotilla)
    ts2 = now_ts()
    append_load(flotilla, fake["session_id"], "rules v2", ts2)
    want = {"state": "stale", "behind": None, "since": None, "loaded": ts2}
    assert flotilla.wait_session(n, {"harness": want})["harness"] == want
    flotilla.harness.write_text("rules v2\n")
    want = {"state": "current", "behind": 0, "since": None, "loaded": ts2}
    assert flotilla.wait_session(n, {"harness": want})["harness"] == want


def test_record_split_across_polls_is_read_whole(flotilla):
    """D32: a record whose line is written in two parts, a poll apart, still counts as one load."""
    n, fake = started_current(flotilla)
    flotilla.harness.write_text("rules v2\n")
    flotilla.wait_board(lambda b: b["sessions"][n]["harness"]["state"] == "stale")
    ts2 = now_ts()
    record = json.dumps({"type": "attachment", "timestamp": ts2, "attachment": {"type": "instructions",
                         "files": [{"path": str(flotilla.harness), "type": "User", "content": "rules v2"}]}}) + "\n"
    path = flotilla.claude_home / "projects" / "x" / f"{fake['session_id']}.jsonl"
    half = len(record) // 2
    with open(path, "a") as fh:
        fh.write(record[:half])
    quiet(10)
    with open(path, "a") as fh:
        fh.write(record[half:])
    want = {"state": "current", "behind": 0, "since": None, "loaded": ts2}
    assert flotilla.wait_session(n, {"harness": want})["harness"] == want
