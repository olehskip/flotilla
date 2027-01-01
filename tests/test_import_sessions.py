"""Tests for specs/import-existing-sessions.md (D1-D23): read-only native session discovery and import."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import claude_agent_sdk
import pytest
from _server_fixtures import NativeStores, seed_session, make_config, make_server
from acp_fake import acp_requests, install_acp_fake
from agy_transcript_fixtures import add as agy_add
from agy_transcript_fixtures import text as agy_text
from agy_transcript_fixtures import transcript as agy_transcript
from agy_transcript_fixtures import user as agy_user
from codex_fake import agent_item, install_codex_fake, requests as codex_requests, turn_record, user_item
from conftest import FAILING_START_SECONDS, TS_RE, needs_screen, wait_for
from ctl_fixtures import cli, events_of, post
from hypothesis import given, strategies as st
from opencode_fake import install_opencode_fake, read_wire as read_opencode_wire

from flotilla import control
from flotilla.lifecycle import import_sessions
from flotilla.drivers.codex import CodexDriver
from flotilla.drivers.opencode import OpenCodeDriver
from flotilla.server import NAME, NAME_RULE, Config, Server

ALL_DRIVERS = ["claude", "codex", "opencode", "antigravity"]


# ---- isolated native storage helpers


@pytest.fixture
def stores(flotilla):
    """Use the server fixture's native stores for HTTP and CLI imports."""
    return NativeStores.under(flotilla.base, claude_home=flotilla.claude_home, user_home=flotilla.user_home)


@pytest.fixture
def native_stores(tmp_path, monkeypatch):
    """Point in-process discovery to an isolated set of native stores."""
    roots = NativeStores.under(tmp_path / "stores")
    roots.apply_env(monkeypatch)
    return roots


def project(path):
    """Create a project and return its original and canonical paths."""
    path.mkdir(parents=True)
    return path, str(path.resolve())


def write_jsonl(path: Path, records: list[dict | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def seed_prompt(stores, path, sid, ts, text, *, cwd=None, **options):
    """Seed a single user message, allowing the recorded cwd to differ from the project key."""
    user = claude_user(ts, text, cwd=cwd if cwd is not None else str(Path(path).resolve()))
    return seed_claude_session(stores.claude_home, path, sid, [user], **options)


def seed_claude_session(
    claude_home: Path, cwd: str | Path, sid: str, records: list[dict | str], *, slug: str | None = None
) -> Path:
    """Write a Claude JSONL transcript under <claude_home>/projects/<slug>/<sid>.jsonl."""
    key = slug if slug is not None else claude_agent_sdk.project_key_for_directory(str(cwd))
    return write_jsonl(claude_home / "projects" / key / f"{sid}.jsonl", records)


def claude_user(
    ts: str | None, content, *, cwd: str | None = None, sid: str | None = None, is_meta: bool = False
) -> dict:
    rec: dict = {"type": "user", "message": {"role": "user", "content": content}}
    if ts is not None:
        rec["timestamp"] = ts
    if cwd is not None:
        rec["cwd"] = cwd
    if sid is not None:
        rec["sessionId"] = sid
    if is_meta:
        rec["isMeta"] = True
    return rec


def claude_assistant(
    ts: str | None,
    text: str,
    *,
    mid: str | None = "msg-1",
    model: str | None = "claude-sonnet-4-6",
    cwd: str | None = None,
    sid: str | None = None,
) -> dict:
    msg: dict = {"role": "assistant", "type": "message", "content": [{"type": "text", "text": text}]}
    if mid is not None:
        msg["id"] = mid
    if model is not None:
        msg["model"] = model
    rec: dict = {"type": "assistant", "message": msg}
    if ts is not None:
        rec["timestamp"] = ts
    if cwd is not None:
        rec["cwd"] = cwd
    if sid is not None:
        rec["sessionId"] = sid
    return rec


def seed_codex_rollout(codex_home: Path, rel_path: str, records: list[dict | str]) -> Path:
    """Write a Codex rollout JSONL file under <codex_home>/sessions/<rel_path>."""
    return write_jsonl(codex_home / "sessions" / rel_path, records)


def seed_codex_index(codex_home: Path, entries: list[dict]) -> Path:
    """Write <codex_home>/session_index.jsonl."""
    return write_jsonl(codex_home / "session_index.jsonl", entries)


def codex_meta(ts: str | None, thread_id: str, cwd: str | Path, **extra) -> dict:
    payload = {"id": thread_id, "cwd": str(cwd), "originator": "codex_cli_rs", **extra}
    rec: dict = {"type": "session_meta", "payload": payload}
    if ts is not None:
        rec["timestamp"] = ts
    return rec


def codex_response_msg(ts: str | None, role: str, text: str) -> dict:
    block_type = "input_text" if role == "user" else "output_text"
    rec: dict = {
        "type": "response_item",
        "payload": {"type": "message", "role": role, "content": [{"type": block_type, "text": text}]},
    }
    if ts is not None:
        rec["timestamp"] = ts
    return rec


def codex_turn_context(ts: str | None, model: str | None, cwd: str | Path | None = None) -> dict:
    payload: dict = {}
    if model is not None:
        payload["model"] = model
    if cwd is not None:
        payload["cwd"] = str(cwd)
    rec: dict = {"type": "turn_context", "payload": payload}
    if ts is not None:
        rec["timestamp"] = ts
    return rec


def init_opencode_db(xdg_data_home: Path) -> Path:
    """Create <xdg_data_home>/opencode/opencode.db with session, message, and part tables."""
    db_path = xdg_data_home / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session ("
            "id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT NOT NULL, title TEXT NOT NULL, "
            "time_created INTEGER NOT NULL, time_updated INTEGER, time_archived INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS message ("
            "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, time_created INTEGER NOT NULL, "
            "time_updated INTEGER NOT NULL, data TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS part ("
            "id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL, "
            "time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL)"
        )
        conn.commit()
    return db_path


def insert_row(db_path, table, **values):
    """Populate a fixture table using its column names and bound values."""
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))


def insert_opencode_session(db_path, sid, directory, title, *, time_created, time_updated=None, **fields):
    """Insert a session with optional parent and archival metadata."""
    insert_row(
        db_path,
        "session",
        id=sid,
        directory=str(directory),
        title=title,
        time_created=time_created,
        time_updated=time_updated,
        **fields,
    )


def insert_opencode_message(db_path, mid, sid, data, *, time_created):
    """Seed an OpenCode message at a fixed timestamp."""
    insert_row(
        db_path,
        "message",
        id=mid,
        session_id=sid,
        time_created=time_created,
        time_updated=time_created,
        data=json.dumps(data),
    )


def insert_opencode_part(db_path, pid, mid, sid, data, *, time_created):
    """Seed an OpenCode message part at a fixed timestamp."""
    insert_row(
        db_path,
        "part",
        id=pid,
        message_id=mid,
        session_id=sid,
        time_created=time_created,
        time_updated=time_created,
        data=json.dumps(data),
    )


def seed_tool_turn(db, sid, t0, prefix, prompt, reasoning, call_id, command, output, answer):
    """Seed a user request and an assistant message with reasoning, a completed command, and text."""
    user, assistant = prefix + "m1", prefix + "m2"
    insert_opencode_message(db, user, sid, {"role": "user"}, time_created=t0 + 1000)
    insert_opencode_part(db, prefix + "p1", user, sid, {"type": "text", "text": prompt}, time_created=t0 + 1001)
    insert_opencode_message(
        db, assistant, sid, {"role": "assistant", "modelID": "claude-sonnet-4-6"}, time_created=t0 + 2000
    )
    state = {"status": "completed", "input": {"command": command}, "output": output}
    parts = [
        {"type": "reasoning", "text": reasoning},
        {"type": "tool", "callID": call_id, "tool": "bash", "state": state},
        {"type": "text", "text": answer},
    ]
    for index, part in enumerate(parts, 1):
        insert_opencode_part(db, f"{prefix}p{index + 1}", assistant, sid, part, time_created=t0 + 2000 + index)


def init_agy_summaries_db(agy_home: Path) -> Path:
    """Create <agy_home>/conversation_summaries.db with conversation_summaries table."""
    db_path = agy_home / "conversation_summaries.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, workspace_uris TEXT, "
            "last_modified_time TEXT, step_count INTEGER, non_top_level INTEGER, "
            "parent_conversation_id TEXT, spawner_conversation_id TEXT, killed INTEGER)"
        )
        conn.commit()
    return db_path


def insert_agy_summary(db_path, conversation_id, **fields):
    """Seed a top-level conversation unless the case overrides its flags."""
    defaults = dict(
        title="",
        preview="",
        workspace_uris="[]",
        last_modified_time=None,
        step_count=0,
        non_top_level=0,
        parent_conversation_id="",
        spawner_conversation_id="",
        killed=0,
    )
    insert_row(db_path, "conversation_summaries", conversation_id=conversation_id, **(defaults | fields))


def create_agy_conv_db(agy_home: Path, acp_id: str) -> Path:
    """Create <agy_home>/conversations/<acp_id>.db with trajectory_meta row so acp_fake accepts session/resume."""
    db_path = agy_home / "conversations" / f"{acp_id}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS trajectory_meta (cascade_id TEXT)")
        conn.execute("INSERT INTO trajectory_meta (cascade_id) VALUES (?)", (acp_id,))
        conn.commit()
    return db_path


def snapshot_tree(roots: list[Path]) -> list[tuple[int, str, bool, int | None, int]]:
    """Capture every path, type, byte size, and mtime_ns under roots for read-only verification."""
    snap: list[tuple[int, str, bool, int | None, int]] = []
    for idx, root in enumerate(roots):
        if not root.exists():
            continue
        for p in sorted(root.rglob("*")):
            st_info = p.lstat()
            is_dir = p.is_dir() and not p.is_symlink()
            snap.append(
                (idx, p.relative_to(root).as_posix(), is_dir, None if is_dir else st_info.st_size, st_info.st_mtime_ns)
            )
    return snap


def _parse_json(raw: bytes) -> dict:
    try:
        return json.loads(raw)
    except ValueError:
        return {"_raw": raw.decode("utf-8", errors="replace")[:300]}


def flag_value(argv: list[str], flag: str) -> str | None:
    """Extract the value of --flag VALUE or --flag=VALUE from an argv list."""
    for i, arg in enumerate(argv):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def discover(flotilla, path="/api/import/projects", *, private=False):
    """Require successful discovery and optionally check its cache policy."""
    status, headers, raw = flotilla.http(path)
    assert status == 200, raw
    if private:
        assert headers.get("Cache-Control") == "private, no-store"
    return _parse_json(raw)


