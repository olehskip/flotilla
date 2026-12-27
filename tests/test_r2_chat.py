"""specs/flotilla-round2.md C1: chat tool items carry result_ts."""

from board_fixtures import at
from conftest import needs_screen, wait_for
from ctl_fixtures import assistant, new_idle, now_ts, result, start

pytestmark = needs_screen


def tools(flotilla, n, want=None):
    """(id, result_ts) of the chat's tool items; with want, first wait up to 5 s for it."""
    if want is not None:
        wait_for(lambda: tools(flotilla, n) == want, 5)
    items = flotilla.get_json(f"/api/sessions/{n}/chat")["items"]
    return [(i["id"], i.get("result_ts", "missing")) for i in items if i["kind"] == "tool"]


def test_result_ts_null_until_result_then_its_record_ts(ctl):
    """C1: a tool item without a result has result_ts null; once the result arrives, result_ts is the timestamp of
    the record holding the result (not the tool call's)."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        assistant(at(t0, 1), "a1", [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": "sleep 7"}}])])
    assert tools(ctl, n, [("u1", None)]) == [("u1", None)]
    ctl.fake_append(f"flotilla_{n}", [result(at(t0, 8.25), "u1", "done")])
    assert tools(ctl, n, [("u1", at(t0, 8.25))]) == [("u1", at(t0, 8.25))]


def test_result_ts_per_tool_in_parallel_calls(ctl):
    """C1: three tool calls in one message whose results arrive in separate records get each its own result_ts; the
    one still open has null."""
    start(ctl)
    n, _ = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        assistant(at(t0, 1), "a1", [{"type": "tool_use", "id": "u1", "name": "Read", "input": {"file_path": "/a"}},
                                    {"type": "tool_use", "id": "u2", "name": "Read", "input": {"file_path": "/b"}},
                                    {"type": "tool_use", "id": "u3", "name": "Read", "input": {"file_path": "/c"}}]),
        result(at(t0, 3), "u2", "b"),
        result(at(t0, 5), "u1", "a"),
    ])
    want = [("u1", at(t0, 5)), ("u2", at(t0, 3)), ("u3", None)]
    assert tools(ctl, n, want) == want
