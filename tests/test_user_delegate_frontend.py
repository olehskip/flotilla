"""Tests for specs/session-agents.md D3 & D13: legacy user-delegate UI removed and NewChildAgentDialog / model helpers."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import REPO
from test_switch_recovery import _run_frontend_node

FRONTEND = REPO / "frontend"
SESSIONS_DIR = FRONTEND / "src" / "entities" / "sessions"
MODEL = SESSIONS_DIR / "model.ts"
NEW_DELEGATE_DIALOG = SESSIONS_DIR / "NewDelegateDialog.tsx"
NEW_CHILD_DIALOG = SESSIONS_DIR / "NewChildAgentDialog.tsx"
AGENTS_TAB = SESSIONS_DIR / "AgentsTab.tsx"
SESSION_ACTIONS = SESSIONS_DIR / "SessionActions.tsx"
MOCK_TS = FRONTEND / "dev" / "mock.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def _run_model_node(body: str, args: dict):
    from test_sessions_table import NODE_PREAMBLE

    script = (
        f"const MODEL = {json.dumps(str(MODEL))};\n"
        f"const MOCK = {json.dumps(str(MOCK_TS))};\n"
        f"const ARGS = {json.dumps(args)};\n"
        + NODE_PREAMBLE
        + "\n"
        + body
    )
    env = {**os.environ, "TZ": "UTC"}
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


# ---- D3: Legacy user-delegate UI removed


@needs_node
def test_d3_legacy_user_delegate_files_and_exports_removed():
    """D3: NewDelegateDialog.tsx is deleted, legacy delegate helpers/types are removed from model.ts, and AgentsTab/SessionActions drop New Antigravity chat and DelegateNotifyToggles."""
    assert not NEW_DELEGATE_DIALOG.exists(), f"{NEW_DELEGATE_DIALOG} must be deleted"

    model_src = MODEL.read_text(encoding="utf-8")
    for removed_type in ("StartDelegateInput", "PatchDelegateInput"):
        assert removed_type not in model_src, f"{removed_type} must be removed from model.ts"

    agents_src = AGENTS_TAB.read_text(encoding="utf-8")
    assert "New Antigravity chat" not in agents_src
    assert "DelegateNotifyToggles" not in agents_src

    actions_src = SESSION_ACTIONS.read_text(encoding="utf-8")
    assert "New Antigravity chat" not in actions_src

    body = r"""
const mod = loadModule(MODEL);
const removed = [
  "startUserDelegate",
  "patchUserDelegate",
  "isDelegateEnabled",
  "delegateStartBlocker",
  "delegateModelOptions",
  "ANTIGRAVITY_MODELS",
];
console.log(JSON.stringify({
  present: removed.filter((k) => k in mod),
  hasCreateChildAgent: typeof mod.createChildAgent === "function",
  hasSetChildSettings: typeof mod.setChildSettings === "function",
}));
"""
    got = _run_model_node(body, {})
    assert got["present"] == [], f"removed exports still present in model.ts: {got['present']}"
    assert got["hasCreateChildAgent"] is True
    assert got["hasSetChildSettings"] is True


@needs_node
def test_d3_mock_removes_delegates_endpoints_and_supports_agents_and_child_settings():
    """D3: frontend/dev/mock.ts removes POST /delegates and PATCH /delegates/:id and supports POST /agents and POST /child-settings."""
    script = r"""
const mockPath = path.join(FRONTEND, "dev", "mock.ts");
const { mockApi } = loadModule(mockPath);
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
        let parsed = String(payload || "");
        try { parsed = JSON.parse(parsed); } catch {}
        resolve({ handled: true, status: this.statusCode, body: parsed });
      },
    };
    middleware(req, res, () => resolve({ handled: false }));
  });
}

