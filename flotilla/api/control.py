"""Session control from the board: start, send to, interrupt, stop, forget, rename, flag and reload sessions; chat and harness."""

import asyncio
import hashlib
import json
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, StrictBool, StrictStr, ValidationError, create_model

from flotilla import R, control
from flotilla.api import NO_STORE
from flotilla.api.board import parse_at
from flotilla.coordination import unread_alerts
from flotilla.lifecycle import inspector, memory
from flotilla.lifecycle.agents import EFFORTS, ROLES
from flotilla.sdk import is_sdk, runner_call

router = APIRouter()
MAX_LIMIT = 1000
IMAGE_CACHE = "private, max-age=31536000, immutable"

_optional_text = (str | None, None)
SessionRow = create_model(
    "SessionRow",
    name=str,
    model=_optional_text,
    effort=(Literal[EFFORTS] | None, None),
    dir=_optional_text,
    task=_optional_text,
    summary=_optional_text,
    speaks_to=(list[str], []),
    repo=_optional_text,
    base=_optional_text,
    role=(Literal[ROLES] | None, None),
    driver=(str, "claude"),
)
NewSessions = create_model("NewSessions", sessions=list[SessionRow])

SendRequest = create_model(
    "SendRequest",
    text=str,
    preserve_draft=(StrictBool, False),
    expected_draft_version=(StrictStr | None, None),
    expected_session_id=(StrictStr | None, None),
)
DraftRequest = create_model("DraftRequest", text=str, draft_version=(StrictStr, ""))
RenameRequest = create_model("RenameRequest", name=str)
TextRequest = create_model("TextRequest", text=str)
FlagsRequest = create_model("FlagsRequest", flags=list[str])
ReloadSessions = create_model("ReloadSessions", names=list[str])
ReloadRequest = create_model("ReloadRequest", interrupt=(bool, False))

MemoryWrite = create_model(
    "MemoryWrite",
    **dict.fromkeys(("text", "name", "description", "type"), (str | None, None)),
)
MemoryNew = create_model(
    "MemoryNew", file=str, name=str, description=str, type=str, text=str
)
UploadRequest = create_model("UploadRequest", name=str, media_type=str, data=str)
SessionSeenRequest = create_model("SessionSeenRequest", ts=(StrictStr | None, None))


def control_status(error):
    """Match Unknown before its parent Refused."""
    if isinstance(error, control.Unknown):
        return 404
    return 500 if isinstance(error, control.Failed) else 409


@contextmanager
def control_errors(*errors, headers=None):
    """Translate only the errors declared by this operation. Unknown subclasses Refused."""
    try:
        yield
    except errors as error:
        raise HTTPException(
            control_status(error), str(error), headers=headers
        ) from error


async def locked_action(operation, *args, headers=None, **kwargs):
    """Run a synchronous board action under the lock and translate refusals."""
    with control_errors(control.Refused, headers=headers):
        async with R.flotilla.lock:
            return operation(R.flotilla, *args, **kwargs)


def require_session(name: str) -> dict:
    """Resolve the current board session or return the control API's 404."""
    with control_errors(control.Unknown):
        return control.known_session(R.flotilla, name)


async def limited_body(request: Request, limit: int, label: str) -> bytes:
    """Read the request body up to limit bytes, raising 413 if exceeded."""
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, f"{label} takes at most {limit} bytes")
    return bytes(body)


async def body_of[T: BaseModel](request: Request, model: type[T]) -> T:
    """Validate a request regardless of its content type."""
    return validate_body(await request.body(), model)


def validate_body[T: BaseModel](raw: bytes, model: type[T]) -> T:
    """Use the same 422 errors for ordinary and size-limited requests."""
    try:
        return model.model_validate(json.loads(raw))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise RequestValidationError(
            [{"type": "json_invalid", "loc": ["body"], "msg": "body is not JSON"}]
        )
    except ValidationError as error:
        raise RequestValidationError(error.errors(include_url=False))


async def refusing(operation):
    """Await an operation and return its result; unknown things are 404, refusals 409, failures 500."""
    with control_errors(control.Refused, control.Failed):
        return await operation


async def answer(operation) -> dict:
    """Await a control operation and return {"message"}; unknown sessions are 404, refusals 409, failures 500."""
    return {"message": await refusing(operation)}


