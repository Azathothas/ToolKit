# SPDX-License-Identifier: 0BSD
"""Regenerate the operator references or check the working tree without writing."""

import argparse
import difflib
import json
import re
from itertools import groupby

from . import agent_spec, compute_clone, compute_replace_gate, gateway, http_server, registry
from .agent_spec import is_worker_tool
from .capabilities import INDEX
from .doc_audit import audit
from .doc_examples import bind_profiles, citations, examples
from .doc_spec import HERE, ROOT, extract, usage_rows
from .documentation import HINT, stamped
from .recipes import GUIDES, OWNERS
from .reference import (
    CLIENTS,
    COMPUTE,
    FACT_EXEMPT,
    FEATURES,
    GATEWAY_RUN,
    MUTATION_POLICY,
    OUTBOUND,
    TOOL_GROUPS,
    manual_prose,
)
from .wire import DEFAULT_WIRE, MAX_WIRE_BYTES

SKILLS = ROOT / "skills"
BRIDGE = ROOT / "scripts/dot_bridge"
PROFILE = ROOT / "scripts/cg_profile"
REPAIR = "uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --write"


MIB = 1024 * 1024
# A value from code inside hand-written README text: <!--fact:NAME-->VALUE<!--/fact-->. --write refreshes VALUE.
FACT = re.compile(r"<!--fact:([a-z_][a-z_0-9.]*)-->((?:(?!<!--/?fact).)*)<!--/fact-->")
PLACEHOLDER = re.compile(r"\{fact:([a-z_][a-z_0-9.]*)\}")
MARKER_START = r"(?i:<!--\s*/?fact\b|\{\s*fact\b)"
COUNT = (
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:-\w+)?)"
)
HAND_COUNT = re.compile(rf"\b{COUNT}\s+" r"(?:`?[\w*-]+`?\s+){0,2}tools\b" rf"|\bserves\s+{COUNT}\b", re.I)
VERSION = re.compile(r"\bCodex(?: CLI)?\s+(?:(?:>=?|==|version|at least)\s*)?v?\d+\.\d+\.\d+\b", re.I)
LIMIT = re.compile(
    r"(?<!-)\b(?:limit|cap|maximum|minimum|capped)(?:\s+(?:is|at|of))?\s+\d+\b"
    r"|\b(?:\d+ (?:characters|chars)|(?:first.line|preview|inline text|page size|context window|staging)"
    r"[^.\n]{0,40}\b\d+\s*(?:KiB|MiB|bytes|tokens|seconds))\b",
    re.I,
)


def words(names):
    names = [f"`{n}`" for n in names]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def mode_tools(spec, mode):
    """Tool names one tools/list mode serves (for example `stdio/full`), in name order."""
    return [n for n, t in sorted(spec.tools.items()) if any(mode in modes for modes in t.variants.values())]


def facts(spec):
    """Every count, list and number the hand-written docs may state, read from the code that defines it."""
    from . import __version__
    from .acceptance import MCP_LIVE_TOOLS
    from .agents import MAX_MANAGED_BYTES, MAX_MANAGED_JOBS
    from .env_access import DEFAULT_OUTPUT_CAP, DEFAULT_TIMEOUT_MS, MAX_OUTPUT_CAP, MAX_TIMEOUT_MS
    from .errors import CLOUD_ENV_BUSY_RETRY_S
    from .input_staging import CONNECT_S, STEP_S, TOTAL_S
    from .install_mcp import DEFAULT_MODEL_PROVIDER_NAME, DEFAULT_TOOL_TIMEOUT_SEC
    from .mcp_compute import OPERATIONS as COMPUTE_OPERATIONS
    from .mcp_stdio import DESTRUCTIVE_GATED_TOOLS
    from .post_install import NEEDS_CONFIRMATION
    from .runtime_env import MIN_CODEX_CLI_VERSION

    a = agent_spec
    full = mode_tools(spec, "stdio/full")
    rooted = mode_tools(spec, "stdio/full +root")
    grouped = [n for _, names in TOOL_GROUPS for n in names]
    expected = sorted(n for n in rooted if not is_worker_tool(n))
    if sorted(grouped) != expected:
        raise ValueError(
            f"reference.TOOL_GROUPS differs from the full set: missing {sorted(set(expected) - set(grouped))}, "
            f"unknown or repeated {sorted({n for n in grouped if grouped.count(n) > 1 or n not in expected})}"
        )
    closed = set() if compute_replace_gate.OFFERED else {"compute_replace"}
    if not compute_clone.OFFERED:
        closed.add("compute_clone")
    if missing := set(DESTRUCTIVE_GATED_TOOLS) - set(grouped) - closed:
        raise ValueError(f"Destructive tools outside the full set groups: {sorted(missing)}")
    order = [n for n in OWNERS["dot-bridge"]["tools"] if is_worker_tool(n)]
    read = [n for n in order if all(json.loads(ad)["annotations"].get("readOnlyHint") for ad in spec.tools[n].variants)]
    return {
        "tools.agents": len(mode_tools(spec, "stdio/workers")),
        "tools.full": len(full),
        "tools.full_rooted": len(rooted),
        "tools.legacy": len(mode_tools(spec, "http/legacy")),
        "tools.full_agent": sum(is_worker_tool(n) for n in full),
        "tools.full_env": sum(n.startswith("env_") for n in full),
        "tools.full_dot": sum(n.startswith("dot_") for n in full),
        "tools.full_compute": sum(n.startswith("compute_") for n in full),
        "tools.compute": len(mode_tools(spec, "stdio/compute")),
        "tools.compute_mutating": [n for n in mode_tools(spec, "stdio/compute") if n in DESTRUCTIVE_GATED_TOOLS],
        "tools.compute_operations": list(COMPUTE_OPERATIONS),
        "tools.agent_read": read,
        "tools.agent_review": [n for n in order if n not in read],
        "tools.destructive": [n for n in grouped if n in DESTRUCTIVE_GATED_TOOLS],
        "tools.mcp_live": list(MCP_LIVE_TOOLS),
        "bridge.tag": f"dot-bridge-v{__version__}",
        "agents.queue_default_s": a.QUEUE_TIMEOUT_DEFAULT_S,
        "agents.managed_jobs": MAX_MANAGED_JOBS,
        "agents.managed_queue_mib": MAX_MANAGED_BYTES // MIB,
        "agents.cooldown_s": a.MANAGED_COOL_DOWN_S,
        "agents.running_workers": a.MAX_RUNNING_WORKERS,
        "agents.fork_concurrency": _fork_concurrency(),
        "agents.assignments": a.MAX_ASSIGNMENTS,
        "agents.wait_s": a.DEFAULT_WAIT_S,
        "agents.wait_preview_chars": a.WAIT_PREVIEW_CHARS,
        "agents.page_chars": a.DEFAULT_PAGE_CHARS,
        "agents.timeout_default_s": a.SPAWN_TIMEOUT_DEFAULT_S,
        "agents.timeout_managed_s": a.MANAGED_TIMEOUT_DEFAULT_S,
        "agents.timeout_max_s": a.SPAWN_TIMEOUT_MAX_S,
        "agents.context_window_min": a.DOTS_CONTEXT_WINDOW_MIN,
        "agents.fork_overhead_estimate": a.OVERHEAD["fork_input_tokens"],
        "agents.input_files": a.MAX_INPUT_FILES,
        "agents.spawn_rule": a.SPAWN_RULE,
        "agents.default_model": a.DEFAULT_MODEL,
        "agents.effort_rule": a.EFFORT_RULE,
        "agents.model_rule": a.MODEL_RULE,
        "agents.return_rule": a.RETURN_RULE,
        "agents.alias_rule": a.ALIAS_RULE,
        "agents.turn_rule": a.TURN_RULE,
        "agents.turn_clock": a.TURN_CLOCK,
        "agents.startup_rule": a.STARTUP_RULE,
        "agents.key_rule": a.KEY_RULE,
        "agents.readiness_rule": a.READINESS_RULE,
        "agents.last_successful_rule": a.LAST_SUCCESSFUL_RULE,
        "agents.window_rule": a.WINDOW_RULE,
        "agents.http_extract_mib": a.MAX_RESULT_FILE_BYTES // MIB,
        "codex.host_timeout_s": DEFAULT_TOOL_TIMEOUT_SEC,
        "agents.managed_first_turn_s": a.MANAGED_FIRST_TURN_S,
        "agents.managed_file_mib": a.MAX_INPUT_FILE_BYTES // MIB,
        "agents.managed_total_mib": a.MAX_INPUT_TOTAL_BYTES // MIB,
        "agents.inline_kib": a.MAX_INLINE_TOTAL_BYTES // 1024,
        "agents.staging_connect_s": CONNECT_S,
        "agents.staging_step_s": STEP_S,
        "agents.staging_total_s": TOTAL_S,
        "agents.cloud_env_busy_retry_s": int(CLOUD_ENV_BUSY_RETRY_S),
        "env.output_cap_kib": DEFAULT_OUTPUT_CAP // 1024,
        "env.output_cap_max_mib": MAX_OUTPUT_CAP // MIB,
        "env.output_cap_bytes": DEFAULT_OUTPUT_CAP,
        "env.timeout_ms_default": DEFAULT_TIMEOUT_MS,
        "env.timeout_ms_max": MAX_TIMEOUT_MS,
        "agents.server_context_window_min": a.CONTEXT_WINDOW_MIN,
        "agents.context_window_fallback": a.CONTEXT_WINDOW_FALLBACK,
        "agents.context_window_fallback_effective": a.CONTEXT_WINDOW_FALLBACK * 95 // 100,
        "gateway.port_min": gateway.PORT_LIMITS[0],
        "gateway.port_max": gateway.PORT_LIMITS[1],
        "gateway.max_body_mib_max": gateway.MAX_BODY_MIB_LIMITS[1],
        "gateway.rate_limit_max": gateway.RATE_LIMIT_LIMITS[1],
        "gateway.worker_max_max": gateway.WORKER_MAX_LIMITS[1],
        "gateway.worker_spares_max": gateway.WORKER_SPARES_LIMITS[1],
        "wire.max_kib": MAX_WIRE_BYTES // 1024,
        "codex.minimum": MIN_CODEX_CLI_VERSION,
        "provider.usage": (
            f'The default provider display name is "{DEFAULT_MODEL_PROVIDER_NAME}". '
            "Monthly estimates use the API list price for the same tokens. "
            "Each measured prompt is priced at its context tier. "
            "`DOT_BRIDGE_PRICING_BASIS=base` restores the original ChatGPT Desktop rate basis. "
            "This estimate is for display only. Dot credits pay for Dot work. The estimate gives no remaining balance."
        ),
        "post_install.needs_confirmation": NEEDS_CONFIRMATION,
    }


def fact_text(known, name):
    if name not in known:
        raise ValueError(f"Unknown fact {name}. Add it to docs.facts.")
    value = known[name]
    return words(value) if isinstance(value, list) else str(value)


def _substitute(text, known, source, pattern):
    """Reject partial, nested or unknown facts at their original location."""

    def replace(match):
        where = f"{source}:{text.count(chr(10), 0, match.start()) + 1}"
        if not match[1]:
            raise ValueError(f"{where}: malformed fact marker. Check its name and closing delimiter.")
        try:
            value = fact_text(known, match[1])
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
        return value if pattern is PLACEHOLDER else f"<!--fact:{match[1]}-->{value}<!--/fact-->"

    return re.sub(f"{pattern.pattern}|{MARKER_START}", replace, text)


def render_facts(text, known, source="manual"):
    """Refresh every inline fact marker in a hand-written file."""
    return _substitute(text, known, source, FACT)


def fill_facts(text, known, source="template"):
    """Substitute every {fact:NAME} placeholder of a template."""
    return _substitute(text, known, source, PLACEHOLDER)


def printed(name):
    """Publish files, errors and events for offered operations only."""
    if not compute_clone.OFFERED and re.match(r"clone_|.*/(?:compute-clone-|dot-bridge-clone/)", str(name)):
        return False
    return compute_replace_gate.OFFERED or not re.match(
        r"replacement_|machine\.replaced_has_changes|.*[/.](?:compute-replace[.-]|replace-|replacement-)", str(name)
    )


