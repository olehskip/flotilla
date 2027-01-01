"""Tests for Wave 3 Part 3 (D11 to D14): Verified State Packet, 4-way OpenCode handoff, and handoff UI."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from conftest import FAILING_START_SECONDS, REPO, needs_screen, wait_for
from ctl_fixtures import cli, events_of, post, start
from hypothesis import given, strategies as st
from inproc_fixtures import inproc  # noqa: F401
from node_runner import run_node_eval
from opencode_fake import install_opencode_fake, read_wire
from sdk_fixtures import sdk, sdk_new, wait_inbox
from test_driver_contract import DRIVERS, parts
from test_switch_agent import HANDOFF, OLD_PROMPT, SUMMARY, chat_texts, session_with_history, switch_board  # noqa: F401

from flotilla.lifecycle import handoff_packet, snapshots
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.opencode import OpenCodeDriver

FRONTEND = REPO / "frontend"
SRC = FRONTEND / "src"

needs_node = pytest.mark.skipif(
    not shutil.which("node") or not (FRONTEND / "node_modules" / "typescript").exists(),
    reason="node or frontend/node_modules/typescript not available",
)


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    res = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_git_repo(repo_dir: Path, *, commit: bool = True) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-q", "-b", "main")
    (repo_dir / "README.md").write_text("line 1\nline 2\n")
    if commit:
        _git(repo_dir, "add", "README.md")
        _git(repo_dir, "commit", "-q", "-m", "initial commit")
    return repo_dir


def _add_session_with_dir(inproc, name: str, directory: Path, *, driver: str = "claude", model: str = "claude-opus-5-5") -> str:
    sid = uuid.uuid4().hex
    inproc._server.log.append(
        {
            "type": "session_new",
            "name": name,
            "id": sid,
            "agent": driver,
            "driver": driver,
            "screen": f"flotilla_{name}",
            "dir": str(directory),
            "session_id": str(uuid.uuid4()),
            "kind": "sdk",
        }
    )
    if model:
        inproc._server.log.append({"type": "session_model", "name": name, "model": model})
    return sid


def _opencode_prompts(wire: Path) -> list[str]:
    return [
        "".join(part["text"] for part in entry["params"]["prompt"] if part["type"] == "text")
        for entry in read_wire(wire)
        if entry.get("method") == "session/prompt"
    ]


# ---- D11: Deterministic Verified State Packet compiler & preview API


def test_d11_compile_state_packet_and_preview_api_full_git_board_state(inproc, tmp_path):
    """D11: compile_state_packet and GET /api/sessions/{name}/handoff-packet collect git, cards, notes, starred files, workspaces, recent handoff, and deterministic formatted Markdown."""
    inproc.start_server()
    repo = _init_git_repo(tmp_path / "repo")
    (repo / "README.md").write_text("line 1\nline 2\nline 3\n")
    (repo / "untracked.txt").write_text("new file\n")

    aid = _add_session_with_dir(inproc, "alpha", repo)
    bid = _add_session_with_dir(inproc, "beta", tmp_path / "other")
    assert post(inproc, "/api/sessions/alpha/summary", {"text": "Owns backend ops"})[0] == 200

    # Cards: 2 open/doing/blocked for alpha (check id sort), 1 done for alpha (excluded), 1 assigned to beta (excluded)
    assert post(inproc, "/api/cards", {"title": "Implement packet", "spec": "specs/w3.md"}) == (200, {"id": "c1"})
    assert post(inproc, "/api/cards", {"title": "Finished card"}) == (200, {"id": "c2"})
    assert post(inproc, "/api/cards", {"title": "Blocked check"}) == (200, {"id": "c3"})
    assert post(inproc, "/api/cards", {"title": "Beta card"}) == (200, {"id": "c4"})
    for mid, sender, recipient, kind, card_id in (
        ("m1", "manager", "alpha", "task", "c1"),
        ("m2", "alpha", "manager", "ack", "c1"),
        ("m3", "manager", "alpha", "task", "c2"),
        ("m4", "alpha", "manager", "done", "c2"),
        ("m5", "manager", "alpha", "task", "c3"),
        ("m6", "alpha", "manager", "blocked", "c3"),
        ("m7", "manager", "beta", "task", "c4"),
    ):
        inproc._server.log.append(
            {
                "type": "message",
                "id": mid,
                "from": sender,
                "to": recipient,
                "kind": kind,
                "card": card_id,
                "text": f"{kind} {card_id}",
                "via": "flotilla",
            }
        )
    assert [(c["id"], c["owner"], c["state"], c["spec"]) for c in inproc.get_json("/api/cards")] == [
        ("c1", "alpha", "doing", "specs/w3.md"),
        ("c2", "alpha", "done", None),
        ("c3", "alpha", "blocked", None),
        ("c4", "beta", "assigned", None),
    ]

    # Notes: 1 unchecked (included), 1 checked (excluded)
    assert post(inproc, "/api/notes", {"session": "alpha", "text": "Verify WAL mode"}) == (200, {"id": "n1"})
    assert post(inproc, "/api/notes", {"session": "alpha", "text": "Already done"}) == (200, {"id": "n2"})
    assert post(inproc, "/api/notes/n2", {"done": True})[0] == 200

    # Starred files + workspace with shared fact and sibling starred file
    inproc._server.log.append({"type": "session_file_star", "session": aid, "kind": "path", "value": "specs/w3.md", "starred": True})
    inproc._server.log.append({"type": "session_file_star", "session": bid, "kind": "abs", "value": "/shared/db.sql", "starred": True})
    assert post(inproc, "/api/workspaces", {"name": "Backend"}) == (200, {"id": "w1"})
    assert post(inproc, "/api/workspaces/w1", {"sessions": ["alpha", "beta"]})[0] == 200
    assert post(inproc, "/api/workspaces/w1/facts", {"text": "SQLite uses WAL", "source": "flotilla/log.py:114"})[0] == 200

    # Seed a stored snapshot handoff (> 600 chars) to verify excerpt truncation
    snap_dir = inproc.state / "snapshots" / aid / "v1-20261225-100000"
    snap_dir.mkdir(parents=True)
    long_handoff = "H" * 750
    (snap_dir / "handoff.md").write_text(long_handoff)
    (snap_dir / "meta.json").write_text(
        json.dumps({"version": "v1", "ts": "2026-12-25T10:00:00.000Z", "driver": "claude"})
    )

    events_before = len(inproc.events())
    status, _, raw = inproc.http("/api/sessions/alpha/handoff-packet")
    assert status == 200, raw
    packet = json.loads(raw)
    assert len(inproc.events()) == events_before, "GET handoff-packet must not mutate state"

    # Unknown session -> 404
    assert inproc.http("/api/sessions/nosuch/handoff-packet")[0] == 404

    assert packet["session"] == {
        "name": "alpha",
        "driver": "claude",
        "model": "claude-opus-5-5",
        "dir": str(repo),
        "summary": "Owns backend ops",
    }
    git_info = packet["git"]
    assert git_info is not None
    assert Path(git_info["repo_root"]).resolve() == repo.resolve()
    assert git_info["branch"] == "main"
    assert git_info["is_worktree"] is False
    assert git_info["head"] is not None and "initial commit" in git_info["head"]
    assert any("README.md" in line for line in git_info["status"]), git_info["status"]
    assert any("untracked.txt" in line for line in git_info["status"]), git_info["status"]
    assert git_info["status_truncated"] == 0
    assert "README.md" in git_info["diff_stat"]

    assert packet["cards"] == [
        {"id": "c1", "title": "Implement packet", "state": "doing", "spec": "specs/w3.md"},
        {"id": "c3", "title": "Blocked check", "state": "blocked", "spec": None},
    ]
    assert packet["notes"] == [{"id": "n1", "text": "Verify WAL mode"}]
    assert packet["starred_files"] == [{"kind": "path", "value": "specs/w3.md"}]
    assert len(packet["workspaces"]) == 1
    ws = packet["workspaces"][0]
    assert (ws["id"], ws["name"]) == ("w1", "Backend")
    assert [f["text"] for f in ws["facts"]] == ["SQLite uses WAL"]
    assert ws["starred_files"] == [
        {"kind": "path", "value": "specs/w3.md", "sessions": ["alpha"]},
        {"kind": "abs", "value": "/shared/db.sql", "sessions": ["beta"]},
    ]
    assert packet["recent_handoff"] is not None
    assert packet["recent_handoff"]["version"] == "v1"
    assert len(packet["recent_handoff"]["excerpt"]) <= 600
    assert packet["recent_handoff"]["excerpt"] == "H" * 600

    formatted = packet["formatted"]
    assert formatted == handoff_packet.format_state_packet(packet)
    for needle in (
        "main",
        "README.md",
        "Implement packet",
        "Verify WAL mode",
        "specs/w3.md",
        "SQLite uses WAL",
        "/shared/db.sql",
    ):
        assert needle in formatted, (needle, formatted)


def test_d11_git_edge_cases_worktree_detached_unborn_missing_and_truncation(inproc, tmp_path):
    """D11: git inspection handles worktrees, detached HEAD, unborn repo, >40 dirty files truncation, and missing/non-git dirs."""
    inproc.start_server()

    # 1. Non-git dir & missing dir -> git is None
    plain = tmp_path / "plain"
    plain.mkdir()
    _add_session_with_dir(inproc, "plain_s", plain)
    _add_session_with_dir(inproc, "missing_s", tmp_path / "does-not-exist")
    p_plain = asyncio.run(handoff_packet.compile_state_packet(inproc._server, "plain_s"))
    p_missing = asyncio.run(handoff_packet.compile_state_packet(inproc._server, "missing_s"))
    assert p_plain["git"] is None
    assert p_missing["git"] is None

    # 2. Unborn repo -> head is None, diff_stat does not fail
    unborn = _init_git_repo(tmp_path / "unborn", commit=False)
    _add_session_with_dir(inproc, "unborn_s", unborn)
    p_unborn = asyncio.run(handoff_packet.compile_state_packet(inproc._server, "unborn_s"))
    assert p_unborn["git"] is not None
    assert p_unborn["git"]["head"] is None

    # 3. Detached HEAD + >40 dirty files truncation
    main_repo = _init_git_repo(tmp_path / "main_repo")
    sha = _git(main_repo, "rev-parse", "HEAD")
    _git(main_repo, "checkout", "-q", "--detach", sha)
    for i in range(45):
        (main_repo / f"dirty_{i:02d}.txt").write_text(f"{i}\n")
    _add_session_with_dir(inproc, "detached_s", main_repo)
    p_det = asyncio.run(handoff_packet.compile_state_packet(inproc._server, "detached_s"))
    assert p_det["git"]["branch"] == "HEAD (detached)"
    assert len(p_det["git"]["status"]) == 40
    assert p_det["git"]["status_truncated"] == 5

    # 4. Linked worktree -> is_worktree is True
    wt_dir = tmp_path / "linked_wt"
    _git(main_repo, "worktree", "add", "-q", "-b", "feat/wt", str(wt_dir), sha)
    _add_session_with_dir(inproc, "wt_s", wt_dir)
    p_wt = asyncio.run(handoff_packet.compile_state_packet(inproc._server, "wt_s"))
    assert p_wt["git"]["is_worktree"] is True
    assert p_wt["git"]["branch"] == "feat/wt"


@given(
    has_git=st.booleans(),
    branch=st.one_of(st.none(), st.text(min_size=0, max_size=30)),
    is_worktree=st.booleans(),
    status_lines=st.lists(st.text(min_size=0, max_size=40), max_size=5),
    cards=st.lists(
        st.fixed_dictionaries(
            {
                "id": st.text(min_size=1, max_size=8),
                "title": st.text(min_size=0, max_size=40),
                "state": st.sampled_from(["open", "doing", "blocked"]),
                "spec": st.one_of(st.none(), st.text(min_size=0, max_size=30)),
            }
        ),
        max_size=4,
    ),
    notes=st.lists(
        st.fixed_dictionaries({"id": st.text(min_size=1, max_size=8), "text": st.text(min_size=0, max_size=40)}),
        max_size=4,
    ),
    include_session=st.booleans(),
    include_recent=st.booleans(),
)
def test_d11_format_state_packet_deterministic_and_partial_resilient_property(
    has_git, branch, is_worktree, status_lines, cards, notes, include_session, include_recent
):
    """D11: format_state_packet is byte-identical across repeated calls and never raises on empty/partial packets."""
    packet: dict = {}
    if include_session:
        packet["session"] = {"name": "s1", "driver": "claude", "model": None, "dir": "/tmp/x", "summary": ""}
    if has_git:
        packet["git"] = {
            "repo_root": "/tmp/x",
            "branch": branch,
            "head": None,
            "is_worktree": is_worktree,
            "status": status_lines,
            "status_truncated": 0,
            "diff_stat": "",
        }
    else:
        packet["git"] = None
    packet["cards"] = cards
    packet["tasks"] = []
    packet["notes"] = notes
    packet["starred_files"] = []
    packet["workspaces"] = []
    packet["recent_handoff"] = {"version": "v1", "ts": None, "excerpt": ""} if include_recent else None

    first = handoff_packet.format_state_packet(packet)
    second = handoff_packet.format_state_packet(packet)
    assert isinstance(first, str)
    assert first == second
    assert handoff_packet.format_state_packet({}) == handoff_packet.format_state_packet({})


# ---- D12: Verified State Packet embedded in switch_agent handoff


def test_d12_handoff_input_byte_identical_when_none_and_embeds_state_packet(tmp_path):
    """D12: handoff_input is byte-identical when state_packet is None/blank and embeds <flotilla-state-packet> between handoff and snapshot when present."""
    snap = tmp_path / "v1-snap"
    legacy_clear = snapshots.handoff_input("summary text", None, automatic=False, snapshot=snap, switching=False)
    assert snapshots.handoff_input("summary text", None, automatic=False, snapshot=snap, switching=False, state_packet=None) == legacy_clear
    assert snapshots.handoff_input("summary text", None, automatic=False, snapshot=snap, switching=False, state_packet="") == legacy_clear
    assert snapshots.handoff_input("summary text", None, automatic=False, snapshot=snap, switching=False, state_packet="  \n ") == legacy_clear
    assert "<flotilla-state-packet>" not in legacy_clear

    legacy_switch = snapshots.handoff_input("summary text", "continue", automatic=False, snapshot=snap, switching=True)
    with_packet = snapshots.handoff_input(
        "summary text",
        "continue",
        automatic=False,
        snapshot=snap,
        switching=True,
        state_packet="## Git\n- Branch: main",
    )
    handoff_block = "<flotilla-handoff>\nsummary text\n</flotilla-handoff>"
    packet_block = "<flotilla-state-packet>\n## Git\n- Branch: main\n</flotilla-state-packet>"
    snap_line = snapshots.HANDOFF_SNAPSHOT.format(snapshot=snap)
    assert f"{handoff_block}\n\n{packet_block}\n\n{snap_line}" in with_packet
    assert with_packet.replace(f"\n\n{packet_block}", "") == legacy_switch


@needs_screen
def test_d12_switch_stores_state_packet_and_opt_out_omits_it(switch_board):
    """D12: default switch_agent stores <flotilla-state-packet> in snapshot handoff.md; include_state_packet=False and CLI --no-state-packet omit it."""
    board = switch_board
    name, old_sid, before = session_with_history(board, "claude")
    assert wait_for(lambda: f"ack: {OLD_PROMPT}" in chat_texts(board, name), timeout=15)

    # 1. Switch with include_state_packet=False -> legacy opening without <flotilla-state-packet>
    status, body = post(
        board,
        f"/api/sessions/{name}/switch-agent",
        {"driver": "antigravity", "include_state_packet": False},
        timeout=120,
    )
    assert status == 200, body
    switched = board.wait_session(name, {"driver": "antigravity", "running": True})
    target_sid = switched["session_id"]
    target = DRIVERS["antigravity"]
    received = wait_for(lambda: target.received(board, target_sid), timeout=20)
    assert received
    opening_no_pkt = "".join(parts(received[0])[0])
    assert "<flotilla-handoff>" in opening_no_pkt
    assert "<flotilla-state-packet>" not in opening_no_pkt
    saved_v1 = board.get_json(f"/api/sessions/{name}/snapshots/{body['snapshot']}/handoff")["text"]
    assert "<flotilla-state-packet>" not in saved_v1

    # 2. Switch back to claude with default include_state_packet=True (and also test CLI --no-state-packet)
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"
    status2, body2 = post(
        board,
        f"/api/sessions/{name}/switch-agent",
        {"driver": "claude"},
        timeout=120,
    )
    assert status2 == 200, body2
    switched2 = board.wait_session(name, {"driver": "claude", "running": True})
    claude_sid = switched2["session_id"]
    [claude_opening] = wait_inbox(board, claude_sid, 1, timeout=15)
    assert "<flotilla-handoff>" in claude_opening
    assert "<flotilla-state-packet>" in claude_opening
    assert "Keep the CSV fixture." in claude_opening

    # 3. Switch from claude to codex with default include_state_packet=True -> snapshot handoff.md contains both
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"
    status3, body3 = post(
        board,
        f"/api/sessions/{name}/switch-agent",
        {"driver": "codex"},
        timeout=120,
    )
    assert status3 == 200, body3
    saved_v2 = board.get_json(f"/api/sessions/{name}/snapshots/{body3['snapshot']}/handoff")["text"]
    assert "<flotilla-state-packet>" in saved_v2
    assert HANDOFF in saved_v2 or "Keep the CSV fixture." in saved_v2

    # 4. Switch via CLI --no-state-packet -> omits <flotilla-state-packet>
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"
    reply = cli(board, "switch-agent", name, "--driver", "antigravity", "--yes", "--no-state-packet", timeout=120)
    assert reply.returncode == 0, (reply.stdout, reply.stderr)
    switched4 = board.wait_session(name, {"driver": "antigravity", "running": True})
    received4 = wait_for(lambda: DRIVERS["antigravity"].received(board, switched4["session_id"]), timeout=20)
    assert received4
    opening4 = "".join(parts(received4[0])[0])
    assert "<flotilla-handoff>" in opening4
    assert "<flotilla-state-packet>" not in opening4


# ---- D13: 4-way driver switching including OpenCode


@pytest.fixture
def four_way_board(sdk, monkeypatch):
    """Isolated board with Claude, Antigravity, Codex, and OpenCode fakes installed."""
    monkeypatch.setenv("CODEX_HOME", str(sdk.user_home / ".codex"))
    DRIVERS["antigravity"].install(sdk)
    DRIVERS["codex"].install(sdk)
    wire = sdk.base / "opencode-wire.jsonl"
    install_opencode_fake(sdk.bin, wire)
    start(sdk, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    return sdk, wire


@needs_screen
def test_d13_claude_to_opencode_and_opencode_to_claude_and_capability_refusals(four_way_board):
    """D5/D10/D13: Switch models, preserve state across handoffs, save snapshots and refuse unsupported effort."""
    board, wire = four_way_board
    name, old_sid, before = session_with_history(board, "claude")
    assert wait_for(lambda: f"ack: {OLD_PROMPT}" in chat_texts(board, name), timeout=15)

    # Put session in a workspace with a shared fact so state packet includes it
    assert post(board, "/api/workspaces", {"name": "Core"}) == (200, {"id": "w1"})
    assert post(board, "/api/workspaces/w1", {"sessions": [name]})[0] == 200
    assert post(board, "/api/workspaces/w1/facts", {"text": "Always keep quotes intact"})[0] == 200

    assert post(board, f"/api/sessions/{name}/switch-agent", {"driver": "opencode", "effort": "high"}) == (
        409,
        {"detail": "opencode does not support effort"},
    )
    assert post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity", "effort": "high"}) == (
        409,
        {"detail": "antigravity does not support effort"},
    )

    # 1. Switch Claude -> OpenCode via CLI
    r_cli = cli(board, "switch-agent", name, "--driver", "opencode", "--model", "p/b", "--yes", timeout=120)
    assert r_cli.returncode == 0, (r_cli.stdout, r_cli.stderr)
    after_oc = board.wait_session(name, {"driver": "opencode", "running": True, "status": "idle"})
    assert after_oc["id"] == before["id"]
    assert after_oc["dir"] == before["dir"]
    assert after_oc["notes"] == before["notes"]
    assert after_oc["workspaces"] == ["w1"]
    assert after_oc["capabilities"] == OpenCodeDriver.capabilities()
    assert after_oc["model"] == "p/b"

    # OpenCode received opening message with <flotilla-handoff> and <flotilla-state-packet>
    prompts = wait_for(lambda: _opencode_prompts(wire), timeout=15)
    assert prompts, "OpenCode received no opening prompt"
    assert "<flotilla-handoff>" in prompts[0] and HANDOFF in prompts[0], prompts[0]
    assert "<flotilla-state-packet>" in prompts[0] and "Always keep quotes intact" in prompts[0], prompts[0]

    # Snapshot v1 was saved for the Claude half, session_driver logged, and chat divider appended
    assert list((board.state / "snapshots" / before["id"]).glob("v1-*"))
    driver_events = events_of(board, "session_driver")
    assert driver_events[-1]["from_driver"] == "claude" and driver_events[-1]["driver"] == "opencode"
    assert wait_for(lambda: "Switched from Claude to OpenCode (p/b)" in chat_texts(board, name), timeout=15), chat_texts(board, name)

    # Save the OpenCode conversation before the follow-up turn.
    st_clear, body_clear = post(board, f"/api/sessions/{name}/clear", {"compact": True})
    assert st_clear == 200 and body_clear["snapshot"] == "v2", body_clear
    assert board.wait_session(name, {"status": "idle", "running": True})["status"] == "idle"

    # Send a turn on OpenCode so OpenCode transcript has content
    assert post(board, f"/api/sessions/{name}/send", {"text": "opencode follow-up work"})[0] == 200
    assert wait_for(lambda: "Ack opencode follow-up work" in chat_texts(board, name), timeout=15)
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    # 2. Switch OpenCode -> Claude
    st_back, body_back = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "claude"}, timeout=120)
    assert st_back == 200, body_back
    assert body_back["snapshot"] == "v3", body_back
    after_cl = board.wait_session(name, {"driver": "claude", "running": True})
    assert after_cl["capabilities"] == ClaudeDriver.capabilities()
    [cl_opening] = wait_inbox(board, after_cl["session_id"], 1, timeout=15)
    assert "<flotilla-handoff>" in cl_opening and "opencode follow-up work" in cl_opening, cl_opening
    assert "<flotilla-state-packet>" in cl_opening and "Always keep quotes intact" in cl_opening, cl_opening
    assert events_of(board, "session_driver")[-1]["from_driver"] == "opencode"
    assert events_of(board, "session_driver")[-1]["driver"] == "claude"


@needs_screen
def test_d13_opencode_switch_failure_rolls_back_and_resumes_opencode(four_way_board):
    """D13: switching from OpenCode to a failing target rolls back cleanly to the resumed OpenCode session."""
    board, wire = four_way_board
    folder = board.base / "oc_proj"
    folder.mkdir()
    name, oc_sid = sdk_new(board, "--driver", "opencode", "--dir", str(folder))
    assert board.wait_session(name, {"driver": "opencode", "running": True, "status": "idle"})["status"] == "idle"
    assert post(board, f"/api/sessions/{name}/send", {"text": "before rollback"})[0] == 200
    assert wait_for(lambda: "Ack before rollback" in chat_texts(board, name), timeout=15)
    assert board.wait_session(name, {"status": "idle"})["status"] == "idle"

    # Break antigravity binary so switching opencode -> antigravity fails during target start
    agy_bin = board.bin / "agy"
    agy_bin.write_text("#!/bin/sh\nexit 1\n")
    agy_bin.chmod(0o755)

    st_fail, body_fail = post(board, f"/api/sessions/{name}/switch-agent", {"driver": "antigravity"}, timeout=60)
    assert st_fail != 200, body_fail
    assert "snapshots" not in str(body_fail.get("detail", "")).lower(), body_fail

    restored = board.wait_session(name, {"driver": "opencode", "running": True, "status": "idle"}, timeout=20)
    assert restored["session_id"] == oc_sid
    assert (board.state / "opencode" / f"{oc_sid}.json").exists()

    driver_events = events_of(board, "session_driver")
    assert any(
        ev.get("rollback") is True and ev.get("driver") == "opencode" and ev.get("session_id") == oc_sid
        for ev in driver_events
    ), driver_events

    wire_entries = read_wire(wire)
    new_pids = [e["pid"] for e in wire_entries if e.get("method") == "session/new"]
    resumed_entries = [e for e in wire_entries if e.get("method") in ("session/resume", "session/load")]
    assert len(new_pids) == 1 and len(resumed_entries) >= 1, wire_entries
    assert resumed_entries[-1]["pid"] != new_pids[0]

    # Resumed OpenCode session still accepts turns
    assert post(board, f"/api/sessions/{name}/send", {"text": "after rollback"})[0] == 200
    assert wait_for(lambda: "Ack after rollback" in chat_texts(board, name), timeout=15)


# ---- D14: Handoff UI in SwitchAgentDialog.tsx and SessionActions.tsx


def _run_frontend_node(script_body: str) -> dict:
    preamble = r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const realReact = require("react");
const realJsxRuntime = require("react/jsx-runtime");
const ReactDOMServer = require("react-dom/server");

const FRONTEND = process.cwd();
let hookIdx = 0;
const hookStates = [];
const resetHooks = () => { hookIdx = 0; };

const reactStub = {
  ...realReact,
  useId: () => "test-id",
  useState: (init) => {
    const i = hookIdx++;
    if (!(i in hookStates)) hookStates[i] = typeof init === "function" ? init() : init;
    const setState = (val) => {
      hookStates[i] = typeof val === "function" ? val(hookStates[i]) : val;
    };
    return [hookStates[i], setState];
  },
  useEffect: (fn) => { try { fn(); } catch {} },
  useMemo: (fn) => fn(),
  useCallback: (fn) => fn,
  useRef: (v) => ({ current: v }),
  useSyncExternalStore: (_sub, getSnap, getServerSnap) => (getServerSnap || getSnap)(),
};

const captured = { selects: [], buttons: [], modals: [], menus: [], checkboxes: [], switchCalls: [], packetCalls: [] };
const resetCaptured = () => {
  captured.selects.length = 0;
  captured.buttons.length = 0;
  captured.modals.length = 0;
  captured.menus.length = 0;
  captured.checkboxes.length = 0;
};

const makeEl = (tag) => (props = {}) => realReact.createElement(tag, null, props.children);
const FormComp = (props = {}) => realReact.createElement("form", null, props.children);
FormComp.Item = (props = {}) => realReact.createElement(
  "div",
  { "data-form-item": String(props.label || "") },
  props.label ? realReact.createElement("label", null, props.label) : null,
  props.children,
);
const InputComp = makeEl("input");
InputComp.TextArea = (props = {}) => realReact.createElement("textarea", { value: props.value || "" });

const antdStub = new Proxy({
  Modal: (props = {}) => {
    captured.modals.push(props);
    return props.open ? realReact.createElement("div", { "data-modal": props.title }, props.children) : null;
  },
  Form: FormComp,
  Select: (props = {}) => {
    captured.selects.push(props);
    return realReact.createElement("select", { "data-value": props.value ?? "" },
      ...(props.options || []).map((o) => realReact.createElement("option", { key: o.value, value: o.value }, o.label)));
  },
  AutoComplete: (props = {}) => realReact.createElement("input", { placeholder: props.placeholder }),
  Input: InputComp,
  Checkbox: (props = {}) => {
    captured.checkboxes.push(props);
    return realReact.createElement("label", null,
      realReact.createElement("input", { type: "checkbox", checked: !!props.checked }), props.children);
  },
  Button: (props = {}) => {
    captured.buttons.push(props);
    return realReact.createElement("button", { type: "button", disabled: !!props.disabled, "aria-label": props["aria-label"] }, props.children || "");
  },
  Dropdown: (props = {}) => {
    if (props.menu) captured.menus.push(props.menu);
    return realReact.createElement("div", null, props.children);
  },
  Flex: makeEl("div"),
  Space: makeEl("div"),
  Tag: makeEl("span"),
  Alert: (props = {}) => realReact.createElement("div", { "data-alert": props.type }, props.message, props.description),
  Collapse: (props = {}) => realReact.createElement("div", null, ...(props.items || []).map((it, idx) =>
    realReact.createElement("div", { key: it.key || idx }, it.label, it.children))),
  Spin: makeEl("span"),
  Tooltip: makeEl("span"),
  Typography: { Text: makeEl("span"), Paragraph: makeEl("p"), Link: makeEl("a"), Title: makeEl("h4") },
}, {
  get(target, prop) {
    if (prop in target) return target[prop];
    return makeEl("div");
  },
});

const moduleCache = new Map();
function resolveLocal(fromDir, spec) {
  const base = path.resolve(fromDir, spec);
  for (const cand of [base, base + ".ts", base + ".tsx", path.join(base, "index.ts"), path.join(base, "index.tsx")]) {
    if (fs.existsSync(cand) && fs.statSync(cand).isFile()) return cand;
  }
  return null;
}

function loadModule(filePath, overrides = {}) {
  const abs = path.resolve(filePath);
  if (abs in overrides) return overrides[abs];
  if (moduleCache.has(abs)) return moduleCache.get(abs).exports;
  const source = fs.readFileSync(abs, "utf8");
  const out = ts.transpileModule(source, {
    fileName: abs,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  moduleCache.set(abs, mod);
  const localRequire = (spec) => {
    if (spec in overrides) return overrides[spec];
    if (spec === "react") return reactStub;
    if (spec === "react/jsx-runtime") return realJsxRuntime;
    if (spec === "antd") return antdStub;
    if (spec === "#board-ui") {
      return {
        useAction: () => ({
          pending: () => false,
          error: () => null,
          clearError: () => {},
          run: async (_k, fn) => await fn(new AbortController().signal),
        }),
        useResource: () => {
          const [data, setData] = reactStub.useState(null);
          const load = async (fetch) => setData(await fetch(new AbortController().signal));
          return { data, loading: !data, error: null, load };
        },
        useNow: () => Date.now(),
        formatTimestamp: (v) => String(v || ""),
      };
    }
    if (spec.startsWith("@ant-design/icons")) {
      return new Proxy({}, { get: () => () => null });
    }
    if (spec.startsWith(".")) {
      const resolved = resolveLocal(path.dirname(abs), spec);
      if (resolved) {
        if (resolved in overrides) return overrides[resolved];
        return loadModule(resolved, overrides);
      }
    }
    return require(spec);
  };
  const fn = vm.runInThisContext(
    `(function(exports, require, module, __filename, __dirname, fetch) {\n${out.outputText}\n})`,
    { filename: abs }
  );
  fn(mod.exports, localRequire, mod, abs, path.dirname(abs), fetch);
  return mod.exports;
}
"""
    res = run_node_eval(preamble + "\n" + script_body, cwd=FRONTEND)
    assert res.returncode == 0, f"node failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


