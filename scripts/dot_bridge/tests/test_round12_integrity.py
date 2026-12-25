# SPDX-License-Identifier: 0BSD
"""MCP delivery and request identity, using isolated profiles and scripted workers."""

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_fix_f import tool, wait_ready
from test_mcp_remote import call
from test_mcp_remote import remote as remote
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import done, notif

from dot_bridge.errors import BridgeError
from dot_bridge.mcp_stdio import CallContext
from dot_bridge.result_files import ResultFileError, ResultWriter, extract_files


def respond(answer):
    def script(thread, turn, text):
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=answer),
            done(thread, turn),
        ]

    return script


BODY = "\n  keep indent\n\n\n"
ANSWER = (
    "intro \U0001f422\n=== FILE: empty ===\n=== END FILE ===\n"
    f"=== FILE: spaced ===\n{BODY}=== END FILE ===\n"
    "=== FILE: example ===\r\n" + "\x60" * 3 + "py\r\nx\r\n" + "\x60" * 3 + "\r\n=== END FILE ==="
)


def verify_spans(items, name, contents):
    assert [item["path"] for item in items] == ["empty", "spaced", "example"]
    assert contents[0] == b"" and contents[1] == BODY.encode() and len(contents[1]) == 17
    assert contents[2] == b"\x60\x60\x60py\r\nx\r\n\x60\x60\x60\r\n"
    for item, data in zip(items, contents, strict=True):
        span = item["source_span"]
        assert span["name"] == name
        assert ANSWER[span["start"] : span["end"]].encode() == data
        assert item["sha256"] == hashlib.sha256(data).hexdigest()
        assert item["bytes"] == len(data)


def test_exact_local_export_and_pages(dispatcher, tmp_path):
    d, bundle = dispatcher
    bundle.asb.script = respond(ANSWER)
    tool(d, "spawn", name="one", prompt="emit")
    wait_ready(d, ["one"])
    page = tool(d, "result", name="one", limit=9999)["structuredContent"]
    assert page["capped_at"] == d.team.max_chars
    saved = tool(d, "result", name="one", save_to="slice", offset=6, limit=1)["structuredContent"]
    assert (tmp_path / "slice").read_bytes() == ANSWER[6:7].encode()
    assert saved["next_offset"] == 7
    items = tool(d, "result", name="one", extract_files=True, limit=1)["structuredContent"]["written"]
    verify_spans(items, "one", [(tmp_path / item["path"]).read_bytes() for item in items])


def test_remote_spans(remote):
    client, _, asb = remote
    asb.script = respond(ANSWER)
    call(client, "spawn", name="one", prompt="emit")
    assert call(client, "wait", names=["one"], timeout=4)["ready"]
    items = call(client, "result", name="one", extract_files=True)["files"]
    verify_spans(items, "one", [item["content"].encode() for item in items])


@pytest.mark.parametrize(
    "tail",
    [
        "=== FILE: b ===\ncut",
        "=== FILE: b ===\ncut\n=== FILE: c ===\nx\n=== END FILE ===",
        "=== FILE: b ===\ncut\n=== END FILE: other ===",
        "=== FILE: ===",
        "=== END FILE ===",
        "~~~py path=b\ncut",
        "~~~py path=b file=c\nambiguous\n~~~",
        "=== FILE: 'b ===\nambiguous\n=== END FILE ===",
        "=== FILE: b ===\ncut\n=== END ===",
        "=== FILE: ../outside ===\nx\n=== END FILE ===",
        "=== FILE: A ===\nx\n=== END FILE ===",
    ],
)
def test_preflight_every_block(dispatcher, tmp_path, tail):
    d, bundle = dispatcher
    bundle.asb.script = respond("=== FILE: a ===\nvalid\n=== END FILE ===\n" + tail)
    tool(d, "spawn", name="one", prompt="emit")
    wait_ready(d, ["one"])
    result = tool(d, "result", name="one", extract_files=True, dest="out")
    assert result["structuredContent"]["code"] == "result_file_refused"
    assert not (tmp_path / "out").exists()


def test_invalid_utf8_before_first_write(tmp_path):
    with pytest.raises(ResultFileError):
        ResultWriter(tmp_path).write_many([("a", "first"), ("b", "\ud800")])
    assert not (tmp_path / "a").exists()
    assert extract_files("~~~py path=a\n\nx\r\n\n~~~") == [("a", "\nx\r\n\n")]


