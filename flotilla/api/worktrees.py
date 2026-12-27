"""Authenticated board inspection and removal of Git worktrees."""

import asyncio
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from flotilla import R, control
from flotilla.api.control import body_of, control_errors
from flotilla.lifecycle import git_work, worktrees

router = APIRouter()
QueryBool = Literal["true", "false"]


class PruneRequest(BaseModel):
    """Choose whether prune may discard changes from inactive stale worktrees."""

    model_config = ConfigDict(extra="forbid")
    force: StrictBool = False


@router.get("/worktrees")
async def get_worktrees(conflicts: QueryBool = "false") -> dict:
    """Return local Git inventory with optional conflict inspection."""
    board = R.flotilla.log.board
    return {
        "worktrees": await worktrees.inventory(board, conflicts=conflicts == "true")
    }


@router.delete("/worktrees/{worktree_id}")
async def delete_worktree(worktree_id: str, force: QueryBool = "false") -> dict:
    """Remove a managed worktree by its stable ID."""
    server = R.flotilla
    async with server.lock:
        row = server.log.board["worktrees"].get(worktree_id)
        if row is None:
            raise HTTPException(404, "unknown managed worktree")
        try:
            return await worktrees.remove(server, row, force=force == "true")
        except worktrees.WorktreeError as error:
            raise HTTPException(409, str(error)) from error


@router.post("/worktrees/prune")
async def prune_worktrees(request: Request) -> dict:
    """Apply managed removal checks to stale rows individually."""
    body = (
        await body_of(request, PruneRequest) if await request.body() else PruneRequest()
    )
    server = R.flotilla
    async with server.lock:
        registry = server.log.board["worktrees"]
        removed, refused = [], []
        for row in await worktrees.inventory(server.log.board):
            if row["managed"] and row["stale"]:
                try:
                    removed.append(
                        await worktrees.remove(
                            server, registry[row["id"]], force=body.force
                        )
                    )
                except worktrees.WorktreeError as error:
                    refused.append({"id": row["id"], "reason": str(error)})
    return {"removed": removed, "refused": refused}


@router.get("/sessions/{name}/git/diff")
async def get_session_diff(
    name: str, scope: Literal["working", "branch"] = "working", file: str | None = None
) -> dict:
    """Return a bounded patch for the current session checkout."""
    server = R.flotilla
    with control_errors(control.Unknown):
        session = control.known_session(server, name)
        directory = session.get("dir")
        if not directory:
            raise HTTPException(400, "Session has no working directory")
        managed = worktrees.current(server.log.board, directory)
        base = None
        if scope == "branch" and managed:
            base = (
                await worktrees.base_tip(managed["repo"], managed["base"])
                or managed["base_commit"]
            )
        try:
            result = await asyncio.to_thread(
                git_work.code_diff, Path(directory), scope, file, base
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if control.known_session(server, name)["id"] != session["id"]:
            raise control.Unknown(f"unknown session {name}")
        return result
