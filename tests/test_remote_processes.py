"""specs/remote-processes.md, the serve side of remote jobs: polling remote hosts (D18 to D33), the scan (D22, D23),
remote stop (D34 to D38), its notice (D38) and bulk stop (D44).

Serve runs with a fake ssh (remote_fixtures.FakeSsh) that runs the scan and stop scripts on this machine. Every process
is one the test starts; items are matched by key or by host and pid, never by counts.
"""

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest
from _telemetry_fixtures import assert_container_cpu, assert_stopped_job, other_home, record_host
from conftest import REPO, descendants, wait_for
from ctl_fixtures import events_of, post
from processes_fixtures import (  # noqa: F401  (board, docker, jobs, _shared_board_base, shared_board are fixtures)
    BUSY,
    CLK_TCK,
    GIB,
    SAMPLE,
    FakeDocker,
    OneCore,
    _shared_board_base,
    board,
    describe_error,
    docker,
    jobs,
    plain_env,
    shared_board,
    start_ticks,
    uptime,
)
from remote_fixtures import (  # noqa: F401  (rb, shared_rb and ssh are fixtures)
    RAVEN,
    RAVEN2,
    REMOTE_ENTRY_KEYS,
    REMOTE_WITHIN,
    _shared_rb_base,
    alerts_of,
    attached_client,
    container_stop_notice,
    dead_pid,
    job_env,
    local_container,
    local_item,
    local_stop_notice,
    log_count,
    proc_alive,
    remote_container,
    remote_entry,
    remote_item,
    remote_module,
    remote_stop_notice,
    rb,
    scan_args,
    shared_rb,
    ssh,
    wait_alerts,
    write_record,
)

SID_DEAD = "0000dead"
SIDS = "aaaa1111"  # a stable id for the pure scan tests, which have no serve


# ---- D18: serve runs the scan over ssh for a record


def wait_calls(rb, host, want, within=REMOTE_WITHIN):
    """The recorded calls to host whose argv is want, within `within` s."""
    end = time.monotonic() + within
    while True:
        found = [c for c in rb.ssh.calls(host) if c["args"] == want]
        if found or time.monotonic() >= end:
            return found
        time.sleep(0.02)


def test_d18_a_record_makes_serve_run_the_scan_over_ssh_with_the_recorded_options(shared_rb):
    """D18: a record for raven1 with user root, port 255, identity /k/art and IdentitiesOnly yes makes serve run
    `ssh -o BatchMode=yes -o ConnectTimeout=5 -p 255 -l root -i /k/art -o IdentitiesOnly=yes worker1.remote.example.com sh -s --
    scan` within two polls, with the scan script on stdin, FLOTILLA_SSH_SHIM=1 and no FLOTILLA_ID or FLOTILLA_NAME."""
    rb = shared_rb
    record_host(rb)
    found = wait_calls(rb, RAVEN, scan_args())
    assert found, f"no ssh call with the recorded options; calls: {rb.ssh.calls()}"
    c = found[0]
    assert c["stdin"].strip(), "the scan script is not on stdin"
    assert c["env"] == {"FLOTILLA_SSH_SHIM": "1", "FLOTILLA_ID": None, "FLOTILLA_NAME": None}, c["env"]


def test_d18_empty_fields_give_no_option(shared_rb):
    """D18: a record with an empty user, port, identity and IdentitiesOnly gives no -l, -p, -i or -o IdentitiesOnly:
    the argv is `-o BatchMode=yes -o ConnectTimeout=5 worker1.remote.example.com sh -s -- scan`."""
    rb = shared_rb
    rb.start()
    sid = rb.session("a")
    rb.record(user="", port=None, identities=(), identities_only="", session=sid)
    want = scan_args(user="", port="", identity="", identities_only="")
    found = wait_calls(rb, RAVEN, want)
    assert found, f"no ssh call with {want}; calls: {[c['args'] for c in rb.ssh.calls(RAVEN)]}"


def test_d18_the_newest_record_of_a_host_gives_the_options(shared_rb):
    """D18: with two records for raven1 (port 22 with /k/old at ts - 600, port 255 with /k/art at ts - 10), serve
    runs ssh with the newest record's options, and never with the older one's."""
    rb = shared_rb
    rb.start()
    sid = rb.session("a")
    now = time.time()
    rb.record(port=22, identities=("/k/old",), ts=now - 600, session=sid)
    rb.record(port=255, identities=("/k/art",), ts=now - 10, session=sid)
    found = wait_calls(rb, RAVEN, scan_args())
    assert found, f"no ssh call with the newest options; calls: {[c['args'] for c in rb.ssh.calls(RAVEN)]}"
    assert not [c for c in rb.ssh.calls(RAVEN) if "/k/old" in c["args"]], "the older record gave the options"


# ---- D19: a remote job is an item of its host, the local item stays


def test_d19_a_remote_job_is_an_item_of_its_host_and_the_local_one_stays(shared_rb):
    """D19: a remote job of a on raven1 (sleep 700) is, within two polls, an item with host worker1.remote.example.com, key
    "worker1.remote.example.com/<pid>:<start>", kind process, its pid, session a, session_id a's id, owner flotilla, command
    "sleep 700", stoppable and pingable true and forgotten null. The local item of the same pid is still there with
    host null and its old key, and every item has a host field."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    sid = record_host(rb)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    # The local and remote samplers run independently; wait for both in the same
    # observation window before comparing their entries.
    body = rb.wait(lambda b: remote_item(b, p.pid) is not None and local_item(b, p.pid) is not None)
    it = remote_item(body, p.pid)
    assert it is not None, describe_error(body)
    start = start_ticks(p.pid)
    assert it["key"] == f"{RAVEN}/{p.pid}:{start}", it
    assert (it["kind"], it["pid"], it["session"], it["session_id"], it["owner"]) == (
        "process",
        p.pid,
        "a",
        sid,
        "flotilla",
    ), it
    assert it["command"] == "sleep 700", it
    assert it["stoppable"] is True and it["pingable"] is True and it["forgotten"] is None, it
    local = local_item(body, p.pid)
    assert local is not None and local["key"] == f"{p.pid}:{start}", describe_error(body)
    assert all("host" in i for i in body["items"]), describe_error(body)


# ---- D20: which remote processes are items


@pytest.mark.parametrize(("duration", "wrong_home"), [("730", True), ("732", False)], ids=["other-home", "no-home"])
def test_d20_only_jobs_of_our_home_are_visible(shared_rb, duration, wrong_home):
    """Check remote isolation after a successful poll and two more samples."""
    rb = shared_rb
    sid = record_host(rb)
    env = (
        other_home(sid)
        if wrong_home
        else {"PATH": os.environ["PATH"], "HOME": str(rb.mc.user_home), "FLOTILLA_ID": sid}
    )
    p = rb.jobs.start(["sleep", duration], env=env)
    entry, _ = rb.wait_entry(pred=lambda e: e["sampled_ts"] is not None)
    assert entry is not None, "raven1 was never polled"
    time.sleep(2 * SAMPLE + 0.3)
    body = rb.get()
    assert remote_item(body, p.pid) is None, describe_error(body)


def test_d20_a_remote_process_of_no_session_is_forgotten_off_board(shared_rb):
    """D20: a remote process with FLOTILLA_ID=0000dead and FLOTILLA_HOME=<test home> is a remote item with forgotten
    "off_board"."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    record_host(rb)
    p = jobs.start(["sleep", "731"], env=job_env(mc.home, SID_DEAD, None))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    assert it["session_id"] == SID_DEAD and it["forgotten"] == "off_board" and it["owner"] == "flotilla", it


# ---- D21: CPU and age of a remote job


