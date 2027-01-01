"""Recognize progress in unmodified command output."""

import re

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PERCENT = re.compile(r"(?<![\d.])(100|\d{1,2})\s*%")
_COUNTS = re.compile(r"(?<![\d./])(\d{1,18})\s*/\s*(\d{1,18})(?![\d./])")
_COLLECTION = re.compile(r"(?:collected\s+|workers\s+\[)(\d{1,18}) items?")
_RESULT = re.compile(r"^(\d+ .+) in [\d.]+s(?: \(.+\))?$")
_CLOCK = re.compile(r"(?:<|\s)((?:\d{1,6}:)?\d{1,2}:\d{2})(?=[,\s\]]|$)")
_RATE = re.compile(r",\s*([^,\]]+/[^,\]]+)\]")


def _pytest(line, previous):
    """Use pytest's collection size for subsequent percentage updates."""
    if match := _COLLECTION.search(line):
        return {"done": 0, "total": int(match[1]), "unit": "tests"}
    if match := _RESULT.match(line.strip("= ")):
        if re.search(r"\d+ (?:failed|errors?)\b", match[1], re.IGNORECASE):
            return {"failed": True}
        if re.search(r"\d+ (?:passed|skipped|xfailed|xpassed)\b", match[1]):
            return {"finished": True}
    if previous.get("unit") == "tests" and type(previous.get("total")) is int:
        total = previous["total"]
        if match := re.search(r"\[\s*(100|\d{1,2})%\]", line):
            return {
                "done": round(total * (int(match[1]) / 100)),
                "total": total,
                "unit": "tests",
            }


def _tqdm(line, previous):
    """Read tqdm counters and Rich percentage bars with optional remaining time."""
    percent = _PERCENT.search(line)
    if not percent or not re.search(r"[|┃━─█]", line):
        return None
    if counts := _COUNTS.search(line):
        report = {"done": int(counts[1]), "total": int(counts[2])}
    else:
        report = {"done": int(percent[1]), "total": 100}
    if clock := _CLOCK.search(line):
        seconds = 0
        for part in clock[1].split(":"):
            seconds = seconds * 60 + int(part)
        report["eta_seconds"] = seconds
    if rate := _RATE.search(line):
        report["rate"] = rate[1].strip()
    return report


def _percent(line, previous):
    """Recognize ordinary ratios and percentages."""
    if match := _COUNTS.search(line):
        return {"done": int(match[1]), "total": int(match[2])}
    if match := _PERCENT.search(line):
        return {"done": int(match[1]), "total": 100}


DEFAULT_PARSER = "auto"

PARSERS = {
    "progress": (),
    "auto": (_pytest, _tqdm, _percent),
    "pytest": (_pytest,),
    "tqdm": (_tqdm,),
    "percent": (_percent,),
    "heartbeat": (),
}


def infer_progress(parser, line, previous):
    """Apply the selected recognizers in priority order."""
    if parsers := PARSERS[parser]:
        line = _ANSI.sub("", line)
        for recognize in parsers:
            if report := recognize(line, previous or {}):
                return report
