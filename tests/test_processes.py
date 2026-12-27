"""specs/processes.md, the Processes tests of the flotilla board: the pure functions (D4, D5, D6, D10, D30, D31), job
attribution (D1-D3), processes that are not jobs (D7), containers (D8, D9), host figures and CPU (D10, D11), and
forgotten jobs (D12-D15).

Serve tests start a real flotilla serve (sampling every 0.5 s) with the fake SDK agent and the fake docker of
processes_fixtures.py; every process they look at is one the test starts. Matching is always by pid.
"""

import os
import time
from pathlib import Path

import pytest
from _telemetry_fixtures import assert_container_cpu, assert_stopped_job, other_home, sampled_proc
from ctl_fixtures import events_of, held_turn, post
from hypothesis import given
from hypothesis import strategies as st
from mcp_fixtures import connect
from processes_fixtures import (  # noqa: F401  (board, docker, jobs, _shared_board_base, shared_board are fixtures)
    BUSY,
    CLK_TCK,
    GIB,
    SAMPLE,
    WITHIN,
    _shared_board_base,
    board,
    describe_error,
    docker,
    item_of,
    jobs,
    plain_env,
    processes_module,
    shared_board,
    start_ticks,
    uptime,
)
from sdk_fixtures import task_message

AID = "aaaa1111"  # the stable id of the test's session a in the pure tests


def proc(m, pid, ppid, argv, *, flotilla_id=AID, cpu=0.0, mem=1000, uid=1000):
    """A Proc of the flotilla.telemetry.processes module, as the sampler would read it."""
    return sampled_proc(
        pid, ppid, argv, flotilla_id, "a" if flotilla_id == AID else None, cpu=cpu, mem=mem, uid=uid, module=m
    )


def d4_table(m) -> dict:
    """The D4 table: a screen with a runner (11) whose children are claude (12) and an MCP server (17); claude runs
    an MCP server (13, 14) and a Bash tool command under a shell (15, 16)."""
    rows = [
        (10, 1, ["SCREEN", "-dmS", "flotilla_a", "bash", "-lc", "cd /w && claude"]),
        (11, 10, ["/x/.venv/bin/python3", "-m", "flotilla", "runner", "--driver", "claude", "id"]),
        (12, 11, ["/home/u/.local/bin/claude", "--output-format", "stream-json"]),
        (13, 12, ["npx", "some-mcp"]),
        (14, 13, ["node", "/x/some-mcp.js"]),
        (15, 12, ["/bin/bash", "-c", "source snap.sh && eval 'python train.py'"]),
        (16, 15, ["python", "train.py"]),
        (17, 11, ["python3", "-m", "flotilla", "mcp-tools", "--role", "worker"]),
    ]
    return {pid: proc(m, pid, ppid, argv) for pid, ppid, argv in rows}


JOB_KEYS = {"pid", "pids", "command", "cpu_pct", "mem_bytes", "age_seconds", "heavy", "session_id", "flotilla_name"}


# ---- D4, D5: machinery and job trees (pure)


def test_d4_machinery_is_the_runner_its_children_the_board_mcp_tools_and_cutover_screen():
    """D4/D6: machinery_pids over the D4 table includes cutover screen parent (10), runner (11), claude (12),
    MCP servers (13, 14) and mcp-tools (17); the shell command under claude (15) and what it runs (16) are not machinery."""
    m = processes_module()
    assert m.machinery_pids(d4_table(m), runner_pid=11) == {10, 11, 12, 13, 14, 17}


def test_d5_the_shell_command_is_one_job_with_its_summed_figures():
    """D5: job_trees over the D4 table, with 15 at cpu 1, 4,000,000 bytes and 16 at cpu 95, 2,000,000,000 bytes,
    gives one job: root 15, pids [15, 16], command "python train.py" (the shell's single child), cpu 96, memory
    2,004,000,000, heavy."""
    m = processes_module()
    procs = d4_table(m)
    procs[15] = procs[15]._replace(cpu_pct=1.0, mem_bytes=4_000_000)
    procs[16] = procs[16]._replace(cpu_pct=95.0, mem_bytes=2_000_000_000)
    trees = m.job_trees(procs, m.machinery_pids(procs, runner_pid=11))
    assert len(trees) == 1, trees
    job = trees[0]
    assert set(job) == JOB_KEYS
    assert job["pid"] == 15
    assert job["pids"] == [15, 16]
    assert job["command"] == "python train.py"
    assert job["cpu_pct"] == 96
    assert job["mem_bytes"] == 2_004_000_000
    assert job["heavy"] is True
    assert job["session_id"] == AID
    assert job["flotilla_name"] == "a"


