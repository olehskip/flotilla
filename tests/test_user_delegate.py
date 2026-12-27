"""Tests for specs/session-agents.md D2 & D3: removed user-delegate endpoints and historical event replay."""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from acp_fake import acp_dir, acp_jsonl, acp_op, install_acp_fake
from conftest import needs_screen, wait_for
from ctl_fixtures import json_body, post, start
from mcp_fixtures import connect, stable_id
from sdk_fixtures import sdk, sdk_new  # noqa: F401
from test_overdue_actions import _make_app
from test_starred import AUTH, add_session

from flotilla import sdk as sdk_mod, control
from flotilla.coordination import sends, tool_ops
from flotilla.api import sdk as api_sdk
from flotilla.log import EventLog, fold

HEADERS = {"Origin": "http://testserver"}


def _patch_runner_call(monkeypatch):
    calls: list[dict] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        calls.append(request)
        if request.get("op") == "tasks":
            return {"ok": True, "running": [], "running_delegates": []}
        return {"ok": True}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)
    return calls


# ---- D3: Historical replay compatibility for user-delegate events


def test_d3_fold_delegate_start_started_by_and_notify_session(tmp_path):
    """D3: historical delegate_start with started_by='user' and notify_session False/True folds and replays cleanly."""
    log = EventLog(tmp_path / "flotilla.db")
    events = [
        {
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "id": "id-w1",
            "name": "w1",
            "screen": "flotilla_w1",
            "dir": "/work/w1",
            "session_id": "conv-1",
            "ts": "2026-12-08T10:00:00.000Z",
        },
        {
            "type": "delegate_start",
            "id": "d1",
            "session": "id-w1",
            "agent": "antigravity",
            "model": None,
            "access": "full",
            "cwd": "/work/w1",
            "prompt_head": "silent user chat",
            "started_by": "user",
            "notify_session": False,
            "ts": "2026-12-08T10:00:01.000Z",
        },
        {
            "type": "delegate_start",
            "id": "d2",
            "session": "id-w1",
            "agent": "antigravity",
            "model": "gemini-2.5-flash",
            "access": "edit",
            "cwd": "/work/w1",
            "prompt_head": "notifying user chat",
            "started_by": "user",
            "notify_session": True,
            "ts": "2026-12-08T10:00:02.000Z",
        },
        {
            "type": "delegate_end",
            "id": "d1",
            "status": "done",
            "tokens": {"input": 10, "output": 5},
            "duration": 1.0,
            "cost_usd": 0.001,
            "answer_head": "done silently",
            "files_changed": [],
            "error": None,
            "ts": "2026-12-08T10:00:03.000Z",
        },
        {
            "type": "delegate_send",
            "id": "d1",
            "prompt_head": "follow up",
            "ts": "2026-12-08T10:00:04.000Z",
        },
        {
            "type": "session_rename",
            "old": "w1",
            "new": "w1_renamed",
            "ts": "2026-12-08T10:00:05.000Z",
        },
    ]
    for ev in events:
        log.append(ev)

    replayed = fold(log.events)
    for board in (log.board, replayed):
        d1 = board["delegates"]["d1"]
        d2 = board["delegates"]["d2"]
        assert d1["started_by"] == "user"
        assert d1["notify_session"] is False
        assert d1["turns"] == 1
        assert d1["status"] == "running"
        assert d2["started_by"] == "user"
        assert d2["notify_session"] is True


def test_d3_fold_delegate_start_backward_compat_defaults(tmp_path):
    """D3: legacy delegate_start events without started_by or notify_session default to started_by='agent' and notify_session=True."""
    log = EventLog(tmp_path / "flotilla.db")
    log.append(
        {
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "id": "id-w1",
            "name": "w1",
            "screen": "flotilla_w1",
            "dir": "/work/w1",
            "session_id": "conv-1",
            "ts": "2026-12-08T10:00:00.000Z",
        }
    )
    log.append(
        {
            "type": "delegate_start",
            "id": "d1",
            "session": "id-w1",
            "agent": "antigravity",
            "model": "gemini-2.5-pro",
            "access": "full",
            "cwd": "/work/w1",
            "prompt_head": "legacy agent run",
            "ts": "2026-12-08T10:00:01.000Z",
        }
    )

    for board in (log.board, fold(log.events)):
        row = board["delegates"]["d1"]
        assert row["started_by"] == "agent"
        assert row["notify_session"] is True


