"""specs/flotilla-round2.md W1-W3 (workspaces) and K1-K2 (notes with checkboxes): the API, the log and the fold.

Sessions are seeded into the log before flotilla serve starts (no screens), each with its stable id (hood-night R2).
"""

import uuid

import pytest
from conftest import Flotilla, TS_RE, needs_screen
from ctl_fixtures import post, strip_ts
from inproc_fixtures import inproc  # noqa: F401
from night_helpers import events_of, minutes_ago, seed_events, shift


@pytest.fixture
def flotilla(inproc):
    return inproc


@pytest.fixture
def real_flotilla():
    f = Flotilla()
    try:
        yield f
    finally:
        f.cleanup()

pytestmark = needs_screen

WS_NAME_RULE = "name must be 1-64 characters"
TEXT_RULE = "text must be 1-2000 characters"


def session_new(ts, name, sid):
    return {"ts": ts, "type": "session_new", "id": sid, "name": name, "agent": "claude", "screen": f"flotilla_{name}",
            "dir": f"/tmp/nowhere/{name}", "session_id": None}


def seeded(flotilla, count=2, extra=()):
    """Seed count sessions (and extra events after them), start flotilla serve; return [(name, id)], the start ts."""
    t = minutes_ago(10)
    sessions = [(flotilla.name(), uuid.uuid4().hex) for _ in range(count)]
    seed_events(flotilla, [session_new(shift(t, i * 0.1), n, sid) for i, (n, sid) in enumerate(sessions)]
                + [e(t, sessions) for e in extra])
    flotilla.start_server()
    return sessions, t


def workspaces(flotilla, query=""):
    return flotilla.get_json(f"/api/workspaces{query}")


def ws(flotilla, wid, query=""):
    found = [w for w in workspaces(flotilla, query) if w["id"] == wid]
    return found[0] if found else None


def session(flotilla, name):
    return flotilla.board()["sessions"].get(name)


def make_ws(flotilla, name):
    status, body = post(flotilla, "/api/workspaces", {"name": name})
    assert status == 200, body
    return body["id"]


def make_note(flotilla, text, **target):
    status, body = post(flotilla, "/api/notes", {**target, "text": text})
    assert status == 200, body
    return body["id"]


def note_ids(notes):
    return [n["id"] for n in notes]


# ---- W1 create, update, delete

def test_create_workspaces_ids_in_log_order_and_logged(flotilla):
    """W1: POST /api/workspaces {"name"} replies 200 {"id": "w1"}, then "w2"; each logs {"type": "workspace", "id",
    "name"}."""
    seeded(flotilla, 0)
    assert post(flotilla, "/api/workspaces", {"name": "Parser work"}) == (200, {"id": "w1"})
    assert post(flotilla, "/api/workspaces", {"name": "Infra"}) == (200, {"id": "w2"})
    assert [strip_ts(e) for e in events_of(flotilla, "workspace")] == [
        {"type": "workspace", "id": "w1", "name": "Parser work"}, {"type": "workspace", "id": "w2", "name": "Infra"}]


def test_workspace_id_not_reused_after_delete(flotilla):
    """W1: ids follow log order: after w2 is deleted, the next workspace is w3."""
    seeded(flotilla, 0)
    make_ws(flotilla, "a")
    make_ws(flotilla, "b")
    assert post(flotilla, "/api/workspaces/w2/delete", {})[0] == 200
    assert post(flotilla, "/api/workspaces", {"name": "c"}) == (200, {"id": "w3"})


def test_workspace_name_length_refusals(flotilla):
    """W1: an empty, all-space or 65-character name gives 409 name must be 1-64 characters; 64 characters are fine."""
    seeded(flotilla, 0)
    got = {n: post(flotilla, "/api/workspaces", {"name": n}) for n in ["", "   ", "x" * 65]}
    assert got == {n: (409, {"detail": WS_NAME_RULE}) for n in got}
    assert post(flotilla, "/api/workspaces", {"name": "x" * 64}) == (200, {"id": "w1"})
    assert len(events_of(flotilla, "workspace")) == 1


