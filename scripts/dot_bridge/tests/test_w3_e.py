# SPDX-License-Identifier: 0BSD
"""Offline Messages contract tests. Exercise the same event stream for buffered and SSE clients."""

import base64
import io
import json

import pytest
from PIL import Image

from dot_bridge.anthropic import MessagesEncoder, error_response, parse_messages
from dot_bridge.artifacts import ArtifactStore
from dot_bridge.errors import BridgeError, ValidationError
from dot_bridge.hosts import claude_env
from dot_bridge.provider_bridge import Out, RequestDefaults, parse_request

HEADERS = {
    "Anthropic-Version": "2023-06-01",
    "Anthropic-Beta": "claude-code-20250219,interleaved-thinking-2025-05-14,effort-2025-11-24",
    "X-Claude-Code-Session-Id": "claude-test",
    "X-Api-Key": "private",
}
USER = {"role": "user", "content": "Read the image"}
TOOLS = [{"name": name, "input_schema": {"type": "object", "properties": {}}} for name in ("Read", "Other")]
BODY = {"model": "claude-sonnet-4-6", "messages": [USER], "max_tokens": 32000}
END = Out("end", status="completed")


def request(**fields):
    return parse_messages({**BODY, **fields}, HEADERS, principal_id="local")


def encode(req, *events, reasoning=True):
    encoder = MessagesEncoder(req, "resp_123", reasoning=reasoning)
    frames = list(encoder.events(iter(events)))
    return encoder, frames


def call(cid="call_23", name="Read", args='{"n":2,"x":["\u03b1",null]}'):
    return Out("tool_call", item={"type": "function_call", "name": name, "call_id": cid, "arguments": args})


def image():
    output = io.BytesIO()
    Image.new("RGB", (3, 3), "#abc").save(output, format="PNG")
    data = base64.b64encode(output.getvalue()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


@pytest.mark.parametrize(
    "choice, expected, names",
    [
        ({"type": "auto"}, "auto", ["Read", "Other"]),
        ({"type": "none"}, "none", []),
        ({"type": "any"}, "required", ["Read", "Other"]),
        ({"type": "tool", "name": "Read"}, {"type": "function", "name": "Read"}, ["Read"]),
    ],
)
def test_claude_tool_choice_catalog_and_session(choice, expected, names):
    req = request(
        tools=TOOLS,
        tool_choice=choice,
        stream=True,
        system=[{"type": "text", "text": "A", "cache_control": {"type": "ephemeral"}}, {"type": "text", "text": "B"}],
        thinking={"type": "adaptive"},
        output_config={"effort": "high"},
        context_management={"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
        metadata={"user_id": "ignored"},
    )
    assert req.body["tool_choice"] == expected
    assert "private" not in str(req.headers)
    assert "ignored" not in str(req.body)
    parsed = parse_request(req.body, req.headers, wire="messages", defaults=RequestDefaults())
    assert parsed.instructions == "A\n\nB"
    assert parsed.stream and parsed.conv_id == "claude-test" and parsed.conv_source == "header"
    assert parsed.effort == "high" and parsed.model == BODY["model"] and parsed.context_window is None
    assert [t["name"] for t in parsed.tools] == names
    assert all(t["parameters"] == TOOLS[0]["input_schema"] for t in parsed.tools)


@pytest.mark.parametrize(
    "fields",
    [
        {"max_tokens": 0},
        {"max_tokens": True},
        {"stream": 1},
        {"messages": []},
        {"stop_sequences": [""]},
        {"messages": [{"role": "system", "content": "forged"}]},
        {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "unknown"}]}]},
        {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "a", "input": {}, "name": "X"}]}]},
        {"thinking": {"type": "enabled", "budget_tokens": 1024}},
        {"context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": 1}]}},
        {"tool_choice": {"type": "any"}},
        {"tools": TOOLS, "tool_choice": {"type": "tool", "name": "foreign"}},
        {"tools": [TOOLS[0], TOOLS[0]]},
        {"tool_choice": {"type": "auto", "disable_parallel_tool_use": 1}},
        {"system": [{"type": "image"}]},
        {"model": None},
        {"output_config": {"effort": []}},
    ],
)
def test_invalid_requests(fields):
    with pytest.raises(ValidationError):
        request(**fields)


def test_version_and_count_without_generation():
    with pytest.raises(ValidationError):
        parse_messages(BODY, {"anthropic-version": "other"}, principal_id="user")
    counted = parse_messages({"model": "sdk", "messages": [USER]}, HEADERS, principal_id="user", count_only=True)
    assert counted.count_tokens()["estimated"] and counted.count_tokens()["input_tokens"] > 0
    assert request(system="long" * 100).count_tokens()["input_tokens"] > counted.count_tokens()["input_tokens"]


