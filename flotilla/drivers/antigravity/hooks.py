"""Install the Antigravity mid-turn hook plugin."""

import json
import os
import sys
from contextlib import suppress
from pathlib import Path

from .common import _write_atomic

_MIDTURN_HOOK_SCRIPT = """import json
import os
import socket
import sys

TIMEOUT_SECONDS = 2.0


def _pre_tool_use_timeout() -> float:
    try:
        base = float(os.environ.get("FLOTILLA_GUARDRAIL_CHECK_SECONDS", "2.0"))
    except ValueError:
        base = 2.0
    return max(2.0, base) + 2.0


def main() -> None:
    sock_path = os.environ.get("FLOTILLA_AGY_MIDTURN_SOCK", "")
    if not sock_path:
        print("{}")
        return
    pre_tool_use = "--pre-tool-use" in sys.argv[1:]
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        hook = "PreToolUse" if pre_tool_use else "Stop" if "--stop" in sys.argv else None
        wire = {"_hook": hook, "payload": payload} if hook else payload
        req_line = (json.dumps(wire, ensure_ascii=False) + "\\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_pre_tool_use_timeout() if pre_tool_use else TIMEOUT_SECONDS)
            sock.connect(sock_path)
            sock.sendall(req_line)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                nl = chunk.find(b"\\n")
                if nl != -1:
                    chunks.append(chunk[:nl])
                    break
                chunks.append(chunk)
        resp_raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not resp_raw:
            print("{}")
            return
        parsed = json.loads(resp_raw)
        if not isinstance(parsed, dict):
            print("{}")
            return
        print(json.dumps(parsed, ensure_ascii=False))
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
"""


def _write_if_changed(path: Path, content: str, mode: int = 0o644) -> None:
    with suppress(FileNotFoundError):
        if path.read_text(encoding="utf-8") == content:
            return
    _write_atomic(path, content, mode)


def _install_midturn_hook_plugin() -> None:
    home_env = os.environ.get("HOME")
    home = Path(home_env).expanduser() if home_env else Path.home()
    plugin_dir = home / ".gemini" / "config" / "plugins" / "flotilla-midturn"
    plugin_json = (
        json.dumps({"name": "flotilla-midturn", "version": "1.0.0"}, indent=2) + "\n"
    )

    def command(flag: str = "") -> dict:
        """Run the hook only inside a flotilla ACP process."""
        script = (
            'if [ -z "${FLOTILLA_AGY_MIDTURN_SOCK:-}" ]; then '
            "printf '{}'; exit 0; fi; "
            f'exec "{sys.executable}" -I ./hook.py{flag}'
        )
        return {
            "type": "command",
            "command": script,
            "timeout": 6 if flag == " --pre-tool-use" else 5,
        }

    hooks = {
        "PreInvocation": [command()],
        "Stop": [command(" --stop")],
        "PreToolUse": [{"matcher": ".*", "hooks": [command(" --pre-tool-use")]}],
    }
    hooks_json = json.dumps({"flotilla-midturn": hooks}, indent=2) + "\n"
    with suppress(OSError):
        plugin_dir.mkdir(parents=True, exist_ok=True)
        _write_if_changed(plugin_dir / "plugin.json", plugin_json, mode=0o644)
        _write_if_changed(plugin_dir / "hooks.json", hooks_json, mode=0o644)
        _write_if_changed(plugin_dir / "hook.py", _MIDTURN_HOOK_SCRIPT, mode=0o755)
