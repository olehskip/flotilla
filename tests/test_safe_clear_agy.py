"""specs/safe-clear-agy.md D1-D8: Safe compact and restore for Antigravity (`agy`) sessions."""

import asyncio
import json
import sqlite3
import stat
import tempfile
import uuid
from pathlib import Path

import pytest
from acp_fake import acp_config, acp_inbox, acp_op, acp_requests, acp_sid_of, acp_starts, install_acp_fake
from conftest import FAILING_START_SECONDS, needs_screen, wait_for
from ctl_fixtures import cli, held_turn, post, start
from sdk_fixtures import FakeServe, sdk_new
from test_safe_clear import (
    FOLDER,
    LONG,
    RESUMED,
    clear,
    conversations,
    is_root,
    non_snapshot_client,
    restore,
    screens_named,
    snapshot_paths,
    tree,
)

from flotilla import control
from flotilla.lifecycle import snapshots
from flotilla.drivers import DRIVERS
from flotilla.drivers.antigravity import AntigravityDriver, AntigravityTranscripts
from flotilla.drivers.base import Driver
from flotilla.infra.host import Processes
from flotilla.server import Config, Server

BLOB_PAYLOAD = b"\x00\x01\xff\xfeagy-summary-blob"


def agy_jsonl(state: Path, sid: str) -> Path:
    return state / "antigravity" / f"{sid}.jsonl"


def agy_meta(state: Path, sid: str) -> Path:
    return state / "antigravity" / f"{sid}.json"


def mode_of(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def create_conversation_db(db_path: Path, acp_id: str, title: str = "Task A1") -> None:
    """Create a real SQLite conversation DB with trajectory_meta and a companion table."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE trajectory_meta (cascade_id TEXT PRIMARY KEY, title TEXT)")
        conn.execute("CREATE TABLE steps (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO trajectory_meta (cascade_id, title) VALUES (?, ?)", (acp_id, title))
        conn.execute("INSERT INTO steps (id, body) VALUES (?, ?)", (1, f"step for {acp_id}"))
        conn.commit()


def create_brain_dir(agy_home: Path, acp_id: str) -> dict[str, bytes]:
    """Create nested brain artifacts under <agy_home>/brain/<acp_id>/ and return relative file map."""
    brain = agy_home / "brain" / acp_id
    (brain / "sub").mkdir(parents=True, exist_ok=True)
    files = {
        "plan.md": f"# Plan for {acp_id}\n".encode(),
        "sub/note.txt": f"notes for {acp_id}\n".encode(),
    }
    for rel, data in files.items():
        (brain / rel).write_bytes(data)
    return files


def upsert_summary_row(
    db_path: Path,
    acp_id: str,
    title: str = "Summary title",
    payload: bytes = BLOB_PAYLOAD,
    turn_count: int = 3,
) -> None:
    """Create (if needed) and insert a row into conversation_summaries.db including a BLOB column."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, raw_proto BLOB, turn_count INTEGER)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO conversation_summaries (conversation_id, title, raw_proto, turn_count) "
            "VALUES (?, ?, ?, ?)",
            (acp_id, title, payload, turn_count),
        )
        conn.commit()


def seed_agy_artifacts(
    agy_home: Path,
    acp_id: str,
    *,
    title: str = "Task A1",
    payload: bytes = BLOB_PAYLOAD,
    with_brain: bool = True,
    with_summary: bool = True,
    other_id: str | None = "other-acp-row",
) -> dict[str, bytes]:
    """Populate <agy_home> with SQLite conversation DB, optional brain dir, and optional summary row."""
    create_conversation_db(agy_home / "conversations" / f"{acp_id}.db", acp_id, title=title)
    brain_files = create_brain_dir(agy_home, acp_id) if with_brain else {}
    if with_summary:
        summaries_db = agy_home / "conversation_summaries.db"
        upsert_summary_row(summaries_db, acp_id, title=title, payload=payload, turn_count=3)
        if other_id is not None:
            upsert_summary_row(summaries_db, other_id, title="Other", payload=b"\xaa\xbb", turn_count=1)
    return brain_files


def read_summary_rows(db_path: Path) -> dict[str, tuple]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT conversation_id, title, raw_proto, turn_count FROM conversation_summaries"
        ).fetchall()
    return {row[0]: row for row in rows}


def read_trajectory_db(db_path: Path) -> tuple[list[tuple], list[tuple]]:
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        meta_rows = conn.execute("SELECT cascade_id, title FROM trajectory_meta").fetchall()
        step_rows = conn.execute("SELECT id, body FROM steps").fetchall()
    return meta_rows, step_rows


@pytest.fixture
def agy(ctl):
    """Board with ACP fake installed and serve started using an isolated FLOTILLA_AGY_HOME."""
    install_acp_fake(ctl)
    agy_home = ctl.base / "agy_home"
    agy_home.mkdir(parents=True, exist_ok=True)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    start(ctl, FLOTILLA_AGY_HOME=str(agy_home))
    return ctl, agy_home


def make_agy_session(f, name: str | None = None) -> tuple[str, str, str, str]:
    """Start an idle antigravity session; return (name, session_id, flotilla_id, acp_session_id)."""
    n, s1 = sdk_new(f, "--driver", "antigravity", name=name)
    s = f.wait_session(n, {"driver": "antigravity", "running": True, "status": "idle"}, timeout=15)
    assert s and s.get("status") == "idle", s
    acp_id = acp_sid_of(f, s1)
    return n, s1, s["id"], acp_id


