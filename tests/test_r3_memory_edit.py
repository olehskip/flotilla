"""specs/flotilla-round3.md Z4: editing memory (write, delete, new, index rewrite), the trash copy and undo, the
refusals of Z2's rules, and the logged events. The memory folder is <FLOTILLA_CLAUDE_HOME>/projects/x/memory."""

import time

from conftest import needs_screen
from ctl_fixtures import events_of, new_idle, post, start, strip_ts
from test_r3_z import fact, memory, memory_dir, write

pytestmark = needs_screen

INDEX = "# Memory\n\n- [parser-owner](parser.md) — Who owns the parser\n- [ci-rule](ci.md) — How CI runs\n"
PARSER = fact("parser-owner", "Who owns the parser", "project", "The parser is owned by w2.")
CI = fact("ci-rule", "How CI runs", "feedback", "Run CI before merging.")


def memory_session(ctl):
    start(ctl)
    n, _ = new_idle(ctl)
    d = memory_dir(ctl)
    d.mkdir(parents=True)
    now = time.time()
    write(d / "MEMORY.md", INDEX, now - 30)
    write(d / "parser.md", PARSER, now - 20)
    write(d / "ci.md", CI, now - 10)
    return n, d


def entry(flotilla, n, file):
    return next((f for f in memory(flotilla, n)["files"] if f["file"] == file), None)


def trash_copies(flotilla, file):
    return sorted((flotilla.state / "memory-trash").glob(f"*/x/{file}"))


def test_write_text_keeps_frontmatter(ctl):
    """Z4: POST memory/<file> {"text"} rewrites the body and keeps name, description and type."""
    n, d = memory_session(ctl)
    assert post(ctl, f"/api/sessions/{n}/memory/parser.md", {"text": "The parser is owned by w3 now."})[0] == 200
    e = entry(ctl, n, "parser.md")
    assert (e["name"], e["description"], e["type"]) == ("parser-owner", "Who owns the parser", "project")
    assert "owned by w3 now" in e["text"] and "owned by w2" not in e["text"]
    assert "owned by w3 now" in (d / "parser.md").read_text()


def test_write_frontmatter_fields_keep_text(ctl):
    """Z4: POST memory/<file> with name, description and type updates the frontmatter and keeps the body."""
    n, _ = memory_session(ctl)
    body = {"name": "parser-lead", "description": "Who leads the parser", "type": "user"}
    assert post(ctl, f"/api/sessions/{n}/memory/parser.md", body)[0] == 200
    e = entry(ctl, n, "parser.md")
    assert (e["name"], e["description"], e["type"]) == ("parser-lead", "Who leads the parser", "user")
    assert "The parser is owned by w2." in e["text"]


def test_delete_removes_file_and_its_index_line(ctl):
    """Z4: POST memory/<file>/delete removes the file and the MEMORY.md line linking (<file>); other lines stay."""
    n, d = memory_session(ctl)
    assert post(ctl, f"/api/sessions/{n}/memory/parser.md/delete", {})[0] == 200
    assert not (d / "parser.md").exists()
    index = (d / "MEMORY.md").read_text()
    assert "(parser.md)" not in index and "- [ci-rule](ci.md) — How CI runs" in index and "# Memory" in index
    assert [f["file"] for f in memory(ctl, n)["files"]] == ["ci.md"]


def test_new_file_with_index_line(ctl):
    """Z4: POST memory {"file", "name", "description", "type", "text"} creates the file with that frontmatter and adds
    the index line - [<name>](<file>) — <description>."""
    n, d = memory_session(ctl)
    body = {"file": "lexer.md", "name": "lexer-owner", "description": "Who owns the lexer", "type": "project",
            "text": "The lexer is owned by w4."}
    assert post(ctl, f"/api/sessions/{n}/memory", body)[0] == 200
    e = entry(ctl, n, "lexer.md")
    assert (e["name"], e["description"], e["type"]) == ("lexer-owner", "Who owns the lexer", "project")
    assert "The lexer is owned by w4." in e["text"]
    lines = (d / "MEMORY.md").read_text().splitlines()
    assert "- [lexer-owner](lexer.md) — Who owns the lexer" in lines
    assert "- [parser-owner](parser.md) — Who owns the parser" in lines


