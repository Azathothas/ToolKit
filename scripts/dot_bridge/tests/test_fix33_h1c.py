# SPDX-License-Identifier: 0BSD
import base64
import time
from contextvars import Context
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import BODY, PAIR, call
from test_fix21_k3 import until
from test_fix32_f5 import ALT, ERROR, MODEL
from test_fix_f import finish_batch, tool
from test_mcp_remote import call as remote_call
from test_mcp_remote import initialize
from test_mcp_remote import remote as remote
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_a import picture
from test_worker_plane import notif

from dot_bridge import model_health, result_files
from dot_bridge.agent_spec import FORMER_DEFAULT_MODEL
from dot_bridge.agents import wait_delivery


def start(dispatcher, body, **options):
    d, bundle = dispatcher
    bundle.asb.script = respond(body)
    call(d, "spawn", name="one", prompt="work", **options)
    finish_batch(d, "one")
    return d


@pytest.mark.parametrize("pinned_first", [True, False])
def test_key_preserves_omission_after_refusal(dispatcher, tmp_path, monkeypatch, pinned_first):
    d, bundle = dispatcher
    write_auth_json(tmp_path / "home")
    bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    bundle.asb.script = lambda thread, turn, _: [
        notif("error", threadId=thread, turnId=turn, willRetry=False, error=ERROR)
    ]
    args = dict(name="one", prompt="work", request_key="repeat")
    original = dict(model=MODEL) if pinned_first else {}
    call(d, "spawn", **args, **original)
    finish_batch(d, "one")
    assert call(d, "result", name="one")["error_code"] == "model_unavailable"
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="alternative", prompt="work", model=ALT)
    finish_batch(d, "alternative")
    assert call(d, "capabilities")["defaults"]["accepted_alternative"] == ALT
    assert call(d, "spawn", **args, **original)["replayed"]
    changed = {} if pinned_first else dict(model=MODEL)
    denied = tool(d, "spawn", **args, **changed)
    assert denied["structuredContent"]["error_code"] == "request_key_conflict"
    assert "model" in denied["structuredContent"]["error"]
    if not pinned_first:  # A refusal of less than a minute ago answers for the service, and it uses up no key.
        early = tool(d, "spawn", name="new", prompt="work", request_key="fresh", **changed)["structuredContent"]
        assert early["error_code"] == "model_unavailable" and ALT in early["error"]
        later = time.time() + 61
        monkeypatch.setattr(model_health, "time", Mock(time=lambda: later))
    fresh = call(d, "spawn", name="new", prompt="work", request_key="fresh", **changed)
    if pinned_first:
        assert fresh["settings"]["default_substituted_to"] == ALT
    else:
        assert fresh["model"] == MODEL


@pytest.mark.parametrize("legacy_default_inserted", [True, False])
def test_unversioned_fingerprint_still_replays(dispatcher, legacy_default_inserted):
    original = dict(model=FORMER_DEFAULT_MODEL) if legacy_default_inserted else {}
    d = start(dispatcher, "ok", request_key="old", **original)
    with d.team.lock:
        row = d.team._load(d.team._path("one"))
        version, digest = row["request_hashes"]["old"].split(":")
        assert version == "v2"
        # The release inserted the default. The H1 development snapshot preserved omission.
        row["request_hashes"]["old"] = digest
        d.team._save(row)
    args = dict(name="one", prompt="work", request_key="old")
    assert call(d, "spawn", **args)["replayed"]
    pinned = tool(d, "spawn", **args, model=FORMER_DEFAULT_MODEL)["structuredContent"]
    if legacy_default_inserted:
        assert pinned["replayed"]
    else:
        assert pinned["error_code"] == "request_key_conflict"


@pytest.mark.parametrize("second", ["wait", "result"])
def test_overlapping_delivery_is_response_local(dispatcher, second):
    dispatcher[1].asb.list_items = lambda *a, **kw: {"items": []}
    d = start(dispatcher, "")
    with d.team.lock:
        first_turn = d.team._load(d.team._path("one"))["turns"][0]
        assert first_turn["text"] == ""  # Turn 1 has only its terminal receipt outstanding.
    dispatcher[1].asb.script = respond("second")
    call(d, "send", name="one", message="follow up")
    finish_batch(d, "one", 2)

    def collect_second():
        with wait_delivery() as sent:
            if second == "wait":
                reply = call(d, "wait", names=["one"], timeout=0)
                assert [r["turn"] for r in reply["ready"]] == [2]
                page = reply["ready"][0]
            else:
                page = call(d, "result", name="one", turn=2, ack=True)
            assert page["unread"] and page["unread_turns"] == [1]
            assert page["first_read"] == dict(name="one", turn=1, offset=0)
            sent()

    with wait_delivery():  # First transport fails after the other response flushes.
        first = call(d, "result", name="one", turn=1, ack=True)
        assert first["acknowledged"] and first["unread_turns"] == [2]
        Context().run(collect_second)
    assert call(d, "close", name="one")["unread_turns"] == [1]
    assert call(d, "result", name="one", turn=1, ack=True)["unread_turn_count"] == 0
    assert call(d, "close", name="one")["name_free"]


