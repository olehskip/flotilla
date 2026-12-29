"""Integration tests for the native worktree contract against local Git and fake SDK drivers."""

import json
import os
import shlex
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from _server_fixtures import worktree_owner, commit, history as history, snapshot
import sdk_fixtures
from acp_fake import acp_dir, acp_op, install_acp_fake
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import cli, events_of, post, start
from mcp_fixtures import ToolError, connect, mcp_session, stable_id
from test_ctl_new import git, make_repo, value
from test_delegate import _delegate_acp_sid
from test_serve_socket_requests import ask as ask_serve_sock

sdk_env = sdk_fixtures.sdk

API = "/api/worktrees"
KEYS = ("path", "repo", "branch", "base")


def inventory(flotilla, *, conflicts=False):
    """Index the authenticated board inventory by canonical checkout path."""
    rows = flotilla.get_json(f"{API}?conflicts={str(conflicts).lower()}")["worktrees"]
    paths = {row["path"]: row for row in rows}
    assert len(paths) == len(rows), rows
    return paths


def launch(flotilla, name, **fields):
    """Start a Claude session through the board and return its fake and board row."""
    status, body = post(
        flotilla, "/api/sessions", {"sessions": [{"name": name, "driver": "claude", **fields}]}, timeout=30
    )
    assert status == 200 and body[0]["ok"] is True, (status, body)
    fake = flotilla.wait_fake(f"flotilla_{name}")
    row = flotilla.wait_session(name, {"running": True, "status": "idle"})
    assert row and row["status"] == "idle", row
    return fake, row


def worktree_env(env):
    """Select the environment reserved for the current managed checkout."""
    return {key: value for key, value in env.items() if key.startswith("FLOTILLA_WORKTREE_")}


def expected_env(row):
    """Build the four documented variables from a managed row."""
    return {f"FLOTILLA_WORKTREE_{key.upper()}": row[key] for key in KEYS}


def delete(flotilla, row_id, *, force=False, auth=True):
    """Submit a same-origin board removal request."""
    return flotilla.request(
        "DELETE", f"{API}/{row_id}?force={str(force).lower()}", headers={"Origin": flotilla.origin}, auth=auth
    )


def acp_tool(flotilla, sid, tool, /, **arguments):
    """Call the stdio MCP server exposed to the delegate driver."""
    response = acp_op(flotilla, sid, {"op": "call_mcp", "name": tool, "arguments": arguments})["call"]
    if "error" in response:
        return {"isError": True, **response["error"]}
    return response["result"]


def acp_value(result):
    """Decode a successful MCP tool result."""
    structured = result.get("structuredContent")
    if structured is not None:
        return structured["result"] if isinstance(structured, dict) and set(structured) == {"result"} else structured
    return json.loads("".join(item["text"] for item in result["content"] if item["type"] == "text"))


@needs_screen
def test_d1_d2_mcp_named_base_lock_duplicate_and_replay(sdk_env, history):
    """Create at a named tag and keep the same locked row after rename and restart."""
    repo, _, release, source = history
    name, _, tools = worktree_owner(sdk_env, repo)
    row = tools.call("worktree_create", name="alpha", base="release")
    path = sdk_env.home / "worktrees" / "alpha"
    assert row["path"] == str(path)
    assert row["repo"] == str(repo)
    assert row["branch"] == "flotilla/alpha"
    assert row["base"] == "release"
    assert row["base_commit"] == release
    assert row["owner_session_id"] == stable_id(sdk_env, name)
    assert git("rev-parse", "HEAD", cwd=path) == release
    assert git("rev-parse", "HEAD", cwd=repo) == source
    before = snapshot(repo)
    assert f"locked flotilla:{row['id']}" in before[0].splitlines()
    with pytest.raises(ToolError):
        tools.call("worktree_create", name="alpha")
    assert snapshot(repo) == before
    assert len(events_of(sdk_env, "worktree_created")) == 1
    assert tools.call("worktree_list", repo=str(path)) == [row]

    renamed = cli(sdk_env, "rename", name, "renamed")
    assert renamed.returncode == 0, renamed.stderr
    sdk_env.stop_server()
    start(sdk_env)
    replayed = inventory(sdk_env)[str(path)]
    assert {key: replayed[key] for key in row} == row
    assert (replayed["managed"], replayed["stale"]) == (True, False)
    assert len(events_of(sdk_env, "worktree_created")) == 1