def handwritten(files):
    """(source, line number, text) of every hand-written line, with generated blocks and facts removed."""
    for path in (BRIDGE / "README.md", PROFILE / "README.md"):
        active = False
        for lineno, line in enumerate(files[path].splitlines(), 1):
            if MARKER.fullmatch(line):
                active = MARKER.fullmatch(line).group(1) == "begin"
                continue
            if not active:
                yield path.name, lineno, FACT.sub("", line)
    templates = {f"recipes.GUIDES[{k}]": v for k, v in GUIDES.items()}
    delegation = (HERE / "delegation.md.in").read_text(encoding="utf8")
    templates["delegation.md.in"] = re.sub(
        r"<!-- agent_spec:begin (\w+) -->.*?<!-- agent_spec:end \1 -->", "", delegation, flags=re.S
    )
    templates["catalog.md.in"] = (HERE / "catalog.md.in").read_text(encoding="utf8")
    for source, text in templates.items():
        for lineno, line in enumerate(text.splitlines(), 1):
            yield source, lineno, PLACEHOLDER.sub("", line)


def _fork_concurrency():
    from .worker_plane import fork_concurrency

    return fork_concurrency()


def description_numbers(tool, ad, known):
    """Match numbers against the described field, including defaults absent from JSON Schema."""
    special = {
        ("worker_spawn", ""): {known["agents.running_workers"], known["agents.fork_concurrency"]},
        ("worker_wait", "include_text"): {known["agents.wait_preview_chars"]},
        ("worker_spawn", "timeout_s"): {known["agents.timeout_default_s"], known["agents.timeout_managed_s"]},
        ("worker_send", "timeout_s"): {known["agents.timeout_default_s"], known["agents.timeout_managed_s"]},
        ("env_exec", "output_bytes_cap"): {known["env.output_cap_bytes"]},
        ("env_read", "output_bytes_cap"): {known["env.output_cap_bytes"]},
    }

    def bounds(node):
        return {
            node[k]
            for k in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "default")
            if isinstance(node.get(k), (int, float))
        }

    def visit(node, field=""):
        if isinstance(node, list):
            for item in node:
                yield from visit(item, field)
        elif isinstance(node, dict):
            description = node.get("description", "")
            allowed = bounds(node) | special.get((tool, field), set())
            if not field:
                props = ad["inputSchema"].get("properties", {})
                for key, prop in props.items():
                    if re.search(rf"\b{re.escape(key)}\b", description) or (
                        key == "timeout" and "wait" in description.lower()
                    ):
                        allowed.update(bounds(prop))
            for m in re.finditer(r"(?<![\w.-])(\d+)(?!\w|[.-]\d)", description):
                before = description[: m.start()]
                if re.search(r"(?:HTTP|status|A) $", before) and 400 <= int(m[1]) <= 599:
                    continue
                # Plane and turn labels and the print(1) example are not limits.
                if before.endswith(("Plane ", "turn ", "print(")):
                    continue
                if int(m[1]) not in allowed:
                    yield f"tool {tool}.{field}: description number {m[1]} matches no field bound or default"
            for key, child in node.items():
                if key == "properties":
                    for name, prop in child.items():
                        yield from visit(prop, name)
                else:
                    yield from visit(child, field)

    yield from visit(ad)


def check_facts(spec, known, files):
    """Fail on hand-written counts, tool lists and code values. Generate them from `facts` instead."""
    names = "|".join(sorted(spec.tools, key=len, reverse=True))
    run = re.compile(rf"`(?:{names})`(?:\s*(?:,|,? and|,? or)\s*`(?:{names})`)+")
    # Scan for distinctive values only: versions and numbers from 100 up that one fact alone holds. A value two
    # facts share (120 s) is ambiguous in prose; write it through a marker.
    counts = {}
    for value in known.values():
        if not isinstance(value, list):
            counts[value] = counts.get(value, 0) + 1
    scanned = {
        name: re.compile(rf"(?<![\w.-]){re.escape(str(value))}(?!\w|\.\d)")
        for name, value in known.items()
        if (name == "codex.minimum" or (isinstance(value, int) and value >= 100)) and counts[value] == 1
    }
    problems = []
    for source, lineno, line in handwritten(files):
        where = f"{source}:{lineno}"
        if m := HAND_COUNT.search(line):
            problems.append(f"{where}: hand-written tool count {m.group(0)!r}")
        if VERSION.search(line) and not any(n == "codex.minimum" and phrase in line for n, phrase in FACT_EXEMPT):
            problems.append(f"{where}: hand-written value of codex.minimum. Use a fact marker.")
        if LIMIT.search(line) and not any(phrase in line for n, phrase in FACT_EXEMPT if n == "limit"):
            problems.append(f"{where}: hand-written limit. Use a fact marker.")
        for m in run.finditer(line):
            if m.group(0).count("`") >= 6:
                problems.append(f"{where}: hand-written tool list {m.group(0)[:60]!r}")
        for name, pattern in scanned.items():
            if pattern.search(line) and not any(n == name and phrase in line for n, phrase in FACT_EXEMPT):
                problems.append(f"{where}: hand-written value of {name}; use <!--fact:{name}--> or {{fact:{name}}}")
    for tool in spec.tools.values():
        for ad in tool.variants:
            problems.extend(description_numbers(tool.name, json.loads(ad), known))
    if problems:
        raise ValueError("Hand-written facts drift from code:\n" + "\n".join(sorted(set(problems))))


def literal(value):
    return "`" + str(value).replace("`", "").replace("\n", " ").replace("|", r"\|") + "`"


def table(head, rows):
    def line(cells):
        return "| " + " | ".join(cells) + " |"

    return "\n".join([line(head), line(["---"] * len(head)), *(line(list(map(literal, row))) for row in rows)])


def exit_codes_text():
    from . import compute_calls, compute_guest, compute_job, compute_new_disk, compute_session, env_docker, post_install
    from . import renewal

    rows = {
        0: "Completed or reported local information. Check for partial results and empty selections.",
        1: "Failed or refused. Read the reason before repeating a command. A wait can also report failed work.",
        2: "Check command syntax and the error. Also used for unexpected failures, truncated env read output and partial saves.",
        renewal.SIGN_IN_AGAIN: "Sign in again after renew-sign-in. During installation this can mean the prompt was declined.",
        4: "The bootstrap installer could not download or verify its prerequisite.",
        post_install.SETUP_FAILED: "Setup or its checks failed. Inspect the report. The installer can also refuse an installation it cannot verify.",
        post_install.INCOMPLETE_DETACH: "Detach is incomplete. Resolve conflicts before removing the tool.",
        10: "Local setup succeeded. Run the sign-in command it printed.",
        post_install.NEEDS_CONFIRMATION: "A decision is pending. Review the plan interactively.",
        12: "The installer found a process using the installation. Close the listed programs and retry.",
        13: "The release is installed. Launcher replacement, doctor checks or client repairs remain. Follow the last lines.",
        14: "The POSIX installer timed out waiting for another writer. Wait for the named operation to finish and retry.",
        post_install.CODEX_DOWNLOAD_FAILED: "The optional Codex CLI download failed. When the release site is reachable, run `dot_bridge post-install`.",
        compute_job.LOST: "The job was lost. Check its last recorded output.",
        compute_job.STILL_RUNS: "A wait has no final result, a connection is temporarily unavailable or copy retries ran out. Check state before resuming.",
        compute_session.REFUSED: "The lease refused the connection. Check its status.",
        compute_session.UNUSABLE: "The connection helper needs a local change. Check the name, profile and prerequisites.",
        compute_new_disk.EXIT: "A machine has a new disk. Check its contents before continuing.",
        compute_session.INTERRUPTED: "Interrupted. Some local watchers instead exit successfully on Ctrl-C.",
        compute_calls.SSH_FAILED: "SSH can report connection failure. Check stderr because a remote command can also return this code.",
    }
    helpers = {
        compute_guest.KIT_CHANGED_EXIT: "The guest kit changed.",
        compute_guest.KIT_ANOTHER_EXIT: "A newer version on this PC looks after the guest.",
        compute_guest.KIT_UNCONFIRMED_EXIT: "Another version began to change the guest kit and has not finished.",
        compute_calls.EXIT_SHA_MISMATCH: "File checksum mismatch.",
        compute_calls.EXIT_TARGET_IS_DIR: "The file destination is a directory.",
        compute_calls.EXIT_NOT_A_FILE: "The source is not a regular file.",
        compute_calls.EXIT_TOO_LARGE: "The source exceeds the transfer limit.",
        **env_docker.START_ERRORS,
        124: "A workspace command timed out.",
        127: "A required remote command was unavailable.",
    }

    def render(items):
        return "\n".join(f"| `{code}` | {message} |" for code, message in sorted(items.items()))

    return f"""### Exit codes

Read the code with the command. `env exec` and `compute job wait` can pass through the
program's own code (0 to 255). SSH, client wrappers and installers can also pass through child exits.
A timeout or a disconnected terminal does not prove that remote work stopped.

| Exit | Meaning and next step |
| --- | --- |
{render(rows)}

These codes can also appear inside a report or diagnostic from a helper.
The bridge can translate them into a different process exit.

| Helper code | Meaning |
| --- | --- |
{render(helpers)}"""


