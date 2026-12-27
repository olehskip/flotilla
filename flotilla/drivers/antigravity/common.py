"""Share value, timestamp and atomic file operations across Antigravity readers."""

import os
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from flotilla.drivers import base as _base
from flotilla.infra.jsonl import as_mapping as _as_mapping
from flotilla.infra.persistence import atomic_write
from flotilla.log import format_ts

WRITE_ERRORS = (OSError, ValueError)

STDIO_LIMIT = _base.STDIO_LIMIT

_MAX_EPOCH_SECONDS = 253_402_300_799  # 9999-12-31T23:59:59Z


def _first_string(values, default=None):
    return next(filter(None, map(_base.stripped, values)), default)


def _summary_field(data, keys):
    value = _first_string(map(_as_mapping(data).get, keys))
    return " ".join(value.split()) if value else None


def _epoch_timestamp(seconds, micro=None, fallback=None):
    with suppress(OverflowError, OSError, ValueError):
        dt = datetime.fromtimestamp(seconds, UTC)
        return format_ts(dt if micro is None else dt.replace(microsecond=micro))
    return fallback


def _write_atomic(path, content, mode=None):
    """Preserve cleanup failures for transcript writes and original errors for hooks."""
    atomic_write(path, content, mode, strict_cleanup=mode is None)


def _agy_home():
    return (
        Path(os.environ.get("FLOTILLA_AGY_HOME", "~/.gemini/antigravity-cli"))
        .expanduser()
        .resolve()
    )
