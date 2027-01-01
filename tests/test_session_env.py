"""Session environment: serve-only variables (FLOTILLA_BIND, FLOTILLA_PORT, FLOTILLA_TELEGRAM_TOKEN,
FLOTILLA_TELEGRAM_API) stay in serve;
FLOTILLA_HOME is passed on, and each session gets its own FLOTILLA_NAME and FLOTILLA_ID."""

from conftest import needs_screen
from ctl_fixtures import events_of, new_idle, start

SERVE_ONLY = (
    "FLOTILLA_BIND",
    "FLOTILLA_PORT",
    "FLOTILLA_TELEGRAM_TOKEN",
    "FLOTILLA_TELEGRAM_API",
    "FLOTILLA_TELEGRAM_CHAT_ID",
)


def serve_env(monkeypatch, tmp_path):
    home = str(tmp_path / "home")
    monkeypatch.setenv("FLOTILLA_HOME", home)
    monkeypatch.setenv("FLOTILLA_BIND", "10.1.2.3")
    monkeypatch.setenv("FLOTILLA_PORT", "18005")
    monkeypatch.setenv("FLOTILLA_TELEGRAM_TOKEN", "123456:not-a-real-token")
    monkeypatch.setenv("FLOTILLA_TELEGRAM_API", "http://127.0.0.1:9")
    monkeypatch.setenv("FLOTILLA_TELEGRAM_CHAT_ID", "-1001234567890")
    return home


def test_session_env_drops_serve_only_variables(monkeypatch, tmp_path):
    """Session environment: with FLOTILLA_BIND, FLOTILLA_PORT, FLOTILLA_TELEGRAM_TOKEN and FLOTILLA_TELEGRAM_API in
    serve's environment, session_env() has none of them."""
    serve_env(monkeypatch, tmp_path)
    from flotilla.server import session_env
    env = session_env()
    assert sorted(k for k in env if k in SERVE_ONLY) == []


def test_session_env_keeps_flotilla_home(monkeypatch, tmp_path):
    """Session environment: FLOTILLA_HOME from serve's environment is kept as it is."""
    home = serve_env(monkeypatch, tmp_path)
    from flotilla.server import session_env
    assert session_env().get("FLOTILLA_HOME") == home


@needs_screen
def test_started_session_sees_no_serve_only_variables(ctl):
    """Session environment: a session started by a serve that has FLOTILLA_BIND, FLOTILLA_PORT,
    FLOTILLA_TELEGRAM_TOKEN and FLOTILLA_TELEGRAM_API has none of them; it has serve's FLOTILLA_HOME and its own FLOTILLA_NAME and FLOTILLA_ID."""
    start(ctl, FLOTILLA_BIND="127.0.0.1", FLOTILLA_TELEGRAM_TOKEN="123456:not-a-real-token",
          FLOTILLA_TELEGRAM_API="http://127.0.0.1:9", FLOTILLA_TELEGRAM_CHAT_ID="-1001234567890")
    n, fake = new_idle(ctl)
    env = fake["env"]
    [sid] = [e["id"] for e in events_of(ctl, "session_new") if e["name"] == n]
    assert sorted(k for k in env if k in SERVE_ONLY) == []
    assert (env.get("FLOTILLA_HOME"), env.get("FLOTILLA_NAME"), env.get("FLOTILLA_ID")) == (str(ctl.home), n, sid)
