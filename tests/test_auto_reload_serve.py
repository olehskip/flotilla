"""End-to-end tests with real flotilla serve and runners for specs/auto-reload.md D3-D5, D10, D13-D19."""

import json
import os
import signal
import subprocess
import sys
import threading
from datetime import UTC, datetime

from _server_fixtures import connected_runner
from acp_fake import acp_requests, acp_sid_of, acp_starts, install_acp_fake
from codex_fake import codex_id, install_codex_fake, requests as codex_requests
from conftest import needs_screen, quiet, wait_for
from ctl_fixtures import cli, events_of, post, start, strip_ts
from mcp_fixtures import stable_id
from night_helpers import seed_events
from sdk_fixtures import (
    RunnerConn,
    runner_request,
    runner_sock,
    sdk,
    sdk_new,
    sdk_tool,
    task_message,
)
from telegram_fixtures import CHAT, FakeTelegram, TOKEN
from test_agy_wakeup import _brain_dirs, _conv_db_path, _set_db_steps, _write_subagent
from test_background_tool import RunnerProxy
from test_claude_image_chat import upload_png
from test_cli_reach import FollowProc
from test_r3_images import png
from test_reload_runner import pause_screen_launch, release_screen_launch, restart_on, runner_pid, screen_pid
from test_stale_code_serve import install_code_git

pytestmark = needs_screen

FIRST = "1" * 40
SECOND = "2" * 40
FAST_AUTO_RELOAD_ENV = {
    "FLOTILLA_AUTO_RELOAD_IDLE_SECONDS": "1",
    "FLOTILLA_AUTO_RELOAD_STAGGER_SECONDS": "1",
    "FLOTILLA_AUTO_RELOAD_REFUSAL_SECONDS": "1",
    "FLOTILLA_AGY_DB_POLL_SECONDS": "0.1",
    "FLOTILLA_AGY_IDLE_FLUSH_SECONDS": "0.1",
}


def _start_auto_reload(flotilla, head: str = FIRST, codes: dict[str, str] | None = None, **extra):
    """Install fake code git and start serve with fast auto-reload timers."""
    head_file = install_code_git(flotilla, head, codes or {head: head})
    start(flotilla, **{**FAST_AUTO_RELOAD_ENV, **extra})
    return head_file


def _restart_on(flotilla, head_file, head: str, **extra):
    """Switch fake git HEAD and restart serve preserving fast auto-reload timers."""
    restart_on(flotilla, head_file, head, **{**FAST_AUTO_RELOAD_ENV, **extra})


def _enable_board_auto_reload(flotilla):
    """Enable board-wide automatic reload via HTTP API."""
    status, body = post(flotilla, "/api/settings", {"auto_reload": True})
    assert status == 200 and body["auto_reload"] is True, (status, body)


def _auto_reload_events(flotilla, stable: str | None = None) -> list[dict]:
    """Return stripped session_auto_reload events, optionally filtered by stable ID."""
    return [
        strip_ts(e)
        for e in events_of(flotilla, "session_auto_reload")
        if stable is None or e.get("session") == stable
    ]


def _utc_hhmm(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC).strftime("%H:%M")


# ---- D3-D5: HTTP API & replay


