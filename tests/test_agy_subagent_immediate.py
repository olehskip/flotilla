"""Immediate board requests for newly spawned native Antigravity children."""

import pytest
from acp_fake import acp_op, acp_sid_of, install_acp_fake
from conftest import needs_screen
from ctl_fixtures import post, start
from sdk_fixtures import sdk, sdk_new  # noqa: F401
from test_agy_subagent_bg import _prompt_texts
from test_agy_subagents_tab import (
    STATUS_RUNNING,
    STEP_GENERIC,
    _system_msg,
    _write_sub_db,
    _write_sub_json,
    _write_sub_transcript,
)


@needs_screen
@pytest.mark.parametrize("child,action", [("a", "send"), ("b", "stop")])
def test_immediate_child_request(sdk, child, action):  # noqa: F811
    """D15: act on a board-visible child before the runner's scheduled scan."""
    home = sdk.base / "agy_home"
    home.mkdir()
    install_acp_fake(sdk)
    start(sdk, FLOTILLA_AGY_HOME=str(home), FLOTILLA_AGY_DB_POLL_SECONDS="600")
    name, sid = sdk_new(sdk, "--driver", "antigravity")
    parent = acp_sid_of(sdk, sid)
    route = f"/api/sessions/{name}/subagents"
    _write_sub_db(home, child, [(1, STEP_GENERIC, STATUS_RUNNING)])
    _write_sub_transcript(home, child, [_system_msg(1, parent, "work")])
    _write_sub_json(home, parent, child)
    rows = sdk.get_json(route)
    assert [(row["id"], row["state"]) for row in rows] == [(child, "running")]

    body = {"text": "check now"} if action == "send" else {}
    status, reply = post(sdk, f"{route}/{child}/{action}", body)
    assert status == 200, reply
    if action == "send":
        assert reply["via"] == "hook", reply
    result = acp_op(
        sdk,
        parent,
        {
            "op": "pre_invocation",
            "conversationId": child,
            "invocationNum": 2,
            "initialNumSteps": 1,
        },
    )
    (call,) = result["calls"]
    if action == "send":
        assert call["parsed"] == {
            "injectSteps": [
                {
                    "userMessage": "Message from the user, sent to you from the flotilla board while you work: check now"
                }
            ]
        }
        assert _prompt_texts(sdk, parent) == []
    else:
        assert call["parsed"]["terminationBehavior"] == "terminate"
