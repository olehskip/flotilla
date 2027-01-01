"""Reconcile streamed ACP output with planner steps and tool results."""

import asyncio
import json
import math
import re
import time
import uuid
from bisect import bisect_left
from dataclasses import dataclass
from itertools import accumulate

from flotilla.drivers import antigravity as settings
from flotilla.drivers import base as _base
from flotilla.drivers.agy_transcript import item_id, planner_items, result_of, tool_name
from flotilla.infra.jsonl import file_records, records
from flotilla.log import now_ts as now

from .acp import (
    TERMINAL_STATUSES,
    WARNING_LINE,
    _tool_outcome,
    extract_warning_error,
)
from .common import _as_mapping, _first_string
from .transcripts import _usage_record, _user_record
from .usage import _step_tokens, _usage_delta

NO_INPUT_KEY = "{}"


@dataclass(eq=False, slots=True)
class _Call:
    """One call, from the live stream, from the transcript or from both."""

    id: str
    input_key: str | None
    # The step of its result line, once its planner line was read.
    result_step: int | None = None
    open: bool = True
    closed_at: float = 0.0
    # An unmatched live call can match a line until this turn ends.
    until_turn: int = 0
    # A call shown from the transcript can match agy's replay until then; inf until that prompt is sent.
    replay_until: float = 0.0

    def matches_live(self, started: float) -> bool:
        """Return whether a live call that started then can be this call shown from the transcript."""
        deadline = max(self.closed_at + settings.IDLE_FLUSH_SECONDS, self.replay_until)
        return self.open or started <= deadline


@dataclass(eq=False, slots=True)
class _Origin:
    """The occurrence that a text, or a part of one still to be matched, comes from."""

    text: str
    live: bool = False
    until_turn: int = 0
    shown_at: float = 0.0
    replay_until: float = 0.0
    warned: bool = False

    def matches_live(self, started: float) -> bool:
        """Return whether a live text that started then can be this text shown from the transcript."""
        return started <= max(
            self.shown_at + settings.IDLE_FLUSH_SECONDS, self.replay_until
        )


class _Text:
    """A text as compared: without whitespace, knowing where each character stands in the raw one."""

    def __init__(self, raw: str, origin: _Origin, breaks: set[int] | None = None):
        self.raw, self.origin, self.breaks = raw, origin, breaks or set()
        self.positions = [i for i, char in enumerate(raw) if not char.isspace()]
        self.compact = "".join(raw.split())
        self.warnings = [m.span(1) for m in WARNING_LINE.finditer(raw)]
        cuts = {0, len(raw)} | {m.end() for m in re.finditer("\n", raw)}
        # A chunk glued on without a space is the next message; with one, a ⚠ line goes on.
        cuts |= {
            i
            for i in self.breaks
            if not self.in_warning(i)
            or not any(char.isspace() for char in raw[i - 1 : i + 1])
        }
        self.cuts = {bisect_left(self.positions, i) for i in cuts}

    def in_warning(self, i: int) -> bool:
        """Return whether raw position i is inside a ⚠ line, after its start."""
        return any(start < i < end for start, end in self.warnings)

    def can_share(self, start: int, end: int) -> bool:
        """Return whether the part between two compact positions can be a whole text of the other source."""
        if self.origin.live:
            return start in self.cuts and end in self.cuts
        # A live text can only be a cut-short start of a transcript text, never a piece from inside it.
        return start == 0

    def cut_at_joins(self, others: list["_Text"]) -> None:
        """Make cuts where texts of the other source, one after another, are the whole of this one."""
        for first in range(len(others)):
            at, joins = 0, []
            for other in others[first:]:
                if not self.compact.startswith(other.compact, at):
                    break
                at += len(other.compact)
                if at == len(self.compact):
                    self.cuts.update(joins)
                    self.breaks.update(self.positions[join] for join in joins)
                    return
                joins.append(at)

    def part(self, start: int, end: int) -> "_Text | None":
        """Return the text between two compact positions, None when that is empty."""
        if start >= end:
            return None
        first, after = self.positions[start], self.positions[end - 1] + 1
        breaks = {i - first for i in self.breaks if first <= i < after}
        return _Text(self.raw[first:after], self.origin, breaks)