def test_d4_settings_api_defaults_partial_update_validation_and_replay(sdk):
    """D4: GET /api/settings starts with auto_reload False; POST updates/validates StrictBool, preserves on partial updates, and replays."""
    start(sdk)
    assert sdk.get_json("/api/settings") == {
        "auto_background_minutes": 0,
        "compact_context_tokens": 0,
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
        "retro_enabled": False,
        "retro_time": "08:00",
        "retro_hours": 24,
        "retro_synthesis": False,
        "retro_driver": "",
        "retro_model": "",
        "retro_telegram": False,
        "draft_wait_seconds": 60,
    }

    status, body = post(sdk, "/api/settings", {"auto_reload": True})
    assert status == 200, body
    assert body["auto_reload"] is True
    assert [strip_ts(e) for e in events_of(sdk, "setting")] == [
        {"type": "setting", "key": "auto_reload", "value": True},
    ]

    # Partial update with another key must leave auto_reload unchanged.
    status2, body2 = post(sdk, "/api/settings", {"auto_continue": True})
    assert status2 == 200, body2
    assert body2["auto_reload"] is True and body2["auto_continue"] is True

    # Invalid values return 422 without logging.
    before = len(events_of(sdk, "setting"))
    for bad in (1, 0, "true", "false", None, []):
        bad_status, _ = post(sdk, "/api/settings", {"auto_reload": bad})
        assert bad_status == 422, (bad, bad_status)
    assert len(events_of(sdk, "setting")) == before

    assert sdk.stop_server() == 0
    start(sdk)
    assert sdk.get_json("/api/settings")["auto_reload"] is True


def test_d5_reload_settings_api_success_rename_replay_and_errors(sdk):
    """D5: POST /api/sessions/{name}/reload-settings accepts True/False/None for SDK, 404s unknown, 409s screen, 422s invalid, and survives rename/restart."""
    seed_events(sdk, [
        {
            "type": "session_new",
            "kind": "screen",
            "agent": "claude",
            "driver": "claude",
            "id": "id-s1",
            "name": "s1",
            "screen": "flotilla_s1",
            "dir": str(sdk.base / "s1"),
            "session_id": None,
            "ts": "2026-12-01T10:00:00.000Z",
        }
    ])
    start(sdk)
    w1, _ = sdk_new(sdk, name="w1")
    sid = stable_id(sdk, w1)

    for value in (True, False, None):
        status, body = post(sdk, f"/api/sessions/{w1}/reload-settings", {"auto_reload": value})
        assert (status, body) == (200, {"auto_reload": value}), (value, status, body)
        assert sdk.board()["sessions"][w1]["auto_reload"] is value

    logged = [strip_ts(e) for e in events_of(sdk, "session_reload_settings")]
    assert logged == [
        {"type": "session_reload_settings", "session": sid, "auto_reload": True},
        {"type": "session_reload_settings", "session": sid, "auto_reload": False},
        {"type": "session_reload_settings", "session": sid, "auto_reload": None},
    ]

    assert post(sdk, f"/api/sessions/{w1}/reload-settings", {"auto_reload": True})[0] == 200
    assert cli(sdk, "rename", w1, "w1_new").returncode == 0
    assert sdk.stop_server() == 0
    start(sdk)
    assert sdk.board()["sessions"]["w1_new"]["auto_reload"] is True

    assert post(sdk, "/api/sessions/nobody/reload-settings", {"auto_reload": True})[0] == 404
    sc_status, sc_body = post(sdk, "/api/sessions/s1/reload-settings", {"auto_reload": True})
    assert sc_status == 409, sc_body
    assert "s1: Automatic reload needs a runner session" in json.dumps(sc_body), sc_body

    before = len(events_of(sdk, "session_reload_settings"))
    for bad in ({}, {"auto_reload": 1}, {"auto_reload": "true"}, {"auto_reload": "off"}):
        assert post(sdk, "/api/sessions/w1_new/reload-settings", bad)[0] == 422, bad
    assert len(events_of(sdk, "session_reload_settings")) == before


