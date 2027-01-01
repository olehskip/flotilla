"""Audit recent board activity without publishing transcript contents."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable

from flotilla.coordination.messages import epoch
from flotilla.infra.file_evidence import SHELL_TOOLS, bounded_command, shell_parts
from flotilla.infra.jsonl import as_mapping
from flotilla.log import NAME_FIELDS, resolve_renames
from flotilla.telemetry.retro_findings import findings, identifier, reason
from flotilla.telemetry.retro_report import markdown
from flotilla.usage.activity_stats import parse_mcp_tool
from flotilla.usage.prices import cost
from flotilla.usage.usage import SYNTHETIC, TOKEN_FIELDS, message_tokens, prompt_text

METRICS = [
    "steps",
    "input_tokens",
    "output_tokens",
    "uncached_tokens",
    "cache_bust_tokens",
    "cold_wake_tokens",
    "oom_kills",
    "declined_secrets",
    "oversized_results",
    "source_searches",
    "memory_calls",
    "ended_runs",
    "result_bytes",
    "messages",
    "tool_calls",
    "failed_tools",
    "command_loops",
    "tool_loops",
    "cache_busts",
    "compacts",
    "turn_errors",
    "repeated_errors",
    "cache_read",
    "cache_creation",
    "measured_input",
    "cold_wakes",
    "safe_compacts",
    "native_compacts",
    "inferred_compacts",
    "early_compacts",
    "failed_compacts",
    "missing_handoffs",
    "raw_searches",
    "code_searches",
    "polls",
    "watches",
    "asks",
    "delegates",
    "stalled_runs",
    "failed_runs",
    "overdue",
    "refused",
    "tokens",
    "unpriced_tokens",
    "cost_usd",
]
POLL = re.compile(
    r"(?:ps|pgrep|tail|sleep|kill -0|git status|docker ps|"
    r"systemctl status|kubectl get|squeue|stat|jobs|watch|curl|status)(?:\s|$)"
)
TOOLS = {
    "watch": "watches",
    "ask_user": "asks",
    "askuserquestion": "asks",
    "delegate": "delegates",
}


def _timestamp(value) -> float | None:
    """Parse transcript and event timestamps, ignoring damaged records."""
    if (
        type(value) is int
        and value.bit_length() <= 63
        or type(value) is float
        and math.isfinite(value)
    ):
        return value
    if isinstance(value, str):
        try:
            return epoch(value)
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _row():
    """Initialize additive and grouped measurements."""
    return dict.fromkeys(METRICS, 0) | {
        "max_context_tokens": 0,
        "triggers": {},
        "tools": {},
    }


def _trigger(row, source):
    """Get totals for one turn source."""
    return row["triggers"].setdefault(
        source, {"turns": 0, "tokens": 0, "cold_wake_tokens": 0, "cold_wakes": 0}
    )


def _source(text):
    """Recognize board envelopes without retaining prompt text."""
    text = text.lstrip()
    if text.startswith(("<flotilla-peer", "<flotilla-forward")):
        return "peer"
    if text.startswith("<flotilla-alert"):
        match = re.search(
            r"""\bkind=["'](watch|session|radar|run|delegate)(?:\b|_)""",
            text.partition(">")[0],
        )
        return match[1] if match else "alert"
    return "user"


def _tool_totals(row, name):
    """Get activity and volume metrics for one tool."""
    return row["tools"].setdefault(
        name,
        {"calls": 0, "failures": 0, "bytes": 0, "oversized_results": 0, "max_bytes": 0},
    )


def _source_search(target):
    """Require a source path, extension or version-controlled search."""
    if re.search(
        r"\.(log|parquet|csv|jsonl?|ipynb)\b|\b(logs?|data|notebooks?|journalctl)\b",
        target,
    ):
        return False
    return bool(
        re.search(
            r"\b(src|lib|tests?|frontend|backend|git grep)\b|\.(py|tsx?|jsx?|go|rs|java|cpp|c|rb)\b",
            target,
        )
    )


SETUP_PROGRAMS = {
    "cd",
    "cp",
    "export",
    "set",
    "mkdir",
    "unset",
    "source",
    "echo",
    "printf",
    "pushd",
}


