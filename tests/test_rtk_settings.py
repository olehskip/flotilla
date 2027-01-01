"""Tests for specs/rtk-command-filter.md D1-D5 and D10: board/session RTK setting fold & replay, HTTP APIs,
session_env/runner_env isolation & activation, Runner FLOTILLA_RUNNER_PID setup, and frontend controls/pills/mock."""

from __future__ import annotations

import json
import os
import re
import shutil

import pytest
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import events_of, post, start, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events
from node_runner import run_node_eval
from sdk_fixtures import (
    fake_pid,
    fdir,
    sdk,  # noqa: F401
    sdk_new,
    start_runner,
    starts,
)
from test_reload_runner import runner_pid

from flotilla.infra import rtk
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, empty_board, fold
from flotilla.server import SERVE_ONLY_ENV, runner_env, session_env

ABSENT = "<key absent>"
W1 = "id-w1"
BIN_DIR = str(REPO / "bin")
RTK_BIN_DIR = str(REPO / "bin" / "rtk")

FRONTEND = REPO / "frontend"
TS_DIR = FRONTEND / "node_modules" / "typescript"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

TS_NODE_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");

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
  for (const c of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function makeLoader(extraGlobals = {}) {
  const loaded = new Map();
  function loadModule(abs) {
    if (loaded.has(abs)) return loaded.get(abs).exports;
    const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
      fileName: abs,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.ReactJSX,
        target: ts.ScriptTarget.ES2022,
        esModuleInterop: true,
      },
    });
    const mod = { exports: {} };
    loaded.set(abs, mod);
    const NODE_BUILTINS = new Set(["fs", "path", "zlib", "crypto", "http", "https", "url", "stream", "util", "os", "events", "buffer"]);
    const req = (id) => {
      if (id.startsWith(".")) return loadModule(resolveFile(path.dirname(abs), id));
      if (id === "openapi-fetch") return require(id);
      if (id.startsWith("node:") || NODE_BUILTINS.has(id)) return require(id);
      return fakeProxy;
    };
    vm.runInNewContext(outputText, {
      exports: mod.exports,
      module: mod,
      require: req,
      console,
      Buffer,
      Date,
      Math,
      Intl,
      Set,
      Map,
      Array,
      Object,
      JSON,
      Number,
      String,
      Boolean,
      Error,
      TypeError,
      RangeError,
      Symbol,
      Proxy,
      Promise,
      RegExp,
      URL,
      URLSearchParams,
      AbortController,
      setTimeout,
      clearTimeout,
      setInterval: () => ({ unref() {} }),
      clearInterval: () => {},
      setImmediate,
      TextEncoder,
      TextDecoder,
      structuredClone,
      window: fakeProxy,
      document: fakeProxy,
      navigator: fakeProxy,
      location: fakeProxy,
      ...extraGlobals,
    }, { filename: abs });
    return mod.exports;
  }
  return loadModule;
}
"""


def _session_new(
    name: str = "w1",
    sid: str = W1,
    *,
    kind: str = "sdk",
    driver: str = "claude",
    conv_id: str | None = "conv-1",
    ts: str = "2026-12-20T10:00:00.000Z",
) -> dict:
    return {
        "type": "session_new",
        "kind": kind,
        "agent": driver,
        "driver": driver,
        "id": sid,
        "name": name,
        "screen": f"flotilla_{name}",
        "dir": f"/work/{name}",
        "session_id": conv_id,
        "ts": ts,
    }


def _session_state(
    name: str = "w1",
    *,
    running: bool = True,
    conv_id: str | None = "conv-1",
    ts: str = "2026-12-20T10:00:01.000Z",
) -> dict:
    return {
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": "idle",
        "session_id": conv_id,
        "cwd": f"/work/{name}",
        "ts": ts,
    }


def _path_entries(env: dict[str, str]) -> list[str]:
    return [p for p in env.get("PATH", "").split(os.pathsep) if p]


def _has_rtk_dir(env: dict[str, str]) -> bool:
    want = os.path.normpath(RTK_BIN_DIR)
    return any(os.path.normpath(p) == want for p in _path_entries(env))


def _run_ts_node(body: str, args: dict | None = None):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + TS_NODE_HARNESS
        + "\nreturn (async () => {\n"
        + body
        + "\n})();\n"
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"node produced no output:\nSTDERR:\n{proc.stderr}"
    return json.loads(lines[-1])


# ---- D1: Board and session setting defaults, fold, and replay


def test_d1_defaults_name_fields_and_session_new_init():
    """D1: DEFAULT_SETTINGS['rtk_filter'] is False, NAME_FIELDS['session_rtk_settings'] is (), and session_new initializes rtk_filter to None."""
    assert DEFAULT_SETTINGS.get("rtk_filter", ABSENT) is False, DEFAULT_SETTINGS
    assert empty_board()["settings"].get("rtk_filter", ABSENT) is False
    assert NAME_FIELDS.get("session_rtk_settings", ABSENT) == (), NAME_FIELDS
    board = fold([_session_new()])
    assert board["sessions"]["w1"].get("rtk_filter", ABSENT) is None, board["sessions"]["w1"]


@pytest.mark.parametrize(
    ("board_val", "session_val", "expected"),
    [
        (False, None, False),
        (True, None, True),
        (False, True, True),
        (False, False, False),
        (True, True, True),
        (True, False, False),
    ],
    ids=["board-off-inherit", "board-on-inherit", "board-off-session-on", "board-off-session-off",
         "board-on-session-on", "board-on-session-off"],
)
def test_d1_effective_rtk_combines_board_default_and_session_override(board_val, session_val, expected):
    """D1: effective_rtk returns bool(session['rtk_filter']) when not None, else bool(board['settings'].get('rtk_filter', False))."""
    board = {"settings": {"rtk_filter": board_val}}
    session = {"rtk_filter": session_val}
    assert rtk.effective_rtk(board, session) is expected


def test_d1_effective_rtk_handles_missing_keys():
    """D1: effective_rtk defaults missing session rtk_filter to board default and missing board key to False."""
    assert rtk.effective_rtk({"settings": {}}, {}) is False
    assert rtk.effective_rtk({"settings": {"rtk_filter": True}}, {}) is True


def test_d1_fold_setting_session_override_inherit_unknown_and_rename():
    """D1: setting(rtk_filter) updates board settings, session_rtk_settings updates/clears session override, unknown sid is ignored, and rename preserves override."""
    base = [_session_new()]
    ev_on = {"type": "setting", "key": "rtk_filter", "value": True, "ts": "2026-12-20T10:00:02.000Z"}
    ev_s_false = {"type": "session_rtk_settings", "session": W1, "rtk_filter": False, "ts": "2026-12-20T10:00:03.000Z"}
    ev_s_none = {"type": "session_rtk_settings", "session": W1, "rtk_filter": None, "ts": "2026-12-20T10:00:04.000Z"}
    ev_s_true = {"type": "session_rtk_settings", "session": W1, "rtk_filter": True, "ts": "2026-12-20T10:00:05.000Z"}
    ev_rename = {"type": "session_rename", "old": "w1", "new": "w2", "ts": "2026-12-20T10:00:06.000Z"}
    ev_unknown = {"type": "session_rtk_settings", "session": "id-nobody", "rtk_filter": True, "ts": "2026-12-20T10:00:07.000Z"}

    b1 = fold(base + [ev_on])
    assert b1["settings"].get("rtk_filter", ABSENT) is True
    assert b1["sessions"]["w1"].get("rtk_filter", ABSENT) is None

    b2 = fold(base + [ev_on, ev_s_false])
    assert b2["sessions"]["w1"].get("rtk_filter", ABSENT) is False

    b3 = fold(base + [ev_on, ev_s_false, ev_s_none])
    assert b3["sessions"]["w1"].get("rtk_filter", ABSENT) is None

    b4 = fold(base + [ev_s_true, ev_rename])
    assert "w1" not in b4["sessions"]
    assert b4["sessions"]["w2"].get("rtk_filter", ABSENT) is True

    assert fold(base + [ev_s_true, ev_unknown]) == fold(base + [ev_s_true])


def test_d1_set_override_logs_event_and_returns_body(inproc):
    """D1/Interface: rtk.set_override logs session_rtk_settings for the session's stable ID and returns {'rtk_filter': value}."""
    inproc.start_server()
    sid = inproc.add_session("w1")
    session = inproc._server.log.board["sessions"]["w1"]
    for val in (True, False, None):
        assert rtk.set_override(inproc._server, session, val) == {"rtk_filter": val}
    logged = [strip_ts(e) for e in events_of(inproc, "session_rtk_settings")]
    assert logged == [
        {"type": "session_rtk_settings", "session": sid, "rtk_filter": True},
        {"type": "session_rtk_settings", "session": sid, "rtk_filter": False},
        {"type": "session_rtk_settings", "session": sid, "rtk_filter": None},
    ]