def test_d21_the_first_remote_sample_has_no_cpu_and_the_age_comes_from_the_remote_uptime(rb, jobs, mc):
    """D21: on the first poll that sees a remote item its cpu_pct is null, and its age_seconds is the remote uptime
    less the start time (the same host, so the local uptime). The job and the record exist before serve starts, and
    the remote interval is long, so the first poll is the one that sees it."""
    rb.record(session=SID_DEAD)
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, SID_DEAD, "gone"))
    rb.start(FLOTILLA_REMOTE_PROCESSES_SECONDS="30")
    it, body = rb.wait_item(p.pid, within=35)
    assert it is not None, describe_error(body)
    assert it["cpu_pct"] is None, it
    expected_age = uptime() - start_ticks(p.pid) / CLK_TCK
    assert abs(it["age_seconds"] - expected_age) < 3, (it["age_seconds"], expected_age)


def test_d21_after_the_first_poll_cpu_is_the_tick_change_over_the_elapsed_time(shared_rb):
    """D21: after the first poll that sees it, a busy remote job's cpu_pct is the change in utime plus stime over the
    elapsed ticks, times 100: one busy core gives about 100. Checked as at least 20 and at most 110: a job on a loaded
    machine (parallel tests) gets less than a full core, and an idle job gives about 0, so 20 still tells busy from idle."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    rb.record(session=SID_DEAD)
    p = jobs.start(BUSY, env=job_env(mc.home, SID_DEAD, "gone"))
    it, body = rb.wait_item(p.pid, pred=lambda i: i["cpu_pct"] is not None)
    assert it is not None and it["cpu_pct"] is not None, describe_error(body)
    assert 20 <= it["cpu_pct"] <= 110, it["cpu_pct"]


# ---- D22, D23: the scan, run here (the parse is pure over the scan's text)


@pytest.fixture
def scan_jobs(tmp_path):
    from processes_fixtures import Jobs

    j = Jobs(tmp_path)
    yield j
    j.kill_all()


def run_scan(path_env, cgroup_root) -> str:
    """The text of the scan script (flotilla.telemetry.remote_processes.SCAN_SCRIPT) run locally as the fake ssh runs it."""
    m = remote_module()
    env = {**plain_env(), "PATH": path_env, "FLOTILLA_CGROUP_ROOT": str(cgroup_root)}
    r = subprocess.run(
        ["sh", "-s", "--", "scan"], input=m.SCAN_SCRIPT, capture_output=True, text=True, env=env, timeout=60
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


def farm_without_docker(base) -> str:
    """A folder of symlinks to every system tool except docker, to use as PATH (as the docker shim tests do)."""
    d = Path(base) / "farm"
    d.mkdir()
    seen: set[Path] = set()
    for src in ("/usr/bin", "/bin"):
        resolved = Path(src).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        for name in os.listdir(src):
            target = d / name
            if name != "docker" and not os.path.lexists(target):
                target.symlink_to(Path(src) / name)
    return str(d)


def field(p, name):
    return p[name] if isinstance(p, dict) else getattr(p, name)


def test_d22_parse_scan_of_a_real_scan_gives_the_attributed_processes_with_their_fields(scan_jobs, tmp_path):
    """D22: parse_scan over the scan's text gives boot, ticks, cpus, uptime, cpu_line, loadavg, meminfo, procs,
    containers and docker_error. Two attributed processes (a shell and its child sleep) are in procs with argv, ppid, start, uid,
    flotilla_id and flotilla_name; a labelled container is in containers; a line that does not parse is skipped."""
    m = remote_module()
    docker = FakeDocker(tmp_path)
    cid = docker.container("scan-c", name="redis-scan", labels={"flotilla.id": SIDS, "flotilla.session": "a"}, mem=4096)
    parent = scan_jobs.start(["sh", "-c", "sleep 701 & wait"], sid=SIDS, name="a")
    kids = wait_for(lambda: descendants(parent.pid), timeout=5, interval=0.05)
    assert kids, "the shell has no sleep child"
    child = kids[0]
    text = run_scan(f"{docker.dir}:{os.environ['PATH']}", docker.cgroup)
    res = m.parse_scan(text)
    assert set(res) == {
        "boot",
        "ticks",
        "cpus",
        "uptime",
        "cpu_line",
        "loadavg",
        "meminfo",
        "procs",
        "containers",
        "docker_error",
    }, sorted(res)
    procs = res["procs"]
    assert child in procs and parent.pid in procs, sorted(procs)
    c = procs[child]
    assert field(c, "ppid") == parent.pid, c
    assert list(field(c, "argv")) == ["sleep", "701"], c
    assert field(c, "start") == start_ticks(child), c
    assert field(c, "uid") == os.getuid(), c
    assert field(c, "flotilla_id") == SIDS and field(c, "flotilla_name") == "a", c
    p = procs[parent.pid]
    assert list(field(p, "argv")) == ["sh", "-c", "sleep 701 & wait"], p
    assert any(SIDS in str(x) and cid[:12] in str(x) for x in res["containers"]), res["containers"]
    junk = m.parse_scan(text + "\x00 a line with no fields that parses to nothing\n")
    assert set(junk["procs"]) == set(procs), "a line that does not parse changed the processes"


def test_d23_the_scan_lists_a_flotilla_process_and_not_a_plain_one(scan_jobs, tmp_path):
    """D23: the scan run locally lists a test process with FLOTILLA_ID in its environment and does not list a test
    process without it."""
    m = remote_module()
    flagged = scan_jobs.start(["sleep", "702"], sid=SIDS, name="a")
    plain = scan_jobs.start(["sleep", "703"], env=plain_env())
    res = m.parse_scan(run_scan(os.environ["PATH"], tmp_path / "cgroup"))
    assert flagged.pid in res["procs"], sorted(res["procs"])
    assert plain.pid not in res["procs"], sorted(res["procs"])


def test_d23_without_docker_on_the_path_the_scan_prints_docker_not_found(tmp_path):
    """D23: without docker on its PATH the scan prints `docker_error docker not found`, and parse_scan gives that
    docker_error."""
    m = remote_module()
    farm = farm_without_docker(tmp_path)
    assert shutil.which("docker", path=farm) is None
    text = run_scan(farm, tmp_path / "cgroup")
    assert "docker_error docker not found" in text, text[-400:]
    assert "docker not found" in (m.parse_scan(text)["docker_error"] or ""), text[-400:]


# ---- D24, D25, D26: remote containers and attached clients


def test_d24_a_labelled_container_is_a_remote_container_item_with_its_memory(shared_rb):
    """D24: a container labelled flotilla.id=<a's id> is, within two polls, a remote container item: kind container,
    host worker1.remote.example.com, key "worker1.remote.example.com/c:<id12>", session a, stoppable true, and mem_bytes from the cgroup."""
    rb, docker = shared_rb, shared_rb.docker
    sid = record_host(rb)
    cid = docker.container(
        "c-remote", name="redis-r", labels={"flotilla.session": "a", "flotilla.id": sid}, mem=123456789
    )
    it, body = rb.wait_container(cid)
    assert it is not None, describe_error(body)
    assert it["key"] == f"{RAVEN}/c:{cid[:12]}", it
    assert (it["kind"], it["host"], it["session"]) == ("container", RAVEN, "a"), it
    assert it["stoppable"] is True, it
    assert it["mem_bytes"] == 123456789, it


def test_d24_an_unlabelled_container_gives_no_remote_item_however_heavy(shared_rb):
    """D24: an unlabelled container that uses a core and 2 GiB gives no remote item; a labelled one in the same serve
    does (the control that the scan ran)."""
    rb, docker = shared_rb, shared_rb.docker
    sid = record_host(rb)
    good = docker.container("c-good", name="redis-g", labels={"flotilla.session": "a", "flotilla.id": sid}, mem=1000)
    plain = docker.container("c-plain", name="plain-x", labels={}, mem=2 * GIB)
    load = OneCore(docker, plain)
    try:
        it, body = rb.wait_container(good)
        assert it is not None, describe_error(body)
        time.sleep(2 * SAMPLE + 0.3)
        body = rb.get()
        assert remote_container(body, plain) is None, describe_error(body)
    finally:
        load.stop()


def test_d24_a_remote_containers_cpu_is_the_usage_change_over_the_elapsed_time(shared_rb):
    """D24: a labelled remote container that uses one core gets cpu_pct about 100 after two polls, read from the
    remote cgroup files."""
    assert_container_cpu(shared_rb, record_host(shared_rb), "busy-r")


@pytest.mark.parametrize(("name", "options"), [("speed1", ["--name", "speed1"]), ("speed2", ["--name=speed2"])])
def test_d25_attached_client_names_attribute_containers(shared_rb, name, options):
    """Recognize separate and equals-form names of attached Docker clients."""
    rb = shared_rb
    sid = record_host(rb)
    attached_client(rb.jobs, rb.mc.home, sid, ["run", "--rm", *options, "img"])
    cid = rb.docker.container(f"c-{name}", name=name, labels={}, mem=5000)
    it, body = rb.wait_container(cid)
    assert it is not None, describe_error(body)
    assert it["session"] == "a" and it["stoppable"] is True and it["host"] == RAVEN, it


def test_d25_a_label_on_the_container_wins_over_the_client_session(shared_rb):
    """D25: a container named speed3 with the labels flotilla.session=other and flotilla.id=0000beef, under an attached
    client of a, is attributed by its labels: session other, session_id 0000beef."""
    rb, jobs, docker, mc = shared_rb, shared_rb.jobs, shared_rb.docker, shared_rb.mc
    sid = record_host(rb)
    attached_client(jobs, mc.home, sid, ["run", "--rm", "--name", "speed3", "img"])
    cid = docker.container(
        "c-speed3", name="speed3", labels={"flotilla.session": "other", "flotilla.id": "0000beef"}, mem=5000
    )
    it, body = rb.wait_container(cid)
    assert it is not None, describe_error(body)
    assert it["session"] == "other" and it["session_id"] == "0000beef", it


def test_d26_a_heavy_remote_process_of_no_session_gives_no_item(shared_rb):
    """D26: a heavy process without FLOTILLA_ID on raven1 is no remote item, once raven1 has been polled since it
    started (the local item, owner self, is there)."""
    rb, jobs = shared_rb, shared_rb.jobs
    rb.start()
    rb.record(session=SID_DEAD)
    busy = jobs.start(BUSY, env=plain_env())
    entry, _ = rb.wait_entry(pred=lambda e: e["sampled_ts"] is not None)
    assert entry is not None, "raven1 was never polled"
    time.sleep(2 * SAMPLE + 0.3)
    body = rb.get()
    assert remote_item(body, busy.pid) is None, describe_error(body)


# ---- D27, D28, D29: this host, unreachable hosts, timeouts


def test_d27_a_host_whose_boot_is_this_machines_gives_no_items_and_is_marked(shared_rb):
    """D27: when the scan's boot equals this machine's boot_id (the fake leaves the line unchanged), raven1 gives no
    remote items, and its remote entry has this_host true."""
    rb, jobs, mc, ssh = shared_rb, shared_rb.jobs, shared_rb.mc, shared_rb.ssh
    ssh.mode(RAVEN, "noboot")
    sid = record_host(rb)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    entry, body = rb.wait_entry(pred=lambda e: e["this_host"] is True)
    assert entry is not None and entry["this_host"] is True, describe_error(body)
    time.sleep(2 * SAMPLE + 0.3)
    assert remote_item(rb.get(), p.pid) is None, describe_error(rb.get())


def test_d28_an_unreachable_host_has_its_error_no_sampled_time_and_no_items(shared_rb):
    """D28: a host whose ssh exits 255 with "Connection timed out" has the error text in its remote entry, error_since
    set, sampled_ts null (no good poll yet), and no items of its own."""
    rb, ssh = shared_rb, shared_rb.ssh
    ssh.mode(RAVEN, "down")
    record_host(rb)
    entry, body = rb.wait_entry(pred=lambda e: e["error"] is not None)
    assert entry is not None, describe_error(body)
    assert entry["error"] == "ssh: connect to host worker1.remote.example.com port 255: Connection timed out", entry
    assert entry["error_since"] is not None and entry["sampled_ts"] is None, entry
    assert not [i for i in body["items"] if i.get("host") == RAVEN], describe_error(body)


def test_d28_after_a_good_poll_the_error_keeps_sampled_ts_and_drops_the_items(shared_rb):
    """D28: after a good poll that found a job, a failing poll gives the host an error, keeps sampled_ts at the last good
    poll's time, keeps error_since the same across polls, and drops the host's items."""
    rb, jobs, mc, ssh = shared_rb, shared_rb.jobs, shared_rb.mc, shared_rb.ssh
    sid = record_host(rb)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    good, _ = rb.wait_entry(pred=lambda e: e["sampled_ts"] is not None)
    ssh.mode(RAVEN, "down")
    entry, body = rb.wait_entry(pred=lambda e: e["error"] is not None)
    assert entry is not None, describe_error(body)
    # the last good poll is the one just before the first failing one: not before the good entry read above, and
    # earlier than the time the error began (the timestamps are ISO strings of one format, so they compare in order)
    assert entry["sampled_ts"] >= good["sampled_ts"], (entry, good)
    assert entry["sampled_ts"] < entry["error_since"], entry
    since, kept = entry["error_since"], entry["sampled_ts"]
    time.sleep(2 * SAMPLE + 0.3)
    entry2, body2 = rb.wait_entry(pred=lambda e: e["error"] is not None)
    assert entry2["error_since"] == since and entry2["sampled_ts"] == kept, (entry2, since, kept)
    assert remote_item(body2, p.pid) is None, describe_error(body2)


def test_d28_serve_logs_an_error_once_a_changed_error_again_and_the_recovery_once(rb, mc, ssh):
    """D28: serve logs raven1's error once while it stays the same, logs a changed error once, and logs "worker1.remote.example.com
    reachable again" once when the host recovers. The lines are read from serve's own output (mc.server_log, the
    stdout of `flotilla serve` as the other serve tests read it); state/serve.log is the file `flotilla up` keeps."""
    ssh.mode(RAVEN, "down")
    record_host(rb)
    rb.wait_entry(pred=lambda e: e["error"] is not None)
    log = mc.server_log
    time.sleep(2 * SAMPLE + 0.3)
    assert log_count(log, "Connection timed out") == 1, log.read_text(errors="replace")[-800:]
    ssh.mode(RAVEN, "down_other")
    rb.wait_entry(pred=lambda e: "Could not resolve" in (e["error"] or ""))
    time.sleep(2 * SAMPLE + 0.3)
    assert log_count(log, "Could not resolve") == 1, log.read_text(errors="replace")[-800:]
    ssh.mode(RAVEN, "ok")
    rb.wait_entry(pred=lambda e: e["error"] is None and e["sampled_ts"] is not None)
    time.sleep(2 * SAMPLE + 0.3)
    assert log_count(log, "worker1.remote.example.com reachable again") == 1, log.read_text(errors="replace")[-800:]


def test_d29_a_fake_that_sleeps_past_the_timeout_is_killed_by_its_pid_with_its_error(rb, mc, ssh):
    """D29: with FLOTILLA_REMOTE_TIMEOUT_SECONDS=1 a fake that sleeps is killed (its pid is gone) and the host's error
    is "ssh timed out after 1 s"."""
    ssh.mode(RAVEN, "slow")
    rb.start(FLOTILLA_REMOTE_TIMEOUT_SECONDS="1")
    rb.record(session="0000dead")
    entry, body = rb.wait_entry(pred=lambda e: e["error"] is not None, within=REMOTE_WITHIN + 6)
    assert entry is not None, describe_error(body)
    assert entry["error"] == "ssh timed out after 1 s", entry
    pids = [c["pid"] for c in ssh.calls(RAVEN)]
    assert pids, "the slow fake was never run"
    assert wait_for(lambda: not any(proc_alive(p) for p in pids), timeout=5, interval=0.1), (
        f"the slow fake survived its timeout: {[p for p in pids if proc_alive(p)]}"
    )


@pytest.mark.serial
def test_d29_one_slow_host_does_not_delay_the_others(rb, mc, ssh):
    """D29: observe four fast-host samples in 4 s while the slow host times out and polls run every 0.2 s."""
    ssh.mode(RAVEN, "slow")
    rb.record(RAVEN, session="0000dead")
    rb.record(RAVEN2, session="0000dead")
    rb.start(FLOTILLA_REMOTE_PROCESSES_SECONDS="0.2", FLOTILLA_REMOTE_TIMEOUT_SECONDS="2")
    seen = []
    end = time.monotonic() + 4
    while time.monotonic() < end:
        e = remote_entry(rb.get(), RAVEN2)
        if e and e["sampled_ts"] is not None and (not seen or seen[-1] != e["sampled_ts"]):
            seen.append(e["sampled_ts"])
            if len(seen) == 4:
                break
        time.sleep(0.05)
    assert len(seen) >= 4, f"the fast host was sampled {len(seen)} times in 4 s"


# ---- D30: which hosts are polled


def test_d30_an_old_record_gives_no_entry_is_never_polled_and_is_kept(shared_rb):
    """D30: a record older than 24 h, for a host whose poll never found an item, gives no remote entry and no ssh
    call; the record file is kept. A fresh record for another host (the control) is polled."""
    rb, ssh = shared_rb, shared_rb.ssh
    rb.start()
    old = rb.record(RAVEN, session="0000dead", ts=time.time() - 2 * 86400)
    rb.record(RAVEN2, session="0000dead")
    entry, _ = rb.wait_entry(RAVEN2)
    assert entry is not None, "the control host was never polled"
    time.sleep(2 * SAMPLE + 0.3)
    body = rb.get()
    assert remote_entry(body, RAVEN) is None, describe_error(body)
    assert ssh.calls(RAVEN) == [], "an old record was polled"
    assert old.exists(), "serve deleted a record"


def test_d30_a_record_under_a_day_old_is_polled(shared_rb):
    """D30: a record with ts an hour old gives raven1 a remote entry that is sampled."""
    rb = shared_rb
    rb.start()
    rb.record(RAVEN, session="0000dead", ts=time.time() - 3600)
    entry, body = rb.wait_entry(pred=lambda e: e["sampled_ts"] is not None)
    assert entry is not None, describe_error(body)


def test_d30_a_new_record_is_polled_within_two_polls(shared_rb):
    """D30: a record written after serve started is polled within two polls: raven1 gets a remote entry."""
    rb = shared_rb
    rb.start()
    time.sleep(SAMPLE + 0.05)
    rb.record(RAVEN, session="0000dead")
    entry, body = rb.wait_entry(pred=lambda e: e["sampled_ts"] is not None)
    assert entry is not None, describe_error(body)


def test_d30_a_host_with_items_stays_polled_after_its_record_is_old_and_drops_when_it_has_none(rb, jobs, mc):
    """D30: a host whose last good poll found a remote item stays polled though its record is now two days old; when
    the job ends, the next poll finds none, and the host's remote entry disappears."""
    rb.start()
    rb.record(session=SID_DEAD)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, SID_DEAD, "gone"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    sampled = remote_entry(body)["sampled_ts"]
    rb.record(session=SID_DEAD, ts=time.time() - 2 * 86400)
    time.sleep(2 * SAMPLE + 0.3)
    body = rb.get()
    assert remote_item(body, p.pid) is not None, describe_error(body)
    assert remote_entry(body) is not None, describe_error(body)
    entry, body = rb.wait_entry(pred=lambda e: e["sampled_ts"] > sampled)
    assert entry is not None and entry["sampled_ts"] > sampled, describe_error(body)
    assert remote_item(body, p.pid) is not None, describe_error(body)
    p.kill()
    p.wait(5)
    body = rb.wait(lambda b: remote_entry(b) is None, within=2 * SAMPLE + 1.5)
    assert remote_entry(body) is None, describe_error(body)
    assert [i for i in body["items"] if i.get("host") == RAVEN] == []


