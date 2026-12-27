"""The page's error reports, written to state/client-errors.log and never to the event log."""

import json

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

from flotilla import R
from flotilla.api.control import limited_body
from flotilla.infra import client_errors
from flotilla.log import now_ts

router = APIRouter()
MAX_BODY_BYTES = 64 * 1024


class ClientError(BaseModel):
    """One error the page caught or saw uncaught; `item` is the chat item a block failed on."""

    message: str | None = None
    stack: str | None = None
    component_stack: str | None = None
    url: str | None = None
    user_agent: str | None = None
    item: object = None
    client_ts: str | int | float | None = None


@router.post("/client-errors")
async def post_client_error(request: Request) -> dict:
    """Append the reported error to state/client-errors.log with serve's time; a body over 64 KB is a 413."""
    body = await limited_body(request, MAX_BODY_BYTES, "an error report")
    try:
        report = ClientError.model_validate_json(body)
    except ValidationError as error:
        raise RequestValidationError(error.errors(include_url=False))
    entry = {
        "ts": now_ts(),
        "client_ts": report.client_ts,
        **report.model_dump(exclude={"client_ts"}),
    }
    client_errors.append(R.settings.state, json.dumps(entry, ensure_ascii=False))
    return {"ok": True}
