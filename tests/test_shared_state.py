"""Tests for specs/shared-state.md D1-D13: shared UI state log/API, frontend sync/tabs/views, local prefs, mock, and docs."""

import json
import re
import shutil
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
from node_runner import run_node_eval

from flotilla import R
from flotilla.api import ui_state as ui_state_api
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.log import NAME_FIELDS, EventLog, apply, empty_board
from flotilla.server import Config, Server

AUTH = ("flotilla", "pw")
ORIGIN_HEADERS = {"Origin": "http://testserver"}

FRONTEND = REPO / "frontend"
TS_DIR = FRONTEND / "node_modules" / "typescript"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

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


# ---- Node VM harness for D8-D13 frontend tests


NODE_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const React = require("react");
const ReactDOMServer = require("react-dom/server");

function makeStorage(initial = {}) {
  const m = new Map(Object.entries(initial).map(([k, v]) => [k, String(v)]));
  return {
    getItem(k) { return m.has(k) ? m.get(k) : null; },
    setItem(k, v) { m.set(k, String(v)); },
    removeItem(k) { m.delete(k); },
    clear() { m.clear(); },
    key(i) { return Array.from(m.keys())[i] ?? null; },
    get length() { return m.size; },
    _dump() { return Object.fromEntries(m.entries()); },
  };
}

function makeClock(startMs = Date.now()) {
  let nextTimerId = 1;
  let nowMs = startMs;
  const timers = new Map();

  function setTimeoutFn(fn, ms = 0) {
    const id = nextTimerId++;
    timers.set(id, { fn, at: nowMs + Number(ms || 0), ms: Number(ms || 0) });
    return id;
  }
  function clearTimeoutFn(id) { timers.delete(id); }

  async function flushMicrotasks() {
    await new Promise((resolve) => setImmediate(resolve));
  }

  async function advanceTimers(ms) {
    const target = nowMs + ms;
    while (true) {
      let nextId = null;
      let nextAt = Infinity;
      for (const [id, entry] of timers.entries()) {
        if (entry.at <= target && entry.at < nextAt) {
          nextAt = entry.at;
          nextId = id;
        }
      }
      if (nextId === null) break;
      const entry = timers.get(nextId);
      timers.delete(nextId);
      nowMs = entry.at;
      entry.fn();
      await flushMicrotasks();
    }
    nowMs = target;
    await flushMicrotasks();
  }

  function DateFn(...args) {
    if (new.target) return args.length ? new Date(...args) : new Date(nowMs);
    return (args.length ? new Date(...args) : new Date(nowMs)).toString();
  }
  DateFn.prototype = Date.prototype;
  DateFn.now = () => nowMs;
  DateFn.parse = Date.parse;
  DateFn.UTC = Date.UTC;

  return { timers, setTimeoutFn, clearTimeoutFn, advanceTimers, flushMicrotasks, DateFn };
}

function makeSandbox(opts = {}) {
  const localStorage = makeStorage(opts.localStorage || {});
  const sessionStorage = makeStorage(opts.sessionStorage || {});
  const historyCalls = [];
  const clock = opts.clock || makeClock();
  const { timers, setTimeoutFn, clearTimeoutFn, advanceTimers } = clock;

  function listeners() {
    const registry = new Map();
    return {
      addEventListener(type, fn) {
        if (!registry.has(type)) registry.set(type, new Set());
        registry.get(type).add(fn);
      },
      removeEventListener(type, fn) { registry.get(type)?.delete(fn); },
      dispatchEvent(ev) { for (const fn of registry.get(ev.type) || []) fn(ev); },
    };
  }

  const location = {
    pathname: opts.pathname ?? "/",
    search: opts.search ?? "",
    hash: opts.hash ?? "",
    reloadCalls: 0,
    reload() { this.reloadCalls += 1; },
  };

  function applyUrlToLocation(url) {
    if (typeof url !== "string") return;
    const hashIdx = url.indexOf("#");
    const noHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url;
    const hash = hashIdx >= 0 ? url.slice(hashIdx) : "";
    const qIdx = noHash.indexOf("?");
    const pathname = qIdx >= 0 ? noHash.slice(0, qIdx) : noHash;
    const search = qIdx >= 0 ? noHash.slice(qIdx) : "";
    location.pathname = pathname || "/";
    location.search = search;
    location.hash = hash;
  }

  const history = {
    replaceState(state, title, url) {
      historyCalls.push({ kind: "replaceState", state, title, url });
      applyUrlToLocation(url);
    },
    pushState(state, title, url) {
      historyCalls.push({ kind: "pushState", state, title, url });
      applyUrlToLocation(url);
    },
  };

  const windowObj = {
    location,
    history,
    localStorage,
    sessionStorage,
    scrollY: 0,
    scrollTo() {},
    flotillaPrefetch: opts.prefetch || undefined,
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    setTimeout: setTimeoutFn,
    clearTimeout: clearTimeoutFn,
    ...listeners(),
  };

  const documentObj = {
    visibilityState: "visible",
    documentElement: { dataset: {}, style: {} },
    title: "flotilla",
    ...listeners(),
  };

  const fetchRequests = [];
  const defaultFetchHandler = opts.fetchHandler || (async () => ({ ok: true, status: 200, json: async () => ({ state: {}, revs: {} }) }));
  let currentFetchHandler = defaultFetchHandler;

  async function fakeFetch(url, init = {}) {
    const rec = {
      url,
      method: (init.method || "GET").toUpperCase(),
      headers: init.headers || {},
      body: init.body !== undefined ? JSON.parse(init.body) : undefined,
      keepalive: Boolean(init.keepalive),
      hasSignal: Boolean(init.signal),
    };
    fetchRequests.push(rec);
    return currentFetchHandler(rec, init);
  }

  const fakeProxy = new Proxy(function () { return null; }, {
    get(_t, p) {
      if (p === "__esModule") return true;
      if (p === Symbol.toPrimitive) return () => "";
      return fakeProxy;
    },
    apply(_t, _this, args) {
      return null;
    },
  });

  function resolveFile(dir, id) {
    const base = path.resolve(dir, id);
    for (const c of [base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
      if (fs.existsSync(c)) return c;
    }
    throw new Error(`cannot resolve ${id} from ${dir}`);
  }

  const loaded = new Map();
  const overrides = opts.moduleOverrides || {};

  function loadModule(abs) {
    const norm = path.resolve(abs);
    if (overrides[norm]) return overrides[norm];
    const board = overrides["#board-ui"];
    if (board && norm === path.resolve(FRONTEND, "src/ui/board/resource.ts")) {
      return {
        useResource: board.useResource,
        usePolledResource(read, opts) {
          const resource = board.useResource();
          const polling = board.usePolling(
            () => resource.load(signal => read(signal, resource.data)), opts,
          );
          return { resource, polling, intervalMs: opts.intervalMs };
        },
      };
    }
    if (loaded.has(norm)) return loaded.get(norm).exports;
    const { outputText } = ts.transpileModule(fs.readFileSync(norm, "utf8"), {
      fileName: norm,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.ReactJSX,
        target: ts.ScriptTarget.ES2022,
        esModuleInterop: true,
      },
    });
    const mod = { exports: {} };
    loaded.set(norm, mod);
    const req = (id) => {
      if (overrides[id]) return overrides[id];
      if (id === "openapi-fetch" || id === "@tanstack/react-query") return require(id);
      if (id === "react" || id === "react/jsx-runtime") return overrides["__react__"] || require(id);
      if (id.startsWith(".")) return loadModule(resolveFile(path.dirname(norm), id));
      return fakeProxy;
    };
    const globals = {
      exports: mod.exports,
      module: mod,
      require: req,
      console,
      Date: clock.DateFn || Date,
      Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean,
      Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp, URL, URLSearchParams,
      Buffer: typeof Buffer !== "undefined" ? Buffer : undefined,
      TextEncoder: typeof TextEncoder !== "undefined" ? TextEncoder : undefined,
      TextDecoder: typeof TextDecoder !== "undefined" ? TextDecoder : undefined,
      process: typeof process !== "undefined" ? process : undefined,
      AbortController: typeof AbortController !== "undefined" ? AbortController : function () { this.signal = {}; this.abort = () => {}; },
      AbortSignal: typeof AbortSignal !== "undefined" ? AbortSignal : function () {},
      CustomEvent: typeof CustomEvent !== "undefined" ? CustomEvent : function (type, init) { this.type = type; this.detail = init?.detail; },
      Event: typeof Event !== "undefined" ? Event : function (type) { this.type = type; },
      window: windowObj, document: documentObj,
      navigator: { clipboard: { writeText: async () => {} } },
      location, history, localStorage, sessionStorage,
      fetch: fakeFetch, setTimeout: setTimeoutFn, clearTimeout: clearTimeoutFn,
      setInterval: opts.setInterval || (() => 0),
      clearInterval: opts.clearInterval || (() => {}),
      requestAnimationFrame: opts.requestAnimationFrame || ((cb) => setTimeoutFn(cb, 0)),
      cancelAnimationFrame: opts.cancelAnimationFrame || clearTimeoutFn,
      MutationObserver: opts.MutationObserver,
      __FLOTILLA_VERSION__: { build: "test", commit: "test" },
      Request, Response, Headers,
    };
    vm.runInNewContext(outputText, globals);
    return mod.exports;
  }

  return {
    localStorage, sessionStorage, location, history, historyCalls,
    window: windowObj, document: documentObj, fetchRequests,
    get puts() { return fetchRequests.filter((r) => r.method === "PUT"); },
    get ui() { return loadModule(path.join(FRONTEND, "src/app/uiState.ts")); },
    get tabs() { return loadModule(path.join(FRONTEND, "src/app/tabs.ts")); },
    setFetchHandler(fn) { currentFetchHandler = fn; },
    timers,
    advanceTimers,
    loadModule,
  };
}

function depsChanged(prev, deps) {
  return !prev || !deps || !prev.deps || deps.length !== prev.deps.length || deps.some((d, idx) => !Object.is(d, prev.deps[idx]));
}

function makeHookRuntime() {
  const hooks = [];
  let cursor = 0;
  let effects = [];
  let pollers = [];
  let resources = [];

  const ReactStub = {
    Fragment: Symbol.for("react.fragment"),
    createElement(type, props, ...children) {
      const nextProps = { ...(props || {}) };
      if (children.length === 1) nextProps.children = children[0];
      else if (children.length > 1) nextProps.children = children;
      return { type, props: nextProps };
    },
    jsx(type, props) {
      return { type, props: props || {} };
    },
    createContext(defaultValue) {
      const ctx = { _value: defaultValue, Provider: null };
      ctx.Provider = ({ value, children }) => {
        ctx._value = value;
        return children;
      };
      return ctx;
    },
    useContext(ctx) { return ctx._value; },
    useRef(init) {
      const i = cursor++;
      if (!(i in hooks)) hooks[i] = { current: init };
      return hooks[i];
    },
    useReducer(reduce, initial, init) {
      const [state, set] = this.useState(() => init ? init(initial) : initial);
      return [state, action => set(current => reduce(current, action))];
    },
    useState(init) {
      const i = cursor++;
      if (!(i in hooks)) hooks[i] = typeof init === "function" ? init() : init;
      const setState = (val) => {
        hooks[i] = typeof val === "function" ? val(hooks[i]) : val;
      };
      return [hooks[i], setState];
    },
    useMemo(fn, deps) {
      const i = cursor++;
      if (depsChanged(hooks[i], deps)) hooks[i] = { deps, value: fn() };
      return hooks[i].value;
    },
    useCallback(fn) { return fn; },
    useEffect(fn, deps) {
      const i = cursor++;
      const prev = hooks[i];
      if (depsChanged(prev, deps)) {
        hooks[i] = { deps };
        effects.push(fn);
      }
    },
    useLayoutEffect(fn, deps) { return ReactStub.useEffect(fn, deps); },
    useSyncExternalStore(subscribe, getSnapshot) {
      const i = cursor++;
      const val = getSnapshot();
      if (!(i in hooks)) {
        hooks[i] = { unsub: subscribe(() => {}) };
      }
      return val;
    },
    memo(comp) { return comp; },
    lazy(loader) { return () => null; },
    Suspense({ children }) { return children; },
  };

  function renderComponent(Comp, props = {}) {
    cursor = 0;
    effects = [];
    pollers = [];
    resources = [];
    return Comp(props);
  }

  async function flushEffects() {
    const list = effects.splice(0);
    for (const fn of list) {
      fn();
    }
    await Promise.resolve();
    await Promise.resolve();
  }

  function resource(opts, refresh, load) {
    return { data: opts?.initial ?? null, loading: false, error: null, refresh, load };
  }
  const boardUiStub = {
    usePolling(fn, intervalOrOpts, maybeOpts) {
      const opts = typeof intervalOrOpts === "object" && intervalOrOpts !== null ? intervalOrOpts : maybeOpts;
      const intervalMs = typeof intervalOrOpts === "number" ? intervalOrOpts : opts?.intervalMs;
      const res = resource(opts, async () => fn(new AbortController().signal), async () => opts?.initial ?? null);
      pollers.push({ fn, intervalMs, opts, res });
      return res;
    },
    useResource(fn, opts) {
      const invoke = async (loader) => typeof loader === "function" ? loader(new AbortController().signal) : opts?.initial ?? null;
      const res = resource(opts, () => invoke(fn), invoke);
      resources.push({ fn, opts, res });
      return res;
    },
    useAction() {
      const fn = async () => {};
      fn.pending = () => false;
      fn.error = () => null;
      return fn;
    },
    useConfirmAction() { return () => {}; },
    useNow() { return Date.now(); },
    usePopupsOpen() { return false; },
    useTableQuery() { return { value: { sort: "-activity" }, set: () => {} }; },
    LiveStatus() { return null; },
    PageHeading() { return null; },
    ResourceStatus() { return null; },
    StatCard() { return null; },
    StatGroup() { return null; },
    TableScrollProvider({ children }) { return children; },
    EmptyValue() { return null; },
    formatTimestamp(v) { return String(v ?? ""); },
  };

  function renderToHtml(node) {
    if (node == null || node === false || node === true) return "";
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map(renderToHtml).join("");
    if (node.type === ReactStub.Fragment) return renderToHtml(node.props?.children);
    if (typeof node.type === "function") return renderToHtml(node.type(node.props || {}));
    if (typeof node.type === "string") {
      const props = node.props || {};
      const attrs = Object.entries(props)
        .filter(([k, v]) => k !== "children" && v !== undefined && v !== null && typeof v !== "function")
        .map(([k, v]) => ` ${k}="${String(v).replace(/"/g, "&quot;")}"`)
        .join("");
      return `<${node.type}${attrs}>${renderToHtml(props.children)}</${node.type}>`;
    }
    return "";
  }

  return {
    ReactStub, boardUiStub, renderComponent, renderToHtml, flushEffects,
    getPollers() { return pollers; },
    getResources() { return resources; },
  };
}

