"""specs/restore-shared-conv.md D1-D14: a Restore that would resume a native conversation another board session runs is
refused (409, exit 2) before anything is stopped.

Serve tests (D1-D5, D7, D12) reproduce the spec's setup on the ACP fake: A is Safe compacted to v1 (no conversation
DB), then B is taken over from an agy screen holding presence/<a1>.lock. Unit tests (D6, D9, D10, D11, D13, D14) build
a Server in tmp_path, or call the drivers directly.
"""

import ast
import asyncio
import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from acp_fake import acp_op, acp_requests, acp_sid_of
from conftest import needs_screen, wait_for
from ctl_fixtures import cli, held_turn, post
from test_safe_clear import LONG, restore
from test_safe_clear_agy import (  # noqa: F401 (agy is the fixture)
    agy,
    agy_cleared,
    agy_restored,
    agy_meta,
    create_conversation_db,
    make_agy_session,
)

from flotilla import control
from flotilla.lifecycle import snapshots
from flotilla.drivers import DRIVERS
from flotilla.drivers.antigravity import AntigravityDriver
from flotilla.drivers.base import Driver
from flotilla.drivers.claude import ClaudeDriver
from flotilla.drivers.codex import CodexDriver
from flotilla.infra.host import Processes
from flotilla.server import Config, Server

SAME_AS_SID = "same-as-sid"


# ---- shared serve setup: A Safe compacted to v1, B taken over on A's old ACP id a1


@dataclass
class Repro:
    A: str  # the restoring session
    s1: str  # A's first session id (conversation of v1)
    s2: str  # A's session id after the Safe compact
    fid: str  # A's flotilla id
    a1: str  # A's first ACP id, the one B takes over
    a2: str  # the ACP id A runs on after the Safe compact
    B: str  # the taken-over holder of a1


def take_over_holder(f, a1: str) -> str:
    """B: a second Antigravity SDK session on the board whose state/antigravity/<sid>.json points at ACP conversation a1."""
    n, sid_b, _, _ = make_agy_session(f)
    assert post(f, f"/api/sessions/{n}/stop", timeout=LONG)[0] == 200
    f.wait_session(n, {"running": False}, timeout=LONG)
    assert wait_for(lambda: f.runner_pid(n) is None, LONG, 0.2)
    meta_path = agy_meta(f.state, sid_b)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps({"acp_session_id": a1}))
    assert post(f, f"/api/sessions/{n}/resume", timeout=LONG)[0] == 200
    s = f.wait_session(n, {"running": True, "status": "idle"}, timeout=LONG)
    assert s and s["running"] is True, s
    return n


def reproduction(f) -> Repro:
    A, s1, fid, a1 = make_agy_session(f)
    s2 = agy_cleared(f, A, "v1")
    a2 = acp_sid_of(f, s2)
    v1 = next((f.state / "snapshots" / fid).glob("v1-*"))
    assert not (v1 / "agy").exists(), "v1 must hold no conversation DB (the ACP fake writes none)"
    B = take_over_holder(f, a1)
    return Repro(A=A, s1=s1, s2=s2, fid=fid, a1=a1, a2=a2, B=B)


def nothing_changed_view(f, r: Repro) -> dict:
    """Everything the spec's 'Nothing changed' lists, as values to compare before and after a request."""
    sessions = f.board()["sessions"]
    a = sessions[r.A]
    b = sessions.get(r.B)
    events = [
        e["type"]
        for e in f.events()
        if e.get("type") in ("session_conversation", "runner_starting")
        and (e.get("name") == r.A or e.get("session") == r.fid)
    ]
    return {
        "A": (a["session_id"], a["running"], a["status"]),
        "A runner pid": f.runner_pid(r.A),
        "B": None if b is None else (b["session_id"], b["running"]),
        "session/close a2": len(acp_requests(f, r.a2, "session/close")),
        "session/cancel a2": len(acp_requests(f, r.a2, "session/cancel")),
        "session/resume a1": len(acp_requests(f, r.a1, "session/resume")),
        "A events": events,
        "snapshots of A": sorted(p.name for p in (f.state / "snapshots" / r.fid).iterdir()),
        "state/antigravity": sorted(p.name for p in (f.state / "antigravity").iterdir()),
    }


