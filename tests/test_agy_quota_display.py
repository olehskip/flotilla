"""specs/agy-quota-display.md D1-D4: Antigravity quota display.

D1 idle periodic /usage refresh, D2 stale replay guard and the 5-bucket mapping, D3 an expired window reads 0% / allowed
until the next report (serve, Telegram, frontend), D4 top bar Agy group labels.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from acp_fake import acp_config
from conftest import REPO
from node_runner import run_node_eval
from flotilla.drivers.antigravity import agy_rate_limit_events
from flotilla.coordination.messages import epoch
from flotilla.sdk import take_rate_limit
from flotilla.safety.telegram_commands import usage as telegram_usage
from flotilla.usage.usage_left import usage_left
from test_agy_usage_left import _usage_payload
from test_alert_fixes import make_server
from test_antigravity_driver import DriverEnv

FRONTEND = REPO / "frontend"
SRC = FRONTEND / "src"


def report(kind, utilization, resets_at, status="allowed"):
    """One rate_limit line as a runner sends it to serve."""
    return {
        "type": "rate_limit",
        "rate_limit_type": kind,
        "status": status,
        "utilization": utilization,
        "resets_at": resets_at,
    }


def claude_sid(server):
    return server.log.board["sessions"]["w1"]["session_id"]


def logged(server, kind):
    return [e for e in server.log.events if e["type"] == "rate_limit" and e.get("rate_limit_type") == kind]


def limit_of(server, kind):
    got = {item["type"]: item for item in usage_left(server)["limits"]}
    assert kind in got, usage_left(server)
    return got[kind]


# ---- D1: idle periodic /usage refresh

D1_SCRIPT = """
import asyncio, json, os, sys
from pathlib import Path
from conftest import wait_for
from acp_fake import acp_usage_calls
from flotilla.drivers import antigravity
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import SessionConfig


class E:
    out = Path({out!r})


cfg = SessionConfig(session_id="s-idle", cwd={cwd!r}, serve_socket=Path({sock!r}))
events = []


def rl():
    return [e for e in events if e.get("type") == "rate_limit"]


async def main():
    drv = AntigravityDriver(events.append)
    await drv.start(cfg)
    res = {{"interval": getattr(antigravity, "USAGE_POLL_INTERVAL", None)}}
    try:
        res["reached_3_calls"] = await asyncio.to_thread(wait_for, lambda: len(acp_usage_calls(E())) >= 3, 8.0, 0.05)
        res["reached_3_events"] = await asyncio.to_thread(wait_for, lambda: len(rl()) >= 3, 8.0, 0.05)
    finally:
        await drv.stop()
    res["calls_at_stop"] = len(acp_usage_calls(E()))
    res["events_at_stop"] = len(rl())
    await asyncio.sleep(0.8)  # eight intervals: nothing may probe once stopped
    res["calls_after"] = len(acp_usage_calls(E()))
    res["events_after"] = len(rl())
    res["usage_task_done"] = drv._usage_task is None or drv._usage_task.done()
    res["utilizations"] = [e["utilization"] for e in rl()]
    res["pids_alive"] = [c["pid"] for c in acp_usage_calls(E()) if Path(f"/proc/{{c['pid']}}").exists()]
    print("RESULT" + json.dumps(res))


