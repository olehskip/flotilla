"""Tests for specs/handoff-reason.md, unit level: the reason generate_handoff gives for each way a handoff fails
(D1-D11), the normalizing of the reason text, the fold of compact_reason (D17) and the callers of generate_handoff (D25).

generate_handoff runs against a stub driver class (monkeypatched into flotilla.lifecycle.snapshots.driver_for) whose calls are
scripted; its send emits the scripted events through the take callback it was built with.
"""

import ast
import asyncio
import logging
from types import SimpleNamespace

import pytest
from conftest import REPO

from flotilla.lifecycle import snapshots
from flotilla.drivers.base import DriverError
from flotilla.log import fold

TS = "2026-11-23T10:00:00.000Z"
TOOL_RESULT_LIMIT = 200
ELLIPSIS = "…"


# ---- scripted events, as a driver emits them (drivers/base.py)

def busy():
    return {"type": "status", "busy": True, "phase": "model"}


def idle():
    return {"type": "status", "busy": False, "phase": "idle"}


def said(text):
    return {"type": "message", "message": {"kind": "assistant", "text": text, "agent": None, "ts": TS}}


def tool_use(tool=None):
    item = {"kind": "tool_use", "id": "t1", "input": {}, "agent": None, "ts": TS}
    if tool is not None:
        item["tool"] = tool
    return {"type": "message", "message": item}


def error(text, ended=False):
    event = {"type": "error", "text": text}
    if ended:
        event["ended"] = True
    return event


def make_driver(record, *, start_events=(), send_events=(), start_error=None, send_error=None,
                stop_error=None, restore_error=None, hang_start=False):
    """A driver class whose calls are scripted; `record` collects the names of the calls made, in order."""

    class Stub:
        name = "stub"
        CAPABILITIES = {}
        discarded = []

        def __init__(self, emit):
            self.emit = emit

        @classmethod
        def restore_snapshot(cls, src, session_id, project_dir, new_id, agy_home=None, *, handoff=False):
            assert handoff is True
            assert new_id != session_id
            cls.fork_id = new_id
            record.append("restore")
            if restore_error is not None:
                raise restore_error

        @classmethod
        def discard_fork(cls, project_dir, session_id, agy_home=None):
            """Record which disposable conversation was removed."""
            cls.discarded.append((project_dir, session_id))

        async def start(self, config):
            record.append("start")
            for event in start_events:
                self.emit(event)
            if hang_start:
                await asyncio.sleep(60)
            if start_error is not None:
                raise start_error

        async def send(self, text, images):
            record.append("send")
            for event in send_events:
                self.emit(event)
            if send_error is not None:
                raise send_error

        async def stop(self):
            record.append("stop")
            if stop_error is not None:
                raise stop_error

    return Stub


class Handoff:
    """generate_handoff for a session named worker, with the stub driver the test scripts."""

    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch = monkeypatch
        self.record: list[str] = []
        workdir = tmp_path / "work"
        workdir.mkdir()
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.source = tmp_path / "v1"
        self.source.mkdir()
        self.server = SimpleNamespace(config=SimpleNamespace(state=tmp_path / "state", agy_home=tmp_path / "agy"))
        self.current = SimpleNamespace(
            session={"driver": "stub", "dir": str(workdir)}, session_id="old-id", project_dir=self.project,
            model=None, effort=None, name="worker",
        )

    def run(self, **script):
        cls = make_driver(self.record, **script)
        self.monkeypatch.setattr(snapshots, "driver_for", lambda session: cls)
        result = asyncio.run(snapshots.generate_handoff(self.server, self.current, self.source))
        if "start" in self.record:
            assert cls.discarded == [(self.project, cls.fork_id)]
        return result


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    """A 1 s handoff wait, so the timeout cases end at once; the other cases never wait."""
    monkeypatch.setattr(snapshots, "HANDOFF_SECONDS", 1)