@pytest.mark.parametrize("default", ["main", "remote", "head"])
@needs_screen
def test_d1_default_base_and_root_override(sdk_env, history, tmp_path, default):
    """Pick a local base in priority order and honor a configured worktree root."""
    repo, main, release, source = history
    if default != "main":
        git("branch", "-D", "main", cwd=repo)
    if default != "head":
        git("update-ref", "refs/remotes/origin/trunk", release, cwd=repo)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk", cwd=repo)
    root = tmp_path / "managed"
    _, _, tools = worktree_owner(sdk_env, repo, FLOTILLA_WORKTREES_DIR=str(root))
    row = tools.call("worktree_create", name="alpha")
    expected = {"main": main, "remote": release, "head": source}[default]
    assert row["base_commit"] == git("rev-parse", "HEAD", cwd=root / "alpha") == expected


@pytest.mark.parametrize("failure", ["checkout", "lock"])
@needs_screen
def test_d2_git_failure_rolls_back_git_and_registry(sdk_env, history, tmp_path, failure):
    """Roll back Git artifacts on checkout or lock failure."""
    repo, *_ = history
    real_git = shlex.quote(shutil.which("git"))
    shim = sdk_env.bin / "git"
    if failure == "checkout":
        hook = tmp_path / "hooks" / "post-checkout"
        hook_marker = tmp_path / "hook-ran"
        checkout_marker = tmp_path / "checkout-created"
        hook.parent.mkdir()
        hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(hook_marker))}\nexit 1\n")
        hook.chmod(0o755)
        git("config", "core.hooksPath", str(hook.parent), cwd=repo)
        shim.write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            "  *' worktree add '*)\n"
            f'    {real_git} "$@" || exit $?\n'
            f"    touch {shlex.quote(str(checkout_marker))}\n"
            "    echo 'test failure after Git created the checkout' >&2\n"
            "    exit 1 ;;\n"
            "esac\n"
            f'exec {real_git} "$@"\n'
        )
    else:
        shim.write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            "  *' worktree lock '*|*' worktree add '*--lock' '*) echo 'test lock failure' >&2; exit 1 ;;\n"
            "esac\n"
            f'exec {real_git} "$@"\n'
        )
    shim.chmod(0o755)
    _, _, tools = worktree_owner(sdk_env, repo)
    assert "worktree_create" in tools.tool_names()
    before = snapshot(repo)
    with pytest.raises(ToolError):
        tools.call("worktree_create", name="alpha")
    if failure == "checkout":
        assert not hook_marker.exists()
        assert checkout_marker.is_file()
    assert snapshot(repo) == before
    assert not (sdk_env.home / "worktrees" / "alpha").exists()
    assert tools.call("worktree_list") == []
    assert events_of(sdk_env, "worktree_created") == []


@needs_screen
def test_d3_board_launch_and_resume_use_managed_cwd_and_env(sdk_env, history, tmp_path):
    """Launch and resume in a managed worktree and clear inherited metadata elsewhere."""
    repo, _, release, _ = history
    start(sdk_env, **{f"FLOTILLA_WORKTREE_{key.upper()}": "stale" for key in KEYS})
    fake, session = launch(sdk_env, "alpha", repo=str(repo), base="release")
    row = session["worktree"]
    assert row["kind"] == "session"
    assert row["owner_session_id"] == stable_id(sdk_env, "alpha")
    assert fake["cwd"] == row["path"]
    assert worktree_env(fake["env"]) == expected_env(row)
    assert git("rev-parse", "HEAD", cwd=row["path"]) == release

    assert post(sdk_env, "/api/sessions/alpha/stop", timeout=30)[0] == 200
    assert sdk_env.wait_session("alpha", {"running": False})["running"] is False
    resumed = cli(sdk_env, "resume", "alpha")
    assert resumed.returncode == 0, resumed.stderr
    assert sdk_env.wait_session("alpha", {"running": True})["worktree"] == row
    resumed_fake = sdk_env.wait_fake("flotilla_alpha", not_pid=fake["pid"])
    assert resumed_fake["cwd"] == row["path"]
    assert worktree_env(resumed_fake["env"]) == expected_env(row)

    unmanaged, session = launch(sdk_env, "plain", dir=str(tmp_path))
    assert unmanaged["cwd"] == str(tmp_path)
    assert worktree_env(unmanaged["env"]) == {}
    assert session["worktree"] is None
    assert len(events_of(sdk_env, "worktree_created")) == 1


