"""specs/remote-processes.md, Ping: the ping endpoint and its event (D39), the alert the owning session gets (D40),
the grouping of pings in one poll (D41), the limit per job (D42), and the refusals and the pingable flag (D43).

Serve runs as in test_remote_processes.py, with the fake ssh of remote_fixtures. Local jobs are real sleeps of a's
environment, matched by key.
"""

import re
import time
from datetime import datetime, timedelta, timezone

from ctl_fixtures import cli, events_of, post
from processes_fixtures import (  # noqa: F401  (board, docker, jobs, _shared_board_base, shared_board are fixtures)
    BUSY, CLK_TCK, SAMPLE, _shared_board_base, board, describe_error, docker, jobs, plain_env, shared_board,
    start_ticks, uptime,
)
from remote_fixtures import (  # noqa: F401  (rb, shared_rb and ssh are fixtures)
    RAVEN, _shared_rb_base, alerts_of, job_env, local_container, local_item, ping_text_of, rb, shared_rb, ssh,
    wait_alerts,
)
from conftest import quiet


def ping(mc, keys):
    """POST /api/processes/ping with these keys; (status, body), and the status is 200 (the reply has results)."""
    status, body = post(mc, "/api/processes/ping", {"keys": keys}, timeout=20)
    assert status == 200, body
    return status, body


def ping_events(mc):
    return events_of(mc, "process_ping")


def parse_ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def wait_local(board, pid, pred=None, within=2 * SAMPLE + 3):
    """(the local item of pid, the last reply) once it exists and pred holds."""
    from remote_fixtures import remote_item  # noqa: F401
    end = time.monotonic() + within
    while True:
        body = board.get()
        it = local_item(body, pid)
        if it is not None and (pred is None or pred(it)):
            return it, body
        if time.monotonic() >= end:
            return it, body
        time.sleep(0.03)


# ---- D39: the ping, its reply, its event and its mark on the item


def test_d39_ping_replies_with_an_id_logs_the_figures_and_marks_only_its_item(rb, jobs, mc):
    """D39: POST /api/processes/ping {keys: [a local key]} replies results [{key, id "g1", error null}] and logs
    process_ping with the local job's fields (host null, kind process, pid, start, container null, name null, image null,
    command "sleep 600"), session a's id, age_seconds and cpu_pct and mem_bytes from the last sample's item. Within two
    samples the item has pinged_ts equal to the event's ts; every other item has pinged_ts null."""
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    other = jobs.start(["sleep", "601"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid, pred=lambda i: i["cpu_pct"] is not None)
    assert it is not None and it["cpu_pct"] is not None, describe_error(body)
    key, mem = it["key"], it["mem_bytes"]
    wait_local(rb.board, other.pid)
    status, body = ping(mc, [key])
    assert status == 200, body
    assert body == {"results": [{"key": key, "id": "g1", "error": None}]}, body
    evs = ping_events(mc)
    assert len(evs) == 1, evs
    ev = evs[0]
    assert {k: ev[k] for k in ("id", "key", "session", "host", "kind", "pid", "start", "container", "name", "image",
                               "command")} == {
        "id": "g1", "key": key, "session": sid, "host": None, "kind": "process", "pid": p.pid,
        "start": start_ticks(p.pid), "container": None, "name": None, "image": None, "command": "sleep 600"}, ev
    assert ev["mem_bytes"] == mem, (ev["mem_bytes"], mem)
    expected_age = uptime() - start_ticks(p.pid) / CLK_TCK
    assert abs(ev["age_seconds"] - expected_age) < 3, (ev["age_seconds"], expected_age)
    assert ev["cpu_pct"] is not None, ev
    end = time.monotonic() + 2 * SAMPLE + 3
    body = rb.get()
    while time.monotonic() < end:
        if (local_item(body, p.pid) or {}).get("pinged_ts") == ev["ts"]:
            break
        time.sleep(0.1)
        body = rb.get()
    marked = local_item(body, p.pid)
    assert marked is not None and marked["pinged_ts"] == ev["ts"], describe_error(body)
    assert all(i.get("pinged_ts") is None for i in body["items"] if i["key"] != key), describe_error(body)


# ---- D40: the alert the owning session gets


def test_d40_the_ping_alert_is_the_text_of_the_event_and_is_logged_as_notified(rb, jobs, mc):
    """D40: a gets one process_ping alert whose text is "The user asks about your process `sleep 600` (pid N, running
    <duration>, <cpu> CPU, <bytes>): it is still running. Decide whether you still need it: if not, stop it; if it should
    keep running, call describe_process with its pid to say what it is and why. No reply needed.", and
    process_ping_notified {ids: ["g1"]} is logged."""
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid, pred=lambda i: i["cpu_pct"] is not None)
    assert it is not None, describe_error(body)
    status, _ = ping(mc, [it["key"]])
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_ping", timeout=10)
    ev = ping_events(mc)[0]
    want = ping_text_of(ev)
    assert len(got) == 1 and want in got[0], (got, want)
    assert [e["ids"] for e in events_of(mc, "process_ping_notified")] == [["g1"]]


