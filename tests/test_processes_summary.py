"""specs/processes.md, the summaries of processes (D16-D20), and the agent tools and board reads of jobs (D32, D33 and
D40: processes(), the order of the items, and GET /api/sessions/{n}/doing's jobs).

Serve tests start a real flotilla serve (sampling every 0.5 s) with the fake SDK agent and the fake docker of
processes_fixtures.py. Every process they look at is one the test starts; matching is by pid.
"""

import subprocess
import time

from conftest import descendants
from ctl_fixtures import events_of
from processes_fixtures import (  # noqa: F401  (board, docker, jobs, _shared_board_base, shared_board are fixtures)
    BUSY, GIB, SAMPLE, WITHIN, _shared_board_base, board, cmdline, describe_error, docker, item_of, jobs, plain_env,
    ppid_of, shared_board, start_ticks,
)

GIB_TWO = 2 * GIB
JOB_KEYS = {"key", "pid", "container", "command", "age_seconds", "cpu_pct", "mem_bytes", "forgotten", "summary", "no_summary",
            "host"}  # "host" is the D46 addition of the remote spec: null for a local job


def refused(client, tool: str, args: dict) -> str:
    """The text of a tool call that must come back with isError (the refusal)."""
    res = client.call_raw(tool, args)
    assert "result" in res, res
    assert res["result"].get("isError") is True, f"{tool} was not refused: {res}"
    return "".join(c.get("text", "") for c in res["result"].get("content", []) if c.get("type") == "text")


def wait_descendants(pid: int, count: int, within: float = 3.0) -> list[int]:
    """Wait until pid has at least count descendants (its shell has forked them); return them."""
    end = time.monotonic() + within
    while True:
        found = descendants(pid)
        if len(found) >= count or time.monotonic() >= end:
            return found
        time.sleep(0.05)


def pairs_of(items: list[dict]) -> list[tuple]:
    """(cpu, memory) of each item with null cpu as 0: the order of D33 is this, sorted descending."""
    return [((i["cpu_pct"] or 0), i["mem_bytes"]) for i in items]


# ---- D16: describe_process

def test_d16_describe_process_replies_logs_the_summary_and_shows_it_on_the_item(shared_board):
    """D16: describe_process(pid, summary) of a's job replies {"pid", "summary"}, logs process_summary with the stable
    id, pid, start and summary, and within two samples the item has the summary and no_summary false."""
    board, jobs, mc = shared_board, shared_board.jobs, shared_board.mc
    board.start()
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    text = "redis for the ingest tests"
    before = len(events_of(mc, "process_summary"))
    reply = client.call("describe_process", pid=p.pid, summary=text)
    assert reply == {"pid": p.pid, "summary": text}, reply
    logged = events_of(mc, "process_summary")[before:]
    assert len(logged) == 1, logged
    assert logged[0]["session"] == sid
    assert logged[0]["pid"] == p.pid
    assert logged[0]["start"] == start_ticks(p.pid)
    assert logged[0]["summary"] == text
    it, body = board.wait_item(p.pid, pred=lambda i: i["summary"] == text)
    assert it is not None and it["summary"] == text, describe_error(body)
    assert it["no_summary"] is False


def test_d16_a_second_describe_replaces_the_summary_and_survives_a_serve_restart(board, jobs):
    """D16: calling describe_process again replaces the summary, and after a serve restart the item still shows the
    newer one (the events are replayed)."""
    board.start()
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    client.call("describe_process", pid=p.pid, summary="redis for the ingest tests")
    board.wait_item(p.pid, pred=lambda i: i["summary"] == "redis for the ingest tests")
    client.call("describe_process", pid=p.pid, summary="redis, port 6380")
    it, body = board.wait_item(p.pid, pred=lambda i: i["summary"] == "redis, port 6380")
    assert it is not None and it["summary"] == "redis, port 6380", describe_error(body)
    board.restart()
    it, body = board.wait_item(p.pid, pred=lambda i: i["summary"] == "redis, port 6380")
    assert it is not None and it["summary"] == "redis, port 6380", describe_error(body)


