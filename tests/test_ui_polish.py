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
from support.frontend_harness import FRONTEND, SSR_IMPORTS, needs_node as needs_node, run_js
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


GIT_FILTER_TS = SRC / "entities" / "sessions" / "gitFilter.ts"
GIT_TAB_TSX = SRC / "entities" / "sessions" / "GitTab.tsx"
SESSION_SETTINGS_TS = SRC / "entities" / "sessions" / "sessionSettings.ts"
SESSION_SETTINGS_DIALOG_TSX = SRC / "entities" / "sessions" / "SessionSettingsDialog.tsx"
SESSION_ACTIONS_TSX = SRC / "entities" / "sessions" / "SessionActions.tsx"
SESSION_VIEW_TSX = SRC / "entities" / "sessions" / "SessionView.tsx"
VIEW_DIR = SESSION_VIEW_TSX.parent / "view"
SESSION_HEADER_TSX = VIEW_DIR / "SessionHeader.tsx"
SESSION_DETAILS_TSX = VIEW_DIR / "SessionDetails.tsx"
CHAT_TAB_TSX = SRC / "entities" / "sessions" / "ChatTab.tsx"
DOING_PANEL_TSX = SRC / "entities" / "sessions" / "DoingPanel.tsx"
MODEL_EFFORT_TS = SRC / "entities" / "sessions" / "modelEffort.ts"
MODEL_EFFORT_TSX = SRC / "entities" / "sessions" / "ModelEffort.tsx"
QUICK_SWITCH_TS = SRC / "app" / "quickSwitch.ts"
QUICK_SWITCHER_TSX = SRC / "app" / "QuickSwitcher.tsx"
SHELL_TSX = SRC / "app" / "Shell.tsx"
SETTINGS_PAGE_TSX = SRC / "entities" / "settings" / "SettingsPage.tsx"
USAGE_LEFT_PAGE_TSX = SRC / "entities" / "usage" / "UsageLeftPage.tsx"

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


# Shared with test_codebase_memory, test_manager_control_sessions, test_native_spawn and test_wave2_doctor.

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
# D2: Right-side Doing/Git/Notes panel & top tab bar de-duplication
# =============================================================================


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


def test_d7_quick_switcher_actions_and_handler_registration():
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


# =============================================================================
# D10: Hide non-blocked Antigravity: individual quota
# =============================================================================


def test_d10_visible_usage_limits_wiring_in_usage_page_and_shell():
    """D10: visibleUsageLimits hides non-blocked/expired agy_individual_quota while keeping active rejected/allowed_warning and all other limits; both UsageLeftPage and Shell TopBarUsage wire it."""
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


def test_d14_live_dot_wiring():
    """D14: Use compact polling dots in the session header and Doing panel."""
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
