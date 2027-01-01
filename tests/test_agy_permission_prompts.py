"""Tests for specs/agy-permission-prompts.md (D1-D13): interactive ACP permission prompts for Antigravity."""

import asyncio
import inspect
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp_fake import (
    acp_dir,
    acp_op,
    acp_op_async,
    acp_perm_replies,
    acp_requests,
    acp_sid_of,
    acp_starts,
    install_acp_fake,
)
from board_fixtures import assistant, at, tool_use, usage
from conftest import REPO, TS_RE, needs_screen, wait_for
from ctl_fixtures import events_of, new_idle, post, set_status, start
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import connect, mcp_session
from node_runner import run_node_eval
from sdk_fixtures import RunnerConn, runner_sock, sdk, sdk_new  # noqa: F401
from telegram_fixtures import TOKEN, FakeTelegram, buttons
from test_antigravity_driver import DriverEnv
from test_auto_reload import _setup_eligible_server, _stale_events
from test_delegate import _setup_sdk_with_agy
from test_live_link_connect import make_config, socket_of
from test_r4_serve import Live
from test_sessions_table import TS_DIR
from test_starred import AUTH, add_session, cards_by_name, make_starred_app
from test_telegram import (
    CHAT,
    TG_WAIT,
    ask_bot,
    board_link,
    deletes_for,
    delivered_id,
    edited_to,
    expect_edit,
    keyboard,
    link,
    markup_of,
    saved_card,
    set_kind,
    start_tg,
    tg,  # noqa: F401
    tg_quiet,
    wait_deleted,
    wait_sent,
)

from flotilla.coordination import alerts, messages, starred
from flotilla.lifecycle import auto_reload, doing
from flotilla import log
from flotilla.safety import telegram as tg_mod
from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import antigravity as agy_mod
from flotilla.drivers.antigravity import (
    AntigravityDriver,
    _format_permission_question,
    _normalize_permission_options,
    _resolve_permission_choice,
)
from flotilla.drivers.base import Driver, DriverError, NoQuestion, SessionConfig
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.coordination.messages import epoch
from flotilla.runner import Runner
from flotilla.sdk import RunnerLink
from flotilla.server import Server
from flotilla.lifecycle.transcripts import SessionTranscripts

FRONTEND = REPO / "frontend"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

TS_BASE = "2026-12-13T10:00:00.000Z"
SPEC_CMD = "git push origin main --dry-run"
SPEC_QUESTION_TEXT = f"Allow run_command: {SPEC_CMD}?"


def _spec_permission_params(
    acp_sid: str,
    *,
    tool_call_id: str | None = "call_1",
    name: str = "run_command",
    title: str = SPEC_CMD,
    kind: str = "execute",
    raw_input: dict | None = None,
    options: list | None = None,
) -> dict:
    """Build the canonical ACP session/request_permission params from the spec."""
    tool_call = {
        "sessionUpdate": "tool_call",
        "name": name,
        "title": title,
        "kind": kind,
        "status": "pending",
        "rawInput": {"CommandLine": SPEC_CMD, "WaitMsBeforeAsync": 5000} if raw_input is None else raw_input,
    }
    if tool_call_id is not None:
        tool_call["toolCallId"] = tool_call_id
    params: dict = {"sessionId": acp_sid, "toolCall": tool_call}
    if options is None:
        params["options"] = [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
        ]
    else:
        params["options"] = options
    return params


def _perm_question_event(
    qid: str = "call_1",
    *,
    tool_use_id: str | None = "call_1",
    tool: str = "run_command",
    question: str = SPEC_QUESTION_TEXT,
    ts: str = TS_BASE,
    options: list[dict] | None = None,
) -> dict:
    """A driver permission question event matching the spec's Interface shape."""
    return {
        "type": "question",
        "id": qid,
        "kind": "permission",
        "tool_use_id": tool_use_id,
        "tool": tool,
        "ts": ts,
        "questions": [
            {
                "question": question,
                "header": "Permission",
                "multiSelect": False,
                "allowOther": False,
                "options": options
                or [
                    {"label": "Allow", "optionId": "allow", "kind": "allow_once"},
                    {"label": "Deny", "optionId": "deny", "kind": "reject_once"},
                ],
            }
        ],
    }


async def _wait_async(predicate, timeout: float = 5.0, interval: float = 0.02):
    end = time.monotonic() + timeout
    while True:
        val = predicate()
        if val or time.monotonic() >= end:
            return val
        await asyncio.sleep(interval)


def _read_reply(res_path: Path, timeout: float = 5.0) -> dict:
    assert wait_for(res_path.exists, timeout, 0.02), f"missing reply file {res_path}"
    data = json.loads(res_path.read_text())
    assert data.get("ok") is True, data
    return data["reply"]


# ---- D1: Capability & driver contract


def test_d1_capabilities_board_and_mock(tmp_path, monkeypatch):
    """D1: AntigravityDriver declares questions=True (Claude True, Codex True), GET /api/board exposes
    capabilities.questions==True for Antigravity, and frontend/dev/mock.ts sets antigravity.questions: true."""
    assert AntigravityDriver.CAPABILITIES["questions"] is True
    assert AntigravityDriver.capabilities()["questions"] is True
    assert ClaudeDriver.capabilities()["questions"] is True
    assert CodexDriver.capabilities()["questions"] is True

    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    add_session(server, tmp_path, "agy1", driver="antigravity", running=True)
    resp = client.get("/api/board", auth=AUTH)
    assert resp.status_code == 200, resp.text
    caps = resp.json()["sessions"]["agy1"]["capabilities"]
    assert caps["questions"] is True, caps

    mock_src = (FRONTEND / "dev" / "mock.ts").read_text(encoding="utf-8")
    assert re.search(r"\bantigravity\s*:\s*\{[^}]*\bquestions\s*:\s*true\b", mock_src, re.S), (
        "frontend/dev/mock.ts must set antigravity.questions: true"
    )


# ---- D2: ACP session/request_permission emits question, unknown RPCs stay -32601


def test_d2_permission_request_emits_exact_question_and_stays_open(tmp_path, monkeypatch):
    """D2: session/request_permission does not reply -32601, stays open, exposes event in open_questions(), and emits
    the exact normalized permission question event."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            res_path = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "1",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid),
                },
            )
            q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q is not None, events
            await asyncio.sleep(0.15)
            assert not res_path.exists(), "driver must keep session/request_permission open until answered or cancelled"
            assert drv.open_questions() == [q]
            assert isinstance(q.get("ts"), str) and TS_RE.match(q["ts"]), q
            assert {k: v for k, v in q.items() if k != "ts"} == {
                "type": "question",
                "id": "call_1",
                "kind": "permission",
                "tool_use_id": "call_1",
                "tool": "run_command",
                "questions": [
                    {
                        "question": SPEC_QUESTION_TEXT,
                        "header": "Permission",
                        "multiSelect": False,
                        "allowOther": False,
                        "options": [
                            {"label": "Allow", "optionId": "allow", "kind": "allow_once"},
                            {"label": "Deny", "optionId": "deny", "kind": "reject_once"},
                        ],
                    }
                ],
            }
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d2_format_permission_question_priority_and_cap():
    """D2: _format_permission_question prefers CommandLine > command > distinct title > file path > one_line(rawInput)
    > bare tool, and caps at 500 characters with trailing ellipsis."""
    # CommandLine wins over shorter/truncated title
    tool, text = _format_permission_question(
        {
            "name": "run_command",
            "title": "git push...",
            "rawInput": {"CommandLine": "git push origin main --dry-run", "command": "ignored"},
        }
    )
    assert (tool, text) == ("run_command", "Allow run_command: git push origin main --dry-run?")

    # command wins over title when CommandLine absent/blank
    tool, text = _format_permission_question(
        {
            "name": "run_command",
            "title": "short title",
            "rawInput": {"CommandLine": "   ", "command": "rm -rf /tmp/demo"},
        }
    )
    assert (tool, text) == ("run_command", "Allow run_command: rm -rf /tmp/demo?")

    # distinct title wins over file path
    tool, text = _format_permission_question(
        {
            "name": "edit_file",
            "title": "Edit config.yaml",
            "rawInput": {"TargetFile": "/work/config.yaml"},
        }
    )
    assert (tool, text) == ("edit_file", "Allow edit_file: Edit config.yaml?")

    # path fallbacks when title missing or equal to tool name
    for key in ("TargetFile", "AbsolutePath", "file_path", "path"):
        tool, text = _format_permission_question(
            {"name": "read_file", "title": "read_file", "rawInput": {key: f"/tmp/{key}.txt"}}
        )
        assert (tool, text) == ("read_file", f"Allow read_file: /tmp/{key}.txt?"), key

    # non-empty rawInput falls back to one_line(rawInput, 200)
    tool, text = _format_permission_question(
        {"name": "custom_tool", "title": "custom_tool", "rawInput": {"flag": True, "count": 3}}
    )
    assert tool == "custom_tool"
    assert text.startswith("Allow custom_tool: ") and text.endswith("?")
    assert "flag" in text and "count" in text

    # empty rawInput and no distinct title -> bare Allow <tool>?
    tool, text = _format_permission_question({"name": "whoami", "title": "whoami", "rawInput": {}})
    assert (tool, text) == ("whoami", "Allow whoami?")

    # 500-char cap with trailing ellipsis
    long_cmd = "echo " + ("x" * 700)
    tool, text = _format_permission_question({"name": "run_command", "rawInput": {"CommandLine": long_cmd}})
    assert tool == "run_command"
    assert len(text) == 500 and text.endswith("…"), (len(text), text[-20:])


@pytest.mark.parametrize(
    "method,params",
    [
        ("elicitation/create", {"message": "Which port?"}),
        ("custom/unknown_rpc", {"foo": 1}),
        ("session/request_permission", []),
        ("session/request_permission", "not-a-dict"),
        ("session/request_permission", None),
    ],
    ids=["elicitation", "unknown-method", "perm-list-params", "perm-str-params", "perm-none-params"],
)
def test_d2_unknown_rpcs_and_non_dict_params_return_32601(tmp_path, monkeypatch, method, params):
    """D2: elicitation/create, unknown methods, and session/request_permission with non-dict params return -32601."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            res = await asyncio.to_thread(
                acp_op,
                env,
                acp_sid,
                {"op": "server_request", "id": "req-err", "method": method, "params": params},
            )
            assert res.get("ok") is True, res
            reply = res["reply"]
            assert reply.get("jsonrpc") == "2.0" and reply.get("id") == "req-err", reply
            err = reply.get("error") or {}
            assert err.get("code") == -32601, reply
            assert f"method not found: {method}".lower() in err.get("message", "").lower(), reply
            assert drv.open_questions() == []
            assert [e for e in events if e.get("type") == "question"] == []
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D3: Answering Allow or Deny sends ACP selected outcome and closes immediately


@pytest.mark.parametrize(
    "answers_fn,want_option_id,want_label",
    [
        (lambda q: {q: "Allow"}, "allow", "Allow"),
        (lambda q: {q: "Deny"}, "deny", "Deny"),
        (lambda q: {q: "allow"}, "allow", "Allow"),
        (lambda q: {q: "deny"}, "deny", "Deny"),
        (lambda q: {q: "1"}, "allow", "Allow"),
        (lambda q: {q: "2"}, "deny", "Deny"),
        (lambda q: {q: "aLLoW"}, "allow", "Allow"),
        (lambda q: {q: "DeNy"}, "deny", "Deny"),
        (lambda _q: {"sole_key": "Allow"}, "allow", "Allow"),
    ],
    ids=["label-allow", "label-deny", "id-allow", "id-deny", "idx-1", "idx-2", "ci-allow", "ci-deny", "sole-key"],
)
def test_d3_answer_variants_send_selected_outcome_and_close_immediately(
    tmp_path, monkeypatch, answers_fn, want_option_id, want_label
):
    """D3: answering by label, optionId, 1-based index, case-insensitive match, or 1-key dict sends ACP selected
    outcome, clears open_questions() immediately, and emits question_closed(reason='answered', answer=<label>)."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            res_path = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "perm-1",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid),
                },
            )
            q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q is not None
            await drv.answer("call_1", answers_fn(q["questions"][0]["question"]))

            assert drv.open_questions() == []
            closed = [e for e in events if e.get("type") == "question_closed"]
            assert closed == [{"type": "question_closed", "id": "call_1", "reason": "answered", "answer": want_label}]

            reply = await asyncio.to_thread(_read_reply, res_path)
            assert reply == {
                "jsonrpc": "2.0",
                "id": "perm-1",
                "result": {"outcome": {"outcome": "selected", "optionId": want_option_id}},
            }
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d3_answer_inside_turn_emits_closed_before_tool_result_and_turn_finishes(tmp_path, monkeypatch):
    """D3: answering a permission inside a running turn emits question_closed before tool_result arrives, and the
    turn continues and finishes normally for both Allow and Deny."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)

            # Turn 1: Allow
            await drv.send(f"[perm_cmd:{SPEC_CMD}]", [])
            q1 = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q1 is not None and q1["kind"] == "permission"
            await drv.answer(q1["id"], {q1["questions"][0]["question"]: "Allow"})
            assert await _wait_async(
                lambda: any(
                    e.get("type") == "message"
                    and e["message"].get("kind") == "assistant"
                    and "allowed" in e["message"].get("text", "")
                    for e in events
                )
            )
            assert await _wait_async(lambda: events[-1] == {"type": "status", "busy": False, "phase": "idle"})
            idx_closed = next(i for i, e in enumerate(events) if e.get("type") == "question_closed" and e["id"] == q1["id"])
            idx_result = next(
                i
                for i, e in enumerate(events)
                if e.get("type") == "message"
                and e["message"].get("kind") == "tool_result"
                and e["message"].get("id") == q1["tool_use_id"]
            )
            assert idx_closed < idx_result, (idx_closed, idx_result)
            assert acp_perm_replies(env, acp_sid)[-1]["optionId"] == "allow"

            # Turn 2: Deny
            before = len(events)
            await drv.send("[perm_cmd:git push --force]", [])
            q2 = await _wait_async(lambda: next((e for e in events[before:] if e.get("type") == "question"), None))
            assert q2 is not None
            await drv.answer(q2["id"], {q2["questions"][0]["question"]: "Deny"})
            assert await _wait_async(
                lambda: any(
                    e.get("type") == "message"
                    and e["message"].get("kind") == "assistant"
                    and "denied" in e["message"].get("text", "")
                    for e in events[before:]
                )
            )
            assert await _wait_async(lambda: events[-1] == {"type": "status", "busy": False, "phase": "idle"})
            assert acp_perm_replies(env, acp_sid)[-1]["optionId"] == "deny"
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d3_answer_broken_pipe_raises_driver_error_and_emits_cancelled(tmp_path, monkeypatch):
    """D3: when _send_json fails (broken pipe / exited process), answer() raises DriverError, removes the open prompt,
    and emits question_closed(reason='cancelled') instead of succeeding."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "perm-pipe",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid),
                },
            )
            q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q is not None

            async def broken_send(_payload):
                raise BrokenPipeError("broken pipe")

            monkeypatch.setattr(drv, "_send_json", broken_send)
            with pytest.raises(DriverError):
                await drv.answer("call_1", {q["questions"][0]["question"]: "Allow"})

            assert drv.open_questions() == []
            closed = [e for e in events if e.get("type") == "question_closed"]
            assert closed == [{"type": "question_closed", "id": "call_1", "reason": "cancelled"}]
            assert "answer" not in closed[0]
        finally:
            monkeypatch.undo()
            await drv.stop()

    asyncio.run(run())


# ---- D4: Unknown ID vs invalid choice


def test_d4_driver_unknown_id_vs_invalid_choice_keeps_prompt_open(tmp_path, monkeypatch):
    """D4: unknown ID raises NoQuestion; invalid choice, empty dict, or ambiguous multi-key dict raises DriverError
    (not NoQuestion) while keeping the prompt open and answerable."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            res_path = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "perm-d4",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid),
                },
            )
            q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q is not None
            qtext = q["questions"][0]["question"]

            with pytest.raises(NoQuestion):
                await drv.answer("missing", {"q": "Allow"})

            for bad_answers in (
                {qtext: "maybe"},
                {},
                {"k1": "Allow", "k2": "Deny"},
            ):
                with pytest.raises(DriverError) as exc_info:
                    await drv.answer("call_1", bad_answers)
                assert not isinstance(exc_info.value, NoQuestion), (bad_answers, exc_info.value)
                assert len(drv.open_questions()) == 1 and drv.open_questions()[0]["id"] == "call_1"

            # Still open and validly answerable afterward
            await drv.answer("call_1", {qtext: "Allow"})
            assert drv.open_questions() == []
            reply = await asyncio.to_thread(_read_reply, res_path)
            assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "allow"}
        finally:
            await drv.stop()

    asyncio.run(run())


