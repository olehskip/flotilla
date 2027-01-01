"""Quiet Git commands and pushes, urllib merge requests: G1 to G6 of specs/git-quiet.md, through real repositories and serve."""

import time
from pathlib import Path

import pytest

from board_fixtures import at
from ctl_fixtures import now_ts, result
from flotilla.lifecycle.git_work import commands, git_context, observe_candidate
from night_helpers import events_of
from test_session_git_work import (
    REMOTE,
    T0,
    activity,
    append,
    boot,
    chat,
    git,
    gitlab,
    repository,
    run,
    tool,
    transcript,
    work,
)


def quiet_commit(repo, message, when):
    """Commit with a fixed committer date, quietly, and return the full hash of HEAD."""
    git(repo, "commit", "-q", "--allow-empty", "-m", message, committer_date=when)
    return git(repo, "rev-parse", "HEAD").strip()


def timed(tool_id, command, output, start, end, cwd=None, failed=False):
    """A paired shell call whose start and result times bound its run."""
    call = tool(tool_id, command, cwd=cwd, ts=start)
    outcome = result(end, tool_id, output, failed)
    return call, outcome


def projection_of(record, *keys):
    """The named public fields of one record."""
    return {key: record[key] for key in keys}


def pushed_before(tmp_path):
    """A repository whose remote already holds its first commit, pushed before any tool window opens.

    The second commit is returned unpushed. The sleep keeps the first push's reflog second out of later windows.
    """
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-q", str(remote))
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", str(remote))
    first = quiet_commit(repo, "Pushed before", at(T0, 1))
    git(repo, "push", "-q", "origin", "main")
    time.sleep(2)
    second = quiet_commit(repo, "Pushed in the window", at(T0, 1))
    return repo, remote, first, second


def repo_paths(value):
    """Repository paths and string keys in git_context's operations, ignoring the command words."""
    if isinstance(value, Path):
        return {str(value)}
    if isinstance(value, dict):
        found = set()
        for key, item in value.items():
            if isinstance(key, (str, Path)):
                found.add(str(key))
            found |= repo_paths(item)
        return found
    if isinstance(value, (list, tuple, set)):
        found = set()
        for item in value:
            found |= repo_paths(item)
        return found
    return set()


# ---- G1: the candidate test


@pytest.mark.parametrize("command", [
    "git commit -q -m 'Quiet change' -- notes.txt",
    "git push -q -u origin main 2>&1 | tail -3",
])
@pytest.mark.parametrize("output", ["", "done\n"])
def test_quiet_commit_or_push_with_plain_output_is_a_candidate(command, output):
    """G1: a shell call that runs git commit or git push is a Git candidate with output that has no Git completion line."""
    assert observe_candidate("Bash", {"command": command}, output)


def test_read_only_git_call_with_plain_output_is_not_a_candidate():
    """G1: other candidates stay as today, so a read-only git log with plain output is not a candidate."""
    assert not observe_candidate("Bash", {"command": "git log --oneline -1"}, "")


# ---- G2: literal ~ and the serve user's home


@pytest.mark.parametrize("command, resolved", [
    ("cd ~/widget && git commit -q -m 'Home'", "widget"),
    ("cd ~ && git commit -q -m 'Home'", ""),
    ("git -C ~/widget commit -q -m 'Home'", "widget"),
    ("git -C ~ commit -q -m 'Home'", ""),
])
def test_literal_tilde_resolves_to_the_serve_user_home(tmp_path, monkeypatch, command, resolved):
    """G2: a literal cd ~, cd ~/x, git -C ~ and git -C ~/x resolve ~ to the home directory, and no ~ stays in a path."""
    home = tmp_path / "home"
    (home / "widget").mkdir(parents=True)
    session = tmp_path / "session"
    session.mkdir()
    monkeypatch.setenv("HOME", str(home))
    operations, _ = git_context(commands(command), session)
    expected = home / resolved if resolved else home
    found = repo_paths(operations)
    assert str(expected) in found
    assert not any("~" in path for path in found)