function sameValue(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) {
    return a.length === b.length && a.every((v, i) => sameValue(v, b[i]));
  }
  if (typeof a === "object") {
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    return ka.length === kb.length && ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && sameValue(a[k], b[k]));
  }
  return false;
}

function cloneJson(v) {
  return JSON.parse(JSON.stringify(v));
}

function makeFakeServe(clock, initialState = {}, initialRevs = null) {
  function hold(queue) {
    let release;
    queue.push(new Promise((resolve) => { release = resolve; }));
    return () => release();
  }
  const snapshot = () => ({ state: cloneJson(srv.state), revs: { ...srv.revs } });
  const success = () => ({ ok: true, status: 200, json: async () => snapshot() });
  const srv = {
    state: cloneJson(initialState),
    revs: initialRevs ? { ...initialRevs } : Object.fromEntries(Object.keys(initialState).map((k) => [k, 1])),
    events: [], fail: false, failPut: false, failPutStatus: 0, failGet: false, delayMs: 0,
    _heldGets: [], _heldPuts: [],
    holdNextGet() { return hold(srv._heldGets); },
    holdNextPut() { return hold(srv._heldPuts); },
    get urls() { return srv.state.session_tabs.tabs.map((t) => t.url); },
    async handle(devName, rec) {
      if (srv.delayMs > 0) {
        await new Promise((r) => clock.setTimeoutFn(r, srv.delayMs));
      } else {
        await Promise.resolve();
      }
      if (rec.method === "GET" && srv._heldGets.length > 0) {
        await srv._heldGets.shift();
      }
      if (rec.method === "PUT" && srv._heldPuts.length > 0) {
        await srv._heldPuts.shift();
      }
      if (srv.fail || (rec.method === "PUT" && srv.failPut) || (rec.method === "GET" && srv.failGet)) {
        throw new TypeError("Failed to fetch");
      }
      if (rec.method === "PUT" && srv.failPutStatus) {
        return {
          ok: false,
          status: srv.failPutStatus,
          statusText: "Error",
          json: async () => ({ detail: "server error" }),
        };
      }
      if (rec.method === "GET") return success();
      const p = rec.body || {};
      if (p.seed === true && Object.keys(srv.state).length > 0) return success();
      if (p.base_revs != null) {
        const conflicts = Object.keys(p.state || {}).filter((key) => (p.base_revs[key] ?? 0) !== (srv.revs[key] ?? 0));
        if (conflicts.length) {
          return {
            ok: false, status: 409, statusText: "Conflict",
            json: async () => ({ detail: "conflict", ...snapshot(), conflicts }),
          };
        }
      }
      const changed = {};
      for (const [k, v] of Object.entries(p.state || {})) {
        if (!Object.prototype.hasOwnProperty.call(srv.state, k) || !sameValue(srv.state[k], v)) {
          changed[k] = cloneJson(v);
          srv.state[k] = cloneJson(v);
          srv.revs[k] = (srv.revs[k] ?? 0) + 1;
        }
      }
      if (Object.keys(changed).length > 0) {
        srv.events.push({
          by: devName,
          state: cloneJson(changed),
          bytes: JSON.stringify({ type: "ui_state", state: changed }).length,
        });
      }
      return success();
    },
  };
  return srv;
}

async function echoSeed(rec) {
  const state = rec.body ? rec.body.state : {};
  const revs = Object.fromEntries(Object.keys(state).map((k) => [k, 1]));
  return { ok: true, status: 200, json: async () => ({ state, revs }) };
}

function pendingWrite(state, holdEveryWrite = false) {
  let release;
  const revs = Object.fromEntries(Object.keys(state).map((key) => [key, 1]));
  const sb = makeSandbox({
    fetchHandler: async (rec) => {
      if (holdEveryWrite || !release) await new Promise((resolve) => { release = resolve; });
      for (const [k, v] of Object.entries(rec.body?.state || {})) {
        state[k] = v;
        revs[k] = (revs[k] || 0) + 1;
      }
      return { ok: true, status: 200, json: async () => ({ state: { ...state }, revs: { ...revs } }) };
    },
  });
  const ui = sb.ui;
  ui.applyRemoteUiState({ ...state }, undefined, { ...revs });
  return { sb, ui, release: () => release() };
}

function reactModules(react) {
  return {
    "__react__": react, react,
    "react/jsx-runtime": { jsx: react.jsx, jsxs: react.jsx, Fragment: react.Fragment },
  };
}

function pin(id = "p") {
  return { id, url: "/sessions/pin", pinned: true, from: null };
}
function tab(id, url, from = "/sessions") {
  return { id, url, pinned: false, from };
}
function sessionTabs(tabs, closed = []) {
  return { tabs, closed };
}

async function copyOldTabs(tabs) {
  const clock = makeClock();
  const srv = makeFakeServe(clock, { tabs });
  const A = makeDevice("A", srv, clock, { startUrl: "/sessions/alpha" });
  await A.poll();
  await clock.advanceTimers(400);
  await A.poll();
  return { clock, srv, A };
}

function makeDevice(name, srv, clock, opts = {}) {
  const u = new URL(opts.startUrl || "/", "http://h");
  const rt = makeHookRuntime();
  const sb = makeSandbox({
    clock,
    pathname: u.pathname,
    search: u.search,
    hash: u.hash,
    localStorage: opts.localStorage || {},
    fetchHandler: (rec) => srv.handle(name, rec),
    moduleOverrides: reactModules(rt.ReactStub),
  });
  const { ui, tabs } = sb;
  const poll = async () => {
    const epochs = ui.snapshotUiStateEpochs();
    try {
      const d = await ui.fetchUiState();
      ui.applyRemoteUiState(d.state ?? {}, epochs, d.revs ?? {});
    } catch (_e) {}
  };
  const view = () => {
    const s = rt.renderComponent(() => tabs.useTabs());
    return {
      tabs: s.tabs.map((t) => t.url + (t.id === s.active ? "*" : "")),
      urls: s.tabs.map((t) => t.url),
      active: s.active,
      closed: s.closed,
      url: sb.location.pathname + sb.location.search + sb.location.hash,
    };
  };
  return {
    name,
    sb,
    ui,
    tabs,
    poll,
    view,
    get puts() { return sb.puts; },
    get gets() { return sb.fetchRequests.filter((r) => r.method === "GET"); },
  };
}
"""


def _run_node(body: str, args: dict | None = None):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + NODE_HARNESS
        + "\nreturn (async () => {\n"
        + body
        + "\n})().then(value => console.log(JSON.stringify(value))).catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });\n"
    )
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d8_first_hydration_empty_server_seeds_sanitized_legacy_localstorage():
    """D8: on first empty GET /api/ui-state, valid legacy localStorage keys are normalized/sanitized (omitting used) and sent in one seed=true PUT."""
    legacy_tabs = {
        "tabs": [
            {"id": "t1", "url": "/starred?x=1", "pinned": True, "from": None, "used": 100},
            {"id": "t2", "url": "/overview", "pinned": False, "from": "/starred", "used": 200},
            {"id": "t3", "url": "/sessions/alpha", "pinned": False, "from": None, "used": 300},
        ],
        "active": "t3",
        "closed": [{"url": "/starred", "from": "/sessions"}, {"url": "/sessions/beta", "from": "/sessions"}],
    }
    legacy_store = {
        "flotilla.tabs": json.dumps(legacy_tabs),
        "flotilla.recent-sessions": json.dumps(["alpha", "", 123, "beta"]),
        "flotilla.thinking": "full",
        "flotilla.sessions-sort": "-cost",
        "flotilla.session-details": "1",
        "flotilla.panes": json.dumps(
            {
                "alpha": {"tab": "chat", "strips": {"doing": True, "notes": False}, "collapsed": False},
                "bad": {"tab": "invalid-tab", "strips": {"doing": True, "notes": False}},
            }
        ),
        "flotilla.workspace-blocks": json.dumps({"w1:sessions": True, "w1:notes": "not-bool"}),
        "flotilla.starred.layout": "rows",
        "flotilla.starred.density": "compact",
        "flotilla.starred.seen": json.dumps({"alpha": 42, "neg": -1, "bool": True}),
    }
    got = _run_node(
        r"""
const sb = makeSandbox({
  localStorage: ARGS.store,
  fetchHandler: echoSeed,
});
const ui = sb.ui;
ui.applyRemoteUiState({}, undefined, {});
await sb.advanceTimers(0);
return {
  puts: sb.puts,
  activeTab: sb.localStorage.getItem("flotilla.active-tab"),
};
""",
        args={"store": legacy_store},
    )
    assert len(got["puts"]) == 1, got["puts"]
    put = got["puts"][0]
    assert put["url"] == "/api/ui-state"
    assert put["body"]["seed"] is True
    state = put["body"]["state"]
    assert state["thinking"] == "full"
    assert state["sessions_sort"] == "-cost"
    assert state["session_details"] is True
    assert state["starred_layout"] == "rows"
    assert state["starred_density"] == "compact"
    assert state["recent_sessions"] == ["alpha", "beta"]
    assert state["panes"] == {"alpha": {"tab": "chat", "strips": {"doing": True, "notes": False}, "collapsed": False}}
    assert state["workspace_blocks"] == {"w1:sessions": True}
    assert state["starred_seen"] == {"alpha": 42}
    # the seed goes to session_tabs and never to the old tabs key; page addresses (/starred, /overview) are dropped,
    # the legacy used field is stripped
    assert "tabs" not in state
    assert state["session_tabs"]["tabs"] == [{"id": "t3", "url": "/sessions/alpha", "pinned": False, "from": None}]
    assert state["session_tabs"]["closed"] == [{"url": "/sessions/beta", "from": "/sessions"}]
    assert got["activeTab"] == "t3"


@needs_node
def test_d8_corrupt_legacy_keys_skipped_and_no_legacy_sends_no_seed_put():
    """D8: corrupt legacy keys are skipped individually without dropping valid ones; empty localStorage sends no seed PUT."""
    got = _run_node(
        r"""
const sb1 = makeSandbox({
  localStorage: {
    "flotilla.tabs": "{corrupt",
    "flotilla.thinking": "loud",
    "flotilla.starred.density": "compact",
  },
  fetchHandler: echoSeed,
});
const ui1 = sb1.ui;
ui1.applyRemoteUiState({}, undefined, {});
await sb1.advanceTimers(0);

const sb2 = makeSandbox({
  localStorage: {
    "flotilla.notify": JSON.stringify({ on: false }),
    "flotilla.theme": "dark",
    "flotilla.active-tab": "t1",
  },
});
const ui2 = sb2.ui;
ui2.applyRemoteUiState({}, undefined, {});
await sb2.advanceTimers(0);

return {
  puts1: sb1.puts,
  puts2: sb2.puts,
};
"""
    )
    assert len(got["puts1"]) == 1
    assert got["puts1"][0]["body"] == {
        "state": {"starred_density": "compact"},
        "base_revs": {"starred_density": 0},
        "seed": True,
    }
    assert got["puts2"] == []


@needs_node
def test_d8_non_empty_server_ignores_legacy_localstorage_and_never_seeds():
    """D8: when GET /api/ui-state returns non-empty state, client sends no seed PUT, ignores legacy localStorage, and adopts server truth."""
    got = _run_node(
        r"""
