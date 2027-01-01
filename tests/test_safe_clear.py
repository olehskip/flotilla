"""specs/safe-clear.md: Safe compact (save the whole conversation as a numbered snapshot, start a new one), the
snapshots list, and restore.

A real flotilla serve runs real runners on the SDK fake (tests/sdk_fake.py). The spec's setup session `w1` is made by
taking over a Claude screen that resumes a hand-written conversation S1 with --model sonnet --effort high and one
--add-dir: that is the way a session gets an --add-dir, and the transcript then holds exactly the 3 lines written here
(the fake records nothing on a resume). The subagent and tool-results files are made by hand in the fake's project
folder (`<claude_home>/projects/x`).
"""

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from acp_fake import install_acp_fake
from board_fixtures import T0, assistant, at, text, tool_use, usage, user_prompt
from conftest import (
    ALERT_BATCH_SECONDS,
    FAILING_START_SECONDS,
    REPO,
    SLOW_EXIT,
    START_SECONDS,
    needs_screen,
    quiet,
    wait_for,
)
from ctl_fixtures import events_of, held_turn, now_ts, post, strip_ts
from hypothesis import given
from hypothesis import strategies as st
from night_helpers import edge, no_default_edges, seed_events
from sdk_fixtures import (
    call_tool,
    cli,
    controls,
    fake_argv,
    inbox,
    sdk,  # noqa: F401
    sdk_new,
    start,
    starts,
    tool_text,
    wait_runner,
)
from test_r3_images import RED, image_block, user_with_images
from test_r4_serve import Live, value

from flotilla import control
from flotilla.lifecycle import snapshots
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import CAPABILITIES
from flotilla.drivers.claude import ClaudeDriver

# seconds: a clear or restore waits for the old runner to end and the new one to run; when the new one fails it waits
# START_SECONDS for it and up to START_SECONDS more for the rollback's resume
LONG = 2 * START_SECONDS + 60
FOLDER = re.compile(r"^v(\d+)-(\d{8})-(\d{6})$")
TS = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?Z$")
META_KEYS = {"version", "ts", "name", "flotilla_id", "driver", "session_id", "restored_from", "project_dir", "model",
             "effort", "context_pct", "cost_usd", "claude_version", "flotilla_commit", "reason", "files"}
LIST_KEYS = ("version", "ts", "session_id", "model", "effort", "context_pct", "cost_usd", "claude_version",
             "flotilla_commit", "reason", "restored_from", "files")
RESUMED = "resumed on its conversation"


def is_root():
    return os.geteuid() == 0


# ---- the setup session w1

@dataclass
class W1:
    """The spec's setup: a Claude SDK session on conversation S1, with model sonnet, effort high and one --add-dir."""

    f: object
    name: str
    s1: str
    fid: str
    project_dir: Path
    add_dir: str

    @property
    def root(self) -> Path:
        """state/snapshots/<flotilla id>/"""
        return self.f.state / "snapshots" / self.fid

    def transcript(self, sid=None) -> Path:
        return self.project_dir / f"{sid or self.s1}.jsonl"

    def session(self) -> dict:
        return self.f.board()["sessions"][self.name]

    def sid(self) -> str:
        return self.session()["session_id"]


def s1_records(s1, project_dir):
    """The 3 transcript lines of S1: a prompt, an answer with a Bash call, and the call's result whose output was saved
    under S1/tool-results/. The last line with a `version` is the second (2.1.401)."""
    return [
        {"type": "user", "timestamp": at(T0, 0), "sessionId": s1, "uuid": "u-s1-1", "version": "2.1.300",
         "message": {"role": "user", "content": "start the parser"}},
        {**assistant(at(T0, 5), "msg-s1-1", [text("Running it."), tool_use("toolu_t1", "Bash", {"command": "seq 1 9"})],
                     usage(100, 50, 0, 0), sid=s1), "version": "2.1.401"},
        {"type": "user", "timestamp": at(T0, 9), "sessionId": s1, "uuid": "u-s1-3",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_t1",
              "content": f"Output too large. Full output saved to: {project_dir}/{s1}/tool-results/t1.txt"}]}},
    ]


def subagent_records(s1):
    return [
        {"type": "user", "timestamp": at(T0, 6), "sessionId": s1, "agentId": "a1", "isSidechain": True,
         "uuid": "u-a1-1", "message": {"role": "user", "content": "grep the lexer"}},
        {**assistant(at(T0, 7), "msg-a1-1", [text("found it")], usage(10, 5, 0, 0), sid=s1), "agentId": "a1",
         "isSidechain": True},
    ]


def write_lines(path: Path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))


def make_w1(f, name=None, *, before_resume=None, **serve_env) -> W1:
    """Seed S1's files and a hibernated SDK session with model sonnet, effort high, and one --add-dir, start serve, and resume."""
    n = name or f.name()
    s1 = str(uuid.uuid4())
    fid = f"id-{n}"
    project_dir = f.claude_home / "projects" / "x"
    add_dir = f.tmp(f"x-{n}")
    add_dir.mkdir()
    write_lines(project_dir / f"{s1}.jsonl", s1_records(s1, project_dir))
    write_lines(project_dir / s1 / "subagents" / "agent-a1.jsonl", subagent_records(s1))
    (project_dir / s1 / "tool-results").mkdir(parents=True)
    (project_dir / s1 / "tool-results" / "t1.txt").write_bytes(f"1\n2\n3\nsaved for {s1}\n".encode())
    folder = f.base / "proj" / n
    folder.mkdir(parents=True)
    assert f.server is None, "make_w1 seeds events before starting serve; call make_w1 before start()"
    seed_events(f, [
        {
            "ts": "2026-11-01T10:00:00.000Z",
            "type": "session_new",
            "name": n,
            "id": fid,
            "kind": "sdk",
            "driver": "claude",
            "agent": "claude",
            "dir": str(folder),
            "session_id": s1,
            "role": "worker",
            "repo": None,
            "branch": None,
        },
        {
            "ts": "2026-11-01T10:00:00.100Z",
            "type": "session_model",
            "name": n,
            "model": "sonnet",
        },
        {
            "ts": "2026-11-01T10:00:00.200Z",
            "type": "session_effort",
            "name": n,
            "effort": "high",
        },
        {
            "ts": "2026-11-01T10:00:01.000Z",
            "type": "session_state",
            "name": n,
            "running": False,
            "at_shell": False,
            "attached": False,
            "status": "unknown",
            "session_id": s1,
            "cwd": str(folder),
        },
        {
            "ts": "2026-11-01T10:00:02.000Z",
            "type": "session_hibernated",
            "session": fid,
            "hibernated": True,
            "reason": "idle",
            "add_dirs": [str(add_dir)],
        },
    ])
    start(f, **serve_env)
    if before_resume:
        before_resume(f)
    r = cli(f, "resume", n, timeout=90)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert wait_runner(f, s1), "the runner of w1 does not answer"
    s = f.wait_session(n, {"running": True, "status": "idle", "session_id": s1}, timeout=15)
    assert s and s["session_id"] == s1, s
    f.wait_board(lambda b: b["sessions"][n]["usage"]["tokens"]["input"] >= 100, timeout=10)
    return W1(f, n, s1, s["id"], project_dir.resolve(), str(add_dir))


def clear(f, n, body=None, timeout=LONG):
    return post(f, f"/api/sessions/{n}/clear", {} if body is None else body, timeout=timeout)


def restore(f, n, version, body=None, timeout=LONG):
    return post(f, f"/api/sessions/{n}/snapshots/{version}/restore", {} if body is None else body, timeout=timeout)


def cleared(w: W1, version="v1", body=None):
    """Clear w1 and check it answered as D1 says; return the new conversation id."""
    before = w.sid()
    assert clear(w.f, w.name, body) == (200, {"ok": True, "message": f"cleared {w.name}; saved {version}",
                                                "snapshot": version})
    s = w.f.wait_board(lambda b: b["sessions"][w.name]["session_id"] != before, timeout=10)["sessions"][w.name]
    return s["session_id"]


def tree(path: Path) -> dict[str, bytes]:
    """{relative posix path: bytes} of every file under path."""
    if not path.exists():
        return {}
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


def conversation_files(w: W1, sid: str) -> dict[str, bytes]:
    """<sid>.jsonl and every file under <sid>/, keyed as they lie in the project folder."""
    out = {f"{sid}.jsonl": w.transcript(sid).read_bytes()} if w.transcript(sid).exists() else {}
    out.update({f"{sid}/{k}": v for k, v in tree(w.project_dir / sid).items()})
    return out


def snapshot_paths(f) -> list[str]:
    """Every path (files and folders) under state/snapshots/."""
    root = f.state / "snapshots"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) if root.exists() else []