@router.post("/sessions")
async def post_sessions(request: Request) -> list[dict]:
    """Start the sessions of the body in order; each row gets its result."""
    body = await body_of(request, NewSessions)
    from flotilla.drivers import DRIVERS

    unknown = next(
        (row.driver for row in body.sessions if row.driver not in DRIVERS), None
    )
    if unknown is not None:
        raise HTTPException(
            409, f"unknown driver {unknown}; drivers: {', '.join(DRIVERS)}"
        )
    return await control.new_sessions(
        R.flotilla, [row.model_dump() for row in body.sessions]
    )


@router.post("/sessions/{name}/send")
async def post_send(name: str, request: Request) -> dict:
    """Add the user's text to a session's send queue; the poll sends it to the runner."""
    body = await body_of(request, SendRequest)
    with control_errors(control.Refused):
        return await control.send(R.flotilla, name, **body.model_dump())


@router.get("/sessions/{name}/queue")
async def get_queue(name: str) -> list[dict]:
    """Return a session's last send queue items, oldest first."""
    with control_errors(control.Unknown):
        return control.session_queue(R.flotilla, name)


@router.get("/sessions/{name}/queue/{send_id}/images/{k}")
async def get_queued_image(name: str, send_id: str, k: int) -> Response:
    """Return the image bytes while the send's upload is still available."""
    with control_errors(control.Unknown):
        data, media_type = await asyncio.to_thread(
            control.queued_image, R.flotilla, name, send_id, k
        )
    return Response(data, media_type=media_type, headers=NO_STORE)


@router.post("/sessions/{name}/queue/{send_id}/{action}")
async def post_queue_item(name: str, send_id: str, action: Literal["cancel"]) -> dict:
    """Cancel a queued item."""
    with control_errors(control.Refused):
        return control.cancel_send(R.flotilla, name, send_id)


def _session_action(action: str, description: str) -> None:
    """Build a bodyless session command with the standard message response."""

    @router.post(
        f"/sessions/{{name}}/{action}", name=f"post_{action}", description=description
    )
    async def handler(name: str) -> dict:
        return await answer(getattr(control, action)(R.flotilla, name))


_session_action("interrupt", "Interrupt a session's turn through its runner.")
_session_action("stop", "Stop a session's runner.")
_session_action("forget", "Remove a session that no longer runs from the board.")


@router.post("/sessions/{name}/rename", description="Rename a session.")
async def post_rename(name: str, request: Request) -> dict:
    body = await body_of(request, RenameRequest)
    return await answer(control.rename(R.flotilla, name, body.name))


@router.post("/sessions/{name}/flags")
async def post_flags(name: str, request: Request) -> dict:
    """Set a session's flags; unknown sessions are 404, refused flags 409."""
    body = await body_of(request, FlagsRequest)
    with control_errors(control.Refused):
        return {"flags": control.set_flags(R.flotilla, name, body.flags)}


@router.post("/sessions/{name}/summary")
async def post_summary(name: str, request: Request) -> dict:
    """Set a session's summary; unknown sessions are 404, a long summary 409."""
    body = await body_of(request, TextRequest)
    with control_errors(control.Refused):
        return {"summary": await control.set_summary(R.flotilla, name, body.text)}


@router.put("/sessions/{name}/draft")
async def put_draft(name: str, request: Request) -> dict:
    """Set or clear a session's message draft; unknown sessions are 404, an oversized draft 409."""
    body = await body_of(request, DraftRequest)
    with control_errors(control.Refused):
        return {"draft": await control.set_draft(R.flotilla, name, **body.model_dump())}


@router.post("/sessions/{name}/seen")
async def post_session_seen(name: str, request: Request) -> dict:
    """Record that the user viewed a session's chat and resolve covered new_message alerts."""
    parsed_ts = parse_at((await body_of(request, SessionSeenRequest)).ts, "ts")
    with control_errors(control.Unknown):
        return await unread_alerts.mark_session_seen(R.flotilla, name, parsed_ts)


@router.post("/sessions/{name}/read")
async def post_session_read(name: str, request: Request) -> dict:
    """Persist the cursor used by unread badges independently of alert preferences."""
    target = parse_at((await body_of(request, SessionSeenRequest)).ts, "ts")
    if target is None:
        raise HTTPException(422, "ts is required")
    server = R.flotilla
    async with server.lock:
        session = require_session(name)
        current = session.get("chat_read_ts")
        limit = parse_at(unread_alerts.latest_assistant_ts(server, name))
        if (
            limit is not None
            and target <= limit
            and (current is None or target > current)
        ):
            server.log.append(
                {"type": "session_read", "session": session["id"], "seen_ts": target}
            )
            current = target
    return {"chat_read_ts": current}


