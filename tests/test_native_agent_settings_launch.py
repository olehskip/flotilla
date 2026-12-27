"""Native settings observations at real runner and fake harness launch boundaries."""

import json

import pytest
from acp_fake import acp_dir, acp_sid_of, install_acp_fake
from codex_fake import codex_id, install_codex_fake, observations
from conftest import needs_screen, wait_for
from ctl_fixtures import post
from sdk_fixtures import fake_argv, fdir, sdk_new, starts

pytestmark = needs_screen


@pytest.fixture
def native_env(ctl):
    """Prepare native settings and all three fake harnesses before starting serve."""
    native_home = ctl.user_home / ".claude"
    native_home.mkdir(exist_ok=True)
    (native_home / "settings.json").write_text(
        '{"env":{"DISABLE_AUTO_COMPACT":"1","CLAUDE_AUTOCOMPACT_PCT_OVERRIDE":"99"}}'
    )
    install_acp_fake(ctl)
    install_codex_fake(ctl)
    return dict(
        CLAUDE_CONFIG_DIR=str(native_home),
        CODEX_HOME=str(ctl.user_home / ".codex"),
        XDG_CONFIG_HOME=str(ctl.user_home / "config"),
        XDG_DATA_HOME=str(ctl.user_home / "data"),
        XDG_CACHE_HOME=str(ctl.user_home / "cache"),
        CLAUDE_AUTOCOMPACT_PCT_OVERRIDE="99",
        DISABLE_AUTO_COMPACT="1",
        DISABLE_COMPACT="1",
        AGY_CLI_AUTO_COMPACT_OVERRIDE="90%",
    )


@pytest.fixture
def native_board(ctl, native_env):
    """Start an authenticated board with all three harnesses faked."""
    ctl.start_server(**native_env)
    return ctl


def save_policy(board, driver, policy, *, session=None):
    """Write a board default or a session setting at the public API."""
    if session is None:
        path, body = f"/api/native-agent-settings/{driver}/auto-compact", policy
    else:
        path = f"/api/sessions/{session}/native-auto-compact-settings"
        body = {"driver": driver, "native_auto_compact": policy}
    status, result = post(board, path, body)
    assert status == 200, result


def launch_inputs(board, driver, name, sid):
    """Read the exact compact-specific argv or environment observed by a fake."""
    if driver == "claude":
        argv = fake_argv(board, sid)
        return (
            json.loads(argv[argv.index("--settings") + 1])
            if "--settings" in argv
            else None
        )
    if driver == "antigravity":
        env_file = acp_dir(board, acp_sid_of(board, sid)) / "env.json"
        return json.loads(env_file.read_text()).get("AGY_CLI_AUTO_COMPACT_OVERRIDE")
    launches = wait_for(
        lambda: [
            entry
            for entry in observations(board, "app-server-starts")
            if entry["name"] == name
        ],
        timeout=20,
    )
    assert launches, f"No Codex launch recorded for {name}"
    argv = launches[-1]["argv"]
    return next(
        (arg for arg in argv if arg.startswith("model_auto_compact_token_limit=")), None
    )


@pytest.mark.parametrize(
    ("driver", "value", "custom", "default"),
    [
        (
            "claude",
            25.5,
            {
                "autoCompactEnabled": True,
                "env": {
                    "DISABLE_AUTO_COMPACT": "0",
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "25.5",
                },
            },
            None,
        ),
        ("antigravity", 80, "80%", "90%"),
        ("codex", 8000, "model_auto_compact_token_limit=8000", None),
    ],
)
def test_custom_default_and_reload_native_launch(
    native_board, driver, value, custom, default
):
    """D3/D5/D6: New runs use board Custom; explicit Default takes effect only at Reload."""
    board = native_board
    save_policy(board, driver, {"mode": "custom", "value": value})
    name, sid = sdk_new(board, "--driver", driver)
    assert launch_inputs(board, driver, name, sid) == custom
    native_id = {
        "claude": lambda: sid,
        "antigravity": lambda: acp_sid_of(board, sid),
        "codex": lambda: codex_id(board, sid),
    }[driver]
    before = native_id()
    save_policy(board, driver, {"mode": "default"}, session=name)
    assert launch_inputs(board, driver, name, sid) == custom
    status, body = post(board, f"/api/sessions/{name}/reload", timeout=60)
    assert status == 200, body
    assert board.wait_session(name, {"running": True, "session_id": sid}, timeout=20)
    assert native_id() == before
    assert launch_inputs(board, driver, name, sid) == default