def folders(w: W1) -> list[str]:
    return sorted(p.name for p in w.root.iterdir()) if w.root.exists() else []


def folder_of(w: W1, version: str) -> Path:
    found = [p for p in w.root.iterdir() if p.name.startswith(f"{version}-")] if w.root.exists() else []
    assert len(found) == 1, (version, folders(w))
    return found[0]


def meta(w: W1, version: str) -> dict:
    return json.loads((folder_of(w, version) / "meta.json").read_text())


def conversations(f) -> list[dict]:
    return [strip_ts(e) for e in events_of(f, "session_conversation")]


def git_head() -> str | None:
    r = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def slow_exit(f, seconds=SLOW_EXIT):
    """The SDK fakes take `seconds` to exit after their stdin closes, so a clear stays in progress that long."""
    (f.out / "exit_delay").write_text(str(seconds))


def screens_named(f, screen) -> int:
    """Count live detached runners for the session identified by 'flotilla_<name>' (0 or 1)."""
    name = screen.removeprefix("flotilla_")
    return 1 if f.runner_pid(name) is not None else 0


def only_allow(f, *sids) -> Path:
    """Replace bin/claude so that an SDK claude starts only for the listed conversation ids; any other (a new
    conversation, a restored copy) exits at once, so its runner never runs. The fake runs in the wrapper's own process,
    so /proc/<pid>/cmdline still names bin/claude."""
    allow = f.base / "allowed_ids"
    allow.write_text("\n".join(sids) + "\n")
    real = f.bin / "claude-allowed"
    if not real.exists():
        os.replace(f.bin / "claude", real)
        wrapper = f.bin / "claude"
        wrapper.write_text(f"""#!{sys.executable}
import sys
args = sys.argv[1:]
sid = None
for i, a in enumerate(args):
    if a in ("--resume", "--session-id") and i + 1 < len(args):
        sid = args[i + 1]
    elif a.startswith(("--resume=", "--session-id=")):
        sid = a.split("=", 1)[1]
if "--input-format" in args and sid not in open({str(allow)!r}).read().split():
    sys.exit(1)
with open({str(real)!r}) as fh:
    code = compile(fh.read(), {str(real)!r}, "exec")
exec(code, {{"__name__": "__main__", "__file__": {str(real)!r}}})
""")
        wrapper.chmod(0o755)
    return allow


def in_background(fn):
    """Run fn in a thread; return (thread, result dict with key r once done)."""
    result = {}
    t = threading.Thread(target=lambda: result.update(r=fn()), daemon=True)
    t.start()
    return t, result


def ts_second(ts: str) -> str:
    m = TS.match(ts)
    assert m, ts
    return "".join(m.groups()[:3]) + "-" + "".join(m.groups()[3:6])


def utc_stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y%m%d-%H%M%S")


pytestmark = needs_screen


# ---- D1 clear

def test_clear_idle_session_answers_ok_and_saves_v1(sdk):
    """D10/D14 (safe-clear D1): clear an idle session, save the exact snapshot and resume with unchanged settings."""
    w = make_w1(sdk)
    source = conversation_files(w, w.s1)
    assert sorted(source) == sorted([f"{w.s1}.jsonl", f"{w.s1}/subagents/agent-a1.jsonl",
                                     f"{w.s1}/tool-results/t1.txt"])
    t0 = time.time()
    assert clear(sdk, w.name) == (200, {"ok": True, "message": f"cleared {w.name}; saved v1", "snapshot": "v1"})
    t1 = time.time()
    names = folders(w)
    assert len(names) == 1 and FOLDER.match(names[0]) and names[0].startswith("v1-"), names
    assert utc_stamp(int(t0)) <= names[0][3:] <= utc_stamp(t1), (names, utc_stamp(t0), utc_stamp(t1))
    s = sdk.wait_board(lambda b: b["sessions"][w.name]["session_id"] != w.s1, timeout=10)["sessions"][w.name]
    s2 = s["session_id"]
    got = tree(folder_of(w, "v1"))
    assert sorted(got) == sorted([*source, "meta.json"])
    assert {k: v for k, v in got.items() if k != "meta.json"} == source
    assert [oct(p.stat().st_mode & 0o777) for p in (w.root, folder_of(w, "v1"))] == ["0o700", "0o700"]
    assert s2 != w.s1 and str(uuid.UUID(s2)) == s2
    assert wait_for(lambda: starts(sdk, s2) == ["new"], 10, 0.2), starts(sdk, s2)
    argv = fake_argv(sdk, s2)
    assert [a for a in argv if a == "--resume" or a.startswith("--resume=")] == [], argv
    assert (value(argv, "--model"), value(argv, "--effort")) == ("sonnet", "high"), argv
    assert [b for a, b in itertools.pairwise(argv) if a == "--add-dir"] == [w.add_dir], argv
    assert w.session()["running"] is True
    assert starts(sdk, w.s1) == ["resume"], "the old conversation was started again"


def test_clear_keeps_name_id_notes_summary_flags_workspaces_messages_edges(sdk):
    """D1 (unchanged): after a clear, w1 keeps its name, flotilla id, notes, summary, flags, workspaces, messages and
    graph edges."""
    w = make_w1(sdk)
    no_default_edges(sdk)
    peer, peer_sid = sdk_new(sdk)
    edge(sdk, peer, w.name)
    assert post(sdk, f"/api/sessions/{w.name}/summary", {"text": "owns the parser"})[0] == 200
    assert post(sdk, f"/api/sessions/{w.name}/flags", {"flags": ["p1"]})[0] == 200
    assert post(sdk, "/api/notes", {"session": w.name, "text": "check the lexer"})[0] == 200
    status, ws = post(sdk, "/api/workspaces", {"name": "Parser work"})
    assert status == 200, ws
    assert post(sdk, f"/api/workspaces/{ws['id']}", {"sessions": [w.name]})[0] == 200
    is_error, said = tool_text(call_tool(sdk, peer_sid, "tell", {"to": w.name, "text": "hello w1", "require_ack": True}))
    assert not is_error, said
    assert wait_for(lambda: sdk.get_json("/api/messages"), 10, 0.2)
    keys = ("id", "notes", "summary", "flags", "workspaces", "role", "driver", "kind")
    before = {k: w.session()[k] for k in keys}
    messages, graph = sdk.get_json("/api/messages"), sdk.get_json("/api/graph")
    cleared(w)
    s = w.session()
    assert {k: s[k] for k in keys} == before
    assert (sdk.get_json("/api/messages"), sdk.get_json("/api/graph")) == (messages, graph)
    assert list(sdk.board()["sessions"]).count(w.name) == 1


# ---- D2 meta.json

def test_meta_json_has_exactly_the_spec_fields(sdk):
    """D2: meta.json of the first clear has exactly version, ts (UTC with Z, the folder's time to the second), name,
    flotilla_id, driver, session_id S1, restored_from null, project_dir, model, effort, context_pct and cost_usd (the
    board's values before the clear), claude_version (last transcript line with one), flotilla_commit (git HEAD of the
    code folder), reason clear and files 3."""
    w = make_w1(sdk)
    # the board's context comes from the runner (21.6 from the fake); wait until it reached the board
    b = sdk.wait_board(lambda b: (b["sessions"][w.name].get("context") or {}).get("pct") == 21.6, timeout=30)
    assert (b["sessions"][w.name].get("context") or {}).get("pct") == 21.6, b["sessions"][w.name].get("context")
    quiet(5)
    s = w.session()
    context_pct = (s.get("context") or {}).get("pct")
    cost = s["usage"]["cost_usd"]
    cleared(w)
    got = meta(w, "v1")
    assert set(got) == META_KEYS, sorted(got)
    assert ts_second(got["ts"]) == folder_of(w, "v1").name[3:]
    assert {k: v for k, v in got.items() if k != "ts"} == {
        "version": "v1", "name": w.name, "flotilla_id": w.fid, "driver": "claude", "session_id": w.s1,
        "restored_from": None, "project_dir": str(w.project_dir), "model": "sonnet", "effort": "high",
        "context_pct": context_pct, "cost_usd": cost, "claude_version": "2.1.401", "flotilla_commit": git_head(),
        "reason": "clear", "files": 3}


def test_meta_restored_from_names_the_restored_version(sdk):
    """D2: a clear of a conversation made by restoring v1 saves restored_from "v1"."""
    w = make_w1(sdk)
    cleared(w)
    status, body = restore(sdk, w.name, "v1")
    assert status == 200, body
    cleared(w, "v3")
    assert (meta(w, "v3")["restored_from"], meta(w, "v2")["restored_from"]) == ("v1", None)


# ---- D3 prompt

