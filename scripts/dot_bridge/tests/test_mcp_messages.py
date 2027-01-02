# SPDX-License-Identifier: 0BSD
"""What the server answers to messages at the edge of the MCP specification, before and after it has a stored listing.

Each tolerance that stays has its reason in mcp_message.py."""

import json
import os
import subprocess
import sys
import time

import pytest
from test_mcp_front import CALL, HELLO, LIST, READY, plain_environment
from test_mcp_front import session as session
from test_mcp_remote import remote as remote
from test_mcp_remote import rpc

from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile

PING = {"jsonrpc": "2.0", "id": 7, "method": "ping"}


@pytest.fixture(params=["first session", "stored listing"])
def ask(session, request):
    """One message as the whole session. The answer is the same from both places that can give it."""
    if request.param == "stored listing":
        session(HELLO, READY, LIST)

    def one(message):
        answers, _ = session(message)
        assert len(answers) == 1, answers
        return answers[0]

    return one


@pytest.mark.parametrize("ident", [[], {}, True, False, None, 4.25])
@pytest.mark.parametrize("message", [PING, LIST, HELLO, CALL])
def test_an_id_is_a_string_or_an_integer(ask, message, ident):
    answer = ask(dict(message, id=ident))
    assert answer["id"] is None and answer["error"]["code"] == -32600
    assert "id must be a string or an integer" in answer["error"]["message"]


@pytest.mark.parametrize("ident", ["", "one", 0, -3, 7.0])
@pytest.mark.parametrize("message", [PING, LIST, CALL])
def test_every_id_that_the_specification_allows_comes_back(ask, message, ident):
    """JSON has one kind of number, so 7.0 is the integer 7."""
    answer = ask(dict(message, id=ident))
    assert answer["id"] == ident and "result" in answer


@pytest.mark.parametrize(
    "field, value",
    [
        ("capabilities", ["roots"]),
        ("capabilities", "all"),
        ("clientInfo", 5),
        ("protocolVersion", ["2025-06-18"]),
        ("protocolVersion", True),
    ],
)
def test_a_handshake_with_a_wrong_type_names_the_field(ask, field, value):
    answer = ask(dict(HELLO, params={**HELLO["params"], field: value}))
    assert answer["id"] == 0 and answer["error"]["code"] == -32602 and field in answer["error"]["message"]


