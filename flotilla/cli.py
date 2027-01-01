"""Command line: flotilla new, rename, reload, resume, clear, snapshots, handoff, restore, send, chat, questions, answer, passwd, up, down, serve, export, client-errors, mcp-tools, runner; flotilla.coordination.talk runs graph, card and board."""

import asyncio
import json
import os
import re
import socket
import sqlite3
import sys
import termios
import time
from contextlib import closing
from pathlib import Path

from flotilla.infra import client_errors
from flotilla.infra.host import (
    live_pid,
    proc_matches,
    proc_start_ticks,
    read_pid_file,
    serve_pid_path,
    socket_peer_pid,
    spawn_detached,
    terminate_pid,
    unlink_pid_file,
)
from flotilla.infra.persistence import atomic_write
from flotilla.infra.timing import seconds
from flotilla.lifecycle.agents import EFFORTS, ROLES
from flotilla.log import SELECT_EVENTS, parse_ts
from flotilla.safety.auth import hash_password
from flotilla.server import CLI_FIELDS, NAME, NAME_RULE, Config, make_state

_SYNTAX = """new <name> [--dir DIR] [--prompt TEXT] [--summary TEXT] [--model M] [--effort E]
                [--speaks-to a,b] [--repo PATH] [--role ROLE] [--driver NAME]
import <path> [--driver claude|codex|opencode|antigravity] [--session-id ID] [--name NAME] [--workspace WORKSPACE] [--summary TEXT]
rename <old> <new>
reload <name> --yes
forget <name> --yes
resume <name>
clear <name> --yes [--prompt TEXT] [--interrupt] [--compact]
switch-agent <name> --driver claude|antigravity|codex|opencode [--model M] [--effort E] --yes [--prompt TEXT] [--interrupt] [--no-state-packet]
snapshots <name>
handoff <name> [version]
restore <name> <version> --yes [--interrupt]
send <name> [<text>]
chat <name> [--last N] [--follow]
run --name NAME [--stall MINUTES] [--unit UNIT] [--parser MODE] [--log PATH] [--after ID] [--after-any] [--cwd DIR] -- CMD [ARG ...]
run-status ID --state STATE [--note TEXT] [--done N] [--total N] [--unit TEXT] [--rate TEXT] [--eta TEXT] [--eta-seconds N] [--pause-reason TEXT] [--summary JSON]
questions
answer <id> <option number or text>
retro [--hours N] [--json]
workspaces [--conflicts] [--stale] [--json]
passwd
up
down
deploy-notice [--text TEXT]
deploy [<branch>] [--message TEXT] [--repo PATH] [--bind HOST] [--port PORT] [--push] [--prune-worktree] [--no-restart] [--dry-run] [--yes] [--json]
land [<branch>] [--message TEXT] [--repo PATH] [--bind HOST] [--port PORT] [--push] [--prune-worktree] [--no-restart] [--dry-run] [--yes] [--json]
doctor [--json]
trim-decision-log [<path>] [--keep N] [--max-kb KB] [--archive PATH] [--dry-run] [--json]
serve
export
client-errors [--since TS] [--limit N]
mcp-tools [--role ROLE]
runner [--driver NAME] <session id> [--resume] [--model M] [--effort E] [--append-file F] [--role ROLE]
                [--add-dirs DIR:DIR] [--prompt TEXT] [--prompt-file FILE]
graph [add|rm <a> <b>]
graph manages <a> <b> on|off
card add <title> [--spec PATH] | flotilla card list
board"""
# How long flotilla up waits for serve to answer, and flotilla down waits for serve to stop.
UP_SECONDS = seconds("FLOTILLA_UP_SECONDS", 30)
DOWN_SECONDS = seconds("FLOTILLA_DOWN_SECONDS", 10)
# How many lines flotilla client-errors prints without --limit.
CLIENT_ERRORS_LIMIT = 50


# Continuation lines belong to the preceding command, including in help output.
_COMMANDS = re.split(r"\n(?=\S)", _SYNTAX)
USAGE = "usage: flotilla " + "\n       flotilla ".join(_COMMANDS)
OPTIONS = {}
for syntax in _COMMANDS:
    flags = OPTIONS.setdefault(syntax.split()[0], {})
    for flag, metavar in re.findall(r"(--[a-z-]+)( [A-Za-z])?", syntax):
        flags[flag] = bool(metavar)
