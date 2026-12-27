"""specs/alert-user.md D14, the page's constants and defaults, run through node the way tests/test_auto_continue_frontend.py
runs the sessions model: the modules load with their real relative imports, packages are inert proxies (TZ=UTC).

The toast, the bell and the drawer render in the browser and are not tested here.
"""

import json
import os
import shutil
import subprocess

import pytest
from conftest import REPO
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE, TS_DIR

# The preamble of test_sessions_table, with the build-time global that the deploy provider reads (vite defines it
# at build time; the node run has no build) given a stub value.
PREAMBLE = NODE_PREAMBLE.replace(
    "window: fakeProxy,", '__FLOTILLA_VERSION__: { build: "test", commit: "test" }, window: fakeProxy,', 1)

FRONTEND = REPO / "frontend"
NOTIFY = FRONTEND / "src" / "entities" / "notify"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")


def run_node(body: str, args: dict):
    script = (
        f"const MODEL = {json.dumps(str(NOTIFY / 'model.ts'))};\n"
        f"const TOASTS = {json.dumps(str(NOTIFY / 'Toasts.tsx'))};\n"
        f"const PREFS = {json.dumps(str(NOTIFY / 'prefs.ts'))};\n"
        f"const ARGS = {json.dumps(args)};\n"
        + PREAMBLE
        + "\n"
        + body
    )
    proc = run_node_eval(script, FRONTEND, tz="UTC")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_d14_agent_alert_is_a_user_alert_kind_and_a_telegram_kind():
    """D14: USER_ALERT_KINDS and TELEGRAM_KINDS in model.ts contain 'agent_alert'."""
    body = r"""
const model = loadModule(MODEL);
console.log(JSON.stringify({
  user: Array.from(model.USER_ALERT_KINDS),
  telegram: Array.from(model.TELEGRAM_KINDS),
}));
"""
    got = run_node(body, {})
    assert "agent_alert" in got["user"], got
    assert "agent_alert" in got["telegram"], got


@needs_node
def test_d14_agent_alert_title_is_alert_and_its_color_is_error():
    """D14: ALERT_TITLES.agent_alert is 'ALERT', and alertColor gives 'error' for an agent_alert (its toast stays until
    closed on a phone)."""
    body = r"""
const toasts = loadModule(TOASTS);
const alert = {
  id: "ua1", kind: "agent_alert", session: "w1", text: "Backfill finished", data: {},
  seen: false, resolved: false, seen_ts: null, resolved_ts: null, ts: "2026-11-24T19:00:00Z",
};
console.log(JSON.stringify({
  title: toasts.ALERT_TITLES.agent_alert ?? null,
  color: toasts.alertColor(alert) ?? null,
}));
"""
    got = run_node(body, {})
    assert got["title"] == "ALERT", got
    assert got["color"] == "error", got


@needs_node
def test_d14_default_prefs_have_agent_alert_on():
    """D14: the default notification prefs have alerts.agent_alert true (no saved settings: the defaults)."""
    body = r"""
// useSyncExternalStore is a React hook; outside a render it just reads the store's current value.
React.useSyncExternalStore = (_subscribe, getSnapshot) => getSnapshot();
const prefs = loadModule(PREFS);
console.log(JSON.stringify({ agent_alert: prefs.useNotifyPrefs().alerts.agent_alert ?? null }));
"""
    got = run_node(body, {})
    assert got["agent_alert"] is True, got
