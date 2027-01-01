"""Tests for specs/backend-ops-wave2.md (D1-D4): Codex force-push via Flotilla Guardrails Ask."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from codex_fake import (
    client_replies as codex_client_replies,
    codex_id,
    codex_op,
    install_codex_fake,
    observations as codex_observations,
    release as codex_release,
    requests as codex_requests,
)
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import events_of, post, start
from sdk_fixtures import sdk_new
from telegram_fixtures import buttons
from test_codex_steer_visibility import CodexDriverEnv
from test_live_link_connect import make_config
from test_telegram import (
    CHAT,
    TG_WAIT,
    delivered_id,
    link,
    saved_card,
    start_tg,
    tg,  # noqa: F401
    wait_sent,
)

from flotilla.safety import guardrails
from flotilla import log, server as server_mod
from flotilla.drivers.base import Driver, SessionConfig
from flotilla.drivers.codex import (
    CodexDelegateClient,
    CodexDriver,
    codex_disable_hooks_args,
    codex_guard_deny_hook_keys,
)
from flotilla.runner import Runner

GUARD_DENY_CMD = 'g="$HOME/workspace-rules/hooks/guard.py"; [ ! -f "$g" ] || python3 -I "$g" --deny'


def _write_codex_hooks(codex_home: Path, *, include_guard_deny: bool = True, extra_guard_deny: bool = False) -> Path:
    """Write an isolated $CODEX_HOME/hooks.json matching the spec's shared setup."""
    codex_home.mkdir(parents=True, exist_ok=True)
    pre_tool_use: list[dict] = []
    if include_guard_deny:
        pre_tool_use.append(
            {
                "matcher": "Bash",
                "hooks": [
                    {"type": "command", "command": GUARD_DENY_CMD},
                    {"type": "command", "command": "echo unrelated-pre-hook"},
                ],
            }
        )
    else:
        pre_tool_use.append(
            {
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": "echo unrelated-pre-hook"}],
            }
        )
    if extra_guard_deny:
        pre_tool_use.append(
            {
                "matcher": "Bash",
                "hooks": [
                    {"type": "command", "command": "python3 /opt/hooks/guard.py --agy"},
                    {"type": "prompt", "command": "python3 /opt/hooks/guard.py --deny"},
                    {"type": "command", "command": "python3 /opt/hooks/guard.py --deny"},
                ],
            }
        )
    doc = {
        "hooks": {
            "SessionStart": [
                {
                    "hooks": [
                        {"type": "command", "command": "cat decision_log.md"},
                    ]
                }
            ],
            "PreToolUse": pre_tool_use,
        }
    }
    hooks_path = codex_home / "hooks.json"
    hooks_path.write_text(json.dumps(doc, indent=2) + "\n")
    return hooks_path


def _parsed_c_configs(argv: list[str]) -> dict:
    """Parse all -c/--config TOML assignments from a codex app-server argv list."""
    assignments = [argv[i + 1] for i, arg in enumerate(argv) if arg in ("-c", "--config") and i + 1 < len(argv)]
    return tomllib.loads("\n".join(assignments)) if assignments else {}


