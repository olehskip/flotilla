"""Common Node worker, TypeScript sandboxes and Chromium test utilities."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import REPO
from night_helpers import minutes_ago
from node_runner import run_node_eval
from test_phone_shake import _has_chromium, _has_playwright

FRONTEND = REPO / "frontend"
TS_DIR = FRONTEND / "node_modules" / "typescript"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
needs_browser = pytest.mark.skipif(not (_has_playwright() and _has_chromium()), reason="Playwright Chromium required")
browser_marks = [pytest.mark.browser, pytest.mark.xdist_group("phone-browser"), needs_browser]


def run_browser(script: str, *args, timeout: int = 120):
    """Run a frontend e2e script and retain its output for report diagnostics."""
    result = subprocess.run(
        ["node", f"e2e/{script}.mjs", *map(str, args)],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, f"{script} failed:\n{result.stdout}\n{result.stderr}"
    return result


def node_json(proc):
    """Require a successful worker or subprocess and parse its final output line."""
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    output = proc.stdout.rstrip()
    assert output, f"node produced no output:\nSTDERR:\n{proc.stderr}"
    return json.loads(output.splitlines()[-1])


def run_js(prelude: str, body: str, args: dict | None = None, *, cwd: Path = FRONTEND, tz: str | None = None, **bindings):
    """Expose JSON inputs and file paths to one isolated script in the persistent worker."""
    values = {**bindings, "ARGS": args or {}}
    header = "".join(f"const {name} = {json.dumps(str(value) if isinstance(value, Path) else value)};\n" for name, value in values.items())
    return node_json(run_node_eval(header + prelude + "\n" + body, cwd, tz=tz))


def run_pure(
    file_path,
    body: str,
    args: dict | None = None,
    *,
    tz: str | None = "UTC",
    cwd: Path = FRONTEND,
    allow_openapi: bool = False,
    mermaid: bool = False,
):
    """Load a TypeScript module without UI dependencies in a fresh VM context."""
    return run_js(
        PURE_TS + "\nconst M = loadPureTs(TARGET_FILE);",
        body,
        args,
        cwd=cwd,
        tz=tz,
        TARGET_FILE=file_path,
        ALLOW_OPENAPI=allow_openapi,
        MERMAID=mermaid,
    )


def session_event(name, directory, kind="sdk", *, ts=None, driver="claude", board_id=None, session_id=None):
    """Build the same session row event used by the other scratch serve fixtures."""
    return {
        "ts": minutes_ago(5) if ts is None else ts,
        "type": "session_new",
        "name": name,
        "id": f"stable-{name}" if board_id is None else board_id,
        "agent": "claude",
        "driver": driver,
        "kind": kind,
        "screen": f"flotilla_{name}",
        "dir": str(directory) if directory is not None else None,
        "session_id": session_id,
        "role": "worker",
    }


def css_blocks(css_text: str) -> list[tuple[str, dict[str, str], str]]:
    """Parse non-nested CSS blocks into [(normalized_selector, {prop: value}, raw_body)]."""
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)
    out: list[tuple[str, dict[str, str], str]] = []
    for raw_selectors, body in re.findall(r"([^{}@;]+)\{([^{}]*)\}", cleaned):
        decls: dict[str, str] = {}
        for item in body.split(";"):
            item = item.strip()
            if not item or ":" not in item:
                continue
            prop, val = item.split(":", 1)
            decls[prop.strip().lower()] = " ".join(val.split())
        for sel in raw_selectors.split(","):
            norm = " ".join(sel.split())
            if norm:
                out.append((norm, decls, body))
    return out


TS_IMPORTS = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");

function transpileTsx(fileName) {
  return ts.transpileModule(fs.readFileSync(fileName, "utf8"), {
    fileName,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022, esModuleInterop: true,
    },
  }).outputText;
}
"""
SSR_IMPORTS = (
    TS_IMPORTS
    + r"""
const React = require("react");
const ReactDOMServer = require("react-dom/server");

"""
)
RESOLVE_FILE = r"""
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const c of [base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(c)) return c;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}
"""
FAKE_PROXY = r"""
const fakeProxy = new Proxy(function () { return fakeProxy; }, {
  get(_t, p) {
    if (p === "__esModule") return true;
    if (p === Symbol.toPrimitive) return () => "";
    return fakeProxy;
  },
  apply() { return fakeProxy; },
});

"""
PROXY_MODULES = FAKE_PROXY + RESOLVE_FILE

