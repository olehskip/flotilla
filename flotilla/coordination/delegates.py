"""Manage delegate runs and enforce read/edit access rules."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from flotilla.drivers import DELEGATE_DRIVERS, DRIVERS, Driver  # noqa: F401 - re-export DELEGATE_DRIVERS
from flotilla.drivers.base import (
    EventSink,
    PermissionPolicy,
    format_delegate_answer_with_status,
)
from flotilla.drivers.claude import claude_permission_decision  # noqa: F401 - public compatibility import
from flotilla.infra import shell
from flotilla.infra.paths import within_any
from flotilla.infra.persistence import atomic_write
from flotilla.infra.shell import flags as _flags
from flotilla.infra.timing import seconds as env_seconds
from flotilla.safety.shell_policy import Command, git_options, pipeline
from flotilla.safety.shell_policy import token_path as _resolve_token_path

VALID_ACCESS = ("full", "edit", "read")
DEFAULT_ACCESS = "full"
DEFAULT_TIMEOUT_MINUTES = 30
MAX_TIMEOUT_MINUTES = 240
MAX_WAIT_SECONDS = 600
DELEGATE_STOP_WAIT_SECONDS = 6.0
PROMPT_HEAD_CHARS = 300
ANSWER_HEAD_CHARS = 300
ALERT_ANSWER_BYTES = 8192


READ_TOOLS = _flags(
    "read_file view_file view_file_outline view_code_item view_content_chunk list_dir find_by_name grep_search"
)
READ_KINDS = _flags("read search")
READ_COMMANDS = _flags(
    "ls cat rg grep find head tail wc sort uniq cut tr basename dirname pwd"
)
READ_GIT_SUBS = _flags("log show diff status")
GIT_GLOBAL_VALUE_FLAGS = _flags(
    "-c -C --git-dir --work-tree --namespace --super-prefix --exec-path --config-env"
)
READ_GIT_GLOBAL_ALLOW = _flags("--no-pager -P --literal-pathspecs")
READ_GIT_SUB_FLAGS = _flags("""-p --patch --stat --numstat --shortstat --summary --name-only --name-status --oneline --graph --decorate
--no-decorate --all --branches --tags --remotes --merges --no-merges --first-parent --follow --reverse
--abbrev-commit --no-abbrev-commit --cached --staged --no-index --check --quiet -q --short -s -b --branch
--porcelain --ignored -u --color --no-color --word-diff --no-renames -M -C --find-renames --find-copies -w
--ignore-all-space --ignore-space-change --no-ext-diff""")
READ_GIT_SUB_VALUE_FLAGS = _flags("""-n --max-count -S -G --pickaxe-all -U --unified --format --pretty --date --grep --author --committer --since
--until --after --before --abbrev --word-diff-regex --color --diff-filter -u --untracked-files --relative
--src-prefix --dst-prefix""")
FIND_SAFE_FLAGS = _flags("""-name -iname -path -ipath -regex -iregex -type -maxdepth -mindepth -size -mtime -ctime -atime -mmin -cmin -amin
-newer -perm -user -group -empty -links -samefile -inum -not -and -or -a -o -true -false -print -print0 -prune
-L -H -P -xdev -mount -depth""")
FIND_VALUE_FLAGS = _flags("""-name -iname -path -ipath -regex -iregex -type -maxdepth -mindepth -size -mtime -ctime -atime -mmin -cmin -amin
-newer -perm -user -group -links -samefile -inum""")


# Short switches, short value options, long switches, long value options, numeric shorthand.
def _spec(
    short: str,
    values: str = "",
    switches: str = "",
    options: str = "",
    numeric: bool = False,
):
    """Describe the permitted options of a read-only command."""
    return short, values, _flags(switches), _flags(options), numeric


_LINES = _spec("qv", "nc", "--quiet --silent --verbose", "--lines --bytes", True)
READ_FLAG_SPECS = {
    "ls": _spec(
        "laRtrS1dhFikmnpqsuvx",
        "",
        "--all --almost-all --human-readable --recursive --reverse "
        "--directory --classify --inode --numeric-uid-gid --size",
        "--sort --color --time",
    ),
    "cat": _spec(
        "nbEetTsvA",
        "",
        "--number --number-nonblank --squeeze-blank --show-all --show-ends --show-tabs --show-nonprinting",
    ),
    "head": _LINES,
    "tail": _LINES,
    "wc": _spec("lwcmL", "", "--lines --words --chars --bytes --max-line-length"),
    "rg": _spec(
        "niFwvluHhosrREPaLqU",
        "efgtABCmTM",
        "--fixed-strings --ignore-case --smart-case --line-number --word-regexp --invert-match --files-with-matches "
        "--files-without-match --count --only-matching --with-filename --no-filename --hidden --no-ignore --files "
        "--heading --no-heading --multiline --json --quiet",
        "--regexp --glob --iglob --type --type-not --max-count "
        "--after-context --before-context --context --color --sort --max-depth --max-filesize --threads",
    ),
    "grep": _spec(
        "niFwvluHhosrREPaLq",
        "efABCm",
        "--fixed-strings --ignore-case --line-number --word-regexp --invert-match --files-with-matches "
        "--files-without-match --count --only-matching --with-filename --no-filename --recursive "
        "--extended-regexp --perl-regexp --quiet",
        "--regexp --max-count --after-context --before-context --context --color",
    ),
    "sort": _spec(
        "bMnrsuVz",
        "kt",
        "--dictionary-order --general-numeric-sort --human-numeric-sort --ignore-case "
        "--ignore-leading-blanks --month-sort --numeric-sort --random-sort --reverse --stable --unique "
        "--version-sort --zero-terminated --check",
        "--key --field-separator --sort",
    ),
    "uniq": _spec(
        "cdDiuz",
        "fsw",
        "--count --repeated --all-repeated --ignore-case --unique --zero-terminated",
        "--skip-fields --skip-chars --check-chars",
    ),
    "cut": _spec(
        "nsz",
        "bcdf",
        "--only-delimited --zero-terminated",
        "--bytes --characters --delimiter --fields",
    ),
    "tr": _spec("cdst", "", "--complement --delete --squeeze-repeats --truncate-set1"),
    "basename": _spec("az", "s", "--multiple --zero", "--suffix"),
    "dirname": _spec("z", "", "--zero"),
    "pwd": _spec("LP", "", "--logical --physical"),
}
DISALLOWED_EDIT_COMMANDS = _flags("sudo su doas pkill killall")
WRITE_COMMANDS = _flags("cp mv rm tee touch mkdir rmdir chmod chown ln truncate")
DELEGATE_QUESTION_REFUSAL = (
    "Delegates cannot call ask_user directly; return the question or blocker "
    "in your final delegate response to the parent session."
)
READ_EDIT_ALLOWED_MCP_TOOLS = _flags("""whoami peers inbox messages tell ask answer ack refuse alert_user track_run untrack_run runs processes
describe_process delegate_result delegates board workspaces session""")


def default_timeout_seconds() -> float:
    """Return default delegate turn timeout in seconds (30 min by default)."""
    return float(
        env_seconds("FLOTILLA_DELEGATE_DEFAULT_TIMEOUT", DEFAULT_TIMEOUT_MINUTES * 60)
    )


def max_wait_seconds() -> float:
    """Return max wait_seconds supported by delegate/delegate_send tools."""
    return float(os.environ.get("FLOTILLA_DELEGATE_MAX_WAIT", str(MAX_WAIT_SECONDS)))


def delegate_enabled(board: dict, session: dict) -> bool:
    """Return whether delegating is enabled for session after board Settings and per-session override."""
    override = session.get("delegate_agy")
    return (
        override
        if isinstance(override, bool)
        else bool(board["settings"].get("delegate_agy", True))
    )


def delegate_transcript_path(state: Path, caller_id: str, run_id: str) -> Path:
    """Return <state>/delegates/<caller_id>/<run_id>.jsonl."""
    return state / "delegates" / caller_id / f"{run_id}.jsonl"


def delegate_meta_path(state: Path, caller_id: str, run_id: str) -> Path:
    """Return <state>/delegates/<caller_id>/<run_id>.json."""
    return state / "delegates" / caller_id / f"{run_id}.json"


def save_delegate_meta(path: Path, data: dict) -> None:
    """Atomically write delegate sidecar metadata to path."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, json.dumps(data, ensure_ascii=False), strict_cleanup=True)


