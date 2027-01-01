"""specs/flotilla-round3.md Z1 (compactions in the chat, the compactions route, the board count) and Z2 (the memory
route). The fake claude's transcripts live in <FLOTILLA_CLAUDE_HOME>/projects/x/, so its memory folder is
<FLOTILLA_CLAUDE_HOME>/projects/x/memory/."""

import json
import os
import time
from pathlib import Path

from board_fixtures import assistant, at, text, usage, user_prompt
from conftest import needs_screen, wait_for, warm_serve
from ctl_fixtures import new_idle, now_ts, start

pytestmark = [needs_screen, warm_serve]

SUMMARY = ("This session is being continued from a previous conversation that ran out of context. The conversation is "
           "summarized below:\nAnalysis: the parser was fixed.\nNext: the lexer.")


def boundary(ts, trigger="auto", pre_tokens=517000, duration_ms=84000):
    meta = {"trigger": trigger, "preTokens": pre_tokens, "durationMs": duration_ms}
    return {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted", "timestamp": ts,
            "level": "info", "compactMetadata": meta}


def summary_record(ts, body=SUMMARY):
    return {"type": "user", "timestamp": ts, "isCompactSummary": True, "message": {"role": "user", "content": body}}


def chat(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/chat")["items"]


def http_json(flotilla, path):
    status, _, body = flotilla.http(path)
    return status, (json.loads(body) if body[:1] in (b"{", b"[") else body[:200])


# ---- Z1 compactions

def compaction_session(ctl):
    start(ctl)
    n, fake = new_idle(ctl)
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [
        user_prompt(at(t0, 0), "fix the parser"),
        assistant(at(t0, 1), "a1", [text("fixed")], usage(1, 1, 0, 0)),
        boundary(at(t0, 2), "auto", 517000, 84000),
        summary_record(at(t0, 3)),
        user_prompt(at(t0, 4), "now the lexer"),
        boundary(at(t0, 5), "manual", 120000, 9000),
        summary_record(at(t0, 6), "This session is being continued from a previous conversation. Short summary."),
    ])
    return n, fake, t0


def test_compaction_is_one_chat_item_with_its_summary(ctl):
    """Z1: a compact_boundary record and the following isCompactSummary record give one chat item {"kind":
    "compaction", "ts", "trigger", "pre_tokens", "duration_ms", "summary"}; the summary is no separate notice."""
    n, _, t0 = compaction_session(ctl)
    wait_for(lambda: len([i for i in chat(ctl, n) if i.get("kind") == "compaction"]) == 2, 5)
    items = chat(ctl, n)
    assert [i["kind"] for i in items] == ["user", "assistant", "compaction", "turn", "user", "compaction"]
    comps = [i for i in items if i["kind"] == "compaction"]
    assert comps == [
        {"kind": "compaction", "ts": at(t0, 2), "trigger": "auto", "auto": True, "pre_tokens": 517000, "post_tokens": None, "duration_ms": 84000,
         "summary": SUMMARY},
        {"kind": "compaction", "ts": at(t0, 5), "trigger": "manual", "auto": False, "pre_tokens": 120000, "post_tokens": None, "duration_ms": 9000,
         "summary": "This session is being continued from a previous conversation. Short summary."}]
    assert [i for i in items if i.get("kind") == "notice"] == []


def test_compactions_route_oldest_first(ctl):
    """Z1: GET /api/sessions/<n>/compactions lists [{"ts", "trigger", "pre_tokens", "duration_ms"}] oldest first."""
    n, _, t0 = compaction_session(ctl)
    want = [{"ts": at(t0, 2), "trigger": "auto", "auto": True, "pre_tokens": 517000, "post_tokens": None, "duration_ms": 84000},
            {"ts": at(t0, 5), "trigger": "manual", "auto": False, "pre_tokens": 120000, "post_tokens": None, "duration_ms": 9000}]
    wait_for(lambda: http_json(ctl, f"/api/sessions/{n}/compactions") == (200, want), 5)
    assert http_json(ctl, f"/api/sessions/{n}/compactions") == (200, want)


def test_board_compactions_count(ctl):
    """Z1: board sessions have "compactions": the number of compactions (0 without any)."""
    start(ctl)
    plain, _ = new_idle(ctl)
    n, _ = new_idle(ctl)
    assert ctl.board()["sessions"][plain].get("compactions", "missing") == 0
    t0 = now_ts()
    ctl.fake_append(f"flotilla_{n}", [boundary(at(t0, 0)), summary_record(at(t0, 1)),
                                      boundary(at(t0, 2), "manual"), summary_record(at(t0, 3))])
    s = ctl.wait_session(n, {"compactions": 2})
    assert s.get("compactions") == 2, s


def test_compactions_unknown_session_404(ctl):
    """Z1 with the night ruling on /api/sessions/{name}/... routes: an unknown session gives 404."""
    start(ctl)
    assert http_json(ctl, "/api/sessions/nosuch/compactions") == (404, {"detail": "unknown session nosuch"})


# ---- Z2 memory

def memory_dir(flotilla) -> Path:
    return flotilla.claude_home / "projects" / "x" / "memory"


def fact(name, description, kind, body):
    return f"---\nname: {name}\ndescription: {description}\nmetadata:\n  type: {kind}\n---\n\n{body}\n"


def write(path: Path, content: str, mtime: float):
    path.write_text(content)
    os.utime(path, (mtime, mtime))


