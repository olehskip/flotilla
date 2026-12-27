"""Host-enforced guardrails across agent sessions."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import subprocess
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from itertools import dropwhile, takewhile
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote, urlsplit

from flotilla.infra import shell
from flotilla.infra.paths import within_any
from flotilla.infra.shell import flags as _flags
from flotilla.infra.timing import seconds
from flotilla.safety.shell_policy import Command, git_options, invocation, pipeline
from flotilla.safety.shell_policy import resolve_path as _real_path
from flotilla.telemetry.processes import flotilla_home as proc_flotilla_home

if TYPE_CHECKING:
    from flotilla.server import Server

GUARDRAIL_MODES = ("off", "observe", "ask")
GuardrailMode = Literal["off", "observe", "ask"]
GUARDRAIL_ALERT = "guardrail"
GUARDRAIL_CHECK_SECONDS: float = seconds("FLOTILLA_GUARDRAIL_CHECK_SECONDS", 8.0)
GUARDRAIL_RULES = (
    "cross_worktree_write",
    "sibling_process_kill",
    "destructive_command",
)


FILE_WRITE_TOOLS = _flags("""
    Write Edit MultiEdit NotebookEdit write_file edit_file write_to_file
    replace_file_content multi_replace_file_content fileChange
""")
FILE_PATH_KEYS = (
    "file_path",
    "path",
    "notebook_path",
    "Path",
    "TargetFile",
    "AbsolutePath",
    "target_file",
)
SHELL_TOOLS = _flags("Bash run_command commandExecution")
PROTECTED_BRANCHES = _flags("main master")
MUTATING_GIT = _flags("""
    add apply checkout clean mv restore rm stash switch
    am cherry-pick commit merge pull rebase reset revert
""")
PKILL_VALUE_FLAGS = _flags("""
    -u -U -G -P -g -s -t -F --signal --uid --euid --gid --parent --pgroup
    --session --terminal --pidfile --ns --nslist
""")
KILLALL_VALUE_FLAGS = _flags("-s --signal -u --user -o -y -Z")
HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SIGNAL_NAME_RE = re.compile(r"^-(?:SIG)?[A-Z][A-Z0-9+_-]*$")
GIT_PUSH_RE = re.compile(r"\bgit\b.*\bpush\b")
UNEXPANDED_VAR_RE = re.compile(
    r"^(?:\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?!-]|\{[^}]+\}|\(|$)|`)"
)
VAR_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
DOLLAR_SUBSHELL_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\$$")
QUOTED_CMD_SUB_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\$\((.*)\)$", re.DOTALL)
BACKTICK_SINGLE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=`(.*)`$", re.DOTALL)
TEMP_VAR_PREFIX_RE = re.compile(
    r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))(?=$|/)"
)
_DECLARATIONS = _flags("export local declare typeset")
COMMAND_TRUNCATE = 500


@dataclass(frozen=True)
class GuardrailMatch:
    """One guardrail violation detected for a tool call."""

    rule: Literal["cross_worktree_write", "sibling_process_kill", "destructive_command"]
    reason: str
    detail: dict[str, object]


def effective_mode(board: dict, session: dict) -> GuardrailMode:
    """Return a session's effective guardrail mode: its override if set, else the board default."""
    override = session.get("guardrails")
    if override in GUARDRAIL_MODES:
        return override
    default = board["settings"].get("guardrails", "off")
    return default if default in GUARDRAIL_MODES else "off"


def _is_temp_var_ref(expr, temp_vars):
    """Recognize a temporary variable component without parent traversal."""
    if not (match := TEMP_VAR_PREFIX_RE.match(expr)):
        return False
    name = match[1] or match[2]
    return (name == "TMPDIR" or name in temp_vars) and ".." not in expr.split("/")


