"""specs/live-link-race.md D3-D15: serve holds sends, peer messages, alerts and Deliver again until the session's
RunnerLink is subscribed (server.link(name) is not None). In-process: a Server on a temp home, server.link gated by the
test, and the runner calls of flotilla.sdk / sends / say / board_alerts recorded instead of sent."""

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from flotilla.coordination import board_alerts, questions, say as say_mod, sends
from flotilla import sdk as sdk_mod
from flotilla import control as control_mod, server as server_mod
from test_overdue_actions import _log_flotilla_msg, _make_app
from test_starred import AUTH, add_session, recent_ts

GRAPH = {"edges": [["A", "B"]]}
HEADERS = {"Origin": "http://testserver"}


class Sent:
    """Stands in for the runner calls serve makes (flotilla.sdk.runner_call). Records each request; `reply` is what
    the call returns (None means the runner did not answer). With `gate`, records the calls made while not linked."""

    def __init__(self, gate=None, reply=None):
        self.calls: list[dict] = []
        self.early: list[dict] = []
        self.gate = gate
        self.reply = reply or (lambda request: {"ok": True})

    async def __call__(self, server, session, request, *args, **kwargs):
        self.calls.append(request)
        if self.gate is not None and not self.gate.on:
            self.early.append(request)
        return self.reply(request)

    def ops(self, op):
        return [c for c in self.calls if c.get("op") == op]


def record_runner_calls(mp, sent: Sent):
    for module in (sdk_mod, sends, server_mod, say_mod, board_alerts, control_mod):
        mp.setattr(module, "runner_call", sent, raising=False)


def gate(server, mp, name: str):
    """server.link(name) is None until state.on is set; then it answers a linked RunnerLink stand-in."""
    state = SimpleNamespace(on=False)

    def link(n):
        return SimpleNamespace(connected=True, busy=False, input_queue=[]) if state.on and n == name else None

    mp.setattr(server, "link", link)
    return state


def stub_poll(mp, server):
    """say runs server.poll() first. The Server here has no screens, so the real poll would mark a running recipient
    not running and refuse it before the link check; stub it so the recipient keeps its recipient_state (D9, D12)."""

    async def no_poll():
        return None

    mp.setattr(server, "poll", no_poll)


def stopped_runner(wakes: list):
    return SimpleNamespace(connected=False, busy=False, input_queue=[], wake=lambda: wakes.append(1))


def setup_session(server, tmp_path, name="S", running=True):
    board_id, claude_sid = add_session(server, tmp_path, name, running=running, status="idle")
    (server.config.home / "graph.json").write_text(json.dumps(GRAPH))
    return board_id, claude_sid


def queue_of(client, name):
    body = client.get(f"/api/sessions/{name}/queue", auth=AUTH).json()
    items = body.get("items", body) if isinstance(body, dict) else body
    return [(i["id"], i["state"], i["reason"]) for i in items]


def events(server, kind):
    return [e for e in server.log.events if e.get("type") == kind]


def parsed(out):
    """say's output as JSON when it is JSON, else the text itself (a refusal), so a failure shows the text."""
    try:
        return json.loads(out)
    except ValueError:
        return out


def tell(sender, to, text):
    return {"from": sender, "to": to, "kind": "info", "text": text, "card": None, "re": None}


async def poll_once(server):
    """One poll of the held sends in the order the spec gives: user sends, held peers, redeliveries, alerts."""
    await sends.deliver(server)
    await say_mod.deliver_peers(server)
    await say_mod.deliver_redeliveries(server)
    await board_alerts.deliver_alerts(server)


# ---- D3: a user send is held while the link is not subscribed


def test_d3_user_send_held_while_unlinked_and_wakes_the_link_once(tmp_path, monkeypatch):
    """D3: a queued send to a running SDK session whose link is not subscribed makes no runner call, stays queued
    with reason "connecting to the runner", and wakes the session's link once."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, claude_sid = setup_session(server, tmp_path)
    sent = Sent()
    record_runner_calls(monkeypatch, sent)
    monkeypatch.setattr(server, "link", lambda name: None)
    wakes: list = []
    server.runners[claude_sid] = stopped_runner(wakes)
    u1 = sends.queue_send(server, board_id, "first")

    asyncio.run(sends.deliver(server))

    assert sent.calls == []
    assert queue_of(client, "S") == [(u1, "queued", "connecting to the runner")]
    assert len(wakes) == 1


def test_d3_no_runner_entry_means_no_wake_and_no_error(tmp_path, monkeypatch):
    """D3: with no RunnerLink for the session at all, a held send wakes nothing and raises nothing."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = setup_session(server, tmp_path)
    sent = Sent()
    record_runner_calls(monkeypatch, sent)
    monkeypatch.setattr(server, "link", lambda name: None)
    u1 = sends.queue_send(server, board_id, "first")

    asyncio.run(sends.deliver(server))

    assert sent.calls == []
    assert queue_of(client, "S") == [(u1, "queued", "connecting to the runner")]