def load_delegate_meta(path: Path) -> dict | None:
    """Read delegate sidecar metadata JSON from path, or None if missing/invalid."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def delegate_identity(state: Path, row: dict, *, read_meta=load_delegate_meta) -> dict:
    """Return the driver and effective model as soon as the runner resolves them."""
    agent = row.get("agent") or "antigravity"
    model = row.get("model")
    if row["status"] == "running":
        meta = read_meta(delegate_meta_path(state, row["session"], row["id"]))
        if meta is not None:
            model = meta.get("model") or model
    return {
        "agent": agent,
        "model": model,
        "type": f"{agent} · {model}" if model else agent,
    }


def list_delegate_files(state: Path, caller_id: str) -> list[tuple[str, Path]]:
    """Return [(run_id, jsonl_path), ...] for delegate transcripts stored for caller_id."""
    folder = state / "delegates" / caller_id
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return []
    return [
        (n.removesuffix(".jsonl"), folder / n)
        for n in names
        if not n.startswith(".") and n.endswith(".jsonl")
    ]


def delegate_transcript_answer(state: Path, caller_id: str, run_id: str) -> str:
    """Return the last non-empty reply of the latest turn from a delegate's normalized transcript, or empty string."""
    path = delegate_transcript_path(state, caller_id, run_id)
    if not path.is_file():
        return ""
    texts: list[str] = []
    last_answer = ""
    status_note = ""
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(raw_line)
        except ValueError:
            continue
        rec_type = rec.get("type")
        msg = rec.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if rec_type == "assistant":
            texts.extend(
                str(b.get("text") or "")
                for b in content or ()
                if isinstance(b, dict) and b.get("type") == "text"
            )
            continue
        if rec_type == "user":
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                continue
            if not rec.get("internalWake"):
                last_answer = status_note = ""
                texts.clear()
                continue
            if "".join(texts).strip():
                status_note = ""
        elif rec_type == "child_wait_status":
            status_note = str(rec.get("note") or "").strip()
            if status_note:
                texts.clear()
                continue
            if not "".join(texts).strip():
                continue
        elif rec_type != "system" or rec.get("subtype") != "delegate_turn_boundary":
            continue
        last_answer = "".join(texts).strip() or last_answer
        texts.clear()
    return "".join(texts).strip() or format_delegate_answer_with_status(
        last_answer, status_note
    )


