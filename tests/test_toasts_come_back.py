"""D1, D2, D3: toasts do not come back after closing, page reload, or serve restart."""

import json
import re

import pytest
from conftest import REPO
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import seed_events


@pytest.fixture
def flotilla(inproc):
    return inproc

NOTIFY_PROVIDER = REPO / "frontend" / "src" / "entities" / "notify" / "NotifyProvider.tsx"
TOASTS_TSX = REPO / "frontend" / "src" / "entities" / "notify" / "Toasts.tsx"


def _as_list(got):
    return got["items"] if isinstance(got, dict) and "items" in got else got


def _is_seen(alert: dict) -> bool:
    if "seen" in alert:
        return alert["seen"] is True
    return isinstance(alert.get("seen_ts"), str) and bool(alert["seen_ts"])


def _alert_poll_block(src: str) -> str:
    m = re.search(r"const alertPoll = usePolling\((.*?)\n\s*\);\n", src, re.DOTALL)
    assert m, "alertPoll = usePolling(...) not found in NotifyProvider.tsx"
    return m.group(1)


def _extract_statement(src: str, start: int) -> str:
    """Extract a JS/TS expression or function body from `start` until top-level `,` / `;` / `}`."""
    depth = 0
    in_str: str | None = None
    escaped = False
    for i in range(start, len(src)):
        ch = src[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
        elif ch in "({[":
            depth += 1
        elif ch in ")}]":
            if depth == 0:
                return src[start:i]
            depth -= 1
            if depth == 0 and ch == "}":
                return src[start : i + 1]
        elif depth == 0 and ch in (",", ";"):
            return src[start:i]
    return src[start:]


def _handler_body(src: str, name: str) -> str:
    """Return the body of `name` whether written inline in `value` or as a local function/const."""
    marker = "export function NotifyProvider"
    scope = src[src.index(marker) :] if marker in src else src
    inline = re.search(rf"\b{name}:\s*", scope)
    if inline:
        expr = _extract_statement(scope, inline.end()).strip()
        if expr != name:
            return expr
    # Start at the call's opening parenthesis so generic argument commas stay outside the expression.
    decl = re.search(
        rf"(?:const {name}\s*=\s*(?:\w+<.*?>\s*(?=\())?|function {name}\b)", scope
    )
    assert decl, f"{name} definition not found in NotifyProvider.tsx"
    return _extract_statement(scope, decl.end()).strip()


# ---- D1: Backend persistence across serve restart

def test_user_alert_seen_persists_across_serve_restart(flotilla):
    """D1: POST /api/user-alerts/{id}/seen persists seen: true in GET /api/user-alerts across serve restart."""
    seed_events(flotilla, [
        {
            "ts": "2026-11-15T10:00:00.000Z",
            "type": "user_alert",
            "id": "ua1",
            "kind": "usage",
            "session": None,
            "text": "Claude 5-hour limit: 20% left",
            "data": {"threshold": 20, "remaining": 20},
        },
        {
            "ts": "2026-11-15T10:01:00.000Z",
            "type": "user_alert",
            "id": "ua2",
            "kind": "usage",
            "session": None,
            "text": "Claude 5-hour limit: 10% left",
            "data": {"threshold": 10, "remaining": 10},
        },
    ])
    flotilla.start_server()

    before = {a["id"]: a for a in _as_list(flotilla.get_json("/api/user-alerts"))}
    assert set(before) == {"ua1", "ua2"}
    assert not _is_seen(before["ua1"]) and before["ua1"].get("seen_ts") is None
    assert not _is_seen(before["ua2"]) and before["ua2"].get("seen_ts") is None

    status, _, body = flotilla.post_json("/api/user-alerts/ua1/seen", {})
    assert status == 200, body
    marked = json.loads(body)
    assert marked["id"] == "ua1" and _is_seen(marked), marked

    after_mark = {a["id"]: a for a in _as_list(flotilla.get_json("/api/user-alerts"))}
    assert _is_seen(after_mark["ua1"]), after_mark["ua1"]
    assert not _is_seen(after_mark["ua2"]), after_mark["ua2"]

    assert flotilla.stop_server() == 0
    flotilla.start_server()

    after_restart = {a["id"]: a for a in _as_list(flotilla.get_json("/api/user-alerts"))}
    assert _is_seen(after_restart["ua1"]), after_restart["ua1"]
    assert not _is_seen(after_restart["ua2"]), after_restart["ua2"]

    after_cursor = {a["id"]: a for a in _as_list(flotilla.get_json("/api/user-alerts?after="))}
    assert _is_seen(after_cursor["ua1"]), after_cursor["ua1"]
    assert not _is_seen(after_cursor["ua2"]), after_cursor["ua2"]


# ---- D1: Frontend contract (NotifyProvider.tsx)

def test_notify_provider_first_poll_suppresses_initial_alert_toasts():
    """D1: First alert poll (alertCursor.current === null) suppresses schedule(alert) and records initial alerts."""
    src = NOTIFY_PROVIDER.read_text()
    poll = _alert_poll_block(src)

    cursor_check = poll.find("alertCursor.current === null")
    cursor_assign = re.search(r"alertCursor\.current\s*=\s*(?!=)", poll)
    assert cursor_check != -1, "alertPoll must check alertCursor.current === null"
    assert cursor_assign is not None and cursor_check < cursor_assign.start(), (
        "alertCursor.current === null must be checked before updating alertCursor.current"
    )
    assert "knownAlerts.current.set(" in poll, "alertPoll must record initial alert IDs in knownAlerts"

    loop_start = poll.find("for (")
    assert loop_start != -1, "alertPoll must iterate over page.items"
    schedule_match = re.search(r"([^\n]*schedule\(alert\)[^\n]*)", poll[loop_start:])
    assert schedule_match, "alertPoll should still schedule genuinely new alerts after the first poll"
    for_to_schedule = poll[loop_start : loop_start + schedule_match.start()]
    schedule_line = schedule_match.group(1).strip()
    has_early_skip = bool(re.search(r"\b(?:continue|return)\b", for_to_schedule))
    bare_old_schedule = schedule_line == "if (!before && !alert.seen && !alert.resolved) schedule(alert);"
    assert has_early_skip or not bare_old_schedule, (
        "alertPoll must suppress schedule(alert) on the first poll"
    )


# ---- D2: Frontend contract (NotifyProvider.tsx, Toasts.tsx)

def test_notify_provider_close_toast_and_close_all_mark_alert_toasts_seen():
    """D2: closeToast calls markAlertSeen for toast.type === 'alert', and closeAllToasts marks waiting/shown alert toasts seen."""
    src = NOTIFY_PROVIDER.read_text()

    assert re.search(r"import\s*\{[^}]*\bmarkAlertSeen\b[^}]*\}\s*from\s*'\./model'", src), (
        "NotifyProvider.tsx must import markAlertSeen from ./model"
    )
    assert "markAlertSeen(" in src, "NotifyProvider.tsx must call markAlertSeen"
    assert re.search(r"\.type\s*===\s*'alert'", src), (
        "NotifyProvider.tsx must check toast.type === 'alert' before calling markAlertSeen"
    )

    close_one = _handler_body(src, "closeToast")
    close_all = _handler_body(src, "closeAllToasts")

    def references_alert_seen(body: str) -> bool:
        if "markAlertSeen(" in body:
            return True
        for fn in re.findall(r"\b([A-Za-z_]\w*)\(", body):
            if fn in {"setToasts", "filter", "forEach", "map", "some"}:
                continue
            decl = re.search(rf"(?:function {fn}\b|const {fn}\s*=)", src)
            if decl and "markAlertSeen(" in _extract_statement(src, decl.end()):
                return True
        return False

    assert references_alert_seen(close_one), "closeToast must call markAlertSeen (directly or via helper) for alert toasts"
    assert references_alert_seen(close_all), "closeAllToasts must mark waiting/shown alert toasts seen via markAlertSeen"
    assert "setToasts([])" in close_all or ("setToasts(" in close_all and "[]" in close_all), (
        "closeAllToasts must still clear all toasts"
    )


def test_toasts_auto_dismiss_and_open_alert_skip_marking_seen():
    """D2: Toasts.tsx auto-dismiss timer and openAlert click path pass { seen: false } (or skip marking seen)."""
    src = TOASTS_TSX.read_text()
    card_match = re.search(r"function ToastCard\b", src)
    assert card_match, "ToastCard not found in Toasts.tsx"
    toast_card = src[card_match.start() :]

    timeout_match = re.search(r"setTimeout\s*\(", toast_card)
    assert timeout_match, "auto-dismiss setTimeout not found in ToastCard"
    timeout_cb = _extract_statement(toast_card, timeout_match.end())
    if "closeToast(" in timeout_cb:
        assert re.search(
            r"closeToast\([^;{}]*,\s*\{[^}]*\bseen\s*:\s*(?:false|!narrow)\b[^}]*\}\s*\)",
            timeout_cb,
        ), "phone auto-dismiss timer must pass { seen: false } to closeToast so alerts stay unseen in the bell"

    open_match = re.search(r"\bopen\s*=\s*(?=\([^)]*\)\s*=>\s*\{[^}]*openAlert\()", toast_card, re.DOTALL)
    assert open_match, "alert open handler calling openAlert(...) not found in ToastCard"
    open_body = _extract_statement(toast_card, open_match.end())
    assert "openAlert(" in open_body
    if "closeToast(" in open_body:
        assert re.search(
            r"closeToast\([^;{}]*,\s*\{[^}]*\bseen\s*:\s*false\b[^}]*\}\s*\)",
            open_body,
        ), "openAlert click path must pass { seen: false } to closeToast so it does not double-POST /seen"

    close_btn = next(
        (
            m.group(0)
            for m in re.finditer(
                r'<Button\b(?:\{(?:[^{}]|\{[^{}]*\})*\}|"[^"]*"|\'[^\']*\'|[^>])*?/?>',
                toast_card,
            )
            if 'aria-label="Close notification"' in m.group(0)
        ),
        None,
    )
    assert close_btn, "manual close button not found in ToastCard"
    close_onclick_match = re.search(r"\bonClick=\{", close_btn)
    assert close_onclick_match, "manual close button onClick not found in ToastCard"
    close_onclick = _extract_statement(close_btn, close_onclick_match.end() - 1)
    assert "closeToast(" in close_onclick and "seen: false" not in close_onclick, (
        "manual close button should call closeToast without { seen: false } so closing marks alert seen"
    )


# ---- D3: Docs

def test_docs_remove_toasts_come_back_from_roadmap():
    """D3: docs/roadmap.md no longer lists 'Bug: toasts come back'."""
    roadmap_doc = (REPO / "docs" / "roadmap.md").read_text()
    assert "Bug: toasts come back" not in roadmap_doc
