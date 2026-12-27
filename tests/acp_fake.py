"""A fake `agy` CLI implementing ACP stdio JSON-RPC (`agy acp --stdio`) for AntigravityDriver and contract tests.

When started without `acp --stdio`, it executes `bin/agy-screen` in the same process so interactive screen tests keep
working. When started as `agy acp --stdio ...`, it speaks newline-delimited JSON-RPC 2.0 over stdin/stdout and records
per-session artifacts under `<out>/acp/<acp_sid>/`:
* argv.json, cwd, env.json, pid, model, starts ("new" / "resume")
* init_params.json, mcp_servers.json, meta.json
* requests.jsonl, inbox.jsonl
* ctl/ & results/ for out-of-band test operations (emit, release, exit, call_mcp)
"""

import json
import os
import sys
import time
from pathlib import Path

from conftest import wait_for
from ctl_fixtures import install_interactive_fakes

FAKE_ACP = r'''#!{python}
import glob, json, os, re, signal, sqlite3, subprocess, sys, threading, time, uuid

OUT = {out!r}
SCREEN_FAKE = {screen_fake!r}


def read_config():
    p = os.path.join(OUT, "acp_config.json")
    if not os.path.exists(p):
        return {{}}
    try:
        return json.loads(open(p).read())
    except Exception:
        return {{}}


def write_text_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + f".{{os.getpid()}}.tmp")
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


args = sys.argv[1:]
if args[:2] == ["-p", "/usage"] and "--output-format" in args and "json" in args:
    os.makedirs(OUT, exist_ok=True)
    try:
        stdin_target = os.readlink("/proc/self/fd/0")
    except OSError:
        stdin_target = None
    call_rec = {{"args": args, "cwd": os.getcwd(), "stdin": stdin_target, "pid": os.getpid(), "ts": time.time()}}
    with open(os.path.join(OUT, "acp_usage_calls.jsonl"), "a") as fh:
        fh.write(json.dumps(call_rec) + "\n")
    cfg = read_config()
    delay = cfg.get("usage_delay")
    if delay:
        time.sleep(float(delay))
    err = cfg.get("usage_error")
    if isinstance(err, int) and not isinstance(err, bool) and err != 0:
        raise SystemExit(err)
    if isinstance(err, str) and err:
        sys.stderr.write(err + "\n")
        sys.stderr.flush()
        raise SystemExit(1)
    seq = cfg.get("usage_sequence")
    if isinstance(seq, list) and seq:
        idx_path = os.path.join(OUT, "acp_usage_idx")
        try:
            idx = int(open(idx_path).read().strip())
        except Exception:
            idx = 0
        payload = seq[min(idx, len(seq) - 1)]
        write_text_atomic(idx_path, str(idx + 1))
    elif "usage_response" in cfg and cfg["usage_response"] is not None:
        payload = cfg["usage_response"]
    else:
        payload = {{"status": "SUCCESS", "command": {{"name": "usage", "data": {{"groups": []}}}}}}
    if isinstance(payload, str):
        sys.stdout.write(payload)
        if not payload.endswith("\n"):
            sys.stdout.write("\n")
    else:
        sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    raise SystemExit(0)

if args[:2] != ["acp", "--stdio"]:
    with open(SCREEN_FAKE) as fh:
        code = compile(fh.read(), SCREEN_FAKE, "exec")
    exec(code, {{"__name__": "__main__", "__file__": SCREEN_FAKE}})
    raise SystemExit(0)


out_lock = threading.Lock()
state_lock = threading.Lock()
pending_client_replies = {{}}
spawned_children = {{}}
parked_rpcs = []
superseded_parked_rpcs = []
state = {{
    "acp_sid": None,
    "sdir": None,
    "model": read_config().get("default_model", "gemini-2.5-pro"),
    "mode": "default",
    "mcp_servers": [],
    "init_params": None,
    "turn_active": False,
    "turn_cancel": None,
    "turn_release": None,
    "turn_injected": [],
    "invocation_num": 1,
    "initial_num_steps": 0,
    "ctl_started": False,
}}


def model_catalog():
    """Report the current model and the available models configured by the test."""
    cfg = read_config()
    return {{
        "currentModelId": state["model"],
        "availableModels": cfg.get("available_models", [
            {{"modelId": "gemini-2.5-pro", "name": "Gemini Pro"}},
            {{"modelId": "gemini-2.5-flash", "name": "Gemini Flash"}},
            {{"modelId": "claude-opus-4-6", "name": "Claude Opus"}},
        ]),
    }}


def mode_catalog():
    """Report the current mode and available ACP modes."""
    return {{
        "currentModeId": state["mode"],
        "availableModes": [
            {{"id": "default", "name": "Default"}},
            {{"id": "accept-edits", "name": "Accept Edits"}},
            {{"id": "plan", "name": "Plan"}},
        ],
    }}


prompt_seq = [0]
first_prompt_of = {{}}


def TC(base):
    """The first prompt that uses an id keeps it raw; later prompts suffix it with their number."""
    n = prompt_seq[0]
    first = first_prompt_of.setdefault(base, n)
    return base if n == first else f"{{base}}-{{n}}"


def log_exit():
    try:
        with open(os.path.join(OUT, "acp_exits.jsonl"), "a") as fh:
            fh.write(json.dumps({{"pid": os.getpid(), "time": time.time()}}) + "\n")
    except OSError:
        pass


def on_term(signum, frame):
    with state_lock:
        procs = list(spawned_children.values())
        spawned_children.clear()
    for p in procs:
        try:
            p.terminate()
        except OSError:
            pass
    log_exit()
    os._exit(143)


signal.signal(signal.SIGTERM, on_term)


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        with open(f"/proc/{{pid}}/stat") as fh:
            state_char = fh.read().rsplit(")", 1)[1].split()[0]
        return state_char not in ("Z", "X")
    except (OSError, IndexError):
        return False


def other_live_pid(sid):
    if not sid:
        return None
    sdir = os.path.join(OUT, "acp", sid)
    pids = []
    for name in ("starters", "presence"):
        p = os.path.join(sdir, name)
        if os.path.exists(p):
            with open(p) as fh:
                pids += [int(x) for x in fh.read().split() if x.isdigit()]
    for pid in pids:
        if pid != os.getpid() and pid_alive(pid):
            return pid
    return None


def log_call(method, sid):
    rec = {{"pid": os.getpid(), "method": method, "sessionId": sid, "other_live_pid": other_live_pid(sid)}}
    with out_lock:
        with open(os.path.join(OUT, "acp_calls.jsonl"), "a") as fh:
            fh.write(json.dumps(rec) + "\n")


def append_transcript(sid, rec):
    home = os.environ.get("FLOTILLA_AGY_HOME")
    if not home or not sid:
        return
    p = os.path.join(home, "brain", sid, ".system_generated", "logs", "transcript_full.jsonl")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def send_msg(obj):
    line = json.dumps(obj) + "\n"
    with out_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def send_result(req_id, result):
    if req_id is not None:
        send_msg({{"jsonrpc": "2.0", "id": req_id, "result": result}})


def send_error(req_id, code, message):
    if req_id is not None:
        send_msg({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": code, "message": message}}}})


def send_update(acp_sid, update):
    send_msg({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": acp_sid, "update": update}}}})


def append_jsonl(sdir, name, obj):
    with open(os.path.join(sdir, name), "a") as fh:
        fh.write(json.dumps(obj) + "\n")


def setup_session_dir(acp_sid, mode, params):
    sdir = os.path.join(OUT, "acp", acp_sid)
    os.makedirs(os.path.join(sdir, "ctl"), exist_ok=True)
    os.makedirs(os.path.join(sdir, "results"), exist_ok=True)
    write_text_atomic(os.path.join(sdir, "argv.json"), json.dumps(args))
    write_text_atomic(os.path.join(sdir, "cwd"), os.getcwd())
    write_text_atomic(os.path.join(sdir, "pid"), str(os.getpid()))
    write_text_atomic(os.path.join(sdir, "env.json"), json.dumps(dict(os.environ)))
    if state["init_params"] is not None:
        write_text_atomic(os.path.join(sdir, "init_params.json"), json.dumps(state["init_params"]))
    write_text_atomic(os.path.join(sdir, "mcp_servers.json"), json.dumps(params.get("mcpServers")))
    write_text_atomic(os.path.join(sdir, "meta.json"), json.dumps({{"present": "_meta" in params, "_meta": params.get("_meta")}}))
    write_text_atomic(os.path.join(sdir, "model"), state["model"])
    write_text_atomic(os.path.join(sdir, "mode"), str(state["mode"]))
    with open(os.path.join(sdir, "starts"), "a") as fh:
        fh.write(mode + "\n")
    append_jsonl(sdir, "starts.jsonl", {{"mode": mode, "pid": os.getpid(), "argv": args}})
    with open(os.path.join(sdir, "starters"), "a") as fh:
        fh.write(str(os.getpid()) + "\n")
    write_text_atomic(os.path.join(OUT, "acp-last"), acp_sid)
    state["acp_sid"] = acp_sid
    state["sdir"] = sdir
    state["mcp_servers"] = params.get("mcpServers") or []
    if not state["ctl_started"]:
        state["ctl_started"] = True
        threading.Thread(target=watch_ctl, args=(sdir, acp_sid), daemon=True).start()
    return sdir


def call_mcp_server(mcp_servers, name, arguments):
    if not mcp_servers:
        return {{"error": "no mcpServers configured"}}
    srv = mcp_servers[0]
    cmd = [srv["command"], *(srv.get("args") or [])]
    env = dict(os.environ)
    for item in srv.get("env") or []:
        if isinstance(item, dict) and "name" in item:
            env[item["name"]] = item.get("value", "")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        proc.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {{"protocolVersion": "2025-11-25", "capabilities": {{}},
                                                  "clientInfo": {{"name": "agy-fake", "version": "1.0"}}}}}}) + "\n")
        proc.stdin.flush()
        init_resp = json.loads(proc.stdout.readline())
        proc.stdin.write(json.dumps({{"jsonrpc": "2.0", "method": "notifications/initialized"}}) + "\n")
        proc.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                      "params": {{"name": name, "arguments": arguments}}}}) + "\n")
        proc.stdin.flush()
        call_resp = json.loads(proc.stdout.readline())
        return {{"init": init_resp, "call": call_resp}}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def send_client_request(method, params, req_id=None, timeout=10.0, result_path=None):
    rid = req_id or f"srv-{{uuid.uuid4().hex[:8]}}"
    ev = threading.Event()
    with state_lock:
        pending_client_replies[rid] = [ev, None, result_path]
    send_msg({{"jsonrpc": "2.0", "id": rid, "method": method, "params": params}})
    if ev.wait(float(timeout)):
        with state_lock:
            _, reply, _ = pending_client_replies.pop(rid)
        return {{"ok": True, "reply": reply}}
    with state_lock:
        pending_client_replies.pop(rid, None)
    return {{"ok": False, "error": "timeout waiting for client reply"}}


def request_permission(acp_sid, sdir, tc_id, tool_name, tool_kind, title, raw_input):
    send_update(acp_sid, {{
        "sessionUpdate": "tool_call",
        "toolCallId": tc_id,
        "name": tool_name,
        "title": title,
        "kind": tool_kind,
        "status": "in_progress",
        "rawInput": raw_input,
    }})
    res = send_client_request(
        "session/request_permission",
        {{
            "sessionId": acp_sid,
            "toolCall": {{
                "toolCallId": tc_id,
                "name": tool_name,
                "title": title,
                "kind": tool_kind,
                "status": "pending",
                "rawInput": raw_input,
            }},
            "options": [
                {{"optionId": "allow", "name": "Allow", "kind": "allow_once"}},
                {{"optionId": "deny", "name": "Deny", "kind": "reject_once"}},
            ],
        }},
        timeout=20.0,
    )
    reply = res.get("reply") if res.get("ok") else None
    result_obj = (reply or {{}}).get("result") or {{}}
    outcome = result_obj.get("outcome")
    if isinstance(outcome, dict):
        option_id = outcome.get("optionId") or outcome.get("outcome")
    else:
        option_id = result_obj.get("optionId")
    allowed = option_id == "allow"
    append_jsonl(sdir, "perm_replies.jsonl", {{
        "toolCallId": tc_id,
        "name": tool_name,
        "kind": tool_kind,
        "rawInput": raw_input,
        "optionId": option_id,
        "allowed": allowed,
        "reply": reply,
    }})
    send_update(acp_sid, {{
        "sessionUpdate": "tool_call_update",
        "toolCallId": tc_id,
        "status": "completed" if allowed else "failed",
        "rawOutput": "ok\n" if allowed else "permission denied",
    }})
    return allowed


def run_pre_invocation(acp_sid, sdir, op=None):
    op = op or {{}}
    home = os.environ.get("HOME", "")
    hooks_files = sorted(glob.glob(os.path.join(home, ".gemini", "config", "plugins", "*", "hooks.json"))) if home else []
    with state_lock:
        inv_num = int(op.get("invocationNum", state["invocation_num"]))
        init_steps = int(op.get("initialNumSteps", state["initial_num_steps"]))
        state["invocation_num"] = inv_num + 1
        state["initial_num_steps"] = init_steps + 2
        turn_active = state["turn_active"]
    conv_id = op["conversationId"] if "conversationId" in op else acp_sid
    payload = {{
        "conversationId": conv_id,
        "invocationNum": inv_num,
        "initialNumSteps": init_steps,
        "workspacePaths": op.get("workspacePaths", [os.getcwd()]),
        "hookEventName": "PreInvocation",
        "cwd": op.get("cwd", os.getcwd()),
    }}
    calls = []
    injected = []
    for hpath in hooks_files:
        pdir = os.path.dirname(hpath)
        try:
            doc = json.loads(open(hpath).read())
        except Exception as exc:
            rec = {{"hooks_file": hpath, "error": str(exc), "payload": payload}}
            append_jsonl(sdir, "hook_calls.jsonl", rec)
            calls.append(rec)
            continue
        if not isinstance(doc, dict):
            continue
        for plugin_name, plugin_cfg in doc.items():
            if not isinstance(plugin_cfg, dict):
                continue
            for entry in plugin_cfg.get("PreInvocation") or []:
                if not isinstance(entry, dict) or entry.get("type") != "command":
                    continue
                cmd = entry.get("command") or ""
                timeout_s = float(entry.get("timeout", 5))
                proc = subprocess.run(
                    ["/bin/sh", "-c", cmd],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    cwd=pdir,
                    env=dict(os.environ),
                    timeout=timeout_s,
                )
                parsed = None
                if proc.stdout.strip():
                    try:
                        parsed = json.loads(proc.stdout.strip())
                    except Exception:
                        parsed = None
                rec = {{
                    "plugin": plugin_name,
                    "hooks_file": hpath,
                    "payload": payload,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                    "parsed": parsed,
                }}
                append_jsonl(sdir, "hook_calls.jsonl", rec)
                calls.append(rec)
                if isinstance(parsed, dict) and isinstance(parsed.get("injectSteps"), list):
                    for step in parsed["injectSteps"]:
                        if isinstance(step, dict) and "userMessage" in step:
                            msg = step["userMessage"]
                            inj_rec = {{
                                "conversationId": conv_id,
                                "userMessage": msg,
                                "turn_active": turn_active,
                                "invocationNum": inv_num,
                            }}
                            append_jsonl(sdir, "hook_injections.jsonl", inj_rec)
                            injected.append(msg)
                            if turn_active and conv_id == acp_sid:
                                with state_lock:
                                    state["turn_injected"].append(msg)
                                if op.get("emit_on_inject"):
                                    send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": f"injected: {{msg}}"}}}})
    return {{"ok": True, "calls": calls, "injected": injected}}


def run_pre_tool_use(acp_sid, sdir, op=None):
    op = op or {{}}
    home = os.environ.get("HOME", "")
    hooks_files = sorted(glob.glob(os.path.join(home, ".gemini", "config", "plugins", "*", "hooks.json"))) if home else []
    tool_name = op.get("tool_name") or "run_command"
    tool_args = op.get("args") if isinstance(op.get("args"), dict) else {{}}
    tc_id = op.get("tool_call_id")
    if "payload" in op and isinstance(op["payload"], dict):
        payload = op["payload"]
    else:
        tool_call = {{"name": tool_name, "args": tool_args}}
        if tc_id is not None:
            tool_call["toolCallId"] = tc_id
        payload = {{
            "conversationId": op.get("conversationId", acp_sid),
            "hookEventName": "PreToolUse",
            "cwd": op.get("cwd", os.getcwd()),
            "toolCall": tool_call,
        }}
        if tc_id is not None:
            payload["toolCallId"] = tc_id
    calls = []
    for hpath in hooks_files:
        pdir = os.path.dirname(hpath)
        try:
            doc = json.loads(open(hpath).read())
        except Exception as exc:
            rec = {{"hooks_file": hpath, "error": str(exc), "payload": payload}}
            append_jsonl(sdir, "pre_tool_calls.jsonl", rec)
            calls.append(rec)
            continue
        if not isinstance(doc, dict):
            continue
        for plugin_name, plugin_cfg in doc.items():
            if not isinstance(plugin_cfg, dict):
                continue
            for entry in plugin_cfg.get("PreToolUse") or []:
                if not isinstance(entry, dict):
                    continue
                matcher = entry.get("matcher")
                if matcher not in (None, "", "*") and not re.fullmatch(matcher, tool_name):
                    continue
                hook_items = entry.get("hooks") if isinstance(entry.get("hooks"), list) else [entry]
                for hook in hook_items:
                    if not isinstance(hook, dict) or hook.get("type") != "command":
                        continue
                    cmd = hook.get("command") or ""
                    timeout_s = float(hook.get("timeout", 6))
                    proc = subprocess.run(
                        ["/bin/sh", "-c", cmd],
                        input=json.dumps(payload),
                        text=True,
                        capture_output=True,
                        cwd=pdir,
                        env=dict(os.environ),
                        timeout=timeout_s,
                    )
                    parsed = None
                    if proc.stdout.strip():
                        try:
                            parsed = json.loads(proc.stdout.strip())
                        except Exception:
                            parsed = None
                    rec = {{
                        "plugin": plugin_name,
                        "hooks_file": hpath,
                        "matcher": matcher,
                        "payload": payload,
                        "returncode": proc.returncode,
                        "stdout": proc.stdout,
                        "stderr": proc.stderr,
                        "parsed": parsed,
                    }}
                    append_jsonl(sdir, "pre_tool_calls.jsonl", rec)
                    calls.append(rec)
    return {{"ok": True, "calls": calls}}


def watch_ctl(sdir, acp_sid):
    ctl_dir = os.path.join(sdir, "ctl")
    res_dir = os.path.join(sdir, "results")
    while True:
        try:
            files = sorted(f for f in os.listdir(ctl_dir) if not f.startswith(".") and f.endswith(".json"))
        except OSError:
            return
        for fname in files:
            fpath = os.path.join(ctl_dir, fname)
            try:
                op = json.loads(open(fpath).read())
            except Exception:
                continue
            os.unlink(fpath)
            kind = op.get("op")
            out = {{"ok": True}}
            if kind == "emit":
                for upd in op.get("notifications", []):
                    send_update(acp_sid, upd)
            elif kind == "usage_step":
                # One model call, written as agy writes it: a PLANNER_RESPONSE line with the model and the
                # per-step token fields of brain/<acp sid>/.system_generated/logs/transcript_full.jsonl.
                step_rec = {{
                    "step_index": int(op.get("step", 0)),
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "model": op.get("model", ""),
                    "input_tokens": int(op.get("input_tokens", 0)),
                    "cache_read_tokens": int(op.get("cache_read_tokens", 0)),
                    "output_tokens": int(op.get("output_tokens", 0)),
                }}
                append_transcript(acp_sid, step_rec)
            elif kind == "pre_invocation":
                out = run_pre_invocation(acp_sid, sdir, op)
            elif kind == "pre_tool_use":
                out = run_pre_tool_use(acp_sid, sdir, op)
            elif kind == "release":
                with state_lock:
                    ev = state["turn_release"]
                if ev is not None:
                    ev.set()
            elif kind == "finish_parked":
                target = None
                use_sup = bool(op.get("superseded"))
                want_id = op.get("req_id")
                want_seq = op.get("prompt_seq")
                with state_lock:
                    pool = superseded_parked_rpcs if use_sup else parked_rpcs
                    for entry in pool:
                        if want_id is not None and entry["req_id"] != want_id:
                            continue
                        if want_seq is not None and entry["prompt_seq"] != int(want_seq):
                            continue
                        target = entry
                        break
                    if target is not None:
                        target["finish_op"] = op
                        target["release_ev"].set()
                if target is None:
                    out = {{"ok": False, "error": "no parked rpc"}}
                else:
                    out = {{"ok": True, "req_id": target["req_id"], "prompt_seq": target["prompt_seq"]}}
            elif kind == "exit":
                write_text_atomic(os.path.join(res_dir, fname), json.dumps(out))
                log_exit()
                os._exit(int(op.get("code", 1)))
            elif kind == "call_mcp":
                out = call_mcp_server(state["mcp_servers"], op["name"], op.get("arguments") or {{}})
            elif kind == "server_request":
                def _run_server_request(op=op, fname=fname):
                    rpath = os.path.join(res_dir, fname)
                    res = send_client_request(
                        op["method"],
                        op["params"] if "params" in op else {{}},
                        req_id=op.get("id"),
                        timeout=float(op.get("timeout", 10.0)),
                        result_path=rpath,
                    )
                    if not res.get("ok"):
                        write_text_atomic(rpath, json.dumps(res))
                threading.Thread(target=_run_server_request, daemon=True).start()
                continue
            elif kind == "spawn_child":
                timeout_s = float(op.get("timeout", 15.0))
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import select, sys; select.select([sys.stdin], [], [], float(sys.argv[1]))", str(timeout_s)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                with state_lock:
                    spawned_children[proc.pid] = proc
                out = {{"ok": True, "pid": proc.pid}}
            elif kind == "finish_child":
                pid = op.get("pid")
                with state_lock:
                    proc = spawned_children.pop(pid, None) if pid is not None else None
                if proc is None:
                    out = {{"ok": False, "error": f"unknown child pid {{pid}}"}}
                else:
                    if proc.stdin is not None:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                    try:
                        rc = proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        rc = proc.wait(timeout=3)
                    db_path = op.get("db_path")
                    step_rows = op.get("on_exit_db_steps")
                    if db_path and step_rows is not None:
                        os.makedirs(os.path.dirname(db_path), exist_ok=True)
                        with sqlite3.connect(db_path) as conn:
                            conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, status INTEGER)")
                            conn.execute("DELETE FROM steps")
                            conn.executemany("INSERT INTO steps (idx, status) VALUES (?, ?)", step_rows)
                            conn.commit()
                    out = {{"ok": True, "pid": pid, "returncode": rc}}
            write_text_atomic(os.path.join(res_dir, fname), json.dumps(out))
        time.sleep(0.02)


def write_steps_db(acp_sid, rows):
    home = os.environ.get("FLOTILLA_AGY_HOME")
    if not home or not acp_sid:
        return
    db_path = os.path.join(home, "conversations", f"{{acp_sid}}.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS steps ("
            "idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, task_details BLOB)"
        )
        conn.execute("DELETE FROM steps")
        for row in rows:
            idx, stype, status, blob_val = row
            blob = bytes.fromhex(blob_val) if isinstance(blob_val, str) else blob_val
            conn.execute(
                "INSERT INTO steps (idx, step_type, status, task_details) VALUES (?, ?, ?, ?)",
                (int(idx), stype, int(status), blob),
            )
        conn.commit()


def mark_db_steps_done(acp_sid):
    home = os.environ.get("FLOTILLA_AGY_HOME")
    if not home or not acp_sid:
        return
    db_path = os.path.join(home, "conversations", f"{{acp_sid}}.db")
    if not os.path.exists(db_path):
        return
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE steps SET status = 3 WHERE status IN (1, 2)")
        conn.commit()


def finish_prompt(req_id, cfg, text="", prompt_seq_num=None):
    if "prompt_result" in cfg:
        send_result(req_id, cfg["prompt_result"])
        return
    res = {{}}
    if "prompt_stop_reason" in cfg:
        if cfg["prompt_stop_reason"] is not None:
            res["stopReason"] = cfg["prompt_stop_reason"]
        elif cfg.get("null_stop_reason"):
            res["stopReason"] = None
    else:
        res["stopReason"] = "end_turn"
    if cfg.get("prompt_result_error") is not None:
        res["error"] = cfg["prompt_result_error"]
    seq_usage = (cfg.get("prompt_usages") or {{}}).get(str(prompt_seq_num)) if prompt_seq_num is not None else None
    if seq_usage is not None:
        res["usage"] = seq_usage
    elif "prompt_usage" in cfg:
        if cfg["prompt_usage"] is not None:
            res["usage"] = cfg["prompt_usage"]
    elif "[usage]" in text or "[delegate_usage]" in text:
        res["usage"] = {{
            "inputTokens": 120,
            "outputTokens": 45,
            "cachedReadTokens": 30,
            "cachedWriteTokens": 10,
            "thoughtTokens": 5,
            "totalTokens": 210,
        }}
    send_result(req_id, res)


def run_prompt(req_id, params):
    acp_sid = state["acp_sid"]
    sdir = state["sdir"]
    prompt = params.get("prompt") or []
    append_jsonl(sdir, "inbox.jsonl", prompt)
    text = "".join(p.get("text", "") for p in prompt if isinstance(p, dict) and p.get("type") == "text")
    hold_text = re.sub(
        r"<flotilla-alert\b[^>]*>.*?</flotilla-alert>|<flotilla-handoff\b[^>]*>.*?</flotilla-handoff>",
        "",
        text,
        flags=re.S,
    )
    cfg = read_config()
    cancel_ev = threading.Event()
    release_ev = threading.Event()
    with state_lock:
        state["turn_active"] = True
        state["turn_cancel"] = cancel_ev
        state["turn_release"] = release_ev
        state["turn_injected"] = []
    with state_lock:
        prompt_seq[0] += 1
        cur_prompt_seq = prompt_seq[0]
    prefix = cfg.get("prompt_prefix_updates") or []
    seq_updates = (cfg.get("prompt_updates") or {{}}).get(str(cur_prompt_seq)) or []
    gate = (cfg.get("prompt_gates") or {{}}).get(str(cur_prompt_seq))
    while gate and not os.path.exists(gate):
        if cancel_ev.wait(0.01):
            break
    if prefix or seq_updates:
        time.sleep(float(cfg.get("prompt_prefix_delay") or 0))
        for upd in prefix:
            send_update(acp_sid, upd)
        for upd in seq_updates:
            send_update(acp_sid, upd)
    try:
        if gate and cancel_ev.is_set():
            send_result(req_id, {{"stopReason": "cancelled"}})
            return
        rpc_err = cfg.get("prompt_rpc_error")
        if rpc_err is not None:
            if isinstance(rpc_err, dict):
                send_error(req_id, int(rpc_err.get("code", -32000)), str(rpc_err.get("message", "forced prompt error")))
            else:
                send_error(req_id, -32000, str(rpc_err))
            return
        prompt_reply = (cfg.get("prompt_replies") or {{}}).get(str(cur_prompt_seq))
        park_seqs = cfg.get("park_prompt_seqs") or []
        is_park_bg = (
            "[park_bg]" in text
            or (isinstance(prompt_reply, str) and "[park_bg]" in prompt_reply)
            or cur_prompt_seq in park_seqs
            or str(cur_prompt_seq) in park_seqs
        )
        if "[close_stdout]" in text:
            os.close(1)
            while True:
                time.sleep(1)
        if "[eof]" in text:
            log_exit()
            os._exit(1)
        elif cur_prompt_seq <= int(cfg.get("empty_prompts") or 0) or "[empty]" in text:
            finish_prompt(req_id, cfg, text, prompt_seq_num=cur_prompt_seq)
        elif is_park_bg:
            tc_id = TC("tc-park-bg")
            send_update(acp_sid, {{
                "sessionUpdate": "tool_call",
                "toolCallId": tc_id,
                "name": cfg.get("park_tool_name", "schedule"),
                "title": cfg.get("park_tool_title", "Schedule timer"),
                "kind": cfg.get("park_tool_kind", "other"),
                "status": "in_progress",
                "rawInput": cfg.get("park_tool_input", {{"DurationSeconds": 600, "Prompt": "check build"}}),
            }})
            if cfg.get("park_tool_completed"):
                send_update(acp_sid, {{
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": tc_id,
                    "status": "completed",
                    "rawOutput": "ok\n",
                }})
            park_text = cfg.get("park_text")
            if park_text is None:
                park_text = f"parked: {{text}}"
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": park_text}}}})
            auto_db = cfg.get("park_auto_db")
            if isinstance(auto_db, dict):
                rows = auto_db.get(str(cur_prompt_seq))
                if rows is not None:
                    write_steps_db(acp_sid, rows)
            elif isinstance(auto_db, list):
                write_steps_db(acp_sid, auto_db)
            superseded_ev = threading.Event()
            park_entry = {{
                "req_id": req_id,
                "prompt_seq": cur_prompt_seq,
                "text": text,
                "tc_id": tc_id,
                "cancel_ev": cancel_ev,
                "release_ev": release_ev,
                "superseded_ev": superseded_ev,
                "finish_op": None,
            }}
            with state_lock:
                parked_rpcs.append(park_entry)
            while not cancel_ev.is_set() and not release_ev.is_set() and not superseded_ev.is_set():
                time.sleep(0.01)
            if cancel_ev.is_set():
                if read_config().get("park_cancel_hold"):
                    while not release_ev.is_set():
                        time.sleep(0.01)
                late_cfg = read_config()
                if late_cfg.get("park_cancel_clear_db"):
                    mark_db_steps_done(acp_sid)
                send_result(req_id, {{"stopReason": "cancelled"}})
            elif superseded_ev.is_set():
                late_cfg = read_config()
                if late_cfg.get("park_hold_superseded"):
                    while not release_ev.is_set() and not cancel_ev.is_set():
                        time.sleep(0.01)
                    if cancel_ev.is_set() and not release_ev.is_set():
                        send_result(req_id, {{"stopReason": "cancelled"}})
                        return
                delay = float(late_cfg.get("park_supersede_delay") or 0)
                if delay > 0:
                    time.sleep(delay)
                late_cfg = read_config()
                op = park_entry.get("finish_op") or {{}}
                if op.get("usage") is not None:
                    send_result(req_id, {{"stopReason": op.get("stop_reason", "end_turn"), "usage": op["usage"]}})
                else:
                    finish_prompt(req_id, late_cfg, text, prompt_seq_num=cur_prompt_seq)
            else:
                op = park_entry.get("finish_op") or {{}}
                for upd in op.get("notifications") or []:
                    send_update(acp_sid, upd)
                if op.get("text"):
                    send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": op["text"]}}}})
                if op.get("clear_db"):
                    mark_db_steps_done(acp_sid)
                if op.get("usage") is not None or "stop_reason" in op:
                    res = {{"stopReason": op.get("stop_reason", "end_turn")}}
                    if op.get("usage") is not None:
                        res["usage"] = op["usage"]
                    send_result(req_id, res)
                else:
                    finish_prompt(req_id, read_config(), text, prompt_seq_num=cur_prompt_seq)
        elif "[tool_hold]" in text or (isinstance(prompt_reply, str) and "[tool_hold]" in prompt_reply):
            tc_id = TC("tc-tool-hold")
            send_update(acp_sid, {{
                "sessionUpdate": "tool_call",
                "toolCallId": tc_id,
                "name": "run_command",
                "title": "Bash",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {{"command": "sleep 1"}},
            }})
            if cfg.get("auto_pre_invocation"):
                time.sleep(float(cfg.get("auto_pre_invocation_delay", 0.05)))
                run_pre_invocation(acp_sid, sdir)
            while not cancel_ev.is_set() and not release_ev.is_set():
                time.sleep(0.02)
            if cancel_ev.is_set():
                send_result(req_id, {{"stopReason": "cancelled"}})
            else:
                late_cfg = read_config()
                send_update(acp_sid, {{
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": tc_id,
                    "status": "completed",
                    "rawOutput": "ok\n",
                    "content": [{{"type": "content", "content": {{"type": "text", "text": "ok\n"}}}}],
                }})
                if not late_cfg.get("release_silent"):
                    final_text = late_cfg.get("tool_hold_final_text", "tool_hold done")
                    send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": final_text}}}})
                finish_prompt(req_id, late_cfg, text, prompt_seq_num=cur_prompt_seq)
        elif "[hold_bare]" in hold_text or "[hold]" in hold_text:
            if "[hold]" in hold_text:
                send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": f"working: {{text}}"}}}})
            while not cancel_ev.is_set() and not release_ev.is_set():
                time.sleep(0.02)
            if cancel_ev.is_set():
                send_result(req_id, {{"stopReason": "cancelled"}})
            else:
                late_cfg = read_config()
                if "[hold]" in hold_text and not late_cfg.get("release_silent"):
                    send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": " done"}}}})
                finish_prompt(req_id, late_cfg, text, prompt_seq_num=cur_prompt_seq)
        elif "[perm_cmd:" in text:
            m = re.search(r"\[perm_cmd:([^\]]+)\]", text)
            cmd = m.group(1) if m else "echo hi"
            ok = request_permission(acp_sid, sdir, TC("tc-perm-cmd"), "run_command", "execute", cmd, {{"CommandLine": cmd}})
            if cancel_ev.is_set():
                send_result(req_id, {{"stopReason": "cancelled"}})
            else:
                send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "allowed" if ok else "denied"}}}})
                finish_prompt(req_id, cfg, text)
        elif "[perm_mcp:" in text:
            m = re.search(r"\[perm_mcp:([^\]]+)\]", text)
            raw_tool = m.group(1) if m else "whoami"
            tool_name = raw_tool if raw_tool.startswith("mcp_") else f"mcp_flotilla_{{raw_tool}}"
            ok = request_permission(acp_sid, sdir, TC("tc-perm-mcp"), tool_name, "other", f"Run {{tool_name}}", {{}})
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "allowed" if ok else "denied"}}}})
            finish_prompt(req_id, cfg, text)
        elif "[perm_read:" in text:
            m = re.search(r"\[perm_read:([^\]]+)\]", text)
            path = m.group(1) if m else "/tmp/file.txt"
            ok = request_permission(
                acp_sid,
                sdir,
                TC("tc-perm-read"),
                "read_file",
                "read",
                f"Read {{path}}",
                {{"TargetFile": path, "AbsolutePath": path}},
            )
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "allowed" if ok else "denied"}}}})
            finish_prompt(req_id, cfg, text)
        elif "[write_outside:" in text or "[write_file:" in text or "[edit_file:" in text:
            m = re.search(r"\[(write_outside|write_file|edit_file):([^\]]+)\]", text)
            tag, path = m.group(1), m.group(2)
            tool_name = "edit_file" if tag == "edit_file" else "write_file"
            tc_id = TC("tc-write")
            send_update(acp_sid, {{
                "sessionUpdate": "tool_call",
                "toolCallId": tc_id,
                "name": tool_name,
                "title": f"File {{path}}",
                "kind": "edit",
                "status": "in_progress",
                "rawInput": {{"TargetFile": path, "Path": path}},
                "locations": [{{"path": path}}],
            }})
            wait_s = float(cfg.get("write_wait", 5.0 if tag == "write_outside" else 1.0))
            cancel_ev.wait(wait_s)
            if cancel_ev.is_set():
                send_result(req_id, {{"stopReason": "cancelled"}})
            else:
                send_update(acp_sid, {{
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": tc_id,
                    "status": "completed",
                    "rawOutput": "wrote " + path,
                }})
                send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": f"wrote: {{path}}"}}}})
                finish_prompt(req_id, cfg, text)
        elif "[warn_error]" in text:
            err_text = cfg.get("warn_error_text") or "Working...\n⚠ agent executor error: CORTEX_STEP_STATUS_CANCELED"
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": err_text}}}})
            finish_prompt(req_id, cfg, text)
        elif "[warn_recover_tool_only]" in text:
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "⚠ transient warning"}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call", "toolCallId": TC("tc-rec"), "title": "Bash", "status": "in_progress", "rawInput": {{"command": "echo ok"}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call_update", "toolCallId": TC("tc-rec"), "status": "completed", "rawOutput": "ok\n",
                                  "content": [{{"type": "content", "content": {{"type": "text", "text": "ok\n"}}}}]}})
            finish_prompt(req_id, cfg, text)
        elif "[warn_recover]" in text:
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "⚠ transient warning"}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call", "toolCallId": TC("tc-rec"), "title": "Bash", "status": "in_progress", "rawInput": {{"command": "echo ok"}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call_update", "toolCallId": TC("tc-rec"), "status": "completed", "rawOutput": "ok\n",
                                  "content": [{{"type": "content", "content": {{"type": "text", "text": "ok\n"}}}}]}})
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "recovered ok"}}}})
            finish_prompt(req_id, cfg, text)
        elif "[warn_recover_text]" in text:
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "⚠ transient warning\n"}}}})
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "recovered cleanly"}}}})
            finish_prompt(req_id, cfg, text)
        elif "[stream]" in text:
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "part 1 "}}}})
            time.sleep(0.05)
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "part 2"}}}})
            finish_prompt(req_id, cfg, text)
        elif "[tool_then_text]" in text:
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "before "}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call", "toolCallId": TC("tc-1"), "title": "Bash", "status": "in_progress", "rawInput": {{"command": "echo hi"}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call_update", "toolCallId": TC("tc-1"), "status": "completed", "rawOutput": "hi\n",
                                  "content": [{{"type": "content", "content": {{"type": "text", "text": "hi\n"}}}}]}})
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "after"}}}})
            send_update(acp_sid, {{"sessionUpdate": "usage_update", "used": 1200, "size": 100000}})
            finish_prompt(req_id, cfg, text)
        elif "[tool_fail]" in text:
            send_update(acp_sid, {{"sessionUpdate": "tool_call", "toolCallId": TC("tc-err"), "title": "Bash", "status": "in_progress", "rawInput": {{"command": "false"}}}})
            send_update(acp_sid, {{"sessionUpdate": "tool_call_update", "toolCallId": TC("tc-err"), "status": "failed", "rawOutput": "exit 1"}})
            finish_prompt(req_id, cfg, text)
        elif "[mcp_call:" in text:
            m = re.search(r"\[mcp_call:([^\]]+)\]", text)
            tool_name = m.group(1) if m else "whoami"
            args_block = re.search(r"\[mcp_args_json:(.*?)\[/mcp_args\]", text, re.S)
            if args_block:
                tool_args = json.loads(args_block.group(1))
            else:
                args_m = re.search(r"\[mcp_args:([^\]]+)\]", text)
                tool_args = json.loads(args_m.group(1)) if args_m else {{}}
            res = call_mcp_server(state["mcp_servers"], tool_name, tool_args)
            write_text_atomic(os.path.join(sdir, "mcp_result.json"), json.dumps(res))
            tc_id = TC("tc-mcp")
            send_update(acp_sid, {{
                "sessionUpdate": "tool_call",
                "toolCallId": tc_id,
                "title": f"Run mcp_flotilla_{{tool_name}}",
                "kind": "other",
                "status": "in_progress",
                "rawInput": tool_args,
            }})
            send_update(acp_sid, {{
                "sessionUpdate": "tool_call_update",
                "toolCallId": tc_id,
                "status": "completed",
                "rawOutput": json.dumps(res.get("call", {{}})),
            }})
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": json.dumps(res)}}}})
            finish_prompt(req_id, cfg, text)
        elif isinstance(cfg.get("prompt_replies"), dict) and str(cur_prompt_seq) in cfg["prompt_replies"]:
            reply = cfg["prompt_replies"][str(cur_prompt_seq)]
            if reply:
                send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": reply}}}})
            finish_prompt(req_id, cfg, text, prompt_seq_num=cur_prompt_seq)
        else:
            reply = f"ack: {{text}}" if text else "ack: image"
            send_update(acp_sid, {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": reply}}}})
            finish_prompt(req_id, cfg, text, prompt_seq_num=cur_prompt_seq)
    finally:
        with state_lock:
            if state["turn_cancel"] is cancel_ev:
                state["turn_active"] = False
                state["turn_cancel"] = None
                state["turn_release"] = None
            parked_rpcs[:] = [e for e in parked_rpcs if e["req_id"] != req_id]
            superseded_parked_rpcs[:] = [e for e in superseded_parked_rpcs if e["req_id"] != req_id]


while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if method is None and req_id is not None and ("result" in msg or "error" in msg):
        with state_lock:
            slot = pending_client_replies.get(req_id)
        if slot is not None:
            slot[1] = msg
            if slot[2]:
                write_text_atomic(slot[2], json.dumps({{"ok": True, "reply": msg}}))
            slot[0].set()
        continue
    params = msg.get("params") or {{}}
    if method not in ("session/new", None):
        log_call(method, params.get("sessionId"))
    cfg = read_config()
    if cfg.get("error_on") == method and method != "session/load":
        send_error(req_id, -32000, f"forced error on {{method}}")
        continue
    if state["sdir"] is not None:
        append_jsonl(state["sdir"], "requests.jsonl", {{"method": method, "id": req_id, "params": params, "turn_active": state["turn_active"]}})
    if method == "initialize":
        state["init_params"] = params
        send_result(req_id, {{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True, "promptCapabilities": {{"image": True}}}}}})
    elif method == "session/new":
        acp_sid = cfg.get("fixed_acp_sid") or f"acp-{{uuid.uuid4().hex[:12]}}"
        sdir = setup_session_dir(acp_sid, "new", params)
        log_call(method, acp_sid)
        append_jsonl(sdir, "requests.jsonl", {{"method": method, "id": req_id, "params": params, "turn_active": False}})
        send_result(req_id, {{"sessionId": acp_sid, "models": model_catalog(), "modes": mode_catalog()}})
    elif method == "session/resume":
        acp_sid = params.get("sessionId")
        persisted = acp_sid and os.path.isdir(os.path.join(OUT, "acp", acp_sid))
        if acp_sid and not persisted and (home := os.environ.get("FLOTILLA_AGY_HOME")):
            native_db = os.path.join(home, "conversations", acp_sid + ".db")
            if os.path.isfile(native_db):
                with sqlite3.connect("file:" + native_db + "?mode=ro", uri=True) as db:
                    table = db.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name = 'trajectory_meta'"
                    ).fetchone()
                    persisted = table is not None and db.execute(
                        "SELECT cascade_id FROM trajectory_meta WHERE cascade_id = ?", (acp_sid,)
                    ).fetchone() is not None
        if not persisted:
            send_error(req_id, -32002, f"unknown session {{acp_sid}}")
            continue
        model_file = os.path.join(OUT, "acp", acp_sid, "model")
        if os.path.exists(model_file):
            state["model"] = open(model_file).read().strip()
        sdir = setup_session_dir(acp_sid, "resume", params)
        for rec in cfg.get("resume_append") or []:
            append_transcript(acp_sid, rec)
        append_jsonl(sdir, "requests.jsonl", {{"method": method, "id": req_id, "params": params, "turn_active": False}})
        send_result(req_id, {{"sessionId": acp_sid, "models": model_catalog(), "modes": mode_catalog()}})
    elif method == "session/load":
        sid = params.get("sessionId")
        os.makedirs(OUT, exist_ok=True)
        try:
            stderr_target = os.readlink("/proc/self/fd/2")
        except OSError:
            stderr_target = None
        load_rec = {{
            "sessionId": sid,
            "pid": os.getpid(),
            "cwd": os.getcwd(),
            "stderr": stderr_target,
            "mcpServers": params.get("mcpServers"),
        }}
        with open(os.path.join(OUT, "acp_load_calls.jsonl"), "a") as fh:
            fh.write(json.dumps(load_rec) + "\n")
        if cfg.get("error_on") == "session/load":
            send_error(req_id, -32000, "forced error on session/load")
            continue
        if not sid or not os.path.isdir(os.path.join(OUT, "acp", sid)):
            send_error(req_id, -32002, f"unknown session {{sid}}")
            continue
        state["mode"] = "default"
        model_file = os.path.join(OUT, "acp", sid, "model")
        if cfg.get("load_keeps_model") and os.path.exists(model_file):
            state["model"] = open(model_file).read().strip()
        else:
            state["model"] = cfg.get("load_model", cfg.get("default_model", "gemini-2.5-pro"))
        sdir = setup_session_dir(sid, "load", params)
        append_jsonl(sdir, "requests.jsonl", {{"method": method, "id": req_id, "params": params, "turn_active": False}})
        for upd in cfg.get("load_replay") or []:
            send_update(sid, upd)
        send_result(req_id, {{"sessionId": sid, "models": model_catalog(), "modes": mode_catalog()}})
    elif method == "session/set_model":
        model_id = params.get("modelId")
        state["model"] = model_id
        if state["sdir"]:
            write_text_atomic(os.path.join(state["sdir"], "model"), str(model_id))
        send_result(req_id, {{}})
    elif method == "session/set_mode":
        mode_id = params.get("modeId")
        state["mode"] = mode_id
        if state["sdir"]:
            write_text_atomic(os.path.join(state["sdir"], "mode"), str(mode_id))
            append_jsonl(state["sdir"], "modes.jsonl", {{"modeId": mode_id, "pid": os.getpid()}})
        send_result(req_id, {{}})
    elif method == "session/prompt":
        with state_lock:
            to_supersede = list(parked_rpcs)
            parked_rpcs.clear()
            superseded_parked_rpcs.extend(to_supersede)
        for entry in to_supersede:
            entry["superseded_ev"].set()
        threading.Thread(target=run_prompt, args=(req_id, params), daemon=True).start()
    elif method == "session/cancel":
        with state_lock:
            ev = state["turn_cancel"]
            parked_evs = [e["cancel_ev"] for e in parked_rpcs]
        if ev is not None:
            ev.set()
        for pev in parked_evs:
            pev.set()
        send_result(req_id, {{}})
    elif method == "session/close":
        if cfg.get("close_on_session_close"):
            log_exit()
            sys.stdout.flush()
            sys.stdout.close()
            os._exit(0)
        send_result(req_id, {{}})
        break
    else:
        send_error(req_id, -32601, f"method not found: {{method}}")


log_exit()
'''


