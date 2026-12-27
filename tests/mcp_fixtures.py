"""Helpers for the board tool tests (specs/flotilla-round3.md M, as round 4 D4 and sdk-only DR3 change them): every
session is an SDK session whose runner holds the board tools in-process, and the SDK fake (tests/sdk_fake.py) calls
them the way Claude does. `flotilla mcp-tools`, the stdio server for other drivers, is tested in test_r3_mcp.py.
"""

import json
import re

import ctl_fixtures
import pytest
from ctl_fixtures import cli, events_of


class ToolError(Exception):
    """A tool call that came back with isError; the message is the error text."""


@pytest.fixture
def mc(ctl):
    """The ctl flotilla (its sessions are SDK sessions over the stream-json fake, whose runner holds the board tools
    in-process, round 4 D4 / sdk-only DR3)."""
    return ctl


# ---- sessions that use the board tools (in-process in the runner, called by the fake claude)

class SdkTools:
    """The board tools of one SDK session, called the way Claude calls them: the fake claude sends tools/call to the
    runner's in-process MCP server "flotilla" (tests/sdk_fake.py op "call")."""

    def __init__(self, flotilla, sid):
        self.flotilla, self.sid = flotilla, sid

    def call_raw(self, tool, arguments=None, timeout=20.0):
        return self.flotilla.sdk_op(self.sid, {"op": "call", "name": tool, "arguments": arguments or {}},
                                    timeout=timeout)

    def call(self, tool, /, **arguments):
        """The tool's value (its text parsed as JSON when it is JSON); raises ToolError with the text on an error."""
        response = self.call_raw(tool, arguments)
        assert "result" in response, response
        res = response["result"]
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise ToolError(text)
        sc = res.get("structuredContent")
        if sc is not None:
            return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
        try:
            return json.loads(text)
        except ValueError:
            return text

    def tool_names(self):
        response = self.flotilla.sdk_op(self.sid, {"op": "tools"})
        return sorted(t["name"] for t in response["result"]["tools"])

    def close(self):
        pass


def new_mcp(flotilla, name=None, *extra, env=None):
    """flotilla new <name>: an SDK session; wait until its runner answers and it is idle."""
    from ctl_fixtures import runner_up
    n = name or flotilla.name()
    r = cli(flotilla, "new", n, *extra, timeout=60, **(env or {}))
    assert r.returncode == 0, r.stderr
    fake = flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    assert fake.get("sdk") and runner_up(flotilla, fake["session_id"]), f"{n} is not an SDK session with a runner"
    s = flotilla.wait_session(n, {"running": True, "status": "idle"})
    assert s and s["status"] == "idle", s
    return n, fake


def connect(flotilla, n, screen=None):
    """The board tools of session n (the SDK fake started in its screen)."""
    sid = flotilla.sdk_sid(screen or f"flotilla_{n}")
    assert sid, f"{n} has no SDK session"
    return SdkTools(flotilla, sid)


def mcp_session(flotilla, name=None, *extra):
    """A new SDK session and its board tools: (name, fake info, tools)."""
    n, fake = new_mcp(flotilla, name, *extra)
    return n, fake, connect(flotilla, n)


def stable_id(flotilla, n):
    ids = [e.get("id") for e in events_of(flotilla, "session_new") if e["name"] == n]
    assert ids and ids[-1], ids
    return ids[-1]


def say(client, to=None, kind="info", text="", re=None):
    """One message through the MCP tools, as `flotilla say <to> <kind> [text] [--re <id>]` was: info is tell, ask is
    ask, answer, ack and refuse reply to re. Use an explicit confirmation for historic actionable info tests.
    Returns {"id", "delivery"}; a refusal raises ToolError(reason)."""
    if kind == "info":
        return client.call("tell", to=to, text=text, require_ack=True)
    if kind == "ask":
        return client.call("ask", to=to, question=text)
    if kind == "answer":
        return client.call("answer", id=re, text=text)
    if kind == "ack":
        return client.call("ack", id=re, text=text)
    if kind == "refuse":
        return client.call("refuse", id=re, reason=text)
    raise ValueError(f"no MCP tool for kind {kind}")


def refusal(fn, *args, **kwargs):
    """The ToolError text of a call that must be refused (None if it was not)."""
    try:
        fn(*args, **kwargs)
    except ToolError as e:
        return str(e)
    return None


def peer_block(sender, kind, mid, text, *, reply_required=None):
    """Format the peer block with the reply intent of a modern send if present."""
    intent = (
        "" if reply_required is None else f' reply_required="{str(reply_required).lower()}"'
    )
    return f'<flotilla-peer from="{sender}" kind="{kind}" id="{mid}"{intent}>{text}</flotilla-peer>'


def message_lines(flotilla, screen):
    """The user messages the agent in this screen got, without the alert blocks (round 3 M5/M12, round 4 D3)."""
    return [ln for ln in ctl_fixtures.lines(flotilla, screen) if not ln.startswith("<flotilla-alert")]


def alert_lines(flotilla, screen, kind):
    """The alert blocks of this kind the agent in this screen got, also those batched with other kinds ("graph,summary")."""
    found = []
    for ln in ctl_fixtures.lines(flotilla, screen):
        m = re.match(r'<flotilla-alert kind="([^"]*)"', ln)
        if m and kind in m.group(1).split(","):
            found.append(ln)
    return found
