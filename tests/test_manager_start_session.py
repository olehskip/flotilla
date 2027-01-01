"""Manager policy, approvals, and provenance through the board and fake SDKs."""

import json
from concurrent.futures import ThreadPoolExecutor

import inproc_fixtures
import mcp_fixtures
import pytest
from acp_fake import install_acp_fake
from codex_fake import codex_id, install_codex_fake, requests
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, events_of, post, start
from mcp_fixtures import connect, mcp_session, refusal, stable_id
from night_helpers import edge
from test_ctl_new import git, make_repo
from _server_fixtures import (
    tg as tg,
    start_linked,
    start_manager,
    manager_card,
    press_manager_card,
    manager_pending as pending,
    policy,
    manager,
    tool_call,
    decide,
    terminal,
    outcome_notice,
)

inproc = inproc_fixtures.inproc
mc = mcp_fixtures.mc


START = "manager_start_session"
PEERS = "manager_edit_peers"
POLICIES = {START: "manager-start-session-settings", PEERS: "manager-edit-peers-settings"}
MINIMAL = {"name": "new-worker", "summary": "Review the change."}
WORKERS = {"a": "worker-a", "b": "worker-b", "action": "add"}


def modes(board):
    """Read both board policy fields."""
    settings = board.get_json("/api/settings")
    return settings.get(START), settings.get(PEERS)


def override(board, key, mode, name="creator"):
    """Set or clear a manager override using its own route."""
    return post(board, f"/api/sessions/{name}/{POLICIES[key]}", {key: mode})


def graph(board):
    """Read exact direct graph entries from the isolated home."""
    path = board.home / "graph.json"
    return path.read_bytes() if path.exists() else None


def pair(board, a, b):
    """Return one direct edge without treating a wildcard as a direct pair."""
    entries = json.loads(graph(board))["edges"]
    return next((entry for entry in entries if set(entry[:2]) == {a, b}), None)


def test_manager_board_policies_are_distinct_and_replay(inproc):
    """D1/D14: defaults, partial updates, strict invalid values, and replay."""
    inproc.start_server()
    assert modes(inproc) == ("off", "off")
    policy(inproc, START, "ask")
    policy(inproc, PEERS, "on")
    assert modes(inproc) == ("ask", "on")
    before = events_of(inproc, "setting")
    for key in POLICIES:
        for bad in (None, True, "always"):
            assert post(inproc, "/api/settings", {key: bad})[0] == 422
    assert events_of(inproc, "setting") == before
    inproc.stop_server()
    inproc.start_server()
    assert modes(inproc) == ("ask", "on")


@needs_screen
def test_per_manager_overrides_follow_rename_and_replay(mc):
    """D2/D14: separate raw overrides, inherit, worker refusal and stable IDs."""
    tools = start_manager(mc)
    mcp_session(mc, "peer")
    assert override(mc, START, "on") == (200, {START: "on"})
    assert override(mc, PEERS, "ask") == (200, {PEERS: "ask"})
    assert modes(mc) == ("off", "off")
    for key, route in POLICIES.items():
        assert post(mc, f"/api/sessions/creator/{route}", {})[0] == 422
        assert override(mc, key, "always")[0] == 422
        assert override(mc, key, "on", "peer")[0] == 409
        assert override(mc, key, "on", "absent")[0] == 404
    assert tools.call("start_session", **MINIMAL)["status"] == "started"
    edge(mc, "creator", "peer")
    peer_result = tools.call("set_pair", a="peer", b="new-worker", action="add")
    assert peer_result["status"] == "pending_approval"
    assert pair(mc, "peer", "new-worker") is None
    policy(mc, START, "on")
    assert override(mc, START, "off") == (200, {START: "off"})
    assert (
        refusal(tools.call, "start_session", **{**MINIMAL, "name": "denied"}) == "manager session creation is disabled"
    )
    assert override(mc, START, None) == (200, {START: None})
    creator = stable_id(mc, "creator")
    renamed = cli(mc, "rename", "creator", "renamed-creator")
    assert renamed.returncode == 0, renamed.stderr
    mc.stop_server()
    start(mc)
    row = mc.board()["sessions"]["renamed-creator"]
    assert row["id"] == creator
    assert (row[START], row[PEERS]) == (None, "ask")