# ---- D4: once linked, the head goes once and is logged


def test_d4_held_send_goes_once_after_link_and_is_logged(tmp_path, monkeypatch):
    """D4: once the session's link is subscribed, the next deliver sends {"op": "send", "id": "u1"} once; the item
    becomes sent with reason null, and one message event (via user) is logged."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, claude_sid = setup_session(server, tmp_path)
    state = gate(server, monkeypatch, "S")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    sends.queue_send(server, board_id, "first")
    asyncio.run(sends.deliver(server))
    assert sent.calls == []

    state.on = True
    asyncio.run(sends.deliver(server))

    assert len(sent.calls) == 1
    assert sent.calls[0]["op"] == "send" and sent.calls[0]["id"] == "u1"
    assert queue_of(client, "S") == [("u1", "sent", None)]
    assert len([e for e in events(server, "message") if e.get("via") == "user"]) == 1


# ---- D5: a session that is not running, or an unanswered runner, stays "runner not reachable"


def test_d5_not_running_session_is_unreachable_and_untouched(tmp_path, monkeypatch):
    """D5: a send to a session that is not running has reason "runner not reachable" and makes no runner call."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = setup_session(server, tmp_path, running=False)
    state = gate(server, monkeypatch, "S")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    u1 = sends.queue_send(server, board_id, "first")

    asyncio.run(sends.deliver(server))

    assert sent.calls == []
    assert queue_of(client, "S") == [(u1, "queued", "runner not reachable")]


def test_d5_linked_runner_that_does_not_answer_stays_unreachable(tmp_path, monkeypatch):
    """D5: linked, but the runner call returns None: the item stays queued with reason "runner not reachable"."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = setup_session(server, tmp_path)
    state = gate(server, monkeypatch, "S")
    state.on = True
    sent = Sent(gate=state, reply=lambda request: None)
    record_runner_calls(monkeypatch, sent)
    u1 = sends.queue_send(server, board_id, "first")

    asyncio.run(sends.deliver(server))

    assert [c["op"] for c in sent.calls] == ["send"]
    assert queue_of(client, "S") == [(u1, "queued", "runner not reachable")]


# ---- D6: order of held sends


def test_d6_held_sends_reach_the_runner_in_queue_order_one_per_deliver(tmp_path, monkeypatch):
    """D6: three sends queued while unlinked reach the runner after linking as u1, u2, u3, each once, one per deliver."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = setup_session(server, tmp_path)
    state = gate(server, monkeypatch, "S")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    ids = [sends.queue_send(server, board_id, text) for text in ("one", "two", "three")]
    asyncio.run(sends.deliver(server))
    assert sent.calls == []

    state.on = True
    for step in range(3):
        asyncio.run(sends.deliver(server))
        assert [c["id"] for c in sent.ops("send")] == ids[: step + 1], step

    assert [c["id"] for c in sent.ops("send")] == ["u1", "u2", "u3"]
    assert sent.early == []


# ---- D7: questions.answer queues through the same gate


