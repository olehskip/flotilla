"""Tests for specs/phone-toasts.md D1-D14: phone single toast, default messages pref & Missed routing, clearance, listeners, and docs."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from support.frontend_harness import DOM_QUERIES, FRONTEND, needs_node, run_js
from test_shared_state import NODE_HARNESS

REPO = FRONTEND.parent

PHONE_NODE_HARNESS = (
    NODE_HARNESS
    + r"""
const ALERT_TITLES = { question: "QUESTION", long_tool: "LONG TOOL", usage: "USAGE", telegram_intruder: "TELEGRAM INTRUDER", session_error: "SESSION ERROR", provider_incident: "PROVIDER INCIDENT", run: "RUN", agent_alert: "ALERT", resource: "RESOURCE", new_message: "NEW MESSAGE", guardrail: "GUARDRAIL" };

function makePhoneRuntime() {
  const hooks = [];
  let cursor = 0;
  let effects = [];
  let pollers = [];
  let resources = [];
  let storeNotifyCount = 0;

  const ReactStub = {
    Fragment: Symbol.for("react.fragment"),
    createElement(type, props, ...children) {
      const nextProps = { ...(props || {}) };
      if (children.length === 1) nextProps.children = children[0];
      else if (children.length > 1) nextProps.children = children;
      return { type, props: nextProps };
    },
    jsx(type, props) {
      return { type, props: props || {} };
    },
    createContext(defaultValue) {
      const ctx = { _value: defaultValue, Provider: null };
      ctx.Provider = ({ value, children }) => {
        ctx._value = value;
        return children;
      };
      return ctx;
    },
    useContext(ctx) { return ctx._value; },
    useRef(init) {
      const i = cursor++;
      if (!(i in hooks)) hooks[i] = { current: init };
      return hooks[i];
    },
    useState(init) {
      const i = cursor++;
      if (!(i in hooks)) hooks[i] = typeof init === "function" ? init() : init;
      const setState = (val) => {
        hooks[i] = typeof val === "function" ? val(hooks[i]) : val;
      };
      return [hooks[i], setState];
    },
    useMemo(fn, deps) {
      const i = cursor++;
      if (depsChanged(hooks[i], deps)) hooks[i] = { deps, value: fn() };
      return hooks[i].value;
    },
    useCallback(fn) { return fn; },
    useEffect(fn, deps) {
      const i = cursor++;
      const prev = hooks[i];
      if (depsChanged(prev, deps)) {
        const entry = { deps, cleanup: prev?.cleanup ?? null };
        hooks[i] = entry;
        effects.push(() => {
          if (typeof entry.cleanup === "function") {
            const old = entry.cleanup;
            entry.cleanup = null;
            old();
          }
          const next = fn();
          entry.cleanup = typeof next === "function" ? next : null;
        });
      }
    },
    useLayoutEffect(fn, deps) { return ReactStub.useEffect(fn, deps); },
    useSyncExternalStore(subscribe, getSnapshot) {
      const i = cursor++;
      const val = getSnapshot();
      if (!(i in hooks)) {
        hooks[i] = {
          unsub: subscribe(() => {
            storeNotifyCount += 1;
          }),
        };
      }
      return val;
    },
    memo(comp) { return comp; },
    lazy() { return () => null; },
    Suspense({ children }) { return children; },
  };

  function expandNode(node) {
    if (node == null || typeof node === "boolean") return null;
    if (typeof node === "string" || typeof node === "number") return { text: String(node) };
    if (Array.isArray(node)) {
      const out = [];
      for (const item of node) {
        const expanded = expandNode(item);
        if (expanded === null) continue;
        if (Array.isArray(expanded)) out.push(...expanded);
        else out.push(expanded);
      }
      return out;
    }
    if (node.type === ReactStub.Fragment) return expandNode(node.props?.children);
    if (typeof node.type === "function") return expandNode(node.type(node.props || {}));
    if (typeof node.type === "string") {
      const props = node.props || {};
      const raw = expandNode(props.children);
      const children = raw === null ? [] : Array.isArray(raw) ? raw : [raw];
      return { tag: node.type, props, children };
    }
    return null;
  }

  function renderTree(Comp, props = {}) {
    cursor = 0;
    effects = [];
    pollers = [];
    resources = [];
    const vdom = Comp(props);
    return expandNode(vdom);
  }

  async function flushEffects() {
    const list = effects.splice(0);
    for (const fn of list) fn();
    await Promise.resolve();
    await Promise.resolve();
  }

  function unmount() {
    for (const h of hooks) {
      if (typeof h?.cleanup === "function") {
        const fn = h.cleanup;
        h.cleanup = null;
        fn();
      }
      if (typeof h?.unsub === "function") {
        const unsub = h.unsub;
        h.unsub = null;
        unsub();
      }
    }
  }

  const boardUiStub = {
    usePolling(fn, intervalOrOpts, maybeOpts) {
      const opts = typeof intervalOrOpts === "object" && intervalOrOpts !== null ? intervalOrOpts : maybeOpts;
      const intervalMs = typeof intervalOrOpts === "number" ? intervalOrOpts : opts?.intervalMs;
      const res = {
        data: opts?.initial ?? null,
        loading: false,
        error: null,
        refresh: async () => fn(new AbortController().signal),
        load: async () => opts?.initial ?? null,
        settled: async () => undefined,
      };
      pollers.push({ fn, intervalMs, opts, res });
      return res;
    },
    useResource(fn, opts) {
      const ref = ReactStub.useRef(null);
      if (!ref.current) {
        const res = {
          data: opts?.initial ?? null,
          loading: false,
          error: null,
          refresh: async () => (typeof fn === "function" ? fn(new AbortController().signal) : opts?.initial ?? null),
          load: async (loader) => {
            const val = typeof loader === "function" ? await loader(new AbortController().signal) : (opts?.initial ?? null);
            res.data = val;
            return val;
          },
        };
        ref.current = res;
      }
      resources.push({ fn, opts, res: ref.current });
      return ref.current;
    },
    useAction() {
      const fn = {
        run: async () => {},
        pending: () => false,
        error: () => null,
      };
      return fn;
    },
    useConfirmAction() {
      const fn = async () => {};
      fn.pending = () => false;
      return fn;
    },
    useNow() { return Date.now(); },
    usePopupsOpen() { return false; },
    useTableQuery() { return { value: { sort: "-activity" }, set: () => {} }; },
    LiveStatus() { return null; },
    PageHeading() { return null; },
    ResourceStatus() { return null; },
    StatCard() { return null; },
    StatGroup() { return null; },
    TableScrollProvider({ children }) { return children; },
    EmptyValue({ children }) { return ReactStub.createElement("span", null, children); },
    formatTimestamp(v) { return String(v ?? ""); },
  };

"""
    + DOM_QUERIES
    + r"""

  return {
    ReactStub,
    boardUiStub,
    renderTree,
    flushEffects,
    unmount,
    hasClass,
    findAll,
    textOf,
    getPollers() { return pollers; },
    getStoreNotifyCount() { return storeNotifyCount; },
  };
}

function makeMediaControl(initialMatches = false) {
  let matches = initialMatches;
  const listeners = new Set();
  const queried = [];
  const mql = {
    media: "(max-width: 599px)",
    get matches() { return matches; },
    addEventListener(type, fn) {
      if (type === "change" && typeof fn === "function") listeners.add(fn);
    },
    removeEventListener(type, fn) {
      if (type === "change") listeners.delete(fn);
    },
  };
  return {
    queried,
    mql,
    matchMedia(query) {
      queried.push(query);
      if (query === "(max-width: 599px)") return mql;
      return { media: query, matches: false, addEventListener() {}, removeEventListener() {} };
    },
    setNarrow(next) {
      matches = Boolean(next);
      const ev = { type: "change", matches, media: mql.media };
      for (const fn of Array.from(listeners)) fn(ev);
    },
    listenerCount() { return listeners.size; },
  };
}

function makePhoneSandbox(opts = {}) {
  const intervalRecords = new Map();
  let nextIntervalId = 1;
  const setIntervalFn = (fn, ms) => {
    const id = nextIntervalId++;
    intervalRecords.set(id, { fn, ms });
    return id;
  };
  const clearIntervalFn = (id) => {
    intervalRecords.delete(id);
  };

  const rafQueue = new Map();
  let nextRafId = 1;
  let totalRafScheduled = 0;
  const rafFn = (cb) => {
    totalRafScheduled += 1;
    const id = nextRafId++;
    rafQueue.set(id, cb);
    return id;
  };
  const cafFn = (id) => {
    rafQueue.delete(id);
  };

  const observers = [];
  class FakeMutationObserver {
    constructor(cb) {
      this.cb = cb;
      this.observeCalls = [];
      this.disconnected = false;
      this.active = false;
      observers.push(this);
    }
    observe(target, options) {
      this.observeCalls.push({ target, options });
      this.active = true;
      this.disconnected = false;
    }
    disconnect() {
      this.disconnected = true;
      this.active = false;
    }
    trigger(records = []) {
      if (this.active) this.cb(records, this);
    }
  }

  const clock = opts.clock || makeClock();
  const sb = makeSandbox({
    ...opts,
    clock,
    setInterval: setIntervalFn,
    clearInterval: clearIntervalFn,
    requestAnimationFrame: rafFn,
    cancelAnimationFrame: cafFn,
    MutationObserver: FakeMutationObserver,
  });

  sb.window.setTimeout = clock.setTimeoutFn;
  sb.window.clearTimeout = clock.clearTimeoutFn;
  sb.window.requestAnimationFrame = rafFn;
  sb.window.cancelAnimationFrame = cafFn;

  const winCaptureListeners = new Map();
  const origWinAdd = sb.window.addEventListener.bind(sb.window);
  const origWinRem = sb.window.removeEventListener.bind(sb.window);
  sb.window.addEventListener = (type, fn, captureOrOpts) => {
    origWinAdd(type, fn);
    const key = `${type}:${Boolean(typeof captureOrOpts === "boolean" ? captureOrOpts : captureOrOpts?.capture)}`;
    if (!winCaptureListeners.has(key)) winCaptureListeners.set(key, new Set());
    winCaptureListeners.get(key).add(fn);
  };
  sb.window.removeEventListener = (type, fn, captureOrOpts) => {
    origWinRem(type, fn);
    const key = `${type}:${Boolean(typeof captureOrOpts === "boolean" ? captureOrOpts : captureOrOpts?.capture)}`;
    winCaptureListeners.get(key)?.delete(fn);
  };
  sb.window.setInterval = setIntervalFn;
  sb.window.clearInterval = clearIntervalFn;
  sb.window.innerHeight = opts.innerHeight ?? 844;

  const vvListeners = new Map();
  let vvOffsetTop = opts.visualTop ?? 0;
  let vvHeight = opts.visualHeight ?? (opts.innerHeight ?? 844);
  if (opts.noVisualViewport) {
    sb.window.visualViewport = undefined;
  } else {
    sb.window.visualViewport = {
      get offsetTop() { return vvOffsetTop; },
      get height() { return vvHeight; },
      addEventListener(type, fn) {
        if (!vvListeners.has(type)) vvListeners.set(type, new Set());
        vvListeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        vvListeners.get(type)?.delete(fn);
      },
    };
  }

  const docReg = new Map();
  sb.document.body = { _tag: "body" };
  sb.document.addEventListener = (type, fn, captureOrOpts) => {
    const cap = Boolean(typeof captureOrOpts === "boolean" ? captureOrOpts : captureOrOpts?.capture);
    const key = `${type}:${cap}`;
    if (!docReg.has(key)) docReg.set(key, new Set());
    docReg.get(key).add(fn);
  };
  sb.document.removeEventListener = (type, fn, captureOrOpts) => {
    const cap = Boolean(typeof captureOrOpts === "boolean" ? captureOrOpts : captureOrOpts?.capture);
    const key = `${type}:${cap}`;
    docReg.get(key)?.delete(fn);
  };
  sb.document.dispatchScrollCapture = (ev = { type: "scroll" }) => {
    for (const fn of Array.from(docReg.get("scroll:true") || [])) fn(ev);
  };

  let selectorMap = opts.selectors || { ".flotilla-chat-composer": [], ".flotilla-chat-jump": [] };
  let composerQueryCount = 0;
  sb.document.querySelectorAll = (sel) => {
    if (sel === ".flotilla-chat-composer") composerQueryCount += 1;
    const rects = selectorMap[sel] || [];
    return rects.map((r) => ({ getBoundingClientRect: () => r }));
  };

  if (opts.matchMedia) sb.window.matchMedia = opts.matchMedia;

  return {
    sb,
    setSelectors(next) { selectorMap = next; },
    setViewportMetrics({ innerHeight, visualTop, visualHeight }) {
      if (innerHeight !== undefined) sb.window.innerHeight = innerHeight;
      if (visualTop !== undefined) vvOffsetTop = visualTop;
      if (visualHeight !== undefined) vvHeight = visualHeight;
    },
    fireWindow(type) {
      sb.window.dispatchEvent({ type });
    },
    fireVisualViewport(type) {
      for (const fn of Array.from(vvListeners.get(type) || [])) fn({ type });
    },
    fireDocumentScrollCapture() {
      sb.document.dispatchScrollCapture({ type: "scroll" });
    },
    fireMutations() {
      for (const obs of observers) obs.trigger([]);
    },
    runIntervals() {
      for (const rec of Array.from(intervalRecords.values())) rec.fn();
    },
    flushRaf() {
      const entries = Array.from(rafQueue.entries());
      rafQueue.clear();
      for (const [, cb] of entries) cb(0);
      return entries.length;
    },
    rafCount() { return totalRafScheduled; },
    pendingRafCount() { return rafQueue.size; },
    composerQueryCount() { return composerQueryCount; },
    counts() {
      return {
        winResize: (winCaptureListeners.get("resize:false")?.size ?? 0) + (winCaptureListeners.get("resize:true")?.size ?? 0),
        vvResize: vvListeners.get("resize")?.size ?? 0,
        vvScroll: vvListeners.get("scroll")?.size ?? 0,
        docScrollCapture: docReg.get("scroll:true")?.size ?? 0,
        docScrollBubble: docReg.get("scroll:false")?.size ?? 0,
        activeObservers: observers.filter((o) => o.active).length,
        totalObservers: observers.length,
        intervals: Array.from(intervalRecords.values()).map((r) => r.ms),
        pendingRaf: rafQueue.size,
      };
    },
    getObservers() { return observers; },
  };
}

