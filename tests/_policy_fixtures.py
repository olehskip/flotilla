"""Build isolated policy sessions, runner links and React rendering environments."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from codex_fake import client_replies as codex_client_replies
from codex_fake import codex_op
from conftest import REPO
from node_runner import run_node_eval
from test_auto_reload import (
    W1,
    W2,
    A,
    B,
    _fake_link,
    _make_server,
    _session_new,
    _session_state,
    _ts,
)

from flotilla.coordination.messages import epoch

FRONTEND = REPO / "frontend"
M1 = "id-mgr1"
M2 = "id-mgr2"


@contextmanager
def policy_server(tmp_path, events, prefix):
    """Clean up the short socket path even if a policy assertion fails."""
    server, home = _make_server(tmp_path, events, prefix=prefix)
    try:
        yield server
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _conv_id(name, sid):
    """Derive the conversation ID used by both session events and runner sockets."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{name}-{sid}"))


def _session_event(
    name: str,
    sid: str,
    *,
    role: str = "worker",
    kind: str = "sdk",
    driver: str = "claude",
    folder: str = "/tmp/work",
    running: bool = True,
    hibernated: bool = False,
    isolated: bool = False,
    started_by: dict | None = None,
    capabilities: dict | None = None,
    sec: int = 1,
) -> list[dict]:
    """Seed a deterministic conversation and its initial runner state."""
    conv_id = _conv_id(name, sid)
    ev_new: dict = {
        "type": "session_new",
        "name": name,
        "id": sid,
        "agent": driver,
        "kind": kind,
        "driver": driver,
        "role": role,
        "screen": f"flotilla_{name}",
        "dir": folder,
        "session_id": conv_id,
        "ts": _ts(sec),
    }
    if isolated:
        ev_new["isolated"] = True
    if started_by is not None:
        ev_new["started_by"] = started_by
    if capabilities is not None:
        ev_new["capabilities"] = capabilities
    ev_state: dict = {
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": "idle" if running else "stopped",
        "session_id": conv_id,
        "cwd": folder,
        "ts": _ts(sec + 1),
    }
    out = [ev_new, ev_state]
    if hibernated:
        out.append(
            {
                "type": "session_hibernated",
                "session": sid,
                "hibernated": True,
                "reason": "idle",
                "ts": _ts(sec + 2),
            }
        )
    return out


def peer_message(mid, sender, target, kind, text, ts):
    """Build an open peer message requiring a reply."""
    return {
        "type": "message",
        "via": "flotilla",
        "id": mid,
        "from": sender,
        "to": target,
        "kind": kind,
        "card": None,
        "re": None,
        "text": text,
        "delivery": "peer",
        "reply_required": True,
        "ts": ts,
    }


def queued_peer(mid, kind, text, ts, *, re=None, reply_required=None):
    """Keep the legacy absent reply flag distinct from an explicit False."""
    event = {
        "type": "peer_queued",
        "id": mid,
        "session": W1,
        "from": "w2",
        "to": "w1",
        "kind": kind,
        "card": None,
        "re": re,
        "text": text,
        "ts": ts,
    }
    if reply_required is not None:
        event["reply_required"] = reply_required
    return event


def routed_question(qid, question, options, mid, ts, *, multi=False):
    """Route a worker question to the manager through the specified peer message."""
    return {
        "type": "user_question",
        "id": qid,
        "session": W1,
        "question": question,
        "options": options,
        "multi": multi,
        "routed_to": M1,
        "routed_to_name": "mgr",
        "routed_message_id": mid,
        "ts": ts,
    }


CODEX_FULL_STARTUP_PERMISSIONS = {
    "approvalPolicy": "never",
    "sandbox": {"type": "dangerFullAccess"},
}
CODEX_CHILD_COMMAND = {
    "threadId": "native-child-thread",
    "turnId": "native-child-turn",
    "itemId": "cmd-1",
    "command": "echo hi",
}


def _codex_permission_events(events):
    """Return permission questions sent to the runner listener."""
    return [event for event in events if event.get("type") == "question" and event.get("kind") == "permission"]


