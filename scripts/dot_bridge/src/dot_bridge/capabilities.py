# SPDX-License-Identifier: 0BSD
"""Client capabilities. These are independent of negotiated MCP tool availability."""

CAPABILITIES = {
    "dot-bridge": "Delegation, agent_spawn and media. Check progress, needs_input, steering, recovery and close.",
    "dot-bridge-operator": "Gateway, Messages, pools, hedging and echo. Fleet, rooms, logs, doctor and usage.",
    "dot-bridge-cloud": (
        "Managed slots, env start, transfers, cloudenv. Use tailnet status, join, ssh, scp, leave and reap."
    ),
    "dot-bridge-remote": "Installation, Claude Code, HTTP MCP over SSH. Check remote transfers and mcp-probe.",
    "cg-profile": "Windows launch, setup, backend selection, shortcuts, validation, seed and restore.",
}
INDEX = (
    "Read this index before choosing a tool. Check tools/list and agent_capabilities when offered. "
    "Verify profile, route, fallback, credits, model, effort and file roots. "
    "Run operator commands on the gateway host. Workers use their own shell.\n"
    + "\n".join(f"- {name}: {summary}" for name, summary in CAPABILITIES.items())
)
