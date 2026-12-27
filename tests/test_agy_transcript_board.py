"""Board-level tests for specs/agy-loop-fix.md: a real runner on the fake through serve (D1, D22), and Safe compact and
restore of an Antigravity session (D28, D29)."""

from acp_fake import acp_calls, acp_exits, acp_inbox, acp_load_calls, acp_sid_of
from agy_transcript_fixtures import add, text, transcript
from conftest import needs_screen, wait_for
from ctl_fixtures import post, start
from test_safe_clear_agy import agy, agy_cleared, agy_restored, agy_jsonl, make_agy_session  # noqa: F401


def _assistant(f, n) -> list[str]:
    items = f.get_json(f"/api/sessions/{n}/chat")["items"]
    return [it.get("text") for it in items if it.get("kind") == "assistant"]


def test_d1_board_runner_shows_a_transcript_line_in_chat_with_no_load(agy):
    """D1: a real runner on the fake shows a transcript line in /api/sessions/<name>/chat, with no session/load, and the
    session still takes a send."""
    f, agy_home = agy
    n, s1, fid, a1 = make_agy_session(f)
    add(transcript(agy_home, a1), text(1, "board T reply"))
    assert wait_for(lambda: "board T reply" in _assistant(f, n), 15, 0.1), _assistant(f, n)
    assert acp_load_calls(f) == []
    assert post(f, f"/api/sessions/{n}/send", {"text": "follow up"})[0] == 200
    assert wait_for(lambda: acp_inbox(f, s1) == ["follow up"], 10, 0.1)


def test_d22_serve_restart_with_a_live_runner_shows_each_line_once(agy):
    """D22: a line appended while serve is down and one after it is back each show once in the chat; no load."""
    f, agy_home = agy
    n, s1, fid, a1 = make_agy_session(f)
    add(transcript(agy_home, a1), text(1, "before restart"))
    assert wait_for(lambda: "before restart" in _assistant(f, n), 15, 0.1), _assistant(f, n)
    f.stop_server()
    add(transcript(agy_home, a1), text(2, "while down"))
    start(f, FLOTILLA_AGY_HOME=str(agy_home))
    f.wait_session(n, {"running": True}, timeout=30)
    add(transcript(agy_home, a1), text(3, "after back"))
    assert wait_for(lambda: "after back" in _assistant(f, n) and "while down" in _assistant(f, n), 20, 0.1), _assistant(f, n)
    assert sorted(_assistant(f, n)) == sorted(["before restart", "while down", "after back"]), _assistant(f, n)
    assert acp_load_calls(f) == []


def _pid_of_new(f, acp_sid: str) -> int:
    pids = [r["pid"] for r in acp_calls(f) if r["method"] == "session/new" and r["sessionId"] == acp_sid]
    assert pids, acp_calls(f)
    return pids[0]


@needs_screen
def test_d28_safe_compact_makes_no_load_and_the_old_pid_is_gone_before_the_copy(agy):
    """D28: Safe compact sends no session/load; the old agy pid is gone (logged exit) before the snapshot jsonl is
    copied (its mtime is not earlier), the snapshot has the transcript line, and the new conversation starts with
    session/new."""
    f, agy_home = agy
    n, s1, fid, a1 = make_agy_session(f)
    add(transcript(agy_home, a1), text(1, "compact T line"))
    assert wait_for(lambda: "compact T line" in _assistant(f, n), 15, 0.1), _assistant(f, n)
    f.wait_session(n, {"status": "idle"}, timeout=10)
    s2 = agy_cleared(f, n, "v1", body={"prompt": "fresh start"})
    assert acp_load_calls(f) == []
    old_pid = _pid_of_new(f, a1)
    exits = {r["pid"]: r["time"] for r in acp_exits(f)}
    assert old_pid in exits, (old_pid, exits)
    v1_dir = next((f.state / "snapshots" / fid).glob("v1-*"))
    snap = v1_dir / f"{s1}.jsonl"
    assert b"compact T line" in snap.read_bytes()
    assert snap.stat().st_mtime >= exits[old_pid], (snap.stat().st_mtime, exits[old_pid])
    a2 = acp_sid_of(f, s2)
    methods = [r["method"] for r in acp_calls(f) if r["sessionId"] == a2]
    assert "session/new" in methods and "session/resume" not in methods, methods


@needs_screen
def test_d29_restore_makes_no_load_old_pid_gone_before_resume_and_history_not_repeated(agy):
    """D29: restore sends no session/load; the resume comes from a pid that no other live pid shares, the restored
    jsonl is written after the old pid's exit, and the transcript history is not added to the restored chat again."""
    f, agy_home = agy
    n, s1, fid, a1 = make_agy_session(f)
    add(transcript(agy_home, a1), text(1, "restore T line"))
    assert wait_for(lambda: "restore T line" in _assistant(f, n), 15, 0.1), _assistant(f, n)
    f.wait_session(n, {"status": "idle"}, timeout=10)
    s2 = agy_cleared(f, n, "v1")
    a2 = acp_sid_of(f, s2)
    old_pid = _pid_of_new(f, a2)
    s3 = agy_restored(f, n, "v1", saved="v2")
    assert acp_load_calls(f) == []
    resumes = [r for r in acp_calls(f) if r["method"] == "session/resume"]
    assert resumes and all(r["other_live_pid"] is None for r in resumes), resumes
    exits = {r["pid"]: r["time"] for r in acp_exits(f)}
    assert old_pid in exits, (old_pid, exits)
    restored = agy_jsonl(f.state, s3)
    assert restored.stat().st_mtime >= exits[old_pid]
    assert restored.read_text().count("restore T line") == 1, restored.read_text()
    assert wait_for(lambda: _assistant(f, n).count("restore T line") == 1, 10, 0.1), _assistant(f, n)
