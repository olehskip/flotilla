"""Normalize saved and live Antigravity transcripts for the board."""

import asyncio
import json
import math
import os
import re
import uuid
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote

from flotilla.drivers import antigravity
from flotilla.drivers import base as _base
from flotilla.drivers.agy_transcript import (
    item_id,
    planner_items,
    result_of,
    tool_name,
    transcript_path,
)
from flotilla.infra.jsonl import Tail
from flotilla.lifecycle.chat import ChatReader
from flotilla.lifecycle.doing import SubagentWatch, claude_context
from flotilla.lifecycle.transcripts import (
    Transcript,
)
from flotilla.log import now_ts as now
from flotilla.log import parse_ts
from flotilla.usage.usage import SYNTHETIC, UsageCounter

from .acp import _prompt_blocks
from .common import (
    WRITE_ERRORS,
    _as_mapping,
    _first_string,
    _summary_field,
    _write_atomic,
)
from .subagents import (
    _agy_brain_dirs,
    _db_stat_key,
    _descriptor_identity,
    _format_epoch_mtime,
    _is_finished_sig,
    _is_safe_agy_id,
    _read_db_sig_sync,
    _read_json_dict,
    _subagent_names,
)
from .usage import _step_tokens, _token_usage

ANCHOR_BYTES = 128

MAX_LINE_DEPTH = 200

REQUEST_START = "<USER_REQUEST>\n"
REQUEST_END = "\n</USER_REQUEST>"


def _assistant_record(
    ts: str, model: str | None, content: list[dict], *, message_id=None
) -> dict:
    record = _base.transcript_record(
        "assistant", ts, {"model": model or "antigravity", "content": content}
    )
    record["message"] = {"id": message_id or uuid.uuid4().hex, **record["message"]}
    return record


def _user_record(ts, content):
    return _base.transcript_record("user", ts, {"content": content})


def _user_text(ts, text):
    return _user_record(ts, [{"type": "text", "text": text}])


def _step_message_id(acp_sid: str | None, step: int) -> str:
    return f"agy_{acp_sid}_{step}"


def _usage_record(
    message_id: str,
    model: str | None,
    tokens: dict[str, int],
    context_fill: dict | None,
) -> dict:
    record = _assistant_record(now(), model, [], message_id=message_id)
    record["message"]["usage"] = _token_usage(tokens, context_fill)
    return dict(record, usageOnly=True, sequentialModelTime=False)


def _tool_result_record(ts: str, call_id: str, result_str: str, is_error: bool) -> dict:
    return _user_record(ts, [_base.result_block(call_id, result_str, is_error)])


def _write_jsonl_atomic(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records)
    _write_atomic(path, payload)


def _request_text(record):
    content = record.get("content")
    if not isinstance(content, str):
        return ""
    end = content.rfind(REQUEST_END)
    return (
        content[len(REQUEST_START) : end]
        if content.startswith(REQUEST_START) and end != -1
        else content
    )


def _history_prompt(record: dict) -> list[dict]:
    media = record.get("media")
    images = []
    for element in media if isinstance(media, list) else []:
        uri = _as_mapping(element).get("uri")
        if not isinstance(uri, str):
            continue
        path = (
            unquote(uri.removeprefix("file://")) if uri.startswith("file://") else uri
        )
        if not os.path.isabs(path) or not os.path.isfile(path):
            continue
        mime = element.get("mime_type")
        if not isinstance(mime, str) or not mime:
            mime = "application/octet-stream"
        with suppress(OSError):
            images.append((mime, Path(path).read_bytes()))
    return _prompt_blocks(_request_text(record), images)[1]


def _storable(value: object, depth: int = 0) -> object:
    if depth > MAX_LINE_DEPTH:
        raise ValueError("nested too deeply")
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, list):
        return [_storable(element, depth + 1) for element in value]
    if isinstance(value, dict):
        return {_storable(k): _storable(v, depth + 1) for k, v in value.items()}
    return value


def _steps(lines, last_step=-math.inf):
    for raw in lines:
        try:
            line = _storable(json.loads(raw))
        except (ValueError, RecursionError):
            continue
        step = line.get("step_index") if isinstance(line, dict) else None
        if type(step) is int and step > last_step:
            last_step = step
            yield step, line