@needs_screen
def test_d4_children_select_repo_from_dir_and_keep_independent_checkouts(sdk_env, history, tmp_path):
    """Launch separate child checkouts using an explicit nested directory and the parent fallback."""
    repo, _, release, source = history
    other = tmp_path / "other"
    other.mkdir()
    git("init", "-qb", "main", cwd=other)
    other_release = commit(other, "other repo\n")
    git("tag", "release", cwd=other)
    subdir = other / "nested"
    subdir.mkdir()
    start(sdk_env)
    mcp_session(sdk_env, "parent", "--dir", str(repo))
    endpoint = "/api/sessions/parent/agents"
    parent_id = stable_id(sdk_env, "parent")

    for name, directory, source_repo, tip in [
        ("childone", subdir, other, other_release),
        ("childtwo", None, repo, release),
    ]:
        fields = {"dir": str(directory)} if directory else {}
        status, child = post(
            sdk_env, endpoint, {"name": name, "driver": "claude", "worktree": True, "base": "release", **fields}
        )
        assert status == 200, child
        fake = sdk_env.wait_fake(f"flotilla_{name}")
        row = inventory(sdk_env)[fake["cwd"]]
        assert (row["repo"], row["kind"], row["owner_session_id"], row["parent_session_id"]) == (
            str(source_repo),
            "child",
            child["id"],
            parent_id,
        )
        assert git("rev-parse", "HEAD", cwd=fake["cwd"]) == tip
        assert worktree_env(fake["env"]) == expected_env(row)

    status, body = post(sdk_env, endpoint, {"name": "plain", "driver": "claude", "dir": str(subdir), "worktree": False})
    assert status == 200, body
    assert sdk_env.wait_fake("flotilla_plain")["cwd"] == str(subdir)
    for fields in ({"base": "release"}, {"worktree": True, "dir": str(tmp_path)}):
        status, body = post(sdk_env, endpoint, {"name": "refused", **fields})
        assert status == 409, body
    assert len(events_of(sdk_env, "worktree_created")) == 2
    assert git("rev-parse", "HEAD", cwd=repo) == source


@needs_screen
def test_d5_delegate_checkout_identity_environment_and_followup(sdk_env, history):
    """Keep the same checkout in immediate, terminal and subsequent delegate turns."""
    repo, main, release, _ = history
    install_acp_fake(sdk_env)
    start(sdk_env)
    name, _, tools = mcp_session(sdk_env, "caller", "--dir", str(repo))
    owner = stable_id(sdk_env, name)
    for requested, tip, access in [(True, main, "full"), ("release", release, "read")]:
        result = tools.call(
            "delegate", prompt="inspect [hold]", driver="antigravity", worktree=requested, access=access
        )
        delegate_id = result["id"]
        row = result["worktree"]
        cwd = row["path"]
        assert result["cwd"] == cwd
        assert result["branch"] == row["branch"]
        assert (row["kind"], row["owner_session_id"], row["delegate_id"]) == ("delegate", owner, delegate_id)
        assert git("rev-parse", "HEAD", cwd=cwd) == tip
        acp_sid = _delegate_acp_sid(sdk_env, owner, delegate_id)
        driver_dir = acp_dir(sdk_env, acp_sid)
        assert (driver_dir / "cwd").read_text().strip() == cwd
        assert worktree_env(json.loads((driver_dir / "env.json").read_text())) == expected_env(row)
        who = acp_tool(sdk_env, acp_sid, "whoami")
        assert not who.get("isError"), who
        assert acp_value(who)["worktree"]["current"] == row
        if access == "read":
            listed = acp_tool(sdk_env, acp_sid, "worktree_list")
            assert not listed.get("isError"), listed
            assert row in acp_value(listed)
            denied = acp_tool(sdk_env, acp_sid, "worktree_create", name="read-denied")
            assert denied.get("isError") is True, denied
            assert not (sdk_env.home / "worktrees" / "read-denied").exists()
            inactive = tools.call("worktree_create", name="read-protected")
            denied_remove = acp_tool(sdk_env, acp_sid, "worktree_remove", path_or_branch=inactive["path"], force=True)
            assert denied_remove.get("isError") is True, denied_remove
            assert Path(inactive["path"]).is_dir()
            assert inactive in tools.call("worktree_list")
            tools.call("worktree_remove", path_or_branch=inactive["path"])
        acp_op(sdk_env, acp_sid, {"op": "release"})
        assert wait_for(
            lambda delegate_id=delegate_id: tools.call("delegate_result", id=delegate_id)["status"] == "done",
            timeout=20,
        )
        terminal = tools.call("delegate_result", id=delegate_id)
        text = f"[write_file:{Path(cwd) / 'delegate.txt'}]" if access == "full" else "continue"
        followup = tools.call("delegate_send", id=delegate_id, text=text, wait_seconds=15)
        for turn in (terminal, followup):
            assert (turn["status"], turn["worktree"], turn["cwd"], turn["branch"]) == ("done", row, cwd, row["branch"])
            assert turn["changed_files"] == turn["files_changed"]
        if access == "full":
            assert "delegate.txt" in followup["changed_files"]
    assert len({row["path"] for row in tools.call("worktree_list")}) == 2