def test_workspace_name_must_be_unique(flotilla):
    """W1: a second workspace named like an existing one, or a rename to it, gives 409 workspace <name> exists."""
    seeded(flotilla, 0)
    make_ws(flotilla, "Parser work")
    make_ws(flotilla, "Infra")
    assert post(flotilla, "/api/workspaces", {"name": "Parser work"}) == (409, {"detail": "workspace Parser work exists"})
    assert post(flotilla, "/api/workspaces/w2", {"name": "Parser work"}) == (
        409, {"detail": "workspace Parser work exists"})
    assert [w["name"] for w in workspaces(flotilla)] == ["Parser work", "Infra"]


def test_update_sessions_replies_workspace_and_logs_session_ids(flotilla):
    """W1/W2: POST /api/workspaces/<id> {"sessions": [names]} replies 200 with the workspace and logs
    workspace_update with the sessions' stable ids."""
    [(a, aid), (b, bid)], _ = seeded(flotilla)
    make_ws(flotilla, "Parser work")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a, b]}) == (
        200,
        {
            "id": "w1",
            "name": "Parser work",
            "sessions": [a, b],
            "notes": [],
            "facts": [],
            "starred_files": [],
        },
    )
    assert [strip_ts(e) for e in events_of(flotilla, "workspace_update")] == [
        {"type": "workspace_update", "id": "w1", "sessions": [aid, bid]}]


def test_update_name_only_logs_only_name(flotilla):
    """W1: a rename alone logs {"type": "workspace_update", "id", "name"} and keeps the session list."""
    [(a, _), _], _ = seeded(flotilla)
    make_ws(flotilla, "old")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a]})[0] == 200
    assert post(flotilla, "/api/workspaces/w1", {"name": "new"}) == (
        200,
        {
            "id": "w1",
            "name": "new",
            "sessions": [a],
            "notes": [],
            "facts": [],
            "starred_files": [],
        },
    )
    assert [strip_ts(e) for e in events_of(flotilla, "workspace_update")][-1] == {
        "type": "workspace_update", "id": "w1", "name": "new"}


def test_update_sets_full_session_list(flotilla):
    """W1: "sessions" replaces the whole list; [] empties it."""
    [(a, _), (b, _)], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a, b]})[0] == 200
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [b]})[1]["sessions"] == [b]
    assert post(flotilla, "/api/workspaces/w1", {"sessions": []})[1]["sessions"] == []
    assert ws(flotilla, "w1")["sessions"] == []


def test_update_unknown_session_refused(flotilla):
    """W1: a session list naming an unknown session gives 409 unknown session <name>; nothing changes."""
    [(a, _), _], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a, "nosuch"]}) == (
        409, {"detail": "unknown session nosuch"})
    assert ws(flotilla, "w1")["sessions"] == []
    assert events_of(flotilla, "workspace_update") == []


def test_update_bad_name_refused(flotilla):
    """W1: renaming a workspace to an empty or 65-character name gives 409 name must be 1-64 characters."""
    seeded(flotilla, 0)
    make_ws(flotilla, "x")
    got = {n: post(flotilla, "/api/workspaces/w1", {"name": n}) for n in [" ", "y" * 65]}
    assert got == {n: (409, {"detail": WS_NAME_RULE}) for n in got}
    assert ws(flotilla, "w1")["name"] == "x"


def test_unknown_workspace_id_is_404(flotilla):
    """W1: an unknown workspace id gives 404 on update and on delete."""
    seeded(flotilla, 0)
    assert (post(flotilla, "/api/workspaces/w9", {"name": "x"})[0],
            post(flotilla, "/api/workspaces/w9/delete", {})[0]) == (404, 404)


