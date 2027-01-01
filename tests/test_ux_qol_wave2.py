"""Tests for specs/ux-qol-wave2.md (D1-D13): Other tab performance caching & memoization,
session estimated weekly-limit share, safe Chat linked local images, running subagent cancel
warnings across session controls, and New Sessions QoL (remote Git repo resolution & default effort).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from board_fixtures import assistant, at, text, usage
from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import flotilla_message, minutes_ago, seed_events, stamp
from node_runner import run_node_eval

from flotilla import R, cli
from flotilla.infra import artifacts
from flotilla.lifecycle import worktrees
from flotilla.api import messages as messages_api
from flotilla.infra.artifacts import IMAGE_MEDIA_TYPES, MAX_IMAGE_BYTES, ArtifactError
from flotilla.log import EventLog, fold, format_ts
from flotilla.coordination.messages import OVERDUE_SECONDS, epoch
from flotilla.server import Config, default_efforts
from flotilla.usage.usage import UsageCounter
from flotilla.usage.usage_left import WEEKLY_WINDOW_SECONDS, session_weekly_shares, weekly_window_for
from flotilla.lifecycle.worktrees import (
    WorktreeError,
    canonical_remote,
    find_local_checkout,
    is_remote_repo_spec,
    parse_remote_repo,
    resolve_repo,
)

FRONTEND = REPO / "frontend"
SRC = FRONTEND / "src"


def _find_node_cwd() -> Path | None:
    """Locate a frontend directory whose node_modules provides typescript and react."""
    if (FRONTEND / "node_modules" / "typescript").exists():
        return FRONTEND
    for raw in os.environ.get("NODE_PATH", "").split(os.pathsep):
        if not raw:
            continue
        p = Path(raw)
        if (p / "typescript").exists():
            return p.parent
    return None


NODE_CWD = _find_node_cwd()
HAS_NODE_TS = shutil.which("node") is not None and NODE_CWD is not None
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

NODE_LOADER = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const React = require("react");
const ReactDOMServer = require("react-dom/server");

function resolveLocal(fromDir, spec) {
  const base = path.resolve(fromDir, spec);
  const candidates = [
    base,
    base + ".ts",
    base + ".tsx",
    base + ".js",
    path.join(base, "index.ts"),
    path.join(base, "index.tsx"),
    path.join(base, "index.js"),
  ];
  for (const c of candidates) {
    if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
  }
  return null;
}

function makeAntdStub(overrides = {}) {
  const passthrough = (tag) => (props) =>
    React.createElement(tag, { className: props?.className, "aria-label": props?.["aria-label"] }, props?.children);
  const Tag = ({ children, color, className, style }) =>
    React.createElement("span", { className: ["ant-tag", className].filter(Boolean).join(" "), "data-color": color, style }, children);
  const Button = ({ children, onClick, className, title, "aria-label": ariaLabel, icon }) =>
    React.createElement("button", { type: "button", onClick, className, title, "aria-label": ariaLabel }, icon, children);
  const Tooltip = ({ title, children }) =>
    React.createElement(
      "span",
      { className: "ant-tooltip-wrap", "data-has-tooltip": "1" },
      React.createElement("span", { "data-tooltip-title": "1" }, title),
      children,
    );
  const Table = (props) =>
    React.createElement("div", {
      className: "ant-table",
      "data-pagination": JSON.stringify(props.pagination),
      "data-row-count": String((props.dataSource || []).length),
    });
  const Slider = (props) =>
    React.createElement("div", {
      className: "ant-slider",
      "data-mark-keys": JSON.stringify(Object.keys(props.marks || {}).map(Number)),
    });
  const base = {
    Tag,
    Button,
    Tooltip,
    Table,
    Slider,
    Flex: passthrough("div"),
    Space: passthrough("div"),
    Card: ({ title, extra, children }) => React.createElement("div", { className: "ant-card" }, title, extra, children),
    Typography: Object.assign(passthrough("span"), {
      Text: ({ children, className }) => React.createElement("span", { className }, children),
      Paragraph: passthrough("p"),
      Title: passthrough("h4"),
      Link: ({ children, href }) => React.createElement("a", { href }, children),
    }),
    Progress: ({ percent }) => React.createElement("span", { "data-percent": String(percent) }),
    Empty: ({ description }) => React.createElement("div", { className: "ant-empty" }, description),
    Alert: ({ message, description }) => React.createElement("div", { className: "ant-alert" }, message, description),
    Spin: () => React.createElement("span", { className: "ant-spin" }),
    Modal: ({ open, children, title }) => (open ? React.createElement("div", { className: "ant-modal" }, title, children) : null),
    Input: Object.assign(
      ({ value, placeholder, "aria-label": ariaLabel }) => React.createElement("input", { value: value || "", placeholder, "aria-label": ariaLabel, readOnly: true }),
      { TextArea: ({ value }) => React.createElement("textarea", { value: value || "", readOnly: true }) },
    ),
    Select: ({ placeholder, value, options }) =>
      React.createElement("select", { "data-placeholder": placeholder, "data-value": value || "", "data-options": JSON.stringify(options || []) }),
    Checkbox: ({ children }) => React.createElement("label", null, children),
    Descriptions: Object.assign(passthrough("div"), { Item: passthrough("div") }),
    Segmented: passthrough("div"),
    Switch: passthrough("span"),
    theme: { useToken: () => ({ token: { colorBorder: "#ccc", colorTextSecondary: "#666", colorBgContainer: "#fff", colorPrimary: "#1677ff" } }) },
    ...overrides,
  };
  return new Proxy(base, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return passthrough("span");
    },
  });
}

function makeIconStub() {
  return new Proxy({}, {
    get(_target, prop) {
      if (prop === "__esModule") return true;
      return (props) => React.createElement("span", { "data-icon": String(prop), className: props?.className });
    },
  });
}

function createTsSandbox({ mocks = {}, antdOverrides = {}, globals = {}, reactOverride = null } = {}) {
  const cache = new Map();
  const antdStub = makeAntdStub(antdOverrides);
  const iconStub = makeIconStub();
  const reactMod = reactOverride || React;
  const jsxRuntime = reactOverride
    ? { jsx: reactOverride.jsx, jsxs: reactOverride.jsxs || reactOverride.jsx, Fragment: reactOverride.Fragment }
    : require("react/jsx-runtime");

  function loadTs(filePath) {
    const abs = path.resolve(filePath);
    if (cache.has(abs)) return cache.get(abs).exports;
    const src = fs.readFileSync(abs, "utf8");
    const { outputText } = ts.transpileModule(src, {
      fileName: abs,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.ReactJSX,
        target: ts.ScriptTarget.ES2022,
        esModuleInterop: true,
      },
    });
    const mod = { exports: {} };
    cache.set(abs, mod);
    const dir = path.dirname(abs);
    const localReq = (id) => {
      if (Object.prototype.hasOwnProperty.call(mocks, id)) return mocks[id];
      if (id === "react") return reactMod;
      if (id === "react/jsx-runtime") return jsxRuntime;
      if (id === "react-dom/server") return ReactDOMServer;
      if (id === "antd") return antdStub;
      if (id === "@ant-design/icons") return iconStub;
      if (id.startsWith(".")) {
        const resolved = resolveLocal(dir, id);
        if (resolved) {
          if (Object.prototype.hasOwnProperty.call(mocks, resolved)) return mocks[resolved];
          if (resolved.endsWith(".css")) return {};
          return loadTs(resolved);
        }
      }
      if (id.endsWith("/api/http") || id === "../../api/http") {
        return { getJSON: async () => ({}), postJSON: async () => ({}), putJSON: async () => ({}) };
      }
      if (id === "#board-ui") {
        const pkBase = {
          __esModule: true,
          useNow: () => 0,
          useConfirmAction: () => ({ run: async (opts) => opts }),
          useAction: () => ({ run: async () => undefined, busy: () => false }),
          useTableProps: () => ({ size: "small" }),
          usePolling: () => ({}),
          usePopupsOpen: () => false,
          useResource: () => ({ data: undefined, loading: false, error: null, load: async () => undefined, reset: () => {} }),
          useTableQuery: () => ({ query: {}, set: () => {}, clear: () => {} }),
          formatTimestamp: (ts) => String(ts ?? ""),
          orEmpty: (v) => v ?? "—",
          EmptyValue: () => React.createElement("span", null, "—"),
          LiveStatus: (p) => React.createElement("span", { "data-live-status": p?.what || "" }),
          PageHeading: ({ children, actions }) => React.createElement("div", null, children, actions),
          ResourceStatus: () => null,
          TableEmpty: () => React.createElement("div", null, "empty"),
          TableSection: ({ title, children, extra, status, footer }) =>
            React.createElement("section", null, title, extra, status, children, footer),
          FilterBar: ({ children }) => React.createElement("div", null, children),
          FilterField: ({ children }) => React.createElement("div", null, children),
          keepEqual: (prev, next) => (JSON.stringify(prev) === JSON.stringify(next) ? prev : next),
        };
        return new Proxy(pkBase, {
          get(target, prop) {
            if (prop in target) return target[prop];
            if (typeof prop === "string" && /^[A-Z]/.test(prop)) {
              return (p) => React.createElement("span", { className: p?.className }, p?.children);
            }
            return undefined;
          },
        });
      }
      return require(id);
    };
    const defaultWindow = {
      matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
      addEventListener() {},
      removeEventListener() {},
      location: { pathname: "/", search: "", hash: "", origin: "http://localhost" },
      localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    };
    const ctx = Object.assign(
      {
        exports: mod.exports,
        module: mod,
        require: localReq,
        React: reactMod,
        window: defaultWindow,
        localStorage: defaultWindow.localStorage,
        console,
        Date,
        Math,
        Intl,
        Set,
        Map,
        WeakMap,
        WeakSet,
        Array,
        Object,
        JSON,
        Number,
        String,
        Boolean,
        RegExp,
        Error,
        TypeError,
        RangeError,
        Symbol,
        Proxy,
        Promise,
        URL,
        URLSearchParams,
        AbortController,
        AbortSignal,
        Event,
        EventTarget,
        encodeURIComponent,
        decodeURIComponent,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        structuredClone,
      },
      globals,
    );
    ctx.globalThis = ctx;
    vm.runInNewContext(outputText, ctx, { filename: abs });
    return mod.exports;
  }

  return { loadTs, clearCache: () => cache.clear() };
}
"""


def _run_node(body: str, args: dict | None = None, *, tz: str | None = "UTC"):
    assert NODE_CWD is not None
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const SRC = {json.dumps(str(SRC))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + NODE_LOADER
        + "\n"
        + body
    )
    proc = run_node_eval(script, NODE_CWD, tz=tz)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _session_event(
    name: str,
    directory: Path | str | None,
    *,
    sid: str | None = None,
    stable_id: str | None = None,
    driver: str = "claude",
    agent: str | None = None,
    kind: str = "sdk",
    ts: str | None = None,
) -> dict:
    return {
        "ts": ts or minutes_ago(30),
        "type": "session_new",
        "name": name,
        "id": stable_id or f"id-{name}",
        "agent": agent or ("claude" if driver == "claude" else driver),
        "driver": driver,
        "kind": kind,
        "screen": f"flotilla_{name}",
        "dir": str(directory) if directory is not None else None,
        "session_id": sid,
        "role": "worker",
    }


def _session_state_event(
    name: str,
    *,
    running: bool,
    status: str | None,
    session_id: str | None = None,
    cwd: Path | str | None = None,
    ts: str | None = None,
) -> dict:
    return {
        "ts": ts or minutes_ago(5),
        "type": "session_state",
        "name": name,
        "running": running,
        "status": status,
        "session_id": session_id,
        "cwd": str(cwd) if cwd is not None else None,
    }


def _fake_runner_link(
    server,
    session_id: str,
    *,
    busy: bool = False,
    running_subagents: list[str] | None = None,
    add_dirs: list[str] | None = None,
):
    from flotilla.sdk import RunnerLink, ThinkingHead

    link = object.__new__(RunnerLink)
    link.server = server
    link.session_id = session_id
    link.runner_pid = None
    link.add_dirs = list(add_dirs or [])
    link.active = True
    link.connected = True
    link.busy = busy
    link.had_turn_error = False
    link.idle_since = None
    link.ordinary_input = False
    link.stop_for_compact = False
    link.hibernate_safe = False
    link.compact_context = None
    link.phase = "busy" if busy else "idle"
    link.phase_detail = None
    link.phase_since = None
    link._thinking = ThinkingHead()
    link.context = None
    link.questions = {}
    link.tool_outputs = {}
    link.live_blocks = {}
    link.background_tasks = []
    link.running_subagents = list(running_subagents or [])
    link.running_delegates = []
    link.delegate_drivers = ("antigravity",)
    link.reload_work = 0
    link.reload_work_known = False
    link.tasks_known = False
    link.movable_tools = []
    link.input_queue = []
    link.auto_sent = None
    link.auto_push = None
    link.native_spawn_supported = False
    link.native_spawn_sent = None
    link.native_spawn_push = None
    link.guardrails_sent = None
    link.guardrails_push = None
    link._subscribed_guardrails = None
    return link


def _rate_limit_event(
    limit_type: str,
    utilization: float,
    resets_at: str | None,
    *,
    ts: str | None = None,
    status: str = "allowed",
    session: str | None = None,
) -> dict:
    return {
        "ts": ts or minutes_ago(1),
        "type": "rate_limit",
        "rate_limit_type": limit_type,
        "utilization": utilization,
        "status": status,
        "resets_at": resets_at,
        "session": session,
    }