asyncio.run(main())
"""


def _run_child(code, env_extra, env_path, timeout=40):
    repo_root = Path(__file__).resolve().parent.parent
    child_env = {k: v for k, v in os.environ.items() if k != "FLOTILLA_AGY_USAGE_INTERVAL"}
    child_env.update(env_extra)
    child_env["PATH"] = f"{env_path}:/usr/bin:/bin"
    child_env["PYTHONPATH"] = f"{repo_root}:{repo_root / 'tests'}"
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def test_d1_poll_interval_defaults_to_600_and_reads_env():
    """D1: USAGE_POLL_INTERVAL = seconds("FLOTILLA_AGY_USAGE_INTERVAL", 600)."""
    code = "from flotilla.drivers import antigravity; print(antigravity.USAGE_POLL_INTERVAL)"
    default = _run_child(code, {}, "")
    assert default.returncode == 0, default.stderr
    assert float(default.stdout.strip()) == 600
    overridden = _run_child(code, {"FLOTILLA_AGY_USAGE_INTERVAL": "0.1"}, "")
    assert overridden.returncode == 0, overridden.stderr
    assert float(overridden.stdout.strip()) == 0.1


def test_d1_idle_driver_probes_usage_periodically_and_stops_cleanly(tmp_path):
    """D1: with zero turns sent, a live driver re-runs `agy -p /usage` every USAGE_POLL_INTERVAL (0.1 s here), each
    probe emitting its rate_limit events; stop() ends the loop: no probe, process or task is left running."""
    env = DriverEnv(tmp_path, monkeypatch=None)
    seq = [
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.9}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.8}]),
        _usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.7}]),
    ]
    acp_config(env, usage_sequence=seq)
    code = D1_SCRIPT.format(out=str(env.out), cwd=str(env.cwd), sock=str(env.state / "flotilla.sock"))
    r = _run_child(code, {"FLOTILLA_AGY_USAGE_INTERVAL": "0.1", "HOME": str(env.home)}, env.bin)
    assert r.returncode == 0, (r.stdout, r.stderr)
    line = next(ln for ln in r.stdout.splitlines() if ln.startswith("RESULT"))
    res = json.loads(line[len("RESULT"):])
    assert res["interval"] == 0.1
    assert res["reached_3_calls"], res
    assert res["reached_3_events"], res
    assert res["utilizations"][:3] == [0.1, 0.2, 0.3], res
    assert res["calls_after"] == res["calls_at_stop"], res
    assert res["events_after"] == res["events_at_stop"], res
    assert res["usage_task_done"], res
    assert res["pids_alive"] == [], res


# ---- D2: stale replay guard

T0 = 1_900_000_000  # a fixed window end, far from now: only the order of reports matters here


def test_d2_older_window_than_the_board_is_ignored(tmp_path):
    """D2: a report whose resets_at is more than 60 s before the board's last one for that limit (an unrefreshed or
    reconnecting runner replaying a stale window) logs nothing and leaves the board's limit as it was."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    take_rate_limit(server, report("agy_gemini_5h", 0.30, T0 + 7200), sid)
    before = dict(server.log.board["rate_limits"]["agy_gemini_5h"])
    n_events = len(logged(server, "agy_gemini_5h"))
    take_rate_limit(server, report("agy_gemini_5h", 0.95, T0 + 3600, "allowed_warning"), sid)
    take_rate_limit(server, report("agy_gemini_5h", 0.10, T0, "allowed"), sid)
    assert len(logged(server, "agy_gemini_5h")) == n_events == 1
    assert server.log.board["rate_limits"]["agy_gemini_5h"] == before
    got = limit_of(server, "agy_gemini_5h")
    assert (got["utilization"], got["status"]) == (0.3, "allowed")
    assert epoch(got["resets_at"]) == T0 + 7200