@needs_screen
def test_d6_discovery_uses_current_repo_owner_and_isolation(sdk_env, history, tmp_path):
    """Expose visible active siblings by repository and keep outside-Git ownership."""
    repo, *_ = history
    start(sdk_env)
    _, viewer_fake, viewer = mcp_session(sdk_env, "viewer", "--dir", str(repo))
    own = viewer.call("worktree_create", name="owned")
    for name, isolated in [("visible", False), ("private", True)]:
        status, body = post(
            sdk_env,
            "/api/sessions/viewer/agents",
            {"name": name, "driver": "claude", "worktree": True, "isolated": isolated},
        )
        assert status == 200, body
        assert sdk_env.wait_session(name, {"running": True, "status": "idle"})["status"] == "idle"
    current = connect(sdk_env, "visible").call("whoami")["worktree"]["current"]
    assert current["owner_session_id"] == stable_id(sdk_env, "visible")
    assert viewer.call("whoami")["worktree"] == {"current": None, "owned": [own], "siblings": [current]}
    _, _, outsider = mcp_session(sdk_env, "outsider", "--dir", str(tmp_path))
    outside_owned = outsider.call("worktree_create", name="outside", repo=str(repo))
    assert outsider.call("whoami")["worktree"] == {"current": None, "owned": [outside_owned], "siblings": []}
    original_prefix = value(viewer_fake["argv"], "--append-system-prompt")
    assert original_prefix
    assert own["path"] not in original_prefix
    reloaded = cli(sdk_env, "reload", "viewer", "--yes")
    assert reloaded.returncode == 0, reloaded.stderr
    next_fake = sdk_env.wait_fake("flotilla_viewer", not_pid=viewer_fake["pid"])
    assert value(next_fake["argv"], "--append-system-prompt") == original_prefix


@needs_screen
def test_d7_guardrails_allow_child_but_protect_stopped_peer_through_symlink(sdk_env, history, tmp_path):
    """Apply managed ownership to both file and shell requests under a broad allowed root."""
    repo, *_ = history
    name, _, owner = worktree_owner(sdk_env, repo, FLOTILLA_WORKTREES_DIR=str(repo / "managed"))
    own = owner.call("worktree_create", name="own")
    launch(sdk_env, "peer", repo=str(repo), base="release")
    peer = sdk_env.board()["sessions"]["peer"]["worktree"]
    status, child = post(sdk_env, "/api/sessions/owner/agents", {"name": "child", "driver": "claude", "worktree": True})
    assert status == 200, child
    child_path = sdk_env.wait_fake("flotilla_child")["cwd"]
    assert post(sdk_env, "/api/sessions/peer/stop", timeout=30)[0] == 200
    assert sdk_env.wait_session("peer", {"running": False})["running"] is False
    link = tmp_path / "alias"
    link.symlink_to(peer["path"], target_is_directory=True)
    assert post(sdk_env, "/api/settings", {"guardrails": "observe"})[0] == 200

    for folder, cwd, action in [
        (own["path"], repo, "allow"),
        (child_path, repo, "allow"),
        (peer["path"], repo, "observe"),
        (link, repo, "observe"),
        (peer["path"], peer["path"], "observe"),
    ]:
        target = str(Path(folder) / "a.txt")
        for tool, tool_input in [
            ("Edit", {"file_path": target}),
            ("Bash", {"command": f"printf replacement > {shlex.quote(target)}"}),
        ]:
            req = {
                "op": "guardrail_check",
                "id": stable_id(sdk_env, name),
                "tool": tool,
                "input": tool_input,
                "cwd": str(cwd),
            }
            reply = ask_serve_sock(sdk_env, json.dumps(req).encode())
            assert reply["code"] == 0, reply
            decision = json.loads(reply["message"])
            assert decision["action"] == action, (target, tool, decision)
            if action == "observe":
                assert decision["rule"] == "cross_worktree_write", decision


