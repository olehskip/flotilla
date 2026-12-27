"""specs/flotilla-sdk-only.md DR8: the driver contract. The same scenarios run against every registered driver, each
over its own fake, through the agent-neutral runner socket (round 4 D1) and the board:
send, mid-turn send, interrupt, question and answer, images (round 3 IM4 [image: <path>] lines), peer, restart and
resume, and the capability flags (DR1, DR4).

Adding a driver (docs/design.md, "Adding an agent system"): write a fake agent for it and a ContractFake subclass below
that installs the fake and reads back what the agent received, then add it to DRIVERS. A scenario whose capability the
driver does not declare is skipped for it.

Codex adds the app-server fake in tests/codex_fake.py (codex-driver D1–D4).
"""

import base64
import json

import pytest
from acp_fake import acp_inbox, acp_op, acp_op_async, acp_requests, acp_sid_of, acp_starts, install_acp_fake
import codex_fake
from _driver_builders import EXPECTED_CAPABILITIES
from conftest import needs_screen, wait_for
from ctl_fixtures import make_ctl_flotilla, post
from sdk_fixtures import (
    RunnerConn,
    cli,
    controls,
    fake_op,
    inbox,
    install_sdk_fake,
    result_files,
    runner_request,
    runner_sock,
    sdk_new,
    start,
    start_runner,
    starts,
)
from test_r3_images import png

pytestmark = needs_screen

CAPABILITIES = (
    "streaming",
    "images",
    "questions",
    "subagents",
    "interrupt",
    "set_model",
    "usage_left",
    "thinking",
    "compaction",
    "snapshots",
    "compact_clear",
    "set_effort",
    "background_tool",
    "delegates",
    "native_spawn",
    "interrupt_subagent",
    "recent_subagents",
    "tasks_cover_reload_work",
    "native_auto_compact",
    "peer_input",
    "fork",
)
QUESTIONS = [
    {
        "question": "Which database?",
        "header": "DB",
        "multiSelect": False,
        "options": [{"label": "Postgres", "description": "relational"}, {"label": "Mongo", "description": "documents"}],
    }
]


class ContractFake:
    """What the contract needs from a driver's fake. Subclass it per driver."""

    name = ""
    capabilities: dict = {}
    runner_args: tuple = ()  # what goes before the session id: --driver <name>

    def install(self, flotilla):
        raise NotImplementedError

    def received(self, flotilla, sid) -> list:
        """Every user message the agent got, in order, as text or a list of content parts."""
        raise NotImplementedError

    def hold(self, text) -> str:
        """A text that makes the fake agent keep its turn open until released or interrupted."""
        return text + " [hold]"

    def release(self, flotilla, sid):
        raise NotImplementedError

    def ask(self, flotilla, sid, qid, questions):
        """Make the agent ask the user these questions (and wait for the answer)."""
        raise NotImplementedError

    def answer_seen(self, flotilla, sid):
        """The answer the agent got for its question, as {"allowed": bool, "answers": {...}} (None while waiting)."""
        raise NotImplementedError

    def interrupted(self, flotilla, sid) -> bool:
        raise NotImplementedError

    def starts(self, flotilla, sid) -> list[str]:
        """How the agent was started, in order: "new" or "resume"."""
        raise NotImplementedError


class ClaudeFake(ContractFake):
    name = "claude"
    runner_args = ("--driver", "claude")  # DR4: flotilla runner --driver <name> <session id> ...
    capabilities = {k: True for k in CAPABILITIES}  # DR2: all its capabilities are true

    def install(self, flotilla):
        install_sdk_fake(flotilla)

    def received(self, flotilla, sid):
        return inbox(flotilla, sid)

    def release(self, flotilla, sid):
        fake_op(flotilla, sid, {"op": "release"})

    def ask(self, flotilla, sid, qid, questions):
        fake_op(flotilla, sid, {"op": "ask", "tool_use_id": qid, "questions": questions}, wait=False)

    def answer_seen(self, flotilla, sid):
        results = result_files(flotilla, sid)
        if not results:
            return None
        body = json.loads(results[0].read_text())["response"]
        return {"allowed": body.get("behavior") == "allow", "answers": (body.get("updatedInput") or {}).get("answers")}

    def interrupted(self, flotilla, sid):
        return bool(controls(flotilla, sid, "interrupt"))

    def starts(self, flotilla, sid):
        return starts(flotilla, sid)