@pytest.fixture
def handoff(monkeypatch, tmp_path):
    return Handoff(monkeypatch, tmp_path)


def warnings_of(caplog):
    return [r for r in caplog.records if r.name == "flotilla.lifecycle.snapshots" and r.levelno == logging.WARNING]


# ---- D1 to D10: the reason of each failure

def test_d1_a_good_answer_is_returned_and_logs_nothing(handoff, caplog):
    """D1: busy, an assistant message and idle give (answer, None) and no warning is logged."""
    caplog.set_level(logging.WARNING, logger="flotilla.lifecycle.snapshots")

    result = handoff.run(send_events=(busy(), said("Next: run tests."), idle()))

    assert result == ("Next: run tests.", None)
    assert warnings_of(caplog) == []


def test_d2_no_answer_in_time_gives_the_timeout_reason(handoff):
    """D2: a handoff that never answers gives (None, 'no handoff within 1s') with HANDOFF_SECONDS 1."""
    assert handoff.run() == (None, "no handoff within 1s")


def test_d2_the_seconds_are_formatted_with_g(handoff, monkeypatch):
    """D2: HANDOFF_SECONDS is formatted with :g, so 2.0 reads 2 (the 120 s case has the same format; it is not waited for)."""
    monkeypatch.setattr(snapshots, "HANDOFF_SECONDS", 2.0)

    assert handoff.run() == (None, "no handoff within 2s")


def test_d2_a_start_that_hangs_is_a_timeout(handoff):
    """D2: a helper that hangs in start is a timeout, since the timeout covers start."""
    assert handoff.run(hang_start=True) == (None, "no handoff within 1s")
    assert "send" not in handoff.record


def test_d3_the_agent_error_after_asking_is_the_reason(handoff):
    """D3: an error event after send gives (None, 'the agent reported an error: <text>')."""
    result = handoff.run(send_events=(busy(), error("Prompt is too long")))

    assert result == (None, "the agent reported an error: Prompt is too long")


@pytest.mark.parametrize("where", ["start", "send"], ids=["right after start", "after send"])
def test_d4_an_agent_that_ended_gives_the_ended_reason(handoff, where):
    """D4: an ended error gives (None, 'the agent ended: claude ended'); from start, send is not called."""
    script = {"start_events": (error("claude ended", ended=True),)} if where == "start" else {
        "send_events": (busy(), error("claude ended", ended=True)),
    }

    assert handoff.run(**script) == (None, "the agent ended: claude ended")
    if where == "start":
        assert "send" not in handoff.record


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("line one\n\n  line two", "the agent reported an error: line one line two"),
        ("x" * 500, "the agent reported an error: " + "x" * TOOL_RESULT_LIMIT + ELLIPSIS),
        ("   ", "the agent reported an error"),
    ],
    ids=["newlines collapsed", "cut to 200 then ellipsis", "blank text leaves out the colon"],
)
def test_d5_the_error_text_is_normalized_and_bounded(handoff, text, reason):
    """D5: whitespace runs become one space, long text is cut to 200 characters and '…', blank text is left out."""
    assert handoff.run(send_events=(busy(), error(text))) == (None, reason)


def test_d6_a_tool_call_is_the_reason_with_the_tool_name(handoff):
    """D6: a tool_use message gives (None, 'the agent called a tool (Bash) instead of answering')."""
    result = handoff.run(send_events=(busy(), tool_use("Bash"), idle()))

    assert result == (None, "the agent called a tool (Bash) instead of answering")


def test_d6_a_tool_call_without_a_tool_name_leaves_it_out(handoff):
    """D6 (interface): a tool_use item with no tool gives 'the agent called a tool instead of answering'."""
    result = handoff.run(send_events=(busy(), tool_use(None), idle()))

    assert result == (None, "the agent called a tool instead of answering")


