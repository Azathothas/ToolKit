# SPDX-License-Identifier: 0BSD
"""Admission and compact receipt decisions across the MCP boundary."""

import json
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix21_k1 import interrupted
from test_fix32_f5 import ALT, MODEL
from test_fix34_h3 import refuse_admission
from test_fix36_h7 import before_admission, refused
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import dot_limits, model_health


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("when", ["queued", "attached"])
def test_late_refusal(dispatcher, tmp_path, monkeypatch, replacement, when):
    d, bundle, home = refused(dispatcher, tmp_path)
    other = "gpt-6.2-terra"
    if replacement:
        bundle.backend.get_wham_models = Mock(return_value={"models": [*CATALOG, dict(CATALOG[0], slug=other)]})
    bundle.asb.script = respond("ok")

    def mark_refused():
        model_health.observe(home, dot_limits.scope(home), ALT, accepted=False)

    with before_admission(d, monkeypatch):
        receipt = call(d, "spawn", name="team", prompt="work", effort="low")
        assert receipt["effective_model"] == ALT
        if when == "queued":
            mark_refused()
        else:
            resume = bundle.asb.resume

            def refuse_during_resume(*args, **kwargs):
                mark_refused()
                return resume(*args, **kwargs)

            monkeypatch.setattr(bundle.asb, "resume", refuse_during_resume)
    finish_batch(d, "team")
    result = call(d, "result", name="team", turn=1, verbose=True)
    assert [entry["model"] for entry in bundle.asb.added] == ([other] if replacement else [])
    if replacement:
        assert result["status"] == "completed"
        settings = result["settings"]
        assert settings["refused_model"] == ALT and settings["reason"] == "model_unavailable"
        assert settings["default_substituted_to"] == other
    else:
        assert result["status"] == "failed" and result["error_code"] == "model_unavailable"
        assert all(model in result["error"] for model in (MODEL, ALT))


def test_follow_up_rechecks_inherited_selection(dispatcher, tmp_path, monkeypatch):
    d, bundle, home = refused(dispatcher, tmp_path)
    bundle.asb.script = respond("ok")
    call(d, "spawn", name="team", prompt="first")
    finish_batch(d, "team")
    with before_admission(d, monkeypatch):
        call(d, "send", name="team", message="second")
        model_health.observe(home, dot_limits.scope(home), MODEL, accepted=True)
        model_health.observe(home, dot_limits.scope(home), ALT, accepted=False)
    finish_batch(d, "team", 2)
    assert [item["model"] for item in bundle.asb.added] == [ALT, MODEL]
    settings = call(d, "result", name="team", turn=2, verbose=True)["settings"]
    assert settings["refused_model"] == ALT and settings["default_substituted_to"] == MODEL


def test_admission_lists_rejections(dispatcher, tmp_path):
    d, bundle = dispatcher
    write_auth_json(tmp_path / "home")
    other = "other-low-only"
    bundle.backend.get_wham_models = Mock(return_value={"models": [*CATALOG, dict(CATALOG[1], slug=other)]})
    attempts = refuse_admission(bundle.asb)
    call(d, "spawn", name="team", prompt="work", effort="xhigh")
    finish_batch(d, "team")
    result = call(d, "result", name="team", turn=1, verbose=True)
    assert attempts == [MODEL] and not bundle.asb.added
    assert result["error_code"] == "model_unavailable"
    for candidate in (ALT, other):
        assert f"Invalid effort 'xhigh' for {candidate}" in result["error"]


DECISIONS = (
    "status",
    "outcome",
    "question",
    "question_current",
    "retry_safe",
    "retryable",
    "terminal_state",
    "error_code",
    "error",
    "suggested_action",
    "next_call",
    "next_call_template",
    "next_call_ref",
    "request_key_reusable",
    "retry_after_s",
    "retry_after_ms",
    "generation_state",
    "recovery_wait",
    "pending_operations",
    "settings_warning",
    "settings_mismatch",
    "permitted_actions",
    "superseded_by",
    "outstanding_ranges",
    "partial",
    "ack_gap",
)


@pytest.mark.parametrize("state", ["uncertain", "failed", "recovering", "current", "answered", "completed"])
def test_compact_decisions(dispatcher, monkeypatch, state):
    d, bundle = dispatcher
    if state in ("uncertain", "recovering"):
        _, _, req = interrupted(dispatcher, monkeypatch)
        bundle.asb.listed_turns[req["thread"]] = (
            [] if state == "uncertain" else [{"id": req["turn"], "status": "TURN_STATUS_IN_PROGRESS"}]
        )
        call(d, "adopt", name="team")
        if state == "uncertain":
            inspect = call(d, "result", name="team", verbose=True)["next_call"]
            call(d, "result", **inspect["arguments"])
    else:
        if state == "failed":
            refuse_admission(bundle.asb, always=True)
        bundle.asb.script = respond("Which fruit?")
        call(d, "spawn", name="team", prompt="question", expect_input=state in ("current", "answered"))
        finish_batch(d, "team")
        if state == "answered":
            bundle.asb.script = respond("Thanks")
            call(d, "send", name="team", message="Pear")
            finish_batch(d, "team", 2)

    call(d, "spawn", name="other", prompt="another worker")
    for op, args in [
        ("list", dict(mine=True, compact=True)),
        ("wait", dict(names=["team"], timeout=0, include_text=False)),
    ]:
        reply = tool(d, op, **args)
        full = reply["structuredContent"]
        short = json.loads(reply["content"][0]["text"].splitlines()[-1])
        observed = []
        for group in ("agents", "ready"):
            for row, entry in zip(full.get(group, []), short.get(group, []), strict=True):
                assert (entry["name"], entry["turn"]) == (row["name"], row["turn"])
                assert {k: entry[k] for k in DECISIONS if k in entry} == {k: row[k] for k in DECISIONS if k in row}
                if "detail_call" in row:
                    assert entry["detail_call"] == row["detail_call"]
                if row.keys() - entry.keys():
                    assert entry["detail_call"]["arguments"]["expected_generation_id"] == row["generation_id"]
                if row["name"] == "team":
                    observed.append(row)
        assert observed
        if state in ("recovering", "completed"):
            assert any(r["status"] == state for r in observed)
        if state == "current":
            assert any(
                r.get("question") == "Which fruit?" and r["next_call_template"]["required"] == ["message"]
                for r in observed
            )
        if state == "answered" and op == "wait":
            assert next(r for r in observed if r["turn"] == 1)["question_current"] is False
        if state == "failed" and op == "wait":
            assert any(r.get("outcome") == "worker_failure" for r in observed)
        if state == "uncertain":
            assert any("Do not resend" in r.get("suggested_action", "") for r in observed)
