"""Regression coverage for compaction handoffs and measurements."""

import json
import re

import pytest
from board_fixtures import assistant, text
from conftest import wait_for
from ctl_fixtures import events_of, post, start
from inproc_fixtures import inproc as inproc  # noqa: PLC0414
from sdk_fixtures import inbox, sdk_new, wait_inbox
from sdk_fixtures import sdk as sdk  # noqa: PLC0414
from test_alert_fixes import make_server
from test_codex_driver import board as board  # noqa: PLC0414
from test_handoff_packet import _add_session_with_dir, _git, _init_git_repo
from test_safe_clear import clear
from test_safe_clear_compact import (
    attempts,
    board_limit,
    new_conversation,
    report_context,
    setup_compact,
)
from test_starred import track_run
from test_switch_recovery import _in_background, _kill_serve

from flotilla.lifecycle import compaction_events, snapshots
from flotilla.lifecycle.chat import ChatReader

DONE = (
    "1. Task: Ship the patch\n2. Decisions: none\n3. State: Shipped and verified.\n"
    "4. In flight: none\n5. Owed to peers: none\n6. Read for detail: none\n"
    "7. Next step: The user's last request is fully done."
)
TS = "2026-03-04T10:00:00.000Z"


def test_handoff_distinguishes_helper_from_source():
    """D1/D8: Identify the real user request, exclude helper restrictions and solicit an explicit finish."""
    prompt = snapshots.HANDOFF_REQUEST.lower()
    sections = re.split(r"(?m)^\d\. ", prompt)
    assert len(sections) == 8
    for section in (sections[1], sections[7]):
        assert "user" in section and re.search("before|preceding|prior to", section)
    assert all(
        term in prompt for term in ("read-only", "network", "mcp", "tools", "tokens")
    )
    assert "fully done" in sections[7]


@pytest.mark.parametrize(
    "old,new",
    [
        ("fully done.", "probably done."),
        ("The user's last request is fully done.", "Run tests"),
        ("In flight: none", "In flight: restart job r1"),
        ("Owed to peers: none", "Owed to peers: answer m1"),
        ("Shipped and verified.", "Pending: run tests"),
        ("Shipped and verified.", "Interrupted during deployment."),
        ("Ship the patch", "The user's last request is fully done."),
    ],
)
def test_auto_continue_if_uncertain(tmp_path, old, new):
    """D9: Continue unfinished, interrupted or ambiguous work despite a completion sentence."""
    handoff = DONE.replace(old, new)
    if old == "Ship the patch":
        handoff = handoff.split("7. Next step:")[0] + "7. Next step: Run tests"
    opening = snapshots.handoff_input(handoff, None, automatic=True, snapshot=tmp_path)
    assert opening.endswith(snapshots.HANDOFF_CONTINUE)


def test_finished_automatic_compact_waits(sdk):
    """D8: A completed idle automatic compact must wait without using tools."""
    w = setup_compact(sdk, text=DONE)
    report_context(w, 43210)
    assert board_limit(sdk, 1)[0] == 200
    [opening] = wait_inbox(sdk, new_conversation(w), 1)
    assert snapshots.HANDOFF_CONTINUE not in opening
    ending = opening.split("</flotilla-state-packet>")[-1].lower()
    assert "wait" in ending and "tool" in ending


def test_packet_filters_runs_and_inbox(inproc, tmp_path):
    """D3: Include only this checkout, this session's active runs and incoming open requests."""
    inproc.start_server()
    repo = _init_git_repo(tmp_path / "repo")
    _git(repo, "switch", "-c", "topic")
    (repo / "change.txt").write_text("dirty\n")
    server = inproc._server
    for n, owner in enumerate(("worker", "peer"), 1):
        stable = _add_session_with_dir(inproc, owner, repo)
        track_run(
            server, TS, f"r{n}", stable, f"job-{n}", tmp_path / f"{n}.log", 1000 + n
        )
    for mid, sender, target, kind, body, reply in [
        ("m1", "peer", "worker", "ask", "Confirm release", None),
        ("m2", "worker", "peer", "ask", "Outbound request", None),
        ("m3", "peer", "worker", "ask", "Closed question", None),
        ("m4", "worker", "peer", "answer", "Resolved", "m3"),
    ]:
        server.log.append(
            {
                "type": "message",
                "id": mid,
                "from": sender,
                "to": target,
                "kind": kind,
                "text": body,
                "re": reply,
                "card": None,
                "via": "flotilla",
            }
        )
    packet = inproc.get_json("/api/sessions/worker/handoff-packet")
    assert [row["id"] for row in packet.get("runs", [])] == ["r1"]
    assert [row["id"] for row in packet.get("inbox", [])] == ["m1"]
    formatted = packet["formatted"]
    for token in (
        "topic",
        _git(repo, "rev-parse", "HEAD")[:7],
        "change.txt",
        "r1",
        "m1",
        "peer",
        "Confirm release",
    ):
        assert token in formatted
    for excluded in ("job-2", "Outbound request", "Closed question"):
        assert excluded not in formatted


