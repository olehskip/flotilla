# Local pytest `FLOTILLA_PROGRESS` overlay

Both `flotilla run` and `track_run` recognize pytest output by default. This optional plugin adds structured `FLOTILLA_PROGRESS` reports from the pytest controller.

## Setup in this checkout

`/local/` is git-ignored. Copy the plugin below into `local/pytest_flotilla_progress.py`:

```bash
mkdir -p local
```

`tests/conftest.py` loads `local/pytest_flotilla_progress.py` automatically during `pytest_configure` on the controller process only. Missing files are ignored silently.

## Environment variables

- `FLOTILLA_PYTEST_PROGRESS=0`: disable all `FLOTILLA_PROGRESS` output even when the plugin file exists.
- `FLOTILLA_PYTEST_PROGRESS_INTERVAL`: minimum seconds between non-final progress lines (float, default `2.0`; `0` emits after every test).
- `FLOTILLA_PROGRESS_FILE`: optional path to append `FLOTILLA_PROGRESS` lines to instead of `sys.__stdout__`.
- `FLOTILLA_PYTEST_PROGRESS_PLUGIN`: optional path to a `.py` plugin file to load instead of `local/pytest_flotilla_progress.py`.

## Cross-repo usage

To use the same plugin in another repository without modifying its `conftest.py`, put `local/` on `PYTHONPATH` and pass `-p pytest_flotilla_progress`:

```bash
PYTHONPATH=/path/to/flotilla/local pytest -p pytest_flotilla_progress -n auto
```

## Plugin source

Save the code block below as `local/pytest_flotilla_progress.py`:

```python
# flotilla-local-pytest-progress
"""Optional local pytest plugin that emits FLOTILLA_PROGRESS lines from the controller."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

_PLUGIN_NAME = "_flotilla_local_progress_reporter"
_DEFAULT_INTERVAL = 2.0


def _parse_interval(raw: str | None) -> float:
    """Return a non-negative float interval in seconds, or the default."""
    if raw is None or not raw.strip():
        return _DEFAULT_INTERVAL
    try:
        value = float(raw.strip())
    except ValueError:
        return _DEFAULT_INTERVAL
    return value if value >= 0 else _DEFAULT_INTERVAL


class FlotillaProgressReporter:
    """Controller-side pytest reporter emitting FLOTILLA_PROGRESS JSON lines."""

    def __init__(self, interval: float, output_file: Path | None) -> None:
        self._interval = interval
        self._output_file = output_file
        if self._output_file is not None:
            self._output_file.parent.mkdir(parents=True, exist_ok=True)
        self._total = 0
        self._done = 0
        self._passed = 0
        self._failed = 0
        self._errors = 0
        self._skipped = 0
        self._outcomes: dict[str, str] = {}
        self._finished: set[str] = set()
        self._start = time.monotonic()
        self._started = False
        self._last_emit: float | None = None

    def _mark_started(self) -> None:
        if not self._started:
            self._start = time.monotonic()
            self._started = True

    def _emit(self, payload: dict) -> None:
        line = f"FLOTILLA_PROGRESS {json.dumps(payload, separators=(',', ':'))}\n"
        if self._output_file is not None:
            with self._output_file.open("a", encoding="utf-8") as handle:
                handle.write(line)
            return
        stream = sys.__stdout__ or sys.stdout
        stream.write("\n" + line)
        stream.flush()

    def _record_finished(self, nodeid: str) -> bool:
        if nodeid in self._finished:
            return False
        self._finished.add(nodeid)
        status = self._outcomes.get(nodeid, "passed")
        if status == "passed":
            self._passed += 1
        elif status == "failed":
            self._failed += 1
        elif status == "error":
            self._errors += 1
        elif status == "skipped":
            self._skipped += 1
        self._done += 1
        return True

    def _progress_note(self) -> str | None:
        parts: list[str] = []
        if self._failed:
            parts.append(f"{self._failed} failed")
        if self._errors:
            parts.append(f"{self._errors} errors")
        if self._skipped:
            parts.append(f"{self._skipped} skipped")
        return ", ".join(parts) if parts else None

    def _maybe_emit_progress(self) -> None:
        now = time.monotonic()
        total = max(self._total, self._done)
        should_emit = (
            self._interval <= 0
            or self._last_emit is None
            or (now - self._last_emit) >= self._interval
            or self._done >= total
        )
        if not should_emit:
            return
        elapsed = max(now - self._start, 1e-6)
        rate = self._done / elapsed
        remaining = max(0, total - self._done)
        eta_seconds = max(0, int(round(remaining / rate))) if rate > 0 and remaining else 0
        payload: dict[str, object] = {
            "done": self._done,
            "total": total,
            "unit": "tests",
            "rate": f"{rate:.1f} tests/s",
            "eta_seconds": eta_seconds,
        }
        note = self._progress_note()
        if note is not None:
            payload["note"] = note
        self._emit(payload)
        self._last_emit = now

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self._total = max(self._total, len(session.items))
        self._mark_started()

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node: object, ids: list[str]) -> None:
        self._total = max(self._total, len(ids))
        self._mark_started()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        nodeid = report.nodeid
        if report.when == "setup":
            if report.outcome == "failed":
                self._outcomes[nodeid] = "error"
            elif report.outcome == "skipped":
                self._outcomes[nodeid] = "skipped"
        elif report.when == "call":
            if report.outcome == "failed":
                self._outcomes[nodeid] = "failed"
            elif report.outcome == "skipped":
                self._outcomes[nodeid] = "skipped"
            else:
                self._outcomes[nodeid] = "passed"
        elif report.when == "teardown":
            if report.outcome == "failed" and self._outcomes.get(nodeid) != "failed":
                self._outcomes[nodeid] = "error"
            if self._record_finished(nodeid):
                self._maybe_emit_progress()

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int | pytest.ExitCode) -> None:
        for nodeid in list(self._outcomes):
            self._record_finished(nodeid)
        duration = round(max(0.0, time.monotonic() - self._start), 3)
        total = max(self._total, self._done)
        ok = int(exitstatus) in (0, 5) and self._failed == 0 and self._errors == 0
        payload: dict[str, object] = {
            "done": self._done,
            "total": total,
            "unit": "tests",
            ("finished" if ok else "failed"): True,
            "summary": {
                "passed": self._passed,
                "failed": self._failed,
                "errors": self._errors,
                "skipped": self._skipped,
                "duration_seconds": duration,
            },
        }
        self._emit(payload)


def pytest_configure(config: pytest.Config) -> None:
    """Register the controller-side FLOTILLA_PROGRESS reporter unless disabled."""
    if hasattr(config, "workerinput") or os.environ.get("FLOTILLA_PYTEST_PROGRESS") == "0":
        return
    if getattr(config.option, "collectonly", False):
        return
    if config.pluginmanager.has_plugin(_PLUGIN_NAME):
        return
    interval = _parse_interval(os.environ.get("FLOTILLA_PYTEST_PROGRESS_INTERVAL"))
    raw_file = os.environ.get("FLOTILLA_PROGRESS_FILE", "").strip()
    output_file = Path(raw_file) if raw_file else None
    config.pluginmanager.register(FlotillaProgressReporter(interval, output_file), name=_PLUGIN_NAME)
```