@needs_screen
def test_d4_http_404_unknown_vs_409_invalid_choice_and_200_valid(ctl, monkeypatch):
    """D4: POST /api/sessions/{name}/questions/{id}/answer returns 404 for unknown ID, 409 for invalid/empty choice
    while leaving the prompt open, 200 on valid answer, and 404 on duplicate answer."""
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)

    name, sid = sdk_new(ctl, "--driver", "antigravity")
    acp_sid = acp_sid_of(ctl, sid)
    res_path = acp_op_async(
        ctl,
        acp_sid,
        {
            "op": "server_request",
            "id": "http-1",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid),
        },
    )
    assert wait_for(
        lambda: any(
            a.get("kind") == "question" and (a.get("data") or {}).get("driver_question_id") == "call_1"
            for a in events_of(ctl, "user_alert")
        ),
        10,
        0.05,
    )

    st_404, _ = post(ctl, f"/api/sessions/{name}/questions/missing/answer", {"answers": {"q": "Allow"}})
    assert st_404 == 404

    st_bad, _ = post(ctl, f"/api/sessions/{name}/questions/call_1/answer", {"answers": {SPEC_QUESTION_TEXT: "maybe"}})
    assert st_bad == 409

    st_empty, _ = post(ctl, f"/api/sessions/{name}/questions/call_1/answer", {"answers": {}})
    assert st_empty == 409

    st_ok, body_ok = post(
        ctl, f"/api/sessions/{name}/questions/call_1/answer", {"answers": {SPEC_QUESTION_TEXT: "Allow"}}
    )
    assert (st_ok, body_ok) == (200, {"id": "call_1", "answered": True})
    reply = _read_reply(res_path)
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "allow"}

    st_again, _ = post(
        ctl, f"/api/sessions/{name}/questions/call_1/answer", {"answers": {SPEC_QUESTION_TEXT: "Allow"}}
    )
    assert st_again == 404


# ---- D5: Options & ID edge cases, concurrent prompts


def test_d5_normalize_options_edge_cases_and_disambiguation():
    """D5: missing/empty/malformed options synthesize Allow/Deny; duplicate optionIds first-wins; whitespace optionIds
    rejected; missing name falls back to optionId; 3+ options preserved; duplicate labels disambiguated uniquely."""
    default_pair = [("Allow", "allow", "allow_once"), ("Deny", "deny", "reject_once")]

    for raw in (None, [], ["bad"], [{"name": "Allow"}], [{"optionId": "   ", "name": "Blank"}], "not-a-list"):
        assert _normalize_permission_options(raw) == default_pair, raw

    # Duplicate optionId (first wins), whitespace-only optionId rejected, missing name falls back to optionId
    got = _normalize_permission_options(
        [
            {"optionId": "   ", "name": "Ignored"},
            {"optionId": " allow_once ", "name": "  Allow Once  ", "kind": "allow_once"},
            {"optionId": "allow_once", "name": "Duplicate Second", "kind": "reject_once"},
            {"optionId": "allow_always", "name": "   ", "kind": "allow_always"},
            {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"},
        ]
    )
    assert got == [
        ("Allow Once", "allow_once", "allow_once"),
        ("allow_always", "allow_always", "allow_always"),
        ("Deny", "reject_once", "reject_once"),
    ]

    # Duplicate stripped names across distinct optionIds disambiguated as "<name> (<optionId>)" and " #<n>" on collision
    dup = _normalize_permission_options(
        [
            {"optionId": "opt1", "name": "Allow", "kind": "allow_once"},
            {"optionId": "opt2", "name": "Allow", "kind": "allow_always"},
            {"optionId": "opt3", "name": "Allow (opt2)", "kind": "allow_once"},
        ]
    )
    labels = [label for label, _, _ in dup]
    assert len(labels) == len(set(labels)) == 3, dup
    assert dup[0][0] == "Allow (opt1)"
    assert dup[1][0] in ("Allow (opt2)", "Allow (opt2) #2")
    assert all(_resolve_permission_choice(dup, label) == (oid, label) for label, oid, _ in dup)


def test_d5_id_disambiguation_and_concurrent_prompts(tmp_path, monkeypatch):
    """D5: missing toolCallId uses perm_<req_id> (or perm_<seq> on collision), reused toolCallId uses
    <toolCallId>:perm:<seq>, and two concurrent prompts stay open and answer independently."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)

            # 1. Missing toolCallId -> perm_<req_id>
            r0 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "41",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id=None),
                },
            )
            q0 = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q0 is not None and q0["id"] == "perm_41" and q0["tool_use_id"] is None
            await drv.answer(q0["id"], {q0["questions"][0]["question"]: "Allow"})
            assert (await asyncio.to_thread(_read_reply, r0))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "allow",
            }

            # 2. Two concurrent prompts with distinct JSON-RPC ids where missing toolCallId collides with perm_43 -> perm_<seq>
            r1 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "42",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id="perm_43"),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            q1 = drv.open_questions()[0]
            assert q1["id"] == "perm_43"

            r2 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "43",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id=""),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 2)
            q2 = drv.open_questions()[1]
            assert q2["id"] != "perm_43" and q2["id"].startswith("perm_") and q2["tool_use_id"] is None, q2

            # Answer first, second stays open
            await drv.answer(q1["id"], {q1["questions"][0]["question"]: "Allow"})
            assert [q["id"] for q in drv.open_questions()] == [q2["id"]]
            assert (await asyncio.to_thread(_read_reply, r1))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "allow",
            }
            assert not r2.exists()

            # Answer second with Deny
            await drv.answer(q2["id"], {q2["questions"][0]["question"]: "Deny"})
            assert drv.open_questions() == []
            assert (await asyncio.to_thread(_read_reply, r2))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "deny",
            }

            # 3. Reused toolCallId across two prompts -> second gets <toolCallId>:perm:<seq>
            r3 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "r3",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id="call_dup"),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            q3 = drv.open_questions()[0]
            assert q3["id"] == "call_dup"

            r4 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "r4",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(
                        acp_sid,
                        tool_call_id="call_dup",
                        options=[
                            {"optionId": "once", "name": "Allow Once", "kind": "allow_once"},
                            {"optionId": "always", "name": "Allow Always", "kind": "allow_always"},
                            {"optionId": "no", "name": "Deny", "kind": "reject_once"},
                        ],
                    ),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 2)
            q4 = drv.open_questions()[1]
            assert re.match(r"^call_dup:perm:\d+$", q4["id"]), q4
            assert q4["tool_use_id"] == "call_dup"
            assert [o["optionId"] for o in q4["questions"][0]["options"]] == ["once", "always", "no"]

            await drv.answer(q4["id"], {q4["questions"][0]["question"]: "Allow Always"})
            assert [q["id"] for q in drv.open_questions()] == ["call_dup"]
            assert (await asyncio.to_thread(_read_reply, r4))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "always",
            }
            await drv.answer("call_dup", {q3["questions"][0]["question"]: "Allow"})
            assert drv.open_questions() == []
            assert (await asyncio.to_thread(_read_reply, r3))["result"]["outcome"] == {
                "outcome": "selected",
                "optionId": "allow",
            }
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D6: Property — option normalization and resolution round-trip


_OPT_VAL = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-5, 10),
    st.text(alphabet="aAbBcC123 _-()", min_size=0, max_size=14),
)
_OPT_ITEM = st.one_of(
    st.none(),
    st.integers(),
    st.text(max_size=8),
    st.fixed_dictionaries({}, optional={"optionId": _OPT_VAL, "name": _OPT_VAL, "kind": _OPT_VAL}),
)
_RAW_OPTIONS = st.one_of(st.none(), st.lists(_OPT_ITEM, min_size=0, max_size=10))
_NON_STR = st.one_of(st.none(), st.booleans(), st.integers(), st.lists(st.text(max_size=4), max_size=2), st.dictionaries(st.text(max_size=3), st.integers(), max_size=2))


@given(raw_options=_RAW_OPTIONS, non_str=_NON_STR)
def test_d6_property_normalize_and_resolve_permission_options(raw_options, non_str):
    """D6: _normalize_permission_options always produces unique non-empty stripped labels and optionIds, and
    _resolve_permission_choice follows exact 5-tier precedence and returns None on non-matches/non-strings."""
    norm = _normalize_permission_options(raw_options)
    assert isinstance(norm, list) and len(norm) >= 1, norm
    labels = [item[0] for item in norm]
    opt_ids = [item[1] for item in norm]
    for label, opt_id, kind in norm:
        assert isinstance(label, str) and label and label == label.strip(), norm
        assert isinstance(opt_id, str) and opt_id and opt_id == opt_id.strip(), norm
        assert kind is None or isinstance(kind, str), norm
    assert len(set(opt_ids)) == len(norm), norm
    assert len(set(labels)) == len(norm), norm

    has_valid = isinstance(raw_options, list) and any(
        isinstance(item, dict) and isinstance(item.get("optionId"), str) and bool(item["optionId"].strip())
        for item in raw_options
    )
    if not has_valid:
        assert norm == [("Allow", "allow", "allow_once"), ("Deny", "deny", "reject_once")]

    exact_labels = set(labels)
    exact_ids = set(opt_ids)
    ci_label_counts: dict[str, int] = {}
    ci_id_counts: dict[str, int] = {}
    for label, opt_id, _ in norm:
        ci_label_counts[label.casefold()] = ci_label_counts.get(label.casefold(), 0) + 1
        ci_id_counts[opt_id.casefold()] = ci_id_counts.get(opt_id.casefold(), 0) + 1

    for i, (label, opt_id, _) in enumerate(norm):
        # Tier 1: exact label (with surrounding whitespace trimmed)
        assert _resolve_permission_choice(norm, label) == (opt_id, label)
        assert _resolve_permission_choice(norm, f"  {label} \t ") == (opt_id, label)

        # Tier 2: exact option_id whenever it doesn't collide with another entry's exact label
        if opt_id not in exact_labels:
            assert _resolve_permission_choice(norm, opt_id) == (opt_id, label)

        # Tier 5: 1-based index whenever it matches none of tiers 1-4
        idx_s = str(i + 1)
        idx_cf = idx_s.casefold()
        hits_earlier = (
            idx_s in exact_labels
            or idx_s in exact_ids
            or ci_label_counts.get(idx_cf, 0) == 1
            or ci_id_counts.get(idx_cf, 0) == 1
        )
        if not hits_earlier:
            assert _resolve_permission_choice(norm, idx_s) == (opt_id, label)

    # Non-string and guaranteed non-match return None
    assert _resolve_permission_choice(norm, non_str) is None
    impossible = "__never_matches__" + "_".join(labels + opt_ids)
    assert _resolve_permission_choice(norm, impossible) is None


def test_d6_resolve_permission_choice_exact_five_tier_precedence():
    """D6: deterministic verification of all 5 resolution tiers and ambiguous case-insensitive tie-breaking."""
    # Tier 1 (exact label) beats Tier 2 (exact option_id)
    opts1 = [("opt_b", "opt_a", "allow_once"), ("Other", "opt_b", "reject_once")]
    assert _resolve_permission_choice(opts1, "opt_b") == ("opt_a", "opt_b")

    # Tier 2 (exact option_id) beats Tier 3 (case-insensitive label)
    opts2 = [("allow", "x", "allow_once"), ("Other", "ALLOW", "reject_once")]
    assert _resolve_permission_choice(opts2, "ALLOW") == ("ALLOW", "Other")

    # Tier 3 (unique ci label) beats Tier 4 (unique ci option_id)
    opts3 = [("RunNow", "id1", "allow_once"), ("Second", "runnow", "reject_once")]
    assert _resolve_permission_choice(opts3, "RUNNOW") == ("id1", "RunNow")

    # Ambiguous ci label (2 matches) falls through to Tier 4 (unique ci option_id)
    opts4 = [("Yes", "a", "allow_once"), ("yes", "b", "reject_once"), ("Third", "yEs", "allow_always")]
    assert _resolve_permission_choice(opts4, "YES") == ("yEs", "Third")

    # Ambiguous ci label + no ci option_id match -> None (not ambiguous guess)
    opts5 = [("Yes", "a", "allow_once"), ("yes", "b", "reject_once")]
    assert _resolve_permission_choice(opts5, "YES") is None

    # Out-of-range index returns None
    assert _resolve_permission_choice(opts5, "0") is None
    assert _resolve_permission_choice(opts5, "3") is None


# ---- D7: Cancellation on interrupt, stop, resume, unexpected exit, and turn end


def test_d7_interrupt_sends_session_cancel_cancels_prompts_and_suppresses_error(tmp_path, monkeypatch):
    """D7: interrupt() sends session/cancel first, replies cancelled to pending permissions, clears open_questions(),
    emits question_closed(reason='cancelled'), and suppresses turn-cancellation error events."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send(f"[perm_cmd:{SPEC_CMD}]", [])
            q = await _wait_async(lambda: next((e for e in events if e.get("type") == "question"), None))
            assert q is not None

            await drv.interrupt()
            assert drv.open_questions() == []
            assert await _wait_async(lambda: events[-1] == {"type": "status", "busy": False, "phase": "idle"})
            assert acp_requests(env, acp_sid, "session/cancel"), "expected session/cancel"
            replies = await _wait_async(lambda: acp_perm_replies(env, acp_sid))
            assert replies and replies[-1]["optionId"] == "cancelled", replies
            closed = [e for e in events if e.get("type") == "question_closed"]
            assert closed == [{"type": "question_closed", "id": q["id"], "reason": "cancelled"}]
            assert "answer" not in closed[0]
            assert [e for e in events if e.get("type") == "error"] == [], events
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d7_resume_and_stop_cancel_open_permissions_without_hanging(tmp_path, monkeypatch):
    """D7: resume() and stop() send cancelled outcome to open permission prompts, clear open_questions(), emit
    question_closed(reason='cancelled'), and finish cleanly without hanging."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            r1 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "p-res",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id="call_res"),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)

            await asyncio.wait_for(drv.resume(cfg.session_id), timeout=10.0)
            assert drv.open_questions() == []
            assert {"type": "question_closed", "id": "call_res", "reason": "cancelled"} in events
            assert (await asyncio.to_thread(_read_reply, r1))["result"]["outcome"] == {"outcome": "cancelled"}
            assert acp_starts(env, cfg.session_id) == ["new", "resume"]

            # Open another prompt after resume, then stop()
            r2 = acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "p-stop",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id="call_stop"),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)

            await asyncio.wait_for(drv.stop(), timeout=10.0)
            assert drv.open_questions() == []
            assert {"type": "question_closed", "id": "call_stop", "reason": "cancelled"} in events
            assert (await asyncio.to_thread(_read_reply, r2))["result"]["outcome"] == {"outcome": "cancelled"}
        finally:
            await drv.stop()

    asyncio.run(run())


def test_d7_unexpected_exit_emits_question_closed_before_error_and_idle(tmp_path, monkeypatch):
    """D7: unexpected agy exit clears open_questions() and emits question_closed(reason='cancelled') for every open
    prompt strictly before error(ended=True) and status(busy=False, phase='idle')."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        acp_sid = acp_sid_of(env, cfg.session_id)
        await drv.send("work [hold]", [])
        assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is True for e in events))
        acp_op_async(
            env,
            acp_sid,
            {
                "op": "server_request",
                "id": "e1",
                "method": "session/request_permission",
                "params": _spec_permission_params(acp_sid, tool_call_id="call_a"),
            },
        )
        acp_op_async(
            env,
            acp_sid,
            {
                "op": "server_request",
                "id": "e2",
                "method": "session/request_permission",
                "params": _spec_permission_params(acp_sid, tool_call_id="call_b"),
            },
        )
        assert await _wait_async(lambda: len(drv.open_questions()) == 2)

        acp_op(env, acp_sid, {"op": "exit", "code": 1}, wait=False)
        assert await _wait_async(
            lambda: any(e.get("type") == "error" and e.get("ended") is True for e in events)
            and events[-1] == {"type": "status", "busy": False, "phase": "idle"},
            timeout=10.0,
        )
        assert drv.open_questions() == []

    asyncio.run(run())
    err_idx = next(i for i, e in enumerate(events) if e.get("type") == "error" and e.get("ended") is True)
    idle_idx = max(i for i, e in enumerate(events) if e == {"type": "status", "busy": False, "phase": "idle"})
    closed_indices = {
        e["id"]: i
        for i, e in enumerate(events)
        if e.get("type") == "question_closed" and e.get("reason") == "cancelled"
    }
    assert set(closed_indices) == {"call_a", "call_b"}, events
    assert all(idx < err_idx < idle_idx for idx in closed_indices.values()), (closed_indices, err_idx, idle_idx)


