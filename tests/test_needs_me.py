"""Tests for specs/needs-me-tab.md (D1-D11): top-level Needs me tab (/needs-me).

Covers:
- D1: Top-level nav item, label, PAGE_VIEWS, navItemOf/groupOf/navItemPath/rememberView, VIEW_ICONS.
- D2: Routing (parseRoute, isTabRoute, routeKey), lazy Shell PAGES mapping, serve SPA fallback.
- D3: viewLabelWithBadge optional custom title and Shell live Needs me count badge (desktop + mobile).
- D4: Declarative alert classification on alertRegistry.tsx & model.ts (fallback alertSpec, alertNeedsMeCategory, alertNeedsMe).
- D5: countNeedsMe live badge count.
- D6: Filter pills, parseNeedsMeFilter, selectNeedsMe filtering, sorting, counts, handledCounts, visibleSections.
- D7: Hypothesis property check over arbitrary alerts, Telegram requests, tracked runs, filter, and showHandled.
- D8: Inline interactive cards on AlertCard, AlertView (NotifyDrawer.tsx), and NeedsMePage without opening a drawer.
- D9: Tracked runs polling, cards, metadata, and shared useRunLog drawer on NeedsMePage.
- D10: Page header controls (Mark all read, Show handled, Refresh), filter pills, URL query sync, empty states, runs error isolation.
- D11: Theme CSS variables only (.flotilla-needs-me-*), no long dashes in new UI/doc text, docs updated.
"""

from __future__ import annotations

import re

from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc as inproc  # noqa: PLC0414
from support.frontend_harness import (
    FRONTEND,
    PROXY_MODULES,
    REACT_HARNESS,
    RESOLVE_FILE,
    TS_IMPORTS,
    css_blocks,
    needs_node,
    run_js,
)

SRC = FRONTEND / "src"
NAV_GROUPS_TS = SRC / "app" / "navGroups.ts"
VIEW_ICONS_TSX = SRC / "app" / "viewIcons.tsx"
ROUTER_TSX = SRC / "app" / "router.tsx"
TAB_ROUTES_TS = SRC / "app" / "tabRoutes.ts"
SHELL_TSX = SRC / "app" / "Shell.tsx"
ALERT_REGISTRY_TSX = SRC / "entities" / "notify" / "alertRegistry.tsx"
NEEDS_ME_TS = SRC / "entities" / "notify" / "needsMe.ts"
NOTIFY_DRAWER_TSX = SRC / "entities" / "notify" / "NotifyDrawer.tsx"
NEEDS_ME_PAGE_TSX = SRC / "entities" / "notify" / "NeedsMePage.tsx"
STYLES_CSS = SRC / "styles.css"

REGISTERED_ALERT_KINDS = [
    "question",
    "secret_request",
    "long_tool",
    "usage",
    "telegram_intruder",
    "session_error",
    "run",
    "agent_alert",
    "resource",
    "oom_kill",
    "new_message",
    "guardrail",
    "provider_incident",
    "session_start",
    "peer_graph",
    "session_control",
]

RUN_STATES = ["running", "paused", "stalled", "ended", "failed"]
RUN_STATE_PRIORITY = {"stalled": 0, "running": 1, "paused": 2, "failed": 3, "ended": 4}
NEEDS_ME_FILTERS = ["all", "questions", "agent_alerts", "runs", "alerts"]

# ---- Pure-TS loader supporting .ts and .tsx while forbidding UI/API runtime imports (D4-D7)

PURE_TSX_LOADER = (
    TS_IMPORTS
    + RESOLVE_FILE
    + r"""
const FORBIDDEN = new Set([
  "react", "react-dom", "react/jsx-runtime", "antd", "#board-ui",
  "@ant-design/icons", "openapi-fetch",
]);
const loadedPure = new Map();

function loadPure(filePath) {
  const abs = path.resolve(filePath);
  if (loadedPure.has(abs)) return loadedPure.get(abs).exports;
  const outputText = transpileTsx(abs);
  const mod = { exports: {} };
  loadedPure.set(abs, mod);
  const strictRequire = (id) => {
    if (FORBIDDEN.has(id) || id.startsWith("react/") || id.startsWith("antd/")) {
      throw new Error(`Forbidden UI/API import in pure module ${abs}: ${id}`);
    }
    if (!id.startsWith(".")) {
      throw new Error(`Unexpected non-relative import in pure module ${abs}: ${id}`);
    }
    const target = resolveFile(path.dirname(abs), id);
    if (target.endsWith(path.join("api", "client.ts"))) {
      throw new Error(`Forbidden api/client runtime import in pure module ${abs}: ${id}`);
    }
    return loadPure(target);
  };
  const sandbox = {
    exports: mod.exports,
    module: mod,
    require: strictRequire,
    console, Intl, Date, Math, Set, Map, Array, Object, JSON,
    String, Number, Boolean, RegExp, Error, TypeError, RangeError, Symbol,
  };
  vm.runInNewContext(outputText, sandbox, { filename: abs });
  return mod.exports;
}
"""
)


def _run_pure_needs_me(body: str, args: dict | None = None):
    return run_js(
        PURE_TSX_LOADER
        + "\nconst NM = loadPure(NEEDS_ME_FILE);\nconst AR = loadPure(ALERT_REGISTRY_FILE);",
        body,
        args,
        tz="UTC",
        NEEDS_ME_FILE=NEEDS_ME_TS,
        ALERT_REGISTRY_FILE=ALERT_REGISTRY_TSX,
    )


def _run_pure_registry(body: str, args: dict | None = None):
    return run_js(
        PURE_TSX_LOADER + "\nconst AR = loadPure(ALERT_REGISTRY_FILE);",
        body,
        args,
        tz="UTC",
        ALERT_REGISTRY_FILE=ALERT_REGISTRY_TSX,
    )


# ---- Extended React harness with faithful Antd, #board-ui, and boundary mocks (D3, D8-D10)

