"""Test-only runner launch gate for `flotilla serve` subprocesses.

Put on PYTHONPATH by `Flotilla.start_server()` with `FLOTILLA_TEST_LAUNCH_GATE_DIR`.
In `flotilla serve` only, intercepts `flotilla.control.launch` when a test creates
`<gate_dir>/launch-gate-<name>` so tests can pause or fail a runner launch deterministically
without GNU screen or blocking serve's event loop.
"""

from __future__ import annotations

import asyncio
import importlib.abc
import os
import sys
import time
from pathlib import Path


def _is_serve() -> bool:
    args = list(getattr(sys, "orig_argv", sys.argv))
    names = [os.path.basename(a) for a in args]
    return "serve" in args and "flotilla" in names


_GATE_DIR = os.environ.pop("FLOTILLA_TEST_LAUNCH_GATE_DIR", "") if _is_serve() else ""


def _wrap_launch(orig, gate_dir: str):
    async def wrapped(server, session_id, name, *args, **kwargs):
        gate = Path(gate_dir) / f"launch-gate-{name}"
        if gate.exists():
            (Path(gate_dir) / f"launch-paused-{name}").touch()
            deadline = time.monotonic() + 40.0
            while gate.exists() and gate.read_text() == "hold" and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            if gate.exists() and gate.read_text() != "start":
                raise OSError("runner launch refused by test gate")
        return await orig(server, session_id, name, *args, **kwargs)

    return wrapped


class _WrappingLoader(importlib.abc.Loader):
    def __init__(self, inner, gate_dir: str):
        self._inner = inner
        self._gate_dir = gate_dir

    def create_module(self, spec):
        return self._inner.create_module(spec)

    def exec_module(self, module):
        self._inner.exec_module(module)
        orig = getattr(module, "launch", None)
        if callable(orig):
            module.launch = _wrap_launch(orig, self._gate_dir)


class _LaunchGateFinder(importlib.abc.MetaPathFinder):
    def __init__(self, gate_dir: str):
        self._gate_dir = gate_dir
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
                    spec.loader = _WrappingLoader(spec.loader, self._gate_dir)
                    return spec
            return None
        finally:
            self._active = False


if _GATE_DIR:
    sys.meta_path.insert(0, _LaunchGateFinder(_GATE_DIR))