DEPLOY_OPTIONS = OPTIONS["deploy"]
POSITIONALS = {
    **{cmd: (len(fields), len(fields)) for cmd, fields in CLI_FIELDS.items()},
    **dict.fromkeys(("new", "runner", "run-status"), (1, 1)),
    **dict.fromkeys(("deploy", "land", "trim-decision-log"), (0, 1)),
    **dict.fromkeys(("send", "handoff", "card"), (1, 2)),
    "graph": (0, 4),
}
_CONFIRM = {
    "reload": "reload ends the session's background tasks; rerun with --yes",
    "forget": "forget removes a stopped session from the board; rerun with --yes",
    "clear": "Safe compact needs --yes",
    "restore": "restore needs --yes",
}
_USER_ONLY = {
    "deploy-notice": "announces a deploy",
    "rename": "renames sessions",
    "import": "imports sessions",
    **dict.fromkeys(("clear", "restore", "snapshots"), "runs flotilla reload"),
    **{
        cmd: f"runs flotilla {cmd}"
        for cmd in [
            "reload",
            "forget",
            "resume",
            "switch-agent",
            "send",
            "answer",
            "new",
            "down",
            "export",
        ]
    },
}


def _option_values(command, options):
    """Translate declared flags into keyword arguments, including absent defaults."""
    return {
        flag[2:].replace("-", "_"): options.get(flag)
        if takes_value
        else flag in options
        for flag, takes_value in OPTIONS[command].items()
    }


def _socket_command(config, command, positionals, options):
    """Build the socket payload from the declared positional fields and flags."""
    request = {
        "op": command,
        **dict(zip(CLI_FIELDS[command], positionals)),
        **_option_values(command, options),
    }
    request.pop("yes", None)
    request.pop("no_state_packet", None)
    if "--compact" not in options:
        request.pop("compact", None)

    if command == "rename" and not NAME.fullmatch(request["new"]):
        return refuse(NAME_RULE)
    if command == "switch-agent":
        if "--yes" not in options:
            return refuse("switch-agent needs --yes")
        from flotilla.drivers import DRIVERS

        if request["driver"] not in DRIVERS:
            return refuse(f"--driver must be one of {', '.join(DRIVERS)}")
        request["include_state_packet"] = "--no-state-packet" not in options
    elif command == "send" and "text" not in request:
        request["text"] = sys.stdin.read()
    elif command == "retro" and "--hours" in options:
        try:
            request["hours"] = int(options["--hours"])
        except ValueError:
            return refuse("--hours must be an integer")
    elif command == "chat":
        try:
            last = int(options.get("--last", 20))
            if last < 0:
                raise ValueError
        except ValueError:
            return refuse("--last must be a non-negative integer")
        if request["follow"]:
            return follow_chat(config, request["name"], last)
        request["last"] = last
    elif command == "import":
        if not request["path"].strip():
            return refuse("path is required")
        if request["name"] and not NAME.fullmatch(request["name"]):
            return refuse(NAME_RULE)
        request["path"] = os.path.abspath(os.path.expanduser(request["path"]))
    elif command == "deploy-notice":
        request["text"] = options.get("--text", "")
        code = send(config, request)
        if code == 0:
            time.sleep(3)
        return code
    return send(config, request)