def test_d40_a_container_ping_names_the_container_and_says_docker_stop(shared_rb):
    """D40: a ping of a labelled container gives a the alert "The user asks about your container `web-p` (redis:7,
    <duration>, <cpu> CPU, <bytes>): it is still running. Decide whether you still need it: if not, stop it with docker
    stop; if it should keep running, leave it. No reply needed."."""
    rb, docker, mc = shared_rb, shared_rb.docker, shared_rb.mc
    rb.start()
    sid = rb.session("a")
    cid = docker.container("c-ping", name="web-p", image="redis:7", labels={"flotilla.session": "a",
                                                                          "flotilla.id": sid}, mem=1234)
    end = time.monotonic() + 2 * SAMPLE + 3
    body = rb.get()
    while local_container(body, cid) is None and time.monotonic() < end:
        time.sleep(0.1)
        body = rb.get()
    it = local_container(body, cid)
    assert it is not None, describe_error(body)
    prev_alerts = len(alerts_of(mc, "flotilla_a", "process_ping"))
    prev_evs = len(ping_events(mc))
    status, _ = ping(mc, [it["key"]])
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_ping", count=prev_alerts + 1, timeout=10)[prev_alerts:]
    ev = ping_events(mc)[prev_evs]
    assert (ev["kind"], ev["name"], ev["image"], ev["host"]) == ("container", "web-p", "redis:7", None), ev
    assert len(got) == 1 and ping_text_of(ev) in got[0], (got, ping_text_of(ev))


def test_d40_a_remote_process_ping_names_the_host_and_the_describe_call(shared_rb):
    """D40: a ping of a remote job gives a the alert "The user asks about your process `sleep 700` (pid N on
    worker1.remote.example.com, ...): ... call describe_process with its pid and host "worker1.remote.example.com" to say what it is and
    why. No reply needed."."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    sid = rb.session("a")
    rb.record(session=sid)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid, pred=lambda i: i["cpu_pct"] is not None)
    assert it is not None, describe_error(body)
    prev_alerts = len(alerts_of(mc, "flotilla_a", "process_ping"))
    prev_evs = len(ping_events(mc))
    status, _ = ping(mc, [it["key"]])
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_ping", count=prev_alerts + 1, timeout=10)[prev_alerts:]
    ev = ping_events(mc)[prev_evs]
    assert ev["host"] == RAVEN and ev["key"] == it["key"], ev
    want = ping_text_of(ev)
    assert f'call describe_process with its pid and host "{RAVEN}" to say what it is and why.' in want
    assert len(got) == 1 and want in got[0], (got, want)


def test_d40_a_null_cpu_reads_unknown(rb, jobs, mc):
    """D40: a job pinged while its cpu_pct is still null (the first sample, the sample interval long) reads "unknown CPU"."""
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    rb.board.serve_env["FLOTILLA_PROCESSES_SECONDS"] = "30"
    rb.board.restart()
    it, body = wait_local(rb.board, p.pid, within=35)
    assert it is not None and it["cpu_pct"] is None, describe_error(body)
    status, _ = ping(mc, [it["key"]])
    assert status == 200
    got = wait_alerts(mc, "flotilla_a", "process_ping", timeout=10)
    ev = ping_events(mc)[0]
    assert ev["cpu_pct"] is None, ev
    assert len(got) == 1 and "unknown CPU" in got[0] and ping_text_of(ev) in got[0], got


# ---- D41: pings of one session pending at one poll are one alert


def test_d41_pings_of_one_session_pending_at_one_poll_are_one_alert_with_a_line_each_in_order(shared_rb):
    """D41: one request with three keys of a and one of b gives a one alert with three lines, in ping order, and b one
    alert with one line; each ping keeps its own id."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    sid_a = rb.session("a")
    b_name = mc.name()
    sid_b = rb.session(b_name)
    a_jobs = [jobs.start(["sleep", str(700 + i)], env=job_env(mc.home, sid_a, "a")) for i in range(3)]
    b_job = jobs.start(["sleep", "800"], env=job_env(mc.home, sid_b, b_name))
    keys = []
    for p in a_jobs + [b_job]:
        it, body = wait_local(rb.board, p.pid)
        assert it is not None, describe_error(body)
        keys.append(it["key"])
    prev_a = len(alerts_of(mc, "flotilla_a", "process_ping"))
    prev_evs = len(ping_events(mc))
    status, body = ping(mc, keys[:3] + [keys[3]])
    assert status == 200, body
    ids = [r["id"] for r in body["results"]]
    assert all(ids) and len(set(ids)) == 4, body
    wait_alerts(mc, "flotilla_a", "process_ping", count=prev_a + 1, timeout=10)
    wait_alerts(mc, f"flotilla_{b_name}", "process_ping", timeout=10)
    quiet(10)
    got_a = alerts_of(mc, "flotilla_a", "process_ping")[prev_a:]
    got_b = alerts_of(mc, f"flotilla_{b_name}", "process_ping")
    assert len(got_a) == 1, got_a
    assert len(got_b) == 1, got_b
    evs = {e["pid"]: e for e in ping_events(mc)[prev_evs:]}
    texts = [ping_text_of(evs[p.pid]) for p in a_jobs]
    for t in texts:
        assert t in got_a[0], (got_a, t)
    positions = [got_a[0].index(t) for t in texts]
    assert positions == sorted(positions), positions
    assert ping_text_of(evs[b_job.pid]) in got_b[0], got_b