def agy_cleared(f, n: str, version: str = "v1", body: dict | None = None) -> str:
    before = f.board()["sessions"][n]["session_id"]
    assert clear(f, n, body) == (
        200,
        {"ok": True, "message": f"cleared {n}; saved {version}", "snapshot": version},
    )
    s = f.wait_board(
        lambda b: b["sessions"][n]["session_id"] != before
        and b["sessions"][n]["running"] is True
        and b["sessions"][n]["status"] == "idle",
        timeout=15,
    )["sessions"][n]
    return s["session_id"]


def agy_restored(f, n: str, version: str, saved: str | None = "v2", body: dict | None = None) -> str:
    before = f.board()["sessions"][n]["session_id"]
    if saved is None:
        want_msg = f"restored {n} to {version}; nothing to save"
    else:
        want_msg = f"restored {n} to {version}; saved {saved}"
    assert restore(f, n, version, body) == (
        200,
        {"ok": True, "message": want_msg, "snapshot": saved},
    )
    s = f.wait_board(
        lambda b: b["sessions"][n]["session_id"] != before
        and b["sessions"][n]["running"] is True
        and b["sessions"][n]["status"] == "idle",
        timeout=15,
    )["sessions"][n]
    return s["session_id"]


# ---- D1: Capability & UI gating


@needs_screen
def test_d1_antigravity_snapshots_capability_on_driver_and_board(agy):
    """D1: AntigravityDriver.CAPABILITIES['snapshots'] and capabilities()['snapshots'] are True, and a board session
    started with --driver antigravity exposes capabilities['snapshots'] is True."""
    assert AntigravityDriver.CAPABILITIES.get("snapshots") is True
    assert AntigravityDriver.capabilities()["snapshots"] is True
    f, _ = agy
    n, _ = sdk_new(f, "--driver", "antigravity")
    s = f.wait_session(n, {"driver": "antigravity", "running": True}, timeout=15)
    assert s["capabilities"]["snapshots"] is True


def test_d1_non_snapshot_driver_subclass_refused_before_running_and_transcript(tmp_path, monkeypatch):
    """D1: a driver whose CAPABILITIES['snapshots'] is False gets 409 '<name>: Safe compact is not available for driver
    <driver>' on both clear and restore before checking running/busy/transcript."""
    client, n, cfg = non_snapshot_client(tmp_path, monkeypatch, running=False, with_transcript=False)
    headers = {"Origin": "http://testserver"}
    clear_resp = client.post(f"/api/sessions/{n}/clear", json={}, auth=("flotilla", "pw"), headers=headers)
    restore_resp = client.post(
        f"/api/sessions/{n}/snapshots/v1/restore", json={}, auth=("flotilla", "pw"), headers=headers
    )
    want = {"detail": f"{n}: Safe compact is not available for driver nosnap"}
    assert (clear_resp.status_code, clear_resp.json()) == (409, want)
    assert (restore_resp.status_code, restore_resp.json()) == (409, want)
    assert not (cfg.state / "snapshots").exists()


# ---- D2: Config.agy_home & FLOTILLA_AGY_HOME


def test_d2_config_agy_home_default_and_positional_compat(tmp_path):
    """D2: Config accepts existing positional fields without agy_home and defaults agy_home to
    Path('~/.gemini/antigravity-cli').expanduser()."""
    cfg = Config(tmp_path / "h", tmp_path / "ch", tmp_path / "harness.md", 8005, "127.0.0.1", tmp_path / "dist")
    assert cfg.agy_home == Path("~/.gemini/antigravity-cli").expanduser()
    custom = tmp_path / "custom-agy"
    cfg_custom = Config(
        tmp_path / "h", tmp_path / "ch", tmp_path / "harness.md", 8005, "127.0.0.1", tmp_path / "dist", agy_home=custom
    )
    assert cfg_custom.agy_home == custom


def test_d2_config_from_env_reads_flotilla_agy_home(tmp_path, monkeypatch):
    """D2: Config.from_env() reads FLOTILLA_AGY_HOME with default '~/.gemini/antigravity-cli' and expands ~."""
    fake_home = tmp_path / "userhome"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("FLOTILLA_AGY_HOME", raising=False)
    assert Config.from_env().agy_home == fake_home / ".gemini" / "antigravity-cli"

    monkeypatch.setenv("FLOTILLA_AGY_HOME", "~/isolated-agy")
    assert Config.from_env().agy_home == fake_home / "isolated-agy"

    explicit = tmp_path / "explicit-agy"
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(explicit))
    assert Config.from_env().agy_home == explicit


# ---- D3: Nothing to save yet


def test_d3_conversation_dir_requires_existing_jsonl_file(tmp_path):
    """D3: AntigravityDriver.conversation_dir returns state/'antigravity' iff (state/'antigravity'/f'{sid}.jsonl') is a
    file, else None."""
    state = tmp_path / "state"
    claude_home = tmp_path / "claude"
    sid = str(uuid.uuid4())
    agy_dir = state / "antigravity"
    agy_dir.mkdir(parents=True)

    # Absent .jsonl (even with .json present) -> None
    (agy_dir / f"{sid}.json").write_text(json.dumps({"session_id": sid, "acp_session_id": "acp-1"}))
    assert AntigravityDriver.conversation_dir(claude_home, sid, state) is None

    # Directory named <sid>.jsonl -> None (must be a file)
    (agy_dir / f"{sid}.jsonl").mkdir()
    assert AntigravityDriver.conversation_dir(claude_home, sid, state) is None
    (agy_dir / f"{sid}.jsonl").rmdir()

    # File <sid>.jsonl -> state / "antigravity"
    (agy_dir / f"{sid}.jsonl").write_text('{"type": "user"}\n')
    assert AntigravityDriver.conversation_dir(claude_home, sid, state) == agy_dir


