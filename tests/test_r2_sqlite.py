"""specs/flotilla-round2.md S: the log in state/flotilla.db (S1), the import of events.jsonl (S2), flotilla export (S3),
a restart over the db (S4)."""

import json
import signal
import sqlite3
import subprocess
import sys

from conftest import REPO, needs_screen, wait_for
from night_helpers import minutes_ago, new_session, seed_events, shift

pytestmark = needs_screen

BOTH = "refused: both state/events.jsonl and state/flotilla.db have events; move one away"


def ro(flotilla):
    """A read-only connection to the test's db."""
    return sqlite3.connect(f"file:{flotilla.db_path}?mode=ro", uri=True)


def rows(flotilla):
    con = ro(flotilla)
    try:
        return con.execute("SELECT seq, ts, type, event FROM events ORDER BY seq").fetchall()
    finally:
        con.close()


def has_harness_file(flotilla):
    return flotilla.db_path.exists() and any(r[2] == "harness_file" for r in rows(flotilla))


def session_new(ts, name):
    return {"ts": ts, "type": "session_new", "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def compact(obj):
    return {json.dumps(obj, separators=(",", ":"), ensure_ascii=a) for a in (True, False)}


# ---- S1

def test_db_table_columns(flotilla):
    """S1: state/flotilla.db has table events(seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
    type TEXT NOT NULL, event TEXT NOT NULL)."""
    flotilla.start_server()
    assert wait_for(lambda: has_harness_file(flotilla), 5)
    con = ro(flotilla)
    try:
        cols = [(c[1], c[2].upper(), c[3], c[5]) for c in con.execute("PRAGMA table_info(events)")]
        sql = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'events'").fetchone()[0]
    finally:
        con.close()
    assert cols == [("seq", "INTEGER", 0, 1), ("ts", "TEXT", 1, 0), ("type", "TEXT", 1, 0), ("event", "TEXT", 1, 0)]
    assert "AUTOINCREMENT" in sql.upper(), sql


def test_db_indexes_and_wal(flotilla):
    """S1: the db has an index on ts and one on type, and journal_mode is WAL."""
    flotilla.start_server()
    assert wait_for(lambda: has_harness_file(flotilla), 5)
    con = ro(flotilla)
    try:
        indexed = set()
        for idx in con.execute("PRAGMA index_list(events)").fetchall():
            cols = [c[2] for c in con.execute(f"PRAGMA index_info('{idx[1]}')")]
            if len(cols) == 1:
                indexed.add(cols[0])
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        con.close()
    assert ({"ts", "type"} <= indexed, mode.lower()) == (True, "wal"), (indexed, mode)


def test_db_rows_hold_full_events_in_seq_order(flotilla):
    """S1: each row's event is the full event as JSON, its ts and type columns are the event's, seq increases, and
    flotilla export gives the same events in seq order."""
    flotilla.start_server()
    new_session(flotilla)
    got = rows(flotilla)
    events = [json.loads(r[3]) for r in got]
    assert len(got) >= 2
    assert [(r[1], r[2]) for r in got] == [(e["ts"], e["type"]) for e in events]
    assert [r[0] for r in got] == sorted({r[0] for r in got})
    assert flotilla.events()[:len(events)] == events


def test_serve_writes_no_events_jsonl(flotilla):
    """S1/S4: flotilla serve logs to the db only: no state/events.jsonl, and no .imported file without one to import."""
    flotilla.start_server()
    new_session(flotilla)
    assert (flotilla.db_path.exists(), flotilla.events_path.exists(),
            (flotilla.state / "events.jsonl.imported").exists()) == (True, False, False)


# ---- S2

def test_import_of_events_jsonl_in_file_order(flotilla):
    """S2: an events.jsonl with an empty db is imported line by line in file order, a malformed line skipped, then
    renamed events.jsonl.imported (content unchanged); the board folds the imported events."""
    a, b = flotilla.name(), flotilla.name()
    t = minutes_ago(10)
    seeded = [session_new(t, a), session_new(shift(t, 2), b),
              {"ts": shift(t, 1), "type": "session_rename", "old": a, "new": f"{a}x"}]
    seed_events(flotilla, seeded)
    text = flotilla.events_path.read_text()
    lines = text.splitlines(keepends=True)
    text = lines[0] + "{not json\n" + "".join(lines[1:])
    flotilla.events_path.write_text(text)
    flotilla.start_server()
    imported = flotilla.state / "events.jsonl.imported"
    assert (flotilla.events_path.exists(), imported.exists()) == (False, True)
    assert imported.read_text() == text
    assert flotilla.events()[:3] == seeded
    assert [json.loads(r[3]) for r in rows(flotilla)][:3] == seeded
    assert set(flotilla.board()["sessions"]) >= {f"{a}x", b}


def test_refuses_to_start_when_both_have_events(flotilla):
    """S2: with events in the db and in events.jsonl, flotilla serve exits 2 with the refusal; both are left as
    they were."""
    flotilla.start_server()
    assert wait_for(lambda: has_harness_file(flotilla), 5)
    assert flotilla.stop_server() == 0
    before = flotilla.export()
    seed_events(flotilla, [session_new(minutes_ago(1), flotilla.name())])
    jsonl = flotilla.events_path.read_text()
    p = flotilla.popen([sys.executable, "-m", "flotilla", "serve"], env=flotilla.env(), cwd=str(REPO),
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                       start_new_session=True)
    try:
        out, err = p.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=10)
    assert (p.returncode, BOTH in err.splitlines()) == (2, True), (p.returncode, out[-500:], err[-500:])
    assert flotilla.events_path.read_text() == jsonl
    assert flotilla.export() == before


