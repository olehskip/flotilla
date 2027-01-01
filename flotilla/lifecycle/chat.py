"""The conversation of a session, read from its transcript."""

import json
import re
from collections import Counter
from difflib import Match, SequenceMatcher
from html import unescape
from itertools import accumulate
from pathlib import Path

from flotilla.coordination.messages import epoch, record_messages
from flotilla.infra.files import FileTool, file_tool
from flotilla.infra.jsonl import file_records
from flotilla.lifecycle.git_work import observe_candidate
from flotilla.usage.activity_stats import parse_mcp_tool
from flotilla.usage.prices import cost
from flotilla.usage.usage import SYNTHETIC, TOKEN_FIELDS, message_tokens, total_cost

MESSAGE_TOOLS = {"SendMessage", "send_message", "Run send_message"}
INPUT_CHARS = 200
COMMAND_CHARS = 4000
DIFF_MAX_LINES = 120
DIFF_LINE_CHARS = 300
RESULT_CHARS = 2000
_EXIT_ZERO_PREFIXES = (
    "Command exited with code 0.\n\nCommand output:\n",
    "Command exited with code 0.\nCommand output:\n",
)
_OUTPUT_ONLY_KEYS = frozenset({"output", "exit_code", "exitCode"})
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
STARTING_AT_LINE = re.compile(r"\bstarting at line (\d+)\b")
ACTIVITY_CHARS = 120
CROSS_SESSION = "<cross-session-message "
TASK_NOTIFICATION = "<task-notification>"
IDLE_NOTICE = "[Cross-session idle notice]"
SCHEDULED_CHARS = 80
SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)
COMPACTED = "Conversation compacted"
RUNNER_BLOCK = re.compile(
    r"<flotilla-(peer|alert|forward)((?:\s[^>]*)?)>(.*)</flotilla-\1>", re.DOTALL
)
ATTRIBUTE = re.compile(r'([\w-]+)="([^"]*)"')
COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
INPUT_FIELDS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_EDIT_KEYS = ("edits", "Edits", "ReplacementChunks")
_TEXT_KINDS = {"text": "assistant", "thinking": "thinking"}


def _text_item(kind: str, ts: str | None, text: str) -> dict:
    """Build a timeline item with a text body."""
    return {"kind": kind, "ts": ts, "text": text}


def _message_item(ts, sender, text, **fields):
    """Project an incoming message from the runner or transcript."""
    return {"kind": "message", "ts": ts, "from": sender, "text": text, **fields}


def flotilla_item(text: str, ts: str | None) -> dict | None:
    """Parse peer, alert and subagent forwarding notices from the runner."""
    if not (block := RUNNER_BLOCK.fullmatch(text.strip())):
        return None
    kind, raw, words = block.groups()
    attrs = dict(ATTRIBUTE.findall(raw))
    words = words.strip()
    if kind == "forward":
        return _text_item(
            "notice", ts, f"forwarded to subagent {attrs.get('to')}: {words}"
        )
    if kind == "peer":
        item = _message_item(
            ts, attrs.get("from"), words, msg_kind=attrs.get("kind"), id=attrs.get("id")
        )
        optional = ("re",)
    else:
        item = {"kind": "alert", "ts": ts, "alert": attrs.get("kind"), "text": words}
        optional = ("id", "occurrence", "state", "level", "status")
    item.update((key, unescape(attrs[key])) for key in optional if key in attrs)
    return item


def command_text(text: str) -> str | None:
    """Return a slash command as it was typed, "/name args", from Claude's record of it, or None for any other text."""
    name = COMMAND_NAME.search(text)
    if name is None or not text.lstrip().startswith("<command-"):
        return None
    args = COMMAND_ARGS.search(text)
    return f"{name.group(1)} {args.group(1) if args else ''}".strip()


def one_line(value: object, chars: int) -> str:
    """Return a value as one line of at most chars characters: strings as they are, anything else as JSON."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return " ".join(text.split())[:chars]


def clean_command_output(text: str, *, exit_code: object = None) -> str:
    """Normalize CRLF line endings, strip boilerplate exit-0 headers, and keep non-zero exit codes."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    for prefix in _EXIT_ZERO_PREFIXES:
        if cleaned.startswith(prefix):
            rest = cleaned[len(prefix) :]
            if rest.strip():
                cleaned = rest
            break
    if (
        isinstance(exit_code, int)
        and not isinstance(exit_code, bool)
        and exit_code != 0
        and f"code {exit_code}" not in cleaned
    ):
        header = f"Command exited with code {exit_code}."
        cleaned = f"{header}\n\n{cleaned}" if cleaned.strip() else header
    return cleaned


def unwrap_tool_output_dict(data: object) -> str | None:
    """Extract cleaned output from a {"output": "...", "exit_code"?: N} mapping, or None."""
    if (
        isinstance(data, dict)
        and isinstance(data.get("output"), str)
        and set(data) <= _OUTPUT_ONLY_KEYS
    ):
        exit_code = data.get("exit_code")
        if exit_code is None:
            exit_code = data.get("exitCode")
        return clean_command_output(data["output"], exit_code=exit_code)
    return None