@needs_screen
def test_d3_clear_refuses_nothing_to_save_when_jsonl_absent(agy):
    """D3: when <sid>.jsonl is absent, clear refuses 409 '<name> has nothing to save yet' and changes nothing."""
    f, _ = agy
    n, s1, _, _ = make_agy_session(f)
    agy_jsonl(f.state, s1).unlink()
    assert clear(f, n) == (409, {"detail": f"{n} has nothing to save yet"})
    assert snapshot_paths(f) == []
    assert f.board()["sessions"][n]["session_id"] == s1


@needs_screen
def test_d3_busy_check_comes_before_nothing_to_save(agy):
    """D3: a busy antigravity session without a .jsonl file gets the busy refusal before nothing-to-save."""
    f, _ = agy
    n, s1, _, acp_id = make_agy_session(f)
    held_turn(f, n, "hold")
    try:
        agy_jsonl(f.state, s1).unlink()
        assert clear(f, n) == (409, {"detail": f"{n} is busy; confirm to interrupt its turn"})
        assert snapshot_paths(f) == []
    finally:
        acp_op(f, acp_id, {"op": "release"})


@needs_screen
def test_d3_restore_without_current_transcript_succeeds_with_snapshot_none(agy):
    """D3: restore while the current antigravity conversation has no .jsonl succeeds with snapshot None."""
    f, _ = agy
    n, s1, fid, _ = make_agy_session(f)
    s2 = agy_cleared(f, n, "v1")
    agy_jsonl(f.state, s2).unlink()
    s3 = agy_restored(f, n, "v1", saved=None)
    assert s3 not in (s1, s2)
    root = f.state / "snapshots" / fid
    assert [p.name.split("-")[0] for p in root.iterdir()] == ["v1"]


# ---- D4: Safe compact saves Flotilla state + optional agy DB/brain/summary and starts new conversation


@needs_screen
def test_d4_safe_clear_saves_flotilla_and_agy_artifacts_and_starts_new_session(agy):
    """D4: Safe compact stops S1, saves <S1>.jsonl, <S1>.json, agy/<A1>.db, agy/brain/<A1>/, agy/summary.json, and
    meta.json with antigravity fields and file count, starts S2 with starts==['new'] and prompt, and logs
    session_conversation."""
    f, agy_home = agy
    n, s1, fid, a1 = make_agy_session(f)
    assert post(f, f"/api/sessions/{n}/send", {"text": "initial question"})[0] == 200
    assert wait_for(lambda: acp_inbox(f, s1) == ["initial question"], 10, 0.1)
    f.wait_session(n, {"status": "idle"}, timeout=10)

    brain_files = seed_agy_artifacts(agy_home, a1, title="A1 work", payload=BLOB_PAYLOAD)
    s1_jsonl_bytes = agy_jsonl(f.state, s1).read_bytes()
    s1_json_bytes = agy_meta(f.state, s1).read_bytes()

    s2 = agy_cleared(f, n, "v1", body={"prompt": "continue fresh"})
    assert s2 != s1 and str(uuid.UUID(s2)) == s2

    root = f.state / "snapshots" / fid
    v1_dirs = [p for p in root.iterdir() if p.is_dir()]
    assert len(v1_dirs) == 1 and FOLDER.match(v1_dirs[0].name) and v1_dirs[0].name.startswith("v1-")
    v1_dir = v1_dirs[0]
    assert (mode_of(root), mode_of(v1_dir)) == ("0o700", "0o700")

    got_tree = tree(v1_dir)
    expected_non_meta = {
        f"{s1}.jsonl",
        f"{s1}.json",
        f"agy/{a1}.db",
        "agy/summary.json",
        *(f"agy/brain/{a1}/{rel}" for rel in brain_files),
    }
    assert set(got_tree) == expected_non_meta | {"meta.json"}
    assert got_tree[f"{s1}.jsonl"] == s1_jsonl_bytes
    assert got_tree[f"{s1}.json"] == s1_json_bytes
    for rel, data in brain_files.items():
        assert got_tree[f"agy/brain/{a1}/{rel}"] == data

    # Valid SQLite backup copy in snapshot
    meta_rows, step_rows = read_trajectory_db(v1_dir / "agy" / f"{a1}.db")
    assert meta_rows == [(a1, "A1 work")]
    assert step_rows == [(1, f"step for {a1}")]

    # Valid JSON summary file
    summary_data = json.loads(got_tree["agy/summary.json"].decode("utf-8"))
    assert isinstance(summary_data, dict)

    # meta.json fields for antigravity
    m = json.loads(got_tree["meta.json"].decode("utf-8"))
    assert m["version"] == "v1"
    assert m["driver"] == "antigravity"
    assert m["session_id"] == s1
    assert m["project_dir"] == str((f.state / "antigravity").absolute())
    assert m["model"] == "gemini-2.5-pro"
    assert m["effort"] is None
    assert m["claude_version"] is None
    assert m["reason"] == "clear"
    assert m["restored_from"] is None
    assert m["files"] == len(expected_non_meta)

    # S2 starts as new with prompt; S1 files left unchanged; event logged
    assert wait_for(lambda: acp_starts(f, s2) == ["new"], 10, 0.1)
    assert wait_for(lambda: acp_inbox(f, s2) == ["continue fresh"], 10, 0.1)
    assert agy_jsonl(f.state, s1).read_bytes() == s1_jsonl_bytes
    assert agy_meta(f.state, s1).read_bytes() == s1_json_bytes
    assert conversations(f) == [
        {
            "type": "session_conversation",
            "name": n,
            "session_id": s2,
            "previous": s1,
            "reason": "clear",
            "snapshot": "v1",
            "restored_from": None,
        }
    ]