# ---- S3

def test_export_while_serving_is_compact_jsonl_in_seq_order(flotilla):
    """S3: flotilla export, while flotilla serve runs, exits 0 and prints each event of the db, in seq order, as one
    compact JSON object per line."""
    flotilla.start_server()
    new_session(flotilla)
    r = flotilla.cli("export")
    assert r.returncode == 0, r.stderr
    printed = r.stdout.splitlines()
    events = [json.loads(line) for line in printed]
    in_db = [json.loads(row[3]) for row in rows(flotilla)]
    assert events == in_db[:len(events)] and len(events) >= 2
    assert [line for line, e in zip(printed, events) if line not in compact(e)] == []
    assert r.stdout.endswith("\n")


def test_export_without_db_prints_nothing(flotilla):
    """S3: without a db, flotilla export prints nothing, exits 0, and creates no db."""
    r = flotilla.cli("export")
    assert (r.returncode, r.stdout) == (0, ""), r.stderr
    assert not flotilla.db_path.exists()


def test_export_refused_inside_a_session(flotilla):
    """S3: flotilla export with FLOTILLA_NAME set is refused like the other user commands: exit 2, refused: on stderr,
    nothing on stdout."""
    flotilla.start_server()
    r = flotilla.cli("export", env=flotilla.env(FLOTILLA_NAME="w1"))
    assert (r.returncode, r.stdout, r.stderr.startswith("refused: only the user")) == (2, "", True), r.stderr


def test_export_leaves_db_unchanged(flotilla):
    """S3: flotilla export reads the db read-only: with the server stopped, the db file is byte for byte the same."""
    flotilla.start_server()
    new_session(flotilla)
    assert flotilla.stop_server() == 0
    before = flotilla.db_path.read_bytes()
    first = flotilla.cli("export")
    assert first.returncode == 0, first.stderr
    assert [json.loads(line) for line in first.stdout.splitlines()] == [json.loads(row[3]) for row in rows(flotilla)]
    assert first.stdout
    assert flotilla.db_path.read_bytes() == before
    second = flotilla.cli("export")
    assert (second.returncode, second.stdout) == (0, first.stdout), second.stderr
    assert flotilla.db_path.read_bytes() == before


# ---- S4

def test_restart_keeps_db_and_board(flotilla):
    """S4: a server restarted over the db keeps every earlier event (export starts with them), shows the session, and
    writes no events.jsonl."""
    flotilla.start_server()
    n, _ = new_session(flotilla)
    assert flotilla.stop_server() == 0
    before = flotilla.events()
    flotilla.start_server(password=False)
    s = flotilla.wait_session(n, {"running": True})
    assert s and s["running"] is True and s["kind"] == "sdk", s
    assert flotilla.events()[:len(before)] == before
    assert not flotilla.events_path.exists()