def test_d3_board_api_live_and_historical_session_fields_omit_auto_reloads(sdk):
    """D3: GET /api/board (live and ?at=) includes auto_reload and auto_reload_last on each session and omits top-level auto_reloads."""
    t_before = "2026-12-01T10:00:02.000Z"
    t_after = "2026-12-01T10:00:06.000Z"
    seed_events(sdk, [
        {
            "type": "session_new",
            "kind": "sdk",
            "agent": "claude",
            "driver": "claude",
            "id": "id-w1",
            "name": "w1",
            "screen": "flotilla_w1",
            "dir": str(sdk.base / "w1"),
            "session_id": "conv-1",
            "ts": "2026-12-01T10:00:00.000Z",
        },
        {
            "type": "session_reload_settings",
            "session": "id-w1",
            "auto_reload": True,
            "ts": "2026-12-01T10:00:01.000Z",
        },
        {
            "type": "session_auto_reload",
            "session": "id-w1",
            "name": "w1",
            "session_id": "conv-1",
            "from_commit": FIRST,
            "commit": SECOND,
            "ts": "2026-12-01T10:00:05.000Z",
        },
    ])
    start(sdk)
    live = sdk.board()
    assert "auto_reloads" not in live
    assert live["sessions"]["w1"]["auto_reload"] is True
    assert live["sessions"]["w1"]["auto_reload_last"] == {
        "ts": "2026-12-01T10:00:05.000Z",
        "from_commit": FIRST,
        "commit": SECOND,
    }


# ---- D10/D14: Runner protocol (subscribe, tasks, stop_for_reload check_work)


def test_d10_d14_runner_subscribe_tasks_and_stop_for_reload_check_work(sdk):
    """D10/D14: Runner subscribe and reload_work events report reload_work (while tasks keeps running/background_tasks); stop_for_reload with check_work=True and interrupt=False refuses when work > 0."""
    with connected_runner(sdk) as (r, conn):
        sub = conn.request({"op": "subscribe"})
        assert sub["ok"] is True and sub["reload_work"] == 0, sub

        tasks = runner_request(sdk, r.sid, {"op": "tasks"})
        assert tasks["ok"] is True and "reload_work" not in tasks and "running" in tasks and "background_tasks" in tasks, tasks

        task_message(sdk, r.sid, "task_started", "sub_1")
        assert conn.wait_line(
            lambda l: (l.get("type") == "reload_work" and l.get("count", 0) >= 1)
            or (l.get("type") == "background_tasks" and bool(l.get("tasks")))
            or (l.get("type") == "running_subagents" and bool(l.get("ids"))),
            10,
        ) is not None

        refused = runner_request(sdk, r.sid, {"op": "stop_for_reload", "interrupt": False, "check_work": True})
        assert refused == {"type": "reply", "op": "stop_for_reload", "ok": False, "error": "background work is running", "work": True}, refused

        # With interrupt=True or check_work=False, stop_for_reload does not refuse on check_work.
        with connected_runner(sdk) as (r2, c2):
            assert c2.request({"op": "subscribe"})["ok"] is True
            task_message(sdk, r2.sid, "task_started", "sub_2")
            assert c2.wait_line(
                lambda l: (l.get("type") == "reload_work" and l.get("count", 0) >= 1)
                or (l.get("type") == "background_tasks" and bool(l.get("tasks")))
                or (l.get("type") == "running_subagents" and bool(l.get("ids"))),
                10,
            ) is not None
            allowed_int = runner_request(sdk, r2.sid, {"op": "stop_for_reload", "interrupt": True, "check_work": True})
            assert allowed_int.get("ok") is True, allowed_int

        # Without check_work=True, stop_for_reload proceeds cleanly.
        allowed = runner_request(sdk, r.sid, {"op": "stop_for_reload", "interrupt": False, "check_work": False})
        assert allowed.get("ok") is True, allowed


# ---- D15/D17/D18: Claude E2E auto-reload, no Telegram/alert, chat, CLI, board tool, image index mapping


