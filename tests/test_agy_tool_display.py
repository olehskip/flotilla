"""Tests for clean Antigravity tool titles, uncapped multiline shell commands, and unwrapped tool outputs."""

import json

from flotilla.drivers.antigravity.acp import acp_tool_result
from flotilla.lifecycle.chat import ChatReader
from tests.test_explainability_and_mcp_stats import _run_ts_node


def test_acp_tool_result_unwraps_output_dict_and_cleans_exit_zero_boilerplate():
    update = {
        "rawOutput": {
            "output": (
                "Command exited with code 0.\n\n"
                "Command output:\n"
                "=== UNIQUE FOPs ===\r\n"
                "neither_dob   4\r\n"
            )
        }
    }
    assert acp_tool_result(update) == "=== UNIQUE FOPs ===\nneither_dob   4\n"

    # Non-zero exit code stays visible even if output is empty or omits the code.
    err_update = {
        "rawOutput": {
            "output": "Command exited with code 1.\r\n\r\nCommand output:\r\nboom\r\n"
        }
    }
    assert acp_tool_result(err_update) == "Command exited with code 1.\n\nCommand output:\nboom\n"
    assert acp_tool_result({"rawOutput": {"output": "", "exit_code": 127}}) == "Command exited with code 127."
    assert (
        acp_tool_result({"rawOutput": {"output": "missing bin", "exitCode": 2}})
        == "Command exited with code 2.\n\nmissing bin"
    )

    # Non-output dicts stay JSON.
    other = {"rawOutput": {"rows": [1, 2], "status": "ok"}}
    assert json.loads(acp_tool_result(other)) == {"rows": [1, 2], "status": "ok"}


def test_chat_reader_preserves_uncapped_command_summary_and_unwraps_legacy_output():
    long_cmd = "set -a; source ~/.config/app/db.env; set +a\n" + "\n".join(
        f"print('line {i}: ' + 'x' * 30)" for i in range(14)
    )
    assert len(long_cmd) > 400
    reader = ChatReader()
    reader.add(
        {
            "type": "assistant",
            "timestamp": "2026-12-29T20:10:33Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": long_cmd,
                        "input": {
                            "CommandLine": long_cmd,
                            "toolSummary": "Inspect FOP Viber DOB breakdown",
                        },
                    }
                ],
            },
        }
    )
    act = reader.activity(busy=True)
    assert act["command"] == long_cmd
    assert act["summary"] == "Inspect FOP Viber DOB breakdown"

    legacy_wrapped = json.dumps(
        {
            "output": (
                "Command exited with code 0.\n\n"
                "Command output:\n"
                "=== UNIQUE FOPs ===\r\n"
                "viber_matches_real  17558\r\n"
            )
        }
    )
    reader.add(
        {
            "type": "user",
            "timestamp": "2026-12-29T20:10:41Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call-1",
                        "content": legacy_wrapped,
                    }
                ],
            },
        }
    )
    [item] = reader.items
    assert item["command"] == long_cmd
    assert item["summary"] == "Inspect FOP Viber DOB breakdown"
    assert item["result"] == "=== UNIQUE FOPs ===\nviber_matches_real  17558\n"


def test_frontend_tool_display_normalizes_multiline_antigravity_shell_calls():
    got = _run_ts_node(
        r"""
const load = makeLoader();
const chat = load(path.join(FRONTEND, "src/entities/sessions/chat.ts"));
const rawCmd = "set -a; source ~/.config/app/db.env; set +a\npython - <<'PY'\nprint(1)\nPY";
const agyWithSummary = {
  tool: rawCmd,
  input: JSON.stringify({ CommandLine: rawCmd }).slice(0, 200),
  command: rawCmd,
  summary: "Inspect FOP Viber DOB breakdown",
};
const agyLegacy = {
  tool: rawCmd,
  input: JSON.stringify({ CommandLine: rawCmd }).slice(0, 200),
};
const claudeRead = {
  tool: "Read",
  input: JSON.stringify({ file_path: "/tmp/a.py" }),
};
const singleWordShell = {
  tool: "uptime",
  input: JSON.stringify({ CommandLine: "uptime" }),
  command: "uptime",
};
const mcpTool = {
  tool: "Run call_mcp_tool",
  input: JSON.stringify({ ServerName: "flotilla", ToolName: "peers" }),
  mcp: { server: "flotilla", tool: "peers" },
};
console.log(JSON.stringify({
  agyName: chat.toolDisplayName(agyWithSummary),
  agyBadge: chat.toolBadgeLabel(agyWithSummary),
  agySummary: chat.toolSummary(agyWithSummary),
  legacyName: chat.toolDisplayName(agyLegacy),
  legacySummary: chat.toolSummary(agyLegacy),
  singleWordName: chat.toolDisplayName(singleWordShell),
  singleWordSummary: chat.toolSummary(singleWordShell),
  readName: chat.toolDisplayName(claudeRead),
  readSummary: chat.toolSummary(claudeRead),
  mcpName: chat.toolDisplayName(mcpTool),
  mcpBadge: chat.toolBadgeLabel(mcpTool),
}));
"""
    )
    assert got == {
        "agyName": "Bash",
        "agyBadge": "Bash",
        "agySummary": "Inspect FOP Viber DOB breakdown",
        "legacyName": "Bash",
        "legacySummary": "set -a; source ~/.config/app/db.env; set +a",
        "singleWordName": "Bash",
        "singleWordSummary": "uptime",
        "readName": "Read",
        "readSummary": "/tmp/a.py",
        "mcpName": "flotilla:peers",
        "mcpBadge": "peers",
    }, got