NEEDS_ME_REACT_PRELUDE = (
    REACT_HARNESS
    + r"""
function createNeedsMeHarness(opts = {}) {
  const apiCalls = [];
  const openDrawerCalls = [];
  const refreshCalls = { alerts: 0, telegram: 0, runs: 0, board: 0 };
  const recordSeenCalls = [];
  const polledCalls = [];

  let currentSearch = opts.initialSearch || "";
  const urlListeners = new Set();
  const queryUrlAdapter = {
    read: () => new URLSearchParams(currentSearch),
    write: (params) => {
      currentSearch = params.toString();
      for (const fn of Array.from(urlListeners)) fn();
    },
    subscribe: (fn) => {
      urlListeners.add(fn);
      return () => urlListeners.delete(fn);
    },
  };

  let pageActive = opts.pageActive !== undefined ? opts.pageActive : true;
  let narrow = opts.narrow !== undefined ? opts.narrow : false;
  let alertsState = opts.alerts || [];
  let pendingTelegram = opts.pendingTelegram || [];
  let sessionsMap = opts.sessions || {};
  let forgottenJobs = opts.forgottenJobs ?? 0;
  let runsResourceState = opts.runsResource || {
    data: opts.runs ?? [],
    error: null,
    updatedAt: Date.now(),
    loading: false,
    interrupted: false,
  };
  let logText = opts.logText ?? "line 1\nline 2\n";

  function substitutePath(template, params) {
    return template.replace(/\{([^}]+)\}/g, (_, key) => encodeURIComponent(String(params?.[key] ?? "")));
  }
  function recordApi(method, template, reqOpts = {}) {
    const resolved = substitutePath(template, reqOpts?.params?.path);
    apiCalls.push({ method, path: resolved, body: reqOpts?.body ?? null, query: reqOpts?.params?.query ?? null });
    if (resolved === "/api/runs") return Promise.resolve({ data: opts.fetchedRuns ?? runsResourceState.data ?? [] });
    if (resolved === "/api/user-alerts/seen") return Promise.resolve({ data: { count: alertsState.filter((a) => !a.seen).length } });
    return Promise.resolve({ data: { ok: true } });
  }
  const fakeApiClient = {
    client: {
      GET: (template, reqOpts) => recordApi("GET", template, reqOpts),
      POST: (template, reqOpts) => recordApi("POST", template, reqOpts),
    },
    json: async (req) => (await req).data,
    apiGet: (template, signal, name) =>
      recordApi("GET", template, name === undefined ? { signal } : { signal, params: { path: { name } } }).then((r) => r.data),
    read: (template) => (signal) => recordApi("GET", template, { signal }).then((r) => r.data),
    post: (template, bodyKey) => (value, signal) => {
      const body = typeof bodyKey === "function" ? bodyKey(value) : bodyKey ? { [bodyKey]: value } : value;
      return recordApi("POST", template, { body, signal }).then((r) => r.data);
    },
    postItem: (template, bodyKey) => (id, value, signal) => {
      const key = (template.match(/\{([^}]+)\}/) || [])[1] || "id";
      const body = typeof bodyKey === "function" ? bodyKey(value) : bodyKey ? { [bodyKey]: value } : value;
      return recordApi("POST", template, { params: { path: { [key]: id } }, body, signal }).then((r) => r.data);
    },
    itemAction: (template) => (id, signal) => {
      const key = (template.match(/\{([^}]+)\}/) || [])[1] || "id";
      return recordApi("POST", template, { params: { path: { [key]: id } }, body: {}, signal }).then((r) => r.data);
    },
    sessionItem: (template, bodyKey) => (name, id, value, signal) => {
      const keys = Array.from(template.matchAll(/\{([^}]+)\}/g), (m) => m[1]);
      const params = { path: { [keys[0]]: name, [keys[1]]: id } };
      const body = typeof bodyKey === "function" ? bodyKey(value) : bodyKey ? { [bodyKey]: value } : value;
      return recordApi("POST", template, { params, body, signal }).then((r) => r.data);
    },
    sessionItemAction: (template, body = {}, action) => (name, id, signal) => {
      const keys = Array.from(template.matchAll(/\{([^}]+)\}/g), (m) => m[1]);
      const vals = action ? [name, id, action] : [name, id];
      const params = { path: Object.fromEntries(keys.map((k, i) => [k, vals[i]])) };
      return recordApi("POST", template, { params, body, signal }).then((r) => r.data);
    },
    sessionPath: (name, action) => `/api/sessions/${encodeURIComponent(name)}/${action}`,
    sessionGet: (action) => (name, signal) =>
      recordApi("GET", `/api/sessions/{name}/${action}`, { params: { path: { name } }, signal }).then((r) => r.data),
  };
  const fakeHttp = {
    getJSON: async (url) => {
      apiCalls.push({ method: "GET", path: url, body: null, query: null });
      if (url.endsWith("/log")) return { text: logText, truncated: false };
      return {};
    },
    postJSON: async (url, body) => {
      apiCalls.push({ method: "POST", path: url, body, query: null });
      return { outcome: "stopped" };
    },
  };

  // Lazy-bound wrappers that read `env.ReactStub` at call time so all hooks execute inside `env`'s hook state.
  let env = null;
  const ce = (...a) => env.ReactStub.createElement(...a);

  const antdProxy = new Proxy({
    App: { useApp: () => ({ message: { success: () => {}, error: () => {} } }) },
    theme: {
      useToken: () => ({
        token: { colorSuccess: "#52c41a", colorPrimary: "#1677ff", colorWarning: "#faad14", colorError: "#ff4d4f" },
      }),
    },
    Button: ({ children, icon, loading: _l, block: _b, danger: _d, htmlType, type: btnType, ...p }) =>
      ce("button", { type: htmlType || "button", "data-btn-type": btnType || "", ...p }, icon, children),
    Switch: ({ checked, onChange, loading: _l, size: _s, ...p }) =>
      ce("button", {
        type: "button",
        role: "switch",
        "aria-checked": String(Boolean(checked)),
        onClick: () => onChange?.(!checked),
        ...p,
      }),
    Badge: ({ count, status, text, title, size: _s, offset: _o, children, ...p }) =>
      ce("span", {
        className: "ant-badge",
        "data-count": count !== undefined && count !== null ? String(count) : undefined,
        "data-status": status,
        "data-text": typeof text === "string" ? text : undefined,
        title,
        ...p,
      }, children, text),
    Tag: ({ children, color, ...p }) =>
      ce("span", { className: `ant-tag ${p.className || ""}`.trim(), "data-color": color, ...p }, children),
    Flex: ({ children, vertical, justify, align, wrap, gap, ...p }) =>
      ce("div", {
        className: `ant-flex ${p.className || ""}`.trim(),
        "data-vertical": vertical ? "true" : undefined,
        "data-justify": justify,
        "data-align": align,
        "data-wrap": wrap ? String(wrap) : undefined,
        "data-gap": gap !== undefined ? String(gap) : undefined,
        ...p,
      }, children),
    Space: ({ children, ...p }) => ce("div", p, children),
    Card: ({ title, extra, children, size: _s, ...p }) =>
      ce("div", { className: `ant-card ${p.className || ""}`.trim(), ...p },
        title ? ce("div", { className: "ant-card-head-title" }, title) : null,
        extra ? ce("div", { className: "ant-card-extra" }, extra) : null,
        ce("div", { className: "ant-card-body" }, children)
      ),
    Drawer: ({ open, title, extra, onClose: _oc, children, size: _s, placement: _pl, destroyOnHidden: _dh, ...p }) =>
      open
        ? ce("div", { className: "ant-drawer", "data-open": "true", "data-title": typeof title === "string" ? title : "", ...p },
            ce("div", { className: "ant-drawer-header" }, title, extra),
            ce("div", { className: "ant-drawer-body" }, children)
          )
        : null,
    Descriptions: ({ items, ...p }) =>
      ce("dl", { className: "ant-descriptions", ...p },
        (items || []).map((it) =>
          ce("div", { key: it.key, className: "ant-descriptions-item" },
            ce("dt", null, it.label),
            ce("dd", null, it.children)
          )
        )
      ),
    Segmented: ({ options, value, onChange, ...p }) =>
      ce("div", { className: "ant-segmented", role: "radiogroup", "data-value": value, ...p },
        (options || []).map((opt) => {
          const val = typeof opt === "string" ? opt : opt.value;
          const lbl = typeof opt === "string" ? opt : opt.label;
          const icon = typeof opt === "string" ? null : opt.icon;
          return ce("label", { key: val, className: "ant-segmented-item", "data-option-value": val, onClick: () => onChange?.(val) }, icon, lbl);
        })
      ),
    Progress: ({ percent, status, ...p }) =>
      ce("div", { className: "ant-progress", "data-percent": String(percent ?? ""), "data-status": status, ...p }),
    Empty: ({ description, children }) => ce("div", { className: "ant-empty" }, description, children),
    Alert: ({ title, message, description, action, type, showIcon: _si, ...p }) =>
      ce("div", { role: "alert", "data-alert-type": type, ...p }, title, message, description, action),
    Tooltip: ({ children, title }) => ce("span", { "data-tooltip": typeof title === "string" ? title : "" }, children),
    Popover: ({ children }) => ce("span", null, children),
    Spin: ({ children }) => ce("div", { className: "ant-spin" }, children),
    Divider: ({ children, ...p }) => ce("hr", p, children),
    Input: Object.assign(
      (props) => { const { allowClear: _ac, ...rest } = props || {}; return ce("input", rest); },
      {
        TextArea: (props) => { const { autoSize: _a, allowClear: _b, variant: _c, ...rest } = props || {}; return ce("textarea", rest); },
        Password: (props) => { const { onPressEnter: _pe, ...rest } = props || {}; return ce("input", { type: "password", ...rest }); },
      }
    ),
    Checkbox: Object.assign(
      ({ children, value, checked, onChange, disabled, ...p }) =>
        ce("label", { className: "ant-checkbox" }, ce("input", { type: "checkbox", value, checked: Boolean(checked), disabled, onChange, ...p }), children),
      { Group: ({ children, value, ...p }) => ce("div", { className: "ant-checkbox-group", "data-value": JSON.stringify(value ?? []), ...p }, children) }
    ),
    Radio: Object.assign(
      ({ children, value, checked, onChange, disabled, ...p }) =>
        ce("label", { className: "ant-radio" }, ce("input", { type: "radio", value, checked: Boolean(checked), disabled, onChange, ...p }), children),
      { Group: ({ children, value, ...p }) => ce("div", { className: "ant-radio-group", "data-value": value ?? "", ...p }, children) }
    ),
    Grid: { useBreakpoint: () => ({ xs: false, sm: true, md: true, lg: true }) },
    Typography: {
      Text: ({ children, type: textType, strong, ...p }) =>
        ce("span", { "data-text-type": textType, "data-strong": strong ? "true" : undefined, ...p }, children),
      Paragraph: ({ children, ...p }) => ce("p", p, children),
      Link: ({ children, href, ...p }) => ce("a", { href, ...p }, children),
    },
  }, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return ({ children, ...p }) => ce("div", p, children);
    },
  });

  let realTableQueryFn = null;
  const boardUiProxy = new Proxy({
    PageHeading: ({ actions, children }) =>
      ce("div", { className: "pk-page-heading" },
        ce("div", { className: "pk-page-heading__main" }, children),
        ce("div", { className: "pk-page-heading__actions" }, actions)
      ),
    ResourceStatus: ({ resource, what, onRetry }) => {
      if (!resource?.error) return null;
      return ce(antdProxy.Alert, {
        type: resource.data !== null ? "warning" : "error",
        title: `Could not load ${what}`,
        description: resource.error,
        action: ce(antdProxy.Button, { onClick: () => onRetry?.() }, "Retry"),
      });
    },
    LiveStatus: ({ what }) => ce("span", { className: "pk-live-status" }, what),
    EmptyValue: ({ children = "-" }) => ce("span", { className: "pk-text-secondary" }, children),
    orEmpty: (v) => (v ? v : ce("span", { className: "pk-text-secondary" }, "-")),
    formatTimestamp: (v) => (v == null ? null : String(v)),
    useNow: () => Date.parse("2026-12-28T12:00:00.000Z"),
    usePopupsOpen: () => false,
    useEntityPopups: () => ({ entries: [], close: () => {} }),
    usePolling: () => ({ running: false, refresh: () => {}, settled: async () => {} }),
    useAction: () => ({
      pending: () => false,
      error: () => null,
      clearError: () => {},
      run: async (_key, action, opts) => {
        const value = await action(new AbortController().signal);
        if (opts?.refresh) await opts.refresh();
        return { status: "ok", value };
      },
    }),
    useConfirmAction: () => ({
      pending: () => false,
      run: async (cfg) => {
        const value = await cfg.action(new AbortController().signal);
        if (cfg.refresh) await cfg.refresh();
        return { status: "ok", value };
      },
    }),
  }, {
    get(target, prop) {
      if (prop === "useTableQuery") {
        if (!realTableQueryFn) {
          realTableQueryFn = env.loadModule(path.resolve(FRONTEND, "src/ui/board/tableQuery.ts")).useTableQuery;
        }
        return realTableQueryFn;
      }
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return () => null;
    },
  });

  const resourceOverride = {
    useResource: () => runsResourceState,
    usePolledResource: (read, pollOpts) => {
      polledCalls.push({ read, options: pollOpts });
      const isLog = pollOpts?.intervalMs === 2000;
      return {
        resource: isLog
          ? { data: { text: logText, truncated: false }, error: null, updatedAt: Date.now(), loading: false, interrupted: false }
          : runsResourceState,
        polling: {
          running: false,
          refresh: () => { if (!isLog) refreshCalls.runs++; },
          settled: async () => {},
        },
        intervalMs: pollOpts?.intervalMs,
      };
    },
  };

  const notifyProviderOverride = {
    useNotify: () => ({
      messages: new Map(),
      missed: [],
      clearMissed: () => {},
      alerts: alertsState,
      telegram: {
        data: { enabled: true, linked: null, pending: pendingTelegram, kinds: {}, muted_until: null },
        error: null,
        updatedAt: Date.now(),
        loading: false,
      },
      refreshMessages: async () => {},
      refreshTelegram: async () => { refreshCalls.telegram++; },
      refreshAlerts: async () => { refreshCalls.alerts++; },
      recordAlertSeen: (id) => { recordSeenCalls.push(id); },
      toasts: [],
      closeToast: () => {},
      closeAllToasts: () => {},
      drawer: null,
      openDrawer: (target) => { openDrawerCalls.push(target); },
    }),
    useOptionalNotify: () => ({
      refreshAlerts: async () => { refreshCalls.alerts++; },
      recordAlertSeen: (id) => { recordSeenCalls.push(id); },
    }),
  };

  const boardOverride = {
    useBoard: () => ({
      board: {
        data: { harness_sha: null, sessions: sessionsMap, forgotten_jobs: forgottenJobs },
        error: null,
        updatedAt: Date.now(),
        loading: false,
      },
      workspaces: { data: [], error: null, updatedAt: Date.now(), loading: false },
      graphEdges: { data: { edges: [] }, error: null, updatedAt: Date.now(), loading: false },
      polling: { running: false, refresh: () => {}, settled: async () => {} },
      refresh: async () => { refreshCalls.board++; },
      renameLocal: () => {},
      updateDraftLocal: () => {},
    }),
  };

  let tabCtx = null;
  const tabsOverride = {
    usePageActive: () => pageActive,
    useTabQueryUrl: () => queryUrlAdapter,
    useTabs: () => ({
      tabs: [],
      active: null,
      closed: [],
      pages: [{ id: "page:needs-me", url: "/needs-me", scroll: 0 }],
      page: "page:needs-me",
    }),
    currentUrl: (s) => s.pages[0].url,
    pathOf: (u) => u.split(/[?#]/, 1)[0],
    routeKey: (u) => u.split(/[?#]/, 1)[0].split("/")[1] || "sessions",
    searchOf: (u) => {
      const i = u.indexOf("?");
      return i < 0 ? "" : u.slice(i + 1);
    },
    get TabContext() { return tabCtx; },
    openUrl: () => {},
    replaceActive: () => {},
    sessionsListUrl: () => "/sessions",
  };

  env = makeReactEnv({
    ...opts,
    moduleOverrides: {
      antd: antdProxy,
      "#board-ui": boardUiProxy,
      [path.resolve(FRONTEND, "src/api/client.ts")]: fakeApiClient,
      [path.resolve(FRONTEND, "src/api/http.ts")]: fakeHttp,
      [path.resolve(FRONTEND, "src/ui/board/resource.ts")]: resourceOverride,
      [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: notifyProviderOverride,
      [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: boardOverride,
      [path.resolve(FRONTEND, "src/app/tabs.ts")]: tabsOverride,
      [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { useNarrow: () => narrow },
      [path.resolve(FRONTEND, "src/ui/useVisualViewportBox.ts")]: { useVisualViewportBox: () => null },
      [path.resolve(FRONTEND, "src/ui/HoverTooltip.tsx")]: { HoverTooltip: ({ children }) => children },
      [path.resolve(FRONTEND, "src/ui/ErrorBoundary.tsx")]: { ErrorBoundary: ({ children }) => children },
      [path.resolve(FRONTEND, "src/ui/Logo.tsx")]: { Logo: () => null },
      [path.resolve(FRONTEND, "src/app/theme.tsx")]: { ThemeSwitch: () => null, useDarkTheme: () => false },
      [path.resolve(FRONTEND, "src/app/auth.tsx")]: { useAuth: () => ({ auth: null }) },
      [path.resolve(FRONTEND, "src/app/QuickSwitcher.tsx")]: { useOpenQuickSwitcher: () => () => {} },
      [path.resolve(FRONTEND, "src/app/TabStrip.tsx")]: { TabStrip: () => null },
      [path.resolve(FRONTEND, "src/app/tabStripPrefs.ts")]: { useShowTabStrip: () => false },
      [path.resolve(FRONTEND, "src/entities/notify/Bell.tsx")]: { Bell: () => null },
      [path.resolve(FRONTEND, "src/entities/settings/DoctorWarningBanner.tsx")]: { DoctorWarningBanner: () => null },
      [path.resolve(FRONTEND, "src/entities/settings/toolsStore.ts")]: { refreshDoctorTools: async () => {} },
      [path.resolve(FRONTEND, "src/entities/sessions/doingPrefs.ts")]: { useShownPhoneCollapseLevel: () => 0 },
      [path.resolve(FRONTEND, "src/entities/usage/provider.tsx")]: { useUsageLeft: () => ({ usage: { data: null } }) },
      [path.resolve(FRONTEND, "src/entities/sessions/SessionPage.tsx")]: { SessionPage: () => null },
      [path.resolve(FRONTEND, "src/entities/sessions/SessionsPage.tsx")]: { SessionsPage: () => null },
      ...(opts.extraOverrides || {}),
    },
  });
  tabCtx = env.ReactStub.createContext({ id: "page:needs-me", url: "/needs-me", from: null, active: true });

  return {
    env,
    apiCalls,
    openDrawerCalls,
    refreshCalls,
    recordSeenCalls,
    polledCalls,
    getSearch: () => currentSearch,
    setSearch: (s) => { currentSearch = s; },
    setPageActive: (v) => { pageActive = v; },
    setNarrow: (v) => { narrow = v; },
    setAlerts: (a) => { alertsState = a; },
    setPendingTelegram: (p) => { pendingTelegram = p; },
    setRunsResource: (r) => { runsResourceState = r; },
    setForgottenJobs: (n) => { forgottenJobs = n; },
  };
}
"""
)


def _run_react(body: str, args: dict | None = None):
    return run_js(NEEDS_ME_REACT_PRELUDE, body, args, tz="UTC", FRONTEND=FRONTEND)


# ---- Small realistic fixtures matching UserAlert, TelegramRequest, TrackedRun, Session


def _alert(
    alert_id: str,
    kind: str,
    *,
    session: str | None = "w1",
    text: str = "Alert text",
    ts: str = "2026-12-28T10:00:00.000Z",
    seen: bool = False,
    resolved: bool = False,
    data: dict | None = None,
    questions: list[dict] | None = None,
) -> dict:
    return {
        "id": alert_id,
        "kind": kind,
        "session": session,
        "text": text,
        "ts": ts,
        "seen": seen,
        "resolved": resolved,
        "data": data or {},
        "questions": questions or [],
    }


def _telegram(
    request_id: str,
    *,
    user_id: int = 1001,
    username: str | None = "alice",
    first_name: str | None = "Alice",
    ts: str = "2026-12-28T10:05:00.000Z",
) -> dict:
    return {
        "request_id": request_id,
        "chat_id": -100999,
        "user_id": user_id,
        "username": username,
        "first_name": first_name,
        "ts": ts,
    }


def _run(
    run_id: str,
    state: str = "running",
    *,
    name: str | None = None,
    session: str | None = "w1",
    started_ts: str = "2026-12-28T09:00:00.000Z",
    progress: dict | None = None,
    pause_reason: str | None = None,
    outcome: str | None = None,
    summary: dict | None = None,
    oom_killed: bool = False,
    from_before_restart: bool = False,
    pid: int | None = 4242,
    pid_start: int | None = 99999,
) -> dict:
    return {
        "id": run_id,
        "name": name or f"Run {run_id}",
        "log": f"/tmp/{run_id}.log",
        "started_ts": started_ts,
        "last_progress_ts": started_ts,
        "last_line_ts": started_ts,
        "ended_ts": "2026-12-28T09:30:00.000Z"
        if state in ("ended", "failed")
        else None,
        "outcome": outcome,
        "session": session,
        "pid": pid,
        "pid_start": pid_start,
        "stall_minutes": 15,
        "state": state,
        "progress": progress,
        "pause_reason": pause_reason,
        "summary": summary,
        "last_lines": None,
        "from_before_restart": from_before_restart,
        "oom_killed": oom_killed,
    }


def _session(name: str, *, running: bool = True, questions: bool = True) -> dict:
    return {
        "id": f"id-{name}",
        "name": name,
        "driver": "claude",
        "role": "worker",
        "running": running,
        "status": "idle",
        "capabilities": {"questions": questions, "streaming": True},
        "attention": [],
        "flags": [],
        "workspaces": [],
        "notes": [],
        "compactions": 0,
    }


# =============================================================================
# D1. Top-level nav item and label (navGroups.ts, viewIcons.tsx)
# =============================================================================