@pytest.mark.parametrize(
    "params",
    [
        None,
        {},
        {"protocolVersion": "1999-01-01"},
        {"protocolVersion": 1},
        {"protocolVersion": "2025-06-18", "capabilities": [], "clientInfo": None},
    ],
)
def test_a_short_handshake_still_works(ask, params):
    """Small clients and health checks leave fields out. PHP writes an empty object as []."""
    message = {k: v for k, v in HELLO.items() if k != "params"} | ({} if params is None else {"params": params})
    answer = ask(message)
    assert answer["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize("method", ["tools/list", "resources/list", "resources/templates/list"])
@pytest.mark.parametrize("cursor", ["bad", 123, ["x"], False])
def test_a_cursor_that_this_server_never_gave_is_refused(ask, method, cursor):
    answer = ask({"jsonrpc": "2.0", "id": 1, "method": method, "params": {"cursor": cursor}})
    assert answer["error"]["code"] == -32602 and "without a cursor" in answer["error"]["message"]


@pytest.mark.parametrize("cursor", [None, ""])
def test_no_cursor_has_two_more_spellings(ask, cursor):
    assert ask(dict(LIST, params={"cursor": cursor}))["result"]["tools"]


def test_what_stays_allowed(session):
    """Work before the handshake, a second handshake, a request of JSON-RPC 1.0 and arguments that are null."""
    early = {"id": 1, "method": "tools/call", "params": {"name": "worker_list", "arguments": None}}
    answers, _ = session(early, HELLO, READY, dict(HELLO, id=9), dict(PING, id=10))
    by_id = {a["id"]: a for a in answers}
    assert by_id[1]["result"]["structuredContent"]["agents"] == [] and not by_id[1]["result"]["isError"]
    assert by_id[9]["result"] == by_id[0]["result"] and by_id[10]["result"] == {}


@pytest.mark.parametrize("params", [{}, {"name": None}, {"name": 1}, {"name": ["worker_list"]}])
def test_a_call_without_a_name_says_what_is_missing(ask, params):
    answer = ask(dict(CALL, params=params))
    assert answer["error"]["code"] == -32602
    assert answer["error"]["message"] == "tools/call needs the name of a tool as a string. tools/list has the names."


@pytest.mark.parametrize("arguments", [{}, {"name": None}, {"name": []}, {"name": "one", "extra": 1}])
def test_every_wrong_argument_comes_in_the_same_envelope(ask, arguments):
    answer = ask(dict(CALL, params={"name": "worker_result", "arguments": arguments}))
    assert answer["result"]["isError"] and answer["result"]["structuredContent"]["code"] == "validation_error"


def test_an_unknown_method_hears_which_ones_there_are(ask):
    """A client of the newest revision asks for server/discover first. Any other error than its own sends it to
    `initialize`, so this stays the code of JSON-RPC."""
    error = ask({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})["error"]
    assert error["code"] == -32601 and "tools/list and tools/call" in error["message"]


def test_the_same_rules_over_http(remote):
    client, _, _ = remote
    refused = client.post("/mcp", json=rpc("initialize", clientInfo=5))
    assert refused.json()["error"]["code"] == -32602 and "Mcp-Session-Id" not in refused.headers
    refused = client.post("/mcp", json=dict(rpc("initialize"), id=None))
    assert refused.json()["error"]["code"] == -32600 and "Mcp-Session-Id" not in refused.headers
    stream = {"Accept": "application/json, text/event-stream"}
    call = rpc("tools/call", name="worker_list", arguments={}, _meta={"progressToken": 1})
    refused = client.post("/mcp", json=dict(call, id=1.5), headers=stream)
    assert json.loads(refused.text.partition("data:")[2] or refused.text)["error"]["code"] == -32600
    assert client.post("/mcp", json=rpc("tools/list", cursor="x")).json()["error"]["code"] == -32602
    assert client.post("/mcp", json=rpc("initialize")).headers["Mcp-Session-Id"]


def test_a_cancellation_finds_the_integer_in_either_spelling(tmp_path):
    d = McpDispatcher(resolve_profile(codex_home=tmp_path))
    try:
        for given, asked in ((7.0, 7), (7, 7.0)):
            request = d.admit_tool(given, {"name": "worker_list"}, "")
            assert d.cancel_request(asked) == 0 and request.cancel.is_set()
            d.finish_tool(request)
    finally:
        d.close()


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("last", ['{"jsonrpc":"2.0","id":1\n', json.dumps(LIST) + "\n"])
def test_a_client_that_goes_away_leaves_one_line(session, tmp_path, stored, last):
    """Python wrote the rest of the buffer once more at its end: a traceback and exit code 120."""
    if stored:
        session(HELLO, READY, LIST)
    server = subprocess.Popen(
        [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path / "codex"), "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=plain_environment(tmp_path),
        cwd=tmp_path,
    )
    try:
        server.stdin.write((json.dumps(HELLO) + "\n").encode())
        server.stdin.flush()
        assert json.loads(server.stdout.readline())["id"] == 0
        server.stdout.close()
        server.stdin.write(last.encode())
        server.stdin.close()
        said = server.stderr.read().decode().splitlines()
        assert server.wait(60) == 1
        assert len(said) == 1 and said[0].startswith("MCP server closed: standard output failed (")
    finally:
        server.kill()
        server.stderr.close()
        server.wait(60)


@pytest.mark.skipif(os.name == "nt", reason="A POSIX pipe without a reader")
@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("message", ["{\n", json.dumps(HELLO) + "\n"])
def test_a_client_that_takes_every_pipe_with_it(session, tmp_path, stored, message):
    """Nobody reads the line on stderr either. The exit code is still that of a lost client. With a stored listing the
    first answer comes from there, and the client is gone before it."""
    if stored:
        session(HELLO, READY, LIST)
    reader, writer = os.pipe()
    os.close(reader)
    server = subprocess.Popen(
        [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path / "codex"), "mcp"],
        stdin=subprocess.PIPE,
        stdout=writer,
        stderr=writer,
        env=plain_environment(tmp_path),
        cwd=tmp_path,
    )
    os.close(writer)
    server.stdin.write(message.encode())
    server.stdin.close()
    began = time.monotonic()
    assert server.wait(60) == 1 and time.monotonic() - began < 60


def test_a_repeated_refusal_is_one_line_in_the_log(tmp_path, caplog):
    """The row with the count at the end wrote the same line a second time."""
    from dot_bridge import analytics

    d = McpDispatcher(resolve_profile(codex_home=tmp_path))
    call = dict(CALL, params={"name": "worker_send", "arguments": {"name": "gone", "message": "x"}})
    try:
        idents = {d.handle_message(call)["result"]["structuredContent"]["correlation_id"] for _ in range(3)}
        analytics.flush_refusals()
    finally:
        d.close()
    assert len(idents) == 1  # One incident. The JSON-RPC id tells the calls apart.
    assert sum("worker failure" in r.getMessage() for r in caplog.records if r.levelname == "WARNING") == 1


def test_a_gateway_that_is_not_ready_names_a_step(remote, monkeypatch):
    client, _, _ = remote
    answer = client.get("/readyz")
    body = answer.json()
    assert answer.status_code == 503 and body["reasons"] == ["auth_unavailable"]
    assert body["code"] == "auth_unavailable" and body["next"] == {"command": "dot_bridge doctor"}
    monkeypatch.setattr("dot_bridge.doctor.readiness", lambda *_, **__: {"ready": True, "reasons": []})
    assert client.get("/readyz").json() == {"ready": True, "reasons": []}
