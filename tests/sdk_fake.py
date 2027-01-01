"""A fake `claude` for SDK sessions (specs/flotilla-round4.md): speaks the CLI side of the Agent SDK's stream-json
protocol, enough for `flotilla runner`. Installed by sdk_fixtures as bin/claude; started without
`--input-format stream-json` it hands over to the interactive fake (bin/claude-screen), so screen sessions work as before.

Configuration comes from the env the fixture bakes in (FAKE_OUT, FAKE_CLAUDE_HOME, FAKE_HARNESS) via the wrapper.

Per session id it keeps `<out>/sdk/<sid>/`:
* argv.json, cwd, env.json, pid, starts (one line per start: "new" or "resume"), model;
* inbox.jsonl: every user message read from stdin (its `message.content` as sent: a string or content blocks);
* control.jsonl: every control_request the SDK sent ({"subtype", ...the request});
* busy: "1" while a turn is open, "0" otherwise;
* results/<n>.json: the outcome of ctl/<n>.json.
`<out>/sdk-screen/<screen name>` holds the sid of the last start in that screen.

The test drives it by dropping `ctl/<n>.json` files (processed in name order):
* {"op": "emit", "lines": [...]}: write these lines to stdout as they are (stream events, rate limits, ...);
* {"op": "append", "records": [...]}: append records to the transcript;
* {"op": "call", "name", "arguments"}: call the in-process MCP tool `mcp__flotilla__<name>` (mcp_message
  tools/call to server "flotilla", after an initialize handshake); results/<n>.json is the JSON-RPC response;
* {"op": "tools"}: tools/list on server "flotilla"; results/<n>.json is the JSON-RPC response;
* {"op": "ask", "tool_use_id", "questions"}: an AskUserQuestion tool_use: emits the assistant message, asks
  can_use_tool and waits; results/<n>.json is the control response; then the tool_result and the turn's result;
* {"op": "release"}: ends the held turn (assistant text "done", result). With `result_only`, emits only the
  result using that string as the answer;
* {"op": "permit", "tool_name", "input"}: asks can_use_tool for any tool; results/<n>.json is the control response;
* {"op": "exit"}: Claude ends by itself (exit 0).
* {"op": "hook", "event", "input", "tool_use_id"}: runs the SDK's hook callbacks for that hook event the way the CLI
  does: for each matcher the SDK registered for the event in `initialize`'s `hooks` (matcher null, "" or "*", or a
  regex that fully matches input.tool_name), one `hook_callback` control request per callback id, with the input
  (session_id, transcript_path, cwd and hook_event_name filled in when missing); results/<n>.json is
  {"callbacks": [callback ids called], "outputs": [each callback's output, or {"error": ...}]};
* {"op": "task", "subtype": "task_started"|"task_updated"|"task_notification", "task_id", "status", ...}: emits the
  subagent task system message the CLI streams (task_updated carries the status in its patch).
* {"op": "tool", "tool_use_id", "name": "Bash"|"Agent", "input", "task_id", "task_delay", "parent_tool_use_id"}: a
  foreground blocking call kept open, as the CLI 2.1.326 runs it (scratch/bgtool-research.md): opens a turn if none is
  open, streams the assistant tool_use (recorded in the transcript when it is the main agent's), then after task_delay
  seconds (default 0; the CLI takes ~3 s for Bash) the task_started (task_type local_bash or local_agent,
  is_backgrounded false, the tool_use_id); results/<n>.json is written once task_started is out;
* {"op": "tool_end", "tool_use_id", "output"}: that call ends in the foreground: its tool_result, then a task_updated
  {"status": "completed"}.

A `background_tasks` control request (the CLI's Ctrl+B) is answered as the CLI does: with a tool_use_id of an open
foreground call whose task_started is out, {"backgrounded": true}, then task_updated {"is_backgrounded": true},
background_tasks_changed, and the call's tool_result ("Command was manually backgrounded by user with ID: <task>..." or,
for an Agent call, "Async agent launched successfully..."); the turn stays as it was. Any other id: {"backgrounded":
false}. No id: every such call is moved, answer {}. With `<out>/sdk/<sid>/bg_error` holding a text, the request gets an
error control response with that text instead.

With `<out>/exit_delay` holding a number of seconds, it takes that long to exit after its stdin closes (a stop or the
runner's restart), as the real CLI does while it flushes its session.

A user message starts a turn: transcript user record, stream deltas when --include-partial-messages, assistant text
"ack: <text>" (plus a SendMessage tool_use for each <flotilla-forward to="X">body</flotilla-forward>), result.
A text containing "[hold]" keeps the turn open (busy) after its deltas until "release" or an interrupt. A message read
while a turn is open is merged: transcript queue-operation enqueue then remove, no result of its own.
With "[hold] [queue-next]", the following user message waits for release and starts a separate turn after the result.
Each result reports its own user message UUIDs and the number of messages still queued.
An optional `<out>/compact.json` describes a simulated handoff response and the snapshot directory to check before
replying. It may hold the handoff until the usual release operation, or return an error alongside partial text.
`<out>/sdk/<sid>/context_tokens` overrides the context usage response for that conversation.
`<out>/sdk/<sid>/delay_context` delays that response for four seconds.

Limit mode (specs/auto-continue.md D16): `<out>/sdk/<sid>/limit.json` holds {"resets_in": S, "seven_day": U, "times": N,
"hold_next": bool}. The next N user messages each end their turn at the 5-hour limit: a rate_limit_event (five_hour
rejected, resetsAt now + S, seven_day at utilization U), the assistant text "You've hit your 5-hour limit · resets
8:30pm (UTC)", and result(is_error=True) with that text. After them, with hold_next true, the next message's turn stays
open (busy) until "release" or an interrupt, as a "[hold]" message does; hold_next is then cleared.

Orphan prelude mode (`<out>/orphan_tasks.json`, specs/handoff-orphan-tasks.md): a process started with `--resume`
does this once, on its first user message. It first sends the CLI's report of background tasks that ended with the
previous process: one task_notification per task (`{"tasks": [{"task_id", "summary"?}], "gap", "turn"}`; summary
defaults to the CLI's aggregate text), the init, then an empty result with `num_turns` 0 and origin
`{"kind": "task-notification"}`, and no assistant message. It appends `{"session_id"}` to `<out>/orphans.jsonl`, then
waits `gap` seconds outside turn_lock, so an interrupt in the gap ends the open turn at once. When `turn` is true the
message's turn then runs as usual; when false the turn stays open (busy) until "release" or an interrupt.
"""

