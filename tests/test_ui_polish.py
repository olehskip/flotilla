"""Tests for specs/ui-polish.md (D1-D16): right-side panel, fast searchable narrow Git panel,
override pills inside Details, collapsible desktop Chat search, unified 700px Settings modal,
action-capable Cmd+K palette, line-numbered Edit/Write diffs, hidden empty tool Result boxes,
hidden non-blocked agy_individual_quota, transparent nav track, LiveDot, split Model+Effort,
and device-local tab strip toggle.
"""

from __future__ import annotations

import json
import re
import shutil
import string
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from board_fixtures import at, tool_use
from conftest import REPO
from ctl_fixtures import assistant, result
from hypothesis import given
from hypothesis import strategies as st
from support.frontend_harness import FRONTEND, SSR_IMPORTS, needs_node, run_js
from support.frontend_harness import css_blocks as _css_rules
from test_session_git_work import T0, commit, git, repository, run
from test_session_side_scroll import css_rules

from flotilla.lifecycle.chat import (
    DIFF_LINE_CHARS,
    DIFF_MAX_LINES,
    ChatReader,
    structured_patch_diff,
    tool_diff,
)
from flotilla.lifecycle.git_work import GitLab, observed_git, read_pass

SRC = FRONTEND / "src"
STYLES_CSS = SRC / "styles.css"
PANEL_UI_DOC = FRONTEND / "docs" / "panel-ui.md"
API_DOC = REPO / "docs" / "api.md"


SIDE_PANEL_PREFS_TS = SRC / "entities" / "sessions" / "sidePanelPrefs.ts"
DOING_PREFS_TS = SRC / "entities" / "sessions" / "doingPrefs.ts"
GIT_FILTER_TS = SRC / "entities" / "sessions" / "gitFilter.ts"
GIT_TAB_TSX = SRC / "entities" / "sessions" / "GitTab.tsx"
SESSION_SETTINGS_TS = SRC / "entities" / "sessions" / "sessionSettings.ts"
SESSION_SETTINGS_DIALOG_TSX = SRC / "entities" / "sessions" / "SessionSettingsDialog.tsx"
SESSION_ACTIONS_TSX = SRC / "entities" / "sessions" / "SessionActions.tsx"
SESSION_VIEW_TSX = SRC / "entities" / "sessions" / "SessionView.tsx"
VIEW_DIR = SESSION_VIEW_TSX.parent / "view"
SESSION_HEADER_TSX = VIEW_DIR / "SessionHeader.tsx"
SESSION_DETAILS_TSX = VIEW_DIR / "SessionDetails.tsx"
CHAT_TS = SRC / "entities" / "sessions" / "chat.ts"
CHAT_ITEMS_TSX = SRC / "entities" / "sessions" / "ChatItems.tsx"
CHAT_TAB_TSX = SRC / "entities" / "sessions" / "ChatTab.tsx"
DOING_PANEL_TSX = SRC / "entities" / "sessions" / "DoingPanel.tsx"
MODEL_EFFORT_TS = SRC / "entities" / "sessions" / "modelEffort.ts"
MODEL_EFFORT_TSX = SRC / "entities" / "sessions" / "ModelEffort.tsx"
QUICK_SWITCH_TS = SRC / "app" / "quickSwitch.ts"
QUICK_SWITCHER_TSX = SRC / "app" / "QuickSwitcher.tsx"
TAB_STRIP_PREFS_TS = SRC / "app" / "tabStripPrefs.ts"
SHELL_TSX = SRC / "app" / "Shell.tsx"
SETTINGS_PAGE_TSX = SRC / "entities" / "settings" / "SettingsPage.tsx"
USAGE_MODEL_TS = SRC / "entities" / "usage" / "model.ts"
USAGE_LEFT_PAGE_TSX = SRC / "entities" / "usage" / "UsageLeftPage.tsx"
USE_MEDIA_QUERY_TS = SRC / "ui" / "useMediaQuery.ts"
LIVE_DOT_TSX = SRC / "ui" / "LiveDot.tsx"

SESSION_DEFAULTS = {
    "guardrails": None,
    "compact_context_tokens": None,
    "auto_continue": None,
    "continue_week_left_pct": None,
    "auto_reload": None,
    "auto_hibernate": None,
    "auto_hibernate_minutes": None,
    "delegate_agy": None,
    "new_message_alert": None,
    "new_message_alert_minutes": None,
    "context": None,
}

DELETED_DIALOGS = (
    "AutoContinueDialog.tsx",
    "AutoHibernateDialog.tsx",
    "AutoReloadDialog.tsx",
    "CompactSettingsDialog.tsx",
    "DelegateSettingsDialog.tsx",
    "GuardrailSettingsDialog.tsx",
    "MessageAlertDialog.tsx",
)


# ---- Shared Node TS / React SSR harness

NODE_LOADER = (
    SSR_IMPORTS
    + r"""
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

function makeAntdStub() {
  const passthrough = (tag) => (props) =>
    React.createElement(tag, { className: props?.className, "aria-label": props?.["aria-label"] }, props?.children);
  const Tag = ({ children, color, className, style }) =>
    React.createElement("span", { className: ["ant-tag", className].filter(Boolean).join(" "), "data-color": color, style }, children);
  const Button = ({ children, onClick, className, title, "aria-label": ariaLabel, "aria-pressed": ariaPressed, "aria-expanded": ariaExpanded, icon }) =>
    React.createElement("button", { type: "button", onClick, className, title, "aria-label": ariaLabel, "aria-pressed": ariaPressed, "aria-expanded": ariaExpanded }, icon, children);
  const Tooltip = ({ title, children }) =>
    React.createElement(
      "span",
      { className: "ant-tooltip-wrap", "data-has-tooltip": "1" },
      React.createElement("span", { "data-tooltip-title": "1" }, title),
      children,
    );
  const Collapse = ({ items = [], activeKey, defaultActiveKey }) => {
    const raw = activeKey !== undefined ? activeKey : defaultActiveKey;
    const keys = new Set(Array.isArray(raw) ? raw.map(String) : raw != null ? [String(raw)] : []);
    return React.createElement(
      "div",
      { className: "ant-collapse" },
      items.map((it) =>
        React.createElement(
          "div",
          { key: String(it.key), className: "ant-collapse-item" },
          React.createElement("div", { className: "ant-collapse-header" }, it.label, it.extra),
          keys.has(String(it.key))
            ? React.createElement("div", { className: "ant-collapse-content" }, it.children)
            : null,
        ),
      ),
    );
  };
  const Flex = passthrough("div");
  const Space = passthrough("div");
  const Typography = Object.assign(passthrough("span"), {
    Text: ({ children, type, className, code, strong }) =>
      React.createElement("span", { className, "data-text-type": type, "data-code": code ? "1" : undefined, "data-strong": strong ? "1" : undefined }, children),
    Paragraph: passthrough("p"),
    Title: passthrough("h4"),
    Link: ({ children, href, target, rel }) => React.createElement("a", { href, target, rel }, children),
  });
  const Image = Object.assign(
    ({ src, alt, className }) => React.createElement("img", { src, alt, className }),
    { PreviewGroup: passthrough("div") },
  );
  const Modal = ({ open, children, title }) => (open ? React.createElement("div", { className: "ant-modal" }, title, children) : null);
  const Input = Object.assign(
    ({ value, placeholder, "aria-label": ariaLabel }) => React.createElement("input", { value: value || "", placeholder, "aria-label": ariaLabel, readOnly: true }),
    { TextArea: ({ value }) => React.createElement("textarea", { value: value || "", readOnly: true }) },
  );
  const base = {
    Tag,
    Button,
    Tooltip,
    Collapse,
    Flex,
    Space,
    Typography,
    Image,
    Modal,
    Input,
    Empty: ({ description }) => React.createElement("div", { className: "ant-empty" }, description),
    Alert: ({ message, description }) => React.createElement("div", { className: "ant-alert" }, message, description),
    Spin: () => React.createElement("span", { className: "ant-spin" }),
    Divider: () => React.createElement("hr"),
    Segmented: passthrough("div"),
    Switch: ({ checked, "aria-label": ariaLabel }) => React.createElement("input", { type: "checkbox", checked: Boolean(checked), "aria-label": ariaLabel, readOnly: true }),
    theme: { useToken: () => ({ token: {} }) },
    message: { useMessage: () => [{ success() {}, error() {}, info() {}, warning() {}, open() {} }, null] },
    App: Object.assign(passthrough("div"), { useApp: () => ({ message: { success() {}, error() {} }, modal: { confirm() {} } }) }),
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

function createTsSandbox({ mocks = {}, globals = {}, reactOverride = null } = {}) {
  const cache = new Map();
  const antdStub = makeAntdStub();
  const iconStub = makeIconStub();
  const reactMod = reactOverride || React;
  const jsxRuntime = reactOverride
    ? { jsx: reactOverride.jsx, jsxs: reactOverride.jsxs || reactOverride.jsx, Fragment: reactOverride.Fragment }
    : require("react/jsx-runtime");

  function loadTs(filePath) {
    const abs = path.resolve(filePath);
    if (cache.has(abs)) return cache.get(abs).exports;
    const outputText = transpileTsx(abs);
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
          useConfirmAction: () => async (fn) => fn(),
          formatTimestamp: (ts) => String(ts ?? ""),
          LiveStatus: (p) => React.createElement("span", { "data-live-status": p?.what || "", "data-mode": p?.mode || "" }),
          PageState: ({ children }) => React.createElement("div", null, children),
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
    const ctx = Object.assign(
      {
        exports: mod.exports,
        module: mod,
        require: localReq,
        React: reactMod,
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
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        structuredClone,
      },
      globals,
    );
    vm.runInNewContext(outputText, ctx, { filename: abs });
    return mod.exports;
  }

  return { loadTs, clearCache: () => cache.clear() };
}
"""
)


def _run_node(body: str, args: dict | None = None, *, tz: str | None = "UTC"):
    return run_js(NODE_LOADER, body, args, tz=tz, FRONTEND=FRONTEND, SRC=SRC)


# =============================================================================
# D1: Device-local Right Panel preferences (sidePanelPrefs.ts)
# =============================================================================


@needs_node
def test_d1_parse_side_panel_prefs_defaults_and_partial_fallback():
    """D1: parseSidePanelPrefs returns {open: true, tab: 'doing'} on missing/empty/malformed input and falls back per field."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
console.log(JSON.stringify({
  key: mod.SIDE_PANEL_PREFS_KEY,
  nullVal: mod.parseSidePanelPrefs(null),
  empty: mod.parseSidePanelPrefs(""),
  malformed: mod.parseSidePanelPrefs("{not json"),
  jsonNull: mod.parseSidePanelPrefs("null"),
  jsonArr: mod.parseSidePanelPrefs("[]"),
  badOpenGoodTab: mod.parseSidePanelPrefs(JSON.stringify({ open: "yes", tab: "git" })),
  goodOpenBadTab: mod.parseSidePanelPrefs(JSON.stringify({ open: false, tab: "unknown" })),
  validNotes: mod.parseSidePanelPrefs(JSON.stringify({ open: false, tab: "notes" })),
  validDoing: mod.parseSidePanelPrefs(JSON.stringify({ open: true, tab: "doing" })),
  validGit: mod.parseSidePanelPrefs(JSON.stringify({ open: true, tab: "git" })),
}));
""",
        {"file": str(SIDE_PANEL_PREFS_TS)},
    )
    default = {"open": True, "tab": "doing"}
    assert got["key"] == "flotilla.side-panel"
    assert got["nullVal"] == default
    assert got["empty"] == default
    assert got["malformed"] == default
    assert got["jsonNull"] == default
    assert got["jsonArr"] == default
    assert got["badOpenGoodTab"] == {"open": True, "tab": "git"}
    assert got["goodOpenBadTab"] == {"open": False, "tab": "doing"}
    assert got["validNotes"] == {"open": False, "tab": "notes"}
    assert got["validDoing"] == {"open": True, "tab": "doing"}
    assert got["validGit"] == {"open": True, "tab": "git"}


@needs_node
def test_d1_side_panel_prefs_persist_subscribers_and_cross_tab_storage_sync():
    """D1: setSidePanelOpen/setSidePanelTab persist to localStorage['flotilla.side-panel'], notify useSidePanelPrefs subscribers, and sync on cross-tab storage events."""
    got = _run_node(
        r"""
const store = new Map();
const writes = [];
const fakeLS = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { writes.push([k, v]); store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};
const win = Object.assign(new EventTarget(), { localStorage: fakeLS });
let capturedSubscribe = null;
let capturedGetSnapshot = null;
const reactOverride = {
  useSyncExternalStore(subscribe, getSnapshot) {
    capturedSubscribe = subscribe;
    capturedGetSnapshot = getSnapshot;
    return getSnapshot();
  },
};
const sb = createTsSandbox({
  reactOverride,
  globals: { localStorage: fakeLS, window: win, addEventListener: win.addEventListener.bind(win) },
});
const mod = sb.loadTs(ARGS.file);

const initialFromHook = mod.useSidePanelPrefs();
let notifications = 0;
const unsub = capturedSubscribe(() => { notifications += 1; });

mod.setSidePanelOpen(false);
const afterClose = capturedGetSnapshot();
mod.setSidePanelTab("git");
const afterGit = capturedGetSnapshot();
const nAfterLocal = notifications;

// Unrelated storage event must not alter snapshot.
win.dispatchEvent(Object.assign(new Event("storage"), {
  key: "flotilla.doing",
  newValue: JSON.stringify({ sideHidden: true }),
  storageArea: fakeLS,
}));
const afterUnrelated = capturedGetSnapshot();

// Cross-tab update on 'flotilla.side-panel' updates snapshot and notifies.
const remoteVal = JSON.stringify({ open: true, tab: "notes" });
store.set("flotilla.side-panel", remoteVal);
win.dispatchEvent(Object.assign(new Event("storage"), {
  key: "flotilla.side-panel",
  newValue: remoteVal,
  storageArea: fakeLS,
}));
const afterRemote = capturedGetSnapshot();
const nAfterRemote = notifications;

// Clear event (key === null) resets to defaults.
store.clear();
win.dispatchEvent(Object.assign(new Event("storage"), {
  key: null,
  newValue: null,
  storageArea: fakeLS,
}));
const afterClear = capturedGetSnapshot();

unsub();

// Reimport restores persisted state.
store.set("flotilla.side-panel", JSON.stringify({ open: false, tab: "git" }));
sb.clearCache();
const reloaded = sb.loadTs(ARGS.file);
const restored = reloaded.getSidePanelPrefs();

console.log(JSON.stringify({
  initialFromHook,
  afterClose,
  afterGit,
  nAfterLocal,
  afterUnrelated,
  afterRemote,
  nAfterRemote,
  afterClear,
  restored,
  writeKeys: writes.map(([k]) => k),
  lastWritten: writes.length ? JSON.parse(writes[writes.length - 1][1]) : null,
}));
""",
        {"file": str(SIDE_PANEL_PREFS_TS)},
    )
    assert got["initialFromHook"] == {"open": True, "tab": "doing"}
    assert got["afterClose"] == {"open": False, "tab": "doing"}
    assert got["afterGit"] == {"open": False, "tab": "git"}
    assert got["nAfterLocal"] >= 2
    assert got["afterUnrelated"] == {"open": False, "tab": "git"}
    assert got["afterRemote"] == {"open": True, "tab": "notes"}
    assert got["nAfterRemote"] > got["nAfterLocal"]
    assert got["afterClear"] == {"open": True, "tab": "doing"}
    assert got["restored"] == {"open": False, "tab": "git"}
    assert set(got["writeKeys"]) == {"flotilla.side-panel"}
    assert got["lastWritten"] == {"open": False, "tab": "git"}


