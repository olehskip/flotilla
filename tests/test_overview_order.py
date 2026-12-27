"""Tests for specs/overview-order.md D1-D4: Overview card order persistence, sorting, lifecycle, validation, and UI reorder."""

import re
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from board_fixtures import at
from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.log import EventLog
from flotilla.server import Config, Server

REPO = Path(__file__).resolve().parent.parent
AUTH = ("flotilla", "pw")
ORIGIN_HEADERS = {"Origin": "http://testserver"}


def make_starred_app(tmp_path: Path, monkeypatch) -> tuple[Server, TestClient, Path]:
    """Create an isolated Server + FastAPI TestClient wired via R.flotilla without starting background polls."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "x").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html></html>")

    cfg = Config(
        home=home,
        claude_home=claude_home,
        harness=harness,
        port=0,
        bind="127.0.0.1",
        frontend_dist=dist,
    )
    server = Server(cfg)
    server.log.db.close()
    server.log.db = sqlite3.connect(cfg.state / "flotilla.db", check_same_thread=False)
    server.log.db.row_factory = sqlite3.Row
    server.log.db.execute("PRAGMA journal_mode=WAL")
    server.log.db.execute("PRAGMA synchronous=NORMAL")
    passwd = cfg.state / "passwd"
    passwd.write_text(hash_password("pw") + "\n")
    passwd.chmod(0o600)

    monkeypatch.setattr(R, "flotilla", server)
    client = TestClient(create_app(passwd, dist), headers=ORIGIN_HEADERS)
    return server, client, claude_home


def add_session(
    server: Server,
    tmp_path: Path,
    name: str,
    *,
    running: bool = True,
    status: str = "idle",
    kind: str = "sdk",
    driver: str = "claude",
    busy: bool = False,
    ts: str = "2026-11-15T22:00:00.000Z",
) -> tuple[str, str]:
    """Append session_new and session_state and optionally attach a fake runner link."""
    board_id = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    server.log.append({
        "ts": ts,
        "type": "session_new",
        "id": board_id,
        "name": name,
        "agent": "claude",
        "driver": driver,
        "kind": kind,
        "screen": f"flotilla_{name}",
        "dir": str(tmp_path / name),
        "session_id": claude_sid,
        "role": "worker",
    })
    server.log.append({
        "ts": at(ts, 1),
        "type": "session_state",
        "name": name,
        "running": running,
        "at_shell": False,
        "attached": False,
        "status": status,
        "session_id": claude_sid,
        "cwd": str(tmp_path / name),
    })
    if running and kind == "sdk" and busy:
        server.runners[claude_sid] = SimpleNamespace(
            connected=True,
            busy=busy,
            phase="model" if busy else "idle",
            context=None,
            questions={},
            background_tasks=[],
            running_subagents=[],
            running_delegates=[],
            movable_tools=[],
        )
    return board_id, claude_sid


def card_names(payload: dict) -> list[str]:
    return [card["name"] for card in payload["cards"]]


def cards_by_name(payload: dict) -> dict[str, dict]:
    return {card["name"]: card for card in payload["cards"]}


# ---- D1 & Interface: PUT /api/starred/order, starred_order event, GET /api/starred order


def test_put_starred_order_requires_auth_persists_event_and_reorders_snapshot(tmp_path, monkeypatch):
    """D1 & Interface: PUT /api/starred/order requires auth, accepts {"order": [id_b, id_a]}, persists starred_order in EventLog, and GET /api/starred returns order and cards in saved order."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "s_alpha", running=True)
    id_b, _ = add_session(server, tmp_path, "s_beta", running=True)
    id_c, _ = add_session(server, tmp_path, "s_gamma", running=True)

    unauth = client.put("/api/starred/order", json={"order": [id_b, id_a]})
    assert unauth.status_code == 401

    put_resp = client.put("/api/starred/order", json={"order": [id_c, id_a, id_b]}, auth=AUTH)
    assert put_resp.status_code == 200, put_resp.text
    put_body = put_resp.json()
    assert put_body.get("order") == [id_c, id_a, id_b]

    order_events = [e for e in server.log.events if e.get("type") == "starred_order"]
    assert len(order_events) == 1
    assert order_events[-1]["order"] == [id_c, id_a, id_b]

    get_resp = client.get("/api/starred", auth=AUTH)
    assert get_resp.status_code == 200, get_resp.text
    snap = get_resp.json()
    assert snap.get("order") == [id_c, id_a, id_b]
    assert card_names(snap) == ["s_gamma", "s_alpha", "s_beta"]