_OP_STRATEGY = st.one_of(
    st.tuples(st.just("board"), st.booleans()),
    st.tuples(st.just("session"), st.one_of(st.none(), st.booleans())),
    st.tuples(st.just("rename"), st.sampled_from(["w1", "w2", "alpha", "beta", "gamma"])),
)


@given(ops=st.lists(_OP_STRATEGY, max_size=25))
def test_d1_property_fold_and_effective_rtk(ops):
    """D1 (property): for every sequence of setting(rtk_filter), session_rtk_settings, and session renames, folding matches last written values and effective_rtk applies override-else-board."""
    events = [_session_new("w1", W1, ts="2026-12-20T10:00:00.000Z")]
    expected_board = False
    expected_session: bool | None = None
    cur_name = "w1"
    for idx, (kind, val) in enumerate(ops, start=1):
        ts = f"2026-12-20T10:00:{idx:02d}.000Z"
        if kind == "board":
            events.append({"type": "setting", "key": "rtk_filter", "value": val, "ts": ts})
            expected_board = val
        elif kind == "session":
            events.append({"type": "session_rtk_settings", "session": W1, "rtk_filter": val, "ts": ts})
            expected_session = val
        else:
            if val != cur_name:
                events.append({"type": "session_rename", "old": cur_name, "new": val, "ts": ts})
                cur_name = val

    board = fold(events)
    assert board["settings"].get("rtk_filter", ABSENT) is expected_board
    assert cur_name in board["sessions"]
    sess = board["sessions"][cur_name]
    assert sess.get("rtk_filter", ABSENT) is expected_session
    expected_eff = expected_session if expected_session is not None else expected_board
    assert rtk.effective_rtk(board, sess) is expected_eff