def test_d4_save_snapshot_without_optional_agy_files_or_json(tmp_path):
    """D4: save_snapshot handles absent <sid>.json and absent agy DB/brain/summary without error and returns exact count."""
    project_dir = tmp_path / "state" / "antigravity"
    project_dir.mkdir(parents=True)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    sid = str(uuid.uuid4())
    (project_dir / f"{sid}.jsonl").write_text('{"type": "user"}\n')

    dest1 = tmp_path / "snap1"
    dest1.mkdir()
    count1, ver1 = AntigravityDriver.save_snapshot(project_dir, sid, dest1, agy_home=agy_home)
    assert (count1, ver1) == (1, None)
    assert tree(dest1) == {f"{sid}.jsonl": b'{"type": "user"}\n'}

    # With <sid>.json and an unrelated summary row (no matching A1 DB or summary row)
    a1 = str(uuid.uuid4())
    (project_dir / f"{sid}.json").write_text(json.dumps({"session_id": sid, "acp_session_id": a1, "model": "m1"}))
    upsert_summary_row(agy_home / "conversation_summaries.db", "unrelated-id")
    dest2 = tmp_path / "snap2"
    dest2.mkdir()
    count2, ver2 = AntigravityDriver.save_snapshot(project_dir, sid, dest2, agy_home=agy_home)
    assert (count2, ver2) == (2, None)
    assert sorted(tree(dest2)) == sorted([f"{sid}.jsonl", f"{sid}.json"])


@needs_screen
def test_d4_cli_clear_busy_with_interrupt_and_prompt(agy):
    """D4: flotilla clear <name> --yes --prompt ... --interrupt cancels busy ACP turn, clears, and sends prompt."""
    f, agy_home = agy
    n, s1, _, a1 = make_agy_session(f)
    held_turn(f, n, "busy work")

    r = cli(
        f,
        "clear",
        n,
        "--yes",
        "--prompt",
        "Next step",
        "--interrupt",
        timeout=LONG,
        FLOTILLA_AGY_HOME=str(agy_home),
    )
    assert (r.returncode, r.stdout.strip()) == (0, f"cleared {n}; saved v1"), r.stderr
    assert acp_requests(f, a1, "session/cancel") != []
    s2 = f.wait_board(lambda b: b["sessions"][n]["session_id"] != s1, timeout=10)["sessions"][n]["session_id"]
    assert wait_for(lambda: acp_starts(f, s2) == ["new"], 10, 0.1)
    assert wait_for(lambda: acp_inbox(f, s2) == ["Next step"], 10, 0.1)


# ---- D5: Restore creates an independent copy without mutating snapshot v1


def test_d5_restore_case_a_clones_db_brain_and_summary_independently(tmp_path):
    """D5 (Case A): restore_snapshot with agy/<A1>.db allocates fresh A3 != A1, clones DB (updating
    trajectory_meta.cascade_id = A3), copies brain dir, upserts conversation_summaries row (including when DB was
    missing), writes <S3>.jsonl and <S3>.json with mode 0o600, and restoring again (S4) yields A4 != A3 leaving v1
    untouched."""
    project_dir = tmp_path / "state" / "antigravity"
    project_dir.mkdir(parents=True)
    agy_home = tmp_path / "agy_home"
    s1 = str(uuid.uuid4())
    a1 = str(uuid.uuid4())

    jsonl_data = f'{{"type": "user", "sessionId": "{s1}"}}\n{{"type": "assistant", "sessionId": "{s1}"}}\n'.encode()
    meta_data = json.dumps({"session_id": s1, "acp_session_id": a1, "model": "gemini-2.5-flash"}).encode()
    (project_dir / f"{s1}.jsonl").write_bytes(jsonl_data)
    (project_dir / f"{s1}.json").write_bytes(meta_data)
    brain_files = seed_agy_artifacts(agy_home, a1, title="Case A Task", payload=BLOB_PAYLOAD)

    v1 = tmp_path / "snapshots" / "v1"
    v1.mkdir(parents=True)
    files_count, ver = AntigravityDriver.save_snapshot(project_dir, s1, v1, agy_home=agy_home)
    assert (files_count, ver) == (6, None)
    v1_before = tree(v1)

    # First restore -> S3, A3
    s3 = str(uuid.uuid4())
    AntigravityDriver.restore_snapshot(v1, s1, project_dir, s3, agy_home=agy_home)

    s3_jsonl = project_dir / f"{s3}.jsonl"
    s3_json = project_dir / f"{s3}.json"
    assert (mode_of(s3_jsonl), mode_of(s3_json)) == ("0o600", "0o600")
    assert s3_jsonl.read_bytes() == jsonl_data.replace(s1.encode(), s3.encode())
    s3_meta = json.loads(s3_json.read_text())
    a3 = s3_meta["acp_session_id"]
    assert s3_meta == {"session_id": s3, "acp_session_id": a3, "model": "gemini-2.5-flash"}
    assert a3 != a1 and str(uuid.UUID(a3)) == a3

    a3_db = agy_home / "conversations" / f"{a3}.db"
    assert a3_db.is_file() and mode_of(a3_db) == "0o600"
    assert read_trajectory_db(a3_db) == ([(a3, "Case A Task")], [(1, f"step for {a1}")])
    assert read_trajectory_db(v1 / "agy" / f"{a1}.db") == ([(a1, "Case A Task")], [(1, f"step for {a1}")])

    for rel, data in brain_files.items():
        assert (agy_home / "brain" / a3 / rel).read_bytes() == data

    rows = read_summary_rows(agy_home / "conversation_summaries.db")
    assert set(rows) == {a1, "other-acp-row", a3}
    assert rows[a3] == (a3, "Case A Task", BLOB_PAYLOAD, 3)

    # Mutate A3 artifacts and delete conversation_summaries.db, then restore v1 a second time -> S4, A4
    with sqlite3.connect(a3_db) as conn:
        conn.execute("UPDATE trajectory_meta SET title = 'mutated'")
        conn.commit()
    (agy_home / "brain" / a3 / "plan.md").write_bytes(b"mutated brain")
    (agy_home / "conversation_summaries.db").unlink()

    s4 = str(uuid.uuid4())
    AntigravityDriver.restore_snapshot(v1, s1, project_dir, s4, agy_home=agy_home)
    s4_meta = json.loads((project_dir / f"{s4}.json").read_text())
    a4 = s4_meta["acp_session_id"]
    assert a4 not in (a1, a3) and str(uuid.UUID(a4)) == a4
    assert read_trajectory_db(agy_home / "conversations" / f"{a4}.db") == (
        [(a4, "Case A Task")],
        [(1, f"step for {a1}")],
    )
    assert (agy_home / "brain" / a4 / "plan.md").read_bytes() == brain_files["plan.md"]
    assert read_summary_rows(agy_home / "conversation_summaries.db") == {
        a4: (a4, "Case A Task", BLOB_PAYLOAD, 3)
    }
    assert tree(v1) == v1_before