@needs_node
def test_d14_sessions_model_and_switch_dialog_handoff():
    """D14: Require modal confirmation for a single target picker and guard busy handoffs."""
    script = r"""
const modelPath = path.join(FRONTEND, "src", "entities", "sessions", "model.ts");
const dialogPath = path.join(FRONTEND, "src", "entities", "sessions", "SwitchAgentDialog.tsx");
const actionsPath = path.join(FRONTEND, "src", "entities", "sessions", "SessionActions.tsx");

const httpCalls = [];
const fetch = async (url, init) => {
  const request = new Request(new URL(url, "https://board.test"), init);
  const call = [request.method, String(url)];
  if (request.body) call.push(await request.json());
  httpCalls.push(call);
  return Response.json(request.method === "GET" ? { formatted: "## Git\n- Branch: main" } : { ok: true });
};

const realModel = loadModule(modelPath);

return (async () => {
  await realModel.fetchHandoffPacket("alpha", new AbortController().signal);
  await realModel.switchAgent("alpha", { driver: "opencode", include_state_packet: true }, new AbortController().signal);

  const samplePacket = {
    session: { name: "w1", driver: "claude", model: "opus", dir: "/work/w1", summary: "backend" },
    git: { repo_root: "/work/w1", branch: "main", head: "abc123 init", is_worktree: false, status: [" M a.py"], status_truncated: 0, diff_stat: "a.py | 1 +" },
    cards: [{ id: "c1", title: "Card 1", state: "doing", spec: null }],
    tasks: [],
    notes: [{ id: "n1", text: "Note 1" }],
    starred_files: [{ kind: "path", value: "specs/x.md" }],
    workspaces: [{ id: "w1", name: "Backend", facts: [{ id: "f1", text: "WAL mode" }], starred_files: [] }],
    recent_handoff: null,
    formatted: "## Git\n- Branch: main\n## Workspace Facts\n- WAL mode",
  };

  const modelOverride = {
    ...realModel,
    fetchHandoffPacket: async (name) => { captured.packetCalls.push(name); return samplePacket; },
    switchAgent: async (name, payload) => { captured.switchCalls.push({ name, payload }); return { ok: true }; },
  };
  const { SwitchAgentDialog } = loadModule(dialogPath, { [modelPath]: modelOverride });

  const driverCapabilities = {
    claude: { set_model: true, set_effort: true },
    codex: { set_model: true, set_effort: true },
    antigravity: { set_model: true, set_effort: false },
    opencode: { set_model: false, set_effort: false },
  };
  const baseSession = {
    name: "w1", id: "id-w1", driver: "claude", role: "worker", screen: "flotilla_w1", dir: "/work/w1",
    started: "2026-12-25T10:00:00Z", running: true, status: "idle", session_id: "s1",
    capabilities: { set_model: true, set_effort: true, snapshots: true, interrupt: true, compact_clear: true },
    harness: { state: "current", behind: 0, since: null, loaded: null },
    usage: { busy_s: 0, model_s: 0, tools_s: 0, wall_s: 0, tokens: { input: 0, output: 0, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0 }, cost_usd: 0 },
    attention: [], activity: null, flags: [], claude_name: null, model: "opus", effort: "medium",
    workspaces: [], notes: [], context: null, summary: "", compactions: 0,
  };

  function renderDialog(session) {
    resetHooks();
    resetCaptured();
    return ReactDOMServer.renderToStaticMarkup(
      realReact.createElement(SwitchAgentDialog, {
        session,
        driverModels: {},
        driverCapabilities,
        sessions: { w1: session },
        refresh: async () => {},
        onClose: () => {},
      })
    );
  }

  renderDialog(baseSession);
  await new Promise((r) => setImmediate(r));
  const idleHtmlAfterLoad = renderDialog(baseSession);

  const textOf = (children) => {
    if (typeof children === "string") return children;
    if (Array.isArray(children)) return children.map(textOf).join("");
    if (children && typeof children === "object" && children.props) return textOf(children.props.children);
    return "";
  };
  const targetPickers = () => captured.selects.filter((s) => s.options?.some((o) => o.value === "opencode"));
  const handoffButtons = () => captured.buttons.map((b) => textOf(b.children)).filter((label) => /handoff to/i.test(label));
  const packetCheckbox = () => captured.checkboxes.find((c) => textOf(c.children).includes("Include verified state packet"));
  const clickOk = async () => {
    const modal = captured.modals.find((m) => m.open);
    if (!modal.okButtonProps?.disabled) await modal.onOk();
    await new Promise((r) => setImmediate(r));
  };

  const idleButtons = handoffButtons();
  const pickerOptions = targetPickers().map((s) => s.options.map((o) => o.value));
  const packetChecked = packetCheckbox().checked;
  targetPickers()[0].onChange("antigravity");
  const agySelectedHtml = renderDialog(baseSession);
  targetPickers()[0].onChange("opencode");
  const ocSelectedHtml = renderDialog(baseSession);
  const selectionCalls = [...captured.switchCalls];
  await clickOk();
  const idleSwitchCalls = captured.switchCalls.splice(0);

  hookStates.length = 0;
  renderDialog(baseSession);
  targetPickers()[0].onChange("opencode");
  renderDialog(baseSession);
  packetCheckbox().onChange({ target: { checked: false } });
  renderDialog(baseSession);
  await clickOk();
  const optOutCalls = captured.switchCalls.splice(0);

  hookStates.length = 0;
  const busySession = { ...baseSession, status: "busy" };
  renderDialog(busySession);
  const busyButtons = handoffButtons();
  targetPickers()[0].onChange("opencode");
  renderDialog(busySession);
  await clickOk();
  const busyAfterClickHtml = renderDialog(busySession);
  const interrupt = captured.checkboxes.find((c) => textOf(c.children).includes("Interrupt the current turn"));
  interrupt.onChange({ target: { checked: true } });
  renderDialog(busySession);
  const beforeBusySubmit = [...captured.switchCalls];
  await clickOk();

  // Inspect SessionActions source for required key, ariaLabel, label, and driverCapabilities prop
  const actionsSrc = fs.readFileSync(actionsPath, "utf8");

  console.log(JSON.stringify({
    allDrivers: realModel.DRIVERS,
    driverNames: {
      claude: realModel.driverName("claude"),
      antigravity: realModel.driverName("antigravity"),
      codex: realModel.driverName("codex"),
      opencode: realModel.driverName("opencode"),
    },
    httpCalls,
    packetFetched: captured.packetCalls,
    idleSwitchCalls,
    hasPacketCheckbox: idleHtmlAfterLoad.includes("Include verified state packet"),
    hasPacketSummary: idleHtmlAfterLoad.includes("Verified state packet") || idleHtmlAfterLoad.includes("main"),
    pickerOptions, idleButtons, busyButtons, selectionCalls, packetChecked, optOutCalls, beforeBusySubmit,
    ocHasModelLabel: ocSelectedHtml.includes('data-form-item="Model"'),
    ocHasEffortLabel: ocSelectedHtml.includes('data-form-item="Effort"'),
    agyHasModelLabel: agySelectedHtml.includes('data-form-item="Model"'),
    agyHasEffortLabel: agySelectedHtml.includes('data-form-item="Effort"'),
    busySwitchCalls: captured.switchCalls,
    busyShowsInterruptHint: busyAfterClickHtml.includes("Interrupt the current turn"),
    actionsHasSwitchKey: actionsSrc.includes("'switch-agent'") || actionsSrc.includes('"switch-agent"'),
    actionsHasAria: actionsSrc.includes("Switch agent for"),
    actionsHasLabel: actionsSrc.includes("Handoff / Switch agent"),
    actionsPassesCaps: actionsSrc.includes("driverCapabilities"),
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    got = _run_frontend_node(script)
    assert got["allDrivers"] == ["claude", "antigravity", "codex", "opencode"]
    assert got["driverNames"] == {
        "claude": "Claude",
        "antigravity": "Antigravity",
        "codex": "Codex",
        "opencode": "OpenCode",
    }
    assert got["httpCalls"] == [
        ["GET", "/api/sessions/alpha/handoff-packet"],
        ["POST", "/api/sessions/alpha/switch-agent", {"driver": "opencode", "include_state_packet": True}],
    ]
    assert "w1" in got["packetFetched"]
    assert got["selectionCalls"] == []
    payload = {"driver": "opencode", "from_driver": "claude"}
    assert got["idleSwitchCalls"] == [{"name": "w1", "payload": payload}]
    assert got["packetChecked"] is True
    assert got["optOutCalls"] == [{"name": "w1", "payload": {**payload, "include_state_packet": False}}]
    assert got["hasPacketCheckbox"] is True
    assert got["hasPacketSummary"] is True
    (options,) = got["pickerOptions"]
    assert set(options) == {"antigravity", "codex", "opencode"}
    assert got["ocHasModelLabel"] is False
    assert got["ocHasEffortLabel"] is False
    assert got["agyHasModelLabel"] is True
    assert got["agyHasEffortLabel"] is False
    assert got["beforeBusySubmit"] == []
    assert got["busySwitchCalls"] == [{"name": "w1", "payload": {**payload, "interrupt": True}}]
    assert got["busyShowsInterruptHint"] is True
    assert got["actionsHasSwitchKey"] is True
    assert got["actionsHasAria"] is True
    assert got["actionsHasLabel"] is True
    assert got["actionsPassesCaps"] is True
    assert got["idleButtons"] == []
    assert got["busyButtons"] == []
