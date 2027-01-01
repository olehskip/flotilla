"""Tests for specs/agy-midturn-queue.md (D1-D11 & Property): Antigravity mid-turn queue delivery for sessions & delegates."""

import asyncio
import base64
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp_fake import (
    acp_config,
    acp_dir,
    acp_hook_calls,
    acp_hook_injections,
    acp_inbox,
    acp_op,
    acp_op_async,
    acp_requests,
    acp_sid_of,
    install_acp_fake,
)
from conftest import REPO, needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import connect, stable_id
from sdk_fixtures import RunnerConn, inbox, runner_sock, sdk, sdk_new  # noqa: F401
from test_antigravity_driver import DriverEnv, agy_jsonl, read_jsonl
from test_delegate import (
    _delegate_acp_sid,
    _delegate_alerts,
    _delegate_transcript,
    _seed_finished_delegate,
    _setup_sdk_with_agy,
    _subagent_row,
)
from test_overdue_actions import _make_app
from test_queued_behind import waiting_behind
from test_r3_images import png
from test_agy_subagents_tab import _FRONTEND_REACT_HARNESS
from test_sessions_table import TS_DIR
from test_starred import AUTH, add_session

from flotilla import control, sdk as sdk_mod
from flotilla.coordination import delegates as delegates_mod, sends, tool_ops
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AcpDelegateClient, AntigravityDriver, OOB_WAKE_PROMPT
from flotilla.drivers.claude import peer_block
from flotilla.log import fold

FRONTEND = REPO / "frontend"
AGENTS_TAB_TSX = FRONTEND / "src" / "entities" / "sessions" / "AgentsTab.tsx"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def _plugin_dir(home: Path) -> Path:
    return home / ".gemini" / "config" / "plugins" / "flotilla-midturn"


def _make_delegate_client(
    env: DriverEnv,
    *,
    caller_id: str = "caller-1",
    run_id: str = "d1",
    access: str = "full",
    events: list[dict] | None = None,
    acp_sid_out: list[str] | None = None,
    acp_session_id: str | None = None,
) -> tuple[AcpDelegateClient, Path, list[dict]]:
    ev_list = events if events is not None else []
    tpath = env.state / "delegates" / caller_id / f"{run_id}.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)

    def _on_sid(acp_sid: str, model: str | None) -> None:
        if acp_sid_out is not None:
            acp_sid_out.append(acp_sid)

    client = AcpDelegateClient(
        transcript_path=tpath,
        emit=ev_list.append,
        cwd=str(env.cwd),
        add_dirs=[],
        role="worker",
        access=access,
        model=None,
        system_prompt=None,
        on_permission=lambda _: (True, None),
        on_tool_check=lambda _: None,
        on_session_id=_on_sid,
        acp_session_id=acp_session_id,
        run_id=run_id,
    )
    return client, tpath, ev_list


def _agy_session_with_fake(ctl_env, monkeypatch, name: str | None = None) -> tuple[str, str]:
    install_acp_fake(ctl_env)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl_env.state.mkdir(mode=0o700, exist_ok=True)
    ctl_env.state.chmod(0o700)
    start(ctl_env)
    sess_name = name or ctl_env.name()
    r = cli(ctl_env, "new", sess_name, "--driver", "antigravity", timeout=60)
    assert r.returncode == 0, r.stderr
    s = ctl_env.wait_session(sess_name, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    return sess_name, s["session_id"]


def _attach_fake_link(server, monkeypatch, names: set[str]):
    links = {n: SimpleNamespace(connected=True, busy=False, input_queue=[], running_delegates=[]) for n in names}
    monkeypatch.setattr(server, "link", lambda n: links.get(n))
    return links


def _seed_running_delegate(server, board_id: str, cwd: Path, run_id: str = "d1", *, started_by: str = "user") -> None:
    server.log.append(
        {
            "type": "delegate_start",
            "id": run_id,
            "session": board_id,
            "agent": "antigravity",
            "model": "gemini-2.5-pro",
            "access": "full",
            "cwd": str(cwd),
            "prompt_head": "initial task",
            "started_by": started_by,
            "notify_session": started_by == "agent",
            "notify_lifecycle": False,
        }
    )


def _seed_running_claude_subagent(server, board_id: str, agent_id: str = "a1b2c3d4") -> None:
    server.log.append(
        {
            "type": "subagent_start",
            "id": agent_id,
            "session": board_id,
            "type_name": "Explore",
            "description": "inspect",
        }
    )


# ---- Shared test setup & Interface


def test_shared_hook_plugin_installed_idempotently_and_socket_cleaned_on_stop(tmp_path, monkeypatch):
    """Shared setup/Interface: AntigravityDriver and AcpDelegateClient install flotilla-midturn plugin files
    atomically under $HOME/.gemini/config/plugins/flotilla-midturn/, pass 0600 FLOTILLA_AGY_MIDTURN_SOCK to agy acp,
    and remove the socket on stop."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    pdir = _plugin_dir(env.home)

    async def run():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg)
        sock_path = None
        try:
            assert json.loads((pdir / "plugin.json").read_text()) == {"name": "flotilla-midturn", "version": "1.0.0"}
            hooks = json.loads((pdir / "hooks.json").read_text())
            pre = hooks["flotilla-midturn"]["PreInvocation"]
            assert len(pre) == 1
            assert pre[0]["type"] == "command"
            assert pre[0]["timeout"] == 5
            assert "FLOTILLA_AGY_MIDTURN_SOCK" in pre[0]["command"]
            assert "-I ./hook.py" in pre[0]["command"]
            assert (pdir / "hook.py").exists()

            acp_sid = acp_sid_of(env, cfg.session_id)
            child_env = json.loads((acp_dir(env, acp_sid) / "env.json").read_text())
            sock_str = child_env.get("FLOTILLA_AGY_MIDTURN_SOCK")
            assert sock_str, child_env
            sock_path = Path(sock_str)
            assert sock_path.exists()
            assert (sock_path.stat().st_mode & 0o777) == 0o600
            assert (sock_path.parent.stat().st_mode & 0o777) == 0o700
        finally:
            await drv.stop()

        assert sock_path is not None and not sock_path.exists()

        # Idempotent repair if hook.py is altered, and AcpDelegateClient also binds its own socket
        (pdir / "hook.py").write_text("# corrupted\n")
        sids: list[str] = []
        client, _, _ = _make_delegate_client(env, acp_sid_out=sids)
        res = await client.run_turn("hello delegate", 15.0)
        assert res["status"] == "done"
        assert "socket" in (pdir / "hook.py").read_text()
        del_env = json.loads((acp_dir(env, sids[0]) / "env.json").read_text())
        del_sock = Path(del_env["FLOTILLA_AGY_MIDTURN_SOCK"])
        assert del_env["FLOTILLA_AGY_MIDTURN_SOCK"] != str(sock_path)
        assert not del_sock.exists()

    asyncio.run(run())


# ---- D1: Main session mid-turn user send via PreInvocation


def test_d1_main_session_midturn_user_send_via_pre_invocation_driver(tmp_path, monkeypatch):
    """D1: while AntigravityDriver turn is active, PreInvocation with matching conversationId injects queued text-only
    user send, flushes pending text, appends user record to JSONL, clears input_queue, and never resends or cancels."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send_with_ref("first [tool_hold]", [], ref="u0")
            await asyncio.to_thread(
                wait_for,
                lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1
                and any(e.get("type") == "status" and e.get("phase") == "tool" for e in events),
                10,
                0.05,
            )

            # Emit partial assistant text before hook, then queue a user send
            await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "emit", "notifications": [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "before hook"}}]},
            )
            await drv.send_with_ref("midturn user msg", [], ref="u1")
            await asyncio.to_thread(
                wait_for,
                lambda: [e["items"] for e in events if e.get("type") == "input_queue"][-1:] == [[{"kind": "user", "ref": "u1"}]],
                5,
                0.05,
            )

            hook_res = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert hook_res["injected"] == ["midturn user msg"], hook_res

            calls = acp_hook_calls(env, acp_sid)
            assert len(calls) == 1
            assert calls[0]["payload"]["hookEventName"] == "PreInvocation"
            assert calls[0]["payload"]["conversationId"] == acp_sid
            assert calls[0]["payload"]["cwd"] == cfg.cwd
            assert calls[0]["parsed"] == {"injectSteps": [{"userMessage": "midturn user msg"}]}

            assert [e["items"] for e in events if e.get("type") == "input_queue"][-1] == []

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(
                wait_for,
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                10,
                0.05,
            )

            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1
            assert acp_requests(env, acp_sid, "session/cancel") == []
            assert acp_requests(env, acp_sid, "session/close") == []
        finally:
            await drv.stop()

    asyncio.run(run())

    records = [r for r in read_jsonl(agy_jsonl(env.state, cfg.session_id)) if r.get("type") == "user"]
    reader = ChatReader()
    for r in read_jsonl(agy_jsonl(env.state, cfg.session_id)):
        reader.add(r)
    user_texts = [i["text"] for i in reader.items if i["kind"] == "user"]
    assert user_texts == ["first [tool_hold]", "midturn user msg"], records
    assert any(i["kind"] == "assistant" and "before hook" in i["text"] for i in reader.items), reader.items


@needs_screen
def test_d1_main_session_midturn_user_send_e2e_api_and_queue(ctl, monkeypatch):
    """D1: E2E serve + runner delivers queued user send mid-turn via PreInvocation, clears GET /queue, updates /chat,
    and never runs a second session/prompt or session/cancel."""
    n, sid = _agy_session_with_fake(ctl, monkeypatch)
    st1, _ = post(ctl, f"/api/sessions/{n}/send", {"text": "work [tool_hold]"})
    assert st1 == 200
    ctl.wait_session(n, {"status": "busy"}, timeout=20)
    acp_sid = acp_sid_of(ctl, sid)

    st2, send2 = post(ctl, f"/api/sessions/{n}/send", {"text": "midturn e2e msg"})
    assert st2 == 200
    assert wait_for(lambda: waiting_behind(ctl.get_json(f"/api/sessions/{n}/queue"), send2["id"]) == [], 10, 0.1)

    res = acp_op(ctl, acp_sid, {"op": "pre_invocation"})
    assert res["injected"] == ["midturn e2e msg"], res
    assert wait_for(lambda: waiting_behind(ctl.get_json(f"/api/sessions/{n}/queue"), send2["id"]) is None, 10, 0.1)

    acp_op(ctl, acp_sid, {"op": "release"})
    ctl.wait_session(n, {"status": "idle"}, timeout=20)
    assert len(acp_requests(ctl, acp_sid, "session/prompt")) == 1
    assert acp_requests(ctl, acp_sid, "session/cancel") == []
    chat_items = ctl.get_json(f"/api/sessions/{n}/chat")["items"]
    assert [i["text"] for i in chat_items if i["kind"] == "user"] == ["work [tool_hold]", "midturn e2e msg"]


# ---- D2: Main session mid-turn peer message and alert


