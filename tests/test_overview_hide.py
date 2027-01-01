"""Tests for specs/overview-hide.md H1, H2, H6 and H7: hidden state, PUT /api/starred/hidden, saved order, live feed."""

import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from board_fixtures import at
from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.server import Config, Server

AUTH = ("flotilla", "pw")
ORIGIN_HEADERS = {"Origin": "http://testserver"}
T0 = "2026-11-15T22:00:00.000Z"


def utc_today_t0() -> str:
    """Midnight UTC today in transcript/log ISO form, so +N seconds stays on today's UTC date."""
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def make_starred_app(tmp_path: Path, monkeypatch) -> tuple[Server, TestClient, Path]:
    """Create an isolated Server + FastAPI TestClient wired via R.flotilla without starting background polls."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>")

    cfg = Config(
        home=home,
        claude_home=claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
    )
    server = Server(cfg)
    server.log.db.close()
    server.log.db = sqlite3.connect(cfg.state / "flotilla.db", check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    server.log.db.execute("PRAGMA journal_mode=WAL")
    server.log.db.execute("PRAGMA synchronous=NORMAL")
    passwd = cfg.state / "passwd"
    passwd.write_text(hash_password("pw") + "\n")
    passwd.chmod(0o600)

    monkeypatch.setattr(R, "flotilla", server)
    client = TestClient(create_app(passwd, dist), headers=ORIGIN_HEADERS)
    return server, client, claude_home


def reopen_server(server: Server, monkeypatch) -> Server:
    """Start a second Server on the same state directory, as after a restart, and serve it through the same client."""
    reopened = Server(server.config)
    reopened.log.db.close()
    reopened.log.db = sqlite3.connect(server.config.state / "flotilla.db", check_same_thread=False)
    reopened.log.db.row_factory = sqlite3.Row
    monkeypatch.setattr(R, "flotilla", reopened)
    return reopened


def add_session(
    server: Server,
    tmp_path: Path,
    name: str,
    *,
    running: bool = True,
    busy: bool = False,
    ts: str = T0,
) -> tuple[str, str]:
    """Append session_new and session_state and optionally attach a fake runner link (as overview-order tests do)."""
    board_id = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    server.log.append({
        "ts": ts,
        "type": "session_new",
        "id": board_id,
        "name": name,
        "agent": "claude",
        "driver": "claude",
        "kind": "sdk",
        "screen": f"flotilla_{name}",
        "dir": str(tmp_path / name),
        "session_id": claude_sid,
        "role": "worker",
    })
    server.log.append({
        "ts": at(ts, 1),
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": "idle",
        "session_id": claude_sid,
        "cwd": str(tmp_path / name),
    })
    if running and busy:
        server.runners[claude_sid] = SimpleNamespace(
            connected=True,
            busy=True,
            phase="model",
            context=None,
            questions={},
            background_tasks=[],
            running_subagents=[],
            running_delegates=[],
            movable_tools=[],
        )
    return board_id, claude_sid


def snapshot(client: TestClient) -> dict:
    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()


def card_names(payload: dict) -> list[str]:
    return [card["name"] for card in payload["cards"]]


def cards_by_name(payload: dict) -> dict[str, dict]:
    return {card["name"]: card for card in payload["cards"]}


def put_hidden(client: TestClient, session: str, hidden) -> object:
    return client.put("/api/starred/hidden", json={"session": session, "hidden": hidden}, auth=AUTH)


def hidden_events(server: Server) -> list[dict]:
    return [e for e in server.log.events if e.get("type") == "starred_hidden"]


# ---- H1: default false, per-session state on the card


def test_sessions_are_not_hidden_by_default(tmp_path, monkeypatch):
    """H1: a session nobody hid has hidden false on its card (a boolean, not missing or null)."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "h_alpha")
    add_session(server, tmp_path, "h_beta")

    cards = cards_by_name(snapshot(client))
    assert cards["h_alpha"]["hidden"] is False
    assert cards["h_beta"]["hidden"] is False


# ---- H2: PUT /api/starred/hidden returns {session, hidden}; GET keeps every card


