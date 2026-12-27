"""specs/manager-scope.md S1-S5: a manager sees and reaches only the sessions it manages (its graph pairs, `*` = every
session); a worker's visibility is unchanged (S2 is about managers only).

The graph is set with `flotilla graph add/rm` as the other board tests do, on a real serve. Messages go through the
board tools of each session (`say`), and the manager's reads go through its `messages`, `board`, `workspaces`,
`session` and `task` tools.
"""

from board_fixtures import at, user_prompt
from conftest import needs_screen, wait_for
from ctl_fixtures import assistant as assistant_record
from ctl_fixtures import new_idle, now_ts, post, start
from mcp_fixtures import connect, mcp_session, message_lines, refusal, say
from night_helpers import card_add, edge, no_default_edges

pytestmark = needs_screen


# ---- helpers


def find(obj, predicate):
    """True when predicate holds for obj or any value nested in it."""
    if predicate(obj):
        return True
    if isinstance(obj, dict):
        return any(find(v, predicate) for v in obj.values())
    if isinstance(obj, list):
        return any(find(v, predicate) for v in obj)
    return False


def texts_of(got):
    """The text of every message item the messages tool returned."""
    return [i.get("text") for i in got["items"]]


def ws_sessions(ws):
    """The session names of a workspace entry (names, or objects with a name)."""
    return [s if isinstance(s, str) else s.get("name") for s in ws["sessions"]]


def sessions_of(board):
    sessions = board.get("sessions")
    return set(sessions) if isinstance(sessions, dict) else {s.get("name") for s in sessions or []}


def chat_of(mc, name):
    """The whole chat of a session as the API returns it (its `from` is the index of the first item)."""
    return mc.get_json(f"/api/sessions/{name}/chat?limit=1000")


def chat_has(mc, name, text):
    return find(chat_of(mc, name)["items"], lambda v: v == text)


def seed_chat(mc, name, records):
    mc.fake_append(f"flotilla_{name}", records)


def graph_with_pairs(mc, pairs):
    """Remove the default manager pair and add the given pairs with `flotilla graph add`."""
    no_default_edges(mc)
    for a, b in pairs:
        edge(mc, a, b)


def manager_with_workers(mc):
    """Start four idle workers before creating the manager and its tool client."""
    start(mc)
    workers = [new_idle(mc)[0] for _ in range(4)]
    name, _, tools = mcp_session(mc, "manager")
    return *workers, name, tools


# ---- S1, S2: the manager's messages


def test_s2_manager_sees_messages_involving_its_pairs_and_not_others(mc):
    """S1/S2: a manager paired with A and B sees messages with itself, A or B as sender or receiver (A to B,
    manager to A, A to C), and not the C to D message between two sessions it does not manage."""
    a, b, c, d, manager_name, manager = manager_with_workers(mc)
    graph_with_pairs(mc, [(manager_name, a), (manager_name, b), (a, b), (a, c), (c, d)])

    connect(mc, a).call("tell", to=b, text="A to B")
    say(manager, to=a, text="manager to A")
    connect(mc, a).call("tell", to=c, text="A to C")
    connect(mc, c).call("tell", to=d, text="C to D")

    texts = set(texts_of(manager.call("messages")))
    assert {"A to B", "manager to A", "A to C"} <= texts, texts
    assert "C to D" not in texts, texts


def test_s1_manager_with_wildcard_pair_sees_every_pair(mc):
    """S1/S2: with the default pair `manager <-> *` the manager manages every session, so it sees a message between
    two other sessions (C to D)."""
    start(mc)
    c, _ = new_idle(mc)
    d, _ = new_idle(mc)
    _, _, manager = mcp_session(mc, "manager")
    edge(mc, c, d)
    connect(mc, c).call("tell", to=d, text="C to D")
    assert "C to D" in texts_of(manager.call("messages"))