def test_d2_main_session_midturn_peer_message_and_alert(tmp_path, monkeypatch):
    """D2: peer(text, meta) with from and board alert without from queued mid-turn are injected via PreInvocation as
    peer_block(text, meta), recorded in JSONL as user records parsed by ChatReader as message/alert, cleared from
    input_queue, and not re-sent via session/prompt."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    peer_meta = {"from": "lead", "kind": "ask", "id": "m580"}
    alert_meta = {"kind": "session"}

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send("work [tool_hold]", [])
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)

            await drv.peer("check CI", peer_meta)
            await drv.peer("lead stopped.", alert_meta)
            want_q = [{"kind": "peer", "ref": "m580"}, {"kind": "alert", "ref": None}]
            await asyncio.to_thread(
                wait_for,
                lambda: [e["items"] for e in events if e.get("type") == "input_queue"][-1:] == [want_q],
                5,
                0.05,
            )

            hook_res = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            want_blocks = [peer_block("check CI", peer_meta), peer_block("lead stopped.", alert_meta)]
            assert hook_res["injected"] == want_blocks, hook_res
            assert [e["items"] for e in events if e.get("type") == "input_queue"][-1] == []

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(
                wait_for,
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                10,
                0.05,
            )
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1
        finally:
            await drv.stop()

    asyncio.run(run())

    reader = ChatReader()
    for r in read_jsonl(agy_jsonl(env.state, cfg.session_id)):
        reader.add(r)
    msg_items = [i for i in reader.items if i["kind"] == "message"]
    alert_items = [i for i in reader.items if i["kind"] == "alert"]
    assert len(msg_items) == 1 and msg_items[0]["from"] == "lead" and msg_items[0]["text"] == "check CI", msg_items
    assert len(alert_items) == 1 and alert_items[0]["text"] == "lead stopped.", alert_items


# ---- D3: Main session next-turn fallback


@needs_screen
def test_d3_main_session_next_turn_fallback_after_no_subsequent_pre_invocation(ctl, monkeypatch):
    """D3: items queued after the turn's last PreInvocation stay in input_queue (waiting_behind in GET /queue), never
    call session/cancel, and run via _prompt_loop in arrival order after session/prompt returns."""
    n, sid = _agy_session_with_fake(ctl, monkeypatch)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "busy [tool_hold]"})[0] == 200
    ctl.wait_session(n, {"status": "busy"}, timeout=20)
    acp_sid = acp_sid_of(ctl, sid)

    # Fire an empty PreInvocation before queuing, then queue u2 & u3 and release without another PreInvocation
    pre0 = acp_op(ctl, acp_sid, {"op": "pre_invocation"})
    assert pre0["calls"] and pre0["calls"][0]["parsed"] == {}, pre0
    assert pre0["injected"] == []

    st2, two = post(ctl, f"/api/sessions/{n}/send", {"text": "fallback two"})
    st3, three = post(ctl, f"/api/sessions/{n}/send", {"text": "fallback three"})
    assert (st2, st3) == (200, 200)
    assert wait_for(
        lambda: waiting_behind(ctl.get_json(f"/api/sessions/{n}/queue"), three["id"]) == [("user", two["id"])],
        10,
        0.1,
    )

    acp_op(ctl, acp_sid, {"op": "release"})
    ctl.wait_session(n, {"status": "idle"}, timeout=20)
    assert acp_inbox(ctl, sid) == ["busy [tool_hold]", "fallback two", "fallback three"]
    assert acp_requests(ctl, acp_sid, "session/cancel") == []
    assert waiting_behind(ctl.get_json(f"/api/sessions/{n}/queue"), two["id"]) is None
    assert waiting_behind(ctl.get_json(f"/api/sessions/{n}/queue"), three["id"]) is None


# ---- D4: Main session multi-item FIFO and image-send ordering


def test_d4_multi_item_fifo_and_image_blocks_head_without_reordering(tmp_path, monkeypatch):
    """D4: PreInvocation pops contiguous text-only items in FIFO order, stops before an image-bearing send so the image
    send and any items behind it stay queued for _prompt_loop in arrival order, and writes base64 image blocks on turn start."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []
    shot = png((20, 140, 220))

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)

            # Part A: multiple text-only items [m1, m2] both consumed in FIFO order
            await drv.send_with_ref("turn0 [tool_hold]", [], ref="u0")
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)
            await drv.send_with_ref("m1", [], ref="u1")
            await drv.send_with_ref("m2", [], ref="u2")
            res_a = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert res_a["injected"] == ["m1", "m2"], res_a
            assert [e["items"] for e in events if e.get("type") == "input_queue"][-1] == []
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(
                wait_for,
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                10,
                0.05,
            )
            assert len(acp_requests(env, acp_sid, "session/prompt")) == 1

            # Part B: [t1, img_send, t3] -> PreInvocation takes only t1, stops before img_send; t3 stays behind img_send
            events.clear()
            await drv.send_with_ref("turn1 [tool_hold]", [], ref="u3")
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2, 10, 0.05)

            await drv.send_with_ref("t1", [], ref="u4")
            await drv.send_with_ref("img_send", [("image/png", shot)], ref="u5")
            await drv.send_with_ref("t3", [], ref="u6")
            res_b1 = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert res_b1["injected"] == ["t1"], res_b1
            assert [e["items"] for e in events if e.get("type") == "input_queue"][-1] == [
                {"kind": "user", "ref": "u5"},
                {"kind": "user", "ref": "u6"},
            ]

            # Another PreInvocation while img_send is still at head returns {} and leaves u5, u6 queued
            res_b2 = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert res_b2["injected"] == [], res_b2
            assert res_b2["calls"][-1]["parsed"] == {}, res_b2

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 4, 10, 0.05)
            await asyncio.to_thread(
                wait_for,
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                10,
                0.05,
            )

            prompts = [r["params"]["prompt"] for r in acp_requests(env, acp_sid, "session/prompt")]
            assert prompts[2] == [
                {"type": "text", "text": "img_send"},
                {"type": "image", "data": base64.b64encode(shot).decode(), "mimeType": "image/png"},
            ], prompts
            assert prompts[3] == [{"type": "text", "text": "t3"}], prompts
        finally:
            await drv.stop()

    asyncio.run(run())

    reader = ChatReader()
    for r in read_jsonl(agy_jsonl(env.state, cfg.session_id)):
        reader.add(r)
    users = [(i["text"], len(i.get("images") or [])) for i in reader.items if i["kind"] == "user"]
    assert users == [
        ("turn0 [tool_hold]", 0),
        ("m1", 0),
        ("m2", 0),
        ("turn1 [tool_hold]", 0),
        ("t1", 0),
        ("img_send", 1),
        ("t3", 0),
    ], users


@needs_screen
def test_d4_e2e_image_send_waiting_behind_and_uploads_cleanup(ctl, monkeypatch):
    """D4 / SR6: E2E image send keeps state/uploads/ file on disk while queued, stops PreInvocation consumption
    before it, preserves waiting_behind on subsequent text send, unlinks the upload once popped and delivered
    after the active turn ends, and delivers base64 image in chat."""
    n, sid = _agy_session_with_fake(ctl, monkeypatch)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "hold [tool_hold]"})[0] == 200
    ctl.wait_session(n, {"status": "busy"}, timeout=20)
    acp_sid = acp_sid_of(ctl, sid)

    shot = png((5, 90, 210))
    up_dir = ctl.state / "uploads" / sid
    up_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    shot_path = up_dir / "20261208T120000Z-shot.png"
    shot_path.write_bytes(shot)
    shot_path.chmod(0o600)

    assert post(ctl, f"/api/sessions/{n}/send", {"text": "before img"})[0] == 200
    st_img, img_send = post(ctl, f"/api/sessions/{n}/send", {"text": f"look img\n[image: {shot_path}]"})
    st_after, after_send = post(ctl, f"/api/sessions/{n}/send", {"text": "after img"})
    assert (st_img, st_after) == (200, 200)
    assert shot_path.exists(), "upload file was unlinked while image send was still queued"

    pre = acp_op(ctl, acp_sid, {"op": "pre_invocation"})
    assert pre["injected"] == ["before img"], pre

    def q():
        return ctl.get_json(f"/api/sessions/{n}/queue")

    assert wait_for(lambda: waiting_behind(q(), img_send["id"]) == [], 10, 0.1), q()
    assert wait_for(lambda: waiting_behind(q(), after_send["id"]) == [("user", img_send["id"])], 10, 0.1), q()
    assert shot_path.exists(), "upload file must stay on disk until the queued image send is popped"

    acp_op(ctl, acp_sid, {"op": "release"})
    ctl.wait_session(n, {"status": "idle"}, timeout=20)
    assert wait_for(lambda: not shot_path.exists(), 10, 0.05), "upload file was not unlinked after queued image send was delivered"

    chat_items = ctl.get_json(f"/api/sessions/{n}/chat")["items"]
    users = [(i["text"], len(i.get("images") or [])) for i in chat_items if i["kind"] == "user"]
    assert users == [
        ("hold [tool_hold]", 0),
        ("before img", 0),
        ("look img", 1),
        ("after img", 0),
    ], users
    img_idx = next(idx for idx, it in enumerate(chat_items) if it["kind"] == "user" and it["text"] == "look img")
    st_code, _, raw = ctl.http(f"/api/sessions/{n}/chat/{img_idx}/images/0")
    assert (st_code, raw) == (200, shot)


# ---- D5: Main session interrupt(), idle/stopping states, and wakeups