def _file_url_path(url: str) -> str | None:
    """Return the local filesystem path of a file:// URL, or None if not a local file URL."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (
        parsed.scheme != "file"
        or parsed.netloc not in ("", "localhost")
        or not parsed.path
    ):
        return None
    return unquote(parsed.path)


def _expand_home_var(raw: str, home: str) -> str:
    """Expand leading ~, $HOME, or ${HOME} in raw using home."""
    for prefix in ("~", "$HOME", "${HOME}"):
        if raw == prefix or raw.startswith(prefix + "/"):
            return home + raw[len(prefix) :]
    return raw


@dataclass
class ParsedCommand:
    """Keep ordered flags and operands, consuming values before interpreting later options."""

    value_flags: Collection[str] = ()
    flags: list[tuple[str, str | None]] = field(default_factory=list)
    positional_args: list[str] = field(default_factory=list)

    def has_flag(self, *names):
        """Check exact options, including options with missing values."""
        return any(key in names for key, _ in self.flags)

    def flag_values(self, *names):
        """Return supplied option arguments in order."""
        return [v for k, v in self.flags if k in names and v is not None]

    @classmethod
    def parse(cls, args, values=(), *, prog=""):
        """Parse options with command-specific short clusters and end-of-options rules."""
        if prog == "git":
            return cls(values, *git_options(args, values, attached=True))
        result = cls(values)
        words = iter(args)
        for word in words:
            if word == "--":
                result.positional_args.extend(words)
                break
            if not word.startswith("-") or (word == "-" and prog != "push"):
                result.positional_args.append(word)
                continue
            key, eq, value = word.partition("=")
            if word in values:
                result.flags.append((word, next(words, None)))
            elif (
                eq
                and key.startswith("--")
                and (
                    key in values
                    or (prog, key) in (("mktemp", "--tmpdir"), ("sed", "--in-place"))
                )
            ):
                result.flags.append((key, value))
            elif (
                prog == "kill"
                and not word.startswith("--")
                and word not in ("-l", "-L")
                and not result.has_flag("-s", "-n", "--signal")
            ):
                result.flags.append(("--signal", word[1:]))
            elif (
                prog == "kill"
                and word not in ("-l", "-L", "--list", "--table")
                or prog in ("perl", "ruby")
                and word.startswith("--")
            ):
                result.positional_args.append(word)
            elif word.startswith("--") or prog == "push":
                result.flags.append((word, None))
            elif prog == "sed":
                result.flags.append(("-i" if "i" in word else word, None))
            elif (
                prog in ("pkill", "killall")
                and word != "-I"
                and (word[1:].isdigit() or SIGNAL_NAME_RE.match(word))
            ):
                result.flags.append(
                    (word, None)
                    if prog == "pkill" and word in ("-NULL", "-SIGNULL")
                    else ("--signal", word[1:])
                )
            elif prog == "killall":
                result.flags.append((word, None))
                result.flags.extend(("-" + c, None) for c in word[1:] if c in "Ir")
            else:
                for i, c in enumerate(word[1:], 2):
                    flag = "-" + c
                    if prog in ("mktemp", "pkill") and flag in values:
                        result.flags.append((flag, word[i:] or next(words, None)))
                        break
                    result.flags.append((flag, None))
                if prog in ("perl", "ruby") and set(word[1:]) & set("eE"):
                    next(words, None)
        return result


@dataclass
class _Frame:
    """Track a subshell's cwd and known temporary variables."""

    cwd: str
    home: str
    roots: list[Path]
    variables: set[str] = field(default_factory=set)
    scratch: bool = False

    def resolve(self, raw, follow=True):
        """Resolve shell paths only when their leading variable is known."""
        expanded = _expand_home_var(raw, self.home)
        if not UNEXPANDED_VAR_RE.match(expanded):
            return _real_path(expanded, self.cwd, self.home, follow)

    def contains(self, path):
        """Check already resolved paths against local temporary roots."""
        return path is not None and within_any(Path(path), self.roots)

    def temporary(self, expr, bare=True):
        """Recognize local scratch paths while excluding remote Git URLs."""
        if not expr or "\x00" in expr:
            return False
        if _is_temp_var_ref(expr, self.variables):
            return True
        if expr.startswith("file://"):
            return self.contains(_real_path(_file_url_path(expr), self.cwd, self.home))
        local = expr.startswith(("/", "./", "../", "~"))
        if "://" in expr or (
            not local and ":" in expr and "/" not in expr.partition(":")[0]
        ):
            return False
        return (bare or local or "/" in expr) and self.contains(self.resolve(expr))

    def mktemp(self, words):
        """Require all explicit directory options and templates to be temporary."""
        if isinstance(words, str):
            try:
                words = shlex.split(words)
            except ValueError:
                return False
        if not words or os.path.basename(words[0]) != "mktemp":
            return False
        cmd = ParsedCommand.parse(words[1:], ("-p", "--suffix"), prog="mktemp")
        for flag, value in cmd.flags:
            if (flag == "-p" or (flag == "--tmpdir" and value)) and not self.temporary(
                value
            ):
                return False
        for tpl in cmd.positional_args:
            if "/" in tpl:
                if _is_temp_var_ref(tpl, self.variables):
                    continue
                if UNEXPANDED_VAR_RE.match(
                    _expand_home_var(tpl, self.home)
                ) or not self.contains(self.resolve(os.path.dirname(tpl) or tpl)):
                    return False
            elif not cmd.has_flag("-t", "-p", "--tmpdir") and not self.contains(
                self.cwd
            ):
                return False
        return True

    def assign(self, tokens, following):
        """Track literal assignments and the three shell spellings of mktemp."""
        if not tokens:
            return
        declaration = os.path.basename(tokens[0]) in _DECLARATIONS
        if declaration:
            tokens = list(dropwhile(lambda t: t.startswith("-"), tokens[1:]))
        if not tokens:
            return

        def bind(name, temporary):
            """Forget previous bindings on reassignment."""
            (self.variables.add if temporary else self.variables.discard)(name)

        first = VAR_ASSIGN_RE.fullmatch(tokens[0])
        if first and first[2].startswith("`") and tokens[-1].endswith("`"):
            value = " ".join(tokens).partition("`")[2].rpartition("`")[0]
            bind(first[1], self.mktemp(value))
            return
        if sub := DOLLAR_SUBSHELL_RE.fullmatch(tokens[-1]):
            match following:
                case ["(", Command(raw=words), ")"]:
                    bind(sub[1], self.mktemp(words))
                    tokens = tokens[:-1]
        for token in tokens:
            if not (assignment := VAR_ASSIGN_RE.fullmatch(token)):
                if declaration:
                    continue
                break
            name, value = assignment.groups()
            sub = QUOTED_CMD_SUB_RE.fullmatch(token) or BACKTICK_SINGLE_RE.fullmatch(
                token
            )
            bind(name, self.mktemp(sub[2]) if sub else self.temporary(value))