@router.post("/sessions/{name}/reload")
async def post_reload(name: str, request: Request) -> dict:
    """Replace the runner and resume the same conversation."""
    body = await body_of(request, ReloadRequest)
    return await answer(
        asyncio.shield(control.reload(R.flotilla, name, body.interrupt))
    )


@router.post("/reload-sessions")
async def post_reload_sessions(request: Request) -> list[dict]:
    """Reload the named sessions one after another; busy, stopped, unknown and non-SDK sessions are skipped with why."""
    body = await body_of(request, ReloadSessions)
    return await asyncio.shield(control.reload_each(R.flotilla, body.names))


@router.post("/reload-stale")
async def post_reload_stale() -> list[dict]:
    """Reload every idle, running SDK session whose harness is stale."""
    return await asyncio.shield(control.reload_stale(R.flotilla))


@router.get("/sessions/{name}/git")
async def get_session_git(name: str) -> dict:
    """Return the session's observed commits, pushes and merge requests."""
    with control_errors(control.Unknown):
        return await control.session_git(R.flotilla, name)


@router.get("/sessions/{name}/chat")
async def get_chat(
    name: str,
    after: str | None = Query(None, pattern=r"^\d+$"),
    limit: int = 200,
    q: str | None = Query(None, min_length=1),
    around: int | None = Query(None, ge=0),
    since: str | None = None,
    timeline_from: int | None = Query(None, ge=0),
) -> dict:
    """Return a session's conversation, oldest first: the last limit items, the items after the cursor, the page around an item or from a time on; or with q, the items that hold q.

    The first given of q, around, since and after is used.
    """
    return await chat_page(name, None, after, limit, q, around, since, timeline_from)


@router.get("/sessions/{name}/subagents/{agent}/chat")
async def get_subagent_chat(
    name: str,
    agent: str,
    after: str | None = Query(None, pattern=r"^\d+$"),
    limit: int = 200,
    q: str | None = Query(None, min_length=1),
    around: int | None = Query(None, ge=0),
    since: str | None = None,
) -> dict:
    """Return a subagent's conversation as the session's chat route does."""
    return await chat_page(name, agent, after, limit, q, around, since)


async def chat_page(
    name: str,
    agent: str | None,
    after: str | None,
    limit: int,
    q: str | None,
    around: int | None,
    since: str | None,
    timeline_from: int | None = None,
) -> dict:
    """Answer a chat request for a session, or its subagent agent: the first given of q, around, since and after is used."""
    limit = max(0, min(limit, MAX_LIMIT))
    start = int(after) if after is not None else None
    with control_errors(control.Unknown):
        if q is not None:
            return await control.chat_search(R.flotilla, name, q, agent)
        if around is not None or since is not None:
            start = await control.chat_start(
                R.flotilla, name, around, parse_at(since, "since"), limit, agent
            )
        retained = (
            timeline_from
            if around is None and since is None and after is not None
            else None
        )
        return await control.chat(
            R.flotilla,
            name,
            start,
            limit,
            agent,
            timeline=agent is None,
            timeline_from=retained,
        )


@router.post("/sessions/{name}/uploads")
async def post_upload(name: str, request: Request) -> dict:
    """Store an image for the session under state/uploads and return its path, media type and size."""
    body = await body_of(request, UploadRequest)
    with control_errors(control.Refused):
        return await control.upload(
            R.flotilla, name, body.name, body.media_type, body.data
        )


@router.get("/sessions/{name}/chat/{index}/images/{k}")
async def get_chat_image(name: str, index: int, k: int, request: Request) -> Response:
    """Return image k of a chat item: its bytes and media type, cached for good."""
    return await image_response(name, None, index, k, request)


@router.get("/sessions/{name}/subagents/{agent}/chat/{index}/images/{k}")
async def get_subagent_chat_image(
    name: str, agent: str, index: int, k: int, request: Request
) -> Response:
    """Return image k of a subagent's chat item, as the session's image route does."""
    return await image_response(name, agent, index, k, request)