def conflict_detail(r: Repro) -> dict:
    return {"detail": f"conversation {r.a1} is already on the board as {r.B}"}


# ---- D1: the Restore answers 409 with the conflict and changes nothing


@needs_screen
def test_d1_restore_refused_409_with_holder_and_nothing_changes(agy):
    """D1: POST restore {} of A to v1 while B holds a1 answers 409 "conversation a1 is already on the board as B"; A,
    B, the runner pid, the ACP counts, the snapshots and the event log stay as they were."""
    f, _ = agy
    r = reproduction(f)
    before = nothing_changed_view(f, r)
    assert restore(f, r.A, "v1", {}) == (409, conflict_detail(r))
    assert nothing_changed_view(f, r) == before


# ---- D2: the CLI exits 2 with the refusal


@needs_screen
def test_d2_cli_restore_refused_exit_2_and_nothing_changes(agy):
    """D2: flotilla restore A v1 --yes exits 2 and prints "refused: conversation a1 is already on the board as B";
    nothing changes."""
    f, agy_home = agy
    r = reproduction(f)
    before = nothing_changed_view(f, r)
    res = cli(f, "restore", r.A, "v1", "--yes", timeout=LONG, FLOTILLA_AGY_HOME=str(agy_home))
    want = f"refused: conversation {r.a1} is already on the board as {r.B}"
    assert (res.returncode, (res.stdout + res.stderr).strip()) == (2, want), (res.stdout, res.stderr)
    assert nothing_changed_view(f, r) == before


# ---- D3: a busy A is not interrupted by a refused interrupting restore


@needs_screen
def test_d3_busy_restore_with_interrupt_refused_and_turn_not_interrupted(agy):
    """D3: with A busy, POST restore {"interrupt": true} answers 409 with the conflict detail; A stays busy, no
    session/cancel reaches a2, nothing else changes; releasing the hold then ends the turn normally."""
    f, _ = agy
    r = reproduction(f)
    held_turn(f, r.A)
    before = nothing_changed_view(f, r)
    assert before["A"][2] == "busy", before["A"]
    assert restore(f, r.A, "v1", {"interrupt": True}) == (409, conflict_detail(r))
    assert nothing_changed_view(f, r) == before
    assert acp_requests(f, r.a2, "session/cancel") == []

    acp_op(f, r.a2, {"op": "release"})
    s = f.wait_session(r.A, {"status": "idle", "running": True}, timeout=20)
    assert s and s["session_id"] == r.s2, s
    assert acp_requests(f, r.a2, "session/cancel") == []


# ---- D4: a stopped holder still holds its conversation


@needs_screen
def test_d4_stopped_holder_still_refuses_and_stays_stopped(agy):
    """D4: with B stopped (running false), the restore still answers 409 with the conflict detail; nothing changes and
    B stays stopped."""
    f, _ = agy
    r = reproduction(f)
    assert post(f, f"/api/sessions/{r.B}/stop", timeout=LONG)[0] == 200
    f.wait_session(r.B, {"running": False}, timeout=LONG)
    before = nothing_changed_view(f, r)
    assert restore(f, r.A, "v1", {}) == (409, conflict_detail(r))
    after = nothing_changed_view(f, r)
    assert after == before
    assert after["B"][1] is False


# ---- D5: a forgotten holder no longer holds the conversation


@needs_screen
def test_d5_forgotten_holder_lets_restore_resume_a1(agy):
    """D5: with B stopped and forgotten, the restore answers 200 "restored A to v1; saved v2" and A runs on a new s3
    whose <s3>.json has acp_session_id a1."""
    f, _ = agy
    r = reproduction(f)
    assert post(f, f"/api/sessions/{r.B}/stop", timeout=LONG)[0] == 200
    f.wait_session(r.B, {"running": False}, timeout=LONG)
    assert wait_for(lambda: f.runner_pid(r.B) is None, LONG, 0.2)
    assert post(f, f"/api/sessions/{r.B}/forget")[0] == 200
    assert r.B not in f.board()["sessions"]

    s3 = agy_restored(f, r.A, "v1", saved="v2")
    assert s3 not in (r.s1, r.s2)
    assert agy_meta(f.state, s3).exists()
    assert json.loads(agy_meta(f.state, s3).read_text())["acp_session_id"] == r.a1


