"""Find literal file destinations in completed tool calls without running them."""

import os
import re
import shlex
from itertools import pairwise
from pathlib import Path

from flotilla.infra.paths import deepest_root

MAX_EVIDENCE_BYTES = 64 * 1024
MAX_TOOL_PATHS = 32
WRITE_PATH_KEYS = ("file_path", "path", "TargetFile")
SHELL_TOOLS = frozenset(
    {"bash", "shell", "exec_command", "run_command", "run_shell_command", "terminal"}
)
WRITE_TOOLS = frozenset(
    {
        "write",
        "edit",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
OUTPUT_FLAGS = {
    "curl": ("-o", "--output"),
    "wget": ("-O", "--output-document"),
    **dict.fromkeys(("gcc", "g++", "clang", "clang++", "rustc"), ("-o",)),
}
REMOTE_TOOLS = frozenset({"ssh", "scp", "sftp", "rsync", "podman"})
REMOTE_COMMAND = re.compile(r"\b(?:ssh|scp|sftp|rsync|docker|podman)\b")
READ_ONLY_TOOLS = frozenset({"cat", "grep", "head", "rg", "tail", "wc"})
SHELL_PROGRAMS = frozenset({"sh", "bash", "dash", "zsh", "fish"})
COMMAND_WRAPPERS = SHELL_PROGRAMS.union(
    {"command", "exec", "env", "nohup", "setsid", "sudo", "timeout", "time", "builtin"}
)
DELIMITERS = frozenset({";", "\n", "&&", "||", "|", "&"})
REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>"})
OPERATORS = REDIRECTS | DELIMITERS | {"<", "<>", "<&", ">&"}
# Keep raw shell operators distinct from text that merely happens to contain one.
SHELL_TOKEN = re.compile(
    r"""[ \t\r]+|\#[^\n]*|(?:&&|\|\||&>>|&>|>>|>\||<<-?|<&|>&|<>|[;\n|&<>()])|"""
    r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\[^\n]|[^\s'";|&<>()\\])+"""
)
WRITTEN_LINE = re.compile(r"^Wrote (?P<path>/[^\r\n]+)$")


def literal_path(value: object, cwd: Path) -> Path | None:
    """Resolve a literal operand lexically without touching the filesystem."""
    if (
        not isinstance(value, str)
        or not value
        or value.startswith(("-", "~"))
        or any(mark in value for mark in "$\x60*?[]{}")
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return None
    path = cwd / value
    if ".." in path.parts:
        return None
    try:
        if len(os.fsencode(value)) >= 4096:
            return None
    except UnicodeEncodeError:
        return None
    return path


def shell_parts(command: str) -> list[tuple[list[tuple[str, bool]], str]] | None:
    """Split simple shell stages into decoded words and actual operators."""
    if "$(" in command or "\x60" in command:
        return None
    return _stages(command, directories=False)


def _paths(values, cwd):
    """Keep only literal local paths."""
    return [path for value in values if (path := literal_path(value, cwd)) is not None]


def output_options(words, options, *, stop_at_separator=False):
    """Yield separate operands and long option assignments in command order."""
    for index, word in enumerate(words[1:], 1):
        if stop_at_separator and word == "--":
            break
        if word in options and index + 1 < len(words):
            yield words[index + 1]
        elif word.startswith("--"):
            option, equal, value = word.partition("=")
            if equal and option in options:
                yield value


def output_words(words: list[str], *, container: bool = False) -> list[str]:
    """Return explicit literal destination operands for known output tools."""
    if not words:
        return []
    tool = Path(words[0]).name
    if tool == "tee":
        return [word for word in words[1:] if not word.startswith("-")]
    options = OUTPUT_FLAGS.get(tool, ("-o", "--output") if container else ())
    return list(output_options(words, options))


DOCKER_VALUE_OPTIONS = frozenset({"-v", "--volume", "--mount", "--tmpfs"}).union(
    {"-e", "--env", "--env-file", "-w", "--workdir", "-u", "--user", "--name"},
    {"--entrypoint", "--network", "--gpus", "--memory", "-m", "-p", "--publish"},
    {"--label", "-l", "--cpus", "--add-host"},
)


def docker_outputs(
    words: list[str], cwd: Path, written: list[str]
) -> tuple[list[Path], bool]:
    """Map Docker output evidence through writable local bind mounts."""
    if len(words) < 2 or words[1] != "run":
        return [], False
    bindings: dict[Path, Path | None] = {}
    command = []
    # Docker options precede the image. Known value options consume their next word.
    index = 2
    while index < len(words):
        word = words[index]
        if word == "--" or not word.startswith("-"):
            command = words[index + (2 if word == "--" else 1) :]
            break
        flag, equal, value = word.partition("=")
        if flag in DOCKER_VALUE_OPTIONS and not equal:
            index += 1
            if index >= len(words):
                return [], False
            value = words[index]
        index += 1
        # Read-only and named mounts shadow a less specific writable bind.
        source = None
        if flag in {"-v", "--volume"}:
            parts = value.split(":")
            host, target, mode = (
                ("", value, "") if len(parts) == 1 else (parts + [""])[:3]
            )
            if host.startswith(("/", "./")) and "ro" not in mode.split(","):
                source = literal_path(host, cwd)
        elif flag == "--tmpfs":
            target = value.partition(":")[0]
        elif flag == "--mount":
            options = (item.partition("=") for item in value.split(","))
            aliases = {"dst", "target", "destination"}
            target = next((val for key, _, val in options if key in aliases), "")
        else:
            continue
        if not target.startswith("/") or not (
            target_path := literal_path(target, Path("/"))
        ):
            return [], False
        bindings[target_path] = source
    found = []
    for value in [*output_words(command, container=True), *written]:
        if not value.startswith("/") or not (target := literal_path(value, Path("/"))):
            continue
        mount = deepest_root(target, bindings)
        if mount is not None and (host := bindings[mount]):
            found.append(host / target.relative_to(mount))
    # Only the discovery worker can confirm an exact host bind is a regular file.
    found.extend(host for host in bindings.values() if host is not None)
    return found, True


def split_assignments(words, pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*="):
    """Split leading shell assignments from command operands in one pass."""
    for index, word in enumerate(words):
        if not re.match(pattern, word):
            return words[:index], words[index:]
    return words, []


def _operands(stage):
    """Separate command arguments from redirection destinations."""
    words, redirects = [], []
    redirect = None
    for word, operator in stage:
        if operator:
            redirect = word
            continue
        if redirect is None:
            words.append(word)
        elif redirect in REDIRECTS:
            redirects.append(word)
        redirect = None
    return words, redirects


def shell_paths(command: str, cwd: Path, written: list[str]) -> list[Path]:
    """Collect outputs from supported literal stages in a Bash tool call."""
    stages = shell_parts(command)
    if stages is None:
        # Explicit tool output still supplies evidence for local, complex commands.
        if REMOTE_COMMAND.search(command):
            return []
        return _paths(written, cwd)
    paths = []
    mapped_results = False
    if any(separator == "||" for _, separator in stages):
        return []
    gated = False
    previous = ""
    for stage, separator in stages:
        # A pipeline stage or asynchronous command cannot establish the parent cwd.
        subshell = previous == "|" or separator in {"|", "&"}
        previous = separator
        may_skip = gated
        gated = separator == "&&" or may_skip and separator == "|"
        operands, redirects = _operands(stage)
        assignments, words = split_assignments(operands)
        if any(
            word.startswith(("DOCKER_HOST=", "DOCKER_CONTEXT=")) for word in assignments
        ):
            return []
        if words:
            tool = Path(words[0]).name
            if tool in REMOTE_TOOLS or (
                tool in COMMAND_WRAPPERS
                and any(REMOTE_COMMAND.search(word) for word in words[1:])
            ):
                return []
            # A non-cd && branch may be skipped even when a later command succeeds.
            if may_skip:
                continue
            if tool == "cd":
                if subshell:
                    continue
                if (
                    len(words) != 2
                    or (directory := literal_path(words[1], cwd)) is None
                ):
                    return []
                cwd = directory
                if separator == "&&":
                    gated = False
                continue
            if tool == "docker":
                docker, mapped_results = docker_outputs(words, cwd, written)
                if not mapped_results:
                    return []
                paths.extend(docker)
            else:
                redirects.extend(output_words(words))
        if may_skip:
            continue
        paths.extend(_paths(redirects, cwd))
    if not mapped_results:
        paths.extend(_paths(written, cwd))
    return paths


def bounded_command(command):
    """Bound character count before allocating the encoded command."""
    return (
        isinstance(command, str)
        and len(command) <= MAX_EVIDENCE_BYTES
        and len(command.encode("utf-8", "replace")) <= MAX_EVIDENCE_BYTES
    )


def changed_paths(changes: list):
    """Yield only path fields from the bounded prefix of an edit batch."""
    return (
        change.get("path")
        for change in changes[:MAX_TOOL_PATHS]
        if isinstance(change, dict)
    )


def output_candidates(tool: str, args: object, result: str, cwd: Path) -> list[Path]:
    """Find output paths, with exact Docker binds for callers checking their metadata."""
    tool = tool.strip().lower().replace(" ", "_")
    if not isinstance(args, dict) or tool not in SHELL_TOOLS | WRITE_TOOLS:
        return []
    result_prefix = result[:MAX_EVIDENCE_BYTES].encode("utf-8", errors="replace")
    source = result_prefix[:MAX_EVIDENCE_BYTES].decode("utf-8", errors="ignore")
    if len(result) > MAX_EVIDENCE_BYTES or len(result_prefix) > MAX_EVIDENCE_BYTES:
        source = source.rpartition("\n")[0]
    written = [
        match["path"]
        for line in source.splitlines()
        if (match := WRITTEN_LINE.fullmatch(line))
    ]
    if tool in SHELL_TOOLS:
        command = args.get("command")
        if not bounded_command(command):
            return []
        candidates = shell_paths(command, cwd, written)
    else:
        changes = args.get("changes")
        values = [args.get(key) for key in WRITE_PATH_KEYS]
        if isinstance(changes, list):
            values.extend(changed_paths(changes))
        values.extend(written)
        candidates = _paths(values, cwd)
    return list(dict.fromkeys(candidates))[:MAX_TOOL_PATHS]


SHELL_COMPOUND = frozenset({"if", "then", "elif", "else", "fi", "case", "esac"}).union(
    {"for", "select", "while", "until", "do", "done"},
    {"function", "{", "}", "!", "coproc"},
)


def directory_stages(command: str) -> list[tuple[list[tuple[str, bool]], str]]:
    """Read simple top-level shell stages, skipping literal heredoc contents."""
    if not bounded_command(command):
        return []
    return _stages(command, directories=True) or []


def _stages(command, *, directories):
    """Tokenize shell input, allowing literal heredocs only for directory evidence."""
    command = command.replace("\\\n", "")
    stages = []
    stage = []
    heredocs = []
    pos = 0
    while pos < len(command):
        match = SHELL_TOKEN.match(command, pos)
        if match is None:
            return None
        token = match.group()
        pos = match.end()
        if token.startswith("#") or not token.strip() and token != "\n":
            continue
        if token in ("(", ")") or (directories and ("$(" in token or "`" in token)):
            return None
        if not directories and token.startswith("<<"):
            return None
        if token in DELIMITERS:
            if stage:
                if directories and stage[0][0] in SHELL_COMPOUND:
                    return []
                stages.append((stage, token))
                stage = []
            if token == "\n":
                for end, strip_tabs in heredocs:
                    while pos < len(command):
                        newline = command.find("\n", pos)
                        end_of_line = len(command) if newline < 0 else newline
                        line = command[pos:end_of_line]
                        pos = end_of_line + 1
                        if (line.lstrip("\t") if strip_tabs else line) == end:
                            break
                    else:
                        return []
                heredocs.clear()
            continue
        if token in OPERATORS or token in {"<<", "<<-"}:
            stage.append((token, True))
            continue
        word = shlex.split(token)[0]
        if directories and stage and stage[-1] in {("<<", True), ("<<-", True)}:
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+", word):
                return []
            heredocs.append((word, stage[-1][0] == "<<-"))
        stage.append((word, False))
    if heredocs:
        return []
    if stage:
        if directories and stage[0][0] in SHELL_COMPOUND:
            return []
        stages.append((stage, ""))
    return stages


def directory_evidence(command: str, cwd: Path) -> tuple[list[Path], list[Path]]:
    """Find literal directory and detached writer-log evidence without shell execution."""
    directories, logs = {}, {}
    stages = directory_stages(command)
    if any(separator == "||" for _, separator in stages):
        return [], []
    previous = ""
    for stage, separator in stages:
        may_skip = previous == "&&"
        piped = previous == "|" or separator == "|"
        previous = separator
        if may_skip or piped or not stage or stage[0][1]:
            continue
        tool = Path(stage[0][0]).name
        if (
            tool in {"cd", "mkdir"}
            and (tool != "cd" or separator != "&")
            and all(not operator for _, operator in stage)
        ):
            operands = [word for word, _ in stage[1:]]
            if tool == "mkdir" and operands[:1] == ["-p"]:
                operands = operands[1:]
            if operands[:1] == ["--"]:
                operands = operands[1:]
            if not operands or any(word.startswith("-") for word in operands):
                continue
            if tool == "cd" and len(operands) != 1:
                continue
            for path in _paths(operands, cwd):
                directories[path] = None
                if tool == "cd":
                    cwd = path
                    if separator == "&&":
                        previous = ""
            continue
        launch = stage[1:] if tool == "setsid" else stage
        if separator != "&" or len(launch) < 4 or Path(launch[0][0]).name != "nohup":
            continue
        if launch[1][1] or Path(
            launch[1][0]
        ).name in REMOTE_TOOLS | COMMAND_WRAPPERS | {"docker"}:
            continue
        for (token, operator), (operand, operand_operator) in pairwise(launch):
            if token in REDIRECTS and operator and not operand_operator:
                path = literal_path(operand, cwd)
                if path is not None:
                    logs[path] = None
                break
    return list(directories), list(logs)
