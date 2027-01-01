"""Warm reads and cache freshness on the Other pages."""

import asyncio

import pytest
from _telemetry_fixtures import session_new
from board_fixtures import at
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import flotilla_message, seed_events

from flotilla.api.messages import get_graph
from flotilla.coordination.graph import save_edges

START = "2001-01-01T00:00:00.000Z"


@pytest.fixture(autouse=True)
def isolate_memory_activity(monkeypatch, tmp_path):
    """Read only the scratch directory for external activity."""
    monkeypatch.setenv("CBM_CACHE_DIR", str(tmp_path))


class MeasuredHistory(list):
    """Count history records visited by iteration, indexed reads and slices."""

    reads = 0

    def copy(self):
        """Count a full copy even when list bypasses the iterator."""
        self.reads += len(self)
        return super().copy()

    def __iter__(self):
        """Count each visited record, including partially consumed iterators."""
        for item in super().__iter__():
            self.reads += 1
            yield item

    def __getitem__(self, key):
        """Include copies made via slices."""
        result = super().__getitem__(key)
        self.reads += len(result) if isinstance(key, slice) else 1
        return result


@pytest.fixture
def history(inproc):
    """Replay two sessions with 1001 closed messages."""
    seed_events(
        inproc,
        [session_new(name, name, START) for name in ("alpha", "beta")]
        + [
            flotilla_message(at(START, i), f"m{i}", "alpha", "beta", "info")
            | {"reply_required": False}
            for i in range(1, 1002)
        ],
    )
    inproc.start_server()
    return inproc


@pytest.mark.parametrize(
    "path",
    [
        "/api/stats",
        "/api/stats?driver=claude",
        "/api/graph?since=2001-01-01T00:01:00.100Z",
        "/api/messages?after=",
    ],
)
def test_poll_cost_excludes_history(history, path):
    """D2: Bound history reads for unchanged polls and unrelated appends."""
    log = history._server.log
    log.events = MeasuredHistory(log.events)
    log.flotilla_messages = MeasuredHistory(log.flotilla_messages)
    expected = history.get_json(path)
    if "after=" in path:
        path += expected["cursor"]
        expected = {"items": [], "cursor": expected["cursor"]}
    for poll in range(2):
        if poll:
            log.append(
                {"type": "session_summary", "session": "alpha", "text": "Updated"}
            )
            path = path.replace("00.100Z", "00.200Z")
        log.events.reads = log.flotilla_messages.reads = 0
        assert history.get_json(path) == expected
        assert log.events.reads < len(log.events)
        assert log.flotilla_messages.reads < len(log.flotilla_messages)


def test_cursor_limits_and_changes(history):
    """D3: Keep the newest messages and send changes since a known cursor."""
    path = "/api/messages"
    assert [m["id"] for m in history.get_json(path)] == [
        f"m{i}" for i in range(1001, 801, -1)
    ]
    assert history.get_json(path + "?limit=0") == []
    first = history.get_json(path + "?limit=1001&after=unknown")
    assert [m["id"] for m in first["items"]] == [f"m{i}" for i in range(1001, 1, -1)]
    poll = path + "?limit=1001&after=" + first["cursor"]
    assert history.get_json(poll)["items"] == []
    history._server.log.append(
        flotilla_message(at(START, 1002), "m1002", "alpha", "beta", "ask")
    )
    assert [m["id"] for m in history.get_json(poll)["items"]] == ["m1002"]
    assert history.http(path + "?workspace=unknown")[0] == 404
    assert history.http(path + "?state=unknown")[0] == 422


def test_graph_keeps_old_debt_and_refreshes_permissions(inproc):
    """D4: Moving a boundary changes traffic only, and graph edits invalidate permissions."""
    seed_events(
        inproc,
        [
            session_new("alpha", "a", START),
            session_new("beta", "b", START),
            flotilla_message(at(START, 1), "m1", "alpha", "beta", "ask"),
            flotilla_message(at(START, 2), "m2", "alpha", "beta", "info")
            | {"reply_required": False},
        ],
    )
    inproc.start_server()
    save_edges(inproc.home, [])
    path = "/api/graph?since="
    for second, allowed, count in [(2, False, 1), (3, False, 0), (3, True, 0)]:
        if allowed:
            save_edges(inproc.home, [["alpha", "beta"]])
        (edge,) = inproc.get_json(path + at(START, second))["edges"]
        assert (edge["count"], edge["open"], edge["overdue"], edge["allowed"]) == (
            count,
            1,
            1,
            allowed,
        )


def test_stats_refresh_on_message_and_run(inproc):
    """D5: Warm daily and activity totals include new records."""
    inproc.start_server()
    sid = inproc.add_session("alpha")
    path = "/api/stats?days=1"
    before = inproc.get_json(path)
    assert before["days"][0]["messages"] == 0
    log = inproc._server.log
    event = flotilla_message(START, "m1", "alpha", "beta", "info")
    del event["ts"]
    log.append(event)
    log.append(
        {
            "type": "run_track",
            "id": "r1",
            "session": sid,
            "name": "sample",
            "log": str(inproc.base / "sample.log"),
            "pid": None,
            "stall_minutes": 15,
        }
    )
    after = inproc.get_json(path)
    assert after["days"][0]["messages"] == 1
    assert {row["name"]: row["count"] for row in after["activity"]}[
        "Runs registered"
    ] == 1
    assert len(inproc.get_json("/api/stats?days=366")["days"]) == 366
    assert inproc.http("/api/stats?days=0")[0] == 422


def test_cold_graph_during_rename(inproc):
    """D4: A concurrent rename must not mix old edges with new session names."""
    inproc.start_server()
    log = inproc._server.log
    for name in ("alpha", "beta"):
        log.track(session_new(name, name, START))
    log.track(
        flotilla_message(START, "m1", "alpha", "beta", "info")
        | {"reply_required": False}
    )
    for i in range(5000):
        log.track(
            {
                "type": "message",
                "via": "user",
                "ts": START,
                "text": "test",
                "to": "beta",
                "id": str(i),
            }
        )

    async def read_graphs():
        """Queue a rename while the cold read builds its snapshot."""
        asyncio.get_running_loop().call_soon(
            log.track,
            {
                "type": "session_rename",
                "old": "alpha",
                "new": "renamed",
                "ts": at(START, 1),
            },
        )
        first = await get_graph(agents=0, since=None)
        await asyncio.sleep(0)
        return first, await get_graph(agents=0, since=None)

    first, second = asyncio.run(read_graphs())
    for graph in (first, second):
        (edge,) = graph["edges"]
        assert edge["from"] in ("alpha", "renamed")
        assert edge["to"] == "beta"
        assert {node["id"]: node["flotilla"] for node in graph["nodes"]} == {
            edge["from"]: True,
            "beta": True,
        }
    assert second["edges"][0]["from"] == "renamed"