def test_clear_prompt_is_the_first_user_message(sdk):
    """D3: clear {"prompt": "Read AGENTS.md"} starts the new conversation with that text as its first user message."""
    w = make_w1(sdk)
    s2 = cleared(w, body={"prompt": "Read AGENTS.md"})
    assert wait_for(lambda: inbox(sdk, s2), 10, 0.2) == ["Read AGENTS.md"]


def test_clear_without_prompt_sends_no_message(sdk):
    """D10 / D3: a missing, empty or whitespace-only prompt sends no message to the new conversation."""
    w = make_w1(sdk)
    for i, body in enumerate(({}, {"prompt": ""}, {"prompt": "  \n\t "}), start=1):
        s2 = cleared(w, f"v{i}", body=body)
        quiet()
        assert inbox(sdk, s2) == [], body


# ---- D4 numbering

def test_versions_count_up_and_go_on_after_rename(sdk):
    """D4: clears save v1, v2 (session_id S2), v3; after w1 is renamed to w9, the next clear of w9 saves v4 in the same
    folder."""
    w = make_w1(sdk)
    s2 = cleared(w, "v1")
    s3 = cleared(w, "v2")
    cleared(w, "v3")
    new = sdk.name()
    r = cli(sdk, "rename", w.name, new)
    assert r.returncode == 0, r.stderr
    sdk.wait_session(new, {"running": True}, timeout=10)
    assert clear(sdk, new) == (200, {"ok": True, "message": f"cleared {new}; saved v4", "snapshot": "v4"})
    assert [n.split("-")[0] for n in folders(w)] == ["v1", "v2", "v3", "v4"]
    assert [meta(w, v)["session_id"] for v in ("v1", "v2", "v3")] == [w.s1, s2, s3]
    assert meta(w, "v4")["name"] == new


# ---- D5 busy

def test_busy_clear_refused_without_interrupt(sdk):
    """D5: clear {} on a busy w1 answers 409 "w1 is busy; confirm to interrupt its turn" and changes nothing: no
    snapshot, same conversation, no interrupt sent."""
    w = make_w1(sdk)
    held_turn(sdk, w.name)
    assert clear(sdk, w.name) == (409, {"detail": f"{w.name} is busy; confirm to interrupt its turn"})
    assert snapshot_paths(sdk) == []
    assert (w.sid(), w.session()["status"], starts(sdk, w.s1)) == (w.s1, "busy", ["resume"])
    assert controls(sdk, w.s1, "interrupt") == []
    assert conversations(sdk) == []


def test_busy_clear_with_interrupt_interrupts_then_clears(sdk):
    """D5: with {"interrupt": true} the turn is interrupted first (the saved transcript already holds the interruption),
    then the clear goes on as D1."""
    w = make_w1(sdk)
    held_turn(sdk, w.name)
    s2 = cleared(w, body={"interrupt": True})
    assert controls(sdk, w.s1, "interrupt") != []
    saved = (folder_of(w, "v1") / f"{w.s1}.jsonl").read_bytes()
    assert saved == w.transcript().read_bytes()
    assert b"[Request interrupted by user]" in saved
    assert wait_for(lambda: starts(sdk, s2) == ["new"], 10, 0.2)


# ---- D6 refusals

def screen_session(f):
    """A historical Claude screen session (kind screen) of an older flotilla."""
    n = f.name()
    folder = f.base / "proj" / n
    folder.mkdir(parents=True)
    seed_events(f, [{"ts": "2026-11-01T10:00:00.000Z", "type": "session_new", "name": n, "agent": "claude",
                     "screen": f"claude-{n}", "dir": str(folder), "session_id": None, "id": f"old-{n}", "role": "worker",
                     "repo": None, "branch": None}])
    return n


def test_refusal_screen_session(sdk):
    """D10 / D6.1-2 / D8: unknown names and historical legacy screen sessions are refused before any snapshot."""
    n = screen_session(sdk)
    start(sdk)
    assert clear(sdk, "x") == (404, {"detail": "unknown session x"})
    assert snapshot_paths(sdk) == []
    assert sdk.wait_session(n, {"running": False, "kind": "screen"}, timeout=10)["kind"] == "screen"
    status, body = clear(sdk, n)
    assert status == 409 and "take it over" not in body.get("detail", ""), (status, body)
    assert snapshot_paths(sdk) == []


def antigravity_session(f):
    install_acp_fake(f)
    if f.server is None:
        start(f)
    return sdk_new(f, "--driver", "antigravity")


def non_snapshot_client(tmp_path, monkeypatch, *, running: bool, with_transcript: bool = True):
    """An in-process FastAPI TestClient with a driver subclass whose CAPABILITIES['snapshots'] is False."""
    from fastapi.testclient import TestClient

    from flotilla import R
    from flotilla.app import create_app
    from flotilla.safety.auth import hash_password
    from flotilla.drivers import DRIVERS
    from flotilla.server import Config, Server

    class NoSnapshotsDriver(AntigravityDriver):
        name = "nosnap"
        CAPABILITIES = {**AntigravityDriver.CAPABILITIES, "snapshots": False}

    monkeypatch.setitem(DRIVERS, "nosnap", NoSnapshotsDriver)
    home = tmp_path / "home"
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir()
    cfg = Config(home=home, claude_home=claude_home, harness=harness, port=0, bind="127.0.0.1", frontend_dist=dist)
    server = Server(cfg)
    passwd = cfg.state / "passwd"
    passwd.write_text(hash_password("pw") + "\n")
    passwd.chmod(0o600)
    sid = str(uuid.uuid4())
    name = "nosnap1"
    server.log.append({
        "ts": "2026-11-15T22:00:00.000Z", "type": "session_new", "id": uuid.uuid4().hex, "name": name,
        "agent": "nosnap", "driver": "nosnap", "kind": "sdk", "screen": f"flotilla_{name}",
        "dir": str(tmp_path / name), "session_id": sid, "role": "worker",
    })
    server.log.append({
        "ts": "2026-11-15T22:00:01.000Z", "type": "session_state", "name": name, "running": running,
        "at_shell": False, "attached": False, "status": "idle", "session_id": sid, "cwd": str(tmp_path / name),
    })
    if with_transcript:
        agy_dir = cfg.state / "antigravity"
        agy_dir.mkdir(parents=True, exist_ok=True)
        (agy_dir / f"{sid}.jsonl").write_text('{"type": "user"}\n')
    monkeypatch.setattr(R, "flotilla", server)
    return TestClient(create_app(passwd, dist)), name, cfg


def test_refusal_non_snapshot_driver(tmp_path, monkeypatch):
    """D6.3 (safe-clear-agy D1): clear of a driver with CAPABILITIES['snapshots']=False answers 409
    "<name>: Safe compact is not available for driver <driver>"."""
    client, n, cfg = non_snapshot_client(tmp_path, monkeypatch, running=True)
    resp = client.post(
        f"/api/sessions/{n}/clear",
        json={},
        auth=("flotilla", "pw"),
        headers={"Origin": "http://testserver"},
    )
    assert (resp.status_code, resp.json()) == (409, {"detail": f"{n}: Safe compact is not available for driver nosnap"})
    assert not (cfg.state / "snapshots").exists()


def test_refusal_non_snapshot_driver_comes_before_not_running(tmp_path, monkeypatch):
    """D6 order (safe-clear-agy D1): a stopped session with CAPABILITIES['snapshots']=False and no transcript gets the
    driver refusal (3), not "not running" (4) or "nothing to save yet" (6)."""
    client, n, cfg = non_snapshot_client(tmp_path, monkeypatch, running=False, with_transcript=False)
    resp = client.post(
        f"/api/sessions/{n}/clear",
        json={},
        auth=("flotilla", "pw"),
        headers={"Origin": "http://testserver"},
    )
    assert (resp.status_code, resp.json()) == (409, {"detail": f"{n}: Safe compact is not available for driver nosnap"})
    assert not (cfg.state / "snapshots").exists()


def test_refusal_not_running(sdk):
    """D10 / D6.4: stopped sessions get the not-running refusal before the missing-transcript refusal."""
    w = make_w1(sdk)
    assert post(sdk, f"/api/sessions/{w.name}/stop")[0] == 200
    sdk.wait_session(w.name, {"running": False}, timeout=15)
    assert clear(sdk, w.name) == (409, {"detail": f"{w.name} is not running"})
    assert snapshot_paths(sdk) == []
    assert (w.sid(), starts(sdk, w.s1)) == (w.s1, ["resume"])
    w.transcript().unlink()
    assert clear(sdk, w.name) == (409, {"detail": f"{w.name} is not running"})
    assert snapshot_paths(sdk) == []


