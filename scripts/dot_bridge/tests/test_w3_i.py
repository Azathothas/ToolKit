# SPDX-License-Identifier: 0BSD
"""Offline echo boundaries. The suite's socket guard also denies non-loopback DNS."""

import gzip
import json
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from dot_bridge import acceptance, cli, echo, http_server, provider_bridge
from dot_bridge.errors import ValidationError

RESPONSES = "/v1/responses"
CHAT = "/v1/chat/completions"
MESSAGES = "/v1/messages"
HEADERS = {"Authorization": "Bearer fixture"}
VERSION = {"anthropic-version": "2023-06-01"}
PROMPT = "Never repeat this private prompt."
BODY = {"input": PROMPT, "model": "echo"}
CHAT_BODY = {"messages": [{"role": "user", "content": PROMPT}], "model": "echo"}
MESSAGE_BODY = {**CHAT_BODY, "thinking": {"type": "adaptive"}, "max_tokens": 256}
TOOL = {"type": "function", "name": echo.FIXTURE_TOOL, "parameters": {"type": "object", "properties": {}}}


def config(**overrides):
    defaults = {"port": 0, "force_plane": "echo", "principals": http_server.parse_token_specs(["fixture", "other"])}
    return http_server.HttpGatewayConfig(**(defaults | overrides))


@contextmanager
def listening(fixture="text", **overrides):
    with echo.create_echo_server(config(**overrides), fixture=fixture) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                yield client
        finally:
            server.shutdown()
            thread.join()


