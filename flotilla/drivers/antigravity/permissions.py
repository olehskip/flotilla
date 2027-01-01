"""Resolve tool permissions, native spawn approvals and guardrail requests."""

import asyncio
import hashlib
import time
from dataclasses import dataclass

from flotilla.coordination.alerts import (
    normalize_permission_options as _normalize_permission_options,
)
from flotilla.drivers import base as _base
from flotilla.lifecycle.chat import one_line
from flotilla.safety import native_spawn
from flotilla.safety.guardrails import request_guardrail_check

from .common import _as_mapping, _summary_field

PERMISSION_QUESTION_CHARS = 500
PERMISSION_COMMAND_KEYS = ("CommandLine", "command")
PERMISSION_PATH_KEYS = ("TargetFile", "AbsolutePath", "file_path", "path")
SUBAGENT_TOOLS = ("invoke_subagent", "define_subagent")


@dataclass
class _SpawnApproval:
    """Keep a single forced permission until its matching ACP request."""

    call_id: str | None
    conversation: str | None
    tool: str
    question: str | None
    details: dict[str, bytes]
    created: float


def _is_native_spawn(tool: object, args: object) -> bool:
    return (
        tool in SUBAGENT_TOOLS
        or tool == "run_workflow"
        or (tool == "swarm" and isinstance(args, dict) and args.get("action") == "add")
    )


def _spawn_details(args: object) -> dict[str, bytes]:
    return {
        key: hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()
        for key, value in native_spawn.details(args).items()
    }


def _spawn_options(raw: object) -> list[tuple[str, str, str]]:
    choices, seen = {}, set()
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict):
            continue
        option_id, kind = item.get("optionId"), item.get("kind")
        valid = _base.stripped(option_id)
        if valid:
            if option_id in seen:
                return []
            seen.add(option_id)
        if kind in ("allow_once", "reject_once"):
            if kind in choices or not valid:
                return []
            choices[kind] = option_id
    if len(choices) != 2:
        return []
    return [
        ("Allow", choices["allow_once"], "allow_once"),
        ("Deny", choices["reject_once"], "reject_once"),
    ]


def _format_permission_question(tool_call: dict) -> tuple[str, str]:
    info = _as_mapping(tool_call)
    tool = _summary_field(info, ("name", "tool", "kind")) or "tool"
    raw_input = info.get("rawInput")
    title = _summary_field(info, ("title",))
    detail = _summary_field(raw_input, PERMISSION_COMMAND_KEYS) or (
        title if title != tool else None
    )
    detail = detail or _summary_field(raw_input, PERMISSION_PATH_KEYS)
    if detail is None and raw_input is not None and raw_input != {} and raw_input != []:
        detail = one_line(raw_input, 200)
    text = f"Allow {tool}: {detail}?" if detail else f"Allow {tool}?"
    return tool, _limit_permission_question(text)


def _limit_permission_question(text: str) -> str:
    return (
        text
        if len(text) <= PERMISSION_QUESTION_CHARS
        else text[: PERMISSION_QUESTION_CHARS - 1] + "…"
    )