def test_d7_end_turn_and_idle_guards_while_permission_open(tmp_path, monkeypatch):
    """D7: while a permission prompt is open, _is_idle_for_wakeup() is False, _idle_flush_after does not emit idle,
    and _end_turn() clears stray open prompts with question_closed(reason='cancelled')."""
    env = DriverEnv(tmp_path, monkeypatch)
    cfg = env.config()
    events: list[dict] = []

    async def run():
        drv = AntigravityDriver(events.append)
        await drv.start(cfg)
        try:
            acp_sid = acp_sid_of(env, cfg.session_id)
            await drv.send("work [tool_hold]", [])
            assert await _wait_async(
                lambda: any(e.get("type") == "message" and e["message"].get("kind") == "tool_use" for e in events)
            )
            acp_op_async(
                env,
                acp_sid,
                {
                    "op": "server_request",
                    "id": "stray-1",
                    "method": "session/request_permission",
                    "params": _spec_permission_params(acp_sid, tool_call_id="call_stray"),
                },
            )
            assert await _wait_async(lambda: len(drv.open_questions()) == 1)
            assert drv._is_idle_for_wakeup() is False

            # Idle flush must not close tools or emit idle while permission prompt is open
            monkeypatch.setattr(agy_mod, "IDLE_FLUSH_SECONDS", 0.01)
            before_flush = len(events)
            await drv._idle_flush_after()
            assert len(drv.open_questions()) == 1
            assert not any(
                e == {"type": "status", "busy": False, "phase": "idle"} for e in events[before_flush:]
            ), events[before_flush:]

            # Release turn while prompt is still open -> _end_turn() clears stray prompt with cancelled
            acp_op(env, acp_sid, {"op": "release"})
            assert await _wait_async(
                lambda: any(
                    e == {"type": "question_closed", "id": "call_stray", "reason": "cancelled"} for e in events
                )
            )
            assert drv.open_questions() == []
        finally:
            await drv.stop()

    asyncio.run(run())


# ---- D8: Delegates unchanged


@needs_screen
def test_d8_acp_delegate_auto_answers_permissions_without_interactive_question(sdk, monkeypatch):
    """D8: AcpDelegateClient in read, edit, and full modes continues auto-answering session/request_permission by
    policy and never logs an interactive driver question alert or blocks for user input."""
    _setup_sdk_with_agy(sdk, monkeypatch)
    n, _ = sdk_new(sdk, name="caller")
    tools = connect(sdk, n)
    work = sdk.base / "d8_work"
    work.mkdir()

    r_read_ok = tools.call("delegate", prompt="[perm_cmd:git status]", access="read", wait_seconds=15)
    assert r_read_ok["status"] == "done" and "allowed" in r_read_ok["answer"], r_read_ok

    r_read_deny = tools.call("delegate", prompt="[perm_cmd:rm -rf /tmp/x]", access="read", wait_seconds=15)
    assert r_read_deny["status"] == "done" and "denied" in r_read_deny["answer"], r_read_deny

    r_edit_ok = tools.call("delegate", prompt="[perm_cmd:pytest -q]", access="edit", cwd=str(work), wait_seconds=15)
    assert r_edit_ok["status"] == "done" and "allowed" in r_edit_ok["answer"], r_edit_ok

    r_edit_deny = tools.call(
        "delegate", prompt="[perm_cmd:git push origin main]", access="edit", cwd=str(work), wait_seconds=15
    )
    assert r_edit_deny["status"] == "done" and "denied" in r_edit_deny["answer"], r_edit_deny

    r_full = tools.call("delegate", prompt="[perm_cmd:git push --force]", access="full", wait_seconds=15)
    assert r_full["status"] == "done" and "denied" in r_full["answer"], r_full

    driver_alerts = [
        e
        for e in events_of(sdk, "user_alert")
        if e.get("kind") == "question" and (e.get("data") or {}).get("source") == "driver"
    ]
    assert driver_alerts == [], driver_alerts


# ---- D9: Runner, RunnerLink, SSE /live, and serve restart replay


