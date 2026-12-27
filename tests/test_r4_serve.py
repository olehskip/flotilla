"""specs/flotilla-round4.md: flotilla serve with SDK sessions. A real flotilla serve starts real runners, which run
the fake SDK claude of sdk_fake.py (see sdk_fixtures for the choice of fake)."""

import base64
import http.client
import json
import os
import signal
import threading
import time
import uuid
from pathlib import Path

from board_fixtures import user_prompt
from conftest import needs_screen, wait_for
from ctl_fixtures import assistant, events_of, lines, post, strip_ts
from night_helpers import seed_events
from sdk_fixtures import (
    call_tool,
    cli,
    controls,
    emit,
    fake_alive,
    fake_argv,
    fake_op,
    fake_pid,
    fdir,
    inbox,
    rate_limit_event,
    result_files,
    runner_sock,
    screen_sid,
    sdk,  # noqa: F401
    sdk_new,
    start,
    starts,
    tool_text,
    wait_inbox,
    wait_runner,
)

pytestmark = needs_screen

LONG = 90


def value(argv, flag):
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def queue(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/queue")


def wait_queue(flotilla, n, predicate, timeout=10.0):
    last = []

    def ok():
        nonlocal last
        last = queue(flotilla, n)
        return predicate(last)
    wait_for(ok, timeout, 0.2)
    return last


def session(flotilla, n):
    return flotilla.board()["sessions"].get(n)


def items_of(body):
    return body.get("items", body) if isinstance(body, dict) else body


def stable_id(flotilla, n):
    ids = [e.get("id") for e in events_of(flotilla, "session_new") if e.get("name") == n]
    assert ids and ids[-1], ids
    return ids[-1]


def runner_pid(flotilla, sid):
    """The runner is the parent of the fake claude it started."""
    pid = fake_pid(flotilla, sid)
    stat = Path(f"/proc/{pid}/stat").read_text()
    return int(stat.rsplit(")", 1)[1].split()[1])


def old_screen_session(flotilla):
    """A historical screen session an older flotilla logged (session_new without kind)."""
    n = flotilla.name()
    folder = flotilla.base / "proj" / n
    folder.mkdir(parents=True)
    seed_events(flotilla, [{"ts": "2026-11-01T10:00:00.000Z", "type": "session_new", "name": n, "agent": "claude",
                            "screen": f"claude-{n}", "dir": str(folder), "session_id": None, "id": f"old-{n}",
                            "role": "worker", "repo": None, "branch": None}])
    return n


# ---- D9: new sessions are SDK sessions

def test_new_starts_an_sdk_session_by_default(sdk):
    """D9, D1, D3: flotilla new runs a detached runner; Claude is started through the SDK
    (stream-json) with the session's id, bypassPermissions and the prompt file appended."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert sid in sdk.live_runners()
    argv = fake_argv(sdk, sid)
    assert value(argv, "--input-format") == "stream-json"
    assert value(argv, "--permission-mode") == "bypassPermissions"
    assert value(argv, "--session-id") == sid
    assert n in (value(argv, "--append-system-prompt") or ""), "the contract with the session's name is not appended"
    assert session(sdk, n)["session_id"] == sid


# ---- D8: board fields

def test_board_kind_sdk_and_screen(sdk):
    """D8: board sessions get kind "sdk" for SDK sessions and "screen" (stopped) for historical screen sessions."""
    b = old_screen_session(sdk)
    start(sdk)
    a, _ = sdk_new(sdk)
    s = sdk.wait_board(lambda bd: bd["sessions"].get(a, {}).get("kind") == "sdk"
                       and bd["sessions"].get(b, {}).get("kind") == "screen", timeout=10)
    assert (s["sessions"][a].get("kind"), s["sessions"][b].get("kind")) == ("sdk", "screen")
    assert s["sessions"][b].get("running") is False


def test_status_busy_comes_from_the_runner_stream(sdk):
    """D8: an SDK session is busy from a query until its ResultMessage, from the runner's stream (Claude's registry
    says idle all along here), then idle."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert post(sdk, f"/api/sessions/{n}/send", {"text": "long task [hold]"})[0] == 200
    assert sdk.wait_session(n, {"status": "busy"}, timeout=10)["status"] == "busy"
    fake_op(sdk, sid, {"op": "release"})
    assert sdk.wait_session(n, {"status": "idle"}, timeout=10)["status"] == "idle"


