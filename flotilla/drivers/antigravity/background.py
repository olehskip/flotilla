"""Track subagents, forwarded messages and background work."""

import asyncio
import time
from contextlib import suppress
from pathlib import Path

from flotilla.drivers import antigravity as settings
from flotilla.drivers.base import DIRECT_FRAME, DriverError, forward_block, wait_events
from flotilla.log import now_ts as now

from .acp import _commit_now, _OnDelivery
from .subagents import (
    _agy_brain_dirs,
    _background_rows,
    _count_total_reload_work_sync,
    _DbSig,
    _is_finished_sig,
    _message_belongs_to_subagent,
    _OobScanResult,
    _ParentDbState,
    _poll_bg_and_subagents_sync,
    _read_db_sig_sync,
    _read_parent_db_state_sync,
    _scan_delegate_async_sync,
    _scan_oob_wakeups_sync,
    _scan_subagents_sync,
    _snapshot_finished_subagents_sync,
    _snapshot_startup_sync,
    _subagent_killed,
    _SubagentScanState,
)

SUBAGENT_WAKE_PROMPT: str = "Your subagents have finished; check their results."
OOB_WAKE_PROMPT: str = "An out-of-band wakeup arrived; check it and continue."


EMPTY_ANSWER_WAKE_PROMPT: str = "No answer was produced yet; continue and reply with your final response or report the error."
COMMAND_FINISHED_WAKE_PROMPT: str = "The command has finished. Give your final answer."


def _child_wait_prompt(command: str | None, elapsed_seconds: float) -> str:
    cmd_label = f"`{command}`" if command else "background command"
    mins = f"{elapsed_seconds / 60:g}"
    return (
        f"Command {cmd_label} is still running after {mins} min. "
        "Reply with your final answer and stop the command if you don't need it; "
        "if it must keep running after you finish (for example a server you were asked to start), "
        "restart it detached (setsid nohup … &) so it no longer belongs to this turn, "
        "then give your final answer; otherwise reply briefly that you are still waiting."
    )


