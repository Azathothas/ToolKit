# SPDX-License-Identifier: 0BSD
import json

from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix_f import finish_batch, tool
from test_mcp_remote import call as remote_call
from test_mcp_remote import initialize
from test_mcp_remote import remote as remote
from test_qa_blind_fixes import _Out, write_catalog
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_a import pdf_text

from dot_bridge.agent_spec import worker_tool
from dot_bridge.mcp_stdio import run_stdio_server


def test_base64_attachment_copies_original_bytes(dispatcher, tmp_path):
    d, bundle = dispatcher
    fixtures = {
        "unicode.txt": "pear \u03c0\n".encode(),
        "crlf.txt": b"first\r\n\r\nlast\r\n",
        "no-eol.txt": b"last byte ",
        "empty.txt": b"",
        "page.pdf": pdf_text() + b"%\xff\n",
    }
    inputs = tmp_path / "in"
    inputs.mkdir()
    for name, raw in fixtures.items():
        (inputs / name).write_bytes(raw)
    bundle.asb.script = respond(
        "".join(f"=== FILE: {name} (base64) ===\n@input in/{name}\n=== END FILE ===\n" for name in fixtures)
    )
    call(d, "spawn", name="copy", prompt="copy inputs", files=[f"in/{name}" for name in fixtures])
    finish_batch(d, "copy")
    for name in fixtures:
        (inputs / name).write_bytes(b"changed after submission")
    result = call(d, "result", name="copy", extract_files=True, expected_files=list(fixtures), dest="out")
    assert len(result["written"]) == len(fixtures)
    assert {name: (tmp_path / "out" / name).read_bytes() for name in fixtures} == fixtures


def test_unattached_path_is_refused(dispatcher, tmp_path):
    d, bundle = dispatcher
    (tmp_path / "other.txt").write_bytes(b"on disk only")
    bundle.asb.script = respond("=== FILE: out.txt (base64) ===\n@input other.txt\n=== END FILE ===")
    call(d, "spawn", name="copy", prompt="copy", files=[dict(path="attached.txt", content="attached")])
    finish_batch(d, "copy")
    result = tool(d, "result", name="copy", extract_files=True)
    assert result["isError"]
    refusal = result["structuredContent"]
    assert refusal["error_code"] == "result_file_refused"
    assert "No saved attachment matches this path" in refusal["error"]
    assert not (tmp_path / "out.txt").exists()


WINDOW_CALLS = [
    ("capabilities", {}),
    ("spawn", dict(name="omitted", prompt="check")),
    ("spawn", dict(name="standard", prompt="check", context_window="default")),
    ("spawn", dict(name="capped", prompt="check", model="gpt-6.2-sol", effort="low")),
]


def check_window(caps, omitted, standard, capped):
    defaults = caps["defaults"]
    model = next(row for row in caps["models"] if row["model"] == defaults["model"])
    policy = defaults["context_window"]
    assert omitted["window_policy"] == policy["default"] == policy["omit"] == "max"
    assert omitted["resolved_context_window"] == model["dots_default_context_window"] == 872000
    assert standard["window_policy"] == policy["explicit_default"] == "standard"
    assert standard["resolved_context_window"] == model["context_window"] == 272000
    sol = next(row for row in caps["models"] if row["model"] == "gpt-6.2-sol")
    assert capped["resolved_context_window"] == sol["dots_default_context_window"] == 272000


def test_stdio_window(dispatcher, tmp_path):
    write_catalog(tmp_path / "home", CATALOG)
    stdout = _Out()
    replies = []

    def stdin():
        calls = [("initialize", {"clientInfo": {"name": "window-check", "version": "1"}})]
        calls.extend(("tools/call", dict(name=worker_tool(action), arguments=args)) for action, args in WINDOW_CALLS)
        for request_id, (method, params) in enumerate(calls, 1):
            yield json.dumps(dict(jsonrpc="2.0", id=request_id, method=method, params=params)) + "\n"
            reply = stdout.replies.get(timeout=15)
            assert reply["id"] == request_id
            if method == "tools/call":
                assert not reply["result"]["isError"]
                replies.append(reply["result"]["structuredContent"])

    assert run_stdio_server(dispatcher[0], stdin=stdin(), stdout=stdout) == 0
    check_window(*replies)


def test_http_window(remote, tmp_path):
    client, _, _ = remote
    write_catalog(tmp_path, CATALOG)
    client.headers["Mcp-Session-Id"] = initialize(client, "window-check")
    check_window(*(remote_call(client, action, **args) for action, args in WINDOW_CALLS))