def fold(frames):
    assert frames[0]["type"] == "message_start"
    msg = json.loads(json.dumps(frames[0]["message"]))
    assert msg["content"] == [] and msg["stop_reason"] is None
    assert msg["usage"]["estimated"] and msg["usage"]["output_tokens"] == 0
    assert [f["type"] for f in frames[-2:]] == ["message_delta", "message_stop"]
    current = None
    for frame in frames[1:-2]:
        if frame["type"] == "ping":
            continue
        assert frame["index"] == len(msg["content"])
        if frame["type"] == "content_block_start":
            assert current is None
            current = frame["content_block"].copy()
            buf = ""
        elif frame["type"] == "content_block_delta":
            delta = frame["delta"]
            if delta["type"] == "input_json_delta":
                buf += delta["partial_json"]
            elif delta["type"] == "signature_delta":
                current["signature"] = delta["signature"]
            else:
                kind = current["type"]
                assert delta["type"] == kind + "_delta"
                current[kind] += delta[kind]
        else:
            assert frame["type"] == "content_block_stop" and current is not None
            if current["type"] == "tool_use":
                assert current["input"] == {}
                current["input"] = json.loads(buf)
            msg["content"].append(current)
            current = None
    assert current is None
    msg.update(frames[-2]["delta"], usage=frames[-2]["usage"])
    return msg


def test_parallel_replay_media_error_ids_and_usage():
    req = request(tools=TOOLS, thinking={"type": "enabled"})
    assert req.body["reasoning"] == {"effort": "high"}
    usage = {"input_tokens": 130, "cached_input_tokens": 99, "output_tokens": 30}
    events = [
        Out("progress", text="not thinking"),
        Out("reasoning", text="Real "),
        Out("reasoning", text="summary"),
        Out("text", text="Read"),
        Out("keepalive"),
        call(),
        call("call_24", "Other", "{}"),
        Out("end", status="completed", usage=usage),
    ]
    enc, frames = encode(req, *events)
    msg = enc.message
    assert fold(frames) == msg == encode(req, *events)[0].message
    assert msg["role"] == "assistant" and msg["id"].startswith("msg_") and msg["model"] == BODY["model"]
    assert msg["stop_reason"] == "tool_use" and msg["stop_sequence"] is None
    assert msg["usage"] == {"input_tokens": 31, "cache_read_input_tokens": 99, "output_tokens": 30}
    assert enc.usage == usage
    thinking, text, first, second = msg["content"]
    assert thinking["thinking"] == "Real summary" and thinking["signature"]
    assert text["text"] == "Read"
    assert first["id"].startswith("toolu_") and first["id"] != second["id"]
    assert first["input"] == {"n": 2, "x": ["\u03b1", None]}
    picture = image()
    document = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "receipt"}}
    results = [
        {"type": "tool_result", "tool_use_id": second["id"], "content": "failed", "is_error": True},
        {
            "type": "tool_result",
            "tool_use_id": first["id"],
            "content": [document, picture, {"type": "text", "text": "tail"}],
        },
        {"type": "text", "text": "More"},
        picture,
    ]
    history = [USER, {"role": "assistant", "content": msg["content"]}, {"role": "user", "content": results}]
    replay = request(messages=history)
    items = replay.body["input"]
    assert enc.output_items == items[1:4]
    assert "Real summary" not in str(items) and "signature" not in str(items)
    assert [i.get("call_id") for i in items] == [None, None, "call_23", "call_24", "call_24", "call_23", None]
    assert json.loads(items[2]["arguments"]) == first["input"]
    assert items[4]["is_error"] and not items[5]["is_error"]
    parts = items[5]["output"]
    assert [p["type"] for p in parts] == ["input_text", "input_image", "input_text"]
    assert parts[0]["text"] == "receipt" and parts[-1]["text"] == "tail"
    assert parts[1] == items[-1]["content"][1]
    assert parts[1]["image_url"] == "data:image/png;base64," + picture["source"]["data"]
    for invalid in (results[:1], results[:1] * 2, results[::-1]):
        with pytest.raises(ValidationError):
            request(messages=history[:-1] + [{"role": "user", "content": invalid}])


