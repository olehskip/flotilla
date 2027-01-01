"""Regression tests for specs/switch-agent-recovery.md (SR1–SR10)."""

import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp_fake import acp_config, acp_inbox, acp_requests, acp_sid_of, install_acp_fake
from codex_fake import codex_id, requests as codex_requests
from conftest import REPO, START_SECONDS, needs_screen, wait_for
from ctl_fixtures import events_of, now_ts, post, start, strip_ts
from mcp_fixtures import stable_id
from night_helpers import edge, flotilla_messages, no_default_edges, shift
from sdk_fixtures import (
    RunnerConn,
    call_tool,
    fake_op,
    inbox,
    runner_sock,
    sdk,  # noqa: F401
    sdk_new,
    start_runner,
    starts,
)
from test_driver_contract import DRIVERS, parts
from test_live_link_hold import Sent, record_runner_calls
from test_overdue_actions import _log_flotilla_msg, _make_app
from test_queued_behind import waiting_behind
from test_r3_images import png
from test_r3_uploads import upload
from test_safe_clear import LIST_KEYS, screens_named
from test_safe_clear_agy import agy  # noqa: F401
from test_starred import add_session, recent_ts
from test_switch_agent import HANDOFF, OLD_PROMPT, session_with_history, switch_board  # noqa: F401
from test_turn_cost_serve import agent_session, sub_cost, sub_records, write_subagent

from flotilla.lifecycle import auto_continue, auto_reload, snapshots
from flotilla.coordination import board_alerts, delegates as delegates_mod, say as say_mod, sends, tool_ops
from flotilla import control as control_mod
from flotilla.drivers import DRIVERS as DRIVER_CLASSES
from flotilla.log import EventLog

FRONTEND = REPO / "frontend"
LOCAL_NODE_MODULES = FRONTEND / "node_modules"
FALLBACK_NODE_MODULES = Path.home() / "flotilla" / "frontend" / "node_modules"
NODE_MODULES = LOCAL_NODE_MODULES if (LOCAL_NODE_MODULES / "typescript").exists() else FALLBACK_NODE_MODULES
HAS_NODE_TS = shutil.which("node") is not None and (NODE_MODULES / "typescript").exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def _wrap_codex_proxy(board, *, reject_handoff_flag: Path | None = None,
                      suppress_interrupt_completed_flag: Path | None = None) -> None:
    """Wrap board.bin/codex to selectively reject <flotilla-handoff> turn/start or drop interrupted turn/completed."""
    real_codex = board.bin / "codex-real"
    if not real_codex.exists():
        os.replace(board.bin / "codex", real_codex)
    wrapper = board.bin / "codex"
    wrapper.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys, threading
from pathlib import Path

REAL = {str(real_codex)!r}
REJECT_FLAG = {str(reject_handoff_flag) if reject_handoff_flag else None!r}
SUPPRESS_INT_FLAG = {str(suppress_interrupt_completed_flag) if suppress_interrupt_completed_flag else None!r}

if "app-server" not in sys.argv[1:] or "--managed-daemon" in sys.argv[1:]:
    os.execv(REAL, [REAL, *sys.argv[1:]])

proc = subprocess.Popen(
    [REAL, *sys.argv[1:]],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=sys.stderr,
    text=True,
    bufsize=1,
)
out_lock = threading.Lock()

def emit(line):
    with out_lock:
        sys.stdout.write(line)
        sys.stdout.flush()

def pump_stdout():
    for raw in proc.stdout:
        if SUPPRESS_INT_FLAG and Path(SUPPRESS_INT_FLAG).exists():
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = {{}}
            if (
                msg.get("method") == "turn/completed"
                and (msg.get("params") or {{}}).get("turn", {{}}).get("status") == "interrupted"
            ):
                continue
        emit(raw)

t = threading.Thread(target=pump_stdout, daemon=True)
t.start()

for raw in sys.stdin:
    if REJECT_FLAG and Path(REJECT_FLAG).exists():
        try:
            msg = json.loads(raw)
        except ValueError:
            msg = {{}}
        if msg.get("method") == "turn/start":
            inp = json.dumps((msg.get("params") or {{}}).get("input") or [])
            if "<flotilla-handoff>" in inp:
                err = {{"id": msg["id"], "error": {{"code": -32000, "message": "rejected opening handoff"}}}}
                emit(json.dumps(err) + "\\n")
                continue
    proc.stdin.write(raw)
    proc.stdin.flush()

proc.stdin.close()
t.join(timeout=5)
sys.exit(proc.wait())
""")
    wrapper.chmod(0o755)


def _received_texts(board, driver, sid):
    return ["".join(parts(item)[0]) for item in DRIVERS[driver].received(board, sid)]


def _sock_ok(board, sid: str) -> bool:
    try:
        conn = RunnerConn(runner_sock(board, sid))
    except OSError:
        return False
    try:
        reply = conn.request({"op": "status"}, timeout=1.0)
        return bool(reply.get("ok")) and not reply.get("stopping")
    except OSError:
        return False
    finally:
        conn.close()


def _kill_serve(board) -> None:
    """Crash flotilla serve (and its child processes) via SIGKILL without running shutdown cleanup."""
    pid = board.server.pid
    os.killpg(pid, signal.SIGKILL)
    board.server.wait(timeout=10)
    board.server = None


def _upload_png(board, name: str, data: bytes, filename: str = "shot.png") -> Path:
    status, body = upload(board, name, data, filename)
    assert status == 200, body
    path = Path(body["path"])
    assert (board.state / "uploads") in path.parents and path.read_bytes() == data, path
    return path


def _in_background(fn):
    result = {}

    def _run():
        try:
            result["r"] = fn()
        except Exception as exc:
            result["error"] = exc

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t, result


def _run_frontend_node(script_body: str, args: dict) -> dict:
    """Run a frontend TSX/TS check in Node with React + mocked antd/board UI."""
    preamble = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const realReact = require("react");
const realJsxRuntime = require("react/jsx-runtime");
const ReactDOMServer = require("react-dom/server");

const hookCounts = new Map();
const hookStates = new Map();
const resetHooks = () => hookCounts.clear();
const clearHooks = () => { resetHooks(); hookStates.clear(); };

function reactFor(file) {
  return {
    ...reactStub,
    useState(init) {
      const index = hookCounts.get(file) ?? 0;
      hookCounts.set(file, index + 1);
      const key = file + ":" + index;
      if (!hookStates.has(key)) hookStates.set(key, typeof init === "function" ? init() : init);
      return [hookStates.get(key), value => {
        hookStates.set(key, typeof value === "function" ? value(hookStates.get(key)) : value);
      }];
    },
  };
}

const reactStub = {
  ...realReact,
  useId: () => "test-id",
  useEffect: () => {},
  useMemo: (fn) => fn(),
  useCallback: (fn) => fn,
  useRef: (v) => ({ current: v }),
  useSyncExternalStore: (_sub, getSnap, getServerSnap) => (getServerSnap || getSnap)(),
};

const captured = {
  selects: [],
  buttons: [],
  modals: [],
  menus: [],
  switchCalls: [],
};
const resetCaptured = () => {
  captured.selects.length = 0;
  captured.buttons.length = 0;
  captured.modals.length = 0;
  captured.menus.length = 0;
};

const makeEl = (tag) => (props = {}) => {
  const kids = [];
  if (props.label && typeof props.label === "string") kids.push(props.label);
  if (props.children !== undefined) kids.push(props.children);
  return realReact.createElement(tag, {
    className: props.className,
    id: props.id,
    disabled: props.disabled ? true : undefined,
    "aria-label": props["aria-label"],
    "data-title": typeof props.title === "string" ? props.title : undefined,
  }, ...kids);
};

const FormComp = (props = {}) => realReact.createElement("form", null, props.children);
FormComp.Item = (props = {}) => realReact.createElement(
  "div",
  { "data-form-item": String(props.label || ""), "data-html-for": props.htmlFor },
  props.label ? realReact.createElement("label", { htmlFor: props.htmlFor }, props.label) : null,
  props.children,
);

const InputComp = makeEl("input");
InputComp.TextArea = (props = {}) => realReact.createElement("textarea", { id: props.id, value: props.value || "" });

const antdStub = new Proxy({
  Modal: (props = {}) => {
    captured.modals.push(props);
    return props.open ? realReact.createElement("div", { "data-modal": props.title }, props.children) : null;
  },
  Form: FormComp,
  Select: (props = {}) => {
    captured.selects.push(props);
    return realReact.createElement("select", { id: props.id, "data-value": props.value ?? "" },
      ...(props.options || []).map((o) => realReact.createElement("option", { key: o.value, value: o.value }, o.label)));
  },
  AutoComplete: (props = {}) => realReact.createElement("input", { id: props.id, placeholder: props.placeholder }),
  Input: InputComp,
  Checkbox: (props = {}) => realReact.createElement("label", null,
    realReact.createElement("input", { type: "checkbox", checked: !!props.checked }), props.children),
  Button: (props = {}) => {
    captured.buttons.push(props);
    return realReact.createElement("button", {
      type: "button",
      disabled: !!props.disabled,
      "aria-label": props["aria-label"],
    }, props.children || props.label || "");
  },
  Dropdown: (props = {}) => {
    if (props.menu) captured.menus.push(props.menu);
    return realReact.createElement("div", null, props.children);
  },
  Tooltip: (props = {}) => realReact.createElement("span", {
    "data-tooltip": typeof props.title === "string" ? props.title : "",
  }, props.children),
  Tag: makeEl("span"),
  Flex: makeEl("div"),
  Space: makeEl("div"),
  Descriptions: Object.assign(makeEl("div"), { Item: makeEl("div") }),
  Typography: { Text: makeEl("span"), Title: makeEl("span"), Paragraph: makeEl("p") },
  Table: (props = {}) => {
    const cols = props.columns || [];
    const rows = props.dataSource || [];
    return realReact.createElement("table", null,
      realReact.createElement("tbody", null,
        rows.map((row, idx) =>
          realReact.createElement("tr", { key: row[props.rowKey] || idx, "data-row-key": row[props.rowKey] || idx },
            cols.map((col, cidx) => {
              const val = col.dataIndex ? row[col.dataIndex] : undefined;
              const cell = col.render ? col.render(val, row, idx) : val;
              return realReact.createElement("td", { key: col.key || cidx, "data-col": col.key || "" }, cell);
            })))));
  },
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

let mockBoardData = {};
let mockSwitchPending = false;

const boardUiStub = new Proxy({
  EmptyValue: () => realReact.createElement("span", null, "-"),
  LiveStatus: () => null,
  TableEmpty: () => null,
  TableSection: (props = {}) => realReact.createElement("section", { "data-title": props.title }, props.children),
  formatTimestamp: (ts) => String(ts || ""),
  orEmpty: (v) => (v == null || v === "" ? "-" : String(v)),
  useNow: () => Date.parse("2026-12-08T10:00:42Z"),
  useAction: () => ({
    pending: () => mockSwitchPending,
    error: () => null,
    clearError: () => {},
    run: async (_key, fn) => {
      await fn(new AbortController().signal);
      return { status: "ok" };
    },
  }),
  useConfirmAction: () => ({
    pending: () => false,
    run: async () => ({ status: "ok" }),
  }),
  usePolling: () => ({ refresh: async () => {} }),
  useTableProps: () => ({}),
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

const iconProxy = new Proxy({}, {
  get: (_t, prop) => (prop === "__esModule" ? true : makeEl("span")),
});

const loaded = new Map();
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function loadModule(absPath, overrides = {}) {
  if (overrides[absPath]) return overrides[absPath];
  if (loaded.has(absPath)) return loaded.get(absPath).exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(absPath, "utf8"), {
    fileName: absPath,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  loaded.set(absPath, mod);
  const req = (spec) => {
    if (spec.startsWith("node:") || spec.startsWith("@dnd-kit/")) return require(spec);
    if (spec === "react") return reactFor(absPath);
    if (spec === "react/jsx-runtime") return realJsxRuntime;
    if (spec === "react-dom/server") return ReactDOMServer;
    if (spec === "antd") return antdStub;
    if (spec === "#board-ui") return boardUiStub;
    if (spec === "@ant-design/icons") return iconProxy;
    if (spec.endsWith(".css")) return {};
    if (spec.startsWith(".")) {
      const target = resolveFile(path.dirname(absPath), spec);
      return loadModule(target, overrides);
    }
    return new Proxy(function () { return () => null; }, {
      get: (_t, p) => (p === "__esModule" ? true : () => null),
      apply: () => () => null,
    });
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports,
    module: mod,
    require: req,
    console, Date, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean, RegExp, Error,
    TypeError, RangeError, Symbol, Proxy, Promise, URL, URLSearchParams, AbortController, Buffer,
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
    window: {
      addEventListener: () => {},
      removeEventListener: () => {},
      location: { pathname: "/", search: "", hash: "" },
      matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
    },
    document: { title: "", addEventListener: () => {} },
    localStorage: { getItem: () => null, setItem: () => {} },
    sessionStorage: { getItem: () => null, setItem: () => {} },
  });
  return mod.exports;
}
"""
    script = f"const FRONTEND = {json.dumps(str(FRONTEND))};\nconst ARGS = {json.dumps(args)};\n" + preamble + "\n" + script_body
    env = {**os.environ, "TZ": "UTC", "NODE_PATH": str(NODE_MODULES)}
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(FRONTEND),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---- SR1: Slow source stop timeout reconciliation


