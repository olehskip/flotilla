"""Discover and import existing native agent conversations from disk."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Collection, Iterable, Iterator
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

from flotilla.control import Failed, Refused, summary_text
from flotilla.infra.jsonl import as_mapping, decode_native, file_records, records
from flotilla.infra.persistence import atomic_write
from flotilla.lifecycle.agents import ROLES
from flotilla.lifecycle.chat import (
    CROSS_SESSION,
    IDLE_NOTICE,
    TASK_NOTIFICATION,
    command_text,
    flotilla_item,
    user_text,
)
from flotilla.log import _ts_epoch as log_epoch
from flotilla.log import format_ts, now_ts, parse_ts
from flotilla.server import NAME, NAME_MAX, NAME_RULE
from flotilla.usage.usage import SYNTHETIC

if TYPE_CHECKING:
    from flotilla.server import Config, Server

TITLE_MAX_CHARS: int = 120

_CODEX_BOILERPLATE_PREFIXES = (
    "# AGENTS.md instructions for ",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<turn_aborted>",
    "<INSTRUCTIONS>",
)
_CLAUDE_COMMAND_PREFIXES = ("<command-", "<local-command-")
_CLAUDE_FLOTILLA_PREFIXES = (
    "<flotilla-",
    CROSS_SESSION,
    TASK_NOTIFICATION,
    IDLE_NOTICE,
)
_NAME_SEP_RE = re.compile(r"[^a-z0-9]+")


def normalize_project_path(raw: str) -> tuple[str, bool]:
    """Expand '~', require an absolute path (else raise Refused), return (canonical_path, exists)."""
    stripped = extract_text(raw).strip()
    if not stripped or "\x00" in stripped:
        raise Refused("path is required")
    expanded = os.path.expanduser(stripped)
    if not os.path.isabs(expanded):
        raise Refused(f"path must be absolute: {raw}")
    try:
        canonical = os.path.realpath(expanded)
    except OSError:
        canonical = os.path.normpath(expanded)
    return canonical, os.path.isdir(canonical)


def suggest_session_name(path: str, taken: Collection[str]) -> str:
    """Return a deterministic valid Flotilla session name from path's basename not in taken."""
    slug = _NAME_SEP_RE.sub("-", Path(path or "").name.lower()).strip("-")
    base = slug[:NAME_MAX].rstrip("-") or "session"
    taken = set(taken)
    candidate = base
    number = 2
    while candidate in taken:
        suffix = f"-{number}"
        candidate = (base[: max(0, NAME_MAX - len(suffix))].rstrip("-") or "s") + suffix
        number += 1
    return candidate


def _native_object(raw) -> dict:
    """Read optional native JSON metadata as an object."""
    return as_mapping(decode_native(raw))


def _field(record, key):
    """Treat absent and non-string metadata as empty text."""
    return extract_text(record.get(key)).strip()


def preview_text(text) -> str:
    """Collapse whitespace and cap the title length."""
    text = " ".join(extract_text(text).split())
    if len(text) > TITLE_MAX_CHARS:
        return text[: TITLE_MAX_CHARS - 1].rstrip() + "…"
    return text


def timestamp(value, *, ms=False) -> str | None:
    """Normalize native ISO or epoch-millisecond timestamps."""
    with suppress(ValueError, OverflowError, OSError):
        if ms:
            if type(value) in (int, float):
                return format_ts(datetime.fromtimestamp(value / 1000, UTC))
        elif text := extract_text(value).strip():
            return parse_ts(text)
    return None


def _file_mtime_ts(path: Path) -> str:
    """Return a file's mtime formatted as UTC ISO."""
    try:
        return format_ts(datetime.fromtimestamp(path.stat().st_mtime, UTC))
    except (OSError, ValueError, OverflowError):
        return format_ts(datetime.fromtimestamp(0, UTC))