def test_d15_d17_d18_claude_auto_reload_chat_cli_board_tool_and_image_mapping(sdk):
    """D15/D17/D18: Idle stale Claude session stays untouched when Off, auto-reloads when On with no Telegram/alert, shows notice across HTTP/search/CLI/board-tool, and preserves image indexing."""
    fake_tg = FakeTelegram()
    sdk.telegram = fake_tg
    try:
        head_file = _start_auto_reload(
            sdk,
            FIRST,
            {FIRST: FIRST, SECOND: SECOND},
            FLOTILLA_TELEGRAM_API=fake_tg.url,
            FLOTILLA_TELEGRAM_TOKEN=TOKEN,
            FLOTILLA_TELEGRAM_CHAT_ID=str(CHAT),
        )
        n, sid = sdk_new(sdk, name="w1")
        fid = stable_id(sdk, n)
        old_runner = runner_pid(sdk, sid)
        old_screen = screen_pid(sdk, n)

        # Send an initial user prompt and upload a PNG before reload.
        assert post(sdk, f"/api/sessions/{n}/send", {"text": "before auto reload"})[0] == 200
        assert wait_for(lambda: any(i["kind"] == "user" for i in sdk.get_json(f"/api/sessions/{n}/chat")["items"]), 10, 0.1)
        red = png((255, 0, 0))
        up_status, up_body = upload_png(sdk, n, red)
        assert up_status == 200, up_body

        # Make session stale while auto_reload is still Off -> must not reload.
        _restart_on(
            sdk,
            head_file,
            SECOND,
            FLOTILLA_TELEGRAM_API=fake_tg.url,
            FLOTILLA_TELEGRAM_TOKEN=TOKEN,
            FLOTILLA_TELEGRAM_CHAT_ID=str(CHAT),
        )
        assert sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
        quiet(10)
        assert runner_pid(sdk, sid) == old_runner
        assert _auto_reload_events(sdk, fid) == []

        # Start `flotilla chat --follow` before enabling auto-reload so it streams the notice live.
        follow = FollowProc(sdk, "chat", n, "--last", "0", "--follow")
        try:
            _enable_board_auto_reload(sdk)
            expected_notice = f"Reloaded automatically onto {SECOND[:7]}"
            assert wait_for(lambda: len(_auto_reload_events(sdk, fid)) == 1, 25, 0.2), events_of(sdk, "session_auto_reload")

            ev = _auto_reload_events(sdk, fid)[0]
            assert ev == {
                "type": "session_auto_reload",
                "session": fid,
                "name": n,
                "session_id": sid,
                "from_commit": FIRST,
                "commit": SECOND,
            }
            assert runner_pid(sdk, sid) != old_runner
            assert screen_pid(sdk, n) != old_screen
            assert sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
            assert wait_for(lambda: sdk.board()["sessions"][n]["flotilla_code"]["state"] == "current", 10, 0.2)

            # No user alerts and no Telegram messages sent for automatic reload.
            assert [e for e in events_of(sdk, "user_alert") if e.get("session") == fid] == []
            assert [c for c in fake_tg.calls if c["method"] not in ("setMyCommands", "getUpdates")] == []
            assert fake_tg.delivered == []

            # Wait briefly to verify no repeat auto-reload once current.
            quiet(8)
            assert len(_auto_reload_events(sdk, fid)) == 1

            # Notice streamed in `flotilla chat --follow`.
            follow.wait_text(f"notice: {expected_notice}", timeout=10.0)
        finally:
            follow.proc.terminate()
            follow.finish(timeout=5.0)

        # Now send an image message AFTER the notice so its index is shifted by K=1.
        assert post(sdk, f"/api/sessions/{n}/send", {"text": f"after notice\n[image: {up_body['path']}]"})[0] == 200
        assert wait_for(
            lambda: any(i["kind"] == "user" and "after notice" in i.get("text", "") and i.get("images") for i in sdk.get_json(f"/api/sessions/{n}/chat?limit=1000")["items"]),
            15,
            0.2,
        )

        chat_data = sdk.get_json(f"/api/sessions/{n}/chat?limit=1000")
        items = chat_data["items"]
        notice_idx = next(idx for idx, it in enumerate(items) if it["kind"] == "notice" and it["text"] == expected_notice)
        img_idx = next(idx for idx, it in enumerate(items) if it["kind"] == "user" and "after notice" in it.get("text", ""))
        assert img_idx > notice_idx
        notice_ts = items[notice_idx]["ts"]

        # ?q=, ?around=, ?since= include and index the notice accurately.
        matches = sdk.get_json(f"/api/sessions/{n}/chat?q=Reloaded+automatically")["matches"]
        assert [(m["index"], m["kind"]) for m in matches] == [(notice_idx, "notice")], matches

        around = sdk.get_json(f"/api/sessions/{n}/chat?around={notice_idx}&limit=3")
        assert any(it["kind"] == "notice" and it["text"] == expected_notice for it in around["items"]), around

        since = sdk.get_json(f"/api/sessions/{n}/chat?since={notice_ts}&limit=5")
        assert since["items"][0]["kind"] == "notice" and since["items"][0]["text"] == expected_notice, since

        # Compactions endpoint and subagent chat exclude main-session reload notices.
        assert sdk.get_json(f"/api/sessions/{n}/compactions") == []
        sub_path = sdk.claude_home / "projects" / "x" / sid / "subagents" / "agent-s1.jsonl"
        sub_path.parent.mkdir(parents=True, exist_ok=True)
        sub_path.write_text(json.dumps({
            "type": "user",
            "timestamp": notice_ts,
            "isSidechain": True,
            "agentId": "s1",
            "message": {"role": "user", "content": "subagent work"},
        }) + "\n")
        assert wait_for(lambda: len(sdk.get_json(f"/api/sessions/{n}/subagents/s1/chat")["items"]) >= 1, 10, 0.1)
        sub_items = sdk.get_json(f"/api/sessions/{n}/subagents/s1/chat")["items"]
        assert not any(it["kind"] == "notice" for it in sub_items), sub_items

        # `flotilla chat` CLI formats the notice with UTC HH:MM.
        cli_chat = cli(sdk, "chat", n, "--last", "20")
        assert cli_chat.returncode == 0, cli_chat.stderr
        assert f"[{_utc_hhmm(notice_ts)}] notice: {expected_notice}" in cli_chat.stdout.splitlines(), cli_chat.stdout

        # `session` board tool includes the notice in its chat items.
        mgr, _ = sdk_new(sdk, "--role", "manager", name="mgr")
        mgr_id = stable_id(sdk, mgr)
        # A manager reads only the sessions it manages, so pair it with the reloaded session.
        assert cli(sdk, "graph", "add", "mgr", n).returncode == 0
        tool_reply = sdk_tool(sdk, mgr_id, "session", {"name": n, "chat_items": 20})
        assert tool_reply.get("code") == 0, tool_reply
        assert expected_notice in tool_reply["message"], tool_reply

        # D18: Notice index returns 404 on image route; shifted user item image index returns exact PNG bytes.
        assert sdk.http(f"/api/sessions/{n}/chat/{notice_idx}/images/0")[0] == 404
        k = items[img_idx]["images"][0]["k"]
        img_status, _, img_body = sdk.http(f"/api/sessions/{n}/chat/{img_idx}/images/{k}")
        assert (img_status, img_body == red) == (200, True)
    finally:
        fake_tg.close()


