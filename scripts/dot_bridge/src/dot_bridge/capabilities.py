# SPDX-License-Identifier: 0BSD
"""Client capabilities. These are independent of negotiated MCP tool availability."""

CAPABILITIES = {
    "dot-bridge": "Delegation, worker_spawn and media. Check progress, needs_input, steering, recovery and close.",
    "dot-bridge-operator": "Gateway, Messages, pools, hedging and echo. Fleet, rooms, logs, doctor and usage.",
    "dot-bridge-compute": (
        "Leases, slots, env access, transfers, configurations. Use tailnet status, join, ssh, scp, leave and reap."
    ),
    "dot-bridge-remote": "Installation, Claude Code, HTTP MCP over SSH. Check remote transfers and mcp-probe.",
    "cg-profile": "Windows launch, setup, backend selection, shortcuts, validation, seed and restore.",
}
INDEX = (
    "Skip these skills for ordinary local work.\n"
    "Use dot-bridge for worker_spawn. Choose dot-bridge-operator for gateways. "
    "Choose dot-bridge-compute for leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. "
    "Choose cg-profile for Windows profiles.\n\n"
    "Before delegation, check tools/list and bridge_capabilities if available. Verify profile, credits and file roots. "
    "Check the confirmed route, fallback, model and effort. "
    "Run operator commands on the gateway host. A Dot worker with a container uses its shell."
)