def test_d7_answer_to_unlinked_session_waits_for_link(tmp_path, monkeypatch):
    """D7: questions.answer of a session that is not linked stays queued with reason "connecting to the runner"
    until the link is subscribed, then becomes sent."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    setup_session(server, tmp_path, name="A")
    state = gate(server, monkeypatch, "A")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    qid = questions.ask(server, "A", "Which parser?", None, False)

    questions.answer(server, qid, "the public one")
    asyncio.run(sends.deliver(server))

    assert sent.calls == []
    items = queue_of(client, "A")
    assert [(state_, reason) for _, state_, reason in items] == [("queued", "connecting to the runner")]

    state.on = True
    asyncio.run(sends.deliver(server))

    assert [c["op"] for c in sent.calls] == ["send"]
    assert [state_ for _, state_, _ in queue_of(client, "A")] == ["sent"]


# ---- D8: push_peer is False and wakes while unlinked


def test_d8_push_peer_is_false_and_wakes_while_unlinked(tmp_path, monkeypatch):
    """D8: push_peer to a running SDK session that is not linked returns False, makes no runner call and wakes the
    link; once linked it returns True and sends one peer call."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    _, claude_sid = setup_session(server, tmp_path)
    state = gate(server, monkeypatch, "S")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    wakes: list = []
    server.runners[claude_sid] = stopped_runner(wakes)

    assert asyncio.run(server.push_peer("S", "hello", {})) is False
    assert sent.calls == []
    assert len(wakes) == 1

    state.on = True
    assert asyncio.run(server.push_peer("S", "hello", {})) is True
    assert [c["op"] for c in sent.calls] == ["peer"]


# ---- D9: say queues peers while unlinked; refusals unchanged


def test_d9_say_queues_peers_while_unlinked_then_delivers_in_order(tmp_path, monkeypatch):
    """D9: say to an unlinked running recipient returns {"id": "m<n>", "delivery": "queued"} and logs peer_queued; a
    second message is queued too; after linking, deliver_peers logs message events m1, m2 with delivery peer."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    setup_session(server, tmp_path, name="A")
    setup_session(server, tmp_path, name="B")
    state = gate(server, monkeypatch, "B")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    stub_poll(monkeypatch, server)

    code1, out1 = asyncio.run(say_mod.say(server, tell("A", "B", "first note"), frozenset()))
    code2, out2 = asyncio.run(say_mod.say(server, tell("A", "B", "second note"), frozenset()))

    assert (code1, parsed(out1)) == (0, {"id": "m1", "delivery": "queued"})
    assert (code2, parsed(out2)) == (0, {"id": "m2", "delivery": "queued"})
    assert [e["id"] for e in events(server, "peer_queued")] == ["m1", "m2"]
    assert sent.calls == []

    state.on = True
    asyncio.run(say_mod.deliver_peers(server))

    delivered = [(e["id"], e.get("delivery")) for e in events(server, "message") if e.get("delivery") == "peer"]
    assert delivered == [("m1", "peer"), ("m2", "peer")]
    assert [c["op"] for c in sent.calls] == ["peer", "peer"]
    assert sent.early == []


def test_d9_refusal_for_a_recipient_not_running_is_unchanged(tmp_path, monkeypatch):
    """D9: a recipient that is not running is still refused "<to> is not running", and no peer_queued is logged."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    setup_session(server, tmp_path, name="A")
    setup_session(server, tmp_path, name="B", running=False)
    sent = Sent()
    record_runner_calls(monkeypatch, sent)

    code, out = asyncio.run(say_mod.say(server, tell("A", "B", "hello"), frozenset()))

    assert code != 0
    assert "B is not running" in out
    assert events(server, "peer_queued") == []
    assert sent.calls == []


# ---- D10: alerts stay pending while unlinked


def test_d10_alert_stays_pending_until_linked_then_goes_once(tmp_path, monkeypatch):
    """D10: an alert due for an unlinked session stays in pending_alerts with no alert or overdue_reminded event and no
    runner call; once linked, the next deliver_alerts pushes it once with delivery peer."""
    monkeypatch.setattr(board_alerts, "HOLD_SECONDS", 0)
    monkeypatch.setattr(board_alerts, "BATCH_SECONDS", 0)
    server, _, _ = _make_app(tmp_path, monkeypatch)
    setup_session(server, tmp_path, name="B")
    state = gate(server, monkeypatch, "B")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    board_alerts.queue_alert(server, "B", "graph", "graph-line-one")

    asyncio.run(board_alerts.deliver_alerts(server))

    assert len(server.pending_alerts) == 1
    assert events(server, "alert") == []
    assert events(server, "overdue_reminded") == []
    assert sent.calls == []

    state.on = True
    asyncio.run(board_alerts.deliver_alerts(server))
    asyncio.run(board_alerts.deliver_alerts(server))

    alerts = events(server, "alert")
    assert len(alerts) == 1
    assert alerts[0]["delivery"] == "peer"
    assert "graph-line-one" in alerts[0]["text"]
    assert [c["op"] for c in sent.calls] == ["peer"]
    assert server.pending_alerts == []


