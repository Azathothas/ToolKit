"""Tests for the naming checker (scripts/dot_bridge/tools/naming_check.py) and its registry.

Each rule is shown to catch a seeded violation in a small synthetic tree written to a temporary folder, allow
markers and upstream literals are shown not to raise false findings, and the baseline ratchet is shown to fail on a
new finding and pass on the baseline. Two tests read the real checkout: the runtime dump of this tree, and the scan
of this tree against its committed baseline (the gate itself). Nothing outside the temporary folder is written.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import naming_check as C  # noqa: E402
import naming_extract as X  # noqa: E402
import naming_registry as R  # noqa: E402
import naming_scan as S  # noqa: E402

REG = R.load(C.REGISTRY)


def before_020():
    """The registry without the rows that tools/rename_020.py applied, for tests that need a rename still to come."""
    reg = copy.deepcopy(REG)
    for row in reg["renames"]["items"]:
        if "rename_020" in row.pop("applied_in", ""):
            row["status"] = "proposed"
    return reg


README = """# Bridge

## Limits

Run up to 4 workers at once.

Bridge limit: up to 4 workers at once per profile (fixed).

Profiles share a fork slot.

## Words

Start a managed worker for the job.

The auth field account_id is the workspace id. Claude Code managed settings stay. The Tailscale control plane runs.

Read `managed_slot` in the record.

Use your Cloudflare account. The account is wrong here.

The aeon_child thread and the `aeon_child` thread.

<!-- naming: allow managed -- fixture: quoting the old word on purpose -->
This paragraph says managed on purpose.

<!-- naming: off -- fixture: a table of retired words -->
| managed | account |
<!-- naming: on -->

<!-- naming: allow plane -->
The plane word has a marker with no reason.
"""

SKILL = """# Skill

