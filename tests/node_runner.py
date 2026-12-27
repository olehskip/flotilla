"""Persistent Node worker for frontend TS/React unit tests.

Keeps one Node process per (cwd, TZ) alive in the pytest worker, preloads `typescript` once,
and memoizes `ts.transpileModule` output across calls so tests avoid ~1.5s Node+TS startup per call.
"""

import atexit
import json
import os
import selectors
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

WORKER_JS = r"""
const fs = require("fs");
const path = require("path");
const readline = require("readline");
const { createRequire } = require("module");
const util = require("util");

const cwd = process.cwd();
const localRequire = createRequire(path.join(cwd, "package.json"));

// Load typescript once and memoize transpileModule (pure function of source + compilerOptions).
const rawTs = localRequire("typescript");
const transpileCache = new Map();
const cachedTs = new Proxy(rawTs, {
  get(target, prop) {
    if (prop === "transpileModule") {
      return (input, options) => {
        const key = input + "\x00" + JSON.stringify(options || {});
        let cached = transpileCache.get(key);
        if (!cached) {
          cached = target.transpileModule(input, options);
          transpileCache.set(key, cached);
        }
        return { ...cached };
      };
    }
    const v = target[prop];
    return typeof v === "function" ? v.bind(target) : v;
  },
});

const wrappedRequire = (id) => {
  if (id === "typescript") return cachedTs;
  return localRequire(id);
};
Object.assign(wrappedRequire, localRequire);

class ExitError extends Error {
  constructor(code) {
    super(`process.exit(${code})`);
    this.code = code ?? 0;
  }
}

const realOut = process.stdout.write.bind(process.stdout);
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on("line", async (line) => {
  if (!line.trim()) return;
  let req;
  try {
    req = JSON.parse(line);
  } catch (e) {
    realOut(JSON.stringify({ returncode: 1, stdout: "", stderr: String(e) }) + "\n");
    return;
  }
  const out = [];
  const err = [];
  let exitCode = 0;
  let exited = false;
  const appendOut = (chunk) => { out.push(typeof chunk === "string" ? chunk : String(chunk)); return true; };
  const appendErr = (chunk) => { err.push(typeof chunk === "string" ? chunk : String(chunk)); return true; };

  const consoleProxy = Object.create(console);
  consoleProxy.log = (...a) => out.push(util.format(...a) + "\n");
  consoleProxy.info = (...a) => out.push(util.format(...a) + "\n");
  consoleProxy.warn = (...a) => err.push(util.format(...a) + "\n");
  consoleProxy.error = (...a) => err.push(util.format(...a) + "\n");

  const procProxy = new Proxy(process, {
    get(target, prop) {
      if (prop === "stdout") return { write: appendOut };
      if (prop === "stderr") return { write: appendErr };
      if (prop === "argv") return req.argv || ["node", "-e"];
      if (prop === "exit") return (code = 0) => { exitCode = code || 0; exited = true; throw new ExitError(exitCode); };
      if (prop === "exitCode") return exitCode;
      const v = target[prop];
      return typeof v === "function" ? v.bind(target) : v;
    },
    set(target, prop, value) {
      if (prop === "exitCode") { exitCode = value; return true; }
      target[prop] = value;
      return true;
    },
  });

  const mod = { exports: {} };
  try {
    const fn = new Function(
      "require", "console", "process", "module", "exports", "__filename", "__dirname",
      req.script
    );
    const res = fn(wrappedRequire, consoleProxy, procProxy, mod, mod.exports, path.join(cwd, "eval.js"), cwd);
    if (res && typeof res.then === "function") {
      await res;
    } else if (req.script.includes("async") || req.script.includes("Promise")) {
      await new Promise((r) => setImmediate(r));
      await new Promise((r) => setImmediate(r));
    }
  } catch (e) {
    if (!(e instanceof ExitError)) {
      err.push((e && e.stack) ? e.stack : String(e));
      if (exitCode === 0) exitCode = 1;
    }
  }
  realOut(JSON.stringify({ returncode: exitCode, stdout: out.join(""), stderr: err.join("") }) + "\n");
});
"""

_LOCK = threading.Lock()
_WORKERS: dict[tuple[str, str | None], subprocess.Popen] = {}
_RESPONSE_TIMEOUT_SECONDS = 60


def _get_worker(cwd: str, tz: str | None) -> subprocess.Popen:
    key = (cwd, tz)
    proc = _WORKERS.get(key)
    if proc is not None and proc.poll() is None:
        return proc
    env = dict(os.environ)
    if tz is not None:
        env["TZ"] = tz
    proc = subprocess.Popen(
        ["node", "-e", WORKER_JS],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _WORKERS[key] = proc
    return proc


def _read_response(proc: subprocess.Popen) -> dict:
    """Read one complete JSON response within the worker's deadline."""
    deadline = time.monotonic() + _RESPONSE_TIMEOUT_SECONDS
    response = bytearray()
    with selectors.DefaultSelector() as ready:
        ready.register(proc.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not ready.select(remaining):
                raise subprocess.TimeoutExpired("persistent Node worker response", _RESPONSE_TIMEOUT_SECONDS)
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise EOFError("node worker closed")
            response.extend(chunk)
            if b"\n" in chunk:
                return json.loads(response)


def _reap_worker(proc: subprocess.Popen) -> None:
    """Kill and reap the worker and close its pipes."""
    if proc.poll() is None:
        proc.kill()
    proc.wait()
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            stream.close()
        except OSError:
            pass  # a failed request may have left a broken stdin pipe


@atexit.register
def _shutdown() -> None:
    for proc in list(_WORKERS.values()):
        if proc.poll() is None:
            try:
                proc.stdin.close()
                proc.wait(2)
            except Exception:
                pass
        _reap_worker(proc)
    _WORKERS.clear()


def run_node_eval(
    script: str,
    cwd: str | Path,
    *,
    tz: str | None = None,
    argv: list[str] | None = None,
) -> SimpleNamespace:
    """Execute a Node `-e` script in a persistent worker and return a CompletedProcess-like result."""
    cwd_str = str(cwd)
    payload = json.dumps({"script": script, "argv": ["node", *(argv or [])]}) + "\n"
    with _LOCK:
        proc = _get_worker(cwd_str, tz)
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
            data = _read_response(proc)
        except subprocess.TimeoutExpired:
            _WORKERS.pop((cwd_str, tz), None)
            _reap_worker(proc)
            raise
        except Exception:
            _WORKERS.pop((cwd_str, tz), None)
            _reap_worker(proc)
            env = dict(os.environ)
            if tz is not None:
                env["TZ"] = tz
            res = subprocess.run(
                ["node", "-e", script, *(argv or [])],
                cwd=cwd_str,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            return SimpleNamespace(returncode=res.returncode, stdout=res.stdout, stderr=res.stderr)
    return SimpleNamespace(returncode=data["returncode"], stdout=data["stdout"], stderr=data["stderr"])