def _write_claude_transcript(claude_home: Path, sid: str, records: list[dict]) -> Path:
    path = claude_home / "projects" / "x" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _write_subagent_transcript(claude_home: Path, sid: str, aid: str, records: list[dict]) -> Path:
    sub_dir = claude_home / "projects" / "x" / sid / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    path = sub_dir / f"agent-{aid}.jsonl"
    path.write_text(
        "".join(json.dumps({**r, "isSidechain": True, "agentId": aid}) + "\n" for r in records),
        encoding="utf-8",
    )
    return path


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path, *, origin: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(
        path,
        "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "commit", "-qm", "init",
    )
    if origin is not None:
        _git(path, "remote", "add", "origin", origin)
    return path


def _init_bare_repo(bare_path: Path, scratch: Path) -> Path:
    bare_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare_path)], check=True)
    src = _init_git_repo(scratch)
    _git(src, "push", "-q", str(bare_path), "main")
    return bare_path


def _make_counter(entries: list[tuple[str, str, str, int]]) -> UsageCounter:
    """Build a UsageCounter from (msg_id, ts, model, input_tokens) tuples."""
    c = UsageCounter()
    for msg_id, ts, model, inp in entries:
        c.add(assistant(ts, msg_id, [text("ok")], usage(inp, 0, 0, 0), model=model))
    return c


# =============================================================================
# D1: items_at() live caching
# =============================================================================