def _clean_tool_result(outcome: str) -> str:
    """Unwrap JSON-only {"output": "..."} tool results, normalize newlines, and drop noisy exit-0 headers."""
    stripped = outcome.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            parsed = None
        unwrapped = unwrap_tool_output_dict(parsed)
        if unwrapped is not None:
            return unwrapped
    return clean_command_output(outcome)


def message_recipient(value: object) -> str | None:
    """Read the addressed child from native arguments or an older serialized tool input."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return value.strip()
    if isinstance(value, dict):
        keys = {
            "to",
            "recipient",
            "recipientid",
            "agentid",
            "targetagentid",
            "conversationid",
        }
        for key, target in value.items():
            if key.replace("_", "").lower() in keys and isinstance(target, str):
                return target
    return None


def _positive_line(value: object) -> int | None:
    """Return a positive integer line number, excluding booleans."""
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1
        else None
    )


def _edit_pair(edit: dict) -> tuple[str, str] | None:
    """Return the old and new text in a recognized edit shape."""
    pairs = (
        ("old_string", "new_string"),
        ("Target", "Replacement"),
        ("TargetContent", "ReplacementContent"),
    )
    for old_key, new_key in pairs:
        old, new = edit.get(old_key), edit.get(new_key)
        if isinstance(old, str) and isinstance(new, str):
            return old, new
    return None


def _diff_lines(text: str) -> list[str]:
    """Split only at LF and retain terminators for matching."""
    lines = text.split("\n")
    return [line + "\n" for line in lines[:-1]] + (lines[-1:] if lines[-1] else [])


def _lcs_lengths(left: list[str], right: list[str]) -> list[int]:
    """Return exact common-subsequence lengths for each prefix of the right side."""
    wanted = set(left)
    masks: dict[str, int] = {}
    for i, line in enumerate(right):
        if line in wanted:
            masks[line] = masks.get(line, 0) | (1 << i)
    row = 0
    for line in left:
        if matches := masks.get(line):
            merged = row | matches
            # The set bits mark columns where this row's LCS length increases.
            row = merged & ~(merged - ((row << 1) | 1))
    bits = row.to_bytes((len(right) + 7) // 8, "little")
    return list(
        accumulate((bits[i // 8] >> (i % 8) & 1 for i in range(len(right))), initial=0)
    )


def _lcs_pairs(left: list[str], right: list[str], a: int = 0, b: int = 0):
    """Recover matching line indices by bisecting the exact LCS alignment."""
    if not left or not right:
        return
    if len(left) == 1:
        if left[0] in right:
            yield a, b + right.index(left[0])
        return
    middle = len(left) // 2
    forward = _lcs_lengths(left[:middle], right)
    backward = _lcs_lengths(left[middle:][::-1], right[::-1])
    split = max(
        range(len(right) + 1), key=lambda i: forward[i] + backward[len(right) - i]
    )
    if not forward[split] and not backward[len(right) - split]:
        return
    yield from _lcs_pairs(left[:middle], right[:split], a, b)
    yield from _lcs_pairs(left[middle:], right[split:], a + middle, b + split)


class _RepeatedLineMatcher(SequenceMatcher):
    """Use exact matching blocks without enumerating every pair of equal lines."""

    def get_matching_blocks(self) -> list[Match]:
        """Coalesce adjacent matched lines for difflib's usual hunk grouping."""
        blocks: list[Match] = []
        for a, b in _lcs_pairs(self.a, self.b):
            prior = blocks[-1] if blocks else None
            if prior and a == prior.a + prior.size and b == prior.b + prior.size:
                blocks[-1] = Match(prior.a, prior.b, prior.size + 1)
            else:
                blocks.append(Match(a, b, 1))
        blocks.append(Match(len(self.a), len(self.b), 0))
        return blocks


def _shared(left, right, limit):
    """Count matching lines up to the non-overlapping limit."""
    return next(
        (i for i, (a, b) in enumerate(zip(left, right)) if i == limit or a != b), limit
    )


