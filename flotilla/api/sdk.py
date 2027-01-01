"""SDK sessions on the board: resume, Safe compact and snapshots, model and effort, subagents, moving a call to the background, questions, the live stream, usage left and ask_user answers."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Literal

import pydantic
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from flotilla import R, control
from flotilla.api.control import (
    ReloadRequest,
    TextRequest,
    answer,
    body_of,
    control_errors,
    refusing,
    require_session,
)
from flotilla.coordination import approvals
from flotilla.drivers import DRIVERS
from flotilla.infra.timing import seconds
from flotilla.lifecycle import auto_continue, snapshots
from flotilla.lifecycle.agents import EFFORTS
from flotilla.lifecycle.settings_schema import (
    CHILD,
    CHILD_FIELDS,
    SESSION_GROUPS,
    SessionSettings,
    session_request,
)
from flotilla.sdk import DETAIL_PHASES, is_sdk
from flotilla.usage import cold_cache
from flotilla.usage.usage_left import usage_left

router = APIRouter()
# Seconds between keep-alive comments of a live stream.
KEEP_ALIVE_SECONDS = seconds("FLOTILLA_KEEP_ALIVE_SECONDS", 15)

Empty = pydantic.create_model("Empty")
ModelRequest = pydantic.create_model("ModelRequest", model=str)
EffortRequest = pydantic.create_model(
    "EffortRequest", effort=Literal[EFFORTS], interrupt=(bool, False)
)
ClearRequest = pydantic.create_model(
    "ClearRequest",
    prompt=(str | None, None),
    interrupt=(bool, False),
    compact=(bool, False),
)


class SwitchAgentRequest(pydantic.BaseModel):
    """A target driver and optional settings for the new conversation."""

    driver: Literal[tuple(DRIVERS)]
    from_driver: Literal[tuple(DRIVERS)] | None = None
    model: str | None = None
    effort: Literal[EFFORTS] | None = None
    prompt: str | None = None
    interrupt: bool = False
    include_state_packet: bool = True


_optional_text = (pydantic.StrictStr | None, None)
_disabled = (pydantic.StrictBool, False)
NewChildAgentRequest = pydantic.create_model(
    "NewChildAgentRequest",
    __config__=pydantic.ConfigDict(extra="forbid"),
    title=_optional_text,
    name=_optional_text,
    driver=(pydantic.StrictStr, "antigravity"),
    model=_optional_text,
    effort=(Literal[EFFORTS] | None, None),
    prompt=_optional_text,
    dir=_optional_text,
    isolated=_disabled,
    notify_parent=_disabled,
    fork_from=_optional_text,
    inform_fork=_disabled,
    worktree=_disabled,
    base=_optional_text,
)


class _ChildPatch(pydantic.BaseModel):
    """Update title, isolated, and/or notify_parent on a child session."""

    model_config = pydantic.ConfigDict(extra="forbid")

    @pydantic.model_validator(mode="after")
    def reject_null_booleans(self) -> "ChildSettingsRequest":
        """Reject explicit null for non-nullable boolean settings."""
        for spec in CHILD_FIELDS:
            if (
                spec.default is not None
                and spec.key in self.model_fields_set
                and getattr(self, spec.key) is None
            ):
                raise ValueError(f"{spec.key} cannot be null")
        return self


ChildSettingsRequest = pydantic.create_model(
    "ChildSettingsRequest",
    __base__=_ChildPatch,
    **{spec.key: (spec.type | None, None) for spec in CHILD_FIELDS},
)


class AllowAutoContinueRequest(pydantic.BaseModel):
    """The current usage-limit error shown to the user."""

    error_ts: str

    @pydantic.field_validator("error_ts")
    @classmethod
    def validate_error_time(cls, value: str) -> str:
        """Require a timestamp with a timezone, preserving the board's exact value."""
        if datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("error_ts must include a timezone")
        return value