def test_d1_items_at_caches_across_endpoints_and_invalidates(inproc, monkeypatch):
    """D1: items_at() caches board_items across messages/graph/stats and invalidates on log append, graph.json change, or overdue crossing."""
    now_dt = datetime.now(UTC)
    t_open = stamp(now_dt - timedelta(seconds=60))
    t_ans = stamp(now_dt - timedelta(seconds=120))
    t_ack = stamp(now_dt - timedelta(seconds=110))
    seed_events(
        inproc,
        [
            _session_event("alpha", inproc.home, ts=stamp(now_dt - timedelta(minutes=10))),
            _session_event("beta", inproc.home, ts=stamp(now_dt - timedelta(minutes=10))),
            flotilla_message(t_ans, "m1", "alpha", "beta", "info", "done"),
            flotilla_message(t_ack, "m2", "beta", "alpha", "ack", "", re="m1"),
            flotilla_message(t_open, "m3", "alpha", "beta", "ask", "still open"),
        ],
    )
    graph_path = inproc.home / "graph.json"
    graph_path.write_text(json.dumps({"edges": [["alpha", "beta"]]}), encoding="utf-8")
    inproc.start_server()

    orig_board_items = messages_api.board_items
    calls = 0

    def spy_board_items(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_board_items(*args, **kwargs)

    monkeypatch.setattr(messages_api, "board_items", spy_board_items)

    first_items, _, first_edges = messages_api.items_at()
    second_items, _, second_edges = messages_api.items_at()
    assert calls == 1, f"expected 1 board_items call on cached items_at(), got {calls}"
    assert first_items == second_items
    assert first_edges == second_edges

    # GET /api/messages, /api/graph, and /api/stats reuse the same cached items_at().
    msgs = inproc.get_json("/api/messages")
    g = inproc.get_json("/api/graph")
    st_body = inproc.get_json("/api/stats")
    assert calls == 1, f"expected endpoints to reuse items_at() cache, got {calls} calls"
    assert {m["id"]: m["state"] for m in msgs if m.get("via") == "flotilla"} == {
        "m1": "answered",
        "m2": "closed",
        "m3": "open",
    }
    assert any(e["from"] == "alpha" and e["to"] == "beta" for e in g["edges"])
    assert "days" in st_body

    # 1. Appending a log event invalidates the cache.
    inproc._server.log.append(
        flotilla_message(stamp(now_dt - timedelta(seconds=10)), "m4", "alpha", "beta", "info", "new")
    )
    after_append, _, _ = messages_api.items_at()
    assert calls == 2
    assert any(i.get("id") == "m4" for i in after_append)

    # 2. Modifying graph.json invalidates the cache.
    graph_path.write_text(
        json.dumps({"edges": [["alpha", "beta"], ["manager", "*"]]}),
        encoding="utf-8",
    )
    st_stat = graph_path.stat()
    os.utime(graph_path, ns=(st_stat.st_atime_ns, st_stat.st_mtime_ns + 5_000_000))
    _, _, new_edges = messages_api.items_at()
    assert calls == 3
    assert ["manager", "*"] in new_edges

    # 3. Advancing time past the earliest open message's overdue threshold invalidates the cache.
    future_epoch = epoch(t_open) + OVERDUE_SECONDS + 5.0
    monkeypatch.setattr(time, "time", lambda: future_epoch)
    monkeypatch.setattr(
        messages_api,
        "now_ts",
        lambda: format_ts(datetime.fromtimestamp(future_epoch, UTC)),
        raising=False,
    )
    after_overdue, _, _ = messages_api.items_at()
    assert calls == 4
    by_id = {i["id"]: i for i in after_overdue if i.get("via") == "flotilla"}
    assert by_id["m3"]["state"] == "overdue"


def test_d1_items_at_live_stuck_reason_no_mutation(inproc, monkeypatch):
    """D1: changing live receiver state updates stuck_reason on open/overdue items without mutating cached dicts or recomputing."""
    now_dt = datetime.now(UTC)
    t_old = stamp(now_dt - timedelta(minutes=30))
    t_open = stamp(now_dt - timedelta(seconds=60))
    seed_events(
        inproc,
        [
            _session_event("alpha", inproc.home, ts=stamp(now_dt - timedelta(minutes=40))),
            _session_event("beta", inproc.home, ts=stamp(now_dt - timedelta(minutes=40))),
            _session_state_event(
                "beta",
                running=True,
                status="idle",
                session_id="sid-beta",
                ts=stamp(now_dt - timedelta(minutes=39)),
            ),
            flotilla_message(t_old, "m_old", "alpha", "beta", "ask", "old ask"),
            flotilla_message(t_open, "m_open", "alpha", "beta", "ask", "new ask"),
        ],
    )
    inproc.start_server()

    orig_board_items = messages_api.board_items
    calls = 0

    def spy_board_items(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_board_items(*args, **kwargs)

    monkeypatch.setattr(messages_api, "board_items", spy_board_items)

    # First call populates cache; beta is running and idle.
    items_1, _, _ = messages_api.items_at()
    assert calls == 1
    by_id_1 = {i["id"]: i for i in items_1 if i.get("via") == "flotilla"}
    assert by_id_1["m_old"]["state"] == "overdue"
    assert by_id_1["m_open"]["state"] == "open"
    stuck_1_old = by_id_1["m_old"]["stuck_reason"]
    stuck_1_open = by_id_1["m_open"]["stuck_reason"]
    assert stuck_1_old == "receiver idle"
    assert stuck_1_open == "receiver idle"

    # Mutate runner busy state (changing server.board_status) -> stuck_reason updates without recomputing board_items or mutating items_1.
    beta_sid = inproc._server.log.session_ids["beta"]
    fake_beta_link = _fake_runner_link(inproc._server, beta_sid, busy=True)
    inproc._server.runners[beta_sid] = fake_beta_link
    items_2, _, _ = messages_api.items_at()
    assert calls == 1
    by_id_2 = {i["id"]: i for i in items_2 if i.get("via") == "flotilla"}
    assert by_id_2["m_old"]["stuck_reason"] == "busy"
    assert by_id_2["m_open"]["stuck_reason"] == "busy"
    assert by_id_1["m_old"]["stuck_reason"] == stuck_1_old
    assert by_id_1["m_open"]["stuck_reason"] == stuck_1_open

    # Mutate server.pending_redeliveries and server.reloading.
    fake_beta_link.busy = False
    inproc._server.pending_redeliveries["m_open"] = {"to": "beta"}
    items_3, _, _ = messages_api.items_at()
    assert calls == 1
    by_id_3 = {i["id"]: i for i in items_3 if i.get("via") == "flotilla"}
    assert by_id_3["m_open"]["stuck_reason"] != "receiver idle"
    assert by_id_2["m_open"]["stuck_reason"] == "busy"

    inproc._server.pending_redeliveries.clear()
    inproc._server.reloading.add("beta")
    items_4, _, _ = messages_api.items_at()
    assert calls == 1
    by_id_4 = {i["id"]: i for i in items_4 if i.get("via") == "flotilla"}
    assert by_id_4["m_old"]["stuck_reason"] == "busy"
    assert by_id_4["m_open"]["stuck_reason"] == "busy"


# =============================================================================
# D3: Messages poll stability, memoization, and pagination
# =============================================================================


@needs_node
def test_d3_merge_messages_reference_stability_and_replacement():
    """D3: mergeMessages returns loaded by reference when changed is empty and within limit, slices when over limit, and merges/sorts newest-first when changed is non-empty."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const { mergeMessages } = sb.loadTs(ARGS.file);
const row = (id, sent, text) => ({
  key: id,
  id,
  via: "flotilla",
  sent,
  from: "a",
  to: "b",
  kind: "info",
  card: null,
  re: null,
  text,
  state: "open",
  delivery: "peer",
});
const loaded = [
  row("m3", "2026-12-01T10:03:00.000Z", "three"),
  row("m2", "2026-12-01T10:02:00.000Z", "two"),
  row("m1", "2026-12-01T10:01:00.000Z", "one"),
];
const same = mergeMessages(loaded, [], 10);
const exactLimit = mergeMessages(loaded, [], 3);
const sliced = mergeMessages(loaded, [], 2);
const merged = mergeMessages(
  loaded,
  [
    row("m2", "2026-12-01T10:02:00.000Z", "two-updated"),
    row("m4", "2026-12-01T10:04:00.000Z", "four"),
  ],
  3,
);
console.log(JSON.stringify({
  isSameRef: Object.is(same, loaded),
  isExactRef: Object.is(exactLimit, loaded),
  slicedIds: sliced.map((r) => r.key),
  slicedIsDifferentRef: !Object.is(sliced, loaded),
  mergedSummary: merged.map((r) => [r.key, r.text]),
}));
""",
        {"file": str(SRC / "entities" / "messages" / "model.ts")},
    )
    assert got["isSameRef"] is True
    assert got["isExactRef"] is True
    assert got["slicedIds"] == ["m3", "m2"]
    assert got["slicedIsDifferentRef"] is True
    assert got["mergedSummary"] == [
        ["m4", "four"],
        ["m3", "three"],
        ["m2", "two-updated"],
    ]


@needs_node
@given(
    loaded_specs=st.lists(
        st.tuples(
            st.sampled_from(["k1", "k2", "k3", "k4", "k5", "k6", "k7"]),
            st.integers(min_value=1_700_000_000_000, max_value=1_700_000_100_000),
            st.text(alphabet="abcdef", min_size=1, max_size=5),
        ),
        max_size=12,
    ),
    changed_specs=st.lists(
        st.tuples(
            st.sampled_from(["k1", "k2", "k3", "k4", "k5", "k6", "k7", "k8"]),
            st.integers(min_value=1_700_000_000_000, max_value=1_700_000_100_000),
            st.text(alphabet="xyz", min_size=1, max_size=5),
        ),
        max_size=10,
    ),
    limit=st.integers(min_value=0, max_value=10),
)
def test_d3_merge_messages_property(loaded_specs, changed_specs, limit):
    """D3 property: mergeMessages returns <= limit unique keys sorted descending by Date.parse(sent) with changed entries winning."""
    # Deduplicate loaded by key and keep loaded pre-sorted descending (matching real loaded state).
    loaded_by_key = {}
    for k, ms, txt in loaded_specs:
        loaded_by_key[k] = {
            "key": k,
            "id": k,
            "via": "flotilla",
            "sent": datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "from": "a",
            "to": "b",
            "kind": "info",
            "card": None,
            "re": None,
            "text": f"old-{txt}",
            "state": "open",
            "delivery": "peer",
        }
    loaded = sorted(loaded_by_key.values(), key=lambda r: r["sent"], reverse=True)

    changed_by_key = {}
    for k, ms, txt in changed_specs:
        changed_by_key[k] = {
            "key": k,
            "id": k,
            "via": "flotilla",
            "sent": datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "from": "a",
            "to": "b",
            "kind": "info",
            "card": None,
            "re": None,
            "text": f"new-{txt}",
            "state": "answered",
            "delivery": "peer",
        }
    changed = list(changed_by_key.values())

    got = _run_node(
        r"""
const sb = createTsSandbox();
const { mergeMessages } = sb.loadTs(ARGS.file);
const res = mergeMessages(ARGS.loaded, ARGS.changed, ARGS.limit);
console.log(JSON.stringify({ rows: res, sameRef: Object.is(res, ARGS.loaded) }));
""",
        {
            "file": str(SRC / "entities" / "messages" / "model.ts"),
            "loaded": loaded,
            "changed": changed,
            "limit": limit,
        },
    )
    rows = got["rows"]
    if len(changed) == 0 and len(loaded) <= limit:
        assert got["sameRef"] is True
    assert len(rows) <= limit
    keys = [r["key"] for r in rows]
    assert len(keys) == len(set(keys))
    parsed = [datetime.fromisoformat(r["sent"]).timestamp() for r in rows]
    assert all(parsed[i] >= parsed[i + 1] for i in range(len(parsed) - 1))

    # Every changed row strictly above the cutoff timestamp must appear with the changed entry.
    if limit > 0 and rows:
        cutoff = parsed[-1]
        got_by_key = {r["key"]: r for r in rows}
        for row in changed:
            row_ts = datetime.fromisoformat(row["sent"]).timestamp()
            if row_ts > cutoff or len(rows) < limit:
                assert got_by_key.get(row["key"]) == row
            elif row["key"] in got_by_key:
                assert got_by_key[row["key"]] == row


@needs_node
def test_d3_messages_page_and_table_memoization_and_pagination():
    """D3: MessagesPage stabilizes session names and memoizes renderEnd; MessagesTable memoizes rows/columns/body and enables pagination only when rows.length > 50."""
    page_src = (SRC / "entities" / "messages" / "MessagesPage.tsx").read_text(encoding="utf-8")
    table_path = SRC / "entities" / "messages" / "MessagesTable.tsx"
    table_src = table_path.read_text(encoding="utf-8")

    assert "useMemo" in page_src
    assert "useCallback" in page_src or "useMemo" in page_src
    assert re.search(r"renderEnd\s*=\s*(?:useCallback|useMemo)", page_src)
    assert "useMemo" in table_src
    assert re.search(r"\b(?:React\.)?memo\(", table_src)

    got = _run_node(
        r"""
const sb = createTsSandbox();
const { MessagesTable } = sb.loadTs(ARGS.file);
const makeRows = (n) => Array.from({ length: n }, (_, i) => ({
  key: "m" + i,
  id: "m" + i,
  via: "flotilla",
  sent: new Date(1_700_000_000_000 + i * 1000).toISOString(),
  from: "a",
  to: "b",
  kind: "info",
  card: null,
  re: null,
  text: "hello " + i,
  state: "open",
  delivery: "peer",
}));
const renderPagination = (count) => {
  const html = ReactDOMServer.renderToStaticMarkup(
    React.createElement(MessagesTable, {
      messages: { data: makeRows(count), loading: false, error: null },
      title: "Messages",
      renderEnd: (end) => end,
    }),
  );
  const m = html.match(/data-pagination="([^"]+)"/);
  return m ? JSON.parse(m[1].replace(/&quot;/g, '"')) : null;
};
console.log(JSON.stringify({
  at50: renderPagination(50),
  at51: renderPagination(51),
}));
""",
        {"file": str(table_path)},
    )
    assert got["at50"] is False
    assert got["at51"] == {
        "defaultPageSize": 50,
        "showSizeChanger": True,
        "responsive": True,
        "pageSizeOptions": ["50", "100", "200"],
        "hideOnSinglePage": True,
    }


# =============================================================================
# D4: Graph and Stats poll stability and memoization
# =============================================================================


@needs_node
def test_d4_graph_page_and_graph_view_memoization():
    """D4: GraphPage uses keepEqual, memoizes session lists, names and renderEnd, gates nowMs on 6-minute recency; GraphView is React.memo and memoizes layout/filter work."""
    graph_page_src = (SRC / "entities" / "graph" / "GraphPage.tsx").read_text(encoding="utf-8")
    graph_view_path = SRC / "entities" / "graph" / "GraphView.tsx"
    graph_view_src = graph_view_path.read_text(encoding="utf-8")

    assert "keepEqual" in graph_page_src
    for collection in ("sessions", "names"):
        assert re.search(rf"\b{collection}\s*=\s*useMemo\(", graph_page_src)
    assert re.search(r"renderEnd\s*=\s*(?:useCallback|useMemo)", graph_page_src)
    # Only ticks/passes nowMs when an edge is within 6 minutes; otherwise undefined.
    assert re.search(r"(?:6\s*\*\s*60|360_000|360000)", graph_page_src)
    assert "undefined" in graph_page_src

    assert "useMemo" in graph_view_src
    for name in ("filterGraphData", "layoutGraphNodes", "owedByNode", "maxCount"):
        assert name in graph_view_src

    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
console.log(JSON.stringify({
  isMemo: mod.GraphView && mod.GraphView.$$typeof === Symbol.for("react.memo"),
}));
""",
        {"file": str(graph_view_path)},
    )
    assert got["isMemo"] is True


@needs_node
def test_d4_stats_page_and_charts_memoization():
    """D4: StatsPage stabilizes flotilla/filteredSessions, uses keepEqual with TokensOverTime, memoizes DailyBars/TokensChart/TokensOverTime/ResourceTable, and passes primitive flags to ResourceTable."""
    stats_dir = SRC / "entities" / "stats"
    stats_page_src = (stats_dir / "StatsPage.tsx").read_text(encoding="utf-8")
    tokens_over_time_src = (stats_dir / "TokensOverTime.tsx").read_text(encoding="utf-8")

    for consumer in (stats_page_src, tokens_over_time_src):
        assert "useStatsPoll(" in consumer
    poll = (stats_dir / "useStatsPoll.ts").read_text(encoding="utf-8")
    assert "keepEqual(" in poll
    assert "useMemo" in stats_page_src
    assert "<ResourceTable" in stats_page_src
    assert "tableStatus(" in stats_page_src
    table = SRC / "ui" / "ResourceTable.tsx"
    table_src = table.read_text(encoding="utf-8")
    for flag in ("loading", "hasData", "error"):
        assert re.search(rf"\b{flag}\??:\s*boolean\b", table_src)

    got = _run_node(
        r"""
const sb = createTsSandbox();
const daily = sb.loadTs(ARGS.daily);
const chart = sb.loadTs(ARGS.chart);
const overTime = sb.loadTs(ARGS.overTime);
const isMemo = (c) => Boolean(c && c.$$typeof === Symbol.for("react.memo"));
console.log(JSON.stringify({
  tableMemo: isMemo(sb.loadTs(ARGS.table).ResourceTable),
  dailyMemo: isMemo(daily.DailyBars),
  chartMemo: isMemo(chart.TokensChart),
  overTimeMemo: isMemo(overTime.TokensOverTime),
}));
""",
        {
            "table": str(table),
            "daily": str(stats_dir / "DailyBars.tsx"),
            "chart": str(stats_dir / "TokensChart.tsx"),
            "overTime": str(stats_dir / "TokensOverTime.tsx"),
        },
    )
    assert got == {"tableMemo": True, "dailyMemo": True, "chartMemo": True, "overTimeMemo": True}


# =============================================================================
# D5: Backend weekly-share calculation and GET /api/board field
# =============================================================================


def test_d5_log_folds_last_clear_ts_across_clear_restore_rollback_and_replay(tmp_path):
    """D5: session_conversation tracks last_clear_ts on clear, leaves it unchanged on restore, restores previous on rollback, and replays from disk."""
    t0 = "2026-12-01T10:00:00.000Z"
    t1 = at(t0, 60)
    t2 = at(t0, 120)
    t3 = at(t0, 180)
    t4 = at(t0, 240)
    t5 = at(t0, 300)

    db_path = tmp_path / "flotilla.db"
    log = EventLog(db_path)
    log.append(_session_event("alpha", tmp_path, sid="s0", ts=t0))
    assert log.board["sessions"]["alpha"]["last_clear_ts"] is None

    # Clear #1 advances last_clear_ts to t1.
    log.append({
        "ts": t1,
        "type": "session_conversation",
        "name": "alpha",
        "session_id": "s1",
        "previous": "s0",
        "reason": "clear",
    })
    assert log.board["sessions"]["alpha"]["last_clear_ts"] == t1

    # Rollback restores previous last_clear_ts (None).
    log.append({
        "ts": t2,
        "type": "session_conversation",
        "name": "alpha",
        "session_id": "s0",
        "previous": "s1",
        "reason": "rollback",
    })
    assert log.board["sessions"]["alpha"]["last_clear_ts"] is None

    # Clear #2 sets t3, restore at t4 leaves t3 unchanged, clear #3 sets t5, rollback restores t3.
    log.append({
        "ts": t3,
        "type": "session_conversation",
        "name": "alpha",
        "session_id": "s2",
        "previous": "s0",
        "reason": "clear",
    })
    assert log.board["sessions"]["alpha"]["last_clear_ts"] == t3

    log.append({
        "ts": t4,
        "type": "session_conversation",
        "name": "alpha",
        "session_id": "s0",
        "previous": "s2",
        "reason": "restore",
    })
    assert log.board["sessions"]["alpha"]["last_clear_ts"] == t3

    log.append({
        "ts": t5,
        "type": "session_conversation",
        "name": "alpha",
        "session_id": "s3",
        "previous": "s0",
        "reason": "clear",
    })
    assert log.board["sessions"]["alpha"]["last_clear_ts"] == t5

    log.append({
        "ts": at(t0, 360),
        "type": "session_conversation",
        "name": "alpha",
        "session_id": "s0",
        "previous": "s3",
        "reason": "rollback",
    })
    assert log.board["sessions"]["alpha"]["last_clear_ts"] == t3

    # Replaying from SQLite produces the exact same last_clear_ts.
    reloaded = EventLog(db_path)
    assert reloaded.board["sessions"]["alpha"]["last_clear_ts"] == t3
    assert fold(reloaded.events)["sessions"]["alpha"]["last_clear_ts"] == t3


def test_d5_weekly_window_for_all_drivers_and_fallbacks():
    """D5: weekly_window_for maps Claude (seven_day or model-specific fallback), Codex, Antigravity per-model-group, and returns None for unsupported drivers/unknown models."""
    lim_7d = {"utilization": 0.4, "resets_at": "2026-12-20T00:00:00.000Z"}
    lim_opus = {"utilization": 0.5, "resets_at": "2026-12-20T00:00:00.000Z"}
    lim_sonnet = {"utilization": 0.3, "resets_at": "2026-12-20T00:00:00.000Z"}
    lim_codex = {"utilization": 0.2, "resets_at": "2026-12-20T00:00:00.000Z"}
    lim_agy_gem = {"utilization": 0.6, "resets_at": "2026-12-20T00:00:00.000Z"}
    lim_agy_3p = {"utilization": 0.7, "resets_at": "2026-12-20T00:00:00.000Z"}
    lim_agy_argon = {"utilization": 0.8, "resets_at": "2026-12-20T00:00:00.000Z"}

    full_board = {
        "rate_limits": {
            "seven_day": lim_7d,
            "seven_day_opus": lim_opus,
            "seven_day_sonnet": lim_sonnet,
            "codex_seven_day": lim_codex,
            "agy_gemini_weekly": lim_agy_gem,
            "agy_3p_weekly": lim_agy_3p,
            "agy_gemini_argon_wtu_weekly": lim_agy_argon,
        }
    }
    assert WEEKLY_WINDOW_SECONDS == 7 * 86400
    assert weekly_window_for({"driver": "claude", "kind": "sdk", "model": "claude-opus-5-5"}, full_board) == ("seven_day", lim_7d)
    assert weekly_window_for({"driver": "codex", "kind": "sdk", "model": "gpt-6.2-sol"}, full_board) == ("codex_seven_day", lim_codex)
    assert weekly_window_for({"driver": "antigravity", "kind": "sdk", "model": "gemini-4-neon-high"}, full_board) == ("agy_gemini_weekly", lim_agy_gem)
    assert weekly_window_for({"driver": "antigravity", "kind": "sdk", "model": "claude-opus-5-5-high"}, full_board) == ("agy_3p_weekly", lim_agy_3p)
    assert weekly_window_for({"driver": "antigravity", "kind": "sdk", "model": "gemini-4-argon-high"}, full_board) == ("agy_gemini_argon_wtu_weekly", lim_agy_argon)
    assert weekly_window_for({"driver": "antigravity", "kind": "sdk", "model": None}, full_board) is None
    assert weekly_window_for({"driver": "antigravity", "kind": "sdk", "model": ""}, full_board) is None
    assert weekly_window_for({"driver": "opencode", "kind": "sdk", "model": "claude-opus-5-5"}, full_board) is None

    # Fallback when seven_day is absent: model-specific weekly limit matches opus/sonnet only.
    scoped_board = {"rate_limits": {"seven_day_opus": lim_opus, "seven_day_sonnet": lim_sonnet}}
    assert weekly_window_for({"driver": "claude", "kind": "sdk", "model": "claude-opus-5-5"}, scoped_board) == ("seven_day_opus", lim_opus)
    assert weekly_window_for({"driver": "claude", "kind": "sdk", "model": "claude-sonnet-5-5"}, scoped_board) == ("seven_day_sonnet", lim_sonnet)
    assert weekly_window_for({"driver": "claude", "kind": "sdk", "model": "claude-haiku-5-5"}, scoped_board) is None

    # Legacy screen session without Claude weekly limit gets None.
    assert weekly_window_for({"kind": "screen", "agent": "claude", "model": "claude-opus-5-5"}, {"rate_limits": {"codex_seven_day": lim_codex}}) is None


def test_d5_board_weekly_share_claude_split_and_historical_none(inproc):
    """D5: GET /api/board computes exact Claude seven_day weekly_share from transcripts ($3 vs $7 at 40% -> 12% and 28%), and ?at= returns weekly_share=None."""
    now_dt = datetime.now(UTC)
    reset_dt = now_dt + timedelta(days=3)
    window_start_dt = reset_dt - timedelta(days=7)
    t_reset = stamp(reset_dt)
    t_msg = stamp(now_dt - timedelta(hours=2))
    t_before_window = stamp(window_start_dt - timedelta(hours=2))

    # claude-opus-5-5 input price is $4 / 1M tokens -> 750,000 = $3.00, 1,750,000 = $7.00.
    _write_claude_transcript(
        inproc.claude_home,
        "sid-a",
        [
            assistant(t_before_window, "old-a", [text("before window")], usage(500_000, 0, 0, 0), model="claude-opus-5-5", sid="sid-a"),
            assistant(t_msg, "cur-a", [text("in window")], usage(750_000, 0, 0, 0), model="claude-opus-5-5", sid="sid-a"),
        ],
    )
    _write_claude_transcript(
        inproc.claude_home,
        "sid-b",
        [
            assistant(t_msg, "cur-b", [text("in window")], usage(1_750_000, 0, 0, 0), model="claude-opus-5-5", sid="sid-b"),
        ],
    )
    seed_events(
        inproc,
        [
            _session_event("a", inproc.home, sid="sid-a", ts=stamp(now_dt - timedelta(days=2))),
            _session_event("b", inproc.home, sid="sid-b", ts=stamp(now_dt - timedelta(days=2))),
            _rate_limit_event("seven_day", 0.40, t_reset, ts=stamp(now_dt - timedelta(minutes=1)), session="id-a"),
        ],
    )
    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(list(inproc._server.log.board["sessions"])))

    board = inproc.board()
    assert board["sessions"]["a"]["weekly_share"] == {
        "pct": 12.0,
        "window": "seven_day",
        "account_pct": 40.0,
        "session_cost_usd": 3.0,
        "account_cost_usd": 10.0,
        "since": stamp(window_start_dt),
        "resets_at": t_reset,
    }
    assert board["sessions"]["b"]["weekly_share"] == {
        "pct": 28.0,
        "window": "seven_day",
        "account_pct": 40.0,
        "session_cost_usd": 7.0,
        "account_cost_usd": 10.0,
        "since": stamp(window_start_dt),
        "resets_at": t_reset,
    }


def test_d5_weekly_share_last_clear_window_reset_zero_unpriced_and_isolation():
    """D5: session_weekly_shares handles last_clear_ts (after/before window_start, rolled back), expired reset, zero utilization, unpriced messages, and strict per-driver/per-model-group isolation."""
    now_dt = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    now_ep = now_dt.timestamp()
    reset_dt = now_dt + timedelta(days=2)
    window_start_dt = reset_dt - timedelta(days=7)
    t_reset = stamp(reset_dt)
    t_win = stamp(window_start_dt)
    t_clear = stamp(now_dt - timedelta(hours=6))
    t_pre_clear = stamp(now_dt - timedelta(hours=12))
    t_post_clear = stamp(now_dt - timedelta(hours=1))
    t_old_clear = stamp(window_start_dt - timedelta(days=1))

    class FakeServer:
        def __init__(self, counters):
            self._counters = counters

        def usage_counters(self, name, driver=None):
            return self._counters.get((name, driver))

    # 1. Clear after window_start: a spent $6 before clear + $1 after clear; b spent $3 -> account=$10, a=$1, util=0.50 -> a.pct=5.0.
    srv1 = FakeServer({
        ("a", "claude"): (
            _make_counter([
                ("a1", t_pre_clear, "claude-opus-5-5", 1_500_000),  # $6.00
                ("a2", t_post_clear, "claude-opus-5-5", 250_000),   # $1.00
            ]),
            {},
        ),
        ("b", "claude"): (
            _make_counter([("b1", t_post_clear, "claude-opus-5-5", 750_000)]),  # $3.00
            {},
        ),
        ("c", "claude"): (
            _make_counter([("c1", t_post_clear, "claude-opus-5-5", 0)]),  # $0.00, priced
            {},
        ),
    })
    board1 = {
        "rate_limits": {"seven_day": {"utilization": 0.50, "resets_at": t_reset}},
        "sessions": {
            "a": {"id": "id-a", "driver": "claude", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": t_clear},
            "b": {"id": "id-b", "driver": "claude", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": t_old_clear},
            "c": {"id": "id-c", "driver": "claude", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": None},
        },
    }
    shares1 = session_weekly_shares(srv1, board1, now_ep)
    assert shares1["a"] == {
        "pct": 5.0,
        "window": "seven_day",
        "account_pct": 50.0,
        "session_cost_usd": 1.0,
        "account_cost_usd": 10.0,
        "since": t_clear,
        "resets_at": t_reset,
    }
    # b cleared BEFORE window_start -> since clamps to iso(window_start).
    assert shares1["b"]["since"] == t_win
    assert shares1["b"]["pct"] == 15.0
    # c has $0.00 cost and no unpriced messages -> pct == 0.0.
    assert shares1["c"]["pct"] == 0.0
    assert shares1["c"]["session_cost_usd"] == 0.0

    # 2. Expired resets_at and zero utilization (with resets_at=None).
    board_expired = {
        "rate_limits": {"seven_day": {"utilization": 0.80, "resets_at": stamp(now_dt - timedelta(seconds=10))}},
        "sessions": {"a": {"id": "id-a", "driver": "claude", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": None}},
    }
    sh_exp = session_weekly_shares(srv1, board_expired, now_ep)["a"]
    assert sh_exp is not None
    assert sh_exp["account_pct"] == 0.0
    assert sh_exp["pct"] == 0.0

    board_zero = {
        "rate_limits": {"seven_day": {"utilization": 0.0, "resets_at": None}},
        "sessions": {"a": {"id": "id-a", "driver": "claude", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": None}},
    }
    sh_zero = session_weekly_shares(srv1, board_zero, now_ep)["a"]
    assert sh_zero is not None
    assert sh_zero["account_pct"] == 0.0
    assert sh_zero["pct"] == 0.0

    # 3. Unpriced edge case: account_cost_usd == 0 and utilization > 0 with unpriced messages -> None.
    srv_unpriced = FakeServer({
        ("u", "claude"): (_make_counter([("u1", t_post_clear, "claude-mystery-99", 500_000)]), {}),
    })
    board_unpriced = {
        "rate_limits": {"seven_day": {"utilization": 0.25, "resets_at": t_reset}},
        "sessions": {"u": {"id": "id-u", "driver": "claude", "kind": "sdk", "model": "claude-mystery-99", "last_clear_ts": None}},
    }
    assert session_weekly_shares(srv_unpriced, board_unpriced, now_ep)["u"] is None

    # 4. Codex and Antigravity per-model-group isolation (no cross-driver or cross-group mixing).
    # Prices: claude-opus-5-5 $4/M, gpt-6.2-sol $2/M, gemini-4-neon $3/M, gemini-4-argon $4/M.
    srv_multi = FakeServer({
        ("cl", "claude"): (_make_counter([("c1", t_post_clear, "claude-opus-5-5", 1_000_000)]), {}),        # $4.00
        ("cx1", "codex"): (_make_counter([("x1", t_post_clear, "gpt-6.2-sol", 500_000)]), {}),              # $1.00
        ("cx2", "codex"): (_make_counter([("x2", t_post_clear, "gpt-6.2-sol", 1_500_000)]), {}),            # $3.00
        ("ag_gem1", "antigravity"): (_make_counter([("g1", t_post_clear, "gemini-4-neon-high", 1_000_000)]), {}),  # $3.00
        ("ag_gem2", "antigravity"): (_make_counter([("g2", t_post_clear, "gemini-4-neon-low", 1_000_000)]), {}),   # $3.00
        ("ag_3p", "antigravity"): (_make_counter([("p1", t_post_clear, "claude-opus-5-5-high", 1_000_000)]), {}),  # $4.00
        ("ag_arg", "antigravity"): (_make_counter([("r1", t_post_clear, "gemini-4-argon-high", 1_000_000)]), {}),  # $4.00
    })
    board_multi = {
        "rate_limits": {
            "seven_day": {"utilization": 0.40, "resets_at": t_reset},
            "codex_seven_day": {"utilization": 0.60, "resets_at": t_reset},
            "agy_gemini_weekly": {"utilization": 0.50, "resets_at": t_reset},
            "agy_3p_weekly": {"utilization": 0.80, "resets_at": t_reset},
            "agy_gemini_argon_wtu_weekly": {"utilization": 0.20, "resets_at": t_reset},
        },
        "sessions": {
            "cl": {"id": "1", "driver": "claude", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": None},
            "cx1": {"id": "2", "driver": "codex", "kind": "sdk", "model": "gpt-6.2-sol", "last_clear_ts": None},
            "cx2": {"id": "3", "driver": "codex", "kind": "sdk", "model": "gpt-6.2-sol", "last_clear_ts": None},
            "ag_gem1": {"id": "4", "driver": "antigravity", "kind": "sdk", "model": "gemini-4-neon-high", "last_clear_ts": None},
            "ag_gem2": {"id": "5", "driver": "antigravity", "kind": "sdk", "model": "gemini-4-neon-low", "last_clear_ts": None},
            "ag_3p": {"id": "6", "driver": "antigravity", "kind": "sdk", "model": "claude-opus-5-5-high", "last_clear_ts": None},
            "ag_arg": {"id": "7", "driver": "antigravity", "kind": "sdk", "model": "gemini-4-argon-high", "last_clear_ts": None},
            "ag_unk": {"id": "8", "driver": "antigravity", "kind": "sdk", "model": None, "last_clear_ts": None},
            "oc": {"id": "9", "driver": "opencode", "kind": "sdk", "model": "claude-opus-5-5", "last_clear_ts": None},
        },
    }
    sh_m = session_weekly_shares(srv_multi, board_multi, now_ep)
    assert sh_m["cl"]["pct"] == 40.0 and sh_m["cl"]["account_cost_usd"] == 4.0
    assert sh_m["cx1"]["window"] == "codex_seven_day"
    assert sh_m["cx1"]["pct"] == 15.0 and sh_m["cx1"]["account_cost_usd"] == 4.0
    assert sh_m["cx2"]["pct"] == 45.0
    assert sh_m["ag_gem1"]["window"] == "agy_gemini_weekly"
    assert sh_m["ag_gem1"]["pct"] == 25.0 and sh_m["ag_gem1"]["account_cost_usd"] == 6.0
    assert sh_m["ag_3p"]["window"] == "agy_3p_weekly"
    assert sh_m["ag_3p"]["pct"] == 80.0 and sh_m["ag_3p"]["account_cost_usd"] == 4.0
    assert sh_m["ag_arg"]["window"] == "agy_gemini_argon_wtu_weekly"
    assert sh_m["ag_arg"]["pct"] == 20.0 and sh_m["ag_arg"]["account_cost_usd"] == 4.0
    assert sh_m["ag_unk"] is None
    assert sh_m["oc"] is None


@given(
    session_specs=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=2_000_000),  # pre-clear input tokens
            st.integers(min_value=0, max_value=2_000_000),  # post-clear input tokens
            st.booleans(),  # whether cleared after window_start
        ),
        min_size=1,
        max_size=6,
    ),
    utilization=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_d5_weekly_share_property(session_specs, utilization):
    """D5 property: 0 <= pct <= utilization*100 + 1e-6 for every session, and sum(pct) == utilization*100 within 1e-4 when no session cleared after window_start and account_cost_usd > 0."""
    now_dt = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    now_ep = now_dt.timestamp()
    t_reset = stamp(now_dt + timedelta(days=2))
    t_pre = stamp(now_dt - timedelta(hours=12))
    t_clear = stamp(now_dt - timedelta(hours=6))
    t_post = stamp(now_dt - timedelta(hours=1))

    counters = {}
    sessions = {}
    any_cleared = False
    total_tokens = 0
    for idx, (pre_tok, post_tok, cleared) in enumerate(session_specs):
        name = f"s{idx}"
        any_cleared = any_cleared or cleared
        total_tokens += pre_tok + post_tok
        msgs = []
        if pre_tok > 0:
            msgs.append((f"m{idx}_pre", t_pre, "claude-opus-5-5", pre_tok))
        if post_tok > 0:
            msgs.append((f"m{idx}_post", t_post, "claude-opus-5-5", post_tok))
        counters[(name, "claude")] = (_make_counter(msgs), {})
        sessions[name] = {
            "id": f"id-{name}",
            "driver": "claude",
            "kind": "sdk",
            "model": "claude-opus-5-5",
            "last_clear_ts": t_clear if cleared else None,
        }

    class FakeServer:
        def usage_counters(self, name, driver=None):
            return counters.get((name, driver))

    board = {
        "rate_limits": {"seven_day": {"utilization": utilization, "resets_at": t_reset}},
        "sessions": sessions,
    }
    shares = session_weekly_shares(FakeServer(), board, now_ep)
    for share in shares.values():
        assert share is not None
        assert 0.0 <= share["pct"] <= utilization * 100.0 + 1e-6

    if not any_cleared and total_tokens > 0:
        pct_sum = sum(s["pct"] for s in shares.values() if s is not None)
        unrounded_sum = sum(
            (s["session_cost_usd"] / s["account_cost_usd"]) * utilization * 100.0
            for s in shares.values()
            if s is not None and s["account_cost_usd"] > 0
        )
        assert abs(unrounded_sum - utilization * 100.0) <= 1e-4
        assert abs(pct_sum - utilization * 100.0) <= 0.005 * len(shares) + 1e-4


# =============================================================================
# D6: WeeklyShareBadge beside ContextBar
# =============================================================================


@needs_node
def test_d6_format_weekly_share_and_badge_render():
    """D6: formatWeeklyShare formats exact strings and WeeklyShareBadge renders null when absent and an Estimated tooltip with costs/pct/window when present."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const { formatWeeklyShare, WeeklyShareBadge } = sb.loadTs(ARGS.file);
const render = (share) => ReactDOMServer.renderToStaticMarkup(React.createElement(WeeklyShareBadge, { share }));
console.log(JSON.stringify({
  fmt0: formatWeeklyShare(0),
  fmtTiny: formatWeeklyShare(0.01),
  fmt02: formatWeeklyShare(0.2),
  fmt049: formatWeeklyShare(0.49),
  fmt42: formatWeeklyShare(4.2),
  fmt126: formatWeeklyShare(12.6),
  nullHtml: render(null),
  undefHtml: render(undefined),
  sevenDayHtml: render({
    pct: 12.6,
    window: "seven_day",
    account_pct: 40.0,
    session_cost_usd: 3.0,
    account_cost_usd: 10.0,
    since: "2026-12-08T00:00:00.000Z",
    resets_at: "2026-12-15T00:00:00.000Z",
  }),
  scopedHtml: render({
    pct: 25.0,
    window: "agy_gemini_weekly",
    account_pct: 50.0,
    session_cost_usd: 3.0,
    account_cost_usd: 6.0,
    since: "2026-12-08T00:00:00.000Z",
    resets_at: "2026-12-15T00:00:00.000Z",
  }),
}));
""",
        {"file": str(SRC / "entities" / "sessions" / "cells.tsx")},
    )
    assert got["fmt0"] == "7d 0%"
    assert got["fmtTiny"] == "7d <1%"
    assert got["fmt02"] == "7d <1%"
    assert got["fmt049"] == "7d <1%"
    assert got["fmt42"] == "7d 4%"
    assert got["fmt126"] == "7d 13%"
    assert got["nullHtml"] == ""
    assert got["undefHtml"] == ""
    assert "7d 13%" in got["sevenDayHtml"]
    assert "Estimated" in got["sevenDayHtml"]
    assert "data-has-tooltip=\"1\"" in got["sevenDayHtml"]
    assert "40" in got["sevenDayHtml"]
    assert "$3" in got["sevenDayHtml"] and "$10" in got["sevenDayHtml"]
    assert "7d 25%" in got["scopedHtml"]
    assert "Estimated" in got["scopedHtml"]
    assert re.search(r"gemini", got["scopedHtml"], re.IGNORECASE)


def test_d6_session_view_renders_weekly_share_badge_beside_context_bar():
    """D6: SessionView renders WeeklyShareBadge immediately to the right of ContextBar in both desktop and narrow Details rows."""
    view = SRC / "entities" / "sessions" / "view"
    src = (view / "SessionDetails.tsx").read_text(encoding="utf-8")
    assert re.search(r"<Cells\.ContextBar\b[^>]*/>\s*<Cells\.WeeklyShareBadge\s+share=\{session\.weekly_share\}", src)
    header = (view / "SessionHeader.tsx").read_text(encoding="utf-8")
    assert "useSessionDetails(" in header
    assert "{!narrow && context}" in header
    assert re.search(r"\{narrow && \(.*?\{context\}", src, re.S)


# =============================================================================
# D7 & D8: Backend GET /api/sessions/{name}/image and artifacts.read_image
# =============================================================================


def test_d7_session_image_valid_reads_etag_304_add_dirs_and_types(inproc, tmp_path):
    """D7: GET /api/sessions/{name}/image serves relative, ./relative, session-dir absolute, and --add-dir images with exact headers, ETag/304, and case-insensitive media types."""
    session_dir = tmp_path / "sess"
    add_link_dir = tmp_path / "add_link"
    add_hib_dir = tmp_path / "add_hib"
    add_argv_dir = tmp_path / "add_argv"
    for d in (session_dir / "scratch", add_link_dir, add_hib_dir, add_argv_dir):
        d.mkdir(parents=True, exist_ok=True)

    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
    jpg_bytes = b"\xff\xd8\xff\xe0fake-jpeg-payload"
    gif_bytes = b"GIF89afake-gif-payload"
    webp_bytes = b"RIFF\x00\x00\x00\x00WEBPfake-webp"

    (session_dir / "scratch" / "plot.png").write_bytes(png_bytes)
    (session_dir / "scratch" / "UPPER.PNG").write_bytes(png_bytes)
    (session_dir / "scratch" / "photo.jpg").write_bytes(jpg_bytes)
    (session_dir / "scratch" / "PHOTO.JPEG").write_bytes(jpg_bytes)
    (session_dir / "scratch" / "anim.GIF").write_bytes(gif_bytes)
    (session_dir / "scratch" / "pic.WeBp").write_bytes(webp_bytes)
    (add_link_dir / "from_link.png").write_bytes(png_bytes + b"1")
    (add_hib_dir / "from_hib.png").write_bytes(png_bytes + b"2")
    (add_argv_dir / "from_argv.png").write_bytes(png_bytes + b"3")

    seed_events(inproc, [_session_event("writer", session_dir, sid="sid-w")])
    inproc.start_server()

    # Auth required.
    assert inproc.http("/api/sessions/writer/image?path=scratch/plot.png", auth=False)[0] == 401

    # 1. Relative and ./relative paths.
    for rel in ("scratch/plot.png", "./scratch/plot.png"):
        status, hdrs, body = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': rel})}")
        assert status == 200, (rel, body)
        assert body == png_bytes
        assert hdrs.get_content_type() == "image/png"
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("content-disposition") == "inline"
        assert hdrs.get("cache-control") == "private, no-cache"
        etag = hdrs.get("etag")
        assert etag and etag.startswith('"') and etag.endswith('"') and not etag.startswith("W/")

        # 2. If-None-Match -> 304 with empty body and same ETag.
        status_304, hdrs_304, body_304 = inproc.request(
            "GET",
            f"/api/sessions/writer/image?{urlencode({'path': rel})}",
            headers={"If-None-Match": etag},
        )
        assert status_304 == 304
        assert body_304 == b""
        assert hdrs_304.get("etag") == etag

    # 3. Absolute path inside session_dir.
    abs_plot = str(session_dir / "scratch" / "plot.png")
    status, hdrs, body = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': abs_plot})}")
    assert status == 200 and body == png_bytes and hdrs.get_content_type() == "image/png"

    # 4. Supported extensions (case-insensitive).
    for filename, expected_ct, expected_bytes in (
        ("scratch/UPPER.PNG", "image/png", png_bytes),
        ("scratch/photo.jpg", "image/jpeg", jpg_bytes),
        ("scratch/PHOTO.JPEG", "image/jpeg", jpg_bytes),
        ("scratch/anim.GIF", "image/gif", gif_bytes),
        ("scratch/pic.WeBp", "image/webp", webp_bytes),
    ):
        status, hdrs, body = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': filename})}")
        assert status == 200, (filename, body)
        assert hdrs.get_content_type() == expected_ct
        assert body == expected_bytes

    # 5. All 3 --add-dir sources: link.add_dirs, hibernated_add_dirs, argv_add_dirs(server.argvs[name]).
    writer_sid = inproc._server.log.session_ids["writer"]
    inproc._server.runners[writer_sid] = _fake_runner_link(
        inproc._server, writer_sid, add_dirs=[str(add_link_dir)]
    )
    inproc._server.log.board["sessions"]["writer"]["hibernated_add_dirs"] = [str(add_hib_dir)]
    inproc._server.argvs["writer"] = ["claude", "--add-dir", str(add_argv_dir)]

    add_dirs = inproc._server.session_add_dirs("writer", inproc._server.log.board["sessions"]["writer"])
    assert {str(add_link_dir), str(add_hib_dir), str(add_argv_dir)} <= set(add_dirs)

    for target, expected_bytes in (
        (add_link_dir / "from_link.png", png_bytes + b"1"),
        (add_hib_dir / "from_hib.png", png_bytes + b"2"),
        (add_argv_dir / "from_argv.png", png_bytes + b"3"),
    ):
        status, _, body = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': str(target)})}")
        assert status == 200, (target, body)
        assert body == expected_bytes


def test_d8_session_image_security_and_error_rejections(inproc, tmp_path, monkeypatch):
    """D8: GET /api/sessions/{name}/image and artifacts.read_image reject every disallowed path, extension, traversal, dotfile, state, outside root, symlink, protected root, secret path, and oversize file."""
    session_dir = tmp_path / "sess"
    add_dir = tmp_path / "extra_add"
    outside_dir = tmp_path / "outside"
    artifact_root = tmp_path / "artifact_root"
    fake_home = tmp_path / "fake_home"
    claude_cfg = tmp_path / "claude_cfg"
    codex_cfg = tmp_path / "codex_cfg"
    agy_cfg = tmp_path / "agy_cfg"
    secret_dir = tmp_path / "credentials"
    oauth_dir = tmp_path / "my-oauth-token"
    env_dir = tmp_path / "prod.env"

    for d in (
        session_dir / "sub",
        session_dir / ".git",
        session_dir / ".ssh",
        session_dir / "state",
        session_dir / "sub" / "state",
        add_dir / "sub",
        outside_dir,
        artifact_root,
        fake_home,
        claude_cfg,
        codex_cfg,
        agy_cfg,
        secret_dir,
        oauth_dir,
        env_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    tiny_png = b"\x89PNG\r\n\x1a\n"
    (session_dir / "ok.png").write_bytes(tiny_png)
    (session_dir / ".env.png").write_bytes(tiny_png)
    (session_dir / ".git" / "x.png").write_bytes(tiny_png)
    (session_dir / ".ssh" / "x.png").write_bytes(tiny_png)
    (session_dir / "state" / "x.png").write_bytes(tiny_png)
    (session_dir / "sub" / "state" / "x.png").write_bytes(tiny_png)
    (session_dir / "bad.svg").write_bytes(b"<svg/>")
    (session_dir / "bad.html").write_bytes(b"<html/>")
    (session_dir / "bad.xml").write_bytes(b"<xml/>")
    (session_dir / "bad.txt").write_bytes(b"hi")
    (session_dir / "bad.py").write_bytes(b"x=1")
    (session_dir / "bad.json").write_bytes(b"{}")
    (session_dir / "noext").write_bytes(tiny_png)
    (outside_dir / "outside.png").write_bytes(tiny_png)
    (artifact_root / "art.png").write_bytes(tiny_png)
    (fake_home / "home.png").write_bytes(tiny_png)
    (claude_cfg / "c.png").write_bytes(tiny_png)
    (codex_cfg / "x.png").write_bytes(tiny_png)
    (agy_cfg / "a.png").write_bytes(tiny_png)
    (secret_dir / "s.png").write_bytes(tiny_png)
    (oauth_dir / "o.png").write_bytes(tiny_png)
    (env_dir / "e.png").write_bytes(tiny_png)

    # Symlink file & symlink directory in both session_dir and add_dir.
    (session_dir / "sym_out.png").symlink_to(outside_dir / "outside.png")
    (session_dir / "sym_in.png").symlink_to(session_dir / "ok.png")
    (session_dir / "sym_dir").symlink_to(outside_dir, target_is_directory=True)
    (add_dir / "sym_add_file.png").symlink_to(outside_dir / "outside.png")
    (add_dir / "sym_add_dir").symlink_to(outside_dir, target_is_directory=True)

    # Oversize sparse file: MAX_IMAGE_BYTES + 1 bytes.
    oversize = session_dir / "huge.png"
    with oversize.open("wb") as fh:
        fh.truncate(MAX_IMAGE_BYTES + 1)

    monkeypatch.setenv("FLOTILLA_ARTIFACT_ROOTS", str(artifact_root))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))
    monkeypatch.setenv("CODEX_HOME", str(codex_cfg))
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_cfg))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    seed_events(inproc, [_session_event("writer", session_dir, sid="sid-w")])
    inproc.start_server()
    (inproc.state / "secret.png").write_bytes(tiny_png)

    # Put protected_roots and secret_path directories into --add-dir to verify they are STILL rejected.
    inproc._server.argvs["writer"] = [
        "claude",
        "--add-dir", str(add_dir),
        "--add-dir", str(inproc.state),
        "--add-dir", str(claude_cfg),
        "--add-dir", str(codex_cfg),
        "--add-dir", str(agy_cfg),
        "--add-dir", str(secret_dir),
        "--add-dir", str(oauth_dir),
        "--add-dir", str(env_dir),
    ]

    assert MAX_IMAGE_BYTES == 20 * 1024 * 1024
    assert IMAGE_MEDIA_TYPES == {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }

    # 1. Unknown session -> 404; missing file inside allowed root -> 404.
    assert inproc.http("/api/sessions/nobody/image?path=ok.png")[0] == 404
    assert inproc.http("/api/sessions/writer/image?path=missing.png")[0] == 404
    assert inproc.http(f"/api/sessions/writer/image?{urlencode({'path': str(add_dir / 'missing.png')})}")[0] == 404

    # 2. Missing, duplicate, empty, backslash, control chars -> 400.
    assert inproc.http("/api/sessions/writer/image")[0] == 400
    assert inproc.http("/api/sessions/writer/image?path=ok.png&path=ok.png")[0] == 400
    for bad_syntax in ("", "sub\\ok.png", "ok\x00.png", "ok\n.png", "ok\x1f.png"):
        status, _, _ = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': bad_syntax})}")
        assert status == 400, f"expected 400 for {bad_syntax!r}, got {status}"

    # 3. Disallowed extensions -> 400 with exact message.
    for bad_ext in ("bad.svg", "bad.html", "bad.xml", "bad.txt", "bad.py", "bad.json", "noext"):
        status, _, body = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': bad_ext})}")
        assert status == 400, (bad_ext, status, body)
        assert json.loads(body)["detail"] == "Image path must name a PNG, JPEG, GIF or WebP file"

    # 4. Traversal, dotfiles/dotdirs, state/, outside roots (including HOME & FLOTILLA_ARTIFACT_ROOTS),
    #    symlinks, protected_roots (even in --add-dir), and secret_path (even in --add-dir) -> 403.
    forbidden_cases = [
        "../outside/outside.png",
        f"{session_dir}/../outside/outside.png",
        ".env.png",
        ".git/x.png",
        ".ssh/x.png",
        "state/x.png",
        "sub/state/x.png",
        str(outside_dir / "outside.png"),
        str(fake_home / "home.png"),
        str(artifact_root / "art.png"),
        "sym_out.png",
        "sym_in.png",
        "sym_dir/outside.png",
        str(add_dir / "sym_add_file.png"),
        str(add_dir / "sym_add_dir" / "outside.png"),
        str(inproc.state / "secret.png"),
        str(claude_cfg / "c.png"),
        str(codex_cfg / "x.png"),
        str(agy_cfg / "a.png"),
        str(secret_dir / "s.png"),
        str(oauth_dir / "o.png"),
        str(env_dir / "e.png"),
    ]
    for case in forbidden_cases:
        status, _, body = inproc.http(f"/api/sessions/writer/image?{urlencode({'path': case})}")
        assert status == 403, f"expected 403 for {case!r}, got {status}: {body!r}"

    # 5. Oversize file (> MAX_IMAGE_BYTES) -> 400 with exact message.
    status, _, body = inproc.http("/api/sessions/writer/image?path=huge.png")
    assert status == 400, (status, body)
    assert json.loads(body)["detail"] == "Image exceeds the size limit"

    with pytest.raises(ArtifactError) as exc:
        artifacts.read_image(str(session_dir), [], inproc.state, "huge.png")
    assert exc.value.status == 400
    assert str(exc.value) == "Image exceeds the size limit"


# =============================================================================
# D9: Frontend Chat linked image rendering and lightbox
# =============================================================================


@needs_node
def test_d9_classify_chat_image_src():
    """D9: classifyChatImageSrc classifies local relative/abs/file://, external http(s), and blocked schemes accurately."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const { classifyChatImageSrc } = sb.loadTs(ARGS.file);
console.log(JSON.stringify({
  rel: classifyChatImageSrc("scratch/plot.png", "worker"),
  dotRel: classifyChatImageSrc("./scratch/plot.png", "worker"),
  abs: classifyChatImageSrc("/abs/dir/plot.png", "worker"),
  fileUrl: classifyChatImageSrc("file:///abs/dir/plot.png", "worker"),
  encodedSession: classifyChatImageSrc("plot.png", "a/b c"),
  https: classifyChatImageSrc("https://example.com/a.png", "worker"),
  http: classifyChatImageSrc("http://example.com/a.png", "worker"),
  js: classifyChatImageSrc("javascript:alert(1)", "worker"),
  data: classifyChatImageSrc("data:image/png;base64,AA", "worker"),
  ftp: classifyChatImageSrc("ftp://x/a.png", "worker"),
  empty: classifyChatImageSrc("", "worker"),
}));
""",
        {"file": str(SRC / "ui" / "markdownImage.ts")},
    )
    assert got["rel"] == {
        "kind": "local",
        "displayPath": "scratch/plot.png",
        "apiUrl": "/api/sessions/worker/image?path=scratch%2Fplot.png",
    }
    assert got["dotRel"] == {
        "kind": "local",
        "displayPath": "./scratch/plot.png",
        "apiUrl": "/api/sessions/worker/image?path=.%2Fscratch%2Fplot.png",
    }
    assert got["abs"] == {
        "kind": "local",
        "displayPath": "/abs/dir/plot.png",
        "apiUrl": "/api/sessions/worker/image?path=%2Fabs%2Fdir%2Fplot.png",
    }
    assert got["fileUrl"] == {
        "kind": "local",
        "displayPath": "/abs/dir/plot.png",
        "apiUrl": "/api/sessions/worker/image?path=%2Fabs%2Fdir%2Fplot.png",
    }
    assert got["encodedSession"] == {
        "kind": "local",
        "displayPath": "plot.png",
        "apiUrl": "/api/sessions/a%2Fb%20c/image?path=plot.png",
    }
    assert got["https"] == {"kind": "external", "url": "https://example.com/a.png"}
    assert got["http"] == {"kind": "external", "url": "http://example.com/a.png"}
    assert got["js"] == {"kind": "blocked", "displayPath": "javascript:alert(1)"}
    assert got["data"] == {"kind": "blocked", "displayPath": "data:image/png;base64,AA"}
    assert got["ftp"] == {"kind": "blocked", "displayPath": "ftp://x/a.png"}
    assert got["empty"] == {"kind": "blocked", "displayPath": ""}


@needs_node
def test_d9_markdown_renderer_chat_images_and_provider_wiring():
    """D9: ChatImagesProvider provides MarkdownImageContext; MarkdownRenderer renders local thumbnails + lightbox + error fallback, external img, blocked fallback, and literal plain mode."""
    chat_images_src = (SRC / "entities" / "sessions" / "ChatImages.tsx").read_text(encoding="utf-8")
    chat_tab_src = (SRC / "entities" / "sessions" / "ChatTab.tsx").read_text(encoding="utf-8")
    agents_tab_src = (SRC / "entities" / "sessions" / "AgentsTab.tsx").read_text(encoding="utf-8")

    assert "MarkdownImageContext" in chat_images_src
    assert "ChatImagesProvider" in chat_tab_src
    assert "ChatImagesProvider" in agents_tab_src

    got = _run_node(
        r"""
let capturedComponents = null;
let capturedUrlTransform = null;
const capturedButtons = [];
const FakeMarkdown = ({ children, components, urlTransform, rehypePlugins }) => {
  capturedComponents = components;
  capturedUrlTransform = urlTransform;
  const src = String(children || "");
  const m = src.match(/!\[([^\]]*)\]\(([^)]*)\)/);
  if (!m) return React.createElement("div", null, src);
  const alt = m[1];
  const raw = m[2];
  const root = {
    type: "root",
    children: [
      {
        type: "element",
        tagName: "img",
        properties: { src: raw, alt },
        position: { start: { offset: m.index }, end: { offset: m.index + m[0].length } },
        children: [],
      },
    ],
  };
  for (const entry of rehypePlugins || []) {
    const fn = Array.isArray(entry) ? entry[0](...entry.slice(1)) : entry();
    if (typeof fn === "function") fn(root);
  }
  const renderNode = (node, idx) => {
    if (!node) return null;
    if (node.type === "text") return node.value;
    if (node.type === "element" && node.tagName === "img") {
      const nodeSrc = String(node.properties?.src ?? "");
      const nodeAlt = String(node.properties?.alt ?? "");
      const finalSrc = urlTransform ? urlTransform(nodeSrc, "src", node) : nodeSrc;
      const Img = (components && components.img) || ((p) => React.createElement("img", p));
      return React.createElement(Img, { key: idx, src: finalSrc, alt: nodeAlt });
    }
    return React.createElement(
      "span",
      { key: idx },
      (node.children || []).map((c, i) => renderNode(c, i)),
    );
  };
  return React.createElement("div", null, root.children.map((n, i) => renderNode(n, i)));
};