def test_index_rewrite(ctl):
    """Z4: POST memory-index {"text"} rewrites MEMORY.md."""
    n, d = memory_session(ctl)
    text = "# Memory\n\n- [ci-rule](ci.md) — How CI runs\n"
    assert post(ctl, f"/api/sessions/{n}/memory-index", {"text": text})[0] == 200
    assert (d / "MEMORY.md").read_text() == text
    assert memory(ctl, n)["index"] == text


def test_trash_copy_before_change_and_delete(ctl):
    """Z4: before a change and before a delete, the old file is copied to state/memory-trash/<ts>/x/<file>."""
    n, _ = memory_session(ctl)
    assert post(ctl, f"/api/sessions/{n}/memory/parser.md", {"text": "changed"})[0] == 200
    copies = trash_copies(ctl, "parser.md")
    assert [p.read_text() for p in copies] == [PARSER]
    assert post(ctl, f"/api/sessions/{n}/memory/ci.md/delete", {})[0] == 200
    assert [p.read_text() for p in trash_copies(ctl, "ci.md")] == [CI]


def test_undo_restores_last_change(ctl):
    """Z4: POST memory/undo restores the last change: after a write the old file, after a delete the file again."""
    n, d = memory_session(ctl)
    assert post(ctl, f"/api/sessions/{n}/memory/parser.md", {"text": "changed"})[0] == 200
    assert post(ctl, f"/api/sessions/{n}/memory/undo", {})[0] == 200
    assert (d / "parser.md").read_text() == PARSER
    assert post(ctl, f"/api/sessions/{n}/memory/ci.md/delete", {})[0] == 200
    assert post(ctl, f"/api/sessions/{n}/memory/undo", {})[0] == 200
    assert (d / "ci.md").read_text() == CI


def test_refusals_symlink_name_subfolder_non_md(ctl):
    """Z4: a symlinked file, a name outside [A-Za-z0-9_.-]+.md, a file in a subfolder and a non-.md file are refused
    (4xx), and nothing is written."""
    n, d = memory_session(ctl)
    outside = ctl.base / "outside.md"
    outside.write_text(PARSER)
    (d / "linked.md").symlink_to(outside)
    (d / "sub").mkdir()
    (d / "sub" / "inner.md").write_text(PARSER)
    (d / "notes.txt").write_text("plain")
    before = {p: p.read_bytes() for p in [outside, d / "sub" / "inner.md", d / "notes.txt", d / "MEMORY.md"]}
    got = {}
    for name in ("linked.md", "bad%20name.md", "sub/inner.md", "notes.txt", "..%2Foutside.md"):
        got[name] = post(ctl, f"/api/sessions/{n}/memory/{name}", {"text": "OVERWRITTEN"})[0]
    got["new bad name"] = post(ctl, f"/api/sessions/{n}/memory", {
        "file": "bad name.md", "name": "x", "description": "x", "type": "user", "text": "x"})[0]
    got["new non-md"] = post(ctl, f"/api/sessions/{n}/memory", {
        "file": "x.txt", "name": "x", "description": "x", "type": "user", "text": "x"})[0]
    assert {k: 400 <= v < 500 for k, v in got.items()} == {k: True for k in got}, got
    assert {p: p.read_bytes() for p in before} == before
    assert not (d / "bad name.md").exists() and not (d / "x.txt").exists()
    assert events_of(ctl, "memory_write") == []


def test_memory_events_logged(ctl):
    """Z4: memory_write, memory_delete and memory_undo are logged with the file and the project."""
    n, _ = memory_session(ctl)
    assert post(ctl, f"/api/sessions/{n}/memory/parser.md", {"text": "changed"})[0] == 200
    assert post(ctl, f"/api/sessions/{n}/memory/ci.md/delete", {})[0] == 200
    assert post(ctl, f"/api/sessions/{n}/memory/undo", {})[0] == 200
    got = [(e["type"], e.get("file"), e.get("project")) for e in map(strip_ts, events_of(ctl, "memory_write")
                                                                     + events_of(ctl, "memory_delete")
                                                                     + events_of(ctl, "memory_undo"))]
    assert got == [("memory_write", "parser.md", "x"), ("memory_delete", "ci.md", "x"), ("memory_undo", "ci.md", "x")]