def test_delete_workspace(flotilla):
    """W1: POST /api/workspaces/<id>/delete replies 200, logs workspace_delete, and the workspace is gone from the
    list and from its sessions' workspaces."""
    [(a, _), _], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    make_ws(flotilla, "y")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a]})[0] == 200
    assert post(flotilla, "/api/workspaces/w1/delete", {})[0] == 200
    assert [strip_ts(e) for e in events_of(flotilla, "workspace_delete")] == [{"type": "workspace_delete", "id": "w1"}]
    assert [w["id"] for w in workspaces(flotilla)] == ["w2"]
    assert session(flotilla, a)["workspaces"] == []


# ---- W2 list, rename, forget, ?at=

def test_list_in_id_order_with_names_and_notes(flotilla):
    """W2: GET /api/workspaces lists [{"id", "name", "sessions", "notes"}] in id order."""
    [(a, _), (b, _)], _ = seeded(flotilla)
    make_ws(flotilla, "zeta")
    make_ws(flotilla, "alpha")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [b]})[0] == 200
    assert workspaces(flotilla) == [
        {"id": "w1", "name": "zeta", "sessions": [b], "notes": [], "facts": [], "starred_files": []},
        {"id": "w2", "name": "alpha", "sessions": [], "notes": [], "facts": [], "starred_files": []},
    ]


def test_session_rename_keeps_membership(flotilla):
    """W2/W3: a renamed session stays in its workspace, listed under its new name, and its board entry keeps it."""
    [(a, _), _], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a]})[0] == 200
    new_name = flotilla.name()
    assert post(flotilla, f"/api/sessions/{a}/rename", {"name": new_name})[0] == 200
    assert ws(flotilla, "w1")["sessions"] == [new_name]
    assert session(flotilla, new_name)["workspaces"] == ["w1"]


def test_forget_removes_session_from_every_workspace(flotilla):
    """W2: a forget removes the session from every workspace; the others stay."""
    [(a, _), (b, _)], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    make_ws(flotilla, "y")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a, b]})[0] == 200
    assert post(flotilla, "/api/workspaces/w2", {"sessions": [a]})[0] == 200
    assert post(flotilla, f"/api/sessions/{a}/forget")[0] == 200
    assert [(w["id"], w["sessions"]) for w in workspaces(flotilla)] == [("w1", [b]), ("w2", [])]



# ---- W3 board

def test_board_sessions_have_workspace_ids(flotilla):
    """W3: board sessions have "workspaces": the ids of the workspaces they are in ([] for none)."""
    [(a, _), (b, _)], _ = seeded(flotilla)
    assert session(flotilla, a)["workspaces"] == []
    make_ws(flotilla, "x")
    make_ws(flotilla, "y")
    assert post(flotilla, "/api/workspaces/w1", {"sessions": [a]})[0] == 200
    assert post(flotilla, "/api/workspaces/w2", {"sessions": [a, b]})[0] == 200
    b_ = flotilla.board()["sessions"]
    assert (sorted(b_[a]["workspaces"]), b_[b]["workspaces"]) == (["w1", "w2"], ["w2"])



# ---- K1 notes

def test_session_note_created_logged_and_on_board(flotilla):
    """K1/K2: POST /api/notes {"session", "text"} replies {"id": "n1"}, logs {"type": "note", "id", "session": <session
    id>, "text"}, and the board session has [{"id", "text", "done": false, "ts", "updated_ts": null, "done_ts": null}]
    with the note's log ts (K4 for the two null fields)."""
    [(a, aid), _], _ = seeded(flotilla)
    assert post(flotilla, "/api/notes", {"session": a, "text": "check the parser"}) == (200, {"id": "n1"})
    logged = events_of(flotilla, "note")
    assert [strip_ts(e) for e in logged] == [{"type": "note", "id": "n1", "session": aid, "text": "check the parser"}]
    notes = session(flotilla, a)["notes"]
    assert notes == [{"id": "n1", "text": "check the parser", "done": False, "ts": logged[0]["ts"],
                      "updated_ts": None, "done_ts": None}]
    assert TS_RE.match(notes[0]["ts"])


