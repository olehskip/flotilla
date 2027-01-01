"""Questions sessions ask the user (ask_user) and the user's answers."""

from fastapi import APIRouter, Request
from pydantic import BaseModel, create_model

from flotilla import R, control
from flotilla.api.control import body_of, control_errors, locked_action
from flotilla.coordination import approvals, questions

router = APIRouter()
AnswerRequest = create_model("AnswerRequest", answer=str | list[str])


@router.get("/user-questions")
async def get_questions(open: int = 0, session: str | None = None) -> list[dict]:
    """Return questions in log order, restricted to open questions with open=1 and to one session's with session=<name>; an unknown session is 404."""
    with control_errors(control.Unknown):
        return questions.questions(R.flotilla, open == 1, session)


@router.get("/driver-approvals")
async def get_driver_approvals(open: int = 0, session: str | None = None) -> list[dict]:
    """Return routed driver approvals in log order, restricted to open with open=1 and to one session with session=<name>; an unknown session is 404."""
    with control_errors(control.Unknown):
        return approvals.approvals(R.flotilla, open == 1, session)


@router.post("/user-questions/{question_id}/answer")
async def post_answer(question_id: str, request: Request) -> dict:
    """Answer a question; the answer is queued to the session that asked. Unknown questions are 404, refusals 409."""
    body = await body_of(request, AnswerRequest)
    return await locked_action(questions.answer, question_id, body.answer)


@router.post("/user-questions/{question_id}/dismiss")
async def post_dismiss(question_id: str) -> dict:
    """Dismiss a question without sending a reply to the asking session."""
    return await locked_action(questions.dismiss, question_id)


class DismissQuestions(BaseModel):
    """Select the questions confirmed for dismissal."""

    ids: list[str]


@router.post("/user-questions/dismiss")
async def post_dismiss_questions(body: DismissQuestions) -> dict[str, list[str]]:
    """Dismiss the selected open questions together."""
    return await locked_action(questions.dismiss_many, body.ids)
