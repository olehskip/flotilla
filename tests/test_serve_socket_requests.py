"""serve's CLI socket (state/flotilla.sock: one JSON line in, one {"code", "message"} line out) answers requests it
cannot handle instead of dropping the connection, and keeps answering after them (coordinator ruling, no spec):

* an unknown op answers {"code": 2, "message": "unknown request '<op>'"};
* a line that is not JSON, or JSON without "op", answers {"code": 2, "message": "not a request"}.
"""

import json
import socket

import pytest
from conftest import warm_serve

pytestmark = warm_serve

NO_REPLY = "no reply (connection closed)"
TIMED_OUT = "no reply (timed out)"


def ask(flotilla, raw: bytes, timeout=5.0):
    """Send one raw line on state/flotilla.sock; return the parsed reply line, or why there was none."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(flotilla.sock))
        s.sendall(raw if raw.endswith(b"\n") else raw + b"\n")
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except (TimeoutError, socket.timeout):
            return TIMED_OUT
        except ConnectionResetError:
            return NO_REPLY
    line = buf.split(b"\n", 1)[0]
    if not line.strip():
        return NO_REPLY
    return json.loads(line)


def board_answers(flotilla):
    """{"op": "board"} still gets a code-0 reply with a text message."""
    reply = ask(flotilla, json.dumps({"op": "board"}).encode())
    assert isinstance(reply, dict), reply
    assert (reply.get("code"), isinstance(reply.get("message"), str)) == (0, True), reply


def test_board_request_answers(flotilla):
    """Baseline: {"op": "board"} answers code 0 on a fresh serve."""
    flotilla.start_server()
    board_answers(flotilla)


def test_unknown_op_answers_unknown_request(flotilla):
    """Unknown op: {"op": "no_such_op"} answers {"code": 2, "message": "unknown request 'no_such_op'"}."""
    flotilla.start_server()
    assert ask(flotilla, json.dumps({"op": "no_such_op"}).encode()) == {"code": 2, "message": "unknown request 'no_such_op'"}


def test_unknown_op_keeps_serve_answering(flotilla):
    """Unknown op: after {"op": "no_such_op"} serve still runs and {"op": "board"} still answers."""
    flotilla.start_server()
    ask(flotilla, json.dumps({"op": "no_such_op"}).encode())
    assert flotilla.server.poll() is None
    board_answers(flotilla)


@pytest.mark.parametrize("raw", [b"hello", b"{not json", b"\xff\xfe"], ids=["word", "broken-json", "not-utf8"])
def test_line_that_is_not_json_answers_not_a_request(flotilla, raw):
    """Not JSON: a line that does not parse answers {"code": 2, "message": "not a request"}; board still answers."""
    flotilla.start_server()
    assert ask(flotilla, raw) == {"code": 2, "message": "not a request"}
    board_answers(flotilla)


@pytest.mark.parametrize("raw", [b"[]", b"{}", b'{"name": "w1"}', b'"board"', b"42", b"null"],
                         ids=["list", "empty-object", "object-without-op", "string", "number", "null"])
def test_json_without_op_answers_not_a_request(flotilla, raw):
    """JSON without "op" (e.g. [] or {}): answers {"code": 2, "message": "not a request"}; board still answers."""
    flotilla.start_server()
    assert ask(flotilla, raw) == {"code": 2, "message": "not a request"}
    board_answers(flotilla)