@needs_node
def test_d1_side_panel_prefs_setitem_throw_safe_and_decoupled_from_doing_prefs():
    """D1: localStorage.setItem throwing keeps state in memory without throwing; doingPrefs.ts stays decoupled."""
    got = _run_node(
        r"""
// Part 1: throwing localStorage.setItem
const throwingLS = {
  getItem: () => null,
  setItem: () => { throw new Error("QuotaExceededError"); },
};
const win1 = Object.assign(new EventTarget(), { localStorage: throwingLS });
const sb1 = createTsSandbox({ globals: { localStorage: throwingLS, window: win1 } });
const side1 = sb1.loadTs(ARGS.sideFile);
let threw = false;
try {
  side1.setSidePanelOpen(false);
  side1.setSidePanelTab("notes");
} catch {
  threw = true;
}
const memSnap = side1.getSidePanelPrefs();

// Part 2: independence between sidePanelPrefs and doingPrefs
const store = new Map();
const fakeLS = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
};
const win2 = Object.assign(new EventTarget(), { localStorage: fakeLS });
const sb2 = createTsSandbox({ globals: { localStorage: fakeLS, window: win2 } });
const side2 = sb2.loadTs(ARGS.sideFile);
const doing2 = sb2.loadTs(ARGS.doingFile);

side2.setSidePanelOpen(false);
side2.setSidePanelTab("git");
const doingKeyAfterSide = store.get("flotilla.doing") ?? null;
const doingSnapAfterSide = doing2.getDoingPrefs();

doing2.setDoingSideHidden(true);
const sideSnapAfterDoing = side2.getSidePanelPrefs();
const sideStored = JSON.parse(store.get("flotilla.side-panel"));
const doingStored = JSON.parse(store.get("flotilla.doing"));

console.log(JSON.stringify({
  threw,
  memSnap,
  doingKeyAfterSide,
  doingSideHiddenBefore: doingSnapAfterSide.sideHidden,
  sideSnapAfterDoing,
  sideStored,
  doingSideHiddenStored: doingStored.sideHidden,
}));
""",
        {"sideFile": str(SIDE_PANEL_PREFS_TS), "doingFile": str(DOING_PREFS_TS)},
    )
    assert got["threw"] is False
    assert got["memSnap"] == {"open": False, "tab": "notes"}
    assert got["doingKeyAfterSide"] is None
    assert got["doingSideHiddenBefore"] is False
    assert got["sideSnapAfterDoing"] == {"open": False, "tab": "git"}
    assert got["sideStored"] == {"open": False, "tab": "git"}
    assert got["doingSideHiddenStored"] is True


# =============================================================================
# D2: Right-side Doing/Git/Notes panel & top tab bar de-duplication
# =============================================================================


@needs_node
def test_d2_use_media_query_ssr_safe_and_reactive():
    """D2/D7: useMediaQuery returns false without window/matchMedia and reflects matchMedia(query).matches when present."""
    got = _run_node(
        r"""
// 1. SSR: window is undefined
const sbSsr = createTsSandbox({
  reactOverride: {
    useState: (init) => [typeof init === "function" ? init() : init, () => {}],
    useEffect: () => {},
    useMemo: (fn) => fn(),
    useCallback: (fn) => fn,
    useSyncExternalStore: (_sub, getSnap) => getSnap(),
  },
  globals: { window: undefined },
});
const mqSsr = sbSsr.loadTs(ARGS.file);
const resUndefined = mqSsr.useMediaQuery("(min-width: 1280px)");

// 2. window exists without matchMedia
const sbNoMm = createTsSandbox({
  reactOverride: {
    useState: (init) => [typeof init === "function" ? init() : init, () => {}],
    useEffect: () => {},
    useMemo: (fn) => fn(),
    useCallback: (fn) => fn,
    useSyncExternalStore: (_sub, getSnap) => getSnap(),
  },
  globals: { window: {} },
});
const mqNoMm = sbNoMm.loadTs(ARGS.file);
const resNoMm = mqNoMm.useMediaQuery("(min-width: 1280px)");

// 3. window.matchMedia returns true and notifies listeners on change
const listeners = new Set();
let mqlMatches = true;
const mql = {
  get matches() { return mqlMatches; },
  addEventListener: (_ev, fn) => listeners.add(fn),
  removeEventListener: (_ev, fn) => listeners.delete(fn),
};
let stateVal;
let effectFn = null;
let capturedSubscribe = null;
let capturedGetSnapshot = null;
const sbDom = createTsSandbox({
  reactOverride: {
    useState: (init) => {
      stateVal = typeof init === "function" ? init() : init;
      return [stateVal, (v) => { stateVal = typeof v === "function" ? v(stateVal) : v; }];
    },
    useEffect: (fn) => { effectFn = fn; },
    useMemo: (fn) => fn(),
    useCallback: (fn) => fn,
    useSyncExternalStore: (subscribe, getSnapshot) => {
      capturedSubscribe = subscribe;
      capturedGetSnapshot = getSnapshot;
      return getSnapshot();
    },
  },
  globals: { window: { matchMedia: () => mql } },
});
const mqDom = sbDom.loadTs(ARGS.file);
const initialWide = mqDom.useMediaQuery("(min-width: 1280px)");
let cleanup = null;
if (capturedSubscribe) {
  cleanup = capturedSubscribe(() => { stateVal = capturedGetSnapshot(); });
} else if (effectFn) {
  cleanup = effectFn();
}
const listenerCount = listeners.size;
mqlMatches = false;
for (const fn of listeners) fn({ matches: false });
const afterChange = stateVal;
if (typeof cleanup === "function") cleanup();
const listenerCountAfterCleanup = listeners.size;

console.log(JSON.stringify({
  resUndefined,
  resNoMm,
  initialWide,
  listenerCount,
  afterChange,
  listenerCountAfterCleanup,
}));
""",
        {"file": str(USE_MEDIA_QUERY_TS)},
    )
    assert got["resUndefined"] is False
    assert got["resNoMm"] is False
    assert got["initialWide"] is True
    assert got["listenerCount"] == 1
    assert got["afterChange"] is False
    assert got["listenerCountAfterCleanup"] == 0


def test_d2_session_view_right_panel_dedup_menu_extra_and_side_css():
    """D2: SessionView renders right-side Doing/Git/Notes panel on wide desktop, deduplicates top Git/Notes tabs when open, gates menuExtra, and preserves .flotilla-side overflow-y: auto."""
    view = SESSION_VIEW_TSX.read_text(encoding="utf-8")
    for hook in ("useSessionLayout", "useSessionHeader", "useSessionPanels", "useSessionTabs"):
        assert f"{hook}(" in view
    layout = (VIEW_DIR / "SessionLayout.ts").read_text(encoding="utf-8")
    tabs = (VIEW_DIR / "SessionTabBar.tsx").read_text(encoding="utf-8")
    panels = (VIEW_DIR / "SessionPanels.tsx").read_text(encoding="utf-8")
    header = SESSION_HEADER_TSX.read_text(encoding="utf-8")
    assert "useMediaQuery('(min-width: 1280px)')" in layout or 'useMediaQuery("(min-width: 1280px)")' in layout
    assert "useSidePanelPrefs" in layout
    assert 'aria-label="Toggle right panel"' in tabs
    assert "aria-expanded" in tabs
    assert "aria-controls" in tabs
    assert "flotilla-side-head" in panels
    assert 'aria-label="Right panel tab"' in panels
    assert re.search(r"<(?:\w+\.)?Segmented\b", panels)
    assert "MemoDoingPanel" in panels
    assert "MemoNotesPanel" in panels
    assert re.search(r"<GitTab\b[^>]*\bnarrow\b", panels), "Right panel must render GitTab with narrow prop"

    # Top tab bar de-duplication preserves direct URL navigation for shown === 'git' and shown === 'notes'.
    assert re.search(r"shown\s*===\s*['\"]git['\"]", tabs), "Top Git tab must remain reachable when navigated directly"
    assert re.search(r"shown\s*===\s*['\"]notes['\"]", tabs), "Top Notes tab must remain reachable when navigated directly"

    # menuExtra gates doing-and-notes and non-compact notes-open away from wide desktop (!narrow && !wide).
    assert re.search(r"(?:!\s*narrow\s*&&\s*!\s*wide|!\s*wide\s*&&\s*!\s*narrow)", header), (
        "menuExtra must gate doing-and-notes/notes-open on !narrow && !wide"
    )

    # .flotilla-side CSS preserves overflow-y: auto and never uses overflow-y: scroll or scrollbar-gutter: stable.
    rules = css_rules(STYLES_CSS.read_text(encoding="utf-8"))
    side_decls = rules[".flotilla-side"]
    for sel, decls in rules.items():
        if ".flotilla-side" in sel:
            assert decls.get("overflow-y", "").lower() != "scroll", (sel, decls)
            assert decls.get("scrollbar-gutter", "").lower() not in ("stable", "stable both-edges"), (sel, decls)
    assert side_decls.get("overflow-y") == "auto", side_decls
    assert side_decls.get("display") == "flex", side_decls
    assert side_decls.get("flex-direction") == "column", side_decls
    assert side_decls.get("min-height") in ("0", "0px"), side_decls
    assert side_decls.get("overflow-x") == "hidden", side_decls


# =============================================================================
# D3: Fast, searchable, narrow-layout Git panel (backend + frontend)
# =============================================================================


def _observe_records(pairs, cwd: Path, conversation: str = "conv-ui-polish") -> list[dict]:
    """Run (assistant, result) pairs through ChatReader + observed_git to obtain genuine git_activity records."""
    reader = ChatReader()
    for call_rec, res_rec in pairs:
        reader.add(call_rec)
        reader.add(res_rec)
    records: list[dict] = []
    with read_pass():
        for candidate in reader.git_candidates:
            got = observed_git(candidate, cwd, conversation, None, records)
            records.extend(got)
    return records


def test_d3_gitlab_view_worktrees_local_only_ref_updates_and_missing_repo(tmp_path, monkeypatch):
    """D3: GitLab.view groups worktrees by common_dir (at most one rev-list --remotes), handles local-only repos without fallback, tracks updated remote refs between calls, and skips missing repo dirs with zero subprocesses."""
    # 1. Main repo + bare remote + two linked worktrees sharing one common_dir.
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-q", str(remote))
    main_repo = repository(tmp_path, "main-repo")
    git(main_repo, "remote", "add", "origin", str(remote))

    c_main_pushed, out_mp = commit(main_repo, "Main pushed commit")
    git(main_repo, "push", "-q", "origin", "main")
    c_main_local, out_ml = commit(main_repo, "Main local commit")

    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    git(main_repo, "worktree", "add", "-b", "feat-1", str(wt1), c_main_pushed)
    git(main_repo, "worktree", "add", "-b", "feat-2", str(wt2), c_main_pushed)

    c_wt1_pushed, out_w1p = commit(wt1, "WT1 pushed commit")
    git(wt1, "push", "-q", "origin", "feat-1")
    c_wt1_local, out_w1l = commit(wt1, "WT1 local commit")
    c_wt2_local, out_w2l = commit(wt2, "WT2 local commit")

    # 2. Separate local-only repo with NO remotes.
    local_only = repository(tmp_path, "local-only")
    c_lo1, out_lo1 = commit(local_only, "Local-only 1")
    c_lo2, out_lo2 = commit(local_only, "Local-only 2")

    # 3. Repo that will be deleted before GitLab.view runs.
    doomed = repository(tmp_path, "doomed")
    c_doomed, out_doomed = commit(doomed, "Doomed commit")

    pairs_shared = [
        run("t1", "git commit -m 'Main pushed commit'", out_mp, when=1, cwd=main_repo),
        run("t2", "git commit -m 'Main local commit'", out_ml, when=3, cwd=main_repo),
        run("t3", "git commit -m 'WT1 pushed commit'", out_w1p, when=5, cwd=wt1),
        run("t4", "git commit -m 'WT1 local commit'", out_w1l, when=7, cwd=wt1),
        run("t5", "git commit -m 'WT2 local commit'", out_w2l, when=9, cwd=wt2),
    ]
    shared_records = _observe_records(pairs_shared, main_repo)
    local_records = _observe_records(
        [
            run("lo1", "git commit -m 'Local-only 1'", out_lo1, when=11, cwd=local_only),
            run("lo2", "git commit -m 'Local-only 2'", out_lo2, when=13, cwd=local_only),
        ],
        local_only,
    )
    doomed_records = _observe_records(
        [run("dm1", "git commit -m 'Doomed commit'", out_doomed, when=15, cwd=doomed)],
        doomed,
    )
    assert len(shared_records) == 5
    assert len(local_records) == 2
    assert len(doomed_records) == 1

    shutil.rmtree(doomed)

    real_run = subprocess.run
    calls: list[list[str]] = []

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)):
            calls.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    gl = GitLab()

    # Case A: 5 commits across 3 worktrees sharing common_dir -> at most 1 rev-list --remotes, 0 branch -r --contains.
    calls.clear()
    view_shared = gl.view(shared_records)
    pushed_map = {row["hash"]: row["pushed"] for row in view_shared["commits"]}
    assert pushed_map == {
        c_main_pushed: True,
        c_main_local: False,
        c_wt1_pushed: True,
        c_wt1_local: False,
        c_wt2_local: False,
    }
    rev_list_calls = [c for c in calls if "rev-list" in c and "--remotes" in c]
    branch_contains_calls = [c for c in calls if "branch" in c and "--contains" in c]
    assert len(rev_list_calls) == 1, f"expected 1 rev-list --remotes across 3 worktrees, got {rev_list_calls}"
    assert len(branch_contains_calls) == 0, f"unexpected fallback calls: {branch_contains_calls}"

    # Case B: Updated remote-tracking ref between calls is reflected immediately on the next call.
    git(wt2, "push", "-q", "origin", "feat-2")
    calls.clear()
    view_shared_after = gl.view(shared_records)
    pushed_after = {row["hash"]: row["pushed"] for row in view_shared_after["commits"]}
    assert pushed_after[c_wt2_local] is True
    assert pushed_after[c_wt1_local] is False
    assert pushed_after[c_main_local] is False

    # Case C: Local-only repo (no remotes) -> 1 rev-list --remotes returning empty set, 0 branch -r --contains fallback.
    calls.clear()
    view_local = gl.view(local_records)
    assert {row["hash"]: row["pushed"] for row in view_local["commits"]} == {
        c_lo1: False,
        c_lo2: False,
    }
    rev_list_local = [c for c in calls if "rev-list" in c and "--remotes" in c]
    branch_local = [c for c in calls if "branch" in c and "--contains" in c]
    assert len(rev_list_local) == 1, rev_list_local
    assert len(branch_local) == 0, branch_local

    # Case D: Deleted repo directory -> zero subprocesses spawned, commit still returned as pushed=False.
    calls.clear()
    view_doomed = gl.view(doomed_records)
    assert calls == [], f"expected zero git subprocesses for missing dir, got {calls}"
    assert [(row["hash"], row["pushed"]) for row in view_doomed["commits"]] == [(c_doomed, False)]