def _edit_hunks(edit: tuple[str, str], start_line: int | None = None):
    """Yield change hunks as (kind, text, old_line, new_line) with two lines of context."""
    before, after = map(_diff_lines, edit)
    offset = 0
    # Keep only useful context from unchanged ends before matching a large edit.
    if len(before) * len(after) > 1_000_000:
        if before == after:
            return
        shared_length = min(len(before), len(after))
        prefix = _shared(before, after, shared_length)
        suffix = _shared(reversed(before), reversed(after), shared_length - prefix)
        offset, tail = max(0, prefix - 2), max(0, suffix - 2)
        before, after = (
            before[offset : len(before) - tail],
            after[offset : len(after) - tail],
        )
    base = _positive_line(start_line)

    def number(index):
        """Map a local line index to its file position when known."""
        return base + offset + index if base is not None else None

    def lines(group):
        """Emit context and changed lines in display order."""
        for tag, a, b, c, d in group:
            if tag == "equal":
                for i in range(b - a):
                    yield "context", before[a + i], number(a + i), number(c + i)
            if tag in ("replace", "delete"):
                for i in range(a, b):
                    yield "remove", before[i], number(i), None
            if tag in ("replace", "insert"):
                for j in range(c, d):
                    yield "add", after[j], None, number(j)

    match_type = SequenceMatcher
    if len(before) * len(after) > 1_000_000:
        positions = Counter(after)
        if sum(positions[line] for line in before) > 1_000_000:
            match_type = _RepeatedLineMatcher
    matcher = match_type(None, before, after, autojunk=False)
    for group in matcher.get_grouped_opcodes(2):
        yield lines(group)


def _patch_lines(lines, old, new):
    """Number context, deletion and insertion lines in either patch format."""
    kinds = {" ": "context", "-": "remove", "+": "add"}
    for line in lines:
        if not isinstance(line, str) or not line or line[0] not in kinds:
            continue
        kind = kinds[line[0]]
        yield (
            kind,
            line[1:],
            old if kind != "add" else None,
            new if kind != "remove" else None,
        )
        if kind != "add" and old is not None:
            old += 1
        if kind != "remove" and new is not None:
            new += 1


def _unified_hunks(diff: str):
    """Yield numbered hunks from unified diff text."""
    lines, old, new, in_hunk = [], None, None, False
    for line in _diff_lines(diff):
        if line.startswith("@@"):
            if hunk := list(_patch_lines(lines, old, new)):
                yield hunk
            lines, in_hunk = [], True
            match = HUNK_HEADER.match(line)
            old, new = (
                [_positive_line(int(n)) for n in match.groups()]
                if match
                else (None, None)
            )
        elif in_hunk or not line.startswith(("--- ", "+++ ")):
            lines.append(line)
    if hunk := list(_patch_lines(lines, old, new)):
        yield hunk


def _file_change_hunks(change: dict):
    """Treat new and deleted files as content and updates as unified patches."""
    kind = change.get("kind")
    kind = kind.get("type") if isinstance(kind, dict) else None
    if kind in ("add", "delete"):
        lines = enumerate(_diff_lines(change["diff"]), 1)
        yield (
            ("add", line, None, i) if kind == "add" else ("remove", line, i, None)
            for i, line in lines
        )
    else:
        yield from _unified_hunks(change["diff"])


def _build_diff(path: str | None, hunks) -> dict:
    """Apply line and character bounds to hunks of (kind, text, old_line, new_line)."""
    kept, remaining, truncated = [], DIFF_MAX_LINES, False
    added = removed = 0
    for hunk in hunks:
        lines = []
        for kind, text, old_line, new_line in hunk:
            added += kind == "add"
            removed += kind == "remove"
            if not remaining:
                truncated = True
                continue
            text = text.removesuffix("\n")
            truncated |= len(text) > DIFF_LINE_CHARS
            lines.append(
                {
                    "kind": kind,
                    "text": text[:DIFF_LINE_CHARS],
                    "old_line": old_line,
                    "new_line": new_line,
                }
            )
            remaining -= 1
        if lines:
            kept.append({"lines": lines})
    return {
        "path": path,
        "hunks": kept,
        "added": added,
        "removed": removed,
        "truncated": truncated,
    }


def structured_patch_diff(path: str | None, patch: object) -> dict | None:
    """Build a bounded diff from Claude's structuredPatch, if any lines are recognized."""
    if not isinstance(patch, list) or not patch:
        return None
    hunks = (
        _patch_lines(
            h["lines"],
            _positive_line(h.get("oldStart")),
            _positive_line(h.get("newStart")),
        )
        for h in patch
        if isinstance(h, dict) and isinstance(h.get("lines"), list)
    )
    diff = _build_diff(path, hunks)
    return diff if diff["hunks"] else None