async def _codex_approval(
    env, thread_id, events, params, *, method="item/commandExecution/requestApproval", request_id=71
):
    """Send a native wire request and wait for a reply or question."""
    from test_agy_permission_prompts import _wait_async

    await asyncio.to_thread(
        codex_op,
        env,
        thread_id,
        {"op": "server_request", "id": request_id, "method": method, "params": params},
    )
    await _wait_async(lambda: codex_client_replies(env, req_id=request_id) or _codex_permission_events(events))
    return codex_client_replies(env, req_id=request_id), _codex_permission_events(events)


def _make_worktrees(tmp_path: Path) -> tuple[Path, Path]:
    """Create distinct sibling worktree roots."""
    wt = tmp_path / "wt"
    alpha = wt / "alpha"
    beta = wt / "beta"
    alpha.mkdir(parents=True, exist_ok=True)
    beta.mkdir(parents=True, exist_ok=True)
    return alpha, beta


def _siblings(alpha: Path, beta: Path, *, beta_running: bool = True) -> list[dict]:
    """Describe both worktrees as sibling sessions."""
    return [
        {"id": "s1", "name": "alpha", "cwd": str(alpha), "running": True},
        {"id": "s2", "name": "beta", "cwd": str(beta), "running": beta_running},
    ]


def _evaluate(alpha, beta, tool, tool_input, **kwargs):
    """Evaluate a tool call made by alpha with beta as its active sibling."""
    from flotilla.safety import guardrails

    return guardrails.evaluate_tool_call(
        tool=tool,
        tool_input=tool_input,
        cwd=str(alpha),
        caller_id="s1",
        caller_cwd=str(alpha),
        siblings=_siblings(alpha, beta),
        **kwargs,
    )


def _assert_cross_write(match, target="beta"):
    """Check both the rule and the specific worktree that matched."""
    assert match is not None
    assert match.rule == "cross_worktree_write"
    assert match.detail["target_session"] == target


def _record_runner_calls(monkeypatch, reply, *modules):
    """Record each request and simulate the given runner response."""
    calls = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        calls.append(request)
        return reply

    for mod in modules:
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)
    return calls


def _running_delegates(server, tmp_path, monkeypatch, ids, *, prompt=None, seq=1):
    """Seed running delegates with a connected caller and a waiter for the first turn."""

    from test_starred import add_session

    board_id, sid = add_session(server, tmp_path, "caller", running=True, status="idle")
    link = SimpleNamespace(connected=True, input_queue=[], running_delegates=ids)
    monkeypatch.setattr(server, "link", lambda n: link if n == "caller" else None)
    for did in ids:
        server.log.append(
            {
                "type": "delegate_start",
                "id": did,
                "session": board_id,
                "agent": "antigravity",
                "model": None,
                "access": "full",
                "cwd": str(tmp_path / "caller"),
                "prompt_head": prompt or f"task {did}",
            }
        )
    waiter = asyncio.Event()
    server.delegate_waiters["d1"] = waiter
    server.delegate_turn_seqs["d1"] = seq
    return sid, link, waiter


def _perm_tool_params(
    tool_name: str,
    tool_kind: str,
    raw_input: dict | None = None,
    locations: list[dict] | None = None,
    acp_sid: str = "acp-1",
    tc_id: str = "tc-read",
    title: str | None = None,
) -> dict:
    """Build a pending ACP permission with optional tool locations."""
    tc: dict = {
        "toolCallId": tc_id,
        "name": tool_name,
        "title": tool_name if title is None else title,
        "kind": tool_kind,
        "status": "pending",
        "rawInput": raw_input or {},
    }
    if locations is not None:
        tc["locations"] = locations
    return {
        "sessionId": acp_sid,
        "toolCall": tc,
        "options": [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
        ],
    }


def _cc_link(
    idle_since: float | None,
    *,
    last_turn_end_mono: float | None = None,
    connected: bool = True,
    busy: bool = False,
    phase: str = "idle",
    questions_map: dict | None = None,
    context: dict | None = None,
    hibernate_safe: bool = True,
    session_id: str = "conv-1",
) -> SimpleNamespace:
    """Build a RunnerLink stand-in with all attributes read by cold_cache, board(), doing(), auto_reload, and auto_hibernate."""
    link = _fake_link(
        idle_since if idle_since is not None else 0.0,
        connected=connected,
        busy=busy,
        phase=phase,
        session_id=session_id,
    )
    link.idle_since = idle_since
    link.last_turn_end_mono = last_turn_end_mono
    link.questions = dict(questions_map or {})
    link.context = context
    link.detail = None
    link.model = None
    link.effort = None
    link.add_dirs = None
    link.movable_tools = []
    link.hibernate_safe = hibernate_safe
    link.input_queue = []
    link.last_error = None
    link.rate_limits = {}
    link.compact_context = None
    link.stop_for_compact = False
    link.native_auto_compact = None
    link.capabilities = None
    return link