def _ts_epoch(ts: str) -> float:
    """Return epoch seconds for a UTC ISO timestamp, or -inf if unparseable."""
    with suppress(ValueError, TypeError, OverflowError):
        return log_epoch(ts)
    return float("-inf")


def _max_ts(current, candidate):
    """Keep the first timestamp on ties, including malformed years."""
    if candidate is None or current is None:
        return current or candidate
    return candidate if _ts_epoch(candidate) > _ts_epoch(current) else current


def _is_safe_id(session_id: object) -> bool:
    """Return whether session_id is a non-empty single path segment without traversal."""
    value = extract_text(session_id).strip()
    return value not in ("", ".", "..") and not any(char in value for char in "/\\\x00")


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only without creating WAL/SHM sidecars."""
    params = "mode=ro"
    with suppress(OSError), db_path.open("rb") as stream:
        header = stream.read(20)
        wal = header.startswith(b"SQLite format 3\x00") and header[18:20] == b"\x02\x02"
        if wal and not all(
            Path(f"{db_path}-{suffix}").is_file() for suffix in ("wal", "shm")
        ):
            params += "&immutable=1"
    uri = f"file:{quote(str(db_path), safe='/')}?{params}"
    return sqlite3.connect(uri, uri=True, timeout=1.0)


def _claude_cwd(path: Path) -> str | None:
    """Skip unrelated Claude projects without decoding their entire history."""
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if '"cwd"' in line and (cwd := _field(_native_object(line), "cwd")):
                return cwd
    return None


@dataclass
class _Transcript:
    """Track metadata as the driver reads the header or full transcript."""

    path: Path
    cwd: str = ""
    latest: str | None = None
    has_records: bool = False

    def read_jsonl_edges(self, summary: bool, *, require_meta=False) -> Iterator[dict]:
        """Stop large summaries at the first cwd and sample the tail for timestamps."""
        size = self.path.stat().st_size if summary else 0
        for record in file_records(self.path, native=True):
            self.has_records = True
            self.latest = _max_ts(self.latest, timestamp(record.get("timestamp")))
            yield record
            if size > 65536 and self.cwd:
                break
        if size > 65536 and self.has_records and (self.cwd or not require_meta):
            for window in (65536, 1024 * 1024):
                with suppress(OSError):
                    with self.path.open("rb") as stream:
                        start = max(0, size - window)
                        stream.seek(start)
                        lines = stream.read().decode(errors="replace").splitlines()
                    tail = None
                    for record in records(lines[1:] if start else lines, native=True):
                        tail = _max_ts(tail, timestamp(record.get("timestamp")))
                    if tail:
                        self.latest = _max_ts(self.latest, tail)
                        break


def is_boilerplate(text: str, *, claude=False) -> bool:
    """Identify injected material in driver-specific user text."""
    if claude:
        return (
            command_text(text) is not None
            or text.startswith(_CLAUDE_COMMAND_PREFIXES)
            or flotilla_item(text, None) is not None
            or text.startswith(_CLAUDE_FLOTILLA_PREFIXES)
        )
    return text.lstrip().startswith(_CODEX_BOILERPLATE_PREFIXES)


def extract_text(content, *, user: bool | None = None) -> str:
    """Read plain fields, or join Codex blocks when a message role is supplied."""
    if isinstance(content, str):
        return "" if user and is_boilerplate(content) else content
    if user is None or not isinstance(content, list):
        return ""
    return "\n".join(
        text
        for block in content
        if isinstance(block, dict)
        and block.get("type") in ("input_text", "output_text", "text")
        and (text := extract_text(block.get("text"))).strip()
        and not (user and is_boilerplate(text))
    )


def _codex_message(record: dict, payload: dict):
    """Return a role and text for a response or its event fallback."""
    kind, subtype = record.get("type"), payload.get("type")
    if kind == "response_item" and subtype == "message":
        role = payload.get("role")
        if role in ("user", "assistant"):
            return role, extract_text(payload.get("content"), user=role == "user")
    if kind == "event_msg" and subtype in ("user_message", "agent_message"):
        role = "user" if subtype == "user_message" else "assistant"
        raw = payload.get("message")
        text = raw if isinstance(raw, str) else extract_text(payload.get("text"))
        return role, extract_text(text, user=role == "user")
    return None, ""


def _opencode_model(data: dict) -> str | None:
    """Return a direct or nested model ID."""
    return (
        _field(data, "modelID")
        or _field(as_mapping(data.get("model")), "modelID")
        or None
    )


def _jsonl_rows(paths, reader, *args):
    """Skip unreadable and unrelated transcripts independently."""
    for path in sorted(paths):
        if not path.is_file():
            continue
        with suppress(OSError, Refused):
            if row := reader(path, *args):
                yield row


@dataclass
class DriverScanner:
    """Scan all project summaries or one project's complete sessions."""

    config: Config | None
    target: str | None = None
    raw: str | None = None

    def candidate(
        self, driver, sid, cwd, source, updated, title="", count=0, model=None
    ):
        """Normalize and filter a native session before aggregation."""
        path, exists = normalize_project_path(cwd)
        if self.target is not None and path != self.target:
            raise Refused("different project")
        return {
            "driver": driver,
            "session_id": sid,
            "path": path,
            "exists": exists,
            "title": preview_text(title),
            "updated_ts": updated,
            "message_count": count,
            "model": model,
            "source": source,
        }

    def claude(self):
        """Prefer exact project slugs, checking recorded directories in other slugs."""
        home = (
            os.getenv("FLOTILLA_CLAUDE_HOME")
            or os.getenv("CLAUDE_CONFIG_DIR")
            or "~/.claude"
        )
        root = (
            self.config.claude_home
            if self.config is not None
            else Path(home).expanduser()
        ) / "projects"
        if not root.is_dir():
            return
        slugs = set()
        if self.target:
            from claude_agent_sdk import project_key_for_directory

            slugs.add(project_key_for_directory(self.target))
            if self.raw:
                raw = os.path.normpath(os.path.expanduser(self.raw.strip()))
                slugs.add(project_key_for_directory(raw))
        seen = set()
        for folder in sorted(
            root.iterdir(), key=lambda d: (d.name not in slugs, d.name)
        ):
            if not folder.is_dir():
                continue
            with suppress(OSError):
                for row in _jsonl_rows(
                    folder.glob("*.jsonl"), self._claude_file, folder.name in slugs
                ):
                    key = row["path"], row["session_id"]
                    if key not in seen:
                        seen.add(key)
                        yield row

    def _claude_file(self, path, in_slug):
        """Count Claude messages and select custom, AI or first user title."""
        if not _is_safe_id(path.stem):
            return
        if (
            self.target
            and not in_slug
            and normalize_project_path(_claude_cwd(path))[0] != self.target
        ):
            return
        file = _Transcript(path)
        custom = ai = first = ""
        model = None
        count = 0
        ids = set()
        for record in file.read_jsonl_edges(self.target is None):
            file.cwd = file.cwd or _field(record, "cwd")
            if not self.target:
                continue
            kind = record.get("type")
            msg = record.get("message")
            if kind == "custom-title":
                custom = _field(record, "customTitle") or custom
            elif kind == "ai-title":
                ai = _field(record, "aiTitle") or ai
            elif kind == "user" and not record.get("isMeta") and isinstance(msg, dict):
                content = msg.get("content")
                if (
                    extract_text(content).strip()
                    or isinstance(content, list)
                    and any(
                        as_mapping(block).get("type") != "tool_result"
                        for block in content
                    )
                ):
                    count += 1
                if (
                    not first
                    and not record.get("isCompactSummary")
                    and isinstance(content, (str, list))
                ):
                    with suppress(TypeError):
                        text = extract_text(user_text(content)).strip()
                        if text and not is_boilerplate(text, claude=True):
                            first = text
            elif kind in ("assistant", "api-request"):
                if kind == "assistant" and isinstance(msg, dict):
                    if mid := extract_text(msg.get("id")):
                        ids.add(mid)
                    else:
                        count += 1
                data = msg if kind == "assistant" else record.get("params")
                value = _field(as_mapping(data), "model")
                if value and value != SYNTHETIC:
                    model = value
        if file.has_records:
            cwd = file.cwd or (self.target if in_slug else None)
            ts = file.latest or _file_mtime_ts(path)
            title = custom or ai or first
            return self.candidate(
                "claude", path.stem, cwd, path, ts, title, count + len(ids), model
            )

    def codex(self):
        """Keep the newest matching rollout per thread, preferring later files on ties."""
        root = Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser()
        sessions = root / "sessions"
        if not sessions.is_dir():
            return
        names = {}
        index = root / "session_index.jsonl"
        if self.target and index.is_file():
            with suppress(OSError):
                names = {
                    sid: title
                    for r in file_records(index, native=True)
                    if (sid := _field(r, "id")) and (title := _field(r, "thread_name"))
                }
        newest = {}
        for row in _jsonl_rows(sessions.rglob("*.jsonl"), self._rollout, names):
            sid = row["session_id"]
            prior = newest.get(sid)
            if not prior or _ts_epoch(row["updated_ts"]) >= _ts_epoch(
                prior["updated_ts"]
            ):
                newest[sid] = row
        yield from newest.values()

    def _rollout(self, path, names):
        """Read the first metadata record and prefer response user messages."""
        file = _Transcript(path)
        sid = model = None
        responses = events = assistants = 0
        first = fallback = ""
        for record in file.read_jsonl_edges(self.target is None, require_meta=True):
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = record.get("type")
            if kind == "session_meta" and sid is None:
                sid = payload.get("id")
                if (
                    payload.get("thread_source") == "subagent"
                    or "subagent" in as_mapping(payload.get("source"))
                    or not _is_safe_id(sid)
                ):
                    return
                sid = sid.strip()
                file.cwd = payload.get("cwd")
                row = self.candidate("codex", sid, file.cwd, path, None)
            elif self.target:
                if kind == "turn_context":
                    model = _field(payload, "model") or model
                role, text = _codex_message(record, payload)
                if not text.strip():
                    continue
                if role == "user":
                    if kind == "response_item":
                        responses += 1
                        first = first or text
                    else:
                        events += 1
                        fallback = fallback or text
                elif kind == "response_item":
                    assistants += 1
        if sid:
            row.update(
                updated_ts=file.latest or _file_mtime_ts(path),
                title=preview_text(names.get(sid) or first or fallback),
                message_count=(responses or events) + assistants,
                model=model,
            )
            return row

    def opencode(self):
        """Join top-level sessions with message counts and last known models."""
        db = (
            Path(os.getenv("XDG_DATA_HOME") or "~/.local/share").expanduser()
            / "opencode/opencode.db"
        )
        if not db.is_file():
            return
        with closing(_open_sqlite_ro(db)) as con:
            rows = con.execute(
                "SELECT id,directory,title,time_created,time_updated FROM session "
                "WHERE coalesce(parent_id,'')='' AND time_archived IS NULL"
            ).fetchall()
            matched = []
            stats = {}
            for sid, cwd, title, created, updated in rows:
                if not _is_safe_id(sid):
                    continue
                with suppress(Refused):
                    ts = timestamp(updated, ms=True) or timestamp(created, ms=True)
                    ts = ts or _file_mtime_ts(db)
                    matched.append(self.candidate("opencode", sid, cwd, db, ts, title))
                    stats[sid] = {"message_count": 0, "model": None}
            if not matched:
                return
            with suppress(sqlite3.Error):
                for sid, raw in con.execute(
                    "SELECT session_id,data FROM message ORDER BY time_created,id"
                ).fetchall():
                    if row := stats.get(sid):
                        row["message_count"] += 1
                        if model := _opencode_model(_native_object(raw)):
                            row["model"] = model
        for row in matched:
            yield row | stats[row["session_id"]]

    def antigravity(self):
        """Expand each top-level conversation into unique local workspaces."""
        home = os.getenv("FLOTILLA_AGY_HOME") or "~/.gemini/antigravity-cli"
        root = (
            self.config.agy_home if self.config is not None else Path(home).expanduser()
        )
        db = root / "conversation_summaries.db"
        if not db.is_file():
            return
        with closing(_open_sqlite_ro(db)) as con:
            rows = con.execute("""SELECT conversation_id,title,preview,last_modified_time,step_count,workspace_uris
                FROM conversation_summaries WHERE coalesce(non_top_level,0)=0
                AND coalesce(parent_conversation_id,'')='' AND coalesce(spawner_conversation_id,'')=''
                AND coalesce(killed,0)=0""").fetchall()
        for sid, title, preview, modified, steps, raw in rows:
            if not _is_safe_id(sid):
                continue
            db = root / "conversations" / f"{sid}.db"
            uris = decode_native(raw)
            if not db.is_file() or not isinstance(uris, list):
                continue
            count = steps if type(steps) is int and steps >= 0 else 0
            seen = set()
            label = extract_text(title).strip() or preview
            for uri in uris:
                if not extract_text(uri).startswith("file://"):
                    continue
                parsed = urlsplit(uri)
                if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
                    continue
                with suppress(Refused):
                    ts = timestamp(modified) or _file_mtime_ts(db)
                    cwd = unquote(parsed.path)
                    row = self.candidate(
                        "antigravity", sid, cwd, root, ts, label, count
                    )
                    if row["path"] not in seen:
                        seen.add(row["path"])
                        yield row

    def scan(self, driver):
        """Run registered readers, tolerating inaccessible stores."""
        if driver is not None and driver not in IMPORT_DRIVERS:
            raise ValueError(f"unsupported import driver: {driver}")
        for name in IMPORT_DRIVERS if driver is None else (driver,):
            with suppress(OSError, sqlite3.Error):
                yield from _SCANNERS[name](self)