def tool_diff(
    name: object, tool_input: object, start_line: int | None = None
) -> dict | None:
    """Normalize native edit and write tools to a bounded diff."""
    if not isinstance(tool_input, dict) or not isinstance(name, str):
        return None
    name = name.removeprefix("Run ")
    if not name.startswith("File ") and name not in {
        "Edit",
        "MultiEdit",
        "Write",
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }:
        return None

    def first(keys, cls, default=None):
        """Read the first argument with the expected type across driver spellings."""
        return next(
            (tool_input[k] for k in keys if isinstance(tool_input.get(k), cls)), default
        )

    path = first(
        ("file_path", "Path", "TargetFile", "AbsolutePath", "path"),
        str,
        name[5:] if name.startswith("File ") else None,
    )
    changes = tool_input.get("changes")
    edits = first(_EDIT_KEYS, list)
    content = first(("content", "Content", "CodeContent"), str)
    if isinstance(changes, list):
        valid = [
            c for c in changes if isinstance(c, dict) and isinstance(c.get("diff"), str)
        ]
        if not valid:
            return None
        paths = {c["path"] for c in valid if isinstance(c.get("path"), str)}
        path = next(iter(paths)) if len(paths) == 1 else path
        hunks = (h for change in valid for h in _file_change_hunks(change))
    elif edits is not None:
        hunks = (
            h
            for edit in edits
            if isinstance(edit, dict) and (pair := _edit_pair(edit)) is not None
            for h in _edit_hunks(pair, _positive_line(edit.get("StartLine")))
        )
    elif content is not None:
        append = tool_input.get("Append") is True or tool_input.get("append") is True
        hunks = [
            (
                ("add", line, None, None if append else i)
                for i, line in enumerate(_diff_lines(content), 1)
            )
        ]
    elif (pair := _edit_pair(tool_input)) is not None:
        hunks = _edit_hunks(
            pair,
            _positive_line(tool_input.get("StartLine")) or _positive_line(start_line),
        )
    else:
        return None
    return _build_diff(path, hunks)


def _diff_has_line_numbers(diff: dict) -> bool:
    """Return whether any line in a diff dict already carries an old_line or new_line."""
    return any(
        line.get("old_line") is not None or line.get("new_line") is not None
        for hunk in diff.get("hunks", [])
        for line in hunk.get("lines", [])
    )