def test_put_hidden_true_returns_session_and_hides_only_that_card(tmp_path, monkeypatch):
    """H2 / H1: PUT /api/starred/hidden with hidden true returns {session, hidden: true}; GET still has a card for every session, only that one hidden."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    add_session(server, tmp_path, "h_beta")

    resp = put_hidden(client, id_a, True)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"session": id_a, "hidden": True}

    snap = snapshot(client)
    assert sorted(card_names(snap)) == ["h_alpha", "h_beta"]
    cards = cards_by_name(snap)
    assert cards["h_alpha"]["hidden"] is True
    assert cards["h_beta"]["hidden"] is False


def test_put_hidden_false_restores_the_session(tmp_path, monkeypatch):
    """H4 / H2: after hiding, PUT hidden false returns {session, hidden: false} and the card reads hidden false again."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    assert put_hidden(client, id_a, True).status_code == 200

    resp = put_hidden(client, id_a, False)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"session": id_a, "hidden": False}
    assert cards_by_name(snapshot(client))["h_alpha"]["hidden"] is False


def test_hide_and_restore_log_one_starred_hidden_event_each_with_stable_id(tmp_path, monkeypatch):
    """H1 / H2: each real change logs one starred_hidden event carrying the session's stable id and the boolean."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")

    assert put_hidden(client, id_a, True).status_code == 200
    assert put_hidden(client, id_a, False).status_code == 200

    events = hidden_events(server)
    assert [(e["session"], e["hidden"]) for e in events] == [(id_a, True), (id_a, False)]


def test_setting_the_value_it_already_has_logs_no_event(tmp_path, monkeypatch):
    """H2: PUT hidden false on a visible session and PUT hidden true twice log only the one real change."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")

    same_as_default = put_hidden(client, id_a, False)
    assert same_as_default.status_code == 200, same_as_default.text
    assert same_as_default.json() == {"session": id_a, "hidden": False}
    assert hidden_events(server) == []

    assert put_hidden(client, id_a, True).status_code == 200
    again = put_hidden(client, id_a, True)
    assert again.status_code == 200, again.text
    assert again.json() == {"session": id_a, "hidden": True}
    assert len(hidden_events(server)) == 1
    assert cards_by_name(snapshot(client))["h_alpha"]["hidden"] is True


INVALID_BODIES = [
    {"session": "__ID__", "hidden": "true"},
    {"session": "__ID__", "hidden": "false"},
    {"session": "__ID__", "hidden": 1},
    {"session": "__ID__", "hidden": 0},
    {"session": "__ID__", "hidden": None},
    {"session": "__ID__", "hidden": [False]},
    {"session": "__ID__"},
    {"hidden": True},
    {"session": "no-such-session-id", "hidden": True},
    {"session": 123, "hidden": True},
    ["session", "hidden"],
]


@pytest.mark.parametrize("invalid_body", INVALID_BODIES, ids=[repr(b) for b in INVALID_BODIES])
def test_invalid_hidden_request_is_422_and_changes_nothing(tmp_path, monkeypatch, invalid_body):
    """H2: an unknown id, a non-boolean, or a missing field is 422; the session keeps its hidden value and no event is logged."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    assert put_hidden(client, id_a, True).status_code == 200
    events_before = len(hidden_events(server))

    body = invalid_body
    if isinstance(body, dict) and body.get("session") == "__ID__":
        body = {**body, "session": id_a}

    bad = client.put("/api/starred/hidden", json=body, auth=AUTH)
    assert bad.status_code == 422, f"expected 422 for {invalid_body!r}, got {bad.status_code}: {bad.text}"

    assert len(hidden_events(server)) == events_before
    assert cards_by_name(snapshot(client))["h_alpha"]["hidden"] is True


# ---- H1: the hidden state survives restart/replay, rename, stop, forget; a new session is never hidden


def test_hidden_state_survives_restart_and_replay(tmp_path, monkeypatch):
    """H1: after a restart that replays flotilla.db, hidden sessions are still hidden and a restored one is visible."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    add_session(server, tmp_path, "h_beta")
    id_c, _ = add_session(server, tmp_path, "h_gamma")
    assert put_hidden(client, id_a, True).status_code == 200
    assert put_hidden(client, id_c, True).status_code == 200
    assert put_hidden(client, id_c, False).status_code == 200

    reopen_server(server, monkeypatch)

    cards = cards_by_name(snapshot(client))
    assert cards["h_alpha"]["hidden"] is True
    assert cards["h_beta"]["hidden"] is False
    assert cards["h_gamma"]["hidden"] is False