const sb = makeSandbox({
  localStorage: {
    "flotilla.thinking": "full",
    "flotilla.starred.layout": "rows",
  },
});
const ui = sb.ui;
ui.applyRemoteUiState({ thinking: "short" }, undefined, { thinking: 1 });
await sb.advanceTimers(0);
return {
  puts: sb.puts,
  thinking: ui.getSharedValue("thinking"),
  layout: ui.getSharedValue("starred_layout"),
  hydrated: ui.isUiStateHydrated(),
};
"""
    )
    assert got["puts"] == []
    assert got["thinking"] == "short"
    assert got.get("layout") is None
    assert got["hydrated"] is True


@needs_node
def test_d8_seed_excludes_prehydration_protected_or_pending_keys():
    """D8/D9: seed PUT excludes keys modified pre-hydration or queued synchronously during hydration callbacks, and omits seed PUT if all keys are filtered."""
    got = _run_node(
        r"""
// Case A: key modified pre-hydration + key modified synchronously inside subscribeUiStateHydrated are excluded from seed PUT
const c1 = makeClock();
const srv1 = makeFakeServe(c1);
const sb1 = makeSandbox({
  clock: c1,
  localStorage: {
    "flotilla.thinking": "full",
    "flotilla.starred.layout": "rows",
    "flotilla.starred.density": "compact",
  },
  fetchHandler: (rec) => srv1.handle("d1", rec),
});
const ui1 = sb1.ui;
ui1.setSharedValue("thinking", "short"); // pre-hydration edit
ui1.subscribeUiStateHydrated(() => {
  ui1.setSharedValue("starred_layout", "cards"); // synchronous edit on hydration
});
ui1.applyRemoteUiState({}, undefined, {});
await c1.advanceTimers(400);
await ui1.flushUiState();
const seedPuts1 = sb1.fetchRequests.filter((r) => r.method === "PUT" && r.body && r.body.seed === true);

// Case B: all legacy seed keys are already protected/pending -> no seed PUT sent at all
const c2 = makeClock();
const srv2 = makeFakeServe(c2);
const sb2 = makeSandbox({
  clock: c2,
  localStorage: {
    "flotilla.thinking": "full",
  },
  fetchHandler: (rec) => srv2.handle("d2", rec),
});
const ui2 = sb2.ui;
ui2.setSharedValue("thinking", "off");
ui2.applyRemoteUiState({}, undefined, {});
await c2.advanceTimers(400);
await ui2.flushUiState();
const seedPuts2 = sb2.fetchRequests.filter((r) => r.method === "PUT" && r.body && r.body.seed === true);

return {
  seedPuts1,
  thinking1: ui1.getSharedValue("thinking"),
  layout1: ui1.getSharedValue("starred_layout"),
  density1: ui1.getSharedValue("starred_density"),
  seedPuts2,
  thinking2: ui2.getSharedValue("thinking"),
};
"""
    )
    assert len(got["seedPuts1"]) == 1
    assert got["seedPuts1"][0]["body"]["state"] == {"starred_density": "compact"}
    assert got["seedPuts1"][0]["body"]["seed"] is True
    assert got["thinking1"] == "short"
    assert got["layout1"] == "cards"
    assert got["density1"] == "compact"
    assert got["seedPuts2"] == []
    assert got["thinking2"] == "off"


@needs_node
def test_d9_debounce_coalescing_serialized_puts_and_pagehide_visibility_flush():
    """D9: mutations coalesce into one PUT with base_revs after UI_STATE_DEBOUNCE_MS (300ms), PUTs serialize, and pagehide/visibilitychange flush with keepalive."""
    got = _run_node(
        r"""
const { sb, ui, release } = pendingWrite({ thinking: "off", starred_density: "comfortable" });

// Rapid mutations coalesce over 300ms
ui.setSharedValue("thinking", "short");
await sb.advanceTimers(150);
ui.setSharedValue("thinking", "full");
ui.setSharedValue("starred_density", "compact");
await sb.advanceTimers(200); // 200ms after reset (< 300ms) -> still not flushed
const putsBefore300 = sb.fetchRequests.length;

await sb.advanceTimers(100); // now 300ms after last mutation -> first PUT starts (paused until release)
const putsAt300 = sb.fetchRequests.length;
const firstPut = sb.fetchRequests[0];

// Second mutation + flush while first PUT is in-flight -> serialized, must NOT call fetch yet
ui.setSharedValue("starred_layout", "rows");
const flushPromise = ui.flushUiState();
await Promise.resolve();
const putsWhileInFlight = sb.fetchRequests.length;

release();
await flushPromise;
const putsAfterResolve = sb.fetchRequests.length;
const secondPut = sb.fetchRequests[1];

// pagehide and visibilitychange(hidden) flush with keepalive
ui.setSharedValue("sessions_sort", "-cost");
sb.window.dispatchEvent({ type: "pagehide" });
await ui.flushUiState();
const pagehidePut = sb.fetchRequests[2];

ui.setSharedValue("session_details", true);
sb.document.visibilityState = "hidden";
sb.document.dispatchEvent({ type: "visibilitychange" });
await ui.flushUiState();
const visPut = sb.fetchRequests[3];

return {
  debounceMs: ui.UI_STATE_DEBOUNCE_MS,
  putsBefore300, putsAt300, firstPut, putsWhileInFlight, putsAfterResolve, secondPut, pagehidePut, visPut,
};
"""
    )
    assert got["debounceMs"] == 300
    assert got["putsBefore300"] == 0
    assert got["putsAt300"] == 1
    assert got["firstPut"]["body"]["state"] == {"thinking": "full", "starred_density": "compact"}
    assert got["firstPut"]["body"]["base_revs"] == {"thinking": 1, "starred_density": 1}
    assert got["putsWhileInFlight"] == 1
    assert got["putsAfterResolve"] == 2
    assert got["secondPut"]["body"]["state"] == {"starred_layout": "rows"}
    assert got["pagehidePut"]["body"]["state"] == {"sessions_sort": "-cost"}
    assert got["pagehidePut"]["keepalive"] is True
    assert got["visPut"]["body"]["state"] == {"session_details": True}
    assert got["visPut"]["keepalive"] is True


@needs_node
def test_d9_poll_protection_unflushed_inflight_and_epoch_race():
    """D9: GET poll never overwrites pending, in-flight PUT, or epoch-advanced keys while updating sibling keys."""
    got = _run_node(
        r"""
const { sb, ui, release } = pendingWrite({ thinking: "off", starred_layout: "cards", starred_density: "comfortable" }, true);

// 1. Unflushed local key protected, sibling updated
ui.setSharedValue("thinking", "full");
ui.applyRemoteUiState({ thinking: "off", starred_layout: "rows" }, undefined, { thinking: 1, starred_layout: 2 });
const afterPendingPoll = {
  thinking: ui.getSharedValue("thinking"),
  starred_layout: ui.getSharedValue("starred_layout"),
};

// 2. In-flight PUT key protected while fetch is pending
const flushP = ui.flushUiState();
ui.applyRemoteUiState({ thinking: "short", starred_density: "compact" }, undefined, { thinking: 1, starred_density: 2 });
const afterInFlightPoll = {
  thinking: ui.getSharedValue("thinking"),
  starred_density: ui.getSharedValue("starred_density"),
};

release();
await flushP;

// 3. Epoch snapshot before GET + local edit before GET returns -> protected by epochsBeforeGet
const epochs = ui.snapshotUiStateEpochs();
ui.setSharedValue("thinking", "short");
await sb.advanceTimers(300); // flushed & settled, no longer pending/in-flight, but epoch > epochs.thinking
ui.applyRemoteUiState({ thinking: "off", starred_layout: "cards" }, epochs, { thinking: 2, starred_layout: 3 });
const afterEpochRace = {
  thinking: ui.getSharedValue("thinking"),
  starred_layout: ui.getSharedValue("starred_layout"),
};

return { afterPendingPoll, afterInFlightPoll, afterEpochRace };
"""
    )
    assert got["afterPendingPoll"] == {"thinking": "full", "starred_layout": "rows"}
    assert got["afterInFlightPoll"] == {"thinking": "full", "starred_density": "compact"}
    assert got["afterEpochRace"] == {"thinking": "short", "starred_layout": "cards"}


@needs_node
def test_d9_hydration_gate_blocks_prehydration_auto_writes_on_starred_and_quick_switcher():
    """D9: isUiStateHydrated stays false on failed fetch; QuickSwitcherProvider recordRecent and StarredPage auto-seen wait for hydration."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
let currentStarredData = {
  summary: { working: 0, waiting: 0, runs: 0, cost_today_usd: 0 },
  cards: [{
    id: "alpha", name: "alpha", hidden: false, driver: "claude", model: null,
    status: "idle", status_since: null, needs_user: false, attention: [], error: null,
    activities: [], last_reply: null, last_reply_ts: null, runs: [],
    tasks_done: 0, tasks_total: 0, active_task: null, subagents: [], background_tasks: [],
    open_questions: [], overdue_count: 0, peer_open_in: 0, peer_open_out: 0, peer_messages: [],
    context: null, cost_today_usd: null, seq: 5,
  }],
  feed: [],
  settings: { model: true, last_reply: true, activity: true, runs: true, tasks: true, pending: true, peer_traffic: true, health: true, live_feed: true, summary: true },
};
let boardState = {
  sessions: { alpha: { id: "s1", name: "alpha", running: true, status: "idle", summary: "" } },
  workspaces: {},
};

const uiPath = path.resolve(FRONTEND, "src/app/uiState.ts");

// 1. Verify failed fetchUiState keeps isUiStateHydrated() false
const sbFail = makeSandbox({
  pathname: "/sessions/alpha",
  fetchHandler: async () => ({ ok: false, status: 500, statusText: "boom", json: async () => ({ detail: "boom" }) }),
  moduleOverrides: reactModules(rt.ReactStub),
});
const uiFail = sbFail.loadModule(uiPath);
let fetchFailed = false;
try {
  await uiFail.fetchUiState();
} catch {
  fetchFailed = true;
}
const hydratedAfterFail = uiFail.isUiStateHydrated();