@pytest.mark.parametrize("command", [
    "cd ~otheruser/widget && git commit -q -m 'Other'",
    "git -C ~otheruser/widget commit -q -m 'Other'",
])
def test_other_user_form_stays_unresolved(tmp_path, monkeypatch, command):
    """G2: a ~user form is not resolved to the serve user's home, and its literal ~otheruser stays in the path."""
    home = tmp_path / "home"
    home.mkdir()
    session = tmp_path / "session"
    session.mkdir()
    monkeypatch.setenv("HOME", str(home))
    operations, _ = git_context(commands(command), session)
    found = repo_paths(operations)
    assert any("~otheruser" in path for path in found)
    assert not any(path.startswith(str(home)) for path in found)


def test_variable_home_form_does_not_resolve_to_home(tmp_path, monkeypatch):
    """G2: a $HOME form is not resolved to the serve user's home, so no path starts with the home directory."""
    home = tmp_path / "home"
    home.mkdir()
    session = tmp_path / "session"
    session.mkdir()
    monkeypatch.setenv("HOME", str(home))
    operations, _ = git_context(commands("cd $HOME/widget && git commit -q -m 'Variable'"), session)
    found = repo_paths(operations)
    assert not any(path.startswith(str(home)) for path in found)


def test_cd_home_repository_is_recorded_from_the_serve_home(flotilla, tmp_path):
    """G2 and G3: cd ~/widget in serve's home resolves to that repository, and its quiet commit is found by reflog."""
    flotilla.user_home.mkdir(parents=True, exist_ok=True)
    widget = repository(flotilla.user_home)
    session = tmp_path / "session"
    session.mkdir()
    inside = quiet_commit(widget, "Home repository change", at(T0, 12))
    append(transcript(flotilla), *timed(
        "home", "cd ~/widget && git commit -q -m 'Home repository change'", "", at(T0, 10), at(T0, 15),
    ))
    boot(flotilla, session)
    [row] = work(flotilla)["commits"]
    assert projection_of(row, "hash", "message") == {"hash": inside, "message": "Home repository change"}


# ---- G3: commits by reflog


def test_quiet_commit_is_found_only_inside_the_tool_run(flotilla, tmp_path):
    """G3: a git commit -q is recorded from the reflog when its time is inside the run, and commits just outside are not."""
    repo = repository(tmp_path)
    quiet_commit(repo, "Before the run", at(T0, 9))
    inside = quiet_commit(repo, "Inside the run", at(T0, 12))
    quiet_commit(repo, "After the run", at(T0, 30))
    append(transcript(flotilla), *timed(
        "quiet", "git commit -q -m 'Inside the run'", "", at(T0, 10), at(T0, 15),
    ))
    boot(flotilla, repo)
    rows = work(flotilla)["commits"]
    assert [(row["hash"], row["branch"], row["message"]) for row in rows] == [
        (inside, "main", "Inside the run"),
    ]


def test_reflog_commit_names_the_branch_and_the_subject_of_its_message(flotilla, tmp_path):
    """G3: the record's branch is the branch whose reflog holds the commit, its hash is full, and its message is the subject."""
    repo = repository(tmp_path)
    quiet_commit(repo, "Main base", at(T0, 1))
    git(repo, "checkout", "-q", "-b", "feature")
    feature = quiet_commit(repo, "Feature change\n\nWith a body line", at(T0, 12))
    append(transcript(flotilla), *timed(
        "quiet", "git commit -q -m 'Feature change'", "", at(T0, 10), at(T0, 15),
    ))
    boot(flotilla, repo)
    [row] = work(flotilla)["commits"]
    assert projection_of(row, "branch", "hash", "message") == {
        "branch": "feature", "hash": feature, "message": "Feature change",
    }
    assert len(row["hash"]) == 40


def test_each_quiet_commit_is_recorded_once_per_hash(flotilla, tmp_path):
    """G3: two quiet commit calls over the same window record each commit once, not once per call."""
    repo = repository(tmp_path)
    first = quiet_commit(repo, "First in run", at(T0, 11))
    second = quiet_commit(repo, "Second in run", at(T0, 13))
    append(
        transcript(flotilla),
        *timed("one", "git commit -q -m 'First in run'", "", at(T0, 10), at(T0, 15)),
        *timed("two", "git commit -q -m 'Second in run'", "", at(T0, 10), at(T0, 15)),
    )
    boot(flotilla, repo)
    assert sorted(row["hash"] for row in work(flotilla)["commits"]) == sorted([first, second])