# ---- D2: Board settings HTTP API (/api/settings and /api/board)


def test_d2_settings_api_default_update_partial_and_replay(inproc):
    """D2: GET /api/settings starts with rtk_filter False; POST sets True and logs setting; partial POST preserves rtk_filter; survives restart."""
    inproc.start_server()
    initial = inproc.get_json("/api/settings")
    assert initial.get("rtk_filter", ABSENT) is False, initial

    status, body = post(inproc, "/api/settings", {"rtk_filter": True})
    assert status == 200, body
    assert body.get("rtk_filter", ABSENT) is True, body
    assert [strip_ts(e) for e in events_of(inproc, "setting")] == [
        {"type": "setting", "key": "rtk_filter", "value": True},
    ]

    status2, body2 = post(inproc, "/api/settings", {"auto_reload": True})
    assert status2 == 200, body2
    assert body2.get("rtk_filter", ABSENT) is True and body2["auto_reload"] is True, body2
    assert inproc.get_json("/api/settings").get("rtk_filter", ABSENT) is True

    assert inproc.stop_server() == 0
    inproc.start_server()
    assert inproc.get_json("/api/settings").get("rtk_filter", ABSENT) is True


@pytest.mark.parametrize("bad", ["true", 1, 0, None, []], ids=["str", "int-1", "int-0", "null", "list"])
def test_d2_settings_api_rejects_non_boolean_rtk_filter(inproc, bad):
    """D2: POST /api/settings with non-boolean rtk_filter returns HTTP 422 and logs no event."""
    inproc.start_server()
    before = len(events_of(inproc, "setting"))
    status, body = post(inproc, "/api/settings", {"rtk_filter": bad})
    assert status == 422, (bad, status, body)
    assert len(events_of(inproc, "setting")) == before


def test_d2_board_api_exposes_top_level_and_session_rtk_filter(inproc):
    """D2: GET /api/board exposes top-level rtk_filter and per-session rtk_filter (None, True, False)."""
    seed_events(inproc, [
        _session_new("s_none", "id-none", ts="2026-12-20T10:00:01.000Z"),
        _session_new("s_true", "id-true", ts="2026-12-20T10:00:02.000Z"),
        _session_new("s_false", "id-false", ts="2026-12-20T10:00:03.000Z"),
        {"type": "session_rtk_settings", "session": "id-true", "rtk_filter": True, "ts": "2026-12-20T10:00:04.000Z"},
        {"type": "session_rtk_settings", "session": "id-false", "rtk_filter": False, "ts": "2026-12-20T10:00:05.000Z"},
    ])
    inproc.start_server()

    board = inproc.board()
    assert board.get("rtk_filter", ABSENT) is False
    assert board["sessions"]["s_none"].get("rtk_filter", ABSENT) is None
    assert board["sessions"]["s_true"].get("rtk_filter", ABSENT) is True
    assert board["sessions"]["s_false"].get("rtk_filter", ABSENT) is False

    status, _ = post(inproc, "/api/settings", {"rtk_filter": True})
    assert status == 200
    assert inproc.board().get("rtk_filter", ABSENT) is True