@pytest.mark.parametrize(
    ("root", "commands", "last_parent", "expected"),
    [
        (
            20,
            [["/bin/bash", "-c", "echo one; echo two"], ["python3", "one.py"], ["python3", "two.py"]],
            20,
            "/bin/bash -c echo one; echo two",
        ),
        (
            30,
            [["/bin/bash", "-c", "sh -c 'python train.py'"], ["sh", "-c", "python train.py"], ["python", "train.py"]],
            31,
            "python train.py",
        ),
    ],
    ids=["two-children", "single-child-chain"],
)
def test_d5_shell_tree_command(root, commands, last_parent, expected):
    """Descend through single-child shells only."""
    m = processes_module()
    pids = [root, root + 1, root + 2]
    procs = {
        pid: proc(m, pid, parent, argv)
        for pid, parent, argv in zip(pids, [1, root, last_parent], commands, strict=True)
    }
    trees = m.job_trees(procs, set())
    assert len(trees) == 1, trees
    assert trees[0]["pid"] == root
    assert trees[0]["pids"] == pids
    assert trees[0]["command"] == expected


SHELL_ARGVS = [["bash", "-c", "x"], ["sh", "-c", "y"], ["/bin/zsh"], ["-bash"], ["dash", "-c", "z"], ["fish"]]
OTHER_ARGVS = [["python3", "-m", "x"], ["sleep", "1"], ["node", "x.js"], ["npx", "mcp"]]
MARKERS = [AID, "bbbb2222", None]


@st.composite
def forests(draw):
    """A forest of up to 30 processes: each with a parent among the earlier ones or init, a random argv (shell or
    not), a random attribution (session a, session b or none), and random CPU and memory."""
    n = draw(st.integers(min_value=1, max_value=30))
    pids = [100 + 7 * i for i in range(n)]
    rows = []
    for i, pid in enumerate(pids):
        ppid = draw(st.sampled_from([1] + pids[:i]))
        argv = draw(st.sampled_from(SHELL_ARGVS + OTHER_ARGVS))
        flotilla_id = draw(st.sampled_from(MARKERS))
        cpu = float(draw(st.integers(min_value=0, max_value=100)))
        mem = draw(st.integers(min_value=0, max_value=2**31))
        rows.append((pid, ppid, argv, flotilla_id, cpu, mem))
    screen = draw(st.sampled_from(pids))
    return rows, screen


# ---- D6: property over random forests (pure)


@given(forests())
def test_d6_each_attributed_process_outside_the_machinery_is_in_exactly_one_job(forest):
    """D6: for any forest, every attributed process outside the machinery is in exactly one job, no machinery pid is
    in a job, and each job's cpu_pct and mem_bytes are the sums over its pids."""
    m = processes_module()
    rows, runner_pid = forest
    procs = {
        pid: sampled_proc(
            pid, ppid, argv, fid, "a" if fid == AID else ("b" if fid else None), cpu=cpu, mem=mem, module=m
        )
        for pid, ppid, argv, fid, cpu, mem in rows
    }

    machinery = m.machinery_pids(procs, runner_pid)
    trees = m.job_trees(procs, machinery)
    count: dict[int, int] = {}
    for job in trees:
        for pid in job["pids"]:
            count[pid] = count.get(pid, 0) + 1
    attributed_outside = {pid for pid, p in procs.items() if p.flotilla_id is not None and pid not in machinery}
    assert set(count) == attributed_outside, (sorted(count), sorted(attributed_outside))
    assert all(c == 1 for c in count.values()), count
    assert not (machinery & set(count))
    for job in trees:
        members = [procs[pid] for pid in job["pids"]]
        assert job["cpu_pct"] == sum(p.cpu_pct for p in members)
        assert job["mem_bytes"] == sum(p.mem_bytes for p in members)