def _stub_poll(monkeypatch, server) -> None:
    """Patch server.poll to an async no-op so in-process tests do not inspect live screens."""

    async def no_poll():
        return None

    monkeypatch.setattr(server, "poll", no_poll)


@contextmanager
def cold_guarded_server(
    tmp_path: Path,
    monkeypatch,
    *,
    guard_enabled: bool = True,
    min_tokens: int = 50_000,
    idle_seconds: int = 300,
    context_used: int = 120_000,
    actual_idle: float = 420.0,
    with_peer_w2: bool = True,
    extra_events: list[dict] | None = None,
):
    """Create an isolated Server with a running, idle, cold, high-context SDK session w1 (and optional peer w2)."""
    now_mono = 5000.0
    now_epoch = epoch("2026-12-25T10:30:00.000Z")
    events: list[dict] = [
        {"type": "serve_revision", "commit": B, "code_commit": B, "ts": _ts(0)},
        _session_new(name="w1", sid=W1, conv_id="conv-1", driver="claude", sec=1),
        _session_state(name="w1", conv_id="conv-1", running=True, status="idle", sec=2),
        {"type": "runner_revision", "session": W1, "commit": A, "code_commit": A, "ts": _ts(3)},
        {"type": "setting", "key": "cold_cache_guard", "value": guard_enabled, "ts": _ts(4)},
        {"type": "setting", "key": "cold_cache_min_tokens", "value": min_tokens, "ts": _ts(5)},
        {"type": "setting", "key": "cold_cache_idle_seconds", "value": idle_seconds, "ts": _ts(6)},
    ]
    if with_peer_w2:
        events.extend(
            [
                _session_new(name="w2", sid=W2, conv_id="conv-2", driver="claude", sec=7),
                _session_state(name="w2", conv_id="conv-2", running=True, status="idle", sec=8),
            ]
        )
    if extra_events:
        events.extend(extra_events)

    with policy_server(tmp_path, events, "cc-") as server:
        if with_peer_w2:
            (server.config.home / "graph.json").write_text(json.dumps({"edges": [["w1", "w2"]]}))

        link1 = _cc_link(
            idle_since=now_mono - actual_idle,
            last_turn_end_mono=now_mono - actual_idle,
            context={"used": context_used, "window": 200_000, "pct": int(context_used * 100 / 200_000)},
            session_id="conv-1",
        )
        link2 = _cc_link(
            idle_since=now_mono - 10.0,
            last_turn_end_mono=now_mono - 10.0,
            context={"used": 10_000, "window": 200_000, "pct": 5},
            session_id="conv-2",
        )
        links = {"w1": link1, "w2": link2}
        monkeypatch.setattr(server, "link", lambda name: links.get(name))
        monkeypatch.setattr(time, "monotonic", lambda: now_mono)
        monkeypatch.setattr(time, "time", lambda: now_epoch)
        _stub_poll(monkeypatch, server)
        yield server, links, now_mono, now_epoch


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