def main(argv: list[str] | None = None) -> int:
    """Run a flotilla command and return its exit code."""
    argv = sys.argv[1:] if argv is None else argv
    child = []
    if argv and argv[0] == "run":
        if "--" not in argv or argv.index("--") == len(argv) - 1:
            return refuse("run needs -- CMD [ARG ...]")
        split = argv.index("--")
        argv, child = argv[:split], argv[split + 1 :]
    from flotilla.coordination import talk  # It imports this module, so only here.

    in_session = "FLOTILLA_NAME" in os.environ or "FLOTILLA_ID" in os.environ
    if argv and argv[0] in ("graph", "card", "board"):
        return talk.run(argv, Config.from_env(load_local=not in_session))
    if len(argv) == 1 and argv[0] not in OPTIONS:
        from flotilla.drivers import DRIVERS

        for cls in DRIVERS.values():
            if hook := cls.CLI_HOOKS.get(argv[0]):
                return hook()
    parsed = parse(argv)
    if parsed is None:
        print(USAGE, file=sys.stderr)
        return 2
    command, positionals, options = parsed
    config = Config.from_env(
        load_local=command in ("up", "serve", "deploy", "land")
        or (not in_session and command not in ("runner", "mcp-tools"))
    )
    if command in ("run", "run-status"):
        from flotilla.telemetry.run_command import launch, update

        if not os.environ.get("FLOTILLA_ID"):
            return refuse("FLOTILLA_ID is required")
        values = {
            k: v for k, v in _option_values(command, options).items() if v is not None
        }
        try:
            if command == "run-status":
                result = update(config.state, positionals[0], values)
            else:
                result = launch(config.state, child, values)
        except ValueError as error:
            return refuse(str(error))
        except OSError:
            return refuse("could not start run or contact serve")
        print(json.dumps(result))
        return 0
    if command in _CONFIRM and "--yes" not in options:
        return refuse(_CONFIRM[command])
    if command in _USER_ONLY and "FLOTILLA_NAME" in os.environ:
        return refuse(f"only the user {_USER_ONLY[command]}")
    if command in CLI_FIELDS:
        return _socket_command(config, command, positionals, options)
    if command == "new":
        name = positionals[0]
        if not NAME.fullmatch(name):
            return refuse(NAME_RULE)
        request = new_request(name, options)
        return refuse(request) if isinstance(request, str) else send(config, request)
    local = {
        "passwd": lambda: passwd(config),
        "up": lambda: up(config),
        "down": lambda: down(config),
        "export": lambda: export(config),
        "doctor": lambda: run_doctor_cli(options),
        "client-errors": lambda: print_client_errors(config, options),
        "trim-decision-log": lambda: run_trim_decision_log_cli(positionals, options),
        "deploy": lambda: run_deploy_cli(config, positionals, options),
    }
    if action := local.get("deploy" if command == "land" else command):
        return action()
    if command == "mcp-tools":
        from flotilla.coordination.mcp_tools import (
            run as run_tools,
        )  # The mcp SDK loads only here.

        return run_tools(config, options.get("--role", "worker"))
    if command == "runner":
        if error := _agent_error(options):
            return refuse(error)
        from flotilla.drivers import DRIVERS

        driver = options.get("--driver", "claude")
        if driver not in DRIVERS:
            return refuse(f"unknown driver {driver}; drivers: {', '.join(DRIVERS)}")
        from flotilla.runner import run

        return run(config, positionals[0], options)
    from flotilla.app import serve  # FastAPI and uvicorn load only for flotilla serve.

    return asyncio.run(serve(config))


def _normalize_cli_repo(repo: str) -> str:
    """Expand local repo paths while passing remote URLs and GitLab paths verbatim."""
    if repo.startswith(("/", "./", "../", "~")) or Path(repo).expanduser().exists():
        return os.path.abspath(os.path.expanduser(repo))
    return repo


def _agent_error(options):
    """Validate shared runner and session options in command-line order."""
    for key, choices in (("effort", EFFORTS), ("role", ROLES)):
        value = options.get("--" + key)
        if value is not None and value not in choices:
            return f"{key} must be one of {', '.join(choices)}"


def new_request(name: str, options: dict) -> dict | str:
    """Return the flotilla new request for the socket, or the reason to refuse its options; a Claude session's model defaults to opus, as on the page."""
    if error := _agent_error(options):
        return error
    from flotilla.drivers import DRIVERS, Driver

    request = _option_values("new", options)
    request["driver"] = options.get("--driver", "claude")
    if not request["model"]:
        request["model"] = DRIVERS.get(request["driver"], Driver).DEFAULT_MODEL
    if "--summary" not in options:
        del request["summary"]
    if request["dir"] is not None:
        request["dir"] = os.path.abspath(os.path.expanduser(request["dir"]))
    if request["repo"] is not None:
        request["repo"] = _normalize_cli_repo(request["repo"])
    speaks = request["speaks_to"]
    request["speaks_to"] = (
        [part for part in speaks.split(",") if part] if speaks else None
    )
    return {"op": "new", "name": name, **request}


def parse(argv: list[str]) -> tuple[str, list[str], dict] | None:
    """Parse argv, consuming the next item as an option value even when it starts with a dash."""
    if not argv or argv[0] not in OPTIONS:
        return None
    command, args = argv[0], iter(argv[1:])
    required, wanted = POSITIONALS.get(command, (0, 0))
    flags = OPTIONS[command]
    positionals, options = [], {}
    for item in args:
        if item in flags:
            try:
                options[item] = next(args) if flags[item] else True
            except StopIteration:
                return None
        elif len(positionals) < wanted:
            positionals.append(item)
        else:
            return None
    return (command, positionals, options) if len(positionals) >= required else None


def _failure(message):
    """Report a runtime failure on stderr."""
    print(message, file=sys.stderr)
    return 1


def refuse(reason: str) -> int:
    """Print the refusal and return its exit code."""
    print(f"refused: {reason}", file=sys.stderr)
    return 2


SERVE_DOWN = "flotilla serve is not running; start it with flotilla up"
SERVE_FAILED = "flotilla serve failed on this request; see state/serve.log"