@needs_screen
def test_session_role_switch_persists_across_rename_and_replay(mc):
    """Switch a session between worker and manager via POST /api/sessions/{name}/role."""
    start(mc)
    mcp_session(mc, "peer")
    assert post(mc, "/api/sessions/absent/role", {"role": "manager"})[0] == 404
    assert post(mc, "/api/sessions/peer/role", {"role": "admin"})[0] == 422
    assert post(mc, "/api/sessions/peer/role", {})[0] == 422
    assert override(mc, START, "on", "peer")[0] == 409
    assert post(mc, "/api/sessions/peer/role", {"role": "manager"}) == (200, {"role": "manager"})
    assert mc.board()["sessions"]["peer"]["role"] == "manager"
    wait_for(
        lambda: any(
            event.get("kind") == "role" and "Your role changed to manager." in event.get("text", "")
            for event in events_of(mc, "alert")
        ),
        10.0,
        0.05,
    )
    role_alerts_before = len([event for event in events_of(mc, "alert") if event.get("kind") == "role"])
    assert post(mc, "/api/sessions/peer/role", {"role": "manager"}) == (200, {"role": "manager"})
    import time

    time.sleep(0.5)
    assert len([event for event in events_of(mc, "alert") if event.get("kind") == "role"]) == role_alerts_before
    assert override(mc, START, "ask", "peer") == (200, {START: "ask"})
    renamed = cli(mc, "rename", "peer", "promoted-peer")
    assert renamed.returncode == 0, renamed.stderr
    mc.stop_server()
    start(mc)
    row = mc.board()["sessions"]["promoted-peer"]
    assert row["role"] == "manager"
    assert row[START] == "ask"
    assert post(mc, "/api/sessions/promoted-peer/role", {"role": "worker"}) == (200, {"role": "worker"})
    wait_for(
        lambda: (
            len([event for event in events_of(mc, "alert") if event.get("kind") == "role"]) == role_alerts_before + 1
            and "Your role changed to worker."
            in [event for event in events_of(mc, "alert") if event.get("kind") == "role"][-1]["text"]
        ),
        10.0,
        0.05,
    )
    assert override(mc, START, "on", "promoted-peer")[0] == 409
    from flotilla.coordination.graph import contract_text

    assert "Role: manager" not in contract_text("manager", role="worker")


@needs_screen
def test_worker_delegate_and_off_refusals_do_not_change_board(mc):
    """D3/D15: manager-only discovery and server-side authorization."""
    install_acp_fake(mc)
    tools = start_manager(mc)
    _, _, worker = mcp_session(mc, "peer")
    wanted = {"start_session", "set_pair"}
    assert wanted <= set(tools.tool_names())
    assert wanted.isdisjoint(worker.tool_names())
    before = graph(mc)
    for tool, args, off in [
        ("start_session", MINIMAL, "manager session creation is disabled"),
        ("set_pair", WORKERS, "manager peer editing is disabled"),
    ]:
        assert refusal(tools.call, tool, **args) == off
        assert tool_call(mc, "peer", tool, args) == {"code": 2, "message": f"{tool} is for the manager only"}
        assert tool_call(mc, "creator", tool, args, delegate="forged") == {"code": 2, "message": "unknown delegate"}

    delegate = tools.call("delegate", prompt="Work independently [hold]", driver="antigravity", access="full")
    for tool, args, message in [
        ("start_session", MINIMAL, "delegates cannot start sessions"),
        ("set_pair", WORKERS, "delegates cannot edit peers"),
    ]:
        assert tool_call(mc, "creator", tool, args, delegate=delegate["id"]) == {"code": 2, "message": message}
    assert graph(mc) == before
    assert not events_of(mc, "manager_action_requested")
    assert set(mc.board()["sessions"]) == {"creator", "peer"}