class AntigravityFake(ContractFake):
    name = "antigravity"
    runner_args = ("--driver", "antigravity")
    capabilities = EXPECTED_CAPABILITIES.copy()

    def __init__(self):
        self._ask_results = {}

    def install(self, flotilla):
        install_acp_fake(flotilla)

    def received(self, flotilla, sid):
        return acp_inbox(flotilla, sid)

    def release(self, flotilla, sid):
        acp_op(flotilla, acp_sid_of(flotilla, sid), {"op": "release"})

    def ask(self, flotilla, sid, qid, questions):
        acp_sid = acp_sid_of(flotilla, sid)
        q0 = questions[0] if questions else {}
        opts = [
            {"optionId": f"opt_{i}", "name": opt["label"], "kind": "allow_once" if i == 0 else "reject_once"}
            for i, opt in enumerate(q0.get("options") or [])
        ] or [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}, {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]
        prompt_text = q0.get("question") or "run command"
        res_path = acp_op_async(
            flotilla,
            acp_sid,
            {
                "op": "server_request",
                "id": f"perm-{qid}",
                "method": "session/request_permission",
                "params": {
                    "sessionId": acp_sid,
                    "toolCall": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": qid,
                        "name": "run_command",
                        "title": prompt_text,
                        "kind": "execute",
                        "status": "pending",
                        "rawInput": {"CommandLine": prompt_text},
                    },
                    "options": opts,
                },
            },
        )
        self._ask_results[sid] = res_path

    def answer_seen(self, flotilla, sid):
        res_path = self._ask_results.get(sid)
        if not res_path or not res_path.exists():
            return None
        data = json.loads(res_path.read_text())
        if not data.get("ok"):
            return None
        outcome = ((data.get("reply") or {}).get("result") or {}).get("outcome") or {}
        return {"allowed": outcome.get("outcome") == "selected", "option_id": outcome.get("optionId")}

    def interrupted(self, flotilla, sid):
        return bool(acp_requests(flotilla, acp_sid_of(flotilla, sid), "session/cancel"))

    def starts(self, flotilla, sid):
        return acp_starts(flotilla, sid)


