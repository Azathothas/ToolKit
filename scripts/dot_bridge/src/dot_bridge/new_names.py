# SPDX-License-Identifier: 0BSD
"""The names used until 0.1.x.

A saved command line keeps its words: client entries, services and scripts of a user. The parser takes the old commands
and tool sets of a release as the new ones. Help and guides show the new ones only. An old MCP tool name is refused with
the new one, because a client reads the names from tools/list at each start."""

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
}
# No release had these. The error states the new name.
UNRELEASED = {"compute guest-up": "compute guest"}
# Command, old option: the new option. No release had them either.
OPTIONS = {
    ("compute", "--host"): "--ssh-target container",
    ("compute", "--config-name"): "--compute-configuration",
    ("configuration", "--config-name"): "--compute-configuration",
}


def tool_hint(name) -> str:
    new = TOOLS.get(name) if isinstance(name, str) else None
    return f" It is now {new}. Reload tools/list." if new else ""


def current_words(prog: str, options, words: list[str]) -> tuple[list[str], str | None]:
    """The words of today for a command (`options` is None) or the value of an option, and what changed."""
    if not words or not isinstance(words[0], str):
        return words, None
    if options is None:
        path = [*prog.split()[1:], words[0]]
        new = COMMANDS.get(" ".join(path))
        if new:
            rest = list(words[1:])
            if path == ["environment"]:  # Its --action is the first word after the new command.
                rest = [w.removeprefix("--action=") for w in rest if w != "--action"]
            return [*new.split()[len(path) - 1 :], *rest], f"The command {' '.join(path)} is now {new}"
    else:
        new = TOOL_SETS.get(words[0])
        for option in options:
            if new and option in ("--tool-set", "--mcp-tool-set"):
                return [new], f"{option} {words[0]} is now {option} {new}"
    return words, None


def command_hint(prog: str, words: list[str], issue: dict) -> str | None:
    """The sentence for a refused command line that uses an old name."""
    rejected = issue.get("rejected_value")
    argument = issue.get("argument")
    path = " ".join([*prog.split()[1:], str(rejected)])
    if path in UNRELEASED:
        return f"The command {path} is now {UNRELEASED[path]}. Run dot_bridge {UNRELEASED[path]} --help"
    for (command, option), new in OPTIONS.items():
        if command in words and option in words and argument == "unknown option":
            return f"The option {option} is now {new}"
    return None
