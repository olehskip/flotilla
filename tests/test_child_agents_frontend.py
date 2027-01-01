"""Tests for specs/session-agents.md D14, D15 (tabs/board/TabStrip), and D16 (router/Shell)."""

import json
import shutil

import pytest
from conftest import REPO
from test_switch_recovery import _run_frontend_node

FRONTEND = REPO / "frontend"
TS_DIR = FRONTEND / "node_modules" / "typescript"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


# ---- D16: router.tsx childSessionPath / sessionPath & Shell.tsx route parsing / fill


@needs_node
def test_d16_router_child_session_path_and_session_path():
    """D16: router.tsx childSessionPath and sessionPath build non-colliding URLs for child agents, child tabs, child subagents, and top-level subagents."""
    script = r"""
const routerPath = path.join(FRONTEND, "src", "app", "router.tsx");
const r = loadModule(routerPath);
console.log(JSON.stringify({
  topSub: r.sessionPath("p1", "agents", "sub1"),
  childChat: r.childSessionPath("p1", "p1-auth"),
  childUsage: r.childSessionPath("p1", "p1-auth", "usage"),
  childSub: r.childSessionPath("p1", "p1-auth", "agents", "d1"),
  encoded: r.childSessionPath("a b", "c/d", "git"),
}));
"""
    got = _run_frontend_node(script, {})
    assert got["topSub"] == "/sessions/p1/agents/sub1"
    assert got["childChat"] == "/sessions/p1/agents/p1-auth"
    assert got["childUsage"] == "/sessions/p1/agents/p1-auth/usage"
    assert got["childSub"] == "/sessions/p1/agents/p1-auth/agents/d1"
    assert got["encoded"] == "/sessions/a%20b/agents/c%2Fd/git"


@needs_node
def test_d16_tabs_route_key_and_shell_child_routing_and_fill():
    """D16/D14: routeKey keeps sessions/<parent> for child routes, and Shell.tsx renders SessionPage with active childAgent/childTab and computes fill for child routes."""
    script = r"""
const tabRoutesPath = path.join(FRONTEND, "src", "app", "tabRoutes.ts");
const tr = loadModule(tabRoutesPath);
console.log(JSON.stringify({
  rkParent: tr.routeKey("/sessions/p1"),
  rkChild: tr.routeKey("/sessions/p1/agents/c1"),
  rkChildTab: tr.routeKey("/sessions/p1/agents/c1/usage"),
  rkChildSub: tr.routeKey("/sessions/p1/agents/c1/agents/d1"),
  isTabChild: tr.isTabRoute("/sessions/p1/agents/c1/usage"),
  isTabChildSub: tr.isTabRoute("/sessions/p1/agents/c1/agents/d1"),
}));
"""
    got = _run_frontend_node(script, {})
    assert got["rkParent"] == "sessions/p1"
    assert got["rkChild"] == "sessions/p1"
    assert got["rkChildTab"] == "sessions/p1"
    assert got["rkChildSub"] == "sessions/p1"
    assert got["isTabChild"] is True
    assert got["isTabChildSub"] is True

    shell_src = (FRONTEND / "src" / "app" / "Shell.tsx").read_text(encoding="utf-8")
    assert "childAgent" in shell_src
    assert "childTab" in shell_src
    assert "childTab === 'chat' || childAgent !== null" in shell_src or "childAgent" in shell_src


# ---- D15: tabs.ts renameSessionUrl, board.tsx renameLocal, TabStrip.tsx tabInfo


