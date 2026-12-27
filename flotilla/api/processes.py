"""The load of this host and the polled ones: the sessions' processes and containers; the user's Stop and Ping."""

import asyncio
import json

import pydantic
from fastapi import APIRouter, Request

from flotilla import R, control
from flotilla.api.control import body_of, control_status, refusing
from flotilla.telemetry import processes, remote_processes

router = APIRouter()


class StopTarget(pydantic.BaseModel):
    """What to stop: a process tree by pid and its start time, or a container by id; exactly one of the two. host
    names a polled host, null or missing meaning this one."""

    pid: pydantic.StrictInt | None = None
    start: pydantic.StrictInt | None = None
    container: str | None = None
    host: str | None = None

    @pydantic.model_validator(mode="after")
    def one_target(self) -> "StopTarget":
        """Refuse a body with neither a pid nor a container, with both, or with a pid and no start."""
        if (self.pid is None) == (self.container is None):
            raise ValueError("give either pid and start, or container")
        if self.pid is not None and self.start is None:
            raise ValueError("a pid needs its start")
        return self


@router.get("/processes")
async def get_processes() -> dict:
    """Return the last process sample: host CPU and memory, the items, the forgotten count and docker's error."""
    return R.flotilla.processes.reply()


StopMany = pydantic.create_model(
    "StopMany", targets=(list[StopTarget], pydantic.Field(min_length=1, max_length=200))
)
PingKeys = pydantic.create_model(
    "PingKeys",
    keys=(
        list[pydantic.StrictStr],
        pydantic.Field(min_length=1, max_length=remote_processes.KEYS_MAX),
    ),
)


async def stop_target(target: StopTarget) -> dict:
    """Stop one local or remote target, propagating control errors."""
    server = R.flotilla
    if target.host:
        if target.container is not None:
            return await remote_processes.stop_remote_container(
                server, target.host, target.container
            )
        return await remote_processes.stop_remote_process(
            server, target.host, target.pid, target.start
        )
    if target.container is not None:
        return await processes.stop_container(server, target.container)
    return await processes.stop_process(server, target.pid, target.start)


@router.post("/processes/stop")
async def post_processes_stop(request: Request) -> dict:
    """Stop a job, a process of this user or a flotilla container for the user, here or on a polled host, and reply
    {id, outcome, pids}.

    The request waits for the stop to end. Unknown targets are 404, refusals 409, a failed docker stop or ssh 500.
    """
    target = await body_of(request, StopTarget)
    return await refusing(stop_target(target))


def stop_result(raw: dict, outcome: dict | Exception) -> dict:
    """Map one stop outcome to the same status as the single-target route."""
    if isinstance(outcome, (control.Refused, control.Failed)):
        return {
            "target": raw,
            "status": control_status(outcome),
            "reply": None,
            "error": str(outcome),
        }
    return {"target": raw, "status": 200, "reply": outcome, "error": None}


def unexpected(error: Exception) -> control.Failed:
    """Return the Failed a stop-many target gets for an error its stop raised that is not a control error."""
    return control.Failed(f"stop failed: {type(error).__name__}: {error}")


@router.post("/processes/stop-many")
async def post_processes_stop_many(request: Request) -> dict:
    """Stop several targets concurrently and reply {results: [{target, status, reply, error}]} in request order.

    Each target succeeds or fails on its own, with the status a single stop would have. The targets of one polled host
    go in one ssh call. The notices wait until every stop ended, so each session gets one alert for the request.
    """
    body = await body_of(request, StopMany)
    given = json.loads(await request.body())["targets"]
    server = R.flotilla
    outcomes: list[dict | Exception | None] = [None] * len(body.targets)
    by_host: dict[str, list[int]] = {}
    for index, target in enumerate(body.targets):
        if target.host:
            by_host.setdefault(target.host.lower(), []).append(index)

    async def local(index: int) -> None:
        """Stop one target of this host; any error becomes its outcome, so every stop ends inside the hold."""
        try:
            outcomes[index] = await stop_target(body.targets[index])
        except (control.Refused, control.Failed) as error:
            outcomes[index] = error
        except Exception as error:  # noqa: BLE001 (a 500 result, so the hold covers every stop)
            outcomes[index] = unexpected(error)

    async def remote(host: str, indexes: list[int]) -> None:
        """Stop the targets of one polled host by one ssh call; an unexpected error fails each of them."""
        targets = [
            (body.targets[i].pid, body.targets[i].start, body.targets[i].container)
            for i in indexes
        ]
        try:
            results = await remote_processes.stop_remote_many(server, host, targets)
        except Exception as error:  # noqa: BLE001 (a 500 result, so the hold covers every stop)
            results = [unexpected(error)] * len(indexes)
        for index, outcome in zip(indexes, results):
            outcomes[index] = outcome

    with processes.held_stops(server):
        await asyncio.gather(
            *(local(i) for i, target in enumerate(body.targets) if not target.host),
            *(remote(host, indexes) for host, indexes in by_host.items()),
        )
    return {
        "results": [stop_result(raw, outcome) for raw, outcome in zip(given, outcomes)]
    }


@router.post("/processes/ping")
async def post_processes_ping(request: Request) -> dict:
    """Ping the sessions of jobs of the last sample by key, and reply {results: [{key, id, error}]} in request order."""
    body = await body_of(request, PingKeys)
    return {"results": remote_processes.ping(R.flotilla, body.keys)}
