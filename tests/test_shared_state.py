"""Test shared UI state events, the API, frontend wiring and documentation."""

import json
import re
import sqlite3
import tempfile
import time
from pathlib import Path

import pytest
from _telemetry_fixtures import events
from conftest import REPO
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st

from flotilla import R
from flotilla.api import ui_state as ui_state_api
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.log import NAME_FIELDS, EventLog, apply, empty_board
from flotilla.server import Config, Server

AUTH = ("flotilla", "pw")
ORIGIN_HEADERS = {"Origin": "http://testserver"}

FRONTEND = REPO / "frontend"

SHARED_KEYS = (
    "tabs",
    "recent_sessions",
    "thinking",
    "sessions_sort",
    "session_details",
    "panes",
    "workspace_blocks",
    "starred_layout",
    "starred_density",
    "starred_seen",
)


PW_HASH = hash_password("pw") + "\n"


def make_ui_state_app(home_root: Path) -> tuple[Server, TestClient, Config]:
    """Create an isolated Server + FastAPI TestClient with thread-safe SQLite connection."""
    home = home_root / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = home_root / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = home_root / "harness.md"
    harness.write_text("rules\n")
    dist = home_root / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>")

    cfg = Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1", frontend_dist=dist)
    server = Server(cfg)
    server.log.db.close()
    server.log.db = sqlite3.connect(cfg.state / "flotilla.db", check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    server.log.db.execute("PRAGMA journal_mode=WAL")
    server.log.db.execute("PRAGMA synchronous=NORMAL")

    passwd = cfg.state / "passwd"
    passwd.write_text(PW_HASH)
    passwd.chmod(0o600)

    R.flotilla = server
    client = TestClient(create_app(passwd, dist))
    return server, client, cfg


@pytest.fixture
def ui_app(tmp_path, monkeypatch):
    old = getattr(R, "flotilla", None)
    server, client, cfg = make_ui_state_app(tmp_path)
    try:
        yield server, client, cfg
    finally:
        server.log.db.close()
        monkeypatch.undo()
        R.flotilla = old


def put_ui(client: TestClient, payload: dict | bytes, *, auth=AUTH, headers=None):
    """Send a UI update, preserving raw bytes for boundary and malformed requests."""
    hdrs = dict(ORIGIN_HEADERS if headers is None else headers)
    if isinstance(payload, bytes):
        hdrs["Content-Type"] = "application/json"
        return client.put("/api/ui-state", auth=auth, headers=hdrs, content=payload)
    return client.put("/api/ui-state", auth=auth, headers=hdrs, json=payload)


def write_ui(client, state, **options):
    """Require a successful write and return the full response."""
    response = put_ui(client, {"state": state, **options})
    assert response.status_code == 200, response.text
    return response.json()


def test_d1_empty_board_name_fields_and_initial_get(ui_app):
    """D1: empty_board()['ui_state'] and ['ui_state_revs'] are {}, NAME_FIELDS['ui_state'] is (), and GET /api/ui-state returns 200 {'state': {}, 'revs': {}}."""
    assert NAME_FIELDS.get("ui_state") == ()
    board = empty_board()
    assert board.get("ui_state") == {}
    assert board.get("ui_state_revs") == {}

    _, client, _ = ui_app
    resp = client.get("/api/ui-state", auth=AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"state": {}, "revs": {}}


def test_d1_apply_folds_ui_state_events():
    """D1: apply(board, event) merges partial ui_state keys, increments ui_state_revs per updated key, and overwrites deterministically."""
    board = empty_board()

    def fold(ts, **state):
        apply(board, {"ts": ts, "type": "ui_state", "state": state})

    fold("2026-11-26T20:00:00.000Z", thinking="full", sessions_sort="-cost")
    assert board["ui_state"] == {"thinking": "full", "sessions_sort": "-cost"}
    assert board["ui_state_revs"] == {"thinking": 1, "sessions_sort": 1}

    fold("2026-11-26T20:00:01.000Z", thinking="off", starred_layout="rows")
    assert board["ui_state"] == {"thinking": "off", "sessions_sort": "-cost", "starred_layout": "rows"}
    assert board["ui_state_revs"] == {"thinking": 2, "sessions_sort": 1, "starred_layout": 1}


def test_d2_partial_put_merges_revs_and_logs_ui_state_events(ui_app):
    """D2: partial PUT /api/ui-state merges with existing keys, bumps per-key revs, respects matching base_revs, and logs ui_state events."""
    server, client, _ = ui_app

    initial = {"thinking": "full", "sessions_sort": "-cost"}
    assert write_ui(client, initial) == {"state": initial, "revs": {"thinking": 1, "sessions_sort": 1}}
    logged = events(server, "ui_state")
    assert len(logged) == 1
    assert logged[0]["type"] == "ui_state"
    assert isinstance(logged[0]["ts"], str) and logged[0]["ts"].endswith("Z")
    assert logged[0]["state"] == initial

    state, revs = ({"thinking": "off", "sessions_sort": "-cost"}, {"thinking": 2, "sessions_sort": 1})
    expected = {"state": state, "revs": revs}
    assert write_ui(client, {"thinking": "off"}, base_revs={"thinking": 1}) == expected
    logged = events(server, "ui_state")
    assert len(logged) == 2
    assert logged[1]["state"] == {"thinking": "off"}
    got = client.get("/api/ui-state", auth=AUTH)
    assert got.status_code == 200
    assert got.json() == expected
    assert server.log.board["ui_state"] == state
    assert server.log.board["ui_state_revs"] == revs


def test_d2_stale_base_revs_returns_409_conflict_and_logs_nothing(ui_app):
    """D2: both stale and missing revisions conflict without writing."""
    server, client, _ = ui_app
    write_ui(client, {"thinking": "full", "sessions_sort": "-cost"})
    write_ui(client, {"thinking": "off"}, base_revs={"thinking": 1})
    before_events = len(events(server, "ui_state"))
    for patch, base in (({"thinking": "short"}, {"thinking": 1}), ({"thinking": "short", "sessions_sort": "name"}, {})):
        conflict = put_ui(client, {"state": patch, "base_revs": base})
        assert conflict.status_code == 409, conflict.text
        body = conflict.json()
        assert isinstance(body["detail"], str) and body["detail"]
        assert body["state"] == {"thinking": "off", "sessions_sort": "-cost"}
        assert body["revs"] == {"thinking": 2, "sessions_sort": 1}
        assert isinstance(body["conflicts"], list) and sorted(body["conflicts"]) == sorted(patch)
        assert len(events(server, "ui_state")) == before_events

    # Updating a new key with base_revs={key: 0} succeeds even if another untouched key in base_revs differs
    result = write_ui(client, {"starred_layout": "rows"}, base_revs={"starred_layout": 0, "thinking": 1})
    assert result["revs"] == {"thinking": 2, "sessions_sort": 1, "starred_layout": 1}


def test_d3_dedup_identical_empty_and_strict_type_equality(ui_app):
    """D3: identical or empty PUT logs 0 events and keeps revs unchanged; partial unchanged sibling is omitted; True vs 1 and 1 vs 1.0 are distinct."""
    server, client, _ = ui_app

    initial = {"thinking": "off", "starred_seen": {"s": 1}}
    write_ui(client, initial)
    assert len(events(server, "ui_state")) == 1
    for patch in ({"thinking": "off"}, {}):
        assert write_ui(client, patch) == {"state": initial, "revs": {"thinking": 1, "starred_seen": 1}}
        assert len(events(server, "ui_state")) == 1
    assert write_ui(client, {"thinking": "off", "starred_layout": "rows"}) == {
        "state": {**initial, "starred_layout": "rows"},
        "revs": {"thinking": 1, "starred_seen": 1, "starred_layout": 1},
    }
    assert len(events(server, "ui_state")) == 2
    assert events(server, "ui_state")[1]["state"] == {"starred_layout": "rows"}

    # int 1 vs float 1.0 are not treated as equal
    r_float = put_ui(client, {"state": {"starred_seen": {"s": 1.0}}})
    assert r_float.status_code == 200
    assert r_float.json()["revs"]["starred_seen"] == 2
    assert len(events(server, "ui_state")) == 3
    assert type(server.log.board["ui_state"]["starred_seen"]["s"]) is float

    # bool True vs int 1 are not treated as equal even if board holds legacy/preexisting int 1
    server.log.append({"ts": "2026-11-26T20:01:00.000Z", "type": "ui_state", "state": {"session_details": 1}})
    count_before = len(events(server, "ui_state"))
    r_bool = put_ui(client, {"state": {"session_details": True}})
    assert r_bool.status_code == 200
    assert len(events(server, "ui_state")) == count_before + 1
    assert type(server.log.board["ui_state"]["session_details"]) is bool
    assert server.log.board["ui_state"]["session_details"] is True
    assert r_bool.json()["revs"]["session_details"] == 2


def test_d4_auth_and_origin_enforcement(ui_app):
    """D4: unauthenticated GET/PUT return 401; cross-origin PUT returns 403."""
    _, client, _ = ui_app

    assert client.get("/api/ui-state").status_code == 401
    assert client.put("/api/ui-state", headers=ORIGIN_HEADERS, json={"state": {}}).status_code == 401
    cross_origin = put_ui(client, {"state": {"thinking": "off"}}, headers={"Origin": "http://evil.example"})
    assert cross_origin.status_code == 403


def test_d4_body_size_limit_256kib(ui_app):
    """D4: PUT body <= 262144 bytes succeeds; > 262144 bytes returns 413 and logs no event."""
    assert ui_state_api.MAX_BODY_BYTES == 262144
    server, client, _ = ui_app

    prefix = b'{"state":{"sessions_sort":"a"}'
    for size, status in ((262144, 200), (262145, 413)):
        body = prefix.ljust(size - 1) + b"}"
        assert len(body) == size
        response = put_ui(client, body)
        assert response.status_code == status, response.text
        assert len(events(server, "ui_state")) == 1
    assert server.log.board["ui_state"] == {"sessions_sort": "a"}


@pytest.mark.parametrize("key,status", [("session_tabs", 200), ("tabs", 422)])
def test_d4_empty_tab_list(ui_app, key, status):
    """D4 (N6 and N10): only session_tabs accepts an empty list."""
    server, client, _ = ui_app
    before_events = len(events(server, "ui_state"))
    empty = {"tabs": [], "closed": []}
    response = put_ui(client, {"state": {key: empty}})
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["state"][key] == empty
    else:
        assert len(events(server, "ui_state")) == before_events
        assert key not in server.log.board["ui_state"]


@pytest.mark.parametrize(
    "raw_or_json",
    [
        b"not json",
        {},
        {"seed": True},
        {"state": {}, "extra": 1},
        {"state": []},
        {"state": "x"},
        {"state": None},
        {"state": {}, "seed": 1},
        {"state": {}, "seed": "true"},
        {"state": {}, "seed": None},
        {"state": {}, "base_revs": {"unknown": 1}},
        {"state": {}, "base_revs": {"notify": 1}},
        {"state": {}, "base_revs": {"thinking": True}},
        {"state": {}, "base_revs": {"thinking": -1}},
        {"state": {}, "base_revs": {"thinking": "1"}},
        {"state": {}, "base_revs": {"thinking": 1.5}},
        {"state": {}, "base_revs": []},
        {"state": {"unknown": 1}},
        {"state": {"notify": {}}},
        {"state": {"thinking": None}},
        {"state": {"tabs": None}},
        {"state": {"recent_sessions": None}},
        {"state": {"session_details": None}},
        {"state": {"panes": None}},
        {"state": {"workspace_blocks": None}},
        {"state": {"starred_layout": None}},
        {"state": {"starred_density": None}},
        {"state": {"starred_seen": None}},
        {"state": {"thinking": "loud"}},
        {"state": {"thinking": 1}},
        {"state": {"session_details": 1}},
        {"state": {"session_details": "true"}},
        {"state": {"sessions_sort": ""}},
        {"state": {"sessions_sort": "x" * 65}},
        {"state": {"sessions_sort": 1}},
        {"state": {"tabs": {"tabs": [{"id": "t1", "url": "/sessions", "pinned": True, "from": None}]}}},
        {"state": {"tabs": {"tabs": [{"id": "", "url": "/sessions", "pinned": True, "from": None}], "closed": []}}},
        {"state": {"tabs": {"tabs": [{"id": "t1", "url": "sessions", "pinned": True, "from": None}], "closed": []}}},
        {"state": {"tabs": {"tabs": [{"id": "t1", "url": "/sessions", "pinned": True, "from": "home"}], "closed": []}}},
        {
            "state": {
                "tabs": {
                    "tabs": [{"id": "t1", "url": "/sessions", "pinned": True, "from": None, "used": 1}],
                    "closed": [],
                }
            }
        },
        {"state": {"tabs": {"tabs": [{"id": "t1", "url": "/sessions", "pinned": 1, "from": None}], "closed": []}}},
        {
            "state": {
                "tabs": {
                    "tabs": [{"id": "t1", "url": "/sessions", "pinned": True, "from": None, "extra": 1}],
                    "closed": [],
                }
            }
        },
        {
            "state": {
                "tabs": {
                    "tabs": [{"id": "t1", "url": "/sessions", "pinned": True, "from": None}],
                    "closed": [{"url": "overview", "from": None}],
                }
            }
        },
        {
            "state": {
                "tabs": {
                    "tabs": [{"id": "t1", "url": "/sessions", "pinned": True, "from": None}],
                    "closed": [{"url": "/overview", "from": None, "extra": 1}],
                }
            }
        },
        {"state": {"recent_sessions": [f"s{i}" for i in range(31)]}},
        {"state": {"recent_sessions": [""]}},
        {"state": {"recent_sessions": [1]}},
        {"state": {"starred_seen": {"s": True}}},
        {"state": {"starred_seen": {"s": -1}}},
        {"state": {"starred_layout": "grid"}},
        {"state": {"starred_density": "dense"}},
        {"state": {"workspace_blocks": {"w:sessions": 1}}},
        {"state": {"panes": {"s": {"tab": "bad", "strips": {"doing": True, "notes": False}}}}},
        {"state": {"panes": {"s": {"tab": "chat"}}}},
        {"state": {"panes": {"s": {"tab": "chat", "strips": {"doing": 1, "notes": False}}}}},
        {"state": {"panes": {"s": {"tab": "chat", "strips": {"doing": True, "notes": False}, "collapsed": "yes"}}}},
        {"state": {"panes": {"s": {"tab": "chat", "strips": {"doing": True, "notes": False}, "extra": True}}}},
    ],
)
def test_d4_invalid_bodies_return_422_and_leave_state_unchanged(ui_app, raw_or_json):
    """D4: invalid PUT payloads return 422, leave board['ui_state'] unchanged, and log no event."""
    server, client, _ = ui_app
    assert put_ui(client, {"state": {"thinking": "short"}}).status_code == 200
    before_events = len(events(server, "ui_state"))

    resp = put_ui(client, raw_or_json)
    assert resp.status_code == 422, f"expected 422 for {raw_or_json!r}, got {resp.status_code}: {resp.text}"
    assert len(events(server, "ui_state")) == before_events
    assert server.log.board["ui_state"] == {"thinking": "short"}


def test_d4_valid_full_payload_all_10_keys(ui_app):
    """D4: valid full payload covering all 10 shared keys (including nullable sessions_sort, no used in TabEntry) roundtrips cleanly with revs."""
    _, client, _ = ui_app
    full = {
        "tabs": {
            "tabs": [
                {"id": "t1", "url": "/sessions", "pinned": True, "from": None},
                {"id": "t2", "url": "/sessions/alpha", "pinned": False, "from": "/sessions"},
            ],
            "closed": [{"url": "/overview", "from": "/sessions"}],
        },
        "recent_sessions": ["alpha", "beta"],
        "thinking": "full",
        "sessions_sort": None,
        "session_details": True,
        "panes": {
            "alpha": {"tab": "chat", "strips": {"doing": True, "notes": False}},
            "beta": {"tab": "notes", "strips": {"doing": False, "notes": True}, "collapsed": True},
        },
        "workspace_blocks": {"w1:sessions": True, "w1:notes": False},
        "starred_layout": "rows",
        "starred_density": "compact",
        "starred_seen": {"alpha": 12, "beta": 3.5},
    }
    expected_revs = {k: 1 for k in full}
    resp = put_ui(client, {"state": full})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"state": full, "revs": expected_revs}
    assert client.get("/api/ui-state", auth=AUTH).json() == {"state": full, "revs": expected_revs}


