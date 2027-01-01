"""Exercise Safe compact with handoff against an isolated board and fake agents."""

import json
import threading

import pytest
from codex_fake import chat as codex_chat, codex_id, observations
from conftest import FAILING_START_SECONDS, needs_screen, quiet, wait_for
from ctl_fixtures import cli, held_turn, post, start
from night_helpers import edge, no_default_edges
from sdk_fixtures import (
    RunnerConn,
    call_tool,
    controls,
    fake_op,
    fdir,
    inbox,
    jsonl,
    sdk,
    sdk_new,
    starts,
    tool_text,
    wait_inbox,
)
from test_background_tool import proxied
from test_codex_driver import board
from test_safe_clear import (
    LONG,
    RESUMED,
    clear,
    conversations,
    folder_of,
    folders,
    in_background,
    make_w1,
    restore,
)
from test_safe_clear_agy import agy, make_agy_session

pytestmark = needs_screen
HANDOFF = "Task: finish parser. Decision: keep the old format. Files: parser.py. Next: run parser tests."
TOKENS = "compact_context_tokens"
SETTINGS = "/api/settings"
RESOURCE_DEFAULTS = {
    "resource_mode": "alert",
    "resource_warn_mem_pct": 15,
    "resource_warn_swap_gib": 8,
    "resource_warn_load": 1.5,
    "resource_warn_rss_pct": 25,
    "resource_warn_cpu_pct": 50,
    "resource_critical_mem_pct": 5,
    "resource_critical_swap_gib": 32,
    "resource_critical_load": 4,
    "resource_auto_stop": False,
}


def setup_compact(f, mode="success", text=HANDOFF, **serve_env):
    """Start worker on a saved transcript and configure its fake's handoff response."""
    w = make_w1(f, name="worker", **serve_env)
    (f.out / "compact.json").write_text(json.dumps({"mode": mode, "response": text, "snapshots": str(w.root)}))
    return w


def attempts(f):
    """Read the handoff attempts observed by the fake."""
    return jsonl(f.out / "handoffs.jsonl")


def expected(w, version="v1", missing=False):
    """Return the expected successful Safe compact response for the given outcome."""
    message = f"compacted {w.name}; saved {version}"
    if missing:
        message = f"cleared {w.name}; saved {version}; handoff unavailable"
    return 200, {"ok": True, "message": message, "snapshot": version}


def override(f, n, tokens):
    """Set the per-session limit through the HTTP control."""
    return post(f, f"/api/sessions/{n}/compact-settings", {TOKENS: tokens})


def board_limit(f, tokens):
    """Set the board-wide limit through the HTTP control."""
    return post(f, SETTINGS, {TOKENS: tokens})


def new_conversation(w):
    """Wait for an ended switch and return its current conversation ID."""
    s = w.f.wait_board(
        lambda b: (row := b["sessions"][w.name])["running"] and row["session_id"] != w.s1,
        timeout=20,
    )["sessions"][w.name]
    assert (s["running"], s["session_id"] != w.s1) == (True, True), s
    return s["session_id"]


def send(f, n, text):
    """Submit an ordinary user message."""
    status, body = post(f, f"/api/sessions/{n}/send", {"text": text})
    assert status == 200, body


def transcript_lines(w):
    """The lines of the current conversation's transcript, empty before it exists."""
    path = w.transcript()
    return path.read_text().splitlines() if path.exists() else []


def report_context(w, tokens):
    """Have a turn convey an exact context reading without relying on percentages.

    The send only queues the message, and 43210 is also the fake's startup reading, so an idle status with that
    value can predate the turn. Wait for the turn's reply to appear in the transcript after this send (the fake
    writes "ack: <message>" once its turn has run), and only then for the idle status with the reading.
    """
    text = f"Read context usage at {tokens:,} tokens"
    (fdir(w.f, w.s1) / "context_tokens").write_text(str(tokens))
    before = len(transcript_lines(w))
    send(w.f, w.name, text)
    assert wait_for(lambda: any(f"ack: {text}" in line for line in transcript_lines(w)[before:]), 15), text
    context = {"used": tokens, "window": 200000, "pct": round(tokens / 2000, 1)}
    row = w.f.wait_session(w.name, {"status": "idle", "context": context}, timeout=15)
    assert (row["status"], row["context"]) == ("idle", context), row


