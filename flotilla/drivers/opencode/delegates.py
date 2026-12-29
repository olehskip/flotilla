"""Run headless OpenCode turns using the interactive ACP connection."""

import asyncio
import time
from contextlib import suppress
from pathlib import Path

from flotilla.drivers import base as shared
from flotilla.drivers.antigravity.acp import _edited_paths_from_update


def _tool_paths(tool: dict) -> dict:
    """Expose OpenCode filePath and diff destinations to shared path checks."""
    raw = tool.get("rawInput")
    paths = [
        item
        for item in tool.get("content") or ()
        if isinstance(item, dict) and item.get("type") == "diff"
    ]
    if paths:
        tool = {**tool, "kind": "edit"}
    if isinstance(raw, dict) and raw.get("filePath"):
        paths.append({"path": raw["filePath"]})
    if paths:
        tool = {**tool, "locations": [*(tool.get("locations") or ()), *paths]}
    return tool


class _Delegates:
    """Apply the caller's workspace policy and own one headless ACP process."""

    _delegate_task: asyncio.Task | None = None
    _violation_error: str | None = None

    @property
    def is_stopping(self) -> bool:
        """Reject late board input once the delegate starts closing."""
        return self._stopping or (
            not self.policy.interactive
            and (self._cancelled_by_stop or bool(self._violation_error))
        )

    async def stop_run(self) -> None:
        """Cancel startup or the active prompt and let its owner close ACP."""
        self._cancelled_by_stop = True
        await shared.cancel_task(self._delegate_task)

    async def _delegate_permission(self, req_id, params: dict) -> None:
        """Choose a single-use answer without opening an interactive question."""
        tool = _tool_paths(params["toolCall"])
        tool_name = str(tool.get("name") or tool.get("title") or "")
        if self.policy.access == "full":
            allowed = tool_name not in (
                "mcp_flotilla_ask_user",
                "flotilla_ask_user",
                "mcp_flotilla_dismiss_question",
                "flotilla_dismiss_question",
            )
            if tool.get("kind") == "execute":
                raw = tool.get("rawInput")
                command = raw.get("command") if isinstance(raw, dict) else None
                allowed = allowed and bool(shared.stripped(command))
        else:
            allowed, _ = self.policy.decide({**params, "toolCall": tool})
            if tool.get("kind") == "edit" and self.policy.access == "edit":
                allowed = bool(_edited_paths_from_update(tool, self.policy.cwd))
            if tool.get("kind") == "execute":
                raw = tool.get("rawInput")
                command = raw.get("command") if isinstance(raw, dict) else None
                allowed = (
                    allowed
                    and bool(shared.stripped(command))
                    and self._bash_directory(tool, command)
                    == str(Path(self.policy.cwd).resolve())
                )
        if self.is_stopping or self.policy.violation(tool):
            allowed = False
        kind = "allow_once" if allowed else "reject_once"
        options = [
            option
            for option in params["options"]
            if isinstance(option, dict) and shared.stripped(option.get("optionId"))
        ]
        choices = [item["optionId"] for item in options if item.get("kind") == kind]
        ids = [item["optionId"] for item in options]
        choice = (
            choices[0] if len(choices) == 1 and ids.count(choices[0]) == 1 else None
        )
        await self._reply_result(req_id, shared.acp_choice(choice))

    def _delegate_tool(self, update: dict, call_id: str) -> None:
        """Retain tool identity across partial updates and stop on forbidden edits."""
        prev = self._delegate_calls.get(call_id, {})
        tool = {**prev, **update}
        for key in ("rawInput", "locations"):
            if not tool.get(key) and prev.get(key):
                tool[key] = prev[key]
        tool = _tool_paths(tool)
        self._delegate_calls[call_id] = {
            key: tool[key]
            for key in ("name", "kind", "rawInput", "locations")
            if key in tool
        }
        if tool.get("status") != "completed" and not _edited_paths_from_update(
            tool, self.policy.cwd
        ):
            return
        violation = self.policy.violation(tool)
        if violation and not self._violation_error:
            self._violation_error = violation
            self._delegate_task.cancel()
        if tool.get("status") == "completed":
            self._files_changed.update(_edited_paths_from_update(tool, self.policy.cwd))

    async def _delegate_prompts(self, prompt: str) -> None:
        """Start or resume a conversation and serialize board follow-ups."""
        self.transcript_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        await self.start(self._delegate_config(self.run_id or "1"))
        self.native_session_id = self._acp_session_id
        if self._on_session_id:
            self._on_session_id(self.native_session_id, self.model)
        send_id = None
        while True:
            self._delegate_calls = {}
            self._answer.clear()
            self._active, self._interrupted = True, False
            try:
                await self._prompt(prompt, [])
                if send_id:
                    self._delivered(send_id)
            except asyncio.CancelledError:
                with suppress(shared.DriverError, OSError, TimeoutError):
                    async with asyncio.timeout(1):
                        await self.interrupt()
                raise
            finally:
                await self._finish_prompt()
            if not self._user_queue:
                return
            send_id, prompt = self._take_input()

    async def _run_turn(self, prompt: str, timeout_seconds: float) -> dict:
        """Return the managed delegate outcome and always release the process."""
        started = time.monotonic()
        status, error = "done", None
        try:
            if not self._cancelled_by_stop:
                self._delegate_task = asyncio.create_task(
                    self._delegate_prompts(prompt)
                )
                async with asyncio.timeout(timeout_seconds):
                    await self._delegate_task
        except TimeoutError:
            status, error = shared.delegate_timeout(timeout_seconds)
        except asyncio.CancelledError:
            if not self._cancelled_by_stop and not self._violation_error:
                raise
        except (shared.DriverError, OSError) as exc:
            status, error = "failed", self._format_turn_error(exc, delegate=True)
        finally:
            self._stopping = True
            await self.stop()
        if self._violation_error:
            status, error = "failed", self._violation_error
        elif self._cancelled_by_stop:
            status, error = "stopped", None
        return self._outcome(
            started,
            status,
            error,
            shared.delegate_tokens(self._usage_tokens),
            self._context,
            "",
            cost_usd=self._usage_cost,
        )
