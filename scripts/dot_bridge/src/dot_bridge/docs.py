# SPDX-License-Identifier: 0BSD
"""Regenerate the operator references or check the working tree without writing."""

import argparse
import difflib
import json
import re

from . import agent_spec, gateway, http_server, registry
from .capabilities import INDEX
from .doc_audit import audit
from .doc_examples import bind_profiles, citations, examples
from .doc_spec import HERE, ROOT, extract
from .documentation import HINT, stamped
from .recipes import GUIDES, OWNERS
from .reference import CLIENTS, COMPUTE, FEATURES, OUTBOUND
from .wire import DEFAULT_WIRE

SKILLS = ROOT / "skills"
BRIDGE = ROOT / "scripts/dot_bridge"
PROFILE = ROOT / "scripts/cg_profile"
REPAIR = "uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --write"


def literal(value):
    return "`" + str(value).replace("`", "").replace("\n", " ").replace("|", r"\|") + "`"


def table(head, rows):
    def line(cells):
        return "| " + " | ".join(cells) + " |"

    return "\n".join([line(head), line(["---"] * len(head)), *(line(list(map(literal, row))) for row in rows)])


def cli_text(spec, owner=None):
    out = [
        "## Command reference",
        "Run on the operator host. Replace sample IDs, folders and filenames "
        "before use. Read the selected profile first.",
        "Each example shows a separate task. Check the returned status "
        "before continuing. Review writes and credit use before dispatch.",
        "The tables give parser defaults. Runtime policy can override them.",
        "Shared options apply to each command. An inherited option keeps "
        "an earlier value when omitted. A question mark means optional input.",
        "The plus sign requires one or more values. An ellipsis takes "
        "the remaining arguments. Each group permits one member.",
    ]
    shared = spec.cli[""].options
    for key, cmd in spec.cli.items():
        if key and owner and cmd.owner != owner:
            continue
        out.append("### " + (key or "Shared controls"))
        out.append(literal(cmd.summary))
        out.append("```sh\ndot_bridge " + cmd.example + "\n```")
        options = [
            row
            for row in cmd.options
            if not key or not any(row[0] == n and ("inherited" in row[1] or row[1] == v) for n, v, _ in shared)
        ]
        if options:
            out.append(table(["Spelling", "Binding and arity", "Purpose"], options))
        if key == "delegate":
            out.append(
                "Use `dot_bridge delegate list`, `dot_bridge delegate "
                "status JOB_ID`, `dot_bridge delegate wait JOB_ID` or `dot_bridge delegate cancel JOB_ID`."
            )
        if key == "fleet" and owner is None:
            out.extend(
                [
                    "Start from the project directory. Fleet uses the selected Codex home's loopback "
                    "`dot_bridge` provider and its auth command. No token variable is needed.",
                    "Use `--account` with a profile or absolute home to change accounts on run or send. "
                    "The provider name, session home and original working directory stay fixed. "
                    "Fleet keeps the profile's sandbox and context window. Child input is closed.",
                    "Repeat the same file revision to check an active or completed submission. "
                    "Edit the message file before you send another turn.",
                    "Keep briefs free of credentials. Fleet sends UTF-8 briefs and messages through file-backed stdin. "
                    "Fleet asks each worker to append checkpoints to `progress-NAME.md`. "
                    "Codex writes its final answer to `last-NAME.md`. Protect both files.",
                    "Watch for stalls after 15 minutes without events or 30 minutes on one command. "
                    "Use `--idle-seconds` and `--command-seconds` to change these limits. "
                    "Use `fleet stop NAME` to stop the process tree. Nudge with `fleet send NAME --message next.md`.",
                    "A lost stream, nonzero exit or stall permits up to three resumes with exponential backoff. "
                    "Set `--retries 0` for manual recovery. A resume requires a recorded session. "
                    "A normal completion or an explicit stop ends supervision.",
                ]
            )
        if key == "workers":
            out.append(
                "Use `dot_bridge workers probe` to test a fork. Review "
                "idle entries before `dot_bridge workers gc`. Use `dot_bridge workers close KEY` for one worker."
            )
    return "\n\n".join(out)


