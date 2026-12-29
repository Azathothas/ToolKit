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


def test_access_guide_and_pending_codes_match_the_workflow():
    from dot_bridge import reference

    guide = reference.COMPUTE.split("**Replace a lease**")[1].split("During measurement")[0]
    assert "--dry-run" in guide and "device ID" in guide and "group" in guide
    assert len([line for line in guide.splitlines() if line.strip()]) <= 12
    assert all(len(line.split()) <= 25 for line in guide.splitlines())
    assert {"replacement_group_pending", "replacement_name_propagating"} <= set(registry.FAILURES)


def test_guide_explains_recovery_before_spending():
    from dot_bridge import reference

    guide = reference.COMPUTE.split("**Replace a lease**")[1].split("During measurement")[0]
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
    from pathlib import Path

    notes = (Path(__file__).resolve().parents[1] / "NOTES-new.md").read_text(encoding="utf8")
    rows = [line for line in notes.splitlines() if line.startswith("- ")]
    assert any("hard link" in row and "separate files" in row for row in rows)
    assert any("archive" in row and "available" in row for row in rows)


def test_replacement_inventory_names_archive_receipts():
    family = registry.FILES["{remote-home}/.cache/dot-bridge/replace-{id}/*.tar"]
    assert "left.tar" in family.purpose and ".receipt" in family.purpose