# ---- D11: Deliver again is held while unlinked


def test_d11_deliver_again_is_held_while_unlinked_then_redelivered_once(tmp_path, monkeypatch):
    """D11: POST /api/messages/m1/deliver to an unlinked running SDK receiver returns 200 queued, pends the id, logs
    nothing and calls no runner; once linked, deliver_redeliveries pushes it and logs message_redelivered once."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    setup_session(server, tmp_path, name="A")
    setup_session(server, tmp_path, name="B")
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="check", minutes_old=5)
    state = gate(server, monkeypatch, "B")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)

    resp = client.post("/api/messages/m1/deliver", json={}, auth=AUTH, headers=HEADERS)

    assert (resp.status_code, resp.json()) == (200, {"id": "m1", "delivery": "queued"})
    assert "m1" in server.pending_redeliveries
    assert events(server, "message_redelivered") == []
    assert events(server, "peer_queued") == []
    assert sent.calls == []

    state.on = True
    asyncio.run(say_mod.deliver_redeliveries(server))

    assert [c["op"] for c in sent.calls] == ["peer"]
    assert "m1" not in server.pending_redeliveries
    assert [e["id"] for e in events(server, "message_redelivered")] == ["m1"]


# ---- D13: stop during the hold


def test_d13_stop_during_hold_then_resume_sends_once(tmp_path, monkeypatch):
    """D13: a send held while the session runs unlinked stays queued when the session stops (reason "runner not
    reachable" once the board shows it stopped), and is sent once after the resumed runner is linked."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, claude_sid = setup_session(server, tmp_path)
    state = gate(server, monkeypatch, "S")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    u1 = sends.queue_send(server, board_id, "held text")
    asyncio.run(sends.deliver(server))
    assert queue_of(client, "S") == [(u1, "queued", "connecting to the runner")]

    server.log.append({
        "ts": recent_ts(),
        "type": "session_state",
        "name": "S",
        "running": False,
        "at_shell": False,
        "attached": False,
        "status": "unknown",
        "session_id": claude_sid,
        "cwd": str(tmp_path / "S"),
    })
    asyncio.run(sends.deliver(server))
    assert queue_of(client, "S") == [(u1, "queued", "runner not reachable")]
    assert sent.calls == []

    server.log.append({
        "ts": recent_ts(),
        "type": "session_state",
        "name": "S",
        "running": True,
        "at_shell": False,
        "attached": False,
        "status": "idle",
        "session_id": claude_sid,
        "cwd": str(tmp_path / "S"),
    })
    state.on = True
    asyncio.run(sends.deliver(server))
    asyncio.run(sends.deliver(server))

    assert [c["id"] for c in sent.ops("send")] == [u1]
    assert queue_of(client, "S") == [(u1, "sent", None)]


# ---- D14: Reload during the hold keeps the holds


def test_d14_reload_holds_user_send_and_peer_then_each_delivered_once(tmp_path, monkeypatch):
    """D14: a user send and a peer message held during a Reload stay held (reloading, busy reload); after the
    replacement runner is linked, each is delivered exactly once."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = setup_session(server, tmp_path, name="A")
    board_b, _ = setup_session(server, tmp_path, name="B")
    server.reloading.add("B")
    server.busy["B"] = "reload"
    state = gate(server, monkeypatch, "B")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    stub_poll(monkeypatch, server)

    u1 = sends.queue_send(server, board_b, "user during reload")
    code, out = asyncio.run(say_mod.say(server, tell("A", "B", "peer during reload"), frozenset()))
    assert (code, parsed(out)) == (0, {"id": "m1", "delivery": "queued"})
    asyncio.run(poll_once(server))
    assert sent.calls == []
    assert [(id_, state_) for id_, state_, _ in queue_of(client, "B")] == [(u1, "queued")]

    server.reloading.discard("B")
    server.busy.pop("B", None)
    state.on = True
    asyncio.run(poll_once(server))
    asyncio.run(poll_once(server))

    assert [c["id"] for c in sent.ops("send")] == [u1]
    assert [c["op"] for c in sent.ops("peer")] == ["peer"]
    assert [e["id"] for e in events(server, "message") if e.get("delivery") == "peer"] == ["m1"]
    assert sent.early == []


# ---- D15: cancel during the hold


def test_d15_cancelled_held_send_is_never_sent_after_link(tmp_path, monkeypatch):
    """D15: cancelling a held send cancels it, and it is never sent after the link subscribes."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = setup_session(server, tmp_path)
    state = gate(server, monkeypatch, "S")
    sent = Sent(gate=state)
    record_runner_calls(monkeypatch, sent)
    u1 = sends.queue_send(server, board_id, "to cancel")
    u2 = sends.queue_send(server, board_id, "to keep")
    asyncio.run(sends.deliver(server))

    resp = client.post(f"/api/sessions/S/queue/{u1}/cancel", auth=AUTH, headers=HEADERS)
    assert resp.status_code == 200, resp.text

    state.on = True
    asyncio.run(sends.deliver(server))
    asyncio.run(sends.deliver(server))

    assert [c["id"] for c in sent.ops("send")] == [u2]
    assert [state_ for id_, state_, _ in queue_of(client, "S") if id_ == u1] != ["sent"]


# ---- D12: property, the held items in any order with any link timing


@given(
    data=st.data(),
    n_user=st.integers(0, 4),
    n_peer=st.integers(0, 4),
    n_alert=st.integers(0, 2),
    k=st.integers(0, 5),
)
def test_d12_any_order_and_link_timing_gives_exactly_once_and_no_early_call(data, n_user, n_peer, n_alert, k):
    """D12: with n_user sends, n_peer peer messages and n_alert alerts to one recipient in any order, polled, and the
    link subscribed after k polls, no runner call comes before the link; each user send goes once in queue order, each
    peer message once in id order, each alert line once, and nothing is left queued or pending."""
    tags = ["u"] * n_user + ["p"] * n_peer + ["a"] * n_alert
    order = data.draw(st.permutations(tags))
    with tempfile.TemporaryDirectory(prefix="ll-") as td, pytest.MonkeyPatch.context() as mp:
        tmp = Path(td)
        mp.setattr(board_alerts, "HOLD_SECONDS", 0)
        mp.setattr(board_alerts, "BATCH_SECONDS", 0)
        server, client, _ = _make_app(tmp, mp)
        setup_session(server, tmp, name="A")
        board_b, _ = setup_session(server, tmp, name="B")
        state = gate(server, mp, "B")
        sent = Sent(gate=state)
        record_runner_calls(mp, sent)
        stub_poll(mp, server)
        if k == 0:
            state.on = True
        polls = 0

        user_ids, peer_ids = [], []
        seen_user = seen_peer = seen_alert = 0
        for tag in order:
            if tag == "u":
                seen_user += 1
                user_ids.append(sends.queue_send(server, board_b, f"user-{seen_user}"))
            elif tag == "p":
                seen_peer += 1
                code, out = asyncio.run(say_mod.say(server, tell("A", "B", f"peer-{seen_peer}"), frozenset()))
                assert code == 0, out
                peer_ids.append(json.loads(out)["id"])
            else:
                seen_alert += 1
                board_alerts.queue_alert(server, "B", "graph", f"alert-line-{seen_alert}")
            asyncio.run(poll_once(server))
            polls += 1
            if polls == k:
                state.on = True
        while polls < k:  # k can exceed the number of actions: the link still turns on after k polls
            asyncio.run(poll_once(server))
            polls += 1
            if polls == k:
                state.on = True
        for _ in range(6):
            asyncio.run(poll_once(server))

        assert sent.early == []
        assert [c["id"] for c in sent.ops("send")] == user_ids
        # alerts also go out as op "peer" (meta kind "graph"), so count only the peer messages
        peer_calls = [c for c in sent.ops("peer") if c.get("meta", {}).get("kind") != "graph"]
        assert len(peer_calls) == n_peer
        delivered = [e["id"] for e in events(server, "message") if e.get("delivery") == "peer"]
        assert delivered == peer_ids
        alert_texts = [e["text"] for e in events(server, "alert") if e.get("delivery") == "peer"]
        for j in range(1, n_alert + 1):
            assert sum(text.count(f"alert-line-{j}") for text in alert_texts) == 1, j
        assert all(state_ == "sent" for _, state_, _ in queue_of(client, "B"))
        assert server.pending_alerts == []
        assert server.pending_redeliveries == {}
        assert {e["id"] for e in events(server, "peer_queued")} <= set(peer_ids)
