"""specs/subagent-direct.md: the user writes to a running subagent directly, through the runner's PostToolUse and
SubagentStop hooks; a finished subagent, or a held text no hook delivered, still goes through the main agent as a
<flotilla-forward> block.

The runner runs on the real claude-agent-sdk against the fake claude of sdk_fake.py, which streams the subagent task
messages (task_started, task_updated, task_notification) and runs the hook callbacks the SDK registered, as the CLI
does. The runner tests use a runner on its own; the serve tests start flotilla serve and its runner."""

import json
import os
import re
import socket
import threading
import time
import uuid

import pytest
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import events_of, post, start
from sdk_fixtures import (
    RunnerConn,
    emit,
    fake_op,
    inbox,
    post_tool_use,
    rate_limit_event,
    runner_request,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
    start_runner,
    subagent_stop,
    task_message,
    wait_inbox,
)
from test_r4_serve import Live, subagent_records, write_subagent

pytestmark = needs_screen

FRAME = "Message from the user, sent to you from the flotilla board while you work: "
FORWARD = re.compile(r'<flotilla-forward to="([^"]+)">(.*?)</flotilla-forward>', re.S)
A = "a1b2c3d4e5f60718"
B = "b9c8d7e6f5a40312"


def framed(text):
    return FRAME + text


def post_tool_context(text):
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def subscribe(flotilla, sid):
    c = RunnerConn(runner_sock(flotilla, sid))
    reply = c.request({"op": "subscribe"})
    assert reply.get("ok") is True, reply
    return c


def fence(flotilla, sid, conn):
    """Wait until the runner has handled every message Claude streamed before now: a rate-limit event streamed after
    them comes back on the subscribe stream only once the runner reached it."""
    resets = 1795000000 + uuid.uuid4().int % 100000
    info = {"status": "allowed", "rateLimitType": "five_hour", "utilization": 0.1, "resetsAt": resets}
    emit(flotilla, sid, rate_limit_event(sid, info))
    line = conn.wait_line(lambda l: l.get("type") == "rate_limit" and l.get("resets_at") == resets, 10)
    assert line, "the runner did not stream the fence rate limit"


def start_task(flotilla, sid, conn, task_id):
    task_message(flotilla, sid, "task_started", task_id)
    fence(flotilla, sid, conn)


def end_task(flotilla, sid, conn, task_id, how="notification", status="completed"):
    if how == "notification":
        task_message(flotilla, sid, "task_notification", task_id, status)
    else:
        task_message(flotilla, sid, "task_updated", task_id, status)
    fence(flotilla, sid, conn)


def subagent_send(flotilla, sid, send_id, agent_id, text):
    reply = runner_request(flotilla, sid, {"op": "subagent_send", "id": send_id, "agent_id": agent_id, "text": text})
    assert reply.get("type") == "reply" and reply.get("ok") is True, reply
    return reply


def is_delivered(line):
    return line.get("type") == "subagent_delivered"


def delivered_ids(conn, count, timeout=10.0):
    """The send ids of the subagent_delivered events on the subscribe stream, until `count` ids came."""
    ids = []
    end = time.monotonic() + timeout
    while len(ids) < count and time.monotonic() < end:
        line = conn.wait_line(is_delivered, max(0.1, end - time.monotonic()))
        if line is None:
            break
        ids.extend(line["ids"])
    return ids


def forwards(flotilla, sid):
    """The (agent id, text) of every <flotilla-forward> block the main agent got, in order."""
    out = []
    for m in inbox(flotilla, sid):
        out.extend(FORWARD.findall(m if isinstance(m, str) else ""))
    return out


def only_output(result):
    """The hook's output: the callbacks the runner registered for the event ran, and exactly one gave an output."""
    assert result["callbacks"], f"the runner registered no callback for this hook event: {result}"
    given = [o for o in result["outputs"] if o]
    assert len(given) == 1, result
    return given[0]


def no_output(result):
    assert result["callbacks"], f"the runner registered no callback for this hook event: {result}"
    assert result["outputs"] == [{}] * len(result["callbacks"]), result


@pytest.fixture
def runner(sdk):
    """A runner on its own, and a subscription to its stream."""
    r = start_runner(sdk)
    c = subscribe(sdk, r.sid)
    yield r, c
    c.close()
    r.stop()