@needs_screen
def test_d8_mcp_rejects_bad_schema_refs_and_paths(sdk_env, history, tmp_path):
    """Refuse invalid requests without registering a branch, checkout, lock or event."""
    repo, *_ = history
    _, _, tools = worktree_owner(sdk_env, repo)
    assert {"worktree_create", "worktree_list", "worktree_remove"} <= set(tools.tool_names())
    before = snapshot(repo)
    for arguments in [
        {"name": "../escape"},
        {"name": "alpha", "base": ""},
        {"name": "alpha", "base": "does-not-exist"},
        {"name": "alpha", "base": True},
        {"name": "alpha", "repo": str(tmp_path)},
    ]:
        with pytest.raises(ToolError):
            tools.call("worktree_create", **arguments)
        assert snapshot(repo) == before, arguments
    assert tools.call("worktree_list") == []
    assert events_of(sdk_env, "worktree_created") == []


@needs_screen
def test_d9_mcp_removal_protects_owner_activity_and_live_base(sdk_env, history):
    """Require ownership and merge safety, then retain the removed checkout's branch."""
    repo, *_ = history
    _, _, owner = worktree_owner(sdk_env, repo)
    _, _, peer = mcp_session(sdk_env, "peer", "--dir", str(repo))
    row = owner.call("worktree_create", name="alpha", base="main")
    launch(sdk_env, "current", repo=str(repo), base="main")
    current = connect(sdk_env, "current")
    active = current.call("whoami")["worktree"]["current"]
    for tools, target in [(peer, row["path"]), (owner, str(repo)), (current, active["path"])]:
        with pytest.raises(ToolError):
            tools.call("worktree_remove", path_or_branch=target, force=True)
    tip = commit(Path(row["path"]), "worktree-only\n")
    with pytest.raises(ToolError):
        owner.call("worktree_remove", path_or_branch=row["branch"])
    assert Path(row["path"]).is_dir()
    assert f"locked flotilla:{row['id']}" in git("worktree", "list", "--porcelain", cwd=repo)
    git("update-ref", "refs/heads/main", tip, cwd=repo)
    assert owner.call("worktree_remove", path_or_branch=row["branch"]) == {
        key: row[key] for key in ("id", "path", "branch")
    }
    assert git("rev-parse", row["branch"], cwd=repo) == tip
    assert not Path(row["path"]).exists()
    assert len(events_of(sdk_env, "worktree_removed")) == 1
    sdk_env.stop_server()
    start(sdk_env)
    assert row["path"] not in inventory(sdk_env)


@needs_screen
def test_d10_d11_inventory_reports_divergence_and_committed_conflicts(sdk_env, history, tmp_path):
    """Discover unique rows and report conflict results without changing Git or dirt."""
    repo, _, _, source = history
    external = tmp_path / "external"
    git("worktree", "add", "-qb", "external", str(external), "main", cwd=repo)
    name, _, owner = worktree_owner(sdk_env, repo)
    row = owner.call("worktree_create", name="alpha", base="main")
    path = Path(row["path"])
    commit(path, "managed edit\n")
    git("update-ref", "refs/heads/main", source, cwd=repo)
    (path / "a.txt").write_text("dirty tracked\n")
    (path / "new.txt").write_text("untracked\n")
    before = snapshot(repo)
    status_before = git("status", "--porcelain", cwd=path)
    rows = inventory(sdk_env)
    assert set(rows) == {str(repo), str(external), row["path"]}
    assert rows[str(external)]["managed"] is False
    assert [rows[str(external)][key] for key in ("base", "ahead", "behind", "merged", "merged_by")] == [
        "main",
        0,
        2,
        True,
        "ancestry",
    ]
    managed = rows[row["path"]]
    assert (managed["owner_session_id"], managed["managed"]) == (stable_id(sdk_env, name), True)
    assert [managed[key] for key in ("dirty_count", "ahead", "behind", "merged", "conflicts")] == [2, 1, 2, False, None]
    inspected = inventory(sdk_env, conflicts=True)[row["path"]]
    assert "main" in {pair["branch"] for pair in inspected["conflicts"]}
    assert snapshot(repo) == before
    assert git("status", "--porcelain", cwd=path) == status_before
    assert (path / "a.txt").read_text() == "dirty tracked\n"
    assert (path / "new.txt").read_text() == "untracked\n"

    clean = owner.call("worktree_create", name="clean", base="main")
    assert inventory(sdk_env, conflicts=True)[clean["path"]]["conflicts"] == []