def test_d41_a_stop_and_a_ping_pending_together_are_two_alerts_one_per_kind(rb, jobs, mc):
    """D41: a stop and a ping of jobs of a, both pending while a is stopped, give two alerts after the resume: one
    process_stopped and one process_ping."""
    rb.start()
    sid = rb.session("a")
    to_ping = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    to_stop = jobs.start(["sleep", "601"], env=job_env(mc.home, sid, "a"))
    it_ping, body = wait_local(rb.board, to_ping.pid)
    assert it_ping is not None, describe_error(body)
    it_stop, body = wait_local(rb.board, to_stop.pid)
    assert it_stop is not None, describe_error(body)
    status, _ = post(mc, "/api/sessions/a/stop", {}, timeout=60)
    assert status == 200
    mc.wait_session("a", {"running": False})
    status, _ = ping(mc, [it_ping["key"]])
    assert status == 200
    status, body = post(mc, "/api/processes/stop", {"pid": to_stop.pid, "start": start_ticks(to_stop.pid)}, timeout=20)
    assert status == 200, body
    quiet(10)
    assert alerts_of(mc, "flotilla_a", "process_ping") == [] and alerts_of(mc, "flotilla_a", "process_stopped") == []
    r = cli(mc, "resume", "a", timeout=60)
    assert r.returncode == 0, r.stderr
    mc.wait_session("a", {"running": True, "status": "idle"})
    wait_alerts(mc, "flotilla_a", "process_stopped", timeout=30)
    wait_alerts(mc, "flotilla_a", "process_ping", timeout=30)
    quiet(10)
    assert len(alerts_of(mc, "flotilla_a", "process_stopped")) == 1
    assert len(alerts_of(mc, "flotilla_a", "process_ping")) == 1


def test_d41_pings_of_one_job_pending_while_the_session_cannot_take_alerts_are_one_line_for_the_newest(rb, jobs, mc):
    """D41: two pings of one job, both pending while a is stopped, give one process_ping alert after the resume, with one
    line for that job: the newest ping's text (the older ping is not a second line)."""
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid, pred=lambda i: i["cpu_pct"] is not None)
    assert it is not None and it["cpu_pct"] is not None, describe_error(body)
    rb.board.serve_env["FLOTILLA_PROCESS_PING_SECONDS"] = "1"
    rb.board.restart()
    it, body = wait_local(rb.board, p.pid)
    assert it is not None, describe_error(body)
    status, _ = post(mc, "/api/sessions/a/stop", {}, timeout=60)
    assert status == 200
    mc.wait_session("a", {"running": False})
    status, first = ping(mc, [it["key"]])
    assert first["results"][0]["error"] is None, first
    time.sleep(1.5)
    status, second = ping(mc, [it["key"]])
    assert second["results"][0]["error"] is None, second
    quiet(10)
    assert alerts_of(mc, "flotilla_a", "process_ping") == []
    r = cli(mc, "resume", "a", timeout=60)
    assert r.returncode == 0, r.stderr
    mc.wait_session("a", {"running": True, "status": "idle"})
    wait_alerts(mc, "flotilla_a", "process_ping", timeout=30)
    quiet(10)
    got = alerts_of(mc, "flotilla_a", "process_ping")
    evs = ping_events(mc)
    assert len(evs) == 2 and evs[1]["id"] == second["results"][0]["id"], evs
    assert len(got) == 1, got
    assert got[0].count(f"(pid {p.pid}") == 1, got
    assert ping_text_of(evs[1]) in got[0], (got, ping_text_of(evs[1]))