def sample(used):
    """Build normalized assistant usage with deliberately unrelated cumulative counts."""
    return assistant(
        TS,
        f"msg-{used}",
        [text("ok")],
        {
            "context": {"used": used, "window": 300000},
            "input_tokens": 987654,
            "output_tokens": 123,
        },
    )


def boundary(**metadata):
    """Return one normalized auto boundary."""
    return {
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": TS,
        "compactMetadata": {"trigger": "auto", **metadata},
    }


def test_adjacent_boundaries_and_provider_zeroes():
    """D11/D12: Never measure across boundaries or overwrite provider zeroes."""
    reader = ChatReader()
    for record in [
        boundary(),
        sample(244839),
        boundary(),
        boundary(),
        sample(55756),
        boundary(preTokens=0, postTokens=0, durationMs=0),
        sample(60000),
    ]:
        reader.add(record)
    assert [
        (i["pre_tokens"], i["post_tokens"], i["duration_ms"])
        for i in reader.items
        if i["kind"] == "compaction"
    ] == [
        (None, 244839, None),
        (244839, None, None),
        (None, 55756, None),
        (0, 0, 0),
    ]


def test_incremental_codex_compaction(board):
    """D10/D11/D12: Enrich one native boundary on the first later usage in chat and history."""
    name, sid = sdk_new(board, "--driver", "codex", name="worker")
    path = board.state / "codex" / f"{sid}.jsonl"
    url = f"/api/sessions/{name}"
    expected = {
        "ts": TS,
        "trigger": "auto",
        "auto": True,
        "duration_ms": None,
        "pre_tokens": 244839,
        "post_tokens": None,
    }
    for batch, after in [
        ([sample(100), sample(244839), boundary()], None),
        (
            [
                {
                    "type": "user",
                    "timestamp": TS,
                    "message": {"role": "user", "content": "6000"},
                },
                sample(55756),
                sample(60000),
            ],
            55756,
        ),
    ]:
        with path.open("a") as out:
            out.writelines(json.dumps(record) + "\n" for record in batch)
        expected["post_tokens"] = after
        assert wait_for(
            lambda: board.get_json(url + "/compactions") == [expected], 5
        ), board.get_json(url + "/compactions")
        items = board.get_json(url + "/chat")["items"]
        assert [i for i in items if i["kind"] == "compaction"] == [
            {"kind": "compaction", **expected, "summary": None}
        ]


def test_replay_enriches_native_history_once(tmp_path):
    """D11: Complete a recorded boundary in place and avoid repeating the same update."""
    server, stable = make_server(tmp_path)
    item = {
        "ts": TS,
        "trigger": "auto",
        "auto": True,
        "pre_tokens": None,
        "post_tokens": None,
        "duration_ms": None,
    }
    compaction_events.record_native(server, "w1", "native", [item.copy()])
    item.update(pre_tokens=244839, post_tokens=55756)
    compaction_events.record_native(server, "w1", "native", [item.copy()])
    assert compaction_events.history(server.log.board, stable) == [item]
    count = len(server.log.events)
    compaction_events.record_native(server, "w1", "native", [item.copy()])
    assert len(server.log.events) == count


def test_handoff_crash_restores_queued_inputs(sdk):
    """D4/D5: Restore A with its settings and deliver queued input exactly once across two restarts."""
    w = setup_compact(sdk, "hold", FLOTILLA_HANDOFF_SECONDS="15")
    before = w.session()
    thread, _ = _in_background(lambda: clear(sdk, w.name, {"compact": True}))
    assert wait_for(lambda: attempts(sdk), 15)
    for body in ("first queued", "second queued"):
        assert post(sdk, "/api/sessions/worker/send", {"text": body})[0] == 200
    _kill_serve(sdk)
    thread.join(timeout=5)
    for restart in range(2):
        if restart:
            sdk.stop_server()
        start(sdk)
        wanted = {
            k: before[k] for k in ("session_id", "driver", "model", "effort", "running")
        }
        actual = sdk.wait_session(w.name, wanted, timeout=15)
        assert {k: actual[k] for k in wanted} == wanted
        assert wait_for(
            lambda: inbox(sdk, w.s1) == ["first queued", "second queued"], 10
        )
        assert not sdk.wait_session(w.name, {"status": "idle"}).get("lifecycle_action")
        assert events_of(sdk, "session_compaction") == []


@pytest.mark.parametrize("automatic", [False, True])
def test_safe_first_context_survives_replay(inproc, tmp_path, automatic):
    """D13: Preserve the first context of B, time and trigger when replaying a Safe boundary."""
    inproc.start_server()
    stable = _add_session_with_dir(inproc, "worker", tmp_path, driver="codex", model="")
    server = inproc._server
    sid = server.log.board["sessions"]["worker"]["session_id"]
    compaction_events.record_safe(server, "worker", sid, automatic, 244839)
    [event] = [e for e in server.log.events if e["type"] == "session_compaction"]
    assert event["index"] == -1
    expected = {
        "ts": event["ts"],
        "trigger": "auto" if automatic else "manual",
        "auto": automatic,
        "pre_tokens": 244839,
        "post_tokens": None,
        "duration_ms": None,
    }
    assert compaction_events.history(server.log.board, stable) == [expected]
    path = inproc.state / "codex" / f"{sid}.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "".join(
            json.dumps({**sample(n), "sessionId": sid}) + "\n" for n in (55756, 60000)
        )
    )
    expected["post_tokens"] = 55756
    for replay in range(2):
        if replay:
            inproc.stop_server()
            inproc.start_server()
        assert wait_for(
            lambda: inproc.get_json("/api/sessions/worker/compactions") == [expected], 4
        )
        assert compaction_events.safe_item(inproc._server.log.board, sid) == {
            **expected,
            "kind": "compaction",
            "summary": None,
        }


