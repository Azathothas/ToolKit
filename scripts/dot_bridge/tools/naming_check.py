# SPDX-License-Identifier: 0BSD
"""naming_check: keep dot_bridge, cg_profile and their docs and skills on one Dot and Codex vocabulary.

The registry is scripts/dot_bridge/naming/terms.toml (schema dot-bridge-terms/2). Run with Python 3.11 or later,
isolated and from any folder:

    python -I -B scripts/dot_bridge/tools/naming_check.py validate
    python -I -B scripts/dot_bridge/tools/naming_check.py scan
    python -I -B scripts/dot_bridge/tools/naming_check.py scan --tree dogfood --root ../ToolKit-wt/dogfood

Exit codes: 0 clean (warnings, pending held by the baseline, review and info may be printed); 1 findings that fail
(registry invalid, generated docs out of date, a finding the baseline does not hold, a count above the baseline, any
strict hit, a baseline entry that grew without its fields, fingerprint or reason, a coverage drop, a removed
capability); 2 cannot run (bad arguments, unreadable registry, baseline or dump, a runtime dump with a failed section,
no runtime dump without --static, a baseline of another tree, a tree that does not exist, an empty scan scope).

Files it writes, and only when asked: `baseline` (the baseline file), `inventory --write` (the inventory file),
`fixtures --write` (golden JSON fixtures), `dump --out FILE`, `scan --report FILE` and `docs --write DIR` (generated
doc sections). Every other command only reads. No network call, no profile write, no Dot turn, no Codex turn.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))  # our own folder only; -I keeps the working folder off sys.path

import naming_extract as X  # noqa: E402
import naming_registry as R  # noqa: E402
import naming_scan as S  # noqa: E402

PACKAGE = TOOLS.parent
NAMING = PACKAGE / "naming"
REPO = PACKAGE.parents[1]
REGISTRY = NAMING / "terms.toml"
HELP_AUDIT = NAMING / "help_audit.toml"
BASELINE_SCHEMA = "dot-bridge-naming-baseline/1"
OUTCOMES = ("error", "warning", "pending", "review", "info")
SHOW_CHOICES = ("failing", "error", "pending", "warning", "review", "info", "all", "none")
RATCHETED = ("error", "pending")  # outcomes the baseline holds (pending too: red team M4)
ENTRY_FIELDS = {k: str for k in ("fingerprint", "rule", "surface", "file", "symbol", "match", "reason")}
TREE_NAMES = ("released", "dogfood", "c10a", "rel020")
# Trees whose checkout carries golden fixtures of its own CLI and MCP replies (tests/fixtures/naming).
FIXTURE_TREES = ("released", "rel020")
LISTED = 50  # grown entries and accepted findings printed on stdout before "(all in --report)"


class CannotRun(Exception):
    """Exit 2."""


# ------------------------------------------------------------------------------------------------------------------
# Baseline and ratchet
# ------------------------------------------------------------------------------------------------------------------


def load_baseline(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CannotRun(f"cannot read baseline {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != BASELINE_SCHEMA:
        raise CannotRun(f"{path} is not a {BASELINE_SCHEMA} file")
    if not isinstance(data.get("entries", []), list):
        raise CannotRun(f"{path}: entries is not a list")
    return data


def baseline_counts(data: dict | None) -> dict:
    out = {}
    for e in (data or {}).get("entries", []):
        if isinstance(e, dict) and isinstance(e.get("fingerprint"), str):
            out[e["fingerprint"]] = e
    return out


def write_baseline(path: Path, tree: str, entries: list[dict], coverage: dict | None = None) -> None:
    entries = sorted(entries, key=lambda e: (e["rule"], e["file"], e["symbol"], e["match"], e["fingerprint"]))
    head = {
        "schema": BASELINE_SCHEMA,
        "tree": tree,
        "note": "Naming debt held by the ratchet. A finding not listed here, or a count above its entry, fails "
        "naming_check scan. Shrink with `baseline --shrink`; add only with `baseline --accept KEY "
        "--reason TEXT`. Every entry is checked: all fields, a fingerprint that recomputes, and a real reason for "
        "every entry added or raised since the merge base.",
        "entries": [],
    }
    if coverage is not None:
        head["coverage"] = "__COVERAGE__"
    text = json.dumps(head, indent=1, ensure_ascii=False)
    body = ",\n".join("  " + json.dumps(e, ensure_ascii=False, sort_keys=True) for e in entries)
    text = text.replace('"entries": []', '"entries": [\n' + body + "\n ]" if entries else '"entries": []')
    if coverage is not None:
        text = text.replace('"__COVERAGE__"', json.dumps(coverage, indent=1, ensure_ascii=False, sort_keys=True))
    path.write_text(text + "\n", encoding="utf-8", newline="\n")


def group_findings(findings: list, outcomes=RATCHETED) -> dict:
    groups: dict = defaultdict(list)
    for f in findings:
        if f.outcome in outcomes and f.level != "strict":
            groups[f.fingerprint].append(f)
    return groups


def group_errors(findings: list) -> dict:
    """Error findings by fingerprint (strict findings are never baselined)."""
    return group_findings(findings, ("error",))


def ratchet(findings: list, base: dict) -> dict:
    """New fingerprints and counts above the baseline, over error and pending findings; every strict error fails
    whatever the baseline says."""
    groups = group_findings(findings)
    strict = [f for f in findings if f.level == "strict" and f.outcome == "error"]
    new, higher, shrinkable = [], [], []
    for fp, fs in groups.items():
        held = base.get(fp, {}).get("count", 0)
        if not isinstance(held, int):
            held = 0
        if held == 0:
            new.extend(fs)
        elif len(fs) > held:
            higher.append((fp, len(fs), held, fs))
    for fp, e in base.items():
        cur = len(groups.get(fp, []))
        if isinstance(e.get("count"), int) and cur < e["count"]:
            shrinkable.append((fp, cur, e["count"], e))
    return {"groups": groups, "new": new, "higher": higher, "shrinkable": shrinkable, "strict": strict}


def entry_of(fs: list, reason: str) -> dict:
    f = fs[0]
    return {
        "fingerprint": f.fingerprint,
        "rule": f.rule,
        "surface": f.surface,
        "file": f.file,
        "symbol": f.symbol,
        "match": f.match,
        "count": len(fs),
        "outcome": f.outcome,
        "reason": reason,
    }


def real_reason(reg: dict, reason: str | None) -> bool:
    checker = reg.get("checker", {})
    text = (reason or "").strip()
    return len(text) >= int(checker.get("reason_min_chars", 15)) and len(text.split()) >= int(
        checker.get("reason_min_words", 3)
    )


def rule_levels(reg: dict) -> dict:
    levels = {r["id"]: r.get("enforce", "baseline") for r in reg.get("rule", [])}
    levels.update({e["key"]: e.get("enforce", "baseline") for e in R.entries(reg)})
    levels.update({"rename_applied": "strict", "allow_marker": "baseline"})
    return levels


def git(root: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def baseline_at_base(reg: dict, path: Path, ref: str | None, tree: str = "released") -> tuple[dict | None, str]:
    """The baseline as it was at the merge base of HEAD and REF (default [checker].baseline_base), and a label.
    ({} , label) when the file did not exist there; (None, why) when no comparison is possible."""
    folder = path.resolve().parent
    try:
        top = git(folder, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return None, "not in a git checkout"
        rel = path.resolve().relative_to(Path(top.stdout.strip()).resolve()).as_posix()
        refs = [ref] if ref else [R.baseline_base(reg, tree), "origin/main"]
        base = None
        for r in refs:
            mb = git(folder, "merge-base", "HEAD", r)
            if mb.returncode == 0 and mb.stdout.strip():
                base = mb.stdout.strip()
                break
        if base is None:
            return None, f"no merge base of HEAD and {' or '.join(refs)}"
        shown = git(folder, "show", f"{base}:{rel}")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"git failed: {exc}"
    label = f"merge base {base[:8]}"
    if shown.returncode != 0:
        return {}, label + " (file absent there: every entry counts as added)"
    try:
        return json.loads(shown.stdout), label
    except ValueError:
        return {}, label + " (unreadable there: every entry counts as added)"


def check_baseline(reg: dict, data: dict | None, path: Path, tree_name: str, ref: str | None) -> dict:
    """Integrity of the baseline file (red team H1): every entry has every field and a fingerprint that recomputes;
    every entry added or raised since the merge base has a real reason; no strict, frozen or rename_applied entry
    grows. Returns problems (failing), grown entries and a note."""
    out = {"problems": [], "grown": [], "note": ""}
    if data is None:
        return out
    if data.get("tree") != tree_name:
        raise CannotRun(f"{path} is the baseline of tree {data.get('tree')!r}, not {tree_name!r}")
    levels = rule_levels(reg)
    seen: set = set()
    for n, e in enumerate(data.get("entries", []), 1):
        if not isinstance(e, dict):
            out["problems"].append(f"entry {n}: not an object")
            continue
        missing = [k for k, t in ENTRY_FIELDS.items() if not isinstance(e.get(k), t)]
        if not isinstance(e.get("count"), int) or isinstance(e.get("count"), bool) or e.get("count", 0) < 1:
            missing.append("count")
        if missing:
            out["problems"].append(f"entry {n} ({e.get('fingerprint', '?')}): missing or bad {', '.join(missing)}")
            continue
        fp = S.fingerprint(e["rule"], e["surface"], e["file"], e["symbol"], e["match"])
        if fp != e["fingerprint"]:
            out["problems"].append(f"entry {n} ({e['fingerprint']}): fingerprint does not recompute (expected {fp})")
        if e["fingerprint"] in seen:
            out["problems"].append(f"entry {n} ({e['fingerprint']}): duplicate fingerprint")
        seen.add(e["fingerprint"])
    old, label = baseline_at_base(reg, path, ref, tree_name)
    if old is None:
        out["note"] = f"baseline growth not checked: {label}"
        return out
    old_counts = baseline_counts(old)
    for e in data.get("entries", []):
        if not isinstance(e, dict) or not isinstance(e.get("fingerprint"), str):
            continue
        prev = old_counts.get(e["fingerprint"], {}).get("count", 0)
        if isinstance(e.get("count"), int) and e["count"] > (prev if isinstance(prev, int) else 0):
            out["grown"].append((e, prev))
            if not real_reason(reg, e.get("reason")):
                out["problems"].append(
                    f"grown entry {e['fingerprint']} ({e.get('rule')} {e.get('file')}): reason {e.get('reason')!r} "
                    "is not a real reason"
                )
            level = levels.get(e.get("rule", ""), "baseline")
            if level in ("strict", "frozen") and old:  # a first baseline records frozen debt once (--init)
                out["problems"].append(
                    f"grown entry {e['fingerprint']} ({e.get('rule')}): a {level} rule never grows in the baseline"
                )
    out["note"] = f"baseline compared with the {label}: {len(out['grown'])} entries added or raised"
    return out


# ------------------------------------------------------------------------------------------------------------------
# Coverage floor (red team H3)
# ------------------------------------------------------------------------------------------------------------------


def coverage_of(res: S.ScanResult, tree: X.Tree) -> dict:
    files = {f: n for f, n in sorted(res.file_units.items()) if not f.startswith(("t57/", "user_skills/"))}
    return {
        "source": "static" if tree.dump is None else "runtime",
        "surfaces": dict(sorted(res.units.items())),
        "files": files,
    }


def coverage_drops(reg: dict, data: dict | None, res: S.ScanResult, tree: X.Tree) -> tuple[list, str]:
    """Files and surfaces whose units fell by more than the allowed share since the baseline recorded them."""
    cov = (data or {}).get("coverage")
    if not isinstance(cov, dict):
        return [], "no coverage recorded in the baseline yet (baseline --coverage --reason TEXT records it)"
    now = coverage_of(res, tree)
    if cov.get("source") != now["source"]:
        return [], f"coverage recorded from a {cov.get('source')} scan; this is a {now['source']} scan: not compared"
    checker = reg.get("checker", {})
    share = float(checker.get("coverage_drop_share", 0.2))
    floor = int(checker.get("coverage_drop_min", 5))
    drops = []
    for kind in ("surfaces", "files"):
        for key, was in sorted((cov.get(kind) or {}).items()):
            cur = now[kind].get(key, 0)
            if was - cur > floor and cur < was * (1 - share):
                drops.append(f"{kind[:-1]} {key}: {was} units recorded, {cur} now")
    return drops, f"coverage compared with the baseline ({len(cov.get('files') or {})} files)"


# ------------------------------------------------------------------------------------------------------------------
# Tree setup
# ------------------------------------------------------------------------------------------------------------------


def load_registry(path: Path) -> dict:
    try:
        return R.load(path)
    except R.RegistryError as exc:
        raise CannotRun(str(exc)) from exc


def detect_tree(reg: dict, root: Path) -> str:
    """The registry name of a tree: a [roots] path equal to the root, else its git branch ([checker].tree_branches),
    else its folder name ([checker].tree_folders), else a file only that line has ([checker].tree_markers), else
    released (red team L7)."""
    for key, value in reg.get("roots", {}).items():
        try:
            if key in TREE_NAMES and Path(value).expanduser().resolve() == root:
                return key
        except (OSError, ValueError):
            continue
    checker = reg.get("checker", {})
    try:
        branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        branch = ""
    for key, names in checker.get("tree_branches", {}).items():
        if key in TREE_NAMES and branch in names and key != "released":
            return key
    for key, names in checker.get("tree_folders", {}).items():
        if key in TREE_NAMES and root.name in names:
            return key
    for key, marker in checker.get("tree_markers", {}).items():
        if key in TREE_NAMES and (root / marker).is_file():
            return key
    return "released"


def resolve_tree(reg: dict, args) -> X.Tree:
    root = Path(args.root).resolve() if args.root else REPO
    if not root.is_dir():
        raise CannotRun(f"tree root {root} does not exist")
    name = args.tree or detect_tree(reg, root)
    if name not in TREE_NAMES:
        raise CannotRun(f"--tree must be one of {', '.join(TREE_NAMES)}, not {name}")
    tree = X.Tree(name, root)
    X.set_scope(reg, tree)
    if getattr(args, "user_skills", None):
        tree.user_skills = Path(args.user_skills).resolve()
        if not tree.user_skills.is_dir():
            raise CannotRun(f"--user-skills folder {tree.user_skills} does not exist")
    if getattr(args, "t57", None):
        tree.t57 = Path(args.t57).resolve()
        if not tree.t57.is_dir():
            raise CannotRun(f"--t57 folder {tree.t57} does not exist")
    try:
        if args.dump:
            tree.dump, tree.dump_source = X.load_dump(Path(args.dump)), f"dump file {args.dump}"
        elif not getattr(args, "static", False):
            python = Path(args.python) if args.python else X.find_python(root)
            if python is None:
                raise CannotRun(
                    f"no runtime dump: no venv under {root}/scripts/dot_bridge/.venv. Give --python EXE or --dump "
                    "FILE, or --static for a source-only scan held by its own baseline (no MCP text, no parser choices)"
                )
            tree.dump, tree.dump_source = X.run_dump(root, python)
    except X.ExtractError as exc:
        raise CannotRun(str(exc)) from exc
    if tree.dump is not None:
        errs = tree.dump.get("dump_errors", [])
        if errs:
            raise CannotRun("runtime dump has failed sections (a partial dump would hide drift): " + "; ".join(errs))
    else:
        tree.dump_source = tree.dump_source or "static (AST, --static)"
    return tree


def default_baseline(tree: X.Tree, args) -> Path:
    if args.baseline:
        return Path(args.baseline)
    suffix = "-static" if tree.dump is None else ""
    return NAMING / f"baseline-{tree.name}{suffix}.json"


def git_head(root: Path) -> str:
    try:
        out = git(root, "rev-parse", "--short=8", "HEAD", timeout=30)
        dirty = git(root, "status", "--porcelain", "--untracked-files=no")
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    head = out.stdout.strip() or "unknown"
    return head + (" (uncommitted changes)" if dirty.stdout.strip() else "")


def changed_lines(root: Path, base: str) -> dict:
    """Lines added or changed since BASE, per file (for --diff)."""
    proc = git(root, "diff", "-U0", "--no-color", base, "--", timeout=120)
    if proc.returncode != 0:
        raise CannotRun(f"git diff {base} failed: {proc.stderr.strip()[-300:]}")
    out: dict = defaultdict(set)
    current = None
    for line in proc.stdout.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and current:
            part = line.split("+", 1)[1].split(" ", 1)[0]
            start, _, count = part.partition(",")
            n = int(count) if count else 1
            out[current].update(range(int(start), int(start) + n))
    return out


def run_scan(reg: dict, args) -> tuple[X.Tree, S.ScanResult]:
    tree = resolve_tree(reg, args)
    surfaces = set(args.surface) if args.surface else None
    known = {s["id"] for s in reg.get("surface", [])} | {"marker"}
    if surfaces and surfaces - known:
        raise CannotRun(f"unknown surface: {', '.join(sorted(surfaces - known))}")
    res = S.scan(reg, tree, surfaces)
    if surfaces is None and (tree.files.get("python", 0) == 0 or sum(res.units.values()) == 0):
        raise CannotRun(f"empty scope: no Python sources or no units under {tree.root}; is it a dot_bridge tree?")
    return tree, res


def partial_scan(args, tree: X.Tree) -> list[str]:
    """Why this scan does not see everything the baseline holds (shrink, rekey and coverage refuse it: M2)."""
    why = []
    if getattr(args, "surface", None):
        why.append("--surface")
    if tree.dump is None:
        why.append("--static")
    if getattr(args, "t57", None):
        why.append("--t57")
    if getattr(args, "user_skills", None):
        why.append("--user-skills")
    return why


# ------------------------------------------------------------------------------------------------------------------
# Output
# ------------------------------------------------------------------------------------------------------------------


def count_table(reg: dict, res: S.ScanResult) -> list[str]:
    per: dict = defaultdict(Counter)
    meta: dict = {}
    for f in res.findings:
        per[f.rule][f.outcome] += 1
        meta[f.rule] = (f.label, f.level)
    lines = [f"{'rule or entry':34} {'level':8} " + " ".join(f"{o:>7}" for o in OUTCOMES) + f" {'total':>7}  label"]
    for rule in sorted(per, key=lambda r: (-sum(per[r].values()), r)):
        c = per[rule]
        label, level = meta[rule]
        lines.append(
            f"{rule:34} {level:8} " + " ".join(f"{c[o]:7d}" for o in OUTCOMES) + f" {sum(c.values()):7d}  {label}"
        )
    total = Counter()
    for c in per.values():
        total.update(c)
    lines.append(f"{'TOTAL':34} {'':8} " + " ".join(f"{total[o]:7d}" for o in OUTCOMES) + f" {sum(total.values()):7d}")
    return lines


def rule_status_lines(reg: dict, res: S.ScanResult) -> list[str]:
    per = Counter(f.rule for f in res.findings)
    out = []
    for r in reg.get("rule", []):
        status = res.rule_status.get(r["id"], "not run")
        after = f" after {','.join(r['after'])}" if r.get("after") else ""
        out.append(
            f"  {r['id']:30} enforce={R.rule_enforcement(r, res.tree.name):8}{after:16} "
            f"findings={per.get(r['id'], 0):5d}  {status}"
        )
    out.append(
        f"  {'banned and retired entries':30} {len(S.R.entries(reg))} entries, "
        f"findings={sum(v for k, v in per.items() if k.startswith(('B-', 'R-'))):5d}  run"
    )
    out.append(f"  {'allow_marker':30} findings={per.get('allow_marker', 0):5d}  run")
    out.append(
        f"  {'rename_applied':30} findings={per.get('rename_applied', 0):5d}  run "
        f"(renames applied: {sum(1 for rn in R.items(reg, 'renames') if rn.get('status') == 'applied')})"
    )
    return out


def finding_line(f: S.Finding) -> str:
    say = f" -> say: {', '.join(f.say)}" if f.say else ""
    return f"{f.rule:30} {f.where():60} [{f.surface}] {f.symbol} :: {f.match!r}{say}"


def is_advisory(reg: dict, tree: str) -> bool:
    return tree in reg.get("checker", {}).get("advisory_trees", [])


def failing_count(rat: dict, integrity: dict, drops: list, advisory: bool = False) -> int:
    if advisory:
        return len(rat["strict"]) + len(integrity["problems"])
    return (
        len(rat["new"])
        + sum(cur - held for _, cur, held, _ in rat["higher"])
        + len(rat["strict"])
        + len(integrity["problems"])
        + len(drops)
    )


def render(
    reg: dict,
    tree: X.Tree,
    res: S.ScanResult,
    rat: dict,
    base_path: Path,
    base: dict,
    show: set,
    diff: dict | None,
    integrity: dict,
    drops: list,
    cov_note: str,
    full: bool = False,
) -> str:
    out = [
        f"naming_check scan  tree={tree.name}  root={tree.root.as_posix()}  commit={git_head(tree.root)}",
        f"registry {REGISTRY_PATH.as_posix()} sha256={R.digest(REGISTRY_PATH)[:16]}",
        f"source of CLI and MCP text: {tree.dump_source}"
        + (f" (dot_bridge {tree.dump.get('version')})" if tree.dump else ""),
        f"baseline {base_path.as_posix()}: {len(base)} fingerprints"
        + ("" if base_path.exists() else " (no baseline file yet: every error and pending finding is new)"),
        "",
        "FILES READ: " + ", ".join(f"{k}={v}" for k, v in sorted(tree.files.items())),
        "UNITS CHECKED: " + ", ".join(f"{k}={v}" for k, v in sorted(res.units.items())),
    ]
    notes = list(res.notes) + [n for n in (integrity["note"], cov_note) if n]
    if notes:
        out += ["", "NOTES"] + [f"  {n}" for n in notes]
    out += ["", "RULES"] + rule_status_lines(reg, res)
    out += ["", "COUNTS PER RULE (findings by outcome)"] + count_table(reg, res)
    advisory = is_advisory(reg, tree.name)
    failing = failing_count(rat, integrity, drops, advisory)
    groups = rat["groups"]
    out += [
        "",
        "RATCHET (error and pending findings)",
        f"  fingerprints now: {len(groups)} ({sum(len(v) for v in groups.values())} findings)",
        f"  new fingerprints: {len({f.fingerprint for f in rat['new']})} ({len(rat['new'])} findings)",
        f"  above their baseline count: {len(rat['higher'])}",
        f"  strict hits (never held by the baseline): {len(rat['strict'])}",
        f"  baseline integrity problems: {len(integrity['problems'])}",
        f"  baseline entries added or raised since the merge base: {len(integrity['grown'])}",
        f"  coverage drops: {len(drops)}",
        f"  shrinkable baseline entries: {len(rat['shrinkable'])} (run baseline --shrink on a full scan)",
        f"  verdict: {'FAIL' if failing else 'PASS'}"
        + (" (advisory tree: new vocabulary findings and coverage drops are listed, they do not fail)" * advisory),
    ]
    if integrity["problems"]:
        out += ["", "BASELINE INTEGRITY (fails)"] + [f"  {p}" for p in integrity["problems"]]
    if drops:
        out += ["", "COVERAGE DROPS (fail until baseline --coverage --reason TEXT)"] + [f"  {d}" for d in drops]
    if integrity["grown"]:
        grown = integrity["grown"] if full else integrity["grown"][:LISTED]
        out += ["", f"BASELINE GROWTH ({len(integrity['grown'])} entries added or raised since the merge base)"]
        out += [
            f"  {e.get('rule', '?'):30} {e.get('file', '?')} [{e.get('surface', '?')}] {e.get('symbol', '?')} :: "
            f"{e.get('match', '?')!r} count {prev} -> {e.get('count')} reason: {e.get('reason', '')!r}"
            for e, prev in grown
        ]
        if len(grown) < len(integrity["grown"]):
            out.append(f"  ... {len(integrity['grown']) - len(grown)} more: every entry is listed in --report FILE")
    if rat["new"] or rat["higher"] or rat["strict"]:
        out += ["", "NOT HELD BY THE BASELINE" if advisory else "FAILING (not held by the baseline)"]
        out += ["  " + finding_line(f) for f in rat["strict"]]
        out += ["  " + finding_line(f) for f in rat["new"]]
        for _fp, cur, held, fs in rat["higher"]:
            out.append(
                f"  {fs[0].rule:30} count {cur} > baseline {held}: {fs[0].file} [{fs[0].surface}] "
                f"{fs[0].symbol} :: {fs[0].match!r}"
            )
            out += ["      at " + f.where() for f in fs]
    for outcome in OUTCOMES:
        if outcome not in show:
            continue
        fs = [f for f in res.findings if f.outcome == outcome]
        if outcome == "review" and diff is not None:
            fs = [f for f in fs if f.line in diff.get(f.file, set())]
        out += ["", f"{outcome.upper()} FINDINGS ({len(fs)})"] + ["  " + finding_line(f) for f in fs]
    return "\n".join(out) + "\n"


def show_set(values: list | None, diff: bool) -> set:
    picked = set(values or ["failing"])
    if "all" in picked:
        return set(OUTCOMES)
    if "none" in picked:
        return {"review"} if diff else set()  # --diff always lists review findings on changed lines (red team L6)
    out = picked & set(OUTCOMES)
    if diff:
        out.add("review")
    return out


# ------------------------------------------------------------------------------------------------------------------
# Commands
# ------------------------------------------------------------------------------------------------------------------

REGISTRY_PATH = REGISTRY


def cmd_validate(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    # Rename targets must be new on the tree the renames apply to: this checkout's tree unless --tree names one.
    tree = args.tree or detect_tree(reg, REPO)
    inv_path = NAMING / f"inventory-{tree}.json"
    inventory = None
    if inv_path.exists():
        try:
            inventory = json.loads(inv_path.read_text(encoding="utf-8")).get("items")
        except (OSError, ValueError) as exc:
            raise CannotRun(f"cannot read inventory {inv_path}: {exc}") from exc
    errs, warns, counts = R.validate(reg, HELP_AUDIT if HELP_AUDIT.exists() else None, inventory=inventory)
    if args.docs:
        doc_dir = Path(args.docs)
        if not doc_dir.is_dir():
            raise CannotRun(f"--docs folder {doc_dir} does not exist")
        errs += R.check_docs(reg, doc_dir, HELP_AUDIT if HELP_AUDIT.exists() else None)
    if args.json:
        print(json.dumps({"ok": not errs, "tree": tree, "counts": counts, "errors": errs, "warnings": warns}, indent=1))
    else:
        print(f"tree={tree} " + " ".join(f"{k}={v}" for k, v in counts.items()))
        for w in warns:
            print("WARN", w)
        for e in errs:
            print("ERROR", e)
        print("OK" if not errs else f"{len(errs)} errors")
    return 0 if not errs else 1


def scan_state(reg: dict, args) -> tuple:
    tree, res = run_scan(reg, args)
    base_path = default_baseline(tree, args)
    data = load_baseline(base_path)
    base = baseline_counts(data)
    integrity = check_baseline(reg, data, base_path, tree.name, getattr(args, "baseline_base", None))
    if partial_scan(args, tree):
        drops, cov_note = [], "coverage not compared: partial scan (" + ", ".join(partial_scan(args, tree)) + ")"
    else:
        drops, cov_note = coverage_drops(reg, data, res, tree)
    return tree, res, base_path, data, base, integrity, drops, cov_note


def cmd_scan(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    tree, res, base_path, _data, base, integrity, drops, cov_note = scan_state(reg, args)
    rat = ratchet(res.findings, base)
    diff = changed_lines(tree.root, args.diff) if args.diff else None
    show = show_set(args.show, bool(args.diff))
    advisory = is_advisory(reg, tree.name)
    failing = bool(failing_count(rat, integrity, drops, advisory))
    if args.json:
        listed = [f for f in res.findings if f.outcome in show]
        if "failing" in (args.show or ["failing"]):
            listed = rat["strict"] + rat["new"] + [f for _, _, _, fs in rat["higher"] for f in fs]
        if diff is not None:
            listed += [f for f in res.findings if f.outcome == "review" and f.line in diff.get(f.file, set())]
        per = defaultdict(Counter)
        for f in res.findings:
            per[f.rule][f.outcome] += 1
        errors = (
            [f"strict: {finding_line(f)}" for f in rat["strict"]]
            + [f"baseline integrity: {p}" for p in integrity["problems"]]
            + [f"coverage drop: {d}" for d in drops if not advisory]
        )
        print(
            json.dumps(
                {
                    "ok": not failing,
                    "tree": tree.name,
                    "root": tree.root.as_posix(),
                    "source": tree.dump_source,
                    "counts": {
                        "by_rule": {k: dict(v) for k, v in sorted(per.items())},
                        "by_outcome": dict(Counter(f.outcome for f in res.findings)),
                        "units": dict(res.units),
                        "files": dict(tree.files),
                        "new": len(rat["new"]),
                        "above_baseline": len(rat["higher"]),
                        "strict": len(rat["strict"]),
                        "integrity_problems": len(integrity["problems"]),
                        "baseline_grown": len(integrity["grown"]),
                        "coverage_drops": len(drops),
                        "shrinkable": len(rat["shrinkable"]),
                    },
                    "errors": errors,
                    "warnings": res.notes
                    + [n for n in (integrity["note"], cov_note) if n]
                    + [f"coverage drop: {d}" for d in drops if advisory],
                    "rules": res.rule_status,
                    "baseline_grown": [
                        {k: e.get(k) for k in ("fingerprint", "rule", "file", "symbol", "match", "count", "reason")}
                        | {"was": prev}
                        for e, prev in integrity["grown"]
                    ],
                    "findings": [f.as_dict() for f in listed],
                },
                indent=1,
                ensure_ascii=False,
            )
        )
    else:
        text = render(reg, tree, res, rat, base_path, base, show, diff, integrity, drops, cov_note)
        print(text, end="")
    if args.report:
        report_show = show_set(args.report_show or ["error", "pending"], bool(args.diff))
        Path(args.report).write_text(
            render(reg, tree, res, rat, base_path, base, report_show, diff, integrity, drops, cov_note, full=True),
            encoding="utf-8",
            newline="\n",
        )
    return 1 if failing else 0


def _list(lines: list[str], limit: int = LISTED) -> None:
    for line in lines[:limit]:
        print("  " + line)
    if len(lines) > limit:
        print(f"  ... and {len(lines) - limit} more")


def rekey(base: dict, groups: dict) -> list[tuple[str, str]]:
    """Old -> new fingerprints for entries whose findings moved only to another heading, symbol or file, with the
    same rule, surface, match and count, paired one to one (red team M6)."""
    gone = {fp: e for fp, e in base.items() if fp not in groups}
    fresh = {fp: fs for fp, fs in groups.items() if fp not in base}
    pairs = []
    for same in ("file", "symbol"):
        index: dict = defaultdict(list)
        for fp, fs in fresh.items():
            f = fs[0]
            index[(f.rule, f.surface, f.match, len(fs), getattr(f, same))].append(fp)
        claimed: dict = defaultdict(list)
        for fp, e in gone.items():
            claimed[(e.get("rule"), e.get("surface"), e.get("match"), e.get("count"), e.get(same))].append(fp)
        for key, olds in claimed.items():
            news = index.get(key, [])
            if len(olds) == 1 and len(news) == 1:
                pairs.append((olds[0], news[0]))
                gone.pop(olds[0], None)
                fresh.pop(news[0], None)
    return pairs


def cmd_baseline(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    needs_reason = args.init or args.accept or args.coverage or args.rekey
    if needs_reason and not real_reason(reg, args.reason):
        c = reg.get("checker", {})
        raise CannotRun(
            f"--init, --accept, --coverage and --rekey need --reason TEXT: a real reason of at least "
            f"{c.get('reason_min_chars', 15)} characters and {c.get('reason_min_words', 3)} words"
        )
    tree, res = run_scan(reg, args)
    partial = partial_scan(args, tree)
    base_path = default_baseline(tree, args)
    data = load_baseline(base_path)
    groups = group_findings(res.findings)
    levels = rule_levels(reg)
    if args.init:
        if data is not None:
            raise CannotRun(f"{base_path} exists; --init writes a first baseline only. Use --shrink or --accept.")
        if partial and tree.dump is not None:
            raise CannotRun("--init needs a full scan; refused with " + ", ".join(partial))
        entries = [entry_of(fs, args.reason) for fs in groups.values()]
        write_baseline(base_path, tree.name, entries, dict(coverage_of(res, tree), reason=args.reason))
        print(f"wrote {base_path}: {len(entries)} fingerprints, {sum(e['count'] for e in entries)} findings")
        return 0
    if data is None:
        raise CannotRun(f"no baseline at {base_path}; write the first one with --init --reason TEXT")
    integrity = check_baseline(reg, data, base_path, tree.name, getattr(args, "baseline_base", None))
    if integrity["problems"]:
        print("baseline integrity problems (fix the file first; nothing written):")
        _list(integrity["problems"])
        return 1
    base = baseline_counts(data)
    coverage = data.get("coverage")
    if (args.shrink or args.rekey or args.coverage) and partial:
        raise CannotRun(
            "refused on a partial scan (" + ", ".join(partial) + "): it would delete or rewrite entries the "
            "scan cannot see"
        )
    if args.shrink:
        drops, _note = coverage_drops(reg, data, res, tree)
        if drops:
            print("refused: units dropped since the baseline recorded them, so findings may be lost, not fixed:")
            _list(drops)
            print("record the new coverage with baseline --coverage --reason TEXT once the drop is understood")
            return 1
        kept, removed, lowered = [], 0, 0
        for fp, e in base.items():
            cur = len(groups.get(fp, []))
            if cur == 0:
                removed += 1
                continue
            if cur < e["count"]:
                e = dict(e, count=cur)
                lowered += 1
            kept.append(e)
        write_baseline(base_path, tree.name, kept, coverage)
        print(f"wrote {base_path}: removed {removed}, lowered {lowered}, kept {len(kept)} fingerprints")
        return 0
    if args.coverage:
        drops, _note = coverage_drops(reg, data, res, tree)
        new_cov = dict(coverage_of(res, tree), reason=args.reason)
        write_baseline(base_path, tree.name, list(base.values()), new_cov)
        print(f"wrote {base_path}: coverage of {len(new_cov['files'])} files recorded; accepted drops: {len(drops)}")
        _list(drops)
        return 0
    if args.rekey:
        pairs = rekey(base, groups)
        if not pairs:
            print("nothing to rekey: no gone entry has exactly one moved finding with the same rule, match and count")
            return 1
        for old, new in pairs:
            e = base.pop(old)
            f = groups[new][0]
            base[new] = dict(
                e,
                fingerprint=new,
                file=f.file,
                symbol=f.symbol,
                reason=f"{e.get('reason', '')}; rekeyed from {old}: {args.reason}".strip("; "),
            )
            print(f"  {old} -> {new}: {f.rule} {e.get('file')} [{e.get('symbol')}] -> {f.file} [{f.symbol}]")
        write_baseline(base_path, tree.name, list(base.values()), coverage)
        print(f"wrote {base_path}: rekeyed {len(pairs)} fingerprints")
        return 0
    key = args.accept
    rule_wide = not re.fullmatch(r"[0-9a-f]{20}", key)
    if rule_wide and not args.all:
        raise CannotRun(
            f"--accept {key} accepts every current finding of that rule or entry: add --all to confirm, or accept "
            "one fingerprint at a time"
        )
    added = raised = 0
    accepted, refused = [], []
    for fp, fs in sorted(groups.items()):
        rule = fs[0].rule
        if not (fp == key or rule == key or (rule_wide and fnmatch.fnmatchcase(rule, key))):
            continue
        held = base.get(fp, {}).get("count", 0)
        if len(fs) <= held:
            continue
        level = levels.get(rule, fs[0].level)
        if rule == "rename_applied" or fs[0].level in ("strict", "frozen") or level in ("strict", "frozen"):
            refused += [f"{f.where()} {rule} ({level}): never accepted" for f in fs]
            continue
        if fp not in base:
            base[fp] = entry_of(fs, args.reason)
            added += 1
        else:
            base[fp] = dict(base[fp], count=len(fs), reason=f"{base[fp].get('reason', '')}; {args.reason}".strip("; "))
            raised += 1
        accepted += [f"{f.where()} [{f.surface}] {rule} {f.outcome}: {f.match!r}" for f in fs]
    if refused:
        print(f"refused ({len(refused)} findings of strict or frozen rules, or rename_applied):")
        _list(refused)
    if not added and not raised:
        print(f"nothing to accept for {key}: no error or pending finding above the baseline has that key")
        return 1
    print(f"accepting {len(accepted)} findings:")
    _list(accepted, len(accepted))
    write_baseline(base_path, tree.name, list(base.values()), coverage)
    print(f"wrote {base_path}: added {added}, raised {raised} fingerprints for {key}")
    return 0


INVENTORY_SCHEMA = "dot-bridge-naming-inventory/1"
INVENTORY_KINDS = (
    "commands",
    "options",
    "choices",
    "mcp_tools",
    "mcp_properties",
    "mcp_enum_values",
    "error_codes",
    "env_vars",
    "state_paths",
)


def inventory_of(dump: dict) -> dict:
    """Every capability name the runtime dump shows: commands, options, choices, MCP tools, properties, enum values,
    error codes, environment variables and state paths. A name may be renamed; it may never just disappear. Options
    a parser shares with its parents ([parents] in argparse) are listed under every command path (red team H6)."""
    inv: dict = {k: set() for k in INVENTORY_KINDS}
    for node in dump.get("cli", []):
        path = node["path"]
        for s in node.get("subs", []):
            inv["commands"].add(f"{path} {s['name']}".strip())
            inv["commands"].update(f"{path} {a} (alias)".strip() for a in s.get("aliases", []))
        for a in node.get("args", []) + node.get("shared_args", []):
            for o in a["opts"] or [a["dest"]]:
                inv["options"].add(f"{path} {o}".strip())
                inv["choices"].update(f"{path} {o}={c}".strip() for c in a.get("choices") or [])
    for tool, rec in dump.get("mcp", {}).items():
        inv["mcp_tools"].add(tool)
        for prop, row in rec.get("properties", {}).items():
            inv["mcp_properties"].add(f"{tool}.{prop}")
            inv["mcp_enum_values"].update(f"{tool}.{prop}={v}" for v in row.get("enum", []))
    for table in dump.get("errors", {}).values():
        inv["error_codes"].update(table)
    inv["env_vars"].update(dump.get("tables", {}).get("ENVIRONMENT", {}))
    inv["state_paths"].update(dump.get("tables", {}).get("FILES", {}))
    return {k: sorted(v) for k, v in inv.items()}


def guess_kind(item: str) -> str:
    if "=" in item and "." in item.split("=")[0] and " " not in item:
        return "mcp_enum_values"
    if "." in item and " " not in item and not item.startswith(("~", "/")):
        return "mcp_properties"
    if " --" in item or item.startswith("-"):
        return "choices" if "=" in item else "options"
    return "mcp_tools" if re.fullmatch(r"[a-z][a-z0-9_]*", item) else "commands"


def _spec(text: str) -> dict:
    """A rename's from or to spelling, parsed: path words, flag, value, MCP tool and property."""
    base = re.sub(r"\s*\(.*?\)\s*", " ", text).strip()
    base = re.sub(r"^dot_bridge\s+", "", base)
    words = base.split()
    flag = next((w for w in words if w.startswith("-")), None)
    out = {"raw": base, "flag": None, "path": "", "value": None, "words": words}
    if flag:
        i = words.index(flag)
        out["path"] = " ".join(words[:i])
        out["flag"], _, value = flag.partition("=")
        out["value"] = value or (words[i + 1] if i + 1 < len(words) else None)
    m = re.fullmatch(r"([a-z][a-z0-9_]*)\s+([a-z_][\w.]*)=(\S+)", base)
    if m:
        out.update(tool=m.group(1), prop=m.group(2), enum=m.group(3))
    return out


