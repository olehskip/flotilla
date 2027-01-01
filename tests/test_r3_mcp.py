"""specs/flotilla-round3.md M2-M8, M11, M13 for SDK sessions: the board tools (in-process in the runner, called by
the fake claude), peer delivery, summary alerts, refused attention and the prompt rebuilt on reload; and
`flotilla mcp-tools`, the same tools as a stdio MCP server for other drivers (sdk-only DR3). The plugin, channel
delivery, typed lines and the dialog watcher went with sdk-only DR5.
"""

import json
import subprocess
import sys
import time

from board_fixtures import user_prompt
from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, lines, new_idle, now_ts, post, start, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from flotilla.coordination.graph import save_edges
from mcp_fixtures import (
    alert_lines,
    connect,
    mcp_session,
    message_lines,
    new_mcp,
    peer_block,
    refusal,
    say,
    stable_id,
)
from sdk_fixtures import starts
from night_helpers import edge, filled_contract, no_default_edges

pytestmark = needs_screen

LONG = 200
# ask_user: M14; messages: mcp-messages; runs/track_run/untrack_run: tracked-runs; delegate*: delegate; watch*: server-watchers
COMMON_TOOLS = [
    "ack", "add_workspace_fact", "alert_user", "answer", "ask", "ask_user", "delegate",
    "delegate_result", "delegate_send", "delegate_stop", "delegates", "describe_process", "dismiss_question",
    "inbox", "messages", "peers", "processes", "refuse", "report_flotilla_bug", "request_secret", "runs", "tell",
    "track_run", "untrack_run", "unwatch", "watch", "watches", "whoami", "workspace_facts",
    "worktree_create", "worktree_list", "worktree_remove",
]
MANAGER_CONTROL_TOOLS = [
    "compact_session", "interrupt_session", "reload_session", "rename_session",
    "resume_session", "set_session_guardrails", "set_session_model_effort", "set_session_summary", "stop_session",
]
MANAGER_ACTION_TOOLS = sorted(["forget_session", "set_pair", "start_session", *MANAGER_CONTROL_TOOLS])
MANAGER_TOOLS = sorted(COMMON_TOOLS + ["board", "session", "task", "workspaces", *MANAGER_ACTION_TOOLS])


# ---- helpers

def messages(flotilla):
    return [e for e in events_of(flotilla, "message") if e.get("via") == "flotilla"]


def message(flotilla, mid):
    found = [e for e in messages(flotilla) if e.get("id") == mid]
    assert len(found) == 1, (mid, found)
    return found[0]


def api_message(flotilla, mid):
    found = [i for i in flotilla.get_json("/api/messages") if i.get("id") == mid]
    assert len(found) == 1, (mid, found)
    return found[0]


def find(obj, predicate):
    """True when predicate holds for obj or any value nested in it."""
    if predicate(obj):
        return True
    if isinstance(obj, dict):
        return any(find(v, predicate) for v in obj.values())
    if isinstance(obj, list):
        return any(find(v, predicate) for v in obj)
    return False


def prompt_file(flotilla, n):
    return flotilla.state / "prompts" / f"{n}.md"


# ---- M2 tools for every session

def test_whoami(inproc):
    """Return caller details, visible peers and an empty summary for a caller without worktrees."""
    inproc.start_server()
    a, b, c_ = inproc.name(), inproc.name(), inproc.name()
    inproc.add_session(a)
    inproc.add_session(b)
    inproc.add_session(c_)
    save_edges(inproc.home, [[a, b], [a, c_]])
    assert post(inproc, f"/api/sessions/{a}/summary", {"text": "owns the parser"})[0] == 200
    status, body = post(inproc, "/api/workspaces", {"name": "Parser work"})
    assert status == 200, body
    assert post(inproc, f"/api/workspaces/{body['id']}", {"sessions": [a]})[0] == 200
    got = inproc.call_tool(a, "whoami")
    assert {**got, "speaks_to": sorted(got.get("speaks_to", []))} == {
        "name": a,
        "summary": "owns the parser",
        "speaks_to": sorted([b, c_]),
        "worktree": {"current": None, "owned": [], "siblings": []},
        "workspaces": [
            {
                "id": body["id"],
                "name": "Parser work",
                "facts_count": 0,
                "starred_files_count": 0,
            }
        ],
    }