const FakeImageButton = (props) => {
  capturedButtons.push(props);
  return React.createElement(
    "button",
    { type: "button", className: "flotilla-chat-image", "aria-label": props.label, "data-src": props.src },
    React.createElement("img", { src: props.src, alt: props.label, loading: "lazy" }),
  );
};

const sb = createTsSandbox({
  mocks: {
    "react-markdown": { __esModule: true, default: FakeMarkdown, defaultUrlTransform: (u) => u },
    "remark-gfm": { __esModule: true, default: () => {} },
    [ARGS.chatImagesFile]: { __esModule: true, ImageButton: FakeImageButton },
  },
});

const { MarkdownImageContext } = sb.loadTs(ARGS.imgFile);
const { MarkdownRenderer } = sb.loadTs(ARGS.mdFile);

const opened = [];
const ctxVal = { sessionName: "worker", openImage: (img) => opened.push(img) };
const renderMd = (text, plain = false) =>
  ReactDOMServer.renderToStaticMarkup(
    React.createElement(
      MarkdownImageContext.Provider,
      { value: ctxVal },
      React.createElement(MarkdownRenderer, { text, plain }),
    ),
  );

const localHtml = renderMd("![Loss curve](scratch/plot.png)");
const hasImgComponent = Boolean(capturedComponents && capturedComponents.img);
const localNoAltHtml = renderMd("![](scratch/plot.png)");
for (const btn of capturedButtons) {
  if (typeof btn.onOpen === "function") btn.onOpen();
}
const extHtml = renderMd("![Logo](https://example.com/a.png)");
const blockedHtml = renderMd("![Bad](javascript:alert(1))");
const plainHtml = renderMd("![Raw](scratch/plot.png)", true);
const plainHasImgComponent = Boolean(capturedComponents && capturedComponents.img);

