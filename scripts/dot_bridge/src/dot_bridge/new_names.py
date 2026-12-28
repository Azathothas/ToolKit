# SPDX-License-Identifier: 0BSD
"""The names used until 0.1.x. An error message uses them to state the new name. Nothing accepts them."""

TOOLS = {
    "agent_adopt": "worker_adopt",
    "agent_capabilities": "bridge_capabilities",
    "agent_close": "worker_close",
    "agent_list": "worker_list",
    "agent_result": "worker_result",
    "agent_send": "worker_send",
    "agent_spawn": "worker_spawn",
    "agent_wait": "worker_wait",
    "dot_environment_action": "dot_cloud_computer_action",
    "dot_environment_status": "dot_cloud_computer_status",
}
TOOL_SETS = {"agents": "workers"}
COMMANDS = {
    **{
        name: "dot " + name
        for name in (
            "list",
            "send",
            "read",
            "react",
            "mark-read",
            "upload",
            "download",
            "elicitation",
            "threads",
            "computers",
            "automations",
            "activity",
            "plugins",
            "watch",
            "runtime",
        )
    },
    "environment": "dot cloud-computer",
    "cloudenv": "configuration",
    "computer": "local-work",
    "workers": "dot-worker",
    "compute ls": "compute list",
    "compute guest-up": "compute guest",
}
# Command, old option: the new option.
OPTIONS = {
    ("compute", "--host"): "--ssh-target container",
    ("compute", "--config-name"): "--compute-configuration",
    ("configuration", "--config-name"): "--compute-configuration",
}


def tool_hint(name) -> str:
    new = TOOLS.get(name) if isinstance(name, str) else None
    return f" It is now {new}. Reload tools/list." if new else ""


def command_hint(prog: str, words: list[str], issue: dict) -> str | None:
    """The sentence for a refused command line that uses an old name."""
    rejected = issue.get("rejected_value")
    argument = issue.get("argument")
    if argument == "--mcp-tool-set" and rejected in TOOL_SETS:
        new = TOOL_SETS[rejected]
        return f"The tool set {rejected} is now {new}, the default. Use --mcp-tool-set {new} or leave the option out"
    if argument == "--tool-set" and rejected in TOOL_SETS:
        return (
            f"The tool set {rejected} is now {TOOL_SETS[rejected]}, the default. To repair a saved client entry, run "
            "dot_bridge install-mcp for that client and restart it"
        )
    path = " ".join([*prog.split()[1:], str(rejected)])
    if path in COMMANDS:
        return f"The command {path} is now {COMMANDS[path]}. Run dot_bridge {COMMANDS[path]} --help"
    for (command, option), new in OPTIONS.items():
        if command in words and option in words and argument == "unknown option":
            return f"The option {option} is now {new}"
    return None