def _split_heredocs(command: str) -> tuple[str, list[tuple[str, str, str]]]:
    """Strip heredoc bodies from command and return (remaining_text, [(consumer, after, body)])."""
    lines = iter(command.split("\n"))
    out, bodies = [], []
    for line in lines:
        out.append(line)
        for match in HEREDOC_RE.finditer(line):
            consumer = line[: match.start()]
            if all(consumer.count(q) % 2 == 0 for q in "'\""):
                delimiter = match.group(2)
                body = takewhile(lambda part, end=delimiter: part.strip() != end, lines)
                bodies.append((consumer, line[match.end() :], "\n".join(body)))
    return "\n".join(out), bodies


@dataclass
class _Policy:
    """Share roots and one lazy process snapshot across nested shells."""

    caller: str
    root: str | None
    allowed: list[str]
    siblings: list[tuple[str, str]]
    managed: list[tuple[str, str]]
    names: dict[str, str]
    procs: Sequence[dict] | None
    procs_lookup: Callable | None
    branch: Callable | None
    remote: Callable | None

    def write(self, path, source, command=None):
        """Prefer managed peers, then the deepest root, with ties going to the caller."""
        if path is None:
            return
        target = Path(path)
        for roots in (self.managed, [(None, r) for r in self.allowed] + self.siblings):
            candidates = ((name, r) for name, r in roots if target.is_relative_to(r))
            owner, _ = max(
                candidates,
                key=lambda pair: len(pair[1].rstrip("/")),
                default=(None, None),
            )
            if owner is not None:
                reason = (
                    f"{source} writes into active session {owner}'s folder: {path}"
                    if command
                    else f"{source} targets {owner}'s checkout: {path}"
                )
                return _match(command, reason, path, owner, rule="cross_worktree_write")


def _match(
    command, reason, target=None, owner=None, pids=None, rule="destructive_command"
):
    """Build the same detail schema for all rules."""
    return GuardrailMatch(
        rule,
        reason,
        {
            "target": target,
            "target_session": owner,
            "command": command and command[:COMMAND_TRUNCATE],
            "pids": pids,
        },
    )