@needs_screen
def test_sr1_unreachable_socket_refused_before_stopping(switch_board):
    """SR1: An unreachable runner socket raises Refused (HTTP 409) before stopping or logging switch events."""
    board = switch_board
    name, sid = sdk_new(board, "--driver", "claude")
    sock = runner_sock(board, sid)
    assert sock.exists()
    sock.unlink()

    status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"})
    assert status == 409, body
    assert "not reachable" in body["detail"].lower(), body
    assert events_of(board, "session_driver") == []
    assert events_of(board, "session_switch") == []


@needs_screen
def test_sr1_runner_cancel_switch_status_without_blocking_on_lock(sdk):
    """SR1: Runner.answer handles cancel_switch immediately without blocking on self.lock and returns stopping/pending fields."""
    r = start_runner(sdk, None, pre=("--driver", "claude"))
    try:
        conn = RunnerConn(runner_sock(sdk, r.sid))
        try:
            assert conn.request({"op": "send", "id": "u1", "text": "busy [hold]"})["ok"] is True
            assert wait_for(lambda: len(inbox(sdk, r.sid)) == 1, 10, 0.05)

            reply = conn.request({"op": "status", "cancel_switch": "sw-1"}, timeout=3.0)
            assert reply.get("ok") is True, reply
            assert reply.get("stopping") is False, reply
            assert reply.get("done") is False, reply
            assert "pending_inputs" in reply, reply
        finally:
            conn.close()
    finally:
        fake_op(sdk, r.sid, {"op": "release"})
        r.stop()


@needs_screen
def test_sr1_slow_source_stop_reconciles_and_resumes_original_session(sdk):
    """SR1: Slow source stop exceeding FLOTILLA_EXIT_SECONDS reconciles, resumes original session, and keeps it usable."""
    install_acp_fake(sdk)
    start(sdk, FLOTILLA_EXIT_SECONDS="0.35")
    name, sid = sdk_new(sdk, "--driver", "claude")
    status, body = post(sdk, f"/api/sessions/{name}/send", {"text": OLD_PROMPT})
    assert status == 200, body
    assert wait_for(lambda: OLD_PROMPT in inbox(sdk, sid), 15, 0.1)
    assert sdk.wait_session(name, {"status": "idle"})["status"] == "idle"

    delay_file = sdk.out / "exit_delay"
    delay_file.write_text("2.0")
    try:
        status, body = post(sdk, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
        assert status == 500, body
    finally:
        delay_file.unlink(missing_ok=True)

    row = sdk.wait_session(name, {"running": True, "driver": "claude", "session_id": sid}, timeout=20)
    assert (row["running"], row["driver"], row["session_id"]) == (True, "claude", sid), row
    assert starts(sdk, sid) == ["new", "resume"]
    assert events_of(sdk, "session_driver") == []
    switches = events_of(sdk, "session_switch")
    assert switches and switches[-1]["phase"] == "done", switches

    status, body = post(sdk, f"/api/sessions/{name}/send", {"text": "still usable after slow stop"})
    assert status == 200, body
    assert wait_for(lambda: "still usable after slow stop" in inbox(sdk, sid), 15, 0.1)


# ---- SR2: Serve restart during switch recovery


@needs_screen
def test_sr2_restart_during_handoff_resumes_source_and_delivers_queued_sends(switch_board):
    """SR2: Killing serve during 'handoff' before session_driver resumes original session on startup and drains held sends."""
    board = switch_board
    name, sid, before = session_with_history(board, "claude")
    compact_cfg = {
        "mode": "hold",
        "response": HANDOFF,
        "snapshots": str(board.state / "snapshots" / before["id"]),
    }
    (board.out / "compact.json").write_text(json.dumps(compact_cfg))

    t, res = _in_background(
        lambda: post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
    )
    assert wait_for(
        lambda: any(e.get("phase") == "handoff" for e in events_of(board, "session_switch"))
        and (board.out / "handoffs.jsonl").exists(),
        timeout=20,
        interval=0.05,
    ), events_of(board, "session_switch")
    stopping = events_of(board, "session_switch")[0]
    assert board.board()["sessions"][name]["switch_progress"] == {
        "phase": "handoff",
        "started": stopping["ts"],
        "reason": None,
    }
    assert events_of(board, "session_driver") == []

    # While switch is active: resume refuses and user sends stay queued.
    res_status, res_body = post(board, f"/api/sessions/{name}/resume")
    assert res_status == 409, res_body
    q_status, q_body = post(board, f"/api/sessions/{name}/send", {"text": "queued during handoff"})
    assert q_status == 200, q_body
    q_items = board.get_json(f"/api/sessions/{name}/queue")
    assert any(i.get("id") == q_body["id"] and i.get("state") == "queued" for i in q_items), q_items

    _kill_serve(board)
    t.join(timeout=5)
    start(board)

    recovered = board.wait_session(name, {"running": True, "driver": "claude", "session_id": sid}, timeout=20)
    assert (recovered["running"], recovered["driver"], recovered["session_id"]) == (True, "claude", sid), recovered
    switches = events_of(board, "session_switch")
    assert switches[-1]["phase"] == "done", switches
    assert events_of(board, "session_driver") == []
    assert wait_for(lambda: inbox(board, sid).count("queued during handoff") == 1, 15, 0.1), inbox(board, sid)


@needs_screen
def test_sr2_restart_during_starting_rolls_back_cleans_screen_and_resumes_source(sdk):
    """SR2: Killing serve during 'starting' after session_driver rolls back on startup when target fails and recovers source."""
    install_acp_fake(sdk)
    start(sdk, FLOTILLA_START_SECONDS="15")
    name, sid, _ = session_with_history(sdk, "claude")
    acp_config(sdk, prompt_prefix_delay=3.0, prompt_rpc_error="forced startup error")

    t, _ = _in_background(
        lambda: post(sdk, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
    )
    assert wait_for(
        lambda: any(e.get("phase") == "starting" for e in events_of(sdk, "session_switch"))
        and len(events_of(sdk, "session_driver")) == 1,
        timeout=20,
        interval=0.05,
    ), (events_of(sdk, "session_switch"), events_of(sdk, "session_driver"))

    # While switch is active in 'starting': resume refuses and user send stays queued.
    res_status, res_body = post(sdk, f"/api/sessions/{name}/resume")
    assert res_status == 409, res_body
    q_status, q_body = post(sdk, f"/api/sessions/{name}/send", {"text": "queued during starting"})
    assert q_status == 200, q_body
    q_items = sdk.get_json(f"/api/sessions/{name}/queue")
    assert any(i.get("id") == q_body["id"] and i.get("state") == "queued" for i in q_items), q_items

    _kill_serve(sdk)
    t.join(timeout=5)
    start(sdk, FLOTILLA_START_SECONDS="15")

    recovered = sdk.wait_session(name, {"running": True, "driver": "claude", "session_id": sid}, timeout=25)
    assert (recovered["running"], recovered["driver"], recovered["session_id"]) == (True, "claude", sid), recovered
    driver_events = events_of(sdk, "session_driver")
    assert len(driver_events) == 2, driver_events
    assert driver_events[1].get("rollback") is True and driver_events[1]["driver"] == "claude", driver_events
    assert driver_events[1]["session_id"] == sid, driver_events
    switches = events_of(sdk, "session_switch")
    assert switches[-1]["phase"] == "done", switches
    assert screens_named(sdk, f"flotilla_{name}") == 1
    assert wait_for(lambda: inbox(sdk, sid).count("queued during starting") == 1, 15, 0.1), inbox(sdk, sid)


@needs_screen
@pytest.mark.serial
def test_sr2_restart_during_resuming_clears_pending_switch_and_delivers_sends(switch_board):
    """SR2: Restarting serve during 'resuming' (with resumed source alive or new_id alive) resolves to 'done' and delivers sends."""
    board = switch_board
    name, sid, before = session_with_history(board, "claude")
    stable_id = before["id"]

    # Case 1: ACP opening handoff rejection logs phase="resuming" and resumes source runner before serve dies.
    acp_config(board, prompt_rpc_error="rejected opening prompt")
    t1, _ = _in_background(
        lambda: post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
    )
    assert wait_for(
        lambda: any(e.get("phase") == "resuming" for e in events_of(board, "session_switch"))
        and any(e.get("rollback") is True for e in events_of(board, "session_driver"))
        and _sock_ok(board, sid),
        timeout=20,
        interval=0.05,
    ), (events_of(board, "session_switch"), events_of(board, "session_driver"))

    _kill_serve(board)
    t1.join(timeout=5)

    # If resume_previous logged phase="done" in the race window before SIGKILL, roll back only that trailing row
    # so the DB state matches a crash while phase="resuming" with the healthy source runner already on screen.
    with closing(sqlite3.connect(board.db_path)) as conn:
        rows = conn.execute(
            "SELECT seq, event FROM events WHERE type = 'session_switch' ORDER BY seq"
        ).fetchall()
        assert rows, "expected session_switch events"
        last_seq, last_raw = rows[-1]
        if json.loads(last_raw).get("phase") == "done":
            conn.execute("DELETE FROM events WHERE seq = ?", (last_seq,))
            conn.commit()

    pre_restart = EventLog(board.db_path)
    with closing(pre_restart.db):
        assert pre_restart.pending_switches.get(stable_id, {}).get("phase") == "resuming", pre_restart.pending_switches
    assert _sock_ok(board, sid)

    restart_t0 = time.monotonic()
    start(board)
    restart_elapsed = time.monotonic() - restart_t0
    assert restart_elapsed < 15.0, f"recover_switch blocked on healthy resuming screen ({restart_elapsed:.2f}s)"

    recovered = board.wait_session(name, {"running": True, "driver": "claude", "session_id": sid, "status": "idle"}, timeout=20)
    assert (recovered["running"], recovered["driver"], recovered["session_id"]) == (True, "claude", sid), recovered
    switches = events_of(board, "session_switch")
    assert switches and switches[-1]["phase"] == "done", switches
    post_restart = EventLog(board.db_path)
    with closing(post_restart.db):
        assert post_restart.pending_switches == {}, post_restart.pending_switches
    assert screens_named(board, f"flotilla_{name}") == 1

    st1, body1 = post(board, f"/api/sessions/{name}/send", {"text": "queued after resuming restart"})
    assert st1 == 200, body1
    assert wait_for(lambda: inbox(board, sid).count("queued after resuming restart") == 1, 15, 0.1), inbox(board, sid)
    assert board.wait_session(name, {"status": "idle"}, timeout=15)["status"] == "idle"

    # Case 2: phase="resuming" when target new_id was still alive on screen stops new_id, resumes source, and delivers queued sends.
    rollback_ready = board.base / "rollback-ready"
    acp_config(board, prompt_gates={"1": str(rollback_ready)}, prompt_rpc_error="forced startup error")
    t2, _ = _in_background(
        lambda: post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
    )
    starting_evt = {}

    def _in_starting_with_new_id():
        for evt in reversed(events_of(board, "session_switch")):
            if evt.get("phase") == "starting" and evt.get("new_id"):
                if _sock_ok(board, evt["new_id"]):
                    starting_evt.update(evt)
                    return True
        return False

    assert wait_for(_in_starting_with_new_id, timeout=20, interval=0.05), events_of(board, "session_switch")
    switch_id_2 = starting_evt["id"]
    new_id = starting_evt["new_id"]

    q_status, q_body = post(board, f"/api/sessions/{name}/send", {"text": "queued before new_id resuming"})
    assert q_status == 200, q_body
    q_items = board.get_json(f"/api/sessions/{name}/queue")
    assert any(i.get("id") == q_body["id"] and i.get("state") == "queued" for i in q_items), q_items

    _kill_serve(board)
    t2.join(timeout=5)

    replayed = EventLog(board.db_path)
    with closing(replayed.db):
        assert replayed.pending_switches[stable_id]["phase"] == "starting", replayed.pending_switches
        replayed.append({
            "type": "session_driver",
            "session": stable_id,
            "driver": "claude",
            "from_driver": "antigravity",
            "model": before["model"],
            "effort": before["effort"],
            "session_id": sid,
            "previous": new_id,
            "compact": None,
            "compact_reason": None,
            "rollback": True,
        })
        replayed.append({
            "type": "session_switch",
            "id": switch_id_2,
            "session": stable_id,
            "phase": "resuming",
        })
        assert replayed.pending_switches.get(stable_id, {}).get("phase") == "resuming", replayed.pending_switches

    assert _sock_ok(board, new_id)
    rollback_ready.touch()
    start(board)
    recovered2 = board.wait_session(name, {"running": True, "driver": "claude", "session_id": sid, "status": "idle"}, timeout=25)
    assert (recovered2["running"], recovered2["driver"], recovered2["session_id"]) == (True, "claude", sid), recovered2
    switches2 = events_of(board, "session_switch")
    assert switches2 and switches2[-1]["id"] == switch_id_2 and switches2[-1]["phase"] == "done", switches2
    post_restart2 = EventLog(board.db_path)
    with closing(post_restart2.db):
        assert post_restart2.pending_switches == {}, post_restart2.pending_switches
    assert screens_named(board, f"flotilla_{name}") == 1
    assert wait_for(lambda: inbox(board, sid).count("queued before new_id resuming") == 1, 15, 0.1), inbox(board, sid)

    st2, body2 = post(board, f"/api/sessions/{name}/send", {"text": "usable after new_id resuming"})
    assert st2 == 200, body2
    assert wait_for(lambda: inbox(board, sid).count("usable after new_id resuming") == 1, 15, 0.1), inbox(board, sid)


@needs_screen
def test_committed_switch_survives_serve_restart(switch_board):
    """SR2: A committed switch remains on the target driver and conversation after serve restarts."""
    board = switch_board
    name, old_sid, before = session_with_history(board, "claude")
    status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=90)
    assert status == 200, body

    switched = board.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    target_sid = switched["session_id"]
    assert target_sid != old_sid
    assert switched["id"] == before["id"]
    assert wait_for(
        lambda: any("<flotilla-handoff>" in text for text in _received_texts(board, "antigravity", target_sid)),
        15,
    )
    events_before = events_of(board, "session_driver")
    assert len(events_before) == 1

    assert board.stop_server() == 0
    board.start_server(password=False)
    after = board.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    assert (after["id"], after["driver"], after["session_id"], after["running"], after["status"]) == (
        before["id"], "antigravity", target_sid, True, "idle"
    ), after
    assert after["capabilities"] == DRIVERS["antigravity"].capabilities
    assert events_of(board, "session_driver") == events_before

    followup = "after committed switch restart"
    send_status, send_body = post(board, f"/api/sessions/{name}/send", {"text": followup})
    assert send_status == 200, send_body
    assert wait_for(lambda: any(followup in text for text in _received_texts(board, "antigravity", target_sid)), 15)
    assert not any(followup in text for text in _received_texts(board, "claude", old_sid))
    assert board.wait_session(name, {"status": "idle"}, timeout=15)["status"] == "idle"


# ---- SR3: Target opening handoff rejection rolls back


@needs_screen
def test_sr3_codex_opening_handoff_rejection_rolls_back(switch_board):
    """SR3: Target Codex rejecting turn/start for <flotilla-handoff> fails switch, logs rollback, and restores source."""
    board = switch_board
    reject_flag = board.out / "reject-codex-handoff"
    _wrap_codex_proxy(board, reject_handoff_flag=reject_flag)
    name, sid, _ = session_with_history(board, "claude")
    reject_flag.touch()

    status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "codex"}, timeout=60)
    assert status != 200, body

    driver_events = events_of(board, "session_driver")
    assert len(driver_events) == 2, driver_events
    assert driver_events[0]["driver"] == "codex"
    assert (driver_events[1]["driver"], driver_events[1]["from_driver"], driver_events[1]["session_id"],
            driver_events[1].get("rollback")) == ("claude", "codex", sid, True), driver_events

    restored = board.wait_session(name, {"running": True, "driver": "claude", "session_id": sid}, timeout=20)
    assert (restored["running"], restored["driver"], restored["session_id"]) == (True, "claude", sid)
    assert starts(board, sid) == ["new", "resume"]

    status, body = post(board, f"/api/sessions/{name}/send", {"text": "after codex rejection"})
    assert status == 200, body
    assert wait_for(lambda: "after codex rejection" in inbox(board, sid), 15, 0.1)