# ---- the runner

def test_send_to_running_subagent_is_held_and_replies_via_hook(sdk, runner):
    """D1: subagent_send {id, agent_id, text} for a subagent whose task started replies {ok: true, via: "hook"}, and
    nothing reaches the main agent."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    reply = subagent_send(sdk, r.sid, "s1", A, "check X")
    assert reply["via"] == "hook"
    quiet()
    assert inbox(sdk, r.sid) == []


def test_subagent_post_tool_use_delivers_framed_text(sdk, runner):
    """D2: the subagent's next PostToolUse returns additionalContext exactly the framed text, and the runner streams
    subagent_delivered with the send id."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    out = only_output(post_tool_use(sdk, r.sid, agent_id=A))
    assert out == post_tool_context(
        "Message from the user, sent to you from the flotilla board while you work: check X")
    assert delivered_ids(c, 1) == ["s1"]
    assert inbox(sdk, r.sid) == []


def test_post_tool_use_of_another_agent_or_the_main_agent_returns_nothing(sdk, runner):
    """D2: with a text held for A, the PostToolUse hook of another subagent and of the main agent return {}; A's own
    hook still delivers it."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    start_task(sdk, r.sid, c, B)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    no_output(post_tool_use(sdk, r.sid, agent_id=B))
    no_output(post_tool_use(sdk, r.sid, agent_id=None))
    assert c.wait_line(is_delivered, 1.0) is None
    assert only_output(post_tool_use(sdk, r.sid, agent_id=A)) == post_tool_context(framed("check X"))
    assert delivered_ids(c, 1) == ["s1"]


def test_delivered_text_is_not_delivered_again(sdk, runner):
    """D2: once a hook delivered the text, A's next PostToolUse returns {}."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    only_output(post_tool_use(sdk, r.sid, agent_id=A))
    no_output(post_tool_use(sdk, r.sid, agent_id=A))


def test_two_sends_delivered_by_one_hook_in_order(sdk, runner):
    """D3: two sends before A's next tool end come in that one hook, in order, as two framed lines joined by a blank
    line; both are reported delivered."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    subagent_send(sdk, r.sid, "s2", A, "then Y")
    out = only_output(post_tool_use(sdk, r.sid, agent_id=A))
    assert out == post_tool_context(framed("check X") + "\n\n" + framed("then Y"))
    assert delivered_ids(c, 2) == ["s1", "s2"]


def test_subagent_stop_blocks_with_held_text(sdk, runner):
    """D4: A's SubagentStop with stop_hook_active false returns {decision: block, reason: the framed text}, and the
    send is reported delivered."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    out = only_output(subagent_stop(sdk, r.sid, A, stop_hook_active=False))
    assert out == {"decision": "block", "reason": framed("check X")}
    assert delivered_ids(c, 1) == ["s1"]


def test_subagent_stop_without_held_text_returns_nothing(sdk, runner):
    """D4: A's SubagentStop with nothing held for A returns {} (the subagent finishes)."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    no_output(subagent_stop(sdk, r.sid, A, stop_hook_active=False))


def test_subagent_stop_active_returns_nothing_and_keeps_text(sdk, runner):
    """D4, D5: with stop_hook_active true the SubagentStop hook returns {} and the text stays held; when A's task
    then ends, it is forwarded through the main agent."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    no_output(subagent_stop(sdk, r.sid, A, stop_hook_active=True))
    assert c.wait_line(is_delivered, 1.0) is None
    assert inbox(sdk, r.sid) == []
    end_task(sdk, r.sid, c, A, "notification", "completed")
    wait_inbox(sdk, r.sid, 1)
    assert forwards(sdk, r.sid) == [(A, "check X")]


def test_held_text_forwarded_when_task_notification_ends_it(sdk, runner):
    """D5: a held text no hook delivered is forwarded as <flotilla-forward to="A">text</flotilla-forward> when a
    task_notification ends A's task."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    quiet()
    assert inbox(sdk, r.sid) == []
    end_task(sdk, r.sid, c, A, "notification", "completed")
    assert wait_inbox(sdk, r.sid, 1) == [f'<flotilla-forward to="{A}">check X</flotilla-forward>']


def test_held_texts_forwarded_one_block_each_when_task_killed(sdk, runner):
    """D5: two held texts are forwarded one block per send, in order, when a terminal task_updated (killed) ends A's
    task."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    subagent_send(sdk, r.sid, "s2", A, "then Y")
    quiet()
    assert inbox(sdk, r.sid) == []
    end_task(sdk, r.sid, c, A, "updated", "killed")
    assert wait_for(lambda: len(forwards(sdk, r.sid)) >= 2, 10, 0.1), inbox(sdk, r.sid)
    assert forwards(sdk, r.sid) == [(A, "check X"), (A, "then Y")]


