# Start a dot-bridge cloud worker session

Run `cw-session-start` once at the start of the task (the file is `~/.local/bin/cw-session-start`).
It is idempotent. It starts the tailnet daemon in a new session when it is not running and prints a
summary: setup facts, tailnet state, sudo and Docker. It never logs in.

Read `/workspace/AGENTS.md` if it exists.
Find `setup.instructions_path` in `~/.local/state/dot-bridge-cloud-worker/setup.json`.
Read the worker instructions at that path.
Use the `cloud-worker-ops` skill for tailnet, root, install and cleanup work, and the
`tailbridge` skill for the tailbridge manual.

The operator's bridge handles tailnet joins. Never log in. Never request or handle credentials.
Never change the tailnet policy. If the task needs a disconnected node, end your reply with `TAILNET_JOIN_NEEDED: <reason>`.