# ---- D2: Needs-you default sorting vs explicit order override while retaining needs-you highlights


def test_default_needs_you_sorting_before_first_save_and_explicit_order_after(tmp_path, monkeypatch):
    """D2: Before the first starred_order event, needs-you / status sorting applies; after saving an explicit order, needs-you remains reported on the card while explicit order governs placement."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_idle, _ = add_session(server, tmp_path, "a_idle", running=True, busy=False)
    id_work, _ = add_session(server, tmp_path, "b_working", running=True, busy=True)
    id_wait, _ = add_session(server, tmp_path, "c_waiting", running=True, busy=False)

    # Make c_waiting need user attention via an unresolved question alert.
    server.log.append({
        "ts": "2026-11-15T22:01:00.000Z",
        "type": "user_alert",
        "id": "ua_wait",
        "kind": "question",
        "session": id_wait,
        "text": "Approve deployment?",
        "data": {"source": "flotilla", "options": ["yes", "no"], "multi": False},
    })

    # Before any starred_order event: needs_user (c_waiting) first, then working (b_working), then idle (a_idle).
    before = client.get("/api/starred", auth=AUTH).json()
    assert card_names(before) == ["c_waiting", "b_working", "a_idle"]
    assert cards_by_name(before)["c_waiting"]["needs_user"] is True
    assert not before.get("order")

    # Save explicit order putting idle first, working second, and the waiting session last.
    put_resp = client.put("/api/starred/order", json={"order": [id_idle, id_work, id_wait]}, auth=AUTH)
    assert put_resp.status_code == 200, put_resp.text

    after = client.get("/api/starred", auth=AUTH).json()
    assert after.get("order") == [id_idle, id_work, id_wait]
    assert card_names(after) == ["a_idle", "b_working", "c_waiting"]

    waiting_card = cards_by_name(after)["c_waiting"]
    assert waiting_card["needs_user"] is True
    assert waiting_card["status"] == "waiting"
    assert len(waiting_card["open_questions"]) == 1
    assert any(
        (isinstance(q, dict) and q.get("question") == "Approve deployment?") or "Approve deployment?" in str(q)
        for q in waiting_card["open_questions"]
    )


# ---- D3: Lifecycle (new sessions after ordered cards, rename preserves slot, forget drops, replay restores)


def test_order_lifecycle_new_session_rename_forget_and_db_replay(tmp_path, monkeypatch):
    """D3: New sessions added later appear after ordered cards; session_rename preserves the slot via stable ID; session_forget drops from order and cards; replaying EventLog from flotilla.db restores saved order."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_first, _ = add_session(server, tmp_path, "s_one", running=True)
    id_second, _ = add_session(server, tmp_path, "s_two", running=True)

    # Save explicit order: s_two then s_one.
    resp = client.put("/api/starred/order", json={"order": [id_second, id_first]}, auth=AUTH)
    assert resp.status_code == 200, resp.text

    # 1) Add a new session after order was saved -> appears after ordered cards.
    id_later, _ = add_session(server, tmp_path, "a_newcomer", running=True, busy=True)
    snap_with_new = client.get("/api/starred", auth=AUTH).json()
    assert card_names(snap_with_new) == ["s_two", "s_one", "a_newcomer"]

    # 2) Rename s_two -> z_renamed: stable ID keeps it in slot 0.
    server.log.append({
        "ts": "2026-11-15T22:05:00.000Z",
        "type": "session_rename",
        "old": "s_two",
        "new": "z_renamed",
        "screen": "flotilla_z_renamed",
    })
    snap_renamed = client.get("/api/starred", auth=AUTH).json()
    assert snap_renamed.get("order") == [id_second, id_first]
    assert card_names(snap_renamed) == ["z_renamed", "s_one", "a_newcomer"]

    # 3) Replaying EventLog from flotilla.db restores the saved order across restart.
    replayed_log = EventLog(server.config.state / "flotilla.db")
    try:
        replayed_order = replayed_log.board.get("starred_order") or replayed_log.board.get("order")
        assert replayed_order == [id_second, id_first]
    finally:
        replayed_log.db.close()

    # 4) Forget s_one -> disappears from both order and cards.
    server.log.append({
        "ts": "2026-11-15T22:06:00.000Z",
        "type": "session_forget",
        "name": "s_one",
    })
    snap_forgotten = client.get("/api/starred", auth=AUTH).json()
    assert id_first not in snap_forgotten.get("order", [])
    assert snap_forgotten.get("order") == [id_second]
    assert card_names(snap_forgotten) == ["z_renamed", "a_newcomer"]

    # Replaying after forget also keeps the forgotten session out of starred_order.
    replayed_after_forget = EventLog(server.config.state / "flotilla.db")
    try:
        replayed_after = (
            replayed_after_forget.board.get("starred_order")
            or replayed_after_forget.board.get("order")
        )
        assert replayed_after == [id_second]
    finally:
        replayed_after_forget.db.close()


