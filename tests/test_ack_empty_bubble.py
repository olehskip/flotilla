"""specs/ack-empty-bubble.md D1-D3: ack message enrichment in control.chat(), frontend ack rendering contract, and roadmap cleanup."""

import asyncio
import copy
import json
import subprocess
import uuid
from pathlib import Path

from conftest import REPO
from flotilla import control
from flotilla.server import Config, Server
from night_helpers import flotilla_message
from support.frontend_harness import FRONTEND, needs_node, run_react as _run_react


def make_server_with_transcript(
    tmp_path: Path, records: list[dict]
) -> tuple[Server, str]:
    """Create a Server with session w1, attach a Claude transcript containing records, and return (server, claude_sid)."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    claude_home = tmp_path / "claude"
    project_dir = claude_home / "projects" / "x"
    project_dir.mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.md"
    harness.write_text("rules\n")
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)

    server = Server(
        Config(
            home=home,
            claude_home=claude_home,
            harness=harness,
            port=0,
            bind="127.0.0.1",
            frontend_dist=dist,
        )
    )
    board_id = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    server.log.append(
        {
            "ts": "2026-11-19T01:00:00.000Z",
            "type": "session_new",
            "id": board_id,
            "name": "w1",
            "agent": "claude",
            "screen": "flotilla_w1",
            "dir": str(tmp_path / "w1"),
            "session_id": claude_sid,
            "role": "worker",
        }
    )
    server.log.append(
        {
            "ts": "2026-11-19T01:00:01.000Z",
            "type": "session_state",
            "name": "w1",
            "running": True,
            "at_shell": False,
            "attached": False,
            "status": "idle",
            "session_id": claude_sid,
            "cwd": str(tmp_path / "w1"),
        }
    )

    transcript_path = project_dir / f"{claude_sid}.jsonl"
    transcript_path.write_text("".join(json.dumps(r) + "\n" for r in records))
    # Populate the cache through the same transcript reader used for subsequent requests.
    chat_page(server)
    return server, claude_sid


def peer_record(ts: str, sender: str, kind: str, mid: str, text: str = "") -> dict:
    """A Claude transcript user record carrying a <flotilla-peer> block."""
    block = f'<flotilla-peer from="{sender}" kind="{kind}" id="{mid}">{text}</flotilla-peer>'
    return {
        "type": "user",
        "timestamp": ts,
        "message": {"role": "user", "content": block},
    }


def chat_page(
    server: Server, name: str = "w1", after: int | None = None, limit: int = 200
) -> dict:
    return asyncio.run(control.chat(server, name, after, limit))


# ---- D1: backend chat enrichment in control.chat()


def test_ack_without_text_enriched_without_mutating_cached_items(tmp_path):
    """D1: control.chat() enriches a textless ack message with re and single-line re_text without mutating transcript.chat.items."""
    records = [
        peer_record(
            "2026-11-19T01:21:00.000Z", "photo-registry-divide", "ack", "m244", ""
        )
    ]
    server, claude_sid = make_server_with_transcript(tmp_path, records)
    server.log.append(
        flotilla_message(
            "2026-11-19T01:20:00.000Z",
            "m243",
            "w1",
            "photo-registry-divide",
            "tell",
            "The user asks:\n  stop   tracking\nnow",
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:21:00.000Z",
            "m244",
            "photo-registry-divide",
            "w1",
            "ack",
            "",
            re="m243",
        )
    )

    cached_items = server.transcripts[claude_sid].main.chat.items
    cached_snapshot = copy.deepcopy(cached_items)

    page = chat_page(server)
    assert page["items"] == [
        {
            "kind": "message",
            "ts": "2026-11-19T01:21:00.000Z",
            "from": "photo-registry-divide",
            "text": "",
            "msg_kind": "ack",
            "id": "m244",
            "re": "m243",
            "re_text": "The user asks: stop tracking now",
        }
    ]
    assert server.transcripts[claude_sid].main.chat.items == cached_snapshot


def test_ack_with_text_and_long_original_text_clipped_with_ellipsis(tmp_path):
    """D1: an ack with its own text keeps text and clips a >80-char original message to one line with an ellipsis."""
    long_orig = "First   line\n" + ("word " * 25)
    normalized = " ".join(long_orig.split())
    assert len(normalized) > 80

    records = [
        peer_record(
            "2026-11-19T01:25:00.000Z", "peer-a", "ack", "m2", "stopped the job"
        )
    ]
    server, _ = make_server_with_transcript(tmp_path, records)
    server.log.append(
        flotilla_message(
            "2026-11-19T01:24:00.000Z", "m1", "w1", "peer-a", "ask", long_orig
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:25:00.000Z",
            "m2",
            "peer-a",
            "w1",
            "ack",
            "stopped the job",
            re="m1",
        )
    )

    [item] = chat_page(server)["items"]
    assert item["kind"] == "message"
    assert item["msg_kind"] == "ack"
    assert item["text"] == "stopped the job"
    assert item["re"] == "m1"
    re_text = item["re_text"]
    assert isinstance(re_text, str) and "\n" not in re_text
    assert re_text.endswith("…"), re_text
    prefix = re_text[:-1]
    assert 79 <= len(prefix) <= 80, len(prefix)
    assert normalized.startswith(prefix), (prefix, normalized)


def test_ack_with_blank_or_missing_original_text_gives_none_re_text(tmp_path):
    """D1: when the original message's text is empty, whitespace-only, or absent, re_text is None."""
    records = [
        peer_record("2026-11-19T01:31:00.000Z", "peer-a", "ack", "a1", ""),
        peer_record("2026-11-19T01:32:00.000Z", "peer-a", "ack", "a2", ""),
        peer_record("2026-11-19T01:33:00.000Z", "peer-a", "ack", "a3", ""),
    ]
    server, _ = make_server_with_transcript(tmp_path, records)
    server.log.append(
        flotilla_message("2026-11-19T01:30:00.000Z", "o1", "w1", "peer-a", "info", "")
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:30:01.000Z", "o2", "w1", "peer-a", "info", "  \n\t "
        )
    )
    o3 = flotilla_message(
        "2026-11-19T01:30:02.000Z", "o3", "w1", "peer-a", "info", "unused"
    )
    del o3["text"]
    server.log.append(o3)

    server.log.append(
        flotilla_message(
            "2026-11-19T01:31:00.000Z", "a1", "peer-a", "w1", "ack", "", re="o1"
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:32:00.000Z", "a2", "peer-a", "w1", "ack", "", re="o2"
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:33:00.000Z", "a3", "peer-a", "w1", "ack", "", re="o3"
        )
    )

    items = chat_page(server)["items"]
    assert [(i["id"], i["re"], i["re_text"]) for i in items] == [
        ("a1", "o1", None),
        ("a2", "o2", None),
        ("a3", "o3", None),
    ]


