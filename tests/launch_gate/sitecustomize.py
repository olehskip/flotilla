"""Test-only hooks for `flotilla` test subprocesses.

Put first on PYTHONPATH by `Flotilla.env()` in `tests/conftest.py`:
1. In `flotilla serve` when `FLOTILLA_TEST_LAUNCH_GATE_DIR` is set, intercepts
   `flotilla.control.launch` so tests can pause or fail a runner launch deterministically.
2. In any test-spawned Python subprocess when `FLOTILLA_TEST_OWNER_PID` and
   `FLOTILLA_TEST_OWNER_START` are set, watches the spawning pytest worker and exits
   cleanly (SIGTERM, then os._exit fallback) if that worker dies, preventing detached
   `serve`/`runner` processes from leaking when a test run is killed or crashes.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time


def _proc_start_ticks(pid: int) -> int | None:
    """Return /proc/<pid>/stat field 22 start ticks for a live non-zombie process, else None."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            stat = fh.read()
    except OSError:
        return None
    _, sep, rest = stat.rpartition(")")
    fields = rest.split()
    if not sep or len(fields) <= 19 or fields[0] in ("Z", "X"):
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _start_owner_watchdog() -> None:
    """Exit this test subprocess if its spawning pytest worker dies."""
    raw_pid = os.environ.get("FLOTILLA_TEST_OWNER_PID", "")
    raw_start = os.environ.get("FLOTILLA_TEST_OWNER_START", "")
    if not raw_pid or not raw_start:
        return
    try:
        owner_pid = int(raw_pid)
        owner_start = int(raw_start)
    except ValueError:
        return
    if owner_pid <= 1 or owner_start <= 0 or owner_pid == os.getpid():
        return
    try:
        poll = max(0.05, float(os.environ.get("FLOTILLA_TEST_OWNER_POLL", "2.0")))
    except ValueError:
        poll = 2.0
    grace = min(5.0, max(0.5, poll * 5.0))

    def _watch() -> None:
        while True:
            time.sleep(poll)
            if _proc_start_ticks(owner_pid) != owner_start:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(grace)
                os._exit(0)

    threading.Thread(
        target=_watch, name="flotilla-test-owner-watchdog", daemon=True
    ).start()


def _is_serve() -> bool:
    args = list(getattr(sys, "orig_argv", sys.argv))
    names = [os.path.basename(a) for a in args]
    return "serve" in args and "flotilla" in names


def _install_launch_gate() -> None:
    """Install the serve-only launch gate (imports deferred so CLI/helpers stay fast)."""
    import asyncio
    import importlib.abc
    from pathlib import Path

    def _wrap_launch(orig):
        async def wrapped(server, session_id, name, *args, **kwargs):
            if _GATE_DIR:
                gate = Path(_GATE_DIR) / f"launch-gate-{name}"
                if gate.exists():
                    (Path(_GATE_DIR) / f"launch-paused-{name}").touch()
                    deadline = time.monotonic() + 40.0
                    while (
                        gate.exists()
                        and gate.read_text() == "hold"
                        and time.monotonic() < deadline
                    ):
                        await asyncio.sleep(0.02)
                    if gate.exists() and gate.read_text() != "start":
                        raise OSError("runner launch refused by test gate")
            return await orig(server, session_id, name, *args, **kwargs)

        return wrapped

    class _WrappingLoader(importlib.abc.Loader):
        def __init__(self, inner):
            self._inner = inner

        def create_module(self, spec):
            return self._inner.create_module(spec)

        def exec_module(self, module):
            self._inner.exec_module(module)
            orig = getattr(module, "launch", None)
            if callable(orig):
                module.launch = _wrap_launch(orig)

    class _LaunchGateFinder(importlib.abc.MetaPathFinder):
        def __init__(self):
            self._active = False

        def find_spec(self, fullname, path, target=None):
            if fullname != "flotilla.control" or self._active:
                return None
            self._active = True
            try:
                for finder in sys.meta_path:
                    if finder is self:
                        continue
                    find_spec = getattr(finder, "find_spec", None)
                    if find_spec is None:
                        continue
                    spec = find_spec(fullname, path, target)
                    if spec is not None and spec.loader is not None:
                        spec.loader = _WrappingLoader(spec.loader)
                        return spec
                return None
            finally:
                self._active = False

    sys.meta_path.insert(0, _LaunchGateFinder())


if _is_serve() and ("FLOTILLA_TEST_LAUNCH_GATE_DIR" in os.environ or "FLOTILLA_TEST_PRELOAD" in os.environ):
    _install_launch_gate()
    if os.environ.pop("FLOTILLA_TEST_PRELOAD", ""):
        try:
            from warm_serve import fork_servers

            fork_servers()
        except BaseException:
            import traceback

            traceback.print_exc()
            os._exit(1)
    _GATE_DIR = os.environ.pop("FLOTILLA_TEST_LAUNCH_GATE_DIR", "")

_start_owner_watchdog()