def test_hidden_state_follows_the_session_through_rename(tmp_path, monkeypatch):
    """H1: a rename keeps the hidden state with the same session, under its new name."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    add_session(server, tmp_path, "h_beta")
    assert put_hidden(client, id_a, True).status_code == 200

    server.log.append({
        "ts": "2026-11-15T22:05:00.000Z",
        "type": "session_rename",
        "old": "h_alpha",
        "new": "h_renamed",
        "screen": "flotilla_h_renamed",
    })

    cards = cards_by_name(snapshot(client))
    assert "h_alpha" not in cards
    assert cards["h_renamed"]["hidden"] is True
    assert cards["h_beta"]["hidden"] is False


def test_hidden_state_survives_stop(tmp_path, monkeypatch):
    """H1: stopping a hidden session (running false) keeps it hidden; it is still a card with status stopped."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, sid_a = add_session(server, tmp_path, "h_alpha")
    assert put_hidden(client, id_a, True).status_code == 200

    server.log.append({
        "ts": "2026-11-15T22:06:00.000Z",
        "type": "session_state",
        "name": "h_alpha",
        "running": False,
        "at_shell": False,
        "attached": False,
        "status": "unknown",
        "session_id": sid_a,
        "cwd": str(tmp_path / "h_alpha"),
    })

    card = cards_by_name(snapshot(client))["h_alpha"]
    assert card["status"] == "stopped"
    assert card["hidden"] is True


def test_forget_drops_hidden_and_a_new_session_with_the_same_name_is_visible(tmp_path, monkeypatch):
    """H1: forgetting a hidden session drops its hidden state; a new session that reuses the name is not hidden, also after replay."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    add_session(server, tmp_path, "h_beta")
    assert put_hidden(client, id_a, True).status_code == 200

    server.log.append({
        "ts": "2026-11-15T22:07:00.000Z",
        "type": "session_forget",
        "name": "h_alpha",
    })
    assert card_names(snapshot(client)) == ["h_beta"]

    add_session(server, tmp_path, "h_alpha", ts="2026-11-15T22:08:00.000Z")
    assert cards_by_name(snapshot(client))["h_alpha"]["hidden"] is False

    reopen_server(server, monkeypatch)
    assert cards_by_name(snapshot(client))["h_alpha"]["hidden"] is False


# ---- H2: the summary still counts every session, hidden ones included


def test_summary_still_counts_hidden_sessions(tmp_path, monkeypatch):
    """H2: hiding a working session and a waiting session leaves the summary unchanged; hidden sessions are still counted."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_work, _ = add_session(server, tmp_path, "h_work", busy=True)
    id_wait, _ = add_session(server, tmp_path, "h_wait")
    add_session(server, tmp_path, "h_idle")
    server.log.append({
        "ts": "2026-11-15T22:01:00.000Z",
        "type": "user_alert",
        "id": "ua_hide_wait",
        "kind": "question",
        "session": id_wait,
        "text": "Approve deployment?",
        "data": {"source": "flotilla", "options": ["yes", "no"], "multi": False},
    })

    before = snapshot(client)
    assert before["summary"]["working"] == 1
    assert before["summary"]["waiting"] == 1

    assert put_hidden(client, id_work, True).status_code == 200
    assert put_hidden(client, id_wait, True).status_code == 200

    after = snapshot(client)
    assert after["summary"] == before["summary"]
    assert len(after["cards"]) == 3


# ---- H6: a restored session returns to its old place; hidden sessions keep their places in the saved order