function makeAntdStub(R, hooks = {}) {
  return {
    Badge: ({ count, children, ...p }) => R.createElement("span", { className: "ant-badge", "data-count": String(count ?? 0), ...p }, children),
    Button: ({ children, ...p }) => R.createElement("button", p, children),
    Checkbox: Object.assign(
      ({ children, ...p }) => R.createElement("label", p, children),
      { Group: ({ value, options, ...p }) => R.createElement("div", { "data-checkbox-group": JSON.stringify(value || []), ...p }) },
    ),
    Drawer: ({ title, open, children, ...p }) => R.createElement("div", { "data-drawer": String(Boolean(open)), ...p }, title, children),
    Empty: ({ description }) => R.createElement("div", { className: "ant-empty" }, description),
    Flex: ({ children, ...p }) => R.createElement("div", p, children),
    InputNumber: (p) => R.createElement("input", p),
    Select: (p) => R.createElement("select", p),
    Switch: (p) => {
      if (hooks.switches) {
        hooks.switches.push({ checked: p.checked, ariaLabel: p["aria-label"], onChange: p.onChange });
      }
      return R.createElement("input", {
        type: "checkbox",
        role: "switch",
        "aria-label": p["aria-label"] || "",
        "data-checked": String(Boolean(p.checked)),
      });
    },
    Tabs: ({ items }) => R.createElement(
      "div",
      null,
      (items || []).map((it) => R.createElement("section", { key: it.key, "data-tab": it.key }, R.createElement("h2", null, it.label), it.children)),
    ),
    Tag: ({ children, color, ...p }) => R.createElement("span", { className: "ant-tag", "data-color": color, ...p }, children),
    Typography: { Text: ({ children, ...p }) => R.createElement("span", p, children) },
  };
}
"""
)


def _run_node(body: str, args: dict | None = None):
    return run_js(
        PHONE_NODE_HARNESS,
        "return (async () => {\n" + body + "\n})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });\n",
        args,
        FRONTEND=FRONTEND,
    )


def _toasts_setup_js() -> str:
    return r"""
