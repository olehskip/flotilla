"""Command line for the graph, cards and board."""

import json
import os
import sqlite3
import sys
from contextlib import closing

from flotilla.cli import USAGE, parse, refuse, send
from flotilla.coordination.graph import (
    is_pair,
    load_edges,
    normalize_edges,
    pair_manages,
    save_edges,
)
from flotilla.log import fold
from flotilla.server import NAME, NAME_RULE, Config


def _usage() -> int:
    """Report a syntax error."""
    print(USAGE, file=sys.stderr)
    return 2


def run(argv: list[str], config: Config) -> int:
    """Run the command and return its exit code."""
    parsed = parse(argv)
    if parsed is None:
        return _usage()
    command, positional, options = parsed
    caller = {
        "from": os.environ.get("FLOTILLA_NAME"),
        "from_id": os.environ.get("FLOTILLA_ID"),
    }
    if command == "graph":
        return graph(config, positional)
    if command == "board":
        return send(config, {"op": "board", **caller})
    if positional == ["list"]:
        return send(config, {"op": "card_list"})
    if len(positional) != 2 or positional[0] != "add":
        return _usage()
    if not positional[1].strip():
        return refuse("empty title")
    spec = options.get("--spec")
    path = os.path.abspath(os.path.expanduser(spec)) if spec else None
    return send(
        config, {"op": "card_add", "title": positional[1], "spec": path, **caller}
    )


def graph_sessions(config: Config) -> dict:
    """Read session roles for offline graph commands without opening a writer."""
    if not config.db.exists():
        return {}
    with closing(sqlite3.connect(f"{config.db.as_uri()}?mode=ro", uri=True)) as db:
        events = db.execute(
            "SELECT event FROM events WHERE type IN ('session_new', 'session_rename', 'session_forget', "
            "'session_child_settings', 'session_role', 'manager_action_requested') ORDER BY seq"
        )
        return fold([json.loads(text) for (text,) in events])["sessions"]


def graph(config: Config, positional: list[str]) -> int:
    """Print, add, remove or change the management flag of graph.json pairs."""
    if positional and "FLOTILLA_NAME" in os.environ:
        return refuse("only the user changes the graph")
    sessions = graph_sessions(config)
    edges = load_edges(config.home, sessions)
    if not positional:
        for edge in edges:
            suffix = "" if pair_manages(edge) else " (not managed)"
            print(f"{edge[0]} <-> {edge[1]}{suffix}")
        return 0
    action, *args = positional
    if not (
        (action in ("add", "rm") and len(args) == 2)
        or (action == "manages" and len(args) == 3 and args[2] in ("on", "off"))
    ):
        return _usage()
    a, b = args[:2]
    if any(name != "*" and not NAME.fullmatch(name) for name in (a, b)):
        return refuse(f"{NAME_RULE}, or be *")
    if a == b != "*":
        return refuse("a pair needs two different sessions")
    index = next((i for i, edge in enumerate(edges) if is_pair(edge, a, b)), None)
    if action == "add":
        for party in (a, b):
            if party != "*" and sessions.get(party, {}).get("isolated"):
                return refuse(f"cannot add graph pair for isolated session {party}")
        if index is None:
            save_edges(config.home, normalize_edges([*edges, [a, b]], sessions))
        print(f"added {a} <-> {b}")
    elif index is None:
        print(f"graph.json has no edge {a} <-> {b}", file=sys.stderr)
        return 1
    else:
        if action == "rm":
            edges.pop(index)
            message = f"removed {a} <-> {b}"
        else:
            manages = args[2] == "on"
            edges[index] = [*edges[index][:2], {"manages": manages}]
            message = f"{a} <-> {b}" + ("" if manages else " (not managed)")
        save_edges(config.home, edges)
        print(message)
    return 0