const getBoard = await callMock("GET", "/api/board");
const parentName = Object.keys(getBoard.body.sessions)[0];
const postDelegates = await callMock("POST", `/api/sessions/${parentName}/delegates`, { prompt: "legacy" });
const patchDelegates = await callMock("PATCH", `/api/sessions/${parentName}/delegates/d1`, { notify_session: true });
const postAgents = await callMock("POST", `/api/sessions/${parentName}/agents`, {
  title: "Auth research",
  driver: "antigravity",
  isolated: false,
  notify_parent: true,
});
const childName = postAgents.body && postAgents.body.name;
const postSettings = childName
  ? await callMock("POST", `/api/sessions/${childName}/child-settings`, { title: "Auth v2", isolated: true, notify_parent: false })
  : null;
const boardAfter = await callMock("GET", "/api/board");

console.log(JSON.stringify({
  parentName,
  postDelegates,
  patchDelegates,
  postAgents,
  postSettings,
  childOnBoard: childName ? boardAfter.body.sessions[childName] : null,
}));
"""
    wrapped = f"(async () => {{\n{script}\n}})().catch((e) => {{ console.error(e); process.exit(1); }});"
    got = _run_frontend_node(wrapped, {})
    assert got["postDelegates"]["handled"] is False or got["postDelegates"]["status"] in (404, 405), got
    assert got["patchDelegates"]["handled"] is False or got["patchDelegates"]["status"] in (404, 405), got
    assert got["postAgents"]["handled"] is True and got["postAgents"]["status"] == 200, got
    assert got["postAgents"]["body"]["parent"] == got["parentName"], got
    assert got["postAgents"]["body"]["title"] == "Auth research", got
    assert got["postSettings"]["handled"] is True and got["postSettings"]["status"] == 200, got
    assert got["postSettings"]["body"] == {"title": "Auth v2", "isolated": True, "notify_parent": False}, got
    assert got["childOnBoard"] is not None
    assert got["childOnBoard"]["parent"] == got["parentName"]
    assert got["childOnBoard"]["title"] == "Auth v2"
    assert got["childOnBoard"]["isolated"] is True
    assert got["childOnBoard"]["notify_parent"] is False


# ---- D13: model.ts helpers and NewChildAgentDialog


@needs_node
def test_d13_model_create_child_agent_and_set_child_settings():
    """D13/D9: createChildAgent POSTs to /api/sessions/{name}/agents and setChildSettings POSTs to /api/sessions/{name}/child-settings."""
    body = r"""