@needs_screen
def test_sr3_acp_opening_handoff_rejection_rolls_back(switch_board):
    """SR3: Target Antigravity rejecting session/prompt for opening handoff fails switch and restores source."""
    board = switch_board
    name, sid, _ = session_with_history(board, "claude")
    acp_config(board, prompt_rpc_error="rejected opening prompt")

    status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
    assert status != 200, body

    switches = events_of(board, "session_switch")
    assert [event["phase"] for event in switches] == [
        "stopping", "handoff", "starting", "resuming", "done"
    ]
    assert "rejected opening prompt" in switches[-2]["reason"]
    assert switches[-2]["reason"] in body["detail"]
    assert "switch_progress" not in board.board()["sessions"][name]
    driver_events = events_of(board, "session_driver")
    assert len(driver_events) == 2, driver_events
    assert driver_events[1].get("rollback") is True and driver_events[1]["session_id"] == sid, driver_events
    restored = board.wait_session(name, {"running": True, "driver": "claude", "session_id": sid}, timeout=20)
    assert (restored["running"], restored["driver"], restored["session_id"]) == (True, "claude", sid)


@needs_screen
def test_sr3_startup_status_does_not_mark_subscribed(sdk):
    """SR3: Querying startup_status does not mark the runner subscribed before RunnerLink subscribes."""
    r = start_runner(sdk, None, pre=("--driver", "claude"))
    try:
        probe = RunnerConn(runner_sock(sdk, r.sid))
        try:
            reply = probe.request({"op": "startup_status"})
            assert reply.get("ok") is True, reply
        finally:
            probe.close()

        sub = RunnerConn(runner_sock(sdk, r.sid))
        try:
            sub_reply = sub.request({"op": "subscribe"})
            assert sub_reply.get("ok") is True, sub_reply
            assert sub.request({"op": "send", "id": "u1", "text": "hello after probe"})["ok"] is True
            assert sub.wait_line(lambda ln: ln.get("type") == "status" and ln.get("busy") is True, timeout=10) is not None
        finally:
            sub.close()
    finally:
        r.stop()


@needs_screen
def test_sr3_claude_held_streaming_opening_turn_succeeds_at_stream_start(sdk):
    """SR3: Switching to Claude with a held streaming opening prompt succeeds at root StreamEvent start, then releasing completes the turn."""
    install_acp_fake(sdk)
    start(sdk, FLOTILLA_START_SECONDS="4")
    name, old_sid, before = session_with_history(sdk, "antigravity")

    status, body = post(
        sdk,
        f"/api/sessions/{name}/switch-agent",
        {"driver": "claude", "prompt": "open [hold]"},
        timeout=30,
    )
    assert status == 200, body

    after = sdk.wait_session(name, {"driver": "claude", "running": True}, timeout=15)
    new_sid = after["session_id"]
    assert new_sid != old_sid
    assert after["id"] == before["id"]
    assert starts(sdk, new_sid) == ["new"]
    assert wait_for(lambda: any("open [hold]" in text for text in _received_texts(sdk, "claude", new_sid)), 10, 0.05)
    assert sdk.wait_session(name, {"driver": "claude", "running": True, "status": "busy"}, timeout=10)["status"] == "busy"
    assert len(events_of(sdk, "session_driver")) == 1
    assert events_of(sdk, "session_switch")[-1]["phase"] == "done"

    fake_op(sdk, new_sid, {"op": "release"})
    assert sdk.wait_session(name, {"driver": "claude", "running": True, "status": "idle"}, timeout=15)["status"] == "idle"

    st2, body2 = post(sdk, f"/api/sessions/{name}/send", {"text": "after held open"})
    assert st2 == 200, body2
    assert wait_for(lambda: any("after held open" in text for text in _received_texts(sdk, "claude", new_sid)), 15, 0.1)
    assert sdk.wait_session(name, {"status": "idle"}, timeout=15)["status"] == "idle"


# ---- SR4: Codex queued user sends preserved across switch


@needs_screen
def test_sr4_codex_queued_user_send_preserved_across_switch(switch_board):
    """SR4 (D10): Switching away from Codex while a non-steerable turn is held preserves a queued user send and delivers it once to replacement."""
    board = switch_board
    name, sid = sdk_new(board, "--driver", "codex")
    thread_id = codex_id(board, sid)

    st, body = post(board, f"/api/sessions/{name}/send", {"text": "old turn [hold] [non-steerable]"})
    assert st == 200, body
    assert board.wait_session(name, {"status": "busy"})["status"] == "busy"
    assert wait_for(lambda: len(codex_requests(board, "turn/start", thread_id)) == 1, 10, 0.05)

    st, queued = post(board, f"/api/sessions/{name}/send", {"text": "queued from codex"})
    assert st == 200, queued
    assert wait_for(
        lambda: waiting_behind(board.get_json(f"/api/sessions/{name}/queue"), queued["id"]) == [],
        timeout=10,
        interval=0.1,
    )

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "claude", "interrupt": True}, timeout=120)
    assert st == 200, body
    after = board.wait_session(name, {"driver": "claude", "running": True}, timeout=20)
    new_sid = after["session_id"]

    assert len(codex_requests(board, "turn/start", thread_id)) == 1
    assert wait_for(lambda: len(inbox(board, new_sid)) >= 2, 15, 0.1), inbox(board, new_sid)
    got = inbox(board, new_sid)
    assert "<flotilla-handoff>" in got[0], got
    assert got[1:] == ["queued from codex"], got