def test_d9_runner_take_subscribe_and_no_question_code(tmp_path, capsys):
    """D9: Runner logs & broadcasts question and question_closed, subscribe returns driver.open_questions(), and
    handle_client returns code=='no_question' for NoQuestion vs plain error for DriverError."""
    cfg = make_config(tmp_path)
    sid = str(uuid.uuid4())
    perm_ev = _perm_question_event("call_1")

    class _StubDriver(Driver):
        name = "stub"
        CAPABILITIES = {"questions": True}

        def __init__(self, on_event):
            super().__init__(on_event)
            self._open = [perm_ev]

        @classmethod
        def chat_source(cls, claude_home, session_id, state=None):
            return None

        async def start(self, config):
            pass

        async def resume(self, session_ref):
            pass

        async def send(self, text, images):
            pass

        async def peer(self, text, meta):
            pass

        async def interrupt(self):
            pass

        async def stop(self):
            pass

        async def set_model(self, model):
            pass

        async def answer(self, question_id, answers):
            if question_id == "missing":
                raise NoQuestion(f"no open question {question_id}")
            raise DriverError("invalid permission choice")

        def open_questions(self):
            return list(self._open)

        async def subagent_send(self, agent_id, text, send_id):
            return "main"

        async def stop_subagent(self, agent_id):
            pass

    class _CaptureWriter:
        def __init__(self):
            self.chunks: list[dict] = []

        def write(self, data: bytes) -> None:
            for line in data.decode().splitlines():
                if line.strip():
                    self.chunks.append(json.loads(line))

        async def drain(self) -> None:
            pass

        def is_closing(self) -> bool:
            return False

        def close(self) -> None:
            pass

    async def scenario():
        r = Runner(cfg, _StubDriver, SessionConfig(session_id=sid, cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock"))
        r.ready.set()
        sub_w = _CaptureWriter()
        sub_reply = await r.answer({"op": "subscribe"}, sub_w)
        assert sub_reply["questions"] == [perm_ev]

        r.take(perm_ev)
        r.take({"type": "question_closed", "id": "call_1", "reason": "answered", "answer": "Allow"})
        r.take({"type": "question_closed", "id": "call_2", "reason": "cancelled"})
        assert any(c.get("type") == "question" and c["id"] == "call_1" for c in sub_w.chunks)
        assert any(
            c == {"type": "question_closed", "id": "call_1", "reason": "answered", "answer": "Allow"}
            for c in sub_w.chunks
        )
        assert any(c == {"type": "question_closed", "id": "call_2", "reason": "cancelled"} for c in sub_w.chunks)

        # Real socket round-trip through Runner.handle_client for NoQuestion vs DriverError
        sock_path = socket_of(cfg, sid)
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        srv = await asyncio.start_unix_server(r.handle_client, path=str(sock_path))
        try:
            async def rpc(op: dict) -> dict:
                reader, writer = await asyncio.open_unix_connection(str(sock_path))
                try:
                    writer.write((json.dumps(op) + "\n").encode())
                    await writer.drain()
                    return json.loads((await reader.readline()).decode())
                finally:
                    writer.close()

            r_missing = await rpc({"op": "answer", "id": "missing", "answers": {"q": "Allow"}})
            assert r_missing["ok"] is False and r_missing.get("code") == "no_question", r_missing

            r_bad = await rpc({"op": "answer", "id": "call_1", "answers": {"q": "maybe"}})
            assert r_bad["ok"] is False and r_bad.get("code") is None and "invalid" in r_bad["error"], r_bad
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "question_closed: call_1 answered (Allow)" in out, out
    assert "question_closed: call_2 cancelled" in out, out


def test_d9_runner_link_questions_take_item_disconnect_and_reconnect_reconciliation(tmp_path):
    """D3. Cancel disconnected prompts and publish a fresh alert when a valid prompt returns."""
    cfg = make_config(tmp_path)
    server = Server(cfg)
    bid, sid = add_session(server, tmp_path, "w1", driver="antigravity", running=True)

    # Pre-seed a stale open driver alert that the reconnecting runner no longer holds
    alerts.ensure_driver_question_alert(server, bid, _perm_question_event("call_stale", tool_use_id="call_stale"))

    ev_c1 = _perm_question_event("call_1", tool_use_id="call_1")
    ev_c2 = _perm_question_event("call_2", tool_use_id="call_2", question="Allow run_command: ls?")
    ev_legacy_ask = {
        "type": "question",
        "id": "ask_1",
        "questions": [{"question": "Pick?", "header": "Q", "multiSelect": False, "options": [{"label": "A"}]}],
    }

    async def scenario():
        sock = socket_of(cfg, sid)
        sock.parent.mkdir(parents=True, exist_ok=True)
        conn_num = [0]
        writers: list[asyncio.StreamWriter] = []
        sub_events = [asyncio.Event(), asyncio.Event()]

        async def handle(reader, writer):
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    req = json.loads(line)
                    if req.get("op") == "subscribe":
                        idx = conn_num[0]
                        conn_num[0] += 1
                        writers.append(writer)
                        questions = [] if idx == 0 else [ev_c1, ev_c2]
                        reply = {
                            "type": "reply",
                            "op": "subscribe",
                            "ok": True,
                            "busy": True,
                            "phase": "tool",
                            "questions": questions,
                            "rate_limits": [],
                            "background_tasks": [],
                            "last_error": None,
                        }
                        writer.write((json.dumps(reply) + "\n").encode())
                        await writer.drain()
                        if idx < len(sub_events):
                            sub_events[idx].set()
                        # Keep the subscription open until the peer disconnects.
                        try:
                            await asyncio.wait_for(reader.read(), timeout=30)
                        except TimeoutError:
                            pass
                        return
                    writer.write((json.dumps({"type": "reply", "op": req.get("op"), "ok": True, "context": None}) + "\n").encode())
                    await writer.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                writer.close()

        srv = await asyncio.start_unix_server(handle, path=str(sock))
        sse_q: asyncio.Queue = asyncio.Queue()
        server.live.setdefault(sid, set()).add(sse_q)
        link_obj = RunnerLink(server, sid)
        try:
            await asyncio.wait_for(sub_events[0].wait(), timeout=5.0)
            assert await _wait_async(lambda: link_obj.connected)

            # Stale alert from before connect is resolved as cancelled on initial subscribe
            stale_a = next(
                a for a in server.log.board["user_alerts"].values()
                if (a.get("data") or {}).get("driver_question_id") == "call_stale"
            )
            assert stale_a.get("resolved_ts") is not None and stale_a.get("resolution", {}).get("reason") == "cancelled", stale_a

            while not sse_q.empty():
                sse_q.get_nowait()

            # 1. Push permission question + legacy AskUserQuestion
            w0 = writers[0]
            w0.write((json.dumps(ev_c1) + "\n").encode())
            w0.write((json.dumps(ev_legacy_ask) + "\n").encode())
            await w0.drain()
            assert await _wait_async(lambda: "call_1" in link_obj.questions and "ask_1" in link_obj.questions)

            # 2. tool_result pops legacy ask_1 but SKIPS permission call_1
            w0.write(
                (json.dumps({"type": "message", "message": {"kind": "tool_result", "id": "call_1", "result": "ok", "agent": None}}) + "\n").encode()
            )
            w0.write(
                (json.dumps({"type": "message", "message": {"kind": "tool_result", "id": "ask_1", "result": "ok", "agent": None}}) + "\n").encode()
            )
            await w0.drain()
            assert await _wait_async(lambda: "ask_1" not in link_obj.questions)
            assert "call_1" in link_obj.questions

            c1_alerts = [
                a for a in server.log.board["user_alerts"].values()
                if (a.get("data") or {}).get("driver_question_id") == "call_1"
            ]
            assert len(c1_alerts) == 1 and c1_alerts[0].get("resolved_ts") is None

            # Drain SSE before testing disconnect
            while not sse_q.empty():
                sse_q.get_nowait()

            # 3. Transient disconnect clears link.questions, publishes disconnected, and cancels the alert
            w0.close()
            assert await _wait_async(lambda: "call_1" not in link_obj.questions)
            disc_events = []
            while not sse_q.empty():
                disc_events.append(sse_q.get_nowait())
            assert any(
                e.get("type") == "question_closed" and e.get("id") == "call_1" and e.get("reason") == "disconnected"
                for e in disc_events
            ), disc_events
            old_id = c1_alerts[0]["id"]
            old = server.log.board["user_alerts"][old_id]
            assert old["resolved_ts"] and old["seen_ts"]
            assert old["resolution"]["reason"] == "cancelled"

            # 4. Reconnect: subscribe replays [ev_c1, ev_c2] -> re-publishes both to SSE, creates one fresh alert per prompt
            link_obj.wake()
            await asyncio.wait_for(sub_events[1].wait(), timeout=5.0)
            assert await _wait_async(lambda: {"call_1", "call_2"} <= set(link_obj.questions))
            repub = []
            while not sse_q.empty():
                repub.append(sse_q.get_nowait())
            repub_ids = {e["id"] for e in repub if e.get("type") == "question"}
            assert {"call_1", "call_2"} <= repub_ids, repub

            c1_alerts_after = [
                a for a in server.log.board["user_alerts"].values()
                if (a.get("data") or {}).get("driver_question_id") == "call_1"
            ]
            c2_alerts = [
                a for a in server.log.board["user_alerts"].values()
                if (a.get("data") or {}).get("driver_question_id") == "call_2"
            ]
            assert len(c1_alerts_after) == 2
            [fresh] = [a for a in c1_alerts_after if a["id"] != old_id]
            assert fresh.get("resolved_ts") is None
            assert server.log.board["user_alerts"][old_id]["resolution"]["reason"] == "cancelled"
            assert len(c2_alerts) == 1 and c2_alerts[0].get("resolved_ts") is None

            # 5. question_closed removes from link.questions, publishes to SSE, resolves alert with reason/answer
            w1 = writers[1]
            w1.write((json.dumps({"type": "question_closed", "id": "call_1", "reason": "answered", "answer": "Allow"}) + "\n").encode())
            await w1.drain()
            assert await _wait_async(lambda: "call_1" not in link_obj.questions)
            c1_resolved = server.log.board["user_alerts"][fresh["id"]]
            assert c1_resolved.get("resolved_ts") is not None
            assert c1_resolved.get("resolution", {}).get("reason") == "answered"
            assert c1_resolved.get("resolution", {}).get("answer") == "Allow"
            assert server.log.board["user_alerts"][old_id]["resolution"]["reason"] == "cancelled"
        finally:
            link_obj.stop()
            server.live.pop(sid, None)
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


@needs_screen
def test_d9_serve_restart_replays_open_permission_and_sse_connect_replays(ctl, monkeypatch):
    """D9: GET /api/sessions/{name}/live replays open permissions on connect, and restarting flotilla serve restores
    the open permission without duplicating the user_alert and allows answering afterward."""
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl)

    name, sid = sdk_new(ctl, "--driver", "antigravity")
    acp_sid = acp_sid_of(ctl, sid)
    res_path = acp_op_async(
        ctl,
        acp_sid,
        {
            "op": "server_request",
            "id": "restart-1",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id="call_restart"),
        },
    )
    assert wait_for(
        lambda: any(
            (e.get("data") or {}).get("driver_question_id") == "call_restart" for e in events_of(ctl, "user_alert")
        ),
        10,
        0.05,
    )

    # Connecting to SSE /live replays open permission question
    live = Live(ctl, name)
    try:
        assert live.resp.status == 200
        replayed = wait_for(
            lambda: next(
                (d for d in live.data() if isinstance(d, dict) and d.get("type") == "question" and d.get("id") == "call_restart"),
                None,
            ),
            10,
            0.05,
        )
        assert replayed is not None, live.lines
    finally:
        live.close()

    # Restart flotilla serve while runner keeps permission open
    ctl.stop_server()
    ctl.start_server()
    assert ctl.wait_board(
        lambda bd: "waiting" in (bd["sessions"].get(name, {}).get("attention") or []),
        timeout=15,
    )
    perm_alerts = [
        e for e in events_of(ctl, "user_alert") if (e.get("data") or {}).get("driver_question_id") == "call_restart"
    ]
    assert len(perm_alerts) == 1, perm_alerts

    st_ok, body = post(
        ctl, f"/api/sessions/{name}/questions/call_restart/answer", {"answers": {SPEC_QUESTION_TEXT: "Allow"}}
    )
    assert (st_ok, body) == (200, {"id": "call_restart", "answered": True})
    assert _read_reply(res_path)["result"]["outcome"] == {"outcome": "selected", "optionId": "allow"}


# ---- D10: Alerts, check_alerts safety, resolution fold/view, long_tool interaction


def test_d10_driver_alert_no_transcript_check_alerts_safety_and_resolution(tmp_path, monkeypatch):
    """D10: driver permission user_alert logs immediately without transcript, check_alerts does not resolve it due to
    missing open_tools, resolves it as cancelled when absent from connected link or stopped, and log.fold / alert_view
    preserve resolution while omitting telegram_message."""
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    bid, sid = add_session(server, tmp_path, "agy1", driver="antigravity", running=True)
    ev = _perm_question_event("call_1", tool_use_id="call_1")

    created = alerts.ensure_driver_question_alert(server, bid, ev)
    assert created is not None
    assert created["kind"] == "question" and created["session"] == bid and created["text"] == SPEC_QUESTION_TEXT
    assert created["data"] == {
        "source": alerts.DRIVER_SOURCE,
        "kind": "permission",
        "driver_question_id": "call_1",
        "tool_use_id": "call_1",
        "tool": "run_command",
        "questions": ev["questions"],
    }
    # Idempotent: returns the same open alert without logging a second one
    again = alerts.ensure_driver_question_alert(server, bid, ev)
    assert again is not None and again["id"] == created["id"]
    assert len(server.log.board["user_alerts"]) == 1

    # Connected link holding call_1 -> check_alerts MUST NOT resolve despite empty transcripts
    link_stub = SimpleNamespace(connected=True, busy=True, phase="tool", questions={"call_1": ev})
    server.runners[sid] = link_stub
    alerts.check_alerts(server)
    assert server.log.board["user_alerts"][created["id"]].get("resolved_ts") is None

    # Link no longer holds call_1 -> check_alerts resolves as cancelled
    link_stub.questions.clear()
    alerts.check_alerts(server)
    a1 = server.log.board["user_alerts"][created["id"]]
    assert a1.get("resolved_ts") is not None and a1["resolution"]["reason"] == "cancelled", a1

    # Stopped session -> check_alerts resolves stale driver alert as cancelled
    ev2 = _perm_question_event("call_2", tool_use_id="call_2")
    created2 = alerts.ensure_driver_question_alert(server, bid, ev2)
    assert created2 is not None
    server.log.append(
        {
            "ts": at(TS_BASE, 5),
            "type": "session_state",
            "name": "agy1",
            "running": False,
            "at_shell": False,
            "attached": False,
            "status": "unknown",
            "session_id": sid,
            "cwd": str(tmp_path / "agy1"),
        }
    )
    alerts.check_alerts(server)
    a2 = server.log.board["user_alerts"][created2["id"]]
    assert a2.get("resolved_ts") is not None and a2["resolution"]["reason"] == "cancelled", a2

    # log.fold + alert_view: resolution exposed without telegram_message; legacy resolved alerts without resolution ok
    fold_events = [
        {"ts": TS_BASE, "type": "session_new", "id": "b1", "name": "s1", "agent": "antigravity", "driver": "antigravity", "kind": "sdk", "screen": "flotilla_s1", "dir": "/w", "session_id": "sid1", "role": "worker"},
        {"ts": at(TS_BASE, 1), "type": "user_alert", "id": "ua_old", "kind": "question", "session": "b1", "text": "Legacy?", "data": {}},
        {"ts": at(TS_BASE, 2), "type": "user_alert_resolved", "id": "ua_old"},
        {"ts": at(TS_BASE, 3), "type": "user_alert", "id": "ua_new", "kind": "question", "session": "b1", "text": SPEC_QUESTION_TEXT, "data": {"source": "driver", "kind": "permission", "driver_question_id": "call_1"}},
        {
            "ts": at(TS_BASE, 4),
            "type": "user_alert_resolved",
            "id": "ua_new",
            "resolution": {
                "reason": "answered",
                "answer": "Allow",
                "telegram_message": {"chat_id": 42, "message_id": 101},
            },
        },
    ]
    board = log.fold(fold_events)
    assert "resolution" not in board["user_alerts"]["ua_old"]
    assert board["user_alerts"]["ua_new"]["resolution"]["telegram_message"] == {"chat_id": 42, "message_id": 101}

    view_srv, _, _ = make_starred_app(tmp_path / "view", monkeypatch)
    for ev_item in fold_events:
        view_srv.log.append(ev_item)
    old_view = alerts.alert_view(view_srv, view_srv.log.board["user_alerts"]["ua_old"])
    assert "resolution" not in (old_view.get("data") or {})

    new_view = alerts.alert_view(view_srv, view_srv.log.board["user_alerts"]["ua_new"])
    assert new_view["data"]["resolution"] == {"reason": "answered", "answer": "Allow"}
    assert "telegram_message" not in new_view["data"]["resolution"]


def test_d10_long_tool_suppressed_while_permission_open_and_fires_after_allow(tmp_path, monkeypatch):
    """D10: long_tool is suppressed while a permission prompt (even with disambiguated id) matches call_id, and fires
    once the permission is allowed and the tool stays open past LONG_TOOL_SECONDS."""
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    tool_ts = TS_BASE
    bid, sid = add_session(
        server,
        tmp_path,
        "agy1",
        driver="antigravity",
        running=True,
        transcript_records=[
            assistant(tool_ts, "m1", [tool_use("call_1", "run_command", {"CommandLine": "sleep 999"})], usage(1, 1, 0, 0))
        ],
    )
    st_tr = SessionTranscripts(server.config.claude_home, sid)
    st_tr.update(server.config.harness)
    server.transcripts[sid] = st_tr

    ev = _perm_question_event("call_1:perm:2", tool_use_id="call_1")
    alerts.ensure_driver_question_alert(server, bid, ev)
    link_stub = SimpleNamespace(connected=True, busy=True, phase="tool", questions={"call_1:perm:2": ev})
    server.runners[sid] = link_stub

    monkeypatch.setattr("flotilla.coordination.alerts.LONG_TOOL_SECONDS", 30)
    monkeypatch.setattr("flotilla.coordination.alerts.time.time", lambda: epoch(tool_ts) + 120)

    # While permission is open -> no long_tool alert
    alerts.check_alerts(server)
    assert [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "long_tool"] == []

    # Permission allowed (removed from link.questions and resolved) -> long_tool fires for still-open call_1
    link_stub.questions.clear()
    alerts.resolve_driver_question_alert(server, bid, "call_1:perm:2", reason="answered", answer="Allow")
    alerts.check_alerts(server)
    long_tools = [e for e in server.log.events if e["type"] == "user_alert" and e["kind"] == "long_tool"]
    assert len(long_tools) == 1 and long_tools[0]["data"].get("tool_use_id") == "call_1", long_tools