def test_d16_when_the_process_ends_no_item_shows_its_summary(shared_board):
    """D16: once the described process ends, no item shows its summary."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    text = "redis, port 6380"
    client.call("describe_process", pid=p.pid, summary=text)
    it, body = board.wait_item(p.pid, pred=lambda i: i["summary"] == text)
    assert it is not None and it["summary"] == text, describe_error(body)
    p.kill()
    p.wait(5)
    body = board.wait_gone(p.pid)
    assert item_of(body, p.pid) is None, describe_error(body)
    assert all(i.get("summary") != text for i in body["items"]), describe_error(body)


# ---- D17: a summary deeper in the job

def test_d17_a_summary_of_a_deeper_process_shows_on_the_job_and_the_newest_of_equals_wins(shared_board):
    """D17: a summary given for a process of a job shows on the job; among processes at the same depth the newest
    wins, and the job's root's own summary beats them all."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    client = board.client("a")
    root = jobs.start(["sh", "-c", "sleep 600 & sleep 601 & wait"], sid=sid, name="a")
    kids = wait_descendants(root.pid, 2)
    assert len(kids) == 2, kids
    board.wait_item(root.pid)

    client.call("describe_process", pid=kids[0], summary="first")
    it, body = board.wait_item(root.pid, pred=lambda i: i["summary"] == "first")
    assert it is not None and it["summary"] == "first", describe_error(body)

    client.call("describe_process", pid=kids[1], summary="second")
    it, body = board.wait_item(root.pid, pred=lambda i: i["summary"] == "second")
    assert it is not None and it["summary"] == "second", describe_error(body)

    client.call("describe_process", pid=root.pid, summary="root")
    it, body = board.wait_item(root.pid, pred=lambda i: i["summary"] == "root")
    assert it is not None and it["summary"] == "root", describe_error(body)


def test_d17_a_nearer_summary_beats_a_deeper_one_given_before_it(shared_board):
    """D17: when several processes of one job have summaries, the one nearest the root wins, even if the deeper one
    was given first."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    client = board.client("a")
    root = jobs.start(["sh", "-c", "sh -c 'sleep 600 & wait' & sleep 601 & wait"], sid=sid, name="a")
    found = wait_descendants(root.pid, 3)
    inner = [k for k in found if ppid_of(k) == root.pid and cmdline(k)[0] == "sh"]
    assert len(inner) == 1, (inner, found)
    grand = [k for k in found if ppid_of(k) == inner[0]]
    assert len(grand) == 1, (grand, found)
    board.wait_item(root.pid)

    client.call("describe_process", pid=grand[0], summary="deep")
    it, body = board.wait_item(root.pid, pred=lambda i: i["summary"] == "deep")
    assert it is not None and it["summary"] == "deep", describe_error(body)

    client.call("describe_process", pid=inner[0], summary="mid")
    it, body = board.wait_item(root.pid, pred=lambda i: i["summary"] == "mid")
    assert it is not None and it["summary"] == "mid", describe_error(body)


# ---- D18: refusals of describe_process

def test_d18_a_pid_of_another_sessions_job_is_refused(shared_board):
    """D18: describe_process of a pid that is a job of another session says "pid <n> is not one of your jobs"."""
    board, jobs, mc = shared_board, shared_board.jobs, shared_board.mc
    board.start()
    board.session("a")
    b_name = mc.name()
    sid_b = board.session(b_name)
    pb = jobs.start(["sleep", "600"], sid=sid_b, name=b_name)
    client = board.client("a")
    text = refused(client, "describe_process", {"pid": pb.pid, "summary": "not mine"})
    assert text == f"pid {pb.pid} is not one of your jobs"


def test_d18_a_pid_of_the_session_machinery_is_refused(shared_board):
    """D18: describe_process of a pid of a's machinery (its fake agent is a runner child) says "pid <n> is not one of
    your jobs"."""
    board = shared_board
    board.start()
    board.session("a")
    fake_pid = board.fakes["a"]["pid"]
    client = board.client("a")
    text = refused(client, "describe_process", {"pid": fake_pid, "summary": "the agent itself"})
    assert text == f"pid {fake_pid} is not one of your jobs"


def test_d18_a_pid_that_does_not_exist_is_refused(shared_board):
    """D18: describe_process of a pid that does not exist says "no process <n>"."""
    board = shared_board
    board.start()
    board.session("a")
    gone = subprocess.Popen(["true"])
    gone.wait(5)
    client = board.client("a")
    text = refused(client, "describe_process", {"pid": gone.pid, "summary": "gone"})
    assert text == f"no process {gone.pid}"


def test_d18_an_empty_or_blank_summary_is_refused(shared_board):
    """D18: an empty or whitespace-only summary is refused with "summary is empty"."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    client = board.client("a")
    for summary in ("", "   "):
        text = refused(client, "describe_process", {"pid": p.pid, "summary": summary})
        assert text == "summary is empty", (summary, text)


def test_d18_a_summary_over_500_characters_is_refused_and_500_is_kept(shared_board):
    """D18: a summary over 500 characters is refused with "summary is longer than 500 characters"; one of exactly 500
    is accepted."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    client = board.client("a")
    text = refused(client, "describe_process", {"pid": p.pid, "summary": "x" * 501})
    assert text == "summary is longer than 500 characters"
    reply = client.call("describe_process", pid=p.pid, summary="x" * 500)
    assert reply == {"pid": p.pid, "summary": "x" * 500}