def test_peers_states_counts_and_order(mc):
    """M2: peers lists the sessions the graph lets the caller message, in name order, with summary, agent, state
    (running or stopped), status, code provenance (D8/D10), and the open message counts each way."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_mcp(mc)
    b, _ = new_mcp(mc)
    c_, _ = new_idle(mc)
    d, _ = new_idle(mc)
    e, _ = new_idle(mc)  # no edge from a
    for x in (b, c_, d):
        edge(mc, a, x)
    edge(mc, b, a)
    assert post(mc, f"/api/sessions/{b}/summary", {"text": "owns the lexer"})[0] == 200
    mc.fake_exit(f"flotilla_{c_}")
    mc.wait_session(c_, {"running": False})
    mc.kill_runner(d)
    mc.wait_session(d, {"running": False})
    client, cb = connect(mc, a), connect(mc, b)
    assert client.call("ask", to=b, question="which file?")["id"] == "m1"
    assert say(cb, a, "ask", "are you done?")["id"] == "m2"
    peers = client.call("peers")
    assert [p["name"] for p in peers] == sorted([b, c_, d])
    by = {p["name"]: p for p in peers}
    code = mc.board()["sessions"][b].get("flotilla_code")
    assert by[b] == {"name": b, "summary": "owns the lexer", "agent": "claude", "state": "running", "status": "idle",
                     "open_from_me": 1, "open_to_me": 1, "flotilla_code": code}
    assert [(by[x]["state"], by[x]["summary"], by[x]["open_from_me"], by[x]["open_to_me"]) for x in (c_, d)] == [
        ("stopped", "", 0, 0), ("stopped", "", 0, 0)]
    assert e not in by and a not in by


def test_peers_never_lists_the_caller(inproc):
    """M2: with the default graph (manager <-> *), the manager's peers are every other session, never itself."""
    inproc.start_server()
    b, c_ = inproc.name(), inproc.name()
    inproc.add_session(b)
    inproc.add_session(c_)
    inproc.add_session("manager")
    assert [p["name"] for p in inproc.call_tool("manager", "peers")] == sorted([b, c_])


def test_tell_ask_answer_ack_refuse(mc):
    """M2: tell, ask, answer, ack and refuse are the message kinds info, ask, answer (re), ack (re) and refuse (re);
    each returns {"id", "delivery": "peer"}; the recipient's runner queries each as a peer block; the logged message
    is via flotilla, with no channel field (round 4 D3, sdk-only DR5)."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_mcp(mc)
    b, _ = new_mcp(mc)
    edge(mc, a, b)
    edge(mc, b, a)
    client = connect(mc, a)
    assert client.call("tell", to=b, text="the build is green", require_ack=True) == {"id": "m1", "delivery": "peer"}
    assert client.call("ask", to=b, question="which file?") == {"id": "m2", "delivery": "peer"}
    want = [peer_block(a, "info", "m1", "the build is green", reply_required=True), peer_block(a, "ask", "m2", "which file?", reply_required=True)]
    assert wait_for(lambda: message_lines(mc, f"flotilla_{b}") == want, 10, 0.1), message_lines(mc, f"flotilla_{b}")
    cb = connect(mc, b)
    say(cb, a, "answer", "parser.py", re="m2")         # m3
    say(cb, a, "ask", "can you review?")               # m4
    assert client.call("answer", id="m4", text="yes") == {"id": "m5", "delivery": "peer"}
    say(cb, a, "info", "deployed")                     # m6
    assert client.call("ack", id="m6") == {"id": "m7", "delivery": "peer"}
    say(cb, a, "ask", "fix the CI?")                   # m8
    assert client.call("refuse", id="m8", reason="not my area; ask ci") == {"id": "m9", "delivery": "peer"}
    logged = [(e["id"], e["from"], e["kind"], e.get("re"), e.get("text"), e.get("channel", "none"), e["via"])
              for e in messages(mc)]
    assert logged == [("m1", a, "info", None, "the build is green", "none", "flotilla"),
                      ("m2", a, "ask", None, "which file?", "none", "flotilla"),
                      ("m3", b, "answer", "m2", "parser.py", "none", "flotilla"),
                      ("m4", b, "ask", None, "can you review?", "none", "flotilla"),
                      ("m5", a, "answer", "m4", "yes", "none", "flotilla"),
                      ("m6", b, "info", None, "deployed", "none", "flotilla"),
                      ("m7", a, "ack", "m6", "", "none", "flotilla"),
                      ("m8", b, "ask", None, "fix the CI?", "none", "flotilla"),
                      ("m9", a, "refuse", "m8", "not my area; ask ci", "none", "flotilla")]
    want = want + [peer_block(a, "answer", "m5", "yes", reply_required=False), peer_block(a, "ack", "m7", ""),
                   peer_block(a, "refuse", "m9", "not my area; ask ci")]
    assert wait_for(lambda: message_lines(mc, f"flotilla_{b}") == want, 10, 0.1), message_lines(mc, f"flotilla_{b}")
    item = api_message(mc, "m1")
    assert (item["delivery"], isinstance(item["delivered_ts"], str), "channel" in item) == ("peer", True, False)


def test_tool_refusals_are_tool_errors_with_the_reason(mc):
    """M2/M13: a refused tool call returns a tool error whose text is the refusal reason (hood-night A4 texts, the
    reply rule included); the refusal is logged and nothing is typed."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_mcp(mc)
    b, _ = new_mcp(mc)
    e, _ = new_idle(mc)
    edge(mc, a, b)
    edge(mc, b, a)
    client, cb = connect(mc, a), connect(mc, b)
    say(client, b, "info", "fyi")                      # m1
    say(cb, a, "ack", re="m1")                         # m2, an ack
    calls = [(("tell", {"to": "nosuch", "text": "x"}), "unknown session nosuch"),
             (("tell", {"to": e, "text": "x"}), f"graph.json has no edge {a} -> {e}"),
             (("answer", {"id": "m99", "text": "x"}), "unknown message m99"),
             (("answer", {"id": "m2", "text": "x"}), "m2 is an ack and needs no reply"),
             (("tell", {"to": b, "text": ""}), "empty text")]
    got = [refusal(client.call, tool, **args) for (tool, args), _ in calls]
    assert got == [reason for _, reason in calls]
    assert [r["reason"] for r in events_of(mc, "refused")] == [reason for _, reason in calls]
    assert [m["id"] for m in messages(mc)] == ["m1", "m2"]
    quiet(6)
    assert lines(mc, f"flotilla_{e}") == []