def test_workspace_note_created_and_listed(flotilla):
    """K1/W2: a note for a workspace logs {"type": "note", "id", "workspace", "text"} and is in the workspace's notes."""
    seeded(flotilla, 0)
    make_ws(flotilla, "x")
    assert post(flotilla, "/api/notes", {"workspace": "w1", "text": "- [ ] plan\n- [ ] do"}) == (200, {"id": "n1"})
    assert [strip_ts(e) for e in events_of(flotilla, "note")] == [
        {"type": "note", "id": "n1", "workspace": "w1", "text": "- [ ] plan\n- [ ] do"}]
    assert [(n["id"], n["text"], n["done"]) for n in ws(flotilla, "w1")["notes"]] == [("n1", "- [ ] plan\n- [ ] do", False)]


def test_note_ids_in_log_order_across_lists_and_appended(flotilla):
    """K1: note ids are n1, n2, ... in log order over all lists; a new note goes at the end of its list."""
    [(a, _), _], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    assert [make_note(flotilla, "one", session=a), make_note(flotilla, "two", workspace="w1"),
            make_note(flotilla, "three", session=a)] == ["n1", "n2", "n3"]
    assert (note_ids(session(flotilla, a)["notes"]), note_ids(ws(flotilla, "w1")["notes"])) == (["n1", "n3"], ["n2"])


def test_update_text_and_done(flotilla):
    """K1: POST /api/notes/<id> {"done": true} and {"text"} reply 200 with the note and log note_update with only the
    given fields."""
    [(a, _), _], _ = seeded(flotilla)
    make_note(flotilla, "one", session=a)
    status, body = post(flotilla, "/api/notes/n1", {"done": True})
    assert (status, {k: body.get(k) for k in ("id", "text", "done")}) == (200, {"id": "n1", "text": "one", "done": True})
    status, body = post(flotilla, "/api/notes/n1", {"text": "one, edited"})
    assert (status, {k: body.get(k) for k in ("id", "text", "done")}) == (
        200, {"id": "n1", "text": "one, edited", "done": True})
    assert [strip_ts(e) for e in events_of(flotilla, "note_update")] == [
        {"type": "note_update", "id": "n1", "done": True}, {"type": "note_update", "id": "n1", "text": "one, edited"}]
    assert [(n["text"], n["done"]) for n in session(flotilla, a)["notes"]] == [("one, edited", True)]


def test_before_moves_note_and_null_moves_to_end(flotilla):
    """K1: {"before": <note id>} moves the note before that note of its list; {"before": null} moves it to the end."""
    [(a, _), _], _ = seeded(flotilla)
    for t in ("one", "two", "three"):
        make_note(flotilla, t, session=a)
    assert post(flotilla, "/api/notes/n3", {"before": "n1"})[0] == 200
    assert note_ids(session(flotilla, a)["notes"]) == ["n3", "n1", "n2"]
    assert post(flotilla, "/api/notes/n3", {"before": None})[0] == 200
    assert note_ids(session(flotilla, a)["notes"]) == ["n1", "n2", "n3"]
    assert post(flotilla, "/api/notes/n1", {"before": "n3"})[0] == 200
    assert note_ids(session(flotilla, a)["notes"]) == ["n2", "n1", "n3"]
    assert [strip_ts(e) for e in events_of(flotilla, "note_update")] == [
        {"type": "note_update", "id": "n3", "before": "n1"}, {"type": "note_update", "id": "n3", "before": None},
        {"type": "note_update", "id": "n1", "before": "n3"}]