def mcp_text(spec, owner=None):
    out = [
        "## Negotiated MCP tools",
        "Replace HANDLE with the worker value from env_start." if not owner or owner == "dot-bridge-cloud" else "",
        "Use tools/list before calling. Each example shows a tool and "
        "its JSON arguments. Check the result for errors before using its data.",
        "HTTP legacy omits named workers. Full stdio adds supervision "
        "with a verified workspace root. Podman controls test execution.",
        "Credits enable Codex routes. A root bounds workspace reads. Files denote a server result root on HTTP.",
        "Without a result root, HTTP uses inline files. Destructive operations "
        "can require separate permission even when listed.",
        "Personal fields require an explicit request where offered. Keep the default redaction for shared output.",
    ]
    for name, t in sorted(spec.tools.items()):
        if owner and owner != t.owner:
            continue
        out.append("### " + name)
        first = json.loads(next(iter(t.variants)))
        out.append(literal(first["description"]))
        out.append("`" + name + "(" + json.dumps(t.example, sort_keys=True) + ")`")
        fields = first["inputSchema"]
        out.append("Required inputs are " + literal(", ".join(fields["required"]) or "none") + ".")
        if owner:
            keys = sorted({k for ad in t.variants for k in json.loads(ad)["inputSchema"]["properties"]})
            out.append("Check availability for " + literal(", ".join(keys) or "no input fields") + ".")
            continue
        for ad, modes in sorted(t.variants.items()):
            out.append("Available with " + literal(", ".join(sorted(modes))) + ".")
            out.append("```json\n" + ad + "\n```")
    return "\n\n".join(out)


def profile_text(ps):
    out = [
        "## Profile reference",
        "PowerShell binds the parameters first. The table shows the options "
        "each handler consumes. An unknown command selects launch by name, alias or email.",
        "Use `-ConfigPath` for a separate registry. Use `-AppExe` to "
        "select the executable. Only install accepts `-Profile`.",
    ]
    for name, (syntax, reason, example) in ps["CommandSpec"].items():
        aliases = sorted(k for k, v in ps["CommandMap"].items() if v == name and k != name)
        out.append("### Profile " + name)
        out.append(
            reason
            + ". "
            + literal((name + " " + syntax).strip())
            + (". Aliases include " + literal(", ".join(aliases)) if aliases else "")
            + "."
        )
        out.append("```powershell\ncg_profile " + example + "\n```")
    out.append(table(["Parameter", "Declaration"], [("-" + name, value) for name, value in ps["Parameters"].items()]))
    out.append("Common parameters include " + literal(", ".join("-" + x for x in ps["Common"])) + ".")
    out.append(
        table(
            ["Configuration", "Keys or accepted values"],
            [
                (k, ", ".join(v))
                for k, v in ps.items()
                if k.endswith("Keys") or k.startswith("Gateway") and isinstance(v, list)
            ],
        )
    )
    out.append(table(["Gateway setting", "Forwarded flag"], sorted(ps["GatewayFlags"].items())))
    out.append("All forwarded bridge options include " + literal(", ".join(ps["Forward"])) + ".")
    return "\n\n".join(out)


def state_text(spec):
    return "\n\n".join(
        [
            "## Environment and child processes",
            "These names include process inputs and child handoffs. Never "
            "print credential values. Explicit gateway arguments take precedence.",
            "The gateway translates " + literal(gateway.ENV_TRANSLATIONS) + ".",
            "The gateway passes selected settings through " + literal(gateway.ENV_OVERRIDES) + ".",
            "It removes other bridge variables before setting the managed "
            "instance. The child receives the selected home.",
            table(
                ["Name", "Reader", "Purpose", "Sensitive"],
                [(k, v.reader, v.purpose, v.sensitive) for k, v in sorted(registry.ENVIRONMENT.items())],
            ),
            "## Files and ownership",
            "H means the Codex home. D means its `.dot_bridge` directory. "
            "U means the profile data folder. P means the registry sidecar.",
            "L means the launcher folder. A means Claude Code. R means the remote home. W means the worker home.",
            "F and J mean the worker state and share directories under `.local`. Braces and stars mark variable names.",
            table(
                ["Location", "Scope", "Owner", "Use"],
                [(k, v.scope, v.source, v.purpose) for k, v in sorted(registry.FILES.items())],
            ),
            "## Failure reference",
            "Preserve unknown upstream codes. Check the redacted message. Verify delivery before retrying a write.",
            table(
                ["Code", "Source", "Recovery"],
                [
                    (k, "agent_spec" if k in agent_spec.ERROR_CODES else registry.FAILURES[k].source, reason)
                    for k, reason in sorted(spec.errors.items())
                ],
            ),
            table(["JSON-RPC", "Meaning"], sorted(registry.RPC_ERRORS.items())),
            "CLI success returns 0. A refused operation normally returns "
            "1. Argument errors return 2. Child processes can return their own status.",
        ]
    )


