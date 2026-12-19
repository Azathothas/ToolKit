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

README = """# Bridge

## Limits

Run up to 4 workers at once.

Bridge limit: up to 4 workers at once per profile (fixed).

Profiles share one fork per account.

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
    Write-Warn 'Uses the stock home of this account.'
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
    assert not [f for f in res.findings if f.match == "account_id"]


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
    res = scan_tree(tree)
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
    reg = copy.deepcopy(REG)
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
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "test debt") == 0
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "again") == 2  # never overwrites a baseline
    assert cli(tree, tmp_path, "scan", "--show", "none") == 0
    data = json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
    assert data["schema"] == C.BASELINE_SCHEMA and all(e["reason"] == "test debt" for e in data["entries"])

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

    assert cli(tree, tmp_path, "baseline", "--accept", "R-managed", "--reason", "accepted in test") == 0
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
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "test debt") == 0
    sample = tree / "scripts/dot_bridge/src/dot_bridge/sample.py"
    sample.write_text(
        SAMPLE_PY + "x_managed = 3  # naming: allow managed -- fixture: second marker\n", encoding="utf-8"
    )
    assert cli(tree, tmp_path, "scan", "--show", "none") == 1
    assert cli(tree, tmp_path, "baseline", "--accept", "allow_marker", "--reason", "reviewed") == 0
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
    assert cli(tree, tmp_path, "baseline", "--init", "--reason", "test debt") == 0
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


def test_inventory_accepts_an_applied_rename(tree, tmp_path):
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(fake_dump()), encoding="utf-8")
    inv = tmp_path / "inventory.json"
    base = ["inventory", "--root", str(tree), "--tree", "released", "--dump", str(dump), "--inventory", str(inv)]
    assert C.main([*base, "--write"]) == 0
    renamed = fake_dump()
    renamed["mcp"] = {"worker_spawn": renamed["mcp"]["agent_spawn"]}
    dump.write_text(json.dumps(renamed), encoding="utf-8")
    assert C.main(base) == 1
    reg = copy.deepcopy(REG)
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
