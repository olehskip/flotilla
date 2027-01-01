"""List, register, cancel, and signal serve-managed watches."""

import re

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, StrictFloat, StrictInt, StrictStr

from flotilla import R
from flotilla.api.control import body_of
from flotilla.telemetry.watchers import InvalidWatch, UnavailableWatch, UnknownWatch

router = APIRouter()
HOOK_PATH = re.compile(r"/api/watches/[^/]+/hook")


class NewWatch(BaseModel, extra="forbid"):
    """Read the board's watch definition with its owner name."""

    session: StrictStr
    kind: StrictStr
    params: dict
    max_minutes: StrictInt | StrictFloat | None = None
    max_fires: StrictInt = 1


def owner_id(name: str) -> str:
    """Resolve a board session to its stable owner ID."""
    try:
        return R.flotilla.log.board["sessions"][name]["id"]
    except KeyError:
        raise HTTPException(404, "unknown session") from None


@router.get("/watches", description="List watches across the board or for one session.")
async def get_watches(session: str | None = None) -> list[dict]:
    owner = owner_id(session) if session is not None else None
    return R.flotilla.watchers.list(owner)


@router.post("/watches", description="Register a watch for the selected session.")
async def post_watch(request: Request, response: Response) -> dict:
    body = await body_of(request, NewWatch)
    try:
        watch = await R.flotilla.watchers.create(
            owner_id(body.session), body.model_dump(exclude={"session"})
        )
    except InvalidWatch as error:
        raise HTTPException(422, str(error)) from None
    except UnavailableWatch as error:
        raise HTTPException(409, str(error)) from None
    except UnknownWatch as error:
        raise HTTPException(404, str(error)) from None
    response.headers["Cache-Control"] = "no-store"
    return watch


@router.delete("/watches/{watch_id}")
async def delete_watch(watch_id: str) -> dict:
    """Cancel a watch without interrupting its owner."""
    server = R.flotilla
    async with server.lock:
        try:
            return server.watchers.cancel(watch_id)
        except UnknownWatch as error:
            raise HTTPException(404, str(error)) from None


@router.post(
    "/watches/{watch_id}/hook",
    status_code=204,
    description="Consume only the bearer that belongs to this watch.",
)
async def post_hook(watch_id: str, request: Request) -> Response:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        raise HTTPException(404, "unknown watch")
    server = R.flotilla
    async with server.lock:
        try:
            server.watchers.hook(watch_id, token)
        except UnknownWatch as error:
            raise HTTPException(404, str(error)) from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