def _common_part(text: _Text, other: _Text) -> tuple[int, int, int, int] | None:
    mine, theirs = text.compact, other.compact
    if mine == theirs:
        return 0, 0, 0, len(mine)
    text_is_longer = len(mine) > len(theirs)
    longer, shorter = (text, other) if text_is_longer else (other, text)
    size = len(shorter.compact)
    at = longer.compact.find(shorter.compact)
    while at >= 0:
        if longer.can_share(at, at + size):
            rank = 2 if at else 1
            return (rank, at, 0, size) if text_is_longer else (rank, 0, at, size)
        at = longer.compact.find(shorter.compact, at + 1)
    return None


def _match_text(text: _Text, unmatched: list[_Text]) -> list[_Text | _Origin]:
    if not text.compact:
        return [text]
    found = None
    for index, other in enumerate(unmatched):
        if common := _common_part(text, other):
            rank, start, other_start, size = common
            key = (rank, -size, index, start, other_start)
            found = key if found is None or key < found else found
            if rank == 0:
                break
    if found is None:
        return [text]
    _, negative_size, index, start, other_start = found
    size, other = -negative_size, unmatched[index]
    left = (
        other.part(0, other_start),
        other.part(other_start + size, len(other.compact)),
    )
    unmatched[index : index + 1] = [part for part in left if part is not None]
    parts: list[_Text | _Origin] = []
    if before := text.part(0, start):
        parts += _match_text(before, unmatched)
    parts.append(other.origin)
    if after := text.part(start + size, len(text.compact)):
        parts += _match_text(after, unmatched)
    return parts


def _live_text(chunks: list[str]) -> _Text:
    raw = "".join(chunks)
    breaks = set(accumulate(len(chunk) for chunk in chunks[:-1]))
    return _Text(raw, _Origin(raw, live=True), breaks)


def _input_key(value: object) -> str:
    return json.dumps(value, sort_keys=True)