def test_held_text_forwarded_when_task_stopped(sdk, runner):
    """D5, D7: a task_notification with status stopped ends A's task and the held text is forwarded."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    quiet()
    assert inbox(sdk, r.sid) == []
    end_task(sdk, r.sid, c, A, "notification", "stopped")
    assert wait_for(lambda: forwards(sdk, r.sid), 10, 0.1), inbox(sdk, r.sid)
    assert forwards(sdk, r.sid) == [(A, "check X")]


def test_held_text_forwarded_on_restart(sdk, runner):
    """D5: a held text no hook delivered is forwarded through the main agent when the driver reconnects (restart)."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    quiet()
    assert inbox(sdk, r.sid) == []
    reply = runner_request(sdk, r.sid, {"op": "restart"}, timeout=30)
    assert reply.get("ok") is True, reply
    assert wait_for(lambda: forwards(sdk, r.sid), 15, 0.1), inbox(sdk, r.sid)
    assert forwards(sdk, r.sid) == [(A, "check X")]


def test_delivered_text_is_not_forwarded_when_task_ends(sdk, runner):
    """D5: a text a hook delivered is not forwarded when A's task ends."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    subagent_send(sdk, r.sid, "s1", A, "check X")
    only_output(post_tool_use(sdk, r.sid, agent_id=A))
    end_task(sdk, r.sid, c, A, "notification", "completed")
    quiet()
    assert inbox(sdk, r.sid) == []


def test_send_to_unseen_subagent_goes_through_main(sdk, runner):
    """D6, D7: a subagent the runner never saw start counts as finished: the send replies via "main" and is
    forwarded at once as a <flotilla-forward> block."""
    r, c = runner
    reply = subagent_send(sdk, r.sid, "s1", A, "one more")
    assert reply["via"] == "main"
    assert wait_inbox(sdk, r.sid, 1) == [f'<flotilla-forward to="{A}">one more</flotilla-forward>']


def test_send_to_finished_subagent_goes_through_main(sdk, runner):
    """D12 / D6 and D7: every terminal notification or update forwards later sends via main."""
    r, c = runner
    expected = []
    for index, (how, status) in enumerate([
        ("notification", "completed"), ("notification", "failed"),
        ("updated", "completed"), ("updated", "failed"), ("updated", "killed"),
    ]):
        agent_id = f"{index + 1:016x}"
        start_task(sdk, r.sid, c, agent_id)
        end_task(sdk, r.sid, c, agent_id, how, status)
        reply = subagent_send(sdk, r.sid, f"s{index + 1}", agent_id, "one more")
        assert reply["via"] == "main"
        expected.append(f'<flotilla-forward to="{agent_id}">one more</flotilla-forward>')
        assert wait_inbox(sdk, r.sid, len(expected)) == expected
        no_output(post_tool_use(sdk, r.sid, agent_id=agent_id))


def test_non_terminal_task_update_keeps_subagent_running(sdk, runner):
    """D7: a task_updated with a non-terminal status (running) does not end A's task: a send still goes via the
    hook."""
    r, c = runner
    start_task(sdk, r.sid, c, A)
    task_message(sdk, r.sid, "task_updated", A, "running")
    fence(sdk, r.sid, c)
    reply = subagent_send(sdk, r.sid, "s1", A, "check X")
    assert reply["via"] == "hook"


# ---- serve

def serve_session(sdk):
    """serve, an SDK session with transcripts for subagents A and B, and a subscription to its runner."""
    start(sdk)
    n, sid = sdk_new(sdk)
    write_subagent(sdk, sid, A, subagent_records(sid))
    write_subagent(sdk, sid, B, subagent_records(sid))
    assert wait_for(lambda: {A, B} <= {s.get("id") for s in sdk.get_json(f"/api/sessions/{n}/subagents")}, 10, 0.3)
    return n, sid, subscribe(sdk, sid)


def send_item(sdk, n, agent, send_id):
    for s in sdk.get_json(f"/api/sessions/{n}/subagents"):
        if s.get("id") == agent:
            for item in s.get("sends") or []:
                if item.get("id") == send_id:
                    return item
    return None


def send_event(sdk, send_id):
    got = [e for e in events_of(sdk, "subagent_send") if e.get("id") == send_id]
    assert len(got) == 1, events_of(sdk, "subagent_send")
    return got[0]


def send_states(sdk, send_id):
    return [e.get("state") for e in events_of(sdk, "subagent_send_state") if e.get("id") == send_id]


def test_serve_send_to_running_subagent_is_queued_via_hook(sdk):
    """D1: POST .../subagents/A/send while A runs logs subagent_send with via "hook", the send is queued, and the main
    agent gets nothing."""
    n, sid, c = serve_session(sdk)
    try:
        start_task(sdk, sid, c, A)
        status, body = post(sdk, f"/api/sessions/{n}/subagents/{A}/send", {"text": "check X"})
        assert status == 200, body
        ev = send_event(sdk, body["id"])
        assert (ev["agent"], ev["text"], ev.get("via")) == (A, "check X", "hook")
        quiet()
        assert send_item(sdk, n, A, body["id"])["state"] == "queued"
        assert send_states(sdk, body["id"]) == []
        assert inbox(sdk, sid) == []
    finally:
        c.close()


def test_serve_marks_hook_delivery_sent(sdk):
    """D2: when A's PostToolUse delivers the text, serve logs subagent_send_state sent for the send, which then has
    a sent_ts; it is never forwarded."""
    n, sid, c = serve_session(sdk)
    try:
        start_task(sdk, sid, c, A)
        status, body = post(sdk, f"/api/sessions/{n}/subagents/{A}/send", {"text": "check X"})
        assert status == 200, body
        sid_ = body["id"]
        assert only_output(post_tool_use(sdk, sid, agent_id=A)) == post_tool_context(framed("check X"))
        assert wait_for(lambda: send_states(sdk, sid_) == ["sent"], 10, 0.2), send_states(sdk, sid_)
        item = wait_for(lambda: (send_item(sdk, n, A, sid_) or {}).get("state") == "sent" and
                        send_item(sdk, n, A, sid_), 10, 0.2)
        assert item, send_item(sdk, n, A, sid_)
        assert item["sent_ts"] is not None and item["sent_ts"] >= item["ts"], item
        assert inbox(sdk, sid) == []
    finally:
        c.close()


def test_serve_held_text_forwarded_then_sent_when_task_ends(sdk):
    """D5: a queued hook send that no hook delivered when A's task ends is forwarded through the main agent; serve's
    send becomes forwarded, then sent when the SendMessage shows."""
    n, sid, c = serve_session(sdk)
    try:
        start_task(sdk, sid, c, A)
        status, body = post(sdk, f"/api/sessions/{n}/subagents/{A}/send", {"text": "check X"})
        assert status == 200, body
        end_task(sdk, sid, c, A, "notification", "completed")
        assert wait_inbox(sdk, sid, 1) == [f'<flotilla-forward to="{A}">check X</flotilla-forward>']
        assert wait_for(lambda: send_states(sdk, body["id"]) == ["forwarded", "sent"], 10, 0.2), \
            send_states(sdk, body["id"])
    finally:
        c.close()


def test_serve_send_to_finished_subagent_goes_via_main(sdk):
    """D6: POST .../subagents/B/send while B is finished forwards through the main agent at once; the send is logged
    with via "main" and starts forwarded."""
    n, sid, c = serve_session(sdk)
    try:
        start_task(sdk, sid, c, B)
        end_task(sdk, sid, c, B, "notification", "completed")
        status, body = post(sdk, f"/api/sessions/{n}/subagents/{B}/send", {"text": "one more"})
        assert status == 200, body
        assert body["state"] == "forwarded", body
        ev = send_event(sdk, body["id"])
        assert (ev["agent"], ev["text"], ev.get("via")) == (B, "one more", "main")
        assert wait_inbox(sdk, sid, 1) == [f'<flotilla-forward to="{B}">one more</flotilla-forward>']
    finally:
        c.close()


def test_serve_send_to_subagent_never_seen_starting_goes_via_main(sdk):
    """D7: a subagent known from its transcript whose task the runner never saw start counts as finished: via
    "main", forwarded at once."""
    n, sid, c = serve_session(sdk)
    try:
        status, body = post(sdk, f"/api/sessions/{n}/subagents/{A}/send", {"text": "one more"})
        assert status == 200, body
        assert send_event(sdk, body["id"]).get("via") == "main"
        assert wait_inbox(sdk, sid, 1) == [f'<flotilla-forward to="{A}">one more</flotilla-forward>']
    finally:
        c.close()


# ---- D12: the subagent list's state comes from the runner's running tasks

def write_meta(flotilla, sid, aid, finished):
    """Claude's agent-<id>.meta.json beside the subagent's transcript."""
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.meta.json"
    path.write_text(json.dumps({"agentType": "general-purpose", "description": "review the parser",
                                "finished": finished}))


def age(flotilla, sid, aid, seconds):
    """Set the subagent transcript's last write `seconds` ago."""
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.jsonl"
    t = time.time() - seconds
    os.utime(path, (t, t))


