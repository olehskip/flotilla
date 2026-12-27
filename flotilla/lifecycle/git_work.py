"""Observe confirmed Git work without executing the recorded commands."""

import hashlib
import json
import math
import os
import re
import selectors
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.error import URLError
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from flotilla.infra import artifacts
from flotilla.infra.file_evidence import READ_ONLY_TOOLS, split_assignments

REPO_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
HASH = r"[0-9a-f]{4,64}"
COMMIT_REPORT = re.compile(
    rf"^\[(.+?)(?: \(root-commit\))? ({HASH})\](?: .*)?$", re.MULTILINE
)
PUSH_RANGE = re.compile(rf"^({HASH})\.{{2,3}}({HASH})(?:\s|$)")
PUSH_PLAIN = re.compile(r"^\s*([+*])?\s*(\[new branch\]|[0-9a-f.]+)\s+(\S+) -> (\S+)")
MR_URL = re.compile(r"https?://[^\s<>\"']+?/-/merge_requests/[1-9]\d{0,9}(?!\d)")
MR_CREATE_ENDPOINT = (
    r"(?:(?:https?://[^/\s'\"]+|\$\{?\w+\}?)(?:/[^/\s?#'\"]+)*/api/v4/|/?(?:api/v4/)?)"
    r"projects/[^/\s?#'\"]+/merge_requests/?(?:\?[^\s'\"]*)?"
)
# Text inside which a `<<` starts no here-document: single-quoted strings and arithmetic.
NOT_HEREDOC = re.compile(r"'[^']*'|\$\(\([^)]*\)\)")
# A here-document's start (<<WORD, <<-WORD, <<'WORD', <<"WORD"), not a here-string (<<<).
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*['\"]?([A-Za-z_][\w.-]*)['\"]?")
CANDIDATE = re.compile(
    rf"^\[.+ {HASH}\](?: |$)|^To |^.*\[new branch\]|{HASH}\.{{2,3}}{HASH}\s+\S+ -> |/-/merge_requests/",
    re.MULTILINE,
)
CONTROLS = re.compile(r"[;&|\n]+")
DISPLAY_COMMANDS = set(READ_ONLY_TOOLS).union(
    {"cd", "echo", "less", "more", "printf", "pwd", "sort", "tee", "true", "uniq"}
)


def _command(args):
    return args.get("command") or args.get("CommandLine") or args.get("cmd")


def observe_candidate(tool: str, args: object, result: str) -> bool:
    if not isinstance(args, dict):
        return False
    command = _command(args)
    name = tool.lower() if isinstance(command, str) else ""
    if name not in {"bash", "shell", "terminal"} and "command" not in name:
        return False
    if CANDIDATE.search(result):
        return True
    if "git" not in command:
        return False
    operations, _ = git_context(commands(command), Path("/"))
    return "commit" in operations or "push" in operations


# The answers of Git queries and of their parsing during one read pass, by query; None outside a pass.
PASS_ANSWERS: ContextVar[dict[tuple, object] | None] = ContextVar(
    "PASS_ANSWERS", default=None
)


@contextmanager
def read_pass():
    """Memoize Git queries for one read of the transcript."""
    token = PASS_ANSWERS.set({})
    try:
        yield
    finally:
        PASS_ANSWERS.reset(token)


def remembered(key: tuple, compute):
    answers = PASS_ANSWERS.get()
    if answers is None:
        return compute()
    if key not in answers:
        answers[key] = compute()
    return answers[key]


def git(path: Path, *args: str) -> str:
    return remembered(("git", str(path), args), lambda: run_git(path, *args))


def git_environment(*, isolated: bool = True) -> dict[str, str]:
    """Prevent inherited repository overrides, optional locks and lazy fetches."""
    excluded = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"}
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in excluded and not (isolated and key.startswith("GIT_"))
    }
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    if isolated:
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


def git_command(path, args, *, worktree=False, isolated=True):
    """Build literal Git commands for read-only inspection or managed worktrees."""
    env = git_environment(isolated=isolated)
    argv = ["git"]
    if worktree:
        env["GIT_TERMINAL_PROMPT"] = "0"
        argv.extend(("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"))
        if isolated:
            env["GIT_ATTR_NOSYSTEM"] = "1"
            argv.extend(("-c", f"core.attributesFile={os.devnull}"))
    else:
        env["LC_ALL"] = "C"
        argv.append("--no-pager")
    if path is not None:
        argv.extend(("-C", str(path)))
    return [*argv, *args], env


def run_git_status(path: Path, *args: str, strip: bool = True) -> str | None:
    argv, env = git_command(path, args)
    try:
        output = subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if output.returncode != 0:
        return None
    return output.stdout.strip() if strip else output.stdout.rstrip("\r\n")


def run_git(path: Path, *args: str) -> str:
    return run_git_status(path, *args) or ""


def remote_commits(where: Path) -> set[str] | None:
    def compute() -> set[str] | None:
        stdout = run_git_status(where, "rev-list", "--remotes")
        return None if stdout is None else set(stdout.splitlines())

    return remembered(("remote_commits", str(where)), compute)