def test_d3_gitlab_view_falls_back_when_rev_list_fails(tmp_path, monkeypatch):
    """D3: when git rev-list --remotes fails (non-zero exit), GitLab.view falls back to git branch -r --contains and returns accurate pushed flags."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-q", str(remote))
    repo = repository(tmp_path, "fb-repo")
    git(repo, "remote", "add", "origin", str(remote))
    c_pushed, out_p = commit(repo, "Pushed fallback")
    git(repo, "push", "-q", "origin", "main")
    c_local, out_l = commit(repo, "Local fallback")

    records = _observe_records(
        [
            run("p1", "git commit -m 'Pushed fallback'", out_p, when=1, cwd=repo),
            run("p2", "git commit -m 'Local fallback'", out_l, when=3, cwd=repo),
        ],
        repo,
    )

    real_run = subprocess.run
    fallback_calls: list[list[str]] = []

    def fail_rev_list(cmd, *args, **kwargs):
        cmd_list = [str(part) for part in cmd] if isinstance(cmd, (list, tuple)) else []
        if "rev-list" in cmd_list and "--remotes" in cmd_list:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="simulated rev-list failure")
        if "branch" in cmd_list and "--contains" in cmd_list:
            fallback_calls.append(cmd_list)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_rev_list)
    out = GitLab().view(records)
    assert {row["hash"]: row["pushed"] for row in out["commits"]} == {
        c_pushed: True,
        c_local: False,
    }
    assert len(fallback_calls) >= 2


@contextmanager
def _concurrent_gitlab_server():
    """Local fake GitLab server returning per-MR metadata and tracking concurrent in-flight fetches."""
    lock = threading.Lock()
    state = {
        "in_flight": 0,
        "max_in_flight": 0,
        "fail_iids": set(),
        "state_override": {},
        "delay": 0.08,
        "requests": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            with lock:
                state["in_flight"] += 1
                state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
                state["requests"].append(self.path)
            try:
                time.sleep(state["delay"])
                iid = int(self.path.rsplit("/", 1)[-1])
                if iid in state["fail_iids"]:
                    body = json.dumps({"message": "unavailable"}).encode()
                    self.send_response(503)
                else:
                    mr_state = state["state_override"].get(iid, "opened")
                    body = json.dumps(
                        {
                            "iid": iid,
                            "title": f"Feature MR {iid}",
                            "state": mr_state,
                            "web_url": f"http://127.0.0.1:{self.server.server_port}/group/widget/-/merge_requests/{iid}",
                            "head_pipeline": {"status": "success"},
                        }
                    ).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                with lock:
                    state["in_flight"] -= 1

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", state
        finally:
            server.shutdown()
            t.join(5)


def test_d3_gitlab_view_concurrent_mr_refresh_preserves_order_and_cache_fallback(tmp_path, monkeypatch):
    """D3: GitLab.view refreshes multiple MRs concurrently (bounded <= 4), preserves order, and falls back to cached metadata on failure."""
    with _concurrent_gitlab_server() as (origin, state):
        monkeypatch.setenv("GITLAB_URL", origin)
        monkeypatch.setenv("GITLAB_TOKEN", "test-token")

        pairs = [
            run(
                f"mr-{i}",
                "glab mr create --fill",
                f"{origin}/group/widget/-/merge_requests/{i}\n",
                when=i * 2,
                cwd=tmp_path,
            )
            for i in range(1, 6)
        ]
        records = _observe_records(pairs, tmp_path)
        assert len(records) == 5

        gl = GitLab()
        first = gl.view(records)["merge_requests"]
        assert [r["number"] for r in first] == [5, 4, 3, 2, 1]
        assert all(r["live_unavailable"] is False for r in first)
        assert [r["title"] for r in first] == [f"Feature MR {i}" for i in (5, 4, 3, 2, 1)]
        assert 2 <= state["max_in_flight"] <= 4, f"expected bounded concurrency 2..4, got {state['max_in_flight']}"

        # Fail MRs 2 and 4 while updating MRs 1, 3, 5 to merged.
        state["fail_iids"] = {2, 4}
        state["state_override"] = {1: "merged", 3: "merged", 5: "merged"}
        state["delay"] = 0.01
        second = gl.view(records)["merge_requests"]
        assert [r["number"] for r in second] == [5, 4, 3, 2, 1]
        by_num = {r["number"]: r for r in second}
        for ok_num in (1, 3, 5):
            assert by_num[ok_num]["live_unavailable"] is False
            assert by_num[ok_num]["state"] == "merged"
        for fail_num in (2, 4):
            assert by_num[fail_num]["live_unavailable"] is True
            assert by_num[fail_num]["title"] == f"Feature MR {fail_num}"
            assert by_num[fail_num]["state"] == "opened"
            assert by_num[fail_num]["pipeline_status"] == "success"


@needs_node
def test_d3_filter_git_activity_reference_identity_and_all_fields():
    """D3: filterGitActivity returns exact input reference on blank query and matches multi-word case-insensitive tokens across all commit, push, and MR fields."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const data = {
  commits: [
    { id: "c1", kind: "commit", repo: "flotilla", branch: "ui-polish", hash: "abc12345deadbeef", message: "Fast narrow git panel", ts: "2026-12-16T10:00:00Z", tool_id: "t1", agent_id: null, pushed: true },
    { id: "c2", kind: "commit", repo: "backend-svc", branch: "main", hash: "9999888877776666", message: "Fix auth token", ts: "2026-12-16T09:00:00Z", tool_id: "t2", agent_id: null, pushed: false },
  ],
  pushes: [
    {
      id: "p1", kind: "push", repo: "flotilla", branch: "release", remote: "upstream",
      commits: [{ hash: "face1234", message: "Ship v2 metrics" }],
      ts: "2026-12-16T10:05:00Z", tool_id: "t3", agent_id: null,
    },
  ],
  merge_requests: [
    {
      id: "m1", kind: "merge_request", repo: "flotilla", project: "team/flotilla", number: 42,
      title: "Polish UI layout", state: "merged", pipeline_status: "success",
      url: "https://git.example/team/flotilla/-/merge_requests/42",
      live_unavailable: false, ts: "2026-12-16T10:10:00Z", tool_id: "t4", agent_id: null,
    },
    {
      id: "m2", kind: "merge_request", repo: null, project: "ops/infra", number: 7,
      title: null, state: "opened", pipeline_status: null,
      url: "https://git.example/ops/infra/-/merge_requests/7",
      live_unavailable: true, ts: "2026-12-16T08:00:00Z", tool_id: "t5", agent_id: null,
    },
  ],
};

console.log(JSON.stringify({
  pageSize: mod.GIT_PAGE_SIZE,
  sameEmpty: mod.filterGitActivity(data, "") === data,
  sameSpaces: mod.filterGitActivity(data, "   \t\n ") === data,
  commitByHashAndBranch: mod.filterGitActivity(data, "ABC12345 ui-polish").commits.map((c) => c.id),
  commitMultiWordMiss: mod.filterGitActivity(data, "flotilla auth").commits.map((c) => c.id),
  pushByRemoteAndCarriedMsg: mod.filterGitActivity(data, "UPSTREAM metrics").pushes.map((p) => p.id),
  pushByCarriedHash: mod.filterGitActivity(data, "face1234").pushes.map((p) => p.id),
  mrByBangNumber: mod.filterGitActivity(data, "!42").merge_requests.map((m) => m.id),
  mrByNumberAndPipeline: mod.filterGitActivity(data, "42 SUCCESS").merge_requests.map((m) => m.id),
  mrByProjectAndUrl: mod.filterGitActivity(data, "ops/infra merge_requests/7").merge_requests.map((m) => m.id),
  mrByState: mod.filterGitActivity(data, "MERGED").merge_requests.map((m) => m.id),
}));
""",
        {"file": str(GIT_FILTER_TS)},
    )
    assert got["pageSize"] == 50
    assert got["sameEmpty"] is True
    assert got["sameSpaces"] is True
    assert got["commitByHashAndBranch"] == ["c1"]
    assert got["commitMultiWordMiss"] == []
    assert got["pushByRemoteAndCarriedMsg"] == ["p1"]
    assert got["pushByCarriedHash"] == ["p1"]
    assert got["mrByBangNumber"] == ["m1"]
    assert got["mrByNumberAndPipeline"] == ["m1"]
    assert got["mrByProjectAndUrl"] == ["m2"]
    assert got["mrByState"] == ["m1"]


def test_d3_git_tab_source_contract_and_narrow_row_css():
    """D3: GitTab supports narrow mode, polls only when active, memoizes filterGitActivity, paginates at GIT_PAGE_SIZE, and styles .flotilla-git-row without overflow."""
    src = GIT_TAB_TSX.read_text(encoding="utf-8")
    assert re.search(r"useSessionResource\(.*?\bactive\b", src, re.S)
    assert "GIT_PAGE_SIZE" in src
    assert re.search(r"useMemo\(.*?filterGitActivity\(", src, re.S)
    assert "'aria-label': 'Filter Git activity'" in src
    assert "placeholder: 'Filter commits, pushes, MRs'" in src
    assert "narrow" in src
    assert "<GitActivityCard" in src
    card = GIT_TAB_TSX.with_name("GitActivityCard.tsx").read_text(encoding="utf-8")
    assert "flotilla-git-row" in card
    assert 'target="_blank"' in card
    assert 'rel="noopener noreferrer"' in card
    assert "Show " in src and "more" in src

    rules = _css_rules(STYLES_CSS.read_text(encoding="utf-8"))
    git_row_rules = [decls for sel, decls, _ in rules if ".flotilla-git-row" in sel]
    assert git_row_rules, "Missing .flotilla-git-row rules in frontend/src/styles.css"
    combined = {}
    for d in git_row_rules:
        combined.update(d)
    assert combined.get("min-width") in ("0", "0px"), combined
    assert combined.get("overflow-wrap") == "anywhere" or combined.get("word-break") == "break-word", combined


# =============================================================================
# D4: Override pills strictly inside Details
# =============================================================================


@needs_node
def test_d4_active_override_pills_exact_labels_order_and_null_undefined_safety():
    """D4: activeOverridePills returns [] for defaults/missing/undefined fields and exact labels in canonical order for every override."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const D = ARGS.defaults;

const allSet = mod.activeOverridePills({
  guardrails: "ask",
  compact_context_tokens: 150000,
  context: { window: 200000 },
  auto_continue: true,
  continue_week_left_pct: 20,
  auto_reload: true,
  auto_hibernate: true,
  auto_hibernate_minutes: 30,
  delegate_agy: false,
  new_message_alert: true,
  new_message_alert_minutes: 5,
});

console.log(JSON.stringify({
  defaults: mod.activeOverridePills(D),
  emptyObj: mod.activeOverridePills({}),
  undefFields: mod.activeOverridePills({ guardrails: undefined, auto_reload: undefined, context: undefined }),
  allSet,
  guardrailsOff: mod.activeOverridePills({ ...D, guardrails: "off" }),
  guardrailsObserve: mod.activeOverridePills({ ...D, guardrails: "observe" }),
  compactOff: mod.activeOverridePills({ ...D, compact_context_tokens: 0 }),
  compactNoWindowSmall: mod.activeOverridePills({ ...D, compact_context_tokens: 500, context: null }),
  compactZeroWindow: mod.activeOverridePills({ ...D, compact_context_tokens: 150000, context: { window: 0 } }),
  continueOff: mod.activeOverridePills({ ...D, auto_continue: false, continue_week_left_pct: 20 }),
  continueOnOnly: mod.activeOverridePills({ ...D, auto_continue: true, continue_week_left_pct: null }),
  continuePctOnly: mod.activeOverridePills({ ...D, auto_continue: null, continue_week_left_pct: 15 }),
  reloadOff: mod.activeOverridePills({ ...D, auto_reload: false }),
  hibernateOff: mod.activeOverridePills({ ...D, auto_hibernate: false, auto_hibernate_minutes: 30 }),
  hibernateMinsOnly: mod.activeOverridePills({ ...D, auto_hibernate: null, auto_hibernate_minutes: 45 }),
  hibernateOnOnly: mod.activeOverridePills({ ...D, auto_hibernate: true, auto_hibernate_minutes: null }),
  delegateOn: mod.activeOverridePills({ ...D, delegate_agy: true }),
  msgAlertOff: mod.activeOverridePills({ ...D, new_message_alert: false, new_message_alert_minutes: 5 }),
  msgAlertOnOnly: mod.activeOverridePills({ ...D, new_message_alert: true, new_message_alert_minutes: null }),
  msgAlertMinsOnly: mod.activeOverridePills({ ...D, new_message_alert: null, new_message_alert_minutes: 3 }),
}));
""",
        {"file": str(SESSION_SETTINGS_TS), "defaults": SESSION_DEFAULTS},
    )
    assert got["defaults"] == []
    assert got["emptyObj"] == []
    assert got["undefFields"] == []
    assert got["allSet"] == [
        {"key": "guardrails", "label": "Guardrails: ask"},
        {"key": "compact", "label": "Compact: 75%"},
        {"key": "continue", "label": "Auto-continue: on (20% left)"},
        {"key": "reload", "label": "Auto-reload: on"},
        {"key": "hibernate", "label": "Hibernate: 30m"},
        {"key": "delegate", "label": "Delegate: off"},
        {"key": "message_alert", "label": "Msg alert: on (5m)"},
    ]
    assert got["guardrailsOff"] == [{"key": "guardrails", "label": "Guardrails: off"}]
    assert got["guardrailsObserve"] == [{"key": "guardrails", "label": "Guardrails: observe"}]
    assert got["compactOff"] == [{"key": "compact", "label": "Compact: off"}]
    assert got["compactNoWindowSmall"] == [{"key": "compact", "label": "Compact: 500"}]
    assert len(got["compactZeroWindow"]) == 1
    assert got["compactZeroWindow"][0]["key"] == "compact"
    assert re.fullmatch(r"Compact: (?:150(?:\.0)?[kK]|150[, ]?000)", got["compactZeroWindow"][0]["label"]), got["compactZeroWindow"]
    assert got["continueOff"] == [{"key": "continue", "label": "Auto-continue: off"}]
    assert got["continueOnOnly"] == [{"key": "continue", "label": "Auto-continue: on"}]
    assert got["continuePctOnly"] == [{"key": "continue", "label": "Auto-continue: 15% left"}]
    assert got["reloadOff"] == [{"key": "reload", "label": "Auto-reload: off"}]
    assert got["hibernateOff"] == [{"key": "hibernate", "label": "Hibernate: off"}]
    assert got["hibernateMinsOnly"] == [{"key": "hibernate", "label": "Hibernate: 45m"}]
    assert got["hibernateOnOnly"] == [{"key": "hibernate", "label": "Hibernate: on"}]
    assert got["delegateOn"] == [{"key": "delegate", "label": "Delegate: on"}]
    assert got["msgAlertOff"] == [{"key": "message_alert", "label": "Msg alert: off"}]
    assert got["msgAlertOnOnly"] == [{"key": "message_alert", "label": "Msg alert: on"}]
    assert got["msgAlertMinsOnly"] == [{"key": "message_alert", "label": "Msg alert: 3m"}]


def test_d4_override_strip_renders_exclusively_inside_details():
    """D4: SessionView renders .flotilla-override-strip / .flotilla-override-pill exclusively inside details (not directly below .flotilla-session-head)."""
    src = SESSION_DETAILS_TSX.read_text(encoding="utf-8")
    header = SESSION_HEADER_TSX.read_text(encoding="utf-8")
    assert "useSessionDetails(" in header
    assert "activeOverridePills" in src
    assert "flotilla-override-strip" in src
    assert "flotilla-override-pill" in src
    # Override strip appears only once (inside details), never duplicated in the header area.
    assert src.count("flotilla-override-strip") == 1, "flotilla-override-strip must appear only inside details"
    assert re.search(r"\bconst\s+details\b.*?flotilla-override-strip", src, re.S)
    for outside in (header, SESSION_VIEW_TSX.read_text(encoding="utf-8")):
        assert "flotilla-override-strip" not in outside
        assert "flotilla-override-pill" not in outside


# =============================================================================
# D5: Collapsible desktop Chat search
# =============================================================================


@needs_node
def test_d5_is_chat_find_key_matching_rules():
    """D5: isChatFindKey returns true only for Ctrl/Cmd+KeyF without Alt/Shift and when not composing."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const Q = sb.loadTs(ARGS.file);