@needs_screen
def test_d5_restore_case_b_without_agy_db_reuses_acp_id_and_resumes_on_board(agy):
    """D5 (Case B): when v1/agy/<A1>.db does not exist (acp_fake), restore keeps acp_session_id == A1 in <S3>.json,
    writes <S3>.jsonl and <S3>.json (mode 0o600), sends session/resume with A1, and logs session_conversation."""
    f, _ = agy
    n, s1, fid, a1 = make_agy_session(f)
    assert post(f, f"/api/sessions/{n}/send", {"text": "remember blue"})[0] == 200
    assert wait_for(lambda: acp_inbox(f, s1) == ["remember blue"], 10, 0.1)
    f.wait_session(n, {"status": "idle"}, timeout=10)

    s2 = agy_cleared(f, n, "v1")
    v1_dir = next((f.state / "snapshots" / fid).glob("v1-*"))
    v1_before = tree(v1_dir)
    s1_jsonl_before = agy_jsonl(f.state, s1).read_bytes()

    s3 = agy_restored(f, n, "v1", saved="v2")
    assert s3 not in (s1, s2) and str(uuid.UUID(s3)) == s3

    s3_jsonl = agy_jsonl(f.state, s3)
    s3_json = agy_meta(f.state, s3)
    assert (mode_of(s3_jsonl), mode_of(s3_json)) == ("0o600", "0o600")
    assert s3_jsonl.read_bytes() == v1_before[f"{s1}.jsonl"].replace(s1.encode(), s3.encode())
    assert json.loads(s3_json.read_text()) == {
        "session_id": s3,
        "acp_session_id": a1,
        "model": "gemini-2.5-pro",
        "append_sha256": json.loads(v1_before[f"{s1}.json"])["append_sha256"],
    }

    assert wait_for(lambda: acp_starts(f, s3) == ["new", "resume"], 10, 0.1)
    res_reqs = acp_requests(f, a1, "session/resume")
    assert res_reqs and res_reqs[-1]["params"]["sessionId"] == a1
    assert conversations(f)[-1] == {
        "type": "session_conversation",
        "name": n,
        "session_id": s3,
        "previous": s2,
        "reason": "restore",
        "snapshot": "v2",
        "restored_from": "v1",
    }
    assert tree(v1_dir) == v1_before
    assert agy_jsonl(f.state, s1).read_bytes() == s1_jsonl_before


def test_d5_restore_falls_back_to_session_id_when_json_missing(tmp_path):
    """D5: if v1/<S1>.json is missing in snapshot, restore_snapshot falls back to acp_session_id=S1 and model=None."""
    project_dir = tmp_path / "state" / "antigravity"
    project_dir.mkdir(parents=True)
    s1 = str(uuid.uuid4())
    s3 = str(uuid.uuid4())
    v1 = tmp_path / "v1"
    v1.mkdir()
    (v1 / f"{s1}.jsonl").write_bytes(f'{{"sessionId": "{s1}"}}\n'.encode())

    AntigravityDriver.restore_snapshot(v1, s1, project_dir, s3, agy_home=tmp_path / "agy_home")
    assert json.loads((project_dir / f"{s3}.json").read_text()) == {
        "session_id": s3,
        "acp_session_id": s1,
        "model": None,
    }


@needs_screen
def test_d5_cli_restore_with_yes(agy):
    """D5: flotilla restore <name> v1 --yes prints 'restored <name> to v1; saved v2' and switches session_id."""
    f, agy_home = agy
    n, s1, _, _ = make_agy_session(f)
    s2 = agy_cleared(f, n, "v1")

    r = cli(f, "restore", n, "v1", "--yes", timeout=LONG, FLOTILLA_AGY_HOME=str(agy_home))
    assert (r.returncode, r.stdout.strip()) == (0, f"restored {n} to v1; saved v2"), r.stderr
    s3 = f.wait_board(lambda b: b["sessions"][n]["session_id"] not in (s1, s2), timeout=10)["sessions"][n]["session_id"]
    assert s3 not in (s1, s2)


# ---- D6: Failure & overwrite safety / rollback


def _make_case_a_snapshot(tmp_path: Path):
    project_dir = tmp_path / "state" / "antigravity"
    project_dir.mkdir(parents=True)
    agy_home = tmp_path / "agy_home"
    s1 = str(uuid.uuid4())
    a1 = str(uuid.uuid4())
    (project_dir / f"{s1}.jsonl").write_bytes(f'{{"sessionId": "{s1}"}}\n'.encode())
    (project_dir / f"{s1}.json").write_bytes(
        json.dumps({"session_id": s1, "acp_session_id": a1, "model": "gemini-2.5-pro"}).encode()
    )
    seed_agy_artifacts(agy_home, a1)
    v1 = tmp_path / "v1"
    v1.mkdir()
    AntigravityDriver.save_snapshot(project_dir, s1, v1, agy_home=agy_home)
    return project_dir, agy_home, v1, s1, a1