def test_s2_worker_visibility_is_unchanged(mc):
    """S2: a worker paired with A sees messages with itself as sender or receiver (W to A), and not a manager message
    to B or a C to D message; the manager's scope does not widen what a worker sees."""
    a, b, c, d, manager_name, manager = manager_with_workers(mc)
    worker_name, _, worker = mcp_session(mc, "wk")
    graph_with_pairs(mc, [(manager_name, b), (worker_name, a), (c, d)])

    say(worker, to=a, text="W to A")
    say(manager, to=b, text="manager to B")
    connect(mc, c).call("tell", to=d, text="C to D")

    texts = set(texts_of(worker.call("messages")))
    assert "W to A" in texts, texts
    assert "manager to B" not in texts and "C to D" not in texts, texts


# ---- S3-S5: manager session, workspaces and task


def test_s3_session_of_an_unmanaged_session_is_refused(mc):
    """D14/S3-S5: Unmanaged sessions refuse reads and tasks; workspace reads filter membership."""
    start(mc)
    a, _ = new_idle(mc)
    c, _ = new_idle(mc)
    manager_name, _, manager = mcp_session(mc, "manager")
    graph_with_pairs(mc, [(manager_name, a)])
    text = refusal(manager.call, "session", name=c)
    assert text is not None and "is not a session you manage" in text, text

    def workspace(name, members):
        status, body = post(mc, "/api/workspaces", {"name": name})
        assert status == 200, body
        assert post(mc, f"/api/workspaces/{body['id']}", {"sessions": members})[0] == 200
        return body["id"]

    workspace("Scope only A", [a])
    workspace("Scope only C", [c])
    mixed = workspace("Scope mixed", [a, c])
    assert post(mc, "/api/notes", {"workspace": mixed, "text": "mixed note"})[0] == 200

    got = manager.call("workspaces")
    names = {w["name"] for w in got}
    assert names == {"Scope only A", "Scope mixed"}, names
    by_name = {w["name"]: w for w in got}
    assert ws_sessions(by_name["Scope mixed"]) == [a], by_name["Scope mixed"]
    assert find(by_name["Scope mixed"], lambda v: v == "mixed note"), by_name["Scope mixed"]

    assert refusal(manager.call, "task", to=c, card_title="C task", text="do it for C") is not None
    assert not any("do it for C" in ln for ln in message_lines(mc, f"flotilla_{c}"))

    assert manager.call("task", to=a, card_title="A task", text="do it for A")["id"]


def test_s3_session_of_a_managed_session_returns_user_messages_and_replies(mc):
    """D14/S3: A managed session returns its chat; before and q reach older items."""
    start(mc)
    a, _ = new_idle(mc)
    manager_name, _, manager = mcp_session(mc, "manager")
    graph_with_pairs(mc, [(manager_name, a)])
    t0 = now_ts()
    seed_chat(
        mc,
        a,
        [user_prompt(t0, "user to A"), assistant_record(at(t0, 1), "reply-1", [{"type": "text", "text": "A replies"}])],
    )
    wait_for(lambda: chat_has(mc, a, "A replies"), 10)
    got = manager.call("session", name=a, chat_items=10)
    assert find(got, lambda v: v == "user to A"), got
    assert find(got, lambda v: v == "A replies"), got

    seed_chat(mc, a, [user_prompt(at(t0, i + 2), f"item-{i:02d}") for i in range(30)])

    # Read the indexes from the session tool's own reply, the numbering `before` takes: the chat endpoint also counts
    # turn markers, which the tool leaves out, so its indexes can be one higher. Wait until the seeded items are there.
    def tool_chat():
        return manager.call("session", name=a, chat_items=200)

    assert wait_for(lambda: find(tool_chat(), lambda v: v == "item-29"), 10), tool_chat()
    full = tool_chat()
    texts = [i.get("text") for i in full["chat"]]
    index = full["chat_from"] + texts.index("item-20")
    got = manager.call("session", name=a, chat_items=3, before=index)
    assert find(got, lambda v: v == "item-17"), got
    assert find(got, lambda v: v == "item-19"), got
    assert not find(got, lambda v: v == "item-20"), got
    assert not find(got, lambda v: v == "item-21"), got
    assert not find(got, lambda v: v == "item-29"), got

    records = [user_prompt(at(t0, 32), "zebra needle 7741 old")]
    records += [user_prompt(at(t0, i + 33), f"filler-{i:02d}") for i in range(30)]
    seed_chat(mc, a, records)
    wait_for(lambda: chat_has(mc, a, "filler-29"), 10)
    got = manager.call("session", name=a, chat_items=3, q="zebra needle 7741")
    assert find(got, lambda v: isinstance(v, str) and "zebra needle 7741" in v), got