async def _wait_async(predicate, timeout: float = 5.0, interval: float = 0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        val = predicate()
        if val:
            return val
        await asyncio.sleep(interval)
    return predicate()


# ---- D1: Hook discovery and selective disable args


def test_d1_codex_guard_deny_hook_keys_discovers_only_pre_tool_use_guard_deny(tmp_path, monkeypatch):
    """D1: codex_guard_deny_hook_keys returns exact keys for PreToolUse command hooks invoking guard.py --deny only."""
    codex_home = tmp_path / ".codex"
    hooks_path = _write_codex_hooks(codex_home, include_guard_deny=True, extra_guard_deny=True)
    abs_hooks = str(hooks_path.resolve())

    keys = codex_guard_deny_hook_keys(codex_home)
    assert keys == [
        f"{abs_hooks}:pre_tool_use:0:0",
        f"{abs_hooks}:pre_tool_use:1:2",
    ]

    # When codex_home is None, falls back to $CODEX_HOME
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert codex_guard_deny_hook_keys() == keys


def test_d1_codex_guard_deny_hook_keys_handles_missing_invalid_and_unreadable(tmp_path):
    """D1: missing, malformed, wrong-type, or unreadable hooks.json returns []."""
    # Missing file
    missing_home = tmp_path / "missing"
    missing_home.mkdir()
    assert codex_guard_deny_hook_keys(missing_home) == []

    # Invalid JSON
    invalid_home = tmp_path / "invalid"
    invalid_home.mkdir()
    (invalid_home / "hooks.json").write_text("{not valid json")
    assert codex_guard_deny_hook_keys(invalid_home) == []

    # Wrong JSON structure (non-dict top level / non-dict hooks)
    wrong_home = tmp_path / "wrong"
    wrong_home.mkdir()
    (wrong_home / "hooks.json").write_text('["not", "a", "dict"]')
    assert codex_guard_deny_hook_keys(wrong_home) == []
    (wrong_home / "hooks.json").write_text(json.dumps({"hooks": "not-a-dict"}))
    assert codex_guard_deny_hook_keys(wrong_home) == []

    # Unreadable path (directory where file expected -> IsADirectoryError even under root)
    dir_home = tmp_path / "isdir"
    (dir_home / "hooks.json").mkdir(parents=True)
    assert codex_guard_deny_hook_keys(dir_home) == []

    # Permission-denied file when not root
    if os.geteuid() != 0:
        unreadable_home = tmp_path / "unreadable"
        hooks_path = _write_codex_hooks(unreadable_home)
        hooks_path.chmod(0o000)
        try:
            assert codex_guard_deny_hook_keys(unreadable_home) == []
        finally:
            hooks_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    # No matching guard.py --deny hooks -> []
    nomatch_home = tmp_path / "nomatch"
    _write_codex_hooks(nomatch_home, include_guard_deny=False, extra_guard_deny=False)
    assert codex_guard_deny_hook_keys(nomatch_home) == []


def test_d1_codex_disable_hooks_args_empty_and_valid_toml():
    """D1: codex_disable_hooks_args returns [] for empty keys and valid TOML 1.0 -c hooks.state for non-empty keys."""
    assert codex_disable_hooks_args([]) == []

    k1 = "/tmp/isolated/.codex/hooks.json:pre_tool_use:0:0"
    k2 = "/tmp/isolated/.codex/hooks.json:pre_tool_use:1:2"

    single = codex_disable_hooks_args([k1])
    assert len(single) == 2 and single[0] == "-c", single
    assert single[1].startswith("hooks.state = {"), single[1]
    assert tomllib.loads(single[1]) == {"hooks": {"state": {k1: {"enabled": False}}}}

    multi = codex_disable_hooks_args([k1, k2])
    assert len(multi) == 2 and multi[0] == "-c", multi
    assert multi[1].startswith("hooks.state = {"), multi[1]
    assert tomllib.loads(multi[1]) == {
        "hooks": {"state": {k1: {"enabled": False}, k2: {"enabled": False}}},
    }


# ---- D2: Launch-time Ask mode disables guard.py --deny only for main Codex sessions


def test_d2_server_env_and_runner_init_guardrails(tmp_path, monkeypatch):
    """D2: SERVE_ONLY_ENV strips FLOTILLA_GUARDRAILS in session_env; runner_env sets effective_mode; Runner.__init__ applies it before driver.start()."""
    assert "FLOTILLA_GUARDRAILS" in server_mod.SERVE_ONLY_ENV

    monkeypatch.setenv("FLOTILLA_GUARDRAILS", "ask")
    senv = server_mod.session_env()
    assert "FLOTILLA_GUARDRAILS" not in senv

    # runner_env sets FLOTILLA_GUARDRAILS to guardrails.effective_mode(board, session)
    board = log.empty_board()
    board["settings"]["guardrails"] = "ask"
    sess_inherit = {"id": "s1", "name": "c1", "dir": str(tmp_path), "guardrails": None}
    env_ask = server_mod.runner_env(board, "c1", "s1", "codex", sess_inherit)
    assert env_ask["FLOTILLA_GUARDRAILS"] == guardrails.effective_mode(board, sess_inherit) == "ask"

    sess_obs = {"id": "s2", "name": "c2", "dir": str(tmp_path), "guardrails": "observe"}
    env_obs = server_mod.runner_env(board, "c2", "s2", "codex", sess_obs)
    assert env_obs["FLOTILLA_GUARDRAILS"] == guardrails.effective_mode(board, sess_obs) == "observe"

    board["settings"]["guardrails"] = "off"
    env_off = server_mod.runner_env(board, "c1", "s1", "codex", sess_inherit)
    assert env_off["FLOTILLA_GUARDRAILS"] == "off"

    # Runner.__init__ calls driver.set_guardrails(initial) for valid modes before start()
    seen_calls: list[str] = []

    class _RecordingDriver(Driver):
        name = "stub"
        CAPABILITIES = {}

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
            pass

        def open_questions(self):
            return []

        async def stop_subagent(self, agent_id):
            pass

        async def subagent_send(self, agent_id, text):
            pass

        def set_guardrails(self, mode: str) -> None:
            seen_calls.append(mode)

    cfg = make_config(tmp_path)
    scfg = SessionConfig(session_id="sid-1", cwd=str(tmp_path), serve_socket=cfg.state / "flotilla.sock")

    monkeypatch.setenv("FLOTILLA_GUARDRAILS", "ask")
    seen_calls.clear()
    Runner(cfg, _RecordingDriver, scfg)
    assert seen_calls == ["ask"]

    monkeypatch.setenv("FLOTILLA_GUARDRAILS", "observe")
    seen_calls.clear()
    Runner(cfg, _RecordingDriver, scfg)
    assert seen_calls == ["observe"]

    monkeypatch.setenv("FLOTILLA_GUARDRAILS", "invalid-mode")
    seen_calls.clear()
    Runner(cfg, _RecordingDriver, scfg)
    assert seen_calls == []


def test_d2_codex_driver_launch_disables_guard_only_for_main_ask_session(tmp_path, monkeypatch):
    """D2: CodexDriver.start() passes -c hooks.state only for normal main Ask sessions, leaves hooks.json/config.toml untouched, and omits it for off/observe/handoff/delegate."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    hooks_path = _write_codex_hooks(env.codex_home, include_guard_deny=True)
    config_toml = env.codex_home / "config.toml"
    config_toml.write_text('model = "codex-test"\n')
    hooks_before = hooks_path.read_bytes()
    config_before = config_toml.read_bytes()
    expected_key = f"{hooks_path.resolve()}:pre_tool_use:0:0"

    async def scenario():
        # 1. Main session in ask mode -> passes -c hooks.state disabling expected_key
        drv_ask = CodexDriver(lambda _: None)
        drv_ask.set_guardrails("ask")
        await drv_ask.start(env.config(str(uuid.uuid4())))
        await drv_ask.stop()

        # 2. Main session in off mode -> no hooks.state
        drv_off = CodexDriver(lambda _: None)
        drv_off.set_guardrails("off")
        await drv_off.start(env.config(str(uuid.uuid4())))
        await drv_off.stop()

        # 3. Main session in observe mode -> no hooks.state
        drv_obs = CodexDriver(lambda _: None)
        drv_obs.set_guardrails("observe")
        await drv_obs.start(env.config(str(uuid.uuid4())))
        await drv_obs.stop()

        # 4. Handoff session even in ask mode -> no hooks.state
        drv_handoff = CodexDriver(lambda _: None)
        drv_handoff.set_guardrails("ask")
        await drv_handoff.start(env.config(str(uuid.uuid4()), handoff=True))
        await drv_handoff.stop()

        # 5. CodexDelegateClient even with FLOTILLA_GUARDRAILS=ask -> no hooks.state
        monkeypatch.setenv("FLOTILLA_GUARDRAILS", "ask")
        delegate = CodexDelegateClient(
            transcript_path=env.state / "delegate.jsonl",
            emit=lambda _: None,
            cwd=str(env.cwd),
            add_dirs=[],
            role="worker",
            access="full",
            model=None,
            system_prompt=None,
            serve_socket=env.state / "flotilla.sock",
            caller_id="caller-1",
            run_id="run-1",
        )
        delegate.set_guardrails("ask")
        await delegate.start_delegate_thread()
        await delegate.stop_run()

    asyncio.run(scenario())

    starts = codex_observations(env, "app-server-starts")
    assert len(starts) == 5, starts

    cfg_ask = _parsed_c_configs(starts[0]["argv"])
    assert cfg_ask.get("hooks", {}).get("state") == {expected_key: {"enabled": False}}, starts[0]["argv"]

    for label, entry in zip(("off", "observe", "handoff", "delegate"), starts[1:]):
        parsed = _parsed_c_configs(entry["argv"])
        assert "state" not in parsed.get("hooks", {}), (label, entry["argv"])

    # Neither hooks.json nor config.toml was modified on disk
    assert hooks_path.read_bytes() == hooks_before
    assert config_toml.read_bytes() == config_before


# ---- D3: Force push prompts on Board & Telegram (Allow executes / Deny blocks) + fail-closed


@needs_screen
def test_d3_codex_force_push_prompts_board_and_telegram_allow_and_deny(tg, monkeypatch, tmp_path):
    """D3: Codex Ask mode launches with -c hooks.state, prompts on Board & Telegram for force-push and push-to-main, Allow -> accept, Deny -> decline."""
    install_codex_fake(tg)
    codex_home = tg.user_home / ".codex"
    hooks_path = _write_codex_hooks(codex_home, include_guard_deny=True)
    expected_key = f"{hooks_path.resolve()}:pre_tool_use:0:0"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    tg.state.mkdir(mode=0o700, exist_ok=True)
    tg.state.chmod(0o700)

    start_tg(tg, CODEX_HOME=str(codex_home))
    link(tg)
    assert post(tg, "/api/settings", {"guardrails": "ask"})[0] == 200

    work = tmp_path / "work"
    work.mkdir()
    name, sid = sdk_new(tg, "--driver", "codex", "--dir", str(work))
    tid = codex_id(tg, sid)

    # Launch-time Ask mode already passed -c hooks.state without needing a reconnect
    starts = codex_observations(tg, "app-server-starts")
    assert len(starts) == 1, starts
    assert _parsed_c_configs(starts[0]["argv"]).get("hooks", {}).get("state") == {
        expected_key: {"enabled": False}
    }

    assert post(tg, f"/api/sessions/{name}/send", {"text": "push work [hold]"})[0] == 200
    assert wait_for(lambda: len(codex_requests(tg, "turn/start", tid)) == 1, 10, 0.05)

    # 1. git push --force origin feat -> prompts on Board & Telegram; tapping Allow on Telegram -> accept
    before_tg = len(tg.telegram.sent(CHAT))
    before_allow = len(tg.telegram.delivered)
    codex_op(
        tg,
        tid,
        {
            "op": "server_request",
            "id": "req-force-allow",
            "method": "item/commandExecution/requestApproval",
            "params": {
                "threadId": "__SELF__",
                "turnId": "__TURN__",
                "itemId": "cmd-force-allow",
                "command": "git push --force origin feat",
                "cwd": str(work),
            },
        },
    )
    q_allow = wait_for(
        lambda: next(
            (
                e
                for e in events_of(tg, "user_alert")
                if e.get("kind") == "question" and (e.get("data") or {}).get("tool_use_id") == "cmd-force-allow"
            ),
            None,
        ),
        10,
        0.05,
    )
    assert q_allow is not None
    assert q_allow["data"]["kind"] == "permission"
    assert "destructive_command" in q_allow["data"]["questions"][0]["question"]

    [tg_allow_call] = wait_sent(tg.telegram, lambda t: "git push --force origin feat" in t, timeout=TG_WAIT, after=before_tg)
    assert tg_allow_call["params"]["message_thread_id"] == 202
    allow_btns = dict(buttons(tg_allow_call))
    assert "Allow" in allow_btns and "Deny" in allow_btns, allow_btns
    allow_mid = delivered_id(tg.telegram, lambda t: "git push --force origin feat" in t, after=before_allow)
    saved_card(tg, allow_mid)
    tg.telegram.press(CHAT, allow_mid, allow_btns["Allow"])

    rep_allow = wait_for(lambda: codex_client_replies(tg, req_id="req-force-allow"), 10, 0.05)
    assert rep_allow and rep_allow[-1]["result"] == {"decision": "accept"}, rep_allow

    # 2. git push origin main -> prompts on Board & Telegram; Deny -> decline
    before_tg2 = len(tg.telegram.sent(CHAT))
    before_deny = len(tg.telegram.delivered)
    codex_op(
        tg,
        tid,
        {
            "op": "server_request",
            "id": "req-main-deny",
            "method": "item/commandExecution/requestApproval",
            "params": {
                "threadId": "__SELF__",
                "turnId": "__TURN__",
                "itemId": "cmd-main-deny",
                "command": "git push origin main",
                "cwd": str(work),
            },
        },
    )
    q_deny = wait_for(
        lambda: next(
            (
                e
                for e in events_of(tg, "user_alert")
                if e.get("kind") == "question" and (e.get("data") or {}).get("tool_use_id") == "cmd-main-deny"
            ),
            None,
        ),
        10,
        0.05,
    )
    assert q_deny is not None
    assert q_deny["data"]["kind"] == "permission"
    [tg_deny_call] = wait_sent(tg.telegram, lambda t: "git push origin main" in t, timeout=TG_WAIT, after=before_tg2)
    assert tg_deny_call["params"]["message_thread_id"] == 202
    deny_btns = dict(buttons(tg_deny_call))
    assert "Allow" in deny_btns and "Deny" in deny_btns, deny_btns
    deny_mid = delivered_id(tg.telegram, lambda t: "git push origin main" in t, after=before_deny)
    saved_card(tg, deny_mid)
    tg.telegram.press(CHAT, deny_mid, deny_btns["Deny"])

    rep_deny = wait_for(lambda: codex_client_replies(tg, req_id="req-main-deny"), 10, 0.05)
    assert rep_deny and rep_deny[-1]["result"] == {"decision": "decline"}, rep_deny

    codex_release(tg, tid)
    assert wait_for(lambda: tg.board()["sessions"][name]["status"] == "idle", 10, 0.05)


def test_d3_codex_fail_closed_when_guard_hook_disabled_and_serve_unreachable(tmp_path, monkeypatch):
    """D3: when guard.py --deny was disabled and serve socket is unreachable, Bash approval fails closed with manual permission prompt instead of auto-accepting."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    _write_codex_hooks(env.codex_home, include_guard_deny=True)
    sid = str(uuid.uuid4())
    # Point serve_socket inside env.state where no serve is listening
    dead_sock = env.state / "no-serve.sock"

    async def scenario():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        drv.set_guardrails("ask")
        cfg = SessionConfig(
            session_id=sid,
            cwd=str(env.cwd),
            serve_socket=dead_sock,
        )
        await drv.start(cfg)
        try:
            tid = codex_id(env, sid)
            await drv.send("hold turn [hold]", [])
            assert await _wait_async(lambda: len(codex_requests(env, "turn/start", tid)) == 1)

            # Request approval while serve socket is unreachable -> must NOT auto-accept
            codex_op(
                env,
                tid,
                {
                    "op": "server_request",
                    "id": "req-fail-closed-deny",
                    "method": "item/commandExecution/requestApproval",
                    "params": {
                        "threadId": "__SELF__",
                        "turnId": "__TURN__",
                        "itemId": "cmd-fc-1",
                        "command": "git push --force origin feat",
                        "cwd": str(env.cwd),
                    },
                },
            )
            q_ev = await _wait_async(
                lambda: next(
                    (e for e in events if e.get("type") == "question" and e.get("tool_use_id") == "cmd-fc-1"),
                    None,
                ),
                timeout=8.0,
            )
            assert q_ev is not None, f"expected manual permission prompt, got events={events}"
            assert q_ev["kind"] == "permission"
            qtext = q_ev["questions"][0]["question"]
            assert "Guardrail (unavailable):" in qtext, qtext
            assert [o["label"] for o in q_ev["questions"][0]["options"]] == ["Allow", "Deny"]
            # Still no automatic reply sent to Codex before user answers
            assert codex_client_replies(env, req_id="req-fail-closed-deny") == []

            # Answering Deny replies decline
            await drv.answer(q_ev["id"], {qtext: "Deny"})
            rep_deny = await _wait_async(lambda: codex_client_replies(env, req_id="req-fail-closed-deny"))
            assert rep_deny and rep_deny[-1]["result"] == {"decision": "decline"}, rep_deny

            # Second request: answering Allow replies accept
            codex_op(
                env,
                tid,
                {
                    "op": "server_request",
                    "id": "req-fail-closed-allow",
                    "method": "item/commandExecution/requestApproval",
                    "params": {
                        "threadId": "__SELF__",
                        "turnId": "__TURN__",
                        "itemId": "cmd-fc-2",
                        "command": "git push origin main",
                        "cwd": str(env.cwd),
                    },
                },
            )
            q_ev2 = await _wait_async(
                lambda: next(
                    (e for e in events if e.get("type") == "question" and e.get("tool_use_id") == "cmd-fc-2"),
                    None,
                ),
                timeout=8.0,
            )
            assert q_ev2 is not None
            qtext2 = q_ev2["questions"][0]["question"]
            assert "Guardrail (unavailable):" in qtext2, qtext2
            await drv.answer(q_ev2["id"], {qtext2: "Allow"})
            rep_allow = await _wait_async(lambda: codex_client_replies(env, req_id="req-fail-closed-allow"))
            assert rep_allow and rep_allow[-1]["result"] == {"decision": "accept"}, rep_allow

            codex_release(env, tid)
            await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
        finally:
            await drv.stop()

    asyncio.run(scenario())


# ---- D4: Runtime mode toggle off/observe <-> ask


def test_d4_runtime_toggle_reconnects_on_same_thread_when_guard_hook_exists(tmp_path, monkeypatch):
    """D4: toggling off/observe -> ask -> observe/off reconnects app-server on same thread_id with/without -c hooks.state."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    hooks_path = _write_codex_hooks(env.codex_home, include_guard_deny=True)
    expected_key = f"{hooks_path.resolve()}:pre_tool_use:0:0"
    sid = str(uuid.uuid4())

    async def scenario():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        drv.set_guardrails("off")
        await drv.start(env.config(sid))
        try:
            tid = codex_id(env, sid)

            # Turn 1 in "off" -> initial start has NO hooks.state
            await drv.send("turn 1 off", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
            starts_1 = codex_observations(env, "app-server-starts")
            assert len(starts_1) == 1
            assert "state" not in _parsed_c_configs(starts_1[0]["argv"]).get("hooks", {})

            # Switch off -> observe: still no disable needed -> no reconnect
            events.clear()
            drv.set_guardrails("observe")
            await drv.send("turn 2 observe", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
            assert len(codex_observations(env, "app-server-starts")) == 1

            # Switch observe -> ask: next turn reconnects with -c hooks.state on same thread_id
            events.clear()
            drv.set_guardrails("ask")
            await drv.send("turn 3 ask", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
            starts_3 = codex_observations(env, "app-server-starts")
            assert len(starts_3) == 2, starts_3
            assert _parsed_c_configs(starts_3[1]["argv"]).get("hooks", {}).get("state") == {
                expected_key: {"enabled": False}
            }
            resumes = codex_requests(env, "thread/resume", tid)
            assert len(resumes) >= 1
            assert codex_id(env, sid) == tid

            # Switch ask -> observe: next turn reconnects WITHOUT -c hooks.state on same thread_id
            events.clear()
            drv.set_guardrails("observe")
            await drv.send("turn 4 back to observe", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
            starts_4 = codex_observations(env, "app-server-starts")
            assert len(starts_4) == 3, starts_4
            assert "state" not in _parsed_c_configs(starts_4[2]["argv"]).get("hooks", {})
            assert len(codex_requests(env, "thread/resume", tid)) >= 2
            assert codex_id(env, sid) == tid
        finally:
            await drv.stop()

    asyncio.run(scenario())


def test_d4_runtime_toggle_does_not_reconnect_when_no_guard_hook_exists(tmp_path, monkeypatch):
    """D4: when no guard.py --deny hook exists in hooks.json, toggling guardrails_mode does not reconnect app-server."""
    env = CodexDriverEnv(tmp_path, monkeypatch)
    _write_codex_hooks(env.codex_home, include_guard_deny=False)
    sid = str(uuid.uuid4())

    async def scenario():
        events: list[dict] = []
        drv = CodexDriver(events.append)
        drv.set_guardrails("off")
        await drv.start(env.config(sid))
        try:
            await drv.send("turn 1", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))

            events.clear()
            drv.set_guardrails("ask")
            await drv.send("turn 2", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))

            events.clear()
            drv.set_guardrails("off")
            await drv.send("turn 3", [])
            assert await _wait_async(lambda: any(e.get("type") == "status" and e.get("busy") is False for e in events))
        finally:
            await drv.stop()

    asyncio.run(scenario())

    starts = codex_observations(env, "app-server-starts")
    assert len(starts) == 1, starts
    assert codex_requests(env, "thread/resume") == []