@needs_node
def test_d1_nav_groups_needs_me_label_views_and_memory():
    """D1: NAV_ITEMS, viewLabel, PAGE_VIEWS, navItemOf, groupOf, navItemPath, and rememberView handle 'needs-me'."""
    got = run_js(
        TS_IMPORTS + PROXY_MODULES,
        r"""
const store = new Map();
const written = [];
const storage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { written.push(k); store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};
const loaded = new Map();
const load = (abs) => {
  const norm = path.resolve(abs);
  if (loaded.has(norm)) return loaded.get(norm).exports;
  const mod = { exports: {} };
  loaded.set(norm, mod);
  const req = (id) => (id.startsWith(".") ? load(resolveFile(path.dirname(norm), id)) : fakeProxy);
  vm.runInNewContext(transpileTsx(norm), {
    exports: mod.exports, module: mod, require: req,
    window: { localStorage: storage }, localStorage: storage,
    console, Date, Math, Set, Map, Array, Object, JSON, String, Number, Boolean, Error,
  }, { filename: norm });
  return mod.exports;
};
const N = load(NG_FILE);
N.rememberView("needs-me");
console.log(JSON.stringify({
  navItems: Array.from(N.NAV_ITEMS),
  pageViewsIncludes: N.PAGE_VIEWS.includes("needs-me"),
  labels: {
    needsMe: N.viewLabel("needs-me"),
    usageLeft: N.viewLabel("usage-left"),
    sessions: N.viewLabel("sessions"),
    overview: N.viewLabel("overview"),
  },
  navItemOf: N.navItemOf("needs-me"),
  groupOf: N.groupOf("needs-me"),
  navItemPath: N.navItemPath("needs-me"),
  storageKeys: [...store.keys()],
  written,
}));
""",
        NG_FILE=NAV_GROUPS_TS,
    )
    assert got["navItems"] == [
        "sessions",
        "overview",
        "needs-me",
        "resources",
        "worktrees",
        "harness",
        "usage-left",
        "settings",
        "other",
    ]
    assert got["pageViewsIncludes"] is True
    assert got["labels"] == {
        "needsMe": "Needs me",
        "usageLeft": "Usage",
        "sessions": "Sessions",
        "overview": "Overview",
    }
    assert got["navItemOf"] == "needs-me"
    assert got["groupOf"] is None
    assert got["navItemPath"] == "/needs-me"
    assert got["storageKeys"] == []
    assert got["written"] == []


@needs_node
def test_d1_view_icons_needs_me_renders_inbox_outlined():
    """D1: VIEW_ICONS['needs-me'] renders <InboxOutlined aria-hidden='true' /> imported from @ant-design/icons and keeps existing entries."""
    src = VIEW_ICONS_TSX.read_text(encoding="utf-8")
    assert re.search(
        r"import\s*\{[^}]*\bInboxOutlined\b[^}]*\}\s*from\s*['\"]@ant-design/icons['\"]",
        src,
    ), "viewIcons.tsx must import InboxOutlined from '@ant-design/icons'"

    got = run_js(
        TS_IMPORTS,
        r"""
const icons = new Proxy({}, {
  get(_t, prop) { return prop === "__esModule" ? true : String(prop); },
});
const reactRuntime = {
  jsx: (type, props) => ({ type, props }),
  jsxs: (type, props) => ({ type, props }),
  Fragment: "Fragment",
};
const mod = { exports: {} };
const req = (id) => {
  if (id === "@ant-design/icons") return icons;
  if (id === "react/jsx-runtime") return reactRuntime;
  return {};
};
vm.runInNewContext(transpileTsx(ICONS_FILE), {
  exports: mod.exports, module: mod, require: req,
}, { filename: ICONS_FILE });
const vi = mod.exports.VIEW_ICONS;
console.log(JSON.stringify({
  needsMe: vi["needs-me"] ?? null,
  keys: Object.keys(vi),
}));
""",
        ICONS_FILE=VIEW_ICONS_TSX,
    )
    assert got["needsMe"] == {"type": "InboxOutlined", "props": {"aria-hidden": "true"}}
    expected_existing = {
        "sessions",
        "resources",
        "runs",
        "watches",
        "processes",
        "files",
        "workspaces",
        "worktrees",
        "other",
        "messages",
        "graph",
        "cards",
        "stats",
        "harness",
        "usage-left",
        "settings",
        "grid",
    }
    assert expected_existing <= set(got["keys"])


# =============================================================================
# D2. Routing and page-slot behavior (router.tsx, tabRoutes.ts, Shell.tsx, app.py)
# =============================================================================


@needs_node
def test_d2_router_and_tab_routes_for_needs_me():
    """D2: parseRoute('/needs-me') returns {view:'needs-me'}, rejects '/needs-me/extra'; isTabRoute is false and routeKey is 'needs-me'."""
    got = run_js(
        TS_IMPORTS + PROXY_MODULES,
        r"""
const loaded = new Map();
const load = (abs) => {
  const norm = path.resolve(abs);
  if (loaded.has(norm)) return loaded.get(norm).exports;
  const mod = { exports: {} };
  loaded.set(norm, mod);
  const req = (id) => (id.startsWith(".") ? load(resolveFile(path.dirname(norm), id)) : fakeProxy);
  vm.runInNewContext(transpileTsx(norm), {
    exports: mod.exports, module: mod, require: req,
    console, Date, Math, Set, Map, Array, Object, JSON, String, Number, Boolean, Error, URLSearchParams,
  }, { filename: norm });
  return mod.exports;
};
const R = load(ROUTER_FILE);
const TR = load(TAB_ROUTES_FILE);
console.log(JSON.stringify({
  exact: R.parseRoute("/needs-me"),
  extra: R.parseRoute("/needs-me/extra"),
  isTabPlain: TR.isTabRoute("/needs-me"),
  isTabQuery: TR.isTabRoute("/needs-me?filter=runs"),
  keyQuery: TR.routeKey("/needs-me?filter=questions"),
  keyPlain: TR.routeKey("/needs-me"),
}));
""",
        ROUTER_FILE=ROUTER_TSX,
        TAB_ROUTES_FILE=TAB_ROUTES_TS,
    )
    assert got["exact"] == {"view": "needs-me"}
    assert got["extra"] == {"view": None}
    assert got["isTabPlain"] is False
    assert got["isTabQuery"] is False
    assert got["keyQuery"] == "needs-me"
    assert got["keyPlain"] == "needs-me"


def test_d2_shell_pages_maps_needs_me_lazily():
    """D2: Shell.tsx maps PAGES['needs-me'] to a lazy-loaded NeedsMePage and does not statically import NeedsMePage."""
    src = SHELL_TSX.read_text(encoding="utf-8")
    assert not re.search(
        r"^\s*import\s+.*from\s+['\"][^'\"]*NeedsMePage['\"]",
        src,
        flags=re.MULTILINE,
    ), "Shell.tsx must not statically import NeedsMePage"
    assert re.search(
        r"['\"]needs-me['\"]\s*:\s*(?:page\(\s*['\"]NeedsMePage['\"]\s*,\s*\(\)\s*=>\s*import\(\s*['\"]\.\./entities/notify/NeedsMePage['\"]\s*\)\s*\)|lazy\([\s\S]*?import\(\s*['\"]\.\./entities/notify/NeedsMePage['\"]\s*\))",
        src,
    ), "Shell.tsx PAGES must map 'needs-me' lazily to ../entities/notify/NeedsMePage"


def test_d2_serve_spa_fallback_for_needs_me(inproc):
    """D2: GET /needs-me on flotilla serve returns built index.html when authenticated."""
    inproc.start_server()
    status, headers, body = inproc.http("/needs-me")
    assert (status, headers.get_content_type(), body.decode()) == (
        200,
        "text/html",
        inproc.index_html,
    )


# =============================================================================
# D3. Live nav badge and viewLabelWithBadge callers (GroupSwitch.tsx, Shell.tsx)
# =============================================================================


@needs_node
def test_d3_view_label_with_badge_default_and_custom_title():
    """D3: viewLabelWithBadge keeps 3-arg forgotten-jobs title and accepts optional 4th custom title; omits Badge when count <= 0 or showBadge is false."""
    got = _run_react(
        r"""
const h = createNeedsMeHarness();
const gs = h.env.loadModule(path.resolve(FRONTEND, "src/app/GroupSwitch.tsx"));
const render = (node) => {
  const tree = h.env.renderTree(node);
  if (tree && typeof tree.text === "string") return { raw: tree.text, badge: null };
  const badges = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-badge"));
  return {
    text: h.env.textOf(tree),
    badge: badges[0] ? { count: badges[0].props["data-count"], title: badges[0].props.title } : null,
  };
};
console.log(JSON.stringify({
  res2: render(gs.viewLabelWithBadge("Resources", 2, true)),
  proc0: render(gs.viewLabelWithBadge("Processes", 0, true)),
  needsMe3: render(gs.viewLabelWithBadge("Needs me", 3, true, "3 items needing you")),
  needsMe0: render(gs.viewLabelWithBadge("Needs me", 0, true, "0 items needing you")),
  needsMeNeg: render(gs.viewLabelWithBadge("Needs me", -2, true, "neg")),
  needsMeHidden: render(gs.viewLabelWithBadge("Needs me", 3, false, "3 items needing you")),
}));
"""
    )
    assert got["res2"]["badge"] == {"count": "2", "title": "2 forgotten jobs"}
    assert got["proc0"] == {"raw": "Processes", "badge": None}
    assert got["needsMe3"]["badge"] == {"count": "3", "title": "3 items needing you"}
    assert got["needsMe0"] == {"raw": "Needs me", "badge": None}
    assert got["needsMeNeg"] == {"raw": "Needs me", "badge": None}
    assert got["needsMeHidden"] == {"raw": "Needs me", "badge": None}


@needs_node
def test_d3_shell_passes_needs_me_count_to_desktop_and_mobile_nav():
    """D3: Shell reads alerts & pending telegram from useNotify, computes countNeedsMe, and renders the live badge on desktop Segmented and mobile Sections drawer."""
    alerts = [
        _alert(
            "a1", "question", seen=True, resolved=False, data={"question_id": "q1"}
        ),  # counts (1)
        _alert(
            "a2", "question", seen=False, resolved=True, data={"question_id": "q2"}
        ),  # excluded
        _alert("a3", "agent_alert", seen=False),  # counts (2)
        _alert("a4", "agent_alert", seen=True),  # excluded
    ]
    pending = [_telegram("tg1")]  # counts (3)
    got = _run_react(
        r"""
const h = createNeedsMeHarness({
  alerts: ARGS.alerts,
  pendingTelegram: ARGS.pending,
  forgottenJobs: 2,
  narrow: false,
});
const { Shell } = h.env.loadModule(path.resolve(FRONTEND, "src/app/Shell.tsx"));
const desktopTree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(Shell));
const desktopOpts = h.env.findAll(desktopTree, (n) => n.props?.["data-option-value"] !== undefined);
const deskNeedsMe = desktopOpts.find((n) => n.props["data-option-value"] === "needs-me");
const deskResources = desktopOpts.find((n) => n.props["data-option-value"] === "resources");
const badgeOf = (node) => {
  if (!node) return null;
  const b = h.env.findAll(node, (n) => h.env.hasClass(n, "ant-badge"))[0];
  return b ? { count: b.props["data-count"], title: b.props.title ?? "" } : null;
};

// Switch to zero items needing attention and verify badge disappears
h.setAlerts([]);
h.setPendingTelegram([]);
const zeroTree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(Shell));
const zeroNeedsMe = h.env.findAll(zeroTree, (n) => n.props?.["data-option-value"] === "needs-me")[0];

// Switch to phone mode with 3 items and open Sections drawer
h.setAlerts(ARGS.alerts);
h.setPendingTelegram(ARGS.pending);
h.setNarrow(true);
let phoneTree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(Shell));
const sectionsBtn = h.env.findAll(phoneTree, (n) => n.tag === "button" && n.props?.["aria-label"] === "Sections")[0];
sectionsBtn.props.onClick();
phoneTree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(Shell));
const drawerNav = h.env.findAll(phoneTree, (n) => n.tag === "nav" && n.props?.["aria-label"] === "Sections")[0];
const drawerButtons = drawerNav ? h.env.findAll(drawerNav, (n) => n.tag === "button") : [];
const mobileNeedsMeBtn = drawerButtons.find((b) => h.env.textOf(b).includes("Needs me"));

console.log(JSON.stringify({
  deskNeedsMePresent: !!deskNeedsMe,
  deskNeedsMeBadge: badgeOf(deskNeedsMe),
  deskResourcesBadge: badgeOf(deskResources),
  zeroNeedsMeBadge: badgeOf(zeroNeedsMe),
  mobileNeedsMePresent: !!mobileNeedsMeBtn,
  mobileNeedsMeBadge: badgeOf(mobileNeedsMeBtn),
}));
""",
        {"alerts": alerts, "pending": pending},
    )
    assert got["deskNeedsMePresent"] is True
    assert got["deskNeedsMeBadge"] is not None
    assert got["deskNeedsMeBadge"]["count"] == "3"
    assert got["deskNeedsMeBadge"]["title"] != ""
    assert "forgotten jobs" not in got["deskNeedsMeBadge"]["title"].lower()
    assert got["deskResourcesBadge"] == {"count": "2", "title": "2 forgotten jobs"}
    assert got["zeroNeedsMeBadge"] is None
    assert got["mobileNeedsMePresent"] is True
    assert got["mobileNeedsMeBadge"] is not None
    assert got["mobileNeedsMeBadge"]["count"] == "3"


# =============================================================================
# D4. Declarative alert classification on alertRegistry.tsx and model.ts
# =============================================================================