@needs_screen
def test_start_preflight_creates_no_approval_graph_or_checkout(mc, tmp_path):
    """D3/D4: invalid inputs and duplicate stopped names refuse before effects."""
    start(mc)
    manager(mc)
    mcp_session(mc, "steward", "--role", "manager")
    mcp_session(mc, "stopped-worker")
    mc.kill_runner("stopped-worker")
    assert mc.wait_session("stopped-worker", {"running": False})
    policy(mc, START, "ask")
    repo = make_repo(mc)
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep").write_text("already here")
    file_destination = occupied / "keep"
    git("branch", "flotilla/branch-taken", cwd=repo)
    before = (graph(mc), git("show-ref", cwd=repo), git("worktree", "list", "--porcelain", cwd=repo))
    cases = [
        {"name": "new-worker"},
        {**MINIMAL, "summary": "  "},
        {**MINIMAL, "summary": "x" * 10_000},
        {**MINIMAL, "summary": "contains\x00control"},
        {**MINIMAL, "name": "invalid/name"},
        {**MINIMAL, "name": "manager"},
        {**MINIMAL, "name": "stopped-worker"},
        {**MINIMAL, "driver": "unsupported-driver"},
        {**MINIMAL, "effort": "maximum"},
        {**MINIMAL, "dir": str(file_destination)},
        {**MINIMAL, "repo": str(tmp_path)},
        {**MINIMAL, "base": "release"},
        {**MINIMAL, "repo": str(repo), "base": "missing-ref"},
        {**MINIMAL, "repo": str(repo), "dir": str(occupied)},
        {**MINIMAL, "repo": str(repo), "name": "branch-taken"},
        {**MINIMAL, "workspace": "unavailable"},
        {**MINIMAL, "speaks_to": ["missing"]},
        {**MINIMAL, "speaks_to": ["steward"]},
        {**MINIMAL, "role": "manager"},
        {**MINIMAL, "started_by": {"session_name": "forged"}},
    ]
    for args in cases:
        reply = tool_call(mc, "creator", "start_session", args)
        assert isinstance(reply, dict) and reply["code"] == 2, (args, reply)
        assert reply["message"], args
    assert not events_of(mc, "manager_action_requested")
    assert not events_of(mc, "worktree_created")
    assert set(mc.board()["sessions"]) == {"creator", "steward", "stopped-worker"}
    assert before == (graph(mc), git("show-ref", cwd=repo), git("worktree", "list", "--porcelain", cwd=repo))
    assert (occupied / "keep").read_text() == "already here"


@needs_screen
def test_start_on_creates_worker_with_exact_provenance_after_rename(mc):
    """D5/D12: exact provenance in launch, board, inspector and replay."""
    tools = start_manager(mc)
    manager_id = stable_id(mc, "creator")
    policy(mc, START, "on")
    started = tools.call("start_session", **MINIMAL)
    assert started == {"status": "started", "name": "new-worker", "session_id": stable_id(mc, "new-worker")}
    row = mc.wait_session("new-worker", {"running": True, "status": "idle"})
    assert row and row["role"] == "worker"
    assert row["driver"] == "claude" and row["summary"] == MINIMAL["summary"] and not row.get("parent")
    provenance = {"session_id": manager_id, "session_name": "creator", "mode": "on"}
    [event] = [e for e in events_of(mc, "session_new") if e["name"] == "new-worker"]
    assert event["started_by"] == row["started_by"] == provenance
    assert mc.get_json("/api/sessions/new-worker/inspector")["started_by"] == provenance
    assert "started_by" not in mc.board()["sessions"]["creator"]
    sess_view = tools.call("session", name="new-worker", chat_items=1)
    assert row["id"] in json.dumps(sess_view) and sess_view.get("session", sess_view).get("screen") is None
    direct = pair(mc, "creator", "new-worker")
    assert direct and (len(direct) == 2 or direct[2]["manages"] is True), direct
    renamed = cli(mc, "rename", "creator", "renamed-creator")
    assert renamed.returncode == 0, renamed.stderr
    mc.stop_server()
    start(mc)
    assert mc.board()["sessions"]["renamed-creator"]["id"] == manager_id
    assert mc.board()["sessions"]["new-worker"]["started_by"] == provenance
    assert mc.get_json("/api/sessions/new-worker/inspector")["started_by"] == provenance


