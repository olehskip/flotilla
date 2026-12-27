"""specs/stale-code-commit.md D7-D11: serve and runners on a checkout whose git maps each commit to a code commit.

The git shim answers `log -1 --format=%H <commit> -- ...` from a map file (exit 128 for a commit not in the map),
and `rev-parse HEAD` from a head file. Other git calls reach the real git."""

import shutil
import time

from conftest import needs_screen, wait_for
from ctl_fixtures import events_of, start, strip_ts
from sdk_fixtures import sdk
from test_reload_runner import board_code, projection_codes, reload_api, reload_ok, workers
from test_starred import cards_by_name

pytestmark = needs_screen
FIRST = "1" * 40
SECOND = "2" * 40
K = "3" * 40
L = "4" * 40


def install_code_git(flotilla, head: str, codes: dict[str, str]):
    """Point the checkout's HEAD at head and map each commit to its code commit ("" means git finds none)."""
    git = shutil.which("git")
    head_file = flotilla.out / "checkout-head"
    head_file.write_text(head)
    codes_file = flotilla.out / "code-map"
    set_codes(flotilla, codes)
    script = flotilla.bin / "git"
    script.write_text(f"""#!/bin/sh
case " $* " in
  *" rev-parse "*HEAD*)
    if [ ! -s {head_file} ]; then exit 128; fi
    cat {head_file}
    printf '\\n'
    ;;
  *" log -1 --format=%H "*)
    rest="$*"
    rest=${{rest#*--format=%H }}
    commit=${{rest%% *}}
    line=$(grep "^$commit " {codes_file} | head -n 1)
    if [ -z "$line" ]; then exit 128; fi
    printf '%s\\n' "${{line#* }}"
    ;;
  *) exec {git} "$@" ;;
esac
""")
    script.chmod(0o755)
    return head_file


def set_codes(flotilla, codes: dict[str, str]):
    (flotilla.out / "code-map").write_text("".join(f"{c} {k}\n" for c, k in codes.items()))


def coded(state, runner, serve, runner_code, serve_code) -> dict:
    return {"state": state, "runner_commit": runner, "serve_commit": serve,
            "runner_code_commit": runner_code, "serve_code_commit": serve_code}


def stale_flotilla(flotilla, name) -> bool:
    board_row = flotilla.board()["sessions"][name]
    card = cards_by_name(flotilla.get_json("/api/starred"))[name]
    return "stale flotilla" in board_row["attention"] and "stale flotilla" in card["attention"]


def not_stale_flotilla(flotilla, name) -> bool:
    board_row = flotilla.board()["sessions"][name]
    card = cards_by_name(flotilla.get_json("/api/starred"))[name]
    return "stale flotilla" not in board_row["attention"] and "stale flotilla" not in card["attention"]


def restart_on(flotilla, head_file, head: str):
    head_file.write_text(head)
    flotilla.stop_server()
    start(flotilla)


# ---- D7: serve start records HEAD and its code commit


def test_d7_serve_start_records_head_and_the_mapped_code_commit(sdk):
    """D7: serve appends serve_revision with commit = HEAD and code_commit = code_revision(REPO, HEAD), the mapped code commit."""
    install_code_git(sdk, FIRST, {FIRST: K})
    start(sdk)
    event = events_of(sdk, "serve_revision")[-1]
    assert event["commit"] == FIRST, event
    assert event["code_commit"] == K, event


def test_d7_serve_start_records_null_code_commit_when_git_cannot_tell(sdk):
    """D7: when code_revision gives None (git finds no code commit for HEAD), serve_revision has code_commit null, and commit is still HEAD."""
    head_file = install_code_git(sdk, FIRST, {FIRST: ""})
    start(sdk)
    assert events_of(sdk, "serve_revision")[-1]["code_commit"] is None
    restart_on(sdk, head_file, SECOND)
    event = events_of(sdk, "serve_revision")[-1]
    assert event["commit"] == SECOND, event
    assert "code_commit" in event and event["code_commit"] is None, event


# ---- D8: recording a runner revision, through a Reload of the same session