def test_d5_idle_interrupted_stopping_and_wakeup_not_injected(tmp_path, monkeypatch):
    """D5: PreInvocation returns {} without popping when _in_turn is False, _interrupted_turn is True, or _stopping
    is True; items queued before interrupt() run via _prompt_loop; wakeups from _enqueue_wakeup are never injected
    via PreInvocation."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def _query_hook_sock(sock_path: str, payload: dict) -> dict:
        reader, writer = await asyncio.open_unix_connection(sock_path)
        try:
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            return json.loads(raw.decode())
        finally:
            writer.close()
            await writer.wait_closed()

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            child_env = json.loads((acp_dir(env, acp_sid) / "env.json").read_text())
            sock_path = child_env["FLOTILLA_AGY_MIDTURN_SOCK"]

            # 1. Idle (_in_turn is False): even with an item in queue, socket replies {} without popping
            res_idle = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert res_idle["calls"] and res_idle["calls"][-1]["parsed"] == {}, res_idle

            # 2. Wakeup via _enqueue_wakeup while turn is active: never injected via PreInvocation
            await drv.send_with_ref("turn [tool_hold]", [], ref="u0")
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)

            await drv.send_with_ref("user before wake", [], ref="u1")
            drv._enqueue_wakeup(OOB_WAKE_PROMPT)
            await drv.send_with_ref("user after wake", [], ref="u2")

            res_w = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert res_w["injected"] == ["user before wake"], res_w
            res_w2 = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
            assert res_w2["injected"] == [], res_w2

            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 3, 10, 0.05)
            await asyncio.to_thread(
                wait_for,
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                10,
                0.05,
            )
            assert acp_inbox(env, cfg.session_id) == ["turn [tool_hold]", OOB_WAKE_PROMPT, "user after wake"]

            # 3. _interrupted_turn=True: PreInvocation returns {} without popping, item stays for _prompt_loop
            events.clear()
            await drv.send_with_ref("cancel me [tool_hold]", [], ref="u3")
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 4, 10, 0.05)
            await drv.send_with_ref("survives interrupt", [], ref="u4")

            # Simulate _interrupted_turn=True while turn is still active, check hook returns {}, then interrupt()
            drv._interrupted_turn = True
            got_interrupted = await _query_hook_sock(sock_path, {"conversationId": acp_sid, "hookEventName": "PreInvocation"})
            assert got_interrupted == {}, got_interrupted
            drv._interrupted_turn = False
            await drv.interrupt()

            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 5, 10, 0.05)
            await asyncio.to_thread(
                wait_for,
                lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                10,
                0.05,
            )
            assert acp_inbox(env, cfg.session_id)[-1] == "survives interrupt"

            # 4. _stopping=True: PreInvocation returns {} even if _in_turn is True
            drv._in_turn = True
            drv._stopping = True
            got_stopping = await _query_hook_sock(sock_path, {"conversationId": acp_sid, "hookEventName": "PreInvocation"})
            assert got_stopping == {}, got_stopping
            drv._in_turn = False
            drv._stopping = False
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D6: Hook isolation, concurrency, and fail-open behavior


def test_d6_hook_isolation_unset_sock_wrong_conv_and_concurrent_sessions(tmp_path, monkeypatch):
    """D6: unset/empty FLOTILLA_AGY_MIDTURN_SOCK prints {} and exits 0; mismatched or None conversationId leaves
    queues untouched; concurrent AntigravityDriver and AcpDelegateClient sharing $HOME do not cross-talk."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg1 = env.config(session_id="sess-1")
    cfg2 = env.config(session_id="sess-2")
    pdir = _plugin_dir(env.home)

    async def run():
        drv1 = AntigravityDriver(lambda _: None)
        drv2 = AntigravityDriver(lambda _: None)
        await drv1.start(cfg1)
        await drv2.start(cfg2)
        try:
            # 1. Unset and empty FLOTILLA_AGY_MIDTURN_SOCK -> {} and exit 0 without socket
            hooks = json.loads((pdir / "hooks.json").read_text())
            cmd = hooks["flotilla-midturn"]["PreInvocation"][0]["command"]
            for env_override in ({}, {"FLOTILLA_AGY_MIDTURN_SOCK": ""}):
                clean_env = {"PATH": os.environ["PATH"], **env_override}
                proc = await asyncio.to_thread(
                    subprocess.run,
                    ["/bin/sh", "-c", cmd],
                    input=json.dumps({"conversationId": "any", "hookEventName": "PreInvocation"}),
                    text=True,
                    capture_output=True,
                    cwd=str(pdir),
                    env=clean_env,
                    timeout=5,
                )
                assert proc.returncode == 0, proc.stderr
                assert json.loads(proc.stdout.strip()) == {}, proc.stdout

            acp1 = acp_sid_of(env, cfg1.session_id)
            acp2 = acp_sid_of(env, cfg2.session_id)
            sock1 = json.loads((acp_dir(env, acp1) / "env.json").read_text())["FLOTILLA_AGY_MIDTURN_SOCK"]
            sock2 = json.loads((acp_dir(env, acp2) / "env.json").read_text())["FLOTILLA_AGY_MIDTURN_SOCK"]
            assert sock1 != sock2

            await drv1.send_with_ref("s1 [tool_hold]", [], ref="u1")
            await drv2.send_with_ref("s2 [tool_hold]", [], ref="u2")
            await asyncio.to_thread(
                wait_for,
                lambda: len(acp_requests(env, acp1, "session/prompt")) == 1
                and len(acp_requests(env, acp2, "session/prompt")) == 1,
                10,
                0.05,
            )

            await drv1.send_with_ref("only for 1", [], ref="m1")
            await drv2.send_with_ref("only for 2", [], ref="m2")

            # 2. Wrong / None conversationId leaves queue untouched
            for bad_cid in (None, "oob-subagent-xyz", acp2):
                res_bad = await asyncio.to_thread(acp_op, env, acp1, {"op": "pre_invocation", "conversationId": bad_cid})
                assert res_bad["injected"] == [], (bad_cid, res_bad)
                assert res_bad["calls"][-1]["parsed"] == {}, (bad_cid, res_bad)

            # 3. Matching conversationId delivers only each session's own queue (plus concurrent delegate)
            del_sids: list[str] = []
            client, _, _ = _make_delegate_client(env, acp_sid_out=del_sids)
            del_task = asyncio.create_task(client.run_turn("del [tool_hold]", 20.0))
            await asyncio.to_thread(wait_for, lambda: len(del_sids) == 1, 10, 0.05)
            del_acp = del_sids[0]
            await asyncio.to_thread(
                wait_for,
                lambda: len(acp_requests(env, del_acp, "session/prompt")) == 1,
                10,
                0.05,
            )
            client.enqueue_user_message("ds1", "only for delegate")
            res_del_bad = await asyncio.to_thread(
                acp_op, env, del_acp, {"op": "pre_invocation", "conversationId": "oob-inner"}
            )
            assert res_del_bad["injected"] == []

            res1 = await asyncio.to_thread(acp_op, env, acp1, {"op": "pre_invocation"})
            assert res1["injected"] == ["only for 1"], res1
            res2 = await asyncio.to_thread(acp_op, env, acp2, {"op": "pre_invocation"})
            assert res2["injected"] == ["only for 2"], res2
            res_del = await asyncio.to_thread(acp_op, env, del_acp, {"op": "pre_invocation"})
            assert res_del["injected"] == ["only for delegate"], res_del

            for sid_rel in (acp1, acp2, del_acp):
                await asyncio.to_thread(acp_op, env, sid_rel, {"op": "release"})
            del_res = await del_task
            assert del_res["status"] == "done"
        finally:
            await drv1.stop()
            await drv2.stop()

    asyncio.run(run())


def test_d6_fail_open_missing_closed_timeout_socket_and_readonly_config(tmp_path, monkeypatch):
    """D6: missing/closed/timed-out FLOTILLA_AGY_MIDTURN_SOCK makes hook.py print {} and exit 0; read-only
    $HOME/.gemini/config never prevents AntigravityDriver.start or AcpDelegateClient.start_session from succeeding."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg_setup = env.config(session_id="setup")

    async def install_once():
        drv = AntigravityDriver(lambda _: None)
        await drv.start(cfg_setup)
        await drv.stop()

    asyncio.run(install_once())
    pdir = _plugin_dir(env.home)
    hook_py = pdir / "hook.py"
    stdin_payload = json.dumps({"conversationId": "acp-1", "hookEventName": "PreInvocation"})

    # 1. Missing socket
    r_missing = subprocess.run(
        [sys.executable, "-I", str(hook_py)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env={"PATH": os.environ["PATH"], "FLOTILLA_AGY_MIDTURN_SOCK": str(tmp_path / "nope.sock")},
        timeout=5,
    )
    assert r_missing.returncode == 0 and json.loads(r_missing.stdout.strip()) == {}

    # 2. Closed/listening-then-closed socket
    closed_sock = Path(tempfile.mkdtemp(prefix="fl-closed-")) / "c.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(closed_sock))
    s.close()
    try:
        r_closed = subprocess.run(
            [sys.executable, "-I", str(hook_py)],
            input=stdin_payload,
            text=True,
            capture_output=True,
            env={"PATH": os.environ["PATH"], "FLOTILLA_AGY_MIDTURN_SOCK": str(closed_sock)},
            timeout=5,
        )
        assert r_closed.returncode == 0 and json.loads(r_closed.stdout.strip()) == {}
    finally:
        shutil.rmtree(closed_sock.parent, ignore_errors=True)

    # 3. Socket timeout (server accepts and stalls >2s)
    stall_dir = Path(tempfile.mkdtemp(prefix="fl-stall-"))
    stall_sock = stall_dir / "s.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(stall_sock))
    srv.listen(1)
    done_ev = threading.Event()

    def _stall():
        try:
            conn, _ = srv.accept()
            done_ev.wait(4.0)
            conn.close()
        except OSError:
            pass

    t = threading.Thread(target=_stall, daemon=True)
    t.start()
    try:
        r_to = subprocess.run(
            [sys.executable, "-I", str(hook_py)],
            input=stdin_payload,
            text=True,
            capture_output=True,
            env={"PATH": os.environ["PATH"], "FLOTILLA_AGY_MIDTURN_SOCK": str(stall_sock)},
            timeout=5,
        )
        assert r_to.returncode == 0 and json.loads(r_to.stdout.strip()) == {}
    finally:
        done_ev.set()
        srv.close()
        t.join(timeout=2)
        shutil.rmtree(stall_dir, ignore_errors=True)

    # 4. Read-only $HOME/.gemini/config does not fail AntigravityDriver.start or AcpDelegateClient.start_session
    ro_home = tmp_path / "ro_home"
    ro_cfg = ro_home / ".gemini" / "config"
    ro_cfg.mkdir(parents=True)
    ro_cfg.chmod(0o555)
    monkeypatch.setenv("HOME", str(ro_home))
    try:
        async def start_both():
            drv = AntigravityDriver(lambda _: None)
            await drv.start(env.config(session_id="ro-drv"))
            await drv.stop()

            client, _, _ = _make_delegate_client(env, run_id="d-ro")
            acp_sid, _ = await client.start_session("hi")
            assert acp_sid
            await client.stop_run()

        asyncio.run(start_both())
    finally:
        ro_cfg.chmod(0o755)


# ---- D7: API & control.subagent_send for running d<n> delegates


@pytest.mark.parametrize("started_by", ["user", "agent"])
@pytest.mark.parametrize("delegate_agy", [True, False])
def test_d7_subagent_send_running_delegate_api_and_get_subagents(tmp_path, monkeypatch, started_by, delegate_agy):
    """D7: POST /api/sessions/{name}/subagents/d1/send for a running delegate (user or agent, regardless of
    delegate_agy) returns 200 SubagentSend with via='hook', logs subagent_send, calls runner delegate_send with
    send_id and expect_running=True, and GET /subagents lists sends in insertion order."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1", started_by=started_by)
    if not delegate_agy:
        server.log.append({"type": "setting", "key": "delegate_agy", "value": False, "ts": "2026-12-08T10:00:01.000Z"})

    calls: list[dict] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        calls.append(request)
        return {"ok": True, "queued": True, "id": "d1", "status": "running"}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    r1 = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "check parser"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1 == {
        "id": b1["id"],
        "text": "check parser",
        "via": "hook",
        "state": "queued",
        "ts": b1["ts"],
        "sent_ts": None,
        "reason": None,
    }
    assert b1["id"].startswith("s")
    assert len(calls) == 1
    assert calls[0] == {
        "op": "delegate_send",
        "id": "d1",
        "text": "check parser",
        "send_id": b1["id"],
        "expect_running": True,
    }
    send_evs = [e for e in server.log.events if e["type"] == "subagent_send"]
    assert len(send_evs) == 1 and send_evs[0]["via"] == "hook" and send_evs[0]["agent"] == "d1"

    r2 = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "second check"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()

    subs = client.get("/api/sessions/caller/subagents", auth=AUTH)
    assert subs.status_code == 200
    d1_row = next(row for row in subs.json() if row["id"] == "d1")
    assert d1_row["sends"] == [b1, b2], d1_row["sends"]