console.log(JSON.stringify({
  localHtml,
  localNoAltHtml,
  extHtml,
  blockedHtml,
  plainHtml,
  hasImgComponent,
  plainHasImgComponent,
  opened,
  buttonSrcs: capturedButtons.map((b) => b.src),
  buttonHasOnError: capturedButtons.every((b) => typeof b.onError === "function"),
}));
""",
        {
            "imgFile": str(SRC / "ui" / "markdownImage.ts"),
            "mdFile": str(SRC / "ui" / "MarkdownRenderer.tsx"),
            "chatImagesFile": str((SRC / "entities" / "sessions" / "ChatImages.tsx").resolve()),
        },
    )
    assert got["hasImgComponent"] is True
    assert got["plainHasImgComponent"] is False
    expected_url = "/api/sessions/worker/image?path=scratch%2Fplot.png"
    assert got["buttonSrcs"] == [expected_url, expected_url]
    assert got["buttonHasOnError"] is True
    assert got["opened"] == [
        {"key": expected_url, "src": expected_url, "title": "Loss curve (scratch/plot.png)"},
        {"key": expected_url, "src": expected_url, "title": "scratch/plot.png"},
    ]
    assert expected_url in got["localHtml"]
    assert "<button" in got["localHtml"]
    assert '<img src="https://example.com/a.png" alt="Logo"' in got["extHtml"]
    assert "flotilla-chat-image-unavailable" in got["blockedHtml"]
    assert "<img" not in got["blockedHtml"]
    assert "not available" in got["blockedHtml"].lower()
    assert "![Raw](scratch/plot.png)" in got["plainHtml"]
    assert "<img" not in got["plainHtml"]

    # Also verify onError fallback & openImage title contract in MarkdownRenderer.tsx.
    md_src = (SRC / "ui" / "MarkdownRenderer.tsx").read_text(encoding="utf-8")
    assert "flotilla-chat-image-unavailable" in md_src
    assert "onError" in md_src
    assert "openImage" in md_src


# =============================================================================
# D10: Backend running_subagents on GET /api/board
# =============================================================================


def test_d10_board_running_subagents_live_stopped_and_historical(inproc):
    """D10: GET /api/board returns running_subagents combining transcript subagents and runner-reported running ids (with delegate labels), and [] for stopped or historical ?at=."""
    now_dt = datetime.now(UTC)
    t_recent = stamp(now_dt - timedelta(seconds=5))

    # Active subagent transcript for live session.
    _write_claude_transcript(
        inproc.claude_home,
        "sid-live",
        [assistant(t_recent, "m1", [text("working")], usage(10, 10, 0, 0), sid="sid-live")],
    )
    _write_subagent_transcript(
        inproc.claude_home,
        "sid-live",
        "sub-transcript",
        [
            {"type": "user", "timestamp": t_recent, "sessionId": "sid-live", "uuid": "u1", "message": {"role": "user", "content": "spec-writer task"}},
            assistant(t_recent, "sm1", [text("writing")], usage(5, 5, 0, 0), sid="sid-live"),
        ],
    )
    # Stopped session also has a recent transcript, but stopped sessions must report running_subagents == [].
    _write_claude_transcript(
        inproc.claude_home,
        "sid-stop",
        [assistant(t_recent, "m2", [text("stopped")], usage(10, 10, 0, 0), sid="sid-stop")],
    )
    _write_subagent_transcript(
        inproc.claude_home,
        "sid-stop",
        "sub-stopped",
        [
            {"type": "user", "timestamp": t_recent, "sessionId": "sid-stop", "uuid": "u2", "message": {"role": "user", "content": "old task"}},
            assistant(t_recent, "sm2", [text("done")], usage(5, 5, 0, 0), sid="sid-stop"),
        ],
    )

    seed_events(
        inproc,
        [
            _session_event("live", inproc.home, sid="sid-live", stable_id="id-live", ts=stamp(now_dt - timedelta(minutes=5))),
            _session_state_event("live", running=True, status="busy", session_id="sid-live", ts=stamp(now_dt - timedelta(minutes=4))),
            _session_event("stopped", inproc.home, sid="sid-stop", stable_id="id-stop", ts=stamp(now_dt - timedelta(minutes=5))),
            _session_state_event("stopped", running=False, status="idle", session_id="sid-stop", ts=stamp(now_dt - timedelta(minutes=4))),
            {
                "ts": t_recent,
                "type": "delegate_start",
                "id": "del-1",
                "session": "id-live",
                "agent": "antigravity",
                "model": None,
                "access": "full",
                "cwd": str(inproc.home),
                "prompt_head": "review the diff",
            },
        ],
    )
    inproc.start_server()
    asyncio.run(inproc._server.read_transcripts(list(inproc._server.log.board["sessions"])))

    # Simulate runner-reported running subagent ids: one with transcript, one without transcript, and one matching a delegate.
    live_sid = inproc._server.log.session_ids["live"]
    inproc._server.runners[live_sid] = _fake_runner_link(
        inproc._server,
        live_sid,
        busy=True,
        running_subagents=["sub-transcript", "sub-no-transcript", "del-1"],
    )

    board = inproc.board()
    live_subs = board["sessions"]["live"]["running_subagents"]
    by_id = {item["id"]: item["name"] for item in live_subs}
    assert len(live_subs) == len(by_id), f"duplicate ids in running_subagents: {live_subs}"
    assert "sub-transcript" in by_id and by_id["sub-transcript"] == "spec-writer task"
    assert by_id.get("sub-no-transcript") == "sub-no-transcript"
    assert "del-1" in by_id and by_id["del-1"] in ("review the diff", "antigravity")
    agents = {item["id"]: item for item in live_subs}
    assert agents["del-1"]["kind"] == "delegate"
    assert "kind" not in agents["sub-no-transcript"]
    assert agents["sub-transcript"].get("reported", True)
    inproc._server.runners[live_sid].running_subagents = []
    recent = inproc.board()["sessions"]["live"]["running_subagents"]
    assert [item["id"] for item in recent if item.get("kind") == "delegate"] == ["del-1"]
    assert next(item for item in recent if item["id"] == "sub-transcript")["reported"] is False

    # Stopped session -> [].
    assert board["sessions"]["stopped"]["running_subagents"] == []


# =============================================================================
# D11: Frontend subagent cancellation warnings across all controls and callers
# =============================================================================


@needs_node
def test_d11_subagent_cancel_warning_and_operation_modals():
    """D11: subagentCancelWarning formats singular/plural warnings; interrupt, reload, non-hibernated stop, and switchEffort include it in modal effect when non-empty and omit when empty."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const ops = sb.loadTs(ARGS.file);