def network_text(spec, *, manual=False):
    out = [
        "## HTTP dispatch",
        "Normal routes check Host and Origin. A principal must match "
        "the selected profile. The Desktop relay has its own guard.",
        "An unsupported path returns 404. Reinitialize an expired MCP "
        "session. Honor retry delays on quota and rate refusals.",
        table(
            ["Gateway setting", "Range"],
            [
                ("port", gateway.PORT_LIMITS),
                ("workerMax", gateway.WORKER_MAX_LIMITS),
                ("workerSpares", gateway.WORKER_SPARES_LIMITS),
                ("maxBodyMiB", gateway.MAX_BODY_MIB_LIMITS),
                ("rateLimitPerMinute", gateway.RATE_LIMIT_LIMITS),
            ],
        ),
        table(
            ["Server limit", "Default"],
            [
                (name, getattr(http_server, name))
                for name in (
                    "DEFAULT_MAX_CONCURRENT",
                    "DEFAULT_RATE_LIMIT_PER_MIN",
                    "MAX_BODY_BYTES",
                    "DEFAULT_SOCKET_TIMEOUT",
                    "DEFAULT_SSE_KEEPALIVE_SECONDS",
                    "SSE_SOCKET_TIMEOUT",
                    "WORKER_TOOL_DEADLINE_S",
                    "WORKER_TURN_TIMEOUT_S",
                )
            ],
        ),
        table(
            ["Method", "Path", "Access", "Behavior"], [(r.method, r.path, r.access, r.behavior) for r in spec.routes]
        ),
        *([CLIENTS, COMPUTE] if manual else []),
        "## Service dependencies",
        table(["Verb", "Endpoint", "Source"], OUTBOUND),
        "## Wire overrides",
        table(
            ["Section", "Keys or default"],
            [(k, sorted(v) if isinstance(v, dict) else v) for k, v in sorted(DEFAULT_WIRE.values.items())],
        ),
    ]
    methods = set()
    for path in HERE.glob("*.py"):
        if path.name == "reference.py":
            continue
        methods.update(re.findall(r'["\x27]([A-Za-z]+Service/[A-Z]\w+)["\x27]', path.read_text(encoding="utf8")))
    out.append(table(["ASB method"], [(method,) for method in sorted(methods)]))
    out.append("## Feature selection\n\n" + table(["Area", "Control", "Source"], FEATURES))
    return "\n\n".join(out)


def skills(spec):
    catalog = []
    for name, record in OWNERS.items():
        intro = record["description"]
        catalog.append(f"| [`{name}/`]({name}/SKILL.md) | {intro} |")
        guide = GUIDES.get(name)
        if not guide:
            guide = agent_spec.render_skill((HERE / "delegation.md.in").read_text(encoding="utf8"))
        parts = [
            f"---\nname: {name}\ndescription: {json.dumps(intro)}\n---",
            "# " + name,
            INDEX,
            "Install from the ToolKit root with `uv tool install --python "
            "3.13 ./scripts/dot_bridge`. Use `dot_bridge --help` or `cg_profile help`.",
            guide.strip(),
        ]
        if name == "cg-profile":
            parts.append(profile_text(spec.profile))
        else:
            parts.append(cli_text(spec, name))
        if record["tools"]:
            parts.append(mcp_text(spec, name))
        if name == "dot-bridge-operator":
            parts.extend([network_text(spec), state_text(spec)])
        if name == "dot-bridge-cloud":
            pins = [
                line.split("\t")[:2]
                for line in (BRIDGE / "cloud_worker/pins.tsv").read_text().splitlines()
                if line and not line.startswith("#")
            ]
            parts.append(
                table(
                    ["Worker dependency", "Pinned version"],
                    [
                        (name, "PinnedRef=" + version if re.fullmatch("[0-9a-f]{40}", version) else version)
                        for name, version in pins
                    ],
                )
            )
        yield SKILLS / name / "SKILL.md", stamped("\n\n".join(parts) + "\n")
    yield SKILLS / "CAPABILITIES.md", "# Bridge capabilities\n\n" + INDEX + "\n"
    yield SKILLS / "AGENTS.md", HINT
    yield (
        SKILLS / "README.md",
        (HERE / "catalog.md.in").read_text(encoding="utf8").replace("{skills}", "\n".join(catalog)),
    )


MARKER = re.compile(r"<!-- bridge-docs:(begin|end) ([a-z-]+) -->")


def sections(source, blocks):
    seen = set()
    active = None
    out = []
    for lineno, line in enumerate(source.splitlines(), 1):
        if "bridge-docs:" not in line:
            if not active:
                out.append(line)
            continue
        m = MARKER.fullmatch(line)
        if not m:
            raise ValueError(f"Malformed bridge-docs marker at {lineno}")
        kind, key = m.groups()
        if key not in blocks:
            raise ValueError(f"Unknown marker {key}")
        if kind == "begin":
            if active:
                raise ValueError(f"Nested marker {key}")
            if key in seen:
                raise ValueError(f"Repeated marker {key}")
            seen.add(key)
            active = key
            out.extend([line, blocks[key]])
        else:
            if active != key:
                raise ValueError(f"Orphan marker {key}")
            active = None
            out.append(line)
    if active or seen != blocks.keys():
        raise ValueError(f"Missing marker {active or blocks.keys() - seen}")
    return "\n".join(out) + "\n"


