"""Starting sessions: flotilla new flags and POST /api/sessions (C7), worktrees (C10), roles (C11); sessions are SDK
sessions over the stream-json fake (round 4 D9, flotilla-sdk-only)."""

import json
import shlex
import shutil
import subprocess

import pytest
from conftest import REPO, needs_screen, wait_for, warm_serve
from ctl_fixtures import cli, events_of, new, post, start

pytestmark = [needs_screen, warm_serve]

NAME_RULE = "name must be 1-48 lowercase letters, digits, - or _, starting with a letter or digit"


def started_line(flotilla, n, agent, folder):
    kind = f"{agent}, SDK" if agent == "claude" else agent
    return f"started {n} ({kind}) in {folder}"


def value(argv, flag):
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def prompt_text(flotilla, n):
    """The system prompt append the SDK fake claude of n was started with (the contract and role prompt)."""
    fake = flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    text = value(fake["argv"], "--append-system-prompt")
    assert text, f"flotilla_{n} got no --append-system-prompt"
    return text


def prompt_body(name):
    return (REPO / "prompts" / name).read_text().strip()


def news(flotilla):
    return [e["name"] for e in events_of(flotilla, "session_new")]


# ---- C7 flotilla new flags

def test_new_model_and_effort_passed_to_claude(ctl):
    """C7: flotilla new --model sonnet --effort high starts Claude with --model sonnet and --effort high."""
    start(ctl)
    n, fake = new(ctl, "--model", "sonnet", "--effort", "high")
    assert (value(fake["argv"], "--model"), value(fake["argv"], "--effort")) == ("sonnet", "high"), fake["argv"]


def graph(flotilla):
    return json.loads((flotilla.home / "graph.json").read_text())


def test_new_speaks_to_adds_one_pair_per_other_before_contract(ctl):
    """C7 with undirected-graph D12: flotilla new c --speaks-to a,b adds the pairs [c, a] and [c, b] to graph.json
    (one pair each, not both directions), and the contract omits both peers (D4)."""
    start(ctl)
    a, _ = new(ctl)
    b, _ = new(ctl)
    c, _ = new(ctl, "--speaks-to", f"{a},{b}")
    assert graph(ctl) == {"edges": [["manager", "*"], [c, a], [c, b]]}
    text = prompt_text(ctl, c)
    assert a not in text and b not in text, text


# ---- C7 POST /api/sessions

def test_post_sessions_starts_rows_with_defaults(ctl):
    """C7: a claude row with only name and task: model opus, no effort, dir sessions/<name>, the task as the first
    message; the answer is [{"name", "ok": true, "message": <flotilla new's started line>}]."""
    start(ctl)
    n = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n, "task": "do x"}]}, timeout=30)
    folder = ctl.home / "sessions" / n
    assert (status, body) == (200, [{"name": n, "ok": True, "message": started_line(ctl, n, "claude", folder)}])
    fake = ctl.wait_fake(f"flotilla_{n}", timeout=20)
    argv = fake["argv"]
    assert (value(argv, "--model"), value(argv, "--effort")) == ("opus", None), argv
    assert fake["cwd"] == str(folder)
    wait_for(lambda: ctl.sdk_inbox(fake["session_id"]), 15)
    assert ctl.sdk_inbox(fake["session_id"]) == ["do x"]


def test_post_sessions_rows_in_order_and_speaks_to_other_row(ctl):
    """C7 with undirected-graph D12: rows start in order, each with its model and effort; speaks_to naming an earlier
    row adds one pair before any session starts, and the first row's contract stays independent of the second (D4)."""
    start(ctl)
    a, b = ctl.name(), ctl.name()
    rows = [{"name": a, "effort": "max"}, {"name": b, "model": "sonnet", "task": "a b", "speaks_to": [a]}]
    status, body = post(ctl, "/api/sessions", {"sessions": rows}, timeout=30)
    assert (status, body) == (200, [
        {"name": a, "ok": True, "message": started_line(ctl, a, "claude", ctl.home / "sessions" / a)},
        {"name": b, "ok": True, "message": started_line(ctl, b, "claude", ctl.home / "sessions" / b)}])
    assert news(ctl) == [a, b]
    fa, fb = ctl.wait_fake(f"flotilla_{a}", timeout=20), ctl.wait_fake(f"flotilla_{b}", timeout=20)
    assert (value(fa["argv"], "--model"), value(fa["argv"], "--effort")) == ("opus", "max"), fa["argv"]
    assert value(fb["argv"], "--model") == "sonnet", fb["argv"]
    assert graph(ctl) == {"edges": [["manager", "*"], [b, a]]}
    assert b not in prompt_text(ctl, a)