# ---- D3: Per-session settings HTTP API (/api/sessions/{name}/rtk-settings)


@pytest.mark.parametrize(
    ("driver", "running"),
    [
        ("claude", True),
        ("claude", False),
        ("antigravity", True),
        ("antigravity", False),
        ("codex", True),
        ("codex", False),
        ("opencode", True),
        ("opencode", False),
    ],
)
def test_d3_session_rtk_settings_accepts_all_drivers_running_and_stopped(inproc, driver, running):
    """D3: POST /api/sessions/{name}/rtk-settings accepts True/False/None for all four drivers whether running or stopped and logs session_rtk_settings."""
    name = f"sess_{driver}_{'run' if running else 'stop'}"
    sid = f"id-{name}"
    seed_events(inproc, [
        _session_new(name, sid, kind="sdk", driver=driver, conv_id=f"conv-{name}"),
        _session_state(name, running=running, conv_id=f"conv-{name}"),
    ])
    inproc.start_server()

    for val in (True, False, None):
        status, body = post(inproc, f"/api/sessions/{name}/rtk-settings", {"rtk_filter": val})
        assert (status, body) == (200, {"rtk_filter": val}), (driver, running, val, status, body)
        assert inproc.board()["sessions"][name].get("rtk_filter", ABSENT) is val

    logged = [strip_ts(e) for e in events_of(inproc, "session_rtk_settings")]
    assert logged == [
        {"type": "session_rtk_settings", "session": sid, "rtk_filter": True},
        {"type": "session_rtk_settings", "session": sid, "rtk_filter": False},
        {"type": "session_rtk_settings", "session": sid, "rtk_filter": None},
    ]


def test_d3_session_rtk_settings_404_409_and_422_errors(inproc):
    """D3: unknown session returns 404, screen session returns 409 with exact detail, missing/invalid body returns 422, and none log events."""
    seed_events(inproc, [
        _session_new("w1", "id-w1", kind="sdk", driver="claude"),
        _session_new("s1", "id-s1", kind="screen", driver="claude", conv_id=None),
    ])
    inproc.start_server()

    st404, body404 = post(inproc, "/api/sessions/nobody/rtk-settings", {"rtk_filter": True})
    assert st404 == 404, (st404, body404)
    assert body404 == {"detail": "unknown session nobody"}, body404

    st409, body409 = post(inproc, "/api/sessions/s1/rtk-settings", {"rtk_filter": True})
    assert st409 == 409, (st409, body409)
    assert body409 == {"detail": "s1: RTK command filter needs a runner session"}, body409

    for bad in ({}, {"rtk_filter": "on"}, {"rtk_filter": 1}, {"rtk_filter": 0}, {"rtk_filter": {}}):
        st422, body422 = post(inproc, "/api/sessions/w1/rtk-settings", bad)
        assert st422 == 422, (bad, st422, body422)

    assert events_of(inproc, "session_rtk_settings") == []


# ---- D4: session_env() and runner_env() isolation and activation


def test_d4_serve_only_env_and_session_env_strip_rtk_vars_and_path(monkeypatch):
    """D4: SERVE_ONLY_ENV contains FLOTILLA_RTK_FILTER, FLOTILLA_RUNNER_PID, FLOTILLA_RTK_SHIM; session_env strips all three and bin/rtk (plus non-normalized equivalents) from PATH."""
    assert {"FLOTILLA_RTK_FILTER", "FLOTILLA_RUNNER_PID", "FLOTILLA_RTK_SHIM"} <= set(SERVE_ONLY_ENV)

    non_norm = f"{REPO}/bin/./rtk/"
    monkeypatch.setenv("FLOTILLA_RTK_FILTER", "1")
    monkeypatch.setenv("FLOTILLA_RUNNER_PID", "424242")
    monkeypatch.setenv("FLOTILLA_RTK_SHIM", "1")
    monkeypatch.setenv("PATH", f"{RTK_BIN_DIR}:{non_norm}:/usr/bin:/bin")

    env = session_env()
    for key in ("FLOTILLA_RTK_FILTER", "FLOTILLA_RUNNER_PID", "FLOTILLA_RTK_SHIM"):
        assert key not in env, (key, env.get(key))
    entries = _path_entries(env)
    assert entries[0] == BIN_DIR, entries
    assert not _has_rtk_dir(env), entries


