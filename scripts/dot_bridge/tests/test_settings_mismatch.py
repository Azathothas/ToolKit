# SPDX-License-Identifier: 0BSD
"""GitHub issues 53 and 58 (dot_bridge 0.1.1): requested versus confirmed settings are compared by one function
and reported machine-readably; Dot workers refuse the efforts they cannot run; worker_spawn checks backend rules
before generic field rules."""

from __future__ import annotations

import time

import pytest
from test_agent_tools import call, client
from test_fix_f import finish_batch
from test_qa_blind_fixes import answer_script, make_bundle, write_catalog
from test_worker_plane import FakeAsb

from dot_bridge import dots_workers
from dot_bridge.asb import TurnEvent

pytest_plugins = ["test_agent_tools"]

CATALOG = [
    {
        "slug": "gpt-6.2-astra",
        "default_reasoning_level": "low",
        "supported_reasoning_levels": [
            {"effort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
        ],
    },
    {"slug": "gpt-6.2-sol", "supported_reasoning_levels": [{"effort": e} for e in ("low", "xhigh", "ultra")]},
]


@pytest.fixture
def dots(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    answer_script(asb)
    return make_bundle(asb)


def _wait(a, name):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        ready = call(a, "wait", names=[name], timeout=2)["structuredContent"]["ready"]
        if ready:
            return ready[0]
    raise AssertionError("no completion")


# --- issue 53: one comparison of requested and confirmed settings ---


def test_settings_mismatch_compares_model_effort_and_window():
    from dot_bridge.worker_plane import settings_mismatch

    requested = {"model": "gpt-6.2-astra", "effort": "ultra", "context_window": 872000}
    assert settings_mismatch(requested, {"model": "gpt-6.2-astra", "effort": "xhigh", "context_window": 828400}) == {
        "effort": {"requested": "ultra", "confirmed": "xhigh"}
    }
    assert settings_mismatch(requested, {"model": "gpt-6.2-sol", "effort": None, "context_window": 258400}) == {
        "model": {"requested": "gpt-6.2-astra", "confirmed": "gpt-6.2-sol"},
        "context_window": {"requested": 872000, "confirmed": 258400},
    }
    # Unconfirmed values are not mismatches; equal values in another case are not either.
    assert settings_mismatch(requested, {"effort": None}) == {}
    assert settings_mismatch({"effort": "High"}, {"effort": "high"}) == {}


def test_mid_turn_warning_uses_the_same_comparison():
    requested = {"model": "gpt-6.2-astra", "effort": "persistent", "context_window": 872000}
    update = TurnEvent(type="signal", kind="configurationUpdate", data={"effort": "disabled"})
    assert dots_workers.settings_warning(requested, update) == {
        "settings_mismatch": {"effort": {"requested": "persistent", "confirmed": "disabled"}}
    }
    window = TurnEvent(type="signal", kind="modelContextWindow", data={"model_context_window": 258400})
    assert dots_workers.settings_warning(requested, window)["settings_mismatch"] == {
        "context_window": {"requested": 872000, "confirmed": 258400}
    }
    same = TurnEvent(type="signal", kind="configurationUpdate", data={"effort": "persistent"})
    assert dots_workers.settings_warning(requested, same) is None


def test_a_downgraded_effort_is_flagged_in_every_view(tmp_path, dots):
    # The reporter's evidence: effort high requested, the server confirmed another effort; status completed,
    # fallback false. Before 0.1.2 only the short `confirmed` string differed.
    write_catalog(tmp_path, CATALOG)
    answer_script(dots.asb, effort_update="medium")
    a = client(tmp_path, "host", dots)
    assert not call(a, "spawn", name="w", prompt="Reply with exactly: PONG", backend="dots", effort="high")["isError"]
    page = _wait(a, "w")
    expected = {"effort": {"requested": "high", "confirmed": "medium"}}
    assert page["status"] == "completed" and page["fallback"] is False
    assert page["settings_mismatch"] == expected
    assert "effort_mismatch=high->medium" in page["confirmed"]
    listed = next(x for x in call(a, "list")["structuredContent"]["agents"] if x["name"] == "w")
    assert listed["settings_mismatch"] == expected
    result = call(a, "result", name="w", verbose=True)["structuredContent"]
    assert result["settings_mismatch"] == expected
    assert result["settings"]["confirmed"]["w"]["settings_mismatch"] == expected
    # The ledger books the effort that ran, so group_by=effort is not attributed to the requested one.
    booked = [c.kwargs for c in dots.ledger.record_turn.call_args_list if c.kwargs.get("status") == "completed"]
    assert booked and booked[-1]["effort"] == "medium"
    call(a, "close", name="w")
    a.close()


def test_a_batch_reports_each_assignment_mismatch(tmp_path, dots):
    write_catalog(tmp_path, CATALOG)
    answer_script(dots.asb, effort_update="low")
    a = client(tmp_path, "host", dots)
    tasks = [dict(name="hi", prompt="a", effort="high"), dict(name="lo", prompt="b", effort="low")]
    assert not call(a, "spawn", name="team", prompt="c", backend="dots", assignments=tasks)["isError"]
    # A fast low-effort member alone has no mismatch. Check the complete roster.
    finish_batch(a, "team")
    page = _wait(a, "team")
    assert page["settings_mismatch"] == {"hi": {"effort": {"requested": "high", "confirmed": "low"}}}
    rows = {r["name"]: r for r in page["assignments"]}
    assert rows["hi"]["settings_mismatch"] == {"effort": {"requested": "high", "confirmed": "low"}}
    assert "settings_mismatch" not in rows["lo"]
    call(a, "close", name="team")
    a.close()


@pytest.mark.parametrize(
    ("model", "effort"), [(None, "ultra"), ("gpt-6.2-sol", "ultra"), (None, "persistent"), (None, "Persistent")]
)
def test_efforts_a_dot_worker_cannot_run_are_refused_at_spawn(tmp_path, dots, model, effort):
    # The reporter's steps: worker_spawn(name="a", prompt="Reply with exactly: PONG", effort="ultra"), and
    # model="gpt-6.2-sol" with ultra, and effort="persistent". Live: ultra ran as xhigh, persistent as disabled.
    write_catalog(tmp_path, CATALOG)
    a = client(tmp_path, "host", dots)
    args = dict(name="a", prompt="Reply with exactly: PONG", backend="dots", effort=effort)
    if model:
        args["model"] = model
    bad = call(a, "spawn", **args)
    assert bad["isError"]
    out = bad["structuredContent"]
    assert out["error_code"] == "unsupported_effort"
    assert "not available to Dot workers" in out["error"]
    valid = "low, xhigh" if model else "low, medium, high, xhigh, max"
    assert f"Valid for {model or 'gpt-6.2-astra'}: {valid}." in out["error"]
    assert not dots.asb.forks and not call(a, "list")["structuredContent"]["agents"]
    # An assignment's own effort is checked the same way.
    bad = call(
        a, "spawn", name="b", prompt="p", backend="dots", assignments=[dict(name="b1", prompt="p", effort=effort)]
    )
    assert bad["structuredContent"]["error_code"] == "unsupported_effort"
    a.close()


def test_capabilities_do_not_offer_worker_unsupported_efforts(tmp_path, dots):
    write_catalog(tmp_path, CATALOG)
    a = client(tmp_path, "host", dots)
    caps = call(a, "capabilities")["structuredContent"]
    rows = {m["model"]: m["efforts"] for m in caps["models"]}
    assert rows["gpt-6.2-astra"] == ["low", "medium", "high", "xhigh", "max"]
    assert rows["gpt-6.2-sol"] == ["low", "xhigh"]
    assert set(caps["worker_unsupported_efforts"]) == {"ultra", "persistent"}
    a.close()


# --- issue 58: backend rules before generic field rules ---


def test_workspace_on_a_dot_worker_names_the_backend_rule_first(tmp_path, dots):
    # The reporter's steps: workspace="read" alone asked for workspace_root first; with one it then said
    # Dot workers cannot use active workspace.
    a = client(tmp_path, "host", dots)
    first = call(a, "spawn", name="w1", prompt="Reply PONG", backend="dots", workspace="read")["structuredContent"]
    second = call(
        a, "spawn", name="w2", prompt="Reply PONG", backend="dots", workspace="read", workspace_root=str(tmp_path)
    )["structuredContent"]
    for out in (first, second):
        assert out["error_code"] == "validation_error"
        assert out["error"].startswith("Dot workers cannot use active workspace")
    alone = call(a, "spawn", name="w3", prompt="p", backend="dots", workspace_root=str(tmp_path))["structuredContent"]
    assert alone["error"].startswith("Dot workers cannot use active workspace")
    a.close()


def test_service_tier_default_is_accepted_on_a_dot_worker(tmp_path, dots):
    # The skill says "Omit service_tier or use default"; default was refused before 0.1.2.
    a = client(tmp_path, "host", dots)
    assert not call(a, "spawn", name="t", prompt="p", backend="dots", service_tier="default")["isError"]
    _wait(a, "t")
    fast = call(a, "spawn", name="f", prompt="p", backend="dots", service_tier="fast")["structuredContent"]
    assert fast["error_code"] == "unsupported_service_tier"
    call(a, "close", name="t")
    a.close()


def test_managed_only_and_dots_only_fields_name_the_real_blocker(tmp_path, dots, bundle):
    a = client(tmp_path, "host", dots)
    # Text workers accept outputs. Reject tailnet before reading files.
    out = call(
        a, "spawn", name="o", prompt="p", backend="dots", outputs=["x.txt"], tailnet=True, files=["missing.txt"]
    )["structuredContent"]
    assert out["error"] == "Set environment=managed to use tailnet in worker_spawn."
    # Codex worker: the environment fields need backend=dots, before the workspace_root rule.
    out = call(a, "spawn", name="c", prompt="p", backend="codex", workspace="read", environment="managed")[
        "structuredContent"
    ]
    assert out["error"].startswith("Set backend=dots to use environment")
    a.close()
    a = client(tmp_path, "host", bundle)
    assert not call(a, "spawn", name="c", prompt="p", backend="codex", ephemeral=True, outputs=["x.txt"])["isError"]
    assert _wait(a, "c")["missing_outputs"] == ["x.txt"]
    a.close()
