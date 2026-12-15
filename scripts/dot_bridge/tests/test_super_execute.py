# SPDX-License-Identifier: 0BSD
"""tests/test_super_execute.py - offline tests using the supplied session envelopes.

Command: python -m pytest -q tests/test_super_execute.py
Not run because tool access was unavailable. Live session implementations could
not be inspected independently of the supplied excerpt.
"""

import hashlib
import importlib.util
import json
import sys
from concurrent.futures import CancelledError
from copy import deepcopy
from pathlib import Path
from threading import Barrier, Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest


@pytest.fixture
def execute(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    (source,) = (
        p
        for p in root.rglob("supervise.py")
        if not any(x.startswith(".") or x in {"build", "site-packages"} for x in p.relative_to(root).parts)
    )
    protocol = SimpleNamespace(
        lead_prompt=lambda s: f"{s['phase']} {s['round']}",
        decide=lambda s, text: json.loads(text),
        worker_prompt=lambda s, t: f"worker {t['prompt']}",
        evidence=json.loads,
    )
    from dot_bridge import registry

    monkeypatch.setitem(sys.modules, "_super_test.registry", registry)
    monkeypatch.setitem(sys.modules, "_super_test.supervise_protocol", protocol)
    spec = importlib.util.spec_from_file_location("_super_test.supervise", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.execute


@pytest.fixture
def s(tmp_path):
    return dict(
        v=1,
        job_id="job-1",
        root=str(tmp_path),
        objective="test",
        project_ids=["a", "b"],
        phase="plan",
        round=0,
        pending=[],
        results=[],
        usage={},
        report="",
    )


def task(i, project="a"):
    return dict(id=i, project_id=project, prompt=str(i))


def lead(tasks, report=""):
    return dict(
        status="completed",
        text=json.dumps([tasks, report]),
        usage=dict(input_tokens=2, output_tokens=1, total_tokens=3),
    )


def row(request):
    return dict(
        project_id=request["project_id"],
        status="completed",
        text=json.dumps(dict(ok=True, summary=request["prompt"], tests="pass")),
        usage={"total_tokens": 1},
    )


def batch(requests, **kwargs):
    return {"results": [row(r) for r in reversed(requests)]}


def sessions(*answers):
    return SimpleNamespace(run=Mock(side_effect=answers), fanout=Mock(side_effect=batch))


def test_execution_flags_checkpoints_usage_and_done(execute, s):
    tasks = [task(1), task(2, "b")]
    api = sessions(lead(tasks), lead([], "Finished"))
    api.fanout.side_effect = lambda requests, **kw: dict(
        **batch(requests), usage=dict(input_tokens=10, output_tokens=4, total_tokens=14)
    )
    event = Event()
    saved = []
    execute(api, s, lambda: saved.append(deepcopy(s)), event)

    name = "svlead-" + hashlib.sha256(b"job-1").hexdigest()[:16]
    common = dict(ephemeral=True)
    flags = dict(model=None, effort="medium", workspace="off", workspace_base=None, cancel_event=event, **common)
    assert api.run.call_args_list == [call(name, "plan 0", **flags), call(name, "review 0", **flags)]
    worker_flags = dict(
        workspace_base=Path(s["root"]),
        workspace="write",
        max_workers=4,
        default_model=None,
        default_effort="medium",
        cancel_event=event,
    )
    assert api.fanout.call_count == 2
    api.fanout.assert_has_calls(
        [
            call([dict(project_id="a", prompt="worker 1", **common)], **worker_flags),
            call([dict(project_id="b", prompt="worker 2", **common)], **worker_flags),
        ],
        any_order=True,
    )
    assert [(x["phase"], len(x["pending"]), len(x["results"])) for x in saved] == [
        ("work", 2, 0),
        ("work", 1, 1),
        ("work", 0, 2),
        ("review", 0, 2),
        ("done", 0, 2),
    ]
    (first,) = saved[1]["results"]
    assert first in s["results"]
    assert saved[1]["pending"] == [t for t in tasks if t["id"] != first["id"]]
    assert saved[1]["usage"] == dict(input_tokens=12, output_tokens=5, total_tokens=17)
    assert saved[2]["usage"] == dict(input_tokens=22, output_tokens=9, total_tokens=31)
    assert sorted(s["results"], key=lambda r: r["id"]) == [
        dict(**t, round=0, ok=True, summary=f"worker {t['id']}", tests="pass") for t in tasks
    ]
    assert s["usage"] == dict(input_tokens=24, output_tokens=10, total_tokens=34)
    assert s["report"] == "Finished"
    event.set()
    execute(SimpleNamespace(), s, Mock(side_effect=AssertionError), event)


def test_failure_evidence_selective_retries_and_cap(execute, s):
    api = sessions(
        lead([task(1), task(2, "b")]),
        lead([task(3, "b")], "retry"),
        lead([task(4, "b")], "again"),
        lead([task(5)], "Unresolved"),
    )

    def lane(requests, **kwargs):
        (request,) = requests
        if request["prompt"] == "worker 1":
            result = dict(project_id="a", status="failed", error="private" * 1000)
        elif request["prompt"] == "worker 2":
            result = dict(project_id="b", status="completed", text="invalid", usage={"total_tokens": True})
        else:
            return batch(requests)
        return {"results": [result]}

    api.fanout.side_effect = lane
    saved = []
    execute(api, s, lambda: saved.append(deepcopy(s)), None)
    calls = [[(r["project_id"], r["prompt"]) for r in c.args[0]] for c in api.fanout.call_args_list]
    assert sorted(calls[:2]) == [[("a", "worker 1")], [("b", "worker 2")]]
    assert calls[2:] == [[("b", "worker 3")], [("b", "worker 4")]]
    outcomes = [(r["id"], r["round"], r["ok"]) for r in s["results"]]
    assert sorted(outcomes[:2]) == [(1, 0, False), (2, 0, False)]
    assert outcomes[2:] == [(3, 1, True), (4, 2, True)]
    assert all(r["tests"] == "Unknown" for r in s["results"][:2])
    assert "private" not in json.dumps(saved)
    assert s["usage"] == dict(input_tokens=8, output_tokens=4, total_tokens=14, missing=2)
    assert s["phase"] == "done" and s["round"] == 2 and not s["pending"]
    assert "Unresolved" in s["report"] and "exhausted" in s["report"]
    assert [(x["round"], x["report"]) for x in saved if x["phase"] == "review"] == [(0, ""), (1, "retry"), (2, "again")]


def test_rolling_fifo_lanes_and_serial_saves(execute, s):
    api = sessions(lead([task(1), task(2, "b"), task(3), task(4, "b")]), lead([], "ok"))
    slow_started, refilled = Event(), Event()
    owner = get_ident()
    checkpointed = set()

    def save():
        assert get_ident() == owner
        checkpointed.update(t["id"] for t in s["results"])

    def lane(requests, **kwargs):
        (request,) = requests
        i = int(request["prompt"].split()[-1])
        if i == 1:
            assert slow_started.wait(5)
        elif i == 2:
            slow_started.set()
            assert refilled.wait(5)
        elif i == 3:
            assert 1 in checkpointed and 2 not in checkpointed
            refilled.set()
        elif i == 4:
            assert 2 in checkpointed
        return batch(requests)

    api.fanout.side_effect = lane
    execute(api, s, save, None)
    assert checkpointed == {1, 2, 3, 4}
    assert api.fanout.call_count == 4


@pytest.mark.parametrize("failure", [RuntimeError("transport"), CancelledError()])
def test_drain_completed_lane_and_resume_work(execute, s, failure):
    s.update(phase="work", pending=[task(1), task(2, "b"), task(3)])
    failed = Event()
    saved = []

    def lane(requests, **kwargs):
        (request,) = requests
        if request["project_id"] == "a":
            failed.set()
            raise failure
        assert failed.wait(5)
        return batch(requests)

    api = sessions()
    api.fanout.side_effect = lane
    with pytest.raises(type(failure)):
        execute(api, s, lambda: saved.append(deepcopy(s)), None)
    resumed = saved[-1]
    assert resumed["phase"] == "work"
    assert resumed["pending"] == [task(1), task(3)]
    assert [r["id"] for r in resumed["results"]] == [2]
    api = sessions(lead([], "recovered"))
    execute(api, resumed, lambda: None, None)
    assert [c.args[0][0]["prompt"] for c in api.fanout.call_args_list] == ["worker 1", "worker 3"]
    assert [r["id"] for r in resumed["results"]] == [2, 1, 3]
    assert resumed["usage"]["total_tokens"] == 6


def test_cancellation_partial_batch_and_review_restart(execute, s):
    event = Event()
    event.set()
    api = sessions(lead([task(1), task(2, "b")]))
    with pytest.raises(CancelledError):
        execute(api, s, lambda: None, event)
    api.run.assert_not_called()
    event.clear()
    saved = []

    dispatched = Barrier(2, action=event.set, timeout=5)

    def partial(requests, **kwargs):
        (request,) = requests
        dispatched.wait()
        if request["project_id"] == "b":
            return {"results": [dict(project_id="b", status="cancelled")]}
        return batch(requests)

    api.fanout.side_effect = partial
    with pytest.raises(CancelledError):
        execute(api, s, lambda: saved.append(deepcopy(s)), event)
    s = saved[-1]
    assert s["pending"] == [task(2, "b")]
    assert [r["id"] for r in s["results"]] == [1]
    event.clear()
    api = sessions(dict(lead([]), text="malformed"))
    with pytest.raises(ValueError):
        execute(api, s, lambda: saved.append(deepcopy(s)), event)
    assert api.fanout.call_args.args[0][0]["project_id"] == "b"
    s = saved[-1]
    assert s["phase"] == "review" and not s["pending"]
    assert len(s["results"]) == 2 and s["usage"]["total_tokens"] == 8
    api = sessions(lead([], "accepted"))
    execute(api, s, lambda: None, None)
    api.fanout.assert_not_called()
    assert api.run.call_args.args[1] == "review 0"
    assert s["phase"] == "done" and s["report"] == "accepted"
    assert s["usage"]["total_tokens"] == 11


@pytest.mark.parametrize(
    "reply",
    [
        lead([]),
        lead([task(1, "foreign")]),
        dict(lead([]), text="bad"),
        dict(lead([]), status="failed"),
    ],
)
def test_invalid_lead_is_resumable(execute, s, reply):
    api = sessions(reply)
    saved = []
    with pytest.raises(ValueError):
        execute(api, s, lambda: saved.append(deepcopy(s)), None)
    api.fanout.assert_not_called()
    assert saved[-1]["phase"] == "plan" and not saved[-1]["pending"]
    assert saved[-1]["usage"]["total_tokens"] == 3


def test_cancel_after_plan_before_dispatch(execute, s):
    event = Event()
    api = sessions(lead([task(1)]))
    with pytest.raises(CancelledError):
        execute(api, s, event.set, event)
    api.fanout.assert_not_called()
    assert s["phase"] == "work" and s["pending"] == [task(1)]


def test_reject_unassigned_checkpoint_task(execute, s):
    s.update(phase="work", pending=[task(1, "foreign")])
    api = sessions()
    with pytest.raises(ValueError):
        execute(api, s, lambda: None, None)
    api.fanout.assert_not_called()
