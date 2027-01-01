"""specs/remote-processes.md, the agent tools and the contract: describe_process with a host (D45), processes() with the
remote entries and the host of each job (D46), and the contract text of prompts/contract-mcp.md (D47).

The tool tests run a real serve with the fake ssh of remote_fixtures; the contract tests read the file.
"""

import time

import pytest
from conftest import REPO, wait_for
from ctl_fixtures import events_of
from mcp_fixtures import connect
from processes_fixtures import board, docker, jobs, plain_env, start_ticks  # noqa: F401
from remote_fixtures import (  # noqa: F401  (rb and ssh are fixtures)
    RAVEN, REMOTE_ENTRY_KEYS, dead_pid, job_env, local_item, remote_entry, remote_item, rb, ssh,
)

CONTRACT = REPO / "prompts" / "contract-mcp.md"


def refusal(client, tool, **args) -> str | None:
    """The text of a tool call that comes back as an error (the refusal), or None when it is not refused."""
    res = client.call_raw(tool, args)
    assert "result" in res, res
    if not res["result"].get("isError"):
        return None
    return "".join(c.get("text", "") for c in res["result"].get("content", []) if c.get("type") == "text")


# ---- D45: describe_process with a host


def test_d45_describe_process_with_a_host_logs_the_summary_and_shows_it_on_the_remote_item(rb, jobs, mc):
    """D45: describe_process(pid, summary, host raven1) replies {pid, host, summary} and logs process_summary with
    session, host, pid, start and summary; within two polls the remote item shows the summary and no_summary is false;
    the local item of the same pid has no summary (the fold keys remote summaries by host)."""
    rb.start()
    sid = rb.session("a")
    rb.record(session=sid)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, body
    client = connect(mc, "a")
    text = "remote redis for the ingest"
    reply = client.call("describe_process", pid=p.pid, summary=text, host=RAVEN)
    assert reply == {"pid": p.pid, "host": RAVEN, "summary": text}, reply
    logged = [e for e in events_of(mc, "process_summary") if e.get("pid") == p.pid]
    assert len(logged) == 1, events_of(mc, "process_summary")
    assert (logged[0]["session"], logged[0]["host"], logged[0]["summary"]) == (sid, RAVEN, text), logged[0]
    assert logged[0]["start"] == start_ticks(p.pid), logged[0]
    it, body = rb.wait_item(p.pid, pred=lambda i: i["summary"] == text)
    assert it is not None and it["no_summary"] is False, body
    local = local_item(body, p.pid)
    assert local is not None and local["summary"] is None, local


def test_d45_refusals_of_describe_process_with_a_host(rb, jobs, mc):
    """D45: refused with isError: "no host <h>" for a host with no polled record; "no process <n> on <h>"; "pid <n> on
    <h> is not one of your jobs" for another session's job and for a process with no FLOTILLA_ID; and an empty summary
    is refused as before."""
    rb.start()
    sid = rb.session("a")
    rb.record(session=sid)
    rb.wait_entry()  # the record is polled within one local sample (D30); the refusals below need the polled host
    client = connect(mc, "a")
    dead = dead_pid()
    assert refusal(client, "describe_process", pid=dead, summary="x", host="box9.remote.example.com") == \
        "no host box9.remote.example.com"
    assert refusal(client, "describe_process", pid=dead, summary="x", host=RAVEN) == f"no process {dead} on {RAVEN}"
    other = jobs.start(["sleep", "720"], env=job_env(mc.home, "0000beef", None))
    plain = jobs.start(["sleep", "721"], env=plain_env())
    for p in (other, plain):
        assert refusal(client, "describe_process", pid=p.pid, summary="x", host=RAVEN) == \
            f"pid {p.pid} on {RAVEN} is not one of your jobs"
    mine = jobs.start(["sleep", "722"], env=job_env(mc.home, sid, "a"))
    assert refusal(client, "describe_process", pid=mine.pid, summary="   ", host=RAVEN) is not None


