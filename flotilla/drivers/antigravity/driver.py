"""Run Antigravity sessions and coordinate ACP turn state."""

import asyncio
import math
import shutil
import time
from collections import Counter, deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import takewhile
from pathlib import Path
from typing import ClassVar

from flotilla.drivers import antigravity as settings
from flotilla.drivers import base as _base
from flotilla.drivers.agy_transcript import planner_items, transcript_path
from flotilla.drivers.base import (
    Driver,
    DriverError,
    NativeAutoCompactOptions,
    SessionConfig,
    peer_block,
    provider_turn_error,
)
from flotilla.infra.jsonl import Tail, file_records
from flotilla.lifecycle.doing import MAIN_THREAD
from flotilla.log import now_ts as now

from .acp import (
    AcpResponseError,
    _AcpSession,
    _commit_now,
    _OnDelivery,
    _prompt_blocks,
    _turn_error,
    extract_warning_error,
)
from .background import (
    COMMAND_FINISHED_WAKE_PROMPT,
    EMPTY_ANSWER_WAKE_PROMPT,
    _Background,
)
from .common import WRITE_ERRORS, _agy_home
from .permissions import _Permissions, _SpawnApproval
from .snapshots import _Snapshots
from .stream import _Call, _Origin, _Stream
from .subagents import (
    STEP_STATUS_DONE,
    STEP_TYPE_PLANNER_RESPONSE,
    _ParentDbState,
    _snapshot_active_step_ids_sync,
    _WakeState,
)
from .transcripts import (
    AntigravityTranscripts,
    _assistant_record,
    _LiveTranscript,
    _user_record,
    _user_text,
)
from .usage import (
    _USAGE_KEYS,
    _normalize_acp_usage,
    _reported_usage,
    agy_quota_rate_limit,
    probe_agy_usage,
)


@dataclass(eq=False, slots=True)
class _ActiveRpc:
    req_id: object
    future: asyncio.Future
    step_tokens: Counter[str]
    interrupted: bool = False
    parked_max_idx: int = -1
    was_parked: bool = False