def test_compact_saves_before_the_handoff_and_restores_original_context(sdk):
    """D1: Save a restorable, byte-exact snapshot before asking for the handoff."""
    w = setup_compact(sdk)
    before = w.transcript().read_bytes()

    assert clear(sdk, w.name, {"compact": True}) == expected(w)
    b = new_conversation(w)
    assert [a["snapshot_ready"] for a in attempts(sdk)] == [True]
    assert (folder_of(w, "v1") / f"{w.s1}.jsonl").read_bytes() == before
    startup = wait_inbox(sdk, b, 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert w.session()["compact"] == "handoff"

    assert restore(sdk, w.name, "v1") == (
        200,
        {"ok": True, "message": "restored worker to v1; saved v2", "snapshot": "v2"},
    )
    assert w.sid() not in (w.s1, b)
    chat = sdk.get_json(f"/api/sessions/{w.name}/chat?limit=100")["items"]
    assert "start the parser" in [item.get("text") for item in chat]
    assert all(HANDOFF not in str(item) for item in chat)
    assert len(attempts(sdk)) == 1


def test_codex_compact_preserves_original_and_seeds_a_fresh_thread(board):
    """D1: Fork the saved Codex context for handoff, leaving the original native thread untouched."""
    name, sid = sdk_new(board, "--driver", "codex", name="codex-worker")
    native = codex_id(board, sid)
    storage = board.out / "codex"
    history = storage / f"{native}.history.jsonl"
    send(board, name, "Keep the Codex parser work")
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"
    assert wait_for(lambda: ("assistant", "ack: Keep the Codex parser work") in codex_chat(board, name), 15)
    before = history.read_bytes()
    (storage / "compact-handoff.txt").write_text(HANDOFF)

    assert clear(board, name, {"compact": True}) == (
        200,
        {"ok": True, "message": "compacted codex-worker; saved v1", "snapshot": "v1"},
    )
    b = board.board()["sessions"][name]["session_id"]
    new_native = codex_id(board, b)
    assert (b != sid, new_native != native, history.read_bytes()) == (True, True, before)
    assert wait_for(lambda: any(t["thread"] == new_native for t in observations(board, "turn-settings")), 15)
    [handoff_turn] = [
        t for t in observations(board, "turn-settings") if t["thread"] not in (native, new_native)
    ]
    [first] = [t["text"] for t in observations(board, "turn-settings") if t["thread"] == new_native]
    assert "handoff" in handoff_turn["text"].lower() and HANDOFF in first


def test_cli_compact_combines_handoff_and_user_prompt(sdk):
    """D2: Keep the handoff before the user's exact first message."""
    w = setup_compact(sdk)

    reply = cli(sdk, "clear", w.name, "--yes", "--compact", "--prompt", "Run lint too", timeout=LONG)

    assert (reply.returncode, reply.stdout.strip()) == (0, "compacted worker; saved v1"), reply.stderr
    startup = wait_inbox(sdk, new_conversation(w), 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    assert startup[0][startup[0].index(HANDOFF) + len(HANDOFF) :].rstrip().endswith("Run lint too")


@pytest.mark.parametrize(("mode", "text"), [("error", HANDOFF), ("success", " \t ")])
def test_missing_handoff_falls_back_and_retains_only_the_explicit_prompt(sdk, mode, text):
    """D7 / D3 and H3: Ignore whitespace and failed text, preserving no handoff file."""
    w = setup_compact(sdk, mode, text)

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}) == expected(w, missing=True)

    assert wait_inbox(sdk, new_conversation(w), 1) == ["Start clean"]
    assert w.session()["compact"] == "missing"
    assert not (folder_of(w, "v1") / "handoff.md").exists()
    assert [a["snapshot_ready"] for a in attempts(sdk)] == [True]
    assert restore(sdk, w.name, "v1")[0] == 200