def _command(command, programs, depth=0):
    """Keep stage names for diagnostics and skip setup when choosing the main command."""
    stages = shell_parts(command) if depth < 3 and bounded_command(command) else None
    if not stages:
        return "command", ""
    main = None
    for words, separator in stages:
        program, invocation = _program([word for word, _ in words], programs, depth)
        programs.add(program)
        editing = program == "sed" and re.match(
            r"sed\s+(?:-\w*i|--in-place)", invocation
        )
        if main is None and (
            not separator or (program not in SETUP_PROGRAMS and not editing)
        ):
            main = program, invocation
    return main or ("command", "")


def _program(parts, programs, depth):
    """Unwrap common launchers without exposing command arguments."""
    while parts:
        program = parts[0].rsplit("/", 1)[-1]
        if (
            program in ("bash", "sh", "zsh")
            and len(parts) >= 3
            and parts[1] in ("-c", "-lc")
        ):
            return _command(parts[2], programs, depth + 1)
        if program == "env":
            parts = parts[1:]
            while parts and parts[0].startswith("-"):
                option = parts[0]
                if option in ("-u", "--unset", "-C", "--chdir"):
                    parts = parts[2:]
                elif option in (
                    "-i",
                    "--ignore-environment",
                    "--",
                ) or option.startswith("--unset="):
                    parts = parts[1:]
                else:
                    return "command", ""
            if all(re.match(r"^[A-Za-z_]\w*=", part) for part in parts):
                return "export", ""
        elif program == "uv" and parts[1:2] == ["run"]:
            parts = parts[2:]
            while parts and parts[0] == "--env-file":
                parts = parts[2:]
        elif program in ("sudo", "time"):
            parts = parts[1:]
        elif re.match(r"^[A-Za-z_]\w*=", parts[0]):
            parts = parts[1:]
            if not parts:
                return "export", ""
        elif (
            (
                program == "timeout"
                and len(parts) > 1
                and re.fullmatch(r"\d+[smhd]?", parts[1])
            )
            or re.fullmatch(r"python[\d.]*", program)
            and parts[1:3] == ["-m", "pytest"]
        ):
            parts = parts[2:]
        elif parts[0].startswith("-") or program in (
            "sh",
            "bash",
            "zsh",
            "timeout",
        ):
            break
        else:
            return identifier(program, "command"), " ".join([program, *parts[1:]])
    return "command", ""


def _tool(row, block, probes):
    """Count capabilities, retaining only an identifier for retry attribution."""
    args = as_mapping(block.get("input"))
    name = block["name"]
    if name == "bash" and isinstance(args.get("command"), str):
        name = "Bash"
    elif isinstance(args.get("CommandLine"), str) and name.lower() not in SHELL_TOOLS:
        name = "run_command"
    elif name.startswith("File ") and isinstance(args.get("Path"), str):
        if "Edits" in args or "Replacement" in args:
            name = "edit_file"
        elif "Content" in args:
            name = "write_file"
        else:
            name = "read_file"
    server, tool = parse_mcp_tool(name, args) or ("", name.removeprefix("Run "))
    if server == "codebase-memory-mcp":
        row["memory_calls"] += 1
        row["code_searches"] += tool.startswith("search")
    elif server in ("", "flotilla") and (metric := TOOLS.get(tool.lower())):
        row[metric] += 1
    command = args.get("CommandLine") or args.get("command") or args.get("cmd")
    label = (
        "request_secret"
        if (server, tool) == ("flotilla", "request_secret")
        else identifier(tool, "tool")
    )
    row["tool_calls"] += 1
    _tool_totals(row, label)["calls"] += 1
    if (
        tool.lower() in SHELL_TOOLS | {"command", "commandexecution"}
        and isinstance(command, str)
        and command.strip()
    ):
        programs = set()
        program, invocation = _command(command, programs)
        if re.match(r"(?:rg|grep|git grep)(?:\s|$)", invocation):
            row["raw_searches"] += 1
            if _source_search(invocation):
                row["source_searches"] += 1
        if POLL.match(invocation):
            probes[hash(command.strip())] += 1
        return label, "command_loops", program, hash(command), programs
    if tool.lower() == "grep":
        row["raw_searches"] += 1
        if _source_search(str(args.get("path", "")) + " " + str(args.get("glob", ""))):
            row["source_searches"] += 1
    return label, "tool_loops", label, hash(str(args)), ()


