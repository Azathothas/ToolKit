# SPDX-License-Identifier: 0BSD
"""Offline MCP regressions for acknowledged deliveries and follow-up advice."""

import pytest
from test_fix20_g2b import BODY, call
from test_fix_f import finish_batch, tool, wait_ready
from test_mcp_remote import call as remote_call
from test_mcp_remote import initialize
from test_mcp_remote import remote as remote
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge.agents import wait_delivery

EXTRACT = dict(extract_files=True, dest="work/tally", expected_files=["hello.txt"])


def start_worker(dispatcher, batch=False, *, wait=True):
    d, bundle = dispatcher
    bundle.asb.script = respond(BODY)
    name = "tcore-batch" if batch else "ttests2"
    if batch:
        call(d, "spawn", name=name, assignments=[dict(name=h, prompt="work") for h in ("tcore", "tcli")])
    else:
        call(d, "spawn", name=name, prompt="work")
    finish_batch(d, name)
    if wait:
        wait_ready(d, [name], all=True, include_text=False)
    if batch:
        call(d, "result", name="tcore", turn=1, ack=True)
    return d, name, "tcli" if batch else name


@pytest.mark.parametrize("extract", [True, False])
def test_close_after_two_file_deliveries(dispatcher, tmp_path, extract):
    d, name, _ = start_worker(dispatcher)
    for turn in (1, 2):
        if turn == 2:
            call(d, "send", name=name, message="more")
            wait_ready(d, [name], include_text=False)
        options = EXTRACT if extract else dict(save_to="raw.txt")
        receipt = call(d, "result", name=name, turn=turn, ack=True, overwrite=turn == 2, **options)
        assert receipt["acknowledged"] and receipt["written"]
        path = tmp_path / ("work/tally/hello.txt" if extract else "raw.txt")
        assert path.read_bytes() == (b"hello\n" if extract else BODY.encode())
    assert call(d, "close", name=name)["status"] == "closed"


def test_file_ack_before_first_wait(dispatcher):
    d, name, _ = start_worker(dispatcher, wait=False)
    receipt = call(d, "result", name=name, turn=1, ack=True, save_to="raw.txt")
    assert receipt["acknowledged"] and receipt["delivery"] == "first"
    assert_complete(receipt)
    inbox = call(d, "wait", names=[name], timeout=0)
    assert not inbox["ready"]
    assert_complete(inbox["agents"][0])
    assert call(d, "result", name=name, turn=1)["delivery"] == "reread"
    assert call(d, "close", name=name)["status"] == "closed"


def test_inline_extraction_delivery(remote):
    client, _, asb = remote
    client.headers["Mcp-Session-Id"] = initialize(client, "reader")
    asb.script = respond(BODY)
    remote_call(client, "spawn", name="rt", prompt="work")
    assert remote_call(client, "wait", names=["rt"], timeout=4, include_text=False)["ready"]
    receipt = remote_call(client, "result", name="rt", turn=1, ack=True, **EXTRACT)
    assert receipt["acknowledged"] and receipt["files"][0]["content"] == "hello\n"
    assert_complete(receipt)
    assert remote_call(client, "close", name="rt")["status"] == "closed"


def assert_read(view, member, turn):
    step = view["next_call"]
    assert step["tool"] == "worker_result"
    assert (step["arguments"]["name"], step["arguments"]["turn"]) == (member, turn)
    assert view["suggested_action"] == f"Read {member!r} turn {turn} with worker_result."


def assert_complete(view):
    assert not view.get("next_call")
    assert "Read " not in view.get("suggested_action", "")


@pytest.mark.parametrize("batch", [False, True])
def test_follow_up_advice(dispatcher, batch):
    d, name, member = start_worker(dispatcher, batch)
    call(d, "result", name=member, turn=1, ack=True, **EXTRACT)
    call(d, "send", name=member, message="more")
    finish_batch(d, name, 2)
    ready = wait_ready(d, [name], include_text=False, verbose=True)[0]
    assert ready["turn"] == 2
    assert ready["delivery"] == "preview"
    assert_read(ready, member, 2)
    roster = call(d, "list", name=name)["agents"][0]
    assert_read(roster["assignment_status"][member] if batch else roster, member, 2)
    assert_read(call(d, "result", name=member, turn=2), member, 2)
    assert tool(d, "result", name=member, turn=2, ack=True, **EXTRACT)["isError"]
    receipt = call(d, "result", name=member, turn=2, ack=True, overwrite=True, **EXTRACT)
    assert_complete(receipt)
    roster = call(d, "list", name=name)["agents"][0]
    assert not roster["unread"] and not roster["undelivered"]
    assert_complete(roster)
    if batch:
        assert_complete(roster["assignment_status"][member])
    inbox = call(d, "wait", names=[name], timeout=0)
    assert not inbox["ready"]
    assert_complete(inbox)
    assert call(d, "close", name=name)["status"] == "closed"