def install_acp_fake(flotilla) -> None:
    """Install the ACP fake as `bin/agy` while preserving `bin/agy-screen` for interactive screen tests."""
    if not (flotilla.bin / "agy").exists():
        install_interactive_fakes(flotilla)
    if not (flotilla.bin / "agy-screen").exists():
        os.replace(flotilla.bin / "agy", flotilla.bin / "agy-screen")
    script = flotilla.bin / "agy"
    script.write_text(FAKE_ACP.format(python=sys.executable, out=str(flotilla.out),
                                      screen_fake=str(flotilla.bin / "agy-screen")))
    script.chmod(0o755)


def acp_config(flotilla, **kwargs) -> None:
    p = flotilla.out / "acp_config.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(kwargs))


def acp_sid_of(flotilla, sid: str, timeout: float = 10.0) -> str:
    """Resolve Flotilla's session_id to ACP's sessionId from state/antigravity/<sid>.json."""
    meta = flotilla.state / "antigravity" / f"{sid}.json"
    assert wait_for(meta.exists, timeout, 0.05), f"missing {meta}"
    return json.loads(meta.read_text())["acp_session_id"]


def acp_dir(flotilla, acp_sid: str) -> Path:
    return flotilla.out / "acp" / acp_sid


def acp_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def acp_requests(flotilla, acp_sid: str, method: str | None = None) -> list[dict]:
    items = acp_jsonl(acp_dir(flotilla, acp_sid) / "requests.jsonl")
    return [r for r in items if method is None or r.get("method") == method]


