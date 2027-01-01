"""Safe compact: hide old conversation sends when the new conversation's chat is empty (D1-D3)."""

import json
import subprocess
from pathlib import Path

from board_fixtures import assistant, at, usage, user_prompt
from conftest import REPO, TS_RE, needs_screen, wait_for
from ctl_fixtures import events_of, post, start
from flotilla.log import EventLog
from node_runner import run_node_eval
from sdk_fixtures import sdk, sdk_new  # noqa: F401

T0 = "2026-11-19T08:00:00.000Z"
FRONTEND = REPO / "frontend"
TSC = FRONTEND / "node_modules" / ".bin" / "tsc"

CHAT_TS = FRONTEND / "src" / "entities" / "sessions" / "chat.ts"
PENDING_LIST_TSX = FRONTEND / "src" / "entities" / "sessions" / "chat" / "PendingList.tsx"
ROADMAP_MD = REPO / "docs" / "roadmap.md"


def new_event(ts: str, name: str, session_id: str) -> dict:
    return {
        "type": "session_new",
        "ts": ts,
        "name": name,
        "agent": "claude",
        "screen": f"flotilla_{name}",
        "dir": f"/tmp/{name}",
        "session_id": session_id,
        "kind": "sdk",
        "driver": "claude",
    }


def write_subagent(flotilla, sid: str, aid: str, records: list[dict]) -> Path:
    path = flotilla.claude_home / "projects" / "x" / sid / "subagents" / f"agent-{aid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def run_frontend_node(script: str):
    """Run a Node script inside frontend/ (with frontend/node_modules available) and return parsed stdout JSON."""
    proc = run_node_eval(script, FRONTEND)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


TS_LOADER_JS = r"""
const ts = require("typescript");
const fs = require("fs");
const vm = require("vm");
const path = require("path");

const cache = {};
function loadTs(filePath, mocks = {}, realRel = new Set()) {
  const abs = path.resolve(filePath);
  if (cache[abs]) return cache[abs];
  const src = fs.readFileSync(abs, "utf8");
  const { outputText } = ts.transpileModule(src, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.React,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  cache[abs] = mod.exports;
  const fakeProxy = new Proxy(function() { return fakeProxy; }, {
    get: (_t, p) => {
      if (p === "__esModule") return true;
      if (p === Symbol.toPrimitive) return () => "";
      return fakeProxy;
    },
    apply: () => fakeProxy,
  });
  const customRequire = (spec) => {
    if (Object.prototype.hasOwnProperty.call(mocks, spec)) return mocks[spec];
    if (realRel.has(spec)) {
      const dir = path.dirname(abs);
      for (const ext of ["", ".ts", ".tsx"]) {
        const cand = path.resolve(dir, spec + ext);
        if (fs.existsSync(cand) && fs.statSync(cand).isFile()) {
          return loadTs(cand, mocks);
        }
      }
    }
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports,
    module: mod,
    require: customRequire,
    console,
    Date: mocks.Date ?? Date,
    Math,
    Set,
    Map,
    Array,
    Object,
    JSON,
    URLSearchParams,
    AbortController,
    AbortSignal,
  });
  return mod.exports;
}
"""


# ---- D1: EventLog.conversation_since and /chat "since"

def test_event_log_conversation_since_new_conversation_and_reload(tmp_path):
    """D1: EventLog.conversation_since tracks ISO timestamps on session_new and session_conversation, and replays from disk."""
    db_path = tmp_path / "flotilla.db"
    log = EventLog(db_path)
    t1 = T0
    t2 = at(T0, 10)
    t3 = at(T0, 20)

    log.append(new_event(t1, "alpha", "s1"))
    assert log.conversation_since == {"alpha": t1}

    log.append(new_event(t2, "beta", "s-beta"))
    assert log.conversation_since == {"alpha": t1, "beta": t2}

    log.append({
        "type": "session_conversation",
        "ts": t3,
        "name": "alpha",
        "session_id": "s2",
        "previous": "s1",
        "reason": "clear",
    })
    assert log.conversation_since == {"alpha": t3, "beta": t2}

    reloaded = EventLog(db_path)
    assert reloaded.conversation_since == {"alpha": t3, "beta": t2}