# ---- D10: host figures (pure)


def test_d10_parse_meminfo_takes_free_from_mem_available():
    """D10: parse_meminfo gives total in bytes, used as total minus free, and free from MemAvailable."""
    m = processes_module()
    got = m.parse_meminfo("MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 600 kB\n")
    assert got == {"mem_total": 1024000, "mem_used": 409600, "mem_free": 614400}


def test_d10_parse_cpu_line_counts_busy_as_everything_but_idle_and_iowait():
    """D10: parse_cpu_line gives (busy, total) jiffies of the cpu line; busy is all but idle and iowait, here
    100 + 0 + 100 = 200 of a total of 1000."""
    m = processes_module()
    assert m.parse_cpu_line("cpu 100 0 100 800 0 0 0 0") == (200, 1000)


def test_d10_host_cpu_pct_is_the_busy_share_between_two_readings():
    """D10: host_cpu_pct of the readings "cpu 100 0 100 800 0 0 0 0" and "cpu 150 0 150 900 0 0 0 0" is 50.0."""
    m = processes_module()
    prev = m.parse_cpu_line("cpu 100 0 100 800 0 0 0 0")
    cur = m.parse_cpu_line("cpu 150 0 150 900 0 0 0 0")
    assert m.host_cpu_pct(prev, cur) == 50.0


def meminfo_kb(name: str) -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith(name + ":"):
            return int(line.split()[1])
    raise AssertionError(f"no {name} in /proc/meminfo")


def test_d10_processes_reply_has_host_figures_and_no_cpu_on_the_first_sample(board):
    """D10, with D32 of the remote spec: GET /api/processes has host {cpus, cpu_pct, mem_total, mem_used, mem_free}
    from /proc, with cpus the CPU count and cpu_pct null on the first sample, and the remote list (empty here, no
    record). The sample interval is long here, so the first sample is the only one the test sees."""
    board.start(FLOTILLA_PROCESSES_SECONDS="30")
    body = board.wait_sampled(within=35)
    assert set(body) == {"sampled_ts", "interval_seconds", "host", "items", "forgotten", "docker_error", "remote"}, body
    assert body["remote"] == [], body
    host = body["host"]
    assert host is not None, describe_error(body)
    assert set(host) == {"cpus", "cpu_pct", "mem_total", "mem_used", "mem_free"}, host
    assert host["cpus"] == os.cpu_count()
    assert host["cpu_pct"] is None
    assert host["mem_total"] == meminfo_kb("MemTotal") * 1024
    # The host's free memory moves between the sample and this read, so it is compared within 2% of the total.
    assert abs(host["mem_free"] - meminfo_kb("MemAvailable") * 1024) <= 0.02 * host["mem_total"], host
    assert host["mem_used"] == host["mem_total"] - host["mem_free"]


# ---- D30, D31: formatting (pure)


def test_d30_format_bytes_uses_base_1024_units_with_one_decimal_below_ten():
    """D30: format_bytes gives "0 B", "1023 B", "1.5 KB", "1 MB", "1.2 GB", "12 GB" and, rounded from 10.4 TiB, "10 TB"."""
    m = processes_module()
    assert m.format_bytes(0) == "0 B"
    assert m.format_bytes(1023) == "1023 B"
    assert m.format_bytes(1536) == "1.5 KB"
    assert m.format_bytes(1048576) == "1 MB"
    assert m.format_bytes(1288490188) == "1.2 GB"
    assert m.format_bytes(12884901888) == "12 GB"
    assert m.format_bytes(int(10.4 * 1024**4)) == "10 TB"


def test_d31_short_command_joins_the_argv_and_cuts_past_200_characters():
    """D31: short_command joins the arguments with one space and does not quote them; a result over 200 characters is
    cut to its first 199 and "…"; an empty argv (a zombie) gives "[<comm>]"."""
    m = processes_module()
    assert m.short_command(["redis-server", "--port", "6380"]) == "redis-server --port 6380"
    long = "x" * 300
    assert m.short_command([long]) == "x" * 199 + "…"
    assert m.short_command([], comm="kworker/0:1") == "[kworker/0:1]"


# ---- D1 to D3: attribution of jobs (serve)