console.log(JSON.stringify({
  ctrlF: Q.isChatFindKey({ code: "KeyF", ctrlKey: true }),
  metaF: Q.isChatFindKey({ code: "KeyF", metaKey: true }),
  bothCtrlMeta: Q.isChatFindKey({ code: "KeyF", ctrlKey: true, metaKey: true }),
  plainF: Q.isChatFindKey({ code: "KeyF" }),
  ctrlAltF: Q.isChatFindKey({ code: "KeyF", ctrlKey: true, altKey: true }),
  ctrlShiftF: Q.isChatFindKey({ code: "KeyF", ctrlKey: true, shiftKey: true }),
  composing: Q.isChatFindKey({ code: "KeyF", ctrlKey: true, isComposing: true }),
  ctrlK: Q.isChatFindKey({ code: "KeyK", ctrlKey: true }),
  lowercaseCode: Q.isChatFindKey({ code: "keyf", ctrlKey: true }),
}));
""",
        {"file": str(QUICK_SWITCH_TS)},
    )
    assert got["ctrlF"] is True
    assert got["metaF"] is True
    assert got["bothCtrlMeta"] is True
    assert got["plainF"] is False
    assert got["ctrlAltF"] is False
    assert got["ctrlShiftF"] is False
    assert got["composing"] is False
    assert got["ctrlK"] is False
    assert got["lowercaseCode"] is False


def test_d5_collapsible_desktop_chat_finder_wiring():
    """D5: SessionView provides collapsible desktop Chat search button and Ctrl/Cmd+F listener; ChatTab keeps finder open in away view, closes on Escape when empty, and only focuses on truthy focusKey."""
    view_src = SESSION_HEADER_TSX.read_text(encoding="utf-8")
    assert "chat/ChatFinder" in CHAT_TAB_TSX.read_text(encoding="utf-8")
    assert "<ChatFinder" in view_src
    finder_src = (CHAT_TAB_TSX.parent / "chat" / "ChatFinder.tsx").read_text(encoding="utf-8")
    assert "isChatFindKey" in view_src
    assert "Search the chat of" in view_src
    assert "aria-pressed" in view_src
    assert "ant-modal" in view_src, "Ctrl/Cmd+F handler must skip when an AntD modal is visible"
    assert "Escape" in finder_src, "ChatFinder must support Escape to close when empty and not in away view"

    # ChatFinder must only focus the search input when focusKey is truthy so mounting with
    # initial finderFocusKey={0} (e.g. on an away !== null jump) does not steal focus.
    finder_code = re.sub(r"//.*?$|/\*[\s\S]*?\*/", "", finder_src, flags=re.M)
    focus_effect = re.search(
        r"useEffect\(\s*\(\)\s*=>\s*\{((?:(?!\buseEffect\s*\()[\s\S]){0,400}?)\}\s*,\s*\[[^\]]*\bfocusKey\b[^\]]*\]\s*\)",
        finder_code,
    )
    assert focus_effect is not None, "ChatFinder must have a useEffect triggered by focusKey"
    effect_body = focus_effect.group(1)
    assert ".focus(" in effect_body, f"focusKey effect must focus the search input: {effect_body!r}"
    assert re.search(r"\bif\s*\(\s*focusKey\s*\)|\bif\s*\(\s*!focusKey\s*\)\s*return\b", effect_body), (
        f"ChatFinder must guard focus with truthy focusKey so initial finderFocusKey=0 does not steal focus: {effect_body!r}"
    )


# =============================================================================
# D6: Wider unified Settings… modal (width={700})
# =============================================================================


@needs_node
def test_d6_changed_setting_keys_and_parse_compact_limit():
    """D6: changedSettingKeys reports only dirty endpoint keys without duplicates; parseCompactLimit parses tokens, suffixes, percentages, and rejects invalid text."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const base = {
  guardrails: null,
  compact_context_tokens: null,
  auto_continue: null,
  continue_week_left_pct: null,
  auto_reload: null,
  auto_hibernate: null,
  auto_hibernate_minutes: null,
  delegate_agy: null,
  new_message_alert: null,
  new_message_alert_minutes: null,
};

console.log(JSON.stringify({
  same: mod.changedSettingKeys(base, { ...base }),
  guardrails: mod.changedSettingKeys(base, { ...base, guardrails: "observe" }),
  compact: mod.changedSettingKeys(base, { ...base, compact_context_tokens: 120000 }),
  continueBoth: mod.changedSettingKeys(base, { ...base, auto_continue: true, continue_week_left_pct: 15 }),
  reload: mod.changedSettingKeys(base, { ...base, auto_reload: false }),
  hibernateBoth: mod.changedSettingKeys(base, { ...base, auto_hibernate: true, auto_hibernate_minutes: 60 }),
  delegate: mod.changedSettingKeys(base, { ...base, delegate_agy: false }),
  msgAlertBoth: mod.changedSettingKeys(base, { ...base, new_message_alert: true, new_message_alert_minutes: 5 }),
  multi: mod.changedSettingKeys(base, { ...base, guardrails: "ask", auto_reload: true, delegate_agy: true }),
  parseZero: mod.parseCompactLimit("0", null),
  parseZeroWin: mod.parseCompactLimit("0", 200000),
  parsePlain: mod.parseCompactLimit("150000", null),
  parsePctNum: mod.parseCompactLimit("75", 200000),
  parseBlank: mod.parseCompactLimit("   ", 200000),
  parseBad: mod.parseCompactLimit("not-a-number", 200000),
  parseNeg: mod.parseCompactLimit("-50", 200000),
}));
""",
        {"file": str(SESSION_SETTINGS_TS)},
    )
    assert got["same"] == []
    assert got["guardrails"] == ["guardrails"]
    assert got["compact"] == ["compact"]
    assert got["continueBoth"] == ["continue"]
    assert got["reload"] == ["reload"]
    assert got["hibernateBoth"] == ["hibernate"]
    assert got["delegate"] == ["delegate"]
    assert got["msgAlertBoth"] == ["message_alert"]
    assert set(got["multi"]) == {"guardrails", "reload", "delegate"}
    assert len(got["multi"]) == 3

    assert got["parseZero"] is None
    assert got["parseZeroWin"] is None
    assert got["parsePlain"] == 150000
    assert got["parsePctNum"] == 150000
    assert got["parseBlank"] is None
    assert got["parseBad"] is None
    assert got["parseNeg"] is None


def test_d6_unified_settings_dialog_modal_width_sections_actions_and_deleted_dialogs():
    """D6: SessionSettingsDialog uses width={700}, has grouped General & Safety / Lifecycle & Cache / Tools & Delegation / Managers & Routing sections and aria-label='Delegating subagents', SessionActions uses single Settings… entry, and 7 superseded dialog files are deleted."""
    sessions_dir = SRC / "entities" / "sessions"
    for removed in DELETED_DIALOGS:
        assert not (sessions_dir / removed).exists(), f"Superseded dialog must be deleted: {removed}"

    dialog_src = SESSION_SETTINGS_DIALOG_TSX.read_text(encoding="utf-8")
    sections_path = sessions_dir / "sessionSettingsSections.ts"
    sections_src = sections_path.read_text(encoding="utf-8") if sections_path.is_file() else ""
    assert "width={700}" in dialog_src
    assert "calc(100vw - 32px)" in dialog_src
    new_headings = (
        "General & Safety",
        "Lifecycle & Cache",
        "Tools & Delegation",
        "Managers & Routing",
    )
    assert "sessionSettingsSections" in dialog_src or all(h in dialog_src for h in new_headings), (
        "SessionSettingsDialog.tsx must render the grouped session settings subsections"
    )
    for heading in new_headings:
        assert heading in dialog_src or heading in sections_src, f"SessionSettingsDialog subsection missing heading {heading!r}"
    labels = (SETTINGS_PAGE_TSX.parent / "settingsSections.ts").read_text(encoding="utf-8")
    assert re.search(r"delegate_agy:\s*\[\s*'Delegating subagents',", labels)
    assert "useSettingsFields()" in dialog_src and "delegate_agy" in dialog_src
    assert re.search(r"const label = .*labels\[key\]", dialog_src)
    assert re.search(r"aria-label=\{[^}]*\blabel\b", dialog_src)
    controls = (SETTINGS_PAGE_TSX.parent / "SettingsControls.tsx").read_text(encoding="utf-8")
    assert "aria-label={label}" in controls
    assert "compact_clear" in dialog_src
    assert re.search(r"session\.kind\s*[!=]==\s*['\"]screen['\"]", dialog_src), (
        "SessionSettingsDialog.tsx must gate Safety and Autopilot on SDK sessions (session.kind !== 'screen')"
    )
    assert "auto_compact_ready" in dialog_src
    assert "Last automatic reload" in dialog_src
    assert "fetchSettings" in dialog_src
    assert "changedSettingKeys" in dialog_src

    actions_src = SESSION_ACTIONS_TSX.read_text(encoding="utf-8")
    assert "Settings…" in actions_src
    assert "session-settings" in actions_src
    assert "openSettings" in actions_src
    assert "onOpenSettingsChange" in actions_src
    for removed in DELETED_DIALOGS:
        stem = removed.removesuffix(".tsx")
        assert stem not in actions_src, f"SessionActions.tsx must not reference deleted {stem}"


# =============================================================================
# D7: Action-capable Cmd+K Command Palette (6 actions)
# =============================================================================


@needs_node
def test_d7_active_session_of_url_is_command_query_and_match_actions():
    """D7: activeSessionOfUrl, isCommandQuery, and matchActions implement exact routing, ranking, highlight merging, and disabled exclusion."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const Q = sb.loadTs(ARGS.file);
const sessions = {
  w1: { parent: null },
  c1: { parent: "w1" },
  c2: { parent: "other" },
};
const actions = [
  { id: "kw", label: "Jump to waiting", keywords: ["reload", "restart"] },
  { id: "sub", label: "Force reload now", keywords: ["refresh"] },
  { id: "pref", label: "Reload current session", keywords: ["restart"], shortcut: "R" },
  { id: "dis", label: "Reload disabled", disabled: true },
];

console.log(JSON.stringify({
  urlMain: Q.activeSessionOfUrl("/sessions/w1", sessions),
  urlChildMatch: Q.activeSessionOfUrl("/sessions/w1/agents/c1", sessions),
  urlChildWrongParent: Q.activeSessionOfUrl("/sessions/w1/agents/c2", sessions),
  urlChildMissing: Q.activeSessionOfUrl("/sessions/w1/agents/missing", sessions),
  urlUnknownSession: Q.activeSessionOfUrl("/sessions/unknown", sessions),
  urlOverview: Q.activeSessionOfUrl("/overview", sessions),
  urlRoot: Q.activeSessionOfUrl("/", sessions),

  cmdReload: Q.isCommandQuery(">reload"),
  cmdSpaced: Q.isCommandQuery("  > "),
  cmdEmpty: Q.isCommandQuery(""),
  cmdMid: Q.isCommandQuery("worker >"),
  cmdPlain: Q.isCommandQuery("reload"),

  allCmd: Q.matchActions(actions, ">").map((m) => m.id),
  rankedCmd: Q.matchActions(actions, "> rel"),
  mergedRanges: Q.matchActions([{ id: "a", label: "Reload current session" }], "> rel load"),
  plainQueryMatch: Q.matchActions(actions, "reload").map((m) => m.id),
}));
""",
        {"file": str(QUICK_SWITCH_TS)},
    )
    assert got["urlMain"] == "w1"
    assert got["urlChildMatch"] == "c1"
    assert got["urlChildWrongParent"] == "w1"
    assert got["urlChildMissing"] == "w1"
    assert got["urlUnknownSession"] is None
    assert got["urlOverview"] is None
    assert got["urlRoot"] is None

    assert got["cmdReload"] is True
    assert got["cmdSpaced"] is True
    assert got["cmdEmpty"] is False
    assert got["cmdMid"] is False
    assert got["cmdPlain"] is False

    assert got["allCmd"] == ["kw", "sub", "pref"]
    assert [m["id"] for m in got["rankedCmd"]] == ["pref", "sub", "kw"]
    assert got["rankedCmd"][0]["labelRanges"] == [[0, 3]]
    assert got["rankedCmd"][0].get("shortcut") == "R"
    assert got["rankedCmd"][1]["labelRanges"] == [[6, 9]]
    assert got["rankedCmd"][2]["labelRanges"] == []
    assert got["mergedRanges"][0]["labelRanges"] == [[0, 6]]
    assert got["plainQueryMatch"] == ["pref", "sub", "kw"]


@needs_node
def test_d7_quick_switcher_registry_six_actions_and_isolated_render():
    """D7: QuickSwitcher exports handler registry with safe cleanup, registers exactly 6 actions (no sidebar toggle), and renders cleanly in isolation without Notify/NewSessions providers."""
    src = QUICK_SWITCHER_TSX.read_text(encoding="utf-8")
    expected_ids = (
        "next-question",
        "toggle-right-panel",
        "session-settings",
        "reload-session",
        "new-session",
        "search-chat",
    )
    for action_id in expected_ids:
        assert f"'{action_id}'" in src or f'"{action_id}"' in src, f"Missing action {action_id!r} in QuickSwitcher.tsx"
    assert "sidebar" not in src.lower(), "QuickSwitcher.tsx must not register a sidebar toggle action"
    assert "useOptionalNotify" in src
    assert "useOptionalOpenNewSessions" in src
    assert "useConfirmAction" in src

    # QuickSwitcher clears pendingAction.current = null on reopen (show) and close/cancel
    # so cancelling or reopening Cmd+K cannot fire a stale pending action.
    qs_code = re.sub(r"//.*?$|/\*[\s\S]*?\*/", "", src, flags=re.M)
    show_m = re.search(
        r"(?:\bconst\s+show\s*=\s*(?:useCallback\s*\()?\s*\([^)]*\)\s*=>\s*\{|\bfunction\s+show\s*\([^)]*\)\s*\{)([\s\S]{0,400}?)\}",
        qs_code,
    )
    assert show_m is not None, "QuickSwitcher.tsx must define show()"
    assert re.search(r"pendingAction\.current\s*=\s*null", show_m.group(1)), (
        f"QuickSwitcher show() must clear pendingAction.current = null on reopen: {show_m.group(1)!r}"
    )
    cancel_inline = re.search(
        r"onCancel\s*=\s*\{\s*\([^)]*\)\s*=>\s*\{([\s\S]{0,300}?)\}\s*\}",
        qs_code,
    )
    close_fn = re.search(
        r"(?:\bconst\s+close\s*=\s*(?:useCallback\s*\()?\s*\([^{}]*\)\s*=>\s*\{|\bfunction\s+close\s*\([^{}]*\)\s*\{)([\s\S]{0,300}?)\}",
        qs_code,
    )
    cancel_clears = bool(
        (cancel_inline and re.search(r"pendingAction\.current\s*=\s*null", cancel_inline.group(1)))
        or (
            close_fn
            and re.search(r"pendingAction\.current\s*=\s*(?:\w+\s*\?\?\s*)?null", close_fn.group(1))
            and re.search(r"onCancel\s*=\s*\{[^}]*\bclose\b", qs_code)
        )
    )
    assert cancel_clears, "QuickSwitcher.tsx must clear pendingAction.current = null on close/cancel (via onCancel or close)"

    # SessionHeader registers handlers inside useEffect (never in render body).
    view_src = SESSION_HEADER_TSX.read_text(encoding="utf-8")
    assert "registerActiveSessionHandlers" in view_src
    assert re.search(r"useEffect\([\s\S]{0,600}?registerActiveSessionHandlers", view_src), (
        "SessionHeader must call registerActiveSessionHandlers strictly inside useEffect"
    )

    # Runtime test: handler registry ownership + isolated SSR render of QuickSwitcherProvider.
    got = _run_node(
        r"""