# ---- D7: a restoring session is never its own holder


@needs_screen
def test_d7_without_other_holder_restore_twice_resumes_a1_each_time(agy):
    """D7: with no other board session on a1, restore A to v1 answers 200 "restored A to v1; saved v2" (A on s3, ACP
    a1), and restoring v1 again answers 200 "restored A to v1; saved v3" (A on s4, ACP a1)."""
    f, _ = agy
    A, s1, _, a1 = make_agy_session(f)
    s2 = agy_cleared(f, A, "v1")

    s3 = agy_restored(f, A, "v1", saved="v2")
    assert json.loads(agy_meta(f.state, s3).read_text())["acp_session_id"] == a1

    s4 = agy_restored(f, A, "v1", saved="v3")
    assert s4 not in (s1, s2, s3)
    assert json.loads(agy_meta(f.state, s4).read_text())["acp_session_id"] == a1


# ---- D12: refusal order


@needs_screen
def test_d12_busy_refusal_comes_before_the_conflict(agy):
    """D12: with B holding a1 and A busy, POST restore {} answers the busy refusal "A is busy; confirm to interrupt
    its turn", not the conflict; nothing changes."""
    f, _ = agy
    r = reproduction(f)
    held_turn(f, r.A)
    before = nothing_changed_view(f, r)
    assert restore(f, r.A, "v1", {}) == (409, {"detail": f"{r.A} is busy; confirm to interrupt its turn"})
    assert nothing_changed_view(f, r) == before


@needs_screen
def test_d12_unknown_snapshot_answers_404_before_the_conflict(agy):
    """D12: with B holding a1, POST restore of an unknown snapshot v9 answers 404 "unknown snapshot v9 of A", not the
    conflict; nothing changes."""
    f, _ = agy
    r = reproduction(f)
    before = nothing_changed_view(f, r)
    assert restore(f, r.A, "v9", {}) == (404, {"detail": f"unknown snapshot v9 of {r.A}"})
    assert nothing_changed_view(f, r) == before


# ---- D9: AntigravityDriver.restore_reuses, read-only, equal to what restore_snapshot writes


def everything(root: Path | None):
    """Every path under root with its bytes (None for a folder), so a write of any kind shows."""
    if root is None:
        return None
    return sorted(
        (p.relative_to(root).as_posix(), None if p.is_dir() else p.read_bytes()) for p in root.rglob("*")
    )


def build_snapshot(tmp_path: Path, meta: bytes | None, db: bool, with_home: bool):
    """A snapshot folder src holding <sid>.jsonl, optional <sid>.json and agy/acp-x.db, and an agy_home folder."""
    sid = str(uuid.uuid4())
    src = tmp_path / "snap"
    src.mkdir()
    (src / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "sessionId": sid}) + "\n")
    if meta is not None:
        (src / f"{sid}.json").write_bytes(meta)
    if db:
        create_conversation_db(src / "agy" / "acp-x.db", "acp-x")
    home = tmp_path / "agy_home"
    home.mkdir()
    return sid, src, (home if with_home else None)


def written_acp_id(tmp_path: Path, src: Path, sid: str, home: Path | None) -> str:
    """Run restore_snapshot on copies of src and home; return the acp_session_id it wrote."""
    work = tmp_path / "restore-copy"
    work.mkdir()
    src_copy = work / "src"
    shutil.copytree(src, src_copy)
    home_copy = None
    if home is not None:
        home_copy = work / "home"
        shutil.copytree(home, home_copy)
    project = work / "project"
    project.mkdir()
    new_id = str(uuid.uuid4())
    AntigravityDriver.restore_snapshot(src_copy, sid, project, new_id, agy_home=home_copy)
    return json.loads((project / f"{new_id}.json").read_text())["acp_session_id"]


READABLE = [
    pytest.param(b'{"acp_session_id": "acp-x"}', False, True, "acp-x", id="json-no-db-with-home"),
    pytest.param(b'{"acp_session_id": "acp-x"}', False, False, "acp-x", id="json-no-db-no-home"),
    pytest.param(b'{"acp_session_id": "acp-x"}', True, True, None, id="json-db-with-home-fresh-id"),
    pytest.param(b'{"acp_session_id": "acp-x"}', True, False, "acp-x", id="json-db-no-home"),
    pytest.param(None, False, True, SAME_AS_SID, id="no-json-is-sid"),
    pytest.param(b"{}", False, True, SAME_AS_SID, id="empty-object-is-sid"),
    pytest.param(b'{"acp_session_id": ""}', False, True, SAME_AS_SID, id="empty-acp-is-sid"),
]