async def image_response(
    name: str, agent: str | None, index: int, k: int, request: Request
) -> Response:
    """Serve the current conversation's image with immutable caching and ETag revalidation."""
    with control_errors(control.Unknown):
        data, media_type = await control.chat_image(
            R.flotilla, name, index, k, agent, request.query_params.get("c")
        )
    headers = {
        "Cache-Control": IMAGE_CACHE,
        "ETag": f'"{hashlib.sha1(data).hexdigest()}"',
    }
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=media_type, headers=headers)


@router.get("/sessions/{name}/compactions")
async def get_compactions(name: str) -> list[dict]:
    """Return a session's compactions, oldest first."""
    with control_errors(control.Unknown):
        return await control.compactions(R.flotilla, name)


@router.get("/sessions/{name}/memory")
async def get_memory(name: str) -> dict:
    """Return the memory folder of a Claude session's project: its index and its files, newest first."""
    with control_errors(control.Unknown):
        return await control.memory(R.flotilla, name)


async def memory_answer(operation) -> dict:
    """Await a memory change and return the folder; unknown sessions are 404, refusals 409."""
    with control_errors(control.Refused, memory.Refused):
        return await operation


@router.post("/sessions/{name}/memory")
async def post_memory_new(name: str, request: Request) -> dict:
    """Create a memory file and add its line to MEMORY.md; return the folder."""
    body = await body_of(request, MemoryNew)
    fields = body.model_dump(exclude={"file", "text"})
    return await memory_answer(
        control.new_memory(R.flotilla, name, body.file, fields, body.text)
    )


@router.post("/sessions/{name}/memory/undo")
async def post_memory_undo(name: str) -> dict:
    """Restore the last change of the session's memory folder; return the folder."""
    return await memory_answer(control.undo_memory(R.flotilla, name))


@router.post("/sessions/{name}/memory/{file}")
async def post_memory_write(name: str, file: str, request: Request) -> dict:
    """Rewrite a memory file, keeping the frontmatter fields and text not given; return the folder."""
    body = await body_of(request, MemoryWrite)
    fields = body.model_dump(exclude={"text"}, exclude_none=True)
    return await memory_answer(
        control.write_memory(R.flotilla, name, file, body.text, fields)
    )


@router.post("/sessions/{name}/memory/{file}/delete")
async def post_memory_delete(name: str, file: str) -> dict:
    """Remove a memory file and its MEMORY.md line; return the folder."""
    return await memory_answer(control.delete_memory(R.flotilla, name, file))


@router.post("/sessions/{name}/memory-index")
async def post_memory_index(name: str, request: Request) -> dict:
    """Rewrite MEMORY.md; return the folder."""
    body = await body_of(request, TextRequest)
    return await memory_answer(control.write_memory_index(R.flotilla, name, body.text))


@router.get("/harness")
async def get_harness() -> dict:
    """Return the harness file, its last change, its versions and how many sessions are current, stale or unknown."""
    return control.harness_info(R.flotilla)


@router.get("/sessions/{name}/inspector")
async def session_inspector(name: str) -> dict:
    """Inspect the saved session prompt."""
    return await _inspect(name, None)


@router.get("/sessions/{name}/delegates/{delegate_id}/inspector")
async def delegate_inspector(name: str, delegate_id: str) -> dict:
    """Inspect one delegate belonging to this session."""
    return await _inspect(name, delegate_id)


async def _inspect(name: str, delegate_id: str | None) -> dict:
    """Authorize both identities before requesting any launch or disk evidence."""
    server = R.flotilla
    board = server.log.board
    session = board["sessions"].get(name)
    row = board["delegates"].get(delegate_id)
    if not session or (
        delegate_id is not None and (not row or row["session"] != session["id"])
    ):
        raise HTTPException(404, "Unknown inspector target")
    evidence = None
    if is_sdk(session) and session["session_id"]:
        evidence = await runner_call(
            server,
            session,
            {"op": "inspector", "owner": session["id"], "delegate": delegate_id},
            seconds=1,
        )
    if (
        board["sessions"].get(name) is not session
        or board["delegates"].get(delegate_id) is not row
    ):
        raise HTTPException(404, "Unknown inspector target")
    return await asyncio.to_thread(
        inspector.inspect_target, server, name, session, row, evidence or {}
    )