@needs_node
def test_d4_existing_alert_registry_exports_and_model_reexports():
    """D4: USER_ALERT_KINDS, TELEGRAM_KINDS, ALERT_TITLES, defaultAlerts, and alert helpers preserve exact existing values and model.ts re-exports new helpers."""
    got = _run_pure_registry(
        r"""
const mk = (kind, data = {}, session = "w1") => ({
  id: `a-${kind}`, kind, session, text: "t", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data, questions: [],
});
console.log(JSON.stringify({
  kinds: AR.USER_ALERT_KINDS,
  telegramKinds: AR.TELEGRAM_KINDS,
  titles: AR.ALERT_TITLES,
  defaults: AR.defaultAlerts,
  permTitle: AR.alertTitle(mk("question", { kind: "permission" })),
  resTitleInline: AR.alertTitle(mk("resource", { level: "critical" }), false),
  resTitleDrawer: AR.alertTitle(mk("resource", { level: "critical" }), true),
  guardrailColor: AR.alertColor(mk("guardrail")),
  agentAlertColor: AR.alertColor(mk("agent_alert")),
  intruderSource: AR.alertSource(mk("telegram_intruder", { username: "bob", user_id: 7 }, null)),
  mgrStart: AR.isManagerApproval(mk("session_start")),
  mgrQuestion: AR.isManagerApproval(mk("question")),
  esc: AR.escalation(mk("question", { escalated_ts: "2026-12-28T10:00:00Z", escalated_from: "mgr", escalated_reason: "busy" })),
  hasNeedsMeFn: typeof AR.alertNeedsMe === "function",
  hasCategoryFn: typeof AR.alertNeedsMeCategory === "function",
}));
"""
    )
    assert got["kinds"] == REGISTERED_ALERT_KINDS
    assert got["telegramKinds"] == [
        "question",
        "secret_request",
        "long_tool",
        "usage",
        "session_error",
        "run",
        "agent_alert",
        "resource",
        "oom_kill",
        "new_message",
        "guardrail",
        "provider_incident",
        "messages",
    ]
    assert got["defaults"] == {k: True for k in REGISTERED_ALERT_KINDS}
    assert got["titles"]["question"] == "QUESTION"
    assert got["titles"]["agent_alert"] == "ALERT"
    assert got["titles"]["session_control"] == "SESSION CONTROL"
    assert got["permTitle"] == "PERMISSION"
    assert got["resTitleInline"] == "RESOURCE CRITICAL"
    assert got["resTitleDrawer"] == "CRITICAL"
    assert got["guardrailColor"] == "warning"
    assert got["agentAlertColor"] == "error"
    assert got["intruderSource"] == "Telegram @bob"
    assert got["mgrStart"] is True
    assert got["mgrQuestion"] is False
    assert got["esc"] == "Escalated from mgr: busy"

    # Also verify model.ts re-exports alertSpec, alertNeedsMeCategory, alertNeedsMe
    model_check = _run_react(
        r"""
const h = createNeedsMeHarness();
const M = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/model.ts"));
const unk = { id: "u1", kind: "bug_report", session: "w1", text: "Bug", ts: "2026-12-28T10:00:00Z", seen: false, resolved: false, data: {}, questions: [] };
console.log(JSON.stringify({
  spec: M.alertSpec(unk),
  category: M.alertNeedsMeCategory(unk),
  needsMe: M.alertNeedsMe(unk),
}));
"""
    )
    assert model_check == {
        "spec": {"title": "BUG REPORT"},
        "category": "alerts",
        "needsMe": True,
    }


@needs_node
def test_d4_alert_spec_fallback_for_unregistered_kind():
    """D4: alertSpec falls back safely for unregistered kinds (e.g. bug_report) without polluting registry exports."""
    got = _run_pure_registry(
        r"""
const a1 = { id: "b1", kind: "bug_report", session: "w1", text: "Crash", ts: "2026-12-28T10:00:00Z", seen: false, resolved: false, data: {}, questions: [] };
const a2 = { id: "b2", kind: "bug_report", session: null, text: "Crash", ts: "2026-12-28T10:00:00Z", seen: true, resolved: false, data: {}, questions: [] };
const a3 = { id: "b3", kind: "custom_weird_kind", session: "s2", text: "Hi", ts: "2026-12-28T10:00:00Z", seen: false, resolved: false, data: {}, questions: [] };
console.log(JSON.stringify({
  spec1: AR.alertSpec(a1),
  spec3: AR.alertSpec(a3),
  title1: AR.alertTitle(a1),
  title1Drawer: AR.alertTitle(a1, true),
  color1: AR.alertColor(a1),
  source1: AR.alertSource(a1),
  source2: AR.alertSource(a2),
  isMgr: AR.isManagerApproval(a1),
  cat1: AR.alertNeedsMeCategory(a1),
  needs1: AR.alertNeedsMe(a1),
  needs2: AR.alertNeedsMe(a2),
  inKinds: AR.USER_ALERT_KINDS.includes("bug_report"),
  inTelegram: AR.TELEGRAM_KINDS.includes("bug_report"),
  inTitles: "bug_report" in AR.ALERT_TITLES,
  inDefaults: "bug_report" in AR.defaultAlerts,
}));
"""
    )
    assert got == {
        "spec1": {"title": "BUG REPORT"},
        "spec3": {"title": "CUSTOM WEIRD KIND"},
        "title1": "BUG REPORT",
        "title1Drawer": "BUG REPORT",
        "color1": "error",
        "source1": "w1",
        "source2": "flotilla",
        "isMgr": False,
        "cat1": "alerts",
        "needs1": True,
        "needs2": False,
        "inKinds": False,
        "inTelegram": False,
        "inTitles": False,
        "inDefaults": False,
    }


@needs_node
def test_d4_alert_needs_me_category_for_all_kinds():
    """D4: alertNeedsMeCategory classifies every registered kind plus unknown kinds via AlertSpec.needsMe."""
    got = _run_pure_registry(
        r"""
const kinds = [...AR.USER_ALERT_KINDS, "bug_report"];
const out = {};
const specs = {};
for (const kind of kinds) {
  const a = { id: kind, kind, session: "w1", text: "", ts: "2026-12-28T10:00:00Z", seen: false, resolved: false, data: {}, questions: [] };
  out[kind] = AR.alertNeedsMeCategory(a);
  specs[kind] = AR.alertSpec(a).needsMe ?? null;
}
console.log(JSON.stringify({ out, specs }));
"""
    )
    expected = {
        "question": "questions",
        "secret_request": "questions",
        "session_start": "questions",
        "peer_graph": "questions",
        "session_control": "questions",
        "agent_alert": "agent_alerts",
        "run": "alerts",
        "long_tool": "alerts",
        "usage": "alerts",
        "telegram_intruder": "alerts",
        "session_error": "alerts",
        "resource": "alerts",
        "oom_kill": "alerts",
        "new_message": "alerts",
        "guardrail": "alerts",
        "provider_incident": "alerts",
        "bug_report": "alerts",
    }
    assert got["out"] == expected
    # Verify declarative AlertSpec.needsMe fields for non-default categories
    for k in (
        "question",
        "secret_request",
        "session_start",
        "peer_graph",
        "session_control",
    ):
        assert got["specs"][k] == "questions", k
    assert got["specs"]["agent_alert"] == "agent_alerts"


@needs_node
def test_d4_alert_needs_me_truth_table_all_kinds():
    """D4: alertNeedsMe implements exact active/handled rules for interactive kinds, provider_incident, and seen-based kinds."""
    cases = [
        # question: !resolved && !dismissed_ts (ignores seen)
        ("q_open_unseen", _alert("1", "question", seen=False, resolved=False), True),
        ("q_open_seen", _alert("2", "question", seen=True, resolved=False), True),
        (
            "q_resolved_unseen",
            _alert("3", "question", seen=False, resolved=True),
            False,
        ),
        (
            "q_dismissed_unseen",
            _alert(
                "4",
                "question",
                seen=False,
                resolved=False,
                data={"dismissed_ts": "2026-12-28T10:01:00Z"},
            ),
            False,
        ),
        (
            "q_dismissed_seen",
            _alert(
                "5",
                "question",
                seen=True,
                resolved=False,
                data={"dismissed_ts": "2026-12-28T10:01:00Z"},
            ),
            False,
        ),
        # secret_request: !resolved && (state == null || state === 'pending')
        (
            "sr_no_state_seen",
            _alert("6", "secret_request", seen=True, resolved=False, data={}),
            True,
        ),
        (
            "sr_null_state_seen",
            _alert(
                "7", "secret_request", seen=True, resolved=False, data={"state": None}
            ),
            True,
        ),
        (
            "sr_pending_unseen",
            _alert(
                "8",
                "secret_request",
                seen=False,
                resolved=False,
                data={"state": "pending"},
            ),
            True,
        ),
        (
            "sr_pending_seen",
            _alert(
                "9",
                "secret_request",
                seen=True,
                resolved=False,
                data={"state": "pending"},
            ),
            True,
        ),
        (
            "sr_resolved_pending",
            _alert(
                "10",
                "secret_request",
                seen=False,
                resolved=True,
                data={"state": "pending"},
            ),
            False,
        ),
        (
            "sr_provided",
            _alert(
                "11",
                "secret_request",
                seen=False,
                resolved=False,
                data={"state": "provided"},
            ),
            False,
        ),
        (
            "sr_declined",
            _alert(
                "12",
                "secret_request",
                seen=False,
                resolved=False,
                data={"state": "declined"},
            ),
            False,
        ),
        (
            "sr_revoked",
            _alert(
                "13",
                "secret_request",
                seen=False,
                resolved=False,
                data={"state": "revoked"},
            ),
            False,
        ),
        # provider_incident: !seen || (!resolved && status === 'held')
        (
            "pi_held_unseen",
            _alert(
                "14",
                "provider_incident",
                seen=False,
                resolved=False,
                data={"status": "held"},
            ),
            True,
        ),
        (
            "pi_held_seen",
            _alert(
                "15",
                "provider_incident",
                seen=True,
                resolved=False,
                data={"status": "held"},
            ),
            True,
        ),
        (
            "pi_held_resolved_unseen",
            _alert(
                "16",
                "provider_incident",
                seen=False,
                resolved=True,
                data={"status": "held"},
            ),
            True,
        ),
        (
            "pi_held_resolved_seen",
            _alert(
                "17",
                "provider_incident",
                seen=True,
                resolved=True,
                data={"status": "held"},
            ),
            False,
        ),
        (
            "pi_recovering_unseen",
            _alert(
                "18",
                "provider_incident",
                seen=False,
                resolved=False,
                data={"status": "recovering"},
            ),
            True,
        ),
        (
            "pi_recovering_seen",
            _alert(
                "19",
                "provider_incident",
                seen=True,
                resolved=False,
                data={"status": "recovering"},
            ),
            False,
        ),
        (
            "pi_closed_unseen",
            _alert(
                "20",
                "provider_incident",
                seen=False,
                resolved=True,
                data={"status": "closed"},
            ),
            True,
        ),
        (
            "pi_closed_seen",
            _alert(
                "21",
                "provider_incident",
                seen=True,
                resolved=True,
                data={"status": "closed"},
            ),
            False,
        ),
    ]
    # Manager approval kinds: session_start, peer_graph, session_control
    for mk in ("session_start", "peer_graph", "session_control"):
        cases.extend(
            [
                (
                    f"{mk}_no_status_seen",
                    _alert(f"{mk}1", mk, seen=True, resolved=False, data={}),
                    True,
                ),
                (
                    f"{mk}_pending_seen",
                    _alert(
                        f"{mk}2",
                        mk,
                        seen=True,
                        resolved=False,
                        data={"status": "pending_approval"},
                    ),
                    True,
                ),
                (
                    f"{mk}_starting_seen",
                    _alert(
                        f"{mk}3",
                        mk,
                        seen=True,
                        resolved=False,
                        data={"status": "starting"},
                    ),
                    True,
                ),
                (
                    f"{mk}_resolved",
                    _alert(
                        f"{mk}4",
                        mk,
                        seen=False,
                        resolved=True,
                        data={"status": "pending_approval"},
                    ),
                    False,
                ),
                (
                    f"{mk}_started",
                    _alert(
                        f"{mk}5",
                        mk,
                        seen=False,
                        resolved=False,
                        data={"status": "started"},
                    ),
                    False,
                ),
                (
                    f"{mk}_applied",
                    _alert(
                        f"{mk}6",
                        mk,
                        seen=False,
                        resolved=False,
                        data={"status": "applied"},
                    ),
                    False,
                ),
                (
                    f"{mk}_denied",
                    _alert(
                        f"{mk}7",
                        mk,
                        seen=False,
                        resolved=False,
                        data={"status": "denied"},
                    ),
                    False,
                ),
                (
                    f"{mk}_failed",
                    _alert(
                        f"{mk}8",
                        mk,
                        seen=False,
                        resolved=False,
                        data={"status": "failed"},
                    ),
                    False,
                ),
            ]
        )
    # All remaining seen-based kinds + unknown kind
    seen_based = [
        "agent_alert",
        "run",
        "long_tool",
        "usage",
        "telegram_intruder",
        "session_error",
        "resource",
        "oom_kill",
        "new_message",
        "guardrail",
        "bug_report",
    ]
    for sk in seen_based:
        cases.extend(
            [
                (
                    f"{sk}_unseen_open",
                    _alert(f"{sk}1", sk, seen=False, resolved=False),
                    True,
                ),
                (
                    f"{sk}_unseen_resolved",
                    _alert(f"{sk}2", sk, seen=False, resolved=True),
                    True,
                ),
                (
                    f"{sk}_seen_open",
                    _alert(f"{sk}3", sk, seen=True, resolved=False),
                    False,
                ),
                (
                    f"{sk}_seen_resolved",
                    _alert(f"{sk}4", sk, seen=True, resolved=True),
                    False,
                ),
            ]
        )

    got = _run_pure_registry(
        r"""
const out = {};
for (const [label, alert] of ARGS.cases) {
  out[label] = AR.alertNeedsMe(alert);
}
console.log(JSON.stringify(out));
""",
        {"cases": [[label, alert] for label, alert, _ in cases]},
    )
    for label, _, expected in cases:
        assert got[label] is expected, (
            f"{label}: got {got[label]!r}, expected {expected!r}"
        )


# =============================================================================
# D5. countNeedsMe live badge count (needsMe.ts)
# =============================================================================


@needs_node
def test_d5_count_needs_me_concrete_example_and_empty():
    """D5: countNeedsMe counts alertNeedsMe alerts plus pendingTelegram, matches the D5 concrete example (=6), and returns 0 when empty."""
    alerts = [
        _alert(
            "q_open_seen",
            "question",
            seen=True,
            resolved=False,
            data={"question_id": "q1"},
        ),  # +1
        _alert(
            "q_res_unseen",
            "question",
            seen=False,
            resolved=True,
            data={"question_id": "q2"},
        ),  # +0
        _alert(
            "sr_pending",
            "secret_request",
            seen=True,
            resolved=False,
            data={"state": "pending"},
        ),  # +1
        _alert(
            "ss_denied",
            "session_start",
            seen=False,
            resolved=False,
            data={"status": "denied"},
        ),  # +0
        _alert("aa_unread", "agent_alert", seen=False),  # +1
        _alert("aa_read", "agent_alert", seen=True),  # +0
        _alert("run_unread", "run", seen=False),  # +1
        _alert(
            "pi_held_seen",
            "provider_incident",
            seen=True,
            resolved=False,
            data={"status": "held"},
        ),  # +1
    ]
    pending = [_telegram("tg1")]  # +1
    got = _run_pure_needs_me(
        r"""
console.log(JSON.stringify({
  empty: NM.countNeedsMe([], []),
  onlyTg: NM.countNeedsMe([], ARGS.pending),
  example: NM.countNeedsMe(ARGS.alerts, ARGS.pending),
  // Healthy running/paused runs never affect countNeedsMe
  selWithRuns: NM.selectNeedsMe(ARGS.alerts, ARGS.pending, ARGS.runs, { filter: "all", showHandled: false }).counts,
}));
""",
        {
            "alerts": alerts,
            "pending": pending,
            "runs": [_run("r1", "running"), _run("r2", "paused")],
        },
    )
    assert got["empty"] == 0
    assert got["onlyTg"] == 1
    assert got["example"] == 6
    # Verify running/paused runs show in runs count (2) while alert+telegram count remains 6
    assert got["selWithRuns"]["runs"] == 2
    assert (
        got["selWithRuns"]["questions"]
        + got["selWithRuns"]["agent_alerts"]
        + got["selWithRuns"]["alerts"]
        == 6
    )