class _Denied(Exception):
    """Propagate the first denied operation through nested shell commands."""


def _check_read_options(prog: str, args: list[str]) -> None:
    """Check flags, consuming option values before counting positional arguments."""
    rest = iter(args)
    if prog == "git":
        sub = next((arg for arg in rest if arg not in READ_GIT_GLOBAL_ALLOW), "")
        if sub.startswith("-"):
            raise _Denied(f"git flag {sub} is not allowed in read mode")
        if sub not in READ_GIT_SUBS:
            raise _Denied(f"git {sub or '?'} is not allowed in read mode")
        switches, options = READ_GIT_SUB_FLAGS, READ_GIT_SUB_VALUE_FLAGS
    elif prog == "find":
        switches, options = FIND_SAFE_FLAGS - FIND_VALUE_FLAGS, FIND_VALUE_FLAGS
    else:
        short, values, switches, options, numeric = READ_FLAG_SPECS[prog]
    positional = 0
    for tok in rest:
        if tok == "--":
            positional += sum(1 for _ in rest)
            break
        if not tok.startswith("-") or tok == "-":
            positional += 1
            continue
        head, eq, _ = tok.partition("=")
        if tok in switches:
            continue
        if head in options and (prog != "find" or not eq):
            if not eq:
                next(rest, None)
            continue
        if prog == "find":
            raise _Denied(f"find option '{tok}' is not allowed in read mode")
        if prog == "git":
            if tok[1:].isdigit() or (tok[:2] in ("-n", "-U") and tok[2:].isdigit()):
                continue
            raise _Denied(f"git flag {tok} is not allowed in read mode")
        if numeric and tok[1:].isdigit():
            continue
        for i, ch in enumerate(tok[1:], 1):
            if ch in short:
                continue
            if ch not in values:
                raise _Denied(f"flag '{tok}' on '{prog}' is not allowed in read mode")
            if i == len(tok) - 1:
                next(rest, None)
            break
    if prog == "uniq" and positional > 1:
        raise _Denied("uniq with an output file argument is not allowed in read mode")


def _check_read(segments: list[Command], cwd: Path, roots: list[Path]) -> None:
    """Require at least one read action and keep directory changes inside the workspace."""
    action = False
    for command in segments:
        if command.writes:
            raise _Denied("output redirection is not allowed in read mode")
        words = command.words
        if not words:
            raise _Denied("empty command is not allowed in read mode")
        if shell.is_assignment(words[0], "read"):
            raise _Denied(
                f"environment assignment '{words[0]}' is not allowed in read mode"
            )
        prog = command.program
        if prog == "cd":
            if len(words) != 2:
                raise _Denied("invalid cd in read mode")
            target = _resolve_token_path(words[1], cwd)
            if target is None or not within_any(target, roots):
                raise _Denied(f"cd target outside workspace in read mode: {words[1]}")
            cwd = target
            continue
        if prog != "git" and prog not in READ_COMMANDS:
            raise _Denied(f"command '{prog}' is not in the read-only allowlist")
        if prog == "uniq" and "xargs" in command.wrappers:
            raise _Denied("uniq under xargs is not allowed in read mode")
        _check_read_options(prog, words[1:])
        action = True
    if not action:
        raise _Denied("command has no read-only action")