AnswersRequest = pydantic.create_model("AnswersRequest", answers=dict[str, str])


async def _snapshot_result(task):
    """Keep the snapshot operation running across disconnects."""
    message, version = await refusing(asyncio.shield(task))
    return {"ok": True, "message": message, "snapshot": version}


@router.post("/sessions/{name}/resume")
async def post_resume(name: str, request: Request) -> dict:
    """Start a stopped SDK session again with resume (flotilla resume)."""
    await body_of(request, Empty)
    return await answer(control.resume(R.flotilla, name))


@router.post("/sessions/{name}/clear")
async def post_clear(name: str, request: Request) -> dict:
    """Save a session's conversation as its next snapshot and start it on a new one; it runs on even if the page goes away."""
    body = await body_of(request, ClearRequest)
    return await _snapshot_result(
        snapshots.safe_clear(
            R.flotilla, name, body.prompt, body.interrupt, compact=body.compact
        )
    )


@router.get("/sessions/{name}/handoff-packet")
async def get_handoff_packet(name: str) -> dict:
    """Return a deterministic verified state packet for session name without mutating state."""
    from flotilla.lifecycle import handoff_packet

    return await refusing(handoff_packet.compile_state_packet(R.flotilla, name))


@router.post("/sessions/{name}/switch-agent")
async def post_switch_agent(name: str, request: Request) -> dict:
    """Switch drivers, keeping the operation alive if the page disconnects."""
    body = await body_of(request, SwitchAgentRequest)
    server = R.flotilla
    task = asyncio.create_task(
        snapshots.switch_agent(server, name, **body.model_dump())
    )
    server.tasks.add(task)
    task.add_done_callback(server.tasks.discard)
    return await _snapshot_result(task)


@router.post("/sessions/{name}/resume-usage")
async def post_resume_usage(name: str) -> dict:
    """Release a usage hold immediately, bypassing currently exceeded windows until they reset."""
    from flotilla.coordination.sends import deliver
    from flotilla.usage.usage_pause import resume

    async with R.flotilla.lock:
        session = require_session(name)
        if not resume(R.flotilla, name, session):
            raise HTTPException(409, "Session is not paused for usage")
        await deliver(R.flotilla)
    return {"ok": True}


@router.post("/sessions/{name}/deliver-held")
async def post_deliver_held(name: str, request: Request) -> dict:
    """Release incoming items held while a draft is being edited."""
    from flotilla.coordination import draft_wait

    await body_of(request, Empty)
    async with R.flotilla.lock:
        session = require_session(name)
        queue = R.log.board["draft_wait"].get(session["id"])
        if not queue or queue["released"]:
            return {"released": 0}
        return {"released": await draft_wait.release(R.flotilla, name, session)}


@router.post("/sessions/{name}/flush-wakeups")
async def post_flush_wakeups(name: str, request: Request) -> dict:
    """Flush all cold-cache-held low-urgency wakeups for a session in one wake."""
    await body_of(request, Empty)
    return await refusing(cold_cache.flush_request(R.flotilla, name))


SessionRoleRequest = pydantic.create_model(
    "SessionRoleRequest",
    __config__=pydantic.ConfigDict(extra="forbid"),
    role=Literal["worker", "manager"],
)


@router.post("/sessions/{name}/role")
async def post_session_role(name: str, request: Request) -> dict:
    """Update a session's role; takes effect for runner tools and prompts on next Reload."""
    from flotilla.coordination import questions
    from flotilla.coordination.board_alerts import deliver_alerts, role_alerts

    body = await body_of(request, SessionRoleRequest)
    server = R.flotilla
    async with server.lock:
        session = require_session(name)
        if not is_sdk(session):
            raise HTTPException(409, f"{name}: Role change needs a runner session")
        if session["role"] != body.role:
            previous = session["role"]
            server.log.append(
                {"type": "session_role", "session": session["id"], "role": body.role}
            )
            questions.check_routed_questions(server)
            approvals.check_routed_approvals(server)
            role_alerts(server, name, body.role, previous=previous)
            await deliver_alerts(server)
    return {"role": body.role}