_SCANNERS = {
    "claude": DriverScanner.claude,
    "codex": DriverScanner.codex,
    "opencode": DriverScanner.opencode,
    "antigravity": DriverScanner.antigravity,
}
IMPORT_DRIVERS = tuple(_SCANNERS)


def discover_projects(
    server: Server | None = None,
    *,
    driver: str | None = None,
    query: str | None = None,
    config: Config | None = None,
) -> list[dict]:
    """Scan local native agent storage read-only and return project dicts sorted by (latest_ts desc, path asc)."""
    projects = {}
    seen = set()
    needle = extract_text(query).strip().casefold()
    if config is None and server is not None:
        config = server.config
    for item in DriverScanner(config).scan(driver):
        path = item["path"]
        key = path, item["driver"], item["session_id"]
        if key in seen or needle not in path.casefold():
            continue
        seen.add(key)
        if path not in projects:
            projects[path] = {
                "path": path,
                "exists": item["exists"],
                "drivers": set(),
                "session_count": 0,
                "latest_ts": None,
            }
        entry = projects[path]
        entry["drivers"].add(item["driver"])
        entry["session_count"] += 1
        entry["latest_ts"] = _max_ts(entry["latest_ts"], item["updated_ts"])
    for entry in projects.values():
        entry["drivers"] = sorted(entry["drivers"])
    return sorted(
        projects.values(), key=lambda row: (-_ts_epoch(row["latest_ts"]), row["path"])
    )