@needs_screen
def test_sr4_codex_interrupt_ack_without_turn_completed_preserves_queued_send(switch_board):
    """SR4 (D10): Even when Codex acks turn/interrupt without emitting turn/completed on a non-steerable turn, queued user send is delivered once."""
    board = switch_board
    suppress_flag = board.out / "suppress-interrupt-completed"
    _wrap_codex_proxy(board, suppress_interrupt_completed_flag=suppress_flag)

    name, sid = sdk_new(board, "--driver", "codex")
    thread_id = codex_id(board, sid)

    st, body = post(board, f"/api/sessions/{name}/send", {"text": "old turn [hold] [non-steerable]"})
    assert st == 200, body
    assert board.wait_session(name, {"status": "busy"})["status"] == "busy"
    assert wait_for(lambda: len(codex_requests(board, "turn/start", thread_id)) == 1, 10, 0.05)

    st, queued = post(board, f"/api/sessions/{name}/send", {"text": "queued without turn completed"})
    assert st == 200, queued
    assert wait_for(
        lambda: waiting_behind(board.get_json(f"/api/sessions/{name}/queue"), queued["id"]) == [],
        timeout=10,
        interval=0.1,
    )

    suppress_flag.touch()
    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "claude", "interrupt": True}, timeout=120)
    assert st == 200, body
    after = board.wait_session(name, {"driver": "claude", "running": True}, timeout=20)
    new_sid = after["session_id"]

    assert len(codex_requests(board, "turn/start", thread_id)) == 1
    assert wait_for(lambda: len(inbox(board, new_sid)) >= 2, 15, 0.1), inbox(board, new_sid)
    got = inbox(board, new_sid)
    assert "<flotilla-handoff>" in got[0], got
    assert got[1:] == ["queued without turn completed"], got


# ---- SR5: Queued peer messages preserved under original ID & queue order


@needs_screen
@pytest.mark.parametrize("operation", ["switch-agent", "compact"])
def test_sr5_queued_peer_and_user_sends_delivered_once_in_fifo_order(request, operation):
    """D4, SR5: Interleaved user and peer messages in input_queue arrive once on replacement in FIFO order with original peer ID."""
    if operation == "compact":
        from test_safe_clear_agy import seed_agy_artifacts
        board, home = request.getfixturevalue("agy")
    else:
        board = request.getfixturevalue("switch_board")
    no_default_edges(board)
    sender = board.name()
    name = board.name()
    edge(board, sender, name)
    _, sender_sid = sdk_new(board, "--driver", "claude", name=sender)
    _, agy_sid = sdk_new(board, "--driver", "antigravity", name=name)
    if operation == "compact":
        seed_agy_artifacts(home, acp_sid_of(board, agy_sid))
        acp_config(board, prompt_replies={"1": "Private handoff"})

    st, body = post(board, f"/api/sessions/{name}/send", {"text": "busy [hold]"})
    assert st == 200, body
    assert board.wait_session(name, {"status": "busy"})["status"] == "busy"
    assert wait_for(lambda: len(acp_inbox(board, agy_sid)) == 1, 10, 0.05)

    first = "user-first"
    if operation == "compact":
        image = png((12, 34, 56), 6)
        first += f"\n[image: {_upload_png(board, name, image)}]"
    st, u1 = post(board, f"/api/sessions/{name}/send", {"text": first})
    assert st == 200, u1
    assert wait_for(
        lambda: waiting_behind(board.get_json(f"/api/sessions/{name}/queue"), u1["id"]) == [],
        timeout=15,
        interval=0.05,
    ), board.get_json(f"/api/sessions/{name}/queue")
    tell_res = call_tool(board, sender_sid, "tell", {"to": name, "text": "peer-middle", "require_ack": True})
    msg_id = json.loads(tell_res["result"]["content"][0]["text"])["id"]
    st, u2 = post(board, f"/api/sessions/{name}/send", {"text": "user-last"})
    assert st == 200, u2

    assert wait_for(
        lambda: waiting_behind(board.get_json(f"/api/sessions/{name}/queue"), u2["id"])
        == [("user", u1["id"]), ("peer", msg_id)],
        timeout=15,
        interval=0.1,
    )

    if operation == "compact":
        st, body = post(board, f"/api/sessions/{name}/clear", {"compact": True, "interrupt": True}, timeout=120)
        target = "antigravity"
    else:
        st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "claude", "interrupt": True}, timeout=120)
        target = "claude"
    assert st == 200, body
    after = board.wait_session(name, {"driver": target, "running": True}, timeout=20)
    new_sid = after["session_id"]
    assert new_sid != agy_sid
    received = DRIVERS[target].received
    assert wait_for(lambda: len(received(board, new_sid)) >= 4, 15, 0.1), received(board, new_sid)
    got = received(board, new_sid)
    assert len(got) == 4, got
    assert "<flotilla-handoff>" in got[0], got[0]
    if operation == "compact":
        texts, images = parts(got[1])
        assert "user-first" in "".join(texts) and images == [("image/png", image)]
    else:
        assert got[1] == "user-first", got
    assert msg_id in got[2] and "peer-middle" in got[2], got[2]
    assert got[3] == "user-last", got

    assert acp_inbox(board, agy_sid) == ["busy [hold]"]
    assert [m["id"] for m in flotilla_messages(board)] == [msg_id]
    delivered = events_of(board, "peer_delivered")
    assert [e["id"] for e in delivered] == [msg_id], delivered

    replayed = EventLog(board.db_path)
    with closing(replayed.db):
        assert not any(item.get("id") == msg_id for item in replayed.board.get("peer_queue", [])), replayed.board


def test_sr5_push_peer_enforces_pending_switches_and_busy_actions(tmp_path, monkeypatch):
    """SR5: push_peer blocks pending_switches unless allow_switch=True, allows switch-agent with allow_switch=True, and always blocks other busy actions."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    bid_b, _ = add_session(server, tmp_path, "B", running=True, status="idle")
    sent = Sent()
    record_runner_calls(monkeypatch, sent)
    monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True, input_queue=[]) if name == "B" else None)

    # 1. pending_switches active with server.busy empty
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "starting"})
    assert bid_b in server.log.pending_switches
    assert asyncio.run(server.push_peer("B", "held peer", {})) is False
    assert sent.calls == []
    assert asyncio.run(server.push_peer("B", "switch peer", {}, allow_switch=True)) is True
    assert [c["op"] for c in sent.calls] == ["peer"]

    # 2. server.busy["B"] == "switch-agent" (even after pending_switches is done)
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "done"})
    assert bid_b not in server.log.pending_switches
    server.busy["B"] = "switch-agent"
    sent.calls.clear()
    assert asyncio.run(server.push_peer("B", "held peer", {})) is False
    assert sent.calls == []
    assert asyncio.run(server.push_peer("B", "switch peer", {}, allow_switch=True)) is True
    assert [c["op"] for c in sent.calls] == ["peer"]

    # 3. Other busy actions ALWAYS block even if allow_switch=True (and even if pending_switches is active)
    server.log.append({"type": "session_switch", "id": "sw-2", "session": bid_b, "phase": "starting"})
    for action in ("clear", "restore", "reload", "stop", "compact"):
        server.busy["B"] = action
        sent.calls.clear()
        assert asyncio.run(server.push_peer("B", "blocked", {}, allow_switch=False)) is False, action
        assert asyncio.run(server.push_peer("B", "blocked", {}, allow_switch=True)) is False, action
        assert sent.calls == [], action
    server.busy.pop("B", None)


def test_sr5_sends_deliver_and_deliver_peers_before_user_honor_holds(tmp_path, monkeypatch):
    """SR5: sends.deliver and sends.deliver_peers_before_user hold delivery during pending_switches, any server.busy action, and server.reloading."""
    hold_cases = [
        ("pending_switches", lambda s, bid: s.log.append({"type": "session_switch", "id": "sw-1", "session": bid, "phase": "starting"}), lambda s, bid: s.log.append({"type": "session_switch", "id": "sw-1", "session": bid, "phase": "done"})),
        ("reloading", lambda s, _bid: s.reloading.add("B"), lambda s, _bid: s.reloading.discard("B")),
        ("busy:clear", lambda s, _bid: s.busy.__setitem__("B", "clear"), lambda s, _bid: s.busy.pop("B", None)),
        ("busy:restore", lambda s, _bid: s.busy.__setitem__("B", "restore"), lambda s, _bid: s.busy.pop("B", None)),
        ("busy:reload", lambda s, _bid: s.busy.__setitem__("B", "reload"), lambda s, _bid: s.busy.pop("B", None)),
        ("busy:stop", lambda s, _bid: s.busy.__setitem__("B", "stop"), lambda s, _bid: s.busy.pop("B", None)),
        ("busy:compact", lambda s, _bid: s.busy.__setitem__("B", "compact"), lambda s, _bid: s.busy.pop("B", None)),
        ("busy:switch-agent", lambda s, _bid: s.busy.__setitem__("B", "switch-agent"), lambda s, _bid: s.busy.pop("B", None)),
    ]

    for label, apply_hold, clear_hold in hold_cases:
        # Part 1: sends.deliver holds user send
        server, _, _ = _make_app(tmp_path / f"deliver-{label.replace(':', '_')}", monkeypatch)
        bid_b, _ = add_session(server, tmp_path, "B", running=True, status="idle")
        sent = Sent()
        record_runner_calls(monkeypatch, sent)
        monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True, input_queue=[]) if name == "B" else None)
        u1 = sends.queue_send(server, bid_b, f"msg-{label}")
        apply_hold(server, bid_b)

        asyncio.run(sends.deliver(server))
        assert sent.calls == [], label
        assert [i["state"] for i in server.log.board["queues"][bid_b] if i["id"] == u1] == ["queued"], label

        clear_hold(server, bid_b)
        asyncio.run(sends.deliver(server))
        assert [c["id"] for c in sent.ops("send")] == [u1], label
        assert [i["state"] for i in server.log.board["queues"][bid_b] if i["id"] == u1] == ["sent"], label

        # Part 2: sends.deliver_peers_before_user holds preceding peer
        server2, _, _ = _make_app(tmp_path / f"peers-{label.replace(':', '_')}", monkeypatch)
        add_session(server2, tmp_path, "A", running=True, status="idle")
        bid_b2, _ = add_session(server2, tmp_path, "B", running=True, status="idle")
        sent2 = Sent()
        record_runner_calls(monkeypatch, sent2)
        monkeypatch.setattr(server2, "link", lambda name: SimpleNamespace(connected=True, input_queue=[]) if name == "B" else None)
        t0 = recent_ts(minutes_ago=2)
        _log_flotilla_msg(server2, "m1", "A", "B", kind="info", text="earlier peer", ts=shift(t0, 1))
        server2.log.append({
            "ts": shift(t0, 1),
            "type": "peer_queued",
            "id": "m1",
            "session": bid_b2,
            "from": "A",
            "to": "B",
            "kind": "info",
            "text": "earlier peer",
            "card": None,
            "re": None,
            "requeue": True,
            "replay_order": 0,
        })
        user_item = {"id": "u1", "text": "later user", "ts": shift(t0, 2), "state": "queued", "replay_order": 1}
        assert say_mod.user_precedes_peer(user_item, server2.log.board["peer_queue"]["m1"]) is False, label
        session_row = server2.log.board["sessions"]["B"]
        apply_hold(server2, bid_b2)

        assert asyncio.run(sends.deliver_peers_before_user(server2, "B", session_row, user_item)) is False, label
        assert sent2.calls == [], label
        assert list(server2.log.board["peer_queue"]) == ["m1"], label

        clear_hold(server2, bid_b2)
        assert asyncio.run(sends.deliver_peers_before_user(server2, "B", session_row, user_item)) is True, label
        assert [c["op"] for c in sent2.calls] == ["peer"], label
        assert server2.log.board["peer_queue"] == {}, label


def test_sr5_control_send_queues_and_deliver_message_pauses_on_pending_switches(tmp_path, monkeypatch):
    """SR5: With session in pending_switches and server.busy empty, control.send queues instead of 409 and control.deliver_message pauses."""
    # Case 1: session running=False during recovery while pending_switches is active and server.busy is empty
    server, _, _ = _make_app(tmp_path / "stopped", monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    bid_b, _ = add_session(server, tmp_path, "B", running=False, status="unknown")
    _log_flotilla_msg(server, "m1", "A", "B", kind="ask", text="check", minutes_old=5)
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "handoff"})
    assert server.busy == {}
    sent = Sent()
    record_runner_calls(monkeypatch, sent)

    send_res = asyncio.run(control_mod.send(server, "B", "queued during pending switch"))
    assert send_res == {"id": "u1", "state": "queued"}, send_res
    assert [i["id"] for i in server.log.board["queues"][bid_b] if i["state"] == "queued"] == ["u1"]

    deliv_res = asyncio.run(control_mod.deliver_message(server, "m1"))
    assert deliv_res == {"id": "m1", "delivery": "queued"}, deliv_res
    assert "m1" in server.pending_redeliveries
    assert sent.calls == []

    # Case 2: session running=True and linked while pending_switches is active and server.busy is empty
    server2, _, _ = _make_app(tmp_path / "running", monkeypatch)
    add_session(server2, tmp_path, "A", running=True, status="idle")
    bid_b2, _ = add_session(server2, tmp_path, "B", running=True, status="idle")
    _log_flotilla_msg(server2, "m1", "A", "B", kind="ask", text="check", minutes_old=5)
    server2.log.append({"type": "session_switch", "id": "sw-2", "session": bid_b2, "phase": "starting"})
    assert server2.busy == {}
    sent2 = Sent()
    record_runner_calls(monkeypatch, sent2)
    monkeypatch.setattr(server2, "link", lambda name: SimpleNamespace(connected=True, input_queue=[]) if name == "B" else None)

    send_res2 = asyncio.run(control_mod.send(server2, "B", "queued while starting"))
    assert send_res2 == {"id": "u1", "state": "queued"}, send_res2
    deliv_res2 = asyncio.run(control_mod.deliver_message(server2, "m1"))
    assert deliv_res2 == {"id": "m1", "delivery": "queued"}, deliv_res2
    assert "m1" in server2.pending_redeliveries
    assert sent2.calls == []


def test_sr5_session_alerts_suppresses_stop_and_running_again_during_switch(tmp_path, monkeypatch):
    """SR5: board_alerts.session_alerts suppresses 'stopped' and 'running again' alerts during switch-agent and pending_switches."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    bid_b, sid_b = add_session(server, tmp_path, "B", running=True, status="idle")
    (server.config.home / "graph.json").write_text(json.dumps({"edges": [["A", "B"]]}))

    before_running = {"running": True, "status": "idle", "session_id": sid_b, "cwd": None, "claude_name": None}
    after_stopped = {"running": False, "status": "unknown", "session_id": sid_b, "cwd": None, "claude_name": None}
    before_stopped = {"running": False, "status": "unknown", "session_id": sid_b, "cwd": None, "claude_name": None}
    after_running = {"running": True, "status": "idle", "session_id": sid_b, "cwd": None, "claude_name": None}

    # 1. Suppressed during server.busy["B"] == "switch-agent"
    server.busy["B"] = "switch-agent"
    board_alerts.session_alerts(server, "B", before_running, after_stopped)
    board_alerts.session_alerts(server, "B", before_stopped, after_running)
    assert server.pending_alerts == [], server.pending_alerts
    server.busy.pop("B", None)

    # 2. Suppressed while session is in server.log.pending_switches (even with server.busy empty)
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "stopping"})
    assert bid_b in server.log.pending_switches
    board_alerts.session_alerts(server, "B", before_running, after_stopped)
    board_alerts.session_alerts(server, "B", before_stopped, after_running)
    assert server.pending_alerts == [], server.pending_alerts

    # 3. Normal transitions after switch is done DO emit stopped / running again alerts
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "done"})
    board_alerts.session_alerts(server, "B", before_running, after_stopped)
    assert any("stopped" in a["text"] for a in server.pending_alerts), server.pending_alerts
    server.pending_alerts.clear()
    board_alerts.session_alerts(server, "B", before_stopped, after_running)
    assert any("running again" in a["text"] for a in server.pending_alerts), server.pending_alerts