def test_context_comes_from_get_context_usage(sdk):
    """D8: with the runner up, context comes from get_context_usage (the fake reports 43210 of 200000)."""
    start(sdk)
    n, sid = sdk_new(sdk)
    want = {"used": 43210, "window": 200000, "pct": 21.6}
    s = sdk.wait_board(lambda b: (b["sessions"].get(n, {}).get("context") or {}) == want, timeout=10)
    assert s["sessions"][n].get("context") == want


# ---- D2: sends

def test_send_goes_through_the_runner(sdk):
    """D2: a queue item of an SDK session is delivered with send and is sent once the runner accepted it; nothing is
    typed (Claude reads the text once, as one user message)."""
    start(sdk)
    n, sid = sdk_new(sdk)
    text = "please summarise\nthe last two commits"
    status, body = post(sdk, f"/api/sessions/{n}/send", {"text": text})
    assert status == 200, body
    items = wait_queue(sdk, n, lambda q: q and q[-1]["state"] == "sent")
    assert (items[-1]["text"], items[-1]["state"], items[-1]["reason"]) == (text, "sent", None)
    time.sleep(3)
    assert inbox(sdk, sid) == [text]
    assert [e["state"] for e in events_of(sdk, "user_send_state")] == ["sent"]


def test_send_to_unreachable_runner_stays_queued(sdk):
    """D2: while the runner is not reachable (its socket gone and the process stopped), the item stays queued with
    reason "runner not reachable"; once it is back, the item is sent."""
    start(sdk)
    n, sid = sdk_new(sdk)
    sock = runner_sock(sdk, sid)
    away = sock.with_name(sock.name + ".away")
    rpid = runner_pid(sdk, sid)
    os.rename(sock, away)
    os.kill(rpid, signal.SIGSTOP)
    try:
        assert post(sdk, f"/api/sessions/{n}/send", {"text": "are you there"})[0] == 200
        items = wait_queue(sdk, n, lambda q: q and q[-1].get("reason") == "runner not reachable", timeout=15)
        assert (items[-1]["state"], items[-1]["reason"]) == ("queued", "runner not reachable")
        assert inbox(sdk, sid) == []
    finally:
        os.rename(away, sock)
        os.kill(rpid, signal.SIGCONT)
    items = wait_queue(sdk, n, lambda q: q and q[-1]["state"] == "sent", timeout=15)
    assert items[-1]["state"] == "sent"
    assert wait_inbox(sdk, sid, 1) == ["are you there"]


# ---- D3: peer messages and alerts

def edge(flotilla, a, b):
    r = cli(flotilla, "graph", "add", a, b)
    assert r.returncode == 0, r.stderr


def test_peer_message_is_queried_as_peer_block_and_delivered(sdk):
    """D3, D4: tell from one SDK session to another reaches the recipient as <flotilla-peer from kind id>text
    </flotilla-peer>, the message is delivered once queried, and summary alerts reach both sessions."""
    start(sdk)
    a, sid_a = sdk_new(sdk)
    b, sid_b = sdk_new(sdk)
    edge(sdk, a, b)
    # the edge raises a graph alert to b (round 3 M12); let it reach b first, so the order of b's inbox is fixed
    graph_alert = wait_inbox(sdk, sid_b, 1)
    assert [m.startswith('<flotilla-alert kind="graph">') for m in graph_alert] == [True], graph_alert
    is_error, text = tool_text(call_tool(sdk, sid_a, "tell", {"to": b, "text": "build is green", "require_ack": True}))
    assert is_error is False, text
    mid = json.loads(text)["id"]
    want = f'<flotilla-peer from="{a}" kind="info" id="{mid}" reply_required="true">build is green</flotilla-peer>'
    assert wait_inbox(sdk, sid_b, 2)[1:] == [want]

    def delivered():
        got = [m for m in items_of(sdk.get_json("/api/messages")) if m.get("id") == mid]
        return got and got[0].get("delivered_ts")
    assert wait_for(delivered, 10, 0.3), "the message was not marked delivered"

    # Wait for both initial graph alerts before changing the summary.
    wait_inbox(sdk, sid_a, 1)
    wait_inbox(sdk, sid_b, 2)
    assert post(sdk, f"/api/sessions/{b}/summary", {"text": "builds the parser"})[0] == 200
    own = ('<flotilla-alert kind="summary">Your summary changed. You are now responsible for: builds the parser'
           '</flotilla-alert>')
    peer = f'<flotilla-alert kind="summary">{b}\'s summary changed: builds the parser</flotilla-alert>'
    assert wait_for(lambda: own in inbox(sdk, sid_b), 15, 0.2), inbox(sdk, sid_b)
    assert wait_for(lambda: peer in inbox(sdk, sid_a), 15, 0.2), inbox(sdk, sid_a)