class CodexFake(ContractFake):
    """Run the shared contract against Codex app-server over stdio."""

    name = "codex"
    runner_args = ("--driver", "codex")
    capabilities = {
        name: name
        not in ("subagents", "background_tool", "interrupt_subagent", "recent_subagents", "tasks_cover_reload_work")
        for name in CAPABILITIES
    }

    def __init__(self):
        """Keep the request ID and question texts for each fake session."""
        self._asks = {}

    def install(self, flotilla):
        """Put the Codex fake first on PATH."""
        codex_fake.install_codex_fake(flotilla)

    def received(self, flotilla, sid):
        """Return wire-level text from turn/start and turn/steer in order and adapt Codex data URLs."""
        thread_id = codex_fake.codex_id(flotilla, sid)
        messages = []
        for request in codex_fake.observations(flotilla, "requests"):
            if request.get("method") not in ("turn/start", "turn/steer"):
                continue
            if request.get("params", {}).get("threadId") != thread_id:
                continue
            content = request["params"]["input"]
            if all(item["type"] == "text" for item in content):
                messages.append("".join(item["text"] for item in content))
                continue
            parts = []
            for item in content:
                if item["type"] == "image":
                    mime, data = item["url"].removeprefix("data:").split(";base64,", 1)
                    parts.append({"type": "image", "mimeType": mime, "data": data})
                else:
                    parts.append(item)
            messages.append(parts)
        return messages

    def release(self, flotilla, sid):
        """Release the held turn."""
        codex_fake.release(flotilla, codex_fake.codex_id(flotilla, sid))

    def ask(self, flotilla, sid, qid, questions):
        """Send an item/tool/requestUserInput server request on the Codex thread."""
        thread_id = codex_fake.codex_id(flotilla, sid)
        req_id = f"ask-{sid}-{qid}"
        codex_questions = []
        id_to_text = {}
        for i, q in enumerate(questions):
            sub_id = q.get("id") or f"q_{i}"
            id_to_text[sub_id] = q["question"]
            codex_questions.append(
                {
                    "id": sub_id,
                    "header": q.get("header", ""),
                    "question": q["question"],
                    "isOther": bool(q.get("allowOther", False)),
                    "isSecret": bool(q.get("isSecret", False)),
                    "options": [{"label": opt["label"], "description": opt.get("description", "")} for opt in (q.get("options") or [])],
                }
            )
        self._asks[sid] = (req_id, id_to_text)
        codex_fake.codex_op(
            flotilla,
            thread_id,
            {
                "op": "server_request",
                "id": req_id,
                "method": "item/tool/requestUserInput",
                "params": {"threadId": "__SELF__", "turnId": "__TURN__", "itemId": qid, "isBlocking": True, "questions": codex_questions},
            },
        )

    def answer_seen(self, flotilla, sid):
        """Return the client reply received by fake Codex for the session's last requestUserInput."""
        asked = self._asks.get(sid)
        if not asked:
            return None
        req_id, id_to_text = asked
        replies = codex_fake.client_replies(flotilla, req_id)
        if not replies:
            return None
        reply = replies[-1]
        if "result" not in reply:
            return {"allowed": False}
        raw_answers = (reply.get("result") or {}).get("answers") or {}
        decoded = {}
        for sub_id, payload in raw_answers.items():
            vals = (payload or {}).get("answers") or []
            key = id_to_text.get(sub_id, sub_id)
            decoded[key] = vals[0] if len(vals) == 1 else ", ".join(vals)
        return {"allowed": True, "answers": decoded}

    def interrupted(self, flotilla, sid):
        """Return whether the fake received an interrupt request."""
        return bool(codex_fake.requests(flotilla, "turn/interrupt", codex_fake.codex_id(flotilla, sid)))

    def starts(self, flotilla, sid):
        """Describe the new thread and each resume of its exact ID."""
        thread_id = codex_fake.codex_id(flotilla, sid)
        return ["new"] * len(codex_fake.requests(flotilla, "thread/start")) + ["resume"] * len(
            codex_fake.requests(flotilla, "thread/resume", thread_id)
        )


DRIVERS = {"claude": ClaudeFake(), "antigravity": AntigravityFake(), "codex": CodexFake()}


@pytest.fixture(scope="module", params=sorted(DRIVERS))
def driver(request):
    return DRIVERS[request.param]


@pytest.fixture
def agent(ctl, driver, monkeypatch):
    """The ctl flotilla with the driver's fake installed; no API key reaches anything it starts."""
    import os

    if driver.name == "codex":
        monkeypatch.setenv("CODEX_HOME", str(ctl.user_home / ".codex"))
    driver.install(ctl)
    for k in [k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)
    return ctl