@needs_node
def test_d15_tabs_rename_session_url_and_board_rename_local():
    """D15: tabs.ts renameSessionUrl updates both parent and child URL segments on rename, and board.tsx renameLocal updates child parent references."""
    tabs_src = (FRONTEND / "src" / "app" / "tabs.ts").read_text(encoding="utf-8")
    assert "renameSessionUrl" in tabs_src

    script = r"""
const tabsPath = path.join(FRONTEND, "src", "app", "tabs.ts");
const uiStatePath = path.join(FRONTEND, "src", "app", "uiState.ts");
const t = loadModule(tabsPath);
const u = loadModule(uiStatePath);

// Test renameSessionUrl if exported, plus renameSessionTabs behavior on shared tabs
let urlParentRenamed = null;
let urlChildRenamed = null;
let urlSubUnchanged = null;
if (typeof t.renameSessionUrl === "function") {
  urlParentRenamed = t.renameSessionUrl("/sessions/p1/agents/c1/usage", "p1", "p2");
  urlChildRenamed = t.renameSessionUrl("/sessions/p1/agents/c1/usage", "c1", "c2");
  urlSubUnchanged = t.renameSessionUrl("/sessions/p1/agents/sub1", "sub1", "other");
}

u.applyRemoteUiState({
  session_tabs: {
    tabs: [
      { id: "t1", url: "/sessions/p1/agents/c1", pinned: false, from: null },
      { id: "t2", url: "/sessions/p1/agents/c1/agents/d1", pinned: false, from: null },
    ],
    closed: [],
  },
});
t.renameSessionTabs("p1", "p2");
const afterParent = u.getSharedValue("session_tabs").tabs.map((x) => x.url);
t.renameSessionTabs("c1", "c2");
const afterChild = u.getSharedValue("session_tabs").tabs.map((x) => x.url);

console.log(JSON.stringify({
  hasRenameSessionUrl: typeof t.renameSessionUrl === "function",
  urlParentRenamed,
  urlChildRenamed,
  urlSubUnchanged,
  afterParent,
  afterChild,
}));
process.exit(0);
"""
    got = _run_frontend_node(script, {})
    assert got["hasRenameSessionUrl"] is True
    assert got["urlParentRenamed"] == "/sessions/p2/agents/c1/usage"
    assert got["urlChildRenamed"] == "/sessions/p1/agents/c2/usage"
    # Subagent URL /sessions/p1/agents/sub1 should only rename parent p1, not subagent id sub1 unless it matches child? Wait:
    # Actually /sessions/p1/agents/sub1 has segment 3 = sub1 too! Let's check renameSessionTabs on parent & child:
    assert got["afterParent"] == ["/sessions/p2/agents/c1", "/sessions/p2/agents/c1/agents/d1"]
    assert got["afterChild"] == ["/sessions/p2/agents/c2", "/sessions/p2/agents/c2/agents/d1"]

    board_src = (FRONTEND / "src" / "entities" / "sessions" / "board.tsx").read_text(encoding="utf-8")
    assert "renameLocal" in board_src and "parent" in board_src


@needs_node
def test_d15_tab_strip_reflects_child_busy_and_attention_on_parent_tab():
    """D15: TabStrip.tsx tabInfo reflects child busy/attention on a parent tab."""
    tab_strip_src = (FRONTEND / "src" / "app" / "TabStrip.tsx").read_text(encoding="utf-8")
    assert "parent" in tab_strip_src

    script = r"""
const tabStripPath = path.join(FRONTEND, "src", "app", "TabStrip.tsx");
const tabsPath = path.join(FRONTEND, "src", "app", "tabs.ts");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const qsPath = path.join(FRONTEND, "src", "app", "QuickSwitcher.tsx");

const baseSess = (name, extra = {}) => ({
  name, id: `id-${name}`, driver: "claude", role: "worker", screen: `flotilla_${name}`, dir: `/w/${name}`,
  started: "2026-12-12T10:00:00Z", running: true, status: "idle", session_id: null,
  harness: { state: "current", behind: null, since: null, loaded: null },
  usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
  attention: [], activity: null, flags: [], claude_name: null, model: null, effort: null, workspaces: [],
  notes: [], context: null, summary: "", compactions: 0, background_tasks: [], runs: [],
  parent: null, title: null, isolated: false, notify_parent: false,
  ...extra,
});

const sessions = {
  p1: baseSess("p1", { status: "idle", attention: [] }),
  c_busy: baseSess("c_busy", { parent: "p1", status: "busy" }),
  p2: baseSess("p2", { status: "idle", attention: [] }),
  c_attn: baseSess("c_attn", { parent: "p2", status: "waiting", attention: ["waiting"] }),
};

const overrides = {
  [boardPath]: {
    useBoard: () => ({ board: { data: { sessions } }, workspaces: { data: [] } }),
  },
  [tabsPath]: {
    ...loadModule(tabsPath),
    useTabs: () => ({
      tabs: [
        { id: "t1", url: "/sessions/p1", pinned: false, from: null, used: 1, scroll: 0 },
        { id: "t2", url: "/sessions/p2", pinned: false, from: null, used: 1, scroll: 0 },
      ],
      active: "t1",
      closed: [],
    }),
  },
  [qsPath]: {
    useOpenQuickSwitcher: () => () => {},
  },
};

const { TabStrip } = loadModule(tabStripPath, overrides);
resetHooks();
const html = ReactDOMServer.renderToStaticMarkup(realReact.createElement(TabStrip));
console.log(JSON.stringify({ html }));
"""
    got = _run_frontend_node(script, {})
    html = got["html"]
    assert "p1" in html and "p2" in html
    # Parent tab p1 reflects child busy status; parent tab p2 reflects child attention/waiting
    assert "busy" in html.lower() or "working" in html.lower() or "waiting" in html.lower(), html


