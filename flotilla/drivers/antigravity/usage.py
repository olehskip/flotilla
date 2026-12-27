"""Parse quota events and account for step and ACP token usage."""

import asyncio
import json
import math
import re
import shutil
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime

from flotilla.drivers import antigravity as settings
from flotilla.infra import subproc

from .acp import _terminate_process
from .common import STDIO_LIMIT, _as_mapping

# The token fields of a PLANNER_RESPONSE line of agy's transcript, by the name flotilla gives them.
STEP_TOKEN_FIELDS = (
    ("input", "input_tokens"),
    ("output", "output_tokens"),
    ("cache_read", "cache_read_tokens"),
)


def _step_tokens(line: object) -> dict[str, int] | None:
    if not isinstance(line, dict) or line.get("type") != "PLANNER_RESPONSE":
        return None
    values = {key: line.get(field) for key, field in STEP_TOKEN_FIELDS}
    if not any(type(value) is int for value in values.values()):
        return None
    if type(values["cache_read"]) is not int:
        del values["cache_read"]
    return {
        key: max(value, 0) if type(value) is int else 0 for key, value in values.items()
    }


def _token_usage(tokens, context_fill=None):
    usage: dict = {
        "input_tokens": tokens.get("input", 0),
        "output_tokens": tokens.get("output", 0),
        "cache_creation_input_tokens": tokens.get("cache_write", 0),
    }
    if "cache_read" in tokens:
        usage["cache_read_input_tokens"] = tokens["cache_read"]
    if context_fill is not None:
        usage["context"] = context_fill
    return usage


def agy_rate_limit_events(payload: dict) -> list[dict]:
    """Parse `agy -p /usage --output-format json` payload into driver rate_limit events."""
    command = _as_mapping(_as_mapping(payload).get("command"))
    if command.get("name") != "usage":
        return []

    def entries(obj, key):
        """Ignore malformed group or bucket arrays."""
        value = _as_mapping(obj).get(key)
        return value if isinstance(value, list) else ()

    buckets = (
        bucket
        for group in entries(command.get("data"), "groups")
        for bucket in entries(group, "buckets")
    )
    return [
        event
        for bucket in buckets
        if (event := _bucket_to_rate_limit(bucket)) is not None
    ]


def _bucket_to_rate_limit(bucket: object) -> dict | None:
    bucket_id = _as_mapping(bucket).get("id")
    if not isinstance(bucket_id, str) or not bucket_id:
        return None
    remaining = bucket.get("remaining_fraction")
    if (
        not isinstance(remaining, (int, float))
        or isinstance(remaining, bool)
        or not math.isfinite(remaining)
    ):
        return None
    remaining_f = float(remaining)
    utilization = round(max(0.0, min(1.0, 1.0 - remaining_f)), 6)
    status = (
        "rejected"
        if remaining_f <= 0
        else "allowed_warning"
        if remaining_f <= 0.2
        else "allowed"
    )
    resets_at: int | None = None
    reset_time = bucket.get("reset_time")
    if isinstance(reset_time, str) and reset_time:
        with suppress(ValueError, OverflowError, OSError):
            resets_at = int(datetime.fromisoformat(reset_time).timestamp())
    return _rate_limit(
        f"agy_{bucket_id.replace('-', '_')}", status, utilization, resets_at
    )


def _rate_limit(key, status, utilization, resets_at):
    return {
        "type": "rate_limit",
        "rate_limit_type": key,
        "status": status,
        "utilization": utilization,
        "resets_at": resets_at,
    }


QUOTA_REACHED_RE = re.compile(r"quota reached", re.IGNORECASE)
QUOTA_RESETS_RE = re.compile(
    r"resets\s+in\s+((?:\d+\s*[dhms](?![a-z])\s*)+)", re.IGNORECASE
)
QUOTA_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
QUOTA_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
QUOTA_MAX_SECONDS = 8 * 86400
QUOTA_LIMIT_TYPE = "agy_individual_quota"


def quota_duration_seconds(duration: str) -> int:
    """Parse a quota duration, capping oversized values before integer conversion."""
    total = 0
    for amount, unit in QUOTA_PART_RE.findall(duration):
        if len(amount) > 9:
            return settings.QUOTA_MAX_SECONDS
        total += int(amount) * QUOTA_UNIT_SECONDS[unit.lower()]
    return min(total, settings.QUOTA_MAX_SECONDS)


def agy_quota_rate_limit(text: str, at: datetime) -> dict | None:
    """Convert a quota warning with a readable reset duration to an epoch-based rate limit."""
    if not QUOTA_REACHED_RE.search(text) or not (match := QUOTA_RESETS_RE.search(text)):
        return None
    return _rate_limit(
        QUOTA_LIMIT_TYPE,
        "rejected",
        1.0,
        round(at.timestamp() + quota_duration_seconds(match.group(1))),
    )


async def probe_agy_usage(
    cwd: str,
    emit: Callable[[dict], None],
    track_proc: Callable[[asyncio.subprocess.Process | None], None] | None = None,
    should_emit: Callable[[], bool] | None = None,
) -> None:
    """Run `agy -p /usage --output-format json` once and emit parsed rate_limit events."""
    cli_path = shutil.which("agy")
    if cli_path is None:
        return
    code, stdout, _ = await subproc.capture_command(
        cli_path,
        "-p",
        "/usage",
        "--output-format",
        "json",
        cwd=cwd,
        limit=STDIO_LIMIT,
        stderr=subproc.PIPE,
        timeout=settings.USAGE_TIMEOUT,
        terminate=_terminate_process,
        track_proc=track_proc,
    )
    if code != 0 or (should_emit is not None and not should_emit()):
        return
    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return
    for event in agy_rate_limit_events(payload):
        emit(event)


_USAGE_KEYS = ("input", "output", "cache_read", "cache_write")


def _usage_delta(reported, counted, measured_reads):
    """Subtract already recorded steps without inventing a cache measurement."""
    delta = {key: max(0, reported[key] - counted[key]) for key in _USAGE_KEYS}
    if not measured_reads:
        del delta["cache_read"]
    return delta


def _reported_usage(result):
    raw = _as_mapping(_as_mapping(result).get("usage"))
    return _normalize_acp_usage(raw), type(raw.get("cachedReadTokens")) is int


_ACP_TOKENS = {
    "input": "inputTokens",
    "output": "outputTokens",
    "cache_read": "cachedReadTokens",
    "cache_write": "cachedWriteTokens",
    "thought": "thoughtTokens",
    "total": "totalTokens",
}


def _normalize_acp_usage(raw: object) -> dict[str, int]:
    raw = _as_mapping(raw)
    counts = {}
    for key, field in _ACP_TOKENS.items():
        value = raw.get(field)
        counts[key] = (
            value
            if isinstance(value, int) and not isinstance(value, bool) and value > 0
            else 0
        )
    if not counts["total"]:
        counts["total"] = sum(counts[k] for k in _USAGE_KEYS)
    return counts