def _step_time(value, fallback):
    if isinstance(value, str):
        with suppress(ValueError, OverflowError):
            return parse_ts(value)
    return fallback


def _step_results(open_calls, step, line, ts, *, subagent=False, completed=None):
    for call_id, due in list(open_calls.items()):
        if due == step and line.get("type") == "GENERIC":
            result, error = result_of(line)
            end = completed if subagent else ts
        elif due < step or (subagent and due == step):
            result, error, end = "ended", True, ts
        else:
            continue
        del open_calls[call_id]
        yield _tool_result_record(end, call_id, result, error)


def _planned_tools(calls, session_id, step, cwd, open_calls):
    for index, name, args in calls:
        call_id = item_id(session_id, step, index)
        open_calls[call_id] = step + 1 + index
        yield _base.tool_use(call_id, tool_name(name, args, cwd), args)[0]


def _history_records(lines: list[str], session_id: str, cwd: str) -> list[dict]:
    history: list[dict] = []
    open_calls: dict[str, int] = {}
    ts = now()
    for step, line in _steps(lines):
        ts = _step_time(line.get("created_at"), ts)
        history.extend(_step_results(open_calls, step, line, ts))
        if line.get("type") == "USER_INPUT" and (blocks := _history_prompt(line)):
            history.append(_user_record(ts, blocks))
        text, calls = planner_items(line)
        model = line.get("model") if isinstance(line.get("model"), str) else None
        if text:
            history.append(
                _assistant_record(ts, model, [{"type": "text", "text": text}])
            )
        tools = _planned_tools(calls, session_id, step, cwd, open_calls)
        history.extend(_assistant_record(ts, model, [block]) for block in tools)
    for call_id in open_calls:
        history.append(_tool_result_record(ts, call_id, "ended", True))
    return history


async def backfill_history(
    state: Path, session_id: str, cwd: str, agy_home: Path
) -> bool:
    """Write state/antigravity/<session_id>.jsonl, if empty or missing, from agy's transcript; True when it wrote."""
    jsonl_path = state / "antigravity" / f"{session_id}.jsonl"

    def write() -> bool:
        """Write the backfilled JSONL history once if empty or missing."""
        with suppress(FileNotFoundError):
            if jsonl_path.stat().st_size > 0:
                return False
        _, lines = Tail(transcript_path(agy_home, session_id)).read()
        history = _history_records(lines, session_id, cwd)
        if not history:
            return False
        _write_jsonl_atomic(jsonl_path, history)
        return True

    try:
        return await asyncio.to_thread(write)
    except WRITE_ERRORS:
        return False


_AGY_SYSTEM_MESSAGE_RE = re.compile(
    r"\[Message\]\s+timestamp=\S+\s+sender=(\S+)\s+priority=\S+\s+content=(.*)",
    re.DOTALL,
)
_AGY_CALL_ID_RE = re.compile(r"^agy_(.+)_(\d+)_(\d+)$")


def parse_agy_system_message(record: dict, sub_id: str) -> tuple[str, str] | None:
    """Parse a SYSTEM_MESSAGE line from agy's transcript_full.jsonl into ('user'|'notice', text), or None."""
    if not isinstance(record, dict) or record.get("source") == "SYSTEM_SDK":
        return None
    text = (
        _base.stripped(record.get("content")).removesuffix("</SYSTEM_MESSAGE>").rstrip()
    )
    match = _AGY_SYSTEM_MESSAGE_RE.search(text)
    if not match or not (body := match[2].strip()):
        return None
    if match[1] == "system" or (sub_id and match[1].startswith(f"{sub_id}/")):
        first = _first_string(body.splitlines())
        return ("notice", first) if first else None
    return "user", body


