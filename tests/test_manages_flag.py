"""Management flags on graph pairs through the board, CLI and manager tools."""

from contextlib import closing

from conftest import needs_screen
from ctl_fixtures import json_body, new_idle, post, start
from flotilla.coordination.tool_ops import managed_sessions
from mcp_fixtures import connect, mcp_session, refusal
from test_graph_edit import read_graph, write_graph
from test_manager_scope import sessions_of, texts_of
from test_undirected_graph import make_server

pytestmark = needs_screen
EDGES = "/api/graph/edges"


def pair_of(mc, a, b):
    """Return one stored pair regardless of the order of its endpoints."""
    return next(row for row in read_graph(mc.home)["edges"] if set(row[:2]) == {a, b})


def test_legacy_pairs_use_manager_defaults(mc):
    """legacy peers remain reachable while implementer and other managers default off."""
    start(mc)
    _, _, manager = mcp_session(mc, "lead", "--role", "manager")
    new_idle(mc, name="implementer")
    new_idle(mc, "--role", "manager", name="other-manager")
    new_idle(mc, name="worker")
    write_graph(mc.home, [["lead", "implementer"], ["other-manager", "lead"], ["worker", "lead"]])

    assert set(manager.call("whoami")["speaks_to"]) == {"implementer", "other-manager", "worker"}
    assert sessions_of(manager.call("board")) == {"lead", "worker"}


def test_explicit_false_pair_keeps_messaging_but_excludes_managed_access(mc):
    """manage=false does not revoke messaging or grant the manager tool scope."""
    start(mc)
    _, _, manager = mcp_session(mc, "lead", "--role", "manager")
    new_idle(mc, name="worker")
    new_idle(mc, name="observer")
    write_graph(mc.home, [["lead", "worker", {"manages": False}], ["worker", "observer"]])

    assert refusal(manager.call, "tell", to="worker", text="Direct message to the worker") is None
    assert "worker" in manager.call("whoami")["speaks_to"]
    connect(mc, "worker").call("tell", to="observer", text="Private worker conversation")
    assert set(texts_of(manager.call("messages"))) == {"Direct message to the worker"}
    assert sessions_of(manager.call("board")) == {"lead"}
    assert "is not a session you manage" in (refusal(manager.call, "session", name="worker") or "")
    assert "is not a session you manage" in (
        refusal(manager.call, "task", to="worker", card_title="A task", text="Work on the fixture") or ""
    )


def test_api_default_false_is_stored_and_patch_restores_scope(mc):
    """POST stores the default exclusion and reverse-order PATCH opts the peer in."""
    start(mc)
    _, _, manager = mcp_session(mc, "lead", "--role", "manager")
    new_idle(mc, name="implementer")
    write_graph(mc.home, [])
    status, body = post(mc, EDGES, {"a": "implementer", "b": "lead"})
    assert status == 200 and body["added"] is True, body
    assert pair_of(mc, "implementer", "lead")[2:] == [{"manages": False}]
    assert sessions_of(manager.call("board")) == {"lead"}

    status, _, body = mc.request(
        "PATCH", EDGES, {"a": "lead", "b": "implementer", "manages": True},
        headers={"Origin": mc.origin, "Content-Type": "application/json"},
    )
    assert status == 200, json_body(body)
    assert sessions_of(manager.call("board")) == {"lead", "implementer"}
    assert mc.stop_server() == 0
    start(mc)
    assert sessions_of(manager.call("board")) == {"lead", "implementer"}


def test_cli_can_toggle_a_pair_without_removing_messaging(mc):
    """graph manages off/on changes manager scope and graph output."""
    start(mc)
    _, _, manager = mcp_session(mc, "lead", "--role", "manager")
    new_idle(mc, name="worker")
    write_graph(mc.home, [["lead", "worker"]])
    for flag, expected in (("off", {"lead"}), ("on", {"lead", "worker"})):
        result = mc.cli("graph", "manages", "lead", "worker", flag)
        assert result.returncode == 0, result.stderr
        assert ("(not managed)" in mc.cli("graph").stdout) == (flag == "off")
        assert sessions_of(manager.call("board")) == expected
        assert "worker" in manager.call("whoami")["speaks_to"]


def test_manager_wildcard_still_defaults_to_managing_everyone(mc):
    """a legacy manager wildcard still grants all-session management."""
    start(mc)
    _, _, manager = mcp_session(mc, "lead", "--role", "manager")
    new_idle(mc, name="implementer")
    new_idle(mc, "--role", "manager", name="other-manager")
    write_graph(mc.home, [["lead", "*"]])
    assert sessions_of(manager.call("board")) == {"lead", "implementer", "other-manager"}


def test_manager_worker_default_stays_on_after_peer_becomes_manager(mc, tmp_path):
    """true is chosen at add time and is retained when the peer has a new role."""
    start(mc)
    _, _, manager = mcp_session(mc, "lead", "--role", "manager")
    new_idle(mc, name="worker")
    write_graph(mc.home, [])
    status, result = post(mc, EDGES, {"a": "lead", "b": "worker"})
    assert status == 200 and result["added"] is True, result
    assert pair_of(mc, "lead", "worker")[2:] == [{"manages": True}]
    assert sessions_of(manager.call("board")) == {"lead", "worker"}

    graph = read_graph(mc.home)
    reader = tmp_path / "role-change"
    reader.mkdir()
    server = make_server(reader, ["lead", "worker"], graph["edges"])
    with closing(server.log.db):
        server.log.board["sessions"]["lead"]["role"] = "manager"
        server.log.board["sessions"]["worker"]["role"] = "manager"
        assert set(managed_sessions(server, "lead")) == {"worker"}