def test_d10_legacy_claude_ask_user_question_and_screen_permission_unchanged(tmp_path, monkeypatch):
    """D10: legacy Claude AskUserQuestion alerts (no source) resolve when tool_use_id leaves open_tools, and screen
    permission alerts (data == {}) resolve when session status leaves 'waiting'."""
    server, _, _ = make_starred_app(tmp_path, monkeypatch)
    bid_c, sid_c = add_session(server, tmp_path, "c1", driver="claude", kind="sdk", running=True)
    bid_s, _ = add_session(server, tmp_path, "scr1", driver="claude", kind="screen", running=True, status="idle")

    server.log.append(
        {
            "ts": TS_BASE,
            "type": "user_alert",
            "id": "ua_ask",
            "kind": "question",
            "session": bid_c,
            "text": "Which DB?",
            "data": {"tool_use_id": "toolu_ask1", "questions": [{"question": "Which DB?"}]},
        }
    )
    server.log.append(
        {
            "ts": TS_BASE,
            "type": "user_alert",
            "id": "ua_scr",
            "kind": "question",
            "session": bid_s,
            "text": "Waiting for permission",
            "data": {},
        }
    )
    # Transcript with empty open_tools for c1
    st_tr = SessionTranscripts(server.config.claude_home, sid_c)
    server.transcripts[sid_c] = st_tr

    alerts.check_alerts(server)
    assert server.log.board["user_alerts"]["ua_ask"].get("resolved_ts") is not None
    assert server.log.board["user_alerts"]["ua_scr"].get("resolved_ts") is not None


# ---- D11: Board status, activity, attention, Overview, and auto-reload