@pytest.mark.parametrize(
    "events",
    [
        pytest.param((busy(), said(" \t "), idle()), id="blank assistant text"),
        pytest.param((busy(), idle()), id="no assistant text"),
    ],
)
def test_d7_an_empty_answer_is_the_reason(handoff, events):
    """D7: a blank answer, or no assistant text before idle, gives (None, "the agent's answer was empty")."""
    assert handoff.run(send_events=events) == (None, "the agent's answer was empty")


def test_d8_a_snapshot_copy_failure_is_the_reason(handoff):
    """D8: restore_snapshot raising OSError gives 'copying the snapshot failed: OSError: <message>'."""
    result = handoff.run(restore_error=OSError("No space left on device"))

    assert result == (None, "copying the snapshot failed: OSError: No space left on device")
    assert "start" not in handoff.record


def test_d9_a_helper_that_does_not_start_is_the_reason(handoff):
    """D9: start raising DriverError gives 'the handoff agent did not start: DriverError: <message>'."""
    result = handoff.run(start_error=DriverError("Command failed with exit code 1"))

    assert result == (None, "the handoff agent did not start: DriverError: Command failed with exit code 1")


@pytest.mark.parametrize(
    ("error_", "reason"),
    [
        (RuntimeError("socket closed"), "RuntimeError: socket closed"),
        (RuntimeError(), "RuntimeError"),
        (TimeoutError("inner"), "TimeoutError: inner"),
    ],
    ids=["with message", "no message", "a TimeoutError not from the wait"],
)
def test_d10_any_other_exception_from_send_is_the_type_and_message(handoff, error_, reason):
    """D10: an exception from send gives '<Type>: <message>', or '<Type>' with no message."""
    assert handoff.run(send_error=error_) == (None, reason)


def test_d10_an_exception_from_stop_after_an_answer_turns_the_handoff_into_none(handoff):
    """D10: an exception from stop after the answer was set gives (None, '<Type>: <message>'), as today."""
    result = handoff.run(send_events=(busy(), said("Next: run tests."), idle()), stop_error=ValueError("boom"))

    assert result == (None, "ValueError: boom")


# ---- D11: one warning line per failure

FAILURES = [
    ("timeout", {}, "no handoff within 1s"),
    ("agent error", {"send_events": (busy(), error("Prompt is too long"))},
     "the agent reported an error: Prompt is too long"),
    ("agent ended", {"start_events": (error("claude ended", ended=True),)}, "the agent ended: claude ended"),
    ("tool call", {"send_events": (busy(), tool_use("Bash"), idle())},
     "the agent called a tool (Bash) instead of answering"),
    ("empty answer", {"send_events": (busy(), said(" \t "), idle())}, "the agent's answer was empty"),
    ("snapshot copy", {"restore_error": OSError("No space left on device")},
     "copying the snapshot failed: OSError: No space left on device"),
    ("helper start", {"start_error": DriverError("Command failed with exit code 1")},
     "the handoff agent did not start: DriverError: Command failed with exit code 1"),
    ("other exception", {"send_error": RuntimeError("socket closed")}, "RuntimeError: socket closed"),
    ("stop after answer", {"send_events": (busy(), said("Next"), idle()), "stop_error": ValueError("boom")},
     "ValueError: boom"),
]


@pytest.mark.parametrize(("script", "kwargs", "reason"), FAILURES, ids=[f[0] for f in FAILURES])
def test_d11_each_failure_logs_exactly_one_warning_line(handoff, caplog, script, kwargs, reason):
    """D11: each failure logs one WARNING on flotilla.lifecycle.snapshots: 'Compact handoff unavailable for worker: <reason>'."""
    caplog.set_level(logging.WARNING, logger="flotilla.lifecycle.snapshots")

    result = handoff.run(**kwargs)

    assert result == (None, reason), (script, result)
    assert [r.getMessage() for r in warnings_of(caplog)] == [f"Compact handoff unavailable for worker: {reason}"]


# ---- handoff_reason_text (D5, the interface)

