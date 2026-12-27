"""Session Git observations through real scratch serve, local repositories and a fake GitLab."""

import json
import os
import shlex
import shutil
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from board_fixtures import at, tool_use
from conftest import needs_screen, wait_for
from ctl_fixtures import assistant, now_ts, result
from night_helpers import events_of, seed_events
from sdk_fixtures import sdk, sdk_new  # noqa: F401

T0 = "2026-11-19T12:00:00.000Z"
SESSION = "git-fixture"
SID = "6504c455-36d9-42bf-ab2f-8eb25c5eef04"
TOKEN = "test-gitlab-token"
REMOTE = "https://git.example.invalid/group/widget.git"
EMPTY = {"commits": [], "pushes": [], "merge_requests": []}


def git(repo, *args, committer_date=T0):
    """Run Git in a disposable repository with fixed commit metadata."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(repo.parent),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": T0,
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_DATE": committer_date,
        },
        check=True, capture_output=True, text=True, timeout=5,
    ).stdout


def repository(parent, name="widget"):
    """Create an isolated repository with no remotes or side effects outside the test."""
    repo = parent / name
    repo.mkdir()
    git(repo, "init", "-b", "main")
    return repo


def commit(repo, message):
    """Return the full hash and actual Git completion output for a local commit."""
    output = git(repo, "commit", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip(), output


def append(path, *records):
    """Append normalized transcript records for the scratch session."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as transcript:
        for record in records:
            transcript.write(json.dumps(record) + "\n")


def tool(tool_id, command, when=1, cwd=None, ts=None):
    """Build a normalized shell tool use with optional working directory."""
    inputs = {"command": command}
    if cwd is not None:
        inputs["cwd"] = str(cwd)
    return assistant(ts or at(T0, when), f"msg-{tool_id}", [tool_use(tool_id, "Bash", inputs)])


def run(tool_id, command, output, when=1, cwd=None, failed=False):
    """Record a paired tool call and its outcome, without executing the command text."""
    return tool(tool_id, command, when, cwd), result(at(T0, when + 1), tool_id, output, failed)


def transcript(flotilla, sid=SID, agent=None):
    """Locate a fixture's Claude-format main or subagent transcript."""
    project = flotilla.claude_home / "projects" / "x"
    if agent:
        return project / sid / "subagents" / f"agent-{agent}.jsonl"
    return project / f"{sid}.jsonl"


def boot(flotilla, repo, **env):
    """Load a stopped fixture session and start an isolated serve."""
    seed_events(flotilla, [{
        "ts": T0, "type": "session_new", "name": SESSION, "agent": "claude",
        "screen": f"flotilla_{SESSION}", "dir": str(repo), "session_id": SID,
        "id": "41185110-23c5-4586-a5db-76baa53a8040", "role": "worker",
        "repo": None, "branch": None,
    }])
    flotilla.start_server(GITLAB_TOKEN=env.get("GITLAB_TOKEN", ""),
                          GITLAB_URL=env.get("GITLAB_URL", ""))


def work(flotilla, name=SESSION):
    """Read Git work using the public API."""
    return flotilla.get_json(f"/api/sessions/{name}/git")


def chat(flotilla, name=SESSION, *, after=None, agent=None):
    """Read chat from the public route, optionally for a subagent or cursor."""
    path = f"/api/sessions/{name}"
    if agent:
        path += f"/subagents/{agent}"
    path += "/chat"
    if after is not None:
        path += f"?after={after}"
    return flotilla.get_json(path)


def projection(record, *keys):
    """Compare public data fields while leaving the generated identity free."""
    return {key: record[key] for key in keys}


def activity(page, tool_id):
    """Return the Git activity attached to the one tool with this ID."""
    items = [item for item in page["items"] if item.get("id") == tool_id]
    assert len(items) == 1, page
    return items[0].get("git_activity", [])