def cli_text(spec, owner=None):
    out = [
        "## Gateway commands" if owner == "dot-bridge" else "## Command reference",
        "Run these commands on the gateway host. Client tool calls accept only the fields in tools/list."
        if owner in (None, "dot-bridge")
        else "Run on the operator host.",
        "Replace sample IDs, folders and filenames before use. Read the selected profile first.",
        "Each example shows a separate task. Check the returned status "
        "before continuing. Review writes and credit use before dispatch.",
        "Shared options apply to each command. Brackets mark optional input. An ellipsis allows more values.",
        "Explicit flags override saved settings. The tables name environment and profile defaults where applicable.",
    ]
    if owner is None:
        out.append(exit_codes_text())
    shared = spec.cli[""].options
    for key, cmd in spec.cli.items():
        share = owner == "dot-bridge-compute" and key.split(" ", 1)[0] in {"local-work", "replay"}
        if key and owner and cmd.owner != owner and not share:
            continue
        out.append("### " + (key or "Shared controls"))
        summary = cmd.summary
        if owner:
            summary = {
                "recovery clear": "Review a recorded Codex refusal before clearing it.",
                "replay stop": "Check which environment turn would stop before confirming.",
                "env docker": "Set up registry access. Use dot_bridge compute up NAME for a guest with separate storage.",
                "env docker start": "Launch a separate daemon inside a container prepared for rootless Docker. Use dot_bridge compute up NAME for separate guest storage.",
            }.get(key, summary)
        out.append(literal(summary))
        out.append("```sh\ndot_bridge " + cmd.example + "\n```")
        options = list(usage_rows(cmd, shared))
        if options:
            out.append(table(["Usage", "Requirement and default", "Purpose"], options))
        if key == "serve":
            out.append(
                (
                    "Select `--allow-codex-credits` and repeat `--codex-model MODEL` for models that should use Codex credits. "
                    "The remaining models draw on Dot credits. To keep a specific member on Dot credits, pass `--dot-model-member MODEL=PROFILE`.\n\n"
                    "Set a shared cap with `dot_bridge gateway share set --codex --max 3` (0 to 9223372036854775807). "
                    "A zero or expired cap blocks new Codex admissions, as does `dot_bridge gateway share remove --codex`. "
                    if owner
                    else "Pools use Dot credits by default. Pair `--allow-codex-credits` with repeatable `--codex-model MODEL`. "
                    "Those models use Codex credits by default. Use `--dot-model-member MODEL=PROFILE` to assign Dot credits on a member.\n\n"
                    "Open places across those models with `dot_bridge gateway share set --codex --max 3`. "
                    "Use 0 to 9223372036854775807. Zero, expiry or `dot_bridge gateway share remove --codex` closes new Codex admissions. "
                )
                + "Running turns keep their places through tool calls. An idle place stays reserved for 60 seconds, "
                "but another conversation takes it at once.\n\n"
                "If every place is at work, requests wait in arrival order up to `--limit-wait`. "
                "`X-Dot-Bridge-Limit-Wait: N` sets a shorter wait in seconds, and 0 declines it. "
                "After it the answer is HTTP 429 `gateway_share_limit`. "
                "Follow `Retry-After` when present (at most 60 seconds). "
                "\n\nA closed cap has no Retry-After and no queue. Ask the gateway operator to reopen admissions. "
                "Local refusals before dispatch report `x-dot-bridge-billing: none`."
            )
        if key == "pool create":
            out.append(
                "A conversation can move to another account. "
                "Send both sides of the history. Send each tool call and result too. "
                "A client may resend user messages without assistant replies. "
                "That conversation stays on the original account. "
                "Responses clients can continue there with `previous_response_id`."
            )
        if key == "compute up":
            out.append(
                "A setup can be interrupted. Then repeat the command with `--resume LEASE --setup FILE`. "
                "Use `--continue LIST` for a fleet. The bridge checks the saved setup request ID. "
                "\n\nThe outcome can be unknown. "
                "Then inspect the lease. Do this before you change the script for a new run."
            )
        if key == "compute copy":
            out.append(
                "You can copy into an existing directory. "
                "The bridge keeps files found only at the destination. "
                "A tree copy reports their count when it finds any. If the count fails, "
                "check `extra_files_error` in the JSON receipt."
            )
        if key == "compute save":
            out.append(
                "On `save_step_timeout` or `save_step_failed`, the report names the step and the time spent. "
                "Check how many bytes reached this computer. Run `next_argv` to reuse them. "
                "It keeps the profile, the directory and your choice of `--include-credentials`, `--include-outputs` "
                "or `--skip-copy`. It leaves out `--yes`.\n\n"
                "On `no_active_record`, check the lease name with `next_argv`. It runs "
                "`dot_bridge compute list --offline` for the same profile.\n\n"
                "After restore, inspect custom hooks and other private Git files under `patches/REPOSITORY/.saved`. "
                "Restore leaves those hooks inactive.\n\n"
                "Save screens unreachable Git objects. It skips unnamed blobs. It masks sensitive Git setting values. "
                "Pass `--include-credentials` to turn both off. "
                "\n\nEach store allows 20,000 objects and 16 MiB uncompressed. "
                "It takes commits, trees and tags before blobs. Each group goes smallest first. "
                "Check the receipt before retirement. Excess objects alone leave the save complete."
            )
        if key == "compute down":
            out.append(
                "The single-lease scan allows 30 seconds for searching. It allows 45 seconds for a reply. "
                "It checks unmarked disks and searches dependency folders for nested repositories. "
                "A confirmed empty replacement disk needs no scan.\n\n"
                "The scan counts ignored files in their checkout. It skips rebuildable folders. With `--skip-copy`, it counts declared outputs too. "
                "A clean scan can miss private `.git` files. "
                "It can miss unreachable objects too. "
                "\n\nStop writers and use `--save` for one lease at a time. "
                "Without `--save`, `--yes` allows 15 seconds for one report. "
                "The report covers all named leases. It proceeds without confirmation."
            )
        if key == "quota":
            out.append(
                "Use `dot_bridge quota --all-profiles` for measured tokens, estimated Dot usage and account windows. "
                "A worker refusal before streaming returns HTTP 400 with `dot_worker_limit`. "
                "A daily refusal returns HTTP 429 with `orbit_daily_limit`.\n\n"
                "After a credit refusal, check `full_windows` and `reset_at` in the error. "
                "Use `retry_after` for the next check. An unreadable window has no verified reset."
            )
        if key == "doctor":
            out.append(
                "Run `dot_bridge doctor --local-only --json` to inspect local client and gateway configuration. "
                "It also lists gateways on other versions. Each has its port, process number and graceful restart command. "
                "Check `serve_gateways` for running listeners whose saved arguments would fail on restart. "
                "Use the reported replacement arguments when restarting that listener."
            )
        if key == "machine check":
            out.append(
                "The bridge asks the gateway for `GET /v1/codex/models`. "
                "The machine can answer while the gateway has no model list. "
                "If that lasts 8 seconds, run `dot_bridge doctor --network`. "
                "On `gateway_busy`, check `dot_bridge gateway status`. "
                "A pool home can lack a sign-in and a listener. "
                "Then repeat the original `dot_bridge serve` command."
            )
        if key == "compute list":
            out.append(
                "A lease list can answer `busy`. "
                "Another command may be storing the first lease then. "
                "The bridge waits up to 15 seconds for that first write. "
                "Wait for the reported holder to finish, then repeat `dot_bridge compute list`."
            )
        if key == "machine run":
            out.append(
                "Use up to 64 ASCII characters for a machine name. The same holds for a worker name. "
                "Start with a letter or digit. Later characters may also include periods, underscores and hyphens.\n\n"
                "Save a nonempty UTF-8 prompt file on this computer. "
                "Use an absolute remote path or a path starting with `~/` for `--dir`. "
                "Omit `--model` to use the selected worker model. "
                "Omit `--effort` to use the configured worker effort."
            )
        if key == "update":
            out.append(
                "Run `dot_bridge update --dry-run` to see proposed client repairs and gateway restarts. "
                "Read `older_gateways` in JSON for listeners still running another release. Each entry includes a graceful restart command. "
                "Setup, update and uninstall edit their own entries. A settings link must point to a regular file. "
                "That file must be owned by you.\n\nA permissions change can happen during the edit. "
                "Then review the file and retry. "
                "A TOML section can need reformatting. "
                "Then check the warning for the backup path.\n\n"
                "The updater also checks saved MCP entries with custom names. It reads the known client files. "
                "It identifies the installation by its launcher. Entries owned by another installed copy keep their launcher. "
                "Run `dot_bridge doctor` for the reason a saved entry cannot start.\n\n"
                "Offline upgrade checks read old homes. The oldest is from 0.1.20. The newest is from 0.2.1. "
                "The checks cover worker, lease and checkpoint records. "
                + (
                    "Choose the earlier version on the installation PC with `dot_bridge update --to dot-bridge-v0.2.5`.\n\n"
                    "First add `--dry-run --json` and inspect `guest_kits` for incompatible or unconfirmed guests across configured profiles. "
                    "Accept the warning interactively or pass `--yes`. Include `--yes` in scripts and JSON mode."
                    if owner
                    else "To select an older release, use `dot_bridge update --to dot-bridge-v0.2.5`.\n\n"
                    "Preview a downgrade with `--dry-run --json`. The `guest_kits` list names incompatible or unconfirmed guests in configured profiles. "
                    "Answer yes at the terminal or add `--yes` to accept this warning. Scripts and JSON mode require the flag. "
                    "Run the update on the PC where the bridge is installed."
                )
            )
        if key == "events":
            out.append(
                "For `--since`, use a cursor from the same profiles. "
                "It can also be one to ten digits with `s`, `m`, `h` or `d`. "
                "The requested period can begin before the retained history. "
                "The command can still succeed then. "
                "After rotation it reports the oldest retained event on standard error. "
                "Without `--since`, both `--follow` and `--until` start with new events."
            )
        if key == "models":
            out.append(
                "Use `--workers` to compare completed turns recorded in the profile ledger. "
                "Rows group token ranges and counts by route and environment. "
                "Dot debit requires a per-turn billing observation. USD estimates use separate fields."
            )
        if key == "models defaults":
            out.append(
                "Run `dot_bridge models defaults` to show Codex client overrides. "
                "Model changes require a catalog match. Inspect the account observation and its age before saving.\n\n"
                "A profile can need a login. Then run the printed sign-in line. On Windows it works in PowerShell, cmd and Git Bash.\n\n"
                "Set either field with `--model` or `--effort`. "
                "Use `--reset model`, `--reset effort`, or `--reset` for both. Preview changes with `--dry-run`.\n\n"
                "Fleet sets its own model and effort at spawn. Sends inherit that selection. "
                "MCP uses the worker default and server effort override. "
                "Check `bridge_capabilities` for the current selection. "
                "The gateway uses request settings and its configured defaults."
            )
        if key == "compute list":
            out.append(
                "This profile inventory reads local journals and checks live bindings. "
                "Offline coverage skips configurations and live checks. "
                "Expect partial status even when local reads succeed.\n\n"
                "Run each action in its indicated session. "
                "On Windows use `action` in PowerShell or `action_cmd` in cmd.exe. "
                "Scripts can pass `action_argv` directly."
            )
        if key == "tailnet join":
            out.append(
                "Tailnet setup checks tag policy. Two registration refusals with HTTP 403 stop the join. "
                "Check the control_plane_blocked step. "
                "Ask for a trusted HTTPS relay with Tailbridge control support. "
                "Set DOT_BRIDGE_TS_CONTROL_RELAY or save its URL in `~/.config/dot_bridge/control-relay`. "
                "Retry `dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE`."
            )
        if key == "backups":
            out.append(
                "Rotation protects the oldest and newest verified copies of each file. "
                "Rotation skips unverified copies. Review legacy files with `backups prune --include-unindexed`."
            )
        if key == "status":
            out.append(
                "Status reads local records. It labels stale quota and incomplete results. "
                "Use --live to check the local listener. Run dot_bridge gateway status to verify gateway health."
            )
        if key == "local-work":
            out.append(
                "Headless Local Work requires explicit opt-in. On the host, run `codex login` with the same "
                "ChatGPT user and workspace. Keep the same profile and Dot throughout. "
                "Run `dot_bridge local-work status` before registration. Check for `sandbox=ready`.\n\n"
                "Registration, serving and attachment require a working Linux sandbox. "
                "Install Bubblewrap (`bwrap`) and enable user namespaces. "
                "The bridge refuses to register, serve or attach on Windows.\n\n"
                "Run `dot_bridge local-work register` once. Run `dot_bridge local-work serve` from a dedicated folder "
                "without secrets. The sandbox shares host networking. It mounts this folder read-only at `/work`. "
                "With `--allow-unsandboxed`, commands run with your full host permissions for this session. "
                "The sandbox check still applies.\n\n"
                "In another terminal, run `dot_bridge local-work attach` when status shows `connected=true`. "
                "The desktop stays attached unless you pass `--replace`. Run `dot_bridge local-work status` again. "
                "Check `registered`, `connected` and `attached`. Wait for `usable=true` before sending work.\n\n"
                "Run `dot_bridge local-work detach` to disconnect this computer. Stopping the service also tries "
                "to detach it. Only the ChatGPT UI can delete a registration."
            )
        if key == "replay" and owner:
            out.append(
                "Retry a broken stream with its original key and profile. Use `dot_bridge replay status` to inspect pending work. "
                "Wait `reconcile_after` seconds before retrying. "
                "Run `dot_bridge replay resolve REF` to recover admitted work or lost tool replies. "
                "Only use `--confirm-not-admitted` when the service proves the request never started.\n\n"
                "Outside worker environments, the gateway tries to stop unread turns after five minutes or when a new message arrives. "
                "The timer survives restarts. Retry to recover completed answers. "
                "After HTTP 410 `reader_timeout`, send a new message.\n\n"
                "If the gateway crashes, recovery checks the original worker before resubmission. "
                "Running environment turns retain their receipts beyond the usual 24 hours. "
                "An hour of silence does not prove completion. "
                "Inspect the warning and preview interruption with `dot_bridge replay stop REF`. "
                "Repeat that command with `--yes` to confirm."
            )
        elif key == "replay":
            out.append(
                "A stream can be cut. Then repeat the identical keyed request. "
                "That recovers the original worker turn. "
                "\n\nOutside worker environments, an unfinished turn can have no reader for 5 minutes. "
                "The gateway then tries to stop it. This also holds across restarts. "
                "A new message in that conversation stops the disconnected turn sooner. "
                "An answer completed before cleanup remains available on retry.\n\n"
                "HTTP 410 `reader_timeout` means the gateway stopped the turn. Send a new message in the same conversation.\n\n"
                "The gateway automatically checks uncertain submissions on retry. "
                "Use the original provider profile. Run `dot_bridge replay status` to see pending submissions.\n\n"
                "Check `ref`, `age_s`, `phase`, `lookup` and `remote_status`. Read `reconcile_after` in seconds. "
                "Wait for the retry interval. Repeat the same request on the same owner.\n\n"
                "Run `dot_bridge replay resolve REF` to check one submission. "
                "The bridge clears verified non-admission. It rejects stale or ambiguous references. "
                "For admitted work or lost tool replies, request recovery. Retry the identical request.\n\n"
                "Use `--confirm-not-admitted` to require proof of non-admission. "
                "This option cannot override uncertain evidence.\n\n"
                "If the gateway crashes after recording an uncertain submission, it checks the original turn before continuing. "
                "The gateway retains receipts for verified running environment work. Other unattended submissions keep their 24-hour recovery window. "
                "Even after an hour of silence, use `dot_bridge replay stop REF` to preview an explicit stop. Repeat with `--yes` to request it."
            )
        if key == "mcp":
            out.append(
                "Run `dot_bridge mcp --profiles a,b,c` or register it with `dot_bridge install-mcp --profiles a,b,c`. "
                "Use configured names separated by commas. Here each name must resolve to a distinct home. Omit `auto` from this list.\n\nA worker keeps its account for life. "
                "Choose a profile at spawn or use the default `auto`. The receipt gives the profile and reason."
                "\n\n"
                "Automatic selection uses local limit and load observations. A keyed spawn saves its chosen home before submission. "
                "A definite pre-admission refusal can move that choice. It then goes to the next home. \n\nA lost admission reply pins retries. "
                "They stay with the same home and login. "
                "On `request_key_conflict` after a login change, restore the original sign-in. "
                "An older key can get `submission_unresolved`. "
                "Then inspect the original submission in that profile."
                "\n\n"
                "Each profile keeps its own "
                "sign-in, worker history and artifacts. List and wait cover every selected profile. "
                "With `--tool-set compute` or `--tool-set full`, `compute_up` and `env_start` also accept `profile` "
                "(default `auto`). Auto uses local configuration and refusal records. The receipt names the profile."
                "\n\n"
                "Set `request_key` on a new lease. With that key, another entry can recover its original start receipt. "
                "That entry must serve the same homes. "
                "A replay reports the original outcome. Check current status before using the handle."
                "\n\n"
                "For `submission_unresolved`, the original start has no confirmed receipt. Inspect the named profile before starting again.\n\n"
                "For `compute_name_taken`, the requested lease name belongs to another profile. Select its owning profile. "
                "For `missing_home`, check that the configured profile directory exists. "
                "Then repeat the read."
                "\n\n"
                "A lease stays in that account for its lifetime. Use its name or handle for later calls. "
                "That includes resume and adoption. If two profiles have the same name or handle, supply `profile`."
                "\n\n"
                "`compute_list` labels each row with its profile. Supply `profile` for account-wide operations. "
                "Examples are `compute_reap` without a lease and `env_history`. "
                "An explicit environment target needs `profile` too."
                "\n\n"
                "The combined server checks the selected homes at startup. Their wire overrides must match. "
                "Keep separate entries for homes with different overrides. Or set `DOT_BRIDGE_WIRE_FILE` "
                "in the combined entry. It selects one file for all workers. Restart the entry after editing the settings.\n\n"
                "### Move existing worker entries\n\n"
                "1. Finish outstanding turns and collect their results. Run `dot_bridge profiles` and identify the four names. "
                "Save the four complete client entries. Include arguments, environment settings and scope."
                "\n\n   "
                "Codex stores them in the client home's `config.toml` under `mcp_servers`. Claude Code uses `mcpServers` "
                "in its user settings or the project's `.mcp.json`. Keep the profile homes in place.\n"
                "2. In the client home receiving the combined entry, run "
                "`dot_bridge install-mcp --profiles a,b,c,d`. For Claude Code run "
                "`dot_bridge install-mcp --target claude-code --profiles a,b,c,d` in the intended scope. "
                "Use `--scope project` for a project entry. With a custom profile file or client home, add "
                "`--config PATH` and `--codex-home DIR`. Put them before `install-mcp`."
                "\n\n   "
                "The installer manages the entry named `dot_bridge`. "
                "Remove or disable saved worker entries with other names there. Keep any separately needed compute entries.\n"
                "3. Restart or reconnect the client. Call `bridge_capabilities` and check the four profile labels."
                "\n\n   "
                "A client with this entry sees results from all four homes. Use distinct sign-ins for distinct "
                "upstream identities. Two homes can use the same sign-in. They share the remote account and its member limit. "
                "Use an explicit profile for work of a particular account. "
                "For an aggregate read, inspect `profile_errors` and retry an omitted home with `profile`.\n"
                "4. To go back, uninstall with the same home and scope. For Codex run "
                "`dot_bridge install-mcp --uninstall`, then `dot_bridge install-skill --target codex --uninstall`. "
                "For Claude Code run `dot_bridge install-mcp --target claude-code --uninstall`, "
                "then `dot_bridge install-skill --target claude-code --uninstall`. "
                "For a custom Claude directory, add `--claude-config-dir DIR`. For project or local scope, use the project's `.claude` directory."
                "\n\n   "
                "Then restore or re-enable the saved entries. Include any original entry named `dot_bridge`. "
                "Reconnect the client. Restore individual entries to preserve intervening unrelated settings."
            )
        if key == "install-mcp":
            out.append(
                "Even a dry run checks the selected Claude CLI. "
                "Its `--version` command must exit successfully within five seconds. "
                "If the check fails, retry with `--claude-cli PATH`."
            )
        if key == "delegate":
            out.append(
                "Use `dot_delegate_list` for `wait=false` room jobs. Server exit or history pruning removes them. "
                "Only saved background subagent jobs survive a restart. "
                "The bridge retries an archive with `remote_archive=unconfirmed` for a day. "
                "`delegate status ID`, a later `delegate` turn or a server with `--tool-set full` starts the retry. "
                "`cleanup_retry_at` shows the next attempt.\n\n"
                "The CLI window minimum applies to `delegate`. "
                f"Dot workers need at least {agent_spec.DOTS_CONTEXT_WINDOW_MIN} tokens in `worker_spawn`.\n\n"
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
                    "Fleet verifies the selected account's Dot gateway before each try. "
                    "Fleet publishes a verified answer to `last-NAME.md` only after a clean exit. Protect both files.",
                    "For `report_failed`, check the session and progress file. Do not repeat the turn. "
                    "For `check_delivery`, check the session first. Stopping preserves uncertainty.",
                    "Watch for stalls after 15 minutes without events or 30 minutes on one command. "
                    "Use `--idle-seconds` and `--command-seconds` to change these limits. "
                    "Use `fleet stop NAME` to stop the process tree. Nudge with `fleet send NAME --message next.md`.",
                    "A lost stream, nonzero exit or stall permits up to three resumes with exponential backoff. "
                    "Set `--retries 0` for manual recovery. A resume requires a recorded session. "
                    "A normal completion or an explicit stop ends supervision.",
                ]
            )
        if key == "dot-worker":
            out.append(
                "Use `dot_bridge dot-worker probe` to test a fork. Review "
                "idle entries with `dot_bridge dot-worker gc --dry-run`. Apply with `dot_bridge dot-worker gc`.\n\n"
                "These times count after the owner process ended. A later bridge process does the work.\n\n"
                "Direct forks expire after an idle hour. "
                "Direct forks of unclosed agent workers expire after 24 idle hours. "
                "Managed forks expire after 30 minutes. "
                "Live owners clear their own idle forks and retain configured spares. "
                "Failed archives retry with backoff. "
                "Use `dot_bridge dot-worker close KEY` for one worker."
            )
    return "\n\n".join(out)


