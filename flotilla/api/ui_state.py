"""Shared UI state stored in the event log: tabs, recent sessions, view and table preferences."""

from functools import partial
from typing import Annotated, Literal

import pydantic
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from flotilla import R
from flotilla.api.control import limited_body, validate_body

router = APIRouter()
MAX_BODY_BYTES = 262144


def _require_slash(value: str) -> str:
    """Reject tab addresses that do not start with '/'."""
    if not value.startswith("/"):
        raise ValueError("must start with '/'")
    return value


SlashPath = Annotated[str, pydantic.AfterValidator(_require_slash)]
NonNegNumber = Annotated[
    pydantic.StrictInt | pydantic.StrictFloat, pydantic.Field(ge=0, allow_inf_nan=False)
]
NonNegInt = Annotated[pydantic.StrictInt, pydantic.Field(ge=0)]
NonEmptyStr = Annotated[str, pydantic.Field(min_length=1)]
PaneTab = Literal[
    "chat",
    "questions",
    "agents",
    "overview",
    "usage",
    "messages",
    "memory",
    "git",
    "notes",
]


class _UiModel(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")


_ui_model = partial(pydantic.create_model, __base__=_UiModel)
_from_url = (SlashPath | None, pydantic.Field(default=None, alias="from"))
TabEntry = _ui_model(
    "TabEntry",
    id=NonEmptyStr,
    url=SlashPath,
    pinned=pydantic.StrictBool,
    from_=_from_url,
)
ClosedTabEntry = _ui_model("ClosedTabEntry", url=SlashPath, from_=_from_url)
TabsState = _ui_model(
    "TabsState",
    tabs=Annotated[list[TabEntry], pydantic.Field(min_length=1)],
    closed=list[ClosedTabEntry],
)
SessionTabsState = _ui_model(
    "SessionTabsState",
    tabs=list[TabEntry],
    closed=list[ClosedTabEntry],
)
PaneStrips = _ui_model(
    "PaneStrips",
    doing=pydantic.StrictBool,
    notes=pydantic.StrictBool,
)
PaneState = _ui_model(
    "PaneState",
    tab=PaneTab,
    strips=PaneStrips,
    collapsed=(pydantic.StrictBool, False),
)


ThinkingMode = Literal["off", "short", "full"]


class _ActivityVisibility(_UiModel):
    delegates: pydantic.StrictBool = None  # type: ignore[assignment]
    tools: pydantic.StrictBool = None  # type: ignore[assignment]


class _SessionVisibility(_ActivityVisibility):
    thinking: ThinkingMode = None  # type: ignore[assignment]


class _ChatVisibility(_ActivityVisibility):
    sessions: dict[NonEmptyStr, _SessionVisibility] = None  # type: ignore[assignment]


class UiStatePatch(_UiModel):
    """Partial update across the shared UI state keys."""

    tabs: TabsState = None  # type: ignore[assignment]
    session_tabs: SessionTabsState = None  # type: ignore[assignment]
    recent_sessions: Annotated[list[NonEmptyStr], pydantic.Field(max_length=30)] = None  # type: ignore[assignment]
    thinking: ThinkingMode = None  # type: ignore[assignment]
    chat_visibility: _ChatVisibility = None  # type: ignore[assignment]
    sessions_sort: (
        Annotated[str, pydantic.Field(min_length=1, max_length=64)] | None
    ) = None
    session_details: pydantic.StrictBool = None  # type: ignore[assignment]
    panes: dict[str, PaneState] = None  # type: ignore[assignment]
    workspace_blocks: dict[str, pydantic.StrictBool] = None  # type: ignore[assignment]
    starred_layout: Literal["cards", "rows"] = None  # type: ignore[assignment]
    starred_density: Literal["comfortable", "compact"] = None  # type: ignore[assignment]
    starred_seen: dict[str, NonNegNumber] = None  # type: ignore[assignment]


SharedUiKey = Literal[tuple(UiStatePatch.model_fields)]


class UiStatePut(_UiModel):
    """PUT /api/ui-state request payload."""

    state: UiStatePatch
    base_revs: dict[SharedUiKey, NonNegInt] | None = None
    seed: pydantic.StrictBool = False


def _same_value(a: object, b: object) -> bool:
    """Return whether two JSON values match in exact type and value (True != 1, 1 != 1.0)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_value(a[key], b[key]) for key in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_value(x, y) for x, y in zip(a, b))
    return a == b


@router.get("/ui-state")
async def get_ui_state() -> dict:
    """Return the shared UI state and per-key revisions."""
    board = R.flotilla.log.board
    return {"state": dict(board["ui_state"]), "revs": dict(board["ui_state_revs"])}


@router.put("/ui-state", response_model=None)
async def put_ui_state(request: Request) -> dict | JSONResponse:
    """Update shared UI state entries (checking optional base_revs, or seed once when empty)."""
    raw_bytes = await limited_body(request, MAX_BODY_BYTES, "ui state")
    body = validate_body(raw_bytes, UiStatePut)
    updates = body.state.model_dump(exclude_unset=True, by_alias=True)
    server = R.flotilla
    async with server.lock:
        current = server.log.board["ui_state"]
        revs = server.log.board["ui_state_revs"]
        if body.seed and current:
            return await get_ui_state()
        if body.base_revs is not None:
            conflicts = [
                key for key in updates if body.base_revs.get(key, 0) != revs.get(key, 0)
            ]
            if conflicts:
                detail = f"stale ui_state revision for {', '.join(conflicts)}"
                return JSONResponse(
                    {"detail": detail, **await get_ui_state(), "conflicts": conflicts},
                    status_code=409,
                )
        changed = {
            key: value
            for key, value in updates.items()
            if key not in current or not _same_value(current[key], value)
        }
        if changed:
            server.log.append({"type": "ui_state", "state": changed})
        return await get_ui_state()