def _git_lookup(path, lookup, remote=None):
    """Read the current branch or push URL, treating lookup failures as unknown."""
    inputs = (path,) if remote is None else (path, remote)
    if lookup is not None:
        try:
            result = lookup(*inputs)
            return result.strip() if isinstance(result, str) else ""
        except (OSError, ValueError, RuntimeError):
            return ""
    if any(not arg or "\x00" in arg for arg in inputs):
        return ""
    args = (
        ["symbolic-ref", "--short", "HEAD"]
        if remote is None
        else ["remote", "get-url", "--push", remote]
    )
    try:
        return subprocess.check_output(
            ["git", "-C", path, *args], stderr=subprocess.PIPE, text=True, timeout=1.5
        ).strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _push(policy, frame, args, command, unknown):
    """Check unconditional push hazards before temporary repository exceptions."""
    cmd = ParsedCommand.parse(
        args, ("--repo", "-o", "--push-option", "--receive-pack", "--exec"), prog="push"
    )
    for flag, _ in cmd.flags:
        if flag in ("--all", "--mirror"):
            return _match(command, f"git push {flag} pushes all branches", flag)
        if flag.startswith("--force") or (not flag.startswith("--") and "f" in flag):
            return _match(command, "Force push rewrites remote history", flag)
    refs = cmd.positional_args.copy()
    if cmd.has_flag("--repo"):
        repos = cmd.flag_values("--repo")
        remote = repos[-1] if repos else None
    else:
        remote = refs.pop(0) if refs else None
    for spec in refs:
        if spec.startswith("+"):
            return _match(
                command, f"Force push refspec ({spec}) rewrites remote history", spec
            )
    for spec in refs or [None]:
        branch = (
            spec.rpartition(":")[2].removeprefix("refs/heads/")
            if spec is not None
            else "HEAD"
        )
        action = "Push to"
        if branch == "HEAD":
            branch = _git_lookup(frame.cwd, policy.branch)
            action = "Push HEAD to" if refs else "Push from"
        if branch in PROTECTED_BRANCHES:
            break
    else:
        return
    if frame.scratch:
        return
    if (
        not unknown
        and policy.root is not None
        and not frame.contains(policy.root)
        and frame.contains(frame.cwd)
    ):
        return
    if frame.temporary(remote, bare=False):
        return
    name = remote or "origin"
    named = not name.startswith(("/", "./", "../", "~")) and "://" not in name
    if (
        not unknown
        and frame.roots
        and named
        and frame.temporary(_git_lookup(frame.cwd, policy.remote, name))
    ):
        return
    return _match(command, f"{action} protected branch {branch}", branch)


def _git(policy, frame, prog, cmd: ParsedCommand, command):
    """Apply successive Git working directories without changing the enclosing shell."""
    git = replace(frame)
    unknown = False
    for path in cmd.flag_values("-C"):
        temporary = _is_temp_var_ref(path, git.variables)
        if temporary or UNEXPANDED_VAR_RE.match(_expand_home_var(path, git.home)):
            git.scratch = temporary
            unknown = True
        elif resolved := git.resolve(path):
            git.cwd, git.scratch, unknown = resolved, False, False
    if not cmd.positional_args:
        return
    sub, *rest = cmd.positional_args
    if sub == "push":
        return _push(policy, git, rest, command, unknown)
    if sub == "reset" and ParsedCommand.parse(rest).has_flag("--hard"):
        return _match(command, "git reset --hard discards uncommitted work", git.cwd)
    mutations = {
        "branch": {"-d", "-D", "--delete", "-m", "-M", "--move"},
        "tag": {"-d", "--delete"},
    }
    if not unknown and (
        sub in MUTATING_GIT or mutations.get(sub, set()).intersection(rest)
    ):
        return policy.write(frame.resolve(git.cwd), "Shell command", command)


def _remove(policy, frame, prog, cmd: ParsedCommand, command):
    """Check every recursive target before ordinary writes without following leaf links."""
    if prog == "rm" and cmd.has_flag("-r", "-R", "--recursive"):
        home = _real_path(frame.home)
        for raw in cmd.positional_args:
            path = frame.resolve(raw, False)
            if raw in ("/", "/*") or re.fullmatch(
                r"(?:~|\$HOME|\$\{HOME\})(?:/\*?)?", raw
            ):
                path = raw
            elif not path:
                continue
            elif path not in ("/", "/*", home) and not (
                home and path == home.rstrip("/") + "/*"
            ):
                for name, root in policy.siblings:
                    if Path(root).is_relative_to(path):
                        return _match(
                            command,
                            f"Recursive rm targets active session {name}'s folder ({path})",
                            path,
                            name,
                        )
                continue
            return _match(command, f"Recursive rm targets protected path {path}", path)
    return _writes(policy, frame, command, [(p, False) for p in cmd.positional_args])