def test_handoff_timeout_falls_back_after_starting_the_private_turn(sdk):
    """D3: Keep the snapshot and start fresh when the handoff never completes."""
    w = setup_compact(sdk, "hold", FLOTILLA_HANDOFF_SECONDS="4")
    before = w.transcript().read_bytes()

    assert clear(sdk, w.name, {"compact": True, "prompt": "Start clean"}, timeout=40) == expected(w, missing=True)

    [attempt] = attempts(sdk)
    assert attempt["snapshot_ready"] is True
    assert wait_inbox(sdk, new_conversation(w), 1) == ["Start clean"]
    assert w.session()["compact"] == "missing"
    assert (folder_of(w, "v1") / f"{w.s1}.jsonl").read_bytes() == before


def test_snapshot_failure_never_asks_for_handoff(sdk):
    """D4: When the snapshot cannot be created, resume A before requesting a handoff."""
    w = setup_compact(sdk)
    (sdk.state / "snapshots").touch()

    status, body = clear(sdk, w.name, {"compact": True})

    assert status == 500 and body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    assert (w.sid(), starts(sdk, w.s1)) == (w.s1, ["resume", "resume"])
    assert (attempts(sdk), conversations(sdk)) == ([], [])


def test_new_runner_failure_rolls_back_without_losing_snapshot(sdk):
    """D4: A new runner that fails still leaves the completed handoff's source snapshot."""
    w = setup_compact(sdk, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    (sdk.out / "fail_fresh_sdk").touch()

    status, body = clear(sdk, w.name, {"compact": True})

    assert status == 500 and body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    assert (w.sid(), w.session()["running"]) == (w.s1, True)
    assert [a["snapshot_ready"] for a in attempts(sdk)] == [True]
    assert (folder_of(w, "v1") / f"{w.s1}.jsonl").is_file()


def test_explicitly_disabled_compact_keeps_existing_clear(sdk):
    """D5: False keeps ordinary Safe compact and sends only the optional prompt."""
    w = setup_compact(sdk)
    assert clear(sdk, w.name, {"compact": False, "prompt": "Start clean"}) == (
        200,
        {"ok": True, "message": "cleared worker; saved v1", "snapshot": "v1"},
    )
    assert wait_inbox(sdk, new_conversation(w), 1) == ["Start clean"]
    assert attempts(sdk) == []


def test_manual_busy_compact_saves_interrupted_turn_after_confirmation(sdk):
    """D5: A manual compact of a busy turn needs interrupt confirmation."""
    w = setup_compact(sdk)
    held_turn(sdk, w.name)

    assert clear(sdk, w.name, {"compact": True}) == (
        409,
        {"detail": "worker is busy; confirm to interrupt its turn"},
    )
    assert (w.sid(), folders(w), attempts(sdk), controls(sdk, w.s1, "interrupt")) == (w.s1, [], [], [])

    assert clear(sdk, w.name, {"compact": True, "interrupt": True}) == expected(w)
    saved = (folder_of(w, "v1") / f"{w.s1}.jsonl").read_bytes()
    assert len(controls(sdk, w.s1, "interrupt")) == 1
    assert b"[Request interrupted by user]" in saved
    assert [a["snapshot_ready"] for a in attempts(sdk)] == [True]


def test_antigravity_compact_without_native_copy_keeps_source(agy):
    """D14/D15: Without a native copy, retain the original and fall back to a plain opening."""
    from acp_fake import acp_inbox

    f, _ = agy
    name, sid, _, _ = make_agy_session(f, "worker")
    send(f, name, "Collect enough conversation to clear")
    assert wait_for(lambda: acp_inbox(f, sid), 10)
    row = f.wait_session(name, {"status": "idle"})
    assert row["capabilities"]["snapshots"] and row["capabilities"]["compact_clear"]
    assert override(f, name, 100000)[0] == 200
    assert clear(f, name, {"compact": True, "prompt": "Start clean"})[0] == 200
    after = f.board()["sessions"][name]
    assert after["compact"] == "missing"
    assert acp_inbox(f, sid) == ["Collect enough conversation to clear"]
    assert wait_for(lambda: acp_inbox(f, after["session_id"]) == ["Start clean"], 10)


def test_board_default_and_independent_settings_survive_restart(sdk):
    """D6: Board settings are independent and keep their values across replay."""
    w = setup_compact(sdk)
    assert (sdk.get_json(SETTINGS)[TOKENS], w.session()[TOKENS]) == (0, None)
    expected = {
        "auto_background_minutes": 2,
        TOKENS: 0,
        "auto_continue": False,
        "continue_week_left_pct": 0,
        "auto_reload": False,
        "auto_hibernate": False,
        "auto_hibernate_minutes": 240,
        "new_message_alert": False,
        "new_message_alert_minutes": 5,
        "delegate_agy": True,
        "native_spawn": "allow",
        "guardrails": "off",
        "codebase_memory": True,
        "rtk_filter": False,
        "pause_five_hour_pct": 0,
        "pause_weekly_pct": 0,
        "delegate_models": {},
        "delegate_codebase_memory": False,
        "manager_start_session": "off",
        "manager_edit_peers": "off",
        "manager_control_sessions": "off",
        "manager_forget_sessions": "off",
        "resource_oom_kill": True,
        "redirect_questions_to_manager": False,
        "redirect_approvals_to_manager": False,
        "cold_cache_guard": False,
        "cold_cache_min_tokens": 50000,
        "cold_cache_idle_seconds": 300,
        "draft_wait_seconds": 60,
        "retro_enabled": False,
        "retro_time": "08:00",
        "retro_hours": 24,
        "retro_synthesis": False,
        "retro_driver": "",
        "retro_model": "",
        "retro_telegram": False,
        **RESOURCE_DEFAULTS,
    }
    assert post(sdk, SETTINGS, {"auto_background_minutes": 2}) == (200, expected)
    expected[TOKENS] = 100000
    assert board_limit(sdk, 100000) == (200, expected)
    expected["auto_background_minutes"] = 3
    assert post(sdk, SETTINGS, {"auto_background_minutes": 3}) == (200, expected)
    assert sdk.stop_server() == 0
    start(sdk)
    assert sdk.get_json(SETTINGS) == expected
    assert w.session()[TOKENS] is None


def test_session_limit_follows_identity_and_off_overrides_board(sdk):
    """D7: A persisted override follows rename and clear, and null resumes inheritance."""
    w = setup_compact(sdk)
    assert override(sdk, w.name, 120000) == (200, {TOKENS: 120000})
    assert sdk.stop_server() == 0
    start(sdk)
    assert w.session()[TOKENS] == 120000
    old_name = w.name
    rename = cli(sdk, "rename", old_name, "renamed")
    assert rename.returncode == 0, rename.stderr
    w.name = "renamed"
    sdk.wait_session(w.name, {"running": True})
    assert (w.session()["id"], w.session()[TOKENS]) == (w.fid, 120000)
    assert clear(sdk, w.name, {"compact": True}) == expected(w)
    b = new_conversation(w)
    assert w.session()[TOKENS] == 120000

    assert override(sdk, w.name, 0) == (200, {TOKENS: 0})
    assert board_limit(sdk, 10000)[0] == 200
    held_turn(sdk, w.name, "Remain in B")
    assert fake_op(sdk, b, {"op": "release"}) == {"ok": True}
    sdk.wait_session(w.name, {"status": "idle"})
    quiet()
    assert (w.sid(), w.session()[TOKENS], len(folders(w))) == (b, 0, 1)

    assert override(sdk, w.name, None) == (200, {TOKENS: None})
    row = sdk.wait_board(lambda board: board["sessions"][w.name]["session_id"] != b)["sessions"][w.name]
    assert (row["session_id"] != b, row[TOKENS], row["compact"]) == (True, None, "handoff")


def test_limits_validate_integers_range_and_explicit_null(sdk):
    """D8: Invalid values do not alter the last board or session settings."""
    w = setup_compact(sdk)
    assert board_limit(sdk, 100000)[0] == 200
    assert override(sdk, w.name, 120000)[0] == 200
    for bad in (-1, True, 1.5, "100000", 9007199254740992):
        assert (board_limit(sdk, bad)[0], override(sdk, w.name, bad)[0]) == (422, 422), bad
    assert board_limit(sdk, None)[0] == 422
    assert post(sdk, f"/api/sessions/{w.name}/compact-settings", {})[0] == 422
    assert override(sdk, "missing-session", None)[0] == 404
    assert (sdk.get_json(SETTINGS)[TOKENS], w.session()[TOKENS]) == (100000, 120000)


def test_automatic_limit_waits_for_idle_and_matches_context_tokens(sdk):
    """D9: Stop at the inclusive context-token threshold at idle, once."""
    w = setup_compact(sdk)
    report_context(w, 99999)
    assert board_limit(sdk, 100000)[0] == 200
    quiet()
    assert (w.sid(), folders(w)) == (w.s1, [])

    assert board_limit(sdk, 0)[0] == 200
    report_context(w, 100000)
    held_turn(sdk, w.name)
    assert board_limit(sdk, 100000)[0] == 200
    quiet()
    assert w.session()["context"]["used"] == 100000
    assert (w.sid(), w.session()["status"], folders(w)) == (w.s1, "busy", [])

    assert fake_op(sdk, w.s1, {"op": "release"}) == {"ok": True}
    b = new_conversation(w)
    startup = wait_inbox(sdk, b, 1)
    assert len(startup) == 1 and HANDOFF in startup[0], startup
    quiet()
    assert (w.sid(), len(folders(w)), len(attempts(sdk))) == (b, 1, 1)
    assert controls(sdk, w.s1, "interrupt") == []


def test_stopped_session_does_not_compact_with_known_context(sdk):
    """D10: A stored over-limit context reading does not trigger while stopped."""
    w = setup_compact(sdk)
    report_context(w, 110000)
    assert post(sdk, f"/api/sessions/{w.name}/stop", timeout=30)[0] == 200
    sdk.wait_session(w.name, {"running": False})
    assert board_limit(sdk, 100000)[0] == 200
    quiet()
    assert (w.sid(), w.session()["running"], folders(w), attempts(sdk)) == (w.s1, False, [], [])


def test_compact_loses_idle_race_to_terminal_turn(sdk):
    """D11: A terminal turn starting after idle selection wins over automatic stop."""
    w = setup_compact(sdk)
    report_context(w, 100000)
    fired = threading.Event()
    terminal_result = []

    def intercept(proxy, request):
        """Allow the terminal turn in before the runner receives the lifecycle request."""
        if request.get("op") not in ("subscribe", "status", "set_auto_background") and not fired.is_set():
            client = RunnerConn(proxy.real)
            try:
                terminal_result.append(client.request({"op": "send", "id": "race", "text": "Terminal work [hold]"}))
            finally:
                client.close()
                fired.set()

    (proxy,) = proxied(sdk, [w.s1], before=intercept)
    try:
        assert board_limit(sdk, 100000)[0] == 200
        assert fired.wait(15), proxy.requests
        assert [reply["ok"] for reply in terminal_result] == [True]
        assert sdk.wait_session(w.name, {"status": "busy"})["status"] == "busy"
        quiet()
        assert (w.sid(), folders(w), attempts(sdk)) == (w.s1, [], [])
        assert controls(sdk, w.s1, "interrupt") == []

        assert fake_op(sdk, w.s1, {"op": "release"}) == {"ok": True}
        b = new_conversation(w)
        assert b != w.s1
        assert len(folders(w)) == 1
    finally:
        proxy.close()


def test_compact_holds_ordinary_sends_and_other_switches(sdk):
    """D11/D12: Other switches defer and a queued send follows the handoff once."""
    w = setup_compact(sdk, "hold")
    no_default_edges(sdk)
    peer, peer_sid = sdk_new(sdk)
    edge(sdk, peer, w.name)
    assert post(sdk, "/api/notes", {"session": w.name, "text": "keep this note"})[0] == 200
    keys = ("id", "notes", "workspaces")
    before = {k: w.session()[k] for k in keys}

    thread, reply = in_background(lambda: clear(sdk, w.name, {"compact": True}))
    assert wait_for(lambda: bool(attempts(sdk)), 15), reply
    [attempt] = attempts(sdk)
    private = attempt["session_id"]
    assert attempt["snapshot_ready"] is True

    sdk.wait_session(w.name, {"running": False})
    send(sdk, w.name, "Send only to the new conversation")
    response = tool_text(call_tool(sdk, peer_sid, "tell", {"to": w.name, "text": "Peer during handoff", "require_ack": True}))
    assert response == (True, f"{w.name} is not running")
    assert restore(sdk, w.name, "v1", timeout=10)[0] == 409
    assert clear(sdk, w.name, {"compact": True}, timeout=10)[0] == 409
    quiet()
    assert (w.sid(), len(inbox(sdk, private))) == (w.s1, 1)
    assert fake_op(sdk, private, {"op": "release"}) == {"ok": True}
    thread.join(LONG)
    assert reply.get("r") == expected(w), reply
    b = new_conversation(w)
    assert wait_for(lambda: "Send only to the new conversation" in inbox(sdk, b), 15), inbox(sdk, b)
    messages = inbox(sdk, b)
    assert HANDOFF in messages[0] and messages.count("Send only to the new conversation") == 1, messages
    assert {k: w.session()[k] for k in keys} == before


def test_startup_handoff_alone_cannot_trigger_a_second_automatic_compact(sdk):
    """D13: A bootstrap above the limit waits for an ordinary turn before compacting again."""
    w = setup_compact(sdk)
    report_context(w, 43210)
    assert board_limit(sdk, 1)[0] == 200
    b = new_conversation(w)
    wait_inbox(sdk, b, 1)
    quiet()
    assert (w.sid(), len(folders(w)), len(attempts(sdk))) == (b, 1, 1)

    held_turn(sdk, w.name, "Ordinary turn after handoff")
    assert fake_op(sdk, b, {"op": "release"}) == {"ok": True}
    row = sdk.wait_board(lambda board: board["sessions"][w.name]["session_id"] not in (w.s1, b))["sessions"][w.name]
    assert row["session_id"] not in (w.s1, b)
    assert len(folders(w)) == 2


def test_failed_automatic_snapshot_does_not_restart_on_every_poll(sdk):
    """D13: A failing snapshot is attempted once for the same conversation and limit."""
    w = setup_compact(sdk)
    report_context(w, 100000)
    (sdk.state / "snapshots").touch()
    assert board_limit(sdk, 100000)[0] == 200
    assert wait_for(lambda: starts(sdk, w.s1) == ["resume", "resume"], 15), starts(sdk, w.s1)
    quiet()
    assert (w.sid(), starts(sdk, w.s1), attempts(sdk)) == (w.s1, ["resume", "resume"], [])


def test_restored_snapshot_waits_for_an_ordinary_turn_before_automatic_compact(sdk):
    """D16: Give the user access to an over-limit snapshot before compacting it again."""
    w = setup_compact(sdk)
    report_context(w, 43210)
    assert board_limit(sdk, 1)[0] == 200
    b = new_conversation(w)
    [startup] = wait_inbox(sdk, b, 1)
    assert HANDOFF in startup
    idle = {"running": True, "status": "idle", "session_id": b}
    assert sdk.wait_session(w.name, idle)["status"] == "idle"

    def restore_after_compact():
        """Retry only while the previous compact still holds the lifecycle action."""
        reply = restore(sdk, w.name, "v1")
        if reply != (409, {"detail": f"{w.name} is busy with a compact"}):
            return reply
        return None

    assert wait_for(restore_after_compact, 15) == (
        200,
        {"ok": True, "message": "restored worker to v1; saved v2", "snapshot": "v2"},
    )
    restored = w.sid()
    assert restored not in (w.s1, b)
    context = {"used": 43210, "window": 200000, "pct": 21.6}
    idle = {"running": True, "status": "idle", "session_id": restored, "context": context}
    row = sdk.wait_session(w.name, idle)
    assert {key: row[key] for key in idle} == idle
    quiet()
    assert (w.sid(), len(folders(w)), len(attempts(sdk))) == (restored, 2, 1)

    held_turn(sdk, w.name, "Ordinary turn in the restored conversation")
    assert w.sid() == restored
    assert fake_op(sdk, restored, {"op": "release"}) == {"ok": True}
    seen = (w.s1, b, restored)
    row = sdk.wait_board(
        lambda board: (session := board["sessions"][w.name])["running"] and session["session_id"] not in seen
    )["sessions"][w.name]
    assert (row["running"], row["session_id"] not in seen, row["compact"]) == (True, True, "handoff")
    assert (len(folders(w)), len(attempts(sdk))) == (3, 2)


def test_automatic_compact_waits_for_final_context(sdk):
    """D17: A delayed low context reading prevents automatic Compact after the turn."""
    w = setup_compact(sdk)
    report_context(w, 100000)
    held_turn(sdk, w.name)
    assert board_limit(sdk, 100000)[0] == 200

    fake = fdir(sdk, w.s1)
    (fake / "context_tokens").write_text("1000")
    (fake / "delay_context").touch()
    assert fake_op(sdk, w.s1, {"op": "release"}) == {"ok": True}

    def result():
        """Return once the fresh context arrives or the old conversation is snapshotted."""
        session = w.session()
        used = (session["context"] or {}).get("used")
        if used == 1000 or folders(w):
            return w.sid(), session["status"], used, folders(w)
        return None

    assert wait_for(result, 12) == (w.s1, "idle", 1000, [])
    quiet()
    assert (w.sid(), folders(w), attempts(sdk)) == (w.s1, [], [])


@pytest.mark.parametrize(
    ("delayed", "used_at_stop"), [(False, 1000), (True, 100000)], ids=["below-limit", "pending-context"]
)
def test_automatic_stop_rechecks_context_after_intervening_turn(sdk, delayed, used_at_stop):
    """D17: A selected stop defers for a lower or pending context reading from a newer turn."""
    w = setup_compact(sdk)
    report_context(w, 100000)
    intervening_turn = threading.Event()
    idle_readings = []

    def intercept(proxy, request):
        """Finish a turn after idle selection and before the runner handles the stop."""
        if request.get("op") != "stop_for_compact" or intervening_turn.is_set():
            return
        fake = fdir(sdk, w.s1)
        (fake / "context_tokens").write_text("1000")
        if delayed:
            (fake / "delay_context").touch()
        client = RunnerConn(proxy.real)
        try:
            reply = client.request({"op": "send", "id": "race", "text": "Terminal work [hold]"})
            assert reply["ok"], reply
            assert fake_op(sdk, w.s1, {"op": "release"}) == {"ok": True}

            def idle_context():
                """Return the runner's displayed reading once the intervening turn is idle."""
                status = client.request({"op": "status"})
                used = (status["context"] or {}).get("used")
                return used if not status["busy"] and used == used_at_stop else None

            idle_readings.append(wait_for(idle_context, 5))
        finally:
            client.close()
            intervening_turn.set()

    (proxy,) = proxied(sdk, [w.s1], before=intercept)
    try:
        assert board_limit(sdk, 100000)[0] == 200
        assert intervening_turn.wait(12), proxy.requests
        assert idle_readings == [used_at_stop]
        assert wait_for(
            lambda: folders(w) or (w.session()["context"] or {}).get("used") == 1000, 12
        )
        quiet()
        assert (w.sid(), folders(w), attempts(sdk)) == (w.s1, [], [])
    finally:
        proxy.close()
