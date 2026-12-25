# SPDX-License-Identifier: 0BSD
"""Order local model-health updates with admission, and exhaust definite rejections."""

import time
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from filelock import FileLock, Timeout
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix32_f5 import ALT, MODEL
from test_fix36_h7 import before_admission, refused
from test_fix_f import finish_batch
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import agents, dot_limits, model_health
from dot_bridge.errors import ModelUnavailableError

THIRD = "gpt-6.2-terra"


@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
def test_refusal_before_marker_save(dispatcher, tmp_path, monkeypatch, followup, replacement):
    d, b, home = refused(dispatcher, tmp_path)
    if replacement:
        b.backend.get_wham_models = Mock(return_value={"models": [*CATALOG, dict(CATALOG[0], slug=THIRD)]})
    b.asb.script = respond("ok")
    turn = 2 if followup else 1
    if followup:
        call(d, "spawn", name="team", prompt="first")
        finish_batch(d, "team")

    saved = d.team._save
    injected = []

    def refuse_then_save(row):
        evidence = row.get("submissions", {}).get(str(turn), {}).get("team", {})
        if not injected and evidence.get("state") == "dispatching":
            model_health.observe(home, dot_limits.scope(home), ALT, accepted=False)
            injected.append(ALT)
        return saved(row)

    monkeypatch.setattr(d.team, "_save", refuse_then_save)
    with before_admission(d, monkeypatch):
        if followup:
            call(d, "send", name="team", message="again")
        else:
            call(d, "spawn", name="team", prompt="first")
    finish_batch(d, "team", turn)
    assert injected == [ALT]
    assert [x["model"] for x in b.asb.added] == ([ALT] if followup else []) + ([THIRD] if replacement else [])
    result = call(d, "result", name="team", turn=turn, verbose=True)
    if replacement:
        assert result["settings"]["refused_model"] == ALT
        assert result["settings"]["default_substituted_to"] == THIRD
    else:
        assert result["error_code"] == "model_unavailable"
        assert ALT in result["error"] and MODEL in result["error"]


def test_health_writer_excluded_during_marker_write(dispatcher, tmp_path, monkeypatch):
    d, b, home = refused(dispatcher, tmp_path)
    b.asb.script = respond("ok")
    lock_path = str(dot_limits._path(home, model_health.STORE)) + ".lock"
    original = agents._atomic_write_json
    held = []

    def write(path, row):
        if not held and row.get("submissions", {}).get("1", {}).get("team", {}).get("state") == "dispatching":
            try:
                with FileLock(lock_path, timeout=0):
                    held.append(False)
            except Timeout:
                held.append(True)
        return original(path, row)

    monkeypatch.setattr(agents, "_atomic_write_json", write)
    call(d, "spawn", name="team", prompt="work")
    finish_batch(d, "team")
    assert held == [True]
    assert len(b.asb.added) == 1


@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("accept_third", [False, True])
def test_consecutive_admission_rejections(dispatcher, tmp_path, followup, accept_third):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    blocked = "account-refused-model"
    incompatible = "high-only-model"
    catalog = [
        *CATALOG,
        dict(CATALOG[0], slug=blocked),
        dict(CATALOG[0], slug=incompatible, supported_reasoning_levels=[{"effort": "high"}]),
        dict(CATALOG[0], slug=THIRD),
    ]
    b.backend.get_wham_models = Mock(return_value={"models": catalog})
    model_health.observe(home, dot_limits.scope(home), blocked, accepted=False)
    b.asb.script = respond("ok")
    if followup:
        call(d, "spawn", name="team", prompt="first", effort="low")
        finish_batch(d, "team")

    add = b.asb.add_user_message
    attempts = []

    def submit(thread, text, **kwargs):
        model = kwargs["model"]
        attempts.append(model)
        if model != THIRD or not accept_third:
            raise ModelUnavailableError("model refused", method="AddUserMessage", rpc_code=3)
        return add(thread, text, **kwargs)

    b.asb.add_user_message = submit
    if followup:
        call(d, "send", name="team", message="again")
    else:
        call(d, "spawn", name="team", prompt="work", effort="low")
    turn = 2 if followup else 1
    finish_batch(d, "team", turn)
    result = call(d, "result", name="team", turn=turn, verbose=True)
    assert attempts == [MODEL, ALT, THIRD]
    assert [x["model"] for x in b.asb.added] == ([MODEL] if followup else []) + ([THIRD] if accept_third else [])
    if accept_third:
        assert result["status"] == "completed" and result["settings"]["default_substituted_to"] == THIRD
    else:
        assert result["error_code"] == "model_unavailable"
        for model in attempts:
            assert f"{model}: rejected at admission" in result["error"]
        assert result["error"].count("RPC 3") == len(attempts)
        assert f"Invalid effort 'low' for {incompatible}" in result["error"]
        assert f"{blocked}: previously refused" in result["error"]


def test_catalog_order_after_preferred_alternative(dispatcher, tmp_path, monkeypatch):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    preferred = "preferred-worker"
    catalog = [*CATALOG, dict(CATALOG[0], slug=THIRD), dict(CATALOG[0], slug=preferred)]
    b.backend.get_wham_models = Mock(return_value={"models": catalog})
    with monkeypatch.context() as patch:
        clock = Mock()
        patch.setattr(model_health, "time", clock)
        for age, model in [(2, THIRD), (1, preferred)]:
            clock.time.return_value = time.time() - age
            model_health.observe(home, dot_limits.scope(home), model, accepted=True)
    b.asb.script = respond("ok")
    attempts = []
    add = b.asb.add_user_message

    def submit(thread, text, **kwargs):
        model = kwargs["model"]
        attempts.append(model)
        if model in (MODEL, preferred):
            raise ModelUnavailableError("model refused", method="AddUserMessage", rpc_code=3)
        return add(thread, text, **kwargs)

    b.asb.add_user_message = submit
    call(d, "spawn", name="team", prompt="work")
    finish_batch(d, "team")
    assert attempts == [MODEL, preferred, ALT]
    assert [entry["model"] for entry in b.asb.added] == [ALT]


@pytest.mark.parametrize("lost_reply", [False, True])
def test_accepted_or_uncertain_replacement_stops_fallback(dispatcher, tmp_path, lost_reply):
    from test_fix32_f5 import ERROR
    from test_worker_plane import notif

    d, b = dispatcher
    write_auth_json(tmp_path / "home")
    b.backend.get_wham_models = Mock(return_value={"models": [*CATALOG, dict(CATALOG[0], slug=THIRD)]})
    b.asb.script = lambda thread, turn, text: [
        notif("error", threadId=thread, turnId=turn, willRetry=False, error=ERROR)
    ]
    add = b.asb.add_user_message
    attempts = []

    def submit(thread, text, **kwargs):
        model = kwargs["model"]
        attempts.append(model)
        if model == MODEL:
            raise ModelUnavailableError("model refused", method="AddUserMessage", rpc_code=3)
        reply = add(thread, text, **kwargs)
        if lost_reply:
            raise ModelUnavailableError("uncertain reply", method="AddUserMessage", rpc_code=14)
        return reply

    b.asb.add_user_message = submit
    call(d, "spawn", name="team", prompt="work")
    finish_batch(d, "team")
    assert attempts == [MODEL, ALT]
    assert [entry["model"] for entry in b.asb.added] == [ALT]
