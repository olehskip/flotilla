"""Initial session summaries through the board API and CLI."""

from conftest import needs_screen
from ctl_fixtures import cli, post, start, strip_ts
from mcp_fixtures import connect
from test_graph_edit import write_graph

pytestmark = needs_screen


def test_new_session_rows_store_separate_summaries_and_replay(mc):
    """each summary is a session_summary after session_new and survives replay."""
    start(mc)
    a, b = mc.name(), mc.name()
    summaries = {a: "Owns the parser.\n\nReport unexpected tokens.", b: "Owns the lexer."}
    status, rows = post(
        mc, "/api/sessions",
        {"sessions": [{"name": name, "summary": summary} for name, summary in summaries.items()]},
        timeout=30,
    )
    assert status == 200 and [(row["name"], row["ok"]) for row in rows] == [(a, True), (b, True)]
    assert {name: mc.board()["sessions"][name]["summary"] for name in summaries} == summaries

    events = mc.events()
    for name, summary in summaries.items():
        index = next(i for i, event in enumerate(events) if event["type"] == "session_new" and event["name"] == name)
        assert strip_ts(events[index + 1]) == {
            "type": "session_summary", "session": events[index]["id"], "text": summary,
        }

    assert mc.stop_server() == 0
    start(mc)
    assert {name: mc.board()["sessions"][name]["summary"] for name in summaries} == summaries


def test_new_cli_summary_is_visible_to_whoami(mc):
    """a CLI-created session can read its own multiline summary."""
    start(mc)
    name = mc.name()
    text = "Owns the parser.\nReport malformed input."
    result = cli(mc, "new", name, "--summary", text, timeout=60)
    assert result.returncode == 0, result.stderr
    mc.wait_fake(f"flotilla_{name}", timeout=20)
    who = connect(mc, name).call("whoami")
    assert (who["name"], who["summary"]) == (name, text)


def test_api_summary_over_editor_limit_does_not_create_session(ctl):
    """a creation summary uses the existing 2000-character limit."""
    start(ctl)
    name = ctl.name()
    status, body = post(
        ctl, "/api/sessions", {"sessions": [{"name": name, "summary": "x" * 2001}]}, timeout=30,
    )
    assert status >= 400 or not body[0]["ok"], (status, body)
    assert name not in ctl.board()["sessions"]
    assert not any(event["type"] == "session_new" and event["name"] == name for event in ctl.events())


def test_invalid_unicode_summary_refuses_only_its_row_before_creation(ctl):
    """a lone surrogate is refused before creating a session or its graph pair."""
    before = write_graph(ctl.home, [["manager", "*"]])
    start(ctl)
    invalid, valid = ctl.name(), ctl.name()
    graph = ctl.home / "graph.json"
    status, rows = post(
        ctl, "/api/sessions",
        {"sessions": [
            {"name": invalid, "summary": "bad\ud800text", "speaks_to": ["*"]},
            {"name": valid},
        ]},
        timeout=30,
    )
    assert status == 200 and [(row["name"], row["ok"]) for row in rows] == [(invalid, False), (valid, True)]
    assert {name for name in ctl.board()["sessions"] if name in (invalid, valid)} == {valid}
    assert [event["name"] for event in ctl.events() if event["type"] == "session_new"] == [valid]
    assert not (ctl.home / "sessions" / invalid).exists()
    assert graph.read_bytes() == before

    status, rows = post(ctl, "/api/sessions", {"sessions": [{"name": invalid}]}, timeout=30)
    assert status == 200 and [(row["name"], row["ok"]) for row in rows] == [(invalid, True)]