@pytest.mark.parametrize("wildcard", [False, True], ids=["messaging-only", "existing-wildcard"])
@needs_screen
def test_start_speaks_to_other_manager_preserves_management(mc, wildcard):
    """D6: a requested speaking edge does not grant or revoke manager access."""
    tools = start_manager(mc)
    _, _, steward = mcp_session(mc, "steward", "--role", "manager")
    edge(mc, "creator", "steward")
    if wildcard:
        edge(mc, "steward", "*")

    def wildcard_edges():
        return [entry for entry in json.loads(graph(mc))["edges"] if "*" in entry[:2]]

    prior_wildcards = wildcard_edges()
    policy(mc, START, "on")
    started = tools.call("start_session", **MINIMAL, speaks_to=["steward"])
    assert started["status"] == "started"
    worker_row = mc.wait_session("new-worker", {"running": True, "status": "idle"})
    assert worker_row
    worker_id = worker_row["id"]
    worker = connect(mc, "new-worker")
    assert worker.call("tell", to="steward", text="Review is ready.")["delivery"] == "peer"
    sess_view = tools.call("session", name="new-worker", chat_items=1)
    assert worker_id in json.dumps(sess_view) and sess_view.get("session", sess_view).get("screen") is None

    if wildcard:
        steward_view = steward.call("session", name="new-worker", chat_items=1)
        assert worker_id in json.dumps(steward_view) and steward_view.get("session", steward_view).get("screen") is None
    else:
        denied = refusal(steward.call, "session", name="new-worker", chat_items=1)
        assert denied == "new-worker is not a session you manage"
    direct = pair(mc, "steward", "new-worker")
    assert direct
    assert (len(direct) == 2 or direct[2]["manages"]) is wildcard
    assert wildcard_edges() == prior_wildcards


@needs_screen
def test_start_options_create_worktree_and_keep_workspace_members(mc, tmp_path, monkeypatch):
    """D6: launch with Codex, tag, existing empty checkout directory, task and workspace."""
    monkeypatch.setenv("CODEX_HOME", str(mc.user_home / ".codex"))
    install_codex_fake(mc)
    tools = start_manager(mc)
    mcp_session(mc, "peer")
    edge(mc, "creator", "peer")
    repo = make_repo(mc)
    git("tag", "release", cwd=repo)
    release = git("rev-parse", "HEAD", cwd=repo)
    git("commit", "--allow-empty", "-qm", "later tip", cwd=repo)
    assert git("rev-parse", "HEAD", cwd=repo) != release
    checkout = tmp_path / "empty-destination"
    checkout.mkdir()
    status, payload = post(mc, "/api/workspaces", {"name": "Reviews"})
    assert status == 200, payload
    workspace_id = payload["id"]
    assert post(mc, f"/api/workspaces/{workspace_id}", {"sessions": ["peer"]})[0] == 200
    policy(mc, START, "on")
    started = tools.call(
        "start_session",
        **MINIMAL,
        driver="codex",
        model="gpt-5.4-mini",
        effort="high",
        repo=str(repo),
        dir=str(checkout),
        base="release",
        prompt="Review tests first.",
        speaks_to=["peer"],
        workspace="Reviews",
    )
    row = mc.wait_session("new-worker", {"running": True, "status": "idle"})
    assert row and row["id"] == started["session_id"]
    assert (row["dir"], row["driver"]) == (str(checkout), "codex")
    assert git("rev-parse", "HEAD", cwd=checkout) == release
    managed = row["worktree"]
    assert (managed["owner_session_id"], managed["base_commit"], managed["base"]) == (
        started["session_id"],
        release,
        "release",
    )
    [start_req] = requests(mc, "thread/start")
    assert (start_req["params"]["cwd"], start_req["params"]["model"]) == (str(checkout), "gpt-5.4-mini")
    native = codex_id(mc, row["session_id"])
    prompt = wait_for(lambda: requests(mc, "turn/start", native), 15)
    assert prompt and prompt[0]["params"]["effort"] == "high"
    assert any(part.get("text") == "Review tests first." for part in prompt[0]["params"]["input"])
    assert pair(mc, "creator", "new-worker")
    assert pair(mc, "peer", "new-worker")
    [workspace] = mc.get_json("/api/workspaces")
    assert sorted(workspace["sessions"]) == ["new-worker", "peer"]


