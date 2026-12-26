# SPDX-License-Identifier: 0BSD
"""Recover caller-keyless work and preserve the decisions carried by compact text."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix21_k1 import interrupted
from test_fix32_f5 import ALT, MODEL
from test_fix36_h7 import before_admission, refused
from test_fix_f import finish_batch, server, tool
from test_qa_blind_fixes import make_bundle
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import FakeAsb

from dot_bridge.agent_spec import worker_tool


def crash(root, replay):
    bundle = make_bundle(FakeAsb())
    owner = server(root, bundle, allow_codex=False, result_root=root)
    refused((owner, bundle), root)
    with pytest.MonkeyPatch.context() as patch, before_admission(owner, patch):
        if replay:
            call(owner, "adopt", name="team")
            step = call(owner, "wait", names=["team"], timeout=2, verbose=True)["next_call"]
            assert call(owner, "spawn", **step["arguments"])["turn"] == 3
        else:
            call(owner, "spawn", name="team", prompt="FIRST", request_key="one")
            assert call(owner, "send", name="team", message="SECOND")["status"] == "queued"
        assert not bundle.asb.added
        os._exit(37)


@pytest.mark.parametrize("crashes", [1, 2])
def test_keyless_send_after_owner_exit(tmp_path, monkeypatch, crashes):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    for attempt in range(crashes):
        child = subprocess.run(
            [sys.executable, __file__, str(tmp_path), str(attempt)], capture_output=True, text=True, timeout=25
        )
        assert child.returncode == 37, child.stderr
    bundle = make_bundle(FakeAsb())
    d = server(tmp_path, bundle, allow_codex=False, result_root=tmp_path)
    bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    bundle.asb.script = lambda t, n, text: respond("SECOND" if "SECOND" in text else "FIRST")(t, n, text)
    try:
        pin = call(d, "adopt", name="team")["generation_id"]
        for number, op, text in [(2 + crashes, "spawn", "FIRST"), (3 + crashes, "send", "SECOND")]:
            inbox = call(d, "wait", names=["team"], timeout=2, verbose=True)
            step = inbox["next_call"]
            assert step and step["tool"] == worker_tool(op), inbox
            args = step["arguments"]
            assert args["expected_generation_id"] == pin and args["request_key"]
            if op == "send":
                assert args["message"] == text
                assert (
                    tool(d, "send", **dict(args, message="different"))["structuredContent"]["error_code"]
                    == "request_key_conflict"
                )
            assert call(d, op, **args)["turn"] == number
            assert call(d, op, **args)["replayed"]
            finish_batch(d, "team", number)
            assert call(d, "result", name="team", turn=number)["text"] == text
        assert len(bundle.asb.added) == 2
        assert not call(d, "wait", names=["team"], timeout=1).get("pending_operations")
    finally:
        d.close()


@pytest.mark.parametrize("effort", ["xhigh", "turbo"])
def test_compatible_alternatives(dispatcher, tmp_path, effort):
    d, b, _ = refused(dispatcher, tmp_path)
    other = "gpt-6.2-terra"
    b.backend.get_wham_models = Mock(return_value={"models": [*CATALOG, dict(CATALOG[0], slug=other)]})
    b.asb.script = respond("ok")
    reply = tool(d, "spawn", name="team", prompt="test", effort=effort)
    page = reply["structuredContent"]
    if effort == "turbo":
        assert reply["isError"] and ALT in page["error"] and other in page["error"] and MODEL in page["error"]
        assert not b.asb.added
    else:
        assert not reply["isError"], page
        assert page["effective_model"] == other
        finish_batch(d, "team")
        assert [item["model"] for item in b.asb.added] == [other]


def test_choose_alternative_per_assignment(dispatcher, tmp_path):
    d, b, _ = refused(dispatcher, tmp_path)
    other = "gpt-6.2-terra"
    rows = [*CATALOG, dict(CATALOG[0], slug=other)]
    b.backend.get_wham_models = Mock(return_value={"models": rows})
    b.asb.script = respond("ok")
    page = call(
        d,
        "spawn",
        name="team",
        assignments=[
            dict(name="short", prompt="one", effort="low"),
            dict(name="long", prompt="two", context_window=700000),
        ],
    )
    assert page["helper_settings"]["short"]["model"] == ALT
    assert page["helper_settings"]["long"]["model"] == other
    finish_batch(d, "team")
    assert sorted(item["model"] for item in b.asb.added) == sorted([ALT, other])
    long = call(d, "result", name="long", turn=1, verbose=True)
    assert long["settings"]["default_substituted_to"] == other and long["resolved_context_window"] == 700000


@pytest.mark.parametrize("op", ["list", "wait"])
def test_uncertain_text(dispatcher, monkeypatch, op):
    d, b = dispatcher
    _, _, req = interrupted(dispatcher, monkeypatch)
    b.asb.listed_turns[req["thread"]] = []
    pin = call(d, "adopt", name="team")["generation_id"]
    inspection = call(d, "result", name="team", verbose=True)["next_call"]
    call(d, "result", **inspection["arguments"])
    call(d, "spawn", name="other", prompt="one")
    args = dict(mine=True, compact=True) if op == "list" else dict(all=True, timeout=0, include_text=False)
    reply = tool(d, op, **args)
    text = json.loads(reply["content"][0]["text"])
    entry = next(row for row in text["agents"] if row["name"] == "team")
    assert "Do not resend" in entry["suggested_action"]
    assert entry["retry_safe"] is False and entry["terminal_state"] == "unresolved"
    detail = entry["detail_call"]
    assert detail["tool"] in ("worker_result", "worker_list")
    assert detail["arguments"]["expected_generation_id"] == pin
    assert not detail["arguments"].get("ack")
    detail_page = call(d, detail["tool"].partition("_")[2], **detail["arguments"])
    assert "Do not resend" in (detail_page.get("agents") or [detail_page])[0]["suggested_action"]


if __name__ == "__main__":
    crash(Path(sys.argv[1]), bool(int(sys.argv[2])))
