"""List and resolve Flotilla bug reports."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from flotilla import R
from flotilla.api import private_response
from flotilla.telemetry.alarm_base import AlertLifecycle

router = APIRouter(prefix="/bugs", dependencies=[Depends(private_response)])


class Resolution(BaseModel):
    """Accept an optional resolution note."""

    note: str | None = None


@router.get("")
async def list_bugs(status: Literal["open", "resolved", "all"] = "all") -> list[dict]:
    """Return reports newest first, including reports from forgotten sessions."""
    return [
        row
        for row in reversed(R.log.board["bug_reports"].values())
        if status == "all" or row["status"] == status
    ]


@router.post("/{bug_id}/resolve")
async def resolve_bug(bug_id: str, body: Resolution | None = None) -> dict:
    """Resolve the report and its alert once, preserving the original note on retry."""
    row = R.log.board["bug_reports"].get(bug_id)
    if row is None:
        raise HTTPException(404, "unknown bug report")
    if row["status"] == "open":
        R.log.append_many(
            [
                {
                    "type": "bug_report_resolve",
                    "id": bug_id,
                    "note": body.note if body else None,
                },
                AlertLifecycle(R.flotilla, "bug_report").resolution_event(
                    row["alert_id"]
                ),
            ]
        )
    return row
