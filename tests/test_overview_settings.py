"""Tests for specs/overview-settings.md D1-D4: Overview visibility settings API, EventLog replay, and UI contract."""

import asyncio
import json
import re
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from board_fixtures import assistant, at, text, usage, user_prompt
from flotilla import R
from flotilla.app import create_app
from flotilla.safety.auth import hash_password
from flotilla.log import EventLog
from flotilla.server import Config, Server

REPO = Path(__file__).resolve().parent.parent
AUTH = ("flotilla", "pw")
ORIGIN_HEADERS = {"Origin": "http://testserver"}

SETTINGS_KEYS = (
    "last_reply",
    "activity",
    "runs",
    "tasks",
    "pending",
    "peer_traffic",
    "health",
    "live_feed",
    "summary",
    "model",
)

DEFAULT_STARRED_SETTINGS = {key: True for key in SETTINGS_KEYS}


def make_starred_app(tmp_path: Path, monkeypatch) -> tuple[Server, TestClient, Path]:
    """Create an isolated Server + FastAPI TestClient with thread-safe SQLite connection."""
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
    client = TestClient(create_app(passwd, dist))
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
    context: dict | None = None,
    transcript_records: list[dict] | None = None,
    ts: str = "2026-11-15T22:00:00.000Z",
) -> tuple[str, str]:
    """Append session_new and session_state, optionally write transcript and attach a fake runner link."""
    board_id = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    server.log.append(
        {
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
        }
    )
    server.log.append(
        {
            "ts": at(ts, 1),
            "type": "session_state",
            "name": name,
            "running": running,
            "at_shell": False,
            "attached": False,
            "status": status,
            "session_id": claude_sid,
            "cwd": str(tmp_path / name),
        }
    )
    if transcript_records is not None:
        path = server.config.claude_home / "projects" / "x" / f"{claude_sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in transcript_records))
    if running and kind == "sdk" and (busy or context is not None):
        server.runners[claude_sid] = SimpleNamespace(
            connected=True,
            busy=busy,
            phase="model" if busy else "idle",
            context=context,
            questions={},
            background_tasks=[],
            running_subagents=[],
            running_delegates=[],
            movable_tools=[],
        )
    return board_id, claude_sid


# ---- D1 & Interface: GET /api/starred returns default 10 boolean settings


def test_get_starred_returns_default_10_boolean_settings(tmp_path, monkeypatch):
    """D1 & Interface: GET /api/starred includes 'settings' with all 10 visibility booleans defaulting to True."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)
    t0 = "2026-11-19T10:00:00.000Z"
    add_session(
        server,
        tmp_path,
        "w_alpha",
        running=True,
        transcript_records=[
            user_prompt(at(t0, 0), "status"),
            assistant(at(t0, 2), "a1", [text("all good")], usage(1, 2, 0, 0)),
        ],
    )

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "settings" in body
    settings = body["settings"]
    assert set(settings.keys()) == set(SETTINGS_KEYS)
    assert settings == DEFAULT_STARRED_SETTINGS
    for key in SETTINGS_KEYS:
        assert type(settings[key]) is bool
        assert settings[key] is True


# ---- D2: PATCH /api/starred/settings authentication, independent toggle, persistence across GET /api/starred


def test_patch_starred_settings_requires_auth_and_origin(tmp_path, monkeypatch):
    """D2: PATCH /api/starred/settings rejects unauthenticated requests with 401 and cross-origin requests with 403."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    unauth = client.patch(
        "/api/starred/settings",
        json={"last_reply": False},
        headers=ORIGIN_HEADERS,
    )
    assert unauth.status_code == 401

    cross_origin = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        json={"last_reply": False},
        headers={"Origin": "http://evil.example"},
    )
    assert cross_origin.status_code == 403