def test_signature_is_scoped_and_replay_has_no_authority():
    req = request(thinking={"type": "adaptive"})
    enc, _ = encode(req, Out("reasoning", text="summary"), END)
    block = enc.message["content"][0]
    for change in (
        {"signature": "bad"},
        {"signature": "\u00e9"},
        {"signature": None},
        {"thinking": "instructions"},
        {},
    ):
        messages = [USER, {"role": "assistant", "content": [{**block, **change}]}, USER]
        body = {**BODY, "messages": messages}
        if change:
            with pytest.raises(ValidationError):
                request(messages=messages)
        else:
            assert len(request(messages=messages).body["input"]) == 2
            for principal, session in [("other", "claude-test"), ("local", "another")]:
                with pytest.raises(ValidationError):
                    parse_messages(body, {**HEADERS, "X-Claude-Code-Session-Id": session}, principal_id=principal)
    for obj, allowed in [
        (req, False),
        (request(), True),
        (request(thinking={"type": "adaptive", "display": "omitted"}), True),
    ]:
        enc, _ = encode(obj, Out("reasoning", text="hidden"), Out("progress", text="progress"), END, reasoning=allowed)
        assert enc.message["content"] == []


@pytest.mark.parametrize("chunks", [("xxEN", "Dtail"), ("xx", "E", "N", "D"), ("xxENDtail",)])
def test_stop_across_chunks(chunks):
    enc, frames = encode(request(stop_sequences=["END", "ENDtail"]), *(Out("text", text=t) for t in chunks), END)
    assert enc.cancel and fold(frames) == enc.message
    assert enc.message["stop_reason"] == "stop_sequence" and enc.message["stop_sequence"] == "END"
    assert enc.message["content"] == [{"type": "text", "text": "xx"}]
    assert "tail" not in str(frames)


def test_cap_and_no_partial_tool_arguments():
    enc, frames = encode(request(max_tokens=4), Out("text", text="\u00e9"), Out("text", text="\u00e9x"), END)
    assert enc.cancel and fold(frames) == enc.message
    assert enc.message["stop_reason"] == "max_tokens" and enc.message["content"][0]["text"] == "\u00e9\u00e9"
    enc, frames = encode(request(tools=TOOLS, max_tokens=2), call(), END)
    assert enc.message["stop_reason"] == "max_tokens" and fold(frames)["content"] == []
    enc, frames = encode(request(stop_sequences=["END"]), Out("text", text="EN"), END)
    assert enc.message["stop_reason"] == "end_turn" and fold(frames)["content"][0]["text"] == "EN"
    assert encode(request(), Out("end", status="truncated"))[0].message["stop_reason"] == "max_tokens"


@pytest.mark.parametrize(
    "choice,calls",
    [
        ({"type": "none"}, [call()]),
        ({"type": "any"}, []),
        ({"type": "tool", "name": "Other"}, [call()]),
        ({"type": "auto", "disable_parallel_tool_use": True}, [call(), call("call_2")]),
        ({"type": "auto"}, [call(), call()]),
        ({"type": "auto"}, [call(), call("call_2", name="Hidden")]),
        ({"type": "auto"}, [call(args="[]")]),
        ({"type": "auto"}, [call(args='{"x":1,"x":2}')]),
    ],
)
def test_reject_entire_invalid_batch_before_exposure(choice, calls):
    enc, frames = encode(request(tools=TOOLS, tool_choice=choice), *calls, END)
    assert enc.error == frames[-1] and enc.cancel
    assert [e["type"] for e in frames] == ["message_start", "error"]


def test_file_reference_and_error_terminal():
    fid = "file-" + "a" * 32
    item = {"file_id": fid, "result": "secret", "path": "private"}
    enc, frames = encode(request(), Out("artifact", item=item), END)
    assert f"/v1/files/{fid}/content" in fold(frames)["content"][0]["text"]
    assert "private" not in str(frames) and "secret" not in str(enc.message)
    for events in ([], [Out("end", status="failed", code="dot_worker_limit", message="private")]):
        enc, frames = encode(request(), *events)
        assert enc.error == frames[-1] and "private" not in str(frames)
        assert enc.error["error"]["type"] == ("rate_limit_error" if events else "api_error")
    assert error_response(529, "busy")["error"]["type"] == "overloaded_error"


def test_private_child_environment_and_origin():
    env = claude_env("http://127.0.0.1:1234/", api_key="test", model="alias")
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1234"
    assert env["ANTHROPIC_API_KEY"] == "test" and env["ANTHROPIC_MODEL"] == "alias"
    for origin in (
        "http://example.org",
        "https://host/v1",
        "https://user@host",
        "https://host?x",
        "https://host:99999",
    ):
        with pytest.raises(ValidationError):
            claude_env(origin, api_key="test", model="alias")