def without_heredocs(source: str) -> str:
    """Keep unterminated heredocs and ignore quoted and arithmetic shifts."""
    lines = source.split("\n")
    kept = []
    index = 0
    while index < len(lines):
        line = lines[index]
        kept.append(line)
        index += 1
        inert = [span.span() for span in NOT_HEREDOC.finditer(line)]
        starts = [
            match.groups()
            for match in HEREDOC.finditer(line)
            if not any(start < match.start() < stop for start, stop in inert)
        ]
        for dash, word in starts:
            end = next(
                (
                    at
                    for at in range(index, len(lines))
                    if (lines[at].lstrip("\t") if dash else lines[at]) == word
                ),
                None,
            )
            if end is not None:
                kept.append(lines[end])
                index = end + 1
    return "\n".join(kept)


def command_words(source: str) -> list[list[str]]:
    pieces = []
    try:
        syntax = shlex.shlex(
            without_heredocs(source).replace("\\\n", ""),
            posix=True,
            punctuation_chars=";&|\n",
        )
        syntax.whitespace_split = True
        syntax.commenters = ""
        syntax.whitespace = " \t\r"
        words = []
        for word in syntax:
            if word.strip() and not CONTROLS.fullmatch(word):
                words.append(word)
            elif words:
                pieces.append(words)
                words = []
        if words:
            pieces.append(words)
    except ValueError:
        return pieces
    return pieces


def commands(source: str) -> list[list[str]]:
    pieces = command_words(source)
    if len(pieces) == 1 and len(pieces[0]) >= 3:
        shell, *options, payload = pieces[0]
        if Path(shell).name in {"bash", "dash", "sh", "zsh"} and options in (
            ["-c"],
            ["-lc"],
            ["-cl"],
            ["-l", "-c"],
        ):
            return command_words(payload)
    return pieces


def home_path(value: str) -> str:
    return (
        str(Path.home()) + value[1:]
        if value == "~" or value.startswith("~/")
        else value
    )


def git_context(
    command_list: list[list[str]], cwd: Path
) -> tuple[dict[str, list[tuple[Path, list[str]]]], set[Path]]:
    """Expand ~/ after cd and separate -C only. Attached -C~/x stays literal."""
    operations: dict[str, list[tuple[Path, list[str]]]] = {}
    directories = {cwd}
    for words in command_list:
        _, words = split_assignments(words, r"^[A-Za-z_]\w*=")
        if not words:
            continue
        program, *args = words
        program = Path(program).name
        if program == "cd" and len(args) == 1 and not any(c in args[0] for c in "$`"):
            cwd = cwd / home_path(args[0])
            directories.add(cwd)
        if program != "git":
            continue
        path = cwd
        operands = iter(args)
        for option in operands:
            if not option.startswith("-"):
                operations.setdefault(option, []).append((path, list(operands)))
                directories.add(path)
                break
            if option in ("-C", "-c", "--config-env"):
                value = next(operands, None)
                if option == "-C" and value is not None:
                    path /= home_path(value)
            elif option.startswith("-C"):
                path /= option[2:]
    return operations, directories


# Asks for a worktree's root and its shared Git directory at once, so that one answer serves repository and common_dir.
WORKTREE_QUERY = (
    "rev-parse",
    "--path-format=absolute",
    "--show-toplevel",
    "--git-common-dir",
)


def repository(path: Path) -> Path | None:
    root, _ = _worktree(path)
    return Path(root) if root else None


def _worktree(path):
    root, *shared = git(path, *WORKTREE_QUERY).split("\n")
    return root, Path(shared[0]) if len(shared) == 1 and shared[0] else path