def list_state(sdk, n, agent):
    for s in sdk.get_json(f"/api/sessions/{n}/subagents"):
        if s.get("id") == agent:
            return s.get("state")
    return None


def test_runner_tasks_op_lists_exactly_the_running_ids(sdk, runner):
    """D12, D7: the runner op tasks replies {ok: true, running: [agent ids]}: the tasks seen start and not end."""
    r, c = runner
    reply = runner_request(sdk, r.sid, {"op": "tasks"})
    assert (reply.get("ok"), reply.get("running")) == (True, []), reply
    start_task(sdk, r.sid, c, A)
    start_task(sdk, r.sid, c, B)
    reply = runner_request(sdk, r.sid, {"op": "tasks"})
    assert (reply.get("ok"), sorted(reply.get("running") or [])) == (True, sorted([A, B])), reply
    end_task(sdk, r.sid, c, B, "updated", "killed")
    reply = runner_request(sdk, r.sid, {"op": "tasks"})
    assert (reply.get("ok"), reply.get("running")) == (True, [A]), reply
    end_task(sdk, r.sid, c, A, "notification", "completed")
    reply = runner_request(sdk, r.sid, {"op": "tasks"})
    assert (reply.get("ok"), reply.get("running")) == (True, []), reply


def test_list_shows_running_when_task_runs_though_meta_says_finished(sdk):
    """D12: a subagent whose task the runner saw start and not end is "running" in the list, though its meta file
    says finished and its transcript was last written long ago."""
    n, sid, c = serve_session(sdk)
    try:
        write_meta(sdk, sid, A, True)
        age(sdk, sid, A, 3600)
        start_task(sdk, sid, c, A)
        assert wait_for(lambda: list_state(sdk, n, A) == "running", 10, 0.3), list_state(sdk, n, A)
    finally:
        c.close()


