"""End-to-end, unit, property, and structural tests for specs/drop-screen-and-docker.md (D1-D12)."""

from __future__ import annotations

import ast
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from conftest import REPO, Flotilla, _process_start, wait_for
from ctl_fixtures import cli, events_of, post, start
from hypothesis import given
from hypothesis import strategies as st
from night_helpers import seed_events
from processes_fixtures import processes_module
from sdk_fixtures import fake_argv, fake_pid, inbox, runner_sock, sdk, sdk_new, wait_runner  # noqa: F401

from flotilla import cli as cli_mod
from flotilla import control, log, server
from flotilla.infra import doctor, host
from flotilla.lifecycle import snapshots
from flotilla.usage import stats
from flotilla.server import Config
from test_wave2_deploy import FakeDeployEnv


# ---- Shared screen-free PATH fixture (Shared test setup for D2-D5, D8-D11)


@pytest.fixture(scope="module")
def no_screen_sys_path(tmp_path_factory) -> str:
    """A system PATH directory mirroring standard executables EXCEPT `screen`, so `shutil.which('screen')` is None."""
    mirror = tmp_path_factory.mktemp("no-screen-bin")
    seen: set[str] = set()
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_dir or "/flotilla/bin/rtk" in raw_dir:
            continue
        d = Path(raw_dir)
        try:
            if not d.is_dir():
                continue
            entries = list(d.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name == "screen" or name in seen:
                continue
            seen.add(name)
            try:
                os.symlink(entry, mirror / name)
            except OSError:
                continue
    assert shutil.which("screen", path=str(mirror)) is None
    assert shutil.which("git", path=str(mirror)) is not None
    return str(mirror)


def _no_screen_env(f: Flotilla, no_screen_sys_path: str, **extra) -> dict[str, str]:
    env = f.env(**extra)
    env["PATH"] = f"{f.bin}{os.pathsep}{no_screen_sys_path}"
    assert shutil.which("screen", path=env["PATH"]) is None
    return env


def _spawn_unrelated_sleep() -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; print('ok', flush=True); time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stdout.readline().strip() == "ok"
    return proc


def _kill_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _expected_up_lines(port: int) -> set[str]:
    hosts = {socket.gethostname(), socket.gethostname().split(".")[0]}
    return {
        f"started flotilla serve; board on http://127.0.0.1:{port}, from your machine: "
        f"ssh -L {port}:127.0.0.1:{port} {h}"
        for h in hosts
    }


# ---- D2: flotilla up, flotilla down, and foreground flotilla serve lifecycle


def test_d2_up_and_down_full_lifecycle_and_non_loopback_bind(flotilla, no_screen_sys_path):
    """D2: flotilla up starts detached serve with 0600 serve.pid & serve.log, refuses second up, down refuses inside
    session, down stops serve cleanly and reports not running when already stopped; custom bind prints direct URL."""
    env = _no_screen_env(flotilla, no_screen_sys_path)

    r_up = flotilla.cli("up", env=env, timeout=60)
    assert (r_up.returncode, r_up.stderr) == (0, ""), (r_up.stdout, r_up.stderr)
    assert r_up.stdout.strip() in _expected_up_lines(flotilla.port), r_up.stdout

    pid_path = flotilla.state / "serve.pid"
    log_path = flotilla.state / "serve.log"
    assert pid_path.is_file() and stat.S_IMODE(pid_path.stat().st_mode) == 0o600
    assert log_path.is_file() and stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert flotilla.sock.exists()

    serve_pid = host.live_pid(pid_path, tokens=("flotilla", "serve"))
    assert serve_pid is not None and os.getsid(serve_pid) == serve_pid

    # Second flotilla up refused (exit 2)
    r_up2 = flotilla.cli("up", env=env, timeout=20)
    assert (r_up2.returncode, r_up2.stderr.strip()) == (2, "refused: flotilla serve already runs")

    # flotilla down inside a session refused (exit 2), serve stays alive
    r_down_in = flotilla.cli("down", env={**env, "FLOTILLA_NAME": "w1"}, timeout=20)
    assert (r_down_in.returncode, r_down_in.stderr.strip()) == (2, "refused: only the user runs flotilla down")
    assert host.live_pid(pid_path, tokens=("flotilla", "serve")) == serve_pid

    # flotilla down stops serve and removes serve.pid
    r_down = flotilla.cli("down", env=env, timeout=30)
    assert (r_down.returncode, r_down.stdout.strip(), r_down.stderr) == (0, "stopped flotilla serve", "")
    assert wait_for(lambda: _process_start(serve_pid) is None, 5.0, 0.02)
    assert not pid_path.exists()

    # Second flotilla down reports not running (exit 0)
    r_down2 = flotilla.cli("down", env=env, timeout=20)
    assert (r_down2.returncode, r_down2.stdout.strip(), r_down2.stderr) == (0, "flotilla serve is not running", "")

    # Custom FLOTILLA_BIND != 127.0.0.1 prints direct board URL without ssh tunnel hint
    bind_env = {**env, "FLOTILLA_BIND": "127.0.0.2"}
    r_bind = flotilla.cli("up", env=bind_env, timeout=60)
    assert (r_bind.returncode, r_bind.stderr) == (0, ""), (r_bind.stdout, r_bind.stderr)
    assert r_bind.stdout.strip() == f"started flotilla serve; board on http://127.0.0.2:{flotilla.port}"
    r_bind_down = flotilla.cli("down", env=bind_env, timeout=30)
    assert (r_bind_down.returncode, r_bind_down.stdout.strip()) == (0, "stopped flotilla serve")


def test_d2_stale_unrelated_pid_never_signaled_and_down_socket_peer_fallback(flotilla, no_screen_sys_path):
    """D2: stale serve.pid pointing to an unrelated live process is never signaled by up or down; down falls back to
    SO_PEERCRED on state/flotilla.sock when serve.pid is missing."""
    env = _no_screen_env(flotilla, no_screen_sys_path)
    flotilla.state.mkdir(mode=0o700, exist_ok=True)
    pid_path = flotilla.state / "serve.pid"

    innocent = _spawn_unrelated_sleep()
    try:
        istart = _process_start(innocent.pid)
        assert istart is not None

        # 1. flotilla down with unrelated live PID in serve.pid -> does not signal, removes stale file, exits 0
        pid_path.write_text(json.dumps({"pid": innocent.pid, "start": istart, "cmd": "serve"}))
        r_down = flotilla.cli("down", env=env, timeout=20)
        assert (r_down.returncode, r_down.stdout.strip()) == (0, "flotilla serve is not running")
        assert innocent.poll() is None and _process_start(innocent.pid) == istart
        assert not pid_path.exists()

        # 2. flotilla up with unrelated live PID in serve.pid -> does not signal, starts serve, overwrites serve.pid
        pid_path.write_text(json.dumps({"pid": innocent.pid, "start": istart, "cmd": "serve"}))
        r_up = flotilla.cli("up", env=env, timeout=60)
        assert r_up.returncode == 0, r_up.stderr
        assert innocent.poll() is None and _process_start(innocent.pid) == istart
        serve_pid = host.live_pid(pid_path, tokens=("flotilla", "serve"))
        assert serve_pid is not None and serve_pid != innocent.pid

        # 3. Unlink serve.pid -> flotilla down falls back to socket_peer_pid(state/flotilla.sock) and stops serve
        pid_path.unlink()
        assert not pid_path.exists()
        r_down_sock = flotilla.cli("down", env=env, timeout=30)
        assert (r_down_sock.returncode, r_down_sock.stdout.strip()) == (0, "stopped flotilla serve")
        assert wait_for(lambda: _process_start(serve_pid) is None, 5.0, 0.02)
    finally:
        _kill_proc(innocent)


def test_d2_up_failure_cleans_pid_and_foreground_serve_sigterm_unlinks_pid_and_sock(flotilla, no_screen_sys_path):
    """D2: up cleans its own serve.pid on port-taken failure (exit 1); foreground serve writes serve.pid and cleans
    serve.pid + flotilla.sock on SIGTERM (exit 0)."""
    env = _no_screen_env(flotilla, no_screen_sys_path)
    pid_path = flotilla.state / "serve.pid"

    # Port taken -> flotilla up exits 1 with serve.log hint and leaves no serve.pid
    with socket.socket() as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", flotilla.port))
        blocker.listen()
        r_fail = flotilla.cli("up", env=env, timeout=30)
    assert r_fail.returncode == 1, (r_fail.stdout, r_fail.stderr)
    assert r_fail.stderr.strip() == f"flotilla serve did not start; see {flotilla.state}/serve.log"
    assert not pid_path.exists()

    # Foreground flotilla serve writes serve.pid after binding, unlinks serve.pid & flotilla.sock on SIGTERM, exits 0
    proc = flotilla.popen(
        [sys.executable, "-m", "flotilla", "serve"],
        env=env,
        cwd=str(REPO),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert wait_for(lambda: pid_path.exists() and flotilla.sock.exists(), 20.0, 0.02)
    assert host.live_pid(pid_path, tokens=("flotilla", "serve")) == proc.pid
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=15) == 0
    assert not pid_path.exists()
    assert not flotilla.sock.exists()


# ---- D3: Detached setsid runners, env filtering, prompt-file, serve restart survival, zero zombies


def test_d3_detached_runner_env_prompt_serve_restart_survival_and_clean_stop(flotilla, no_screen_sys_path):
    """D3: detached setsid runner writes 0600 .pid/.log, filters env, delivers tricky prompt via unlinked --prompt-file,
    survives serve down+up with identical PID, unlinks .pid/.sock on stop with zero zombies, and prints clean new/resume lines."""
    base_env = _no_screen_env(
        flotilla,
        no_screen_sys_path,
        CLAUDE_FOO="drop-from-serve",
        CLAUDE_CONFIG_DIR="/tmp/keep-claude-cfg",
        CLAUDE_AUTOCOMPACT_PCT_OVERRIDE="77",
        CLAUDE_CODE_AUTO_COMPACT_WINDOW="123456",
        VIRTUAL_ENV="/tmp/fake-venv",
        UV_RUN_RECURSION_DEPTH="2",
        FLOTILLA_TELEGRAM_TOKEN="12345:secret-token",
    )
    r_up = flotilla.cli("up", env=base_env, timeout=60)
    assert r_up.returncode == 0, r_up.stderr
    flotilla.set_password()

    name = flotilla.name()
    tricky_prompt = 'line 1 with "double" & \'single\' $HOME $(uname) \\backslash\nline 2 ' + ("z" * 4096)
    cli_env = {**base_env, "CLAUDE_BAR": "drop-from-cli"}
    r_new = flotilla.cli("new", name, "--prompt", tricky_prompt, env=cli_env, timeout=60)
    assert r_new.returncode == 0, (r_new.stdout, r_new.stderr)
    folder = flotilla.home / "sessions" / name
    assert r_new.stdout.strip() == f"started {name} (claude, SDK) in {folder}"
    assert "screen" not in r_new.stdout.lower()

    fake = flotilla.wait_fake(f"flotilla_{name}", timeout=20)
    sid = fake["session_id"]
    assert wait_runner(flotilla, sid)
    assert flotilla.wait_session(name, {"running": True, "status": "idle"}, timeout=15)

    pid_file = flotilla.state / "run" / f"{sid}.pid"
    log_file = flotilla.state / "run" / f"{sid}.log"
    sock_file = flotilla.state / "run" / f"{sid}.sock"
    assert pid_file.is_file() and stat.S_IMODE(pid_file.stat().st_mode) == 0o600
    assert log_file.is_file() and stat.S_IMODE(log_file.stat().st_mode) == 0o600
    rpid = host.live_pid(pid_file, tokens=("flotilla", "runner", sid))
    assert rpid is not None and os.getsid(rpid) == rpid

    # Environment filtering verified on the spawned driver
    agent_env = fake["env"]
    assert agent_env.get("CLAUDE_CONFIG_DIR") == "/tmp/keep-claude-cfg"
    assert agent_env.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE") == "77"
    assert agent_env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == "123456"
    assert "CLAUDE_FOO" not in agent_env and "CLAUDE_BAR" not in agent_env
    assert "VIRTUAL_ENV" not in agent_env and "UV_RUN_RECURSION_DEPTH" not in agent_env
    assert "FLOTILLA_TELEGRAM_TOKEN" not in agent_env

    # Startup prompt reached driver byte-for-byte unchanged, and --prompt-file was unlinked
    assert wait_for(lambda: flotilla.sdk_inbox(sid) == [tricky_prompt], 15.0, 0.05)
    runner_cmd = host.proc_cmdline(rpid)
    if "--prompt-file" in runner_cmd:
        pfile = Path(runner_cmd[runner_cmd.index("--prompt-file") + 1])
        assert not pfile.exists(), f"--prompt-file {pfile} was not unlinked by runner"

    # Restart serve (down -> up): runner survives with EXACT same PID and serve reconnects
    r_down = flotilla.cli("down", env=base_env, timeout=30)
    assert r_down.returncode == 0, r_down.stderr
    assert host.live_pid(pid_file, tokens=("flotilla", "runner", sid)) == rpid

    r_up2 = flotilla.cli("up", env=base_env, timeout=60)
    assert r_up2.returncode == 0, r_up2.stderr
    assert host.live_pid(pid_file, tokens=("flotilla", "runner", sid)) == rpid
    s_after = flotilla.wait_session(name, {"running": True, "status": "idle"}, timeout=15)
    assert s_after is not None and s_after["running"] is True

    # Stop session -> runner exits cleanly, unlinks .pid & .sock, zero zombie runner remains
    st, body = post(flotilla, f"/api/sessions/{name}/stop", timeout=30)
    assert st == 200, body
    assert flotilla.wait_session(name, {"running": False}, timeout=15)
    assert wait_for(lambda: not pid_file.exists() and not sock_file.exists(), 10.0, 0.05)
    # Verify rpid is completely reaped (not lingering as a zombie in /proc)
    assert wait_for(lambda: not Path(f"/proc/{rpid}").exists(), 10.0, 0.05)

    # Resume prints clean `resumed <name>` without `screen -x` and creates a fresh runner
    r_res = flotilla.cli("resume", name, env=base_env, timeout=60)
    assert r_res.returncode == 0, (r_res.stdout, r_res.stderr)
    assert r_res.stdout.strip() == f"resumed {name}"
    assert wait_runner(flotilla, sid)
    new_rpid = host.live_pid(pid_file, tokens=("flotilla", "runner", sid))
    assert new_rpid is not None and new_rpid != rpid


# ---- D4: Live-host cutover safety for pre-deploy runners without .pid files


def test_d4_pidless_cutover_discovery_machinery_stop_and_reload(flotilla, no_screen_sys_path):
    """D4: restarted serve discovers .pid-less runners via SO_PEERCRED, marks runner+agent as machinery (zero spurious
    jobs), stops one cleanly via socket, and reloads the other onto a fresh setsid runner with .pid and .log."""
    env = _no_screen_env(flotilla, no_screen_sys_path, FLOTILLA_PROCESSES_SECONDS="0.2")
    flotilla.start_server(**{"PATH": env["PATH"], "FLOTILLA_PROCESSES_SECONDS": "0.2"})

    a, sid_a = sdk_new(flotilla, name="cutover-a")
    b, sid_b = sdk_new(flotilla, name="cutover-b")
    pid_a_file = flotilla.state / "run" / f"{sid_a}.pid"
    pid_b_file = flotilla.state / "run" / f"{sid_b}.pid"
    rpid_a = host.live_pid(pid_a_file, tokens=("flotilla", "runner", sid_a))
    rpid_b = host.live_pid(pid_b_file, tokens=("flotilla", "runner", sid_b))
    agent_a = fake_pid(flotilla, sid_a)
    agent_b = fake_pid(flotilla, sid_b)
    assert rpid_a and rpid_b and agent_a and agent_b

    # Simulate pre-deploy runners: unlink both .pid files while runners stay alive, then restart serve
    pid_a_file.unlink()
    pid_b_file.unlink()
    assert not pid_a_file.exists() and not pid_b_file.exists()

    assert flotilla.stop_server() == 0
    flotilla.start_server(password=False, **{"PATH": env["PATH"], "FLOTILLA_PROCESSES_SECONDS": "0.2"})

    # Restarted serve discovers both .pid-less runners via SO_PEERCRED and reports running: true
    assert flotilla.wait_session(a, {"running": True, "status": "idle"}, timeout=15)
    assert flotilla.wait_session(b, {"running": True, "status": "idle"}, timeout=15)
    assert not pid_a_file.exists() and not pid_b_file.exists()

    # Processes sampler treats both .pid-less runners and their agents as machinery (never jobs)
    def sampled_clean():
        body = flotilla.get_json("/api/processes")
        return body if body.get("sampled_ts") is not None else None

    proc_body = wait_for(sampled_clean, 10.0, 0.05)
    assert proc_body is not None
    listed_pids = {p for item in proc_body.get("items", []) for p in item.get("pids", [item.get("pid")])}
    assert {rpid_a, rpid_b, agent_a, agent_b}.isdisjoint(listed_pids), proc_body["items"]

    # Stop .pid-less runner `a` cleanly via socket
    st_stop, body_stop = post(flotilla, f"/api/sessions/{a}/stop", timeout=30)
    assert st_stop == 200, body_stop
    assert flotilla.wait_session(a, {"running": False}, timeout=15)
    assert wait_for(lambda: _process_start(rpid_a) is None, 10.0, 0.05)

    # Reload .pid-less runner `b`: old PID exits, fresh setsid runner starts on same sid_b with .pid and .log
    st_rel, body_rel = post(flotilla, f"/api/sessions/{b}/reload", timeout=60)
    assert st_rel == 200, body_rel
    assert wait_for(lambda: _process_start(rpid_b) is None, 10.0, 0.05)
    assert pid_b_file.is_file()
    assert (flotilla.state / "run" / f"{sid_b}.log").is_file()
    new_rpid_b = host.live_pid(pid_b_file, tokens=("flotilla", "runner", sid_b))
    assert new_rpid_b is not None and new_rpid_b != rpid_b
    assert os.getsid(new_rpid_b) == new_rpid_b
    assert flotilla.wait_session(b, {"running": True, "session_id": sid_b}, timeout=15)


# ---- D5: Runner lifecycle callers without screen


def test_d5_duplicate_name_stopped_reuse_forget_and_rename_without_screen(flotilla, no_screen_sys_path):
    """D5: duplicate live name refused ('the name <n> is taken'), forget refused while running ('<n> is still running'),
    rename keeps runner alive and refuses taken target, stopped name can be reused by new and forgotten once stopped."""
    env = _no_screen_env(flotilla, no_screen_sys_path)
    flotilla.start_server(PATH=env["PATH"])

    w1, sid1 = sdk_new(flotilla, name="w1")
    other, _ = sdk_new(flotilla, name="other")
    rpid1 = flotilla.runner_pid(w1)
    assert rpid1 is not None

    # Duplicate live name refused via CLI and HTTP
    r_dup = flotilla.cli("new", w1, env=env)
    assert (r_dup.returncode, r_dup.stderr.strip()) == (2, f"refused: the name {w1} is taken")
    st_dup, body_dup = post(flotilla, "/api/sessions", {"sessions": [{"name": w1}]})
    assert (st_dup, body_dup) == (200, [{"name": w1, "ok": False, "detail": f"the name {w1} is taken"}])

    # Forget refused while running
    assert post(flotilla, f"/api/sessions/{w1}/forget") == (409, {"detail": f"{w1} is still running"})

    # Rename refuses taken target, succeeds to fresh name keeping runner PID
    assert post(flotilla, f"/api/sessions/{w1}/rename", {"name": other}) == (
        409,
        {"detail": f"the name {other} is taken"},
    )
    assert post(flotilla, f"/api/sessions/{w1}/rename", {"name": "w1-renamed"}) == (
        200,
        {"message": f"renamed {w1} to w1-renamed"},
    )
    assert flotilla.wait_session("w1-renamed", {"running": True, "session_id": sid1}, timeout=10)
    assert flotilla.runner_pid("w1-renamed") == rpid1

    # Stop -> new can reuse the stopped session name
    assert post(flotilla, "/api/sessions/w1-renamed/stop", timeout=30)[0] == 200
    assert flotilla.wait_session("w1-renamed", {"running": False}, timeout=15)
    assert wait_for(lambda: flotilla.runner_pid("w1-renamed") is None, 10.0, 0.05)

    r_reuse = flotilla.cli("new", "w1-renamed", env=env, timeout=60)
    assert r_reuse.returncode == 0, r_reuse.stderr
    assert flotilla.wait_session("w1-renamed", {"running": True}, timeout=15)
    new_rpid = flotilla.runner_pid("w1-renamed")
    assert new_rpid is not None and new_rpid != rpid1

    # Stop again -> forget succeeds
    assert post(flotilla, "/api/sessions/w1-renamed/stop", timeout=30)[0] == 200
    assert flotilla.wait_session("w1-renamed", {"running": False}, timeout=15)
    assert wait_for(lambda: flotilla.runner_pid("w1-renamed") is None, 10.0, 0.05)
    assert post(flotilla, "/api/sessions/w1-renamed/forget") == (200, {"message": "forgot w1-renamed"})


# ---- D6: processes.py machinery_pids, cutover screen parent, stop_process refusal, and Hypothesis property


def _make_proc(m, pid: int, ppid: int, argv: list[str], *, fid: str | None = "s-a", cpu: float = 0.0, mem: int = 100):
    return m.Proc(
        pid=pid,
        ppid=ppid,
        start=pid * 10,
        uid=1000,
        argv=list(argv),
        flotilla_id=fid,
        flotilla_name="a" if fid == "s-a" else ("b" if fid else None),
        container=None,
        cpu_pct=cpu,
        mem_bytes=mem,
        age_seconds=5.0,
    )


def test_d6_machinery_pids_setsid_and_cutover_screen_parent():
    """D6: machinery_pids covers setsid runner+children+non-shell descendants, excludes shells/jobs, and includes only
    an immediate legacy screen/SCREEN parent with matching flotilla_id."""
    m = processes_module()

    # Pure setsid runner (ppid=1)
    procs_setsid = {
        11: _make_proc(m, 11, 1, ["python3", "-m", "flotilla", "runner", "sid"]),
        12: _make_proc(m, 12, 11, ["/usr/local/bin/claude", "--output-format", "stream-json"]),
        13: _make_proc(m, 13, 12, ["npx", "some-mcp"]),
        14: _make_proc(m, 14, 13, ["node", "some-mcp.js"]),
        15: _make_proc(m, 15, 12, ["/bin/bash", "-c", "python train.py"]),
        16: _make_proc(m, 16, 15, ["python", "train.py"]),
        17: _make_proc(m, 17, 11, ["python3", "-m", "flotilla", "mcp-tools"]),
    }
    assert m.machinery_pids(procs_setsid, 11) == {11, 12, 13, 14, 17}

    # Pre-cutover runner whose immediate ppid is SCREEN with SAME flotilla_id -> included
    procs_cutover = {
        10: _make_proc(m, 10, 1, ["SCREEN", "-dmS", "flotilla_a"], fid="s-a"),
        **procs_setsid,
    }
    procs_cutover[11] = procs_cutover[11]._replace(ppid=10)
    assert m.machinery_pids(procs_cutover, 11) == {10, 11, 12, 13, 14, 17}

    # Lowercase screen with SAME flotilla_id -> included
    procs_lower = dict(procs_cutover)
    procs_lower[10] = _make_proc(m, 10, 1, ["/usr/bin/screen", "-dmS", "flotilla_a"], fid="s-a")
    assert m.machinery_pids(procs_lower, 11) == {10, 11, 12, 13, 14, 17}

    # SCREEN parent with DIFFERENT flotilla_id -> NOT included
    procs_other_fid = dict(procs_cutover)
    procs_other_fid[10] = _make_proc(m, 10, 1, ["SCREEN", "-dmS", "flotilla_b"], fid="s-b")
    assert m.machinery_pids(procs_other_fid, 11) == {11, 12, 13, 14, 17}

    # Non-screen parent with SAME flotilla_id -> NOT included
    procs_non_screen_parent = dict(procs_cutover)
    procs_non_screen_parent[10] = _make_proc(m, 10, 1, ["python3", "supervisor.py"], fid="s-a")
    assert m.machinery_pids(procs_non_screen_parent, 11) == {11, 12, 13, 14, 17}


def test_d6_stop_process_refuses_runner_and_agent_machinery(flotilla, no_screen_sys_path):
    """D6: POST /api/processes/stop refuses runner and agent machinery PIDs with 409."""
    env = _no_screen_env(flotilla, no_screen_sys_path, FLOTILLA_PROCESSES_SECONDS="0.2")
    flotilla.start_server(PATH=env["PATH"], FLOTILLA_PROCESSES_SECONDS="0.2")
    name, sid = sdk_new(flotilla, name="worker")
    rpid = flotilla.runner_pid(name)
    apid = fake_pid(flotilla, sid)
    assert rpid and apid
    assert wait_for(lambda: flotilla.get_json("/api/processes").get("sampled_ts") is not None, 10.0, 0.05)

    for target_pid in (rpid, apid):
        st, body = post(
            flotilla,
            "/api/processes/stop",
            {"pid": target_pid, "start": host.proc_start_ticks(target_pid)},
        )
        assert st == 409, (target_pid, st, body)
        assert body == {"detail": f"pid {target_pid} is part of session {name}'s machinery; stop the session instead"}


_SHELL_ARGVS = [["bash", "-c", "x"], ["sh", "-c", "y"], ["/bin/zsh"], ["dash", "-c", "z"], ["fish"]]
_OTHER_ARGVS = [["python3", "-m", "x"], ["sleep", "1"], ["node", "mcp.js"], ["npx", "srv"]]


@st.composite
def _runner_forests(draw):
    n = draw(st.integers(min_value=1, max_value=25))
    pids = [200 + 5 * i for i in range(n)]
    rows = []
    for i, pid in enumerate(pids):
        ppid = draw(st.sampled_from([1] + pids[:i]))
        argv = draw(st.sampled_from(_SHELL_ARGVS + _OTHER_ARGVS))
        fid = draw(st.sampled_from(["s-a", "s-b", None]))
        cpu = float(draw(st.integers(min_value=0, max_value=100)))
        mem = draw(st.integers(min_value=0, max_value=10_000_000))
        rows.append((pid, ppid, argv, fid, cpu, mem))
    rpid = draw(st.sampled_from(pids))
    return rows, rpid


@given(_runner_forests())
def test_d6_property_random_forests_disjoint_machinery_and_job_sums(forest):
    """D6 property: over random forests rooted at runner_pid, attributed non-machinery procs appear in exactly one job,
    machinery is disjoint from job PIDs, and job cpu_pct/mem_bytes equal sums over job pids."""
    m = processes_module()
    rows, rpid = forest
    procs = {pid: _make_proc(m, pid, ppid, argv, fid=fid, cpu=cpu, mem=mem) for pid, ppid, argv, fid, cpu, mem in rows}
    machinery = m.machinery_pids(procs, rpid)
    trees = m.job_trees(procs, machinery)
    seen_counts: dict[int, int] = {}
    for job in trees:
        for pid in job["pids"]:
            seen_counts[pid] = seen_counts.get(pid, 0) + 1
    expected_outside = {pid for pid, p in procs.items() if p.flotilla_id is not None and pid not in machinery}
    assert set(seen_counts) == expected_outside
    assert all(c == 1 for c in seen_counts.values())
    assert machinery.isdisjoint(seen_counts)
    for job in trees:
        members = [procs[pid] for pid in job["pids"]]
        assert job["cpu_pct"] == sum(p.cpu_pct for p in members)
        assert job["mem_bytes"] == sum(p.mem_bytes for p in members)


# ---- D7: Removal of legacy screen-only Adopt / Take over / Convert CLI, HTTP API, symbols, and subprocess calls


def test_d7_removed_cli_commands_exit_2_with_usage(flotilla, no_screen_sys_path):
    """D7: flotilla take-over and flotilla convert are removed; invoking either prints USAGE to stderr and exits 2."""
    env = _no_screen_env(flotilla, no_screen_sys_path)
    for args in (("take-over", "claude-w1"), ("convert", "w1", "--yes")):
        r = flotilla.cli(*args, env=env)
        assert r.returncode == 2, (args, r.returncode, r.stdout, r.stderr)
        assert cli_mod.USAGE.strip() in r.stderr, (args, r.stderr)
    assert "take-over" not in cli_mod.USAGE and "convert" not in cli_mod.USAGE
    assert "take-over" not in cli_mod.OPTIONS and "convert" not in cli_mod.OPTIONS
    assert "take-over" not in cli_mod.POSITIONALS and "convert" not in cli_mod.POSITIONALS


def test_d7_removed_http_routes_return_404(flotilla, no_screen_sys_path):
    """D7: all legacy adopt/take-over/convert/screens HTTP routes return authenticated 404."""
    env = _no_screen_env(flotilla, no_screen_sys_path)
    flotilla.start_server(PATH=env["PATH"])

    for path in ("/api/adoptable", "/api/take-overs", "/api/screens"):
        st, _, _ = flotilla.http(path)
        assert st == 404, (path, st)

    for path in (
        "/api/take-over",
        "/api/take-over-all",
        "/api/sessions/w1/convert",
        "/api/adopt",
        "/api/sessions/w1/takeover",
    ):
        st, body = post(flotilla, path, {})
        assert st == 404, (path, st, body)


def test_d7_dead_symbols_removed_and_zero_screen_subprocesses():
    """D7: dead screen/take-over symbols are removed and zero subprocess calls invoke 'screen' in flotilla/."""
    removed = [
        (host, "parse_screen_ls"),
        (host, "list_screens"),
        (host, "screen_command"),
        (host, "type_into_screen"),
        (host, "CodexCli"),
        (host, "codex_rollouts"),
        (host, "codex_cli"),
        (cli_mod, "SERVE_SCREEN"),
        (server.Server, "adoptable"),
        (server, "adopt_name"),
        (control, "RUNNER_LAUNCH"),
        (control, "convert"),
        (control, "take_over"),
        (control, "take_over_agy"),
        (control, "take_over_codex"),
        (control, "take_over_all"),
        (control, "take_overs"),
        (control, "agy_conversation"),
        (control, "wait_claude_idle"),
        (control, "end_claude"),
        (control, "screen_free"),
        (snapshots, "screen_gone"),
    ]
    still_present = [f"{obj.__name__}.{attr}" for obj, attr in removed if hasattr(obj, attr)]
    assert still_present == [], f"Dead screen/take-over symbols still exist: {still_present}"

    # AST scan across flotilla/**/*.py: zero subprocess/asyncio exec calls with literal "screen"
    offenders: list[str] = []
    for py_file in sorted((REPO / "flotilla").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            fn_name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if fn_name not in {"run", "Popen", "check_output", "check_call", "call", "create_subprocess_exec"}:
                continue
            first_str = None
            if node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    first_str = arg0.value
                elif isinstance(arg0, (ast.List, ast.Tuple)) and arg0.elts:
                    elt0 = arg0.elts[0]
                    if isinstance(elt0, ast.Constant) and isinstance(elt0.value, str):
                        first_str = elt0.value
            if first_str == "screen":
                offenders.append(f"{py_file.relative_to(REPO)}:{node.lineno}")
    assert offenders == [], f"Found subprocess invocations of 'screen': {offenders}"


# ---- D8: Crash-free event-log replay compatibility for historical DBs


def test_d8_historical_screen_events_replay_poll_and_new_events_without_screen(flotilla, no_screen_sys_path):
    """D8: replaying historical DB with kind='screen', missing kind, session_convert, session_rename (with & without
    screen), adopted/takeover/screen events succeeds across fold/stats/board/timeline; legacy session folds stopped and
    /live returns 404; new session_new omits screen (or sets None)."""
    env = _no_screen_env(flotilla, no_screen_sys_path)
    legacy_dir = flotilla.tmp("legacy")
    legacy_dir.mkdir(parents=True)
    conv_dir = flotilla.tmp("converted")
    conv_dir.mkdir(parents=True)

    historical_events = [
        # 1. Historical session_new WITHOUT kind -> folds as kind="screen"
        {
            "ts": "2026-10-01T10:00:00.000Z",
            "type": "session_new",
            "id": "leg-1",
            "name": "old-a",
            "agent": "claude",
            "screen": "claude-old-a",
            "dir": str(legacy_dir),
            "session_id": None,
            "role": "worker",
        },
        # 2. Historical session_new WITH explicit kind="screen"
        {
            "ts": "2026-10-01T10:01:00.000Z",
            "type": "session_new",
            "id": "leg-2",
            "name": "old-b",
            "agent": "claude",
            "kind": "screen",
            "screen": "flotilla_old-b",
            "dir": str(conv_dir),
            "session_id": "conv-old-b",
            "role": "worker",
        },
        # 3. Historical session_convert
        {
            "ts": "2026-10-01T10:02:00.000Z",
            "type": "session_convert",
            "name": "old-b",
            "from_screen": "flotilla_old-b",
            "to": "sdk",
        },
        # 4. Historical session_rename WITH screen field
        {
            "ts": "2026-10-01T10:03:00.000Z",
            "type": "session_rename",
            "old": "old-a",
            "new": "legacy-renamed",
            "screen": "claude-old-a",
        },
        # 5. Historical session_rename WITHOUT screen field
        {
            "ts": "2026-10-01T10:04:00.000Z",
            "type": "session_rename",
            "old": "old-b",
            "new": "converted-renamed",
        },
        # 6. Historical session_state + legacy adopted / takeover / screen event types
        {
            "ts": "2026-10-01T10:05:00.000Z",
            "type": "session_state",
            "name": "legacy-renamed",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": None,
            "cwd": str(legacy_dir),
        },
        {"ts": "2026-10-01T10:06:00.000Z", "type": "adopted", "name": "legacy-renamed", "screen": "claude-old-a"},
        {"ts": "2026-10-01T10:07:00.000Z", "type": "takeover", "name": "converted-renamed", "screen": "flotilla_old-b"},
        {"ts": "2026-10-01T10:08:00.000Z", "type": "screen", "name": "legacy-renamed", "screen": "claude-old-a"},
    ]

    # Direct library replay: EventLog, fold(), resolve_renames(), stats.messages_for_driver()
    db_copy = flotilla.tmp("replay.db")
    ev_log = log.EventLog(db_copy)
    try:
        for ev in historical_events:
            ev_log.append(ev)
        folded = log.fold(ev_log.events)
        assert folded["sessions"]["legacy-renamed"]["kind"] == "screen"
        assert folded["sessions"]["converted-renamed"]["kind"] == "sdk"
        renames = log.resolve_renames(ev_log.events)
        assert isinstance(renames, list) and len(renames) == len(ev_log.events)
        filtered = stats.messages_for_driver(
            [{"id": "m1", "from": "legacy-renamed", "to": "converted-renamed", "text": "hi", "sent": "2026-10-01T10:05:30.000Z"}],
            ev_log.events,
            "claude",
        )
        assert isinstance(filtered, list)
    finally:
        if getattr(ev_log, "db", None) is not None:
            ev_log.db.close()

    # Live serve replay & poll on historical DB with screen-free PATH
    seed_events(flotilla, historical_events)
    flotilla.start_server(PATH=env["PATH"])

    # Server.poll() folds historical kind="screen" as running=False, status="unknown" without calling screen
    leg = flotilla.wait_session("legacy-renamed", {"running": False, "status": "unknown"}, timeout=10)
    assert leg is not None and leg["kind"] == "screen"
    assert (leg["running"], leg["status"]) == (False, "unknown")

    # GET /api/sessions/{legacy}/live returns 404
    st_live, _, _ = flotilla.http("/api/sessions/legacy-renamed/live")
    assert st_live == 404

    # Historical folded board and stats endpoints succeed cleanly
    assert flotilla.http("/api/board")[0] == 200
    assert flotilla.http("/api/stats")[0] == 200

    # New session_new written by Server.new omits "screen" (or sets it to None)
    fresh, _ = sdk_new(flotilla, name="fresh-sdk")
    [fresh_ev] = [e for e in events_of(flotilla, "session_new") if e.get("name") == fresh]
    assert fresh_ev.get("screen") is None, fresh_ev


# ---- D9: doctor 8 tools & deploy_cmd report text


def test_d9_doctor_eight_tools_and_deploy_dry_run_report(tmp_path, monkeypatch):
    """D9: doctor.TOOL_SPECS has exact 8 tools (no screen); doctor_ok needs only git; deploy dry-run prints 'restart
    flotilla serve: yes|no'."""
    expected_specs = [
        ("git", "required"),
        ("claude", "driver"),
        ("codex", "driver"),
        ("agy", "driver"),
        ("opencode", "driver"),
        ("codebase-memory-mcp", "optional"),
        ("rtk", "optional"),
        ("docker", "optional"),
    ]
    assert [(spec.name, spec.category) for spec in doctor.TOOL_SPECS] == expected_specs

    only_git = tmp_path / "only_git"
    only_git.mkdir()
    git_exe = only_git / "git"
    git_exe.write_text('#!/bin/sh\necho "git version 2.45.0"\n')
    git_exe.chmod(0o755)
    base_env = {
        "HOME": str(tmp_path / "home"),
        "FLOTILLA_HOME": str(tmp_path / "fhome"),
        "PATH": str(only_git),
        "PYTHONPATH": str(REPO),
    }
    r_ok = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor", "--json"],
        env=base_env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_ok.returncode == 0, (r_ok.stdout, r_ok.stderr)
    payload = json.loads(r_ok.stdout)
    assert payload["ok"] is True
    assert [(t["name"], t["category"]) for t in payload["tools"]] == expected_specs

    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    r_bad = subprocess.run(
        [sys.executable, "-m", "flotilla", "doctor", "--json"],
        env={**base_env, "PATH": str(empty_bin)},
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert r_bad.returncode == 1
    assert json.loads(r_bad.stdout)["ok"] is False

    # Deploy dry-run text says `restart flotilla serve: yes|no` (no `flotilla-serve` screen wording)
    denv = FakeDeployEnv(monkeypatch)
    try:
        denv.make_branch("feat-be", [({"flotilla/x.py": "X = 1\n"}, "backend change")])
        r_yes = denv.cli("deploy", "feat-be", "--repo", str(denv.repo), "--dry-run")
        assert r_yes.returncode == 0, (r_yes.stdout, r_yes.stderr)
        assert "restart flotilla serve: yes" in r_yes.stdout, r_yes.stdout
        assert "flotilla-serve" not in r_yes.stdout, r_yes.stdout

        denv.make_branch("feat-ui", [({"frontend/src/app.ts": "export const v = 99;\n"}, "ui change")])
        r_no = denv.cli("deploy", "feat-ui", "--repo", str(denv.repo), "--dry-run")
        assert r_no.returncode == 0, (r_no.stdout, r_no.stderr)
        assert "restart flotilla serve: no" in r_no.stdout, r_no.stdout
        assert "flotilla-serve" not in r_no.stdout, r_no.stdout
    finally:
        denv.close()


# ---- D10: Frontend cleanup & historical replay safety


def test_d10_frontend_takeover_removed_and_legacy_screen_copy_clean():
    """D10: TakeOverDialog/TakeOverProgress deleted; take-over/convert/adoptable exports & mock handlers removed; no
    'take it over first' or Screen row; deliverBlocker handles legacy screen sessions cleanly."""
    sessions_dir = REPO / "frontend" / "src" / "entities" / "sessions"
    assert not (sessions_dir / "TakeOverDialog.tsx").exists()
    assert not (sessions_dir / "TakeOverProgress.tsx").exists()

    sessions_page = (sessions_dir / "SessionsPage.tsx").read_text(encoding="utf-8")
    assert "TakeOverDialog" not in sessions_page
    assert "Take over" not in sessions_page

    session_actions = (sessions_dir / "SessionActions.tsx").read_text(encoding="utf-8")
    assert "ConvertStep" not in session_actions
    assert "take-over" not in session_actions
    assert "take it over first" not in session_actions

    operations = (sessions_dir / "operations.tsx").read_text(encoding="utf-8")
    for sym in (
        "takeOver",
        "takeOverAll",
        "useLastTakeOvers",
        "takeOverKey",
        "convertKey",
        "TAKE_OVER_ALL_KEY",
        "TAKE_OVER_TIMEOUT_MS",
    ):
        assert sym not in operations, f"{sym} still in operations.tsx"
    assert "take it over first" not in operations

    model_ts = (sessions_dir / "model.ts").read_text(encoding="utf-8")
    for sym in (
        "Adoptable",
        "TakeOverResult",
        "TakeOverStep",
        "TakeOverProgress",
        "fetchAdoptable",
        "takeOverScreen",
        "fetchTakeOvers",
        "takeOverAll",
        "convertSession",
    ):
        assert sym not in model_ts, f"{sym} still in model.ts"

    overview_tab = (sessions_dir / "OverviewTab.tsx").read_text(encoding="utf-8")
    assert ">Screen<" not in overview_tab and '"Screen"' not in overview_tab

    msg_actions = (REPO / "frontend" / "src" / "entities" / "messages" / "actions.tsx").read_text(encoding="utf-8")
    assert "take it over first" not in msg_actions
    assert "is a legacy inactive session" in msg_actions

    mock_ts = (REPO / "frontend" / "dev" / "mock.ts").read_text(encoding="utf-8")
    for removed_route in ("/api/adoptable", "/api/take-over", "/api/take-over-all"):
        assert removed_route not in mock_ts, f"{removed_route} still in frontend/dev/mock.ts"
    for screen_tool in ("name: 'screen'", 'name: "screen"', '"name": "screen"'):
        assert screen_tool not in mock_ts, f"{screen_tool} still in frontend/dev/mock.ts"


# ---- D11: Zero-screen test harness verification


def test_d11_test_harness_has_zero_screen_binary_calls_and_obsolete_files_removed():
    """D11: test harness files have zero screen binary calls and the 4 obsolete take-over test files are deleted."""
    tests_dir = REPO / "tests"
    for deleted in (
        "test_take_over_checks.py",
        "test_take_over_own_screen.py",
        "test_take_over_progress.py",
        "test_agy_take_over.py",
    ):
        assert not (tests_dir / deleted).exists(), f"{deleted} should be removed"

    forbidden_tokens = (
        'shutil.which("screen")',
        "shutil.which('screen')",
        '"screen", "-ls"',
        '"screen", "-dmS"',
        '"screen", "-S"',
        '"screen", "-wipe"',
        "private_screendir",
        "quit_screens_in",
        "SCREENDIR",
        "def kill_screen",
        "def start_screen",
        "def private_screens",
        "def visible_screens",
    )
    for harness_file in ("conftest.py", "ctl_fixtures.py", "sdk_fixtures.py", "processes_fixtures.py"):
        src = (tests_dir / harness_file).read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in src, f"Forbidden screen token {tok!r} found in tests/{harness_file}"


# ---- D12: Public-clean Docker packaging static & hygiene checks (no docker build in pytest)


def test_d12_dockerfile_compose_and_dockerignore_structure():
    """D12: Dockerfile, docker-compose.yml, and .dockerignore exist at repo root with all required stages, packages,
    non-root user, healthcheck, volumes, and exclusions."""
    dockerfile = REPO / "Dockerfile"
    compose = REPO / "docker-compose.yml"
    dockerignore = REPO / ".dockerignore"
    assert dockerfile.is_file(), "missing Dockerfile at repo root"
    assert compose.is_file(), "missing docker-compose.yml at repo root"
    assert dockerignore.is_file(), "missing .dockerignore at repo root"

    df = dockerfile.read_text(encoding="utf-8")
    for required in (
        "FROM node:22-slim AS frontend",
        "npm ci",
        "npm run build",
        "FROM python:3.13-slim",
        "git",
        "ripgrep",
        "curl",
        "openssh-client",
        "ca-certificates",
        "tini",
        "ghcr.io/astral-sh/uv:latest",
        "flotilla",
        "uv sync --frozen --no-dev --no-install-project",
        "uv sync --frozen --no-dev",
        "USER flotilla",
        "FLOTILLA_HOME=/app",
        "FLOTILLA_BIND=0.0.0.0",
        "FLOTILLA_PORT=8005",
        "EXPOSE 8005",
        'ENTRYPOINT ["tini", "--"]',
        'CMD ["uv", "run", "--no-sync", "flotilla", "serve"]',
    ):
        assert required in df, f"Dockerfile missing required directive/token: {required!r}"
    # Must not install screen
    assert "screen" not in df.lower(), "Dockerfile must not reference GNU screen"

    dc = compose.read_text(encoding="utf-8")
    for required in (
        "flotilla:",
        "build: .",
        "8005:8005",
        "./state:/app/state",
        "./workspaces:/workspaces",
        "./local:/app/local:ro",
        "healthcheck:",
        "127.0.0.1:8005",
    ):
        assert required in dc, f"docker-compose.yml missing required entry: {required!r}"
    assert "200" in dc and "401" in dc, "docker-compose.yml healthcheck must accept HTTP 200 or 401"

    di_lines = {ln.strip().rstrip("/") for ln in dockerignore.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")}
    for excluded in (
        ".git",
        "state",
        "sessions",
        "trial",
        "local",
        ".venv",
        "frontend/node_modules",
        "frontend/dist",
        "specs",
        "decision_log.md",
        ".env",
        ".env.*",
        "graph.json",
    ):
        assert excluded in di_lines, f".dockerignore missing exclusion: {excluded!r}"


def test_d12_docker_files_have_zero_company_specific_strings():
    """D12: Dockerfile, docker-compose.yml, and .dockerignore contain zero company-specific hostnames, usernames, IPs, or repo names."""
    forbidden = [
        "private.example.invalid",
        "example-user",
        "192.0.2.20",
        "example-common",
        "example-etl",
    ]
    for name in ("Dockerfile", "docker-compose.yml", ".dockerignore"):
        path = REPO / name
        assert path.is_file(), f"missing {name}"
        text = path.read_text(encoding="utf-8").lower()
        for bad in forbidden:
            assert bad not in text, f"Forbidden internal string found in {name}"