@pytest.mark.parametrize("clash", ["jsonl", "json", "db", "brain"])
def test_d6_restore_refuses_overwrite_and_rolls_back(tmp_path, monkeypatch, clash):
    """D6: restore_snapshot refuses to overwrite existing <new_id>.jsonl, <new_id>.json, conversations/<new_acp>.db,
    or brain/<new_acp>, and cleans up all partial artifacts created earlier in the call."""
    project_dir, agy_home, v1, s1, _ = _make_case_a_snapshot(tmp_path)
    new_id = str(uuid.uuid4())
    fixed_acp = str(uuid.uuid4())
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(fixed_acp))

    if clash == "jsonl":
        target = project_dir / f"{new_id}.jsonl"
        target.write_bytes(b"existing jsonl")
    elif clash == "json":
        target = project_dir / f"{new_id}.json"
        target.write_bytes(b"existing json")
    elif clash == "db":
        target = agy_home / "conversations" / f"{fixed_acp}.db"
        target.write_bytes(b"existing db")
    else:
        target = agy_home / "brain" / fixed_acp
        target.mkdir(parents=True)
        (target / "keep.txt").write_bytes(b"existing brain")

    with pytest.raises((FileExistsError, OSError)):
        AntigravityDriver.restore_snapshot(v1, s1, project_dir, new_id, agy_home=agy_home)

    # Pre-existing target is untouched
    if clash == "jsonl":
        assert target.read_bytes() == b"existing jsonl"
        assert not (project_dir / f"{new_id}.json").exists()
        assert not (agy_home / "conversations" / f"{fixed_acp}.db").exists()
        assert not (agy_home / "brain" / fixed_acp).exists()
    elif clash == "json":
        assert target.read_bytes() == b"existing json"
        assert not (project_dir / f"{new_id}.jsonl").exists()
        assert not (agy_home / "conversations" / f"{fixed_acp}.db").exists()
        assert not (agy_home / "brain" / fixed_acp).exists()
        assert fixed_acp not in read_summary_rows(agy_home / "conversation_summaries.db")
        assert "other-acp-row" in read_summary_rows(agy_home / "conversation_summaries.db")
    elif clash == "db":
        assert target.read_bytes() == b"existing db"
        assert not (project_dir / f"{new_id}.jsonl").exists()
        assert not (project_dir / f"{new_id}.json").exists()
        assert not (agy_home / "brain" / fixed_acp).exists()
        assert fixed_acp not in read_summary_rows(agy_home / "conversation_summaries.db")
    else:
        assert (target / "keep.txt").read_bytes() == b"existing brain"
        assert not (project_dir / f"{new_id}.jsonl").exists()
        assert not (project_dir / f"{new_id}.json").exists()
        assert not (agy_home / "conversations" / f"{fixed_acp}.db").exists()
        assert fixed_acp not in read_summary_rows(agy_home / "conversation_summaries.db")


def test_d6_restore_rolls_back_all_created_files_on_midway_error(tmp_path, monkeypatch):
    """D6: an error midway through restore_snapshot (corrupt summary.json after DB and brain copy) removes all
    created files/dirs and leaves existing summary rows intact."""
    project_dir, agy_home, v1, s1, _ = _make_case_a_snapshot(tmp_path)
    new_id = str(uuid.uuid4())
    fixed_acp = str(uuid.uuid4())
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(fixed_acp))
    (v1 / "agy" / "summary.json").write_text("{corrupt-json")

    with pytest.raises(Exception):
        AntigravityDriver.restore_snapshot(v1, s1, project_dir, new_id, agy_home=agy_home)

    assert not (project_dir / f"{new_id}.jsonl").exists()
    assert not (project_dir / f"{new_id}.json").exists()
    assert not (agy_home / "conversations" / f"{fixed_acp}.db").exists()
    assert not (agy_home / "brain" / fixed_acp).exists()
    assert fixed_acp not in read_summary_rows(agy_home / "conversation_summaries.db")
    assert "other-acp-row" in read_summary_rows(agy_home / "conversation_summaries.db")


def test_d6_save_snapshot_raises_oserror_on_corrupt_sqlite_or_unreadable_brain(tmp_path):
    """D6: save_snapshot wraps sqlite3.Error into OSError and propagates OSError on unreadable files."""
    project_dir = tmp_path / "state" / "antigravity"
    project_dir.mkdir(parents=True)
    agy_home = tmp_path / "agy_home"
    s1 = str(uuid.uuid4())
    a1 = str(uuid.uuid4())
    (project_dir / f"{s1}.jsonl").write_text('{"type": "user"}\n')
    (project_dir / f"{s1}.json").write_text(json.dumps({"session_id": s1, "acp_session_id": a1}))
    (agy_home / "conversations").mkdir(parents=True)
    (agy_home / "conversations" / f"{a1}.db").write_bytes(b"not a sqlite db")

    dest = tmp_path / "snap_bad_db"
    dest.mkdir()
    with pytest.raises(OSError):
        AntigravityDriver.save_snapshot(project_dir, s1, dest, agy_home=agy_home)

    if not is_root():
        db_path = agy_home / "conversations" / f"{a1}.db"
        db_path.unlink()
        create_conversation_db(db_path, a1)
        brain_file = agy_home / "brain" / a1 / "secret.txt"
        brain_file.parent.mkdir(parents=True)
        brain_file.write_text("secret")
        brain_file.chmod(0)
        try:
            dest2 = tmp_path / "snap_bad_file"
            dest2.mkdir()
            with pytest.raises(OSError):
                AntigravityDriver.save_snapshot(project_dir, s1, dest2, agy_home=agy_home)
        finally:
            brain_file.chmod(0o600)