# ---- D42, P1: the guard against a double tap, 10 s by default (FLOTILLA_PROCESS_PING_SECONDS)


def test_d42_a_second_ping_of_a_key_within_the_default_10_s_guard_is_refused_and_logs_nothing(shared_rb):
    """D42, P1: with the default guard of 10 s, a second ping of the same key replies id null and error "pinged at
    <HH:MM UTC> already; again in <N> s", with the first ping's time and N between 1 and 10; no event is logged."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid)
    assert it is not None, describe_error(body)
    prev_evs = len(ping_events(mc))
    status, first = ping(mc, [it["key"]])
    assert first["results"][0]["error"] is None, first
    status, second = ping(mc, [it["key"]])
    res = second["results"][0]
    assert res["id"] is None, res
    m = re.fullmatch(r"pinged at (\d\d:\d\d) UTC already; again in (\d+) s", res["error"] or "")
    assert m, res
    assert 1 <= int(m.group(2)) <= 10, res
    evs = ping_events(mc)[prev_evs:]
    assert len(evs) == 1, evs
    first_at = parse_ts(evs[0]["ts"])
    assert m.group(1) == first_at.strftime("%H:%M"), (m.group(1), evs[0]["ts"])


def test_p1_after_the_guard_a_second_ping_of_the_same_job_is_accepted_and_delivers_a_new_alert(rb, jobs, mc):
    """P1, P3: with the guard set to 1 s, a second ping of the same job after the guard is accepted (id set, error null),
    logs a second process_ping event, and the agent gets a second process_ping alert with that event's text."""
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid, pred=lambda i: i["cpu_pct"] is not None)
    assert it is not None and it["cpu_pct"] is not None, describe_error(body)
    rb.board.serve_env["FLOTILLA_PROCESS_PING_SECONDS"] = "1"
    rb.board.restart()
    it, body = wait_local(rb.board, p.pid)
    assert it is not None, describe_error(body)
    status, first = ping(mc, [it["key"]])
    assert first["results"][0]["error"] is None, first
    got = wait_alerts(mc, "flotilla_a", "process_ping", timeout=10)
    assert len(got) == 1, got
    time.sleep(1.5)
    status, second = ping(mc, [it["key"]])
    res = second["results"][0]
    assert res["id"] and res["error"] is None, res
    got = wait_alerts(mc, "flotilla_a", "process_ping", count=2, timeout=10)
    evs = ping_events(mc)
    assert len(evs) == 2 and evs[1]["id"] == res["id"], evs
    assert len(got) == 2 and ping_text_of(evs[1]) in got[1], (got, ping_text_of(evs[1]))


def test_p1_with_the_default_guard_a_ping_after_10_s_is_accepted(shared_rb):
    """P1: with no guard set, the default is 10 s: a second ping of the same job 11 s after the first is accepted (id
    set, error null) and logs a second process_ping event."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid)
    assert it is not None, describe_error(body)
    prev_evs = len(ping_events(mc))
    status, first = ping(mc, [it["key"]])
    assert first["results"][0]["error"] is None, first
    time.sleep(11)
    status, second = ping(mc, [it["key"]])
    res = second["results"][0]
    assert res["id"] and res["error"] is None, res
    assert len(ping_events(mc)[prev_evs:]) == 2


def test_d42_the_other_keys_of_a_request_are_still_pinged(shared_rb):
    """D42, P1: in a request with a key pinged within the guard and another key, the other key is pinged; one event."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    sid = rb.session("a")
    p1 = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    p2 = jobs.start(["sleep", "601"], env=job_env(mc.home, sid, "a"))
    it1, body = wait_local(rb.board, p1.pid)
    it2, body = wait_local(rb.board, p2.pid)
    assert it1 is not None and it2 is not None, describe_error(body)
    prev_evs = len(ping_events(mc))
    ping(mc, [it1["key"]])
    status, body = ping(mc, [it1["key"], it2["key"]])
    r1, r2 = body["results"]
    assert r1["id"] is None and (r1["error"] or "").startswith("pinged at "), r1
    assert r2["id"] and r2["error"] is None, r2
    assert len(ping_events(mc)[prev_evs:]) == 2


