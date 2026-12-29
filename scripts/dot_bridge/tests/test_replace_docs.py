# SPDX-License-Identifier: 0BSD
from dot_bridge import recipes, registry


def test_replace_has_callable_cli_and_tool_examples():
    owner = next(s for s in recipes.OWNERS.values() if "compute up" in s["examples"])
    assert owner["examples"]["compute replace"].startswith("compute replace ")
    assert "compute_replace" in owner["tools"]
    assert recipes.ARGUMENTS["compute_replace"].get("lease")
    assert "D/env/compute-replace.json[.lock]" in registry.FILES
