# SPDX-License-Identifier: 0BSD
"""Offline examples and references. Parse commands, never execute examples."""

import ast
import json
import os
import re
import shlex
import subprocess
from functools import cache
from pathlib import Path
from urllib.parse import unquote

from .windows_console import BACKGROUND
from . import agent_spec
from .arguments import check
from .doc_spec import HERE, PROFILE, ROOT, example_arguments, parse
from .errors import ValidationError
from .registry import FILES

BRIDGE = HERE.parents[1]
FENCES = re.compile(r"^```([^\n]*)\n(.*?)^```[ \t]*$", re.M | re.S)
COMMAND = re.compile(r"""(?:^|\s|/|\\)(dot_bridge|cg_profile)(?:\.(?:ps1|cmd|exe))?['"]?\)?\s+(.+)$""")
INLINE = re.compile(r"`([^`\n]+)`")
CALL = re.compile(r"(?:worker|bridge|dot|env|compute)_\w+\(.*\)$", re.S)


def validate_call(call, spec):
    # Examples use MCP JSON or keyword notation. Accept literal values only.
    node = ast.parse(call, mode="eval").body
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
        raise ValueError("Expected MCP call")
    name = node.func.id
    if name not in spec.tools:
        raise ValueError(f"Unknown MCP call {name}")
    for n in ast.walk(node):
        if isinstance(n, ast.Dict):
            for i, key in enumerate(n.keys):
                if isinstance(key, ast.Name):
                    n.keys[i] = ast.Constant(key.id)

    class Constants(ast.NodeTransformer):
        def visit_Name(self, n):
            return ast.Constant({"true": True, "false": False, "null": None}[n.id])

    def literal(v):
        return ast.literal_eval(Constants().visit(v))

    if node.args:
        if len(node.args) != 1 or node.keywords:
            raise ValueError(f"Use one JSON object for {name}")
        args = literal(node.args[0])
    else:
        args = {k.arg: literal(k.value) for k in node.keywords}
        if len(args) != len(node.keywords):
            raise ValueError(f"Repeated field in {name}")
    validated = False
    for ad, modes in spec.tools[name].variants.items():
        needs_root = (
            "save_to" in args
            or args.get("export_artifacts")
            or any(isinstance(item, str) for item in (args["files"] if isinstance(args.get("files"), list) else []))
        )
        if needs_root and not any("stdio" in s or "+files" in s for s in modes):
            continue
        if args.get("mode") == "subagent" and not any("+credits" in s for s in modes):
            continue
        check(example_arguments(name, args), json.loads(ad)["inputSchema"])
        if (
            name == "worker_spawn"
            and agent_spec.BATCH_INPUT not in args
            and not args.keys() >= set(agent_spec.SOLO_INPUTS)
        ):
            raise ValidationError(agent_spec.SPAWN_RULE)
        validated = True
    if not validated:
        raise ValueError(f"No eligible transport for {name}")


