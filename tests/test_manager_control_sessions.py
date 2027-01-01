"""Tests for specs/manager-control-and-reload-prompts.md (D1-D8 & D12 policy fold):
manager_control_sessions board/per-manager policy, session-control MCP tools,
managed-scope & legacy-screen enforcement, On-mode execution & audit trail,
Ask-mode approvals (Board/Bell/Chat/Telegram) & crash recovery, frontend wiring,
prompt wording, and Hypothesis fold property.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import inproc_fixtures
import mcp_fixtures
import pytest
from acp_fake import acp_inbox, install_acp_fake
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import cli, events_of, held_turn, post, start, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import alert_lines, mcp_session, refusal, stable_id
from night_helpers import edge, no_default_edges
from node_runner import run_node_eval
from sdk_fixtures import starts
from test_night_contract import assert_ask_user_only_contract, assert_contract_prefix
from test_r3_mcp import MANAGER_ACTION_TOOLS, MANAGER_CONTROL_TOOLS
from test_safe_clear import screen_session
from _server_fixtures import (
    tg as tg,
    start_linked,
    start_manager,
    manager_card,
    press_manager_card,
    manager_pending as pending,
    policy,
    manager,
    tool_call,
    decide,
    terminal,
    outcome_notice,
)
from test_ui_polish import (
    CHAT_TAB_TSX,
    FRONTEND,
    NODE_LOADER,
    SESSION_SETTINGS_DIALOG_TSX,
    SETTINGS_PAGE_TSX,
    SRC,
    needs_node,
)

from flotilla import log
from flotilla.drivers.claude import peer_block
from flotilla.coordination.graph import save_edges
from flotilla.coordination.tools import tools_for

inproc = inproc_fixtures.inproc
mc = mcp_fixtures.mc


CONTROL = "manager_control_sessions"
START = "manager_start_session"
PEERS = "manager_edit_peers"
CONTROL_ROUTE = "manager-control-sessions-settings"

SETTINGS_MODEL_TS = SRC / "entities" / "settings" / "model.ts"
SESSIONS_MODEL_TS = SRC / "entities" / "sessions" / "model.ts"
NOTIFY_MODEL_TS = SRC / "entities" / "notify" / "model.ts"
MANAGER_APPROVAL_TSX = SRC / "entities" / "notify" / "ManagerApproval.tsx"
NOTIFY_DRAWER_TSX = SRC / "entities" / "notify" / "NotifyDrawer.tsx"
MOCK_TS = FRONTEND / "dev" / "mock.ts"


# ---- Helpers


def override_control(board, mode: str | None, name: str = "creator") -> tuple[int, dict]:
    """Set or clear a manager's per-session manager_control_sessions override."""
    return post(board, f"/api/sessions/{name}/{CONTROL_ROUTE}", {CONTROL: mode})


def sample_args(target: str) -> dict[str, dict]:
    """Return minimal syntactically valid arguments for each of the control tools."""
    return {
        "compact_session": {"name": target, "mode": "compact"},
        "reload_session": {"name": target},
        "stop_session": {"name": target},
        "resume_session": {"name": target},
        "interrupt_session": {"name": target},
        "set_session_model_effort": {"name": target, "model": "sonnet"},
        "set_session_guardrails": {"name": target, "mode": "ask"},
        "set_session_summary": {"name": target, "summary": "Updated summary"},
        "rename_session": {"name": target, "new_name": f"{target}-ren"},
    }


def _run_node(body: str, args: dict | None = None):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + NODE_LOADER
        + "\n(async () => {\n"
        + body
        + "\n})().catch((e) => { console.error(e); process.exit(1); });\n"
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# =============================================================================
# D1: Board manager_control_sessions setting & replay
# =============================================================================


def test_d1_board_setting_defaults_partial_update_validation_and_replay(inproc):
    """D1: GET/POST /api/settings defaults manager_control_sessions to 'off', preserves across
    partial updates, rejects invalid values with 422, replays across restart, and supports ?at=."""
    assert log.DEFAULT_SETTINGS[CONTROL] == "off"
    assert log.empty_board()["settings"][CONTROL] == "off"

    inproc.start_server()
    initial = inproc.get_json("/api/settings")
    assert (initial.get(CONTROL), initial.get(START), initial.get(PEERS)) == ("off", "off", "off")
    t_before = "2020-01-01T00:00:00.000Z"

    status, body = post(inproc, "/api/settings", {CONTROL: "ask"})
    assert status == 200, body
    assert (body.get(CONTROL), body.get(START), body.get(PEERS)) == ("ask", "off", "off")
    setting_events = events_of(inproc, "setting")
    assert [strip_ts(e) for e in setting_events] == [{"type": "setting", "key": CONTROL, "value": "ask"}]
    t_ask = setting_events[-1]["ts"]

    # Subsequent partial POST preserves manager_control_sessions="ask"
    st_partial, body_partial = post(inproc, "/api/settings", {"auto_reload": True})
    assert st_partial == 200, body_partial
    assert body_partial.get(CONTROL) == "ask"
    assert body_partial.get("auto_reload") is True

    # Invalid values return 422 and append no setting event
    before_invalid = events_of(inproc, "setting")
    for bad in (None, True, "always", 1):
        bad_status, _ = post(inproc, "/api/settings", {CONTROL: bad})
        assert bad_status == 422, (bad, bad_status)
    assert events_of(inproc, "setting") == before_invalid

    # Stop and restart serve: replays "ask"
    assert inproc.stop_server() == 0
    inproc.start_server()
    assert inproc.get_json("/api/settings").get(CONTROL) == "ask"
    assert inproc.board()["settings"].get(CONTROL) == "ask"


# =============================================================================
# D2: Per-manager manager_control_sessions override, stable ID & replay
# =============================================================================