# =============================================================================
# D6. Filter pills, URL query parsing, and hiding handled items (needsMe.ts)
# =============================================================================


@needs_node
def test_d6_filter_constants_and_parse_needs_me_filter():
    """D6: NEEDS_ME_FILTERS, NEEDS_ME_FILTER_LABELS, and parseNeedsMeFilter match exact spec values."""
    got = _run_pure_needs_me(
        r"""
const inputs = ["all", "questions", "agent_alerts", "runs", "alerts", null, undefined, "", "unknown", "ALL", "Questions"];
console.log(JSON.stringify({
  filters: Array.from(NM.NEEDS_ME_FILTERS),
  labels: NM.NEEDS_ME_FILTER_LABELS,
  parsed: inputs.map((v) => NM.parseNeedsMeFilter(v)),
}));
"""
    )
    assert got["filters"] == ["all", "questions", "agent_alerts", "runs", "alerts"]
    assert got["labels"] == {
        "all": "All",
        "questions": "Questions & Approvals",
        "agent_alerts": "Agent alerts",
        "runs": "Tracked runs",
        "alerts": "Alerts",
    }
    assert got["parsed"] == [
        "all",
        "questions",
        "agent_alerts",
        "runs",
        "alerts",
        "all",
        "all",
        "all",
        "all",
        "all",
        "all",
    ]


@needs_node
def test_d6_select_needs_me_filtering_counts_handled_counts_and_visible_sections():
    """D6: selectNeedsMe hides handled items when showHandled=false, includes them when true, and computes counts, handledCounts, and visibleSections."""
    alerts = [
        _alert("q1", "question", seen=True, resolved=False, ts="2026-12-28T10:00:00Z"),
        _alert(
            "q2_done", "question", seen=False, resolved=True, ts="2026-12-28T10:10:00Z"
        ),
        _alert(
            "sr1_done",
            "secret_request",
            seen=False,
            resolved=False,
            data={"state": "provided"},
            ts="2026-12-28T10:05:00Z",
        ),
        _alert("aa1", "agent_alert", seen=False, ts="2026-12-28T10:00:00Z"),
        _alert("aa2_read", "agent_alert", seen=True, ts="2026-12-28T10:05:00Z"),
        _alert("al1", "session_error", seen=False, ts="2026-12-28T10:00:00Z"),
        _alert("al2_read", "run", seen=True, ts="2026-12-28T10:05:00Z"),
        _alert("al3_unk", "bug_report", seen=False, ts="2026-12-28T10:02:00Z"),
    ]
    pending = [_telegram("tg1")]
    runs = [
        _run("r_run", "running"),
        _run("r_pause", "paused"),
        _run("r_stall", "stalled"),
        _run("r_end", "ended"),
        _run("r_fail", "failed"),
    ]
    got = _run_pure_needs_me(
        r"""
const activeAll = NM.selectNeedsMe(ARGS.alerts, ARGS.pending, ARGS.runs, { filter: "all", showHandled: false });
const handledAll = NM.selectNeedsMe(ARGS.alerts, ARGS.pending, ARGS.runs, { filter: "all", showHandled: true });
const onlyRuns = NM.selectNeedsMe(ARGS.alerts, ARGS.pending, ARGS.runs, { filter: "runs", showHandled: false });
const emptyFilterAll = NM.selectNeedsMe([], [], [], { filter: "all", showHandled: false });
const emptySpecific = NM.selectNeedsMe([], [], [], { filter: "agent_alerts", showHandled: false });
const partialAll = NM.selectNeedsMe([ARGS.alerts[3], ARGS.alerts[5]], [], [], { filter: "all", showHandled: false });
const ids = (xs) => xs.map((x) => x.id ?? x.request_id);
console.log(JSON.stringify({
  active: {
    questions: ids(activeAll.questions),
    pendingTelegram: ids(activeAll.pendingTelegram),
    agentAlerts: ids(activeAll.agentAlerts),
    runs: ids(activeAll.runs),
    alerts: ids(activeAll.alerts),
    counts: activeAll.counts,
    handledCounts: activeAll.handledCounts,
    visibleSections: activeAll.visibleSections,
  },
  handled: {
    questions: ids(handledAll.questions),
    pendingTelegram: ids(handledAll.pendingTelegram),
    agentAlerts: ids(handledAll.agentAlerts),
    runs: ids(handledAll.runs),
    alerts: ids(handledAll.alerts),
    counts: handledAll.counts,
    handledCounts: handledAll.handledCounts,
    visibleSections: handledAll.visibleSections,
  },
  onlyRunsSections: onlyRuns.visibleSections,
  emptyAllSections: emptyFilterAll.visibleSections,
  emptySpecificSections: emptySpecific.visibleSections,
  partialAllSections: partialAll.visibleSections,
}));
""",
        {"alerts": alerts, "pending": pending, "runs": runs},
    )
    assert got["active"]["questions"] == ["q1"]
    assert got["active"]["pendingTelegram"] == ["tg1"]
    assert got["active"]["agentAlerts"] == ["aa1"]
    assert set(got["active"]["runs"]) == {"r_stall", "r_run", "r_pause"}
    assert got["active"]["alerts"] == ["al3_unk", "al1"]
    assert got["active"]["counts"] == {
        "all": 8,
        "questions": 2,
        "agent_alerts": 1,
        "runs": 3,
        "alerts": 2,
    }
    assert got["active"]["handledCounts"] == {
        "all": 6,
        "questions": 2,
        "agent_alerts": 1,
        "runs": 2,
        "alerts": 1,
    }
    assert got["active"]["visibleSections"] == [
        "questions",
        "agent_alerts",
        "runs",
        "alerts",
    ]

    assert got["handled"]["questions"] == ["q1", "q2_done", "sr1_done"]
    assert got["handled"]["pendingTelegram"] == ["tg1"]
    assert got["handled"]["agentAlerts"] == ["aa1", "aa2_read"]
    assert got["handled"]["runs"] == ["r_stall", "r_run", "r_pause", "r_fail", "r_end"]
    assert got["handled"]["alerts"] == ["al3_unk", "al1", "al2_read"]
    assert got["handled"]["counts"] == {
        "all": 14,
        "questions": 4,
        "agent_alerts": 2,
        "runs": 5,
        "alerts": 3,
    }
    # handledCounts is independent of showHandled
    assert got["handled"]["handledCounts"] == got["active"]["handledCounts"]
    assert got["handled"]["visibleSections"] == [
        "questions",
        "agent_alerts",
        "runs",
        "alerts",
    ]

    assert got["onlyRunsSections"] == ["runs"]
    assert got["emptyAllSections"] == []
    assert got["emptySpecificSections"] == ["agent_alerts"]
    assert got["partialAllSections"] == ["agent_alerts", "alerts"]


@needs_node
def test_d6_select_needs_me_sorting_and_tiebreakers():
    """D6: Alert buckets sort active first then newest ts (invalid ts=0) then id; telegram sorts newest ts then request_id; runs sort by state priority then newest started_ts then id."""
    alerts = [
        # Active alerts with various timestamps including tie and invalid ts
        _alert("q_bad", "question", seen=False, resolved=False, ts="not-a-date"),
        _alert(
            "q_tie_b", "question", seen=False, resolved=False, ts="2026-12-28T10:00:00Z"
        ),
        _alert(
            "q_tie_a", "question", seen=False, resolved=False, ts="2026-12-28T10:00:00Z"
        ),
        _alert(
            "q_new", "question", seen=True, resolved=False, ts="2026-12-28T11:00:00Z"
        ),
        # Handled alerts with NEWER ts than active ones -> must still come AFTER all active alerts
        _alert(
            "q_done_newest",
            "question",
            seen=False,
            resolved=True,
            ts="2026-12-28T12:00:00Z",
        ),
        _alert(
            "q_done_old",
            "question",
            seen=False,
            resolved=True,
            ts="2026-12-28T09:00:00Z",
        ),
    ]
    pending = [
        _telegram("tg_bad", ts="invalid"),
        _telegram("tg_b", ts="2026-12-28T10:00:00Z"),
        _telegram("tg_a", ts="2026-12-28T10:00:00Z"),
        _telegram("tg_new", ts="2026-12-28T11:00:00Z"),
    ]
    runs = [
        _run("r_ended_newest", "ended", started_ts="2026-12-28T15:00:00Z"),
        _run("r_failed_1", "failed", started_ts="2026-12-28T14:00:00Z"),
        _run("r_paused_1", "paused", started_ts="2026-12-28T13:00:00Z"),
        _run("r_running_tie_b", "running", started_ts="2026-12-28T10:00:00Z"),
        _run("r_running_tie_a", "running", started_ts="2026-12-28T10:00:00Z"),
        _run("r_running_new", "running", started_ts="2026-12-28T12:00:00Z"),
        _run("r_stalled_old", "stalled", started_ts="2026-12-28T08:00:00Z"),
    ]
    got = _run_pure_needs_me(
        r"""
const res = NM.selectNeedsMe(ARGS.alerts, ARGS.pending, ARGS.runs, { filter: "all", showHandled: true });
console.log(JSON.stringify({
  questions: res.questions.map((a) => a.id),
  pendingTelegram: res.pendingTelegram.map((t) => t.request_id),
  runs: res.runs.map((r) => r.id),
}));
""",
        {"alerts": alerts, "pending": pending, "runs": runs},
    )
    assert got["questions"] == [
        "q_new",
        "q_tie_a",
        "q_tie_b",
        "q_bad",
        "q_done_newest",
        "q_done_old",
    ]
    assert got["pendingTelegram"] == ["tg_new", "tg_a", "tg_b", "tg_bad"]
    assert got["runs"] == [
        "r_stalled_old",
        "r_running_new",
        "r_running_tie_a",
        "r_running_tie_b",
        "r_paused_1",
        "r_failed_1",
        "r_ended_newest",
    ]


# =============================================================================
# D7. Property check on needsMe.ts (Hypothesis)
# =============================================================================

_TS_STRAT = st.one_of(
    st.sampled_from(
        [
            "2026-12-28T08:00:00.000Z",
            "2026-12-28T09:00:00.000Z",
            "2026-12-28T10:00:00.000Z",
            "2026-12-28T11:00:00.000Z",
            "2026-12-28T12:00:00.000Z",
        ]
    ),
    st.sampled_from(["", "invalid-ts"]),
)


@st.composite
def _alert_strat(draw):
    aid = draw(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=8)
    )
    kind = draw(st.sampled_from([*REGISTERED_ALERT_KINDS, "bug_report"]))
    seen = draw(st.booleans())
    resolved = draw(st.booleans())
    ts = draw(_TS_STRAT)
    data = {}
    if kind == "question":
        if draw(st.booleans()):
            data["dismissed_ts"] = "2026-12-28T10:30:00.000Z"
    elif kind == "secret_request":
        state = draw(
            st.sampled_from([None, "pending", "provided", "declined", "revoked"])
        )
        if state is not None:
            data["state"] = state
    elif kind in ("session_start", "peer_graph", "session_control"):
        status = draw(
            st.sampled_from(
                [
                    None,
                    "pending_approval",
                    "starting",
                    "started",
                    "applied",
                    "denied",
                    "failed",
                ]
            )
        )
        if status is not None:
            data["status"] = status
    elif kind == "provider_incident":
        data["status"] = draw(st.sampled_from(["held", "recovering", "closed"]))
    return _alert(aid, kind, seen=seen, resolved=resolved, ts=ts, data=data)


@st.composite
def _tg_strat(draw):
    rid = draw(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=8)
    )
    ts = draw(_TS_STRAT)
    return _telegram(rid, ts=ts)


@st.composite
def _run_strat(draw):
    rid = draw(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=8)
    )
    state = draw(st.sampled_from(RUN_STATES))
    started_ts = draw(_TS_STRAT)
    return _run(rid, state, started_ts=started_ts)


@needs_node
@given(
    alerts=st.lists(_alert_strat(), max_size=25, unique_by=lambda a: a["id"]),
    pending=st.lists(_tg_strat(), max_size=6, unique_by=lambda t: t["request_id"]),
    runs=st.lists(_run_strat(), max_size=12, unique_by=lambda r: r["id"]),
    filt=st.sampled_from(NEEDS_ME_FILTERS),
    show_handled=st.booleans(),
)
def test_d7_select_needs_me_property(alerts, pending, runs, filt, show_handled):
    """D7: Partitioning, uniqueness, count consistency, countNeedsMe agreement, and active/state ordering invariants hold for all inputs."""
    got = _run_pure_needs_me(
        r"""
const sel = NM.selectNeedsMe(ARGS.alerts, ARGS.pending, ARGS.runs, {
  filter: ARGS.filter,
  showHandled: ARGS.showHandled,
});
const badgeCount = NM.countNeedsMe(ARGS.alerts, ARGS.pending);
const bucketInfo = (xs) => xs.map((a) => ({ id: a.id, active: AR.alertNeedsMe(a) }));
console.log(JSON.stringify({
  questions: bucketInfo(sel.questions),
  agentAlerts: bucketInfo(sel.agentAlerts),
  alerts: bucketInfo(sel.alerts),
  runs: sel.runs.map((r) => ({ id: r.id, state: r.state })),
  counts: sel.counts,
  handledCounts: sel.handledCounts,
  badgeCount,
}));
""",
        {
            "alerts": alerts,
            "pending": pending,
            "runs": runs,
            "filter": filt,
            "showHandled": show_handled,
        },
    )

    # 1. Every alert appears in at most one bucket, and when showHandled=true appears in exact union.
    q_ids = [x["id"] for x in got["questions"]]
    aa_ids = [x["id"] for x in got["agentAlerts"]]
    al_ids = [x["id"] for x in got["alerts"]]
    all_out_alert_ids = q_ids + aa_ids + al_ids
    assert len(all_out_alert_ids) == len(set(all_out_alert_ids)), (
        "alert duplicated across or within buckets"
    )
    input_alert_ids = {a["id"] for a in alerts}
    assert set(all_out_alert_ids) <= input_alert_ids
    if show_handled:
        assert set(all_out_alert_ids) == input_alert_ids

    # 2. Every run appears at most once, and when showHandled=true appears exactly once.
    out_run_ids = [r["id"] for r in got["runs"]]
    assert len(out_run_ids) == len(set(out_run_ids)), "run duplicated"
    input_run_ids = {r["id"] for r in runs}
    assert set(out_run_ids) <= input_run_ids
    if show_handled:
        assert set(out_run_ids) == input_run_ids

    # 3. counts.all === sum of section counts
    c = got["counts"]
    assert c["all"] == c["questions"] + c["agent_alerts"] + c["runs"] + c["alerts"]
    hc = got["handledCounts"]
    assert hc["all"] == hc["questions"] + hc["agent_alerts"] + hc["runs"] + hc["alerts"]

    # 4. When showHandled=false, alert + telegram counts equal countNeedsMe
    if not show_handled:
        assert c["questions"] + c["agent_alerts"] + c["alerts"] == got["badgeCount"]

    # 5. Active items precede handled items in every alert bucket; run state priority is non-decreasing.
    for bucket_name in ("questions", "agentAlerts", "alerts"):
        flags = [x["active"] for x in got[bucket_name]]
        seen_false = False
        for flag in flags:
            if not flag:
                seen_false = True
            else:
                assert not seen_false, (
                    f"active item appeared after handled item in {bucket_name}: {got[bucket_name]}"
                )

    priorities = [RUN_STATE_PRIORITY[r["state"]] for r in got["runs"]]
    assert priorities == sorted(priorities), (
        f"runs not sorted by state priority: {got['runs']}"
    )