def _kill_hits(prog, cmd, procs):
    """Yield matching targets and processes in operand order."""
    targets = cmd.positional_args
    if prog == "kill":
        if cmd.has_flag("-l", "-L", "--list", "--table") or any(
            s.upper() in ("0", "SIGNULL", "NULL")
            for s in cmd.flag_values("-s", "-n", "--signal")
        ):
            return
        for target in targets:
            try:
                num = int(target)
            except ValueError:
                continue
            for proc in procs:
                if (
                    num == -1
                    or (num > 0 and proc.get("pid") == num)
                    or (num < -1 and proc.get("pgid") == -num)
                ):
                    yield "-1" if num == -1 else target, proc
        return
    pkill = prog == "pkill"
    if not pkill and cmd.has_flag("-l", "--list"):
        return
    signals = ("--signal",) if pkill else ("--signal", "-s")
    if "0" in cmd.flag_values(*signals) or (
        pkill and cmd.has_flag("-0", "-NULL", "-SIGNULL")
    ):
        return
    ignore = cmd.has_flag("--ignore-case", "-i" if pkill else "-I")
    for target in targets[:1] if pkill else targets:
        regex = pkill or cmd.has_flag("-r", "--regexp")
        if regex:
            try:
                rx = re.compile(target, re.IGNORECASE if ignore else 0)
            except re.error:
                continue
            matches = (
                rx.fullmatch if pkill and cmd.has_flag("-x", "--exact") else rx.search
            )
        for proc in procs:
            comm, line = str(proc.get("comm") or ""), str(proc.get("cmdline") or "")
            if regex:
                hit = matches(comm) or (pkill and matches(line))
            else:
                names = (
                    comm,
                    os.path.basename(line.split()[0]) if line.split() else "",
                )
                hit = (
                    target.lower() in map(str.lower, names)
                    if ignore
                    else target in names
                )
            if hit:
                yield target, proc


def _kill(policy, frame, prog, cmd: ParsedCommand, command):
    """Attribute sibling kills and report unique sorted PIDs."""
    if policy.procs is None and policy.procs_lookup is not None:
        try:
            policy.procs = policy.procs_lookup()
        except (OSError, ValueError, RuntimeError):
            policy.procs = ()
    procs = [
        p
        for p in policy.procs or ()
        if isinstance(p, dict)
        and p.get("flotilla_id")
        and p["flotilla_id"] != policy.caller
    ]
    if not procs:
        return
    hits = list(_kill_hits(prog, cmd, procs))
    valid = [p for _, p in hits if isinstance(p.get("pid"), int)]
    if valid:
        pids = sorted({p["pid"] for p in valid})
        owner = _sibling_name_for_proc(
            valid[0], policy.names
        ) or _sibling_name_for_proc(hits[0][1], policy.names)
        reason = f"Command targets sibling session {owner}'s process(es): pid {', '.join(map(str, pids))}"
        target = next((t for t, _ in hits if t), hits[-1][0])
        return _match(command, reason, target, owner, pids, "sibling_process_kill")


def _sibling_name_for_proc(proc: dict, sibling_names: dict[str, str]) -> str:
    """Resolve the display session name for an attributed sibling process."""
    fid = str(proc.get("flotilla_id") or "")
    return sibling_names.get(fid) or str(proc.get("flotilla_name") or fid)


def _writes(policy, frame, command, paths, source="Shell command"):
    """Check writes in shell order, following the leaf only for operations on its referent."""
    for path, follow in paths:
        if hit := policy.write(frame.resolve(path, follow), source, command):
            return hit


def _destinations(policy, frame, prog, cmd, command):
    """Check moved sources before destinations, preserving link semantics."""
    paths = cmd.positional_args
    dirs = cmd.flag_values(*_TARGET)
    if not dirs and len(paths) >= 2:
        paths, dests = paths[:-1], [(paths[-1], prog != "ln")]
    elif not dirs and prog == "ln" and paths:
        dests = [(os.path.basename(paths[0]), False)]
    else:
        dests = [(d, True) for d in dirs]
    sources = [(p, False) for p in paths] if prog == "mv" else []
    return _writes(policy, frame, command, sources + dests)


def _write_command(policy, frame, prog, cmd, command):
    """Select the writable operands after parsing command-specific options."""
    paths = cmd.positional_args
    if prog == "dd":
        paths = [a[3:] for a in paths if a.startswith("of=") and len(a) > 3]
    elif prog in ("perl", "ruby", "sed"):
        if not cmd.has_flag("-i", "--in-place"):
            return
        if not cmd.has_flag(*cmd.value_flags):
            paths = paths[1:]
    elif prog in ("chmod", "chown", "chgrp"):
        paths = paths[1:]
    return _writes(policy, frame, command, ((p, True) for p in paths))


@dataclass(frozen=True)
class GuardrailRule:
    """Bind a command family to its evaluator and options that consume arguments."""

    check: Callable[[_Policy, _Frame, str, ParsedCommand, str], GuardrailMatch | None]
    value_flags: Collection[str] = ()