class _Stream:
    """Reconcile streamed ACP output with planner steps and tool results."""

    def _poll_transcript(self) -> None:
        """Hold transcript records until the current live text ends or a later item arrives."""
        new = self._take_records()
        if not new:
            return
        chunks = []
        items = (
            [planner_items(record) for record in new]
            if self._thought_parts or self._text_parts
            else ()
        )
        if self._thought_parts and any(text or calls for text, calls in items):
            self._flush_thinking()
        if self._text_parts:
            buffered = _live_text(self._text_parts)
            streamed = [
                position
                for position, (text, _) in enumerate(items)
                if text and _common_part(_Text(text, _Origin(text)), buffered)
            ]
            if streamed:
                first, final = streamed[0], streamed[-1]
                text_over = items[final][1] or any(
                    text or calls for text, calls in items[final + 1 :]
                )
                if not text_over:
                    self._held_records = new[first:]
                    self._show(new[:first])
                    return
                chunks = self._take_chunks()
        last, _ = self._show(new, chunks)
        self._raise_warning(last)

    def _take_records(self) -> list[dict]:
        held, self._held_records = self._held_records, []
        fresh = self._transcript.read() if self._transcript else []
        self._record_step_usage(fresh)
        return held + fresh

    async def _read_step_usage(self, *, record=True):
        """Prime delegate history or account for new steps and late context."""
        if self._step_tail is None:
            return
        _, lines = await asyncio.to_thread(self._step_tail.read)
        self._record_step_usage(records(lines, native=True), record=record)
        if (
            record
            and self.context is not None
            and self.context != self._written_context
        ):
            fallback = (f"agy_{self.native_session_id}_context", self.active_model, {})
            self._append_usage(*(self._last_step or fallback))

    def _step_counts(self, step):
        """Select the owning prompt, skipping delegate history and repeated steps."""
        if not self.policy.interactive:
            if step in self._counted_steps:
                return None
            self._counted_steps.add(step)
            return self._turn_step_tokens
        superseded = self._superseded_rpcs.values()
        for rpc in superseded:
            if rpc.parked_max_idx >= 0 and step <= rpc.parked_max_idx:
                return rpc.step_tokens
        target = (
            self._ending_rpc
            or self._active_rpc
            or self._parked_rpc
            or next(reversed(superseded), None)
        )
        return target.step_tokens if target else self._turn_step_tokens

    def _record_step_usage(self, records, *, record=True):
        """Count each planner step once, including steps covered by earlier ACP totals."""
        for line in records:
            tokens = _step_tokens(line)
            if tokens is None or type(step := line.get("step_index")) is not int:
                continue
            counts = self._step_counts(step)
            if counts is None or not record:
                continue
            counts.update(tokens)
            if self.policy.interactive:
                sid = (
                    self._transcript.acp_sid
                    if self._transcript
                    else self._acp_session_id
                )
                for key, value in tokens.items():
                    taken = min(value, self._usage_surplus[key])
                    self._usage_surplus[key] -= taken
                    tokens[key] -= taken
            else:
                sid = self.native_session_id
            model = line.get("model")
            if not isinstance(model, str) or not model:
                model = self.active_model
            self._last_step = item_id(sid, step), model, tokens
            self._append_usage(*self._last_step)

    def _record_turn_usage(self, counted, reported, measured):
        """Write the remainder once, reserving surplus only for live transcript polling."""
        beyond = _usage_delta(reported, counted, measured)
        if not any(beyond.values()) and (
            self.policy.interactive or self.context is None
        ):
            return
        if self.policy.interactive:
            self._usage_surplus.update(beyond)
        self._append_usage(uuid.uuid4().hex, self.active_model, beyond)

    def _record_missed_step_usage(self, acp_sid: str, history: list[dict]) -> None:
        """Catch up after restart only if this session already has a recorded usage step."""
        pattern = re.compile(rf"agy_{re.escape(acp_sid)}_(\d+)")
        last = -1
        for record in file_records(self._state_path(".jsonl")):
            if record.get("usageOnly"):
                mid = _as_mapping(record.get("message")).get("id")
                if isinstance(mid, str) and (match := pattern.fullmatch(mid)):
                    last = max(last, int(match[1]))
        if last >= 0:
            self._record_step_usage(r for r in history if r["step_index"] > last)

    def _take_chunks(self) -> list[str]:
        chunks, self._text_parts = self._text_parts, []
        return chunks

    def _show(
        self,
        new: list[dict],
        chunks: list[str] | None = None,
        *,
        bg_steps: frozenset[int] = frozenset(),
        close_open_as_bg: bool = False,
    ) -> tuple[_Origin | None, bool]:
        """Merge live and recorded items in order, returning the last text and whether it streamed."""
        items = [(record, *planner_items(record)) for record in new]
        lines = {
            record["step_index"]: _Text(text, _Origin(text))
            for record, text, _ in items
            if text
        }
        texts = list(lines.values())
        block: list[_Text] = []
        block_last: tuple[_Origin | None, bool] = (None, False)
        if chunks:
            self._block_index += 1
            self.emit({"type": "block_end"})
            block, block_last = self._match_live_text(chunks, texts)
        block_origins = {piece.origin for piece in block}
        for other in self._live_texts:
            other.cut_at_joins(texts)
        # Exact matches of the whole read go first, so a prefix can't take another line's text.
        exact = {}
        for step, line in lines.items():
            if match := next(
                (other for other in self._live_texts if other.compact == line.compact),
                None,
            ):
                exact[step] = match.origin
                self._live_texts.remove(match)

        def _close_remaining_bg() -> None:
            for open_call in list(self._open_calls):
                if open_call.result_step is not None:
                    self._calls_by_result_step.pop(open_call.result_step, None)
                self._close_call(open_call, "running in background", False)

        last = (None, False)
        block_shown = False
        # A final text can follow running tools whose results will arrive out of turn.
        final_tool = len(items)
        if close_open_as_bg:
            final_tool = -1
            for i, (row, _, calls) in enumerate(items):
                if calls or row.get("type") == "GENERIC":
                    final_tool = i
        for item_idx, (record, text, calls) in enumerate(items):
            step = record["step_index"]
            self._take_result(record, bg_steps)
            if text:
                if item_idx > final_tool and self._open_calls:
                    _close_remaining_bg()
                line = lines[step]
                for part in (
                    [exact[step]]
                    if step in exact
                    else _match_text(line, self._live_texts)
                ):
                    if isinstance(part, _Text):
                        self._show_line_text(part)
                        last = (line.origin, False)
                        continue
                    line.origin.warned |= part.warned
                    if part not in block_origins:
                        last = (None, False)
                        continue
                    if not block_shown:
                        self._emit_live_text(block)
                        block_shown = True
                    last = block_last
            for index, name, args in calls:
                self._take_planned_call(step, index, name, args)
                last = (None, False)
        if close_open_as_bg and self._open_calls:
            _close_remaining_bg()
        if chunks and not block_shown:
            self._emit_live_text(block)
            last = block_last
        return last

    def _match_live_text(
        self, chunks: list[str], lines: list[_Text]
    ) -> tuple[list[_Text], tuple[_Origin, bool]]:
        live = _live_text(chunks)
        started = self._text_started
        self._shown_texts = [
            text for text in self._shown_texts if text.origin.matches_live(started)
        ]
        live.cut_at_joins(self._shown_texts + lines)
        in_read = any(line.compact == live.compact for line in lines)
        shown = any(text.compact == live.compact for text in self._shown_texts)
        # Its own line in this read wins over a prefix shown earlier.
        parts = (
            [live] if in_read and not shown else _match_text(live, self._shown_texts)
        )
        new: list[_Text] = []
        for part in parts:
            if isinstance(part, _Text):
                part.origin = _Origin(part.raw, live=True, until_turn=self._turns + 1)
                new.append(part)
                if part.compact:
                    self._live_texts.append(part)
            else:
                # The rest of a text whose stream began in time may follow at any time before the next replay ends.
                part.replay_until = math.inf
        last = parts[-1]
        return new, (last.origin if isinstance(last, _Text) else last, True)

    def _emit_live_text(self, block: list[_Text]) -> None:
        for piece in block:
            self._publish_assistant(*_base.text_block("assistant", piece.raw))

    def _show_line_text(self, piece: _Text) -> None:
        piece.origin.shown_at = time.monotonic()
        piece.origin.replay_until = 0.0 if self._prompted else math.inf
        self._shown_texts.append(piece)
        index = self._block_index
        self._block_index += 1
        self._emit_delta(index, piece.raw)
        self.emit({"type": "block_end"})
        self._publish_assistant(*_base.text_block("assistant", piece.raw))

    def _take_result(self, record: dict, bg_steps: frozenset[int]) -> None:
        step = record["step_index"]
        for passed in sorted(s for s in self._calls_by_result_step if s < step):
            call = self._calls_by_result_step.pop(passed)
            background = passed in bg_steps
            self._close_call(
                call, "running in background" if background else "ended", not background
            )
        if (
            record.get("type") == "GENERIC"
            and step in self._calls_by_result_step
            and isinstance(record.get("content"), str | None)
        ):
            self._close_call(self._calls_by_result_step.pop(step), *result_of(record))

    def _take_planned_call(self, step: int, index: int, name: str, args: dict) -> None:
        assert self.config is not None and self._transcript is not None
        key = _input_key(args)
        call = next(
            (c for c in self._live_calls if (c.input_key or NO_INPUT_KEY) == key), None
        )
        if call is not None:
            self._live_calls.remove(call)
        else:
            call = _Call(item_id(self._transcript.acp_sid, step, index), key)
            call.replay_until = 0.0 if self._prompted else math.inf
            self._open_calls.append(call)
            self._shown_calls.append(call)
            self._publish_assistant(
                *_base.tool_use(call.id, tool_name(name, args, self.config.cwd), args)
            )
        call.result_step = step + 1 + index
        self._calls_by_result_step[call.result_step] = call

    def _raise_warning(self, last: _Origin | None) -> None:
        if (
            last is not None
            and not last.warned
            and (warning := extract_warning_error(last.text)) is not None
        ):
            last.warned = True
            self._emit_turn_error(warning)

    def _publish_assistant(self, block, message):
        """Publish a live block and save it under the same timestamp."""
        ts = now()
        self._emit_message(ts=ts, **message)
        self._append_assistant(ts, [block])

    def _flush_thinking(self) -> None:
        if not self._thought_parts:
            return
        text = "".join(self._thought_parts).strip()
        self._thought_parts.clear()
        if self.policy.interactive:
            self._block_index += 1
            self.emit({"type": "block_end"})
        if text:
            block, message = _base.text_block("assistant", text, "thinking")
            if self.policy.interactive:
                self._publish_assistant(block, message)
            else:
                self._append_assistant(now(), [block])

    def _flush_text(self) -> tuple[_Origin | None, bool]:
        """Reconcile live output or save delegated thoughts privately."""
        self._flush_thinking()
        if self.policy.interactive:
            return self._show(self._take_records(), self._take_chunks())
        text = "".join(self._take_chunks())
        if text.strip():
            self._publish_assistant(*_base.text_block("assistant", text))
        return None, False

    def _activity(self):
        self._last_update_mono = time.monotonic()
        self._activity_seq += 1

    def _note_update(self, kind):
        self._activity()
        if self._prompted and kind in (
            "agent_message_chunk",
            "agent_thought_chunk",
            "tool_call",
        ):
            self.finish_startup_input()

    def _can_unpark(self):
        return (
            self._parked_rpc is not None
            and not self._parked_rpc.interrupted
            and not self._pending_prompts
        )

    def _receive_chunk(self, kind, chunk):
        thinking = kind == "agent_thought_chunk"
        parts = self._thought_parts if thinking else self._text_parts
        if self.policy.interactive and self._parked_rpc is not None:
            if not self._can_unpark():
                return
            self._unpark_to_busy("model")
        if thinking and self._text_parts:
            self._flush_text()
        elif not parts:
            self._flush_thinking()
            if self.policy.interactive:
                self._show(self._take_records())
                if not thinking:
                    self._text_started = time.monotonic()
        if not self.policy.interactive:
            if not thinking:
                self._answer.append(chunk)
            parts.append(chunk)
            return
        if not self._tool_running():
            self.set_status(True, "model")
        self._emit_delta(self._block_index, chunk, "thinking" if thinking else "text")
        parts.append(chunk)
        self._schedule_idle_flush()

    def _handle_tool_update(self, update, call_id, update_kind):
        names = [update.get(key) for key in ("title", "name", "tool", "kind")]
        if not self.policy.interactive:
            return self._delegate_handle_tool_update(update, call_id, names)
        status = update.get("status")
        raw_input = update.get("rawInput", update.get("input"))
        key = None if raw_input is None else _input_key(raw_input)
        call = next(
            (
                known
                for known in reversed(self._calls_by_live_id.get(call_id, []))
                if key is None or known.input_key in (None, key)
            ),
            None,
        )
        pending = status == "pending" and call is None
        pending_name, pending_input = self._pending_tools.get(call_id, (None, None))
        name = _first_string([*names, pending_name], "tool")
        if self._parked_rpc is not None:
            if update_kind != "tool_call":
                if status in TERMINAL_STATUSES and call is not None and call.open:
                    self._close_call(call, *_tool_outcome(update))
                return
            if not self._can_unpark():
                return
            if pending:
                self._unpark_to_busy("preparing", detail=name)
            else:
                self._unpark_to_busy("tool")
        if raw_input is None and pending_input is not None:
            raw_input, key = pending_input, _input_key(pending_input)
        first = call is None
        unseen = (
            call_id not in self._pending_tools
            if pending
            else first or call_id not in self._turn_seen_tools
        )
        if not pending:
            self._pending_tools.pop(call_id, None)
        # A text before a call ends there, and any update is activity after a warning.
        if (
            unseen
            or self._thought_parts
            or extract_warning_error("".join(self._text_parts))
        ):
            self._flush_text()
        if pending:
            self._pending_tools[call_id] = (name, raw_input)
            if not self._tool_running():
                self.set_status(True, "preparing", name)
            self._schedule_idle_flush()
            return
        created = False
        if call is None:
            call = self._take_shown_call(key or NO_INPUT_KEY)
            if call is None:
                created = True
                call = _Call(call_id, key, until_turn=self._turns + 1)
                self._open_calls.append(call)
                self._live_calls.append(call)
            self._calls_by_live_id.setdefault(call_id, []).append(call)
        elif call.input_key is None:
            call.input_key = key
        self._turn_seen_tools.add(call_id)
        if unseen and (call.open or (first and self._in_turn)):
            self.set_status(True, "tool")
        if created:
            self._publish_assistant(
                *_base.tool_use(call_id, name, {} if raw_input is None else raw_input)
            )
        if status in TERMINAL_STATUSES:
            self._close_call(call, *_tool_outcome(update))
            if not self._tool_running():
                if self._pending_tools:
                    next_name = next(reversed(self._pending_tools.values()))[0]
                    self.set_status(True, "preparing", next_name)
                elif self._in_turn:
                    self.set_status(True, "model")
        self._schedule_idle_flush()

    def _delegate_handle_tool_update(self, update, call_id, names):
        """Remember the first identity for access checks and None for finished calls."""
        self._turn_made_tool_call = True
        self._flush_text()
        if call_id not in self._delegate_calls:
            name = next(filter(None, names), "tool")
            self._delegate_calls[call_id] = (
                str(update.get("name") or update.get("tool") or name),
                str(update.get("kind") or ""),
            )
            raw_input = update.get(
                "rawInput", update.get("args") or update.get("input") or {}
            )
            self._publish_assistant(*_base.tool_use(call_id, name, raw_input))
        identity = self._delegate_calls[call_id]
        if identity:
            name, kind = identity
            if (name and not update.get("name")) or (kind and not update.get("kind")):
                update = dict(
                    update,
                    name=update.get("name") or name,
                    kind=update.get("kind") or kind,
                )
        self._files_changed.update(_base.acp_edited_paths(update, self.policy.cwd))
        violation = self._on_tool_check(update)
        if violation is not None and self._violation_error is None:
            self._violation_error = violation
            asyncio.create_task(self.cancel())
        if identity and update.get("status") in TERMINAL_STATUSES:
            self._delegate_calls[call_id] = None
            self._close_tool(call_id, *_tool_outcome(update))

    def _take_shown_call(self, key: str) -> _Call | None:
        started = time.monotonic()
        self._shown_calls = [c for c in self._shown_calls if c.matches_live(started)]
        call = next((c for c in self._shown_calls if c.input_key == key), None)
        if call is not None:
            self._shown_calls.remove(call)
        return call

    def _tool_running(self) -> bool:
        return any(
            self._calls_by_live_id[call_id][-1].open
            for call_id in self._turn_seen_tools
        )

    def _close_open_tools(self, reason: str, *, listed=False) -> None:
        """Leave calls with a predicted result step open until the session ends."""
        for call in self._open_calls.copy():
            if listed or call.result_step is None:
                self._close_call(call, reason, True)

    def _close_call(self, call: _Call, result_str: str, is_error: bool) -> None:
        if not call.open:
            return
        call.open = False
        call.closed_at = time.monotonic()
        self._open_calls.remove(call)
        self._close_tool(call.id, result_str, is_error)

    def _close_tool(self, call_id: str, result_str: str, is_error: bool) -> None:
        ts = now()
        block, message = _base.tool_result(call_id, result_str, is_error)
        self._emit_message(ts=ts, **message)
        self._append_jsonl(_user_record(ts, [block]))

    def _append_usage(
        self, message_id: str, model: str | None, tokens: dict[str, int]
    ) -> None:
        self._append_jsonl(
            _usage_record(message_id, model or self.active_model, tokens, self.context)
        )
        self._written_context = self.context