def test_d7_subagent_send_early_delivered_promotes_response_and_cleans_pending(tmp_path, monkeypatch):
    """D7: when subagent_delivered arrives while runner_call is awaiting, response already has state='sent' and
    sent_ts; failed runner_call cleans up pending_subagent_sends."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1")

    mode = {"deliver": True}

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        if mode["deliver"]:
            sdk_mod.record_subagent_sends(srv, [request["send_id"]], True)
            return {"ok": True, "queued": True, "id": "d1", "status": "running"}
        return {"ok": False, "error": "runner failed"}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    r_ok = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "fast delivery"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["state"] == "sent" and body["sent_ts"] is not None, body
    assert body["id"] not in server.pending_subagent_sends
    assert body["id"] not in server.early_delivered_subagent_sends

    # Unknown send_id not in pending_subagent_sends is not stored in early_delivered_subagent_sends
    sdk_mod.record_subagent_sends(server, ["s999"], True)
    assert "s999" not in server.early_delivered_subagent_sends

    # Failed RPC discards send_id from pending/early sets
    mode["deliver"] = False
    r_err = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "will fail"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r_err.status_code == 409, r_err.text
    assert server.pending_subagent_sends == set()
    assert server.early_delivered_subagent_sends == set()


def test_d7_running_delegate_refusals_and_mcp_still_refused(tmp_path, monkeypatch):
    """D7: POST /subagents/{id}/send refuses empty text, stopped/reloading/busy caller, unknown id, while accepting
    running delegate; MCP tool_ops.call_delegate_send queues follow-ups on a running delegate with turn_seq."""
    server, client, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1")

    rpc_calls: list[dict] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        rpc_calls.append(dict(request))
        return {"ok": True, "queued": True, "id": "d1", "status": "running", "turn_seq": request.get("turn_seq")}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    # Running delegate works over HTTP API
    r_ok = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "ok msg"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r_ok.status_code == 200, r_ok.text

    # MCP delegate_send queues follow-up on a running delegate with turn_seq
    rc, msg = asyncio.run(
        tool_ops.answer_tool(
            server,
            "caller",
            {"tool": "delegate_send", "args": {"id": "d1", "text": "queued via mcp", "wait_seconds": 0}},
        )
    )
    assert rc == 0, (rc, msg)
    mcp_body = json.loads(msg)
    assert mcp_body["id"] == "d1" and mcp_body["status"] == "running", mcp_body
    assert rpc_calls[-1]["op"] == "delegate_send"
    assert isinstance(rpc_calls[-1].get("turn_seq"), int) and rpc_calls[-1]["turn_seq"] >= 1, rpc_calls[-1]

    # Empty / whitespace text -> 409 "empty text"
    r_empty = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "   \n"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r_empty.status_code == 409 and "empty text" in r_empty.json()["detail"]

    # Unknown delegate -> 404
    r_unk = client.post(
        "/api/sessions/caller/subagents/d99/send",
        json={"text": "hello"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r_unk.status_code == 404

    # Reloading -> 409
    server.reloading.add("caller")
    try:
        r_rel = client.post(
            "/api/sessions/caller/subagents/d1/send",
            json={"text": "hello"},
            auth=AUTH,
            headers={"Origin": "http://testserver"},
        )
        assert r_rel.status_code == 409
    finally:
        server.reloading.discard("caller")

    # Busy (stop/reload/clear/restore/compact) -> 409
    server.busy["caller"] = "reload"
    try:
        r_busy = client.post(
            "/api/sessions/caller/subagents/d1/send",
            json={"text": "hello"},
            auth=AUTH,
            headers={"Origin": "http://testserver"},
        )
        assert r_busy.status_code == 409
    finally:
        server.busy.pop("caller", None)

    # Stopped caller -> 409 "{name} is not running"
    server.log.append({
        "type": "session_state",
        "name": "caller",
        "running": False,
        "status": "unknown",
        "session_id": server.log.board["sessions"]["caller"]["session_id"],
        "cwd": str(caller_dir),
        "ts": "2026-12-08T10:01:00.000Z",
    })
    r_stop = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "hello"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert r_stop.status_code == 409 and "caller is not running" in r_stop.json()["detail"]


# ---- D8: Running delegate mid-turn delivery via PreInvocation


@needs_screen
@pytest.mark.parametrize("access", ["full", "edit", "read"])
def test_d8_running_delegate_midturn_delivery_all_access_modes_e2e(sdk, monkeypatch, access):
    """D8: in full/edit/read access modes, queued sends to a running delegate are injected via PreInvocation, flush
    thought/text parts, record user lines without internalWake, mark subagent_send_state 'sent', and end in turns=1."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, _ = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)

    created = connect(sdk, n).call("delegate", prompt="run task [tool_hold]", access=access, wait_seconds=0)
    assert created["id"] == "d1" and created["status"] == "running", created
    acp_sid = _delegate_acp_sid(sdk, fid, "d1")
    assert wait_for(lambda: len(acp_requests(sdk, acp_sid, "session/prompt")) == 1, 10, 0.05)

    # Emit thought + partial text before injection
    acp_op(
        sdk,
        acp_sid,
        {
            "op": "emit",
            "notifications": [
                {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "pre-hook thought"}},
                {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "pre-hook partial"}},
            ],
        },
    )
    acp_config(sdk, tool_hold_final_text="post-hook final answer")

    st1, s1 = post(sdk, f"/api/sessions/{n}/subagents/d1/send", {"text": "first midturn"})
    st2, s2 = post(sdk, f"/api/sessions/{n}/subagents/d1/send", {"text": "second midturn"})
    assert (st1, st2) == (200, 200)
    assert (s1["via"], s1["state"]) == ("hook", "queued")
    assert (s2["via"], s2["state"]) == ("hook", "queued")

    hook_res = acp_op(sdk, acp_sid, {"op": "pre_invocation"})
    assert hook_res["injected"] == ["first midturn", "second midturn"], hook_res

    assert wait_for(
        lambda: [s["state"] for s in (_subagent_row(sdk, n, "d1") or {}).get("sends", [])] == ["sent", "sent"],
        10,
        0.1,
    )
    row = _subagent_row(sdk, n, "d1")
    assert all(s["sent_ts"] is not None for s in row["sends"]), row["sends"]

    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: (_subagent_row(sdk, n, "d1") or {}).get("status") == "done", 15, 0.1)
    done_row = _subagent_row(sdk, n, "d1")
    assert done_row["turns"] == 1, done_row
    end_evs = [e for e in events_of(sdk, "delegate_end") if e.get("id") == "d1"]
    assert end_evs, "missing delegate_end event"
    delegate_end = end_evs[-1]
    assert "post-hook final answer" in (delegate_end.get("answer_head") or ""), delegate_end
    assert "pre-hook partial" not in (delegate_end.get("answer_head") or ""), delegate_end
    assert len(acp_requests(sdk, acp_sid, "session/prompt")) == 1

    # Verify JSONL ordering: thought + partial text flushed BEFORE injected user records, and no internalWake
    tpath = _delegate_transcript(sdk, fid, "d1")
    recs = read_jsonl(tpath)
    user_recs = [
        r
        for r in recs
        if r.get("type") == "user"
        and any(isinstance(b, dict) and b.get("type") == "text" for b in (r.get("message", {}).get("content") or ()))
    ]
    assert len(user_recs) == 3, user_recs
    for u in user_recs[1:]:
        assert "internalWake" not in u, u
    reader = ChatReader()
    for r in recs:
        reader.add(r)
    summary = [(i["kind"], i.get("text")) for i in reader.items if i["kind"] in ("thinking", "assistant", "user")]
    idx_thought = next(idx for idx, it in enumerate(summary) if it[0] == "thinking" and "pre-hook thought" in it[1])
    idx_partial = next(idx for idx, it in enumerate(summary) if it[0] == "assistant" and "pre-hook partial" in it[1])
    idx_u1 = next(idx for idx, it in enumerate(summary) if it == ("user", "first midturn"))
    idx_u2 = next(idx for idx, it in enumerate(summary) if it == ("user", "second midturn"))
    assert idx_thought < idx_u1 and idx_partial < idx_u1 < idx_u2, summary


def test_d8_delegate_midturn_resets_child_wait_prompt_kind_and_answer_state(tmp_path, monkeypatch):
    """D8: mid-turn PreInvocation injection on AcpDelegateClient resets prompt_kind away from 'child_wait', clears
    _turn_text, and resets last_answer/status_note/empty_retries before final answer classification."""
    env = DriverEnv(tmp_path, monkeypatch)
    monkeypatch.setattr(antigravity, "CHILD_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.02)
    monkeypatch.setattr(antigravity, "STUCK_STEP_SECONDS", 60.0)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))

    sids: list[str] = []
    events: list[dict] = []
    client, tpath, _ = _make_delegate_client(env, events=events, acp_sid_out=sids)

    async def run_clean():
        acp_config(
            env,
            prompt_replies={"2": "child_wait [tool_hold]"},
            tool_hold_final_text="Handled new user instruction.",
        )
        task = asyncio.create_task(client.run_turn("initial [tool_hold]", 20.0))
        await asyncio.to_thread(wait_for, lambda: len(sids) == 1, 10, 0.05)
        acp_sid = sids[0]
        await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)

        spawned = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "spawn_child", "timeout": 10.0})
        db_path = agy_home / "conversations" / f"{acp_sid}.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, status INTEGER)")
            conn.execute("INSERT INTO steps (idx, status) VALUES (1, 1)")
            conn.commit()

        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        # Wait for child_wait prompt (prompt #2) to enter [tool_hold]
        await asyncio.to_thread(
            wait_for,
            lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2,
            10,
            0.05,
        )
        # Ensure child is STILL running, inject user message mid-turn via PreInvocation, and emit a plain text reply!
        client.enqueue_user_message("s1", "new instruction")
        hook_res = await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
        assert hook_res["injected"] == ["new instruction"], hook_res
        # In prompt 2, release [tool_hold] while child is still alive (if prompt_kind were still child_wait,
        # a no-tool-call reply while child runs would be treated as status_note and wait again; resetting prompt_kind
        # makes it finish with "Handled new user instruction.")
        await asyncio.to_thread(
            acp_op,
            env,
            acp_sid,
            {"op": "finish_child", "pid": spawned["pid"], "db_path": str(db_path), "on_exit_db_steps": [(1, 3)]},
        )
        # Actually, test WITH child still alive at release, then finish_child? No, even after finish_child or before:
        # Wait: let's check prompt 2's reply text in result! Before PreInvocation, prompt 1 had answer "tool_hold done";
        # prompt 2 is child_wait (status_note only unless reset). With reset, "Handled new user instruction." is the answer!
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        res = await asyncio.wait_for(task, timeout=10.0)
        assert res["status"] == "done", res
        assert res["answer"] == "Handled new user instruction.", res

    asyncio.run(run_clean())


# ---- D9: Running delegate next-turn fallback & async-wait wakeup