def test_d5_restart_persistence_and_replay_at(ui_app):
    """D5: ui_state and ui_state_revs survive EventLog/Server reopen, ?at= replays exact timestamp boundaries, and invalid ?at= returns 422."""
    server, client, cfg = ui_app

    r1 = put_ui(client, {"state": {"thinking": "full"}})
    assert r1.status_code == 200
    t1 = events(server, "ui_state")[0]["ts"]

    time.sleep(0.01)

    r2 = put_ui(client, {"state": {"thinking": "off", "starred_layout": "rows"}})
    assert r2.status_code == 200
    t2 = events(server, "ui_state")[1]["ts"]
    assert t2 > t1

    db_path = cfg.state / "flotilla.db"
    replayed_log = EventLog(db_path)
    try:
        assert replayed_log.board["ui_state"] == {"thinking": "off", "starred_layout": "rows"}
        assert replayed_log.board["ui_state_revs"] == {"thinking": 2, "starred_layout": 1}
    finally:
        replayed_log.db.close()

    server.log.db.close()
    reopened = Server(cfg)
    reopened.log.db.close()
    reopened.log.db = sqlite3.connect(db_path, check_same_thread=False)
    reopened.log.db.row_factory = sqlite3.Row
    R.flotilla = reopened
    try:
        assert reopened.log.board["ui_state"] == {"thinking": "off", "starred_layout": "rows"}
        assert reopened.log.board["ui_state_revs"] == {"thinking": 2, "starred_layout": 1}
        assert client.get("/api/ui-state", auth=AUTH).json() == {
            "state": {"thinking": "off", "starred_layout": "rows"},
            "revs": {"thinking": 2, "starred_layout": 1},
        }
    finally:
        reopened.log.db.close()