def test_inbox_lists_open_messages_oldest_first_with_full_text(mc):
    """M2: inbox lists the open or overdue messages to the caller, oldest first, with full texts (also a long one);
    an answered one and the caller's own are not listed."""
    start(mc)
    no_default_edges(mc)
    a, _, client = mcp_session(mc)
    b, _, cb = mcp_session(mc)
    edge(mc, a, b)
    edge(mc, b, a)
    long_text = "please review " + "x" * 400
    say(cb, a, "ask", "short?")                         # m1
    say(cb, a, "ask", long_text)                        # m2
    say(cb, a, "info", "fyi: deployed")                 # m3
    client.call("answer", id="m1", text="yes")          # m4
    client.call("ask", to=b, question="mine")           # m5
    got = client.call("inbox")
    assert [(i["id"], i["text"]) for i in got] == [("m2", long_text), ("m3", "fyi: deployed")]


# ---- M3 the manager

def test_manager_board_and_workspaces(mc):
    """M3: board() is the same JSON as flotilla board; workspaces() is [{"id", "name", "sessions", "notes"}] as the
    API lists them."""
    start(mc)
    b, _, worker = mcp_session(mc)
    _, _, manager = mcp_session(mc, "manager")
    assert (worker.tool_names(), manager.tool_names()) == (COMMON_TOOLS, MANAGER_TOOLS)
    assert "implementer" in prompt_file(mc, "manager").read_text()
    t0 = now_ts()
    mc.fake_append(f"flotilla_{b}", [user_prompt(t0, f"p{i}") for i in range(5)])
    wait_for(lambda: [i.get("text") for i in mc.get_json(f"/api/sessions/{b}/chat")["items"]][-1:] == ["p4"], 5)
    got = manager.call("session", name=b, chat_items=3)
    last3 = mc.get_json(f"/api/sessions/{b}/chat?limit=3")["items"]
    assert [i["text"] for i in last3] == ["p2", "p3", "p4"]
    b_id = mc.board()["sessions"][b]["id"]
    assert find(got, lambda v: v == last3), got
    assert find(got, lambda v: v == b_id) and got.get("session", got).get("screen") is None, got

    status, body = post(mc, "/api/workspaces", {"name": "Parser work"})
    assert status == 200, body
    assert post(mc, f"/api/workspaces/{body['id']}", {"sessions": [b]})[0] == 200
    assert post(mc, "/api/notes", {"workspace": body["id"], "text": "ship it"})[0] == 200
    got = manager.call("board")
    r = cli(mc, "board")
    assert r.returncode == 0, r.stderr
    cli_board = json.loads(r.stdout)
    assert set(got) == set(cli_board)
    sessions = got.get("sessions")
    names = set(sessions) if isinstance(sessions, dict) else {s.get("name") for s in sessions or []}
    assert names == {b, "manager"}
    assert manager.call("workspaces") == mc.get_json("/api/workspaces")