# ---- D31: bad records are skipped with no error


BAD_RECORDS = {
    "no_end_line": dict(host=RAVEN, end=False),
    "host_not_in_the_list": dict(host="db01.example.com"),
    "user_with_a_percent": dict(host=RAVEN, user="ro%ot"),
    "host_with_a_space": dict(host="worker 1.remote.example.com"),
    "port_zero": dict(host=RAVEN, port=0),
    "port_70000": dict(host=RAVEN, port=70000),
    "relative_identity": dict(host=RAVEN, identities=("keys/art",)),
}


def test_d31_a_bad_record_is_skipped_with_no_entry_and_no_ssh_call(shared_rb):
    """D9 / D31: every invalid record shape gives no remote entry or SSH call; a good host is polled."""
    rb, ssh = shared_rb, shared_rb.ssh
    rb.start()
    rb.record(RAVEN2, session="0000dead")
    control, _ = rb.wait_entry(RAVEN2)
    assert control is not None, "the control host was never polled"
    for case, bad_record in BAD_RECORDS.items():
        kw = dict(bad_record)
        host = kw.pop("host")
        before = len(ssh.calls(RAVEN2))
        record = rb.record(host, session="0000dead", **kw)
        assert wait_for(lambda: len(ssh.calls(RAVEN2)) > before, REMOTE_WITHIN, 0.03), case
        # Keep the invalid record present for the same observation period as before,
        # then remove it so valid/invalid records cannot mask the next input.
        time.sleep(1)
        body = rb.get()
        assert remote_entry(body, host) is None, (case, describe_error(body))
        assert ssh.calls(host) == [], f"{case}: serve ran ssh for a bad record"
        record.unlink()