@needs_screen
def test_d2_per_manager_override_validation_rename_forget_and_resolution(mc):
    """D2: per-manager manager_control_sessions route validates role/body, logs stable ID,
    resolves override || board default independently of other policies, survives rename/replay,
    and drops cleanly on forget."""
    assert log.NAME_FIELDS["session_manager_control_sessions_settings"] == ()

    tools = start_manager(mc)
    mcp_session(mc, "worker-1")
    mcp_session(mc, "verifier-1", "--role", "verifier")
    edge(mc, "creator", "worker-1")
    creator_id = stable_id(mc, "creator")

    # Initial session field is None
    assert mc.board()["sessions"]["creator"].get(CONTROL) is None

    # Accepts off / ask / on / None and appends stable-ID event
    for mode in ("off", "ask", "on", None):
        assert override_control(mc, mode, "creator") == (200, {CONTROL: mode})
    logged = [strip_ts(e) for e in events_of(mc, "session_manager_control_sessions_settings")]
    assert logged == [
        {"type": "session_manager_control_sessions_settings", "session": creator_id, CONTROL: mode}
        for mode in ("off", "ask", "on", None)
    ]

    # 404 unknown, 409 non-manager (worker & verifier), 422 invalid/missing/extra
    assert override_control(mc, "on", "no-such-session")[0] == 404
    for non_mgr in ("worker-1", "verifier-1"):
        assert override_control(mc, "on", non_mgr) == (409, {"detail": "manager action settings are for managers only"})
    before_bad = len(events_of(mc, "session_manager_control_sessions_settings"))
    for bad_body in ({}, {CONTROL: "always"}, {CONTROL: True}, {CONTROL: 1}, {CONTROL: "on", "extra": "nope"}):
        assert post(mc, f"/api/sessions/creator/{CONTROL_ROUTE}", bad_body)[0] == 422, bad_body
    assert len(events_of(mc, "session_manager_control_sessions_settings")) == before_bad

    # Effective resolution: independent of manager_start_session and manager_edit_peers
    policy(mc, START, "on")
    policy(mc, PEERS, "on")
    assert (
        refusal(tools.call, "set_session_summary", name="worker-1", summary="Blocked")
        == "manager session control is disabled"
    )

    # Board "on" + override "off" => effective "off"
    policy(mc, CONTROL, "on")
    assert override_control(mc, "off", "creator") == (200, {CONTROL: "off"})
    assert (
        refusal(tools.call, "set_session_summary", name="worker-1", summary="Still blocked")
        == "manager session control is disabled"
    )

    # Override None inherits board "on"
    assert override_control(mc, None, "creator") == (200, {CONTROL: None})
    assert tools.call("set_session_summary", name="worker-1", summary="Inherited on")["status"] == "applied"

    # Set override "ask", rename creator -> lead, restart serve, verify replay
    assert override_control(mc, "ask", "creator") == (200, {CONTROL: "ask"})
    renamed = cli(mc, "rename", "creator", "lead")
    assert renamed.returncode == 0, renamed.stderr
    mc.stop_server()
    start(mc)
    lead_row = mc.board()["sessions"]["lead"]
    assert lead_row["id"] == creator_id
    assert lead_row[CONTROL] == "ask"
    assert "creator" not in mc.board()["sessions"]

    # Stop and forget lead: dropped cleanly
    assert post(mc, "/api/sessions/lead/stop")[0] == 200
    assert wait_for(
        lambda: (
            mc.runner_pid("lead") is None
            and (row := mc.board()["sessions"].get("lead")) is not None
            and not row.get("running")
            and not row.get("action")
        ),
        15,
        0.05,
    ), mc.board()["sessions"].get("lead")
    st_forget, body_forget = post(mc, "/api/sessions/lead/forget")
    assert st_forget == 200, (st_forget, body_forget)
    assert "lead" not in mc.board()["sessions"]


# =============================================================================
# D3: MCP tool discovery, role/delegate authorization & Off refusals
# =============================================================================


@needs_screen
def test_d3_tool_discovery_schema_authorization_and_off_refusals(mc):
    """D3: tools_for exposes all tools for manager with additionalProperties=False,
    omits them for worker/verifier/delegates, and enforces server-side role/delegate/off/arg checks."""
    install_acp_fake(mc)
    start(mc)
    mgr_tools = manager(mc, "creator")
    _, _, worker_tools = mcp_session(mc, "w1")
    _, _, verifier_tools = mcp_session(mc, "v1", "--role", "verifier")
    edge(mc, "creator", "w1")

    # Static tools_for discovery & schemas
    mgr_defs = tools_for("manager")
    mgr_defs_again = tools_for("manager")
    assert [t.name for t in mgr_defs] == [t.name for t in mgr_defs_again]
    by_name = {t.name: t for t in mgr_defs}
    for tool_name in MANAGER_CONTROL_TOOLS:
        assert tool_name in by_name, tool_name
        assert by_name[tool_name].schema.get("additionalProperties") is False, (tool_name, by_name[tool_name].schema)

    for role, delegate_id in (("worker", None), ("verifier", None), ("manager", "d1")):
        exposed = {t.name for t in tools_for(role, delegate_id=delegate_id)}
        assert set(MANAGER_ACTION_TOOLS).isdisjoint(exposed), (role, delegate_id, exposed)

    # Live MCP tool discovery
    assert set(MANAGER_CONTROL_TOOLS) <= set(mgr_tools.tool_names())
    assert set(MANAGER_CONTROL_TOOLS).isdisjoint(worker_tools.tool_names())
    assert set(MANAGER_CONTROL_TOOLS).isdisjoint(verifier_tools.tool_names())

    # Start an active delegate of the manager to test delegate refusal
    delegate = mgr_tools.call("delegate", prompt="Hold open [hold]", driver="antigravity", access="full")
    valid_calls = sample_args("w1")
    for tool_name, args in valid_calls.items():
        # Worker & verifier -> manager only
        assert tool_call(mc, "w1", tool_name, args) == {"code": 2, "message": f"{tool_name} is for the manager only"}
        assert tool_call(mc, "v1", tool_name, args) == {"code": 2, "message": f"{tool_name} is for the manager only"}
        # Unknown delegate
        assert tool_call(mc, "creator", tool_name, args, delegate="forged-del") == {
            "code": 2,
            "message": "unknown delegate",
        }
        # Active delegate of manager
        assert tool_call(mc, "creator", tool_name, args, delegate=delegate["id"]) == {
            "code": 2,
            "message": "delegates cannot control sessions",
        }
        # Manager with policy off (even when start/peers are on)
        assert tool_call(mc, "creator", tool_name, args) == {
            "code": 2,
            "message": "manager session control is disabled",
        }

    # Invalid arguments (extra keys, wrong types, NUL bytes, unencodable surrogates)
    policy(mc, CONTROL, "on")
    for tool_name, args in valid_calls.items():
        bad_variants = [
            {**args, "unexpected_key": 1},
            {**args, "name": 123},
            {**args, "name": "w1\x00bad"},
            {**args, "name": "w1\ud800bad"},
        ]
        for bad_args in bad_variants:
            reply = tool_call(mc, "creator", tool_name, bad_args)
            assert isinstance(reply, dict) and reply.get("code") == 2, (tool_name, bad_args, reply)
            assert reply["message"].startswith(f"invalid {tool_name} arguments"), (tool_name, bad_args, reply)

    assert not events_of(mc, "manager_action_requested")
    assert not events_of(mc, "manager_session_control")
    assert mc.board()["sessions"]["w1"]["summary"] == ""