@needs_screen
def test_d10_inventory_does_not_run_custom_clean_filter(sdk_env, tmp_path):
    """Keep inventory read-only when a modified tracked file selects a clean filter."""
    repo = make_repo(sdk_env)
    audit = repo / "clean-filter-ran"
    clean_filter = tmp_path / "clean-filter"
    clean_filter.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(audit))}\ncat\n")
    clean_filter.chmod(0o700)
    (repo / ".gitattributes").write_text("a.txt filter=audit\n")
    git("add", ".gitattributes", cwd=repo)
    git("commit", "-qm", "select local clean filter", cwd=repo)

    _, _, tools = worktree_owner(sdk_env, repo)
    managed = tools.call("worktree_create", name="alpha", base="main")
    tracked = Path(managed["path"]) / "a.txt"
    tracked.write_text("changed tracked contents\n")
    git("config", "filter.audit.clean", shlex.quote(str(clean_filter)), cwd=repo)
    assert not audit.exists()

    row = inventory(sdk_env)[managed["path"]]
    assert not audit.exists(), "Worktree inventory ran the repository's clean filter"
    assert row["dirty_count"] in (None, 1)
    assert tracked.read_text() == "changed tracked contents\n"


@needs_screen
def test_d10_d12_global_git_lfs_filter_does_not_block_status_or_removal(sdk_env, tmp_path, monkeypatch):
    """Global or system git-lfs filters must not make worktree status unavailable or block removal."""
    global_cfg = tmp_path / "global.gitconfig"
    global_cfg.write_text(
        '[filter "lfs"]\n'
        "\tclean = git-lfs clean -- %f\n"
        "\tsmudge = git-lfs smudge -- %f\n"
        "\tprocess = git-lfs filter-process\n"
        "\trequired = true\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))

    repo = make_repo(sdk_env)
    _, _, tools = worktree_owner(sdk_env, repo)
    managed = tools.call("worktree_create", name="alpha", base="main")

    row = inventory(sdk_env)[managed["path"]]
    assert row["dirty_count"] == 0

    removed = tools.call("worktree_remove", path_or_branch=managed["branch"])
    assert removed == {key: managed[key] for key in ("id", "path", "branch")}
    assert not Path(managed["path"]).exists()


@needs_screen
def test_d10_inventory_does_not_run_initialized_submodule_clean_filter(sdk_env, tmp_path):
    """Keep parent inventory from invoking a clean filter in an initialized submodule."""
    source = tmp_path / "submodule-source"
    source.mkdir()
    git("init", "-qb", "main", cwd=source)
    (source / ".gitattributes").write_text("a.txt filter=audit\n")
    git("add", ".gitattributes", cwd=source)
    commit(source, "common\n")

    parent = make_repo(sdk_env)
    git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub", cwd=parent)
    git("commit", "-qm", "add initialized submodule", cwd=parent)
    submodule = parent / "sub"
    audit = tmp_path / "submodule-clean-filter-ran"
    clean_filter = tmp_path / "submodule-clean-filter"
    clean_filter.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(audit))}\ncat\n")
    clean_filter.chmod(0o700)

    worktree_owner(sdk_env, parent)
    tracked = submodule / "a.txt"
    stat = tracked.stat()
    tracked.write_text("second\n")
    os.utime(tracked, ns=(stat.st_atime_ns, stat.st_mtime_ns - 1_000_000_000))
    git("config", "filter.audit.clean", shlex.quote(str(clean_filter)), cwd=submodule)
    assert not audit.exists()

    row = inventory(sdk_env)[str(parent)]
    assert not audit.exists(), "Parent inventory ran the submodule's clean filter"
    assert row["dirty_count"] in (None, 1)
    assert tracked.read_text() == "second\n"


