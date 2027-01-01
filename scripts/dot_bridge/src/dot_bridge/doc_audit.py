# SPDX-License-Identifier: 0BSD
"""Audit production declarations outside parser metadata. Never evaluate scripts or expand names."""

import ast
import base64
import hashlib
import json
import re

from . import registry
from .doc_spec import HERE, PROFILE, ROOT

BRIDGE = HERE.parents[1]
CONTRACT = HERE / "doc_contract.json"
# Only the declarations and the offline checker itself are outside production.
DECLARATIONS = {"recipes", "reference", "docs", "doc_audit", "doc_spec", "doc_examples", "registry"}
# These run on another machine and hand their environment on to a client. They read no setting of the bridge.
REMOTE_PROGRAMS = {
    "compute_clone_guest",
    "compute_clone_activate",
    "compute_clone_link",
    "compute_clone_packages",
    "compute_spec_guest",  # Runs on the lease. Reads only the folder that job_remote gave its job.
    "copy_files",  # Bundled for a standalone endpoint. Reads its system and profile state locations.
    "env_docker_guest",
    "job_remote",
    "replace_files",
    "replace_left",
    "group_door",
    "machine_agent",
    "machine_crew",
    "relay_copy",
    "share_door",
    "tailnet_dial",
}
STATE = re.compile(r"\.(?:jsonl?|toml|sqlite|bak|lock|owner|log|pending|guard|txt|db|md)(?:\Z|[.*])", re.I)
ERROR_KEYS = {"code", "err_code", "error_code", "failure_code", "reason_code"}
SHELL = re.compile(r"\$\{?([A-Z][A-Z0-9_]*)\b")
PROVIDER = re.compile(r"""(?i)(?:\$\{?env:|(?:get-item|test-path)\s+env:|GetEnvironmentVariable\(\s*['"])([\w]+)""")


def script_references(text, extension):
    keys = set(PROVIDER.findall(text))
    if extension == ".cmd":
        keys.update(re.findall(r"%([A-Za-z_][A-Za-z0-9_]*)%", text))
    if extension not in (".ps1", ".cmd"):
        keys.update(SHELL.findall(text))
    keys.update(re.findall(r"(?i)(?:\bEnv:|\benv\[['\"])([a-z_]\w*)", text))
    keys.update(re.findall(r"\bDOT_BRIDGE_[A-Z_0-9]+", text))
    return keys


def python_references(text, remote=False):
    tree = ast.parse(text)
    writes_allowed = writes(tree)
    facts = {"environment": [], "state": [], "errors": [], "routes": []}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "os"
            and any(a.name in ("environ", "getenv", "environb", "getenvb", "*") for a in node.names)
        ):
            raise ValueError(f"Unregistered environment import at {node.lineno}. Use bridge_env.")
        if (
            isinstance(node, ast.Attribute)
            and node.attr in {"environ", "getenv", "environb", "getenvb"}
            and isinstance(node.ctx, ast.Load)
        ):
            if isinstance(node.value, ast.Name) and node.value.id == "os" and node.lineno in writes_allowed:
                continue
            if remote:
                continue
            raise ValueError(f"Unregistered environment read at {node.lineno}. Use bridge_env.")
        if isinstance(node, ast.Name) and node.id in ("bridge_env", "environ"):
            facts["environment"].append(node.id)
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name in ("bridge_env.copy", "bridge_env.items", "env.items", "env.copy", "os.putenv"):
                facts["environment"].append(name)
            if name in ("bridge_env.get", "bridge_env.pop", "environ.get", "env.get") and node.args:
                key = node.args[0]
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and (name.startswith("bridge_env") or key.value.isupper())
                ):
                    registry._checked(key.value)
                facts["environment"].append(ast.unparse(key))
            if name in {"getattr", "vars", "__import__"} and any(
                isinstance(a, ast.Constant) and a.value in ("os", "getenv", "environ") for a in node.args
            ):
                facts["environment"].append(ast.unparse(node))
            if name.split(".")[-1] in {
                "open",
                "write_text",
                "write_bytes",
                "read_text",
                "read_bytes",
                "mkdir",
                "unlink",
                "replace_file",
                "_atomic_write_text",
            }:
                facts["state"].append(name if name != "open" or not node.args else ast.unparse(node.args[0]))
            for kw in node.keywords:
                if kw.arg in ERROR_KEYS:
                    facts["errors"].append(ast.unparse(kw.value))
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id in {"bridge_env", "environ", "env"}
        ):
            facts["environment"].append(ast.unparse(node.slice))
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if isinstance(k, ast.Constant) and k.value in ERROR_KEYS | {"error", "failure", "outcome"}:
                    facts["errors"].append(ast.unparse(v))
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if ast.unparse(target).split(".")[-1] in ERROR_KEYS:
                    facts["errors"].append(ast.unparse(node.value))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if value.startswith(("DOT_", "CG_", "CODEX_", "XDG_")):
                facts["environment"].append(value)
            if STATE.search(value) and len(value) < 150:
                facts["state"].append(value)
            if (
                re.match(r"^/(v1/|mcp|backend-api/|healthz|readyz|tbo|wham/|flora/)", value)
                or "Service/" in value
                or value.startswith("https://codex-cloud-environments.chatgpt.com/")
            ):
                facts["routes"].append(value)
            if re.search(r"\bos\.(?:environ|getenv)\b", value):
                facts["environment"].append(value)
    return facts


def writes(tree):
    return {
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Subscript)
        and isinstance(n.ctx, ast.Store)
        and ast.unparse(n.slice) == "'DOT_BRIDGE_MANAGED_INSTANCE'"
    }