def test_hiding_and_restoring_does_not_change_the_saved_order(tmp_path, monkeypatch):
    """H6: hiding a session keeps the saved order as it was, and restoring it puts it back in its old place."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    id_b, _ = add_session(server, tmp_path, "h_beta")
    id_c, _ = add_session(server, tmp_path, "h_gamma")
    put = client.put("/api/starred/order", json={"order": [id_c, id_a, id_b]}, auth=AUTH)
    assert put.status_code == 200, put.text

    assert put_hidden(client, id_a, True).status_code == 200
    hidden_snap = snapshot(client)
    assert hidden_snap["order"] == [id_c, id_a, id_b]
    assert card_names(hidden_snap) == ["h_gamma", "h_alpha", "h_beta"]

    assert put_hidden(client, id_a, False).status_code == 200
    restored = snapshot(client)
    assert restored["order"] == [id_c, id_a, id_b]
    assert card_names(restored) == ["h_gamma", "h_alpha", "h_beta"]


def test_reordering_visible_cards_keeps_the_hidden_session_in_its_slot(tmp_path, monkeypatch):
    """H6: a saved order that reorders the visible cards keeps the hidden session's place; restoring it shows it there."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "h_alpha")
    id_b, _ = add_session(server, tmp_path, "h_beta")
    id_c, _ = add_session(server, tmp_path, "h_gamma")
    assert client.put("/api/starred/order", json={"order": [id_a, id_b, id_c]}, auth=AUTH).status_code == 200
    assert put_hidden(client, id_b, True).status_code == 200

    # Visible cards a and c swap places; the hidden b stays at index 1.
    put = client.put("/api/starred/order", json={"order": [id_c, id_b, id_a]}, auth=AUTH)
    assert put.status_code == 200, put.text
    assert snapshot(client)["order"] == [id_c, id_b, id_a]

    assert put_hidden(client, id_b, False).status_code == 200
    restored = snapshot(client)
    assert restored["order"] == [id_c, id_b, id_a]
    assert card_names(restored) == ["h_gamma", "h_beta", "h_alpha"]


# ---- H7: the live feed leaves out entries whose sessions are all hidden; a message between hidden and visible stays


def test_feed_leaves_out_entries_of_hidden_sessions_but_keeps_messages_to_visible_ones(tmp_path, monkeypatch):
    """H7: after hiding, the feed drops a message and a question alert whose sessions are all hidden, and keeps a message from a hidden session to a visible one."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    id_h1, _ = add_session(server, tmp_path, "h_one")
    id_v, _ = add_session(server, tmp_path, "v_two")
    id_h3, _ = add_session(server, tmp_path, "h_three")

    def message(i: int, frm: str, to: str, text: str) -> None:
        server.log.append({
            "ts": at(today, i),
            "type": "message",
            "via": "flotilla",
            "id": f"m{i}",
            "from": frm,
            "to": to,
            "kind": "info",
            "card": None,
            "re": None,
            "text": text,
            "delivery": "inline",
        })

    message(1, "h_one", "h_three", "hidden-only chatter")
    message(2, "h_one", "v_two", "crossing message")
    server.log.append({
        "ts": at(today, 3),
        "type": "user_alert",
        "id": "ua_hidden_q",
        "kind": "question",
        "session": id_h1,
        "text": "hidden question",
        "data": {"source": "flotilla"},
    })
    server.log.append({
        "ts": at(today, 4),
        "type": "user_alert",
        "id": "ua_visible_q",
        "kind": "question",
        "session": id_v,
        "text": "visible question",
        "data": {"source": "flotilla"},
    })

    def feed_texts() -> list[str]:
        return [str(item.get("text", "")) for item in snapshot(client)["feed"]]

    def mentions(texts: list[str], needle: str) -> bool:
        return any(needle in text for text in texts)

    before = feed_texts()
    assert mentions(before, "hidden-only chatter"), before
    assert mentions(before, "hidden question"), before

    assert put_hidden(client, id_h1, True).status_code == 200
    assert put_hidden(client, id_h3, True).status_code == 200

    after = feed_texts()
    assert not mentions(after, "hidden-only chatter"), after
    assert not mentions(after, "hidden question"), after
    assert mentions(after, "crossing message"), after
    assert mentions(after, "visible question"), after


# ---- H7: the account-wide usage alert (no session of its own) stays while any session is visible

USAGE_ALERT_ID = "ua_usage_zero"


def reject_on_limit(server: Server, today: str, i: int, session: str) -> None:
    """A session reports its five-hour limit as rejected (a `rate_limit` point with status rejected)."""
    server.log.append({
        "ts": at(today, i),
        "type": "rate_limit",
        "rate_limit_type": "five_hour",
        "status": "rejected",
        "utilization": 1,
        "resets_at": "2026-11-16T00:20:00.000Z",
        "session": session,
    })


def account_usage_alert(server: Server, today: str, i: int) -> None:
    """The account-wide usage alert once the limit is hit: no session of its own, nothing remaining."""
    server.log.append({
        "ts": at(today, i),
        "type": "user_alert",
        "id": USAGE_ALERT_ID,
        "kind": "usage",
        "session": None,
        "text": "Claude 5-hour limit: 0% left",
        "data": {
            "limit": "five_hour",
            "threshold": 0,
            "remaining": 0,
            "resets_at": "2026-11-16T00:20:00.000Z",
            "resets": None,
        },
    })


def usage_entries(client: TestClient) -> list[dict]:
    """The feed entries of the usage alert, whose feed id is `alert:<alert id>`."""
    return [item for item in snapshot(client)["feed"] if item.get("id") == f"alert:{USAGE_ALERT_ID}"]


def is_session(value, board_id: str, name: str) -> bool:
    """A feed entry's session names one session, by its stable id or its name."""
    return value in (board_id, name)