@needs_screen
def test_d11_conflict_inventory_does_not_run_custom_merge_driver(sdk_env, tmp_path):
    """Keep conflict inspection read-only when a committed attribute selects a local driver."""
    repo = make_repo(sdk_env)
    audit = repo / "merge-driver-ran"
    driver = tmp_path / "merge-driver"
    driver.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(audit))}\nexit 1\n")
    driver.chmod(0o700)
    git("config", "merge.audit.driver", shlex.quote(str(driver)), cwd=repo)
    (repo / ".gitattributes").write_text("a.txt merge=audit\n")
    git("add", ".gitattributes", cwd=repo)
    git("commit", "-qm", "select local merge driver", cwd=repo)

    _, _, tools = worktree_owner(sdk_env, repo)
    managed = tools.call("worktree_create", name="alpha", base="main")
    commit(repo, "primary change\n")
    commit(Path(managed["path"]), "managed change\n")
    before = snapshot(repo)
    assert not audit.exists()

    row = inventory(sdk_env, conflicts=True)[managed["path"]]
    assert not audit.exists(), "Conflict inspection ran the repository's merge driver"
    assert snapshot(repo) == before
    conflicts = row["conflicts"]
    assert conflicts is None or any(pair["branch"] == "main" for pair in conflicts)


@needs_screen
def test_d12_board_removal_and_scoped_prune(sdk_env, history, tmp_path):
    """Require explicit force for dirty removal and leave stale external rows read-only."""
    repo, *_ = history
    _, _, tools = worktree_owner(sdk_env, repo)
    launch(sdk_env, "active", repo=str(repo), base="main")
    active = sdk_env.board()["sessions"]["active"]["worktree"]
    clean = tools.call("worktree_create", name="clean", base="main")
    dirty = tools.call("worktree_create", name="dirty", base="main")
    stale = tools.call("worktree_create", name="stale", base="main")
    (Path(dirty["path"]) / "extra").write_text("preserve until forced\n")
    shutil.rmtree(stale["path"])
    external = tmp_path / "external"
    git("worktree", "add", "-qb", "external", str(external), "main", cwd=repo)
    shutil.rmtree(external)

    assert delete(sdk_env, "unknown")[0] == 404
    assert delete(sdk_env, active["id"], force=True)[0] == 409
    assert delete(sdk_env, dirty["id"])[0] == 409
    assert (Path(dirty["path"]) / "extra").read_text() == "preserve until forced\n"
    rows = inventory(sdk_env)
    assert rows[stale["path"]]["stale"] is True
    assert (rows[str(external)]["stale"], rows[str(external)]["managed"]) == (True, False)
    assert delete(sdk_env, rows[str(external)]["id"], force=True)[0] in (404, 409)
    status, result = post(sdk_env, f"{API}/prune", {})
    assert status == 200, result
    assert result == {"removed": [{key: stale[key] for key in ("id", "path", "branch")}], "refused": []}
    rows = inventory(sdk_env)
    assert stale["path"] not in rows
    assert rows[str(external)]["stale"] is True
    assert clean["path"] in rows and dirty["path"] in rows and active["path"] in rows

    for row, force in [(clean, False), (dirty, True)]:
        status, _, body = delete(sdk_env, row["id"], force=force)
        assert status == 200, body
        assert json.loads(body) == {key: row[key] for key in ("id", "path", "branch")}
        assert not Path(row["path"]).exists()


def test_d12_worktree_routes_require_board_auth(flotilla):
    """Authenticate inventory, removal and prune before revealing resources."""
    start(flotilla)
    assert flotilla.http(API, auth=False)[0] == 401
    assert delete(flotilla, "unknown", auth=False)[0] == 401
    assert flotilla.post_json(f"{API}/prune", {}, auth=False)[0] == 401
    assert flotilla.get_json(API) == {"worktrees": []}


@pytest.mark.parametrize("reuse_branch", [False, True], ids=["unrelated-branch", "same-branch"])
@needs_screen
def test_d9_d12_forced_removal_protects_external_replacement(sdk_env, history, reuse_branch):
    """Keep an unlocked external checkout when it reuses a stale managed path."""
    repo, *_ = history
    _, _, tools = worktree_owner(sdk_env, repo)
    managed = tools.call("worktree_create", name="alpha", base="main")
    path = Path(managed["path"])
    git("worktree", "unlock", str(path), cwd=repo)
    git("worktree", "remove", str(path), cwd=repo)
    if reuse_branch:
        branch = managed["branch"]
        git("worktree", "add", "-q", str(path), branch, cwd=repo)
    else:
        branch = "external-replacement"
        git("worktree", "add", "-qb", branch, str(path), "main", cwd=repo)
    (path / "keep.txt").write_text("external work\n")
    before = snapshot(repo)
    assert f"locked flotilla:{managed['id']}" not in before[0].splitlines()

    for selector in (managed["path"], managed["branch"]):
        with pytest.raises(ToolError):
            tools.call("worktree_remove", path_or_branch=selector, force=True)
    assert delete(sdk_env, managed["id"], force=True)[0] == 409
    assert snapshot(repo) == before
    assert git("branch", "--show-current", cwd=path) == branch
    assert (path / "keep.txt").read_text() == "external work\n"
    assert events_of(sdk_env, "worktree_removed") == []


