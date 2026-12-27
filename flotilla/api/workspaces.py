"""Workspaces and notes from the board."""

from fastapi import APIRouter, Request
from pydantic import StrictBool, create_model

from flotilla import R
from flotilla.api.control import body_of, control_errors
from flotilla.control import Refused
from flotilla.coordination import workspaces

router = APIRouter()
WorkspaceRequest = create_model("WorkspaceRequest", name=str)
WorkspaceUpdate = create_model(
    "WorkspaceUpdate", name=(str | None, None), sessions=(list[str] | None, None)
)
NoteRequest = create_model(
    "NoteRequest", workspace=(str | None, None), session=(str | None, None), text=str
)
NoteUpdate = create_model(
    "NoteUpdate",
    text=(str | None, None),
    done=(StrictBool | None, None),
    before=(str | None, None),
)
FactRequest = create_model("FactRequest", text=str, source=(str | None, None))
FactUpdate = create_model(
    "FactUpdate", text=(str | None, None), source=(str | None, None)
)


def answered(call, *args):
    """Call a workspace operation on the board; unknown workspaces and notes are 404, refusals 409."""
    with control_errors(Refused):
        return call(R.flotilla, *args)


@router.get("/workspaces", description="Return the workspaces in id order.")
async def get_workspaces() -> list[dict]:
    return workspaces.workspaces(R.flotilla)


@router.post("/workspaces", description="Make a workspace.")
async def post_workspace(request: Request) -> dict:
    body = await body_of(request, WorkspaceRequest)
    return {"id": answered(workspaces.add_workspace, body.name)}


@router.post("/workspaces/{workspace_id}")
async def post_workspace_update(workspace_id: str, request: Request) -> dict:
    """Rename a workspace and/or set its sessions."""
    body = await body_of(request, WorkspaceUpdate)
    return answered(workspaces.update_workspace, workspace_id, body.name, body.sessions)


@router.post("/workspaces/{workspace_id}/delete")
async def post_workspace_delete(workspace_id: str) -> dict:
    """Delete a workspace and its notes."""
    async with R.flotilla.lock:
        answered(workspaces.delete_workspace, workspace_id)
    return {"id": workspace_id}


@router.post("/notes", description="Add a note to a workspace or a session.")
async def post_note(request: Request) -> dict:
    body = await body_of(request, NoteRequest)
    return {
        "id": answered(workspaces.add_note, body.workspace, body.session, body.text)
    }


@router.post("/notes/{note_id}", description="Change, check or move a note.")
async def post_note_update(note_id: str, request: Request) -> dict:
    body = await body_of(request, NoteUpdate)
    return answered(
        workspaces.update_note, note_id, body.model_dump(exclude_unset=True)
    )


@router.post("/notes/{note_id}/delete", description="Delete a note.")
async def post_note_delete(note_id: str) -> dict:
    answered(workspaces.delete_note, note_id)
    return {"id": note_id}


@router.get("/workspaces/{workspace_id}/facts")
async def get_workspace_facts(workspace_id: str) -> dict:
    """Return a workspace's shared facts and shared starred files."""
    return answered(workspaces.workspace_facts_view, workspace_id)


@router.post("/workspaces/{workspace_id}/facts")
async def post_workspace_fact(workspace_id: str, request: Request) -> dict:
    """Add a shared fact to a workspace."""
    body = await body_of(request, FactRequest)
    fact = answered(workspaces.add_fact, workspace_id, body.text, body.source)
    return {"id": fact["id"], "fact": fact}


@router.post("/workspace-facts/{fact_id}")
async def post_workspace_fact_update(fact_id: str, request: Request) -> dict:
    """Update a shared workspace fact's text and/or source."""
    body = await body_of(request, FactUpdate)
    return answered(
        workspaces.update_fact, fact_id, body.model_dump(exclude_unset=True)
    )


@router.post("/workspace-facts/{fact_id}/delete")
async def post_workspace_fact_delete(fact_id: str) -> dict:
    """Delete a shared workspace fact."""
    answered(workspaces.delete_fact, fact_id)
    return {"id": fact_id}