def submit(flotilla, path, driver, session_id, *, expected=200, private=False, **fields):
    """Submit an import and check the response status and optional cache policy."""
    payload = dict(path=str(path), driver=driver, session_id=session_id, **fields)
    status, headers, raw = flotilla.post_json("/api/import/session", payload)
    body = _parse_json(raw)
    assert status == expected, (payload, body)
    if private:
        assert headers.get("Cache-Control") == "private, no-store"
    return body


def import_and_wait(flotilla, proj, driver, sid, name, **fields):
    """Check that the imported SDK session is identified correctly and goes idle."""
    reply = submit(flotilla, proj, driver, sid, name=name, private=True, **fields)
    assert reply["ok"] is True
    assert reply["name"] == name
    assert reply["driver"] == driver
    assert reply["session_id"] == sid
    assert reply["path"] == str(proj.resolve())
    row = flotilla.wait_session(name, {"running": True, "status": "idle"}, timeout=20)
    assert row and row["driver"] == driver and row["kind"] == "sdk", row
    return reply


def expected_session(driver, path, session_id, title, updated_ts, message_count, model=None):
    """Build a complete expected session record before import."""
    return dict(
        driver=driver,
        path=path,
        session_id=session_id,
        title=title,
        updated_ts=updated_ts,
        message_count=message_count,
        model=model,
        already_imported_as=None,
    )


def expected_project(path, latest_ts, *, drivers=("claude",), count=1, exists=True):
    """Build an exact discovery result for a project."""
    return dict(path=path, latest_ts=latest_ts, drivers=list(drivers), session_count=count, exists=exists)


def add_board_session(
    server: Server,
    name: str,
    *,
    driver: str | None,
    sid: str | None,
    running: bool = True,
    kind: str = "sdk",
    agent: str | None = None,
    ts_offset: int = 0,
) -> None:
    """Append session_new and session_state events directly to an in-memory Server log."""
    base_dir = str(server.config.home / "proj" / name)
    seed_session(
        server, name, base_dir, sid, driver=driver, kind=kind, running=running, agent=agent, ts_offset=ts_offset
    )


# ---- D1-D7: Discovery — projects (GET /api/import/projects)


def test_d1_discover_projects_merges_claude_and_codex_with_headers(flotilla, stores):
    """D1: GET /api/import/projects merges Claude (2 sessions) and Codex (1 non-subagent rollout) for the same folder
    with exact payload, drivers list, Cache-Control: private, no-store, and HTTP Basic auth enforcement."""
    proj_a = flotilla.tmp("proj-a")
    proj_a.mkdir(parents=True)
    real_a = str(proj_a.resolve())

    seed_prompt(stores, proj_a, "11111111-1111-1111-1111-111111111111", "2026-12-20T10:00:00.000Z", "first task")
    seed_prompt(stores, proj_a, "22222222-2222-2222-2222-222222222222", "2026-12-22T12:00:00.000Z", "second task")
    codex_tid = "33333333-3333-3333-3333-333333333333"
    seed_codex_rollout(
        stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T09-00-00-{codex_tid}.jsonl",
        [
            codex_meta("2026-12-23T09:00:00.000Z", codex_tid, real_a),
            codex_response_msg("2026-12-23T09:00:00.000Z", "user", "third task"),
        ],
    )

    flotilla.start_server(**stores.env_overrides())

    unauth_status, _, _ = flotilla.http("/api/import/projects", auth=False)
    assert unauth_status == 401

    body = discover(flotilla, private=True)
    assert body == {
        "projects": [expected_project(real_a, "2026-12-23T09:00:00.000Z", drivers=["claude", "codex"], count=3)],
        "drivers": ALL_DRIVERS,
    }


def test_d2_projects_sorted_by_latest_ts_desc_path_asc_and_missing_dir(flotilla, stores):
    """D2: Multiple projects sort by latest_ts desc then path asc; missing directories return exists: false with
    lexical normalized path."""
    proj_b = flotilla.tmp("proj-b")
    proj_z = flotilla.tmp("proj-z")
    proj_b.mkdir(parents=True)
    proj_z.mkdir(parents=True)
    real_b = str(proj_b.resolve())
    real_z = str(proj_z.resolve())

    # Missing directory with redundant segments that should lexically normalize before proj-b alphabetically
    raw_missing = f"{flotilla.tmp()}/gone/../proj-a/"
    norm_missing = str(flotilla.tmp("proj-a").resolve())
    assert not Path(norm_missing).exists()

    seed_prompt(stores, proj_z, "aaaaaaaa-0000-0000-0000-000000000001", "2026-12-21T10:00:00.000Z", "older")
    seed_prompt(stores, proj_b, "aaaaaaaa-0000-0000-0000-000000000002", "2026-12-22T10:00:00.000Z", "tied newer b")
    seed_prompt(
        stores,
        norm_missing,
        "aaaaaaaa-0000-0000-0000-000000000003",
        "2026-12-22T10:00:00.000Z",
        "tied newer missing a",
        cwd=raw_missing,
    )

    flotilla.start_server(**stores.env_overrides())
    body = discover(flotilla, private=True)
    assert body["projects"] == [
        expected_project(norm_missing, "2026-12-22T10:00:00.000Z", exists=False),
        expected_project(real_b, "2026-12-22T10:00:00.000Z"),
        expected_project(real_z, "2026-12-21T10:00:00.000Z"),
    ]


def test_d3_projects_driver_filter_and_unknown_driver_422(flotilla, stores):
    """D3: ?driver=codex filters projects, counts, drivers, and latest_ts to Codex only; unknown driver returns 422."""
    proj_a = flotilla.tmp("proj-a")
    proj_b = flotilla.tmp("proj-b")
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    real_a = str(proj_a.resolve())

    seed_prompt(stores, proj_a, "c1111111-1111-1111-1111-111111111111", "2026-12-25T15:00:00.000Z", "newer claude")
    seed_prompt(stores, proj_b, "c2222222-2222-2222-2222-222222222222", "2026-12-25T16:00:00.000Z", "only claude")
    tid = "d1111111-1111-1111-1111-111111111111"
    seed_codex_rollout(
        stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T09-00-00-{tid}.jsonl",
        [codex_meta("2026-12-23T09:00:00.000Z", tid, real_a)],
    )

    flotilla.start_server(**stores.env_overrides())

    body = discover(flotilla, "/api/import/projects?driver=codex", private=True)
    assert body == {
        "projects": [expected_project(real_a, "2026-12-23T09:00:00.000Z", drivers=["codex"])],
        "drivers": ALL_DRIVERS,
    }

    bad_status, bad_headers, _ = flotilla.http("/api/import/projects?driver=unknown")
    assert bad_status == 422
    assert bad_headers.get("Cache-Control") == "private, no-store"


def test_d4_projects_query_case_insensitive_substring(flotilla, stores):
    """D4: ?q=Proj-B filters case-insensitively by substring match against project path."""
    p_alpha = flotilla.tmp("alpha-one")
    p_beta = flotilla.tmp("my-proj-b-service")
    p_gamma = flotilla.tmp("gamma-three")
    for p in (p_alpha, p_beta, p_gamma):
        p.mkdir(parents=True)

    for idx, p in enumerate((p_alpha, p_beta, p_gamma), 1):
        seed_prompt(
            stores, p, f"00000000-0000-0000-0000-00000000000{idx}", f"2026-12-2{idx}T10:00:00.000Z", f"work {idx}"
        )

    flotilla.start_server(**stores.env_overrides())

    body = discover(flotilla, "/api/import/projects?q=Proj-B", private=True)
    assert [p["path"] for p in body["projects"]] == [str(p_beta.resolve())]


def test_d5_empty_or_missing_stores_return_empty_projects(flotilla):
    """D5: Missing or empty native agent stores return HTTP 200 with empty projects list and all 4 drivers."""
    missing_root = flotilla.base / "missing-stores"
    stores = NativeStores.under(missing_root, claude_home=missing_root / "no-claude", user_home=flotilla.user_home)
    flotilla.start_server(**stores.env_overrides())

    body = discover(flotilla, private=True)
    assert body == {"projects": [], "drivers": ALL_DRIVERS}


def test_d6_corrupt_and_missing_table_sqlite_skipped_gracefully(flotilla, stores):
    """D6: Corrupt or schema-missing opencode.db and conversation_summaries.db are skipped gracefully without 500."""
    proj, real_proj = project(flotilla.tmp("proj-ok"))
    seed_prompt(stores, proj, "44444444-4444-4444-4444-444444444444", "2026-12-23T08:00:00.000Z", "still works")

    # Case 1: corrupt bytes in both SQLite DBs
    oc_db = stores.xdg_data_home / "opencode" / "opencode.db"
    oc_db.parent.mkdir(parents=True, exist_ok=True)
    oc_db.write_bytes(b"not a valid sqlite database at all")
    agy_db = stores.agy_home / "conversation_summaries.db"
    agy_db.parent.mkdir(parents=True, exist_ok=True)
    agy_db.write_bytes(b"corrupt agy summary db")

    flotilla.start_server(**stores.env_overrides())
    body = discover(flotilla)
    assert [p["path"] for p in body["projects"]] == [real_proj]
    assert body["projects"][0]["drivers"] == ["claude"]

    # Case 2: valid SQLite files lacking expected tables
    oc_db.unlink()
    agy_db.unlink()
    for db in (oc_db, agy_db):
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            conn.commit()

    body2 = discover(flotilla)
    assert [p["path"] for p in body2["projects"]] == [real_proj]
    assert body2["projects"][0]["drivers"] == ["claude"]


def test_d6_locked_sqlite_skipped_gracefully(tmp_path, native_stores):
    """D6: A locked opencode.db or conversation_summaries.db raising sqlite3.OperationalError is skipped gracefully."""
    proj, real_proj = project(tmp_path / "proj-lock")

    seed_prompt(
        native_stores, proj, "55555555-5555-5555-5555-555555555555", "2026-12-23T08:00:00.000Z", "claude survives lock"
    )
    oc_db = init_opencode_db(native_stores.xdg_data_home)
    insert_opencode_session(
        oc_db, "ses_locked", real_proj, "Locked", time_created=1798012800000, time_updated=1798012800000
    )
    agy_db = init_agy_summaries_db(native_stores.agy_home)
    create_agy_conv_db(native_stores.agy_home, "agy-locked")
    insert_agy_summary(
        agy_db,
        "agy-locked",
        title="Locked Agy",
        workspace_uris=json.dumps([proj.resolve().as_uri()]),
        last_modified_time="2026-12-23T09:00:00.000Z",
    )

    cfg = make_config(native_stores, tmp_path / "srv")
    lock_oc = sqlite3.connect(oc_db, isolation_level=None)
    lock_agy = sqlite3.connect(agy_db, isolation_level=None)
    try:
        lock_oc.execute("BEGIN EXCLUSIVE")
        lock_agy.execute("BEGIN EXCLUSIVE")
        projects = import_sessions.discover_projects(config=cfg)
    finally:
        lock_oc.execute("ROLLBACK")
        lock_agy.execute("ROLLBACK")
        lock_oc.close()
        lock_agy.close()

    assert projects == [expected_project(real_proj, "2026-12-23T08:00:00.000Z")]