@needs_screen
def test_d9_d12_remove_and_resume_share_checkout_exclusion(sdk_env, history, tmp_path):
    """Keep removal and resume from both succeeding on the same checkout."""
    repo, *_ = history
    armed = tmp_path / "arm-status"
    entered = tmp_path / "entered-status"
    release = tmp_path / "release-status"
    shim = sdk_env.bin / "git"
    real_git = shlex.quote(shutil.which("git"))
    shim.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        "  *' status --porcelain=v1 '*)\n"
        f"    if [ -e {shlex.quote(str(armed))} ]; then\n"
        f"      touch {shlex.quote(str(entered))}\n"
        f"      while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.02; done\n"
        "    fi ;;\n"
        "esac\n"
        f'exec {real_git} "$@"\n'
    )
    shim.chmod(0o755)
    start(sdk_env)
    first, session = launch(sdk_env, "alpha", repo=str(repo), base="main")
    managed = session["worktree"]
    path = Path(managed["path"])
    assert post(sdk_env, "/api/sessions/alpha/stop", timeout=20)[0] == 200
    assert sdk_env.wait_session("alpha", {"running": False})["running"] is False

    armed.touch()
    with ThreadPoolExecutor(max_workers=2) as threads:
        removing = threads.submit(delete, sdk_env, managed["id"])
        try:
            assert wait_for(entered.exists, timeout=5), "Remove never reached Git status"
            resuming = threads.submit(cli, sdk_env, "resume", "alpha")
            # Resume may wait for removal to release its lifecycle lock.
            wait_for(resuming.done, timeout=3)
        finally:
            release.touch()
        status, _, body = removing.result(timeout=12)
        resumed = resuming.result(timeout=12)

    assert status in (200, 409), (status, body)
    assert not (status == 200 and resumed.returncode == 0), (body, resumed.stdout)
    if resumed.returncode == 0:
        assert path.is_dir()
        restarted = sdk_env.wait_fake("flotilla_alpha", not_pid=first["pid"])
        assert restarted["cwd"] == str(path)
        assert sdk_env.wait_session("alpha", {"running": True})["running"] is True
    elif status == 200:
        assert not path.exists()
        assert sdk_env.board()["sessions"]["alpha"]["running"] is False


@needs_screen
def test_d9_d12_resume_after_managed_checkout_removal_refuses(sdk_env, history):
    """Keep the session stopped after its inactive checkout has been removed."""
    repo, *_ = history
    start(sdk_env)
    _, session = launch(sdk_env, "alpha", repo=str(repo), base="main")
    managed = session["worktree"]
    assert post(sdk_env, "/api/sessions/alpha/stop", timeout=30)[0] == 200
    assert sdk_env.wait_session("alpha", {"running": False})["running"] is False
    assert delete(sdk_env, managed["id"])[0] == 200
    before = snapshot(repo)

    resumed = cli(sdk_env, "resume", "alpha")
    assert resumed.returncode != 0, resumed.stdout
    after = sdk_env.board()["sessions"]["alpha"]
    assert (after["id"], after["running"]) == (session["id"], False)
    assert not Path(managed["path"]).exists()
    assert snapshot(repo) == before
    assert len(events_of(sdk_env, "worktree_created")) == 1


def test_d14_static_contract_describes_worktree_tools_and_environment():
    """Publish discovery, creation and launch options in the stable speaking contract."""
    contract = (REPO / "prompts" / "contract-mcp.md").read_text()
    for term in ("worktree_create", "FLOTILLA_WORKTREE_"):
        assert term in contract, term
    paragraphs = contract.split("\n\n")
    for tool in ("whoami", "delegate"):
        assert any(tool in paragraph and "worktree" in paragraph for paragraph in paragraphs), tool