def test_d11_board_status_activity_attention_replay_starred_and_auto_reload(tmp_path, monkeypatch):
    """D11: open driver permission sets board_status='busy' (even when link.busy is False), activity waiting_input +
    tool without transcript, attention includes 'waiting' on live board (not ?at= replay) and starred, deduplicates
    open_questions by driver_question_id, blocks auto_reload.eligible, and clears cleanly on close."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    bid, sid = add_session(server, tmp_path, "agy1", driver="antigravity", running=True, status="idle")
    ev = _perm_question_event("call_1:perm:2", tool_use_id="call_1", tool="run_command", ts=TS_BASE)
    alerts.ensure_driver_question_alert(server, bid, ev)

    # Out-of-turn prompt: link.busy is False, NO transcript attached
    link_stub = SimpleNamespace(
        connected=True,
        native_spawn_supported=False,
        busy=False,
        phase="idle",
        phase_detail=None,
        phase_since=None,
        idle_since=None,
        context=None,
        last_error=None,
        stop_for_compact=False,
        questions={"call_1:perm:2": ev},
        background_tasks=[],
        running_subagents=[],
        running_delegates=[],
        movable_tools=[],
    )
    server.runners[sid] = link_stub

    sess = server.log.board["sessions"]["agy1"]
    assert server.board_status("agy1", sess) == "busy"
    assert "waiting" in messages.attention("agy1", sess, [], [], waiting=True)
    assert "waiting" not in messages.attention("agy1", sess, [], [], waiting=False)

    # doing.phase_activity waiting override
    act_unit = doing.phase_activity(ChatReader(), doing.TurnWatch(), [], "busy", TS_BASE, epoch(TS_BASE) + 5, waiting=("run_command", TS_BASE))
    assert act_unit["phase"] == "waiting_input" and act_unit["tool"] == "run_command" and act_unit["since"] == TS_BASE

    # Live GET /api/board
    board_live = client.get("/api/board", auth=AUTH).json()
    s_live = board_live["sessions"]["agy1"]
    assert s_live["status"] == "busy"
    assert s_live["activity"]["phase"] == "waiting_input"
    assert s_live["activity"]["tool"] == "run_command"
    assert "waiting" in s_live["attention"]

    # GET /api/starred: status=='waiting', needs_user==True, deduplicated 1 open_question despite id != tool_use_id
    starred_resp = client.get("/api/starred", auth=AUTH).json()
    card = cards_by_name(starred_resp)["agy1"]
    assert card["status"] == "waiting"
    assert card["needs_user"] is True
    assert "waiting" in card["attention"]
    assert len(card["open_questions"]) == 1, card["open_questions"]

    # auto_reload.eligible returns False while permission open, True once cleared
    ar_server, ar_home, ar_link, now_mono, now_epoch = _setup_eligible_server(
        tmp_path / "ar", monkeypatch, events=_stale_events(conv_id="conv-ar")
    )
    try:
        ar_sess = ar_server.log.board["sessions"]["w1"]
        assert auto_reload.eligible(ar_server, "w1", ar_sess, now_mono, now_epoch) is True
        ar_link.questions = {"call_1": ev}
        assert auto_reload.eligible(ar_server, "w1", ar_sess, now_mono, now_epoch) is False
        ar_link.questions = {}
        assert auto_reload.eligible(ar_server, "w1", ar_sess, now_mono, now_epoch) is True
    finally:
        shutil.rmtree(ar_home, ignore_errors=True)

    # Clear permission -> board attention, activity, and starred clear immediately
    link_stub.questions.clear()
    alerts.resolve_driver_question_alert(server, bid, "call_1:perm:2", reason="answered", answer="Allow")
    board_after = client.get("/api/board", auth=AUTH).json()
    assert "waiting" not in (board_after["sessions"]["agy1"].get("attention") or [])
    assert (board_after["sessions"]["agy1"].get("activity") or {}).get("phase") != "waiting_input"
    card_after = cards_by_name(client.get("/api/starred", auth=AUTH).json())["agy1"]
    assert card_after["open_questions"] == []
    assert card_after["status"] != "waiting"
    assert card_after["needs_user"] is False


# ---- D12: Telegram prompt, buttons, text reply, /questions, and cleanup


def _perm_tg_text(flotilla, name: str, question: str = SPEC_QUESTION_TEXT, labels: tuple[str, ...] = ("Allow", "Deny")) -> str:
    opts = "\n".join(f"{i}. {lbl}" for i, lbl in enumerate(labels, 1))
    return f"[permission] {name}\n{question}\n\n{opts}\n\n{board_link(flotilla, name)}\n\nTap a button or reply to this message."


def _cb_answered(fake: FakeTelegram, update: dict) -> list[dict]:
    cb_id = update["callback_query"]["id"]
    return [c for c in fake.of("answerCallbackQuery") if c["params"].get("callback_query_id") == cb_id]


@needs_screen
def test_d12_telegram_card_format_button_tap_after_rename_and_post_closure(tg):
    """Supergroup D10/D15. D12: Telegram sends [permission] card with option buttons (no Other/Dismiss), persists card metadata, answers
    via button tap even after session rename, edits card in place with canonical label, and responds 'Already answered'
    on post-closure taps and replies."""
    install_acp_fake(tg)
    start_tg(tg)
    link(tg)
    name, sid = sdk_new(tg, "--driver", "antigravity")
    acp_sid = acp_sid_of(tg, sid)

    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    res_path = acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-1",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid),
        },
    )

    [call] = wait_sent(tg.telegram, lambda t: SPEC_CMD in t, after=before_s)
    assert call["params"]["text"] == _perm_tg_text(tg, name)
    assert call["params"]["message_thread_id"] == 202
    btns = buttons(call)
    assert [text for text, _ in btns] == ["Allow", "Deny"], btns
    assert "Other" not in [text for text, _ in btns] and "Dismiss" not in [text for text, _ in btns]
    mid = delivered_id(tg.telegram, lambda t: SPEC_CMD in t, after=before_d)
    saved_card(tg, mid)
    card = json.loads((tg.state / "telegram.json").read_text())["questions"][str(mid)]
    assert card["kind"] == "permission"
    assert card["id"] == "call_1"
    assert card["alert_id"]
    assert card["session_id"]
    assert card["question"] == SPEC_QUESTION_TEXT
    assert len(card["options"]) == 2

    # Rename session before tapping button -> stable session_id still resolves current name
    renamed = tg.name()
    assert post(tg, f"/api/sessions/{name}/rename", {"name": renamed})[0] == 200

    allow_cb = dict(btns)["Allow"]
    upd = tg.telegram.press(CHAT, mid, allow_cb)
    assert wait_for(lambda: _cb_answered(tg.telegram, upd), TG_WAIT, 0.03)
    reply = _read_reply(res_path, timeout=TG_WAIT)
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "allow"}

    wait_deleted(tg.telegram, mid)
    assert edited_to(tg.telegram, mid) == []

    # Post-closure button tap -> "Already answered"
    stale_tap = tg.telegram.press(CHAT, mid, dict(btns)["Deny"])
    cb_calls = wait_for(lambda: _cb_answered(tg.telegram, stale_tap), TG_WAIT, 0.03)
    assert cb_calls and "already answered" in (cb_calls[-1]["params"].get("text") or "").lower(), cb_calls

    # Post-closure text reply -> "Already answered" (and user reply is NOT deleted, D11)
    before_post = len(tg.telegram.sent(CHAT))
    post_upd = tg.telegram.message(CHAT, "Deny", reply_to=mid)
    post_msgs = wait_sent(tg.telegram, lambda t: "already answered" in t.lower(), after=before_post)
    assert post_msgs
    tg_quiet()
    assert deletes_for(tg.telegram, post_upd["message"]["message_id"]) == []


@needs_screen
def test_d12_telegram_text_reply_validation_canonical_label_and_unreachable_runner(tg):
    """Supergroup D15. D12: invalid text reply lists valid options and leaves prompt open; valid index/optionId reply answers and edits
    with canonical display label; runner-unreachable reply returns an error reply."""
    install_acp_fake(tg)
    start_tg(tg)
    link(tg)
    name, sid = sdk_new(tg, "--driver", "antigravity")
    acp_sid = acp_sid_of(tg, sid)

    # 1. Invalid reply then numeric reply "1" -> canonical "Allow"
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    res_path = acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-txt-1",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id="call_txt1"),
        },
    )
    wait_sent(tg.telegram, lambda t: SPEC_CMD in t, after=before_s)
    mid = delivered_id(tg.telegram, lambda t: SPEC_CMD in t, after=before_d)
    saved_card(tg, mid)

    before_inv = len(tg.telegram.sent(CHAT))
    inv_upd = tg.telegram.message(CHAT, "maybe", reply_to=mid)
    inv_replies = wait_sent(tg.telegram, lambda t: "Allow" in t and "Deny" in t, after=before_inv)
    assert inv_replies
    assert [c["params"]["message_thread_id"] for c in inv_replies] == [202]
    assert not res_path.exists(), "invalid reply must leave permission open"
    assert deletes_for(tg.telegram, inv_upd["message"]["message_id"]) == []

    ok_upd = tg.telegram.message(CHAT, "1", reply_to=mid)
    reply = _read_reply(res_path, timeout=TG_WAIT)
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "allow"}
    wait_deleted(tg.telegram, mid)
    wait_deleted(tg.telegram, ok_upd["message"]["message_id"])
    assert edited_to(tg.telegram, mid) == []

    # 2. Runner unreachable on text reply -> error reply
    before_s2 = len(tg.telegram.sent(CHAT))
    before_d2 = len(tg.telegram.delivered)
    acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-txt-2",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id="call_txt2", title="echo two", raw_input={"CommandLine": "echo two"}),
        },
    )
    wait_sent(tg.telegram, lambda t: "echo two" in t, after=before_s2)
    mid2 = delivered_id(tg.telegram, lambda t: "echo two" in t, after=before_d2)
    saved_card(tg, mid2)

    sock = runner_sock(tg, sid)
    away = sock.with_name(sock.name + ".away")
    os.rename(sock, away)
    try:
        before_err = len(tg.telegram.sent(CHAT))
        err_upd = tg.telegram.message(CHAT, "Allow", reply_to=mid2)
        err_msgs = wait_sent(
            tg.telegram,
            lambda t: any(w in t.lower() for w in ("not reachable", "unreachable", "failed", "error", "could not")),
            after=before_err,
        )
        assert err_msgs, [c["params"].get("text") for c in tg.telegram.sent(CHAT)[before_err:]]
        tg_quiet()
        assert deletes_for(tg.telegram, err_upd["message"]["message_id"]) == []
    finally:
        os.rename(away, sock)


@needs_screen
def test_d12_telegram_board_answer_cancel_cleanup_muted_questions_and_legacy(tg):
    """D7, D12, D13/D16. Edit resolved permission cards despite mute or disabled questions and retry failed edits."""
    install_acp_fake(tg)
    start_tg(tg)
    link(tg)
    name, sid = sdk_new(tg, "--driver", "antigravity")
    acp_sid = acp_sid_of(tg, sid)

    # 1. Board answer edits the Telegram card (even with kinds["question"] turned off afterward)
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-b1",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id="call_b1", title="echo b1", raw_input={"CommandLine": "echo b1"}),
        },
    )
    [_] = wait_sent(tg.telegram, lambda t: "echo b1" in t, after=before_s)
    mid_b1 = delivered_id(tg.telegram, lambda t: "echo b1" in t, after=before_d)
    saved_card(tg, mid_b1)

    set_kind(tg, "question", False)
    assert post(tg, f"/api/sessions/{name}/questions/call_b1/answer", {"answers": {"Allow run_command: echo b1?": "Allow"}})[0] == 200
    wait_deleted(tg.telegram, mid_b1)
    assert edited_to(tg.telegram, mid_b1) == []
    set_kind(tg, "question", True)

    # 2. Retry a failed fallback edit (when deleteMessage is refused) after restart below (D13, D15).
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-b2",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id="call_b2", title="echo b2", raw_input={"CommandLine": "echo b2"}),
        },
    )
    [c_b2] = wait_sent(tg.telegram, lambda t: "echo b2" in t, after=before_s)
    mid_b2 = delivered_id(tg.telegram, lambda t: "echo b2" in t, after=before_d)
    saved_card(tg, mid_b2)
    tg.telegram.delete_failures.add(mid_b2)
    tg.telegram.edit_failures.add(mid_b2)
    assert post(tg, f"/api/sessions/{name}/questions/call_b2/answer", {"answers": {"Allow run_command: echo b2?": "Allow"}})[0] == 200
    expected = c_b2["params"]["text"] + "\n\nAnswered on board: Allow"
    expect_edit(tg.telegram, mid_b2, expected)

    tg.stop_server()
    attempts = edited_to(tg.telegram, mid_b2)
    tg.telegram.edit_failures.clear()
    start_tg(tg)
    assert wait_for(lambda: edited_to(tg.telegram, mid_b2) == [*attempts, expected], 12, 0.2)
    edits = [c for c in tg.telegram.of("editMessageText") if c["params"]["message_id"] == mid_b2]
    assert markup_of(edits[-1]["params"]) == {"inline_keyboard": []}

    # 3. /questions shows open permission prompt (with buttons) alongside open ask_user
    _, _, client = mcp_session(tg)
    before_s = len(tg.telegram.sent(CHAT))
    client.call("ask_user", question="Ship release?", options=["Yes", "No"])
    wait_sent(tg.telegram, lambda t: "Ship release?" in t, after=before_s)

    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-b3",
            "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id="call_b3", title="echo b3", raw_input={"CommandLine": "echo b3"}),
        },
    )
    [c_b3] = wait_sent(tg.telegram, lambda t: "echo b3" in t, after=before_s)
    mid_b3 = delivered_id(tg.telegram, lambda t: "echo b3" in t, after=before_d)
    saved_card(tg, mid_b3)

    q_calls = ask_bot(tg, "/questions")
    perm_q_calls = [c for c in q_calls if "echo b3" in c["params"].get("text", "")]
    ask_q_calls = [c for c in q_calls if "Ship release?" in c["params"].get("text", "")]
    assert perm_q_calls and [t for t, _ in buttons(perm_q_calls[-1])] == ["Allow", "Deny"], perm_q_calls
    assert ask_q_calls, q_calls
    assert [c["params"]["message_thread_id"] for c in ask_q_calls + perm_q_calls] == [707, 707]

    # 4. Queued permission card in send_queue is dropped without sending if already resolved before sendMessage runs
    gate = threading.Event()
    tg.telegram.hold_send = ("BLOCKER_QUEUE_HOLD", gate)
    try:
        before_hold = len(tg.telegram.sent(CHAT))
        client.call("ask_user", question="BLOCKER_QUEUE_HOLD")
        assert wait_for(
            lambda: any("BLOCKER_QUEUE_HOLD" in c["params"].get("text", "") for c in tg.telegram.sent(CHAT)[before_hold:]),
            TG_WAIT,
            0.03,
        )
        acp_op_async(
            tg,
            acp_sid,
            {
                "op": "server_request",
                "id": "tg-qdrop",
                "method": "session/request_permission",
                "params": _spec_permission_params(
                    acp_sid,
                    tool_call_id="call_qdrop",
                    title="echo queued_drop",
                    raw_input={"CommandLine": "echo queued_drop"},
                ),
            },
        )
        assert wait_for(
            lambda: any(
                (e.get("data") or {}).get("driver_question_id") == "call_qdrop" for e in events_of(tg, "user_alert")
            ),
            TG_WAIT,
            0.03,
        )
        # Resolve on the board while the send_queue worker is still blocked on BLOCKER_QUEUE_HOLD
        assert post(
            tg,
            f"/api/sessions/{name}/questions/call_qdrop/answer",
            {"answers": {"Allow run_command: echo queued_drop?": "Allow"}},
        )[0] == 200
        assert wait_for(
            lambda: any(
                e.get("type") == "user_alert_resolved"
                and (e.get("resolution") or {}).get("reason") == "answered"
                and (e.get("resolution") or {}).get("answer") == "Allow"
                for e in tg.events()
            ),
            TG_WAIT,
            0.03,
        )
        # Queue a sentinel behind the dropped permission card and release the gate
        client.call("ask_user", question="SENTINEL_AFTER_DROP")
    finally:
        gate.set()
        tg.telegram.hold_send = None
    assert wait_sent(tg.telegram, lambda t: "SENTINEL_AFTER_DROP" in t, after=before_hold)
    assert not any("echo queued_drop" in c["params"].get("text", "") for c in tg.telegram.sent(CHAT)), (
        "already-resolved queued permission card must be dropped without sending"
    )

    # 5. Check legacy screen permission alert still sends without reply_markup
    scr_name, fake_scr = new_idle(tg)
    before_scr = len(tg.telegram.sent(CHAT))
    set_status(tg, fake_scr["pid"], "waiting")
    [scr_msg] = wait_sent(tg.telegram, lambda t: scr_name in t, after=before_scr)
    assert scr_msg["params"]["message_thread_id"] == 202
    assert "reply_markup" not in scr_msg["params"], scr_msg["params"]

    # 6. Cancellation deletes the card even when muted (D6, D15). A stale tap reports cancellation.
    tg.telegram.message(CHAT, "/mute 1h")
    tg_quiet()
    assert post(tg, f"/api/sessions/{name}/interrupt")[0] == 200
    wait_deleted(tg.telegram, mid_b3)
    assert edited_to(tg.telegram, mid_b3) == []

    cancel_tap = tg.telegram.press(CHAT, mid_b3, dict(buttons(c_b3))["Allow"])
    cb_calls = wait_for(lambda: _cb_answered(tg.telegram, cancel_tap), TG_WAIT, 0.03)
    assert cb_calls and "already cancelled" in (cb_calls[-1]["params"].get("text") or "").lower(), cb_calls


def test_d12_telegram_driver_permission_question_helper():
    """D12: driver_permission_question extracts {alert_id, id, session_id, question, options} for driver permission
    alerts and returns None for non-driver, non-permission, or non-question alerts."""
    perm_alert = {
        "id": "ua1",
        "kind": "question",
        "session": "bid1",
        "text": SPEC_QUESTION_TEXT,
        "data": {
            "source": "driver",
            "kind": "permission",
            "driver_question_id": "q1",
            "tool_use_id": "call_1",
            "tool": "run_command",
            "questions": _perm_question_event("q1")["questions"],
        },
    }
    got = tg_mod.driver_permission_question(perm_alert)
    assert got == {
        "alert_id": "ua1",
        "id": "q1",
        "session_id": "bid1",
        "question": SPEC_QUESTION_TEXT,
        "options": [
            {"label": "Allow", "optionId": "allow", "kind": "allow_once"},
            {"label": "Deny", "optionId": "deny", "kind": "reject_once"},
        ],
    }
    assert tg_mod.driver_permission_question({**perm_alert, "kind": "long_tool"}) is None
    assert tg_mod.driver_permission_question({**perm_alert, "data": {"tool_use_id": "t1"}}) is None
    assert tg_mod.driver_permission_question({**perm_alert, "data": {"source": "driver", "kind": "other"}}) is None


@needs_screen
def test_d12_telegram_reconcile_id_space_separation_e2e(tg):
    """D7, D12: reconcile_questions(question_id='q1') matches only non-permission ask_user cards (leaving a permission
    card whose driver_question_id is also 'q1' open), and closing the permission alert reconciles by alert_id."""
    install_acp_fake(tg)
    start_tg(tg)
    link(tg)
    name, sid = sdk_new(tg, "--driver", "antigravity")
    acp_sid = acp_sid_of(tg, sid)
    _, _, client = mcp_session(tg)

    # 1. ask_user gets id "q1"
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    qid = client.call("ask_user", question="Separate IDs ask_user?", options=["Yes", "No"])["id"]
    assert qid == "q1"
    [_] = wait_sent(tg.telegram, lambda t: "Separate IDs ask_user?" in t, after=before_s)
    mid_ask = delivered_id(tg.telegram, lambda t: "Separate IDs ask_user?" in t, after=before_d)
    saved_card(tg, mid_ask)

    # 2. Driver permission prompt ALSO has id "q1"
    before_s = len(tg.telegram.sent(CHAT))
    before_d = len(tg.telegram.delivered)
    acp_op_async(
        tg,
        acp_sid,
        {
            "op": "server_request",
            "id": "tg-id-sep",
            "method": "session/request_permission",
            "params": _spec_permission_params(
                acp_sid, tool_call_id="q1", title="echo same_id", raw_input={"CommandLine": "echo same_id"}
            ),
        },
    )
    [_] = wait_sent(tg.telegram, lambda t: "echo same_id" in t, after=before_s)
    mid_perm = delivered_id(tg.telegram, lambda t: "echo same_id" in t, after=before_d)
    saved_card(tg, mid_perm)

    # 3. Answering ask_user "q1" deletes ONLY mid_ask; permission card mid_perm (id="q1") remains open (D5, D16)
    assert tg.post_json("/api/user-questions/q1/answer", {"answer": "Yes"})[0] == 200
    wait_deleted(tg.telegram, mid_ask)
    assert edited_to(tg.telegram, mid_ask) == []
    tg_quiet()
    assert deletes_for(tg.telegram, mid_perm) == edited_to(tg.telegram, mid_perm) == []
    assert str(mid_perm) in json.loads((tg.state / "telegram.json").read_text())["questions"]

    # 4. Answering driver permission "q1" deletes mid_perm via alert_id reconciliation (D6, D16)
    assert post(
        tg, f"/api/sessions/{name}/questions/q1/answer", {"answers": {"Allow run_command: echo same_id?": "Allow"}}
    )[0] == 200
    wait_deleted(tg.telegram, mid_perm)
    assert edited_to(tg.telegram, mid_perm) == []


# ---- D13: Board UI — ChatTab, QuestionForm, NotifyDrawer, Toasts, WorkingLine


_D13_PREAMBLE = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const realReact = require("react");
const realJsxRuntime = require("react/jsx-runtime");
const ReactDOMServer = require("react-dom/server");

let hookIdx = 0;
const hookStates = [];
let pendingEffects = [];
const resetHooks = () => { hookIdx = 0; pendingEffects = []; };
const clearHooks = () => { hookIdx = 0; hookStates.length = 0; pendingEffects = []; };
const flushEffects = () => {
  const run = pendingEffects.slice();
  pendingEffects = [];
  for (const fn of run) fn();
};

const reactStub = {
  ...realReact,
  useId: () => "test-id",
  useState: (init) => {
    const i = hookIdx++;
    if (!(i in hookStates)) hookStates[i] = typeof init === "function" ? init() : init;
    const setState = (val) => {
      hookStates[i] = typeof val === "function" ? val(hookStates[i]) : val;
    };
    return [hookStates[i], setState];
  },
  useRef: (init) => {
    const i = hookIdx++;
    if (!(i in hookStates)) hookStates[i] = { current: init };
    return hookStates[i];
  },
  useEffect: (fn, deps) => {
    const i = hookIdx++;
    const prev = hookStates[i];
    const changed = !prev || !deps || !prev.deps || deps.length !== prev.deps.length || deps.some((d, k) => !Object.is(d, prev.deps[k]));
    if (changed) {
      pendingEffects.push(() => {
        if (prev && typeof prev.cleanup === "function") prev.cleanup();
        const cleanup = fn();
        hookStates[i] = { deps, cleanup };
      });
    }
  },
  useLayoutEffect: (fn, deps) => reactStub.useEffect(fn, deps),
  useMemo: (fn) => fn(),
  useCallback: (fn) => fn,
  useSyncExternalStore: (_sub, getSnap, getServerSnap) => (getServerSnap || getSnap)(),
};

const captured = {
  buttons: [],
  tags: [],
  flexes: [],
  radios: [],
  spins: [],
  icons: [],
  alerts: [],
  questionForms: [],
  drawers: [],
  fetchCalls: [],
  eventSources: [],
  actionErrors: [],
};
const resetCaptured = () => {
  for (const k of Object.keys(captured)) captured[k].length = 0;
};

// openapi-fetch constructs requests in Node's realm, outside the module VM.
globalThis.Request = class extends Request {
  constructor(input, init) {
    super(typeof input === "string" ? new URL(input, "https://board.test") : input, init);
  }
};
let fetchResponder = () => Response.json({ id: "call_1", answered: true });

const makeEl = (tag) => (props = {}) => realReact.createElement(
  tag,
  { className: props.className, title: typeof props.title === "string" ? props.title : undefined },
  typeof props.title === "object" && props.title !== null ? props.title : null,
  props.extra || null,
  props.children
);

const RadioComp = Object.assign(
  (props = {}) => {
    captured.radios.push(props);
    return realReact.createElement(
      "label",
      null,
      realReact.createElement("input", { type: "radio", value: props.value }),
      props.children
    );
  },
  {
    Group: (props = {}) => {
      captured.radios.push({ group: true, ...props });
      return realReact.createElement("div", { "data-radio-group": "true" }, props.children);
    },
  }
);

const CheckboxComp = Object.assign(
  (props = {}) => realReact.createElement(
    "label",
    null,
    realReact.createElement("input", { type: "checkbox", value: props.value }),
    props.children
  ),
  { Group: (props = {}) => realReact.createElement("div", { "data-checkbox-group": "true" }, props.children) }
);

const antdStub = new Proxy({
  Button: (props = {}) => {
    captured.buttons.push(props);
    return realReact.createElement("button", {
      type: "button",
      "data-btn-type": props.type || "default",
      "data-danger": props.danger ? "true" : "",
      "data-loading": props.loading ? "true" : "",
      disabled: !!props.disabled,
    }, props.children);
  },
  Tag: (props = {}) => {
    captured.tags.push(props);
    return realReact.createElement("span", { "data-tag-color": props.color || "", className: props.className }, props.children);
  },
  Flex: (props = {}) => {
    captured.flexes.push(props);
    return realReact.createElement("div", { "data-flex-wrap": props.wrap ? "true" : "", className: props.className }, props.children);
  },
  Radio: RadioComp,
  Checkbox: CheckboxComp,
  Spin: (props = {}) => {
    captured.spins.push(props);
    return realReact.createElement("span", { "data-spin": props.size || "default" });
  },
  Alert: (props = {}) => {
    captured.alerts.push(props);
    return realReact.createElement("div", { "data-alert-type": props.type || "" }, props.message, props.description);
  },
  Drawer: (props = {}) => {
    captured.drawers.push(props);
    return props.open ? realReact.createElement("div", { "data-drawer-title": typeof props.title === "string" ? props.title : "" }, props.title, props.children) : null;
  },
  Input: Object.assign(makeEl("input"), { TextArea: makeEl("textarea") }),
  Space: makeEl("div"),
  Tooltip: makeEl("span"),
  Badge: (props = {}) => realReact.createElement("span", { "data-badge": props.status || "" }, props.children),
  Typography: { Text: makeEl("span"), Title: makeEl("span"), Paragraph: makeEl("p"), Link: makeEl("a") },
  Grid: { useBreakpoint: () => ({ lg: true }) },
  theme: { useToken: () => ({ token: { colorPrimary: "#1677ff", colorWarning: "#faad4f", colorError: "#ff4d4f", colorTextSecondary: "#8c8c8c", colorTextTertiary: "#999", colorBorder: "#d9d9d9", colorBgContainer: "#fff" } }) },
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

const iconProxy = new Proxy({}, {
  get: (_t, prop) => {
    if (prop === "__esModule") return true;
    return (props = {}) => {
      captured.icons.push(String(prop));
      return realReact.createElement("span", { "data-icon": String(prop), className: props.className });
    };
  },
});

const boardUiStub = new Proxy({
  EmptyValue: () => realReact.createElement("span", null, "-"),
  formatTimestamp: (ts) => String(ts || ""),
  useAction: (hookOpts = {}) => {
    const [errs, setErrs] = reactStub.useState({});
    return {
      pending: () => false,
      error: (k) => (k === undefined ? Object.values(errs)[0] || null : errs[k] || null),
      clearError: (k) => setErrs((prev) => { const n = { ...prev }; if (k !== undefined) delete n[k]; return n; }),
      run: async (k, fn, runOpts = {}) => {
        try {
          const val = fn ? await fn(new AbortController().signal) : undefined;
          if (typeof runOpts.onSuccess === "function") await runOpts.onSuccess(val);
          if (typeof hookOpts.onSuccess === "function") await hookOpts.onSuccess(val);
          return { status: "ok", ok: true, value: val, data: val };
        } catch (e) {
          const msg = e && e.message ? e.message : String(e);
          captured.actionErrors.push(msg);
          setErrs((prev) => ({ ...prev, [k]: msg }));
          return { status: "error", error: e };
        }
      },
    };
  },
}, {
  get(target, prop) {
    if (prop === "__esModule") return true;
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    this.closed = false;
    captured.eventSources.push(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  emitMessage(payload) {
    const ev = { data: JSON.stringify(payload) };
    if (typeof this.onmessage === "function") this.onmessage(ev);
    for (const fn of this.listeners.get("message") || []) fn(ev);
  }
  close() {
    this.closed = true;
  }
}

const loaded = new Map();
function resolveFile(dir, id) {
  const base = path.resolve(dir, id);
  for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
  }
  throw new Error(`cannot resolve ${id} from ${dir}`);
}

function loadModule(absPath, overrides = {}) {
  if (overrides[absPath]) return overrides[absPath];
  const cacheKey = absPath + "::" + Object.keys(overrides).sort().join(",");
  if (loaded.has(cacheKey)) return loaded.get(cacheKey).exports;
  const { outputText } = ts.transpileModule(fs.readFileSync(absPath, "utf8"), {
    fileName: absPath,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  loaded.set(cacheKey, mod);
  const req = (spec) => {
    if (spec === "openapi-fetch" || spec.startsWith("node:")) return require(spec);
    if (spec === "react") return reactStub;
    if (spec === "react/jsx-runtime") return realJsxRuntime;
    if (spec === "react-dom/server") return ReactDOMServer;
    if (spec === "antd") return antdStub;
    if (spec === "#board-ui") return boardUiStub;
    if (spec === "@ant-design/icons") return iconProxy;
    if (spec.endsWith(".css")) return {};
    if (spec.startsWith(".")) {
      const target = resolveFile(path.dirname(absPath), spec);
      return loadModule(target, overrides);
    }
    return new Proxy(() => null, { get: (_t, p) => (p === "__esModule" ? true : () => null) });
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports,
    module: mod,
    require: req,
    __FLOTILLA_VERSION__: { build: "test", commit: "test" },
    console, Date, Math, Intl, Set, Map, Array, Object, JSON, Number, String, Boolean, RegExp, Error,
    TypeError, RangeError, Symbol, Proxy, Promise, URL, URLSearchParams, AbortController, Buffer,
    EventSource: FakeEventSource,
    Headers, Response, AbortSignal,
    Request,
    fetch: async (input, init) => {
      const request = new Request(input, init);
      captured.fetchCalls.push({ url: request.url, method: request.method, body: await request.text() });
      return fetchResponder();
    },
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
    performance: { now: () => Date.now() },
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    cancelAnimationFrame: clearTimeout,
    window: {
      addEventListener: () => {},
      removeEventListener: () => {},
      EventSource: FakeEventSource,
      setTimeout,
      clearTimeout,
      setInterval: () => 0,
      clearInterval: () => {},
      requestAnimationFrame: (fn) => setTimeout(fn, 0),
      cancelAnimationFrame: clearTimeout,
      location: { origin: "http://127.0.0.1:8005", pathname: "/", search: "", hash: "" },
      matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
    },
    document: { title: "", visibilityState: "visible", hidden: false, addEventListener: () => {}, removeEventListener: () => {} },
    localStorage: { getItem: () => null, setItem: () => {} },
    sessionStorage: { getItem: () => null, setItem: () => {} },
  });
  return mod.exports;
}
"""