def digest(rows):
    return base64.b64encode(hashlib.sha256(json.dumps(sorted(rows), ensure_ascii=True).encode()).digest()).decode()


def production():
    return [
        *(p for p in HERE.glob("*.py") if p.stem not in DECLARATIONS),
        PROFILE,
        BRIDGE / "dot_bridge",
        BRIDGE / "dot_bridge.cmd",
        BRIDGE / "dot_bridge.ps1",
        BRIDGE / "install.ps1",
        BRIDGE / "install.sh",
        *(BRIDGE / "cloud_worker").glob("*.sh"),
        BRIDGE / "cloud_worker/rootbox",
    ]


def surface():
    records = {}
    all_text = []
    for p in production():
        text = p.read_text(encoding="utf-8-sig")
        all_text.append(text)
        name = p.relative_to(ROOT).as_posix()
        try:
            facts = python_references(text, p.stem in REMOTE_PROGRAMS) if p.suffix == ".py" else {}
            names = script_references(text, p.suffix)
            # Include local shell names in the review so a loop or a handoff cannot silently become a setting.
            if p.suffix != ".py":
                facts["state"] = re.findall(r"[\w.-]+\.(?:jsonl?|toml|lock|sqlite|log|md)\b", text)
                facts["providers"] = re.findall(
                    r"(?im)^.*(?:env:|EnvironmentVariable|ExpandEnvironment|printenv|(?:^|\s)env\s).*", text
                )
            facts["names"] = names
            for category, values in facts.items():
                if values:
                    records[f"{name} {category}"] = digest(values)
        except (ValueError, KeyError) as error:
            raise ValueError(f"{name}: {error}") from error
    corpus = "\n".join(all_text).casefold()
    if unused := {k for k in registry.ENVIRONMENT if k.casefold() not in corpus}:
        raise ValueError(f"Dead environment registrations {unused}")
    for key in ("FILES", "ENVIRONMENT", "RPC_ERRORS"):
        records["registry." + key] = digest(getattr(registry, key).keys())
    # Track the guards behind repeated prose as syntax, independent of comments and source line numbers.
    claims = {
        "worker_plane": {"_history_allowed", "_inherited_turns", "_clean_seed", "_strategy_fork_full"},
        "sessions": {"run", "fanout", "_run_room_turn"},
        "agents": {"__init__", "_call", "_dispatch"},
        "tailnet_worker": {"ssh_argv"},
        "gateway": {"run_gateway_command"},
        "http_server": {"_do_get_inner", "_do_post_inner", "_delete_session", "parse_request"},
    }
    for module, symbols in claims.items():
        tree = ast.parse((HERE / f"{module}.py").read_text(encoding="utf8"))
        for symbol in symbols:
            definitions = [
                ast.dump(fn, include_attributes=False)
                for fn in ast.walk(tree)
                if isinstance(fn, ast.FunctionDef) and fn.name == symbol
            ]
            if not definitions:
                raise ValueError(f"Missing claim source {module}.{symbol}")
            records[f"claim {module}.{symbol}"] = digest(definitions)
    return records


def audit(spec):
    expected = json.loads(CONTRACT.read_text(encoding="utf8"))
    actual = surface()
    for key in sorted(actual.keys() | expected["sources"].keys()):
        if actual.get(key) != expected["sources"].get(key):
            raise ValueError(f"{key}: unreviewed input or binding. Check the registry and doc_contract.json.")
    options = {k: [row[0] for row in c.options] for k, c in spec.cli.items()}
    for k in options.keys() | expected["options"].keys():
        if expected["options"].get(k) != options.get(k):
            raise ValueError(
                f"cli._build_parser {k}: undocumented option change {options.get(k)}. Update doc_contract.json."
            )
    for name in spec.errors:
        if name not in expected["errors"]:
            raise ValueError(f"Unreviewed failure {name}")
    if sorted(spec.errors) != expected["errors"]:
        raise ValueError("Failure registry lost entries")
    tool_list_budgets(expected)


TOOL_LIST_MODES = (
    "stdio-profiles/full",
    "stdio-profiles/compute",
    "stdio-profiles/workers",
    "stdio/workers",
    "http/workers",
    "stdio/compute",
    "http/compute",
)


def tool_list_sizes():
    """The largest tools/list body in bytes per transport and tool set, over every server option."""
    from .doc_spec import listings

    sizes = {}
    for mode, tools in listings():
        key = mode.split(" ")[0]
        sizes[key] = max(sizes.get(key, 0), len(json.dumps({"tools": tools}).encode()))
    return sizes


def tool_list_budgets(expected, sizes=None):
    """R2: the default agents list must not grow, and the compute set keeps its own measured budget."""
    budgets = expected.get("tool_list_bytes", {})
    if missing := [mode for mode in TOOL_LIST_MODES if not isinstance(budgets.get(mode), int)]:
        raise ValueError(f"doc_contract.json tool_list_bytes lacks {missing}")
    sizes = tool_list_sizes() if sizes is None else sizes
    if unmeasured := [mode for mode in TOOL_LIST_MODES if mode not in sizes]:
        # A dropped listing must fail, never pass as zero bytes.
        raise ValueError(f"tools/list was not measured for {unmeasured}")
    for mode in TOOL_LIST_MODES:
        if sizes[mode] > budgets[mode]:
            raise ValueError(f"tools/list {mode} is {sizes[mode]} bytes, over its budget of {budgets[mode]}")