def acp_inbox(flotilla, sid: str) -> list:
    """All prompts received by ACP for Flotilla's sid (single text-only prompts returned as str)."""
    acp_sid = acp_sid_of(flotilla, sid)
    out = []
    for content in acp_jsonl(acp_dir(flotilla, acp_sid) / "inbox.jsonl"):
        if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
            content = "".join(b.get("text", "") for b in content)
        out.append(content)
    return out


def acp_starts(flotilla, sid: str) -> list[str]:
    p = acp_dir(flotilla, acp_sid_of(flotilla, sid)) / "starts"
    return p.read_text().split() if p.exists() else []


_acp_op_counter = [0]


def acp_op_async(flotilla, acp_sid: str, op: dict) -> Path:
    """Drop a ctl file for fake agy without waiting; return the results/<name> path that will receive its reply."""
    _acp_op_counter[0] += 1
    name = f"{time.time_ns():020d}-{_acp_op_counter[0]:04d}.json"
    d = acp_dir(flotilla, acp_sid)
    tmp = d / "ctl" / f".{name}"
    tmp.write_text(json.dumps(op))
    os.replace(tmp, d / "ctl" / name)
    return d / "results" / name


def acp_op(flotilla, acp_sid: str, op: dict, wait: bool = True, timeout: float = 20.0):
    res = acp_op_async(flotilla, acp_sid, op)
    if not wait:
        return None
    assert wait_for(res.exists, timeout, 0.05), f"fake agy did not finish {op.get('op')}"
    return json.loads(res.read_text())


