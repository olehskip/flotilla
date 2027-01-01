"""specs/queued-behind.md W1-W2: what a queued message waits behind.

W1: a driver that queues inputs itself (agy) reports its queue as input_queue events, one per put, take or clear, each
listing the inputs not yet taken, in order, with kind and ref. The runner passes the event on and includes the latest
in its subscribe reply. A driver that passes input into the running turn (Claude) never reports one.
W2: serve exposes the latest queue of a session with its queue data.

The page (W3, W4) names no function in the spec, so it has no test here.
"""

import asyncio
import os

import pytest
from acp_fake import acp_inbox, acp_op, acp_sid_of, install_acp_fake
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, new_idle, post, start
from sdk_fixtures import RunnerConn, inbox, runner_request, runner_sock, sdk, start_runner
from test_antigravity_driver import DriverEnv

from flotilla.drivers.antigravity import AntigravityDriver

pytestmark = needs_screen


def ok(reply):
    assert reply.get("type") == "reply" and reply.get("ok") is True, reply
    return reply


def queue_items(obj):
    """The input queue in a runner reply or serve body: the first non-empty list of {kind, ref} items under any key.
    None when no such list is there (the spec: a missing queue means nothing waits)."""
    if isinstance(obj, dict):
        for v in obj.values():
            found = queue_items(v)
            if found is not None:
                return found
    elif isinstance(obj, list):
        if obj and all(isinstance(i, dict) and "kind" in i and "ref" in i for i in obj):
            return obj
        for v in obj:
            found = queue_items(v)
            if found is not None:
                return found
    return None


def pairs(items):
    return [(i["kind"], i["ref"]) for i in items]


def last_queue(events):
    snaps = [e["items"] for e in events if e.get("type") == "input_queue"]
    return snaps[-1] if snaps else None