def test_before_in_workspace_list(flotilla):
    """K1: before also orders a workspace's notes."""
    seeded(flotilla, 0)
    make_ws(flotilla, "x")
    for t in ("one", "two"):
        make_note(flotilla, t, workspace="w1")
    assert post(flotilla, "/api/notes/n2", {"before": "n1"})[0] == 200
    assert note_ids(ws(flotilla, "w1")["notes"]) == ["n2", "n1"]


def test_before_note_of_another_list_refused(flotilla):
    """K1: before naming a note of another list gives 409 before must be a note of the same list; nothing moves."""
    [(a, _), (b, _)], _ = seeded(flotilla)
    make_ws(flotilla, "x")
    make_note(flotilla, "a1", session=a)
    make_note(flotilla, "b1", session=b)
    make_note(flotilla, "w1", workspace="w1")
    make_note(flotilla, "a2", session=a)
    refusal = (409, {"detail": "before must be a note of the same list"})
    assert (post(flotilla, "/api/notes/n4", {"before": "n2"}), post(flotilla, "/api/notes/n4", {"before": "n3"})) == (
        refusal, refusal)
    assert note_ids(session(flotilla, a)["notes"]) == ["n1", "n4"]
    assert events_of(flotilla, "note_update") == []


def test_note_text_refusals(flotilla):
    """K1: empty, all-space and 2001-character texts give 409 text must be 1-2000 characters, on create and on update;
    2000 characters are fine."""
    [(a, _), _], _ = seeded(flotilla)
    bad = ["", "  \n ", "x" * 2001]
    got = {t: post(flotilla, "/api/notes", {"session": a, "text": t}) for t in bad}
    assert got == {t: (409, {"detail": TEXT_RULE}) for t in bad}
    assert make_note(flotilla, "x" * 2000, session=a) == "n1"
    got = {t: post(flotilla, "/api/notes/n1", {"text": t}) for t in bad}
    assert got == {t: (409, {"detail": TEXT_RULE}) for t in bad}
    assert [n["text"] for n in session(flotilla, a)["notes"]] == ["x" * 2000]


def test_note_target_refusals(flotilla):
    """K1: no workspace or session gives 409 give workspace or session; an unknown session 409 unknown session <name>;
    an unknown workspace 404."""
    seeded(flotilla, 0)
    assert post(flotilla, "/api/notes", {"text": "x"}) == (409, {"detail": "give workspace or session"})
    assert post(flotilla, "/api/notes", {"session": "nosuch", "text": "x"}) == (409, {"detail": "unknown session nosuch"})
    assert post(flotilla, "/api/notes", {"workspace": "w9", "text": "x"})[0] == 404
    assert events_of(flotilla, "note") == []


def test_unknown_note_is_404(flotilla):
    """K1: an unknown note id gives 404 on update and on delete."""
    seeded(flotilla, 0)
    assert (post(flotilla, "/api/notes/n9", {"done": True})[0], post(flotilla, "/api/notes/n9/delete", {})[0]) == (404, 404)


def test_delete_note(flotilla):
    """K1: POST /api/notes/<id>/delete replies 200, logs note_delete, and the note leaves its list."""
    [(a, _), _], _ = seeded(flotilla)
    make_note(flotilla, "one", session=a)
    make_note(flotilla, "two", session=a)
    assert post(flotilla, "/api/notes/n1/delete", {})[0] == 200
    assert [strip_ts(e) for e in events_of(flotilla, "note_delete")] == [{"type": "note_delete", "id": "n1"}]
    assert note_ids(session(flotilla, a)["notes"]) == ["n2"]


# ---- K2 rename, forget, workspace delete, ?at=

def test_board_notes_default_empty(flotilla):
    """K2: a session without notes has "notes": []."""
    [(a, _), _], _ = seeded(flotilla)
    assert session(flotilla, a)["notes"] == []


