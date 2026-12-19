# SPDX-License-Identifier: 0BSD
"""naming_check: keep dot_bridge, cg_profile and their docs and skills on one Dot and Codex vocabulary.

The registry is scripts/dot_bridge/naming/terms.toml (schema dot-bridge-terms/2). Run with Python 3.11 or later,
isolated and from any folder:

    python -I -B scripts/dot_bridge/tools/naming_check.py validate
    python -I -B scripts/dot_bridge/tools/naming_check.py scan
    python -I -B scripts/dot_bridge/tools/naming_check.py scan --tree dogfood --root ../ToolKit-wt/dogfood

Exit codes: 0 clean (warnings, pending, review and info may be printed); 1 findings that fail (registry invalid,
generated docs out of date, a finding the baseline does not hold, a count above the baseline); 2 cannot run (bad
arguments, unreadable registry, baseline or dump, a tree that does not exist, an empty scan scope).

Read-only, except `baseline` (writes the baseline file) and `docs --write` (rewrites generated doc sections).
No network call, no profile write, no Dot turn, no Codex turn.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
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
    if data.get("schema") != BASELINE_SCHEMA:
        raise CannotRun(f"{path} is not a {BASELINE_SCHEMA} file")
    return data


def baseline_counts(data: dict | None) -> dict:
    return {e["fingerprint"]: e for e in (data or {}).get("entries", [])}


def write_baseline(path: Path, tree: str, entries: list[dict]) -> None:
    entries = sorted(entries, key=lambda e: (e["rule"], e["file"], e["symbol"], e["match"], e["fingerprint"]))
    head = {
        "schema": BASELINE_SCHEMA,
        "tree": tree,
        "note": "Naming debt held by the ratchet. A finding not listed here, or a count above its entry, fails "
        "naming_check scan. Shrink with `baseline --shrink`; add only with `baseline --accept KEY "
        "--reason TEXT`.",
        "entries": [],
    }
    text = json.dumps(head, indent=1, ensure_ascii=False)
    body = ",\n".join("  " + json.dumps(e, ensure_ascii=False, sort_keys=True) for e in entries)
    text = text.replace('"entries": []', '"entries": [\n' + body + "\n ]" if entries else '"entries": []')
    path.write_text(text + "\n", encoding="utf-8", newline="\n")


def group_errors(findings: list) -> dict:
    groups: dict = defaultdict(list)
    for f in findings:
        if f.outcome == "error":
            groups[f.fingerprint].append(f)
    return groups


def ratchet(findings: list, base: dict) -> dict:
    groups = group_errors(findings)
    new, higher, shrinkable = [], [], []
    for fp, fs in groups.items():
        held = base.get(fp, {}).get("count", 0)
        if held == 0:
            new.extend(fs)
        elif len(fs) > held:
            higher.append((fp, len(fs), held, fs))
    for fp, e in base.items():
        cur = len(groups.get(fp, []))
        if cur < e.get("count", 0):
            shrinkable.append((fp, cur, e["count"], e))
    return {"groups": groups, "new": new, "higher": higher, "shrinkable": shrinkable}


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
        "reason": reason,
    }


# ------------------------------------------------------------------------------------------------------------------
# Tree setup
# ------------------------------------------------------------------------------------------------------------------


def load_registry(path: Path) -> dict:
    try:
        return R.load(path)
    except R.RegistryError as exc:
        raise CannotRun(str(exc)) from exc


def resolve_tree(reg: dict, args) -> X.Tree:
    root = Path(args.root).resolve() if args.root else REPO
    if not root.is_dir():
        raise CannotRun(f"tree root {root} does not exist")
    name = args.tree
    if not name:
        name = "released"
        for key, value in reg.get("roots", {}).items():
            if key in ("released", "dogfood", "c10a") and Path(value).resolve() == root:
                name = key
    if name not in ("released", "dogfood", "c10a"):
        raise CannotRun(f"--tree must be released, dogfood or c10a, not {name}")
    tree = X.Tree(name, root)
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
        elif not args.static:
            python = Path(args.python) if args.python else X.find_python(root)
            if python is None:
                tree.notes.append(f"no venv under {root}/scripts/dot_bridge/.venv: static fallback")
            else:
                tree.dump, tree.dump_source = X.run_dump(root, python)
    except X.ExtractError as exc:
        raise CannotRun(str(exc)) from exc
    if tree.dump is not None:
        for err in tree.dump.get("dump_errors", []):
            tree.notes.append(f"dump section failed: {err}")
    else:
        tree.dump_source = tree.dump_source or "static fallback (AST)"
    return tree


def git_head(root: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short=8", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        dirty = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    head = out.stdout.strip() or "unknown"
    return head + (" (uncommitted changes)" if dirty.stdout.strip() else "")


def changed_lines(root: Path, base: str) -> dict:
    """Lines added or changed since BASE, per file (for --diff)."""
    proc = subprocess.run(
        ["git", "-C", str(root), "diff", "-U0", "--no-color", base, "--"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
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
        out.append(f"  {r['id']:28} enforce={r['enforce']}{after:16} findings={per.get(r['id'], 0):5d}  {status}")
    out.append(
        f"  {'banned and retired entries':28} {len(S.R.entries(reg))} entries, "
        f"findings={sum(v for k, v in per.items() if k.startswith(('B-', 'R-'))):5d}  run"
    )
    out.append(f"  {'allow_marker':28} findings={per.get('allow_marker', 0):5d}  run")
    out.append(
        f"  {'rename_applied':28} findings={per.get('rename_applied', 0):5d}  run "
        f"(renames applied: {sum(1 for rn in R.items(reg, 'renames') if rn.get('status') == 'applied')})"
    )
    return out


def finding_line(f: S.Finding) -> str:
    say = f" -> say: {', '.join(f.say)}" if f.say else ""
    return f"{f.rule:30} {f.where():60} [{f.surface}] {f.symbol} :: {f.match!r}{say}"


def render(
    reg: dict, tree: X.Tree, res: S.ScanResult, rat: dict, base_path: Path, base: dict, show: set, diff: dict | None
) -> str:
    out = [
        f"naming_check scan  tree={tree.name}  root={tree.root.as_posix()}  commit={git_head(tree.root)}",
        f"registry {REGISTRY_PATH.as_posix()} sha256={R.digest(REGISTRY_PATH)[:16]}",
        f"source of CLI and MCP text: {tree.dump_source}"
        + (f" (dot_bridge {tree.dump.get('version')})" if tree.dump else ""),
        f"baseline {base_path.as_posix()}: {len(base)} fingerprints"
        + ("" if base_path.exists() else " (no baseline file yet: every error finding is new)"),
        "",
        "FILES READ: " + ", ".join(f"{k}={v}" for k, v in sorted(tree.files.items())),
        "UNITS CHECKED: " + ", ".join(f"{k}={v}" for k, v in sorted(res.units.items())),
    ]
    if res.notes:
        out += ["", "NOTES"] + [f"  {n}" for n in res.notes]
    out += ["", "RULES"] + rule_status_lines(reg, res)
    out += ["", "COUNTS PER RULE (findings by outcome)"] + count_table(reg, res)
    failing = len(rat["new"]) + sum(cur - held for _, cur, held, _ in rat["higher"])
    out += [
        "",
        "RATCHET",
        f"  error fingerprints now: {len(rat['groups'])} ({sum(len(v) for v in rat['groups'].values())} findings)",
        f"  new fingerprints: {len({f.fingerprint for f in rat['new']})} ({len(rat['new'])} findings)",
        f"  above their baseline count: {len(rat['higher'])}",
        f"  shrinkable baseline entries: {len(rat['shrinkable'])} (run baseline --shrink)",
        f"  verdict: {'FAIL' if failing else 'PASS'}",
    ]
    if rat["new"] or rat["higher"]:
        out += ["", "FAILING (not held by the baseline)"]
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
        return set()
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
    errs, warns, counts = R.validate(reg, HELP_AUDIT if HELP_AUDIT.exists() else None)
    if args.docs:
        doc_dir = Path(args.docs)
        if not doc_dir.is_dir():
            raise CannotRun(f"--docs folder {doc_dir} does not exist")
        errs += R.check_docs(reg, doc_dir, HELP_AUDIT if HELP_AUDIT.exists() else None)
    if args.json:
        print(json.dumps({"ok": not errs, "counts": counts, "errors": errs, "warnings": warns}, indent=1))
    else:
        print(" ".join(f"{k}={v}" for k, v in counts.items()))
        for w in warns:
            print("WARN", w)
        for e in errs:
            print("ERROR", e)
        print("OK" if not errs else f"{len(errs)} errors")
    return 0 if not errs else 1


def cmd_scan(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    tree, res = run_scan(reg, args)
    base_path = Path(args.baseline) if args.baseline else NAMING / f"baseline-{tree.name}.json"
    base = baseline_counts(load_baseline(base_path))
    rat = ratchet(res.findings, base)
    diff = changed_lines(tree.root, args.diff) if args.diff else None
    show = show_set(args.show, bool(args.diff))
    failing = bool(rat["new"] or rat["higher"])
    if args.json:
        listed = [f for f in res.findings if f.outcome in show]
        if "failing" in (args.show or ["failing"]):
            listed = rat["new"] + [f for _, _, _, fs in rat["higher"] for f in fs]
        if diff is not None:
            listed += [f for f in res.findings if f.outcome == "review" and f.line in diff.get(f.file, set())]
        per = defaultdict(Counter)
        for f in res.findings:
            per[f.rule][f.outcome] += 1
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
                        "shrinkable": len(rat["shrinkable"]),
                    },
                    "errors": [],
                    "warnings": res.notes,
                    "rules": res.rule_status,
                    "findings": [f.as_dict() for f in listed],
                },
                indent=1,
                ensure_ascii=False,
            )
        )
    else:
        text = render(reg, tree, res, rat, base_path, base, show, diff)
        print(text, end="")
    if args.report:
        report_show = show_set(args.report_show or ["error", "pending"], bool(args.diff))
        Path(args.report).write_text(
            render(reg, tree, res, rat, base_path, base, report_show, diff), encoding="utf-8", newline="\n"
        )
    return 1 if failing else 0


def cmd_baseline(args) -> int:
    reg = load_registry(REGISTRY_PATH)
    if (args.init or args.accept) and not args.reason:
        raise CannotRun("--init and --accept need --reason TEXT")
    tree, res = run_scan(reg, args)
    base_path = Path(args.baseline) if args.baseline else NAMING / f"baseline-{tree.name}.json"
    data = load_baseline(base_path)
    groups = group_errors(res.findings)
    if args.init:
        if data is not None:
            raise CannotRun(f"{base_path} exists; --init writes a first baseline only. Use --shrink or --accept.")
        entries = [entry_of(fs, args.reason) for fs in groups.values()]
        write_baseline(base_path, tree.name, entries)
        print(f"wrote {base_path}: {len(entries)} fingerprints, {sum(e['count'] for e in entries)} findings")
        return 0
    if data is None:
        raise CannotRun(f"no baseline at {base_path}; write the first one with --init --reason TEXT")
    base = baseline_counts(data)
    if args.shrink:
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
        write_baseline(base_path, tree.name, kept)
        print(f"wrote {base_path}: removed {removed}, lowered {lowered}, kept {len(kept)} fingerprints")
        return 0
    key = args.accept
    added = raised = 0
    for fp, fs in groups.items():
        if key not in (fs[0].rule, fp):
            continue
        if fp not in base:
            base[fp] = entry_of(fs, args.reason)
            added += 1
        elif len(fs) > base[fp]["count"]:
            base[fp] = dict(base[fp], count=len(fs), reason=f"{base[fp].get('reason', '')}; {args.reason}".strip("; "))
            raised += 1
    if not added and not raised:
        print(f"nothing to accept for {key}: no error finding above the baseline has that rule or fingerprint")
        return 1
    write_baseline(base_path, tree.name, list(base.values()))
    print(f"wrote {base_path}: added {added}, raised {raised} fingerprints for {key}")
    return 0


INVENTORY_SCHEMA = "dot-bridge-naming-inventory/1"


def inventory_of(dump: dict) -> dict:
    """Every capability name the runtime dump shows: commands, options, choices, MCP tools, properties, enum values,
    error codes, environment variables and state paths. A name may be renamed; it may never just disappear."""
    inv: dict = {
        k: set()
        for k in (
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
    }
    for node in dump.get("cli", []):
        path = node["path"]
        for s in node.get("subs", []):
            inv["commands"].add(f"{path} {s['name']}".strip())
            inv["commands"].update(f"{path} {a} (alias)".strip() for a in s.get("aliases", []))
        for a in node.get("args", []):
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


def explained(item: str, reg: dict) -> str | None:
    """An applied rename, or an approved merge, whose old spelling is part of `item`."""
    for rn in R.items(reg, "renames"):
        ok = rn.get("status") == "applied" and (not rn.get("merge") or rn.get("approved"))
        if ok and any(old and old.split(" (")[0] in item for old in rn.get("from", [])):
            return rn["id"]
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
                gone.append((kind, item, explained(item, reg)))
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
    return 0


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
        "(scripts/dot_bridge/naming/terms.toml). Read-only except baseline and docs --write.",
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
        help="Validate the registry: schema, ids, prerequisites, renames, self-ban.",
        description="Validate the registry: schema, ids, owners and kinds, prerequisites without cycles, "
        "confusable pairs, regexes, renames (a migration on every state or config rename, approval on every "
        "merge, registered MCP and error prefixes), fallbacks, credits statements, conflict coverage, and the "
        "self-ban: no banned or retired entry may flag a string the registry itself prescribes. Prints OK or "
        "the errors.",
    )
    v.add_argument(
        "--docs",
        metavar="DIR",
        help="Also check that the generated sections of the naming documents in DIR equal the registry.",
    )
    v.add_argument("--json", action="store_true", help="Print one JSON object on stdout.")

    def tree_args(p):
        p.add_argument(
            "--tree",
            choices=("released", "dogfood", "c10a"),
            help="Registry name of the tree: picks its baseline, its source patterns and entries scoped "
            "to it. Default: the [roots] name whose path equals --root, else released.",
        )
        p.add_argument(
            "--root",
            metavar="DIR",
            help="Root of the tree to scan (default: the checkout this tool lives in). Only read.",
        )
        p.add_argument(
            "--baseline", metavar="FILE", help="Baseline file (default scripts/dot_bridge/naming/baseline-<tree>.json)."
        )
        src = p.add_mutually_exclusive_group()
        src.add_argument(
            "--dump", metavar="FILE", help="Read CLI and MCP text from a saved runtime dump instead of making one."
        )
        src.add_argument(
            "--python",
            metavar="EXE",
            help="Interpreter that imports the tree's own dot_bridge for the runtime dump (default: the "
            "tree's scripts/dot_bridge/.venv). The dump only builds the parser and lists tools.",
        )
        src.add_argument(
            "--static",
            action="store_true",
            help="Skip the runtime dump and read help strings, option strings and tables from the "
            "source (fallback: no MCP text, no parser choices).",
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
            help="Also scan the design documents, evidence and naming documents under DIR (warning and info "
            "only, never failing; slow: hundreds of evidence files).",
        )
        p.add_argument(
            "--surface",
            action="append",
            metavar="SURFACE",
            help="Check only this surface (repeatable): a [[surface]] id of the registry, for example cli_help, "
            "mcp_text, py_identifier, prose or skill, or marker for allow markers.",
        )

    s = sub.add_parser(
        "scan",
        help="Scan one tree and fail on naming drift the baseline does not hold.",
        description="Scan one tree: help text, MCP text, error codes, identifiers, comments, docs and "
        "skills. Error findings the baseline does not hold, or counts above it, fail.",
    )
    tree_args(s)
    s.add_argument(
        "--show",
        action="append",
        choices=SHOW_CHOICES,
        help="Which findings to list (repeatable). failing (default): only those that fail the ratchet; "
        "error: every error finding, baselined debt included; pending, warning, review, info: that outcome; "
        "all: every outcome; none: counts only.",
    )
    s.add_argument("--report", metavar="FILE", help="Also write the text report to FILE.")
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
        help="Write the first baseline, shrink it, or accept findings with a reason.",
        description="Maintain the ratchet file. --init writes a first baseline from the current error "
        "findings and refuses if one exists. --shrink removes or lowers entries that no "
        "longer match and never adds. --accept adds the current findings of one rule, "
        "entry or fingerprint, with a reason written into the file.",
    )
    tree_args(b)
    action = b.add_mutually_exclusive_group(required=True)
    action.add_argument("--init", action="store_true", help="Write the first baseline (refused if the file exists).")
    action.add_argument("--shrink", action="store_true", help="Remove or lower entries that no longer match.")
    action.add_argument(
        "--accept",
        metavar="KEY",
        help="Accept the current error findings of this rule id, entry key (B-..., R-...) or fingerprint.",
    )
    b.add_argument("--reason", metavar="TEXT", help="Why the findings are accepted (needed by --init and --accept).")

    d = sub.add_parser(
        "dump",
        help="Write the runtime dump of one tree to a file, for --dump.",
        description="Run naming_dump.py with the tree's own interpreter and write its JSON to --out. "
        "It builds the parser and lists MCP tools; it changes nothing.",
    )
    d.add_argument("--root", metavar="DIR", help="Root of the tree (default: this checkout).")
    d.add_argument("--python", metavar="EXE", help="Interpreter to use (default: the tree's .venv).")
    d.add_argument("--out", metavar="FILE", required=True, help="File to write the dump JSON to.")

    i = sub.add_parser(
        "inventory",
        help="Check that no command, option, choice, MCP tool or error code disappeared.",
        description="Compare the tree's capabilities (commands, aliases, options, choice values, MCP tools, "
        "properties and enum values, error codes, environment variables, state paths) with a saved inventory. "
        "Anything missing fails unless an applied rename explains it. --write saves the current inventory.",
    )
    i.add_argument("--tree", choices=("released", "dogfood", "c10a"), help="Registry name of the tree, as for scan.")
    i.add_argument("--root", metavar="DIR", help="Root of the tree (default: this checkout). Only read.")
    i.add_argument("--dump", metavar="FILE", help="Read the capabilities from a saved runtime dump.")
    i.add_argument("--python", metavar="EXE", help="Interpreter for the runtime dump (default: the tree's .venv).")
    i.add_argument(
        "--inventory",
        metavar="FILE",
        help="Inventory file (default scripts/dot_bridge/naming/inventory-<tree>.json).",
    )
    i.add_argument("--write", action="store_true", help="Write the current inventory instead of comparing.")

    g = sub.add_parser(
        "docs",
        help="Rewrite the registry-derived sections of the naming documents.",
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
    }
    try:
        return handlers[args.command](args)
    except CannotRun as exc:
        print(f"naming_check: cannot run: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