const boardPath = path.resolve(SRC, "entities/sessions/board.tsx");
const tabsPath = path.resolve(SRC, "app/tabs.ts");
const uiStatePath = path.resolve(SRC, "app/uiState.ts");
const cellsPath = path.resolve(SRC, "entities/sessions/cells.tsx");
const useNarrowPath = path.resolve(SRC, "ui/useNarrow.ts");

const sb = createTsSandbox({
  globals: {
    window: {
      addEventListener() {}, removeEventListener() {},
      matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    },
  },
  mocks: {
    [useNarrowPath]: { NARROW: "(max-width: 599px)", useNarrow: () => false },
    [boardPath]: {
      BOARD_POLL_MS: 3000,
      useBoard: () => ({ board: { data: { sessions: {}, workspaces: [] }, loading: false, error: null, refresh: async () => ({}) }, workspaces: { data: [] } }),
    },
    [tabsPath]: {
      routeKey: (u) => u,
      useTabs: () => ({ tabs: [], active: null, closed: [] }),
      openTab: () => {},
      navigateTab: () => {},
    },
    [uiStatePath]: {
      useSharedValue: () => [],
      setSharedValue: () => {},
      isUiStateHydrated: () => false,
      useUiStateHydrated: () => false,
    },
    [cellsPath]: { StateTag: () => null, StatusTag: () => null },
  },
});

const mod = sb.loadTs(ARGS.file);
const h1 = { openSettings: () => "first" };
const h2 = { openSettings: () => "second" };
const unreg1 = mod.registerActiveSessionHandlers("w1", h1);
const got1 = mod.getActiveSessionHandlers("w1") === h1;
const unreg2 = mod.registerActiveSessionHandlers("w1", h2);
// Cleaning up stale h1 must NOT clobber newer h2.
unreg1();
const stillH2 = mod.getActiveSessionHandlers("w1") === h2;
unreg2();
const afterUnreg2 = mod.getActiveSessionHandlers("w1") ?? null;

// Isolated render of QuickSwitcherProvider without NotifyProvider or NewSessions provider must not throw.
const html = ReactDOMServer.renderToStaticMarkup(
  React.createElement(mod.QuickSwitcherProvider, null, React.createElement("span", null, "ok"))
);

console.log(JSON.stringify({ got1, stillH2, afterUnreg2, html }));
""",
        {"file": str(QUICK_SWITCHER_TSX)},
    )
    assert got["got1"] is True
    assert got["stillH2"] is True
    assert got["afterUnreg2"] is None
    assert "ok" in got["html"]


# =============================================================================
# D8: Inline red/green Edit/Write diffs WITH line numbers
# =============================================================================


def test_d8_codex_edit_update_add_delete_and_hunk_line_numbers():
    """D8: tool_diff parses Codex Edit update (unified hunks + omitted kind), add (1..N), and delete (1..N) with exact line numbers."""
    update_diff = (
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -10,4 +10,5 @@\n"
        " ctx_top\n"
        "-old_line\n"
        "+new_line_1\n"
        "+new_line_2\n"
        " ctx_bot\n"
        "\\ No newline at end of file\n"
    )
    res_upd = tool_diff(
        "Edit",
        {"changes": [{"path": "app.py", "kind": {"type": "update"}, "diff": update_diff}]},
    )
    assert res_upd is not None
    assert res_upd["path"] == "app.py"
    assert res_upd["added"] == 2
    assert res_upd["removed"] == 1
    assert res_upd["truncated"] is False
    lines = res_upd["hunks"][0]["lines"]
    assert lines == [
        {"kind": "context", "text": "ctx_top", "old_line": 10, "new_line": 10},
        {"kind": "remove", "text": "old_line", "old_line": 11, "new_line": None},
        {"kind": "add", "text": "new_line_1", "old_line": None, "new_line": 11},
        {"kind": "add", "text": "new_line_2", "old_line": None, "new_line": 12},
        {"kind": "context", "text": "ctx_bot", "old_line": 12, "new_line": 13},
    ]

    # Missing kind defaults to update.
    res_missing_kind = tool_diff("Edit", {"changes": [{"path": "app.py", "diff": update_diff}]})
    assert res_missing_kind == res_upd

    # kind.type == "add"
    res_add = tool_diff(
        "Edit",
        {"changes": [{"path": "new.py", "kind": {"type": "add"}, "diff": "alpha\nbeta"}]},
    )
    assert res_add == {
        "path": "new.py",
        "hunks": [
            {
                "lines": [
                    {"kind": "add", "text": "alpha", "old_line": None, "new_line": 1},
                    {"kind": "add", "text": "beta", "old_line": None, "new_line": 2},
                ]
            }
        ],
        "added": 2,
        "removed": 0,
        "truncated": False,
    }

    # kind.type == "delete"
    res_del = tool_diff(
        "Edit",
        {"changes": [{"path": "old.py", "kind": {"type": "delete"}, "diff": "gone1\ngone2"}]},
    )
    assert res_del == {
        "path": "old.py",
        "hunks": [
            {
                "lines": [
                    {"kind": "remove", "text": "gone1", "old_line": 1, "new_line": None},
                    {"kind": "remove", "text": "gone2", "old_line": 2, "new_line": None},
                ]
            }
        ],
        "added": 0,
        "removed": 2,
        "truncated": False,
    }


def test_d8_write_tools_run_prefix_append_and_newline_splitting():
    """D8: Write tools emit 1..N add lines (None/None when Append: True), normalize 'Run ' prefix, and split strictly on '\\n' preserving form feeds and trailing-newline edits."""
    w1 = tool_diff("Write", {"file_path": "/a/b.py", "content": "one\ntwo"})
    assert w1 == {
        "path": "/a/b.py",
        "hunks": [
            {
                "lines": [
                    {"kind": "add", "text": "one", "old_line": None, "new_line": 1},
                    {"kind": "add", "text": "two", "old_line": None, "new_line": 2},
                ]
            }
        ],
        "added": 2,
        "removed": 0,
        "truncated": False,
    }

    w_run = tool_diff("Run write_file", {"Path": "/a/c.py", "Content": "x\ny"})
    assert w_run["path"] == "/a/c.py"
    assert [(ln["kind"], ln["old_line"], ln["new_line"], ln["text"]) for ln in w_run["hunks"][0]["lines"]] == [
        ("add", None, 1, "x"),
        ("add", None, 2, "y"),
    ]

    w_code = tool_diff("write_to_file", {"TargetFile": "/a/d.py", "CodeContent": "k\nv"})
    assert w_code["path"] == "/a/d.py"
    assert [ln["new_line"] for ln in w_code["hunks"][0]["lines"]] == [1, 2]

    w_file = tool_diff("File /a/e.txt", {"Content": "hi\nthere"})
    assert w_file["path"] == "/a/e.txt"
    assert [ln["new_line"] for ln in w_file["hunks"][0]["lines"]] == [1, 2]

    # Append: True omits line numbers (old_line: None, new_line: None).
    w_append = tool_diff("write_file", {"Path": "/a/log.txt", "Content": "tail1\ntail2", "Append": True})
    assert w_append["added"] == 2
    assert all(ln["old_line"] is None and ln["new_line"] is None for ln in w_append["hunks"][0]["lines"])

    # Strict '\n' splitting preserves form feeds inside a line and detects trailing-newline edits.
    ff = tool_diff("Edit", {"file_path": "f.py", "old_string": "a\x0cb\nc", "new_string": "a\x0cb\nd"})
    assert any(ln["text"] == "a\x0cb" and ln["kind"] == "context" for h in ff["hunks"] for ln in h["lines"])

    trail = tool_diff("Edit", {"file_path": "f.py", "old_string": "hello", "new_string": "hello\n"})
    assert trail is not None and (trail["added"] > 0 or trail["removed"] > 0)


def test_d8_antigravity_replace_and_edit_file_with_start_line_and_chat_reader():
    """D8: replace_file_content/multi_replace_file_content use StartLine; edit_file supports single and Edits list; ChatReader applies 'starting at line N' only on non-error single edits."""
    rep = tool_diff(
        "replace_file_content",
        {
            "TargetFile": "/repo/x.py",
            "StartLine": 42,
            "TargetContent": "a\nb\nc",
            "ReplacementContent": "a\nB\nc",
        },
    )
    assert rep["path"] == "/repo/x.py"
    assert rep["hunks"][0]["lines"] == [
        {"kind": "context", "text": "a", "old_line": 42, "new_line": 42},
        {"kind": "remove", "text": "b", "old_line": 43, "new_line": None},
        {"kind": "add", "text": "B", "old_line": None, "new_line": 43},
        {"kind": "context", "text": "c", "old_line": 44, "new_line": 44},
    ]

    multi = tool_diff(
        "multi_replace_file_content",
        {
            "TargetFile": "/repo/m.py",
            "ReplacementChunks": [
                {"StartLine": 10, "TargetContent": "old1", "ReplacementContent": "new1"},
                {"StartLine": 50, "TargetContent": "old2", "ReplacementContent": "new2"},
            ],
        },
    )
    assert len(multi["hunks"]) == 2
    assert multi["hunks"][0]["lines"] == [
        {"kind": "remove", "text": "old1", "old_line": 10, "new_line": None},
        {"kind": "add", "text": "new1", "old_line": None, "new_line": 10},
    ]
    assert multi["hunks"][1]["lines"] == [
        {"kind": "remove", "text": "old2", "old_line": 50, "new_line": None},
        {"kind": "add", "text": "new2", "old_line": None, "new_line": 50},
    ]

    # Single edit_file via ChatReader: starts without line numbers, gets start_line=17 on non-error result.
    reader = ChatReader()
    reader.add(assistant(T0, "m1", [tool_use("e1", "edit_file", {"Path": "/repo/e.py", "Target": "x\ny", "Replacement": "x\nz"})]))
    open_item = next(it for it in reader.items if it.get("id") == "e1")
    assert all(ln["old_line"] is None and ln["new_line"] is None for h in open_item["diff"]["hunks"] for ln in h["lines"])

    reader.add(result(at(T0, 1), "e1", "Made 1 replacement in /repo/e.py starting at line 17 (+1/-1 lines)."))
    assert open_item["diff"]["hunks"][0]["lines"] == [
        {"kind": "context", "text": "x", "old_line": 17, "new_line": 17},
        {"kind": "remove", "text": "y", "old_line": 18, "new_line": None},
        {"kind": "add", "text": "z", "old_line": None, "new_line": 18},
    ]

    # Error result must NOT apply starting at line N.
    reader.add(assistant(at(T0, 2), "m2", [tool_use("e2", "edit_file", {"Path": "/repo/e.py", "Target": "a", "Replacement": "b"})]))
    err_item = next(it for it in reader.items if it.get("id") == "e2")
    reader.add(result(at(T0, 3), "e2", "Failed starting at line 99", is_error=True))
    assert all(ln["old_line"] is None and ln["new_line"] is None for h in err_item["diff"]["hunks"] for ln in h["lines"])

    # Multi-edit Edits list must NOT apply starting at line N.
    reader.add(
        assistant(
            at(T0, 4),
            "m3",
            [
                tool_use(
                    "e3",
                    "File /repo/multi.py",
                    {"Edits": [{"Target": "a", "Replacement": "A"}, {"Target": "b", "Replacement": "B"}]},
                )
            ],
        )
    )
    multi_item = next(it for it in reader.items if it.get("id") == "e3")
    assert multi_item["diff"]["added"] == 2 and multi_item["diff"]["removed"] == 2
    reader.add(result(at(T0, 5), "e3", "Applied 2 edits starting at line 15"))
    assert all(ln["old_line"] is None and ln["new_line"] is None for h in multi_item["diff"]["hunks"] for ln in h["lines"])


def test_d8_claude_structured_patch_diff_and_chat_reader_integration():
    """D8: structured_patch_diff ignores '\\ No newline' lines, handles empty patch, enforces 120x300 bounds, and ChatReader folds toolUseResult.structuredPatch safely."""
    patch = [
        {
            "oldStart": 10,
            "oldLines": 3,
            "newStart": 10,
            "newLines": 4,
            "lines": [
                " ctx",
                "-old",
                "+new1",
                "+new2",
                "\\ No newline at end of file",
                " end",
            ],
        }
    ]
    sp = structured_patch_diff("/repo/a.py", patch)
    assert sp == {
        "path": "/repo/a.py",
        "hunks": [
            {
                "lines": [
                    {"kind": "context", "text": "ctx", "old_line": 10, "new_line": 10},
                    {"kind": "remove", "text": "old", "old_line": 11, "new_line": None},
                    {"kind": "add", "text": "new1", "old_line": None, "new_line": 11},
                    {"kind": "add", "text": "new2", "old_line": None, "new_line": 12},
                    {"kind": "context", "text": "end", "old_line": 12, "new_line": 13},
                ]
            }
        ],
        "added": 2,
        "removed": 1,
        "truncated": False,
    }
    assert structured_patch_diff("/repo/a.py", []) is None

    # ChatReader: Claude Edit gets structuredPatch line numbers on non-error result.
    reader = ChatReader()
    reader.add(
        assistant(
            T0,
            "m1",
            [tool_use("cl1", "Edit", {"file_path": "/repo/a.py", "old_string": "old", "new_string": "new1\nnew2"})],
        )
    )
    edit_item = next(it for it in reader.items if it.get("id") == "cl1")
    assert all(ln["old_line"] is None and ln["new_line"] is None for h in edit_item["diff"]["hunks"] for ln in h["lines"])

    user_rec = result(at(T0, 1), "cl1", "Updated /repo/a.py")
    user_rec["toolUseResult"] = {"filePath": "/repo/a.py", "structuredPatch": patch}
    reader.add(user_rec)
    assert edit_item["diff"] == sp

    # New-file Write with empty structuredPatch: [] preserves initial 1..N diff.
    reader.add(assistant(at(T0, 2), "m2", [tool_use("cl2", "Write", {"file_path": "/repo/new.py", "content": "l1\nl2"})]))
    write_item = next(it for it in reader.items if it.get("id") == "cl2")
    initial_write_diff = dict(write_item["diff"])
    user_write = result(at(T0, 3), "cl2", "Wrote /repo/new.py")
    user_write["toolUseResult"] = {"filePath": "/repo/new.py", "structuredPatch": []}
    reader.add(user_write)
    assert write_item["diff"] == initial_write_diff

    # Two tool_results in one user record: structuredPatch applies ONLY to matching filePath.
    reader.add(
        assistant(
            at(T0, 4),
            "m3",
            [
                tool_use("cl3a", "Edit", {"file_path": "/repo/first.py", "old_string": "x", "new_string": "y"}),
                tool_use("cl3b", "Edit", {"file_path": "/repo/second.py", "old_string": "old", "new_string": "new1\nnew2"}),
            ],
        )
    )
    item_a = next(it for it in reader.items if it.get("id") == "cl3a")
    item_b = next(it for it in reader.items if it.get("id") == "cl3b")
    multi_user = {
        "type": "user",
        "timestamp": at(T0, 5),
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "cl3a", "content": "ok", "is_error": False},
                {"type": "tool_result", "tool_use_id": "cl3b", "content": "ok", "is_error": False},
            ]
        },
        "toolUseResult": {"filePath": "/repo/second.py", "structuredPatch": patch},
    }
    reader.add(multi_user)
    assert all(ln["old_line"] is None and ln["new_line"] is None for h in item_a["diff"]["hunks"] for ln in h["lines"])
    assert item_b["diff"]["path"] == "/repo/second.py"
    assert item_b["diff"]["hunks"] == sp["hunks"]


def test_d8_non_edit_tools_malformed_bounds_and_large_repetitive_performance():
    """D8: non-edit/malformed calls return None; bounds cap at 120x300 preserving exact totals; large repetitive edits finish quickly."""
    assert DIFF_MAX_LINES == 120
    assert DIFF_LINE_CHARS == 300

    for name, inp in (
        ("Bash", {"command": "ls"}),
        ("Read", {"file_path": "/a.py"}),
        ("File /a.py", {"Path": "/a.py"}),
        ("Edit", None),
        ("Edit", "not-a-dict"),
        ("Edit", {"old_string": 123, "new_string": 456}),
        (None, {"content": "x"}),
    ):
        assert tool_diff(name, inp) is None, (name, inp)

    # ChatReader emits no "diff" key on non-edit tool.
    reader = ChatReader()
    reader.add(assistant(T0, "m1", [tool_use("b1", "Bash", {"command": "echo hi"})]))
    bash_item = next(it for it in reader.items if it.get("id") == "b1")
    assert "diff" not in bash_item

    # Bounds: 200 lines of 400 chars each.
    big_content = "\n".join(f"L{i:03d}_" + ("x" * 400) for i in range(200))
    bounded = tool_diff("Write", {"file_path": "/big.txt", "content": big_content})
    assert bounded is not None
    emitted = [ln for h in bounded["hunks"] for ln in h["lines"]]
    assert len(emitted) == DIFF_MAX_LINES
    assert all(len(ln["text"]) <= DIFF_LINE_CHARS for ln in emitted)
    assert bounded["added"] == 200
    assert bounded["removed"] == 0
    assert bounded["truncated"] is True

    # Large repetitive edit performance (must complete well within polling deadline).
    old_rep = "\n".join(["value = 1"] * 1000 + ["marker = 'old'"] + ["value = 1"] * 1000)
    new_rep = "\n".join(["value = 1"] * 1000 + ["marker = 'new'"] + ["value = 1"] * 1000)
    t0 = time.monotonic()
    rep_diff = tool_diff(
        "replace_file_content",
        {
            "TargetFile": "/rep.py",
            "StartLine": 1,
            "TargetContent": old_rep,
            "ReplacementContent": new_rep,
        },
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"large repetitive edit took too long: {elapsed:.3f}s"
    assert rep_diff is not None
    assert rep_diff["added"] == 1 and rep_diff["removed"] == 1
    rem_lines = [ln for h in rep_diff["hunks"] for ln in h["lines"] if ln["kind"] == "remove"]
    add_lines = [ln for h in rep_diff["hunks"] for ln in h["lines"] if ln["kind"] == "add"]
    assert rem_lines[0]["old_line"] == 1001
    assert add_lines[0]["new_line"] == 1001


@needs_node
def test_d8_and_d9_chat_items_diff_gutters_stat_and_empty_result_hiding():
    """D8 & D9: ToolGroup shows .flotilla-diff-stat after {tool.tool}</Tag>; ToolDetails renders line-number gutters (0, 1, or 2 cols) and hides empty/whitespace Result boxes while keeping errors and images."""
    chat_items_src = CHAT_ITEMS_TSX.read_text(encoding="utf-8")
    assert "flotilla-diff-stat" in chat_items_src
    assert "flotilla-diff-ln" in chat_items_src
    got = _run_node(
        r"""