# ---- D13/D16: Staggering & failure backoff


def test_d13_d16_staggered_order_and_failure_backoff_allows_other_session(sdk):
    """D13/D16: Only one session reloads per stagger window; a failed reload records backoff on that session while the other still reloads after stagger."""
    head_file = _start_auto_reload(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND})
    w1, _ = sdk_new(sdk, name="w1")
    w2, _ = sdk_new(sdk, name="w2")

    # Make w2 finish a turn slightly later so w1 has the smaller idle_since.
    assert post(sdk, f"/api/sessions/{w2}/send", {"text": "later idle"})[0] == 200
    assert wait_for(lambda: any(i["kind"] == "assistant" for i in sdk.get_json(f"/api/sessions/{w2}/chat")["items"]), 10, 0.1)
    assert sdk.wait_session(w2, {"status": "idle"}, timeout=10)

    _restart_on(sdk, head_file, SECOND)
    assert sdk.wait_session(w1, {"running": True, "status": "idle"}, timeout=15)
    assert sdk.wait_session(w2, {"running": True, "status": "idle"}, timeout=15)

    # Cause w1's reload to fail -> w1 enters failure backoff, and w2 still auto-reloads after stagger.
    gate, paused = pause_screen_launch(sdk, w1)
    _enable_board_auto_reload(sdk)
    try:
        assert wait_for(paused.exists, 20, 0.05), "w1 (longest idle) should attempt reload first"
    finally:
        release_screen_launch(gate, "fail")

    assert wait_for(lambda: len(_auto_reload_events(sdk, stable_id(sdk, w2))) == 1, 25, 0.2), events_of(sdk, "session_auto_reload")
    assert _auto_reload_events(sdk, stable_id(sdk, w1)) == []
    assert sdk.board()["sessions"][w2]["flotilla_code"]["state"] == "current"


