"""Tests for specs/oom-kill-alerts.md (D1-D14): Kernel and Docker OOM-kill alerts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from functools import partial
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import REPO
from hypothesis import given
from hypothesis import strategies as st
from inproc_fixtures import InprocFlotilla, inproc as inproc
from node_runner import run_node_eval
from processes_fixtures import FakeDocker, plain_env
from telegram_fixtures import CHAT, TOPICS, TOKEN, FakeTelegram
from test_alert_user_frontend import FRONTEND, needs_node
from test_overdue_actions import _make_app
from test_starred import AUTH
from _telemetry_fixtures import refuse_real_stops  # noqa: F401
from _telemetry_fixtures import sampled_proc, progress_line, scratch_log, session_new, events as _events

from flotilla import R
from flotilla.coordination import alerts
from flotilla.lifecycle import auto_hibernate, chat_timeline
from flotilla.telemetry import remote_processes, runs
from flotilla.safety import telegram as tg_mod
from flotilla.lifecycle.chat import transcript_chat
from flotilla.log import DEFAULT_SETTINGS, NAME_FIELDS, EventLog, empty_board, fold, resolve_renames
from flotilla.telemetry.oom_alerts import (
    ATTRIBUTION_CACHE_MAX,
    COUNTER_INFER_MIN_BYTES,
    DockerOomRecord,
    KernelOomRecord,
    OomMonitor,
    oom_alert_text,
    oom_enabled,
    oom_peer_text,
    parse_cgroup_oom_kill,
    parse_docker_inspect_oom,
    parse_kernel_oom_line,
    parse_vmstat_oom_kill,
    probe_local_docker_ooms,
    probe_local_kernel,
)
from flotilla.telemetry.processes import Proc
from flotilla.safety.telegram import Telegram

START = 1_800_000_000.0
MIB = 1024 * 1024
GIB = 1024 * MIB
WORKER_ID = "worker-stable-id"
REMOTE = "worker1.example.test"
OTHER_ID = "other-stable-id"
START_TS = "2026-12-25T10:00:00.000Z"
HEADERS = {"Origin": "http://testserver"}


_session_new = partial(session_new, ts=START_TS)


def _session_state(name, sid, *, running=True):
    """Report a worker's idle state one second after creation."""
    return dict(
        type="session_state",
        name=name,
        running=running,
        at_shell=False,
        attached=False,
        status="idle",
        session_id=f"{sid}-conv",
        cwd=f"/work/{name}",
        ts="2026-12-25T10:00:01.000Z",
    )


def _proc(
    pid: int,
    *,
    ppid: int = 1,
    argv: list[str] | None = None,
    flotilla_id: str | None = WORKER_ID,
    flotilla_name: str | None = "worker",
    mem_bytes: int = 512 * MIB,
    uid: int = 1000,
) -> Proc:
    return sampled_proc(
        pid,
        ppid,
        argv or ["python3", "train.py"],
        flotilla_id,
        flotilla_name if flotilla_id else None,
        cpu=10.0,
        mem=mem_bytes,
        uid=uid,
        age=30.0,
    )


def _record_worker(mon, *pids, host=None, now=START):
    """Record a session-owned process snapshot before the kernel reports a kill."""
    mon.record_processes(host, {pid: _proc(pid) for pid in pids}, {pid: "python3" for pid in pids}, now=now)


def _observe(mon, uptime, *, vm, cg, now=START, host=None, boot="boot-1", source="dmesg", lines=(), docker=(), live=()):
    """Feed a host snapshot with fresh collections to the OOM monitor."""
    return mon.observe(
        host,
        boot_id=boot,
        uptime=uptime,
        klog_source=source,
        klog_lines=list(lines),
        vmstat_oom_kill=vm,
        cgroup_oom_kill=cg,
        docker_ooms=list(docker),
        live_pids=set(live),
        now=now,
    )


