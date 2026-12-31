# SPDX-License-Identifier: 0BSD
import subprocess
import sys
from pathlib import Path

from dot_bridge import recipes, registry


SURFACES = """
import sys
from dot_bridge import compute_replace_gate
compute_replace_gate.OFFERED = offered = sys.argv[1]=="open"
from dot_bridge import mcp_compute, recipes, reference
owner = next(s for s in recipes.OWNERS.values() if "compute up" in s["examples"])
assert ("compute replace" in owner["examples"]) == offered
if offered:
    assert owner["examples"]["compute replace"].startswith("compute replace ")
assert ("compute_replace" in owner["tools"]) == offered
assert ("compute_replace" in mcp_compute.TOOLS) == offered
assert ("**Replace a lease**" in reference.COMPUTE) == offered
assert any("compute_replace" in tools for _, tools in reference.TOOL_GROUPS) == offered
"""


def waiting(part):
    """Check the detailed examples in the design document."""
    text = (Path(__file__).resolve().parents[1] / "compute-replace.md").read_text(encoding="utf8")
    return text.split(f"## {part} for users\n")[1].split("\n## ")[0]


def test_replace_has_callable_cli_and_tool_examples():
    # Import-time lists need a fresh process for each gate state.
    for state in ("open", "closed"):
        subprocess.run([sys.executable, "-c", SURFACES, state], check=True, timeout=60)
    assert recipes.ARGUMENTS["compute_replace"].get("lease")
    assert "D/env/compute-replace.json[.lock]" in registry.FILES


def test_replacement_design_lists_the_durable_states_in_order():
    import re

    from dot_bridge.compute_replace_plan import STAGES

    design = (Path(__file__).resolve().parents[1] / "compute-replace.md").read_text(encoding="utf8")
    assert tuple(re.findall(r"^\| `([a-z]+)` \|", design, re.MULTILINE)) == STAGES


def test_access_guide_and_pending_codes_match_the_workflow():
    guide = waiting("Guide").split("**Replace a lease**")[1].split("**When a replacement stops**")[0]
    assert "--dry-run" in guide and "device ID" in guide and "group" in guide
    assert len([line for line in guide.splitlines() if line.strip()]) <= 12
    assert all(len(line.split()) <= 25 for line in guide.splitlines())
    assert {"replacement_group_pending", "replacement_name_propagating"} <= set(registry.FAILURES)


def test_guide_explains_recovery_before_spending():
    guide = waiting("Guide").split("**Replace a lease**")[1].split("**When a replacement stops**")[0]
    for word in (
        "--yes",
        "--end-old",
        "NAME-old",
        "90 minutes",
        "30 minutes",
        "last seconds",
        "compute keep",
        "compute down",
    ):
        assert word in guide


def test_replacement_notes_explain_copy_limits():
    rows = [line for line in waiting("Notes").splitlines() if line.startswith("- ")]
    assert any("hard links within one entry" in row and "modification times" in row for row in rows)
    assert any("archive" in row and "available" in row for row in rows)


def test_replacement_inventory_names_archive_receipts():
    family = registry.FILES["{remote-home}/.cache/dot-bridge/replace-{id}/*.tar"]
    assert "left.tar" in family.purpose and ".receipt" in family.purpose


def test_guide_warns_about_older_shutdown_during_an_open_replacement():
    guide = waiting("Guide")
    assert "0.2.1 and 0.2.2 can retire the source" in guide
    assert "Finish the replacement on the initiating PC" in guide


def test_guide_names_runtime_loss_and_guest_recovery_requirement():
    guide = waiting("Guide").lower()
    for term in ("running programs", "memory", "sessions", "login-time exchange recovery", "deleted disk"):
        assert term in guide


def test_released_guide_covers_cost_scope_and_recovery():
    from dot_bridge.reference import COMPUTE

    section = COMPUTE.split("**Replace a lease**")[1].split("**Move your work")[0]
    for word in (
        "24 minutes",
        "four",
        "half an hour",
        "two",
        "owners",
        "links",
        "modes",
        "times",
        "tailnet",
        "group",
        "keep",
        "quiet",
        "running programs",
        "memory",
        "open sessions",
        "containers",
        "installed packages",
        "home folder",
        "copy_left",
        "--yes",
        "--dry-run",
        "--end-old",
        "compute down CANDIDATE",
        "NAME-old",
    ):
        assert word in section, word