def worker_help(name):
    """Shared guidance for the client's skill and the manual."""
    if name == "dot_computer_action":
        return (
            "For `connect` and `connect-and-replace`, the bridge reads the Dot's computer list. "
            "It passes `thread_id` as `expected_thread_id` in the query. The JSON body is empty. "
            "If the list lacks `thread_id`, check the Dot thread."
        )
    if name == "bridge_capabilities":
        return (
            "The default reply covers direct workers. Check `status`, `unknown` and `stale` for incomplete checks.\n\n"
            "Check `defaults.model_status` and `defaults.model_observed_at`. "
            "`defaults.accepted_alternative` identifies a recently accepted catalog model. "
            "After a definite rejection, fallback tries the latest accepted model first. "
            "Remaining compatible models follow in catalog order. Refused and unsuitable models are skipped. "
            "An uncertain submission stops fallback. "
            "Named models stay pinned.\n\n"
            "Account observations stay fresh for one hour. A refusal can affect default selection for six hours. "
            "Run `dot_bridge recovery reconcile REF` with `defaults.clear_ref` to clear that refusal. "
            "A later acceptance also clears it.\n\n"
            "With `refresh=true`, check `models_source` and `models_age_s` for cached catalog results. "
            "Follow `next_call` once. If the refresh still lacks current evidence, run `dot_bridge doctor`.\n\n"
            "Cached and refreshed replies list every catalog entry in `models`. "
            "Call `bridge_capabilities(refresh=true)` for model settings, examples, overhead and cloud details. "
            "This waits for quota, fork and cloud probes. The model catalog can refresh in the background.\n\n"
            "If cloud data is missing, `capability_cache.cloud_config_last_known` can show prior checks and ages. "
            "Partial lists preserve prior checks. The detailed reply puts history at the top level. "
            "Use only current `cloud_config_state` and `managed_slot.free` for managed forks.\n\n"
            "Use `bridge_capabilities(slot_only=true)` for the workspace member's fork slot alone. "
            "Check `retry_after_s` before retrying. The slot check excludes drafts.\n\n"
            "Detailed replies give `freshness` by section. The catalog and capability caches have independent ages. "
            "A retry decision includes `retry_after_s`.\n\n"
            "Check `settings_paths` for requested and confirmed fields per operation. "
            "Spawn reports selected settings in `helper_settings` for a batch. "
            "Check `confirmation_fields` for results. Use verbose waits and results for `settings.requested`.\n\n"
            "Use a relative directory for `worker_result.dest`. "
            "Read `confirmed` on compact results and `assignments[].confirmed` on batch results. "
            "Roster rows give each member's line at `assignment_status.<name>.confirmed`. "
            "For details, call `worker_result` with `verbose=true`. "
            "Look up each worker by name in `settings.confirmed`."
        )
    if name == "worker_spawn":
        return (
            "Use paths or inline objects for `files`. Worker network access is proxied unless disabled.\n\n"
            f"Dot workers accept `context_window` from {agent_spec.DOTS_CONTEXT_WINDOW_MIN} to the model maximum. "
            "Spawn and wait report `fork_capacity`. Its limit applies during fork acquisition. "
            "Before queue events, counts use selected acquisitions and that limit. "
            "Workers that already hold a fork keep running.\n\n"
            "After a default refusal, omitted models use a compatible alternative. "
            "Check `model_refusals` for account evidence on explicit models. "
            "For `context_window_too_small` or `context_window_too_large`, use the reported bounds. "
            f"{agent_spec.TURN_CLOCK}\n\n{agent_spec.STARTUP_RULE}\n\n"
            "Set `queue_timeout_s` on `worker_spawn` or `worker_send` to bound queue time separately. "
            f"Choose 1 to {agent_spec.SPAWN_TIMEOUT_MAX_S} seconds for `timeout_s` and `queue_timeout_s`. "
            f"The default queue limit is {agent_spec.QUEUE_TIMEOUT_DEFAULT_S} seconds. "
            "Follow-ups inherit the spawn limit unless you override it. "
            "If the wait exceeds that limit, the bridge returns `queue_timeout`."
            "\n\nUse `unsent_members` to retry rejected assignments. "
            "Follow `next_call` and check `request_key_reusable` before retrying.\n\n"
            "A member retry uses its retained attachments. Resupply expired files with the original paths and bytes. "
            "Check the SHA-256 values in `attachments` on the retry template.\n\n"
            "A new spawn key preserves an omitted model. "
            "Keep the same model selection when replaying that key.\n\n"
            "Top-level `files` go to each worker. Add `assignments[].files` for one member. "
            "Check the combined paths in `assignment_files`. Use unique paths within each member. "
            "The call shares the file count and byte limits. Private inputs exclude shared room fallback.\n\n"
            "Give a managed worker one bounded job per turn. Ask it to keep state in `/workspace/NOTES.md`. "
            "Use follow-up turns for more work. Check `staging_ms`, the UTC `turn_deadline` and "
            "`time_left_s` while running.\n\n"
            "For managed uploads, check `input_route` for `archive`, `archive+per_file`, `per_file` or "
            "`per_file_fallback`. The bridge stops on ambiguous unpack results. "
            "Check `route` separately for the worker. For `input_upload_failed`, inspect the phase and path. "
            "Follow `next_call` and check admission before any retry.\n\n"
            "Check `input_note` if the worker finishes early. With `inputs_used=false`, review the answer separately. "
            "After cancellation, `input_commit` can be `uncertain` or `committed`. "
            "Never assume that the worker read the uploaded files.\n\n"
            "Managed workers use a proxy by default. Set `network=false` to block network traffic. "
            "Use `allow_writes=true` for a writable `/workspace`. "
            "With `tailnet=true`, the bridge tries to join after turn one.\n\n"
            "Convert UTF-16 and UTF-32 text to UTF-8 first. Then encode it for `data_base64`. "
            "Direct workers can read small binary files as base64 text in `content`. "
            "Use managed storage for raw bytes."
        )
    if name == "worker_send":
        return (
            "Suppose helpers `edge` and `copy` finished their first turn together. "
            "Each send returns a batch turn number (`turn_scope=batch`). "
            "Keep each helper name with the returned `turn`.\n\n"
            '- Send `worker_send(name="edge", message="Check the boundary")`. '
            'If it returns turn 2, read `worker_result(name="edge", turn=2)` after completion.\n'
            '- Send `worker_send(name="copy", message="Check the wording")`. '
            'If it returns turn 3, read `worker_result(name="copy", turn=3)` after completion.\n\n'
            "For `submission=unknown`, check `worker_list`. Never resend unconfirmed work. "
            "For a started turn, call `worker_wait`. After rejection, wait for the retry delay. "
            "Repeat the same send with the same key only when `request_key_reusable=true`.\n\n"
            "An unkeyed accepted spawn or send gets its own recovery key. "
            "A fresh unkeyed call starts an independent operation.\n\n"
            "A dropped send never ran. Execute its `next_call` as given. "
            "If it has `next_call_template` instead, supply the listed original arguments. "
            "Check `request_key_reusable`.\n\n"
            "Preserve all arguments when retrying a reusable key. Keep a rejected batch key for replay only. "
            "Use a fresh key for a rejected member's targeted retry.\n\n"
            "Check `superseded_by` for a verified replacement. Inspect unrelated later work separately. "
            "Never infer a retry from answer text. Stop polling when `next_call` is null.\n\n"
            "To restart one assignment, send it a message with `interrupt=true`. "
            f"The interrupted turn reports `outcome={agent_spec.CANCELLED_BY_REQUEST}`. "
            "Check `partial` for a draft. "
            "If the backend shares cancellation, queue the message with `interrupt=false`."
        )
    if name == "worker_adopt":
        return (
            "Over HTTP, reconnect to the same gateway with the same bearer. Wait until the worker is finished and idle. "
            "Then `worker_adopt` continues with it, and `worker_close` closes it directly. "
            "Use the parent name for a batch.\n\n"
            "Over stdio, another process can still hold the owner lock. Check `worker_list` again after one second. "
            "Once orphaned, call `worker_adopt` with the parent name. The bridge checks each interrupted "
            "turn and assignment. Use `worker_wait` while recovery follows active work.\n\n"
            "Check `recovery_summary` for `safe_completions`, `pending`, `dropped`, `superseded`, `unresolved` and "
            "`files_to_rescue`. Adoption verifies stored files against their hashes. "
            "It retrieves missing workspace files "
            "without a model turn. If the original bytes are missing from the workspace, check `missing_outputs`.\n\n"
            "Check unresolved work once with `verbose=true`. Never repeat an uncertain submission. "
            "`usage_partial` flags gaps in recovered usage. Check the original ledger entry.\n\n"
            "For `interrupted`, read the original turn with `worker_result`. Do not resend uncertain work. "
            "For `not_submitted`, fill any `next_call_template.required` fields from the original request. "
            "Keep the member selection. Reuse the key only with `request_key_reusable=true`.\n\n"
            "**Unattended decisions**\n\n"
            "Another session can collect and claim a completion. Ownership controls the worker. "
            "Owner loss can drop queued sends. Files may remain only in the workspace.\n\n"
            "Check `isError` first. Then check each worker's status and outcome. "
            "A completed activity event can precede collection. Wait for `ready`. "
            "A claim alone cannot prove file delivery.\n\n"
            "| Decision | Evidence | Action |\n"
            "| --- | --- | --- |\n"
            "| Wait | Running or recovering | Call `worker_wait`. Stop at a terminal result with null `next_call`. |\n"
            "| Recover | Owner lost or `outputs_incomplete` | Adopt orphaned work. "
            "Follow `next_call` to recover files before delivery. |\n"
            "| Retry | `retry_safe=true` and `retryable=true` | Follow the targeted call. "
            "Reuse the key only with `request_key_reusable=true`. Otherwise use a fresh key for a safe replacement. "
            "Never replay unknown or superseded work. |\n"
            "| Deliver | Successful result | Export files from each completed turn immediately. Verify local hashes. "
            "Claim verified results with `ack=true` and `expected_completion_id`. "
            "Act only on `claimed=true`. Even `acknowledged=true` can accompany `claimed=false`. "
            "Deduplicate by `completion_id`. |\n"
            "| Close | All work settled and results collected | Verify exported bytes and hashes. "
            "Call `worker_close` on the parent. |"
        )
    if name == "worker_close":
        return (
            "Adopt by batch name. Close a direct member by name. Its peers keep running. "
            "Wait for a queued broadcast first. Close managed or shared room work by batch name. "
            "After a member leaves, send to the remaining members individually.\n\n"
            "Use `release_rejected=true` only for a member with verified rejection before admission. "
            "For `stopping`, repeat close with `expected_generation_id`. Wait for `name_free=true` before reuse.\n\n"
            "Resolve questions and read each answer. Follow the proposed partial export without `ack`. "
            "To give up missing files, copy the proposed close call. "
            "Keep the exact `abandon` list and generation. The bridge rechecks the workspace for late files.\n\n"
            "Collect outstanding results with `worker_wait` before closing the batch. "
            "For `unread_results`, read all pages with `ack=true` and export outstanding files. "
            "For `outputs_incomplete`, follow `next_call` before closing. "
            "The last copy may still live in the workspace. "
            "Only use `discard_unread=true` if you accept losing those files.\n\n"
            "During recovery, `remote_cancel=unavailable` means the bridge cannot cancel remote work. "
            "With `discard_unread=true` it stops local observation.\n\n"
            "A close that stays `cleanup_pending` is retried in the background. `worker_list` shows `cleanup_age_s`. "
            "After one day without proof the bridge ends the record. "
            "It frees the name and reports the last known state. "
            "It keeps a record that holds an unread answer. One closing member of a batch follows the same rules.\n\n"
            "After close, `worker_list.fork_cleanup` shows direct fork checks. "
            "They stop after one hour or four attempts. "
            "The bridge archives only with a creation receipt. A source and timestamp alone leave "
            "candidates untouched. "
            "To stop checking a closed generation, use `worker_close` with its name, `expected_generation_id` and "
            "`clear_fork_cleanup=true`.\n\n"
            "Use a new generation for new work. "
            f"{agent_spec.KEY_RULE} Check `key_expires_at` after `request_key_retired`. "
            "A new send to a closed worker returns `closed_generation`. "
            "Use a fresh key with `worker_spawn` for new work."
        )
    if name == "worker_wait":
        return (
            "After 60 seconds without a worker event following admission, `stream_status=no_events` flags silence. "
            "The turn can still finish. Its execution deadline stays in force. "
            "Check `silent_s` and `last_event_at` for the last event of a running worker. "
            "After five quiet minutes, `silence_check` reports the turn state at the service. "
            "The check never ends or repeats work.\n\n"
            "`registry_busy=true` means other sessions held the worker registry. "
            "`agents` then shows the last saved state, and the wait collected nothing. Call it again. "
            "Check `counts` for completed, failed and cancelled members. "
            "`failed` includes `outputs_incomplete`. Count `needs_input` separately. "
            "Ignore questions with `question_current=false`.\n\n"
            "Success with failure or cancellation gives `outcome=mixed`. "
            "A text-free wait consumes the notification. An answer stays available for its first claim.\n\n"
            "Another session can receive the same `completion_id`. "
            "Check each entry for `delivery=first`, `delivery=reread` in the first session or "
            "`delivery=redelivered` in another. A reread includes `legacy_delivery=redelivered`. "
            "The wait summary shows `collected` for fresh results. Redelivery takes precedence over rereads.\n\n"
            "Pending or interrupted receipts can show `delivery=redelivered` in the same session. "
            "`delivery_pending=true` means the bridge still awaits delivery confirmation.\n\n"
            "`first_delivered_at` records the first collection time in UTC. "
            "`first_delivered_by` gives the session label. Legacy receipts can show a null time and an unknown label. "
            "Confirm an interruption and its recovered answer separately. Both share one claim.\n\n"
            "Check `undelivered` and `unread_turn_count` across all turns. Resume `first_read` with `ack=true`. "
            "If a name fails validation, check `valid_names` before retrying.\n\n"
            "Default waits include answer pages, which can be large.\n\n"
            "Use `include_text=false` for short receipts with status and UTF-8 `total_bytes`. "
            "Add `verbose=true` for `total_chars`, `first_line`, delivery details and `timing_scope`. "
            "Compact text keeps decision fields and a pinned `detail_call`. "
            "Compact ready waits omit empty `agents`, `closed` and `unknown` lists. "
            "Incomplete outputs keep their error and retry guidance. "
            "Follow the member's `next_call` to read long questions or repair files.\n\n"
            "`run_ms` measures admission through the terminal event. First-turn uploads can overlap execution. "
            "`member_ready_ms` measures queue entry to the member's collectible result. "
            "`batch_collection_ms` measures that same start to collection of the whole batch.\n\n"
            "These times overlap. An early member can be ready before the batch time exists. "
            "Follow-up uploads precede admission. Turn duration includes synchronous cleanup. "
            "Later exports count separately. History can omit measurements.\n\n"
            "Check `usage_unknown` and `measurement_note`. Verified configuration updates can survive owner exit.\n\n"
            "With `timing: buffered`, output may arrive in a batch. Work under one millisecond can look identical. "
            "Treat missing `run_ms`, `duration_ms` or `first_output_ms` as unknown. "
            "For overruns, compare `requested_timeout_ms` with `run_ms`. "
            "`timeout_overrun_ms` measures extra time beyond the requested limit."
        )
    if name == "worker_list":
        return (
            f"{agent_spec.READINESS_RULE}\n\nFor managed work, `exec_ready` marks the run phase. "
            "Release clears readiness. Check `env_status` for a connection before `env_exec`.\n\n"
            "Filter `worker_list` by `name` and `generation_id`. A mismatched generation returns no rows. "
            "Use `current=true` for compact rows from this session and orphans outside cleanup. "
            "Set `mine=true` to restrict results to this session.\n\n"
            "Managed rows give a pinned list call for age and activity. "
            "Compact text preserves the recovery decision. Use `detail_call` for a pinned inspection. "
            "Check `queue_reason`, `queue_position` and `queued_s` for the cause, place and elapsed seconds. "
            "`queue_holder` names the worker in the container slot. "
            "It shows the age, the state and what frees the slot.\n\n"
            "A finished worker keeps its container for follow-ups. "
            "It gives up the slot when other work needs it. "
            "An unread answer does not hold the slot. "
            "Uncaptured files hold it for ten minutes. A turn with an unknown end does too.\n\n"
            "Check `assignment_status` for each worker's phase and `queue_estimate_s`. "
            "Check `limits.fork_concurrency` and `limits.fork_scope` in `bridge_capabilities`. "
            "Processes share two fork slots per profile by default. "
            "Set `DOT_BRIDGE_FORK_CONCURRENCY` from 1 through 8.\n\n"
            "The estimate stays null until this queue has timing samples. "
            "It uses the median time, queue position and available slots. "
            "For forks, `queue_scope=session_observed` describes local order.\n\n"
            "Other processes compete for the same profile slots. "
            "Global rank and start time remain unknown. Check each assignment for route and fallback. "
            "`release_after_s` counts down to zero. Use `retry_after_s` as the recheck delay.\n\n"
            "During `phase=capture`, inspect `capture.files_done`, `files_total` and `bytes`. "
            "Only verified files count toward `capture.bytes`. Check `current_bytes` for the active file. "
            "Use `staging` for uploads. Check `last_remote_observation` and `workspace_reachable` before recovery.\n\n"
            "Check `missing_evidence` in each recovered member's verbose confirmation. "
            "Checkpoint events can show counts and a 64-digit hexadecimal hash. "
            "The bridge redacts generic text previews.\n\n"
            "Check `bridge_capabilities.limits` for `running_now`, `acquiring_now` and `queued_now`. "
            "With `refresh=true`, `cloud_config_last_known` and `age_s` show history only. Recheck before forking."
        )
    if name == "worker_result":
        return (
            "Settle pending work and dropped submissions. Alternatively, pin a finished turn before export. "
            "Neither `allow_partial` nor `overwrite` bypasses this check.\n\n"
            "Batch reads combine the latest finished turns. Use `all=true` with the batch name. "
            "The `turn` argument uses the batch turn, also labelled `batch_turn` on member receipts.\n\n"
            "Use one assignment name with `member_turn` to select by its own sequence. Start at 1. "
            "Omit `turn` and `snapshot`. Check `omitted_from_earlier_turns` for separate file reads.\n\n"
            "The values in `member_turns`, `assignments[].turn` and `source_span.turn` are batch turns. "
            "During recovery, `generation_state` and `recovery_wait` accompany available historical results. "
            "After export, follow the pinned acknowledgement call. "
            "For sparse reads, follow `outstanding_ranges` in order. "
            "Pin each member separately to claim results from different turns.\n\n"
            "Absent members show `not_in_this_turn` and the other turn number. "
            "A wrong member pin returns `available_turns`. "
            "Use `last_completed=true` for the latest finish. This includes failures even during newer work. "
            "Use `last_successful=true` for each member's latest completed turn. Members share the page limit.\n\n"
            "A turn that ended without answer text returns its `status`, `error` and `next_call`. "
            "With `save_to` or `extract_files` it also returns `written=[]`. Stop polling that turn.\n\n"
            "Without declared `outputs`, an answer without any complete FILE block is text. "
            "`marker_warning` names the markers that it quotes. "
            "With declared `outputs`, only the declared paths count.\n\n"
            "Completion alone does not validate files. "
            "Check `artifact_validation` for `block_format`, `digest_verified`, `signatures_only`, "
            "`invalid` or `no_files`.\n\n"
            "For the last extractable answer, combine `last_successful=true` with `extract_files=true`. "
            "There is no separate `last_extractable` option. Use `expected_files` to require an exact set of paths. "
            "An invalid FILE block gives `status=invalid_files` on the selected answer. "
            "For one worker, select a specific turn for extraction.\n\n"
            "Use `last_successful=true` with `export_artifacts=true` to select the last exportable managed files. "
            "`digest_verified` means the stored bytes matched their recorded hashes. "
            "The bridge checks the stored bytes and requested paths before export. "
            "Check `selected_turn` and `skipped_turns` before using any historical result.\n\n"
            "`selected_turn` maps members to turn numbers when they differ. "
            "`status=historical` means the bridge skipped newer work. "
            "A batch checks the complete manifest across the selected turns. "
            "`signatures_only` checks file headers without decoding pixels or verifying archives.\n\n"
            "Owners can preview declared outputs during managed work. This snapshot permits reads only. "
            'Call `worker_result(name="build", turn=1, snapshot=true)` with the actual assignment and turn.\n\n'
            "Check `observed_at`, `files` and `missing_outputs`. Files can change during the read. "
            f"Each file has its own observation. The inline limit is {agent_spec.MAX_RESULT_FILE_BYTES // MIB} MiB. "
            "Snapshots never claim, write or complete results. Wait for final capture before delivery.\n\n"
            "Declare `outputs` on spawn or send. Text workers must return matching FILE blocks. "
            "For `outputs_incomplete`, inspect `missing_outputs` and check for conflicting paths. "
            "Follow the proposed repair once. If files remain missing, review the answer.\n\n"
            "For an exact copy, put the attached path alone after `@input `. "
            "Either FILE block copies the original bytes.\n\n"
            "Use the same member and generation. The receipt names the source turn. "
            "Use forward slashes and match each component's spelling. "
            "Each generation holds up to 256 files and 128 MiB. "
            "New attachments can evict whole oldest turns. "
            "Retained inputs expire after one hour or at close.\n\n"
            "`unchanged_since_turn` identifies the turns with matching bytes for each path. "
            "Managed files also need matching modification times. Set `require_fresh=true` on spawn for every turn, "
            "on send for one. It also applies to extraction and export. "
            "Use `require_fresh=false` on a send when unchanged output is acceptable.\n\n"
            "Check `allowed_unchanged` for matching bytes. "
            "Omit `save_to`. The bridge refuses unchanged, stale or unverified files before writing. "
            "Check `stale_outputs` and `freshness_unknown`.\n\n"
            "For managed outputs, the bridge retains verified bytes until close. "
            "Other sessions need matching profile and custody for historical exports. The owner can remain active.\n\n"
            "Check `available` and `missing_outputs`. A total transfer failure reports `failed` with "
            "`phase=outputs_incomplete`. Later batch assignments may still await submission.\n\n"
            "To retry collection without a model turn, specify `turn` and `export_artifacts=true`. "
            "Restore changed bytes first. Choose a fresh `dest` if needed. "
            "Older keyed records can have only a path hash. Supply `expected_files` in the original order. "
            "Old unkeyed records without metadata cannot reveal their paths.\n\n"
            "Use `allow_partial=true` to export available files. A failed export leaves the claim untouched.\n\n"
            "For a partial export, retain the proposed `dest` and `unpublished_only=true` when present. "
            "Pin one assignment and turn. The bridge skips matching exports by path and hash. "
            "Verify local copies before close. For a collision, choose a fresh destination.\n\n"
            "For older receipts, `verified_existing` confirms the bytes at the requested path. "
            "The original destination is unknown.\n\n"
            "An ordinary read leaves delivery unchanged. Set `ack=true` to collect the result. "
            "Verify the output before claiming it. "
            "To claim it across sessions, also set `expected_completion_id` to its `completion_id`. "
            "Only the first claimant gets `claimed=true`. Check `claimed_by` and `claimed_at` for the winner.\n\n"
            "With `claimed=false`, skip the external action. A lost reply leaves the claim in place. "
            "Even with `acknowledged=true`, act only on `claimed=true`.\n\n"
            "An interrupted export can report paths in `written`. Check every hash before using those files.\n\n"
            "A batch claim covers all members together. A prior member claim blocks the batch claim. "
            "See `blocking_member` and `claimed_by`. Other members remain available.\n\n"
            "Keep external actions idempotent by `completion_id`.\n\n"
            "Pin the generation, member and turn for historical reads. "
            "`later_turns` lists newer work separately. If `next_call` is empty, stop polling that result.\n\n"
            "With a positive `offset` or a `limit`, `save_to` writes a page only. "
            "Check `save_scope: page_only` and `capped_at`. "
            "If `eof=false`, use `next_offset` as `offset` on a new path. "
            "`eof=true` confirms the end even when you skipped the beginning. "
            "For `save_scope: full_answer`, omit both `offset` and `limit`. "
            "To save a nonempty page, choose an offset from zero through `total_chars - 1`. "
            "To save a failed or partial draft, set `allow_partial=true` with `save_to`.\n\n"
            "An acknowledged save credits the written answer range. "
            "Check `unread_turn_count` and resume `first_read` if present.\n\n"
            "Check `delivery_modes` for supported result options. "
            "`extract_files` scans the whole answer, even when `save_to` writes one page. "
            "Check `extract_scope` for `full_answer`. Use base64 for binary files or literal FILE markers. "
            "Each `source_span` gives the worker and character offsets. Include the start and exclude the end.\n\n"
            "Put each delimiter on its own line. For a fence, put the language first. "
            "Use one `path=`, `file=` or `filename=` label. Quote paths that contain spaces. "
            "Use the same fence character to close. Match or exceed the opening length.\n\n"
            "`expected_files` checks the complete path list. It does not filter the answer. "
            "For `extract_files`, map selected paths to SHA-256 hex digests in `expected_sha256`. "
            "Name each path after prefix removal and before `dest`. "
            "Missing or different bytes fail before any write.\n\n"
            "`sha256_checked` "
            "lists verified paths. "
            "`manifest_checked` refers to names. `block_format` alone checks syntax. "
            "An incomplete block prevents extraction even with `allow_partial=true`. "
            "Use `save_to` alone to inspect the raw answer.\n\n"
            "Use `strip_prefix` with `extract_files=true` or `export_artifacts=true`. It removes a matching folder. "
            "`export_artifacts=true` writes the files under the result root. "
            "Set `inline_artifacts=true` to also return them as image and resource blocks. "
            "If the bridge omits requested inline copies, check `inline_incomplete`.\n\n"
            "An otherwise completed export reports `status=partial`. "
            "Read the files listed in `written` under `result_root`. "
            "If no path matches, the export fails.\n\nList expected paths after `strip_prefix` and before `dest`. "
            "Include any assignment folders. A mismatch prevents all writes. "
            "Choose a `save_to` path distinct from every extracted path."
        )
    return ""