def test_list_shows_finished_when_task_ended_though_written_just_now(sdk):
    """D12: a subagent whose task the runner saw end is "finished" in the list, though its meta file says not
    finished and its transcript was written just now."""
    n, sid, c = serve_session(sdk)
    try:
        write_meta(sdk, sid, A, False)
        start_task(sdk, sid, c, A)
        assert wait_for(lambda: list_state(sdk, n, A) == "running", 10, 0.3), list_state(sdk, n, A)
        end_task(sdk, sid, c, A, "notification", "completed")
        write_subagent(sdk, sid, A, subagent_records(sid))
        assert wait_for(lambda: list_state(sdk, n, A) == "finished", 10, 0.3), list_state(sdk, n, A)
    finally:
        c.close()


def test_list_shows_finished_for_subagent_never_seen_starting(sdk):
    """D12, D7: a subagent the runner never saw start is "finished" in the list, though its meta file says not
    finished and its transcript was written just now."""
    n, sid, c = serve_session(sdk)
    try:
        write_meta(sdk, sid, B, False)
        write_subagent(sdk, sid, B, subagent_records(sid))
        fence(sdk, sid, c)
        assert wait_for(lambda: list_state(sdk, n, B) == "finished", 10, 0.3), list_state(sdk, n, B)
    finally:
        c.close()


# ---- a runner started before the deploy (old code): its subscribe reply has no subagent keys