// 2. QuickSwitcherProvider inside rt sandbox (ui loaded inside sbHooks with rt.ReactStub)
const sbHooks = makeSandbox({
  pathname: "/sessions/alpha",
  moduleOverrides: {
    ...reactModules(rt.ReactStub),
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      BOARD_POLL_MS: 3000,
      useBoard: () => ({ board: { data: boardState, loading: false, error: null, refresh: async () => boardState }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/app/tabs.ts")]: {
      routeKey: (u) => u.replace(/^\/+/, "").split("?")[0].split("#")[0],
      useTabs: () => ({ tabs: [{ id: "t1", url: "/sessions/alpha", pinned: false, from: null, used: 1, scroll: 0 }], active: "t1", closed: [] }),
      usePageActive: () => true,
    },
    [path.resolve(FRONTEND, "src/entities/sessions/cells.tsx")]: {
      StateTag: () => null,
      StatusTag: () => null,
    },
  },
});
const ui = sbHooks.loadModule(uiPath);
const { QuickSwitcherProvider } = sbHooks.loadModule(path.resolve(FRONTEND, "src/app/QuickSwitcher.tsx"));

rt.renderToHtml(rt.renderComponent(QuickSwitcherProvider, { children: null }));
await rt.flushEffects();
const recentBeforeHydrate = ui.getSharedValue("recent_sessions") ?? null;

// 3. StarredPage inside rt2 sandbox (ui2 loaded inside sbStar with rt2.ReactStub)
const rt2 = makeHookRuntime();
const noopComp = new Proxy(() => null, {
  get(_t, p) {
    if (p === "__esModule") return true;
    return noopComp;
  },
});
const antdStarStub = new Proxy(
  { message: { useMessage: () => [{ success() {}, error() {}, info() {}, warning() {}, open() {} }, null] } },
  {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return noopComp;
    },
  },
);
const sbStar = makeSandbox({
  pathname: "/overview",
  moduleOverrides: {
    ...reactModules(rt2.ReactStub),
    "antd": antdStarStub,
    "#board-ui": {
      ...rt2.boardUiStub,
      useResource() {
        return { data: currentStarredData, loading: false, error: null, refresh: async () => currentStarredData };
      },
      usePolling(fn, intervalOrOpts, maybeOpts) {
        const res = { data: currentStarredData, loading: false, error: null, refresh: async () => currentStarredData };
        rt2.boardUiStub.usePolling(fn, intervalOrOpts, maybeOpts);
        return res;
      },
    },
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      BOARD_POLL_MS: 3000,
      useBoard: () => ({ board: { data: boardState, loading: false, error: null, refresh: async () => boardState }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/app/tabs.ts")]: {
      routeKey: (u) => u.replace(/^\/+/, "").split("?")[0].split("#")[0],
      useTabs: () => ({ tabs: [{ id: "t1", url: "/overview", pinned: false, from: null, used: 1, scroll: 0 }], active: "t1", closed: [] }),
      usePageActive: () => true,
    },
    [path.resolve(FRONTEND, "src/entities/starred/StarredCard.tsx")]: { StarredCard: () => null },
  },
});
const ui2 = sbStar.loadModule(uiPath);
const { StarredPage: StarredPage2 } = sbStar.loadModule(path.resolve(FRONTEND, "src/entities/starred/StarredPage.tsx"));

rt2.renderComponent(StarredPage2, {});
await rt2.flushEffects();
const seenBeforeHydrate = ui2.getSharedValue("starred_seen") ?? null;

// Now hydrate from server in both sandboxes
ui.applyRemoteUiState({ recent_sessions: ["beta"], starred_seen: { beta: 3 } });
ui2.applyRemoteUiState({ recent_sessions: ["beta"], starred_seen: { beta: 3 } });

rt.renderToHtml(rt.renderComponent(QuickSwitcherProvider, { children: null }));
await rt.flushEffects();
const recentAfterHydrate = ui.getSharedValue("recent_sessions") ?? null;

rt2.renderComponent(StarredPage2, {});
await rt2.flushEffects();
const seenAfterHydrate = ui2.getSharedValue("starred_seen") ?? null;

return {
  fetchFailed, hydratedAfterFail, recentBeforeHydrate, seenBeforeHydrate, recentAfterHydrate, seenAfterHydrate,
};
"""
    )
    assert got["fetchFailed"] is True
    assert got["hydratedAfterFail"] is False
    assert got["recentBeforeHydrate"] is None
    assert got["seenBeforeHydrate"] is None
    assert got["recentAfterHydrate"] == ["alpha", "beta"]
    assert got["seenAfterHydrate"] == {"beta": 3, "alpha": 5}


@needs_node
def test_d10_board_provider_polls_and_prefetches_ui_state():
    """D10: index.html prefetches /api/ui-state and BoardProvider polls GET /api/ui-state on BOARD_POLL_MS alongside /api/board."""
    index_html = (FRONTEND / "index.html").read_text()
    assert "/api/ui-state" in index_html

    got = _run_node(
        r"""
const rt = makeHookRuntime();
let remoteUi = { thinking: "short" };
let remoteRevs = { thinking: 1 };
const uiPath = path.resolve(FRONTEND, "src/app/uiState.ts");

const sb = makeSandbox({
  prefetch: {
    "/api/board": Promise.resolve({ sessions: {}, workspaces: {} }),
    "/api/workspaces": Promise.resolve([]),
    "/api/ui-state": Promise.resolve({ state: { thinking: "off" }, revs: { thinking: 1 } }),
  },
  fetchHandler: async (rec) => {
    if (rec.url === "/api/ui-state") {
      return { ok: true, status: 200, json: async () => ({ state: remoteUi, revs: remoteRevs }) };
    }
    if (rec.url === "/api/board") return { ok: true, status: 200, json: async () => ({ sessions: {}, workspaces: {} }) };
    if (rec.url === "/api/workspaces") return { ok: true, status: 200, json: async () => [] };
    if (rec.url === "/api/graph") return { ok: true, status: 200, json: async () => ({ edges: [] }) };
    return { ok: true, status: 200, json: async () => ({}) };
  },
  moduleOverrides: {
    ...reactModules(rt.ReactStub),
    "#board-ui": rt.boardUiStub,
  },
});

const ui = sb.loadModule(uiPath);
const { BoardProvider, BOARD_POLL_MS } = sb.loadModule(path.resolve(FRONTEND, "src/entities/sessions/board.tsx"));

rt.renderComponent(BoardProvider, { children: null });
await rt.flushEffects();
const pollers = rt.getPollers();
for (const p of pollers) {
  await p.fn(new AbortController().signal);
}
const afterInitial = ui.getSharedValue("thinking");

// Second poll tick picks up remote update
remoteUi = { thinking: "full", starred_layout: "rows" };
remoteRevs = { thinking: 2, starred_layout: 1 };
for (const p of pollers) {
  await p.fn(new AbortController().signal);
}
const afterSecondPoll = {
  thinking: ui.getSharedValue("thinking"),
  starred_layout: ui.getSharedValue("starred_layout"),
};

return {
  boardPollMs: BOARD_POLL_MS,
  pollerIntervals: pollers.map((p) => p.intervalMs),
  afterInitial, afterSecondPoll,
};
"""
    )
    assert got["boardPollMs"] == 3000
    assert 3000 in got["pollerIntervals"]
    assert got["afterInitial"] == "off"
    assert got["afterSecondPoll"] == {"thinking": "full", "starred_layout": "rows"}


@needs_node
def test_d10_all_10_shared_keys_update_subscribers_and_mounted_views():
    """D10: remote updates across all 10 shared keys notify subscribers and update mounted stores/views without localStorage reads; quickSwitch.ts remains pure without readRecent/RECENT_KEY."""
    qs_src = (FRONTEND / "src/app/quickSwitch.ts").read_text()
    assert not re.search(r"from\s+['\"](?:react|antd|.*uiState)", qs_src)
    assert "readRecent" not in qs_src
    assert "RECENT_KEY" not in qs_src

    got = _run_node(
        r"""
const rt = makeHookRuntime();
const R = rt.ReactStub;
const sb = makeSandbox({
  pathname: "/sessions",
  moduleOverrides: reactModules(R),
});
const { ui, tabs } = sb;
const thinking = sb.loadModule(path.join(FRONTEND, "src/entities/sessions/thinking.ts"));
const sortChoice = sb.loadModule(path.join(FRONTEND, "src/entities/sessions/sortChoice.ts"));

const fired = [];
for (const k of [
  "tabs", "recent_sessions", "thinking", "sessions_sort", "session_details",
  "panes", "workspace_blocks", "starred_layout", "starred_density", "starred_seen",
]) {
  ui.subscribeUiStateKey(k, () => fired.push(k));
}

ui.applyRemoteUiState({
  tabs: sessionTabs([pin("t1")]),
  recent_sessions: ["alpha"],
  thinking: "off",
  sessions_sort: "name",
  session_details: false,
  panes: { alpha: { tab: "chat", strips: { doing: false, notes: false }, collapsed: false } },
  workspace_blocks: { "w1:sessions": false },
  starred_layout: "cards",
  starred_density: "comfortable",
  starred_seen: { alpha: 1 },
}, undefined, {
  tabs: 1, recent_sessions: 1, thinking: 1, sessions_sort: 1, session_details: 1,
  panes: 1, workspace_blocks: 1, starred_layout: 1, starred_density: 1, starred_seen: 1,
});

const RenderThinking = () => R.createElement("span", null, thinking.useThinkingMode());
const RenderSort = () => R.createElement("span", null, sortChoice.useSavedSort() ?? "none");
const RenderTabs = () => R.createElement("span", null, tabs.useTabs().tabs.map((t) => t.url).join(","));

const renderViews = () => ({
  thinking: rt.renderToHtml(rt.renderComponent(RenderThinking)),
  sort: rt.renderToHtml(rt.renderComponent(RenderSort)),
  tabs: rt.renderToHtml(rt.renderComponent(RenderTabs)),
});
const beforeHtml = renderViews();

fired.length = 0;
ui.applyRemoteUiState({
  tabs: sessionTabs([pin("t1"), tab("t2", "/sessions/s2", "/sessions/pin")]),
  recent_sessions: ["beta", "alpha"],
  thinking: "full",
  sessions_sort: "-cost",
  session_details: true,
  panes: { alpha: { tab: "notes", strips: { doing: true, notes: true }, collapsed: true } },
  workspace_blocks: { "w1:sessions": true },
  starred_layout: "rows",
  starred_density: "compact",
  starred_seen: { alpha: 9 },
}, undefined, {
  tabs: 2, recent_sessions: 2, thinking: 2, sessions_sort: 2, session_details: 2,
  panes: 2, workspace_blocks: 2, starred_layout: 2, starred_density: 2, starred_seen: 2,
});

const afterHtml = renderViews();

return {
  fired: Array.from(new Set(fired)).sort(),
  beforeHtml, afterHtml,
  recent: ui.getSharedValue("recent_sessions"),
  details: ui.getSharedValue("session_details"),
  panes: ui.getSharedValue("panes"),
  blocks: ui.getSharedValue("workspace_blocks"),
  layout: ui.getSharedValue("starred_layout"),
  density: ui.getSharedValue("starred_density"),
  seen: ui.getSharedValue("starred_seen"),
};
"""
    )
    assert got["fired"] == sorted(SHARED_KEYS)
    assert got["beforeHtml"] == {
        "thinking": "<span>off</span>",
        "sort": "<span>name</span>",
        "tabs": "<span>/sessions/pin</span>",
    }
    assert got["afterHtml"] == {
        "thinking": "<span>full</span>",
        "sort": "<span>-cost</span>",
        "tabs": "<span>/sessions/pin,/sessions/s2</span>",
    }
    assert got["recent"] == ["beta", "alpha"]
    assert got["details"] is True
    assert got["panes"] == {"alpha": {"tab": "notes", "strips": {"doing": True, "notes": True}, "collapsed": True}}
    assert got["blocks"] == {"w1:sessions": True}
    assert got["layout"] == "rows"
    assert got["density"] == "compact"
    assert got["seen"] == {"alpha": 9}


@needs_node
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


@needs_node
def test_d11_tabs_module_load_preserves_direct_url_and_no_replacestate():
    """D11: loading tabs.ts on a direct URL like /sessions/alpha has no tab before hydration (there is no pinned Sessions tab) and calls no replaceState/pushState."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
const sb = makeSandbox({
  pathname: "/sessions/alpha",
  search: "?tab=notes",
  hash: "#top",
  moduleOverrides: reactModules(rt.ReactStub),
});
const tabs = sb.tabs;
let preHydrationUrls = null;
rt.renderComponent(() => {
  preHydrationUrls = tabs.useTabs().tabs.map((t) => t.url);
  return null;
});
return {
  historyCalls: sb.historyCalls,
  pathname: sb.location.pathname,
  search: sb.location.search,
  hash: sb.location.hash,
  preHydrationUrls,
};
"""
    )
    assert got["historyCalls"] == []
    assert got["pathname"] == "/sessions/alpha"
    assert got["search"] == "?tab=notes"
    assert got["hash"] == "#top"
    assert got["preHydrationUrls"] == []


@needs_node
def test_d11_tabs_poll_preserves_local_active_scroll_and_handles_closed_or_renamed():
    """D11: remote tabs preserve local active and scroll; closing active selects nearest surviving tab via replaceState; renaming updates URL via replaceState."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
const sb = makeSandbox({
  pathname: "/sessions/alpha",
  localStorage: { "flotilla.active-tab": "t2" },
  moduleOverrides: reactModules(rt.ReactStub),
});
const { ui, tabs } = sb;

ui.applyRemoteUiState({
  session_tabs: sessionTabs([pin("t1"), tab("t2", "/sessions/alpha"), tab("t3", "/sessions/gamma", "/sessions/pin")]),
}, undefined, { session_tabs: 1 });

// Record local scroll on t2 and let debounced PUT settle before simulating remote polls
sb.window.scrollY = 420;
tabs.activate("t3");
tabs.activate("t2");
await sb.advanceTimers(400);
await ui.flushUiState();

// Poll updates t2 url (remote rename alpha -> beta), t2 stays active, scroll preserved, replaceState called
sb.historyCalls.length = 0;
ui.applyRemoteUiState({
  session_tabs: sessionTabs([pin("t1"), tab("t2", "/sessions/beta"), tab("t3", "/sessions/gamma", "/sessions/pin")]),
}, undefined, { session_tabs: 2 });
const afterRenamePoll = {
  active: sb.localStorage.getItem("flotilla.active-tab"),
  pathname: sb.location.pathname,
  historyCalls: [...sb.historyCalls],
};
let renderedScroll = null;
rt.renderComponent(() => {
  const st = tabs.useTabs();
  renderedScroll = st.tabs.find((t) => t.id === "t2")?.scroll ?? null;
  return null;
});

// Now remote closes t2 -> browser selects surviving tab (t3 or t1) via replaceState (never pushState)
sb.historyCalls.length = 0;
ui.applyRemoteUiState({
  session_tabs: sessionTabs([pin("t1"), tab("t3", "/sessions/gamma", "/sessions/pin")], [{ url: "/sessions/beta", from: "/sessions" }]),
}, undefined, { session_tabs: 3 });
const activeAfterClose = rt.renderComponent(() => tabs.useTabs().active);

return {
  afterRenamePoll, renderedScroll, activeAfterClose,
  storedActiveAfterClose: sb.localStorage.getItem("flotilla.active-tab"),
  pathnameAfterClose: sb.location.pathname,
  closeHistoryCalls: sb.historyCalls,
};
"""
    )
    assert got["afterRenamePoll"]["active"] == "t2"
    assert got["afterRenamePoll"]["pathname"] == "/sessions/beta"
    assert any(
        c["kind"] == "replaceState" and c["url"] == "/sessions/beta" for c in got["afterRenamePoll"]["historyCalls"]
    )
    assert all(c["kind"] != "pushState" for c in got["afterRenamePoll"]["historyCalls"])
    assert got["renderedScroll"] == 420
    assert got["activeAfterClose"] in ("t1", "t3")
    assert got["storedActiveAfterClose"] == got["activeAfterClose"]
    assert got["pathnameAfterClose"] in ("/sessions/pin", "/sessions/gamma")
    assert all(c["kind"] != "pushState" for c in got["closeHistoryCalls"])
    assert any(c["kind"] == "replaceState" for c in got["closeHistoryCalls"])


@needs_node
@pytest.mark.parametrize("name,existing", [("alpha", True), ("gamma", False)])
def test_d11_tabs_direct_non_root_url_startup_focuses_existing_or_opens_on_top(name, existing):
    """D11: focus an existing tab without writing, or append and persist a new one."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
const sb = makeSandbox({
  pathname: "/sessions/" + ARGS.name,
  moduleOverrides: reactModules(rt.ReactStub),
  fetchHandler: ARGS.existing ? undefined : async (rec) => {
    const state = rec.body ? rec.body.state : {};
    return { ok: true, status: 200, json: async () => ({ state, revs: { session_tabs: 2 } }) };
  },
});
const { ui, tabs } = sb;
const initial = [pin("t1")];
if (ARGS.existing) initial.push(tab("t2", "/sessions/alpha"));
ui.applyRemoteUiState({ session_tabs: sessionTabs(initial) }, undefined, { session_tabs: 1 });
await sb.advanceTimers(400);
const snap = rt.renderComponent(() => tabs.useTabs());
return {
  active: snap.active, stored: sb.localStorage.getItem("flotilla.active-tab"), puts: sb.puts,
  urls: snap.tabs.map((t) => t.url), activeUrl: snap.tabs.find((t) => t.id === snap.active)?.url,
};
""",
        args={"name": name, "existing": existing},
    )
    if existing:
        assert got["active"] == got["stored"] == "t2"
        assert got["puts"] == []
    else:
        assert got["urls"] == ["/sessions/pin", "/sessions/gamma"]
        assert got["activeUrl"] == "/sessions/gamma"
        assert len(got["puts"]) == 1
        assert [t["url"] for t in got["puts"][0]["body"]["state"]["session_tabs"]["tabs"]] == got["urls"]


@needs_node
def test_d11_rename_session_tabs_updates_shared_tabs_and_recent_sessions():
    """D11: renameSessionTabs updates shared tabs (including closed) and recent_sessions in uiState and schedules a PUT."""
    got = _run_node(
        r"""
const c = makeClock();
const srv = makeFakeServe(c, {
  session_tabs: sessionTabs([pin("t1"), tab("t2", "/sessions/alpha?tab=notes")], [{ url: "/grid?s=alpha,other", from: "/overview" }]),
  recent_sessions: ["alpha", "other"],
});
const sb = makeSandbox({
  clock: c,
  pathname: "/sessions/alpha",
  fetchHandler: (rec) => srv.handle("d1", rec),
});
const { ui, tabs } = sb;

ui.applyRemoteUiState(srv.state, undefined, srv.revs);

tabs.renameSessionTabs("alpha", "beta");
await c.advanceTimers(400);

return {
  session_tabs: ui.getSharedValue("session_tabs"),
  recent: ui.getSharedValue("recent_sessions"),
  puts: sb.puts,
  legacyTabsKey: sb.localStorage.getItem("flotilla.tabs"),
  legacyRecentKey: sb.localStorage.getItem("flotilla.recent-sessions"),
};
"""
    )
    assert got["session_tabs"]["tabs"][1]["url"] == "/sessions/beta?tab=notes"
    assert got["session_tabs"]["closed"] == [{"url": "/grid?s=beta%2Cother", "from": "/overview"}]
    assert got["recent"] == ["beta", "other"]
    assert len(got["puts"]) == 1
    assert got["legacyTabsKey"] is None
    assert got["legacyRecentKey"] is None


@needs_node
def test_d11_tabs_direct_url_removes_matching_route_from_closed():
    """D11: opening a direct non-root URL on hydration removes matching route entries from closed."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
const c = makeClock();
const srv = makeFakeServe(c, {
  session_tabs: {
    tabs: [
      pin("t1"),
    ],
    closed: [
      { url: "/sessions/gamma?tab=notes", from: "/sessions" },
      { url: "/sessions/beta", from: "/sessions" },
    ],
  },
});
const sb = makeSandbox({
  clock: c,
  pathname: "/sessions/gamma",
  fetchHandler: (rec) => srv.handle("d1", rec),
  moduleOverrides: reactModules(rt.ReactStub),
});
const { ui, tabs } = sb;

ui.applyRemoteUiState(srv.state, undefined, srv.revs);
await c.advanceTimers(400);
await ui.flushUiState();

const snap = rt.renderComponent(() => tabs.useTabs());
return {
  urls: snap.tabs.map((t) => t.url),
  closed: snap.closed,
  puts: sb.puts,
};
"""
    )
    assert got["urls"] == ["/sessions/pin", "/sessions/gamma"]
    assert got["closed"] == [{"url": "/sessions/beta", "from": "/sessions"}]
    assert len(got["puts"]) == 1
    assert got["puts"][0]["body"]["state"]["session_tabs"]["closed"] == [{"url": "/sessions/beta", "from": "/sessions"}]


@needs_node
def test_d11_tabs_seed_rejected_by_server_without_tabs_resets_to_default():
    """D11/D8: when a legacy tabs seed PUT is rejected by server state lacking tabs, tabs.ts resets to defaultState instead of keeping rejected legacy tabs."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
const legacyTabs = {
  tabs: [
    { id: "t1", url: "/sessions", pinned: true, from: null, used: 10 },
    { id: "t2", url: "/sessions/alpha", pinned: false, from: "/sessions", used: 20 },
  ],
  active: "t2",
  closed: [],
};
const sb = makeSandbox({
  pathname: "/sessions",
  localStorage: {
    "flotilla.tabs": JSON.stringify(legacyTabs),
  },
  // Another browser wrote thinking first. The server rejects the seed.
  fetchHandler: async () => ({
    ok: true, status: 200, json: async () => ({ state: { thinking: "short" }, revs: { thinking: 1 } }),
  }),
  moduleOverrides: reactModules(rt.ReactStub),
});
const { ui, tabs } = sb;

ui.applyRemoteUiState({}, undefined, {});
await ui.flushUiState();
await sb.advanceTimers(0);

const snap = rt.renderComponent(() => tabs.useTabs());
return {
  urls: snap.tabs.map((t) => t.url),
  active: snap.active,
  sharedTabs: ui.getSharedValue("session_tabs") ?? null,
  thinking: ui.getSharedValue("thinking") ?? null,
};
"""
    )
    assert got["urls"] == []
    assert got["sharedTabs"] is None
    assert got["thinking"] == "short"


@needs_node
def test_d11_tabs_and_ui_state_load_in_minimal_sessions_table_sandbox():
    """D11: tabs.ts and uiState.ts load cleanly in test_sessions_table.py's minimal vm sandbox without timers/fetch/AbortController."""
    got = _run_node(
        r"""
const fakeProxy = new Proxy(function () { return fakeProxy; }, {
  get(_t, p) {
    if (p === "__esModule") return true;
    if (p === Symbol.toPrimitive) return () => "";
    return fakeProxy;
  },
  apply() { return fakeProxy; },
});
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c)) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}
const loaded = new Map();
function loadMinimal(abs) {
  const norm = path.resolve(abs);
  if (loaded.has(norm)) return loaded.get(norm).exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(norm, "utf8"), {
    fileName: norm,
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  });
  const mod = { exports: {} };
  loaded.set(norm, mod);
  const req = (id) => {
    if (id === "react" || id === "react/jsx-runtime") return require(id);
    if (id.startsWith(".")) return loadMinimal(resolveFile(path.dirname(norm), id));
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports, module: mod, require: req, console, Date, Math, Intl, Set, Map, Array, Object,
    JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp,
    URL, URLSearchParams,
    window: fakeProxy, document: fakeProxy, navigator: fakeProxy, location: fakeProxy,
    localStorage: fakeProxy, sessionStorage: fakeProxy,
  });
  return mod.exports;
}
const ui = loadMinimal(path.join(FRONTEND, "src/app/uiState.ts"));
const tabs = loadMinimal(path.join(FRONTEND, "src/app/tabs.ts"));
return {
  hasRouteKey: typeof tabs.routeKey === "function",
  hydrated: ui.isUiStateHydrated(),
};
"""
    )
    assert got == {"hasRouteKey": True, "hydrated": False}


@needs_node
def test_d9_two_device_concurrent_tab_and_map_edits_merge_across_409():
    """D9 (s1): concurrent tab edits and map edits (panes, workspace_blocks, starred_seen) merge across 409 without clobbering or jumping A's active tab."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock, {
  session_tabs: sessionTabs([pin()]),
  panes: { s1: { tab: "chat", strips: { doing: false, notes: false } } },
  workspace_blocks: { "w1:sessions": false },
  starred_seen: { s1: 5 },
});
const A = makeDevice("A", srv, clock);
const B = makeDevice("B", srv, clock);
await A.poll();
await B.poll();

// Part 1: concurrent tab opens
A.tabs.openUrl("/sessions/alpha");
await clock.advanceTimers(400);
B.tabs.openUrl("/workspaces/w1");
await clock.advanceTimers(400);
await A.poll();
await B.poll();

const afterTabsA = A.view();
const afterTabsB = B.view();
const afterTabsSrv = cloneJson(srv.state.session_tabs);
const tabRev = srv.revs.session_tabs;

// Part 2: concurrent map updates across 409
A.ui.updateSharedValue("panes", (cur) => ({ ...(cur || {}), s2: { tab: "git", strips: { doing: true, notes: false } } }));
A.ui.updateSharedValue("workspace_blocks", (cur) => ({ ...(cur || {}), "w1:notes": true }));
A.ui.updateSharedValue("starred_seen", (cur) => ({ ...(cur || {}), s2: 10 }));
await clock.advanceTimers(400);

// B is stale (has not polled A's map updates yet)
B.ui.updateSharedValue("panes", (cur) => ({ ...(cur || {}), s3: { tab: "notes", strips: { doing: false, notes: true } } }));
B.ui.updateSharedValue("workspace_blocks", (cur) => ({ ...(cur || {}), "w1:messages": true }));
B.ui.updateSharedValue("starred_seen", (cur) => ({ ...(cur || {}), s3: 12 }));
await clock.advanceTimers(400);
await A.poll();
await B.poll();

return {
  afterTabsA, afterTabsB, afterTabsSrv, tabRev,
  srvPanes: srv.state.panes,
  srvBlocks: srv.state.workspace_blocks,
  srvSeen: srv.state.starred_seen,
  aPanes: A.ui.getSharedValue("panes"),
  bPanes: B.ui.getSharedValue("panes"),
  aBlocks: A.ui.getSharedValue("workspace_blocks"),
  bBlocks: B.ui.getSharedValue("workspace_blocks"),
  aSeen: A.ui.getSharedValue("starred_seen"),
  bSeen: B.ui.getSharedValue("starred_seen"),
};
"""
    )
    srv_urls = [t["url"] for t in got["afterTabsSrv"]["tabs"]]
    assert set(srv_urls) == {"/sessions/pin", "/sessions/alpha", "/workspaces/w1"}
    assert len(srv_urls) == 3
    assert got["afterTabsA"]["urls"] == got["afterTabsB"]["urls"]
    assert set(got["afterTabsA"]["urls"]) == {"/sessions/pin", "/sessions/alpha", "/workspaces/w1"}
    assert got["afterTabsA"]["url"] == "/sessions/alpha"
    assert got["afterTabsB"]["url"] == "/workspaces/w1"
    assert got["tabRev"] == 3

    expected_panes = {
        "s1": {"tab": "chat", "strips": {"doing": False, "notes": False}},
        "s2": {"tab": "git", "strips": {"doing": True, "notes": False}},
        "s3": {"tab": "notes", "strips": {"doing": False, "notes": True}},
    }
    expected_blocks = {"w1:sessions": False, "w1:notes": True, "w1:messages": True}
    expected_seen = {"s1": 5, "s2": 10, "s3": 12}
    for source in ("srv", "a", "b"):
        assert got[source + "Panes"] == expected_panes
        assert got[source + "Blocks"] == expected_blocks
        assert got[source + "Seen"] == expected_seen