def test_sr5_deliver_pending_inputs_refuses_peer_when_earlier_user_send_queued(tmp_path, monkeypatch):
    """SR5: deliver_pending_inputs refuses to push a peer ahead of an earlier queued user send when user_precedes_peer is True."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "A", running=True, status="idle")
    bid_b, _ = add_session(server, tmp_path, "B", running=True, status="idle")
    sent = Sent()
    record_runner_calls(monkeypatch, sent)
    monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True, input_queue=[]) if name == "B" else None)
    server.busy["B"] = "switch-agent"

    t0 = recent_ts(minutes_ago=2)
    server.log.append({
        "ts": shift(t0, 1),
        "type": "user_send",
        "id": "u1",
        "to": bid_b,
        "text": "user-first",
    })
    server.log.append({
        "ts": shift(t0, 1.2),
        "type": "user_send_state",
        "id": "u1",
        "state": "sent",
    })
    server.log.append({
        "ts": shift(t0, 1.5),
        "type": "user_send_state",
        "id": "u1",
        "state": "queued",
        "preserve_order": True,
        "replay_order": 0,
    })
    _log_flotilla_msg(server, "m1", "A", "B", kind="info", text="peer-later", ts=shift(t0, 2))
    server.log.append({
        "ts": shift(t0, 2),
        "type": "peer_queued",
        "id": "m1",
        "session": bid_b,
        "from": "A",
        "to": "B",
        "kind": "info",
        "text": "peer-later",
        "card": None,
        "re": None,
        "requeue": True,
        "replay_order": 1,
    })
    user_item = server.log.board["queues"][bid_b][0]
    envelope = server.log.board["peer_queue"]["m1"]
    assert say_mod.user_precedes_peer(user_item, envelope) is True

    session_row = server.log.board["sessions"]["B"]
    asyncio.run(snapshots.deliver_pending_inputs(server, "B", session_row, [{"kind": "peer", "ref": "m1"}]))

    assert sent.ops("peer") == []
    assert [e for e in server.log.events if e.get("type") == "peer_delivered"] == []
    assert list(server.log.board["peer_queue"]) == ["m1"]


def test_sr5_say_queues_across_pending_switches_and_busy_lifecycle_actions(tmp_path, monkeypatch):
    """SR5: say.recipient_state and say.say queue peer messages during pending_switches (busy empty) and refuse non-switch holds without calling push_peer."""
    queue_cases = [
        ("pending_switches_stopped", False, lambda s, bid: s.log.append({"type": "session_switch", "id": "sw-1", "session": bid, "phase": "handoff"})),
        ("pending_switches_running", True, lambda s, bid: s.log.append({"type": "session_switch", "id": "sw-2", "session": bid, "phase": "starting"})),
    ]
    refuse_cases = [
        ("busy_compact", True, "B is busy with a compact", lambda s, _bid: s.busy.__setitem__("B", "compact")),
        ("busy_clear", True, "B is busy with a clear", lambda s, _bid: s.busy.__setitem__("B", "clear")),
        ("busy_restore", True, "B is busy with a restore", lambda s, _bid: s.busy.__setitem__("B", "restore")),
        ("compact_pending", True, "B is busy with a compact", lambda s, _bid: s.compact_pending.add("B")),
        ("busy_clear_stopped", False, "B is not running", lambda s, _bid: s.busy.__setitem__("B", "clear")),
    ]

    for label, running, apply_hold in queue_cases:
        server, _, _ = _make_app(tmp_path / label, monkeypatch)
        add_session(server, tmp_path, "A", running=True, status="idle")
        bid_b, _ = add_session(server, tmp_path, "B", running=running, status="idle" if running else "unknown")
        (server.config.home / "graph.json").write_text(json.dumps({"edges": [["A", "B"]]}))

        async def _no_poll():
            return None

        monkeypatch.setattr(server, "poll", _no_poll)
        sent = Sent()
        record_runner_calls(monkeypatch, sent)
        monkeypatch.setattr(
            server,
            "link",
            lambda name, _running=running: SimpleNamespace(connected=True, input_queue=[]) if (_running and name == "B") else None,
        )

        apply_hold(server, bid_b)
        assert say_mod.recipient_state(server, "B", frozenset()) is None, label

        req = {"from": "A", "to": "B", "kind": "info", "text": f"held-{label}", "card": None, "re": None}
        code, out = asyncio.run(say_mod.say(server, req, frozenset()))
        assert (code, json.loads(out)) == (0, {"id": "m1", "delivery": "queued"}), (label, code, out)
        assert [e["id"] for e in server.log.events if e.get("type") == "peer_queued"] == ["m1"], label
        assert sent.calls == [], (label, sent.calls)

    for label, running, expected_state, apply_hold in refuse_cases:
        server, _, _ = _make_app(tmp_path / label, monkeypatch)
        add_session(server, tmp_path, "A", running=True, status="idle")
        bid_b, _ = add_session(server, tmp_path, "B", running=running, status="idle" if running else "unknown")
        (server.config.home / "graph.json").write_text(json.dumps({"edges": [["A", "B"]]}))

        async def _no_poll():
            return None

        monkeypatch.setattr(server, "poll", _no_poll)
        sent = Sent()
        record_runner_calls(monkeypatch, sent)
        monkeypatch.setattr(
            server,
            "link",
            lambda name, _running=running: SimpleNamespace(connected=True, input_queue=[]) if (_running and name == "B") else None,
        )

        apply_hold(server, bid_b)
        assert say_mod.recipient_state(server, "B", frozenset()) == expected_state, label

        req = {"from": "A", "to": "B", "kind": "info", "text": f"held-{label}", "card": None, "re": None}
        code, out = asyncio.run(say_mod.say(server, req, frozenset()))
        assert (code, out) == (2, f"refused: {expected_state}"), (label, code, out)
        assert [e for e in server.log.events if e.get("type") in ("peer_queued", "message")] == [], label
        assert sent.calls == [], (label, sent.calls)


def test_sr5_auto_continue_defers_during_pending_switches_without_logging_stopped(tmp_path, monkeypatch):
    """SR5: While in pending_switches with busy empty and running=False, auto_continue.held is True and schedule_continue/send_continue skip without logging stopped so continue still fires after recovery."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    bid_b, sid_b = add_session(server, tmp_path, "B", running=False, status="unknown")

    now = time.time()
    iso = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    err_ts = iso(now - 120)
    for event in (
        {"type": "rate_limit", "ts": iso(now - 150), "rate_limit_type": "five_hour", "status": "rejected", "utilization": 1, "resets_at": iso(now - 60), "session": bid_b},
        {"type": "rate_limit", "ts": iso(now - 150), "rate_limit_type": "seven_day", "status": "allowed", "utilization": 0.5, "resets_at": iso(now + 3 * 86400), "session": bid_b},
        {"type": "session_error", "name": "B", "text": "You've hit your 5-hour limit · resets 8:30pm (UTC)", "ts": err_ts},
        {"type": "setting", "key": "auto_continue", "value": True},
        {"type": "setting", "key": "continue_week_left_pct", "value": 20},
        {"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "handoff"},
    ):
        server.log.append(event)

    assert server.busy == {}
    assert bid_b in server.log.pending_switches
    sent = Sent()
    record_runner_calls(monkeypatch, sent)
    monkeypatch.setattr(server, "link", lambda _name: None)

    assert auto_continue.held(server, "B", server.log.board["sessions"]["B"]) is True

    async def _run_schedule():
        auto_continue.schedule_continue(server)
        await asyncio.sleep(0.2)

    asyncio.run(_run_schedule())
    assert [e for e in server.log.events if e.get("type") == "session_auto_continue"] == []
    assert [e for e in server.log.events if e.get("type") == "alert"] == []
    assert sent.calls == []

    # Direct send_continue also skips while held in pending_switches.
    asyncio.run(auto_continue.send_continue(server, "B", bid_b, err_ts))
    assert [e for e in server.log.events if e.get("type") == "session_auto_continue"] == []
    assert [e for e in server.log.events if e.get("type") == "alert"] == []
    assert sent.calls == []

    # Once switch recovery completes and the session is running and linked, auto-continue fires normally.
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "done"})
    server.log.append({
        "type": "session_state",
        "name": "B",
        "running": True,
        "at_shell": False,
        "attached": False,
        "status": "idle",
        "session_id": sid_b,
        "cwd": str(tmp_path / "B"),
    })
    monkeypatch.setattr(server, "link", lambda name: SimpleNamespace(connected=True, busy=False, input_queue=[]) if name == "B" else None)

    assert auto_continue.held(server, "B", server.log.board["sessions"]["B"]) is False
    asyncio.run(_run_schedule())
    decisions = [e for e in server.log.events if e.get("type") == "session_auto_continue"]
    assert len(decisions) == 1 and decisions[0]["outcome"] == "sent", decisions
    assert len([e for e in server.log.events if e.get("type") == "alert"]) == 1
    assert [c["op"] for c in sent.calls] == ["peer"]


