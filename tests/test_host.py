"""Unit and Hypothesis property tests for flotilla.infra.host detached setsid supervisor (specs/drop-screen-and-docker.md D1)."""

from __future__ import annotations

import builtins
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from conftest import wait_for
from hypothesis import given
from hypothesis import strategies as st

from flotilla.infra import host
from flotilla.server import Config

FAKE_PID = 2_147_000_123


def _spawn_sleeper(seconds: float = 60.0, *, ignore_sigterm: bool = False) -> subprocess.Popen:
    code = (
        "import signal, sys, time; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_sigterm else "")
        + "print('ready', flush=True); "
        + f"time.sleep({seconds})"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stdout.readline().strip() == "ready"
    return proc


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


# ---- D1: PID file read/write/unlink


def test_d1_write_and_read_pid_file_json_legacy_and_malformed(tmp_path):
    """D1: write_pid_file writes 0600 JSON atomically; read_pid_file reads JSON & legacy int and rejects invalid files."""
    pid_path = tmp_path / "state" / "serve.pid"
    host.write_pid_file(pid_path, 4242, start=987654, cmd="serve")

    assert pid_path.is_file()
    assert stat.S_IMODE(pid_path.stat().st_mode) == 0o600
    payload = json.loads(pid_path.read_text())
    assert payload["pid"] == 4242
    assert payload["start"] == 987654
    assert payload["cmd"] == "serve"
    assert host.read_pid_file(pid_path) == (4242, 987654)

    runner_pid_file = tmp_path / "state" / "run" / "sid-1.pid"
    host.write_pid_file(runner_pid_file, 5555, start=111222, cmd="runner", session_id="sid-1")
    assert stat.S_IMODE(runner_pid_file.stat().st_mode) == 0o600
    r_payload = json.loads(runner_pid_file.read_text())
    assert (r_payload["pid"], r_payload["start"], r_payload["cmd"], r_payload["session_id"]) == (
        5555,
        111222,
        "runner",
        "sid-1",
    )
    assert host.read_pid_file(runner_pid_file) == (5555, 111222)

    # Legacy plain integer file
    legacy = tmp_path / "legacy.pid"
    legacy.write_text("12345\n")
    assert host.read_pid_file(legacy) == (12345, None)

    # Missing, empty, non-positive, or malformed files -> None
    assert host.read_pid_file(tmp_path / "missing.pid") is None
    for idx, bad in enumerate(
        ("", "   \n", "0\n", "-7\n", "not-a-pid\n", "{bad json", '{"pid": "123"}', '{"pid": 0}', '{"pid": true}', "[]")
    ):
        p = tmp_path / f"bad-{idx}.pid"
        p.write_text(bad)
        assert host.read_pid_file(p) is None, repr(bad)


def test_d1_unlink_pid_file_respects_expected_pid(tmp_path):
    """D1: unlink_pid_file removes path only when expected_pid matches the recorded PID (or is None)."""
    path = tmp_path / "runner.pid"
    host.write_pid_file(path, 12345, start=100, cmd="runner")

    # Wrong expected_pid leaves replacement PID file intact
    host.unlink_pid_file(path, expected_pid=99999)
    assert path.exists()

    # Matching expected_pid removes it
    host.unlink_pid_file(path, expected_pid=12345)
    assert not path.exists()

    # Calling on a missing file does not raise
    host.unlink_pid_file(path, expected_pid=12345)
    host.unlink_pid_file(path)

    # expected_pid=None removes unconditionally
    host.write_pid_file(path, 7777, start=200, cmd="serve")
    host.unlink_pid_file(path)
    assert not path.exists()


# ---- D1: proc_start_ticks, proc_cmdline, live_pid


def test_d1_proc_start_ticks_live_missing_and_zombie():
    """D1: proc_start_ticks returns /proc/<pid>/stat field 22 for live non-zombie PIDs and None for dead/zombie PIDs."""
    me = os.getpid()
    expected = int(Path(f"/proc/{me}/stat").read_text().rsplit(")", 1)[1].split()[22 - 3])
    assert host.proc_start_ticks(me) == expected
    assert host.proc_start_ticks(999_999_999) is None

    # Short-lived child not yet reaped -> zombie ('Z') -> must return None
    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert wait_for(
            lambda: Path(f"/proc/{child.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z",
            5.0,
            0.01,
        )
        assert host.proc_start_ticks(child.pid) is None
    finally:
        child.wait(timeout=5)
    assert host.proc_start_ticks(child.pid) is None


def test_d1_live_pid_verifies_alive_start_and_tokens(tmp_path):
    """D1: live_pid returns pid iff alive, non-zombie, start ticks match, and all required cmdline tokens match."""
    proc = _spawn_sleeper(60.0)
    try:
        start = host.proc_start_ticks(proc.pid)
        assert isinstance(start, int) and start > 0
        cmdline = host.proc_cmdline(proc.pid)
        assert "-c" in cmdline

        pid_file = tmp_path / "proc.pid"
        host.write_pid_file(pid_file, proc.pid, start=start, cmd="test")
        assert host.live_pid(pid_file) == proc.pid
        assert host.live_pid(pid_file, tokens=("-c",)) == proc.pid

        # Mismatched required token -> None
        assert host.live_pid(pid_file, tokens=("flotilla", "serve")) is None

        # Simulated PID reuse (wrong start ticks) -> None
        host.write_pid_file(pid_file, proc.pid, start=start + 1, cmd="test")
        assert host.live_pid(pid_file) is None

        # Legacy integer PID file (start=None) with matching token -> pid
        legacy = tmp_path / "legacy.pid"
        legacy.write_text(f"{proc.pid}\n")
        assert host.live_pid(legacy, tokens=("-c",)) == proc.pid
        assert host.live_pid(legacy, tokens=("flotilla", "serve")) is None
    finally:
        _reap(proc)

    # Dead PID -> None
    host.write_pid_file(pid_file, proc.pid, start=start, cmd="test")
    assert host.live_pid(pid_file) is None


# ---- D1: spawn_detached & terminate_pid


def test_d1_spawn_detached_creates_setsid_log_and_pid_file(tmp_path):
    """D1: spawn_detached runs with start_new_session=True, appends stdout+stderr to 0600 log, writes 0600 pid_path."""
    work = tmp_path / "work"
    work.mkdir()
    log_path = tmp_path / "state" / "run" / "s1.log"
    pid_path = tmp_path / "state" / "run" / "s1.pid"
    script = (
        "import os, sys, time; "
        "print('stdout-hello:' + os.getcwd(), flush=True); "
        "print('stderr-hello', file=sys.stderr, flush=True); "
        "time.sleep(30)"
    )
    proc = host.spawn_detached(
        [sys.executable, "-c", script],
        cwd=work,
        env={**os.environ, "DETACHED_MARKER": "yes"},
        log_path=log_path,
        pid_path=pid_path,
        cmd="runner",
        session_id="s1",
    )
    try:
        assert os.getsid(proc.pid) == proc.pid
        assert os.getsid(proc.pid) != os.getsid(os.getpid())
        assert pid_path.is_file()
        assert stat.S_IMODE(pid_path.stat().st_mode) == 0o600
        assert log_path.is_file()
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
        data = json.loads(pid_path.read_text())
        assert (data["pid"], data["cmd"], data["session_id"]) == (proc.pid, "runner", "s1")
        assert isinstance(data["start"], int)

        assert wait_for(
            lambda: "stdout-hello:" in log_path.read_text() and "stderr-hello" in log_path.read_text(),
            5.0,
            0.02,
        )
        assert f"stdout-hello:{work}" in log_path.read_text()
    finally:
        _reap(proc)

    # Second spawn appends to existing log_path without truncating
    proc2 = host.spawn_detached(
        [sys.executable, "-c", "print('second-run', flush=True)"],
        cwd=work,
        log_path=log_path,
    )
    try:
        proc2.wait(timeout=5)
        log_text = log_path.read_text()
        assert "stdout-hello:" in log_text and "second-run" in log_text
    finally:
        _reap(proc2)


def test_d1_terminate_pid_refuses_mismatch_handles_sigterm_and_escalates_sigkill():
    """D1: terminate_pid verifies proc_matches before signaling, returns gone/terminated/killed accurately."""
    # 1. Dead PID -> "gone"
    assert host.terminate_pid(999_999_999, timeout=0.5, kill_timeout=0.5) == "gone"

    # 2. Unrelated live process (wrong tokens or wrong start ticks) -> "gone" without signaling!
    innocent = _spawn_sleeper(60.0)
    try:
        istart = host.proc_start_ticks(innocent.pid)
        assert istart is not None
        assert host.terminate_pid(innocent.pid, tokens=("flotilla", "serve"), timeout=0.5) == "gone"
        assert host.terminate_pid(innocent.pid, start=istart + 1, timeout=0.5) == "gone"
        assert innocent.poll() is None and host.proc_start_ticks(innocent.pid) == istart

        # 3. Matching live process that respects SIGTERM -> "terminated"
        res = host.terminate_pid(innocent.pid, start=istart, tokens=("-c",), timeout=5.0, kill_timeout=2.0)
        assert res == "terminated"
        innocent.wait(timeout=5)
        assert host.proc_start_ticks(innocent.pid) is None
    finally:
        _reap(innocent)

    # 4. Stubborn process ignoring SIGTERM -> escalates to SIGKILL -> "killed"
    stubborn = _spawn_sleeper(60.0, ignore_sigterm=True)
    try:
        sstart = host.proc_start_ticks(stubborn.pid)
        assert sstart is not None
        res = host.terminate_pid(stubborn.pid, start=sstart, tokens=("-c",), timeout=0.3, kill_timeout=5.0)
        assert res == "killed"
        stubborn.wait(timeout=5)
        assert host.proc_start_ticks(stubborn.pid) is None
    finally:
        _reap(stubborn)


# ---- D1: path helpers & SO_PEERCRED


def test_d1_path_helpers_and_socket_peer_pid(tmp_path):
    """D1: serve_pid_path, runner_pid_path, runner_log_path, and socket_peer_pid return exact paths/PID."""
    cfg = Config(
        home=tmp_path / "home",
        claude_home=tmp_path / "ch",
        harness=tmp_path / "h.md",
        port=18005,
        bind="127.0.0.1",
        frontend_dist=tmp_path / "dist",
    )
    assert host.serve_pid_path(cfg) == cfg.state / "serve.pid"
    assert host.runner_pid_path(cfg, "abc-123") == cfg.state / "run" / "abc-123.pid"
    assert host.runner_log_path(cfg, "abc-123") == cfg.state / "run" / "abc-123.log"

    sock_path = tmp_path / "test.sock"
    assert host.socket_peer_pid(sock_path) is None
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sock_path))
        srv.listen(4)
        assert host.socket_peer_pid(sock_path) == os.getpid()
    finally:
        srv.close()
    assert host.socket_peer_pid(sock_path) is None