# ---- D32, D33: the remote entries, and forgotten remote jobs


def test_d32_remote_entries_have_the_listed_keys_sorted_by_host_and_forgotten_counts_remote_items(rb, jobs, mc):
    """D32: GET /api/processes has remote: one entry per polled host with exactly the listed keys, sorted by host, with
    cpu_pct null until two good polls. The top-level forgotten and the board's forgotten_jobs count the remote items
    too (a job of 0000dead is forgotten both locally and on raven1)."""
    write_record(mc.home, RAVEN, session=SID_DEAD)
    write_record(mc.home, RAVEN2, session=SID_DEAD)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, SID_DEAD, "gone"))
    rb.start(FLOTILLA_REMOTE_PROCESSES_SECONDS="30")
    it, body = rb.wait_item(p.pid, within=35)
    assert it is not None, describe_error(body)
    entries = body["remote"]
    assert [e["host"] for e in entries] == sorted(e["host"] for e in entries), entries
    assert {RAVEN, RAVEN2} <= {e["host"] for e in entries}, entries
    for e in entries:
        assert set(e) == REMOTE_ENTRY_KEYS, e
        assert e["cpu_pct"] is None, e
    assert body["forgotten"] == sum(1 for i in body["items"] if i.get("forgotten") is not None), describe_error(body)
    assert body["forgotten"] >= 2, describe_error(body)
    assert mc.board()["forgotten_jobs"] == body["forgotten"]