def test_commit_confirmed_by_output_is_not_added_again_from_reflog(flotilla, tmp_path):
    """G3: a commit whose output already confirmed it, and which also sits in the reflog, is recorded once."""
    repo = repository(tmp_path)
    loud = git(repo, "commit", "--allow-empty", "-m", "Reported change", committer_date=at(T0, 12))
    commit_hash = git(repo, "rev-parse", "HEAD").strip()
    append(transcript(flotilla), *timed(
        "loud", "git commit -m 'Reported change'", loud, at(T0, 10), at(T0, 15),
    ))
    boot(flotilla, repo)
    [row] = work(flotilla)["commits"]
    assert row["hash"] == commit_hash
    assert len(activity(chat(flotilla), "loud")) == 1


def test_tool_without_start_or_result_time_adds_no_reflog_commit(flotilla, tmp_path):
    """G3: a tool with no start or result time adds no commit from the reflog, though a commit sits in the reflog."""
    repo = repository(tmp_path)
    quiet_commit(repo, "Untimed change", at(T0, 12))
    call, outcome = timed("untimed", "git commit -q -m 'Untimed change'", "", at(T0, 10), at(T0, 15))
    call.pop("timestamp")
    outcome.pop("timestamp")
    append(transcript(flotilla), call, outcome)
    boot(flotilla, repo)
    assert work(flotilla)["commits"] == []


# ---- G4: pushes by reflog


def test_quiet_push_piped_to_tail_is_found_by_reflog(flotilla, tmp_path):
    """G4: git push -q with output piped to tail, and no push lines, is recorded from the remote-tracking reflog."""
    repo, _, first, second = pushed_before(tmp_path)
    started = now_ts()
    git(repo, "push", "-q", "origin", "main", committer_date=started)
    command = "git push -q -u origin main 2>&1 | tail -3"
    append(transcript(flotilla), *timed("quiet-push", command, "", started, at(started, 60)))
    boot(flotilla, repo)
    [row] = work(flotilla)["pushes"]
    assert projection_of(row, "tool_id", "remote", "branch") == {
        "tool_id": "quiet-push", "remote": "origin", "branch": "main",
    }
    hashes = [item["hash"] for item in row["commits"]]
    assert second in hashes and first not in hashes
    [entry] = activity(chat(flotilla), "quiet-push")
    assert entry["kind"] == "push" and entry["id"] == row["id"]


def test_output_confirmed_push_is_not_duplicated_by_its_reflog_entry(flotilla, tmp_path):
    """G4: a push whose output already reports the update, and whose reflog entry is also in the window, gives one push record."""
    repo, remote, first, second = pushed_before(tmp_path)
    started = now_ts()
    git(repo, "push", "origin", "main", committer_date=started)
    output =f"To {remote}\n   {first[:7]}..{second[:7]}  main -> main\n"
    append(transcript(flotilla), *timed("loud-push", "git push origin main", output, started, at(started, 60)))
    boot(flotilla, repo)
    assert [(row["tool_id"], row["branch"]) for row in work(flotilla)["pushes"]] == [("loud-push", "main")]


@pytest.mark.parametrize("flag", ["--dry-run", "-n"])
def test_dry_run_push_gives_no_push_record(flotilla, tmp_path, flag):
    """G4: a dry-run push is not a push, so a remote-tracking reflog entry in its window adds nothing."""
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", REMOTE)
    tip = quiet_commit(repo, "Dry run tip", at(T0, 2))
    git(
        repo, "update-ref", "--create-reflog", "-m", "update by push",
        "refs/remotes/origin/main", tip, committer_date=at(T0, 12),
    )
    append(transcript(flotilla), *timed(
        "dry", f"git push {flag} origin main", "", at(T0, 10), at(T0, 15),
    ))
    boot(flotilla, repo)
    assert work(flotilla)["pushes"] == []


# ---- G5: urllib merge requests


SCRIPT = """python3 - <<'EOF'
import json, os, urllib.request
IMPORT
url = f"{os.environ['GITLAB_URL']}/api/v4/projects/group%2Fnested%2Fwidget/merge_requests"
body = json.dumps({"source_branch": "b", "target_branch": "main", "title": "Scripted"}).encode()
CALL
print(reply["iid"], reply["web_url"])
EOF"""


def script(imports, call):
    """A Python heredoc that calls the merge requests endpoint through urllib."""
    return SCRIPT.replace("IMPORT", imports).replace("CALL", call)