def test_d45_a_failed_ssh_is_refused_with_its_first_stderr_line(rb, jobs, mc, ssh):
    """D45: when serve's ssh to the host fails, describe_process is refused "ssh to <h> failed: <first stderr line>"."""
    rb.start()
    sid = rb.session("a")
    rb.record(session=sid)
    mine = jobs.start(["sleep", "723"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(mine.pid)
    assert it is not None, body
    ssh.mode(RAVEN, "down")
    client = connect(mc, "a")
    msg = refusal(client, "describe_process", pid=mine.pid, summary="x", host=RAVEN)
    assert msg == f"ssh to {RAVEN} failed: ssh: connect to host {RAVEN} port 255: Connection timed out", msg


def test_d45_describe_process_offers_an_optional_host_string(rb, mc):
    """D45: the describe_process tool takes "host" (a string, optional), and its description says to give host for a
    process on another machine (as the board lists it). The spec puts that sentence in the tool's description; the
    test accepts it on the tool or on the host property."""
    rb.start()
    sid = rb.session("a")
    client = connect(mc, "a")
    tools = mc.sdk_op(client.sid, {"op": "tools"})["result"]["tools"]
    tool = next(t for t in tools if t["name"] == "describe_process")
    schema = tool.get("inputSchema") or tool.get("input_schema") or {}
    prop = schema.get("properties", {}).get("host")
    assert prop is not None, schema
    assert prop.get("type") == "string", prop
    assert "host" not in schema.get("required", []), schema
    sentence = "give host for a process on another machine (as the board lists it)"
    assert sentence in (tool.get("description") or "") or sentence in (prop.get("description") or ""), tool


# ---- D46: processes() keeps its keys and gains remote and host


def test_d46_processes_gains_remote_and_each_job_has_its_host(rb, jobs, mc):
    """D46, with D53 (no top): processes() has exactly sampled_ts, host, jobs and remote; remote entries have the D32
    keys without docker_error, sorted by host; each job has a host key (null for local jobs), so the remote job is in
    jobs with host raven1 and the local one with host null."""
    rb.start()
    sid = rb.session("a")
    rb.record(session=sid)
    p = jobs.start(["sleep", "700"], env=job_env(mc.home, sid, "a"))
    it, body = rb.wait_item(p.pid)
    assert it is not None, body
    assert wait_for(lambda: local_item(mc.get_json("/api/processes"), p.pid) is not None, 10, 0.05)
    client = connect(mc, "a")
    res = client.call("processes")
    assert set(res) == {"sampled_ts", "host", "jobs", "remote"}, res
    assert [e["host"] for e in res["remote"]] == sorted(e["host"] for e in res["remote"]), res["remote"]
    assert remote_entry({"remote": res["remote"]}) is not None, res["remote"]
    for e in res["remote"]:
        assert set(e) == REMOTE_ENTRY_KEYS - {"docker_error"}, e
    assert all("host" in j for j in res["jobs"]), res["jobs"]
    mine = [j for j in res["jobs"] if j["pid"] == p.pid]
    expected_keys = {i["host"]: i["key"] for i in mc.get_json("/api/processes")["items"] if i["pid"] == p.pid}
    assert set(expected_keys) == {None, RAVEN}, expected_keys
    assert {j["host"]: j["key"] for j in mine} == expected_keys, mine


# ---- D47: the contract text


DESCRIBE_BULLET = ("* `describe_process(pid, summary, host)`: say in one line what a process of yours is and why it "
                   "runs; it shows on the board next to the process. Give `host` for a process on another machine.")
PING_BULLET = ('* `<flotilla-alert kind="process_ping">`: your user asks about a process or container of yours that is '
               "still running. Stop it if you no longer need it; if it should keep running, call `describe_process` "
               "on it. No reply needed.")
SSH_BULLET = ("* On remote hosts matching `FLOTILLA_SSH_HOSTS`, the `ssh` on your PATH tags the remote command, so its "
              "processes show on the board as yours and carry `FLOTILLA_NAME` and `FLOTILLA_ID`. A `docker run` "
              "written in the command, or in a bash script it runs, gets the labels; under `nohup` or `setsid`, give "
              "`--name` or the labels yourself. Run `/usr/bin/ssh` only when the tagging breaks a command (a remote "
              "shell that is not sh or bash, a forced command).")


def contract_bullets(heading):
    """The bullets of one "## " section of the contract, each with its continuation lines joined by one space."""
    lines = CONTRACT.read_text().splitlines()
    start_at = lines.index(heading)
    end = next((k for k in range(start_at + 1, len(lines)) if lines[k].startswith("## ")), len(lines))
    bullets: list[str] = []
    for ln in lines[start_at + 1:end]:
        if ln.startswith("* "):
            bullets.append(ln)
        elif ln.startswith("  ") and bullets and ln.strip():
            bullets[-1] += " " + ln.strip()
    return bullets


def index_of(bullets, prefix):
    found = [i for i, b in enumerate(bullets) if b.startswith(prefix)]
    assert len(found) == 1, (prefix, found, bullets)
    return found[0]


def test_d47_the_tools_section_has_the_describe_bullet_with_the_host_argument():
    """D47: in "The tools", describe_process(pid, summary, host) has the new text, and the old describe_process(pid,
    summary) bullet is gone."""
    bullets = contract_bullets("## The tools")
    assert DESCRIBE_BULLET in bullets, bullets
    assert not [b for b in bullets if b.startswith("* `describe_process(pid, summary)`")], bullets


def test_d47_what_reaches_you_has_the_process_ping_alert_after_process_stopped():
    """D47: in "What reaches you", the process_ping alert bullet follows the process_stopped bullet, with the exact text."""
    bullets = contract_bullets("## What reaches you")
    at = index_of(bullets, '* `<flotilla-alert kind="process_stopped">`')
    assert bullets[at + 1] == PING_BULLET, bullets


def test_d47_detached_runs_has_the_ssh_bullet_after_the_docker_line():
    """D47: in "Detached runs", the ssh tagging bullet follows the docker label bullet, with the exact text."""
    bullets = contract_bullets("## Detached runs")
    at = index_of(bullets, "* Start docker containers with `--label flotilla.session=$FLOTILLA_NAME")
    assert len(bullets) > at + 1 and bullets[at + 1] == SSH_BULLET, bullets
