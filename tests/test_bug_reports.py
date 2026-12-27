"""Exercise structured bug reports through MCP, the event log and ASGI."""

import asyncio

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from inproc_fixtures import InprocFlotilla

from flotilla import log
from flotilla.coordination import tool_ops
from flotilla.coordination.alert_types import ALERT_SPECS
from flotilla.api import router
from flotilla.coordination.tools import tools_for

TOOL = "report_flotilla_bug"
ARGS = {"summary": "Missing tab", "details": "No files tab after reload"}


@pytest.fixture
def board(monkeypatch):
    """Start an isolated ASGI board without reserving the harness's unused TCP port."""
    monkeypatch.setattr("conftest.free_port", lambda: 0)
    board = InprocFlotilla()
    try:
        board.start_server(serve_commit="a" * 40)
        for role in ("worker", "manager"):
            board._server.log.append(
                {
                    "type": "session_new",
                    "name": role,
                    "role": role,
                    "id": f"id-{role}",
                    "agent": "claude",
                    "driver": "claude",
                    "kind": "sdk",
                    "dir": str(board.home),
                    "session_id": None,
                }
            )
            board._server.log.append(
                {"type": "session_model", "name": role, "model": "sonnet"}
            )
        yield board
    finally:
        board.cleanup()


def dispatch(board, args):
    """Return the raw MCP result, including refusals."""
    return asyncio.run(
        tool_ops.answer_tool(board._server, "worker", {"tool": TOOL, "args": args})
    )


@pytest.mark.parametrize("role", ["worker", "manager"])
def test_report_without_peers(board, role):
    """D1. Both roles can file a report with metadata and one phone-silent alert."""
    schema = {tool.name: tool.schema for tool in tools_for(role)}[TOOL]
    assert set(schema["required"]) == {"summary", "details"}
    assert set(schema["properties"]) == {"summary", "details", "severity", "repro"}
    history = board._server.log
    assert log.fold(history.events)["bug_reports"] == {}
    receipt = board.call_tool(role, TOOL, **ARGS)
    assert receipt == {
        "id": "b1",
        "summary": ARGS["summary"],
        "severity": "medium",
        "status": "open",
    }
    (event,) = [e for e in history.events if e["type"] == "bug_report"]
    report = history.board["bug_reports"]["b1"]
    expected = {
        **ARGS,
        **receipt,
        "session": f"id-{role}",
        "session_name": role,
        "driver": "claude",
        "model": "sonnet",
        "cwd": str(board.home),
        "commit": "a" * 40,
        "ts": event["ts"],
    }
    assert {key: report[key] for key in expected} == expected
    assert log.fold(history.events)["bug_reports"] == {"b1": report}
    (alert,) = history.board["user_alerts"].values()
    assert alert["kind"] == "bug_report"
    assert ARGS["summary"] in alert["text"]
    assert ALERT_SPECS["bug_report"].telegram_default is False
    assert history.messages == []


@pytest.mark.parametrize(
    "invalid",
    [
        {"summary": ""},
        {"summary": " \n"},
        {"summary": "x" * 201},
        {"summary": None},
        {"details": "  "},
        {"details": "x" * 4001},
        {"details": 1},
        {"severity": "urgent"},
        {"severity": []},
        {"repro": "x" * 2001},
        {"repro": False},
    ],
)
def test_invalid_report_has_no_side_effects(board, invalid):
    """D1. Reject invalid input before writing any report or alert."""
    history = board._server.log
    before = len(history.events)
    assert dispatch(board, {**ARGS, **invalid})[0] == 2
    assert len(history.events) == before


@pytest.mark.parametrize("severity", ["low", "medium", "high", "critical"])
def test_report_limits_are_inclusive(board, severity):
    """D1. Keep the entire report at each size limit and accept all severities."""
    args = {
        "summary": "a" * 200,
        "details": "b" * 4000,
        "repro": "c" * 2000,
        "severity": severity,
    }
    board.call_tool("worker", TOOL, **args)
    (report,) = board._server.log.board["bug_reports"].values()
    assert {key: report[key] for key in args} == args


def test_retries_and_rate_limit_are_scoped_to_session(board):
    """D4. Reuse an open report even at quota and count only new reports."""
    first = board.call_tool("worker", TOOL, **ARGS)
    assert board.call_tool("worker", TOOL, **ARGS) == first
    for severity in ("low", "high"):
        board.call_tool("worker", TOOL, **ARGS, severity=severity)
    assert dispatch(board, {**ARGS, "summary": "Another issue"})[0] == 2
    assert board.call_tool("worker", TOOL, **ARGS) == first
    assert board.call_tool("manager", TOOL, **ARGS)["id"] == "b4"
    assert len(board._server.log.board["user_alerts"]) == 4
    assert len(board._server.log.board["bug_reports"]) == 4


def test_list_resolve_and_replay(board):
    """D2. Filter newest first, resolve once, and recover both reports on replay."""
    board.call_tool("worker", TOOL, **ARGS, repro="Open files, reload")
    board.call_tool("manager", TOOL, **ARGS)
    app = FastAPI()
    app.include_router(router, prefix="/api")

    async def exercise():
        """Use ASGI directly so no background threads or sockets are needed."""
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=board.origin
        ) as client:
            newest, oldest = (await client.get("/api/bugs?status=open")).json()
            assert [newest["id"], oldest["id"]] == ["b2", "b1"]
            assert oldest["repro"] == "Open files, reload"
            assert (await client.get("/api/bugs?status=resolved")).json() == []
            path = "/api/bugs/b1/resolve"
            response = await client.post(path, json={"note": "Fixed in latest build"})
            assert response.status_code == 200
            resolved = response.json()
            assert resolved["status"] == "resolved"
            assert resolved["note"] == "Fixed in latest build"
            assert (
                await client.post(path, json={"note": "Changed"})
            ).status_code == 200
            assert (await client.get("/api/bugs?status=resolved")).json() == [resolved]
            assert (await client.get("/api/bugs?status=open")).json() == [newest]
            assert (await client.get("/api/bugs?status=all")).json() == [
                newest,
                resolved,
            ]
            assert (await client.get("/api/bugs")).json() == [newest, resolved]
            assert (await client.get("/api/bugs?status=unknown")).status_code == 422
            assert (await client.post("/api/bugs/b99/resolve")).status_code == 404
            history = board._server.log
            (event,) = [e for e in history.events if e["type"] == "bug_report_resolve"]
            assert resolved["resolved_ts"] == event["ts"]
            assert log.fold(history.events)["bug_reports"] == {
                "b1": resolved,
                "b2": newest,
            }
            assert (await client.post("/api/bugs/b2/resolve")).status_code == 200
            assert (await client.get("/api/bugs?status=open")).json() == []

    asyncio.run(exercise())