def test_d42_the_limit_is_read_from_the_fold_so_a_restart_keeps_it(rb, jobs, mc):
    """D42, P1: after a serve restart the guard still holds: the count comes from the logged pings. The guard is set to
    60 s so the restart cannot outlast it."""
    rb.start()
    sid = rb.session("a")
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    it, body = wait_local(rb.board, p.pid)
    assert it is not None, describe_error(body)
    ping(mc, [it["key"]])
    rb.board.serve_env["FLOTILLA_PROCESS_PING_SECONDS"] = "60"
    rb.board.restart()
    it, body = wait_local(rb.board, p.pid)
    assert it is not None, describe_error(body)
    status, body = ping(mc, [it["key"]])
    res = body["results"][0]
    assert res["id"] is None and (res["error"] or "").startswith("pinged at "), res
    assert len(ping_events(mc)) == 1


# ---- D43: the other refusals, and the pingable flag


def test_d43_a_key_not_in_the_last_sample_is_refused_with_no_event(shared_rb):
    """D43: a key that is not in the last sample gives "no such job in the last sample" for that key; no event."""
    rb, mc = shared_rb, shared_rb.mc
    rb.start()
    prev_evs = len(ping_events(mc))
    status, body = ping(mc, ["999999:1"])
    assert status == 200, body
    assert body["results"][0] == {"key": "999999:1", "id": None, "error": "no such job in the last sample"}, body
    assert ping_events(mc)[prev_evs:] == []


def test_d43_a_heavy_process_with_no_flotilla_id_is_no_item_so_its_key_is_refused_as_not_in_the_sample(shared_rb):
    """D43, with D53: a heavy process with no flotilla id is no item, so its key is not in the last sample and is
    refused "no such job in the last sample"; no event."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    rb.session("a")
    busy = jobs.start(BUSY, env=plain_env())
    time.sleep(2 * SAMPLE + 0.3)
    body = rb.get()
    assert local_item(body, busy.pid) is None, describe_error(body)
    key = f"{busy.pid}:{start_ticks(busy.pid)}"
    prev_evs = len(ping_events(mc))
    status, body = ping(mc, [key])
    assert body["results"][0] == {"key": key, "id": None, "error": "no such job in the last sample"}, body
    assert ping_events(mc)[prev_evs:] == []


def test_d43_a_job_of_a_session_not_on_the_board_is_refused_with_no_session_to_tell(shared_rb):
    """D43: a job whose session is not on the board (off_board) is refused "no session to tell"; no event; and the
    item is not pingable."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    p = jobs.start(["sleep", "600"], env=job_env(mc.home, "0000dead", "gone"))
    it, body = wait_local(rb.board, p.pid)
    assert it is not None and it["forgotten"] == "off_board", describe_error(body)
    assert it["pingable"] is False, it
    prev_evs = len(ping_events(mc))
    status, body = ping(mc, [it["key"]])
    assert body["results"][0] == {"key": it["key"], "id": None, "error": "no session to tell"}, body
    assert ping_events(mc)[prev_evs:] == []


def test_d43_pingable_is_true_for_flotilla_jobs_of_a_session_on_the_board_only(shared_rb):
    """D43: pingable is true for a job of a session on the board, and false for a job of no board session; a process
    with no session is no item at all (D53), so it has no pingable value."""
    rb, jobs, mc = shared_rb, shared_rb.jobs, shared_rb.mc
    rb.start()
    sid = rb.session("a")
    mine = jobs.start(["sleep", "600"], env=job_env(mc.home, sid, "a"))
    gone = jobs.start(["sleep", "601"], env=job_env(mc.home, "0000dead", "gone"))
    own = jobs.start(BUSY, env=plain_env())
    items = {}
    for name, p in (("mine", mine), ("gone", gone)):
        it, body = wait_local(rb.board, p.pid, pred=lambda i: i.get("pingable") is not None)
        assert it is not None, describe_error(body)
        items[name] = it
    assert items["mine"]["pingable"] is True, items["mine"]
    assert items["gone"]["pingable"] is False, items["gone"]
    time.sleep(2 * SAMPLE + 0.3)
    assert local_item(rb.get(), own.pid) is None, "a process with no session is an item (D53)"


def test_d43_an_empty_or_over_200_keys_list_is_422(shared_rb):
    """D43: an empty keys list, or one over 200 keys, is a 422."""
    rb, mc = shared_rb, shared_rb.mc
    rb.start()
    prev_evs = len(ping_events(mc))
    assert post(mc, "/api/processes/ping", {"keys": []}, timeout=20)[0] == 422
    assert post(mc, "/api/processes/ping", {"keys": [f"{i}:1" for i in range(201)]}, timeout=20)[0] == 422
    assert ping_events(mc)[prev_evs:] == []