def _register_settings(group: SessionSettings) -> None:
    """Bind the group's request model to its existing endpoint."""
    model = session_request(group)

    @router.post(f"/sessions/{{name}}/{group.slug}", name=f"post_{group.key}_settings")
    async def handler(name: str, request: Request) -> dict:
        body = await body_of(request, model)
        with control_errors(control.Refused):
            return await control.apply_settings(
                R.flotilla, name, group, body.model_dump(exclude_unset=True)
            )


for _group in SESSION_GROUPS:
    _register_settings(_group)


@router.post("/sessions/{name}/allow-auto-continue")
async def post_allow_auto_continue(name: str, request: Request) -> dict:
    """Enable Automatic continue for the error the user is looking at."""
    body = await body_of(request, AllowAutoContinueRequest)
    with control_errors(control.Refused):
        return auto_continue.allow_auto_continue(R.flotilla, name, body.error_ts)


@router.post("/sessions/{name}/handoff-warning/dismiss")
async def post_dismiss_handoff_warning(name: str, request: Request) -> dict:
    """Hide the session's missing-handoff warning until its next conversation; compact and the snapshots stay as they are."""
    await body_of(request, Empty)
    session = require_session(name)
    if session.get("compact") != "missing" or session.get("compact_dismissed"):
        raise HTTPException(409, f"{name} has no handoff warning to dismiss")
    R.log.append({"type": "session_compact_dismissed", "session": session["id"]})
    return {"ok": True}


@router.get("/sessions/{name}/snapshots")
async def get_snapshots(name: str) -> list[dict]:
    """Return a session's snapshots, newest first."""
    with control_errors(control.Unknown):
        return snapshots.list_snapshots(R.flotilla, name)


@router.get("/sessions/{name}/snapshots/{version}/handoff")
async def get_handoff(name: str, version: str) -> dict:
    """Return the handoff stored with a snapshot as {version, ts, text}; 404 without one."""
    with control_errors(control.Unknown):
        return snapshots.read_handoff(R.flotilla, name, version)


@router.post("/sessions/{name}/snapshots/{version}/restore")
async def post_restore(name: str, version: str, request: Request) -> dict:
    """Save a session's conversation, then resume it on a copy of a snapshot; it runs on even if the page goes away."""
    body = await body_of(request, ReloadRequest)
    return await _snapshot_result(
        snapshots.restore(R.flotilla, name, version, body.interrupt)
    )


@router.post("/sessions/{name}/model")
async def post_model(name: str, request: Request) -> dict:
    """Switch an SDK session's model through its runner."""
    body = await body_of(request, ModelRequest)
    return await refusing(control.set_model(R.flotilla, name, body.model))


@router.post("/sessions/{name}/effort")
async def post_effort(name: str, request: Request) -> dict:
    """Switch an SDK session's effort: its runner reconnects resuming the conversation."""
    body = await body_of(request, EffortRequest)
    return await refusing(
        asyncio.shield(
            control.set_effort(R.flotilla, name, body.effort, body.interrupt)
        )
    )


@router.get("/sessions/{name}/subagents")
async def get_subagents(name: str) -> list[dict]:
    """Return the subagents of a Claude session."""
    return await refusing(control.subagents(R.flotilla, name))


@router.post("/sessions/{name}/agents")
async def post_child_agent(name: str, request: Request) -> dict:
    """Create a child agent session under parent session name."""
    body = await body_of(request, NewChildAgentRequest)
    fields = body.model_dump()
    if "driver" not in body.model_fields_set:
        fields["driver"] = None
    return await refusing(
        asyncio.shield(control.start_child_agent(R.flotilla, name, **fields))
    )