@needs_node
def test_d9_failed_put_retries_without_reversion_or_unhandled_rejection():
    """D9 (s2): failed PUT (network error or 5xx) produces zero unhandled rejections, intervening GET polls do not revert pending local tabs, and retry persists on recovery."""
    got = _run_node(
        r"""
const unhandled = [];
process.on("unhandledRejection", (e) => unhandled.push("process:" + String(e)));

const clock = makeClock();
const srv = makeFakeServe(clock, {
  session_tabs: sessionTabs([pin()]),
  thinking: "short",
});
const A = makeDevice("A", srv, clock);
A.sb.window.addEventListener("unhandledrejection", (e) => unhandled.push("window:" + String(e?.reason ?? e)));
await A.poll();

async function retry(failure, value, url) {
  srv[failure] = value;
  if (failure === "failPutStatus") A.tabs.openUrl("/sessions");
  A.tabs.openUrl(url);
  await clock.advanceTimers(500);
  await A.poll();
  const during = { view: A.view(), server: srv.urls };
  srv[failure] = failure === "failPut" ? false : 0;
  for (let i = 0; i < 15 && !srv.urls.includes(url); i++) await clock.advanceTimers(2000);
  await A.poll();
  return { during, view: A.view(), server: srv.urls };
}
const network = await retry("failPut", true, "/sessions/alpha");
const unavailable = await retry("failPutStatus", 503, "/sessions/beta");
return { unhandled, network, unavailable };
"""
    )
    assert got["unhandled"] == []
    assert got["network"]["during"]["server"] == ["/sessions/pin"]
    assert "/sessions/beta" not in got["unavailable"]["during"]["server"]
    for result, url in ((got["network"], "/sessions/alpha"), (got["unavailable"], "/sessions/beta")):
        assert url in result["during"]["view"]["urls"]
        assert url in result["view"]["urls"]
        assert url in result["server"]