SSR_HARNESS = r"""
const cache = suite === "cache";
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const React = require("react");
const ReactDOMServer = require("react-dom/server");

function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base, base + ".ts", base + ".tsx", ...(cache ? [base + ".js"] : []), path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function makeAntdStub(onButton) {
  const h = React.createElement;
  const Wrap = (tag = "div") => ({ children, title, extra, message, description, ...rest }) =>
    h(tag, cache ? { className: rest.className, "aria-label": rest["aria-label"] } : {}, title || null, extra || null, message || null, description || null, children);
  const Tag = ({ children, color }) => h("span", { "data-tag": color || "" }, children);
  const Button = ({ children, disabled, htmlType }) =>
    h("button", { type: htmlType || "button", disabled: Boolean(disabled) }, children);
  const Checkbox = ({ children, checked, disabled, ...rest }) =>
    h("label", {}, h("input", { type: "checkbox", checked: Boolean(checked), disabled: Boolean(disabled), "aria-label": rest["aria-label"], readOnly: true }), children);
  Checkbox.Group = ({ children, options }) =>
    h("div", { role: "group" }, children, Array.isArray(options) ? options.map((o, i) => h("label", { key: String(o.value ?? o ?? i) }, o.label ?? String(o))) : null);
  const Switch = ({ checked, disabled, ...rest }) =>
    h("input", { type: "checkbox", role: "switch", checked: Boolean(checked), disabled: Boolean(disabled), "aria-label": rest["aria-label"], readOnly: true });
  const Alert = ({ message, title, description, children }) =>
    h("div", { role: "alert" }, title || null, message || null, description || null, children);
  const Badge = ({ children, count }) => h("span", { "data-badge": String(count ?? 0) }, children);
  const Drawer = ({ open = true, title, extra, children }) =>
    open ? h("aside", { role: "dialog" }, title || null, extra || null, children) : null;
  const Card = ({ title, extra, children }) =>
    h("section", { "data-card": "true" }, title ? h("header", {}, title, extra) : extra, children);
  const Modal = ({ open = true, title, children, footer }) =>
    open ? h("div", { role: "dialog" }, title ? h("h2", {}, title) : null, children, footer || null) : null;
  const Select = ({ options = [], value, placeholder, ...rest }) =>
    h("select", { "aria-label": rest["aria-label"] || placeholder || "", value: value ?? "", readOnly: true },
      options.map((o, i) => h("option", { key: String(o.value ?? i), value: String(o.value ?? "") }, o.label ?? o.value)));
  const Radio = ({ children, value }) => h("label", { "data-radio": String(value ?? "") }, children);
  Radio.Group = ({ children, options, value, ...rest }) =>
    h("div", { role: "radiogroup", "aria-label": rest["aria-label"] || "" },
      children,
      Array.isArray(options) ? options.map((o, i) => h("label", { key: String(o.value ?? i) }, o.label ?? String(o.value))) : null);
  Radio.Button = ({ children, value }) => h("button", { "data-radio-btn": String(value ?? "") }, children);
  const Tabs = ({ items = [] }) =>
    h("div", { role: "tablist" }, items.map((it, i) => h("div", { key: String(it.key ?? i) }, it.label, it.children)));
  const Typography = {
    Text: ({ children }) => h("span", {}, children),
    Paragraph: ({ children }) => h("p", {}, children),
    Title: ({ children }) => h("h3", {}, children),
    Link: ({ children }) => h("a", {}, children),
  };
  const Descriptions = ({ title, children, items }) =>
    h("div", { "data-descriptions": "true" },
      title ? h("h4", {}, title) : null,
      children,
      Array.isArray(items) ? items.map((it, i) => h("div", { key: String(it.key ?? i) }, it.label, it.children)) : null);
  Descriptions.Item = ({ label, children }) => h("div", { "data-desc-item": "true" }, h("span", {}, label), children);
  const Input = ({ placeholder, value, ...rest }) =>
    h("input", { placeholder, value: value ?? "", "aria-label": rest["aria-label"], readOnly: true });
  Input.TextArea = ({ placeholder, value, ...rest }) =>
    h("textarea", { placeholder, value: value ?? "", "aria-label": rest["aria-label"], readOnly: true });
  Input.Password = ({ placeholder, value, ...rest }) =>
    h("input", { type: "password", placeholder, value: value ?? "", "aria-label": rest["aria-label"], readOnly: true });
  const InputNumber = ({ value, ...rest }) =>
    h("input", { type: "number", value: value ?? "", "aria-label": rest["aria-label"], readOnly: true });
  const AutoComplete = ({ value, placeholder }) => h("input", { value: value ?? "", placeholder, readOnly: true });
  const Tooltip = ({ title, children }) => h("span", { title: typeof title === "string" ? title : "" }, children);
  const Table = ({ columns = [], dataSource = [], locale }) => {
    if (!dataSource.length && locale && locale.emptyText) return h("div", {}, locale.emptyText);
    return h("table", {},
      h("thead", {}, h("tr", {}, columns.map((c, i) => h("th", { key: String(c.key ?? c.dataIndex ?? i) }, typeof c.title === "function" ? c.title() : c.title)))),
      h("tbody", {}, dataSource.map((row, ri) =>
        h("tr", { key: String(row.id ?? row.path ?? ri) },
          columns.map((c, ci) => {
            const val = c.dataIndex ? row[c.dataIndex] : undefined;
            const cell = typeof c.render === "function" ? c.render(val, row, ri) : val;
            return h("td", { key: String(c.key ?? c.dataIndex ?? ci) }, cell);
          })))));
  };
  if (cache) {
    delete Checkbox.Group;
    delete Input.Password;
    const Tag = ({ children, color, className }) => h("span", { "data-tag": color || "", className }, children);
    const Button = ({ children, disabled, htmlType, onClick, ...rest }) => {
      if (typeof onButton === "function") onButton({ children, onClick, disabled, ariaLabel: rest["aria-label"] });
      return h("button", { type: htmlType || "button", disabled: Boolean(disabled), onClick, "aria-label": rest["aria-label"] }, children);
    };
    const Tooltip = ({ title, children }) =>
      h("span", { "data-has-tooltip": "1" }, h("span", { "data-tooltip-title": "1" }, title), children);
    const base = {
      Alert: Wrap("div"), Badge: Wrap("span"), Button, Card: Wrap("section"), Checkbox, Collapse: Wrap("div"),
      Descriptions, Divider: () => h("hr"), Empty: ({ description }) => h("div", {}, description || "Empty"),
      Flex: Wrap("div"), Input, InputNumber, Modal, Progress: () => h("div", { "data-progress": "1" }),
      Radio, Select: Wrap("select"), Space: Wrap("div"), Spin: Wrap("div"), Switch, Tag, Tooltip, Typography,
      theme: { useToken: () => ({ token: { colorError: "red", colorWarning: "orange", colorPrimary: "blue", colorTextQuaternary: "gray" } }) },
    };
    return proxyComponents(base, Wrap);
  }
  const base = {
    Alert, AutoComplete, Badge, Button, Card, Checkbox, Descriptions, Divider: () => h("hr"),
    Drawer, Empty: ({ description }) => h("div", {}, description || "Empty"),
    Flex: Wrap("div"), Input, InputNumber, Modal, Radio, Select, Space: Wrap("div"),
    Spin: Wrap("div"), Switch, Tabs, Tag, Tooltip, Typography,
  };
  if (suite === "question") {
    delete base.Badge;
    delete base.Drawer;
    delete base.Tabs;
    delete Checkbox.Group;
    delete Input.Password;
    base.Table = Table;
  }
  return proxyComponents(base, Wrap);
}

function proxyComponents(base, Wrap) {
  return new Proxy(base, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return Wrap("div");
    },
  });
}

function makeBoardUiStub(opts = {}) {
  const h = React.createElement;
  const Wrap = ({ title, subtitle, extra, actions, toolbar, children }) =>
    h("div", {}, title || null, subtitle || null, extra || null, actions || null, toolbar || null, children);
  let resourceCall = 0;
  return {
    PageHeading: Wrap,
    ResourceStatus: () => null,
    TableEmpty: ({ description, children }) => h("div", {}, description || children || "Empty"),
    TableSection: Wrap,
    LiveStatus: () => null,
    GroupSwitch: Wrap,
    EmptyState: Wrap,
    ...(suite === "question" ? {} : { EmptyValue: ({ children }) => h("span", {}, cache ? children : "-") }),
    formatTimestamp: (ts) => String(ts || ""),
    orEmpty: (v) => v ?? "",
    usePopupsOpen: () => false,
    usePolling: () => ({ refresh: () => {}, settled: () => Promise.resolve(), lastOk: null, error: null }),
    useNow: () => opts.now ?? Date.parse("2026-12-25T10:10:00.000Z"),
    useAction: () => cache ? ({
      run: async (a, b) => {
        const fn = typeof b === "function" ? b : typeof a === "function" ? a : a && typeof a.run === "function" ? a.run : null;
        if (fn) await fn(new AbortController().signal);
        return { status: "ok" };
      },
      pending: () => false,
      busy: () => false,
      error: () => null,
      clearError: () => {},
    }) : ({
      run: async () => ({ status: "ok" }),
      pending: () => false,
      error: () => null,
      clearError: () => {},
    }),
    useConfirmAction: () => ({
      run: async () => ({ status: "ok" }),
      pending: () => false,
      error: () => null,
      clearError: () => {},
    }),
    useResource: () => {
      const data = Array.isArray(opts.resourceSequence)
        ? opts.resourceSequence[resourceCall++ % opts.resourceSequence.length]
        : (opts.resourceData ?? null);
      return {
        data,
        loading: false,
        error: null,
        load: async () => {},
        setData: () => {},
      };
    },
    useTableProps: () => ({}),
  };
}

function makeLoader({ fetchImpl, boardUiOpts = {}, moduleMocks = {}, localStorageImpl, onButton, forceBoolStateTrue = false } = {}) {
  const loaded = new Map();
  const antd = makeAntdStub(onButton);
  const boardUi = makeBoardUiStub(boardUiOpts);
  const iconStub = new Proxy({}, { get: (_t, p) => (p === "__esModule" ? true : () => null) });
  const storage = localStorageImpl || (() => {
    const m = new Map();
    return {
      getItem: (k) => (m.has(k) ? m.get(k) : null),
      setItem: (k, v) => { m.set(k, String(v)); },
      removeItem: (k) => { m.delete(k); },
      clear: () => { m.clear(); },
    };
  })();
  const fakeWindow = {
    location: { pathname: "/", search: "", hash: "", origin: "http://localhost" },
    localStorage: storage,
    sessionStorage: storage,
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {}, addListener: () => {}, removeListener: () => {} }),
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => true,
    innerWidth: 1280,
  };
  const fakeDocument = {
    visibilityState: "visible",
    ...(suite === "approval" ? { title: "flotilla" } : {}),
    addEventListener: () => {},
    removeEventListener: () => {},
    querySelector: () => null,
  };
  const ctx = {
    console, Buffer, Date, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean,
    Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp, URL, URLSearchParams,
    AbortController, AbortSignal, setTimeout, clearTimeout, setInterval: () => ({ unref() {} }),
    clearInterval: () => {}, setImmediate, TextEncoder, TextDecoder, structuredClone,
    window: fakeWindow, document: fakeDocument, location: fakeWindow.location,
    localStorage: storage, sessionStorage: storage, navigator: { userAgent: "node" },
    fetch: fetchImpl || (async () => ({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({}), text: async () => "{}" })),
    __FLOTILLA_VERSION__: { build: "test", commit: "test" },
  };
  ctx.globalThis = ctx;

  function loadModule(abs) {
    for (const [suffix, mockExports] of Object.entries(moduleMocks)) {
      if (abs.endsWith(suffix)) return mockExports;
    }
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
    const reactShim = {
      ...React,
      useSyncExternalStore: (sub, getSnap, getServerSnap) =>
        React.useSyncExternalStore(sub, getSnap, getServerSnap || getSnap),
      ...(forceBoolStateTrue
        ? { useState: (init) => React.useState(init === false ? true : init) }
        : {}),
    };
    reactShim.default = reactShim;
    const req = (id) => {
      if (id === "react") return reactShim;
      if (id === "react/jsx-runtime") return require(id);
      if (id === "antd" || id.startsWith("antd/")) return antd;
      if (id === "@ant-design/icons") return iconStub;
      if (id === "#board-ui") return boardUi;
      if (id.endsWith(".css")) return {};
      if (id.startsWith(".")) return loadModule(resolveFile(path.dirname(abs), id));
      return require(id);
    };
    vm.runInNewContext(outputText, { ...ctx, exports: mod.exports, module: mod, require: req });
    return mod.exports;
  }
  if (cache) boardUi.liveStatusOf = loadModule(path.join(FRONTEND, "src/ui/board/status.tsx")).liveStatusOf;
  return loadModule;
}
"""


def run_ssr_node(suite: str, body: str, args: dict | None = None):
    """Run an isolated React render with the suite’s component mocks."""
    assert NODE_CWD is not None
    script = (
        f"const suite = {json.dumps(suite)};\n"
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n" + SSR_HARNESS + "\nreturn (async () => {\n" + body + "\n})();\n"
    )
    proc = run_node_eval(script, NODE_CWD if suite == "cache" else FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"node produced no output:\nSTDERR:\n{proc.stderr}"
    return json.loads(lines[-1])