CREATE = {
    "request": ("", "reply = json.load(urllib.request.urlopen(urllib.request.Request(url, data=body)))"),
    "Request": ("from urllib.request import Request, urlopen",
                "reply = json.load(urlopen(Request(url, data=body)))"),
    "urlopen": ("from urllib.request import urlopen", "reply = json.load(urlopen(url, data=body))"),
}

READS = {
    "without_data": ("", "reply = json.load(urllib.request.urlopen(urllib.request.Request(url)))"),
    "put": ("", "reply = json.load(urllib.request.urlopen(urllib.request.Request(url, data=body, method='PUT')))"),
}


@pytest.mark.parametrize("name", list(CREATE))
def test_urllib_request_with_data_creates_merge_request(flotilla, tmp_path, name):
    """G5: a urllib Request or urlopen with data= to the merge requests endpoint is a merge request create."""
    with gitlab() as (origin, _):
        created = f"{origin}/group/nested/widget/-/merge_requests/13"
        imports, call = CREATE[name]
        append(transcript(flotilla), *run("scripted", script(imports, call), f"13 {created}\n"))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        [entry] = activity(chat(flotilla), "scripted")
        assert projection_of(entry, "kind", "number", "url") == {
            "kind": "merge_request", "number": 13, "url": created,
        }


@pytest.mark.parametrize("name", list(READS))
def test_urllib_call_without_data_or_with_other_method_records_nothing(flotilla, tmp_path, name):
    """G5: a urllib call without data= and without method="POST" is a read, and a call with another method is not a create."""
    with gitlab() as (origin, _):
        created = f"{origin}/group/nested/widget/-/merge_requests/13"
        imports, call = READS[name]
        append(transcript(flotilla), *run("read", script(imports, call), f"13 {created}\n"))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        assert activity(chat(flotilla), "read") == []
        assert work(flotilla)["merge_requests"] == []


# ---- G6: same event and fields


def test_reflog_record_uses_the_same_activity_event_and_fields_as_an_output_record(flotilla, tmp_path):
    """G6: a reflog-confirmed commit is a git_activity event with the same card fields as an output-confirmed one."""
    repo = repository(tmp_path)
    loud = git(repo, "commit", "--allow-empty", "-m", "Loud shape", committer_date=at(T0, 3))
    quiet = quiet_commit(repo, "Quiet shape", at(T0, 13))
    append(
        transcript(flotilla),
        *timed("loud", "git commit -m 'Loud shape'", loud, at(T0, 2), at(T0, 4)),
        *timed("quiet", "git commit -q -m 'Quiet shape'", "", at(T0, 12), at(T0, 14)),
    )
    boot(flotilla, repo)
    page = chat(flotilla)
    [loud_entry] = activity(page, "loud")
    [quiet_entry] = activity(page, "quiet")
    assert loud_entry["kind"] == quiet_entry["kind"] == "commit"
    assert set(loud_entry) == set(quiet_entry)
    assert projection_of(quiet_entry, "branch", "hash", "message") == {
        "branch": "main", "hash": quiet, "message": "Quiet shape",
    }
    assert len(events_of(flotilla, "git_activity")) == 2


# ---- G3, two tools in one session: overlapping quiet commits


def test_overlapping_quiet_commits_each_record_only_its_own_message(flotilla, tmp_path):
    """G3: two quiet commits in one repository whose tool windows overlap are each recorded only by the tool whose -m matches, once per hash."""
    repo = repository(tmp_path)
    one = quiet_commit(repo, "Overlap one", at(T0, 11))
    two = quiet_commit(repo, "Overlap two", at(T0, 13))
    append(
        transcript(flotilla),
        *timed("one", "git commit -q -m 'Overlap one'", "", at(T0, 10), at(T0, 16)),
        *timed("two", "git commit -q -m 'Overlap two'", "", at(T0, 12), at(T0, 18)),
    )
    boot(flotilla, repo)
    page = chat(flotilla)
    assert [entry["hash"] for entry in activity(page, "one")] == [one]
    assert [entry["hash"] for entry in activity(page, "two")] == [two]
    hashes = [row["hash"] for row in work(flotilla)["commits"]]
    assert sorted(hashes) == sorted([one, two])