@needs_screen
def test_d6_clear_deletes_partial_snapshot_and_resumes_s1_when_save_fails(agy):
    """D6: when save_snapshot raises OSError (corrupt agy DB), clear deletes the partial snapshot folder, resumes S1,
    logs no session_conversation, and answers 500 'Safe compact of <name> failed: ...; <name> resumed on its
    conversation'."""
    f, agy_home = agy
    n, s1, fid, a1 = make_agy_session(f)
    (agy_home / "conversations").mkdir(parents=True, exist_ok=True)
    (agy_home / "conversations" / f"{a1}.db").write_bytes(b"corrupt sqlite bytes")

    status, body = clear(f, n)
    assert status == 500, body
    assert body["detail"].startswith(f"Safe compact of {n} failed: "), body
    assert body["detail"].endswith(f"; {n} {RESUMED}"), body
    assert not any((f.state / "snapshots" / fid).glob("v*")) if (f.state / "snapshots" / fid).exists() else True
    assert wait_for(lambda: acp_starts(f, s1) == ["new", "resume"], 10, 0.2), acp_starts(f, s1)
    s = f.wait_session(n, {"running": True}, timeout=10)
    assert (s["session_id"], s["running"]) == (s1, True)
    assert conversations(f) == []


@needs_screen
def test_d6_clear_rolls_back_when_new_runner_fails(agy):
    """D6: when starting the cleared runner fails, roll_back stops the failed runner, keeps v1, logs clear then
    rollback, resumes S1, and answers 500."""
    f, agy_home = agy
    # the new runner is expected not to start: serve waits FAILING_START_SECONDS for it, not the full START_SECONDS
    f.stop_server()
    start(f, FLOTILLA_AGY_HOME=str(agy_home), FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS))
    n, s1, fid, _ = make_agy_session(f)
    acp_config(f, error_on="session/new")

    status, body = clear(f, n)
    assert status == 500, body
    assert body["detail"].startswith(f"Safe compact of {n} failed: "), body
    assert body["detail"].endswith(f"; {n} {RESUMED}"), body

    v1_dir = next((f.state / "snapshots" / fid).glob("v1-*"))
    assert json.loads((v1_dir / "meta.json").read_text())["session_id"] == s1
    evs = conversations(f)
    assert len(evs) == 2, evs
    s2 = evs[0]["session_id"]
    assert evs == [
        {
            "type": "session_conversation",
            "name": n,
            "session_id": s2,
            "previous": s1,
            "reason": "clear",
            "snapshot": "v1",
            "restored_from": None,
        },
        {
            "type": "session_conversation",
            "name": n,
            "session_id": s1,
            "previous": s2,
            "reason": "rollback",
            "snapshot": None,
            "restored_from": None,
        },
    ]
    assert wait_for(lambda: acp_starts(f, s1) == ["new", "resume"], 10, 0.2)
    s = f.wait_session(n, {"running": True}, timeout=10)
    assert (s["session_id"], s["running"]) == (s1, True)
    assert screens_named(f, f"flotilla_{n}") == 1


# ---- D7: Agent-neutral snapshots.py via Driver methods