def test_post_sessions_refused_row_gives_detail_and_others_start(ctl):
    """C7: a row flotilla new refuses gives {"name", "ok": false, "detail": <refusal>}; the other rows still start."""
    start(ctl)
    good = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": "Bad_1"}, {"name": good}]}, timeout=30)
    assert (status, body) == (200, [
        {"name": "Bad_1", "ok": False, "detail": NAME_RULE},
        {"name": good, "ok": True, "message": started_line(ctl, good, "claude", ctl.home / "sessions" / good)}])
    assert news(ctl) == [good]


def test_post_sessions_bad_effort_is_422(ctl):
    """C7: an effort outside low, medium, high, xhigh, max answers 422 and starts nothing."""
    start(ctl)
    status, _ = post(ctl, "/api/sessions", {"sessions": [{"name": ctl.name(), "effort": "huge"}]})
    assert status == 422
    assert news(ctl) == []


def test_post_sessions_model_is_free_text(ctl):
    """C7: model is free text: any string is passed to claude as --model."""
    start(ctl)
    n = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n, "model": "my-model 9"}]}, timeout=30)
    assert status == 200 and body[0]["ok"] is True, body
    assert value(ctl.wait_fake(f"flotilla_{n}", timeout=20)["argv"], "--model") == "my-model 9"


def test_post_sessions_cross_origin_is_403(ctl):
    """C7 (Interface: same-origin check on every POST): no Origin answers 403 and starts nothing."""
    start(ctl)
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": ctl.name()}]}, origin=None)
    assert (status, body) == (403, {"detail": "cross-origin request"})
    assert news(ctl) == []


# ---- C10 worktrees

def git(*args, cwd=None):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def make_repo(flotilla):
    repo = flotilla.tmp("repo")
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "a.txt").write_text("a\n")
    git("add", "a.txt", cwd=repo)
    git("commit", "-q", "-m", "first", cwd=repo)
    return repo


def test_new_with_repo_makes_worktree_on_flotilla_branch(ctl):
    """C10: a row with repo gets a worktree at worktrees/<name> on branch flotilla/<name> from the repo's HEAD; the agent
    runs there; the board shows repo and branch."""
    start(ctl)
    repo = make_repo(ctl)
    head = git("rev-parse", "HEAD", cwd=repo)
    n = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n, "repo": str(repo)}]}, timeout=30)
    assert status == 200 and body[0]["ok"] is True, body
    folder = ctl.home / "worktrees" / n
    assert ctl.wait_fake(f"flotilla_{n}")["cwd"] == str(folder)
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=folder) == f"flotilla/{n}"
    assert git("rev-parse", "HEAD", cwd=folder) == head
    assert str(folder) in git("worktree", "list", "--porcelain", cwd=repo)
    s = ctl.wait_session(n, {"running": True})
    assert (s["repo"], s["branch"]) == (str(repo), f"flotilla/{n}")


def test_new_cli_repo_and_dir(ctl):
    """C10: flotilla new --repo R --dir D puts the worktree at D."""
    start(ctl)
    repo = make_repo(ctl)
    n = ctl.name()
    work = ctl.tmp("wt")
    r = cli(ctl, "new", n, "--repo", str(repo), "--dir", str(work))
    assert r.returncode == 0, r.stderr
    assert ctl.wait_fake(f"flotilla_{n}")["cwd"] == str(work)
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=work) == f"flotilla/{n}"


@pytest.mark.parametrize("fail_checkout", [False, True], ids=["success", "rollback"])
def test_new_cli_accepts_existing_empty_explicit_worktree_dir(ctl, fail_checkout):
    """Use a pre-existing empty directory and restore it if checkout creation fails."""
    repo = make_repo(ctl)
    work = ctl.tmp("explicit-empty")
    work.mkdir()
    name = ctl.name()
    branch = f"flotilla/{name}"
    before = git("worktree", "list", "--porcelain", cwd=repo)
    refs = git("show-ref", cwd=repo)
    if fail_checkout:
        real_git = shlex.quote(shutil.which("git"))
        marker = ctl.tmp("checkout-created")
        shim = ctl.bin / "git"
        shim.write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            "  *' worktree add '*)\n"
            f'    {real_git} "$@" || exit $?\n'
            f"    touch {shlex.quote(str(marker))}\n"
            "    echo 'test failure after Git created the checkout' >&2\n"
            "    exit 1 ;;\n"
            "esac\n"
            f'exec {real_git} "$@"\n'
        )
        shim.chmod(0o755)
    start(ctl)
    result = cli(ctl, "new", name, "--repo", str(repo), "--dir", str(work))
    if fail_checkout:
        assert result.returncode != 0, result.stdout
        assert marker.is_file()
        assert work.is_dir() and sorted(work.iterdir()) == []
        assert git("worktree", "list", "--porcelain", cwd=repo) == before
        assert git("show-ref", cwd=repo) == refs
        assert news(ctl) == []
    else:
        assert result.returncode == 0, (result.stderr, result.stdout)
        assert ctl.wait_fake(f"flotilla_{name}")["cwd"] == str(work)
        assert git("branch", "--show-current", cwd=work) == branch
        assert git("rev-parse", "HEAD", cwd=work) == git("rev-parse", "main", cwd=repo)