@pytest.mark.parametrize("driver", ["claude", "antigravity", "codex", "opencode"])
def test_d4_runner_env_activates_rtk_iff_effective_rtk_true(driver, monkeypatch):
    """D4: runner_env omits bin/rtk and FLOTILLA_RTK_FILTER when effective_rtk is False, and sets PATH=<repo>/bin/rtk:<repo>/bin:... and FLOTILLA_RTK_FILTER='1' when True across all drivers."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("FLOTILLA_RTK_FILTER", raising=False)
    monkeypatch.delenv("FLOTILLA_RUNNER_PID", raising=False)
    monkeypatch.delenv("FLOTILLA_RTK_SHIM", raising=False)

    def _board(board_rtk: bool, sessions: dict) -> dict:
        b = empty_board()
        b["settings"]["rtk_filter"] = board_rtk
        b["sessions"] = sessions
        return b

    # Off via board default + inherit
    b_off = _board(False, {"w1": {"id": W1, "rtk_filter": None}})
    env_off = runner_env(b_off, "w1", W1, driver, b_off["sessions"]["w1"])
    assert not _has_rtk_dir(env_off), env_off["PATH"]
    assert _path_entries(env_off)[0] == BIN_DIR
    assert "FLOTILLA_RTK_FILTER" not in env_off

    # Off via session override even when board default is True
    b_on_sess_off = _board(True, {"w1": {"id": W1, "rtk_filter": False}})
    env_sess_off = runner_env(b_on_sess_off, "w1", W1, driver, b_on_sess_off["sessions"]["w1"])
    assert not _has_rtk_dir(env_sess_off), env_sess_off["PATH"]
    assert _path_entries(env_sess_off)[0] == BIN_DIR
    assert "FLOTILLA_RTK_FILTER" not in env_sess_off

    # On via board default (including Server.new passing {} for a brand-new session not yet in board["sessions"])
    b_on_new = _board(True, {})
    env_on_board = runner_env(b_on_new, "fresh", "id-fresh", driver, {})
    assert _path_entries(env_on_board)[:2] == [RTK_BIN_DIR, BIN_DIR], env_on_board["PATH"]
    assert env_on_board.get("FLOTILLA_RTK_FILTER") == "1"

    # On via per-session override when board default is False
    b_off_sess_on = _board(False, {"w1": {"id": W1, "rtk_filter": True}})
    env_on_sess = runner_env(b_off_sess_on, "w1", W1, driver, b_off_sess_on["sessions"]["w1"])
    assert _path_entries(env_on_sess)[:2] == [RTK_BIN_DIR, BIN_DIR], env_on_sess["PATH"]
    assert env_on_sess.get("FLOTILLA_RTK_FILTER") == "1"


@needs_screen
def test_d4_live_session_new_child_toggle_reload_and_resume(sdk):
    """D4/D5: Off session stays Off when board toggles On until Reload; Reload applies On/Off; new session, child agent, and Resume inherit/apply effective_rtk and set FLOTILLA_RUNNER_PID."""
    start(sdk)
    w1, sid1 = sdk_new(sdk, name="w1")
    pid1_initial = fake_pid(sdk, sid1)
    env1_initial = json.loads((fdir(sdk, sid1) / "env.json").read_text())
    assert not _has_rtk_dir(env1_initial), env1_initial["PATH"]
    assert "FLOTILLA_RTK_FILTER" not in env1_initial
    assert "FLOTILLA_RUNNER_PID" not in env1_initial

    # Toggling board rtk_filter On must NOT mutate the already-running Off session w1.
    assert post(sdk, "/api/settings", {"rtk_filter": True})[0] == 200
    assert fake_pid(sdk, sid1) == pid1_initial
    env1_still_off = json.loads((fdir(sdk, sid1) / "env.json").read_text())
    assert not _has_rtk_dir(env1_still_off)
    assert "FLOTILLA_RTK_FILTER" not in env1_still_off

    # A brand-new session started while board default is On inherits On via Server.new -> runner_env.
    w2, sid2 = sdk_new(sdk, name="w2")
    env2 = json.loads((fdir(sdk, sid2) / "env.json").read_text())
    assert _path_entries(env2)[:2] == [RTK_BIN_DIR, BIN_DIR], env2["PATH"]
    assert env2.get("FLOTILLA_RTK_FILTER") == "1"
    assert env2.get("FLOTILLA_RUNNER_PID") == str(runner_pid(sdk, sid2))

    # A child agent started from a session with rtk_filter=False still inherits board default (True) via Server.new(..., {}).
    assert post(sdk, f"/api/sessions/{w1}/rtk-settings", {"rtk_filter": False})[0] == 200
    st_child, child_body = post(sdk, f"/api/sessions/{w1}/agents", {"title": "RTK child", "driver": "claude"})
    assert st_child == 200, child_body
    child_name = child_body["name"]
    child_row = sdk.wait_session(child_name, {"running": True}, timeout=20)
    child_sid = child_row["session_id"]
    assert wait_for(lambda: starts(sdk, child_sid) == ["new"], timeout=20), starts(sdk, child_sid)
    child_env = json.loads((fdir(sdk, child_sid) / "env.json").read_text())
    assert _path_entries(child_env)[:2] == [RTK_BIN_DIR, BIN_DIR], child_env["PATH"]
    assert child_env.get("FLOTILLA_RTK_FILTER") == "1"

    # Clear w1's False override (back to inheriting board On) and Reload w1 -> gains bin/rtk + FLOTILLA_RTK_FILTER + FLOTILLA_RUNNER_PID.
    assert post(sdk, f"/api/sessions/{w1}/rtk-settings", {"rtk_filter": None})[0] == 200
    st_rel1, body_rel1 = post(sdk, f"/api/sessions/{w1}/reload", timeout=60)
    assert st_rel1 == 200, body_rel1
    assert sdk.wait_session(w1, {"running": True, "session_id": sid1}, timeout=20)
    assert fake_pid(sdk, sid1) != pid1_initial
    env1_on = json.loads((fdir(sdk, sid1) / "env.json").read_text())
    assert _path_entries(env1_on)[:2] == [RTK_BIN_DIR, BIN_DIR], env1_on["PATH"]
    assert env1_on.get("FLOTILLA_RTK_FILTER") == "1"
    assert env1_on.get("FLOTILLA_RUNNER_PID") == str(runner_pid(sdk, sid1))

    # Turn w1 Off via per-session override and Reload -> loses bin/rtk, FLOTILLA_RTK_FILTER, and FLOTILLA_RUNNER_PID.
    pid1_on = fake_pid(sdk, sid1)
    assert post(sdk, f"/api/sessions/{w1}/rtk-settings", {"rtk_filter": False})[0] == 200
    st_rel2, body_rel2 = post(sdk, f"/api/sessions/{w1}/reload", timeout=60)
    assert st_rel2 == 200, body_rel2
    assert sdk.wait_session(w1, {"running": True, "session_id": sid1}, timeout=20)
    assert fake_pid(sdk, sid1) != pid1_on
    env1_off_again = json.loads((fdir(sdk, sid1) / "env.json").read_text())
    assert not _has_rtk_dir(env1_off_again), env1_off_again["PATH"]
    assert "FLOTILLA_RTK_FILTER" not in env1_off_again
    assert "FLOTILLA_RUNNER_PID" not in env1_off_again

    # Stop w1, set override True, Resume -> resumed runner receives bin/rtk + FLOTILLA_RTK_FILTER + FLOTILLA_RUNNER_PID.
    assert post(sdk, f"/api/sessions/{w1}/stop", timeout=60)[0] == 200
    assert sdk.wait_session(w1, {"running": False}, timeout=20)["running"] is False
    assert post(sdk, f"/api/sessions/{w1}/rtk-settings", {"rtk_filter": True})[0] == 200
    st_res, body_res = post(sdk, f"/api/sessions/{w1}/resume", timeout=60)
    assert st_res == 200, body_res
    assert sdk.wait_session(w1, {"running": True, "session_id": sid1}, timeout=20)
    env1_resumed = json.loads((fdir(sdk, sid1) / "env.json").read_text())
    assert _path_entries(env1_resumed)[:2] == [RTK_BIN_DIR, BIN_DIR], env1_resumed["PATH"]
    assert env1_resumed.get("FLOTILLA_RTK_FILTER") == "1"
    assert env1_resumed.get("FLOTILLA_RUNNER_PID") == str(runner_pid(sdk, sid1))


# ---- D5: Runner startup sets FLOTILLA_RUNNER_PID


@needs_screen
def test_d5_runner_sets_flotilla_runner_pid_iff_rtk_filter_is_1(sdk):
    """D5: Runner.run() sets FLOTILLA_RUNNER_PID=str(os.getpid()) before start_driver() when FLOTILLA_RTK_FILTER='1', and leaves it unset when unset or '0'."""
    r_on = start_runner(sdk, env={"FLOTILLA_RTK_FILTER": "1"})
    try:
        env_on = json.loads((fdir(sdk, r_on.sid) / "env.json").read_text())
        assert env_on.get("FLOTILLA_RUNNER_PID") == str(r_on.proc.pid), env_on.get("FLOTILLA_RUNNER_PID")
    finally:
        r_on.stop()

    r_unset = start_runner(sdk)
    try:
        env_unset = json.loads((fdir(sdk, r_unset.sid) / "env.json").read_text())
        assert "FLOTILLA_RUNNER_PID" not in env_unset, env_unset.get("FLOTILLA_RUNNER_PID")
    finally:
        r_unset.stop()

    r_zero = start_runner(sdk, env={"FLOTILLA_RTK_FILTER": "0"})
    try:
        env_zero = json.loads((fdir(sdk, r_zero.sid) / "env.json").read_text())
        assert "FLOTILLA_RUNNER_PID" not in env_zero, env_zero.get("FLOTILLA_RUNNER_PID")
    finally:
        r_zero.stop()


# ---- D10: Frontend Settings page, Session Settings dialog, override pills, and dev mock


@needs_node
def test_d10_active_override_pills_and_set_rtk_settings_runtime():
    """D10: activeOverridePills emits RTK: on / RTK: off / nothing; setRtkSettings posts to /api/sessions/{name}/rtk-settings."""
    got = _run_ts_node(
        r"""