def test_d18_a_job_started_a_moment_ago_can_be_described_before_the_next_sample(board, jobs):
    """D18: the check reads /proc at call time, so a job started just now is described even though the sampler (set to
    30 s here) has not seen it."""
    board.start(FLOTILLA_PROCESSES_SECONDS="30")
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    reply = client.call("describe_process", pid=p.pid, summary="fresh")
    assert reply == {"pid": p.pid, "summary": "fresh"}, reply


# ---- D19: a tracked run counts as described

def test_d19_a_tracked_run_is_the_summary_until_an_explicit_describe_wins(shared_board):
    """D19: with an active tracked run of a whose pid is in the job's tree, the item has the run's name as summary,
    the run ({id, name, state, progress}, as GET /api/runs gives it) and no_summary false; an explicit describe_process
    summary then wins over the run name."""
    board, jobs, mc = shared_board, shared_board.jobs, shared_board.mc
    board.start()
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    log = mc.tmp("backfill.log")
    log.write_text("")
    rid = client.call("track_run", name="backfill", log=str(log), pid=p.pid)["id"]
    try:
        it, body = board.wait_item(p.pid, pred=lambda i: i["summary"] == "backfill")
        assert it is not None and it["summary"] == "backfill", describe_error(body)
        assert it["no_summary"] is False
        run = next(r for r in mc.get_json("/api/runs") if r["id"] == rid)
        assert set(it["run"]) == {"id", "name", "state", "progress"}, it["run"]
        assert it["run"] == {"id": rid, "name": run["name"], "state": run["state"], "progress": run["progress"]}

        client.call("describe_process", pid=p.pid, summary="redis")
        it, body = board.wait_item(p.pid, pred=lambda i: i["summary"] == "redis")
        assert it is not None and it["summary"] == "redis", describe_error(body)
    finally:
        client.call("untrack_run", id=rid)


# ---- D20: no summary

def test_d20_a_young_light_job_without_a_summary_is_not_no_summary(shared_board):
    """D20: a job with no summary and no active run is no_summary false while it is young (under the default
    FLOTILLA_NO_SUMMARY_SECONDS of 600) and light."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert it["summary"] is None
    assert it["no_summary"] is False


def test_d20_an_old_job_without_a_summary_is_no_summary(board, jobs):
    """D20: once a job's age reaches FLOTILLA_NO_SUMMARY_SECONDS (2 s here) with no summary and no run, no_summary is
    true."""
    board.start(FLOTILLA_NO_SUMMARY_SECONDS="2")
    sid = board.session("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid, pred=lambda i: i["no_summary"] is True, within=2 + WITHIN + 1)
    assert it is not None and it["no_summary"] is True, describe_error(body)


def test_d20_a_heavy_job_without_a_summary_is_no_summary_until_described(shared_board):
    """D20: a heavy job with no summary is no_summary true even when young; describing it makes no_summary false."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(BUSY, sid=sid, name="a")
    it, body = board.wait_item(p.pid, pred=lambda i: i["no_summary"] is True)
    assert it is not None and it["no_summary"] is True, describe_error(body)
    client.call("describe_process", pid=p.pid, summary="busy loop")
    it, body = board.wait_item(p.pid, pred=lambda i: i["no_summary"] is False)
    assert it is not None and it["no_summary"] is False and it["summary"] == "busy loop", describe_error(body)