_TARGET = ("-t", "--target-directory")
_COMMAND_RULES = {
    name: GuardrailRule(check, flags)
    for programs, check, flags in (
        ("git", _git, ("-C", "-c", "--git-dir", "--work-tree", "--namespace")),
        ("rm rmdir unlink", _remove, ()),
        ("kill", _kill, ("-s", "-n", "--signal")),
        ("pkill", _kill, PKILL_VALUE_FLAGS),
        ("killall", _kill, KILLALL_VALUE_FLAGS),
        ("dd", _write_command, ()),
        ("sed", _write_command, ("-e", "-f", "--expression", "--file")),
        ("perl ruby", _write_command, ("-e", "-E")),
        ("mv ln", _destinations, (*_TARGET, "-S", "--suffix")),
        ("cp install", _destinations, (*_TARGET, "-S", "--suffix", "-m", "-o", "-g")),
        (
            "touch mkdir tee shred",
            _write_command,
            (*_TARGET, "-d", "-r", "-m", "-n", "-s"),
        ),
        ("truncate", _write_command, (*_TARGET, "-s", "--size", "-r")),
        ("chmod chown chgrp", _write_command, (*_TARGET, "--reference")),
    )
    for name in programs.split()
}


def _segments(items, initial, prefix=False):
    """Walk shell scopes, updating each frame before dispatching the next command."""
    stack = [replace(initial, variables=initial.variables.copy())]
    for i, item in enumerate(items):
        frame = stack[-1]
        if item == "(":
            stack.append(replace(frame, variables=frame.variables.copy()))
            continue
        if item == ")":
            if len(stack) > 1:
                stack.pop()
            continue
        if not prefix:
            frame.assign(item.tokens, items[i + 1 : i + 4])
        prog, args = item.program, item.args
        if prog in ("cd", "pushd") or (prog == "popd" and not prefix):
            dest = next((a for a in args if a not in ("-L", "-P", "--")), None)
            if prog == "popd":
                dest = "-"
            if dest is None:
                path = _real_path(frame.home)
            elif not prefix and _is_temp_var_ref(dest, frame.variables):
                frame.scratch = True
                continue
            elif dest == "-" or UNEXPANDED_VAR_RE.match(
                _expand_home_var(dest, frame.home)
            ):
                if not prefix:
                    frame.cwd, frame.scratch = initial.cwd, False
                continue
            else:
                path = frame.resolve(dest)
            if path:
                frame.cwd, frame.scratch = path, False
        elif not prefix:
            yield frame, item
    if prefix:
        yield stack[-1], None


def _evaluate_shell(policy, initial, command, depth=0):
    """Evaluate shell heredocs first, then each command before its redirects."""
    if not command or "\x00" in command or depth > 5:
        return
    text, bodies = _split_heredocs(command)
    for consumer, after, body in bodies:
        prog = invocation(
            re.split(r"[;&|()]", consumer)[-1].split(), "guardrail"
        ).program
        piped = re.search(r"\|\s*(\S+)", after)
        if prog in shell.SHELLS or (
            piped and os.path.basename(piped[1]) in shell.SHELLS
        ):
            try:
                prefix = pipeline(consumer, "guardrail")
                cwd = next(_segments(prefix, initial, True))[0].cwd
            except ValueError:
                cwd = initial.cwd
            if hit := _evaluate_shell(
                policy, replace(initial, cwd=cwd), body, depth + 1
            ):
                return hit
    try:
        items = pipeline(text, "guardrail")
    except ValueError:
        if GIT_PUSH_RE.search(text):
            return _match(command, "Could not parse shell command containing git push")
        return
    for frame, item in _segments(items, initial):
        prog, args, nested = item.program, item.args, item.script
        if nested is not None and (
            hit := _evaluate_shell(policy, frame, nested, depth + 1)
        ):
            return hit
        if rule := _COMMAND_RULES.get(prog):
            parsed = ParsedCommand.parse(args, rule.value_flags, prog=prog)
            if hit := rule.check(policy, frame, prog, parsed, command):
                return hit
        if hit := _writes(
            policy, frame, command, [(p, True) for p, _ in item.writes], "Redirection"
        ):
            return hit


def _nonempty(value):
    """Accept nonblank string fields only."""
    return isinstance(value, str) and value.strip()


def _file_targets(tool, data):
    """Use grantRoot only when changes contain no usable path."""
    yield from (data.get(key) for key in FILE_PATH_KEYS if _nonempty(data.get(key)))
    changes = data.get("changes")
    found = False
    for entry in changes if isinstance(changes, list) else ():
        if isinstance(entry, dict):
            kind = entry.get("kind")
            for path in (
                entry.get("path"),
                kind.get("move_path") if isinstance(kind, dict) else None,
                entry.get("move_path"),
            ):
                if _nonempty(path):
                    found = True
                    yield path
    if (
        not found
        and tool in ("Edit", "fileChange")
        and _nonempty(data.get("grantRoot"))
    ):
        yield data["grantRoot"]