def test_manager_task_creates_card_and_sends_task(mc):
    """M3: task(to, card_title, text) creates a card and sends a task with it to the session."""
    start(mc)
    b, _ = new_idle(mc)
    _, _, manager = mcp_session(mc, "manager")
    got = manager.call("task", to=b, card_title="Fix the parser", text="please fix the parser")
    cards = mc.get_json("/api/cards")
    assert [(c["title"], c["owner"]) for c in cards] == [("Fix the parser", b)]
    m = message(mc, got["id"])
    assert (m["from"], m["to"], m["kind"], m["card"], m["text"], m["delivery"]) == (
        "manager", b, "task", cards[0]["id"], "please fix the parser", "peer")
    want = peer_block("manager", "task", got["id"], "please fix the parser")
    assert wait_for(lambda: want in lines(mc, f"flotilla_{b}"), 5, 0.1), lines(mc, f"flotilla_{b}")


# ---- M4 delivery (round 4 D3: a peer block queried by the recipient's runner)

def test_message_reaches_the_runner_as_peer_block_with_full_text(mc):
    """M4/D3: a long message and a task arrive as peer blocks with the full text and from, kind and id; each is
    logged with delivery peer and delivered_ts, the time the runner took it."""
    start(mc)
    a, _, _ = mcp_session(mc)
    _, _, manager = mcp_session(mc, "manager")
    long_text = "please review " + "y" * 400
    assert manager.call("ask", to=a, question=long_text)["id"] == "m1"
    m2 = manager.call("task", to=a, card_title="Fix the parser", text="do the parser")["id"]
    want = [peer_block("manager", "ask", "m1", long_text, reply_required=True), peer_block("manager", "task", m2, "do the parser")]
    assert wait_for(lambda: message_lines(mc, f"flotilla_{a}") == want, 10, 0.1), message_lines(mc, f"flotilla_{a}")
    assert [message(mc, m)["delivery"] for m in ("m1", m2)] == ["peer", "peer"]
    assert all(isinstance(message(mc, m)["delivered_ts"], str) for m in ("m1", m2))