def test_d1_a_job_process_is_an_item_of_its_session(shared_board):
    """D1: a job of session a (sleep 600) is, within two samples, an item with kind process, its pid, session "a", the
    stable id of a, owner "flotilla", command "sleep 600", stoppable true and forgotten null while a runs."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert it["kind"] == "process"
    assert it["pid"] == p.pid
    assert it["session"] == "a"
    assert it["session_id"] == sid
    assert it["owner"] == "flotilla"
    assert it["command"] == "sleep 600"
    assert it["stoppable"] is True
    assert it["forgotten"] is None


def item_holding(body: dict, pid: int) -> dict | None:
    """The process item of GET /api/processes whose pids contain pid (D5: a job's item has its root's pid, and the
    other processes of the job are listed in pids), or None."""
    for it in body.get("items", []):
        if it.get("kind") == "process" and pid in (it.get("pids") or []):
            return it
    return None


def test_d2_a_job_process_reparented_when_its_shell_exits_is_still_an_item(shared_board):
    """D2: a job of a runs setsid nohup sh -c 'sleep 601' &, and exits, so sleep 601 is reparented; within two samples
    it is an item with session "a". The item is the job's root (D5), so the sleep's pid is found in its pids."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    outer = jobs.start(["sh", "-c", "setsid nohup sh -c 'sleep 601' >/dev/null 2>&1 &"], sid=sid, name="a")
    outer.wait(10)
    pid = jobs.find(["sleep", "601"])
    end = time.monotonic() + WITHIN
    while True:
        body = board.get()
        it = item_holding(body, pid)
        if it is not None or time.monotonic() >= end:
            break
        time.sleep(0.1)
    assert it is not None, describe_error(body)
    assert it["session"] == "a"
    assert it["session_id"] == sid


@pytest.mark.parametrize(
    ("foreign", "unmarked"),
    [(["sleep", "602"], ["sleep", "603"]), (BUSY, None), (None, BUSY), (None, ["sleep", "604"])],
    ids=["d3-light-pair", "d3-busy-other-home", "d7-busy", "d7-light"],
)
def test_d3_d7_unattributed_processes_are_hidden(shared_board, foreign, unmarked):
    """Check both light and busy jobs after two samples, including simultaneous light jobs."""
    board = shared_board
    board.start()
    hidden = []
    if foreign:
        hidden.append(board.jobs.start(foreign, env=other_home(board.session("a"))))
    if unmarked:
        hidden.append(board.jobs.start(unmarked, env=plain_env()))
    time.sleep(2 * SAMPLE + 0.3)
    body = board.get()
    assert body["sampled_ts"] is not None, describe_error(body)
    for process in hidden:
        assert item_of(body, process.pid) is None, describe_error(body)


def test_d8_containers_are_jobs_matched_by_stable_id_then_by_name_and_unlabelled_ones_by_owner(shared_board):
    """D8, with D53: a labelled container is a job of its session: flotilla.id wins over flotilla.session, a name alone
    matches by name, an id naming no board session is session gone with forgotten off_board. A Nomad container and an
    unlabelled one are containers of no session, so they are items nowhere, although they are heavy here."""
    board, docker = shared_board, shared_board.docker
    board.start()
    sid = board.session("a")
    gib2 = 2 * GIB
    c_ok = docker.container(
        "c-ok", name="redis-a", image="redis:7", labels={"flotilla.session": "a", "flotilla.id": sid}, mem=123456789
    )
    c_renamed = docker.container(
        "c-renamed", name="redis-r", labels={"flotilla.id": sid, "flotilla.session": "old-name"}, mem=1000
    )
    c_name = docker.container("c-name", name="redis-n", labels={"flotilla.session": "a"}, mem=1000)
    c_gone = docker.container(
        "c-gone", name="redis-g", labels={"flotilla.id": "0000dead", "flotilla.session": "gone"}, mem=1000
    )
    c_nomad = docker.container("c-nomad", name="nomad-x", labels={"com.hashicorp.nomad.alloc_id": "7d1e"}, mem=gib2)
    c_plain = docker.container("c-plain", name="plain-x", labels={}, mem=gib2)
    body = None
    for cid in (c_ok, c_renamed, c_name, c_gone):
        it, body = board.wait_container(cid)
        assert it is not None, describe_error(body)
    assert body["docker_error"] is None, describe_error(body)

    it, _ = board.wait_container(c_ok)
    assert it["kind"] == "container"
    assert it["container"] == c_ok[:12]
    assert it["key"] == f"c:{c_ok[:12]}"
    assert it["name"] == "redis-a"
    assert it["image"] == "redis:7"
    assert it["session"] == "a"
    assert it["session_id"] == sid
    assert it["owner"] == "flotilla"
    assert it["stoppable"] is True
    assert it["pid"] is None and it["start"] is None and it["uid"] is None and it["pids"] == []
    assert it["mem_bytes"] == 123456789

    it, _ = board.wait_container(c_renamed)
    assert it["session"] == "a", it
    assert it["session_id"] == sid

    it, _ = board.wait_container(c_name)
    assert it["session"] == "a", it

    it, _ = board.wait_container(c_gone)
    assert it["session"] == "gone"
    assert it["session_id"] == "0000dead"
    assert it["forgotten"] == "off_board"
    assert it["stoppable"] is True

    time.sleep(2 * SAMPLE + 0.3)
    body = board.get()
    assert body["sampled_ts"] is not None, describe_error(body)
    assert all(i.get("container") not in (c_nomad[:12], c_plain[:12]) for i in body["items"]), describe_error(body)


