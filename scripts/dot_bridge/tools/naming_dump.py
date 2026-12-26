# SPDX-License-Identifier: 0BSD
"""Read-only runtime dump of one dot_bridge tree, for the naming checker.

Run it with the tree's own interpreter, from a neutral folder, so the tree's own package is imported:

    <tree>/scripts/dot_bridge/.venv/Scripts/python.exe -I -B naming_dump.py --out FILE

It builds the command-line parser, lists the MCP tools of every tool set and mode, renders the server instructions,
copies the error, environment and file tables, and calls a fixed list of pure output builders (the functions that
read-only --json commands print, for the golden JSON fixtures). It makes no network call, starts no turn, runs no
command, writes no profile state and changes nothing; the only file it writes is FILE. Every section is attempted on
its own: a section that fails is recorded in "dump_errors" and the others still run (the checker then refuses to scan
with a partial dump).
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import traceback

SCHEMA = "dot-bridge-naming-dump/1"


def _parser_walk(errors: list) -> list:
    from dot_bridge import cli

    parser = cli._build_parser()
    nodes: list = []
    seen_actions: set = set()

    def walk(p: argparse.ArgumentParser, path: list) -> None:
        rec = {
            "path": " ".join(path),
            "prog": p.prog,
            "description": p.description,
            "epilog": p.epilog,
            "args": [],
            "subs": [],
            "shared_args": [],  # actions shared with a parent parser: listed per path for the inventory
        }
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                helps = {ca.dest: ca.help for ca in action._choices_actions}
                names: dict = {}
                for name, sub in action.choices.items():
                    names.setdefault(id(sub), []).append(name)
                done: set = set()
                for name, sub in action.choices.items():
                    if id(sub) in done:
                        continue
                    done.add(id(sub))
                    rec["subs"].append({"name": name, "aliases": names[id(sub)][1:], "help": helps.get(name)})
                    walk(sub, path + [name])
                continue
            # A parent parser's actions are shared by reference with every child: report each action once in "args"
            # (the text scan), and list it under every path in "shared_args" (the capability inventory).
            if id(action) in seen_actions:
                choices = None
                if action.choices is not None and not isinstance(action.choices, dict):
                    choices = [c if isinstance(c, (str, int, float)) else repr(c) for c in action.choices]
                shared = {"opts": list(action.option_strings), "dest": action.dest, "choices": choices}
                rec["shared_args"].append(shared)
                continue
            seen_actions.add(id(action))
            hidden = action.help == argparse.SUPPRESS
            choices = None
            if action.choices is not None and not isinstance(action.choices, dict):
                choices = [c if isinstance(c, (str, int, float)) else repr(c) for c in action.choices]
            rec["args"].append(
                {
                    "opts": list(action.option_strings),
                    "dest": action.dest,
                    "help": None if hidden else action.help,
                    "hidden": hidden,
                    "choices": choices,
                    "default": None if action.default in (None, argparse.SUPPRESS) else repr(action.default),
                    "metavar": action.metavar if isinstance(action.metavar, str) else None,
                    "required": bool(action.required),
                    "kind": type(action).__name__,
                }
            )
        nodes.append(rec)

    walk(parser, [])
    return nodes


def _mcp(errors: list) -> dict:
    from dot_bridge import doc_spec

    tools: dict = {}
    for mode, listing in doc_spec.listings():
        for ad in listing:
            rec = tools.setdefault(ad["name"], {"modes": [], "descriptions": [], "properties": {}})
            if mode not in rec["modes"]:
                rec["modes"].append(mode)
            desc = ad.get("description") or ""
            if desc not in rec["descriptions"]:
                rec["descriptions"].append(desc)
            _props(rec["properties"], (ad.get("inputSchema") or {}).get("properties") or {}, "")
    return tools


def _props(out: dict, props: dict, prefix: str) -> None:
    for key, value in props.items():
        if not isinstance(value, dict):
            continue
        name = prefix + key
        row = out.setdefault(name, {"descriptions": [], "enum": [], "types": []})
        desc = value.get("description")
        desc = desc if isinstance(desc, str) else ""  # "" marks a property with no description
        if desc not in row["descriptions"]:
            row["descriptions"].append(desc)
        for item in value.get("enum") or []:
            if isinstance(item, str) and item not in row["enum"]:
                row["enum"].append(item)
        typ = value.get("type")
        if isinstance(typ, str) and typ not in row["types"]:
            row["types"].append(typ)
        if isinstance(value.get("properties"), dict):
            _props(out, value["properties"], name + ".")
        items = value.get("items")
        if isinstance(items, dict) and isinstance(items.get("properties"), dict):
            _props(out, items["properties"], name + "[].")


def _instructions(errors: list) -> dict:
    from dot_bridge import agent_spec

    out: dict = {}
    for tool_set, credits, remote in itertools.product(("workers", "full"), (False, True), (False, True)):
        key = f"{tool_set}{' +credits' if credits else ''}{' +remote_files' if remote else ''}"
        try:
            out[key] = agent_spec.server_instructions(
                allow_codex_credits=credits, max_wait=30, page_chars=6000, remote_files=remote, tool_set=tool_set
            )
        except TypeError as exc:  # an older or newer signature: record it, keep the other sections
            errors.append(f"server_instructions {key}: {exc}")
    index = getattr(agent_spec, "INDEX", None)
    if isinstance(index, str):
        out["INDEX"] = index
    return out


def _errors(errors: list) -> dict:
    from dot_bridge import agent_spec, registry

    codes = getattr(agent_spec, "ERROR_CODES", {}) or {}
    aliases = getattr(agent_spec, "ERROR_ALIASES", {}) or {}
    failures = getattr(registry, "FAILURES", {}) or {}
    return {
        "ERROR_CODES": {k: str(v) for k, v in codes.items()},
        "ERROR_ALIASES": {k: str(v) for k, v in aliases.items()},
        "FAILURES": {k: str(getattr(v, "recovery", v)) for k, v in failures.items()},
    }


def _tables(errors: list) -> dict:
    from dot_bridge import registry

    env = getattr(registry, "ENVIRONMENT", {}) or {}
    files = getattr(registry, "FILES", {}) or {}
    return {
        "ENVIRONMENT": {
            k: {"reader": getattr(v, "reader", ""), "purpose": getattr(v, "purpose", "")} for k, v in env.items()
        },
        "FILES": {
            k: {"location": getattr(v, "location", ""), "purpose": getattr(v, "purpose", "")} for k, v in files.items()
        },
    }


# Pure output builders of read-only --json commands: (fixture name, command, module, function). Each is called with no
# argument; it must read nothing but the installed package (no profile, no network, no subprocess). Add one only
# after reading its code.
OUTPUTS = (("version", "dot_bridge version --json", "dot_bridge.distribution", "version_info"),)


def _outputs(errors: list) -> dict:
    import importlib

    out: dict = {}
    for name, command, module, func in OUTPUTS:
        try:
            value = getattr(importlib.import_module(module), func)()
        except Exception as exc:  # noqa: BLE001 - one builder must not hide the others; it is reported
            errors.append(f"outputs {name}: {type(exc).__name__}: {exc}")
            continue
        out[name] = {"command": command, "source": f"{module}.{func}()", "value": value}
    return out


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description="Read-only runtime dump of one dot_bridge tree for the naming checker.")
    ap.add_argument("--out", required=True, help="File to write the dump JSON to.")
    args = ap.parse_args(argv)
    errors: list = []
    dump: dict = {"schema": SCHEMA}
    try:
        import dot_bridge

        dump["package_file"] = dot_bridge.__file__
        dump["version"] = getattr(dot_bridge, "__version__", "")
    except Exception as exc:  # noqa: BLE001 - nothing else can run without the package; report and stop
        print(f"cannot import dot_bridge: {exc}", file=sys.stderr)
        return 2
    for key, fn in (
        ("cli", _parser_walk),
        ("mcp", _mcp),
        ("instructions", _instructions),
        ("errors", _errors),
        ("tables", _tables),
        ("outputs", _outputs),
    ):
        try:
            dump[key] = fn(errors)
        except Exception:  # noqa: BLE001 - one failing section must not hide the others; it is reported
            errors.append(f"{key}: {traceback.format_exc(limit=3).strip().splitlines()[-1]}")
    dump["dump_errors"] = errors
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(dump, fh, indent=1, sort_keys=True, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
