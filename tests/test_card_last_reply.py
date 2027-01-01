"""Tests for the Overview card's Last reply line (LR1-LR7): tailText in frontend/src/entities/starred/StarredCard.tsx.

A line break shows as ' · ', blank lines and runs of breaks give one ' · ', markdown marks go (`**`, `__`, backticks,
leading `#`s, a list mark at a line's start), spaces inside a line collapse to one, and the result is the last
240 characters (160 compact) of that line. The function runs through node, the way tests/test_sessions_table.py runs
sessionColumns.tsx. There is no spec file for this change: the LR labels are this file's own, one per rule the brief gives.
"""

import json
import subprocess

from conftest import REPO
from node_runner import run_node_eval
from test_sessions_table import NODE_PREAMBLE, needs_node

CARD = REPO / "frontend" / "src" / "entities" / "starred" / "StarredCard.tsx"

# Each case: (input text, maxChars, expected one-line result).
CASES = [
    # LR8: the example from the brief, all rules at once
    ("Done:\n\n- **Trial:** a `20,001`-doc test\n- ## Next", 240, "Done: · Trial: a 20,001-doc test · Next"),
    # LR1: the user's "this \n is weird": one break, spaces around it dropped
    ("this \n is weird", 240, "this · is weird"),
    # LR2: a run of breaks, blank lines and whitespace-only lines give one separator
    ("a\n\n\n\nb", 240, "a · b"),
    ("a\n   \n\t\nb", 240, "a · b"),
    # LR1: a CRLF break is a line break too
    ("a\r\nb", 240, "a · b"),
    # LR3: bold and underline marks go, the words stay
    ("**bold** and __under__", 240, "bold and under"),
    # LR3: backticks go, the code text stays
    ("run `npm test` now", 240, "run npm test now"),
    # LR4: leading #s at a line's start go
    ("# Title\n### Deep", 240, "Title · Deep"),
    # LR5: a list mark at a line's start goes (-, * and 1.)
    ("- one\n* two\n1. three", 240, "one · two · three"),
    # LR6: a ' - ' inside a line stays
    ("cost - high here", 240, "cost - high here"),
    # LR6: a '#' inside a line stays
    ("issue #12 closed", 240, "issue #12 closed"),
    # LR6: spaces and tabs inside a line collapse to one
    ("alpha     beta\t\tgamma", 240, "alpha beta gamma"),
    # LR7: a short plain line is unchanged
    ("All good.", 240, "All good."),
]


def _run_tail_cases(pairs: list[tuple[str, int]]) -> list[str]:
    """Call tailText(text, max) for each pair in one node run and return the results in order."""
    script = (
        f"const CARD = {json.dumps(str(CARD))};\n"
        f"const ARGS = {json.dumps(pairs)};\n"
        + NODE_PREAMBLE
        + r"""
const mod = loadModule(CARD);
if (typeof mod.tailText !== "function") throw new Error("tailText is not exported from StarredCard.tsx");
console.log(JSON.stringify(ARGS.map(([text, max]) => mod.tailText(text, max))));
"""
    )
    proc = run_node_eval(script, REPO / "frontend")
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_lr1_to_lr8_cases_give_one_line_with_separators_and_no_markdown():
    """LR1-LR8: each case in CASES gives its expected one-line result (breaks as ' · ', markdown marks gone, spaces collapsed)."""
    got = _run_tail_cases([(text, mx) for text, mx, _ in CASES])
    for (text, _, want), result in zip(CASES, got, strict=True):
        assert result == want, f"tailText({text!r}, ...) gave {result!r}, want {want!r}"


@needs_node
def test_lr7_long_reply_keeps_only_the_last_240_characters_of_the_one_line_text():
    """LR7: a reply longer than 240 characters gives a single line of at most 240 characters that ends with the end of the reply."""
    text = "\n".join(f"line {i} **b**" for i in range(100))
    clean = " · ".join(f"line {i} b" for i in range(100))

    (result,) = _run_tail_cases([(text, 240)])

    assert "\n" not in result
    assert "**" not in result
    assert len(result) <= 240, len(result)
    assert result.endswith(clean[-200:]), result
    assert len(result) < len(clean)


@needs_node
def test_lr7_compact_long_reply_keeps_only_the_last_160_characters_of_the_one_line_text():
    """LR7 (compact): a reply longer than 160 characters gives a single line of at most 160 characters that ends with the end of the reply."""
    text = "\n".join(f"line {i} **b**" for i in range(100))
    clean = " · ".join(f"line {i} b" for i in range(100))

    (result,) = _run_tail_cases([(text, 160)])

    assert "\n" not in result
    assert "**" not in result
    assert len(result) <= 160, len(result)
    assert result.endswith(clean[-120:]), result
    assert len(result) < len(clean)