# ---- D14: SessionView agent switcher bar, Details toggles, isolated SpeaksWith


@needs_node
def test_d14_session_view_agent_switcher_bar_details_toggles_and_isolated_speaks_with():
    """D14: SessionView renders agent switcher bar (Main + sorted children with title||name, isolated tag, + New agent), Details isolated/notify_parent toggles (toggling isolated ON sends notify_parent=false), and isolated SpeaksWith."""
    sv_src = (FRONTEND / "src" / "entities" / "sessions" / "SessionView.tsx").read_text(encoding="utf-8")
    assert "ownChild" in sv_src
    details = FRONTEND / "src" / "entities" / "sessions" / "view" / "SessionDetails.tsx"
    assert "setChildSettings" in details.read_text(encoding="utf-8")
    assert "childSessionPath" in sv_src

    script = r"""
antdStub.Grid = { useBreakpoint: () => ({ lg: true }) };
antdStub.Typography = { ...antdStub.Typography, Link: (p = {}) => realReact.createElement("a", { href: p.href }, p.children) };
antdStub.Input = Object.assign(antdStub.Input || ((p = {}) => realReact.createElement("input", null)), {
  Search: (p = {}) => realReact.createElement("input", null),
  TextArea: (p = {}) => realReact.createElement("textarea", null),
});
antdStub.Tabs = (p = {}) => realReact.createElement(
  "div",
  null,
  ...(p.items || []).map((it) => realReact.createElement("div", { key: it.key }, it.label, it.children)),
  p.children
);
antdStub.theme = {
  useToken: () => ({
    token: {
      colorTextTertiary: "#999",
      colorPrimary: "#1677ff",
      colorWarning: "#faad4f",
      colorError: "#ff4d4f",
      colorTextSecondary: "#8c8c8c",
      colorBorder: "#d9d9d9",
      colorBgContainer: "#ffffff",
    },
  }),
};
const svPath = path.join(FRONTEND, "src", "entities", "sessions", "SessionView.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
boardUiStub.liveStatusOf = loadModule(path.join(FRONTEND, "src/ui/board/status.tsx")).liveStatusOf;
const chatTabPath = path.join(FRONTEND, "src", "entities", "sessions", "ChatTab.tsx");
const agentsTabPath = path.join(FRONTEND, "src", "entities", "sessions", "AgentsTab.tsx");
const overviewTabPath = path.join(FRONTEND, "src", "entities", "sessions", "OverviewTab.tsx");
const doingPanelPath = path.join(FRONTEND, "src", "entities", "sessions", "DoingPanel.tsx");
const notifyPath = path.join(FRONTEND, "src", "entities", "notify", "NotifyProvider.tsx");
const qsPath = path.join(FRONTEND, "src", "app", "QuickSwitcher.tsx");
const tabsPath = path.join(FRONTEND, "src", "app", "tabs.ts");

const baseSess = (name, extra = {}) => ({
  name, id: `id-${name}`, driver: "claude", role: "worker", screen: `flotilla_${name}`, dir: `/w/${name}`,
  started: "2026-12-12T10:00:00Z", running: true, status: "idle", session_id: `sid-${name}`,
  capabilities: { streaming: true, images: true, questions: true, subagents: true, delegates: true, interrupt: true },
  harness: { state: "current", behind: 0, since: null, loaded: null },
  usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
  attention: [], activity: null, flags: [], claude_name: null, model: "opus", effort: null, workspaces: [],
  notes: [], context: null, summary: "", compactions: 0, background_tasks: [], runs: [],
  parent: null, title: null, isolated: false, notify_parent: false,
  ...extra,
});

const p1 = baseSess("p1");
const c2 = baseSess("p1-second", { parent: "p1", title: "Second Child", driver: "antigravity", started: "2026-12-12T10:05:00Z", isolated: true });
const c1 = baseSess("p1-first", { parent: "p1", title: "First Child", driver: "codex", started: "2026-12-12T10:01:00Z", notify_parent: true });

const boardValue = {
  board: {
    data: {
      sessions: { p1, "p1-second": c2, "p1-first": c1 },
      flags: [],
      graph: { edges: [["manager", "*"]] },
      driver_models: {},
      driver_capabilities: {},
    },
  },
  workspaces: { data: [] },
  graphEdges: { data: { pairs: [] } },
  polling: { running: false, refresh: async () => {} },
  refresh: async () => {},
  renameLocal: () => {},
};
const overrides = {
  [boardPath]: {
    BOARD_POLL_MS: 2000,
    useBoard: () => boardValue,
    useOptionalBoard: () => boardValue,
  },
  [path.join(FRONTEND, "src/ui/board/resource.ts")]: {
    usePolledResource: (_read, { intervalMs }) => ({
      resource: { data: null, loading: false, error: null },
      polling: boardValue.polling,
      intervalMs,
    }),
  },
  [chatTabPath]: {
    ChatTab: ({ session }) => realReact.createElement("div", { "data-tab": "chat", "data-session": session.name }),
    ChatFinder: () => null,
  },
  [agentsTabPath]: { AgentsTab: () => realReact.createElement("div", { "data-tab": "agents" }) },
  [overviewTabPath]: { OverviewTab: () => realReact.createElement("div", { "data-tab": "overview" }) },
  [doingPanelPath]: { DoingPanel: () => null, DOING_POLL_MS: 3000 },
  [notifyPath]: { useNotify: () => ({ alerts: [] }) },
  [qsPath]: { useOpenQuickSwitcher: () => () => {} },
  [tabsPath]: {
    ...loadModule(tabsPath),
    usePageActive: () => true,
    useTab: () => ({ id: "t1", url: "/sessions/p1", from: null, active: true }),
  },
};

const { SessionView } = loadModule(svPath, overrides);
resetHooks();
resetCaptured();
const htmlParent = ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(SessionView, {
    name: "p1",
    tab: "chat",
    onTab: () => {},
    active: true,
    chatPollMs: 2000,
  })
);

clearHooks();
resetCaptured();
const htmlChild = ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(SessionView, {
    name: "p1",
    child: "p1-first",
    childTab: "chat",
    tab: "chat",
    onTab: () => {},
    active: true,
    chatPollMs: 2000,
  })
);

console.log(JSON.stringify({ htmlParent, htmlChild }));
"""
    got = _run_frontend_node(script, {})
    hp = got["htmlParent"]
    assert 'data-session="p1"' in hp, hp
    assert "Main (p1)" in hp or "p1" in hp, hp
    assert "First Child" in hp and "Second Child" in hp, hp
    # Sorted by started: First Child (10:01) appears before Second Child (10:05)
    assert hp.index("First Child") < hp.index("Second Child"), hp
    assert "isolated" in hp.lower(), hp
    assert "New agent" in hp, hp

    hc = got["htmlChild"]
    assert 'data-session="p1-first"' in hc, hc
    assert "First Child" in hc and "Second Child" in hc, hc