class AgySubagentTranscript:
    """Read-only incremental normalizer for an Antigravity subagent's transcript_full.jsonl."""

    def __init__(
        self, path: Path, sub_id: str, cwd: str = "", meta: dict | None = None
    ) -> None:
        self.tail, self.sub_id, self.cwd = Tail(path), sub_id, cwd
        self.meta = dict.fromkeys(
            (
                "agentType",
                "description",
                "spawnStepIndex",
                "started",
                "updated",
                "model",
                "context",
                "toolUseId",
            )
        )
        self.meta["finished"] = False
        if meta:
            self.meta.update(meta)
        self._reset_parser()

    def _reset_parser(self) -> None:
        self.usage, self.chat, self.watch = (
            UsageCounter(),
            ChatReader(),
            SubagentWatch(),
        )
        self._last_step, self._open_calls = -math.inf, {}
        self._last_ts = self._last_model = self._last_tok_usage = None
        self.meta.update(model=None, context=None)

    def _feed(self, record: dict) -> None:
        self.usage.add(record)
        self.chat.add(record, None)
        self.watch.add(record)

    def update(self, harness: Path | None) -> tuple[bool, list[dict]]:
        """Read newly appended transcript_full.jsonl lines and normalize them incrementally."""
        try:
            st = os.stat(self.tail.path)
        except OSError:
            return False, []
        if (
            self.tail.inode != 0
            and st.st_ino == self.tail.inode
            and st.st_size == self.tail.offset
        ):
            return False, []
        restarted, numbered = self.tail.read_lines()
        if restarted:
            self._reset_parser()
        for step, line in _steps((raw for _, raw in numbered), self._last_step):
            self._last_step = step
            kind = line.get("type")
            ts = _step_time(line.get("created_at"), self._last_ts)
            self._last_ts = (
                _step_time(line.get("completed_at"), ts) if kind == "GENERIC" else ts
            )
            for result in _step_results(
                self._open_calls, step, line, ts, subagent=True, completed=self._last_ts
            ):
                self._feed(result)
            if kind == "SYSTEM_MESSAGE" and (
                parsed := parse_agy_system_message(line, self.sub_id)
            ):
                category, text = parsed
                if category == "notice":
                    text = f"<task-notification><summary>{text}</summary></task-notification>"
                self._feed(_user_text(ts, text))
            elif kind == "USER_INPUT" and (text := _request_text(line)).strip():
                self._feed(_user_text(ts, text))
            elif kind in ("ERROR_MESSAGE", "PLANNER_RESPONSE") and (
                record := self._planner_record(step, line, ts)
            ):
                self._feed(record)
        self.meta["model"] = self._last_model
        self.meta["context"] = claude_context(self._last_tok_usage)
        return restarted or bool(numbered), []

    def _planner_record(self, step, line, ts):
        text, calls = planner_items(line)
        message_id = _step_message_id(self.sub_id, step)
        blocks = [{"type": "text", "text": text}] if text else []
        if line.get("type") == "ERROR_MESSAGE":
            return (
                _assistant_record(ts, SYNTHETIC, blocks, message_id=message_id)
                if text
                else None
            )
        self._last_model = _base.stripped(line.get("model")) or self._last_model
        if thinking := _base.stripped(line.get("thinking")):
            blocks.insert(0, {"type": "thinking", "thinking": thinking})
        blocks.extend(
            _planned_tools(calls, self.sub_id, step, self.cwd, self._open_calls)
        )
        tokens = _step_tokens(line)
        if not blocks and tokens is None:
            return None
        model = self._last_model or ("antigravity" if tokens is not None else SYNTHETIC)
        record = _assistant_record(ts, model, blocks, message_id=message_id)
        record["sequentialModelTime"] = True
        if tokens is not None:
            usage = record["message"]["usage"] = _token_usage(tokens)
            self._last_tok_usage = (model, usage)
            record["timestamp"] = (
                ts or self.meta.get("started") or "1970-01-01T00:00:00.000Z"
            )
        if self.cwd:
            record["cwd"] = self.cwd
        return record


_STEP_STATUSES = {
    state: state
    for state in ("completed", "in_progress", "skipped", "failed", "pending")
}
_STEP_STATUSES["done"] = "completed"


def _parse_update_steps_record(record: dict) -> list[dict] | None:
    if record.get("type") != "assistant" or record.get("usageOnly"):
        return None
    content = _as_mapping(record.get("message")).get("content")
    for block in reversed(content) if isinstance(content, list) else ():
        if (
            not isinstance(block, dict)
            or block.get("type") != "tool_use"
            or block.get("name") not in ("Run update_steps", "update_steps")
        ):
            continue
        steps = _as_mapping(block.get("input")).get("steps")
        if not isinstance(steps, list):
            continue
        parsed = []
        for step in steps:
            if isinstance(step, dict) and (title := _base.stripped(step.get("title"))):
                status = step.get("status")
                if isinstance(status, str) and status in _STEP_STATUSES:
                    parsed.append(
                        {
                            "id": str(len(parsed) + 1),
                            "subject": title,
                            "activeForm": None,
                            "status": _STEP_STATUSES[status],
                        }
                    )
        if parsed or not steps:
            return parsed
    return None