def test_new_repo_refused_not_a_repo(ctl):
    """C10: a repo path that is not a git repository: CLI refused, exit 2; HTTP row detail; nothing started."""
    start(ctl)
    plain = ctl.tmp("plain")
    plain.mkdir()
    r = cli(ctl, "new", ctl.name(), "--repo", str(plain))
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: {plain} is not a git repository")
    n = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n, "repo": str(plain)}]}, timeout=30)
    assert (status, body) == (200, [{"name": n, "ok": False, "detail": f"{plain} is not a git repository"}])
    assert news(ctl) == []


def test_new_repo_refused_branch_exists(ctl):
    """C10: branch flotilla/<name> already in the repo: refused: branch flotilla/<name> exists in <repo>, exit 2."""
    start(ctl)
    repo = make_repo(ctl)
    n = ctl.name()
    git("branch", f"flotilla/{n}", cwd=repo)
    r = cli(ctl, "new", n, "--repo", str(repo))
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: branch flotilla/{n} exists in {repo}")
    assert news(ctl) == []


def test_forget_leaves_worktree_and_branch(ctl):
    """C10: forgetting a worktree session leaves its worktree folder and branch in place."""
    start(ctl)
    repo = make_repo(ctl)
    n = ctl.name()
    assert cli(ctl, "new", n, "--repo", str(repo)).returncode == 0
    ctl.wait_fake(f"flotilla_{n}")
    ctl.kill_runner(n)
    ctl.wait_session(n, {"running": False})
    assert post(ctl, f"/api/sessions/{n}/forget")[0] == 200
    folder = ctl.home / "worktrees" / n
    assert (folder / "a.txt").exists()
    assert git("branch", "--list", "--format=%(refname:short)", f"flotilla/{n}", cwd=repo) == f"flotilla/{n}"


# ---- C11 roles

def test_role_verifier_appends_verifier_prompt(ctl):
    """C11: a row with role verifier: the prompt file holds prompts/verifier.md, not manager.md; board role verifier."""
    start(ctl)
    n = ctl.name()
    status, body = post(ctl, "/api/sessions", {"sessions": [{"name": n, "role": "verifier"}]}, timeout=30)
    assert status == 200 and body[0]["ok"] is True, body
    ctl.wait_fake(f"flotilla_{n}")
    text = prompt_text(ctl, n)
    assert prompt_body("verifier.md") in text
    assert prompt_body("manager.md") not in text
    assert ctl.wait_session(n, {"running": True}).get("role") == "verifier"


def test_role_defaults_to_worker(ctl):
    """C11: no role means worker: neither verifier.md nor manager.md in the prompt file; board role worker."""
    start(ctl)
    n, _ = new(ctl)
    text = prompt_text(ctl, n)
    assert prompt_body("verifier.md") not in text and prompt_body("manager.md") not in text
    assert ctl.wait_session(n, {"running": True}).get("role") == "worker"


def test_role_manager_from_cli(ctl):
    """C11: flotilla new --role manager appends prompts/manager.md; board role manager."""
    start(ctl)
    n, _ = new(ctl, "--role", "manager")
    text = prompt_text(ctl, n)
    assert prompt_body("manager.md") in text and prompt_body("verifier.md") not in text
    assert ctl.wait_session(n, {"running": True}).get("role") == "manager"


def test_session_named_manager_is_manager(ctl):
    """C11 (and B3): a session named manager is a manager without --role: manager.md in its prompt, role manager."""
    start(ctl)
    n, _ = new(ctl, name="manager")
    assert prompt_body("manager.md") in prompt_text(ctl, n)
    assert ctl.wait_session("manager", {"running": True}).get("role") == "manager"


def test_repo_and_branch_null_without_worktree(ctl):
    """C10 Rulings: a session started without a repo has repo and branch null on the board."""
    start(ctl)
    n, _ = new(ctl)
    s = ctl.wait_session(n, {"running": True})
    assert ("repo" in s, "branch" in s, s.get("repo"), s.get("branch")) == (True, True, None, None), s