# ---- D4: board tools answered by flotilla serve


def test_manager_board_tool(sdk):
    """D4: the manager's board tool returns the board with its sessions."""
    start(sdk)
    m, sid = sdk_new(sdk, "--role", "manager")
    edge(sdk, m, "*")  # a manager manages the sessions it pairs with; `*` pairs it with every session
    w, _ = sdk_new(sdk)
    is_error, text = tool_text(call_tool(sdk, sid, "board"))
    assert is_error is False, text
    assert {m, w} <= set(json.loads(text)["sessions"])


def test_ask_user_and_answer_reach_the_session_through_the_runner(sdk):
    """D4, round 3 M14: whoami identifies the caller; ask_user returns an id at once and logs user_question; the answer is queued to the session
    as a user send and reaches Claude through the runner."""
    start(sdk)
    n, sid = sdk_new(sdk)
    is_error, text = tool_text(call_tool(sdk, sid, "whoami"))
    assert is_error is False, text
    assert json.loads(text)["name"] == n
    is_error, text = tool_text(call_tool(sdk, sid, "ask_user", {"question": "ship it?\nor wait", "options": ["yes", "no"]}))
    assert is_error is False, text
    qid = json.loads(text)["id"]
    qs = [e for e in events_of(sdk, "user_question") if e.get("id") == qid]
    assert len(qs) == 1 and qs[0]["question"] == "ship it?\nor wait" and qs[0]["options"] == ["yes", "no"], qs
    status, body = post(sdk, f"/api/user-questions/{qid}/answer", {"answer": "yes"})
    assert status == 200, body
    assert wait_inbox(sdk, sid, 1) == [f'Answer to your question {qid} ("ship it?"): yes']


# ---- D5: reload is restart


def test_reload_keeps_instructions_after_graph_change(sdk):
    """D5, D6: an SDK session keeps identical instructions after graph changes and reload."""
    start(sdk)
    n, sid = sdk_new(sdk)
    peer = sdk.name()
    original = value(fake_argv(sdk, sid), "--append-system-prompt")
    assert original and peer not in original
    edge(sdk, n, peer)
    status, body = post(sdk, f"/api/sessions/{n}/reload", timeout=LONG)
    assert status == 200, body
    assert wait_for(lambda: starts(sdk, sid) == ["new", "resume"], 20, 0.2), starts(sdk, sid)
    argv = fake_argv(sdk, sid)
    assert value(argv, "--resume") == sid
    assert value(argv, "--append-system-prompt") == original
    assert wait_runner(sdk, sid)


# ---- D6: stop and resume