PURE_TS = (
    TS_IMPORTS
    + r"""
const FORBIDDEN = new Set(["react", "react-dom", "react/jsx-runtime", "antd", "#board-ui", "@ant-design/icons"]);
const loadedPure = new Map();

function loadPureTs(filePath) {
  const abs = path.resolve(filePath);
  if (loadedPure.has(abs)) return loadedPure.get(abs).exports;
  const src = fs.readFileSync(abs, "utf8");
  const { outputText } = ts.transpileModule(src, {
    fileName: abs,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  });
  const mod = { exports: {} };
  loadedPure.set(abs, mod);
  const strictRequire = (id) => {
    if (MERMAID && (id === "mermaid" || id.startsWith("mermaid/"))) {
      throw new Error(`Forbidden UI/mermaid import in pure module ${abs}: ${id}`);
    }
    if (FORBIDDEN.has(id) || id.startsWith("react/") || id.startsWith("antd/")) {
      throw new Error(`Forbidden UI import in pure module ${abs}: ${id}`);
    }
    if (ALLOW_OPENAPI && id === "openapi-fetch") return require(id);
    if (!id.startsWith(".")) {
      throw new Error(`Unexpected non-relative import in pure module ${abs}: ${id}`);
    }
    const base = path.resolve(path.dirname(abs), id);
    for (const cand of [base, base + ".ts", path.join(base, "index.ts")]) {
      if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return loadPureTs(cand);
    }
    throw new Error(`Cannot resolve ${id} from ${abs}`);
  };
  const sandbox = {
    exports: mod.exports,
    module: mod,
    require: strictRequire,
    console, ...(MERMAID ? {} : { Intl, Date }), Math, Set, Map, Array, Object, JSON, String, Number, Boolean, RegExp,
    Error, TypeError, RangeError,
  };
  vm.runInNewContext(outputText, sandbox);
  return mod.exports;
}
"""
)

DOM_QUERIES = r"""
  function hasClass(node, cls) {
    if (!node || !node.props || typeof node.props.className !== "string") return false;
    return node.props.className.split(/\s+/).includes(cls);
  }

  function findAll(node, pred, out = []) {
    if (!node) return out;
    if (Array.isArray(node)) {
      for (const n of node) findAll(n, pred, out);
      return out;
    }
    if (typeof node.tag === "string") {
      if (pred(node)) out.push(node);
      for (const ch of node.children || []) findAll(ch, pred, out);
    }
    return out;
  }

  function textOf(node) {
    if (!node) return "";
    if (typeof node.text === "string") return node.text;
    if (Array.isArray(node)) return node.map(textOf).join("");
    return (node.children || []).map(textOf).join("");
  }
"""