def test_commit_arrives_with_incremental_chat_result(flotilla, tmp_path):
    """D1: the first completed tool poll includes the confirmed commit and its stable identity."""
    repo = repository(tmp_path)
    path = transcript(flotilla)
    boot(flotilla, repo)
    started = now_ts()
    append(path, tool("commit-direct", "git commit --allow-empty -m 'First change'", ts=started))
    initial = chat(flotilla)
    assert activity(initial, "commit-direct") == []
    [open_tool] = [item for item in initial["items"] if item.get("id") == "commit-direct"]
    assert open_tool["result"] is None

    commit_hash, output = commit(repo, "First change")
    append(path, result(at(started, 1), "commit-direct", output))
    updated = chat(flotilla, after=initial["cursor"])
    activities = activity(updated, "commit-direct")
    assert [entry["kind"] for entry in activities] == ["commit"]
    [entry] = activities
    [row] = work(flotilla)["commits"]
    keys = ("id", "kind", "repo", "branch", "hash", "message", "ts", "tool_id", "agent_id")
    assert projection(row, *keys) == projection(entry, *keys)
    assert projection(row, "branch", "hash", "message", "tool_id", "agent_id", "pushed") == {
        "branch": "main", "hash": commit_hash, "message": "First change",
        "tool_id": "commit-direct", "agent_id": None, "pushed": False,
    }
    assert row["repo"] and str(tmp_path) not in row["repo"]
    assert row["id"] and datetime.fromisoformat(row["ts"]).utcoffset() is not None


def test_script_commit_from_subagent_uses_recorded_directory(flotilla, tmp_path):
    """D1: a subagent's script output belongs to its session and appears in that subagent's chat."""
    repo = repository(tmp_path)
    other = repository(tmp_path, "session-root")
    commit_hash, output = commit(repo, "From a script")
    append(transcript(flotilla), assistant(T0, "own", [{"type": "text", "text": "Working"}]))
    append(transcript(flotilla, agent="abc12"), *run("script", "./make-change.sh", output, cwd=repo))
    boot(flotilla, other)
    [row] = work(flotilla)["commits"]
    [entry] = activity(chat(flotilla, agent="abc12"), "script")
    assert projection(row, "id", "agent_id", "hash", "message") == {
        "id": entry["id"], "agent_id": "abc12", "hash": commit_hash, "message": "From a script",
    }
    assert row["id"] not in json.dumps(chat(flotilla))


def test_git_dash_c_finds_confirmed_commit_and_sorts_newest_first(flotilla, tmp_path):
    """D1 and D4: an explicit git -C selects the repository and newer commits come first."""
    base = repository(tmp_path, "base")
    repo = repository(tmp_path, "other repo")
    old, first = commit(repo, "Older change")
    new, second = commit(repo, "Newer change")
    command = f"git -C {shlex.quote(str(repo))} commit --allow-empty"
    append(transcript(flotilla), *run("first", command, first), *run("second", command, second, when=3))
    boot(flotilla, base)
    assert [(row["hash"], row["message"]) for row in work(flotilla)["commits"]] == [
        (new, "Newer change"), (old, "Older change"),
    ]


def test_push_reports_only_commits_between_the_reported_tips(flotilla, tmp_path):
    """D2 and D5: a push update confirms its range and marks the included local commit pushed."""
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", REMOTE)
    old, old_output = commit(repo, "Old tip")
    new, new_output = commit(repo, "Release change")
    push = f"To {REMOTE}\n   {old[:7]}..{new[:7]}  main -> release\n"
    up_to_date = "Everything up-to-date\n"
    append(transcript(flotilla), *run("old", "git commit -m 'Old tip'", old_output),
           *run("new", "git commit -m 'Release change'", new_output, when=3),
           *run("update", "git push origin main:release", push, when=5),
           *run("same", "git push origin main:release", up_to_date, when=7))
    boot(flotilla, repo)
    data = work(flotilla)
    assert [(item["hash"], item["pushed"]) for item in data["commits"]] == [(new, True), (old, False)]
    [row] = data["pushes"]
    assert projection(row, "tool_id", "remote", "branch", "commits") == {
        "tool_id": "update", "remote": "origin", "branch": "release",
        "commits": [{"hash": new, "message": "Release change"}],
    }
    page = chat(flotilla)
    assert activity(page, "same") == []
    [entry] = activity(page, "update")
    assert entry["id"] == row["id"]