def test_d2_guard_is_per_limit(tmp_path):
    """D2: the guard compares a limit only with its own last report; another limit's older window is accepted."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    take_rate_limit(server, report("agy_gemini_5h", 0.30, T0 + 7200), sid)
    take_rate_limit(server, report("agy_3p_5h", 0.50, T0), sid)
    assert limit_of(server, "agy_3p_5h")["utilization"] == 0.5


def test_d2_newer_window_and_updates_within_the_slack_are_accepted(tmp_path):
    """D2: a later window replaces the last; a window up to 60 s earlier still counts (clock skew); a normal update
    in the same window is taken."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    kind = "agy_gemini_5h"
    take_rate_limit(server, report(kind, 0.30, T0 + 7200), sid)
    # same window, normal update
    take_rate_limit(server, report(kind, 0.45, T0 + 7200), sid)
    assert limit_of(server, kind)["utilization"] == 0.45
    # 30 s earlier (within the 60 s slack): accepted
    take_rate_limit(server, report(kind, 0.55, T0 + 7170), sid)
    got = limit_of(server, kind)
    assert (got["utilization"], epoch(got["resets_at"])) == (0.55, T0 + 7170)
    # a newer window (the old one reset): accepted, even with a lower utilization
    take_rate_limit(server, report(kind, 0.02, T0 + 7200 + 5 * 3600), sid)
    got = limit_of(server, kind)
    assert (got["utilization"], epoch(got["resets_at"])) == (0.02, T0 + 7200 + 5 * 3600)
    assert len(logged(server, kind)) == 4


def test_d2_just_past_the_slack_is_ignored(tmp_path):
    """D2: the guard is `epoch(resets_at) + 60 < epoch(last)`: 61 s earlier is ignored, exactly 60 s earlier is not."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    kind = "agy_3p_weekly"
    take_rate_limit(server, report(kind, 0.30, T0), sid)
    take_rate_limit(server, report(kind, 0.60, T0 - 61), sid)
    assert limit_of(server, kind)["utilization"] == 0.3
    take_rate_limit(server, report(kind, 0.60, T0 - 60), sid)
    assert limit_of(server, kind)["utilization"] == 0.6


def test_d2_guard_needs_both_resets(tmp_path):
    """D2: with no reset time on the last report or on the new one, nothing is compared: the report is taken."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    kind = "agy_gemini_argon_wtu_weekly"
    take_rate_limit(server, report(kind, 0.30, None), sid)
    take_rate_limit(server, report(kind, 0.50, T0), sid)  # last had none
    assert limit_of(server, kind)["utilization"] == 0.5
    take_rate_limit(server, report(kind, 0.70, None), sid)  # new has none
    assert limit_of(server, kind)["utilization"] == 0.7


def test_d2_guard_applies_to_claude_windows_too(tmp_path):
    """D2: the guard is in take_rate_limit, so it holds for every limit type, e.g. the SDK's seven_day."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    take_rate_limit(server, report("seven_day", 0.40, T0 + 86400), sid)
    take_rate_limit(server, report("seven_day", 0.90, T0), sid)
    assert limit_of(server, "seven_day")["utilization"] == 0.4


# ---- D2: the 5-bucket payload of agy -p /usage

FIVE_BUCKETS = [
    ("gemini-weekly", 0.73, "agy_gemini_weekly", "allowed"),
    ("gemini-5h", 0.415, "agy_gemini_5h", "allowed"),
    ("3p-weekly", 0.18, "agy_3p_weekly", "allowed_warning"),
    ("3p-5h", 0.05, "agy_3p_5h", "allowed_warning"),
    ("gemini-argon-wtu-weekly", 0.9, "agy_gemini_argon_wtu_weekly", "allowed"),
]


def test_d2_full_five_bucket_payload_maps_to_exact_types_and_utilization():
    """D2: a full `agy -p /usage` payload with the five buckets gives five rate_limit events with exact types,
    utilization = round(1 - remaining_fraction, 6) and the status thresholds."""
    reset = "2026-12-01T10:00:00Z"
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [
                            {"id": bid, "remaining_fraction": rf, "reset_time": reset}
                            for bid, rf, _, _ in FIVE_BUCKETS
                            if bid.startswith("gemini")
                        ],
                    },
                    {
                        "name": "Claude & GPT",
                        "buckets": [
                            {"id": bid, "remaining_fraction": rf, "reset_time": reset}
                            for bid, rf, _, _ in FIVE_BUCKETS
                            if bid.startswith("3p")
                        ],
                    },
                ]
            },
        },
    }
    got = agy_rate_limit_events(payload)
    want_resets = int(datetime.fromisoformat(reset).timestamp())
    by_type = {e["rate_limit_type"]: e for e in got}
    assert len(got) == 5 and set(by_type) == {t for _, _, t, _ in FIVE_BUCKETS}, got
    for _, rf, kind, status in FIVE_BUCKETS:
        assert by_type[kind] == {
            "type": "rate_limit",
            "rate_limit_type": kind,
            "utilization": round(1 - rf, 6),
            "status": status,
            "resets_at": want_resets,
        }


def test_d2_five_buckets_in_one_group_keep_payload_order():
    """D2: the events come in the payload's order whichever way the buckets are grouped."""
    payload = _usage_payload([
        {"id": bid, "remaining_fraction": rf, "reset_time": "2026-12-01T10:00:00Z"} for bid, rf, _, _ in FIVE_BUCKETS
    ])
    got = agy_rate_limit_events(payload)
    assert [e["rate_limit_type"] for e in got] == [t for _, _, t, _ in FIVE_BUCKETS]
    assert [e["utilization"] for e in got] == [round(1 - rf, 6) for _, rf, _, _ in FIVE_BUCKETS]


