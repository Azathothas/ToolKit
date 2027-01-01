# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import BODY, PAIR, call
from test_fix21_k3 import until
from test_fix32_f5 import ALT, ERROR, MODEL
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import notif

from dot_bridge import dot_limits, model_health, recovery


def check_delivery(d, name, count, first=None):
    for compact in (True, False):
        view = call(d, "list", name=name, compact=compact)["agents"][0]
        assert view["unread"] == view["undelivered"] == bool(count)
        assert view["unread_turn_count"] == count
        assert view.get("first_read") == first
    wait = call(d, "wait", names=[name], timeout=0, include_text=False, verbose=True)
    for view in wait["ready"] or wait["agents"]:
        assert view["unread_turn_count"] == count
        assert view.get("first_read") == first


@pytest.mark.parametrize("cancelled,batch", [(True, False), (False, False), (False, True)])
def test_older_turn(dispatcher, cancelled, batch):
    d, bundle = dispatcher
    body = "garden " * 34 + "."
    if cancelled:
        bundle.asb.script = lambda thread, turn, _: [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=body)
        ]
    else:
        bundle.asb.script = respond(body)
    name = "left" if batch else "team"
    call(d, "spawn", name="team", prompt="garden", **({"assignments": PAIR} if batch else {}))
    if cancelled:
        until(lambda: d.team._activity["team"].prefix.get(("team", "output")) == body)
    else:
        finish_batch(d, "team")
    if batch:
        call(d, "result", name="right", turn=1, ack=True)
    bundle.asb.script = respond("REDIRECTED")
    call(d, "send", name=name, interrupt=cancelled, message="Reply only REDIRECTED", request_key="redirect")
    until(lambda: call(d, "result", name=name, turn=2)["status"] == "completed")
    first = dict(name=name, turn=1, offset=0)
    if not cancelled:
        check_delivery(d, name, 2, first)
    assert call(d, "result", name=name, turn=2, ack=True)["text"] == "REDIRECTED"
    if not cancelled:
        check_delivery(d, name, 1, first)
    page = call(d, "result", name=name, turn=1, ack=True, limit=80)
    if cancelled:
        assert page["status"] == "cancelled"
    assert page["text"] == body[:80]
    first["offset"] = 80
    check_delivery(d, name, 1, first)
    if batch:
        check_delivery(d, "right", 0)
    bundle.asb.script = respond("CLEANUP")
    call(d, "send", name=name, message="Reply only CLEANUP", request_key="cleanup")
    finish_batch(d, "team", 3)
    assert call(d, "close", name=name)["unread_turns"] == [1, 3]
    call(d, "result", name=name, turn=3, ack=True)
    check_delivery(d, name, 1, first)
    assert call(d, "close", name=name)["unread_turns"] == [1]
    assert (
        call(d, "result", **first, expected_generation_id=page["generation_id"], limit=6000, ack=True)["text"]
        == body[80:]
    )
    check_delivery(d, name, 0)
    assert call(d, "close", name=name)["name_free"]