def test_d6_seed_on_empty_ignored_when_non_empty_and_noop_when_empty_payload(ui_app):
    """D6: seed=true writes only when ui_state is empty and payload is non-empty; once non-empty, seed=true is ignored."""
    server, client, _ = ui_app

    assert write_ui(client, {}, seed=True) == {"state": {}, "revs": {}}
    assert events(server, "ui_state") == []
    first = {"thinking": "full", "starred_layout": "rows"}
    for seed in (first, {"thinking": "off", "sessions_sort": "name"}):
        assert write_ui(client, seed, seed=True) == {"state": first, "revs": {"thinking": 1, "starred_layout": 1}}
        assert len(events(server, "ui_state")) == 1
    assert server.log.board["ui_state"] == first


def _same_value(a, b) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_value(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_value(x, y) for x, y in zip(a, b))
    return a == b


_TAB = st.fixed_dictionaries(
    {
        "id": st.text(alphabet="abc123", min_size=1, max_size=4),
        "url": st.sampled_from(["/sessions", "/overview", "/sessions/a", "/workspaces/w1"]),
        "pinned": st.booleans(),
        "from": st.one_of(st.none(), st.sampled_from(["/sessions", "/overview"])),
    }
)
_CLOSED_TAB = st.fixed_dictionaries(
    {"url": st.sampled_from(["/overview", "/sessions/a"]), "from": st.one_of(st.none(), st.sampled_from(["/sessions"]))}
)
_PANE = st.fixed_dictionaries(
    {
        "tab": st.sampled_from(["chat", "agents", "overview", "usage", "messages", "memory", "git", "notes"]),
        "strips": st.fixed_dictionaries({"doing": st.booleans(), "notes": st.booleans()}),
    }
)