# ---- S4: board() and workspaces()


def test_s4_board_lists_only_the_manager_and_its_pairs(mc):
    """S4: board() lists only the manager and A, B; C's card and the open ask between C and D are not in it, the open
    ask between A and B is."""
    a, b, c, d, manager_name, manager = manager_with_workers(mc)
    graph_with_pairs(mc, [(manager_name, a), (manager_name, b), (a, b), (c, d)])
    connect(mc, a).call("ask", to=b, question="A asks B")
    card_add(mc, "C only card", sender=c)
    connect(mc, c).call("ask", to=d, question="C asks D")

    got = manager.call("board")
    assert sessions_of(got) == {manager_name, a, b}, sessions_of(got)
    assert find(got, lambda v: v == "A asks B"), got
    assert not find(got, lambda v: v == "C only card"), got
    assert not find(got, lambda v: v == "C asks D"), got


# ---- manager scope rule: a manager manages the sessions it pairs with directly, or every session when paired with `*`


def test_rule_manager_paired_with_a_session_manages_only_it(mc):
    """Scope rule: rm (role manager) paired only with a manages a, so its board holds rm and a, and session(manager)
    and task(to=manager) are refused; the `*` pair of `manager` does not make `manager` managed by rm.
    D14: The wildcard manager can still see and task rm."""
    start(mc)
    a, _ = new_idle(mc)
    manager_name, _, manager = mcp_session(mc, "manager")
    rm_name, _, rm = mcp_session(mc, "rm", "--role", "manager")
    graph_with_pairs(mc, [(manager_name, "*"), (rm_name, a)])

    assert sessions_of(rm.call("board")) == {rm_name, a}, sessions_of(rm.call("board"))
    text = refusal(rm.call, "session", name=manager_name)
    assert text is not None and "is not a session you manage" in text, text
    text = refusal(rm.call, "task", to=manager_name, card_title="manager task", text="for manager")
    assert text is not None and "is not a session you manage" in text, text
    assert not any("for manager" in ln for ln in message_lines(mc, f"flotilla_{manager_name}"))

    assert rm_name in sessions_of(manager.call("board")), sessions_of(manager.call("board"))
    assert manager.call("session", name=rm_name, chat_items=5)["name"] == rm_name
    assert manager.call("task", to=rm_name, card_title="rm task", text="for rm")["id"]


def test_rule_rm_sees_its_pair_messages_and_not_the_managers_pair(mc):
    """S1/S2: rm (role manager) paired only with a sees the message from a to w and not the manager's message to w;
    manager, paired with `*`, sees both."""
    start(mc)
    a, _ = new_idle(mc)
    w, _ = new_idle(mc)
    manager_name, _, manager = mcp_session(mc, "manager")
    rm_name, _, rm = mcp_session(mc, "rm", "--role", "manager")
    graph_with_pairs(mc, [(manager_name, "*"), (rm_name, a)])

    say(manager, to=w, text="manager to W")
    edge(mc, a, w)
    connect(mc, a).call("tell", to=w, text="A to W")
    r = mc.cli("graph", "rm", a, w)
    assert r.returncode == 0, r.stderr

    rm_texts = set(texts_of(rm.call("messages")))
    assert "A to W" in rm_texts, rm_texts
    assert "manager to W" not in rm_texts, rm_texts
    manager_texts = set(texts_of(manager.call("messages")))
    assert {"manager to W", "A to W"} <= manager_texts, manager_texts