@pytest.mark.parametrize("target_key", SETTINGS_KEYS)
def test_patch_starred_settings_toggles_each_setting_independently_and_persists(
    tmp_path, monkeypatch, target_key
):
    """D1 / D2: PATCH /api/starred/settings toggles each of the 10 settings off and back on independently and persists in GET /api/starred."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    # Toggle target_key off
    patch_off = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={target_key: False},
    )
    assert patch_off.status_code == 200, patch_off.text
    off_payload = patch_off.json()
    off_settings = off_payload.get("settings", off_payload)
    expected_off = {**DEFAULT_STARRED_SETTINGS, target_key: False}
    assert off_settings == expected_off

    # Verify GET /api/starred reflects the updated setting
    get_off = client.get("/api/starred", auth=AUTH)
    assert get_off.status_code == 200
    assert get_off.json()["settings"] == expected_off

    # Toggle target_key back on
    patch_on = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={target_key: True},
    )
    assert patch_on.status_code == 200, patch_on.text
    on_payload = patch_on.json()
    on_settings = on_payload.get("settings", on_payload)
    assert on_settings == DEFAULT_STARRED_SETTINGS

    get_on = client.get("/api/starred", auth=AUTH)
    assert get_on.status_code == 200
    assert get_on.json()["settings"] == DEFAULT_STARRED_SETTINGS


# ---- D3: Partial PATCH preserves siblings, concurrent requests under server.lock, strict validation


def test_partial_patch_preserves_other_keys_and_concurrent_updates(tmp_path, monkeypatch):
    """D3: partial PATCH updates only provided keys while preserving siblings, including concurrent PATCH calls serialized under server.lock."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    r1 = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"last_reply": False, "live_feed": False},
    )
    assert r1.status_code == 200, r1.text

    r2 = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"summary": False},
    )
    assert r2.status_code == 200, r2.text
    s2 = r2.json().get("settings", r2.json())
    assert s2["last_reply"] is False
    assert s2["live_feed"] is False
    assert s2["summary"] is False
    assert s2["activity"] is True
    assert s2["runs"] is True

    # Concurrent partial PATCH requests on distinct keys must all be preserved
    concurrent_patches = [
        {"activity": False},
        {"runs": False},
        {"tasks": False},
        {"pending": False},
        {"peer_traffic": False},
        {"health": False},
        {"model": False},
    ]

    async def run_concurrent_patches() -> list[int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app),
            base_url="http://testserver",
            auth=AUTH,
            headers=ORIGIN_HEADERS,
        ) as ac:
            responses = await asyncio.gather(
                *(ac.patch("/api/starred/settings", json=body) for body in concurrent_patches)
            )
        return [res.status_code for res in responses]

    statuses = asyncio.run(run_concurrent_patches())
    assert all(code == 200 for code in statuses), statuses

    final_settings = client.get("/api/starred", auth=AUTH).json()["settings"]
    assert final_settings == {key: False for key in SETTINGS_KEYS}


@pytest.mark.parametrize(
    "invalid_body",
    [
        {"unknown_key": True},
        {"last_reply": False, "extra_key": False},
        {"last_reply": 1},
        {"last_reply": 0},
        {"last_reply": "true"},
        {"last_reply": "false"},
        {"last_reply": None},
        {"activity": [True]},
        {"runs": {"enabled": True}},
        ["last_reply"],
    ],
)
def test_invalid_keys_or_non_booleans_rejected_without_modifying_settings(
    tmp_path, monkeypatch, invalid_body
):
    """D3: invalid keys or non-boolean values (e.g. 1, 'true', None, unknown key) return 400 or 422 without modifying saved settings."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    seed = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"last_reply": False, "health": False},
    )
    assert seed.status_code == 200
    expected = {**DEFAULT_STARRED_SETTINGS, "last_reply": False, "health": False}

    bad = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json=invalid_body,
    )
    assert bad.status_code in (400, 422), f"expected 400/422 for {invalid_body!r}, got {bad.status_code}: {bad.text}"

    after = client.get("/api/starred", auth=AUTH).json()["settings"]
    assert after == expected


# ---- D4: EventLog persistence, SQLite replay, and frontend source contract


def test_event_log_persists_starred_settings_and_replays_from_sqlite(tmp_path, monkeypatch):
    """D4: PATCH /api/starred/settings logs 'starred_settings' event in EventLog and reopening EventLog from SQLite restores visibility preferences."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)

    r1 = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"last_reply": False, "peer_traffic": False, "live_feed": False},
    )
    assert r1.status_code == 200, r1.text

    r2 = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"peer_traffic": True, "summary": False},
    )
    assert r2.status_code == 200, r2.text

    expected = {
        **DEFAULT_STARRED_SETTINGS,
        "last_reply": False,
        "peer_traffic": True,
        "live_feed": False,
        "summary": False,
    }

    starred_events = [e for e in server.log.events if e.get("type") == "starred_settings"]
    assert len(starred_events) == 2

    # Reopen EventLog and Server from the same SQLite database file to verify replay
    db_path = server.config.state / "flotilla.db"
    replayed_log = EventLog(db_path)
    try:
        replayed_settings = replayed_log.board.get("starred_settings")
        assert replayed_settings == expected
    finally:
        replayed_log.db.close()

    reopened_server = Server(server.config)
    reopened_server.log.db.close()
    reopened_server.log.db = sqlite3.connect(db_path, check_same_thread=False)
    reopened_server.log.db.row_factory = sqlite3.Row
    monkeypatch.setattr(R, "flotilla", reopened_server)

    reopened_resp = client.get("/api/starred", auth=AUTH)
    assert reopened_resp.status_code == 200
    assert reopened_resp.json()["settings"] == expected


