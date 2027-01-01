"""Tests for specs/approval-redirect-and-guardrails-fixes.md (D1-D14).

Covers:
- D1-D7: Opt-in approval redirect to managing manager (`redirect_approvals_to_manager`),
  per-session overrides, routing eligible driver permissions across Claude/Codex/Antigravity/
  OpenCode shapes (and Guardrails ask prompts), non-eligible exclusions, manager answer with
  zero stray worker peer turns, manager refuse escalation, automatic unavailability escalation
  and transient guards, worker cancellation, direct user override & lock/Socket-A-vs-B race
  safety, API views, SSE /live enrichment, rename/forget survival, and Telegram card sync.
- D8: Frontend models (`permissionOutcomeLabel`, `setApprovalRedirectSettings`,
  `fetchDriverApprovals`, `activeOverridePills`), SSR provenance across SettingsPage,
  SessionSettingsDialog, QuestionForm, QuestionsTab, NotifyDrawer, and Bell, plus docs/mock/prompt.
- D9-D12: Four production Guardrails fixes (Codex subagent/idle approval storm, symlink unlink,
  unexpanded shell variables, and scratch /tmp or mktemp git push exemption preserving force-push
  and real-repo protection).
- D13-D14: Hypothesis property tests using the repo's conftest Hypothesis profile.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from _policy_fixtures import (
    CODEX_CHILD_COMMAND,
    CODEX_FULL_STARTUP_PERMISSIONS,
    M1,
    M2,
    W1,
    W2,
    _codex_approval,
    _conv_id,
    _session_event,
    needs_node,
    peer_message,
    run_ssr_node,
)
from codex_fake import (
    codex_id,
    codex_op,
)
from conftest import REPO
from ctl_fixtures import events_of, post
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events
from sdk_fixtures import FakeServe
from telegram_fixtures import CHAT, TOKEN, TOPICS, FakeTelegram, buttons
from test_agy_permission_prompts import _wait_async
from test_auto_reload import _make_server, _ts
from test_codex_steer_visibility import CodexDriverEnv
from test_graph_edit import write_graph
from test_starred import make_starred_app

from flotilla.coordination import alerts, approvals, questions, tool_ops
from flotilla import control
from flotilla.safety import guardrails
from flotilla.coordination import say as say_mod
from flotilla.drivers.codex import CodexDelegateClient, CodexDriver
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, EventLog, empty_board, fold
from flotilla.sdk import RunnerLink
from flotilla.safety.telegram import Telegram
from flotilla.lifecycle.transcripts import SessionTranscripts

_run_ssr_node = partial(run_ssr_node, "approval")


def _perm_question(
    qid: str = "perm-1",
    *,
    tool: str | None = "Bash",
    tool_use_id: str | None = None,
    question: str = "Allow Bash: rm -rf /tmp/demo?",
    options: list[dict] | None = None,
    kind: str = "permission",
    ts: str = "2026-12-25T10:00:10.000Z",
) -> dict:
    return {
        "type": "question",
        "id": qid,
        "kind": kind,
        "tool": tool,
        "tool_use_id": tool_use_id if tool_use_id is not None else qid,
        "ts": ts,
        "questions": [
            {
                "question": question,
                "header": "Permission",
                "multiSelect": False,
                "allowOther": False,
                "options": (
                    options
                    if options is not None
                    else [
                        {"label": "Allow", "description": "Allow once", "kind": "allow_once"},
                        {"label": "Deny", "description": "Deny once", "kind": "reject_once"},
                    ]
                ),
            }
        ],
    }


class ControllableMockRunner:
    """In-process Unix-socket mock runner for deterministic RunnerLink & runner_call tests."""

    def __init__(
        self,
        path: Path,
        *,
        initial_questions: list[dict] | None = None,
        on_answer=None,
    ):
        self.path = path
        self.initial_questions: list[dict] = list(initial_questions or [])
        self.on_answer = on_answer
        self.ops: list[dict] = []
        self.sub_writers: list[asyncio.StreamWriter] = []
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.unlink(missing_ok=True)
        self.server = await asyncio.start_unix_server(self._handle, path=str(self.path))

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line)
                op = req.get("op")
                if op == "subscribe":
                    reply = {
                        "type": "reply",
                        "op": "subscribe",
                        "ok": True,
                        "busy": False,
                        "phase": "idle",
                        "questions": list(self.initial_questions),
                        "rate_limits": [],
                        "background_tasks": [],
                        "last_error": None,
                    }
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
                    self.sub_writers.append(writer)
                    # Hold subscription open until peer closes
                    await reader.read()
                    break
                self.ops.append(req)
                if op == "answer" and self.on_answer is not None:
                    await self.on_answer(req, self)
                reply = {"type": "reply", "op": op, "ok": True, "context": None}
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        except (ConnectionError, ValueError, asyncio.CancelledError):
            pass
        finally:
            if writer in self.sub_writers:
                self.sub_writers.remove(writer)
            writer.close()

    async def push(self, event: dict) -> None:
        raw = (json.dumps(event) + "\n").encode()
        for w in list(self.sub_writers):
            w.write(raw)
            await w.drain()

    async def drop_subscribers(self) -> None:
        for w in list(self.sub_writers):
            w.close()
        self.sub_writers.clear()

    def ops_of(self, op: str) -> list[dict]:
        return [r for r in self.ops if r.get("op") == op]

    def close(self) -> None:
        for w in list(self.sub_writers):
            w.close()
        self.sub_writers.clear()
        if self.server is not None:
            self.server.close()
        self.path.unlink(missing_ok=True)


async def _wait_until(predicate, timeout: float = 5.0, step: float = 0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        val = predicate()
        if val:
            return val
        await asyncio.sleep(step)
    return predicate()


@asynccontextmanager
async def _connected_pair(tmp_path, prefix, on_worker_answer=None):
    """Provide live manager and worker runners and close their sockets after the test."""
    caps = {"peer_input": True, "questions": True}
    evs = [
        *_session_event("mgr", M1, role="manager", capabilities=caps.copy(), sec=1),
        *_session_event("w1", W1, capabilities=caps.copy(), sec=3),
        {"type": "setting", "key": "redirect_approvals_to_manager", "value": True, "ts": _ts(10)},
    ]
    server, home = _make_server(tmp_path, evs, prefix=prefix)
    write_graph(home, [["mgr", "w1"]])
    server.log.board["sessions"]["mgr"]["capabilities"] = {"peer_input": True, "questions": True}
    server.log.board["sessions"]["w1"]["capabilities"] = {"peer_input": True, "questions": True}

    async def _noop_poll():
        return None

    server.poll = _noop_poll

    mgr_conv = _conv_id("mgr", M1)
    w1_conv = _conv_id("w1", W1)
    mgr_runner = ControllableMockRunner(server.config.state / "run" / f"{mgr_conv}.sock")
    w1_runner = ControllableMockRunner(server.config.state / "run" / f"{w1_conv}.sock", on_answer=on_worker_answer)
    await mgr_runner.start()
    await w1_runner.start()

    mgr_link = RunnerLink(server, mgr_conv)
    w1_link = RunnerLink(server, w1_conv)
    server.runners[mgr_conv] = mgr_link
    server.runners[w1_conv] = w1_link
    assert await _wait_until(lambda: mgr_link.connected and w1_link.connected, timeout=5.0)
    try:
        yield server, mgr_runner, w1_runner, w1_link
    finally:
        await _teardown_pair(server, home, [mgr_runner, w1_runner], [mgr_link, w1_link])


async def _route(server, runner, question):
    """Wait for the first routed approval and return its peer message ID."""
    await runner.push(question)
    assert await _wait_until(lambda: "da1" in server.log.board.get("driver_approvals", {}))
    return server.log.board["driver_approvals"]["da1"]["routed_message_id"]


async def _manager_reply(server, msg_id, text, tool="answer"):
    """Respond to a worker's permission through the manager's tool."""
    return await tool_ops.answer_tool(server, "mgr", {"tool": tool, "args": {"id": msg_id, "text": text}})


def _events(server, kind):
    """Select logged events in insertion order."""
    return [e for e in server.log.events if e.get("type") == kind]


def _question_alerts(server):
    """Collect all question alerts, including resolved ones."""
    return [a for a in server.log.board["user_alerts"].values() if a.get("kind") == "question"]


def _assert_closed(server, msg_id, by):
    """Check that the expected actor closed the routed message."""
    closed = _events(server, "message_closed")
    assert any(e["id"] == msg_id and e["by"] == by for e in closed), closed


async def _teardown_pair(server, home: Path, runners: list[ControllableMockRunner], links: list[RunnerLink]) -> None:
    for task in list(server.tasks):
        task.cancel()
    if server.tasks:
        await asyncio.gather(*list(server.tasks), return_exceptions=True)
    for link in links:
        link.stop()
    if links:
        await asyncio.gather(*(link.task for link in links), return_exceptions=True)
    for r in runners:
        r.close()
    shutil.rmtree(home, ignore_errors=True)


def test_d1_effective_redirect_and_event_schema_defaults():
    """D1: DEFAULT_SETTINGS, empty_board, NAME_FIELDS, and approvals.effective_redirect match the spec."""
    assert DEFAULT_SETTINGS["redirect_approvals_to_manager"] is False
    assert empty_board()["settings"]["redirect_approvals_to_manager"] is False
    assert empty_board()["driver_approvals"] == {}
    for ev_type in (
        "session_approval_redirect_settings",
        "driver_approval_routed",
        "driver_approval_escalated",
        "driver_approval_resolved",
    ):
        assert NAME_FIELDS.get(ev_type) == (), (ev_type, NAME_FIELDS.get(ev_type))

    board_default = {"settings": {}}
    board_off = {"settings": {"redirect_approvals_to_manager": False}}
    board_on = {"settings": {"redirect_approvals_to_manager": True}}

    assert approvals.effective_redirect(board_default, {"redirect_approvals_to_manager": None}) is False
    assert approvals.effective_redirect(board_off, {"redirect_approvals_to_manager": None}) is False
    assert approvals.effective_redirect(board_on, {"redirect_approvals_to_manager": None}) is True
    assert approvals.effective_redirect(board_off, {"redirect_approvals_to_manager": True}) is True
    assert approvals.effective_redirect(board_on, {"redirect_approvals_to_manager": False}) is False
    assert approvals.effective_redirect(board_on, {}) is True


def test_d1_board_settings_api_validation_and_replay(inproc):
    """D1: GET/POST /api/settings and /api/board expose redirect_approvals_to_manager, reject non-bools with 422, and survive replay."""
    seed_events(inproc, _session_event("w1", W1, kind="sdk", sec=1))
    inproc.start_server()

    settings0 = inproc.get_json("/api/settings")
    assert settings0["redirect_approvals_to_manager"] is False

    board0 = inproc.get_json("/api/board")
    assert board0["redirect_approvals_to_manager"] is False
    assert board0["settings"]["redirect_approvals_to_manager"] is False
    assert board0["sessions"]["w1"]["redirect_approvals_to_manager"] is None

    status, body = post(inproc, "/api/settings", {"redirect_approvals_to_manager": True})
    assert status == 200 and body["redirect_approvals_to_manager"] is True, (status, body)
    setting_evs = [e for e in events_of(inproc, "setting") if e["key"] == "redirect_approvals_to_manager"]
    assert len(setting_evs) == 1 and setting_evs[0]["value"] is True, setting_evs

    # Non-boolean values rejected with 422 and do not log events
    before = len(events_of(inproc, "setting"))
    for bad in ("yes", 1, 0, None, []):
        st_code, _ = post(inproc, "/api/settings", {"redirect_approvals_to_manager": bad})
        assert st_code == 422, (bad, st_code)
    assert len(events_of(inproc, "setting")) == before

    # Replay across restart
    inproc.stop_server()
    inproc.start_server()
    assert inproc.get_json("/api/settings")["redirect_approvals_to_manager"] is True
    replayed_board = inproc.get_json("/api/board")
    assert replayed_board["redirect_approvals_to_manager"] is True
    assert replayed_board["settings"]["redirect_approvals_to_manager"] is True


def test_d1_session_approval_redirect_settings_api_errors_rename_and_replay(inproc):
    """D1: POST /api/sessions/{name}/approval-redirect-settings logs by stable ID, validates errors (404/409/422), and survives rename + EventLog replay."""
    seed_events(
        inproc,
        [
            *_session_event("w1", W1, kind="sdk", sec=1),
            *_session_event("scr", "id-scr", kind="screen", sec=3),
        ],
    )
    inproc.start_server()

    for name, expected, message in (
        ("no-such", 404, "unknown session no-such"),
        ("scr", 409, "scr: Approval redirect needs a runner session"),
    ):
        status, body = post(
            inproc, f"/api/sessions/{name}/approval-redirect-settings", {"redirect_approvals_to_manager": True}
        )
        assert status == expected, (status, body)
        assert message in json.dumps(body)

    # Invalid payloads -> 422
    for bad_payload in (
        {},
        {"redirect_approvals_to_manager": "yes"},
        {"redirect_approvals_to_manager": 1},
        {"redirect_approvals_to_manager": []},
    ):
        st_code, _ = post(inproc, "/api/sessions/w1/approval-redirect-settings", bad_payload)
        assert st_code == 422, (bad_payload, st_code)
    assert events_of(inproc, "session_approval_redirect_settings") == []

    # True, False, None, True round-trip
    for val in (True, False, None, True):
        st_code, body = post(
            inproc,
            "/api/sessions/w1/approval-redirect-settings",
            {"redirect_approvals_to_manager": val},
        )
        assert st_code == 200 and body == {"redirect_approvals_to_manager": val}, (val, st_code, body)
        assert inproc.get_json("/api/board")["sessions"]["w1"]["redirect_approvals_to_manager"] is val

    evs = events_of(inproc, "session_approval_redirect_settings")
    assert [(e["session"], e["redirect_approvals_to_manager"]) for e in evs] == [
        (W1, True),
        (W1, False),
        (W1, None),
        (W1, True),
    ]

    # Rename w1 -> w1-renamed and replay flotilla.db into a fresh EventLog
    st_code, body = post(inproc, "/api/sessions/w1/rename", {"name": "w1-renamed"})
    assert st_code == 200, (st_code, body)
    db_path = inproc.state / "flotilla.db"
    replayed_log = EventLog(db_path)
    assert replayed_log.board["sessions"]["w1-renamed"]["redirect_approvals_to_manager"] is True

    inproc.stop_server()
    inproc.start_server()
    assert inproc.get_json("/api/board")["sessions"]["w1-renamed"]["redirect_approvals_to_manager"] is True


def test_d2_routes_eligible_driver_permissions_across_drivers_and_dedupes_reconnect(tmp_path):
    """D2: eligible driver permission prompts across Claude (incl. Guardrail ask), Codex, Antigravity, and OpenCode route via peer ask with no user_alert and dedupe on reconnect."""

    async def scenario():
        async with _connected_pair(tmp_path, prefix="d2-route-") as (server, mgr_runner, w1_runner, w1_link):
            shapes = [
                (
                    "claude-guardrail",
                    _perm_question(
                        "q-claude",
                        tool="Bash",
                        tool_use_id="tu-claude",
                        question="Guardrail (destructive_command): Force push blocked\nAllow Bash: git push --force?",
                    ),
                ),
                (
                    "codex",
                    _perm_question(
                        "q-codex",
                        tool="commandExecution",
                        tool_use_id="tu-codex",
                        question="Allow commandExecution: cargo deploy?",
                    ),
                ),
                (
                    "antigravity",
                    _perm_question(
                        "q-agy",
                        tool="run_command",
                        tool_use_id="tu-agy",
                        question="Allow run_command: make release?",
                        options=[
                            {"label": "Allow once", "optionId": "allow_once", "kind": "allow_once"},
                            {"label": "Allow always", "optionId": "allow_always", "kind": "allow_always"},
                            {"label": "Deny", "optionId": "reject_once", "kind": "reject_once"},
                        ],
                    ),
                ),
                (
                    "opencode",
                    _perm_question(
                        "q-oc",
                        tool="edit",
                        tool_use_id="tu-oc",
                        question="Allow edit src/main.ts?",
                    ),
                ),
            ]

            for idx, (label, q_ev) in enumerate(shapes, start=1):
                before_peers = len(mgr_runner.ops_of("peer"))
                await w1_runner.push(q_ev)
                assert await _wait_until(lambda bp=before_peers: len(mgr_runner.ops_of("peer")) == bp + 1), label
                expected_da = f"da{idx}"
                assert await _wait_until(lambda da=expected_da: da in server.log.board.get("driver_approvals", {})), (
                    label
                )

                peer_op = mgr_runner.ops_of("peer")[-1]
                msg_evs = [e for e in server.log.events if e.get("type") == "message" and e.get("via") == "flotilla"]
                msg_ev = msg_evs[-1]
                assert msg_ev["from"] == "w1", label
                assert msg_ev["to"] == "mgr", label
                assert msg_ev["kind"] == "ask", label
                assert msg_ev["reply_required"] is True, label

                text = peer_op.get("text", "")
                q_text = q_ev["questions"][0]["question"]
                for token in (expected_da, "w1", f"Tool: {q_ev['tool']}", q_text, "answer", "refuse"):
                    assert token in text, (label, token, text)
                for opt_idx, opt in enumerate(q_ev["questions"][0]["options"], start=1):
                    assert f"{opt_idx}. {opt['label']}" in text, (label, opt, text)

                routed_evs = [
                    e for e in server.log.events if e.get("type") == "driver_approval_routed" and e["id"] == expected_da
                ]
                assert len(routed_evs) == 1, (label, routed_evs)
                ev = routed_evs[0]
                assert ev["session"] == W1
                assert ev["driver_question_id"] == q_ev["id"]
                assert ev["routed_to"] == M1
                assert ev["routed_to_name"] == "mgr"
                assert ev["routed_message_id"] == msg_ev["id"]
                assert ev["tool"] == q_ev["tool"]
                assert ev["tool_use_id"] == q_ev["tool_use_id"]
                assert ev["question"] == q_text
                assert ev["questions"] == q_ev["questions"]

                # Zero user_alert raised while routed
                assert _question_alerts(server) == [], label

            # Reconnect replay containing an already-open routed qid must NOT duplicate peer ask or record
            peers_before_reconn = len(mgr_runner.ops_of("peer"))
            routed_before_reconn = len(_events(server, "driver_approval_routed"))
            w1_runner.initial_questions = [shapes[0][1]]
            w1_link.stop()
            await asyncio.gather(w1_link.task, return_exceptions=True)
            w1_link2 = RunnerLink(server, _conv_id("w1", W1))
            server.runners[_conv_id("w1", W1)] = w1_link2
            assert await _wait_until(lambda: w1_link2.connected)
            await asyncio.sleep(0.15)
            assert len(mgr_runner.ops_of("peer")) == peers_before_reconn
            assert len(_events(server, "driver_approval_routed")) == routed_before_reconn
            assert _question_alerts(server) == []
            w1_link2.stop()
            await asyncio.gather(w1_link2.task, return_exceptions=True)

    asyncio.run(scenario())


def test_d2_non_eligible_cases_and_started_by_tiebreaker(tmp_path, monkeypatch):
    """D2: default-off, driver kind='question', AskUserQuestion, ask_user, manager/isolated/unmanaged/ambiguous/say-failure never route via approval redirect; started_by disambiguates 2+ managers."""

    async def run_one(
        *,
        events: list[dict],
        edges: list,
        board_redirect: bool = True,
        question_ev: dict | None = None,
        caller_name: str = "w1",
        caller_id: str = W1,
        fail_say: bool = False,
    ):
        evs = list(events)
        if board_redirect:
            evs.append({"type": "setting", "key": "redirect_approvals_to_manager", "value": True, "ts": _ts(40)})
        server, home = _make_server(tmp_path, evs, prefix="d2-excl-")
        write_graph(home, edges)
        for sname in server.log.board["sessions"]:
            server.log.board["sessions"][sname]["capabilities"] = {"peer_input": True, "questions": True}

        async def _noop_poll():
            return None

        server.poll = _noop_poll

        runners: list[ControllableMockRunner] = []
        links: list[RunnerLink] = []
        try:
            for sname, sdata in server.log.board["sessions"].items():
                if sdata.get("kind") == "sdk" and sdata.get("running"):
                    cid = sdata["session_id"]
                    r = ControllableMockRunner(server.config.state / "run" / f"{cid}.sock")
                    await r.start()
                    lk = RunnerLink(server, cid)
                    server.runners[cid] = lk
                    runners.append(r)
                    links.append(lk)
            assert await _wait_until(lambda: all(lk.connected for lk in links))

            if fail_say:

                async def _fail_say(*_a, **_kw):
                    return 2, "runner not reachable"

                monkeypatch.setattr(say_mod, "say", _fail_say)

            caller_conv = _conv_id(caller_name, caller_id)
            caller_runner = next(r for r in runners if r.path.stem == caller_conv)
            q = question_ev or _perm_question("q-excl", question="Allow Bash: ls?")
            await caller_runner.push(q)
            await asyncio.sleep(0.2)

            routed = _events(server, "driver_approval_routed")
            peer_msgs = [e for e in server.log.events if e.get("type") == "message" and e.get("via") == "flotilla"]
            q_alerts = _question_alerts(server)
            return routed, peer_msgs, q_alerts
        finally:
            monkeypatch.undo()
            await _teardown_pair(server, home, runners, links)

    base_pair = [
        *_session_event("mgr", M1, role="manager", sec=1),
        *_session_event("w1", W1, role="worker", sec=3),
    ]

    # 1. Default Off -> normal user_alert, no peer message
    routed, peers, q_alerts = asyncio.run(run_one(events=base_pair, edges=[["mgr", "w1"]], board_redirect=False))
    assert routed == [] and peers == []
    assert len(q_alerts) == 1
    assert q_alerts[0]["data"]["source"] == "driver" and q_alerts[0]["data"]["kind"] == "permission"

    # 2. Driver interactive question with kind == "question" -> normal user_alert, NOT routed
    q_input = _perm_question("q-input", kind="question", tool="requestUserInput", question="Which env?")
    routed, peers, q_alerts = asyncio.run(
        run_one(events=base_pair, edges=[["mgr", "w1"]], board_redirect=True, question_ev=q_input)
    )
    assert routed == [] and peers == []
    assert len(q_alerts) == 1 and q_alerts[0]["data"]["kind"] == "question"

    # 3. Claude AskUserQuestion (source is None, raised from transcript via check_alerts) -> normal user_alert, NOT routed
    server_ask, home_ask = _make_server(
        tmp_path,
        [
            *base_pair,
            {"type": "setting", "key": "redirect_approvals_to_manager", "value": True, "ts": _ts(40)},
        ],
        prefix="d2-claude-ask-",
    )
    try:
        write_graph(home_ask, [["mgr", "w1"]])
        w1_conv = _conv_id("w1", W1)
        prompt_questions = [{"question": "Pick layout?", "header": "Layout", "multiSelect": False, "options": [{"label": "A"}]}]
        server_ask.runners[w1_conv] = SimpleNamespace(
            connected=True, busy=True, phase="tool",
            questions={"tu-ask": {"type": "question", "id": "tu-ask", "questions": prompt_questions}},
        )
        tr_path = server_ask.config.claude_home / "projects" / "x" / f"{w1_conv}.jsonl"
        tr_path.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": _ts(45),
                    "message": {
                        "id": "msg-ask-1",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-ask",
                                "name": "AskUserQuestion",
                                "input": {
                                    "questions": prompt_questions,
                                },
                            }
                        ],
                    },
                }
            )
            + "\n"
        )
        st_tr = SessionTranscripts(server_ask.config.claude_home, w1_conv)
        st_tr.update(server_ask.config.harness)
        server_ask.transcripts[w1_conv] = st_tr
        alerts.check_alerts(server_ask)
        assert [e for e in server_ask.log.events if e.get("type") == "driver_approval_routed"] == []
        assert [e for e in server_ask.log.events if e.get("type") == "message" and e.get("via") == "flotilla"] == []
        ask_alerts = [a for a in server_ask.log.board["user_alerts"].values() if a.get("kind") == "question"]
        assert len(ask_alerts) == 1
        assert ask_alerts[0]["data"].get("source") is None
        assert ask_alerts[0]["data"]["tool_use_id"] == "tu-ask"
    finally:
        shutil.rmtree(home_ask, ignore_errors=True)

    # A manager, isolated worker, unmanaged worker, or ambiguous manager must not route.
    two_mgrs = [
        *_session_event("mgr1", M1, role="manager", sec=1),
        *_session_event("mgr2", M2, role="manager", sec=3),
        *_session_event("w1", W1, role="worker", sec=5),
    ]
    manager = _session_event("mgr", M1, role="manager", sec=1)
    for events, edges, caller, sid in [
        ([*manager, *_session_event("mgr2", M2, role="manager", sec=3)], [["mgr", "mgr2"]], "mgr2", M2),
        ([*manager, *_session_event("w1", W1, isolated=True, sec=3)], [["mgr", "w1"]], "w1", W1),
        (base_pair, [], "w1", W1),
        (base_pair, [["mgr", "w1", {"manages": False}]], "w1", W1),
        (two_mgrs, [["mgr1", "w1"], ["mgr2", "w1"]], "w1", W1),
    ]:
        routed, peers, q_alerts = asyncio.run(run_one(events=events, edges=edges, caller_name=caller, caller_id=sid))
        assert routed == [] and peers == [] and len(q_alerts) == 1

    # 8. Two managing managers WITH started_by tie-breaker -> routes to mgr2
    two_mgrs_tie = [
        *_session_event("mgr1", M1, role="manager", sec=1),
        *_session_event("mgr2", M2, role="manager", sec=3),
        *_session_event("w1", W1, role="worker", started_by={"session_id": M2, "name": "mgr2"}, sec=5),
    ]
    routed, peers, q_alerts = asyncio.run(run_one(events=two_mgrs_tie, edges=[["mgr1", "w1"], ["mgr2", "w1"]]))
    assert len(routed) == 1 and routed[0]["routed_to"] == M2
    assert len(peers) == 1 and peers[0]["to"] == "mgr2"
    assert q_alerts == []

    # 9. say.say() returns non-zero -> falls back immediately to normal user_alert
    routed, peers, q_alerts = asyncio.run(run_one(events=base_pair, edges=[["mgr", "w1"]], fail_say=True))
    assert routed == [] and peers == []
    assert len(q_alerts) == 1 and q_alerts[0]["data"]["source"] == "driver"

    # 10. ask_user (source == "flotilla") unaffected by redirect_approvals_to_manager=True when redirect_questions_to_manager=False
    server, home = _make_server(
        tmp_path,
        [
            *base_pair,
            {"type": "setting", "key": "redirect_approvals_to_manager", "value": True, "ts": _ts(40)},
            {"type": "setting", "key": "redirect_questions_to_manager", "value": False, "ts": _ts(41)},
        ],
        prefix="d2-askuser-",
    )
    try:
        write_graph(home, [["mgr", "w1"]])
        res = asyncio.run(questions.ask_or_route(server, "w1", "Proceed?", ["Yes", "No"], False))
        assert res == {"id": "q1"}
        assert server.log.board["questions"]["q1"].get("routed_to") is None
        alerts_list = [a for a in server.log.board["user_alerts"].values() if a["kind"] == "question"]
        assert len(alerts_list) == 1 and alerts_list[0]["data"]["source"] == "flotilla"
    finally:
        shutil.rmtree(home, ignore_errors=True)

    # 11. Manager-action approvals (session_start, peer_graph, session_control) always go to user, never routed
    server, home = _make_server(
        tmp_path,
        [
            *_session_event("lead", M1, role="manager", sec=1),
            *_session_event("submgr", M2, role="manager", sec=3),
            {"type": "setting", "key": "redirect_approvals_to_manager", "value": True, "ts": _ts(40)},
        ],
        prefix="d2-mgract-",
    )
    try:
        write_graph(home, [["lead", "submgr"]])
        assert approvals._APPROVALS.target(server, "submgr") is None
        for act_kind in ("session_start", "peer_graph", "session_control"):
            server.log.append(
                {
                    "type": "user_alert",
                    "id": f"ua-{act_kind}",
                    "kind": act_kind,
                    "session": M2,
                    "text": f"Approval for {act_kind}",
                    "data": {"request_id": f"req-{act_kind}", "status": "pending_approval"},
                    "ts": _ts(45),
                }
            )
        assert server.log.board.get("driver_approvals", {}) == {}
        assert _events(server, "driver_approval_routed") == []
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize(
    "choice,expected_label,expected_decision_kind",
    [
        ("Allow", "Allow", "allow_once"),
        ("Deny", "Deny", "reject_once"),
        ("allow", "Allow", "allow_once"),
        ("deny", "Deny", "reject_once"),
        ("1", "Allow", "allow_once"),
        ("2", "Deny", "reject_once"),
        ("Always allow", "Always allow", "allow_always"),
        ("allow_always", "Always allow", "allow_always"),
    ],
)
def test_d3_manager_answer_resolves_directly_with_zero_stray_worker_peer_turns(
    tmp_path, choice, expected_label, expected_decision_kind
):
    """D3: manager answer resolves driver permission directly, sends op='answer' to w1 with zero peer turns, logs driver_approval_resolved, closes message, and drops pending_redeliveries."""

    async def scenario():
        async with _connected_pair(tmp_path, prefix="d3-ans-") as (server, mgr_runner, w1_runner, w1_link):
            options = None
            if choice in {"Always allow", "allow_always"}:
                options = [
                    {"label": "Allow once", "optionId": "allow_once", "kind": "allow_once"},
                    {"label": "Always allow", "optionId": "allow_always", "kind": "allow_always"},
                    {"label": "Deny", "optionId": "reject_once", "kind": "reject_once"},
                ]
            q_ev = _perm_question("perm-d3", question="Allow Bash: deploy?", options=options)
            msg_id = await _route(server, w1_runner, q_ev)
            # Seed pending_redeliveries to ensure manager answer drops it
            server.pending_redeliveries[msg_id] = {"id": msg_id, "to": "mgr"}

            code, out = await _manager_reply(server, msg_id, choice)
            assert code == 0, (choice, code, out)
            assert json.loads(out) == {
                "id": msg_id,
                "approval_id": "da1",
                "answered": True,
                "answer": expected_label,
            }

            # w1 runner got op="answer" and ZERO peer ops
            ans_ops = w1_runner.ops_of("answer")
            assert len(ans_ops) == 1, ans_ops
            assert ans_ops[0]["id"] == "perm-d3"
            assert ans_ops[0]["answers"] == {"Allow Bash: deploy?": expected_label}
            assert w1_runner.ops_of("peer") == []
            assert [
                e
                for e in server.log.events
                if e.get("type") == "message"
                and e.get("to") == "w1"
                and e.get("kind") == "answer"
                and e.get("re") == msg_id
            ] == []

            # driver_approval_resolved logged with exact actor & decision_kind
            res_evs = _events(server, "driver_approval_resolved")
            assert len(res_evs) == 1, res_evs
            r = res_evs[0]
            assert r["id"] == "da1"
            assert r["reason"] == "answered"
            assert r["answer"] == expected_label
            assert r["decision_kind"] == expected_decision_kind
            assert r["answered_via"] == "manager"
            assert r["answered_by"] == M1
            assert r["answered_by_name"] == "mgr"

            # message closed by manager, dropped from pending_redeliveries, absent from mgr inbox
            _assert_closed(server, msg_id, "manager")
            assert msg_id not in server.pending_redeliveries
            inbox_items = tool_ops.inbox(server, "mgr")
            assert all(item.get("id") != msg_id for item in inbox_items), inbox_items

    asyncio.run(scenario())


def test_d3_manager_invalid_choice_and_ack_refused_and_leaves_approval_open(tmp_path):
    """D3: invalid choice, empty answer, and ack on an open routed approval return code 2 without closing da1/m1 or sending stray peer turns to w1."""

    async def scenario():
        async with _connected_pair(tmp_path, prefix="d3-inv-") as (server, mgr_runner, w1_runner, w1_link):
            q_ev = _perm_question("perm-inv", question="Allow Bash: deploy?")
            msg_id = await _route(server, w1_runner, q_ev)

            # Invalid choice -> code 2, lists expected choices, leaves open
            code, out = await _manager_reply(server, msg_id, "maybe")
            assert code == 2, (code, out)
            assert "refused: invalid permission choice" in out and "Allow" in out and "Deny" in out, out
            assert server.log.board["driver_approvals"]["da1"].get("resolved_ts") is None
            assert msg_id not in server.log.board["closed_messages"]

            # Empty choice -> code 2, leaves open
            code_empty, out_empty = await _manager_reply(server, msg_id, "")
            assert code_empty == 2, (code_empty, out_empty)
            assert server.log.board["driver_approvals"]["da1"].get("resolved_ts") is None
            assert msg_id not in server.log.board["closed_messages"]

            # ack -> code 2, exact refusal message, leaves open, zero peer ack to w1
            code_ack, out_ack = await _manager_reply(server, msg_id, "looking", "ack")
            assert code_ack == 2, (code_ack, out_ack)
            assert (
                f"refused: {msg_id} is a permission approval; use answer(id, text) or refuse(id, reason)" in out_ack
            ), out_ack
            assert server.log.board["driver_approvals"]["da1"].get("resolved_ts") is None
            assert msg_id not in server.log.board["closed_messages"]
            assert w1_runner.ops_of("peer") == []
            assert w1_runner.ops_of("answer") == []

            # Manager can still retry with valid choice
            code_ok, out_ok = await _manager_reply(server, msg_id, "Allow")
            assert code_ok == 0, (code_ok, out_ok)

    asyncio.run(scenario())


def test_d4_manager_refuse_escalates_to_user_alert_and_user_can_answer(tmp_path):
    """D4: whitespace refuse returns code 2; valid refuse closes m1 without worker peer turn, logs driver_approval_escalated, raises user_alert with full provenance, and user can answer."""

    async def scenario():
        async with _connected_pair(tmp_path, prefix="d4-esc-") as (server, mgr_runner, w1_runner, w1_link):
            q_ev = _perm_question("perm-d4", question="Allow Bash: deploy prod?")
            msg_id = await _route(server, w1_runner, q_ev)

            # Empty/whitespace refuse rejected with code 2, leaves da1 & msg_id open
            code_ws, out_ws = await _manager_reply(server, msg_id, "   ", "refuse")
            assert code_ws == 2 and "refused: empty text" in out_ws, (code_ws, out_ws)
            assert server.log.board["driver_approvals"]["da1"].get("escalated_ts") is None
            assert msg_id not in server.log.board["closed_messages"]

            # Valid refuse escalates cleanly
            reason = "Needs user approval for production deploy"
            code, out = await _manager_reply(server, msg_id, reason, "refuse")
            assert code == 0, (code, out)
            assert json.loads(out) == {"id": msg_id, "escalated": True, "approval_id": "da1"}

            # msg_id closed by manager, ZERO peer refuse sent to w1
            _assert_closed(server, msg_id, "manager")
            assert w1_runner.ops_of("peer") == []
            assert [e for e in server.log.events if e.get("type") == "message" and e.get("kind") == "refuse"] == []

            # driver_approval_escalated logged
            esc_evs = _events(server, "driver_approval_escalated")
            assert len(esc_evs) == 1, esc_evs
            assert esc_evs[0]["id"] == "da1"
            assert esc_evs[0]["from_manager"] == M1
            assert esc_evs[0]["reason"] == reason

            # User permission alert raised with exact data fields
            q_alerts = _question_alerts(server)
            assert len(q_alerts) == 1, q_alerts
            adata = q_alerts[0]["data"]
            assert adata["source"] == "driver"
            assert adata["kind"] == "permission"
            assert adata["driver_question_id"] == "perm-d4"
            assert adata["approval_id"] == "da1"
            assert adata["routed_to"] == M1
            assert adata["routed_message_id"] == msg_id
            assert adata["escalated_from"] == M1
            assert adata["escalated_reason"] == reason
            assert adata.get("escalated_ts") is not None

            # User answers -> resolves both user_alert and da1 with answered_via="user" and unblocks w1
            await control.answer_question(server, "w1", "perm-d4", {"Allow Bash: deploy prod?": "Allow"})
            assert len(w1_runner.ops_of("answer")) == 1
            assert w1_runner.ops_of("answer")[0]["answers"] == {"Allow Bash: deploy prod?": "Allow"}
            da1 = server.log.board["driver_approvals"]["da1"]
            assert da1["resolved_ts"] is not None
            assert da1["answered_via"] == "user"
            assert da1["answered_by"] is None
            assert da1["answer"] == "Allow"
            assert q_alerts[0]["resolved_ts"] is not None

    asyncio.run(scenario())


def _ask_event(ts, number=1, worker="w1", manager="mgr"):
    """Build the peer message associated with a routed approval."""
    return peer_message(f"m{number}", worker, manager, "ask", f"Approval da{number}", ts)


def _routed_event(q, ts, *, tool_id=None, session=W1, number=1, manager="mgr", text=None):
    """Record the permission and its stable route for replay."""
    return {
        "type": "driver_approval_routed",
        "id": f"da{number}",
        "session": session,
        "driver_question_id": q["id"],
        "tool_use_id": tool_id or q["id"],
        "tool": "Bash",
        "question": text or q["questions"][0]["question"],
        "questions": q["questions"],
        "routed_to": M1,
        "routed_to_name": manager,
        "routed_message_id": f"m{number}",
        "ts": ts,
    }


def _routed_pair(q, manager_running=True):
    """Seed an open approval and its manager and worker sessions."""
    return [
        *_session_event("mgr", M1, role="manager", running=manager_running, sec=1),
        *_session_event("w1", W1, sec=3),
        _ask_event(_ts(5)),
        _routed_event(q, _ts(6)),
    ]


@pytest.mark.parametrize(
    "case,expected_reason",
    [
        ("stopped", "manager stopped"),
        ("hibernated", "manager went to sleep"),
        ("forgotten", "manager left the board"),
        ("role_changed", "manager role changed"),
        ("isolated", "manager is isolated"),
        ("message_closed", "routed message closed"),
    ],
)
def test_d5_check_routed_approvals_escalates_on_manager_unavailability(tmp_path, case, expected_reason):
    """D5: check_routed_approvals escalates open routed approvals with exact escalated_reason across all 6 manager unavailability transitions and is idempotent."""
    q_ev = _perm_question("perm-d5", question="Allow Bash: build?")
    base_events = _routed_pair(q_ev)
    if case in {"stopped", "hibernated", "forgotten"}:
        base_events.append(_session_event("mgr", M1, running=False, sec=9)[1])
        if case == "hibernated":
            base_events.append(
                {"type": "session_hibernated", "session": M1, "hibernated": True, "reason": "idle", "ts": _ts(11)}
            )
        elif case == "forgotten":
            base_events.append({"type": "session_forget", "name": "mgr", "ts": _ts(11)})
    elif case == "role_changed":
        base_events.append({"type": "session_role", "session": M1, "role": "worker", "ts": _ts(10)})
    elif case == "isolated":
        base_events.append({"type": "session_child_settings", "session": M1, "isolated": True, "ts": _ts(10)})
    elif case == "message_closed":
        base_events.append({"type": "message_closed", "id": "m1", "by": "user", "ts": _ts(10)})

    server, home = _make_server(tmp_path, base_events, prefix=f"d5-{case}-")
    try:
        # Mark permission open on w1's runner link so check_routed_approvals knows it's still active
        w1_conv = _conv_id("w1", W1)
        server.runners[w1_conv] = SimpleNamespace(connected=True, questions={"perm-d5": q_ev}, publish=lambda _e: None)

        escalated = approvals.check_routed_approvals(server)
        assert escalated == ["da1"], (case, escalated)

        esc_evs = _events(server, "driver_approval_escalated")
        assert len(esc_evs) == 1
        assert esc_evs[0]["id"] == "da1"
        assert esc_evs[0]["from_manager"] == M1
        assert esc_evs[0]["reason"] == expected_reason

        if case != "message_closed":
            _assert_closed(server, "m1", "flotilla")

        q_alerts = _question_alerts(server)
        assert len(q_alerts) == 1
        assert q_alerts[0]["data"]["escalated_from"] == M1
        assert q_alerts[0]["data"]["escalated_reason"] == expected_reason

        # Idempotent on second call
        assert approvals.check_routed_approvals(server) == []
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize(
    "transient_kind",
    [
        "reloading",
        "busy:reload",
        "busy:clear",
        "busy:restore",
        "busy:compact",
        "busy:switch-agent",
        "busy:wake",
        "busy:hibernate",
        "pending_switches",
        "wake_tasks",
    ],
)
def test_d5_transient_manager_actions_do_not_escalate(tmp_path, transient_kind):
    """D5: check_routed_approvals does not escalate da1 while mgr is in a transient action."""
    q_ev = _perm_question("perm-tr", question="Allow Bash: test?")
    mgr_conv = _conv_id("mgr", M1)
    events = _routed_pair(q_ev, manager_running=False)
    server, home = _make_server(tmp_path, events, prefix="d5-tr-")
    try:
        w1_conv = _conv_id("w1", W1)
        server.runners[w1_conv] = SimpleNamespace(connected=True, questions={"perm-tr": q_ev}, publish=lambda _e: None)

        if transient_kind == "reloading":
            server.reloading.add("mgr")
        elif transient_kind.startswith("busy:"):
            server.busy["mgr"] = transient_kind.split(":", 1)[1]
        elif transient_kind == "pending_switches":
            server.log.pending_switches[M1] = {"from": "claude", "to": "codex"}
        elif transient_kind == "wake_tasks":
            server.wake_tasks[M1] = SimpleNamespace(done=lambda: False)

        assert approvals.check_routed_approvals(server) == [], (transient_kind, mgr_conv)
        assert _events(server, "driver_approval_escalated") == []
        assert _question_alerts(server) == []
    finally:
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize("qid,command,prefix", [("perm-c1", "sleep", "d5-wcancel-"), ("perm-c2", "run", "d5-wreconn-")])
def test_d5_worker_cancel_or_reconnect_without_qid(tmp_path, qid, command, prefix):
    """D5: Both cancellation and loss of an open question on reconnect close the approval."""

    async def scenario():
        async with _connected_pair(tmp_path, prefix) as (server, _, worker, link):
            msg_id = await _route(server, worker, _perm_question(qid, question=f"Allow Bash: {command}?"))
            if qid == "perm-c1":
                await worker.push({"type": "question_closed", "id": qid, "reason": "cancelled"})
            else:
                worker.initial_questions = []
                link.stop()
                await asyncio.gather(link.task, return_exceptions=True)
                cid = _conv_id("w1", W1)
                new_link = RunnerLink(server, cid)
                server.runners[cid] = new_link
                assert await _wait_until(lambda: new_link.connected)
            assert await _wait_until(lambda: server.log.board["driver_approvals"]["da1"].get("resolved_ts") is not None)
            assert server.log.board["driver_approvals"]["da1"]["resolution_reason"] == "cancelled"
            assert _events(server, "driver_approval_escalated") == []
            if qid == "perm-c1":
                assert _question_alerts(server) == []
            _assert_closed(server, msg_id, "flotilla")
            if qid == "perm-c2":
                new_link.stop()
                await asyncio.gather(new_link.task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("worker_case", ["worker_stopped", "worker_forgotten"])
def test_d5_worker_stop_or_forget(tmp_path, worker_case):
    """D5: A stopped or forgotten worker cancels without escalation."""
    evs = _routed_pair(_perm_question("perm-wstop", question="Allow Bash: run?"))
    evs.append(_session_event("w1", W1, running=False, sec=9)[1])
    if worker_case == "worker_forgotten":
        evs.append({"type": "session_forget", "name": "w1", "ts": _ts(11)})

    server, home = _make_server(tmp_path, evs, prefix=f"d5-{worker_case}-")
    try:
        approvals.check_routed_approvals(server)
        da1 = server.log.board["driver_approvals"]["da1"]
        assert da1["resolved_ts"] is not None, worker_case
        assert da1["resolution_reason"] == "cancelled", (worker_case, da1)
        assert _events(server, "driver_approval_escalated") == []
        assert _question_alerts(server) == []
        _assert_closed(server, "m1", "flotilla")
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_d6_direct_user_override_closes_routed_message_and_refuses_late_manager(tmp_path):
    """D6: user answering an un-escalated routed permission directly resolves da1 (answered_via='user'), closes m1 (by='user'), and causes subsequent manager answer/refuse to fail with 'm1 is closed'."""

    async def scenario():
        async with _connected_pair(tmp_path, prefix="d6-override-") as (server, mgr_runner, w1_runner, w1_link):
            q_ev = _perm_question("perm-d6", question="Allow Bash: push?")
            msg_id = await _route(server, w1_runner, q_ev)

            # Direct user override while still routed to mgr (not escalated)
            await control.answer_question(server, "w1", "perm-d6", {"Allow Bash: push?": "Allow"})
            assert len(w1_runner.ops_of("answer")) == 1
            da1 = server.log.board["driver_approvals"]["da1"]
            assert da1["resolved_ts"] is not None
            assert da1["answered_via"] == "user"
            assert da1["answered_by"] is None
            assert da1["answer"] == "Allow"
            assert da1["decision_kind"] == "allow_once"
            _assert_closed(server, msg_id, "user")

            # Subsequent manager answer or refuse returns code 2 "refused: <msg_id> is closed"
            c1, o1 = await _manager_reply(server, msg_id, "Deny")
            assert c1 == 2 and f"refused: {msg_id} is closed" in o1, (c1, o1)
            c2, o2 = await _manager_reply(server, msg_id, "too late", "refuse")
            assert c2 == 2 and f"refused: {msg_id} is closed" in o2, (c2, o2)

            # w1 runner was not called a second time and da1 stayed user/Allow
            assert len(w1_runner.ops_of("answer")) == 1
            assert server.log.board["driver_approvals"]["da1"]["answered_via"] == "user"
            assert server.log.board["driver_approvals"]["da1"]["answer"] == "Allow"

    asyncio.run(scenario())


def test_d6_socket_a_vs_socket_b_race_preserves_manager_actor(tmp_path):
    """D6: if w1 emits question_closed on Socket B while answer_question awaits Socket A reply, pending_permission_actors preserves answered_via='manager', answered_by, and close_by='manager'."""

    async def on_answer_race(req: dict, runner: ControllableMockRunner):
        # Emit question_closed on subscription socket (Socket B) BEFORE replying on Socket A!
        await runner.push(
            {
                "type": "question_closed",
                "id": req["id"],
                "reason": "answered",
                "answer": "Allow",
            }
        )
        # Yield enough for RunnerLink.take() to process question_closed first
        await asyncio.sleep(0.08)

    async def scenario():
        async with _connected_pair(tmp_path, on_worker_answer=on_answer_race, prefix="d6-race-") as (
            server,
            mgr_runner,
            w1_runner,
            w1_link,
        ):
            q_ev = _perm_question("perm-race", question="Allow Bash: release?")
            msg_id = await _route(server, w1_runner, q_ev)

            # Also seed an open user_alert for (W1, perm-race) to verify alert resolution preserves manager actor too
            alerts.ensure_driver_question_alert(server, W1, q_ev)

            code, out = await _manager_reply(server, msg_id, "Allow")
            assert code == 0, (code, out)

            res_evs = _events(server, "driver_approval_resolved")
            assert len(res_evs) == 1, res_evs
            assert res_evs[0]["answered_via"] == "manager"
            assert res_evs[0]["answered_by"] == M1
            assert res_evs[0]["answered_by_name"] == "mgr"

            _assert_closed(server, msg_id, "manager")

            alert_res_evs = _events(server, "user_alert_resolved")
            assert alert_res_evs
            res_obj = alert_res_evs[-1].get("resolution") or {}
            assert res_obj.get("answered_via") == "manager", alert_res_evs[-1]
            assert res_obj.get("answered_by") == M1, alert_res_evs[-1]

            # pending_permission_actors cleaned up in finally
            assert (W1, "perm-race") not in server.pending_permission_actors

    asyncio.run(scenario())


def test_d7_driver_approvals_api_filtering_rename_and_forget_survival(inproc):
    """D7: GET /api/driver-approvals filters by open & session (404 on unknown), resolves renamed worker/manager across /api/driver-approvals and /api/user-alerts, and falls back to *_name after forget."""
    q1 = _perm_question("perm-1", question="Allow Bash: one?")
    q2 = _perm_question("perm-2", question="Allow Bash: two?")
    seed_events(
        inproc,
        [
            *_session_event("mgr", M1, role="manager", sec=1),
            *_session_event("w1", W1, role="worker", sec=3),
            *_session_event("w2", W2, role="worker", sec=5),
            _routed_event(q1, _ts(10), tool_id="tu-1"),
            _routed_event(q2, _ts(11), tool_id="tu-2", session=W2, number=2),
            {
                "type": "driver_approval_escalated",
                "id": "da1",
                "from_manager": M1,
                "reason": "Needs human review",
                "ts": _ts(12),
            },
            {
                "type": "user_alert",
                "id": "ua1",
                "kind": "question",
                "session": W1,
                "text": "Allow Bash: one?",
                "data": {
                    "source": "driver",
                    "kind": "permission",
                    "driver_question_id": "perm-1",
                    "approval_id": "da1",
                    "routed_to": M1,
                    "routed_to_name": "mgr",
                    "routed_message_id": "m1",
                    "escalated_from": M1,
                    "escalated_from_name": "mgr",
                    "escalated_reason": "Needs human review",
                    "escalated_ts": _ts(12),
                    "questions": q1["questions"],
                },
                "ts": _ts(12),
            },
            {
                "type": "driver_approval_resolved",
                "id": "da2",
                "reason": "answered",
                "answer": "Allow",
                "decision_kind": "allow_once",
                "answered_via": "manager",
                "answered_by": M1,
                "answered_by_name": "mgr",
                "ts": _ts(13),
            },
        ],
    )
    inproc.start_server()

    # open=1&session=w1 returns only open da1
    open_w1 = inproc.get_json("/api/driver-approvals?open=1&session=w1")
    assert [a["id"] for a in open_w1] == ["da1"], open_w1
    v1 = open_w1[0]
    assert v1["session"] == "w1" and v1["session_id"] == W1
    assert v1["driver_question_id"] == "perm-1"
    assert v1["tool"] == "Bash" and v1["tool_use_id"] == "tu-1"
    assert v1["routed_to"] == "mgr" and v1["routed_to_id"] == M1
    assert v1["routed_message_id"] == "m1"
    assert v1["escalated_reason"] == "Needs human review" and v1["escalated_ts"] == _ts(12)
    assert v1["resolved_ts"] is None

    # open=0 returns both in log order
    all_items = inproc.get_json("/api/driver-approvals?open=0")
    assert [a["id"] for a in all_items] == ["da1", "da2"]
    assert all_items[1]["answered_via"] == "manager"
    assert all_items[1]["answered_by"] == "mgr"
    assert all_items[1]["answered_by_id"] == M1
    assert all_items[1]["decision_kind"] == "allow_once"

    # Unknown session -> 404
    st_code, _hdrs, body = inproc.request("GET", "/api/driver-approvals?open=1&session=no-such")
    assert st_code == 404 and "unknown session no-such" in body.decode(errors="replace"), (st_code, body)

    # Rename w1 -> w1-new and mgr -> mgr-new, then replay across restart
    assert post(inproc, "/api/sessions/w1/rename", {"name": "w1-new"})[0] == 200
    assert post(inproc, "/api/sessions/mgr/rename", {"name": "mgr-new"})[0] == 200
    inproc.stop_server()
    inproc.start_server()

    after_rename = inproc.get_json("/api/driver-approvals?open=0")
    assert after_rename[0]["session"] == "w1-new"
    assert after_rename[0]["routed_to"] == "mgr-new"
    assert after_rename[1]["routed_to"] == "mgr-new"
    assert after_rename[1]["answered_by"] == "mgr-new"

    alerts_after = inproc.get_json("/api/user-alerts?after=")
    items = alerts_after["items"] if isinstance(alerts_after, dict) else alerts_after
    [ua1] = [a for a in items if a["id"] == "ua1"]
    assert ua1["session"] == "w1-new"
    assert ua1["data"]["routed_to"] == "mgr-new"
    assert ua1["data"]["routed_to_id"] == M1
    assert ua1["data"]["escalated_from"] == "mgr-new"
    assert ua1["data"]["escalated_from_id"] == M1

    # Forget mgr-new -> falls back to stored *_name ("mgr"), not None
    stopped = _session_event("mgr", M1, running=False, sec=19)[1]
    inproc._server.log.append({**stopped, "name": "mgr-new"})
    inproc._server.log.append({"type": "session_forget", "name": "mgr-new", "ts": _ts(21)})
    after_forget = inproc.get_json("/api/driver-approvals?open=0")
    assert after_forget[0]["routed_to"] == "mgr"
    assert after_forget[1]["answered_by"] == "mgr"


def test_d7_live_sse_enriches_replayed_question_and_question_closed(tmp_path, monkeypatch):
    """D7: GET /api/sessions/w1/live enriches replayed/live question events and question_closed events with approval provenance."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    q_ev = _perm_question("perm-sse", question="Allow Bash: run?")
    for ev in (
        *_session_event("mgr", M1, role="manager", sec=1),
        *_session_event("w1", W1, role="worker", sec=3),
        _routed_event(q_ev, _ts(10)),
        {
            "type": "driver_approval_escalated",
            "id": "da1",
            "from_manager": M1,
            "reason": "Escalated for check",
            "ts": _ts(11),
        },
    ):
        server.log.append(ev)

    w1_conv = _conv_id("w1", W1)

    # Direct enrichment check for both question and question_closed
    enriched_q = approvals.enrich_question_event(server, W1, dict(q_ev))
    assert enriched_q["approval_id"] == "da1"
    assert enriched_q["routed_to"] == "mgr"
    assert enriched_q["routed_message_id"] == "m1"
    assert enriched_q["escalated_ts"] == _ts(11)
    assert enriched_q["escalated_reason"] == "Escalated for check"

    # SSE /api/sessions/w1/live replays enriched question event and streams enriched question_closed
    async def read_sse():
        link = RunnerLink(server, w1_conv)
        link.stop()
        await asyncio.gather(link.task, return_exceptions=True)
        link.active = True
        link.connected = True
        link.questions["perm-sse"] = dict(q_ev)
        server.runners[w1_conv] = link

        status_code = 0
        parsed: list[dict] = []
        got_replayed = asyncio.Event()
        done = asyncio.Event()
        buf = b""

        async def receive():
            await done.wait()
            return {"type": "http.disconnect"}

        async def send_asgi(message):
            nonlocal status_code, buf
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                buf += message.get("body", b"")
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode(errors="replace").strip()
                    if text.startswith("data:"):
                        item = json.loads(text[5:].strip())
                        parsed.append(item)
                        if item.get("type") == "question" and item.get("id") == "perm-sse":
                            got_replayed.set()
                        if item.get("type") == "question_closed" and item.get("id") == "perm-sse":
                            done.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/api/sessions/w1/live",
            "raw_path": b"/api/sessions/w1/live",
            "query_string": b"",
            "headers": [(b"authorization", b"Basic " + base64.b64encode(b"flotilla:pw"))],
            "scheme": "http",
            "server": ("127.0.0.1", 8005),
            "client": ("127.0.0.1", 12345),
        }
        task = asyncio.create_task(client.app(scope, receive, send_asgi))
        try:
            await asyncio.wait_for(got_replayed.wait(), timeout=5.0)
            # Now resolve approval as manager and emit question_closed through link.take
            approvals.resolve_for_question(
                server,
                W1,
                "perm-sse",
                reason="answered",
                answer="Allow",
                decision_kind="allow_once",
                answered_via="manager",
                answered_by=M1,
                answered_by_name="mgr",
                close_by="manager",
            )
            link.take({"type": "question_closed", "id": "perm-sse", "reason": "answered", "answer": "Allow"})
            await asyncio.wait_for(done.wait(), timeout=5.0)
        finally:
            done.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        return status_code, parsed

    status_code, sse_events = asyncio.run(read_sse())
    assert status_code == 200
    [q_sse] = [e for e in sse_events if e.get("type") == "question" and e.get("id") == "perm-sse"]
    assert q_sse["approval_id"] == "da1"
    assert q_sse["routed_to"] == "mgr"
    assert q_sse["routed_message_id"] == "m1"
    assert q_sse["escalated_ts"] == _ts(11)
    assert q_sse["escalated_reason"] == "Escalated for check"

    [qc_sse] = [e for e in sse_events if e.get("type") == "question_closed" and e.get("id") == "perm-sse"]
    assert qc_sse["answered_via"] == "manager"
    assert qc_sse["answered_by"] == "mgr"
    assert qc_sse["decision_kind"] == "allow_once"
    assert qc_sse["routed_to"] == "mgr"