def import_holder(server: Server, driver: str, session_id: str) -> str | None:
    """Return the first sorted board session name owning (driver, session_id), or None."""
    from flotilla.drivers import DRIVERS

    sessions = server.log.board["sessions"]
    driver_cls = DRIVERS.get(driver)
    for name in sorted(sessions):
        session = sessions[name]
        if (session.get("driver") or session.get("agent")) != driver:
            continue
        sid = server.log.session_ids.get(name) or session.get("session_id")
        if sid and (
            sid == session_id
            or driver_cls
            and driver_cls.native_conversation(server.config.state, sid) == session_id
        ):
            return name
    return None


def discover_sessions(
    path: str,
    server: Server | None = None,
    *,
    driver: str | None = None,
    config: Config | None = None,
) -> dict:
    """Return discovered resumable native conversations for path."""
    canonical, exists = normalize_project_path(path)
    if config is None and server is not None:
        config = server.config
    sessions = list(DriverScanner(config, canonical, path).scan(driver))
    for row in sessions:
        del row["exists"], row["source"]
        row["already_imported_as"] = (
            import_holder(server, row["driver"], row["session_id"])
            if server is not None
            else None
        )
    sessions.sort(
        key=lambda row: (
            -_ts_epoch(row["updated_ts"]),
            row["driver"],
            row["session_id"],
        )
    )
    taken = server.log.board["sessions"] if server is not None else ()
    return {
        "path": canonical,
        "exists": exists,
        "suggested_name": suggest_session_name(canonical, taken),
        "sessions": sessions,
    }