@pytest.mark.parametrize("mode", ["compact", "switch", "empty", "tool"])
def test_antigravity_private_handoff(sdk, mode):
    """D14/D15: Resume only the native clone, with no MCP, and remove it even on failure."""
    from acp_fake import acp_config, acp_inbox, acp_requests, install_acp_fake
    from test_safe_clear_agy import (
        make_agy_session,
        read_summary_rows,
        seed_agy_artifacts,
    )

    install_acp_fake(sdk)
    home = sdk.base / "agy_home"
    home.mkdir()
    start(sdk, FLOTILLA_AGY_HOME=str(home), FLOTILLA_HANDOFF_SECONDS="5")
    name, sid, stable, original = make_agy_session(sdk, "worker")
    assert post(sdk, "/api/sessions/worker/send", {"text": "Ship the patch"})[0] == 200
    assert wait_for(lambda: acp_inbox(sdk, sid) == ["Ship the patch"], 10)
    assert sdk.wait_session(name, {"status": "idle"})["status"] == "idle"
    seed_agy_artifacts(home, original)
    native = home / "conversations" / f"{original}.db"
    before = native.read_bytes()
    summaries = read_summary_rows(home / "conversation_summaries.db")
    response = {"empty": "", "tool": "[tool_hold]"}.get(mode, "A private handoff")
    acp_config(sdk, prompt_replies={"1": response})
    if mode == "switch":
        status, body = post(
            sdk, "/api/sessions/worker/switch-agent", {"driver": "claude"}, timeout=60
        )
    else:
        status, body = clear(sdk, name, {"compact": True, "prompt": "Continue now"})
    assert status == 200, body
    after = sdk.board()["sessions"][name]
    clones = [
        p
        for p in (sdk.out / "acp").iterdir()
        if p.is_dir()
        and p.name != original
        and acp_requests(sdk, p.name, "session/resume")
    ]
    assert len(clones) == 1, clones
    clone = clones[0]
    assert not json.loads((clone / "mcp_servers.json").read_text())
    assert "handoff" in (clone / "inbox.jsonl").read_text().lower()
    assert acp_inbox(sdk, sid) == ["Ship the patch"]
    assert native.read_bytes() == before
    assert read_summary_rows(home / "conversation_summaries.db") == summaries
    assert not (home / "conversations" / f"{clone.name}.db").exists()
    assert not (home / "brain" / clone.name).exists()
    assert {p.stem for p in (sdk.state / "antigravity").glob("*.json*")} <= {
        sid,
        after["session_id"],
    }
    [snapshot] = (sdk.state / "snapshots" / stable).glob("v1-*")
    assert (snapshot / "agy" / f"{original}.db").is_file()
    if mode in {"empty", "tool"}:
        assert after["compact"] == "missing"
        assert not (snapshot / "handoff.md").exists()
        assert wait_for(
            lambda: acp_inbox(sdk, after["session_id"]) == ["Continue now"], 10
        )
    else:
        assert (
            (snapshot / "handoff.md")
            .read_text()
            .startswith(response + "\n\n<flotilla-state-packet>")
        )
        if mode == "switch":
            [opening] = wait_inbox(sdk, after["session_id"], 1)
        else:
            [opening] = wait_for(lambda: acp_inbox(sdk, after["session_id"]), 10)
        assert f"<flotilla-handoff>\n{response}\n</flotilla-handoff>" in opening


def test_failed_replacement_after_restart_resumes_source(sdk):
    """D4/D6: A failed B during serve downtime rolls back to A with outstanding inputs."""
    w = setup_compact(sdk, FLOTILLA_START_SECONDS="15")
    gate = sdk.out / "pause_fresh_sdk"
    gate.touch()
    (sdk.out / "fail_fresh_sdk").touch()
    thread, _ = _in_background(lambda: clear(sdk, w.name, {"compact": True}))
    try:
        assert wait_for((sdk.out / "fresh_starting").exists, 15)
        for body in ("first queued", "second queued"):
            assert post(sdk, "/api/sessions/worker/send", {"text": body})[0] == 200
        _kill_serve(sdk)
        thread.join(timeout=5)
    finally:
        gate.unlink(missing_ok=True)
    start(sdk)
    wanted = {"running": True, "session_id": w.s1, "status": "idle"}
    actual = sdk.wait_session(w.name, wanted, timeout=25)
    assert {k: actual[k] for k in wanted} == wanted
    assert wait_for(lambda: inbox(sdk, w.s1) == ["first queued", "second queued"], 15)
    assert events_of(sdk, "session_compaction") == []
