function makeSessionRow(name, extra = {}) {
  return {
    name,
    id: `id-${name}`,
    driver: "claude",
    role: "worker",
    screen: `flotilla_${name}`,
    dir: `/w/${name}`,
    started: "2026-12-15T09:00:00Z",
    running: true,
    status: "idle",
    session_id: `sid-${name}`,
    capabilities: { streaming: true, images: true, questions: true, subagents: true, delegates: true, interrupt: true },
    harness: { state: "current", behind: 0, since: null, loaded: null },
    usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
    attention: [],
    activity: null,
    flags: [],
    claude_name: null,
    model: "opus",
    effort: null,
    workspaces: [],
    notes: [],
    context: null,
    summary: `Summary for ${name}`,
    compactions: 0,
    background_tasks: [],
    runs: [],
    draft: "",
    draft_ts: null,
    parent: null,
    title: null,
    isolated: false,
    notify_parent: false,
    ...extra,
  };
}

function fireReactBubble(vnode, handlerProp, event) {
  let stopped = false;
  const ev = {
    ...event,
    preventDefault() {
      if (typeof event.preventDefault === "function") event.preventDefault();
    },
    stopPropagation() {
      stopped = true;
      if (typeof event.stopPropagation === "function") event.stopPropagation();
    },
  };
  let cur = vnode;
  while (cur && !stopped) {
    const fn = cur.props?.[handlerProp];
    if (typeof fn === "function") fn(ev);
    cur = cur._parent || null;
  }
}