def test_replays_and_generation(dispatcher, tmp_path):
    d, bundle = dispatcher
    source = tmp_path / "data"
    source.write_bytes(b"one")
    spawn = dict(name="solo", prompt="read", request_key="one", files=["data"])
    first = tool(d, "spawn", **spawn)["structuredContent"]
    wait_ready(d, ["solo"])
    replay = tool(d, "spawn", **spawn, ephemeral=True, timeout_s=240.0, root_index=0)["structuredContent"]
    assert replay["replayed"] and replay["generation_id"] == first["generation_id"]
    source.write_bytes(b"two")
    assert tool(d, "spawn", **spawn)["structuredContent"]["code"] == "request_key_conflict"
    source.write_bytes(b"one")
    changed = dict(spawn, prompt="other")
    assert tool(d, "spawn", **changed)["structuredContent"]["code"] == "request_key_conflict"
    send = dict(name="solo", message="next", request_key="two", files=["data"])
    assert tool(d, "send", **send)["structuredContent"]["turn"] == 2
    wait_ready(d, ["solo"])
    assert tool(d, "send", **send, interrupt=False)["structuredContent"]["replayed"]
    for override in ({"message": "changed"}, {"interrupt": True}, {"request_key": "one"}, {"timeout_s": 1}):
        assert tool(d, "send", **{**send, **override})["structuredContent"]["code"] == "request_key_conflict"
    source.write_bytes(b"three")
    assert tool(d, "send", **send)["structuredContent"]["code"] == "request_key_conflict"
    assert len(bundle.asb.added) == 2
    assert tool(d, "close", name="solo")["structuredContent"]["status"] == "closed"
    observed = tool(d, "wait", names=["solo", "typo"], timeout=0)["structuredContent"]
    assert observed["code"] == "unknown_id" and "typo" in observed["error"]
    assert tool(d, "wait", names=["solo"], timeout=0)["structuredContent"]["closed"] == ["solo"]
    assert tool(d, "spawn", **spawn)["structuredContent"]["code"] == "request_key_retired"
    fresh = tool(d, "spawn", **dict(spawn, request_key="new"))["structuredContent"]
    assert fresh["generation_id"] != first["generation_id"] and not fresh.get("replayed")
    wait_ready(d, ["solo"])


@pytest.mark.parametrize("selector", ["batch", "fast", None])
def test_early_delivery_shared_cursor(dispatcher, selector):
    d, bundle = dispatcher
    gate = threading.Event()
    original = bundle.asb.script

    def stall(thread, turn, text):
        if text == "slow":
            gate.wait(8)
        return original(thread, turn, text)

    bundle.asb.script = stall
    pair = [{"name": n, "prompt": n} for n in ("fast", "slow")]
    tool(d, "spawn", name="batch", assignments=pair, request_key="original")
    try:
        selected = {"names": [selector]} if selector else {}
        reply = tool(d, "wait", timeout=2, include_text=False, verbose=True, **selected)["structuredContent"]
        assert [part["name"] for part in reply["ready"]] == ["fast"]
        early = reply["ready"][0]
        assert early["text_omitted"]
        assert tool(d, "result", name="fast")["structuredContent"]["completion_id"] == early["completion_id"]
        for target in ("fast", "batch", "slow"):
            poll = tool(d, "wait", names=[target], timeout=0)["structuredContent"]
            assert not poll["ready"]
            if target == "slow":
                assert poll["pending"][0]["helpers"] == ["slow"]
                assert set(poll["agents"][0]["assignment_status"]) == {"slow"}
        queued = dict(name="slow", message="more", request_key="queued")
        assert tool(d, "send", **queued)["structuredContent"]["status"] == "queued"
        assert tool(d, "send", **queued)["structuredContent"]["replayed"]
        assert tool(d, "send", **dict(queued, name="fast"))["structuredContent"]["code"] == "request_key_conflict"
    finally:
        gate.set()
    # A busy registry leaves the inbox untouched while both turns finish.
    for _ in range(3):
        delivery = tool(d, "wait", names=["batch"], timeout=2, all=True)["structuredContent"]
        if delivery.get("code") != "busy":
            break
    assert "ready" in delivery, delivery
    later = delivery["ready"]
    assert [(row["name"], row["turn"]) for row in later] == [("slow", 1), ("slow", 2)]
    assert later[1]["batch"] == "batch" and later[1]["completion_id"].endswith(":slow")
    assert early["turn_id"] == later[0]["turn_id"]
    assert early["completion_id"] != later[0]["completion_id"]
    assert not tool(d, "wait", timeout=0)["structuredContent"]["ready"]
    roster = tool(d, "list")["structuredContent"]["agents"][0]
    assert roster["unread"] and roster["first_read"] == dict(name="fast", turn=1, offset=0)
    assert not tool(d, "wait", names=["slow"], timeout=0)["structuredContent"]["ready"]
    tool(d, "result", **roster["first_read"], ack=True)
    assert not tool(d, "list")["structuredContent"]["agents"][0]["unread"]