def send(config: Config, request: dict, *, follow=False) -> int:
    """Print one socket reply or stream replies until disconnected."""
    failure = SERVE_FAILED
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(config.state / "flotilla.sock"))
            connection.sendall(json.dumps(request).encode() + b"\n")
            reader = connection.makefile()
            while line := reader.readline():
                response = json.loads(line)
                code, message = response["code"], response["message"]
                if message or (follow and code != 0):
                    print(
                        message,
                        file=sys.stderr if code != 0 else sys.stdout,
                        flush=follow and code == 0,
                    )
                if code != 0 or not follow:
                    return code
                failure = "flotilla serve disconnected"
    except (FileNotFoundError, ConnectionRefusedError):
        return _failure(SERVE_DOWN)
    except (ConnectionResetError, BrokenPipeError):
        if not follow:
            raise
    except KeyboardInterrupt:
        if not follow:
            raise
        return 0
    return _failure(failure)


def follow_chat(config: Config, name: str, last: int) -> int:
    """Stream a session's chat from flotilla serve."""
    request = {"op": "chat", "name": name, "last": last, "follow": True}
    return send(config, request, follow=True)


def read_secret(prompt: str) -> str:
    """Read one line from the terminal on stdin without echo."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    quiet = old[:]
    quiet[3] &= ~termios.ECHO
    print(prompt, end="", file=sys.stderr, flush=True)
    termios.tcsetattr(fd, termios.TCSANOW, quiet)
    try:
        line = sys.stdin.readline()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)
        print(file=sys.stderr)
    return line.rstrip("\r\n")


def passwd(config: Config) -> int:
    """Ask for the board password twice and store its hash in state/passwd."""
    if not sys.stdin.isatty():
        return refuse("flotilla passwd needs a terminal")
    password = read_secret("password: ")
    if not password:
        return _failure("empty password")
    if read_secret("again: ") != password:
        return _failure("passwords differ")
    state = make_state(config)
    atomic_write(state / "passwd", hash_password(password) + "\n", mode=0o600)
    print("password set")
    return 0


def export(config: Config) -> int:
    """Print every event of state/flotilla.db as one compact JSON line, in seq order, reading the db read-only; nothing without a db."""
    if not config.db.exists():
        return 0
    with closing(sqlite3.connect(f"{config.db.as_uri()}?mode=ro", uri=True)) as db:
        for (text,) in db.execute(SELECT_EVENTS):
            sys.stdout.write(text + "\n")
    return 0


def print_client_errors(config: Config, options: dict) -> int:
    """Print the newest lines of state/client-errors.log and its rotated files, oldest first: at most --limit (50), from --since on."""
    try:
        limit = int(options.get("--limit", CLIENT_ERRORS_LIMIT))
        since = parse_ts(options["--since"]) if "--since" in options else None
    except ValueError:
        return refuse("--since takes an ISO time and --limit a number")
    if limit < 1:
        return refuse("--limit must be at least 1")
    shown = [
        line
        for line in client_errors.lines(config.state)
        if since is None or json.loads(line)["ts"] >= since
    ]
    for line in shown[-limit:]:
        print(line)
    return 0


def up(config: Config) -> int:
    """Start flotilla serve detached with this environment and wait until it answers."""
    pid_path = serve_pid_path(config)
    if live_pid(pid_path, tokens=("flotilla", "serve")) is not None or serve_answers(
        config
    ):
        return refuse("flotilla serve already runs")
    log = make_state(config) / "serve.log"
    proc = spawn_detached(
        [sys.executable, "-P", "-m", "flotilla", "serve"],
        log_path=log,
        pid_path=pid_path,
        cmd="serve",
        scope_unit=None,
    )
    proc_start = proc_start_ticks(proc.pid)
    deadline = time.monotonic() + UP_SECONDS
    while not (serve_answers(config) and http_answers(config)):
        if proc.poll() is not None or time.monotonic() > deadline:
            if proc.poll() is None:
                terminate_pid(
                    proc.pid,
                    start=proc_start,
                    tokens=("flotilla", "serve"),
                    timeout=2.0,
                    kill_timeout=2.0,
                )
            unlink_pid_file(pid_path, expected_pid=proc.pid)
            return _failure(f"flotilla serve did not start; see {log}")
        time.sleep(0.1)
    port, bind = config.port, config.bind
    if bind == "127.0.0.1":
        print(
            f"started flotilla serve; board on http://127.0.0.1:{port}, "
            f"from your machine: ssh -L {port}:127.0.0.1:{port} {socket.gethostname()}"
        )
    else:
        print(f"started flotilla serve; board on http://{bind}:{port}")
    return 0


def down(config: Config) -> int:
    """Stop the running flotilla serve cleanly via serve.pid or SO_PEERCRED."""
    pid_path = serve_pid_path(config)
    sock_path = config.state / "flotilla.sock"
    recorded = read_pid_file(pid_path)
    tokens = ("flotilla", "serve")
    pid, start = recorded or (None, None)
    if pid is None or not proc_matches(pid, start=start, tokens=tokens):
        pid = socket_peer_pid(sock_path)
        if pid is not None and proc_matches(pid, tokens=tokens):
            start = proc_start_ticks(pid)
        else:
            pid = None
    if pid is None:
        pid_path.unlink(missing_ok=True)
        print("flotilla serve is not running")
        return 0
    outcome = terminate_pid(
        pid, start=start, tokens=tokens, timeout=DOWN_SECONDS, kill_timeout=5.0
    )
    if outcome in ("gone", "terminated", "killed"):
        unlink_pid_file(pid_path, expected_pid=pid)
        if outcome == "gone":
            print("flotilla serve is not running")
        else:
            if outcome == "killed" or not serve_answers(config):
                sock_path.unlink(missing_ok=True)
            print("stopped flotilla serve")
        return 0
    return _failure(f"flotilla serve (pid {pid}) did not stop within {DOWN_SECONDS:g}s")


def http_answers(config: Config) -> bool:
    """Return whether flotilla serve accepts a TCP connection on its HTTP port."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(config.bind, config.bind)
    try:
        with socket.create_connection((host, config.port), timeout=0.5):
            return True
    except OSError:
        return False