def evaluate_tool_call(
    *,
    tool: str,
    tool_input: dict,
    cwd: str,
    caller_id: str,
    caller_cwd: str,
    caller_add_dirs: Sequence[str] = (),
    siblings: Sequence[dict] = (),
    managed_worktrees: Sequence[dict] = (),
    procs: Sequence[dict] | None = None,
    procs_lookup: Callable[[], Sequence[dict]] | None = None,
    home_dir: str | None = None,
    branch_lookup: Callable[[str], str] | None = None,
    remote_lookup: Callable[[str, str], str] | None = None,
) -> GuardrailMatch | None:
    """Evaluate one tool call against all guardrail rules; return the first GuardrailMatch or None."""
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return None
    caller_root = _real_path(caller_cwd, home_dir=home_dir)
    allowed = [caller_root] if caller_root else []
    allowed.extend(
        path for d in caller_add_dirs if (path := _real_path(d, caller_root, home_dir))
    )
    running, names, managed = [], {}, []
    for sibling in siblings:
        if not isinstance(sibling, dict):
            continue
        sid, name = sibling.get("id"), sibling.get("name")
        if isinstance(sid, str) and isinstance(name, str):
            names[sid] = name
        if (
            sibling.get("running")
            and sid != caller_id
            and isinstance(name, str)
            and (path := _real_path(sibling.get("cwd"), home_dir=home_dir))
        ):
            running.append((name, path))
    for row in managed_worktrees:
        owner = row["owner_session_id"]
        if caller_id in (owner, row.get("parent_session_id")):
            allowed.append(row["path"])
        else:
            managed.append((names.get(owner, owner), row["path"]))
    policy = _Policy(
        caller_id,
        caller_root,
        allowed,
        running,
        managed,
        names,
        procs,
        procs_lookup,
        branch_lookup,
        remote_lookup,
    )
    base = (_real_path(cwd, caller_root, home_dir) if cwd else caller_root) or ""
    if tool in FILE_WRITE_TOOLS:
        for path in _file_targets(tool, tool_input):
            if hit := policy.write(
                _real_path(path, base or caller_root, home_dir), tool
            ):
                return hit
    if tool in SHELL_TOOLS:
        command = tool_input.get("CommandLine")
        if not isinstance(command, str):
            command = tool_input.get("command")
        if not _nonempty(command):
            return
        directory = tool_input.get("Cwd")
        if not _nonempty(directory):
            directory = tool_input.get("cwd")
        if _nonempty(directory) and directory != cwd:
            base = _real_path(directory, base or caller_root, home_dir) or base
        roots = [
            Path(root)
            for raw in ("/tmp", os.getenv("TMPDIR", ""))
            if (root := _real_path(raw.strip()))
        ]
        frame = _Frame(base, home_dir or os.path.expanduser("~"), roots)
        return _evaluate_shell(policy, frame, command)


def _parse_proc_stat(pid: int) -> tuple[str, int, int] | None:
    """Read comm, parent PID and process group, allowing parentheses inside comm."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        left, right = raw.index("("), raw.rindex(")")
        if right <= left:
            return None
        fields = raw[right + 2 :].split()
        return raw[left + 1 : right], int(fields[1]), int(fields[2])
    except (OSError, ValueError, IndexError):
        return None


def snapshot_sibling_procs(flotilla_home: Path, uid: int) -> list[dict]:
    """Snapshot same-uid processes attributed to this board, excluding serve's ancestors and descendants."""
    resolved_home = flotilla_home.expanduser().resolve()
    self_pid = os.getpid()
    stat_info: dict[int, tuple[str, int, int]] = {}
    children_of: dict[int, list[int]] = {}
    same_uid_pids: list[int] = []
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            proc_uid = entry.stat().st_uid
        except OSError:
            continue
        if parsed := _parse_proc_stat(pid):
            stat_info[pid] = parsed
            children_of.setdefault(parsed[1], []).append(pid)
            if proc_uid == uid:
                same_uid_pids.append(pid)

    serve_tree: set[int] = set()
    cur = self_pid
    while cur > 0 and cur not in serve_tree:
        serve_tree.add(cur)
        cur = stat_info[cur][1] if cur in stat_info else 0
    queue = deque([self_pid])
    while queue:
        for child in children_of.get(queue.popleft(), ()):
            if child not in serve_tree:
                serve_tree.add(child)
                queue.append(child)

    results = []
    for pid in same_uid_pids:
        if pid in serve_tree:
            continue
        try:
            raw_env = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        env = dict(item.split(b"=", 1) for item in raw_env.split(b"\0") if b"=" in item)
        fid = env.get(b"FLOTILLA_ID")
        if not fid or proc_flotilla_home(env) != resolved_home:
            continue
        name = env.get(b"FLOTILLA_NAME")
        try:
            raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            raw_cmd = b""
        comm, ppid, pgid = stat_info[pid]
        cmdline = (
            raw_cmd.rstrip(b"\0").replace(b"\0", b" ").decode(errors="replace").strip()
        )
        proc = {
            "pid": pid,
            "pgid": pgid,
            "ppid": ppid,
            "comm": comm,
            "cmdline": cmdline,
        }
        proc["flotilla_id"] = fid.decode(errors="replace")
        proc["flotilla_name"] = name.decode(errors="replace") if name else None
        results.append(proc)
    return results