def write_backfill_transcript(target: Path, entries: Iterable) -> bool:
    """Atomically populate a missing or empty transcript from native history."""
    with suppress(FileNotFoundError):
        if target.stat().st_size:
            return False
    try:
        records = []
        for kind, ts, content in entries:
            if isinstance(content, str):
                content = {"type": "text", "text": content}
            record = {"type": kind["role"], "timestamp": ts}
            if kind.pop("sequential", False):
                record["sequentialModelTime"] = True
            record["message"] = kind | {"content": [content]}
            records.append(record)
    except (OSError, sqlite3.Error):
        return False
    if not records:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records)
    atomic_write(target, payload, strict_cleanup=True)
    return True


def _assistant(message_id, **metadata):
    """Keep the native assistant ID or assign one for usage and turn grouping."""
    return dict(id=message_id or uuid.uuid4().hex, role="assistant", **metadata)


def _codex_entries(path):
    """Retain events only for roles without response messages."""
    model = "codex"
    ts = _file_mtime_ts(path)
    tagged = []
    responses = set()
    for record in file_records(path, native=True):
        ts = timestamp(record.get("timestamp")) or ts
        payload = as_mapping(record.get("payload"))
        if record.get("type") == "turn_context":
            model = _field(payload, "model") or model
        role, text = _codex_message(record, payload)
        if not text.strip():
            continue
        response = record.get("type") == "response_item"
        if response:
            responses.add(role)
        metadata = {"role": role}
        if role == "assistant":
            mid = extract_text(payload.get("id")) if response else ""
            metadata = _assistant(mid, model=model, sequential=True)
        tagged.append((response, (metadata, ts, text)))
    for response, entry in tagged:
        if response or entry[0]["role"] not in responses:
            yield entry