def test_sr5_lifecycle_gates_honor_pending_switches_with_busy_empty(tmp_path, monkeypatch):
    """SR5: auto_reload.eligible, snapshots.schedule_compact, control.acting, control.require_quiet, and control.forget honor pending_switches even when server.busy is empty."""
    # Running, stale, idle, compact-eligible session
    server, _, _ = _make_app(tmp_path / "running", monkeypatch)
    bid_b, sid_b = add_session(
        server,
        tmp_path,
        "B",
        running=True,
        status="idle",
        transcript_records=[{"type": "user", "timestamp": "2026-12-08T10:00:01.000Z", "message": {"role": "user", "content": "hi"}}],
    )
    server.log.append({"type": "serve_revision", "commit": "b" * 40, "code_commit": "b" * 40})
    server.log.append({"type": "runner_revision", "session": bid_b, "commit": "a" * 40, "code_commit": "a" * 40})
    server.log.append({"type": "setting", "key": "auto_reload", "value": True})
    server.log.append({"type": "setting", "key": "compact_context_tokens", "value": 1000})

    now_mono = time.monotonic()
    now_epoch = time.time()
    link = SimpleNamespace(
        connected=True,
        busy=False,
        phase="idle",
        idle_since=now_mono - (auto_reload.IDLE_SECONDS + 1),
        reload_work=0,
        reload_work_known=True,
        tasks_known=True,
        ordinary_input=False,
        session_id=sid_b,
        stop_for_compact=True,
        compact_context=2000,
        questions={},
        background_tasks=[],
        running_subagents=[],
        running_delegates=[],
        input_queue=[],
    )
    server.runners[sid_b] = link
    monkeypatch.setattr(server, "link", lambda name: link if name == "B" else None)

    compact_calls = []

    async def _fake_auto_compact(_srv, name, stable_id, candidate):
        compact_calls.append((name, stable_id, candidate))

    monkeypatch.setattr(snapshots, "automatic_compact", _fake_auto_compact)

    # Precondition: session is otherwise eligible for reload, compact, and quiet checks.
    assert auto_reload.eligible(server, "B", server.log.board["sessions"]["B"], now_mono, now_epoch) is True
    assert snapshots.automatic_candidate(server, "B", server.log.board["sessions"]["B"]) == (sid_b, 1000)
    control_mod.require_quiet(server, "B")

    # Enter pending_switches with server.busy empty.
    server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "starting"})
    assert server.busy == {}
    assert bid_b in server.log.pending_switches

    assert auto_reload.eligible(server, "B", server.log.board["sessions"]["B"], now_mono, now_epoch) is False

    async def _run_compact():
        snapshots.schedule_compact(server)
        await asyncio.sleep(0)

    asyncio.run(_run_compact())
    assert "B" not in server.compact_pending
    assert compact_calls == []

    with pytest.raises(control_mod.Refused):
        with control_mod.acting(server, "B", "clear"):
            pass

    with pytest.raises(control_mod.Refused):
        control_mod.require_quiet(server, "B")

    # Stopped session in pending_switches with server.busy empty: control.forget refuses.
    server2, _, _ = _make_app(tmp_path / "stopped", monkeypatch)
    bid_b2, _ = add_session(server2, tmp_path, "B", running=False, status="unknown")
    server2.log.append({"type": "session_switch", "id": "sw-2", "session": bid_b2, "phase": "handoff"})
    assert server2.busy == {}
    assert bid_b2 in server2.log.pending_switches

    with pytest.raises(control_mod.Refused):
        asyncio.run(control_mod.forget(server2, "B"))
    assert "B" in server2.log.board["sessions"]


@pytest.mark.parametrize("hold_kind", ["busy_switch_agent", "pending_switch"])
def test_sr5_delegate_and_subagent_sends_refused_during_switch(tmp_path, monkeypatch, hold_kind):
    """SR5: While busy with switch-agent or in pending_switches, start_delegate, subagent_send (running/finished
    delegate and native Claude subagent), and tool_ops.call_delegate_send refuse with switch-agent and log no events."""
    server, _, _ = _make_app(tmp_path / hold_kind, monkeypatch)
    bid_b, sid_b = add_session(
        server,
        tmp_path,
        "B",
        running=True,
        status="idle",
        driver="claude",
        transcript_records=[{"type": "user", "timestamp": "2026-12-08T10:00:01.000Z", "message": {"role": "user", "content": "hi"}}],
    )
    b_dir = tmp_path / "B"
    b_dir.mkdir(parents=True, exist_ok=True)
    link = SimpleNamespace(
        connected=True,
        busy=False,
        input_queue=[],
        running_delegates=["d1"],
        running_subagents=[],
    )
    server.runners[sid_b] = link
    monkeypatch.setattr(server, "link", lambda name: link if name == "B" else None)

    sent = Sent()
    record_runner_calls(monkeypatch, sent)
    monkeypatch.setattr(control_mod, "runner_call", sent)
    monkeypatch.setattr(tool_ops, "runner_call", sent)

    # Seed: running delegate d1, finished delegate d2 (resumable), and native Claude subagent a1b2c3d4.
    server.log.append({
        "type": "delegate_start",
        "id": "d1",
        "session": bid_b,
        "agent": "antigravity",
        "model": "gemini-2.5-pro",
        "access": "full",
        "cwd": str(b_dir),
        "prompt_head": "running task",
        "started_by": "user",
        "notify_session": False,
        "notify_lifecycle": False,
    })
    server.log.append({
        "type": "delegate_start",
        "id": "d2",
        "session": bid_b,
        "agent": "antigravity",
        "model": "gemini-2.5-pro",
        "access": "full",
        "cwd": str(b_dir),
        "prompt_head": "finished task",
        "started_by": "agent",
        "notify_session": True,
        "notify_lifecycle": False,
    })
    server.log.append({
        "type": "delegate_end",
        "id": "d2",
        "session": bid_b,
        "status": "done",
        "turns": 1,
        "tokens": {},
        "duration": 1.0,
        "files_changed": [],
        "answer_head": "finished answer",
    })
    delegates_mod.save_delegate_meta(
        delegates_mod.delegate_meta_path(server.config.state, bid_b, "d2"),
        {"acp_session_id": "acp-d2", "model": "gemini-2.5-pro", "access": "full", "cwd": str(b_dir)},
    )
    write_subagent(server.config, sid_b, "a1b2c3d4", sub_records(now_ts()), meta={"toolUseId": "toolu_ag1", "agentType": "Explore"})

    assert server.log.board["delegates"]["d1"]["status"] == "running"
    assert server.log.board["delegates"]["d2"]["status"] == "done"

    if hold_kind == "busy_switch_agent":
        server.busy["B"] = "switch-agent"
        assert bid_b not in server.log.pending_switches
    else:
        server.log.append({"type": "session_switch", "id": "sw-1", "session": bid_b, "phase": "starting"})
        assert server.busy == {}
        assert bid_b in server.log.pending_switches

    starts_before = [e for e in server.log.events if e.get("type") == "delegate_start"]
    sends_before = [e for e in server.log.events if e.get("type") in ("delegate_send", "subagent_send")]

    # 1. control.start_delegate refuses and logs no delegate_start.
    with pytest.raises(control_mod.Refused, match="switch-agent"):
        asyncio.run(control_mod.start_delegate(server, "B", prompt="new delegate task", started_by="user"))
    assert [e for e in server.log.events if e.get("type") == "delegate_start"] == starts_before
    assert sent.calls == []

    # 2. control.subagent_send refuses for running delegate (hook path), finished delegate (resume path),
    #    and native Claude subagent, logging no delegate_send or subagent_send events.
    for agent_id, text in (
        ("d1", "mid-turn follow-up"),
        ("d2", "resume follow-up"),
        ("a1b2c3d4", "native subagent follow-up"),
    ):
        with pytest.raises(control_mod.Refused, match="switch-agent"):
            asyncio.run(control_mod.subagent_send(server, "B", agent_id, text))
        assert [e for e in server.log.events if e.get("type") in ("delegate_send", "subagent_send")] == sends_before, agent_id
        assert sent.calls == [], agent_id

    # 3. tool_ops.call_delegate_send returns (2, ...) mentioning switch-agent and logs no delegate_send.
    rc, msg = asyncio.run(tool_ops.call_delegate_send(server, "B", {"id": "d2", "text": "mcp follow-up"}))
    assert rc == 2 and "switch-agent" in msg, (rc, msg)
    assert [e for e in server.log.events if e.get("type") == "delegate_send"] == []
    assert sent.calls == []


# ---- SR6: Requeued sends keep uploaded images


@needs_screen
def test_sr6_queued_uploaded_image_preserved_across_switch_and_deleted_after_consume(switch_board):
    """SR6: A queued user send with an uploaded image retains exact PNG bytes across switch and unlinks upload after delivery."""
    board = switch_board
    name, agy_sid = sdk_new(board, "--driver", "antigravity")

    st, body = post(board, f"/api/sessions/{name}/send", {"text": "busy [hold]"})
    assert st == 200, body
    assert board.wait_session(name, {"status": "busy"})["status"] == "busy"
    assert wait_for(lambda: len(acp_inbox(board, agy_sid)) == 1, 10, 0.05)

    data = png((12, 34, 56), 6)
    path = _upload_png(board, name, data)
    st, q = post(board, f"/api/sessions/{name}/send", {"text": f"see image\n[image: {path}]"})
    assert st == 200, q

    assert wait_for(
        lambda: waiting_behind(board.get_json(f"/api/sessions/{name}/queue"), q["id"]) == [],
        timeout=15,
        interval=0.1,
    )
    assert path.exists(), "upload must stay on disk while queued in input_queue"

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "claude", "interrupt": True}, timeout=120)
    assert st == 200, body
    after = board.wait_session(name, {"driver": "claude", "running": True}, timeout=20)
    new_sid = after["session_id"]

    assert wait_for(lambda: len(inbox(board, new_sid)) >= 2, 15, 0.1), inbox(board, new_sid)
    text_parts, images = parts(inbox(board, new_sid)[1])
    assert "see image" in "".join(text_parts)
    assert images == [("image/png", data)]
    assert wait_for(lambda: not path.exists(), 10, 0.1), f"{path} was not deleted after replacement consumed it"


