"""The session files on this host and the user's Ping."""

import asyncio
import hashlib
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, StrictBool, StrictStr

from flotilla import R, control
from flotilla.api import NO_STORE
from flotilla.api.control import body_of, control_errors
from flotilla.infra import artifacts, files

router = APIRouter()


class FileKey(BaseModel, extra="forbid"):
    """Accept only an opaque key from a Files row."""

    key: StrictStr


class ArtifactStar(BaseModel, extra="forbid"):
    """Set the desired state of a session file's star."""

    kind: Literal["path", "abs"]
    value: StrictStr
    starred: StrictBool
    expected_session_id: StrictStr | None = None


@router.get("/files")
async def get_files() -> dict:
    """Return the last file metadata and volume capacity sample."""
    return R.flotilla.files.reply()


@router.post("/files/ping")
async def post_file_ping(request: Request) -> dict:
    """Ask a file's owning session whether the file is still needed."""
    target = await body_of(request, FileKey)
    with control_errors(control.Refused):
        return {"id": await files.ping(R.flotilla, target.key)}


def artifact_session(name: str) -> dict:
    """Return the current session whose artifacts are requested."""
    session = R.log.board["sessions"].get(name)
    if session is None:
        raise HTTPException(404, "Unknown session")
    return session


def _read_artifact(directory, state, value, absolute):
    """Use the same legacy path rules for the viewer and saved locators."""
    return artifacts.read(directory, state, value, absolute, include_legacy_path=True)


def starred_details(
    directory: str | None, state: Path, saved: list[dict[str, str]]
) -> list[dict]:
    """Describe saved locators using the same read checks as the viewer."""
    entries = []
    seen = set()
    for locator in saved:
        try:
            file = _read_artifact(
                directory, state, locator["value"], locator["kind"] == "abs"
            )
        except artifacts.ArtifactError:
            entry = {**locator, "mtime": None, "missing": True}
        else:
            if "legacy_path" in file:
                locator = {"kind": "path", "value": file["path"]}
            entry = {**locator, "mtime": file["mtime"], "missing": False}
        key = (entry["kind"], entry["value"])
        if key not in seen:
            seen.add(key)
            entries.append(entry)
    return entries


async def _starred(directory, state, saved, response):
    """Describe the saved stars without allowing the browser to cache them."""
    entries = []
    if saved:
        entries = await asyncio.to_thread(starred_details, directory, state, saved)
    response.headers.update(NO_STORE)
    return entries


@router.get("/sessions/{name}/artifacts")
async def get_artifacts(name: str, response: Response) -> dict:
    """Discover reviewable files and describe the session's saved stars."""
    session = artifact_session(name)
    directory = session.get("dir")
    state = R.flotilla.config.state
    saved = R.log.board["session_file_stars"].get(session["id"], [])
    try:
        result = await asyncio.to_thread(artifacts.discover, directory, state)
    except artifacts.ArtifactError as error:
        if not saved:
            raise HTTPException(error.status, str(error)) from error
        result = {"specs": [], "decision_log": None, "docs": []}
    result["starred"] = await _starred(directory, state, saved, response)
    return result


@router.post("/sessions/{name}/artifacts/star")
async def post_artifact_star(name: str, request: Request, response: Response) -> dict:
    """Save an admitted file's canonical locator or remove a saved locator."""
    target = await body_of(request, ArtifactStar)
    server = R.flotilla
    state = server.config.state
    session = artifact_session(name)
    session_id = session["id"]
    directory = session.get("dir")
    if (
        target.expected_session_id is not None
        and target.expected_session_id != session_id
    ):
        raise HTTPException(409, "Session changed")
    locator = {"kind": target.kind, "value": target.value}
    aliases = [locator]
    file = None
    if target.starred or Path(target.value).suffix in artifacts.MERMAID_SUFFIXES:
        try:
            file = await asyncio.to_thread(
                _read_artifact, directory, state, target.value, target.kind == "abs"
            )
        except artifacts.ArtifactError as error:
            if target.starred:
                raise HTTPException(error.status, str(error)) from error
    if file and (target.starred or "legacy_path" in file):
        value = file["path"]
        locator = {"kind": "abs" if value.startswith("/") else "path", "value": value}
        aliases.append(locator)
        if legacy_path := file.get("legacy_path"):
            aliases.append({"kind": "abs", "value": legacy_path})
    async with server.lock:
        current = artifact_session(name)
        if current["id"] != session_id or (
            file is not None and current.get("dir") != directory
        ):
            raise HTTPException(409, "Session changed")
        directory = current.get("dir")
        saved = server.log.board["session_file_stars"].get(session_id, [])
        existing = [entry for entry in saved if entry in aliases]
        changed = ([] if existing else [locator]) if target.starred else existing
        if changed:
            server.log.append_many(
                [
                    {
                        "type": "session_file_star",
                        "session": session_id,
                        **entry,
                        "starred": target.starred,
                    }
                    for entry in changed
                ]
            )
            saved = server.log.board["session_file_stars"].get(session_id, [])
    return {"starred": await _starred(directory, state, saved, response)}