def test_d7_telegram_escalated_card_and_manager_reconcile(tmp_path, monkeypatch):
    """D7, D9: Telegram sends no card while routed, shows 'Escalated from <mgr>: <reason>' with Allow/Deny buttons on escalation, and edits with Allowed/Denied/Answered by <mgr> + empty keyboard when resolved by manager."""
    fake = FakeTelegram()
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", str(CHAT))
    monkeypatch.setenv("FLOTILLA_TELEGRAM_API", fake.url)
    try:

        async def scenario():
            async with _connected_pair(tmp_path, prefix="d7-tg-") as (server, mgr_runner, w1_runner, w1_link):
                telegram = Telegram(server)
                telegram.state["linked"] = {
                    "chat_id": CHAT,
                    "user_id": 42,
                    "name": "Alice",
                    "username": "alice",
                }
                telegram.state["topics"] = TOPICS.copy()
                server.telegram = telegram

                # 1. While routed (un-escalated), no Telegram card queued
                q1 = _perm_question("perm-tg-1", question="Allow Bash: deploy?")
                await w1_runner.push(q1)
                assert await _wait_until(lambda: "da1" in server.log.board.get("driver_approvals", {}))
                assert list(telegram.queue) == []

                # 2. Escalate da1 -> Telegram queues permission card with "Escalated from mgr: Needs check" and Allow/Deny buttons
                approvals.escalate(server, "da1", "Needs check", by="manager", close_by="manager")
                [esc_alert_ev] = [
                    e for e in server.log.events if e.get("type") == "user_alert" and e.get("kind") == "question"
                ]
                telegram.notify(esc_alert_ev)
                assert len(telegram.queue) == 1
                queued = telegram.queue[0]
                assert queued["method"] == "sendMessage"
                assert "Escalated from mgr: Needs check" in queued["params"]["text"], queued["params"]["text"]
                btns = buttons(queued)
                assert [label for label, _ in btns] == ["Allow", "Deny"], btns

                # Deliver card so telegram.state["questions"] tracks it
                def card_saved(count):
                    """Check the sender recorded the exact message returned by Telegram."""
                    return (
                        len(fake.delivered) == count
                        and str(fake.delivered[count - 1][1]) in telegram.state["questions"]
                    )

                sender = asyncio.create_task(telegram.send_queue())
                assert await _wait_until(lambda: card_saved(1))
                sender.cancel()
                try:
                    await sender
                except asyncio.CancelledError:
                    pass

                # 3. Manager resolves Allow/Deny/Custom -> reconcile_questions queues deleteMessage (D6), and
                #    on deleteMessage refusal falls back to editMessageText with Allowed/Denied/Answered by mgr (D13).
                cases = [
                    ("perm-tg-1", esc_alert_ev["id"], fake.delivered[0][1], "Allow", "allow_once", "\n\nAllowed by mgr"),
                ]
                # Add two more delivered permission cards to test Denied by mgr and Answered by mgr: Custom
                for idx, (qid, label, dkind, expected_suffix) in enumerate(
                    [
                        ("perm-tg-2", "Deny", "reject_once", "\n\nDenied by mgr"),
                        ("perm-tg-3", "Custom", None, "\n\nAnswered by mgr: Custom"),
                    ],
                    start=2,
                ):
                    qx = _perm_question(qid, question=f"Allow Bash: task-{idx}?")
                    ax = alerts.ensure_driver_question_alert(server, W1, qx)
                    assert ax is not None
                    ax_ev = next(
                        e
                        for e in reversed(server.log.events)
                        if e.get("type") == "user_alert" and e.get("id") == ax["id"]
                    )
                    telegram.notify(ax_ev)
                    sender = asyncio.create_task(telegram.send_queue())
                    assert await _wait_until(lambda n=idx: card_saved(n))
                    sender.cancel()
                    try:
                        await sender
                    except asyncio.CancelledError:
                        pass
                    cases.append((qid, ax["id"], fake.delivered[idx - 1][1], label, dkind, expected_suffix))

                for qid, aid, mid, ans_text, dkind, expected_suffix in cases:
                    telegram.queue.clear()
                    alerts.resolve_driver_question_alert(
                        server,
                        W1,
                        qid,
                        reason="answered",
                        answer=ans_text,
                        answered_via="manager",
                        answered_by=M1,
                        answered_by_name="mgr",
                        decision_kind=dkind,
                    )
                    telegram.reconcile_questions(alert_id=aid)
                    deletes = [q for q in telegram.queue if q.get("method") == "deleteMessage"]
                    edits = [q for q in telegram.queue if q.get("method") == "editMessageText"]
                    assert len(deletes) == 1 and deletes[0]["params"] == {"chat_id": CHAT, "message_id": mid}, (
                        qid,
                        list(telegram.queue),
                    )
                    assert edits == [], (qid, list(telegram.queue))

                    # Refuse deleteMessage to verify fallback edit carries exact manager provenance suffix (D13)
                    fake.delete_failures.add(mid)
                    sender = asyncio.create_task(telegram.send_queue())
                    assert await _wait_until(
                        lambda m=mid: any(
                            c["params"].get("message_id") == m for c in fake.of("editMessageText")
                        )
                    )
                    sender.cancel()
                    try:
                        await sender
                    except asyncio.CancelledError:
                        pass
                    [edit] = [c for c in fake.of("editMessageText") if c["params"].get("message_id") == mid]
                    assert edit["params"]["text"].endswith(expected_suffix), edit["params"]["text"]
                    rm = edit["params"].get("reply_markup")
                    rm = json.loads(rm) if isinstance(rm, str) else rm
                    assert rm == {"inline_keyboard": []}, edit["params"]

        asyncio.run(scenario())
    finally:
        fake.close()