def test_event_log_conversation_since_rename_and_forget(tmp_path):
    """D1: EventLog.conversation_since moves on session_rename and removes on session_forget."""
    db_path = tmp_path / "flotilla.db"
    log = EventLog(db_path)
    t1 = T0
    t2 = at(T0, 5)
    t3 = at(T0, 15)

    log.append(new_event(t1, "alpha", "s1"))
    log.append({"type": "session_rename", "ts": t2, "old": "alpha", "new": "gamma"})
    assert log.conversation_since == {"gamma": t1}

    log.append({"type": "session_forget", "ts": t3, "name": "gamma"})
    assert log.conversation_since == {}

    reloaded = EventLog(db_path)
    assert reloaded.conversation_since == {}


@needs_screen
def test_chat_returns_since_matching_session_start_and_subagent_omits_it(sdk):
    """D1: GET /api/sessions/{name}/chat returns 'since' matching current conversation start; subagent chat omits or keeps it None."""
    start(sdk)
    n, sid = sdk_new(sdk)
    new_ev = [e for e in events_of(sdk, "session_new") if e["name"] == n][-1]

    chat_body = sdk.get_json(f"/api/sessions/{n}/chat")
    assert isinstance(chat_body.get("since"), str)
    assert TS_RE.match(chat_body["since"]), chat_body
    assert chat_body["since"] == new_ev["ts"]

    write_subagent(sdk, sid, "ab12cd", [
        user_prompt(at(T0, 1), "check parser", sid),
        assistant(at(T0, 2), "sa1", [{"type": "text", "text": "looks good"}], usage(1, 1, 0, 0), sid=sid),
    ])
    sub_body = wait_for(lambda: (
        lambda r: r if r[0] == 200 and json.loads(r[2]).get("items") else None
    )(sdk.http(f"/api/sessions/{n}/subagents/ab12cd/chat")), 10, 0.2)
    assert sub_body is not None
    sub_json = json.loads(sub_body[2])
    assert sub_json.get("since") is None, sub_json


@needs_screen
def test_chat_after_safe_clear_has_empty_items_and_since_after_old_sends(sdk):
    """D1: after POST /api/sessions/{name}/clear, /chat has items == [] and 'since' >= session_conversation ts, strictly newer than pre-clear sends."""
    start(sdk)
    n, sid = sdk_new(sdk)
    assert post(sdk, f"/api/sessions/{n}/send", {"text": "pre-clear prompt"}) == (200, {"id": "u1", "state": "queued"})

    sent = wait_for(lambda: [
        item for item in sdk.get_json(f"/api/sessions/{n}/queue")
        if item["id"] == "u1" and item["state"] == "sent"
    ], 10, 0.1)
    assert sent and sent[0].get("sent_ts"), sent
    pre_clear_sent_ts = sent[0]["sent_ts"]

    status, cleared_body = post(sdk, f"/api/sessions/{n}/clear", {}, timeout=90)
    assert status == 200 and cleared_body.get("ok") is True, (status, cleared_body)

    board = sdk.wait_board(lambda b: b["sessions"][n]["session_id"] != sid, timeout=10)
    new_sid = board["sessions"][n]["session_id"]
    conv_events = [e for e in events_of(sdk, "session_conversation") if e["name"] == n]
    assert conv_events, "expected session_conversation event after clear"
    conv_ts = conv_events[-1]["ts"]

    after = sdk.get_json(f"/api/sessions/{n}/chat")
    assert after["session_id"] == new_sid
    assert after["items"] == []
    assert isinstance(after.get("since"), str) and TS_RE.match(after["since"]), after
    assert after["since"] >= conv_ts
    assert after["since"] > pre_clear_sent_ts


# ---- D2: Frontend ChatPage.since, loadChatFrom, pendingItems