@pytest.mark.parametrize("text", ["", "some text"])
def test_timeout_saves_only_real_output(dispatcher, tmp_path, text):
    d, bundle = dispatcher
    tool(d, "spawn", name="one", prompt="initial")
    wait_ready(d, ["one"])
    bundle.asb.script = lambda thread, turn, prompt: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=text)
    ]
    tool(d, "send", name="one", message="continue", timeout_s=1)
    reply = wait_ready(d, ["one"])[0]
    assert reply["text"] == text and reply["partial"] is bool(text)
    assert "partial answer" not in reply["error"]
    result = tool(d, "result", name="one", save_to="partial", allow_partial=True)
    if text:
        assert result["structuredContent"]["partial"]
        assert (tmp_path / "partial").read_bytes() == text.encode()
        sliced = tool(d, "result", name="one", save_to="excerpt", offset=3, limit=1, allow_partial=True)[
            "structuredContent"
        ]
        assert sliced["partial"] and sliced["next_offset"] == 4
        assert (tmp_path / "excerpt").read_bytes() == text[3:4].encode()
    else:
        # The request was valid. The reply is the state of the ended turn.
        page = result["structuredContent"]
        assert page["status"] == "failed" and page["written"] == [] and not (tmp_path / "partial").exists()


@pytest.mark.parametrize(
    ("options", "hint"),
    [
        ({"prompt": " "}, "non-blank"),
        ({"name": "bad name"}, "1-64"),
        ({"files": ["a"] * 33}, "32"),
        ({"context_window": 32000}, "56000"),
        ({"context_window": 872001}, "56000"),
        ({"assignments": [{"name": "a", "prompt": " "}]}, "non-blank"),
    ],
)
def test_validation_advice(dispatcher, options, hint):
    d, _ = dispatcher
    result = tool(d, "spawn", **{"name": "x", "prompt": "go", **options})
    assert result["isError"] and hint in result["structuredContent"]["error"]


def test_batch_manifest_names_each_source_and_drains_members(dispatcher, tmp_path):
    d, bundle = dispatcher
    answers = {name: f"=== FILE: {name} ===\n{name}\n=== END FILE ===" for name in ("a", "b")}
    bundle.asb.script = lambda thread, turn, text: respond(answers[text])(thread, turn, text)
    tasks = [{"name": name, "prompt": name} for name in answers]
    spawn = dict(name="pair", assignments=tasks, request_key="create")
    tool(d, "spawn", **spawn)
    batch = wait_ready(d, ["pair"], all=True)[0]
    changed = dict(spawn, assignments=[tasks[0], dict(tasks[1], prompt="different")])
    assert tool(d, "spawn", **changed)["structuredContent"]["code"] == "request_key_conflict"
    assert not tool(d, "wait", names=["a", "b"], timeout=0)["structuredContent"]["ready"]
    for part in batch["assignments"]:
        member = tool(d, "result", name=part["name"])["structuredContent"]
        assert member["completion_id"] == part["completion_id"]
        assert member["turn_id"] == batch["turn_id"]
    result = tool(d, "result", name="pair", extract_files=True)["structuredContent"]
    for file in result["written"]:
        span = file["source_span"]
        assert file["path"] == span["name"]
        expected = answers[span["name"]][span["start"] : span["end"]]
        assert (tmp_path / file["path"]).read_bytes() == expected.encode()


@pytest.mark.parametrize("changed", [False, True])
def test_concurrent_key_check_at_final_admission(dispatcher, monkeypatch, changed):
    d, bundle = dispatcher
    barrier = threading.Barrier(2)
    hash_request = d.team._request_hash

    def simultaneous(*args):
        fingerprint = hash_request(*args)
        barrier.wait(timeout=5)
        return fingerprint

    monkeypatch.setattr(d.team, "_request_hash", simultaneous)

    def spawn(number):
        arguments = dict(name="w", prompt="new" if number and changed else "old", request_key="both")
        # Same-name stdio calls are serialized. Exercise the registry race directly.
        ctx = CallContext(str(number), None, threading.Event(), lambda *args: None, d.profile_ctx)
        try:
            return d.team.call("spawn", arguments, ctx)
        except BridgeError as exc:
            return {"code": exc.code}

    with ThreadPoolExecutor(2) as executor:
        replies = list(executor.map(spawn, [0, 1]))
    assert sum(r.get("code") == "request_key_conflict" for r in replies) == int(changed)
    assert sum(bool(r.get("replayed")) for r in replies) == int(not changed)
    assert len(wait_ready(d, ["w"])) == 1
    assert len(bundle.asb.added) == 1


def test_legacy_key_cannot_silently_replay(dispatcher):
    d, _ = dispatcher
    args = dict(name="old", prompt="job", request_key="once")
    tool(d, "spawn", **args)
    wait_ready(d, ["old"])
    with d.team.lock:
        row = d.team._load(d.team._path("old"))
        row.pop("request_hashes")
        d.team._save(row)
    assert tool(d, "spawn", **args)["structuredContent"]["code"] == "request_key_conflict"


def test_dot_schema_minimum(dispatcher):
    d, _ = dispatcher
    tools = d.handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]
    props = next(t["inputSchema"]["properties"] for t in tools if t["name"] == "agent_spawn")
    batch_window = props["assignments"]["items"]["properties"]["context_window"]
    assert batch_window == props["context_window"]
    assert props["context_window"]["oneOf"] == [{"type": "integer", "minimum": 56000}, {"const": "default"}]