const sb = createTsSandbox({ globals: { window: { addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) } } });
const mod = sb.loadTs(ARGS.chatItems);
const imgMod = sb.loadTs(ARGS.chatImages);
const { toBlocks, ChatBlockView } = mod;
const { ChatImagesProvider } = imgMod;

function renderTool(tool) {
  const blocks = toBlocks([tool], 0);
  return ReactDOMServer.renderToStaticMarkup(
    React.createElement(
      ChatImagesProvider,
      { session: "w1", items: [tool] },
      React.createElement(ChatBlockView, { block: blocks[0], sessions: new Set(), hit: 0 }),
    ),
  );
}

const base = { kind: "tool", ts: "2026-12-16T10:00:00Z", result_ts: "2026-12-16T10:00:01Z", error: false };

const htmlTwoCol = renderTool({
  ...base, id: "t1", tool: "Edit", input: "a.py", result: "Updated",
  diff: {
    path: "a.py",
    hunks: [{ lines: [
      { kind: "context", text: "a", old_line: 10, new_line: 10 },
      { kind: "remove", text: "b", old_line: 11, new_line: null },
      { kind: "add", text: "c", old_line: null, new_line: 11 },
    ]}],
    added: 1, removed: 1, truncated: true,
  },
});

const htmlOneCol = renderTool({
  ...base, id: "t2", tool: "Write", input: "b.py", result: "Wrote",
  diff: {
    path: "b.py",
    hunks: [{ lines: [
      { kind: "add", text: "hello", old_line: null, new_line: 1 },
    ]}],
    added: 1, removed: 0, truncated: false,
  },
});

const htmlNoGutter = renderTool({
  ...base, id: "t3", tool: "Edit", input: "c.py", result: "Edited",
  diff: {
    path: "c.py",
    hunks: [{ lines: [
      { kind: "remove", text: "old", old_line: null, new_line: null },
      { kind: "add", text: "new", old_line: null, new_line: null },
    ]}],
    added: 1, removed: 1, truncated: false,
  },
});

const htmlNullResult = renderTool({ ...base, id: "t4", tool: "Bash", input: "true", result: null });
const htmlBlankResult = renderTool({ ...base, id: "t5", tool: "Bash", input: "true", result: "   \n\t  " });
const htmlEmptyError = renderTool({ ...base, id: "t6", tool: "Bash", input: "false", result: "", error: true });
const htmlEmptyWithImage = renderTool({
  ...base, id: "t7", tool: "Screenshot", input: "take", result: "",
  images: [{ k: "img-1", media_type: "image/png", bytes: 1024 }],
});
const htmlNonEmpty = renderTool({ ...base, id: "t8", tool: "Bash", input: "echo ok", result: "hello world" });

console.log(JSON.stringify({
  htmlTwoCol,
  htmlOneCol,
  htmlNoGutter,
  htmlNullResult,
  htmlBlankResult,
  htmlEmptyError,
  htmlEmptyWithImage,
  htmlNonEmpty,
}));
""",
        {
            "chatItems": str(CHAT_ITEMS_TSX),
            "chatImages": str(SRC / "entities" / "sessions" / "ChatImages.tsx"),
        },
    )

    # D8: diff stat, diff container, truncated hint, and 2-col / 1-col / 0-col gutters.
    ln_cell_re = re.compile(r'class="[^"]*\bflotilla-diff-ln\b[^"]*"')
    assert 0 <= got["htmlTwoCol"].find(">Edit<") < got["htmlTwoCol"].find("flotilla-diff-stat")
    assert "+1" in got["htmlTwoCol"] and "-1" in got["htmlTwoCol"]
    assert "flotilla-diff" in got["htmlTwoCol"]
    assert "Truncated" in got["htmlTwoCol"]
    assert len(ln_cell_re.findall(got["htmlTwoCol"])) == 6  # 3 lines * 2 gutter columns
    assert len(ln_cell_re.findall(got["htmlOneCol"])) == 1  # 1 line * 1 gutter column
    assert len(ln_cell_re.findall(got["htmlNoGutter"])) == 0  # no gutter when no line numbers

    # D9: empty/whitespace Result boxes hidden; error & images preserved; non-empty Result shown.
    for empty_html in (got["htmlNullResult"], got["htmlBlankResult"]):
        assert "Result" not in empty_html
        assert "no result yet" not in empty_html
        assert empty_html.count("flotilla-chat-code") <= 1  # only Input <pre>, no Result <pre>
    assert "The tool returned an error." in got["htmlEmptyError"]
    assert "Result" not in got["htmlEmptyError"]
    assert "flotilla-chat-image" in got["htmlEmptyWithImage"]
    assert "image/png" in got["htmlEmptyWithImage"]
    assert "Result" not in got["htmlEmptyWithImage"]
    assert "Result" in got["htmlNonEmpty"]
    assert "hello world" in got["htmlNonEmpty"]


# =============================================================================
# D10: Hide non-blocked Antigravity: individual quota
# =============================================================================


@needs_node
def test_d10_visible_usage_limits_and_wiring_in_usage_page_and_shell():
    """D10: visibleUsageLimits hides non-blocked/expired agy_individual_quota while keeping active rejected/allowed_warning and all other limits; both UsageLeftPage and Shell TopBarUsage wire it."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const now = Date.parse("2026-12-16T12:00:00.000Z");
const mk = (type, status, resets_at, util = 0.5) => ({
  type, utilization: util, status, resets_at, updated: null, checked: null, source_session: null,
});

const limits = [
  mk("five_hour", "allowed", Math.floor(now / 1000) + 3600, 0.2),
  mk("agy_gemini_5h", "allowed", Math.floor(now / 1000) - 60, 0.9),
  mk("agy_individual_quota", "rejected", Math.floor(now / 1000) - 60, 1.0), // expired -> hidden
  mk("agy_individual_quota", "rejected", "2026-12-16T11:00:00.000Z", 1.0), // expired ISO -> hidden
  mk("agy_individual_quota", "allowed", Math.floor(now / 1000) + 3600, 0.0), // allowed -> hidden
  mk("agy_individual_quota", null, null, 0.0), // null status -> hidden
  mk("agy_individual_quota", "rejected", Math.floor(now / 1000) + 1800, 1.0), // active rejected -> kept
  mk("agy_individual_quota", "allowed_warning", Math.floor(now / 1000) + 1800, 0.85), // active warning -> kept
  mk("agy_individual_quota", "rejected", null, 1.0), // no resets_at rejected -> kept
];

const out = mod.visibleUsageLimits(limits, now);
console.log(JSON.stringify(out.map((l) => [l.type, l.status, l.resets_at])));
""",
        {"file": str(USAGE_MODEL_TS)},
    )
    now_sec = 1797422400  # 2026-12-16T12:00:00Z
    assert got == [
        ["five_hour", "allowed", now_sec + 3600],
        ["agy_gemini_5h", "allowed", now_sec - 60],
        ["agy_individual_quota", "rejected", now_sec + 1800],
        ["agy_individual_quota", "allowed_warning", now_sec + 1800],
        ["agy_individual_quota", "rejected", None],
    ]

    usage_src = USAGE_LEFT_PAGE_TSX.read_text(encoding="utf-8")
    assert "visibleUsageLimits" in usage_src
    assert "data.last_rejection" in usage_src or "last_rejection" in usage_src
    assert "data.history" in usage_src or ".history" in usage_src

    shell_src = SHELL_TSX.read_text(encoding="utf-8")
    assert "visibleUsageLimits" in shell_src
    assert re.search(
        r"visibleUsageLimits\([^)]*\)\s*\.map\(\s*\(limit\)\s*=>\s*(?:\w+\.)?effectiveLimit\(\s*limit\s*,\s*now\s*\)\s*\)",
        shell_src,
    ), "Shell.tsx TopBarUsage must chain visibleUsageLimits(...).map((limit) => effectiveLimit(limit, now))"


# =============================================================================
# D11: Hypothesis property tests
# =============================================================================

_LINE_ALPHABET = string.ascii_letters + string.digits + " _-\t\x0c"
_TEXT_LINE = st.text(alphabet=_LINE_ALPHABET, max_size=40)
_DOC_TEXT = st.lists(_TEXT_LINE, max_size=25).map("\n".join)


@given(
    old_text=_DOC_TEXT,
    new_text=_DOC_TEXT,
    start_line=st.one_of(st.none(), st.integers(min_value=1, max_value=10000)),
)
def test_d11_property_tool_diff_bounds_indentation_and_line_numbers(old_text, new_text, start_line):
    """D11 (Hypothesis): tool_diff maintains exact bounds, non-negative counts, identical-text zero counts, verbatim indentation, and monotonic line numbers >= start_line."""
    res = tool_diff(
        "edit_file",
        {"Path": "/prop.py", "Target": old_text, "Replacement": new_text},
        start_line=start_line,
    )
    assert res is not None
    assert res["added"] >= 0
    assert res["removed"] >= 0

    emitted = [ln for h in res["hunks"] for ln in h["lines"]]
    assert len(emitted) <= DIFF_MAX_LINES
    for ln in emitted:
        assert ln["kind"] in ("context", "add", "remove")
        assert len(ln["text"]) <= DIFF_LINE_CHARS

    if old_text == new_text:
        assert res["added"] == 0 and res["removed"] == 0

    # Multi-space indentation preserved verbatim for non-truncated lines.
    old_lines = old_text.split("\n")
    new_lines = new_text.split("\n")
    if len(old_lines) + len(new_lines) <= DIFF_MAX_LINES and all(len(s) <= DIFF_LINE_CHARS for s in old_lines + new_lines):
        assert res["truncated"] is False
    for ln in emitted:
        if len(ln["text"]) < DIFF_LINE_CHARS:
            if ln["kind"] == "remove":
                assert ln["text"] in old_lines
            elif ln["kind"] == "add":
                assert ln["text"] in new_lines
            else:
                assert ln["text"] in old_lines and ln["text"] in new_lines

    if start_line is not None:
        for h in res["hunks"]:
            prev_old = start_line - 1
            prev_new = start_line - 1
            for ln in h["lines"]:
                if ln["kind"] == "context":
                    assert ln["old_line"] is not None and ln["new_line"] is not None
                    assert ln["old_line"] >= start_line and ln["new_line"] >= start_line
                    assert ln["old_line"] > prev_old and ln["new_line"] > prev_new
                    prev_old, prev_new = ln["old_line"], ln["new_line"]
                elif ln["kind"] == "remove":
                    assert ln["old_line"] is not None and ln["new_line"] is None
                    assert ln["old_line"] >= start_line and ln["old_line"] > prev_old
                    prev_old = ln["old_line"]
                else:
                    assert ln["new_line"] is not None and ln["old_line"] is None
                    assert ln["new_line"] >= start_line and ln["new_line"] > prev_new
                    prev_new = ln["new_line"]


@given(
    name=st.one_of(st.none(), st.integers(), st.sampled_from(["Edit", "Write", "Bash", "edit_file", "replace_file_content"])),
    tool_input=st.recursive(
        st.one_of(st.none(), st.booleans(), st.integers(-5, 50), st.text(max_size=60)),
        lambda children: st.one_of(
            st.lists(children, max_size=4),
            st.dictionaries(
                st.sampled_from(
                    [
                        "path",
                        "file_path",
                        "Path",
                        "diff",
                        "changes",
                        "kind",
                        "type",
                        "content",
                        "old_string",
                        "new_string",
                        "Target",
                        "Replacement",
                        "Edits",
                        "StartLine",
                    ]
                ),
                children,
                max_size=5,
            ),
        ),
        max_leaves=10,
    ),
)
def test_d11_property_tool_diff_never_raises_on_malformed_inputs(name, tool_input):
    """D11 (Hypothesis): tool_diff never raises on arbitrary malformed inputs and returns None or a valid bounded diff."""
    res = tool_diff(name, tool_input)
    if res is not None:
        assert isinstance(res, dict)
        assert res["added"] >= 0 and res["removed"] >= 0
        emitted = [ln for h in res["hunks"] for ln in h["lines"]]
        assert len(emitted) <= DIFF_MAX_LINES
        assert all(len(ln["text"]) <= DIFF_LINE_CHARS for ln in emitted)


_WORD = st.text(alphabet=string.ascii_lowercase + string.digits + "-_/", min_size=0, max_size=12)
_GIT_COMMIT = st.fixed_dictionaries(
    {
        "id": st.text(alphabet="abcdef0123456789", min_size=4, max_size=8),
        "kind": st.just("commit"),
        "repo": _WORD,
        "branch": _WORD,
        "hash": st.text(alphabet="abcdef0123456789", min_size=8, max_size=16),
        "message": _WORD,
        "ts": st.just("2026-12-16T10:00:00Z"),
        "tool_id": st.just("t1"),
        "agent_id": st.none(),
        "pushed": st.booleans(),
    }
)
_GIT_PUSH = st.fixed_dictionaries(
    {
        "id": st.text(alphabet="abcdef0123456789", min_size=4, max_size=8),
        "kind": st.just("push"),
        "repo": _WORD,
        "branch": _WORD,
        "remote": _WORD,
        "commits": st.lists(
            st.fixed_dictionaries({"hash": st.text(alphabet="abcdef0123456789", min_size=4, max_size=10), "message": _WORD}),
            max_size=3,
        ),
        "ts": st.just("2026-12-16T10:00:00Z"),
        "tool_id": st.just("t2"),
        "agent_id": st.none(),
    }
)
_GIT_MR = st.fixed_dictionaries(
    {
        "id": st.text(alphabet="abcdef0123456789", min_size=4, max_size=8),
        "kind": st.just("merge_request"),
        "repo": st.one_of(st.none(), _WORD),
        "project": _WORD,
        "number": st.integers(min_value=1, max_value=999),
        "title": st.one_of(st.none(), _WORD),
        "state": st.sampled_from(["opened", "merged", "closed"]),
        "pipeline_status": st.one_of(st.none(), st.sampled_from(["success", "failed", "running"])),
        "url": _WORD,
        "live_unavailable": st.booleans(),
        "ts": st.just("2026-12-16T10:00:00Z"),
        "tool_id": st.just("t3"),
        "agent_id": st.none(),
    }
)


def _is_subsequence(sub: list, full: list) -> bool:
    it = iter(full)
    return all(any(x == item for x in it) for item in sub)


@needs_node
@given(
    data=st.fixed_dictionaries(
        {
            "commits": st.lists(_GIT_COMMIT, max_size=6),
            "pushes": st.lists(_GIT_PUSH, max_size=4),
            "merge_requests": st.lists(_GIT_MR, max_size=4),
        }
    ),
    q1=st.text(alphabet=string.ascii_letters + string.digits + " !", max_size=12),
    q2=st.text(alphabet=string.ascii_letters + string.digits + " !", max_size=12),
    ws=st.text(alphabet=" \t\n", max_size=5),
)
def test_d11_property_filter_git_activity_monotonic_and_order_preserving(data, q1, q2, ws):
    """D11 (Hypothesis): filterGitActivity returns order-preserving subsets, identity on whitespace query, and monotonic counts when adding words."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const { data, q1, q2, ws } = ARGS;