# =============================================================================
# D4: Managed-scope & session-kind enforcement
# =============================================================================


@pytest.mark.parametrize("mode", ["on", "ask"])
@needs_screen
def test_d4_managed_scope_and_legacy_screen_enforcement(mc, mode):
    """D4: all tools enforce managed_sessions(server, manager_name), default unmanaged implementer
    vs manages:true, and legacy screen session restrictions before execution or Ask card creation."""
    legacy_name = screen_session(mc)
    start(mc)
    no_default_edges(mc)

    tools = manager(mc, "creator")
    mcp_session(mc, "managed")
    mcp_session(mc, "unmanaged-no-edge")
    mcp_session(mc, "unmanaged-false")
    mcp_session(mc, "implementer")
    status, iso = post(
        mc,
        "/api/sessions/creator/agents",
        {"name": "isolated-child", "title": "Iso", "driver": "claude", "isolated": True},
    )
    assert status == 200 and iso["isolated"] is True, (status, iso)

    assert mc.wait_session(legacy_name, {"running": False, "kind": "screen"}, timeout=10)

    # Set explicit graph: manages:True for managed & legacy_name; manages:False for unmanaged-false & implementer
    save_edges(
        mc.home,
        [
            ["creator", "managed", {"manages": True}],
            ["creator", legacy_name, {"manages": True}],
            ["creator", "unmanaged-false", {"manages": False}],
            ["creator", "implementer", {"manages": False}],
        ],
    )
    policy(mc, CONTROL, mode)

    # Unknown session -> "unknown session <name>"
    for tool_name, args in sample_args("nosuch").items():
        assert refusal(tools.call, tool_name, **args) == "unknown session nosuch", (mode, tool_name)

    # Self, unmanaged peers, isolated child, and default unmanaged implementer -> not managed
    for forbidden in ("creator", "unmanaged-no-edge", "unmanaged-false", "isolated-child", "implementer"):
        for tool_name, args in sample_args(forbidden).items():
            assert refusal(tools.call, tool_name, **args) == f"{forbidden} is not a session you manage", (
                mode,
                forbidden,
                tool_name,
            )

    # Legacy screen session: SDK-only tools refuse cleanly before execution or Ask card creation
    sdk_only = [t for t in MANAGER_CONTROL_TOOLS if t not in ("set_session_summary", "rename_session")]
    for tool_name in sdk_only:
        args = sample_args(legacy_name)[tool_name]
        err = refusal(tools.call, tool_name, **args)
        assert err is not None, (mode, tool_name)

    assert not events_of(mc, "manager_action_requested")
    assert not events_of(mc, "manager_session_control")
    assert not [a for a in mc.get_json("/api/user-alerts") if a["kind"] == "session_control"]

    # Granting manages:True to implementer brings it into scope
    save_edges(
        mc.home,
        [
            ["creator", "managed", {"manages": True}],
            ["creator", legacy_name, {"manages": True}],
            ["creator", "unmanaged-false", {"manages": False}],
            ["creator", "implementer", {"manages": True}],
        ],
    )
    impl_res = tools.call("set_session_summary", name="implementer", summary="Now managed")
    want_status = "applied" if mode == "on" else "pending_approval"
    assert impl_res["status"] == want_status, impl_res

    # Legacy screen session allows set_session_summary and rename_session
    sum_res = tools.call("set_session_summary", name=legacy_name, summary="Legacy summary")
    assert sum_res["status"] == want_status, sum_res
    ren_res = tools.call("rename_session", name=legacy_name, new_name=f"{legacy_name}-r")
    assert ren_res["status"] == want_status, ren_res
    if mode == "on":
        assert mc.board()["sessions"][f"{legacy_name}-r"]["summary"] == "Legacy summary"


# =============================================================================
# D5: On mode execution & durable audit trail for all tools
# =============================================================================