def test_codex_shell_wrapped_push_selects_explicit_git_directory(flotilla, tmp_path):
    """D8: a normalized Codex shell wrapper preserves the explicit repository for a push."""
    base = repository(tmp_path, "base")
    repo = repository(tmp_path, "release repo")
    git(repo, "remote", "add", "origin", REMOTE)
    old, _ = commit(repo, "Old tip")
    new, _ = commit(repo, "Wrapped release")
    command = f"git -C {shlex.quote(str(repo))} push origin main:release"
    wrapped = f"/bin/bash -lc {shlex.quote(command)}"
    output = f"To {REMOTE}\n   {old[:7]}..{new[:7]}  main -> release\n"
    append(transcript(flotilla), *run("wrapped", wrapped, output, cwd=base))
    boot(flotilla, base)

    [row] = work(flotilla)["pushes"]
    assert projection(row, "tool_id", "remote", "branch", "commits") == {
        "tool_id": "wrapped",
        "remote": "origin",
        "branch": "release",
        "commits": [{"hash": new, "message": "Wrapped release"}],
    }
    [entry] = activity(chat(flotilla), "wrapped")
    assert entry["id"] == row["id"]


def test_partially_failed_porcelain_push_keeps_only_accepted_branch(flotilla, tmp_path):
    """D2: a failed ref does not suppress an explicitly accepted ref in the same porcelain push."""
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", REMOTE)
    previous, previous_output = commit(repo, "First carried change")
    tip, _ = commit(repo, "Accepted tip")
    git(repo, "branch", "accepted", tip)
    git(repo, "branch", "rejected", tip)
    git(
        repo, "update-ref", "--create-reflog", "-m", "update by push",
        "refs/remotes/origin/accepted", tip, committer_date=at(T0, 3),
    )
    push = (
        f"To {REMOTE}\n"
        "*\trefs/heads/accepted:refs/heads/accepted\t[new branch]\n"
        "!\trefs/heads/rejected:refs/heads/rejected\t[remote rejected] (hook declined)\n"
        "Done\n"
    )
    append(transcript(flotilla), *run("previous", "git commit -m 'First carried change'", previous_output),
           *run("partial", "git push --porcelain origin accepted rejected", push, when=3, failed=True))
    boot(flotilla, repo)
    [row] = work(flotilla)["pushes"]
    assert projection(row, "remote", "branch", "tool_id") == {
        "remote": "origin", "branch": "accepted", "tool_id": "partial",
    }
    assert {item["hash"]: item["message"] for item in row["commits"]} == {
        tip: "Accepted tip", previous: "First carried change",
    }
    assert [entry["id"] for entry in activity(chat(flotilla), "partial")] == [row["id"]]


def test_historical_new_branch_does_not_infer_tip_from_advanced_refs(flotilla, tmp_path):
    """D2: without evidence at push time, retained branch activity has no carried commits."""
    repo = repository(tmp_path)
    git(repo, "remote", "add", "origin", REMOTE)
    commit(repo, "Earlier change")
    later, _ = commit(repo, "Later change")
    git(
        repo, "update-ref", "--create-reflog", "-m", "update by push",
        "refs/remotes/origin/main", later, committer_date=at(T0, 60),
    )
    output = f"To {REMOTE}\n * [new branch]      main -> main\n"
    append(transcript(flotilla), *run("historical", "git push origin main", output))
    boot(flotilla, repo)
    expected = {"remote": "origin", "branch": "main", "commits": []}
    assert [projection(row, *expected) for row in work(flotilla)["pushes"]] == [expected]
    cards = activity(chat(flotilla), "historical")
    assert [projection(card, *expected) for card in cards] == [expected]


def test_remote_tracking_branch_marks_commit_pushed_and_missing_repo_keeps_it(flotilla, tmp_path):
    """D5 and D7: a remote tracking ref proves Pushed and a persisted row survives repo removal and restart."""
    repo = repository(tmp_path)
    commit_hash, output = commit(repo, "Retain this commit")
    append(transcript(flotilla), *run("retain", "git commit -m 'Retain this commit'", output))
    boot(flotilla, repo)
    [record] = work(flotilla)["commits"]
    assert record["pushed"] is False
    git(repo, "update-ref", "refs/remotes/origin/main", commit_hash)
    [record] = work(flotilla)["commits"]
    assert record["pushed"] is True
    assert len(events_of(flotilla, "git_activity")) == 1

    flotilla.stop_server()
    shutil.rmtree(repo)
    flotilla.start_server(GITLAB_TOKEN="", GITLAB_URL="")
    [reloaded] = work(flotilla)["commits"]
    assert projection(reloaded, "id", "hash", "message", "branch") == projection(
        record, "id", "hash", "message", "branch"
    )
    [entry] = activity(chat(flotilla), "retain")
    assert entry["id"] == record["id"]
    assert len(events_of(flotilla, "git_activity")) == 1


