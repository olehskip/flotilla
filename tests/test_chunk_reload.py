"""Tests for specs/chunk-reload.md (D1, D2, D5'): the reload-once helpers in frontend/src/app/chunkReload.ts.

The functions are pure TypeScript with no React or antd imports. They run here through node, the way
test_sessions_table.py runs frontend TypeScript: the file is transpiled with the frontend's typescript and run in a vm
context with a fake window, a fake sessionStorage and a fake Date.
"""

import json
import shutil

import pytest
from conftest import REPO
from node_runner import run_node_eval

FRONTEND = REPO / "frontend"
CHUNK_RELOAD = FRONTEND / "src" / "app" / "chunkReload.ts"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

NOW = 1_000_000  # the fake clock every test reads through Date.now(); no real time is used
KEY = "flotilla.chunk-reload-at"  # the spec's RELOAD_KEY (D1)


# ---- Node helper: transpile the module, run it in a vm with fakes, then run `body`, which prints one JSON line.

PRELUDE = r"""
const fs = require("fs");
const ts = require("typescript");
const vm = require("vm");
const FILE = ARGS.file;
const js = ts.transpileModule(fs.readFileSync(FILE, "utf8"), {
  fileName: FILE,
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

const KEY = "flotilla.chunk-reload-at";
const store = new Map();
if (ARGS.stored !== null) store.set(KEY, String(ARGS.stored));
const storageOk = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};
const storageThrows = {
  getItem() { throw new Error("SecurityError: storage is disabled"); },
  setItem() { throw new Error("QuotaExceededError: storage is full"); },
  removeItem() { throw new Error("SecurityError: storage is disabled"); },
};
// each mode is one way the storage can fail; "ok" is working storage
const modes = {
  ok: storageOk,
  throws: storageThrows,
  writethrows: { ...storageOk, setItem() { throw new Error("QuotaExceededError: storage is full"); } },
  readthrows: { ...storageOk, getItem() { throw new Error("SecurityError: storage is disabled"); } },
  skewed: { ...storageOk, setItem(k, v) { store.set(k, String(Number(v) + 1)); } },
};
const storage = modes[ARGS.mode] || storageOk;
const reloads = [];
const win = {
  location: { reload() { reloads.push("reload"); } },
  addEventListener() {},
  removeEventListener() {},
};
class FakeDate extends Date { static now() { return ARGS.now; } }
const sandbox = { console, window: win, Date: FakeDate, exports: {} };
sandbox.module = { exports: sandbox.exports };
if (ARGS.mode === "getter") {
  // private mode: reading sessionStorage itself throws
  Object.defineProperty(win, "sessionStorage", { get() { throw new Error("SecurityError: no storage"); } });
  Object.defineProperty(sandbox, "sessionStorage", { get() { throw new Error("SecurityError: no storage"); } });
} else {
  win.sessionStorage = storage;
  sandbox.sessionStorage = storage;
}
const context = vm.createContext(sandbox);
vm.runInContext(js, context, { filename: FILE });
const mod = sandbox.module.exports;
// build values in the module's realm, so `instanceof Error` inside the module sees them as its own errors
const inRealm = (src) => vm.runInContext(src, context);
"""


def run_node(body: str, **args):
    """Run `body` against the module with the given fake environment; return the JSON it prints."""
    assert CHUNK_RELOAD.is_file(), f"{CHUNK_RELOAD} does not exist yet: the module under test is missing"
    args = {"file": str(CHUNK_RELOAD), "now": NOW, "stored": None, "mode": "ok", **args}
    script = "const ARGS = " + json.dumps(args) + ";\n" + PRELUDE + "\n" + body
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def should_reload(last_expr: str, now_expr: str = "1000") -> bool:
    return run_node(f"console.log(JSON.stringify(mod.shouldReload({last_expr}, {now_expr})));")


# ---- D1: the constants and shouldReload


@needs_node
def test_d1_constants_are_the_spec_values():
    """D1: RELOAD_KEY is 'flotilla.chunk-reload-at' and RELOAD_WINDOW_MS is 60_000."""
    got = run_node('console.log(JSON.stringify({key: mod.RELOAD_KEY, window: mod.RELOAD_WINDOW_MS}));')
    assert got == {"key": "flotilla.chunk-reload-at", "window": 60000}


@needs_node
def test_d1_never_reloaded_before_reloads():
    """D1: shouldReload(null, 1000) is true: no stored time means the page may reload."""
    assert should_reload("null", "1000") is True


@needs_node
def test_d1_reloaded_less_than_a_minute_ago_does_not_reload():
    """D1: shouldReload(1000, 30_000) is false: the last reload was 29 s ago, inside the 60 s window."""
    assert should_reload("1000", "30000") is False


