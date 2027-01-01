"""List, read and create private daily audit reports."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from flotilla import R
from flotilla.api import private_response
from flotilla.lifecycle.settings_schema import RetroHours

router = APIRouter(prefix="/retro", dependencies=[Depends(private_response)])


class RetroRequest(BaseModel):
    """Override the board window for one manual report."""

    model_config = ConfigDict(extra="forbid")
    hours: RetroHours | None = None


@router.get("")
async def history() -> dict:
    """List completed reports in reverse chronological order."""
    return {"reports": await asyncio.to_thread(R.flotilla.retro.history)}


@router.get("/{report_id}")
async def detail(report_id: str) -> dict:
    """Read one report by its generated identifier."""
    report = await asyncio.to_thread(R.flotilla.retro.read, report_id)
    if report is None:
        raise HTTPException(404, "Retro report not found")
    return report


DEFAULT_REQUEST = RetroRequest()


@router.post("/run")
async def run(body: RetroRequest = DEFAULT_REQUEST) -> dict:
    """Generate a report independently of the schedule."""
    return await R.flotilla.retro.run(body.hours)