const captureEffect = (fn) => {
  let captured = null;
  const confirm = { run: (opts) => { captured = opts; return Promise.resolve(); } };
  fn(confirm);
  return captured ? ReactDOMServer.renderToStaticMarkup(React.createElement("div", null, captured.effect)) : "";
};

const one = [{ id: "a1", name: "spec-writer" }];
const two = [{ id: "a1", name: "spec-writer" }, { id: "a2", name: "reviewer" }];
const baseSession = {
  name: "w1",
  screen: "flotilla_w1",
  running: true,
  hibernated: false,
  status: "busy",
  driver: "claude",
  agent: "claude",
  model: "opus",
  effort: "high",
  running_subagents: [],
};
const busySession = { ...baseSession, running_subagents: one };
const delegate = { id: "d2", name: "delegate task", kind: "delegate" };
const recent = { id: "a3", name: "finished task", reported: false };
const mixed = { ...busySession, delegates_running: 1, running_subagents: [...one, delegate, recent] };
const delegatesOnly = { ...mixed, running_subagents: [delegate, recent] };
const harness = sb.loadTs(path.resolve(path.dirname(ARGS.file), "../harness/operations.tsx"));
const batch = [
  { ...busySession, status: "idle" },
  { ...mixed, name: "blocked", status: "idle" },
  { ...busySession, name: "busy" },
  { ...busySession, name: "stopped", running: false, status: "idle" },
];
const hibSession = { ...baseSession, running: false, hibernated: true, running_subagents: one };
const refresh = async () => {};