_ALL_KEY_STRATEGIES = {
    "tabs": st.fixed_dictionaries(
        {"tabs": st.lists(_TAB, min_size=1, max_size=3), "closed": st.lists(_CLOSED_TAB, max_size=2)}
    ),
    "recent_sessions": st.lists(st.text(alphabet="ab12", min_size=1, max_size=4), max_size=5),
    "thinking": st.sampled_from(["off", "short", "full"]),
    "sessions_sort": st.one_of(st.none(), st.sampled_from(["-activity", "name", "-cost"])),
    "session_details": st.booleans(),
    "panes": st.dictionaries(st.sampled_from(["a", "b"]), _PANE, max_size=2),
    "workspace_blocks": st.dictionaries(st.sampled_from(["w1:sessions", "w1:notes"]), st.booleans(), max_size=2),
    "starred_layout": st.sampled_from(["cards", "rows"]),
    "starred_density": st.sampled_from(["comfortable", "compact"]),
    "starred_seen": st.dictionaries(st.sampled_from(["a", "b"]), st.integers(min_value=0, max_value=99), max_size=2),
}


def _patch_strategy():
    return st.lists(st.sampled_from(SHARED_KEYS), unique=True, max_size=len(SHARED_KEYS)).flatmap(
        lambda keys: st.fixed_dictionaries({k: _ALL_KEY_STRATEGIES[k] for k in keys})
    )