Pick the workspace account for this job.
"""

SAMPLE_PY = '''"""Sample module."""

managed_slot = 1
account_id = "x"
managed = 2  # naming: allow managed -- fixture: an allowed identifier


def run(reservation):
    return reservation
'''

PS1 = """param(
    [string]$Command
)
function Invoke-Thing {
    Write-Warn 'The account uses the stock home.'
}
"""


def fake_dump() -> dict:
    def arg(opts, help_text, choices=None, dest=None):
        return {
            "opts": opts,
            "dest": dest or opts[0].lstrip("-").replace("-", "_"),
            "help": help_text,
            "hidden": False,
            "choices": choices,
            "default": None,
            "metavar": None,
            "required": False,
            "kind": "_StoreAction",
        }

    return {
        "schema": "dot-bridge-naming-dump/1",
        "package_file": "",
        "version": "test",
        "cli": [
            {
                "path": "",
                "prog": "dot_bridge",
                "description": "Bridge for tests.",
                "epilog": None,
                "args": [arg(["--json"], "Machine output.")],
                "subs": [
                    {"name": "gateway", "aliases": [], "help": "Run the gateway."},
                    {"name": "delegate", "aliases": [], "help": "Delegate a task to the Dot room."},
                ],
            },
            {
                "path": "gateway",
                "prog": "dot_bridge gateway",
                "description": None,
                "epilog": None,
                "subs": [],
                "args": [
                    arg(["--fallback"], "none (default) or room.", ["none", "room", "subagent"]),
                    arg(["--Bad_Flag"], "A badly cased flag."),
                    arg(["--quiet"], None),
                    arg(["--mode"], "Turn mode.", ["worker", "dots-only"]),
                ],
            },
            {
                "path": "delegate",
                "prog": "dot_bridge delegate",
                "description": None,
                "epilog": None,
                "subs": [],
                "args": [],
            },
        ],
        "mcp": {
            "agent_spawn": {
                "modes": ["stdio/agents"],
                "descriptions": ["Start workers."],
                "properties": {"prompt": {"descriptions": [""], "enum": [], "types": ["string"]}},
            }
        },
        "instructions": {"agents": "For Dot delegation only. Verify the settings."},
        "errors": {
            "ERROR_CODES": {"stream_lost": "Text A.", "weird_code": "Text."},
            "ERROR_ALIASES": {},
            "FAILURES": {"stream_lost": "Text B."},
        },
        "tables": {
            "ENVIRONMENT": {
                "MY_TOOL_VAR": {"reader": "x", "purpose": "y"},
                "DOT_BRIDGE_OK": {"reader": "x", "purpose": "y"},
            },
            "FILES": {},
        },
        "dump_errors": [],
    }


def make_tree(root: Path, readme: str = README) -> Path:
    pkg = root / "scripts/dot_bridge/src/dot_bridge"
    pkg.mkdir(parents=True)
    (pkg / "sample.py").write_text(SAMPLE_PY, encoding="utf-8")
    (pkg / "cli.py").write_text('HELP = "Run the gateway."\n', encoding="utf-8")
    (root / "scripts/dot_bridge/README.md").write_text(readme, encoding="utf-8")
    skill = root / "skills/dot-bridge"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(SKILL, encoding="utf-8")
    cgp = root / "scripts/cg_profile"
    cgp.mkdir(parents=True)
    (cgp / "cg_profile.ps1").write_text(PS1, encoding="utf-8")
    return root


def scan_tree(root: Path, reg: dict = REG, user_skills: Path | None = None) -> S.ScanResult:
    tree = X.Tree("released", root, dump=fake_dump(), dump_source="test dump", user_skills=user_skills)
    return S.scan(reg, tree)


def hits(res: S.ScanResult, rule: str, **where) -> list:
    out = [f for f in res.findings if f.rule == rule]
    for k, v in where.items():
        out = [f for f in out if getattr(f, k) == v]
    return out


@pytest.fixture()
def tree(tmp_path) -> Path:
    return make_tree(tmp_path / "tree")


# ---------------------------------------------------------------------------------------------------- registry


def test_registry_parses_and_validates():
    assert REG["meta"]["schema"] == R.SCHEMA
    errs, _warns, counts = R.validate(REG, C.HELP_AUDIT)
    assert errs == []
    assert counts["terms"] >= 140 and counts["self_ban_hits"] == 0 and counts["fallbacks"] >= 46


def test_generated_plan_keeps_site_evidence_and_open_questions():
    sites = REG["g03_site_decisions"]["items"]
    plan = R.build_docs(REG)["rename_tables"]
    table = plan.split("### G03 per-site decisions", 1)[1].split("### ", 1)[0]
    rendered_rows = [line for line in table.splitlines() if line.startswith("| ")][2:]
    assert len(rendered_rows) == len(sites)
    for site, rendered in zip(sites, rendered_rows, strict=True):
        for key in (
            "predicate",
            "check",
            "caller",
            "code",
            "decision",
            "recovery",
            "action",
            "retry",
            "question",
            "proposal",
            "default",
        ):
            if key in site:
                assert site[key].replace("|", "\\\\|") in rendered
        for field in site.get("carry", []):
            assert field in rendered


def test_registry_copy_has_every_rule_the_checker_names():
    ids = {r["id"] for r in REG["rule"]}
    assert {
        "limit_kind",
        "no_account_scope",
        "credits_statement",
        "no_empty_help",
        "refused_choice_explained",
        "enum_value_case",
        "flag_case",
        "mcp_tool_shape",
        "error_code_shape",
        "one_recovery_text",
        "env_var_prefix",
        "shared_arg_help",
        "upstream_in_code_font",
        "resource_statement",
    } <= ids


def test_validator_catches_seeded_registry_errors():
    reg = copy.deepcopy(REG)
    reg["retired"][0]["say"] = ["no_such_term"]
    next(t for t in reg["term"] if t["id"] == "workspace")["needs_all"] = ["member"]
    rn = next(r for r in reg["renames"]["items"] if r["surface"] == "state_path")
    rn.pop("migration")
    errs = R.validate(reg, run_selfban=False)[0]
    assert any("is not a term or phrase id" in e for e in errs)
    assert any("prerequisite cycle" in e for e in errs)
    assert any("needs a migration" in e for e in errs)


def test_validator_self_ban():
    reg = copy.deepcopy(REG)
    reg["term"][0]["definition"] = "The person who runs managed workers."
    assert any(e.startswith("self-ban") for e in R.validate(reg)[0])


def test_validate_command_exit_codes(tmp_path, capsys):
    assert C.main(["validate"]) == 0
    assert C.main(["--registry", str(tmp_path / "missing.toml"), "validate"]) == 2
    with pytest.raises(SystemExit) as exc:
        C.main(["no-such-command"])
    assert exc.value.code == 2


# ---------------------------------------------------------------------------------------------------- word checks


def test_retired_word_in_prose_and_identifier(tree):
    res = scan_tree(tree)
    prose = hits(res, "R-managed", surface="prose", outcome="error")
    assert any("Start a managed worker" in f.context for f in prose)
    ident = hits(res, "R-managed", surface="py_identifier")
    assert [f.match for f in ident] == ["managed_slot"]
    assert hits(res, "R-reservation", surface="py_identifier", match="reservation")


def test_banned_term_entry(tree):
    res = scan_tree(tree)
    assert hits(res, "B-workspace-1", surface="skill", outcome="error")


def test_findings_carry_file_and_line(tree):
    res = scan_tree(tree)
    f = next(f for f in hits(res, "R-managed", surface="prose") if "Start a managed" in f.context)
    assert f.file == "scripts/dot_bridge/README.md"
    assert README.splitlines()[f.line - 1].startswith("Start a managed worker")
    assert f.symbol == "Words"


def test_upstream_literals_do_not_false_positive(tree):
    res = scan_tree(tree)
    line = next(i for i, ln in enumerate(README.splitlines(), 1) if ln.startswith("The auth field"))
    for rule in ("R-account", "R-managed", "R-plane"):
        assert not [f for f in hits(res, rule, surface="prose") if f.line == line], rule
    # Only the code-font rule may name account_id: it is an upstream literal, never a retired word (red team M5).
    assert not [f for f in res.findings if f.match == "account_id" and f.rule != "upstream_identifier_code_font"]
    assert hits(res, "upstream_identifier_code_font", match="account_id", outcome="error")


def test_code_span_is_a_pending_mention_not_an_error(tree):
    res = scan_tree(tree)
    spans = [f for f in hits(res, "R-managed") if f.match == "managed_slot" and f.surface == "prose"]
    assert spans and all(f.outcome == "pending" for f in spans)


def test_except_applies_to_its_sentence_only(tree):
    res = scan_tree(tree)
    line = next(i for i, ln in enumerate(README.splitlines(), 1) if ln.startswith("Use your Cloudflare"))
    found = [f for f in hits(res, "R-account", surface="prose") if f.line == line]
    assert len(found) == 1 and "wrong" in found[0].context


def test_powershell_message_and_parameter(tree):
    res = scan_tree(tree)
    assert hits(res, "B-profile_home-1", surface="cg_profile_text")
    assert hits(res, "R-account", surface="cg_profile_text")


# ---------------------------------------------------------------------------------------------------- rules


def test_limit_kind(tree):
    res = scan_tree(tree)
    found = hits(res, "limit_kind", surface="prose")
    assert any(f.match == "up to 4" and "Run up to 4" in f.context for f in found)
    assert not any("Bridge limit" in f.context for f in found)


def test_no_account_scope(tree):
    readme_with(tree, "Profiles share one fork per account.\n")
    res = scan_tree(tree)
    assert [f for f in hits(res, "no_account_scope") if f.outcome == "error" and "per account" in f.match]


def test_no_empty_help(tree):
    res = scan_tree(tree)
    assert hits(res, "no_empty_help", surface="cli_help", match="--quiet")
    assert hits(res, "no_empty_help", surface="mcp_text", match="prompt")


def test_flag_and_enum_value_case(tree):
    res = scan_tree(tree)
    assert hits(res, "flag_case", match="--Bad_Flag")
    assert hits(res, "enum_value_case", match="dots-only")
    assert not hits(res, "enum_value_case", match="worker")


def test_refused_choice_explained(tree):
    res = scan_tree(tree)
    assert hits(res, "refused_choice_explained", match="subagent", outcome="error")


def test_after_rules_are_pending(tree):
    res = scan_tree(tree, before_020())
    assert hits(res, "mcp_tool_shape", match="agent_spawn", outcome="pending")
    assert hits(res, "error_code_shape", match="weird_code", outcome="pending")
    assert hits(res, "env_var_prefix", match="MY_TOOL_VAR", outcome="pending")
    assert not hits(res, "env_var_prefix", match="DOT_BRIDGE_OK")
    assert hits(res, "credits_statement", match="agent_spawn", outcome="pending")
    assert hits(res, "shared_arg_help", match="--json", outcome="pending")


def test_one_recovery_text(tree):
    res = scan_tree(tree)
    assert hits(res, "one_recovery_text", match="stream_lost", outcome="error")


def test_review_rules(tree):
    res = scan_tree(tree)
    code_font = hits(res, "upstream_in_code_font", outcome="review")
    assert len(code_font) == 1 and code_font[0].match == "aeon_child"
    assert hits(res, "resource_statement", match="agent_spawn", outcome="review")


def test_installed_skill_copy(tree, tmp_path):
    installed = tmp_path / "installed"
    (installed / "dot-bridge").mkdir(parents=True)
    (installed / "dot-bridge/SKILL.md").write_text(SKILL + "\nAn edit.\n", encoding="utf-8")
    res = scan_tree(tree, user_skills=installed)
    assert hits(res, "installed_skill_equals_repo", match="differs from the repo copy")


def test_applied_rename_becomes_strict(tree):
    reg = before_020()
    next(r for r in reg["renames"]["items"] if r["id"] == "RN-0201")["status"] = "applied"
    res = scan_tree(tree, reg)
    assert hits(res, "rename_applied", match="agent_spawn", outcome="error")
    assert hits(res, "mcp_tool_shape", match="agent_spawn", outcome="error")


# ---------------------------------------------------------------------------------------------------- allow markers


def test_allow_markers(tree):
    res = scan_tree(tree)
    lines = README.splitlines()
    allowed = next(i for i, ln in enumerate(lines, 1) if ln.startswith("This paragraph says managed"))
    table = next(i for i, ln in enumerate(lines, 1) if ln.startswith("| managed"))
    no_reason = next(i for i, ln in enumerate(lines, 1) if ln.startswith("The plane word"))
    assert not [
        f
        for f in res.findings
        if f.file.endswith("README.md") and f.line in (allowed, table) and f.rule.startswith("R-")
    ]
    assert [f for f in hits(res, "R-plane", surface="prose") if f.line == no_reason]
    assert not [f for f in hits(res, "R-managed", surface="py_identifier") if f.match == "managed"]
    markers = hits(res, "allow_marker")
    assert {f.match for f in markers} == {"managed", "off", "plane (no reason: not honoured)"}
    assert all(f.outcome == "error" for f in markers)


# ---------------------------------------------------------------------------------------------------- ratchet


def cli(tree: Path, tmp_path: Path, *extra: str) -> int:
    dump = tmp_path / "dump.json"
    if not dump.exists():
        dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    return C.main(
        [
            *extra[:1],
            "--root",
            str(tree),
            "--tree",
            "released",
            "--dump",
            str(dump),
            "--baseline",
            str(tmp_path / "baseline.json"),
            *extra[1:],
        ]
    )


def test_ratchet_fails_on_new_and_passes_on_baseline(tree, tmp_path, capsys):
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1  # no baseline yet: every error finding is new
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "seeded test debt of the fixture tree") == 0
    assert (
        cli(tree, tmp_path, "baseline", "--init", "--reason", "again, a second first baseline") == 2
    )  # never overwrites a baseline
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0
    data = json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
    assert data["schema"] == C.BASELINE_SCHEMA and all(
        e["reason"] == "seeded test debt of the fixture tree" for e in data["entries"]
    )

    readme = tree / "scripts/dot_bridge/README.md"
    readme.write_text("\n\n\n" + README, encoding="utf-8")  # unrelated line shift: fingerprints hold
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0

    readme.write_text(README + "\n## New\n\nA standalone thing.\n", encoding="utf-8")
    capsys.readouterr()
    assert cli(tree, tmp_path, "scan", "--json") == 1
    out = json.loads(capsys.readouterr().out)
    assert [f["rule"] for f in out["findings"]] == ["R-standalone"] and out["counts"]["new"] == 1

    readme.write_text(
        README.replace("Start a managed worker", "Start a managed worker. Start a managed one"), encoding="utf-8"
    )
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1  # same fingerprint, higher count

    # A rule-wide accept needs --all (red team M3); a short reason is refused.
    assert cli(tree, tmp_path, "baseline", "--accept", "R-managed", "--reason", "accepted in test") == 2
    assert cli(tree, tmp_path, "baseline", "--accept", "R-managed", "--all", "--reason", "ok") == 2
    assert cli(tree, tmp_path, "baseline", "--accept", "R-managed", "--all", "--reason", "accepted in test") == 0
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0
    readme.write_text(README.replace("Start a managed worker for the job.", "Start a worker."), encoding="utf-8")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0  # fewer findings never fail
    assert cli(tree, tmp_path, "baseline", "--shrink") == 0
    after = json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
    assert len(after["entries"]) < len(data["entries"]) + 1
    assert not [
        e for e in after["entries"] if e["rule"] == "R-managed" and e["symbol"] == "Words" and e["match"] == "managed"
    ]


def test_new_allow_marker_fails_until_accepted(tree, tmp_path):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "seeded test debt of the fixture tree") == 0
    sample = tree / "scripts/dot_bridge/src/dot_bridge/sample.py"
    sample.write_text(
        SAMPLE_PY + "x_managed = 3  # naming: allow managed -- fixture: second marker\n", encoding="utf-8"
    )
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    assert cli(tree, tmp_path, "baseline", "--accept", "allow_marker", "--reason", "reviewed") == 2
    assert (
        cli(tree, tmp_path, "baseline", "--accept", "allow_marker", "--all", "--reason", "reviewed marker in test") == 0
    )
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0


def test_diff_lists_review_findings_on_changed_lines(tree, tmp_path, capsys):
    import subprocess

    def git(*a):
        subprocess.run(["git", "-C", str(tree), *a], check=True, capture_output=True)

    git("init", "-q")
    git("-c", "user.name=t", "-c", "user.email=t@example.org", "add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "base")
    readme = tree / "scripts/dot_bridge/README.md"
    readme.write_text(README + "\nThe host answers.\n", encoding="utf-8")
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "seeded test debt of the fixture tree") == 0
    capsys.readouterr()
    assert cli(tree, tmp_path, "scan", "--diff", "HEAD", "--json") == 0  # review findings never fail
    out = json.loads(capsys.readouterr().out)
    line = len((README + "\nThe host answers.\n").splitlines())
    review = [f for f in out["findings"] if f["outcome"] == "review"]
    assert review and {(f["rule"], f["line"]) for f in review} == {("R-host-bare", line)}


def test_inventory_fails_when_a_capability_disappears(tree, tmp_path, capsys):
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    inv = tmp_path / "inventory.json"
    base = ["inventory", "--root", str(tree), "--tree", "released", "--dump", str(dump), "--inventory", str(inv)]
    assert C.main([*base, "--write"]) == 0
    assert C.main(base) == 0
    smaller = fake_dump()
    smaller["cli"][1]["args"] = [a for a in smaller["cli"][1]["args"] if a["opts"] != ["--quiet"]]
    smaller["cli"][1]["args"][0]["choices"] = ["none", "room"]  # the refused choice must stay offered
    dump.write_text(json.dumps(smaller), encoding="utf-8")
    capsys.readouterr()
    assert C.main(base) == 1
    out = capsys.readouterr().out
    assert "REMOVED: options gateway --quiet" in out and "REMOVED: choices gateway --fallback=subagent" in out
    reg_file = tmp_path / "terms.toml"
    text = C.REGISTRY.read_text(encoding="utf-8")
    reg_file.write_text(text, encoding="utf-8")
    assert C.main(["--registry", str(reg_file), *base]) == 1


def test_inventory_accepts_an_applied_rename(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(C, "load_registry", lambda path: before_020())
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    inv = tmp_path / "inventory.json"
    base = ["inventory", "--root", str(tree), "--tree", "released", "--dump", str(dump), "--inventory", str(inv)]
    assert C.main([*base, "--write"]) == 0
    renamed = fake_dump()
    renamed["mcp"] = {"worker_spawn": renamed["mcp"]["agent_spawn"]}
    dump.write_text(json.dumps(renamed), encoding="utf-8")
    assert C.main(base) == 1
    reg = before_020()
    next(r for r in reg["renames"]["items"] if r["id"] == "RN-0201")["status"] = "applied"
    assert C.explained("agent_spawn", reg) == "RN-0201"
    assert C.explained("agent_spawn.prompt", reg) == "RN-0201"
    assert C.explained("gateway --quiet", reg) is None


def test_cannot_run_exit_codes(tree, tmp_path):
    assert C.main(["scan", "--root", str(tmp_path / "missing")]) == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert C.main(["scan", "--root", str(empty), "--static"]) == 2
    assert cli(tree, tmp_path, "baseline", "--shrink") == 2  # no baseline file to shrink
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    assert C.main(["scan", "--root", str(tree), "--dump", str(bad)]) == 2


def test_static_fallback_reads_help_from_source(tmp_path):
    root = make_tree(tmp_path / "tree")
    (root / "scripts/dot_bridge/src/dot_bridge/cli.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--x', help='Start a managed worker.')\n",
        encoding="utf-8",
    )
    res = S.scan(REG, X.Tree("released", root))
    assert any(f.surface == "cli_help" and f.rule == "R-managed" for f in res.findings)
    assert any("static fallback" in n for n in res.notes)


# ---------------------------------------------------------------------------------------------------- round 6 red team
# Each test seeds one case of the round 6 red team report (redteam-checker.md, redteam-spec.md RT-17) and shows it
# now fails, or that a legitimate case still passes.


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def readme_with(tree: Path, extra: str) -> None:
    write(tree, "scripts/dot_bridge/README.md", README + "\n" + extra)


def baseline_entries(tmp_path: Path) -> list:
    return json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))["entries"]


REASON = "seeded test debt of the fixture tree"
SEEDED = len(README.splitlines())  # lines after this are what a test appended


def test_h1_hand_edited_baseline_fails(tree, tmp_path, capsys):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", REASON) == 0
    path = tmp_path / "baseline.json"
    clean = path.read_text(encoding="utf-8")
    readme_with(tree, "A standalone thing.\n")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    data = json.loads(clean)
    capsys.readouterr()
    res = scan_tree(tree)
    fp = next(f.fingerprint for f in res.findings if f.rule == "R-standalone")
    data["entries"].append({"fingerprint": fp, "count": 1})  # the red team's hand edit: no other field
    path.write_text(json.dumps(data), encoding="utf-8")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    assert "missing or bad" in capsys.readouterr().out
    data["entries"][-1] = dict(data["entries"][0], fingerprint=fp)  # every field, but the fingerprint lies
    path.write_text(json.dumps(data), encoding="utf-8")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    assert "does not recompute" in capsys.readouterr().out
    data = json.loads(clean)
    data["tree"] = "dogfood"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 2  # a baseline of another tree is refused


def test_h1_growth_since_merge_base_needs_a_real_reason(tree, tmp_path, capsys):
    import subprocess

    def git(*a):
        subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@example.org", *a], check=True)

    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    base = tree / "baseline.json"
    args = ["--root", str(tree), "--tree", "released", "--dump", str(dump), "--baseline", str(base)]
    args += ["--baseline-base", "HEAD"]
    assert C.main(["baseline", *args, "--init", "--reason", REASON]) == 0
    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    readme_with(tree, "A standalone thing.\n")
    fp = next(f.fingerprint for f in scan_tree(tree).findings if f.rule == "R-standalone")
    f = next(f for f in scan_tree(tree).findings if f.fingerprint == fp)
    data = json.loads(base.read_text(encoding="utf-8"))
    entry = {k: getattr(f, k) for k in ("fingerprint", "rule", "surface", "file", "symbol", "match")}
    data["entries"].append(dict(entry, count=1, reason=" "))
    base.write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    assert C.main(["scan", *args, "--show", "none"]) == 1
    out = capsys.readouterr().out
    assert "is not a real reason" in out and "BASELINE GROWTH (1 entries" in out
    data["entries"][-1]["reason"] = "the operator accepted this standalone mention on review"
    base.write_text(json.dumps(data), encoding="utf-8")
    assert C.main(["scan", *args, "--show", "none"]) == 0
    assert "R-standalone" in capsys.readouterr().out.split("BASELINE GROWTH")[1]  # grown entries are listed


def test_h2_marker_syntax_in_code_span_or_fence_is_text(tree):
    readme_with(
        tree,
        "Write `<!-- naming: off -- reason -->` to skip a block.\n\n```\n<!-- naming: off -- quoted -->\n```\n\n"
        "Each managed worker runs in a VM.\n",
    )
    res = scan_tree(tree)
    assert not [m for m in hits(res, "allow_marker") if m.match == "off" and m.line > SEEDED]
    assert [f for f in hits(res, "R-managed", surface="prose") if "Each managed worker" in f.context]


def test_h2_off_without_on_is_an_error_and_does_not_blind(tree):
    readme_with(tree, "<!-- naming: off -- quoting upstream output -->\n\nEach managed worker runs in a VM.\n")
    res = scan_tree(tree)
    assert (
        hits(res, "allow_marker_valid", outcome="error") and "unclosed off" in hits(res, "allow_marker_valid")[0].match
    )
    assert [f for f in hits(res, "R-managed", surface="prose") if "Each managed worker" in f.context]


def test_h2_a_longer_off_region_is_a_new_fingerprint(tree, tmp_path):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", REASON) == 0
    write(
        tree,
        "scripts/dot_bridge/README.md",
        README.replace("| managed | account |\n", "| managed | account |\n| vm |\n"),
    )
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    write(tree, "scripts/dot_bridge/README.md", README.replace("<!-- naming: on -->\n", ""))
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1  # deleting the on: an unclosed off (strict)


def test_h3_unclosed_fence_fails_and_the_rest_is_still_read(tree):
    readme_with(tree, "```text\n\n## Later\n\nEach Dot worker runs in a VM and holds one account.\n")
    res = scan_tree(tree)
    assert hits(res, "extraction_coverage", outcome="error", level="strict")
    assert [f for f in hits(res, "R-vm", surface="prose") if f.symbol == "Later"]


def test_h3_unparseable_python_fails(tree):
    write(tree, "scripts/dot_bridge/src/dot_bridge/broken.py", "def broken(:\n    pass\n")
    res = scan_tree(tree)
    assert [f for f in hits(res, "extraction_coverage") if f.file.endswith("broken.py") and "does not parse" in f.match]


def test_h3_a_failed_dump_section_exits_2(tree, tmp_path):
    broken = fake_dump()
    broken["dump_errors"] = ["mcp: RuntimeError: listings failed"]
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(broken), encoding="utf-8")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 2


def test_h3_coverage_drop_fails_until_recorded(tree, tmp_path, capsys):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", REASON) == 0
    assert "coverage" in json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
    write(tree, "skills/dot-bridge/SKILL.md", "# Skill\n" + "\n\n".join(f"Line {i} of the skill." for i in range(40)))
    assert cli(tree, tmp_path, "baseline", "--coverage", "--reason", "the skill grew in this test case") == 0
    write(tree, "skills/dot-bridge/SKILL.md", "# Skill\n")
    capsys.readouterr()
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    assert "COVERAGE DROPS" in capsys.readouterr().out
    assert cli(tree, tmp_path, "baseline", "--shrink") == 1  # a drop is not a fix: shrink refuses
    assert cli(tree, tmp_path, "baseline", "--coverage", "--reason", "the skill was cut down on purpose") == 0
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0


def test_h4_quoted_words_that_are_not_identifiers_fail(tree):
    readme_with(tree, "Each fork holds one `account` and one `VM`.\n")
    dump = fake_dump()
    dump["cli"][1]["args"][0]["help"] = "Forks per 'account' in one 'VM'."
    res = S.scan(REG, X.Tree("released", tree, dump=dump, dump_source="test dump"))
    assert hits(res, "R-account", surface="prose", match="account", outcome="error")
    assert hits(res, "R-vm", surface="cli_help", match="VM", outcome="error")
    spans = [f for f in hits(res, "R-managed") if f.match == "managed_slot" and f.surface == "prose"]
    assert spans and all(f.outcome == "pending" for f in spans)  # a real identifier a rename will change


def test_h5_json_keys_messages_py_prose_tables_and_scripts(tree):
    write(
        tree,
        "scripts/dot_bridge/src/dot_bridge/seed_out.py",
        "def main(_emit):\n"
        '    _emit({"vm_count": 1, "account_slots": 2, "managed": True}, as_json=True)\n'
        '    print("Started a managed worker in a VM for this account.")\n'
        '    raise ValueError("No managed slot is free in this VM.")\n',
    )
    write(tree, "scripts/dot_bridge/src/dot_bridge/capabilities.py", 'CAP = "Managed slots, env start, VM pool."\n')
    write(tree, "scripts/dot_bridge/install.ps1", "Write-Host 'Pick the managed account for this VM.'\n")
    write(tree, "skills/AGENTS.md", "Use a managed worker in a VM.\n")
    write(tree, "scripts/dot_bridge/tests/fixtures/naming/seed.json", '{"account_slots": 1, "account_id": "x"}\n')
    dump = fake_dump()
    dump["tables"]["ENVIRONMENT"]["DOT_BRIDGE_OK"]["purpose"] = "Caps the forks per account in a VM."
    res = S.scan(REG, X.Tree("released", tree, dump=dump, dump_source="test dump"))
    by = {(f.surface, f.file.rsplit("/", 1)[-1]) for f in res.findings if f.rule.startswith(("R-", "B-"))}
    assert ("json_field", "seed_out.py") in by and ("cli_message", "seed_out.py") in by
    assert ("prose", "capabilities.py") in by and ("script_text", "install.ps1") in by
    assert ("skill", "AGENTS.md") in by and ("json_field", "seed.json") in by
    assert hits(res, "R-account", surface="table_text")
    assert not [f for f in res.findings if f.match == "account_id" and f.rule.startswith("R-")]


def test_h6_shared_options_per_path_and_exact_renames(tree, tmp_path, capsys):
    dump = fake_dump()
    dump["cli"][1]["shared_args"] = [{"opts": ["--json"], "dest": "as_json", "choices": None}]
    inv = C.inventory_of(dump)
    assert "gateway --json" in inv["options"]  # a shared parent option is listed under each path
    reg = before_020()
    reg["renames"]["items"].append(
        {"id": "RN-1099", "group": "G10", "term": "dot", "surface": "cli_name", "from": ["list"], "to": ["dot list"]}
        | {"status": "applied"}
    )
    now = {"commands": ["dot list"], "options": []}
    assert C.explained("list", reg, "commands", now) == "RN-1099"
    assert C.explained("backups list", reg, "commands", now) is None  # no substring match
    assert C.explained("list", reg, "commands", {"commands": []}) is None  # the new spelling must exist
    assert C.explained("exec-recorder --listen", reg, "options", now) is None


def test_m1_no_runtime_dump_without_static_exits_2(tree, tmp_path):
    assert C.main(["scan", "--root", str(tree), "--show", "none"]) == 2  # no venv, no --dump, no --static
    args = C.build_parser().parse_args(["scan", "--root", str(tree), "--static"])
    t = C.resolve_tree(REG, args)
    assert C.default_baseline(t, args).name == "baseline-released-static.json"


def test_m2_shrink_refuses_partial_scans(tree, tmp_path):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", REASON) == 0
    assert cli(tree, tmp_path, "baseline", "--shrink", "--surface", "prose") == 2
    base = ["baseline", "--root", str(tree), "--tree", "released", "--static"]
    assert C.main([*base, "--baseline", str(tmp_path / "baseline.json"), "--shrink"]) == 2


@pytest.mark.parametrize("tree_name", ["released", "dogfood"])
def test_m3_accept_lists_findings_and_refuses_scope_debt(tree, tmp_path, capsys, tree_name):
    def run(*args):
        return cli(tree, tmp_path, *args, "--tree", tree_name)

    assert run("baseline", "--init", "--reason", REASON) == 0
    readme_with(tree, "Start a standalone thing.\n\nCap the forks per account.\n")
    capsys.readouterr()
    assert run("baseline", "--accept", "R-standalone", "--all", "--reason", "reviewed in this test") == 0
    out = capsys.readouterr().out
    assert "accepting 1 findings" in out and "scripts/dot_bridge/README.md:" in out
    assert run("baseline", "--accept", "no_account_scope", "--all", "--reason", REASON) == 1
    message = "nothing to accept" if tree_name == "released" else "never accepted"
    assert message in capsys.readouterr().out
    fp = next(f.fingerprint for f in scan_tree(tree).findings if f.rule == "limit_kind" and "Cap the" in f.context)
    assert run("baseline", "--accept", fp, "--reason", "one fingerprint, reviewed") == 0
    assert run("baseline", "--accept", fp, "--reason", "   ") == 2


def test_m4_pending_findings_are_ratcheted(tree, tmp_path):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", REASON) == 0
    grown = fake_dump()
    grown["tables"]["ENVIRONMENT"]["SEED_FORK_LIMIT"] = {"reader": "x", "purpose": "Caps forks."}
    grown["errors"]["ERROR_CODES"]["SeedForkBusy"] = "Busy."
    (tmp_path / "dump.json").write_text(json.dumps(grown), encoding="utf-8")
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    res = S.scan(REG, X.Tree("released", tree, dump=grown, dump_source="test dump"))
    assert hits(res, "env_var_prefix", match="SEED_FORK_LIMIT", outcome="pending")
    assert hits(res, "error_code_case", match="SeedForkBusy", outcome="error")


def test_m5_multi_word_literals_need_their_owner(tree):
    readme_with(
        tree,
        "Bridge managed settings decide the fork slots.\n\n"
        "The account_id names the workspace member.\n\nAn EnvironmentConfig is the running container.\n",
    )
    res = scan_tree(tree)
    assert [f for f in hits(res, "R-managed", surface="prose") if "Bridge managed settings" in f.context]
    assert not [f for f in hits(res, "R-managed", surface="prose") if "Claude Code managed" in f.context]
    pairs = {f.match for f in hits(res, "upstream_wrong_pairing", outcome="review")}
    assert {"account_id", "EnvironmentConfig"} <= pairs


def test_m6_heading_rename_rekeys_and_duplicate_constants_do_not_move_help(tree, tmp_path, capsys):
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", REASON) == 0
    write(tree, "scripts/dot_bridge/README.md", README.replace("## Words", "## Words and names"))
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    capsys.readouterr()
    assert cli(tree, tmp_path, "baseline", "--rekey", "--reason", "heading renamed in this test") == 0
    assert "->" in capsys.readouterr().out
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0
    loc = X.Locator(
        {
            "a.py": X.PyFile("a.py", [], [], [], [], [], [("Run the gateway.", 3)], [], [], [], {}),
            "b.py": X.PyFile("b.py", [], [], [], [], [], [("Run the gateway.", 9)], [], [], [], {}),
        }
    )
    assert loc.text("Run the gateway.", near="b.py") == ("b.py", 9)


def test_m7_t57_never_fails(tree, tmp_path):
    t57 = tmp_path / "t57"
    write(t57, "naming/r4/NAMING-RULES.md", "Quote `<!-- naming: off -->` here.\n\n<!-- naming: off -- quoted -->\nx\n")
    write(t57, "compute/DESIGN.md", "Each managed worker runs in a VM. Use `agent_spawn`.\n\n```\nunclosed\n")
    res = S.scan(REG, X.Tree("released", tree, dump=fake_dump(), dump_source="test dump", t57=t57))
    assert not [f for f in res.findings if f.file.startswith("t57/") and f.outcome in ("error", "pending")]
    assert [f for f in res.findings if f.file.startswith("t57/")]


def test_l1_marker_on_the_physical_line_of_wrapped_help(tree):
    src = (
        "import argparse\np = argparse.ArgumentParser()\np.add_argument(\n    '--x',\n    help=(\n"
        "        'First line of help. '\n        'Second line names the account.'MARK\n    ),\n)\n"
    )
    dump = fake_dump()
    dump["cli"][1]["args"].append(dict(dump["cli"][1]["args"][0], opts=["--x"], dest="x", choices=None))
    dump["cli"][1]["args"][-1]["help"] = "First line of help. Second line names the account."
    write(tree, "scripts/dot_bridge/src/dot_bridge/cli.py", src.replace("MARK", ""))
    res = S.scan(REG, X.Tree("released", tree, dump=dump, dump_source="test dump"))
    found = [f for f in hits(res, "R-account", surface="cli_help") if "Second line" in f.context]
    assert [f.line for f in found] == [7]  # the physical line of the word, not the first line of the constant
    write(tree, "scripts/dot_bridge/src/dot_bridge/cli.py", src.replace("MARK", "  # naming: allow account -- test"))
    res = S.scan(REG, X.Tree("released", tree, dump=dump, dump_source="test dump"))
    assert not [f for f in hits(res, "R-account", surface="cli_help") if "Second line" in f.context]


def test_l2_word_marker_does_not_silence_a_frozen_rule(tree):
    readme_with(tree, "<!-- naming: allow account -- seeded word marker -->\nCap the forks per account.\n")
    res = scan_tree(tree)
    assert [f for f in hits(res, "no_account_scope") if f.line > SEEDED]
    assert not [f for f in hits(res, "R-account", surface="prose") if f.line > SEEDED]


def test_l3_unknown_marker_word_is_reported(tree):
    readme_with(tree, "<!-- naming: allow acount -- seeded typo -->\nPick an account.\n")
    res = scan_tree(tree)
    assert [f for f in hits(res, "allow_marker_valid", outcome="error") if "acount" in f.match]


def test_l4_unicode_look_alikes_and_hidden_characters(tree):
    readme_with(
        tree, "Pick the \u0430ccount in a V\u041c.\n\nOne acc\u200bount per profile.\n\nStart a managed\u00a0worker.\n"
    )
    res = scan_tree(tree)
    assert len(hits(res, "mixed_script_word")) >= 3
    assert len([f for f in hits(res, "R-account", surface="prose") if f.line > SEEDED]) >= 2
    assert [f for f in hits(res, "R-vm", surface="prose") if f.line > SEEDED]
    assert [f for f in hits(res, "B-dot_worker-1", surface="prose") if f.line > SEEDED]


def test_l6_surface_limits_markers_and_diff_with_show_none(tree, tmp_path, capsys):
    res = S.scan(REG, X.Tree("released", tree, dump=fake_dump(), dump_source="test dump"), {"prose"})
    assert not hits(res, "allow_marker")
    assert C.show_set(["none"], True) == {"review"}


def test_l7_tree_detected_by_folder_name(tmp_path):
    root = make_tree(tmp_path / "dogfood")
    assert C.detect_tree(REG, root) == "dogfood"


def test_rt17_docs_folder_is_out_of_scope_and_history_is_info(tree):
    write(tree, "docs/conventions/wsl.md", "Each managed worker runs in a VM for this account.\n")
    reg = copy.deepcopy(REG)
    reg["checker"]["scope"] = reg["checker"]["scope"] + ["docs/HISTORY/"]
    next(s for s in reg["surface"] if s["id"] == "prose")["sources"].append("released/docs/**/*.md")
    write(tree, "docs/HISTORY/old.md", "Each managed worker runs in a VM.\n")
    res = scan_tree(tree, reg)
    assert not [f for f in res.findings if f.file.startswith("docs/") and f.outcome != "info"]
    assert not [f for f in res.findings if f.file.startswith("docs/conventions")]
    assert any("out of scope" in n for n in res.notes)


def test_rt17_strict_fails_even_when_baselined(tree, tmp_path):
    readme_with(tree, "Profiles share one fork per account.\n")
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    common = ["--root", str(tree), "--tree", "released", "--dump", str(dump), "--baseline", str(tmp_path / "b.json")]
    assert C.main(["baseline", *common, "--init", "--reason", REASON]) == 0
    assert C.main(["scan", *common, "--show", "none"]) == 1  # 'per account' in README: strict, never held


def test_rt17_n5_worker_holding_a_lease_handle_fails(tree):
    write(
        tree,
        "scripts/dot_bridge/src/dot_bridge/seed_lease.py",
        "import secrets\n\n\ndef make():\n    worker = 'env-' + secrets.token_hex(16)\n    lease = 'env-' + 'a' * 32\n"
        "    return {'worker': f'env-{lease}', 'lease': lease}\n",
    )
    write(tree, "scripts/dot_bridge/tests/test_seed.py", "def test_x():\n    run(worker='env-' + 'b' * 32)\n")
    res = scan_tree(tree)
    found = {(f.file.rsplit("/", 1)[-1], f.line) for f in hits(res, "lease_handle_in_worker", outcome="error")}
    assert found == {("seed_lease.py", 5), ("seed_lease.py", 7), ("test_seed.py", 2)}


def test_checker_help_says_which_commands_write():
    text = C.build_parser().format_help()
    assert "Read-only except baseline and docs --write" not in text and "inventory --write" in text
    sub = C.build_parser()._subparsers._group_actions[0].choices
    assert "own baseline" in sub["scan"].format_help() and "partial scan" in sub["baseline"].format_help()
    assert "never fail" in sub["scan"].format_help()


def test_committed_trees_have_baselines_and_inventories():
    for name in ("released", "dogfood", "c10a", "rel020"):
        assert (C.NAMING / f"baseline-{name}.json").exists(), name
        assert (C.NAMING / f"inventory-{name}.json").exists(), name
    assert list((C.PACKAGE / "tests/fixtures/naming").glob("*.json"))  # golden fixtures feed json_field


# ---------------------------------------------------------------------------------------------------- this checkout


def test_runtime_dump_of_this_checkout():
    dump, source = X.run_dump(C.REPO, Path(sys.executable))
    assert dump["dump_errors"] == []
    assert len(dump["cli"]) > 50 and len(dump["mcp"]) > 20 and dump["errors"]["ERROR_CODES"]


def test_this_checkout_has_no_drift_beyond_its_baseline(capsys):
    """The gate: a new naming finding in this tree, or a count above the committed baseline, fails here."""
    code = C.main(["scan", "--show", "failing"])
    out = capsys.readouterr().out
    assert code == 0, out[-4000:]


def test_this_checkout_keeps_every_capability(capsys):
    """No command, option, choice, MCP tool, error code, environment variable or state path of this tree may
    disappear from the committed inventory without an applied rename."""
    code = C.main(["inventory"])
    assert code == 0, capsys.readouterr().out[-4000:]


@pytest.mark.parametrize("name", ["dogfood", "c10a"])
def test_compute_line_has_no_drift_beyond_its_baseline(name, capsys):
    """The compute line's gate (red team L7): its committed baseline holds its tree. Skipped where that worktree is
    not checked out (another PC)."""
    root = Path(REG["roots"].get(name, ""))
    if not (root / "scripts/dot_bridge/.venv").exists():
        pytest.skip(f"{name} tree not present at {root}")
    code = C.main(["scan", "--tree", name, "--root", str(root), "--show", "failing"])
    assert code == 0, capsys.readouterr().out[-4000:]


# ---------------------------------------------------------------------------------------------------- spec v3 port
# The checks spec v3 added to the round 6 validator (r6/checks/validate.py), ported into naming_registry.


AUDIT = R.load(C.HELP_AUDIT)["finding"]


def v3_errors(reg: dict, findings: list | None = None, inventory: dict | None = None) -> list:
    return R.spec_v3_checks(reg, AUDIT if findings is None else findings, inventory)[0]


def test_v3_registry_passes_and_counts_requires():
    errs, nreq = R.spec_v3_checks(REG, AUDIT, json.loads((C.NAMING / "inventory-released.json").read_text())["items"])
    assert errs == [] and nreq == 23 and len(AUDIT) == 115


def test_v3_rename_target_already_exists():  # RT-07
    reg = copy.deepcopy(REG)
    rn = next(r for r in reg["renames"]["items"] if r["id"] == "RN-0706")
    rn["to"] = ["DOT_BRIDGE_SUPERVISE_EFFORT", "DOT_BRIDGE_SUPERVISE_SESSION_EFFORT"]
    assert any("RN-0706" in e and "already exists today" in e for e in v3_errors(reg))
    reg = copy.deepcopy(REG)
    rn = next(r for r in reg["renames"]["items"] if r["id"] == "RN-0702")
    rn["to"] = ["--backend-api-url", "fork_concurrency"]
    assert any("RN-0702" in e and "old name of RN-0703" in e for e in v3_errors(reg))


def test_v3_rename_target_in_the_parser_dump():  # RT-07, against the tree's runtime inventory
    reg = before_020()
    rn = next(r for r in reg["renames"]["items"] if r["id"] == "RN-0201")
    rn["to"] = ["dot_project_run"] + rn["to"][1:]  # an MCP tool that exists today, not one RN-0201 moves
    inv = {"mcp_tools": ["dot_project_run"], "options": ["gateway --quiet"], "error_codes": [], "env_vars": []}
    assert any("RN-0201" in e and "runtime inventory" in e for e in v3_errors(reg, inventory=inv))
    assert not [e for e in v3_errors(REG, inventory=inv) if "runtime inventory" in e]


def test_v3_help_requires():  # RT-16
    audit = copy.deepcopy(AUDIT)
    next(x for x in audit if x["id"] == "P10").pop("requires")
    assert any("help finding P10" in e and "RN-0201" in e for e in v3_errors(before_020(), audit))
    audit = copy.deepcopy(AUDIT)
    audit[0]["requires"] = ["RN-9999"]
    assert any("RN-9999 is not a rename id" in e for e in v3_errors(before_020(), audit))
    ok = [dict(AUDIT[0], id="X1", proposed="List the Dots of the member this profile is signed in as.")]
    ok[0].pop("requires", None)
    assert not [e for e in v3_errors(REG, ok) if "X1" in e]


def test_v3_one_setting_one_stem():  # RT-07
    reg = copy.deepcopy(REG)
    next(s for s in reg["settings"]["items"] if s["stem"] == "spawn_effort")["env_var"] = "DOT_BRIDGE_DEFAULT_EFFORT"
    assert any("setting spawn_effort" in e and "stem" in e for e in v3_errors(reg))


def test_v3_lease_class_never_says_dot():  # decision D05
    reg = copy.deepcopy(REG)
    en = next(e for e in reg["enums"]["items"] if e["id"] == "lease_class")
    en["values"].append({"value": "dot_draft", "status": "defined", "help": "x"})
    assert any("never by a Dot" in e for e in v3_errors(reg))


def test_v3_banned_entries_desktop_and_agents_md():  # decision D03, RT-17
    lits = R.upstream_literals(REG)
    desk = next(e for e in R.entries(REG) if e["key"] == "B-chatgpt_desktop-2")
    assert R.entry_hits(REG, desk, "Open the Codex app.", "cli_help", lits)
    assert not R.entry_hits(REG, desk, "Open ChatGPT Desktop.", "cli_help", lits)
    agent = next(e for e in R.entries(REG) if e["key"] == "B-agent-1")
    assert not R.entry_hits(REG, agent, "Remove the managed AGENTS.md block.", "cli_help", lits)
    assert R.entry_hits(REG, agent, "Stop the managed agent.", "cli_help", lits)


def test_v3_split_error_codes_have_prefixes():  # RT-01
    reg = copy.deepcopy(REG)
    next(r for r in reg["renames"]["items"] if r["id"] == "RN-0301")["to"][1] = "capacity_cooldown"
    assert any("RN-0301" in e and "no registered prefix" in e for e in R.validate(reg, run_selfban=False)[0])


def test_scope_rule_is_strict_on_released_and_frozen_on_compute_lines():
    rule = next(r for r in REG["rule"] if r["id"] == "no_account_scope")
    assert R.rule_enforcement(rule, "released") == "strict"
    assert all(R.rule_enforcement(rule, tree) == "frozen" for tree in ("dogfood", "c10a"))
    assert "frozen" in REG["checker"]["enforce_levels"] and "dot_computer" in REG["checker"]["error_prefixes"]


@pytest.mark.parametrize(
    "schema, lost",
    [
        ({"turn": {"type": "integer"}, "path": {}, "mode": {"enum": ["a"]}}, []),
        # The input itself, its type, its choices and its description are what a client reads.
        ({"path": {}, "mode": {"enum": ["a"]}}, ["turn"]),
        ({"turn": {"minimum": 1}, "path": {}, "mode": {"enum": ["a"]}}, ["turn.type"]),
        ({"turn": {"type": "integer"}, "path": {}, "mode": {}}, ["mode"]),
        # Without a type, a client sends text.
        ({"turn": {}, "path": {}, "mode": {"enum": ["a"]}}, ["turn"]),
    ],
)
def test_a_dropped_limit_of_an_input_is_no_lost_field(schema, lost):
    def listing(properties):
        return {"tools": [{"name": "one", "inputSchema": {"type": "object", "properties": properties}}]}

    old = {"turn": {"type": "integer", "minimum": 1}, "path": {"type": "string"}, "mode": {"enum": ["a"]}}
    missing = C.missing_fixture_fields(listing(old), listing(schema), REG)
    assert {path.split(".properties.")[1] for path in missing} >= set(lost) and bool(missing) == bool(lost)
    # The same loss outside an input schema is a lost field.
    assert C.missing_fixture_fields({"turn": {"minimum": 1}}, {"turn": {}}, REG)


def test_released_fixture_keys_follow_applied_renames(tree):
    filename = "scripts/dot_bridge/tests/fixtures/naming/sample.json"
    write(tree, filename, '{"rows": [{"fallback_plane": "example"}]}')
    reg = copy.deepcopy(REG)
    rename = next(row for row in reg["renames"]["items"] if row["id"] == "RN-0408")

    def findings():
        result = S.scan(reg, X.Tree("released", tree, dump=fake_dump()), {"json_field"})
        return [(f.rule, f.outcome) for f in result.findings if f.file == filename]

    assert findings() == [("R-plane", "info")]
    rename["status"] = "applied"
    assert ("rename_applied", "error") in findings()
    write(tree, filename, '{"rows": [{"fallback_turn_route": "example"}]}')
    assert ("rename_applied", "error") not in findings()


def test_released_golden_outputs():
    # The fixtures of this checkout describe its own tree: released on main, rel020 on release/0.2.0.
    assert C.main(["fixtures"]) == 0
    # A refresh must never pin the current package digest or skill stamp again.
    folder = Path(__file__).parent / "fixtures" / "naming"
    gateway = json.loads((folder / "gateway-status-port-18426.json").read_text(encoding="utf-8"))
    assert gateway["checkout_version"] == "1.2.3+" + "ab" * 32
    agents = json.loads((folder / "worker_list.json").read_text(encoding="utf-8"))["success"]
    assert agents["structuredContent"]["server_version"] == "1.2.3+" + "ab" * 6
    assert json.loads(agents["content"][0]["text"]) == agents["structuredContent"]


def test_the_golden_outputs_do_not_ask_how_the_temporary_folder_is_named(tmp_path, monkeypatch):
    """On some computers it is a link or, on Windows, a short name such as C:/Users/RUNNER~1."""
    place, link = tmp_path / "place", tmp_path / "link"
    place.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(place), str(link))
    else:
        link.symlink_to(place, target_is_directory=True)
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(link))
    assert C.main(["fixtures"]) == 0


def test_fixture_writer_requires_matching_applied_rename_at_same_depth(tmp_path):
    original = {"command": "sample", "value": {"rows": [{"message": "hello"}, {"worker": "identity"}]}}
    current = copy.deepcopy(original)
    current["value"]["rows"][1] = {"holder": "identity"}
    assert C.compare_fixtures(tmp_path, {"sample": original}, {}, True) == 0
    rename = {"from": ["worker"], "to": ["holder"], "status": "proposed", "surface": "json_field"}
    registry = {"renames": {"items": [rename]}}
    assert C.compare_fixtures(tmp_path, {"sample": current}, registry, True) == 1
    assert C.compare_fixtures(tmp_path, {"sample": original}, registry) == 0
    rename["status"] = "applied"
    assert C.missing_fixture_fields(original["value"], {"rows": [{"message": "hello"}], "holder": "identity"}, registry)
    assert C.compare_fixtures(tmp_path, {"sample": current}, registry, True) == 0
    assert C.compare_fixtures(tmp_path, {"sample": current}, registry) == 0
    current["value"]["rows"].reverse()
    assert C.compare_fixtures(tmp_path, {"sample": current}, registry) == 1
    assert C.compare_fixtures(tmp_path, {}, registry, True) == 1


@pytest.mark.parametrize("replacement", ["removed", None, [], ["dot_bridge"], "dot_bridge"])
def test_one_gateway_pool_cannot_lose_its_command(tmp_path, replacement):
    name = "compute-list-offline"
    fixture = Path(__file__).parent / "fixtures" / "naming" / f"{name}.json"
    prior = json.loads(fixture.read_text(encoding="utf-8"))
    committed = [(name, copy.deepcopy(prior))]
    command = prior.pop("_fixture")["command"]
    pool, other = [row for row in prior["resources"] if row["kind"] == "gateway_pool"]
    assert pool["action_argv"] and other["action_argv"]
    assert pool["name"] == "sample" and other["name"] == "team"
    pool["renamed_argv"] = pool.pop("action_argv")
    if replacement != "removed":
        pool["action_argv"] = replacement
    current = {name: {"command": command, "value": prior}}
    target = tmp_path / fixture.name
    target.write_bytes(fixture.read_bytes())
    assert C.compare_fixtures(tmp_path, current, {}) == 1
    assert C.compare_fixtures(tmp_path, current, {}, write=True) == 1
    assert target.read_bytes() == fixture.read_bytes()
    # Even a manually refreshed working copy must fail against the committed contract.
    target.write_text(json.dumps({"_fixture": {"command": command}, **prior}), encoding="utf-8")
    assert C.compare_fixtures(tmp_path, current, {}, committed=committed) == 1
    assert C.compare_fixtures(tmp_path, current, {}, write=True, committed=committed) == 1


def test_replacing_snapshot_with_changed_formatter_still_checks_committed_fields(tmp_path):
    formatter = {"command": "sample", "value": {"holder": "sample"}}
    previous = [("sample", {"_fixture": {"command": "sample"}, "worker": "sample"})]
    assert C.compare_fixtures(tmp_path, {"sample": formatter}, {}, True) == 0
    assert C.compare_fixtures(tmp_path, {"sample": formatter}, {}, committed=previous) == 1
    assert C.compare_fixtures(tmp_path, {}, {}, committed=previous) == 1


# ---------------------------------------------------------------------------------------------------- 0.2.0 tree
# rel020 is release/0.2.0: the compute line with main merged, where the G02-G19 renames are applied.


def test_rel020_is_a_registered_tree_with_its_own_files():
    assert "rel020" in C.TREE_NAMES and "rel020" in X.TREES and "rel020" in C.FIXTURE_TREES
    assert R.tree_reads(REG, "rel020") == ("rel020", "released", "dogfood", "c10a")
    assert R.tree_lines(REG, "rel020") == ("rel020", "dogfood", "c10a")
    assert R.baseline_base(REG, "rel020") == "release/0.2.0" and R.baseline_base(REG, "released") == "main"
    assert R.tree_reads(REG, "released") == ("released",)
    for name in ("baseline", "inventory"):
        data = json.loads((C.NAMING / f"{name}-rel020.json").read_text(encoding="utf-8"))
        assert data["tree"] == "rel020"


def test_rel020_reads_the_sources_of_every_line_it_merges(tree):
    relay = tree / "scripts/dot_bridge/cloud_worker/relay"
    relay.mkdir(parents=True)
    (relay / "main.go").write_text('package main\n\nconst header = "X-Dot-Plane"\n', encoding="utf-8")
    merged = X.Tree("rel020", tree, dump=fake_dump(), dump_source="test dump")
    X.set_scope(REG, merged)
    released = X.Tree("released", tree, dump=fake_dump(), dump_source="test dump")
    X.set_scope(REG, released)
    go = [p.name for p in X.source_files(REG, "relay_protocol", merged)]
    assert go == ["main.go"] and X.source_files(REG, "relay_protocol", released) == []  # compute-line pattern
    assert [p.name for p in X.source_files(REG, "skill", merged)] == ["SKILL.md"]  # released-only pattern
    # One file read once, although three tree names of the pattern map to the same root.
    assert len(X.source_files(REG, "py_identifier", merged)) == len(X.source_files(REG, "py_identifier", released))


def test_rel020_is_held_by_compute_line_entries_not_released_only_ones(tree):
    readme_with(tree, "Boot the guest from the colab-vm kit.\n")
    merged = S.scan(REG, X.Tree("rel020", tree, dump=fake_dump(), dump_source="test dump"))
    released = scan_tree(tree)
    assert hits(merged, "B-guest_kit-1") and not hits(released, "B-guest_kit-1")  # roots = [dogfood, c10a]
    assert hits(released, "B-guest-1") and not hits(merged, "B-guest-1")  # roots = [released]


def test_merged_tree_tables_name_known_trees():
    reg = copy.deepcopy(REG)
    reg["checker"]["tree_reads"] = {"rel020": ["released", "nowhere"], "ghost": ["released"]}
    reg["checker"]["tree_lines"] = {"rel020": ["rel020"]}
    errs = R.validate(reg, run_selfban=False)[0]
    assert "[checker].tree_reads.rel020: nowhere is not another tree" in errs
    assert "[checker].tree_reads: unknown tree ghost" in errs
    assert "[checker].tree_lines.rel020: rel020 is not another tree" in errs


def test_a_compute_checkout_is_known_by_its_code_under_any_name(tmp_path):
    root = make_tree(tmp_path / "some-topic")
    assert C.detect_tree(REG, root) == "released"
    (root / "scripts/dot_bridge/src/dot_bridge/mcp_compute.py").write_text("", encoding="utf-8")
    assert C.detect_tree(REG, root) == "rel020"


def test_an_advisory_tree_lists_new_findings_without_failing(tree, tmp_path, capsys):
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    base = tmp_path / "baseline.json"
    args = ["--root", str(tree), "--tree", "rel020", "--dump", str(dump), "--baseline", str(base)]
    assert C.main(["baseline", *args, "--init", "--reason", REASON]) == 0
    readme = tree / "scripts/dot_bridge/README.md"
    readme.write_text(README + "\n## New\n\nA standalone thing.\n", encoding="utf-8")
    capsys.readouterr()
    assert C.main(["scan", *args, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and [f["rule"] for f in out["findings"]] == ["R-standalone"]
    # A file that cannot be read whole still fails.
    readme.write_text(README + "\n```\nnever closed\n", encoding="utf-8")
    assert C.main(["scan", *args, "--show", "none"]) == 1


def test_a_management_command_may_name_its_launcher_file_only():
    def missing(new):
        return C.missing_fixture_fields({"action_argv": ["dot_bridge", "pool", "remove", "a"]}, new, {})

    assert not missing({"action_argv": ["tool/dot_bridge.cmd", "pool", "remove", "a"]})
    assert missing({"action_argv": ["tool/dot_bridge.cmd", "pool", "remove", "b"]})
    assert missing({"action_argv": ["tool/other.cmd", "pool", "remove", "a"]})
    assert missing({"action_argv": []})


def test_rename_targets_are_checked_against_the_tree_they_apply_to():
    inventory = json.loads((C.NAMING / "inventory-rel020.json").read_text(encoding="utf-8"))["items"]
    assert v3_errors(REG, inventory=inventory) == []  # RN-1902 and RN-1903 are applied: R2 built them
    reg = copy.deepcopy(REG)
    row = next(r for r in reg["renames"]["items"] if r["id"] == "RN-1903")
    row["status"] = "proposed"
    assert any("RN-1903" in e and "compute_status" in e for e in v3_errors(reg, inventory=inventory))
    released = json.loads((C.NAMING / "inventory-released.json").read_text(encoding="utf-8"))["items"]
    assert not any("RN-1903" in e for e in v3_errors(reg, inventory=released))


def test_validate_reads_the_inventory_of_the_named_tree(capsys):
    assert C.main(["validate", "--tree", "rel020", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["tree"] == "rel020"


def test_rel020_capabilities_include_every_earlier_line():
    """0.2.0 keeps every command, option, choice, MCP tool, property, error code, env var and state path of the
    released line and of both compute lines (the additive rule)."""
    # State files, no capability: one receipt for each key replaced the rolling index of 0.1.17.
    retired = {"D/room-replies.good.json", "D/room-replies.json", "D/room-replies.lock"}
    merged = json.loads((C.NAMING / "inventory-rel020.json").read_text(encoding="utf-8"))["items"]
    table = json.loads((C.NAMING / "renames-020.json").read_text(encoding="utf-8"))["capabilities"]
    for name in ("released", "dogfood", "c10a"):
        earlier = json.loads((C.NAMING / f"inventory-{name}.json").read_text(encoding="utf-8"))["items"]
        for kind, items in earlier.items():
            now = {table.get(kind, {}).get(item, item) for item in items} - {""}
            assert not now - set(merged.get(kind, [])) - retired, (name, kind)


def test_fixture_records_a_nonzero_exit_code(tmp_path):
    outputs = {"refusal": {"command": "dot_bridge sample --json", "value": {"code": "x"}, "exit_code": 1}}
    assert C.compare_fixtures(tmp_path, outputs, {}, write=True) == 0
    saved = json.loads((tmp_path / "refusal.json").read_text(encoding="utf-8"))
    assert saved["_fixture"] == {"command": "dot_bridge sample --json", "exit_code": 1}
    outputs["refusal"]["exit_code"] = 0  # the same reply with another exit code is another contract
    assert C.compare_fixtures(tmp_path, outputs, {}) == 1


def test_compute_line_fixtures_cover_the_deferred_read_commands():
    folder = Path(__file__).parent / "fixtures" / "naming"
    commands = {json.loads(p.read_text(encoding="utf-8"))["_fixture"]["command"] for p in folder.glob("*.json")}
    if "compute_status" not in commands and C.detect_tree(REG, C.REPO) != "rel020":
        pytest.skip("the compute-line fixtures belong to the 0.2.0 tree")
    for prefix in ("compute status", "compute guest", "compute reap"):
        assert any(c.startswith(f"dot_bridge {prefix} ") for c in commands), prefix
    assert {"guest", "status", "ident"} <= {w for c in commands if "compute guest" in c for w in c.split()}
    assert {"compute_list", "compute_status", "compute_reap"} <= commands


def test_removing_a_boolean_input_constraint_preserves_the_option():
    def listing(schema):
        return {"tools": [{"name": "dot_delegate", "inputSchema": {"properties": {"ephemeral": schema}}}]}

    prior = listing({"type": "boolean", "const": True})
    assert not C.missing_fixture_fields(prior, listing({"type": "boolean"}), {})
    assert C.missing_fixture_fields(prior, listing({"type": "string"}), {})
    assert C.missing_fixture_fields(prior, {"tools": []}, {})
    assert C.missing_fixture_fields({"data": {"type": "boolean", "const": True}}, {"data": {"type": "boolean"}}, {})


@pytest.mark.parametrize(
    "tool, prop, flag",
    [
        ("unrelated", "ephemeral", True),
        ("dot_delegate", "unrelated", True),
        ("dot_delegate", "ephemeral", False),
        ("unrelated", "unrelated", False),
    ],
)
def test_other_removed_boolean_constants_are_reported(tool, prop, flag):
    def listing(schema):
        return {"tools": [{"name": tool, "inputSchema": {"properties": {prop: schema}}}]}

    assert C.missing_fixture_fields(listing({"type": "boolean", "const": flag}), listing({"type": "boolean"}), {})