@pytest.mark.parametrize("meta, db, with_home, expected", READABLE)
def test_d9_restore_reuses_is_what_restore_snapshot_writes(tmp_path, meta, db, with_home, expected):
    """D9: restore_reuses returns "acp-x" when <sid>.json names it and the copy keeps it (no agy/<acp-x>.db, or no
    agy_home); None when agy/acp-x.db exists and agy_home is a folder (the restore clones under a fresh id); the sid when
    <sid>.json is missing or names no id. Each value equals the acp_session_id restore_snapshot writes, or differs from
    "acp-x" when it is None."""
    sid, src, home = build_snapshot(tmp_path, meta, db, with_home)
    got = AntigravityDriver.restore_reuses(src, sid, agy_home=home)
    if expected == SAME_AS_SID:
        expected = sid
    assert got == expected
    written = written_acp_id(tmp_path, src, sid, home)
    if got is None:
        assert written != "acp-x", written
    else:
        assert written == got


@pytest.mark.parametrize("meta, db, with_home", [
    pytest.param(b"not json at all", False, True, id="not-json"),
    pytest.param(b'["acp-x"]', False, True, id="json-list"),
    pytest.param(b'["acp-x"]', True, False, id="json-list-db-no-home"),
])
def test_d9_unreadable_meta_gives_none(tmp_path, meta, db, with_home):
    """D9: a <sid>.json that is not JSON, or a JSON list, gives None (the restore itself then fails as today)."""
    sid, src, home = build_snapshot(tmp_path, meta, db, with_home)
    assert AntigravityDriver.restore_reuses(src, sid, agy_home=home) is None


@pytest.mark.parametrize("meta", [b"not json at all", b'["acp-x"]'])
def test_d9_restore_reuses_writes_nothing(tmp_path, meta):
    """D9: restore_reuses writes nothing: the trees of src and agy_home are byte-identical before and after, for a
    readable and an unreadable meta file."""
    sid, src, home = build_snapshot(tmp_path, meta, True, True)
    before_src, before_home = everything(src), everything(home)
    AntigravityDriver.restore_reuses(src, sid, agy_home=home)
    AntigravityDriver.restore_reuses(src, sid, agy_home=None)
    assert everything(src) == before_src
    assert everything(home) == before_home


# ---- D10: AntigravityDriver.native_conversation


def write_state(state: Path, sid: str, text: bytes) -> None:
    folder = state / "antigravity"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.json").write_bytes(text)


@pytest.mark.parametrize(
    "text, want",
    [
        pytest.param(b'{"acp_session_id": "acp-y"}', "acp-y", id="acp-id"),
        pytest.param(None, None, id="missing-file"),
        pytest.param(b"not json", None, id="not-json"),
        pytest.param(b'["acp-y"]', None, id="json-list"),
        pytest.param(b'{"session_id": "s"}', None, id="no-acp-key"),
        pytest.param(b'{"acp_session_id": ""}', None, id="empty-acp"),
    ],
)
def test_d10_native_conversation_reads_acp_session_id(tmp_path, text, want):
    """D10: native_conversation gives state/antigravity/<sid>.json's acp_session_id, and None for a missing file, a
    file that is not JSON, a JSON list, or a missing or empty acp_session_id."""
    state = tmp_path / "state"
    sid = str(uuid.uuid4())
    if text is not None:
        write_state(state, sid, text)
    assert AntigravityDriver.native_conversation(state, sid) == want


def test_d10_native_conversation_writes_nothing(tmp_path):
    """D10: native_conversation writes nothing: the state tree is byte-identical before and after."""
    state = tmp_path / "state"
    sid = str(uuid.uuid4())
    write_state(state, sid, b'{"acp_session_id": "acp-y"}')
    before = everything(state)
    AntigravityDriver.native_conversation(state, sid)
    AntigravityDriver.native_conversation(state, str(uuid.uuid4()))
    assert everything(state) == before