def _check_git_edit(
    args: list[str], current_dir: Path, allowed_roots: list[Path]
) -> None:
    """Check `git` invocation against edit access rules."""
    git_cwd = current_dir
    flags, operands = git_options(args, GIT_GLOBAL_VALUE_FLAGS, attached=False)
    for head, value in flags:
        if head == "-C":
            git_cwd = _resolve_token_path(value, current_dir) or git_cwd
        elif head in ("--git-dir", "--work-tree"):
            target = _resolve_token_path(value, current_dir)
            if target is not None and not within_any(target, allowed_roots):
                raise _Denied(f"git repository target outside workspace: {value}")
    sub, *rest = operands or [""]
    inside = within_any(git_cwd, allowed_roots)
    if sub == "push":
        raise _Denied("git push is not allowed in edit mode")
    if not inside and sub in (
        "reset",
        "checkout",
        "clean",
        "add",
        "commit",
        "switch",
        "restore",
        "rebase",
        "merge",
    ):
        raise _Denied(f"git {sub} outside workspace is not allowed in edit mode")
    if {"--force", "--force-with-lease", "-f"}.intersection(rest) and not (
        sub == "clean" and inside
    ):
        raise _Denied(f"force flag is not allowed on git {sub}")
    if sub == "branch" and "-D" in rest:
        raise _Denied("git branch -D (force delete) is not allowed in edit mode")
    if (
        sub == "clean"
        or (sub == "reset" and "--hard" in rest)
        or (sub == "checkout" and "--" in rest)
    ):
        operands = (
            rest[rest.index("--") + 1 :]
            if "--" in rest
            else [a for a in rest if not a.startswith("-")]
        )
        for operand in operands:
            target = _resolve_token_path(operand, git_cwd)
            if target is not None and not within_any(target, allowed_roots):
                raise _Denied(
                    f"git {sub} outside workspace ({operand}) is not allowed in edit mode"
                )


def _paths(entries: Iterable[str | Path]) -> tuple[Path, ...]:
    """Resolve nonempty protected paths in configuration order."""
    names = (str(entry).strip() for entry in entries)
    return tuple(dict.fromkeys(_resolved(filter(None, names))))