const fWs = mod.filterGitActivity(data, ws);
const f1 = mod.filterGitActivity(data, q1);
const f12 = mod.filterGitActivity(data, q1 + " " + q2);
console.log(JSON.stringify({
  wsSameRef: fWs === data,
  f1,
  f12,
}));
""",
        {"file": str(GIT_FILTER_TS), "data": data, "q1": q1, "q2": q2, "ws": ws},
    )
    assert got["wsSameRef"] is True
    for section in ("commits", "pushes", "merge_requests"):
        assert _is_subsequence(got["f1"][section], data[section])
        assert _is_subsequence(got["f12"][section], got["f1"][section])
        assert len(got["f12"][section]) <= len(got["f1"][section])


_ACTION = st.fixed_dictionaries(
    {
        "id": st.text(alphabet=string.ascii_lowercase + string.digits + "-", min_size=1, max_size=8),
        "label": st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=24),
        "keywords": st.lists(st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8), max_size=3),
        "disabled": st.booleans(),
    }
)


@needs_node
@given(
    actions=st.lists(_ACTION, max_size=8, unique_by=lambda a: a["id"]),
    query=st.text(alphabet=string.ascii_letters + " >", max_size=14),
)
def test_d11_property_match_actions_excludes_disabled_and_valid_ranges(actions, query):
    """D11 (Hypothesis): matchActions excludes disabled actions and produces sorted non-overlapping labelRanges within [0, label.length]."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const Q = sb.loadTs(ARGS.file);
console.log(JSON.stringify(Q.matchActions(ARGS.actions, ARGS.query)));
""",
        {"file": str(QUICK_SWITCH_TS), "actions": actions, "query": query},
    )
    by_id = {a["id"]: a for a in actions}
    seen: set[str] = set()
    for m in got:
        aid = m["id"]
        assert aid in by_id and aid not in seen
        seen.add(aid)
        action = by_id[aid]
        assert action["disabled"] is False
        prev_end = -1
        for start, end in m["labelRanges"]:
            assert 0 <= start < end <= len(action["label"])
            assert start > prev_end
            prev_end = end


@needs_node
@given(
    overrides=st.fixed_dictionaries(
        {
            "guardrails": st.one_of(st.none(), st.sampled_from(["off", "observe", "ask"])),
            "compact_context_tokens": st.one_of(st.none(), st.integers(min_value=0, max_value=500000)),
            "auto_continue": st.one_of(st.none(), st.booleans()),
            "continue_week_left_pct": st.one_of(st.none(), st.integers(min_value=0, max_value=100)),
            "auto_reload": st.one_of(st.none(), st.booleans()),
            "auto_hibernate": st.one_of(st.none(), st.booleans()),
            "auto_hibernate_minutes": st.one_of(st.none(), st.integers(min_value=1, max_value=1440)),
            "delegate_agy": st.one_of(st.none(), st.booleans()),
            "new_message_alert": st.one_of(st.none(), st.booleans()),
            "new_message_alert_minutes": st.one_of(st.none(), st.integers(min_value=0, max_value=60)),
        }
    ),
    window=st.one_of(st.none(), st.integers(min_value=0, max_value=1000000)),
    drop_nulls=st.booleans(),
)
def test_d11_property_active_override_pills_invariants(overrides, window, drop_nulls):
    """D11 (Hypothesis): activeOverridePills returns [] when all overrides are null/undefined, keeps canonical key order, and never duplicates keys."""
    payload = {k: v for k, v in overrides.items() if not (drop_nulls and v is None)}
    if window is not None:
        payload["context"] = {"window": window}
    elif not drop_nulls:
        payload["context"] = None

    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
console.log(JSON.stringify(mod.activeOverridePills(ARGS.payload)));
""",
        {"file": str(SESSION_SETTINGS_TS), "payload": payload},
    )
    canonical = ["guardrails", "compact", "continue", "reload", "hibernate", "delegate", "message_alert"]
    keys = [p["key"] for p in got]
    assert len(keys) == len(set(keys))
    assert [k for k in canonical if k in keys] == keys
    assert all(isinstance(p["label"], str) and p["label"].strip() for p in got)
    if all(v is None for v in overrides.values()):
        assert got == []


@needs_node
@given(
    limits=st.lists(
        st.fixed_dictionaries(
            {
                "type": st.sampled_from(["agy_individual_quota", "agy_gemini_5h", "five_hour", "seven_day", "codex_5h"]),
                "utilization": st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
                "status": st.one_of(st.none(), st.sampled_from(["allowed", "allowed_warning", "rejected"])),
                "resets_at": st.one_of(st.none(), st.integers(min_value=1_797_400_000, max_value=1_797_450_000)),
                "updated": st.none(),
                "checked": st.none(),
                "source_session": st.none(),
            }
        ),
        max_size=12,
    ),
    now_sec=st.integers(min_value=1_797_410_000, max_value=1_797_440_000),
)
def test_d11_property_visible_usage_limits_invariants(limits, now_sec):
    """D11 (Hypothesis): visibleUsageLimits never drops non-agy_individual_quota limits and keeps agy_individual_quota iff effective status is rejected or allowed_warning."""
    now_ms = now_sec * 1000
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const out = mod.visibleUsageLimits(ARGS.limits, ARGS.nowMs);
const effective = ARGS.limits.map((l) => mod.effectiveLimit(l, ARGS.nowMs));
console.log(JSON.stringify({ out, effective }));
""",
        {"file": str(USAGE_MODEL_TS), "limits": limits, "nowMs": now_ms},
    )
    expected = [
        lim
        for lim, eff in zip(limits, got["effective"])
        if lim["type"] != "agy_individual_quota" or eff["status"] in ("rejected", "allowed_warning")
    ]
    assert got["out"] == expected


_EFFORTS = ("low", "medium", "high", "max", "xhigh")
_BASE_MODEL = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=3, max_size=10).map(lambda s: f"m-{s}")


@needs_node
@given(
    specs=st.lists(
        st.tuples(_BASE_MODEL, st.lists(st.sampled_from(_EFFORTS), unique=True, max_size=4)),
        min_size=1,
        max_size=5,
        unique_by=lambda t: t[0],
    )
)
def test_d11_property_split_model_effort_round_trips_every_catalog_id(specs):
    """D11 (Hypothesis): splitModelEffort + resolveCatalogModelId round-trips every catalog model ID without losing any model."""
    models = []
    for base, efforts in specs:
        if not efforts:
            models.append({"id": base, "label": base.upper()})
        else:
            for eff in efforts:
                models.append({"id": f"{base}-{eff}", "label": f"{base.upper()} ({eff.title()})"})
    reported = {"models": models, "default": models[0]["id"]}

    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);
const { reported } = ARGS;
const roundTrips = reported.models.map((m) => {
  const split = mod.splitModelEffort(reported, m.id);
  const resolved = mod.resolveCatalogModelId(split, split.currentBase, split.currentEffort, reported.default);
  return { id: m.id, resolved };
});
const split0 = mod.splitModelEffort(reported, reported.models[0].id);
const allVariantIds = split0.models.flatMap((m) =>
  m.efforts.length ? Object.values(m.variantIds) : [m.value]
);
console.log(JSON.stringify({ roundTrips, allVariantIds }));
""",
        {"file": str(MODEL_EFFORT_TS), "reported": reported},
    )
    for rt in got["roundTrips"]:
        assert rt["resolved"] == rt["id"], rt
    assert sorted(got["allVariantIds"]) == sorted(m["id"] for m in models)


# =============================================================================
# D12 & D13: Theme tokens, docs, zero left-sidebar files, transparent nav track
# =============================================================================