def test_d3_fold_delegate_start_notify_lifecycle_and_delegate_notify(tmp_path):
    """D3: historical delegate_start notify_lifecycle and delegate_notify events fold cleanly across replay and ?at=."""
    log = EventLog(tmp_path / "flotilla.db")
    events = [
        {
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "id": "id-w1",
            "name": "w1",
            "screen": "flotilla_w1",
            "dir": "/work/w1",
            "session_id": "conv-1",
            "ts": "2026-12-08T11:00:00.000Z",
        },
        {
            "type": "delegate_start",
            "id": "d1",
            "session": "id-w1",
            "agent": "antigravity",
            "model": None,
            "access": "full",
            "cwd": "/work/w1",
            "prompt_head": "legacy run without notify_lifecycle",
            "ts": "2026-12-08T11:00:01.000Z",
        },
        {
            "type": "delegate_start",
            "id": "d2",
            "session": "id-w1",
            "agent": "antigravity",
            "model": None,
            "access": "full",
            "cwd": "/work/w1",
            "prompt_head": "user lifecycle run",
            "started_by": "user",
            "notify_session": False,
            "notify_lifecycle": True,
            "ts": "2026-12-08T11:00:02.000Z",
        },
        {
            "type": "delegate_notify",
            "id": "d1",
            "notify_lifecycle": True,
            "ts": "2026-12-08T11:00:03.000Z",
        },
        {
            "type": "delegate_notify",
            "id": "d2",
            "notify_session": True,
            "ts": "2026-12-08T11:00:04.000Z",
        },
        {
            "type": "delegate_notify",
            "id": "d999",
            "notify_session": True,
            "notify_lifecycle": True,
            "ts": "2026-12-08T11:00:05.000Z",
        },
        {
            "type": "delegate_notify",
            "id": "d1",
            "notify_session": False,
            "unknown_flag": "ignored",
            "ts": "2026-12-08T11:00:06.000Z",
        },
        {
            "type": "delegate_notify",
            "id": "d2",
            "notify_session": False,
            "notify_lifecycle": False,
            "ts": "2026-12-08T11:00:07.000Z",
        },
    ]
    for ev in events:
        log.append(ev)

    for board in (log.board, fold(log.events)):
        assert "d999" not in board["delegates"]
        d1 = board["delegates"]["d1"]
        d2 = board["delegates"]["d2"]
        assert d1["notify_session"] is False
        assert d1["notify_lifecycle"] is True
        assert "unknown_flag" not in d1
        assert d2["notify_session"] is False
        assert d2["notify_lifecycle"] is False


# ---- D2: User-started delegate endpoints and functions removed


def test_d2_user_delegate_endpoints_and_symbols_removed(tmp_path, monkeypatch):
    """D2: POST /api/sessions/{name}/delegates and PATCH /api/sessions/{name}/delegates/{id} are removed (404/405), along with post_delegate, patch_delegate, StartDelegateRequest, PatchDelegateRequest, and control.patch_delegate."""
    for sym in ("post_delegate", "patch_delegate", "StartDelegateRequest", "PatchDelegateRequest"):
        assert not hasattr(api_sdk, sym), f"flotilla.api.sdk must not define {sym}"
    assert not hasattr(control, "patch_delegate"), "flotilla.control must not define patch_delegate"

    server, client, _ = _make_app(tmp_path, monkeypatch)
    (tmp_path / "caller").mkdir(parents=True, exist_ok=True)
    add_session(server, tmp_path, "caller", running=True)
    link = SimpleNamespace(connected=True, busy=False, input_queue=[], running_delegates=[])
    monkeypatch.setattr(server, "link", lambda n: link if n == "caller" else None)
    calls = _patch_runner_call(monkeypatch)

    r_post = client.post(
        "/api/sessions/caller/delegates",
        json={"prompt": "user delegate"},
        auth=AUTH,
        headers=HEADERS,
    )
    assert r_post.status_code in (404, 405), (r_post.status_code, r_post.text)

    r_patch = client.patch(
        "/api/sessions/caller/delegates/d1",
        json={"notify_session": True},
        auth=AUTH,
        headers=HEADERS,
    )
    assert r_patch.status_code in (404, 405), (r_patch.status_code, r_patch.text)
    assert calls == []
    assert [e for e in server.log.events if e["type"] in ("delegate_start", "delegate_notify")] == []