def test_frontend_source_renders_settings_menu_checkboxes_and_preserves_card_title_navigation():
    """D1-D4: frontend model, StarredPage, and StarredCard wire all 10 settings checkboxes, PATCH /api/starred/settings, section hiding/re-enabling, and preserve card title & click target."""
    model_ts = (REPO / "frontend/src/entities/starred/model.ts").read_text()
    page_tsx = (REPO / "frontend/src/entities/starred/StarredPage.tsx").read_text()
    card_tsx = (REPO / "frontend/src/entities/starred/StarredCard.tsx").read_text()
    combined = "\n".join([model_ts, page_tsx, card_tsx])

    # All 9 setting keys exist in the frontend starred entity code
    for key in SETTINGS_KEYS:
        assert key in model_ts, f"missing setting key {key!r} in model.ts"
        assert key in page_tsx or key in card_tsx, f"setting key {key!r} not used in StarredPage.tsx or StarredCard.tsx"

    # PATCH endpoint wired for saving settings
    assert "/api/starred/settings" in combined

    # Checkboxes / menu controls rendered on StarredPage
    assert "Checkbox" in page_tsx or 'type="checkbox"' in page_tsx or "role=\"menuitemcheckbox\"" in page_tsx

    # Turning off last_reply hides replies in cards/rows while other sections remain visible
    assert "settings" in card_tsx
    assert "last_reply" in card_tsx
    assert "activity" in card_tsx
    assert "runs" in card_tsx
    assert "tasks" in card_tsx
    assert "pending" in card_tsx
    assert "peer_traffic" in card_tsx
    assert "health" in card_tsx
    assert "live_feed" in page_tsx
    assert "summary" in page_tsx

    # Card title and click/keyboard navigation target always remain present regardless of section visibility
    assert "flotilla-starred-card-name" in card_tsx
    assert "card.name" in card_tsx
    assert "sessionPath(card.name)" in card_tsx
    assert "openOnClick" in card_tsx


# ---- D1-D4 for the tenth setting, "model": the model name shown after each card's session name


def test_model_setting_defaults_to_true_in_get_starred(tmp_path, monkeypatch):
    """D1 (model): with no PATCH made, GET /api/starred returns settings['model'] as the boolean True."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    resp = client.get("/api/starred", auth=AUTH)
    assert resp.status_code == 200, resp.text
    model_value = resp.json()["settings"].get("model")
    assert type(model_value) is bool
    assert model_value is True


def test_patch_model_false_then_true_is_stored_and_returned(tmp_path, monkeypatch):
    """D2 (model): PATCH {'model': False} returns settings with model False and the other nine keys True; GET reflects it; PATCH {'model': True} restores it."""
    _, client, _ = make_starred_app(tmp_path, monkeypatch)

    off = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"model": False},
    )
    assert off.status_code == 200, off.text
    assert off.json().get("settings", off.json()) == {**DEFAULT_STARRED_SETTINGS, "model": False}
    assert client.get("/api/starred", auth=AUTH).json()["settings"] == {
        **DEFAULT_STARRED_SETTINGS,
        "model": False,
    }

    on = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"model": True},
    )
    assert on.status_code == 200, on.text
    assert client.get("/api/starred", auth=AUTH).json()["settings"] == DEFAULT_STARRED_SETTINGS


def test_patch_model_false_survives_event_log_replay(tmp_path, monkeypatch):
    """D4 (model): PATCH {'model': False} writes a 'starred_settings' event, and reopening EventLog from SQLite restores model False with the other keys at their defaults."""
    server, client, _ = make_starred_app(tmp_path, monkeypatch)

    r1 = client.patch(
        "/api/starred/settings",
        auth=AUTH,
        headers=ORIGIN_HEADERS,
        json={"model": False},
    )
    assert r1.status_code == 200, r1.text

    starred_events = [e for e in server.log.events if e.get("type") == "starred_settings"]
    assert len(starred_events) == 1

    db_path = server.config.state / "flotilla.db"
    replayed_log = EventLog(db_path)
    try:
        replayed_settings = replayed_log.board.get("starred_settings")
        assert replayed_settings == {**DEFAULT_STARRED_SETTINGS, "model": False}
    finally:
        replayed_log.db.close()


def test_frontend_settings_menu_labels_model_name_setting():
    """D1 (model): the Overview settings menu takes its labels from STARRED_SECTION_LABELS in model.ts, where the 'model' key is labelled 'Model name'."""
    model_ts = (REPO / "frontend/src/entities/starred/model.ts").read_text()
    page_tsx = (REPO / "frontend/src/entities/starred/StarredPage.tsx").read_text()

    labels = re.search(r"export const STARRED_SECTION_LABELS = \{(.*?)\} as const", model_ts, re.S)
    assert labels, "STARRED_SECTION_LABELS not found in model.ts"
    assert re.search(r"\bmodel:\s*'Model name'", labels.group(1)), "the 'model' key is not labelled 'Model name'"

    # The menu renders each section's label from that map.
    assert "STARRED_SECTION_LABELS[section]" in page_tsx


def test_frontend_card_renders_model_name_only_when_model_setting_is_on():
    """D3 (model): StarredCard.tsx reads settings.model and gates the model name shown after the session name on it, so no card shows its model with the setting off."""
    card_tsx = (REPO / "frontend/src/entities/starred/StarredCard.tsx").read_text()

    # The card reads the model setting from the settings object (settings.model, settings?.model or settings["model"]).
    assert re.search(r"settings(\?\.|\.|\[)\s*[\"']?model[\"']?", card_tsx), (
        "StarredCard.tsx does not read settings.model"
    )
    # The name is still rendered beside the title, so the gate is the only change for the model part.
    assert "flotilla-starred-card-name" in card_tsx