# ---- D4: Validation of invalid payloads & Frontend drag-and-drop + keyboard reorder


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"order": "not-a-list"},
        {"order": None},
        {"order": [123]},
        {"order": ["__DUP__", "__DUP__"]},
        {"order": ["unknown-session-id-999"]},
    ],
)
def test_put_starred_order_rejects_invalid_payloads_and_retains_existing_order(
    tmp_path, monkeypatch, bad_payload
):
    """D4: Invalid payloads (missing/non-list order, non-string ID, duplicate session IDs, unknown session ID) are rejected with 400/422 and existing order is retained."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    id_a, _ = add_session(server, tmp_path, "s_a", running=True)
    id_b, _ = add_session(server, tmp_path, "s_b", running=True)

    init_resp = client.put("/api/starred/order", json={"order": [id_b, id_a]}, auth=AUTH)
    assert init_resp.status_code == 200, init_resp.text

    payload = dict(bad_payload)
    if payload.get("order") == ["__DUP__", "__DUP__"]:
        payload["order"] = [id_a, id_a]

    bad_resp = client.put("/api/starred/order", json=payload, auth=AUTH)
    assert bad_resp.status_code in (400, 422), (payload, bad_resp.status_code, bad_resp.text)

    snap = client.get("/api/starred", auth=AUTH).json()
    assert snap.get("order") == [id_b, id_a]
    assert card_names(snap) == ["s_b", "s_a"]


def test_frontend_supports_drag_and_drop_and_keyboard_reorder_via_put_starred_order():
    """D1, D4, D5, D7: Overview wires pointer, touch and keyboard reordering to the order API."""
    starred_dir = REPO / "frontend" / "src" / "entities" / "starred"
    model_src = (starred_dir / "model.ts").read_text(encoding="utf-8")
    page_src = (starred_dir / "StarredPage.tsx").read_text(encoding="utf-8")
    card_src = (starred_dir / "StarredCard.tsx").read_text(encoding="utf-8")
    drag_src = "".join(path.read_text(encoding="utf-8") for path in starred_dir.glob("useOverviewReorder.ts"))
    combined = "\n".join([model_src, page_src, card_src, drag_src])

    # API endpoint for saving order
    assert "/api/starred/order" in combined, "Frontend must persist card order via /api/starred/order"
    assert re.search(r"\bPUT\b|putJSON", combined), "Frontend must use PUT to save /api/starred/order"

    # dnd-kit owns pointer and touch movement through release or cancellation.
    assert "<DndContext" in page_src and "<SortableContext" in page_src
    assert "useSortable(" in card_src and "listeners" in card_src
    assert "useSensor(PointerSensor," in drag_src
    assert re.search(r"useSensor\(TouchSensor,.*delay:\s*[1-9]", drag_src, re.S)
    for handler in ("onDragStart", "onDragCancel", "onDragEnd"):
        assert handler in drag_src
    assert "arrayMove(" in drag_src and "save(" in drag_src

    assert "useSensor(KeyboardSensor," in drag_src
    assert "sortableKeyboardCoordinates" in drag_src
    for key in ("altKey", "ArrowUp", "ArrowDown"):
        assert key in combined