_OP_LIST = st.lists(st.fixed_dictionaries({"state": _patch_strategy(), "seed": st.booleans()}), min_size=1, max_size=10)


@given(ops=_OP_LIST)
def test_d7_hypothesis_fold_and_replay_consistency(ops):
    """D7: arbitrary sequences of valid PUTs match reference LWW merge and revs (with seed ignored when non-empty) and survive SQLite replay."""
    old = getattr(R, "flotilla", None)
    with tempfile.TemporaryDirectory() as td:
        server, client, cfg = make_ui_state_app(Path(td))
        try:
            expected: dict = {}
            expected_revs: dict = {}
            for op in ops:
                resp = put_ui(client, op)
                assert resp.status_code == 200, resp.text
                if not (op["seed"] and expected):
                    for k, v in op["state"].items():
                        if k not in expected or not _same_value(expected[k], v):
                            expected[k] = v
                            expected_revs[k] = expected_revs.get(k, 0) + 1
                assert resp.json() == {"state": expected, "revs": expected_revs}
                assert server.log.board["ui_state"] == expected
                assert server.log.board["ui_state_revs"] == expected_revs

            live = client.get("/api/ui-state", auth=AUTH).json()
            assert live == {"state": expected, "revs": expected_revs}

            replayed = EventLog(cfg.state / "flotilla.db")
            try:
                assert replayed.board["ui_state"] == live["state"]
                assert replayed.board["ui_state_revs"] == live["revs"]
            finally:
                replayed.db.close()
        finally:
            server.log.db.close()
            R.flotilla = old