def test_stop_then_resume(sdk):
    """D6 / D3: stop sends stop (Claude and runner end); flotilla resume <name> starts a detached runner with resume."""
    start(sdk)
    n, sid = sdk_new(sdk)
    status, body = post(sdk, f"/api/sessions/{n}/stop", timeout=LONG)
    assert status == 200, body
    assert wait_for(lambda: not fake_alive(sdk, sid), 15, 0.2), "claude still runs after stop"
    assert wait_for(lambda: sid not in sdk.live_runners(), 15, 0.2), "the runner did not end"
    assert sdk.wait_session(n, {"running": False}, timeout=10)["running"] is False
    r = cli(sdk, "resume", n, timeout=LONG)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert r.stdout.strip() == f"resumed {n}", r.stdout
    assert wait_for(lambda: starts(sdk, sid) == ["new", "resume"], 20, 0.2), starts(sdk, sid)
    assert value(fake_argv(sdk, sid), "--resume") == sid
    assert sid in sdk.live_runners()
    assert wait_runner(sdk, sid)
    assert sdk.wait_session(n, {"running": True, "kind": "sdk"}, timeout=10)["running"] is True


# ---- D7: subagents

def write_subagent(flotilla, sid, aid, records):
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def now_iso(offset=0.0):
    t = time.time() + offset
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"


def subagent_records(sid):
    return [user_prompt(now_iso(-5), "review the parser", sid),
            assistant(now_iso(-4), "sa1", [{"type": "text", "text": "parser looks fine"}])]


def test_subagent_chat(sdk):
    """D7: list and read a subagent, forward a message and stop its task."""
    start(sdk)
    n, sid = sdk_new(sdk)
    write_subagent(sdk, sid, "ab12cd", subagent_records(sid))

    got = wait_for(lambda: [s for s in items_of(sdk.get_json(f"/api/sessions/{n}/subagents"))
                            if s.get("id") == "ab12cd"], 10, 0.3)
    assert got, sdk.get_json(f"/api/sessions/{n}/subagents")

    def texts():
        status, _, body = sdk.http(f"/api/sessions/{n}/subagents/ab12cd/chat")
        if status != 200:
            return []
        return [i.get("text") for i in items_of(json.loads(body))]
    got = wait_for(lambda: "parser looks fine" in texts() and texts(), 10, 0.3)
    assert got and "review the parser" in got, got

    status, body = post(sdk, f"/api/sessions/{n}/subagents/ab12cd/send", {"text": "use the v2 API"})
    assert status == 200, body
    assert wait_inbox(sdk, sid, 1) == ['<flotilla-forward to="ab12cd">use the v2 API</flotilla-forward>']

    status, body = post(sdk, f"/api/sessions/{n}/subagents/ab12cd/stop")
    assert status == 200, body
    assert wait_for(lambda: [c.get("task_id") for c in controls(sdk, sid, "stop_task")] == ["ab12cd"], 10, 0.2)


# ---- D13: Remote Control mode

# ---- D14: /live

class Live:
    """A reader of GET /api/sessions/<n>/live: keeps every line it reads."""

    def __init__(self, flotilla, n):
        self.conn = http.client.HTTPConnection("127.0.0.1", flotilla.port, timeout=40)
        auth = base64.b64encode(b"flotilla:pw").decode()
        self.conn.request("GET", f"/api/sessions/{n}/live", headers={"Authorization": f"Basic {auth}"})
        self.resp = self.conn.getresponse()
        self.lines: list[str] = []
        if self.resp.status == 200:
            threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while True:
                fp = self.resp.fp
                if fp is None:
                    return
                raw = fp.readline()
                if not raw:
                    return
                self.lines.append(raw.decode(errors="replace").rstrip("\r\n"))
        except (OSError, ValueError):
            return

    def data(self) -> list:
        out = []
        for line in list(self.lines):
            if line.startswith("data:"):
                try:
                    out.append(json.loads(line[5:].strip()))
                except ValueError:
                    out.append(line[5:].strip())
        return out

    def close(self):
        self.conn.close()


def test_live_streams_deltas(sdk):
    """D14: GET /api/sessions/<n>/live is a text/event-stream of the session's text and thinking deltas."""
    start(sdk)
    n, sid = sdk_new(sdk)
    live = Live(sdk, n)
    try:
        assert live.resp.status == 200
        assert live.resp.getheader("Content-Type", "").startswith("text/event-stream")
        time.sleep(1)
        assert post(sdk, f"/api/sessions/{n}/send", {"text": "explain [hold]"})[0] == 200

        def deltas():
            return [(d.get("block"), d.get("text")) for d in live.data()
                    if isinstance(d, dict) and d.get("type") == "delta"]
        want = [("thinking", "pondering "), ("thinking", "it"), ("text", "ack: "), ("text", "explain [hold]")]
        assert wait_for(lambda: deltas() == want, 10, 0.2), (deltas(), live.lines[-10:])
    finally:
        live.close()


