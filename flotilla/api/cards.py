"""Cards: the tasks the manager assigns, with their state from flotilla messages."""

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from flotilla import R
from flotilla.api.control import body_of
from flotilla.coordination.say import add_card

router = APIRouter()


class CardRequest(BaseModel):
    """A new card's title and, optionally, the path of its spec."""

    title: str = Field(min_length=1)
    spec: str | None = None


@router.get("/cards", description="Return the cards in id order.")
async def get_cards() -> list[dict]:
    return list(R.log.board["cards"].values())


@router.post("/cards")
async def post_card(request: Request) -> dict:
    """Add a card by the user; the body is JSON whatever its content type."""
    body = await body_of(request, CardRequest)
    async with R.flotilla.lock:
        _, card_id = await add_card(
            R.flotilla, {"title": body.title, "spec": body.spec, "by": "user"}
        )
    return {"id": card_id}