def _command_failure(program, programs, content):
    """Prefer a stage's own diagnostic over unrelated output from the same shell."""
    for line in content.splitlines():
        prefix, separator, _ = line.partition(":")
        if separator and prefix in programs:
            return prefix, reason(line)
    error = reason(content)
    if error == "assertion failure" and "pytest" in programs:
        return "pytest", error
    if program in ("sed", "cat", "tail", "head", "grep", "rg"):
        return program, "unclassified failure"
    if len(programs - SETUP_PROGRAMS) > 1 and program != "pytest":
        return "command", error
    return program, error


def _result(row, call, block, failures):
    """Measure returned text and reduce failures to a safe class."""
    tool, metric, program, signature, programs = call
    stats = _tool_totals(row, tool)
    content = block.get("content")
    if isinstance(content, list):
        content = "".join(
            b["text"]
            for b in content
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    if not isinstance(content, str):
        content = ""
    size = len(content.encode("utf-8", "replace"))
    stats["bytes"] += size
    stats["max_bytes"] = max(size, stats["max_bytes"])
    row["result_bytes"] += size
    if size > 50_000:
        stats["oversized_results"] += 1
        row["oversized_results"] += 1
    if block.get("is_error"):
        row["failed_tools"] += 1
        stats["failures"] += 1
        if metric == "command_loops":
            program, error = _command_failure(program, programs, content)
        else:
            error = reason(content)
        if program not in ("tool", "command"):
            fingerprint = (
                (signature, hash(content[:200]))
                if error == "unclassified failure"
                else None
            )
            failures[metric, program, error, fingerprint] += 1


def _usage(message, usage):
    """Extract normalized counts, measured context and explicit cache lifetime."""
    tokens = message_tokens(usage)
    if not all(type(n) is int and 0 <= n < 2**63 for n in tokens) or not any(tokens):
        return None
    charge = usage.get("cost_usd", message.get("cost_usd"))
    if charge is None:
        try:
            charge = cost(
                message.get("model") or "?",
                dict(zip(TOKEN_FIELDS, tokens)),
                usage.get("rates"),
            )
        except (TypeError, AttributeError, OverflowError):
            charge = None
    if type(charge) not in (int, float) or not math.isfinite(charge) or charge < 0:
        charge = None
    context = as_mapping(usage.get("context")).get("used")
    ttl = None
    if usage.get("cache_creation"):
        if tokens[3]:
            ttl = 3600
        elif tokens[2]:
            ttl = 300
    return (
        tokens,
        charge,
        usage.get("cache_read_input_tokens") is not None,
        context,
        ttl,
    )


def _context(at, tokens, context):
    """Use measured context or total input, never just the uncached portion."""
    measured = type(context) is int and 0 < context < 2**63
    return at, context if measured else sum(tokens) - tokens[1], measured


def _measure(row, samples, previous, ttl, markers, recorded, last_context):
    """Separate recent cache losses from returns after inferred expiry."""
    boundaries = set(markers)
    for at, source, (tokens, charge, measured, context, lifetime), delta_only in sorted(
        samples.values(), key=lambda s: s[0]
    ):
        inputs, output, short, long, reads = tokens
        creation = short + long
        total = inputs + reads + creation
        row["steps"] += 1
        row["input_tokens"] += total
        row["output_tokens"] += output
        row["uncached_tokens"] += total - reads
        row["tokens"] += total + output
        if charge is None:
            row["unpriced_tokens"] += total + output
        else:
            row["cost_usd"] += charge
        row["cache_creation"] += creation
        row["cache_read"] += reads
        current = _context(at, tokens, context)
        peak = current[1]
        row["max_context_tokens"] = max(row["max_context_tokens"], peak)
        if delta_only and not current[2]:
            last_context = None
        elif peak:
            if last_context:
                before, size, verified = last_context
                if (
                    size >= 200_000
                    and 3 * peak <= size
                    and verified == current[2]
                    and not any(before <= stamp <= at for stamp in markers)
                    and not any(before <= stamp <= at for stamp in recorded)
                ):
                    boundaries.add(at)
            last_context = current
        trigger = _trigger(row, source)
        trigger["tokens"] += total + output
        if measured:
            row["measured_input"] += total
            if previous is not None:
                if at - previous >= ttl and total - reads >= 30_000:
                    row["cold_wakes"] += 1
                    row["cold_wake_tokens"] += total - reads
                    trigger["cold_wake_tokens"] += total - reads
                    trigger["cold_wakes"] += 1
                elif at - previous < ttl and total >= 30_000 and reads * 10 < total * 3:
                    row["cache_busts"] += 1
                    row["cache_bust_tokens"] += total - reads
            ttl = lifetime or ttl
            previous = at
    for stamp in sorted(boundaries):
        if not any(abs(stamp - observed) <= 60 for observed in recorded):
            row["native_compacts"] += 1
            row["inferred_compacts"] += stamp not in markers
            row["compacts"] += 1


def _records(records):
    """Read available transcript records through the first file error."""
    try:
        for record in records:
            if isinstance(record, dict):
                yield record
    except (OSError, UnicodeError):
        return


def _transcript(rows, name, records, since, now, recorded):
    """Join calls and usage within each file, grouping failures across a session."""
    probes = Counter()
    failures = Counter()
    calls = {}
    samples = {}
    markers = set()
    awaiting_summary = False
    last_context = None
    cumulative = {}
    previous = None
    ttl = 3600
    source = "unknown"
    for index, record in enumerate(_records(records)):
        kind = record.get("type")
        if kind == "retro_boundary":
            if samples or markers:
                _measure(
                    rows[name], samples, previous, ttl, markers, recorded, last_context
                )
            calls.clear()
            samples.clear()
            markers.clear()
            awaiting_summary = False
            last_context = None
            cumulative.clear()
            previous, ttl, source = None, 3600, "unknown"
            continue
        boundary = kind == "system" and record.get("subtype") == "compact_boundary"
        if not boundary and kind not in ("assistant", "user"):
            continue
        at = _timestamp(record.get("timestamp"))
        if at is None or at > now:
            continue
        message = as_mapping(record.get("message"))
        content = message.get("content")
        text = (
            prompt_text(message)
            if kind == "user" and isinstance(content, (list, str))
            else None
        )
        summary = kind == "user" and (
            record.get("isCompactSummary") is True
            or (
                isinstance(text, str)
                and text.strip().startswith("<CONTEXT_SUMMARY>")
                and text.rstrip().endswith("</CONTEXT_SUMMARY>")
            )
        )
        if boundary or summary:
            if at < since:
                last_context = None
            elif boundary or not awaiting_summary:
                markers.add(at)
            awaiting_summary = boundary
            continue
        if not message or message.get("model") == SYNTHETIC:
            continue
        awaiting_summary = False
        if isinstance(text, str) and text.strip():
            source = _source(text)
            if at >= since:
                _trigger(rows[name], source)["turns"] += 1
        usage = as_mapping(message.get("usage"))
        if kind == "assistant" and usage:
            key = message.get("id") or record.get("uuid") or (index,)
            try:
                sample = _usage(message, usage)
                delta_only = False
                if sample and record.get("usageOnly"):
                    counts, charge, *details = sample
                    prior = cumulative.get(key)
                    cumulative[key] = (counts, charge)
                    if prior:
                        delta = tuple(n - p for n, p in zip(counts, prior[0]))
                        if not any(delta):
                            continue
                        if min(delta) >= 0:
                            delta_only = True
                            difference = (
                                charge - prior[1]
                                if charge is not None
                                and prior[1] is not None
                                and charge >= prior[1]
                                else None
                            )
                            sample = (delta, difference, *details)
                    key = (index,)
                if sample:
                    if at < since:
                        if last_context is None or at >= last_context[0]:
                            last_context = _context(at, sample[0], sample[3])
                            if delta_only and not last_context[2]:
                                last_context = None
                        if sample[2] and (previous is None or at >= previous):
                            previous, ttl = at, sample[-1] or ttl
                    else:
                        samples[key] = (at, source, sample, delta_only)
            except (TypeError, AttributeError, ValueError, OverflowError):
                continue
        if at < since:
            continue
        row = rows[name]
        row["messages"] += 1
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                key = block.get("id")
                if not isinstance(key, (str, int)) or not key:
                    key = (index, len(calls))
                if key not in calls:
                    calls[key] = _tool(row, block, probes)
            elif block.get("type") == "tool_result":
                key = block.get("tool_use_id")
                if isinstance(key, (str, int)) and calls.get(key):
                    _result(row, calls[key], block, failures)
                    calls[key] = None
    if name not in rows and not markers:
        return
    row = rows[name]
    _measure(row, samples, previous, ttl, markers, recorded, last_context)
    row["polls"] = sum(n for n in probes.values() if n > 1)
    row["matching_polls"] = max(probes.values(), default=0)
    for (metric, tool, error, _), count in failures.items():
        if count >= 3:
            row[metric] += 1
            row.setdefault("retries", []).append(
                {"kind": metric, "tool": tool, "reason": error, "count": count}
            )


def _events(rows, board, events, since, now):
    """Resolve ownership before filtering the interval and deduplicate each registration."""
    names = {
        s["id"]: name for name, s in board.get("sessions", {}).items() if "id" in s
    }
    runs = dict(board.get("runs", {}))
    secrets = {}
    seen = defaultdict(set)
    reminded = set()
    errors = Counter()
    failures = Counter()
    stalls = Counter()
    history = []
    compactions = {}
    recorded = defaultdict(list)
    for event in events:
        if not isinstance(event, dict) or not isinstance(
            kind := event.get("type"), str
        ):
            continue
        if kind == "session_rename" and not all(
            isinstance(event.get(k), str) and event[k] for k in ("old", "new")
        ):
            continue
        if any(
            event.get(k) is not None and not isinstance(event[k], str)
            for k in NAME_FIELDS.get(kind, ("name",))
        ):
            continue
        history.append(event)
    for event in resolve_renames(history):
        kind = event["type"]
        name = event.get("name")
        key = event.get("id")
        if not isinstance(key, (str, int, type(None))):
            continue
        if kind == "session_new" and isinstance(name, str) and name:
            names.setdefault(key, name)
        elif kind == "run_track":
            runs[key] = event
            seen[key].clear()
        elif kind == "secret_request":
            secrets[key] = event.get("session")
        at = _timestamp(event.get("observed_ts") or event.get("ts"))
        if at is None:
            continue
        owner = (
            event.get("session")
            or secrets.get(key)
            or (None if kind == "secret_declined" else name)
        )
        target = names.get(owner, owner) if isinstance(owner, str) else None
        if at < since:
            if kind == "session_compaction" and target and type(event.get("index")) is int:
                recorded[target].append(at)
            continue
        if at > now:
            continue
        match kind:
            case "session_error" if isinstance(name, str) and name:
                text = event.get("text")
                if isinstance(text, str) and text.strip():
                    rows[name]["turn_errors"] += 1
                    error = reason(text)
                    errors[
                        name,
                        error,
                        hash(text) if error == "unclassified failure" else None,
                    ] += 1
                    if re.search(
                        r"compact(?:ion)?.*fail|fail.*compact", text, re.IGNORECASE
                    ):
                        rows[name]["failed_compacts"] += 1
            case "session_conversation" if (
                isinstance(name, str) and name and event.get("compact") == "missing"
            ):
                rows[name]["missing_handoffs"] += 1
            case "session_compaction" if target and type(event.get("index")) is int:
                conversation = event.get("conversation")
                identity = conversation if isinstance(conversation, str) else at
                compactions[target, identity, event["index"]] = (at, event)
            case "run_state" if key in runs and event.get("state") in (
                "failed",
                "stalled",
                "ended",
            ):
                state = event["state"]
                run = runs[key]
                owner = run.get("session")
                if isinstance(owner, str) and owner and state not in seen[key]:
                    seen[key].add(state)
                    target = names.get(owner, owner)
                    rows[target][state + "_runs"] += 1
                    run_name = identifier(run.get("name"), "[unnamed run]")
                    if state == "stalled":
                        minutes = run.get("stall_minutes")
                        if type(minutes) not in (int, float) or not 0 < minutes < 2**63:
                            minutes = None
                        stalls[target, run_name, minutes] += 1
                    if state == "failed":
                        error = reason(event.get("outcome") or event.get("reason"))
                        if error == "unclassified failure":
                            error = reason(event.get("last_lines"))
                        failures[target, run_name, error] += 1
            case "oom_kill" if target:
                rows[target]["oom_kills"] += 1
            case "secret_declined" if target:
                rows[target]["declined_secrets"] += 1
            case "overdue_reminded" if isinstance(event.get("to"), str) and isinstance(
                event.get("ids"), list
            ):
                ids = {i for i in event.get("ids", []) if isinstance(i, (str, int))}
                rows[event["to"]]["overdue"] += len(ids - reminded)
                reminded.update(ids)
            case "refused" if isinstance(event.get("from"), str):
                rows[event["from"]]["refused"] += 1
    for (target, _, _), (at, event) in compactions.items():
        recorded[target].append(at)
        row = rows[target]
        row["safe_compacts" if event["index"] == -1 else "native_compacts"] += 1
        row["compacts"] += 1
        details = {
            k: v if type(v) in (int, bool) else None
            for k in ("index", "auto", "pre_tokens", "post_tokens")
            for v in [event.get(k)]
        }
        row.setdefault("compactions", []).append(details)
        if details["pre_tokens"] is not None and details["pre_tokens"] < 50_000:
            row["early_compacts"] += 1
    for (name, error, _), count in errors.items():
        if count >= 3:
            rows[name]["repeated_errors"] += 1
            rows[name].setdefault("errors", []).append(
                {"reason": error, "count": count}
            )
    for (name, run, minutes), count in stalls.items():
        details = {"run": run, "stalled_runs": count}
        if minutes is not None:
            details["stall_minutes"] = minutes
        rows[name].setdefault("stalls", []).append(details)
    for (name, run, error), count in failures.items():
        rows[name].setdefault("run_failures", []).append(
            {"run": run, "reason": error, "count": count}
        )
    return recorded


def collect(
    board: dict,
    events: Iterable[dict],
    transcripts: dict[str, Iterable[dict]],
    *,
    now: float,
    hours: int = 24,
) -> dict:
    """Return metrics, findings and Markdown for the requested interval."""
    since = now - hours * 3600
    rows = defaultdict(_row)
    recorded = _events(rows, board, events, since, now)
    for name, records in transcripts.items():
        _transcript(rows, name, records, since, now, recorded[name])
    sessions = {}
    summary = _row()
    drivers = Counter()
    for name in sorted(
        rows, key=lambda n: (-rows[n]["cost_usd"], -rows[n]["tokens"], n)
    ):
        row = rows[name]
        session = board.get("sessions", {}).get(name, {})
        row["driver"] = identifier(
            session.get("driver") or session.get("agent"), "unknown"
        )
        drivers[row["driver"]] += 1
        label = identifier(name, "")
        if not label:
            label = f"session-{len(sessions) + 1}"
            while label in rows or label in sessions:
                label += "_"
        sessions[label] = row
        for key in METRICS:
            summary[key] += row[key]
        summary["max_context_tokens"] = max(
            summary["max_context_tokens"], row["max_context_tokens"]
        )
        for source, counts in row["triggers"].items():
            totals = _trigger(summary, source)
            for key, value in counts.items():
                totals[key] += value
        for tool, counts in row["tools"].items():
            totals = _tool_totals(summary, tool)
            for key, value in counts.items():
                totals[key] = (
                    max(totals[key], value)
                    if key == "max_bytes"
                    else totals[key] + value
                )
    summary.update(
        sessions=len(sessions),
        drivers=dict(drivers),
        client_errors=board.get("client_errors", 0),
    )
    for row in [summary, *sessions.values()]:
        measured = row["measured_input"]
        row["cache_hit_ratio"] = row["cache_read"] / measured if measured else None
        row["avg_input_per_step"] = (
            round(row["input_tokens"] / row["steps"]) if row["steps"] else 0
        )
        row["cost_usd"] = round(row["cost_usd"], 6)
    issues = findings(summary, sessions)
    return {
        "schema_version": 2,
        "summary": summary,
        "sessions": sessions,
        "findings": issues,
        "markdown": markdown(summary, sessions, issues, hours),
    }
