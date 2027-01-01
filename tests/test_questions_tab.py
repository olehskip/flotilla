"""Check session filters, API documentation and question alert identities."""

import json

from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import post, start
from mcp_fixtures import mcp_session, stable_id

pytestmark = needs_screen


def as_list(got):
    return got["items"] if isinstance(got, dict) and "items" in got else got


def ids(got):
    return [q["id"] for q in as_list(got)]


def get(flotilla, path):
    """GET with the test's basic auth: (status, parsed JSON body or None)."""
    status, _, body = flotilla.request("GET", path)
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None
    return status, parsed


def ask(client, text):
    return client.call("ask_user", question=text)["id"]


# ---- Q1: GET /api/user-questions?session=<name>


def test_q1_session_filter_returns_only_that_sessions_questions(mc):
    """Q1: GET /api/user-questions?session=<name> lists the questions of that session and none of another session's."""
    start(mc)
    _, _, qa = mcp_session(mc, "qa")
    _, _, qb = mcp_session(mc, "qb")
    a1, a2 = ask(qa, "Alpha one?"), ask(qa, "Alpha two?")
    b1 = ask(qb, "Beta one?")
    status, body = get(mc, "/api/user-questions?session=qa")
    assert status == 200, (status, body)
    assert sorted(ids(body)) == sorted([a1, a2]), body
    assert b1 not in ids(body), body
    status, body = get(mc, "/api/user-questions?session=qb")
    assert status == 200 and ids(body) == [b1], (status, body)


def test_q1_session_filter_still_matches_after_a_rename(mc):
    """Q1: a question asked before a rename still shows under the session's new name, since it matches the session's
    current id."""
    start(mc)
    _, _, qa = mcp_session(mc, "qa")
    _, _, qb = mcp_session(mc, "qb")
    q1 = ask(qa, "Asked before the rename?")
    other = ask(qb, "Another session's question?")
    assert post(mc, "/api/sessions/qa/rename", {"name": "qa2"})[0] == 200
    q2 = ask(qa, "Asked after the rename?")
    status, body = get(mc, "/api/user-questions?session=qa2")
    assert status == 200, (status, body)
    assert sorted(ids(body)) == sorted([q1, q2]), body
    assert other not in ids(body), body


def test_q1_unknown_session_name_is_404(mc):
    """Q1: GET /api/user-questions?session=<name> for a name no session has returns 404."""
    start(mc)
    mcp_session(mc, "qa")
    status, _ = get(mc, "/api/user-questions?session=no-such-session")
    assert status == 404, status


def test_q1_session_filter_combines_with_open(mc):
    """Q1: session=<name> together with open=1 lists only that session's open questions; an answered one leaves the
    list while the plain session filter still shows it."""
    start(mc)
    _, _, qa = mcp_session(mc, "qa")
    _, _, qb = mcp_session(mc, "qb")
    q1 = ask(qa, "First?")
    q2 = ask(qa, "Second?")
    other = ask(qb, "Other session?")
    assert post(mc, f"/api/user-questions/{q1}/answer", {"answer": "yes"})[0] == 200
    status, body = get(mc, "/api/user-questions?session=qa&open=1")
    assert status == 200 and ids(body) == [q2], (status, body)
    assert other not in ids(body), body
    status, body = get(mc, "/api/user-questions?session=qa")
    assert status == 200 and sorted(ids(body)) == sorted([q1, q2]), (status, body)


def test_q1_without_session_param_lists_every_session(mc):
    """Q1: without session, GET /api/user-questions still lists the questions of all sessions, as before."""
    start(mc)
    _, _, qa = mcp_session(mc, "qa")
    _, _, qb = mcp_session(mc, "qb")
    a1 = ask(qa, "Alpha?")
    b1 = ask(qb, "Beta?")
    status, body = get(mc, "/api/user-questions")
    assert status == 200, (status, body)
    assert {a1, b1} <= set(ids(body)), body


# ---- Q2: docs/api.md


def test_q2_api_doc_row_for_user_questions_mentions_session():
    """Q2: the docs/api.md row for GET /user-questions mentions the session parameter."""
    rows = [line for line in (REPO / "docs" / "api.md").read_text().splitlines() if "GET /user-questions" in line]
    assert rows, "no docs/api.md row for GET /user-questions"
    assert any("session" in row for row in rows), rows


def question_alerts(flotilla):
    got = flotilla.get_json("/api/user-alerts?after=")
    items = got["items"] if isinstance(got, dict) and "items" in got else got
    return [a for a in items if a.get("kind") == "question"]


def test_q12_question_alert_carries_session_id(mc):
    """Q12: after a session asks, GET /api/user-alerts lists its question alert with session 'qa' and session_id equal
    to the session's stable id."""
    start(mc)
    n, _, client = mcp_session(mc, "qa")
    client.call("ask_user", question="Which branch?")
    wait_for(lambda: question_alerts(mc), 10)
    [alert] = question_alerts(mc)
    assert (alert.get("session"), alert.get("session_id")) == ("qa", stable_id(mc, n)), alert


def test_q12_after_rename_session_is_new_name_and_id_unchanged(mc):
    """Q12: after a rename, the alerts of that session show the new name in session, and session_id is unchanged, for
    an alert raised before the rename and one raised after it."""
    start(mc)
    n, _, client = mcp_session(mc, "qa")
    sid = stable_id(mc, n)
    client.call("ask_user", question="Asked before the rename?")
    wait_for(lambda: question_alerts(mc), 10)
    assert post(mc, "/api/sessions/qa/rename", {"name": "qa2"})[0] == 200
    client.call("ask_user", question="Asked after the rename?")
    wait_for(lambda: len(question_alerts(mc)) == 2, 10)
    alerts = question_alerts(mc)
    assert sorted((a.get("session"), a.get("session_id")) for a in alerts) == [("qa2", sid), ("qa2", sid)], alerts