def test_d2_agent_delegate_defaults_to_started_by_agent_and_notify_true(tmp_path, monkeypatch):
    """D2: agent-started MCP delegate() calls control.start_delegate with started_by='agent' and notify_session=True."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    (tmp_path / "caller").mkdir(parents=True, exist_ok=True)
    add_session(server, tmp_path, "caller", running=True)
    link = SimpleNamespace(connected=True, busy=False, input_queue=[], running_delegates=[])
    monkeypatch.setattr(server, "link", lambda n: link if n == "caller" else None)
    _patch_runner_call(monkeypatch)

    rc, msg = asyncio.run(tool_ops.answer_tool(server, "caller", {"tool": "delegate", "args": {"prompt": "agent work"}}))
    assert rc == 0, msg
    row = server.log.board["delegates"]["d1"]
    assert row["started_by"] == "agent"
    assert row["notify_session"] is True

    sub = client.get("/api/sessions/caller/subagents", auth=AUTH).json()[0]
    assert sub["started_by"] == "agent"
    assert sub["notify_session"] is True


def test_d2_board_exposes_delegate_agy_setting(tmp_path, monkeypatch):
    """D2/Settings: GET /api/board still exposes delegate_agy for agent-to-agent delegates."""
    _, client, _ = _make_app(tmp_path, monkeypatch)

    r0 = client.get("/api/board", auth=AUTH)
    assert r0.status_code == 200
    assert r0.json()["delegate_agy"] is True

    r_off = client.post("/api/settings", json={"delegate_agy": False}, auth=AUTH, headers=HEADERS)
    assert r_off.status_code == 200
    assert client.get("/api/board", auth=AUTH).json()["delegate_agy"] is False


def test_d2_subagent_send_queued_vs_sent_response(tmp_path, monkeypatch):
    """D2/D5: control.subagent_send on a running delegate queues via mid-turn hook (expect_running=True, send_id='s<n>', state='queued', sent_ts=None), and on an idle delegate launches a follow-up turn with turn_seq (state='sent', sent_ts!=None)."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    try:
        board_id, _ = add_session(server, tmp_path, "caller", running=True, status="idle")
        link = SimpleNamespace(connected=True, busy=False, input_queue=[], running_delegates=["d1"])
        monkeypatch.setattr(server, "link", lambda n: link if n == "caller" else None)
        server.log.append(
            {
                "type": "delegate_start",
                "id": "d1",
                "session": board_id,
                "agent": "antigravity",
                "model": None,
                "access": "full",
                "cwd": str(tmp_path / "caller"),
                "prompt_head": "initial run",
            }
        )
        server.delegate_turn_seqs["d1"] = 1

        calls: list[dict] = []

        async def fake_runner_call(srv, session, request, *args, **kwargs):
            calls.append(dict(request))
            if request.get("expect_running"):
                return {"ok": True, "queued": True, "id": "d1", "status": "running"}
            return {"ok": True, "queued": False, "id": "d1", "status": "running", "turn_seq": request["turn_seq"]}

        for mod in (sdk_mod, control, sends, tool_ops):
            monkeypatch.setattr(mod, "runner_call", fake_runner_call)

        queued_res = asyncio.run(control.subagent_send(server, "caller", "d1", "while busy"))
        assert calls[-1]["op"] == "delegate_send"
        assert calls[-1].get("expect_running") is True
        assert str(calls[-1].get("send_id", "")).startswith("s"), calls[-1]
        assert queued_res["state"] == "queued"
        assert queued_res["sent_ts"] is None
        assert queued_res["via"] == "hook"
        assert queued_res["id"] == calls[-1]["send_id"]

        server.log.append(
            {
                "type": "delegate_end",
                "id": "d1",
                "status": "done",
                "turns_added": 1,
                "tokens": {},
                "duration": 0.5,
                "answer_head": "done",
                "files_changed": [],
                "error": None,
            }
        )
        link.running_delegates.clear()

        sent_res = asyncio.run(control.subagent_send(server, "caller", "d1", "when idle"))
        assert calls[-1]["op"] == "delegate_send"
        assert not calls[-1].get("expect_running")
        assert isinstance(calls[-1].get("turn_seq"), int) and calls[-1]["turn_seq"] >= 1, calls[-1]
        assert calls[-1]["send_id"] == f"d-d1-{calls[-1]['turn_seq']}", calls[-1]
        assert sent_res["state"] == "sent"
        assert sent_res["sent_ts"] is not None
        assert sent_res["via"] == "hook"
        assert sent_res["id"] == calls[-1]["send_id"]
    finally:
        server.log.db.close()


@needs_screen
def test_d2_post_subagents_send_returns_queued_while_running_and_sent_when_idle(sdk, monkeypatch):
    """D2/D5: POST /api/sessions/{name}/subagents/{id}/send returns state='queued' and sent_ts=None while an ACP turn is held running, and state='sent' with non-None sent_ts once idle."""
    install_acp_fake(sdk)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    start(sdk)

    n, _ = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)
    tools = connect(sdk, n)

    r1 = tools.call("delegate", prompt="turn 1 [hold]", wait_seconds=0)
    run_id = r1["id"]
    meta_path = sdk.state / "delegates" / fid / f"{run_id}.json"
    assert wait_for(meta_path.exists, 10, 0.05)
    acp_sid = json.loads(meta_path.read_text())["acp_session_id"]
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 1, 10, 0.05)

    st_busy, busy_body = post(sdk, f"/api/sessions/{n}/subagents/{run_id}/send", {"text": "queued followup"})
    assert st_busy == 200, busy_body
    assert busy_body["state"] == "queued"
    assert busy_body["sent_ts"] is None

    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: tools.call("delegate_result", id=run_id)["status"] == "done", 20, 0.1)
    assert len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) == 2

    st_idle, idle_body = post(sdk, f"/api/sessions/{n}/subagents/{run_id}/send", {"text": "idle followup"})
    assert st_idle == 200, idle_body
    assert idle_body["state"] == "sent"
    assert idle_body["sent_ts"] is not None
    assert wait_for(lambda: tools.call("delegate_result", id=run_id)["status"] == "done", 20, 0.1)
    assert wait_for(lambda: len(acp_jsonl(acp_dir(sdk, acp_sid) / "inbox.jsonl")) >= 3, 10, 0.05)
