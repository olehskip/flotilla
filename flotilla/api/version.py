"""The board's live version, so open pages can tell a new deploy (GET /api/version)."""

from fastapi import APIRouter, HTTPException

from flotilla import R
from flotilla.infra.deploy import COMMIT_ID, commit_subjects, page_version
from flotilla.server import REPO

router = APIRouter()


def checked_id(name: str, value: str | None) -> str | None:
    """The value when it is a commit id (7 to 40 lowercase hex digits) or absent; else a 422."""
    if value is not None and not COMMIT_ID.fullmatch(value):
        raise HTTPException(422, f"{name} is not a commit id: {value}")
    return value


@router.get("/version")
async def get_version(since: str | None = None, until: str | None = None) -> dict:
    """What serve started on, the page build in dist now, and with since and until the commits between them."""
    since = checked_id("since", since)
    until = checked_id("until", until)
    if (since is None) != (until is None):
        raise HTTPException(422, "since and until go together")
    changes = None
    if since is not None and until is not None:
        changes = await commit_subjects(REPO, since, until)
    return {
        "serve_commit": R.log.board["serve_revision"],
        "page": page_version(R.settings.frontend_dist),
        "changes": changes,
    }


@router.get("/deploy-notice")
async def get_deploy_notice() -> dict:
    """Return the last deploy announcement and enough information to detect its restart."""
    notice = R.log.board["deploy_notice"]
    return {
        "notice": notice,
        "boot": R.flotilla.boot_id,
        "page": page_version(R.settings.frontend_dist) if notice else None,
    }
