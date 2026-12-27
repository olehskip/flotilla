"""The board's settings: one value for all sessions, logged as setting events."""

import asyncio
from typing import Annotated

import pydantic
from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError

from flotilla import R
from flotilla.api.control import body_of
from flotilla.drivers import DRIVERS, base
from flotilla.infra import doctor
from flotilla.lifecycle.settings_schema import (
    NATIVE_GROUP,
    NATIVE_POLICY,
    SETTINGS,
    apply_board_settings,
    board_request,
)
from flotilla.sdk import is_sdk

router = APIRouter()
SettingsRequest = board_request()


@router.get("/tools")
async def get_tools(request: Request, refresh: str | None = None) -> dict:
    """Return availability, version, resolved path, install hints, and startup doctor warnings."""
    force = (refresh or "").strip().lower() in ("1", "true", "yes")
    tools = await doctor.cached_tools_async(refresh=force)
    app_auth = getattr(getattr(request.app, "state", None), "auth", None)
    effective_auth = app_auth if app_auth is not None else R.auth
    auth_mode = effective_auth.mode if effective_auth is not None else None
    startup_warnings = doctor.evaluate_startup_warnings(
        tools,
        settings=R.log.board["settings"],
        config=R.flotilla.config,
        auth_mode=auth_mode,
    )
    return {"tools": tools, "startup_warnings": startup_warnings}


@router.get("/settings", description="Return the board's settings.")
async def get_settings() -> dict:
    return dict(R.log.board["settings"])


@router.post("/settings")
async def post_settings(request: Request) -> dict:
    """Log a setting event for each setting of the body, send the auto-background time to the runners, and return the settings."""
    body = await body_of(request, SettingsRequest)
    apply_board_settings(R.flotilla, body.model_dump(exclude_unset=True))
    return dict(R.log.board["settings"])


@router.get("/settings/schema")
async def get_settings_schema() -> dict:
    """Return board settings and session override metadata without current values."""
    return {"settings": [spec.metadata() for spec in SETTINGS]}


NativeAutoCompactRequest = NATIVE_POLICY.type


def native_policy(
    body: NativeAutoCompactRequest, driver: type[base.Driver]
) -> base.NativeAutoCompact:
    """Validate the policy against the selected driver's native options."""
    options = driver.NATIVE_AUTO_COMPACT
    if options is None:
        raise HTTPException(409, "This driver has no native auto-compaction control")
    if body.mode not in options["modes"]:
        raise HTTPException(
            422, "This driver does not support that auto-compaction mode"
        )
    if body.mode == "custom":
        value = body.value
        if (
            value is None
            or not 0 < value <= options["maximum"]
            or (options["integer"] and type(value) is not int)
        ):
            raise HTTPException(422, "Invalid native auto-compaction threshold")
        return {"mode": "custom", "value": value}
    if "value" in body.model_fields_set:
        raise HTTPException(422, "Only Custom accepts an auto-compaction threshold")
    return {"mode": body.mode}


class NativeRetentionRequest(pydantic.BaseModel):
    """The supplied number of days to retain chats."""

    model_config = pydantic.ConfigDict(extra="forbid")
    days: Annotated[pydantic.StrictInt, pydantic.Field(ge=1, le=base.MAX_SAFE_INTEGER)]


class SessionNativeAutoCompactRequest(pydantic.BaseModel):
    """The driver observed by the user and that driver's override."""

    model_config = pydantic.ConfigDict(extra="forbid")
    driver: pydantic.StrictStr
    native_auto_compact: NativeAutoCompactRequest | None


async def native_settings_body[T: pydantic.BaseModel](
    request: Request, model: type[T]
) -> T:
    """Parse a native settings body without reflecting invalid values."""
    try:
        return await body_of(request, model)
    except (RequestValidationError, ValueError, RecursionError) as error:
        raise HTTPException(422, "Invalid native agent settings") from error


def native_driver(name: str) -> type[base.Driver]:
    """Return a registered driver, or report an unknown driver."""
    if name not in DRIVERS:
        raise HTTPException(404, "Unknown driver")
    return DRIVERS[name]


async def read_native_retention(driver: type[base.Driver]) -> dict:
    """Return native retention or a sanitized error for its own control."""
    try:
        return await asyncio.to_thread(driver.native_retention, R.flotilla.config)
    except base.NativeRetentionError as error:
        message = str(error)
    except OSError:
        message = "Could not read the native settings file"
    return {"mode": "days", "days": None, "configured": None, "error": message}


@router.get("/native-agent-settings")
async def get_native_agent_settings() -> dict:
    """Return each driver's native settings and supported controls."""
    defaults = dict(R.log.board["native_auto_compact"])
    settings = {}
    for name, driver in DRIVERS.items():
        retention = await read_native_retention(driver)
        if driver.NATIVE_AUTO_COMPACT is None and retention["mode"] == "manual":
            continue
        settings[name] = {
            "auto_compact": defaults.get(name, NATIVE_POLICY.default),
            "auto_compact_options": driver.NATIVE_AUTO_COMPACT,
            "retention": retention,
        }
    return {"drivers": settings}


@router.post("/native-agent-settings/{driver}/auto-compact")
async def post_native_auto_compact(driver: str, request: Request) -> dict:
    """Save a board default for the driver."""
    cls = native_driver(driver)
    body = await native_settings_body(request, NativeAutoCompactRequest)
    policy = native_policy(body, cls)
    R.log.append(
        {
            "type": NATIVE_POLICY.board_event,
            "driver": driver,
            "auto_compact": policy,
        }
    )
    return {"auto_compact": policy}


@router.post("/native-agent-settings/{driver}/retention")
async def post_native_retention(driver: str, request: Request) -> dict:
    """Save the driver's native retention setting."""
    cls = native_driver(driver)
    body = await native_settings_body(request, NativeRetentionRequest)
    try:
        retention = await asyncio.to_thread(
            cls.native_retention, R.flotilla.config, body.days
        )
    except base.NativeRetentionError as error:
        raise HTTPException(409, str(error)) from error
    except OSError as error:
        raise HTTPException(500, "Could not update the native settings file") from error
    if retention["mode"] == "manual":
        raise HTTPException(409, "This driver has no automatic chat retention control")
    return retention


@router.post(f"/sessions/{{name}}/{NATIVE_GROUP.slug}")
async def post_session_native_auto_compact(name: str, request: Request) -> dict:
    """Save or clear a session's current driver override."""
    body = await native_settings_body(request, SessionNativeAutoCompactRequest)
    async with R.flotilla.lock:
        session = R.log.board["sessions"].get(name)
        if session is None:
            raise HTTPException(404, "Unknown session")
        if not is_sdk(session):
            raise HTTPException(409, "Native auto-compaction needs a runner session")
        if session["driver"] != body.driver:
            raise HTTPException(409, "The session's driver changed")
        cls = native_driver(body.driver)
        if cls.NATIVE_AUTO_COMPACT is None:
            raise HTTPException(
                409, "This driver has no native auto-compaction control"
            )
        policy = (
            native_policy(body.native_auto_compact, cls)
            if body.native_auto_compact is not None
            else None
        )
        R.log.append(
            {
                "type": NATIVE_GROUP.event_type,
                "session": session["id"],
                "driver": body.driver,
                "native_auto_compact": policy,
            }
        )
    return {"native_auto_compact": policy}