def test_d12_no_left_sidebar_pure_helper_isolation_css_tokens_and_docs():
    """D12: no left-sidebar files/wrappers, pure helpers have zero React/antd/board UI imports, new CSS uses only theme tokens/transparent, and docs are updated."""
    sessions_dir = SRC / "entities" / "sessions"
    for forbidden in ("SessionSidebar.tsx", "sessionSidebar.ts", "subagentPeek.ts"):
        assert not (sessions_dir / forbidden).exists(), f"Forbidden file must not exist: {forbidden}"

    css_text = STYLES_CSS.read_text(encoding="utf-8")
    assert ".flotilla-studio-body" not in css_text

    # Pure helper modules must have zero React, antd, or board UI imports.
    for pure_file in (GIT_FILTER_TS, SESSION_SETTINGS_TS, QUICK_SWITCH_TS, MODEL_EFFORT_TS):
        src = pure_file.read_text(encoding="utf-8")
        assert not re.search(r"from\s+['\"](?:react|antd|@ant-design|#board-ui)", src), (
            f"{pure_file.name} must not import React, antd, or board UI"
        )

    # New/modified CSS rules must not contain raw hex/rgb/hsl color literals.
    new_prefixes = (
        ".flotilla-side-head",
        ".flotilla-git-",
        ".flotilla-override-",
        ".flotilla-diff",
        ".flotilla-live-dot",
        ".flotilla-nav .ant-segmented",
    )
    raw_color_re = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\s*\(|\bhsla?\s*\(")
    new_classes: set[str] = set()
    for sel, _decls, body in _css_rules(css_text):
        if any(p in sel for p in new_prefixes):
            assert not raw_color_re.search(body), f"Raw color literal in {sel}: {body!r}"
            for cls in re.findall(r"\.flotilla-[a-z0-9-]+", sel):
                if cls != ".flotilla-nav":
                    new_classes.add(cls)
    assert new_classes, "Expected new .flotilla-* CSS rules in frontend/src/styles.css"

    # Every new .flotilla-* class is documented under ## Local classes in frontend/docs/panel-ui.md.
    panel_doc = PANEL_UI_DOC.read_text(encoding="utf-8")
    assert "MessageAlertDialog.tsx" not in panel_doc, "Stale MessageAlertDialog.tsx reference must be updated in panel-ui.md"
    assert "SessionSettingsDialog.tsx" in panel_doc
    section = re.search(r"^## Local classes\s*$([\s\S]*?)(?=^## |\Z)", panel_doc, flags=re.M)
    assert section is not None, "Missing '## Local classes' in frontend/docs/panel-ui.md"
    local_classes_doc = section.group(1)
    for cls in sorted(new_classes):
        assert cls in local_classes_doc, f"{cls} must be documented under ## Local classes in frontend/docs/panel-ui.md"

    # docs/api.md documents optional diff field with old_line and new_line on tool items.
    api_doc = API_DOC.read_text(encoding="utf-8")
    assert "old_line" in api_doc and "new_line" in api_doc and "diff" in api_doc


def test_d13_transparent_top_nav_track():
    """D13: .flotilla-nav .ant-segmented sets transparent background."""
    rules = _css_rules(STYLES_CSS.read_text(encoding="utf-8"))
    matched = [decls for sel, decls, _ in rules if ".flotilla-nav .ant-segmented" in sel]
    assert matched, "Missing .flotilla-nav .ant-segmented rule in frontend/src/styles.css"
    combined = {}
    for d in matched:
        combined.update(d)
    bg = combined.get("background") or combined.get("background-color") or ""
    assert bg.lower() == "transparent", combined


# =============================================================================
# D14: Compact polling status dot with hover tooltip (LiveDot)
# =============================================================================


@needs_node
def test_d14_live_dot_tones_fallback_and_ssr_stub_safety():
    """D14: Render polling dots and full warning/error statuses through the shared board API."""
    got = _run_node(
        r"""
const now = 1700000000000;
const globals = { Date: class extends Date { static now() { return now; } } };
const board = createTsSandbox({ globals }).loadTs(path.join(SRC, "ui/board/index.ts"));
const { LiveDot } = createTsSandbox({ globals, mocks: { "#board-ui": board } }).loadTs(ARGS.file);
const render = (component, props) => ReactDOMServer.renderToStaticMarkup(React.createElement(component, props));
const result = { hasStatusHelper: typeof board.liveStatusOf === "function" };
for (const [key, fields] of Object.entries({
  ok: { data: {}, updatedAt: now },
  idle: { loading: true },
  missing: {},
  warning: { data: {}, updatedAt: now, error: "offline" },
  error: { data: {}, updatedAt: now - 300000, error: "offline" },
})) {
  const resource = { data: null, updatedAt: null, loading: false, error: null, ...fields };
  const props = { resource, intervalMs: 3000, what: "Chat" };
  result[key] = render(LiveDot, props);
  result[key + "Status"] = render(board.LiveStatus, { ...props, mode: "polling" });
}
console.log(JSON.stringify(result));
""",
        {"file": str(LIVE_DOT_TSX)},
    )
    assert got["hasStatusHelper"] is True
    for key, tone, label in (
        ("ok", "ok", "Every 3 s"),
        ("idle", "idle", "Loading…"),
        ("missing", "idle", "Loading…"),
    ):
        assert f"flotilla-live-dot--{tone}" in got[key]
        assert 'role="status"' in got[key]
        assert f'aria-label="Chat: {label}"' in got[key]
        assert 'data-tooltip-title="1"' in got[key] and "<div>Chat</div>" in got[key]
        assert got[key] != got[key + "Status"]
    assert "Last updated just now" in got["ok"]
    for key, label in (("warning", "Update failed"), ("error", "Not updating")):
        assert got[key] == got[key + "Status"]
        assert label in got[key] and "offline" in got[key]
        assert f'data-color="{key}"' in got[key]

    # SessionView and DoingPanel use LiveDot instead of polling LiveStatus pills.
    header_src = SESSION_HEADER_TSX.read_text(encoding="utf-8")
    doing_src = DOING_PANEL_TSX.read_text(encoding="utf-8")
    assert "<LiveDot" in header_src
    assert "<LiveDot" in doing_src
    for src in (header_src, doing_src, SESSION_VIEW_TSX.read_text(encoding="utf-8")):
        assert not re.search(r"<LiveStatus\b[^>]*mode\s*=\s*['\"]polling['\"]", src)


# =============================================================================
# D15: Auto-sized Model selector, split catalog Model + Effort, deduplicated Speaks with
# =============================================================================


@needs_node
def test_d15_model_effort_helpers_and_catalog_resolution():
    """D15: parseEffortSuffix, splitModelEffort, resolveCatalogModelId, and modelInputWidth handle Antigravity and plain catalogs accurately."""
    got = _run_node(
        r"""
const sb = createTsSandbox();
const mod = sb.loadTs(ARGS.file);

const agyCatalog = {
  default: "gemini-4-neon-medium",
  models: [
    { id: "gemini-4-neon-low", name: "Gemini 4 Neon (Low)" },
    { id: "gemini-4-neon-medium", name: "Gemini 4 Neon (Medium)" },
    { id: "gemini-4-neon-high", name: "Gemini 4 Neon (High)" },
    { id: "gemini-4-carbon-high", name: "Gemini 4 Carbon (High)" },
    { id: "claude-opus-4-6", name: "Claude Opus 4.6" },
  ],
};
const plainCatalog = {
  default: "claude-opus-4-6",
  models: [
    { id: "claude-opus-4-6", name: "Claude Opus 4.6" },
    { id: "claude-sonnet-4-6", name: "Claude Sonnet 4.6" },
  ],
};
const mixedCatalog = {
  default: "gemini-4-neon-high",
  models: [
    { id: "gemini-4-neon-low", name: "Gemini 4 Neon (Low)" },
    { id: "gemini-4-neon-high", name: "Gemini 4 Neon (High)" },
    { id: "gemini-3-flash", name: "Gemini 3 Flash" },
  ],
};

const splitNeon = mod.splitModelEffort(agyCatalog, "gemini-4-neon-medium");
const splitClaude = mod.splitModelEffort(agyCatalog, "claude-opus-4-6");
const splitPlain = mod.splitModelEffort(plainCatalog, "claude-opus-4-6");
const splitUndef = mod.splitModelEffort(undefined, "custom-1");
const splitCustomSuffixOnBare = mod.splitModelEffort(mixedCatalog, "gemini-3-flash-low");

console.log(JSON.stringify({
  pLow: mod.parseEffortSuffix("gemini-4-neon-low"),
  pMed: mod.parseEffortSuffix("gemini-4-neon-medium"),
  pHighUpper: mod.parseEffortSuffix("gemini-4-carbon-HIGH"),
  pMax: mod.parseEffortSuffix("model-max"),
  pXhigh: mod.parseEffortSuffix("model-xhigh"),
  pPlain: mod.parseEffortSuffix("claude-opus-4-6"),
  splitNeon,
  splitClaude,
  splitPlainHasVariants: splitPlain.hasEffortVariants,
  splitUndef,
  splitCustomSuffixOnBare,
  resolvePreferred: mod.resolveCatalogModelId(splitNeon, "gemini-4-neon", "low", agyCatalog.default),
  resolveDefaultFallback: mod.resolveCatalogModelId(splitNeon, "gemini-4-neon", "max", agyCatalog.default),
  resolvePriorityHigh: mod.resolveCatalogModelId(splitNeon, "gemini-4-neon", null, "claude-opus-4-6"),
  resolveCarbon: mod.resolveCatalogModelId(splitNeon, "gemini-4-carbon", "low", agyCatalog.default),
  resolvePlain: mod.resolveCatalogModelId(splitNeon, "claude-opus-4-6", "high", agyCatalog.default),
  resolveUnknown: mod.resolveCatalogModelId(splitNeon, "custom-model-v9", "high", null),
  wEmpty: mod.modelInputWidth(""),
  wShort: mod.modelInputWidth("short"),
  wClaude: mod.modelInputWidth("claude-opus-4-6"),
  wNeon: mod.modelInputWidth("gemini-4-neon-high"),
  wHuge: mod.modelInputWidth("x".repeat(50)),
}));
""",
        {"file": str(MODEL_EFFORT_TS)},
    )
    assert got["pLow"] == {"base": "gemini-4-neon", "effort": "low"}
    assert got["pMed"] == {"base": "gemini-4-neon", "effort": "medium"}
    assert got["pHighUpper"] == {"base": "gemini-4-carbon", "effort": "high"}
    assert got["pMax"] == {"base": "model", "effort": "max"}
    assert got["pXhigh"] == {"base": "model", "effort": "xhigh"}
    assert got["pPlain"] == {"base": "claude-opus-4-6", "effort": None}

    assert got["splitNeon"]["hasEffortVariants"] is True
    assert [m["value"] for m in got["splitNeon"]["models"]] == [
        "gemini-4-neon",
        "gemini-4-carbon",
        "claude-opus-4-6",
    ]
    labels = [m["label"] for m in got["splitNeon"]["models"]]
    for expected_name, actual_label in zip(
        ["Gemini 4 Neon", "Gemini 4 Carbon", "Claude Opus 4.6"],
        labels,
        strict=True,
    ):
        assert expected_name in actual_label, actual_label
        assert not re.search(r"\((?:Low|Medium|High)\)", actual_label, re.I), actual_label
    assert got["splitNeon"]["currentBase"] == "gemini-4-neon"
    assert got["splitNeon"]["currentEffort"] == "medium"
    assert got["splitNeon"]["currentEfforts"] == ["low", "medium", "high"]

    assert got["splitClaude"]["currentBase"] == "claude-opus-4-6"
    assert got["splitClaude"]["currentEffort"] is None
    assert got["splitClaude"]["currentEfforts"] == []
    assert got["splitPlainHasVariants"] is False
    assert got["splitUndef"]["hasEffortVariants"] is False
    assert got["splitUndef"]["models"] == []

    # Custom suffixed model matching a bare catalog model (efforts.length === 0) must NOT strip -low.
    assert got["splitCustomSuffixOnBare"]["hasEffortVariants"] is True
    assert got["splitCustomSuffixOnBare"]["currentBase"] == "gemini-3-flash-low"
    assert got["splitCustomSuffixOnBare"]["currentEffort"] is None
    assert got["splitCustomSuffixOnBare"]["currentEfforts"] == []

    assert got["resolvePreferred"] == "gemini-4-neon-low"
    assert got["resolveDefaultFallback"] == "gemini-4-neon-medium"
    assert got["resolvePriorityHigh"] == "gemini-4-neon-high"
    assert got["resolveCarbon"] == "gemini-4-carbon-high"
    assert got["resolvePlain"] == "claude-opus-4-6"
    assert got["resolveUnknown"] == "custom-model-v9"

    assert got["wEmpty"] == 130
    assert got["wShort"] == 130
    assert got["wClaude"] == round(len("claude-opus-4-6") * 7.8 + 34)
    assert got["wNeon"] == round(len("gemini-4-neon-high") * 7.8 + 34)
    assert got["wHuge"] == 260


def test_d15_model_effort_capability_gating_and_deduplicated_header_speaks_with():
    """D15: ModelEffort uses modelInputWidth and capability-gated splitModelEffort (no driver branching); SessionView removes duplicate SpeaksWithEditor from .flotilla-session-head."""
    me_src = MODEL_EFFORT_TSX.read_text(encoding="utf-8")
    me_code = re.sub(r"//.*?$|/\*[\s\S]*?\*/", "", me_src, flags=re.M)
    assert "modelInputWidth" in me_code
    assert "width: 130" not in me_code
    assert "splitModelEffort" in me_code
    assert "resolveCatalogModelId" in me_code
    assert "set_model" in me_code and "set_effort" in me_code
    assert "antigravity" not in me_code.lower(), "ModelEffort.tsx must gate on capabilities, never branch on driver name"
    assert "session.agent" not in me_code, "ModelEffort.tsx must gate on capabilities, never branch on session.agent"

    view_src = SESSION_HEADER_TSX.read_text(encoding="utf-8")
    head_match = re.search(
        r"className\s*=\s*(?:[\"'][^\"']*|\{[^}]*)\bflotilla-session-head\b",
        view_src,
    )
    assert head_match is not None
    assert "SpeaksWithEditor" not in view_src
    assert "SpeaksWithEditor" not in SESSION_VIEW_TSX.read_text(encoding="utf-8")
    assert "<SpeaksWithEditor" in SESSION_DETAILS_TSX.read_text(encoding="utf-8")


# =============================================================================
# D16: Device-local setting to hide/show the top session tab bar
# =============================================================================


@needs_node
def test_d16_tab_strip_prefs_parsing_persistence_sync_and_error_safety():
    """D16: parseShowTabStrip defaults to true and returns false only for 'false'/'0'; setShowTabStrip persists, notifies subscribers, syncs across tabs, and handles storage throws."""
    got = _run_node(
        r"""
const store = new Map();
const writes = [];
const fakeLS = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { writes.push([k, v]); store.set(k, String(v)); },
};
const win = Object.assign(new EventTarget(), { localStorage: fakeLS });
let sub = null;
let snap = null;
const sb = createTsSandbox({
  reactOverride: {
    useSyncExternalStore(s, g) { sub = s; snap = g; return g(); },
  },
  globals: { localStorage: fakeLS, window: win, addEventListener: win.addEventListener.bind(win) },
});
const mod = sb.loadTs(ARGS.file);

const initial = mod.useShowTabStrip();
let count = 0;
const unsub = sub(() => { count += 1; });
mod.setShowTabStrip(false);
const afterFalse = snap();
mod.setShowTabStrip(true);
const afterTrue = snap();

// Cross-tab storage update to 'false'
store.set("flotilla.show-tab-strip", "false");
win.dispatchEvent(Object.assign(new Event("storage"), {
  key: "flotilla.show-tab-strip",
  newValue: "false",
  storageArea: fakeLS,
}));
const afterRemoteFalse = snap();

// Clear event (key === null) resets to true
store.clear();
win.dispatchEvent(Object.assign(new Event("storage"), {
  key: null,
  newValue: null,
  storageArea: fakeLS,
}));
const afterClear = snap();
unsub();

// Reimport restores false
store.set("flotilla.show-tab-strip", "false");
sb.clearCache();
const restoredFalse = sb.loadTs(ARGS.file).getShowTabStrip();

// Throwing setItem keeps in-memory state
const throwLS = { getItem: () => null, setItem: () => { throw new Error("denied"); } };
const sbThrow = createTsSandbox({ globals: { localStorage: throwLS, window: Object.assign(new EventTarget(), { localStorage: throwLS }) } });
const modThrow = sbThrow.loadTs(ARGS.file);
let threw = false;
try { modThrow.setShowTabStrip(false); } catch { threw = true; }
const memAfterThrow = modThrow.getShowTabStrip();

console.log(JSON.stringify({
  key: mod.SHOW_TAB_STRIP_KEY,
  pNull: mod.parseShowTabStrip(null),
  pEmpty: mod.parseShowTabStrip(""),
  pTrue: mod.parseShowTabStrip("true"),
  pOne: mod.parseShowTabStrip("1"),
  pMalformed: mod.parseShowTabStrip("{bad"),
  pFalse: mod.parseShowTabStrip("false"),
  pZero: mod.parseShowTabStrip("0"),
  initial,
  afterFalse,
  afterTrue,
  notifications: count,
  afterRemoteFalse,
  afterClear,
  restoredFalse,
  threw,
  memAfterThrow,
  writeKeys: writes.map(([k]) => k),
}));
""",
        {"file": str(TAB_STRIP_PREFS_TS)},
    )
    assert got["key"] == "flotilla.show-tab-strip"
    assert got["pNull"] is True
    assert got["pEmpty"] is True
    assert got["pTrue"] is True
    assert got["pOne"] is True
    assert got["pMalformed"] is True
    assert got["pFalse"] is False
    assert got["pZero"] is False
    assert got["initial"] is True
    assert got["afterFalse"] is False
    assert got["afterTrue"] is True
    assert got["notifications"] >= 4
    assert got["afterRemoteFalse"] is False
    assert got["afterClear"] is True
    assert got["restoredFalse"] is False
    assert got["threw"] is False
    assert got["memAfterThrow"] is False
    assert set(got["writeKeys"]) == {"flotilla.show-tab-strip"}


def test_d16_shell_and_settings_page_tab_strip_wiring():
    """D16: Shell conditionally renders <TabStrip /> via useShowTabStrip(); SettingsPage adds Session tab bar Switch with device-local note."""
    shell_src = SHELL_TSX.read_text(encoding="utf-8")
    assert "useShowTabStrip" in shell_src
    assert "<TabStrip" in shell_src
    assert re.search(r"(?:!\s*narrow\s*&&\s*showTabStrip|showTabStrip\s*&&\s*!\s*narrow)", shell_src), (
        "Shell.tsx must gate <TabStrip /> on !narrow && showTabStrip"
    )

    settings_src = SETTINGS_PAGE_TSX.read_text(encoding="utf-8")
    assert "useShowTabStrip" in settings_src
    assert "setShowTabStrip" in settings_src
    assert "Session tab bar" in (SETTINGS_PAGE_TSX.parent / "settingsSections.ts").read_text()
    assert 'aria-label="Show session tab bar"' in settings_src
    assert "this device" in settings_src.lower()