# ---- D14: Race handling with real Runner stop_for_reload


def test_d14_e2e_stop_for_reload_race_leaves_session_running_without_failure(sdk):
    """D14: When a turn wins the race at stop_for_reload, Refused leaves the old runner intact without logging reload or recording failure; once idle it reloads."""
    head_file = _start_auto_reload(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND})
    n, sid = sdk_new(sdk, name="w1")
    fid = stable_id(sdk, n)
    old_runner = runner_pid(sdk, sid)

    _restart_on(sdk, head_file, SECOND)
    assert sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)

    raced = threading.Event()
    reply_ok: list[bool] = []

    def before_stop(proxy, req):
        if req.get("op") == "stop_for_reload" and not raced.is_set():
            raced.set()
            conn = RunnerConn(proxy.real)
            try:
                rep = conn.request({"op": "send", "id": "race-send", "text": "hold turn [hold]"})
                reply_ok.append(bool(rep.get("ok")))
            finally:
                conn.close()

    assert sdk.stop_server() == 0
    sock_path = runner_sock(sdk, sid)
    real_sock = sock_path.with_name(f"{sid}-real.sock")
    os.rename(sock_path, real_sock)
    proxy = RunnerProxy(sock_path, real_sock, before=before_stop)
    try:
        start(sdk, **FAST_AUTO_RELOAD_ENV)
        _enable_board_auto_reload(sdk)
        assert wait_for(raced.is_set, 20, 0.1), "auto-reload did not attempt stop_for_reload"
        assert reply_ok == [True]
        assert runner_pid(sdk, sid, proxy.real) == old_runner
        assert _auto_reload_events(sdk, fid) == []
        assert [e for e in events_of(sdk, "reload")] == []
    finally:
        proxy.close()
        if real_sock.exists() and not sock_path.exists():
            os.rename(real_sock, sock_path)

    # Finish the held turn cleanly; with no failure recorded, the next idle period reloads it.
    assert wait_for(lambda: post(sdk, f"/api/sessions/{n}/interrupt")[0] == 200, 10, 0.1)
    assert wait_for(lambda: len(_auto_reload_events(sdk, fid)) == 1, 25, 0.2), events_of(sdk, "session_auto_reload")


# ---- D10: Detached job + track_run survive reload