def test_ui_state_prefetch_and_quick_switch_dependencies():
    """Keep the initial fetch in the page and the quick switch helpers independent."""
    index_html = (FRONTEND / "index.html").read_text()
    assert "/api/ui-state" in index_html
    qs_src = (FRONTEND / "src/app/quickSwitch.ts").read_text()
    assert not re.search(r"from\s+['\"](?:react|antd|.*uiState)", qs_src)
    assert "readRecent" not in qs_src
    assert "RECENT_KEY" not in qs_src


def test_d10_mounted_pages_subscribe_via_ui_state_instead_of_legacy_localstorage():
    """D10: StarredPage, WorkspacePage, SessionView, ChatGrid, QuickSwitcher, thinking, and sortChoice use uiState (not legacy localStorage keys)."""
    sessions = FRONTEND / "src/entities/sessions"
    for path, hook in (("SessionView.tsx", "useSessionHeader"), ("view/SessionHeader.tsx", "useSessionDetails")):
        src = (sessions / path).read_text()
        assert f"{hook}(" in src
        assert "flotilla.session-details" not in src
        assert "localStorage.getItem" not in src and "localStorage.setItem" not in src
    for rel, legacy_key in (
        ("frontend/src/entities/starred/StarredPage.tsx", "flotilla.starred.layout"),
        ("frontend/src/entities/starred/StarredPage.tsx", "flotilla.starred.density"),
        ("frontend/src/entities/starred/StarredPage.tsx", "flotilla.starred.seen"),
        ("frontend/src/entities/workspaces/WorkspacePage.tsx", "flotilla.workspace-blocks"),
        ("frontend/src/entities/sessions/view/SessionDetails.tsx", "flotilla.session-details"),
        ("frontend/src/entities/sessions/ChatGrid.tsx", "flotilla.panes"),
        ("frontend/src/entities/sessions/thinking.ts", "flotilla.thinking"),
        ("frontend/src/entities/sessions/sortChoice.ts", "flotilla.sessions-sort"),
        ("frontend/src/app/QuickSwitcher.tsx", "flotilla.recent-sessions"),
    ):
        src = (REPO / rel).read_text()
        assert "uiState" in src, f"{rel} must import/use uiState.ts"
        assert legacy_key not in src, f"{rel} still references {legacy_key}"
        assert "localStorage.getItem" not in src or rel == "frontend/src/app/tabs.ts", (
            f"{rel} still reads localStorage directly instead of uiState"
        )
        assert "localStorage.setItem" not in src or rel == "frontend/src/app/tabs.ts", (
            f"{rel} still writes localStorage directly instead of uiState"
        )