# ---- D11: the base class answers None, Claude and Codex inherit it


def test_d11_base_driver_answers_none(tmp_path):
    """D11: Driver.native_conversation and Driver.restore_reuses return None."""
    assert Driver.native_conversation(tmp_path, "s1") is None
    assert Driver.restore_reuses(tmp_path, "s1", None) is None


@pytest.mark.parametrize("driver", [ClaudeDriver, CodexDriver])
def test_d11_claude_and_codex_inherit_both_methods(tmp_path, driver):
    """D11 / import D22: ClaudeDriver inherits both native_conversation and restore_reuses; CodexDriver inherits
    restore_reuses (it overrides native_conversation for thread_id lookup), so their Restore is never refused by
    restore_reuses."""
    if driver is ClaudeDriver:
        assert "native_conversation" not in vars(driver)
    assert "restore_reuses" not in vars(driver)
    assert driver.native_conversation(tmp_path, "s1") is None
    assert driver.restore_reuses(tmp_path, "s1", None) is None


# ---- D13: snapshots.py is agent-neutral; the check goes through the driver methods only


def test_d13_snapshots_module_names_no_driver():
    """D13: flotilla/lifecycle/snapshots.py has no driver name as a string ("antigravity", "agy", "codex", "claude") and imports no
    concrete driver module or class."""
    tree = ast.parse(Path(snapshots.__file__).read_text())
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert not strings & {"antigravity", "agy", "codex", "claude"}
    forbidden_modules = {"flotilla.drivers.antigravity", "flotilla.drivers.claude", "flotilla.drivers.codex"}
    forbidden_names = {"AntigravityDriver", "ClaudeDriver", "CodexDriver"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in forbidden_modules, node.module
            assert not {a.name for a in node.names} & forbidden_names, [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            assert not {a.name for a in node.names} & forbidden_modules


class ReusingDriver(Driver):
    """A snapshot driver whose restore_reuses and native_conversation answers are set per test."""

    name = "custom"
    CAPABILITIES = {"snapshots": True}
    reuse: str | None = None
    natives: dict[str, str] = {}

    @classmethod
    def chat_source(cls, claude_home, session_id, state=None):
        from flotilla.drivers.antigravity import AntigravityTranscripts

        return AntigravityTranscripts(state, session_id)

    @classmethod
    def conversation_dir(cls, claude_home, session_id, state):
        folder = state / "custom"
        return folder if (folder / f"{session_id}.dat").is_file() else None

    @classmethod
    def save_snapshot(cls, project_dir, session_id, dest, agy_home=None):
        (dest / f"{session_id}.dat").write_bytes((project_dir / f"{session_id}.dat").read_bytes())
        return 1, "custom-1.0"

    @classmethod
    def restore_snapshot(cls, src, session_id, project_dir, new_id, agy_home=None):
        (project_dir / f"{new_id}.dat").write_bytes((src / f"{session_id}.dat").read_bytes())

    @classmethod
    def native_conversation(cls, state, session_id):
        return cls.natives.get(session_id)

    @classmethod
    def restore_reuses(cls, src, session_id, agy_home=None):
        return cls.reuse

    async def start(self, config):
        pass

    async def resume(self, session_ref):
        pass

    async def send(self, text, images):
        pass

    async def peer(self, text, meta):
        pass

    async def interrupt(self):
        pass

    async def stop(self):
        pass

    async def set_model(self, model):
        pass

    async def answer(self, question_id, answers):
        pass

    def open_questions(self):
        return []

    async def subagent_send(self, agent_id, text, send_id):
        return "main"

    async def stop_subagent(self, agent_id):
        pass


def custom_board(tmp_path: Path, monkeypatch, sessions: dict[str, str], natives: dict[str, str], reuse: str | None):
    """A Server whose board holds one running, idle custom-driver session per name -> session id. The custom driver
    answers native_conversation from natives and restore_reuses with reuse, for this test only. The caller runs
    safe_clear for the restoring session to make v1."""
    driver_cls = type("CustomReuse", (ReusingDriver,), {"natives": dict(natives), "reuse": reuse})
    monkeypatch.setitem(DRIVERS, "custom", driver_cls)
    base = tmp_path / "board"
    base.mkdir()
    claude_home = base / "ch"
    (claude_home / "projects" / "x").mkdir(parents=True)
    harness = base / "harness.md"
    harness.write_text("rules\n")
    dist = base / "dist"
    dist.mkdir()
    server = Server(
        Config(
            home=base / "h",
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
            agy_home=base / "ah",
        )
    )
    for i, (name, sid) in enumerate(sessions.items()):
        server.log.append(
            {
                "ts": f"2026-11-16T10:00:{i:02d}.000Z",
                "type": "session_new",
                "id": uuid.uuid4().hex,
                "name": name,
                "agent": "custom",
                "driver": "custom",
                "kind": "sdk",
                "screen": f"flotilla_{name}",
                "dir": str(base / name),
                "session_id": sid,
                "role": "worker",
            }
        )
        server.log.append(
            {
                "ts": f"2026-11-16T10:01:{i:02d}.000Z",
                "type": "session_state",
                "name": name,
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": sid,
                "cwd": str(base / name),
            }
        )
    custom_dir = server.config.state / "custom"
    custom_dir.mkdir(parents=True)
    return server, custom_dir


def patch_runner_calls(monkeypatch, stops: list) -> None:
    """Replace the runner boundary of snapshots: live, start, running_again, stop (recorded in stops)."""

    async def fake_live(srv, name):
        return control.Live(name, srv.log.board["sessions"][name], {"pid": 1}, 2, Processes())

    async def fake_start_runner(*args, **kwargs):
        return None

    async def fake_running_again(srv, name):
        return True

    async def fake_stop_runner(*args, **kwargs):
        stops.append((args, kwargs))
        return []

    monkeypatch.setattr(snapshots, "live", fake_live)
    monkeypatch.setattr(snapshots, "start_runner", fake_start_runner)
    monkeypatch.setattr(snapshots, "running_again", fake_running_again)
    monkeypatch.setattr(snapshots, "stop_runner", fake_stop_runner)


def safe_clear_restoring(server, custom_dir: Path, name: str, s1: str) -> None:
    """Safe compact the restoring session `name` (its conversation s1) so that v1 exists."""
    (custom_dir / f"{s1}.dat").write_bytes(b"custom-payload")
    msg, ver = asyncio.run(snapshots.safe_clear(server, name))
    assert (msg, ver) == (f"cleared {name}; saved v1", "v1")


# ---- D6: holders are found in sorted name order; the refusal names the first


def test_d6_conversation_holder_is_first_by_sorted_name(tmp_path, monkeypatch):
    """D6: with board sessions zed and bob both giving a1 from native_conversation, conversation_holder(server, "A",
    "a1") is "bob", the first in sorted name order."""
    s_a, s_zed, s_bob = (str(uuid.uuid4()) for _ in range(3))
    server, _ = custom_board(
        tmp_path, monkeypatch, {"A": s_a, "zed": s_zed, "bob": s_bob}, {s_zed: "a1", s_bob: "a1"}, reuse="a1"
    )
    assert snapshots.conversation_holder(server, "A", "a1") == "bob"


def test_d6_refusal_names_the_first_sorted_holder(tmp_path, monkeypatch):
    """D6: the Refused text of a restore that would resume a1, with zed and bob both holding it, is "conversation a1 is
    already on the board as bob"; nothing is stopped."""
    s_a, s_zed, s_bob = (str(uuid.uuid4()) for _ in range(3))
    server, custom_dir = custom_board(
        tmp_path, monkeypatch, {"A": s_a, "zed": s_zed, "bob": s_bob}, {s_zed: "a1", s_bob: "a1"}, reuse="a1"
    )
    stops: list = []
    patch_runner_calls(monkeypatch, stops)
    safe_clear_restoring(server, custom_dir, "A", s_a)
    stops.clear()
    with pytest.raises(control.Refused) as exc:
        asyncio.run(snapshots.restore(server, "A", "v1"))
    assert str(exc.value) == "conversation a1 is already on the board as bob"
    assert stops == []


# ---- D13 (dispatch): snapshots.restore refuses through the driver methods, before stop_runner


def test_d13_restore_refuses_through_driver_methods_before_stop_runner(tmp_path, monkeypatch):
    """D13: a custom driver whose restore_reuses returns "n-1" and whose native_conversation gives "n-1" for board
    session X makes snapshots.restore raise Refused "conversation n-1 is already on the board as X" before
    stop_runner is called."""
    s_a, s_x = str(uuid.uuid4()), str(uuid.uuid4())
    server, custom_dir = custom_board(tmp_path, monkeypatch, {"A": s_a, "X": s_x}, {s_x: "n-1"}, reuse="n-1")
    stops: list = []
    patch_runner_calls(monkeypatch, stops)
    safe_clear_restoring(server, custom_dir, "A", s_a)
    stops.clear()
    with pytest.raises(control.Refused) as exc:
        asyncio.run(snapshots.restore(server, "A", "v1"))
    assert str(exc.value) == "conversation n-1 is already on the board as X"
    assert stops == []


# ---- D14: conversation_holder


def antigravity_board(tmp_path: Path, monkeypatch):
    """Board: A (restoring, its own conversation a1), B (antigravity, a1), D (a screen session, no driver), E (Claude)
    and G (an antigravity session with no session id). Returns (server, sids)."""
    base = tmp_path / "board"
    base.mkdir()
    claude_home = base / "ch"
    (claude_home / "projects" / "x").mkdir(parents=True)
    harness = base / "harness.md"
    harness.write_text("rules\n")
    dist = base / "dist"
    dist.mkdir()
    server = Server(
        Config(
            home=base / "h",
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
            agy_home=base / "ah",
        )
    )
    sids = {k: str(uuid.uuid4()) for k in ("A", "B", "D", "E", "G")}
    ts = iter(f"2026-11-16T11:00:{i:02d}.000Z" for i in range(100))

    def add(name, driver, kind, sid, screen):
        server.log.append(
            {
                "ts": next(ts),
                "type": "session_new",
                "id": uuid.uuid4().hex,
                "name": name,
                "agent": driver or "claude",
                **({"driver": driver} if driver else {}),
                "kind": kind,
                "screen": screen,
                "dir": str(base / name),
                "session_id": sid,
                "role": "worker",
            }
        )
        server.log.append(
            {
                "ts": next(ts),
                "type": "session_state",
                "name": name,
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": sid,
                "cwd": str(base / name),
            }
        )

    add("A", "antigravity", "sdk", sids["A"], "flotilla_A")
    add("B", "antigravity", "sdk", sids["B"], "flotilla_B")
    add("D", None, "screen", sids["D"], "agy-D")
    add("E", "claude", "sdk", sids["E"], "flotilla_E")
    add("G", "antigravity", "sdk", None, "flotilla_G")
    state = server.config.state
    write_state(state, sids["A"], b'{"acp_session_id": "a1"}')
    write_state(state, sids["B"], b'{"acp_session_id": "a1"}')
    write_state(state, sids["D"], b'{"acp_session_id": "a1"}')
    return server, sids


def test_d14_holder_is_the_other_session_with_the_conversation(tmp_path, monkeypatch):
    """D14: with A (restoring), B (native a1), D (a screen session), E (Claude) and G (no session id) on the board,
    conversation_holder(server, "A", "a1") is "B", and for "zz" it is None."""
    server, _ = antigravity_board(tmp_path, monkeypatch)
    assert snapshots.conversation_holder(server, "A", "a1") == "B"
    assert snapshots.conversation_holder(server, "A", "zz") is None


def test_d14_restoring_session_alone_holding_the_conversation_gives_none(tmp_path, monkeypatch):
    """D14: when only A itself gives a1 (B holds another id), conversation_holder(server, "A", "a1") is None."""
    server, sids = antigravity_board(tmp_path, monkeypatch)
    write_state(server.config.state, sids["B"], b'{"acp_session_id": "b-own"}')
    assert snapshots.conversation_holder(server, "A", "a1") is None


def test_d14_screen_and_session_less_sessions_are_skipped(tmp_path, monkeypatch):
    """D14: screen sessions (no driver) and sessions without a session_ids entry are skipped without error; the holder
    is still B."""
    server, _ = antigravity_board(tmp_path, monkeypatch)
    assert snapshots.conversation_holder(server, "E", "a1") == "A"
    assert snapshots.conversation_holder(server, "A", "a1") == "B"
    assert snapshots.conversation_holder(server, "B", "a1") == "A"