def test_ack_missing_in_log_or_missing_re_target_falls_back_gracefully(tmp_path):
    """D1: missing ack event in log, ack without re, missing re target in log, and item.re fallback all resolve safely."""
    records = [
        peer_record("2026-11-19T01:41:00.000Z", "peer-a", "ack", "missing_ack", ""),
        peer_record("2026-11-19T01:42:00.000Z", "peer-a", "ack", "ack_no_re", "noted"),
        peer_record(
            "2026-11-19T01:43:00.000Z", "peer-a", "ack", "ack_missing_orig", ""
        ),
        peer_record(
            "2026-11-19T01:44:00.000Z", "peer-a", "ack", "unlogged_ack_with_item_re"
        ),
    ]
    server, claude_sid = make_server_with_transcript(tmp_path, records)
    server.log.append(
        flotilla_message(
            "2026-11-19T01:40:00.000Z", "m_known", "w1", "peer-a", "info", "known body"
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:42:00.000Z",
            "ack_no_re",
            "peer-a",
            "w1",
            "ack",
            "noted",
            re=None,
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:43:00.000Z",
            "ack_missing_orig",
            "peer-a",
            "w1",
            "ack",
            "",
            re="m_gone",
        )
    )
    # Also simulate an ack item that already carries re on the item while its own event is absent from the log.
    server.transcripts[claude_sid].main.chat.items[-1]["re"] = "m_known"

    items = chat_page(server)["items"]
    assert [(i["id"], i["re"], i["re_text"], i["text"]) for i in items] == [
        ("missing_ack", None, None, ""),
        ("ack_no_re", None, None, "noted"),
        ("ack_missing_orig", "m_gone", None, ""),
        ("unlogged_ack_with_item_re", "m_known", "known body", ""),
    ]