def configured_protected_dirs(env: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Parse colon-separated FLOTILLA_PROTECTED_DIRS."""
    source = os.environ if env is None else env
    return _paths(source.get("FLOTILLA_PROTECTED_DIRS", "").split(os.pathsep))


def _protected_paths(protected: tuple[str, ...]) -> list[Path]:
    """Resolve default and additional paths that edit delegates must never modify."""
    home = Path.home()
    return [
        (home / "flotilla/state").resolve(),
        (home / "flotilla/graph.json").resolve(),
        *configured_protected_dirs(),
        *_resolved(protected),
    ]


def _check_kill_edit(args: list[str]) -> None:
    """Require explicit positive PID targets greater than one."""
    if "-l" in args or "--list" in args:
        return
    signal = False
    pids = []
    rest = iter(enumerate(args))
    for i, tok in rest:
        if tok == "--":
            pids.extend(pid for _, pid in rest)
            break
        if tok in ("-s", "--signal"):
            next(rest, None)
        elif not (
            tok.startswith("-")
            and len(tok) > 1
            and (not tok[1:].isdigit() or (not signal and i + 1 < len(args)))
        ):
            pids.append(tok)
            continue
        signal = True
    if not pids:
        raise _Denied("kill without target pid is denied in edit mode")
    for raw in pids:
        try:
            pid = int(raw)
        except ValueError:
            raise _Denied(f"kill target '{raw}' is denied in edit mode") from None
        if pid <= 1:
            raise _Denied(f"kill target {raw} is denied in edit mode")


@dataclass
class _EditPolicy:
    """Keep workspace boundaries fixed across nested shells."""

    roots: list[Path]
    protected: list[Path]
    tmp: Path

    def check(self, segments: list[Command], cwd: Path) -> None:
        """Track cd within this shell only."""
        for command in segments:
            words = command.words
            if not words:
                continue
            prog, args = command.program, command.args
            if prog == "cd" and args:
                cwd = _resolve_token_path(args[0], cwd) or cwd
                continue
            if words[0].startswith("-") or prog == "env":
                raise _Denied("unexpected wrapper or flag command token in edit mode")
            if prog in DISALLOWED_EDIT_COMMANDS:
                raise _Denied(f"{prog} is denied in edit mode")
            if prog == "kill":
                _check_kill_edit(args)
                continue
            if prog == "git":
                _check_git_edit(args, cwd, self.roots)
                continue
            script = command.script
            if script is not None:
                nested = pipeline(script, "edit")
                if not nested:
                    raise _Denied(
                        "unparseable nested shell command is denied in edit mode"
                    )
                self.check(nested, cwd)
            if prog == "eval":
                continue
            if prog == "rm" and any(
                a == "--recursive"
                or (a.startswith("-") and not a.startswith("--") and "r" in a.lower())
                for a in args
            ):
                for operand in args:
                    if operand.startswith("-"):
                        continue
                    target = _resolve_token_path(operand, cwd)
                    if (
                        target is None
                        or target == self.tmp
                        or not within_any(target, [*self.roots, self.tmp])
                    ):
                        raise _Denied(
                            f"rm -r outside workspace or /tmp ({operand}) is denied in edit mode"
                        )
            for target, shown in command.writes:
                self.check_path(target, cwd, "writing to", shown)
            if prog in WRITE_COMMANDS or (
                prog == "sed" and any(a.startswith("-i") for a in args)
            ):
                for arg in args:
                    self.check_path(arg, cwd, "modifying")
            if prog in ("chmod", "chown", "dd", "mkfs") and any(
                a in ("-f", "--force") for a in args
            ):
                raise _Denied(f"force operation on {prog} is denied")

    def check_path(
        self, raw: str, cwd: Path, action: str, shown: str | None = None
    ) -> None:
        """Reject writes to protected paths."""
        target = _resolve_token_path(raw, cwd)
        if target is not None and within_any(target, self.protected):
            raise _Denied(f"{action} protected path {shown or raw} is denied")


def _resolved(paths: Iterable[str]) -> list[Path]:
    """Resolve workspace and additional directory paths."""
    return [Path(p).expanduser().resolve() for p in paths]


def _is_read_tool(tool_name: str, tool_kind: str) -> bool:
    """Return True when tool_name/kind is a read-only inspection tool."""
    return (
        not tool_name.startswith("mcp_")
        and tool_name not in ("run_command", "write_file", "edit_file")
        and tool_kind not in ("execute", "edit")
        and (tool_name in READ_TOOLS or tool_kind in READ_KINDS)
    )


def permission_decision(
    access: str,
    params: dict,
    cwd: str,
    add_dirs: list[str] | tuple[str, ...] = (),
    protected: tuple[str, ...] = (),
) -> tuple[bool, str | None]:
    """Decide whether an ACP session/request_permission call is allowed under access mode."""
    tool_call = (
        params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    )
    tool_name = str(tool_call.get("name") or "")
    tool_kind = str(tool_call.get("kind") or "")
    if _is_read_tool(tool_name, tool_kind):
        return True, None
    if tool_name == "mcp_flotilla_ask_user":
        return False, DELEGATE_QUESTION_REFUSAL
    if access == "full":
        return (
            False,
            "permission request cannot be answered headlessly in full delegate mode",
        )
    if tool_name.startswith("mcp_flotilla_"):
        short = tool_name.removeprefix("mcp_flotilla_")
        if short in READ_EDIT_ALLOWED_MCP_TOOLS or (
            access == "edit" and short == "request_secret"
        ):
            return True, None
        return False, f"MCP tool '{tool_name}' is not allowed in {access} mode"
    if tool_name != "run_command" and tool_kind != "execute":
        if access == "read" and (
            tool_name in ("write_file", "edit_file") or tool_kind == "edit"
        ):
            return False, "file modifications are denied in read mode"
        return False, f"tool '{tool_name or tool_kind or 'unknown'}' requires approval"

    raw_input = tool_call.get("rawInput") or tool_call.get("args") or {}
    if not isinstance(raw_input, dict):
        raw_input = {}
    cmd = str(
        raw_input.get("CommandLine")
        or raw_input.get("command")
        or tool_call.get("title")
        or ""
    ).strip()
    if access not in ("read", "edit"):
        return False, f"unknown access mode: {access}"
    read = access == "read"
    if read and shell.has_subshell_or_backtick(cmd):
        return False, "subshells are not allowed in read mode"
    segments = pipeline(cmd, access)
    if not segments:
        reason = "not allowed in read mode" if read else "denied in edit mode"
        return False, f"unparseable command is {reason}"
    try:
        roots = _resolved([cwd, *add_dirs])
    except (OSError, ValueError, RuntimeError):
        return False, "invalid workspace path"
    try:
        if read:
            _check_read(segments, roots[0], roots)
        else:
            tmp = Path("/tmp").resolve()
            try:
                blocked = _protected_paths(protected)
            except (OSError, ValueError, RuntimeError):
                return False, "invalid protected path"
            _EditPolicy(roots, blocked, tmp).check(segments, roots[0])
    except _Denied as error:
        return False, str(error)
    return True, None


def path_violation(
    access: str,
    tool_name: str,
    tool_kind: str,
    raw_input: object,
    locations: object,
    cwd: str,
    add_dirs: list[str] | tuple[str, ...] = (),
    protected: tuple[str, ...] = (),
) -> str | None:
    """Return the violation if a file edit crosses the access boundaries."""
    if access == "full" or (
        tool_name not in ("write_file", "edit_file") and tool_kind != "edit"
    ):
        return None
    keys = (
        "TargetFile",
        "target_file",
        "AbsolutePath",
        "Path",
        "path",
        "file_path",
        "notebook_path",
        "destination",
    )
    values = [raw_input.get(key) for key in keys] if isinstance(raw_input, dict) else []
    if isinstance(locations, list):
        values.extend(loc.get("path") for loc in locations if isinstance(loc, dict))
    paths = [value for value in values if isinstance(value, str) and value]
    shown = paths[0] if paths else tool_name or "file"
    if access == "read":
        return f"tried to write {shown} in read mode"
    if access == "edit":
        try:
            allowed = _resolved([cwd, *add_dirs])
            blocked = _protected_paths(protected)
        except (OSError, ValueError, RuntimeError):
            return "invalid workspace or protected path"
        for raw_path in paths:
            resolved = _resolve_token_path(raw_path, allowed[0])
            if resolved is None or not within_any(resolved, allowed):
                return f"tried to write {raw_path} outside workspace"
            if within_any(resolved, blocked):
                return f"tried to write {raw_path} in a protected path"
    return None


def delegate_system_prompt(
    caller_name: str,
    caller_contract: str | None,
    access: str,
    cwd: str,
    add_dirs: list[str] = (),
    protected_dirs: Iterable[str | Path] | None = None,
) -> str:
    """Build the system prompt appendix for a delegate acting under caller_name."""
    parts: list[str] = []
    if caller_contract and caller_contract.strip():
        parts.append(caller_contract.strip())
    parts.append(
        f"You are a delegate of {caller_name}; your final answer goes back to it. "
        "Your flotilla tools act as the calling session, and peer messages to the caller do not come to you. "
        + DELEGATE_QUESTION_REFUSAL
    )
    if access == "read":
        parts.append(
            "Access mode is `read` (read-only): inspect files and use read-only commands only; "
            "never modify or create files."
        )
    elif access == "edit":
        roots = ", ".join([cwd, *add_dirs])
        configured = (
            configured_protected_dirs()
            if protected_dirs is None
            else _paths(protected_dirs)
        )
        extra = (
            f" or protected directories ({', '.join(map(str, configured))})"
            if configured
            else ""
        )
        parts.append(
            f"Access mode is `edit`: only modify files inside your workspace ({roots}); "
            f"do not push to remotes, use sudo, kill processes by pattern, or touch live state{extra}."
        )
    return "\n\n".join(parts)


@dataclass(slots=True, kw_only=True)
class _Usage:
    """Track usage and ordered file changes across a group of turns."""

    turns: int = 0
    tokens: dict[str, int] = field(default_factory=dict)
    duration: float = 0.0
    files_changed: list[str] = field(default_factory=list)

    def record(self, run: _ManagedDelegate, outcome: dict) -> None:
        """Credit one turn to both this batch and the conversation."""
        duration = round(float(outcome.get("duration") or 0), 3)
        tokens = dict(outcome.get("tokens") or {})
        files = list(outcome.get("files_changed") or ())
        for totals in (self, run):
            totals.turns += 1
            totals.duration = round(totals.duration + duration, 3)
            for key, value in tokens.items():
                if isinstance(value, int):
                    totals.tokens[key] = totals.tokens.get(key, 0) + value
            for path in files:
                if path not in totals.files_changed:
                    totals.files_changed.append(path)


@dataclass(slots=True)
class _ManagedDelegate(_Usage):
    """In-memory runner state for one delegate run."""

    id: str
    agent: str
    model: str | None
    access: str
    cwd: str
    worktree_env: dict[str, str] = field(default_factory=dict)
    effort: str | None = None
    codebase_memory: bool = False
    running: bool = False
    status: str = "running"
    acp_session_id: str | None = None
    native_session_id: str | None = None
    error: str | None = None
    context: dict | None = None
    launch: dict | None = None
    client: Driver | None = None
    task: asyncio.Task | None = None
    pending_sends: deque[tuple[str, float]] = field(default_factory=deque)
    turn_seq: int = 0

    @property
    def _native_id(self) -> str | None:
        """Fall back to the legacy ACP session ID."""
        return (
            self.native_session_id
            if self.native_session_id is not None
            else self.acp_session_id
        )

    def _identify(self, native_id: str | None, model: str | None) -> None:
        """Bind the driver's session and resolved model."""
        self.native_session_id = native_id
        self.acp_session_id = DRIVERS[self.agent].delegate_acp_id(native_id)
        if model is not None:
            self.model = model

    def _options(self) -> dict:
        """Select launch settings that survive a restart."""
        options = {
            "model": self.model,
            "effort": self.effort,
            "codebase_memory": self.codebase_memory,
            "native_session_id": self._native_id,
        }
        if self.worktree_env:
            options["worktree_env"] = self.worktree_env
        return options

    def _result(self) -> dict:
        """Snapshot the shared completion and status fields."""
        return {
            "id": self.id,
            "status": self.status,
            "turns": self.turns,
            "turn_seq": self.turn_seq,
            "tokens": dict(self.tokens),
            "duration": self.duration,
            "files_changed": list(self.files_changed),
            "model": self.model,
            "error": self.error,
            "context": self.context,
            "native_session_id": self.native_session_id,
            "acp_session_id": self.acp_session_id,
        }

    def _identity(self) -> dict:
        """Project the same launch identity for status and persisted metadata."""
        return {
            "agent": self.agent,
            "access": self.access,
            "cwd": self.cwd,
            "native_session_id": self._native_id,
            "acp_session_id": DRIVERS[self.agent].delegate_acp_id(self._native_id),
        }

    def summary(self) -> dict:
        """Return the current state reported to serve on subscribe and status."""
        return {**self._result(), **self._identity(), "running": self.running}

    async def _deliver(self, request: dict) -> dict:
        """Wait for a stopping client to finish or hand over to the next turn."""
        initial = self.client
        deadline = time.monotonic() + DELEGATE_STOP_WAIT_SECONDS
        while self.running and (
            self.client is None or (self.client is initial and initial.is_stopping)
        ):
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.02)
        if not self.running:
            return {
                "ok": False,
                "finished": True,
                "error": f"delegate {self.id} already finished",
                "summary": self.summary(),
            }
        if self.client is None or self.client.is_stopping:
            return {"ok": False, "error": f"delegate {self.id} is stopping"}
        self.client.enqueue_user_message(
            str(request.get("send_id") or ""), request["text"]
        )
        return dict(ok=True, queued=True, **self.summary())