def manuals(spec):
    yield (
        BRIDGE / "README.md",
        {
            "index": INDEX,
            "commands": cli_text(spec),
            "mcp": mcp_text(spec),
            "network": network_text(spec, manual=True),
            "state": state_text(spec),
        },
    )
    yield PROFILE / "README.md", {"index": INDEX, "profile": profile_text(spec.profile)}


def compare(path, expected):
    if not path.is_file():
        raise ValueError(f"Missing output {path}")
    actual = path.read_bytes()
    if actual == expected.encode():
        return
    diff = difflib.unified_diff(actual.decode("utf8").splitlines(), expected.splitlines(), n=1)
    detail = "\n".join(line[:180] for line in list(diff)[:9])
    raise ValueError(f"Stale generated content in {path}\n{detail or 'Check UTF-8 and LF endings'}")


def outputs(spec):
    for path, blocks in manuals(spec):
        yield path, sections(path.read_text(encoding="utf8"), blocks)
    yield from skills(spec)


def coverage(spec, files):
    """Require each surface in the manual and the body of the owning skill."""
    manual = files[BRIDGE / "README.md"]
    skills = {name: files[SKILLS / name / "SKILL.md"] for name in OWNERS}
    for cmd in spec.cli.values():
        recipe = "```sh\ndot_bridge " + cmd.example + "\n```"
        for output in (manual, skills[cmd.owner]):
            if recipe not in output:
                raise ValueError(f"Missing CLI recipe {cmd.path} in {cmd.owner}")
            for names, _, _ in cmd.options:
                if literal(names) not in output:
                    raise ValueError(f"Missing option {cmd.path} {names}")
    for tool in spec.tools.values():
        recipe = tool.name + "(" + json.dumps(tool.example, sort_keys=True) + ")"
        for output in (manual, skills[tool.owner]):
            if recipe not in output:
                raise ValueError(f"Missing MCP recipe {tool.name} in {tool.owner}")
    for collection in (spec.errors, registry.ENVIRONMENT, registry.FILES, registry.RPC_ERRORS):
        for name in collection:
            if literal(name) not in manual or literal(name) not in skills["dot-bridge-operator"]:
                raise ValueError(f"Uncovered registry item {name}")
    for name, (_, _, example) in spec.profile["CommandSpec"].items():
        for output in (files[PROFILE / "README.md"], skills["cg-profile"]):
            if "cg_profile " + example not in output:
                raise ValueError(f"Missing profile example {name}")


def run(write=False):
    spec = extract()
    audit(spec)
    files = dict(outputs(spec))
    for path in SKILLS.glob("*/SKILL.md"):
        if path.parent.name.startswith(("dot-bridge", "cg-profile")) and path not in files:
            raise ValueError(f"Obsolete managed skill {path}")
    examples_ps = set()
    count = 0
    worker = BRIDGE / "cloud_worker"
    extra = {p: p.read_text(encoding="utf8") for p in worker.rglob("*.md")}
    for path, text in (files | extra).items():
        try:
            count += examples(text, spec, examples_ps)
            citations(path, text)
        except Exception as exc:
            raise ValueError(f"{path}: {exc}") from exc
    bind_profiles(examples_ps)
    coverage(spec, files)
    for path, text in files.items():
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists() or path.read_bytes() != text.encode():
                path.write_bytes(text.encode())
        compare(path, text)
    paths = len(spec.cli) - 1
    variants = sum(len(t.variants) for t in spec.tools.values())
    flags = {
        word for c in spec.cli.values() for names, *_ in c.options for word in names.split() if word.startswith("-")
    }
    return (
        f"Bridge coverage 100%: {paths} commands, {len(flags)} options, {len(spec.profile['Dispatch'])} profile verbs, "
        f"{len(spec.tools)} tools, {variants} variants, {len(spec.routes)} routes, {len(registry.ENVIRONMENT)} inputs, "
        f"{len(registry.FILES)} files, {len(spec.errors)} codes, {count} examples"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true")
    group.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        print(run(args.write))
    except Exception as exc:
        raise SystemExit(f"bridge-docs: {exc}\nRepair: {REPAIR}") from exc


if __name__ == "__main__":
    main()