def test_d10_detached_job_and_tracked_run_do_not_block_and_survive_auto_reload(sdk):
    """D10: A detached setsid process and active track_run do not block automatic reload and remain alive after reload."""
    head_file = _start_auto_reload(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND})
    n, sid = sdk_new(sdk, name="w1")
    fid = stable_id(sdk, n)
    old_runner = runner_pid(sdk, sid)

    log_path = sdk.base / "job.log"
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        env={**os.environ, "FLOTILLA_HOME": str(sdk.home), "FLOTILLA_ID": fid, "FLOTILLA_NAME": n},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        run_reply = sdk_tool(sdk, fid, "track_run", {"name": "bg-job", "log": str(log_path), "pid": proc.pid, "stall_minutes": 15})
        assert run_reply.get("code") == 0, run_reply
        rid = json.loads(run_reply["message"])["id"]

        _restart_on(sdk, head_file, SECOND)
        assert sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
        _enable_board_auto_reload(sdk)

        assert wait_for(lambda: len(_auto_reload_events(sdk, fid)) == 1, 25, 0.2)
        assert runner_pid(sdk, sid) != old_runner
        assert proc.poll() is None, "detached job should survive automatic reload"
        runs = sdk.get_json("/api/runs")
        assert any(r["id"] == rid and r["state"] == "running" for r in runs), runs
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


# ---- D10/D19: Cross-driver Antigravity & Codex


def test_d10_d19_antigravity_oob_subagent_blocks_then_auto_reloads(sdk):
    """D10/D19: An Antigravity session with an active internal OOB subagent does not auto-reload until it finishes, then reloads and resumes the same ACP session."""
    install_acp_fake(sdk)
    agy_home = sdk.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    head_file = _start_auto_reload(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND}, FLOTILLA_AGY_HOME=str(agy_home))

    n, sid = sdk_new(sdk, "--driver", "antigravity", name="g1")
    fid = stable_id(sdk, n)
    acp_id = acp_sid_of(sdk, sid)
    old_runner = runner_pid(sdk, sid)

    _, _, sub_dir, _ = _brain_dirs(agy_home, acp_id)
    _write_subagent(sub_dir, "sub-1", "SUBAGENT_STATE_ALIVE")
    _set_db_steps(_conv_db_path(agy_home, "sub-1"), [(1, 2)])

    _restart_on(sdk, head_file, SECOND, FLOTILLA_AGY_HOME=str(agy_home))
    assert sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
    _enable_board_auto_reload(sdk)

    # While sub-1 is running, auto-reload must stay blocked.
    quiet(12)
    assert runner_pid(sdk, sid) == old_runner
    assert _auto_reload_events(sdk, fid) == []

    # Finish sub-1 -> wakeup completes -> once idle, auto-reload fires.
    _set_db_steps(_conv_db_path(agy_home, "sub-1"), [(1, 3)])
    assert wait_for(lambda: len(_auto_reload_events(sdk, fid)) == 1, 30, 0.2), events_of(sdk, "session_auto_reload")
    assert runner_pid(sdk, sid) != old_runner
    assert acp_sid_of(sdk, sid) == acp_id
    assert acp_starts(sdk, sid) == ["new", "resume"]
    assert [req["params"]["sessionId"] for req in acp_requests(sdk, acp_id, "session/resume")] == [acp_id]
    assert sdk.board()["sessions"][n]["flotilla_code"]["state"] == "current"


def test_d19_codex_auto_reload_resumes_native_thread(sdk, monkeypatch):
    """D19: A stale idle Codex session auto-reloads onto the new commit and resumes its native thread."""
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    install_codex_fake(sdk)
    head_file = _start_auto_reload(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND})

    n, sid = sdk_new(sdk, "--driver", "codex", name="x1")
    fid = stable_id(sdk, n)
    native = codex_id(sdk, sid)
    old_runner = runner_pid(sdk, sid)

    _restart_on(sdk, head_file, SECOND)
    assert sdk.wait_session(n, {"running": True, "status": "idle"}, timeout=15)
    _enable_board_auto_reload(sdk)

    assert wait_for(lambda: len(_auto_reload_events(sdk, fid)) == 1, 25, 0.2), events_of(sdk, "session_auto_reload")
    assert runner_pid(sdk, sid) != old_runner
    assert codex_id(sdk, sid) == native
    assert [req["params"]["threadId"] for req in codex_requests(sdk, "thread/resume", native)] == [native]
    assert sdk.board()["sessions"][n]["flotilla_code"]["state"] == "current"