def mcp_text(spec, owner=None):
    every = {mode for tool in spec.tools.values() for modes in tool.variants.values() for mode in modes}
    out = [
        "## Negotiated MCP tools",
        "Replace HANDLE with the worker value from env_start and LEASE with a lease from compute_list."
        if not owner or owner == "dot-bridge-compute"
        else "",
        "On the client, call only tools that tools/list advertises. The gateway operator sets server flags. "
        "Each example shows a tool and its JSON arguments. Check the result for errors before using its data.",
        "Over HTTP, `serve --mcp-tool-set legacy` omits the named workers. "
        "Over stdio, `mcp --tool-set full` adds `dot_supervise` when the variable `DOT_BRIDGE_WORKSPACE_ROOT` names an "
        "existing folder by its absolute path. It supervises work under that folder. "
        "`DOT_BRIDGE_PODMAN=1` lets supervision run tests.",
        "`--allowed-file-root DIR` is the folder of the tools that move files: `dot_upload_file`, `dot_download_file`, "
        "`compute_push`, `compute_pull`, `env_push` and `env_pull`. Over stdio it is the working directory by default, "
        "and `--disable-file-tools` disables them. A gateway has them only with the option. A server without them "
        "lists them with the description `Disabled` and refuses a call with `file_tools_disabled`. "
        "`bridge_capabilities` shows the folder in `file_tools`, and `compute_list` in `file_root` with the tool set "
        "`compute`.",
        "In the variant names, `credits` means `--allow-codex-credits`, which enables Codex routes. "
        "`root` means `--allowed-file-root`, which bounds workspace reads. "
        "`files` means `serve --mcp-result-root` on HTTP.",
        "Without a result root, HTTP uses inline files. Destructive operations "
        "can require separate permission even when listed.",
        "Personal fields require an explicit request where offered. Keep the default redaction for shared output.",
    ]
    if owner in (None, "dot-bridge"):
        out.append(
            "Text clients get the refusal code, stage and correlation. "
            "A service policy refusal ends the turn with `cyber_policy`. This includes fork checks and batch work. "
            "Its outcome is `refused` and `retry_safe` is false. Stop retrying the request.\n\n"
            "For worker calls, `isError=true` means the call failed without a usable result. "
            "Check `outcome` for `rpc_failure` (call failed), `worker_failure` (work failed), "
            f"`{agent_spec.CANCELLED_BY_REQUEST}` (caller stopped work) "
            "or `usable_draft` (partial answer)."
        )
    for name, t in sorted(spec.tools.items()):
        if owner and owner != t.owner:
            continue
        out.append("### " + name)
        first = json.loads(next(iter(t.variants)))
        description = first["description"]
        if owner and name == "env_info":
            description = (
                "Check the shell, working directory and Docker usage. Lease separate guest storage with compute_up."
            )
        if name == "worker_result":
            # literal() strips backticks and line breaks, both significant in file examples.
            out.append(description)
            out.append("\n".join("    " + line for line in agent_spec.FILE_EXAMPLE.strip().splitlines()))
        else:
            out.append(literal(description))
        if help_text := worker_help(name):
            out.append(help_text)
        out.append("`" + name + "(" + json.dumps(t.example, sort_keys=True) + ")`")
        fields = first["inputSchema"]
        if name == "worker_spawn":
            out.append(agent_spec.SPAWN_RULE)
            if not owner:
                out.append(agent_spec.WINDOW_POLICY)
                out.append("| Input | Limit |\n| --- | --- |\n" + "\n".join(agent_spec.input_limit_rows()))
        else:
            out.append("Required inputs are " + literal(", ".join(fields.get("required", ())) or "none") + ".")
        if owner:
            keys = sorted({k for ad in t.variants for k in json.loads(ad)["inputSchema"]["properties"]})
            out.append("Check availability for " + literal(", ".join(keys) or "no input fields") + ".")
            continue
        for ad, modes in sorted(t.variants.items()):
            out.append("Available with " + available(modes, every) + ".")
            out.append("```json\n" + ad + "\n```")
    return "\n\n".join(out)