def _parts(kind: str, item: str) -> dict:
    if kind in ("options", "choices"):
        head, _, value = item.partition("=")
        words = head.split()
        return {"path": " ".join(words[:-1]), "flag": words[-1] if words else "", "value": value or None}
    if kind == "mcp_properties":
        tool, _, prop = item.partition(".")
        return {"tool": tool, "prop": prop}
    if kind == "mcp_enum_values":
        head, _, value = item.partition("=")
        tool, _, prop = head.partition(".")
        return {"tool": tool, "prop": prop, "value": value}
    return {"item": item.replace(" (alias)", "")}


def rename_maps(rn: dict, kind: str, item: str) -> list[str]:
    """The items this rename turns `item` (of inventory `kind`) into, when one of its from spellings names exactly
    that item within its own kind; [] when it does not apply (red team H6: no substring matches)."""
    out = []
    pairs = list(zip(rn.get("from", []), rn.get("to", []), strict=False))
    if len(rn.get("from", [])) != len(rn.get("to", [])):
        pairs = [(f, t) for f in rn.get("from", []) for t in rn.get("to", [])]
    p = _parts(kind, item)
    for old, new in pairs:
        a, b = _spec(old), _spec(new)
        if kind in ("options", "choices") and a["flag"]:
            if p["flag"] != a["flag"] or (a["path"] and p["path"] != a["path"]):
                continue
            if kind == "options" and a["value"] is None:
                flag = b["flag"] or a["flag"]
                out.append(f"{(b['path'] or p['path'])} {flag}".strip())
            elif kind == "choices" and (a["value"] is None or a["value"] == p["value"]):
                flag = b["flag"] or a["flag"]
                value = b["value"] if a["value"] is not None and b["value"] is not None else p["value"]
                out.append(f"{(b['path'] or p['path'])} {flag}={value}".strip())
        elif kind == "choices" and not a["flag"] and len(a["words"]) == 1 and len(b["words"]) == 1:
            if rn.get("surface") == "cli_name" and p["value"] == a["words"][0] and "value" in old:
                out.append(f"{p['path']} {p['flag']}={b['words'][0]}".strip())
        elif kind == "commands" and not a["flag"] and rn.get("surface") == "cli_name":
            if p["item"] == a["raw"]:
                out.append(b["raw"])
        elif kind == "mcp_tools" and rn.get("surface") == "mcp_tool" and p["item"] == a["raw"]:
            out.append(b["raw"])
        elif kind in ("mcp_properties", "mcp_enum_values"):
            if rn.get("surface") == "mcp_tool" and p["tool"] == a["raw"]:
                tail = item.partition(".")[2]
                out.append(f"{b['raw']}.{tail}")
            elif rn.get("surface") == "mcp_field" and a.get("tool") == p["tool"] and a.get("prop") == p["prop"]:
                if kind == "mcp_enum_values" and a.get("enum") == p.get("value") and b.get("prop"):
                    out.append(f"{b.get('tool', p['tool'])}.{b['prop']}={b['enum']}")
                elif kind == "mcp_properties" and b.get("prop"):
                    out.append(f"{b.get('tool', p['tool'])}.{b['prop']}")
        elif kind in ("error_codes", "env_vars", "state_paths") and not a["flag"] and a["words"] and b["words"]:
            out += [b["words"][0]] if p["item"] == a["words"][0] else []
    return [o for o in out if o]


