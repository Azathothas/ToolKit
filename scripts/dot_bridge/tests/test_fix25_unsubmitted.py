# SPDX-License-Identifier: 0BSD
"""A turn that never ran has no lost files. Its export names the call to repeat."""

import pytest
from test_fix23_h2 import CTX
from test_fix23_h2 import team as team

from dot_bridge import agents

PATHS = ["calc.py", "data.bin"]


def unsent(team, *, code="not_submitted"):
    a, r = team
    r.update(
        status="interrupted",
        captures={"1": {"job": dict(paths=PATHS)}},
        turns=[
            dict(
                turn=1,
                status="interrupted",
                error_code=code,
                error="The owner exited before submission. Repeat the original call.",
                text="",
                retry_spawn=True,
                request_key_reusable=True,
                settings=dict(confirmed={"job": dict(status="interrupted", error_code=code, missing_outputs=PATHS)}),
            )
        ],
    )
    a._save(r)
    return a, r


@pytest.mark.parametrize("args", [{}, {"turn": 1}, {"expected_files": PATHS}, {"allow_partial": True}])
def test_export_of_an_unsent_turn_names_the_call_to_repeat(team, args):
    a, _ = unsent(team)
    with pytest.raises(agents.BridgeError) as failure:
        a._result("job", None, {"export_artifacts": True, **args}, CTX)
    text, details = str(failure.value), failure.value.details
    assert "corrupt" not in text and "independent copy" not in text
    assert "never submitted" in text and "same request_key" in text
    assert details["next_call_template"]["tool"] == "worker_spawn"
    assert details["retry_safe"] is True and details["written"] == []


def test_read_of_an_unsent_turn_reports_no_lost_files(team):
    a, _ = unsent(team)
    page = a._result("job", None, {"turn": 1}, CTX)
    assert page["terminal_state"] == "not_submitted" and page["next_call_template"]["tool"] == "worker_spawn"
    assert "corrupt" not in repr(page) and not page.get("outputs_incomplete")


def test_a_turn_that_ran_still_reports_lost_bytes(team, monkeypatch):
    a, r = team
    item = a.artifacts.collect(r, "job", [], [("calc.py", b"1")])[0]
    r["turns"] = [
        dict(turn=1, status="completed", text="done", settings=dict(confirmed={"job": dict(artifacts=[item])}))
    ]
    a._save(r)
    monkeypatch.setattr(a.artifacts, "available", lambda *args: False)
    with pytest.raises(agents.BridgeError, match="damaged or missing"):
        a._result("job", None, {"export_artifacts": True, "turn": 1}, CTX)