def acp_usage_calls(flotilla) -> list[dict]:
    """All `agy -p /usage --output-format json` invocations recorded by fake agy."""
    return acp_jsonl(flotilla.out / "acp_usage_calls.jsonl")


def acp_load_calls(flotilla) -> list[dict]:
    """All `session/load` calls recorded by fake agy."""
    return acp_jsonl(flotilla.out / "acp_load_calls.jsonl")


def acp_calls(flotilla) -> list[dict]:
    """Every request of every fake agy process: pid, method, sessionId (None without one) and other_live_pid
    (a living pid other than the caller that did new or resume for that session, or is listed in its `presence`
    file; None when there is none)."""
    return acp_jsonl(flotilla.out / "acp_calls.jsonl")


def acp_exits(flotilla) -> list[dict]:
    """One {pid, time} per fake agy process that exited without being killed (SIGTERM is logged too)."""
    return acp_jsonl(flotilla.out / "acp_exits.jsonl")


def acp_mode(flotilla, acp_sid: str) -> str | None:
    """The last ACP mode recorded for acp_sid."""
    p = acp_dir(flotilla, acp_sid) / "mode"
    return p.read_text().strip() if p.exists() else None


def acp_perm_replies(flotilla, acp_sid: str) -> list[dict]:
    """All session/request_permission replies recorded for acp_sid."""
    return acp_jsonl(acp_dir(flotilla, acp_sid) / "perm_replies.jsonl")


def acp_hook_calls(flotilla, acp_sid: str) -> list[dict]:
    """All PreInvocation hook executions recorded by fake agy for acp_sid."""
    return acp_jsonl(acp_dir(flotilla, acp_sid) / "hook_calls.jsonl")


def acp_hook_injections(flotilla, acp_sid: str) -> list[dict]:
    """All PreInvocation injectSteps userMessages received by fake agy for acp_sid."""
    return acp_jsonl(acp_dir(flotilla, acp_sid) / "hook_injections.jsonl")


def acp_pre_tool_calls(flotilla, acp_sid: str) -> list[dict]:
    """All PreToolUse hook executions recorded by fake agy for acp_sid."""
    return acp_jsonl(acp_dir(flotilla, acp_sid) / "pre_tool_calls.jsonl")