def test_d7_symlink_alias_merges_into_canonical_realpath(flotilla, stores):
    """D7: Claude cwd via symlink and Codex cwd via target merge into one project under realpath with session_count 2."""
    real_proj = flotilla.tmp("real-proj")
    real_proj.mkdir(parents=True)
    link_proj = flotilla.tmp("link-proj")
    link_proj.symlink_to(real_proj)
    canonical = str(real_proj.resolve())

    seed_prompt(
        stores,
        link_proj,
        "66666666-6666-6666-6666-666666666666",
        "2026-12-22T10:00:00.000Z",
        "via symlink",
        cwd=str(link_proj),
    )
    codex_tid = "77777777-7777-7777-7777-777777777777"
    seed_codex_rollout(
        stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T11-00-00-{codex_tid}.jsonl",
        [codex_meta("2026-12-23T11:00:00.000Z", codex_tid, canonical)],
    )

    flotilla.start_server(**stores.env_overrides())

    body = discover(flotilla)
    assert body["projects"] == [
        expected_project(canonical, "2026-12-23T11:00:00.000Z", drivers=["claude", "codex"], count=2)
    ]

    sess_body = discover(flotilla, f"/api/import/sessions?path={quote(str(link_proj))}")
    assert sess_body["path"] == canonical
    assert {(s["driver"], s["session_id"]) for s in sess_body["sessions"]} == {
        ("claude", "66666666-6666-6666-6666-666666666666"),
        ("codex", codex_tid),
    }


# ---- D8-D15: Discovery — per-path sessions (GET /api/import/sessions)


def test_d8_claude_slug_matching_special_chars_long_path_and_skips_subagents(flotilla, stores):
    """D8: Claude slug matching uses claude_agent_sdk.project_key_for_directory for special chars and >200-char paths,
    and skips subagents/*.jsonl."""

    special_dir = flotilla.tmp("my_app.v2", "sub dir")
    special_dir.mkdir(parents=True)
    sid_special = "88888888-0000-0000-0000-000000000001"
    special_slug = claude_agent_sdk.project_key_for_directory(str(special_dir.resolve()))
    seed_prompt(
        stores, special_dir.resolve(), sid_special, "2026-12-23T10:00:00.000Z", "top level session", slug=special_slug
    )
    # Subagent transcript nested under <slug>/<sid>/subagents/*.jsonl must be skipped
    write_jsonl(
        stores.claude_home / "projects" / special_slug / sid_special / "subagents" / "agent-sub1.jsonl",
        [claude_user("2026-12-23T10:05:00.000Z", "subagent work", cwd=str(special_dir.resolve()))],
    )

    # Path longer than 200 characters (exercises djb2 hash truncation in project_key_for_directory)
    long_dir = flotilla.tmp("long", "seg-" + "a" * 90, "seg-" + "b" * 90, "leaf-" + "c" * 40)
    long_dir.mkdir(parents=True)
    assert len(str(long_dir.resolve())) > 200
    sid_long = "88888888-0000-0000-0000-000000000002"
    long_slug = claude_agent_sdk.project_key_for_directory(str(long_dir.resolve()))
    assert len(long_slug) > 200 and long_slug.count("-") > 1
    seed_prompt(stores, long_dir.resolve(), sid_long, "2026-12-23T11:00:00.000Z", "long path session", slug=long_slug)

    flotilla.start_server(**stores.env_overrides())

    body1 = discover(flotilla, f"/api/import/sessions?path={quote(str(special_dir))}&driver=claude")
    assert [s["session_id"] for s in body1["sessions"]] == [sid_special]

    body2 = discover(flotilla, f"/api/import/sessions?path={quote(str(long_dir))}&driver=claude")
    assert [s["session_id"] for s in body2["sessions"]] == [sid_long]


def test_d9_claude_metadata_extraction(tmp_path, native_stores):
    """D9: Claude title priority (custom-title > ai-title > first eligible user text truncated to 120 chars > ''),
    message_count, model (assistant then api-request fallback), and updated_ts (latest timestamp then mtime)."""
    proj, real_proj = project(tmp_path / "claude-meta")
    cfg = make_config(native_stores, tmp_path / "srv")

    # 1. custom-title wins over ai-title and user; latest non-empty customTitle wins; deduped assistant message.id;
    #    excluded isMeta & tool_result-only user records; last non-empty assistant model wins.
    sid_custom = "c9000001-0000-0000-0000-000000000001"
    seed_claude_session(
        native_stores.claude_home,
        real_proj,
        sid_custom,
        [
            claude_user("2026-12-20T10:00:00.000Z", "meta note", cwd=real_proj, is_meta=True),
            claude_user("2026-12-20T10:00:01.000Z", "first real prompt", cwd=real_proj),
            {"type": "ai-title", "aiTitle": "AI Generated Name", "timestamp": "2026-12-20T10:00:02.000Z"},
            {"type": "custom-title", "customTitle": "Old Custom", "timestamp": "2026-12-20T10:00:03.000Z"},
            {"type": "custom-title", "customTitle": "Final Custom Title", "timestamp": "2026-12-20T10:00:04.000Z"},
            {"type": "custom-title", "customTitle": "   ", "timestamp": "2026-12-20T10:00:05.000Z"},
            # Two streaming chunks sharing message.id -> counted as 1 assistant message
            claude_assistant("2026-12-20T10:00:06.000Z", "part 1", mid="m-dup", model="claude-haiku-4-5"),
            claude_assistant("2026-12-20T10:00:07.000Z", "part 2", mid="m-dup", model="claude-haiku-4-5"),
            # Tool-result-only user record -> NOT counted in message_count
            claude_user(
                "2026-12-20T10:00:08.000Z",
                [{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}],
                cwd=real_proj,
            ),
            # Assistant record lacking message.id -> counted as 1; later non-empty model wins
            claude_assistant("2026-12-20T10:00:09.000Z", "no id reply", mid=None, model="claude-opus-4-6"),
            claude_assistant("2026-12-20T10:00:10.000Z", "second no id", mid=None, model=""),
        ],
    )

    # 2. ai-title wins when no custom-title; api-request params.model fallback when no assistant model
    sid_ai = "c9000002-0000-0000-0000-000000000002"
    seed_claude_session(
        native_stores.claude_home,
        real_proj,
        sid_ai,
        [
            claude_user("2026-12-20T09:00:00.000Z", "user question", cwd=real_proj),
            {"type": "ai-title", "aiTitle": "Earlier AI", "timestamp": "2026-12-20T09:00:01.000Z"},
            {"type": "ai-title", "aiTitle": "Latest AI Title", "timestamp": "2026-12-20T09:00:02.000Z"},
            {"type": "api-request", "timestamp": "2026-12-20T09:00:03.000Z", "params": {"model": "claude-sonnet-4-6"}},
        ],
    )

    # 3. User text fallback: skips isMeta, command, and flotilla messages; collapses newlines and truncates to 120 chars
    sid_user = "c9000003-0000-0000-0000-000000000003"
    long_prompt = "Line one\n\t  line two " + "x" * 130
    expected_truncated = ("Line one line two " + "x" * 130)[:119] + "…"
    assert len(expected_truncated) == 120
    seed_claude_session(
        native_stores.claude_home,
        real_proj,
        sid_user,
        [
            claude_user("2026-12-20T08:00:00.000Z", "meta ignored", cwd=real_proj, is_meta=True),
            claude_user("2026-12-20T08:00:01.000Z", "<command-name>/clear</command-name>", cwd=real_proj),
            claude_user(
                "2026-12-20T08:00:02.000Z",
                '<flotilla-alert kind="session">lead stopped</flotilla-alert>',
                cwd=real_proj,
            ),
            claude_user("2026-12-20T08:00:03.000Z", long_prompt, cwd=real_proj),
        ],
    )

    # 4. Empty title, null model, mtime fallback when no timestamp present
    sid_empty = "c9000004-0000-0000-0000-000000000004"
    empty_path = seed_claude_session(
        native_stores.claude_home, real_proj, sid_empty, [{"type": "system", "subtype": "init", "cwd": real_proj}]
    )
    fixed_mtime = datetime(2026, 12, 19, 7, 30, 0, tzinfo=UTC).timestamp()
    os.utime(empty_path, (fixed_mtime, fixed_mtime))

    res = import_sessions.discover_sessions(real_proj, driver="claude", config=cfg)
    by_id = {s["session_id"]: s for s in res["sessions"]}

    assert by_id[sid_custom] == expected_session(
        "claude", real_proj, sid_custom, "Final Custom Title", "2026-12-20T10:00:10.000Z", 4, "claude-opus-4-6"
    )
    assert by_id[sid_ai] == expected_session(
        "claude", real_proj, sid_ai, "Latest AI Title", "2026-12-20T09:00:03.000Z", 1, "claude-sonnet-4-6"
    )
    assert by_id[sid_user]["title"] == expected_truncated
    assert by_id[sid_user]["model"] is None
    assert by_id[sid_user]["updated_ts"] == "2026-12-20T08:00:03.000Z"

    assert by_id[sid_empty] == expected_session("claude", real_proj, sid_empty, "", "2026-12-19T07:30:00.000Z", 0)