def profile_text(ps, *, skill=False):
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
            ("" if skill and name in {"doctor", "launch", "setup", "show"} else reason + ". ")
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


def state_text(spec, *, skill=False):
    agent_errors = agent_spec.documented_errors()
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
                [(k, v.scope, v.source, v.purpose) for k, v in sorted(registry.FILES.items()) if printed(k)],
            ),
            (
                "Check refusals in `~/.dot_bridge/accounts/codex_limit.json`. "
                "See `codex_checks.json` beside it for usage check times and evidence of an early reset. "
                "Both writers use `codex_limit.json.lock`. Look in `D/pools/*/codex/` for routing records.\n\n"
                if skill
                else "The per-user file `~/.dot_bridge/accounts/codex_limit.json` records Codex refusals. "
                "The adjacent `codex_checks.json` stores usage check times and early retry evidence. "
                "`codex_limit.json.lock` serializes writes to both files. Pool routing files for these models live under `D/pools/*/codex/`.\n\n"
            )
            + "On Windows, `uv/.dot-bridge-update.lock` prevents simultaneous installations. "
            "Another installer can hold it. Then wait for that run to finish. Retry after that.",
            "## Failure reference",
            "HTTP 410 `reader_timeout` means the gateway stopped a turn. "
            "That turn had no reader for five minutes. "
            "Send a new message in the same conversation. Do not retry that request.\n\n"
            "A keyed gateway request can end with `stream_lost`. "
            "Then repeat the original request. Keep its identity and full history. "
            "For `invalid_binding`, check the original result and `dot_bridge replay status` before sending more.",
            "Follow the turn-specific `next_call` before generic advice. Check admission before repeating an upload.",
            table(
                ["Code", "Source", "Recovery"],
                [
                    (k, "agent_spec" if k in agent_errors else registry.FAILURES[k].source, reason)
                    for k, reason in sorted(spec.errors.items())
                    if printed(k)
                ],
            ),
            table(["JSON-RPC", "Meaning"], sorted(registry.RPC_ERRORS.items())),
            "CLI success returns 0. A refused operation normally returns "
            "1. An error that the command line parser finds returns 2. "
            "A command can refuse a value later, like a bad `--since`. "
            "It then returns 1. Child processes can return their own status.",
            "After setup, `post-install` runs `doctor --local-only`. Exit 10 means only sign-in remains. "
            "Exit 5 can indicate a failed cloud update. Check the report. Exit 11 requires confirmation. "
            "Run `dot_bridge env gc` for pending cleanup.\n\n"
            "The first stopped observation starts a 24-hour grace period. "
            "A live phase resets it. Release requires a fresh stopped check.\n\n"
            "Unresolved approvals or identity conflicts keep their reservation. "
            "A released record shows `unverified_stopped`. "
            "Preview local removal with `env gc --forget HANDLE --dry-run`. "
            "Clearing requires a fresh stopped or deleted observation.",
        ]
    )


