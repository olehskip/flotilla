"""specs/flotilla-round2.md N: the name rule with `_` (N1)."""

from conftest import needs_screen, warm_serve
from ctl_fixtures import cli, events_of, new_idle, post, start

pytestmark = [needs_screen, warm_serve]

RULE = "name must be 1-48 lowercase letters, digits, - or _, starting with a letter or digit"
GOOD = ["w_1", "rematching_faiss_indexes", "rematching-dataset-workua-robatua"]


def bad_names(flotilla):
    """W_1, _x, -x, the empty name and a 49-character name (N1)."""
    return ["W_1", "_x", "-x", "", flotilla.name().ljust(49, "b")]


def started_line(flotilla, n):
    return f"started {n} (claude, SDK) in {flotilla.home}/sessions/{n}"


# ---- N1 accepted

def test_new_accepts_names_with_underscore(ctl):
    """N1: flotilla new w_1 and flotilla new rematching_faiss_indexes start their sessions."""
    start(ctl)
    for n in GOOD:
        r = cli(ctl, "new", n)
        assert (r.returncode, r.stdout.strip()) == (0, started_line(ctl, n)), r.stderr
        ctl.wait_fake(f"flotilla_{n}")
    b = ctl.wait_board(lambda b: all(n in b["sessions"] and b["sessions"][n]["running"] for n in GOOD))
    assert all(b["sessions"][n]["running"] for n in GOOD)


def test_post_sessions_accepts_names_with_underscore(ctl):
    """N1: POST /api/sessions starts rows named w_1 and rematching_faiss_indexes."""
    start(ctl)
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n} for n in GOOD]}, timeout=60)
    assert (status, [(r["name"], r["ok"], r.get("message")) for r in body]) == (
        200, [(n, True, started_line(ctl, n)) for n in GOOD]), body


def test_rename_accepts_names_with_underscore(ctl):
    """N1: flotilla rename <old> w_1 and POST /api/sessions/w_1/rename {"name": "rematching_faiss_indexes"} both rename."""
    start(ctl)
    old, _ = new_idle(ctl)
    r = cli(ctl, "rename", old, "w_1")
    assert r.returncode == 0, r.stderr
    b = ctl.wait_board(lambda b: "w_1" in b["sessions"])
    assert "w_1" in b["sessions"] and old not in b["sessions"], sorted(b["sessions"])
    status, body = post(ctl, "/api/sessions/w_1/rename", {"name": "rematching_faiss_indexes"})
    assert status == 200, body
    b = ctl.wait_board(lambda b: "rematching_faiss_indexes" in b["sessions"])
    assert "rematching_faiss_indexes" in b["sessions"] and "w_1" not in b["sessions"], sorted(b["sessions"])


# ---- N1 refused

def test_post_sessions_refuses_bad_names(ctl):
    """N1: POST /api/sessions refuses each bad name with {"ok": false, "detail": <the rule>} and starts nothing."""
    start(ctl)
    bad = bad_names(ctl)
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n} for n in bad]}, timeout=60)
    assert (status, body) == (200, [{"name": n, "ok": False, "detail": RULE} for n in bad])
    assert events_of(ctl, "session_new") == []


def test_rename_cli_refuses_bad_names(ctl):
    """N1: flotilla rename <old> <bad> prints refused: <the rule>, exit 2, for each bad name; nothing renamed."""
    start(ctl)
    old, _ = new_idle(ctl)
    got = {}
    for n in bad_names(ctl):
        r = cli(ctl, "rename", old, n)
        got[n] = (r.returncode, r.stderr.strip())
    assert got == {n: (2, f"refused: {RULE}") for n in got}
    assert events_of(ctl, "session_rename") == []
    assert old in ctl.board()["sessions"]


def test_rename_api_refuses_bad_names(ctl):
    """N1: POST /api/sessions/<old>/rename with each bad name answers 409 {"detail": <the rule>}; nothing renamed."""
    start(ctl)
    old, _ = new_idle(ctl)
    got = {n: post(ctl, f"/api/sessions/{old}/rename", {"name": n}) for n in bad_names(ctl)}
    assert got == {n: (409, {"detail": RULE}) for n in got}
    assert events_of(ctl, "session_rename") == []