def test_d10_codex_metadata_extraction_and_first_session_meta_only(tmp_path, native_stores):
    """D10: Codex reads ONLY the first session_meta per rollout, skips subagents, prefers session_index.jsonl title,
    skips boilerplate user blocks, falls back to event_msg user_message, and extracts turn_context model & mtime."""
    proj, real_proj = project(tmp_path / "codex-meta")
    cfg = make_config(native_stores, tmp_path / "srv")

    # Excluded 1: subagent first session_meta followed by parent session_meta later in the SAME file
    seed_codex_rollout(
        native_stores.codex_home,
        "2026/12/23/rollout-2026-12-23T08-00-00-sub-with-parent.jsonl",
        [
            codex_meta(
                "2026-12-23T08:00:00.000Z",
                "sub-first-id",
                real_proj,
                source={"subagent": {"thread_spawn": {"parent_thread_id": "parent-fake-id"}}},
            ),
            codex_meta("2026-12-23T08:00:01.000Z", "parent-fake-id", real_proj, thread_source="user"),
            codex_response_msg("2026-12-23T08:00:02.000Z", "user", "subagent prompt"),
        ],
    )
    # Excluded 2: thread_source == "subagent"
    seed_codex_rollout(
        native_stores.codex_home,
        "2026/12/23/rollout-2026-12-23T08-01-00-sub-ts.jsonl",
        [codex_meta("2026-12-23T08:01:00.000Z", "sub-ts-id", real_proj, thread_source="subagent")],
    )
    # Excluded 3: source dict containing "subagent"
    seed_codex_rollout(
        native_stores.codex_home,
        "2026/12/23/rollout-2026-12-23T08-02-00-sub-dict.jsonl",
        [codex_meta("2026-12-23T08:02:00.000Z", "sub-dict-id", real_proj, source={"subagent": "review"})],
    )

    # Included 1: title from session_index.jsonl (latest non-empty), model from last non-empty turn_context
    tid_indexed = "d10-0001"
    seed_codex_index(
        native_stores.codex_home,
        [
            {"id": tid_indexed, "thread_name": "Initial thread name", "updated_at": "2026-12-23T09:00:00.000Z"},
            {"id": tid_indexed, "thread_name": "Latest indexed title", "updated_at": "2026-12-23T09:05:00.000Z"},
            {"id": tid_indexed, "thread_name": "  ", "updated_at": "2026-12-23T09:06:00.000Z"},
        ],
    )
    seed_codex_rollout(
        native_stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T09-00-00-{tid_indexed}.jsonl",
        [
            codex_meta("2026-12-23T09:00:00.000Z", tid_indexed, real_proj),
            codex_turn_context("2026-12-23T09:00:01.000Z", "gpt-5-mini", real_proj),
            codex_response_msg("2026-12-23T09:00:02.000Z", "user", "Prompt overridden by index"),
            codex_response_msg("2026-12-23T09:00:03.000Z", "assistant", "Done"),
            codex_turn_context("2026-12-23T09:00:04.000Z", "gpt-5.4", real_proj),
            codex_turn_context("2026-12-23T09:00:05.000Z", "", real_proj),
        ],
    )

    # Included 2: boilerplate skipped, multiline >120 chars truncated to 120 with "…"
    tid_boiler = "d10-0002"
    long_user = "Fix the\n  flaky test " + "z" * 130
    expected_long = ("Fix the flaky test " + "z" * 130)[:119] + "…"
    assert len(expected_long) == 120
    seed_codex_rollout(
        native_stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T08-30-00-{tid_boiler}.jsonl",
        [
            codex_meta("2026-12-23T08:30:00.000Z", tid_boiler, real_proj),
            codex_response_msg("2026-12-23T08:30:01.000Z", "user", "# AGENTS.md instructions for /tmp/repo"),
            codex_response_msg(
                "2026-12-23T08:30:02.000Z", "user", "<environment_context><cwd>/tmp</cwd></environment_context>"
            ),
            codex_response_msg(
                "2026-12-23T08:30:03.000Z", "user", "<permissions instructions>strict</permissions instructions>"
            ),
            codex_response_msg("2026-12-23T08:30:04.000Z", "user", "<collaboration_mode>solo</collaboration_mode>"),
            codex_response_msg("2026-12-23T08:30:05.000Z", "user", "<turn_aborted>cancelled</turn_aborted>"),
            codex_response_msg("2026-12-23T08:30:06.000Z", "user", "<INSTRUCTIONS>follow rules</INSTRUCTIONS>"),
            codex_response_msg("2026-12-23T08:30:07.000Z", "user", long_user),
            codex_response_msg("2026-12-23T08:30:08.000Z", "assistant", "Fixed it."),
        ],
    )

    # Included 3: event_msg user_message fallback (no response_item user messages) + mtime fallback + null model
    tid_event = "d10-0003"
    ev_path = seed_codex_rollout(
        native_stores.codex_home,
        f"2026/12/22/rollout-2026-12-22T07-00-00-{tid_event}.jsonl",
        [
            codex_meta(None, tid_event, real_proj),
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Event fallback prompt"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Second event prompt"}},
        ],
    )
    fixed_mtime = datetime(2026, 12, 22, 7, 15, 0, tzinfo=UTC).timestamp()
    os.utime(ev_path, (fixed_mtime, fixed_mtime))

    res = import_sessions.discover_sessions(real_proj, driver="codex", config=cfg)
    assert [s["session_id"] for s in res["sessions"]] == [tid_indexed, tid_boiler, tid_event]
    by_id = {s["session_id"]: s for s in res["sessions"]}

    assert by_id[tid_indexed] == expected_session(
        "codex", real_proj, tid_indexed, "Latest indexed title", "2026-12-23T09:00:05.000Z", 2, "gpt-5.4"
    )
    assert by_id[tid_boiler] == expected_session(
        "codex", real_proj, tid_boiler, expected_long, "2026-12-23T08:30:08.000Z", 2
    )
    assert by_id[tid_event] == expected_session(
        "codex", real_proj, tid_event, "Event fallback prompt", "2026-12-22T07:15:00.000Z", 2
    )


def test_d11_opencode_metadata_extraction(tmp_path, native_stores):
    """D11: OpenCode reads opencode.db mode=ro, filters top-level unarchived sessions for path, formats epoch ms to
    UTC ISO, counts message rows, extracts latest modelID/model.modelID, and truncates title to 120 chars."""
    proj = tmp_path / "oc-meta"
    other = tmp_path / "oc-other"
    proj.mkdir()
    other.mkdir()
    real_proj = str(proj.resolve())
    cfg = make_config(native_stores, tmp_path / "srv")

    db = init_opencode_db(native_stores.xdg_data_home)
    ts_created_1 = int(datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)
    ts_updated_1 = int(datetime(2026, 12, 23, 12, 30, 45, 500000, tzinfo=UTC).timestamp() * 1000)
    ts_created_2 = int(datetime(2026, 12, 22, 8, 0, 0, tzinfo=UTC).timestamp() * 1000)
    ts_created_3 = int(datetime(2026, 12, 21, 6, 0, 0, tzinfo=UTC).timestamp() * 1000)

    # Included 1: parent_id NULL, time_archived NULL, latest modelID from assistant message
    insert_opencode_session(
        db, "ses_main", real_proj, "Build feature", time_created=ts_created_1, time_updated=ts_updated_1
    )
    insert_opencode_message(
        db, "msg_1", "ses_main", {"role": "user", "model": {"modelID": "gpt-old"}}, time_created=ts_created_1 + 1000
    )
    insert_opencode_message(
        db, "msg_2", "ses_main", {"role": "assistant", "modelID": "claude-sonnet-4-6"}, time_created=ts_created_1 + 2000
    )

    # Included 2: parent_id "", time_updated NULL -> falls back to time_created, nested model.modelID, >120 char title
    long_title = "Refactor\n\tauth " + "k" * 130
    expected_title = ("Refactor auth " + "k" * 130)[:119] + "…"
    assert len(expected_title) == 120
    insert_opencode_session(
        db, "ses_nested", real_proj, long_title, time_created=ts_created_2, time_updated=None, parent_id=""
    )
    insert_opencode_message(
        db,
        "msg_3",
        "ses_nested",
        {"role": "user", "model": {"providerID": "anthropic", "modelID": "claude-opus-4-6"}},
        time_created=ts_created_2 + 500,
    )

    # Included 3: zero messages -> message_count 0, model None
    insert_opencode_session(
        db, "ses_empty", real_proj, "Fresh session", time_created=ts_created_3, time_updated=ts_created_3
    )

    # Excluded: child session, archived session, different directory
    insert_opencode_session(
        db,
        "ses_child",
        real_proj,
        "Subagent",
        time_created=ts_created_1,
        time_updated=ts_updated_1,
        parent_id="ses_main",
    )
    insert_opencode_session(
        db,
        "ses_arch",
        real_proj,
        "Archived",
        time_created=ts_created_1,
        time_updated=ts_updated_1,
        time_archived=ts_updated_1,
    )
    insert_opencode_session(
        db, "ses_other_dir", str(other.resolve()), "Other dir", time_created=ts_created_1, time_updated=ts_updated_1
    )

    res = import_sessions.discover_sessions(real_proj, driver="opencode", config=cfg)
    assert [s["session_id"] for s in res["sessions"]] == ["ses_main", "ses_nested", "ses_empty"]
    by_id = {s["session_id"]: s for s in res["sessions"]}

    assert by_id["ses_main"] == expected_session(
        "opencode", real_proj, "ses_main", "Build feature", "2026-12-23T12:30:45.500Z", 2, "claude-sonnet-4-6"
    )
    assert by_id["ses_nested"] == expected_session(
        "opencode", real_proj, "ses_nested", expected_title, "2026-12-22T08:00:00.000Z", 1, "claude-opus-4-6"
    )
    assert by_id["ses_empty"] == expected_session(
        "opencode", real_proj, "ses_empty", "Fresh session", "2026-12-21T06:00:00.000Z", 0
    )


def test_d12_antigravity_metadata_extraction(tmp_path, native_stores):
    """D12: Antigravity reads conversation_summaries.db mode=ro, filters top-level non-killed rows with matching
    file:// URI and existing conversations/<id>.db, parses nanosecond timestamps, falls back to preview and db mtime."""
    proj, real_proj = project(tmp_path / "my workspace")
    proj_uri = proj.resolve().as_uri()
    assert "%20" in proj_uri
    cfg = make_config(native_stores, tmp_path / "srv")

    db = init_agy_summaries_db(native_stores.agy_home)

    # Included 1: nanosecond ISO timestamp, positive step_count
    create_agy_conv_db(native_stores.agy_home, "agy-ok-1")
    insert_agy_summary(
        db,
        "agy-ok-1",
        title="Investigate latency",
        preview="Fallback preview",
        workspace_uris=json.dumps([proj_uri]),
        last_modified_time="2026-12-23T09:15:30.123456789Z",
        step_count=14,
    )

    # Included 2: blank title falls back to collapsed/truncated preview; blank last_modified_time falls back to db mtime;
    # negative step_count clamps to 0
    conv2 = create_agy_conv_db(native_stores.agy_home, "agy-ok-2")
    fixed_mtime = datetime(2026, 12, 21, 14, 0, 0, tzinfo=UTC).timestamp()
    os.utime(conv2, (fixed_mtime, fixed_mtime))
    long_preview = "Preview\n  summary " + "q" * 130
    expected_preview = ("Preview summary " + "q" * 130)[:119] + "…"
    assert len(expected_preview) == 120
    insert_agy_summary(
        db,
        "agy-ok-2",
        title="   ",
        preview=long_preview,
        workspace_uris=json.dumps([proj_uri]),
        last_modified_time="",
        step_count=-3,
    )

    # Excluded rows
    for cid, kwargs in [
        ("agy-non-top", {"non_top_level": 1}),
        ("agy-has-parent", {"parent_conversation_id": "agy-ok-1"}),
        ("agy-has-spawner", {"spawner_conversation_id": "agy-ok-1"}),
        ("agy-killed", {"killed": 1}),
        ("agy-bad-json", {"workspace_uris": "{not-json"}),
        ("agy-blank-uri", {"workspace_uris": ""}),
    ]:
        create_agy_conv_db(native_stores.agy_home, cid)
        insert_agy_summary(
            db,
            cid,
            title=cid,
            workspace_uris=kwargs.pop("workspace_uris", json.dumps([proj_uri])),
            last_modified_time="2026-12-23T10:00:00.000Z",
            **kwargs,
        )
    # Excluded because conversations/<id>.db does NOT exist on disk
    insert_agy_summary(
        db,
        "agy-no-db",
        title="Missing db file",
        workspace_uris=json.dumps([proj_uri]),
        last_modified_time="2026-12-23T11:00:00.000Z",
    )

    res = import_sessions.discover_sessions(real_proj, driver="antigravity", config=cfg)
    assert [s["session_id"] for s in res["sessions"]] == ["agy-ok-1", "agy-ok-2"]
    by_id = {s["session_id"]: s for s in res["sessions"]}

    assert by_id["agy-ok-1"] == expected_session(
        "antigravity", real_proj, "agy-ok-1", "Investigate latency", "2026-12-23T09:15:30.123Z", 14
    )
    assert by_id["agy-ok-2"] == expected_session(
        "antigravity", real_proj, "agy-ok-2", expected_preview, "2026-12-21T14:00:00.000Z", 0
    )