def test_session_notes_follow_rename(flotilla):
    """K2: a session's notes follow it through a rename, and new notes go to it under the new name."""
    [(a, _), _], _ = seeded(flotilla)
    make_note(flotilla, "one", session=a)
    new_name = flotilla.name()
    assert post(flotilla, f"/api/sessions/{a}/rename", {"name": new_name})[0] == 200
    make_note(flotilla, "two", session=new_name)
    assert note_ids(session(flotilla, new_name)["notes"]) == ["n1", "n2"]


def test_forget_drops_session_notes_and_reused_name_starts_empty(real_flotilla):
    """K2: a forget drops the session's notes (they then give 404); a session reusing the name has none."""
    [(a, _), _], _ = seeded(real_flotilla)
    make_note(real_flotilla, "one", session=a)
    assert post(real_flotilla, f"/api/sessions/{a}/forget")[0] == 200
    assert post(real_flotilla, "/api/notes/n1", {"done": True})[0] == 404
    r = real_flotilla.cli("new", a)
    assert r.returncode == 0, r.stderr
    s = real_flotilla.wait_session(a, {"running": True})
    assert s["notes"] == [], s


def test_workspace_delete_drops_its_notes(flotilla):
    """K2: a workspace delete drops its notes: they give 404 afterwards."""
    seeded(flotilla, 0)
    make_ws(flotilla, "x")
    make_note(flotilla, "one", workspace="w1")
    assert post(flotilla, "/api/workspaces/w1/delete", {})[0] == 200
    assert post(flotilla, "/api/notes/n1", {"done": True})[0] == 404



# ---- K4 updated_ts and done_ts

def stamps(note):
    return note.get("updated_ts", "missing"), note.get("done_ts", "missing")


def last_update_ts(flotilla):
    return events_of(flotilla, "note_update")[-1]["ts"]


def test_session_note_updated_ts_and_done_ts_follow_updates(flotilla):
    """K4: a new note has updated_ts and done_ts null; updated_ts is the ts of the last note_update (edit, check, move,
    uncheck); done_ts is set by a check, null after an uncheck, set again by a later check; the reply and the board
    agree."""
    [(a, _), _], _ = seeded(flotilla)
    make_note(flotilla, "one", session=a)
    make_note(flotilla, "two", session=a)

    def board_note():
        return [n for n in session(flotilla, a)["notes"] if n["id"] == "n1"][0]
    assert stamps(board_note()) == (None, None)
    got = {}
    for step, body in [("edit", {"text": "one, edited"}), ("check", {"done": True}), ("move", {"before": None}),
                       ("uncheck", {"done": False}), ("check again", {"done": True})]:
        status, reply = post(flotilla, "/api/notes/n1", body)
        assert status == 200, (step, reply)
        got[step] = (stamps(reply), stamps(board_note()), last_update_ts(flotilla))
    edit, check, move, uncheck, again = (got[k][2] for k in ("edit", "check", "move", "uncheck", "check again"))
    want = {"edit": (edit, None), "check": (check, check), "move": (move, check), "uncheck": (uncheck, None),
            "check again": (again, again)}
    assert {k: v[0] for k, v in got.items()} == want
    assert {k: v[1] for k, v in got.items()} == want
    assert len({edit, check, move, uncheck, again}) == 5


def test_workspace_note_updated_ts_and_done_ts(flotilla):
    """K4: workspace notes carry updated_ts and done_ts the same way: null when new, set by a check, done_ts null after
    an uncheck."""
    seeded(flotilla, 0)
    make_ws(flotilla, "x")
    make_note(flotilla, "plan", workspace="w1")
    assert stamps(ws(flotilla, "w1")["notes"][0]) == (None, None)
    assert post(flotilla, "/api/notes/n1", {"done": True})[0] == 200
    check = last_update_ts(flotilla)
    assert stamps(ws(flotilla, "w1")["notes"][0]) == (check, check)
    assert post(flotilla, "/api/notes/n1", {"done": False})[0] == 200
    uncheck = last_update_ts(flotilla)
    assert stamps(ws(flotilla, "w1")["notes"][0]) == (uncheck, None)