def network_text(spec, *, manual=False):
    out = [
        "## HTTP dispatch",
        "Normal routes check Host and Origin. A principal must match "
        "the selected profile. The backend-api relay has its own guard.",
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
        *([CLIENTS, "## Run a gateway", GATEWAY_RUN, COMPUTE] if manual else []),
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


# For an installation that a running timer broke. Its own command does not start any more.
LIST_TIMERS = (
    "Get-CimInstance Win32_Process | Where-Object CommandLine -Match 'dot_bridge[.]compute_maintenance' | "
    "Format-List ProcessId, CommandLine"
)
END_TIMER = "Stop-Process -Id $timerProcessId -Confirm"


def release_install(known, *, skill=False, profile=False):
    url = f"git+https://github.com/Azathothas/ToolKit@{known['bridge.tag']}#subdirectory=scripts/dot_bridge"
    tag = known["bridge.tag"]
    installer = f"powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\\install.ps1 -Ref {tag}"
    if skill:
        return (
            f'For a direct installation, run `uv tool install --python 3.13 "{url}"`. '
            f"On Windows, verify the setup script. From its folder, run `{installer}`. "
            "The installer registers its command directory on the user PATH. "
            "Start a fresh terminal after installation.\n\n"
            "Upgrading from 0.2.2 requires Git or the verified `install.ps1`. "
            "Preview changes with `dot_bridge update --dry-run`. "
            "Use `dot_bridge update` to apply them. "
            "Explicit removal cleans up idle installations and unregisters the directory added during setup.\n\n"
            "For a busy launcher or a damaged installation, follow the "
            f"[installation and timer recovery instructions](https://github.com/Azathothas/ToolKit/blob/{tag}/"
            "scripts/dot_bridge/README.md#install)."
        )
    archives = (
        "For Windows release archives and upgrades from 0.2.2, see the "
        "[dot_bridge installation guide](../dot_bridge/README.md#install)."
        if profile
        else "The Windows installer and updater use ZIP archives from 0.2.4. Each archive matches the release commit. "
        "The 0.2.2 updater still needs Git. Without Git, run the verified `install.ps1` above with `-Yes`. "
        "The release page gives the script's hash, not a ZIP's. "
        "A ZIP's copy has CRLF line ends and another hash."
    )
    return (
        f'Install the release with `uv tool install --python 3.13 "{url}"`. '
        "Preview the upgrade and repairs with `dot_bridge update --dry-run`. "
        "Run `dot_bridge update` to upgrade and repair managed profiles. "
        "This includes Codex and Claude profiles. "
        "Forwarding PATH wrappers identify their launcher with `version --json`.\n\n"
        f"On Windows, open PowerShell in the folder containing the verified installer. Run `{installer}`."
        f"\n\n{archives}\n\n"
        "A Windows user folder can have non-ASCII letters. Then use the installer from 0.2.1 or later. "
        "For a checkout, start at the ToolKit root. Run `uv tool install --python 3.13 ./scripts/dot_bridge`.\n\n"
        "0.2.0 changes the `env_*` tools over HTTP. Each call needs an initialized MCP session. "
        "Sessionless calls get `session_not_found`. Call `initialize` first. "
        "Then send its Mcp-Session-Id header. Stdio is unchanged.\n\n"
        "On Windows, `install.ps1` prepares the new version alongside the old one. "
        "It leaves open programs running. Restart clients to load the new version. "
        "\n\nRoutine cleanup waits at least 24 hours. Explicit uninstall removes idle versions immediately. "
        "Close the listed programs. Then run the installer again to retry cleanup.\n\n"
        "When install.ps1 reports `publication_deferred`, a launcher is in use. "
        "An update waiting for launcher replacement exits with 13. "
        "`dot_bridge update --json` reports `finished: true` after a successful update. Previews report `false`.\n\n"
        "The updaters before 0.2.5 have no such field. "
        "Check that `path_version` names the new version. "
        "`profile_errors` must be 0. "
        "`status` must not say `publication_deferred`.\n\n"
        "Preview waiting launchers and their holders with `dot_bridge update --dry-run`. "
        "Use `dot_bridge update` while clients and gateways stay running. "
        "To roll back, use `dot_bridge update --to TAG`. "
        "Launchers forward immediately and finish replacement automatically when free. "
        "`dot_bridge version --json` reports any mixed launchers during rollback.\n\n"
        "If the 0.2.2 guard refuses, get the verified installer. "
        "Use version 0.2.6 or newer. "
        "From its folder, run `.\\install.ps1 -Ref dot-bridge-v0.2.6`.\n\n"
        "An update can replace the first installation in the background. "
        "On Linux and macOS, a second update waits for it. "
        "Windows updates and rollbacks continue while a launcher is busy. "
        "During preparation, retry the printed command after a minute. "
        "During rollback, follow the printed recovery instructions.\n\n"
        "For running Windows leases, prefer `dot_bridge update` or `install.ps1`. "
        "Before a forced uv reinstall, close clients and stop gateways. "
        "Stop each home's timer for this installation. "
        "Replace PATH_TO_HOME with its full profile directory. "
        '`dot_bridge --codex-home "PATH_TO_HOME" compute autostart stop`. '
        "On `lease_busy`, inspect the timer before retrying.\n\n"
        "A broken launcher may report `ModuleNotFoundError` or `Connection closed`. "
        "List the timers in PowerShell. "
        f"`{LIST_TIMERS}`. "
        "Find the damaged installation's executable. "
        "Match its final argument to the full profile directory.\n\n"
        "Enter that row's process ID. "
        "`$timerProcessId = [int](Read-Host 'Timer process ID')`. "
        f"Run `{END_TIMER}`. Repeat for each affected home.\n\n"
        f'Reinstall with `uv tool install --force --python 3.13 "{url}"`. '
        "Restart each affected home's timer. "
        '`dot_bridge --codex-home "PATH_TO_HOME" compute autostart check`.'
    )


def skills(spec):
    known = facts(spec)
    catalog = []
    for name, record in OWNERS.items():
        intro = record["description"]
        catalog.append(f"| [`{name}/`]({name}/SKILL.md) | {intro} |")
        if name in GUIDES:
            guide = fill_facts(GUIDES[name], known, f"recipes.GUIDES[{name}]")
        else:
            path = HERE / "delegation.md.in"
            guide = agent_spec.render_skill(fill_facts(path.read_text(encoding="utf8"), known, path))
        parts = [
            f"---\nname: {name}\ndescription: {json.dumps(intro)}\n---",
            "# " + name,
            INDEX,
            release_install(known, skill=True),
            "Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. "
            "Run `dot_bridge post-install --dry-run` for each CLI home. Review the plan. "
            "Run `dot_bridge post-install`. Restart running gateways and affected clients.",
            "Use `dot_bridge --help` or `cg_profile help`.",
            setup_text(known),
            known["provider.usage"],
            guide.strip(),
        ]
        if name == "cg-profile":
            parts.append(
                "See the [profile command reference](https://github.com/Azathothas/ToolKit/blob/main/scripts/"
                "cg_profile/README.md#profile-reference) for command descriptions."
            )
            parts.append(profile_text(spec.profile, skill=True))
        elif name == "dot-bridge":
            parts.extend([mcp_text(spec, name), cli_text(spec, name)])
        else:
            parts.append(cli_text(spec, name))
            if record["tools"]:
                parts.append(mcp_text(spec, name))
        if name == "dot-bridge-operator":
            parts.extend([network_text(spec), state_text(spec, skill=True)])
        if name == "dot-bridge-compute":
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
        fill_facts((HERE / "catalog.md.in").read_text(encoding="utf8"), known, "catalog.md.in").replace(
            "{skills}", "\n".join(catalog)
        ),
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


def setup_text(known):
    private = {
        v.purpose: k for k, v in registry.FILES.items() if v.purpose in ("Private Windows CLI", "Private Unix CLI")
    }
    if len(private) != 2:
        raise ValueError("registry.FILES must name the private Windows and Unix Codex CLI")
    low = known["codex.minimum"]
    return (
        f"dot_bridge needs Codex CLI {low} or newer. Check with `codex --version`. "
        "Package managers such as winget can lag behind. `dot_bridge post-install` checks the available versions.\n\n"
        "- `DOT_BRIDGE_CODEX_BIN` or `DOT_RECORDER_CODEX` pins the binary. An outdated or unverifiable pin stops setup. "
        "Update that binary or unset the pin. Run `dot_bridge post-install` again.\n"
        "- Without a pin, setup reuses the newest compatible binary it finds.\n"
        "- Setup downloads a private copy without asking in two cases. No CLI is found, or its version is not readable.\n"
        "- If all unpinned copies are old, setup asks before downloading. "
        "Use `--yes` to accept. Declining stops setup with `Upgrade declined.` and exit 1.\n\n"
        f"Setup downloads Codex CLI {low} from GitHub (`openai/codex`). It verifies the SHA-256 digest. "
        f"Windows uses `{private['Private Windows CLI']}`. Unix uses `{private['Private Unix CLI']}` by default. "
        "If you set `XDG_DATA_HOME`, Unix uses `$XDG_DATA_HOME/dot-bridge/tools/codex`."
    )


def available(modes, every):
    """The tool sets of a variant. A set that has it with each of its options is named once."""
    parts = []
    for name in sorted({mode.split()[0] for mode in modes}):
        own = {mode for mode in modes if mode.split()[0] == name}
        whole = own == {mode for mode in every if mode.split()[0] == name}
        parts.append(f"`{name}` (any options)" if whole else literal(", ".join(sorted(own))))
    return ", ".join(parts)


def people_text(known):
    """The first page of the README. It is for a person who has never seen a Dot."""
    source = f"git+https://github.com/Azathothas/ToolKit@{known['bridge.tag']}#subdirectory=scripts/dot_bridge"
    install = f'uv tool install --python 3.13 "{source}"'
    return f"""A **Dot** is a personal assistant inside ChatGPT that stays. It has its own chat room and can have a
computer in the cloud. `dot_bridge` lets the programs on your computer use it. Codex, Claude Code, ChatGPT Desktop and
any program that speaks the OpenAI or Anthropic API can give work to **Dot workers**. These are separate helpers. They
use the credits of your Dot, not your Codex credits.

**You need** a ChatGPT account that has a Dot. Without one, no Dot worker can start. You also need Windows, macOS or
Linux. The Windows installer can supply uv and works without Git. The Git command below needs uv and Git. For `uv: command not found`, [install uv](https://docs.astral.sh/uv/getting-started/installation/) first.

**New here?** Start with [First success in five steps](#first-success-in-five-steps).

A profile keeps one sign-in and its settings. A gateway lets other programs connect to the bridge.
A lease is a temporary cloud computer. Before copying from a lease, check its name with
`dot_bridge compute list --offline`. Use the `.dbr` suffix to require a lease. Without it, an unknown name can select an SSH host.

| I want to ... | Type this |
| --- | --- |
| Set up a client after installation | `dot_bridge post-install` |
| Connect Claude Code to the worker tools | `dot_bridge install-mcp --target claude-code` |
| Run a worker from a written brief | `dot_bridge fleet run review --brief brief.md` |
| Read messages in a Dot room | `dot_bridge dot read` |
| [Watch for changes across my profiles](#follow-changes) | `dot_bridge events --all-profiles --follow` |
| [Your first gateway](#your-first-gateway) | `dot_bridge serve --token-file client.token` |
| [Share a gateway across profiles](#pool-consent-and-cost) | `dot_bridge serve --pool-profiles p1,p2 --share-history --token-file FILE` |
| Print the remote MCP setup steps | `dot_bridge remote-mcp HOST` |
| [Start a cloud lease](#standalone-compute-and-checkpoints) | `dot_bridge compute up dev` |
| Bring a file back from a lease | `dot_bridge compute copy dev.dbr:/workspace/result.txt ./result.txt` |
| Run a shell command on every lease | `dot_bridge compute each -- uptime` |
| [Run a long job on a lease](#run-a-long-job-on-a-lease) | `dot_bridge compute job start dev --name check -- uname -s` |
| See lease health and assignments | `dot_bridge compute top` |
| Note who uses a lease | `dot_bridge compute assign dev "build team"` |
| Save unfinished work to this PC | `dot_bridge compute save dev` |
| Save my work and end the lease | `dot_bridge compute down dev --save` |
| Register a Linux SSH host and install the worker client | `dot_bridge machine add HOST --install-client` |
| [Start a worker on that host](#run-workers-on-your-linux-machine) | `dot_bridge machine run HOST review prompt.md` |
| Check my workers on that host | `dot_bridge machine status HOST` |
| Read a worker's answer | `dot_bridge machine answer HOST review` |
| Give the worker a follow-up | `dot_bridge machine send HOST review next.md` |
| Stop its current turn | `dot_bridge machine kill HOST review` |
| Compare quota across profiles | `dot_bridge quota --all-profiles` |
| [Review recent usage](#usage-and-quota) | `dot_bridge usage --since 7d` |
| [Diagnose a problem](#diagnostics-and-resilience) | `dot_bridge doctor` |

Moving to a new PC? Copy the entire save directory. From that copy on Linux, run `sh ./restore.sh EMPTY_DIRECTORY SNAPSHOT` with the snapshot from `restore_argv[2]`. Follow setup below to sign in.

For a first lease, [prepare the compute configuration](#standalone-compute-and-checkpoints).
Without a configured credential, the guest starts without a tailnet. To join later, run `dot_bridge compute up --resume LEASE --tailscale-credential-file FILE`.
For a larger job, see [Twenty machines for an afternoon](#twenty-machines-for-an-afternoon).

### First success in five steps

1. On Windows, use the [verified setup script](#install) and open a new terminal. For a direct uv installation, run this command.

   ```sh
   {install}
   ```

   To install this checkout instead, run `uv tool install --python 3.13 ./scripts/dot_bridge` from the repository root.

   If a direct uv installation leaves `dot_bridge` outside your PATH, run `uv tool update-shell` and open a new window.

   Without a network, this install fails and uv names a Git command. Connect and run the same command again.

2. Add the tools to Codex (setup installs a private CLI if needed).

   ```sh
   dot_bridge post-install
   ```

3. Sign in. If local setup succeeds and nobody is signed in, step 2 ends with exit code 10.
   It then prints the exact command.
   Run it on this computer, then repeat `dot_bridge post-install`.
4. Check it. Look for a successful catalog check. A default model marked `unverified` does not confirm sign-in.

   ```sh
   dot_bridge models --workers
   ```

5. Restart Codex and ask it for a first worker, for example with this text.

   > Start a Dot worker named hello and let it say what it can do.

The answer takes 10 to 30 seconds and uses [Dot credits](#credit-rule).
If the worker stays silent, ask the client to check `worker_list` before sending the task again.
See [worker failure diagnostics](#worker-failure-diagnostics).

For Claude Code, run `dot_bridge install-mcp --target claude-code` after step 3 and restart it.

### How is it going?

Use the same profile that started the work. For the first row, ask the client to use the named tools.
For terminal commands, substitute your own names and create a file named next.md with your follow-up.

| What you started | Look | Message | Stop | Who pays |
| --- | --- | --- | --- | --- |
| First worker in your client | `worker_list`, then `worker_result` | `worker_send` | `worker_close` also archives the thread | Dot credits by default |
| Fleet session | `dot_bridge fleet watch review --once` | `dot_bridge fleet send review --message next.md` | `dot_bridge fleet stop review` | Gateway account's Dot credits |
| Worker on a Linux machine | `dot_bridge machine status HOST` | `dot_bridge machine send HOST review next.md` | `dot_bridge machine kill HOST review` stops the turn | Gateway profile's Dot credits by default |
| Shell job on a lease | `dot_bridge compute job log dev check` | No chat | `dot_bridge compute job stop dev check` leaves the lease running | No model turn for the job itself |

Check `dot_bridge quota` for available credit information. The list-price estimates in
`dot_bridge usage` do not tell you how many credits were deducted.

See [Exit codes](#exit-codes) for command and installer results. The rest of this file is the full reference, written for operators and for the agents that use these tools."""


def requirements_text(known):
    return "\n\n".join(
        [
            release_install(known),
            "Upgrading from 0.1.15? If its updater missed a profile, run `dot_bridge update` for that profile. "
            "Register older custom Claude profiles again with `install-mcp`. "
            "An installation that began before 0.2.0 refuses `configuration update` and `configuration pool update`.",
            "Updating to this release replaces the older first installation and leaves its open programs running. "
            "If a Windows program holds a launcher, publication resumes after the program releases it. "
            "On POSIX, `dot_bridge version` shows the public version while `uv tool list` can still show the retained installation. "
            "An unused version goes away after 24 hours, at the next start after its last client closed. "
            "The POSIX installer checks the published commands and uses the original uv receipt for uninstall.",
            "If an installation was interrupted, update and doctor list unowned staging directories with a removal command. "
            "An earlier updater can report no change for client entries it repairs. "
            "From 0.1.14 through 0.1.17, the scheduled gateway check can also start that first version.",
            "Preview client repairs and automatic gateway restarts with `dot_bridge update --dry-run`. "
            "Use `dot_bridge update --keep-gateways` to leave gateways running and list profiles still using earlier versions. "
            "While a launcher replacement is pending, running gateways keep their current versions. "
            "Run `dot_bridge gateway autostart enable` to re-enable a task disabled in Task Scheduler.",
            "On Windows, the update moves the enabled, unedited gateway check from 0.2.2 to pythonw.exe. "
            "The gateway and lease checks run without opening a console window.",
            f"For the bootstrap scripts below, use `--ref {known['bridge.tag']}` on Unix "
            f"or `-Ref {known['bridge.tag']}` on Windows.",
            "Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. "
            "Repeat setup for each CLI home after an upgrade.",
            "For Windows profiles, preview `cg_profile install -Profile NAME -DryRun`. "
            "Apply with `cg_profile install -Profile NAME`. "
            "For Claude Code, refresh the skill with `dot_bridge install-skill --target claude-code`. "
            "Restart running gateways and MCP clients after setup.",
            setup_text(known),
            f"`dot_bridge post-install --dry-run` exits {known['post_install.needs_confirmation']} "
            "when local CLI setup would ask. It skips the signed-in cloud check. "
            "`dot_bridge doctor` reports the selected binary's path and version. "
            "When a newer binary replaces the private copy, setup reports the unused copy. "
            "Run `dot_bridge post-install --yes` to remove it. It leaves the cloud worker configuration alone. "
            "To decide separately, run `dot_bridge post-install` interactively.",
        ]
    )


def toolsets_text(known):
    parts = ("tools.full_agent", "tools.full_env", "tools.full_dot", "tools.full_compute")
    if sum(known[part] for part in parts) != known["tools.full"]:
        raise ValueError("The full set has tools outside worker_*, env_*, dot_* and compute_*")
    if known["tools.compute"] != known["tools.full_env"] + known["tools.full_compute"]:
        raise ValueError("The compute set differs from the full set's env_* and compute_* tools")
    return (
        f"`dot_bridge mcp` defaults to `workers` and serves {known['tools.agents']} tools. The `full` set serves "
        f"{known['tools.full']}: the {known['tools.full_agent']} worker tools (`worker_*` and `bridge_capabilities`), "
        f"{known['tools.full_env']} "
        f"`env_*` tools, {known['tools.full_dot']} `dot_*` tools and {known['tools.full_compute']} `compute_*` tools. "
        f"Rooted stdio adds `dot_supervise` ({known['tools.full_rooted']} in all). The HTTP `legacy` set serves "
        f"{known['tools.legacy']}. The `compute` set serves only the {known['tools.compute']} `env_*` and `compute_*` "
        "tools, for compute with no Dot worker, with its own server instructions. Run "
        "`dot_bridge doctor --probe-mcp --json` for a live count and handshake, after "
        "`dot_bridge install-mcp` made the entry."
    )


def toolgroups_text(known):
    rows = ["| Group | Tools |", "| --- | --- |"]
    rows += [f"| {group} | {', '.join(f'`{n}`' for n in names)} |" for group, names in TOOL_GROUPS]
    rows.extend(
        [
            "",
            MUTATION_POLICY,
            "",
            "On HTTP these tools require `--enable-destructive-tools`:",
            "",
        ]
    )
    # One line for each family: `dot`, `env` and `compute`.
    for _, names in groupby(known["tools.destructive"], key=lambda name: name.split("_")[0]):
        rows.append(f"- {words(list(names))}")
    return "\n".join(rows)


def manuals(spec):
    known = facts(spec)
    yield (
        BRIDGE / "README.md",
        {
            "people": people_text(known),
            "requirements": requirements_text(known),
            "toolsets": toolsets_text(known),
            "toolgroups": toolgroups_text(known),
            "index": INDEX,
            "commands": cli_text(spec),
            "mcp": mcp_text(spec),
            "network": network_text(spec, manual=True),
            "state": state_text(spec),
        },
    )
    yield (
        PROFILE / "README.md",
        {"index": INDEX, "installation": release_install(known, profile=True), "profile": profile_text(spec.profile)},
    )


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
    known = facts(spec)
    for path, blocks in manuals(spec):
        source = render_facts(path.read_text(encoding="utf8"), known, path)
        yield path, sections(render_facts(manual_prose(source), known, path), blocks)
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
            for names, _, _ in usage_rows(cmd, spec.cli[""].options):
                if literal(names) not in output:
                    raise ValueError(f"Missing option {cmd.path} {names}")
    for tool in spec.tools.values():
        recipe = tool.name + "(" + json.dumps(tool.example, sort_keys=True) + ")"
        for output in (manual, skills[tool.owner]):
            if recipe not in output:
                raise ValueError(f"Missing MCP recipe {tool.name} in {tool.owner}")
    for collection in (spec.errors, registry.ENVIRONMENT, registry.FILES, registry.RPC_ERRORS):
        for name in collection:
            if printed(name) and (literal(name) not in manual or literal(name) not in skills["dot-bridge-operator"]):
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
    check_facts(spec, facts(spec), files)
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