class _Permissions:
    """Resolve tool permissions, native spawn approvals and guardrail requests."""

    def _allocate_permission_id(self, req_id: object, tool_use_id: str | None) -> str:
        preferred, prefix = tool_use_id, f"{tool_use_id}:perm:"
        if tool_use_id is None:
            raw = str(req_id).strip() if req_id is not None else ""
            preferred, prefix = f"perm_{raw}" if raw else None, "perm_"
        qid, self._permission_seq = _base.reserve_id(
            self._seen_permission_ids, preferred, prefix, self._permission_seq
        )
        return qid

    def _prune_guardrail_reasons(self, now_mono: float) -> None:
        cutoff = now_mono - 30.0
        # A late anonymous request still owns its FIFO position.
        for approval in self._spawn_approvals:
            if approval.created < cutoff:
                approval.question = None
        for key in [k for k, (_, ts) in self._guardrail_reasons.items() if ts < cutoff]:
            del self._guardrail_reasons[key]
        while (
            self._guardrail_reason_fifo and self._guardrail_reason_fifo[0][1] < cutoff
        ):
            self._guardrail_reason_fifo.popleft()

    def _clear_guardrail_reasons(self) -> None:
        self._spawn_approvals.clear()
        self._guardrail_reasons.clear()
        self._guardrail_reason_fifo.clear()

    def _pop_guardrail_reason(self, tool_use_id: str | None) -> str | None:
        self._prune_guardrail_reasons(time.monotonic())
        entry = self._guardrail_reasons.pop(tool_use_id, None)
        if entry is None and self._guardrail_reason_fifo:
            entry = self._guardrail_reason_fifo.popleft()
        return entry[0] if entry else None

    def _take_spawn_approval(
        self,
        call_id: str | None,
        tool: str,
        conversation: str | None,
        raw_input: object,
    ) -> str | None:
        """Match by unique ID, or FIFO within a single compatible conversation and tool."""
        self._prune_guardrail_reasons(time.monotonic())
        matches = [
            item
            for item in self._spawn_approvals
            if item.call_id == call_id
            and item.tool == tool
            and (
                not conversation
                or not item.conversation
                or item.conversation == conversation
            )
        ]
        if not matches or len({item.conversation for item in matches}) != 1:
            return None
        item = matches[0]
        if not _spawn_details(raw_input).items() <= item.details.items():
            return None
        if call_id and call_id in self._guardrail_reasons:
            return None
        self._spawn_approvals.remove(item)
        return item.question

    async def _handle_pre_tool_use(
        self, payload: dict, *, writer: asyncio.StreamWriter | None = None
    ) -> dict:
        """Honor child stops first, then gate spawning or evaluate host guardrails."""
        if self.config and self.config.handoff:
            reason = "The handoff agent cannot use tools."
            self.emit({"type": "error", "text": reason})
            return {"decision": "deny", "reason": reason}
        if not self.policy.interactive:
            return {"decision": "allow"}
        if payload.get("conversationId") in self._stopping_subagents:
            return {
                "decision": "deny",
                "reason": "Stopped by user from flotilla board.",
            }
        tool_call = _as_mapping(payload.get("toolCall"))
        tool = tool_call.get("name") or payload.get("tool_name")
        args = tool_call.get("args")
        if not isinstance(args, dict):
            args = _as_mapping(payload.get("tool_input"))
        call_id = (
            _base.stripped(tool_call.get("toolCallId") or payload.get("toolCallId"))
            or None
        )
        if _is_native_spawn(tool, args):
            if self.native_spawn_mode == "allow":
                return {"decision": "allow"}
            if self.native_spawn_mode == "off":
                reason = (
                    self.NATIVE_SPAWN_DENIAL
                    if tool in SUBAGENT_TOOLS
                    else native_spawn.OFF_REASON
                )
                return {"decision": "deny", "reason": reason}
            question = _limit_permission_question(native_spawn.question(tool, args))
            if writer is None or not writer.is_closing():
                created = time.monotonic()
                self._prune_guardrail_reasons(created)
                if len(self._spawn_approvals) == self._spawn_approvals.maxlen:
                    return {
                        "decision": "deny",
                        "reason": "Too many pending native spawn approvals.",
                    }
                approval = _SpawnApproval(
                    call_id,
                    payload.get("conversationId"),
                    tool,
                    question,
                    _spawn_details(args),
                    created,
                )
                if call_id:
                    for pending in self._spawn_approvals:
                        if pending.call_id == call_id:
                            pending.question = approval.question = None
                    if any(
                        entry["event"]["tool_use_id"] == call_id
                        for entry in self._open_permissions.values()
                    ):
                        approval.question = None
                self._spawn_approvals.append(approval)
            return {"decision": "force_ask", "reason": question}
        if (
            self.guardrails_mode == "off"
            or self.config is None
            or tool
            not in (
                "run_command",
                "write_file",
                "edit_file",
                "write_to_file",
                "replace_file_content",
                "multi_replace_file_content",
            )
        ):
            return {"decision": "allow"}
        cwd = self.config.cwd
        if tool == "run_command":
            cwd = next(
                (args[k] for k in ("Cwd", "cwd") if _base.stripped(args.get(k))), cwd
            )
        result = await request_guardrail_check(
            self.config.serve_socket, self.config.flotilla_id, tool, args, cwd
        )
        if result.get("action") != "ask":
            return {"decision": "allow"}
        reason = str(result.get("reason") or "Guardrail check requires approval")
        if writer is None or not writer.is_closing():
            now_mono = time.monotonic()
            self._prune_guardrail_reasons(now_mono)
            entry = (_base.guardrail_label(result), now_mono)
            if call_id is not None:
                self._guardrail_reasons[call_id] = entry
            else:
                self._guardrail_reason_fifo.append(entry)
        return {"decision": "force_ask", "reason": reason}

    async def _request_permission(self, req_id, params):
        """Open an interactive permission question or reject an invalid spawn."""
        if self.config and self.config.handoff:
            self.emit({"type": "error", "text": "The handoff agent cannot use tools."})
            return await self._reply_result(req_id, _base.acp_choice())
        if not isinstance(params, dict):
            await self._reply_method_not_found(req_id, "session/request_permission")
            return
        if not self.policy.interactive:
            allowed, _ = self._on_permission(params)
            action = "allow" if allowed else "reject"
            for option in params.get("options") or ():
                if (
                    isinstance(option, dict)
                    and option.get("kind") in (f"{action}_once", f"{action}_always")
                    and isinstance(option.get("optionId"), str)
                ):
                    return await self._reply_result(
                        req_id, _base.acp_choice(option["optionId"])
                    )
            return await self._reply_result(
                req_id, _base.acp_choice("allow" if allowed else "deny")
            )
        if self._stopping or self._proc is None:
            await self._reply_result(req_id, _base.acp_choice())
            return
        self._activity()
        if self._can_unpark():
            self._unpark_to_busy("tool")
        tool_call = _as_mapping(params.get("toolCall"))
        raw_call_id = tool_call.get("toolCallId")
        tool_use_id = _base.stripped(raw_call_id) or None
        tool, question_text = _format_permission_question(tool_call)
        raw_input = tool_call.get("rawInput")
        # ACP kind is a category, not a provider tool name.
        named = any(_base.stripped(tool_call.get(key)) for key in ("name", "tool"))
        spawn = named and _is_native_spawn(tool, raw_input)
        if not named or tool == "swarm":
            has_action = isinstance(raw_input, dict) and "action" in raw_input
            if tool_use_id:
                candidates = {
                    item.tool
                    for item in self._spawn_approvals
                    if item.call_id == tool_use_id
                }
                candidates.update(
                    entry["event"]["tool"]
                    for entry in self._open_permissions.values()
                    if entry["spawn"] and entry["event"]["tool_use_id"] == tool_use_id
                )
                if named:
                    candidates.intersection_update({tool})
                if has_action and raw_input["action"] != "add":
                    candidates.discard("swarm")
                if candidates:
                    spawn = True
                    if len(candidates) == 1:
                        tool = candidates.pop()
            elif not named and self._spawn_approvals:
                # An anonymous request cannot claim a FIFO slot without the tool name.
                spawn = True
        duplicates = [
            qid
            for qid, entry in self._open_permissions.items()
            if entry["req_id"] == req_id and (spawn or entry["spawn"])
        ]
        for duplicate in duplicates:
            del self._open_permissions[duplicate]
            self._close_question(duplicate, "cancelled")
        if spawn or duplicates:
            conversation = tool_call.get("conversationId") or params.get(
                "conversationId"
            )
            if not tool_use_id:
                conversation = conversation or params.get("sessionId")
            normalized = _spawn_options(params.get("options"))
            approval = None
            if spawn and (tool_use_id or (named and raw_call_id is None)):
                approval = self._take_spawn_approval(
                    tool_use_id, tool, conversation, raw_input
                )
            if (
                named
                and tool in SUBAGENT_TOOLS
                and not duplicates
                and normalized
                and self.native_spawn_mode == "off"
            ):
                option_id = next(
                    oid for _, oid, kind in normalized if kind == "reject_once"
                )
                await self._reply_result(req_id, _base.acp_choice(option_id))
                return
            if duplicates or not approval or not normalized:
                await self._reply_result(req_id, _base.acp_choice())
                return
            question_text = approval
            qid = None
        else:
            qid = self._allocate_permission_id(req_id, tool_use_id)
            if guardrail := self._pop_guardrail_reason(tool_use_id):
                question_text = f"{guardrail}\n{question_text}"
            normalized = _normalize_permission_options(params.get("options"))
        self._cancel_idle_flush()
        self._open_permission(
            req_id, tool_use_id, tool, question_text, normalized, qid=qid, spawn=spawn
        )

    def _take_permissions(self):
        self._clear_guardrail_reasons()
        return super()._take_permissions()

    def _clear_open_permissions(self) -> None:
        for qid, _ in self._take_permissions():
            self._close_question(qid, "cancelled")

    async def answer(self, question_id: str, answers: dict[str, str]) -> None:
        self._require_running()
        await self._answer_permission(question_id, answers, strict=True)