const calls = [];
const mockFetch = async (url, init = {}) => {
  const request = new Request(new URL(url, "https://board.test"), init);
  calls.push({ url: String(url), method: request.method, body: await request.json() });
  return Response.json(request.url.endsWith("/agents") ? {
    name: "p1-auth", id: "id-c1", parent: "p1", title: "Auth",
    driver: "antigravity", isolated: false, notify_parent: true, message: "created",
  } : { title: null, isolated: true, notify_parent: false });
};
function loadWithFetch(abs) {
  const { outputText } = ts.transpileModule(fs.readFileSync(abs, "utf8"), {
    fileName: abs,
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  });
  const mod = { exports: {} };
  const req = (id) => {
    if (id === "openapi-fetch") return require(id);
    if (id.startsWith(".")) {
      const base = path.resolve(path.dirname(abs), id);
      for (const c of [base + ".ts", base + ".tsx"]) {
        if (fs.existsSync(c)) return loadWithFetch(c);
      }
    }
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports, module: mod, require: req, fetch: mockFetch,
    console, Date, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp, URL, URLSearchParams,
    AbortController, Request, Headers, Response, window: { location: new URL("https://board.test") }, document: fakeProxy, localStorage: fakeProxy, sessionStorage: fakeProxy,
  });
  return mod.exports;
}
(async () => {
  const mod = loadWithFetch(MODEL);
  const ac = new AbortController();
  const created = await mod.createChildAgent("p1", {
    title: "Auth", driver: "antigravity", isolated: false, notify_parent: true,
  }, ac.signal);
  const updated = await mod.setChildSettings("p1-auth", {
    title: null, isolated: true, notify_parent: false,
  }, ac.signal);
  console.log(JSON.stringify({ calls, created, updated }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    got = _run_model_node(body, {})
    assert got["calls"] == [
        {
            "url": "/api/sessions/p1/agents",
            "method": "POST",
            "body": {"title": "Auth", "driver": "antigravity", "isolated": False, "notify_parent": True},
        },
        {
            "url": "/api/sessions/p1-auth/child-settings",
            "method": "POST",
            "body": {"title": None, "isolated": True, "notify_parent": False},
        },
    ]
    assert got["created"]["name"] == "p1-auth"
    assert got["updated"] == {"title": None, "isolated": True, "notify_parent": False}


@needs_node
def test_d13_session_actions_opens_new_agent_dialog_even_when_delegate_agy_false():
    """D13: SessionActions offers 'New agent…' for any top-level session regardless of delegate_agy, and opens NewChildAgentDialog with all required fields and mutually exclusive checkboxes."""
    assert NEW_CHILD_DIALOG.exists(), f"{NEW_CHILD_DIALOG} must exist"
    script = r"""
boardUiStub.useAction = () => ({
  pending: () => false,
  error: () => null,
  clearError: () => {},
  run: async (_key, fn) => {
    const value = await fn(new AbortController().signal);
    return { status: "ok", value };
  },
});
const actionsPath = path.join(FRONTEND, "src", "entities", "sessions", "SessionActions.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const modelPath = path.join(FRONTEND, "src", "entities", "sessions", "model.ts");
const routerPath = path.join(FRONTEND, "src", "app", "router.tsx");

const createCalls = [];
const navigated = [];
const realModel = loadModule(modelPath);
mockBoardData = {
  harness_sha: "abc",
  delegate_agy: false,
  sessions: {},
  driver_models: {
    antigravity: { models: [{ id: "gemini-2.5-pro", name: "Gemini Pro" }], default: "gemini-2.5-pro" },
    claude: { models: [{ id: "claude-opus-4-6", name: "Opus 4.6" }], default: "claude-opus-4-6" },
    codex: { models: [{ id: "gpt-5.4", name: "GPT 5.4" }], default: "gpt-5.4" },
  },
  driver_capabilities: {
    antigravity: { set_effort: false },
    claude: { set_effort: true },
    codex: { set_effort: true },
  },
};

const overrides = {
  [modelPath]: {
    ...realModel,
    createChildAgent: async (parentName, payload) => {
      createCalls.push({ parentName, payload });
      return {
        name: payload.name || "p1-auth",
        id: "id-c1",
        parent: parentName,
        title: payload.title ?? null,
        driver: payload.driver || "antigravity",
        isolated: !!payload.isolated,
        notify_parent: !!payload.notify_parent,
        message: "created",
      };
    },
  },
  [boardPath]: {
    useBoard: () => ({ board: { data: mockBoardData }, renameLocal: () => {} }),
  },
  [routerPath]: {
    ...loadModule(routerPath),
    navigate: (url) => navigated.push(url),
  },
};

const dialogPath = path.join(path.dirname(actionsPath), "NewChildAgentDialog.tsx");
const { NewChildAgentDialog } = loadModule(dialogPath, overrides);
let dialogProps;
overrides[dialogPath] = { NewChildAgentDialog: props => { dialogProps = props; return null; } };
const { SessionActions } = loadModule(actionsPath, overrides);
const parentSession = {
  name: "p1", id: "id-p1", driver: "claude", role: "worker", screen: "flotilla_p1", dir: "/work/p1",
  started: "2026-12-08T10:00:00Z", running: true, status: "idle", session_id: "s1",
  delegate_agy: false, parent: null,
  capabilities: { set_effort: true, snapshots: true, interrupt: true, compact_clear: true },
  harness: { state: "current", behind: 0, since: null, loaded: null },
  usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
  attention: [], activity: null, flags: [], claude_name: null, model: "opus", effort: "medium",
  workspaces: [], notes: [], context: null, summary: "", compactions: 0,
};

function renderActions(sess = parentSession) {
  resetHooks();
  resetCaptured();
  return ReactDOMServer.renderToStaticMarkup(
    realReact.createElement(SessionActions, { session: sess, menu: true, refresh: async () => {} })
  );
}

function labelText(node) {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(labelText).join(" ");
  if (node && typeof node === "object" && node.props) return labelText(node.props.children);
  return "";
}

renderActions();
const menu = captured.menus[0];
const items = (menu && menu.items) || [];
const flatLabels = items.map((i) => (i ? labelText(i.label) : "")).filter(Boolean);
const newAgentItem = items.find((i) => i && (i.key === "new-child-agent" || labelText(i.label).includes("New agent")));
if (!newAgentItem) throw new Error("missing 'New agent…' menu item in SessionActions: " + JSON.stringify(flatLabels));

// Open NewChildAgentDialog via menu click
menu.onClick({ key: newAgentItem.key });
renderActions();
if (!dialogProps?.open) throw new Error("New agent menu did not open the child dialog");
// The SSR harness stores hook state by index, so mount the dialog on its own.
clearHooks();
const checkboxes = new Map();
const checkbox = antdStub.Checkbox;
antdStub.Checkbox = props => {
  checkboxes.set(labelText(props.children), props);
  return checkbox(props);
};
function renderDialog() {
  resetHooks();
  resetCaptured();
  checkboxes.clear();
  return ReactDOMServer.renderToStaticMarkup(realReact.createElement(NewChildAgentDialog, dialogProps));
}
const initialHtml = renderDialog();
const box = label => [...checkboxes].find(([name]) => name.includes(label))[1];
box("when it answers").onChange({ target: { checked: true } });
renderDialog();
const notified = box("when it answers").checked;
box("Isolate").onChange({ target: { checked: true } });
renderDialog();
const isolated = box("Isolate").checked;
const notifyAfterIsolation = box("when it answers").checked;


// Switch driver to claude to verify Effort appears
const driverSelect = captured.selects.find((s) => (s.options || []).some((o) => o.value === "claude"));
if (driverSelect) driverSelect.onChange("claude");
const claudeHtml = renderDialog();

// Submit modal and let async act.run microtasks settle
const modal = captured.modals.find((m) => m.open);
if (modal && typeof modal.onOk === "function") {
  await modal.onOk();
  await new Promise((r) => setTimeout(r, 0));
}

// Check child session cannot open New agent menu item
const childSession = { ...parentSession, name: "p1-c1", id: "id-c1", parent: "p1" };
clearHooks();
renderActions(childSession);
const childMenu = captured.menus[0];
const childLabels = ((childMenu && childMenu.items) || []).map((i) => (i ? labelText(i.label) : "")).filter(Boolean);

console.log(JSON.stringify({
  flatLabels, notified, isolated, notifyAfterIsolation,
  initialHtml,
  claudeHasEffort: claudeHtml.includes("Effort"),
  agyHasEffort: initialHtml.includes("Effort"),
  createCalls,
  navigated,
  childHasNewAgent: childLabels.some((l) => l.includes("New agent")),
}));
"""
    wrapped = f"(async () => {{\n{script}\n}})().catch((e) => {{ console.error(e); process.exit(1); }});"
    got = _run_frontend_node(wrapped, {})
    assert any("New agent" in lbl for lbl in got["flatLabels"]), got["flatLabels"]
    assert not any("New Antigravity chat" in lbl for lbl in got["flatLabels"]), got["flatLabels"]
    assert got["agyHasEffort"] is False, got
    assert got["claudeHasEffort"] is True, got
    assert "Isolate" in got["initialHtml"], got["initialHtml"]
    assert "Tell p1 when it answers" in got["initialHtml"], got["initialHtml"]
    assert got["notified"] and got["isolated"] and not got["notifyAfterIsolation"]
    assert len(got["createCalls"]) == 1, got["createCalls"]
    assert got["createCalls"][0]["parentName"] == "p1"
    created_name = got["createCalls"][0]["payload"].get("name") or "p1-auth"
    assert got["navigated"] == [f"/sessions/p1/agents/{created_name}"], got["navigated"]
    assert got["childHasNewAgent"] is False


def test_d13_agents_tab_offers_child_creation():
    """D13: expose the child creation dialog from the Agents tab."""
    agents_src = AGENTS_TAB.read_text(encoding="utf-8")
    assert "New agent" in agents_src
    assert "onCreatedChild" in agents_src
    assert "NewChildAgentDialog" in agents_src