# =============================================================================
# D8. Inline interactive cards without opening a drawer
# =============================================================================


@needs_node
def test_d8_alert_card_header_action_and_show_new_badge():
    """D8: AlertCard renders action opposite header when !open (justify='space-between') and renders new badge when showNewBadge && !seen && !dismissed, preserving existing modes."""
    got = _run_react(
        r"""
const h = createNeedsMeHarness();
const { AlertCard } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/AlertCard.tsx"));
const ce = h.env.ReactStub.createElement;
const baseAlert = {
  id: "a1", kind: "agent_alert", session: "w1", text: "Done", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: {}, questions: [],
};
const seenAlert = { ...baseAlert, id: "a2", seen: true };
const dismissedQ = {
  id: "a3", kind: "question", session: "w1", text: "Pick?", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: { dismissed_ts: "2026-12-28T10:05:00Z" }, questions: [],
};

function inspect(props) {
  const tree = h.env.renderTree(ce(AlertCard, props, ce("span", null, "body")));
  const newBadges = h.env.findAll(tree, (n) =>
    h.env.hasClass(n, "ant-badge") && n.props["data-status"] === "error" && n.props["data-text"] === "new"
  );
  const actionBtns = h.env.findAll(tree, (n) => n.tag === "button" && n.props["data-test-action"] === "1");
  const spaceBetweenHeader = h.env.findAll(tree, (n) =>
    n.props?.["data-justify"] === "space-between" &&
    h.env.findAll(n, (ch) => ch.props?.["data-test-action"] === "1").length > 0
  );
  return {
    hasNewBadge: newBadges.length > 0,
    hasAction: actionBtns.length > 0,
    actionInSpaceBetweenRow: spaceBetweenHeader.length > 0,
    text: h.env.textOf(tree),
  };
}

const actNode = ce("button", { "data-test-action": "1" }, "Mark read");
console.log(JSON.stringify({
  plainNoAction: inspect({ alert: baseAlert }),
  inlineWithActionAndBadge: inspect({ alert: baseAlert, action: actNode, showNewBadge: true }),
  inlineSeenNoBadge: inspect({ alert: seenAlert, action: actNode, showNewBadge: true }),
  inlineDismissedNoBadge: inspect({ alert: dismissedQ, action: actNode, showNewBadge: true }),
  bellMode: inspect({ alert: baseAlert, open: () => {}, action: actNode }),
  compactMode: inspect({ alert: baseAlert, compact: true }),
}));
"""
    )
    assert got["plainNoAction"]["hasNewBadge"] is False
    assert got["plainNoAction"]["hasAction"] is False
    assert got["inlineWithActionAndBadge"]["hasNewBadge"] is True
    assert got["inlineWithActionAndBadge"]["hasAction"] is True
    assert got["inlineWithActionAndBadge"]["actionInSpaceBetweenRow"] is True
    assert got["inlineSeenNoBadge"]["hasNewBadge"] is False
    assert got["inlineSeenNoBadge"]["hasAction"] is True
    assert got["inlineDismissedNoBadge"]["hasNewBadge"] is False
    assert got["bellMode"]["hasNewBadge"] is True
    assert got["bellMode"]["hasAction"] is True
    assert "ALERT" in got["compactMode"]["text"]
    assert "body" in got["compactMode"]["text"]


@needs_node
def test_d8_alert_view_inline_card_wrappers_resource_title_and_dismissed_question():
    """D8: AlertView supports inlineCard (uniform AlertCard headers, status='none' on manager/intruder/provider wrappers, forwarded action/showNewBadge, RESOURCE title, dismissed_ts closed, bug_report fallback) while keeping drawer mode and guardrail view."""
    drawer_src = NOTIFY_DRAWER_TSX.read_text(encoding="utf-8")
    assert "['guardrail']: GuardrailAlertView" in drawer_src

    got = _run_react(
        r"""
const h = createNeedsMeHarness();
const { AlertView } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NotifyDrawer.tsx"));
const ce = h.env.ReactStub.createElement;
const sessions = new Set(["w1"]);
const actBtn = ce("button", { "data-act": "mark" }, "Mark read");

function inspect(alert, { inlineCard = true, action = actBtn } = {}) {
  const tree = h.env.renderTree(ce(AlertView, { alert, session: null, sessions, action, inlineCard }));
  const tags = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-tag")).map((n) => ({
    text: h.env.textOf(n),
    color: n.props["data-color"] ?? null,
  }));
  const hasAction = h.env.findAll(tree, (n) => n.tag === "button" && n.props["data-act"] === "mark").length > 0;
  const hasNewBadge = h.env.findAll(tree, (n) =>
    h.env.hasClass(n, "ant-badge") && n.props["data-status"] === "error" && n.props["data-text"] === "new"
  ).length > 0;
  const buttonTexts = h.env.findAll(tree, (n) => n.tag === "button").map((n) => h.env.textOf(n));
  return { tags, hasAction, hasNewBadge, buttonTexts, text: h.env.textOf(tree) };
}

const deniedMgr = {
  id: "m1", kind: "session_start", session: "mgr", text: "Start w2", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: true, data: { request_id: "req1", name: "w2", status: "denied" }, questions: [],
};
const intruder = {
  id: "i1", kind: "telegram_intruder", session: null, text: "Hello", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: true, data: { user_id: 99, username: "eve", text: "hi" }, questions: [],
};
const providerHeld = {
  id: "p1", kind: "provider_incident", session: null, text: "Hold", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: true, data: { incident_id: "inc1", hold_generation: 1, scope: "claude", status: "closed", cause: "account_hold" }, questions: [],
};
const runAlert = {
  id: "r1", kind: "run", session: "w1", text: "Run failed", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: { run_id: "run1", run_name: "ETL", state: "failed" }, questions: [],
};
const oomAlert = {
  id: "o1", kind: "oom_kill", session: "w1", text: "OOM", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: { host: "h1", comm: "python", pid: 10 }, questions: [],
};
const guardrailAlert = {
  id: "g1", kind: "guardrail", session: "w1", text: "Blocked", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: { rule: "r1", mode: "block", tool: "Bash", reason: "nope" }, questions: [],
};
const resWarn = {
  id: "rw1", kind: "resource", session: null, text: "RAM high", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: { level: "warning", host: "h1" }, questions: [],
};
const resCrit = {
  id: "rc1", kind: "resource", session: null, text: "Disk full", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: { level: "critical", host: "h1" }, questions: [],
};
const dismissedQ = {
  id: "qd1", kind: "question", session: "w1", text: "Pick color?", ts: "2026-12-28T10:00:00Z",
  seen: true, resolved: false, data: { question_id: "q99", dismissed_ts: "2026-12-28T10:02:00Z" },
  questions: [{ question: "Pick color?", options: [{ label: "Red" }] }],
};
const bugReport = {
  id: "br1", kind: "bug_report", session: "w1", text: "Found a bug", ts: "2026-12-28T10:00:00Z",
  seen: false, resolved: false, data: {}, questions: [],
};

console.log(JSON.stringify({
  deniedMgr: inspect(deniedMgr),
  intruder: inspect(intruder),
  providerClosed: inspect(providerHeld),
  runAlert: inspect(runAlert),
  oomAlert: inspect(oomAlert),
  guardrailAlert: inspect(guardrailAlert),
  resWarnInline: inspect(resWarn, { inlineCard: true }),
  resCritInline: inspect(resCrit, { inlineCard: true }),
  resWarnDrawer: inspect(resWarn, { inlineCard: false, action: undefined }),
  dismissedQ: inspect(dismissedQ),
  bugReport: inspect(bugReport),
}));
"""
    )

    for key in (
        "deniedMgr",
        "intruder",
        "providerClosed",
        "runAlert",
        "oomAlert",
        "guardrailAlert",
        "bugReport",
    ):
        assert got[key]["hasAction"] is True, f"{key} missing forwarded header action"
        assert got[key]["hasNewBadge"] is True, f"{key} missing new badge"

    # Denied/handled manager, intruder, and provider_incident inline cards must pass status="none" (no conflicting green "resolved" tag)
    for key in ("deniedMgr", "intruder", "providerClosed"):
        resolved_tags = [
            t
            for t in got[key]["tags"]
            if t["text"] == "resolved" and t["color"] == "success"
        ]
        assert resolved_tags == [], (
            f"{key} showed conflicting resolved tag: {got[key]['tags']}"
        )

    assert any(t["text"] == "RESOURCE WARNING" for t in got["resWarnInline"]["tags"])
    assert any(t["text"] == "RESOURCE CRITICAL" for t in got["resCritInline"]["tags"])
    assert any(t["text"] == "WARNING" for t in got["resWarnDrawer"]["tags"])
    assert not any(
        t["text"] == "RESOURCE WARNING" for t in got["resWarnDrawer"]["tags"]
    )

    # Dismissed ask_user question must not render interactive QuestionForm Submit/Dismiss buttons
    assert "Submit" not in got["dismissedQ"]["buttonTexts"]
    assert "Dismiss" not in got["dismissedQ"]["buttonTexts"]
    assert any(t["text"] == "Dismissed" for t in got["dismissedQ"]["tags"])

    assert any(t["text"] == "BUG REPORT" for t in got["bugReport"]["tags"])
    assert "Found a bug" in got["bugReport"]["text"]