@needs_node
def test_d9_d11_plain_tab_switches_produce_zero_puts_and_zero_events():
    """D9/D11 (s3): after opening tabs settles, 50 tabs.activate switches across devices emit 0 PUTs and 0 server events."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock, {
  session_tabs: sessionTabs([pin()]),
});
const A = makeDevice("A", srv, clock);
const B = makeDevice("B", srv, clock);
await A.poll();
await B.poll();

for (let i = 0; i < 6; i++) {
  A.tabs.openUrl(`/sessions/s${i}?tab=chat`, { background: true });
}
await clock.advanceTimers(400);
await B.poll();

const ids = A.view().tabs.map((_, i) => A.ui.getSharedValue("session_tabs").tabs[i].id);
const eventsBefore = srv.events.length;
const aPutsBefore = A.puts.length;
const bPutsBefore = B.puts.length;

for (let i = 0; i < 50; i++) {
  A.tabs.activate(ids[i % ids.length]);
  B.tabs.activate(ids[(i + 2) % ids.length]);
  await clock.advanceTimers(320);
  if (i % 10 === 0) {
    await B.poll();
    await A.poll();
  }
}
await clock.advanceTimers(400);
await B.poll();
await A.poll();

return {
  aNewPuts: A.puts.length - aPutsBefore,
  bNewPuts: B.puts.length - bPutsBefore,
  newEvents: srv.events.length - eventsBefore,
  aUrls: A.view().urls,
  bUrls: B.view().urls,
  aActive: A.view().active,
  bActive: B.view().active,
};
"""
    )
    assert got["aNewPuts"] == 0
    assert got["bNewPuts"] == 0
    assert got["newEvents"] == 0
    assert got["aUrls"] == got["bUrls"]
    assert len(got["aUrls"]) == 7
    assert got["aActive"] != got["bActive"]


@needs_node
@pytest.mark.parametrize("device,stored_query,direct_query,puts", [("A", "", "?tab=git", 1), ("B", "?tab=git", "", 0)])
def test_d11_direct_url_query_updates_existing_tab_and_bare_url_preserves_query(
    device, stored_query, direct_query, puts
):
    """D11: explicit query updates a bare tab, a bare URL preserves its query."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock, {
  session_tabs: sessionTabs([pin(), tab("a", "/sessions/alpha" + ARGS.stored)]),
});
const client = makeDevice(ARGS.name, srv, clock, { startUrl: "/sessions/alpha" + ARGS.direct });
await client.poll();
await clock.advanceTimers(400);
return { view: client.view(), urls: srv.urls, puts: client.puts.length, events: srv.events.length };
""",
        args={"stored": stored_query, "direct": direct_query, "name": device},
    )
    expected = ["/sessions/pin", "/sessions/alpha?tab=git"]
    assert got["view"]["urls"] == expected
    assert got["view"]["active"] == "a"
    assert got["urls"] == expected
    assert got["puts"] == puts
    if not puts:
        assert got["events"] == 0


@needs_node
def test_d8_d11_seed_race_with_direct_url_adopts_winner_and_reapplies_direct_url():
    """D8/D11 (s5): on empty server, when A's seed wins over B's seed + direct URL /sessions/q, B drops its legacy tabs, adopts A's tabs, and re-applies /sessions/q."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock);
const makeLegacy = (urls) => ({
  "flotilla.tabs": JSON.stringify({
    tabs: urls.map((u, i) => ({ id: "L" + i + u, url: u, pinned: i === 0, from: null, used: i })),
    active: "L0" + urls[0],
    closed: [],
  }),
});
const A = makeDevice("A", srv, clock, {
  startUrl: "/",
  localStorage: makeLegacy(["/sessions/p0", "/sessions/a1", "/sessions/a2", "/workspaces/wa"]),
});
const B = makeDevice("B", srv, clock, {
  startUrl: "/sessions/q",
  localStorage: makeLegacy(["/sessions/p0", "/sessions/b1"]),
});

await Promise.all([A.poll(), B.poll()]);
await clock.advanceTimers(1000);
await A.poll();
await B.poll();

return {
  srvUrls: srv.urls,
  aView: A.view(),
  bView: B.view(),
};
"""
    )
    assert "/sessions/b1" not in got["srvUrls"]
    assert set(got["srvUrls"]) == {"/sessions/p0", "/sessions/a1", "/sessions/a2", "/workspaces/wa", "/sessions/q"}
    assert got["aView"]["urls"] == got["bView"]["urls"]
    assert got["bView"]["url"] == "/sessions/q"


@needs_node
def test_d9_pre_hydration_click_queues_without_put_and_merges_with_server_tabs():
    """D9 (s6): clicking tabs.openUrl before first GET resolves emits 0 pre-hydration PUTs and merges cleanly onto all server tabs after hydration."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock, {
  session_tabs: {
    tabs: ["/sessions/pin", "/sessions/a", "/sessions/b", "/workspaces/w"].map((u, i) => ({
      id: "x" + i,
      url: u,
      pinned: i === 0,
      from: null,
    })),
    closed: [],
  },
});
const A = makeDevice("A", srv, clock, { startUrl: "/" });
const releaseGet = srv.holdNextGet();
const pollPromise = A.poll();

// Click before first GET /api/ui-state resolves
A.tabs.openUrl("/sessions/c");
await clock.advanceTimers(400);
const putsBeforeHydration = A.puts.length;

releaseGet();
await pollPromise;
await clock.advanceTimers(400);
await A.poll();

return {
  putsBeforeHydration,
  srvUrls: srv.urls,
  aView: A.view(),
};
"""
    )
    assert got["putsBeforeHydration"] == 0
    assert set(got["srvUrls"]) == {"/sessions/pin", "/sessions/a", "/sessions/b", "/workspaces/w", "/sessions/c"}
    assert len(got["srvUrls"]) == 5
    assert got["aView"]["url"] == "/sessions/c"


@needs_node
def test_d9_visibility_wakeup_refetches_before_queued_write():
    """D9: transitioning document.visibilityState from 'hidden' to 'visible' triggers a fresh GET before sending queued writes."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock, {
  thinking: "off",
  session_tabs: sessionTabs([pin()]),
});
const A = makeDevice("A", srv, clock);
const B = makeDevice("B", srv, clock);
await A.poll();
await B.poll();

// B updates server while A is hidden
A.sb.document.visibilityState = "hidden";
A.sb.document.dispatchEvent({ type: "visibilitychange" });
await clock.flushMicrotasks();

B.ui.setSharedValue("thinking", "full");
B.tabs.openUrl("/sessions/beta");
await clock.advanceTimers(400);

const reqsBeforeWake = A.sb.fetchRequests.length;
const getsBeforeWake = A.gets.length;

// A returns visible and queues a local tab edit
A.sb.document.visibilityState = "visible";
A.sb.document.dispatchEvent({ type: "visibilitychange" });
A.tabs.openUrl("/sessions/gamma");
await clock.flushMicrotasks();
const methodsRightAfterWake = A.sb.fetchRequests.slice(reqsBeforeWake).map((r) => r.method);

await clock.advanceTimers(400);
await A.poll();

return {
  getsAddedRightAfterWake: A.gets.length - getsBeforeWake,
  methodsRightAfterWake,
  aThinking: A.ui.getSharedValue("thinking"),
  srvUrls: srv.urls,
  aUrls: A.view().urls,
};
"""
    )
    assert got["getsAddedRightAfterWake"] >= 1
    assert got["methodsRightAfterWake"][0] == "GET"
    assert got["aThinking"] == "full"
    assert set(got["srvUrls"]) == {"/sessions/pin", "/sessions/beta", "/sessions/gamma"}
    assert set(got["aUrls"]) == {"/sessions/pin", "/sessions/beta", "/sessions/gamma"}


@needs_node
def test_d11_concurrent_same_route_open_deduplicates_on_409_and_pre_hydration():
    """D11: concurrent openUrl('/sessions/x') deduplicates on 409 replay, and pre-hydration openUrl('/sessions/x') deduplicates against server tabs (N4 of specs/nav-not-tabs.md)."""
    got = _run_node(
        r"""
// Part 1: Two hydrated devices concurrently open /sessions/x before polling each other -> 409 replay deduplicates
const c1 = makeClock();
const srv1 = makeFakeServe(c1, {
  session_tabs: sessionTabs([pin("t0")]),
});
const A = makeDevice("A", srv1, c1);
const B = makeDevice("B", srv1, c1);
await A.poll();
await B.poll();

A.tabs.openUrl("/sessions/x");
await c1.advanceTimers(400);
B.tabs.openUrl("/sessions/x");
await c1.advanceTimers(400);
await A.poll();
await B.poll();

const part1 = {
  srvUrls: srv1.urls,
  aView: A.view(),
  bView: B.view(),
};

// Part 2: Pre-hydration openUrl('/sessions/x') before GET resolves when server already has ['/sessions/pin', '/sessions/x']
const c2 = makeClock();
const srv2 = makeFakeServe(c2, {
  session_tabs: sessionTabs([pin("t0"), tab("t1", "/sessions/x", "/sessions/pin")]),
});
const C = makeDevice("C", srv2, c2, { startUrl: "/" });
const releaseGet = srv2.holdNextGet();
const pollP = C.poll();

C.tabs.openUrl("/sessions/x");
await c2.advanceTimers(400);
const putsBeforeHydration = C.puts.length;

releaseGet();
await pollP;
await c2.advanceTimers(400);
await C.poll();

const part2 = {
  putsBeforeHydration,
  srvUrls: srv2.urls,
  cView: C.view(),
};

return { part1, part2 };
"""
    )
    assert got["part1"]["srvUrls"] == ["/sessions/pin", "/sessions/x"]
    for device in ("aView", "bView"):
        assert got["part1"][device]["urls"] == ["/sessions/pin", "/sessions/x"]
        assert got["part1"][device]["url"] == "/sessions/x"

    assert got["part2"]["putsBeforeHydration"] == 0
    assert got["part2"]["srvUrls"] == ["/sessions/pin", "/sessions/x"]
    assert got["part2"]["cView"]["urls"] == ["/sessions/pin", "/sessions/x"]
    assert got["part2"]["cView"]["url"] == "/sessions/x"