# ---- SR7: Historical native subagent turn costs preserved


@needs_screen
def test_sr7_historical_claude_subagent_turn_cost_preserved_after_switch(switch_board):
    """SR7: Switching away from Claude preserves subagents, subagents_cost_usd, and translated turn_updates indices."""
    board = switch_board
    name, _ = sdk_new(board, "--driver", "antigravity")
    st, body = post(board, f"/api/sessions/{name}/send", {"text": "initial agy turn"})
    assert st == 200, body
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "claude"}, timeout=120)
    assert st == 200, body
    claude_sid = board.wait_session(name, {"driver": "claude", "running": True})["session_id"]
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    t = now_ts()
    fake_op(board, claude_sid, {"op": "append", "records": agent_session(board, t)})
    write_subagent(board, claude_sid, "ab1", sub_records(t), meta={"toolUseId": "toolu_ag1", "agentType": "x"})

    def has_sub_turn():
        items = board.get_json(f"/api/sessions/{name}/chat?limit=1000")["items"]
        return any(i.get("kind") == "turn" and i.get("subagents") == 1 for i in items)

    assert wait_for(has_sub_turn, timeout=15, interval=0.1)

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=120)
    assert st == 200, body
    board.wait_session(name, {"driver": "antigravity", "running": True})
    st, body = post(board, f"/api/sessions/{name}/send", {"text": "post switch turn"})
    assert st == 200, body
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    page = board.get_json(f"/api/sessions/{name}/chat?limit=1000")
    sub_turns = [
        (page["from"] + pos, item)
        for pos, item in enumerate(page["items"])
        if item.get("kind") == "turn" and "subagents" in item
    ]
    assert len(sub_turns) == 1, page["items"]
    turn_idx, turn = sub_turns[0]
    assert turn["subagents"] == 1, turn
    assert turn["subagents_cost_usd"] == sub_cost(), turn
    assert page["turn_updates"] == [
        {"index": turn_idx, "subagents": 1, "subagents_cost_usd": sub_cost()}
    ], (turn_idx, page["turn_updates"])


# ---- SR8: Driver-filtered stats attribute historical messages to sender/receiver driver at send time


@needs_screen
def test_sr8_stats_driver_filter_does_not_reattribute_historical_messages(switch_board):
    """SR8: Switching a session's driver does not move earlier peer messages into /api/stats?driver=<new>."""
    board = switch_board
    no_default_edges(board)
    a, a_sid = sdk_new(board, "--driver", "claude")
    b, _ = sdk_new(board, "--driver", "claude")
    edge(board, a, b)

    call_tool(board, a_sid, "tell", {"to": b, "text": "sent while claude", "require_ack": True})
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    def msgs_for(driver):
        days = board.get_json(f"/api/stats?driver={driver}")["days"]
        return next(d["messages"] for d in days if d["day"] == today)

    assert wait_for(lambda: msgs_for("claude") == 1, 10, 0.1)
    assert msgs_for("antigravity") == 0

    st, body = post(board, f"/api/sessions/{b}/switch-agent", {"driver": "antigravity"}, timeout=120)
    assert st == 200, body
    board.wait_session(b, {"driver": "antigravity", "running": True})

    assert msgs_for("claude") == 1
    assert msgs_for("antigravity") == 0

    call_tool(board, a_sid, "tell", {"to": b, "text": "sent after switch", "require_ack": True})
    assert wait_for(lambda: msgs_for("antigravity") == 1, 10, 0.1)
    assert msgs_for("claude") == 2


def test_sr8_messages_for_driver_tracks_convert_driver_rename_and_forget():
    """SR8: messages_for_driver resolves sender/receiver driver at sent ts across new, convert, driver, rename, and forget."""
    from flotilla.usage.stats import messages_for_driver

    def ts(sec: int) -> str:
        return f"2026-12-08T10:00:{sec:02d}.000Z"

    events = [
        {"type": "session_new", "ts": ts(1), "id": "id-p", "name": "peer", "kind": "sdk", "driver": "claude"},
        {"type": "session_new", "ts": ts(2), "id": "id-w1", "name": "w1", "kind": "screen", "driver": None},
        {"type": "session_convert", "ts": ts(10), "name": "w1", "from_screen": "flotilla_w1", "to": "sdk"},
        {"type": "session_rename", "ts": ts(20), "old": "w1", "new": "w1_new"},
        {
            "type": "session_driver", "ts": ts(30), "session": "id-w1",
            "from_driver": "claude", "driver": "antigravity", "previous": "c1", "session_id": "a1",
        },
        {"type": "session_forget", "ts": ts(40), "name": "w1_new"},
        {"type": "session_new", "ts": ts(50), "id": "id-w2", "name": "w1_new", "kind": "sdk", "driver": "codex"},
    ]
    items = [
        {"id": "m1", "from": "w1", "to": "w1", "sent": ts(5)},       # screen -> screen
        {"id": "m2", "from": "w1", "to": "peer", "sent": ts(15)},    # claude -> claude
        {"id": "m3", "from": "w1_new", "to": "w1_new", "sent": ts(25)},  # claude -> claude (after rename)
        {"id": "m4", "from": "w1_new", "to": "peer", "sent": ts(35)},    # antigravity -> claude
        {"id": "m5", "from": "w1_new", "to": "w1_new", "sent": ts(55)},  # codex -> codex (after forget + new)
    ]

    assert [m["id"] for m in messages_for_driver(items, events, "screen")] == ["m1"]
    assert [m["id"] for m in messages_for_driver(items, events, "claude")] == ["m2", "m3", "m4"]
    assert [m["id"] for m in messages_for_driver(items, events, "antigravity")] == ["m4"]
    assert [m["id"] for m in messages_for_driver(items, events, "codex")] == ["m5"]


# ---- SR9: Unsupported target effort refused upfront & hidden in dialog


@needs_screen
def test_sr9_switch_with_effort_for_unsupported_driver_refused_before_stop(switch_board):
    """SR9: POST switch-agent with effort for a driver lacking set_effort refuses 409 before stopping source runner."""
    board = switch_board
    name, sid = sdk_new(board, "--driver", "claude")
    pid = board.runner_pid(name)
    assert pid is not None

    status, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity", "effort": "high"})
    assert status == 409, body
    assert "effort" in body["detail"].lower(), body

    row = board.board()["sessions"][name]
    assert (row["running"], row["driver"], row["session_id"]) == (True, "claude", sid), row
    assert board.runner_pid(name) == pid
    assert starts(board, sid) == ["new"]
    assert events_of(board, "session_driver") == []
    assert events_of(board, "session_switch") == []


@needs_screen
def test_sr9_board_exposes_driver_capabilities(switch_board):
    """SR9: GET /api/board includes driver_capabilities for every registered driver."""
    board_data = switch_board.board()
    assert board_data.get("driver_capabilities") == {
        name: cls.capabilities() for name, cls in DRIVER_CLASSES.items()
    }


@needs_node
def test_sr9_frontend_switch_dialog_effort_uses_driver_capabilities_and_mock():
    """SR9: mock.ts exposes driver_capabilities, and SwitchAgentDialog shows Effort for codex even with no codex session and hides/omits it for antigravity."""
    script = r"""
const mockPath = path.join(FRONTEND, "dev", "mock.ts");
const actionsPath = path.join(FRONTEND, "src", "entities", "sessions", "SessionActions.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const modelPath = path.join(FRONTEND, "src", "entities", "sessions", "model.ts");

// 1. Check dev/mock.ts GET /api/board includes driver_capabilities
const { mockApi } = loadModule(mockPath);
let middleware = null;
mockApi().configureServer({ middlewares: { use: (fn) => { middleware = fn; } } });
const mockBoard = await new Promise((resolve, reject) => {
  const res = {
    statusCode: 0,
    headers: {},
    setHeader(k, v) { this.headers[k] = v; },
    end(payload) { resolve(JSON.parse(String(payload))); },
  };
  middleware({ method: "GET", url: "/api/board", headers: {} }, res, () => reject(new Error("unhandled")));
});

// 2. Render SessionActions with NO codex session on board, only driver_capabilities
const realModel = loadModule(modelPath);
const modelOverride = {
  ...realModel,
  switchAgent: async (name, payload) => {
    captured.switchCalls.push({ name, payload });
    return { ok: true };
  },
};
mockBoardData = {
  harness_sha: "abc",
  sessions: {},
  driver_models: {},
  driver_capabilities: {
    claude: { set_effort: true },
    codex: { set_effort: true },
    antigravity: { set_effort: false },
  },
};
const overrides = {
  [modelPath]: modelOverride,
  [boardPath]: {
    useBoard: () => ({ board: { data: mockBoardData }, renameLocal: () => {} }),
  },
};
const { SessionActions } = loadModule(actionsPath, overrides);
const session = {
  name: "w1", id: "id-w1", driver: "claude", role: "worker", screen: "flotilla_w1", dir: "/work/w1",
  started: "2026-12-08T10:00:00Z", running: true, status: "idle", session_id: "s1",
  capabilities: { set_effort: true, snapshots: true, interrupt: true, compact_clear: true },
  harness: { state: "current", behind: 0, since: null, loaded: null },
  usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
  attention: [], activity: null, flags: [], claude_name: null, model: "opus", effort: "medium",
  workspaces: [], notes: [], context: null, summary: "", compactions: 0,
};

function renderActions() {
  resetHooks();
  resetCaptured();
  return ReactDOMServer.renderToStaticMarkup(
    realReact.createElement(SessionActions, { session, menu: true, refresh: async () => {} })
  );
}

renderActions();
const menu = captured.menus[0];
if (!menu || typeof menu.onClick !== "function") throw new Error("missing ActionsMenu Dropdown");
menu.onClick({ key: "switch-agent" });

// Initial dialog render -> select codex
renderActions();
const driverSelect = captured.selects.find((s) => (s.options || []).some((o) => o.value === "codex"));
if (!driverSelect) throw new Error("missing target driver select");
driverSelect.onChange("codex");

const codexHtml = renderActions();
const effortSelect = captured.selects.find((s) => (s.options || []).some((o) => o.value === "high"));
if (effortSelect) effortSelect.onChange("high");
renderActions();
await captured.modals[0].onOk();

// Switch target to antigravity -> effort must hide and not be submitted
const driverSelect2 = captured.selects.find((s) => (s.options || []).some((o) => o.value === "antigravity"));
driverSelect2.onChange("antigravity");
const agyHtml = renderActions();
await captured.modals[0].onOk();

mockSwitchPending = true;
const progressHtml = ["stopping", "handoff", "starting", "resuming"].map((phase) => {
  mockBoardData.sessions.w1 = {
    ...session,
    switch_progress: {
      phase, started: session.started, reason: phase === "resuming" ? "Opening turn rejected" : null,
    },
  };
  return renderActions();
});

console.log(JSON.stringify({
  mockCaps: mockBoard.driver_capabilities || null,
  codexHasEffort: codexHtml.includes("Effort"),
  agyHasEffort: agyHtml.includes("Effort"),
  switchCalls: captured.switchCalls,
  progressHtml,
}));
"""
    # Wrap in async IIFE because of top-level await in script
    wrapped = f"(async () => {{\n{script}\n}})().catch((e) => {{ console.error(e); process.exit(1); }});"
    got = _run_frontend_node(wrapped, {})
    assert got["mockCaps"] is not None, got
    assert got["mockCaps"].get("codex", {}).get("set_effort") is True, got
    assert got["mockCaps"].get("antigravity", {}).get("set_effort") is False, got
    assert got["codexHasEffort"] is True, got
    assert got["agyHasEffort"] is False, got
    for markup, label in zip(
        got["progressHtml"],
        ("Stopping the current agent", "Preparing the handoff", "Starting the new agent", "Resuming the previous agent"),
        strict=True,
    ):
        assert label in markup and "42 s" in markup
    assert "Opening turn rejected" in got["progressHtml"][-1]
    assert got["switchCalls"] == [
        {"name": "w1", "payload": {"driver": "codex", "from_driver": "claude", "effort": "high"}},
        {"name": "w1", "payload": {"driver": "antigravity", "from_driver": "claude"}},
    ], got