def examples(text, spec, profile_examples):
    count = 0

    def command(line):
        nonlocal count
        if line.startswith("uv "):
            if "-m dot_bridge.docs" in line and shlex.split(line)[-1] not in ("--write", "--check"):
                raise ValueError("Bad docs command")
            return
        match = COMMAND.search(line)
        if not match:
            return
        program, args = match.groups()
        args = args.split(" #", 1)[0]
        if not args.strip():
            raise ValueError(f"Missing {program} command")
        if program == "cg_profile":
            if args == "list [-Json]":
                args = "list -Json"
            profile_examples.add("cg_profile " + args)
        else:
            if "$(" in args or re.search(r"(&&|;|\|\|)", args):
                raise ValueError(f"Unsupported shell expression {args}")
            # Preserve native Windows paths. Quoted JSON and ordinary shell words use POSIX escaping.
            words = shlex.split(args.replace(".\\", ".\\\\"), comments=True)
            parse(spec.cli[""].parser, words)
        count += 1

    for lang, body in FENCES.findall(text):
        if lang == "json":
            obj = json.loads(body)
            if isinstance(obj, dict) and "inputSchema" in obj:
                name = obj["name"]
                if (
                    json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                    not in spec.tools[name].variants
                ):
                    raise ValueError(f"Stale schema {name}")
            continue
        if lang == "text" and re.match(r"(?:worker|bridge|dot|env|compute)_\w+\(", body):
            for node in ast.parse(body).body:
                validate_call(ast.get_source_segment(body, node), spec)
                count += 1
        else:
            for line in re.sub(r"[`\\]\r?\n", " ", body).splitlines():
                if line.lstrip().startswith("#"):
                    continue
                command(line.strip())
    prose = FENCES.sub("", text)
    if re.search(r"^```", prose, re.M):
        raise ValueError("Unpaired fenced example")
    for item in INLINE.findall(prose):
        if CALL.fullmatch(item):
            validate_call(item, spec)
            count += 1
        elif re.match(r"(?:& |(?:\S*[/\\])?(?:dot_bridge|cg_profile)(?:\.(?:ps1|cmd))? )", item):
            command(item)
    return count


def bind_profiles(commands):
    if not commands:
        raise ValueError("No profile examples")
    proc = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(HERE / "doc_profile.ps1"), str(PROFILE), "-Bind"],
        input=json.dumps(sorted(commands)),
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=240,  # Against a hang only, as in doc_spec.profile.
        **BACKGROUND,
    )
    if proc.returncode:
        raise ValueError(f"Profile example: {proc.stderr[:800]}")


@cache
def repository():
    # Match the gate's tracked and non-ignored working tree. Preserve exact case even on Windows.
    files = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT, **BACKGROUND
    )
    paths = {name.decode("utf8") for name in files.split(b"\0") if name}
    return paths | {p.as_posix() for name in paths for p in Path(name).parents}


def citations(path, text):
    roots = [path.parent, ROOT, BRIDGE, HERE, BRIDGE / "cloud_worker", PROFILE.parent]

    def resolve(name, link=False):
        name, _, anchor = unquote(name).partition("#")
        if "://" in name or name.startswith(("mailto:", "~/", "$", "/workspace/")):
            return
        name = name.replace("\\", "/")
        source, _, line = name.partition(":")
        for base in [path.parent] if link else roots:
            candidate = (base / source).resolve() if source else path
            if not candidate.is_relative_to(ROOT) or not candidate.exists():
                continue
            spelled = Path(os.path.abspath(base / source)) if source else path
            if not spelled.is_relative_to(ROOT) or spelled.relative_to(ROOT).as_posix() not in repository():
                continue
            if not line and not anchor:
                return
            if not candidate.is_file():
                continue
            data = text if candidate == path else candidate.read_text(encoding="utf-8")
            if anchor.startswith("L") and anchor[1:2].isdigit():
                line = anchor.replace("L", "")
            elif anchor:
                slugs = {
                    re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)", data, re.M)
                }
                if anchor not in slugs:
                    raise ValueError(f"Missing anchor {anchor} in {name}")
            if line:
                first, *last = map(int, line.split("-"))
                if not 1 <= first <= (last or [first])[0] <= len(data.splitlines()):
                    raise ValueError(f"Bad line {name}")
            return
        if (
            not link
            and not line
            and not anchor
            and any(source in k for k in FILES if not k.startswith("scripts/") and not source.endswith((".py", ".go")))
        ):
            return
        raise ValueError(f"Missing path {name}")

    for dest in re.findall(r"\]\(([^)\s]+)\)", text):
        resolve(dest, True)
    for token in INLINE.findall(text):
        if re.fullmatch(r"[\w./\\-]+\.(?:ps1|py|cmd|sh|md|go)(?::\d+(?:-\d+)?)?", token):
            resolve(token)
    for dest in re.findall(r"(?<![\w/])(?:scripts|tools|skills|docs)/[\w./-]+\.(?:ps1|py|cmd|sh|md|go)\b", text):
        resolve(dest)
