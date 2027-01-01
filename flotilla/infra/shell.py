"""Parse shell commands for guardrails and delegate access checks."""

import os
import re
import shlex
from typing import Literal

Mode = Literal["guardrail", "read", "edit"]
SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "{", "}"}
DEV_IGNORE_PATHS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})
REDIRECT_RE = re.compile(r"^[<>&|]+$")
ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
SHELL_C_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
PUNCT_SPLIT_RE = re.compile(r"&&|\|\||&>>|&>|>>|>\||>&|<>|<<-|<<|<&|[;&|<>()\n]")
WRITE_REDIRECTS = (">", ">>", ">|", "&>", "&>>", "1>", "2>", "1>>", "2>>", "<>")


def has_subshell_or_backtick(command: str) -> bool:
    """Detect substitutions outside single quotes, ignoring escaped characters."""
    chars = iter(enumerate(command))
    for i, ch in chars:
        if ch == "\\":
            next(chars, None)
        elif ch == "'":
            next((pos for pos, char in chars if char == "'"), None)
        elif command.startswith(("`", "$(", "<(", ">("), i):
            return True
    return False


_BOUNDARY = " \t\r\n;|&(){}"
# Only unquoted redirections to /dev/null or between stdout and stderr are benign.
_NULL = r">[>|]?[ \t]*/dev/null"
_BENIGN = re.compile(rf"(?:[12&]?{_NULL}|[12]?>&[ \t]*[12])(?=$|[{_BOUNDARY}])")
_ATTACHED = re.compile(rf"{_NULL}(?=$|[{_BOUNDARY}])")


def _shell_text(text: str, mode: Mode, *, redirects: bool = False) -> str:
    """Normalize comments and newlines, or strip benign redirects, outside quotes."""
    out = []
    quote = None
    i = 0
    boundary = True
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'" and i + 1 < len(text):
            pair = text[i : i + 2]
            if mode == "guardrail" or redirects or quote or pair != "\\\n":
                out.append(pair)
            # Delegates use the raw preceding character even when escaped.
            boundary = mode != "guardrail" and pair[-1] in _BOUNDARY
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif redirects:
            pattern = _BENIGN if boundary else _ATTACHED
            if (ch != ">" or i == 0 or text[i - 1] not in "<>&0123456789") and (
                match := pattern.match(text, i)
            ):
                out.append(" ")
                i = match.end()
                boundary = False
                continue
        elif ch == "#" and boundary:
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        elif mode != "guardrail" and ch in "\r\n":
            ch = " ; "
        boundary = text[i] in _BOUNDARY
        out.append(ch)
        i += 1
    return "".join(out)


def segments(command: str, mode: Mode) -> list[str | list[str]]:
    """Keep subshell markers and raise on malformed input only for guardrails."""
    guard = mode == "guardrail"
    text = _shell_text(command, mode)
    if mode == "read":
        text = _shell_text(_shell_text(text, mode, redirects=True), mode)
    lexer = shlex.shlex(
        text, posix=True, punctuation_chars=";&|<>()\n" if guard else True
    )
    if guard:
        lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    punctuation = set(lexer.punctuation_chars)
    separators = _SEPARATORS | ({"\n"} if guard else {"|&"})
    items = []
    part = []
    try:
        for token in lexer:
            if mode == "read" and token == "&":
                return []
            words = (
                PUNCT_SPLIT_RE.findall(token)
                if guard and token and punctuation.issuperset(token)
                else [token]
            )
            for word in words:
                if word not in separators:
                    part.append(word)
                    continue
                if part:
                    items.append(part)
                    part = []
                if guard and word in ("(", ")"):
                    items.append(word)
    except ValueError:
        if guard:
            raise
        return []
    if part:
        items.append(part)
    return items


