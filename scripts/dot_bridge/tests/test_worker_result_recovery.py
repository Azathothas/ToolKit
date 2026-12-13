# SPDX-License-Identifier: 0BSD
import json

import pytest

from dot_bridge.result_recovery import recover_result


def notify(kind, **params):
    return json.dumps({"result": {"notification": {kind: {"params": params}}}})


def message(text):
    return notify("itemCompleted", item={"agentMessage": {"text": text}})


DONE = notify("turnCompleted", turn={"status": "TURN_STATUS_COMPLETED"})


def test_delta_order_and_completed_snapshots():
    chunks = [notify("itemAgentMessageDelta", delta=s) for s in ("ha", "ha", "!")]
    expected = {"status": "completed", "text": "haha!"}
    assert recover_result([*chunks, DONE]) == expected
    assert recover_result([*chunks, message("haha!"), message("haha!"), DONE]) == expected


def test_last_visible_message_survives_noise():
    lines = [
        message("draft"),
        '{"type":"itemCompleted","role":"assistant","text":"final"}',
        message("  "),
        "",
        "null",
        "{bad",
        b"\xff",
        notify("threadTokenUsageUpdated"),
        notify("itemReasoningTextDelta", delta="private"),
        notify("itemCompleted", item={"type": "toolCall", "text": "tool"}),
        '{"type":"textDelta","params":{"type":"reasoning","delta":"hidden"}}',
        '{"type":"textDelta","params":{"type":"tool","delta":"data"}}',
        notify("itemAgentMessageDelta", delta="", text="metadata"),
        notify("error", willRetry=True),
        '{"result":',
    ]
    assert recover_result(lines) == {"status": "incomplete", "text": "final"}
    assert recover_result([*lines, DONE]) == {"status": "completed", "text": "final"}


def test_turn_items_select_last_visible_snapshot():
    items = [
        {"type": "agentMessage", "text": "first"},
        {"role": "assistant", "content": [{"text": "a"}, {"type": "reasoning", "text": "x"}, {"text": "b"}]},
        {"type": "reasoning", "text": "private"},
        {"type": "agentMessage", "text": ""},
    ]
    end = notify("turnCompleted", turn={"status": "TURN_STATUS_COMPLETED", "items": {"values": items}})
    assert recover_result([message("draft"), end]) == {"status": "completed", "text": "ab"}


def test_eof_and_scope():
    partial = notify("itemAgentMessageDelta", threadId="t", turnId="u", delta="partial")
    lines = [partial, notify("turnCompleted", turnId="old"), notify("error", threadId="other"), "{"]
    assert recover_result(lines, thread_id="t", turn_id="u") == {"status": "incomplete", "text": "partial"}
    assert recover_result([message("last"), *lines]) == {"status": "incomplete", "text": "last"}


@pytest.mark.parametrize("lines", [[], ["", "[]", "bad", "{"], [message(" ")]])
def test_empty(lines):
    assert recover_result(lines) == {"status": "incomplete", "text": ""}


@pytest.mark.parametrize(
    "end, status",
    [
        (notify("turnCompleted", turn={"status": "TURN_STATUS_FAILED"}), "failed"),
        (notify("error", willRetry=False), "failed"),
        ('{"type":"turn/failed"}', "failed"),
        ('{"type":"turn/interrupted","error":{"message":"cancel"}}', "cancelled"),
        (notify("turnCompleted", turn={"status": "TURN_STATUS_INTERRUPTED"}), "cancelled"),
        ('{"type":"turnCompleted","status":"TURN_STATUS_INTERRUPTED","error":{"message":"cancel"}}', "cancelled"),
    ],
)
def test_terminal_outcomes(end, status):
    assert recover_result([message("draft"), end, DONE]) == {"status": status, "text": ""}