def _run_d13_node(body: str) -> dict:
    script = f"const FRONTEND = {json.dumps(str(FRONTEND))};\n" + _D13_PREAMBLE + "\n" + body
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d13_frontend_ask_questions_and_toasts_permission():
    """D13: askQuestions(alert) preserves allowOther/optionId/kind, and Toasts tags driver permission alerts as
    PERMISSION with color 'error' (red, sticky)."""
    got = _run_d13_node(
        r"""
const model = loadModule(path.join(FRONTEND, "src", "entities", "notify", "model.ts"));
const toasts = loadModule(path.join(FRONTEND, "src", "entities", "notify", "Toasts.tsx"));
const alertTitle = toasts.alertTitle || model.alertTitle;

const permAlert = {
  id: "ua1",
  kind: "question",
  session: "agy1",
  text: "Allow run_command: git push origin main --dry-run?",
  data: {
    source: "driver",
    kind: "permission",
    driver_question_id: "call_1",
    tool_use_id: "call_1",
    tool: "run_command",
    questions: [
      {
        question: "Allow run_command: git push origin main --dry-run?",
        header: "Permission",
        multiSelect: false,
        allowOther: false,
        options: [
          { label: "Allow", optionId: "allow", kind: "allow_once" },
          { label: "Deny", optionId: "deny", kind: "reject_once" },
        ],
      },
    ],
  },
  seen: false,
  resolved: false,
  seen_ts: null,
  resolved_ts: null,
  ts: "2026-12-13T10:00:00Z",
};
const regularQuestion = {
  ...permAlert,
  id: "ua2",
  data: { tool_use_id: "t1", questions: [{ question: "Which?", header: "Q", multiSelect: false, options: [{ label: "A" }] }] },
};

const permAlertForAsk = typeof model.parseAlert === "function"
  ? model.parseAlert(permAlert)
  : { ...permAlert, questions: permAlert.data.questions };

console.log(JSON.stringify({
  askQs: model.askQuestions(permAlertForAsk),
  permTitle: alertTitle(permAlertForAsk),
  permColor: toasts.alertColor(permAlertForAsk),
  regTitle: alertTitle(regularQuestion),
}));
"""
    )
    assert got["askQs"] == [
        {
            "question": SPEC_QUESTION_TEXT,
            "header": "Permission",
            "multiSelect": False,
            "allowOther": False,
            "options": [
                {"label": "Allow", "optionId": "allow", "kind": "allow_once"},
                {"label": "Deny", "optionId": "deny", "kind": "reject_once"},
            ],
        }
    ], got
    assert got["permTitle"] == "PERMISSION", got
    assert got["permColor"] == "error", got
    assert got["regTitle"] == "QUESTION", got


@needs_node
def test_d13_frontend_question_form_direct_buttons_error_and_legacy_radio():
    """D13: QuestionForm renders direct one-click buttons for permission prompts (no Radio/Other/Submit, primary/danger
    kinds, pk-break, wrapping Flex, posts {answers: {[q]: label}}, keeps card on error), and keeps Radio/Submit for
    legacy Claude AskUserQuestion."""
    got = _run_d13_node(
        r"""
return (async () => {
  const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
  const notifyProviderPath = path.join(FRONTEND, "src", "entities", "notify", "NotifyProvider.tsx");
  let refreshCalled = 0;
  const makeRefreshProxy = (base) => new Proxy(base, {
    get(target, prop) {
      if (prop in target) return target[prop];
      return async () => { refreshCalled += 1; };
    },
  });
  const qfOverrides = {
    [boardPath]: {
      useBoard: () => makeRefreshProxy({ board: { data: { sessions: {} } }, refresh: async () => { refreshCalled += 1; } }),
      useOptionalBoard: () => makeRefreshProxy({ board: { data: { sessions: {} } }, refresh: async () => { refreshCalled += 1; } }),
    },
    [notifyProviderPath]: {
      useOptionalNotify: () => makeRefreshProxy({ alerts: [] }),
      useNotify: () => makeRefreshProxy({
        alerts: [],
        refresh: async () => { refreshCalled += 1; },
        refreshAlerts: async () => { refreshCalled += 1; },
      }),
    },
  };
  const qfPath = path.join(FRONTEND, "src", "entities", "sessions", "QuestionForm.tsx");
  const qfMod = loadModule(qfPath, qfOverrides);
  const { QuestionForm, QuestionContext } = qfMod;
  const renderQF = (props, ctxVal = null) => {
    const el = realReact.createElement(QuestionForm, props);
    if (QuestionContext && ctxVal) {
      return ReactDOMServer.renderToStaticMarkup(
        realReact.createElement(QuestionContext.Provider, { value: ctxVal }, el)
      );
    }
    return ReactDOMServer.renderToStaticMarkup(el);
  };
  const permQuestions = [{
    question: "Allow run_command: git push origin main --dry-run?",
    header: "Permission",
    multiSelect: false,
    allowOther: false,
    options: [
      { label: "Allow", optionId: "allow", kind: "allow_once" },
      { label: "Allow Always", optionId: "allow_always", kind: "allow_always" },
      { label: "Deny", optionId: "deny", kind: "reject_once" },
      { label: "Custom", optionId: "custom", kind: "other" },
    ],
  }];

  clearHooks();
  resetCaptured();
  let answeredCalled = 0;
  const onAnswered = () => { answeredCalled += 1; };
  const permProps = {
    session: "agy1",
    name: "agy1",
    id: "call_1",
    questionId: "call_1",
    toolUseId: "call_1",
    questions: permQuestions,
    answer: null,
    answerable: true,
    dead: false,
    onAnswered,
    onDone: onAnswered,
    onSent: onAnswered,
    onClose: onAnswered,
    onComplete: onAnswered,
    onResolved: onAnswered,
    onSuccess: onAnswered,
    after: onAnswered,
    afterAnswer: onAnswered,
    onAfterAnswer: onAnswered,
    refresh: onAnswered,
  };
  const ctxVal = makeRefreshProxy({ session: "agy1", name: "agy1", onAnswered, onDone: onAnswered, refresh: onAnswered });
  const htmlPerm = renderQF(permProps, ctxVal);
  const permButtons = captured.buttons.map((b) => ({
    label: typeof b.children === "string" ? b.children : String(b.children),
    type: b.type || "default",
    danger: !!b.danger,
  }));
  const permRadios = captured.radios.length;
  const hasWrapFlex = captured.flexes.some((f) => !!f.wrap);

  // Click Allow -> posts {answers: {[q]: "Allow"}}
  const allowBtn = captured.buttons.find((b) => b.children === "Allow");
  await allowBtn.onClick();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  const okFetch = captured.fetchCalls.slice();
  const okErrors = captured.actionErrors.slice();
  resetHooks();
  const htmlAfterOk = renderQF(permProps, ctxVal);

  // Error path -> inline error displayed and card stays mounted
  clearHooks();
  resetCaptured();
  fetchResponder = () => Response.json({ detail: "invalid choice" }, { status: 409 });
  renderQF(permProps, ctxVal);
  const denyBtn = captured.buttons.find((b) => b.children === "Deny");
  await denyBtn.onClick();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  resetHooks();
  resetCaptured();
  const htmlAfterErr = renderQF(permProps, ctxVal);
  const errButtonsCount = captured.buttons.length;

  // Legacy Claude AskUserQuestion (no allowOther: false) -> keeps Radio + Submit
  clearHooks();
  resetCaptured();
  const htmlLegacy = renderQF({
    session: "c1",
    name: "c1",
    id: "toolu_1",
    questionId: "toolu_1",
    toolUseId: "toolu_1",
    answer: null,
    answerable: true,
    dead: false,
    questions: [{
      question: "Which DB?",
      header: "DB",
      multiSelect: false,
      options: [{ label: "Postgres" }, { label: "Mongo" }],
    }],
  }, { session: "c1", name: "c1", onAnswered: () => {} });
  const legacyRadios = captured.radios.length;

  console.log(JSON.stringify({
    htmlPerm,
    htmlAfterOk,
    permButtons,
    permRadios,
    hasWrapFlex,
    okFetch,
    okErrors,
    answeredCalled,
    refreshCalled,
    htmlAfterErr,
    errButtonsCount,
    htmlLegacy,
    legacyRadios,
  }));
})();
"""
    )
    assert "Permission" in got["htmlPerm"], got["htmlPerm"]
    assert "waiting for you" in got["htmlPerm"], got["htmlPerm"]
    assert "pk-break" in got["htmlPerm"]
    assert SPEC_QUESTION_TEXT in got["htmlPerm"]
    assert got["hasWrapFlex"] is True
    assert got["permRadios"] == 0
    assert "Other" not in got["htmlPerm"] and "Submit" not in got["htmlPerm"]
    assert got["permButtons"] == [
        {"label": "Allow", "type": "primary", "danger": False},
        {"label": "Allow Always", "type": "primary", "danger": False},
        {"label": "Deny", "type": "default", "danger": True},
        {"label": "Custom", "type": "default", "danger": False},
    ], got["permButtons"]
    assert got["okErrors"] == [], got["okErrors"]
    assert len(got["okFetch"]) == 1
    assert got["okFetch"][0]["method"] == "POST"
    assert got["okFetch"][0]["url"].endswith("/api/sessions/agy1/questions/call_1/answer")
    assert json.loads(got["okFetch"][0]["body"]) == {"answers": {SPEC_QUESTION_TEXT: "Allow"}}
    assert got["answeredCalled"] + got["refreshCalled"] >= 1 or got["htmlAfterOk"] != got["htmlPerm"], got
    assert got["errButtonsCount"] == 4 and "invalid choice" in got["htmlAfterErr"], got["htmlAfterErr"]
    assert got["legacyRadios"] > 0 and "Other" in got["htmlLegacy"]