def test_claude_off_and_resume_are_scoped_to_the_session(native_board):
    """D5/D6: Off reaches just its resumed process; inherited native directives and other runners persist."""
    board = native_board
    profile = board.user_home / ".claude" / "settings.json"
    initial_file = profile.read_bytes()
    save_policy(board, "claude", {"mode": "custom", "value": 25.5})
    first, first_sid = sdk_new(board, "--driver", "claude")
    second, second_sid = sdk_new(board, "--driver", "claude")
    expected = launch_inputs(board, "claude", second, second_sid)
    assert expected["env"]["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "25.5"
    save_policy(board, "claude", {"mode": "off"}, session=first)
    assert starts(board, first_sid) == ["new"]
    assert starts(board, second_sid) == ["new"]
    status, body = post(board, f"/api/sessions/{first}/stop", timeout=60)
    assert status == 200, body
    assert board.wait_session(first, {"running": False}, timeout=20)
    status, body = post(board, f"/api/sessions/{first}/resume", timeout=60)
    assert status == 200, body
    assert board.wait_session(
        first, {"running": True, "session_id": first_sid}, timeout=20
    )
    assert launch_inputs(board, "claude", first, first_sid) == {
        "env": {"DISABLE_AUTO_COMPACT": "1"},
    }
    child_env = json.loads((fdir(board, first_sid) / "env.json").read_text())
    assert child_env["DISABLE_COMPACT"] == "1"
    assert starts(board, first_sid) == ["new", "resume"]
    assert launch_inputs(board, "claude", second, second_sid) == expected
    assert starts(board, second_sid) == ["new"]
    assert profile.read_bytes() == initial_file


def test_named_child_uses_target_board_default(native_board):
    """D6: A named child inherits its own driver's default even when the parent has an override."""
    board = native_board
    save_policy(board, "codex", {"mode": "custom", "value": 8000})
    name, _ = sdk_new(board, "--driver", "claude")
    save_policy(board, "claude", {"mode": "off"}, session=name)
    status, body = post(
        board,
        f"/api/sessions/{name}/agents",
        {"title": "Codex child", "driver": "codex"},
    )
    assert status == 200, body
    child = body["name"]
    row = board.wait_session(child, {"running": True, "driver": "codex"}, timeout=20)
    assert row["native_auto_compact"] is None
    assert (
        launch_inputs(board, "codex", child, row["session_id"])
        == "model_auto_compact_token_limit=8000"
    )


def test_adoption_compact_and_restore_use_effective_policy(ctl, native_env):
    """D4/D6: Adopt with board policy, apply an override to later runners, and exclude the private handoff."""
    from test_safe_clear import clear, restore
    from test_safe_clear_compact import attempts, new_conversation, setup_compact

    board = ctl
    worker = setup_compact(
        board,
        before_resume=lambda f: save_policy(f, "claude", {"mode": "custom", "value": 25.5}),
        **native_env,
    )
    name = worker.name
    assert board.board()["sessions"][name]["native_auto_compact"] is None
    assert (
        launch_inputs(board, "claude", name, worker.s1)["env"][
            "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
        ]
        == "25.5"
    )
    save_policy(board, "claude", {"mode": "off"}, session=name)

    status, body = clear(board, name, {"compact": True})
    assert status == 200, body
    compacted = new_conversation(worker)
    assert launch_inputs(board, "claude", name, compacted) == {
        "env": {"DISABLE_AUTO_COMPACT": "1"}
    }
    assert [attempt["settings"] for attempt in attempts(board)] == [None]

    save_policy(board, "claude", {"mode": "default"}, session=name)
    status, body = restore(board, name, "v1")
    assert status == 200, body
    restored = worker.sid()
    assert restored not in (worker.s1, compacted)
    assert launch_inputs(board, "claude", name, restored) is None


def test_claude_default_preserves_native_env_without_nesting_markers(ctl):
    """D5/D7: Fresh and explicit Default keep native settings while the runner clears nesting markers."""
    from processes_fixtures import environ_of
    from test_reload_runner import runner_pid

    profile = ctl.user_home / "native-claude"
    profile.mkdir()
    (profile / "settings.json").write_text('{"cleanupPeriodDays":365}')
    native_env = {
        "CLAUDE_CONFIG_DIR": str(profile),
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "73.5",
    }
    nesting = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "outer-cli"}
    ctl.start_server(**native_env, **nesting)
    name, sid = sdk_new(ctl, "--driver", "claude")

    def check_default_launch():
        child_env = json.loads((fdir(ctl, sid) / "env.json").read_text())
        assert {key: child_env.get(key) for key in native_env} == native_env
        assert launch_inputs(ctl, "claude", name, sid) is None
        assert nesting.keys().isdisjoint(environ_of(runner_pid(ctl, sid)))

    check_default_launch()
    save_policy(ctl, "claude", {"mode": "custom", "value": 25.5})
    save_policy(ctl, "claude", {"mode": "default"}, session=name)
    status, body = post(ctl, f"/api/sessions/{name}/reload", timeout=60)
    assert status == 200, body
    assert starts(ctl, sid) == ["new", "resume"]
    check_default_launch()