def json_list(value: object) -> list | None:
    """Return value if it is a list, the list a JSON string holds, or None."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, list) else None


def ask_questions(value: object) -> list[dict] | None:
    """Normalize JSON-encoded questions and options, skipping non-object entries."""
    questions = json_list(value)
    if questions is None:
        return None
    return [
        {**q, "options": json_list(q.get("options")) or []}
        for q in questions
        if isinstance(q, dict)
    ]


def result_text(content: object) -> str:
    """Join tool result text blocks, defaulting to empty text."""
    return user_text(content) or ""


def user_text(content: object) -> str | None:
    """Return the text a user typed in a user record's content, or None for tool results only."""
    if isinstance(content, str):
        return content
    texts = [
        b.get("text") or ""
        for b in content or []
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    return "\n".join(texts) if texts else None


def base64_images(blocks: object) -> list[tuple[int, dict]]:
    """Return (position, source) of each image block with a base64 source in a list of content blocks."""
    return [
        (i, source)
        for i, block in enumerate(blocks if isinstance(blocks, list) else [])
        if isinstance(block, dict)
        and isinstance(source := block.get("source"), dict)
        and block.get("type") == "image"
        and source.get("type") == "base64"
        and isinstance(source.get("data"), str)
    ]


def decoded_bytes(data: str) -> int:
    """Return how many bytes a base64 text decodes to."""
    return len(data) * 3 // 4 - data[-2:].count("=")


def prompt_item(text: str, ts: str | None, compacted: bool = False) -> dict | None:
    """Distinguish typed prompts from notices and cross-session messages."""
    start = text.lstrip()
    if start.startswith(CROSS_SESSION):
        return None
    if compacted:
        return _text_item("notice", ts, COMPACTED)
    if start.startswith(TASK_NOTIFICATION):
        summary = SUMMARY.search(text)
        label = " ".join(summary.group(1).split()) if summary else "task notification"
        return _text_item("notice", ts, label)
    return _text_item("user", ts, text)


def call_key(record: dict) -> str | None:
    """Key non-synthetic assistant usage records as UsageCounter does."""
    ts, message = record.get("timestamp"), record.get("message")
    if not ts or record.get("type") != "assistant" or not isinstance(message, dict):
        return None
    if message.get("model") == SYNTHETIC or not isinstance(message.get("usage"), dict):
        return None
    return message.get("id") or record.get("uuid") or ts


def segment_item(calls: dict[str, dict], last: dict, before: int = 0) -> dict:
    """Cost the last usage per call and prefer reported context for usageOnly segments."""
    usage_only = any(call["usage_only"] for call in calls.values())
    reported = last["reported"] if usage_only else None
    used = reported.get("context") if isinstance(reported, dict) else None
    used = used.get("used") if isinstance(used, dict) else None
    if not isinstance(used, int):
        used = sum(last["usage"].get(field) or 0 for field in INPUT_FIELDS)
    # Tokens summed per model before costing, as UsageCounter costs them, so the turns add up to its total.
    by_model: dict[str, list[int]] = {}
    charges = []
    total_tokens = 0
    for call in calls.values():
        call_tokens = message_tokens(call["usage"])
        total_tokens += sum(call_tokens)
        if "rates" in call["usage"]:
            tokens = dict(zip(TOKEN_FIELDS, call_tokens))
            charges.append(cost(call["model"], tokens, call["usage"]["rates"]))
            continue
        counts = by_model.setdefault(call["model"], [0] * len(TOKEN_FIELDS))
        for i, count in enumerate(call_tokens):
            counts[i] += count
    charges.extend(
        cost(model, dict(zip(TOKEN_FIELDS, counts)))
        for model, counts in by_model.items()
    )
    price = total_cost(charges)
    return {
        "kind": "turn",
        "ts": last["ts"],
        "calls": None if usage_only else len(calls),
        "cost_usd": price,
        "context": used,
        "tokens": total_tokens,
        "context_added": context_end(used, last, usage_only) - before,
    }


def context_end(used: int, last: dict, usage_only: bool) -> int:
    """Include output in end context unless the driver already reported it."""
    return used if usage_only else used + (last["usage"].get("output_tokens") or 0)


def activity(
    open_tools: dict[str, dict],
    text: tuple[str, str] | None,
    last_ts: str | None,
    busy: bool,
) -> dict:
    """Prefer the newest open tool, then busy text, otherwise idle."""
    if open_tools:
        key, tool = next(reversed(open_tools.items()))
        entry = {
            "kind": "tool",
            "phase": "tool",
            "tool_use_id": key,
            "tool": tool["tool"],
            "input": one_line(tool["input"], ACTIVITY_CHARS),
            "since": tool["ts"],
        }
        item = tool.get("item")
        if isinstance(item, dict):
            for field in ("command", "summary"):
                if field in item:
                    entry[field] = item[field]
        return entry
    writing = busy and text is not None
    return {
        "kind": "text" if writing else "idle",
        "phase": "model" if writing else "idle",
        "tool_use_id": None,
        "tool": None,
        "input": one_line(text[1], ACTIVITY_CHARS) if writing else None,
        "since": text[0] if writing else last_ts,
    }


def _mcp_duration_ms(start_ts: object, end_ts: object) -> int | None:
    """Measure elapsed milliseconds between valid timestamps."""
    if not all(isinstance(t, str) and t for t in (start_ts, end_ts)):
        return None
    try:
        return max(0, round((epoch(end_ts) - epoch(start_ts)) * 1000))
    except (ValueError, TypeError, OverflowError):
        return None


def _result_diff(opened, outcome, metadata, single):
    """Prefer a matching structured patch, otherwise locate an unnumbered single edit."""
    diff, args = opened["item"]["diff"], opened["input"]
    patch, path = metadata.get("structuredPatch"), metadata.get("filePath")
    if not isinstance(path, str):
        path = None
    if (
        isinstance(patch, list)
        and patch
        and (single or (path is not None and path == diff.get("path")))
    ):
        return structured_patch_diff(path or diff.get("path"), patch)
    if (
        _diff_has_line_numbers(diff)
        or not isinstance(args, dict)
        or any(isinstance(args.get(key), list) for key in (*_EDIT_KEYS, "changes"))
    ):
        return None
    match = STARTING_AT_LINE.search(outcome)
    if match and (start := int(match.group(1))) >= 1:
        return tool_diff(opened["tool"], args, start_line=start)
    return None


def _take_pending(queue, *texts):
    """Consume one queued runner string or (prompt, item) pair in candidate priority order."""
    for text in texts:
        for index, entry in enumerate(queue):
            if (entry[0] if isinstance(entry, tuple) else entry) == text:
                return queue.pop(index)
    return None


class ChatReader:
    """The chat items and the live activity of one Claude transcript, fed one record at a time."""

    def __init__(self):
        """Start with nothing read."""
        self.items: list[dict] = []
        self.open_tools: dict[str, dict] = {}
        self.mcp_counts: Counter[str] = Counter()
        self.mcp_calls: list[dict] = []
        self._open_mcp_calls: dict[str, dict] = {}
        self.git_candidates: list[tuple] = []
        self.file_tools: list[FileTool] = []
        self.text: tuple[str, str] | None = None
        self.last_ts: str | None = None
        self.compactions: list[dict] = []
        self.first_context: int | None = None
        self.last_context: int | None = None
        self.awaiting_summary: dict | None = None
        self.queued_flotilla: list[str] = []
        self.queued_prompts: list[tuple[str, dict]] = []
        self.image_refs: dict[int, list[dict]] = {}
        self.offset: int | None = None
        self.calls: dict[str, dict] = {}
        self.last_call: dict | None = None
        self.closed_calls: set[str] = set()
        self.context_before = 0
        self.version = 0

    def __copy__(self) -> "ChatReader":
        """Return a shallow copy with isolated MCP tracking collections."""
        dup = self.__class__.__new__(self.__class__)
        dup.__dict__.update(self.__dict__)
        dup.mcp_counts = self.mcp_counts.copy()
        entries = {id(entry): entry.copy() for entry in self._open_mcp_calls.values()}
        dup.mcp_calls = [entries.get(id(entry), entry) for entry in self.mcp_calls]
        dup._open_mcp_calls = {
            key: entries[id(entry)] for key, entry in self._open_mcp_calls.items()
        }
        return dup

    def add_call(self, record: dict) -> None:
        """Take an assistant record's model and usage as its call's, in the open segment."""
        key = call_key(record)
        if key is None:
            return
        message = record["message"]
        usage, usage_only = message["usage"], bool(record.get("usageOnly"))
        context = usage.get("context")
        used = context.get("used") if isinstance(context, dict) else None
        if context is None and not usage_only and "input_tokens" in usage:
            used = sum(usage.get(field) or 0 for field in INPUT_FIELDS)
        if type(used) is int and used >= 0:
            self.last_context = used
            if self.compactions:
                boundary = self.compactions[-1]
                if boundary["post_tokens"] is None:
                    boundary["post_tokens"] = used
            elif self.first_context is None:
                self.first_context = used
        if key in self.closed_calls:
            return
        self.calls[key] = {
            "model": message.get("model") or "?",
            "usage": usage,
            "usage_only": usage_only,
        }
        reported = self.last_call["reported"] if self.last_call else None
        self.last_call = {
            "ts": record["timestamp"],
            "usage": usage,
            "reported": usage if usage_only else reported,
        }

    def close_segment(self) -> None:
        """Emit the open turn on intake and exclude its calls from later segments."""
        if (item := self.turn_item()) is None:
            return
        self.version += 1
        self.items.append(item)
        self.context_before += item["context_added"]
        self.closed_calls.update(self.calls)
        self.calls, self.last_call = {}, None

    def add(self, record: dict, offset: int | None = None) -> None:
        """Consume one transcript record, retaining the byte offset for image links."""
        self.version += 1
        self.offset = offset
        kind, ts = record.get("type"), record.get("timestamp")
        self.last_ts = ts or self.last_ts
        self.add_call(record)
        for msg in record_messages(record):
            if msg["direction"] == "in":
                self.items.append(_message_item(ts, msg["from_name"], msg["text"]))
        attachment = record.get("attachment")
        if kind == "queue-operation" and record.get("operation") == "enqueue":
            self.add_queued(record.get("content"), ts)
        elif (
            kind == "attachment"
            and isinstance(attachment, dict)
            and attachment.get("type") == "queued_command"
        ):
            self.add_prompt(attachment.get("prompt"), ts, ["attachment", "prompt"])
            return
        elif kind == "system" and record.get("subtype") == "compact_boundary":
            self.add_compaction(record.get("compactMetadata"), ts)
            return
        message = record.get("message")
        if not isinstance(message, dict) or kind not in ("user", "assistant"):
            return
        content = message.get("content")
        if record.get("isMeta"):
            if kind == "user":
                self.add_scheduled(content)
            return
        compacted = bool(record.get("isCompactSummary"))
        if kind == "user" and compacted and self.awaiting_summary is not None:
            self.awaiting_summary["summary"] = user_text(content)
            self.awaiting_summary = None
            return
        self.awaiting_summary = None
        if kind == "user":
            self.add_user(content, ts, compacted, record.get("toolUseResult"))
        else:
            self.add_assistant(content, ts, record.get("cwd"))

    def add_compaction(self, metadata: object, ts: str | None) -> None:
        """Link the new boundary to its pending summary and compaction history."""
        data = metadata if isinstance(metadata, dict) else {}
        trigger = data.get("trigger")
        item = {
            "kind": "compaction",
            "ts": ts,
            "trigger": trigger,
            "auto": trigger == "auto",
            "pre_tokens": data.get("preTokens"),
            "post_tokens": data.get("postTokens"),
            "duration_ms": data.get("durationMs"),
            "summary": None,
        }
        if item["pre_tokens"] is None:
            item["pre_tokens"] = self.last_context
        self.last_context = None
        self.items.append(item)
        self.compactions.append(item)
        self.awaiting_summary = item

    def add_flotilla(self, text: object, ts: str | None, queued: bool = False) -> bool:
        """Show a runner block once, closing the segment only when taken in."""
        if not isinstance(text, str) or (item := flotilla_item(text, ts)) is None:
            return False
        if queued:
            self.queued_flotilla.append(text.strip())
        else:
            seen = _take_pending(self.queued_flotilla, text.strip())
            self.close_segment()
            if seen is not None:
                return True
        self.items.append(item)
        return True

    def add_queued(self, text: object, ts: str | None) -> None:
        """Display queued prompts ahead of intake, ignoring unrecognized markup."""
        if (
            not isinstance(text, str)
            or self.add_flotilla(text, ts, queued=True)
            or text.startswith("<")
        ):
            return
        idle = text.startswith(IDLE_NOTICE)
        item = (
            _text_item("notice", ts, IDLE_NOTICE.strip("[]"))
            if idle
            else _text_item("user", ts, text)
        )
        self.queued_prompts.append((text.strip(), item))
        self.items.append(item)

    def take_queued(self, *texts: str | None) -> dict | None:
        """Consume the earliest matching prompt, preferring exact text over a reconstructed command."""
        entry = _take_pending(self.queued_prompts, *texts)
        return entry[1] if entry is not None else None

    def queued_items(self) -> list[dict]:
        """Return queued user items whose eventual intake may update them."""
        return [item for _, item in self.queued_prompts if item["kind"] == "user"]

    def add_scheduled(self, content: object) -> None:
        """Relabel a queued prompt in place when its meta record identifies a cron fire."""
        text = user_text(content)
        if text is None or (item := self.take_queued(text.strip())) is None:
            return
        self.close_segment()
        if item["kind"] == "user":
            first_line = text.strip().splitlines()[0][:SCHEDULED_CHARS]
            item.update(kind="notice", text=f"Scheduled task: {first_line}")

    def take_images(
        self, index: int, images: list[tuple[int, dict]], path: list
    ) -> list[dict]:
        """Store offset and path separately from each public image view."""
        refs = self.image_refs.setdefault(index, [])
        views = []
        for position, source in images:
            media = source.get("media_type")
            views.append(
                {
                    "k": len(refs),
                    "media_type": media,
                    "bytes": decoded_bytes(source["data"]),
                }
            )
            refs.append(
                {"offset": self.offset, "path": [*path, position], "media_type": media}
            )
        return views

    def add_prompt(
        self, content: object, ts: str | None, path: list, compacted: bool = False
    ) -> None:
        """Attach images to the queued item when present, otherwise append a fresh prompt."""
        text, images = user_text(content), base64_images(content)
        if text is None and not images:
            return
        queued = (
            None
            if compacted
            else self.take_queued(
                (text or "").strip(), command_text(text) if text else None
            )
        )
        if queued is not None:
            self.close_segment()
            if images and queued["kind"] == "user":
                queued["ts"] = ts
                queued["images"] = self.take_images(
                    self.items.index(queued), images, path
                )
            if not images or queued["kind"] == "user":
                self.text = None
                return
        if not images and self.add_flotilla(text, ts):
            return
        item = prompt_item(text or "", ts, compacted)
        if item is None:
            return
        self.close_segment()
        if item["kind"] == "user" and images:
            item["images"] = self.take_images(len(self.items), images, path)
        self.items.append(item)
        self.text = None

    def add_user(
        self,
        content: object,
        ts: str | None,
        compacted: bool = False,
        tool_use_result: object = None,
    ) -> None:
        """Append a prompt and join result blocks to the original tool items."""
        self.add_prompt(content, ts, ["message", "content"], compacted)
        if not isinstance(content, list):
            return
        results = [
            (i, b)
            for i, b in enumerate(content)
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        metadata = tool_use_result if isinstance(tool_use_result, dict) else {}
        for position, block in results:
            key = block.get("tool_use_id")
            opened = self.open_tools.pop(key, None)
            call = self._open_mcp_calls.pop(key, None) if isinstance(key, str) else None
            if call is not None:
                call["status"] = "error" if block.get("is_error") else "ok"
                call["duration_ms"] = _mcp_duration_ms(call.get("ts"), ts)
            if opened is None:
                continue
            item, name, args = opened["item"], opened["tool"], opened["input"]
            blocks = block.get("content")
            outcome = result_text(blocks)
            cleaned = _clean_tool_result(outcome)
            item.update(
                result=cleaned[:RESULT_CHARS],
                error=bool(block.get("is_error")),
                result_ts=ts,
            )
            if not item["error"] and isinstance(item.get("diff"), dict):
                updated = _result_diff(opened, outcome, metadata, len(results) == 1)
                if updated is not None:
                    item["diff"] = updated
            if isinstance(name, str):
                if isinstance(item["id"], str) and observe_candidate(
                    name, args, outcome
                ):
                    self.git_candidates.append((item, args, opened["cwd"], outcome))
                if not item["error"]:
                    tool = file_tool(
                        name, args, outcome, opened["cwd"], opened["ts"], ts
                    )
                    if tool is not None:
                        self.file_tools.append(tool)
            if images := base64_images(blocks):
                path = ["message", "content", position, "content"]
                item["images"] = self.take_images(opened["index"], images, path)

    def add_assistant(
        self, content: object, ts: str | None, cwd: object = None
    ) -> None:
        """Render assistant blocks in order and track the latest text for live activity."""
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_use":
                self._open_tool(block, ts, cwd)
            elif isinstance(kind, str) and kind in _TEXT_KINDS and block.get(kind):
                self.items.append(_text_item(_TEXT_KINDS[kind], ts, block[kind]))
                if kind == "text":
                    self.text = (ts, block[kind])

    def _open_tool(self, block, ts, cwd):
        """Keep the original input and item linked for later result and image updates."""
        name, args, key = block.get("name"), block.get("input"), block.get("id")
        item = {
            "kind": "tool",
            "ts": ts,
            "tool": name,
            "input": one_line(args, INPUT_CHARS),
            "result": None,
            "result_ts": None,
            "error": False,
            "id": key,
        }
        if isinstance(args, dict):
            cmd = args.get("CommandLine") or args.get("command") or args.get("cmd")
            if isinstance(cmd, str) and cmd.strip():
                normalized = cmd.replace("\r\n", "\n").replace("\r", "\n")
                item["command"] = (
                    normalized
                    if len(normalized) <= COMMAND_CHARS
                    else normalized[:COMMAND_CHARS] + "\n…"
                )
            summary = args.get("toolSummary") or args.get("description")
            if isinstance(summary, str) and summary.strip():
                item["summary"] = one_line(summary, 120)
        if name in MESSAGE_TOOLS:
            item["recipient"] = message_recipient(args)
        for field, accepts, parse in _TOOL_CARDS:
            if accepts(name, args) and (card := parse(args)) is not None:
                item[field] = card
        if (diff := tool_diff(name, args)) is not None:
            item["diff"] = diff
        if (mcp := parse_mcp_tool(name, args)) is not None:
            server, tool = mcp
            item["mcp"] = {"server": server, "tool": tool}
            self.mcp_counts[server] += 1
            call = dict(**item["mcp"], ts=ts, duration_ms=None, status="running")
            self.mcp_calls.append(call)
            if isinstance(key, str) and key:
                self._open_mcp_calls[key] = call
        self.open_tools[key] = {
            "item": item,
            "index": len(self.items),
            "tool": name,
            "input": args,
            "cwd": cwd if isinstance(cwd, str) else None,
            "ts": ts,
        }
        self.items.append(item)

    def turn_item(self) -> dict | None:
        """Return the open segment's turn item, if any."""
        return (
            segment_item(self.calls, self.last_call, self.context_before)
            if self.calls
            else None
        )

    def activity(self, busy: bool) -> dict:
        """Return what the session does now, as activity does."""
        return activity(self.open_tools, self.text, self.last_ts, busy)


def transcript_chat(path: Path) -> list[dict]:
    """Read transcript items oldest first, including closed turns."""
    reader = ChatReader()
    for record in file_records(path):
        reader.add(record)
    return reader.items


ASK_USER_TOOLS = frozenset({"mcp__flotilla__ask_user", "Run mcp_flotilla_ask_user"})
REQUEST_SECRET_TOOLS = frozenset(
    {"mcp__flotilla__request_secret", "Run mcp_flotilla_request_secret"}
)
CALL_MCP_TOOLS = frozenset({"call_mcp_tool", "Run call_mcp_tool"})


def _wrapped(args, tool):
    """Recognize a generic MCP dispatch to this Flotilla tool."""
    return (
        isinstance(args, dict)
        and args.get("ServerName") == "flotilla"
        and args.get("ToolName") == tool
    )


def is_ask_user_call(tool_name: object, tool_input: object = None) -> bool:
    """Recognize direct and wrapped user questions."""
    return tool_name in ASK_USER_TOOLS or (
        tool_name in CALL_MCP_TOOLS and _wrapped(tool_input, "ask_user")
    )


def ask_user_input(tool_input: object) -> dict | None:
    """Build the full question view for later linking by the board."""
    args = (
        tool_input.get("Arguments") if _wrapped(tool_input, "ask_user") else tool_input
    )
    if not isinstance(args, dict) or not isinstance(args.get("question"), str):
        return None
    options = args.get("options")
    valid = isinstance(options, list) and all(
        isinstance(option, str) for option in options
    )
    return {
        "id": None,
        "question": args["question"],
        "options": list(options) if valid else None,
        "multi": args.get("multi") is True,
        "answer": None,
        "answered_ts": None,
        "dismissed_ts": None,
    }


def is_request_secret_call(tool_name: object, tool_input: object = None) -> bool:
    """Recognize direct and wrapped secret requests."""
    return tool_name in REQUEST_SECRET_TOOLS or (
        tool_name in CALL_MCP_TOOLS and _wrapped(tool_input, "request_secret")
    )


def request_secret_input(tool_input: object) -> dict | None:
    """Build unlinked secret request metadata."""
    args = (
        tool_input.get("Arguments")
        if _wrapped(tool_input, "request_secret")
        else tool_input
    )
    if not isinstance(args, dict) or not all(
        isinstance(args.get(key), str) for key in ("name", "label")
    ):
        return None
    optional = {
        key: args[key] if isinstance(args.get(key), str) else None
        for key in ("description", "env_var", "target_file")
    }
    return dict(
        id=None,
        name=args["name"],
        label=args["label"],
        **optional,
        state="pending",
        file_path=None,
        target_file_written=False,
        provided_ts=None,
        declined_ts=None,
        decline_reason=None,
        revoked_ts=None,
    )


_TOOL_CARDS = (
    (
        "questions",
        lambda name, args: name == "AskUserQuestion" and isinstance(args, dict),
        lambda args: ask_questions(args.get("questions")),
    ),
    ("user_question", is_ask_user_call, ask_user_input),
    ("secret_request", is_request_secret_call, request_secret_input),
)