@needs_screen
def test_d9_running_delegate_next_turn_fallback_e2e(sdk, monkeypatch):
    """D9: queued sends when session/prompt ends without another PreInvocation run sequentially inside the same
    run_turn via session/prompt, emit subagent_delivered, write user JSONL without internalWake, and only emit
    delegate_end after the queue drains."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, _ = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)

    created = connect(sdk, n).call("delegate", prompt="first [hold]", wait_seconds=0)
    assert created["id"] == "d1" and created["status"] == "running", created
    acp_sid = _delegate_acp_sid(sdk, fid, "d1")
    assert wait_for(lambda: len(acp_requests(sdk, acp_sid, "session/prompt")) == 1, 10, 0.05)

    st1, s1 = post(sdk, f"/api/sessions/{n}/subagents/d1/send", {"text": "next turn [hold]"})
    st2, s2 = post(sdk, f"/api/sessions/{n}/subagents/d1/send", {"text": "third turn"})
    assert (st1, st2) == (200, 200)

    # Release first turn without PreInvocation -> second turn starts in same run_turn, no delegate_end yet
    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: len(acp_requests(sdk, acp_sid, "session/prompt")) == 2, 10, 0.05)
    assert events_of(sdk, "delegate_end") == []
    assert wait_for(
        lambda: [s["state"] for s in (_subagent_row(sdk, n, "d1") or {}).get("sends", [])] == ["sent", "queued"],
        10,
        0.1,
    )

    # Release second turn -> third turn runs, then delegate_end fires with done
    acp_op(sdk, acp_sid, {"op": "release"})
    assert wait_for(lambda: (_subagent_row(sdk, n, "d1") or {}).get("status") == "done", 15, 0.1)
    assert len(acp_requests(sdk, acp_sid, "session/prompt")) == 3
    assert [s["state"] for s in _subagent_row(sdk, n, "d1")["sends"]] == ["sent", "sent"]
    assert len([e for e in events_of(sdk, "delegate_end") if e.get("id") == "d1"]) == 1

    recs = [r for r in read_jsonl(_delegate_transcript(sdk, fid, "d1")) if r.get("type") == "user"]
    assert len(recs) == 3, recs
    for r in recs[1:]:
        assert "internalWake" not in r, r


def test_d9_delegate_wait_for_async_work_wakes_immediately_before_oob(tmp_path, monkeypatch):
    """D9: enqueue_user_message wakes _wait_for_async_work immediately even while active_steps and oob.any_running
    are true, without mutating OOB state, and runs the queued message as the next session/prompt in the same run_turn."""
    env = DriverEnv(tmp_path, monkeypatch)
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 5.0)
    monkeypatch.setattr(antigravity, "STUCK_STEP_SECONDS", 60.0)
    monkeypatch.setattr(antigravity, "CHILD_WAIT_SECONDS", 60.0)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))

    sids: list[str] = []
    events: list[dict] = []
    client, tpath, _ = _make_delegate_client(env, events=events, acp_sid_out=sids)

    async def run():
        task = asyncio.create_task(client.run_turn("first [hold]", 30.0))
        await asyncio.to_thread(wait_for, lambda: len(sids) == 1, 10, 0.05)
        acp_sid = sids[0]
        await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)

        # Make both active_steps and an OOB subagent alive so prompt 1 enters _wait_for_async_work
        db_path = agy_home / "conversations" / f"{acp_sid}.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, status INTEGER)")
            conn.execute("INSERT INTO steps (idx, status) VALUES (1, 1)")
            conn.commit()
        sub_file = agy_home / "brain" / acp_sid / "subagents" / "sub-1.json"
        sub_file.parent.mkdir(parents=True, exist_ok=True)
        sub_file.write_text(json.dumps({"conversationId": "sub-1", "state": "SUBAGENT_STATE_ALIVE"}))

        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        # Wait briefly so run_turn finishes prompt 1 and is sleeping inside _wait_for_async_work (5s DB_POLL_SECONDS)
        await asyncio.sleep(0.15)

        # Drop a HIGH-priority OOB file while sleeping; waking via user queue must NOT scan/consume OOB first
        undel_file = agy_home / "brain" / acp_sid / "messages" / "undelivered" / "msg-1.json"
        undel_file.parent.mkdir(parents=True, exist_ok=True)
        undel_file.write_text(json.dumps({"id": "msg-1", "priority": "HIGH", "content": "oob"}))

        t0 = time.monotonic()
        client.enqueue_user_message("s1", "wake user msg [hold]")
        await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 2, 2.0, 0.02)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"took {elapsed:.2f}s (did not wake _wait_for_async_work immediately)"

        # Next prompt must be the user message, NOT OOB_WAKE_PROMPT, and undelivered OOB file still untouched
        prompts = acp_requests(env, acp_sid, "session/prompt")
        p2_text = "".join(b.get("text", "") for b in prompts[1]["params"]["prompt"] if b.get("type") == "text")
        assert p2_text == "wake user msg [hold]", p2_text
        assert undel_file.exists(), "OOB state mutated before user queue ran"
        assert {"type": "subagent_delivered", "ids": ["s1"]} in events, events

        # Clear async work so prompt 2 finishes run_turn cleanly
        sub_file.write_text(json.dumps({"conversationId": "sub-1", "state": "SUBAGENT_STATE_COMPLETED"}))
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE steps SET status = 3")
            conn.commit()
        undel_file.unlink()
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        res = await asyncio.wait_for(task, timeout=10.0)
        assert res["status"] == "done", res

    asyncio.run(run())


# ---- D10: Delegate queue timeouts, failures, reload/restart, launch races, and Property


def test_d10_check_subagent_sends_and_reload_exclude_delegates(tmp_path, monkeypatch):
    """D10: check_subagent_sends skips queued delegate sends past FORWARD_SECONDS; stop_for_reload and
    deliver_reloaded_subagent_sends exclude delegate sends."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    board_id, _ = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1")
    _seed_running_claude_subagent(server, board_id, "sub1")

    old_ts = (datetime.now(UTC) - timedelta(seconds=sdk_mod.FORWARD_SECONDS + 30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    server.log.append(
        {"type": "subagent_send", "id": "s1", "session": board_id, "agent": "d1", "text": "keep queued", "via": "hook", "ts": old_ts}
    )
    server.log.append(
        {"type": "subagent_send", "id": "s2", "session": board_id, "agent": "sub1", "text": "stale claude", "via": "hook", "ts": old_ts}
    )

    sdk_mod.check_subagent_sends(server)
    assert server.log.board["subagent_sends"]["s1"]["state"] == "queued"
    assert server.log.board["subagent_sends"]["s2"]["state"] == "failed"

    # Also test deliver_reloaded_subagent_sends & stop_for_reload exclude delegate sends
    server.log.append(
        {"type": "subagent_send", "id": "s3", "session": board_id, "agent": "sub1", "text": "retry claude", "via": "hook", "ts": "2026-12-08T10:00:00.000Z"}
    )
    calls: list[dict] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        calls.append(request)
        if request.get("op") in ("stop", "stop_for_reload"):
            return {"ok": True, "subagent_delivered": [], "subagent_forwarded": []}
        return {"ok": True}

    for mod in (sdk_mod, control):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    # deliver_reloaded_subagent_sends skips s1 if present
    server.reloaded_subagent_sends = {"s1", "s3"}
    asyncio.run(sdk_mod.deliver_reloaded_subagent_sends(server))
    assert [c["id"] for c in calls if c.get("op") == "subagent_send"] == ["s3"], calls

    # stop_for_reload never adds s1 to reloaded_subagent_sends
    calls.clear()
    server.reloaded_subagent_sends.clear()
    server.log.append(
        {"type": "subagent_send", "id": "s4", "session": board_id, "agent": "sub1", "text": "reload claude", "via": "hook", "ts": "2026-12-08T10:00:01.000Z"}
    )
    monkeypatch.setattr(control, "write_prompt", lambda srv, name, sess: caller_dir / "prompt.md")
    asyncio.run(control.stop_for_reload(server, "caller", server.log.board["sessions"]["caller"], interrupt=False))
    assert "s1" not in server.reloaded_subagent_sends
    assert "s4" in server.reloaded_subagent_sends


@pytest.mark.parametrize("end_status", ["stopped", "timeout", "failed"])
def test_d10_abnormal_delegate_end_marks_queued_sends_failed(tmp_path, monkeypatch, end_status):
    """D10: when a running delegate ends with status stopped/timeout/failed while sends remain queued,
    take_delegate_end and reconcile_delegates log subagent_send_state state='failed', reason=f'delegate {status}'."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    board_id, claude_sid = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1")
    server.log.append(
        {"type": "subagent_send", "id": "s1", "session": board_id, "agent": "d1", "text": "q1", "via": "hook", "ts": "2026-12-08T10:00:05.000Z"}
    )

    sdk_mod.take_delegate_end(
        server,
        claude_sid,
        {"id": "d1", "status": end_status, "turns": 1, "tokens": {}, "duration": 1.0, "files_changed": [], "error": "err"},
        alert=False,
    )
    send_row = server.log.board["subagent_sends"]["s1"]
    assert send_row["state"] == "failed", send_row
    assert send_row["reason"] == f"delegate {end_status}", send_row


def test_d10_runner_link_subscribe_processes_subagent_delivered_before_reconcile(tmp_path, monkeypatch):
    """D10: on serve restart subscribe reply, RunnerLink.take processes subagent_delivered before reconcile_delegates,
    and take_delegate_end ignores stale turns <= row['turns']."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    board_id, claude_sid = add_session(server, tmp_path, "caller", running=True, status="idle")
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _seed_running_delegate(server, board_id, caller_dir, "d1")
    meta_path = delegates_mod.delegate_meta_path(server.config.state, board_id, "d1")
    delegates_mod.save_delegate_meta(
        meta_path,
        {"acp_session_id": "acp-1", "model": "gemini-2.5-pro", "access": "full", "cwd": str(caller_dir)},
    )
    server.log.append(
        {"type": "subagent_send", "id": "s1", "session": board_id, "agent": "d1", "text": "during downtime", "via": "hook", "ts": "2026-12-08T10:00:05.000Z"}
    )

    # Create RunnerLink inside an async context and stop its background retry loop immediately
    async def _run_take():
        link = sdk_mod.RunnerLink(server, claude_sid)
        link.stop()
        monkeypatch.setattr(server, "link", lambda n: link if n == "caller" else None)
        link.take(
            {
                "type": "reply",
                "op": "subscribe",
                "ok": True,
                "busy": False,
                "questions": [],
                "input_queue": [],
                "running": [],
                "background_tasks": [],
                "rate_limits": [],
                "subagent_delivered": ["s1"],
                "subagent_forwarded": [],
                "delegates": [{"id": "d1", "running": False, "status": "stopped", "turns": 1, "tokens": {}, "duration": 1.0, "files_changed": [], "error": "stopped"}],
            }
        )

    asyncio.run(_run_take())

    assert server.log.board["subagent_sends"]["s1"]["state"] == "sent"
    assert [e["state"] for e in server.log.events if e["type"] == "subagent_send_state" and e["id"] == "s1"] == ["sent"]

    # Stale delegate_end (turns <= row['turns']) is ignored
    assert server.log.board["delegates"]["d1"]["turns"] == 1
    server.log.append({"type": "delegate_send", "id": "d1", "prompt_head": "turn 2", "ts": "2026-12-08T10:01:00.000Z"})
    sdk_mod.take_delegate_end(
        server,
        claude_sid,
        {"id": "d1", "status": "done", "turns": 1, "tokens": {}, "duration": 0.5, "answer_head": "stale!", "files_changed": []},
        alert=False,
    )
    assert server.log.board["delegates"]["d1"]["status"] == "running"
    assert server.log.board["delegates"]["d1"]["turns"] == 1


@needs_screen
def test_d10_e2e_delegate_stop_and_serve_restart_delivery_states(sdk, monkeypatch):
    """D10: E2E delegate_stop marks remaining queued sends failed with reason 'delegate stopped'; E2E serve restart
    while delegate delivers mid-turn during downtime transitions send to 'sent' without spurious 'failed'."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, _ = sdk_new(sdk, name="caller")
    fid = stable_id(sdk, n)

    tools = connect(sdk, n)

    # 1. delegate_stop marks queued send failed
    d1 = tools.call("delegate", prompt="stop me [hold]", wait_seconds=0)
    assert d1["id"] == "d1" and d1["status"] == "running", d1
    _delegate_acp_sid(sdk, fid, "d1")
    st1, s1 = post(sdk, f"/api/sessions/{n}/subagents/d1/send", {"text": "never delivered"})
    assert st1 == 200 and s1["state"] == "queued"

    assert post(sdk, f"/api/sessions/{n}/subagents/d1/stop")[0] == 200
    assert wait_for(lambda: (_subagent_row(sdk, n, "d1") or {}).get("status") == "stopped", 10, 0.1)
    assert wait_for(
        lambda: (_subagent_row(sdk, n, "d1") or {}).get("sends", [{}])[0].get("state") == "failed",
        10,
        0.1,
    )
    assert _subagent_row(sdk, n, "d1")["sends"][0]["reason"] == "delegate stopped"

    # 2. Serve restart while delegate delivers via PreInvocation + stops/finishes during downtime
    d2 = tools.call("delegate", prompt="restart me [tool_hold]", wait_seconds=0)
    assert d2["id"] == "d2" and d2["status"] == "running", d2
    acp_sid2 = _delegate_acp_sid(sdk, fid, "d2")
    assert wait_for(lambda: len(acp_requests(sdk, acp_sid2, "session/prompt")) == 1, 10, 0.05)
    st2, s2 = post(sdk, f"/api/sessions/{n}/subagents/d2/send", {"text": "delivered while serve down"})
    assert st2 == 200 and s2["state"] == "queued"

    assert sdk.stop_server() == 0
    hook_res = acp_op(sdk, acp_sid2, {"op": "pre_invocation"})
    assert hook_res["injected"] == ["delivered while serve down"], hook_res
    acp_op(sdk, acp_sid2, {"op": "release"})
    tpath2 = _delegate_transcript(sdk, fid, "d2")
    assert wait_for(lambda: tpath2.exists() and "tool_hold done" in tpath2.read_text(), 10, 0.1)

    start(sdk)
    assert wait_for(
        lambda: (_subagent_row(sdk, n, "d2") or {}).get("status") == "done"
        and (_subagent_row(sdk, n, "d2") or {}).get("sends", [{}])[0].get("state") == "sent",
        15,
        0.1,
    )
    s2_states = [e["state"] for e in events_of(sdk, "subagent_send_state") if e.get("id") == s2["id"]]
    assert s2_states == ["sent"], s2_states


def test_d10_delegate_manager_send_teardown_race_and_subagent_send_reconcile(tmp_path, monkeypatch):
    """D10: DelegateManager.send with expect_running=True waits for teardown if client.is_stopping, returns finished=True
    only when not run.running (or 'is stopping' without finished=True if still running); control.subagent_send
    reconciles finished delegate with transcript answer before launching follow-up."""
    env = DriverEnv(tmp_path, monkeypatch)
    events: list[dict] = []
    mgr = delegates_mod.DelegateManager(
        state_dir=env.state,
        caller_id="caller-1",
        caller_name="caller",
        role="worker",
        default_cwd=str(env.cwd),
        add_dirs=[],
        protected_paths=(),
        contract_prompt=None,
        emit=events.append,
    )

    async def run_mgr_cases():
        # Case 1: finished delegate with expect_running=True -> finished=True, no new turn launched
        done_run = delegates_mod._ManagedDelegate(
            id="d1", agent="antigravity", model=None, access="full", cwd=str(env.cwd), running=False, status="done", turns=1
        )
        mgr._runs["d1"] = done_run
        r1 = await mgr.send({"id": "d1", "text": "hi", "send_id": "s1", "expect_running": True})
        assert r1["ok"] is False and r1.get("finished") is True and r1["summary"]["id"] == "d1", r1

        # Case 2: running delegate with client.is_stopping=True that finishes tearing down shortly
        stopping_client = SimpleNamespace(is_stopping=True, enqueue_user_message=lambda *a: None)
        race_run = delegates_mod._ManagedDelegate(
            id="d2", agent="antigravity", model=None, access="full", cwd=str(env.cwd),
            running=True, status="running", turns=1, client=stopping_client,
        )
        mgr._runs["d2"] = race_run

        async def _finish_soon():
            await asyncio.sleep(0.08)
            race_run.running = False
            race_run.status = "done"

        asyncio.create_task(_finish_soon())
        r2 = await mgr.send({"id": "d2", "text": "hi", "send_id": "s2", "expect_running": True})
        assert r2["ok"] is False and r2.get("finished") is True and r2["summary"]["status"] == "done", r2

        # Case 3: client.is_stopping=True but teardown does NOT finish -> error 'delegate d3 is stopping', no finished=True
        monkeypatch.setattr(antigravity, "CLOSE_TIMEOUT", 0.05)
        monkeypatch.setattr(antigravity, "STOP_TIMEOUT", 0.05)
        monkeypatch.setattr(delegates_mod, "CLOSE_TIMEOUT", 0.05, raising=False)
        monkeypatch.setattr(delegates_mod, "STOP_TIMEOUT", 0.05, raising=False)
        hung_run = delegates_mod._ManagedDelegate(
            id="d3", agent="antigravity", model=None, access="full", cwd=str(env.cwd),
            running=True, status="running", turns=1, client=SimpleNamespace(is_stopping=True),
        )
        mgr._runs["d3"] = hung_run
        r3 = await mgr.send({"id": "d3", "text": "hi", "send_id": "s3", "expect_running": True})
        assert r3["ok"] is False and "finished" not in r3 and "delegate d3 is stopping" in r3.get("error", ""), r3

    asyncio.run(run_mgr_cases())

    # Part 2: control.subagent_send handles finished=True race by reconciling transcript answer + launching follow-up
    server, client, _ = _make_app(tmp_path / "srv", monkeypatch)
    board_id, _ = add_session(server, tmp_path / "srv", "caller", running=True, status="idle")
    caller_dir = tmp_path / "srv" / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1", started_by="user")

    tpath = delegates_mod.delegate_transcript_path(server.config.state, board_id, "d1")
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text(
        json.dumps({"type": "user", "timestamp": "2026-12-08T10:00:00.000Z", "message": {"role": "user", "content": "init"}})
        + "\n"
        + json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-08T10:00:05.000Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "race finished answer"}]},
        })
        + "\n"
    )

    rpc_calls: list[dict] = []

    async def fake_runner_call(srv, session, request, *args, **kwargs):
        rpc_calls.append(request)
        if request.get("expect_running"):
            return {
                "ok": False,
                "finished": True,
                "error": "delegate d1 already finished",
                "summary": {"id": "d1", "status": "done", "turns": 1, "tokens": {"input": 5}, "duration": 1.0, "files_changed": [], "error": None},
            }
        return {"ok": True, "id": "d1", "status": "running", "turns": 2}

    for mod in (sdk_mod, control, sends, tool_ops):
        monkeypatch.setattr(mod, "runner_call", fake_runner_call)

    resp = client.post(
        "/api/sessions/caller/subagents/d1/send",
        json={"text": "follow up after race"},
        auth=AUTH,
        headers={"Origin": "http://testserver"},
    )
    assert resp.status_code == 200, resp.text
    assert len(rpc_calls) == 2
    assert rpc_calls[0].get("expect_running") is True
    assert not rpc_calls[1].get("expect_running") and rpc_calls[1]["text"] == "follow up after race"

    end_evs = [e for e in server.log.events if e["type"] == "delegate_end" and e["id"] == "d1"]
    assert len(end_evs) == 1 and "race finished answer" in (end_evs[0].get("answer_head") or ""), end_evs
    assert [e for e in server.log.events if e["type"] == "delegate_send" and e["id"] == "d1"]
    assert [e for e in server.log.events if e["type"] == "subagent_send"] == []


async def _seed_turn1_two_user_lines(env: DriverEnv, state_dir: Path, caller_id: str, cwd: Path, run_id: str) -> str:
    sids: list[str] = []
    tpath = delegates_mod.delegate_transcript_path(state_dir, caller_id, run_id)
    tpath.parent.mkdir(parents=True, exist_ok=True)
    ev_list: list[dict] = []
    client = AcpDelegateClient(
        transcript_path=tpath,
        emit=ev_list.append,
        cwd=str(cwd),
        add_dirs=[],
        role="worker",
        access="full",
        model=None,
        system_prompt=None,
        on_permission=lambda _: (True, None),
        on_tool_check=lambda _: None,
        on_session_id=lambda sid, _m: sids.append(sid),
        run_id=run_id,
    )
    acp_config(env)
    task = asyncio.create_task(client.run_turn("turn 1 [hold]", 20.0))
    await asyncio.to_thread(wait_for, lambda: len(sids) == 1, 10, 0.05)
    acp_sid = sids[0]
    await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)
    client.enqueue_user_message("s1", "turn 1 next")
    await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
    res = await asyncio.wait_for(task, timeout=10.0)
    assert res["status"] == "done", res
    user_lines = [r for r in read_jsonl(tpath) if r.get("type") == "user"]
    assert len(user_lines) == 2, user_lines
    return acp_sid


def test_d10_reload_turns_persisted_across_reload(tmp_path, monkeypatch):
    """D10: DelegateManager._persist and _load_or_restore preserve 'turns' across runner reloads equal to board
    row['turns'], without counting mid-turn/next-turn transcript user records as turns."""
    env = DriverEnv(tmp_path / "case_a", monkeypatch)
    server, _, _ = _make_app(tmp_path / "srv_a", monkeypatch)
    board_id, claude_sid = add_session(server, tmp_path / "srv_a", "caller", running=True, status="idle")
    caller_dir = tmp_path / "srv_a" / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _seed_running_delegate(server, board_id, caller_dir, "d1", started_by="user")
    sdk_mod.take_delegate_end(
        server,
        claude_sid,
        {"id": "d1", "status": "done", "turns": 1, "tokens": {}, "duration": 0.5, "answer_head": "turn 1 answer", "files_changed": []},
        alert=False,
    )
    assert server.log.board["delegates"]["d1"]["turns"] == 1

    async def _run():
        acp_sid = await _seed_turn1_two_user_lines(env, server.config.state, board_id, caller_dir, "d1")
        meta_path = delegates_mod.delegate_meta_path(server.config.state, board_id, "d1")
        delegates_mod.save_delegate_meta(
            meta_path,
            {"acp_session_id": acp_sid, "model": "gemini-2.5-pro", "access": "full", "cwd": str(caller_dir), "turns": 1},
        )

        # Reload 1: DelegateManager restores 'd1' with turns=1 (not 2 from user records), runs Turn 2 with a next-turn send
        events_1: list[dict] = []
        mgr1 = delegates_mod.DelegateManager(
            state_dir=server.config.state,
            caller_id=board_id,
            caller_name="caller",
            role="worker",
            default_cwd=str(caller_dir),
            add_dirs=[],
            protected_paths=(),
            contract_prompt=None,
            emit=events_1.append,
        )
        acp_config(env)
        r2 = await mgr1.send({"id": "d1", "text": "turn 2 [hold]"})
        assert r2["ok"] is True, r2
        try:
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 3, 10, 0.05)
            r2_next = await mgr1.send({"id": "d1", "text": "turn 2 next", "send_id": "s2", "expect_running": True})
            assert r2_next["ok"] is True and r2_next.get("queued") is True, r2_next
        finally:
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(
                wait_for,
                lambda: any(e.get("type") == "delegate_end" and e.get("id") == "d1" for e in events_1),
                10,
                0.05,
            )
        end2 = next(e for e in events_1 if e.get("type") == "delegate_end" and e.get("id") == "d1")
        assert end2["turns"] == 2, end2

        # _persist must have saved turns=2 into meta.json despite 4 user records in transcript
        tpath = delegates_mod.delegate_transcript_path(server.config.state, board_id, "d1")
        assert len([r for r in read_jsonl(tpath) if r.get("type") == "user"]) == 4
        persisted_meta = json.loads(meta_path.read_text())
        assert persisted_meta.get("turns") == 2, persisted_meta

        # Reload 2: fresh DelegateManager restores turns=2 (not 4) and completes Turn 3 as turns=3
        events_2: list[dict] = []
        mgr2 = delegates_mod.DelegateManager(
            state_dir=server.config.state,
            caller_id=board_id,
            caller_name="caller",
            role="worker",
            default_cwd=str(caller_dir),
            add_dirs=[],
            protected_paths=(),
            contract_prompt=None,
            emit=events_2.append,
        )
        acp_config(env)
        r3 = await mgr2.send({"id": "d1", "text": "turn 3"})
        assert r3["ok"] is True, r3
        await asyncio.to_thread(
            wait_for,
            lambda: any(e.get("type") == "delegate_end" and e.get("id") == "d1" for e in events_2),
            10,
            0.05,
        )
        end3 = next(e for e in events_2 if e.get("type") == "delegate_end" and e.get("id") == "d1")
        assert end3["turns"] == 3, end3

    asyncio.run(_run())


def test_d10_delayed_delegate_end_after_legacy_reconcile(tmp_path, monkeypatch):
    """D10: with a legacy sidecar lacking 'turns' and 2 user lines from Turn 1, Turn 2 ends with turns=3;
    _reconcile_finished_delegate forwards summary['turns'] before Turn 3 launch so delayed Turn 2 delegate_end
    is ignored by take_delegate_end and Turn 2's answer_head/tokens are not applied to Turn 3."""
    env = DriverEnv(tmp_path / "case_b", monkeypatch)
    server, _, _ = _make_app(tmp_path / "srv_b", monkeypatch)
    board_id, claude_sid = add_session(server, tmp_path / "srv_b", "caller", running=True, status="idle")
    caller_dir = tmp_path / "srv_b" / "caller"
    caller_dir.mkdir(parents=True, exist_ok=True)
    _attach_fake_link(server, monkeypatch, {"caller"})
    _seed_running_delegate(server, board_id, caller_dir, "d1", started_by="user")
    sdk_mod.take_delegate_end(
        server,
        claude_sid,
        {"id": "d1", "status": "done", "turns": 1, "tokens": {"input": 1}, "duration": 0.5, "answer_head": "turn 1 answer", "files_changed": []},
        alert=False,
    )

    async def _run():
        acp_sid = await _seed_turn1_two_user_lines(env, server.config.state, board_id, caller_dir, "d1")
        # Legacy meta.json lacks 'turns'
        meta_path = delegates_mod.delegate_meta_path(server.config.state, board_id, "d1")
        delegates_mod.save_delegate_meta(
            meta_path,
            {"acp_session_id": acp_sid, "model": "gemini-2.5-pro", "access": "full", "cwd": str(caller_dir)},
        )

        events: list[dict] = []
        mgr = delegates_mod.DelegateManager(
            state_dir=server.config.state,
            caller_id=board_id,
            caller_name="caller",
            role="worker",
            default_cwd=str(caller_dir),
            add_dirs=[],
            protected_paths=(),
            contract_prompt=None,
            emit=events.append,
        )

        async def fake_runner_call(srv, session, request, *args, **kwargs):
            return await mgr.send(request)

        for mod in (sdk_mod, control, sends, tool_ops):
            monkeypatch.setattr(mod, "runner_call", fake_runner_call)

        # Turn 2 launches via subagent_send -> restored.turns=2 (legacy count), Turn 2 runs with turns=3
        acp_config(env)
        s2 = await control.subagent_send(server, "caller", "d1", "turn 2 [hold]")
        assert s2["state"] == "sent", s2
        await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 3, 10, 0.05)
        await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
        await asyncio.to_thread(
            wait_for,
            lambda: any(e.get("type") == "delegate_end" and e.get("id") == "d1" for e in events),
            10,
            0.05,
        )
        delayed_turn2_end = next(e for e in events if e.get("type") == "delegate_end" and e.get("id") == "d1")
        assert delayed_turn2_end["turns"] == 3, delayed_turn2_end
        delayed_turn2_payload = {
            **delayed_turn2_end,
            "answer_head": "stale delayed turn 2 answer",
            "tokens": {"input": 999},
        }

        # Turn 3 arrives before delayed Turn 2 delegate_end reaches take_delegate_end
        acp_config(env)
        s3 = await control.subagent_send(server, "caller", "d1", "turn 3 [hold]")
        assert s3["state"] == "sent", s3
        try:
            await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 4, 10, 0.05)

            events_before = len(server.log.events)
            row_before = dict(server.log.board["delegates"]["d1"])
            assert row_before["status"] == "running", row_before
            assert row_before["turns"] == 3, row_before

            # Delayed Turn 2 delegate_end arrives -> ignored by take_delegate_end (turns=3 <= row['turns']=3)
            sdk_mod.take_delegate_end(server, claude_sid, delayed_turn2_payload, alert=False)
            assert server.log.events[events_before:] == []
            row_after = server.log.board["delegates"]["d1"]
            assert row_after == row_before, (row_after, row_before)
            assert row_after["status"] == "running", row_after
            assert row_after["turns"] == 3, row_after
            assert row_after.get("answer_head") != "stale delayed turn 2 answer", row_after
            assert row_after.get("tokens") != {"input": 999}, row_after
        finally:
            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
            await asyncio.to_thread(
                wait_for,
                lambda: sum(1 for e in events if e.get("type") == "delegate_end" and e.get("id") == "d1") == 2,
                10,
                0.05,
            )

    asyncio.run(_run())


