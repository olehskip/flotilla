"""HTTP routes for discovering and importing existing native agent sessions."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from pydantic import ConfigDict, StrictStr, create_model

from flotilla import R
from flotilla.api import NO_STORE, private_response
from flotilla.api.control import body_of
from flotilla.control import Failed, Refused
from flotilla.lifecycle import import_sessions as imports

router = APIRouter(dependencies=[Depends(private_response)])

_optional_text = (StrictStr | None, None)
ImportSessionBody = create_model(
    "ImportSessionBody",
    __config__=ConfigDict(extra="forbid"),
    path=StrictStr,
    driver=StrictStr,
    session_id=StrictStr,
    name=_optional_text,
    workspace=_optional_text,
    summary=_optional_text,
    role=_optional_text,
    speaks_to=(list[StrictStr] | None, None),
)


def _driver(driver):
    """Treat an empty filter as all drivers."""
    if driver and driver not in imports.IMPORT_DRIVERS:
        raise HTTPException(
            422, f"unsupported import driver: {driver}", headers=NO_STORE
        )
    return driver or None


@router.get("/import/projects")
async def get_import_projects(driver: str | None = None, q: str | None = None) -> dict:
    """List local project directories discovered across supported native agent stores."""
    selected_driver = _driver(driver)
    projects = await asyncio.to_thread(
        imports.discover_projects, R.flotilla, driver=selected_driver, query=q
    )
    return {"projects": projects, "drivers": list(imports.IMPORT_DRIVERS)}


@router.get("/import/sessions")
async def get_import_sessions(
    path: str | None = None, driver: str | None = None
) -> dict:
    """List resumable native conversations for a directory path."""
    selected_driver = _driver(driver)
    if path is None or not path.strip():
        raise HTTPException(422, "path is required", headers=NO_STORE)
    try:
        return await asyncio.to_thread(
            imports.discover_sessions, path, R.flotilla, driver=selected_driver
        )
    except (Refused, ValueError) as error:
        raise HTTPException(422, str(error), headers=NO_STORE)


@router.post("/import/session")
async def post_import_session(request: Request) -> dict:
    """Import and resume a verified native conversation as a Flotilla SDK session."""
    try:
        body = await body_of(request, ImportSessionBody)
    except RequestValidationError as error:
        raise HTTPException(
            422, jsonable_encoder(error.errors()), headers=NO_STORE
        ) from None
    try:
        return await imports.import_session(R.flotilla, **body.model_dump())
    except Refused as error:
        raise HTTPException(409, str(error), headers=NO_STORE)
    except Failed as error:
        raise HTTPException(500, str(error), headers=NO_STORE)