@needs_node
def test_d8_frontend_models_permission_outcome_label_and_override_pills():
    """D8: permissionOutcomeLabel returns exact provenance labels; setApprovalRedirectSettings, fetchDriverApprovals, and activeOverridePills match spec."""
    got = _run_ssr_node(
        r"""
const fetches = [];
const fetchImpl = async (url, init = {}) => {
  const parsed = typeof init.body === "string" ? JSON.parse(init.body) : null;
  fetches.push({ url: String(url), method: init.method || "GET", body: parsed });
  if (String(url).includes("/api/driver-approvals")) {
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => [{ id: "da1", session: "w1" }],
      text: async () => JSON.stringify([{ id: "da1", session: "w1" }]),
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: async () => parsed,
    text: async () => JSON.stringify(parsed),
  };
};
const load = makeLoader({ fetchImpl });
const notifyModel = load(path.join(FRONTEND, "src/entities/notify/model.ts"));
const sessModel = load(path.join(FRONTEND, "src/entities/sessions/model.ts"));
const sessSettings = load(path.join(FRONTEND, "src/entities/sessions/sessionSettings.ts"));

const managerLabel = (decision_kind, answer) => notifyModel.permissionOutcomeLabel({
  reason: "answered", answered_via: "manager", answered_by: "mgr", decision_kind, answer,
});
const userLabel = (decision_kind, answer) => notifyModel.permissionOutcomeLabel({
  reason: "answered", answered_via: "user", decision_kind, answer,
});
const labels = {
  cancelled: notifyModel.permissionOutcomeLabel({ reason: "cancelled" }),
  mgrAllowOnce: managerLabel("allow_once", "Allow"),
  mgrAllowAlways: managerLabel("allow_always", "Always allow"),
  mgrRejectOnce: managerLabel("reject_once", "Deny"),
  mgrRejectAlways: managerLabel("reject_always", "Never"),
  mgrCustomAnswer: managerLabel(null, "Proceed carefully"),
  mgrNoAnswer: managerLabel(null, null),
  userAllow: userLabel("allow_once", "Allow"),
  userDeny: userLabel("reject_once", "Deny"),
  plainAnswered: notifyModel.permissionOutcomeLabel({ reason: "answered", answer: "Custom" }),
};

const ac = new AbortController();
const rTrue = await sessModel.setApprovalRedirectSettings("w1", true, ac.signal);
const rFalse = await sessModel.setApprovalRedirectSettings("w1", false, ac.signal);
const rNull = await sessModel.setApprovalRedirectSettings("w1", null, ac.signal);
const approvalsList = await sessModel.fetchDriverApprovals("w1", ac.signal);

const pillsOn = sessSettings.activeOverridePills({ redirect_approvals_to_manager: true });
const pillsOff = sessSettings.activeOverridePills({ redirect_approvals_to_manager: false });
const pillsNull = sessSettings.activeOverridePills({ redirect_approvals_to_manager: null });

console.log(JSON.stringify({ labels, rTrue, rFalse, rNull, approvalsList, fetches, pillsOn, pillsOff, pillsNull }));
"""
    )
    assert got["labels"] == {
        "cancelled": "cancelled",
        "mgrAllowOnce": "Allowed by mgr",
        "mgrAllowAlways": "Allowed by mgr",
        "mgrRejectOnce": "Denied by mgr",
        "mgrRejectAlways": "Denied by mgr",
        "mgrCustomAnswer": "Answered by mgr: Proceed carefully",
        "mgrNoAnswer": "Answered by mgr",
        "userAllow": "Allowed",
        "userDeny": "Denied",
        "plainAnswered": "answered",
    }, got["labels"]
    assert got["rTrue"] == {"redirect_approvals_to_manager": True}
    assert got["rFalse"] == {"redirect_approvals_to_manager": False}
    assert got["rNull"] == {"redirect_approvals_to_manager": None}
    assert got["approvalsList"] == [{"id": "da1", "session": "w1"}]
    assert got["fetches"][:3] == [
        {
            "url": "/api/sessions/w1/approval-redirect-settings",
            "method": "POST",
            "body": {"redirect_approvals_to_manager": True},
        },
        {
            "url": "/api/sessions/w1/approval-redirect-settings",
            "method": "POST",
            "body": {"redirect_approvals_to_manager": False},
        },
        {
            "url": "/api/sessions/w1/approval-redirect-settings",
            "method": "POST",
            "body": {"redirect_approvals_to_manager": None},
        },
    ], got["fetches"]
    assert "/api/driver-approvals" in got["fetches"][3]["url"] and "session=w1" in got["fetches"][3]["url"]
    assert got["pillsOn"] == [{"key": "approval_redirect", "label": "Approval redirect: on"}]
    assert got["pillsOff"] == [{"key": "approval_redirect", "label": "Approval redirect: off"}]
    assert got["pillsNull"] == []