def _cid(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _docker_oom_record(
    seed: str = "box1",
    *,
    name: str = "trainer-box",
    image: str = "pytorch:latest",
    command: str = "python train.py",
    finished_at: str = "2027-01-15T12:00:00.000000000Z",
    finished_epoch: float | None = 1800014400.0,
    labels: dict[str, str] | None = None,
    mem_limit_bytes: int | None = 4 * GIB,
) -> DockerOomRecord:
    full_id = _cid(seed)
    return DockerOomRecord(
        container_id=full_id,
        container=full_id[:12],
        name=name,
        image=image,
        command=command,
        finished_at=finished_at,
        finished_epoch=finished_epoch,
        labels=labels if labels is not None else {"flotilla.id": WORKER_ID, "flotilla.session": "worker"},
        mem_limit_bytes=mem_limit_bytes,
    )


@pytest.fixture
def server(tmp_path: Path):
    """Scratch server with EventLog and mocked peer delivery."""
    with scratch_log(tmp_path / "oom.sqlite") as evlog:
        evlog.append_many(
            [
                _session_new("worker", WORKER_ID),
                _session_state("worker", WORKER_ID),
                _session_new("other", OTHER_ID),
                _session_state("other", OTHER_ID),
            ]
        )
        srv = SimpleNamespace(
            log=evlog,
            config=SimpleNamespace(state=tmp_path, home=tmp_path, bind="127.0.0.1", port=8005),
            push_peer=AsyncMock(return_value=True),
            telegram=None,
        )
        yield srv


def _oom_alerts(server) -> list[dict]:
    return [e for e in _events(server, "user_alert") if e.get("kind") == "oom_kill"]


# D1 — Kernel OOM line parser & counter parsers


@pytest.mark.parametrize(
    "line, expected",
    [
        pytest.param(
            "[12345.678901] Out of memory: Killed process 4210 (python3) total-vm:16777216kB, anon-rss:12582912kB, file-rss:1024kB, shmem-rss:0kB, UID:1000 pgtables:24800kB oom_score_adj:0",
            KernelOomRecord(4210, "python3", False, 12885950464, 12345.678901, None, "12345.678901"),
            id="global_monotonic",
        ),
        pytest.param(
            "2026-12-25T16:55:01+0000 raven1 kernel: Memory cgroup out of memory: Killed process 8812 (Web Content) total-vm:4194304kB, anon-rss:2097152kB, file-rss:0kB, shmem-rss:0kB, UID:1000 pgtables:4096kB oom_score_adj:0",
            KernelOomRecord(8812, "Web Content", True, 2147483648, None, 1798217701.0, "2026-12-25T16:55:01+0000"),
            id="cgroup_iso_and_spaces_in_comm",
        ),
        pytest.param(
            "[501.0] Out of memory: Killed process 311 (foo(bar)) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB",
            KernelOomRecord(311, "foo(bar)", False, 512000, 501.0, None, "501.0"),
            id="nested_parentheses_in_comm",
        ),
        pytest.param(
            "[999.123456] Out of memory: Kill process 777 (java) score 912 or sacrifice child",
            KernelOomRecord(777, "java", False, None, 999.123456, None, "999.123456"),
            id="legacy_kill_process",
        ),
    ],
)
def test_d1_parse_kernel_oom_line(line, expected):
    """D1: Parse timestamps, process names, cgroup status and resident memory."""
    assert parse_kernel_oom_line(line) == expected


@pytest.mark.parametrize(
    "noise",
    [
        "",
        "-- No entries --",
        "[10.0] python3 invoked oom-killer: gfp_mask=0x140cca(GFP_HIGHUSER_MOVABLE|__GFP_COMP), order=0",
        "[10.0] oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=/,mems_allowed=0,task=python3,pid=4210",
        "2026-12-25T16:55:01+0000 raven1 kernel: eth0: link up",
    ],
    ids=("empty", "no-entries", "invoked-oom-killer", "oom-kill-summary", "unrelated-kernel"),
)
def test_d1_parse_kernel_oom_line_ignores_non_oom_noise(noise: str):
    """D1: parse_kernel_oom_line returns None for empty, journalctl banner, and non-kill kernel lines."""
    assert parse_kernel_oom_line(noise) is None


def test_d1_parse_vmstat_and_cgroup_oom_kill_helpers():
    """D1/D2: parse_vmstat_oom_kill and parse_cgroup_oom_kill extract integer counters or None."""
    assert parse_vmstat_oom_kill("nr_free_pages 1234\noom_kill 5313\npgfault 99\n") == 5313
    assert parse_vmstat_oom_kill("nr_free_pages 1234\n") is None
    assert parse_vmstat_oom_kill("") is None

    assert parse_cgroup_oom_kill("low 0\nhigh 1\nmax 2\noom 15\noom_kill 15\noom_group_kill 0\n") == 15
    assert parse_cgroup_oom_kill("low 0\nhigh 1\n") is None
    assert parse_cgroup_oom_kill("") is None


# D2 — Local kernel telemetry 3-tier fallback without warning/error spam


def _probe_kernel(tmp_path, monkeypatch, journalctl, dmesg, vm, cg):
    """Probe the supplied binaries with explicit counter files."""
    vmstat = tmp_path / "vmstat"
    vmstat.write_text(f"oom_kill {vm}\n", encoding="utf-8")
    events = tmp_path / "memory.events"
    events.write_text(f"oom_kill {cg}\n", encoding="utf-8")
    monkeypatch.setenv("FLOTILLA_JOURNALCTL", str(journalctl))
    monkeypatch.setenv("FLOTILLA_DMESG", str(dmesg))
    monkeypatch.setenv("FLOTILLA_VMSTAT_PATH", str(vmstat))
    monkeypatch.setenv("FLOTILLA_CGROUP_MEMORY_EVENTS", str(events))
    return asyncio.run(probe_local_kernel())


def test_d2_probe_local_kernel_prefers_journalctl_and_skips_dmesg(tmp_path: Path, monkeypatch):
    """D2: When FLOTILLA_JOURNALCTL succeeds with real entries, probe_local_kernel uses it and skips dmesg."""
    oom_line = (
        "2026-12-25T16:55:01+0000 host kernel: Out of memory: Killed process 4210 (python3) "
        "total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    )
    jctl = _write_exe(tmp_path / "journalctl", f"#!/bin/sh\nprintf '%s\\n' '{oom_line}'\nexit 0\n")
    dmesg_marker = tmp_path / "dmesg_called"
    dmesg = _write_exe(
        tmp_path / "dmesg",
        f"#!/bin/sh\ntouch '{dmesg_marker}'\necho '[1.0] Out of memory: Killed process 1 (a)'\nexit 0\n",
    )
    res = _probe_kernel(tmp_path, monkeypatch, jctl, dmesg, 5313, 15)

    assert res["klog_source"] == "journalctl"
    assert oom_line in res["klog_lines"]
    assert not dmesg_marker.exists(), "dmesg must not be invoked when journalctl succeeds"
    assert res["vmstat_oom_kill"] == 5313
    assert res["cgroup_oom_kill"] == 15


@pytest.mark.parametrize(
    "jctl_mode",
    ["no_entries_with_hint", "nonzero", "missing"],
    ids=("no-entries-hint", "exit-nonzero", "missing-binary"),
)
def test_d2_probe_local_kernel_falls_back_to_dmesg(tmp_path: Path, monkeypatch, jctl_mode: str):
    """D2: probe_local_kernel falls back to FLOTILLA_DMESG when journalctl has no entries, fails, or is missing."""
    if jctl_mode == "no_entries_with_hint":
        jctl = _write_exe(
            tmp_path / "journalctl",
            "#!/bin/sh\n"
            "echo '-- No entries --'\n"
            "echo \"Hint: Users in groups 'adm', 'systemd-journal' can see all messages.\" >&2\n"
            "exit 0\n",
        )
        jctl_path = str(jctl)
    elif jctl_mode == "nonzero":
        jctl = _write_exe(tmp_path / "journalctl", "#!/bin/sh\necho 'permission denied' >&2\nexit 1\n")
        jctl_path = str(jctl)
    else:
        jctl_path = str(tmp_path / "no-such-journalctl")

    dmesg_line = (
        "[5005.2] Out of memory: Killed process 4210 (python3) "
        "total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    )
    dmesg = _write_exe(tmp_path / "dmesg", f"#!/bin/sh\nprintf '%s\\n' '{dmesg_line}'\nexit 0\n")
    res = _probe_kernel(tmp_path, monkeypatch, jctl_path, dmesg, 42, 3)

    assert res["klog_source"] == "dmesg"
    assert dmesg_line in res["klog_lines"]
    assert res["vmstat_oom_kill"] == 42
    assert res["cgroup_oom_kill"] == 3


def test_d2_probe_local_kernel_degrades_to_counters_without_warning_spam(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
):
    """D2: When both journalctl and dmesg are restricted, probe_local_kernel returns counters with zero WARNING/ERROR logs."""
    jctl = _write_exe(
        tmp_path / "journalctl",
        "#!/bin/sh\necho '-- No entries --'\necho \"Hint: 'adm', 'systemd-journal'\" >&2\nexit 0\n",
    )
    dmesg = _write_exe(
        tmp_path / "dmesg", "#!/bin/sh\necho 'dmesg: read kernel buffer failed: Operation not permitted' >&2\nexit 1\n"
    )
    vmstat = tmp_path / "vmstat"
    vmstat.write_text("pgfault 10\noom_kill 5313\n", encoding="utf-8")

    # Verify default cgroup_root + uid path when FLOTILLA_CGROUP_MEMORY_EVENTS is unset.
    cgroup_root = tmp_path / "cgroup"
    user_events = cgroup_root / "user.slice" / "user-1234.slice" / "memory.events"
    user_events.parent.mkdir(parents=True)
    user_events.write_text("oom 15\noom_kill 15\n", encoding="utf-8")

    monkeypatch.setenv("FLOTILLA_JOURNALCTL", str(jctl))
    monkeypatch.setenv("FLOTILLA_DMESG", str(dmesg))
    monkeypatch.setenv("FLOTILLA_VMSTAT_PATH", str(vmstat))
    monkeypatch.delenv("FLOTILLA_CGROUP_MEMORY_EVENTS", raising=False)

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            res = asyncio.run(probe_local_kernel(cgroup_root=cgroup_root, uid=1234))
            assert res == {"klog_source": "none", "klog_lines": [], "vmstat_oom_kill": 5313, "cgroup_oom_kill": 15}
    noisy = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert noisy == [], noisy


def test_d2_probe_local_kernel_missing_vmstat_and_cgroup_returns_none(tmp_path: Path, monkeypatch):
    """D2: Missing vmstat and cgroup memory.events return None without raising."""
    monkeypatch.setenv("FLOTILLA_JOURNALCTL", str(tmp_path / "missing-jctl"))
    monkeypatch.setenv("FLOTILLA_DMESG", str(tmp_path / "missing-dmesg"))
    monkeypatch.setenv("FLOTILLA_VMSTAT_PATH", str(tmp_path / "missing-vmstat"))
    monkeypatch.setenv("FLOTILLA_CGROUP_MEMORY_EVENTS", str(tmp_path / "missing-cgroup"))

    res = asyncio.run(probe_local_kernel())
    assert res == {"klog_source": "none", "klog_lines": [], "vmstat_oom_kill": None, "cgroup_oom_kill": None}


# D3 — Startup baseline & boot_id change re-baselining


def test_d3_startup_baseline_ignores_historical_klog_and_counters(server):
    """D3: First observation establishes baseline (zero alerts); subsequent new kill alerts once and dedups repeats."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 101, 102, 4210)
    old1 = (
        "[100.0] Out of memory: Killed process 101 (old1) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    )
    old2 = (
        "[4999.5] Out of memory: Killed process 102 (old2) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    )
    new1 = "[5005.2] Out of memory: Killed process 4210 (python3) total-vm:4000kB, anon-rss:2000kB, file-rss:0kB, shmem-rss:0kB"

    # Baseline on first observation
    emitted0 = _observe(mon, 5000.0, vm=5313, cg=15, lines=[old1, old2], live={4210})
    assert emitted0 == []
    assert _events(server, "oom_kill") == []
    assert _oom_alerts(server) == []

    # Second observation with a brand-new post-baseline kill
    emitted1 = _observe(mon, 5010.0, vm=5314, cg=15, now=START + 10, lines=[old1, old2, new1])
    assert len(emitted1) == 1
    assert emitted1[0]["pid"] == 4210
    assert emitted1[0]["comm"] == "python3"
    assert len(_events(server, "oom_kill")) == 1
    assert len(_oom_alerts(server)) == 1

    # Repeating the exact same observation emits nothing more
    emitted2 = _observe(mon, 5020.0, vm=5314, cg=15, now=START + 20, lines=[old1, old2, new1])
    assert emitted2 == []
    assert len(_events(server, "oom_kill")) == 1
    assert len(_oom_alerts(server)) == 1


def test_d3_startup_baseline_ignores_pre_baseline_journalctl_wall_epoch(server):
    """D3: Pre-startup journalctl lines (wall_epoch < baseline_wall) emit zero alerts even if seen later."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 700, 701)
    # 2026-12-25T16:55:01+0000 == 1798217701.0 < START
    pre_iso = (
        "2026-12-25T16:55:01+0000 host kernel: Out of memory: Killed process 700 (old) "
        "total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    )
    # 2027-01-15T08:00:10+0000 == 1800000010.0 > START
    post_iso = (
        "2027-01-15T08:00:10+0000 host kernel: Out of memory: Killed process 701 (fresh) "
        "total-vm:2000kB, anon-rss:1000kB, file-rss:0kB, shmem-rss:0kB"
    )
    assert _observe(mon, 5000.0, vm=10, cg=1, source="journalctl", lines=[pre_iso], live={701}) == []
    emitted = _observe(mon, 5015.0, vm=11, cg=1, now=START + 15, source="journalctl", lines=[pre_iso, post_iso])
    assert [e["pid"] for e in emitted] == [701]


def test_d3_boot_id_change_rebaselines_without_spurious_alerts(server):
    """D3: A host changing boot_id re-baselines on the first observation of the new boot and alerts after."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 111, host=REMOTE)
    # Boot 1 baseline + one kill
    _observe(mon, 5000.0, vm=100, cg=5, host=REMOTE, live={111})
    k1 = "[5005.0] Out of memory: Killed process 111 (p1) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    assert len(_observe(mon, 5010.0, vm=101, cg=5, now=START + 10, host=REMOTE, lines=[k1])) == 1

    # Boot 2 first observation: pre-existing kill and initial counters must NOT alert
    pre_boot2 = "[50.0] Out of memory: Killed process 222 (boot2-old) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    _record_worker(mon, 222, 333, host=REMOTE, now=1_800_001_000.0)
    assert (
        _observe(mon, 200.0, vm=12, cg=2, now=1800001000.0, host=REMOTE, boot="boot-2", lines=[pre_boot2], live={333})
        == []
    )
    assert len(_events(server, "oom_kill")) == 1

    # Boot 2 subsequent observation: new kill alerts normally
    post_boot2 = "[205.5] Out of memory: Killed process 333 (boot2-new) total-vm:2000kB, anon-rss:1000kB, file-rss:0kB, shmem-rss:0kB"
    emitted = _observe(
        mon, 210.0, vm=13, cg=2, now=1800001010.0, host=REMOTE, boot="boot-2", lines=[pre_boot2, post_boot2]
    )
    assert [e["pid"] for e in emitted] == [333]
    assert len(_events(server, "oom_kill")) == 2


# D4 — Bounded rolling attribution cache


def test_d4_cache_attribution_local_remote_serve_tree_run_and_rename(server):
    """D4: Cache maps (host, pid) without collisions, skips serve_tree, survives process exit, attaches run & mem fallback, and reflects session renames."""
    mon = OomMonitor(server, started_epoch=START)
    local_procs = {
        4210: _proc(4210, argv=["python3", "backfill.py", "--shards", "8"], mem_bytes=2 * GIB),
        999: _proc(999, argv=["python3", "-m", "flotilla", "serve"], mem_bytes=100 * MIB),
    }
    remote_procs = {
        4210: _proc(4210, argv=["cargo", "test"], flotilla_id=OTHER_ID, flotilla_name="other", mem_bytes=1 * GIB)
    }
    mon.record_processes(None, local_procs, {4210: "python3", 999: "python3"}, serve_tree={999}, now=START)
    mon.record_processes(REMOTE, remote_procs, {4210: "cargo"}, now=START)
    mon.record_run("r1", "backfill", WORKER_ID, "worker", 4210, "/tmp/b.log", now=1_800_000_001.0)

    # Same PID on different hosts never collides
    loc = mon.lookup(None, 4210, now=1_800_000_005.0)
    rem = mon.lookup(REMOTE, 4210, now=1_800_000_005.0)
    assert loc is not None and loc.session_id == WORKER_ID
    assert loc.run_id == "r1" and loc.run_name == "backfill"
    assert "backfill.py" in loc.cmdline
    assert loc.mem_bytes == 2 * GIB
    assert rem is not None and rem.session_id == OTHER_ID
    assert "cargo" in rem.cmdline

    # serve_tree PID is never attributed to a session
    srv_cached = mon.lookup(None, 999, now=1_800_000_005.0)
    assert srv_cached is None or srv_cached.session_id is None

    # Establish baseline on local host
    _observe(mon, 5000.0, vm=10, cg=1, now=START + 2, live={4210, 999})

    # Rename worker -> trainer before the OOM kill arrives
    server.log.append({"type": "session_rename", "old": "worker", "new": "trainer", "ts": "2026-12-25T10:01:00.000Z"})

    # PID 4210 dies and disappears from /proc; legacy kernel line lacks *-rss fields -> falls back to cached mem_bytes
    legacy_line = "[5008.0] Out of memory: Kill process 4210 (python3) score 912 or sacrifice child"
    serve_line = "[5009.0] Out of memory: Kill process 999 (python3) score 500 or sacrifice child"
    emitted = _observe(mon, 5010.0, vm=12, cg=1, now=START + 10, lines=[legacy_line, serve_line])
    by_pid = {ev["pid"]: ev for ev in emitted}
    ev_4210 = by_pid[4210]
    assert ev_4210["session"] == WORKER_ID
    assert "backfill.py" in (ev_4210["command"] or "")
    assert ev_4210["run_id"] == "r1"
    assert ev_4210["run_name"] == "backfill"
    assert ev_4210["rss_bytes"] == 2 * GIB
    assert ev_4210["rss_mb"] == pytest.approx(2048.0, rel=0.01)

    # serve_tree kill is unattributed
    assert set(by_pid) == {4210}
    assert [a["data"]["pid"] for a in _oom_alerts(server)] == [4210]

    # Alert text and alert_view resolve current session name ("trainer") after rename
    ua = next(a for a in _oom_alerts(server) if a["data"]["pid"] == 4210)
    assert "trainer" in ua["text"]
    view = alerts.alert_view(server, server.log.board["user_alerts"][ua["id"]])
    assert view["session"] == "trainer"


def test_d4_cache_ttl_expiry_and_eviction_order(server, monkeypatch):
    """D4: Cache entries expire after FLOTILLA_OOM_CACHE_TTL_SECONDS; eviction respects ATTRIBUTION_CACHE_MAX and evicts oldest unattributed before attributed."""
    monkeypatch.setenv("FLOTILLA_OOM_CACHE_TTL_SECONDS", "60")
    mon = OomMonitor(server, started_epoch=START)
    mon.record_processes(None, {555: _proc(555)}, {555: "python3"}, now=1000.0)
    assert mon.lookup(None, 555, now=1059.0) is not None
    assert mon.lookup(None, 555, now=1061.0) is None

    # Test size cap & tier eviction priority (unattributed evicted before attributed, oldest seen_at first)
    monkeypatch.setenv("FLOTILLA_OOM_CACHE_TTL_SECONDS", "100000")
    mon2 = OomMonitor(server, started_epoch=START)

    # Insert 2000 attributed entries with OLDER timestamps (seen_at = 1000..2999)
    for i in range(2000):
        pid = 10_000 + i
        mon2.record_processes(None, {pid: _proc(pid)}, {pid: "worker"}, now=1000.0 + i)

    # Insert 3000 unattributed entries with NEWER timestamps (seen_at = 5000..7999) -> total 5000 > 4096
    for i in range(3000):
        pid = 20_000 + i
        mon2.record_processes(
            None, {pid: _proc(pid, flotilla_id=None, flotilla_name=None)}, {pid: "other"}, now=5000.0 + i
        )

    check_now = 8000.0
    kept_attr = [pid for pid in range(10_000, 12_000) if mon2.lookup(None, pid, now=check_now) is not None]
    kept_unattr = [pid for pid in range(20_000, 23_000) if mon2.lookup(None, pid, now=check_now) is not None]
    assert len(kept_attr) + len(kept_unattr) <= ATTRIBUTION_CACHE_MAX
    # Every attributed entry survives because unattributed entries must be evicted first
    assert len(kept_attr) == 2000
    # Among unattributed entries, the oldest ones (lowest pid / earliest seen_at) were evicted
    expected_unattr_kept = ATTRIBUTION_CACHE_MAX - 2000
    assert kept_unattr == list(range(23_000 - expected_unattr_kept, 23_000))


# D5 — Counter-only fallback (vmstat / cgroup)


def test_counter_ignores_unowned_exit_and_live_session_process(server):
    """D7: A counter jump needs a vanished session-owned process to raise an alert."""
    mon = OomMonitor(server, started_epoch=START)
    procs = {41: _proc(41, flotilla_id=None, mem_bytes=2 * GIB), 42: _proc(42)}
    mon.record_processes(None, procs, {41: "python3", 42: "python3"}, now=START)
    for delta, live in enumerate(({41, 42}, {42})):
        assert (
            _observe(
                mon, 1000.0 + delta, vm=100 + delta, cg=10 + delta, now=1800000000.0 + delta, source="none", live=live
            )
            == []
        )
    assert _events(server, "oom_kill") == []
    assert _oom_alerts(server) == []


def test_d5_counter_fallback_prefers_cgroup_without_double_counting_vmstat(server):
    """D5: When klog_source='none' and both vmstat and cgroup increment by +1, emits exactly one cgroup event."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 4210)
    assert _observe(mon, 1000.0, vm=5313, cg=15, source="none", live={4210}) == []

    emitted = _observe(mon, 1010.0, vm=5314, cg=16, now=START + 10, source="none")
    assert len(emitted) == 1
    ev = emitted[0]
    assert (ev["source"], ev["cgroup"], ev["count"], ev["inferred"]) == ("cgroup", True, 1, True)
    assert (ev["session"], ev["pid"]) == (WORKER_ID, 4210)


def test_d5_counter_fallback_splits_excess_vmstat_delta_beyond_cgroup(server):
    """D5: vmstat +2 with cgroup +1 emits one cgroup event (count=1) and one vmstat event (count=1)."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 4210, 4211)
    _observe(mon, 1000.0, vm=5313, cg=15, source="none", live={4210, 4211})
    emitted = _observe(mon, 1010.0, vm=5315, cg=16, now=START + 10, source="none")
    assert len(emitted) == 2
    by_src = {ev["source"]: ev for ev in emitted}
    assert {ev["pid"] for ev in emitted} == {4210, 4211}
    assert set(by_src) == {"cgroup", "vmstat"}
    assert (by_src["cgroup"]["cgroup"], by_src["cgroup"]["count"], by_src["cgroup"]["inferred"]) == (True, 1, True)
    assert (by_src["vmstat"]["cgroup"], by_src["vmstat"]["count"], by_src["vmstat"]["inferred"]) == (False, 1, True)


def test_d5_counter_fallback_subtracts_new_docker_ooms(server):
    """D5: A vmstat +1 jump accompanied by 1 new Docker OOMKilled container emits only the Docker alert."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 4210)
    _observe(mon, 1000.0, vm=5313, cg=15, source="none", live={4210})
    rec = _docker_oom_record("c-overlap", finished_at="2027-01-15T08:00:05Z", finished_epoch=1_800_000_005.0)
    emitted = _observe(mon, 1010.0, vm=5314, cg=15, now=START + 10, source="none", docker=[rec])
    assert [ev["source"] for ev in emitted] == ["docker"]


def test_d5_counter_fallback_cautious_vanished_process_attribution(server):
    """D5: Counter fallback attributes vanished tracked runs or heavy (>=256 MiB) attributed processes, not tiny or Flotilla-stopped processes."""
    mon = OomMonitor(server, started_epoch=START)
    # Seed 4 processes: tracked run (small mem OK), heavy attributed (>=256 MiB), tiny attributed (10 MiB), Flotilla-stopped heavy
    procs = {
        1001: _proc(1001, argv=["python3", "run_job.py"], mem_bytes=32 * MIB),
        1002: _proc(1002, argv=["python3", "heavy.py"], mem_bytes=COUNTER_INFER_MIN_BYTES),
        1003: _proc(1003, argv=["python3", "tiny.py"], mem_bytes=10 * MIB),
        1004: _proc(1004, argv=["python3", "stopped.py"], mem_bytes=1 * GIB),
    }
    mon.record_processes(None, procs, {1001: "python3", 1002: "python3", 1003: "python3", 1004: "python3"}, now=START)
    # Register active tracked run for PID 1001
    server.log.append(
        {
            "type": "run_track",
            "id": "r-oom",
            "ts": START_TS,
            "session": WORKER_ID,
            "name": "etl-run",
            "log": "/tmp/etl.log",
            "pid": 1001,
            "stall_minutes": 15,
        }
    )
    mon.record_run("r-oom", "etl-run", WORKER_ID, "worker", 1001, "/tmp/etl.log", now=START)
    # Mark PID 1004 as stopped by Flotilla
    server.log.append(
        {
            "type": "process_stop",
            "id": "ps1",
            "ts": "2026-12-25T10:00:02.000Z",
            "session": WORKER_ID,
            "kind": "process",
            "pid": 1004,
            "pids": [1004],
            "outcome": "stopped",
        }
    )

    # Baseline with all 4 live
    _observe(mon, 1000.0, vm=100, cg=10, source="none", live={1001, 1002, 1003, 1004})

    # Step 1: Tracked-run PID 1001 vanishes -> attributed with run_id
    [ev1] = _observe(mon, 1010.0, vm=101, cg=11, now=START + 10, source="none", live={1002, 1003, 1004})
    assert ev1["session"] == WORKER_ID
    assert ev1["pid"] == 1001
    assert ev1["run_id"] == "r-oom"
    assert ev1["inferred"] is True

    # Step 2: Heavy attributed PID 1002 (>= 256 MiB) vanishes -> attributed
    [ev2] = _observe(mon, 1020.0, vm=102, cg=12, now=START + 20, source="none", live={1003, 1004})
    assert ev2["session"] == WORKER_ID
    assert ev2["pid"] == 1002
    assert ev2["rss_bytes"] == COUNTER_INFER_MIN_BYTES
    assert ev2["inferred"] is True

    # Step 3: Tiny attributed PID 1003 vanishes -> no alert
    emitted = _observe(mon, 1030.0, vm=103, cg=13, now=START + 30, source="none", live={1004})
    assert emitted == []

    # Step 4: Flotilla-stopped heavy PID 1004 vanishes -> no alert
    emitted = _observe(mon, 1040.0, vm=104, cg=14, now=START + 40, source="none")
    assert emitted == []
    assert [a["data"]["pid"] for a in _oom_alerts(server)] == [1001, 1002]


@pytest.mark.parametrize("klog_source", ["journalctl", "dmesg"])
def test_d5_counter_fallback_silent_when_klog_readable(server, klog_source: str):
    """D5: When klog_source is journalctl or dmesg, vmstat/cgroup counter deltas emit zero fallback events."""
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 4210)
    _observe(mon, 1000.0, vm=100, cg=10, source=klog_source, live={4210})
    emitted = _observe(mon, 1010.0, vm=105, cg=15, now=START + 10, source=klog_source)
    assert emitted == []


# D6 — Docker OOMKilled detection (local & remote SSH) + FakeDocker safety


def test_d6_probe_local_docker_ooms_never_inspects_fakedocker_running_containers(tmp_path: Path):
    """D6: probe_local_docker_ooms never invokes 'docker inspect' on FakeDocker running containers."""
    docker = FakeDocker(tmp_path)
    docker.container(
        "running-1", name="redis-live", labels={"flotilla.id": WORKER_ID, "flotilla.session": "worker"}, mem=64 * MIB
    )
    found = asyncio.run(probe_local_docker_ooms(str(docker.path)))
    assert found == []
    assert not docker.calls.exists(), f"unexpected docker calls: {docker.calls.read_text()}"


def _docker_row(cid, name, image, command, labels, state="exited"):
    """Build the JSON row emitted by docker ps."""
    return dict(ID=cid, Names=name, Image=image, Command=f'"{command}"', State=state, Labels=labels)


def _inspect(row, finished_at, *, killed=True, memory=0):
    """Expand a docker ps row into its matching inspect result."""
    labels = dict(pair.split("=", 1) for pair in row["Labels"].split(","))
    return {
        "Id": row["ID"],
        "Name": "/" + row["Names"],
        "Config": {"Image": row["Image"], "Cmd": row["Command"].strip('"').split(), "Labels": labels},
        "HostConfig": {"Memory": memory},
        "State": {"Status": row["State"], "OOMKilled": killed, "FinishedAt": finished_at},
    }


def test_d6_probe_local_docker_ooms_filters_state_labels_and_oomkilled(tmp_path: Path):
    """D6: probe_local_docker_ooms inspects only exited/dead Flotilla containers and returns only State.OOMKilled=true."""
    cid_run = _cid("run-fl")
    cid_oom_exited = _cid("oom-exited")
    cid_oom_dead = _cid("oom-dead")
    cid_clean_exited = _cid("clean-exited")
    cid_nomad = _cid("nomad-oom")
    cid_unlabelled = _cid("unlabelled-oom")

    labels = f"flotilla.id={WORKER_ID},flotilla.session=worker"
    exited = _docker_row(cid_oom_exited, "oom-exited", "pytorch:2", "python train.py", labels)
    dead = _docker_row(cid_oom_dead, "oom-dead", "rust:1", "cargo build", "flotilla.session=worker", "dead")
    clean = _docker_row(cid_clean_exited, "clean-exited", "alpine:3", "echo ok", f"flotilla.id={WORKER_ID}")
    ps_rows = [
        _docker_row(cid_run, "live-fl", "img:1", "run", labels, "running"),
        exited,
        dead,
        clean,
        _docker_row(cid_nomad, "nomad-job", "nomad:1", "run", "com.hashicorp.nomad.alloc_id=alloc-99"),
        _docker_row(cid_unlabelled, "plain-box", "ubuntu:24", "sleep 1", ""),
    ]
    inspect_map = {
        cid_oom_exited: _inspect(exited, "2027-01-15T12:00:00.000000000Z", memory=4 * GIB),
        cid_oom_dead: _inspect(dead, "2027-01-15T12:05:00Z"),
        cid_clean_exited: _inspect(clean, "2027-01-15T12:01:00Z", killed=False),
    }

    ps_file = tmp_path / "ps.jsonl"
    ps_file.write_text("".join(json.dumps(r) + "\n" for r in ps_rows), encoding="utf-8")
    inspect_file = tmp_path / "inspect.json"
    inspect_file.write_text(json.dumps(inspect_map), encoding="utf-8")
    inspected_log = tmp_path / "inspected.txt"

    fake_docker = _write_exe(
        tmp_path / "docker",
        f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "ps":
    sys.stdout.write(Path({str(ps_file)!r}).read_text())
elif args and args[0] == "inspect":
    ids = [a for a in args[1:] if not a.startswith("-")]
    with open({str(inspected_log)!r}, "a") as fh:
        fh.write(" ".join(ids) + "\\n")
    data = json.loads(Path({str(inspect_file)!r}).read_text())
    out = [data[i] for i in ids if i in data]
    sys.stdout.write(json.dumps(out))
else:
    sys.exit(1)
""",
    )

    found = asyncio.run(probe_local_docker_ooms(str(fake_docker)))
    inspected_ids = set(inspected_log.read_text().split())
    # Must NEVER inspect running, Nomad, or unlabelled containers
    assert cid_run not in inspected_ids
    assert cid_nomad not in inspected_ids
    assert cid_unlabelled not in inspected_ids
    assert {cid_oom_exited, cid_oom_dead} <= inspected_ids

    by_id = {r.container_id: r for r in found}
    assert set(by_id) == {cid_oom_exited, cid_oom_dead}
    r1 = by_id[cid_oom_exited]
    assert r1.container == cid_oom_exited[:12]
    assert r1.name == "oom-exited"
    assert r1.image == "pytorch:2"
    assert r1.command == "python train.py"
    assert r1.finished_at == "2027-01-15T12:00:00.000000000Z"
    assert r1.labels == {"flotilla.id": WORKER_ID, "flotilla.session": "worker"}
    assert r1.mem_limit_bytes == 4 * GIB

    # Also verify parse_docker_inspect_oom directly filters non-OOM and non-Flotilla rows
    direct = parse_docker_inspect_oom(
        json.dumps(
            [
                inspect_map[cid_oom_exited],
                inspect_map[cid_clean_exited],
                {
                    "Id": cid_nomad,
                    "Name": "/nomad-job",
                    "Config": {"Image": "nomad:1", "Cmd": ["run"], "Labels": {"com.hashicorp.nomad.alloc_id": "a1"}},
                    "HostConfig": {"Memory": 0},
                    "State": {"Status": "exited", "OOMKilled": True, "FinishedAt": "2027-01-15T12:02:00Z"},
                },
            ]
        )
    )
    assert [r.container_id for r in direct] == [cid_oom_exited]


def test_d6_docker_oom_observe_dedup_prestartup_restart_and_remote_host(server):
    """D6: Docker OOM events skip pre-startup exits, dedup by (host, container_id, finished_at), and alert again after container restart."""
    mon = OomMonitor(server, started_epoch=START)
    pre = _docker_oom_record("c-pre", finished_at="2026-01-01T00:00:00Z", finished_epoch=1_767_225_600.0)
    post1 = _docker_oom_record("c-post", finished_at="2027-01-15T08:00:10Z", finished_epoch=1_800_000_010.0)
    post2 = _docker_oom_record("c-post", finished_at="2027-01-15T08:05:00Z", finished_epoch=1_800_000_300.0)

    # Pre-startup exit emits nothing
    assert _observe(mon, 1000.0, vm=10, cg=1, source="none", docker=[pre]) == []

    # Post-startup exit emits one oom_kill and one user_alert with exact dedup_key and fields
    emitted = _observe(mon, 1010.0, vm=10, cg=1, now=START + 12, source="none", docker=[pre, post1])
    assert len(emitted) == 1
    ev = emitted[0]
    assert ev["source"] == "docker"
    assert ev["kind"] == "container"
    assert ev["container"] == post1.container_id[:12]
    assert ev["container_id"] == post1.container_id
    assert ev["comm"] == "trainer-box"
    assert ev["image"] == "pytorch:latest"
    assert ev["command"] == "python train.py"
    assert ev["finished_at"] == "2027-01-15T08:00:10Z"
    assert ev["session"] == WORKER_ID
    assert ev["dedup_key"] == f"docker:local:{post1.container_id}:2027-01-15T08:00:10Z"
    assert len(_oom_alerts(server)) == 1

    # Repeat poll with same (host, container_id, finished_at) emits nothing
    assert _observe(mon, 1020.0, vm=10, cg=1, now=START + 20, source="none", docker=[post1]) == []

    # Same container restarts and OOM-kills with newer FinishedAt -> new alert
    emitted_restart = _observe(mon, 1310.0, vm=10, cg=1, now=START + 310, source="none", docker=[post2])
    assert len(emitted_restart) == 1
    assert emitted_restart[0]["dedup_key"] == f"docker:local:{post2.container_id}:2027-01-15T08:05:00Z"

    # Remote host uses hostname in dedup_key and host field
    rem = _observe(
        mon, 2000.0, vm=5, cg=0, now=START + 320, host=REMOTE, boot="remote-boot-1", source="none", docker=[post1]
    )
    assert len(rem) == 1
    assert rem[0]["host"] == REMOTE
    assert rem[0]["dedup_key"] == f"docker:worker1.example.test:{post1.container_id}:2027-01-15T08:00:10Z"


def test_d6_remote_scan_script_read_scan_and_remote_poller(server, tmp_path: Path):
    """D6: read_scan parses remote OOM lines, SCAN_SCRIPT leaves FakeDocker running containers untouched, and RemotePoller observes non-this_host remote OOMs."""
    cid = _cid("rem-box")
    row = _docker_row(cid, "rem-box", "img:rem", "python job.py", f"flotilla.id={WORKER_ID},flotilla.session=worker")
    inspect_json = json.dumps([_inspect(row, "2027-01-15T08:00:10Z", memory=2 * GIB)])

    kline = (
        "[6005.5] Out of memory: Killed process 8181 (python3) "
        "total-vm:4000kB, anon-rss:2000kB, file-rss:0kB, shmem-rss:0kB"
    )
    synthetic_scan = (
        "\n".join(
            [
                "boot remote-boot-9",
                "ticks 100",
                "cpus 8",
                "uptime 6010.0",
                "cpu 100 0 50 1000 0 0 0 0",
                "loadavg 0.5 0.4 0.3 1/100 10",
                "meminfo MemTotal: 16777216 kB",
                "oom_vmstat 77",
                "oom_cgroup 4",
                "oom_klog_source dmesg",
                f"oom_klog {kline}",
                f"docker_oom_inspect {inspect_json}",
            ]
        )
        + "\n"
    )

    scan, extra = remote_processes.read_scan(synthetic_scan)
    assert scan["oom_vmstat"] == 77
    assert scan["oom_cgroup"] == 4
    assert scan["oom_klog_source"] == "dmesg"
    assert scan["oom_klog"] == [kline]
    assert len(scan["docker_ooms"]) == 1
    assert scan["docker_ooms"][0].container_id == cid

    # Verify SCAN_SCRIPT run locally against FakeDocker (running container) never triggers docker inspect
    docker = FakeDocker(tmp_path)
    docker.container("live-scan", name="live-scan", labels={"flotilla.id": WORKER_ID}, mem=1024)
    env = {**plain_env(), "PATH": f"{docker.dir}:{os.environ['PATH']}", "FLOTILLA_CGROUP_ROOT": str(docker.cgroup)}
    proc = subprocess.run(
        ["sh", "-s", "--", "scan"],
        input=remote_processes.SCAN_SCRIPT,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert not docker.calls.exists(), f"SCAN_SCRIPT ran unexpected docker subcommand: {docker.calls.read_text()}"

    # Wire RemotePoller with server.oom and verify non-this_host observes OOMs while this_host skips
    server.oom = OomMonitor(server, started_epoch=START)
    server.resources = SimpleNamespace(sample=lambda *a, **kw: None, schedule_delivery=lambda: None)
    poller = remote_processes.RemotePoller(server)
    rec_remote = remote_processes.Record(
        host=REMOTE, user="root", port=22, identities=(), identities_only="", session="0000dead", ts=1.0
    )
    entry_remote = remote_processes.blank_entry(rec_remote)
    # First succeeded call baselines klog & observes post-startup Docker OOM
    poller.succeeded(REMOTE, entry_remote, scan, extra)
    assert any(e["source"] == "docker" and e["host"] == REMOTE for e in _events(server, "oom_kill"))

    # Second succeeded call with a newer klog line emits kernel OOM for raven1
    _record_worker(server.oom, 8282, host=REMOTE, now=time.time())
    kline2 = "[6015.0] Out of memory: Killed process 8282 (train) total-vm:4000kB, anon-rss:2000kB, file-rss:0kB, shmem-rss:0kB"
    scan2 = {**scan, "uptime": 6020.0, "oom_klog": [kline, kline2], "docker_ooms": []}
    poller.succeeded(REMOTE, entry_remote, scan2, extra)
    assert any(e["pid"] == 8282 and e["host"] == REMOTE for e in _events(server, "oom_kill"))

    # Host with boot == local_boot_id() (this_host=True) must NOT pass OOM telemetry to server.oom
    before_count = len(_events(server, "oom_kill"))
    rec_self = remote_processes.Record(
        host="self.example.test", user="root", port=22, identities=(), identities_only="", session="0000dead", ts=1.0
    )
    entry_self = remote_processes.blank_entry(rec_self)
    scan_self = {**scan, "boot": remote_processes.local_boot_id()}
    poller.succeeded("self.example.test", entry_self, scan_self, extra)
    assert entry_self["this_host"] is True
    assert len(_events(server, "oom_kill")) == before_count


# D7 — Durable event log, replay, and restart deduplication


def test_d7_event_log_defaults_folding_rename_and_session_forget(tmp_path: Path):
    """D7: NAME_FIELDS, DEFAULT_SETTINGS, empty_board, EventLog.made, fold, resolve_renames, and session_forget behave as specified."""
    assert NAME_FIELDS["oom_kill"] == ()
    assert NAME_FIELDS["oom_kill_notified"] == ()
    assert DEFAULT_SETTINGS["resource_oom_kill"] is True

    empty = empty_board()
    assert empty["oom_kills"] == {}
    assert empty["oom_kill_keys"] == {}

    with scratch_log(tmp_path / "d7.sqlite") as evlog:
        assert evlog.made["oom_kill"] == 0

    oom_ev = {
        "type": "oom_kill",
        "ts": "2026-12-25T10:05:00.000Z",
        "id": "ok1",
        "dedup_key": "klog:local:boot-1:4210:python3:5005.2",
        "source": "dmesg",
        "host": None,
        "session": WORKER_ID,
        "session_name": "worker",
        "kind": "process",
        "pid": 4210,
        "comm": "python3",
        "command": "python3 train.py",
        "container": None,
        "container_id": None,
        "image": None,
        "finished_at": None,
        "rss_bytes": 1 * GIB,
        "rss_mb": 1024.0,
        "mem_limit_bytes": None,
        "cgroup": False,
        "inferred": False,
        "count": 1,
        "run_id": None,
        "run_name": None,
        "occurred_ts": "2026-12-25T10:05:00.000Z",
        "alert_id": "ua1",
    }
    notified_ev = {"type": "oom_kill_notified", "ts": "2026-12-25T10:05:01.000Z", "id": "ok1", "session": WORKER_ID}
    events = [
        _session_new("worker", WORKER_ID),
        oom_ev,
        notified_ev,
        {"type": "session_rename", "old": "worker", "new": "trainer", "ts": "2026-12-25T10:06:00.000Z"},
    ]

    # Folding oom_kill initializes notified_ts=None and indexes dedup_key
    b_before_notify = fold(events[:2])
    assert b_before_notify["oom_kills"]["ok1"]["notified_ts"] is None
    assert b_before_notify["oom_kill_keys"]["klog:local:boot-1:4210:python3:5005.2"] == "ok1"

    # Folding oom_kill_notified sets notified_ts
    b_after_notify = fold(events[:3])
    assert b_after_notify["oom_kills"]["ok1"]["notified_ts"] == "2026-12-25T10:05:01.000Z"

    # resolve_renames does not mutate oom_kill or oom_kill_notified
    resolved = resolve_renames([dict(e) for e in events])
    assert resolved[1] == oom_ev
    assert resolved[2] == notified_ev

    # session_forget retains oom_kills and oom_kill_keys
    events.append({"type": "session_forget", "name": "trainer", "ts": "2026-12-25T10:07:00.000Z"})
    b_forgotten = fold(events)
    assert "trainer" not in b_forgotten["sessions"]
    assert "ok1" in b_forgotten["oom_kills"]
    assert b_forgotten["oom_kill_keys"]["klog:local:boot-1:4210:python3:5005.2"] == "ok1"


def test_d7_restart_dedup_across_reopened_event_log(tmp_path: Path):
    """D7: Reopening EventLog on the same SQLite DB prevents duplicate oom_kill and user_alert events across restarts."""
    db_path = tmp_path / "restart.sqlite"
    kline = "[5005.2] Out of memory: Killed process 4210 (python3) total-vm:4000kB, anon-rss:2000kB, file-rss:0kB, shmem-rss:0kB"
    docker_rec = _docker_oom_record("c-restart", finished_at="2027-01-15T08:00:05Z", finished_epoch=1_800_000_005.0)

    with scratch_log(db_path) as log1:
        log1.append(_session_new("worker", WORKER_ID))
        srv1 = SimpleNamespace(log=log1, push_peer=AsyncMock(return_value=True), telegram=None)
        mon1 = OomMonitor(srv1, started_epoch=START)
        _record_worker(mon1, 4210)
        _record_worker(mon1, 4211, host=REMOTE, now=1_800_000_010.0)
        # Baseline + emit 1 kernel OOM + 1 Docker OOM
        _observe(mon1, 5000.0, vm=10, cg=1, live={4210})
        emitted1 = _observe(mon1, 5010.0, vm=12, cg=1, now=START + 10, lines=[kline], docker=[docker_rec])
        assert len(emitted1) == 2

        # Also emit 1 counter-fallback OOM on a remote host
        _observe(mon1, 100.0, vm=50, cg=5, now=START + 10, host=REMOTE, boot="rboot-1", source="none", live={4211})
        emitted_cnt = _observe(mon1, 110.0, vm=51, cg=6, now=START + 20, host=REMOTE, boot="rboot-1", source="none")
        assert len(emitted_cnt) == 1
        before_ooms = len([e for e in log1.events if e["type"] == "oom_kill"])
        before_uas = len([e for e in log1.events if e["type"] == "user_alert" and e["kind"] == "oom_kill"])
        assert before_ooms == 3 and before_uas == 3

    # Reopen the same SQLite DB and replay the exact same observations
    with scratch_log(db_path) as log2:
        srv2 = SimpleNamespace(log=log2, push_peer=AsyncMock(return_value=True), telegram=None)
        mon2 = OomMonitor(srv2, started_epoch=START)
        _record_worker(mon2, 4210)
        assert _observe(mon2, 5010.0, vm=12, cg=1, now=START + 30, lines=[kline], docker=[docker_rec]) == []
        # Re-feeding same kernel/docker on subsequent poll after restart baseline still emits nothing
        assert _observe(mon2, 5020.0, vm=12, cg=1, now=START + 40, lines=[kline], docker=[docker_rec]) == []
        # Counter baseline on reopened monitor also produces zero duplicates
        assert _observe(mon2, 110.0, vm=51, cg=6, now=START + 30, host=REMOTE, boot="rboot-1", source="none") == []
        assert len([e for e in log2.events if e["type"] == "oom_kill"]) == before_ooms
        assert len([e for e in log2.events if e["type"] == "user_alert" and e["kind"] == "oom_kill"]) == before_uas


# D8 — Tracked run OOM enrichment & Server.poll() pre-probe


def _start_worker(inproc):
    """Start an in-process server with a worker session."""
    inproc.start_server()
    srv = inproc._server
    assert srv is not None
    return srv, inproc.add_session("worker")


def _five_seconds_ago():
    """Return a recent run timestamp in event log format."""
    return (datetime.now(UTC) - timedelta(seconds=5)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _track(log, sid, ts, run_id, name, pid, path):
    """Register a short run with Telegram notifications disabled."""
    log.append(
        {
            "type": "run_track",
            "id": run_id,
            "ts": ts,
            "session": sid,
            "name": name,
            "log": path,
            "pid": pid,
            "stall_minutes": 15,
            "telegram": False,
        }
    )


LOCAL_BASELINE = ("boot-local", 1000.0, 10, 1)
SHORT_BASELINE = ("b1", 100.0, 1, 0)


def _record_run_kill(srv, sid, run_id, name, pid, path, *, baseline, ktime, rss):
    """Observe a run alive and then killed four seconds later."""
    boot, uptime, vm, cg = baseline
    now = time.time()
    srv.oom.record_run(run_id, name, sid, "worker", pid, str(path), now=now - 4.0)
    _observe(srv.oom, uptime, vm=vm, cg=cg, now=now - 4.0, boot=boot, live={pid})
    line = (
        f"[{ktime}] Out of memory: Killed process {pid} (python3) "
        f"total-vm:{2 * rss}kB, anon-rss:{rss}kB, file-rss:0kB, shmem-rss:0kB"
    )
    return _observe(srv.oom, uptime + 4.0, vm=vm + 1, cg=cg, now=now, boot=boot, lines=[line])


def _spawn_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5)
    return proc.pid


def test_d8_tracked_run_oom_enrichment_views_and_telegram_eligibility(inproc: InprocFlotilla):
    """D8: Dead tracked run matching a local OOM kill becomes failed/OOM-killed with telegram_eligible=True across views and alerts."""
    srv, sid = _start_worker(inproc)
    srv.log.append(_session_state("worker", sid))
    pushed: list[tuple[str, str, dict]] = []

    async def fake_push_peer(name: str, text: str, meta: dict, **_kw) -> bool:
        pushed.append((name, text, meta))
        return True

    srv.push_peer = fake_push_peer

    dead_pid = _spawn_dead_pid()
    log_path = inproc.tmp("train.log")
    log_path.write_text("starting epoch 1\n", encoding="utf-8")

    # Register run started 5 seconds ago with telegram=False (well under 20 min)
    started_ts = _five_seconds_ago()
    _track(srv.log, sid, started_ts, "r1", "train-job", dead_pid, str(log_path))

    # Also register a non-OOM run to check default False/None fields
    other_log = inproc.tmp("plain.log")
    other_log.write_text("running\n", encoding="utf-8")
    _track(srv.log, sid, started_ts, "r-plain", "plain-job", None, str(other_log))

    # Record a matching local OOM kill for dead_pid right now
    [oom_ev] = _record_run_kill(
        srv, sid, "r1", "train-job", dead_pid, log_path, baseline=LOCAL_BASELINE, ktime=1003.5, rss=4194304
    )
    oom_id = oom_ev["id"]

    runs.poll_runs(srv)

    # run_state event has failed + OOM-killed + oom_killed + oom_kill_id
    r1_states = [e for e in srv.log.events if e.get("type") == "run_state" and e.get("id") == "r1"]
    assert r1_states, "expected terminal run_state event"
    final = r1_states[-1]
    assert final["state"] == "failed"
    assert final["outcome"] == "OOM-killed"
    assert final["oom_killed"] is True
    assert final["oom_kill_id"] == oom_id

    # Views & GET /api/runs expose oom_killed and oom_kill_id
    all_views = {r["id"]: r for r in runs.all_runs_view(srv)}
    assert (all_views["r1"]["oom_killed"], all_views["r1"]["oom_kill_id"]) == (True, oom_id)
    assert (all_views["r-plain"]["oom_killed"], all_views["r-plain"]["oom_kill_id"]) == (False, None)

    sess_views = {r["id"]: r for r in runs.session_runs(srv, srv.log.board, sid)}
    assert "r1" not in sess_views  # session_runs returns active runs only
    assert (sess_views["r-plain"]["oom_killed"], sess_views["r-plain"]["oom_kill_id"]) == (False, None)

    full_views = {r["id"]: r for r in runs.runs_for_session(srv, "worker", full=True)}
    assert (full_views["r1"]["oom_killed"], full_views["r1"]["oom_kill_id"]) == (True, oom_id)
    assert (full_views["r-plain"]["oom_killed"], full_views["r-plain"]["oom_kill_id"]) == (False, None)

    status, _, body = inproc.http("/api/runs")
    assert status == 200
    api_runs = {r["id"]: r for r in json.loads(body)}
    assert (api_runs["r1"]["oom_killed"], api_runs["r1"]["oom_kill_id"]) == (True, oom_id)
    assert (api_runs["r-plain"]["oom_killed"], api_runs["r-plain"]["oom_kill_id"]) == (False, None)

    # user_alert(kind="run") has telegram_eligible=True, oom_killed=True, oom_kill_id, and text naming OOM-killed + PID/RSS
    run_uas = [
        e
        for e in srv.log.events
        if e.get("type") == "user_alert" and e.get("kind") == "run" and e["data"].get("run_id") == "r1"
    ]
    assert len(run_uas) == 1
    ua = run_uas[0]
    assert ua["data"]["telegram_eligible"] is True
    assert ua["data"]["oom_killed"] is True
    assert ua["data"]["oom_kill_id"] == oom_id
    assert "oom-killed" in ua["text"].lower()
    assert str(dead_pid) in ua["text"]
    assert "4" in ua["text"]  # 4 GiB / 4096 MiB RSS

    # Session <flotilla-alert kind="run"> is queued and notes the OOM kill
    queued_run_alerts = [entry for entry in srv.pending_alerts if entry["to"] == sid and entry["kind"] == "run"]
    assert queued_run_alerts and "oom-killed" in queued_run_alerts[-1]["text"].lower(), queued_run_alerts


def test_d8_tracked_run_failed_with_note_combines_oom_outcome(inproc: InprocFlotilla):
    """D8: When a run log printed {"failed": true, "note": "..."} and was OOM-killed, outcome is 'OOM-killed: <note>'."""
    srv, sid = _start_worker(inproc)
    dead_pid = _spawn_dead_pid()
    log_path = inproc.tmp("noted.log")
    log_path.write_text(progress_line(done=5, failed=True, note="batch 42"), encoding="utf-8")

    started_ts = _five_seconds_ago()
    _track(srv.log, sid, started_ts, "r-note", "noted-job", dead_pid, str(log_path))
    _record_run_kill(
        srv, sid, "r-note", "noted-job", dead_pid, log_path, baseline=LOCAL_BASELINE, ktime=1003.5, rss=500
    )
    runs.poll_runs(srv)
    final = [e for e in srv.log.events if e.get("type") == "run_state" and e.get("id") == "r-note"][-1]
    assert final["state"] == "failed"
    assert final["outcome"] == "OOM-killed: batch 42"
    assert final["oom_killed"] is True


def test_d8_finished_run_and_non_oom_short_run_and_mock_server_without_oom(inproc: InprocFlotilla, tmp_path: Path):
    """D8: finished=true stays ended; non-OOM short run keeps telegram_eligible=False; poll_runs works on mock servers without .oom."""
    srv, sid = _start_worker(inproc)
    started_ts = _five_seconds_ago()

    # 1. finished: true before exiting -> stays state="ended" even with matching OOM PID
    pid_fin = _spawn_dead_pid()
    log_fin = inproc.tmp("fin.log")
    log_fin.write_text(progress_line(done=10, total=10, finished=True), encoding="utf-8")
    _track(srv.log, sid, started_ts, "r-fin", "fin-job", pid_fin, str(log_fin))
    _record_run_kill(srv, sid, "r-fin", "fin-job", pid_fin, log_fin, baseline=SHORT_BASELINE, ktime=103.0, rss=500)

    # 2. Non-OOM short run (5s, telegram=False)
    pid_normal = _spawn_dead_pid()
    log_normal = inproc.tmp("normal.log")
    log_normal.write_text("exited cleanly\n", encoding="utf-8")
    _track(srv.log, sid, started_ts, "r-norm", "norm-job", pid_normal, str(log_normal))
    runs.poll_runs(srv)

    fin_state = [e for e in srv.log.events if e.get("type") == "run_state" and e.get("id") == "r-fin"][-1]
    assert fin_state["state"] == "ended"
    assert fin_state.get("oom_killed", False) is False

    norm_ua = next(
        e
        for e in srv.log.events
        if e.get("type") == "user_alert" and e.get("kind") == "run" and e["data"].get("run_id") == "r-norm"
    )
    assert norm_ua["data"]["telegram_eligible"] is False
    assert norm_ua["data"].get("oom_killed", False) is False

    # 3. Direct synchronous runs.poll_runs on a mock server with NO .oom attribute
    with scratch_log(tmp_path / "no_oom.sqlite") as evlog:
        evlog.append(_session_new("w", WORKER_ID))
        mock_log = tmp_path / "mock.log"
        mock_log.write_text("hi\n", encoding="utf-8")
        _track(evlog, WORKER_ID, started_ts, "r-mock", "mock-job", _spawn_dead_pid(), str(mock_log))
        mock_srv = SimpleNamespace(
            log=evlog,
            run_tails={},
            run_live={},
            runs_from_before_restart=set(),
            last_run_check=None,
            pending_alerts=[],
            telegram=None,
            links={},
        )
        runs.poll_runs(mock_srv)
        assert [e for e in evlog.events if e.get("type") == "run_state" and e.get("id") == "r-mock"]


def test_d8_server_poll_pre_probes_local_oom_before_poll_runs(inproc: InprocFlotilla, monkeypatch):
    """D8: Server.poll() awaits self.oom.probe_local() immediately before poll_runs(self) when an active tracked run's PID dies."""
    srv, sid = _start_worker(inproc)
    dead_pid = _spawn_dead_pid()
    log_path = inproc.tmp("preprobe.log")
    log_path.write_text("working\n", encoding="utf-8")

    started_ts = _five_seconds_ago()
    _track(srv.log, sid, started_ts, "r-pre", "preprobe-job", dead_pid, str(log_path))

    order: list[str] = []
    orig_probe = srv.oom.probe_local
    orig_poll_runs = runs.poll_runs

    async def spy_probe():
        order.append("probe_local")
        return await orig_probe()

    def spy_poll_runs(s):
        order.append("poll_runs")
        return orig_poll_runs(s)

    # Set up baseline + fake dmesg returning OOM kill for dead_pid on probe_local()
    jctl = _write_exe(inproc.tmp("jctl"), "#!/bin/sh\necho '-- No entries --'\nexit 0\n")
    dmesg_file = inproc.tmp("dmesg.out")
    dmesg_file.write_text("", encoding="utf-8")
    dmesg = _write_exe(inproc.tmp("dmesg"), f"#!/bin/sh\ncat '{dmesg_file}'\nexit 0\n")
    monkeypatch.setenv("FLOTILLA_JOURNALCTL", str(jctl))
    monkeypatch.setenv("FLOTILLA_DMESG", str(dmesg))

    # Establish baseline first
    srv.oom.record_run("r-pre", "preprobe-job", sid, "worker", dead_pid, str(log_path), now=time.time())
    asyncio.run(srv.oom.probe_local())
    # Now inject the OOM kill line for dead_pid with monotonic time > current uptime
    cur_uptime = float(Path("/proc/uptime").read_text().split()[0])
    dmesg_file.write_text(
        f"[{cur_uptime + 1.0:.2f}] Out of memory: Killed process {dead_pid} (python3) "
        "total-vm:2000kB, anon-rss:1000kB, file-rss:0kB, shmem-rss:0kB\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(srv.oom, "probe_local", spy_probe)
    monkeypatch.setattr(runs, "poll_runs", spy_poll_runs)
    monkeypatch.setattr("flotilla.server.poll_runs", spy_poll_runs)
    # Stub heavy unrelated poll steps on Server.poll() so we isolate the run/OOM path cleanly
    monkeypatch.setattr("flotilla.server.live_runners", lambda *a, **kw: {})

    asyncio.run(srv.poll())

    assert "probe_local" in order and "poll_runs" in order, order
    assert order.index("probe_local") < order.index("poll_runs"), order
    final = [e for e in srv.log.events if e.get("type") == "run_state" and e.get("id") == "r-pre"][-1]
    assert final["state"] == "failed"
    assert final["oom_killed"] is True


# D9 — User alert formatting & Telegram routing


def test_d9_user_alert_formatting_and_structured_data(server):
    """D9: oom_alert_text and logged user_alert include host, session/unattributed label, process/container, PID/short ID, RSS, command, and structured data."""
    mon = OomMonitor(server, started_epoch=START)
    mon.record_processes(
        None,
        {4210: _proc(4210, argv=["python3", "train_model.py", "--epochs", "5"], mem_bytes=2 * GIB)},
        {4210: "python3"},
        now=START,
    )
    _observe(mon, 1000.0, vm=1, cg=0, boot="b1", live={4210})
    kline_attr = (
        "[1005.0] Out of memory: Killed process 4210 (python3) "
        "total-vm:8388608kB, anon-rss:4194304kB, file-rss:0kB, shmem-rss:0kB"
    )
    kline_unattr = (
        "[1006.0] Out of memory: Killed process 9999 (mystery) "
        "total-vm:2048kB, anon-rss:1024kB, file-rss:0kB, shmem-rss:0kB"
    )
    docker_rec = _docker_oom_record(
        "c-fmt", name="gpu-box", finished_at="2027-01-15T08:00:08Z", finished_epoch=1_800_000_008.0
    )
    unlabelled = _docker_oom_record(
        "unknown", labels={}, finished_epoch=1_800_000_009.0, finished_at="2027-01-15T08:00:09Z"
    )
    emitted = _observe(
        mon,
        1010.0,
        vm=3,
        cg=0,
        now=START + 10,
        boot="b1",
        lines=[kline_attr, kline_unattr],
        docker=[docker_rec, unlabelled],
    )
    assert len(emitted) == 2
    assert all(e["session"] == WORKER_ID for e in emitted)

    # Check direct oom_alert_text helper too
    ev_4210 = next(e for e in emitted if e["pid"] == 4210)
    rem_rec = {**ev_4210, "host": REMOTE}
    rem_text = oom_alert_text(rem_rec, "worker")
    assert REMOTE in rem_text and "worker" in rem_text and "python3" in rem_text and "4210" in rem_text

    uas = _oom_alerts(server)
    assert len(uas) == 2
    ua_attr = next(a for a in uas if a["data"]["pid"] == 4210)
    assert all(a["data"]["pid"] != 9999 for a in uas)
    ua_docker = next(a for a in uas if a["data"]["kind"] == "container")

    # Attributed local process alert
    assert ua_attr["session"] == WORKER_ID
    assert "local host" in ua_attr["text"].lower()
    assert "worker" in ua_attr["text"]
    assert "python3" in ua_attr["text"]
    assert "4210" in ua_attr["text"]
    assert "train_model.py" in ua_attr["text"]
    assert any(tok in ua_attr["text"] for tok in ("4.0 GiB", "4 GiB", "4.0 GB", "4 GB", "4096 MiB", "4096 MB"))

    required_data_keys = {
        "oom_id",
        "source",
        "kind",
        "host",
        "pid",
        "comm",
        "command",
        "container",
        "image",
        "finished_at",
        "rss_bytes",
        "rss_mb",
        "cgroup",
        "inferred",
        "count",
        "run_id",
        "run_name",
        "occurred_ts",
    }
    assert required_data_keys <= set(ua_attr["data"]), sorted(required_data_keys - set(ua_attr["data"]))

    # Historical host alerts still need to render on replay.
    legacy = {**ev_4210, "session": None, "command": None, "pid": 9999, "comm": "mystery"}
    legacy_text = oom_alert_text(legacy, None)
    assert "unattributed host process" in legacy_text.lower()
    assert "mystery" in legacy_text
    assert "9999" in legacy_text

    # Docker container alert
    assert ua_docker["session"] == WORKER_ID
    assert "gpu-box" in ua_docker["text"]
    assert docker_rec.container in ua_docker["text"]


def _telegram(server, request, monkeypatch):
    """Route Telegram requests to a disposable fake API."""
    fake = FakeTelegram()
    request.addfinalizer(fake.close)
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setenv("FLOTILLA_TELEGRAM_API", fake.url)
    return fake, Telegram(server)


def test_d9_telegram_oom_kill_kind_api_and_immediate_delivery(server, tmp_path: Path, monkeypatch, request):
    """D9: telegram.KINDS['oom_kill'] defaults True, /api/telegram accepts oom_kill toggle, and Telegram.notify queues immediately to Alerts topic."""
    assert tg_mod.KINDS["oom_kill"] is True

    # HTTP API /api/telegram accepts {"kinds": {"oom_kill": false|true}}
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", TOKEN)
    srv, client, _ = _make_app(tmp_path / "api", monkeypatch)
    try:
        api_tg = Telegram(srv)
        monkeypatch.setattr(R, "telegram", api_tg)
        r_false = client.post("/api/telegram", json={"kinds": {"oom_kill": False}}, auth=AUTH, headers=HEADERS)
        assert r_false.status_code == 200, r_false.text
        assert r_false.json()["kinds"]["oom_kill"] is False
        r_true = client.post("/api/telegram", json={"kinds": {"oom_kill": True}}, auth=AUTH, headers=HEADERS)
        assert r_true.status_code == 200, r_true.text
        assert r_true.json()["kinds"]["oom_kill"] is True
    finally:
        srv.log.db.close()

    # Telegram.notify immediate queueing & kind toggle
    fake, tg = _telegram(server, request, monkeypatch)
    assert tg.state["kinds"].get("oom_kill") is True
    tg.state["linked"] = {"chat_id": CHAT, "user_id": 42, "name": "Alice", "username": "alice"}
    tg.state["topics"] = TOPICS.copy()

    server.log.append(
        {
            "type": "user_alert",
            "id": "ua-oom-1",
            "kind": "oom_kill",
            "session": WORKER_ID,
            "text": "OOM kill on local host (worker): python3 (pid 4210, 4.0 GiB RSS)",
            "data": {"oom_id": "ok1", "pid": 4210, "comm": "python3", "host": None},
        }
    )
    [oom_ua] = _oom_alerts(server)
    tg.notify(oom_ua)
    assert len(tg.queue) == 1
    queued = tg.queue[0]
    assert queued["method"] == "sendMessage"
    assert queued["params"]["chat_id"] == CHAT
    assert "[oom_kill]" in queued["params"]["text"]
    assert oom_ua["text"] in queued["params"]["text"]
    assert "http://" in queued["params"]["text"]

    async def drain_one():
        async with asyncio.TaskGroup() as group:
            sender = group.create_task(tg.send_queue())
            async with asyncio.timeout(5):
                while not fake.delivered:
                    await asyncio.sleep(0.01)
            sender.cancel()

    asyncio.run(drain_one())
    [(params, _)] = fake.delivered
    assert (params["chat_id"], params.get("message_thread_id")) == (CHAT, TOPICS["Alerts"])

    # When kinds["oom_kill"] is False, nothing is queued
    tg.queue.clear()
    tg.state["kinds"]["oom_kill"] = False
    tg.notify(oom_ua)
    assert list(tg.queue) == []


def test_d9_telegram_delivers_oom_killed_short_tracked_run_immediately(inproc: InprocFlotilla, monkeypatch, request):
    """D9: Tracked run alerts produced by poll_runs for an OOM-killed 5s telegram=False run pass Telegram.notify immediately."""
    srv, sid = _start_worker(inproc)

    fake, tg = _telegram(srv, request, monkeypatch)
    tg.state["linked"] = {"chat_id": CHAT, "user_id": 42, "name": "Alice", "username": "alice"}
    tg.state["topics"] = TOPICS.copy()

    dead_pid = _spawn_dead_pid()
    log_path = inproc.tmp("tg_short.log")
    log_path.write_text("starting\n", encoding="utf-8")
    started_ts = _five_seconds_ago()
    _track(srv.log, sid, started_ts, "r-tg-oom", "short-oom-job", dead_pid, str(log_path))
    _record_run_kill(
        srv, sid, "r-tg-oom", "short-oom-job", dead_pid, log_path, baseline=SHORT_BASELINE, ktime=103.0, rss=4194304
    )
    runs.poll_runs(srv)
    run_ua = next(
        e
        for e in srv.log.events
        if e.get("type") == "user_alert" and e.get("kind") == "run" and e["data"].get("run_id") == "r-tg-oom"
    )
    assert run_ua["data"]["oom_killed"] is True
    assert run_ua["data"]["telegram_eligible"] is True
    tg.notify(run_ua)
    assert len(tg.queue) == 1
    assert "OOM-killed" in tg.queue[0]["params"]["text"]


# D10 — Session <flotilla-alert kind="oom_kill"> delivery & chat dedup


def test_d10_deliver_reaches_running_sdk_escapes_xml_and_dedups_chat_timeline(server, tmp_path: Path):
    """D10: deliver() sends XML-escaped alert with meta {kind, id} to running SDK session, logs alert + oom_kill_notified, and hides duplicate in chat_timeline."""
    mon = OomMonitor(server, started_epoch=START)
    mon.record_processes(
        None,
        {
            4210: _proc(
                4210, argv=["python3", "-c", "print('<script>&x > y')"], flotilla_id=WORKER_ID, mem_bytes=1 * GIB
            )
        },
        {4210: "bad<p>&1"},
        now=START,
    )
    _observe(mon, 1000.0, vm=1, cg=0, boot="b1", live={4210})
    kline = (
        "[1005.0] Out of memory: Killed process 4210 (bad<p>&1) "
        "total-vm:4000kB, anon-rss:2000kB, file-rss:0kB, shmem-rss:0kB"
    )
    [oom_ev] = _observe(mon, 1010.0, vm=2, cg=0, now=START + 10, boot="b1", lines=[kline])

    # Also verify oom_peer_text escapes XML characters directly
    direct_peer = oom_peer_text(oom_ev)
    assert "<script>" not in direct_peer and "&lt;script&gt;" in direct_peer
    assert "<p>" not in direct_peer and "&lt;p&gt;" in direct_peer
    assert "&amp;" in direct_peer

    asyncio.run(mon.deliver())

    assert server.push_peer.await_count == 1
    name, body, meta = server.push_peer.await_args_list[0].args
    assert name == "worker"
    assert "<script>" not in body and "&lt;script&gt;" in body
    assert "<p>" not in body and "&lt;p&gt;" in body
    assert meta == {"kind": "oom_kill", "id": oom_ev["alert_id"]}

    # Logs alert + oom_kill_notified
    peer_alerts = [e for e in _events(server, "alert") if e.get("kind") == "oom_kill"]
    assert len(peer_alerts) == 1
    assert peer_alerts[0]["to"] == "worker"
    assert peer_alerts[0]["delivery"] == "peer"

    notified = _events(server, "oom_kill_notified")
    assert len(notified) == 1
    assert notified[0]["id"] == oom_ev["id"]
    assert notified[0]["session"] == WORKER_ID

    # Second deliver() does not re-send
    asyncio.run(mon.deliver())
    assert server.push_peer.await_count == 1

    # Chat timeline hides duplicate board user_alert when transcript carries <flotilla-alert kind="oom_kill" id="<alert_id>">
    [ua_ev] = _oom_alerts(server)
    t_jsonl = tmp_path / "transcript.jsonl"
    t_jsonl.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": ua_ev["ts"],
                "message": {
                    "role": "user",
                    "content": f'<flotilla-alert kind="oom_kill" id="{oom_ev["alert_id"]}">{body}</flotilla-alert>',
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    transcript_items = transcript_chat(t_jsonl)
    assert len(transcript_items) == 1
    assert transcript_items[0]["kind"] == "alert"
    assert transcript_items[0]["id"] == oom_ev["alert_id"]
    hidden = chat_timeline.hidden_alerts(
        [(chat_timeline.instant(ua_ev["ts"]), 0, ua_ev)], transcript_items, 0, len(transcript_items)
    )
    assert hidden == {0}


def test_d10_deliver_skips_ineligible_sessions_and_not_waking(tmp_path: Path):
    """D10: deliver() skips stopped, hibernated, errored, non-SDK, forgotten, and unattributed kills; oom_kill is not in WAKING_ALERT_KINDS."""
    assert "oom_kill" not in auto_hibernate.WAKING_ALERT_KINDS

    with scratch_log(tmp_path / "ineligible.sqlite") as evlog:
        evlog.append_many(
            [
                _session_new("stopped_s", "id-stopped"),
                _session_state("stopped_s", "id-stopped", running=False),
                _session_new("hib_s", "id-hib"),
                _session_state("hib_s", "id-hib", running=False),
                {
                    "type": "session_hibernated",
                    "session": "id-hib",
                    "hibernated": True,
                    "ts": "2026-12-25T10:00:05.000Z",
                },
                _session_new("err_s", "id-err"),
                _session_state("err_s", "id-err"),
                {"type": "session_error", "name": "err_s", "text": "boom", "ts": "2026-12-25T10:00:06.000Z"},
                _session_new("scr_s", "id-scr", kind="screen"),
                _session_state("scr_s", "id-scr"),
                _session_new("gone_s", "id-gone"),
                _session_state("gone_s", "id-gone"),
            ]
        )
        assert auto_hibernate.is_sleeping(evlog.board["sessions"]["hib_s"]) is True
        assert evlog.board["sessions"]["err_s"]["error"] is not None

        srv = SimpleNamespace(
            log=evlog,
            config=SimpleNamespace(state=tmp_path, home=tmp_path, bind="127.0.0.1", port=8005),
            push_peer=AsyncMock(return_value=True),
            telegram=None,
        )
        mon = OomMonitor(srv, started_epoch=START)
        procs = {
            2001: _proc(2001, flotilla_id="id-stopped", flotilla_name="stopped_s"),
            2002: _proc(2002, flotilla_id="id-hib", flotilla_name="hib_s"),
            2003: _proc(2003, flotilla_id="id-err", flotilla_name="err_s"),
            2004: _proc(2004, flotilla_id="id-scr", flotilla_name="scr_s"),
            2005: _proc(2005, flotilla_id="id-gone", flotilla_name="gone_s"),
            2006: _proc(2006, flotilla_id=None, flotilla_name=None),
        }
        mon.record_processes(None, procs, {p: "python3" for p in procs}, now=START)
        evlog.append({"type": "session_forget", "name": "gone_s", "ts": "2026-12-25T10:00:10.000Z"})

        _observe(mon, 1000.0, vm=1, cg=0, boot="b1", live=set(procs))
        lines = [
            f"[{1005 + i}.0] Out of memory: Killed process {pid} (python3) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
            for i, pid in enumerate(sorted(procs))
        ]
        emitted = _observe(mon, 1020.0, vm=7, cg=0, now=START + 20, boot="b1", lines=lines)
        assert sorted(e["pid"] for e in emitted) == [2001, 2002, 2003, 2004, 2005]
        asyncio.run(mon.deliver())
        assert srv.push_peer.await_count == 0
        assert [e for e in evlog.events if e["type"] == "oom_kill_notified"] == []


# D11 — Settings API & Resource Alerts mode integration


def test_d11_settings_api_resource_oom_kill_validation_and_replay(tmp_path: Path, monkeypatch):
    """D11: GET/POST /api/settings exposes, persists, and strictly validates boolean resource_oom_kill."""
    srv, client, _ = _make_app(tmp_path, monkeypatch)
    try:
        r_get = client.get("/api/settings", auth=AUTH)
        assert r_get.status_code == 200, r_get.text
        assert r_get.json()["resource_oom_kill"] is True

        r_off = client.post("/api/settings", json={"resource_oom_kill": False}, auth=AUTH, headers=HEADERS)
        assert r_off.status_code == 200, r_off.text
        assert r_off.json()["resource_oom_kill"] is False
        setting_evs = [e for e in srv.log.events if e.get("type") == "setting" and e.get("key") == "resource_oom_kill"]
        assert setting_evs[-1]["value"] is False

        # Persists across EventLog replay
        replayed = fold([dict(e) for e in srv.log.events])
        assert replayed["settings"]["resource_oom_kill"] is False

        # Non-boolean values rejected with 422
        for bad in (0, 1, "true", "false", None, []):
            r_bad = client.post("/api/settings", json={"resource_oom_kill": bad}, auth=AUTH, headers=HEADERS)
            assert r_bad.status_code == 422, (bad, r_bad.status_code, r_bad.text)
    finally:
        srv.log.db.close()


@pytest.mark.parametrize(
    "disable_setting",
    [("resource_mode", "off"), ("resource_oom_kill", False)],
    ids=("resource-mode-off", "resource-oom-kill-false"),
)
def test_d11_disabled_modes_suppress_alerts_advance_baseline_and_do_not_replay_backlog(server, disable_setting):
    """D11: Disabled resource_mode/resource_oom_kill suppresses alerts while keeping baselines & cache updated; re-enabling does not replay missed kills."""
    key, val = disable_setting
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 6666)
    assert oom_enabled(server.log.board) is True

    # Baseline while enabled
    _observe(mon, 1000.0, vm=10, cg=1, boot="b1", live={6666})

    # Disable
    server.log.append({"type": "setting", "key": key, "value": val})
    mon.apply_settings()
    assert oom_enabled(server.log.board) is False

    # While disabled: cache still records processes, kills emit nothing and baselines advance
    mon.record_processes(None, {7777: _proc(7777)}, {7777: "python3"}, now=1_800_000_005.0)
    assert mon.lookup(None, 7777, now=1_800_000_006.0) is not None

    missed_line = "[1008.0] Out of memory: Killed process 6666 (missed) total-vm:1000kB, anon-rss:500kB, file-rss:0kB, shmem-rss:0kB"
    assert _observe(mon, 1010.0, vm=11, cg=2, now=START + 10, boot="b1", lines=[missed_line]) == []
    asyncio.run(mon.deliver())
    assert _events(server, "oom_kill") == []
    assert _oom_alerts(server) == []
    assert server.push_peer.await_count == 0

    # Re-enable: missed kill must NOT be replayed; new kill alerts immediately
    server.log.append({"type": "setting", "key": "resource_mode", "value": "alert"})
    server.log.append({"type": "setting", "key": "resource_oom_kill", "value": True})
    mon.apply_settings()
    assert oom_enabled(server.log.board) is True

    assert _observe(mon, 1015.0, vm=11, cg=2, now=START + 15, boot="b1", lines=[missed_line]) == []

    new_line = "[1018.0] Out of memory: Killed process 7777 (python3) total-vm:2000kB, anon-rss:1000kB, file-rss:0kB, shmem-rss:0kB"
    emitted = _observe(mon, 1020.0, vm=12, cg=2, now=START + 20, boot="b1", lines=[missed_line, new_line])
    assert [e["pid"] for e in emitted] == [7777]
    assert emitted[0]["session"] == WORKER_ID


def test_d11_auto_stop_mode_alerts_normally_without_stopping(server):
    """D11: resource_mode='auto_stop' with resource_oom_kill=True alerts normally and never calls stop_process/stop_container."""
    server.log.append({"type": "setting", "key": "resource_mode", "value": "auto_stop"})
    assert oom_enabled(server.log.board) is True
    mon = OomMonitor(server, started_epoch=START)
    _record_worker(mon, 4210)
    _observe(mon, 1000.0, vm=10, cg=1, boot="b1", live={4210})
    kline = "[1005.0] Out of memory: Killed process 4210 (python3) total-vm:4000kB, anon-rss:2000kB, file-rss:0kB, shmem-rss:0kB"
    emitted = _observe(mon, 1010.0, vm=11, cg=1, now=START + 10, boot="b1", lines=[kline])
    assert len(emitted) == 1
    asyncio.run(mon.deliver())


# D12 — Frontend Bell, Toasts, NotifyDrawer, ResourceControls, TrackedRun, mock.ts

_TS_SANDBOX_JS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const ts = require("typescript");

function createTsSandbox({ mocks = {}, globals = {} } = {}) {
  const cache = new Map();
  function resolveFile(spec, fromDir) {
    if (mocks[spec]) return { kind: "mock", key: spec };
    if (spec.startsWith(".") || spec.startsWith("/")) {
      const base = spec.startsWith("/") ? spec : path.resolve(fromDir, spec);
      for (const cand of [base, base + ".ts", base + ".tsx", base + ".js", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
        if (fs.existsSync(cand) && fs.statSync(cand).isFile()) {
          for (const mk of Object.keys(mocks)) {
            if (mk.startsWith("/") && cand.endsWith(mk)) return { kind: "mock", key: mk };
          }
          return { kind: "file", file: cand };
        }
      }
    }
    return { kind: "node", key: spec };
  }
  function loadTs(filePath) {
    const abs = path.resolve(filePath);
    if (cache.has(abs)) return cache.get(abs).exports;
    const mod = { exports: {} };
    cache.set(abs, mod);
    const src = fs.readFileSync(abs, "utf8");
    const out = ts.transpileModule(src, {
      fileName: abs,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
        esModuleInterop: true,
      },
    }).outputText;
    const dir = path.dirname(abs);
    const localReq = (spec) => {
      const r = resolveFile(spec, dir);
      if (r.kind === "mock") return mocks[r.key];
      if (r.kind === "file") return loadTs(r.file);
      return require(r.key);
    };
    const sandbox = {
      require: localReq,
      module: mod,
      exports: mod.exports,
      __filename: abs,
      __dirname: dir,
      console,
      setTimeout,
      clearTimeout,
      setInterval: () => ({ unref() {} }),
      clearInterval() {},
      URL,
      URLSearchParams,
      AbortController,
      __FLOTILLA_VERSION__: { build: "test", commit: "test" },
      window: { location: { href: "http://localhost/", origin: "http://localhost", pathname: "/" }, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), addEventListener() {}, removeEventListener() {} },
      document: { title: "", visibilityState: "visible", addEventListener() {}, removeEventListener() {} },
      localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      ...globals,
    };
    vm.runInNewContext(out, sandbox, { filename: abs });
    return mod.exports;
  }
  return { loadTs };
}
"""


def _run_oom_node(body: str, args: dict | None = None):
    script = (
        f"const FRONTEND = {json.dumps(str(FRONTEND))};\n"
        f"const ARGS = {json.dumps(args or {})};\n"
        + _TS_SANDBOX_JS
        + "\n(async () => {\n"
        + body
        + "\n})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });\n"
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _antd_stub_js() -> str:
    return r"""
const React = require("react");
const ReactDOMServer = require("react-dom/server");
const mk = (tag) => (props) => React.createElement(tag, { className: props.className, role: props.role, title: props.title, "data-color": props.color }, props.children);
const DescriptionsStub = (props) => {
  const rows = (props.items || []).map((item, i) =>
    React.createElement("div", { key: item.key ?? i }, React.createElement("dt", null, item.label), React.createElement("dd", null, item.children))
  );
  return React.createElement("dl", null, rows, props.children);
};
DescriptionsStub.Item = (props) =>
  React.createElement("div", null, React.createElement("dt", null, props.label), React.createElement("dd", null, props.children));
const CheckboxStub = Object.assign(
  (props) =>
    React.createElement(
      "label",
      null,
      React.createElement("input", {
        type: "checkbox",
        checked: Boolean(props.checked),
        disabled: Boolean(props.disabled),
        "aria-label": props["aria-label"],
        onChange: props.onChange || (() => {}),
      }),
      props.children
    ),
  {
    Group: (props) =>
      React.createElement(
        "div",
        null,
        (props.options || []).map((o, i) =>
          React.createElement("label", { key: i }, typeof o === "string" ? o : o.label)
        ),
        props.children
      ),
  }
);
const RadioStub = Object.assign(
  (props) => React.createElement("label", null, React.createElement("input", { type: "radio", value: props.value, disabled: props.disabled }), props.children),
  {
    Group: (props) =>
      React.createElement(
        "div",
        { role: "radiogroup" },
        (props.options || []).map((o, i) => React.createElement("span", { key: i }, o.label)),
        props.children
      ),
    Button: (props) => React.createElement("button", { type: "button", disabled: props.disabled }, props.children),
  }
);
const antdStub = {
  Badge: mk("span"),
  Button: (props) => React.createElement("button", { type: "button", disabled: props.disabled }, props.children),
  Checkbox: CheckboxStub,
  Descriptions: DescriptionsStub,
  Drawer: (props) => (props.open ? React.createElement("aside", null, React.createElement("h2", null, props.title), props.extra, props.children) : null),
  Empty: (props) => React.createElement("div", null, props.description),
  Flex: mk("div"),
  InputNumber: (props) => React.createElement("input", { type: "number", value: props.value ?? "", disabled: props.disabled, onChange: () => {} }),
  Radio: RadioStub,
  Select: mk("select"),
  Space: mk("div"),
  Switch: (props) => React.createElement("input", { type: "checkbox", checked: Boolean(props.checked), disabled: props.disabled, onChange: () => {} }),
  Tabs: (props) => React.createElement("div", null, (props.items || []).map((t) => React.createElement("section", { key: t.key }, React.createElement("h3", null, t.label), t.children))),
  Tag: (props) => React.createElement("span", { "data-tag-color": props.color }, props.children),
  Typography: { Text: mk("span"), Paragraph: mk("p"), Title: mk("h3") },
  message: { error() {}, success() {} },
};
const boardUiStub = {
  EmptyValue: () => React.createElement("span", null, "—"),
  formatTimestamp: (v) => String(v || ""),
  orEmpty: (v) => (v == null || v === "" ? "—" : String(v)),
  useAction: () => ({ run: async () => {}, busy: () => false, pending: () => false, error: () => null, clearError: () => {} }),
  useConfirmAction: () => ({ run: async () => {}, pending: () => false }),
};
"""


@needs_node
def test_d12_frontend_notify_model_prefs_toasts_and_bell():
    """D12: model.ts, prefs.ts, Toasts.tsx, Bell.tsx, and useOpenAlert support kind='oom_kill' with exact labels, colors, and drawer opening."""
    got = _run_oom_node(
        _antd_stub_js()
        + r"""
const modelSb = createTsSandbox({
  mocks: {
    "../../api/http": { getJSON: async () => ({}), postJSON: async () => ({}), putJSON: async () => ({}) },
    "../../app/router": { Link: mk("a"), navigate() {}, openOnClick: () => {}, sessionPath: (n) => `/sessions/${n}` },
    "#board-ui": boardUiStub,
    antd: antdStub,
  },
});
const model = modelSb.loadTs(path.join(FRONTEND, "src/entities/notify/model.ts"));
const prefs = modelSb.loadTs(path.join(FRONTEND, "src/entities/notify/prefs.ts"));

const oomAttributed = model.readAlert({
  id: "ua-oom-1",
  kind: "oom_kill",
  session: "worker",
  session_id: "sid-w",
  text: "OOM kill on local host (worker): python3 (pid 4210)",
  ts: "2026-12-25T16:55:01Z",
  seen_ts: null,
  resolved_ts: null,
  data: {
    oom_id: "ok1",
    source: "dmesg",
    kind: "process",
    host: null,
    pid: 4210,
    comm: "python3",
    command: "python3 train.py",
    rss_bytes: 2147483648,
    rss_mb: 2048,
  },
}, (s) => s);

const oomRemoteUnattr = model.readAlert({
  id: "ua-oom-2",
  kind: "oom_kill",
  session: null,
  session_id: null,
  text: "OOM kill on worker1.example.test (unattributed host process): java (pid 777)",
  ts: "2026-12-25T16:56:01Z",
  seen_ts: null,
  resolved_ts: null,
  data: { oom_id: "ok2", source: "dmesg", kind: "process", host: "worker1.example.test", pid: 777, comm: "java" },
}, (s) => s);

const oomLocalUnattr = model.readAlert({
  id: "ua-oom-3",
  kind: "oom_kill",
  session: null,
  session_id: null,
  text: "OOM kill on local host (unattributed host process)",
  ts: "2026-12-25T16:57:01Z",
  seen_ts: null,
  resolved_ts: null,
  data: { oom_id: "ok3", source: "cgroup", kind: "host", host: null, inferred: true },
}, (s) => s);

const openedDrawers = [];
const notifyStub = {
  useNotify: () => ({
    messages: new Map(),
    missed: [],
    clearMissed: () => {},
    alerts: [oomAttributed, oomRemoteUnattr, oomLocalUnattr],
    telegram: { data: null, loading: false, error: null },
    refreshMessages: async () => {},
    refreshTelegram: async () => {},
    refreshAlerts: async () => {},
    toasts: [
      { id: "t1", type: "alert", alertId: "ua-oom-1" },
      { id: "t2", type: "alert", alertId: "ua-oom-2" },
      { id: "t3", type: "alert", alertId: "ua-oom-3" },
    ],
    closeToast: () => {},
    closeAllToasts: () => {},
    drawer: null,
    openDrawer: (d) => openedDrawers.push(d),
  }),
  useOptionalNotify: () => null,
};

const sharedUiMocks = {
  antd: antdStub,
  "@ant-design/icons": { BellOutlined: () => React.createElement("span", null, "bell"), CloseOutlined: () => React.createElement("span", null, "x") },
  "#board-ui": boardUiStub,
  "../../api/http": { getJSON: async () => ({}), postJSON: async () => ({}), putJSON: async () => ({}) },
  "../../app/router": { Link: mk("a"), navigate() {}, openOnClick: () => {}, sessionPath: (n) => `/sessions/${n}` },
  "../../app/title": { setTitleUnread() {} },
  "../../ui/useNarrow": { useNarrow: () => false },
  "../deploy/DeployCountdown": { useDeployCountdown: () => null },
  "../deploy/DeployNotice": { DeployNotice: () => null },
  "../deploy/provider": { useDeployNotice: () => ({ notice: null, dismiss: () => {} }) },
  "../sessions/board": { useBoard: () => ({ data: { sessions: { worker: { name: "worker" } } }, board: { sessions: { worker: { name: "worker" } } }, workspaces: { data: [] }, refresh: async () => {} }) },
  "./NotifyProvider": notifyStub,
  "/src/entities/notify/NotifyProvider.tsx": notifyStub,
  "./NotifyDrawer": { inlineAlert: () => null },
  "./ManagerApproval": { ManagerApproval: () => null },
};

const toastsSb = createTsSandbox({ mocks: sharedUiMocks });
const toastsMod = toastsSb.loadTs(path.join(FRONTEND, "src/entities/notify/Toasts.tsx"));
const toastsHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(toastsMod.Toasts));

// Exercise useOpenAlert with kind='oom_kill'
function OpenProbe() {
  const open = toastsMod.useOpenAlert();
  open(oomAttributed, false);
  return null;
}
ReactDOMServer.renderToStaticMarkup(React.createElement(OpenProbe));

// Force Bell drawer open by patching useState first boolean to true
const realUseState = React.useState;
let firstBool = true;
const patchedReact = {
  ...React,
  useSyncExternalStore(_sub, getSnap) {
    return getSnap();
  },
  useState(init) {
    if (init === false && firstBool) {
      firstBool = false;
      return [true, () => {}];
    }
    return realUseState(init);
  },
};
const bellSb = createTsSandbox({ mocks: { ...sharedUiMocks, react: patchedReact } });
const bellMod = bellSb.loadTs(path.join(FRONTEND, "src/entities/notify/Bell.tsx"));
const bellHtml = ReactDOMServer.renderToStaticMarkup(React.createElement(bellMod.Bell));

// Read default prefs via useNotifyPrefs
const origSync = React.useSyncExternalStore;
React.useSyncExternalStore = (_sub, getSnap) => getSnap();
const defaultPrefs = prefs.useNotifyPrefs();
React.useSyncExternalStore = origSync;

console.log(JSON.stringify({
  userKinds: Array.from(model.USER_ALERT_KINDS),
  telegramKinds: Array.from(model.TELEGRAM_KINDS),
  title: (model.ALERT_TITLES || toastsMod.ALERT_TITLES).oom_kill ?? null,
  color: (model.alertColor || toastsMod.alertColor)(oomAttributed) ?? null,
  prefDefault: defaultPrefs.alerts.oom_kill ?? null,
  openedDrawers,
  toastsHtml,
  bellHtml,
}));
"""
    )
    assert "oom_kill" in got["userKinds"], got
    assert "oom_kill" in got["telegramKinds"], got
    assert got["title"] == "OOM KILL", got
    assert got["color"] == "error", got
    assert got["prefDefault"] is True, got
    assert got["openedDrawers"] == [{"type": "alert", "id": "ua-oom-1"}], got

    for label in ("worker", REMOTE, "local host"):
        assert label in got["toastsHtml"], (label, got["toastsHtml"])
        assert label in got["bellHtml"], (label, got["bellHtml"])


@needs_node
def test_d12_frontend_notify_drawer_oom_and_run_views():
    """D12: NotifyDrawer renders OomKillAlertView (attributed + unattributed) and shows error OOM-killed tag in RunAlertView."""
    got = _run_oom_node(
        _antd_stub_js()
        + r"""
const sharedBase = {
  antd: antdStub,
  "@ant-design/icons": { CloseOutlined: () => React.createElement("span", null, "x") },
  "#board-ui": boardUiStub,
  "../../api/http": { getJSON: async () => ({}), postJSON: async () => ({}), putJSON: async () => ({}) },
  "../../app/router": { Link: mk("a"), navigate() {}, openOnClick: () => {}, sessionPath: (n) => `/sessions/${n}` },
  "../../ui/MarkdownText": { MarkdownText: (p) => React.createElement("div", null, p.text || p.children) },
  "../../ui/useNarrow": { useNarrow: () => false },
  "../deploy/DeployCountdown": { useDeployCountdown: () => null },
  "../deploy/DeployNotice": { DeployNotice: () => null },
  "../deploy/provider": { useDeployNotice: () => ({ notice: null, dismiss: () => {} }) },
  "../sessions/board": { useBoard: () => ({ data: { sessions: { worker: { name: "worker" } } }, board: { sessions: { worker: { name: "worker" } } }, workspaces: { data: [] }, refresh: async () => {} }) },
  "../sessions/cells": { RunStateTag: (p) => React.createElement("span", null, p.state) },
  "../sessions/QuestionForm": { QuestionForm: () => null },
  "../messages/actions": { MessageActions: () => null },
  "./ManagerApproval": { ManagerApproval: () => null },
};

const modelSb = createTsSandbox({ mocks: sharedBase });
const model = modelSb.loadTs(path.join(FRONTEND, "src/entities/notify/model.ts"));

const alertDocker = model.readAlert({
  id: "ua-docker",
  kind: "oom_kill",
  session: "worker",
  session_id: "sid-w",
  text: "OOM kill on worker1.example.test",
  ts: "2026-12-25T16:55:01Z",
  seen_ts: null,
  resolved_ts: null,
  data: {
    oom_id: "ok1",
    source: "docker",
    kind: "container",
    host: "worker1.example.test",
    pid: null,
    comm: "trainer-box",
    command: "python train.py --gpu",
    container: "abcdef123456",
    image: "pytorch:latest",
    finished_at: "2026-12-25T16:55:00Z",
    rss_bytes: 4294967296,
    rss_mb: 4096,
    run_id: "r1",
    run_name: "backfill",
  },
}, (s) => s);

const alertUnattr = model.readAlert({
  id: "ua-unattr",
  kind: "oom_kill",
  session: null,
  session_id: null,
  text: "OOM kill on local host",
  ts: "2026-12-25T16:56:01Z",
  seen_ts: null,
  resolved_ts: null,
  data: {
    oom_id: "ok2",
    source: "dmesg",
    kind: "process",
    host: null,
    pid: 9876,
    comm: "bigproc",
    command: "bigproc --all",
    rss_bytes: 1073741824,
    rss_mb: 1024,
  },
}, (s) => s);

const alertRunOom = model.readAlert({
  id: "ua-run-oom",
  kind: "run",
  session: "worker",
  session_id: "sid-w",
  text: "Run train-job failed: OOM-killed",
  ts: "2026-12-25T16:57:01Z",
  seen_ts: null,
  resolved_ts: null,
  data: {
    run_id: "r1",
    name: "train-job",
    state: "failed",
    outcome: "OOM-killed",
    oom_killed: true,
    oom_kill_id: "ok1",
  },
}, (s) => s);

function renderDrawer(alertObj) {
  const notifyStub = {
    useNotify: () => ({
      messages: new Map(),
      missed: [],
      clearMissed: () => {},
      alerts: [alertObj],
      telegram: { data: null, loading: false, error: null },
      refreshMessages: async () => {},
      refreshTelegram: async () => {},
      refreshAlerts: async () => {},
      toasts: [],
      closeToast: () => {},
      closeAllToasts: () => {},
      drawer: { type: "alert", id: alertObj.id },
      openDrawer: () => {},
    }),
    useOptionalNotify: () => null,
  };
  const sb = createTsSandbox({
    mocks: { ...sharedBase, "./NotifyProvider": notifyStub, "/src/entities/notify/NotifyProvider.tsx": notifyStub },
  });
  const mod = sb.loadTs(path.join(FRONTEND, "src/entities/notify/NotifyDrawer.tsx"));
  return ReactDOMServer.renderToStaticMarkup(React.createElement(mod.NotifyDrawer));
}

console.log(JSON.stringify({
  dockerHtml: renderDrawer(alertDocker),
  unattrHtml: renderDrawer(alertUnattr),
  runOomHtml: renderDrawer(alertRunOom),
}));
"""
    )
    docker_html = got["dockerHtml"]
    assert "OOM kill on worker1.example.test" in docker_html, docker_html
    for token in ("worker", "trainer-box", "abcdef123456", "pytorch:latest", "docker", "backfill", "python train.py"):
        assert token in docker_html, (token, docker_html)

    unattr_html = got["unattrHtml"]
    assert "OOM kill on local host" in unattr_html, unattr_html
    assert "Unattributed host process" in unattr_html, unattr_html
    for token in ("bigproc", "9876", "dmesg", "bigproc --all"):
        assert token in unattr_html, (token, unattr_html)

    run_html = got["runOomHtml"]
    assert "OOM-killed" in run_html, run_html
    assert 'data-tag-color="error"' in run_html, run_html


@needs_node
def test_d12_frontend_resource_controls_and_types():
    """D12: ResourceControls renders OOM checkbox (checked in alert mode, disabled in off mode) and TS models declare OOM fields."""
    got = _run_oom_node(
        _antd_stub_js()
        + r"""
const rcSb = createTsSandbox({ mocks: { antd: antdStub } });
const { ResourceControls } = rcSb.loadTs(path.join(FRONTEND, "src/entities/settings/ResourceControls.tsx"));

const baseSettings = {
  resource_mode: "alert",
  resource_auto_stop: false,
  resource_oom_kill: true,
  resource_warn_mem_pct: 15,
  resource_warn_swap_gib: 8,
  resource_warn_load: 1.5,
  resource_warn_rss_pct: 25,
  resource_warn_cpu_pct: 50,
  resource_critical_mem_pct: 5,
  resource_critical_swap_gib: 32,
  resource_critical_load: 4,
};

const alertHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(ResourceControls, {
    current: baseSettings,
    disabled: false,
    saving: false,
    error: null,
    onChange: () => {},
    save: async () => true,
  })
);
const offHtml = ReactDOMServer.renderToStaticMarkup(
  React.createElement(ResourceControls, {
    current: { ...baseSettings, resource_mode: "off" },
    disabled: false,
    saving: false,
    error: null,
    onChange: () => {},
    save: async () => true,
  })
);

console.log(JSON.stringify({ alertHtml, offHtml }));
"""
    )
    # ResourceControls renders an OOM checkbox checked in alert mode and disabled in off mode
    assert "oom" in got["alertHtml"].lower(), got["alertHtml"]
    assert "checked" in got["alertHtml"].lower(), got["alertHtml"]
    assert "disabled" in got["offHtml"].lower(), got["offHtml"]

    # Static checks on TypeScript interfaces for ResourceSettings, TrackedRun, and ApiUserAlert
    settings_model_src = (FRONTEND / "src/entities/settings/model.ts").read_text(encoding="utf-8")
    assert "resource_oom_kill" in settings_model_src
    sessions_model_src = (FRONTEND / "src/entities/sessions/model.ts").read_text(encoding="utf-8")
    assert "oom_killed" in sessions_model_src and "oom_kill_id" in sessions_model_src
    notify_model_src = (FRONTEND / "src/entities/notify/model.ts").read_text(encoding="utf-8")
    assert "oom_killed" in notify_model_src and "oom_kill_id" in notify_model_src and "oom_id" in notify_model_src


@needs_node
def test_d12_frontend_dev_mock_settings_and_telegram():
    """D12: frontend/dev/mock.ts serves and validates settings.resource_oom_kill and telegram.kinds.oom_kill."""
    got = _run_oom_node(
        r"""
const { Readable } = require("stream");
const mockSb = createTsSandbox({
  mocks: { "node:http": {}, "node:zlib": require("zlib") },
  globals: { Buffer, process, Uint8Array, TextEncoder, TextDecoder },
});
const { mockApi } = mockSb.loadTs(path.join(FRONTEND, "dev/mock.ts"));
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
        resolve({ status: this.statusCode, body: parsed });
      },
    };
    middleware(req, res, () => resolve({ status: 404, body: null }));
  });
}