@needs_node
def test_d8_needs_me_page_renders_all_inline_cards_and_mark_read_without_drawer():
    """D8: NeedsMePage renders inline controls for every alert kind & Telegram request, falls back to read-only for stopped/incapable driver questions, and wires per-card Mark read without calling openDrawer."""
    alerts = [
        _alert(
            "a_ask",
            "question",
            session="w_run",
            text="Deploy now?",
            seen=False,
            resolved=False,
            data={"question_id": "q1", "source": "flotilla"},
            questions=[
                {
                    "question": "Deploy now?",
                    "options": [{"label": "Yes"}, {"label": "No"}],
                }
            ],
        ),
        _alert(
            "a_drv_live",
            "question",
            session="w_run",
            text="Allow Bash: ls?",
            seen=True,
            resolved=False,
            data={
                "driver_question_id": "dq1",
                "kind": "permission",
                "source": "driver",
            },
            questions=[
                {
                    "question": "Allow Bash: ls?",
                    "options": [{"label": "Allow once"}, {"label": "Deny"}],
                }
            ],
        ),
        _alert(
            "a_drv_stopped",
            "question",
            session="w_stop",
            text="Stopped prompt?",
            seen=True,
            resolved=False,
            data={"driver_question_id": "dq2", "kind": "question", "source": "driver"},
            questions=[{"question": "Stopped prompt?", "options": [{"label": "OptA"}]}],
        ),
        _alert(
            "a_drv_nocap",
            "question",
            session="w_nocap",
            text="No-cap prompt?",
            seen=True,
            resolved=False,
            data={"driver_question_id": "dq3", "kind": "question", "source": "driver"},
            questions=[{"question": "No-cap prompt?", "options": [{"label": "OptB"}]}],
        ),
        _alert(
            "a_secret",
            "secret_request",
            session="w_run",
            text="Need API key",
            seen=False,
            resolved=False,
            data={
                "secret_request_id": "sr1",
                "name": "API_KEY",
                "label": "Prod API Key",
                "env_var": "API_KEY",
                "state": "pending",
            },
        ),
        _alert(
            "a_start",
            "session_start",
            session="mgr",
            text="Start w2",
            seen=False,
            resolved=False,
            data={
                "request_id": "req_start",
                "name": "w2",
                "driver": "claude",
                "status": "pending_approval",
            },
        ),
        _alert(
            "a_peer",
            "peer_graph",
            session="mgr",
            text="Pair",
            seen=False,
            resolved=False,
            data={
                "request_id": "req_peer",
                "action": "add",
                "a": "mgr",
                "b": "w2",
                "status": "pending_approval",
            },
        ),
        _alert(
            "a_ctrl",
            "session_control",
            session="mgr",
            text="Control",
            seen=False,
            resolved=False,
            data={
                "request_id": "req_ctrl",
                "tool": "reload_session",
                "target_name": "w_run",
                "status": "pending_approval",
            },
        ),
        _alert(
            "a_pi",
            "provider_incident",
            session=None,
            text="Claude hold",
            seen=True,
            resolved=False,
            data={
                "incident_id": "inc1",
                "hold_generation": 2,
                "scope": "claude",
                "status": "held",
                "cause": "account_hold",
            },
        ),
        _alert(
            "a_intruder",
            "telegram_intruder",
            session=None,
            text="Knock knock",
            seen=False,
            resolved=False,
            data={"user_id": 777, "username": "mallory", "text": "hello"},
        ),
        _alert(
            "a_agent",
            "agent_alert",
            session="w_run",
            text="Backfill finished",
            seen=False,
        ),
        _alert(
            "a_run",
            "run",
            session="w_run",
            text="Job failed",
            seen=False,
            data={"run_id": "r9", "run_name": "ETL", "state": "failed"},
        ),
        _alert(
            "a_oom",
            "oom_kill",
            session="w_run",
            text="Killed python",
            seen=False,
            data={"host": "h1", "comm": "python", "pid": 12},
        ),
        _alert(
            "a_guard",
            "guardrail",
            session="w_run",
            text="Guardrail tripped",
            seen=False,
            data={"rule": "no_push", "mode": "block", "tool": "Bash"},
        ),
        _alert(
            "a_res",
            "resource",
            session=None,
            text="RAM 95%",
            seen=False,
            data={"level": "critical", "host": "h1"},
        ),
        _alert(
            "a_err", "session_error", session="w_run", text="Runner crashed", seen=False
        ),
        _alert(
            "a_usage",
            "usage",
            session="w_run",
            text="5% left",
            seen=False,
            data={"remaining": 5, "threshold": 5},
        ),
        _alert(
            "a_long",
            "long_tool",
            session="w_run",
            text="Bash running 20m",
            seen=False,
            data={"since": "2026-12-28T09:00:00Z"},
        ),
        _alert(
            "a_msg",
            "new_message",
            session="w_run",
            text="New assistant reply",
            seen=False,
        ),
    ]
    pending = [_telegram("tg1", username="alice")]
    sessions = {
        "w_run": _session("w_run", running=True, questions=True),
        "w_stop": _session("w_stop", running=False, questions=True),
        "w_nocap": _session("w_nocap", running=True, questions=False),
        "mgr": _session("mgr", running=True, questions=True),
    }

    got = _run_react(
        r"""
return (async () => {
const h = createNeedsMeHarness({
  alerts: ARGS.alerts,
  pendingTelegram: ARGS.pending,
  sessions: ARGS.sessions,
  runs: [],
});
const { NeedsMePage } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx"));
const tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));

const buttons = h.env.findAll(tree, (n) => n.tag === "button");
const buttonTexts = buttons.map((b) => h.env.textOf(b).trim());
const passwordInputs = h.env.findAll(tree, (n) => n.tag === "input" && n.props.type === "password");
const tags = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-tag")).map((n) => h.env.textOf(n));
const links = h.env.findAll(tree, (n) => n.tag === "a").map((n) => n.props.href);
const fullText = h.env.textOf(tree);

// Count Submit buttons: exactly 2 (a_ask + a_drv_live; NOT a_drv_stopped!)
const submitCount = buttonTexts.filter((t) => t === "Submit").length;
const dismissCount = buttonTexts.filter((t) => t === "Dismiss").length;
const allowCount = buttonTexts.filter((t) => t === "Allow").length;
const denyCount = buttonTexts.filter((t) => t === "Deny").length;
const markReadButtons = buttons.filter((b) => h.env.textOf(b).trim() === "Mark read");

// Click the first per-card Mark read button and verify POST /api/user-alerts/{id}/seen + refreshAlerts
markReadButtons[0].props.onClick({ stopPropagation() {} });
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
console.log(JSON.stringify({
  submitCount,
  dismissCount,
  allowCount,
  denyCount,
  hasProvide: buttonTexts.includes("Provide"),
  hasDecline: buttonTexts.includes("Decline"),
  hasDeclineReason: buttonTexts.includes("Decline with reason"),
  hasAccept: buttonTexts.includes("Accept"),
  hasReject: buttonTexts.includes("Reject"),
  hasResumeWork: buttonTexts.includes("Resume queued work"),
  hasBlock: buttonTexts.includes("Block"),
  passwordInputCount: passwordInputs.length,
  hasTelegramTag: tags.includes("TELEGRAM"),
  hasAlice: fullText.includes("@alice"),
  hasStoppedReadOnlyText: fullText.includes("Stopped prompt?") && fullText.includes("OptA"),
  hasNoCapReadOnlyText: fullText.includes("No-cap prompt?") && fullText.includes("OptB"),
  hasAllNonInteractiveTexts: [
    "Backfill finished", "Job failed", "Killed python", "Guardrail tripped",
    "RAM 95%", "Runner crashed", "5% left", "Bash running 20m", "New assistant reply",
  ].every((t) => fullText.includes(t)),
  hasSessionLink: links.includes("/sessions/w_run"),
  markReadCount: markReadButtons.length,
  openDrawerCalls: h.openDrawerCalls.length,
  seenApiCalls: h.apiCalls.filter((c) => c.method === "POST" && /^\/api\/user-alerts\/[^/]+\/seen$/.test(c.path)),
  refreshAlerts: h.refreshCalls.alerts,
}));
})();
""",
        {"alerts": alerts, "pending": pending, "sessions": sessions},
    )
    assert got["submitCount"] == 2, (
        f"Expected 2 Submit buttons (ask_user + live driver), got {got['submitCount']}"
    )
    assert got["dismissCount"] == 1
    assert got["allowCount"] == 3
    assert got["denyCount"] == 3
    assert got["hasProvide"] is True
    assert got["hasDecline"] is True
    assert got["hasDeclineReason"] is True
    assert got["passwordInputCount"] >= 1
    assert got["hasTelegramTag"] is True
    assert got["hasAlice"] is True
    assert got["hasAccept"] is True
    assert got["hasReject"] is True
    assert got["hasResumeWork"] is True
    assert got["hasBlock"] is True
    assert got["hasStoppedReadOnlyText"] is True
    assert got["hasNoCapReadOnlyText"] is True
    assert got["hasAllNonInteractiveTexts"] is True
    assert got["hasSessionLink"] is True
    # Exactly 15 unread alerts get per-card Mark read; the 4 seen alerts (a_drv_live, a_drv_stopped, a_drv_nocap, a_pi) do not
    assert got["markReadCount"] == 15
    assert got["openDrawerCalls"] == 0
    assert len(got["seenApiCalls"]) == 1
    assert got["refreshAlerts"] >= 1


# =============================================================================
# D9. Tracked runs cards and log drawer on NeedsMePage
# =============================================================================


@needs_node
def test_d9_tracked_runs_polling_cards_and_log_drawer():
    """D9: NeedsMePage polls GET /api/runs every 3s while active via useSessionResource + keepEqual, renders full run card details, and opens useRunLog drawer from run name or View log."""
    runs = [
        _run(
            "run_live",
            "running",
            name="Backfill index",
            session="w1",
            started_ts="2026-12-28T10:00:00Z",
            progress={
                "done": 40,
                "total": 100,
                "unit": "rows",
                "rate": "10 rows/s",
                "eta": "6s",
                "note": "Shard 2 of 5",
            },
            from_before_restart=True,
        ),
        _run(
            "run_paused",
            "paused",
            name="Nightly sync",
            session="w2",
            started_ts="2026-12-28T09:00:00Z",
            pause_reason="quota limit",
        ),
        _run(
            "run_failed",
            "failed",
            name="OOM worker",
            session="w1",
            started_ts="2026-12-28T08:00:00Z",
            oom_killed=True,
            outcome="exit 137",
            summary={"processed": 50},
        ),
    ]
    got = _run_react(
        r"""
return (async () => {
const h = createNeedsMeHarness({
  alerts: [],
  pendingTelegram: [],
  runs: ARGS.runs,
  fetchedRuns: ARGS.runs,
  initialSearch: "handled=1",
  pageActive: true,
});
const { NeedsMePage } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx"));
let tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));

const firstPoll = h.polledCalls[0];
const pollInterval = firstPoll?.options?.intervalMs;
const pollEnabledActive = firstPoll?.options?.enabled;

// Verify keepEqual preserves reference when fetcher receives structurally identical runs
const r1 = firstPoll ? await firstPoll.read(new AbortController().signal, null) : null;
const r2 = firstPoll ? await firstPoll.read(new AbortController().signal, r1) : null;

const tags = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-tag")).map((n) => h.env.textOf(n));
const links = h.env.findAll(tree, (n) => n.tag === "a").map((n) => n.props.href);
const progressBars = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-progress"));
const text = h.env.textOf(tree);

const ev = { stopPropagation() {}, preventDefault() {} };
// Click "View log" on the first run to open useRunLog drawer
const viewLogBtns = h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "View log");
viewLogBtns[0].props.onClick(ev);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const drawerAfterViewLog = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-drawer"))[0];
const drawerTitle1 = drawerAfterViewLog?.props?.["data-title"] ?? null;
const drawerHasSearch = !!drawerAfterViewLog && h.env.findAll(drawerAfterViewLog, (n) => n.tag === "input" && n.props["aria-label"] === "Search log").length > 0;
const drawerHasCopy = !!drawerAfterViewLog && h.env.findAll(drawerAfterViewLog, (n) => n.tag === "button" && n.props["aria-label"] === "Copy log path").length > 0;
const drawerHasStop = !!drawerAfterViewLog && h.env.findAll(drawerAfterViewLog, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Stop").length > 0;

// Click the second run's name button ("Nightly sync") and verify drawer switches to its log
const nameBtn = h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Nightly sync")[0];
nameBtn?.props?.onClick(ev);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const drawerAfterNameClick = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-drawer"))[0];
const drawerTitle2 = drawerAfterNameClick?.props?.["data-title"] ?? null;

// Verify polling stops when page becomes inactive (hidden under Freeze or popups)
h.polledCalls.length = 0;
h.setPageActive(false);
h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const pollEnabledInactive = h.polledCalls[0]?.options?.enabled;

console.log(JSON.stringify({
  pollInterval,
  pollEnabledActive,
  pollEnabledInactive,
  keepEqualPreservesRef: r1 !== null && r1 === r2,
  tags,
  links,
  progressCount: progressBars.length,
  hasRate: text.includes("10 rows/s"),
  hasEta: text.includes("6s"),
  hasNote: text.includes("Shard 2 of 5"),
  hasPauseReason: text.includes("paused: quota limit"),
  hasOutcome: text.includes("exit 137"),
  hasSummary: text.includes("processed=50"),
  viewLogCount: viewLogBtns.length,
  drawerTitle1,
  drawerHasSearch,
  drawerHasCopy,
  drawerHasStop,
  nameBtnFound: !!nameBtn,
  drawerTitle2,
}));
})();
""",
        {"runs": runs},
    )
    assert got["pollInterval"] == 3000
    assert got["pollEnabledActive"] is True
    assert got["pollEnabledInactive"] is False
    assert got["keepEqualPreservesRef"] is True
    assert "running" in got["tags"]
    assert "paused" in got["tags"]
    assert "failed" in got["tags"]
    assert "before restart" in got["tags"]
    assert "OOM-killed" in got["tags"]
    assert "/sessions/w1" in got["links"]
    assert "/sessions/w2" in got["links"]
    assert got["progressCount"] == 1
    assert got["hasRate"] is True
    assert got["hasEta"] is True
    assert got["hasNote"] is True
    assert got["hasPauseReason"] is True
    assert got["hasOutcome"] is True
    assert got["hasSummary"] is True
    assert got["viewLogCount"] == 3
    assert got["drawerTitle1"] == "Backfill index · Log"
    assert got["drawerHasSearch"] is True
    assert got["drawerHasCopy"] is True
    assert got["drawerHasStop"] is True
    assert got["nameBtnFound"] is True
    assert got["drawerTitle2"] == "Nightly sync · Log"


# =============================================================================
# D10. Page header controls, filter pills, and empty states (NeedsMePage.tsx)
# =============================================================================


@needs_node
def test_d10_header_controls_mark_all_read_show_handled_and_refresh():
    """D10: PageHeading renders <h1>Needs me</h1>, Mark all read (disabled when all seen), Show handled switch (off by default, syncs handled=1), and Refresh (refreshes alerts, telegram, runs, board)."""
    alerts = [
        _alert("a1", "agent_alert", seen=False, text="Unread agent note"),
        _alert("a2", "agent_alert", seen=True, text="Already handled note"),
    ]
    got = _run_react(
        r"""
return (async () => {
const h = createNeedsMeHarness({ alerts: ARGS.alerts, runs: [] });
const { NeedsMePage } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx"));
let tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));

const h1 = h.env.findAll(tree, (n) => n.tag === "h1")[0];
const heading = h1 ? h.env.textOf(h1).trim() : null;
const markAllBtn = h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Mark all read")[0];
const markAllDisabledInitially = Boolean(markAllBtn?.props?.disabled);
const showHandledSwitch = h.env.findAll(tree, (n) => n.props?.["aria-label"] === "Show handled")[0];
const showHandledInitial = showHandledSwitch?.props?.["aria-checked"];
const handledVisibleBefore = h.env.textOf(tree).includes("Already handled note");

const ev = { stopPropagation() {}, preventDefault() {} };
// Click Mark all read
markAllBtn.props.onClick(ev);

// Toggle Show handled ON
showHandledSwitch.props.onClick(ev);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const searchAfterOn = h.getSearch();
const handledVisibleAfter = h.env.textOf(tree).includes("Already handled note");

// Toggle Show handled OFF
const sw2 = h.env.findAll(tree, (n) => n.props?.["aria-label"] === "Show handled")[0];
sw2.props.onClick(ev);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const searchAfterOff = h.getSearch();

// Click Refresh
const refreshBtn = h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Refresh")[0];
refreshBtn.props.onClick(ev);

// Now set all alerts seen and verify Mark all read is disabled
h.setAlerts([ARGS.alerts[1]]);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const markAllDisabledWhenAllSeen = Boolean(
  h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Mark all read")[0]?.props?.disabled
);

await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
console.log(JSON.stringify({
  heading,
  markAllDisabledInitially,
  markAllDisabledWhenAllSeen,
  showHandledInitial,
  handledVisibleBefore,
  handledVisibleAfter,
  searchAfterOn,
  searchAfterOff,
  markAllApiCalls: h.apiCalls.filter((c) => c.method === "POST" && c.path === "/api/user-alerts/seen").length,
  refreshCalls: h.refreshCalls,
}));
})();
""",
        {"alerts": alerts},
    )
    assert got["heading"] == "Needs me"
    assert got["markAllDisabledInitially"] is False
    assert got["markAllDisabledWhenAllSeen"] is True
    assert got["showHandledInitial"] == "false"
    assert got["handledVisibleBefore"] is False
    assert got["handledVisibleAfter"] is True
    assert "handled=1" in got["searchAfterOn"]
    assert "handled" not in got["searchAfterOff"]
    assert got["markAllApiCalls"] == 1
    assert got["refreshCalls"]["alerts"] >= 1
    assert got["refreshCalls"]["telegram"] >= 1
    assert got["refreshCalls"]["runs"] >= 1
    assert got["refreshCalls"]["board"] >= 1