@pytest.mark.parametrize(
    ("text", "want"),
    [
        (None, ""),
        ("", ""),
        (" \t\n ", ""),
        ("line one\n\n  line two", "line one line two"),
        ("  padded  ", "padded"),
        ("y" * 200, "y" * 200),
        ("z" * 201, "z" * 200 + ELLIPSIS),
    ],
    ids=["none", "empty", "blank", "newlines", "strip", "200 unchanged", "201 cut"],
)
def test_d5_handoff_reason_text_normalizes(text, want):
    """D5: handoff_reason_text collapses whitespace, strips it, cuts past 200 characters to 200 and '…', and maps None to ''."""
    assert snapshots.handoff_reason_text(text) == want


# ---- D17: the fold of compact_reason

WORKER_NEW = {"type": "session_new", "name": "worker", "agent": "claude", "screen": "flotilla_worker",
              "dir": "/work/worker", "session_id": "s1", "ts": "2026-11-23T10:00:00.000Z"}
REASON = "the agent reported an error: handoff failed"


def switch(ts, session_id, reason, **extra):
    event = {"type": "session_conversation", "name": "worker", "session_id": session_id, "previous": "s1",
             "reason": reason, "snapshot": None, "restored_from": None, "ts": ts}
    event.update(extra)
    return event


def worker(events):
    return fold([dict(e) for e in events])["sessions"]["worker"]


def test_d17_a_session_new_alone_has_no_compact_reason():
    """D17: a session_new alone gives compact_reason None."""
    assert worker([WORKER_NEW]).get("compact_reason") is None


def test_d17_a_missing_outcome_folds_its_reason():
    """D17: a session_conversation with compact missing and a compact_reason folds both."""
    events = [WORKER_NEW, switch("2026-11-23T10:01:00.000Z", "s2", "clear", snapshot="v1",
                                 compact="missing", compact_reason=REASON)]

    s = worker(events)

    assert (s["compact"], s.get("compact_reason")) == ("missing", REASON)


def test_d17_an_event_logged_before_the_field_folds_as_null():
    """D17: a session_conversation with compact missing and no compact_reason (an old event) folds, reason None."""
    events = [WORKER_NEW, switch("2026-11-23T10:01:00.000Z", "s2", "clear", snapshot="v1", compact="missing")]

    s = worker(events)

    assert s["compact"] == "missing" and s.get("compact_reason") is None


def test_d17_a_later_restore_clears_the_reason():
    """D17: a session_conversation with reason restore and no compact sets compact and compact_reason back to None."""
    events = [
        WORKER_NEW,
        switch("2026-11-23T10:01:00.000Z", "s2", "clear", snapshot="v1", compact="missing", compact_reason=REASON),
        switch("2026-11-23T10:02:00.000Z", "s3", "restore", snapshot="v2", restored_from="v1"),
    ]

    s = worker(events)

    assert (s.get("compact"), s.get("compact_reason")) == (None, None)


# ---- D25 and SA2: safe_clear and switch_agent are the only callers of generate_handoff

class CallsIn(ast.NodeVisitor):
    """Collect (file name, enclosing function name) for each call of generate_handoff in one module."""

    def __init__(self, path):
        self.path = path
        self.stack: list[str] = []
        self.found: list[tuple[str, str]] = []

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name == "generate_handoff":
            self.found.append((self.path.name, self.stack[-1] if self.stack else "<module>"))
        self.generic_visit(node)


def test_d25_generate_handoff_is_called_only_by_safe_clear_and_switch_agent():
    """D25 and SA2 require exactly safe_clear and switch_agent to call generate_handoff in flotilla/."""
    found = []
    for path in sorted((REPO / "flotilla").rglob("*.py")):
        visitor = CallsIn(path)
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        found += visitor.found

    assert found, "no call of generate_handoff in flotilla/"
    assert {caller for _, caller in found} == {"safe_clear", "switch_agent"}, found