@needs_screen
def test_d5_on_mode_all_tools_and_audit_trail(mc):
    """D5, D14: execute all tools in On mode, verify exact return shapes, preconditions,
    no partial model mutation on busy effort failure, and redacted manager_session_control audit."""
    assert log.NAME_FIELDS["manager_session_control"] == ()

    install_acp_fake(mc)
    tools = start_manager(mc)
    mcp_session(mc, "w1")
    mcp_session(mc, "w2")
    r_agy = cli(mc, "new", "agy-w", "--driver", "antigravity", timeout=60)
    assert r_agy.returncode == 0, r_agy.stderr
    assert mc.wait_session("agy-w", {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    for w in ("w1", "w2", "agy-w"):
        edge(mc, "creator", w)

    creator_id = stable_id(mc, "creator")
    w1_id = stable_id(mc, "w1")
    w1_sid = mc.board()["sessions"]["w1"]["session_id"]
    policy(mc, CONTROL, "on")

    # 1. set_session_summary: trim, emit summary alert, clear, and >2000 refusal
    got_sum = tools.call("set_session_summary", name="w1", summary="  Owns ETL  ")
    assert got_sum == {"status": "applied", "action": "set_session_summary", "name": "w1", "summary": "Owns ETL"}
    assert mc.board()["sessions"]["w1"]["summary"] == "Owns ETL"
    assert wait_for(lambda: alert_lines(mc, "flotilla_w1", "summary"), 10, 0.1)
    assert tools.call("set_session_summary", name="w1", summary="") == {
        "status": "applied",
        "action": "set_session_summary",
        "name": "w1",
        "summary": "",
    }
    assert mc.board()["sessions"]["w1"]["summary"] == ""
    assert refusal(tools.call, "set_session_summary", name="w1", summary="x" * 2001) is not None

    # 2. rename_session: happy path + refusals (invalid, same, taken, pending start)
    assert refusal(tools.call, "rename_session", name="w1", new_name="w1") == ("new_name must differ from current name")
    assert refusal(tools.call, "rename_session", name="w1", new_name="bad/name") is not None
    assert refusal(tools.call, "rename_session", name="w1", new_name="w2") is not None

    # Pending session_start request reserves its target name
    policy(mc, START, "ask")
    staged_start = tools.call("start_session", name="reserved-start", summary="Reserved.")
    assert staged_start["status"] == "pending_approval"
    assert refusal(tools.call, "rename_session", name="w1", new_name="reserved-start") is not None

    w1_rpid = mc.runner_pid("w1")
    assert w1_rpid is not None
    got_ren = tools.call("rename_session", name="w1", new_name="w1-new")
    assert got_ren == {
        "status": "applied",
        "action": "rename_session",
        "old_name": "w1",
        "name": "w1-new",
        "message": "renamed w1 to w1-new",
    }
    assert "w1" not in mc.board()["sessions"] and "w1-new" in mc.board()["sessions"]
    assert mc.board()["sessions"]["w1-new"]["id"] == w1_id
    assert mc.runner_pid("w1-new") == w1_rpid
    edges = json.loads((mc.home / "graph.json").read_text())["edges"]
    assert any(set(e[:2]) == {"creator", "w1-new"} for e in edges)
    assert not any("w1" in e[:2] for e in edges)

    # 3. set_session_model_effort: validation, capability check, busy atomicity, and success
    assert refusal(tools.call, "set_session_model_effort", name="w1-new") == ("model or effort is required")
    assert refusal(tools.call, "set_session_model_effort", name="w1-new", model="   ") is not None
    # Antigravity lacks set_effort capability
    assert refusal(tools.call, "set_session_model_effort", name="agy-w", effort="high") is not None

    # Busy atomicity: model+effort with interrupt=False must refuse WITHOUT mutating model
    before_model = mc.board()["sessions"]["w1-new"].get("model")
    held_turn(mc, "w1-new", "busy-for-model-effort")
    assert (
        refusal(tools.call, "set_session_model_effort", name="w1-new", model="sonnet", effort="high", interrupt=False)
        is not None
    )
    assert mc.board()["sessions"]["w1-new"].get("model") == before_model

    # 4. interrupt_session on busy running session
    got_int = tools.call("interrupt_session", name="w1-new")
    assert got_int == {
        "status": "applied",
        "action": "interrupt_session",
        "name": "w1-new",
        "message": "interrupted w1-new",
    }
    assert mc.wait_session("w1-new", {"status": "idle"}, timeout=15)

    # Now idle: set model, effort, and both
    got_me = tools.call("set_session_model_effort", name="w1-new", model="sonnet", effort="high")
    assert got_me == {
        "status": "applied",
        "action": "set_session_model_effort",
        "name": "w1-new",
        "model": "sonnet",
        "effort": "high",
    }
    assert mc.wait_session("w1-new", {"running": True, "status": "idle"}, timeout=20)
    assert mc.board()["sessions"]["w1-new"]["model"] == "sonnet"
    assert mc.board()["sessions"]["w1-new"]["effort"] == "high"

    # 5. reload_session: idle succeeds, busy with interrupt=False refuses, busy with interrupt=True succeeds
    starts_before = len(starts(mc, w1_sid))
    got_rel = tools.call("reload_session", name="w1-new", interrupt=False)
    assert got_rel["status"] == "applied" and got_rel["action"] == "reload_session"
    assert got_rel["name"] == "w1-new" and isinstance(got_rel["message"], str) and got_rel["message"]
    assert wait_for(lambda: len(starts(mc, w1_sid)) > starts_before, 15, 0.1)
    assert mc.wait_session("w1-new", {"running": True, "status": "idle"}, timeout=20)

    held_turn(mc, "w1-new", "busy-for-reload")
    assert refusal(tools.call, "reload_session", name="w1-new", interrupt=False) is not None
    got_rel_int = tools.call("reload_session", name="w1-new", interrupt=True)
    assert got_rel_int["status"] == "applied" and got_rel_int["action"] == "reload_session"
    assert mc.wait_session("w1-new", {"running": True, "status": "idle"}, timeout=20)

    # 6. stop_session & 7. resume_session
    assert refusal(tools.call, "resume_session", name="w1-new") is not None
    got_stop = tools.call("stop_session", name="w1-new")
    assert got_stop["status"] == "applied" and got_stop["action"] == "stop_session"
    assert got_stop["name"] == "w1-new" and isinstance(got_stop["message"], str) and got_stop["message"]
    assert mc.wait_session("w1-new", {"running": False}, timeout=15)
    assert refusal(tools.call, "stop_session", name="w1-new") is not None
    assert refusal(tools.call, "interrupt_session", name="w1-new") is not None

    got_res = tools.call("resume_session", name="w1-new")
    assert got_res["status"] == "applied" and got_res["action"] == "resume_session"
    assert got_res["name"] == "w1-new" and isinstance(got_res["message"], str) and got_res["message"]
    assert mc.wait_session("w1-new", {"running": True, "status": "idle"}, timeout=20)

    # 8. compact_session: busy refusal, Antigravity compact, compact with long prompt, clear without prompt
    held_turn(mc, "w1-new", "busy-for-compact")
    assert refusal(tools.call, "compact_session", name="w1-new", interrupt=False) is not None
    assert tools.call("interrupt_session", name="w1-new")["status"] == "applied"
    assert mc.wait_session("w1-new", {"status": "idle"}, timeout=15)

    agy_sid = mc.board()["sessions"]["agy-w"]["session_id"]
    prior_prompts = len(acp_inbox(mc, agy_sid))
    assert post(mc, "/api/sessions/agy-w/send", {"text": "Ship the patch"})[0] == 200
    assert wait_for(lambda: acp_inbox(mc, agy_sid)[prior_prompts:].count("Ship the patch") == 1, 10)
    assert mc.wait_session("agy-w", {"status": "idle"})["status"] == "idle"
    agy_compact = tools.call("compact_session", name="agy-w", mode="compact")
    assert (agy_compact["status"], agy_compact["mode"]) == ("applied", "compact")

    long_prompt = "Carry forward the parser work. " * 15 + "AUDIT-SECRET-TAIL"
    got_compact = tools.call("compact_session", name="w1-new", prompt=long_prompt, mode="compact", interrupt=False)
    assert got_compact["status"] == "applied" and got_compact["action"] == "compact_session"
    assert got_compact["name"] == "w1-new" and got_compact["mode"] == "compact"
    assert isinstance(got_compact["snapshot"], str) and got_compact["snapshot"]
    assert isinstance(got_compact["message"], str) and got_compact["message"]
    assert mc.wait_session("w1-new", {"running": True, "status": "idle"}, timeout=20)

    got_clear = tools.call("compact_session", name="w1-new", mode="clear")
    assert got_clear["status"] == "applied" and got_clear["action"] == "compact_session"
    assert got_clear["name"] == "w1-new" and got_clear["mode"] == "clear"
    assert isinstance(got_clear["snapshot"], str) and got_clear["snapshot"] != got_compact["snapshot"]

    # 9. set_session_guardrails
    assert tools.call("set_session_guardrails", name="w2", mode="ask") == {
        "status": "applied",
        "action": "set_session_guardrails",
        "name": "w2",
        "guardrails": "ask",
    }
    assert mc.board()["sessions"]["w2"]["guardrails"] == "ask"

    # Audit trail verification: manager_session_control events
    audits = events_of(mc, "manager_session_control")
    audited_tools = {e["tool"] for e in audits}
    assert set(MANAGER_CONTROL_TOOLS) <= audited_tools, audited_tools
    for ev in audits:
        assert ev["manager"] == creator_id
        assert ev["manager_name"] == "creator"
        assert ev["mode"] == "on"
        assert ev["request_id"] is None
        assert ev["status"] in ("applied", "failed")
        assert isinstance(ev["target"], str) and ev["target"]
        assert isinstance(ev["target_name"], str) and ev["target_name"]
        assert isinstance(ev["input"], dict)
    compact_audits = [e for e in audits if e["target_name"] == "w1-new" and e["tool"] == "compact_session" and e["input"].get("mode") == "compact"]
    assert len(compact_audits) == 1, compact_audits
    preview = compact_audits[0]["input"].get("prompt_preview", "")
    assert "prompt" not in compact_audits[0]["input"]
    assert 0 < len(preview) <= 240 and preview.endswith("…"), preview
    assert "AUDIT-SECRET-TAIL" not in json.dumps(compact_audits[0])


# =============================================================================
# D6: Ask mode approvals, Bell/Chat/Telegram cards, re-validation & crash recovery
# =============================================================================


@needs_screen
def test_d6_ask_mode_preflight_deny_allow_rename_safety_and_revalidation(mc):
    """D6: preflight refuses without cards; pending alert redacts prompt; deny leaves target
    untouched; allow resolves stable target_id across rename/name-reuse, handles forgotten target,
    and re-checks policy and managed scope."""
    install_acp_fake(mc)
    start(mc)
    no_default_edges(mc)
    tools = manager(mc, "creator")
    mcp_session(mc, "w1")
    mcp_session(mc, "w2")
    mcp_session(mc, "w-stopped")
    r_agy = cli(mc, "new", "agy-w", "--driver", "antigravity", timeout=60)
    assert r_agy.returncode == 0, r_agy.stderr
    assert mc.wait_session("agy-w", {"driver": "antigravity", "running": True, "status": "idle"}, timeout=20)
    for w in ("w1", "w2", "w-stopped", "agy-w"):
        edge(mc, "creator", w)
    assert post(mc, "/api/sessions/w-stopped/stop")[0] == 200
    assert mc.wait_session("w-stopped", {"running": False})
    held_turn(mc, "w2", "busy-preflight")

    policy(mc, CONTROL, "ask")

    # Preflight failures refuse immediately with NO manager_action_requested or user_alert
    preflight_bad = [
        ("stop_session", {"name": "w-stopped"}),
        ("resume_session", {"name": "w1"}),
        ("reload_session", {"name": "w2", "interrupt": False}),
        ("compact_session", {"name": "w2", "interrupt": False}),
        ("set_session_model_effort", {"name": "w2", "effort": "high", "interrupt": False}),
        ("rename_session", {"name": "w1", "new_name": "bad/name"}),
        ("rename_session", {"name": "w1", "new_name": "w2"}),
        ("set_session_model_effort", {"name": "agy-w", "effort": "high"}),
    ]
    for tool_name, args in preflight_bad:
        assert refusal(tools.call, tool_name, **args) is not None, (tool_name, args)
    assert not events_of(mc, "manager_action_requested")
    assert not [a for a in mc.get_json("/api/user-alerts") if a["kind"] == "session_control"]

    # Valid call stages approval with redacted prompt_preview and stable target_id
    w1_id = stable_id(mc, "w1")
    long_prompt = "Continue the ETL pipeline carefully. " * 12 + "SECRET-ASK-TAIL"
    staged_deny = tools.call("compact_session", name="w1", prompt=long_prompt, mode="compact")
    deny_id = staged_deny["request_id"]
    assert staged_deny == {
        "status": "pending_approval",
        "request_id": deny_id,
        "action": "compact_session",
        "name": "w1",
    }
    [req_ev] = [e for e in events_of(mc, "manager_action_requested") if e["id"] == deny_id]
    assert req_ev["kind"] == "session_control"
    assert req_ev["input"]["target_id"] == w1_id
    assert req_ev["input"]["tool"] == "compact_session"
    card = pending(mc, deny_id)
    assert card["kind"] == "session_control"
    assert card["data"]["request_id"] == deny_id
    assert card["data"]["status"] == "pending_approval"
    assert card["data"]["tool"] == "compact_session"
    assert card["data"]["name"] == "w1"
    assert 0 < len(card["data"]["prompt_preview"]) <= 240
    assert "SECRET-ASK-TAIL" not in json.dumps(card)

    # Deny leaves target untouched, logs no manager_session_control, notifies manager once
    w1_sid_before = mc.board()["sessions"]["w1"]["session_id"]
    assert decide(mc, deny_id, "deny") == (200, {"request_id": deny_id, "status": "denied"})
    terminal(mc, deny_id, "denied")
    outcome_notice(mc, deny_id, "session_control", "denied")
    assert mc.board()["sessions"]["w1"]["session_id"] == w1_sid_before
    assert not events_of(mc, "manager_session_control")
    # Idempotent repeat and 409 opposite
    assert decide(mc, deny_id, "deny") == (200, {"request_id": deny_id, "status": "denied"})
    assert decide(mc, deny_id, "allow")[0] == 409

    # Allow resolves stable target_id across rename + old-name reuse (never touches new session!)
    staged_allow = tools.call("set_session_summary", name="w1", summary="Applied via stable ID")
    allow_id = staged_allow["request_id"]
    assert cli(mc, "rename", "w1", "w1-renamed").returncode == 0
    mcp_session(mc, "w1")
    edge(mc, "creator", "w1")
    new_w1_id = stable_id(mc, "w1")
    assert new_w1_id != w1_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(decide, mc, allow_id, "allow")
        r2 = pool.submit(decide, mc, allow_id, "allow")
        replies = [r1.result(), r2.result()]
    assert all(st == 200 and b["status"] in {"starting", "applied"} for st, b in replies), replies
    assert (200, {"request_id": allow_id, "status": "starting"}) in replies
    terminal(mc, allow_id, "applied")
    outcome_notice(mc, allow_id, "session_control", "applied")
    assert mc.board()["sessions"]["w1-renamed"]["summary"] == "Applied via stable ID"
    assert mc.board()["sessions"]["w1"]["summary"] == ""
    assert decide(mc, allow_id, "allow")[1]["status"] == "applied"
    assert decide(mc, allow_id, "deny")[0] == 409

    # Audit event & notification dedupe recorded
    [audit] = [e for e in events_of(mc, "manager_session_control") if e.get("request_id") == allow_id]
    assert (audit["mode"], audit["target"], audit["target_name"], audit["status"]) == (
        "ask",
        w1_id,
        "w1-renamed",
        "applied",
    )
    assert [e for e in events_of(mc, "manager_action_notified") if e["id"] == allow_id]

    # Forgotten target before Allow -> failed with exact detail
    staged_forget = tools.call("set_session_summary", name="w-stopped", summary="Gone")
    forget_id = staged_forget["request_id"]
    assert post(mc, "/api/sessions/w-stopped/forget")[0] == 200
    assert decide(mc, forget_id, "allow") == (200, {"request_id": forget_id, "status": "starting"})
    done_forget = terminal(mc, forget_id, "failed")
    assert done_forget.get("detail") == "the target session is no longer on the board"
    outcome_notice(mc, forget_id, "session_control", "failed")

    # Scope revoked before Allow -> failed and target untouched
    staged_unmanaged = tools.call("set_session_summary", name="w1", summary="Should not apply")
    unmanaged_id = staged_unmanaged["request_id"]
    save_edges(mc.home, [["creator", "w1-renamed", {"manages": True}]])
    assert decide(mc, unmanaged_id, "allow") == (200, {"request_id": unmanaged_id, "status": "starting"})
    terminal(mc, unmanaged_id, "failed")
    outcome_notice(mc, unmanaged_id, "session_control", "failed")
    assert mc.board()["sessions"]["w1"]["summary"] == ""

    # Policy turned Off before Allow -> failed and target untouched
    staged_off = tools.call("set_session_summary", name="w1-renamed", summary="Off now")
    off_id = staged_off["request_id"]
    policy(mc, CONTROL, "off")
    assert decide(mc, off_id, "allow") == (200, {"request_id": off_id, "status": "starting"})
    terminal(mc, off_id, "failed")
    outcome_notice(mc, off_id, "session_control", "failed")
    assert mc.board()["sessions"]["w1-renamed"]["summary"] == "Applied via stable ID"


@needs_screen
def test_d6_telegram_session_control_approval_card_and_buttons(tg):
    """D6: pending session_control alert posts one Telegram Approvals card with [session_control],
    manager, tool, target, redacted params, Allow/Deny callbacks (mgr:a:<id>/mgr:d:<id>), rejects
    unauthorized sender, and executes/denies cleanly on linked press."""
    fake = start_linked(tg)
    tools = manager(tg, "creator")
    mcp_session(tg, "w1")
    edge(tg, "creator", "w1")
    policy(tg, CONTROL, "ask")

    for label, decision, expected_status, summary in (
        ("Allow", "allow", "applied", "Telegram approved summary"),
        ("Deny", "deny", "denied", "Telegram denied summary"),
    ):
        prior = len(fake.delivered)
        req_id = tools.call("set_session_summary", name="w1", summary=summary)["request_id"]

        mid, text, keyboard = manager_card(fake, prior, req_id)
        assert "[session_control]" in text, text
        assert "creator" in text and "set_session_summary" in text and "w1" in text, text
        assert summary in text, text
        assert f"http://127.0.0.1:{tg.port}" in text or "/sessions/" in text, text

        press_manager_card(tg, mid, keyboard[label], req_id, "session_control", decision, expected_status)

    assert tg.board()["sessions"]["w1"]["summary"] == "Telegram approved summary"


@needs_screen
def test_d6_crash_recovery_fails_interrupted_session_control_without_reexec(mc):
    """D6: manager_actions.advance() fails any session_control stuck in 'starting' with no active
    task using exact detail 'control action was interrupted before completion' and never re-executes."""
    from flotilla.log import EventLog

    tools = start_manager(mc)
    mcp_session(mc, "w1")
    edge(mc, "creator", "w1")
    policy(mc, CONTROL, "ask")

    req_id = tools.call("set_session_summary", name="w1", summary="Must never auto-reexecute")["request_id"]
    mc.stop_server()

    evlog = EventLog(mc.state / "flotilla.db")
    try:
        evlog.append({"type": "manager_action_decided", "id": req_id, "decision": "allow"})
    finally:
        evlog.db.close()

    start(mc)
    done = terminal(mc, req_id, "failed")
    assert done.get("detail") == "control action was interrupted before completion"
    outcome_notice(mc, req_id, "session_control", "failed")
    assert mc.board()["sessions"]["w1"]["summary"] == ""
    assert not [e for e in events_of(mc, "manager_session_control") if e.get("request_id") == req_id]
    assert decide(mc, req_id, "allow")[1]["status"] == "failed"


# =============================================================================
# D7: Frontend Settings, SessionSettingsDialog, Bell/Drawer/Chat approval cards & mock
# =============================================================================


def test_d7_claude_peer_block_includes_session_control_attributes():
    """D7: claude.peer_block includes request_id, action, and name attributes when
    meta['kind'] == 'session_control'."""
    block = peer_block(
        "Reload applied.",
        {
            "kind": "session_control",
            "status": "applied",
            "request_id": "req-42",
            "action": "reload_session",
            "name": "w1",
        },
    )
    open_tag, _, rest = block.partition(">")
    assert open_tag.startswith('<flotilla-alert kind="session_control"'), block
    assert 'status="applied"' in open_tag, block
    assert 'request_id="req-42"' in open_tag, block
    assert 'action="reload_session"' in open_tag, block
    assert 'name="w1"' in open_tag, block
    assert rest == "Reload applied.</flotilla-alert>", block


@needs_node
def test_d7_frontend_models_approval_card_and_mock():
    """D7: MANAGER_POLICIES, USER_ALERT_KINDS, ALERT_TITLES, isManagerApproval, ManagerApproval
    SSR rendering for session_control, NotifyDrawer/SessionSettingsDialog wiring, and dev/mock.ts."""
    got = _run_node(
        r"""
const { Readable } = require("stream");
const React = require("react");
const ReactDOMServer = require("react-dom/server");

const settingsSb = createTsSandbox();
const settingsModel = settingsSb.loadTs(ARGS.settingsModel);

const notifySb = createTsSandbox();
const notifyModel = notifySb.loadTs(ARGS.notifyModel);

const sessionControlAlert = {
  id: "alert-sc-1",
  kind: "session_control",
  session: "creator",
  session_id: "mgr-1",
  text: "Manager requested session control",
  ts: "2026-12-25T12:00:00.000Z",
  seen: false,
  resolved: false,
  questions: [],
  data: {
    request_id: "req-sc-1",
    status: "pending_approval",
    tool: "compact_session",
    name: "worker-alpha",
    mode: "compact",
    model: "sonnet",
    effort: "high",
    interrupt: true,
    summary: "ETL owner",
    new_name: "worker-beta",
    prompt_preview: "Carry forward context",
  },
};

// Render ManagerApproval with lightweight antd and provider stubs
const mk = (tag) => (props) => React.createElement(tag, null, props.children);
const DescriptionsStub = (props) => {
  const rows = (props.items || []).map((item, i) =>
    React.createElement(
      "div",
      { key: item.key ?? i },
      React.createElement("dt", null, item.label),
      React.createElement("dd", null, item.children)
    )
  );
  return React.createElement("dl", null, rows, props.children);
};
DescriptionsStub.Item = (props) =>
  React.createElement(
    "div",
    null,
    React.createElement("dt", null, props.label),
    React.createElement("dd", null, props.children)
  );
const approvalSb = createTsSandbox({
  mocks: {
    "#board-ui": {
      useAction: () => ({
        run: async () => {},
        busy: () => false,
        pending: () => false,
        error: () => null,
        clearError: () => {},
      }),
    },
    "./NotifyProvider": {
      useNotify: () => ({ refreshAlerts: () => {} }),
    },
    antd: {
      Button: (props) => React.createElement("button", { type: "button", disabled: props.disabled }, props.children),
      Descriptions: DescriptionsStub,
      Flex: mk("div"),
      Space: mk("div"),
      Tag: mk("span"),
      Typography: { Text: mk("span"), Paragraph: mk("p") },
      message: { error() {}, success() {} },
    },
  },
});
const approvalMod = approvalSb.loadTs(ARGS.managerApproval);
const ApprovalComp = approvalMod.ManagerApproval || approvalMod.default;
const renderedHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(ApprovalComp, { alert: sessionControlAlert, onDecided: () => {} })
);

// Check sessions/model.ts setManagerPolicy posts to /api/sessions/{name}/manager-control-sessions-settings
const sessionPostCalls = [];
const controller = new AbortController();
const signals = [];
const sessionsModelSb = createTsSandbox({
  globals: {
    fetch: async (url, init) => {
      const request = new Request(new URL(url, "https://board.test"), init);
      const body = await request.json();
      signals.push(request.signal);
      sessionPostCalls.push({ url: String(url), body, method: request.method });
      return Response.json(body);
    },
  },
});
const sessionsModel = sessionsModelSb.loadTs(ARGS.sessionsModel);
const posted = await sessionsModel.setManagerPolicy(
  "creator",
  "manager_control_sessions",
  "ask",
  controller.signal,
);
controller.abort();

// Check dev/mock.ts
const mockSb = createTsSandbox({
  mocks: { "node:http": {}, "node:zlib": require("zlib") },
  globals: { Buffer, process, Uint8Array, TextEncoder, TextDecoder },
});
const { mockApi } = mockSb.loadTs(ARGS.mockTs);
let middleware = null;
mockApi().configureServer({ middlewares: { use(fn) { middleware = fn; } } });

function callMock(method, url, bodyObj) {
  return new Promise((resolve) => {
    const req = new Readable({ read() {} });
    req.method = method;
    req.url = url;
    if (bodyObj !== undefined) req.push(JSON.stringify(bodyObj));
    req.push(null);
    const res = {
      statusCode: 200,
      headers: {},
      setHeader(k, v) { this.headers[k] = v; },
      end(chunk) {
        let parsed = String(chunk || "");
        try { parsed = JSON.parse(parsed); } catch {}
        resolve({ handled: true, status: this.statusCode, body: parsed });
      },
    };
    middleware(req, res, () => resolve({ handled: false, status: 404, body: null }));
  });
}

const mockSettings = await callMock("GET", "/api/settings");
const mockBoard = await callMock("GET", "/api/board");
const postBoardSetting = await callMock("POST", "/api/settings", { manager_control_sessions: "ask" });
const mgrName = Object.keys(mockBoard.body.sessions).find((k) => mockBoard.body.sessions[k].role === "manager");

console.log(JSON.stringify({
  policies: settingsModel.MANAGER_POLICIES,
  alertKinds: notifyModel.USER_ALERT_KINDS,
  alertTitleEntry: notifyModel.ALERT_TITLES.session_control ?? null,
  isMgrApproval: notifyModel.isManagerApproval(sessionControlAlert),
  renderedHtml,
  sessionPostCalls,
  posted,
  aborted: signals.map(signal => signal.aborted),
  mockSettingsControl: mockSettings.body.manager_control_sessions ?? "__missing__",
  mockMgrDefault: mgrName ? (mockBoard.body.sessions[mgrName].manager_control_sessions === undefined ? "__missing__" : mockBoard.body.sessions[mgrName].manager_control_sessions) : "__no_mgr__",
  postBoardSetting: { status: postBoardSetting.status, value: postBoardSetting.body && postBoardSetting.body.manager_control_sessions },
}));
""",
        {
            "settingsModel": str(SETTINGS_MODEL_TS),
            "sessionsModel": str(SESSIONS_MODEL_TS),
            "notifyModel": str(NOTIFY_MODEL_TS),
            "managerApproval": str(MANAGER_APPROVAL_TSX),
            "mockTs": str(MOCK_TS),
        },
    )
    assert {"field": "manager_control_sessions", "label": "Control managed sessions"} in got["policies"]
    assert "session_control" in got["alertKinds"]
    assert got["alertTitleEntry"] == "SESSION CONTROL"
    assert got["isMgrApproval"] is True

    html = got["renderedHtml"]
    for token in (
        "compact_session",
        "worker-alpha",
        "compact",
        "sonnet",
        "high",
        "ETL owner",
        "worker-beta",
        "Carry forward context",
        "Allow",
        "Deny",
    ):
        assert token in html, (token, html)

    assert got["posted"] == {"manager_control_sessions": "ask"}
    assert got["aborted"] == [True]
    assert got["sessionPostCalls"] == [
        {
            "url": "/api/sessions/creator/manager-control-sessions-settings",
            "body": {"manager_control_sessions": "ask"},
            "method": "POST",
        }
    ]
    assert got["mockSettingsControl"] == "off"
    assert got["mockMgrDefault"] is None
    assert got["postBoardSetting"] == {"status": 200, "value": "ask"}

    # Check component & model source wiring specified in D7
    assert "manager_control_sessions" in SETTINGS_MODEL_TS.read_text(encoding="utf-8")
    assert "setManagerPolicy" in SESSION_SETTINGS_DIALOG_TSX.read_text(encoding="utf-8")
    assert "Session control request" in NOTIFY_DRAWER_TSX.read_text(encoding="utf-8")
    assert "MANAGER_POLICIES" in SETTINGS_PAGE_TSX.read_text(encoding="utf-8")
    assert "MANAGER_POLICIES" in SESSION_SETTINGS_DIALOG_TSX.read_text(encoding="utf-8")
    assert "useChatQuestions" in CHAT_TAB_TSX.read_text(encoding="utf-8")
    chat_questions = CHAT_TAB_TSX.parent / "chat" / "useChatQuestions.tsx"
    assert "isManagerApproval" in chat_questions.read_text(encoding="utf-8")
    assert "session_control" in chat_questions.read_text(encoding="utf-8")


# =============================================================================
# D8: Prompts prompts/manager.md & prompts/contract-mcp.md
# =============================================================================


def test_d8_prompts_manager_and_contract_mcp_wording():
    """D8: prompts/contract-mcp.md and prompts/manager.md replace hardcoded prohibitions with
    dynamic server-policy wording and document all session-control tools."""
    contract_text = (REPO / "prompts" / "contract-mcp.md").read_text(encoding="utf-8")
    manager_text = (REPO / "prompts" / "manager.md").read_text(encoding="utf-8")

    # contract-mcp.md preserves existing test_night_contract invariants
    before, sep, _ = contract_text.partition("\n## Asking your user\n")
    assert sep == "\n## Asking your user\n"
    assert_contract_prefix(before)
    assert_ask_user_only_contract(contract_text)

    assert "Only your user adopts, renames, reloads or stops sessions" not in contract_text
    assert "Only your user starts, adopts, renames, reloads or stops sessions" not in contract_text
    assert "adopts" in before.lower() and "policy" in before.lower()
    assert "off" in before.lower() and "start_session" in before and "set_pair" in before
    for tool_name in MANAGER_CONTROL_TOOLS:
        assert tool_name in contract_text, f"contract-mcp.md must mention {tool_name}"

    # manager.md dynamic wording and full documentation of all tools + scope + Off/Ask/On
    assert "You do not take over, stop, rename or reload sessions; the user does" not in manager_text
    assert "You do not take over external screens; the user does" in manager_text
    for tool_name in MANAGER_CONTROL_TOOLS:
        assert tool_name in manager_text, f"manager.md must document {tool_name}"
    lowered = manager_text.lower()
    assert "managed" in lowered
    for mode in ("off", "ask", "on"):
        assert mode in lowered, f"manager.md must describe {mode} mode"


# =============================================================================
# D12 (Property): Policy fold & resolution
# =============================================================================


@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("board_control"), st.sampled_from(["off", "ask", "on"])),
            st.tuples(st.just("board_start"), st.sampled_from(["off", "ask", "on"])),
            st.tuples(st.just("board_peers"), st.sampled_from(["off", "ask", "on"])),
            st.tuples(st.just("override_control"), st.sampled_from(["off", "ask", "on", None])),
            st.tuples(st.just("rename"), st.integers(min_value=1, max_value=40)),
        ),
        max_size=30,
    )
)
def test_d12_policy_fold_and_resolution_property(ops):
    """D12 (property): arbitrary sequences of setting, session_manager_control_sessions_settings,
    and session_rename fold to exact board/override values without affecting start/peers policies."""
    events: list[dict] = [
        {
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "role": "manager",
            "id": "mgr-id-1",
            "name": "m0",
            "screen": "flotilla_m0",
            "dir": "/tmp/work",
            "session_id": "conv-m0",
            "ts": "2026-12-25T10:00:00.000Z",
        }
    ]
    current_name = "m0"
    want_control = "off"
    want_start = "off"
    want_peers = "off"
    want_override: str | None = None

    for idx, (kind, val) in enumerate(ops, start=1):
        ts = f"2026-12-25T10:00:{idx:02d}.000Z"
        if kind == "board_control":
            events.append({"type": "setting", "key": CONTROL, "value": val, "ts": ts})
            want_control = val
        elif kind == "board_start":
            events.append({"type": "setting", "key": START, "value": val, "ts": ts})
            want_start = val
        elif kind == "board_peers":
            events.append({"type": "setting", "key": PEERS, "value": val, "ts": ts})
            want_peers = val
        elif kind == "override_control":
            events.append(
                {"type": "session_manager_control_sessions_settings", "session": "mgr-id-1", CONTROL: val, "ts": ts}
            )
            want_override = val
        else:
            new_name = f"m{val}"
            if new_name != current_name:
                events.append({"type": "session_rename", "old": current_name, "new": new_name, "ts": ts})
                current_name = new_name

    board = log.fold([dict(e) for e in events])
    assert board["settings"][CONTROL] == want_control
    assert board["settings"][START] == want_start
    assert board["settings"][PEERS] == want_peers
    row = board["sessions"][current_name]
    assert row[CONTROL] == want_override
    effective = row[CONTROL] or board["settings"][CONTROL]
    assert effective == (want_override or want_control)