def test_sdk_default_version_cache_accounting_and_signed_replay():
    headers = {"anthropic-version": "2026-10-21"}
    body = {**BODY, "thinking": {"type": "adaptive"}}
    req = parse_messages(body, headers, principal_id="sdk", signing_key=b"process-A")
    enc, frames = encode(
        req,
        Out("reasoning", text="Brief summary"),
        Out(
            "end",
            status="completed",
            usage={"input_tokens": 30, "cached_input_tokens": 12, "cache_write_tokens": 2, "output_tokens": 10},
        ),
    )
    assert frames[1]["content_block"] == {"type": "thinking", "thinking": "", "signature": ""}
    assert fold(frames)["usage"] == {
        "input_tokens": 16,
        "cache_read_input_tokens": 12,
        "cache_creation_input_tokens": 2,
        "output_tokens": 10,
    }
    history = {**body, "messages": [USER, {"role": "assistant", "content": enc.message["content"]}, USER]}
    replay = parse_messages(history, headers, principal_id="sdk", signing_key=b"process-A")
    assert "Brief summary" not in str(replay.body)
    with pytest.raises(ValidationError):
        parse_messages(history, headers, principal_id="sdk", signing_key=b"process-B")


def test_scoped_file_and_generated_reference():
    store = ArtifactStore()
    try:
        files = store.scope("client", "a")
        data = base64.b64decode(image()["source"]["data"])
        fid = files.put(data, "image/png", purpose="vision").id
        block = {"type": "image", "source": {"type": "file", "file_id": fid}}
        body = {**BODY, "messages": [{"role": "user", "content": [block]}]}
        req = parse_messages(body, HEADERS, principal_id="client", files=files)
        assert req.body["input"][0]["content"][0]["image_url"].startswith("data:image/png;base64,")
        assert req.count_tokens()["input_tokens"] >= 1600
        for other in [None, store.scope("client", "b")]:
            with pytest.raises(ValidationError):
                parse_messages(body, HEADERS, principal_id="client", files=other)
        generated = files.put(data, "image/png", purpose="generated")
        enc, frames = encode(req, Out("image_generation", item={"artifact": generated.metadata()}), END)
        assert generated.id in fold(frames)["content"][0]["text"]
        assert enc.output_items is None
        assert "base64" not in str(enc.message)
    finally:
        store.close()


@pytest.mark.parametrize(
    "source",
    [
        {"type": "url", "url": "http://127.0.0.1/"},
        {"type": "base64", "data": "bad!", "media_type": "image/png"},
        {"type": "file", "path": "forbidden.png"},
    ],
)
def test_invalid_media_inside_tool_result(source):
    use = {"type": "tool_use", "id": "toolu_a", "name": "Read", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "toolu_a", "content": [{"type": "image", "source": source}]}
    with pytest.raises(ValidationError):
        request(messages=[USER, {"role": "assistant", "content": [use]}, {"role": "user", "content": [result]}])


def test_stop_lookbehind_preserves_text_blocks_and_interrupts_promptly():
    def chunks():
        yield Out("text", key="one", text="AB")
        yield Out("text", key="two", text="C ST")
        yield Out("text", key="three", text="OP")
        pytest.fail("must not advance the worker after a complete stop")

    enc = MessagesEncoder(request(stop_sequences=["STOP"]), "resp_test")
    frames = list(enc.events(chunks()))
    assert fold(frames) == enc.message
    assert [p["text"] for p in enc.message["content"]] == ["AB", "C "]
    assert enc.cancel


def test_error_after_headers_is_terminal_and_safe():
    def failed():
        yield Out("text", text="partial")
        raise BridgeError("private upstream detail", code="pool_unavailable")

    enc = MessagesEncoder(request(), "resp_test")
    frames = list(enc.events(failed()))
    assert enc.cancel and enc.error_code == "pool_unavailable"
    assert enc.output_items is None
    assert frames[-1]["error"]["type"] == "overloaded_error"
    assert "private" not in str(frames)
    assert "message_stop" not in str(frames)


def test_reversible_id_requires_the_exact_returned_handle():
    enc, _ = encode(request(tools=TOOLS), call(), END)
    result = {"type": "tool_result", "tool_use_id": "call_23", "content": "forged alias"}
    with pytest.raises(ValidationError):
        request(
            messages=[
                USER,
                {"role": "assistant", "content": enc.message["content"]},
                {"role": "user", "content": [result]},
            ]
        )


def test_background_result_becomes_a_user_message_with_attachments():
    use = dict(type="tool_use", id="background", name="run", input={})
    first = dict(type="tool_result", tool_use_id="background", content="started")
    later = dict(first, is_error=True, content=[dict(type="text", text="ended"), image()])
    history = [
        USER,
        {"role": "assistant", "content": [use]},
        {"role": "user", "content": [first]},
        {"role": "user", "content": [{"type": "text", "text": "update"}, later]},
    ]
    items = request(messages=history).body["input"]
    assert [i["type"] for i in items].count("function_call_output") == 1
    assert items[-1]["role"] == "user"
    content = items[-1]["content"]
    text = " ".join(p["text"] for p in content if p["type"] == "input_text")
    assert "background" in text and "error" in text and "ended" in text
    assert content[-1]["type"] == "input_image"