const getSettings = await callMock("GET", "/api/settings");
const postOomFalse = await callMock("POST", "/api/settings", { resource_oom_kill: false });
const getSettingsAfter = await callMock("GET", "/api/settings");
const postOomBad = await callMock("POST", "/api/settings", { resource_oom_kill: "yes" });
const getTg = await callMock("GET", "/api/telegram");
const postTg = await callMock("POST", "/api/telegram", { kinds: { oom_kill: false } });
const getTgAfter = await callMock("GET", "/api/telegram");

console.log(JSON.stringify({
  getSettings,
  postOomFalse,
  getSettingsAfter,
  postOomBad,
  getTg,
  postTg,
  getTgAfter,
}));
"""
    )
    assert got["getSettings"]["status"] == 200
    assert got["getSettings"]["body"].get("resource_oom_kill") is True
    assert got["postOomFalse"]["status"] == 200
    assert got["postOomFalse"]["body"].get("resource_oom_kill") is False
    assert got["getSettingsAfter"]["body"].get("resource_oom_kill") is False
    assert got["postOomBad"]["status"] == 422
    assert got["getTg"]["status"] == 200
    assert got["getTg"]["body"]["kinds"].get("oom_kill") is True
    assert got["postTg"]["status"] == 200
    assert got["getTgAfter"]["body"]["kinds"].get("oom_kill") is False


# D13 — Documentation and speaking contract updates


def test_d13_docs_and_speaking_contract_document_oom_alerts():
    """D13: docs/behaviour.md, docs/api.md, docs/design.md, and prompts/contract-mcp.md document OOM alerts without breaking contract prefix."""
    beh = (REPO / "docs/behaviour.md").read_text(encoding="utf-8")
    assert "oom" in beh.lower()
    assert "resource alerts" in beh.lower()
    assert "docker" in beh.lower() and "telegram" in beh.lower()

    api = (REPO / "docs/api.md").read_text(encoding="utf-8")
    for token in (
        "oom_kill",
        "oom_kill_notified",
        "resource_oom_kill",
        "oom_killed",
        "oom_kill_id",
        "FLOTILLA_JOURNALCTL",
        "FLOTILLA_DMESG",
        "FLOTILLA_VMSTAT_PATH",
        "FLOTILLA_CGROUP_MEMORY_EVENTS",
        "FLOTILLA_OOM_CACHE_TTL_SECONDS",
    ):
        assert token in api, f"docs/api.md missing {token!r}"

    design = (REPO / "docs/design.md").read_text(encoding="utf-8")
    assert "oom_alerts.py" in design

    contract_text = (REPO / "prompts/contract-mcp.md").read_text(encoding="utf-8")
    for heading in ("## The tools", "## Rules", "## What reaches you", "## Asking your user"):
        assert heading in contract_text, f"contract-mcp.md missing {heading!r}"
    what_reaches = contract_text.split("## What reaches you", 1)[1].split("## Asking your user", 1)[0]
    for existing_bullet in (
        '* A `<flotilla-alert kind="resource">` means stop or shrink the named jobs now, then report back to the user.',
        '* `<flotilla-peer from="..." kind="..." id="...">text</flotilla-peer>`:',
        '* `<flotilla-alert kind="process_stopped">`:',
        '* `<flotilla-alert kind="process_ping">`:',
    ):
        assert existing_bullet in what_reaches, f"existing bullet modified or removed: {existing_bullet!r}"
    assert '<flotilla-alert kind="oom_kill">' in what_reaches


# D14 — Property tests (Hypothesis)


@st.composite
def _oom_sequence(draw):
    """Generate a sequence of kernel OOM lines and Docker OOM records with duplicates, distinct keys, and restarts."""
    n_steps = draw(st.integers(min_value=2, max_value=15))
    boot_pool = ["boot-1", "boot-2"]
    pid_pool = [101, 202, 303]
    comm_pool = ["python3", "java", "Web Content"]
    cid_pool = [_cid("c1"), _cid("c2")]
    fin_pool = ["2027-01-15T08:00:10Z", "2027-01-15T08:01:00Z"]
    steps = []
    ktime_base = 5000.0
    for idx in range(n_steps):
        action = draw(st.sampled_from(["klog", "docker", "restart"]))
        if action == "klog":
            boot = draw(st.sampled_from(boot_pool))
            pid = draw(st.sampled_from(pid_pool))
            comm = draw(st.sampled_from(comm_pool))
            # Pick from a small set of post-baseline ktimes so duplicates occur frequently
            ktime = ktime_base + draw(st.sampled_from([5.0, 10.0, 15.0]))
            steps.append(("klog", boot, pid, comm, ktime))
        elif action == "docker":
            host = draw(st.sampled_from([None, REMOTE]))
            cid = draw(st.sampled_from(cid_pool))
            fin = draw(st.sampled_from(fin_pool))
            steps.append(("docker", host, cid, fin))
        else:
            steps.append(("restart",))
    return steps


@given(steps=_oom_sequence())
def test_d14_property_dedup_and_event_log_replay_invariants(steps):
    """D14: Unique post-baseline dedup_keys produce at most one oom_kill and one user_alert across duplicates and restarts, and every event prefix folds cleanly."""
    with tempfile.TemporaryDirectory(prefix="oom-hyp-dedup-") as td:
        db_path = Path(td) / "oom.sqlite"

        def open_mon():
            evlog = EventLog(db_path)
            if "worker" not in evlog.board["sessions"]:
                evlog.append(_session_new("worker", WORKER_ID))
            srv = SimpleNamespace(log=evlog, push_peer=AsyncMock(return_value=True), telegram=None)
            mon = OomMonitor(srv, started_epoch=START)
            # Baseline both boots on local host so post-baseline ktime > 5000.0 can alert
            _observe(mon, 5000.0, vm=10, cg=0)
            return evlog, mon

        evlog, mon = open_mon()
        now_t = 1_800_000_010.0
        seen_boots = {"boot-1"}
        try:
            for step in steps:
                now_t += 1.0
                if step[0] == "restart":
                    evlog.db.close()
                    evlog, mon = open_mon()
                    seen_boots = {"boot-1"}
                elif step[0] == "klog":
                    _, boot, pid, comm, ktime = step
                    if boot not in seen_boots:
                        # First observation on new boot establishes baseline at uptime=5000.0
                        _observe(mon, 5000.0, vm=10, cg=0, now=now_t, boot=boot)
                        seen_boots.add(boot)
                        now_t += 1.0
                    _record_worker(mon, pid, now=now_t)
                    line = f"[{ktime:.1f}] Out of memory: Killed process {pid} ({comm}) total-vm:2000kB, anon-rss:1000kB, file-rss:0kB, shmem-rss:0kB"
                    _observe(mon, ktime + 1.0, vm=11, cg=0, now=now_t, boot=boot, lines=[line])
                else:
                    _, host, cid, fin = step
                    rec = DockerOomRecord(
                        container_id=cid,
                        container=cid[:12],
                        name="box",
                        image="img:1",
                        command="run",
                        finished_at=fin,
                        finished_epoch=1_800_000_010.0 if fin.endswith("10Z") else 1_800_000_060.0,
                        labels={"flotilla.id": WORKER_ID, "flotilla.session": "worker"},
                        mem_limit_bytes=1 * GIB,
                    )
                    _observe(mon, 5000.0, vm=10, cg=0, now=now_t, host=host, boot="b-dk", source="none", docker=[rec])

            oom_evs = [e for e in evlog.events if e["type"] == "oom_kill"]
            ua_evs = [e for e in evlog.events if e["type"] == "user_alert" and e["kind"] == "oom_kill"]
            dedup_keys = [e["dedup_key"] for e in oom_evs]
            assert len(dedup_keys) == len(set(dedup_keys)), f"duplicate dedup_keys: {dedup_keys}"
            assert len(ua_evs) == len(oom_evs)
            assert {e["data"]["oom_id"] for e in ua_evs} == {e["id"] for e in oom_evs}

            # Every prefix folds cleanly and preserves oom_kill_keys <-> oom_kills bijection
            raw_events = [dict(e) for e in evlog.events]
            for k in range(len(raw_events) + 1):
                board = fold(raw_events[:k])
                assert set(board["oom_kill_keys"].values()) == set(board["oom_kills"].keys())
        finally:
            evlog.db.close()


@given(
    seed_attr_count=st.integers(min_value=10, max_value=60),
    ops=st.lists(
        st.tuples(
            st.sampled_from([None, REMOTE]),
            st.integers(min_value=1, max_value=80),
            st.booleans(),  # attributed?
            st.integers(min_value=0, max_value=500),  # timestamp offset
        ),
        min_size=10,
        max_size=60,
    ),
)
def test_d14_property_attribution_cache_bounds_and_eviction_priority(seed_attr_count: int, ops):
    """D14: Cache never exceeds ATTRIBUTION_CACHE_MAX and never evicts an attributed entry while any unattributed entry remains."""
    with tempfile.TemporaryDirectory(prefix="oom-hyp-cache-") as td:
        with scratch_log(Path(td) / "cache.sqlite") as evlog:
            evlog.append(_session_new("worker", WORKER_ID))
            srv = SimpleNamespace(log=evlog, push_peer=AsyncMock(return_value=True), telegram=None)
            mon = OomMonitor(srv, started_epoch=START)

            # Pre-fill near ATTRIBUTION_CACHE_MAX (4096) with a batch of unattributed + attributed entries
            base_now = START
            unattr_seed_count = ATTRIBUTION_CACHE_MAX - seed_attr_count
            all_keys: dict[tuple[str | None, int], bool] = {}

            seed_procs: dict[int, Proc] = {}
            seed_comms: dict[int, str] = {}
            for i in range(unattr_seed_count):
                pid = 10_000 + i
                seed_procs[pid] = _proc(pid, flotilla_id=None, flotilla_name=None)
                seed_comms[pid] = "u"
                all_keys[(None, pid)] = False
            mon.record_processes(None, seed_procs, seed_comms, now=base_now)

            attr_procs: dict[int, Proc] = {}
            attr_comms: dict[int, str] = {}
            for i in range(seed_attr_count):
                pid = 50_000 + i
                attr_procs[pid] = _proc(pid)
                attr_comms[pid] = "a"
                all_keys[(None, pid)] = True
            mon.record_processes(None, attr_procs, attr_comms, now=base_now - 10.0)

            # Apply arbitrary attributed/unattributed insertions pushing past ATTRIBUTION_CACHE_MAX
            for host, pid_off, is_attr, t_off in ops:
                pid = 70_000 + pid_off
                p = _proc(pid, flotilla_id=WORKER_ID if is_attr else None, flotilla_name="worker" if is_attr else None)
                mon.record_processes(host, {pid: p}, {pid: "p"}, now=base_now + t_off)
                all_keys[(host, pid)] = is_attr

            check_now = base_now + 600.0  # well within default 3600s TTL
            present_attr = 0
            present_unattr = 0
            for (h, pid), is_attr in all_keys.items():
                if mon.lookup(h, pid, now=check_now) is not None:
                    if is_attr:
                        present_attr += 1
                    else:
                        present_unattr += 1

            total_attr = sum(1 for v in all_keys.values() if v)
            assert present_attr + present_unattr <= ATTRIBUTION_CACHE_MAX
            if present_unattr > 0:
                assert present_attr == total_attr, (
                    f"evicted attributed entries while {present_unattr} unattributed entries remained: "
                    f"{present_attr}/{total_attr}"
                )