# ---- D1: Hypothesis property on proc_matches


STATES = st.sampled_from(["R", "S", "D", "T", "Z", "X"])
ARGV_ELEMS = st.sampled_from(
    [
        "/usr/bin/python3",
        "-P",
        "-m",
        "flotilla",
        "/app/.venv/bin/flotilla",
        "serve",
        "runner",
        "sid-alpha",
        "sid-beta",
        "sleep",
        "60",
    ]
)
TOKEN_ELEMS = st.sampled_from(["flotilla", "serve", "runner", "sid-alpha", "sid-beta", "other"])


def _expected_token_match(argv: list[str], token: str) -> bool:
    if token == "flotilla":
        return any(arg == "flotilla" or os.path.basename(arg) == "flotilla" for arg in argv)
    return token in argv


@given(
    alive=st.booleans(),
    state=STATES,
    recorded_start=st.one_of(st.none(), st.integers(min_value=1, max_value=10)),
    actual_start=st.integers(min_value=1, max_value=10),
    argv=st.lists(ARGV_ELEMS, max_size=6),
    required_tokens=st.lists(TOKEN_ELEMS, max_size=4),
)
def test_d1_property_proc_matches_truth_table(
    alive: bool,
    state: str,
    recorded_start: int | None,
    actual_start: int,
    argv: list[str],
    required_tokens: list[str],
):
    """D1 property: proc_matches is True iff alive, state not in (Z, X), start matches when given, and all tokens match."""
    stat_str = f"/proc/{FAKE_PID}/stat"
    cmd_str = f"/proc/{FAKE_PID}/cmdline"
    stat_content = f"{FAKE_PID} (prog) {state} 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 {actual_start} 0 0\n"
    cmd_bytes = ("\0".join(argv) + ("\0" if argv else "")).encode()

    orig_read_text = Path.read_text
    orig_read_bytes = Path.read_bytes
    orig_open = builtins.open

    def fake_read_text(self: Path, *args, **kwargs):
        if str(self) == stat_str:
            if not alive:
                raise FileNotFoundError(stat_str)
            return stat_content
        if str(self) == cmd_str:
            if not alive:
                raise FileNotFoundError(cmd_str)
            return cmd_bytes.decode()
        return orig_read_text(self, *args, **kwargs)

    def fake_read_bytes(self: Path):
        if str(self) == stat_str:
            if not alive:
                raise FileNotFoundError(stat_str)
            return stat_content.encode()
        if str(self) == cmd_str:
            if not alive:
                raise FileNotFoundError(cmd_str)
            return cmd_bytes
        return orig_read_bytes(self)

    def fake_open(file, mode="r", *args, **kwargs):
        if str(file) == stat_str:
            if not alive:
                raise FileNotFoundError(stat_str)
            return io.BytesIO(stat_content.encode()) if "b" in mode else io.StringIO(stat_content)
        if str(file) == cmd_str:
            if not alive:
                raise FileNotFoundError(cmd_str)
            return io.BytesIO(cmd_bytes) if "b" in mode else io.StringIO(cmd_bytes.decode())
        return orig_open(file, mode, *args, **kwargs)

    Path.read_text = fake_read_text  # type: ignore[method-assign]
    Path.read_bytes = fake_read_bytes  # type: ignore[method-assign]
    builtins.open = fake_open  # type: ignore[assignment]
    try:
        got = host.proc_matches(FAKE_PID, start=recorded_start, tokens=required_tokens)
    finally:
        Path.read_text = orig_read_text  # type: ignore[method-assign]
        Path.read_bytes = orig_read_bytes  # type: ignore[method-assign]
        builtins.open = orig_open  # type: ignore[assignment]

    expected = (
        alive
        and state not in ("Z", "X")
        and (recorded_start is None or recorded_start == actual_start)
        and all(_expected_token_match(argv, tok) for tok in required_tokens)
    )
    assert got is expected, (alive, state, recorded_start, actual_start, argv, required_tokens, got)