def test_d8_a_container_cpu_is_the_usage_change_over_the_elapsed_time(shared_board):
    """D8: a container's cpu_pct is the change in usage_usec between two samples over the elapsed microseconds, times
    100. A container that uses exactly one core gives about 100 after two samples."""
    shared_board.start()
    assert_container_cpu(shared_board, shared_board.session("a"), "busy")


def test_d9_without_docker_the_reply_says_docker_not_found_and_keeps_the_process_items(board, jobs):
    """D9: with FLOTILLA_DOCKER pointing at nothing, the reply has no container items and docker_error "docker not
    found"; the process items are as before."""
    board.start(FLOTILLA_DOCKER="/nonexistent")
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert body["docker_error"] == "docker not found", describe_error(body)
    assert [i for i in body["items"] if i["kind"] == "container"] == [], describe_error(body)


def test_d9_a_failing_docker_ps_gives_its_first_stderr_line(shared_board):
    """D9: when docker ps exits 1 with stderr "Cannot connect", docker_error is "docker ps failed: Cannot connect",
    and the process items are still there."""
    board, jobs, docker = shared_board, shared_board.jobs, shared_board.docker
    docker.fail(True)
    board.start()
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert body["docker_error"] == "docker ps failed: Cannot connect", describe_error(body)


# ---- D11: CPU and age of a process (serve)


def test_d11_the_first_sample_has_no_cpu_and_the_age_comes_from_the_start_time(board, jobs):
    """D11: an item's cpu_pct is null in the first sample that sees it; start is field 22 of /proc/<pid>/stat as an
    int, key is "<pid>:<start>", and age_seconds comes from the start time and /proc/uptime. The job is started before
    serve, and the sample interval is long, so the first sample is the one that sees it."""
    p = jobs.start(["sleep", "600"], sid="0000dead", name="gone")
    board.start(FLOTILLA_PROCESSES_SECONDS="30")
    it, body = board.wait_item(p.pid, within=35)
    assert it is not None, describe_error(body)
    assert it["cpu_pct"] is None
    assert it["start"] == start_ticks(p.pid)
    assert it["key"] == f"{p.pid}:{it['start']}"
    expected_age = uptime() - it["start"] / CLK_TCK
    assert abs(it["age_seconds"] - expected_age) < 3, (it["age_seconds"], expected_age)