def test_d33_a_remote_job_of_a_stopped_session_is_forgotten_stopped(shared_rb):
    """D33: a remote job of a is forgotten "stopped" within two polls after a is stopped."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    name = mc.name()
    sid = rb.session(name)
    rb.record(session=sid)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, name))
    assert_stopped_job(rb, name, p.pid)


def test_d33_a_remote_job_of_an_idle_session_is_flagged_idle(rb, jobs, mc):
    """D33: with FLOTILLA_FORGOTTEN_IDLE_SECONDS=3, a remote job of an idle session a is flagged "idle", as a local one."""
    rb.start(FLOTILLA_FORGOTTEN_IDLE_SECONDS="3")
    sid = rb.session("a")
    rb.record(session=sid)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid, pred=lambda i: i["forgotten"] == "idle", within=3 + REMOTE_WITHIN + 2)
    assert it is not None and it["forgotten"] == "idle", describe_error(body)


def test_d33_no_summary_of_a_remote_job_follows_the_age_and_heavy_rule(shared_rb):
    """D33: a light young remote job without a summary is no_summary false; a heavy one is no_summary true, as local
    jobs are (processes summary D20)."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    sid = record_host(rb)
    light = jobs.start(["sleep", "704"], env=job_env(mc.home, sid, "a"))
    heavy = jobs.start(BUSY, env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(light.pid)
    assert it is not None and it["no_summary"] is False, describe_error(body)
    it, body = rb.wait_item(heavy.pid, pred=lambda i: i["no_summary"] is True, within=6)
    assert it is not None and it["no_summary"] is True, describe_error(body)


# ---- D34 to D38: remote stop


def test_d34_stopping_a_remote_job_runs_the_stop_script_over_ssh_and_terminates_it(shared_rb):
    """D34: POST /api/processes/stop {host raven1, pid, start} of a remote job runs the record's ssh with `sh -s -- stop
    <pid> <start> <session id> <kill seconds>` and the stop script on stdin; the reply is terminated with the pid, the
    process is gone, and process_stop is logged with host worker1.remote.example.com."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    sid = record_host(rb)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    start = start_ticks(p.pid)
    status, body = post(mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start}, timeout=20)
    assert status == 200, body
    assert re.fullmatch(r"p\d+", body["id"]) and body["outcome"] == "terminated" and body["pids"] == [p.pid], body
    assert p.wait(timeout=5) == -signal.SIGTERM
    stops = [c for c in rb.ssh.calls(RAVEN) if c["rest"][:4] == ["sh", "-s", "--", "stop"]]
    assert stops, "no stop script ran over ssh"
    assert stops[-1]["rest"] == ["sh", "-s", "--", "stop", str(p.pid), str(start), sid, "10"], stops[-1]["rest"]
    assert stops[-1]["stdin"].strip(), "the stop script is not on stdin"
    ev = [e for e in events_of(mc, "process_stop") if e.get("pid") == p.pid]
    assert len(ev) == 1, events_of(mc, "process_stop")
    assert ev[0]["host"] == RAVEN and ev[0]["outcome"] == "terminated" and ev[0]["session"] == sid, ev[0]
    assert ev[0]["by"] == "user" and ev[0]["pids"] == [p.pid], ev[0]


def test_d35_a_remote_tree_that_ignores_term_is_killed_with_both_pids(rb, jobs, mc):
    """D35: a remote job `sh -c 'trap "" TERM; sleep 600 & wait'` stopped through the shell's pid, with the kill
    seconds at 1, gives outcome killed with both pids, after at least 1 s, and both are gone."""
    rb.start(FLOTILLA_PROCESS_KILL_SECONDS="1")
    sid = rb.session("a")
    rb.record(session=sid)
    sh = jobs.start(["sh", "-c", 'trap "" TERM; sleep 600 & wait'], env=job_env(mc.home, sid, "a"))
    kids = wait_for(lambda: descendants(sh.pid), timeout=5, interval=0.05)
    assert kids, "the shell has no sleep child yet"
    sleep_pid = kids[0]
    it, body = rb.wait_item(sh.pid)
    assert it is not None, describe_error(body)
    t0 = time.monotonic()
    status, body = post(
        mc, "/api/processes/stop", {"host": RAVEN, "pid": sh.pid, "start": start_ticks(sh.pid)}, timeout=30
    )
    elapsed = time.monotonic() - t0
    assert status == 200, body
    assert body["outcome"] == "killed", body
    assert sorted(body["pids"]) == sorted([sh.pid, sleep_pid]), body
    assert elapsed >= 1.0, elapsed
    assert any(c["rest"][:4] == ["sh", "-s", "--", "stop"] for c in rb.ssh.calls(RAVEN)), (
        "the stop did not go over ssh (it was run here)"
    )
    assert sh.wait(timeout=5) == -signal.SIGKILL
    assert wait_for(lambda: not proc_alive(sleep_pid), timeout=5, interval=0.1), "the sleep survived SIGKILL"


def test_d36_a_pid_that_does_not_exist_on_the_host_is_404(shared_rb):
    """D36: a pid that does not exist on raven1 gives 404 "no process <n> on worker1.remote.example.com"; no event."""
    rb, mc = shared_rb, shared_rb.mc
    rb.start()
    rb.record(session="0000dead")
    rb.wait_entry()  # the record is read and polled within one local sample (D30); the stop needs the polled host
    dead = dead_pid()
    before_stops = len(events_of(mc, "process_stop"))
    status, body = post(mc, "/api/processes/stop", {"host": RAVEN, "pid": dead, "start": 1}, timeout=20)
    assert (status, body.get("detail")) == (404, f"no process {dead} on {RAVEN}"), body
    assert events_of(mc, "process_stop")[before_stops:] == []


def test_d36_a_changed_start_on_the_host_is_409(shared_rb):
    """D36: a start that does not match gives 409 "pid <n> on worker1.remote.example.com is no longer the process listed"; no
    event, and the process is not signalled."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    sid = record_host(rb)
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    before_stops = len(events_of(mc, "process_stop"))
    status, body = post(
        mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid) + 1}, timeout=20
    )
    assert (status, body.get("detail")) == (409, f"pid {p.pid} on {RAVEN} is no longer the process listed"), body
    assert proc_alive(p.pid) and p.poll() is None, "a refused stop signalled the process"
    assert events_of(mc, "process_stop")[before_stops:] == []


def test_d36_a_pid_without_the_session_flotilla_id_is_409_not_a_flotilla_job(shared_rb):
    """D36: a pid on raven1 without the session's FLOTILLA_ID gives 409 "pid <n> on worker1.remote.example.com is not a flotilla
    job"; no event, and the process is not signalled."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    rb.record(session="0000dead")
    rb.wait_entry()  # the record is polled within one local sample (D30); the stop needs the polled host
    p = jobs.start(["sleep", "741"], env=plain_env())
    before_stops = len(events_of(mc, "process_stop"))
    status, body = post(
        mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)}, timeout=20
    )
    assert (status, body.get("detail")) == (409, f"pid {p.pid} on {RAVEN} is not a flotilla job"), body
    assert proc_alive(p.pid) and p.poll() is None
    assert events_of(mc, "process_stop")[before_stops:] == []


def test_d36_a_host_with_no_polled_record_is_404(shared_rb):
    """D36: a host with no polled record gives 404 "no host worker1.remote.example.com" (no record is written for it)."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    p = jobs.start(["sleep", "742"], env=plain_env())
    status, body = post(
        mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)}, timeout=20
    )
    assert (status, body.get("detail")) == (404, f"no host {RAVEN}"), body
    assert proc_alive(p.pid)