# ---- D10 Property: delivery conservation & FIFO


_PROP_STEPS = st.lists(
    st.one_of(
        st.tuples(st.just("send"), st.sampled_from(["user", "peer", "alert"])),
        st.just(("pre_invocation", None)),
        st.just(("end_turn", None)),
    ),
    min_size=1,
    max_size=6,
)


@given(
    target=st.sampled_from(["driver", "delegate"]),
    steps=_PROP_STEPS,
)
def test_d10_property_delivery_conservation_and_fifo(target, steps):
    """D10 Property: for any non-empty sequence of eligible text sends interleaved with arbitrary PreInvocation calls
    and normal turn completions without stop/cancel/error, every accepted message is delivered in FIFO order to agy and
    recorded in the normalized JSONL transcript exactly once (none lost, none duplicated)."""
    # Ensure at least one send step in the generated sequence
    send_count = sum(1 for k, _ in steps if k == "send")
    if send_count == 0:
        steps = [("send", "user"), *steps]

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        env = DriverEnv(root, monkeypatch=None)
        old_path = os.environ.get("PATH", "")
        old_home = os.environ.get("HOME")
        os.environ["PATH"] = f"{env.bin}:/usr/bin:/bin"
        os.environ["HOME"] = str(env.home)
        try:
            if target == "driver":
                cfg = env.config()
                events: list[dict] = []

                async def run_drv():
                    drv = AntigravityDriver(events.append)
                    await drv.start(cfg)
                    try:
                        acp_sid = acp_sid_of(env, cfg.session_id)
                        await drv.send("init [tool_hold]", [])
                        await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)

                        expected_texts = ["init [tool_hold]"]
                        turn_open = True
                        msg_idx = 0
                        for op_kind, arg in steps:
                            if op_kind == "send":
                                msg_idx += 1
                                raw = f"m{msg_idx} [tool_hold]"
                                if arg == "user":
                                    await drv.send(raw, [])
                                    expected_texts.append(raw)
                                elif arg == "peer":
                                    meta = {"from": "lead", "kind": "ask", "id": f"p{msg_idx}"}
                                    await drv.peer(raw, meta)
                                    expected_texts.append(peer_block(raw, meta))
                                else:
                                    meta = {"kind": "session"}
                                    await drv.peer(raw, meta)
                                    expected_texts.append(peer_block(raw, meta))
                                if not turn_open:
                                    await asyncio.to_thread(
                                        wait_for,
                                        lambda: any(r for r in acp_requests(env, acp_sid, "session/prompt")),
                                        5,
                                        0.02,
                                    )
                                    turn_open = True
                            elif op_kind == "pre_invocation":
                                await asyncio.to_thread(acp_op, env, acp_sid, {"op": "pre_invocation"})
                            else:
                                if turn_open:
                                    before_prompts = len(acp_requests(env, acp_sid, "session/prompt"))
                                    await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
                                    # Wait briefly to see if queued fallback prompt starts or driver goes idle
                                    await asyncio.sleep(0.05)
                                    after_prompts = len(acp_requests(env, acp_sid, "session/prompt"))
                                    turn_open = after_prompts > before_prompts

                        # Drain any remaining held turns
                        for _ in range(len(expected_texts) + 2):
                            if events and events[-1] == {"type": "status", "busy": False, "phase": "idle"}:
                                break
                            await asyncio.to_thread(acp_op, env, acp_sid, {"op": "release"})
                            await asyncio.sleep(0.05)
                        await asyncio.to_thread(
                            wait_for,
                            lambda: events and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
                            15,
                            0.05,
                        )
                        return acp_sid, expected_texts
                    finally:
                        await drv.stop()

                acp_sid, expected = asyncio.run(run_drv())
                acp_sids = [acp_sid]
                jsonl_path = agy_jsonl(env.state, cfg.session_id)
            else:
                sids: list[str] = []
                events = []
                client, jsonl_path, _ = _make_delegate_client(env, events=events, acp_sid_out=sids)

                async def run_del():
                    cur_client = client
                    task = asyncio.create_task(cur_client.run_turn("init [tool_hold]", 30.0))
                    await asyncio.to_thread(wait_for, lambda: len(sids) == 1, 10, 0.05)
                    acp_sid = sids[0]
                    used_sids: list[str] = [acp_sid]
                    await asyncio.to_thread(wait_for, lambda: len(acp_requests(env, acp_sid, "session/prompt")) == 1, 10, 0.05)

                    async def _try_op(op: dict) -> bool:
                        """Wait for the fake's reply only while its delegate turn is alive."""
                        if task.done():
                            return False
                        result = acp_op_async(env, acp_sid, op)
                        deadline = time.monotonic() + 20.0
                        while not result.exists():
                            if task.done():
                                return False
                            remaining = deadline - time.monotonic()
                            assert remaining > 0, f"fake agy did not finish {op.get('op')}"
                            await asyncio.wait({task}, timeout=min(remaining, 0.05))
                        json.loads(result.read_text())
                        return True

                    expected_texts = ["init [tool_hold]"]
                    msg_idx = 0
                    for op_kind, _ in steps:
                        if op_kind == "send":
                            msg_idx += 1
                            raw = f"d{msg_idx} [tool_hold]"
                            if task.done():
                                # Previous end_turn drained queue; resume with a fresh AcpDelegateClient (as DelegateManager does)
                                prev_res = await task
                                assert prev_res["status"] == "done", prev_res
                                ctl_dir = acp_dir(env, acp_sid) / "ctl"
                                if ctl_dir.exists():
                                    for stale in ctl_dir.iterdir():
                                        stale.unlink(missing_ok=True)
                                prev_prompts = {
                                    sid: len(acp_requests(env, sid, "session/prompt"))
                                    for sid in used_sids
                                }
                                sids.clear()
                                acp_config(env)
                                cur_client, _, _ = _make_delegate_client(
                                    env,
                                    events=events,
                                    acp_sid_out=sids,
                                    acp_session_id=acp_sid,
                                )
                                task = asyncio.create_task(cur_client.run_turn(raw, 30.0))
                                await asyncio.to_thread(wait_for, lambda: len(sids) == 1, 10, 0.05)
                                acp_sid = sids[0]
                                if acp_sid not in used_sids:
                                    used_sids.append(acp_sid)
                                await asyncio.to_thread(
                                    wait_for,
                                    lambda: len(acp_requests(env, acp_sid, "session/prompt")) > prev_prompts.get(acp_sid, 0)
                                    or task.done(),
                                    10,
                                    0.05,
                                )
                            else:
                                cur_client.enqueue_user_message(f"s{msg_idx}", raw)
                            expected_texts.append(raw)
                        elif op_kind == "pre_invocation":
                            await _try_op({"op": "pre_invocation"})
                        else:
                            if await _try_op({"op": "release"}):
                                await asyncio.sleep(0.05)

                    for _ in range(len(expected_texts) + 2):
                        if not await _try_op({"op": "release"}):
                            break
                        await asyncio.sleep(0.05)
                    res = await asyncio.wait_for(task, timeout=15.0)
                    assert res["status"] == "done", res
                    return used_sids, expected_texts

                acp_sids, expected = asyncio.run(run_del())

            # Reconstruct exact FIFO delivery order to agy (prompt turns + PreInvocation injections)
            delivered_prompts = [
                "".join(b.get("text", "") for b in r["params"]["prompt"] if b.get("type") == "text")
                for sid in acp_sids
                for r in acp_requests(env, sid, "session/prompt")
            ]
            injected = [
                r["userMessage"]
                for sid in acp_sids
                for r in acp_hook_injections(env, sid)
            ]
            assert sorted(delivered_prompts + injected) == sorted(expected)
            assert len(delivered_prompts) + len(injected) == len(expected)
            pos = {text: i for i, text in enumerate(expected)}
            assert delivered_prompts and delivered_prompts[0] == expected[0]
            assert [pos[t] for t in delivered_prompts] == sorted(pos[t] for t in delivered_prompts)
            assert [pos[t] for t in injected] == sorted(pos[t] for t in injected)
            per_sid_delivered = []
            for sid in acp_sids:
                sid_prompts = [
                    "".join(b.get("text", "") for b in r["params"]["prompt"] if b.get("type") == "text")
                    for r in acp_requests(env, sid, "session/prompt")
                ]
                sid_injected = [r["userMessage"] for r in acp_hook_injections(env, sid)]
                per_sid_delivered.extend(sorted(sid_prompts + sid_injected, key=pos.__getitem__))
            assert per_sid_delivered == expected, (per_sid_delivered, expected)
            # First delivered prompt is always initial prompt, and all recorded user JSONL lines match FIFO exactly once
            reader = ChatReader()
            for r in read_jsonl(jsonl_path):
                reader.add(r)
            recorded = []
            for item in reader.items:
                if item["kind"] == "user":
                    recorded.append(item["text"])
                elif item["kind"] == "message":
                    recorded.append(peer_block(item["text"], {"from": item["from"], "kind": "ask", "id": item["id"]}))
                elif item["kind"] == "alert":
                    recorded.append(peer_block(item["text"], {"kind": "session"}))
            assert recorded == expected, (recorded, expected)
        finally:
            os.environ["PATH"] = old_path
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home