def test_d13_sessions_endpoint_sorting_empty_dir_tilde_and_422_validation(flotilla, stores):
    """D13: GET /api/import/sessions sorts by (updated_ts desc, driver asc, session_id asc), handles empty dirs and ~
    paths, and returns 422 on missing/blank/relative path or unknown driver."""
    proj, real_proj = project(flotilla.user_home / "My_App")
    empty_dir = flotilla.tmp("empty-folder")
    empty_dir.mkdir(parents=True)

    # Seed conversations with ties on updated_ts to test (updated_ts desc, driver asc, session_id asc)
    tie_ts = "2026-12-23T10:00:00.000Z"
    seed_prompt(stores, real_proj, "sid-b", tie_ts, "claude b")
    seed_prompt(stores, real_proj, "sid-a", tie_ts, "claude a")
    seed_codex_rollout(
        stores.codex_home,
        "2026/12/23/rollout-2026-12-23T10-00-00-codex-a.jsonl",
        [codex_meta(tie_ts, "codex-a", real_proj)],
    )
    seed_codex_rollout(
        stores.codex_home,
        "2026/12/24/rollout-2026-12-24T12-00-00-codex-newest.jsonl",
        [codex_meta("2026-12-24T12:00:00.000Z", "codex-newest", real_proj)],
    )

    flotilla.start_server(**stores.env_overrides())

    # Tilde expansion + exact tie-break sorting
    body = discover(flotilla, f"/api/import/sessions?path={quote('~/My_App')}", private=True)
    assert body["path"] == real_proj
    assert body["exists"] is True
    assert NAME.fullmatch(body["suggested_name"])
    assert [(s["driver"], s["session_id"]) for s in body["sessions"]] == [
        ("codex", "codex-newest"),
        ("claude", "sid-a"),
        ("claude", "sid-b"),
        ("codex", "codex-a"),
    ]

    # Empty existing directory -> 200, exists: true, sessions: []
    b_empty = discover(flotilla, f"/api/import/sessions?path={quote(str(empty_dir))}", private=True)
    assert b_empty["path"] == str(empty_dir.resolve())
    assert b_empty["exists"] is True
    assert b_empty["sessions"] == []
    assert NAME.fullmatch(b_empty["suggested_name"])

    # Invalid queries -> 422 with Cache-Control: private, no-store
    for bad_url in [
        "/api/import/sessions",
        "/api/import/sessions?path=",
        "/api/import/sessions?path=%20%20",
        "/api/import/sessions?path=relative/dir",
        f"/api/import/sessions?path={quote(real_proj)}&driver=bogus",
    ]:
        st, hdrs, _ = flotilla.http(bad_url)
        assert st == 422, bad_url
        assert hdrs.get("Cache-Control") == "private, no-store", bad_url


def test_d14_duplicate_ownership_marking_across_drivers_and_forget(tmp_path, native_stores):
    """D14: discover_sessions and import_holder mark active, stopped, legacy-screen, and native_conversation-mapped
    sessions with already_imported_as (first sorted name), and clear it after session_forget."""
    proj, real_proj = project(tmp_path / "dup-proj")

    # Seed native conversations for all 4 drivers in the same folder
    claude_active = "c-active-1"
    claude_legacy = "c-legacy-1"
    claude_free = "c-free-1"
    codex_native = "codex-native-1"
    oc_native = "ses_oc_native_1"
    agy_native = "agy-native-1"

    for sid in (claude_active, claude_legacy, claude_free):
        seed_prompt(native_stores, real_proj, sid, "2026-12-23T10:00:00.000Z", sid)
    seed_codex_rollout(
        native_stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T10-00-00-{codex_native}.jsonl",
        [codex_meta("2026-12-23T10:00:00.000Z", codex_native, real_proj)],
    )
    oc_db = init_opencode_db(native_stores.xdg_data_home)
    insert_opencode_session(oc_db, oc_native, real_proj, "OC", time_created=1798020000000, time_updated=1798020000000)
    agy_db = init_agy_summaries_db(native_stores.agy_home)
    create_agy_conv_db(native_stores.agy_home, agy_native)
    insert_agy_summary(
        agy_db,
        agy_native,
        title="Agy",
        workspace_uris=json.dumps([proj.resolve().as_uri()]),
        last_modified_time="2026-12-23T10:00:00.000Z",
    )

    server = make_server(native_stores, tmp_path / "srv")
    # Two sessions hold claude_active -> sorted first ("alpha") must win over "zeta"
    add_board_session(server, "zeta", driver="claude", sid=claude_active, running=True, ts_offset=1)
    add_board_session(server, "alpha", driver="claude", sid=claude_active, running=False, ts_offset=2)
    # Legacy screen session (driver=None, agent="claude")
    add_board_session(
        server, "legacy", driver=None, agent="claude", kind="screen", sid=claude_legacy, running=True, ts_offset=3
    )
    # Codex, OpenCode, Antigravity sessions mapped through native_conversation(state, board_sid)
    add_board_session(server, "cx-holder", driver="codex", sid="board-cx-sid", running=False, ts_offset=4)
    add_board_session(server, "oc-holder", driver="opencode", sid="board-oc-sid", running=True, ts_offset=5)
    add_board_session(server, "ag-holder", driver="antigravity", sid="board-ag-sid", running=True, ts_offset=6)

    (server.config.state / "codex").mkdir(parents=True, exist_ok=True)
    (server.config.state / "codex" / "board-cx-sid.json").write_text(json.dumps({"thread_id": codex_native}))
    (server.config.state / "opencode").mkdir(parents=True, exist_ok=True)
    (server.config.state / "opencode" / "board-oc-sid.json").write_text(json.dumps({"acp_session_id": oc_native}))
    (server.config.state / "antigravity").mkdir(parents=True, exist_ok=True)
    (server.config.state / "antigravity" / "board-ag-sid.json").write_text(json.dumps({"acp_session_id": agy_native}))

    res = import_sessions.discover_sessions(real_proj, server=server)
    holders = {(s["driver"], s["session_id"]): s["already_imported_as"] for s in res["sessions"]}
    assert holders == {
        ("claude", claude_active): "alpha",
        ("claude", claude_legacy): "legacy",
        ("claude", claude_free): None,
        ("codex", codex_native): "cx-holder",
        ("opencode", oc_native): "oc-holder",
        ("antigravity", agy_native): "ag-holder",
    }
    assert import_sessions.import_holder(server, "claude", claude_active) == "alpha"
    assert import_sessions.import_holder(server, "claude", claude_free) is None

    # Forget alpha and zeta -> claude_active becomes unimported (already_imported_as: None)
    server.log.append({"ts": "2026-12-23T11:00:00.000Z", "type": "session_forget", "name": "alpha"})
    server.log.append({"ts": "2026-12-23T11:00:01.000Z", "type": "session_forget", "name": "zeta"})
    res_after = import_sessions.discover_sessions(real_proj, server=server)
    by_pair = {(s["driver"], s["session_id"]): s["already_imported_as"] for s in res_after["sessions"]}
    assert by_pair[("claude", claude_active)] is None
    assert import_sessions.import_holder(server, "claude", claude_active) is None


def test_d15_discovery_is_strictly_read_only(flotilla, stores):
    """D15: Calling GET /api/import/projects and GET /api/import/sessions never creates, modifies, or deletes any file
    or SQLite WAL/SHM sidecar under native storage roots."""
    proj, real_proj = project(flotilla.tmp("ro-proj"))

    seed_prompt(stores, real_proj, "ro-claude-1", "2026-12-23T10:00:00.000Z", "read only claude")
    seed_codex_rollout(
        stores.codex_home,
        "2026/12/23/rollout-2026-12-23T10-00-00-ro-codex-1.jsonl",
        [codex_meta("2026-12-23T10:00:00.000Z", "ro-codex-1", real_proj)],
    )
    seed_codex_index(stores.codex_home, [{"id": "ro-codex-1", "thread_name": "RO Codex"}])
    oc_db = init_opencode_db(stores.xdg_data_home)
    insert_opencode_session(
        oc_db, "ses_ro_1", real_proj, "RO OpenCode", time_created=1798020000000, time_updated=1798020000000
    )
    insert_opencode_message(db_path=oc_db, mid="m1", sid="ses_ro_1", data={"role": "user"}, time_created=1798020001000)
    agy_db = init_agy_summaries_db(stores.agy_home)
    create_agy_conv_db(stores.agy_home, "agy-ro-1")
    insert_agy_summary(
        agy_db,
        "agy-ro-1",
        title="RO Agy",
        workspace_uris=json.dumps([proj.resolve().as_uri()]),
        last_modified_time="2026-12-23T10:00:00.000Z",
    )

    # Keep startup version probes from running host CLIs against the stores under observation.
    flotilla.start_server(PATH=str(flotilla.bin), **stores.env_overrides())
    before = snapshot_tree(stores.all_roots())

    discover(flotilla)
    for d in ALL_DRIVERS:
        discover(flotilla, f"/api/import/projects?driver={d}")
        discover(flotilla, f"/api/import/sessions?path={quote(real_proj)}&driver={d}")
    discover(flotilla, f"/api/import/sessions?path={quote(real_proj)}")

    after = snapshot_tree(stores.all_roots())
    assert after == before


# ---- D16-D19: Import execution per driver (Claude, Codex, OpenCode, Antigravity)