@pytest.fixture
def agy(ctl, monkeypatch):
    """The ctl flotilla with the ACP fake as bin/agy; no API key reaches anything it starts."""
    install_acp_fake(ctl)
    for k in [k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    return ctl


# ---- W1: the driver reports its queue


def test_w1_agy_driver_lists_inputs_behind_the_held_turn_in_take_order(tmp_path, monkeypatch):
    """W1: the agy driver emits input_queue on each put and take; a user send behind two peer messages is listed
    last, after them, with its kind and ref; each take drops the head of the list, and the peers and the user's
    send reach the agent in that same order."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send("first [hold]", [], ref="u1")
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 1, 10, 0.05)

            await drv.peer("check CI", {"from": "lead", "kind": "ask", "id": "m580"})
            await drv.peer("review MR 4", {"from": "lead", "kind": "ask", "id": "m581"})
            await drv.send("do you understand the task?", [], ref="u9")

            behind = [{"kind": "peer", "ref": "m580"}, {"kind": "peer", "ref": "m581"}, {"kind": "user", "ref": "u9"}]
            await asyncio.to_thread(wait_for, lambda: last_queue(events) == behind, 5, 0.05)
            assert last_queue(events) == behind

            mark = len(events)
            acp_op(env, acp_sid, {"op": "release"})
            await asyncio.to_thread(wait_for, lambda: len(acp_inbox(env, cfg.session_id)) == 4, 10, 0.05)
            await asyncio.to_thread(wait_for, lambda: last_queue(events) == [], 10, 0.05)

            takes = [e["items"] for e in events[mark:] if e.get("type") == "input_queue"]
            assert takes == [
                [{"kind": "peer", "ref": "m581"}, {"kind": "user", "ref": "u9"}],
                [{"kind": "user", "ref": "u9"}],
                [],
            ]
            got = acp_inbox(env, cfg.session_id)
            assert "check CI" in got[1] and "review MR 4" in got[2], got
            assert got[3] == "do you understand the task?", got
        finally:
            await drv.stop()

    asyncio.run(run())


def test_w1_claude_driver_never_reports_a_queue(sdk):
    """W1: a driver that passes input into the running turn (Claude) never sends input_queue, and its subscribe reply
    carries no queue: a send and a peer message during a held turn are not reported as waiting."""
    r = start_runner(sdk, None, pre=("--driver", "claude"))
    try:
        c = RunnerConn(runner_sock(sdk, r.sid))
        ok(c.request({"op": "subscribe"}))
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u1", "text": "busy [hold]"}))
        ok(runner_request(sdk, r.sid, {"op": "send", "id": "u2", "text": "second"}))
        ok(runner_request(sdk, r.sid, {"op": "peer", "text": "check CI",
                                       "meta": {"from": "lead", "kind": "ask", "id": "m580"}}))
        assert wait_for(lambda: len(inbox(sdk, r.sid)) >= 3, 10, 0.1), inbox(sdk, r.sid)
        assert c.wait_line(lambda line: line.get("type") == "input_queue", timeout=1.0) is None
        assert not [line for line in c.lines if line.get("type") == "input_queue"], c.lines
        assert queue_items(ok(runner_request(sdk, r.sid, {"op": "subscribe"}))) is None
        c.close()
    finally:
        r.stop()


# ---- W1: the runner passes the queue on and its subscribe reply carries the latest


def test_w1_runner_passes_queue_on_and_subscribe_reply_carries_latest(agy):
    """W1: the runner passes each input_queue event to its subscribers, and a new subscriber's reply carries the
    latest queue: a user send, a peer message and a send with no sender (an alert, ref null), in the order sent;
    after the held turn is released, the reply carries no waiting input."""
    r = start_runner(agy, None, pre=("--driver", "antigravity"))
    try:
        ok(runner_request(agy, r.sid, {"op": "send", "id": "u1", "text": "busy [hold]"}))
        c = RunnerConn(runner_sock(agy, r.sid))
        ok(c.request({"op": "subscribe"}))
        ok(runner_request(agy, r.sid, {"op": "send", "id": "u2", "text": "second"}))
        ok(runner_request(agy, r.sid, {"op": "peer", "text": "check CI",
                                       "meta": {"from": "lead", "kind": "ask", "id": "m580"}}))
        ok(runner_request(agy, r.sid, {"op": "peer", "text": "lead stopped.", "meta": {"kind": "session"}}))
        ok(runner_request(agy, r.sid, {"op": "send", "id": "u3", "text": "third"}))

        want = [("user", "u2"), ("peer", "m580"), ("alert", None), ("user", "u3")]
        line = c.wait_line(lambda ln: ln.get("type") == "input_queue"
                           and pairs(ln["items"]) == want, timeout=10.0)
        assert line is not None, "the subscriber got no input_queue line with the final queue"

        reply = ok(runner_request(agy, r.sid, {"op": "subscribe"}))
        assert pairs(queue_items(reply)) == want, reply

        acp_op(agy, acp_sid_of(agy, r.sid), {"op": "release"})
        wait_for(lambda: len(acp_inbox(agy, r.sid)) == 5, 10, 0.1)
        wait_for(lambda: queue_items(runner_request(agy, r.sid, {"op": "subscribe"})) is None, 10, 0.1)
        assert queue_items(ok(runner_request(agy, r.sid, {"op": "subscribe"}))) is None
        c.close()
    finally:
        r.stop()


# ---- W2: serve exposes the queue with the session's data


def send_items(obj):
    """The user's send queue items in a GET /sessions/{n}/queue body: the first list of dicts that carry an id and a
    state, under any key. Empty when none is there."""
    if isinstance(obj, dict):
        for v in obj.values():
            found = send_items(v)
            if found:
                return found
    elif isinstance(obj, list):
        if obj and all(isinstance(i, dict) and "id" in i and "state" in i for i in obj):
            return obj
        for v in obj:
            found = send_items(v)
            if found:
                return found
    return []


def waiting_behind(body, send_id):
    """The waiting_behind of one send item as (kind, ref) pairs, [] when it is next, None when the item has no
    waiting_behind at all (the documented shape for every item that is not a sent item held by the driver)."""
    item = next((i for i in send_items(body) if i.get("id") == send_id), {})
    if "waiting_behind" not in item:
        return None
    return [(i["kind"], i["ref"]) for i in item["waiting_behind"]]


def test_w2_serve_exposes_the_agy_queue_with_the_session(agy):
    """W2: GET /sessions/{n}/queue gives each sent item the driver still holds its waiting_behind. With one held turn
    and sends "two" and "three", two has [] (it is next) and three has [("user", id of two)]. Once the held turn ends
    and both are taken in, neither item has waiting_behind."""
    start(agy)
    r = cli(agy, "new", "qb1", "--driver", "antigravity", timeout=60)
    assert r.returncode == 0, r.stderr
    s = agy.wait_session("qb1", {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    sid = s["session_id"]

    status, body = post(agy, "/api/sessions/qb1/send", {"text": "busy [hold]"})
    assert status == 200, body
    agy.wait_session("qb1", {"status": "busy"}, timeout=20)
    status, two = post(agy, "/api/sessions/qb1/send", {"text": "two"})
    assert status == 200, two
    status, three = post(agy, "/api/sessions/qb1/send", {"text": "three"})
    assert status == 200, three

    def queue():
        return agy.get_json("/api/sessions/qb1/queue")

    assert wait_for(lambda: waiting_behind(queue(), two["id"]) == [], 15, 0.1), queue()
    assert wait_for(lambda: waiting_behind(queue(), three["id"]) == [("user", two["id"])], 15, 0.1), queue()

    acp_op(agy, acp_sid_of(agy, sid), {"op": "release"})
    assert wait_for(lambda: len(acp_inbox(agy, sid)) == 3, 15, 0.1), acp_inbox(agy, sid)
    assert wait_for(lambda: waiting_behind(queue(), two["id"]) is None, 15, 0.1), queue()
    assert waiting_behind(queue(), three["id"]) is None, queue()


# ---- W2 for Claude: nothing waits


def test_w2_serve_shows_nothing_waiting_for_a_claude_session(sdk):
    """W2 with W1: a Claude session never reports a queue, so serve lists no input queue for it, even while its
    turn is held and a second message is sent."""
    start(sdk)
    n, _ = new_idle(sdk)
    status, body = post(sdk, f"/api/sessions/{n}/send", {"text": "busy [hold]"})
    assert status == 200, body
    status, body = post(sdk, f"/api/sessions/{n}/send", {"text": "second"})
    assert status == 200, body
    sid = sdk.wait_session(n, {"status": "busy"}, timeout=20)["session_id"]
    assert wait_for(lambda: len(inbox(sdk, sid)) >= 2, 10, 0.1), inbox(sdk, sid)
    assert queue_items(sdk.get_json(f"/api/sessions/{n}/queue")) is None