def test_empty_git_work(flotilla, tmp_path):
    """D4: a known session without Git operations returns three empty lists."""
    boot(flotilla, tmp_path)
    assert work(flotilla) == EMPTY


def test_unknown_session_git_is_404(flotilla, tmp_path):
    """D4: an unknown session returns HTTP 404."""
    boot(flotilla, tmp_path)
    assert flotilla.http("/api/sessions/unknown/git")[0] == 404


def test_non_git_and_unconfirmed_commit_output_are_ignored(flotilla, tmp_path):
    """D8: read-only, unrelated, failed and unconfirmed outputs cannot create Git rows or execute text."""
    repo = repository(tmp_path)
    existing, output = commit(repo, "Already exists")
    side_effect = tmp_path / "forbidden-recorded-command"
    append(transcript(flotilla),
           *run("read", "git log --format=oneline -1", f"{existing} Already exists\n"),
           *run("unrelated", f"touch {shlex.quote(str(side_effect))}", ""),
           *run("unknown", "git commit -m wrong", "[main 0123456789ab] wrong\n"),
           *run("failed", "git commit -m 'Already exists'", output, failed=True))
    boot(flotilla, repo)
    page = chat(flotilla)
    assert [activity(page, key) for key in ("read", "unrelated", "unknown", "failed")] == [[], [], [], []]
    assert work(flotilla) == EMPTY
    assert not side_effect.exists()
    assert events_of(flotilla, "git_activity") == []


def test_cat_of_real_commit_output_does_not_record_commit(flotilla, tmp_path):
    """D8: a read-only command displaying Git's old commit summary adds no activity."""
    repo = repository(tmp_path)
    _, output = commit(repo, "Earlier commit")
    (repo / "saved-output.txt").write_text(output)
    command = "cat saved-output.txt"
    append(transcript(flotilla), *run("read-report", command, output))
    boot(flotilla, repo)
    assert activity(chat(flotilla), "read-report") == []
    assert work(flotilla) == EMPTY
    assert events_of(flotilla, "git_activity") == []


@contextmanager
def gitlab():
    """Run one local fake GitLab API that records request method, path and token."""
    state = {"requests": [], "code": 200, "data": {}, "truncate": False}

    class Handler(BaseHTTPRequestHandler):
        """Serve the currently configured GitLab response."""

        def do_GET(self):
            """Record the request and write the fixture response as JSON."""
            state["requests"].append((self.command, self.path, self.headers.get("PRIVATE-TOKEN")))
            content = json.dumps(state["data"]).encode()
            self.send_response(state["code"])
            self.send_header("Content-Type", "application/json")
            if state["truncate"]:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"10\r\nshort")
                self.close_connection = True
                return
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            """Keep test HTTP chatter out of pytest output."""

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        driver = threading.Thread(target=server.serve_forever, daemon=True)
        driver.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", state
        finally:
            server.shutdown()
            driver.join(5)


