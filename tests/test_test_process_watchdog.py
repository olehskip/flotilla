"""Verify test-spawned detached processes auto-exit if their spawning pytest worker dies."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

from conftest import REPO, _process_start, wait_for


def _spawn_owner() -> tuple[subprocess.Popen, int]:
    """Start a dummy owner process whose PID and start ticks stand in for a pytest worker."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    start = _process_start(proc.pid)
    assert start is not None
    return proc, start


def _kill_owner(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


def test_detached_child_exits_on_sigterm_when_owner_dies(flotilla):
    """A detached test child stays alive while its owner lives, then exits on SIGTERM after SIGKILL of owner."""
    owner, owner_start = _spawn_owner()
    env = flotilla.env(
        FLOTILLA_TEST_OWNER_PID=str(owner.pid),
        FLOTILLA_TEST_OWNER_START=str(owner_start),
        FLOTILLA_TEST_OWNER_POLL="0.05",
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-c",
            "import time; print('ready', flush=True); time.sleep(60)",
        ],
        env=env,
        cwd=str(REPO),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"
        time.sleep(0.2)
        assert child.poll() is None, "child exited while owner was still alive"
        _kill_owner(owner)
        assert wait_for(lambda: child.poll() is not None, 5.0, 0.05), (
            "detached child did not exit after owner died"
        )
        assert child.returncode == -signal.SIGTERM
    finally:
        _kill_owner(owner)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_detached_child_ignoring_sigterm_falls_back_to_os_exit(flotilla):
    """Even when SIGTERM is ignored, the watchdog terminates the detached child via os._exit."""
    owner, owner_start = _spawn_owner()
    env = flotilla.env(
        FLOTILLA_TEST_OWNER_PID=str(owner.pid),
        FLOTILLA_TEST_OWNER_START=str(owner_start),
        FLOTILLA_TEST_OWNER_POLL="0.05",
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)",
        ],
        env=env,
        cwd=str(REPO),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"
        assert child.poll() is None
        _kill_owner(owner)
        assert wait_for(lambda: child.poll() is not None, 5.0, 0.05), (
            "detached child ignoring SIGTERM did not exit after owner died"
        )
        assert child.returncode == 0
    finally:
        _kill_owner(owner)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_detached_serve_exits_when_owner_is_killed(flotilla):
    """A real detached `flotilla serve` started by a test exits on its own if its owner dies."""
    owner, owner_start = _spawn_owner()
    try:
        flotilla.start_server(
            password=False,
            FLOTILLA_TEST_OWNER_PID=str(owner.pid),
            FLOTILLA_TEST_OWNER_START=str(owner_start),
            FLOTILLA_TEST_OWNER_POLL="0.1",
        )
        serve_pid = flotilla.server.pid
        serve_start = _process_start(serve_pid)
        assert serve_start is not None
        _kill_owner(owner)
        assert wait_for(lambda: flotilla.server.poll() is not None, 10.0, 0.05), (
            "detached flotilla serve leaked after owner died"
        )
        assert _process_start(serve_pid) != serve_start
    finally:
        _kill_owner(owner)
        if flotilla.server is not None and flotilla.server.poll() is None:
            os.kill(flotilla.server.pid, signal.SIGKILL)