def test_message_to_a_stopped_session_is_refused(mc):
    """M4/A4: a recipient whose runner ended is refused with <to> is not running; nothing is logged as a message."""
    start(mc)
    no_default_edges(mc)
    a, _, client = mcp_session(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    mc.fake_exit(f"flotilla_{b}")
    mc.wait_session(b, {"running": False})
    assert refusal(client.call, "tell", to=b, text="hello") == f"{b} is not running"
    assert messages(mc) == []


# ---- M5 summary alerts

def test_summary_change_alerts_session_and_its_senders(mc):
    """M5 with undirected-graph D11: a summary change sends the session an alert block kind summary "Your summary
    changed. You are now responsible for: <text>", sends every session that shares a pair with it (either order)
    "<name>'s summary changed: <text>", logs alert events with delivery peer, and logs no message."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_idle(mc)
    b, _ = new_idle(mc)           # pair [b, a]
    d, _ = new_idle(mc)           # pair [d, a]
    e, _ = new_idle(mc)           # pair [a, e]
    f, _ = new_idle(mc)           # no pair with a
    edge(mc, b, a)
    edge(mc, d, a)
    edge(mc, a, e)
    edge(mc, b, f)
    # The pair alerts of setup reach the sessions through serve's poll of graph.json and are batched per session
    # (FLOTILLA_ALERT_BATCH_SECONDS). Wait until all of them are delivered, so that none is joined with the summary
    # alert below and each summary alert's last line is the summary line.
    pairs = [(b, a), (d, a), (a, e), (b, f)]
    for x, y in pairs + [(y, x) for x, y in pairs]:
        assert wait_for(lambda x=x, y=y: any(
            x2["to"] == x and "graph" in x2["kind"].split(",") and f"You can now message {y}." in x2["text"]
            for x2 in events_of(mc, "alert")), 15, 0.1), (x, y)
    text = "parser and lexer"
    assert post(mc, f"/api/sessions/{a}/summary", {"text": text}) == (200, {"summary": text})
    for n, want in ((a, f"Your summary changed. You are now responsible for: {text}"),
                    (b, f"{a}'s summary changed: {text}"), (d, f"{a}'s summary changed: {text}"),
                    (e, f"{a}'s summary changed: {text}")):
        assert wait_for(lambda n=n: alert_lines(mc, f"flotilla_{n}", "summary"), 10, 0.1), n
        [line] = alert_lines(mc, f"flotilla_{n}", "summary")
        assert want in line, (n, line)
    quiet(6)
    assert alert_lines(mc, f"flotilla_{f}", "summary") == []
    alerts = [x for x in events_of(mc, "alert") if "summary" in x["kind"].split(",")]
    assert {x["to"]: (x["delivery"], x["text"].splitlines()[-1]) for x in alerts} == {
        a: ("peer", f"Your summary changed. You are now responsible for: {text}"),
        b: ("peer", f"{a}'s summary changed: {text}"),
        d: ("peer", f"{a}'s summary changed: {text}"),
        e: ("peer", f"{a}'s summary changed: {text}")}
    assert messages(mc) == []
    wait_for(lambda: [i for i in alert_items(mc, b) if f"{a}'s summary changed" in i.get("text", "")], 10)
    items = [i for i in alert_items(mc, b) if f"{a}'s summary changed" in i.get("text", "")]
    assert [(set(i), "summary" in i["alert"].split(","), f"{a}'s summary changed: {text}" in i["text"])
            for i in items] == [({"kind", "ts", "alert", "text"}, True, True)]


# ---- M7 refusals as alerts for the user

def attention(flotilla, n):
    return set(flotilla.board()["sessions"][n].get("attention", ["<no attention key>"]))


def test_refuse_gives_refused_attention_until_seen(mc):
    """M7: a refuse message gives the refusing session the attention reason refused; POST /api/messages/<id>/seen
    marks it seen, logs {"type": "seen", "id"} and clears the reason."""
    start(mc)
    no_default_edges(mc)
    a, _, ca = mcp_session(mc)
    b, _, cb = mcp_session(mc)
    edge(mc, a, b)
    edge(mc, b, a)
    say(ca, b, "ask", "can you fix CI?")                         # m1
    say(cb, a, "refuse", "not my area; ask ci", re="m1")         # m2
    mc.wait_board(lambda bd: "refused" in bd["sessions"][b].get("attention", []))
    assert "refused" in attention(mc, b)
    assert "refused" not in attention(mc, a)
    assert api_message(mc, "m2").get("user_seen", "missing") is False
    assert post(mc, "/api/messages/m2/seen", {})[0] == 200
    assert api_message(mc, "m2").get("user_seen", "missing") is True
    assert [strip_ts(e) for e in events_of(mc, "seen")] == [{"type": "seen", "id": "m2"}]
    mc.wait_board(lambda bd: "refused" not in bd["sessions"][b].get("attention", []))
    assert "refused" not in attention(mc, b)


# ---- M8 the prompt is rebuilt on reload

def append_prompt(flotilla, n):
    """The prompt the runner of n gave Claude last (--append-system-prompt of the SDK fake's argv)."""
    argv = json.loads((flotilla.sdk_dir(flotilla.sdk_sid(f"flotilla_{n}")) / "argv.json").read_text())
    return argv[argv.index("--append-system-prompt") + 1]


def test_prompt_from_contract_and_rebuilt_on_reload(mc):
    """M8/M13: every session's prompt is built from prompts/contract-mcp.md; a reload rebuilds it from the current
    template and the resumed Claude gets the same text despite graph changes (D4)."""
    start(mc)
    no_default_edges(mc)
    a, fake = new_mcp(mc)
    b, _ = new_idle(mc)
    assert prompt_file(mc, a).read_text() == filled_contract(a)
    edge(mc, a, b)
    r = cli(mc, "reload", a, "--yes", timeout=LONG)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert wait_for(lambda: starts(mc, fake["session_id"]) == ["new", "resume"], 20, 0.2)
    assert prompt_file(mc, a).read_text() == filled_contract(a)
    assert filled_contract(a) == append_prompt(mc, a)


# ---- M13 only the MCP

def test_flotilla_say_and_ack_no_longer_exist(mc):
    """M13: flotilla say and flotilla ack are removed from the CLI: they fail (nonzero exit) and log nothing; flotilla
    board stays."""
    start(mc)
    no_default_edges(mc)
    a, _ = new_mcp(mc)
    b, _ = new_idle(mc)
    edge(mc, a, b)
    env = {"FLOTILLA_NAME": a, "FLOTILLA_ID": stable_id(mc, a)}
    r_say = cli(mc, "say", b, "info", "hello", **env)
    r_ack = cli(mc, "ack", "m1", **env)
    assert (r_say.returncode != 0, r_ack.returncode != 0) == (True, True), (r_say.stdout, r_ack.stdout)
    assert (messages(mc), events_of(mc, "refused")) == ([], [])
    assert cli(mc, "board").returncode == 0


# ---- M11 shapes agreed with the page

def test_api_messages_old_message_reads(inproc):
    """M11: a message of an old log (typed inline, no delivered_ts) reads with its delivery and delivered_ts null."""
    from night_helpers import flotilla_message, minutes_ago, seed_events

    w1, w2 = inproc.name(), inproc.name()
    seed_events(inproc, [flotilla_message(minutes_ago(5), "m1", w1, w2, "info", "old one")])
    inproc.start_server()
    item = api_message(inproc, "m1")
    assert (item["delivery"], item.get("delivered_ts", "missing")) == ("inline", None)


def alert_items(flotilla, n):
    return [i for i in flotilla.get_json(f"/api/sessions/{n}/chat")["items"] if i.get("kind") == "alert"]


# ---- flotilla mcp-tools: the handshake as Claude Code 2.1.325 does it (raw JSON-RPC, no SDK), sdk-only DR3

class RawStdio:
    """Newline-delimited JSON-RPC over the stdin and stdout of a `flotilla mcp-tools` process."""

    def __init__(self, process):
        self.process = process

    def send(self, obj):
        self.process.stdin.write(json.dumps(obj) + "\n")
        self.process.stdin.flush()

    def request(self, rid, method, params=None):
        """Send a request and return the response with that id."""
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        while True:
            line = self.process.stdout.readline()
            assert line, "flotilla mcp-tools closed its stdout"
            got = json.loads(line)
            if got.get("id") == rid and ("result" in got or "error" in got):
                return got

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})