class AntigravityTranscripts(_base.NormalizedTranscripts):
    """Combine the lazily opened main transcript with delegate and native subagents."""

    def __init__(
        self,
        state: Path,
        session_id: str,
        delegates_id: str | None = None,
        agy_home: Path | None = None,
        cwd: str = "",
    ):
        super().__init__(None, state, delegates_id)
        self.session_id = session_id
        self.agy_home, self.cwd = agy_home, cwd
        self._main_chat = self._acp_sid = self._meta_stat_key = None
        self._sub_json_cache, self._sub_db_cache = {}, {}
        self._spawn_tool_ids, self._spawn_batches = {}, {}
        self._scanned_main_items, self._tasks = 0, []

    def _resolve_acp_sid(self) -> str | None:
        meta_path = self.state / "antigravity" / f"{self.session_id}.json"
        try:
            st = os.stat(meta_path)
        except OSError:
            return None
        stat_key = (st.st_mtime_ns, st.st_size)
        if stat_key != self._meta_stat_key:
            self._meta_stat_key = stat_key
            acp_sid = antigravity.AntigravityDriver.native_conversation(
                self.state, self.session_id
            )
            if acp_sid != self._acp_sid:
                self._acp_sid = acp_sid
                self._sub_json_cache.clear()
                self._sub_db_cache.clear()
        return self._acp_sid

    def _scan_main_spawn_ids(self) -> None:
        if self.main is None:
            return
        chat = self.main.chat
        if chat is not self._main_chat:
            if self._main_chat is not None:
                for sub in self.subagents.values():
                    if isinstance(sub, AgySubagentTranscript):
                        sub.meta["toolUseId"] = None
            self._main_chat = chat
            self._scanned_main_items = 0
            self._spawn_tool_ids.clear()
            self._spawn_batches.clear()
        items = chat.items
        while self._scanned_main_items < len(items):
            item = items[self._scanned_main_items]
            self._scanned_main_items += 1
            call_id = item.get("id")
            if (
                item.get("kind") != "tool"
                or not isinstance(call_id, str)
                or not (match := _AGY_CALL_ID_RE.match(call_id))
            ):
                continue
            planner_step, call_index = int(match[2]), int(match[3])
            batch = self._spawn_batches.setdefault(
                (match[1], planner_step), [call_index, None]
            )
            batch[0] = max(call_index, batch[0])
            if item.get("tool") in ("Run invoke_subagent", "invoke_subagent"):
                self._spawn_tool_ids[planner_step + 1 + call_index] = call_id
                batch[1] = batch[1] or call_id
            if batch[1]:
                for step_idx in range(planner_step + 1, planner_step + batch[0] + 2):
                    self._spawn_tool_ids.setdefault(step_idx, batch[1])

    def _finished(self, conv_dir, sub_id):
        db = conv_dir / f"{sub_id}.db"
        key = _db_stat_key(db, conv_dir / f"{sub_id}.db-wal")
        if key[0] is None:
            self._sub_db_cache.pop(sub_id, None)
            return _is_finished_sig(None)
        cached = self._sub_db_cache.get(sub_id)
        if cached is None or cached[0] != key:
            self._sub_db_cache[sub_id] = (
                key,
                _read_db_sig_sync(db, immutable_without_wal=True),
            )
        return _is_finished_sig(self._sub_db_cache[sub_id][1])

    def _update_native_subagents(self, delegate_ids: set[str]) -> bool:
        if self.agy_home is None or not _is_safe_agy_id(
            acp_sid := self._resolve_acp_sid()
        ):
            return False
        _, _, sub_dir, conv_dir = _agy_brain_dirs(self.agy_home, acp_sid)
        try:
            sub_names = _subagent_names(sub_dir)
        except OSError:
            return False

        changed = False
        seen = set(delegate_ids)
        for name in sub_names:
            path = sub_dir / name
            try:
                st = os.stat(path)
            except OSError:
                continue
            key = st.st_mtime_ns, st.st_size
            cached = self._sub_json_cache.get(name)
            if cached is None or cached[0] != key:
                self._sub_json_cache[name] = (
                    key,
                    _read_json_dict(path),
                    _format_epoch_mtime(st.st_mtime),
                )
            _, data, updated = self._sub_json_cache[name]
            if data is None or (
                data.get("conversationId") is not None
                and not isinstance(data["conversationId"], str)
            ):
                continue
            sub_id, state = _descriptor_identity(path, data)
            if not _is_safe_agy_id(sub_id) or sub_id in seen:
                continue
            sub = self.subagents.get(sub_id)
            if sub is not None and not isinstance(sub, AgySubagentTranscript):
                continue
            seen.add(sub_id)
            descriptor, spawn = (
                data.get("subagentDescriptor"),
                data.get("spawnStepIndex"),
            )
            step = spawn if type(spawn) is int else None
            killed = state == "SUBAGENT_STATE_KILLED"
            finished = killed or self._finished(conv_dir, sub_id)
            if sub is None:
                sub = self.subagents[sub_id] = AgySubagentTranscript(
                    transcript_path(self.agy_home, sub_id), sub_id, cwd=self.cwd
                )
                changed = True
            sub.meta.update(
                agentType=_summary_field(descriptor, ("typeName",)),
                description=_summary_field(descriptor, ("role",)),
                finished=finished,
                killed=killed,
                spawnStepIndex=step,
                updated=updated,
            )
            if sub.meta["started"] is None:
                sub.meta["started"] = updated
            if sub.meta.get("toolUseId") is None:
                sub.meta["toolUseId"] = self._spawn_tool_ids.get(step)
            changed |= sub.update(None)[0]
        return changed

    def _update_main(self):
        """Capture the latest checklist and spawn IDs before reading children."""
        path = self.state / "antigravity" / f"{self.session_id}.jsonl"
        changed, messages = False, []
        if self.main is None and path.exists():
            self.main = Transcript(path, main=True)
        if self.main is not None:
            staged = self._tasks

            def on_record(record=None):
                nonlocal staged
                if record is None:
                    staged = []
                elif (steps := _parse_update_steps_record(record)) is not None:
                    staged = steps

            changed, messages = self.main.update(
                None, on_record=on_record, on_restart=on_record
            )
            self._tasks = staged
        self._scan_main_spawn_ids()
        return changed, messages

    def tasks(self) -> list[dict]:
        """Return a copy of the latest update_steps checklist from the main transcript."""
        return [dict(task) for task in self._tasks]