def test_d36_a_failed_ssh_is_500_with_its_first_stderr_line(shared_rb):
    """D36: when the stop's ssh fails, the reply is 500 "ssh to worker1.remote.example.com failed: <first stderr line>"; no
    event."""
    rb, jobs, mc, ssh = shared_rb, shared_rb.jobs, shared_rb.mc, shared_rb.ssh
    ssh.mode(RAVEN, "fail_stop")
    sid = record_host(rb)
    p = jobs.start(["sleep", "743"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    before_stops = len(events_of(mc, "process_stop"))
    status, body = post(
        mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)}, timeout=30
    )
    assert (status, body.get("detail")) == (500, f"ssh to {RAVEN} failed: Permission denied (publickey)."), body
    assert events_of(mc, "process_stop")[before_stops:] == []


def test_d36_a_stop_past_kill_seconds_plus_20_is_500_timed_out(rb, jobs, mc, ssh):
    """D36: a stop whose ssh runs past KILL_SECONDS + 20 s (KILL 1 s, so 21 s) gives 500 "ssh to worker1.remote.example.com failed:
    timed out after 21 s" (n read as the limit, KILL + 20); no event."""
    ssh.mode(RAVEN, "slow_stop")
    rb.start(FLOTILLA_PROCESS_KILL_SECONDS="1", FLOTILLA_REMOTE_STOP_SLACK_SECONDS="2")
    sid = rb.session("a")
    rb.record(session=sid)
    p = jobs.start(["sleep", "744"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    status, body = post(
        mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)}, timeout=60
    )
    assert (status, body.get("detail")) == (500, f"ssh to {RAVEN} failed: timed out after 3 s"), body
    assert events_of(mc, "process_stop") == []


def docker_calls(docker: FakeDocker) -> list[str]:
    return docker.calls.read_text().splitlines() if docker.calls.exists() else []


@pytest.mark.parametrize("attribution", ["label", "client"])
def test_d37_remote_container_stop_uses_full_id_over_ssh(shared_rb, attribution):
    """Check both the Docker command and its SSH transport."""
    rb = shared_rb
    sid = record_host(rb)
    docker = rb.docker
    if attribution == "client":
        attached_client(rb.jobs, rb.mc.home, sid, ["run", "--rm", "--name", "speed1", "img"])
        cid = docker.container("c-speed1-stop", name="speed1", labels={}, mem=5000)
    else:
        cid = docker.container("c-stop", name="redis-s", labels={"flotilla.session": "a", "flotilla.id": sid}, mem=1000)
    it, body = rb.wait_container(cid)
    assert it is not None, describe_error(body)
    status, body = post(rb.mc, "/api/processes/stop", {"host": RAVEN, "container": cid[:12]}, timeout=30)
    assert status == 200, body
    assert re.fullmatch(r"p\d+", body["id"]) and body["outcome"] == "stopped" and body["pids"] == [], body
    assert f"stop -t 10 {cid}" in docker_calls(docker), docker_calls(docker)
    assert any(c["rest"][:4] == ["sh", "-s", "--", "stop-container"] for c in rb.ssh.calls(RAVEN)), (
        "the container stop did not go over ssh"
    )


def test_d37_an_unlabelled_remote_container_is_refused_with_the_local_text_and_no_docker_stop(shared_rb):
    """D37: an unlabelled remote container is refused; the status and text are those of the local refusal for the same
    container, with " on worker1.remote.example.com" after the id; no docker stop runs."""
    rb, docker, mc = shared_rb, shared_rb.docker, shared_rb.mc
    record_host(rb)
    cid = docker.container("c-plainstop", name="plain-stop", labels={}, mem=1000)
    time.sleep(2 * SAMPLE + 0.3)  # the container is in the remote listing by now
    token = cid[:12]
    local_status, local = post(mc, "/api/processes/stop", {"container": token}, timeout=30)
    remote_status, remote = post(mc, "/api/processes/stop", {"host": RAVEN, "container": token}, timeout=30)
    assert remote_status >= 400, remote
    assert remote_status == local_status, (remote_status, local_status)
    assert token in str(local), f"the local refusal does not name the container: {local}"
    expected = str(local).replace(token, f"{token} on {RAVEN}")
    assert str(remote) == expected, (remote, expected)
    assert not [c for c in docker_calls(docker) if c.startswith("stop")], docker_calls(docker)


def test_d38_a_remote_stop_tells_the_session_with_the_host_in_the_notice(shared_rb):
    """D38: after a remote stop of sleep 700 on raven1, a gets one process_stopped alert with the line "The user
    stopped `sleep 700` (pid N on worker1.remote.example.com, ran <duration>, <bytes>) from the flotilla board. Do not start it
    again unless the user asks."."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    sid = record_host(rb)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, describe_error(body)
    prev = len(alerts_of(mc, "flotilla_a", "process_stopped"))
    status, _ = post(mc, "/api/processes/stop", {"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)}, timeout=20)
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_stopped", count=prev + 1, timeout=10)[prev:]
    ev = [e for e in events_of(mc, "process_stop") if e.get("pid") == p.pid][0]
    want = remote_stop_notice("sleep 700", p.pid, RAVEN, ev["age_seconds"], ev["mem_bytes"])
    assert len(got) == 1 and want in got[0], (got, want)


def test_d38_a_remote_container_stop_is_told_by_its_name_image_and_host(shared_rb):
    """D38: after a remote stop of a labelled container redis-stop (redis:7) on raven1, a gets the container notice
    with " on worker1.remote.example.com" after the image."""
    rb, docker, mc = shared_rb, shared_rb.docker, shared_rb.mc
    sid = record_host(rb)
    cid = docker.container(
        "c-notice", name="redis-stop", labels={"flotilla.session": "a", "flotilla.id": sid}, mem=1000
    )
    it, body = rb.wait_container(cid)
    assert it is not None, describe_error(body)
    prev = len(alerts_of(mc, "flotilla_a", "process_stopped"))
    status, _ = post(mc, "/api/processes/stop", {"host": RAVEN, "container": cid[:12]}, timeout=30)
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_stopped", count=prev + 1, timeout=10)[prev:]
    ev = events_of(mc, "process_stop")[-1]
    want = container_stop_notice("redis-stop", "redis:7", RAVEN, ev["age_seconds"], ev["mem_bytes"])
    assert len(got) == 1 and want in got[0], (got, want)


# ---- D44: bulk stop


def test_d44_stop_many_stops_each_target_on_its_own_and_answers_in_request_order(shared_rb):
    """D44: stop-many with a local target, a remote target and a target with a wrong start: statuses 200, 200 and 409
    in request order, each target echoed as given; the two stops are logged (one with host raven1) and the 409 process
    is still there; a's notices are one process_stopped alert with both stop lines, and no second one. The test waits
    for the alert with both lines (the two stops end at different times, so no earlier alert is awaited), then looks
    two polls later, so a second alert would be seen."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    sid = record_host(rb)
    local_p = jobs.start(["sleep", "710"], env=job_env(mc.home, sid, "a"))
    remote_p = jobs.start(["sleep", "711"], env=job_env(mc.home, sid, "a"))
    stuck = jobs.start(["sleep", "712"], env=job_env(mc.home, sid, "a"))
    it_local, body = rb.board.wait_item(local_p.pid)
    assert it_local is not None, describe_error(body)
    it_remote, body = rb.wait_item(remote_p.pid)
    assert it_remote is not None, describe_error(body)
    targets = [
        {"pid": local_p.pid, "start": start_ticks(local_p.pid)},
        {"host": RAVEN, "pid": remote_p.pid, "start": start_ticks(remote_p.pid)},
        {"pid": stuck.pid, "start": start_ticks(stuck.pid) + 1},
    ]
    before_stops = len(events_of(mc, "process_stop"))
    prev_alerts = len(alerts_of(mc, "flotilla_a", "process_stopped"))
    status, body = post(mc, "/api/processes/stop-many", {"targets": targets}, timeout=30)
    assert status == 200, body
    res = body["results"]
    assert [r["target"] for r in res] == targets, res
    assert [r["status"] for r in res] == [200, 200, 409], res
    assert res[0]["reply"]["outcome"] == "terminated" and res[0]["error"] is None, res[0]
    assert res[1]["reply"]["outcome"] == "terminated" and res[1]["error"] is None, res[1]
    assert res[2]["reply"] is None and "is no longer the process listed" in res[2]["error"], res[2]
    assert any(c["rest"][:4] == ["sh", "-s", "--", "stop"] for c in rb.ssh.calls(RAVEN)), (
        "the remote target did not go over ssh"
    )
    assert local_p.wait(timeout=5) == -signal.SIGTERM
    assert remote_p.wait(timeout=5) == -signal.SIGTERM
    assert proc_alive(stuck.pid), "the refused target was signalled"
    stops = events_of(mc, "process_stop")[before_stops:]
    assert sorted(e["pid"] for e in stops) == sorted([local_p.pid, remote_p.pid]), stops
    assert [e.get("host") for e in stops if e["pid"] == remote_p.pid] == [RAVEN], stops
    ev_local = [e for e in stops if e["pid"] == local_p.pid][0]
    ev_remote = [e for e in stops if e["pid"] == remote_p.pid][0]
    want_local = local_stop_notice("sleep 710", local_p.pid, ev_local["age_seconds"], ev_local["mem_bytes"])
    want_remote = remote_stop_notice("sleep 711", remote_p.pid, RAVEN, ev_remote["age_seconds"], ev_remote["mem_bytes"])

    def with_both():
        return [
            g
            for g in alerts_of(mc, "flotilla_a", "process_stopped")[prev_alerts:]
            if want_local in g and want_remote in g
        ]

    assert wait_for(with_both, timeout=10, interval=0.1), (
        f"no process_stopped alert with both stop lines: {alerts_of(mc, 'flotilla_a', 'process_stopped')[prev_alerts:]}"
    )
    time.sleep(2 * SAMPLE + 0.3)  # a second alert, if the stops made one, would be delivered within two polls
    got = alerts_of(mc, "flotilla_a", "process_stopped")[prev_alerts:]
    assert len(got) == 1, got
    assert want_local in got[0] and want_remote in got[0], (got, want_local, want_remote)