def test_commit_reported_by_output_is_not_recorded_again_by_an_overlapping_quiet_tool(flotilla, tmp_path):
    """G3: a commit that one tool's output reports is not recorded again by a quiet tool whose window overlaps it."""
    repo = repository(tmp_path)
    loud = git(repo, "commit", "--allow-empty", "-m", "Loud overlap", committer_date=at(T0, 12))
    loud_hash = git(repo, "rev-parse", "HEAD").strip()
    quiet = quiet_commit(repo, "Quiet overlap", at(T0, 14))
    append(
        transcript(flotilla),
        *timed("loud", "git commit -m 'Loud overlap'", loud, at(T0, 10), at(T0, 16)),
        *timed("quiet", "git commit -q -m 'Quiet overlap'", "", at(T0, 11), at(T0, 18)),
    )
    boot(flotilla, repo)
    page = chat(flotilla)
    assert [entry["hash"] for entry in activity(page, "loud")] == [loud_hash]
    assert [entry["hash"] for entry in activity(page, "quiet")] == [quiet]
    hashes = [row["hash"] for row in work(flotilla)["commits"]]
    assert sorted(hashes) == sorted([loud_hash, quiet])


# ---- G4: quiet pushes name their branch


def branch_commit(repo, branch, message, when):
    """Commit on one branch with a fixed committer date, leave main checked out, and return the full hash."""
    git(repo, "checkout", "-q", branch)
    tip = quiet_commit(repo, message, when)
    git(repo, "checkout", "-q", "main")
    return tip


def feature_pushed_before(tmp_path):
    """A remote holding main and feature before any tool window opens; returns the repo, the remote path and the feature base."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-q", str(remote))
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", str(remote))
    quiet_commit(repo, "Main base", at(T0, 1))
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "-b", "feature")
    base = quiet_commit(repo, "Feature base", at(T0, 1))
    git(repo, "push", "-q", "origin", "feature")
    git(repo, "checkout", "-q", "main")
    return repo, remote, base


def test_quiet_push_records_only_the_branch_it_names(flotilla, tmp_path):
    """G4: a quiet push of feature is not recorded from the reflog of main, which someone else pushes in the same window."""
    repo, _, _ = feature_pushed_before(tmp_path)
    started = now_ts()
    tip = branch_commit(repo, "feature", "Feature second", started)
    git(repo, "push", "-q", "origin", "feature", committer_date=started)
    branch_commit(repo, "main", "Main from elsewhere", started)
    git(repo, "push", "-q", "origin", "main", committer_date=started)
    append(transcript(flotilla), *timed("quiet-push", "git push -q origin feature", "", started, at(started, 60)))
    boot(flotilla, repo)
    rows = work(flotilla)["pushes"]
    assert [(row["tool_id"], row["branch"]) for row in rows] == [("quiet-push", "feature")]
    assert tip in [item["hash"] for item in rows[0]["commits"]]


def test_push_already_recorded_by_another_tool_is_not_recorded_again(flotilla, tmp_path):
    """G4: a push that another tool's output reports is not recorded again by a quiet push of the same tip in an overlapping window."""
    repo, remote, base = feature_pushed_before(tmp_path)
    started = now_ts()
    tip = branch_commit(repo, "feature", "Feature second", started)
    git(repo, "push", "-q", "origin", "feature", committer_date=started)
    output = f"To {remote}\n   {base[:7]}..{tip[:7]}  feature -> feature\n"
    append(
        transcript(flotilla),
        *timed("loud-push", "git push origin feature", output, started, at(started, 60)),
        *timed("quiet-push", "git push -q origin feature", "", started, at(started, 60)),
    )
    boot(flotilla, repo)
    assert [(row["tool_id"], row["branch"]) for row in work(flotilla)["pushes"]] == [("loud-push", "feature")]