def test_merge_request_cli_and_post_but_not_get_or_failed_create(flotilla, tmp_path):
    """D3: CLI and POST create records are added, while GET and failed POST records are ignored."""
    with gitlab() as (origin, fake):
        cli_url = f"{origin}/group/nested/widget/-/merge_requests/12"
        api_url = f"{origin}/api/v4/projects/group%2Fnested%2Fwidget/merge_requests"
        created_url = f"{origin}/group/nested/widget/-/merge_requests/13"
        data = {"iid": 13, "title": "Create via JSON", "state": "opened", "web_url": created_url}
        body = json.dumps(data)
        post = f"curl --request POST '{api_url}'"
        append(transcript(flotilla),
               *run("cli", "glab mr create --fill", f"Creating merge request\n{cli_url}\n"),
               *run("post", post, body, when=3),
               *run("get", f"curl '{api_url}'", body, when=5),
               *run("failure", post, body, when=7, failed=True))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        page = chat(flotilla)
        assert fake["requests"] == []
        assert [entry["kind"] for entry in activity(page, "cli")] == ["merge_request"]
        assert [entry["kind"] for entry in activity(page, "post")] == ["merge_request"]
        [cli] = activity(page, "cli")
        [created] = activity(page, "post")
        assert activity(page, "get") == []
        assert activity(page, "failure") == []
        assert projection(cli, "kind", "project", "number", "url", "title") == {
            "kind": "merge_request", "project": "group/nested/widget", "number": 12,
            "url": cli_url, "title": None,
        }
        assert cli["state"] in ("open", "opened")
        assert projection(created, "number", "url", "title") == {
            "number": 13, "url": created_url, "title": "Create via JSON",
        }
        rows = work(flotilla)["merge_requests"]
        assert [r["number"] for r in rows] == [13, 12]
        assert [r["live_unavailable"] for r in rows] == [True, True]
        assert fake["requests"] == []



def test_post_to_an_api_url_built_from_a_shell_variable_creates_merge_request(flotilla, tmp_path):
    """D3: a create POST whose URL starts with a shell variable ($GITLAB_URL, ${GITLAB_URL}), as gitlab.md writes it, is
    recorded; a PUT that edits the merge request through the same kind of URL is not."""
    with gitlab() as (origin, fake):
        first = f"{origin}/group/nested/widget/-/merge_requests/14"
        second = f"{origin}/group/nested/widget/-/merge_requests/15"
        plain = (
            'set -a; source ~/gitlab.env; set +a; P=group%2Fnested%2Fwidget; curl -s -X POST '
            '-H "PRIVATE-TOKEN: $GITLAB_TOKEN" "$GITLAB_URL/api/v4/projects/$P/merge_requests" '
            '--data-urlencode "source_branch=b" --data-urlencode "target_branch=main" '
            '| python3 -c "import json,sys; print(json.load(sys.stdin)[\'web_url\'])"'
        )
        braced = (
            'curl -s --request POST "${GITLAB_URL}/api/v4/projects/group%2Fnested%2Fwidget/merge_requests" '
            '--data-urlencode "title=Second"'
        )
        edit = (
            'curl -s -X PUT "$GITLAB_URL/api/v4/projects/$P/merge_requests/14" --data-urlencode "title=New title"'
        )
        append(transcript(flotilla),
               *run("plain", plain, f"{first}\n"),
               *run("braced", braced, json.dumps({"iid": 15, "title": "Second", "state": "opened", "web_url": second}), when=3),
               *run("edit", edit, json.dumps({"iid": 14, "title": "New title", "state": "opened", "web_url": first}), when=5))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        page = chat(flotilla)
        assert [projection(e, "kind", "number", "url") for e in activity(page, "plain")] == [
            {"kind": "merge_request", "number": 14, "url": first}
        ]
        assert [projection(e, "kind", "number", "title") for e in activity(page, "braced")] == [
            {"kind": "merge_request", "number": 15, "title": "Second"}
        ]
        assert activity(page, "edit") == []
        assert [r["number"] for r in work(flotilla)["merge_requests"]] == [15, 14]


def test_merge_request_call_inside_a_heredoc_body_is_not_a_command(flotilla, tmp_path):
    """D3: text in a here-document body is data for a program, not a command: a curl create POST written there (a test
    fixture, a script being saved) does not record a merge request, even when the output shows a merge request URL; a
    real create after the heredoc still does."""
    with gitlab() as (origin, fake):
        shown = f"{origin}/group/nested/widget/-/merge_requests/16"
        real = f"{origin}/group/nested/widget/-/merge_requests/17"
        heredoc = (
            "cd /tmp && cat > open_mr.sh <<'EOF'\n"
            "curl -s -X POST \"$GITLAB_URL/api/v4/projects/$P/merge_requests\" --data-urlencode title=x\n"
            "EOF\n"
            "cat <<-END > notes.txt\n"
            "\tgit push origin main\n"
            "\tEND\n"
            "uv run pytest tests/x.py"
        )
        after = (
            "cat > /tmp/body.json <<'EOF'\n{\"title\": \"T\"}\nEOF\n"
            'curl -s -X POST "$GITLAB_URL/api/v4/projects/$P/merge_requests" --data @/tmp/body.json'
        )
        append(transcript(flotilla),
               *run("heredoc", heredoc, f"AssertionError: expected {shown}\n"),
               *run("after", after, json.dumps({"iid": 17, "title": "T", "state": "opened", "web_url": real}), when=3))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        page = chat(flotilla)
        assert activity(page, "heredoc") == []
        assert [projection(e, "kind", "number") for e in activity(page, "after")] == [
            {"kind": "merge_request", "number": 17}
        ]
        assert [r["number"] for r in work(flotilla)["merge_requests"]] == [17]