# Interactive React tree with fake timers, hooks, selection and DOM events.
REACT_HARNESS = (
    TS_IMPORTS
    + r"""

const MEMO_SYM = Symbol.for("flotilla.test.memo");
const FWD_SYM = Symbol.for("flotilla.test.forwardRef");
const CTX_PROVIDER_SYM = Symbol.for("flotilla.test.ctxProvider");

function makeReactEnv(opts = {}) {
  const instanceHooks = new Map();
  const mountCounts = new Map();
  const domElByPath = new Map();
  const callbackRefsByPath = new Map();
  let visitedPaths = null;
  let lastTree = null;
  let currentPath = "";
  let currentCursor = 0;
  let stateUpdatedDuringRender = false;
  let stateUpdatedAfterRender = false;
  let pendingEffects = [];
  let selectionText = opts.selectionText || "";
  const scrollLog = [];
  const windowListeners = new Map();
  const documentListeners = new Map();

  let fakeNow = 0;
  let nextTimerId = 1;
  const fakeTimers = new Map();
  const useFakeTimers = Boolean(opts.fakeTimers);
  const trackUnmount = Boolean(opts.trackUnmount);

  const scheduleTimeout = useFakeTimers
    ? (fn, delay = 0) => {
        const id = nextTimerId++;
        fakeTimers.set(id, { fn, at: fakeNow + Math.max(0, Number(delay) || 0) });
        return id;
      }
    : setTimeout;
  const cancelTimeout = useFakeTimers
    ? (id) => {
        fakeTimers.delete(id);
      }
    : clearTimeout;

  function advanceTimers(ms) {
    const target = fakeNow + Math.max(0, Number(ms) || 0);
    while (true) {
      let nextId = null;
      let nextEntry = null;
      for (const [id, entry] of fakeTimers.entries()) {
        if (entry.at <= target && (!nextEntry || entry.at < nextEntry.at)) {
          nextId = id;
          nextEntry = entry;
        }
      }
      if (!nextEntry) break;
      fakeTimers.delete(nextId);
      fakeNow = nextEntry.at;
      nextEntry.fn();
    }
    fakeNow = target;
  }

  class NodeStub {}
  class ElementStub extends NodeStub {}
  class HTMLElementStub extends ElementStub {}

  function matchesSimpleSelector(vnode, sel) {
    if (!vnode || typeof vnode.tag !== "string") return false;
    const parts = sel.trim().split(",").map((s) => s.trim()).filter(Boolean);
    return parts.some((part) => {
      let rest = part;
      const tagMatch = rest.match(/^[a-zA-Z][a-zA-Z0-9-]*/);
      if (tagMatch) {
        if (vnode.tag.toLowerCase() !== tagMatch[0].toLowerCase()) return false;
        rest = rest.slice(tagMatch[0].length);
      }
      const tokens = rest.match(/\.[a-zA-Z0-9_-]+|\[[^\]]+\]/g) || [];
      if (tokens.join("") !== rest) return false;
      for (const tok of tokens) {
        if (tok.startsWith(".")) {
          if (!hasClass(vnode, tok.slice(1))) return false;
        } else if (tok.startsWith("[")) {
          const inner = tok.slice(1, -1).trim();
          const eqIdx = inner.indexOf("=");
          if (eqIdx === -1) {
            if (vnode.props?.[inner] === undefined || vnode.props?.[inner] === null) return false;
          } else {
            const attr = inner.slice(0, eqIdx).trim();
            const expected = inner.slice(eqIdx + 1).trim().replace(/^["']|["']$/g, "");
            const actual = vnode.props?.[attr];
            if (actual === undefined || actual === null || String(actual) !== expected) return false;
          }
        }
      }
      return true;
    });
  }

  function ensureDomEl(vnode, pathKey = null) {
    if (!vnode) return null;
    if (vnode._domEl) return vnode._domEl;
    let el = pathKey && domElByPath.has(pathKey) ? domElByPath.get(pathKey) : null;
    if (!el) {
      el = new HTMLElementStub();
      el._listeners = new Map();
      el.scrollTop = 0;
      el.value = "";
      el.selectionStart = 0;
      el.selectionEnd = 0;
      el.addEventListener = (type, fn) => {
        if (!el._listeners.has(type)) el._listeners.set(type, new Set());
        el._listeners.get(type).add(fn);
      };
      el.removeEventListener = (type, fn) => {
        el._listeners.get(type)?.delete(fn);
      };
      el.getAttribute = (name) => {
        const v = el._vnode?.props?.[name];
        return v === undefined || v === null ? null : String(v);
      };
      el.classList = {
        contains: (cls) => hasClass(el._vnode, cls),
      };
      Object.defineProperty(el, "tagName", {
        get: () => (el._vnode?.tag || "div").toUpperCase(),
        configurable: true,
      });
      Object.defineProperty(el, "className", {
        get: () => (typeof el._vnode?.props?.className === "string" ? el._vnode.props.className : ""),
        configurable: true,
      });
      Object.defineProperty(el, "children", {
        get: () =>
          (el._vnode?.children || [])
            .filter((ch) => ch && typeof ch.tag === "string")
            .map((ch) => ensureDomEl(ch)),
        configurable: true,
      });
      el.getBoundingClientRect = () => ({ top: 0, left: 0, right: 400, bottom: 300, width: 400, height: 300 });
      el.setSelectionRange = (s, e) => {
        el.selectionStart = s;
        el.selectionEnd = e;
      };
      el.focus = () => {
        documentObj.activeElement = el;
      };
      el.blur = () => {
        if (documentObj.activeElement === el) documentObj.activeElement = null;
      };
      el.scrollIntoView = (arg) => {
        const vn = el._vnode;
        const ownIdx = el.getAttribute("data-chat-index");
        const descendantIndices = vn
          ? findAll(vn, (n) => n.props?.["data-chat-index"] !== undefined).map((n) => String(n.props["data-chat-index"]))
          : [];
        scrollLog.push({
          tag: vn?.tag ?? null,
          className: el.className,
          chatIndex: ownIdx,
          descendantIndices,
          arg: arg ?? null,
        });
      };
      el.closest = (sel) => {
        let cur = el._vnode;
        while (cur) {
          if (matchesSimpleSelector(cur, sel)) return ensureDomEl(cur);
          cur = cur._parent || null;
        }
        return null;
      };
      el.contains = (other) => {
        if (!other) return false;
        if (other === el) return true;
        let cur = other._vnode || null;
        while (cur) {
          if (cur === el._vnode) return true;
          cur = cur._parent || null;
        }
        return false;
      };
      el.querySelector = (sel) => {
        const hits = el._vnode ? findAll(el._vnode, (n) => matchesSimpleSelector(n, sel)) : [];
        return hits[0] ? ensureDomEl(hits[0]) : null;
      };
      el.querySelectorAll = (sel) => {
        const hits = el._vnode ? findAll(el._vnode, (n) => matchesSimpleSelector(n, sel)) : [];
        return hits.map((h) => ensureDomEl(h));
      };
      if (pathKey) domElByPath.set(pathKey, el);
    }
    el._vnode = vnode;
    const txt = textOf(vnode);
    const isLong = txt.split("\n").length > 4 || txt.length > 240;
    el.scrollHeight = isLong ? 200 : 40;
    el.clientHeight = 80;
    if (vnode.tag === "textarea" && typeof vnode.props?.value === "string") {
      el.value = vnode.props.value;
    }
    vnode._domEl = el;
    return el;
  }

  function makeOutsideElement(className = "flotilla-outside") {
    const vnode = { tag: "div", props: { className }, children: [], _parent: null };
    return ensureDomEl(vnode);
  }

  function linkParents(node, parent = null) {
    if (!node) return;
    if (Array.isArray(node)) {
      for (const n of node) linkParents(n, parent);
      return;
    }
    if (typeof node.tag === "string") {
      node._parent = parent;
      for (const ch of node.children || []) linkParents(ch, node);
    }
  }

  function getBucket() {
    let b = instanceHooks.get(currentPath);
    if (!b) {
      b = [];
      instanceHooks.set(currentPath, b);
      mountCounts.set(currentPath, (mountCounts.get(currentPath) || 0) + 1);
    }
    return b;
  }

  function depsChanged(prevDeps, nextDeps) {
    if (!prevDeps || !nextDeps || prevDeps.length !== nextDeps.length) return true;
    for (let i = 0; i < nextDeps.length; i++) {
      if (!Object.is(prevDeps[i], nextDeps[i])) return true;
    }
    return false;
  }

  class ComponentStub {
    constructor(props) {
      this.props = props || {};
      this.state = {};
    }
    setState(partial) {
      this.state = {
        ...this.state,
        ...(typeof partial === "function" ? partial(this.state, this.props) : partial),
      };
    }
    render() {
      return this.props.children ?? null;
    }
  }
  ComponentStub.prototype.isReactComponent = {};

  const ReactStub = {
    Component: ComponentStub,
    PureComponent: ComponentStub,
    Fragment: Symbol.for("react.fragment"),
    createElement(type, props, ...children) {
      const nextProps = { ...(props || {}) };
      if (children.length === 1) nextProps.children = children[0];
      else if (children.length > 1) nextProps.children = children;
      return { type, props: nextProps };
    },
    jsx(type, props, key) {
      const nextProps = { ...(props || {}) };
      if (key !== undefined) nextProps.key = key;
      return { type, props: nextProps };
    },
    jsxs(type, props, key) {
      const nextProps = { ...(props || {}) };
      if (key !== undefined) nextProps.key = key;
      return { type, props: nextProps };
    },
    createContext(defaultValue) {
      const ctx = {
        _defaultValue: defaultValue,
        _stack: [defaultValue],
        Provider: null,
      };
      ctx.$$typeof = CTX_PROVIDER_SYM;
      ctx._ctx = ctx;
      ctx.Provider = ctx;
      return ctx;
    },
    useContext(ctx) {
      if (!ctx || !ctx._stack) return undefined;
      return ctx._stack[ctx._stack.length - 1];
    },
    useState(init) {
      const bucket = getBucket();
      const idx = currentCursor++;
      const renderPath = currentPath;
      if (!(idx in bucket)) {
        bucket[idx] = typeof init === "function" ? init() : init;
      }
      const setState = (val) => {
        const b = instanceHooks.get(renderPath) || bucket;
        const prev = b[idx];
        const next = typeof val === "function" ? val(prev) : val;
        if (!Object.is(prev, next)) {
          b[idx] = next;
          if (currentPath === renderPath) {
            stateUpdatedDuringRender = true;
          } else {
            stateUpdatedAfterRender = true;
          }
        }
      };
      return [bucket[idx], setState];
    },
    useReducer(reducer, initArg, initFn) {
      const [state, setState] = ReactStub.useState(() => (initFn ? initFn(initArg) : initArg));
      const dispatch = (action) => setState((prev) => reducer(prev, action));
      return [state, dispatch];
    },
    useRef(init) {
      const bucket = getBucket();
      const idx = currentCursor++;
      if (!(idx in bucket)) bucket[idx] = { current: init };
      return bucket[idx];
    },
    useMemo(fn, deps) {
      const bucket = getBucket();
      const idx = currentCursor++;
      const prev = bucket[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        const value = fn();
        bucket[idx] = { deps, value };
      }
      return bucket[idx].value;
    },
    useCallback(fn, deps) {
      return ReactStub.useMemo(() => fn, deps);
    },
    useEffect(fn, deps) {
      const bucket = getBucket();
      const idx = currentCursor++;
      const prev = bucket[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        const entry = { deps, cleanup: prev?.cleanup ?? null };
        bucket[idx] = entry;
        pendingEffects.push(() => {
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
    useLayoutEffect(fn, deps) {
      return ReactStub.useEffect(fn, deps);
    },
    useImperativeHandle(ref, createHandle, deps) {
      ReactStub.useLayoutEffect(() => {
        if (!ref) return;
        const handle = createHandle();
        if (typeof ref === "function") ref(handle);
        else ref.current = handle;
      }, deps);
    },
    useId() {
      const bucket = getBucket();
      const idx = currentCursor++;
      if (!(idx in bucket)) bucket[idx] = `r-${currentPath}-${idx}`;
      return bucket[idx];
    },
    useSyncExternalStore(_sub, getSnapshot) {
      return getSnapshot();
    },
    memo(comp) {
      return { $$typeof: MEMO_SYM, type: comp };
    },
    forwardRef(render) {
      return { $$typeof: FWD_SYM, render };
    },
    lazy() {
      return () => null;
    },
    Suspense({ children }) {
      return children;
    },
  };
  ReactStub.default = ReactStub;

  function expandNode(node, pathKey = "root") {
    if (node == null || typeof node === "boolean") return null;
    if (typeof node === "string" || typeof node === "number") return { text: String(node) };
    if (Array.isArray(node)) {
      const out = [];
      for (let i = 0; i < node.length; i++) {
        const item = node[i];
        const k = item && typeof item === "object" && item.props && item.props.key != null ? String(item.props.key) : String(i);
        const exp = expandNode(item, `${pathKey}[${k}]`);
        if (exp === null) continue;
        if (Array.isArray(exp)) out.push(...exp);
        else out.push(exp);
      }
      return out;
    }
    if (node.type === ReactStub.Fragment) {
      return expandNode(node.props?.children, `${pathKey}.frag`);
    }
    if (node.type && typeof node.type === "object" && node.type.$$typeof === CTX_PROVIDER_SYM) {
      const ctx = node.type._ctx;
      ctx._stack.push(node.props?.value);
      try {
        return expandNode(node.props?.children, `${pathKey}.ctx`);
      } finally {
        ctx._stack.pop();
      }
    }
    let fn = null;
    let isFwd = false;
    if (typeof node.type === "function") {
      fn = node.type;
    } else if (node.type && typeof node.type === "object" && node.type.$$typeof === MEMO_SYM) {
      fn = node.type.type;
    } else if (node.type && typeof node.type === "object" && node.type.$$typeof === FWD_SYM) {
      fn = node.type.render;
      isFwd = true;
    }
    if (fn && fn.prototype && typeof fn.prototype.render === "function") {
      const compPath = `${pathKey}/${fn.name || "ClassComp"}`;
      const inst = new fn(node.props || {});
      if (inst.props === undefined) inst.props = node.props || {};
      return expandNode(inst.render(), compPath);
    }
    if (fn) {
      const compPath = `${pathKey}/${fn.name || "anon"}`;
      if (visitedPaths) visitedPaths.add(compPath);
      const prevPath = currentPath;
      const prevCursor = currentCursor;
      const prevFlag = stateUpdatedDuringRender;
      let rendered;
      try {
        for (let attempt = 0; attempt < 10; attempt++) {
          currentPath = compPath;
          currentCursor = 0;
          stateUpdatedDuringRender = false;
          rendered = isFwd ? fn(node.props || {}, node.props?.ref ?? null) : fn(node.props || {});
          if (!stateUpdatedDuringRender) break;
        }
      } finally {
        currentPath = prevPath;
        currentCursor = prevCursor;
        stateUpdatedDuringRender = prevFlag;
      }
      return expandNode(rendered, compPath);
    }
    if (typeof node.type === "string") {
      const props = node.props || {};
      const hostPath = `${pathKey}.${node.type}`;
      if (visitedPaths) visitedPaths.add(hostPath);
      const raw = expandNode(props.children, hostPath);
      const children = raw === null ? [] : Array.isArray(raw) ? raw : [raw];
      const vnode = { tag: node.type, props, children, _path: hostPath };
      if (props.ref) {
        const domEl = ensureDomEl(vnode, hostPath);
        if (typeof props.ref === "function") {
          const prevRef = callbackRefsByPath.get(hostPath);
          if (prevRef !== props.ref) {
            if (typeof prevRef === "function") prevRef(null);
            callbackRefsByPath.set(hostPath, props.ref);
            props.ref(domEl);
          }
        } else if (typeof props.ref === "object") {
          props.ref.current = domEl;
        }
      }
      return vnode;
    }
    return null;
  }

  function renderTree(element) {
    pendingEffects = [];
    visitedPaths = trackUnmount ? new Set() : null;
    const tree = expandNode(element, "root");
    linkParents(tree, null);
    lastTree = tree;
    if (trackUnmount && visitedPaths) {
      for (const [p, bucket] of Array.from(instanceHooks.entries())) {
        if (!visitedPaths.has(p)) {
          for (const slot of bucket) {
            if (slot && typeof slot === "object" && typeof slot.cleanup === "function") {
              const fn = slot.cleanup;
              slot.cleanup = null;
              fn();
            }
          }
          instanceHooks.delete(p);
        }
      }
      for (const [p, refFn] of Array.from(callbackRefsByPath.entries())) {
        if (!visitedPaths.has(p)) {
          callbackRefsByPath.delete(p);
          if (typeof refFn === "function") refFn(null);
        }
      }
    }
    visitedPaths = null;
    return tree;
  }

  function flushEffects() {
    const list = pendingEffects.splice(0);
    for (const fn of list) fn();
  }

  function renderAndSettle(makeElement) {
    let tree = null;
    for (let i = 0; i < 6; i++) {
      stateUpdatedAfterRender = false;
      tree = renderTree(typeof makeElement === "function" ? makeElement() : makeElement);
      flushEffects();
      if (!stateUpdatedAfterRender) break;
    }
    return tree;
  }

"""
    + DOM_QUERIES
    + r"""
  function findWithAncestors(node, pred, ancestors = [], out = []) {
    if (!node) return out;
    if (Array.isArray(node)) {
      for (const n of node) findWithAncestors(n, pred, ancestors, out);
      return out;
    }
    if (typeof node.tag === "string") {
      if (pred(node, ancestors)) out.push({ node, ancestors: [...ancestors] });
      const nextAnc = [...ancestors, node];
      for (const ch of node.children || []) findWithAncestors(ch, pred, nextAnc, out);
    }
    return out;
  }



  const TextAreaStub = ReactStub.forwardRef(function TextAreaStub(props, ref) {
    const taRef = ReactStub.useRef(null);
    const { autoSize: _autoSize, allowClear: _allowClear, variant: _variant, ...rest } = props || {};
    ReactStub.useImperativeHandle(
      ref,
      () => ({
        resizableTextArea: {
          get textArea() {
            return taRef.current;
          },
        },
        focus: () => taRef.current?.focus(),
        blur: () => taRef.current?.blur(),
      }),
      []
    );
    return ReactStub.createElement("textarea", { ...rest, ref: taRef });
  });

  const InputStub = Object.assign(
    (props) => ReactStub.createElement("input", props),
    { TextArea: TextAreaStub }
  );

  const antdBase = {
    Button: ({ children, icon, ...p }) => ReactStub.createElement("button", { type: "button", ...p }, icon, children),
    Divider: ({ children, ...p }) => ReactStub.createElement("hr", p, children),
    Grid: { useBreakpoint: () => ({ xs: false, sm: true, md: true, lg: true }) },
    Input: InputStub,
    Tag: ({ children, color, ...p }) => ReactStub.createElement("span", { className: `ant-tag ${p.className || ""}`.trim(), "data-color": color, ...p }, children),
    Flex: ({ children, ...p }) => ReactStub.createElement("div", p, children),
    Space: ({ children, ...p }) => ReactStub.createElement("div", p, children),
    Tooltip: ({ children, title }) => ReactStub.createElement("span", { "data-tooltip": typeof title === "string" ? title : "" }, children),
    Badge: ({ count, children, ...p }) => ReactStub.createElement("span", { "data-count": String(count ?? 0), ...p }, children),
    Empty: ({ description }) => ReactStub.createElement("div", { className: "ant-empty" }, description),
    Spin: ({ children }) => ReactStub.createElement("div", { className: "ant-spin" }, children),
    Alert: ({ message, description, ...p }) => ReactStub.createElement("div", { role: "alert", ...p }, message, description),
    Typography: {
      Text: ({ children, ...p }) => ReactStub.createElement("span", p, children),
      Paragraph: ({ children, ...p }) => ReactStub.createElement("p", p, children),
    },
    Collapse: ({ items, activeKey, defaultActiveKey, onChange, className }) => {
      const rawKeys = activeKey !== undefined ? activeKey : defaultActiveKey;
      const activeSet = new Set(
        rawKeys == null ? [] : (Array.isArray(rawKeys) ? rawKeys : [rawKeys]).map(String)
      );
      return ReactStub.createElement(
        "div",
        { className: `ant-collapse ${className || ""}`.trim(), "data-active-keys": JSON.stringify(Array.from(activeSet)) },
        (items || []).map((it) => {
          const k = String(it.key);
          const isOpen = activeSet.has(k);
          return ReactStub.createElement(
            "div",
            { key: k, className: "ant-collapse-item", "data-collapse-key": k, "data-open": String(isOpen) },
            ReactStub.createElement(
              "div",
              {
                className: "ant-collapse-header",
                onClick: () => {
                  if (typeof onChange === "function") {
                    const next = new Set(activeSet);
                    if (next.has(k)) next.delete(k);
                    else next.add(k);
                    onChange(Array.from(next));
                  }
                },
              },
              it.label
            ),
            isOpen ? ReactStub.createElement("div", { className: "ant-collapse-content" }, it.children) : null
          );
        })
      );
    },
  };

  const antdStub = new Proxy(antdBase, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === "__esModule") return true;
      return ({ children, ...p }) => ReactStub.createElement("div", p, children);
    },
  });

  const iconsStub = new Proxy({}, {
    get(_target, prop) {
      if (prop === "__esModule") return true;
      return (p) => ReactStub.createElement("span", { className: `anticon anticon-${String(prop)}`, ...p });
    },
  });

  const boardUiStub = new Proxy(
    {
      ResourceStatus: () => null,
      formatTimestamp: (v) => String(v ?? ""),
      EmptyValue: ({ children }) => ReactStub.createElement("span", null, children),
      useNow: () => Date.now(),
      usePopupsOpen: () => false,
      useAction: () => ({
        pending: () => false,
        error: () => null,
        clearError: () => {},
        run: async (_key, action) => {
          if (typeof action === "function") {
            const value = await action(new AbortController().signal);
            return { status: "ok", value };
          }
          return { status: "ok" };
        },
      }),
      useConfirmAction: () => ({
        pending: () => false,
        run: async () => ({ status: "ok" }),
      }),
      useResource: () => ({
        data: null,
        loading: false,
        error: null,
        load: async () => null,
        clear: () => {},
      }),
    },
    {
      get(target, prop) {
        if (prop in target) return target[prop];
        if (prop === "__esModule") return true;
        return () => null;
      },
    }
  );

  const fakeProxy = new Proxy(function () { return null; }, {
    get(_t, p) {
      if (p === "__esModule") return true;
      if (p === Symbol.toPrimitive) return () => "";
      return fakeProxy;
    },
    apply() { return null; },
  });

  const addListener = (map, type, fn) => {
    if (!map.has(type)) map.set(type, new Set());
    map.get(type).add(fn);
  };
  const removeListener = (map, type, fn) => {
    map.get(type)?.delete(fn);
  };
  const dispatchListeners = (map, type, ev) => {
    for (const fn of Array.from(map.get(type) || [])) {
      fn(ev);
    }
  };

  const windowObj = {
    getSelection: () => ({
      toString: () => selectionText,
      isCollapsed: selectionText.length === 0,
      rangeCount: selectionText.length > 0 ? 1 : 0,
      removeAllRanges: () => { selectionText = ""; },
    }),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener: (type, fn) => addListener(windowListeners, type, fn),
    removeEventListener: (type, fn) => removeListener(windowListeners, type, fn),
    setTimeout: scheduleTimeout,
    clearTimeout: cancelTimeout,
    requestAnimationFrame: (cb) => scheduleTimeout(cb, 0),
    cancelAnimationFrame: cancelTimeout,
  };

  const documentObj = {
    activeElement: null,
    visibilityState: "visible",
    hasFocus: () => true,
    addEventListener: (type, fn) => addListener(documentListeners, type, fn),
    removeEventListener: (type, fn) => removeListener(documentListeners, type, fn),
    getSelection: () => windowObj.getSelection(),
    querySelector: (sel) => {
      if (!lastTree) return null;
      const hits = findAll(lastTree, (n) => matchesSimpleSelector(n, sel));
      return hits[0] ? ensureDomEl(hits[0]) : null;
    },
    querySelectorAll: (sel) => {
      if (!lastTree) return [];
      const hits = findAll(lastTree, (n) => matchesSimpleSelector(n, sel));
      return hits.map((h) => ensureDomEl(h));
    },
  };

  const markdownStub = {
    MarkdownText: ({ text, children, className }) =>
      ReactStub.createElement("div", { className: `flotilla-markdown-stub ${className || ""}`.trim(), "data-md": text ?? "" }, text ?? children),
  };

  const reactQueryStub = (() => {
    try {
      return require(path.join(FRONTEND, "node_modules", "@tanstack", "react-query"));
    } catch {
      return { replaceEqualDeep: (_prev, next) => next };
    }
  })();

  const loaded = new Map();
  const overrides = {
    react: ReactStub,
    "react-dom": { flushSync: (fn) => fn() },
    "react/jsx-runtime": { jsx: ReactStub.jsx, jsxs: ReactStub.jsxs, Fragment: ReactStub.Fragment },
    "@tanstack/react-query": reactQueryStub,
    antd: antdStub,
    "@ant-design/icons": iconsStub,
    "#board-ui": boardUiStub,
    [path.resolve(FRONTEND, "src/ui/MarkdownText.tsx")]: markdownStub,
    ...(opts.moduleOverrides || {}),
  };

  const storageMap = new Map();
  const localStorageStub = {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => { storageMap.set(k, String(v)); },
    removeItem: (k) => { storageMap.delete(k); },
  };
  if (opts.localStorage) windowObj.localStorage = opts.localStorage;
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }

  function resolveFile(dir, id) {
    const base = path.resolve(dir, id);
    for (const c of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
      if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
    }
    throw new Error(`Cannot resolve ${id} from ${dir}`);
  }

  function loadModule(abs) {
    const norm = path.resolve(abs);
    if (overrides[norm]) return overrides[norm];
    if (norm.endsWith(".css")) return {};
    if (loaded.has(norm)) return loaded.get(norm).exports;
    const outputText = transpileTsx(norm);
    const mod = { exports: {} };
    loaded.set(norm, mod);
    const req = (id) => {
      if (overrides[id]) return overrides[id];
      if (id.endsWith(".css")) return {};
      if (id.startsWith(".")) return loadModule(resolveFile(path.dirname(norm), id));
      return fakeProxy;
    };
    const globals = {
      exports: mod.exports,
      module: mod,
      require: req,
      console,
      Intl,
      Date,
      Math,
      Set,
      Map,
      Array,
      Object,
      JSON,
      String,
      Number,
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
      window: windowObj,
      document: documentObj,
      navigator: { clipboard: { writeText: async () => {} } },
      localStorage: opts.localStorage || localStorageStub,
      fetch: opts.fetch,
      ResizeObserver: ResizeObserverStub,
      IntersectionObserver: ResizeObserverStub,
      AbortController,
      AbortSignal,
      Node: NodeStub,
      Element: ElementStub,
      HTMLElement: HTMLElementStub,
      setTimeout: scheduleTimeout,
      clearTimeout: cancelTimeout,
      requestAnimationFrame: windowObj.requestAnimationFrame,
      cancelAnimationFrame: windowObj.cancelAnimationFrame,
    };
    vm.runInNewContext(outputText, globals);
    return mod.exports;
  }

  return {
    ReactStub,
    antdStub, boardUiStub,
    loadModule,
    renderTree,
    flushEffects,
    renderAndSettle,
    hasClass,
    findAll,
    findWithAncestors,
    textOf,
    setSelectionText(s) { selectionText = s; },
    MEMO_SYM,
    scrollLog,
    mountCounts,
    advanceTimers,
    ensureDomEl,
    makeOutsideElement,
    documentObj,
    windowObj,
    dispatchWindow: (type, ev) => dispatchListeners(windowListeners, type, ev),
    dispatchDocument: (type, ev) => dispatchListeners(documentListeners, type, ev),
  };
}
"""
)