# ---- D3: an expired window reads 0% / allowed

HOUR = 3600


def test_d3_expired_window_reads_zero_allowed_keeping_its_metadata(tmp_path):
    """D3: usage_left()["limits"]: a limit whose resets_at is at or before now gives utilization 0.0 and status
    allowed, with resets_at, updated, checked and source_session as they were; the board's stored report and the
    history keep the original values."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    past = int(time.time()) - HOUR
    take_rate_limit(server, report("agy_gemini_5h", 0.97, past, "rejected"), sid)
    take_rate_limit(server, report("agy_3p_weekly", 0.85, past - HOUR, "allowed_warning"), sid)
    stored = dict(server.log.board["rate_limits"]["agy_gemini_5h"])
    found = usage_left(server)
    stored_u = {"agy_gemini_5h": 0.97, "agy_3p_weekly": 0.85}
    for kind, past_at in (("agy_gemini_5h", past), ("agy_3p_weekly", past - HOUR)):
        got = limit_of(server, kind)
        assert got["utilization"] == 0.0 and got["status"] == "allowed", got
        assert epoch(got["resets_at"]) == past_at
        assert got["updated"] and got["checked"]
        assert got["source_session"] == "w1"
        assert [h["utilization"] for h in found["history"] if h["type"] == kind] == [stored_u[kind]]
    assert server.log.board["rate_limits"]["agy_gemini_5h"] == stored
    assert stored["utilization"] == 0.97 and stored["status"] == "rejected"
    assert limit_of(server, "agy_gemini_5h")["updated"] == stored["ts"]


def test_d3_live_window_is_unchanged(tmp_path):
    """D3: a window that has not reset (or has no reset time) keeps its reported utilization and status."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    take_rate_limit(server, report("agy_gemini_5h", 0.97, int(time.time()) + HOUR, "rejected"), sid)
    take_rate_limit(server, report("agy_3p_5h", 0.85, None, "allowed_warning"), sid)
    a = limit_of(server, "agy_gemini_5h")
    b = limit_of(server, "agy_3p_5h")
    assert (a["utilization"], a["status"]) == (0.97, "rejected")
    assert (b["utilization"], b["status"]) == (0.85, "allowed_warning")