def test_usage_alert_stays_as_the_other_rejected_session_when_the_last_rejected_one_is_hidden(tmp_path, monkeypatch):
    """H7: A and B rejected on the limit in that order and B hidden: the usage alert stays and shows as A's."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    id_a, _ = add_session(server, tmp_path, "a_first")
    id_b, _ = add_session(server, tmp_path, "b_second")
    reject_on_limit(server, today, 1, id_a)
    reject_on_limit(server, today, 2, id_b)
    account_usage_alert(server, today, 3)

    before = usage_entries(client)
    assert len(before) == 1, before

    assert put_hidden(client, id_b, True).status_code == 200

    after = usage_entries(client)
    assert len(after) == 1, after
    assert is_session(after[0]["session"], id_a, "a_first"), after


def test_usage_alert_stays_as_the_first_visible_session_when_the_only_rejected_one_is_hidden(tmp_path, monkeypatch):
    """H7: with the only rejected session hidden, the usage alert stays and shows as the first visible session's."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    id_a, _ = add_session(server, tmp_path, "a_rejected")
    id_b, _ = add_session(server, tmp_path, "b_visible")
    reject_on_limit(server, today, 1, id_a)
    account_usage_alert(server, today, 2)

    before = usage_entries(client)
    assert len(before) == 1, before

    assert put_hidden(client, id_a, True).status_code == 200

    after = usage_entries(client)
    assert len(after) == 1, after
    assert is_session(after[0]["session"], id_b, "b_visible"), after


def test_usage_alert_is_out_of_the_feed_when_every_session_is_hidden(tmp_path, monkeypatch):
    """H7: with every session hidden, the account-wide usage alert is out of the feed."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    today = utc_today_t0()
    id_a, _ = add_session(server, tmp_path, "a_first")
    id_b, _ = add_session(server, tmp_path, "b_second")
    reject_on_limit(server, today, 1, id_a)
    reject_on_limit(server, today, 2, id_b)
    account_usage_alert(server, today, 3)

    before = usage_entries(client)
    assert len(before) == 1, before

    assert put_hidden(client, id_a, True).status_code == 200
    assert put_hidden(client, id_b, True).status_code == 200

    assert usage_entries(client) == [], snapshot(client)["feed"]