def run_react(body: str, args: dict | None = None, *, tz: str = "UTC"):
    """Run an interaction against the mock React tree."""
    return run_js(REACT_HARNESS, body, args, tz=tz, FRONTEND=FRONTEND)


# SSR with real React and inert UI dependencies.
SSR_LOADER = (
    RESOLVE_FILE
    + r"""
const loaded = new Map();
function makeSsrLoader(packages, globals) {
  return function loadModule(abs, overrides = {}) {
    const key = path.resolve(abs);
    if (overrides[key]) return overrides[key];
    if (loaded.has(key)) return loaded.get(key).exports;
    const outputText = transpileTsx(key);
    const mod = { exports: {} };
    loaded.set(key, mod);
    const req = (id) => {
      if (Object.hasOwn(packages, id)) return packages[id];
      if (id.startsWith(".")) return loadModule(resolveFile(path.dirname(key), id), overrides);
      return fakeProxy;
    };
    vm.runInNewContext(outputText, {
      exports: mod.exports, module: mod, require: req, console, Date, Math, Intl, Set, Map, Array, Object,
      JSON, Number, String, Boolean, Error, TypeError, RangeError, Symbol, Proxy, Promise, RegExp,
      URL, URLSearchParams, ...globals,
    }, { filename: key });
    return mod.exports;
  };
}
"""
)