def test_account_default(dispatcher, tmp_path, monkeypatch):
    d, bundle = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    clock = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))

    def caps():
        return call(d, "capabilities")["defaults"]

    def spawn(name, **args):
        reply = tool(d, "spawn", name=name, prompt="work", **args)
        finish_batch(d, name)
        return reply

    assert caps()["model_status"] == "unverified"
    bundle.asb.script = lambda t, turn, _: [notif("error", threadId=t, turnId=turn, willRetry=False, error=ERROR)]
    spawn("refusal", model=MODEL)
    assert call(d, "result", name="refusal")["error_code"] == "model_unavailable"
    assert caps()["model_status"] == "refused"
    # Sol is in the catalog even though the fixture has no prior successful alternative.
    candidate = spawn("catalog-alt")["structuredContent"]
    assert candidate["model"] == ALT and candidate["settings"]["default_substituted_from"] == MODEL
    assert call(d, "result", name="catalog-alt")["error_code"] == "model_unavailable"
    bundle.asb.script = respond("ok")
    spawn("alternative", model=ALT)
    assert caps()["accepted_alternative"] == ALT
    reply = spawn("substitute", request_key="sub")
    receipt = reply["structuredContent"]
    assert receipt["settings"]["default_substituted_from"] == MODEL
    assert receipt["settings"]["reason"] == "model_unavailable"
    assert receipt["settings"]["refused_at"] == caps()["model_observed_at"]
    assert ALT in reply["content"][0]["text"].splitlines()[0]
    assert receipt["model"] == ALT and ALT in call(d, "result", name="substitute")["confirmed"]
    conflict = spawn("substitute", model=MODEL, request_key="sub")
    assert conflict["structuredContent"]["error_code"] == "request_key_conflict"
    bundle.asb.script = lambda t, turn, _: [notif("error", threadId=t, turnId=turn, willRetry=False, error=ERROR)]
    refused = tool(d, "spawn", name="explicit", prompt="work", model=MODEL)["structuredContent"]
    assert refused["error_code"] == "model_unavailable" and ALT in refused["error"]
    clock.return_value += 60  # A refusal of less than a minute ago answers for the service.
    named = spawn("explicit", model=MODEL)["structuredContent"]
    assert named["model"] == MODEL and "default_substituted_from" not in named.get("settings", {})
    assert call(d, "result", name="explicit")["error_code"] == "model_unavailable"
    bundle.asb.script = respond("ok")
    clock.return_value += 60
    mixed = call(
        d,
        "spawn",
        name="mixed",
        assignments=[dict(name="automatic", prompt="choose"), dict(name="pinned", prompt="use pin", model=MODEL)],
    )
    assert mixed["settings"]["substitutions"]["automatic"]["default_substituted_to"] == ALT
    assert "pinned" not in mixed["settings"]["substitutions"]
    finish_batch(d, "mixed")
    assert ALT in call(d, "result", name="automatic")["confirmed"]
    assert MODEL in call(d, "result", name="pinned")["confirmed"]
    assert caps()["model_status"] == "verified"
    assert spawn("substitute", request_key="sub")["structuredContent"]["settings"] == receipt["settings"]
    assert not recovery.status(home).get("refused_models")
    bundle.asb.script = lambda t, turn, _: [notif("error", threadId=t, turnId=turn, willRetry=False, error=ERROR)]
    spawn("refused-again", model=MODEL)
    ref = recovery.status(home)["refused_models"][MODEL]["clear_ref"]
    assert recovery.reconcile(home, ref)["status"] == "cleared"
    assert caps()["model_status"] == "unverified"
    spawn("refused-last", model=MODEL)
    clock.return_value += model_health.TTL_S
    assert caps()["model_status"] == "unverified"
    assert spawn("expired")["structuredContent"]["model"] == ALT
    clock.return_value += model_health.DEFAULT_REPROBE_S
    assert spawn("reprobe")["structuredContent"]["model"] == MODEL


def test_recent_visible_alternative(tmp_path, monkeypatch):
    write_auth_json(tmp_path)
    key = dot_limits.scope(tmp_path)
    clock = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    rows = [dict(slug=model, visibility="list") for model in (MODEL, "first", "second")]
    for model in ("first", "second", "removed"):
        model_health.observe(tmp_path, key, model, accepted=True)
        clock.return_value += 1
    model_health.observe(tmp_path, key, MODEL, accepted=False)
    assert model_health.default_health(tmp_path, MODEL, rows)["accepted_alternative"] == "second"
    model_health.remember_catalog(tmp_path, key, [r["slug"] for r in rows])
    assert model_health.default_health(tmp_path, MODEL, [])["accepted_alternative"] == "second"
    write_auth_json(tmp_path, user_id="other")
    health = model_health.default_health(tmp_path, MODEL, rows)
    assert health["model_status"] == "unverified" and health["model_observed_at"] is None
    assert health["effective_model"] == MODEL and "accepted_alternative" not in health


@pytest.mark.parametrize("blocks,artifacts", [(True, True), (True, False), (False, True), (False, False)])
def test_delivery_modes(dispatcher, blocks, artifacts):
    d, bundle = dispatcher
    bundle.asb.script = respond(BODY if blocks else "plain text")
    call(d, "spawn", name="team", prompt="work")
    finish_batch(d, "team")
    if artifacts:
        with d.team.lock:
            row = d.team._load(d.team._path("team"))
            row["turns"][0]["settings"]["confirmed"]["team"]["artifacts"] = d.team.artifacts.collect(
                row, "team", [], [("out", b"ok")]
            )
            d.team._save(row)
    expected = (["extract_files"] if blocks else []) + (["export_artifacts"] if artifacts else [])
    assert call(d, "wait", names=["team"], timeout=0, include_text=False)["ready"][0]["delivery_modes"] == expected
    assert call(d, "result", name="team", limit=1)["delivery_modes"] == expected
    if artifacts:
        receipt = call(d, "result", name="team", turn=1, export_artifacts=True)
        assert [item["path"] for item in receipt["written"]] == ["out"]
    else:
        error = tool(d, "result", name="team", export_artifacts=True)["structuredContent"]["error"]
        assert error.startswith("Use extract_files=true" if blocks else "Read this answer")
