"""specs/flotilla-round3.md W8: GET /api/messages?workspace=<id> (with after and at), membership by stable id."""

import uuid

import pytest
from conftest import needs_screen
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import flotilla_items, flotilla_message, minutes_ago, seed_events, shift


@pytest.fixture
def flotilla(inproc):
    return inproc

pytestmark = needs_screen


def session_new(ts, name, sid):
    return {"ts": ts, "type": "session_new", "id": sid, "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def user_send(ts, to, text):
    return {"ts": ts, "type": "message", "via": "user", "from": "user", "to": to, "text": text}


def seeded(flotilla):
    """Sessions a, b, c; workspace w1 holds a (by id); messages a->b, b->c, c->a, user->a, user->c; then a is renamed
    a2 and sends a2->b; and m5 b->c. Returns the names and the start ts."""
    a, b, c, a2 = flotilla.name(), flotilla.name(), flotilla.name(), flotilla.name()
    ida, idb, idc = (uuid.uuid4().hex for _ in range(3))
    t = minutes_ago(30)
    seed_events(flotilla, [
        session_new(t, a, ida), session_new(shift(t, 1), b, idb), session_new(shift(t, 2), c, idc),
        {"ts": shift(t, 3), "type": "workspace", "id": "w1", "name": "Parser work"},
        {"ts": shift(t, 4), "type": "workspace_update", "id": "w1", "sessions": [ida]},
        flotilla_message(shift(t, 10), "m1", a, b, "info", "a to b"),
        flotilla_message(shift(t, 20), "m2", b, c, "info", "b to c"),
        flotilla_message(shift(t, 30), "m3", c, a, "info", "c to a"),
        user_send(shift(t, 40), a, "user to a"),
        user_send(shift(t, 50), c, "user to c"),
        {"ts": shift(t, 60), "type": "session_rename", "old": a, "new": a2},
        flotilla_message(shift(t, 70), "m4", a2, b, "info", "a2 to b"),
        flotilla_message(shift(t, 80), "m5", b, c, "info", "b to c again"),
    ])
    flotilla.start_server()
    return (a, b, c, a2), t


def user_texts(items):
    return sorted(i["text"] for i in items if i.get("via") == "user")


def test_workspace_messages_by_member_stable_id(flotilla):
    """W8: ?workspace= returns the messages whose from or to is a member (flotilla and the user's sends), by stable id,
    so the member's messages before and after its rename count; the others are left out."""
    seeded(flotilla)
    items = flotilla.get_json("/api/messages?workspace=w1")
    assert sorted(flotilla_items(items)) == ["m1", "m3", "m4"]
    assert user_texts(items) == ["user to a"]



def test_workspace_messages_after(flotilla):
    """W8 with L4: ?workspace= with after gives the workspace's messages as {"items", "cursor"}; after that cursor,
    nothing new."""
    seeded(flotilla)
    first = flotilla.get_json("/api/messages?workspace=w1&after=")
    assert isinstance(first, dict) and set(first) >= {"items", "cursor"}, first
    assert sorted(flotilla_items(first["items"])) == ["m1", "m3", "m4"]
    again = flotilla.get_json(f"/api/messages?workspace=w1&after={first['cursor']}")
    assert flotilla_items(again["items"]) == {} and user_texts(again["items"]) == []


def test_workspace_messages_unknown_workspace_404(flotilla):
    """W8: an unknown workspace gives 404."""
    seeded(flotilla)
    assert flotilla.http("/api/messages?workspace=w9")[0] == 404