const key = "flotilla.vscode-ssh-host";
const src = (file) => path.join(FRONTEND, "src", file);
const sessions = (file) => src("entities/sessions/" + file);
const tsNow = "2026-12-15T10:34:00Z";
const mrUrl = "https://git.example/team/main/-/merge_requests/42";
function activity(repo) {
  const base = { repo, ts: tsNow, branch: "topic", agent_id: null, tool_id: "t1" };
  const commit = {
    ...base,
    id: "c",
    kind: "commit",
    hash: "abc12345deadbeef",
    message: "Fix /src/main/a.ts",
    pushed: true,
  };
  return {
    commits: [commit],
    pushes: [{ ...base, id: "p", kind: "push", remote: "upstream", commits: [commit] }],
    merge_requests: [
      {
        ...base,
        id: "m",
        kind: "merge_request",
        project: "team/main",
        number: 42,
        title: "Review",
        state: "merged",
        url: mrUrl,
      },
    ],
  };
}
function page(host, repo = "/src/main") {
  const a = makeSessionRow("a", { dir: "/work/a", repo: "/src/main", branch: "flotilla/a" });
  const b = makeSessionRow("b", { dir: "/work/b", repo: null });
  const workspace = { name: "pair", notes: [], sessions: ["a", "b"] };
  const data = {
    sessions: { a, b },
    flags: [],
    graph: { edges: [] },
    driver_models: {},
    driver_capabilities: {},
  };
  const board = {
    board: { data },
    workspaces: { data: [workspace] },
    graphEdges: { data: { pairs: [] } },
    polling: { running: false, refresh: async () => {} },
    refresh: async () => {},
  };
  const navigations = [];
  const navigate = (...args) => navigations.push(args);
  const values = new Map();
  const storage = {
    getItem: (k) => values.get(k) ?? null,
    setItem: (k, v) => values.set(k, String(v)),
    removeItem: (k) => values.delete(k),
  };
  const requests = [];
  const fetch = async (...args) => {
    requests.push(args);
    return { ok: true, json: async () => ({}) };
  };
  if (host === false) {
    for (const k of Object.keys(storage))
      storage[k] = () => {
        throw Error("Storage denied");
      };
  } else if (host != null) storage.setItem(key, host);
  const env = makeReactEnv({
    localStorage: storage,
    fetch,
    moduleOverrides: {
      [sessions("board.tsx")]: { useBoard: () => board, useOptionalBoard: () => board, BOARD_POLL_MS: 2000 },
      [src("entities/notify/NotifyProvider.tsx")]: { useNotify: () => ({ alerts: [] }) },
      [src("app/QuickSwitcher.tsx")]: { useOpenQuickSwitcher: () => navigate, useQuickSwitcherOpen: () => false },
      [src("app/tabs.ts")]: {
        sessionsListUrl: () => "/sessions",
        useTabQueryUrl: () => ({ read: () => new URLSearchParams(), write: navigate }),
        useTabState: (_k, d) => [d, navigate],
        usePageActive: () => true,
        useTab: () => ({ id: "t1", from: null, url: "/sessions/a", active: true }),
      },
    },
  });
  const { ReactStub: R, antdStub: ui, boardUiStub: kit, loadModule: load } = env;
  const h = R.createElement;
  const pending = [];
  R.lazy = (loader) => {
    let Comp;
    return (props) => {
      if (!Comp) {
        pending.push(loader().then((m) => (Comp = m.default)));
        return null;
      }
      return h(Comp, props);
    };
  };
  Object.assign(env.windowObj, { fetch, location: { pathname: "/", search: "", hash: "" } });
  let notified = false;
  R.useSyncExternalStore = (subscribe, read) => {
    const current = read();
    subscribe(() => {
      if (read() !== current) notified = true;
    });
    return current;
  };
  ui.theme = { useToken: () => ({ token: {} }) };
  ui.Typography.Link = (p) => h("a", p);
  ui.Typography.Title = (p) => h("h2", p);
  ui.Input.Search = ui.Input;
  kit.useTableQuery = () => ({
    query: { ...load(sessions("sessionColumns.tsx")).TABLE_DEFAULTS, cols: 2 },
    value: load(sessions("sessionColumns.tsx")).TABLE_DEFAULTS,
    set: navigate,
  });
  ui.Tabs = (p) =>
    h(
      "section",
      {},
      p.items.map((i) => h("article", { id: i.key }, i.label, i.children)),
    );
  ui.Table = (p) =>
    h(
      "table",
      {},
      p.dataSource.map((row) =>
        h(
          "tr",
          p.onRow?.(row),
          p.columns.map((c) =>
            h("td", { id: c.key }, c.render ? c.render(row[c.dataIndex], row) : row[c.dataIndex]),
          ),
        ),
      ),
    );
  kit.TableSection = (p) => h("section", {}, p.title, p.children);
  kit.usePolling = () => ({ refresh: async () => {} });
  ui.Descriptions = (p) =>
    h(
      "dl",
      {},
      p.items?.map((i) => h("div", {}, i.label, i.children)),
      p.children,
    );
  ui.Descriptions.Item = (p) => h("div", {}, p.label, p.children);
  kit.useTableProps = () => ({});
  kit.orEmpty = (x) => x ?? "-";
  const git = activity(repo);
  function view(surface) {
    if (surface === "settings") return h(load(src("entities/settings/SettingsPage.tsx")).SettingsPage);
    if (surface === "table") {
      const defaults = load(sessions("sessionColumns.tsx")).TABLE_DEFAULTS;
      return h(load(sessions("SessionsTable.tsx")).SessionsTable, {
        rows: [a, b],
        query: { value: defaults, query: defaults, set: navigate, reset: navigate },
        title: "Sessions",
      });
    }
    if (surface === "workspace" || surface === "members")
      return h(load(src("entities/workspaces/WorkspacePage.tsx")).WorkspacePage, {
        name: "pair",
        workspace,
        tab: surface === "members" ? "sessions" : "chats",
      });
    if (surface === "groups") return h(load(src("entities/workspaces/WorkspacesPage.tsx")).WorkspacesPage);
    if (surface === "git" || surface === "narrow") {
      a.dir = "/work/main";
      kit.useResource = () => ({ data: git, loading: false, load: async () => {} });
      return h(load(sessions("GitTab.tsx")).GitTab, {
        session: a,
        name: a.name,
        narrow: surface === "narrow",
      });
    }
    if (surface === "tool" || surface === "card" || surface === "agent") {
      const { toBlocks, ChatBlockView } = load(sessions("ChatItems.tsx"));
      const item = {
        kind: "tool",
        ts: tsNow,
        id: "t1",
        tool: "Edit",
        input: "raw input",
        result: "saved /a",
        result_ts: tsNow,
        error: false,
        diff: ARGS.diff,
        git_activity: surface === "card" ? Object.values(git).flat() : [],
      };
      if (surface === "agent") {
        const agents = [
          {
            id: "id1",
            type: "Explore",
            description: "Inspect",
            state: "finished",
            status: "finished",
            sends: [],
            tokens: 0,
            cost_usd: null,
          },
        ];
        const resources = [agents, { from: 0, items: [item] }];
        kit.useResource = () => ({
          data: resources.shift(),
          load: async () => {},
          loading: false,
          error: null,
        });
        return h(load(sessions("AgentsTab.tsx")).AgentsTab, {
          session: a,
          agent: "id1",
          onAgent: navigate,
          active: true,
          chatPollMs: 3000,
          sessions: new Set(["a"]),
        });
      }
      return h(ChatBlockView, { block: toBlocks([item], 0, false)[0], sessions: new Set(), hit: 0 });
    }
    b.parent = "a";
    return h(load(sessions("SessionPage.tsx")).SessionPage, {
      name: surface === "child" ? "b" : "a",
      tab: surface === "header" ? "chat" : "overview",
      active: true,
      onTab: navigate,
      chatPollMs: 2000,
    });
  }
  const render = (surface) => env.renderTree(view(surface));
  const folderLinks = (dir) => {
    a.dir = dir;
    return hrefs(render("header"));
  };
  const links = (tree) =>
    env.findAll(
      tree,
      (n) => n.props["aria-label"] === "Open in VS Code" || n.props.href?.startsWith("vscode:"),
    );
  const hrefs = (tree) =>
    links(tree).map((n) =>
      n.tag === "a" && (n.props["aria-label"] || env.textOf(n)) === "Open in VS Code"
        ? n.props.href
        : "invalid editor action",
    );
  const click = (node) =>
    fireReactBubble(node, "onClick", {
      target: env.ensureDomEl(node),
      button: 0,
      preventDefault: () => navigations.push("preventDefault"),
    });
  return {
    ...env,
    folderLinks,
    h,
    pending,
    render,
    view,
    storage,
    navigations,
    requests,
    notified: () => notified,
    links,
    hrefs,
    click,
  };
}

