"""flotilla new (D1-D8) for SDK sessions (round 4 D9, flotilla-sdk-only): Claude runs under `flotilla runner` in
screen flotilla_<n>, over the stream-json fake of tests/sdk_fake.py."""

import time
import uuid

from conftest import needs_screen, wait_for

pytestmark = needs_screen

NAME_RULE = "refused: name must be 1-48 lowercase letters, digits, - or _, starting with a letter or digit"


def is_uuid4(text):
    try:
        u = uuid.UUID(text)
    except ValueError:
        return False
    return u.version == 4 and str(u) == text


def started(flotilla, n, folder=None):
    folder = folder or f"{flotilla.home}/sessions/{n}"
    return f"started {n} (claude, SDK) in {folder}"


def value(argv, flag):
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def test_new_claude_prints_started_and_starts_runner(flotilla):
    """D1/D3/D9: flotilla new <n> --prompt prints the started line (claude, SDK), exits 0, and runs a detached runner."""
    flotilla.start_server(CLAUDE_FOO="1")
    n = flotilla.name()
    r = flotilla.cli("new", n, "--prompt", "say hi")
    assert (r.returncode, r.stdout.strip()) == (0, started(flotilla, n)), r.stderr
    fake = flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    assert fake["session_id"] in flotilla.live_runners()


def test_new_claude_session_options(flotilla):
    """D1 for SDK sessions (round 4 D1): Claude is started through the SDK with a new uuid4 session id, permission mode
    bypassPermissions and the speaking contract appended."""
    flotilla.start_server(CLAUDE_FOO="1")
    n = flotilla.name()
    r = flotilla.cli("new", n, "--prompt", "say hi")
    assert r.returncode == 0, r.stderr
    fake = flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    argv = fake["argv"]
    assert (fake.get("sdk"), value(argv, "--input-format"), value(argv, "--permission-mode")) == (
        True, "stream-json", "bypassPermissions"), argv
    assert value(argv, "--session-id") == fake["session_id"] and is_uuid4(fake["session_id"]), argv
    assert n in (value(argv, "--append-system-prompt") or ""), "the contract with the session's name is not appended"


def test_new_claude_cwd_is_created_session_folder(flotilla):
    """D1: the fake claude runs in <FLOTILLA_HOME>/sessions/<n>, created by flotilla."""
    flotilla.start_server(CLAUDE_FOO="1")
    n = flotilla.name()
    assert not (flotilla.home / "sessions" / n).exists()
    r = flotilla.cli("new", n, "--prompt", "say hi")
    assert r.returncode == 0, r.stderr
    assert flotilla.wait_fake(f"flotilla_{n}", timeout=20)["cwd"] == str(flotilla.home / "sessions" / n)


def test_new_claude_env_has_flotilla_name_and_no_claude_vars(flotilla):
    """D1: the agent's env has FLOTILLA_NAME=<n>, and none of the CLAUDE* variables of flotilla serve (CLAUDE_FOO) or
    of the CLI (CLAUDE_BAR); only the SDK's own CLAUDE_CODE_* and CLAUDE_AGENT_SDK_* ones."""
    flotilla.start_server(CLAUDE_FOO="1")
    n = flotilla.name()
    r = flotilla.cli("new", n, "--prompt", "say hi", env=flotilla.env(CLAUDE_BAR="1"))
    assert r.returncode == 0, r.stderr
    env = flotilla.wait_fake(f"flotilla_{n}", timeout=20)["env"]
    assert env.get("FLOTILLA_NAME") == n
    assert ("CLAUDE_FOO" in env, "CLAUDE_BAR" in env) == (False, False)
    assert [k for k in env if k.startswith("CLAUDE") and not k.startswith(("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_"))] == []


def test_new_without_prompt_sends_nothing(flotilla):
    """D2: flotilla new <n> with no prompt starts the session and sends Claude no message."""
    flotilla.start_server()
    n = flotilla.name()
    r = flotilla.cli("new", n)
    assert r.returncode == 0, r.stderr
    fake = flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    flotilla.wait_session(n, {"running": True})
    time.sleep(1)
    assert flotilla.sdk_inbox(fake["session_id"]) == []


def test_new_prompt_reaches_agent_byte_for_byte(flotilla):
    """D4: a prompt with quotes, $, backslashes and a newline reaches Claude as its first user message, unchanged."""
    flotilla.start_server()
    n = flotilla.name()
    prompt = 'it\'s "$HOME" \\n\nx'
    r = flotilla.cli("new", n, "--prompt", prompt)
    assert r.returncode == 0, r.stderr
    sid = flotilla.wait_fake(f"flotilla_{n}", timeout=20)["session_id"]
    wait_for(lambda: flotilla.sdk_inbox(sid), 15)
    assert flotilla.sdk_inbox(sid) == [prompt]


def test_new_refuses_existing_running_flotilla_session(flotilla):
    """D5: flotilla new <n> while session <n> is running is refused with exit 2 ('the name <n> is taken'), no event appended."""
    flotilla.start_server()
    n = flotilla.name()
    assert flotilla.cli("new", n).returncode == 0
    flotilla.wait_fake(f"flotilla_{n}", timeout=20)
    flotilla.wait_session(n, {"running": True})
    before = flotilla.session_news()
    r = flotilla.cli("new", n)
    assert (r.returncode, r.stderr.strip()) == (2, f"refused: the name {n} is taken")
    assert flotilla.session_news() == before


def test_new_refuses_bad_names(flotilla):
    """D6 as changed by round2 N1: W_1, _x, -x, empty and a 49-character name are refused with the name rule, exit 2."""
    flotilla.start_server()
    long49 = flotilla.name().ljust(49, "b")
    for bad in [f"W_{flotilla.token}", f"_{flotilla.token}", f"-{flotilla.token}", "", long49]:
        r = flotilla.cli("new", bad)
        assert (r.returncode, r.stderr.strip()) == (2, NAME_RULE), bad
    assert flotilla.session_news() == []


def test_new_accepts_48_character_name(flotilla):
    """D6: a 48-character name is accepted."""
    flotilla.start_server()
    n = flotilla.name().ljust(48, "b")
    r = flotilla.cli("new", n)
    assert (r.returncode, r.stdout.strip()) == (0, started(flotilla, n)), r.stderr


def test_new_refused_inside_a_flotilla_session(flotilla):
    """D7: flotilla new with FLOTILLA_NAME set in the CLI env is refused, exit 2."""
    flotilla.start_server()
    r = flotilla.cli("new", flotilla.name(), env=flotilla.env(FLOTILLA_NAME="w1"))
    assert (r.returncode, r.stderr.strip()) == (2, "refused: only the user runs flotilla new")
    assert flotilla.session_news() == []


def test_new_without_server_says_start_it(flotilla):
    """D8: flotilla new with no flotilla serve running prints the hint and exits 1."""
    r = flotilla.cli("new", flotilla.name())
    assert (r.returncode, r.stderr.strip()) == (1, "flotilla serve is not running; start it with flotilla up")