def test_d44_stop_many_over_remote_jobs_of_one_host_uses_one_ssh_call(shared_rb):
    """D44: stop-many with six remote targets on raven1 makes one ssh call to that host (sh -s -- many ...), and the
    fake has at most one stop connection open at once (each stop holds its connection 1 s); each target still gets its
    own result: 200, outcome terminated with its own pid, and each process is gone."""
    rb, jobs, mc, ssh = shared_rb, shared_rb.jobs, shared_rb.mc, shared_rb.ssh
    ssh.mode(RAVEN, "hold_stop")
    sid = record_host(rb)
    procs = [jobs.start(["sleep", str(750 + i)], env=job_env(mc.home, sid, "a")) for i in range(6)]
    for p in procs:
        it, body = rb.wait_item(p.pid)
        assert it is not None, describe_error(body)
    targets = [{"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)} for p in procs]
    status, body = post(mc, "/api/processes/stop-many", {"targets": targets}, timeout=60)
    assert status == 200, body
    res = body["results"]
    assert [r["target"] for r in res] == targets, res
    assert [r["status"] for r in res] == [200] * 6, res
    for r, p in zip(res, procs):
        assert r["reply"] is not None and r["reply"]["outcome"] == "terminated" and r["reply"]["pids"] == [p.pid], r
        assert r["error"] is None, r
    for p in procs:
        assert p.wait(timeout=5) == -signal.SIGTERM, p.pid
    stop_calls = [c for c in ssh.calls(RAVEN) if "many" in c["rest"]]
    assert len(stop_calls) == 1, f"{len(stop_calls)} stop ssh calls to {RAVEN} for six targets of one host"
    assert ssh.peak() == 1, f"{ssh.peak()} stop connections to {RAVEN} were open at once"


def test_d44_a_failed_ssh_gives_every_target_of_that_host_a_500(shared_rb):
    """D44: with two remote targets on raven1 and a failing ssh (fail_stop), each target gets status 500 and an error
    that names raven1 and the ssh failure; no process_stop is logged and both processes are still there."""
    rb, jobs, mc, ssh = shared_rb, shared_rb.jobs, shared_rb.mc, shared_rb.ssh
    ssh.mode(RAVEN, "fail_stop")
    sid = record_host(rb)
    procs = [jobs.start(["sleep", str(760 + i)], env=job_env(mc.home, sid, "a")) for i in range(2)]
    for p in procs:
        it, body = rb.wait_item(p.pid)
        assert it is not None, describe_error(body)
    targets = [{"host": RAVEN, "pid": p.pid, "start": start_ticks(p.pid)} for p in procs]
    before_stops = len(events_of(mc, "process_stop"))
    status, body = post(mc, "/api/processes/stop-many", {"targets": targets}, timeout=60)
    assert status == 200, body
    res = body["results"]
    assert [r["target"] for r in res] == targets, res
    assert [r["status"] for r in res] == [500, 500], res
    for r in res:
        assert r["reply"] is None and r["error"] and f"ssh to {RAVEN} failed" in r["error"], r
    assert events_of(mc, "process_stop")[before_stops:] == []
    assert all(proc_alive(p.pid) for p in procs)


def broken_stop_ssh(base, real, host) -> Path:
    """An ssh that runs every call as the real fake does, except the stop calls to host: those read their stdin, print a
    line that is no reply and exit 0. The ssh ran, so this is not a refusal, and the reply is one serve cannot read."""
    path = Path(base) / "ssh-broken-stop"
    path.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  *{host}*)\n"
        '    case " $* " in\n'
        '      *" stop "*|*" many "*) cat >/dev/null; echo \'not a reply\'; exit 0 ;;\n'
        "    esac ;;\n"
        "esac\n"
        f'exec "{real}" "$@"\n'
    )
    path.chmod(0o755)
    return path


