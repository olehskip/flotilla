"""Helpers for the specs/flotilla-night.md tests: sessions, the graph, cards, seeded log events (messages go through the
board MCP since round3 M13: see mcp_fixtures)."""

import json
import subprocess
from datetime import datetime, timedelta, timezone

from board_fixtures import at, parse_ts
from conftest import REPO, wait_for
from ctl_fixtures import runner_up

KINDS = "task, ack, refuse, status, blocked, done, ask, answer, info"
DEFAULT_GRAPH = {"edges": [["manager", "*"]]}


def new_session(flotilla, name=None, *extra):
    """flotilla new <name> (an SDK session over the stream-json fake); wait until its runner answers and the board shows
    it running, idle and not attached."""
    name = name or flotilla.name()
    r = flotilla.cli("new", name, *extra, timeout=60)
    assert r.returncode == 0, r.stderr
    fake = flotilla.wait_fake(f"flotilla_{name}", timeout=20)
    if fake.get("sdk"):
        assert runner_up(flotilla, fake["session_id"]), f"the runner of {name} does not answer"
    s = flotilla.wait_session(name, {"running": True, "status": "idle"})
    assert s is not None and s["running"] is True, s
    return name, fake


def edge(flotilla, a, b):
    r = flotilla.cli("graph", "add", a, b)
    assert r.returncode == 0, r.stderr


def no_default_edges(flotilla):
    """Remove the manager pair graph.json starts with."""
    for a, b in DEFAULT_GRAPH["edges"]:
        r = flotilla.cli("graph", "rm", a, b)
        assert r.returncode == 0, r.stderr


def card_add(flotilla, title, *extra, sender=None):
    r = flotilla.cli("card", "add", title, *extra, env=flotilla.env(FLOTILLA_NAME=sender))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def events_of(flotilla, type_, **match):
    return [e for e in flotilla.events() if e.get("type") == type_ and all(e.get(k) == v for k, v in match.items())]


def flotilla_messages(flotilla):
    return events_of(flotilla, "message", via="flotilla")


def without(d, *keys):
    return {k: v for k, v in d.items() if k not in keys}


def contract():
    """The speaking contract: prompts/contract-mcp.md (round3 M13 deleted the shell version, contract.md)."""
    return (REPO / "prompts" / "contract-mcp.md").read_text()


def filled_contract(name):
    return contract().replace("{name}", name)


def stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def minutes_ago(minutes: float) -> str:
    return stamp(datetime.now(timezone.utc) - timedelta(minutes=minutes))


def shift(ts: str, seconds: float) -> str:
    return at(ts, seconds)


def flotilla_message(ts, mid, sender, to, kind, text="x", card=None, re=None):
    """A message event as A2 logs it."""
    return {"ts": ts, "type": "message", "via": "flotilla", "id": mid, "from": sender, "to": to, "kind": kind,
            "card": card, "re": re, "text": text, "delivery": "inline"}


def seed_events(flotilla, events):
    """Write events.jsonl before flotilla serve starts (state 700, file 600); the server imports it into
    state/flotilla.db (round2 S2) and folds the events."""
    flotilla.state.mkdir(mode=0o700, exist_ok=True)
    flotilla.state.chmod(0o700)
    flotilla.events_path.write_text("".join(json.dumps(e) + "\n" for e in events))
    flotilla.events_path.chmod(0o600)


def flotilla_items(items):
    return {i["id"]: i for i in items if i.get("via") == "flotilla"}


def wait_get(flotilla, path, predicate, timeout=5.0):
    """Poll GET path until predicate(json) holds or the timeout passes; return the last json."""
    last = None

    def ok():
        nonlocal last
        last = flotilla.get_json(path)
        return predicate(last)
    wait_for(ok, timeout)
    return last


__all__ = ["KINDS", "DEFAULT_GRAPH", "new_session", "edge", "no_default_edges", "card_add",
           "events_of", "flotilla_messages", "without", "contract", "filled_contract", "stamp", "minutes_ago", "shift",
           "flotilla_message", "seed_events", "flotilla_items", "wait_get", "parse_ts"]