def test_d11_cpu_pct_after_the_first_sample_is_the_tick_change_over_the_elapsed_time(shared_board):
    """D11: after the first sample, a busy job's cpu_pct is the change in utime plus stime over the elapsed ticks,
    times 100: one busy core gives about 100 (checked as at least 50 and at most 110)."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    p = jobs.start(BUSY, sid="0000dead", name="gone")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    if it["cpu_pct"] is None:
        start = it["start"]
        it, body = board.wait_item(p.pid, pred=lambda i: i["start"] == start and i["cpu_pct"] is not None)
        assert it is not None and it["start"] == start and it["cpu_pct"] is not None, describe_error(body)
    assert 50 <= it["cpu_pct"] <= 110, it["cpu_pct"]


# ---- D12, D13, D15: forgotten jobs (serve)


def test_d12_the_job_of_a_stopped_session_is_forgotten_stopped(shared_board):
    """D12: a job of a is not forgotten while a runs; after a is stopped (and not reloading) its item has forgotten
    "stopped" within two samples."""
    board, jobs, mc = shared_board, shared_board.jobs, shared_board.mc
    board.start()
    name = mc.name()
    sid = board.session(name)
    p = jobs.start(["sleep", "600"], sid=sid, name=name)
    assert_stopped_job(board, name, p.pid)


def test_d13_a_job_of_no_session_on_the_board_is_off_board(shared_board):
    """D13: a process with FLOTILLA_ID=0000dead (no such session) and FLOTILLA_NAME=gone is an item with session "gone",
    session_id "0000dead", forgotten "off_board", owner flotilla and stoppable true."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    p = jobs.start(["sleep", "600"], sid="0000dead", name="gone")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert it["session"] == "gone"
    assert it["session_id"] == "0000dead"
    assert it["forgotten"] == "off_board"
    assert it["owner"] == "flotilla"
    assert it["stoppable"] is True


@pytest.mark.parametrize("becomes_busy", [False, True], ids=["idle", "busy-clears-idle"])
def test_d14_idle_job_lifetime(board, jobs, mc, becomes_busy):
    """Check the idle threshold alone and through a transition to a busy session."""
    board.start(FLOTILLA_FORGOTTEN_IDLE_SECONDS="3")
    p = jobs.start(["sleep", "600"], sid=board.session("a"), name="a")
    it, body = board.wait_item(p.pid, pred=lambda i: i["forgotten"] == "idle", within=3 + WITHIN + 2)
    assert it is not None and it["forgotten"] == "idle", describe_error(body)
    if not becomes_busy:
        return
    client = connect(mc, "a")
    held_turn(mc, "a")
    it, body = board.wait_item(p.pid, pred=lambda i: i["forgotten"] is None)
    try:
        assert it is not None and it["forgotten"] is None, describe_error(body)
    finally:
        mc.sdk_op(client.sid, {"op": "release"})


@pytest.mark.parametrize("activity", ["background", "tracked"])
def test_d14_active_work_prevents_idle_flag(board, jobs, mc, activity):
    """Keep the session active beyond the one-second idle limit."""
    board.start(FLOTILLA_FORGOTTEN_IDLE_SECONDS="1")
    p = jobs.start(["sleep", "600"], sid=board.session("a"), name="a")
    client = connect(mc, "a")
    if activity == "background":
        task_message(mc, client.sid, "task_started", "bg1", task_type="local_bash", description="watch the log")
        b = mc.wait_board(lambda b: b["sessions"].get("a", {}).get("background_tasks"), timeout=20)
        assert b["sessions"]["a"].get("background_tasks"), "the background task did not reach the board"
    else:
        log = mc.tmp("backfill.log")
        log.write_text("")
        client.call("track_run", name="backfill", log=str(log), pid=p.pid)
    time.sleep(1.3)
    it, body = board.wait_item(p.pid)
    assert it is not None and it["forgotten"] is None, describe_error(body)


def test_d15_the_board_counts_forgotten_jobs_and_replay_has_none(board, jobs, mc):
    """D15: GET /api/board has forgotten_jobs, the number of items flagged forgotten (0 while a runs, 1 once a is
    stopped with its job); GET /api/processes has the same count; ?at= replay gives null."""
    board.start()
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert mc.board()["forgotten_jobs"] == 0
    assert board.get()["forgotten"] == 0
    status, _ = post(mc, "/api/sessions/a/stop", timeout=60)
    assert status == 200
    it, body = board.wait_item(p.pid, pred=lambda i: i["forgotten"] == "stopped")
    assert it is not None and it["forgotten"] == "stopped", describe_error(body)
    b = mc.wait_board(lambda b: b.get("forgotten_jobs") == 1, timeout=10)
    assert b["forgotten_jobs"] == 1
    assert board.get()["forgotten"] == 1