@needs_screen
def test_d16_import_claude_session_resumes_logs_replays_and_renders_chat(flotilla, stores):
    """D16: POST /api/import/session for Claude resumes via --resume <sid>, logs session_new with imported_from and
    session_summary, replays imported_from via GET /api/board?at=, and renders pre-existing chat immediately."""
    proj, real_proj = project(flotilla.tmp("proj-claude"))
    sid = str(uuid.uuid4())

    seed_claude_session(
        stores.claude_home,
        real_proj,
        sid,
        [
            claude_user("2026-12-23T09:00:00.000Z", "Analyze the crash log", cwd=real_proj, sid=sid),
            claude_assistant(
                "2026-12-23T09:00:05.000Z",
                "The crash is caused by a null dereference.",
                mid="msg-c1",
                model="claude-opus-4-6",
                cwd=real_proj,
                sid=sid,
            ),
        ],
    )

    flotilla.start_server(**stores.env_overrides())

    reply = import_and_wait(flotilla, proj, "claude", sid, "imp-claude", summary="Carry on work")
    assert isinstance(reply["message"], str) and reply["message"]

    sdk_dir = flotilla.sdk_dir(sid)
    assert wait_for(lambda: (sdk_dir / "starts").exists(), 10, 0.05)
    assert (sdk_dir / "starts").read_text().splitlines() == ["resume"]
    argv = json.loads((sdk_dir / "argv.json").read_text())
    assert flag_value(argv, "--resume") == sid, argv
    assert (sdk_dir / "cwd").read_text() == real_proj

    expected_imported_from = {"driver": "claude", "session_id": sid, "path": real_proj}
    new_ev = next(e for e in flotilla.session_news() if e.get("name") == "imp-claude")
    assert new_ev["imported_from"] == expected_imported_from

    summary_evs = [e for e in events_of(flotilla, "session_summary") if e.get("session") == new_ev["id"]]
    assert summary_evs and summary_evs[-1]["text"] == "Carry on work"

    board = flotilla.board()
    assert board["sessions"]["imp-claude"]["imported_from"] == expected_imported_from

    chat_items = flotilla.get_json("/api/sessions/imp-claude/chat")["items"]
    messages = [(it["kind"], it["text"]) for it in chat_items if it["kind"] in ("user", "assistant")]
    assert messages == [("user", "Analyze the crash log"), ("assistant", "The crash is caused by a null dereference.")]


def test_d17_backfill_codex_history_skips_boilerplate_and_is_idempotent(tmp_path):
    """D17: backfill_codex_history writes state/codex/<sid>.jsonl skipping boilerplate user injections and returns
    True once, then False without overwriting when already populated."""
    state = tmp_path / "state"
    sid = "tid-backfill-1"
    rollout = tmp_path / f"rollout-2026-12-23T09-00-00-{sid}.jsonl"
    write_jsonl(
        rollout,
        [
            codex_meta("2026-12-23T09:00:00.000Z", sid, "/tmp/proj"),
            codex_response_msg("2026-12-23T09:00:01.000Z", "user", "# AGENTS.md instructions for /tmp/proj"),
            codex_response_msg("2026-12-23T09:00:02.000Z", "user", "<environment_context>env</environment_context>"),
            codex_response_msg("2026-12-23T09:00:03.000Z", "user", "Real codex question"),
            codex_response_msg("2026-12-23T09:00:04.000Z", "assistant", "Real codex answer"),
        ],
    )

    assert import_sessions.backfill_codex_history(state, sid, rollout) is True
    dest = state / "codex" / f"{sid}.jsonl"
    assert dest.is_file()
    raw = dest.read_text()
    assert "Real codex question" in raw
    assert "Real codex answer" in raw
    assert "AGENTS.md instructions" not in raw
    assert "<environment_context>" not in raw

    sentinel = raw + '{"sentinel": true}\n'
    dest.write_text(sentinel)
    assert import_sessions.backfill_codex_history(state, sid, rollout) is False
    assert dest.read_text() == sentinel


@needs_screen
def test_d17_import_codex_session_backfills_resumes_and_no_duplicate_chat(flotilla, stores):
    """D17: POST /api/import/session for Codex backfills state/codex/<tid>.jsonl, resumes via thread/resume, exposes
    CodexDriver.native_conversation, and renders existing messages with zero duplication after runner connects."""
    install_codex_fake(flotilla)
    proj, real_proj = project(flotilla.tmp("proj-codex"))
    tid = str(uuid.uuid4())

    seed_codex_rollout(
        stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T09-00-00-{tid}.jsonl",
        [
            codex_meta("2026-12-23T09:00:00.000Z", tid, real_proj),
            codex_response_msg("2026-12-23T09:00:01.000Z", "user", "# AGENTS.md instructions for project"),
            codex_response_msg(
                "2026-12-23T09:00:02.000Z", "user", "<environment_context><cwd>x</cwd></environment_context>"
            ),
            codex_response_msg("2026-12-23T09:00:03.000Z", "user", "Fix the parser bug"),
            codex_response_msg("2026-12-23T09:00:04.000Z", "assistant", "Found the bug in token loop."),
        ],
    )
    # Seed codex_fake history so thread/resume returns the same completed turn (verifying zero duplication)
    codex_out = flotilla.out / "codex"
    codex_out.mkdir(parents=True, exist_ok=True)
    write_jsonl(
        codex_out / f"{tid}.history.jsonl",
        [
            turn_record(
                [
                    user_item([{"type": "text", "text": "Fix the parser bug", "text_elements": []}]),
                    agent_item("Found the bug in token loop."),
                ],
                "completed",
            )
        ],
    )

    flotilla.start_server(**stores.env_overrides())

    reply = import_and_wait(flotilla, proj, "codex", tid, "imp-codex")

    assert wait_for(lambda: codex_requests(flotilla, "thread/resume", tid), 10, 0.05)
    assert (flotilla.state / "codex" / f"{tid}.jsonl").is_file()
    assert CodexDriver.native_conversation(flotilla.state, reply["session_id"]) == tid

    chat_items = flotilla.get_json("/api/sessions/imp-codex/chat")["items"]
    messages = [(it["kind"], it["text"]) for it in chat_items if it["kind"] in ("user", "assistant")]
    assert messages == [("user", "Fix the parser bug"), ("assistant", "Found the bug in token loop.")]


def test_d18_backfill_opencode_history_is_idempotent(tmp_path):
    """D18: backfill_opencode_history populates state/opencode/<sid>.jsonl read-only from opencode.db (text,
    reasoning, tool calls & results) and returns False without overwriting when already populated."""
    state = tmp_path / "state"
    db = init_opencode_db(tmp_path / "xdg")
    sid = "ses_bf_1"
    t0 = 1798020000000
    insert_opencode_session(db, sid, "/tmp/proj", "Backfill test", time_created=t0, time_updated=t0 + 4000)
    seed_tool_turn(db, sid, t0, "", "Run tests", "Need to run pytest", "call-1", "pytest", "3 passed", "All 3 passed.")

    assert import_sessions.backfill_opencode_history(state, sid, db) is True
    dest = state / "opencode" / f"{sid}.jsonl"
    assert dest.is_file()
    raw = dest.read_text()
    for needle in ("Run tests", "Need to run pytest", "3 passed", "All 3 passed."):
        assert needle in raw

    sentinel = raw + '{"sentinel": true}\n'
    dest.write_text(sentinel)
    assert import_sessions.backfill_opencode_history(state, sid, db) is False
    assert dest.read_text() == sentinel


@needs_screen
def test_d18_import_opencode_session_backfills_resumes_and_renders_chat(flotilla, stores):
    """D18: POST /api/import/session for OpenCode backfills state/opencode/<sid>.jsonl, pre-writes
    state/opencode/<sid>.json, calls ACP session/resume, exposes native_conversation, and renders Chat history."""
    wire = flotilla.base / "opencode-wire.jsonl"
    install_opencode_fake(flotilla.bin, wire)

    proj, real_proj = project(flotilla.tmp("proj-oc"))
    ses_id = "ses_" + uuid.uuid4().hex[:16]

    db = init_opencode_db(stores.xdg_data_home)
    t0 = 1798020000000
    insert_opencode_session(db, ses_id, real_proj, "OpenCode task", time_created=t0, time_updated=t0 + 3000)
    seed_tool_turn(
        db,
        ses_id,
        t0,
        "oc_",
        "Check status",
        "Inspecting git",
        "tc-oc-1",
        "git status",
        "clean tree",
        "Working tree is clean.",
    )

    flotilla.start_server(**stores.env_overrides())

    reply = import_and_wait(flotilla, proj, "opencode", ses_id, "imp-oc")

    meta_path = flotilla.state / "opencode" / f"{ses_id}.json"
    assert meta_path.is_file()
    assert json.loads(meta_path.read_text())["acp_session_id"] == ses_id
    assert OpenCodeDriver.native_conversation(flotilla.state, reply["session_id"]) == ses_id

    resumes = [r for r in read_opencode_wire(wire) if r.get("method") == "session/resume"]
    assert resumes and resumes[0]["params"]["sessionId"] == ses_id

    chat_items = flotilla.get_json("/api/sessions/imp-oc/chat")["items"]
    messages = [(it["kind"], it["text"]) for it in chat_items if it["kind"] in ("user", "thinking", "assistant")]
    assert messages == [
        ("user", "Check status"),
        ("thinking", "Inspecting git"),
        ("assistant", "Working tree is clean."),
    ]
    tools = [it for it in chat_items if it["kind"] == "tool"]
    assert tools and any("clean tree" in (t.get("result") or "") for t in tools)


@needs_screen
def test_d18_import_opencode_session_falls_back_to_session_load(flotilla, stores):
    """D18: When OpenCode ACP does not advertise session/resume capability, import resumes via session/load with
    sessionId == <ses_id> and ignores replay chunks so chat does not duplicate."""
    wire = flotilla.base / "opencode-load-wire.jsonl"
    wire.with_suffix(".load-only").touch()
    wire.with_suffix(".replay").touch()
    install_opencode_fake(flotilla.bin, wire)

    proj, real_proj = project(flotilla.tmp("proj-oc-load"))
    ses_id = "ses_" + uuid.uuid4().hex[:16]

    db = init_opencode_db(stores.xdg_data_home)
    t0 = 1798020000000
    insert_opencode_session(db, ses_id, real_proj, "Load fallback", time_created=t0, time_updated=t0 + 2000)
    insert_opencode_message(db, "lm1", ses_id, {"role": "user"}, time_created=t0 + 1000)
    insert_opencode_part(db, "lp1", "lm1", ses_id, {"type": "text", "text": "first"}, time_created=t0 + 1001)
    insert_opencode_message(db, "lm2", ses_id, {"role": "assistant"}, time_created=t0 + 1500)
    insert_opencode_part(db, "lp2", "lm2", ses_id, {"type": "text", "text": "Ack first"}, time_created=t0 + 1501)

    flotilla.start_server(**stores.env_overrides())

    submit(flotilla, proj, "opencode", ses_id, name="imp-oc-load")
    flotilla.wait_session("imp-oc-load", {"running": True, "status": "idle"}, timeout=20)

    loads = [r for r in read_opencode_wire(wire) if r.get("method") == "session/load"]
    assert loads and loads[0]["params"]["sessionId"] == ses_id

    chat_items = flotilla.get_json("/api/sessions/imp-oc-load/chat")["items"]
    messages = [(it["kind"], it["text"]) for it in chat_items if it["kind"] in ("user", "assistant")]
    assert messages == [("user", "first"), ("assistant", "Ack first")]