def backfill_codex_history(state: Path, session_id: str, rollout_path: Path) -> bool:
    """Backfill normalized messages from a Codex rollout."""
    return write_backfill_transcript(
        state / "codex" / f"{session_id}.jsonl", _codex_entries(rollout_path)
    )


def _opencode_entries(db_path, session_id):
    """Group ordered parts by message and preserve tool calls and results."""
    if not db_path.is_file():
        return
    with closing(_open_sqlite_ro(db_path)) as con:
        messages = con.execute(
            "SELECT id,time_created,data FROM message WHERE session_id=? ORDER BY time_created,id",
            (session_id,),
        ).fetchall()
        parts = {}
        with suppress(sqlite3.Error):
            rows = con.execute(
                "SELECT id,message_id,time_created,data FROM part WHERE session_id=? ORDER BY time_created,id",
                (session_id,),
            ).fetchall()
            for pid, mid, created, raw in rows:
                parts.setdefault(mid, []).append((pid, created, _native_object(raw)))
    for mid, created, raw in messages:
        data = _native_object(raw)
        role = data.get("role")
        if role not in ("user", "assistant"):
            continue
        ts = timestamp(created, ms=True) or now_ts()
        fallback = extract_text(data.get("text"))
        blocks = parts.get(mid, [])
        if role == "user":
            texts = [
                text
                for _, _, p in blocks
                if p.get("type") == "text"
                and not p.get("synthetic")
                and (text := extract_text(p.get("text")))
            ]
            if text := "\n".join(texts) or fallback:
                yield {"role": role}, ts, text
            continue
        model = _opencode_model(data)
        meta = {"model": model} if model else {}
        emitted = False
        for pid, part_created, part in blocks:
            when = timestamp(part_created, ms=True) or ts
            kind = part.get("type")
            text = extract_text(part.get("text"))
            if kind == "reasoning" and text.strip():
                content = {"type": "thinking", "thinking": text}
            elif kind == "text" and text and not part.get("synthetic"):
                content = text
            elif kind == "tool":
                call = extract_text(part.get("callID")) or pid or uuid.uuid4().hex
                state = as_mapping(part.get("state"))
                args = state.get("input")
                content = {
                    "type": "tool_use",
                    "id": call,
                    "name": extract_text(part.get("tool")) or "tool",
                    "input": {} if args is None else args,
                }
                pid = f"{mid}_{call}"
            else:
                continue
            emitted = True
            yield _assistant(pid, content=[], **meta), when, content
            if kind == "tool" and (
                state.get("status") in ("completed", "error")
                or "output" in state
                or "error" in state
            ):
                error = state.get("status") == "error"
                value = state.get("error" if error else "output")
                output = (
                    extract_text(value)
                    if value is None or isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False)
                )
                result = {
                    "type": "tool_result",
                    "tool_use_id": call,
                    "content": output,
                    "is_error": error,
                }
                yield {"role": "user"}, when, result
        if not emitted and fallback:
            yield _assistant(mid, content=[], **meta), ts, fallback