console.log(JSON.stringify({
  warnUndef: ops.subagentCancelWarning(undefined),
  warnEmpty: ops.subagentCancelWarning([]),
  warnOne: ops.subagentCancelWarning(one),
  warnTwo: ops.subagentCancelWarning(two),
  interruptMissing: captureEffect((c) => ops.interrupt(c, { ...baseSession, running_subagents: undefined }, refresh)),
  interruptEmpty: captureEffect((c) => ops.interrupt(c, baseSession, refresh)),
  interruptBusy: captureEffect((c) => ops.interrupt(c, busySession, refresh)),
  reloadEmpty: captureEffect((c) => ops.reload(c, baseSession, refresh)),
  reloadBusy: captureEffect((c) => ops.reload(c, busySession, refresh)),
  stopEmpty: captureEffect((c) => ops.stop(c, baseSession, refresh)),
  stopBusy: captureEffect((c) => ops.stop(c, busySession, refresh)),
  stopHibernated: captureEffect((c) => ops.stop(c, hibSession, refresh)),
  effortEmpty: captureEffect((c) => ops.switchEffort(c, baseSession, "max", refresh)),
  effortBusy: captureEffect((c) => ops.switchEffort(c, busySession, "max", refresh)),
  interruptMixed: captureEffect((c) => ops.interrupt(c, mixed, refresh)),
  effortMixed: captureEffect((c) => ops.switchEffort(c, mixed, "max", refresh)),
  interruptDelegate: captureEffect((c) => ops.interrupt(c, delegatesOnly, refresh)),
  effortDelegate: captureEffect((c) => ops.switchEffort(c, delegatesOnly, "max", refresh)),
  stopMixed: captureEffect((c) => ops.stop(c, mixed, refresh)),
  reloadMixed: captureEffect((c) => ops.reload(c, mixed, refresh)),
  resume: captureEffect((c) => ops.resume(c, { ...mixed, running: false }, refresh)),
  wake: captureEffect((c) => ops.resume(c, hibSession, refresh)),
  picked: captureEffect((c) => harness.reloadPicked(c, batch, refresh)),
  stale: captureEffect((c) => harness.reloadAllStale(c, batch, refresh)),
}));
""",
        {"file": str(SRC / "entities" / "sessions" / "operations.tsx")},
    )
    warn_one = "This also cancels 1 running subagent (spec-writer), which can't be resumed."
    warn_two = "This also cancels 2 running subagents (spec-writer, reviewer), which can't be resumed."
    assert got["warnUndef"] is None
    assert got["warnEmpty"] is None
    assert got["warnOne"] == warn_one
    assert got["warnTwo"] == warn_two

    for key in ("interruptMixed", "effortMixed", "picked", "stale"):
        assert "1 running subagent (spec-writer)" in got[key]
        assert "delegate task" not in got[key]
    for key in ("stopMixed", "reloadMixed"):
        assert "2 running subagents (spec-writer, delegate task)" in got[key]
        assert "finished task" not in got[key]
    for key in ("resume", "wake", "interruptDelegate", "effortDelegate"):
        assert "running subagent" not in got[key]

    for key in ("interruptMissing", "interruptEmpty", "reloadEmpty", "stopEmpty", "stopHibernated", "effortEmpty"):
        assert "This also cancels" not in got[key], (key, got[key])
        assert "which can't be resumed" not in got[key], (key, got[key])
    for key in ("interruptBusy", "reloadBusy", "stopBusy", "effortBusy"):
        assert "This also cancels 1 running subagent (spec-writer)" in got[key], (key, got[key])


def test_d11_all_callers_pass_running_subagents():
    """D11: SessionActions, ChatComposer, ModelEffort, and QuickSwitcher pass session/running_subagents into interrupt, stop, reload, and switchEffort."""
    actions_src = (SRC / "entities" / "sessions" / "SessionActions.tsx").read_text(encoding="utf-8")
    chat_src = (SRC / "entities" / "sessions" / "chat" / "ChatComposer.tsx").read_text(encoding="utf-8")
    effort_src = (SRC / "entities" / "sessions" / "ModelEffort.tsx").read_text(encoding="utf-8")
    switcher_src = (SRC / "app" / "QuickSwitcher.tsx").read_text(encoding="utf-8")

    assert re.search(r"ops\[id\]\(\s*confirm\s*,\s*session\s*,\s*refresh\s*\)", actions_src)
    for action in ("interrupt", "stop", "reload"):
        assert re.search(rf"\(\s*'{action}'\s*,", actions_src)
    assert re.search(r"interrupt\(\s*confirm\s*,\s*session\s*,", chat_src)
    assert re.search(r"switchEffort\(\s*confirm\s*,\s*session\s*,", effort_src)
    assert re.search(r"command\(\s*'reload-session'[^)]*menu\(\s*'reload'\s*\)", switcher_src)


# =============================================================================
# D12: Remote repo parsing, local checkout discovery, and clone fallback
# =============================================================================


def test_d12_canonical_remote_examples_and_invalid():
    """D12: canonical_remote normalizes ssh/scp/https remote URLs to (host, repo_path) and returns None on invalid/local/unsafe URLs."""
    want = ("gitlab.example.com", "art/tools/index_builder_framework")
    for url in (
        "git@gitlab.example.com:art/tools/index_builder_framework.git",
        "git@gitlab.example.com:art/tools/index_builder_framework",
        "ssh://git@gitlab.example.com/art/tools/index_builder_framework.git",
        "https://gitlab.example.com/art/tools/index_builder_framework",
        "https://gitlab.example.com/art/tools/index_builder_framework.git/",
    ):
        assert canonical_remote(url) == want, url

    for bad in ("", "/local/repo", "./repo", "file:///tmp/repo", "ext::sh -c id", "not-a-url"):
        assert canonical_remote(bad) is None, bad


_HOST_LABEL = st.from_regex(r"[a-z][a-z0-9-]{0,8}[a-z0-9]", fullmatch=True)
_SEG = st.from_regex(r"[a-z0-9][a-z0-9_-]{0,10}", fullmatch=True)


@given(
    host=st.lists(_HOST_LABEL, min_size=2, max_size=3).map(".".join),
    segments=st.lists(_SEG, min_size=2, max_size=4),
)
def test_d12_canonical_remote_property(host, segments):
    """D12 property: all 6 SSH/HTTPS remote URL forms for any valid lowercase host and 2-4 segment repo path produce identical (host, path)."""
    repo_path = "/".join(segments)
    forms = [
        f"git@{host}:{repo_path}",
        f"git@{host}:{repo_path}.git",
        f"ssh://git@{host}/{repo_path}",
        f"ssh://git@{host}/{repo_path}.git",
        f"https://{host}/{repo_path}",
        f"https://{host}/{repo_path}.git",
    ]
    results = [canonical_remote(u) for u in forms]
    assert all(r == (host, repo_path) for r in results), list(zip(forms, results))


def test_d12_parse_remote_repo_and_config_repos_dir(tmp_path, monkeypatch):
    """D12: is_remote_repo_spec, parse_remote_repo (direct URL, FLOTILLA_GIT_BASE_URL, GITLAB_URL, missing config error), and Config.repos_dir."""
    assert is_remote_repo_spec("git@gitlab.example.com:art/tools/demo.git") is True
    assert is_remote_repo_spec("https://gitlab.example.com/art/tools/demo") is True
    assert is_remote_repo_spec("ssh://git@gitlab.example.com/art/tools/demo.git") is True
    assert is_remote_repo_spec("art/tools/demo") is True
    assert is_remote_repo_spec("/abs/path") is False
    assert is_remote_repo_spec("./rel/path") is False
    assert is_remote_repo_spec("~/myrepo") is False
    assert is_remote_repo_spec("file:///tmp/repo") is False

    # Direct URL parses without env vars.
    monkeypatch.delenv("FLOTILLA_GIT_BASE_URL", raising=False)
    monkeypatch.delenv("GITLAB_URL", raising=False)
    assert parse_remote_repo("git@gitlab.example.com:art/tools/demo.git") == (
        "gitlab.example.com",
        "art/tools/demo",
        "git@gitlab.example.com:art/tools/demo.git",
    )

    # Bare GitLab path uses FLOTILLA_GIT_BASE_URL when set.
    monkeypatch.setenv("FLOTILLA_GIT_BASE_URL", "git@git.example.test:")
    host, repo_path, clone_url = parse_remote_repo("art/tools/demo")
    assert (host, repo_path) == ("git.example.test", "art/tools/demo")
    assert "art/tools/demo" in clone_url

    # Bare GitLab path falls back to gitlab_credentials()[0] (GITLAB_URL) using git@<host>:<slug>.git.
    monkeypatch.delenv("FLOTILLA_GIT_BASE_URL", raising=False)
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.test")
    assert parse_remote_repo("art/tools/demo") == (
        "gitlab.example.test",
        "art/tools/demo",
        "git@gitlab.example.test:art/tools/demo.git",
    )

    # When neither FLOTILLA_GIT_BASE_URL nor gitlab_credentials()[0] is available, raises WorktreeError with instructions.
    monkeypatch.delenv("GITLAB_URL", raising=False)
    monkeypatch.setattr(worktrees, "gitlab_credentials", lambda: (None, None), raising=False)
    # Also handle if worktrees imports gitlab_credentials from another module (e.g. git_work):
    from flotilla.lifecycle import git_work

    monkeypatch.setattr(git_work, "gitlab_credentials", lambda: (None, None), raising=False)
    with pytest.raises(WorktreeError) as exc:
        parse_remote_repo("art/tools/demo")
    msg = str(exc.value)
    assert "FLOTILLA_GIT_BASE_URL" in msg or "GITLAB_URL" in msg

    # Config.repos_dir precedence.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    def _cfg(home: Path) -> Config:
        return Config(
            home=home,
            claude_home=tmp_path / "claude_home",
            harness=tmp_path / "harness.md",
            port=0,
            bind="127.0.0.1",
            frontend_dist=tmp_path / "dist",
        )

    monkeypatch.setenv("FLOTILLA_REPOS_DIR", str(tmp_path / "custom-repos"))
    cfg_custom = _cfg(tmp_path / "other")
    assert cfg_custom.repos_dir == (tmp_path / "custom-repos").resolve() or cfg_custom.repos_dir == tmp_path / "custom-repos"

    monkeypatch.delenv("FLOTILLA_REPOS_DIR", raising=False)
    cfg_default_home = _cfg(fake_home / "flotilla")
    assert cfg_default_home.repos_dir == fake_home / "flotilla-repos"

    cfg_other_home = _cfg(tmp_path / "scratch-home")
    assert cfg_other_home.repos_dir == tmp_path / "scratch-home" / "repos"


def test_d12_find_local_checkout_searches_board_repos_dir_and_home(inproc, tmp_path, monkeypatch):
    """D12: find_local_checkout discovers matching origin checkouts in board sessions/worktrees, config.repos_dir, and immediate subdirs of Path.home()."""
    fake_home = tmp_path / "home"
    repos_dir = tmp_path / "repos"
    fake_home.mkdir()
    repos_dir.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("FLOTILLA_REPOS_DIR", str(repos_dir))

    # 1. Board session checkout (even via linked worktree -> returns primary repo).
    repo_board = _init_git_repo(tmp_path / "primary_board", origin="git@git.example.test:org/board-proj.git")
    wt_board = tmp_path / "wt_board"
    _git(repo_board, "worktree", "add", "-q", "-b", "feat", str(wt_board))

    # 2. Checkout under repos_dir.
    repo_cloned = _init_git_repo(
        repos_dir / "git.example.test" / "org" / "cloned-proj",
        origin="https://git.example.test/org/cloned-proj.git",
    )

    # 3. Checkout as immediate subdirectory of Path.home().
    repo_home = _init_git_repo(
        fake_home / "home-proj",
        origin="ssh://git@git.example.test/org/home-proj.git",
    )

    seed_events(inproc, [_session_event("s1", wt_board)])
    inproc.start_server()

    assert asyncio.run(find_local_checkout(inproc._server, "git.example.test", "org/board-proj")) == str(repo_board.resolve())
    assert asyncio.run(find_local_checkout(inproc._server, "git.example.test", "org/cloned-proj")) == str(repo_cloned.resolve())
    assert asyncio.run(find_local_checkout(inproc._server, "git.example.test", "org/home-proj")) == str(repo_home.resolve())
    assert asyncio.run(find_local_checkout(inproc._server, "git.example.test", "org/missing")) is None


def test_d12_resolve_repo_local_reuse_clone_cleanup_and_unsafe_rejection(inproc, tmp_path, monkeypatch):
    """D12: resolve_repo resolves local paths, reuses local checkouts without cloning, clones offline bare repos into repos_dir, cleans partial dirs on failure, rejects unsafe specs, and keeps check_creation side-effect-free."""
    fake_home = tmp_path / "home"
    repos_dir = tmp_path / "repos"
    bare_root = tmp_path / "remotes"
    fake_home.mkdir()
    repos_dir.mkdir()
    bare_root.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("FLOTILLA_REPOS_DIR", str(repos_dir))
    monkeypatch.setenv("FLOTILLA_GIT_BASE_URL", f"file://{bare_root}")

    local_repo = _init_git_repo(fake_home / "local-repo")
    reused_repo = _init_git_repo(
        fake_home / "reused-repo",
        origin="git@unreachable.invalid:team/reused.git",
    )
    _init_bare_repo(bare_root / "team" / "fresh.git", tmp_path / "seed_src")

    inproc.start_server()

    # 1. Local paths: absolute, ~, relative to base_dir.
    assert asyncio.run(resolve_repo(inproc._server, str(local_repo))) == str(local_repo.resolve())
    assert asyncio.run(resolve_repo(inproc._server, "~/local-repo")) == str(local_repo.resolve())
    assert asyncio.run(resolve_repo(inproc._server, "local-repo", base_dir=fake_home)) == str(local_repo.resolve())

    # 2. Existing local checkout matching remote URL is reused without cloning.
    got_reused = asyncio.run(
        resolve_repo(inproc._server, "https://unreachable.invalid/team/reused", allow_clone=True)
    )
    assert got_reused == str(reused_repo.resolve())

    # 3. check_creation remains side-effect-free (does not clone).
    with pytest.raises(WorktreeError):
        asyncio.run(worktrees.check_creation(inproc._server, "wt-check", "team/fresh"))
    assert list(repos_dir.rglob("*")) == []

    # 4. Offline clone fallback clones into repos_dir/<host>/<repo_path>.
    cloned = Path(asyncio.run(resolve_repo(inproc._server, "team/fresh", allow_clone=True)))
    assert cloned.is_relative_to(repos_dir.resolve())
    assert cloned.as_posix().endswith("/team/fresh")
    assert (cloned / "README.md").read_text(encoding="utf-8") == "hello\n"

    # 5. worktrees.create uses resolve_repo(allow_clone=True) and creates a managed worktree.
    _init_bare_repo(bare_root / "team" / "for-wt.git", tmp_path / "seed_wt_src")
    row = asyncio.run(worktrees.create(inproc._server, "wt-remote", "team/for-wt", "session-owner"))
    assert Path(row["path"]).is_dir()
    assert Path(row["repo"]).is_relative_to(repos_dir.resolve())

    # 6. Clone failure removes any newly created partial target dir and raises WorktreeError.
    with pytest.raises(WorktreeError):
        asyncio.run(resolve_repo(inproc._server, "team/does-not-exist", allow_clone=True))
    assert not any(p.name == "does-not-exist" for p in repos_dir.rglob("*"))

    # 7. Unsafe or unrecognized specs raise WorktreeError naming all accepted forms.
    for unsafe in (
        f"file://{bare_root}/team/fresh.git",
        "ext::sh -c id",
        "-u=evil",
        "team/../other",
        "not-a-repo",
    ):
        with pytest.raises(WorktreeError) as exc:
            asyncio.run(resolve_repo(inproc._server, unsafe, allow_clone=True))
        msg = str(exc.value).lower()
        assert "local" in msg and ("gitlab" in msg or "group/project" in msg) and ("git@" in msg or "https://" in msg), (
            unsafe,
            str(exc.value),
        )


def test_d12_post_sessions_and_cli_preserve_remote_repo_specs(inproc, tmp_path, monkeypatch):
    """D12: POST /api/sessions passes row['repo'] verbatim to server.new; cli.new_request preserves remote URLs and GitLab paths while expanding local paths."""
    inproc.start_server()
    captured: list[str | None] = []

    async def fake_new(name, dir, prompt, model=None, effort=None, speaks=None, repo=None, role=None, driver="claude", **kw):
        captured.append(repo)
        return 0, "ok"

    monkeypatch.setattr(inproc._server, "new", fake_new)
    status, _, body = inproc.post_json(
        "/api/sessions",
        {
            "sessions": [
                {"name": "s-slug", "driver": "claude", "repo": "art/tools/demo"},
                {"name": "s-ssh", "driver": "claude", "repo": "git@gitlab.example.com:art/tools/demo.git"},
            ]
        },
    )
    assert status == 200, body
    assert captured == ["art/tools/demo", "git@gitlab.example.com:art/tools/demo.git"]

    # cli.new_request passes remote URLs and GitLab paths verbatim, while expanding local paths.
    local_dir = tmp_path / "existing-repo"
    local_dir.mkdir()
    monkeypatch.chdir(tmp_path)

    for remote_spec in (
        "art/tools/demo",
        "git@gitlab.example.com:art/tools/demo.git",
        "https://gitlab.example.com/art/tools/demo",
        "ssh://git@gitlab.example.com/art/tools/demo.git",
    ):
        req = cli.new_request("w1", {"--repo": remote_spec})
        assert isinstance(req, dict)
        assert req["repo"] == remote_spec, remote_spec

    assert cli.new_request("w1", {"--repo": "./existing-repo"})["repo"] == str(local_dir)
    assert cli.new_request("w1", {"--repo": "existing-repo"})["repo"] == str(local_dir)
    assert cli.new_request("w1", {"--repo": str(local_dir)})["repo"] == str(local_dir)


# =============================================================================
# D13: New Sessions dialog: repo hint and default effort display
# =============================================================================


def test_d13_default_efforts_and_board_field(inproc, tmp_path, monkeypatch):
    """D13: default_efforts reads Claude settings.json and Codex config.toml with valid allowlist and fallbacks, and GET /api/board exposes default_efforts."""
    claude_dir = tmp_path / "claude_cfg"
    codex_dir = tmp_path / "codex_cfg"
    claude_dir.mkdir()
    codex_dir.mkdir()

    # Missing files -> defaults ("high", "medium").
    assert default_efforts(claude_dir, codex_dir) == {"claude": "high", "codex": "medium"}

    # Valid configured values.
    (claude_dir / "settings.json").write_text(json.dumps({"effortLevel": "xhigh"}), encoding="utf-8")
    (codex_dir / "config.toml").write_text('model_reasoning_effort = "high"\n', encoding="utf-8")
    assert default_efforts(claude_dir, codex_dir) == {"claude": "xhigh", "codex": "high"}

    # Invalid / unrecognized values fall back cleanly.
    (claude_dir / "settings.json").write_text(json.dumps({"effortLevel": "turbo"}), encoding="utf-8")
    (codex_dir / "config.toml").write_text('model_reasoning_effort = "extreme"\n', encoding="utf-8")
    assert default_efforts(claude_dir, codex_dir) == {"claude": "high", "codex": "medium"}

    # Malformed files fall back cleanly.
    (claude_dir / "settings.json").write_text("{not json", encoding="utf-8")
    (codex_dir / "config.toml").write_text("= bad toml [", encoding="utf-8")
    assert default_efforts(claude_dir, codex_dir) == {"claude": "high", "codex": "medium"}

    # GET /api/board exposes default_efforts honoring CLAUDE_CONFIG_DIR / claude_home and CODEX_HOME.
    (inproc.claude_home / "settings.json").write_text(json.dumps({"effortLevel": "max"}), encoding="utf-8")
    (codex_dir / "config.toml").write_text('model_reasoning_effort = "low"\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(inproc.claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    inproc.start_server()

    board = inproc.board()
    assert board["default_efforts"] == {"claude": "max", "codex": "low"}


@needs_node
def test_d13_default_effort_placeholder_all_cases():
    """D13: defaultEffortPlaceholder formats Claude (non-haiku & haiku), Codex, and Antigravity default effort placeholders."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const { defaultEffortPlaceholder } = sb.loadTs(ARGS.file);
