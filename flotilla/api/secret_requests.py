"""HTTP endpoints for private in-thread secret request cards."""

import json

from fastapi import APIRouter, Depends, HTTPException, Request

from flotilla import R, control
from flotilla.api import NO_STORE, private_response
from flotilla.api.control import control_errors, locked_action
from flotilla.safety import secret_requests

router = APIRouter(dependencies=[Depends(private_response)])


def invalid(message: str) -> HTTPException:
    """Reject malformed secret requests without caching their errors."""
    return HTTPException(422, message, headers=NO_STORE)


async def _payload(request: Request, *fields: str, allow_empty: bool = False) -> dict:
    """Parse raw request bytes into a JSON object without echoing submitted content."""
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as error:
        raise invalid("request body must be a JSON object") from error
    if not isinstance(payload, dict):
        raise invalid("request body must be a JSON object")
    if payload.keys() - fields:
        raise invalid("unexpected fields in request body")
    return payload


@router.get("/secret-requests")
async def get_secret_requests(open: int = 0, session: str | None = None) -> list[dict]:
    """Return secret request metadata in log order."""
    with control_errors(control.Unknown, headers=NO_STORE):
        return secret_requests.list_requests(
            R.flotilla, only_open=open == 1, session=session
        )


@router.post("/secret-requests/{request_id}/provide")
async def post_provide_secret(request_id: str, request: Request) -> dict:
    """Provide a secret value into a protected 0600 file."""
    payload = await _payload(request, "value", "write_target_file")
    value = payload.get("value")
    if not isinstance(value, str) or not value.strip():
        raise invalid("value must be a non-empty string")
    if "\x00" in value:
        raise invalid("value must not contain NUL bytes")
    try:
        secret_requests._check_size(
            value, f"value must be at most {secret_requests.MAX_VALUE_BYTES} bytes"
        )
        write_target_file = payload.get("write_target_file", True)
        if type(write_target_file) is not bool:
            raise invalid("write_target_file must be a boolean")
        return await locked_action(
            secret_requests.provide,
            request_id,
            value,
            write_target_file=write_target_file,
            headers=NO_STORE,
        )
    except ValueError as error:
        raise invalid(str(error)) from error
    except OSError as error:
        raise HTTPException(
            500, "failed to write secret file", headers=NO_STORE
        ) from error


@router.post("/secret-requests/{request_id}/decline")
async def post_decline_secret(request_id: str, request: Request) -> dict:
    """Decline a pending secret request."""
    payload = await _payload(request, "reason", allow_empty=True)
    reason = payload.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise invalid("reason must be a string or null")
    try:
        return await locked_action(
            secret_requests.decline, request_id, reason, headers=NO_STORE
        )
    except ValueError as error:
        raise invalid(str(error)) from error


@router.post("/secret-requests/{request_id}/revoke")
async def post_revoke_secret(request_id: str, request: Request) -> dict:
    """Revoke a previously provided secret and delete its protected file."""
    await _payload(request, allow_empty=True)
    return await locked_action(secret_requests.revoke, request_id, headers=NO_STORE)