class DelegateManager:
    """Own and drive delegates inside their caller's runner process."""

    def __init__(
        self,
        *,
        state_dir: Path,
        caller_id: str,
        caller_name: str,
        role: str,
        default_cwd: str,
        add_dirs: list[str],
        protected_paths: tuple[str, ...],
        contract_prompt: str | None,
        emit: Callable[[dict], None],
    ) -> None:
        """Snapshot the caller's workspace configuration."""
        self.state_dir, self.caller_id, self.caller_name = (
            state_dir,
            caller_id,
            caller_name,
        )
        self.role, self.default_cwd = role, default_cwd
        self.add_dirs, self.protected_paths = list(add_dirs), tuple(protected_paths)
        self.contract_prompt, self.emit = contract_prompt, emit
        self._sinks: dict[str, EventSink] = {}
        self._runs: dict[str, _ManagedDelegate] = {}
        self._declined_starts: set[str] = set()

    def _sink(self, driver: str) -> EventSink:
        """Share client and batch probe events per provider, independent of the caller."""

        def forward(event: dict) -> None:
            if event["type"] == "rate_limit":
                event = {**event, "driver": driver}
            self.emit(event)

        if driver not in self._sinks:
            self._sinks[driver] = EventSink(forward)
        return self._sinks[driver]

    def running_ids(self) -> list[str]:
        """Return IDs of delegates with an active turn."""
        return [run.id for run in self._runs.values() if run.running]

    def reload_work(self) -> int:
        """Return number of currently running delegates that a reload would stop."""
        return len(self.running_ids())

    def snapshot(self) -> list[dict]:
        """Return summaries of all tracked delegates in this runner."""
        return [run.summary() for run in self._runs.values()]

    def _load_or_restore(self, run_id: str) -> _ManagedDelegate | None:
        """Return an in-memory run or reconstruct one from its persisted sidecar JSON and transcript."""
        run = self._runs.get(run_id)
        if run is not None:
            return run
        meta = load_delegate_meta(
            delegate_meta_path(self.state_dir, self.caller_id, run_id)
        )
        if meta is None:
            return None
        from flotilla.infra.jsonl import file_records
        from flotilla.usage.usage import UsageCounter

        counter = UsageCounter()
        counted = 0
        path = delegate_transcript_path(self.state_dir, self.caller_id, run_id)
        if path.is_file():
            for record in file_records(path):
                counter.add(record)
                counted += record.get("type") == "user"
        tokens = counter.result()["tokens"]
        turns = meta.get("turns")
        run = self._new(run_id, meta, meta.get("cwd", self.default_cwd))
        run.access = str(run.access)
        run.status = "done"
        run.turns = turns if type(turns) is int else counted
        run.context = counter.reported_context
        run.tokens = {
            key: tokens.get(key, 0) for key in ("input", "output", "cache_read")
        }
        run.tokens.update(
            cache_write=tokens.get("cache_write_5m", 0)
            + tokens.get("cache_write_1h", 0),
            total=sum(tokens.values()),
        )
        run._identify(meta.get("native_session_id", meta.get("acp_session_id")), None)
        self._runs[run_id] = run
        return run

    @staticmethod
    def _new(run_id: str, data: dict, cwd: str) -> _ManagedDelegate:
        """Read settings shared by launch requests and sidecars."""
        return _ManagedDelegate(
            run_id,
            data.get("agent") or "antigravity",
            data.get("model"),
            data.get("access") or DEFAULT_ACCESS,
            cwd,
            data.get("worktree_env", {}),
            data.get("effort"),
            data.get("codebase_memory", False),
        )

    def _persist(self, run: _ManagedDelegate) -> None:
        """Save the settings needed to resume the conversation."""
        path = delegate_meta_path(self.state_dir, self.caller_id, run.id)
        save_delegate_meta(
            path, {**run._identity(), "turns": run.turns, **run._options()}
        )

    def _emit_running(self) -> None:
        """Broadcast current running delegate IDs and reload work count."""
        self.emit({"type": "running_delegates", "ids": self.running_ids()})
        self.emit({"type": "reload_work", "count": self.reload_work()})

    def launch_evidence(self, run_id: str) -> dict | None:
        """Return only the current or last client launch kept by this runner."""
        run = self._runs.get(run_id)
        if run is None:
            return None
        return getattr(run.client, "launch", None) if run.client else run.launch

    def _build_client(self, run: _ManagedDelegate) -> Driver:
        """Bind the delegate's driver client to its transcript and caller."""

        def on_session_id(native_id: str, model: str | None) -> None:
            run._identify(native_id, model)
            self._persist(run)

        prompt = delegate_system_prompt(
            self.caller_name, self.contract_prompt, run.access, run.cwd, self.add_dirs
        )
        return DRIVERS[run.agent].delegate_client(
            **run._options(),
            transcript_path=delegate_transcript_path(
                self.state_dir, self.caller_id, run.id
            ),
            emit=self._sink(run.agent),
            policy=PermissionPolicy(
                run.access, run.cwd, tuple(self.add_dirs), self.protected_paths
            ),
            role=self.role,
            system_prompt=prompt,
            on_session_id=on_session_id,
            run_id=run.id,
            serve_socket=self.state_dir / "flotilla.sock",
            caller_id=self.caller_id,
        )

    def start_status(self, run_id: str) -> bool:
        """Check registration and close the opportunity for a delayed start."""
        if run_id in self._runs:
            return True
        self._declined_starts.add(run_id)
        return False

    async def start(self, request: dict) -> dict:
        """Register a new delegate run and launch its first turn asynchronously."""
        run_id = request["id"]
        if run_id in self._declined_starts:
            return {"ok": False, "error": f"delegate {run_id} launch was closed"}
        if run_id in self._runs and self._runs[run_id].running:
            return {"ok": False, "error": f"delegate {run_id} is already running"}
        run = self._new(run_id, request, request.get("cwd") or self.default_cwd)
        run.turn_seq = int(request.get("turn_seq") or 1)
        self._launch(run, request["prompt"], request)
        return {"ok": True, **run.summary()}

    async def send(self, request: dict) -> dict:
        """Deliver a mid-turn message, queue a follow-up, or resume a conversation."""
        run_id = request["id"]
        run = self._load_or_restore(run_id)
        if run is None:
            return {"ok": False, "error": f"unknown delegate {run_id}"}
        if request.get("expect_running"):
            return await run._deliver(request)
        queued = run.running
        self._launch(run, request["text"], request, follow_up=True)
        return {"ok": True, "queued": queued, **run.summary()}

    def _launch(
        self,
        run: _ManagedDelegate,
        text: str,
        request: dict,
        *,
        follow_up: bool = False,
    ) -> None:
        """Append to an active batch or start its first turn synchronously."""
        timeout = float(request.get("timeout_seconds") or default_timeout_seconds())
        if follow_up:
            seq = request.get("turn_seq")
            run.turn_seq = (
                max(run.turn_seq, int(seq)) if seq is not None else run.turn_seq + 1
            )
        if run.running:
            run.pending_sends.append((text, timeout))
            return
        run.running, run.status, run.error = True, "running", None
        run.client = self._build_client(run)
        self._runs[run.id] = run
        run.task = asyncio.create_task(self._execute(run, text, timeout))
        self._emit_running()

    async def stop(self, run_id: str) -> dict:
        """Clear any queued follow-ups and stop a running delegate run immediately."""
        run = self._load_or_restore(run_id)
        if run is None:
            return {"ok": False, "error": f"unknown delegate {run_id}"}
        run.pending_sends.clear()
        running, client, task = run.running, run.client, run.task
        if running and client is not None:
            await client.stop_run()
        if running and task is not None and not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5.0)
        return {"ok": True, **run.summary()}

    async def stop_all(self) -> None:
        """Cancel and await all running delegates when the caller runner stops or reloads."""
        await asyncio.gather(
            *(self.stop(key) for key in self.running_ids()), return_exceptions=True
        )
        for sink in self._sinks.values():
            await sink.close()

    async def _execute(self, run: _ManagedDelegate, text: str, timeout: float) -> None:
        """Drain successful turns in FIFO order and emit one completion per batch."""
        batch = _Usage()
        while True:
            outcome = await run.client.run_turn(text, timeout)
            run.status, run.error = outcome["status"], outcome.get("error")
            if native := outcome.get("native_session_id") or outcome.get(
                "acp_session_id"
            ):
                run._identify(native, None)
            run.model = outcome.get("model") or run.model
            run.context = outcome.get("context") or run.context
            batch.record(run, outcome)
            answer = str(outcome.get("answer") or "")
            self._persist(run)
            if run.status != "done" or not run.pending_sends:
                break
            text, timeout = run.pending_sends.popleft()
            run.client = self._build_client(run)

        run.pending_sends.clear()
        run.running = False
        run.launch = getattr(run.client, "launch", None)
        run.client = None
        self.emit(
            dict(
                type="delegate_end",
                **run._result(),
                turns_added=batch.turns,
                turn_tokens=batch.tokens,
                turn_duration=batch.duration,
                turn_files_changed=batch.files_changed,
                answer=answer,
                answer_head=answer[:ANSWER_HEAD_CHARS],
            )
        )
        self._emit_running()
        self._sink(run.agent).finish_batch(DRIVERS[run.agent], run.cwd, run.status)