# ---- D11: Agents tab UI for running delegates


def _run_agents_node(body: str, args: dict):
    script = (
        f"const AGENTS_TAB = {json.dumps(str(AGENTS_TAB_TSX))};\n"
        f"const ARGS = {json.dumps(args)};\n"
        + _FRONTEND_REACT_HARNESS
        + "const currentNow = ARGS.nowMs;"
        + "\n"
        + body
    )
    env = {**os.environ, "TZ": "UTC"}
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(FRONTEND),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d11_agents_tab_composer_enabled_helper_and_queued_toast():
    """D11: AgentComposer stays enabled for a running delegate (blocked only when !session.running), shows the
    queued helper text, and produces toast 'Queued for <label>' when send.state === 'queued'."""
    body = r"""
const agent = {
  id: "d1",
  kind: "delegate",
  type: "antigravity",
  description: "check parser",
  access: "full",
  state: "running",
  status: "running",
  tokens: 0,
  cost_usd: null,
  sends: [],
};
const h = loadAgentsTab([agent], { from: 0, items: [] });
const render = (running) => {
  h.reset({ keepState: true });
  return renderTree(fakeReact.createElement(h.mod.AgentsTab, {
    session: { name: "caller", running, capabilities: { delegates: true } },
    agent: "d1",
    onAgent: () => {},
    active: true,
    chatPollMs: 3000,
    sessions: new Set(["caller"]),
  }));
};

const htmlRunning = render(true);
const disabledRunning = captured.composer.input.disabled;
const placeholderRunning = captured.composer.input.placeholder;

// Type and submit while running -> capture options.success
captured.composer.input.onChange({ target: { value: "midturn text" } });
render(true);
const canSendTyped = captured.composer.canSend;
let toastQueued = null;
let toastSent = null;
if (!disabledRunning) {
  captured.composer.onSend();
  const opts = captured.actionOpts[captured.actionOpts.length - 1];
  toastQueued = opts ? opts.success({ id: "s1", text: "midturn text", via: "hook", state: "queued", ts: ARGS.ts, sent_ts: null, reason: null }) : null;
  toastSent = opts ? opts.success({ id: "s2", text: "midturn text", via: "hook", state: "sent", ts: ARGS.ts, sent_ts: ARGS.ts, reason: null }) : null;
}

// Stopped caller disables composer
const htmlStopped = render(false);
const disabledStopped = captured.composer.input.disabled;

console.log(JSON.stringify({
  htmlRunning,
  disabledRunning,
  placeholderRunning,
  canSendTyped,
  toastQueued,
  toastSent,
  disabledStopped,
  htmlStopped,
}));
"""
    got = _run_agents_node(body, {"nowMs": 1765190000000, "ts": "2026-12-08T10:00:00.000Z"})
    assert got["disabledRunning"] is False, got
    assert got["canSendTyped"] is True, got
    assert "Queued for this delegate: reaches it during this turn when possible, or as its next turn." in got["htmlRunning"], got["htmlRunning"]
    assert got["toastQueued"] == "Queued for antigravity: check parser", got["toastQueued"]
    assert got["toastSent"] != got["toastQueued"], got
    assert got["disabledStopped"] is True, got
    assert "caller is not running" in got["htmlStopped"], got["htmlStopped"]