def test_live_sends_keep_alive_comments(sdk):
    """D14: the stream sends a keep-alive comment at least every 15 s."""
    start(sdk)
    n, _ = sdk_new(sdk)
    live = Live(sdk, n)
    try:
        assert live.resp.status == 200
        assert wait_for(lambda: any(line.startswith(":") for line in live.lines), 5, 0.05), live.lines
    finally:
        live.close()


def test_live_is_404_for_screen_sessions(sdk):
    """D14 / D8: only SDK sessions have /live; a historical screen session gives 404 while an SDK session's stream opens."""
    n = old_screen_session(sdk)
    start(sdk)
    assert sdk.wait_session(n, {"running": False, "kind": "screen"}, timeout=10)["kind"] == "screen"
    m, _ = sdk_new(sdk)
    live = Live(sdk, m)
    try:
        assert live.resp.status == 200
    finally:
        live.close()
    status, _, _ = sdk.http(f"/api/sessions/{n}/live")
    assert status == 404


# ---- D15: usage left

RESETS_5H = int(time.time()) + 7200
RESETS_7D = int(time.time()) + 7 * 86400


def windows(five, seven=None, status5="allowed", status7="allowed", resets5=RESETS_5H, resets7=RESETS_7D):
    w = {"five_hour": {"status": status5, "utilization": five, "resetsAt": resets5}}
    if seven is not None:
        w["seven_day"] = {"status": status7, "utilization": seven, "resetsAt": resets7}
    return {"status": status5, "rateLimitType": "five_hour", "utilization": None, "resetsAt": resets5,
            "unifiedWindows": w}


def frac(u):
    """utilization as a 0-1 share, whether the API gives a share or percent (the spec does not fix the unit)."""
    return u / 100 if u is not None and u > 1 else u


def limits(flotilla):
    return {item["type"]: item for item in flotilla.get_json("/api/usage-left").get("limits", [])}


def test_usage_left_from_unified_windows(sdk):
    """D15: rate-limit events of an SDK session (windows in raw.unifiedWindows) give /api/usage-left limits per
    window: type, utilization, status, resets_at, updated and source_session."""
    start(sdk)
    n, sid = sdk_new(sdk)
    emit(sdk, sid, rate_limit_event(sid, windows(0.52, 0.73, status7="allowed_warning")))
    got = wait_for(lambda: len(limits(sdk)) >= 2 and limits(sdk), 10, 0.3)
    assert got, sdk.get_json("/api/usage-left")
    five, seven = got["five_hour"], got["seven_day"]
    assert (frac(five["utilization"]), five["status"], five["source_session"]) == (0.52, "allowed", n)
    assert (frac(seven["utilization"]), seven["status"], seven["source_session"]) == (0.73, "allowed_warning", n)
    assert five["resets_at"] and seven["resets_at"] and five["resets_at"] != seven["resets_at"]
    assert isinstance(five["updated"], str) and five["updated"]


def test_rate_limit_logged_on_status_change_or_one_point(sdk):
    """D15: serve logs rate_limit when the status changes or the utilization moves by 1 point or more; history holds
    the logged points."""
    start(sdk)
    n, sid = sdk_new(sdk)

    def logged():
        return [(frac(e.get("utilization")), e.get("status")) for e in events_of(sdk, "rate_limit")
                if e.get("rate_limit_type") == "five_hour"]
    steps = [(0.52, "allowed", 1), (0.525, "allowed", 1), (0.54, "allowed", 2), (0.54, "allowed_warning", 3)]
    for u, st, count in steps:
        emit(sdk, sid, rate_limit_event(sid, windows(u, status5=st)))
        assert wait_for(lambda: len(logged()) == count, 5, 0.03), (u, st, logged())
        time.sleep(0.3)
        assert len(logged()) == count, (u, st, logged(), events_of(sdk, "rate_limit"))
    assert logged() == [(0.52, "allowed"), (0.54, "allowed"), (0.54, "allowed_warning")]
    assert len(sdk.get_json("/api/usage-left")["history"]) == 3