async def handle_check(server: Server, request: dict) -> tuple[int, str]:
    """Evaluate the board snapshot without holding server.lock across I/O."""
    allow = (0, json.dumps({"action": "allow"}))
    caller_id, tool, tool_input, cwd = map(request.get, ("id", "tool", "input", "cwd"))
    if not all(isinstance(s, str) and s for s in (caller_id, tool)) or not isinstance(
        tool_input, dict
    ):
        return allow
    name = server.log.name_of(caller_id)
    if name is None:
        return allow
    board = server.log.board
    caller = board["sessions"].get(name)
    if caller is None or (mode := effective_mode(board, caller)) == "off":
        return allow
    caller_cwd = caller.get("dir") or ""
    link = server.link(name)
    if link is not None and link.add_dirs is not None:
        add_dirs = list(link.add_dirs)
    else:
        from flotilla.control import argv_add_dirs

        add_dirs = argv_add_dirs(server.argvs.get(name, []))
    siblings = [
        {
            "id": s["id"],
            "name": key,
            "cwd": s.get("dir") or "",
            "running": bool(s.get("running")),
        }
        for key, s in board["sessions"].items()
    ]
    home, uid = server.config.home, os.getuid()
    match = await asyncio.to_thread(
        evaluate_tool_call,
        tool=tool,
        tool_input=tool_input,
        cwd=cwd if isinstance(cwd, str) and cwd else caller_cwd,
        caller_id=caller_id,
        caller_cwd=caller_cwd,
        caller_add_dirs=add_dirs,
        siblings=siblings,
        managed_worktrees=[
            *board.get("worktrees", {}).values(),
            *server.pending_delegate_worktrees.values(),
        ],
        procs_lookup=lambda: snapshot_sibling_procs(home, uid),
    )
    if match is None:
        return allow
    # Mode or session name may have changed during the check.
    name = server.log.name_of(caller_id)
    current = server.log.board["sessions"].get(name) if name else None
    if current is not None:
        mode = effective_mode(server.log.board, current)
    if mode == "off":
        return allow
    if mode == "observe":
        from flotilla.coordination.alerts import raise_alert

        data = {"mode": mode, "rule": match.rule, "tool": tool, "reason": match.reason}
        data.update(
            (key, match.detail.get(key)) for key in ("target", "target_session")
        )
        cmd = match.detail.get("command")
        data["command"] = cmd[:COMMAND_TRUNCATE] if isinstance(cmd, str) else None
        raise_alert(
            server, GUARDRAIL_ALERT, caller_id, f"[observe] {match.reason}", data
        )
    return 0, json.dumps(
        {
            "action": mode,
            "rule": match.rule,
            "reason": match.reason,
            "detail": match.detail,
        }
    )


async def request_guardrail_check(
    serve_socket: Path,
    flotilla_id: str | None,
    tool: str,
    tool_input: dict,
    cwd: str,
    *,
    timeout: float = GUARDRAIL_CHECK_SECONDS,
    failure_action: Literal["allow", "unavailable"] = "allow",
) -> dict:
    """Ask flotilla serve to evaluate a tool call and return the configured action on failure."""
    failure = {"action": failure_action}
    if not flotilla_id or not isinstance(tool_input, dict):
        return failure
    payload = {
        "op": "guardrail_check",
        "id": flotilla_id,
        "tool": tool,
        "input": tool_input,
        "cwd": cwd,
    }
    for attempt in range(2):
        writer = None
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_unix_connection(serve_socket)
                writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
                raw = await reader.readline()
                if raw:
                    break
        except OSError:
            pass
        except ValueError:
            return failure
        finally:
            if writer is not None:
                writer.close()
        if attempt:
            return failure
        await asyncio.sleep(0.25)
    try:
        outer = json.loads(raw)
        if not isinstance(outer, dict) or outer.get("code") != 0:
            return failure
        if failure_action == "unavailable" and type(outer["code"]) is not int:
            return failure
        inner = json.loads(outer["message"])
        if isinstance(inner, dict) and inner.get("action") in (
            "allow",
            "observe",
            "ask",
        ):
            return inner
    except (ValueError, TypeError, KeyError, RecursionError):
        return failure
    return failure