@needs_node
def test_d8_frontend_ssr_settings_dialog_question_form_and_provenance():
    """D8: SettingsPage, SessionSettingsDialog, QuestionForm, NotifyDrawer, and Bell render approval redirect controls and provenance."""
    got = _run_ssr_node(
        r"""
const h = React.createElement;
const settingsData = {
  auto_continue: false,
  continue_week_left_pct: 20,
  pause_five_hour_pct: 0,
  pause_weekly_pct: 0,
  auto_reload: false,
  auto_hibernate: false,
  auto_hibernate_minutes: 15,
  delegate_agy: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: "observe",
  native_spawn: "off",
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: "ask",
  manager_stop_session: "ask",
  manager_hibernate_session: "ask",
  manager_reload_session: "ask",
  manager_rename_session: "ask",
  manager_edit_graph: "ask",
};
const boardState = {
  board: {
    data: {
      sessions: {
        w1: { name: "w1", id: "id-w1", kind: "sdk", driver: "claude", role: "worker", running: true, status: "idle", capabilities: { peer_input: true, questions: true } },
        mgr: { name: "mgr", id: "id-mgr", kind: "sdk", driver: "claude", role: "manager", running: true, status: "idle", capabilities: { peer_input: true, questions: true } },
      },
      workspaces: {},
      settings: settingsData,
      redirect_questions_to_manager: false,
      redirect_approvals_to_manager: false,
    },
    loading: false,
    error: null,
  },
  workspaces: { data: [], loading: false, error: null },
  refresh: () => Promise.resolve(),
};
const sharedMocks = {
  "/src/entities/sessions/board.tsx": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/entities/sessions/board.ts": { useBoard: () => boardState, useOptionalBoard: () => boardState },
  "/src/app/tabs.tsx": { usePageActive: () => true },
  "/src/app/tabs.ts": { usePageActive: () => true },
  "/src/app/router.tsx": { Link: ({ children }) => h("a", {}, children), sessionPath: (n) => `/sessions/${n}`, openOnClick: () => () => {} },
  "/src/app/router.ts": { Link: ({ children }) => h("a", {}, children), sessionPath: (n) => `/sessions/${n}`, openOnClick: () => () => {} },
  "/src/app/title.ts": { setTitleUnread: () => {} },
};

// 1. SettingsPage
const loadSettings = makeLoader({ boardUiOpts: { resourceData: settingsData }, moduleMocks: sharedMocks });
const { SettingsPage } = loadSettings(path.join(FRONTEND, "src/entities/settings/SettingsPage.tsx"));
const settingsHtml = ReactDOMServer.renderToStaticMarkup(h(SettingsPage, { initialSection: "managers" }));

// 2. SessionSettingsDialog (worker vs manager)
const loadDialog = makeLoader({ boardUiOpts: { resourceData: { ...settingsData, drivers: { claude: {} } } }, moduleMocks: sharedMocks });
const { SessionSettingsDialog } = loadDialog(path.join(FRONTEND, "src/entities/sessions/SessionSettingsDialog.tsx"));
const baseSession = {
  name: "w1",
  id: "id-w1",
  kind: "sdk",
  driver: "claude",
  role: "worker",
  running: true,
  status: "idle",
  capabilities: { peer_input: true, questions: true },
  redirect_questions_to_manager: null,
  redirect_approvals_to_manager: null,
  context: null,
};
const workerDialogHtml = ReactDOMServer.renderToStaticMarkup(
  h(SessionSettingsDialog, { session: baseSession, refresh: async () => {}, onClose: () => {} })
);
const managerDialogHtml = ReactDOMServer.renderToStaticMarkup(
  h(SessionSettingsDialog, { session: { ...baseSession, role: "manager" }, refresh: async () => {}, onClose: () => {} })
);

// 3. QuestionForm (singleChoice permission mode: open routed with Allow/Deny + open escalated)
const loadQF = makeLoader({ moduleMocks: sharedMocks });
const { QuestionForm } = loadQF(path.join(FRONTEND, "src/entities/sessions/QuestionForm.tsx"));
const permQuestions = [{
  question: "Allow Bash: deploy?",
  header: "Permission",
  multiSelect: false,
  allowOther: false,
  options: [
    { label: "Allow", description: "Allow once" },
    { label: "Deny", description: "Deny once" },
  ],
}];
const renderQuestion = (id, questions, escalation = {}) => ReactDOMServer.renderToStaticMarkup(
  h(QuestionForm, { name: "w1", id, questions, answerable: true, answer: null, routedTo: "mgr", ...escalation })
);
const escalation = { escalatedTs: "2026-12-25T10:05:00Z", escalatedReason: "Needs human signoff" };
const qfRoutedHtml = renderQuestion("perm-1", permQuestions);
const qfEscalatedHtml = renderQuestion("perm-2", permQuestions, escalation);
const multiOptionQuestions = [{
  question: "Allow Bash: deploy?",
  header: "Permission",
  multiSelect: false,
  allowOther: true,
  options: [
    { label: "Allow once", description: "Allow once" },
    { label: "Allow always", description: "Allow always" },
    { label: "Deny", description: "Deny once" },
  ],
}];
const qfMultiRoutedHtml = renderQuestion("perm-multi-1", multiOptionQuestions);
const qfMultiEscalatedHtml = renderQuestion("perm-multi-2", multiOptionQuestions, escalation);

// 4. NotifyDrawer + Bell with escalated & manager-resolved permission alerts
const loadNotifyModel = makeLoader({ moduleMocks: sharedMocks });
const { readAlert } = loadNotifyModel(path.join(FRONTEND, "src/entities/notify/model.ts"));
const escalatedAlert = readAlert({
  id: "ua-esc",
  kind: "question",
  session: "w1",
  session_id: "id-w1",
  text: "Allow Bash: deploy prod?",
  ts: "2026-12-25T10:05:00Z",
  seen_ts: null,
  resolved_ts: null,
  data: {
    source: "driver",
    kind: "permission",
    driver_question_id: "perm-esc",
    approval_id: "da1",
    routed_to: "mgr",
    escalated_from: "mgr",
    escalated_reason: "Needs human signoff",
    escalated_ts: "2026-12-25T10:05:00Z",
    questions: permQuestions,
  },
}, (s) => s);
const resolvedMgrAlert = readAlert({
  id: "ua-res",
  kind: "question",
  session: "w1",
  session_id: "id-w1",
  text: "Allow Bash: cargo test?",
  ts: "2026-12-25T10:02:00Z",
  seen_ts: "2026-12-25T10:03:00Z",
  resolved_ts: "2026-12-25T10:03:00Z",
  data: {
    source: "driver",
    kind: "permission",
    driver_question_id: "perm-res",
    approval_id: "da2",
    routed_to: "mgr",
    questions: permQuestions,
    resolution: {
      reason: "answered",
      answer: "Allow",
      answered_via: "manager",
      answered_by: "mgr",
      decision_kind: "allow_once",
    },
  },
}, (s) => s);

const makeNotifyMock = (drawer) => ({
  useNotify: () => ({
    messages: new Map(),
    missed: [],
    clearMissed: () => {},
    alerts: [escalatedAlert, resolvedMgrAlert],
    telegram: { data: null, loading: false, error: null },
    refreshMessages: async () => {},
    refreshTelegram: async () => {},
    refreshAlerts: async () => {},
    toasts: [],
    closeToast: () => {},
    closeAllToasts: () => {},
    drawer,
    openDrawer: () => {},
  }),
  useOptionalNotify: () => null,
});

function renderDrawer(id) {
  const provider = makeNotifyMock({ type: "alert", id });
  const load = makeLoader({ moduleMocks: { ...sharedMocks, "/src/entities/notify/NotifyProvider.tsx": provider } });
  const { NotifyDrawer } = load(path.join(FRONTEND, "src/entities/notify/NotifyDrawer.tsx"));
  return ReactDOMServer.renderToStaticMarkup(h(NotifyDrawer));
}
const drawerEscHtml = renderDrawer("ua-esc");
const drawerResHtml = renderDrawer("ua-res");

const loadBell = makeLoader({
  forceBoolStateTrue: true,
  moduleMocks: { ...sharedMocks, "/src/entities/notify/NotifyProvider.tsx": makeNotifyMock(null) },
});
const { Bell } = loadBell(path.join(FRONTEND, "src/entities/notify/Bell.tsx"));
const bellHtml = ReactDOMServer.renderToStaticMarkup(h(Bell));

console.log(JSON.stringify({
  settingsHtml,
  workerDialogHtml,
  managerDialogHtml,
  qfRoutedHtml,
  qfEscalatedHtml,
  qfMultiRoutedHtml,
  qfMultiEscalatedHtml,
  drawerEscHtml,
  drawerResHtml,
  bellHtml,
}));
"""
    )
    assert "Redirect worker approvals to manager" in got["settingsHtml"], got["settingsHtml"]
    assert "Redirect worker questions to manager" in got["settingsHtml"], got["settingsHtml"]

    assert "approval" in got["workerDialogHtml"].lower() and "redirect" in got["workerDialogHtml"].lower(), got[
        "workerDialogHtml"
    ]
    assert "Redirect worker approvals" not in got["managerDialogHtml"]
    assert "redirect_approvals_to_manager" not in got["managerDialogHtml"]

    assert "routed to mgr" in got["qfRoutedHtml"].lower(), got["qfRoutedHtml"]
    assert "Allow" in got["qfRoutedHtml"] and "Deny" in got["qfRoutedHtml"], got["qfRoutedHtml"]

    assert "escalated from mgr" in got["qfEscalatedHtml"].lower(), got["qfEscalatedHtml"]
    assert "Needs human signoff" in got["qfEscalatedHtml"], got["qfEscalatedHtml"]

    assert "routed to mgr" in got["qfMultiRoutedHtml"].lower(), got["qfMultiRoutedHtml"]
    assert "escalated from mgr" in got["qfMultiEscalatedHtml"].lower(), got["qfMultiEscalatedHtml"]
    assert "Needs human signoff" in got["qfMultiEscalatedHtml"], got["qfMultiEscalatedHtml"]

    assert "escalated from mgr" in got["drawerEscHtml"].lower(), got["drawerEscHtml"]
    assert "Needs human signoff" in got["drawerEscHtml"], got["drawerEscHtml"]

    assert "Allowed by mgr" in got["drawerResHtml"], got["drawerResHtml"]
    assert "Allowed by mgr" in got["bellHtml"], got["bellHtml"]
    assert "escalated from mgr" in got["bellHtml"].lower(), got["bellHtml"]


