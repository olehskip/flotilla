"""Telegram settings, link requests and the linked account, from the bell."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import StrictBool, StrictInt, StrictStr, create_model

from flotilla import R
from flotilla.api.board import parse_at
from flotilla.api.control import body_of
from flotilla.coordination.alert_types import AGENT_ALERT, DEFAULT_KINDS

router = APIRouter()

# The 422 response lists agent alerts after resource alerts, unlike the board.
_kinds = list(DEFAULT_KINDS)
_kinds.remove(AGENT_ALERT)
_kinds.insert(_kinds.index("oom_kill") + 1, AGENT_ALERT)
Kind = Literal[tuple(_kinds)]

TelegramSettings = create_model(
    "TelegramSettings",
    kinds=(dict[Kind, StrictBool] | None, None),
    muted_until=(str | None, None),
)
ChatRequest = create_model("ChatRequest", chat_id=StrictInt, request_id=StrictStr)
UserRequest = create_model("UserRequest", user_id=StrictInt)


@router.get("/telegram")
async def get_telegram() -> dict:
    """Return whether a token is set, the linked account, the pending requests, the kinds, the mute and the ignored count."""
    return R.telegram.view()


@router.post("/telegram")
async def post_telegram(request: Request) -> dict:
    """Set kinds on or off and the mute, each when given; return the settings."""
    body = await body_of(request, TelegramSettings)
    if "muted_until" in body.model_fields_set:
        R.telegram.mute(parse_at(body.muted_until, "muted_until"))
    if body.kinds is not None:
        R.telegram.set_kinds(body.kinds)
    return R.telegram.view()


def _chat_action(action: str, description: str) -> None:
    """Bind the matching Telegram decision to a pending chat request."""

    @router.post(
        f"/telegram/{action}", name=f"post_telegram_{action}", description=description
    )
    async def handler(request: Request) -> dict:
        body = await body_of(request, ChatRequest)
        try:
            return getattr(R.telegram, action)(body.chat_id, body.request_id)
        except KeyError:
            raise HTTPException(404, f"no pending request from chat {body.chat_id}")


_chat_action(
    "approve",
    "Link the chat and user of the matching pending request; return the settings.",
)
_chat_action("reject", "Drop a pending request; return the settings.")


@router.post("/telegram/unlink")
async def post_telegram_unlink() -> dict:
    """Forget the linked account; return the settings."""
    return R.telegram.unlink()


@router.post("/telegram/block")
async def post_telegram_block(request: Request) -> dict:
    """Raise no more intruder alerts for a user, whose updates stay dropped and counted; return the settings."""
    body = await body_of(request, UserRequest)
    return R.telegram.block(body.user_id)