@needs_screen
def test_d19_import_antigravity_session_backfills_resumes_and_no_duplicate_chat(flotilla, stores):
    """D19: POST /api/import/session for Antigravity calls backfill_history, pre-writes state/antigravity/<id>.json
    with model null, resumes via ACP session/resume, and renders existing history with zero duplication."""
    install_acp_fake(flotilla)

    proj, real_proj = project(flotilla.tmp("proj-agy"))
    acp_id = "acp-" + uuid.uuid4().hex[:12]

    agy_db = init_agy_summaries_db(stores.agy_home)
    create_agy_conv_db(stores.agy_home, acp_id)
    insert_agy_summary(
        agy_db,
        acp_id,
        title="Check build",
        workspace_uris=json.dumps([proj.resolve().as_uri()]),
        last_modified_time="2026-12-23T09:00:00.000Z",
        step_count=2,
    )
    agy_add(agy_transcript(stores.agy_home, acp_id), agy_user(0, "Check build"), agy_text(1, "Build is green."))

    flotilla.start_server(**stores.env_overrides())

    import_and_wait(flotilla, proj, "antigravity", acp_id, "imp-agy")

    meta_path = flotilla.state / "antigravity" / f"{acp_id}.json"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text())
    assert meta["acp_session_id"] == acp_id
    assert "model" in meta
    assert (flotilla.state / "antigravity" / f"{acp_id}.jsonl").is_file()

    resumes = acp_requests(flotilla, acp_id, "session/resume")
    assert resumes and resumes[0]["params"]["sessionId"] == acp_id

    chat_items = flotilla.get_json("/api/sessions/imp-agy/chat")["items"]
    messages = [(it["kind"], it["text"]) for it in chat_items if it["kind"] in ("user", "assistant")]
    assert messages == [("user", "Check build"), ("assistant", "Build is green.")]


# ---- D20: Validation, anti-spoofing, auto-name, workspace resolution, rollback


def test_d20_import_rejects_invalid_path_driver_and_spoofed_session_ids(flotilla, stores):
    """D20: POST /api/import/session rejects non-existent/file paths, unsupported drivers, unknown/other-path/
    subagent/traversal session IDs with exact 409 messages, and strict JSON violations with 422."""
    proj_a = flotilla.tmp("val-a")
    proj_b = flotilla.tmp("val-b")
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    real_a, real_b = str(proj_a.resolve()), str(proj_b.resolve())

    regular_file = flotilla.tmp("not-a-dir.txt")
    regular_file.write_text("file\n")
    missing_dir = flotilla.tmp("does-not-exist")

    sid_a = "a1000001-0000-0000-0000-000000000001"
    sid_b = "b1000002-0000-0000-0000-000000000002"
    slug_a = claude_agent_sdk.project_key_for_directory(real_a)
    seed_prompt(stores, real_a, sid_a, "2026-12-23T09:00:00.000Z", "a", slug=slug_a)
    seed_prompt(stores, real_b, sid_b, "2026-12-23T09:00:00.000Z", "b")
    write_jsonl(
        stores.claude_home / "projects" / slug_a / sid_a / "subagents" / "agent-sub.jsonl",
        [claude_user("2026-12-23T09:01:00.000Z", "sub", cwd=real_a)],
    )

    flotilla.start_server(**stores.env_overrides())

    def reject(detail, **changes):
        payload = dict(path=real_a, driver="claude", session_id=sid_a)
        body = submit(flotilla, **(payload | changes), expected=409, private=True)
        assert body == {"detail": detail}

    for bad_path in (str(missing_dir), str(regular_file)):
        reject(f"path is not an existing directory: {bad_path}", path=bad_path)
    reject("unsupported import driver: bogus", driver="bogus")
    for spoof_sid in ("missing-sid", sid_b, "agent-sub", "../other"):
        reject(f"conversation {spoof_sid} not found for claude in {real_a}", session_id=spoof_sid)

    submit(flotilla, real_a, "claude", sid_a, unexpected=1, expected=422, private=True)
    submit(flotilla, real_a, 123, sid_a, expected=422, private=True)


@needs_screen
def test_d20_import_rejects_duplicate_invalid_or_taken_name_workspace_role_summary(flotilla, stores):
    """D20: POST /api/import/session rejects duplicate imports, invalid/taken names (active & stopped), unknown
    workspaces, invalid roles, and >2000-char summaries with 409."""
    proj, real_proj = project(flotilla.tmp("val-rules"))
    sid1 = str(uuid.uuid4())
    sid2 = str(uuid.uuid4())
    seed_prompt(stores, real_proj, sid1, "2026-12-23T09:00:00.000Z", "one")
    seed_prompt(stores, real_proj, sid2, "2026-12-23T09:01:00.000Z", "two")

    flotilla.start_server(**stores.env_overrides())

    submit(flotilla, real_proj, "claude", sid1, name="alpha")
    flotilla.wait_session("alpha", {"running": True, "status": "idle"}, timeout=20)

    def rejected(name, sid=sid2, **fields):
        return submit(flotilla, real_proj, "claude", sid, name=name, expected=409, **fields)

    assert rejected("alpha-2", sid1) == {"detail": f"conversation {sid1} is already on the board as alpha"}
    assert rejected("Bad_Name!") == {"detail": NAME_RULE}
    assert rejected("alpha") == {"detail": "the name alpha is taken"}

    assert post(flotilla, "/api/sessions/alpha/stop", timeout=30)[0] == 200
    flotilla.wait_session("alpha", {"running": False}, timeout=20)
    assert rejected("alpha") == {"detail": "the name alpha is taken"}
    assert rejected("beta", workspace="no-such-ws") == {"detail": "unknown workspace no-such-ws"}
    rejected("beta", role="overlord")
    rejected("beta", summary="x" * 2001)


def test_d20_import_session_rejects_invalid_unicode_summary(tmp_path, native_stores):
    """D20: import_session rejects a summary containing invalid Unicode (lone surrogate) with Refused."""
    proj, real_proj = project(tmp_path / "uni-proj")
    sid = str(uuid.uuid4())
    seed_prompt(native_stores, real_proj, sid, "2026-12-23T09:00:00.000Z", "hi")
    server = make_server(native_stores, tmp_path / "srv")
    with pytest.raises(control.Refused):
        asyncio.run(
            import_sessions.import_session(
                server,
                path=real_proj,
                driver="claude",
                session_id=sid,
                name="bad-uni",
                summary="broken \ud800 surrogate",
            )
        )


@needs_screen
def test_d20_import_auto_suggests_name_and_resolves_workspace_by_id_or_name(flotilla, stores):
    """D20: Omitted/null/empty name auto-suggests valid unused names avoiding active & stopped sessions; workspace
    resolves by either workspace ID ('w1') or exact workspace name ('backend')."""
    proj, real_proj = project(flotilla.tmp("My_App"))
    sid1, sid2, sid3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    for idx, sid in enumerate((sid1, sid2, sid3), 1):
        seed_prompt(stores, real_proj, sid, f"2026-12-23T09:0{idx}:00.000Z", f"task {idx}")

    flotilla.start_server(**stores.env_overrides())
    assert post(flotilla, "/api/workspaces", {"name": "backend"}) == (200, {"id": "w1"})

    def auto_name(sid, **fields):
        return submit(flotilla, real_proj, "claude", sid, **fields)["name"]

    assert auto_name(sid1, workspace="backend") == "my-app"
    flotilla.wait_session("my-app", {"running": True, "status": "idle"}, timeout=20)
    assert post(flotilla, "/api/sessions/my-app/stop", timeout=30)[0] == 200
    flotilla.wait_session("my-app", {"running": False}, timeout=20)
    assert auto_name(sid2, name="", workspace="w1") == "my-app-2"
    flotilla.wait_session("my-app-2", {"running": True, "status": "idle"}, timeout=20)
    assert auto_name(sid3, name=None) == "my-app-3"

    workspaces = flotilla.get_json("/api/workspaces")
    w1 = next(w for w in workspaces if w["id"] == "w1")
    assert set(w1["sessions"]) == {"my-app", "my-app-2"}


@needs_screen
def test_d20_import_rollback_cleans_up_state_on_launch_failure(flotilla, stores):
    """D20: When runner launch fails during import, POST /api/import/session returns 500, rolls back the board session,
    and cleans up freshly created backfill and metadata files under state/."""
    wire = flotilla.base / "oc-fail-wire.jsonl"
    wire.with_suffix(".reject-resume").touch()
    install_opencode_fake(flotilla.bin, wire)

    proj, real_proj = project(flotilla.tmp("proj-fail"))
    ses_id = "ses_fail_" + uuid.uuid4().hex[:10]
    db = init_opencode_db(stores.xdg_data_home)
    insert_opencode_session(db, ses_id, real_proj, "Will fail", time_created=1798020000000, time_updated=1798020000000)
    insert_opencode_message(db, "fm1", ses_id, {"role": "user"}, time_created=1798020001000)
    insert_opencode_part(db, "fp1", "fm1", ses_id, {"type": "text", "text": "hello"}, time_created=1798020001001)

    flotilla.start_server(FLOTILLA_START_SECONDS=str(FAILING_START_SECONDS), **stores.env_overrides())

    body = submit(flotilla, real_proj, "opencode", ses_id, name="imp-fail", expected=500, private=True)
    assert isinstance(body, dict) and "detail" in body, body
    assert "imp-fail" not in flotilla.board()["sessions"]
    assert not (flotilla.state / "opencode" / f"{ses_id}.json").exists()
    assert not (flotilla.state / "opencode" / f"{ses_id}.jsonl").exists()


# ---- D21: CLI `flotilla import`