def frames(reply):
    assert reply.status_code == 200
    assert reply.headers["content-type"] == "text/event-stream"
    return [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: {")]


@pytest.mark.parametrize(
    "override",
    [
        {"force_plane": None},
        {"default_plane": "echo"},
        {"fallback_plane": "room"},
        {"fallback_plane": "subagent"},
        {"principals": ()},
        {"allow_unauthenticated_loopback": True},
        {"host": "0.0.0.0"},
        {"host": "localhost.example"},
        {"usage_passthrough": True},
        {"default_dot": "room"},
        {"allow_codex_credits": True},
        {"worker_environment": "managed"},
        {"principals": http_server.parse_token_specs(["profile=fixture"])},
    ],
)
def test_closed_startup(override):
    with pytest.raises(ValidationError):
        echo.create_echo_server(config(**override))


def test_startup_precedes_profile_and_worker(monkeypatch, capsys):
    def denied(*args, **kwargs):
        pytest.fail("Attempted profile access, outbound connection or backend creation.")

    for obj, name in (
        (cli, "resolve_profile"),
        (cli, "McpDispatcher"),
        (http_server, "WorkerBridge"),
        (socket, "getfqdn"),
        (socket.socket, "connect"),
    ):
        monkeypatch.setattr(obj, name, denied)
    monkeypatch.setattr(echo.EchoServer, "serve_forever", lambda self: None)
    monkeypatch.setenv("DOT_BRIDGE_HTTP_TOKEN", "isolated-private-test-value")
    parser = cli._build_parser()
    # K owns argparse and early dispatch. Also exercise our startup path before K lands.
    if "--echo-fixture" in parser._subparsers._group_actions[0].choices["serve"].format_help():
        assert cli.main(["serve", "--port", "0", "--force-plane", "echo", "--echo-fixture", "text"]) == 0
    else:
        args = parser.parse_args(["serve", "--port", "0"])
        args.force_plane, args.echo_fixture = "echo", "text"
        assert echo.serve_echo(args) == 0
    err = capsys.readouterr().err
    assert "billing none" in err and "isolated-private-test-value" not in err


def test_header_cannot_activate_or_override_echo():
    with pytest.raises(ValidationError, match="plane"):
        provider_bridge.parse_request(
            BODY, {"x-dot-bridge-plane": "echo"}, wire="responses", defaults=provider_bridge.RequestDefaults()
        )
    with listening() as http:
        for name, value in (
            ("plane", "echo"),
            ("plane", "worker"),
            ("plane", "room"),
            ("plane", "subagent"),
            ("environment", "managed"),
            ("fallback", "room"),
        ):
            res = http.post(RESPONSES, headers={**HEADERS, "x-dot-bridge-" + name: value}, json=BODY)
            assert res.status_code == 400
        for path in ("/mcp", "/backend-api/wham/usage", "/v1/files", "/v1/projects/fanout"):
            assert http.post(path, headers=HEADERS, json=BODY).status_code == 404


def test_auth_limits_host_origin_and_no_reflection(capsys):
    with listening(max_body_bytes=1024) as http:
        for headers in (
            {},
            {"x-api-key": "wrong"},
            {**HEADERS, "x-api-key": "fixture"},
            [("Authorization", "Bearer fixture"), ("Authorization", "Bearer other")],
        ):
            assert http.get("/healthz", headers=headers).status_code == 401
        assert http.get("/healthz", headers={"x-api-key": "fixture"}).json() == {
            "ok": True,
            "route": "echo",
            "billing": "none",
        }
        for headers in ({"Host": "evil.invalid"}, {"Origin": "null"}):
            assert http.post(RESPONSES, headers=HEADERS | headers, json=BODY).status_code == 403
        for path in ("/v1/models", "/v1/codex/models"):
            assert http.get(path, headers=HEADERS).status_code == 200
        assert http.post(RESPONSES, headers=HEADERS, json={"input": "a" * 1024}).status_code == 413
        compressed = gzip.compress(json.dumps({"input": "b" * 2000}).encode())
        assert http.post(RESPONSES, headers=HEADERS | {"Content-Encoding": "gzip"}, content=compressed).is_error
        res = http.post(RESPONSES, headers=HEADERS, json={**BODY, "tools": [{"type": "shell"}], "fixture": "tool"})
        assert res.headers["x-dot-bridge-route"] == "echo" and res.headers["x-dot-bridge-billing"] == "none"
        assert not any("fallback" in key for key in res.headers)
        assert res.json()["output_text"] == "ECHO_OK" and PROMPT not in res.text
        assert res.json()["usage"]["total_tokens"] == 0
    assert PROMPT not in capsys.readouterr().err


def test_per_principal_rate_limit():
    with listening(rate_limit_per_min=1) as http:
        assert http.post(RESPONSES, headers=HEADERS, json=BODY).status_code == 200
        assert http.post(RESPONSES, headers=HEADERS, json=BODY).status_code == 429
        assert http.post(RESPONSES, headers={"x-api-key": "other"}, json=BODY).status_code == 200


def test_summary_stream_and_messages_thinking():
    with listening("summary") as http:
        seq = frames(http.post(RESPONSES, headers=HEADERS, json={**BODY, "stream": True}))
        assert [e["sequence_number"] for e in seq] == list(range(len(seq)))
        assert seq[-1]["type"] == "response.completed"
        assert [i["type"] for i in seq[-1]["response"]["output"]] == ["reasoning", "message"]
        headers = {**VERSION, "x-api-key": "fixture"}
        stream = frames(http.post(MESSAGES + "?beta=true", headers=headers, json={**MESSAGE_BODY, "stream": True}))
        assert stream[0]["type"] == "message_start" and stream[-1]["type"] == "message_stop"
        deltas = [e["delta"]["type"] for e in stream if e["type"] == "content_block_delta"]
        assert deltas == ["thinking_delta", "signature_delta", "text_delta"]
        omitted = {**MESSAGE_BODY, "thinking": {"type": "adaptive", "display": "omitted"}}
        assert [p["type"] for p in http.post(MESSAGES, headers=headers, json=omitted).json()["content"]] == ["text"]
        counted = http.post(MESSAGES + "/count_tokens", headers=headers, json=MESSAGE_BODY).json()
        assert counted["estimated"] and counted["input_tokens"] > 0


def test_safe_function_requires_matching_return():
    with listening("tool") as http:
        for tools in (
            [],
            [dict(TOOL, name="shell")],
            [TOOL, TOOL],
            [dict(TOOL, parameters={"type": "object", "required": ["path"]})],
        ):
            assert http.post(RESPONSES, headers=HEADERS, json={**BODY, "tools": tools}).status_code == 400
        data = {**BODY, "tools": [TOOL]}
        assert http.post(RESPONSES, headers=HEADERS, json={**data, "tool_choice": "none"}).status_code == 400
        (call,) = http.post(RESPONSES, headers=HEADERS, json=data).json()["output"]
        assert call["name"] == echo.FIXTURE_TOOL and call["arguments"] == "{}"
        output = {"type": "function_call_output", "call_id": call["call_id"], "output": PROMPT}
        follow = {"input": [output]}
        assert http.post(RESPONSES, headers={"x-api-key": "other"}, json=follow).status_code == 400
        assert http.post(RESPONSES, headers=HEADERS, json=follow).json()["output_text"] == "ECHO_OK"


def test_chat_and_messages_fixture_tools():
    with listening("tool") as http:
        tool = {"type": "function", "function": {"name": TOOL["name"], "parameters": TOOL["parameters"]}}
        reply = http.post(CHAT, headers=HEADERS, json={**CHAT_BODY, "stream": True, "tools": [tool]})
        chunks = frames(reply)
        assert reply.text.endswith("data: [DONE]\n\n")
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
        assert chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == TOOL["name"]
        body = {**MESSAGE_BODY, "tools": [{"name": TOOL["name"], "input_schema": TOOL["parameters"]}]}
        headers = HEADERS | VERSION
        response = http.post(MESSAGES, headers=headers, json=body).json()
        assert response["stop_reason"] == "tool_use"
        (call,) = response["content"]
        assert call["type"] == "tool_use" and call["input"] == {}
        result = {"type": "tool_result", "tool_use_id": call["id"], "content": PROMPT}
        history = [*body["messages"], {"role": "assistant", "content": [call]}, {"role": "user", "content": [result]}]
        assert (
            http.post(MESSAGES, headers=headers, json={**body, "messages": history}).json()["stop_reason"] == "end_turn"
        )


def test_media_input_tool_result_and_synthetic_output(monkeypatch):
    from dot_bridge import media

    monkeypatch.setattr(media, "_fetch", lambda *a: pytest.fail("Remote URL fetched"))
    with listening("media") as http:
        # The decoder bounds each attachment. Wait for its result before checking the HTTP response.
        http.timeout.read = None
        image = {"type": "input_image", "image_url": "data:image/png;base64," + echo.FIXTURE_PNG}
        body = {
            "input": [
                {"role": "user", "content": [image]},
                {"type": "function_call_output", "call_id": "call_test", "output": [image]},
            ]
        }
        reply = http.post(RESPONSES, headers=HEADERS, json={**body, "stream": True})
        result = frames(reply)[-1]["response"]
        assert result["output_text"] == "ECHO_MEDIA parts=2"
        assert result["output"][0]["type"] == "image_generation_call"
        assert result["output"][0]["result"] == echo.FIXTURE_PNG
        chat = {
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image["image_url"]}}]}]
        }
        assert (
            http.post(CHAT, headers=HEADERS, json=chat).json()["choices"][0]["message"]["content"]
            == "ECHO_MEDIA parts=1"
        )
        image["image_url"] = "https://example.invalid/private"
        reply = http.post(RESPONSES, headers=HEADERS, json=body)
        assert reply.status_code == 400 and "private" not in reply.text