def test_d7_snapshots_dispatches_via_driver_methods(tmp_path, monkeypatch):
    """D7: snapshots.py dispatches conversation_dir, save_snapshot, and restore_snapshot through
    DRIVERS[session['driver']] rather than branching on driver name."""
    calls: list[tuple] = []

    class CustomDriver(Driver):
        name = "custom"
        CAPABILITIES = {"snapshots": True}

        @classmethod
        def chat_source(cls, claude_home, session_id, state=None):
            return AntigravityTranscripts(state, session_id)

        @classmethod
        def conversation_dir(cls, claude_home, session_id, state):
            calls.append(("conversation_dir", claude_home, session_id, state))
            folder = state / "custom"
            return folder if (folder / f"{session_id}.dat").is_file() else None

        @classmethod
        def save_snapshot(cls, project_dir, session_id, dest, agy_home=None):
            calls.append(("save_snapshot", project_dir, session_id, dest, agy_home))
            data = (project_dir / f"{session_id}.dat").read_bytes()
            (dest / f"{session_id}.dat").write_bytes(data)
            return 1, "custom-1.0"

        @classmethod
        def restore_snapshot(cls, src, session_id, project_dir, new_id, agy_home=None):
            calls.append(("restore_snapshot", src, session_id, project_dir, new_id, agy_home))
            (project_dir / f"{new_id}.dat").write_bytes((src / f"{session_id}.dat").read_bytes())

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

    monkeypatch.setitem(DRIVERS, "custom", CustomDriver)

    with tempfile.TemporaryDirectory(prefix="sca") as short_td:
        base = Path(short_td)
        home = base / "h"
        claude_home = base / "ch"
        agy_home = base / "ah"
        (claude_home / "projects" / "x").mkdir(parents=True)
        harness = base / "harness.md"
        harness.write_text("rules\n")
        dist = base / "dist"
        dist.mkdir()
        server = Server(
            Config(
                home=home,
                claude_home=claude_home,
                harness=harness,
                port=0,
                bind="127.0.0.1",
                frontend_dist=dist,
                agy_home=agy_home,
            )
        )
        s1 = str(uuid.uuid4())
        fid = uuid.uuid4().hex
        server.log.append(
            {
                "ts": "2026-11-16T10:00:00.000Z",
                "type": "session_new",
                "id": fid,
                "name": "c1",
                "agent": "custom",
                "driver": "custom",
                "kind": "sdk",
                "screen": "flotilla_c1",
                "dir": str(base / "c1"),
                "session_id": s1,
                "role": "worker",
            }
        )
        server.log.append(
            {
                "ts": "2026-11-16T10:00:01.000Z",
                "type": "session_state",
                "name": "c1",
                "running": True,
                "at_shell": False,
                "attached": False,
                "status": "idle",
                "session_id": s1,
                "cwd": str(base / "c1"),
            }
        )
        custom_dir = server.config.state / "custom"
        custom_dir.mkdir(parents=True)
        (custom_dir / f"{s1}.dat").write_bytes(b"custom-payload")

        # Provide a fake runner socket boundary for stop_runner, and stub start_runner/running_again boundary
        sock_dir = server.config.state / "run"
        sock_dir.mkdir(parents=True)
        fake_runner = FakeServe(sock_dir / f"{s1}.sock", reply=lambda req: {"ok": True})
        fake_runner2 = None

        async def fake_live(srv, name):
            return control.Live(name, srv.log.board["sessions"][name], {"pid": 1}, 2, Processes())

        async def noop_start_runner(*args, **kwargs):
            return None

        async def always_running_again(srv, name):
            return True

        monkeypatch.setattr(snapshots, "live", fake_live)
        monkeypatch.setattr(snapshots, "start_runner", noop_start_runner)
        monkeypatch.setattr(snapshots, "running_again", always_running_again)

        try:
            msg, ver = asyncio.run(snapshots.safe_clear(server, "c1"))
            assert (msg, ver) == ("cleared c1; saved v1", "v1")
            s2 = server.log.session_ids["c1"]
            assert s2 != s1
            v1_dir = next((server.config.state / "snapshots" / fid).glob("v1-*"))
            m = json.loads((v1_dir / "meta.json").read_text())
            assert (m["driver"], m["claude_version"], m["files"], m["project_dir"]) == (
                "custom",
                "custom-1.0",
                1,
                str(custom_dir.absolute()),
            )

            # Now restore v1 (s2 has no .dat file, so restore skips saving s2 and calls CustomDriver.restore_snapshot)
            fake_runner2 = FakeServe(sock_dir / f"{s2}.sock", reply=lambda req: {"ok": True})
            rmsg, rsaved = asyncio.run(snapshots.restore(server, "c1", "v1"))
            assert (rmsg, rsaved) == ("restored c1 to v1; nothing to save", None)
            s3 = server.log.session_ids["c1"]
            assert (custom_dir / f"{s3}.dat").read_bytes() == b"custom-payload"
        finally:
            fake_runner.close()
            if fake_runner2 is not None:
                fake_runner2.close()

    kinds = [c[0] for c in calls]
    assert kinds == ["conversation_dir", "save_snapshot", "conversation_dir", "restore_snapshot"]
    assert calls[1][4] == agy_home
    assert calls[3][5] == agy_home


def test_d7_snapshots_helpers_remain_exported(tmp_path):
    """D7: copy_conversation, copy_as, conversation_files, and claude_version remain exported in snapshots.py with
    unchanged behavior."""
    project = tmp_path / "project"
    dest = tmp_path / "dest"
    target = tmp_path / "target"
    for d in (project, dest, target):
        d.mkdir()
    s1 = str(uuid.uuid4())
    s2 = str(uuid.uuid4())
    (project / f"{s1}.jsonl").write_text(
        json.dumps({"type": "assistant", "sessionId": s1, "version": "2.1.999"}) + "\n"
    )
    assert snapshots.conversation_files(project, s1) == [Path(f"{s1}.jsonl")]
    assert snapshots.claude_version(project / f"{s1}.jsonl") == "2.1.999"
    assert snapshots.copy_conversation(project, s1, dest) == 1
    snapshots.copy_as(dest, s1, target, s2)
    assert json.loads((target / f"{s2}.jsonl").read_text())["sessionId"] == s2


# ---- D8: Model switch preservation


@needs_screen
def test_d8_model_switch_preserved_across_safe_clear_and_restore(agy):
    """D8: switching model via POST /api/sessions/{name}/model before Safe compact records the switched model in
    v1/meta.json and starts S2 with that model; restoring v1 restores v1's model."""
    f, _ = agy
    n, s1, fid, _ = make_agy_session(f)

    st, body = post(f, f"/api/sessions/{n}/model", {"model": "gemini-2.5-flash"}, timeout=LONG)
    assert st == 200, body
    f.wait_session(n, {"model": "gemini-2.5-flash"}, timeout=10)

    s2 = agy_cleared(f, n, "v1")
    v1_dir = next((f.state / "snapshots" / fid).glob("v1-*"))
    v1_meta = json.loads((v1_dir / "meta.json").read_text())
    assert v1_meta["model"] == "gemini-2.5-flash"

    assert json.loads(agy_meta(f.state, s2).read_text())["model"] == "gemini-2.5-flash"
    acp_s2 = acp_sid_of(f, s2)
    set_reqs = acp_requests(f, acp_s2, "session/set_model")
    assert set_reqs and set_reqs[-1]["params"]["modelId"] == "gemini-2.5-flash"
    assert f.wait_session(n, {"model": "gemini-2.5-flash"}, timeout=10)["model"] == "gemini-2.5-flash"

    s3 = agy_restored(f, n, "v1", saved="v2")
    assert json.loads(agy_meta(f.state, s3).read_text())["model"] == "gemini-2.5-flash"
    assert f.wait_session(n, {"model": "gemini-2.5-flash"}, timeout=10)["model"] == "gemini-2.5-flash"