class AntigravityDriver(
    _Snapshots, _Permissions, _Stream, _Background, _AcpSession, Driver
):
    """Run an interactive or delegated Antigravity conversation over ACP."""

    name = "antigravity"
    DISPLAY_NAME = "Antigravity"
    PROCESS_NAMES = ("agy",)
    RATE_LIMIT_PREFIX = "agy_"
    DELEGATE_SUPPORTED = True
    DELEGATE_USAGE_PROBE = staticmethod(probe_agy_usage)
    PROMPT_CACHE_TTL_SECONDS: ClassVar[int | None] = 300
    NATIVE_AUTO_COMPACT: ClassVar[NativeAutoCompactOptions] = {
        "modes": ("default", "custom"),
        "unit": "percent",
        "maximum": 100,
        "integer": True,
    }
    CAPABILITIES: ClassVar[dict[str, bool]] = {
        "streaming": True,
        "peer_input": True,
        "images": True,
        "questions": True,
        "subagents": True,
        "native_spawn": True,
        "delegates": True,
        "interrupt": True,
        "set_model": True,
        "usage_left": True,
        "thinking": False,
        "compaction": False,
        "snapshots": True,
        "fork": True,
        # ACP has no request to move a running call to the background.
        "background_tool": False,
    }

    @classmethod
    def is_weekly(cls, key: str) -> bool:
        return key.startswith(cls.RATE_LIMIT_PREFIX) and key.endswith("_weekly")

    @classmethod
    def limit_matches_model(cls, key: str, model: str | None) -> bool:
        model = model.lower() if isinstance(model, str) else ""
        if key.startswith("agy_gemini_argon_"):
            return "argon" in model
        if key.startswith("agy_gemini_"):
            return "gemini" in model and "argon" not in model
        if key.startswith("agy_3p_"):
            return bool(model) and "gemini" not in model
        return True

    @classmethod
    def resume_metadata(cls, session_id: str, model: str | None) -> dict:
        return {"acp_session_id": session_id, "model": model}

    @classmethod
    def delegate_acp_id(cls, native_id: str | None) -> str | None:
        return native_id

    def __init__(self, emit, **options):
        _AcpSession.__init__(self)
        on_permission = options.pop("on_permission", None)
        on_tool_check = options.pop("on_tool_check", None)
        if "acp_session_id" in options:
            options["native_session_id"] = options.pop("acp_session_id")
        Driver.__init__(self, emit, **options)
        self._wake = _WakeState()
        self._active_rpc = None
        if not self.policy.interactive:
            self._reset_stream()
            self.active_model = self.model
            self._on_permission = on_permission or self.policy.decide
            self._on_tool_check = on_tool_check or self.policy.violation
            self._agy_home = _agy_home()
            self._timed_out = False
            self._violation_error = self._unexpected_exit_error = None
            self._midturn_user_injected = False
            self._turn_made_tool_call = False
            self._thinking = False
            self._delegate_calls: dict[str, tuple[str, str] | None] = {}
            self._preexisting_active_steps, self._counted_steps = set(), set()
            self._step_tail = None
            return

        self.config: SessionConfig | None = None
        self._worker_task = self._usage_task = self._usage_proc = None
        self._usage_pending = False
        self._idle_flush_task = self._db_watch_task = self._usage_poll_task = None
        self._pending_prompts: deque[tuple[list[dict], list[dict], bool, bool]] = (
            deque()
        )
        self._queue_event = asyncio.Event()
        self._reset_turn_state()
        self._turn_gen = 0
        self._text_started = 0.0
        self._poll_failures: list[Exception] | None = None
        self._agy_home: Path | None = None
        self._last_reload_work = self._last_oob_work = 0
        self._bg_tasks: list[dict] = []
        self._bg_scan_lock = asyncio.Lock()
        self._running_subagents: list[str] = []
        self._held_subagents: dict[str, list[tuple[str, str]]] = {}
        self._accepted_subagent_sends: dict[str, str] = {}
        self._stopping_subagents: set[str] = set()
        self._queued_forwards: list[tuple[str, list[dict]]] = []
        self._bg_first_seen: dict[str, str] = {}
        self._preexisting_bg_steps: frozenset[tuple[int, str]] = frozenset()
        self._parked_rpc = self._parked_oob_grace_rpc = self._ending_rpc = None
        self._superseded_rpcs: dict[object, _ActiveRpc] = {}
        self._park_event, self._unpark_event = asyncio.Event(), asyncio.Event()
        self._spawn_approvals: deque[_SpawnApproval] = deque(maxlen=32)
        self._guardrail_reasons: dict[str, tuple[str, float]] = {}
        self._guardrail_reason_fifo: deque[tuple[str, float]] = deque(maxlen=32)

    def _reset_stream(self):
        """Start a fresh stream with no buffered chunks or reported context."""
        self._in_turn = self._interrupted_turn = False
        self._text_parts: list[str] = []
        self._last_step = self._written_context = self.context = None
        self._turn_step_tokens = Counter(dict.fromkeys(_USAGE_KEYS, 0))

    def _reset_turn_state(self):
        """Reset stream matching, accounting and permissions when opening a session."""
        self._reset_stream()
        self.phase_detail = self.active_model = self._append_sha256 = None
        self._started = self._stopping = False
        self._block_index = 0
        self._turn_seen_tools: set[str] = set()
        self._transcript: _LiveTranscript | None = None
        # Hold records until the current streamed text ends.
        self._held_records: list[dict] = []
        self._turns = 0
        self._prompted = False
        self._open_calls: list[_Call] = []
        self._calls_by_live_id: dict[str, list[_Call]] = {}
        self._calls_by_result_step: dict[int, _Call] = {}
        self._pending_tools: dict[str, tuple[str, object]] = {}
        self._live_calls, self._shown_calls = [], []
        self._live_texts, self._shown_texts = [], []
        self._last_db_max_idx = self._turn_start_max_idx = self._parked_max_idx = -1
        self._last_update_mono: float = 0.0
        self._activity_seq: int = 0
        # Late steps consume the surplus already reported by a completed turn.
        self._usage_surplus = Counter()
        self._open_permissions: dict[str, dict] = {}
        self._seen_permission_ids: set[str] = set()
        self._permission_seq = 0

    @classmethod
    def chat_source(
        cls,
        claude_home: Path,
        session_id: str,
        state: Path | None = None,
        *,
        agy_home: Path | None = None,
        cwd: str = "",
    ) -> AntigravityTranscripts:
        if state is None:
            raise ValueError("state is required for antigravity chat_source")
        return AntigravityTranscripts(state, session_id, agy_home=agy_home, cwd=cwd)

    def _append_jsonl(self, record: dict) -> None:
        if not self.policy.interactive:
            self._append_delegate_record(record)
            return
        if self.config is None:
            return
        path = self._state_path(".jsonl", self.config)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _base.append_record(path, record)
        except WRITE_ERRORS as error:
            # Once the session ends, a failed write must keep neither the process nor the runner from ending.
            if self._stopping or self._proc is None:
                return
            if self._poll_failures is None:
                raise
            # A poll shows the rest of its read and reports the failure when it is done.
            self._poll_failures.append(error)

    def _append_assistant(self, ts: str, content: list[dict]) -> None:
        self._append_jsonl(_assistant_record(ts, self.active_model, content))

    def _record_model(self, model: str) -> None:
        self._append_jsonl(
            {
                "type": "api-request",
                "timestamp": now(),
                "querySource": MAIN_THREAD,
                "params": {"model": model},
            }
        )

    def _emit_turn_error(self, text: str, *, provider_response: bool = False) -> None:
        error = provider_turn_error(text, trusted=provider_response)
        event = agy_quota_rate_limit(text, datetime.now(UTC))
        if event is not None:
            if provider_response:
                error["provider_quota"] = {
                    "window": event["rate_limit_type"],
                    "resets_at": event["resets_at"],
                }
            self._emit_rate_limits([event], live=provider_response)
        self.emit(error)

    async def start_session(self, prompt: str) -> tuple[str, str | None]:
        """Spawn agy acp, start or load the ACP session, apply mode/model, and log the prompt."""
        if self._cancelled_by_stop or self._timed_out:
            raise DriverError("antigravity delegate run cancelled before start")
        self._violation_error = None
        self._answer.clear()
        self._text_parts.clear()
        self._delegate_calls.clear()
        self._files_changed.clear()
        try:
            config = self._delegate_config(self.run_id or "1")
            acp_sid, start_res, _ = await self._open_session(
                config, self.native_session_id
            )
            self._acp_session_id = self.native_session_id = acp_sid
            acp_mode = {"read": "plan", "edit": "accept-edits"}.get(self.policy.access)
            if acp_mode is not None:
                await self._rpc(
                    "session/set_mode", {"sessionId": acp_sid, "modeId": acp_mode}
                )
            selected, _, _, _ = await self._select_model(
                acp_sid, start_res, config.model, force=config.resume
            )
            self.active_model = selected or self.active_model
            if self._on_session_id is not None:
                self._on_session_id(acp_sid, self.active_model)

            self._append_user_message(prompt)
            return acp_sid, self.active_model
        except BaseException:
            await self._close_acp_process()
            raise

    async def start(self, config: SessionConfig) -> None:
        saved_acp_id, saved_model, fork_append_pending, saved_append_sha256 = (
            self._load_meta(config) if config.resume else (None, None, False, None)
        )

        if shutil.which("agy") is None:
            raise DriverError("agy is not on PATH")

        self.config = config
        self._agy_home = _agy_home()
        self._reset_turn_state()
        self._acp_session_id = None
        self._pending.clear()
        self._stderr_lines.clear()
        self._clear_guardrail_reasons()
        self._wake = _WakeState()
        self._last_reload_work = self._last_oob_work = 0
        self._bg_first_seen.clear()
        self._preexisting_bg_steps = frozenset()
        self._parked_oob_grace_rpc = None
        self._consume_rpc_futures()
        self._park_event.clear()
        self._unpark_event.clear()
        if self._bg_tasks or self._running_subagents:
            self._clear_bg_tasks(emit_reload_zero=True)
        self.drain_queued_inputs()
        if saved_acp_id is not None:
            self._transcript = _LiveTranscript(
                transcript_path(self._agy_home, saved_acp_id), saved_acp_id
            )
            history = await asyncio.to_thread(self._transcript.skip_history)
            self._record_missed_step_usage(saved_acp_id, history)

        try:
            acp_session_id, result, applied_append_sha256 = await self._open_session(
                config, saved_acp_id, fork_append_pending, saved_append_sha256
            )
            if fork_append_pending:
                if acp_session_id != saved_acp_id:
                    raise DriverError(
                        "Antigravity did not resume the cloned conversation"
                    )
                self._save_meta(
                    config,
                    acp_session_id,
                    saved_model,
                    append_sha256=applied_append_sha256,
                )

            self._acp_session_id = acp_session_id
            if acp_session_id != saved_acp_id:
                self._transcript = _LiveTranscript(
                    transcript_path(self._agy_home, acp_session_id), acp_session_id
                )
            target = (config.model or saved_model) if config.resume else config.model
            active_model, changed, models, current = await self._select_model(
                acp_session_id, result, target
            )

            has_model = any(
                record.get("type") == "api-request"
                and record.get("querySource") == MAIN_THREAD
                for record in file_records(self._state_path(".jsonl", config))
            )
            self.active_model = active_model
            self._save_meta(
                config,
                acp_session_id,
                active_model,
                append_sha256=applied_append_sha256,
            )
            if active_model and (not config.resume or not has_model or changed):
                self._record_model(active_model)
            if not config.handoff:
                self.emit_models(
                    models.get("availableModels"),
                    id_key="modelId",
                    name_key="name",
                    default=current,
                    default_known=not config.resume,
                )
        except BaseException as error:
            await self._cleanup_process()
            if isinstance(error, Exception) and not isinstance(error, DriverError):
                raise DriverError(str(error)) from error
            raise

        await self._snapshot_startup()
        self._started = True
        self._worker_task = asyncio.create_task(self._prompt_loop())
        self._db_watch_task = asyncio.create_task(self._db_watch_loop())
        self._usage_poll_task = asyncio.create_task(self._usage_poll_loop())
        self.busy, self.phase = False, "idle"
        self._emit_status(False, "idle", None)
        self._schedule_usage_refresh()

    async def resume(self, session_ref: str) -> None:
        if self.config is None:
            raise DriverError("antigravity session has not been started")
        if (
            self._in_turn
            or self.busy
            or self._open_permissions
            or self._parked_rpc is not None
        ):
            with suppress(DriverError):
                await self.interrupt()
        await super().resume(session_ref)

    async def send(
        self, text: str, images: list[tuple[str, bytes]], ref: str | None = None
    ) -> None:
        self._require_running()
        acp_blocks, jsonl_blocks = _prompt_blocks(text, images)
        if not acp_blocks:
            return
        self._put_input((acp_blocks, jsonl_blocks, True, not images), "user", ref)

    async def send_with_ref(
        self, text: str, images: list[tuple[str, bytes]], ref: str | None
    ) -> None:
        await self.send(text, images, ref)

    async def peer(self, text: str, meta: dict) -> None:
        self._require_running()
        formatted = peer_block(text, meta)
        block = [{"type": "text", "text": formatted}]
        kind, ref = (
            ("peer", meta["id"]) if "from" in meta and "id" in meta else ("alert", None)
        )
        self._put_input((block, block, True, True), kind, ref)

    async def cancel(self) -> None:
        """Send ACP session/cancel for the active delegate turn."""
        if self._session_alive():
            with suppress(DriverError, OSError):
                await self._cancel_prompt()

    @property
    def _aborted(self) -> bool:
        """Distinguish a forced stop from normal process cleanup."""
        return (
            self._cancelled_by_stop
            or self._timed_out
            or self._violation_error is not None
        )

    @property
    def is_stopping(self) -> bool:
        """Return True once the delegate run has started stopping, timed out, or hit a policy violation."""
        return self._stopping or (not self.policy.interactive and self._aborted)

    async def stop_run(self) -> None:
        """Cancel any active turn as a user stop and tear down the ACP subprocess."""
        self._cancelled_by_stop = True
        self._stopping = True
        self._stop_event.set()
        await self.cancel()
        await self._close_acp_process()

    async def interrupt(self) -> None:
        self._require_running()
        active = self._active_rpc is not None or self._in_turn
        if active:
            self._interrupted_turn = True
            if self._active_rpc is not None:
                self._active_rpc.interrupted = True
        elif self._parked_rpc is not None:
            self._parked_rpc.interrupted = True
            self._parked_oob_grace_rpc = None
            self._turn_gen += 1
        if (
            active or self._parked_rpc is not None
        ) and self._acp_session_id is not None:
            await self._cancel_prompt()
        await self._cancel_open_permissions()

    async def stop(self) -> None:
        async with self._hook_delivery:
            self._stopping = True
        in_turn = self._in_turn
        self._cancel_idle_flush()
        self._cancel_db_watch()
        await self._cancel_open_permissions()
        if (worker := self._worker_task) is not None:
            worker.cancel()
            await self._await_cancelled_task(worker, "_worker_task")
        await self._close_session(
            before_close=None if in_turn else self._flush_forwards
        )
        await self._cleanup_process()
        self._pending_tools.clear()
        self._clear_bg_tasks(emit_reload_zero=True)
        if self._started:
            self._end_session(in_turn, "cancelled" if in_turn else "ended", "ended")
        self.set_status(False, "idle")

    async def set_model(self, model: str) -> None:
        self._require_running()
        assert self.config is not None and self._acp_session_id is not None
        await self._rpc(
            "session/set_model", {"sessionId": self._acp_session_id, "modelId": model}
        )
        self.config = replace(self.config, model=model)
        self.active_model = model
        self._save_meta(self.config, self._acp_session_id, model)
        self._record_model(model)

    def _put_input(
        self,
        prompt: tuple[list[dict], list[dict], bool, bool],
        kind: str,
        ref: str | None,
    ) -> None:
        self._cancel_idle_flush()
        if prompt[2]:
            self._turn_gen += 1
        self._pending_prompts.append(prompt)
        self._queued_inputs.append({"kind": kind, "ref": ref})
        self._queue_event.set()
        self._emit_input_queue()
        if self.phase == "idle":
            self.set_status(True, "model")

    def _append_user_message(self, text: str, *, wake=False) -> None:
        """Mark internal prompts so only actual user messages appear in chat."""
        record = _user_text(now(), text)
        if wake:
            record["internalWake"] = True
        self._append_jsonl(record)

    def _inject_delegate_input(self) -> dict:
        if not self._in_turn or self.is_stopping or not self._user_queue:
            return {}
        items = list(self._user_queue)
        self._user_queue.clear()
        self._user_wake_event.clear()
        self._flush_text()
        for _, text in items:
            self._append_user_message(text)
        self._answer.clear()
        self._midturn_user_injected = True
        self._ack_inputs(items)
        return {"injectSteps": [{"userMessage": text} for _, text in items]}

    def _ack_inputs(self, items):
        if ids := [send_id for send_id, _ in items if send_id]:
            self.emit({"type": "subagent_delivered", "ids": ids})

    def _handle_pre_invocation(
        self, payload: dict, on_delivery: _OnDelivery = _commit_now
    ) -> dict:
        agent_id = payload.get("conversationId")
        if (
            self.policy.interactive
            and agent_id in self._running_subagents
            and not self._stopping
        ):
            if agent_id in self._stopping_subagents:
                return {
                    "injectSteps": [
                        {
                            "errorMessage": {
                                "userMessage": "Stopped by user from flotilla board."
                            }
                        }
                    ],
                    "terminationBehavior": "terminate",
                }
            messages = self._take_subagent_messages(agent_id, on_delivery)
            return (
                {"injectSteps": [{"userMessage": text} for text in messages]}
                if messages
                else {}
            )
        if not self._acp_session_id or agent_id != self._acp_session_id:
            return {}
        if not self.policy.interactive:
            return self._inject_delegate_input()
        if (
            not self._in_turn
            or self._interrupted_turn
            or (self._active_rpc is not None and self._active_rpc.interrupted)
            or self._stopping
        ):
            return {}
        consumed = list(takewhile(lambda prompt: prompt[3], self._pending_prompts))
        if not consumed:
            return {}
        inject_steps = []
        for blocks, *_ in consumed:
            texts = (
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            inject_steps.append({"userMessage": "\n".join(texts)})

        def commit() -> None:
            if self._text_parts:
                self._flush_text()
            for acp_blocks, jsonl_blocks, _, _ in consumed:
                if self._pending_prompts and self._pending_prompts[0][0] is acp_blocks:
                    self._pending_prompts.popleft()
                    self._queued_inputs.pop(0)
                self._ack_forward(acp_blocks)
                self._append_jsonl(_user_record(now(), jsonl_blocks))
            if not self._pending_prompts:
                self._queue_event.clear()
            self._activity()
            self._turn_start_max_idx = max(
                self._turn_start_max_idx, self._last_db_max_idx
            )
            self._turn_gen += 1
            self._emit_input_queue()

        on_delivery(commit)
        return {"injectSteps": inject_steps}

    def drain_queued_inputs(self) -> list[dict]:
        """Drop and return unstarted queued inputs before interrupting or stopping for a switch."""
        self._pending_prompts.clear()
        self._queue_event.clear()
        return super().drain_queued_inputs()

    def _running(self):
        return not self._stopping and self._proc is not None

    def _require_running(self) -> None:
        if self._stopping or not self._session_alive():
            raise DriverError("antigravity session is not running")

    def _cancel_session_work(self):
        self._consume_rpc_futures()
        self._cancel_usage_refresh()
        self._cancel_idle_flush()
        self._cancel_db_watch()

    async def _handle_unexpected_exit(
        self, proc: asyncio.subprocess.Process, detail: str
    ) -> None:
        await super()._handle_unexpected_exit(proc, detail)
        if self.policy.interactive:
            await self._stop_background_tasks()

    def _on_disconnect(self, detail):
        if not self.policy.interactive:
            if not self._stopping and not self._cancelled_by_stop:
                self._unexpected_exit_error = detail
            self._stop_event.set()
            self._fail_pending(DriverError(detail))
            return
        self._cancel_session_work()
        if self._worker_task is not None:
            self._worker_task.cancel()
        self._pending_tools.clear()
        started = self._started
        self._clear_open_permissions()
        if started:
            self._end_session(True, detail, detail)
            self._in_turn = self._interrupted_turn = False
        self._clear_bg_tasks(emit_reload_zero=True)
        if started:
            self.emit({"type": "error", "text": detail, "ended": True})
            self.set_status(False, "idle")

    def _end_session(self, record_text: bool, unlisted: str, listed: str) -> None:
        self._started = False
        new = self._take_records()
        chunks = self._take_chunks()
        if chunks and not record_text:
            streamed = "".join("".join(chunks).split())
            written = "".join("".join(planner_items(r)[0].split()) for r in new)
            if not streamed or streamed not in written:
                chunks = []
        self._show(new, chunks)
        self._close_open_tools(unlisted)
        self._close_matching_calls(list(self._open_calls), listed)
        self._turn_seen_tools.clear()

    async def _cleanup_process(self) -> None:
        self._in_turn = self._interrupted_turn = False
        self._cancel_session_work()
        await self._close_acp_process(close_session=False)
        self._consume_rpc_futures()
        await self._stop_background_tasks()

    async def _stop_background_tasks(self) -> None:
        for cancel, attrs in (
            (self._cancel_idle_flush, ("_idle_flush_task",)),
            (self._cancel_db_watch, ("_db_watch_task", "_usage_poll_task")),
            (self._cancel_usage_refresh, ("_usage_task",)),
        ):
            tasks = [(getattr(self, attr), attr) for attr in attrs]
            cancel()
            for task, attr in tasks:
                await self._await_cancelled_task(task, attr)

    async def _prompt_loop(self) -> None:
        while True:
            if not self._pending_prompts:
                parked = self._parked_rpc
                if parked is not None and self.busy:
                    self.set_status(False, "idle")
                self._queue_event.clear()
                if self._pending_prompts:
                    continue
                if parked is None:
                    await self._queue_event.wait()
                    continue
                if not parked.future.done():
                    await _base.wait_events(
                        self._queue_event, self._unpark_event, future=parked.future
                    )
                if self._parked_rpc is parked and parked.future.done():
                    self._parked_rpc = self._parked_oob_grace_rpc = None
                    if parked.future.cancelled():
                        self._pending.pop(parked.req_id, None)
                    else:
                        await self._await_turn_rpc(parked, skip_idle_if_queued=True)
                elif self._unpark_event.is_set() and self._active_rpc is not None:
                    self._unpark_event.clear()
                    await self._guard_turn(self._await_turn_rpc(self._active_rpc))
                continue
            async with self._hook_delivery:
                if not self._pending_prompts:
                    continue
                self._supersede_parked_rpc()
                acp_blocks, jsonl_blocks, snapshot_subagents, _ = (
                    self._pending_prompts.popleft()
                )
                self._input_started()
                if not self._pending_prompts:
                    self._queue_event.clear()
            await self._guard_turn(
                self._run_interactive_turn(
                    acp_blocks, jsonl_blocks, snapshot_subagents=snapshot_subagents
                )
            )

    async def _guard_turn(self, turn):
        try:
            await turn
        except (DriverError, OSError) as error:
            self._active_rpc = None
            self._in_turn = self._interrupted_turn = False
            self._turn_gen += 1
            if self._running():
                self.finish_startup_input(str(error))
                self._emit_turn_error(str(error))
            self.set_status(False, "idle")

    def _rpc_error(self, error, interrupted):
        if not self._running() or (interrupted and isinstance(error, DriverError)):
            return None, False
        return str(error), isinstance(error, AcpResponseError)

    def _supersede_parked_rpc(self) -> None:
        rpc = self._parked_rpc
        if rpc is None:
            return
        self._parked_rpc = self._parked_oob_grace_rpc = None
        self._superseded_rpcs[rpc.req_id] = rpc
        rpc.future.add_done_callback(
            lambda _fut, done_rpc=rpc: self._on_superseded_rpc_done(done_rpc)
        )

    def _on_superseded_rpc_done(self, rpc: _ActiveRpc) -> None:
        self._pending.pop(rpc.req_id, None)
        try:
            if (
                rpc.future.cancelled()
                or rpc.future.exception() is not None
                or not self._running()
            ):
                return
            with suppress(*WRITE_ERRORS):
                if self._transcript is not None and (fresh := self._transcript.read()):
                    self._record_step_usage(fresh)
                    self._held_records.extend(fresh)
                self._record_turn_usage(
                    rpc.step_tokens, *_reported_usage(rpc.future.result())
                )
        finally:
            self._superseded_rpcs.pop(rpc.req_id, None)

    def _park_turn(
        self,
        db_state: _ParentDbState | None,
        active_bg: list[tuple[int, dict, bool]],
        running_subs: dict[str, int],
        seq_before: int,
    ) -> None:
        """Park only after a quiet, completed planner step following the background work."""
        rpc = self._active_rpc
        if (
            not self._prompted
            or rpc is None
            or rpc.future.done()
            or rpc.interrupted
            or self._interrupted_turn
            or self._open_permissions
            or (self.config and self.config.handoff)
            or self._activity_seq != seq_before
        ):
            return
        if db_state is None or db_state.active_non_bg or not db_state.latest_non_bg:
            return
        if not running_subs and all(daemon for _, _, daemon in active_bg):
            return
        latest_idx, latest_type, latest_status = db_state.latest_non_bg
        if (latest_type, latest_status) != (
            STEP_TYPE_PLANNER_RESPONSE,
            STEP_STATUS_DONE,
        ):
            return
        bg_steps = {idx for idx, _, _ in active_bg}
        spawns = running_subs.values()
        if latest_idx <= max([self._turn_start_max_idx, *bg_steps, *spawns]):
            return
        settle = min(settings.PARK_SETTLE_SECONDS, settings.DB_POLL_SECONDS)
        settled = time.monotonic() - self._last_update_mono >= settle
        if not settled:
            return
        bg_steps.update(idx for idx in spawns if idx >= 0)
        with self._capture_writes(report=True):
            last, _ = self._show(
                self._take_records(),
                self._take_chunks(),
                bg_steps=frozenset(bg_steps),
                close_open_as_bg=True,
            )
        self._raise_warning(last)
        self._clear_turn_tools()
        rpc.parked_max_idx, rpc.was_parked = db_state.max_idx, True
        self._parked_rpc, self._active_rpc, self._parked_oob_grace_rpc = rpc, None, None
        self._parked_max_idx = latest_idx
        self._in_turn = self._prompted = self._interrupted_turn = False
        self._turn_gen += 1
        self._finish_status(None, False, True)
        self._unpark_event.clear()
        self._park_event.set()

    def _unpark_to_busy(self, phase: str, detail: str | None = None) -> None:
        rpc = self._parked_rpc
        if rpc is None:
            return
        self._parked_rpc = self._parked_oob_grace_rpc = None
        self._active_rpc = rpc
        self._in_turn = self._prompted = True
        self._interrupted_turn = rpc.interrupted
        self._turn_start_max_idx = max(self._turn_start_max_idx, self._parked_max_idx)
        self._turn_gen += 1
        self._activity()
        self._cancel_idle_flush()
        self._park_event.clear()
        self.set_status(True, phase, detail)
        self._unpark_event.set()

    async def _await_turn_rpc(
        self, rpc: _ActiveRpc, *, skip_idle_if_queued=False
    ) -> None:
        """Finish a foreground or previously parked prompt unless it parks again."""
        result, turn_error, provider_response = None, None, False
        try:
            while not rpc.future.done():
                self._park_event.clear()
                if self._parked_rpc is rpc:
                    return
                if self._unpark_event.is_set() and self._active_rpc is rpc:
                    self._unpark_event.clear()
                # Cancelling the park waiter must not swallow a concurrent stop.
                await _base.wait_events(self._park_event, future=rpc.future)
            if self._parked_rpc is not rpc:
                result = rpc.future.result()
        except (DriverError, OSError) as error:
            turn_error, provider_response = self._rpc_error(error, rpc.interrupted)
        finally:
            if self._parked_rpc is rpc:
                self._park_event.clear()
            else:
                if self._active_rpc is rpc:
                    self._active_rpc = None
                self._release_rpc(rpc.req_id, rpc.future)
                if self._running():
                    await self._end_turn(
                        result,
                        turn_error,
                        rpc=rpc,
                        provider_response=provider_response,
                        skip_idle_if_queued=skip_idle_if_queued,
                    )

    async def _run_turn(self, prompt: str, timeout_seconds: float) -> dict:
        """Wait for background work, retry empty answers and account for unrecorded tokens."""
        started_mono = time.monotonic()
        deadline = started_mono + timeout_seconds
        result = turn_error = None
        last_answer = status_note = ""
        retried = child_wait = False
        tokens, measured_reads = Counter(_normalize_acp_usage(None)), False
        self._turn_step_tokens = Counter()
        steps_done, steps_task = asyncio.Event(), None
        self._stop_event.clear()
        self._unexpected_exit_error = None
        self._wake = _WakeState()
        self._preexisting_active_steps.clear()

        async def _run_await_deadline(coro) -> object | None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                coro.close()
                self._timed_out = True
                return None
            task = asyncio.create_task(coro)
            try:
                done, _ = await asyncio.wait({task}, timeout=rem)
                if done:
                    return task.result()
                self._timed_out = True
                await self.cancel()
                with suppress(TimeoutError, asyncio.CancelledError, DriverError):
                    return await asyncio.wait_for(task, settings.STOP_TIMEOUT)
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError, DriverError):
                        await task

        async def _ensure_started() -> str | None:
            if self._acp_session_id is None or self._proc is None:
                started = await _run_await_deadline(self.start_session(prompt))
                if self._timed_out or started is None:
                    return None
                acp_sid = self._acp_session_id
                assert acp_sid is not None
                await self._snapshot_oob(acp_sid)
                self._preexisting_active_steps = await _active_steps(acp_sid)
                self._step_tail = Tail(transcript_path(self._agy_home, acp_sid))
                await self._read_step_usage(record=False)
            return self._acp_session_id

        async def _poll_step_usage() -> None:
            while not steps_done.is_set():
                await self._read_step_usage()
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        steps_done.wait(), timeout=settings.DB_POLL_SECONDS
                    )

        async def _active_steps(sid):
            return await asyncio.to_thread(
                _snapshot_active_step_ids_sync, self._agy_home, sid
            )

        def _set_status_note(note: str) -> None:
            nonlocal status_note
            if note or note != status_note:
                status_note = note
                self._append_jsonl(
                    {"type": "child_wait_status", "note": note, "timestamp": now()}
                )

        def _reset_answer(*, queued=False):
            """Start a new answer after queued or mid-turn user input."""
            nonlocal last_answer, retried, child_wait
            if queued or self._midturn_user_injected:
                self._midturn_user_injected = False
                last_answer = ""
                retried = child_wait = False
                _set_status_note("")

        try:
            acp_sid = await _ensure_started()
            if acp_sid is not None:
                steps_task = asyncio.create_task(_poll_step_usage())
            current_prompt = prompt
            child_wake_prev_steps: frozenset[int] = frozenset()

            while (
                acp_sid is not None
                and not self._timed_out
                and not self._cancelled_by_stop
            ):
                self._turn_made_tool_call, self._in_turn = False, True
                try:
                    result = await _run_await_deadline(
                        self._prompt_text(acp_sid, current_prompt)
                    )
                finally:
                    self._in_turn = False
                self._flush_text()
                _reset_answer()
                reported, measured = _reported_usage(result)
                measured_reads |= measured
                tokens.update(reported)
                cur_answer = "".join(self._answer).strip()
                self._answer.clear()
                made_tool_calls = self._turn_made_tool_call
                if not child_wait and cur_answer:
                    last_answer = cur_answer
                    _set_status_note("")
                if not self._aborted:
                    turn_error, _ = _turn_error(result, cur_answer)
                if self._aborted or turn_error is not None:
                    if child_wait and cur_answer:
                        _set_status_note(cur_answer)
                    break
                expect_waiting, wake = False, None
                if child_wait:
                    sig, oob, _, child = await self._scan_async_work(
                        acp_sid, getattr(self._proc, "pid", None)
                    )
                    new_steps = await _active_steps(acp_sid) - child_wake_prev_steps
                    still_running = sig is not None and sig[2] > 0 and bool(child)
                    expect_waiting = still_running or bool(new_steps) or oob.any_running
                    answered = (
                        made_tool_calls and bool(cur_answer) and not still_running
                    )
                    if answered:
                        last_answer = cur_answer
                    if cur_answer or not expect_waiting:
                        _set_status_note("" if answered else cur_answer)
                    if not expect_waiting and not (
                        made_tool_calls and not (cur_answer or last_answer)
                    ):
                        wake = self._apply_oob_scan(oob)
                        if not answered and not wake:
                            wake = COMMAND_FINISHED_WAKE_PROMPT
                        elif not wake and not self._user_queue:
                            break
                child_wait = False
                if wake is None:
                    wake, next_child_wait = await self._wait_for_async_work(
                        acp_sid,
                        deadline,
                        has_answer=bool(last_answer),
                        turn_timeout=timeout_seconds,
                        expect_waiting=expect_waiting,
                    )
                    if self._cancelled_by_stop or self._timed_out:
                        break
                    if self._stopping or self._proc is None:
                        if self._unexpected_exit_error is not None:
                            turn_error = self._unexpected_exit_error
                        break
                    if next_child_wait:
                        child_wake_prev_steps = await _active_steps(acp_sid)
                    child_wait = next_child_wait
                if wake is None and self._user_queue:
                    if time.monotonic() >= deadline:
                        self._timed_out = True
                        break
                    item = self._take_input()
                    current_prompt = item[1]
                    self._append_user_message(current_prompt)
                    self._ack_inputs([item])
                    _reset_answer(queued=True)
                else:
                    if wake is None:
                        if last_answer:
                            break
                        if retried or time.monotonic() >= deadline:
                            turn_error = "no answer"
                            break
                        wake, retried = EMPTY_ANSWER_WAKE_PROMPT, True
                    current_prompt = wake
                    self._append_user_message(current_prompt, wake=True)
                self._answer.clear()
        except (DriverError, OSError) as error:
            turn_error = str(error)
        finally:
            self._stopping = True
            steps_done.set()
            try:
                if steps_task is not None:
                    await steps_task
                self._flush_text()
                reason = "stopped" if self._cancelled_by_stop else "ended"
                for call_id, identity in self._delegate_calls.items():
                    if identity:
                        self._close_tool(call_id, reason, True)
            finally:
                await self._close_acp_process()
            await self._read_step_usage()

        _reset_answer()
        tail_answer = "".join(self._answer).strip()
        is_non_done = (
            self._aborted
            or turn_error is not None
            or self._unexpected_exit_error is not None
        )
        if tail_answer:
            if child_wait and is_non_done:
                _set_status_note(tail_answer)
            else:
                last_answer = tail_answer
                _set_status_note("")
        if not is_non_done:
            _set_status_note("")
        answer = _base.format_delegate_answer_with_status(last_answer, status_note)
        self._record_turn_usage(self._turn_step_tokens, tokens, measured_reads)

        if self._violation_error is not None:
            status, error_msg = "failed", self._violation_error
        elif self._cancelled_by_stop:
            status, error_msg = "stopped", None
        elif self._timed_out:
            status, error_msg = _base.delegate_timeout(timeout_seconds)
        else:
            if turn_error is None:
                turn_error = (
                    self._unexpected_exit_error or _turn_error(result, answer)[0]
                )
            status, error_msg = ("failed", turn_error) if turn_error else ("done", None)
            if turn_error:
                self._emit_turn_error(turn_error)

        self.model = self.active_model
        self._answer[:] = [answer]
        return self._outcome(
            started_mono, status, error_msg, dict(tokens), self.context, ""
        )

    async def _run_interactive_turn(
        self,
        acp_blocks: list[dict],
        jsonl_blocks: list[dict],
        *,
        snapshot_subagents: bool = True,
    ) -> None:
        self._in_turn, self._interrupted_turn, self._prompted = True, False, False
        self._turn_gen += 1
        self._cancel_idle_flush()
        self._activity()
        self.set_status(True, "model")
        try:
            last, _, io_error = self._flush_and_close("ended")
            # A warning that was only streamed raises no error here, one that the transcript has does.
            if last is not None and all(
                text.origin is not last for text in self._live_texts
            ):
                self._raise_warning(last)
            if io_error is not None:
                raise OSError(io_error)
            self._turns += 1
            self._block_index = 0
            self._clear_turn_tools()
            self._turn_step_tokens = Counter(dict.fromkeys(_USAGE_KEYS, 0))
            self._append_jsonl(_user_record(now(), jsonl_blocks))
            if snapshot_subagents:
                await self._snapshot_finished_subagents()
            _, self._turn_start_max_idx = await self._read_parent_state()
            if not self._running():
                raise DriverError("antigravity session stopped")
            self._mark_prompt_sent()
            self._activity()
            rpc = await self._submit_prompt(self._acp_session_id, acp_blocks)
        except (DriverError, OSError) as error:
            turn_error, _ = self._rpc_error(error, self._interrupted_turn)
            if self._running():
                await self._end_turn(None, turn_error)
            return
        self._ack_forward(acp_blocks)
        await self._await_turn_rpc(rpc)

    async def _submit_prompt(self, sid, blocks) -> _ActiveRpc:
        """Publish the active prompt before drain so early updates belong to this RPC."""
        params = {"sessionId": sid, "prompt": blocks}
        custom_rpc = "_rpc" in self.__dict__
        if custom_rpc:
            request = object(), asyncio.create_task(self._rpc("session/prompt", params))
        else:
            request = self._alloc_rpc()
        rpc = self._active_rpc = _ActiveRpc(
            *request, self._turn_step_tokens, self._interrupted_turn
        )
        try:
            if not custom_rpc:
                await self._send_rpc(*request, "session/prompt", params)
            return rpc
        except BaseException:
            if self._active_rpc is rpc:
                self._active_rpc = None
            raise

    def _mark_prompt_sent(self) -> None:
        """Let what was shown from the transcript since the last turn match agy's replay for one window more."""
        self._prompted = True
        until = time.monotonic() + settings.IDLE_FLUSH_SECONDS
        for item in [text.origin for text in self._shown_texts] + self._shown_calls:
            if item.replay_until == math.inf:
                item.replay_until = until

    async def _end_turn(
        self,
        result: object,
        turn_error: str | None,
        *,
        rpc: _ActiveRpc | None = None,
        skip_idle_if_queued: bool = False,
        provider_response: bool = False,
    ) -> None:
        self._prompted = False
        self._clear_open_permissions()
        self._ending_rpc = rpc
        try:
            last, streamed, io_error = self._flush_and_close("cancelled")
            step_tokens = rpc.step_tokens if rpc is not None else self._turn_step_tokens
            interrupted = rpc.interrupted if rpc is not None else self._interrupted_turn
            self._record_turn_usage(step_tokens, *_reported_usage(result))
        finally:
            self._ending_rpc = None
        self._clear_turn_tools()
        self._live_calls = [c for c in self._live_calls if c.until_turn > self._turns]
        self._live_texts = [
            text for text in self._live_texts if text.origin.until_turn > self._turns
        ]
        if turn_error is None:
            text = last.text if last is not None and not last.warned else None
            turn_error, provider_response = _turn_error(
                result, text, interrupted, streamed=streamed
            )
            turn_error = turn_error or io_error
        if last is not None and extract_warning_error(last.text):
            last.warned = True
        self._turn_gen += 1
        try:
            if rpc and rpc.was_parked and not interrupted and turn_error is None:
                # A parked RPC can finish without unparking. Block wakeups
                # until the children handled by this turn are recorded.
                self._in_turn = True
                await self._snapshot_finished_subagents()
                if not self._running():
                    return
        finally:
            self._in_turn = self._interrupted_turn = False
        await self._refresh_bg_tasks()
        if not self._running():
            return
        self._finish_status(turn_error, provider_response, skip_idle_if_queued)

    def _finish_status(self, turn_error, provider_response, skip_idle_if_queued):
        self.finish_startup_input(turn_error)
        if turn_error:
            self._emit_turn_error(turn_error, provider_response=provider_response)
        if not (skip_idle_if_queued and self._pending_prompts):
            self.set_status(False, "idle")
        elif self.phase == "preparing":
            self.set_status(True, "model")
        self._schedule_usage_refresh()

    def _clear_turn_tools(self):
        self._turn_seen_tools.clear()
        self._pending_tools.clear()

    def _schedule_usage_refresh(self) -> None:
        if not self._running():
            return
        if self._usage_task is not None and not self._usage_task.done():
            self._usage_pending = True
            return
        self._usage_pending = False
        self._usage_task = asyncio.create_task(self._usage_loop())

    def _cancel_usage_refresh(self) -> None:
        self._usage_pending = False
        proc = self._usage_proc
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
        if self._usage_task is not None and not self._usage_task.done():
            self._usage_task.cancel()

    async def _await_cancelled_task(self, task: asyncio.Task | None, attr: str) -> None:
        """Await a cancelled task, re-raising only if the caller itself is cancelling."""
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except WRITE_ERRORS:
            # The failed write already ended the task; ending the session goes on.
            pass
        if getattr(self, attr) is task:
            setattr(self, attr, None)

    def _schedule_idle_flush(self) -> None:
        if self._idle_flush_allowed():
            self._cancel_idle_flush()
            self._idle_flush_task = asyncio.create_task(self._idle_flush_after())

    def _idle_flush_allowed(self):
        return (
            self._running()
            and not self._in_turn
            and self._parked_rpc is None
            and not self._open_permissions
        )

    def _cancel_idle_flush(self) -> None:
        if self._idle_flush_task is not None and not self._idle_flush_task.done():
            self._idle_flush_task.cancel()

    async def _idle_flush_after(self) -> None:
        try:
            await asyncio.sleep(settings.IDLE_FLUSH_SECONDS)
            if not self._idle_flush_allowed() or self._pending_prompts:
                return
            last, _, io_error = self._flush_and_close("ended")
            self._clear_turn_tools()
            warned_before = last is None or last.warned
            self._raise_warning(last)
            if io_error is not None and (warned_before or not last.warned):
                self._emit_turn_error(io_error)
            self.set_status(False, "idle")
        finally:
            if self._idle_flush_task is asyncio.current_task():
                self._idle_flush_task = None

    def _flush_and_close(self, reason: str) -> tuple[_Origin | None, bool, str | None]:
        with self._capture_writes() as failures:
            last, streamed = self._flush_text()
            self._close_open_tools(reason)
        return last, streamed, str(failures[0]) if failures else None

    @contextmanager
    def _capture_writes(self, *, report=False):
        failures = self._poll_failures = []
        try:
            yield failures
        finally:
            self._poll_failures = None
        if report and failures:
            self.emit(
                {"type": "error", "text": f"could not write the chat: {failures[0]}"}
            )

    async def _usage_poll_loop(self) -> None:
        try:
            while self._running():
                await asyncio.sleep(settings.USAGE_POLL_INTERVAL)
                if self._running():
                    self._schedule_usage_refresh()
        finally:
            if self._usage_poll_task is asyncio.current_task():
                self._usage_poll_task = None

    async def _usage_loop(self) -> None:
        try:
            while self._running():
                self._usage_pending = False
                await self._probe_usage()
                if not self._usage_pending:
                    break
        finally:
            self._usage_pending = False
            if self._usage_task is asyncio.current_task():
                self._usage_task = None

    async def _probe_usage(self) -> None:
        if self.config is None or not self._running():
            return
        await probe_agy_usage(
            self.config.cwd,
            self.emit,
            track_proc=lambda proc: setattr(self, "_usage_proc", proc),
            should_emit=lambda: self._running(),
        )


AcpDelegateClient = AntigravityDriver