@router.post(f"/sessions/{{name}}/{CHILD.slug}")
async def post_child_settings(name: str, request: Request) -> dict:
    """Update title, isolated, and/or notify_parent for child session name."""
    body = await body_of(request, ChildSettingsRequest)
    has_title = "title" in body.model_fields_set
    return await refusing(
        control.set_child_settings(
            R.flotilla, name, has_title=has_title, **body.model_dump()
        )
    )


@router.post("/sessions/{name}/subagents/{agent_id}/send")
async def post_subagent_send(name: str, agent_id: str, request: Request) -> dict:
    """Give the user's text to a subagent of an SDK session: directly while it runs, else through the session."""
    body = await body_of(request, TextRequest)
    return await refusing(control.subagent_send(R.flotilla, name, agent_id, body.text))


@router.post("/sessions/{name}/subagents/{agent_id}/stop")
async def post_subagent_stop(name: str, agent_id: str, request: Request) -> dict:
    """Stop a subagent of an SDK session."""
    await body_of(request, Empty)
    return await answer(control.stop_agent(R.flotilla, name, agent_id))


@router.post("/sessions/{name}/tools/{tool_use_id}/background")
async def post_tool_background(name: str, tool_use_id: str, request: Request) -> dict:
    """Move a running Bash or Agent call of an SDK session to the background; {"backgrounded": false} when the agent could not."""
    await body_of(request, Empty)
    try:
        return await refusing(control.background_tool(R.flotilla, name, tool_use_id))
    except control.AgentError as error:
        raise HTTPException(502, str(error))


@router.post("/sessions/{name}/questions/{question_id}/answer")
async def post_question_answer(name: str, question_id: str, request: Request) -> dict:
    """Answer an AskUserQuestion that an SDK session waits on; question_id is its tool_use id."""
    body = await body_of(request, AnswersRequest)
    return await refusing(
        control.answer_question(R.flotilla, name, question_id, body.answers)
    )


@router.get("/sessions/{name}/live")
async def get_live(name: str) -> StreamingResponse:
    """Stream an SDK session's text and thinking deltas, block ends, tool activity, phase changes, questions and live tool output as Server-Sent Events."""
    server = R.flotilla
    session = server.log.board["sessions"].get(name)
    if session is None or session["kind"] != "sdk":
        raise HTTPException(404, f"{name} is not an SDK session")
    session_id = server.log.session_ids[name]
    queue: asyncio.Queue[dict | None] = asyncio.Queue()

    async def events() -> AsyncIterator[str]:
        link = server.link(name)
        status_event: dict = {
            "type": "status",
            "busy": bool(link and link.busy),
            "phase": link.phase if link else "idle",
        }
        if link and link.phase in DETAIL_PHASES and getattr(link, "phase_detail", None):
            status_event["detail"] = link.phase_detail
        queue.put_nowait(status_event)
        for question in link.questions.values() if link else ():
            queue.put_nowait(
                approvals.enrich_question_event(server, session["id"], question)
            )
        if link and link.background_tasks:
            queue.put_nowait(
                {"type": "background_tasks", "tasks": list(link.background_tasks)}
            )
        for output in getattr(link, "tool_outputs", {}).values():
            queue.put_nowait({**output, "type": "tool_output", "replace": True})
        for block in (getattr(link, "live_blocks", None) or {}).values():
            queue.put_nowait({**block, "type": "delta", "replace": True})
        server.live.setdefault(session_id, set()).add(queue)
        try:
            while True:
                try:
                    line = await asyncio.wait_for(queue.get(), KEEP_ALIVE_SECONDS)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if line is None:
                    return
                yield f"data: {json.dumps(line)}\n\n"
        finally:
            server.live[session_id].discard(queue)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(events(), media_type="text/event-stream", headers=headers)


@router.get("/usage-left")
async def get_usage_left() -> dict:
    """Return the usage limits, their history of the last 7 days and the last rejection."""
    return usage_left(R.flotilla)