def test_d20_a_process_that_is_not_a_job_is_no_item_so_has_no_no_summary_value(shared_board):
    """D20, with D53: a process that is not a job (a busy same-uid process without FLOTILLA_ID) is no item at all, so
    no item carries a no_summary value for it."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    busy = jobs.start(BUSY, env=plain_env())
    time.sleep(2 * SAMPLE + 0.3)
    body = board.get()
    assert body["sampled_ts"] is not None, describe_error(body)
    assert item_of(body, busy.pid) is None, describe_error(body)


def test_d20_a_labelled_container_counts_as_a_job_with_no_summary_by_its_heaviness(shared_board):
    """D20: a labelled container has summary null; it is no_summary true when heavy (2 GiB here) and false when light
    and young."""
    board, docker = shared_board, shared_board.docker
    board.start()
    sid = board.session("a")
    heavy = docker.container("c-heavy", name="heavy", labels={"flotilla.id": sid, "flotilla.session": "a"},
                             mem=GIB_TWO)
    light = docker.container("c-light", name="light", labels={"flotilla.id": sid, "flotilla.session": "a"},
                             mem=10_000_000)
    it, body = board.wait_container(heavy, pred=lambda i: i["no_summary"] is True)
    assert it is not None and it["summary"] is None and it["no_summary"] is True, describe_error(body)
    it, body = board.wait_container(light)
    assert it is not None and it["summary"] is None and it["no_summary"] is False, describe_error(body)


# ---- D32: the processes() tool

def test_d32_processes_has_exactly_its_keys_and_a_own_jobs_with_their_host(shared_board):
    """D32, with D46 and D53 of the remote spec: processes() returns exactly sampled_ts, host, jobs and remote (no top);
    jobs holds a's own items with the listed keys, each with a host (null for a local job)."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    client = board.client("a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    res = client.call("processes")
    assert set(res) == {"sampled_ts", "host", "jobs", "remote"}, res
    assert set(res["host"]) == {"cpus", "cpu_pct", "mem_total", "mem_used", "mem_free"}, res["host"]
    mine = [j for j in res["jobs"] if j["pid"] == p.pid]
    assert len(mine) == 1, res["jobs"]
    assert set(mine[0]) == JOB_KEYS, mine[0]
    assert mine[0]["key"] == it["key"]
    assert mine[0]["command"] == "sleep 600"
    assert mine[0]["host"] is None, mine[0]
    assert all(set(j) == JOB_KEYS for j in res["jobs"]), res["jobs"]
    assert {j["pid"] for j in res["jobs"]} == {i["pid"] for i in board.get()["items"]
                                                if i["session"] == "a" and i["kind"] == "process"}


# ---- D33: order

def test_d33_items_and_jobs_are_sorted_by_cpu_then_memory_descending(shared_board):
    """D33, with D53 (processes() has no top): items and jobs are sorted by cpu_pct descending (null as 0), then
    mem_bytes descending; a busy job comes before the sleeping jobs of a."""
    board, jobs = shared_board, shared_board.jobs
    board.start()
    sid = board.session("a")
    client = board.client("a")
    busy = jobs.start(BUSY, sid=sid, name="a")
    s1 = jobs.start(["sleep", "600"], sid=sid, name="a")
    s2 = jobs.start(["sleep", "601"], sid=sid, name="a")
    first, body = board.wait_item(busy.pid)
    assert first is not None, describe_error(body)
    for sleeper in (s1, s2):
        item, body = board.wait_item(sleeper.pid)
        assert item is not None, describe_error(body)
    it, body = board.wait_item(busy.pid, pred=lambda i: i["start"] == first["start"] and (i["cpu_pct"] or 0) >= 50)
    assert it is not None and it["start"] == first["start"] and (it["cpu_pct"] or 0) >= 50, describe_error(body)
    items = body["items"]
    assert pairs_of(items) == sorted(pairs_of(items), reverse=True), describe_error(body)
    pids = [i["pid"] for i in items]
    assert pids.index(busy.pid) < pids.index(s1.pid)
    assert pids.index(busy.pid) < pids.index(s2.pid)

    res = client.call("processes")
    assert pairs_of(res["jobs"]) == sorted(pairs_of(res["jobs"]), reverse=True), res["jobs"]
    assert "top" not in res, res.keys()


# ---- D40: the Doing panel's jobs

def test_d40_doing_lists_the_session_jobs_sorted_and_is_empty_without_jobs(shared_board):
    """D40: GET /api/sessions/a/doing has jobs: a's items with the same keys as GET /api/processes, sorted as D33; a
    session with no jobs has []."""
    board, jobs, mc = shared_board, shared_board.jobs, shared_board.mc
    board.start()
    sid = board.session("a")
    b_name = mc.name()
    board.session(b_name)
    busy = jobs.start(BUSY, sid=sid, name="a")
    p = jobs.start(["sleep", "600"], sid=sid, name="a")
    it, body = board.wait_item(p.pid)
    assert it is not None, describe_error(body)
    board.wait_item(busy.pid, pred=lambda i: (i["cpu_pct"] or 0) >= 50)
    doing = mc.get_json("/api/sessions/a/doing")
    assert "jobs" in doing, sorted(doing)
    job = next((j for j in doing["jobs"] if j["pid"] == p.pid), None)
    assert job is not None, doing["jobs"]
    item = item_of(board.get(), p.pid)
    assert item is not None, describe_error(board.get())
    assert set(job) == set(item), job
    assert all(j["session"] == "a" for j in doing["jobs"]), doing["jobs"]
    assert pairs_of(doing["jobs"]) == sorted(pairs_of(doing["jobs"]), reverse=True), doing["jobs"]
    assert mc.get_json(f"/api/sessions/{b_name}/doing")["jobs"] == []