def test_oldest_unread_and_partial_page(dispatcher):
    d, name, _ = start_worker(dispatcher)
    call(d, "send", name=name, message="more")
    assert_read(wait_ready(d, [name], include_text=False, verbose=True)[0], name, 1)
    assert_read(call(d, "result", name=name, turn=2, ack=True, save_to="raw.txt"), name, 1)
    page = call(d, "result", name=name, turn=1, ack=True, limit=4)
    assert page["next_call"]["arguments"]["offset"] == 4
    assert call(d, "close", name=name)["unread_turns"] == [1]
    while not page["eof"]:
        assert page["next_call"]["arguments"]["limit"] == 4
        page = call(d, "result", **page["next_call"]["arguments"])
    assert_complete(page)
    assert call(d, "close", name=name)["status"] == "closed"


def test_closed_send_gives_next_step(dispatcher):
    d, name, member = start_worker(dispatcher, batch=True)
    call(d, "result", name=member, turn=1, ack=True)
    assert call(d, "close", name=name)["name_free"]
    reply = tool(d, "send", name=member, message="more")
    assert reply["isError"]
    message = reply["content"][0]["text"]
    assert "[closed_generation]" in message
    assert "worker_spawn" in message and "name_free" in message
    assert "request_key" not in message
    assert "worker_spawn" in reply["structuredContent"]["suggested_action"]


@pytest.mark.parametrize("mode", ["no_ack", "failed_write", "failed_flush", "slice"])
def test_incomplete_delivery_stays_unread(dispatcher, mode):
    d, name, _ = start_worker(dispatcher)
    if mode == "no_ack":
        call(d, "result", name=name, turn=1, **EXTRACT)
    elif mode == "failed_write":
        refused = tool(d, "result", name=name, turn=1, ack=True, extract_files=True, expected_files=["other.txt"])
        assert refused["isError"]
    elif mode == "failed_flush":
        with wait_delivery():
            assert call(d, "result", name=name, turn=1, ack=True, **EXTRACT)["acknowledged"]
    else:
        call(d, "result", name=name, turn=1, ack=True, save_to="tail.txt", offset=4)
    refused = call(d, "close", name=name)
    assert refused["status"] == "unread_results" and refused["unread_turns"] == [1]
    if mode == "slice":
        assert refused["first_read"] == dict(name=name, turn=1, offset=0)
        step = refused["next_call"]
        assert step["tool"] == "worker_result" and step["gap_fill"]
        assert step["arguments"]["limit"] == 4
        call(d, "result", **step["arguments"])
        assert call(d, "close", name=name)["status"] == "closed"
    else:
        assert_read(refused, name, 1)


def test_batch_receipts_are_per_member(dispatcher):
    d, name, member = start_worker(dispatcher, batch=True)
    call(d, "send", name=name, message="more")
    finish_batch(d, name, 2)
    wait_ready(d, [name], all=True, include_text=False)
    call(d, "result", name=member, turn=1, ack=True, **EXTRACT)
    call(d, "result", name=member, turn=2, ack=True, save_to="cli.txt")
    refused = call(d, "close", name=name)
    assert refused["unread_turns"] == [2]
    assert_read(refused, "tcore", 2)
    call(d, "result", name="tcore", turn=2, ack=True, save_to="core.txt")
    assert call(d, "close", name=name)["status"] == "closed"


@pytest.mark.parametrize("extract", [False, True])
def test_mixed_turn_batch_receipt(dispatcher, extract):
    d, name, member = start_worker(dispatcher, batch=True)
    dispatcher[1].asb.script = respond(BODY.replace("hello.txt", "cli.txt"))
    call(d, "send", name=member, message="more")
    finish_batch(d, name, 2)
    options = dict(save_to="batch.txt")
    if extract:
        options.update(extract_files=True, expected_files=["hello.txt", "cli.txt"], limit=4)
    page = call(d, "result", name=name, ack=True, **options)
    assert page["member_turns"] == {"tcore": 1, "tcli": 2}
    assert_read(page, member, 1)
    # The latest batch omitted the older tcli answer, even though it matches tcore's.
    assert call(d, "close", name=name)["unread_turns"] == [1]
    assert_complete(call(d, "result", name=member, turn=1, ack=True))
    assert call(d, "close", name=name)["status"] == "closed"