def memory(flotilla, n):
    return flotilla.get_json(f"/api/sessions/{n}/memory")


def test_memory_index_and_files_newest_first(ctl):
    """Z2: memory gives dir (under FLOTILLA_CLAUDE_HOME, the transcript's project folder), the MEMORY.md text as
    index, and the .md facts with file, name, description, type (metadata.type), text and mtime, newest first."""
    start(ctl)
    n, _ = new_idle(ctl)
    d = memory_dir(ctl)
    d.mkdir(parents=True)
    now = time.time()
    index = "# Memory\n\n- [parser](parser.md)\n- [ci](ci.md)\n"
    write(d / "MEMORY.md", index, now - 10)
    write(d / "parser.md", fact("parser-owner", "Who owns the parser", "project", "The parser is owned by w2."),
          now - 300)
    write(d / "ci.md", fact("ci-rule", "How CI runs", "feedback", "Run CI before merging."), now - 60)
    got = memory(ctl, n)
    assert (got["dir"], got["index"]) == (str(d), index)
    assert [(f["file"], f["name"], f["description"], f["type"]) for f in got["files"]] == [
        ("ci.md", "ci-rule", "How CI runs", "feedback"),
        ("parser.md", "parser-owner", "Who owns the parser", "project")]
    assert "Run CI before merging." in got["files"][0]["text"]
    assert all({"file", "name", "description", "type", "text", "mtime"} <= set(f) for f in got["files"])
    assert not str(d).startswith(str(Path.home() / ".claude")), d


def test_memory_read_from_disk_on_each_request(ctl):
    """Z2: files are read on each request: a fact touched later moves first and shows its new text."""
    start(ctl)
    n, _ = new_idle(ctl)
    d = memory_dir(ctl)
    d.mkdir(parents=True)
    now = time.time()
    write(d / "a.md", fact("a", "first", "project", "old text"), now - 200)
    write(d / "b.md", fact("b", "second", "project", "b text"), now - 100)
    assert [f["file"] for f in memory(ctl, n)["files"]] == ["b.md", "a.md"]
    write(d / "a.md", fact("a", "first", "project", "new text"), now)
    got = memory(ctl, n)["files"]
    assert ([f["file"] for f in got], "new text" in got[0]["text"]) == (["a.md", "b.md"], True)


def test_memory_missing_folder(ctl):
    """Z2: without a memory folder the reply is {"dir", "index": null, "files": []}."""
    start(ctl)
    n, _ = new_idle(ctl)
    assert memory(ctl, n) == {"dir": str(memory_dir(ctl)), "index": None, "files": []}


def test_memory_reads_only_md_files_in_the_folder_without_symlinks(ctl):
    """Z2: only .md files directly in the folder are read: a .txt file, a subfolder's .md and a symlinked .md (to a
    file outside) are not listed; without MEMORY.md the index is null."""
    start(ctl)
    n, _ = new_idle(ctl)
    d = memory_dir(ctl)
    (d / "sub").mkdir(parents=True)
    now = time.time()
    write(d / "kept.md", fact("kept", "a fact", "user", "kept text"), now - 50)
    write(d / "notes.txt", "not markdown", now - 40)
    write(d / "sub" / "inner.md", fact("inner", "nested", "user", "nested text"), now - 30)
    outside = ctl.base / "outside.md"
    write(outside, fact("outside", "secret", "user", "SECRET outside text"), now - 20)
    (d / "linked.md").symlink_to(outside)
    got = memory(ctl, n)
    assert (got["index"], [f["file"] for f in got["files"]]) == (None, ["kept.md"])
    assert "SECRET" not in json.dumps(got)


def test_memory_file_over_256kb_not_read_in_full(ctl):
    """Z2: a file is read at most 256 KB: a 300 KB fact is either left out or its text is cut to 256 KB."""
    start(ctl)
    n, _ = new_idle(ctl)
    d = memory_dir(ctl)
    d.mkdir(parents=True)
    now = time.time()
    write(d / "big.md", fact("big", "large", "project", "x" * 300 * 1024 + "TAIL_MARK"), now - 10)
    write(d / "small.md", fact("small", "small", "project", "small text"), now - 20)
    got = memory(ctl, n)["files"]
    big = [f for f in got if f["file"] == "big.md"]
    assert "small.md" in [f["file"] for f in got]
    assert big == [] or (len(big[0]["text"].encode()) <= 256 * 1024 and "TAIL_MARK" not in big[0]["text"]), \
        [(f["file"], len(f["text"])) for f in big]


def test_memory_route_is_read_only(ctl):
    """Z2: reading the memory changes no file: contents and mtimes stay the same, and nothing is added."""
    start(ctl)
    n, _ = new_idle(ctl)
    d = memory_dir(ctl)
    d.mkdir(parents=True)
    now = time.time()
    write(d / "MEMORY.md", "# Memory\n", now - 30)
    write(d / "a.md", fact("a", "first", "project", "a text"), now - 20)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime) for p in d.iterdir()}
    memory(ctl, n)
    memory(ctl, n)
    assert {p.name: (p.read_bytes(), p.stat().st_mtime) for p in d.iterdir()} == before


def test_memory_unknown_session_404(ctl):
    """Z2 with the night ruling on /api/sessions/{name}/... routes: an unknown session gives 404."""
    start(ctl)
    assert http_json(ctl, "/api/sessions/nosuch/memory") == (404, {"detail": "unknown session nosuch"})