def backfill_opencode_history(state: Path, session_id: str, db_path: Path) -> bool:
    """Backfill OpenCode history from a read-only database."""
    return write_backfill_transcript(
        state / "opencode" / f"{session_id}.jsonl",
        _opencode_entries(db_path, session_id),
    )


async def import_session(
    server: Server,
    *,
    path: str,
    driver: str,
    session_id: str,
    name: str | None = None,
    workspace: str | None = None,
    summary: str | None = None,
    role: str | None = None,
    speaks_to: list[str] | None = None,
) -> dict:
    """Validate, backfill transcript if needed, and launch a resumed SDK session via Server.new."""
    canonical_path, exists = normalize_project_path(path)
    if not exists:
        raise Refused(f"path is not an existing directory: {canonical_path}")
    if driver not in IMPORT_DRIVERS:
        raise Refused(f"unsupported import driver: {driver}")
    if role is not None and role not in ROLES:
        raise Refused(f"role must be one of {', '.join(ROLES)}")
    if summary is not None and not isinstance(summary, str):
        raise Refused("summary must be text")
    cleaned_summary = summary_text(summary or "")

    scanner = DriverScanner(server.config, canonical_path, path)
    matches = (row for row in scanner.scan(driver) if row["session_id"] == session_id)
    verified = (
        await asyncio.to_thread(next, matches, None)
        if _is_safe_id(session_id)
        else None
    )
    if verified is None:
        raise Refused(
            f"conversation {session_id} not found for {driver} in {canonical_path}"
        )

    async with server.lock:
        if holder := import_holder(server, driver, session_id):
            raise Refused(
                f"conversation {session_id} is already on the board as {holder}"
            )
        board = server.log.board
        sessions = board["sessions"]
        if name is None or name == "":
            name = suggest_session_name(canonical_path, sessions)
        elif not NAME.fullmatch(name):
            raise Refused(NAME_RULE)
        elif name in sessions:
            raise Refused(f"the name {name} is taken")

        workspace_id = None if workspace == "" else workspace
        if workspace_id is not None and workspace_id not in board["workspaces"]:
            for key, ws in board["workspaces"].items():
                if ws.get("name") == workspace:
                    workspace_id = key
                    break
            else:
                raise Refused(f"unknown workspace {workspace}")
        source = verified["source"]
        state = server.config.state
        created = False
        backfill = {
            "codex": backfill_codex_history,
            "opencode": backfill_opencode_history,
        }
        if driver in backfill:
            created = await asyncio.to_thread(
                backfill[driver], state, session_id, source
            )
        elif driver == "antigravity":
            from flotilla.drivers import antigravity

            created = await antigravity.backfill_history(
                state, session_id, canonical_path, source
            )
        imported_from = {key: verified[key] for key in ("driver", "session_id", "path")}
        try:
            code, message = await server.new(
                name,
                canonical_path,
                None,
                speaks=speaks_to,
                role=role,
                driver=driver,
                resume_conversation=session_id,
                summary=cleaned_summary or None,
                workspace=workspace_id,
                imported_from=imported_from,
            )
            if code == 2:
                raise Refused(message.removeprefix("refused: "))
            if code != 0:
                raise Failed(message)
        except BaseException:
            if created:
                (state / driver / f"{session_id}.jsonl").unlink(missing_ok=True)
            raise
    return dict(ok=True, name=name, **imported_from, message=message)


