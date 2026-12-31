import subprocess
import sys

import pytest

from dot_bridge.errors import BridgeError


def test_snapshot_is_pinned_and_reopens(tmp_path):
    from dot_bridge.compute_replace_plan import Plan

    p = Plan(tmp_path)
    first = p.open("old", lambda: [dict(handle="a", generation="g", alias="old")])
    assert first == p.open("old", lambda: pytest.fail("selected again"))
    assert len(set(first["sources"][0]["names"])) == 4
    with pytest.raises(BridgeError, match="old"):
        p.open("--unfit", lambda: [])


@pytest.mark.parametrize("index", range(11))
def test_process_exit_at_durable_border(tmp_path, index):
    from dot_bridge.compute_replace_plan import Plan, STAGES

    p = Plan(tmp_path)
    data = p.open("old", lambda: [dict(handle="a", generation="g", alias="old")])
    item = data["sources"][0]
    item["stage"] = STAGES[index]
    p.save(data)
    script = """
import os, sys
from pathlib import Path
from dot_bridge.compute_replace_plan import Plan, STAGES
p = Plan(Path(sys.argv[1]))
data = p.open("old", lambda: 1/0)
p.advance(data, data["sources"][0])
os._exit(73)
"""
    assert subprocess.run([sys.executable, "-c", script, str(tmp_path)]).returncode == 73
    saved = p.open("old", lambda: pytest.fail("selected again"))["sources"][0]
    assert saved["stage"] == STAGES[index + 1]
    assert saved["names"] == item["names"]


@pytest.mark.parametrize("contents", ["{}", '{"schema":"future","sources":[],"target":"work"}', "broken"])
def test_unreadable_receipt_never_authorizes_a_fresh_batch(tmp_path, contents):
    from dot_bridge.compute_replace_plan import Plan
    from dot_bridge.errors import BridgeError

    p = Plan(tmp_path)
    p.path.write_text(contents)
    with pytest.raises(BridgeError) as exc:
        p.open("work", lambda: pytest.fail("selected again"))
    assert exc.value.code == "invalid_registry"
    assert p.path.read_text() == contents


def test_a_corrected_setup_script_is_the_one_to_replay():
    from dot_bridge.compute_replace_end import setup_digest
    from dot_bridge.errors import BridgeError

    def ended(code):
        return {"phase": "received", "result": {"state": "ended", "exit_code": code}}

    assert setup_digest({"setup_requests": {"a": ended(127), "b": ended(0)}}) == "b"
    for unclear in ({"a": ended(1)}, {"a": ended(0), "b": ended(0)}, {"a": {"phase": "sent"}, "b": ended(0)}):
        with pytest.raises(BridgeError) as exc:
            setup_digest({"setup_requests": unclear})
        assert exc.value.code == "setup_unverified"


def test_independent_names_resume_their_own_candidate_batch(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace as swap

    manager = SimpleNamespace(path=tmp_path / "leases", home=tmp_path, records=lambda: {}, record=lambda _: {})
    monkeypatch.setattr(swap, "snapshot", lambda m, name, visible: [dict(handle=name, alias=name)])
    visits = []

    def interrupted(manager, plan, data, item, say):
        visits.append((item["handle"], item["id"], plan.path))
        raise KeyboardInterrupt

    monkeypatch.setattr(swap, "proceed", interrupted)
    for name in ("first", "second", "first"):
        _, code = swap.command(manager, name, yes=True)
        assert code == 130
    assert visits[0] == visits[2] and visits[0][2] != visits[1][2]


def test_batch_members_have_separate_receipts_and_cannot_be_bought_twice(tmp_path):
    import json
    from dot_bridge.compute_replace_plan import Plan
    from dot_bridge.errors import BridgeError

    plan = Plan.for_target(tmp_path, "--unfit")
    sources = [dict(handle=name, alias=name) for name in ("one", "two")]
    batch = plan.open("--unfit", lambda: sources)
    manifest = json.loads(plan.path.read_text())
    assert len(set(manifest["members"])) == 2 and "sources" not in manifest
    assert plan.read()["sources"] == batch["sources"]
    for item in batch["sources"]:
        assert Plan.by_id(tmp_path, item["id"])[1] == item
        named = Plan.for_target(tmp_path, item["alias"])
        with pytest.raises(BridgeError) as caught:
            named.open(item["alias"], lambda: [item])
        assert caught.value.code == "replacement_pending"


@pytest.mark.parametrize("first,second", [("dev", "dev.dbr"), ("dev.dbr", "dev")])
def test_ssh_spelling_resumes_the_same_named_receipt(tmp_path, first, second):
    from dot_bridge.compute_replace_plan import Plan

    original = Plan.for_target(tmp_path, first)
    data = original.open(first, lambda: [dict(handle="old", alias="dev")])
    resumed = Plan.for_target(tmp_path, second)
    assert resumed.path == original.path
    assert resumed.open(second, lambda: pytest.fail("selected a new batch"))["sources"] == data["sources"]


def test_an_invalid_ssh_name_never_becomes_the_batch_selector(tmp_path):
    from dot_bridge.compute_replace_plan import Plan, canonical_target

    assert canonical_target("--unfit.dbr") != "--unfit"
    assert Plan.for_target(tmp_path, "--unfit.dbr").path != Plan.for_target(tmp_path, "--unfit").path
