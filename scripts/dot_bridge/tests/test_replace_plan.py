import subprocess
import sys

import pytest


def test_snapshot_is_pinned_and_reopens(tmp_path):
    from dot_bridge.compute_replace_plan import Plan

    p = Plan(tmp_path)
    first = p.open("old", lambda: [dict(handle="a", generation="g", alias="old")])
    assert first == p.open("old", lambda: pytest.fail("selected again"))
    assert len(set(first["sources"][0]["names"])) == 4
    with pytest.raises(Exception, match="old"):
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
