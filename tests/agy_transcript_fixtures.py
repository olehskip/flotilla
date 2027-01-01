"""Builders for agy's transcript_full.jsonl lines and helpers for the agy transcript tests (specs/agy-loop-fix.md).

The lines are invented: the shapes follow the spec's Setup, nothing is copied from a real transcript.
"""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from _driver_builders import running_driver
from acp_fake import acp_sid_of
from conftest import wait_for
from test_antigravity_driver import DriverEnv, agy_jsonl, read_jsonl

from flotilla.lifecycle.chat import ChatReader
from flotilla.drivers import antigravity


# ---- transcript lines (spec: Setup)


def text(i: int, s: str) -> dict:
    return {"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": s}


def calls(i: int, pairs: list, content: str = "") -> dict:
    rec = {"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": content}
    rec["tool_calls"] = [{"name": name, "args": args} for name, args in pairs]
    return rec


def result(j: int, body: str, status: str = "DONE") -> dict:
    head = "Created At: x\n" if status == "RUNNING" else "Created At: x\nCompleted At: y\n"
    return {"step_index": j, "source": "MODEL", "type": "GENERIC", "status": status, "content": head + body}


def user(i: int, s: str, media: list | None = None) -> dict:
    rec = {
        "step_index": i,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "content": "<USER_REQUEST>\n" + s + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>",
    }
    if media:
        rec["media"] = [{"mime_type": m, "uri": u} for m, u in media]
    return rec


def err(i: int, e: str) -> dict:
    return {"step_index": i, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE", "content": "Error: " + e, "error": e}


def transcript(agy_home: Path, acp_sid: str) -> Path:
    return agy_home / "brain" / acp_sid / ".system_generated" / "logs" / "transcript_full.jsonl"


def conv_db(agy_home: Path, acp_sid: str) -> Path:
    return agy_home / "conversations" / f"{acp_sid}.db"


def add(path: Path, *recs) -> None:
    """Append records (dicts, or str lines written as they are) to a transcript, creating its folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in recs:
            fh.write(rec if isinstance(rec, str) else json.dumps(rec, ensure_ascii=False) + "\n")


def set_db(db_path: Path, rows: list[tuple[int, int]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)  # replaces a corrupt file the harness wrote
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, status INTEGER)")
        conn.execute("DELETE FROM steps")
        conn.executemany("INSERT INTO steps (idx, status) VALUES (?, ?)", rows)
        conn.commit()


# ---- live session/update shapes


def live_text(s: str) -> dict:
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": s}}


def live_start(call_id: str, title: str, raw_input: dict) -> dict:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "title": title,
        "status": "in_progress",
        "rawInput": raw_input,
    }


def live_end(call_id: str, status: str = "completed", raw_output: str = "ok\n") -> dict:
    return {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": status, "rawOutput": raw_output}


# ---- driver-side helpers


class TranscriptSession:
    """Run one fake-backed ACP session and read its chat before or after stop."""

    def __init__(self, tenv):
        """Keep the Flotilla config and event stream local to this case."""
        self.env, self.agy_home = tenv
        self.cfg = self.env.config()

    def chat(self):
        """Read the current chat from disk."""
        return chat(self.env, self.cfg.session_id)

    def run(self, scenario):
        """Run the scenario with the live driver, ACP session id, transcript and events."""

        events: list[dict] = []

        async def run():
            """Give the scenario a started driver and stop it before returning."""
            driver = antigravity.AntigravityDriver(events.append)
            async with running_driver(driver, self.cfg):
                sid = acp_sid_of(self.env, self.cfg.session_id)
                await scenario(driver, sid, transcript(self.agy_home, sid), events)

        asyncio.run(run())
        return events


def chat(env: DriverEnv, session_id: str) -> list[dict]:
    """The chat items; the ids of calls are shown with S for the session's ACP id, as the spec writes them."""
    reader = ChatReader()
    for rec in read_jsonl(agy_jsonl(env.state, session_id)):
        reader.add(rec)
    prefix = f"agy_{acp_sid_of(env, session_id)}_"
    for it in reader.items:
        if isinstance(it.get("id"), str) and it["id"].startswith(prefix):
            it["id"] = "agy_S_" + it["id"][len(prefix):]
    return reader.items


def assistant_texts(items: list[dict]) -> list[str]:
    return [it["text"] for it in items if it.get("kind") == "assistant"]


def tools(items: list[dict]) -> list[dict]:
    return [it for it in items if it.get("kind") == "tool"]


def tool_by_id(items: list[dict], call_id: str) -> dict | None:
    return next((it for it in tools(items) if it.get("id") == call_id), None)


def delta_text(events: list[dict]) -> str:
    return "".join(e["text"] for e in events if e.get("type") == "delta")


def errors(events: list[dict]) -> list[str]:
    return [e["text"] for e in events if e.get("type") == "error"]


def busy_seen(events: list[dict]) -> bool:
    return any(e.get("type") == "status" and e.get("busy") for e in events)


def idle_index(events: list[dict]) -> int:
    return next(i for i, e in enumerate(events) if e == {"type": "status", "busy": False, "phase": "idle"})


async def until(pred, timeout: float = 1.5) -> bool:
    return await asyncio.to_thread(wait_for, pred, timeout, 0.02)


@pytest.fixture
def tenv(tmp_path, monkeypatch):
    """A DriverEnv with a temp FLOTILLA_AGY_HOME, DB_POLL_SECONDS 0.05 and IDLE_FLUSH_SECONDS 0.3."""
    env = DriverEnv(tmp_path, monkeypatch)
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    monkeypatch.setenv("FLOTILLA_AGY_HOME", str(agy_home))
    monkeypatch.setattr(antigravity, "DB_POLL_SECONDS", 0.02)
    monkeypatch.setattr(antigravity, "IDLE_FLUSH_SECONDS", 0.08)
    return env, agy_home