def _choose_session(path, candidates, session_id):
    """Resolve a partial CLI selection or explain its ambiguity."""
    if session_id is not None:
        matches = [row for row in candidates if row["session_id"] == session_id]
        if not matches:
            raise Refused(f"conversation {session_id} not found in {path}")
        if len(matches) > 1:
            drivers = ", ".join(row["driver"] for row in matches)
            raise Refused(
                f"conversation {session_id} matches multiple drivers ({drivers}); rerun with --driver"
            )
        return matches[0]
    if not candidates:
        raise Refused(f"no resumable conversations found in {path}")
    available = [row for row in candidates if row["already_imported_as"] is None]
    if not available:
        if len(candidates) == 1:
            row = candidates[0]
            raise Refused(
                f"conversation {row['session_id']} is already on the board as {row['already_imported_as']}"
            )
        raise Refused(f"all resumable conversations in {path} are already on the board")
    if len(available) > 1:
        lines = [
            f"multiple resumable conversations found in {path}; rerun with --session-id:"
        ]
        for row in available:
            title = row["title"] or "Untitled conversation"
            lines.append(
                f"  {row['driver']}\t{row['session_id']}\t{row['updated_ts']}\t{title}"
            )
        raise Refused("\n".join(lines))
    return available[0]


async def cli_import(server: Server, request: dict) -> tuple[int, str]:
    """Resolve the CLI selection and translate import errors into exit codes."""
    try:
        driver = request.get("driver")
        session_id = request.get("session_id")
        if driver == "":
            driver = None
        if session_id == "":
            session_id = None
        if driver is not None and driver not in IMPORT_DRIVERS:
            raise Refused(f"unsupported import driver: {driver}")
        path, _ = normalize_project_path(request.get("path"))
        if driver is None or session_id is None:
            result = await asyncio.to_thread(
                discover_sessions, path, server, driver=driver
            )
            choice = _choose_session(path, result["sessions"], session_id)
            driver, session_id = choice["driver"], choice["session_id"]
        options = {key: request.get(key) for key in ("name", "workspace", "summary")}
        result = await import_session(
            server, path=path, driver=driver, session_id=session_id, **options
        )
        return 0, result["message"]
    except Refused as refusal:
        msg = str(refusal).removeprefix("refused: ")
        return 2, f"refused: {msg}"
    except Failed as failure:
        return 1, str(failure)