@pytest.fixture(scope="module")
def board_agent(driver):
    """Reuse the board's isolated serve per driver for independent checks on fresh session IDs."""
    import os

    agent = make_ctl_flotilla()
    try:
        with pytest.MonkeyPatch.context() as env:
            if driver.name == "codex":
                env.setenv("CODEX_HOME", str(agent.user_home / ".codex"))
            driver.install(agent)
            for key in [k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
                env.delenv(key)
            agent.state.mkdir(mode=0o700, exist_ok=True)
            agent.state.chmod(0o700)
            start(agent)
            yield agent
    finally:
        agent.cleanup()


def needs(driver, capability):
    if not driver.capabilities.get(capability):
        pytest.skip(f"driver {driver.name} does not declare {capability}")


def ok(reply):
    assert reply.get("type") == "reply" and reply.get("ok") is True, reply
    return reply


def runner(flotilla, driver):
    return start_runner(flotilla, None, pre=driver.runner_args)


def busy(flotilla, sid):
    return ok(runner_request(flotilla, sid, {"op": "status"}))["busy"]


def parts(message):
    """(texts, images) of a received user message: images as (media_type, bytes)."""
    if isinstance(message, str):
        return [message], []
    texts = [p.get("text", "") for p in message if p.get("type") == "text"]
    images = [
        (p["mimeType"], base64.b64decode(p["data"]))
        if "mimeType" in p
        else (p["source"]["media_type"], base64.b64decode(p["source"]["data"]))
        for p in message
        if p.get("type") == "image"
    ]
    return texts, images


# ---- send


def test_send(agent, driver):
    """DR8 send: send {id, text} is answered with the id, and the agent gets the text word for word."""
    r = runner(agent, driver)
    try:
        text = 'please run the tests\nand report "all" of them'
        assert ok(runner_request(agent, r.sid, {"op": "send", "id": "u7", "text": text})).get("id") == "u7"
        wait_for(lambda: driver.received(agent, r.sid), 10, 0.1)
        assert driver.received(agent, r.sid) == [text]
    finally:
        r.stop()


def test_mid_turn_send(agent, driver):
    """DR8 mid-turn send (D10): a send while a turn runs is accepted immediately while busy, and reaches the agent
    (in-turn for claude and codex, queued sequentially for antigravity); the session stays busy until all turns finish."""
    r = runner(agent, driver)
    try:
        first = driver.hold("long job")
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u1", "text": first}))
        wait_for(lambda: len(driver.received(agent, r.sid)) >= 1, 10, 0.1)
        assert busy(agent, r.sid) is True
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u2", "text": "and one more thing"}))
        if driver.name in ("claude", "codex"):
            wait_for(lambda: len(driver.received(agent, r.sid)) >= 2, 10, 0.1)
            assert driver.received(agent, r.sid) == [first, "and one more thing"]
        else:
            assert len(driver.received(agent, r.sid)) == 1
        driver.release(agent, r.sid)
        wait_for(lambda: len(driver.received(agent, r.sid)) >= 2, 10, 0.1)
        assert driver.received(agent, r.sid) == [first, "and one more thing"]
        assert wait_for(lambda: busy(agent, r.sid) is False, 10, 0.03)
    finally:
        r.stop()


# ---- interrupt


def test_interrupt(agent, driver):
    """DR8 interrupt: interrupt during a turn reaches the agent and ends the turn (busy false)."""
    needs(driver, "interrupt")
    r = runner(agent, driver)
    try:
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u1", "text": driver.hold("work")}))
        assert wait_for(lambda: driver.received(agent, r.sid), 30, 0.1), "the agent never got the held message"
        ok(runner_request(agent, r.sid, {"op": "interrupt"}))
        assert wait_for(lambda: driver.interrupted(agent, r.sid), 5, 0.1)
        assert wait_for(lambda: busy(agent, r.sid) is False, 10, 0.03)
    finally:
        r.stop()


# ---- question and answer


def test_question_and_answer(agent, driver):
    """DR8, agy-permission-prompts D1, codex-cmd-output-questions D6: the agent-neutral question contract emits {"type": "question", "id",
    "questions"} with option labels, replays [q] on late subscribe, refuses unknown ids, and delivers the selected
    answer back to the agent."""
    needs(driver, "questions")
    r = runner(agent, driver)
    c = RunnerConn(runner_sock(agent, r.sid))
    try:
        ok(c.request({"op": "subscribe"}))
        driver.ask(agent, r.sid, "q1", QUESTIONS)
        q = c.wait_line(lambda line: line.get("type") == "question")
        assert q and q.get("type") == "question", q
        assert isinstance(q.get("id"), str) and q["id"], q
        qs = q.get("questions")
        assert isinstance(qs, list) and qs, q
        first_q = qs[0]
        assert isinstance(first_q.get("question"), str) and first_q["question"], first_q
        options = first_q.get("options")
        assert isinstance(options, list) and options, first_q
        first_label = options[0].get("label")
        assert isinstance(first_label, str) and first_label, first_q
        late = RunnerConn(runner_sock(agent, r.sid))
        try:
            assert ok(late.request({"op": "subscribe"})).get("questions") == [q]
        finally:
            late.close()
        refused = runner_request(agent, r.sid, {"op": "answer", "id": "q-none", "answers": {"x": "y"}})
        assert refused.get("ok") is False and refused.get("error"), refused
        answer_payload = {first_q["question"]: first_label}
        ok(runner_request(agent, r.sid, {"op": "answer", "id": q["id"], "answers": answer_payload}))
        seen = wait_for(lambda: driver.answer_seen(agent, r.sid), 10, 0.1)
        assert seen and seen.get("allowed") is True, seen
        if "answers" in seen:
            assert seen["answers"] == answer_payload, seen
        else:
            assert seen.get("option_id") == options[0].get("optionId"), seen
    finally:
        c.close()
        r.stop()


# ---- images


def upload(flotilla, sid, name, data):
    folder = flotilla.state / "uploads" / sid
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"20261116T120000Z-{name}"
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def test_image_lines_become_image_parts(agent, driver):
    """DR8 images (IM4): each [image: <path>] line of a send naming a file under state/uploads/ becomes an image part of
    the same user message, read from the file, and the line leaves the text."""
    needs(driver, "images")
    r = runner(agent, driver)
    try:
        red, blue = png((255, 0, 0)), png((0, 0, 255), 6)
        a, b = upload(agent, r.sid, "red.png", red), upload(agent, r.sid, "blue.png", blue)
        text = f"what is wrong in these?\n[image: {a}]\n[image: {b}]"
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u1", "text": text}))
        wait_for(lambda: driver.received(agent, r.sid), 10, 0.1)
        [message] = driver.received(agent, r.sid)
        texts, images = parts(message)
        assert images == [("image/png", red), ("image/png", blue)]
        assert "".join(texts).strip() == "what is wrong in these?" and "[image:" not in "".join(texts)
    finally:
        r.stop()


def test_image_line_outside_uploads_stays_text(agent, driver):
    """DR8 images (IM4): a [image: <path>] line naming a file outside state/uploads/ is not read: it stays in the text
    and no image part is added."""
    needs(driver, "images")
    r = runner(agent, driver)
    try:
        outside = agent.base / "secret.png"
        outside.write_bytes(png((9, 9, 9)))
        text = f"look\n[image: {outside}]"
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u1", "text": text}))
        wait_for(lambda: driver.received(agent, r.sid), 10, 0.1)
        [message] = driver.received(agent, r.sid)
        texts, images = parts(message)
        assert (images, f"[image: {outside}]" in "".join(texts)) == ([], True), message
    finally:
        r.stop()


# ---- peer


def test_peer(agent, driver):
    """DR8 peer: a peer message reaches the agent with its text, sender, kind and id; an alert (no sender) with its text
    and kind."""
    r = runner(agent, driver)
    try:
        ok(
            runner_request(
                agent, r.sid, {"op": "peer", "text": "can you review MR 4?", "meta": {"from": "lead", "kind": "ask", "id": "m12"}}
            )
        )
        ok(runner_request(agent, r.sid, {"op": "peer", "text": "lead stopped.", "meta": {"kind": "session"}}))
        wait_for(lambda: len(driver.received(agent, r.sid)) >= 2, 10, 0.1)
        got = ["".join(parts(m)[0]) for m in driver.received(agent, r.sid)]
        assert all(w in got[0] for w in ("can you review MR 4?", "lead", "ask", "m12")), got[0]
        assert all(w in got[1] for w in ("lead stopped.", "session")), got[1]
    finally:
        r.stop()


# ---- restart and resume


def test_restart_resumes_the_same_session(agent, driver):
    """DR8 restart and resume: restart (even during a turn) starts the agent again resuming the same session; the
    runner keeps answering on the same socket and a send after it reaches the agent."""
    r = runner(agent, driver)
    try:
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u1", "text": driver.hold("busy")}))
        wait_for(lambda: driver.received(agent, r.sid), 10, 0.1)
        ok(runner_request(agent, r.sid, {"op": "restart"}, timeout=30))
        assert wait_for(lambda: driver.starts(agent, r.sid) == ["new", "resume"], 15, 0.1), driver.starts(agent, r.sid)
        assert ok(runner_request(agent, r.sid, {"op": "status"}))["session_id"] == r.sid
        before = len(driver.received(agent, r.sid))
        ok(runner_request(agent, r.sid, {"op": "send", "id": "u2", "text": "after restart"}))
        wait_for(lambda: len(driver.received(agent, r.sid)) > before, 10, 0.1)
        assert driver.received(agent, r.sid)[-1] == "after restart"
    finally:
        r.stop()


def test_stop_then_resume_from_the_board(agent, driver):
    """DR8 restart and resume: a session stopped from the board and started again with flotilla resume resumes the same
    agent session."""
    start(agent)
    n, sid = sdk_new(agent, "--driver", driver.name)
    status, body = post(agent, f"/api/sessions/{n}/stop", timeout=60)
    assert status == 200, body
    assert agent.wait_session(n, {"running": False}, timeout=20)["running"] is False
    r = cli(agent, "resume", n, timeout=60)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert wait_for(lambda: driver.starts(agent, sid) == ["new", "resume"], 20, 0.03), driver.starts(agent, sid)
    assert agent.wait_session(n, {"running": True}, timeout=10)["running"] is True


# ---- capability flags


def test_board_carries_driver_and_capabilities(board_agent, driver):
    """DR1/DR4, compact D5: the board carries the exact driver capability flags and values."""
    agent = board_agent
    n, _ = sdk_new(agent, "--driver", driver.name)
    s = agent.wait_session(n, {"driver": driver.name}, timeout=10)
    assert s.get("driver") == driver.name, s
    caps = s.get("capabilities") or {}
    assert sorted(caps) == sorted(CAPABILITIES), caps
    assert caps == driver.capabilities


# ---- choosing a driver (DR4)


def unknown_driver_text(name):
    return f"unknown driver {name}; drivers: {', '.join((*DRIVERS, 'opencode'))}"


def test_new_with_driver_flag(board_agent, driver):
    """DR4: flotilla new --driver <name> starts a session with that driver."""
    agent = board_agent
    n, _ = sdk_new(agent, "--driver", driver.name)
    assert agent.wait_session(n, {"driver": driver.name}, timeout=10).get("driver") == driver.name


def test_new_with_unknown_driver_refused(board_agent, driver):
    """DR4: flotilla new --driver <unknown> exits 2 with unknown driver <name>; drivers: claude, and starts nothing."""
    agent = board_agent
    n = agent.name()
    r = cli(agent, "new", n, "--driver", "no-such")
    text = unknown_driver_text("no-such")
    assert (r.returncode, r.stderr.strip() in (text, f"refused: {text}")) == (2, True), (r.returncode, r.stderr)
    assert n not in agent.board()["sessions"]
    assert agent.runner_pid(n) is None


def test_api_row_with_unknown_driver_refused(board_agent, driver):
    """DR4: a POST /api/sessions row with an unknown driver is refused with unknown driver <name>; drivers: claude
    (409, or the row's refusal), and starts nothing; a row with the registered driver starts."""
    agent = board_agent
    bad, good = agent.name(), agent.name()
    status, body = post(
        agent, "/api/sessions", {"sessions": [{"name": bad, "driver": "no-such"}, {"name": good, "driver": driver.name}]}, timeout=60
    )
    text = unknown_driver_text("no-such")
    if status == 409:
        assert body == {"detail": text}, body
    else:
        assert status == 200, body
        rows = {r["name"]: r for r in body}
        assert (rows[bad]["ok"], rows[bad].get("detail"), rows[good]["ok"]) == (False, text, True), body
        assert agent.wait_session(good, {"driver": driver.name}, timeout=20).get("driver") == driver.name
    assert bad not in agent.board()["sessions"]