def test_d8_docs_mock_and_manager_prompt_document_approval_redirect():
    """D8: docs/api.md, docs/behaviour.md, docs/design.md, frontend/docs/panel-ui.md, frontend/dev/mock.ts, and prompts/manager.md document approval redirect."""
    api_md = (REPO / "docs/api.md").read_text()
    for token in (
        "redirect_approvals_to_manager",
        "approval-redirect-settings",
        "/driver-approvals",
        "driver_approval_routed",
        "driver_approval_escalated",
        "driver_approval_resolved",
        "session_approval_redirect_settings",
    ):
        assert token in api_md, f"docs/api.md missing {token!r}"

    beh_md = (REPO / "docs/behaviour.md").read_text()
    assert "redirect_approvals_to_manager" in beh_md or "Redirect worker approvals" in beh_md

    design_md = (REPO / "docs/design.md").read_text()
    assert "approvals.py" in design_md or "driver_approval_routed" in design_md

    panel_md = (REPO / "frontend/docs/panel-ui.md").read_text()
    assert "approval" in panel_md.lower() and "redirect" in panel_md.lower()

    mock_ts = (REPO / "frontend/dev/mock.ts").read_text()
    assert "redirect_approvals_to_manager" in mock_ts

    mgr_prompt = (REPO / "prompts/manager.md").read_text()
    assert "permission" in mgr_prompt.lower() and "refuse" in mgr_prompt.lower() and "approval" in mgr_prompt.lower()