function settings(host, edits) {
  const e = page(host);
  const render = () => e.renderTree(e.h("main", {}, e.view("settings"), e.view("header")));
  let tree = render();
  const input = () =>
    e.findWithAncestors(
      tree,
      (n) =>
        n.tag === "input" &&
        (n.props["aria-label"] === "VS Code SSH host" ||
          (n.props.id &&
            e.findAll(
              tree,
              (label) =>
                label.tag === "label" &&
                label.props.htmlFor === n.props.id &&
                e.textOf(label) === "VS Code SSH host",
            ).length)),
    )[0];
  if (!input()) return { missing: "VS Code SSH host" };
  const initial = input().node.props.value;
  const before = e.hrefs(tree);
  const steps = [];
  for (const value of edits) {
    input().node.props.onChange({ target: { value } });
    tree = render();
    const save = input()
      .ancestors.reverse()
      .map((parent) => e.findAll(parent, (n) => n.tag === "button" && e.textOf(n) === "Save"))
      .find((buttons) => buttons.length === 1)?.[0];
    if (!save || save.props.disabled) throw Error("No enabled Save for host");
    save.props.onClick();
    tree = render();
    const stored = host === false ? null : e.storage.getItem(key);
    steps.push({ hrefs: e.hrefs(tree), stored: stored || "", notified: e.notified() });
  }
  return { initial, before, steps, requests: JSON.stringify(e.requests), text: e.textOf(tree) };
}
