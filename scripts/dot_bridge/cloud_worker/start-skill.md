# Start a dot-bridge cloud worker session

Run `cw-session-start` once at the start of the task (the file is `~/.local/bin/cw-session-start`).
It is idempotent. It starts the tailnet daemon in a new session when it is not running and prints a
summary: setup facts, tailnet state, sudo and Docker. It never logs in.

Read `/workspace/AGENTS.md` for the machine: privileges, network limits, `rootbox`, installs and the
tailnet. Use the `cloud-worker-ops` skill for tailnet, root, install and cleanup work, and the
`tailbridge` skill for the tailbridge manual.

The tailnet node stays logged out until the bridge on the operator's PC joins it. Never log in,
never ask for or handle a key, and never change the tailnet policy. If the task needs the tailnet and
the node is not Running, end your reply with `TAILNET_JOIN_NEEDED: <reason>`.