def test_bounded_save_then_tail(dispatcher, tmp_path):
    body = "pear \u03c0 " * 22
    d = start(dispatcher, body)
    page = call(d, "result", name="one", save_to="head", limit=80, ack=True)
    assert (tmp_path / "head").read_bytes() == body[:80].encode()
    assert page["delivery_modes"] == []
    assert page["unread_turn_count"] == 1 and page["unread_turns"] == [1]
    assert page["first_read"] == dict(name="one", turn=1, offset=80)
    assert call(d, "close", name="one")["first_read"] == page["first_read"]
    tail = call(d, "result", **page["first_read"], save_to="tail", ack=True)
    assert (tmp_path / "tail").read_bytes() == body[80:].encode()
    assert tail["unread_turn_count"] == 0 and "first_read" not in tail
    assert call(d, "close", name="one")["name_free"]


def test_partial_batch_save_credits_only_the_written_member(dispatcher, tmp_path):
    body = "same answer " * 20
    d = start(dispatcher, body, assignments=PAIR)
    page = call(d, "result", name="one", turn=1, save_to="head", limit=80, ack=True)
    heading, prefix = (tmp_path / "head").read_text(encoding="utf8").split("\n", 1)
    first = heading.split()[1]
    assert body.startswith(prefix) and page["unread_turn_count"] == 1
    for member in ("left", "right"):
        state = call(d, "list", name=member)["agents"][0]
        assert state["first_read"]["offset"] == (len(prefix) if member == first else 0)


@pytest.mark.parametrize("extract", [False, True])
def test_file_ack_then_normal_close(dispatcher, tmp_path, extract):
    d = start(dispatcher, BODY)
    opts = dict(extract_files=True) if extract else dict(save_to="answer")
    page = call(d, "result", name="one", ack=True, **opts)
    assert page["acknowledged"]
    if extract:
        assert (tmp_path / "hello.txt").read_bytes() == b"hello\n"
    else:
        assert (tmp_path / "answer").read_bytes() == BODY.encode()
        assert page["unread_turn_count"] == 0 and "first_read" not in page
        assert page["delivery_modes"] == ["extract_files"]
    assert call(d, "close", name="one")["status"] == "closed"


@pytest.mark.parametrize(
    "case", ["text", "png", "bad_signature", "bad_base64", "truncated", "duplicate", "missing_declared", "plain"]
)
def test_advertised_extraction_matches_publication(dispatcher, tmp_path, case):
    raw = picture("PNG")
    encoded = base64.b64encode(raw).decode()
    name, body = "hello.txt", BODY
    scope = None
    if case in ("png", "bad_signature", "bad_base64"):
        name = "image.png"
        data = {"png": encoded, "bad_signature": "AA==", "bad_base64": "!"}[case]
        body = f"=== FILE: {name} (base64) ===\n{data}\n=== END FILE ==="
    if case == "truncated":
        body = "=== FILE: hello.txt ===\nhello"
    elif case == "duplicate":
        body = BODY + "\n" + BODY
    elif case == "plain":
        body = "plain text"
    elif case == "text":
        scope = "block_format"
    elif case == "png":
        scope = "signatures_only"
    opts = dict(outputs=["other"]) if case == "missing_declared" else {}
    d = start(dispatcher, body, **opts)
    ready = call(d, "wait", names=["one"], timeout=0, include_text=False)["ready"][0]
    page = call(d, "result", name="one", turn=1, limit=1)
    reply = tool(d, "result", name="one", turn=1, extract_files=True)
    for summary in (ready, page):
        assert ("extract_files" in summary["delivery_modes"]) == (scope is not None)
    assert reply["isError"] == (scope is None)
    if scope:
        assert reply["structuredContent"]["artifact_validation"] == scope
        assert (tmp_path / name).read_bytes() == (raw if case == "png" else b"hello\n")
    else:
        assert not (tmp_path / name).exists()


@pytest.mark.parametrize("budget,works", [(3, True), (2, False)])
def test_inline_delivery_mode_checks_utf8_byte_limit(remote, monkeypatch, budget, works):
    client, _, asb = remote
    monkeypatch.setattr(result_files, "MAX_RESULT_FILE_BYTES", budget)
    client.headers["Mcp-Session-Id"] = initialize(client, "size-check")
    asb.script = respond("=== FILE: answer.txt ===\n\u03c0\n=== END FILE ===")
    remote_call(client, "spawn", name="one", prompt="work")
    ready = remote_call(client, "wait", names=["one"], timeout=4, include_text=False)["ready"][0]
    assert ("extract_files" in ready["delivery_modes"]) == works
    result = remote_call(client, "result", name="one", turn=1, extract_files=True)
    if works:
        assert result["files"][0]["content"] == "\u03c0\n"
    else:
        assert result["error_code"] == "result_file_refused"


def test_cancelled_valid_block_cannot_be_extracted(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = lambda thread, turn, _: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=BODY)
    ]
    call(d, "spawn", name="one", prompt="work")
    until(lambda: d.team._activity["one"].prefix.get(("one", "output")) == BODY)
    bundle.asb.script = respond("next")
    call(d, "send", name="one", message="redirect", interrupt=True)
    until(lambda: call(d, "result", name="one", turn=2)["status"] == "completed")
    draft = call(d, "result", name="one", turn=1)
    assert draft["status"] == "cancelled" and draft["text"] == BODY
    assert "extract_files" not in draft["delivery_modes"]
    assert tool(d, "result", name="one", turn=1, extract_files=True)["isError"]