def _clean_url(parts):
    return urlunsplit(
        (parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", "")
    )


def _origin(parts):
    return (
        parts.scheme,
        parts.hostname,
        parts.port or (443 if parts.scheme == "https" else 80),
    )


def labels(remote: str) -> str:
    try:
        if "://" in remote:
            url = urlsplit(remote)
            return _clean_url(url)
    except ValueError:
        return ""
    if re.match(r"^(?:[^@:/]+@)?[^:/]+:.+", remote):
        return remote.rsplit("@", 1)[-1].split("?", 1)[0]
    return Path(remote).name


def remote_name(repo: Path, target: str) -> str:
    safe_target = labels(target)
    for row in git(repo, "remote", "-v").splitlines():
        name, separator, url = row.partition("\t")
        if separator and url.endswith(" (push)") and labels(url[:-7]) == safe_target:
            return name
    return safe_target


def readable_commits(data: str) -> list[dict]:
    rows = (row.partition("\0") for row in data.split("\n"))
    return [{"hash": sha, "message": subject} for sha, sep, subject in rows if sep]


def _commits(repo, revision, *, history=False):
    args = ("log",) if history else ("show", "-s")
    return readable_commits(git(repo, *args, "--format=%H%x00%s", revision, "--"))


def _record(kind, repo, **fields):
    return {"kind": kind, "path": str(repo), "repo": repo.name, **fields}


def reported_commits(result: str, paths: set[Path], known: list[dict]) -> list[dict]:
    recorded = {record["hash"] for record in known if record["kind"] == "commit"}
    output = []
    reports = COMMIT_REPORT.findall(result)
    if not reports:
        return []
    repos = set(filter(None, map(repository, paths)))
    for branch, hash_value in reports:
        matches = {
            repo: rows[0] for repo in repos if (rows := _commits(repo, hash_value))
        }
        if len(matches) == 1:
            repo, commit = matches.popitem()
            if commit["hash"] in recorded:
                continue
            recorded.add(commit["hash"])
            output.append(_record("commit", repo, branch=branch, **commit))
    return output


def push_refs(result: str):
    target = None
    for line in result.splitlines():
        if line.startswith("To "):
            target = line[3:].strip()
        if target is None:
            continue
        fields = line.split("\t")
        if len(fields) == 3 and fields[0] in (" ", "+", "*"):
            origin, _, destination = fields[1].partition(":")
            summary = fields[2]
            if destination.startswith("refs/heads/"):
                yield target, summary, origin, destination.removeprefix("refs/heads/")
        elif match := PUSH_PLAIN.match(line):
            _, summary, origin, destination = match.groups()
            yield target, summary, origin, destination


def recorded_push_tip(
    repo: Path,
    remote: str,
    branch: str,
    origin: str,
    started: str | None,
    finished: str | None,
) -> str:
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", origin):
        return origin
    if not (started or finished):
        return ""
    try:
        first = int(datetime.fromisoformat(started or finished).timestamp())
        last = int(datetime.fromisoformat(finished or started).timestamp())
    except (ValueError, OverflowError, OSError):
        return ""
    entries = git(
        repo,
        "reflog",
        "show",
        "--date=unix",
        "--format=%H%x00%gs%x00%gD",
        f"refs/remotes/{remote}/{branch}",
        "--",
    )
    matching = []
    for row in entries.splitlines():
        parts = row.split("\0")
        if len(parts) != 3:
            continue
        commit, action, selector = parts
        stamp = re.search(r"@\{([0-9]+)\}$", selector)
        if action == "update by push" and stamp and first <= int(stamp[1]) <= last:
            matching.append(commit)
    return matching[0] if len(matching) == 1 else ""


def tool_window(started: str | None, finished: str | None) -> tuple[int, int] | None:
    if not (started and finished):
        return None
    try:
        first = math.floor(datetime.fromisoformat(started).timestamp())
        last = math.ceil(datetime.fromisoformat(finished).timestamp())
    except (ValueError, OverflowError, OSError):
        return None
    return first, last


def reflogs(repo: Path, names: list[str]) -> dict[str, list[tuple[str, str, int, str]]]:
    """Shared rows per ref, newest first. Treat the cached lists as read-only."""
    where = common_dir(repo)
    return remembered(
        ("reflogs", str(where), tuple(names)), lambda: read_reflogs(where, names)
    )


def read_reflogs(
    where: Path, names: list[str]
) -> dict[str, list[tuple[str, str, int, str]]]:
    found: dict[str, list[tuple[str, str, int, str]]] = {name: [] for name in names}
    if not names:
        return found
    entries = git(
        where,
        "log",
        "--walk-reflogs",
        "--ignore-missing",
        "--date=unix",
        "--format=%gD%x00%H%x00%gs%x00%s",
        *names,
        "--",
    )
    for row in entries.splitlines():
        parts = row.split("\0")
        if len(parts) != 4:
            continue
        selector, commit, action, subject = parts
        stamp = re.fullmatch(r"(.+)@\{([0-9]+)\}", selector)
        if stamp and stamp[1] in found:
            found[stamp[1]].append((commit, action, int(stamp[2]), subject))
    return found


def common_dir(repo: Path) -> Path:
    return _worktree(repo)[1]


def refs(repo: Path, prefix: str) -> list[str]:
    return git(
        common_dir(repo), "for-each-ref", "--format=%(refname)", prefix
    ).splitlines()


def message_subject(message: str) -> str:
    paragraph = re.split(r"\n\s*\n", message.strip(), maxsplit=1)[0]
    return " ".join(paragraph.split())


def commit_subjects(args: list[str]) -> set[str] | None:
    words = iter(args)
    for word in words:
        if word == "--":
            break
        if word.startswith("--message="):
            value = word.removeprefix("--message=")
        elif word == "--message":
            value = next(words, None)
        elif re.match(r"^-[A-Za-z]", word) and (option := re.search("[mcCFt]", word)):
            # An option taking a value consumes the remainder of its cluster or the next word.
            value = word[option.end() :] or next(words, None)
            if option[0] != "m":
                continue
        else:
            continue
        if value is not None:
            return None if any(c in value for c in "$`") else {message_subject(value)}
    return None


def reflog_commits(
    repo: Path, window: tuple[int, int], seen: set[str], subjects: set[str] | None
) -> list[dict]:
    first, last = window
    found = []
    for ref, entries in reflogs(repo, refs(repo, "refs/heads/")).items():
        branch = ref.removeprefix("refs/heads/")
        for commit, action, stamp, subject in entries:
            if (
                action.startswith("commit")
                and first <= stamp <= last
                and (subjects is None or " ".join(subject.split()) in subjects)
            ):
                found.append((stamp, commit, branch, subject))
    output = []
    for _, commit, branch, subject in sorted(found, key=lambda row: row[0]):
        if commit in seen:
            continue
        seen.add(commit)
        output.append(
            _record("commit", repo, branch=branch, hash=commit, message=subject)
        )
    return output


PUSH_VALUE_OPTIONS = {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}


def push_targets(args: list[str]) -> tuple[str | None, set[str]] | None:
    words = []
    skip = False
    for word in args:
        if skip:
            skip = False
        elif word in ("--all", "--mirror"):
            return None
        elif re.match(r"^[0-9]*[<>]", word):
            skip = bool(re.fullmatch(r"[0-9]*[<>]{1,2}", word))
        elif word in PUSH_VALUE_OPTIONS:
            skip = True
        elif not word.startswith("-"):
            words.append(word)
    if not words:
        return None, {"HEAD"}
    remote, *refspecs = words
    branches = set()
    for refspec in refspecs or ["HEAD"]:
        source, colon, destination = refspec.removeprefix("+").partition(":")
        name = destination if colon else source
        if name and source:
            branches.add(name.removeprefix("refs/heads/"))
    return remote, branches


def pushed_refs(repo: Path, operations: list[tuple[Path, list[str]]]) -> list[str]:
    remotes = git(repo, "remote").splitlines()
    current = None
    names = set()
    for _, args in operations:
        targets = push_targets(args)
        if targets is None:
            return refs(repo, "refs/remotes/")
        remote, branches = targets
        if "HEAD" in branches:
            if current is None:
                current = git(repo, "symbolic-ref", "--short", "-q", "HEAD")
            branches = (branches - {"HEAD"}) | ({current} if current else set())
        for name in [remote] if remote in remotes else remotes:
            names.update(f"refs/remotes/{name}/{branch}" for branch in branches)
    return sorted(names)


def reflog_pushes(
    repo: Path,
    operations: list[tuple[Path, list[str]]],
    known: list[dict],
    started: str | None,
    finished: str | None,
) -> list[dict]:
    """Infer pushes from remote reflogs, skipping previously recorded tips."""
    window = tool_window(started, finished)
    if window is None:
        return []
    first, last = window
    recorded = {
        (
            record["path"],
            record["remote"],
            record["branch"],
            record["commits"][0]["hash"],
        )
        for record in known
        if record["kind"] == "push" and record["commits"]
    }
    found = []
    existing = set(refs(repo, "refs/remotes/"))
    named = [ref for ref in pushed_refs(repo, operations) if ref in existing]
    for ref, entries in reflogs(repo, named).items():
        remote, _, branch = ref.removeprefix("refs/remotes/").partition("/")
        if not branch or branch == "HEAD":
            continue
        for index, (commit, action, stamp, _) in enumerate(entries):
            if action != "update by push" or not first <= stamp <= last:
                continue
            if (str(repo), remote, branch, commit) in recorded:
                continue
            older = entries[index + 1][0] if index + 1 < len(entries) else None
            summary = f"{older}..{commit}" if older else "[new branch]"
            found.append((stamp, remote, branch, summary, commit))
    return [
        _push(repo, remote, branch, summary, commit, known, started, finished)
        for _, remote, branch, summary, commit in sorted(found, key=lambda row: row[0])
    ]


def _push(repo, remote, branch, summary, origin, known, started, finished):
    commits = carried_commits(
        repo, remote, branch, summary, origin, known, started, finished
    )
    return _record("push", repo, remote=remote, branch=branch, commits=commits)


def carried_commits(
    repo: Path,
    remote: str,
    branch: str,
    summary: str,
    origin: str,
    known: list[dict],
    started: str | None,
    finished: str | None,
) -> list[dict]:
    if found := PUSH_RANGE.match(summary):
        old, new = found.groups()
        return _commits(repo, f"{old}..{new}", history=True)
    if not summary.startswith("[new branch]"):
        return []
    tip = recorded_push_tip(repo, remote, branch, origin, started, finished)
    if not tip:
        return []
    commits = _commits(repo, f"{tip}^{{commit}}")
    if not commits or commits[0]["hash"] != tip:
        return []
    for commit in known:
        if (
            commit["kind"] == "commit"
            and commit["path"] == str(repo)
            and commit["hash"] != tip
            and git(repo, "merge-base", commit["hash"], tip) == commit["hash"]
        ):
            commits.append({"hash": commit["hash"], "message": commit["message"]})
    return commits


def reported_pushes(
    result: str,
    operations: list[tuple[Path, list[str]]],
    known: list[dict],
    started: str | None,
    finished: str | None,
) -> list[dict]:
    if any({"-n", "--dry-run"}.intersection(args) for _, args in operations):
        return []
    paths = {path for path, _ in operations}
    repos = set(filter(None, map(repository, paths)))
    if len(repos) != 1:
        return []
    repo = repos.pop()
    updates = list(push_refs(result))
    if not updates:
        return reflog_pushes(repo, operations, known, started, finished)
    pushes = []
    for target, summary, origin, branch in updates:
        remote = remote_name(repo, target)
        pushes.append(
            _push(repo, remote, branch, summary, origin, known, started, finished)
        )
    return pushes


def _unquoted(source, index=0):
    while index < len(source):
        char = source[index]
        if char in "'\"":
            index = source.find(char, index + 1)
            if index < 0:
                return
        else:
            yield index, char
        index += 1


def call_arguments(source: str, start: int) -> str:
    depth = 0
    for index, char in _unquoted(source, start):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return source[start + 1 : index]
    return source[start + 1 :]


URLLIB_CALL = re.compile(r"\b(?:Request|urlopen)\s*(?=\()")
MR_CREATE_STRING = re.compile(
    rf"(?<=['\"])(?:\{{[^{{}}\r\n]+\}})?{MR_CREATE_ENDPOINT}(?=['\"])"
)

POST_LITERAL = re.compile(r"['\"]POST['\"]")
# A function call's name and its opening parenthesis, not a `def` line.
ANY_CALL = re.compile(r"(?<!def )\b[A-Za-z_][\w.]*\s*(?=\()")
MR_CREATE_ARGUMENT = re.compile(
    rf"[rbfu]{{0,2}}['\"](?:\{{[^{{}}\r\n]+\}})?{MR_CREATE_ENDPOINT}['\"]",
    re.IGNORECASE,
)


def top_level_arguments(arguments: str) -> list[str]:
    parts = []
    depth = 0
    start = 0
    for index, char in _unquoted(arguments):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(arguments[start:index])
            start = index + 1
    parts.append(arguments[start:])
    return [part.strip() for part in parts if part.strip()]


def urllib_post(source: str) -> bool:
    """Require POST evidence and an MR create endpoint in the same call."""
    if not re.search(r"\burllib\b", source):
        return False
    if helper_post(source):
        return True
    for call in URLLIB_CALL.finditer(source):
        arguments = call_arguments(source, call.end())
        method = re.search(r"\bmethod\s*=\s*['\"](\w+)['\"]", arguments)
        if method and method[1].upper() != "POST":
            continue
        parts = top_level_arguments(arguments)
        positional = [part for part in parts if not re.match(r"^\w+\s*=(?!=)", part)]
        if not (
            method
            or len(positional) >= 2
            or any(re.match(r"^data\s*=(?!=)", part) for part in parts)
        ):
            continue
        url = positional[0] if positional else ""
        if MR_CREATE_STRING.search(arguments) or (
            re.fullmatch(r"[A-Za-z_]\w*", url)
            and re.search(
                rf"^\s*{url}\s*=\s*(?:[rbfu]{{0,2}})['\"](?:\{{[^{{}}\r\n]+\}})?"
                rf"{MR_CREATE_ENDPOINT}['\"]",
                source,
                re.MULTILINE | re.IGNORECASE,
            )
        ):
            return True
    return False


def helper_post(source: str) -> bool:
    if not POST_LITERAL.search(source):
        return False
    for call in ANY_CALL.finditer(source):
        arguments = call_arguments(source, call.end())
        if not POST_LITERAL.search(arguments):
            continue
        parts = top_level_arguments(arguments)
        if any(POST_LITERAL.fullmatch(part) for part in parts) and any(
            MR_CREATE_ARGUMENT.fullmatch(part) for part in parts
        ):
            return True
    return False


def without_urllib_calls(source: str) -> str:
    if not re.search(r"\burllib\b", source):
        return source
    pieces = []
    at = 0
    for call in URLLIB_CALL.finditer(source):
        if call.start() < at:
            continue
        pieces.append(source[at : call.end()])
        at = call.end() + len(call_arguments(source, call.end())) + 1
    return "".join(pieces) + source[at:]


def mr_command(command_list: list[list[str]], source: str) -> bool:
    for words in command_list:
        if not words:
            continue
        program = Path(words[0]).name
        if program == "glab" and words[1:3] == ["mr", "create"]:
            return True
        if program != "curl" and not (program == "glab" and words[1:2] == ["api"]):
            continue
        if not any(
            re.fullmatch(MR_CREATE_ENDPOINT, word.removeprefix("--url="))
            for word in words[1:]
        ):
            continue
        options = set(words)
        methods = {word.upper() for word in options}
        if methods & {"GET", "HEAD", "DELETE", "PUT", "PATCH"}:
            continue
        if methods & {"POST", "-XPOST", "--REQUEST=POST", "--METHOD=POST"}:
            return True
        if program == "glab" and options & {"-f", "-F", "--raw-field", "--field"}:
            return True
        if program == "curl" and not options & {"-G", "--get", "-I", "--head"}:
            data_flags = {"--data", "--data-raw", "--data-binary", "--json"}
            flags = data_flags | {"-d", "-F", "--form"}
            if flags & options or any(
                word.partition("=")[0] in data_flags for word in words
            ):
                return True
    return bool(
        re.search(
            r"(?:requests|httpx|client|session)\.post\s*\(|method\s*=\s*['\"]POST['\"]",
            without_urllib_calls(source),
            re.IGNORECASE,
        )
        and MR_CREATE_STRING.search(source)
    ) or urllib_post(source)


def mr_cli_title(command_list: list[list[str]]) -> str | None:
    for words in command_list:
        if not words or Path(words[0]).name != "glab" or words[1:3] != ["mr", "create"]:
            continue
        for index, word in enumerate(words[3:], start=3):
            if word == "--":
                break
            option, equals, value = word.partition("=")
            if option in {"-t", "--title"}:
                if equals:
                    return value
                return words[index + 1] if index + 1 < len(words) else None
    return None


def mr_identity(url: str) -> tuple[tuple[str, str, int], str, int, str] | None:
    try:
        parts = urlsplit(url)
        project, sep, iid = (
            unquote(parts.path).strip("/").rpartition("/-/merge_requests/")
        )
        if parts.scheme not in {"http", "https"} or not parts.hostname or not sep:
            return None
        segments = project.split("/")
        if len(segments) < 2 or not all(map(REPO_SEGMENT.fullmatch, segments)):
            return None
        if not re.fullmatch(r"[1-9]\d{0,9}", iid):
            return None
        return _origin(parts), project, int(iid), _clean_url(parts)
    except ValueError:
        return None


def mr_metadata(data: dict) -> dict:
    pipeline = data.get("head_pipeline")
    return {
        "title": data.get("title") if isinstance(data.get("title"), str) else None,
        "state": data.get("state") if isinstance(data.get("state"), str) else "opened",
        "pipeline_status": pipeline.get("status")
        if isinstance(pipeline, dict) and isinstance(pipeline.get("status"), str)
        else None,
    }


def reported_mrs(result: str, command_list: list[list[str]], source: str) -> list[dict]:
    if not mr_command(command_list, source):
        return []
    try:
        body = json.loads(result)
    except ValueError:
        body = None
    data = body if isinstance(body, dict) else {}
    url = data.get("web_url")
    urls = (
        [url]
        if isinstance(url, str)
        else MR_URL.findall(result)
        if body is None
        else []
    )
    metadata = mr_metadata(data)
    if metadata["title"] is None:
        metadata["title"] = mr_cli_title(command_list)
    output = {}
    for url in urls:
        if identity := mr_identity(url):
            _, project, number, clean = identity
            output[clean] = {
                "kind": "merge_request",
                "repo": project,
                "project": project,
                "number": number,
                "url": clean,
                **metadata,
            }
    return list(output.values())


def tool_key(conversation: str, agent: str | None, tool_id: str) -> str:
    return hashlib.sha256(
        json.dumps([conversation, agent, tool_id]).encode()
    ).hexdigest()


def script_candidate(words: list[str]) -> bool:
    for word in words:
        if re.match(r"^[A-Za-z_]\w*=", word):
            continue
        program = Path(word).name
        if program not in {"command", "env"}:
            return program not in DISPLAY_COMMANDS
    return False


def quiet_commits(
    operations: list[tuple[Path, list[str]]],
    confirmed: list[dict],
    known: list[dict],
    started: str | None,
    finished: str | None,
) -> list[dict]:
    """Filter quiet commits by subject only when every invocation supplied a literal message."""
    window = tool_window(started, finished)
    if window is None:
        return []
    done = {record["path"] for record in confirmed if record["kind"] == "commit"}
    seen = {
        record["hash"] for record in known + confirmed if record["kind"] == "commit"
    }
    subjects: dict[Path, set[str] | None] = {}
    for path, args in operations:
        repo = repository(path)
        if repo is None:
            continue
        found = commit_subjects(args)
        if repo not in subjects:
            subjects[repo] = found
        elif subjects[repo] is not None:
            subjects[repo] = None if found is None else subjects[repo] | found
    return [
        row
        for repo, names in subjects.items()
        if str(repo) not in done
        for row in reflog_commits(repo, window, seen, names)
    ]


def observed_git(
    candidate: tuple,
    fallback: Path,
    transcript: str,
    agent: str | None,
    known: list[dict],
) -> list[dict]:
    item, args, record_cwd, result = candidate
    command = _command(args)
    command_list = commands(command)
    keys = ("cwd", "workdir", "workDir", "working_directory", "Cwd")
    values = (args.get(key) for key in keys)
    cwd = next((v for v in values if isinstance(v, str) and v), record_cwd)
    path = fallback / cwd if cwd else fallback
    operations, paths = git_context(command_list, path)
    key = tool_key(transcript, agent, item["id"])
    records = []
    times = item["ts"], item["result_ts"]
    commits = operations.get("commit", [])
    if not item["error"]:
        if "commit" in operations or (
            not operations and any(script_candidate(words) for words in command_list)
        ):
            records += reported_commits(
                result,
                {each for each, _ in commits} or paths,
                known,
            )
        records += quiet_commits(commits, records, known, *times)
        records += reported_mrs(result, command_list, command)
    pushes = operations.get("push", [])
    records += reported_pushes(result, pushes, known + records, *times)
    return [
        {
            "id": f"{key}:{index}",
            "tool_id": item["id"],
            "agent_id": agent,
            "ts": item["result_ts"] or item["ts"],
            **activity,
        }
        for index, activity in enumerate(records)
    ]


def public_activity(activity: dict) -> dict:
    return {key: value for key, value in activity.items() if key != "path"}


class NoRedirect(HTTPRedirectHandler):
    """Keep the GitLab credential on the configured request origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return


def gitlab_credentials() -> tuple[str, str]:
    url, token = (
        os.environ.get(key, "").strip() for key in ("GITLAB_URL", "GITLAB_TOKEN")
    )
    path = os.environ.get("FLOTILLA_GITLAB_ENV", "").strip()
    if not path or (url and token):
        return url, token
    from flotilla.infra.local_env import parse_env_lines

    try:
        fields = parse_env_lines(
            Path(path).expanduser().read_text(encoding="utf-8").splitlines()
        )
    except OSError:
        return url, token
    return url or fields.get("GITLAB_URL", "").strip(), token or fields.get(
        "GITLAB_TOKEN", ""
    ).strip()


def _is_pushed(record, pushed):
    path, sha = record["path"], record["hash"]
    if (path, sha) in pushed:
        return True
    repo = Path(path)
    if not repo.is_dir():
        return False
    reachable = remote_commits(common_dir(repo))
    return (
        sha in reachable
        if reachable is not None
        else bool(git(repo, "branch", "-r", "--contains", sha))
    )


class GitLab:
    """Cache review statuses for display and refresh batches in order."""

    def __init__(self):
        self.cache: dict[str, dict] = {}
        self.http = build_opener(ProxyHandler({}), NoRedirect())

    def _apply_status(self, activity: dict, status: dict | None) -> dict:
        url = activity["url"]
        if status is not None:
            self.cache[url] = status
        return {
            **activity,
            **self.cache.get(url, {}),
            "live_unavailable": status is None,
        }

    def refresh(self, activity: dict, base: str, token: str) -> dict:
        return self._apply_status(activity, self.fetch(activity, base, token))

    def _reviews(self, activities):
        if not activities:
            return []
        base, token = gitlab_credentials()
        if len(activities) == 1:
            return [self.refresh(activities[0], base, token)]
        with ThreadPoolExecutor(max_workers=min(4, len(activities))) as pool:
            statuses = list(
                pool.map(lambda row: self.fetch(row, base, token), activities)
            )
        return [
            self._apply_status(row, status) for row, status in zip(activities, statuses)
        ]

    def view(self, records: list[dict]) -> dict:
        result = {"commits": [], "pushes": [], "merge_requests": []}
        pushed = {
            (row["path"], commit["hash"])
            for row in records
            if row["kind"] == "push"
            for commit in row["commits"]
        }
        sorted_records = sorted(records, key=lambda row: row["ts"] or "", reverse=True)
        mr_activities: list[dict] = []
        with read_pass():
            for record in sorted_records:
                activity = public_activity(record)
                if record["kind"] == "commit":
                    activity["pushed"] = _is_pushed(record, pushed)
                    result["commits"].append(activity)
                elif record["kind"] == "push":
                    result["pushes"].append(activity)
                else:
                    mr_activities.append(activity)
        result["merge_requests"] = self._reviews(mr_activities)
        return result

    def fetch(self, activity: dict, base: str, token: str) -> dict | None:
        """Read one MR from the fixed GitLab origin, never the transcript URL."""
        identity = mr_identity(activity["url"])
        try:
            root = urlsplit(base)
            origin = _origin(root)
            if (
                not token
                or not identity
                or identity[0] != origin
                or root.username is not None
                or root.password is not None
            ):
                return None
            project = quote(activity["project"], safe="")
            path = f"{root.path.rstrip('/')}/api/v4/projects/{project}/merge_requests/{activity['number']}"
            endpoint = urlunsplit((root.scheme, root.netloc, path, "", ""))
            request = Request(
                endpoint, headers={"PRIVATE-TOKEN": token, "Accept": "application/json"}
            )
            with self.http.open(request, timeout=2) as response:
                data = json.loads(response.read(512 * 1024))
            if isinstance(data, dict) and isinstance(data.get("state"), str):
                return mr_metadata(data)
        except (OSError, URLError, HTTPException, ValueError):
            pass
        return None


_DIFF_FILES = 200
_DIFF_LINES = 8000
_DIFF_BYTES = 4 * 1024 * 1024
_HUNK = re.compile(rb"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _diff_output(root: Path, *args: str, expected: int = 0) -> tuple[bytes, bool]:
    """Bound Git output while reading, including a patch with no newlines."""
    argv, env = git_command(root, ["--literal-pathspecs", *args], worktree=True)
    env["LC_ALL"] = "C"
    data = bytearray()
    deadline = monotonic() + 5
    with (
        subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process,
        selectors.DefaultSelector() as selector,
    ):
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            while len(data) <= _DIFF_BYTES:
                if monotonic() >= deadline or not selector.select(
                    deadline - monotonic()
                ):
                    raise ValueError("Git diff timed out")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    if process.wait(timeout=1) != expected:
                        raise ValueError("Git could not read this diff")
                    return bytes(data), False
                data.extend(chunk)
            if expected:
                raise ValueError("Unsafe Git filter configuration")
            return bytes(data[:_DIFF_BYTES]), True
        finally:
            if process.poll() is None:
                process.kill()


def _diff_file(path: str, status: str) -> dict:
    """Initialize a file record, including files with no textual changes."""
    return {
        "path": path,
        "status": status,
        "insertions": 0,
        "deletions": 0,
        "binary": False,
        "truncated": False,
        "hunks": [],
    }


def _parse_patch(row: dict, patch: bytes, remaining: int) -> int:
    """Number both sides independently and count only displayed lines."""
    lines = None
    for raw in BytesIO(patch):
        line = raw.removesuffix(b"\n")
        if header := _HUNK.match(line):
            old, new = map(int, header.groups())
            lines = []
            row["hunks"].append(
                {"header": line.decode("utf-8", "replace"), "lines": lines}
            )
        elif line.startswith(b"Binary files "):
            row["binary"] = True
        elif lines is not None and line[:1] in (b"+", b"-", b" "):
            if not remaining:
                row["truncated"] = True
                break
            kind = {b"+": "add", b"-": "del", b" ": "ctx"}[line[:1]]
            lines.append(
                {
                    "kind": kind,
                    "old_line": None if kind == "add" else old,
                    "new_line": None if kind == "del" else new,
                    "text": line[1:].decode("utf-8", "replace"),
                }
            )
            old += kind != "add"
            new += kind != "del"
            row["insertions"] += kind == "add"
            row["deletions"] += kind == "del"
            remaining -= 1
    return remaining


def _tracked_diff(
    root: Path, revisions: list[str], paths: list[str]
) -> tuple[list[dict], int, int, bool]:
    """Pair Git's NUL-delimited raw paths with its patches in the same order."""
    options = [
        "-c",
        "diff.suppressBlankEmpty=false",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--ignore-submodules=all",
        "--find-renames",
    ]
    if paths:
        # A destination-only pathspec hides the source from Git's rename detection.
        names, incomplete = _diff_output(
            root, *options, "--diff-filter=R", "--name-status", "-z", *revisions, "--"
        )
        if incomplete:
            return [], _DIFF_LINES, 0, True
        fields = iter(names.split(b"\0"))
        for _, source, destination in zip(fields, fields, fields):
            if destination == os.fsencode(paths[0]):
                paths = [*paths, os.fsdecode(source)]
                break
    data, truncated = _diff_output(
        root,
        *options,
        "--raw",
        "-z",
        "-p",
        "--unified=3",
        *revisions,
        "--",
        *paths,
    )
    raw, _, body = data.partition(b"\0\0")
    fields = iter(raw.decode("utf-8", "replace").split("\0", _DIFF_FILES * 3 + 1))
    patches = iter(body.split(b"\ndiff --git ", _DIFF_FILES * 2))
    files = []
    remaining = _DIFF_LINES
    for metadata in fields:
        if not metadata:
            break
        if len(files) == _DIFF_FILES or not remaining:
            truncated = True
            break
        status = metadata.split()[-1][0]
        path = next(fields, None)
        if path is None:
            break
        row = _diff_file(path, status if status in ("A", "D", "R") else "M")
        if status == "R":
            row["old_path"] = path
            row["path"] = next(fields, "")
        files.append(row)
        patch = next(patches, b"")
        if status == "T":
            remaining = _parse_patch(row, patch, remaining)
            patch = next(patches, b"")
        remaining = _parse_patch(row, patch, remaining)
        if row["truncated"] or (truncated and (not patch or body.endswith(patch))):
            row["truncated"] = truncated = True
            break
    return files, remaining, _DIFF_BYTES - len(data), truncated


def _untracked_diff(
    root: Path, paths: list[str], files: list[dict], remaining: int, budget: int
) -> bool:
    """Read only Git-listed regular files through pinned directory descriptors."""
    data, truncated = _diff_output(
        root, "ls-files", "--others", "--exclude-standard", "-z", "--", *paths
    )
    for name in data.split(b"\0", _DIFF_FILES + 1):
        if not name:
            break
        if not remaining or len(files) == _DIFF_FILES or budget <= 0:
            return True
        path = Path(os.fsdecode(name))
        row = _diff_file(name.decode("utf-8", "replace"), "A")
        files.append(row)
        try:
            with (
                artifacts.open_root(root) as directory,
                artifacts.open_folder(directory, path.parts[:-1]) as folder,
            ):
                _, content = artifacts.pinned_bytes(root, folder, path, budget)
        except (OSError, artifacts.ArtifactError):
            row["truncated"] = truncated = True
            continue
        budget -= len(content)
        if b"\0" in content[:8000]:
            row["binary"] = True
        elif content:
            count = content.count(b"\n") + int(not content.endswith(b"\n"))
            lines = content.split(b"\n", remaining + 1)[: min(remaining, count)]
            row["insertions"] = len(lines)
            row["hunks"].append(
                {
                    "header": f"@@ -0,0 +1,{count} @@",
                    "lines": [
                        {
                            "kind": "add",
                            "old_line": None,
                            "new_line": i,
                            "text": line.decode("utf-8", "replace"),
                        }
                        for i, line in enumerate(lines, 1)
                    ],
                }
            )
            if count > remaining:
                row["truncated"] = True
                return True
            remaining -= count
    return truncated


def code_diff(
    path: Path, scope: str = "working", file: str | None = None, base: str | None = None
) -> dict:
    """Compare the checkout to HEAD or committed branch work to its merge base."""
    path = Path(path).resolve()
    root = repository(path)
    if not root or not path.is_relative_to(root):
        raise ValueError("Session directory is not in a Git working tree")
    if scope not in ("working", "branch"):
        raise ValueError("Invalid diff scope")
    paths = []
    if file is not None:
        if (
            not file
            or "\x00" in file
            or "\\" in file
            or any(part in ("", ".", "..", ".git") for part in file.split("/"))
            or not (root / file).resolve().is_relative_to(root)
        ):
            raise ValueError("Invalid Git file path")
        paths.append(file)
    head = git(root, "rev-parse", "--verify", "HEAD")
    if scope == "branch":
        refs = (
            [base]
            if base
            else ["refs/heads/main", "refs/remotes/origin/HEAD", "refs/heads/master"]
        )
        for ref in refs:
            tip = git(
                root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"
            )
            if tip:
                break
        if not head or not tip:
            raise ValueError("No branch comparison base available")
        revisions = [f"{tip}...{head}"]
    else:
        # Refuse local clean/process filters, which Git can execute even on a read.
        _diff_output(
            root,
            "config",
            "--includes",
            "--name-only",
            "--get-regexp",
            r"^filter\..*\.(clean|process)$",
            expected=1,
        )
        revisions = [head or git(root, "hash-object", "-t", "tree", "--stdin")]
    files, remaining, budget, truncated = _tracked_diff(root, revisions, paths)
    if scope == "working" and not truncated:
        truncated = _untracked_diff(root, paths, files, remaining, budget)
    if file is not None:
        files = [row for row in files if row["path"] == file]
    return {"files": files, "truncated": truncated}