def serve_answers(config: Config) -> bool:
    """Return whether flotilla serve accepts a connection on its socket."""
    with socket.socket(socket.AF_UNIX) as connection:
        try:
            connection.connect(str(config.state / "flotilla.sock"))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    return True


def run_doctor_cli(options: dict) -> int:
    """Run flotilla doctor offline and report required, driver, and optional tools."""
    from flotilla.infra.doctor import doctor_ok, format_doctor_report, probe_tools

    tools = probe_tools()
    ok = doctor_ok(tools)
    print(
        json.dumps({"ok": ok, "tools": tools})
        if "--json" in options
        else format_doctor_report(tools)
    )
    return 0 if ok else 1


def run_deploy_cli(config: Config, positionals: list[str], options: dict) -> int:
    """Run flotilla deploy / land from CLI arguments."""
    from flotilla.infra.deploy_cmd import (
        DeployOptions,
        format_deploy_report,
        run_deploy,
    )

    try:
        port = int(options["--port"]) if "--port" in options else None
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        return refuse("--port must be an integer between 1 and 65535")
    values = _option_values("deploy", options)
    values["port"] = port
    values["as_json"] = values.pop("json")
    if values["repo"] is not None:
        values["repo"] = Path(values["repo"]).expanduser()
    opts = DeployOptions(branch=positionals[0] if positionals else None, **values)
    code, result = run_deploy(config, opts)
    if opts.as_json:
        print(json.dumps(result))
    elif code == 0:
        print(format_deploy_report(result))
    else:
        error = result.get("error") or "deploy failed"
        if code == 2:
            return refuse(error)
        print(error, file=sys.stderr)
    return code


def run_trim_decision_log_cli(positionals: list[str], options: dict) -> int:
    """Run flotilla trim-decision-log from CLI arguments."""
    from flotilla.lifecycle.decision_log import trim_decision_log

    values = _option_values("trim-decision-log", options)
    for key in ("keep", "max_kb"):
        if values[key] is not None:
            try:
                values[key] = int(values[key])
            except ValueError:
                return refuse(f"--{key.replace('_', '-')} must be a positive integer")
    target = (
        Path(positionals[0]).expanduser()
        if positionals
        else Path.cwd() / "decision_log.md"
    )
    archive = values.pop("archive")
    values["archive_path"] = Path(archive).expanduser() if archive is not None else None
    as_json = values.pop("json")
    try:
        result = trim_decision_log(target, **values)
    except (ValueError, FileNotFoundError) as err:
        return refuse(str(err))
    if as_json:
        print(json.dumps(result))
    else:
        prefix = "[dry-run] " if result["dry_run"] else ""
        print(
            f"{prefix}{result['archived']} archived, {result['retained']} retained "
            f"({result['before_bytes']} -> {result['after_bytes']} bytes); "
            f"archive: {result['archive_path']}"
        )
    return 0
