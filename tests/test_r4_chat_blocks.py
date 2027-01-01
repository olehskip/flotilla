"""Round 4 / sdk-only chat items for the runner's own blocks (found in a live SDK session): transcript user records and
queued_command attachments whose text is a <flotilla-peer>, <flotilla-alert> or <flotilla-forward> block become
message, alert and notice items; they are not user items and not hourly prompts."""

import json

from board_fixtures import assistant, text, usage
from conftest import needs_screen, wait_for
from sdk_fixtures import fake_op, sdk, sdk_new, start  # noqa: F401

pytestmark = needs_screen

DAY = "2026-11-12"
PEER = '<flotilla-peer from="lead" kind="ask" id="m12">can you review MR 4?</flotilla-peer>'
ALERT = '<flotilla-alert kind="session">lead stopped.</flotilla-alert>'
FORWARD = '<flotilla-forward to="a1b2c3">use the v2 API</flotilla-forward>'


def hour(h, minute):
    return f"{DAY}T{h:02d}:{minute:02d}:00.000Z"


def user(ts, content):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}}


def queued(ts, prompt):
    return {"type": "attachment", "timestamp": ts, "attachment": {"type": "queued_command", "prompt": prompt}}


def records():
    return [
        user(hour(1, 0), "a prompt the user typed"),
        user(hour(1, 1), PEER),
        user(hour(1, 2), [{"type": "text", "text": ALERT}]),
        user(hour(1, 3), FORWARD),
        queued(hour(1, 4), '<flotilla-peer from="ci" kind="info" id="m13">build is green</flotilla-peer>'),
        assistant(hour(1, 5), "a1", [text("ok")], usage(1, 1, 0, 0)),
    ]


def chat(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/chat?limit=1000")["items"]


def shaped(item, keys):
    """The item restricted to keys, after checking it has no keys beyond them and ts."""
    assert set(item) <= set(keys) | {"ts"}, item
    return {k: item.get(k) for k in keys}


def test_peer_alert_and_forward_blocks_are_not_user_items(sdk):
    """A peer block (user record or queued_command) is {"kind": "message", "from", "text", "msg_kind", "id"}, an alert
    block {"kind": "alert", "alert", "text"}, a forward block a notice; only the typed prompt is a user item."""
    start(sdk)
    n, sid = sdk_new(sdk)
    fake_op(sdk, sid, {"op": "append", "records": records()})
    wait_for(lambda: any(i.get("kind") == "assistant" and i.get("text") == "ok" for i in chat(sdk, n)), 10)
    items = [i for i in chat(sdk, n) if (i.get("ts") or "").startswith(DAY)]
    assert [i["kind"] for i in items] == ["user", "message", "alert", "notice", "message", "assistant", "turn"], items
    assert items[0]["text"] == "a prompt the user typed"
    keys = ("kind", "from", "text", "msg_kind", "id")
    assert [shaped(items[1], keys), shaped(items[4], keys)] == [
        {"kind": "message", "from": "lead", "text": "can you review MR 4?", "msg_kind": "ask", "id": "m12"},
        {"kind": "message", "from": "ci", "text": "build is green", "msg_kind": "info", "id": "m13"}]
    assert shaped(items[2], ("kind", "alert", "text")) == {"kind": "alert", "alert": "session", "text": "lead stopped."}
    assert "flotilla-" not in json.dumps([i for i in items if i["kind"] == "user"])


def test_blocks_are_not_hourly_prompts(sdk):
    """Hourly prompts count only the typed prompt, not the peer, alert, forward or queued peer blocks."""
    start(sdk)
    n, sid = sdk_new(sdk)
    fake_op(sdk, sid, {"op": "append", "records": records()})

    def hours():
        status, _, body = sdk.http(f"/api/stats/hourly?from={DAY}T01:00:00.000Z&to={DAY}T01:59:59.999Z&session={n}")
        assert status == 200, body[:300]
        return json.loads(body)["hours"]
    wait_for(lambda: hours()[0]["input"] == 1, 10)
    assert [h["prompts"] for h in hours()] == [1]