def test_refusal_nothing_to_save(sdk):
    """D10 / D6.5-6: a missing transcript is refused without changing state; busy refusal takes priority."""
    w = make_w1(sdk)
    w.transcript().unlink()
    assert clear(sdk, w.name) == (409, {"detail": f"{w.name} has nothing to save yet"})
    assert snapshot_paths(sdk) == []
    assert (w.sid(), starts(sdk, w.s1), conversations(sdk)) == (w.s1, ["resume"], [])
    held_turn(sdk, w.name)
    w.transcript().unlink(missing_ok=True)
    assert clear(sdk, w.name) == (409, {"detail": f"{w.name} is busy; confirm to interrupt its turn"})
    assert snapshot_paths(sdk) == []


# ---- D7 copy fails

@pytest.mark.skipif(is_root(), reason="root reads a mode 000 file")
def test_copy_failure_removes_snapshot_and_resumes_s1(sdk):
    """D7: a file under S1/tool-results that cannot be read: the snapshot folder is removed, w1 is started again on S1
    with resume, no session_conversation is logged, and the call answers 500 "Safe compact of w1 failed: <reason>; w1
    resumed on its conversation"."""
    w = make_w1(sdk)
    bad = w.project_dir / w.s1 / "tool-results" / "t1.txt"
    bad.chmod(0)
    try:
        status, body = clear(sdk, w.name)
    finally:
        bad.chmod(0o600)
    assert status == 500, body
    assert body["detail"].startswith(f"Safe compact of {w.name} failed: "), body
    assert body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    assert [n for n in folders(w) if n.startswith("v")] == []
    assert wait_for(lambda: starts(sdk, w.s1) == ["resume", "resume"], 10, 0.2), starts(sdk, w.s1)
    s = sdk.wait_session(w.name, {"running": True}, timeout=10)
    assert (s["session_id"], s["running"]) == (w.s1, True)
    assert conversations(sdk) == []


# ---- D8 new runner fails