def test_d44_a_target_with_an_unexpected_result_is_500_and_the_others_still_stop_and_are_notified(rb, jobs, mc, ssh):
    """D44: stop-many with a local target, a target on raven1 and a target on raven2 whose ssh answers the stop with no
    reply (an unexpected result, not a refusal): the raven2 target gets status 500, an error and no reply; the other two
    stop with their own results (200, terminated); a gets one process_stopped alert with their two stop lines and none
    of the raven2 target. Then a single stop of another job of a is notified as usual, in a second alert, so the held
    notices were released."""
    rb.start(FLOTILLA_SSH=str(broken_stop_ssh(mc.base, ssh.path, RAVEN2)))
    sid = rb.session("a")
    rb.record(session=sid)
    rb.record(RAVEN2, session=sid)
    local_p = jobs.start(["sleep", "720"], env=job_env(mc.home, sid, "a"))
    remote_p = jobs.start(["sleep", "721"], env=job_env(mc.home, sid, "a"))
    broken_p = jobs.start(["sleep", "722"], env=job_env(mc.home, sid, "a"))
    it_local, body = rb.board.wait_item(local_p.pid)
    assert it_local is not None, describe_error(body)
    it_remote, body = rb.wait_item(remote_p.pid)
    assert it_remote is not None, describe_error(body)
    it_broken, body = rb.wait_item(broken_p.pid, host=RAVEN2)
    assert it_broken is not None, describe_error(body)
    targets = [
        {"pid": local_p.pid, "start": start_ticks(local_p.pid)},
        {"host": RAVEN, "pid": remote_p.pid, "start": start_ticks(remote_p.pid)},
        {"host": RAVEN2, "pid": broken_p.pid, "start": start_ticks(broken_p.pid)},
    ]
    status, body = post(mc, "/api/processes/stop-many", {"targets": targets}, timeout=60)
    assert status == 200, body
    res = body["results"]
    assert [r["target"] for r in res] == targets, res
    assert [r["status"] for r in res] == [200, 200, 500], res
    assert res[0]["reply"]["outcome"] == "terminated" and res[0]["error"] is None, res[0]
    assert res[1]["reply"]["outcome"] == "terminated" and res[1]["reply"]["pids"] == [remote_p.pid], res[1]
    assert res[1]["error"] is None, res[1]
    assert res[2]["reply"] is None and res[2]["error"], res[2]
    assert local_p.wait(timeout=5) == -signal.SIGTERM
    assert remote_p.wait(timeout=5) == -signal.SIGTERM
    stops = events_of(mc, "process_stop")
    ev_local = [e for e in stops if e["pid"] == local_p.pid][0]
    ev_remote = [e for e in stops if e["pid"] == remote_p.pid][0]
    want_local = local_stop_notice("sleep 720", local_p.pid, ev_local["age_seconds"], ev_local["mem_bytes"])
    want_remote = remote_stop_notice("sleep 721", remote_p.pid, RAVEN, ev_remote["age_seconds"], ev_remote["mem_bytes"])

    def with_both():
        return [g for g in alerts_of(mc, "flotilla_a", "process_stopped") if want_local in g and want_remote in g]

    assert wait_for(with_both, timeout=10, interval=0.1), (
        f"no process_stopped alert with both stop lines: {alerts_of(mc, 'flotilla_a', 'process_stopped')}"
    )
    time.sleep(2 * SAMPLE + 0.3)  # a second alert, if the stops made one, would be delivered within two polls
    got = alerts_of(mc, "flotilla_a", "process_stopped")
    assert len(got) == 1, got
    assert "sleep 722" not in got[0], got

    later = jobs.start(["sleep", "723"], env=job_env(mc.home, sid, "a"))
    it_later, body = rb.board.wait_item(later.pid)
    assert it_later is not None, describe_error(body)
    status, _ = post(mc, "/api/processes/stop", {"pid": later.pid, "start": start_ticks(later.pid)}, timeout=20)
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_stopped", count=2, timeout=10)
    assert len(got) == 2, got
    ev_later = [e for e in events_of(mc, "process_stop") if e.get("pid") == later.pid][0]
    want_later = local_stop_notice("sleep 723", later.pid, ev_later["age_seconds"], ev_later["mem_bytes"])
    assert want_later in got[1] and want_remote not in got[1], (got, want_later)


def test_d44_zero_or_over_200_targets_or_a_malformed_target_is_422(shared_rb):
    """D44: 0 targets, 201 targets, or a malformed target (no start) gives 422; nothing is stopped."""
    rb, mc = shared_rb, shared_rb.mc
    rb.start()
    dead = dead_pid()
    before_stops = len(events_of(mc, "process_stop"))
    assert post(mc, "/api/processes/stop-many", {"targets": []}, timeout=20)[0] == 422
    assert post(mc, "/api/processes/stop-many", {"targets": [{"pid": dead, "start": 1}] * 201}, timeout=20)[0] == 422
    assert post(mc, "/api/processes/stop-many", {"targets": [{"pid": "x"}]}, timeout=20)[0] == 422
    assert events_of(mc, "process_stop")[before_stops:] == []


# ---- K2 to K4: the session's known_hosts file for serve's own ssh (specs/ssh-known-hosts.md)


SCAN_TAIL = ["sh", "-s", "--", "scan"]


def scan_calls(rb, host=RAVEN, within=REMOTE_WITHIN):
    """The recorded scan calls to host (argv ending in `sh -s -- scan`), once there is one or `within` s have passed."""
    end = time.monotonic() + within
    while True:
        found = [c for c in rb.ssh.calls(host) if c["args"][-len(SCAN_TAIL) :] == SCAN_TAIL]
        if found or time.monotonic() >= end:
            return found
        time.sleep(0.1)


def kh_values(args):
    """The values given to `-o UserKnownHostsFile=` in argv, in order (none when there is no such option)."""
    return [
        args[i + 1][len("UserKnownHostsFile=") :]
        for i in range(len(args) - 1)
        if args[i] == "-o" and args[i + 1].startswith("UserKnownHostsFile=")
    ]


@pytest.mark.parametrize(
    ("recorded", "existing"),
    [
        (["known_hosts_jarvis"], ["known_hosts_jarvis"]),
        (["kh_one", "kh_two"], ["kh_one", "kh_two"]),
        ([], []),
        (["no_such_known_hosts", "known_hosts_jarvis"], ["known_hosts_jarvis"]),
        (["no_such_known_hosts"], []),
    ],
    ids=["single", "two-in-order", "omitted", "missing-first", "all-missing"],
)
def test_k2_k3_scan_known_hosts(shared_rb, tmp_path, recorded, existing):
    """Pass only existing files as one ordered option, keeping other scan arguments unchanged."""
    paths = [tmp_path / name for name in existing]
    for path in paths:
        path.write_text("")
    options = {"known_hosts": [str(tmp_path / name) for name in recorded]} if recorded else {}
    record_host(shared_rb, **options)
    found = scan_calls(shared_rb)
    assert found, f"no scan call to {RAVEN}; calls: {shared_rb.ssh.calls()}"
    args = found[0]["args"]
    value = " ".join(map(str, paths))
    assert kh_values(args) == ([value] if paths else []), args
    if paths:
        i = args.index(f"UserKnownHostsFile={value}")
        assert args[i - 1] == "-o", args
        args = args[: i - 1] + args[i + 1 :]
    assert args == scan_args(), args


def test_k2_batchmode_is_kept_and_strict_host_checking_is_never_no_or_accept_new(shared_rb, tmp_path):
    """Do not weaken host verification when passing a user known-hosts file."""
    kh = tmp_path / "known_hosts_jarvis"
    kh.write_text("")
    record_host(shared_rb, known_hosts=[str(kh)])
    found = scan_calls(shared_rb)
    assert found, f"no scan call to {RAVEN}; calls: {shared_rb.ssh.calls()}"
    args = found[0]["args"]
    i = args.index("BatchMode=yes")
    assert args[i - 1] == "-o", args
    for a in args:
        assert "StrictHostKeyChecking=no" != a and "StrictHostKeyChecking=accept-new" != a, args
        assert not re.search(r"StrictHostKeyChecking[= ](no|accept-new)", a), args
    assert not any("StrictHostKeyChecking" in a for a in args), args


def test_d9_remote_poller_polls_zero_hosts_when_ssh_hosts_unset(rb):
    """D9: with FLOTILLA_SSH_HOSTS unset, RemotePoller polls zero hosts even when record files exist."""
    rb.start(FLOTILLA_SSH_HOSTS=None)
    sid = rb.session("a")
    rb.record(session=sid)
    time.sleep(2 * SAMPLE + 0.3)
    body = rb.get()
    assert body.get("remote") == [], body
    assert rb.ssh.calls() == [], rb.ssh.calls()