def test_d3_window_expiring_turns_to_zero_and_a_newer_report_restores_live_values(tmp_path):
    """D3: a window that ends while serve runs reads 0% from then on; a newer report (the next window) brings back
    live utilization and status."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    kind = "agy_gemini_5h"
    take_rate_limit(server, report(kind, 0.80, int(time.time()) + 2, "allowed_warning"), sid)
    assert limit_of(server, kind)["utilization"] == 0.8
    time.sleep(3.2)
    got = limit_of(server, kind)
    assert (got["utilization"], got["status"]) == (0.0, "allowed")
    take_rate_limit(server, report(kind, 0.12, int(time.time()) + 5 * HOUR), sid)
    got = limit_of(server, kind)
    assert (got["utilization"], got["status"]) == (0.12, "allowed")
    assert epoch(got["resets_at"]) > time.time()


def test_d3_expired_report_is_not_dropped_by_the_stale_guard_chain(tmp_path):
    """D3 with D2: after a window expired, the next window's report (later resets_at) is taken and shows live."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    kind = "agy_3p_5h"
    take_rate_limit(server, report(kind, 0.99, int(time.time()) - 600, "allowed_warning"), sid)
    assert limit_of(server, kind)["utilization"] == 0.0
    take_rate_limit(server, report(kind, 0.01, int(time.time()) + 3 * HOUR), sid)
    got = limit_of(server, kind)
    assert (got["utilization"], got["status"]) == (0.01, "allowed")


def test_d3_telegram_usage_shows_expired_window_as_zero_allowed(tmp_path):
    """D3: Telegram /usage reads from usage_left, so an expired window is `0% used (allowed)` and a live one keeps
    its numbers."""
    server, _ = make_server(tmp_path)
    sid = claude_sid(server)
    take_rate_limit(server, report("agy_gemini_5h", 0.90, int(time.time()) - HOUR, "allowed_warning"), sid)
    take_rate_limit(server, report("agy_3p_weekly", 0.40, int(time.time()) + 24 * HOUR), sid)
    text = telegram_usage(server)
    assert "<b>Antigravity: Gemini (5h)</b> 0% used (allowed), resets " in text, text
    assert "90% used" not in text, text
    assert "<b>Antigravity: Claude &amp; GPT (7d)</b> 40% used (allowed), resets " in text, text


# ---- D3 + D4: the frontend

MODEL = SRC / "entities" / "usage" / "model.ts"
SHELL = SRC / "app" / "Shell.tsx"
PAGE = SRC / "entities" / "usage" / "UsageLeftPage.tsx"


def _block(src, start_pattern):
    """The source of a top-level function from its declaration to the closing brace at column 0."""
    m = re.search(start_pattern + r".*?^\}", src, re.DOTALL | re.MULTILINE)
    assert m, f"no block for {start_pattern}"
    return m.group(0)


def test_d3_model_declares_effective_limit():
    """D3: model.ts exports effectiveLimit(limit, now): a limit that is not current(limit, now) comes back with
    utilization 0 and status 'allowed', the rest as it was."""
    src = MODEL.read_text()
    m = re.search(r"export\s+(?:const|function)\s+effectiveLimit\b(.*?)(?=\n(?:export|/\*\*)\s|\Z)", src, re.DOTALL)
    assert m, "effectiveLimit is not exported from model.ts"
    body = m.group(0)
    assert re.search(r"!\s*current\(\s*limit\s*,\s*now\s*\)", body) or re.search(
        r"current\(\s*limit\s*,\s*now\s*\)\s*\?\s*limit\s*:", body
    ), body
    assert re.search(r"\.\.\.limit\b", body), body
    assert re.search(r"utilization:\s*0\b", body), body
    assert re.search(r"status:\s*'allowed'", body), body


def test_d3_top_bar_maps_through_effective_limit_instead_of_filtering():
    """D3: Shell.tsx TopBarUsage maps limits through effectiveLimit and no longer drops !current limits."""
    src = SHELL.read_text()
    block = _block(src, r"function TopBarUsage\b")
    assert re.search(r"\.map\(\s*\(limit\)\s*=>\s*(?:\w+\.)?effectiveLimit\(\s*limit\s*,\s*now\s*\)\s*\)", block), block
    assert not re.search(r"\.filter\(\s*\(limit\)\s*=>\s*(?:\w+\.)?current\(\s*limit\s*,\s*now\s*\)\s*\)", block), block