def test_d13_docs_document_ui_state_and_local_notify():
    """D13: docs/api.md, docs/design.md, docs/behaviour.md, and frontend/docs/panel-ui.md document ui_state and per-device notification settings."""
    api_doc = (REPO / "docs/api.md").read_text()
    design_doc = (REPO / "docs/design.md").read_text()
    behaviour_doc = (REPO / "docs/behaviour.md").read_text()
    panel_doc = (REPO / "frontend/docs/panel-ui.md").read_text()

    assert "/api/ui-state" in api_doc or "/ui-state" in api_doc
    assert "ui_state" in api_doc
    assert "ui_state" in design_doc

    assert "per viewer" not in behaviour_doc.lower()
    assert "Messages between sessions" in behaviour_doc
    assert "device" in behaviour_doc.lower()
    assert "telegram" in behaviour_doc.lower()

    assert "ui_state" in panel_doc or "/api/ui-state" in panel_doc
    assert "flotilla.active-tab" in panel_doc
    assert "flotilla.notify" in panel_doc
    for migrated_local in (
        "localStorage` (`flotilla.tabs`)",
        "localStorage` `flotilla.recent-sessions`",
        "localStorage` (`flotilla.sessions-sort`)",
        "localStorage` (`flotilla.panes`",
        "localStorage` (`flotilla.thinking`)",
        "flotilla.session-details",
        "flotilla.workspace-blocks",
    ):
        assert migrated_local not in panel_doc, f"{migrated_local!r} still described as localStorage in panel-ui.md"


def test_chat_visibility_revisions(ui_app):
    """D5: Persist sparse overrides and reject stale edits without changing other preferences."""
    _, client, _ = ui_app
    write_ui(client, {"thinking": "full", "session_details": True})
    first = {"delegates": False, "sessions": {"A": {"delegates": True, "tools": False, "thinking": "off"}}}
    write_ui(client, {"chat_visibility": first}, base_revs={"chat_visibility": 0})
    saved = {"delegates": False, "sessions": {"A": {"tools": False}}}
    write_ui(client, {"chat_visibility": saved}, base_revs={"chat_visibility": 1})
    stale = put_ui(client, {"state": {"chat_visibility": first}, "base_revs": {"chat_visibility": 1}})
    assert stale.status_code == 409
    assert stale.json()["conflicts"] == ["chat_visibility"]
    assert client.get("/api/ui-state", auth=AUTH).json() == {
        "state": {"thinking": "full", "session_details": True, "chat_visibility": saved},
        "revs": {"thinking": 1, "session_details": 1, "chat_visibility": 2},
    }


@pytest.mark.parametrize("value", [{"delegates": 1}, {"tools": "false"}, {"sessions": {"A": {"thinking": "auto"}}}])
def test_invalid_chat_visibility(ui_app, value):
    """D5: Reject malformed visibility preferences atomically."""
    _, client, _ = ui_app
    response = put_ui(client, {"state": {"chat_visibility": value, "thinking": "full"}})
    assert response.status_code == 422
    assert client.get("/api/ui-state", auth=AUTH).json() == {"state": {}, "revs": {}}
