"""specs/flotilla-round3.md M14: ask_user, a non-blocking question to the user, through the board MCP; its O5 question
alert, the answer route, and the open questions list."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, lines, post, start, strip_ts
from flotilla.coordination import questions
from flotilla.log import EventLog
from mcp_fixtures import mcp_session, stable_id
from sdk_fixtures import inbox
from test_cli_reach import stop_session

pytestmark = needs_screen


def as_list(got):
    return got["items"] if isinstance(got, dict) and "items" in got else got


def question_alerts(flotilla):
    return [a for a in as_list(flotilla.get_json("/api/user-alerts?after=")) if a.get("kind") == "question"]


def source(alert):
    return alert.get("source") or (alert.get("data") or {}).get("source")


def resolved(alert):
    return bool(alert.get("resolved") or alert.get("resolved_ts"))


def is_session(flotilla, value, n):
    return value in (n, stable_id(flotilla, n))


def answer_text(qid, first_line, answer):
    return f'Answer to your question {qid} ("{first_line}"): {answer}'


def test_ask_user_returns_id_and_logs_question(mc):
    """M14: ask_user returns {"id"} at once and logs {"type": "user_question", "id", "session", "question", "options",
    "multi"}, options null and multi false by default."""
    start(mc)
    n, _, client = mcp_session(mc)
    got = client.call("ask_user", question="Should I also refactor the lexer?")
    assert set(got) == {"id"} and isinstance(got["id"], str), got
    [q] = [strip_ts(e) for e in events_of(mc, "user_question")]
    assert is_session(mc, q.pop("session"), n), q
    assert q == {"type": "user_question", "id": got["id"], "question": "Should I also refactor the lexer?",
                 "options": None, "multi": False}


def test_ask_user_raises_question_alert_with_source_flotilla(mc):
    """M14/O5: the question raises a user alert of kind question, source flotilla, with the question as its text, for
    the asking session; it is logged as user_alert."""
    start(mc)
    n, _, client = mcp_session(mc)
    client.call("ask_user", question="Merge now or wait for review?")
    wait_for(lambda: question_alerts(mc), 10)
    [alert] = question_alerts(mc)
    assert (alert.get("text"), source(alert), is_session(mc, alert.get("session"), n), resolved(alert)) == (
        "Merge now or wait for review?", "flotilla", True, False), alert
    logged = [e for e in events_of(mc, "user_alert") if e.get("kind") == "question"]
    assert [e["id"] for e in logged] == [alert["id"]]


def test_answer_logs_and_queues_answer_to_the_session(mc):
    """M14: POST /api/user-questions/<id>/answer logs user_answer and queues the answer to the session as a user send
    "Answer to your question <id> ("<first line>"): <answer>", which is typed into it; the alert resolves."""
    start(mc)
    n, _, client = mcp_session(mc)
    qid = client.call("ask_user", question="Merge now or wait for review?\nThe CI is green.")["id"]
    wait_for(lambda: question_alerts(mc), 10)
    assert post(mc, f"/api/user-questions/{qid}/answer", {"answer": "wait for review"})[0] == 200
    answers = [strip_ts(e) for e in events_of(mc, "user_answer")]
    assert [(e["id"], e.get("answer")) for e in answers] == [(qid, "wait for review")]
    want = answer_text(qid, "Merge now or wait for review?", "wait for review")
    assert [i["text"] for i in mc.get_json(f"/api/sessions/{n}/queue")] == [want]
    assert wait_for(lambda: want in lines(mc, f"flotilla_{n}"), 15, 0.2), lines(mc, f"flotilla_{n}")
    wait_for(lambda: all(resolved(a) for a in question_alerts(mc)), 10)
    assert [resolved(a) for a in question_alerts(mc)] == [True]


def test_options_and_multi(mc):
    """M14: options and multi are logged with the question, the alert's data holds the options, and an answer of
    chosen options is queued with both of them."""
    start(mc)
    n, _, client = mcp_session(mc)
    qid = client.call("ask_user", question="Which databases should the tests cover?",
                      options=["postgres", "sqlite", "mysql"], multi=True)["id"]
    [q] = events_of(mc, "user_question")
    assert (q["options"], q["multi"]) == (["postgres", "sqlite", "mysql"], True)
    wait_for(lambda: question_alerts(mc), 10)
    [alert] = question_alerts(mc)
    assert (alert.get("data") or {}).get("options") == ["postgres", "sqlite", "mysql"], alert
    assert post(mc, f"/api/user-questions/{qid}/answer", {"answer": ["postgres", "sqlite"]})[0] == 200
    [item] = mc.get_json(f"/api/sessions/{n}/queue")
    head = f'Answer to your question {qid} ("Which databases should the tests cover?"): '
    assert item["text"].startswith(head) and "postgres" in item["text"] and "sqlite" in item["text"], item
    assert "mysql" not in item["text"][len(head):], item


def test_open_questions_list(mc):
    """M14: GET /api/user-questions?open=1 lists the open questions; an answered one leaves the list."""
    start(mc)
    _, _, client = mcp_session(mc)
    q1 = client.call("ask_user", question="First?")["id"]
    q2 = client.call("ask_user", question="Second?")["id"]
    assert sorted(i["id"] for i in as_list(mc.get_json("/api/user-questions?open=1"))) == sorted([q1, q2])
    assert post(mc, f"/api/user-questions/{q1}/answer", {"answer": "yes"})[0] == 200
    assert [i["id"] for i in as_list(mc.get_json("/api/user-questions?open=1"))] == [q2]


def dismiss_question(flotilla, qid):
    """Dismiss an ask_user question with a bodyless HTTP request."""
    status, _, body = flotilla.request(
        "POST", f"/api/user-questions/{qid}/dismiss", headers={"Origin": flotilla.origin}
    )
    return status, json.loads(body)


@pytest.mark.parametrize("session_state", ["running", "stopped", "forgotten"])
def test_dismiss_closes_question_and_alert_without_sending(mc, session_state):
    """D1: Dismiss closes an ask_user question independently of the asking runner."""
    start(mc)
    name, fake, client = mcp_session(mc)
    qid = client.call("ask_user", question="Keep the previous setting?")["id"]
    other_id = client.call("ask_user", question="Which report should I use?")["id"]
    assert wait_for(lambda: len(question_alerts(mc)) == 2, 10)
    alerts = {alert["data"]["question_id"]: alert for alert in question_alerts(mc)}
    previous = {q["id"]: q for q in mc.get_json("/api/user-questions")}
    if session_state != "running":
        stop_session(mc, name)
    cursor = mc.get_json("/api/user-alerts?after=")["cursor"]
    delivered_before = inbox(mc, fake["session_id"])
    if session_state == "forgotten":
        assert mc.cli("forget", name, "--yes").returncode == 0
        [forgotten] = events_of(mc, "session_forget")
        for question_id in (qid, other_id):
            assert dismiss_question(mc, question_id) == (409, {"detail": f"{question_id} is dismissed"})
        assert mc.get_json("/api/user-questions") == [
            {**previous[key], "session": None, "dismissed_ts": forgotten["ts"]}
            for key in (qid, other_id)
        ]
        updates = mc.get_json("/api/user-alerts?" + urlencode({"after": cursor}))["items"]
        assert [
            (a["id"], a["resolved_ts"], a["seen_ts"]) for a in updates if a["kind"] == "question"
        ] == [(alerts[key]["id"], forgotten["ts"], forgotten["ts"]) for key in (other_id, qid)]
        assert events_of(mc, "user_question_dismissed") == []
        assert events_of(mc, "user_answer") == events_of(mc, "user_send") == []
        assert inbox(mc, fake["session_id"]) == delivered_before
        return

    status, response = dismiss_question(mc, qid)
    assert status == 200
    [event] = events_of(mc, "user_question_dismissed")
    assert strip_ts(event) == {"type": "user_question_dismissed", "id": qid, "telegram_message": None}
    expected = {
        **previous[qid],
        "session": name,
        "dismissed_ts": event["ts"],
        "answer": None,
        "answered_ts": None,
    }
    assert response == expected
    questions = {q["id"]: q for q in mc.get_json("/api/user-questions")}
    assert questions == {
        qid: expected,
        other_id: {**previous[other_id], "session": expected["session"], "dismissed_ts": None},
    }
    [resolved_event] = [
        event for event in events_of(mc, "user_alert_resolved") if event["id"] == alerts[qid]["id"]
    ]
    after = {alert["data"]["question_id"]: alert for alert in question_alerts(mc)}
    assert after[qid]["resolved_ts"] == resolved_event["ts"]
    assert after[qid]["data"]["dismissed_ts"] == event["ts"]
    assert not resolved(after[other_id])
    updates = mc.get_json("/api/user-alerts?" + urlencode({"after": cursor}))["items"]
    assert [alert for alert in updates if alert["id"] == alerts[qid]["id"]] == [after[qid]]
    assert events_of(mc, "user_answer") == events_of(mc, "user_send") == []
    assert inbox(mc, fake["session_id"]) == delivered_before


def test_dismiss_and_answer_refuse_closed_questions(mc):
    """D2: Unknown and closed questions refuse without a second event or send."""
    start(mc)
    _, _, client = mcp_session(mc)
    dismissed_id = client.call("ask_user", question="Try again?", options=["Yes", "No"])["id"]
    answered_id = client.call("ask_user", question="Ready?")["id"]
    assert dismiss_question(mc, dismissed_id)[0] == 200
    assert post(mc, f"/api/user-questions/{answered_id}/answer", {"answer": "yes"})[0] == 200
    before = {kind: events_of(mc, kind) for kind in ("user_question_dismissed", "user_answer", "user_send")}
    refused = (409, {"detail": f"{dismissed_id} is dismissed"})
    assert dismiss_question(mc, dismissed_id) == refused
    assert post(mc, f"/api/user-questions/{dismissed_id}/answer", {"answer": "no"}) == refused
    result = mc.cli("answer", dismissed_id, "99")
    assert (result.returncode, result.stderr.strip()) == (2, f"refused: {dismissed_id} is dismissed")
    assert dismiss_question(mc, answered_id) == (409, {"detail": f"{answered_id} is answered"})
    assert dismiss_question(mc, "q999") == (404, {"detail": "unknown question q999"})
    assert {kind: events_of(mc, kind) for kind in before} == before


def test_dismiss_and_answer_race_has_one_winner(mc):
    """D2: Concurrent Answer and Dismiss can commit only one terminal transition."""
    start(mc)
    _, _, client = mcp_session(mc)
    qid = client.call("ask_user", question="Try again?")["id"]
    barrier = Barrier(2)

    def answer():
        barrier.wait(timeout=10)
        return post(mc, f"/api/user-questions/{qid}/answer", {"answer": "yes"})

    def dismiss():
        barrier.wait(timeout=10)
        return dismiss_question(mc, qid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        answered = pool.submit(answer)
        dismissed = pool.submit(dismiss)
        answer_status, answer_body = answered.result()
        dismiss_status, dismiss_body = dismissed.result()
    if answer_status == 200:
        assert (dismiss_status, dismiss_body) == (409, {"detail": f"{qid} is answered"})
        assert [event["id"] for event in events_of(mc, "user_answer")] == [qid]
        assert len(events_of(mc, "user_send")) == 1
        assert events_of(mc, "user_question_dismissed") == []
    else:
        assert dismiss_status == 200
        assert (answer_status, answer_body) == (409, {"detail": f"{qid} is dismissed"})
        assert [event["id"] for event in events_of(mc, "user_question_dismissed")] == [qid]
        assert events_of(mc, "user_answer") == events_of(mc, "user_send") == []


def test_dismissed_questions_stay_closed_after_replay(mc):
    """D3: Replay keeps dismissal timestamps and removes the question from each open view."""
    start(mc)
    name, _, client = mcp_session(mc)
    qid = client.call("ask_user", question="Keep the previous setting?")["id"]
    answered_id = client.call("ask_user", question="Ready?")["id"]
    assert post(mc, f"/api/user-questions/{answered_id}/answer", {"answer": "yes"})[0] == 200
    assert wait_for(lambda: len(question_alerts(mc)) == 2, 10)
    cards = {card["name"]: card for card in mc.get_json("/api/starred")["cards"]}
    assert [q["id"] for q in cards[name]["open_questions"]] == [qid]
    status, view = dismiss_question(mc, qid)
    assert status == 200
    [event] = events_of(mc, "user_question_dismissed")
    assert view["dismissed_ts"] == event["ts"]

    assert mc.stop_server() == 0
    start(mc)
    questions = {q["id"]: q for q in mc.get_json("/api/user-questions")}
    assert questions[qid] == view
    assert questions[answered_id]["dismissed_ts"] is None
    assert mc.get_json("/api/user-questions?open=1") == []
    listed = mc.cli("questions")
    assert (listed.returncode, listed.stdout) == (0, "no open questions\n")
    cards = {card["name"]: card for card in mc.get_json("/api/starred")["cards"]}
    assert cards[name]["open_questions"] == []


def test_dismiss_rolls_back_when_alert_resolution_cannot_be_written(tmp_path):
    """D1/D3: A failed alert-resolution write leaves the question and alert open after replay."""
    dismiss = getattr(questions, "dismiss", None)
    assert callable(dismiss), "questions.dismiss must be available"
    path = tmp_path / "events.sqlite3"
    log = EventLog(path)
    try:
        log.append({
            "type": "user_question", "id": "q1", "session": "worker-id",
            "question": "Which report?", "options": None, "multi": False,
        })
        log.append({
            "type": "user_alert", "id": "a1", "session": "worker-id",
            "kind": "question", "text": "Which report?", "data": {"question_id": "q1"},
        })
        before = log.events.copy()
        with log.db:
            log.db.execute("""
                CREATE TRIGGER reject_resolution BEFORE INSERT ON events
                WHEN NEW.type = 'user_alert_resolved'
                BEGIN SELECT RAISE(ABORT, 'resolution write failed'); END
            """)

        with pytest.raises(sqlite3.IntegrityError, match="resolution write failed"):
            dismiss(SimpleNamespace(log=log), "q1")

        assert log.events == before
        assert log.board["questions"]["q1"]["dismissed_ts"] is None
        assert log.board["user_alerts"]["a1"]["resolved_ts"] is None
    finally:
        log.db.close()

    replay = EventLog(path)
    try:
        assert replay.events == before
        assert [question["id"] for question in questions.questions(SimpleNamespace(log=replay), True)] == ["q1"]
        assert replay.board["user_alerts"]["a1"]["resolved_ts"] is None
    finally:
        replay.db.close()