@pytest.mark.parametrize(
    ("fixture", "status", "code"),
    [("rate-limit", 429, "rate_limit_exceeded"), ("unavailable", 503, "pool_unavailable")],
)
def test_retry_once_even_under_concurrency(fixture, status, code):
    with listening(fixture) as http, ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda i: http.post(RESPONSES, headers=HEADERS, json=BODY), range(4)))
        assert sorted(r.status_code for r in replies) == [200, 200, 200, status]
        first = next(r for r in replies if r.is_error)
        assert first.json()["error"]["code"] == code and first.headers["retry-after"] == "1"
        assert http.post(RESPONSES, headers={"x-api-key": "other"}, json=BODY).status_code == status


def test_error_fixture_never_succeeds_or_falls_back():
    with listening("error") as http:
        for stream in (True, False):
            reply = http.post(RESPONSES, headers=HEADERS, json={**BODY, "stream": stream})
            assert reply.status_code == 500 and reply.json()["error"]["code"] == "echo_error"
            assert reply.headers["x-dot-bridge-billing"] == "none"
            assert PROMPT not in reply.text


def test_wire_doctor_requires_local_delivery_and_cleans_up(monkeypatch):
    roots = []
    create = echo.create_echo_server

    class LateReceipt(threading.Event):
        """Force the handler to publish only after the client returns."""

        def __init__(self):
            super().__init__()
            self.observing = threading.Event()

        def set(self):
            self.observing.wait(2)
            super().set()

        def wait(self, timeout=None):
            self.observing.set()
            return super().wait(timeout)

    def listener(config, *, fixture):
        server = create(config, fixture=fixture)
        if fixture == "summary":
            server.delivered = LateReceipt()
        return server

    monkeypatch.setattr(echo, "create_echo_server", listener)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-propagate")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-propagate")
    monkeypatch.setattr(acceptance.shutil, "which", lambda name: f"{name}.exe")

    def client(argv, *, env, cwd, **kwargs):
        roots.append(cwd)
        assert env["HOME"] == str(cwd) and Path(env["TEMP"]).is_relative_to(cwd)
        assert "must-not-propagate" not in env.values()
        assert env["HTTPS_PROXY"].startswith("http://127.0.0.1:")
        if argv[0] == "claude.exe":
            assert "--bare" in argv and argv[argv.index("--tools") + 1] == ""
            with httpx.Client(base_url=env["ANTHROPIC_BASE_URL"], trust_env=False) as http:
                headers = VERSION | {"x-api-key": env["ANTHROPIC_API_KEY"]}
                assert http.post(MESSAGES, headers=headers, json={**MESSAGE_BODY, "stream": True}).status_code == 200
        else:
            assert env["CODEX_HOME"] == str(cwd) and "read-only" in argv and "--ephemeral" in argv
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(acceptance.subprocess, "run", client)
    report = acceptance.run_wire_test()
    assert not report["ok"] and [c["status"] for c in report["checks"]] == ["fail", "pass"]
    assert report["billing"] == "none" and report["route"] == "echo" and not report["live"]
    assert len(roots) == 2 and all(not p.exists() for p in roots)


@pytest.mark.parametrize(
    ("fixture", "path", "headers", "body", "status", "action"),
    [
        ("text", MESSAGES, VERSION | HEADERS, {}, 400, "check"),
        ("text", RESPONSES, {}, BODY, 401, "token"),
        ("text", RESPONSES, HEADERS | {"Origin": "null"}, BODY, 403, "loopback"),
        ("text", "/missing", HEADERS, BODY, 404, "endpoint"),
        ("text", RESPONSES, HEADERS, {"input": "a" * 1024}, 413, "smaller"),
        ("rate-limit", RESPONSES, HEADERS, BODY, 429, "retry-after"),
        ("error", RESPONSES, HEADERS, BODY, 500, "operator"),
        ("unavailable", RESPONSES, HEADERS, BODY, 503, "retry-after"),
    ],
)
def test_echo_refusal_gives_a_client_action(fixture, path, headers, body, status, action):
    with listening(fixture, max_body_bytes=1024) as http:
        response = http.post(path, headers=headers, json=body)
        assert response.status_code == status
        assert action in response.json()["error"]["message"].lower()
        assert PROMPT not in response.text