def test_post_approval_does_not_create_merge_request_activity(flotilla, tmp_path):
    """D3: POST to an existing merge request's approval endpoint adds no activity."""
    with gitlab() as (origin, fake):
        mr_url = f"{origin}/group/nested/widget/-/merge_requests/12"
        approve_url = (
            f"{origin}/api/v4/projects/group%2Fnested%2Fwidget/merge_requests/12/approve"
        )
        body = json.dumps(
            {"iid": 12, "title": "Already open", "state": "opened", "web_url": mr_url}
        )
        append(
            transcript(flotilla),
            *run("approval", f"curl --request POST '{approve_url}'", body),
        )
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        assert activity(chat(flotilla), "approval") == []
        assert work(flotilla)["merge_requests"] == []
        assert fake["requests"] == []


def test_glab_create_uses_literal_title_when_output_only_has_url(flotilla, tmp_path):
    """D3: glab supplies its literal title to the card and row when output only has a URL."""
    with gitlab() as (origin, fake):
        mr_url = f"{origin}/group/nested/widget/-/merge_requests/12"
        command = "glab mr create --title 'Title from command'"
        append(transcript(flotilla), *run("titled", command, f"{mr_url}\n"))
        boot(flotilla, tmp_path, GITLAB_URL=origin)
        expected = {"number": 12, "title": "Title from command", "url": mr_url}
        cards = activity(chat(flotilla), "titled")
        assert [projection(card, *expected) for card in cards] == [expected]
        rows = work(flotilla)["merge_requests"]
        assert [projection(row, *expected) for row in rows] == [expected]
        assert fake["requests"] == []


def test_gitlab_metadata_is_live_and_cached_on_failure(flotilla, tmp_path):
    """D6: Git tab reads the configured GitLab and preserves successful status on a failed refresh."""
    with gitlab() as (origin, fake), gitlab() as (other, untrusted):
        mr_url = f"{origin}/group/nested/widget/-/merge_requests/12"
        other_url = f"{other}/group/nested/widget/-/merge_requests/99"
        fake["data"] = {"iid": 12, "state": "merged", "title": "Merged title",
                        "web_url": mr_url, "head_pipeline": {"status": "success"}}
        append(transcript(flotilla),
               *run("foreign", "glab mr create --fill", other_url),
               *run("merged", "glab mr create --fill", mr_url, when=3))
        boot(flotilla, tmp_path, GITLAB_URL=origin, GITLAB_TOKEN=TOKEN)
        assert [entry["number"] for entry in activity(chat(flotilla), "merged")] == [12]
        assert fake["requests"] == []
        values = ("title", "state", "pipeline_status", "live_unavailable")
        live = next(row for row in work(flotilla)["merge_requests"] if row["number"] == 12)
        assert projection(live, *values) == {
            "title": "Merged title", "state": "merged", "pipeline_status": "success",
            "live_unavailable": False,
        }
        assert fake["requests"] == [
            ("GET", "/api/v4/projects/group%2Fnested%2Fwidget/merge_requests/12", TOKEN)
        ]
        assert untrusted["requests"] == []

        fake["code"] = 503
        fake["data"] = {"message": "fixture down"}

        def unavailable():
            """Read the row again once GitLab's failed refresh becomes visible."""
            record = next(row for row in work(flotilla)["merge_requests"] if row["number"] == 12)
            return record if record["live_unavailable"] else None

        stale = wait_for(unavailable, timeout=17, interval=0.5)
        assert stale and projection(stale, *values) == {
            **projection(live, *values), "live_unavailable": True,
        }
        assert len(fake["requests"]) >= 2
        assert untrusted["requests"] == []