@needs_node
def test_d8_failed_seed_retries_as_seed_and_does_not_overwrite_winner():
    """D8: failed initial seed PUT keeps seed=true across retries so it does not overwrite a winning seed, and pre-hydration tab clicks during a rejected seed replay onto winner's tabs."""
    got = _run_node(
        r"""
const makeLegacy = (thinking, urls) => ({
  "flotilla.thinking": thinking,
  "flotilla.tabs": JSON.stringify({
    tabs: urls.map((u, i) => ({ id: "L" + i + u, url: u, pinned: i === 0, from: null, used: i })),
    active: "L0" + urls[0],
    closed: [],
  }),
});

// Part 1: Failed initial seed PUT retries with seed: true and adopts winner B's state
const c1 = makeClock();
const srv1 = makeFakeServe(c1);
const A1 = makeDevice("A1", srv1, c1, {
  startUrl: "/",
  localStorage: makeLegacy("full", ["/sessions/pin", "/sessions/legacyA"]),
});
const B1 = makeDevice("B1", srv1, c1, {
  startUrl: "/",
  localStorage: makeLegacy("off", ["/sessions/pin", "/sessions/winnerB"]),
});

srv1.failPut = true;
await A1.poll();
await c1.advanceTimers(400);

srv1.failPut = false;
await B1.poll();
await B1.ui.flushUiState();

for (let i = 0; i < 15; i++) {
  await c1.advanceTimers(2000);
}
await A1.poll();

const part1 = {
  aPuts: A1.puts,
  srvThinking: srv1.state.thinking,
  srvUrls: srv1.urls,
  srvRevs: srv1.revs,
  aThinking: A1.ui.getSharedValue("thinking"),
  aView: A1.view(),
  bView: B1.view(),
};

// Part 2: Pre-hydration tab click /sessions/pre + legacy tabs while initial seed PUT is rejected
const c2 = makeClock();
const srv2 = makeFakeServe(c2);
const A2 = makeDevice("A2", srv2, c2, {
  startUrl: "/",
  localStorage: makeLegacy("off", ["/sessions/pin", "/sessions/winnerA"]),
});
const B2 = makeDevice("B2", srv2, c2, {
  startUrl: "/",
  localStorage: makeLegacy("full", ["/sessions/pin", "/sessions/legacyB"]),
});

const releaseBGet = srv2.holdNextGet();
const bPollP = B2.poll();
B2.tabs.openUrl("/sessions/pre");

// Hold B2's seed PUT right after releasing B2's GET so A2 wins the empty server first
const releaseBPut = srv2.holdNextPut();
releaseBGet();
await bPollP;
await c2.flushMicrotasks();

await A2.poll();
await A2.ui.flushUiState();

// Release B2's held seed PUT -> rejected by A2's winning state; /sessions/pre replays onto winnerA's tabs
releaseBPut();
await c2.advanceTimers(500);
await B2.ui.flushUiState();
await c2.advanceTimers(500);
await A2.poll();
await B2.poll();

const part2 = {
  bSeedPuts: B2.puts.filter((p) => p.body && p.body.seed === true),
  srvUrls: srv2.urls,
  aView: A2.view(),
  bView: B2.view(),
};

return { part1, part2 };
"""
    )
    assert len(got["part1"]["aPuts"]) >= 2
    assert all(p["body"].get("seed") is True for p in got["part1"]["aPuts"])
    assert got["part1"]["srvThinking"] == "off"
    assert got["part1"]["srvUrls"] == ["/sessions/pin", "/sessions/winnerB"]
    assert got["part1"]["srvRevs"] == {"thinking": 1, "session_tabs": 1}
    assert got["part1"]["aThinking"] == "off"
    assert got["part1"]["aView"]["urls"] == ["/sessions/pin", "/sessions/winnerB"]
    assert got["part1"]["bView"]["urls"] == ["/sessions/pin", "/sessions/winnerB"]

    assert len(got["part2"]["bSeedPuts"]) == 1
    assert "/sessions/legacyB" not in got["part2"]["srvUrls"]
    assert set(got["part2"]["srvUrls"]) == {"/sessions/pin", "/sessions/winnerA", "/sessions/pre"}
    assert len(got["part2"]["srvUrls"]) == 3
    assert got["part2"]["aView"]["urls"] == got["part2"]["bView"]["urls"]
    assert got["part2"]["bView"]["url"] == "/sessions/pre"


OLD_TABS = {
    "tabs": [
        {"id": "p", "url": "/sessions/pin", "pinned": True, "from": None},
        {"id": "o", "url": "/overview", "pinned": False, "from": "/sessions/pin"},
        {"id": "a", "url": "/sessions/alpha", "pinned": False, "from": "/sessions"},
        {"id": "w", "url": "/workspaces/w1", "pinned": False, "from": None},
    ],
    "closed": [{"url": "/overview", "from": None}, {"url": "/sessions/beta", "from": "/sessions"}],
}


@needs_node
def test_n10_old_tabs_copy_seeds_session_tabs_without_page_addresses_and_writes_no_tabs():
    """N10: a server holding only the old `tabs` key is copied once into session_tabs: page addresses (Overview, and the
    closed Overview) are dropped, tab addresses and their order stay; no PUT the new build makes carries `tabs`, and the
    old key is left as it was."""
    got = _run_node(
        r"""
const { clock, srv, A } = await copyOldTabs(ARGS.oldTabs);
A.tabs.openUrl("/sessions/gamma", { background: true });
await clock.advanceTimers(400);
await A.poll();

return {
  session: srv.state.session_tabs,
  oldKept: srv.state.tabs,
  view: A.view(),
  putBodies: A.puts.map((r) => r.body),
};
""",
        args={"oldTabs": OLD_TABS},
    )
    urls = [t["url"] for t in got["session"]["tabs"]]
    assert "/sessions/gamma" in urls, f"the tab opened in the background must be kept: {urls}"
    copied = [u for u in urls if u != "/sessions/gamma"]
    assert copied == ["/sessions/pin", "/sessions/alpha", "/workspaces/w1"], (
        f"page addresses must be dropped, order kept: {urls}"
    )
    assert got["session"]["closed"] == [{"url": "/sessions/beta", "from": "/sessions"}], got["session"]
    assert got["oldKept"] == OLD_TABS, "the old tabs key must be left as the old build wrote it"
    assert got["putBodies"], "the copy and the edits must reach the server"
    with_tabs = [b for b in got["putBodies"] if "tabs" in (b.get("state") or {})]
    assert with_tabs == [], f"the new build must never write the old tabs key: {with_tabs}"


@needs_node
def test_n10_copy_happens_once_later_session_tabs_are_not_replaced_by_old_tabs():
    """N10: after the copy, a close made on another device is kept: the first device's next poll does not copy the old
    tabs key again, so the closed tab does not come back."""
    got = _run_node(
        r"""
const { clock, srv, A } = await copyOldTabs(ARGS.oldTabs);

const B = makeDevice("B", srv, clock);
await B.poll();
const alpha = B.ui.getSharedValue("session_tabs").tabs.find((t) => t.url === "/sessions/alpha");
B.tabs.closeTab(alpha.id);
await clock.advanceTimers(400);
await A.poll();
await B.poll();

return {
  session: srv.state.session_tabs,
  aUrls: A.view().urls,
  bUrls: B.view().urls,
};
""",
        args={"oldTabs": OLD_TABS},
    )
    urls = [t["url"] for t in got["session"]["tabs"]]
    assert "/sessions/alpha" not in urls, f"the closed tab must stay closed: {urls}"
    assert "/sessions/alpha" not in got["aUrls"], f"device A must not bring the old copy back: {got['aUrls']}"
    assert "/sessions/alpha" not in got["bUrls"], got["bUrls"]


@needs_node
def test_n10_old_build_write_to_tabs_after_the_copy_is_ignored():
    """N10: after the copy, a write to the old `tabs` key by an old build leaves the new build's strip and session_tabs
    as they were: the new build reads and writes only session_tabs."""
    got = _run_node(
        r"""
const { clock, srv, A } = await copyOldTabs(ARGS.oldTabs);
const urlsBefore = A.view().urls;
const sessionBefore = cloneJson(srv.state.session_tabs);

// an old build saves its own tab list under `tabs` on the same server
await srv.handle("OLD", {
  method: "PUT",
  url: "/api/ui-state",
  body: { state: { tabs: { tabs: [tab("x", "/sessions/old-build", null)], closed: [] } } },
});
await A.poll();
await clock.advanceTimers(400);
await A.poll();

return {
  oldWritten: srv.state.tabs,
  urlsBefore,
  urlsAfter: A.view().urls,
  sessionBefore,
  sessionAfter: srv.state.session_tabs,
};
""",
        args={"oldTabs": OLD_TABS},
    )
    assert [t["url"] for t in got["oldWritten"]["tabs"]] == ["/sessions/old-build"], (
        "the old build's write must land under tabs"
    )
    assert got["urlsAfter"] == got["urlsBefore"], f"the new build must ignore the old tabs key: {got['urlsAfter']}"
    assert "/sessions/old-build" not in got["urlsAfter"]
    assert got["sessionAfter"] == got["sessionBefore"], "session_tabs must not change from an old build's write"


@needs_node
def test_workspace_delete_drops_its_pinned_tab_from_session_tabs():
    """Workspace delete rule from the brief (no item id): deleting a workspace drops its tab even when the tab is pinned;
    the other tabs stay. Runs the entities/workspaces remove() operation with a confirm that runs its action at once."""
    got = _run_node(
        r"""
const clock = makeClock();
const srv = makeFakeServe(clock, {
  session_tabs: {
    tabs: [
      pin(),
      { id: "w", url: "/workspaces/w1", pinned: true, from: null },
      tab("a", "/sessions/alpha"),
    ],
    closed: [],
  },
});
const deleted = [];
const origHandle = srv.handle;
srv.handle = async (devName, rec) => {
  if (rec.method !== "GET" && String(rec.url).includes("/workspaces/w1")) {
    deleted.push(rec.method + " " + rec.url);
    return { ok: true, status: 200, json: async () => ({}) };
  }
  return origHandle(devName, rec);
};
const A = makeDevice("A", srv, clock, { startUrl: "/sessions/alpha" });
await A.poll();
await clock.advanceTimers(400);
const before = A.view().urls;

const ops = A.sb.loadModule(path.join(FRONTEND, "src/entities/workspaces/operations.tsx"));
const confirm = {
  run: async (opts) => { await opts.action(new AbortController().signal); return true; },
};
await ops.remove(confirm, { id: "w1", name: "Work", sessions: [], notes: [] }, async () => {});
await clock.advanceTimers(400);
await A.poll();

return {
  deleted, before,
  after: A.view().urls,
  session: srv.state.session_tabs,
};
"""
    )
    assert got["deleted"], "the workspace delete must reach the server"
    assert got["before"] == ["/sessions/pin", "/workspaces/w1", "/sessions/alpha"], got["before"]
    assert got["after"] == ["/sessions/pin", "/sessions/alpha"], (
        f"the deleted workspace's pinned tab must go: {got['after']}"
    )
    assert [t["url"] for t in got["session"]["tabs"]] == ["/sessions/pin", "/sessions/alpha"], got["session"]


@needs_node
def test_d12_local_keys_never_sent_or_overwritten_by_ui_state():
    """D12: flotilla.active-tab, flotilla.notify, flotilla.theme, flotilla.chunk-reload-at, and flotilla.answer-drafts stay local and untouched by uiState."""
    got = _run_node(
        r"""
const sb = makeSandbox({
  localStorage: {
    "flotilla.active-tab": "t-local",
    "flotilla.notify": JSON.stringify({ on: false, messages: false }),
    "flotilla.theme": "dark",
  },
  sessionStorage: {
    "flotilla.chunk-reload-at": "12345",
    "flotilla.answer-drafts": JSON.stringify({ "a:q1": [{ picked: ["yes"], other: "" }] }),
  },
});
const ui = sb.ui;
const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const theme = sb.loadModule(path.join(FRONTEND, "src/app/theme.tsx"));
const chunkReload = sb.loadModule(path.join(FRONTEND, "src/app/chunkReload.ts"));
const answerDrafts = sb.loadModule(path.join(FRONTEND, "src/entities/sessions/answerDrafts.ts"));

ui.applyRemoteUiState({});
await Promise.resolve();
await Promise.resolve();

prefs.setPrefs({ on: false, messages: false });
theme.setThemeMode("light");
chunkReload.reloadOnce(sb.window, 99999);
answerDrafts.setAnswerDraft("a:q1", 0, { picked: ["no"], other: "" }, [{ picked: ["yes"], other: "" }]);
await sb.advanceTimers(500);

return {
  puts: sb.puts,
  activeTab: sb.localStorage.getItem("flotilla.active-tab"),
  notify: JSON.parse(sb.localStorage.getItem("flotilla.notify")),
  theme: sb.localStorage.getItem("flotilla.theme"),
  chunkReload: sb.sessionStorage.getItem("flotilla.chunk-reload-at"),
  drafts: JSON.parse(sb.sessionStorage.getItem("flotilla.answer-drafts")),
};
"""
    )
    assert got["puts"] == []
    assert got["activeTab"] == "t-local"
    assert got["notify"]["on"] is False
    assert got["notify"]["messages"] is False
    assert got["theme"] == "light"
    assert got["chunkReload"] == "99999"
    assert got["drafts"]["a:q1"][0]["picked"] == ["no"]


@needs_node
def test_d12_notify_prefs_messages_default_true_and_persists_locally():
    """D12: NotifyPrefs.messages defaults to true even when missing in saved flotilla.notify, and setPrefs({ messages: false }) persists locally."""
    got = _run_node(
        r"""
const rt1 = makeHookRuntime();
const sb1 = makeSandbox({
  moduleOverrides: {
    "__react__": rt1.ReactStub,
    "react": rt1.ReactStub,
  },
});
const prefs1 = sb1.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const defVal = rt1.renderComponent(() => prefs1.useNotifyPrefs());

const rt2 = makeHookRuntime();
const sb2 = makeSandbox({
  localStorage: { "flotilla.notify": JSON.stringify({ on: true, mutedUntil: 0 }) },
  moduleOverrides: {
    "__react__": rt2.ReactStub,
    "react": rt2.ReactStub,
  },
});
const prefs2 = sb2.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const missingVal = rt2.renderComponent(() => prefs2.useNotifyPrefs());

prefs2.setPrefs({ messages: false });
const updatedVal = rt2.renderComponent(() => prefs2.useNotifyPrefs());

return {
  defMessages: defVal.messages,
  missingMessages: missingVal.messages,
  updatedMessages: updatedVal.messages,
  stored: JSON.parse(sb2.localStorage.getItem("flotilla.notify")),
};
"""
    )
    assert got.get("defMessages") is True
    assert got.get("missingMessages") is True
    assert got.get("updatedMessages") is False
    assert got["stored"].get("messages") is False


