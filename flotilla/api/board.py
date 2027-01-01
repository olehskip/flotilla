"""The board, each session's usage and what each session is doing."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictBool

from flotilla import R
from flotilla.control import Unknown
from flotilla.coordination.starred import starred_snapshot
from flotilla.infra.artifacts import artifact_roots
from flotilla.log import STARRED_SECTIONS, parse_ts

router = APIRouter()


def parse_at(at: str | None, parameter: str = "at") -> str | None:
    """Return a time query parameter in the log's ts form; 422 if it is not an ISO time."""
    if at is None:
        return None
    try:
        return parse_ts(at)
    except ValueError:
        raise HTTPException(422, f"{parameter} is not an ISO time: {at}")


@router.get("/board")
async def get_board() -> dict:
    """Return the live board with each session's usage total."""
    return {**R.flotilla.board(), "artifact_roots": artifact_roots()}


@router.get("/starred")
async def get_starred() -> dict:
    """Return the combined Overview: summary, session cards, live feed, settings and saved order."""
    return await starred_snapshot(R.flotilla)


class StarredOrderRequest(BaseModel):
    """Stable session IDs in the user's Overview order."""

    order: list[str]


@router.put("/starred/order")
async def put_starred_order(body: StarredOrderRequest) -> dict:
    """Save the shared Overview order if all IDs still belong to the board."""
    server = R.flotilla
    async with server.lock:
        order = body.order
        known = {session["id"] for session in server.log.board["sessions"].values()}
        if len(order) != len(set(order)):
            raise HTTPException(422, "duplicate session ID in Overview order")
        if not known.issuperset(order):
            raise HTTPException(422, "unknown session ID in Overview order")
        server.log.append({"type": "starred_order", "order": order})
    return {"order": order}


class StarredHiddenRequest(BaseModel):
    """Whether the Overview hides the session with this stable ID."""

    session: str
    hidden: StrictBool


@router.put("/starred/hidden")
async def put_starred_hidden(body: StarredHiddenRequest) -> dict:
    """Hide a session from the shared Overview or restore it, logging only a change."""
    server = R.flotilla
    async with server.lock:
        board = server.log.board
        if server.log.name_of(body.session) is None:
            raise HTTPException(422, "unknown session ID in Overview hiding")
        if body.hidden != (body.session in board["starred_hidden"]):
            server.log.append({"type": "starred_hidden", **body.model_dump()})
    return body.model_dump()


@router.patch("/starred/settings")
async def patch_starred_settings(settings: dict[str, StrictBool]) -> dict[str, bool]:
    """Save changed Overview visibility options and return the complete preferences."""
    unknown = settings.keys() - STARRED_SECTIONS
    if unknown:
        raise HTTPException(
            422, f"unknown Overview setting: {', '.join(sorted(unknown))}"
        )
    server = R.flotilla
    async with server.lock:
        if settings:
            server.log.append({"type": "starred_settings", "settings": settings})
        return dict(server.log.board["starred_settings"])


@router.get("/sessions/{name}/usage")
async def get_usage(name: str) -> dict:
    """Return where a session and each of its subagents spent time and tokens."""
    return await _session_data(name, R.flotilla.usage)


@router.get("/sessions/{name}/doing")
async def get_doing(name: str) -> dict:
    """Return what a session is doing: its live activity, Claude's task list and its running subagents."""
    return await _session_data(name, R.flotilla.doing)


async def _session_data(name, read):
    """Report sessions missing before or during a transcript refresh."""
    if name not in R.log.board["sessions"]:
        raise HTTPException(404, f"unknown session {name}")
    try:
        return await read(name)
    except Unknown as error:
        raise HTTPException(404, str(error)) from error
