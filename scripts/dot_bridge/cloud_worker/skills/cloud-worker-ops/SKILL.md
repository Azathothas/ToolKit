---
name: cloud-worker-ops
description: "Operate this dot-bridge cloud worker container: machine facts and limits, tailnet node status and health, reaching tailnet services through the local SOCKS5 or HTTP proxy, asking the bridge for a tailnet (re)join, root tasks with rootbox, userland installs and safe cleanup. Use before any tailnet, root, install or cleanup work here."
---

# cloud-worker-ops

This container is a dot_bridge cloud worker. The operator's PC runs the bridge. The bridge forked
you, sends your tasks, joins your tailnet node and removes it. It cannot see this machine, so report
the commands you ran and their results.

## Rules

- ⛔ You never hold, ask for, print or store a Tailscale key, an API access token, an OAuth secret or a login URL. You
  never run `tailscale login`, `tailscale up` with a key or `--auth-key`, and you never mint keys or
  change the tailnet policy, tags or ACLs. You cannot do these from here, and you must not try.
  Only the bridge joins this node.
- Keep tailnet addresses, node names and node ids out of your replies and files.
- Do not change the node's settings (routes, exit node, `serve`, `funnel`, tags, hostname) unless
  the task asks for it by name.
- Do not stop, log out or uninstall the node. The bridge handles cleanup on release.
- No GitHub account is linked to this machine. Do not configure GitHub credentials, `gh auth`, a git
  credential helper or SSH keys for GitHub. Public clones over https work without them.

## Facts and limits

| What | Value |
| --- | --- |
| Account | `agent` (uid 1000), home `$HOME`, work in `/workspace` |
| Setup facts | `/workspace/.dot-bridge-setup.json` (also `~/.local/state/dot-bridge-cloud-worker/setup.json`) |
| Setup log | `~/.local/state/dot-bridge-cloud-worker/setup.log` |
| Root | Use `sudo` only when `cw-session-start --status` reports `sudo: passwordless`. Otherwise use `rootbox`. |
| Egress | HTTPS proxy with TLS inspection; UDP blocked; only WebSocket upgrades pass |
| Background work | The runner ends each command's session 1-2 minutes after it returns. Use `setsid -f CMD > LOG 2>&1 < /dev/null` |
| Lifetime | A batch releases each container after its assignment. An idle worker can yield to queued work. Save outputs before release. |

`cw-session-start --status` prints the summary: setup, tailnet, sudo and Docker.

## Tailnet node

The node is tailbridge's rootless, userspace, ephemeral node. Prefix `~/.dtn`, controller
`~/.dtn-tailbridge`, client `~/.dtn/bin/tailscale`. It runs logged out until the bridge joins it.

```sh
cw-session-start --status                       # summary
sh ~/.dtn-tailbridge cloud status --prefix ~/.dtn   # backend=Running when joined (exit 2 otherwise)
~/.dtn/bin/tailscale status                     # peers you can see
~/.dtn/bin/tailscale ping -c 3 PEER             # path check (expect DERP: UDP is blocked)
```

| backend | Meaning | Action |
| --- | --- | --- |
| `Running` | Joined. | Use it. |
| `NeedsLogin` | Not joined, or the daemon restarted (an ephemeral node forgets its identity). | Ask for a join (below). |
| empty or `Stopped` | The daemon is not running. | Run `cw-session-start`. It starts the daemon in a new session. Then check again. |

Logs: `~/.dtn/logs/daemon.log`. Read the last lines when a state looks wrong.

### Ask for a join or a rejoin

You cannot join the node. End your reply with this line and the reason:

```text
TAILNET_JOIN_NEEDED: <one-line reason, for example "backend=NeedsLogin after a daemon restart">
```

The operator or the client then runs `dot_bridge tailnet join --worker NAME` on the PC. The bridge
mints a single-use key, writes it to a private file here, runs `tailscale up` and deletes the file
in the same command. Check `cloud status` again in your next turn.

### Reach a tailnet service

The node has loopback listeners. They reach tailnet destinations only while the node is Running.
The tailnet policy decides what this tag can reach. A refused or timed-out connection is usually the
policy, not a fault.

```sh
curl --proxy http://127.0.0.1:1056 http://SERVICE:PORT/        # HTTP proxy
curl --socks5-hostname 127.0.0.1:1055 http://SERVICE:PORT/     # SOCKS5
ssh -o ProxyCommand="$HOME/.dtn/bin/tailscale nc %h %p" USER@HOST   # SSH over the node
~/.dtn/bin/tailscale nc HOST PORT                             # raw TCP
```

Do not set these proxies globally: the normal egress proxy must stay in place for the internet.

## Root tasks: rootbox

`rootbox [--image IMAGE] [--keep] [--] [COMMAND...]` runs a throwaway Debian container (pinned
digest) from the rootless Docker daemon. You are uid 0 inside, `/workspace` is mounted, and the
egress proxy settings are passed in.

```sh
rootbox sh -ec 'apt-get update && apt-get install -y jq && jq --version > /workspace/jq-version.txt'
cat /workspace/jq-version.txt
rootbox chown -R 1000:1000 /workspace/out      # give files back to agent
```

It is not root on this machine. It cannot install system packages here or change this machine's
files outside `/workspace`. Install what you need inside the box, or use a userland install.

Each call starts fresh. `--keep` retains the stopped container. Later calls create new containers.
For Playwright, choose an inner image that matches the project's locked version.
For version 1.55.0, run this from a trusted npm project in `/workspace`.

```sh
rootbox --image mcr.microsoft.com/playwright:v1.55.0-noble sh -ec 'npm ci && npx playwright test'
```

Check `docker info --format '{{.Driver}}'` before builds. The `vfs` driver copies whole layers.
Check `docker system df` and `df -h /workspace` for the disk budget.
The measured base had no GPU. For CPU PyTorch, use `uv pip install torch --index-url https://download.pytorch.org/whl/cpu` in a virtual environment.

## Userland installs

| Kind | Command |
| --- | --- |
| Python tool | `uv tool install NAME==VERSION` |
| Python package | `uv pip install --user` or a venv: `uv venv && uv pip install NAME` |
| Node tool | `npm install -g NAME@VERSION` (prefix `~/.local`) |
| Static binary | `soar install NAME`, or a release file into `~/.local/bin` after `sha256sum -c` |
| Rust / Go | `cargo install --locked NAME`, `go install NAME@VERSION` |

Pin versions. Check a downloaded binary's SHA-256 against the publisher's value before you run it.

## Safe cleanup

Record the full container IDs and scratch paths you create for this task.
Leave retained containers and shared caches alone.
Inspect each recorded container with `docker inspect CONTAINER_ID`.
Check its creation time, labels and stopped state against your records.
Run `docker rm CONTAINER_ID` only for a verified disposable container.
Skip any resource whose ownership or retention status you cannot confirm.

Never remove `~/.dtn`, `~/.dtn-tailbridge`, `~/.dtn-k`, `~/.local/state/dot-bridge-cloud-worker`
or `/workspace/.dot-bridge-setup.json`. Never kill the tailscaled or tailbridge processes.