@router.get("/sessions/{name}/artifact")
async def get_artifact(name: str, request: Request, response: Response) -> dict:
    """Read a session artifact or an explicitly authorized absolute text path."""
    paths, absolute = (request.query_params.getlist(key) for key in ("path", "abs"))
    if len(paths) + len(absolute) != 1:
        raise HTTPException(400, "Supply one artifact path or absolute path")
    try:
        result = await asyncio.to_thread(
            _read_artifact,
            artifact_session(name).get("dir"),
            R.flotilla.config.state,
            (paths or absolute)[0],
            bool(absolute),
        )
    except artifacts.ArtifactError as error:
        raise HTTPException(error.status, str(error)) from error
    response.headers.update(NO_STORE)
    if legacy_path := result.pop("legacy_path", None):
        response.headers["X-Flotilla-Legacy-Artifact-Path"] = quote(legacy_path)
    return result


@router.get("/sessions/{name}/artifact/file", response_class=Response)
async def get_artifact_file(name: str, request: Request) -> Response:
    """Download a linked artifact or open a supported format in the browser."""
    paths = request.query_params.getlist("abs")
    if len(paths) != 1:
        raise HTTPException(400, "Supply one absolute artifact path")
    path = paths[0]
    try:
        data, media_type = await asyncio.to_thread(
            artifacts.read_download,
            artifact_session(name).get("dir"),
            R.flotilla.config.state,
            path,
        )
    except artifacts.ArtifactError as error:
        raise HTTPException(error.status, str(error)) from error
    inline = media_type and request.query_params.get("inline") == "1"
    disposition = "inline" if inline else "attachment"
    filename = quote(Path(path).name, safe="")
    return Response(
        data,
        media_type=media_type or "application/octet-stream",
        headers={
            **NO_STORE,
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/sessions/{name}/image")
async def get_session_image(name: str, request: Request) -> Response:
    """Serve an allowed image from the session folder or its --add-dir folders."""
    session = artifact_session(name)
    paths = request.query_params.getlist("path")
    if len(paths) != 1:
        raise HTTPException(400, "Supply one image path")
    server = R.flotilla
    add_dirs = server.session_add_dirs(name, session)
    try:
        data, media_type = await asyncio.to_thread(
            artifacts.read_image,
            session.get("dir"),
            add_dirs,
            server.config.state,
            paths[0],
        )
    except artifacts.ArtifactError as error:
        raise HTTPException(error.status, str(error)) from error
    headers = {
        "Cache-Control": "private, no-cache",
        "Content-Disposition": "inline",
        "X-Content-Type-Options": "nosniff",
        "ETag": f'"{hashlib.sha1(data).hexdigest()}"',
    }
    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None and headers["ETag"] in [
        tag.strip() for tag in if_none_match.split(",")
    ]:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=media_type, headers=headers)


class ContextReview(BaseModel):
    """Describe an open review and its latest CI state."""

    provider: Literal["gitlab", "github"]
    number: int
    title: str
    target: str
    url: str
    status: Literal["passing", "running", "failed", "canceled", "pending"]


class SessionContextLinks(BaseModel):
    """List optional session context for the header."""

    ahead: int
    behind: int
    review: ContextReview | None
    specs: list[str]


@router.get("/sessions/{name}/context-links", response_model=SessionContextLinks)
async def get_context_links(name: str, response: Response) -> dict:
    """Read context links separately from the board."""
    session = artifact_session(name)
    response.headers.update(NO_STORE)
    return await R.flotilla.context_links.get(
        session.get("dir"), R.flotilla.config.state
    )