const fetches = [];
const fakeFetch = async (url, init = {}) => {
  fetches.push({
    url: String(url),
    method: init.method || "GET",
    body: typeof init.body === "string" ? JSON.parse(init.body) : null,
  });
  const body = typeof init.body === "string" ? JSON.parse(init.body) : {};
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
};
const loadModule = makeLoader({ fetch: fakeFetch });
const settingsMod = loadModule(path.join(FRONTEND, "src/entities/sessions/sessionSettings.ts"));
const modelMod = loadModule(path.join(FRONTEND, "src/entities/sessions/model.ts"));

const pillsOn = settingsMod.activeOverridePills({ rtk_filter: true });
const pillsOff = settingsMod.activeOverridePills({ rtk_filter: false });
const pillsNull = settingsMod.activeOverridePills({ rtk_filter: null });
const pillsUndef = settingsMod.activeOverridePills({});

const hasSetRtkSettings = typeof modelMod.setRtkSettings === "function";
let r1 = null, r2 = null, r3 = null;
if (hasSetRtkSettings) {
  const ac = new AbortController();
  r1 = await modelMod.setRtkSettings("w1", true, ac.signal);
  r2 = await modelMod.setRtkSettings("w1", false, ac.signal);
  r3 = await modelMod.setRtkSettings("w1", null, ac.signal);
}