def test_mcp_tools_handshake_discover_then_initialize(mc):
    """DR3: `flotilla mcp-tools` driven over raw stdio JSON-RPC as Claude Code 2.1.325 does: server/discover (MCP
    revision 2026-07-28) gets an error response -32601 method not found, not a result, and the connection stays up;
    then initialize with protocolVersion 2025-11-25 succeeds; after notifications/initialized, tools/list lists the
    tools of the role, and whoami answers for the session named by FLOTILLA_ID."""
    start(mc)
    n, _ = new_idle(mc)
    process = subprocess.Popen([sys.executable, "-m", "flotilla", "mcp-tools", "--role", "worker"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                               cwd=str(REPO), env=mc.env(FLOTILLA_ID=stable_id(mc, n), FLOTILLA_NAME=n))
    mc.procs.append(process)
    raw = RawStdio(process)
    try:
        discover = raw.request(1, "server/discover", {})
        assert ("result" in discover, discover.get("error", {}).get("code")) == (False, -32601), discover
        init = raw.request(2, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                             "clientInfo": {"name": "claude-code", "version": "2.1.325"}})
        assert init["result"]["protocolVersion"] == "2025-11-25", init
        raw.notify("notifications/initialized")
        tools = raw.request(3, "tools/list", {})
        assert sorted(t["name"] for t in tools["result"]["tools"]) == COMMON_TOOLS
        whoami = raw.request(4, "tools/call", {"name": "whoami", "arguments": {}})
        assert not whoami["result"].get("isError"), whoami
        assert json.loads(whoami["result"]["content"][0]["text"])["name"] == n
    finally:
        process.stdin.close()
        process.wait(10)


def test_dismiss_own_question_over_mcp(mc):
    """D2/D3. Close a real ask_user question through the session's MCP client."""
    start(mc)
    name, _, client = mcp_session(mc)
    qid = client.call("ask_user", question="Which report?")["id"]
    result = client.call("dismiss_question", id=qid, reason="  Peer replied  ")
    [event] = events_of(mc, "user_question_dismissed")
    assert result["id"] == qid
    assert result["dismissed_ts"] == event["ts"]
    assert result["dismissed_by"] == "session"
    assert result["dismiss_reason"] == "Peer replied"
    assert mc.get_json("/api/user-questions?open=1") == []
    assert mc.get_json(f"/api/sessions/{name}/queue") == []