FAKE_SDK = r'''#!{python}
import datetime, json, os, re, signal, sys, threading, time, uuid

OUT = {out!r}
CLAUDE_HOME = {claude_home!r}
HARNESS = {harness!r}
SCREEN_FAKE = {screen_fake!r}

args = sys.argv[1:]
if "--input-format" not in args:
    # run the interactive fake in this process, so /proc/<pid>/cmdline still names bin/claude
    with open(SCREEN_FAKE) as fh:
        code = compile(fh.read(), SCREEN_FAKE, "exec")
    exec(code, {{"__name__": "__main__", "__file__": SCREEN_FAKE}})
    sys.exit(0)


def value_of(flag):
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


pid = os.getpid()
resumed = value_of("--resume")
sid = resumed or value_of("--session-id") or str(uuid.uuid4())
partial = "--include-partial-messages" in args
model = value_of("--model") or "claude-opus-5-5"
if not resumed and os.path.exists(os.path.join(OUT, "pause_fresh_sdk")):
    with open(os.path.join(OUT, "fresh_starting"), "w") as marker:
        marker.write(sid)
    deadline = time.monotonic() + 20
    while os.path.exists(os.path.join(OUT, "pause_fresh_sdk")) and time.monotonic() < deadline:
        time.sleep(0.05)
if not resumed and os.path.exists(os.path.join(OUT, "fail_fresh_sdk")):
    sys.exit(1)
d = os.path.join(OUT, "sdk", sid)
os.makedirs(os.path.join(d, "ctl"), exist_ok=True)
os.makedirs(os.path.join(d, "results"), exist_ok=True)
out_lock = threading.Lock()
file_lock = threading.Lock()
project_file = os.path.join(
    CLAUDE_HOME, "projects", re.sub(r"[^a-zA-Z0-9]", "-", os.getcwd()), sid + ".jsonl"
)
transcript = (
    project_file
    if resumed and os.path.isfile(project_file)
    else os.path.join(CLAUDE_HOME, "projects", "x", sid + ".jsonl")
)


def put(name, text):
    tmp = os.path.join(d, "." + name + ".tmp")
    with open(tmp, "w") as fh:
        fh.write(text)
    os.replace(tmp, os.path.join(d, name))


def add(name, obj):
    with file_lock:
        with open(os.path.join(d, name), "a") as fh:
            fh.write(json.dumps(obj) + "\n")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def emit(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def record(obj):
    obj.setdefault("timestamp", now())
    obj.setdefault("sessionId", sid)
    obj.setdefault("uuid", str(uuid.uuid4()))
    with file_lock:
        with open(transcript, "a") as fh:
            fh.write(json.dumps(obj) + "\n")


put("argv.json", json.dumps(args))
put("cwd", os.getcwd())
put("env.json", json.dumps(dict(os.environ)))
put("model", model)
put("busy", "0")
with file_lock:
    with open(os.path.join(d, "starts"), "a") as fh:
        fh.write(("resume" if resumed else "new") + "\n")
sty = os.environ.get("STY", "")
if "." in sty:
    key = sty.split(".", 1)[1]
elif os.environ.get("FLOTILLA_NAME"):
    key = "flotilla_" + os.environ["FLOTILLA_NAME"]
else:
    key = ""
if key:
    os.makedirs(os.path.join(OUT, "sdk-screen"), exist_ok=True)
    tmp = os.path.join(OUT, "sdk-screen", "." + key)
    with open(tmp, "w") as fh:
        fh.write(sid)
    os.replace(tmp, os.path.join(OUT, "sdk-screen", key))

registry = os.path.join(CLAUDE_HOME, "sessions", "%d.json" % pid)
tmp = os.path.join(CLAUDE_HOME, "sessions", ".%d.json.tmp" % pid)
with open(tmp, "w") as fh:
    json.dump({{"pid": pid, "sessionId": sid, "status": "idle", "name": "fake-sdk-" + sid[:8], "entrypoint": "sdk-py"}}, fh)
os.replace(tmp, registry)
if not resumed:
    with open(HARNESS) as fh:
        content = fh.read()
    record({{"type": "attachment", "attachment": {{"type": "instructions",
            "files": [{{"path": HARNESS, "type": "User", "content": content.rstrip("\n")}}]}}}})


def finish(*_):
    try:
        os.unlink(registry)
    except FileNotFoundError:
        pass
    put("busy", "0")
    os._exit(0)


signal.signal(signal.SIGTERM, finish)
signal.signal(signal.SIGHUP, finish)

state = {{"turn": False, "turn_no": 0, "counter": 0, "mcp_ready": False, "req": 0, "hooks": {{}}}}
foreground = {{}}  # tool_use_id -> {{"task_id", "name", "started", "parent"}}: open foreground Bash/Agent calls
fg_lock = threading.Lock()
# held while a user message starts its turn (record, init, deltas, up to [hold] or the result) and while an interrupt
# ends one, so an interrupt never lands in the middle of a turn's start, as with the real CLI's ordered stdin
turn_lock = threading.Lock()
pending = {{}}  # request id -> [event, response]
USAGE = {{"input_tokens": 3, "output_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}


def next_id(prefix):
    state["counter"] += 1
    return "%s_%d_%d" % (prefix, pid, state["counter"])


def assistant(content, mid=None, parent=None):
    mid = mid or next_id("msg")
    msg = {{"id": mid, "type": "message", "role": "assistant", "model": model, "content": content, "usage": USAGE,
           "stop_reason": None}}
    if parent is None:
        record({{"type": "assistant", "message": msg}})
    emit({{"type": "assistant", "message": msg, "parent_tool_use_id": parent, "session_id": sid,
          "uuid": str(uuid.uuid4())}})


def tool_result(uid, text, parent=None):
    tr = {{"role": "user", "content": [{{"type": "tool_result", "tool_use_id": uid, "content": text}}]}}
    if parent is None:
        record({{"type": "user", "message": tr}})
    emit({{"type": "user", "message": tr, "parent_tool_use_id": parent, "session_id": sid, "uuid": str(uuid.uuid4())}})


def system(subtype, **fields):
    line = {{"type": "system", "subtype": subtype, "session_id": sid, "uuid": str(uuid.uuid4())}}
    line.update(fields)
    emit(line)


def backgrounded_text(entry):
    if entry["name"] == "Agent":
        return ("Async agent launched successfully. agentId: %s. The agent is working in the background. You will be "
                "notified automatically when it completes." % entry["task_id"])
    return ("Command was manually backgrounded by user with ID: %s. Output is being written to: /tmp/claude/tasks/%s.output."
            % (entry["task_id"], entry["task_id"]))


def move_to_background(uid):
    """The CLI's background_tasks for one tool_use_id: True when an open foreground call with task_started was moved."""
    with fg_lock:
        entry = foreground.get(uid)
        if not entry or not entry["started"]:
            return None
        del foreground[uid]
    system("task_updated", task_id=entry["task_id"], patch={{"is_backgrounded": True}})
    system("background_tasks_changed", tasks=[{{"task_id": entry["task_id"],
           "task_type": "local_agent" if entry["name"] == "Agent" else "local_bash"}}])
    return entry


def open_tool(op):
    uid = op.get("tool_use_id") or next_id("toolu")
    name = op.get("name") or "Bash"
    parent = op.get("parent_tool_use_id")
    task_id = op.get("task_id") or next_id("task")
    if not state["turn"]:
        state["turn"] = True
        put("busy", "1")
    with fg_lock:
        foreground[uid] = {{"task_id": task_id, "name": name, "started": False, "parent": parent}}
    inp = op.get("input") or ({{"command": "python3 long.py"}} if name == "Bash" else
                              {{"description": "a long check", "prompt": "check", "run_in_background": False}})
    assistant([{{"type": "tool_use", "id": uid, "name": name, "input": inp}}], parent=parent)
    if op.get("task_delay"):
        time.sleep(float(op["task_delay"]))
    with fg_lock:
        entry = foreground.get(uid)
        if entry is None:
            return {{"ok": True, "tool_use_id": uid, "task_id": task_id, "started": False}}
        entry["started"] = True
    started = {{"task_id": task_id, "tool_use_id": uid, "is_backgrounded": False,
               "task_type": "local_agent" if name == "Agent" else "local_bash",
               "description": inp.get("description") or inp.get("command") or name}}
    if name == "Bash":
        started["command"] = inp.get("command")
    system("task_started", **started)
    return {{"ok": True, "tool_use_id": uid, "task_id": task_id, "started": True}}


def end_tool(op):
    uid = op["tool_use_id"]
    with fg_lock:
        entry = foreground.pop(uid, None)
    if entry is None:
        return {{"ok": False, "error": "no open foreground call " + uid}}
    tool_result(uid, op.get("output") or "done", parent=entry["parent"])
    if entry["started"]:
        system("task_updated", task_id=entry["task_id"], patch={{"status": "completed"}})
    return {{"ok": True}}


def delta(index, kind, text):
    if not partial:
        return
    if kind == "thinking":
        dl = {{"type": "thinking_delta", "thinking": text}}
    else:
        dl = {{"type": "text_delta", "text": text}}
    emit({{"type": "stream_event", "uuid": str(uuid.uuid4()), "session_id": sid, "parent_tool_use_id": None,
          "event": {{"type": "content_block_delta", "index": index, "delta": dl}}}})


def start_block(index, kind):
    if not partial:
        return
    block = {{"type": "thinking", "thinking": ""}} if kind == "thinking" else {{"type": "text", "text": ""}}
    emit({{"type": "stream_event", "uuid": str(uuid.uuid4()), "session_id": sid, "parent_tool_use_id": None,
          "event": {{"type": "content_block_start", "index": index, "content_block": block}}}})


def result(subtype="success", is_error=False, text="done"):
    state["turn"] = False
    put("busy", "0")
    emit({{"type": "result", "subtype": subtype, "duration_ms": 5, "duration_api_ms": 4, "is_error": is_error,
          "num_turns": 1, "session_id": sid, "result": text, "usage": USAGE, "total_cost_usd": 0.0,
          "uuid": str(uuid.uuid4()), **state.pop("result_attribution", {{}})}})


def system_init():
    emit({{"type": "system", "subtype": "init", "session_id": sid, "model": model, "cwd": os.getcwd(),
          "claude_code_version": "2.1.400", "tools": ["Bash", "AskUserQuestion", "mcp__flotilla__peers"],
          "mcp_servers": [{{"name": "flotilla", "status": "connected"}}], "permissionMode": "bypassPermissions",
          "uuid": str(uuid.uuid4())}})


FORWARD = re.compile(r'<flotilla-forward to="([^"]+)">(.*?)</flotilla-forward>', re.S)


def compact_response(text):
    config_path = os.path.join(OUT, "compact.json")
    if not resumed or not os.path.exists(config_path) or not re.search(r"\bhandoff\b|hand-off|continuation summary", text, re.I):
        return None
    with open(config_path) as fh:
        config = json.load(fh)
    if config["mode"] == "hold":
        state["held_compact"] = config
    root = config["snapshots"]
    ready = os.path.isdir(root) and any(
        os.path.isfile(os.path.join(root, v, "meta.json")) for v in os.listdir(root)
    )
    with open(os.path.join(OUT, "handoffs.jsonl"), "a") as fh:
        fh.write(json.dumps({{"session_id": sid, "snapshot_ready": ready, "settings": value_of("--settings")}}) + "\n")
    return config


def finish_handoff(config):
    text = config["response"]
    assistant([{{"type": "text", "text": text}}])
    if config["mode"] == "error":
        result("error_during_execution", True, "handoff failed")
    else:
        result(text=text)


ORPHANS = os.path.join(OUT, "orphan_tasks.json")
ORPHAN_SUMMARY = "Orphaned by a previous Claude Code process exit and reported in an aggregate summary."


def orphan_plan():
    """The orphan prelude mode's plan for this process's first user message (once per process, resumed only)."""
    if not resumed or state.get("orphan_checked"):
        return None
    state["orphan_checked"] = True
    if not os.path.exists(ORPHANS):
        return None
    with open(ORPHANS) as fh:
        return json.load(fh)


def orphan_prelude(plan):
    """The CLI's report of tasks orphaned by the previous process: a task_notification per task, the init, then an
    empty result (num_turns 0, origin task-notification) with no assistant message before it."""
    for i, task in enumerate(plan["tasks"], 1):
        system("task_notification", task_id=task["task_id"], tool_use_id="toolu_%d" % i, status="stopped",
               output_file="", summary=task.get("summary") or ORPHAN_SUMMARY)
    system_init()
    emit({{"type": "result", "subtype": "success", "duration_ms": 19, "duration_api_ms": 0, "is_error": False,
          "num_turns": 0, "session_id": sid, "stop_reason": None, "total_cost_usd": 76.93,
          "usage": {{"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0}},
          "result": "", "origin": {{"kind": "task-notification"}}, "uuid": str(uuid.uuid4())}})
    with file_lock:
        with open(os.path.join(OUT, "orphans.jsonl"), "a") as fh:
            fh.write(json.dumps({{"session_id": sid}}) + "\n")


def on_user(text, blocks=None, turn=None, plan=None):
    """turn: the turn number reader() opened for this message, or None when it arrived while a turn was open.
    plan: the orphan prelude this message's turn starts with (orphan_plan), or None."""
    if turn is None:
        record({{"type": "queue-operation", "operation": "enqueue", "content": text}})
        record({{"type": "queue-operation", "operation": "remove", "content": text}})
        return
    hold = False
    if plan is not None:
        put("busy", "1")
        orphan_prelude(plan)
        # the gap is outside turn_lock, so an interrupt during it ends the open turn
        time.sleep(float(plan.get("gap") or 0))
        hold = not plan.get("turn", True)
    with turn_lock:
        start_turn(text, blocks, turn, hold)


def start_turn(text, blocks, turn, hold=False):
    if not state["turn"] or state["turn_no"] != turn:
        # interrupted between reading the message and starting its turn: the turn already ended
        record({{"type": "user", "message": {{"role": "user", "content": blocks or text}}}})
        return
    put("busy", "1")
    # the real CLI keeps a message's image blocks in its transcript; a text-only message is recorded as its text
    record({{"type": "user", "message": {{"role": "user", "content": blocks or text}}}})
    system_init()
    compact = compact_response(text)
    if hold:
        # the orphan prelude's second response never comes: the turn stays open until release or an interrupt
        return
    if compact is not None:
        if compact["mode"] != "hold":
            finish_handoff(compact)
        return
    if limit_turn():
        return
    start_block(0, "thinking")
    delta(0, "thinking", "pondering ")
    delta(0, "thinking", "it")
    start_block(1, "text")
    delta(1, "text", "ack: ")
    delta(1, "text", text[:40])
    if "[hold]" in re.sub(
        r"<flotilla-alert\b[^>]*>.*?</flotilla-alert>|<flotilla-handoff\b[^>]*>.*?</flotilla-handoff>",
        "",
        text,
        flags=re.S,
    ):
        return
    content = [{{"type": "text", "text": "ack: " + text}}]
    for to, body in FORWARD.findall(text):
        content.append({{"type": "tool_use", "id": next_id("toolu"), "name": "SendMessage",
                        "input": {{"to": to, "message": body}}}})
    assistant(content)
    result(text="ack: " + text)


LIMIT_TEXT = "You've hit your 5-hour limit \u00b7 resets 8:30pm (UTC)"


def limit_turn():
    """Limit mode (specs/auto-continue.md D16, the limit.json described in the module docstring). Returns True when
    this message's turn was ended by the limit or is held open here, False when the message runs as usual."""
    path = os.path.join(d, "limit.json")
    if not os.path.exists(path):
        return False
    with open(path) as fh:
        cfg = json.load(fh)
    if int(cfg.get("times") or 0) > 0:
        cfg["times"] = int(cfg["times"]) - 1
        ended = True
    elif cfg.get("hold_next"):
        cfg["hold_next"] = False
        ended = False
    else:
        return False
    tmp = os.path.join(d, ".limit.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(cfg, fh)
    os.replace(tmp, path)
    if not ended:
        return True
    reset = int(time.time() + float(cfg.get("resets_in") or 0))
    week = int(time.time()) + 4 * 86400
    five = {{"status": "rejected", "utilization": 1, "resetsAt": reset}}
    seven = {{"status": "allowed", "utilization": float(cfg.get("seven_day") or 0), "resetsAt": week}}
    emit({{"type": "rate_limit_event", "uuid": str(uuid.uuid4()), "session_id": sid,
          "rate_limit_info": {{"status": "rejected", "rateLimitType": "five_hour", "utilization": None,
                              "resetsAt": reset, "unifiedWindows": {{"five_hour": five, "seven_day": seven}}}}}})
    assistant([{{"type": "text", "text": LIMIT_TEXT}}])
    result("success", True, LIMIT_TEXT)
    return True


def request(req, timeout=30):
    state["req"] += 1
    rid = "cli_req_%d_%d" % (pid, state["req"])
    ev = threading.Event()
    pending[rid] = [ev, None]
    emit({{"type": "control_request", "request_id": rid, "request": req}})
    if not ev.wait(timeout):
        pending.pop(rid, None)
        return {{"timeout": True}}
    return pending.pop(rid)[1]


def mcp(message):
    resp = request({{"subtype": "mcp_message", "server_name": "flotilla", "message": message}})
    return (resp.get("response") or {{}}).get("mcp_response", resp)


def mcp_ready():
    if state["mcp_ready"]:
        return
    mcp({{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {{"protocolVersion": "2025-06-18",
         "capabilities": {{}}, "clientInfo": {{"name": "claude-code", "version": "2.1.400"}}}}}})
    mcp({{"jsonrpc": "2.0", "method": "notifications/initialized"}})
    state["mcp_ready"] = True


def answer_control(msg):
    rid = msg["request_id"]
    req = msg.get("request") or {{}}
    add("control.jsonl", req)
    global model
    sub = req.get("subtype")
    resp = {{}}
    if sub == "initialize":
        state["hooks"] = req.get("hooks") or {{}}
        resp = {{"commands": [], "models": [], "account": {{}}, "pid": pid, "output_style": "default"}}
        catalog = os.path.join(OUT, "claude_models.json")
        if os.path.exists(catalog):
            with open(catalog) as fh:
                resp["models"] = json.load(fh)
    elif sub == "interrupt":
        with turn_lock:
            if state["turn"]:
                record({{"type": "user", "message": {{"role": "user", "content": "[Request interrupted by user]"}}}})
                result("error_during_execution", True, "interrupted")
    elif sub == "get_context_usage":
        if os.path.exists(os.path.join(d, "delay_context")):
            time.sleep(4)
        context_file = os.path.join(d, "context_tokens")
        used = 43210
        if os.path.exists(context_file):
            with open(context_file) as fh:
                used = int(fh.read())
        resp = {{"categories": [], "totalTokens": used, "maxTokens": 200000, "rawMaxTokens": 200000,
                "percentage": round(used / 2000, 1), "model": model, "isAutoCompactEnabled": True, "memoryFiles": [],
                "mcpTools": [], "agents": [], "gridRows": []}}
    elif sub == "set_model":
        model = req.get("model") or model
        put("model", model)
    elif sub == "background_tasks":
        err = os.path.join(d, "bg_error")
        if os.path.exists(err):
            with open(err) as fh:
                text = fh.read().strip()
            emit({{"type": "control_response", "response": {{"subtype": "error", "request_id": rid, "error": text}}}})
            return
        uid = req.get("tool_use_id")
        if uid:
            moved = [(uid, e) for e in [move_to_background(uid)] if e]
            resp = {{"backgrounded": bool(moved)}}
        else:
            with fg_lock:
                ids = [u for u, e in foreground.items() if e["started"]]
            moved = [(u, e) for u, e in ((u, move_to_background(u)) for u in ids) if e]
        emit({{"type": "control_response", "response": {{"subtype": "success", "request_id": rid, "response": resp}}}})
        for u, e in moved:
            tool_result(u, backgrounded_text(e), parent=e["parent"])
        return
    emit({{"type": "control_response", "response": {{"subtype": "success", "request_id": rid, "response": resp}}}})


def reader():
    while True:
        raw = sys.stdin.readline()
        if not raw:
            put("exiting", "1")
            # <out>/exit_delay: seconds to take to exit after stdin closes, as the real CLI flushes its session first
            delay = os.path.join(OUT, "exit_delay")
            if os.path.exists(delay):
                with open(delay) as fh:
                    time.sleep(float(fh.read()))
            finish()
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        t = msg.get("type")
        if t == "user":
            content = (msg.get("message") or {{}}).get("content")
            add("inbox.jsonl", content)  # as sent: a string, or the content blocks (text, image, ...)
            blocks = None
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "image" for b in content):
                blocks = content
            if isinstance(content, list):
                content = "".join(b.get("text", "") for b in content if isinstance(b, dict))
            # the turn is open from the moment its message is read, so an interrupt right after it finds it open
            turn = None
            if not state["turn"]:
                state["turn"] = True
                state["turn_no"] += 1
                turn = state["turn_no"]
                state["queue_next"] = "[hold] [queue-next]" in content
                if state["queue_next"]:
                    state["initial_user_uuid"] = msg.get("uuid") or str(uuid.uuid4())
            elif state.get("queue_next"):
                state["queued_user"] = (content, blocks, msg.get("uuid") or str(uuid.uuid4()))
                put("queued-user", content)
                continue
            plan = orphan_plan() if turn is not None else None
            threading.Thread(target=on_user, args=(content, blocks, turn, plan), daemon=True).start()
        elif t == "control_request":
            threading.Thread(target=answer_control, args=(msg,), daemon=True).start()
        elif t == "control_response":
            r = msg.get("response") or {{}}
            slot = pending.get(r.get("request_id"))
            if slot:
                slot[1] = r
                slot[0].set()


def ask(op):
    uid = op.get("tool_use_id") or next_id("toolu")
    if not state["turn"]:
        state["turn"] = True
        put("busy", "1")
    inp = {{"questions": op["questions"]}}
    assistant([{{"type": "tool_use", "id": uid, "name": "AskUserQuestion", "input": inp}}])
    resp = request({{"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "input": inp, "tool_use_id": uid,
                    "permission_suggestions": []}}, timeout=60)
    body = resp.get("response") or {{}}
    answers = (body.get("updatedInput") or {{}}).get("answers") or {{}}
    text = "Your questions have been answered: " + ", ".join('"%s"="%s"' % kv for kv in answers.items())
    tr = {{"role": "user", "content": [{{"type": "tool_result", "tool_use_id": uid, "content": text}}]}}
    record({{"type": "user", "message": tr}})
    emit({{"type": "user", "message": tr, "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4())}})
    assistant([{{"type": "text", "text": "got it"}}])
    result()
    return resp


def run_hook(op):
    event = op["event"]
    inp = dict(op.get("input") or {{}})
    inp.setdefault("session_id", sid)
    inp.setdefault("transcript_path", transcript)
    inp.setdefault("cwd", os.getcwd())
    inp.setdefault("hook_event_name", event)
    tool = inp.get("tool_name") or ""
    called, outputs = [], []
    for m in state["hooks"].get(event) or []:
        matcher = m.get("matcher")
        if matcher not in (None, "", "*") and not re.fullmatch(matcher, tool):
            continue
        for cid in m.get("hookCallbackIds") or []:
            called.append(cid)
            resp = request({{"subtype": "hook_callback", "callback_id": cid, "input": inp,
                            "tool_use_id": op.get("tool_use_id")}})
            if resp.get("subtype") == "success":
                outputs.append(resp.get("response") or {{}})
            else:
                outputs.append({{"error": resp.get("error") or resp}})
    return {{"callbacks": called, "outputs": outputs}}


def emit_task(op):
    sub = op["subtype"]
    line = {{"type": "system", "subtype": sub, "task_id": op["task_id"], "session_id": sid, "uuid": str(uuid.uuid4())}}
    if sub == "task_started":
        line.update({{"description": op["description"] if op.get("description") is not None else "a subagent",
                     "task_type": op["task_type"] if "task_type" in op else "local_agent",
                     "tool_use_id": op.get("tool_use_id") or next_id("toolu")}})
        for k in ("is_backgrounded", "kind", "command", "url", "ambient"):
            if k in op:
                line[k] = op[k]
    elif sub == "task_updated":
        patch = dict(op.get("patch") or {{}})
        if op.get("status") is not None and "status" not in patch:
            patch["status"] = op["status"]
        if not patch and "status" in op:
            patch["status"] = op["status"]
        line["patch"] = patch
    elif sub == "task_notification":
        line.update({{"status": op["status"], "output_file": op.get("output_file") or "", "summary": op.get("summary") or "",
                     "tool_use_id": op.get("tool_use_id")}})
    emit(line)
    return {{"ok": True}}


def run_op(op):
    if op.get("op") == "spawn_shell":
        import subprocess
        child = subprocess.Popen(["/bin/sh", "-c", op["script"]], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {{"pid": child.pid}}
    kind = op.get("op")
    if kind == "emit":
        for line in op["lines"]:
            emit(line)
        return {{"ok": True}}
    if kind == "append":
        for r in op["records"]:
            record(r)
        return {{"ok": True}}
    if kind == "call":
        mcp_ready()
        return mcp({{"jsonrpc": "2.0", "id": next_id("call"), "method": "tools/call",
                    "params": {{"name": op["name"], "arguments": op.get("arguments") or {{}}}}}})
    if kind == "tools":
        mcp_ready()
        return mcp({{"jsonrpc": "2.0", "id": next_id("list"), "method": "tools/list", "params": {{}}}})
    if kind == "ask":
        return ask(op)
    if kind == "release":
        with turn_lock:
            if state["turn"]:
                compact = state.pop("held_compact", None)
                queued = state.pop("queued_user", None)
                if state.pop("queue_next", False):
                    state["result_attribution"] = {{
                        "queued_turn_count": int(queued is not None),
                        "user_message_uuids": [state.pop("initial_user_uuid")],
                    }}
                if "result_only" in op:
                    result(text=op["result_only"])
                elif compact is None:
                    assistant([{{"type": "text", "text": "done"}}])
                    result()
                else:
                    finish_handoff(compact)
                if queued is not None:
                    content, blocks, user_uuid = queued
                    state["turn"] = True
                    state["turn_no"] += 1
                    state["result_attribution"] = {{"queued_turn_count": 0, "user_message_uuids": [user_uuid]}}
                    start_turn(content, blocks, state["turn_no"])
        return {{"ok": True}}
    if kind == "permit":
        return request({{"subtype": "can_use_tool", "tool_name": op["tool_name"], "input": op.get("input") or {{}},
                        "tool_use_id": next_id("toolu"), "permission_suggestions": []}}, timeout=20)
    if kind == "exit":
        finish()
    if kind == "hook":
        return run_hook(op)
    if kind == "task":
        return emit_task(op)
    if kind == "tool":
        return open_tool(op)
    if kind == "tool_end":
        return end_tool(op)
    return {{"error": "unknown op"}}


def control():
    ctl = os.path.join(d, "ctl")
    while True:
        for name in sorted(os.listdir(ctl)):
            if name.startswith(".") or not name.endswith(".json"):
                continue
            path = os.path.join(ctl, name)
            try:
                with open(path) as fh:
                    op = json.load(fh)
            except (OSError, ValueError):
                continue
            os.unlink(path)

            def go(op=op, name=name):
                res = run_op(op)
                tmp = os.path.join(d, "results", "." + name)
                with open(tmp, "w") as fh:
                    json.dump(res, fh)
                os.replace(tmp, os.path.join(d, "results", name))
            threading.Thread(target=go, daemon=True).start()
        time.sleep(0.01)


put("pid", str(pid))
threading.Thread(target=control, daemon=True).start()
reader()
'''