class _Background:
    """Track subagents, forwarded messages and background work."""

    async def _snapshot_oob(self, sid):
        """Initialize the wake tracker for both interactive and delegated sessions."""
        self._wake = await asyncio.to_thread(
            _snapshot_startup_sync, self._agy_home, sid
        )

    def _track_oob(self, result):
        self._wake.ignored.update(result.add_ignored_msgs)
        self._wake.delivered.update(result.add_seen_delivered)
        for sub_id in result.pop_preexisting:
            self._wake.previous.pop(sub_id, None)
        self._wake.woken.update(result.add_woken_subagents)

        previous = bool(self._wake.waiting.keys() - result.add_woken_subagents.keys())
        self._wake.waiting = result.new_waiting
        return previous

    async def subagent_send(self, agent_id: str, text: str, send_id: str = "") -> str:
        return await self._route_subagent_send(agent_id, text, send_id)

    async def retry_subagent_send(self, agent_id: str, text: str, send_id: str) -> str:
        return await self._route_subagent_send(agent_id, text, send_id, retry=True)

    async def _route_subagent_send(
        self, agent_id: str, text: str, send_id: str, *, retry: bool = False
    ) -> str:
        self._require_running()
        if send_id in self._accepted_subagent_sends:
            return self._accepted_subagent_sends[send_id]
        await self._refresh_bg_tasks()
        if self._agy_home and self._acp_session_id:
            _, _, directory, _ = _agy_brain_dirs(self._agy_home, self._acp_session_id)
            if await asyncio.to_thread(_subagent_killed, directory, agent_id):
                raise DriverError(f"subagent {agent_id} was killed")
        self._require_running()
        if agent_id in self._running_subagents or retry:
            self._held_subagents.setdefault(agent_id, []).append((send_id, text))
            if agent_id not in self._running_subagents:
                self._queue_forwards(agent_id)
            via = "hook"
        else:
            await self.send(forward_block(agent_id, text), [])
            via = "main"
        if send_id:
            self._accepted_subagent_sends[send_id] = via
        return via

    async def stop_subagent(self, agent_id: str) -> None:
        """Request termination of this run at the child's next invocation."""
        await self._refresh_bg_tasks()
        self._require_running()
        if agent_id not in self._running_subagents:
            raise DriverError(f"subagent {agent_id} is not running")
        self._stopping_subagents.add(agent_id)

    def _take_subagent_messages(
        self, agent_id: str, on_delivery: _OnDelivery
    ) -> list[str]:
        """Reserve this child's queue prefix until the hook reply drains."""
        sends = self._held_subagents.get(agent_id)
        if not sends:
            return []
        ids = [sid for sid, _ in sends]
        messages = [DIRECT_FRAME + text for _, text in sends]

        def commit() -> None:
            del sends[: len(ids)]
            if not sends:
                self._held_subagents.pop(agent_id, None)
            self.emit({"type": "subagent_delivered", "ids": ids})

        on_delivery(commit)
        return messages

    def _handle_stop(
        self, payload: dict, on_delivery: _OnDelivery = _commit_now
    ) -> dict:
        if not self.policy.interactive:
            return {}
        agent_id = payload.get("conversationId")
        if (
            self._stopping
            or agent_id not in self._running_subagents
            or agent_id in self._stopping_subagents
        ):
            return {}
        if (
            payload.get("terminationReason") != "NO_TOOL_CALL"
            or payload.get("continuationActive") is not False
        ):
            return {}
        messages = self._take_subagent_messages(agent_id, on_delivery)
        return (
            {"decision": "continue", "reason": "\n\n".join(messages)}
            if messages
            else {}
        )

    def _queue_forwards(self, agent_id: str) -> None:
        for send_id, text in self._held_subagents.pop(agent_id, []):
            blocks = [{"type": "text", "text": forward_block(agent_id, text)}]
            self._queued_forwards.append((send_id, blocks))
            self._put_input((blocks, blocks, True, True), "alert", None)

    def _ack_forward(self, blocks: list[dict]) -> None:
        """Acknowledge the exact queued prompt taken by a parent hook or submitted to ACP."""
        for index, (send_id, pending) in enumerate(self._queued_forwards):
            if pending is blocks:
                self._queued_forwards.pop(index)
                self.emit({"type": "subagent_forwarded", "ids": [send_id]})
                break

    async def _flush_forwards(self) -> None:
        forwards = list(self._queued_forwards)
        forwards.extend(
            (sid, [{"type": "text", "text": forward_block(agent, text)}])
            for agent, sends in self._held_subagents.items()
            for sid, text in sends
        )
        blocks = [block for _, pending in forwards for block in pending]
        if not blocks:
            return
        with suppress(DriverError, TimeoutError, OSError):
            result = await asyncio.wait_for(
                self._rpc(
                    "session/prompt",
                    {"sessionId": self._acp_session_id, "prompt": blocks},
                ),
                settings.CLOSE_TIMEOUT,
            )
            if not result.get("error") and result.get("stopReason") == "end_turn":
                self.emit(
                    {"type": "subagent_forwarded", "ids": [sid for sid, _ in forwards]}
                )

    def running_subagents(self) -> list[str]:
        """Return sorted unique child conversation IDs of active internal Antigravity subagents."""
        return list(self._running_subagents)

    def background_tasks(self) -> list[dict]:
        """Return shallow copies of active Antigravity background tasks sorted by (started_at, id)."""
        return [dict(task) for task in self._bg_tasks]

    def reload_work(self) -> int:
        """Return the count of running internal OOB subagents plus active background tasks."""
        args = self._reload_args()
        return _count_total_reload_work_sync(*args) if args else 0

    async def check_reload_work(self) -> int:
        """Scan internal OOB subagents and active background tasks in a thread."""
        args = self._reload_args()
        return (
            await asyncio.to_thread(_count_total_reload_work_sync, *args) if args else 0
        )

    def _reload_args(self):
        return (
            (*self._scan_args(), self._preexisting_bg_steps)
            if self._agy_home is not None and self._acp_session_id
            else ()
        )

    def _scan_args(self, *, messages=False):
        """Copy only child signatures unless the worker also checks delivery."""
        return (
            self._agy_home,
            self._acp_session_id,
            self._wake.snapshot(messages=messages),
        )

    def _emit_reload_work(self, count: int, *, force: bool = False) -> None:
        if force or count != self._last_reload_work:
            self._last_reload_work = count
            self.emit({"type": "reload_work", "count": count})

    def _consume_rpc_futures(self) -> None:
        rpcs = [self._active_rpc, self._parked_rpc, *self._superseded_rpcs.values()]
        self._active_rpc = self._parked_rpc = self._parked_oob_grace_rpc = None
        self._superseded_rpcs.clear()

        def _ignore_exc(fut: asyncio.Future) -> None:
            if not fut.cancelled():
                fut.exception()

        for rpc in filter(None, rpcs):
            if rpc.future.done():
                _ignore_exc(rpc.future)
            else:
                rpc.future.add_done_callback(_ignore_exc)

    def _sync_bg_tasks(
        self,
        db_state: _ParentDbState | None,
        sub_state: _SubagentScanState | None = None,
    ) -> list[tuple[int, dict, bool]]:
        parsed = [
            row
            for row in _background_rows(db_state)
            if (row[0], row[1]["id"]) not in self._preexisting_bg_steps
        ]
        active_ids = set()
        for _, task, _ in parsed:
            tid = task["id"]
            active_ids.add(tid)
            if not task["started_at"]:
                if tid not in self._bg_first_seen:
                    self._bg_first_seen[tid] = now()
                task["started_at"] = self._bg_first_seen[tid]
        sorted_subs = self._running_subagents
        if sub_state is not None:
            for sub_id in sub_state.pop_preexisting:
                self._wake.previous.pop(sub_id, None)
            sorted_subs = sorted(sub_state.running)
            self._last_oob_work = sub_state.extra_oob_work
        self._bg_first_seen = {
            tid: ts for tid, ts in self._bg_first_seen.items() if tid in active_ids
        }
        sorted_tasks = sorted(
            (task for _, task, _ in parsed),
            key=lambda task: (task["started_at"], task["id"]),
        )
        bg_changed = sorted_tasks != self._bg_tasks
        subs_changed = sorted_subs != self._running_subagents
        if bg_changed:
            self._bg_tasks = sorted_tasks
            self.emit({"type": "background_tasks", "tasks": self.background_tasks()})
        if subs_changed:
            self._stopping_subagents.intersection_update(sorted_subs)
            for agent_id in self._running_subagents:
                if agent_id not in sorted_subs:
                    self._queue_forwards(agent_id)
            self._running_subagents = sorted_subs
            self.emit({"type": "running_subagents", "ids": self.running_subagents()})
        total = self._last_oob_work + len(self._bg_tasks) + len(self._running_subagents)
        self._emit_reload_work(total, force=bg_changed or subs_changed)
        return parsed

    def _clear_bg_tasks(self, *, emit_reload_zero: bool = False) -> None:
        had_bg, had_subs = bool(self._bg_tasks), bool(self._running_subagents)
        for pending in (
            self._bg_first_seen,
            self._stopping_subagents,
            self._held_subagents,
            self._accepted_subagent_sends,
            self._queued_forwards,
        ):
            pending.clear()
        self._bg_tasks, self._running_subagents = [], []
        if emit_reload_zero:
            self._last_oob_work = 0
        if had_bg:
            self.emit({"type": "background_tasks", "tasks": []})
        if had_subs:
            self.emit({"type": "running_subagents", "ids": []})
        if had_bg or had_subs or emit_reload_zero:
            self._emit_reload_work(self._last_oob_work, force=had_bg or had_subs)

    async def _refresh_bg_tasks(
        self,
    ) -> tuple[
        _ParentDbState | None,
        list[tuple[int, dict, bool]],
        dict[str, int],
    ]:
        """Serialize scheduled and on-demand scans so older results cannot undo discovery."""
        async with self._bg_scan_lock:
            if self._agy_home is None or not self._acp_session_id:
                return None, [], {}
            db_state, sub_state = await asyncio.to_thread(
                _poll_bg_and_subagents_sync, *self._scan_args()
            )
            async with self._hook_delivery:
                if not self._running():
                    return None, [], {}
                if db_state is not None:
                    self._last_db_max_idx = db_state.max_idx
                active_bg = self._sync_bg_tasks(db_state, sub_state)
            return db_state, active_bg, sub_state.running

    async def _read_parent_state(self):
        path = self._db_path()
        state = (
            await asyncio.to_thread(_read_parent_db_state_sync, path)
            if path is not None
            else None
        )
        if state is not None:
            self._last_db_max_idx = state.max_idx
        return state, self._last_db_max_idx if path is not None else -1

    def _db_path(self) -> Path | None:
        if self._agy_home is not None and self._acp_session_id:
            return self._agy_home / "conversations" / f"{self._acp_session_id}.db"

    async def _read_db_sig(self) -> _DbSig | None:
        path = self._db_path()
        return (
            await asyncio.to_thread(_read_db_sig_sync, path)
            if path is not None
            else None
        )

    def _cancel_db_watch(self) -> None:
        for task in (self._usage_poll_task, self._db_watch_task):
            if task is not None and not task.done():
                task.cancel()

    def _is_idle_for_wakeup(self) -> bool:
        if (
            not self._running()
            or self._in_turn
            or self._pending_prompts
            or self._open_permissions
        ):
            return False
        if (
            self._idle_flush_task is not None
            or self._text_parts
            or (self._parked_rpc and self._parked_rpc.interrupted)
        ):
            return False
        return all(call.result_step is not None for call in self._open_calls)

    async def _snapshot_startup(self) -> None:
        if self._agy_home is None or not self._acp_session_id:
            return
        await self._snapshot_oob(self._acp_session_id)
        state, _ = await self._read_parent_state()
        if state is None:
            self._last_db_max_idx = -1
        self._preexisting_bg_steps = frozenset(
            (idx, task["id"]) for idx, task, _ in _background_rows(state)
        )
        self._turn_gen += 1
        sub_state = await asyncio.to_thread(_scan_subagents_sync, *self._scan_args())
        self._last_oob_work = sub_state.extra_oob_work
        self._last_reload_work = (
            self._last_oob_work + len(sub_state.running) + len(self._bg_tasks)
        )

    async def _snapshot_finished_subagents(self) -> None:
        if self._agy_home is None or not self._acp_session_id:
            return
        finished = await asyncio.to_thread(
            _snapshot_finished_subagents_sync,
            *self._scan_args(),
        )
        for sub_id, sig in finished.items():
            self._wake.woken[sub_id] = sig
            self._wake.waiting.pop(sub_id, None)
            self._wake.previous.pop(sub_id, None)
        self._turn_gen += 1

    def _enqueue_wakeup(self, prompt: str) -> None:
        acp_blocks = [{"type": "text", "text": prompt}]
        jsonl_blocks = [
            {
                "type": "text",
                "text": f"<task-notification><summary>{prompt}</summary></task-notification>",
            }
        ]
        self._put_input((acp_blocks, jsonl_blocks, False, False), "alert", None)

    def _ack_oob(self, result, *, clear_waiting: bool) -> None:
        """Mark delivered messages and their finished subagents as seen."""
        self._wake.messages.update(mid for mid, _, _ in result.pending_msgs)
        for sid, sig in result.finished_subagents.items():
            if not result.any_running or any(
                _message_belongs_to_subagent(data, sid)
                for _, data, _ in result.pending_msgs
            ):
                self._wake.woken[sid] = sig
                self._wake.waiting.pop(sid, None)
        if clear_waiting:
            self._wake.waiting.clear()

    def _apply_oob_scan(self, result: _OobScanResult) -> str | None:
        """A delegate waits for all children. A live session can also wake for a message."""
        prev_waiting = self._track_oob(result)
        if not self.policy.interactive:
            if result.any_running:
                return None
            self._ack_oob(result, clear_waiting=prev_waiting)
            if (
                prev_waiting
                or result.finished_subagents
                or any(idle for _, _, idle in result.pending_msgs)
            ):
                return SUBAGENT_WAKE_PROMPT
            return OOB_WAKE_PROMPT if result.pending_msgs else None
        pending, running = result.pending_msgs, result.any_running
        should_wake = bool(pending or (self._wake.waiting and not running))
        # Give a parked provider one scan to wake itself before injecting a prompt.
        if (
            should_wake
            and self._parked_rpc
            and self._parked_oob_grace_rpc is not self._parked_rpc
        ):
            self._parked_oob_grace_rpc = self._parked_rpc
            should_wake = False
        elif not should_wake or self._parked_rpc:
            self._parked_oob_grace_rpc = None
        if should_wake:
            self._ack_oob(result, clear_waiting=not pending)
        known = set(self._running_subagents)
        excluded = result.corrupt_sub_ids | known
        base = len(result.blocked) - len(set(result.blocked) & known)
        finished = sum(
            sid not in excluded and self._wake.woken.get(sid) != sig
            for sid, sig in result.finished_subagents.items()
        )
        self._last_oob_work = base + finished + len(result.running_sub_ids - excluded)
        self._emit_reload_work(
            self._last_oob_work + len(self._bg_tasks) + len(self._running_subagents)
        )
        if should_wake:
            idle = not running and all(is_idle for _, _, is_idle in pending)
            self._enqueue_wakeup(SUBAGENT_WAKE_PROMPT if idle else OOB_WAKE_PROMPT)

    async def _poll_oob_wakeups(self) -> None:
        if self._agy_home is None or not self._acp_session_id:
            return
        gen = self._turn_gen
        result = await asyncio.to_thread(
            _scan_oob_wakeups_sync,
            *self._scan_args(messages=True),
        )
        if gen == self._turn_gen and self._is_idle_for_wakeup():
            self._apply_oob_scan(result)

    async def _db_watch_loop(self) -> None:
        try:
            while self._running():
                await asyncio.sleep(settings.DB_POLL_SECONDS)
                if not self._running():
                    continue
                seq_before = self._activity_seq
                db_state, active_bg, running_subs = await self._refresh_bg_tasks()
                if not self._running():
                    break
                if self._in_turn:
                    self._park_turn(db_state, active_bg, running_subs, seq_before)
                    continue
                if (
                    db_state is not None
                    and db_state.active_non_bg > 0
                    and self._can_unpark()
                ):
                    self._unpark_to_busy("model")
                    continue
                with self._capture_writes(report=True):
                    self._poll_transcript()
                if self._in_turn or not self._running():
                    continue
                if db_state is not None:
                    parent_ready = (
                        db_state.step_count > 0 and db_state.active_non_bg == 0
                    )
                else:
                    sig = await self._read_db_sig()
                    parent_ready = sig is None or _is_finished_sig(sig)
                if parent_ready and self._is_idle_for_wakeup():
                    await self._poll_oob_wakeups()
        finally:
            if self._db_watch_task is asyncio.current_task():
                self._db_watch_task = None

    async def _scan_async_work(self, sid, pid):
        """Observe active steps, pending wakes and child liveness in one worker."""
        return await asyncio.to_thread(
            _scan_delegate_async_sync,
            self._agy_home,
            sid,
            self._wake.snapshot(),
            frozenset(self._preexisting_active_steps),
            pid,
        )

    async def _wait_for_async_work(
        self,
        acp_sid: str,
        deadline: float,
        *,
        has_answer: bool,
        turn_timeout: float,
        expect_waiting: bool = False,
    ) -> tuple[str | None, bool]:
        """Return the next wake prompt and whether it asks for a child progress note."""
        waited_bg_steps = saw_live_child = expect_waiting
        pending_wake = None
        child_wait_start: float | None = None
        last_progress_mono = time.monotonic()
        last_sig_state: tuple[_DbSig | None, int | None] | None = None
        proc_pid = getattr(self._proc, "pid", None)
        while True:
            if not self._running() or self._user_queue:
                return None, False
            db_sig, oob, db_mtime, child_info = await self._scan_async_work(
                acp_sid, proc_pid
            )
            if self._user_queue:
                return None, False
            sig_state = (db_sig, db_mtime)
            active_steps = db_sig is not None and db_sig[2] > 0
            has_child = active_steps and bool(child_info)
            # Quiet time starts anew after the running command exits.
            if sig_state != last_sig_state or (
                child_wait_start is not None and not has_child
            ):
                last_sig_state, last_progress_mono = sig_state, time.monotonic()
            if not has_child:
                child_wait_start = None
            elif child_wait_start is None:
                saw_live_child, child_wait_start = True, time.monotonic()
            wake = self._apply_oob_scan(oob)
            if wake and pending_wake != SUBAGENT_WAKE_PROMPT:
                pending_wake = wake
            waited_bg_steps |= active_steps
            if not oob.any_running:
                finished = not active_steps
                overdue = (
                    has_child
                    and child_wait_start is not None
                    and time.monotonic() - child_wait_start
                    >= settings.CHILD_WAIT_SECONDS
                )
                quiet_limit = min(
                    settings.STUCK_STEP_SECONDS,
                    max(0.5, settings.DB_POLL_SECONDS * 16),
                    turn_timeout * 0.5,
                )
                stalled = (
                    not has_child
                    and has_answer
                    and time.monotonic() - last_progress_mono >= quiet_limit
                )
                if finished or overdue or stalled:
                    if pending_wake:
                        return pending_wake, False
                    if overdue:
                        cmd = child_info if isinstance(child_info, str) else None
                        return _child_wait_prompt(
                            cmd, settings.CHILD_WAIT_SECONDS
                        ), True
                    if waited_bg_steps and (finished or saw_live_child):
                        return COMMAND_FINISHED_WAKE_PROMPT, False
                    return None, False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._timed_out = True
                return None, False
            await wait_events(
                self._stop_event,
                self._user_wake_event,
                timeout=min(settings.DB_POLL_SECONDS, remaining),
            )