NEW_SUBSCRIBE_KEYS = ("subagent_delivered", "subagent_forwarded")


class OldRunnerProxy:
    """Stands at a runner's socket path in front of the real runner (moved aside) and speaks as a runner from before
    this change: the subscribe reply loses the subagent keys, and the op tasks is unknown."""

    def __init__(self, path, real):
        self.path, self.real = path, real
        self.subscribes = 0
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.bind(str(path))
        os.chmod(path, 0o600)
        self.s.listen(16)
        self.s.settimeout(0.2)
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while self.running:
            try:
                conn, _ = self.s.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.connect(str(self.real))
            lock = threading.Lock()
            threading.Thread(target=self._down, args=(conn, up, lock), daemon=True).start()
            threading.Thread(target=self._up, args=(conn, up, lock), daemon=True).start()

    @staticmethod
    def _lines(sock):
        buf = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield line

    def _up(self, conn, up, lock):
        """client -> runner; an op tasks gets the old runner's refusal."""
        for line in self._lines(conn):
            try:
                op = json.loads(line)
            except ValueError:
                op = {}
            if op.get("op") == "tasks":
                with lock:
                    conn.sendall((json.dumps({"type": "reply", "op": "tasks", "ok": False,
                                              "error": "unknown op tasks"}) + "\n").encode())
                continue
            up.sendall(line + b"\n")
        up.close()

    def _down(self, conn, up, lock):
        """runner -> client; the subscribe reply without the subagent keys."""
        for line in self._lines(up):
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            if isinstance(msg, dict) and msg.get("type") == "reply" and msg.get("op") == "subscribe":
                self.subscribes += 1
                for k in NEW_SUBSCRIBE_KEYS:
                    msg.pop(k, None)
                line = json.dumps(msg).encode()
            with lock:
                try:
                    conn.sendall(line + b"\n")
                except OSError:
                    break
        conn.close()

    def close(self):
        self.running = False
        self.s.close()


def test_serve_keeps_link_to_runner_with_old_subscribe_reply(sdk):
    """Interface (coordinator's ruling): after a serve restart, a runner still on the old code answers subscribe
    without subagent_delivered / subagent_forwarded; serve accepts it and keeps the link: deltas stream on /live and
    the session goes busy, then idle."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert sdk.stop_server() == 0
    path = runner_sock(sdk, sid)
    real = path.with_name(f"{sid}-real")
    os.rename(path, real)
    proxy = OldRunnerProxy(path, real)
    live = None
    try:
        start(sdk)
        assert sdk.wait_session(n, {"running": True}, timeout=20).get("running") is True
        assert wait_for(lambda: proxy.subscribes >= 1, 20, 0.2), "serve did not subscribe to the runner"
        live = Live(sdk, n)
        assert live.resp.status == 200
        time.sleep(1)
        assert post(sdk, f"/api/sessions/{n}/send", {"text": "explain [hold]"})[0] == 200

        def deltas():
            return [(d.get("block"), d.get("text")) for d in live.data()
                    if isinstance(d, dict) and d.get("type") == "delta"]
        want = [("thinking", "pondering "), ("thinking", "it"), ("text", "ack: "), ("text", "explain [hold]")]
        assert wait_for(lambda: deltas() == want, 10, 0.2), (deltas(), live.lines[-10:])
        assert sdk.wait_session(n, {"status": "busy"}, timeout=10).get("status") == "busy"
        fake_op(sdk, sid, {"op": "release"})
        assert sdk.wait_session(n, {"status": "idle"}, timeout=10).get("status") == "idle"
    finally:
        if live:
            live.close()
        proxy.close()


# ---- D9, D10

def test_contract_keeps_forward_rule_for_finished_subagents():
    """D5: the contract keeps the <flotilla-forward> rule (pass it on word for word with SendMessage), and its
    wording says the forward is for a subagent that has finished."""
    from night_helpers import contract

    lines = [ln for ln in contract().splitlines() if '<flotilla-forward to="<agent id>">' in ln]
    assert len(lines) == 1, lines
    assert "SendMessage" in lines[0] and "word for word" in lines[0], lines[0]
    assert "send_message" in lines[0] and "finished" in lines[0], lines[0]
    assert "continue" in lines[0] and "own work" in lines[0]