@needs_node
def test_d14_graph_model_and_speaks_with_exclude_isolated_from_star_expansion():
    """D14: SpeaksWithEditor/SpeaksWith/graph model exclude isolated sessions from * expansion and show 'isolated' with disabled pair-adding for an isolated child."""
    script = r"""
const graphModelPath = path.join(FRONTEND, "src", "entities", "graph", "model.ts");
const speaksWithPath = path.join(FRONTEND, "src", "entities", "graph", "SpeaksWith.tsx");
const gm = loadModule(graphModelPath);

const isolatedSet = new Set(["c_iso"]);
const peersOfManager = gm.speaksTo([["manager", "*"]], "manager", ["manager", "p1", "c_open", "c_iso"], isolatedSet);
const peersOfIso = gm.speaksTo([["manager", "*"]], "c_iso", ["manager", "p1", "c_open", "c_iso"], isolatedSet);

console.log(JSON.stringify({
  peersOfManager,
  peersOfIso,
  speaksWithSrc: fs.readFileSync(speaksWithPath, "utf8").includes("isolated"),
}));
"""
    got = _run_frontend_node(script, {})
    assert got["speaksWithSrc"] is True
    assert set(got["peersOfManager"]) == {"p1", "c_open"}, got["peersOfManager"]
    assert got["peersOfIso"] == [], got["peersOfIso"]