def test_new_runner_failure_keeps_snapshot_rolls_back_and_resumes_s1(sdk):
    """D8 with D12: when the new conversation's runner is not running within START_SECONDS, the snapshot is kept, the
    new runner is stopped (one flotilla_w1 screen at most), w1 is started again on S1 with resume, a clear event and
    then a rollback event are logged, and the call answers 500 "Safe compact of w1 failed: <reason>; w1 resumed on its
    conversation"."""
    w = make_w1(sdk, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    only_allow(sdk, w.s1)
    status, body = clear(sdk, w.name)
    assert status == 500, body
    assert body["detail"].startswith(f"Safe compact of {w.name} failed: "), body
    assert body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    assert (folder_of(w, "v1") / "meta.json").exists()
    assert meta(w, "v1")["session_id"] == w.s1
    events = conversations(sdk)
    assert len(events) == 2, events
    s2 = events[0]["session_id"]
    assert events == [
        {"type": "session_conversation", "name": w.name, "session_id": s2, "previous": w.s1, "reason": "clear",
         "snapshot": "v1", "restored_from": None},
        {"type": "session_conversation", "name": w.name, "session_id": w.s1, "previous": s2, "reason": "rollback",
         "snapshot": None, "restored_from": None}]
    assert s2 != w.s1
    s = sdk.wait_session(w.name, {"running": True}, timeout=10)
    assert (s["session_id"], starts(sdk, w.s1)) == (w.s1, ["resume", "resume"])
    assert screens_named(sdk, f"flotilla_{w.name}") == 1


def test_new_runner_and_resume_failure_leave_w1_stopped_on_s1(sdk):
    """D8: when the resume of S1 after the failed new runner fails too, the message ends "; w1 is stopped, start it
    with flotilla resume w1" and the session's conversation is S1."""
    w = make_w1(sdk, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    only_allow(sdk)
    status, body = clear(sdk, w.name)
    assert status == 500, body
    assert body["detail"].startswith(f"Safe compact of {w.name} failed: "), body
    assert body["detail"].endswith(f"; {w.name} is stopped, start it with flotilla resume {w.name}"), body
    assert (folder_of(w, "v1") / "meta.json").exists()
    s = sdk.wait_session(w.name, {"running": False}, timeout=10)
    assert (s["session_id"], s["running"]) == (w.s1, False)
    assert wait_for(lambda: screens_named(sdk, f"flotilla_{w.name}") == 0, 10, 0.2)


# ---- D9 peers

def test_peers_get_no_stop_running_or_open_message_alerts_during_clear(sdk):
    """D9: while w1 is cleared, a peer that may message it (and has an open message to it) gets no "stopped",
    "running again" or open-messages alert about w1."""
    w = make_w1(sdk)
    no_default_edges(sdk)
    peer, peer_sid = sdk_new(sdk)
    edge(sdk, peer, w.name)
    tool_text(call_tool(sdk, peer_sid, "ask", {"to": w.name, "question": "which file?"}))
    time.sleep(ALERT_BATCH_SECONDS + 0.3)
    before = len(events_of(sdk, "alert"))
    slow_exit(sdk)
    cleared(w)
    time.sleep(ALERT_BATCH_SECONDS + 0.4)
    about = [a["text"] for a in events_of(sdk, "alert")[before:]
             if any(s in a["text"] for s in (f"{w.name} stopped", f"{w.name} is running again",
                                             f"open messages to {w.name}"))]
    assert about == []


# ---- D10 one at a time

def test_actions_refused_while_clear_runs(sdk):
    """D10: while a clear of w1 runs, a second clear, a restore, a reload, a rename, a stop and a forget answer 409
    "w1 is busy with a clear", a resume 409 "w1 is busy with a clear" or "w1 is running"; nothing of theirs happens."""
    w = make_w1(sdk)
    cleared(w, "v1")
    slow_exit(sdk)
    t, result = in_background(lambda: clear(sdk, w.name))
    time.sleep(0.5)
    busy = {"detail": f"{w.name} is busy with a clear"}
    got = {
        "clear": clear(sdk, w.name, timeout=10),
        "restore": restore(sdk, w.name, "v1", timeout=10),
        "reload": post(sdk, f"/api/sessions/{w.name}/reload", timeout=10),
        "rename": post(sdk, f"/api/sessions/{w.name}/rename", {"name": sdk.name()}, timeout=10),
        "stop": post(sdk, f"/api/sessions/{w.name}/stop", timeout=10),
        "forget": post(sdk, f"/api/sessions/{w.name}/forget", timeout=10),
    }
    resume = post(sdk, f"/api/sessions/{w.name}/resume", timeout=30)
    t.join(LONG)
    assert result.get("r") == (200, {"ok": True, "message": f"cleared {w.name}; saved v2", "snapshot": "v2"})
    assert got == {k: (409, busy) for k in got}
    assert resume in ((409, busy), (409, {"detail": f"{w.name} is running"})), resume
    assert [n.split("-")[0] for n in folders(w)] == ["v1", "v2"]
    assert (events_of(sdk, "session_rename"), events_of(sdk, "session_forget")) == ([], [])
    assert [e["reason"] for e in conversations(sdk)] == ["clear", "clear"]
    assert w.session()["running"] is True


def test_clear_refused_while_restore_runs(sdk):
    """D10: while a restore of w1 runs, a clear of w1 answers 409 "w1 is busy with a restore"."""
    w = make_w1(sdk)
    cleared(w, "v1")
    slow_exit(sdk)
    t, result = in_background(lambda: restore(sdk, w.name, "v1"))
    time.sleep(0.5)
    got = clear(sdk, w.name, timeout=10)
    t.join(LONG)
    assert got == (409, {"detail": f"{w.name} is busy with a restore"})
    assert result.get("r") == (200, {"ok": True, "message": f"restored {w.name} to v1; saved v2", "snapshot": "v2"})
    assert [n.split("-")[0] for n in folders(w)] == ["v1", "v2"]


# ---- D11 list

def snapshot_bytes(folder: Path) -> set[int]:
    """The snapshot's total size, read either way: with meta.json or without it."""
    sizes = {p.name: p.stat().st_size for p in folder.rglob("*") if p.is_file()}
    total = sum(sizes.values())
    return {total, total - sizes.get("meta.json", 0)}


def test_snapshots_list_newest_first_with_meta_fields_and_bytes(sdk):
    """D14 (safe-clear D11 with D19): before clear the list is []; after two clears GET /api/sessions/w1/snapshots
    lists v2 then v1, each with exactly version, ts, session_id, model, effort, context_pct, cost_usd, claude_version,
    flotilla_commit, reason, restored_from, files
    (as in meta.json), bytes (the snapshot's total size), handoff and handoff_reason (null for a plain clear)."""
    w = make_w1(sdk)
    assert sdk.get_json(f"/api/sessions/{w.name}/snapshots") == []
    s2 = cleared(w, "v1")
    cleared(w, "v2")
    got = sdk.get_json(f"/api/sessions/{w.name}/snapshots")
    assert [i.get("version") for i in got] == ["v2", "v1"], got
    assert [set(i) for i in got] == [{*LIST_KEYS, "bytes", "handoff", "handoff_reason"}] * 2, got
    assert [i["handoff"] for i in got] == [False, False], got  # H4
    assert [i["handoff_reason"] for i in got] == [None, None], got  # D19: plain clears saved no handoff reason
    for item, version in zip(got, ("v2", "v1")):
        m = meta(w, version)
        assert {k: item[k] for k in LIST_KEYS} == {k: m[k] for k in LIST_KEYS}
        assert item["bytes"] in snapshot_bytes(folder_of(w, version)), (item["bytes"], version)
    assert [i["session_id"] for i in got] == [s2, w.s1]


def test_folder_without_readable_meta_is_left_out_but_counts_for_numbering(sdk):
    """D11 with D4: folders v3 (meta.json not JSON) and v5 (no meta.json) are left out of the list, but the next clear
    saves v6."""
    w = make_w1(sdk)
    cleared(w, "v1")
    cleared(w, "v2")
    (w.root / "v3-20261101-100000").mkdir(mode=0o700)
    (w.root / "v3-20261101-100000" / "meta.json").write_text("{not json")
    (w.root / "v5-20261101-110000").mkdir(mode=0o700)
    assert [i["version"] for i in sdk.get_json(f"/api/sessions/{w.name}/snapshots")] == ["v2", "v1"]
    cleared(w, "v6")
    assert [i["version"] for i in sdk.get_json(f"/api/sessions/{w.name}/snapshots")] == ["v6", "v2", "v1"]


# ---- D12 the event

def test_clear_logs_session_conversation_and_folds_it(sdk):
    """D10/D14 (safe-clear D12): clear logs the exact event and survives a serve restart."""
    w = make_w1(sdk)
    s2 = cleared(w)
    assert w.sid() == s2
    assert conversations(sdk) == [{"type": "session_conversation", "name": w.name, "session_id": s2,
                                   "previous": w.s1, "reason": "clear", "snapshot": "v1", "restored_from": None}]
    assert w.sid() == s2
    assert sdk.stop_server() == 0
    start(sdk)
    s = sdk.wait_session(w.name, {"running": True}, timeout=15)
    assert s["session_id"] == s2


# ---- D13 restore

@dataclass
class Restored:
    w: W1
    s2: str
    s3: str
    r: str
    answer: tuple
    v1: dict          # v1's copied files, as saved
    before: dict      # the project folder's files before the restore


def restored(f) -> Restored:
    """w1 cleared twice (on S3), then v1 restored."""
    w = make_w1(f)
    s2 = cleared(w, "v1")
    s3 = cleared(w, "v2")
    v1 = {k: v for k, v in tree(folder_of(w, "v1")).items() if k != "meta.json"}
    before = tree(w.project_dir)
    answer = restore(f, w.name, "v1")
    assert answer[0] == 200, answer
    s = f.wait_board(lambda b: b["sessions"][w.name]["session_id"] != s3, timeout=30)["sessions"][w.name]
    assert s["session_id"] != s3, f"the board still shows {s3} after the restore answered {answer}"
    return Restored(w, s2, s3, s["session_id"], answer, v1, before)


def test_restore_saves_current_conversation_first(sdk):
    """D10/D14 (safe-clear D13): restore saves the current conversation, copies the snapshot and resumes it."""
    x = restored(sdk)
    assert x.answer == (200, {"ok": True, "message": f"restored {x.w.name} to v1; saved v3", "snapshot": "v3"})
    m = meta(x.w, "v3")
    assert (m["session_id"], m["reason"], m["version"]) == (x.s3, "restore", "v3")
    assert {k: v for k, v in tree(folder_of(x.w, "v3")).items() if k != "meta.json"} == conversation_files(x.w, x.s3)
    w, s1, r = x.w, x.w.s1, x.r
    assert r not in (s1, x.s2, x.s3) and str(uuid.UUID(r)) == r
    want = {}
    for path, data in x.v1.items():
        new_path = r + path[len(s1):]
        want[new_path] = data.replace(s1.encode(), r.encode()) if path.endswith(".jsonl") else data
    assert conversation_files(w, r) == want
    assert s1.encode() in want[f"{r}/tool-results/t1.txt"]
    assert s1.encode() not in want[f"{r}.jsonl"] and f"{r}/tool-results/t1.txt".encode() in want[f"{r}.jsonl"]
    after = tree(x.w.project_dir)
    assert {k: after.get(k) for k in x.before} == x.before
    assert sorted(set(after) - set(x.before)) == sorted([f"{r}.jsonl", f"{r}/subagents/agent-a1.jsonl",
                                                         f"{r}/tool-results/t1.txt"])
    assert wait_for(lambda: starts(sdk, x.r) == ["resume"], 10, 0.2), starts(sdk, x.r)
    argv = fake_argv(sdk, x.r)
    assert (value(argv, "--resume"), value(argv, "--model"), value(argv, "--effort")) == (x.r, "sonnet", "high")
    assert [b for a, b in itertools.pairwise(argv) if a == "--add-dir"] == [x.w.add_dir]
    assert x.w.sid() == x.r
    assert conversations(sdk)[-1] == {"type": "session_conversation", "name": x.w.name, "session_id": x.r,
                                      "previous": x.s3, "reason": "restore", "snapshot": "v3", "restored_from": "v1"}


# ---- D14

def test_restoring_the_same_version_twice_gives_two_ids_from_the_same_content(sdk):
    """D14: two restores of v1 give two different new ids, each R.jsonl being v1's S1.jsonl with its own id."""
    w = make_w1(sdk)
    cleared(w, "v1")
    v1 = (folder_of(w, "v1") / f"{w.s1}.jsonl").read_bytes()
    ids = []
    for saved in ("v2", "v3"):
        assert restore(sdk, w.name, "v1") == (200, {"ok": True, "message": f"restored {w.name} to v1; saved {saved}",
                                                    "snapshot": saved})
        ids.append(w.sid())
    assert len(set(ids)) == 2 and w.s1 not in ids
    assert [w.transcript(r).read_bytes() for r in ids] == [v1.replace(w.s1.encode(), r.encode()) for r in ids]


def test_restore_starts_from_the_snapshot_after_the_original_went_on(sdk):
    """D14: restoring v1 after S1 itself got more lines (resumed by hand) still starts from v1's 3 lines."""
    w = make_w1(sdk)
    cleared(w, "v1")
    with w.transcript().open("a") as fh:
        fh.write(json.dumps({"type": "user", "sessionId": w.s1, "message": {"role": "user", "content": "later"}}) + "\n")
    status, body = restore(sdk, w.name, "v1")
    assert status == 200, body
    lines = w.transcript(w.sid()).read_text().splitlines()
    assert len(lines) == 3 and "later" not in "".join(lines)


# ---- D15

def test_restore_with_nothing_to_save_skips_the_save(sdk):
    """D15: a restore while the current conversation has no transcript file answers {"ok": true, "message":
    "restored w1 to v1; nothing to save", "snapshot": null} and saves no snapshot."""
    w = make_w1(sdk)
    s2 = cleared(w, "v1")
    w.transcript(s2).unlink()
    assert restore(sdk, w.name, "v1") == (200, {"ok": True, "message": f"restored {w.name} to v1; nothing to save",
                                                "snapshot": None})
    assert [n.split("-")[0] for n in folders(w)] == ["v1"]
    assert w.sid() not in (w.s1, s2)


# ---- D16 restore refusals and failures

def test_restore_unknown_version_is_404(sdk):
    """D10 / D16 and D21: absent and unreadable versions are refused by the API and CLI without restoring."""
    w = make_w1(sdk)
    cleared(w, "v1")
    sid = w.sid()
    paths = snapshot_paths(sdk)
    assert restore(sdk, w.name, "v9") == (404, {"detail": f"unknown snapshot v9 of {w.name}"})
    assert (snapshot_paths(sdk), w.sid(), starts(sdk, sid)) == (paths, sid, ["new"])
    r = cli(sdk, "restore", w.name, "v9", "--yes", timeout=LONG)
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: unknown snapshot v9 of {w.name}")

    bare = w.root / "v9-20261101-100000"
    bare.mkdir(mode=0o700)
    shutil.copy(folder_of(w, "v1") / f"{w.s1}.jsonl", bare / f"{w.s1}.jsonl")
    assert restore(sdk, w.name, "v9") == (404, {"detail": f"unknown snapshot v9 of {w.name}"})
    assert [n.split("-")[0] for n in folders(w)] == ["v1", "v9"]
    assert w.sid() == sid


def test_restore_refusals_follow_clear_order(sdk):
    """D16: restore refusals for items 1-5 are those of D6: an unknown session 404, a busy session without interrupt
    409 "w1 is busy; confirm to interrupt its turn"."""
    w = make_w1(sdk)
    cleared(w, "v1")
    assert restore(sdk, "x", "v1") == (404, {"detail": "unknown session x"})
    held_turn(sdk, w.name)
    assert restore(sdk, w.name, "v1") == (409, {"detail": f"{w.name} is busy; confirm to interrupt its turn"})
    assert [n.split("-")[0] for n in folders(w)] == ["v1"]


@pytest.mark.skipif(is_root(), reason="root reads a mode 000 file")
def test_restore_save_failure_removes_the_save_and_resumes_the_previous_conversation(sdk):
    """D16 (as D7): when the save of the current conversation fails, its folder is removed, no R files are left, w1
    resumes S2, and the call answers 500 "Restore of w1 failed: <reason>; w1 resumed on its conversation"."""
    w = make_w1(sdk)
    s2 = cleared(w, "v1")
    bad = w.project_dir / s2 / "tool-results" / "t2.txt"
    bad.parent.mkdir(parents=True)
    bad.write_text("big output")
    before = sorted(tree(w.project_dir))
    bad.chmod(0)
    try:
        status, body = restore(sdk, w.name, "v1")
    finally:
        bad.chmod(0o600)
    assert status == 500, body
    assert body["detail"].startswith(f"Restore of {w.name} failed: "), body
    assert body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    assert [n.split("-")[0] for n in folders(w)] == ["v1"]
    assert sorted(tree(w.project_dir)) == before
    assert wait_for(lambda: starts(sdk, s2) == ["new", "resume"], 10, 0.2), starts(sdk, s2)
    s = sdk.wait_session(w.name, {"running": True}, timeout=10)
    assert s["session_id"] == s2


def test_restore_runner_failure_keeps_save_and_copy_and_rolls_back(sdk):
    """D16 (as D8) with D12: when the runner of R does not run, the save v2 and the R files stay, a restore event then
    a rollback event are logged, w1 resumes S2, and the call answers 500 "Restore of w1 failed: <reason>; w1 resumed
    on its conversation"."""
    w = make_w1(sdk, FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    s2 = cleared(w, "v1")
    only_allow(sdk, w.s1, s2)
    status, body = restore(sdk, w.name, "v1")
    assert status == 500, body
    assert body["detail"].startswith(f"Restore of {w.name} failed: "), body
    assert body["detail"].endswith(f"; {w.name} {RESUMED}"), body
    assert meta(w, "v2")["session_id"] == s2
    events = conversations(sdk)[-2:]
    r = events[0]["session_id"]
    assert events == [
        {"type": "session_conversation", "name": w.name, "session_id": r, "previous": s2, "reason": "restore",
         "snapshot": "v2", "restored_from": "v1"},
        {"type": "session_conversation", "name": w.name, "session_id": s2, "previous": r, "reason": "rollback",
         "snapshot": None, "restored_from": None}]
    v1 = (folder_of(w, "v1") / f"{w.s1}.jsonl").read_bytes()
    assert w.transcript(r).read_bytes() == v1.replace(w.s1.encode(), r.encode())
    s = sdk.wait_session(w.name, {"running": True}, timeout=10)
    assert (s["session_id"], starts(sdk, s2)) == (s2, ["new", "resume"])
    assert screens_named(sdk, f"flotilla_{w.name}") == 1


# ---- D17-D19 readers follow the conversation (HTTP side)

def test_chat_reply_carries_the_conversation_id_and_shows_only_the_new_one(sdk):
    """D17: GET /api/sessions/w1/chat carries session_id S1; after a clear it carries S2 and holds none of S1's
    items."""
    w = make_w1(sdk)
    first = sdk.get_json(f"/api/sessions/{w.name}/chat")
    assert first.get("session_id") == w.s1
    assert any(i.get("text") == "start the parser" for i in first["items"])
    s2 = cleared(w)
    after = sdk.get_json(f"/api/sessions/{w.name}/chat")
    assert after.get("session_id") == s2
    assert [i for i in after["items"] if i.get("text") in ("start the parser", "Running it.")] == []


def image_on_s1(f, w: W1):
    f.fake_append(f"flotilla_{w.name}", [user_with_images(now_ts(), "see this", image_block(RED))])
    got = wait_for(lambda: [(n, i) for n, i in enumerate(f.get_json(f"/api/sessions/{w.name}/chat?limit=1000")["items"])
                            if i.get("images")], 10, 0.2)
    assert got, "no chat item with an image"
    index, item = got[0]
    return index, item["images"][0]["k"]


def test_image_with_another_conversation_id_is_404(sdk):
    """D18: an image request with ?c=<the current conversation> answers the image; with any other c, 404."""
    w = make_w1(sdk)
    index, k = image_on_s1(sdk, w)
    path = f"/api/sessions/{w.name}/chat/{index}/images/{k}"
    current = sdk.http(f"{path}?c={w.s1}")
    assert (current[0], current[2]) == (200, RED)
    assert sdk.http(f"{path}?c={uuid.uuid4()}")[0] == 404


def test_image_of_the_old_conversation_is_404_after_a_clear(sdk):
    """D18: after a clear, a request for an image of S1 (?c=S1) answers 404."""
    w = make_w1(sdk)
    index, k = image_on_s1(sdk, w)
    path = f"/api/sessions/{w.name}/chat/{index}/images/{k}"
    assert sdk.http(f"{path}?c={w.s1}")[0] == 200
    cleared(w)
    assert sdk.http(f"{path}?c={w.s1}")[0] == 404


def test_live_stream_works_after_a_clear(sdk):
    """D19: after a clear, a new /api/sessions/w1/live stream carries the new conversation's deltas."""
    w = make_w1(sdk)
    s2 = cleared(w)
    live = Live(sdk, w.name)
    try:
        assert live.resp.status == 200
        time.sleep(1)
        assert post(sdk, f"/api/sessions/{w.name}/send", {"text": "explain [hold]"})[0] == 200

        def deltas():
            return [(d.get("block"), d.get("text")) for d in live.data()
                    if isinstance(d, dict) and d.get("type") == "delta"]
        want = [("thinking", "pondering "), ("thinking", "it"), ("text", "ack: "), ("text", "explain [hold]")]
        assert wait_for(lambda: deltas() == want, 10, 0.2), (deltas(), live.lines[-10:])
        assert inbox(sdk, s2) == ["explain [hold]"]
    finally:
        live.close()


# ---- D20 usage

def usage_now(f, n):
    b = f.board()["sessions"][n]["usage"]
    tab = f.get_json(f"/api/sessions/{n}/usage")["total"]
    stats = {s["name"]: s for s in f.get_json("/api/stats").get("sessions", [])}.get(n, {})
    return b["tokens"], b["cost_usd"], tab["tokens"], stats.get("tokens")


def test_usage_counts_every_conversation_and_each_message_once(sdk):
    """D20: after a clear the board, Usage tab and /api/stats still count S1's tokens and cost, and add S2's; after a
    restore of v1 they do not count S1's messages again."""
    w = make_w1(sdk)
    quiet(5)
    tokens1, cost1, tab1, _ = usage_now(sdk, w.name)
    assert tokens1["input"] >= 100 and tab1 == tokens1
    s2 = cleared(w, "v1")
    quiet(5)
    tokens, cost, tab, stats = usage_now(sdk, w.name)
    assert (tokens, round(cost, 6), tab, stats) == (tokens1, round(cost1, 6), tokens1, tokens1)
    sdk.sdk_op(s2, {"op": "append", "records": [assistant(now_ts(), "msg-s2-1", [text("more")], usage(20, 10, 0, 0))]})
    grown = {**tokens1, "input": tokens1["input"] + 20, "output": tokens1["output"] + 10}
    assert sdk.wait_board(lambda b: b["sessions"][w.name]["usage"]["tokens"] == grown, timeout=10)[
        "sessions"][w.name]["usage"]["tokens"] == grown
    cost2 = sdk.board()["sessions"][w.name]["usage"]["cost_usd"]
    assert cost2 > cost1
    status, body = restore(sdk, w.name, "v1")
    assert status == 200, body
    quiet(5)
    tokens, cost, tab, stats = usage_now(sdk, w.name)
    assert (tokens, round(cost, 6), tab, stats) == (grown, round(cost2, 6), grown, grown)


DAY20 = "2026-11-10"


def hour20(h, minute):
    return f"{DAY20}T{h:02d}:{minute:02d}:00.000Z"


def zero_tokens(i, o):
    return {"input": i, "output": o, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0}


@dataclass
class ThreeIds:
    name: str
    a: str
    b: str


def on_b_by_session_state(f) -> ThreeIds:
    """A historical session logged by session_new on A, moved to B via session_state, converted to SDK via
    session_convert, and resumed on B."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    project_dir = f.claude_home / "projects" / "x"
    msg_a = assistant(hour20(1, 1), "msg-a-1", [text("on A")], usage(100, 50, 0, 0), sid=a)
    write_lines(project_dir / f"{a}.jsonl", [user_prompt(hour20(1, 0), "prompt on A", sid=a), msg_a])
    write_lines(project_dir / f"{b}.jsonl", [
        {**msg_a, "sessionId": b},
        user_prompt(hour20(1, 10), "prompt on B", sid=b),
        assistant(hour20(1, 11), "msg-b-1", [text("on B")], usage(7, 3, 0, 0), sid=b)])
    n = f.name()
    folder = f.base / "proj" / n
    folder.mkdir(parents=True)
    seed_events(f, [
        {"ts": "2026-11-01T10:00:00.000Z", "type": "session_new", "name": n, "agent": "claude",
         "screen": f"claude-{n}", "dir": str(folder), "session_id": a, "id": f"old-{n}", "role": "worker",
         "repo": None, "branch": None},
        {"ts": "2026-11-01T10:00:00.100Z", "type": "session_model", "name": n, "model": "sonnet"},
        {"ts": "2026-11-01T10:00:00.200Z", "type": "session_effort", "name": n, "effort": "high"},
        {"ts": "2026-11-01T10:01:00.000Z", "type": "session_state", "name": n, "running": True,
         "at_shell": False, "attached": False, "status": "idle", "session_id": b, "cwd": str(folder)},
        {"ts": "2026-11-01T10:02:00.000Z", "type": "session_convert", "name": n,
         "from_screen": f"claude-{n}", "to": "sdk"},
        {"ts": "2026-11-01T10:03:00.000Z", "type": "session_state", "name": n, "running": False,
         "at_shell": False, "attached": False, "status": "unknown", "session_id": b, "cwd": str(folder)},
    ])
    start(f)
    r = cli(f, "resume", n, timeout=LONG)
    assert r.returncode == 0, (r.stdout, r.stderr)
    s = f.wait_session(n, {"kind": "sdk", "running": True, "status": "idle", "session_id": b}, timeout=15)
    assert (s["kind"], s["session_id"]) == ("sdk", b), s
    assert wait_runner(f, b), "the runner on B does not answer"
    return ThreeIds(n, a, b)


def clear_to_c(f, t: ThreeIds) -> str:
    """Safe compact from B to C, then C gets a prompt and msg-c-1 (20 in, 10 out)."""
    assert clear(f, t.name)[0] == 200
    c = f.wait_board(lambda b: b["sessions"][t.name]["session_id"] not in (t.a, t.b), timeout=10)[
        "sessions"][t.name]["session_id"]
    f.sdk_op(c, {"op": "append", "records": [
        user_prompt(hour20(1, 20), "prompt on C", sid=c),
        assistant(hour20(1, 21), "msg-c-1", [text("on C")], usage(20, 10, 0, 0), sid=c)]})
    return c


ABC = zero_tokens(127, 63)


def test_usage_keeps_a_conversation_logged_only_by_session_state(sdk):
    """D10 / D20: across A (new), B (state poll) and C (compact), board, stats and hourly count each message once."""
    t = on_b_by_session_state(sdk)
    ab = zero_tokens(107, 53)
    assert sdk.wait_board(lambda b: b["sessions"][t.name]["usage"]["tokens"] == ab, timeout=10)[
        "sessions"][t.name]["usage"]["tokens"] == ab
    cost_ab = sdk.board()["sessions"][t.name]["usage"]["cost_usd"]
    clear_to_c(sdk, t)
    sdk.wait_board(lambda b: b["sessions"][t.name]["usage"]["tokens"] == ABC, timeout=10)
    quiet(3)
    got = sdk.board()["sessions"][t.name]["usage"]
    assert got["tokens"] == ABC
    assert got["cost_usd"] > cost_ab

    def stats_tokens():
        return {s["name"]: s for s in sdk.get_json("/api/stats").get("sessions", [])}.get(t.name, {}).get("tokens")

    def hours():
        status, _, body = sdk.http(f"/api/stats/hourly?from={DAY20}T01:00:00.000Z&to={DAY20}T01:59:59.999Z"
                                   f"&session={t.name}")
        assert status == 200, body[:300]
        return [(h["input"], h["output"], h["prompts"]) for h in json.loads(body)["hours"]]

    wait_for(lambda: stats_tokens() == ABC, 10, 0.3)
    quiet(3)
    assert stats_tokens() == ABC
    wait_for(lambda: hours() == [(127, 63, 3)], 10, 0.3)
    quiet(3)
    assert hours() == [(127, 63, 3)]


# ---- D21 CLI

def test_cli_clear_with_yes_prints_the_message(sdk):
    """D21: flotilla clear w1 --yes prints "cleared w1; saved v1" and exits 0."""
    w = make_w1(sdk)
    r = cli(sdk, "clear", w.name, "--yes", timeout=LONG)
    assert (r.returncode, r.stdout.strip()) == (0, f"cleared {w.name}; saved v1"), r.stderr
    assert [n.split("-")[0] for n in folders(w)] == ["v1"]


def test_cli_clear_prompt_and_interrupt(sdk):
    """D21: flotilla clear w1 --yes --prompt T --interrupt on a busy w1 interrupts, clears and sends T first."""
    w = make_w1(sdk)
    held_turn(sdk, w.name)
    r = cli(sdk, "clear", w.name, "--yes", "--prompt", "Read AGENTS.md", "--interrupt", timeout=LONG)
    assert (r.returncode, r.stdout.strip()) == (0, f"cleared {w.name}; saved v1"), r.stderr
    s2 = w.sid()
    assert wait_for(lambda: inbox(sdk, s2), 10, 0.2) == ["Read AGENTS.md"]
    assert controls(sdk, w.s1, "interrupt") != []


def test_cli_clear_without_yes_is_refused(sdk):
    """D21: without --yes, flotilla clear exits 2 with "refused: Safe compact needs --yes" and saves nothing."""
    w = make_w1(sdk)
    r = cli(sdk, "clear", w.name)
    assert (r.returncode, r.stderr.strip()) == (2, "refused: Safe compact needs --yes")
    assert snapshot_paths(sdk) == []


def test_cli_refused_inside_a_session_as_reload_is(sdk):
    """D21: with FLOTILLA_NAME set, flotilla clear, snapshots and restore are refused with the same exit code and text
    flotilla reload gives there, and nothing is saved or restored."""
    w = make_w1(sdk)
    s2 = cleared(w, "v1")
    paths = snapshot_paths(sdk)
    reload = cli(sdk, "reload", w.name, "--yes", FLOTILLA_NAME="w2")
    assert reload.returncode == 2, reload.stderr
    for command in (["clear", "--yes"], ["snapshots"], ["restore", "v1", "--yes"]):
        r = cli(sdk, command[0], w.name, *command[1:], FLOTILLA_NAME="w2", timeout=LONG)
        assert (r.returncode, r.stderr, r.stdout) == (reload.returncode, reload.stderr, ""), command
        assert (snapshot_paths(sdk), w.sid()) == (paths, s2)


def test_cli_refusal_exits_2_with_its_message(sdk):
    """D21: a refusal exits 2 with its message (here busy without --interrupt)."""
    w = make_w1(sdk)
    held_turn(sdk, w.name)
    r = cli(sdk, "clear", w.name, "--yes", timeout=LONG)
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: {w.name} is busy; confirm to interrupt its turn")


@pytest.mark.skipif(is_root(), reason="root reads a mode 000 file")
def test_cli_failure_exits_1(sdk):
    """D21 with D7: a failed clear exits 1 with the failure message."""
    w = make_w1(sdk)
    bad = w.project_dir / w.s1 / "tool-results" / "t1.txt"
    bad.chmod(0)
    try:
        r = cli(sdk, "clear", w.name, "--yes", timeout=LONG)
    finally:
        bad.chmod(0o600)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert r.stderr.strip().startswith(f"Safe compact of {w.name} failed: ")
    assert r.stderr.strip().endswith(f"; {w.name} {RESUMED}")


def hand_snapshot(f, fid, folder, sid, **fields):
    """A snapshot folder written by hand: <sid>.jsonl and a meta.json with these fields over defaults."""
    d = f.state / "snapshots" / fid / folder
    d.mkdir(mode=0o700, parents=True)
    (d / f"{sid}.jsonl").write_text('{"type": "user"}\n')
    m = {"version": folder.split("-")[0], "ts": None, "name": "w", "flotilla_id": fid, "driver": "claude",
         "session_id": sid, "restored_from": None, "project_dir": str(f.claude_home / "projects" / "x"),
         "model": "sonnet", "effort": "high", "context_pct": None, "cost_usd": None, "claude_version": None,
         "flotilla_commit": None, "reason": "clear", "files": 1, **fields}
    (d / "meta.json").write_text(json.dumps(m))
    return m


def test_cli_snapshots_prints_one_line_per_snapshot_newest_first(sdk):
    """D21: flotilla snapshots w1 prints `v2  2026-11-16 14:05 UTC  <session id>  ctx 41%  $3.20  clear` for
    context_pct 40.6 and cost_usd 3.204 (a rounded integer percent, cost with 2 decimals), then v1, whose null context
    and cost print `ctx -` and `$-`."""
    start(sdk)
    n, _ = sdk_new(sdk)
    r = cli(sdk, "snapshots", n)
    assert (r.returncode, r.stdout.strip()) == (0, f"no snapshots of {n}"), r.stderr
    fid = sdk.board()["sessions"][n]["id"]
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    hand_snapshot(sdk, fid, "v1-20261115-090000", a, ts="2026-11-15T09:00:00Z", reason="restore")
    hand_snapshot(sdk, fid, "v2-20261116-140509", b, ts="2026-11-16T14:05:09Z", context_pct=40.6, cost_usd=3.204)
    r = cli(sdk, "snapshots", n)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [f"v2  2026-11-16 14:05 UTC  {b}  ctx 41%  $3.20  clear",
                                     f"v1  2026-11-15 09:00 UTC  {a}  ctx -  $-  restore"]


def test_snapshots_route_lists_hand_written_meta(sdk):
    """D11 with D19: the list item of a hand-written snapshot carries its meta.json values and bytes, and
    handoff_reason null."""
    start(sdk)
    n, _ = sdk_new(sdk)
    fid = sdk.board()["sessions"][n]["id"]
    sid = str(uuid.uuid4())
    m = hand_snapshot(sdk, fid, "v1-20261116-140509", sid, ts="2026-11-16T14:05:09Z", context_pct=41, cost_usd=3.2)
    got = sdk.get_json(f"/api/sessions/{n}/snapshots")
    assert [{k: v for k, v in i.items() if k not in ("bytes", "handoff", "handoff_reason")} for i in got] == [
        {k: m[k] for k in LIST_KEYS}]
    assert got[0]["handoff"] is False  # H4: no handoff.md in this hand-written snapshot
    assert got[0]["handoff_reason"] is None  # D19: no failed handoff saved this snapshot
    assert got[0]["bytes"] in snapshot_bytes(sdk.state / "snapshots" / fid / "v1-20261116-140509")


def test_cli_restore_with_yes_prints_the_message(sdk):
    """D21: flotilla restore w1 v1 --yes prints "restored w1 to v1; saved v2" and exits 0."""
    w = make_w1(sdk)
    s2 = cleared(w, "v1")
    r = cli(sdk, "restore", w.name, "v1")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: restore needs --yes")
    assert (w.sid(), [n.split("-")[0] for n in folders(w)]) == (s2, ["v1"])
    r = cli(sdk, "restore", w.name, "v1", "--yes", timeout=LONG)
    assert (r.returncode, r.stdout.strip()) == (0, f"restored {w.name} to v1; saved v2"), r.stderr


# ---- D22 capability

def test_snapshots_capability_is_true_for_claude_and_antigravity():
    """D22 (safe-clear-agy D1): snapshots is in CAPABILITIES; it is true for ClaudeDriver and AntigravityDriver."""
    assert "snapshots" in CAPABILITIES
    assert (ClaudeDriver.capabilities().get("snapshots"), AntigravityDriver.capabilities().get("snapshots")) == (
        True, True)


def test_board_capabilities_carry_snapshots(sdk):
    """D22: a Claude SDK session's board capabilities have snapshots true."""
    start(sdk)
    n, _ = sdk_new(sdk)
    assert sdk.board()["sessions"][n]["capabilities"].get("snapshots") is True


# ---- D26

def test_forget_leaves_the_snapshots(sdk):
    """D26: stopping and forgetting w1 leaves state/snapshots/<F>/ as it was."""
    w = make_w1(sdk)
    cleared(w, "v1")
    kept = tree(w.root)
    assert post(sdk, f"/api/sessions/{w.name}/stop")[0] == 200
    sdk.wait_session(w.name, {"running": False}, timeout=15)
    assert wait_for(lambda: sdk.runner_pid(w.name) is None, 10, 0.2)
    assert post(sdk, f"/api/sessions/{w.name}/forget")[0] == 200
    assert w.name not in sdk.board()["sessions"]
    assert tree(w.root) == kept


# ---- D25 property, and copy_as refusing to overwrite (Interface)

S1 = "11111111-2222-4333-8444-555555555555"
R = "99999999-8888-4777-8666-555555555555"
NAME_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
names = st.text(NAME_CHARS, min_size=1, max_size=12).filter(lambda s: s not in (".", ".."))
file_names = st.one_of(names, names.map(lambda s: s + ".jsonl"))
contents = st.lists(st.one_of(st.binary(max_size=40), st.just(S1.encode())), max_size=6).map(b"".join)
rel_paths = st.tuples(st.lists(names, max_size=3), file_names).map(lambda t: (*t[0], t[1]))


def no_prefix_clash(paths):
    """No path is a folder of another (a file and a folder of the same name cannot both exist)."""
    keys = {p for p in paths}
    return not any(p[:k] in keys for p in keys for k in range(1, len(p)))


folder_content = st.dictionaries(rel_paths, contents, max_size=50).filter(no_prefix_clash)


@given(files=folder_content, transcript=contents, empty_folder=st.booleans())
def test_property_copy_conversation_then_copy_as(files, transcript, empty_folder):
    """D25: for any folder content (names from [A-Za-z0-9._-], up to 3 levels, any bytes, 0-50 files under S1/, plus
    S1.jsonl), copy_conversation copies the same relative paths with the same bytes and returns their number, and
    copy_as of that copy to R makes the same paths with S1 renamed to R: each .jsonl equals its source with every S1
    replaced by R, every other file is byte-identical."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        project, dest, target = base / "project", base / "snap", base / "target"
        for d in (project, dest, target):
            d.mkdir()
        source = {f"{S1}.jsonl": transcript, **{f"{S1}/" + "/".join(p): data for p, data in files.items()}}
        for rel, data in source.items():
            (project / rel).parent.mkdir(parents=True, exist_ok=True)
            (project / rel).write_bytes(data)
        if not files and empty_folder:
            (project / S1).mkdir()
        count = snapshots.copy_conversation(project, S1, dest)
        assert (count, tree(dest)) == (len(source), source)
        snapshots.copy_as(dest, S1, target, R)
        want = {R + rel[len(S1):]: data.replace(S1.encode(), R.encode()) if rel.endswith(".jsonl") else data
                for rel, data in source.items()}
        assert tree(target) == want
        assert tree(dest) == source


def test_copy_as_refuses_to_overwrite_an_existing_file(tmp_path):
    """Interface (copy_as refuses to overwrite) with D13 boundaries: when <new_id>.jsonl already exists, copy_as raises
    and leaves it as it was."""
    snap, project = tmp_path / "snap", tmp_path / "project"
    (snap / S1).mkdir(parents=True)
    (snap / f"{S1}.jsonl").write_bytes(f'{{"sessionId": "{S1}"}}\n'.encode())
    (snap / S1 / "notes.txt").write_bytes(b"x")
    project.mkdir()
    (project / f"{R}.jsonl").write_bytes(b"already here\n")
    with pytest.raises((OSError, control.Refused, control.Failed)):
        snapshots.copy_as(snap, S1, project, R)
    assert (project / f"{R}.jsonl").read_bytes() == b"already here\n"


def test_copy_conversation_without_a_folder_copies_the_transcript(tmp_path):
    """D25 edge (0 files under S1/, no S1/ folder at all): copy_conversation copies S1.jsonl alone and returns 1."""
    project, dest = tmp_path / "project", tmp_path / "snap"
    project.mkdir()
    dest.mkdir()
    (project / f"{S1}.jsonl").write_bytes(b"line\n")
    assert snapshots.copy_conversation(project, S1, dest) == 1
    assert tree(dest) == {f"{S1}.jsonl": b"line\n"}