console.log(JSON.stringify({ pillsOn, pillsOff, pillsNull, pillsUndef, hasSetRtkSettings, r1, r2, r3, fetches }));
"""
    )
    assert got["pillsOn"] == [{"key": "rtk", "label": "RTK: on"}], got["pillsOn"]
    assert got["pillsOff"] == [{"key": "rtk", "label": "RTK: off"}], got["pillsOff"]
    assert got["pillsNull"] == [], got["pillsNull"]
    assert got["pillsUndef"] == [], got["pillsUndef"]
    assert got["hasSetRtkSettings"] is True, "setRtkSettings is not exported from entities/sessions/model.ts"
    assert got["r1"] == {"rtk_filter": True}
    assert got["r2"] == {"rtk_filter": False}
    assert got["r3"] == {"rtk_filter": None}
    assert got["fetches"] == [
        {"url": "/api/sessions/w1/rtk-settings", "method": "POST", "body": {"rtk_filter": True}},
        {"url": "/api/sessions/w1/rtk-settings", "method": "POST", "body": {"rtk_filter": False}},
        {"url": "/api/sessions/w1/rtk-settings", "method": "POST", "body": {"rtk_filter": None}},
    ], got["fetches"]


def test_d10_frontend_types_settings_page_and_session_settings_dialog():
    """Check the shared RTK field declarations used by both settings forms."""
    entities = FRONTEND / "src" / "entities"
    settings = (entities / "settings" / "model.ts").read_text()
    assert re.search(r"\brtk_filter\s*:\s*boolean\b", settings)

    sessions = (entities / "sessions" / "model.ts").read_text()
    assert re.search(r"type BoardSwitch\s*=[^;]*['\"]rtk_filter['\"]", sessions)
    assert "Board = Partial<Record<BoardSwitch, boolean>>" in sessions
    assert re.search(r"type SessionOverrides\s*=[^;]*Record<BoardSwitch, boolean \| null>", sessions)
    assert re.search(r"type Session\s*=[^;]*Partial<SessionOverrides>", sessions)

    draft = (entities / "sessions" / "sessionSettings.ts").read_text()
    assert re.search(r"""rtk:\s*\[['"]rtk_filter['"]\]""", draft)
    assert "SessionSettingKey = keyof typeof SETTING_FIELDS" in draft
    assert "Field = (typeof SETTING_FIELDS)[SessionSettingKey][number]" in draft
    assert re.search(r"SessionSettingsDraft = Required<\s*Pick<SessionRow, Exclude<Field,", draft)

    sections = (entities / "settings" / "settingsSections.ts").read_text()
    assert re.search(r"""rtk_filter:\s*\[['"]RTK command filter['"]""", sections)
    page = (entities / "settings" / "SettingsPage.tsx").read_text()
    assert "settingHelp(false," in page
    assert "rtk_filter" in page and "saveSettings" in page
    dialog = (entities / "sessions" / "SessionSettingsDialog.tsx").read_text()
    assert "settingHelp(true," in dialog
    assert "SETTING_FIELDS" in dialog and "setRtkSettings" in dialog


@needs_node
def test_d10_dev_mock_supports_rtk_filter_settings_board_and_session_endpoint():
    """D10: frontend/dev/mock.ts includes rtk_filter in GET/POST /api/settings, GET /api/board, and POST /api/sessions/{name}/rtk-settings."""
    got = _run_ts_node(
        r"""
const loadModule = makeLoader();
const { mockApi } = loadModule(path.join(FRONTEND, "dev/mock.ts"));
let middleware = null;
mockApi().configureServer({ middlewares: { use: (fn) => { middleware = fn; } } });

function callMock(method, url, bodyObj) {
  return new Promise((resolve) => {
    const req = {
      method,
      url,
      headers: { "content-type": "application/json" },
      async *[Symbol.asyncIterator]() {
        if (bodyObj !== undefined) yield Buffer.from(JSON.stringify(bodyObj));
      },
      on(ev, cb) {
        if (ev === "data" && bodyObj !== undefined) cb(Buffer.from(JSON.stringify(bodyObj)));
        if (ev === "end") cb();
      },
    };
    const res = {
      statusCode: 0,
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      end(payload) {
        const text = payload ? String(payload) : "";
        let json = null;
        try { json = JSON.parse(text); } catch {}
        resolve({ status: this.statusCode || 200, json, text });
      },
    };
    middleware(req, res, () => resolve({ status: 404, json: null, text: "next" }));
  });
}

const s0 = await callMock("GET", "/api/settings");
const b0 = await callMock("GET", "/api/board");
const firstName = Object.keys(b0.json.sessions)[0];
const s1 = await callMock("POST", "/api/settings", { rtk_filter: true });
const b1 = await callMock("GET", "/api/board");
const r1 = await callMock("POST", `/api/sessions/${firstName}/rtk-settings`, { rtk_filter: false });
const b2 = await callMock("GET", "/api/board");
const r2 = await callMock("POST", `/api/sessions/${firstName}/rtk-settings`, { rtk_filter: null });
const b3 = await callMock("GET", "/api/board");

console.log(JSON.stringify({
  s0_rtk: s0.json?.rtk_filter,
  b0_rtk: b0.json?.rtk_filter,
  b0_sess_has_key: Object.prototype.hasOwnProperty.call(b0.json.sessions[firstName], "rtk_filter"),
  b0_sess_rtk: b0.json.sessions[firstName].rtk_filter,
  s1_status: s1.status,
  s1_rtk: s1.json?.rtk_filter,
  b1_rtk: b1.json?.rtk_filter,
  r1_status: r1.status,
  r1_json: r1.json,
  b2_sess_rtk: b2.json.sessions[firstName].rtk_filter,
  r2_status: r2.status,
  r2_json: r2.json,
  b3_sess_rtk: b3.json.sessions[firstName].rtk_filter,
}));
"""
    )
    assert got.get("s0_rtk", ABSENT) is False, got
    assert got.get("b0_rtk", ABSENT) is False, got
    assert got["b0_sess_has_key"] is True and got.get("b0_sess_rtk", ABSENT) is None, got
    assert got["s1_status"] == 200 and got.get("s1_rtk", ABSENT) is True, got
    assert got.get("b1_rtk", ABSENT) is True, got
    assert got["r1_status"] == 200 and got["r1_json"] == {"rtk_filter": False}, got
    assert got.get("b2_sess_rtk", ABSENT) is False, got
    assert got["r2_status"] == 200 and got["r2_json"] == {"rtk_filter": None}, got
    assert got.get("b3_sess_rtk", ABSENT) is None, got