function renderToastsScene({ narrow, toasts, messagesObj = {}, alertsArr = [], deployNotice = null }) {
  const rt = makePhoneRuntime();
  const R = rt.ReactStub;
  let closeAllCalls = 0;
  const closeToastCalls = [];
  const openDrawerCalls = [];
  const notifyState = {
    messages: new Map(Object.entries(messagesObj)),
    missed: [],
    clearMissed: () => {},
    alerts: alertsArr,
    telegram: { data: null, loading: false, error: null, refresh: async () => null, load: async () => null },
    refreshMessages: async () => {},
    refreshTelegram: async () => {},
    refreshAlerts: async () => {},
    toasts,
    closeToast: (id, opts) => closeToastCalls.push({ id, opts }),
    closeAllToasts: () => { closeAllCalls += 1; },
    drawer: null,
    openDrawer: (target) => openDrawerCalls.push(target),
  };

  const { sb } = makePhoneSandbox({
    moduleOverrides: {
      "__react__": R,
      "react": R,
      "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
      "antd": makeAntdStub(R),
      "@ant-design/icons": {
        CloseOutlined: () => R.createElement("span", null, "×"),
      },
      "#board-ui": rt.boardUiStub,
      [path.resolve(FRONTEND, "src/app/router.tsx")]: {
        navigate: () => {},
        openOnClick: (fn) => ({ onClick: () => fn(false) }),
        sessionPath: (s) => "/sessions/" + s,
      },
      [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: {
        NARROW: "(max-width: 599px)",
        useNarrow: () => narrow,
      },
      [path.resolve(FRONTEND, "src/entities/deploy/provider.tsx")]: {
        useDeployNotice: () => ({ notice: deployNotice, dismiss: () => {} }),
      },
      [path.resolve(FRONTEND, "src/entities/deploy/DeployNotice.tsx")]: {
        DeployNotice: () => deployNotice
          ? R.createElement("div", { className: "flotilla-toast flotilla-deploy-notice", role: "status" }, deployNotice.text)
          : null,
      },
      [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: {
        useNotify: () => notifyState,
      },
    },
  });

  const { Toasts } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
  const tree = rt.renderTree(Toasts, {});
  const root = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toasts"))[0] || null;
  const deployEls = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-deploy-notice"));
  const toastCards = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toast") && !rt.hasClass(n, "flotilla-deploy-notice"));
  const moreEls = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toast-more"));
  const closeAllBtns = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toast-close-all"));

  return {
    rt,
    tree,
    root,
    deployEls,
    toastCards,
    moreEls,
    closeAllBtns,
    getCloseAllCalls: () => closeAllCalls,
    childClasses: root ? root.children.map((c) => c.props?.className || "") : [],
  };
}
"""


# ---- D1-D4: Toasts.tsx phone single toast & merged waiting controls


@needs_node
def test_d1_narrow_single_toast_renders_collapsed_without_more_or_close_all():
    """D1: when useNarrow() is true and toasts has 1 item, Toasts renders 1 collapsed ToastCard with neither .flotilla-toast-more, 'more waiting', nor 'Close all'."""
    got = _run_node(
        _toasts_setup_js()
        + r"""
const msgs = {
  k1: { via: "flotilla", id: "k1", key: "k1", sent: "2026-12-01T10:00:00.000Z", from: "alpha", to: "beta", kind: "ask", card: null, re: null, text: "hello one", state: "open", delivery: "peer" },
};
const toasts = [{ id: "m:k1:new", type: "message", key: "k1", sticky: false }];
const noDeploy = renderToastsScene({ narrow: true, toasts, messagesObj: msgs, deployNotice: null });
const withDeploy = renderToastsScene({
  narrow: true,
  toasts,
  messagesObj: msgs,
  deployNotice: { key: "v2", text: "Board updated: 1 commit", changes: null },
});

function inspect(scene) {
  return {
    cardCount: scene.toastCards.length,
    cardClasses: scene.toastCards.map((c) => c.props.className),
    cardText: scene.toastCards.map((c) => scene.rt.textOf(c)),
    deployCount: scene.deployEls.length,
    moreCount: scene.moreEls.length,
    closeAllBtnCount: scene.closeAllBtns.length,
    fullText: scene.rt.textOf(scene.tree),
  };
}

console.log(JSON.stringify({ noDeploy: inspect(noDeploy), withDeploy: inspect(withDeploy) }));
"""
    )
    for key in ("noDeploy", "withDeploy"):
        s = got[key]
        assert s["cardCount"] == 1, s
        classes = set(s["cardClasses"][0].split())
        assert {"flotilla-toast", "flotilla-toast-collapsed"} <= classes, s
        assert s["moreCount"] == 0, s
        assert s["closeAllBtnCount"] == 0, s
        assert "more waiting" not in s["fullText"], s
        assert "Close all" not in s["fullText"], s
        assert "alpha → beta" in s["cardText"][0], s
    assert got["noDeploy"]["deployCount"] == 0
    assert got["withDeploy"]["deployCount"] == 1


@needs_node
def test_d2_narrow_multiple_toasts_merge_waiting_and_close_all_inside_single_card():
    """D2: when useNarrow() is true and toasts has N=3 items, Toasts renders 1 ToastCard (toasts[0]), no .flotilla-toast-more, and '2 more waiting' + .flotilla-toast-close-all inside the card outside .flotilla-toast-body."""
    got = _run_node(
        _toasts_setup_js()
        + r"""
const msgs = {
  k1: { via: "flotilla", id: "k1", key: "k1", sent: "2026-12-01T10:02:00.000Z", from: "first", to: "beta", kind: "ask", card: null, re: null, text: "msg one", state: "open", delivery: "peer" },
  k2: { via: "flotilla", id: "k2", key: "k2", sent: "2026-12-01T10:01:00.000Z", from: "second", to: "beta", kind: "info", card: null, re: null, text: "msg two", state: "open", delivery: "peer" },
  k3: { via: "flotilla", id: "k3", key: "k3", sent: "2026-12-01T10:00:00.000Z", from: "third", to: "beta", kind: "done", card: null, re: null, text: "msg three", state: "open", delivery: "peer" },
};
const toasts = [
  { id: "m:k1:new", type: "message", key: "k1", sticky: false },
  { id: "m:k2:new", type: "message", key: "k2", sticky: false },
  { id: "m:k3:new", type: "message", key: "k3", sticky: false },
];
const scene = renderToastsScene({ narrow: true, toasts, messagesObj: msgs });
const card = scene.toastCards[0] || null;
const bodyInCard = card ? scene.rt.findAll(card, (n) => scene.rt.hasClass(n, "flotilla-toast-body"))[0] : null;
const closeAllInCard = card ? scene.rt.findAll(card, (n) => scene.rt.hasClass(n, "flotilla-toast-close-all")) : [];
const closeAllInBody = bodyInCard ? scene.rt.findAll(bodyInCard, (n) => scene.rt.hasClass(n, "flotilla-toast-close-all")) : [];
const closeBtn = closeAllInCard[0] || scene.closeAllBtns[0] || null;
if (closeBtn && typeof closeBtn.props?.onClick === "function") closeBtn.props.onClick();

console.log(JSON.stringify({
  cardCount: scene.toastCards.length,
  moreCount: scene.moreEls.length,
  cardText: card ? scene.rt.textOf(card) : "",
  bodyText: bodyInCard ? scene.rt.textOf(bodyInCard) : "",
  closeAllInCardCount: closeAllInCard.length,
  closeAllInBodyCount: closeAllInBody.length,
  closeBtnText: closeBtn ? scene.rt.textOf(closeBtn) : "",
  closeAllCalls: scene.getCloseAllCalls(),
}));
"""
    )
    assert got["cardCount"] == 1, got
    assert got["moreCount"] == 0, got
    assert "first → beta" in got["cardText"], got
    assert "second → beta" not in got["cardText"], got
    assert "third → beta" not in got["cardText"], got
    assert "2 more waiting" in got["cardText"], got
    assert "2 more waiting" not in got["bodyText"], got
    assert got["closeAllInCardCount"] == 1, got
    assert got["closeAllInBodyCount"] == 0, got
    assert "Close all" in got["closeBtnText"], got
    assert got["closeAllCalls"] == 1, got


@needs_node
def test_d2_close_all_from_narrow_toast_clears_toasts_and_marks_shown_and_waiting_alerts_seen():
    """D2: clicking .flotilla-toast-close-all inside NotifyProvider clears all toasts and marks alert toasts among both shown and waiting as seen."""
    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const R = rt.ReactStub;
const media = makeMediaControl(true);
const seenPosts = [];
let alertIdx = 0;
let msgIdx = 0;
let notifyApi = null;

const alertPages = [
  { items: [], cursor: "a1" },
  {
    items: [
      { id: "ua-waiting", kind: "question", session: "s1", text: "Waiting question?", ts: "2026-12-01T10:01:00.000Z", seen: false, resolved: false, data: {} },
      { id: "ua-shown", kind: "session_error", session: "s1", text: "Shown error!", ts: "2026-12-01T10:03:00.000Z", seen: false, resolved: false, data: {} },
    ],
    cursor: "a2",
  },
  { items: [], cursor: "a2" },
];
const msgPages = [
  { items: [], cursor: "m1" },
  {
    items: [
      { via: "flotilla", id: "m-mid", key: "m-mid", sent: "2026-12-01T10:02:00.000Z", from: "s1", to: "s2", kind: "info", card: null, re: null, text: "mid", state: "open", delivery: "peer" },
    ],
    cursor: "m2",
  },
];

const { sb } = makePhoneSandbox({
  matchMedia: media.matchMedia,
  fetchHandler: async (rec) => {
    if (rec.url.startsWith("/api/messages")) return { ok: true, status: 200, json: async () => msgPages[Math.min(msgIdx++, msgPages.length - 1)] };
    if (rec.url.startsWith("/api/user-alerts/") && rec.url.endsWith("/seen") && rec.method === "POST") {
      seenPosts.push(rec.url);
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    if (rec.url.startsWith("/api/user-alerts")) return { ok: true, status: 200, json: async () => alertPages[Math.min(alertIdx++, alertPages.length - 1)] };
    if (rec.url === "/api/telegram") return { ok: true, status: 200, json: async () => ({ enabled: false, linked: null, pending: [], kinds: {}, muted_until: null }) };
    return { ok: true, status: 200, json: async () => ({}) };
  },
  moduleOverrides: {
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "antd": makeAntdStub(R),
    "@ant-design/icons": { CloseOutlined: () => R.createElement("span", null, "×") },
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/app/router.tsx")]: {
      navigate: () => {},
      openOnClick: (fn) => ({ onClick: () => fn(false) }),
      sessionPath: (s) => "/sessions/" + s,
    },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => true },
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({ board: { data: { sessions: { s1: { id: "id-s1", workspaces: [] }, s2: { id: "id-s2", workspaces: [] } }, workspaces: {} } }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/entities/deploy/provider.tsx")]: {
      useDeployNotice: () => ({ notice: null, dismiss: () => {} }),
    },
    [path.resolve(FRONTEND, "src/entities/deploy/DeployNotice.tsx")]: {
      DeployNotice: () => null,
    },
  },
});

const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
prefs.setPrefs({ messages: true });
const { NotifyProvider, useNotify } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/NotifyProvider.tsx"));
const { Toasts } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));

const App = () => {
  notifyApi = useNotify();
  return R.createElement(Toasts, {});
};

let tree = rt.renderTree(NotifyProvider, { children: R.createElement(App) });
await rt.flushEffects();
for (const p of rt.getPollers()) await p.fn(new AbortController().signal);

// Poll 2 brings ua-waiting (oldest), m-mid, ua-shown (newest -> toasts[0])
for (const p of rt.getPollers()) await p.fn(new AbortController().signal);
tree = rt.renderTree(NotifyProvider, { children: R.createElement(App) });
await rt.flushEffects();

const beforeToasts = notifyApi.toasts.map((t) => t.id);
const closeAllBtn = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toast-close-all"))[0] || null;
const cardText = rt.textOf(rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toast") && !rt.hasClass(n, "flotilla-deploy-notice"))[0] || null);
if (closeAllBtn && typeof closeAllBtn.props?.onClick === "function") {
  closeAllBtn.props.onClick();
}
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
tree = rt.renderTree(NotifyProvider, { children: R.createElement(App) });

console.log(JSON.stringify({
  beforeToasts,
  cardText,
  hasCloseAllBtn: Boolean(closeAllBtn),
  afterToasts: notifyApi.toasts.map((t) => t.id),
  seenPosts,
}));
"""
    )
    assert got["beforeToasts"] == ["a:ua-shown", "a:ua-waiting", "m:m-mid:new"] or set(got["beforeToasts"]) == {
        "a:ua-shown",
        "a:ua-waiting",
        "m:m-mid:new",
    }
    assert "2 more waiting" in got["cardText"], got
    assert got["hasCloseAllBtn"] is True, got
    assert got["afterToasts"] == [], got
    assert set(got["seenPosts"]) == {"/api/user-alerts/ua-shown/seen", "/api/user-alerts/ua-waiting/seen"}, got


@needs_node
def test_d3_narrow_deploy_notice_renders_first_outside_one_toast_limit():
    """D3: when useNarrow() is true and DeployNotice is active alongside N=0 or N=2 toasts, DeployNotice renders first outside the 1-toast limit."""
    got = _run_node(
        _toasts_setup_js()
        + r"""
const deploy = { key: "v2", text: "Board updated: 2 commits", changes: null };
const msgs = {
  k1: { via: "flotilla", id: "k1", key: "k1", sent: "2026-12-01T10:01:00.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "one", state: "open", delivery: "peer" },
  k2: { via: "flotilla", id: "k2", key: "k2", sent: "2026-12-01T10:00:00.000Z", from: "c", to: "d", kind: "info", card: null, re: null, text: "two", state: "open", delivery: "peer" },
};
const s0 = renderToastsScene({ narrow: true, toasts: [], messagesObj: msgs, deployNotice: deploy });
const s2 = renderToastsScene({
  narrow: true,
  toasts: [
    { id: "m:k1:new", type: "message", key: "k1", sticky: false },
    { id: "m:k2:new", type: "message", key: "k2", sticky: false },
  ],
  messagesObj: msgs,
  deployNotice: deploy,
});

console.log(JSON.stringify({
  n0: {
    childClasses: s0.childClasses,
    deployCount: s0.deployEls.length,
    cardCount: s0.toastCards.length,
    moreCount: s0.moreEls.length,
    closeAllCount: s0.closeAllBtns.length,
  },
  n2: {
    childClasses: s2.childClasses,
    deployCount: s2.deployEls.length,
    cardCount: s2.toastCards.length,
    moreCount: s2.moreEls.length,
    closeAllInCard: s2.toastCards[0] ? s2.rt.findAll(s2.toastCards[0], (n) => s2.rt.hasClass(n, "flotilla-toast-close-all")).length : 0,
    cardText: s2.toastCards[0] ? s2.rt.textOf(s2.toastCards[0]) : "",
  },
}));
"""
    )
    n0 = got["n0"]
    assert n0["deployCount"] == 1
    assert "flotilla-deploy-notice" in n0["childClasses"][0]
    assert n0["cardCount"] == 0
    assert n0["moreCount"] == 0
    assert n0["closeAllCount"] == 0

    n2 = got["n2"]
    assert n2["deployCount"] == 1
    assert "flotilla-deploy-notice" in n2["childClasses"][0]
    assert n2["cardCount"] == 1
    assert n2["moreCount"] == 0
    assert n2["closeAllInCard"] == 1
    assert "1 more waiting" in n2["cardText"]
    assert "Close all" in n2["cardText"]


@needs_node
def test_d4_desktop_renders_up_to_three_toasts_and_more_pill_without_close_all():
    """D4: when useNarrow() is false (desktop), Toasts renders up to 3 ToastCards, and for 5 toasts renders .flotilla-toast-more below with '2 more waiting' and no Close all."""
    got = _run_node(
        _toasts_setup_js()
        + r"""
const msgs = {};
const toasts5 = [];
for (let i = 1; i <= 5; i++) {
  const k = "k" + i;
  msgs[k] = { via: "flotilla", id: k, key: k, sent: "2026-12-01T10:00:00.000Z", from: "s" + i, to: "t", kind: "info", card: null, re: null, text: "msg " + i, state: "open", delivery: "peer" };
  toasts5.push({ id: "m:" + k + ":new", type: "message", key: k, sticky: false });
}
const s5 = renderToastsScene({ narrow: false, toasts: toasts5, messagesObj: msgs });
const s3 = renderToastsScene({ narrow: false, toasts: toasts5.slice(0, 3), messagesObj: msgs });

console.log(JSON.stringify({
  s5: {
    cardCount: s5.toastCards.length,
    cardClasses: s5.toastCards.map((c) => c.props.className),
    moreCount: s5.moreEls.length,
    moreText: s5.moreEls.map((m) => s5.rt.textOf(m)),
    lastChildClass: s5.childClasses[s5.childClasses.length - 1],
    closeAllCount: s5.closeAllBtns.length,
    fullText: s5.rt.textOf(s5.tree),
  },
  s3: {
    cardCount: s3.toastCards.length,
    moreCount: s3.moreEls.length,
    closeAllCount: s3.closeAllBtns.length,
    fullText: s3.rt.textOf(s3.tree),
  },
}));
"""
    )
    s5 = got["s5"]
    assert s5["cardCount"] == 3, s5
    assert all("flotilla-toast-collapsed" not in cls for cls in s5["cardClasses"]), s5
    assert s5["moreCount"] == 1, s5
    assert s5["moreText"] == ["2 more waiting"], s5
    assert "flotilla-toast-more" in s5["lastChildClass"], s5
    assert s5["closeAllCount"] == 0, s5
    assert "Close all" not in s5["fullText"], s5

    s3 = got["s3"]
    assert s3["cardCount"] == 3, s3
    assert s3["moreCount"] == 0, s3
    assert s3["closeAllCount"] == 0, s3


# ---- D5-D8: prefs.ts phone default for messages & matchMedia listener


@needs_node
def test_d5_messages_default_follows_matchmedia_when_unsaved_or_invalid():
    """D5: when flotilla.notify is null, malformed JSON, array/non-object, lacks boolean messages, or has pre-change messages:true without messagesChosen:true, useNotifyPrefs().messages is false iff matchMedia('(max-width: 599px)').matches === true."""
    got = _run_node(
        r"""
function probe({ savedRaw, matchMediaImpl }) {
  const rt = makePhoneRuntime();
  const storage = savedRaw === undefined ? {} : { "flotilla.notify": savedRaw };
  const { sb } = makePhoneSandbox({
    localStorage: storage,
    matchMedia: matchMediaImpl,
    moduleOverrides: {
      "__react__": rt.ReactStub,
      "react": rt.ReactStub,
    },
  });
  const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
  let gotPrefs = null;
  rt.renderTree(() => { gotPrefs = prefs.useNotifyPrefs(); return null; });
  return gotPrefs.messages;
}

const phoneMM = () => makeMediaControl(true).matchMedia;
const desktopMM = () => makeMediaControl(false).matchMedia;

const preChangeSaved = JSON.stringify({ on: true, messages: true, mutedUntil: 1700000000000 });

const results = {
  nullPhone: probe({ savedRaw: undefined, matchMediaImpl: phoneMM() }),
  nullDesktop: probe({ savedRaw: undefined, matchMediaImpl: desktopMM() }),
  badJsonPhone: probe({ savedRaw: "{not-json", matchMediaImpl: phoneMM() }),
  badJsonDesktop: probe({ savedRaw: "{not-json", matchMediaImpl: desktopMM() }),
  arrayPhone: probe({ savedRaw: "[]", matchMediaImpl: phoneMM() }),
  arrayDesktop: probe({ savedRaw: "[]", matchMediaImpl: desktopMM() }),
  numberPhone: probe({ savedRaw: "123", matchMediaImpl: phoneMM() }),
  numberDesktop: probe({ savedRaw: "123", matchMediaImpl: desktopMM() }),
  missingBoolPhone: probe({ savedRaw: JSON.stringify({ on: false }), matchMediaImpl: phoneMM() }),
  nonBoolPhone: probe({ savedRaw: JSON.stringify({ on: true, messages: "yes" }), matchMediaImpl: phoneMM() }),
  missingBoolDesktop: probe({ savedRaw: JSON.stringify({ on: false }), matchMediaImpl: desktopMM() }),
  preChangeTruePhone: probe({ savedRaw: preChangeSaved, matchMediaImpl: phoneMM() }),
  preChangeTrueDesktop: probe({ savedRaw: preChangeSaved, matchMediaImpl: desktopMM() }),
};

console.log(JSON.stringify(results));
"""
    )
    assert got["nullPhone"] is False, got
    assert got["badJsonPhone"] is False, got
    assert got["arrayPhone"] is False, got
    assert got["numberPhone"] is False, got
    assert got["missingBoolPhone"] is False, got
    assert got["nonBoolPhone"] is False, got
    assert got["preChangeTruePhone"] is False, got
    assert got["nullDesktop"] is True, got
    assert got["badJsonDesktop"] is True, got
    assert got["arrayDesktop"] is True, got
    assert got["numberDesktop"] is True, got
    assert got["missingBoolDesktop"] is True, got
    assert got["preChangeTrueDesktop"] is True, got


@needs_node
def test_d6_explicit_saved_messages_wins_over_viewport_default():
    """D6: saved { messages: true, messagesChosen: true } on phone and { messages: false } (with or without messagesChosen) on desktop/phone win on load."""
    got = _run_node(
        r"""
function loadSaved(matches, obj) {
  const rt = makePhoneRuntime();
  const media = makeMediaControl(matches);
  const { sb } = makePhoneSandbox({
    localStorage: { "flotilla.notify": JSON.stringify(obj) },
    matchMedia: media.matchMedia,
    moduleOverrides: { "__react__": rt.ReactStub, "react": rt.ReactStub },
  });
  const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
  let val = null;
  rt.renderTree(() => { val = prefs.useNotifyPrefs().messages; return null; });
  return val;
}
console.log(JSON.stringify({
  phoneChosenTrue: loadSaved(true, { on: true, messages: true, messagesChosen: true }),
  desktopChosenTrue: loadSaved(false, { on: true, messages: true, messagesChosen: true }),
  phonePreChangeFalse: loadSaved(true, { on: true, messages: false }),
  desktopPreChangeFalse: loadSaved(false, { on: true, messages: false }),
  phoneChosenFalse: loadSaved(true, { on: true, messages: false, messagesChosen: true }),
  desktopChosenFalse: loadSaved(false, { on: true, messages: false, messagesChosen: true }),
}));
"""
    )
    assert got["phoneChosenTrue"] is True, got
    assert got["desktopChosenTrue"] is True, got
    assert got["phonePreChangeFalse"] is False, got
    assert got["desktopPreChangeFalse"] is False, got
    assert got["phoneChosenFalse"] is False, got
    assert got["desktopChosenFalse"] is False, got


@needs_node
def test_d7_unchosen_messages_tracks_matchmedia_changes_and_unrelated_setprefs_does_not_persist_messages():
    """D7: while messages is unchosen, matchMedia change flips update useNotifyPrefs().messages and notify subscribers, and setPrefs({ on: false }) writes neither messages nor messagesChosen to localStorage."""
    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const media = makeMediaControl(false);
const { sb } = makePhoneSandbox({
  matchMedia: media.matchMedia,
  moduleOverrides: { "__react__": rt.ReactStub, "react": rt.ReactStub },
});
const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const read = () => {
  let snap = null;
  rt.renderTree(() => { snap = prefs.useNotifyPrefs(); return null; });
  return snap;
};

const initial = read();
prefs.setPrefs({ on: false });
const afterOnFalse = read();
const storedAfterOnFalse = JSON.parse(sb.localStorage.getItem("flotilla.notify") || "{}");

const countBeforeFlip = rt.getStoreNotifyCount();
media.setNarrow(true);
const countAfterToPhone = rt.getStoreNotifyCount();
const afterToPhone = read();

media.setNarrow(false);
const countAfterToDesktop = rt.getStoreNotifyCount();
const afterToDesktop = read();

prefs.setPrefs({ mutedUntil: 99999 });
const storedAfterMute = JSON.parse(sb.localStorage.getItem("flotilla.notify") || "{}");
media.setNarrow(true);
const afterMuteFlip = read();

// Also starting from pre-change { on: true, messages: true, mutedUntil: 1700000000000 } without messagesChosen
const rtMig = makePhoneRuntime();
const mediaMig = makeMediaControl(false);
const { sb: sbMig } = makePhoneSandbox({
  localStorage: { "flotilla.notify": JSON.stringify({ on: true, messages: true, mutedUntil: 1700000000000 }) },
  matchMedia: mediaMig.matchMedia,
  moduleOverrides: { "__react__": rtMig.ReactStub, "react": rtMig.ReactStub },
});
const prefsMig = sbMig.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
prefsMig.setPrefs({ on: false });
const storedMigAfterOnFalse = JSON.parse(sbMig.localStorage.getItem("flotilla.notify") || "{}");
mediaMig.setNarrow(true);
let migAfterPhone = null;
rtMig.renderTree(() => { migAfterPhone = prefsMig.useNotifyPrefs().messages; return null; });

console.log(JSON.stringify({
  queried: media.queried,
  initialMessages: initial.messages,
  afterOnFalse: { on: afterOnFalse.on, messages: afterOnFalse.messages },
  hasMessagesKeyAfterOnFalse: Object.prototype.hasOwnProperty.call(storedAfterOnFalse, "messages"),
  hasMessagesChosenAfterOnFalse: Object.prototype.hasOwnProperty.call(storedAfterOnFalse, "messagesChosen"),
  storedOnAfterOnFalse: storedAfterOnFalse.on,
  notifiedToPhone: countAfterToPhone - countBeforeFlip,
  afterToPhone: { on: afterToPhone.on, messages: afterToPhone.messages },
  notifiedToDesktop: countAfterToDesktop - countAfterToPhone,
  afterToDesktop: { on: afterToDesktop.on, messages: afterToDesktop.messages },
  hasMessagesKeyAfterMute: Object.prototype.hasOwnProperty.call(storedAfterMute, "messages"),
  hasMessagesChosenAfterMute: Object.prototype.hasOwnProperty.call(storedAfterMute, "messagesChosen"),
  afterMuteFlipMessages: afterMuteFlip.messages,
  migHasMessages: Object.prototype.hasOwnProperty.call(storedMigAfterOnFalse, "messages"),
  migHasMessagesChosen: Object.prototype.hasOwnProperty.call(storedMigAfterOnFalse, "messagesChosen"),
  migAfterPhone,
}));
"""
    )
    assert "(max-width: 599px)" in got["queried"], got
    assert got["initialMessages"] is True, got
    assert got["afterOnFalse"] == {"on": False, "messages": True}, got
    assert got["hasMessagesKeyAfterOnFalse"] is False, got
    assert got["hasMessagesChosenAfterOnFalse"] is False, got
    assert got["storedOnAfterOnFalse"] is False, got
    assert got["notifiedToPhone"] >= 1, got
    assert got["afterToPhone"] == {"on": False, "messages": False}, got
    assert got["notifiedToDesktop"] >= 1, got
    assert got["afterToDesktop"] == {"on": False, "messages": True}, got
    assert got["hasMessagesKeyAfterMute"] is False, got
    assert got["hasMessagesChosenAfterMute"] is False, got
    assert got["afterMuteFlipMessages"] is False, got
    assert got["migHasMessages"] is False, got
    assert got["migHasMessagesChosen"] is False, got
    assert got["migAfterPhone"] is False, got


@needs_node
def test_d8_explicit_setprefs_and_bell_switch_persist_and_lock_against_matchmedia():
    """D8: setPrefs({ messages: false/true }) and Bell Settings switch persist messages and messagesChosen: true to localStorage and lock against later matchMedia 'change' events."""
    got = _run_node(
        r"""
// 1. Direct setPrefs({ messages: false }) on desktop writes messages + messagesChosen: true and locks against phone resize
const rt1 = makePhoneRuntime();
const m1 = makeMediaControl(false);
const { sb: sb1 } = makePhoneSandbox({
  matchMedia: m1.matchMedia,
  moduleOverrides: { "__react__": rt1.ReactStub, "react": rt1.ReactStub },
});
const p1 = sb1.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const read1 = () => { let v = null; rt1.renderTree(() => { v = p1.useNotifyPrefs().messages; return null; }); return v; };
read1();
p1.setPrefs({ messages: false });
const stored1 = JSON.parse(sb1.localStorage.getItem("flotilla.notify") || "{}");
m1.setNarrow(true);
const afterPhone1 = read1();
m1.setNarrow(false);
const afterDesk1 = read1();

// 2. Direct setPrefs({ messages: true }) on phone writes messages: true + messagesChosen: true and locks
const rt1b = makePhoneRuntime();
const m1b = makeMediaControl(true);
const { sb: sb1b } = makePhoneSandbox({
  matchMedia: m1b.matchMedia,
  moduleOverrides: { "__react__": rt1b.ReactStub, "react": rt1b.ReactStub },
});
const p1b = sb1b.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
p1b.setPrefs({ messages: true });
const stored1b = JSON.parse(sb1b.localStorage.getItem("flotilla.notify") || "{}");
m1b.setNarrow(false);
let afterDesk1b = null;
rt1b.renderTree(() => { afterDesk1b = p1b.useNotifyPrefs().messages; return null; });
m1b.setNarrow(true);
let afterPhone1b = null;
rt1b.renderTree(() => { afterPhone1b = p1b.useNotifyPrefs().messages; return null; });

// 3. Bell Settings switch on phone (default false) toggled to true persists both and locks
const rt2 = makePhoneRuntime();
const R = rt2.ReactStub;
const m2 = makeMediaControl(true);
const switches = [];
const { sb: sb2 } = makePhoneSandbox({
  matchMedia: m2.matchMedia,
  moduleOverrides: {
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "antd": makeAntdStub(R, { switches }),
    "@ant-design/icons": { BellOutlined: () => R.createElement("span", null, "bell") },
    "#board-ui": rt2.boardUiStub,
    [path.resolve(FRONTEND, "src/app/router.tsx")]: { openOnClick: () => () => {} },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => m2.mql.matches },
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({ board: { data: { sessions: {}, workspaces: {} } }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: {
      useNotify: () => ({
        alerts: [],
        missed: [],
        telegram: { data: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null } },
        refreshTelegram: async () => {},
        refreshAlerts: async () => {},
        clearMissed: () => {},
        openDrawer: () => {},
      }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyDrawer.tsx")]: { inlineAlert: alert => alert.text },
    [path.resolve(FRONTEND, "src/entities/notify/Toasts.tsx")]: {
      ALERT_TITLES,
      alertTitle: (alert) => ALERT_TITLES[alert.kind],
      alertColor: () => "warning",
      kindColor: () => "processing",
      useOpenAlert: () => () => {},
    },
  },
});
const p2 = sb2.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const { Bell } = sb2.loadModule(path.join(FRONTEND, "src/entities/notify/Bell.tsx"));
rt2.renderTree(Bell, {});
const msgSwitchBefore = switches.find((s) => s.ariaLabel === "Messages between sessions");
msgSwitchBefore.onChange(true);
const stored2 = JSON.parse(sb2.localStorage.getItem("flotilla.notify") || "{}");

m2.setNarrow(false);
let afterDesk2 = null;
rt2.renderTree(() => { afterDesk2 = p2.useNotifyPrefs().messages; return null; });
m2.setNarrow(true);
let afterPhone2 = null;
rt2.renderTree(() => { afterPhone2 = p2.useNotifyPrefs().messages; return null; });

console.log(JSON.stringify({
  stored1,
  afterPhone1,
  afterDesk1,
  stored1b,
  afterDesk1b,
  afterPhone1b,
  switchCheckedBefore: msgSwitchBefore.checked,
  stored2,
  afterDesk2,
  afterPhone2,
}));
"""
    )
    assert got["stored1"].get("messages") is False, got
    assert got["stored1"].get("messagesChosen") is True, got
    assert got["afterPhone1"] is False, got
    assert got["afterDesk1"] is False, got
    assert got["stored1b"].get("messages") is True, got
    assert got["stored1b"].get("messagesChosen") is True, got
    assert got["afterDesk1b"] is True, got
    assert got["afterPhone1b"] is True, got
    assert got["switchCheckedBefore"] is False, got
    assert got["stored2"].get("messages") is True, got
    assert got["stored2"].get("messagesChosen") is True, got
    assert got["afterDesk2"] is True, got
    assert got["afterPhone2"] is True, got


# ---- D9: NotifyProvider + Bell missed routing when prefs.messages is false


@pytest.fixture(scope="module")
def notification_polls():
    """Render the Bell across message and Telegram request changes."""
    return _run_node(
        r"""
const rt = makePhoneRuntime();
const R = rt.ReactStub;
const media = makeMediaControl(true); // phone -> prefs.messages defaults to false

const msgPages = [
  // Poll 1 (first === true): baseline m0 + m_ov_trans (both open)
  {
    items: [
      { via: "flotilla", id: "m0", key: "m0", sent: "2026-12-01T09:59:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "baseline", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ov_trans", key: "m_ov_trans", sent: "2026-12-01T09:59:30.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "will be overdue", state: "open", delivery: "peer" },
    ],
    cursor: "c1",
  },
  // Poll 2 (toastsLive === true, prefs.messages === false):
  //   ordinary: m1 (ask), m2 (info), m3 (tell) -> missed
  //   user: u1 -> ignored
  //   seen: m0, m_ov_trans unchanged -> ignored
  //   urgent: m_ref (kind: 'refuse'), m_new_ov (state: 'overdue') -> toast, NOT missed
  {
    items: [
      { via: "flotilla", id: "m0", key: "m0", sent: "2026-12-01T09:59:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "baseline", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ov_trans", key: "m_ov_trans", sent: "2026-12-01T09:59:30.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "will be overdue", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m1", key: "m1", sent: "2026-12-01T10:00:00.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "first new", state: "open", delivery: "peer" },
      { via: "user", id: "u1", key: "u1", sent: "2026-12-01T10:00:30.000Z", from: "user", to: "a", kind: null, card: null, re: null, text: "user send" },
      { via: "flotilla", id: "m2", key: "m2", sent: "2026-12-01T10:01:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "second new", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m3", key: "m3", sent: "2026-12-01T10:01:10.000Z", from: "a", to: "b", kind: "tell", card: null, re: null, text: "third new", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ref", key: "m_ref", sent: "2026-12-01T10:01:20.000Z", from: "a", to: "b", kind: "refuse", card: null, re: null, text: "refused", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_new_ov", key: "m_new_ov", sent: "2026-12-01T10:01:30.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "already overdue", state: "overdue", stuck_reason: "receiver idle", delivery: "peer" },
    ],
    cursor: "c2",
  },
  // Poll 3 (toastsLive === true, prefs.messages === false):
  //   m_ov_trans transitions open -> overdue (becameOverdue) -> toasts m:m_ov_trans:overdue, NOT missed
  {
    items: [
      { via: "flotilla", id: "m0", key: "m0", sent: "2026-12-01T09:59:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "baseline", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ov_trans", key: "m_ov_trans", sent: "2026-12-01T09:59:30.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "will be overdue", state: "overdue", stuck_reason: "receiver idle", delivery: "peer" },
    ],
    cursor: "c3",
  },
  // Poll 4 (with prefs.kinds=['ask'], prefs.workspace='ws1'): m_ok matches; m_bad_kind & m_bad_ws & m_ref_bad_ws excluded
  {
    items: [
      { via: "flotilla", id: "m_bad_kind", key: "m_bad_kind", sent: "2026-12-01T10:02:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "wrong kind", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_bad_ws", key: "m_bad_ws", sent: "2026-12-01T10:02:10.000Z", from: "c", to: "d", kind: "ask", card: null, re: null, text: "wrong ws", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ref_bad_ws", key: "m_ref_bad_ws", sent: "2026-12-01T10:02:15.000Z", from: "c", to: "d", kind: "refuse", card: null, re: null, text: "wrong ws refuse", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_ok", key: "m_ok", sent: "2026-12-01T10:02:20.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "matches filter", state: "open", delivery: "peer" },
    ],
    cursor: "c4",
  },
  // Poll 5 (prefs.on === false -> !toastsLive): ordinary + urgent messages (refuse, state==='overdue', becameOverdue) ALL go to missed, NO toasts
  {
    items: [
      { via: "flotilla", id: "m0", key: "m0", sent: "2026-12-01T09:59:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "baseline", state: "overdue", stuck_reason: "receiver idle", delivery: "peer" },
      { via: "flotilla", id: "m_off_ord", key: "m_off_ord", sent: "2026-12-01T10:03:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "off ordinary", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_off_ref", key: "m_off_ref", sent: "2026-12-01T10:03:10.000Z", from: "a", to: "b", kind: "refuse", card: null, re: null, text: "off refuse", state: "open", delivery: "peer" },
      { via: "flotilla", id: "m_off_ov", key: "m_off_ov", sent: "2026-12-01T10:03:20.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "off overdue", state: "overdue", stuck_reason: "receiver idle", delivery: "peer" },
    ],
    cursor: "c5",
  },
  // Poll 6 (prefs.on === true, mutedUntil in future -> !toastsLive): urgent refuse goes to missed, NO toast
  {
    items: [
      { via: "flotilla", id: "m_muted_ref", key: "m_muted_ref", sent: "2026-12-01T10:04:00.000Z", from: "a", to: "b", kind: "refuse", card: null, re: null, text: "muted refuse", state: "open", delivery: "peer" },
    ],
    cursor: "c6",
  },
];

const alertPages = [
  { items: [], cursor: "a1" },
  {
    items: [
      { id: "ua1", kind: "question", session: "a", text: "Need input?", ts: "2026-12-01T10:01:00.000Z", seen: false, resolved: false, data: {} },
    ],
    cursor: "a2",
  },
  { items: [], cursor: "a2" },
  { items: [], cursor: "a2" },
  { items: [], cursor: "a2" },
  { items: [], cursor: "a2" },
];

const emptyTelegram = { enabled: true, linked: null, pending: [], kinds: { messages: true }, muted_until: null };
const group = -1001234567890;
const alice = { chat_id: group, user_id: 42, request_id: "first", username: "alice", name: "Alice", first_name: "Alice" };
const bob = { chat_id: group, user_id: 43, request_id: "replacement", username: null, name: "Bob", first_name: "Bob" };
const telegramPages = [
  emptyTelegram,
  { ...emptyTelegram, pending: [alice] },
  null,
  { ...emptyTelegram, pending: [bob] },
  { ...emptyTelegram, linked: { chat_id: group, user_id: 43, username: null, name: "Bob" } },
];
const decisions = [];

let msgIdx = 0;
let alertIdx = 0;
let tgIdx = 0;
let notifyApi = null;

const { sb } = makePhoneSandbox({
  matchMedia: media.matchMedia,
  fetchHandler: async (rec) => {
    if (rec.url.startsWith("/api/messages")) return { ok: true, status: 200, json: async () => msgPages[Math.min(msgIdx++, msgPages.length - 1)] };
    if (rec.url.startsWith("/api/user-alerts")) return { ok: true, status: 200, json: async () => alertPages[Math.min(alertIdx++, alertPages.length - 1)] };
    if (rec.url.startsWith("/api/telegram/")) decisions.push([rec.url, rec.body]);
    if (rec.url === "/api/telegram") return { ok: true, status: 200, json: async () => telegramPages[Math.min(tgIdx++, telegramPages.length - 1)] };
    return { ok: true, status: 200, json: async () => ({}) };
  },
  moduleOverrides: {
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "antd": makeAntdStub(R),
    "@ant-design/icons": { BellOutlined: () => R.createElement("span", null, "bell") },
    "#board-ui": {
      ...rt.boardUiStub,
      useConfirmAction: () => ({
        pending: () => false,
        run: async opts => { await opts.action(new AbortController().signal); return true; },
      }),
      useAction: () => ({
        pending: () => false, error: () => null,
        run: async (_key, fn) => ({ status: "ok", value: await fn(new AbortController().signal) }),
      }),
    },
    [path.resolve(FRONTEND, "src/app/router.tsx")]: { openOnClick: () => () => {} },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => true },
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({
        board: { data: { sessions: { a: { id: "sa", workspaces: ["ws1"] }, b: { id: "sb", workspaces: [] }, c: { id: "sc", workspaces: [] }, d: { id: "sd", workspaces: [] } }, workspaces: {} } },
        workspaces: { data: [{ id: "ws1", name: "WS1", sessions: ["a"] }] },
      }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyDrawer.tsx")]: { inlineAlert: alert => alert.text },
    [path.resolve(FRONTEND, "src/entities/notify/Toasts.tsx")]: {
      ALERT_TITLES,
      alertTitle: (alert) => ALERT_TITLES[alert.kind],
      alertColor: () => "error",
      kindColor: () => "processing",
      useOpenAlert: () => () => {},
      Toasts: () => null,
    },
  },
});

const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
const { NotifyProvider, useNotify } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/NotifyProvider.tsx"));
const { Bell } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Bell.tsx"));

const View = () => {
  notifyApi = useNotify();
  return R.createElement(Bell, {});
};

const renderAndPoll = async () => {
  rt.renderTree(NotifyProvider, { children: R.createElement(View) });
  await rt.flushEffects();
  for (const p of rt.getPollers()) await p.fn(new AbortController().signal);
  return rt.renderTree(NotifyProvider, { children: R.createElement(View) });
};

// Poll 1 (baseline) + check empty Missed tab copy
const tree1 = await renderAndPoll();
const emptyMissedTab1 = rt.findAll(tree1, (n) => n.tag === "section" && n.props["data-tab"] === "missed")[0];
const afterPoll1 = {
  missed: [...notifyApi.missed],
  toasts: notifyApi.toasts.map((t) => t.id),
  emptyMissedTabText: rt.textOf(emptyMissedTab1),
};

// Poll 2 (m1, m2, m3, u1, m0, m_ref, m_new_ov + ua1 + Alice’s Telegram request)
const tree2 = await renderAndPoll();
const badge2 = rt.findAll(tree2, (n) => rt.hasClass(n, "ant-badge"))[0];
const bellBtn2 = rt.findAll(tree2, (n) => n.tag === "button" && String(n.props["aria-label"] || "").startsWith("Notifications"))[0];
const missedTab2 = rt.findAll(tree2, (n) => n.tag === "section" && n.props["data-tab"] === "missed")[0];
const afterPoll2 = {
  missed: [...notifyApi.missed],
  toasts: notifyApi.toasts.map((t) => t.id),
  badgeCount: badge2 ? badge2.props["data-count"] : null,
  bellClass: bellBtn2?.props?.className ?? null,
  bellAria: bellBtn2?.props?.["aria-label"] ?? null,
  missedTabText: rt.textOf(missedTab2),
};

// A failed refresh must leave Alice visible until the next successful poll.
let telegramError;
try {
  await rt.getPollers().find(p => p.intervalMs === 5000).res.refresh();
} catch (error) {
  telegramError = error.message;
}
const pendingAfterError = notifyApi.telegram.data.pending.map(request => request.request_id);

// Poll 3 (m_ov_trans becomes overdue -> creates m:m_ov_trans:overdue toast, does NOT enter missed)
const tree3 = await renderAndPoll();
const afterPoll3 = { missed: [...notifyApi.missed], toasts: notifyApi.toasts.map((t) => t.id) };

const buttons = rt.findAll(tree3, n => n.tag === "button" && /^(Accept|Approve|Reject)$/i.test(rt.textOf(n).trim()));
const buttonRequests = {};
for (const button of buttons) {
  const offset = decisions.length;
  await button.props.onClick();
  await new Promise(resolve => setImmediate(resolve));
  const action = /^Reject$/i.test(rt.textOf(button).trim()) ? "reject" : "approve";
  buttonRequests[action] = decisions.slice(offset);
}

// Poll 4 (with kinds + workspace filters)
prefs.setPrefs({ kinds: ["ask"], workspace: "ws1" });
await renderAndPoll();
const afterPoll4 = { missed: [...notifyApi.missed], toasts: notifyApi.toasts.map((t) => t.id) };

// Poll 5 (prefs.on = false -> !toastsLive): ordinary + urgent messages all enter missed, no new toasts, Bell quiet
prefs.setPrefs({ on: false, kinds: ["ask", "info", "tell", "refuse"], workspace: null });
const treeQuiet = await renderAndPoll();
const bellQuiet = rt.findAll(treeQuiet, (n) => n.tag === "button" && String(n.props["aria-label"] || "").startsWith("Notifications"))[0];
const afterPoll5 = {
  missed: [...notifyApi.missed],
  toasts: notifyApi.toasts.map((t) => t.id),
  quietClass: bellQuiet?.props?.className ?? null,
};

// Poll 6 (prefs.on = true, mutedUntil in future -> !toastsLive): urgent refuse enters missed, no new toast, Bell quiet
prefs.setPrefs({ on: true, mutedUntil: Date.now() + 600_000 });
const treeMuted = await renderAndPoll();
const bellMuted = rt.findAll(treeMuted, (n) => n.tag === "button" && String(n.props["aria-label"] || "").startsWith("Notifications"))[0];
const afterPoll6 = {
  missed: [...notifyApi.missed],
  toasts: notifyApi.toasts.map((t) => t.id),
  mutedClass: bellMuted?.props?.className ?? null,
};

console.log(JSON.stringify({
  pendingView: rt.textOf(tree3),
  telegramError,
  pendingAfterError,
  linkedView: rt.textOf(treeMuted),
  buttonRequests,
  defaultMessages: prefs.useNotifyPrefs().messages,
  afterPoll1,
  afterPoll2,
  afterPoll3,
  afterPoll4,
  afterPoll5,
  afterPoll6,
}));
"""
    )


@needs_node
def test_d9_messages_off_routes_matching_peer_messages_to_missed_and_keeps_bell_unquiet(notification_polls):
    """D9: when prefs.messages is false (phone default) and toastsLive is true, ordinary matching peer messages enter missed newest-first while urgent messages (refuse, state==='overdue', becameOverdue) still toast unless !toastsLive; Bell shows Missed empty copy mentioning 'Messages between sessions' and keeps quiet tied to !toastsLive."""
    got = notification_polls
    assert got["defaultMessages"] is False, got
    assert got["afterPoll1"]["missed"] == [] and got["afterPoll1"]["toasts"] == [], got["afterPoll1"]
    assert "Messages between sessions" in got["afterPoll1"]["emptyMissedTabText"], got["afterPoll1"]

    p2 = got["afterPoll2"]
    assert p2["missed"] == ["m3", "m2", "m1"], p2
    assert "a:ua1" in p2["toasts"] and sum(t.startswith("t:") for t in p2["toasts"]) == 1, p2
    assert "m:m_ref:new" in p2["toasts"], p2
    assert any(tid in ("m:m_new_ov:overdue", "m:m_new_ov:new") for tid in p2["toasts"]), p2
    assert not any(tid.startswith(("m:m0", "m:m1", "m:m2", "m:m3", "m:u1")) for tid in p2["toasts"]), p2
    # badge count = 1 unseen alert + 3 missed + 1 telegram = 5
    assert p2["badgeCount"] == "5", p2
    assert p2["bellClass"] is None, p2
    assert "toasts off" not in (p2["bellAria"] or ""), p2
    assert "Missed (3)" in p2["missedTabText"], p2
    assert "first new" in p2["missedTabText"] and "second new" in p2["missedTabText"] and "third new" in p2["missedTabText"], p2

    p3 = got["afterPoll3"]
    assert p3["missed"] == ["m3", "m2", "m1"], p3
    assert "m:m_ov_trans:overdue" in p3["toasts"], p3

    p4 = got["afterPoll4"]
    assert p4["missed"] == ["m_ok", "m3", "m2", "m1"], p4
    assert "m_bad_kind" not in p4["missed"] and "m_bad_ws" not in p4["missed"] and "m_ref_bad_ws" not in p4["missed"], p4
    assert not any(tid.startswith(("m:m_bad_kind", "m:m_bad_ws", "m:m_ref_bad_ws", "m:m_ok")) for tid in p4["toasts"]), p4

    p5 = got["afterPoll5"]
    assert set(p5["missed"][:4]) == {"m0", "m_off_ord", "m_off_ref", "m_off_ov"}, p5
    assert len(p5["missed"]) == 8, p5
    assert not any(tid.startswith(("m:m0", "m:m_off_")) for tid in p5["toasts"]), p5
    assert p5["quietClass"] == "flotilla-bell-quiet", p5

    p6 = got["afterPoll6"]
    assert p6["missed"][0] == "m_muted_ref" and len(p6["missed"]) == 9, p6
    assert not any(tid.startswith("m:m_muted_ref") for tid in p6["toasts"]), p6
    assert p6["mutedClass"] == "flotilla-bell-quiet", p6


@needs_node
def test_null_telegram_response_preserves_pending_requests(notification_polls):
    """Keep the last successful Telegram settings when a refresh returns JSON null."""
    assert notification_polls["telegramError"] == "Empty Telegram settings response"
    assert notification_polls["pendingAfterError"] == ["first"]


@needs_node
def test_replacement_telegram_request(notification_polls):
    """D23: Show Bob and send his request identity for both buttons."""
    got = notification_polls
    assert "Bob" in got["pendingView"] and "alice" not in got["pendingView"].lower(), got
    identity = {"chat_id": -1001234567890, "request_id": "replacement"}
    assert got["buttonRequests"] == {
        "approve": [["/api/telegram/approve", identity]],
        "reject": [["/api/telegram/reject", identity]],
    }


@needs_node
def test_linked_telegram_name_without_username(notification_polls):
    """D23: Display the saved name when the linked account has no username."""
    assert "Bob" in notification_polls["linkedView"], notification_polls["linkedView"]


@needs_node
def test_d9_leaving_overdue_dismisses_existing_overdue_toast_and_missed_capped_at_200():
    """D9: leaving state==='overdue' while prefs.messages is false still dismisses existing m:<key>:overdue toast, and missed is capped at 200 newest-first."""
    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const R = rt.ReactStub;

const bulkItems = [];
for (let i = 0; i < 210; i++) {
  bulkItems.push({
    via: "flotilla",
    id: "k" + i,
    key: "k" + i,
    sent: "2026-12-01T10:00:00.000Z",
    from: "a",
    to: "b",
    kind: "info",
    card: null,
    re: null,
    text: "msg " + i,
    state: "open",
    delivery: "peer",
  });
}

const msgPages = [
  // Poll 1: baseline includes m-ov open
  {
    items: [
      { via: "flotilla", id: "m-ov", key: "m-ov", sent: "2026-12-01T09:50:00.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "ov", state: "open", delivery: "peer" },
    ],
    cursor: "c1",
  },
  // Poll 2 (messages=true): m-ov becomes overdue -> creates m:m-ov:overdue toast
  {
    items: [
      { via: "flotilla", id: "m-ov", key: "m-ov", sent: "2026-12-01T09:50:00.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "ov", state: "overdue", delivery: "peer" },
    ],
    cursor: "c2",
  },
  // Poll 3 (messages=false): m-ov leaves overdue (answered) -> dismisses m:m-ov:overdue toast, and 210 new items enter missed capped at 200
  {
    items: [
      { via: "flotilla", id: "m-ov", key: "m-ov", sent: "2026-12-01T09:50:00.000Z", from: "a", to: "b", kind: "ask", card: null, re: null, text: "ov", state: "answered", delivery: "peer" },
      ...bulkItems,
    ],
    cursor: "c3",
  },
];

let msgIdx = 0;
let notifyApi = null;
const { sb } = makePhoneSandbox({
  fetchHandler: async (rec) => {
    if (rec.url.startsWith("/api/messages")) return { ok: true, status: 200, json: async () => msgPages[Math.min(msgIdx++, msgPages.length - 1)] };
    if (rec.url.startsWith("/api/user-alerts")) return { ok: true, status: 200, json: async () => ({ items: [], cursor: "a1" }) };
    if (rec.url === "/api/telegram") return { ok: true, status: 200, json: async () => ({ enabled: false, linked: null, pending: [], kinds: {}, muted_until: null }) };
    return { ok: true, status: 200, json: async () => ({}) };
  },
  moduleOverrides: {
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/entities/sessions/board.tsx")]: {
      useBoard: () => ({ board: { data: { sessions: { a: { workspaces: [] }, b: { workspaces: [] } }, workspaces: {} } }, workspaces: { data: [] } }),
    },
    [path.resolve(FRONTEND, "src/entities/notify/Toasts.tsx")]: { Toasts: () => null },
  },
});

const prefs = sb.loadModule(path.join(FRONTEND, "src/entities/notify/prefs.ts"));
prefs.setPrefs({ messages: true });
const { NotifyProvider, useNotify } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/NotifyProvider.tsx"));
const Consumer = () => { notifyApi = useNotify(); return null; };

const step = async () => {
  rt.renderTree(NotifyProvider, { children: R.createElement(Consumer) });
  await rt.flushEffects();
  for (const p of rt.getPollers()) await p.fn(new AbortController().signal);
  rt.renderTree(NotifyProvider, { children: R.createElement(Consumer) });
};

await step(); // baseline
await step(); // m-ov becomes overdue -> toast m:m-ov:overdue
const toastsBeforeLeave = notifyApi.toasts.map((t) => t.id);

prefs.setPrefs({ messages: false });
await step(); // m-ov answered + 210 bulk messages
console.log(JSON.stringify({
  toastsBeforeLeave,
  toastsAfterLeave: notifyApi.toasts.map((t) => t.id),
  missedLen: notifyApi.missed.length,
  missedFirst: notifyApi.missed[0],
  missedLast: notifyApi.missed[notifyApi.missed.length - 1],
  hasMovInMissed: notifyApi.missed.includes("m-ov"),
}));
"""
    )
    assert got["toastsBeforeLeave"] == ["m:m-ov:overdue"], got
    assert got["toastsAfterLeave"] == [], got
    assert got["missedLen"] == 200, got
    assert got["missedFirst"] == "k209", got
    assert got["missedLast"] == "k10", got
    assert got["hasMovInMissed"] is False, got


# ---- D10-D12: computeToastClearance unit tests & Hypothesis property test


@needs_node
def test_d10_compute_toast_clearance_empty_hidden_offscreen_and_dock_band():
    """D10: computeToastClearance returns null for empty, hidden/zero-size, offscreen-below, or above-dock-band rects, and exact clearance at dock-band boundaries."""
    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const { sb } = makePhoneSandbox({
  moduleOverrides: {
    "__react__": rt.ReactStub,
    "react": rt.ReactStub,
    "react/jsx-runtime": { jsx: rt.ReactStub.jsx, jsxs: rt.ReactStub.jsx, Fragment: rt.ReactStub.Fragment },
    "antd": makeAntdStub(rt.ReactStub),
    "@ant-design/icons": { CloseOutlined: () => null },
    "#board-ui": rt.boardUiStub,
  },
});
const { computeToastClearance } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
const vp = { layoutHeight: 844 };

console.log(JSON.stringify({
  empty: computeToastClearance([], [], vp),
  zeroWidth: computeToastClearance([{ top: 760, bottom: 836, width: 0, height: 76 }], [], vp),
  zeroHeight: computeToastClearance([], [{ top: 792, bottom: 824, width: 110, height: 0 }], vp),
  negativeSize: computeToastClearance([{ top: 760, bottom: 836, width: -1, height: 76 }], [], vp),
  offscreenBelowComposer: computeToastClearance([{ top: 844, bottom: 920, width: 390, height: 76 }], [], vp),
  offscreenBelowKeyboard: computeToastClearance(
    [{ top: 450, bottom: 526, width: 390, height: 76 }],
    [],
    { layoutHeight: 844, visualTop: 0, visualHeight: 450 },
  ),
  upperGridPane: computeToastClearance([{ top: 100, bottom: 400, width: 390, height: 300 }], [], vp),
  composerJustAboveDockBand: computeToastClearance([{ top: 720, bottom: 795, width: 390, height: 75 }], [], vp),
  composerAtDockBandEdge: computeToastClearance([{ top: 720, bottom: 796, width: 390, height: 76 }], [], vp),
  jumpJustAboveDockBand: computeToastClearance([], [{ top: 760, bottom: 795, width: 110, height: 35 }], vp),
  jumpAtDockBandEdge: computeToastClearance([], [{ top: 760, bottom: 796, width: 110, height: 36 }], vp),
  scrolledVisualViewport: computeToastClearance(
    [{ top: 430, bottom: 496, width: 390, height: 66 }],
    [],
    { layoutHeight: 844, visualTop: 100, visualHeight: 400 },
  ),
}));
"""
    )
    assert got["empty"] is None
    assert got["zeroWidth"] is None
    assert got["zeroHeight"] is None
    assert got["negativeSize"] is None
    assert got["offscreenBelowComposer"] is None
    assert got["offscreenBelowKeyboard"] is None
    assert got["upperGridPane"] is None
    assert got["composerJustAboveDockBand"] is None
    assert got["composerAtDockBandEdge"] == 124
    assert got["jumpJustAboveDockBand"] is None
    assert got["jumpAtDockBandEdge"] == 84
    assert got["scrolledVisualViewport"] == 414


@needs_node
def test_d11_concrete_clearance_cases_and_toasts_bottom_style():
    """D11: all concrete clearance scenarios match exact values and .flotilla-toasts sets style={{ bottom: clearance + 8 }} (or undefined when null)."""
    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const R = rt.ReactStub;
const psb = makePhoneSandbox({
  moduleOverrides: {
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "antd": makeAntdStub(R),
    "@ant-design/icons": { CloseOutlined: () => R.createElement("span", null, "×") },
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/app/router.tsx")]: { navigate: () => {}, openOnClick: () => ({}), sessionPath: (s) => s },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => true },
    [path.resolve(FRONTEND, "src/entities/deploy/provider.tsx")]: { useDeployNotice: () => ({ notice: null, dismiss: () => {} }) },
    [path.resolve(FRONTEND, "src/entities/deploy/DeployNotice.tsx")]: { DeployNotice: () => null },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: {
      useNotify: () => ({
        messages: new Map([["k1", { via: "flotilla", id: "k1", key: "k1", sent: "2026-12-01T10:00:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "hi", state: "open", delivery: "peer" }]]),
        alerts: [],
        telegram: { data: null },
        toasts: [{ id: "m:k1:new", type: "message", key: "k1", sticky: false }],
        closeToast: () => {},
        closeAllToasts: () => {},
        openDrawer: () => {},
      }),
    },
  },
});

const { computeToastClearance, Toasts } = psb.sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));

const composerNormal = { top: 760, bottom: 836, width: 390, height: 76 };
const composerTall = { top: 600, bottom: 836, width: 390, height: 236 };
const composerHidden = { top: 0, bottom: 0, width: 0, height: 0 };
const jumpNormal = { top: 708, bottom: 740, width: 110, height: 32 };
const jumpTall = { top: 548, bottom: 580, width: 110, height: 32 };
const jumpDocked = { top: 792, bottom: 824, width: 110, height: 32 };
const composerKb = { top: 380, bottom: 446, width: 390, height: 66 };
const jumpKb = { top: 328, bottom: 360, width: 110, height: 32 };

const pure = {
  normal: computeToastClearance([composerNormal], [], { layoutHeight: 844 }),
  withJump: computeToastClearance([composerNormal], [jumpNormal], { layoutHeight: 844 }),
  tallWithJump: computeToastClearance([composerTall], [jumpTall], { layoutHeight: 844 }),
  hiddenComposerDockedJump: computeToastClearance([composerHidden], [jumpDocked], { layoutHeight: 844 }),
  hiddenComposerNoJump: computeToastClearance([composerHidden], [], { layoutHeight: 844 }),
  kbNoJump: computeToastClearance([composerKb], [], { layoutHeight: 844, visualTop: 0, visualHeight: 450 }),
  kbWithJump: computeToastClearance([composerKb], [jumpKb], { layoutHeight: 844, visualTop: 0, visualHeight: 450 }),
};

async function measureStyle({ composers, jumps, innerHeight, visualTop, visualHeight }) {
  psb.setViewportMetrics({ innerHeight, visualTop, visualHeight });
  psb.setSelectors({ ".flotilla-chat-composer": composers, ".flotilla-chat-jump": jumps });
  rt.renderTree(Toasts, {});
  await rt.flushEffects();
  psb.fireMutations();
  psb.flushRaf();
  const tree = rt.renderTree(Toasts, {});
  const root = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toasts"))[0];
  return root.props.style === undefined ? null : root.props.style;
}

const styles = {
  normal: await measureStyle({ composers: [composerNormal], jumps: [], innerHeight: 844, visualTop: 0, visualHeight: 844 }),
  withJump: await measureStyle({ composers: [composerNormal], jumps: [jumpNormal], innerHeight: 844, visualTop: 0, visualHeight: 844 }),
  tallWithJump: await measureStyle({ composers: [composerTall], jumps: [jumpTall], innerHeight: 844, visualTop: 0, visualHeight: 844 }),
  hiddenComposerDockedJump: await measureStyle({ composers: [composerHidden], jumps: [jumpDocked], innerHeight: 844, visualTop: 0, visualHeight: 844 }),
  hiddenComposerNoJump: await measureStyle({ composers: [composerHidden], jumps: [], innerHeight: 844, visualTop: 0, visualHeight: 844 }),
  kbNoJump: await measureStyle({ composers: [composerKb], jumps: [], innerHeight: 844, visualTop: 0, visualHeight: 450 }),
  kbWithJump: await measureStyle({ composers: [composerKb], jumps: [jumpKb], innerHeight: 844, visualTop: 0, visualHeight: 450 }),
};

console.log(JSON.stringify({ pure, styles }));
"""
    )
    assert got["pure"] == {
        "normal": 84,
        "withJump": 136,
        "tallWithJump": 296,
        "hiddenComposerDockedJump": 52,
        "hiddenComposerNoJump": None,
        "kbNoJump": 464,
        "kbWithJump": 516,
    }, got
    assert got["styles"] == {
        "normal": {"bottom": 92},
        "withJump": {"bottom": 144},
        "tallWithJump": {"bottom": 304},
        "hiddenComposerDockedJump": {"bottom": 60},
        "hiddenComposerNoJump": None,
        "kbNoJump": {"bottom": 472},
        "kbWithJump": {"bottom": 524},
    }, got


_RECT_ST = st.builds(
    lambda top, width, height: {
        "top": top,
        "bottom": top + max(0, height),
        "width": width,
        "height": height,
    },
    top=st.integers(min_value=-50, max_value=2500),
    width=st.integers(min_value=-20, max_value=500),
    height=st.integers(min_value=-20, max_value=400),
)

_HIDDEN_OR_OFFSCREEN_ST = st.one_of(
    st.builds(
        lambda top, height: {"top": top, "bottom": top + max(0, height), "width": 0, "height": height},
        top=st.integers(min_value=0, max_value=2000),
        height=st.integers(min_value=1, max_value=200),
    ),
    st.builds(
        lambda top, width: {"top": top, "bottom": top, "width": width, "height": 0},
        top=st.integers(min_value=0, max_value=2000),
        width=st.integers(min_value=1, max_value=400),
    ),
    st.builds(
        lambda offset, width, height: {"top": 5000 + offset, "bottom": 5000 + offset + height, "width": width, "height": height},
        offset=st.integers(min_value=0, max_value=500),
        width=st.integers(min_value=1, max_value=400),
        height=st.integers(min_value=1, max_value=200),
    ),
)


@needs_node
@given(
    layout_height=st.integers(min_value=0, max_value=2000),
    visual_top=st.one_of(st.none(), st.integers(min_value=0, max_value=500)),
    visual_height=st.one_of(st.none(), st.integers(min_value=1, max_value=2000)),
    composers=st.lists(_RECT_ST, max_size=6),
    jumps=st.lists(_RECT_ST, max_size=6),
    extra_hidden_c=st.lists(_HIDDEN_OR_OFFSCREEN_ST, max_size=4),
    extra_hidden_j=st.lists(_HIDDEN_OR_OFFSCREEN_ST, max_size=4),
)
def test_d12_property_compute_toast_clearance_invariants(
    layout_height,
    visual_top,
    visual_height,
    composers,
    jumps,
    extra_hidden_c,
    extra_hidden_j,
):
    """D12 (hypothesis): computeToastClearance returns null or non-negative integer c with layoutHeight - c <= r.top for all qualifying rects, and hidden/offscreen-below rects never change the result."""
    viewport = {"layoutHeight": layout_height}
    if visual_top is not None:
        viewport["visualTop"] = visual_top
    if visual_height is not None:
        viewport["visualHeight"] = visual_height

    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const { sb } = makePhoneSandbox({
  moduleOverrides: {
    "__react__": rt.ReactStub,
    "react": rt.ReactStub,
    "react/jsx-runtime": { jsx: rt.ReactStub.jsx, jsxs: rt.ReactStub.jsx, Fragment: rt.ReactStub.Fragment },
    "antd": makeAntdStub(rt.ReactStub),
    "@ant-design/icons": { CloseOutlined: () => null },
    "#board-ui": rt.boardUiStub,
  },
});
const { computeToastClearance } = sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
const { composers, jumps, extraHiddenC, extraHiddenJ, viewport } = ARGS;
const base = computeToastClearance(composers, jumps, viewport);
const withNoise = computeToastClearance([...composers, ...extraHiddenC], [...jumps, ...extraHiddenJ], viewport);
console.log(JSON.stringify({
  base,
  withNoise,
  isInt: base === null ? null : Number.isInteger(base),
}));
""",
        args={
            "composers": composers,
            "jumps": jumps,
            "extraHiddenC": extra_hidden_c,
            "extraHiddenJ": extra_hidden_j,
            "viewport": viewport,
        },
    )

    base = got["base"]
    assert got["withNoise"] == base, (base, got["withNoise"])

    v_top = visual_top if visual_top is not None else 0
    visible_bottom = (v_top + visual_height) if (visual_height is not None and visual_height > 0) else layout_height

    qualifying_composers = [
        r for r in composers if r["width"] > 0 and r["height"] > 0 and r["top"] < visible_bottom and r["bottom"] >= visible_bottom - 48
    ]
    composer_top = min((r["top"] for r in qualifying_composers), default=None)
    jump_floor = (min(visible_bottom, composer_top) if composer_top is not None else visible_bottom) - 48
    qualifying_jumps = [r for r in jumps if r["width"] > 0 and r["height"] > 0 and r["top"] < visible_bottom and r["bottom"] >= jump_floor]
    qualifying = qualifying_composers + qualifying_jumps

    if not qualifying:
        assert base is None, (qualifying, base)
    else:
        assert isinstance(base, int) and not isinstance(base, bool) and base >= 0, base
        assert got["isInt"] is True
        for r in qualifying:
            assert layout_height - base <= r["top"], (layout_height, base, r)


# ---- D13: useComposerClearance listeners, MutationObserver, rAF coalescing & cleanup


@needs_node
def test_d13_use_composer_clearance_registers_triggers_and_cleans_up():
    """D13: while narrow & active, useComposerClearance measures once on activation, coalesces window resize, visualViewport resize/scroll, document capture scroll, and MutationObserver into at most 1 rAF per frame with no idle interval, and cancels pending rAF + detaches all on inactive/unmount."""
    got = _run_node(
        r"""
const rt = makePhoneRuntime();
const R = rt.ReactStub;
let isNarrow = false;
let activeToasts = [];
let activeDeploy = null;

const psb = makePhoneSandbox({
  innerHeight: 844,
  visualTop: 0,
  visualHeight: 844,
  moduleOverrides: {
    "__react__": R,
    "react": R,
    "react/jsx-runtime": { jsx: R.jsx, jsxs: R.jsx, Fragment: R.Fragment },
    "antd": makeAntdStub(R),
    "@ant-design/icons": { CloseOutlined: () => R.createElement("span", null, "×") },
    "#board-ui": rt.boardUiStub,
    [path.resolve(FRONTEND, "src/app/router.tsx")]: { navigate: () => {}, openOnClick: () => ({}), sessionPath: (s) => s },
    [path.resolve(FRONTEND, "src/ui/useNarrow.ts")]: { NARROW: "(max-width: 599px)", useNarrow: () => isNarrow },
    [path.resolve(FRONTEND, "src/entities/deploy/provider.tsx")]: { useDeployNotice: () => ({ notice: activeDeploy, dismiss: () => {} }) },
    [path.resolve(FRONTEND, "src/entities/deploy/DeployNotice.tsx")]: {
      DeployNotice: () => activeDeploy ? R.createElement("div", { className: "flotilla-toast flotilla-deploy-notice" }, activeDeploy.text) : null,
    },
    [path.resolve(FRONTEND, "src/entities/notify/NotifyProvider.tsx")]: {
      useNotify: () => ({
        messages: new Map([["k1", { via: "flotilla", id: "k1", key: "k1", sent: "2026-12-01T10:00:00.000Z", from: "a", to: "b", kind: "info", card: null, re: null, text: "hi", state: "open", delivery: "peer" }]]),
        alerts: [],
        telegram: { data: null },
        toasts: activeToasts,
        closeToast: () => {},
        closeAllToasts: () => {},
        openDrawer: () => {},
      }),
    },
  },
});

const { Toasts } = psb.sb.loadModule(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
const readBottom = () => {
  const tree = rt.renderTree(Toasts, {});
  const root = rt.findAll(tree, (n) => rt.hasClass(n, "flotilla-toasts"))[0];
  return root ? (root.props.style?.bottom ?? null) : null;
};

// 1. Wide -> inactive
isNarrow = false;
activeToasts = [{ id: "m:k1:new", type: "message", key: "k1", sticky: false }];
rt.renderTree(Toasts, {});
await rt.flushEffects();
const wideCounts = psb.counts();
const wideQueries = psb.composerQueryCount();
const wideRafs = psb.rafCount();

// 2. Narrow with no toasts and no deploy -> inactive
isNarrow = true;
activeToasts = [];
activeDeploy = null;
rt.renderTree(Toasts, {});
await rt.flushEffects();
const emptyNarrowCounts = psb.counts();
const emptyNarrowQueries = psb.composerQueryCount();
const emptyNarrowRafs = psb.rafCount();

// 3. Narrow with deploy only -> active! Measures once immediately on activation
activeDeploy = { key: "v2", text: "Deploy!", changes: null };
psb.setSelectors({
  ".flotilla-chat-composer": [{ top: 760, bottom: 836, width: 390, height: 76 }],
  ".flotilla-chat-jump": [],
});
rt.renderTree(Toasts, {});
await rt.flushEffects();
const deployActiveBottom = readBottom();
const activeCounts = psb.counts();
const queriesAfterActivation = psb.composerQueryCount();
const rafsAfterActivation = psb.rafCount();
const obsCalls = psb.getObservers().flatMap((o) => o.observeCalls);

// 4. Burst of events in one frame -> coalesced into at most 1 rAF; measure() runs once on flush
psb.setViewportMetrics({ innerHeight: 900, visualHeight: 900 });
psb.setSelectors({
  ".flotilla-chat-composer": [{ top: 820, bottom: 892, width: 390, height: 72 }],
  ".flotilla-chat-jump": [],
});
psb.fireWindow("resize");
psb.fireVisualViewport("resize");
psb.fireVisualViewport("scroll");
psb.fireDocumentScrollCapture();
psb.fireMutations();
psb.fireWindow("resize");
psb.fireMutations();
const burstPendingBeforeFlush = psb.pendingRafCount();
const burstRafDelta = psb.rafCount() - rafsAfterActivation;
const burstQueriesBeforeFlush = psb.composerQueryCount();
const burstBottomBeforeFlush = readBottom();
const burstFlushed = psb.flushRaf();
const burstQueriesAfterFlush = psb.composerQueryCount();
const afterBurst = readBottom();

// 5. Each individual trigger schedules 1 rAF and updates bottom upon flush
const triggerAndMeasure = (fireFn) => {
  const qBefore = psb.composerQueryCount();
  const rBefore = psb.rafCount();
  fireFn();
  const rDelta = psb.rafCount() - rBefore;
  const pending = psb.pendingRafCount();
  psb.flushRaf();
  return { rDelta, pending, qDelta: psb.composerQueryCount() - qBefore, bottom: readBottom() };
};

psb.setViewportMetrics({ innerHeight: 880, visualHeight: 880 });
psb.setSelectors({ ".flotilla-chat-composer": [{ top: 800, bottom: 872, width: 390, height: 72 }], ".flotilla-chat-jump": [] });
const afterWinResize = triggerAndMeasure(() => psb.fireWindow("resize"));

psb.setViewportMetrics({ innerHeight: 844, visualTop: 0, visualHeight: 450 });
psb.setSelectors({ ".flotilla-chat-composer": [{ top: 380, bottom: 446, width: 390, height: 66 }], ".flotilla-chat-jump": [] });
const afterVvResize = triggerAndMeasure(() => psb.fireVisualViewport("resize"));

psb.setViewportMetrics({ innerHeight: 844, visualTop: 20, visualHeight: 450 });
psb.setSelectors({ ".flotilla-chat-composer": [{ top: 400, bottom: 466, width: 390, height: 66 }], ".flotilla-chat-jump": [] });
const afterVvScroll = triggerAndMeasure(() => psb.fireVisualViewport("scroll"));

psb.setSelectors({
  ".flotilla-chat-composer": [{ top: 400, bottom: 466, width: 390, height: 66 }],
  ".flotilla-chat-jump": [{ top: 348, bottom: 380, width: 110, height: 32 }],
});
const afterDocScroll = triggerAndMeasure(() => psb.fireDocumentScrollCapture());

psb.setSelectors({ ".flotilla-chat-composer": [{ top: 400, bottom: 466, width: 390, height: 66 }], ".flotilla-chat-jump": [] });
const afterMutation = triggerAndMeasure(() => psb.fireMutations());

// 6. Transitioning to inactive with pending rAF cancels pending rAF and cleans up all listeners/observers
psb.fireWindow("resize");
const pendingBeforeInactive = psb.pendingRafCount();
const queriesBeforeInactive = psb.composerQueryCount();
activeDeploy = null;
activeToasts = [];
rt.renderTree(Toasts, {});
await rt.flushEffects();
const afterInactiveCounts = psb.counts();
const flushedAfterInactive = psb.flushRaf();
const queriesAfterInactiveFlush = psb.composerQueryCount();

// 7. Re-activate with toast, schedule rAF, and unmount -> cancels pending rAF and cleans up all listeners/observers
activeToasts = [{ id: "m:k1:new", type: "message", key: "k1", sticky: false }];
rt.renderTree(Toasts, {});
await rt.flushEffects();
const reactivatedCounts = psb.counts();
psb.fireMutations();
const pendingBeforeUnmount = psb.pendingRafCount();
const queriesBeforeUnmount = psb.composerQueryCount();
rt.unmount();
const afterUnmountCounts = psb.counts();
const flushedAfterUnmount = psb.flushRaf();
const queriesAfterUnmountFlush = psb.composerQueryCount();

console.log(JSON.stringify({
  wideCounts,
  wideQueries,
  wideRafs,
  emptyNarrowCounts,
  emptyNarrowQueries,
  emptyNarrowRafs,
  deployActiveBottom,
  activeCounts,
  queriesAfterActivation,
  rafsAfterActivation,
  obsTargetsBody: obsCalls.every((c) => c.target === psb.sb.document.body),
  obsOptions: obsCalls.map((c) => c.options),
  burstPendingBeforeFlush,
  burstRafDelta,
  burstQueriesBeforeFlush,
  burstBottomBeforeFlush,
  burstFlushed,
  burstQueriesAfterFlush,
  afterBurst,
  afterWinResize,
  afterVvResize,
  afterVvScroll,
  afterDocScroll,
  afterMutation,
  pendingBeforeInactive,
  afterInactiveCounts,
  flushedAfterInactive,
  queriesBeforeInactive,
  queriesAfterInactiveFlush,
  reactivatedCounts,
  pendingBeforeUnmount,
  afterUnmountCounts,
  flushedAfterUnmount,
  queriesBeforeUnmount,
  queriesAfterUnmountFlush,
}));
"""
    )
    zero_counts = {
        "winResize": 0,
        "vvResize": 0,
        "vvScroll": 0,
        "docScrollCapture": 0,
        "docScrollBubble": 0,
        "activeObservers": 0,
        "pendingRaf": 0,
    }
    for k, v in zero_counts.items():
        assert got["wideCounts"][k] == v, got["wideCounts"]
        assert got["emptyNarrowCounts"][k] == v, got["emptyNarrowCounts"]
    assert got["wideCounts"]["intervals"] == []
    assert got["emptyNarrowCounts"]["intervals"] == []
    assert got["wideQueries"] == 0 and got["wideRafs"] == 0
    assert got["emptyNarrowQueries"] == 0 and got["emptyNarrowRafs"] == 0

    assert got["deployActiveBottom"] == 92
    assert got["queriesAfterActivation"] == 1
    assert got["rafsAfterActivation"] == 0
    ac = got["activeCounts"]
    assert ac["winResize"] == 1
    assert ac["vvResize"] == 1
    assert ac["vvScroll"] == 1
    assert ac["docScrollCapture"] == 1
    assert ac["docScrollBubble"] == 0
    assert ac["activeObservers"] == 1
    assert ac["intervals"] == []
    assert ac["pendingRaf"] == 0
    assert got["obsTargetsBody"] is True
    assert len(got["obsOptions"]) >= 1
    opt = got["obsOptions"][0]
    assert opt["childList"] is True and opt["subtree"] is True and opt["attributes"] is True
    assert set(opt["attributeFilter"]) == {"class", "hidden", "style"}

    assert got["burstPendingBeforeFlush"] == 1
    assert got["burstRafDelta"] == 1
    assert got["burstQueriesBeforeFlush"] == 1
    assert got["burstBottomBeforeFlush"] == 92
    assert got["burstFlushed"] == 1
    assert got["burstQueriesAfterFlush"] == 2
    assert got["afterBurst"] == 88

    assert got["afterWinResize"] == {"rDelta": 1, "pending": 1, "qDelta": 1, "bottom": 88}
    assert got["afterVvResize"] == {"rDelta": 1, "pending": 1, "qDelta": 1, "bottom": 472}
    assert got["afterVvScroll"] == {"rDelta": 1, "pending": 1, "qDelta": 1, "bottom": 452}
    assert got["afterDocScroll"] == {"rDelta": 1, "pending": 1, "qDelta": 1, "bottom": 504}
    assert got["afterMutation"] == {"rDelta": 1, "pending": 1, "qDelta": 1, "bottom": 452}

    assert got["pendingBeforeInactive"] == 1
    for k, v in zero_counts.items():
        assert got["afterInactiveCounts"][k] == v, got["afterInactiveCounts"]
        assert got["afterUnmountCounts"][k] == v, got["afterUnmountCounts"]
    assert got["afterInactiveCounts"]["intervals"] == []
    assert got["flushedAfterInactive"] == 0
    assert got["queriesAfterInactiveFlush"] == got["queriesBeforeInactive"]

    assert got["reactivatedCounts"]["activeObservers"] == 1
    assert got["pendingBeforeUnmount"] == 1
    assert got["afterUnmountCounts"]["intervals"] == []
    assert got["flushedAfterUnmount"] == 0
    assert got["queriesAfterUnmountFlush"] == got["queriesBeforeUnmount"]


# ---- D14: Docs


def test_d14_docs_document_phone_toasts_default_and_clearance():
    """D14: docs/behaviour.md and frontend/docs/panel-ui.md document phone single toast with merged waiting + Close all inside card, phone default off for Messages between sessions -> Missed while refusals/overdue/alerts stay live, and clearance above composer + jump + visualViewport."""
    behaviour = (REPO / "docs" / "behaviour.md").read_text()
    panel_ui = (REPO / "frontend" / "docs" / "panel-ui.md").read_text()

    # Pre-change stale descriptions must be gone
    assert "silences peer-message toasts and missed entries" not in behaviour
    assert "is a pill inside the stack" not in panel_ui

    # (1) Phone single toast with merged waiting count + Close all inside card; desktop unchanged
    assert "Close all" in behaviour
    assert "Close all" in panel_ui
    assert "more waiting" in panel_ui
    assert "at most 3" in panel_ui

    # (2) Messages between sessions default off on phones, on on desktop until chosen; Missed + live alerts/refusals/overdue
    assert "Messages between sessions" in behaviour
    assert "Messages between sessions" in panel_ui
    assert "Missed" in behaviour and "Missed" in panel_ui
    assert "phone" in behaviour.lower() and "desktop" in behaviour.lower()
    assert "phone" in panel_ui.lower() and "desktop" in panel_ui.lower()
    assert "refus" in behaviour.lower() and "overdue" in behaviour.lower()
    assert "refus" in panel_ui.lower() and "overdue" in panel_ui.lower()

    # (3) Bottom clearance above composer and jump button including visualViewport / virtual keyboard
    assert "jump" in behaviour.lower() or "Newest" in behaviour
    assert "keyboard" in behaviour.lower() or "visualViewport" in behaviour
    assert ".flotilla-chat-composer" in panel_ui
    assert ".flotilla-chat-jump" in panel_ui
    assert "visualViewport" in panel_ui