@needs_node
def test_d11_agent_sends_hides_matched_sent_delegate_send_with_early_skew_and_1to1_order():
    """D11: AgentSends keeps queued and failed sends visible, hides a sent delegate send when chat.data?.items has a
    1-to-1 ordered matching user item with Date.parse(item.ts) >= Date.parse(send.ts) - 15_000 and equal trimmed text
    (allowing early delivery skew), keeps unmatched/out-of-window/second duplicate visible, and drops after SENT_KEPT_MS."""
    body = r"""
const sends = [
  { id: "s1", text: "  early delivered \n", via: "hook", state: "sent", ts: "2026-12-08T10:00:15.000Z", sent_ts: "2026-12-08T10:00:16.000Z", reason: null },
  { id: "s2", text: "too early item", via: "hook", state: "sent", ts: "2026-12-08T10:00:16.000Z", sent_ts: "2026-12-08T10:00:17.000Z", reason: null },
  { id: "s3", text: "dup msg", via: "hook", state: "sent", ts: "2026-12-08T10:01:00.000Z", sent_ts: "2026-12-08T10:01:01.000Z", reason: null },
  { id: "s4", text: "dup msg", via: "hook", state: "sent", ts: "2026-12-08T10:01:02.000Z", sent_ts: "2026-12-08T10:01:03.000Z", reason: null },
  { id: "s5", text: "still queued", via: "hook", state: "queued", ts: "2026-12-08T10:02:00.000Z", sent_ts: null, reason: null },
  { id: "s6", text: "failed send", via: "hook", state: "failed", ts: "2026-12-08T10:02:01.000Z", sent_ts: null, reason: "delegate stopped" },
  { id: "s7", text: "expired sent", via: "hook", state: "sent", ts: "2026-12-08T09:40:00.000Z", sent_ts: "2026-12-08T09:40:01.000Z", reason: null },
  { id: "s8", text: "assistant only", via: "hook", state: "sent", ts: "2026-12-08T10:02:10.000Z", sent_ts: "2026-12-08T10:02:11.000Z", reason: null },
];
const items = [
  // Exact 15_000 ms early skew match for s1
  { kind: "user", ts: "2026-12-08T10:00:00.000Z", text: "early delivered" },
  // 16_000 ms before s2 -> outside 15_000 ms window, must NOT match s2
  { kind: "user", ts: "2026-12-08T10:00:00.000Z", text: "too early item" },
  // Only ONE user item for two 'dup msg' sends -> matches s3 only, s4 stays visible
  { kind: "user", ts: "2026-12-08T10:01:00.500Z", text: "dup msg" },
  // Assistant item must NOT match s8
  { kind: "assistant", ts: "2026-12-08T10:02:12.000Z", text: "assistant only" },
];
const agent = {
  id: "d1",
  kind: "delegate",
  type: "antigravity",
  description: "task",
  access: "full",
  state: "running",
  status: "running",
  tokens: 0,
  cost_usd: null,
  sends,
};
const h = loadAgentsTab([agent], { from: 0, items });
const html = renderTree(fakeReact.createElement(h.mod.AgentsTab, {
  session: { name: "caller", running: true, capabilities: { delegates: true } },
  agent: "d1",
  onAgent: () => {},
  active: true,
  chatPollMs: 3000,
  sessions: new Set(["caller"]),
}));
console.log(JSON.stringify({ html, dupCount: (html.match(/dup msg/g) || []).length }));
"""
    now_ms = int(datetime(2026, 12, 8, 10, 3, 0, tzinfo=UTC).timestamp() * 1000)
    got = _run_agents_node(body, {"nowMs": now_ms})
    html = got["html"]
    assert "early delivered" not in html, html
    assert "expired sent" not in html, html
    assert "too early item" in html, html
    assert got["dupCount"] == 1, html
    assert "still queued" in html, html
    assert "failed send" in html, html
    assert "assistant only" in html, html


@needs_node
def test_d11_agent_sends_clock_skew_hides_old_sent_and_keeps_active_states():
    """Lagging browser clock in AgentSends: when now is 2h behind server timestamps in chatItems or newer sends,
    an unmatched sent delegate send >10m older than the newest timestamp is hidden, while queued, failed, and
    recent sent sends remain visible."""
    body = r"""
function renderCase(sends, items) {
  const agent = {
    id: "d1",
    kind: "delegate",
    type: "antigravity",
    description: "task",
    access: "full",
    state: "running",
    status: "running",
    tokens: 0,
    cost_usd: null,
    sends,
  };
  const h = loadAgentsTab([agent], { from: 0, items });
  h.reset();
  return renderTree(fakeReact.createElement(h.mod.AgentsTab, {
    session: { name: "caller", running: true, capabilities: { delegates: true } },
    agent: "d1",
    onAgent: () => {},
    active: true,
    chatPollMs: 3000,
    sessions: new Set(["caller"]),
  }));
}

// Case 1: newest server timestamp comes from chatItems (10:00:00Z, 2h ahead of lagging now 08:00:00Z)
const htmlFromChat = renderCase(
  [
    { id: "s1", text: "ghost old chat", via: "hook", state: "sent", ts: "2026-12-08T09:49:50.000Z", sent_ts: "2026-12-08T09:49:59.000Z", reason: null },
    { id: "s2", text: "recent unmatched chat", via: "hook", state: "sent", ts: "2026-12-08T09:55:00.000Z", sent_ts: "2026-12-08T09:55:01.000Z", reason: null },
    { id: "s3", text: "still queued chat", via: "hook", state: "queued", ts: "2026-12-08T09:00:00.000Z", sent_ts: null, reason: null },
    { id: "s4", text: "failed send chat", via: "hook", state: "failed", ts: "2026-12-08T09:00:01.000Z", sent_ts: "2026-12-08T09:00:02.000Z", reason: "delegate stopped" },
  ],
  [
    { kind: "user", ts: "2026-12-08T09:40:00.000Z", text: "unrelated prompt" },
    { kind: "assistant", ts: "2026-12-08T10:00:00.000Z", text: "latest reply" },
  ],
);

// Case 2: newest server timestamp comes from newer sends when chatItems is empty
const htmlFromSends = renderCase(
  [
    { id: "s5", text: "ghost old sends", via: "hook", state: "sent", ts: "2026-12-08T09:40:00.000Z", sent_ts: "2026-12-08T09:40:01.000Z", reason: null },
    { id: "s6", text: "recent newest send", via: "hook", state: "sent", ts: "2026-12-08T09:59:59.000Z", sent_ts: "2026-12-08T10:00:00.000Z", reason: null },
    { id: "s7", text: "still queued sends", via: "hook", state: "queued", ts: "2026-12-08T09:00:00.000Z", sent_ts: null, reason: null },
    { id: "s8", text: "failed send sends", via: "hook", state: "failed", ts: "2026-12-08T09:00:05.000Z", sent_ts: null, reason: "boom" },
  ],
  [],
);

console.log(JSON.stringify({ htmlFromChat, htmlFromSends }));
"""
    now_lagging_ms = int(datetime(2026, 12, 8, 8, 0, 0, tzinfo=UTC).timestamp() * 1000)
    got = _run_agents_node(body, {"nowMs": now_lagging_ms})

    html_chat = got["htmlFromChat"]
    assert "ghost old chat" not in html_chat, html_chat
    assert "recent unmatched chat" in html_chat, html_chat
    assert "still queued chat" in html_chat, html_chat
    assert "failed send chat" in html_chat, html_chat

    html_sends = got["htmlFromSends"]
    assert "ghost old sends" not in html_sends, html_sends
    assert "recent newest send" in html_sends, html_sends
    assert "still queued sends" in html_sends, html_sends
    assert "failed send sends" in html_sends, html_sends