console.log(JSON.stringify({
  claudeOpusHigh: defaultEffortPlaceholder("claude", "opus", undefined, { claude: "high" }),
  claudeOpusXhigh: defaultEffortPlaceholder("claude", "opus", undefined, { claude: "xhigh" }),
  claudeHaiku: defaultEffortPlaceholder("claude", "haiku", undefined, { claude: "high" }),
  claudeHaikuFull: defaultEffortPlaceholder("claude", "claude-haiku-5-5", undefined, { claude: "xhigh" }),
  codexDefault: defaultEffortPlaceholder("codex", "", undefined, { codex: "medium" }),
  codexModel: defaultEffortPlaceholder("codex", "gpt-6.2-sol", undefined, { codex: "high" }),
  agyCatalogDefault: defaultEffortPlaceholder(
    "antigravity",
    "",
    { models: [{ id: "gemini-4-neon-high", name: "Gemini 4 Neon" }], default: "gemini-4-neon-high" },
    undefined,
  ),
  agyExplicitModel: defaultEffortPlaceholder("antigravity", "claude-opus-5-5-medium", undefined, undefined),
}));
""",
        {"file": str(SRC / "entities" / "sessions" / "modelEffort.ts")},
    )
    assert got == {
        "claudeOpusHigh": "default (high)",
        "claudeOpusXhigh": "default (xhigh)",
        "claudeHaiku": "default",
        "claudeHaikuFull": "default",
        "codexDefault": "default (medium)",
        "codexModel": "default (high)",
        "agyCatalogDefault": "default (high)",
        "agyExplicitModel": "default (medium)",
    }


def test_d13_new_sessions_dialog_wiring_and_repo_hint():
    """D13: NewSessionsProvider passes defaultEfforts; NewSessionsDialog enables Effort for claude & codex with defaultEffortPlaceholder and documents all 3 repo forms."""
    provider_src = (SRC / "entities" / "sessions" / "newSessions.tsx").read_text(encoding="utf-8")
    dialog_src = (SRC / "entities" / "sessions" / "NewSessionsDialog.tsx").read_text(encoding="utf-8")

    assert re.search(r"defaultEfforts=\{board\.data\?\.default_efforts\}", provider_src)
    assert "defaultEfforts" in dialog_src
    assert "defaultEffortPlaceholder(" in dialog_src
    # Effort select shown via driver set_effort capability (true for claude and codex).
    assert "set_effort" in dialog_src
    from flotilla.drivers import DRIVERS
    assert DRIVERS["claude"].capabilities()["set_effort"] is True
    assert DRIVERS["codex"].capabilities()["set_effort"] is True
    # Repo field placeholder/tooltip documents local folder, GitLab path (group/project), and git@ / https:// URL.
    assert "group/project" in dialog_src
    assert "git@" in dialog_src and "https://" in dialog_src
    assert re.search(r"local|folder|path", dialog_src, re.IGNORECASE)
