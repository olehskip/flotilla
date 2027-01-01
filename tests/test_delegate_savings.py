"""Exercise concise delegate results and plain report references."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from conftest import REPO
from hypothesis import example, given, strategies as st
from jsonschema import Draft202012Validator
from test_overdue_actions import _make_app
from test_starred import add_session

from flotilla import sdk
from flotilla.coordination import tool_ops, tools
from flotilla.coordination.delegates import delegate_transcript_path


def running(tmp_path, monkeypatch):
    """Start an isolated caller with one owned delegate."""
    server, _, _ = _make_app(tmp_path, monkeypatch)
    owner, sid = add_session(server, tmp_path, "caller", driver="codex")
    server.log.append({
        "type": "delegate_start", "session": owner, "id": "d1", "agent": "codex",
        "model": "gpt-6.2-sol", "access": "edit", "cwd": str(tmp_path / "caller"),
        "prompt_head": "Review the patch",
    })
    return server, sid, delegate_transcript_path(server.config.state, owner, "d1")


def finish(server, head="first", status="done"):
    """Save one turn with accounting and file metadata."""
    server.log.append({
        "type": "delegate_end", "id": "d1", "status": status, "answer_head": head,
        "duration": 1.2, "tokens": {"input": 10, "output": 5}, "cost_usd": 0.001,
        "context": {"used": 50, "window": 1000, "pct": 5}, "files_changed": ["a.py"],
        "error": "runner disconnected" if status == "failed" else None,
    })


def request(server, run_id="d1", **options):
    """Call the shared MCP dispatcher before transport error conversion."""
    query = {"tool": "delegate_result", "args": {"id": run_id, **options}}
    return asyncio.run(tool_ops.answer_tool(server, "caller", query))


def result(server, **options):
    """Decode a successful delegate result."""
    code, text = request(server, **options)
    assert code == 0, text
    return json.loads(text)


def test_full_and_tail_results(tmp_path, monkeypatch):
    """D1/D3: Prefer the transcript and change only the answer for a tail."""
    server, _, path = running(tmp_path, monkeypatch)
    finish(server)
    answer = "first\nsecond\nlast"
    path.parent.mkdir(parents=True, exist_ok=True)
    message = {"role": "assistant", "content": [{"type": "text", "text": answer}]}
    path.write_text(json.dumps({"type": "assistant", "message": message}) + "\n")
    full = result(server)
    assert (full["answer"], full["files_changed"]) == (answer, ["a.py"])
    assert result(server, summary=False) == result(server, tail=None) == full
    for count, expected in [(1, "last"), (2, "second\nlast"), (10000, answer)]:
        assert result(server, tail=count) == {**full, "answer": expected}


@pytest.mark.parametrize("status", ["running", "done", "stopped", "timeout", "failed"])
def test_summary_preserves_metadata(tmp_path, monkeypatch, status):
    """D2: Omit only answer and file fields without opening the transcript."""
    server, _, path = running(tmp_path, monkeypatch)
    if status != "running":
        finish(server, status=status)
    full = result(server)
    assert full["status"] == status
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    original = Path.open

    def guard(file, *args, **kwargs):
        """Forbid reads of the answer file during summary retrieval."""
        assert file != path
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    omitted = {"answer", "files_changed", "changed_files"}
    assert result(server, summary=True) == {k: v for k, v in full.items() if k not in omitted}


@example(answer="a\n\nβ", count=2)
@example(answer="first\nlast\n", count=1)
@example(answer="", count=2)
@given(answer=st.text(max_size=100), count=st.integers(min_value=1))
def test_tail_of_saved_head(answer, count):
    """D4: Return the last logical lines even without a transcript."""
    with TemporaryDirectory() as root, pytest.MonkeyPatch.context() as patch:
        server, _, _ = running(Path(root), patch)
        try:
            finish(server, answer)
            assert result(server, tail=count)["answer"] == "\n".join(answer.splitlines()[-count:])
        finally:
            server.log.db.close()


def test_unknown_and_foreign_delegate(tmp_path, monkeypatch):
    """D5: Give the same refusal for absent and foreign delegates in both modes."""
    server, _, _ = running(tmp_path, monkeypatch)
    other, _ = add_session(server, tmp_path, "other", driver="codex")
    for options in ({"summary": True}, {"tail": 2}):
        assert request(server, "d2", **options) == (2, "unknown delegate d2")
    server.log.append({
        "type": "delegate_start", "session": other, "id": "d2", "agent": "codex",
        "access": "read", "cwd": str(tmp_path / "other"), "prompt_head": "Review",
    })
    for options in ({"summary": True}, {"tail": 2}):
        assert request(server, "d2", **options) == (2, "unknown delegate d2")


def test_invalid_result_options(tmp_path, monkeypatch):
    """D6: Reject coercion, nonpositive tails and incompatible modes."""
    server, _, _ = running(tmp_path, monkeypatch)
    for tail in (0, -1, True, False, "2", 1.5):
        assert request(server, tail=tail) == (2, "tail must be a positive integer")
    for summary in (0, 1, None, "false"):
        assert request(server, summary=summary) == (2, "summary must be a boolean")
    assert request(server, summary=True, tail=2) == (2, "summary and tail are mutually exclusive")


@pytest.mark.parametrize("name", ["reports/findings.md", "../missing.md"])
def test_report_reference_is_plain_text(tmp_path, monkeypatch, name):
    """D7: Deliver the exact success reply even for a missing outside report."""
    server, sid, _ = running(tmp_path, monkeypatch)
    text = f"report_file: {name}\nFound two issues."
    sdk.take_delegate_end(server, sid, {
        "type": "delegate_end", "id": "d1", "status": "done", "answer": text,
        "answer_head": text, "duration": 1.2, "tokens": {}, "files_changed": [], "error": None,
    })
    assert [a["text"] for a in server.pending_alerts if a["kind"] == "delegate"] == [text]
    assert not (tmp_path / "caller" / name).resolve().exists()


def test_delegate_result_schema():
    """D8: Offer optional boolean summary and positive integer tail on the shared tool."""
    schema = tools.tool("delegate_result").schema
    assert {"summary", "tail"} <= schema["properties"].keys()
    validator = Draft202012Validator(schema)
    for options in ({}, {"summary": True}, {"tail": 1}, {"tail": 10000}):
        assert validator.is_valid({"id": "d1", **options})
    for options in ({"summary": 1}, {"tail": 0}, {"tail": True}, {"tail": 1.5}):
        assert not validator.is_valid({"id": "d1", **options})


@pytest.mark.parametrize("filename", ["prompts/contract-mcp.md", "docs/api.md"])
def test_delegate_examples(filename):
    """D8: Show the two retrieval modes and report reply in each caller reference."""
    text = (REPO / filename).read_text()
    assert "delegate_result(id, summary=true)" in text
    assert "delegate_result(id, tail=2)" in text
    assert "report_file: reports/findings.md" in text