def test_non_ack_message_items_are_unchanged(tmp_path):
    """D1: non-ack message items (ask, info, answer) do not receive re or re_text enrichment."""
    records = [
        peer_record(
            "2026-11-19T01:51:00.000Z", "peer-a", "ask", "m1", "can you check?"
        ),
        peer_record("2026-11-19T01:52:00.000Z", "peer-a", "answer", "m2", "yes, done"),
        peer_record("2026-11-19T01:53:00.000Z", "peer-a", "info", "m3", "fyi"),
    ]
    server, _ = make_server_with_transcript(tmp_path, records)
    server.log.append(
        flotilla_message(
            "2026-11-19T01:51:00.000Z", "m1", "peer-a", "w1", "ask", "can you check?"
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:52:00.000Z",
            "m2",
            "peer-a",
            "w1",
            "answer",
            "yes, done",
            re="m1",
        )
    )
    server.log.append(
        flotilla_message(
            "2026-11-19T01:53:00.000Z", "m3", "peer-a", "w1", "info", "fyi"
        )
    )

    items = chat_page(server)["items"]
    assert items == [
        {
            "kind": "message",
            "ts": "2026-11-19T01:51:00.000Z",
            "from": "peer-a",
            "text": "can you check?",
            "msg_kind": "ask",
            "id": "m1",
        },
        {
            "kind": "message",
            "ts": "2026-11-19T01:52:00.000Z",
            "from": "peer-a",
            "text": "yes, done",
            "msg_kind": "answer",
            "id": "m2",
        },
        {
            "kind": "message",
            "ts": "2026-11-19T01:53:00.000Z",
            "from": "peer-a",
            "text": "fyi",
            "msg_kind": "info",
            "id": "m3",
        },
    ]


# ---- D2: frontend ChatItem type and ChatItems.tsx rendering contract


@needs_node
def test_chat_ts_declares_ack_fields_on_message_chat_item(tmp_path):
    """D2: A ChatItem consumer can send legacy messages and nullable ack context."""
    probe = tmp_path / "ack.ts"
    probe.write_text(
        f"""import type {{ ChatItem }} from '{FRONTEND / "src/entities/sessions/chat"}';
type Message = Extract<ChatItem, {{ kind: 'message' }}>;
const legacy: Message = {{ kind: 'message', from: 'peer', text: '', ts: 'now' }};
const ack: Message = {{ ...legacy, msg_kind: 'ack', id: 'm2', re: 'm1', re_text: 'check' }};
const missing: Message = {{ ...ack, re: null, re_text: null }};
function read(item: Message): (string | null | undefined)[] {{
  return [item.msg_kind, item.id, item.re, item.re_text];
}}
"""
    )
    subprocess.run(
        [
            str(FRONTEND / "node_modules/.bin/tsc"),
            "--noEmit",
            "--strict",
            "--skipLibCheck",
            "--target",
            "es2022",
            "--module",
            "esnext",
            "--moduleResolution",
            "bundler",
            str(probe),
        ],
        cwd=tmp_path,
        check=True,
    )


@needs_node
def test_chat_items_tsx_renders_ack_as_system_line_not_chat_note():
    """D2: Render acknowledgments with reply context and ordinary messages as notes."""
    rendered = _run_react(
        r"""
const env = makeReactEnv();
const { toBlocks, ChatBlockView } = env.loadModule(path.join(FRONTEND, "src/entities/sessions/ChatItems.tsx"));
function render(fields) {
  const item = { kind: "message", from: "manager", ts: "2026-12-15T10:34:00Z", ...fields };
  const block = toBlocks([item], 0)[0];
  const tree = env.renderTree(env.ReactStub.createElement(ChatBlockView, { block, sessions: new Set() }));
  const lines = cls => env.findAll(tree, n => env.hasClass(n, cls)).map(env.textOf);
  return { system: lines("flotilla-chat-system"), notes: lines("flotilla-chat-note") };
}
console.log(JSON.stringify({
  ack: render({ msg_kind: "ack", id: "m2", re: "m1", re_text: "review this", text: "noted" }),
  empty: render({ msg_kind: "ack", id: "m3", text: "" }),
  ask: render({ msg_kind: "ask", text: "please check" }),
}));
"""
    )
    assert rendered["ack"]["notes"] == []
    (line,) = rendered["ack"]["system"]
    for part in ("manager", "acknowledged m1", "review this", "noted", "10:34"):
        assert part in line
    assert rendered["empty"]["notes"] == []
    (empty,) = rendered["empty"]["system"]
    assert "manager" in empty and "ack" in empty and "m3" in empty
    assert rendered["ask"]["system"] == []
    (note,) = rendered["ask"]["notes"]
    assert "please check" in note


# ---- D3: docs cleanup


def test_roadmap_removes_ack_empty_bubble_bug():
    """D3: docs/roadmap.md no longer lists the completed 'Bug: an ack shows as an empty bubble in the chat' item."""
    roadmap = (REPO / "docs" / "roadmap.md").read_text()
    assert "Bug: an ack shows as an empty bubble in the chat" not in roadmap