# ---- SR10: Snapshot list identifies snapshot driver for switched sessions & disables Restore


@needs_screen
def test_sr10_snapshots_list_driver_after_switch_and_preserves_unswitched_contract(switch_board):
    """SR10: Unswitched sessions keep exact snapshot keys; after switching, snapshots include 'driver' (even without meta.driver)."""
    board = switch_board
    name, sid, before = session_with_history(board, "claude")

    st, body = post(board, f"/api/sessions/{name}/clear", {}, timeout=120)
    assert st == 200 and body["snapshot"] == "v1", (st, body)
    unswitched = board.get_json(f"/api/sessions/{name}/snapshots")
    assert len(unswitched) == 1
    assert set(unswitched[0]) == {*LIST_KEYS, "bytes", "handoff", "handoff_reason"}, unswitched[0]
    assert "driver" not in unswitched[0]

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=120)
    assert st == 200, body
    board.wait_session(name, {"driver": "antigravity", "running": True})

    switched = board.get_json(f"/api/sessions/{name}/snapshots")
    assert len(switched) >= 2, switched
    assert all("driver" in item for item in switched), switched
    by_ver = {item["version"]: item for item in switched}
    assert by_ver["v1"]["driver"] == "claude", by_ver

    # Simulate a legacy v1 snapshot whose meta.json lacked a "driver" key.
    [v1_dir] = (board.state / "snapshots" / before["id"]).glob("v1-*")
    meta_path = v1_dir / "meta.json"
    meta_obj = json.loads(meta_path.read_text())
    meta_obj.pop("driver", None)
    meta_path.write_text(json.dumps(meta_obj))

    legacy_resolved = board.get_json(f"/api/sessions/{name}/snapshots")
    assert {i["version"]: i.get("driver") for i in legacy_resolved}["v1"] == "claude", legacy_resolved


@needs_node
def test_sr10_overview_tab_disables_restore_for_other_driver_snapshot():
    """SR10: OverviewTab disables Restore (showing 'Requires <Driver>') when row.driver !== session.driver."""
    script = r"""
const overviewPath = path.join(FRONTEND, "src", "entities", "sessions", "OverviewTab.tsx");
const snapshots = [
  {
    version: "v1", ts: "2026-12-08T10:00:00Z", session_id: "s1", model: "opus", effort: "high",
    context_pct: 12, cost_usd: 0.1, claude_version: "2.1.400", flotilla_commit: "abc1234",
    reason: "switch", restored_from: null, files: 1, bytes: 100, handoff: false, handoff_reason: null,
    driver: "claude",
  },
  {
    version: "v2", ts: "2026-12-08T10:05:00Z", session_id: "s2", model: "gemini-2.5-flash", effort: null,
    context_pct: 5, cost_usd: 0.02, claude_version: null, flotilla_commit: "abc1234",
    reason: "clear", restored_from: null, files: 1, bytes: 80, handoff: false, handoff_reason: null,
    driver: "antigravity",
  },
];
const resourcePath = path.join(path.dirname(overviewPath), "useSessionResource.ts");
const { OverviewTab } = loadModule(overviewPath, {
  [resourcePath]: {
    ...loadModule(resourcePath),
    useSessionResource: () => ({
      resource: { data: snapshots, loading: false, error: null },
      polling: { refresh: async () => {}, settled: async () => {} },
    }),
  },
  [path.join(FRONTEND, "src/entities/graph/SpeaksWith.tsx")]: { SpeaksWith: () => null },
  [path.join(path.dirname(overviewPath), "board.tsx")]: { useBoard: () => ({ board: { data: mockBoardData }, workspaces: { data: [] } }) },
});
const session = {
  name: "w1", id: "id-w1", driver: "antigravity", role: "worker", screen: "flotilla_w1", dir: "/work/w1",
  started: "2026-12-08T10:00:00Z", running: true, status: "idle", session_id: "s2",
  capabilities: { snapshots: true },
  harness: { state: "current", behind: 0, since: null, loaded: null },
  usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
  attention: [], activity: null, flags: [], claude_name: null, model: "gemini-2.5-flash", effort: null,
  workspaces: [], notes: [], context: null, summary: "", compactions: 0,
};
resetHooks();
resetCaptured();
const html = ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(OverviewTab, { session, refresh: async () => {} })
);
const btnV1 = captured.buttons.find((b) => b["aria-label"] === "Restore w1 to v1");
const btnV2 = captured.buttons.find((b) => b["aria-label"] === "Restore w1 to v2");
console.log(JSON.stringify({
  html,
  v1BtnDisabled: btnV1 ? !!btnV1.disabled : null,
  v2BtnDisabled: btnV2 ? !!btnV2.disabled : null,
}));
"""
    got = _run_frontend_node(script, {})
    html = got["html"]
    assert "Requires Claude" in html, html
    assert got["v1BtnDisabled"] in (None, True), got
    assert got["v2BtnDisabled"] is False, got


# ---- SR11: Stale-page switch-agent refusal (from_driver)


@needs_screen
def test_sr11_switch_agent_refuses_stale_from_driver(switch_board):
    """SR11: Stale from_driver refuses with 409 before stopping or logging, while omitting from_driver preserves existing behavior."""
    board = switch_board
    name, _, before = session_with_history(board, "claude")

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=120)
    assert st == 200, body
    switched = board.wait_session(name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    agy_sid = switched["session_id"]

    pid = board.runner_pid(name)
    assert pid is not None
    starts_before = DRIVERS["antigravity"].starts(board, agy_sid)
    received_before = len(DRIVERS["antigravity"].received(board, agy_sid))
    driver_events_before = events_of(board, "session_driver")
    switch_events_before = events_of(board, "session_switch")

    for target_driver in ("codex", "antigravity"):
        st, body = post(
            board,
            f"/api/sessions/{name}/switch-agent",
            {"driver": target_driver, "from_driver": "claude"},
        )
        assert st == 409, (target_driver, body)
        assert body == {"detail": "this session's agent changed; reload the page"}, (target_driver, body)

    row = board.board()["sessions"][name]
    assert (row["running"], row["driver"], row["session_id"], row["status"]) == (
        True, "antigravity", agy_sid, "idle",
    ), row
    assert board.runner_pid(name) == pid
    assert DRIVERS["antigravity"].starts(board, agy_sid) == starts_before
    assert len(DRIVERS["antigravity"].received(board, agy_sid)) == received_before
    assert events_of(board, "session_driver") == driver_events_before
    assert events_of(board, "session_switch") == switch_events_before

    # Omitting from_driver preserves existing same-driver refusal and normal switch behavior.
    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"})
    assert st == 409, body
    assert body == {"detail": f"{name} already uses antigravity"}, body

    st, body = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "codex"}, timeout=120)
    assert st == 200, body
    codex_row = board.wait_session(name, {"driver": "codex", "running": True, "status": "idle"}, timeout=20)
    assert codex_row["id"] == before["id"]
    assert codex_row["session_id"] != agy_sid


@needs_node
def test_sr11_switch_dialog_sends_from_driver():
    """SR11: SwitchAgentDialog captures the session driver when opened and sends from_driver in switchAgent."""
    script = r"""
const actionsPath = path.join(FRONTEND, "src", "entities", "sessions", "SessionActions.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const modelPath = path.join(FRONTEND, "src", "entities", "sessions", "model.ts");

const realModel = loadModule(modelPath);
const modelOverride = {
  ...realModel,
  switchAgent: async (name, payload) => {
    captured.switchCalls.push({ name, payload });
    return { ok: true };
  },
};
mockBoardData = {
  harness_sha: "abc",
  sessions: {},
  driver_models: {},
  driver_capabilities: {
    claude: { set_effort: true },
    codex: { set_effort: true },
    antigravity: { set_effort: false },
  },
};
const overrides = {
  [modelPath]: modelOverride,
  [boardPath]: {
    useBoard: () => ({ board: { data: mockBoardData }, renameLocal: () => {} }),
  },
};
const { SessionActions } = loadModule(actionsPath, overrides);

const baseSession = {
  name: "w1", id: "id-w1", role: "worker", screen: "flotilla_w1", dir: "/work/w1",
  started: "2026-12-08T10:00:00Z", running: true, status: "idle", session_id: "s1",
  capabilities: { set_effort: true, snapshots: true, interrupt: true, compact_clear: true },
  harness: { state: "current", behind: 0, since: null, loaded: null },
  usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
  attention: [], activity: null, flags: [], claude_name: null, model: "opus", effort: "medium",
  workspaces: [], notes: [], context: null, summary: "", compactions: 0,
};

function renderActions(session) {
  resetHooks();
  resetCaptured();
  return ReactDOMServer.renderToStaticMarkup(
    realReact.createElement(SessionActions, { session, menu: true, refresh: async () => {} })
  );
}

for (const initialDriver of ["claude", "antigravity"]) {
  clearHooks();
  const session = { ...baseSession, driver: initialDriver };
  renderActions(session);
  const menu = captured.menus[0];
  if (!menu || typeof menu.onClick !== "function") throw new Error("missing ActionsMenu Dropdown");
  menu.onClick({ key: "switch-agent" });

  renderActions(session);
  const driverSelect = captured.selects.find((s) => (s.options || []).some((o) => o.value === "codex"));
  if (!driverSelect) throw new Error("missing target driver select");
  driverSelect.onChange("codex");
  renderActions(session);
  await captured.modals[0].onOk();
}

// Simulate a background board poll updating session.driver while SwitchAgentDialog is already open.
clearHooks();
const openedSession = { ...baseSession, driver: "claude" };
renderActions(openedSession);
const openMenu = captured.menus[0];
if (!openMenu || typeof openMenu.onClick !== "function") throw new Error("missing ActionsMenu Dropdown");
openMenu.onClick({ key: "switch-agent" });

renderActions(openedSession);
const agySelect = captured.selects.find((s) => (s.options || []).some((o) => o.value === "antigravity"));
if (!agySelect) throw new Error("missing antigravity target driver select");
agySelect.onChange("antigravity");

const polledSession = { ...baseSession, driver: "codex" };
renderActions(polledSession);
const pollModal = captured.modals[0];
if (!pollModal) throw new Error("missing SwitchAgentDialog Modal after poll");
const pollOkDisabled = pollModal.okButtonProps ? !!pollModal.okButtonProps.disabled : null;
await pollModal.onOk();

console.log(JSON.stringify({ switchCalls: captured.switchCalls, pollOkDisabled }));
"""
    wrapped = f"(async () => {{\n{script}\n}})().catch((e) => {{ console.error(e); process.exit(1); }});"
    got = _run_frontend_node(wrapped, {})
    calls = got["switchCalls"]
    assert len(calls) == 3, calls
    assert calls[0]["name"] == "w1" and calls[0]["payload"]["driver"] == "codex", calls[0]
    assert calls[0]["payload"].get("from_driver") == "claude", calls[0]
    assert calls[1]["name"] == "w1" and calls[1]["payload"]["driver"] == "codex", calls[1]
    assert calls[1]["payload"].get("from_driver") == "antigravity", calls[1]
    assert got["pollOkDisabled"] is False, got
    assert calls[2] == {"name": "w1", "payload": {"driver": "antigravity", "from_driver": "claude"}}, calls[2]
