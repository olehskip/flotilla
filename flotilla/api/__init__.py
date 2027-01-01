"""The board's REST API under /api."""

from importlib import import_module

from fastapi import APIRouter, Response

NO_STORE = {"Cache-Control": "private, no-store"}


async def private_response(response: Response) -> None:
    """Prevent caching on routes that return private board data."""
    response.headers.update(NO_STORE)


router = APIRouter()
for _module in (
    "board",
    "bug_reports",
    "messages",
    "cards",
    "stats",
    "retro",
    "control",
    "workspaces",
    "questions",
    "secret_requests",
    "alerts",
    "runs",
    "watches",
    "processes",
    "files",
    "import_sessions",
    "sdk",
    "telegram",
    "settings",
    "client_errors",
    "version",
    "ui_state",
    "worktrees",
):
    router.include_router(import_module(f"{__name__}.{_module}").router)