class _LiveTranscript:
    """agy's transcript of a live session, read-only: each read gives the new lines of a higher step."""

    def __init__(self, path: Path, acp_sid: str):
        self.path, self.acp_sid = path, acp_sid
        self.offset, self.step = 0, -math.inf
        # The end of what was read, which tells a cut or replaced file from one that grew.
        self.last_read = b""
        self.history_unread = False

    def skip_history(self) -> list[dict]:
        """Skip history now or on the next readable poll if the file is temporarily inaccessible."""
        try:
            return self._read_new()
        except FileNotFoundError:
            return []
        except OSError:
            self.history_unread = True
            return []

    def read(self) -> list[dict]:
        """Return the new records, none while the file can't be read."""
        try:
            new = self._read_new()
        except OSError:
            return []
        if self.history_unread:
            self.history_unread = False
            return []
        return new

    def _read_new(self) -> list[dict]:
        with self.path.open("rb") as file:
            file.seek(self.offset - len(self.last_read))
            if file.read(len(self.last_read)) != self.last_read:
                self.offset, self.last_read = 0, b""
                file.seek(0)
            data = file.read()
        complete = data[: data.rfind(b"\n") + 1]
        self.offset += len(complete)
        self.last_read = (self.last_read + complete[-ANCHOR_BYTES:])[-ANCHOR_BYTES:]
        new = []
        for step, record in _steps(
            complete.decode("utf-8", errors="replace").split("\n"), self.step
        ):
            self.step = step
            new.append(record)
        return new