@needs_screen
def test_d21_cli_import_flows(flotilla, stores):
    """D21: CLI `flotilla import` handles explicit import, auto-selection of single unimported conversation, 0/2+
    refusals, --driver inference (unique/missing/ambiguous), FLOTILLA_NAME user-only guard, and duplicate refusal."""

    def run_import(path, *args, expected=2, **env):
        """Check the CLI exit code and return both output streams."""
        result = cli(flotilla, "import", str(path), *args, **env, **stores.env_overrides())
        assert result.returncode == expected, (result.stdout, result.stderr)
        return result

    def refused(path, *args, **env):
        """Capture a refusal regardless of the stream used."""
        result = run_import(path, *args, **env)
        return (result.stdout + result.stderr).strip()

    # Reject agent callers and blank paths before serve is even started.
    guard_out = refused(flotilla.tmp(), FLOTILLA_NAME="worker-1")
    assert "only the user imports sessions" in guard_out
    assert "refused: refused:" not in guard_out
    refused("   ")

    # Seed folders for CLI scenarios
    dir_empty = flotilla.tmp("cli-empty")
    dir_one = flotilla.tmp("cli-one")
    dir_multi = flotilla.tmp("cli-multi")
    dir_ambig = flotilla.tmp("cli-ambig")
    for d in (dir_empty, dir_one, dir_multi, dir_ambig):
        d.mkdir(parents=True)

    sid_one = str(uuid.uuid4())
    seed_prompt(stores, dir_one.resolve(), sid_one, "2026-12-23T09:00:00.000Z", "only conversation")

    sid_m1, sid_m2 = str(uuid.uuid4()), str(uuid.uuid4())
    seed_prompt(stores, dir_multi.resolve(), sid_m1, "2026-12-23T09:00:00.000Z", "First multi title")
    seed_prompt(stores, dir_multi.resolve(), sid_m2, "2026-12-23T10:00:00.000Z", "Second multi title")

    # Same session_id present in BOTH claude and codex for dir_ambig -> omitting --driver is ambiguous
    shared_sid = str(uuid.uuid4())
    seed_prompt(stores, dir_ambig.resolve(), shared_sid, "2026-12-23T09:00:00.000Z", "ambig claude")
    seed_codex_rollout(
        stores.codex_home,
        f"2026/12/23/rollout-2026-12-23T09-00-00-{shared_sid}.jsonl",
        [codex_meta("2026-12-23T09:00:00.000Z", shared_sid, str(dir_ambig.resolve()))],
    )

    flotilla.start_server(**stores.env_overrides())
    assert post(flotilla, "/api/workspaces", {"name": "backend"}) == (200, {"id": "w1"})

    assert str(dir_empty.resolve()) in refused(dir_empty)
    out_many = refused(dir_multi)
    assert "--session-id" in out_many
    assert sid_m1 in out_many and sid_m2 in out_many
    assert "First multi title" in out_many and "Second multi title" in out_many

    # Without a driver the session ID must identify exactly one conversation.
    refused(dir_multi, "--session-id", "no-such-sid")
    refused(dir_ambig, "--session-id", shared_sid)

    explicit = ("--driver", "claude", "--session-id", sid_m1, "--name")
    result = run_import(
        dir_multi, *explicit, "cli-exp", "--workspace", "backend", "--summary", "CLI summary", expected=0
    )
    assert result.stdout.strip()
    flotilla.wait_session("cli-exp", {"running": True, "status": "idle"}, timeout=20)
    w1 = next(w for w in flotilla.get_json("/api/workspaces") if w["id"] == "w1")
    assert "cli-exp" in w1["sessions"]
    assert (
        refused(dir_multi, *explicit, "cli-dup") == f"refused: conversation {sid_m1} is already on the board as cli-exp"
    )

    run_import(dir_multi, "--session-id", sid_m2, "--name", "cli-infer", expected=0)
    flotilla.wait_session("cli-infer", {"running": True, "status": "idle"}, timeout=20)
    run_import(dir_one, "--name", "cli-auto", expected=0)
    flotilla.wait_session("cli-auto", {"running": True, "status": "idle"}, timeout=20)


# ---- D22: Existing callers, native_conversation on Codex/OpenCode, conversation_holder, Config.from_env


@pytest.mark.parametrize(
    "driver,folder,sid,key,native_id",
    [
        (CodexDriver, "codex", "cx-sid", "thread_id", "thr-1"),
        (OpenCodeDriver, "opencode", "oc-sid", "acp_session_id", "ses_123"),
    ],
    ids=["codex", "opencode"],
)
@pytest.mark.parametrize("case", ["valid", "missing", "corrupt", "list", "absent-key", "empty-id"])
def test_d22_native_conversation(tmp_path, driver, folder, sid, key, native_id, case):
    """D22 / D17 / D18: Read the native ID only from a valid, nonempty metadata field."""
    state = tmp_path / "state"
    payload = {
        "valid": json.dumps({key: native_id}).encode(),
        "missing": None,
        "corrupt": b"not json",
        "list": json.dumps([native_id]).encode(),
        "absent-key": b"{}",
        "empty-id": json.dumps({key: ""}).encode(),
    }[case]
    if payload is not None:
        (state / folder).mkdir(parents=True, exist_ok=True)
        (state / folder / f"{sid}.json").write_bytes(payload)
    assert driver.native_conversation(state, sid) == (native_id if case == "valid" else None)


def test_d22_conversation_holder_recognizes_codex_and_opencode(tmp_path, native_stores):
    """D22: control.conversation_holder recognizes Codex and OpenCode native conversation IDs via
    CodexDriver.native_conversation and OpenCodeDriver.native_conversation."""
    server = make_server(native_stores, tmp_path / "srv")
    add_board_session(server, "cx-a", driver="codex", sid="sid-cx", ts_offset=1)
    add_board_session(server, "oc-a", driver="opencode", sid="sid-oc", ts_offset=2)

    (server.config.state / "codex").mkdir(parents=True, exist_ok=True)
    (server.config.state / "codex" / "sid-cx.json").write_text(json.dumps({"thread_id": "native-thr-99"}))
    (server.config.state / "opencode").mkdir(parents=True, exist_ok=True)
    (server.config.state / "opencode" / "sid-oc.json").write_text(json.dumps({"acp_session_id": "ses_native_99"}))

    assert control.conversation_holder(server, None, "native-thr-99") == "cx-a"
    assert control.conversation_holder(server, "cx-a", "native-thr-99") is None
    assert control.conversation_holder(server, None, "ses_native_99") == "oc-a"
    assert control.conversation_holder(server, "oc-a", "ses_native_99") is None


def test_d22_config_from_env_claude_home_precedence(tmp_path, monkeypatch):
    """D22: Config.from_env() prefers FLOTILLA_CLAUDE_HOME over CLAUDE_CONFIG_DIR, falling back to CLAUDE_CONFIG_DIR
    then ~/.claude when FLOTILLA_CLAUDE_HOME is unset."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    fl_claude = tmp_path / "fl-claude"
    cfg_dir = tmp_path / "cfg-claude"

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("FLOTILLA_HOME", str(tmp_path / "fl-home"))

    # Both set -> FLOTILLA_CLAUDE_HOME wins
    monkeypatch.setenv("FLOTILLA_CLAUDE_HOME", str(fl_claude))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    assert Config.from_env().claude_home == fl_claude

    # Only CLAUDE_CONFIG_DIR set -> CLAUDE_CONFIG_DIR wins
    monkeypatch.delenv("FLOTILLA_CLAUDE_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    assert Config.from_env().claude_home == cfg_dir

    # Neither set -> ~/.claude
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert Config.from_env().claude_home == fake_home / ".claude"


@needs_screen
def test_d22_server_new_without_imported_from_omits_field(flotilla, stores):
    """D22: Existing Server.new callers without imported_from omit imported_from from session_new and board."""
    flotilla.start_server(**stores.env_overrides())
    res = cli(flotilla, "new", "plain-sess", **stores.env_overrides())
    assert res.returncode == 0, (res.stdout, res.stderr)
    flotilla.wait_session("plain-sess", {"running": True, "status": "idle"}, timeout=20)

    new_ev = next(e for e in flotilla.session_news() if e.get("name") == "plain-sess")
    assert "imported_from" not in new_ev
    assert flotilla.board()["sessions"]["plain-sess"].get("imported_from") is None


# ---- D23: Property tests (Hypothesis)


@given(raw_dir_name=st.text(max_size=120), taken=st.frozensets(st.text(max_size=60), max_size=20))
def test_d23_property_suggest_session_name(raw_dir_name, taken):
    """D23: For arbitrary directory names and finite taken sets, suggest_session_name always matches NAME, is never in
    taken, and is deterministic."""
    path = f"/tmp/{raw_dir_name}" if raw_dir_name else "/"
    got1 = import_sessions.suggest_session_name(path, taken)
    got2 = import_sessions.suggest_session_name(path, taken)
    assert got1 == got2
    assert NAME.fullmatch(got1) is not None, repr(got1)
    assert got1 not in taken


@given(
    entries=st.lists(
        st.tuples(
            st.sampled_from(["proj-alpha", "proj-beta", "proj-gamma", "proj-delta", "proj-eps"]),
            st.sampled_from(["claude", "codex"]),
            st.integers(min_value=1767225600, max_value=1798761600),  # 2026-01-01 to 2027-01-01 UTC
        ),
        min_size=1,
        max_size=10,
    )
)
def test_d23_property_discover_projects_invariants(entries):
    """D23: For arbitrary project lists with varied timestamps and paths, discover_projects output is strictly sorted
    by (-ts_epoch, path), each drivers list is sorted & unique, and session_count >= len(drivers) >= 1."""
    with tempfile.TemporaryDirectory(prefix="imp_prop_") as td:
        root = Path(td).resolve()
        stores = NativeStores.under(root / "stores")
        cfg = make_config(stores, root / "srv")
        with pytest.MonkeyPatch.context() as monkeypatch:
            stores.apply_env(monkeypatch)

            for idx, (folder_name, driver, epoch_s) in enumerate(entries):
                proj = root / "work" / folder_name
                proj.mkdir(parents=True, exist_ok=True)
                real_proj = str(proj.resolve())
                ts = datetime.fromtimestamp(epoch_s, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                sid = f"prop-{idx:04d}-{uuid.uuid4().hex[:8]}"
                if driver == "claude":
                    seed_prompt(stores, real_proj, sid, ts, f"m{idx}")
                else:
                    seed_codex_rollout(
                        stores.codex_home, f"2026/12/23/rollout-{idx:04d}-{sid}.jsonl", [codex_meta(ts, sid, real_proj)]
                    )

            projects = import_sessions.discover_projects(config=cfg)

        assert len(projects) >= 1
        seen_paths: set[str] = set()
        sort_keys: list[tuple[float, str]] = []
        for p in projects:
            assert p["path"] not in seen_paths
            seen_paths.add(p["path"])
            assert p["drivers"] == sorted(set(p["drivers"]))
            assert p["session_count"] >= len(p["drivers"]) >= 1
            assert TS_RE.match(p["latest_ts"]), p["latest_ts"]
            ts_epoch = datetime.fromisoformat(p["latest_ts"].replace("Z", "+00:00")).timestamp()
            sort_keys.append((-ts_epoch, p["path"]))
        assert sort_keys == sorted(sort_keys)