@needs_node
def test_d12_bell_settings_and_telegram_notices_and_messages_switch():
    """D12: Bell Settings tab shows device-only notice + 'Messages between sessions' switch bound to prefs.messages; Telegram tab shows server-wide notice."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
const R = rt.ReactStub;
const switches = [];
const antdStub = {
  Badge: ({ children }) => R.createElement("span", null, children),
  Button: ({ children, ...p }) => R.createElement("button", p, children),
  Checkbox: ({ children }) => R.createElement("label", null, children),
  Drawer: ({ title, children }) => R.createElement("div", { "data-drawer": true }, title, children),
  Empty: ({ description }) => R.createElement("div", null, description),
  Flex: ({ children }) => R.createElement("div", null, children),
  InputNumber: () => R.createElement("input"),
  Select: () => R.createElement("select"),
  Switch: (p) => {
    switches.push({ checked: p.checked, ariaLabel: p["aria-label"], onChange: p.onChange });
    return R.createElement("input", {
      type: "checkbox",
      role: "switch",
      "aria-label": p["aria-label"] || "",
      "data-checked": String(Boolean(p.checked)),
    });
  },
  Tabs: ({ items }) => R.createElement(
    "div",
    null,
    items.map((it) => R.createElement("section", { key: it.key, "data-tab": it.key }, R.createElement("h2", null, it.label), it.children)),
  ),
  Tag: ({ children }) => R.createElement("span", null, children),
  Typography: {
    Text: ({ children }) => R.createElement("span", null, children),
  },
  Alert: ({ message, title, description }) => R.createElement("div", { role: "alert" }, message, title, description),
};

const sb = makeSandbox({
  moduleOverrides: {
    ...reactModules(R),
    "antd": antdStub,
    "@ant-design/icons": { BellOutlined: () => R.createElement("span", null, "bell") },
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/app/router.tsx")]: { openOnClick: () => () => {} },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => false },
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({ board: { data: { sessions: {}, workspaces: {} } }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: {
      useNotify: () => ({
        alerts: [],
        missed: [],
        telegram: { data: { configured: false, linked: null, pending: [], kinds: {}, muted_until: null } },
        refreshTelegram: async () => {},
        refreshAlerts: async () => {},
        clearMissed: () => {},
        openDrawer: () => {},
      }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyDrawer.tsx")]: { IntruderView: () => null },
    [path.resolve(FRONTEND, "src/entities/notify/Toasts.tsx")]: {
      ALERT_TITLES: {
        question: "Questions",
        long_tool: "Long tools",
        usage: "Usage limits",
        telegram_intruder: "Telegram intruders",
        session_error: "Session errors",
        provider_incident: "Provider incident",
        run: "Tracked runs",
        agent_alert: "Alerts",
        resource: "Resource alerts",
        new_message: "New messages",
        guardrail: "GUARDRAIL",
      },
      alertColor: () => "blue",
      kindColor: () => "blue",
      useOpenAlert: () => () => {},
    },
  },
});

const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const { Bell } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Bell.tsx"));

const html1 = rt.renderToHtml(rt.renderComponent(Bell, {}));

let toggledToFalse = null;
for (const s of switches) {
  if (typeof s.onChange === "function") {
    const before = JSON.parse(sb.localStorage.getItem("flotilla.notify") || "{}").messages ?? true;
    s.onChange(false);
    const after = JSON.parse(sb.localStorage.getItem("flotilla.notify") || "{}").messages;
    if (before === true && after === false) {
      toggledToFalse = { ariaLabel: s.ariaLabel, checkedBefore: s.checked };
      break;
    }
    prefs.setPrefs({ messages: true, on: true });
  }
}

switches.length = 0;
const html2 = rt.renderToHtml(rt.renderComponent(Bell, {}));

return {
  html1, html2, toggledToFalse,
  storedAfterToggle: JSON.parse(sb.localStorage.getItem("flotilla.notify")),
};
"""
    )
    html1 = got["html1"]
    assert "These settings apply to this device only." in html1
    assert "These settings are stored on the server and apply to the Telegram chat everywhere." in html1
    assert "Messages between sessions" in html1

    # Settings tab notice precedes Toasts / switches; Telegram tab notice precedes Telegram settings
    settings_tab_m = re.search(r'data-tab="settings".*?(?=data-tab="telegram")', html1, re.S)
    telegram_tab_m = re.search(r'data-tab="telegram".*', html1, re.S)
    assert settings_tab_m and telegram_tab_m
    settings_html = settings_tab_m.group(0)
    telegram_html = telegram_tab_m.group(0)
    assert settings_html.index("These settings apply to this device only.") < settings_html.index("Toasts")
    assert settings_html.index("Toasts") < settings_html.index("Messages between sessions")
    assert "These settings are stored on the server and apply to the Telegram chat everywhere." in telegram_html

    assert got["toggledToFalse"] is not None
    assert got["toggledToFalse"]["checkedBefore"] is True
    assert got["storedAfterToggle"]["messages"] is False


@needs_node
def test_d12_notify_provider_suppresses_message_toasts_and_missed_when_messages_off():
    """D12/phone-toasts D9: when prefs.messages is false, ordinary messages between sessions do not toast and enter missed list while refusals, overdue transitions, and user alerts still toast."""
    got = _run_node(
        r"""
const rt = makeHookRuntime();
let msgPages = [
  { items: [{ via: "flotilla", id: "m0", key: "m0", sent: "2026-11-26T10:00:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "init", state: "open", delivery: "peer" }], cursor: "c1" },
  {
    items: [
      { via: "flotilla", id: "m0", key: "m0", sent: "2026-11-26T10:00:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "init", state: "overdue", stuck_reason: "receiver idle", delivery: "peer" },
      { via: "flotilla", id: "m1", key: "m1", sent: "2026-11-26T10:01:00.000Z", from: "a", to: "b", kind: "request", card: null, re: null, text: "ping", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ref", key: "m_ref", sent: "2026-11-26T10:01:30.000Z", from: "a", to: "b", kind: "refuse", card: null, re: null, text: "cannot do", state: "open", delivery: "peer" },
    ],
    cursor: "c2",
  },
  { items: [{ via: "flotilla", id: "m2", key: "m2", sent: "2026-11-26T10:02:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "pong", state: "open", delivery: "peer" }], cursor: "c3" },
];
const oldSince = new Date(Date.now() - 15 * 60_000).toISOString();
let alertPages = [
  { items: [], cursor: "a1" },
  {
    items: [
      { id: "q1", kind: "question", session: "a", text: "Q?", ts: "2026-11-26T10:01:00.000Z", seen: false, resolved: false, data: {} },
      { id: "lt1", kind: "long_tool", session: "a", text: "Long", ts: "2026-11-26T10:01:01.000Z", seen: false, resolved: false, data: { since: oldSince } },
      { id: "u1", kind: "usage", session: null, text: "Usage", ts: "2026-11-26T10:01:02.000Z", seen: false, resolved: false, data: { threshold: 25, remaining: 25 } },
      { id: "ti1", kind: "telegram_intruder", session: null, text: "Intruder", ts: "2026-11-26T10:01:03.000Z", seen: false, resolved: false, data: {} },
      { id: "se1", kind: "session_error", session: "a", text: "Err", ts: "2026-11-26T10:01:04.000Z", seen: false, resolved: false, data: {} },
      { id: "r1", kind: "run", session: "a", text: "Run", ts: "2026-11-26T10:01:05.000Z", seen: false, resolved: false, data: {} },
    ],
    cursor: "a2",
  },
  { items: [], cursor: "a2" },
];
let msgIdx = 0;
let alertIdx = 0;
let notifyApi = null;

const sb = makeSandbox({
  fetchHandler: async (rec) => {
    if (rec.url.startsWith("/api/messages")) {
      const page = msgPages[Math.min(msgIdx++, msgPages.length - 1)];
      return { ok: true, status: 200, json: async () => page };
    }
    if (rec.url.startsWith("/api/user-alerts")) {
      const page = alertPages[Math.min(alertIdx++, alertPages.length - 1)];
      return { ok: true, status: 200, json: async () => page };
    }
    if (rec.url === "/api/telegram") {
      return { ok: true, status: 200, json: async () => ({ configured: false, linked: null, pending: [], kinds: {}, muted_until: null }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  },
  moduleOverrides: {
    ...reactModules(rt.ReactStub),
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({ board: { data: { sessions: { a: { workspaces: [] }, b: { workspaces: [] } }, workspaces: {} } }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/Toasts.tsx")]: {
      Toasts: () => null,
    },
  },
});

const prefs = sb.loadModule(path.resolve(FRONTEND, "src/entities/notify/prefs.ts"));
const { NotifyProvider, useNotify } = sb.loadModule(path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx"));
const Consumer = () => { notifyApi = useNotify(); return null; };

const renderAll = async () => {
  const el = rt.renderComponent(NotifyProvider, { children: rt.ReactStub.createElement(Consumer) });
  rt.renderToHtml(el);
  await rt.flushEffects();
};

// Initial poll (baseline cursors)
await renderAll();
const pollers = rt.getPollers();
for (const p of pollers) await p.fn(new AbortController().signal);

// Turn messages off, re-render, and run second poll with m1 + urgent m_ref/m0(overdue) + 6 user alerts
prefs.setPrefs({ messages: false });
await renderAll();
for (const p of rt.getPollers()) await p.fn(new AbortController().signal);
await renderAll();
const whenOff = {
  missed: [...notifyApi.missed],
  toasts: notifyApi.toasts.map((t) => ({ id: t.id, type: t.type })),
};

// Turn messages back on, re-render, and run third poll with m2
prefs.setPrefs({ messages: true });
await renderAll();
for (const p of rt.getPollers()) await p.fn(new AbortController().signal);
await renderAll();
const whenOn = {
  missed: [...notifyApi.missed],
  toasts: notifyApi.toasts.map((t) => ({ id: t.id, type: t.type })),
};

return { whenOff, whenOn };
"""
    )
    assert got["whenOff"]["missed"] == ["m1"]
    off_toast_ids = [t["id"] for t in got["whenOff"]["toasts"]]
    assert not any(tid.startswith("m:m1") for tid in off_toast_ids), off_toast_ids
    assert set(off_toast_ids) == {"a:q1", "a:lt1", "a:u1", "a:ti1", "a:se1", "a:r1", "m:m_ref:new", "m:m0:overdue"}

    assert got["whenOn"]["missed"] == ["m1"]
    on_toast_ids = [t["id"] for t in got["whenOn"]["toasts"]]
    assert any(tid.startswith("m:m2") for tid in on_toast_ids), on_toast_ids


@needs_node
def test_d13_mock_server_implements_ui_state_get_and_put():
    """D13: frontend/dev/mock.ts implements GET /api/ui-state and PUT /api/ui-state in memory."""
    got = _run_node(
        r"""
const { Readable } = require("stream");
const sb = makeSandbox({
  moduleOverrides: {
    "node:http": {},
    "node:zlib": require("zlib"),
  },
});
const { mockApi } = sb.loadModule(path.join(FRONTEND, "dev/mock.ts"));
let middleware = null;
mockApi().configureServer({
  middlewares: { use(fn) { middleware = fn; } },
});

function callMock(method, url, bodyObj) {
  return new Promise((resolve) => {
    const req = new Readable({ read() {} });
    req.method = method;
    req.url = url;
    if (bodyObj !== undefined) req.push(JSON.stringify(bodyObj));
    req.push(null);
    const res = {
      statusCode: 200,
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      end(chunk) { resolve({ status: this.statusCode, body: JSON.parse(String(chunk || "{}")) }); },
    };
    middleware(req, res, () => resolve({ status: 404, body: null }));
  });
}

const g1 = await callMock("GET", "/api/ui-state");
const p1 = await callMock("PUT", "/api/ui-state", { state: { thinking: "full", starred_layout: "rows" }, seed: true });
const p2 = await callMock("PUT", "/api/ui-state", { state: { thinking: "off" }, seed: true });
const p3 = await callMock("PUT", "/api/ui-state", { state: { thinking: "off" }, seed: false });
const g2 = await callMock("GET", "/api/ui-state");

return { g1, p1, p2, p3, g2 };
"""
    )
    assert got["g1"] == {"status": 200, "body": {"state": {}, "revs": {}}}
    assert got["p1"] == {
        "status": 200,
        "body": {"state": {"thinking": "full", "starred_layout": "rows"}, "revs": {"thinking": 1, "starred_layout": 1}},
    }
    assert got["p2"] == {
        "status": 200,
        "body": {"state": {"thinking": "full", "starred_layout": "rows"}, "revs": {"thinking": 1, "starred_layout": 1}},
    }
    assert got["p3"] == {
        "status": 200,
        "body": {"state": {"thinking": "off", "starred_layout": "rows"}, "revs": {"thinking": 2, "starred_layout": 1}},
    }
    assert got["g2"] == {
        "status": 200,
        "body": {"state": {"thinking": "off", "starred_layout": "rows"}, "revs": {"thinking": 2, "starred_layout": 1}},
    }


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