def redirects(
    tokens: list[str], mode: Literal["edit", "guardrail"]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Strip guardrail redirects, but keep delegate operands and attached spelling."""
    out = []
    writes = []
    words = iter(enumerate(tokens))
    for i, token in words:
        if mode == "edit":
            if token in WRITE_REDIRECTS and i + 1 < len(tokens):
                writes.append((tokens[i + 1], tokens[i + 1]))
            for prefix in WRITE_REDIRECTS:
                if token.startswith(prefix) and len(token) > len(prefix):
                    writes.append((token[len(prefix) :], token))
            continue
        if not REDIRECT_RE.match(token) or ("<" not in token and ">" not in token):
            out.append(token)
            continue
        if out and out[-1].isdigit():
            out.pop()
        _, target = next(words, (None, ""))
        if ">" not in token or not target:
            continue
        if token.endswith(">&") and (target.isdigit() or target == "-"):
            continue
        if target not in DEV_IGNORE_PATHS and not target.startswith("/dev/fd/"):
            writes.append((target, target))
    return out if mode == "guardrail" else tokens, writes


def flags(names: str) -> frozenset[str]:
    """Build an immutable allowlist from whitespace-separated names."""
    return frozenset(names.split())


_COMMON = {
    "command": (),
    "nohup": (),
    "time": (),
    "nice": flags("-n --adjustment"),
    "timeout": flags("-s -k --signal --kill-after"),
}
_GUARD_WRAPPERS = _COMMON | {
    "env": flags("-u -C -S --unset --chdir --split-string"),
    "exec": ("-a",),
    "stdbuf": flags("-i -o -e"),
    "sudo": flags("-u -g -C -D -h -p -r -t -U"),
}
_DELEGATE_WRAPPERS = _COMMON | {
    "exec": (),
    "setsid": (),
    "ionice": flags("-c -n -p -P -u"),
    "stdbuf": flags("-i -o -e --input --output --error"),
    "env": flags("-u -C -f -a --unset --chdir --file --argv0"),
    "xargs": flags("""-a -d -E -e -I -i -L -l -n -P -s --arg-file --delimiter --eof --replace --max-lines --max-args --max-procs
--max-chars"""),
}
ENV_KNOWN_SHORT = flags("i 0 v u C f a S")
ENV_KNOWN_LONG = flags("""--ignore-environment --null --debug --unset --chdir --file --argv0 --split-string --default-signal
--ignore-signal --block-signal""")


def _wrapper_end(tokens, i, name, values, mode):
    """Return the next command index after expanding env split strings, or zero to keep the wrapper."""
    i += 1
    while i < len(tokens) and tokens[i].startswith("-"):
        flag = tokens[i]
        if flag == "--":
            i += 1
            break
        if mode == "guardrail":
            i += 2 if flag in values else 1
            continue
        head, eq, tail = flag.partition("=")
        if not flag.startswith("--"):
            for pos, ch in enumerate(flag[1:], 1):
                if name == "env" and ch not in ENV_KNOWN_SHORT:
                    return 0
                if "-" + ch in values or (name == "env" and ch == "S"):
                    head, tail = "-" + ch, flag[pos + 1 :]
                    eq = bool(tail)
                    break
            else:
                head = flag
        elif name == "env" and head not in ENV_KNOWN_LONG:
            return 0
        if name == "env":
            if flag == "-" or (
                mode == "read" and head in ("-f", "--file", "-C", "--chdir")
            ):
                return 0
            if head in ("-S", "--split-string"):
                end = i + (1 if eq else 2)
                if end > len(tokens):
                    return 0
                try:
                    tokens[i:end] = shlex.split(tail if eq else tokens[i + 1])
                except ValueError:
                    return 0
                continue
        i += 2 if head in values and not eq and i + 1 < len(tokens) else 1
    return i + (name == "timeout")


def is_assignment(tok: str, mode: Mode) -> bool:
    """Recognize leading shell variable assignments under the selected policy."""
    if mode == "guardrail":
        return bool(ENV_ASSIGN_RE.fullmatch(tok))
    return (
        "=" in tok
        and not tok.startswith("-")
        and tok.split("=", 1)[0].replace("_", "").isalnum()
    )


def unwrap(tokens: list[str], mode: Mode) -> tuple[list[str], set[str]]:
    """Strip wrappers and leading assignments, leaving read assignments for denial."""
    options = _GUARD_WRAPPERS if mode == "guardrail" else _DELEGATE_WRAPPERS
    words = tokens if mode == "guardrail" else tokens.copy()
    wrappers = set()
    i = 0
    while i < len(words):
        if is_assignment(words[i], mode):
            if mode == "read":
                break
            i += 1
            continue
        name = os.path.basename(words[i])
        if name not in options or not (
            end := _wrapper_end(words, i, name, options[name], mode)
        ):
            break
        wrappers.add(name)
        i = end
    return words[i:], wrappers


def nested_script(prog: str, args: list[str], mode: Mode) -> str | None:
    """Extract eval text or the command following a shell -c option."""
    if mode == "edit" and prog == "eval":
        return " ".join(args)
    if prog not in SHELLS:
        return None
    rest = iter(args)
    for flag in rest:
        if mode == "guardrail":
            if SHELL_C_RE.fullmatch(flag):
                return next(rest, None)
        elif flag == "--":
            break
        elif flag in ("-o", "+o"):
            next(rest, None)
        elif flag.startswith("-") and not flag.startswith("--") and "c" in flag:
            return next(rest, None)
    return None