def test_transcript_rejection_is_last_rejection(sdk):
    """D15: a rejection recorded in a transcript (apiErrorParams.rate_limit_info, status rejected) is logged and
    shown as last_rejection."""
    start(sdk)
    n, _ = sdk_new(sdk)
    rec = {"type": "assistant", "timestamp": now_iso(), "isApiErrorMessage": True,
           "apiErrorParams": {"rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour",
                                                  "resetsAt": RESETS_5H}},
           "message": {"id": "err1", "type": "message", "role": "assistant", "model": "<synthetic>",
                       "content": [{"type": "text", "text": "Claude usage limit reached"}],
                       "usage": {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
                                 "cache_read_input_tokens": 0}}}
    sdk.fake_append(f"flotilla_{n}", [rec])
    got = wait_for(lambda: sdk.get_json("/api/usage-left").get("last_rejection"), 10, 0.3)
    assert got, sdk.get_json("/api/usage-left")
    assert "five_hour" in json.dumps(got) and n in json.dumps(got)


# ---- round 3 O5: usage alerts from D15

def usage_alerts(flotilla):
    return [e for e in events_of(flotilla, "user_alert") if e.get("kind") == "usage"]


def test_usage_alerts_once_per_threshold_per_window(sdk):
    """O5 (with D15): the 5-hour limit's remaining share crossing below 25, 10, 5, 1 and reaching 0 gives one usage
    alert each; the same threshold again in the same window gives none; a new window (new resets_at) starts over.
    The seven-day window does not alert."""
    start(sdk)
    n, sid = sdk_new(sdk)
    steps = [(0.70, 0), (0.76, 1), (0.80, 1), (0.91, 2), (0.96, 3), (0.995, 4), (1.0, 5), (0.76, 5), (0.99, 5)]
    for u, want in steps:
        st = "rejected" if u >= 1.0 else "allowed"
        emit(sdk, sid, rate_limit_event(sid, windows(u, 0.999, status5=st)))
        assert wait_for(lambda: len(usage_alerts(sdk)) >= want, 8, 0.03) or want == 0
        time.sleep(0.3)
        assert len(usage_alerts(sdk)) == want, (u, [strip_ts(e) for e in usage_alerts(sdk)])
    emit(sdk, sid, rate_limit_event(sid, windows(0.76, resets5=RESETS_5H + 18000)))
    assert wait_for(lambda: len(usage_alerts(sdk)) == 6, 8, 0.3), [strip_ts(e) for e in usage_alerts(sdk)]


# ---- D16: answering questions from the board

QUESTIONS = [{"question": "Which database?", "header": "DB", "multiSelect": False,
              "options": [{"label": "Postgres", "description": "relational"},
                          {"label": "Mongo", "description": "documents"}]}]


def test_answer_route_round_trip(sdk):
    """D16: Claude's AskUserQuestion in an SDK session waits; POST /api/sessions/<n>/questions/<id>/answer
    {"answers"} sends the answers back and the tool is allowed with them as its updated input."""
    start(sdk)
    n, sid = sdk_new(sdk)
    fake_op(sdk, sid, {"op": "ask", "tool_use_id": "toolu_q1", "questions": QUESTIONS}, wait=False)
    answers = {"Which database?": "Postgres"}
    got = {}

    def answered():
        status, body = post(sdk, f"/api/sessions/{n}/questions/toolu_q1/answer", {"answers": answers})
        got["last"] = (status, body)
        return status == 200
    assert wait_for(answered, 10, 0.5), got.get("last")
    res = wait_for(lambda: result_files(sdk, sid), 10, 0.1)
    assert res, "the question was not answered"
    body = json.loads(res[0].read_text())["response"]
    assert body["behavior"] == "allow"
    assert body["updatedInput"] == {"questions": QUESTIONS, "answers": answers}