def test_same_commit_pushed_quietly_to_two_remotes_gives_two_push_records(flotilla, tmp_path):
    """G4: the same commit pushed quietly to origin and to backup, in two tools with their own windows, gives one push record per remote."""
    origin = tmp_path / "origin.git"
    backup = tmp_path / "backup.git"
    git(tmp_path, "init", "--bare", "-q", str(origin))
    git(tmp_path, "init", "--bare", "-q", str(backup))
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "remote", "add", "backup", str(backup))
    tip = quiet_commit(repo, "Shared change", at(T0, 1))
    started = now_ts()
    git(repo, "push", "-q", "origin", "main", committer_date=at(started, 5))
    git(repo, "push", "-q", "backup", "main", committer_date=at(started, 35))
    append(
        transcript(flotilla),
        *timed("to-origin", "git push -q origin main", "", started, at(started, 20)),
        *timed("to-backup", "git push -q backup main", "", at(started, 30), at(started, 60)),
    )
    boot(flotilla, repo)
    rows = work(flotilla)["pushes"]
    assert sorted((row["tool_id"], row["remote"], row["branch"]) for row in rows) == [
        ("to-backup", "backup", "main"),
        ("to-origin", "origin", "main"),
    ]
    for row in rows:
        assert tip in [item["hash"] for item in row["commits"]]


# ---- G5: urllib merge requests, more shapes


MIXED = """python3 - <<'EOF'
import json, os, urllib.request
listing = urllib.request.urlopen(f"{os.environ['GITLAB_URL']}/api/v4/projects/x/merge_requests")
for item in json.load(listing):
    print(item["web_url"])
body = json.dumps({"text": "Merged"}).encode()
urllib.request.urlopen(urllib.request.Request("https://hooks.slack.com/x", body, {"Content-Type": "application/json"}))
EOF"""


def test_script_that_gets_merge_requests_and_posts_elsewhere_records_nothing(flotilla, tmp_path):
    """G5: a script that GETs the merge requests endpoint and POSTs data to another URL in the same run records no merge request."""
    with gitlab() as (origin, fake):
        listed = f"{origin}/group/nested/widget/-/merge_requests/21"
        append(transcript(flotilla), *run("mixed", MIXED, f"{listed}\n"))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        assert activity(chat(flotilla), "mixed") == []
        assert work(flotilla)["merge_requests"] == []
        assert fake["requests"] == []


def test_urllib_request_with_positional_data_creates_merge_request(flotilla, tmp_path):
    """G5: urllib.request.Request(url, body, headers), with the merge requests create endpoint and the data passed positionally, records the merge request."""
    with gitlab() as (origin, _):
        created = f"{origin}/group/nested/widget/-/merge_requests/22"
        call = ("reply = json.load(urllib.request.urlopen(urllib.request.Request(url, body, "
                "{'Content-Type': 'application/json'})))")
        append(transcript(flotilla), *run("positional", script("", call), f"22 {created}\n"))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        [entry] = activity(chat(flotilla), "positional")
        assert projection_of(entry, "kind", "number", "url") == {
            "kind": "merge_request", "number": 22, "url": created,
        }


HELPER = """python3 - <<'EOF'
import json, os, urllib.request
BASE = f"{os.environ['GITLAB_URL']}/api/v4"
def api(method, path, data=None):
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(BASE + path, data=body, method=method,
                                     headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request))
pid = "group%2Fnested%2Fwidget"
mr = api("POST", f"/projects/{pid}/merge_requests", {"source_branch": "b", "target_branch": "main", "title": "Helper"})
print(mr["web_url"])
EOF"""


def test_urllib_helper_called_as_post_creates_merge_request(flotilla, tmp_path):
    """G5: a urllib helper whose Request sends data and a method variable, called as api("POST", merge requests path, data), records the merge request it prints."""
    with gitlab() as (origin, _):
        created = f"{origin}/group/nested/widget/-/merge_requests/23"
        append(transcript(flotilla), *run("helper", HELPER, f"{created}\n"))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        [entry] = activity(chat(flotilla), "helper")
        assert projection_of(entry, "kind", "url") == {"kind": "merge_request", "url": created}


# ---- G2: the attached -C form


def test_attached_dash_c_form_does_not_resolve_tilde_to_home(tmp_path, monkeypatch):
    """G2: git -C~/widget (attached form) does not resolve ~ to the serve user's home, so no path is home/widget or starts with home."""
    home = tmp_path / "home"
    (home / "widget").mkdir(parents=True)
    session = tmp_path / "session"
    session.mkdir()
    monkeypatch.setenv("HOME", str(home))
    operations, _ = git_context(commands("git -C~/widget commit -q -m x"), session)
    found = repo_paths(operations)
    assert str(home / "widget") not in found
    assert not any(path.startswith(str(home)) for path in found)