def test_frontend_chat_page_type_includes_since(tmp_path):
    """D2: ChatPage in chat.ts includes optional nullable since?: string | null."""
    probe = tmp_path / "chat_page_since_check.ts"
    probe.write_text(
        f'import type {{ ChatPage }} from {json.dumps(str(CHAT_TS))};\n'
        'export const withSince: ChatPage = { items: [], from: 0, cursor: "0", session_id: "s1", since: "2026-11-19T08:00:00.000Z" };\n'
        'export const withNull: ChatPage = { items: [], from: 0, cursor: "0", session_id: "s1", since: null };\n'
        'export const omitted: ChatPage = { items: [], from: 0, cursor: "0", session_id: "s1" };\n'
    )
    proc = subprocess.run(
        [
            str(TSC),
            "--ignoreConfig",
            "--noEmit",
            "--strict",
            "--target",
            "ES2022",
            "--lib",
            "ES2023,DOM",
            "--module",
            "ESNext",
            "--moduleResolution",
            "bundler",
            "--allowImportingTsExtensions",
            "--skipLibCheck",
            str(probe),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)


def test_load_chat_from_preserves_since():
    """D2: loadChatFrom preserves since across initial load, incremental updates, unchanged polls, and conversation resets."""
    t_since = "2026-11-19T08:00:00.000Z"
    t_since_2 = "2026-11-19T08:05:00.000Z"
    script = TS_LOADER_JS + f"""
return (async () => {{
  const replies = [
    {{ items: [{{ kind: "user", ts: "2026-11-19T08:00:01.000Z", text: "hi" }}], from: 0, cursor: "1", session_id: "s1", since: {json.dumps(t_since)} }},
    {{ items: [{{ kind: "assistant", ts: "2026-11-19T08:00:02.000Z", text: "hello" }}], from: 1, cursor: "2", session_id: "s1", since: {json.dumps(t_since)} }},
    {{ items: [], from: 2, cursor: "2", session_id: "s1", since: {json.dumps(t_since)} }},
    {{ items: [], from: 0, cursor: "0", session_id: "s2", since: {json.dumps(t_since_2)} }},
    {{ items: [], from: 0, cursor: "0", session_id: "s2", since: {json.dumps(t_since_2)} }},
    {{ items: [], from: 0, cursor: "0", session_id: "sub1" }},
    {{ items: [{{ kind: "user", ts: "2026-11-19T08:06:00.000Z", text: "sub" }}], from: 0, cursor: "1", session_id: "sub1" }},
  ];
  let idx = 0;
  const mod = loadTs({json.dumps(str(CHAT_TS))}, {{
    "../../api/http": {{
      getJSON: async () => replies[idx++],
    }},
  }});
  const ac = new AbortController();
  const p1 = await mod.loadChatFrom("/api/sessions/a/chat", null, ac.signal);
  const p2 = await mod.loadChatFrom("/api/sessions/a/chat", p1, ac.signal);
  const p3 = await mod.loadChatFrom("/api/sessions/a/chat", p2, ac.signal);
  const p4 = await mod.loadChatFrom("/api/sessions/a/chat", p3, ac.signal);
  const sub1 = await mod.loadChatFrom("/api/sessions/a/subagents/sub1/chat", null, ac.signal);
  const sub2 = await mod.loadChatFrom("/api/sessions/a/subagents/sub1/chat", sub1, ac.signal);
  console.log(JSON.stringify({{
    p1_since: p1.since,
    p2_since: p2.since,
    p2_len: p2.items.length,
    p3_same: p3 === p2,
    p3_since: p3.since,
    p4_sid: p4.session_id,
    p4_since: p4.since,
    sub2_has_since: sub2.since ?? null,
  }}));
}})();
"""
    got = run_frontend_node(script)
    assert got == {
        "p1_since": t_since,
        "p2_since": t_since,
        "p2_len": 2,
        "p3_same": True,
        "p3_since": t_since,
        "p4_sid": "s2",
        "p4_since": t_since_2,
        "sub2_has_since": None,
    }


PENDING_LIST_JS = TS_LOADER_JS + f"""
let clock;
const {{ PendingList }} = loadTs(
  {json.dumps(str(PENDING_LIST_TSX))},
  {{ react: {{ ...require("react"), useMemo: (compute) => compute() }}, "#board-ui": {{ useNow: () => clock }} }},
  new Set(["../attachments"])
);
function pendingEntries(queue, items, now, since, from = 0) {{
  clock = now;
  const bubbles = PendingList.type({{
    name: "test", sessions: new Set(["test"]), refreshQueue: async () => {{}},
    queue, items, since, from,
  }});
  return require("react").Children.toArray(bubbles).map(bubble => bubble.props.entry);
}}
"""


def test_pending_items_uses_since_when_chat_empty():
    """D2: the pending list for an empty chat hides 'sent' items with sent_ts < since while keeping 'failed', 'queued', and 'sent' items with sent_ts >= since."""
    t_clear = "2026-11-19T08:10:00.000Z"
    t_now = "2026-11-19T08:10:30.000Z"
    script = PENDING_LIST_JS + f"""
const queue = [
  {{ id: "old-sent", text: "before clear", state: "sent", ts: "2026-11-19T08:09:50.000Z", sent_ts: "2026-11-19T08:09:55.000Z", reason: null }},
  {{ id: "old-failed", text: "failed before clear", state: "failed", ts: "2026-11-19T08:09:40.000Z", sent_ts: null, reason: "boom" }},
  {{ id: "old-failed-with-sent-ts", text: "failed later", state: "failed", ts: "2026-11-19T08:09:45.000Z", sent_ts: "2026-11-19T08:09:46.000Z", reason: "not seen" }},
  {{ id: "at-clear-sent", text: "exactly at clear", state: "sent", ts: "2026-11-19T08:09:59.000Z", sent_ts: {json.dumps(t_clear)}, reason: null }},
  {{ id: "after-clear-sent", text: "after clear", state: "sent", ts: "2026-11-19T08:10:05.000Z", sent_ts: "2026-11-19T08:10:06.000Z", reason: null }},
  {{ id: "after-clear-queued", text: "still queued", state: "queued", ts: "2026-11-19T08:10:10.000Z", sent_ts: null, reason: null }},
  {{ id: "old-cancelled", text: "cancelled", state: "cancelled", ts: "2026-11-19T08:10:01.000Z", sent_ts: null, reason: null }},
];
const got = pendingEntries(queue, [], Date.parse({json.dumps(t_now)}), {json.dumps(t_clear)});
console.log(JSON.stringify(got.map((item) => item.id)));
"""
    got_ids = run_frontend_node(script)
    assert got_ids == ["old-failed", "old-failed-with-sent-ts", "at-clear-sent", "after-clear-sent", "after-clear-queued"]


def test_pending_items_falls_back_to_first_item_without_since():
    """D2: when since is null or omitted, the pending list uses the first loaded timestamp so non-empty items still hide older 'sent' entries and empty items keep recent 'sent' entries."""
    t_first = "2026-11-19T08:10:00.000Z"
    t_now = "2026-11-19T08:10:30.000Z"
    script = PENDING_LIST_JS + f"""
const queue = [
  {{ id: "older-sent", text: "old send", state: "sent", ts: "2026-11-19T08:09:50.000Z", sent_ts: "2026-11-19T08:09:55.000Z", reason: null }},
  {{ id: "newer-sent", text: "new send", state: "sent", ts: "2026-11-19T08:10:01.000Z", sent_ts: "2026-11-19T08:10:02.000Z", reason: null }},
];
const items = [{{ kind: "user", ts: {json.dumps(t_first)}, text: "first in chat" }}];
const now = Date.parse({json.dumps(t_now)});
console.log(JSON.stringify({{
  withNull: pendingEntries(queue, items, now, null).map((x) => x.id),
  withUndef: pendingEntries(queue, items, now, undefined).map((x) => x.id),
  emptyNoSince: pendingEntries(queue, [], now, null).map((x) => x.id),
}}));
"""
    got = run_frontend_node(script)
    assert got == {
        "withNull": ["newer-sent"],
        "withUndef": ["newer-sent"],
        "emptyNoSince": ["older-sent", "newer-sent"],
    }


def test_pending_items_expired_sent_does_not_take_newer_same_text_item():
    """Live board: an expired sent entry (u1515) must not take today's "yes" chat item that the newer send u1594 owns; and when only yesterday's item is loaded, u1515 alone is matched and not pending."""
    script = PENDING_LIST_JS + f"""
const since = "2026-11-24T08:47:00.000Z";
const u1515 = {{ id: "u1515", text: "yes", state: "sent", ts: "2026-11-24T16:50:50.000Z", sent_ts: "2026-11-24T16:50:56.000Z", reason: null }};
const u1594 = {{ id: "u1594", text: "yes", state: "sent", ts: "2026-11-25T14:58:40.000Z", sent_ts: "2026-11-25T14:58:43.728Z", reason: null }};
const yesterdayYes = {{ kind: "user", ts: "2026-11-24T16:50:57.000Z", text: "yes" }};
const todayYes = {{ kind: "user", ts: "2026-11-25T14:58:44.789Z", text: "yes" }};
const todayReply = {{ kind: "assistant", ts: "2026-11-25T14:59:10.000Z", text: "ok" }};
const todayNext = {{ kind: "user", ts: "2026-11-25T14:59:30.000Z", text: "next" }};
const now1 = Date.parse("2026-11-25T15:02:00.000Z");
const now2 = Date.parse("2026-11-24T16:52:00.000Z");
console.log(JSON.stringify({{
  before_echo: pendingEntries([u1515, u1594], [], now1, since).map((x) => x.id),
  today_page: pendingEntries([u1515, u1594], [todayYes, todayReply, todayNext], now1, since).map((x) => x.id),
  yesterday_page: pendingEntries([u1515], [yesterdayYes], now2, since).map((x) => x.id),
}}));
"""
    got = run_frontend_node(script)
    assert got == {"before_echo": ["u1594"], "today_page": [], "yesterday_page": []}, got


def test_pending_items_clock_skew_hides_old_sent_and_keeps_active_states():
    """Lagging browser clock (now 2h behind server): sent items >10m older than newest server ts in items/queue are hidden, while queued, failed, waiting_behind, and recent sent remain visible."""
    t_since = "2026-11-25T08:00:00.000Z"
    t_now_lagging = "2026-11-25T13:00:00.000Z"
    script = PENDING_LIST_JS + f"""
const now = Date.parse({json.dumps(t_now_lagging)});
const since = {json.dumps(t_since)};

// Case 1: newest server timestamp comes from items (15:00:00Z, 2h ahead of browser now)
const queueWithItems = [
  {{ id: "old-sent", text: "ghost bubble", state: "sent", ts: "2026-11-25T14:49:50.000Z", sent_ts: "2026-11-25T14:49:59.000Z", reason: null }},
  {{ id: "waiting-empty", text: "waiting next", state: "sent", ts: "2026-11-25T14:00:00.000Z", sent_ts: "2026-11-25T14:00:05.000Z", reason: null, waiting_behind: [] }},
  {{ id: "waiting-behind", text: "waiting second", state: "sent", ts: "2026-11-25T13:30:00.000Z", sent_ts: "2026-11-25T13:30:05.000Z", reason: null, waiting_behind: [{{ kind: "user", ref: "waiting-empty" }}] }},
  {{ id: "old-queued", text: "still queued", state: "queued", ts: "2026-11-25T13:30:10.000Z", sent_ts: null, reason: null }},
  {{ id: "old-failed", text: "old failure", state: "failed", ts: "2026-11-25T13:30:20.000Z", sent_ts: "2026-11-25T13:30:25.000Z", reason: "boom" }},
  {{ id: "recent-sent", text: "genuinely recent", state: "sent", ts: "2026-11-25T14:54:55.000Z", sent_ts: "2026-11-25T14:55:00.000Z", reason: null }},
];
const items = [
  {{ kind: "user", ts: "2026-11-25T14:40:00.000Z", text: "unrelated prompt" }},
  {{ kind: "assistant", ts: "2026-11-25T15:00:00.000Z", text: "latest reply" }},
];

// Case 2: newest server timestamp comes from queue when items is empty
const queueOnly = [
  {{ id: "stale-sent-q", text: "older queue sent", state: "sent", ts: "2026-11-25T14:40:00.000Z", sent_ts: "2026-11-25T14:40:05.000Z", reason: null }},
  {{ id: "queued-q", text: "queued item", state: "queued", ts: "2026-11-25T13:10:00.000Z", sent_ts: null, reason: null }},
  {{ id: "failed-q", text: "failed item", state: "failed", ts: "2026-11-25T13:11:00.000Z", sent_ts: null, reason: "err" }},
  {{ id: "waiting-q", text: "waiting item", state: "sent", ts: "2026-11-25T13:12:00.000Z", sent_ts: "2026-11-25T13:12:05.000Z", reason: null, waiting_behind: [] }},
  {{ id: "fresh-sent-q", text: "newest queue sent", state: "sent", ts: "2026-11-25T14:59:55.000Z", sent_ts: "2026-11-25T15:00:00.000Z", reason: null }},
];

console.log(JSON.stringify({{
  fromItems: pendingEntries(queueWithItems, items, now, since, 0).map((x) => x.id),
  fromQueue: pendingEntries(queueOnly, [], now, since, 0).map((x) => x.id),
}}));
"""
    got = run_frontend_node(script)
    assert got == {
        "fromItems": ["waiting-empty", "waiting-behind", "old-queued", "old-failed", "recent-sent"],
        "fromQueue": ["queued-q", "failed-q", "waiting-q", "fresh-sent-q"],
    }, got


def test_pending_items_clock_skew_expired_sent_does_not_steal_newer_same_text_item():
    """Lagging browser clock: an expired sent entry (relative to newest server ts) must not steal a newer same-text chat item from a newer send in shownEntries."""
    script = PENDING_LIST_JS + f"""
const since = "2026-11-25T08:00:00.000Z";
const nowLagging = Date.parse("2026-11-25T13:00:00.000Z");
const oldYes = {{ id: "u1", text: "yes", state: "sent", ts: "2026-11-25T14:00:00.000Z", sent_ts: "2026-11-25T14:00:05.000Z", reason: null }};
const newYes = {{ id: "u2", text: "yes", state: "sent", ts: "2026-11-25T14:58:00.000Z", sent_ts: "2026-11-25T14:58:05.000Z", reason: null }};
const items = [
  {{ kind: "user", ts: "2026-11-25T14:58:06.000Z", text: "yes" }},
  {{ kind: "assistant", ts: "2026-11-25T15:00:00.000Z", text: "done" }},
];
const pending = (page) => pendingEntries([oldYes, newYes], page, nowLagging, since, 0).map((x) => x.id);
console.log(JSON.stringify({{
  withoutEcho: pending(items.filter((item) => item.kind !== "user")),
  withEcho: pending(items),
}}));
"""
    got = run_frontend_node(script)
    assert got == {"withoutEcho": ["u2"], "withEcho": []}, got


def test_pending_items_paged_tail_hides_sent_before_first_loaded_item():
    """Paged tail (from > 0): unmatched sent without waiting_behind and sent_ts < firstLoadedItem.ts is hidden even within 10m of now, while waiting_behind/queued/failed stay visible and from === 0 preserves since behavior."""
    script = PENDING_LIST_JS + f"""
const since = "2026-11-25T14:00:00.000Z";
const now = Date.parse("2026-11-25T14:06:00.000Z");
const items = [
  {{ kind: "assistant", ts: "2026-11-25T14:05:00.000Z", text: "loaded window start" }},
  {{ kind: "assistant", ts: "2026-11-25T14:05:30.000Z", text: "loaded window end" }},
];
const queue = [
  {{ id: "before-since-sent", text: "prior conversation", state: "sent", ts: "2026-11-25T13:59:00.000Z", sent_ts: "2026-11-25T13:59:05.000Z", reason: null }},
  {{ id: "pre-window-sent", text: "earlier in convo", state: "sent", ts: "2026-11-25T14:02:00.000Z", sent_ts: "2026-11-25T14:02:05.000Z", reason: null }},
  {{ id: "pre-window-waiting", text: "waiting driver", state: "sent", ts: "2026-11-25T14:02:10.000Z", sent_ts: "2026-11-25T14:02:15.000Z", reason: null, waiting_behind: [] }},
  {{ id: "pre-window-queued", text: "queued msg", state: "queued", ts: "2026-11-25T14:02:20.000Z", sent_ts: null, reason: null }},
  {{ id: "pre-window-failed", text: "failed msg", state: "failed", ts: "2026-11-25T14:02:30.000Z", sent_ts: "2026-11-25T14:02:31.000Z", reason: "err" }},
  {{ id: "at-window-sent", text: "at boundary", state: "sent", ts: "2026-11-25T14:04:59.000Z", sent_ts: "2026-11-25T14:05:00.000Z", reason: null }},
  {{ id: "in-window-sent", text: "after boundary", state: "sent", ts: "2026-11-25T14:05:20.000Z", sent_ts: "2026-11-25T14:05:25.000Z", reason: null }},
];
console.log(JSON.stringify({{
  paged: pendingEntries(queue, items, now, since, 20).map((x) => x.id),
  fromZero: pendingEntries(queue, items, now, since, 0).map((x) => x.id),
}}));
"""
    got = run_frontend_node(script)
    assert got == {
        "paged": ["pre-window-waiting", "pre-window-queued", "pre-window-failed", "at-window-sent", "in-window-sent"],
        "fromZero": ["pre-window-sent", "pre-window-waiting", "pre-window-queued", "pre-window-failed", "at-window-sent", "in-window-sent"],
    }, got


def test_pending_items_paged_tail_pre_window_sent_does_not_steal_same_text_item():
    """Paged tail (from > 0): a pre-window sent entry within 10m of now must not steal a newer same-text chat item from an in-window send."""
    script = PENDING_LIST_JS + f"""
const since = "2026-11-25T14:00:00.000Z";
const now = Date.parse("2026-11-25T14:06:00.000Z");
const items = [
  {{ kind: "assistant", ts: "2026-11-25T14:04:00.000Z", text: "window start" }},
  {{ kind: "user", ts: "2026-11-25T14:05:05.000Z", text: "continue" }},
];
const preWindow = {{ id: "u1", text: "continue", state: "sent", ts: "2026-11-25T14:01:00.000Z", sent_ts: "2026-11-25T14:01:05.000Z", reason: null }};
const inWindow = {{ id: "u2", text: "continue", state: "sent", ts: "2026-11-25T14:05:00.000Z", sent_ts: "2026-11-25T14:05:04.000Z", reason: null }};
const pending = (page) => pendingEntries([preWindow, inWindow], page, now, since, 10).map((x) => x.id);
console.log(JSON.stringify({{
  withoutEcho: pending(items.filter((item) => item.kind !== "user")),
  withEcho: pending(items),
}}));
"""
    got = run_frontend_node(script)
    assert got == {"withoutEcho": ["u2"], "withEcho": []}, got


# ---- D3: docs/roadmap.md

def test_roadmap_removes_safe_clear_old_sends_bug():
    """D3: docs/roadmap.md no longer lists the Safe compact old-sends bug."""
    text = ROADMAP_MD.read_text()
    assert "Bug: after a Safe compact the chat shows the old conversation's sends" not in text