@needs_node
def test_d10_filter_pills_counts_aria_pressed_and_url_sync():
    """D10: Filter toolbar renders 5 pills with aria-pressed and non-zero counts, reads initial URL query (falling back on invalid), and syncs non-default filter to URL."""
    alerts = [
        _alert(
            "q1", "question", seen=False, resolved=False, data={"question_id": "q1"}
        ),
        _alert(
            "q2",
            "secret_request",
            seen=False,
            resolved=False,
            data={"secret_request_id": "sr1", "state": "pending"},
        ),
        _alert("al1", "session_error", seen=False),
    ]
    runs = [_run("r1", "running")]
    got = _run_react(
        r"""
// 1. Default render with items in questions(2), runs(1), alerts(1), agent_alerts(0) -> all(4)
const h = createNeedsMeHarness({ alerts: ARGS.alerts, runs: ARGS.runs });
const { NeedsMePage } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx"));
let tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const toolbar = h.env.findAll(tree, (n) => n.props?.["aria-label"] === "Filter items")[0];
const pills = toolbar ? h.env.findAll(toolbar, (n) => n.tag === "button") : [];
const pillInfo = (bs) => bs.map((b) => {
  const badge = h.env.findAll(b, (n) => h.env.hasClass(n, "ant-badge"))[0];
  return {
    text: h.env.textOf(b).trim(),
    badgeCount: badge?.props?.["data-count"] ?? null,
    pressed: String(b.props["aria-pressed"]),
  };
});
const initialPills = pillInfo(pills);
const ev = { stopPropagation() {}, preventDefault() {} };

// Click "Questions & Approvals"
pills[1].props.onClick(ev);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const searchAfterQuestions = h.getSearch();
const pillsAfterQuestions = pillInfo(h.env.findAll(h.env.findAll(tree, (n) => n.props?.["aria-label"] === "Filter items")[0], (n) => n.tag === "button"));

// Click "All" -> omits filter param
const allBtn = h.env.findAll(h.env.findAll(tree, (n) => n.props?.["aria-label"] === "Filter items")[0], (n) => n.tag === "button")[0];
allBtn.props.onClick(ev);
tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const searchAfterAll = h.getSearch();

// 2. Initial URL with filter=runs&handled=1
const h2 = createNeedsMeHarness({ alerts: ARGS.alerts, runs: ARGS.runs, initialSearch: "filter=runs&handled=1" });
const P2 = h2.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx")).NeedsMePage;
const t2 = h2.env.renderAndSettle(() => h2.env.ReactStub.createElement(P2));
const pills2 = pillInfo(h2.env.findAll(h2.env.findAll(t2, (n) => n.props?.["aria-label"] === "Filter items")[0], (n) => n.tag === "button"));
const handled2 = h2.env.findAll(t2, (n) => n.props?.["aria-label"] === "Show handled")[0]?.props?.["aria-checked"];

// 3. Invalid filter in URL falls back to "All"
const h3 = createNeedsMeHarness({ alerts: ARGS.alerts, runs: ARGS.runs, initialSearch: "filter=bogus" });
const P3 = h3.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx")).NeedsMePage;
const t3 = h3.env.renderAndSettle(() => h3.env.ReactStub.createElement(P3));
const pills3 = pillInfo(h3.env.findAll(h3.env.findAll(t3, (n) => n.props?.["aria-label"] === "Filter items")[0], (n) => n.tag === "button"));

console.log(JSON.stringify({
  initialPills,
  searchAfterQuestions,
  pillsAfterQuestions,
  searchAfterAll,
  pills2,
  handled2,
  pills3,
}));
""",
        {"alerts": alerts, "runs": runs},
    )
    assert len(got["initialPills"]) == 5
    labels_expected = [
        "All",
        "Questions & Approvals",
        "Agent alerts",
        "Tracked runs",
        "Alerts",
    ]
    for pill, lbl in zip(got["initialPills"], labels_expected):
        assert pill["text"].startswith(lbl), pill
    assert (
        "4" in got["initialPills"][0]["text"]
        or got["initialPills"][0]["badgeCount"] == "4"
    )
    assert (
        "2" in got["initialPills"][1]["text"]
        or got["initialPills"][1]["badgeCount"] == "2"
    )
    assert (
        "(0)" not in got["initialPills"][2]["text"]
        and got["initialPills"][2]["badgeCount"] is None
    )
    assert (
        "1" in got["initialPills"][3]["text"]
        or got["initialPills"][3]["badgeCount"] == "1"
    )
    assert (
        "1" in got["initialPills"][4]["text"]
        or got["initialPills"][4]["badgeCount"] == "1"
    )
    assert [p["pressed"] for p in got["initialPills"]] == [
        "true",
        "false",
        "false",
        "false",
        "false",
    ]

    assert got["searchAfterQuestions"] == "filter=questions"
    assert [p["pressed"] for p in got["pillsAfterQuestions"]] == [
        "false",
        "true",
        "false",
        "false",
        "false",
    ]
    assert got["searchAfterAll"] == ""

    assert [p["pressed"] for p in got["pills2"]] == [
        "false",
        "false",
        "false",
        "true",
        "false",
    ]
    assert got["handled2"] == "true"
    assert [p["pressed"] for p in got["pills3"]] == [
        "true",
        "false",
        "false",
        "false",
        "false",
    ]


@needs_node
def test_d10_empty_states_and_show_handled_shortcut():
    """D10: Empty filters show clear empty copy and a Show handled items button only when hidden handled items exist in that scope."""
    handled_only_alerts = [
        _alert("q_done", "question", seen=True, resolved=True, text="Old question"),
        _alert("aa_read", "agent_alert", seen=True, text="Old agent alert"),
        _alert("al_read", "session_error", seen=True, text="Old error"),
    ]
    handled_only_runs = [_run("r_done", "ended", name="Finished job")]

    got = _run_react(
        r"""
function runCase(alerts, runs, initialSearch = "") {
  const h = createNeedsMeHarness({ alerts, runs, initialSearch });
  const { NeedsMePage } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx"));
  let tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
  const emptyNodes = h.env.findAll(tree, (n) => h.env.hasClass(n, "ant-empty"));
  const fullTextBefore = h.env.textOf(tree);
  const emptyText = emptyNodes.length ? emptyNodes.map((n) => h.env.textOf(n)).join(" ") : fullTextBefore;
  const showBtn = h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Show handled items")[0];
  let revealedAfterClick = false;
  if (showBtn) {
    showBtn.props.onClick({ stopPropagation() {}, preventDefault() {} });
    tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
    const sw = h.env.findAll(tree, (n) => n.props?.["aria-label"] === "Show handled")[0];
    revealedAfterClick = sw?.props?.["aria-checked"] === "true";
  }
  return { emptyText, fullText: fullTextBefore, hasShowHandledBtn: !!showBtn, revealedAfterClick };
}

console.log(JSON.stringify({
  totallyEmptyAll: runCase([], [], ""),
  withHandledAll: runCase(ARGS.alerts, ARGS.runs, ""),
  emptyQuestionsWithHandled: runCase(ARGS.alerts, ARGS.runs, "filter=questions"),
  emptyAgentWithHandled: runCase(ARGS.alerts, ARGS.runs, "filter=agent_alerts"),
  emptyRunsWithHandled: runCase(ARGS.alerts, ARGS.runs, "filter=runs"),
  emptyAlertsWithHandled: runCase(ARGS.alerts, ARGS.runs, "filter=alerts"),
  emptyRunsNoHandled: runCase(ARGS.alerts, [], "filter=runs"),
}));
""",
        {"alerts": handled_only_alerts, "runs": handled_only_runs},
    )
    assert "Nothing needs you right now." in got["totallyEmptyAll"]["emptyText"]
    assert got["totallyEmptyAll"]["hasShowHandledBtn"] is False

    assert "Nothing needs you right now." in got["withHandledAll"]["emptyText"]
    assert got["withHandledAll"]["hasShowHandledBtn"] is True
    assert got["withHandledAll"]["revealedAfterClick"] is True

    assert re.search(
        r"no\b.*question", got["emptyQuestionsWithHandled"]["emptyText"], re.IGNORECASE
    )
    assert got["emptyQuestionsWithHandled"]["hasShowHandledBtn"] is True
    assert re.search(
        r"no\b.*agent\s+alert", got["emptyAgentWithHandled"]["emptyText"], re.IGNORECASE
    )
    assert got["emptyAgentWithHandled"]["hasShowHandledBtn"] is True
    assert re.search(
        r"no\b.*run", got["emptyRunsWithHandled"]["emptyText"], re.IGNORECASE
    )
    assert got["emptyRunsWithHandled"]["hasShowHandledBtn"] is True
    assert re.search(
        r"no\b.*alert", got["emptyAlertsWithHandled"]["emptyText"], re.IGNORECASE
    )
    assert got["emptyAlertsWithHandled"]["hasShowHandledBtn"] is True

    # Runs scope has NO handled runs even though other categories have handled alerts -> no Show handled items button
    assert got["emptyRunsNoHandled"]["hasShowHandledBtn"] is False


@needs_node
def test_d10_runs_error_non_blocking_with_retry():
    """D10: When GET /api/runs fails, the runs section shows ResourceStatus with Retry without blocking questions, agent alerts, or alerts."""
    alerts = [
        _alert(
            "q1",
            "question",
            seen=False,
            resolved=False,
            text="Need decision?",
            data={"question_id": "q1"},
            questions=[{"question": "Need decision?", "options": [{"label": "Go"}]}],
        ),
        _alert("aa1", "agent_alert", seen=False, text="Pipeline ready"),
        _alert("al1", "session_error", seen=False, text="Worker crashed"),
    ]
    got = _run_react(
        r"""
const h = createNeedsMeHarness({
  alerts: ARGS.alerts,
  runsResource: { data: null, error: "HTTP 500 Internal Server Error", updatedAt: null, loading: false, interrupted: false },
});
const { NeedsMePage } = h.env.loadModule(path.resolve(FRONTEND, "src/entities/notify/NeedsMePage.tsx"));
const tree = h.env.renderAndSettle(() => h.env.ReactStub.createElement(NeedsMePage));
const text = h.env.textOf(tree);
const errorAlerts = h.env.findAll(tree, (n) => n.props?.role === "alert");
const retryBtn = h.env.findAll(tree, (n) => n.tag === "button" && h.env.textOf(n).trim() === "Retry")[0];
retryBtn?.props?.onClick({ stopPropagation() {}, preventDefault() {} });
console.log(JSON.stringify({
  hasErrorAlert: errorAlerts.length > 0,
  errorText: errorAlerts.map((n) => h.env.textOf(n)).join(" "),
  hasRetry: !!retryBtn,
  runsRefreshCount: h.refreshCalls.runs,
  hasQuestion: text.includes("Need decision?"),
  hasAgentAlert: text.includes("Pipeline ready"),
  hasOtherAlert: text.includes("Worker crashed"),
}));
""",
        {"alerts": alerts},
    )
    assert got["hasErrorAlert"] is True
    assert "HTTP 500" in got["errorText"]
    assert got["hasRetry"] is True
    assert got["runsRefreshCount"] >= 1
    assert got["hasQuestion"] is True
    assert got["hasAgentAlert"] is True
    assert got["hasOtherAlert"] is True


# =============================================================================
# D11. Styling, responsive layout, no long dashes, and docs
# =============================================================================


def test_d11_css_uses_theme_vars_only_and_wraps_responsively():
    """D11: .flotilla-needs-me-* CSS classes exist, use Ant Design theme CSS variables only (no hardcoded hex/rgb), and support wrapping."""
    css_text = STYLES_CSS.read_text(encoding="utf-8")
    blocks = [
        (sel, decls, body)
        for sel, decls, body in css_blocks(css_text)
        if ".flotilla-needs-me-" in sel
    ]
    assert blocks, "styles.css must define .flotilla-needs-me-* classes"

    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    rgb_re = re.compile(r"\brgba?\s*\(", re.IGNORECASE)
    for sel, decls, _ in blocks:
        for prop, val in decls.items():
            assert not hex_re.search(val), (
                f"Hardcoded hex color in {sel} ({prop}: {val})"
            )
            assert not rgb_re.search(val), (
                f"Hardcoded rgb/rgba color in {sel} ({prop}: {val})"
            )
            if (
                any(tok in prop for tok in ("color", "background", "border"))
                and "var(" in val
            ):
                assert "var(--ant-" in val, (
                    f"Non-Ant CSS variable in {sel} ({prop}: {val})"
                )

    assert any(
        "var(--ant-" in val for _, decls, _ in blocks for val in decls.values()
    ), (
        ".flotilla-needs-me-* styles should use Ant Design theme CSS variables (var(--ant-...))"
    )


def _strip_ts_comments(src: str) -> str:
    """Remove // and /* */ comments outside string literals."""
    out = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                if src[i] == "\\" and i + 1 < n:
                    out.append(src[i : i + 2])
                    i += 2
                    continue
                out.append(src[i])
                if src[i] == quote:
                    i += 1
                    break
                i += 1
        elif src.startswith("//", i):
            nl = src.find("\n", i)
            i = n if nl < 0 else nl
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def test_d11_no_long_dashes_in_new_ui_and_docs_updated():
    """D11: No long dashes in NeedsMePage.tsx / needsMe.ts UI strings or added doc sections; docs/behaviour.md, docs/design.md, and frontend/docs/panel-ui.md document Needs me."""
    for path in (NEEDS_ME_TS, NEEDS_ME_PAGE_TSX):
        code = _strip_ts_comments(path.read_text(encoding="utf-8"))
        assert "\u2014" not in code and "\u2013" not in code, (
            f"Long dash found in {path.relative_to(REPO)}"
        )

    doc_paths = [
        REPO / "docs" / "behaviour.md",
        REPO / "docs" / "design.md",
        FRONTEND / "docs" / "panel-ui.md",
    ]
    combined_needs_me_lines: list[str] = []
    for doc in doc_paths:
        text = doc.read_text(encoding="utf-8")
        assert "/needs-me" in text, f"{doc.relative_to(REPO)} must document /needs-me"
        assert "Needs me" in text, f"{doc.relative_to(REPO)} must document Needs me"
        # Check every paragraph mentioning Needs me or /needs-me has no long dashes
        paragraphs = re.split(r"\n\s*\n", text)
        matching = [p for p in paragraphs if "/needs-me" in p or "Needs me" in p]
        assert matching, f"{doc.relative_to(REPO)} has no Needs me paragraph"
        for para in matching:
            assert "\u2014" not in para and "\u2013" not in para, (
                f"Long dash found in Needs me doc section of {doc.relative_to(REPO)}: {para!r}"
            )
            combined_needs_me_lines.append(para)

    joined = "\n".join(combined_needs_me_lines).lower()
    for term in ("badge", "filter", "tracked run", "mark all read", "show handled"):
        assert term in joined, f"Docs for Needs me should mention {term!r}"