def test_d3_limit_bar_uses_effective_limit():
    """D3: UsageLeftPage.tsx LimitBar reads the limit through effectiveLimit(limit, now)."""
    src = PAGE.read_text()
    block = _block(src, r"function LimitBar\b")
    assert re.search(r"effectiveLimit\(\s*\w+\s*,\s*now\s*\)", block), block


NODE_EFFECTIVE = r"""
const fs = require('fs');
const ts = require(process.argv[1]);
const out = ts.transpileModule(fs.readFileSync(process.argv[2], 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const mod = { exports: {} };
const client = { read: path => async () => { throw new Error('Unexpected request to ' + path); } };
new Function('exports', 'require', 'module', out)(mod.exports, () => client, mod);
const { effectiveLimit, current } = mod.exports;
const now = Date.parse('2026-11-19T12:00:00Z');
const base = { type: 'agy_gemini_5h', utilization: 0.9, status: 'allowed_warning', updated: 'u', checked: 'c',
  source_session: 's' };
const past = { ...base, resets_at: Math.floor(now / 1000) - 60 };
const future = { ...base, resets_at: Math.floor(now / 1000) + 3600 };
const none = { ...base, resets_at: null };
console.log(JSON.stringify({
  past: effectiveLimit(past, now),
  pastIso: effectiveLimit({ ...base, resets_at: '2026-11-19T11:00:00Z' }, now),
  future: effectiveLimit(future, now),
  none: effectiveLimit(none, now),
  pastInput: past,
  currentPast: current(past, now),
}));
"""


@pytest.mark.skipif(shutil.which("node") is None or not (FRONTEND / "node_modules" / "typescript").exists(),
                    reason="node or the frontend's typescript is missing")
def test_d3_effective_limit_behaviour():
    """D3: effectiveLimit(limit, now) gives 0 / allowed for an expired window (epoch seconds or ISO), keeps every
    other field, returns live and reset-less limits as they are, and does not mutate its input."""
    r = run_node_eval(
        NODE_EFFECTIVE,
        FRONTEND,
        argv=[str(FRONTEND / "node_modules" / "typescript"), str(MODEL)],
    )
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    past = got["pastInput"]
    assert got["currentPast"] is False
    assert got["past"] == {**past, "utilization": 0, "status": "allowed"}
    assert got["pastIso"]["utilization"] == 0 and got["pastIso"]["status"] == "allowed"
    assert got["pastIso"]["resets_at"] == "2026-11-19T11:00:00Z"
    assert got["future"]["utilization"] == 0.9 and got["future"]["status"] == "allowed_warning"
    assert got["none"]["utilization"] == 0.9 and got["none"]["status"] == "allowed_warning"
    assert past["utilization"] == 0.9 and past["status"] == "allowed_warning"


@pytest.mark.skipif(shutil.which("node") is None or not (FRONTEND / "node_modules" / ".bin" / "tsc").exists(),
                    reason="node or the frontend's tsc is missing")
def test_d3_frontend_typechecks():
    """D3/D4: `tsc --noEmit` passes in frontend/ with the effectiveLimit changes."""
    r = subprocess.run(
        [str(FRONTEND / "node_modules" / ".bin" / "tsc"), "--noEmit"],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_d4_top_bar_agy_group_labels():
    """D4: Keep each top bar label with its quota windows, in display order."""
    src = SHELL.read_text()
    groups = re.findall(r"['\"]?([\w+]+)['\"]?\s*:\s*\{\s*(agy_[^{}]+)\}", src)
    assert [
        (label, re.findall(r"(agy_\w+)\s*:\s*['\"]([^'\"]+)['\"]", windows))
        for label, windows in groups
    ] == [
        ("Gemini", [("agy_gemini_5h", "5h"), ("agy_gemini_weekly", "7d")]),
        ("Claude+GPT", [("agy_3p_5h", "5h"), ("agy_3p_weekly", "7d")]),
        ("Argon", [("agy_gemini_argon_wtu_weekly", "7d")]),
    ]
