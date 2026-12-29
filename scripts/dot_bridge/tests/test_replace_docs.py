# SPDX-License-Identifier: 0BSD
from dot_bridge import recipes, registry


def test_replace_has_callable_cli_and_tool_examples():
    owner = next(s for s in recipes.OWNERS.values() if "compute up" in s["examples"])
    assert owner["examples"]["compute replace"].startswith("compute replace ")
    assert "compute_replace" in owner["tools"]
    assert recipes.ARGUMENTS["compute_replace"].get("lease")
    assert "D/env/compute-replace.json[.lock]" in registry.FILES


def test_replacement_design_lists_the_durable_states_in_order():
    from pathlib import Path
    import re

    from dot_bridge.compute_replace_plan import STAGES

    design = (Path(__file__).resolve().parents[1] / "compute-replace.md").read_text(encoding="utf8")
    assert tuple(re.findall(r"^\| `([a-z]+)` \|", design, re.MULTILINE)) == STAGES