def test_d8_runner_revision_is_recorded_on_change_only(sdk):
    """D8: a (FIRST, null) pair is recorded at the first report; a second report of it from the same runner with no Reload between adds nothing; across a Reload, runner_starting drops the pair so the re-report appends one; FIRST resolving to K adds (FIRST, K); SECOND adds (SECOND, its code commit)."""
    head_file = install_code_git(sdk, FIRST, {FIRST: ""})
    name, sid, _, peer_sid = workers(sdk)
    fid = sdk.board()["sessions"][name]["id"]

    def revisions():
        return [strip_ts(e) for e in events_of(sdk, "runner_revision") if e["session"] == fid]

    def rev(commit, code):
        return {"type": "runner_revision", "session": fid, "commit": commit, "code_commit": code}

    null_pair = rev(FIRST, None)
    before = coded("current", FIRST, FIRST, None, None)
    assert wait_for(lambda: revisions() == [null_pair], 15, 0.2), revisions()
    assert board_code(sdk, name, before) == before
    # Same runner, no Reload since its last report: a second (FIRST, null) report adds nothing.
    restart_on(sdk, head_file, FIRST)
    assert board_code(sdk, name, before) == before
    time.sleep(3)  # let any report from the re-subscribed runner land before checking it added nothing
    assert revisions() == [null_pair], revisions()
    # Across a Reload, runner_starting drops the recorded pair, so the new runner's report is appended again.
    assert reload_api(sdk, name) == reload_ok(name)
    assert wait_for(lambda: revisions() == [null_pair, null_pair], 15, 0.2), revisions()
    assert board_code(sdk, name, before) == before
    set_codes(sdk, {FIRST: K})
    assert reload_api(sdk, name) == reload_ok(name)
    assert wait_for(
        lambda: revisions() == [null_pair, null_pair, rev(FIRST, K)], 15, 0.2
    ), revisions()
    head_file.write_text(SECOND)
    set_codes(sdk, {FIRST: K, SECOND: L})
    assert reload_api(sdk, name) == reload_ok(name)
    assert wait_for(
        lambda: revisions() == [null_pair, null_pair, rev(FIRST, K), rev(SECOND, L)], 15, 0.2
    ), revisions()


# ---- D9: a page-only deploy with the runner ahead


def test_d9_page_only_deploy_with_runner_ahead_is_current_everywhere(sdk):
    """D9: after a Reload onto a commit whose runner code is the same, the session is current with both code commits FIRST, in every projection, and no attention says stale flotilla."""
    head_file = install_code_git(sdk, FIRST, {FIRST: FIRST, SECOND: FIRST})
    name, sid, _, peer_sid = workers(sdk)
    assert board_code(sdk, name, coded("current", FIRST, FIRST, FIRST, FIRST)) == coded(
        "current", FIRST, FIRST, FIRST, FIRST
    )
    head_file.write_text(SECOND)
    assert reload_api(sdk, name) == reload_ok(name)
    expected = coded("current", SECOND, FIRST, FIRST, FIRST)
    assert board_code(sdk, name, expected) == expected
    assert projection_codes(sdk, name, peer_sid) == [expected] * 4
    assert not_stale_flotilla(sdk, name), sdk.board()["sessions"][name]["attention"]


# ---- D10: serve ahead on the same runner code


def test_d10_serve_ahead_on_the_same_runner_code_is_current_without_reload(sdk):
    """D10: after a serve restart on SECOND (code FIRST), serve_revision is SECOND with code FIRST, and the FIRST worker is current without a Reload."""
    head_file = install_code_git(sdk, FIRST, {FIRST: FIRST, SECOND: FIRST})
    name, sid, _, peer_sid = workers(sdk)
    current = coded("current", FIRST, FIRST, FIRST, FIRST)
    assert board_code(sdk, name, current) == current
    restart_on(sdk, head_file, SECOND)
    serve_event = events_of(sdk, "serve_revision")[-1]
    assert (serve_event["commit"], serve_event["code_commit"]) == (SECOND, FIRST), serve_event
    expected = coded("current", FIRST, SECOND, FIRST, FIRST)
    assert board_code(sdk, name, expected) == expected
    assert projection_codes(sdk, name, peer_sid) == [expected] * 4


# ---- D11: runner code changed under serve's restart


def test_d11_runner_code_changed_is_stale_until_reload(sdk):
    """D11: after a serve restart on SECOND (code SECOND, runner on FIRST with code FIRST) the worker is stale with stale flotilla in its attention; after Reload it is current on SECOND."""
    head_file = install_code_git(sdk, FIRST, {FIRST: FIRST, SECOND: SECOND})
    name, sid, _, peer_sid = workers(sdk)
    assert board_code(sdk, name, coded("current", FIRST, FIRST, FIRST, FIRST)) == coded(
        "current", FIRST, FIRST, FIRST, FIRST
    )
    restart_on(sdk, head_file, SECOND)
    stale = coded("stale", FIRST, SECOND, FIRST, SECOND)
    assert board_code(sdk, name, stale) == stale
    assert stale_flotilla(sdk, name), sdk.board()["sessions"][name]["attention"]
    assert reload_api(sdk, name) == reload_ok(name)
    reloaded = coded("current", SECOND, SECOND, SECOND, SECOND)
    assert board_code(sdk, name, reloaded) == reloaded
    assert not_stale_flotilla(sdk, name)
