# Start a dot-bridge cloud worker session

Run `cw-session-start` once at the start of the task (the file is `~/.local/bin/cw-session-start`).
It is idempotent. It starts the tailnet daemon in a new session when it is not running and prints a
summary: setup facts, tailnet state, sudo and Docker. It never logs in.

Read `/workspace/AGENTS.md` for workspace instructions.
If that file predates setup, also read `/workspace/AGENTS.dot-bridge.md` for worker instructions. Use the `cloud-worker-ops` skill for tailnet, root, install and cleanup work, and the
`tailbridge` skill for the tailbridge manual.

The operator's bridge handles tailnet joins. Never log in. Never request or handle credentials.
Never change the tailnet policy. If the task needs a disconnected node, end your reply with `TAILNET_JOIN_NEEDED: <reason>`.