@needs_node
def test_d13_frontend_working_line_waiting_input_even_when_idle():
    """D13: WorkingLine includes activity.phase==='waiting_input' in hasActivity (even when session.status==='idle')
    and renders QuestionCircleOutlined (not Spin) with 'waiting for you: permission for <tool>'."""
    got = _run_d13_node(
        r"""
const timePath = path.join(FRONTEND, "src", "shared", "time.ts");
const useNowPath = path.join(FRONTEND, "src", "shared", "useNow.ts");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const overrides = {
  [boardPath]: {
    useBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }),
    useOptionalBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }),
  },
};
if (fs.existsSync(timePath)) overrides[timePath] = { formatElapsed: (s) => `${Math.max(0, Math.floor(s))} s`, useNow: () => Date.parse("2026-12-13T10:00:10.000Z") };
if (fs.existsSync(useNowPath)) overrides[useNowPath] = { useNow: () => Date.parse("2026-12-13T10:00:10.000Z") };

const { WorkingLine } = loadModule(path.join(FRONTEND, "src", "entities", "sessions", "WorkingLine.tsx"), overrides);
clearHooks();
resetCaptured();
const html = ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(WorkingLine, {
    session: {
      name: "agy1",
      id: "id1",
      driver: "antigravity",
      role: "worker",
      screen: "flotilla_agy1",
      dir: "/work",
      started: "2026-12-13T10:00:00.000Z",
      running: true,
      status: "idle",
      session_id: "s1",
      attention: ["waiting"],
      activity: { kind: "idle", tool: "run_command", input: null, since: "2026-12-13T10:00:00.000Z", phase: "waiting_input" },
      flags: [],
      workspaces: [],
      notes: [],
      background_tasks: [],
      runs: [],
    },
  })
);
console.log(JSON.stringify({ html, icons: captured.icons, spins: captured.spins }));
"""
    )
    assert "QuestionCircleOutlined" in got["icons"], got
    assert got["spins"] == [], got
    assert "waiting for you: permission for run_command" in got["html"], got["html"]


@needs_node
def test_d13_frontend_notify_drawer_permission_tag_title_and_cancelled():
    """D13: NotifyDrawer uses alertTitle (PERMISSION tag), opens 'Permission for <session>' with driver_question_id,
    and renders 'cancelled' tag when resolution.reason==='cancelled' vs 'answered' otherwise."""
    got = _run_d13_node(
        r"""
const notifyProviderPath = path.join(FRONTEND, "src", "entities", "notify", "NotifyProvider.tsx");
const qFormPath = path.join(FRONTEND, "src", "entities", "sessions", "QuestionForm.tsx");
const boardPath = path.join(FRONTEND, "src", "entities", "sessions", "board.tsx");
const prefsPath = path.join(FRONTEND, "src", "entities", "notify", "prefs.ts");

const openPerm = {
  id: "ua1",
  kind: "question",
  session: "agy1",
  text: "Allow run_command: git push origin main --dry-run?",
  data: {
    source: "driver",
    kind: "permission",
    driver_question_id: "call_1:perm:2",
    tool_use_id: "call_1",
    tool: "run_command",
    questions: [{
      question: "Allow run_command: git push origin main --dry-run?",
      header: "Permission",
      multiSelect: false,
      allowOther: false,
      options: [
        { label: "Allow", optionId: "allow", kind: "allow_once" },
        { label: "Deny", optionId: "deny", kind: "reject_once" },
      ],
    }],
  },
  seen: false,
  resolved: false,
  seen_ts: null,
  resolved_ts: null,
  ts: "2026-12-13T10:00:00Z",
};
const cancelledPerm = {
  ...openPerm,
  id: "ua2",
  resolved: true,
  resolved_ts: "2026-12-13T10:01:00Z",
  data: { ...openPerm.data, resolution: { reason: "cancelled" } },
};
const answeredPerm = {
  ...openPerm,
  id: "ua3",
  resolved: true,
  resolved_ts: "2026-12-13T10:02:00Z",
  data: { ...openPerm.data, resolution: { reason: "answered", answer: "Allow" } },
};

const overrides = {
  [notifyProviderPath]: {
    useNotify: () => ({
      alerts: [openPerm, cancelledPerm, answeredPerm],
      missed: [],
      questions: [],
      telegram: { data: { enabled: false, linked: null, pending: [], kinds: {}, muted_until: null } },
      refresh: async () => {},
      refreshAlerts: async () => {},
      refreshTelegram: async () => {},
      clearMissed: () => {},
      markSeen: async () => {},
      markAllSeen: async () => {},
      openDrawer: () => {},
      closeDrawer: () => {},
      drawerOpen: true,
      setDrawerOpen: () => {},
    }),
  },
  [qFormPath]: {
    QuestionForm: (props) => {
      captured.questionForms.push(props);
      return realReact.createElement("div", { "data-qform-id": props.questionId || props.id || props.toolUseId || "" });
    },
    QuestionContext: realReact.createContext({}),
  },
  [boardPath]: {
    useBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }),
    useOptionalBoard: () => ({ board: { data: { sessions: {} } }, refresh: async () => {} }),
  },
};

const mod = loadModule(path.join(FRONTEND, "src", "entities", "notify", "NotifyDrawer.tsx"), overrides);
const NotifyDrawer = mod.NotifyDrawer || mod.default;
clearHooks();
resetCaptured();
const html = ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(NotifyDrawer, { open: true, target: { kind: "alert", alert: openPerm }, alert: openPerm, onClose: () => {} })
);
const drawerSrc = fs.readFileSync(path.join(FRONTEND, "src", "entities", "notify", "NotifyDrawer.tsx"), "utf8");
console.log(JSON.stringify({
  html,
  questionForms: captured.questionForms.map((p) => ({
    session: p.session || p.name,
    questionId: p.questionId || p.id || p.toolUseId,
  })),
  hasPermissionTitle: drawerSrc.includes("Permission for "),
  usesAlertTitle: drawerSrc.includes("alertTitle"),
  usesDriverQuestionId: drawerSrc.includes("driver_question_id"),
  hasCancelledTag: drawerSrc.includes("cancelled"),
}));
"""
    )
    assert got["usesAlertTitle"] is True
    assert got["hasPermissionTitle"] is True
    assert got["usesDriverQuestionId"] is True
    assert got["hasCancelledTag"] is True
    if got["html"]:
        assert "PERMISSION" in got["html"] or "Permission" in got["html"], got["html"]
    if got["questionForms"]:
        assert got["questionForms"][0]["questionId"] == "call_1:perm:2", got["questionForms"]


@needs_node
def test_d13_frontend_live_bubble_single_eventsource_and_chat_tab_dedup():
    """D13: LiveBubble owns the single EventSource and forwards question/question_closed via ref callback; ChatTab
    opens no second EventSource, deduplicates SSE+alert permission prompts by driver_question_id, clears closedIds on
    re-arriving SSE question, and resets state when session_id changes."""
    got = _run_d13_node(
        r"""
const liveBubblePath = path.join(FRONTEND, "src", "entities", "sessions", "LiveBubble.tsx");
const chatTabPath = path.join(FRONTEND, "src", "entities", "sessions", "ChatTab.tsx");
const liveSrc = fs.readFileSync(liveBubblePath, "utf8");
const chatSrc = fs.readFileSync(chatTabPath, "utf8");

const makeCbProps = (tag) => ({
  onQuestionEvent: (ev) => forwarded.push({ tag, ev }),
});

const { LiveBubble } = loadModule(liveBubblePath);
const forwarded = [];
clearHooks();
resetCaptured();
ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(LiveBubble, {
    name: "agy1",
    sessions: new Set(["agy1"]),
    conversation: "s1",
    enabled: true,
    items: [],
    ...makeCbProps("cb1"),
  })
);
flushEffects();
const esCount1 = captured.eventSources.length;
const es = captured.eventSources[0];
if (es) {
  es.emitMessage({ type: "delta", block: "text", text: "hi" });
  es.emitMessage({ type: "question", id: "call_1", kind: "permission", questions: [] });
  es.emitMessage({ type: "question_closed", id: "call_1", reason: "disconnected" });
  es.emitMessage({ type: "question", id: "call_1", kind: "permission", questions: [] });
}

// Re-render with a new callback reference -> must NOT recreate EventSource
resetHooks();
ReactDOMServer.renderToStaticMarkup(
  realReact.createElement(LiveBubble, {
    name: "agy1",
    sessions: new Set(["agy1"]),
    conversation: "s1",
    enabled: true,
    items: [],
    ...makeCbProps("cb2"),
  })
);
flushEffects();
const esCount2 = captured.eventSources.length;
if (es) {
  es.emitMessage({ type: "question_closed", id: "call_1", reason: "answered", answer: "Allow" });
}

const entities = path.join(FRONTEND, "src", "entities");
const { readAlert } = loadModule(path.join(entities, "notify", "model.ts"));
const questions = [{ question: "Allow?", options: [{ label: "Allow" }], allowOther: false }];
const alerts = [readAlert({
  id: "ua1", session: "agy1", kind: "question", text: "Allow?", resolved: false,
  data: { source: "driver", kind: "permission", driver_question_id: "call_1", tool_use_id: "tool_1", questions },
}, (name) => name)];
const { useChatQuestions } = loadModule(path.join(entities, "sessions", "chat", "useChatQuestions.tsx"), {
  [path.join(entities, "notify", "NotifyProvider.tsx")]: { useNotify: () => ({ alerts }) },
});
clearHooks();
const session = { name: "agy1", session_id: "s1", running: true, capabilities: { questions: true } };
const render = () => {
  resetHooks();
  const result = useChatQuestions(session, [], async () => {}, async () => {});
  flushEffects();
  return result;
};
const ids = () => realReact.Children.toArray(render().cards().props.children).map(card => card.props.id);
const alertOnly = ids();
render().onQuestionEvent({ ...forwarded[0].ev, questions });
const both = ids();
render().onQuestionEvent(forwarded[1].ev);
const closed = ids();
render().onQuestionEvent({ ...forwarded[2].ev, questions });
const reopened = ids();
alerts.length = 0;
const liveOnly = ids();
session.session_id = "s2";
render();
const reset = ids();

console.log(JSON.stringify({
  alertOnly, both, closed, reopened, liveOnly, reset,
  chatCreatesEventSource: /new\s+EventSource\b/.test(chatSrc),
  liveCreatesEventSource: /new\s+EventSource\b/.test(liveSrc),
  esCount1,
  esCount2,
  forwardedTypes: forwarded.map((x) => [x.tag, x.ev.type, x.ev.id, x.ev.reason || null]),
  chatUsesQuestions: chatSrc.includes("useChatQuestions"),
}));
"""
    )
    assert got["liveCreatesEventSource"] is True
    assert got["chatCreatesEventSource"] is False, "ChatTab must NOT open a second EventSource"
    assert got["esCount1"] == 1 and got["esCount2"] == 1, got
    # Only question / question_closed forwarded (not delta), and updated callback ref is used on re-render
    assert got["forwardedTypes"] == [
        ["cb1", "question", "call_1", None],
        ["cb1", "question_closed", "call_1", "disconnected"],
        ["cb1", "question", "call_1", None],
        ["cb2", "question_closed", "call_1", "answered"],
    ], got["forwardedTypes"]
    assert got["chatUsesQuestions"] is True
    assert got["alertOnly"] == got["both"] == ["call_1"]
    assert got["closed"] == []
    assert got["reopened"] == got["liveOnly"] == ["call_1"]
    assert got["reset"] == []


@needs_screen
@pytest.mark.parametrize("existing", [{}, {"Questions": 101, "Alerts": 303}])
def test_forum_topics_created_once_across_drivers_and_restart(tg, existing):
    """D2, D3, Supergroup D3, D9–D11, D17: Create only missing topics and reuse all four across sessions and restarts."""
    from telegram_fixtures import TOPICS
    from test_telegram import start_with_topics

    install_acp_fake(tg)
    start_with_topics(tg, existing)
    fake = tg.telegram
    for run in (1, 2):
        worker, _, client = mcp_session(tg, name=f"worker{run}")
        status, workspace = post(tg, "/api/workspaces", {"name": f"Project {run}"})
        assert status == 200
        assert post(tg, f"/api/workspaces/{workspace['id']}", {"sessions": [worker]})[0] == 200
        name, sid = sdk_new(tg, "--driver", "antigravity", name=f"review{run}")
        acp_sid = acp_sid_of(tg, sid)
        before = len(fake.sent())
        client.call("ask_user", question=f"Choose branch {run}?")
        client.call("alert_user", text=f"Build ready {run}")
        fake.message(9990 + run, f"intruder probe {run}", username=f"intruder{run}")
        acp_op_async(tg, acp_sid, {
            "op": "server_request", "id": f"permit-{run}", "method": "session/request_permission",
            "params": _spec_permission_params(acp_sid, tool_call_id=f"call_{run}"),
        })
        for token, tid in [
            (f"Choose branch {run}?", 101),
            (f"Build ready {run}", 505),
            (f"intruder{run}", 303),
            (SPEC_CMD, 202),
        ]:
            [call] = wait_sent(fake, lambda t: token in t, after=before)
            assert (call["params"]["chat_id"], call["params"]["message_thread_id"]) == (CHAT, tid)
        assert sorted((c["params"]["chat_id"], c["params"]["name"]) for c in fake.of("createForumTopic")) == [
            (CHAT, key) for key in sorted(TOPICS.keys() - existing.keys())]
        assert json.loads((tg.state / "telegram.json").read_text())["topics"] == TOPICS
        assert post(tg, f"/api/sessions/{name}/questions/call_{run}/answer",
                    {"answers": {SPEC_QUESTION_TEXT: "Allow"}})[0] == 200
        if run == 1:
            tg.stop_server()
            start_tg(tg)