def explained(item: str, reg: dict, kind: str | None = None, now: dict | None = None) -> str | None:
    """An applied rename, or an approved merge, that names exactly this removed item within its own kind, and, when
    the current inventory `now` is given, whose new spelling is present in it (red team H6). Two applied renames
    may chain (an option renamed and its value renamed in the same release)."""
    kind = kind or guess_kind(item)
    applied = [
        rn
        for rn in R.items(reg, "renames")
        if rn.get("status") == "applied" and (not rn.get("merge") or rn.get("approved"))
    ]
    for rn in applied:
        targets = rename_maps(rn, kind, item)
        if not targets:
            continue
        if now is None:
            return rn["id"]
        present = set(now.get(kind, []))
        for t in targets:
            if t in present:
                return rn["id"]
            for other in applied:
                if other is not rn and any(x in present for x in rename_maps(other, kind, t)):
                    return f"{rn['id']}+{other['id']}"
    return None


def cmd_inventory(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    args.static = False
    tree = resolve_tree(reg, args)
    if tree.dump is None:
        raise CannotRun("the inventory needs the runtime dump (a venv, --python or --dump)")
    inv = inventory_of(tree.dump)
    path = Path(args.inventory) if args.inventory else NAMING / f"inventory-{tree.name}.json"
    counts = {k: len(v) for k, v in inv.items()}
    if args.write:
        doc = {
            "schema": INVENTORY_SCHEMA,
            "tree": tree.name,
            "version": tree.dump.get("version", ""),
            "counts": counts,
            "items": inv,
        }
        path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print(f"wrote {path}: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
        return 0
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CannotRun(f"cannot read inventory {path}: {exc}; write one with --write") from exc
    if old.get("schema") != INVENTORY_SCHEMA:
        raise CannotRun(f"{path} is not a {INVENTORY_SCHEMA} file")
    gone = []
    for kind, items in old.get("items", {}).items():
        now = set(inv.get(kind, []))
        for item in items:
            if item not in now:
                gone.append((kind, item, explained(item, reg, kind, inv)))
    failing = [g for g in gone if g[2] is None]
    print(f"inventory {tree.name} against {path}: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    for kind, item, rid in gone:
        print(f"  {'explained by ' + rid if rid else 'REMOVED'}: {kind} {item}")
    added = sum(len(set(v) - set(old.get("items", {}).get(k, []))) for k, v in inv.items())
    print(f"removed without an applied rename: {len(failing)}; explained: {len(gone) - len(failing)}; new: {added}")
    print("verdict: " + ("FAIL (never remove a capability: rename it, or restore it)" if failing else "PASS"))
    return 1 if failing else 0


def cmd_dump(args) -> int:
    root = Path(args.root).resolve() if args.root else REPO
    try:
        dump, source = X.run_dump(root, Path(args.python) if args.python else None)
    except X.ExtractError as exc:
        raise CannotRun(str(exc)) from exc
    Path(args.out).write_text(json.dumps(dump, indent=1, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    print(
        f"wrote {args.out} from {source}: {len(dump.get('cli', []))} parser nodes, {len(dump.get('mcp', {}))} MCP "
        f"tools, {len(dump.get('dump_errors', []))} failed sections"
    )
    return 0 if not dump.get("dump_errors") else 1


def fixture_fields(value, prefix=()):
    """Map field paths to values, including all members of heterogeneous arrays."""
    paths = {}
    if isinstance(value, dict):
        for key, child in value.items():
            path = (*prefix, key)
            paths[path] = child
            paths.update(fixture_fields(child, path))
    elif isinstance(value, list):
        # Match named tools/resources even when their display order changes. Duplicate
        # or unnamed entries have no unique identity, so compare their positions.
        labels = [
            (child.get("kind"), child["name"])
            if isinstance(child, dict)
            and isinstance(child.get("name"), str)
            and isinstance(child.get("kind"), (str, type(None)))
            else None
            for child in value
        ]
        counts = Counter(labels)
        for index, (label, child) in enumerate(zip(labels, value, strict=True)):
            member = json.dumps(label, ensure_ascii=False) if label is not None and counts[label] == 1 else str(index)
            paths.update(fixture_fields(child, (*prefix, f"[{member}]")))
    return paths


# These were null without a refusal of the profile itself. Now they hold an estimate, and limit_basis names its source.
NOW_ESTIMATED = {"estimated_limit_tokens", "estimated_percent"}


def preserves_fixture_value(key, old, new):
    """A refresh may change wording, but must preserve populated fields on fixed inputs."""
    if old is None and key in NOW_ESTIMATED:
        return type(new) in (int, float)
    if type(old) is not type(new):
        return False
    if key.endswith("_argv") and isinstance(old, list):
        # Commands must still perform the same action on the same resource. The compute line names its launcher file
        # (tool/dot_bridge.cmd) where the released line prints the bare command.
        return (
            bool(old) == bool(new)
            and [Path(str(v)).stem for v in old[:1]] + old[1:] == [Path(str(v)).stem for v in new[:1]] + new[1:]
        )
    if isinstance(old, str):
        return not old.strip() or bool(new.strip())
    if isinstance(old, (list, dict)):
        return not old or bool(new)
    return True


SCHEMA_LIMITS = {"minimum", "maximum", "minItems", "maxItems", "minLength", "pattern", "additionalProperties"}


def admits_more(path, before, after):
    """A limit that a tool's input schema no longer names refuses nothing that a client sends. The call still checks
    it. The input itself must stay. Only text can lose its type, and only if the schema becomes empty: a client that
    knows no type sends text, which is wrong for a number, a switch or a list."""
    if path[0] != "tools" or "inputSchema" not in path[:-1]:
        return False
    if path[-2] == "properties":
        text = before[path].get("type", "string") == "string"
        return text and after.get(path) == {} and before[path].keys() <= SCHEMA_LIMITS | {"type"}
    parent = path[:-1]
    # A member of a list has no entry of its own, only its fields.
    kept = after.get(parent) if parent in after else {p[len(parent)] for p in after if p[:-1] == parent} or None
    if kept is None or path[-1] in kept:
        return False
    return path[-1] in SCHEMA_LIMITS or (kept == {} and path[-1] == "type" and before[path] == "string")


def missing_fixture_fields(old, new, reg):
    before, after = fixture_fields(old), fixture_fields(new)
    pairs = {}
    for row in R.items(reg, "renames"):
        if row.get("status") != "applied" or row["surface"] not in {"json_field", "mcp_field"}:
            continue
        for source, target in zip(row["from"], row["to"], strict=False):
            if source.isidentifier() and target.isidentifier():
                pairs.setdefault(source, set()).add(target)
    missing = []
    for path, value in sorted(before.items()):
        if path in after and preserves_fixture_value(path[-1], value, after[path]):
            continue
        if admits_more(path, before, after):
            continue
        # Removing a boolean constant from an MCP input schema admits both values.
        # Require the original named property, the same type and no replacement constraint.
        if (
            path == ("tools", '[[null, "dot_delegate"]]', "inputSchema", "properties", "ephemeral", "const")
            and value is True
            and before[path[:-1]] == {"type": "boolean", "const": value}
            and after.get(path[:-1]) == {"type": "boolean"}
        ):
            continue
        # Preserve the parent and the array depth. A target elsewhere cannot explain a loss.
        candidates = [()]
        for part in path:
            candidates = [(*parent, key) for parent in candidates for key in (part, *pairs.get(part, ()))]
        if not any(
            candidate in after and preserves_fixture_value(path[-1], value, after[candidate])
            for candidate in candidates
        ):
            missing.append(".".join(path))
    return missing


def committed_fixture_changes(root, folder, reg, tree="released"):
    """Compare changed or deleted fixtures against the original contracts, HEAD and its merge base with the tree's
    baseline ref ([checker].tree_baseline_base, else baseline_base)."""
    relative = folder.resolve().relative_to(root).as_posix()
    # main first receives these contracts after their initial capture on the naming branch.
    revisions = {"HEAD", "4d7506ee7312254c4c477ffc1dfd21387c388c90"}  # PinnedCommit: original fixture contract.
    base = git(root, "merge-base", "HEAD", R.baseline_base(reg, tree))
    if base.returncode == 0:
        revisions.add(base.stdout.strip())
    for revision in sorted(revisions):
        changed = git(root, "diff", "--no-renames", "--name-only", "--diff-filter=MD", revision, "--", relative)
        if changed.returncode:
            raise CannotRun(f"cannot compare golden fixtures with {revision}")
        for filename in changed.stdout.splitlines():
            path = Path(filename)
            if path.suffix != ".json" or path.parent.as_posix() != relative:
                continue
            saved = git(root, "show", f"{revision}:{filename}")
            if saved.returncode:
                raise CannotRun(f"cannot read {filename} at {revision}")
            yield path.stem, json.loads(saved.stdout)


def renamed_fixture(name, document):
    """A fixture captured with the names of 0.1.x, in the names of 0.2.0. tools/rename_020.py writes the table."""
    path = NAMING / "renames-020.json"
    table = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    names, commands = table.get("names", {}), table.get("commands", {})
    fields, arguments = table.get("lease_fields", {}), table.get("arguments", {})

    def walk(value):
        if isinstance(value, dict):
            keys = fields if value.get("schema") == "compute/1" or value.get("kind") == "lease" else {}
            out = {keys.get(k, names.get(k, k)): walk(v) for k, v in value.items()}
            out.pop("", None)
            properties = (
                (value.get("inputSchema") or {}).get("properties") if str(value.get("name")) in arguments else None
            )
            if properties:
                moved = arguments[value["name"]]
                out["inputSchema"]["properties"] = {moved.get(k, k): walk(v) for k, v in properties.items()}
            return out
        if isinstance(value, list):
            words = [walk(v) for v in value]
            for old, new in ((k.split(), v.split()) for k, v in commands.items()):
                for i in range(len(words) - len(old), -1, -1):
                    if words[i : i + len(old)] == old:
                        words[i : i + len(old)] = new
            return words
        return names.get(value, value) if isinstance(value, str) else value

    # The table writes the long number of a lease handle as a star.
    handle = re.search(r"env-\d{32}", name)
    stem = name.replace(handle[0], "*") if handle else name
    return table.get("fixtures", {}).get(stem, stem).replace("*", handle[0] if handle else "*"), walk(document)


def compare_fixtures(folder, outputs, reg, write=False, committed=()):
    expected = {}
    problems = []
    for name, rec in sorted(outputs.items()):
        value = rec["value"]
        payload = value if isinstance(value, dict) else {"records": value}
        meta = {"command": rec["command"]} | ({"exit_code": rec["exit_code"]} if rec.get("exit_code") else {})
        expected[name] = {"_fixture": meta, **payload}
    for name, prior in (renamed_fixture(*row) for row in committed):
        if name not in expected:
            problems.append(f"{name}: committed fixture lost its producer")
            continue
        old_fields = {k: v for k, v in prior.items() if k != "_fixture"}
        for field in missing_fixture_fields(old_fields, expected[name], reg):
            problems.append(f"{name}: committed {field} missing or incompatible without an applied field rename")
    for path in folder.glob("*.json"):
        if path.stem not in expected:
            problems.append(f"{path.name}: fixture lost its producer")
    for name, document in expected.items():
        path = folder / f"{name}.json"
        if path.exists():
            old = json.loads(path.read_text(encoding="utf-8"))
            for field in missing_fixture_fields(
                {k: v for k, v in renamed_fixture(name, old)[1].items() if k != "_fixture"}, document, reg
            ):
                problems.append(f"{name}: {field} missing or incompatible without an applied field rename")
            if json.dumps(old, sort_keys=True) == json.dumps(document, sort_keys=True):
                continue
        if not write:
            problems.append(f"{name}: golden fixture differs or is missing")
    if problems:
        for problem in problems:
            print(problem)
        return 1
    if write:
        folder.mkdir(parents=True, exist_ok=True)
        for name, document in expected.items():
            (folder / f"{name}.json").write_text(
                json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
            )
    print(f"{len(expected)} fixtures {'written' if write else 'verified'}")
    return 0


def cmd_fixtures(args) -> int:
    root = Path(args.root).resolve() if args.root else REPO
    reg = load_registry(REGISTRY_PATH)
    tree = args.tree or detect_tree(reg, root)
    if tree not in FIXTURE_TREES:
        raise CannotRun(
            f"golden fixtures describe the trees {', '.join(FIXTURE_TREES)} (each checkout its own replies), not {tree}"
        )
    python = X.find_python(root)
    if not python:
        raise CannotRun(f"cannot find the {tree} package interpreter under {root}")
    with tempfile.TemporaryDirectory(prefix="naming-fixtures-") as tmp:
        out = Path(tmp) / "records.json"
        env = X.child_env()
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME", "XDG_CONFIG_HOME"):
            env[key] = tmp
        proc = subprocess.run(
            [str(python), "-I", "-B", str(TOOLS / "naming_fixtures.py"), "--out", str(out)],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if proc.returncode:
            raise CannotRun(f"fixture renderer exited {proc.returncode}: {proc.stderr[-1400:]}")
        outputs = json.loads(out.read_text(encoding="utf-8"))
    folder = Path(args.dir) if args.dir else root / "scripts/dot_bridge/tests/fixtures/naming"
    committed = committed_fixture_changes(root, folder, reg, tree) if not args.dir and (root / ".git").exists() else ()
    return compare_fixtures(folder, outputs, reg, args.write, committed)


def cmd_docs(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    doc_dir = Path(args.write)
    if not doc_dir.is_dir():
        raise CannotRun(f"--write folder {doc_dir} does not exist")
    changed = R.write_docs(reg, doc_dir, HELP_AUDIT if HELP_AUDIT.exists() else None)
    print("rewrote: " + (", ".join(changed) or "nothing"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="naming_check",
        description="Check dot_bridge, cg_profile, their docs and skills against the naming registry "
        "(scripts/dot_bridge/naming/terms.toml). Writes files only when asked: baseline, inventory --write, "
        "fixtures --write, dump --out, scan --report and docs --write; everything else only reads.",
        epilog="Exit codes: 0 clean; 1 failing findings; 2 cannot run.",
    )
    ap.add_argument(
        "--registry",
        type=Path,
        default=REGISTRY,
        metavar="FILE",
        help="Registry file to use (default scripts/dot_bridge/naming/terms.toml next to this tool).",
    )
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    v = sub.add_parser(
        "validate",
        help="Validate the registry: schema, ids, prerequisites, renames, self-ban. Only reads.",
        description="Validate the registry: schema, ids, owners and kinds, prerequisites without cycles, "
        "confusable pairs, regexes, renames (a migration on every state or config rename, approval on every "
        "merge, registered MCP and error prefixes), fallbacks, credits statements, conflict coverage, and the "
        "self-ban: no banned or retired entry may flag a string the registry itself prescribes. Tables and term "
        "fields it does not know are kept and reported as warnings. Prints OK or the errors. Only reads.",
    )
    v.add_argument(
        "--docs",
        metavar="DIR",
        help="Also check that the generated sections of the naming documents in DIR equal the registry.",
    )
    v.add_argument(
        "--tree",
        choices=TREE_NAMES,
        help="Check rename targets against this tree's committed inventory (default: the tree of this checkout, "
        "detected as for scan).",
    )
    v.add_argument("--json", action="store_true", help="Print one JSON object on stdout.")

    def tree_args(p):
        p.add_argument(
            "--tree",
            choices=TREE_NAMES,
            help="Registry name of the tree: picks its baseline, its source patterns and entries scoped "
            "to it. Default: the [roots] name whose path equals --root, else the name of its git branch or folder "
            "([checker].tree_branches, tree_folders), else released.",
        )
        p.add_argument(
            "--root",
            metavar="DIR",
            help="Root of the tree to scan (default: the checkout this tool lives in). Only read.",
        )
        p.add_argument(
            "--baseline",
            metavar="FILE",
            help="Baseline file (default scripts/dot_bridge/naming/baseline-<tree>.json, or "
            "baseline-<tree>-static.json with --static).",
        )
        p.add_argument(
            "--baseline-base",
            metavar="REV",
            help="Compare the baseline with the one at the merge base of HEAD and REV (default "
            "[checker].tree_baseline_base for the tree, else baseline_base, main): every added or raised entry "
            "needs its fields, a fingerprint that recomputes and a real reason.",
        )
        src = p.add_mutually_exclusive_group()
        src.add_argument(
            "--dump", metavar="FILE", help="Read CLI and MCP text from a saved runtime dump instead of making one."
        )
        src.add_argument(
            "--python",
            metavar="EXE",
            help="Interpreter that imports the tree's own dot_bridge for the runtime dump (default: the "
            "tree's scripts/dot_bridge/.venv). The dump only builds the parser and lists tools. With no venv and "
            "no --static the scan cannot run (exit 2).",
        )
        src.add_argument(
            "--static",
            action="store_true",
            help="Skip the runtime dump and read help strings, option strings and tables from the source. It sees "
            "no MCP text, no parser choices and no server instructions, and its symbols differ from a runtime "
            "scan, so it is held by its own baseline (baseline-<tree>-static.json).",
        )
        p.add_argument(
            "--user-skills",
            metavar="DIR",
            help="Also scan installed skills in DIR and compare them with the repo skills. Their findings are "
            "not in the tree baseline: give such a run its own --baseline FILE.",
        )
        p.add_argument(
            "--t57",
            metavar="DIR",
            help="Also scan the design documents, evidence and naming documents under DIR. Their findings are "
            "warning and info only and never fail (allow markers and broken sources there included); slow: "
            "hundreds of evidence files.",
        )
        p.add_argument(
            "--surface",
            action="append",
            metavar="SURFACE",
            help="Check only this surface (repeatable): a [[surface]] id of the registry, for example cli_help, "
            "mcp_text, cli_message, py_identifier, prose or skill, or marker for allow markers (markers are listed "
            "only when marker is named or no --surface is given). A partial scan cannot shrink, rekey or record "
            "coverage.",
        )

    s = sub.add_parser(
        "scan",
        help="Scan one tree and fail on naming drift the baseline does not hold. Only reads (--report writes it).",
        description="Scan one tree: help text, MCP text, CLI messages, error codes, identifiers, JSON keys, "
        "comments, docs and skills. Fails on: an error or pending finding the baseline does not hold, a count "
        "above it, any strict hit, a baseline entry added or raised without its fields, fingerprint or a real "
        "reason, and a coverage drop. Only reads, except --report FILE.",
    )
    tree_args(s)
    s.add_argument(
        "--show",
        action="append",
        choices=SHOW_CHOICES,
        help="Which findings to list (repeatable). failing (default): only those that fail the ratchet; "
        "error: every error finding, baselined debt included; pending, warning, review, info: that outcome; "
        "all: every outcome; none: counts only (with --diff, still the review findings on changed lines).",
    )
    s.add_argument("--report", metavar="FILE", help="Also write the text report to FILE (every grown entry listed).")
    s.add_argument(
        "--report-show",
        action="append",
        choices=SHOW_CHOICES,
        help="Which findings the --report file lists (default: error and pending).",
    )
    s.add_argument(
        "--diff",
        metavar="BASE",
        help="Also list review findings on lines changed since the git revision BASE (they never fail).",
    )
    s.add_argument("--json", action="store_true", help="Print one JSON object on stdout instead of the text report.")

    b = sub.add_parser(
        "baseline",
        help="Write the baseline file: first baseline, shrink, accept, record coverage, rekey.",
        description="Maintain the ratchet file (the only file it writes). --init writes a first baseline from the "
        "current error and pending findings and refuses if one exists. --shrink removes or lowers entries that no "
        "longer match and never adds; it is refused on a partial scan (--surface, --static, --t57, --user-skills) "
        "and when units dropped, because then findings were lost, not fixed. --accept adds the current findings "
        "of one fingerprint, or of a rule or entry with --all, lists each one with file:line, and refuses strict "
        "and frozen rules and rename_applied. --coverage records the current units per file and surface. --rekey "
        "moves entries whose findings only changed heading, symbol or file. Every reason must be a real one.",
    )
    tree_args(b)
    action = b.add_mutually_exclusive_group(required=True)
    action.add_argument("--init", action="store_true", help="Write the first baseline (refused if the file exists).")
    action.add_argument(
        "--shrink",
        action="store_true",
        help="Remove or lower entries that no longer match (refused on a partial scan or a coverage drop).",
    )
    action.add_argument(
        "--accept",
        metavar="KEY",
        help="Accept the current error and pending findings of this fingerprint; a rule id, entry key (B-..., "
        "R-...) or a glob of them needs --all. Strict and frozen rules and rename_applied are never accepted.",
    )
    action.add_argument(
        "--coverage",
        action="store_true",
        help="Record the current units per file and per surface (accepts a coverage drop, with --reason).",
    )
    action.add_argument(
        "--rekey",
        action="store_true",
        help="Move entries whose findings changed only heading, symbol or file (same rule, match and count).",
    )
    b.add_argument("--all", action="store_true", help="With --accept KEY: confirm every current finding of KEY.")
    b.add_argument(
        "--reason",
        metavar="TEXT",
        help="Why (needed by --init, --accept, --coverage and --rekey): a real reason, at least "
        "[checker].reason_min_chars characters and reason_min_words words.",
    )

    d = sub.add_parser(
        "dump",
        help="Write the runtime dump of one tree to --out FILE, for --dump.",
        description="Run naming_dump.py with the tree's own interpreter and write its JSON to --out (the only "
        "file it writes). It builds the parser, lists MCP tools and calls pure output builders; it changes "
        "nothing. Exit 1 when a section failed.",
    )
    d.add_argument("--root", metavar="DIR", help="Root of the tree (default: this checkout).")
    d.add_argument("--python", metavar="EXE", help="Interpreter to use (default: the tree's .venv).")
    d.add_argument("--out", metavar="FILE", required=True, help="File to write the dump JSON to.")

    i = sub.add_parser(
        "inventory",
        help="Check that no command, option, choice, MCP tool or error code disappeared (--write saves it).",
        description="Compare the tree's capabilities (commands, aliases, options, shared options per command "
        "path, choice values, MCP tools, properties and enum values, error codes, environment variables, state "
        "paths) with a saved inventory. Anything missing fails unless an applied rename names exactly that item "
        "within its own kind and its new spelling is present. Only reads; --write saves the current inventory.",
    )
    i.add_argument("--tree", choices=TREE_NAMES, help="Registry name of the tree, as for scan.")
    i.add_argument("--root", metavar="DIR", help="Root of the tree (default: this checkout). Only read.")
    i.add_argument("--dump", metavar="FILE", help="Read the capabilities from a saved runtime dump.")
    i.add_argument("--python", metavar="EXE", help="Interpreter for the runtime dump (default: the tree's .venv).")
    i.add_argument(
        "--inventory",
        metavar="FILE",
        help="Inventory file (default scripts/dot_bridge/naming/inventory-<tree>.json).",
    )
    i.add_argument("--write", action="store_true", help="Write the current inventory instead of comparing.")

    fx = sub.add_parser(
        "fixtures",
        help="Verify this tree's CLI and MCP output against its golden fixtures (released, rel020).",
        description="Compare complete offline replies. Use --write to record reviewed changes.",
    )
    fx.add_argument("--tree", choices=TREE_NAMES, help="Registry name of the tree, as for scan.")
    fx.add_argument("--root", metavar="DIR", help="Root of the tree (default: this checkout).")
    fx.add_argument("--dump", metavar="FILE", help="Read the outputs from a saved runtime dump.")
    fx.add_argument("--python", metavar="EXE", help="Interpreter for the runtime dump (default: the tree's .venv).")
    fx.add_argument(
        "--dir", metavar="DIR", help="Folder to write (default <tree>/scripts/dot_bridge/tests/fixtures/naming)."
    )
    fx.add_argument("--write", action="store_true", help="Write the rendered fixtures after checking for field loss.")

    g = sub.add_parser(
        "docs",
        help="Rewrite the registry-derived sections of the naming documents (writes files).",
        description="Rewrite only the text between generated markers of the naming documents in DIR.",
    )
    g.add_argument("--write", metavar="DIR", required=True, help="Folder that holds GLOSSARY.md and its siblings.")
    return ap


def main(argv: list | None = None) -> int:
    global REGISTRY_PATH
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # docs quote non-ASCII; cp1252 must not crash
        except (AttributeError, ValueError, OSError):
            pass  # a stream that cannot be reconfigured (a test capture) keeps its own encoding
    args = build_parser().parse_args(argv)
    REGISTRY_PATH = Path(args.registry).resolve()
    handlers = {
        "validate": cmd_validate,
        "scan": cmd_scan,
        "baseline": cmd_baseline,
        "dump": cmd_dump,
        "docs": cmd_docs,
        "inventory": cmd_inventory,
        "fixtures": cmd_fixtures,
    }
    try:
        return handlers[args.command](args)
    except CannotRun as exc:
        print(f"naming_check: cannot run: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