NODE_PREAMBLE = (
    SSR_IMPORTS
    + FAKE_PROXY
    + SSR_LOADER
    + r"""
// Keep the Folder cell's children visible through antd's layout wrapper.
const antdStub = new Proxy(fakeProxy, {
  get: (target, key) => key === "Flex" ? ({ children }) => children : target[key],
});

const reactQueryPkg = (() => {
  try {
    return require(path.join(FRONTEND, "node_modules", "@tanstack", "react-query"));
  } catch {
    return { replaceEqualDeep: (_prev, next) => next };
  }
})();

const loadModule = makeSsrLoader({
  react: React, "react/jsx-runtime": require("react/jsx-runtime"), "@tanstack/react-query": reactQueryPkg, antd: antdStub,
}, {
  window: fakeProxy, document: fakeProxy, navigator: fakeProxy, location: fakeProxy,
  localStorage: fakeProxy, sessionStorage: fakeProxy,
});
"""
)

ROWS_JS = r"""
const at = (hhmm) => `2026-11-20T${hhmm}:00.000Z`;
const RUN = (state) => ({
  id: `run-${state}`, name: `run ${state}`, log: "/tmp/run.log", pid: 1, stall_minutes: 15,
  started_ts: at("09:00"), state,
});
const act = (phase, since) => {
  const base = { kind: "idle", tool: null, input: null, since };
  if (phase === "tool") return { ...base, kind: "tool", tool: "Bash", input: "ls", phase };
  if (phase === "subagents") return { ...base, kind: "tool", tool: "Agent", input: "", phase, names: ["sub"] };
  if (phase === "model") return { ...base, kind: "text", phase };
  return { ...base, phase };
};
function row(name, { activity = null, bg = false, runs = [], started = at("08:00"), dir = `/work/${name}` } = {}) {
  return {
    name, id: name, driver: "claude", role: "worker", screen: `flotilla_${name}`, dir,
    started, running: true, status: "idle", session_id: null,
    harness: { state: "current", behind: null, since: null, loaded: null },
    usage: {
      busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0,
      tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: null,
    },
    attention: [], activity, flags: [], claude_name: null, model: null, effort: null, workspaces: [],
    notes: [], context: null, summary: "", compactions: 0,
    background_tasks: bg ? [{ id: "b1", kind: "shell", command: "sleep 1", waits_for: null, started_at: at("08:00") }] : [],
    runs: runs.map(RUN),
  };
}
const names = (rows) => rows.map((r) => r.name);
"""
