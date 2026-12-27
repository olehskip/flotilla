"""Load optional local environment overrides from <repo>/local/flotilla.env."""

import os
import re
from collections.abc import Iterable, MutableMapping
from pathlib import Path

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXPORT_RE = re.compile(r"^export[ \t]+(.*)$")
_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")


def _parse_value(raw: str) -> str | None:
    """Parse an env value (single-quoted, double-quoted, or unquoted with optional trailing comment)."""
    value = raw.lstrip(" \t")
    if not value:
        return ""
    if value.startswith("'"):
        end = value.find("'", 1)
        if end == -1:
            return None
        rest = value[end + 1 :].lstrip(" \t")
        if rest and not rest.startswith("#"):
            return None
        return value[1:end]
    if value.startswith('"'):
        chars: list[str] = []
        idx = 1
        while idx < len(value):
            ch = value[idx]
            if ch == "\\" and idx + 1 < len(value):
                nxt = value[idx + 1]
                if nxt in ('"', "\\"):
                    chars.append(nxt)
                    idx += 2
                    continue
                if nxt == "n":
                    chars.append("\n")
                    idx += 2
                    continue
                if nxt == "t":
                    chars.append("\t")
                    idx += 2
                    continue
            if ch == '"':
                rest = value[idx + 1 :].lstrip(" \t")
                if rest and not rest.startswith("#"):
                    return None
                return "".join(chars)
            chars.append(ch)
            idx += 1
        return None
    if value.startswith("#"):
        return ""
    return _INLINE_COMMENT_RE.split(value, maxsplit=1)[0].rstrip(" \t")


def parse_env_lines(lines: Iterable[str]) -> dict[str, str]:
    """Parse KEY=VALUE lines (comments, blank lines, optional `export `, quotes) into an ordered dict."""
    parsed: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.rstrip("\r\n").lstrip(" \t")
        if not line or line.startswith("#"):
            continue
        if match := _EXPORT_RE.match(line):
            line = match.group(1)
        if "=" not in line:
            continue
        raw_key, _, raw_value = line.partition("=")
        key = raw_key.strip()
        if not _KEY_RE.fullmatch(key):
            continue
        value = _parse_value(raw_value)
        if value is None:
            continue
        parsed[key] = value
    return parsed


def load_local_env(
    environ: MutableMapping[str, str] | None = None,
    *,
    repo: Path | None = None,
    env_file: Path | None = None,
) -> dict[str, str]:
    """Load <repo>/local/flotilla.env into environ without overriding existing keys; return applied pairs."""
    target = os.environ if environ is None else environ
    if env_file is None:
        if target.get("FLOTILLA_NO_LOCAL_ENV") == "1":
            return {}
        root = (
            Path(__file__).resolve().parents[2] if repo is None else Path(repo)
        ).resolve()
        if "FLOTILLA_HOME" in target:
            home = Path(target["FLOTILLA_HOME"]).expanduser().resolve()
            if home != root and root not in home.parents:
                return {}
        path = root / "local" / "flotilla.env"
    else:
        path = Path(env_file)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    applied: dict[str, str] = {}
    for key, value in parse_env_lines(lines).items():
        if key in target:
            continue
        target[key] = value
        applied[key] = value
    return applied