@needs_node
def test_d1_reloaded_a_minute_ago_reloads():
    """D1: shouldReload(1000, 61_000) is true: the last reload was 60 s ago, which is the window."""
    assert should_reload("1000", "61000") is True


@needs_node
def test_d1_one_millisecond_inside_the_window_does_not_reload():
    """D1: shouldReload(1000, 60_999) is false: the window is at least 60 000 ms, so 59 999 ms is inside it."""
    assert should_reload("1000", "60999") is False


@needs_node
def test_d1_stamp_in_the_future_reloads():
    """D1: shouldReload(5000, 1000) is true: a stamp later than now counts as no usable stamp."""
    assert should_reload("5000", "1000") is True


@needs_node
def test_d1_stamp_equal_to_now_does_not_reload():
    """D1: shouldReload(1000, 1000) is false: a stamp equal to now is not in the future and is inside the window."""
    assert should_reload("1000", "1000") is False


@needs_node
@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_d1_stamp_that_is_not_finite_reloads(bad):
    """D1: shouldReload with a stamp that is not a finite number is true."""
    assert should_reload(bad, "1000") is True


# ---- D2: isMissingChunk


CHUNK_MESSAGES = {
    "chrome_and_edge": "Failed to fetch dynamically imported module: http://localhost:8005/assets/AgentsTab-Dq9guHsI.js",
    "safari": "Importing a module script failed.",
    "firefox": "error loading dynamically imported module",
}


@needs_node
@pytest.mark.parametrize("browser", sorted(CHUNK_MESSAGES))
def test_d2_error_with_a_missing_chunk_message_is_missing_chunk(browser):
    """D2: an Error whose message has the Chrome, Safari or Firefox missing-module text is a missing chunk."""
    message = json.dumps(CHUNK_MESSAGES[browser])
    got = run_node(f"console.log(JSON.stringify(mod.isMissingChunk(inRealm('new Error({message})'))));")
    assert got is True


@needs_node
def test_d2_plain_network_error_is_not_missing_chunk():
    """D2: an Error with the message 'Network error' is not a missing chunk."""
    got = run_node("console.log(JSON.stringify(mod.isMissingChunk(inRealm('new Error(\\\"Network error\\\")'))));")
    assert got is False


@needs_node
def test_d2_null_is_not_missing_chunk():
    """D2: null is not a missing chunk."""
    got = run_node("console.log(JSON.stringify(mod.isMissingChunk(null)));")
    assert got is False


@needs_node
def test_d2_error_with_an_unrelated_message_is_not_missing_chunk():
    """D2: an Error whose message is about a failed render, not a module load, is not a missing chunk."""
    got = run_node("console.log(JSON.stringify(mod.isMissingChunk(inRealm('new Error(\\\"Cannot read properties of undefined\\\")'))));")
    assert got is False


# ---- D5': reloadOnce(win, now) reloads only after writing and reading back `now`; it never throws


@needs_node
def test_d5_working_storage_reloads_once_and_returns_true():
    """D5': with working sessionStorage and no stored time, reloadOnce(win, now) reloads once, stores now and returns true."""
    got = run_node(
        """
const out = {};
try {
  out.result = mod.reloadOnce(win, ARGS.now);
} catch (e) {
  out.threw = String(e);
}
out.reloads = reloads.length;
out.stored = store.get(KEY) ?? null;
console.log(JSON.stringify(out));
"""
    )
    assert "threw" not in got, f"reloadOnce threw: {got.get('threw')}"
    assert got == {"result": True, "reloads": 1, "stored": str(NOW)}


@needs_node
@pytest.mark.parametrize(
    "mode",
    ["throws", "writethrows", "readthrows", "getter", "skewed"],
)
def test_d5_storage_that_fails_returns_false_and_does_not_reload(mode):
    """D5': reloadOnce returns false and does not reload when sessionStorage throws on write or read, or when the
    read-back value differs from what was written. Modes: throws (both), writethrows, readthrows, getter (the
    property itself throws), skewed (the read-back differs)."""
    got = run_node(
        """
const out = {};
try {
  out.result = mod.reloadOnce(win, ARGS.now);
} catch (e) {
  out.threw = String(e);
}
out.reloads = reloads.length;
console.log(JSON.stringify(out));
""",
        mode=mode,
    )
    assert "threw" not in got, f"reloadOnce threw under mode {mode}: {got.get('threw')}"
    assert got == {"result": False, "reloads": 0}


@needs_node
def test_d5_second_call_within_a_minute_does_not_reload():
    """D5': after reloadOnce reloads at NOW, a second call 30 s later does not reload again and returns false, so
    the page reloads once per window."""
    got = run_node(
        """
const first = mod.reloadOnce(win, ARGS.now);
const second = mod.reloadOnce(win, ARGS.now + 30000);
console.log(JSON.stringify({ first, second, reloads: reloads.length }));
"""
    )
    assert got == {"first": True, "second": False, "reloads": 1}