def test_truncated_gitlab_reply_keeps_cached_merge_request(flotilla, tmp_path):
    """D6: a truncated chunk does not erase the last title, state, or pipeline."""
    with gitlab() as (origin, fake):
        mr_url = f"{origin}/group/widget/-/merge_requests/12"
        fake["data"] = {
            "iid": 12,
            "state": "merged",
            "title": "Title from GitLab",
            "web_url": mr_url,
            "head_pipeline": {"status": "success"},
        }
        append(transcript(flotilla), *run("merged", "glab mr create --fill", mr_url))
        boot(flotilla, tmp_path, GITLAB_URL=origin, GITLAB_TOKEN=TOKEN)
        expected = {
            "title": "Title from GitLab",
            "state": "merged",
            "pipeline_status": "success",
            "live_unavailable": False,
        }
        assert [
            projection(row, *expected) for row in work(flotilla)["merge_requests"]
        ] == [expected]

        fake["truncate"] = True

        def refresh():
            """Return the projected row once a request sees the truncated response."""
            [row] = work(flotilla)["merge_requests"]
            return projection(row, *expected) if row["live_unavailable"] else None

        assert wait_for(refresh, timeout=17, interval=0.5) == {
            **expected, "live_unavailable": True,
        }
        assert len(fake["requests"]) >= 2


def test_gitlab_mr_link_drops_credentials_and_missing_pipeline_is_null(flotilla, tmp_path):
    """D3 and D6: the public link omits URL secrets and a missing head pipeline stays null."""
    with gitlab() as (origin, fake):
        suffix = "/group/widget/-/merge_requests/14"
        clean = f"{origin}{suffix}"
        secret_url = origin.replace("http://", "http://fixture-user:fixture-password@") + suffix
        secret_url += "?private_token=DO_NOT_KEEP"
        fake["data"] = {"iid": 14, "web_url": clean, "title": "Open until reviewed", "state": "opened"}
        append(transcript(flotilla), *run("create", "glab mr create --fill", secret_url))
        boot(flotilla, tmp_path, GITLAB_URL=origin, GITLAB_TOKEN=TOKEN)
        [row] = work(flotilla)["merge_requests"]
        assert projection(row, "url", "pipeline_status", "live_unavailable") == {
            "url": clean, "pipeline_status": None, "live_unavailable": False,
        }
        [entry] = activity(chat(flotilla), "create")
        assert entry["url"] == clean
        assert "fixture-password" not in json.dumps(events_of(flotilla, "git_activity"))


@needs_screen
def test_git_work_survives_clear_and_rename_and_does_not_follow_reused_name(sdk, tmp_path):
    """D7: stable session ownership survives Safe compact and rename, but ends when forgotten."""
    repo = repository(tmp_path)
    commit_hash, output = commit(repo, "Stable across clear")
    sdk.start_server(GITLAB_TOKEN="", GITLAB_URL="")
    name, sid = sdk_new(sdk, "--dir", str(repo), name=SESSION)
    append(transcript(sdk, sid), *run("stable", "git commit -m 'Stable across clear'", output))
    [observed] = work(sdk, name)["commits"]
    assert observed["hash"] == commit_hash
    assert sdk.post_json(f"/api/sessions/{name}/clear", {})[0] == 200
    assert work(sdk, name)["commits"] == [observed]

    renamed = "renamed-git-fixture"
    assert sdk.post_json(f"/api/sessions/{name}/rename", {"name": renamed})[0] == 200
    assert work(sdk, renamed)["commits"] == [observed]
    assert sdk.http(f"/api/sessions/{name}/git")[0] == 404
    assert len(events_of(sdk, "git_activity")) == 1

    assert sdk.post_json(f"/api/sessions/{renamed}/stop", {})[0] == 200
    stopped = sdk.wait_session(renamed, {"running": False}, timeout=15)
    assert stopped and stopped["running"] is False
    assert wait_for(lambda: sdk.runner_pid(renamed) is None, timeout=10)
    assert sdk.post_json(f"/api/sessions/{renamed}/forget", {})[0] == 200
    sdk_new(sdk, "--dir", str(repo), name=renamed)
    assert work(sdk, renamed) == EMPTY