@needs_screen
def test_ask_card_replays_and_board_claims_the_request_once(mc):
    """D7/D8/D11: a durable card with a preview, first-decision wins and one outcome."""
    tools = start_manager(mc)
    policy(mc, START, "ask")
    full_prompt = "Review the requested proposal. " * 12 + "PRIVATE-TAIL"
    staged = tools.call("start_session", **MINIMAL, prompt=full_prompt)
    request_id = staged["request_id"]
    assert staged == {"status": "pending_approval", "request_id": request_id, "name": "new-worker"}
    assert "new-worker" not in mc.board()["sessions"]
    assert refusal(tools.call, "start_session", **MINIMAL)
    card = pending(mc, request_id)
    assert card["kind"] == "session_start" and card["data"]["status"] == "pending_approval"
    assert card["data"]["name"] == "new-worker" and card["data"]["driver"] == "claude"
    assert {"model", "effort", "dir", "repo", "base", "summary", "speaks_to", "workspace"} <= card["data"].keys()
    assert 0 < len(card["data"]["prompt_preview"]) <= 240
    assert "PRIVATE-TAIL" not in json.dumps(card)
    mc.stop_server()
    start(mc)
    assert pending(mc, request_id)["id"] == card["id"]
    assert "new-worker" not in mc.board()["sessions"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(decide, mc, request_id, "allow")
        second = pool.submit(decide, mc, request_id, "allow")
        replies = [first.result(), second.result()]
    assert all(status == 200 and body["status"] in {"starting", "started"} for status, body in replies), replies
    assert (200, {"request_id": request_id, "status": "starting"}) in replies
    done = terminal(mc, request_id, "started")
    assert decide(mc, request_id, "deny")[0] == 409
    assert len([e for e in events_of(mc, "session_new") if e["name"] == "new-worker"]) == 1
    assert len([e for e in events_of(mc, "manager_action_decided") if e["id"] == request_id]) == 1
    assert mc.board()["sessions"]["new-worker"]["started_by"]["mode"] == "ask"
    outcome_notice(mc, request_id, "session_start", "started")
    assert decide(mc, request_id, "allow")[1]["session_id"] == done["session_id"]


@needs_screen
def test_board_denial_and_allow_revalidates_current_identity(mc):
    """D8/D10: deny resolves without launch; Allow after a policy change fails."""
    tools = start_manager(mc)
    policy(mc, START, "ask")
    denied = tools.call("start_session", **MINIMAL)["request_id"]
    assert decide(mc, "not-a-request", "allow")[0] == 404
    assert decide(mc, denied, "never")[0] == 422
    assert decide(mc, denied, "deny") == (200, {"request_id": denied, "status": "denied"})
    terminal(mc, denied, "denied")
    outcome_notice(mc, denied, "session_start", "denied")
    assert decide(mc, denied, "deny") == (200, {"request_id": denied, "status": "denied"})
    assert decide(mc, denied, "allow")[0] == 409
    next_id = tools.call("start_session", **MINIMAL)["request_id"]
    policy(mc, START, "off")
    assert decide(mc, next_id, "allow") == (200, {"request_id": next_id, "status": "starting"})
    result = terminal(mc, next_id, "failed")
    assert result.get("detail")
    outcome_notice(mc, next_id, "session_start", "failed")
    assert set(mc.board()["sessions"]) == {"creator"}


def peer_board(board):
    """Create managed direct peers and an unrelated session."""
    tools = manager(board)
    for name in ("worker-a", "worker-b", "unrelated"):
        mcp_session(board, name)
    for name in ("worker-a", "worker-b"):
        edge(board, "creator", name)
    return tools


@needs_screen
def test_set_pair_direct_edits_are_idempotent_and_preserve_scope(mc):
    """D15/D16: scoped undirected edits do not remove management relationships."""
    start(mc)
    tools = peer_board(mc)
    policy(mc, PEERS, "on")
    status, payload = post(
        mc,
        "/api/sessions/creator/agents",
        {"name": "isolated-child", "title": "Isolated child", "driver": "claude", "isolated": True},
    )
    assert status == 200 and payload["isolated"] is True, (status, payload)
    for args in (
        {**WORKERS, "a": "*"},
        {**WORKERS, "a": "missing"},
        {**WORKERS, "a": "unrelated"},
        {**WORKERS, "a": "isolated-child"},
        {**WORKERS, "a": "worker-b"},
        {**WORKERS, "action": "toggle"},
        {**WORKERS, "manages": True},
        {"a": "creator", "b": "worker-a", "action": "remove"},
    ):
        before = graph(mc)
        request = tool_call(mc, "creator", "set_pair", args)
        assert isinstance(request, dict) and request["code"] == 2, (args, request)
        assert graph(mc) == before
    assert not events_of(mc, "manager_action_requested")
    assert tools.call("set_pair", **WORKERS) == {"status": "applied", **WORKERS, "changed": True}
    assert pair(mc, "worker-a", "worker-b")
    policy(mc, PEERS, "ask")
    swapped = {**WORKERS, "a": "worker-b", "b": "worker-a"}
    before = graph(mc)
    assert tools.call("set_pair", **swapped) == {"status": "applied", **swapped, "changed": False}
    assert graph(mc) == before
    assert not events_of(mc, "manager_action_requested")
    policy(mc, PEERS, "on")
    remove = {**WORKERS, "action": "remove"}
    assert tools.call("set_pair", **remove) == {"status": "applied", **remove, "changed": True}
    assert tools.call("set_pair", **remove) == {"status": "applied", **remove, "changed": False}
    assert pair(mc, "worker-a", "worker-b") is None
    assert pair(mc, "creator", "worker-a")


@needs_screen
def test_set_pair_direct_add_keeps_current_wildcard_management(mc):
    """D16: adding a direct edge must not override its existing wildcard grant with false."""
    tools = start_manager(mc)
    mcp_session(mc, "worker-a")
    edge(mc, "creator", "*")
    policy(mc, PEERS, "on")
    assert pair(mc, "creator", "worker-a") is None
    worker_a_id = mc.board()["sessions"]["worker-a"]["id"]
    view_before = tools.call("session", name="worker-a", chat_items=1)
    assert worker_a_id in json.dumps(view_before) and view_before.get("session", view_before).get("screen") is None
    args = {"a": "creator", "b": "worker-a", "action": "add"}
    assert tools.call("set_pair", **args) == {"status": "applied", **args, "changed": True}
    direct = pair(mc, "creator", "worker-a")
    assert direct and (len(direct) == 2 or direct[2]["manages"] is True), direct
    view_after = tools.call("session", name="worker-a", chat_items=1)
    assert worker_a_id in json.dumps(view_after) and view_after.get("session", view_after).get("screen") is None


@needs_screen
def test_peer_approval_replays_stable_renamed_endpoint_and_denial(mc):
    """D17/D18: separate approval kind, rename replay and no launch or denied graph edits."""
    start(mc)
    tools = peer_board(mc)
    policy(mc, PEERS, "ask")
    before = graph(mc)
    staged = tools.call("set_pair", **WORKERS)
    request_id = staged["request_id"]
    assert staged == {"status": "pending_approval", **WORKERS, "request_id": request_id}
    assert graph(mc) == before
    card = pending(mc, request_id)
    assert card["kind"] == "peer_graph"
    assert {key: card["data"][key] for key in WORKERS} == WORKERS
    renamed = cli(mc, "rename", "worker-a", "worker-renamed")
    assert renamed.returncode == 0, renamed.stderr
    mc.stop_server()
    start(mc)
    assert pending(mc, request_id)["id"] == card["id"]
    assert decide(mc, request_id, "allow") == (200, {"request_id": request_id, "status": "starting"})
    terminal(mc, request_id, "applied")
    assert pair(mc, "worker-renamed", "worker-b") and pair(mc, "worker-a", "worker-b") is None
    outcome_notice(mc, request_id, "peer_graph", "applied")
    assert decide(mc, request_id, "allow")[1]["status"] == "applied"
    another = {"a": "worker-renamed", "b": "worker-b", "action": "remove"}
    denied = tools.call("set_pair", **another)["request_id"]
    assert decide(mc, denied, "deny") == (200, {"request_id": denied, "status": "denied"})
    terminal(mc, denied, "denied")
    outcome_notice(mc, denied, "peer_graph", "denied")
    assert pair(mc, "worker-renamed", "worker-b")
    assert len(events_of(mc, "session_new")) == 4


@pytest.mark.parametrize("operation", ["start_session", "set_pair"])
@needs_screen
def test_telegram_buttons_share_approval_and_reject_unlinked_sender(tg, operation):
    """D9/D17: linked Telegram Allow/Deny and repeated opposite board decisions."""
    fake = start_linked(tg)
    if operation == "start_session":
        tools = manager(tg)
        policy(tg, START, "ask")
        args, kind, success = MINIMAL, "session_start", "started"
    else:
        tools = peer_board(tg)
        policy(tg, PEERS, "ask")
        args, kind, success = WORKERS, "peer_graph", "applied"
    for label, decision, status in (("Allow", "allow", success), ("Deny", "deny", "denied")):
        if label == "Deny":
            args = {**args, "name": "denied-worker"} if kind == "session_start" else {**args, "action": "remove"}
        prior = len(fake.delivered)
        request_id = tools.call(operation, **args)["request_id"]
        card_marker = args.get("name", args.get("a"))

        mid, _, keyboard = manager_card(fake, prior, request_id, card_marker)
        press_manager_card(tg, mid, keyboard[label], request_id, kind, decision, status)
    if kind == "session_start":
        assert "new-worker" in tg.board()["sessions"] and "denied-worker" not in tg.board()["sessions"]
    else:
        assert pair(tg, "worker-a", "worker-b")


@needs_screen
def test_start_approval_resolves_renamed_manager_peer_and_workspace(mc):
    """D10: re-resolve identities at Allow and retain original request provenance."""
    tools = start_manager(mc)
    mcp_session(mc, "peer")
    edge(mc, "creator", "peer")
    creator = stable_id(mc, "creator")
    status, original = post(mc, "/api/workspaces", {"name": "Old Reviews"})
    assert status == 200, original
    workspace = original["id"]
    policy(mc, START, "ask")
    approved = tools.call("start_session", **MINIMAL, speaks_to=["peer"], workspace=workspace)
    assert approved["status"] == "pending_approval"
    for old, new in (("creator", "renamed-creator"), ("peer", "renamed-peer")):
        result = cli(mc, "rename", old, new)
        assert result.returncode == 0, result.stderr
    assert post(mc, f"/api/workspaces/{workspace}", {"name": "New Reviews"})[0] == 200
    request_id = approved["request_id"]
    assert decide(mc, request_id, "allow") == (200, {"request_id": request_id, "status": "starting"})
    terminal(mc, request_id, "started")
    row = mc.board()["sessions"]["new-worker"]
    assert row["started_by"] == {"session_id": creator, "session_name": "creator", "mode": "ask"}
    assert pair(mc, "renamed-creator", "new-worker")
    assert pair(mc, "renamed-peer", "new-worker")
    assert pair(mc, "peer", "new-worker") is None
    [attached] = mc.get_json("/api/workspaces")
    assert (attached["id"], attached["name"], attached["sessions"]) == (workspace, "New Reviews", ["new-worker"])
    outcome_notice(mc, request_id, "session_start", "started", name="renamed-creator")


@pytest.mark.parametrize("committed", [True, False], ids=["already-created", "ambiguous"])
@needs_screen
def test_interrupted_approval_reconciles_without_second_launch(mc, committed):
    """D11: restart a fixture log after durable Allow with or without committed startup."""
    from flotilla.log import EventLog

    tools = start_manager(mc)
    policy(mc, START, "ask")
    creator = stable_id(mc, "creator")
    request_id = tools.call("start_session", **MINIMAL)["request_id"]
    mc.stop_server()
    # No serve is live in this fixture. A log left at these two interruption points
    # supplies the durable decision plus the only possible startup result.
    log = EventLog(mc.state / "flotilla.db")
    try:
        log.append({"type": "manager_action_decided", "id": request_id, "decision": "allow"})
        if committed:
            log.append(
                {
                    "type": "session_new",
                    "kind": "sdk",
                    "agent": "claude",
                    "driver": "claude",
                    "role": "worker",
                    "id": "worker-stable-id",
                    "name": "new-worker",
                    "screen": "flotilla_new-worker",
                    "dir": str(mc.home),
                    "session_id": "worker-conversation",
                    "start_request_id": request_id,
                    "started_by": {"session_id": creator, "session_name": "creator", "mode": "ask"},
                }
            )
            log.append({"type": "session_rename", "old": "new-worker", "new": "renamed-worker"})
    finally:
        log.db.close()
    start(mc)
    expected = "started" if committed else "failed"
    done = terminal(mc, request_id, expected)
    outcome_notice(mc, request_id, "session_start", expected)
    assert mc.runner_pid("new-worker") is None
    approved = [e for e in events_of(mc, "session_new") if e.get("start_request_id") == request_id]
    assert len(approved) == int(committed)
    if committed:
        assert done["session_id"] == mc.board()["sessions"]["renamed-worker"]["id"] == "worker-stable-id"
    else:
        assert "interrupt" in done["detail"].lower()
        assert "new-worker" not in mc.board()["sessions"]
    assert decide(mc, request_id, "allow")[1]["status"] == expected
