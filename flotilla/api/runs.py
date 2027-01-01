"""Tracked detached runs."""

import asyncio
import json
import os
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, StrictInt, StrictStr

from flotilla import R, control
from flotilla.api.control import body_of, control_errors
from flotilla.telemetry import processes, runs

router = APIRouter()


@router.get("/runs", description="Return all retained runs across sessions.")
async def get_runs() -> list[dict]:
    return runs.all_runs_view(R.flotilla)


def retained_run(run_id: str) -> dict:
    """Look up a registration using the same retention window as the Runs page."""
    run = R.flotilla.log.board["runs"].get(run_id)
    if run is None or not runs.kept_run(run, time.time()):
        raise HTTPException(404, "run not found")
    return run


def read_log(path: str) -> dict:
    """Read an independent 64 KiB window without waiting on a replacement FIFO."""
    with runs.open_log(path) as file:
        size = file.seek(0, os.SEEK_END)
        offset = max(0, size - 65536)
        file.seek(offset)
        return {
            "text": file.read(65536).decode(errors="replace"),
            "truncated": offset > 0,
        }


@router.get("/runs/{run_id}/log")
async def get_run_log(run_id: str) -> dict:
    """Read the retained run's current log independently of the progress watcher."""
    run = retained_run(run_id)
    try:
        return await asyncio.to_thread(read_log, run["log"])
    except OSError:
        raise HTTPException(409, "log unavailable")


class RunStop(BaseModel, extra="forbid"):
    """Identify the registration and process the user confirmed."""

    started_ts: StrictStr
    pid: StrictInt
    pid_start: StrictInt


@router.post("/runs/{run_id}/stop")
async def stop_run(run_id: str, request: Request) -> dict:
    """Stop only a matching active registration and its session-owned process tree."""
    target = await body_of(request, RunStop)
    run = retained_run(run_id)
    if (
        run["state"] not in runs.ACTIVE_STATES
        or run["started_ts"] != target.started_ts
        or run["pid"] != target.pid
        or run.get("pid_start") != target.pid_start
    ):
        raise HTTPException(409, "run is not stoppable")
    token = processes.RUN_STOP.set(run)
    try:
        with control_errors(control.Refused, control.Failed):
            return await processes.stop_process(
                R.flotilla,
                target.pid,
                target.pid_start,
                expected_session=run["session"],
            )
    finally:
        processes.RUN_STOP.reset(token)


@router.post("/runs/{run_id}/status")
async def run_status(run_id: str, request: Request) -> dict:
    """Report a status for a tracked run."""
    server = R.flotilla
    raw = await request.body()
    async with server.lock:
        run = retained_run(run_id)
        if run["state"] not in runs.ACTIVE_STATES:
            raise HTTPException(409, "run already ended")
        try:
            return runs.report_status(server, run_id, json.loads(raw))
        except (ValueError, RecursionError):
            raise HTTPException(422, "invalid run status")