def test_d9_codex_ask_mode_idle_and_subagent_command_and_file_approvals(tmp_path, monkeypatch):
    """D9: in Ask mode with self.turn is None or subagent threadId, CodexDriver evaluates via request_guardrail_check: auto-accepts safe commands/edits with zero questions and prompts Guardrail (<rule>): on violations."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    (env.codex_out() / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
    config = replace(env.config(), flotilla_id="board-session")

    def fake_guardrail_reply(req: dict) -> dict:
        if req.get("op") != "guardrail_check":
            return {"code": 0, "message": "{}"}
        ti = req.get("input") or {}
        cmd = ti.get("command") or ""
        path_arg = ti.get("file_path") or ti.get("path") or ti.get("grantRoot") or ""
        change_paths = [str(c.get("path") or "") for c in (ti.get("changes") or []) if isinstance(c, dict)]
        if "git push --force" in cmd:
            decision = {
                "action": "ask",
                "rule": "destructive_command",
                "reason": "Force push is guarded",
            }
        elif (
            "/sibling/" in str(path_arg)
            or any("/sibling/" in p for p in change_paths)
            or any("/sibling/" in str(p) for p in (ti.get("paths") or []))
        ):
            decision = {
                "action": "ask",
                "rule": "cross_worktree_write",
                "reason": "Write inside sibling worktree",
            }
        else:
            decision = {"action": "allow"}
        return {"code": 0, "message": json.dumps(decision)}

    host = FakeServe(config.serve_socket, reply=fake_guardrail_reply)
    events: list[dict] = []

    async def scenario():
        driver = CodexDriver(events.append)
        driver.set_guardrails("ask")
        await driver.start(config)
        try:
            thread_id = codex_id(env, config.session_id)
            assert driver.turn is None

            # 1. Idle (before any turn) & subagent thread read-only commands -> allow, auto-accept, zero questions
            for idx, (tid, cmd) in enumerate(
                [
                    ("__SELF__", "cat README.md"),
                    ("sub-thread-1", "sed -n '1,10p' foo.py"),
                    ("sub-thread-2", "pwd"),
                    ("sub-thread-3", "git status"),
                ],
                start=101,
            ):
                events.clear()
                params = {
                    "threadId": tid,
                    "turnId": f"turn-{idx}",
                    "itemId": f"cmd-{idx}",
                    "command": cmd,
                    "cwd": config.cwd,
                }
                replies, q_evs = await _codex_approval(env, thread_id, events, params, request_id=idx)
                assert replies == [{"id": idx, "result": {"decision": "accept"}}], (cmd, replies)
                assert q_evs == [], (cmd, q_evs)

            # 2. After a parent turn completes (self.turn is None again), guardrail violation -> prompts Guardrail (destructive_command):
            events.clear()
            await driver.send("Quick turn", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
            assert driver.turn is None

            for req_id, tid in ((201, "__SELF__"), (202, "sub-thread-force")):
                events.clear()
                params = {
                    "threadId": tid,
                    "turnId": f"turn-{req_id}",
                    "itemId": f"cmd-{req_id}",
                    "command": "git push --force origin feat",
                    "cwd": config.cwd,
                }
                replies, q_evs = await _codex_approval(env, thread_id, events, params, request_id=req_id)
                assert replies == [], (req_id, replies)
                assert len(q_evs) == 1, (req_id, q_evs)
                prompt = q_evs[0]["questions"][0]["question"]
                assert prompt.startswith("Guardrail (destructive_command): "), prompt

            # 3. item/fileChange/requestApproval with self.turn is None & subagent threadId (changes + grantRoot)
            for idx, (tid, item, edit, safe) in enumerate(
                [
                    (
                        "sub-thread-file-ok",
                        "edit-ok",
                        {"changes": [{"path": f"{config.cwd}/ok.py", "kind": "update"}]},
                        True,
                    ),
                    (
                        "sub-thread-file-bad",
                        "edit-bad",
                        {"changes": [{"path": "/tmp/sibling/secret.py", "kind": "update"}]},
                        False,
                    ),
                    ("sub-thread-grant-bad", "edit-grant", {"grantRoot": "/tmp/sibling/pkg"}, False),
                ],
                start=1,
            ):
                events.clear()
                params = {"threadId": tid, "turnId": f"t-f{idx}", "itemId": item, **edit}
                replies, q_evs = await _codex_approval(
                    env, thread_id, events, params, method="item/fileChange/requestApproval", request_id=300 + idx
                )
                if safe:
                    assert replies == [{"id": 301, "result": {"decision": "accept"}}], replies
                    assert q_evs == [], q_evs
                else:
                    assert replies == [], replies
                    assert len(q_evs) == 1, q_evs
                    assert q_evs[0]["questions"][0]["question"].startswith("Guardrail (cross_worktree_write): ")
        finally:
            await driver.stop()

    try:
        asyncio.run(scenario())
    finally:
        host.close()

    # Every command and file approval checked with host guardrail_check
    gr_reqs = [r for r in host.requests if r.get("op") == "guardrail_check"]
    assert len(gr_reqs) >= 9, gr_reqs


def _guardrail_checks(host):
    """Count guardrail checks made by the driver."""
    return len([r for r in host.requests if r.get("op") == "guardrail_check"])


def test_d9_codex_observe_off_subagent_resolve_and_preserved_invariants(tmp_path, monkeypatch):
    """D9: observe calls guardrail_check and auto-accepts; off auto-accepts without guardrail_check; serverRequest/resolved cancels subagent requests; unmarked parent turn and restricted/handoff/delegate keep native prompts."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    (env.codex_out() / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
    config = replace(env.config(), flotilla_id="board-session")
    host = FakeServe(
        config.serve_socket,
        reply=lambda _: {
            "code": 0,
            "message": json.dumps({"action": "observe", "rule": "destructive_command", "reason": "logged"}),
        },
    )
    events: list[dict] = []

    async def scenario():
        driver = CodexDriver(events.append)
        await driver.start(config)
        try:
            thread_id = codex_id(env, config.session_id)

            for mode, tid, cmd, request_id in (
                ("observe", "sub-obs-1", "git push --force", 401),
                ("off", "sub-off-1", "cat README.md", 402),
            ):
                driver.set_guardrails(mode)
                expected_checks = 1 if mode == "observe" else _guardrail_checks(host)
                events.clear()
                replies, q_evs = await _codex_approval(
                    env,
                    thread_id,
                    events,
                    {**CODEX_CHILD_COMMAND, "threadId": tid, "command": cmd},
                    request_id=request_id,
                )
                assert replies == [{"id": request_id, "result": {"decision": "accept"}}]
                assert q_evs == []
                assert _guardrail_checks(host) == expected_checks

            # 3. serverRequest/resolved with subagent threadId cancels matching open request cleanly
            host.reply = lambda _: {
                "code": 0,
                "message": json.dumps({"action": "ask", "rule": "destructive_command", "reason": "ask"}),
            }
            driver.set_guardrails("ask")
            events.clear()
            replies, q_evs = await _codex_approval(
                env,
                thread_id,
                events,
                {**CODEX_CHILD_COMMAND, "threadId": "sub-res-1", "command": "git push --force"},
                request_id=403,
            )
            assert len(q_evs) == 1
            open_qid = q_evs[0]["id"]
            await asyncio.to_thread(
                codex_op,
                env,
                thread_id,
                {
                    "op": "notify",
                    "method": "serverRequest/resolved",
                    "params": {"threadId": "sub-res-1", "requestId": 403},
                },
            )
            assert await _wait_async(
                lambda: any(e.get("type") == "question_closed" and e.get("id") == open_qid for e in events)
            )
            assert driver.open_questions() == []

            # 4. Active parent turn started with guardrails="off" switched mid-turn to "ask" preserves native approval without guardrail_check
            driver.set_guardrails("off")
            events.clear()
            await driver.send("Unmarked turn [hold]", [])
            assert await _wait_async(lambda: any(e.get("type") == "delta" for e in events))
            driver.set_guardrails("ask")
            before_unmarked = _guardrail_checks(host)
            events.clear()
            replies, q_evs = await _codex_approval(
                env,
                thread_id,
                events,
                {**CODEX_CHILD_COMMAND, "threadId": "__SELF__", "turnId": "__TURN__", "command": "echo hi"},
                request_id=404,
            )
            assert _guardrail_checks(host) == before_unmarked
            assert replies == [] and len(q_evs) == 1
            assert not q_evs[0]["questions"][0]["question"].startswith("Guardrail (")
        finally:
            await driver.stop()

        # 5. Restricted startup permissions / handoff / CodexDelegateClient still preserve native prompts
        for case in ("restricted", "handoff", "delegate"):
            ev2: list[dict] = []
            if case == "restricted":
                (env.codex_out() / "startup-permissions.json").write_text(
                    json.dumps({"approvalPolicy": "on-request", "sandbox": {"type": "dangerFullAccess"}})
                )
                drv = CodexDriver(ev2.append)
                drv.set_guardrails("ask")
                await drv.start(replace(env.config(), flotilla_id="board-session"))
                tid = codex_id(env, drv.config.session_id)
            elif case == "handoff":
                (env.codex_out() / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
                drv = CodexDriver(ev2.append)
                drv.set_guardrails("ask")
                await drv.start(replace(env.config(handoff=True), flotilla_id="board-session"))
                tid = codex_id(env, drv.config.session_id)
            else:
                (env.codex_out() / "startup-permissions.json").write_text(json.dumps(CODEX_FULL_STARTUP_PERMISSIONS))
                tids: list[str] = []
                drv = CodexDelegateClient(
                    transcript_path=env.state / "delegate-d9.jsonl",
                    emit=ev2.append,
                    cwd=config.cwd,
                    add_dirs=[],
                    role="worker",
                    access="full",
                    model=None,
                    system_prompt=None,
                    serve_socket=config.serve_socket,
                    caller_id="board-session",
                    run_id="d9-run",
                    on_session_id=lambda s, _m: tids.append(s),
                )
                drv.set_guardrails("ask")
                await drv.start_delegate_thread()
                [tid] = tids
            try:
                before_c = _guardrail_checks(host)
                req_id = 450 + ("restricted", "handoff", "delegate").index(case)
                replies, q_evs = await _codex_approval(env, tid, ev2, CODEX_CHILD_COMMAND, request_id=req_id)
                assert replies == [], (case, replies)
                qs = drv.open_questions() if case == "delegate" else q_evs
                assert [q["kind"] for q in qs] == ["permission"], (case, qs)
                assert _guardrail_checks(host) == before_c
            finally:
                if case == "delegate":
                    await drv.stop_run()
                else:
                    await drv.stop()

    try:
        asyncio.run(scenario())
    finally:
        host.close()


def _worker_and_sibling(base):
    """Create neighboring worktrees for shell path checks."""
    worker, sibling = base / "wt" / "worker", base / "wt" / "sibling"
    worker.mkdir(parents=True)
    sibling.mkdir(parents=True)
    return worker, sibling


def _bash(cwd, command, sibling=None, **options):
    """Evaluate a shell command from the worker's own directory."""
    siblings = (
        []
        if sibling is None
        else [
            {"id": "s1", "name": "worker", "cwd": str(cwd), "running": True},
            {"id": "s2", "name": sibling.name, "cwd": str(sibling), "running": True},
        ]
    )
    return guardrails.evaluate_tool_call(
        tool="Bash",
        tool_input={"command": command},
        cwd=str(cwd),
        caller_id="s1",
        caller_cwd=str(cwd),
        siblings=siblings,
        **options,
    )


def _check_shell_cases(worker, sibling, allowed, blocked, **options):
    """Check that unsafe paths match their precise rule and safe paths pass."""
    for cmd in allowed:
        match = _bash(worker, cmd, sibling, **options)
        assert match is None, (cmd, match)
    for cmd, expected_rule in blocked:
        match = _bash(worker, cmd, sibling, **options)
        assert match is not None and match.rule == expected_rule, (cmd, expected_rule, match)


def test_d10_symlink_unlink_allowed_and_traversal_still_blocked(tmp_path):
    """D10: unlinking/replacing/moving a symlink inside caller_cwd is allowed; traversing into or deleting sibling targets is still blocked."""
    worker = tmp_path / "wt" / "worker"
    sib = tmp_path / "repo" / "main"
    (worker / "frontend").mkdir(parents=True)
    (sib / "frontend" / "node_modules" / "pkg").mkdir(parents=True)
    (sib / "frontend" / "node_modules" / "pkg" / "index.js").write_text("export {};\n")
    (sib / "real.py").write_text("x = 1\n")
    (worker / "local.txt").write_text("local\n")

    os.symlink(sib / "frontend" / "node_modules", worker / "frontend" / "node_modules")
    os.symlink(sib, worker / "sib_link")

    # Allowed
    allowed_cmds = [
        "rm -f frontend/node_modules",
        "rm -rf frontend/node_modules",
        "rm -rf sib_link",
        "unlink frontend/node_modules",
        "rmdir frontend/node_modules",
        f"ln -sfn {sib}/frontend/node_modules frontend/node_modules",
        "mv frontend/node_modules frontend/node_modules.bak",
    ]

    # Still blocked with exact rule
    blocked_cases = [
        ("rm -f frontend/node_modules/pkg/index.js", "cross_worktree_write"),
        ("rm -rf frontend/node_modules/", "cross_worktree_write"),
        ("rm -rf sib_link/", "destructive_command"),
        (f"rm -f {sib}/real.py", "cross_worktree_write"),
        (f"rm -rf {sib}", "destructive_command"),
        ("rm -rf ../../repo/main", "destructive_command"),
        (f"ln -s /tmp/x {sib}/newlink", "cross_worktree_write"),
        ("mv local.txt frontend/node_modules", "cross_worktree_write"),
    ]
    _check_shell_cases(worker, sib, allowed_cmds, blocked_cases)


def test_d11_unexpanded_shell_var_allowed_and_home_or_sibling_prefix_blocked(tmp_path):
    """D11: writes/redirections/rm/git -C starting with unexpanded shell vars are not joined onto sibling cwd; $HOME/${HOME} and sibling-prefixed paths remain blocked."""
    worker, sib = _worker_and_sibling(tmp_path)
    allowed_cmds = [
        'work=$(mktemp -d /tmp/foo.XXXXXX); cd ../sibling; cat > "$work/read.py"',
        'cd ../sibling && echo hi >> "${out_dir}/log.txt"',
        'cd ../sibling && cat > "$(mktemp)"',
        "cd ../sibling && cat > $(mktemp)",
        "cd ../sibling && cat > `mktemp`",
        'cd ../sibling && touch "$work/a.txt" && rm -rf "$work"',
        'cd ../sibling && git -C "$other_repo" status',
    ]

    blocked_cases = [
        ("cd ../sibling && cat > read.py", "cross_worktree_write"),
        ('cat > "$HOME/sibling/file.py"', "cross_worktree_write"),
        ('cat > "${HOME}/sibling/file.py"', "cross_worktree_write"),
        ('rm -rf "$HOME"', "destructive_command"),
        ('rm -rf "${HOME}"', "destructive_command"),
        ('cat > ../sibling/"$file"', "cross_worktree_write"),
        (f'cat > {sib}/"$file"', "cross_worktree_write"),
    ]
    _check_shell_cases(worker, sib, allowed_cmds, blocked_cases, home_dir=str(worker.parent))


def _git_push(cmd, branch="main", remote_lookup=None):
    """Check a push from a non-temporary checkout."""
    return _bash("/home/user/project", cmd, branch_lookup=lambda _p: branch, remote_lookup=remote_lookup)


def test_d12_scratch_tmp_and_mktemp_git_push_allowed_for_protected_branch(tmp_path):
    """D12: git push to main/master/HEAD inside mktemp, /tmp (from non-/tmp caller), $TMPDIR, explicit /tmp remote, or repo with /tmp remote URL is allowed."""
    allowed_cmds = [
        'tmp=$(mktemp -d) && git init --bare "$tmp/remote.git" && git init "$tmp/work" && (cd "$tmp/work" && git push origin main)',
        'tmp=$(mktemp -d) && (cd "$tmp/work" && git push origin master)',
        'tmp=$(mktemp -d) && (cd "$tmp/work" && git push origin HEAD)',
        'tmp=$(mktemp -d) && (cd "$tmp/work" && git push)',
        'tmp="$(mktemp -d)" && (cd "$tmp/work" && git push origin main)',
        'tmp=`mktemp -d` && (cd "$tmp/work" && git push origin main)',
        'export tmp=$(mktemp -d) && (cd "$tmp/work" && git push origin main)',
        "cd /tmp/scratch-repo && git push origin main",
        "git -C /tmp/scratch-repo push origin main",
        'cd "$TMPDIR/scratch-repo" && git push origin main',
        'git -C "$TMPDIR/scratch-repo" push origin main',
        "git push /tmp/bare.git main",
        "git push file:///tmp/bare.git main",
    ]
    for cmd in allowed_cmds:
        m = _git_push(cmd)
        assert m is None, (cmd, m)

    # Configured origin remote pointing inside /tmp via remote_lookup
    m_lookup = _git_push("git push origin main", remote_lookup=lambda _cwd, _r: "/tmp/bare.git")
    assert m_lookup is None, m_lookup
    m_file_lookup = _git_push("git push origin main", remote_lookup=lambda _cwd, _r: "file:///tmp/bare.git")
    assert m_file_lookup is None, m_file_lookup

    # Real git repo with real `git init --bare` + `git remote add origin` under /tmp
    bare = tmp_path / "bare.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    subprocess.run(["git", "init", "-qb", "main", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
    m_real = _bash(work, "git push origin main")
    assert m_real is None, m_real


def test_d12_real_repo_non_tmp_mktemp_pytest_tmp_cwd_and_all_force_pushes_still_blocked(tmp_path):
    """D12: real repo pushes, post-subshell pushes, non-tmp mktemp, /tmp caller without /tmp remote, and ALL force/--all/--mirror pushes even inside /tmp or mktemp remain destructive_command."""
    blocked_cmds = [
        ("git push origin main", "feat"),
        ("git push origin feat:master", "feat"),
        ("git push origin HEAD", "main"),
        ("git push", "main"),
        # Exiting scratch subshell -> second push is outside subshell
        'tmp=$(mktemp -d) && (cd "$tmp" && git push origin main) && git push origin main',
        # Non-temp mktemp template
        'tmp=$(mktemp -d /home/user/project/sub.XXXXXX) && cd "$tmp" && git push origin main',
        # Force pushes & --all/--mirror EVEN inside /tmp or mktemp scratch
        'tmp=$(mktemp -d) && (cd "$tmp" && git push --force origin feat)',
        'tmp=$(mktemp -d) && (cd "$tmp" && git push -f)',
        'tmp=$(mktemp -d) && (cd "$tmp" && git push --force-with-lease)',
        'tmp=$(mktemp -d) && (cd "$tmp" && git push --force-if-includes)',
        'tmp=$(mktemp -d) && (cd "$tmp" && git push origin +main:main)',
        'tmp=$(mktemp -d) && (cd "$tmp" && git push --all)',
        'tmp=$(mktemp -d) && (cd "$tmp" && git push --mirror)',
        "cd /tmp/scratch && git push --force origin feat",
        "cd /tmp/scratch && git push -f",
        "cd /tmp/scratch && git push --all",
        "cd /tmp/scratch && git push --mirror",
    ]
    for item in blocked_cmds:
        cmd, br = item if isinstance(item, tuple) else (item, "feat")
        m = _git_push(cmd, branch=br, remote_lookup=lambda _cwd, _r: "git@github.com:org/repo.git")
        assert m is not None and m.rule == "destructive_command", (cmd, m)

    # Existing pytest tmp_path scenario: caller_cwd inside /tmp with NO mktemp/$TMPDIR var and NO /tmp remote URL -> still blocked
    repo_in_tmp = tmp_path / "repo_real"
    subprocess.run(["git", "init", "-qb", "main", str(repo_in_tmp)], check=True)
    subprocess.run(
        ["git", "-C", str(repo_in_tmp), "remote", "add", "origin", "git@github.com:org/repo.git"],
        check=True,
    )
    m_tmp_caller = _bash(repo_in_tmp, "git push origin main")
    assert m_tmp_caller is not None and m_tmp_caller.rule == "destructive_command", m_tmp_caller


_NAME_ST = st.from_regex(r"[a-z][a-z0-9_-]{1,8}", fullmatch=True)
_ACTION_ST = st.one_of(
    st.tuples(st.just("board_toggle"), st.booleans()),
    st.tuples(st.just("session_override"), st.sampled_from([None, True, False])),
    st.tuples(st.just("rename_worker"), _NAME_ST),
    st.tuples(st.just("rename_manager"), _NAME_ST),
    st.tuples(st.just("route"), st.text(alphabet="abcdef0123456789", min_size=3, max_size=8)),
    st.tuples(st.just("escalate"), st.text(alphabet="abcde ", min_size=1, max_size=16).filter(lambda s: s.strip())),
    st.tuples(st.just("resolve"), st.sampled_from(["manager", "user", "cancelled"])),
)


@given(actions=st.lists(_ACTION_ST, min_size=1, max_size=20))
def test_d13_property_approval_redirect_log_replay_and_rename_invariance(actions):
    """D13: fold(events) equals incremental EventLog, effective_redirect matches latest override/board setting, approval_view resolves latest renamed names, and resolved approvals close their routed_message_id."""
    tmp = Path(tempfile.mkdtemp(prefix="d13-prop-", dir="/tmp"))
    home: Path | None = None
    try:
        server, home = _make_server(
            tmp,
            [
                *_session_event("mgr0", M1, role="manager", sec=1),
                *_session_event("w0", W1, role="worker", sec=3),
            ],
            prefix="d13-s-",
        )
        cur_worker = "w0"
        cur_mgr = "mgr0"
        expected_board_flag = False
        expected_override: bool | None = None
        seq = 20
        msg_seq = 0
        da_seq = 0
        open_approvals: list[tuple[str, str]] = []  # (da_id, msg_id)

        for action in actions:
            seq += 1
            ts = f"2026-12-25T10:{seq // 60:02d}:{seq % 60:02d}.000Z"
            kind = action[0]
            if kind == "board_toggle":
                val = action[1]
                expected_board_flag = val
                server.log.append({"type": "setting", "key": "redirect_approvals_to_manager", "value": val, "ts": ts})
            elif kind == "session_override":
                val = action[1]
                expected_override = val
                server.log.append(
                    {
                        "type": "session_approval_redirect_settings",
                        "session": W1,
                        "redirect_approvals_to_manager": val,
                        "ts": ts,
                    }
                )
            elif kind == "rename_worker":
                new_name = f"w-{action[1]}"
                if new_name != cur_worker and new_name != cur_mgr:
                    server.log.append({"type": "session_rename", "old": cur_worker, "new": new_name, "ts": ts})
                    cur_worker = new_name
            elif kind == "rename_manager":
                new_name = f"m-{action[1]}"
                if new_name != cur_mgr and new_name != cur_worker:
                    server.log.append({"type": "session_rename", "old": cur_mgr, "new": new_name, "ts": ts})
                    cur_mgr = new_name
            elif kind == "route":
                da_seq += 1
                msg_seq += 1
                da_id = f"da{da_seq}"
                mid = f"m{msg_seq}"
                qid = f"q-{da_seq}-{action[1]}"
                server.log.append(_ask_event(ts, da_seq, cur_worker, cur_mgr))
                server.log.append(
                    _routed_event(_perm_question(qid), ts, number=da_seq, manager=cur_mgr, text=f"Allow {qid}?")
                )
                open_approvals.append((da_id, mid))
            elif kind == "escalate" and open_approvals:
                da_id, mid = open_approvals[0]
                if server.log.board["driver_approvals"][da_id].get("escalated_ts") is None:
                    server.log.append(
                        {
                            "type": "driver_approval_escalated",
                            "id": da_id,
                            "from_manager": M1,
                            "reason": action[1].strip(),
                            "ts": ts,
                        }
                    )
                    if mid not in server.log.board["closed_messages"]:
                        server.log.append({"type": "message_closed", "id": mid, "by": "manager", "ts": ts})
            elif kind == "resolve" and open_approvals:
                da_id, mid = open_approvals.pop(0)
                mode = action[1]
                if mid not in server.log.board["closed_messages"]:
                    close_by = "manager" if mode == "manager" else ("user" if mode == "user" else "flotilla")
                    server.log.append({"type": "message_closed", "id": mid, "by": close_by, "ts": ts})
                server.log.append(
                    {
                        "type": "driver_approval_resolved",
                        "id": da_id,
                        "reason": "cancelled" if mode == "cancelled" else "answered",
                        "answer": None if mode == "cancelled" else "Allow",
                        "decision_kind": None if mode == "cancelled" else "allow_once",
                        "answered_via": None if mode == "cancelled" else mode,
                        "answered_by": M1 if mode == "manager" else None,
                        "answered_by_name": cur_mgr if mode == "manager" else None,
                        "ts": ts,
                    }
                )

            # Invariant 1: fold(events) equals incremental EventLog state
            replayed = fold([dict(e) for e in server.log.events])
            assert replayed["settings"] == server.log.board["settings"]
            assert replayed["driver_approvals"] == server.log.board["driver_approvals"]
            assert replayed["closed_messages"] == server.log.board["closed_messages"]
            assert (
                replayed["sessions"][cur_worker]["redirect_approvals_to_manager"]
                == server.log.board["sessions"][cur_worker]["redirect_approvals_to_manager"]
            )

            # Invariant 2: effective_redirect matches latest override if non-None else latest board setting
            expected_eff = expected_override if expected_override is not None else expected_board_flag
            assert (
                approvals.effective_redirect(server.log.board, server.log.board["sessions"][cur_worker]) is expected_eff
            )

            # Invariant 3 & 4: approval_view resolves latest names; resolved approvals have resolved_ts and closed message
            for da in server.log.board["driver_approvals"].values():
                view = approvals.approval_view(server, da)
                assert view["session"] == cur_worker
                assert view["routed_to"] == cur_mgr
                if da.get("answered_by") == M1:
                    assert view["answered_by"] == cur_mgr
                if da.get("resolution_reason") is not None:
                    assert da.get("resolved_ts") is not None
                    assert da["routed_message_id"] in server.log.board["closed_messages"]
    finally:
        if home is not None:
            shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


@given(
    link_name=st.from_regex(r"[a-z][a-z0-9_-]{0,12}", fullmatch=True),
    child_name=st.from_regex(r"[a-z][a-z0-9_-]{1,10}", fullmatch=True),
)
def test_d14_property_symlink_unlink_allowed_and_child_delete_blocked(link_name, child_name):
    """D14: unlinking an arbitrary relative symlink in caller_cwd pointing to a sibling returns None, while deleting a child through it returns cross_worktree_write."""
    base = Path(tempfile.mkdtemp(prefix="d14-sym-", dir="/tmp"))
    try:
        worker, sib = _worker_and_sibling(base)
        (sib / child_name).write_text("data\n")
        os.symlink(sib, worker / link_name)

        for cmd in (f"rm -f {link_name}", f"rm -rf {link_name}", f"unlink {link_name}"):
            m = _bash(worker, cmd, sib)
            assert m is None, (cmd, m)

        m_child = _bash(worker, f"rm -f {link_name}/{child_name}", sib)
        assert m_child is not None and m_child.rule == "cross_worktree_write", (link_name, child_name, m_child)
    finally:
        shutil.rmtree(base, ignore_errors=True)


@given(
    var_name=st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,12}", fullmatch=True).filter(lambda v: v != "HOME"),
)
def test_d14_property_unexpanded_shell_var_in_sibling_returns_none(var_name):
    """D14: for any non-HOME POSIX variable name, cd <sibling> && cat > "$<var>/out.txt" returns None."""
    base = Path(tempfile.mkdtemp(prefix="d14-var-", dir="/tmp"))
    try:
        worker, sib = _worker_and_sibling(base)
        m = _bash(worker, f'cd {sib} && cat > "${var_name}/out.txt"', sib)
        assert m is None, (var_name, m)
    finally:
        shutil.rmtree(base, ignore_errors=True)


@given(
    branch=st.from_regex(r"[a-z][a-z0-9_/-]{0,16}", fullmatch=True).filter(
        lambda b: "//" not in b and not b.endswith("/")
    ),
    flag=st.sampled_from(["-f", "--force", "--force-with-lease", "--force-if-includes", "--all", "--mirror"]),
)
def test_d14_property_mktemp_force_push_always_blocked(branch, flag):
    """D14: tmp=$(mktemp -d) && (cd "$tmp" && git push <flag> origin <branch>) ALWAYS returns destructive_command."""
    cmd = f'tmp=$(mktemp -d) && (cd "$tmp" && git push {flag} origin {branch})'
    m = _bash("/home/user/project", cmd, branch_lookup=lambda _p: "feat")
    assert m is not None and m.rule == "destructive_command", (cmd, m)
