"""Read and update the retention field in Claude's native user profile."""

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from flotilla.drivers.base import MAX_SAFE_INTEGER, NativeRetentionError
from flotilla.infra.persistence import atomic_write

KEY = "cleanupPeriodDays"
DEFAULT_DAYS = 30
WRITES = Lock()
WHITESPACE = re.compile(r"[ \t\r\n]*")


@dataclass(frozen=True)
class Field:
    """The range of the existing value, or the insertion point for a new key."""

    start: int
    end: int
    value: object = None
    prefix: str = ""

    @property
    def exists(self) -> bool:
        """Return whether the key was present in the profile."""
        return self.start != self.end


def reject_constant(_: str) -> None:
    """Reject non-JSON numeric constants."""
    raise NativeRetentionError("Claude settings must be valid JSON")


def cleanup_field(content: str) -> Field:
    """Find the top-level retention field without reserializing the profile."""
    decoder = json.JSONDecoder(parse_constant=reject_constant)
    start = WHITESPACE.match(content, int(content.startswith("\ufeff"))).end()
    try:
        data, end = decoder.raw_decode(content, start)
    except (ValueError, RecursionError) as error:
        raise NativeRetentionError("Claude settings must be valid JSON") from error
    if not isinstance(data, dict) or WHITESPACE.match(content, end).end() != len(
        content
    ):
        raise NativeRetentionError("Claude settings must be a JSON object")

    after_member = start + 1
    key_start = WHITESPACE.match(content, after_member).end()
    indent = content[after_member:key_start]
    found = None
    while content[key_start] != "}":
        key, key_end = decoder.raw_decode(content, key_start)
        colon = WHITESPACE.match(content, key_end).end()
        value_start = WHITESPACE.match(content, colon + 1).end()
        value, after_member = decoder.raw_decode(content, value_start)
        if key == KEY:
            if found is not None:
                raise NativeRetentionError(
                    "Claude settings repeat the chat retention key"
                )
            found = Field(value_start, after_member, value)
        delimiter = WHITESPACE.match(content, after_member).end()
        key_start = (
            WHITESPACE.match(content, delimiter + 1).end()
            if content[delimiter] == ","
            else delimiter
        )
    if found is not None:
        return found
    prefix = "," + indent if data else ""
    return Field(after_member, after_member, prefix=prefix + f'"{KEY}": ')


def read_settings(path: Path) -> tuple[str, int, Field]:
    """Read the profile with its mode, or prepare a fresh private file."""
    try:
        with path.open("rb") as file:
            content = file.read().decode("utf-8")
            mode = stat.S_IMODE(os.fstat(file.fileno()).st_mode)
    except FileNotFoundError:
        content, mode = "{}\n", 0o600
    except UnicodeDecodeError as error:
        raise NativeRetentionError("Claude settings must be valid UTF-8") from error
    return content, mode, cleanup_field(content)


def retention(profile: Path, days: int | None = None) -> dict:
    """Read or atomically update only Claude’s configured retention days."""
    if not profile.is_absolute():
        raise NativeRetentionError("CLAUDE_CONFIG_DIR must be an absolute path")
    path = profile / "settings.json"
    if days is None:
        _, _, field = read_settings(path)
        if field.exists:
            value = field.value
            if (
                type(value) not in (int, float)
                or not 1 <= value <= MAX_SAFE_INTEGER
                or int(value) != value
            ):
                raise NativeRetentionError(
                    "Claude chat retention must be a positive whole number"
                )
            days = int(value)
        return {
            "mode": "days",
            "days": days if field.exists else DEFAULT_DAYS,
            "configured": field.exists,
            "error": None,
        }

    with WRITES:
        target = path.resolve()
        content, mode, field = read_settings(target)
        updated = (
            content[: field.start] + field.prefix + str(days) + content[field.end :]
        )
        if updated != content:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write(target, updated, mode, sync=True, strict_cleanup=True)
    return {"mode": "days", "days": days, "configured": True, "error": None}
